"""Team practice regression: local data + mocked boundaries, never native/model calls.

The OS evaluator integration remains for the main executor; a patched evaluator
is deliberately not represented as OS isolation or independent acceptance.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import patch

from uchenik import dialogue, store
from uchenik.kb import changes, practice, proposals, qualify, skills
from uchenik.kb.articles import refresh
from uchenik.kb.errors import KbError

METHOD = '''Метод: выбор режима охлаждения.
1. Измерить начальную температуру.
2. Сравнить её с порогом из условия.
3. Выбрать разрешённый режим.
Критерии: результат содержит исходное измерение и выбранный режим.
Условия: только вымышленные учебные детали.
Ограничения: не оформлять реальные заказы и не выдумывать измерения.'''


class PracticeTeamTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='uchenik-team-practice-')
        self.home = Path(self.temp.name)
        self.agent_home = self.home / 'agents'
        self.env = patch.dict(os.environ, UCHENIK_HOME=str(self.home),
                              UCHENIK_AGENT_HOME=str(self.agent_home), UCHENIK_VAULT='memory')
        self.env.start()
        self.db = store.connect()
        store.add_document(self.db, 'method.txt', 'Режим охлаждения', METHOD)
        self.db.commit()
        refresh(self.db)
        self.skill = self.db.execute('SELECT * FROM kb_competencies').fetchone()
        self.key = str(uuid.uuid4())
        self.payload = {'competency_id': self.skill['public_id'], 'context_id': 'practice-local',
                        'message': 'Примени выбранный метод к новой учебной детали.',
                        'cases': [{'id': 'task', 'checks': [
                            {'op': 'equals', 'field': 'mode', 'value': 'HIDDEN_EXPECTED'}]}]}
        self.no_model = patch.object(dialogue, 'openai_complete', side_effect=AssertionError('No real model calls'))
        self.no_model.start()
        self.no_os = patch('uchenik.kb.sandbox.run_job', side_effect=AssertionError('No OS/native runner'))
        self.no_os.start()

    def tearDown(self):
        self.no_os.stop()
        self.no_model.stop()
        self.db.close()
        self.env.stop()
        self.temp.cleanup()

    def receipt(self):
        return json.loads(self.db.execute(
            "SELECT response_json FROM kb_idempotency WHERE operation LIKE 'practice.model:%'"
        ).fetchone()[0])

    def reply_result(self):
        return {'status': 'completed', 'model_called': True,
                'answer': '[{"id":"task","mode":"slow"}]', 'sources': []}

    def test_hidden_rubric_survives_result_and_is_not_given_to_dialogue(self):
        def respond(db, message, **kwargs):
            self.assertNotIn('HIDDEN_EXPECTED', message)
            self.assertNotIn('cases', kwargs)
            self.assertEqual(kwargs['competency_id'], self.skill['public_id'])
            self.assertEqual(self.receipt()['rubric_before_model'], self.payload['cases'])
            self.assertFalse(db.in_transaction)
            return self.reply_result()
        def evaluated_without_model(db, payload, actor, idempotency):
            # Реальный evaluate_transfer увеличивает редакцию методом mark_status.
            # Этот тест подменяет песочницу, поэтому воспроизводит только этот
            # наблюдаемый переход версии и не ослабляет stale-защиту.
            db.execute(
                'UPDATE kb_competencies SET version=version+1 WHERE public_id=?',
                (payload['competency_id'],)
            )
            db.commit()
            return {'data': {'passed': False}}
        with patch.object(dialogue, 'reply', side_effect=respond) as call, \
             patch.object(qualify, 'evaluate_transfer', side_effect=evaluated_without_model):
            result = practice.model_practice(self.db, self.payload, self.key, 'human')
            repeated = practice.model_practice(self.db, self.payload, self.key, 'human')
        self.assertEqual(call.call_count, 1)
        self.assertEqual(result, repeated)
        receipt = self.receipt()
        self.assertEqual(receipt['rubric_before_model'], self.payload['cases'])
        self.assertEqual(receipt['context_id'], self.payload['context_id'])
        self.assertEqual(receipt['competency_version'], self.skill['version'])
        self.assertEqual(len(receipt['method_sha256']), 64)
        self.assertEqual(result['evaluation_state'], 'completed')
        self.assertNotIn('rubric_before_model', result)
        self.assertEqual(self.db.execute('SELECT status FROM kb_competencies').fetchone()[0], self.skill['status'])

    def test_answer_is_durable_before_grader_and_survives_grader_crash(self):
        def broken(*args, **kwargs):
            receipt = self.receipt()
            self.assertEqual(receipt['practice_result']['answer'], self.reply_result()['answer'])
            self.assertEqual(receipt['practice_result']['evaluation_state'], 'pending')
            other = store.connect()
            try:
                self.assertEqual(json.loads(other.execute(
                    "SELECT response_json FROM kb_idempotency WHERE operation LIKE 'practice.model:%'"
                ).fetchone()[0])['status'], 'answered')
            finally:
                other.close()
            raise RuntimeError('Controlled grading interruption')
        with patch.object(dialogue, 'reply', return_value=self.reply_result()) as call, \
             patch.object(qualify, 'evaluate_transfer', side_effect=broken) as grade:
            with self.assertRaises(RuntimeError):
                practice.model_practice(self.db, self.payload, self.key, 'human')
            self.db.close()
            self.db = store.connect()
            replay = practice.model_practice(self.db, self.payload, self.key, 'human')
        self.assertEqual(call.call_count, 1)
        self.assertEqual(grade.call_count, 1)
        self.assertEqual(replay['answer'], self.reply_result()['answer'])
        self.assertEqual(replay['evaluation_state'], 'pending')
        self.assertEqual(self.receipt()['rubric_before_model'], self.payload['cases'])

    def test_cached_answer_rechecks_correction_source_rights(self):
        payload = {key: value for key, value in self.payload.items() if key != 'cases'}
        response = {**self.reply_result(), 'sources': [{'source': 'correction-source'}]}
        with patch.object(dialogue, 'reply', return_value=response):
            practice.model_practice(self.db, payload, self.key, 'human')
        with patch('uchenik.coursebook.references_allowed', return_value=False), \
             patch.object(dialogue, 'reply') as call:
            with self.assertRaises(KbError) as caught:
                practice.model_practice(self.db, payload, self.key, 'human')
        self.assertEqual(caught.exception.code, 'SOURCE_FORBIDDEN')
        call.assert_not_called()

    def test_revocation_after_answer_does_not_save_or_return_new_answer(self):
        def respond(*args, **kwargs):
            self.permitted = False
            return self.reply_result()
        self.permitted = True
        with patch('uchenik.coursebook.document_allowed', side_effect=lambda *a, **k: self.permitted), \
             patch.object(dialogue, 'reply', side_effect=respond):
            with self.assertRaises(KbError):
                practice.model_practice(self.db, self.payload, self.key, 'human')
        self.assertEqual(self.receipt()['status'], 'running')
        self.assertNotIn('practice_result', self.receipt())

    def test_unknown_model_does_not_repeat(self):
        with patch.object(dialogue, 'reply', side_effect=OSError('Controlled dispatch interruption')) as call:
            with self.assertRaises(OSError):
                practice.model_practice(self.db, self.payload, self.key, 'human')
            with self.assertRaises(KbError):
                practice.model_practice(self.db, self.payload, self.key, 'human')
        self.assertEqual(call.call_count, 1)

    def test_machine_or_changed_payload_cannot_trigger_second_step(self):
        with patch.object(dialogue, 'reply', return_value=self.reply_result()) as call, \
             patch.object(qualify, 'evaluate_transfer', return_value={'data': {'passed': False}}):
            with self.assertRaises(KbError):
                practice.model_practice(self.db, self.payload, self.key, 'machine')
            practice.model_practice(self.db, self.payload, self.key, 'human')
            with self.assertRaises(KbError):
                practice.model_practice(self.db, {**self.payload, 'message': 'Другая задача'}, self.key, 'human')
        self.assertEqual(call.call_count, 1)

    def test_complete_qualification_method_keeps_exception_past_12000(self):
        slug = 'long-method'
        root = self.home / 'skills' / slug
        root.mkdir(parents=True)
        text = 'Метод\n' + 'Описание шага. ' * 1000 + '\nКОНЕЧНОЕ ИСКЛЮЧЕНИЕ: нет измерения — уточнить.'
        (root / 'SKILL.md').write_text(text, encoding='utf-8')
        result = qualify._skill_text(slug)
        self.assertEqual(result, text)
        self.assertEqual(qualify._skill_text(slug, hashlib.sha256(text.encode()).hexdigest()), text)
        self.assertIn('КОНЕЧНОЕ ИСКЛЮЧЕНИЕ', qualify._messages(result, (0, 1, 2))[0]['content'])

    def test_qualification_rejects_changed_skill_and_path_escape(self):
        with self.assertRaises(KbError):
            qualify._skill_text(self.skill['skill_slug'], '0' * 64)
        for slug in ('../escape', '..', 'C:/Windows', '..\\escape'):
            with self.subTest(slug=slug), self.assertRaises(KbError):
                qualify._skill_text(slug)

    def test_three_authored_cards_never_assign_mastered(self):
        verdict, summary, status = qualify._verdict(
            {'ok': False, 'passed': []}, {'ok': True, 'passed': ['H1', 'H2', 'H3']})
        self.assertEqual(verdict, 'verified')  # finite case result only
        self.assertEqual(status, 'partial')
        self.assertIn('«Освоено» не ставлю', summary)

    def test_implicit_criteria_preserve_late_exceptions_and_all_matches(self):
        text = '\n'.join('Критерий ' + str(index) + ': ' + 'проверить поле; ' * 50 +
                         'если данных нет — вернуть null.' for index in range(12))
        found = skills._pick(text, ('критерий',))
        self.assertIn('Критерий 11', '\n'.join(found))
        self.assertIn('вернуть null', found[-1])
        self.assertGreater(len(found[0]), 400)

    def agent(self, rel, text):
        path = self.agent_home / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')
        return path

    def test_project_diff_contains_full_method_not_just_steps(self):
        proposal = self.db.execute('SELECT * FROM kb_proposals').fetchone()
        for field in ('criteria_json', 'conditions_json', 'limitations_json'):
            for value in json.loads(self.skill[field]):
                self.assertIn(value, proposal['diff'])

    def test_unrelated_skill_does_not_hide_missing_method(self):
        self.agent('.claude/skills/unrelated/SKILL.md', '# Другой навык\nПишет вымышленные объявления.\n')
        # Rebuild candidates with the unrelated skill already present, rather
        # than inspecting drafts created by setUp before that registry existed.
        self.db.execute('DELETE FROM kb_changes')
        changes.sync_changes(self.db)
        kinds = {row['kind'] for row in self.db.execute('SELECT * FROM kb_changes')}
        self.assertIn('create_skill', kinds)
        self.assertIn('create_agent', kinds)
        new = self.db.execute("SELECT * FROM kb_changes WHERE kind='create_skill'").fetchone()
        self.assertIn('/' + self.skill['skill_slug'] + '/', new['target_rel'])
        self.assertIn('name: ' + self.skill['skill_slug'], new['body'])

    def test_heading_mention_is_not_delivery_of_method(self):
        path = self.agent('.claude/agents/recipient.md', '# Получатель\nЗнает название: ' + self.skill['title'] + '\n')
        before = path.read_bytes()
        changes.sync_changes(self.db)
        row = self.db.execute("SELECT * FROM kb_changes WHERE kind='add' AND target_rel=?", ('.claude/agents/recipient.md',)).fetchone()
        self.assertIsNotNone(row)
        for field in ('steps_json', 'criteria_json', 'conditions_json', 'limitations_json'):
            for value in json.loads(self.skill[field]):
                self.assertIn(value, row['body'])
        public = changes._public(row)
        self.assertEqual(public['applicability'], 'unassessed')
        self.assertIn('не проверена', row['summary'])
        self.assertEqual(path.read_bytes(), before)

    def test_existing_complete_method_beyond_excerpt_is_not_duplicated(self):
        steps = json.loads(self.skill['steps_json'])
        details = changes._method_details(self.skill)
        body = '# Получатель\n' + 'Чужой контекст. ' * 30 + '\n'
        body = changes._append(body, self.skill['title'], steps, details)
        self.agent('.claude/agents/recipient.md', body)
        changes.sync_changes(self.db)
        self.assertIsNone(self.db.execute("SELECT * FROM kb_changes WHERE kind='add' AND target_rel=?", ('.claude/agents/recipient.md',)).fetchone())

    def test_source_revocation_hides_changes_and_blocks_preparation(self):
        self.agent('.claude/agents/recipient.md', '# Получатель\nПроверяет учебные данные.\n')
        changes.sync_changes(self.db)
        self.db.commit()
        row = self.db.execute("SELECT * FROM kb_changes WHERE kind='add'").fetchone()
        with patch('uchenik.coursebook.document_allowed', return_value=False):
            data = changes.outcome(self.db)
            self.assertEqual(data['studied'], [])
            self.assertEqual(data['give'], [])
            self.assertEqual(data['missing'], [])
            with self.assertRaises(KbError) as caught:
                changes.prepare_add(self.db, {'change_id': row['public_id'], 'expected_version': 1}, str(uuid.uuid4()), 'human')
        self.assertEqual(caught.exception.code, 'SOURCE_FORBIDDEN')

    def test_saved_correction_context_and_complete_method_reach_recipient(self):
        from uchenik.voice.save import save_this, correct
        saved = save_this(self.db, stream='text', selection='Предыдущая версия ответа.', conversation='practice-local')
        corrected = correct(self.db, saved['saved_id'], body='Сохранённая поправка: при пустом измерении уточнить, а не ноль.', conversation='practice-local')
        for index in range(12):
            store.add_turn(self.db, 'user', f'Нейтральное продолжение {index}', False, context_id='practice-local')
        self.db.commit()
        with patch.object(dialogue, 'require_model_start'), \
             patch.object(dialogue, 'load_provider_route', return_value={'base_url': 'https://provider.invalid/v1', 'model': 'unit-boundary'}), \
             patch.object(dialogue, '_model_may_see', return_value=True), \
             patch.object(dialogue, 'openai_complete', return_value='Boundary fixture, no model inference.') as boundary:
            result = practice.model_practice(self.db, {key: value for key, value in self.payload.items() if key != 'cases'}, self.key, 'human')
        self.assertEqual(result['status'], 'completed')
        messages = boundary.call_args.args[3]
        sent = '\n'.join(item['content'] for item in messages)
        self.assertIn('при пустом измерении уточнить, а не ноль', sent)
        for field in ('steps_json', 'criteria_json', 'conditions_json', 'limitations_json'):
            for value in json.loads(self.skill[field]):
                self.assertIn(value, sent)
        with patch.object(dialogue, 'require_model_start'), \
             patch.object(dialogue, 'load_provider_route', return_value={'base_url': 'https://provider.invalid/v1', 'model': 'unit-boundary'}), \
             patch.object(dialogue, '_model_may_see', return_value=True), \
             patch.object(dialogue, 'openai_complete', return_value='Boundary fixture.') as boundary:
            dialogue.reply(self.db, 'Другой разговор', context_id='other-local', competency_id=self.skill['public_id'])
        self.assertNotIn('Сохранённая поправка:', '\n'.join(item['content'] for item in boundary.call_args.args[3]))


if __name__ == '__main__':
    unittest.main()
