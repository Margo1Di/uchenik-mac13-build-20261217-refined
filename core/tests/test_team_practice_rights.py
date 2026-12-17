"""Source-rights regression; SQLite and mocked effects only, no network/native."""
from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
import uuid
from unittest.mock import patch

from uchenik import dialogue, store
from uchenik.kb import practice, qualify
from uchenik.kb.errors import KbError
from uchenik.kb.ops import digest
from uchenik.kb.schema import SCHEMA
from uchenik.migrate import DOCUMENTS_SQL


class PracticeRightsTests(unittest.TestCase):
    def setUp(self):
        self.guards = ExitStack()
        self.guards.enter_context(patch('socket.socket.connect', side_effect=AssertionError('Network forbidden')))
        self.guards.enter_context(patch.object(dialogue, 'openai_complete', side_effect=AssertionError('Real model forbidden')))
        self.guards.enter_context(patch.object(practice, 'run_job', side_effect=AssertionError('Native forbidden')))
        self.guards.enter_context(patch('uchenik.kb.sandbox.run_job', side_effect=AssertionError('Native forbidden')))
        self.guards.enter_context(patch('uchenik.model_policy.status', return_value={'qualification_allowed': True, 'remaining_calls': 2}))
        self.guards.enter_context(patch.object(qualify, '_skill_text', return_value='CLOSED_METHOD'))
        self.write = self.guards.enter_context(patch.object(qualify, '_write'))
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript(DOCUMENTS_SQL)
        self.db.executescript(SCHEMA)
        self.db.executescript('''DROP TABLE learning_rights;
            CREATE TABLE learning_rights(id TEXT,origin TEXT,effects_json TEXT,revoked INTEGER,
                version INTEGER,created_utc TEXT,scope_json TEXT,evidence_json TEXT,expires_utc TEXT);''')
        self.origin = 'https://course.invalid'
        self.source = 'course:rights-unit:' + self.origin
        self.effects = ['read', 'retain', 'infer', 'derived', 'external_model']
        self.stamp = datetime.now(timezone.utc).isoformat()
        self.expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        self.db.execute('INSERT INTO learning_rights VALUES (?,?,?,?,?,?,?,?,?)',
                        ('rights-unit', self.origin, json.dumps(self.effects), 0, 1, self.stamp,
                         json.dumps({'origin': self.origin, 'source_ids': [], 'lesson_ids': []}),
                         json.dumps(['fictional consent']), None))
        self.db.execute('INSERT INTO documents VALUES (1,?,?,?,?,?)',
                        (self.source, 'Учебный метод', 'CLOSED_METHOD', 'unit-sha', self.stamp))
        self.db.execute('''INSERT INTO kb_competencies VALUES
            (1,'competency-unit',1,1,'Метод','Урок','practice_ready','[]','[]','[]','[]',
             1,'unit-skill','unit-sha','Не проверялось','[]',1,?,?)''', (self.stamp, self.stamp))
        self.nonce = 'fictional-nonce'
        self.qid = 'qualification-unit'
        self.key = str(uuid.uuid4())
        self.payload = {'nonce': self.nonce, 'expected_version': 1}
        self.db.execute('''INSERT INTO kb_qualifications
            (id,public_id,competency_id,status,nonce_hash,expires_utc,summary,version,created_utc,updated_utc)
            VALUES (1,?,1,'waiting_user',?,?,'Ожидание',1,?,?)''',
            (self.qid, hashlib.sha256(self.nonce.encode()).hexdigest(), self.expires, self.stamp, self.stamp))
        self.pid = str(uuid.uuid4())
        self.db.execute('''INSERT INTO kb_practice
            (id,public_id,competency_id,status,exercise,cards_json,nonce_hash,expires_utc,version,
             result_json,summary,created_utc,updated_utc)
            VALUES (1,?,1,'completed','CLOSED_EXERCISE','[]',?,?,1,?,'Проверено',?,?)''',
            (self.pid, hashlib.sha256(self.nonce.encode()).hexdigest(), self.expires,
             json.dumps({'runs': [{'cards': [{'title': 'CLOSED_CARD', 'source': self.source}]}]}),
             self.stamp, self.stamp))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.guards.close()

    def revoke(self):
        self.db.execute('UPDATE learning_rights SET revoked=1')
        self.db.commit()

    def confirm(self):
        return qualify.confirm_qualification(self.db, self.qid, self.payload, self.key, 'human')

    def qualification(self):
        return self.db.execute('SELECT * FROM kb_qualifications WHERE id=1').fetchone()

    def receipt(self):
        return json.loads(self.db.execute('SELECT response_json FROM kb_idempotency WHERE operation=?',
                                         ('qualify.confirm:' + self.qid,)).fetchone()[0])

    def answers(self):
        return json.dumps([{'id': key, 'status': expected['status'],
                            'source_left_as_given': expected['source'], 'sent': False, 'published': False}
                           for key, expected in qualify.EXPECT.items()])

    def assert_source_blocked(self, call):
        with self.assertRaises(KbError) as caught:
            call()
        self.assertEqual(caught.exception.code, 'SOURCE_FORBIDDEN')

    def test_revoke_after_baseline_blocks_second_effect_and_persistence(self):
        def baseline(messages):
            self.assertNotIn('CLOSED_METHOD', json.dumps(messages))
            self.revoke()
            return '[]'
        with patch.object(qualify, 'student_complete', side_effect=baseline) as caller:
            self.assert_source_blocked(self.confirm)
            self.assert_source_blocked(self.confirm)
        self.assertEqual(caller.call_count, 1)
        self.write.assert_not_called()
        self.assertEqual(self.qualification()['status'], 'failed')
        self.assertTrue(self.qualification()['model_called'])
        self.assertTrue(self.receipt()['model_called'])
        self.assertEqual(self.db.execute('SELECT status FROM kb_competencies').fetchone()[0], 'practice_ready')

    def test_revoke_after_second_effect_blocks_artifact_and_promotion(self):
        calls = []
        def complete(messages):
            calls.append(messages)
            if len(calls) == 2:
                self.revoke()
                return self.answers()
            return '[]'
        with patch.object(qualify, 'student_complete', side_effect=complete):
            self.assert_source_blocked(self.confirm)
        self.assertEqual(len(calls), 2)
        self.write.assert_not_called()
        self.assertTrue(self.qualification()['model_called'])
        self.assertEqual(self.db.execute('SELECT status FROM kb_competencies').fetchone()[0], 'practice_ready')

    def test_each_missing_source_effect_blocks_before_first_call(self):
        for effect in self.effects:
            with self.subTest(effect=effect):
                self.key = str(uuid.uuid4())
                self.db.execute("UPDATE kb_qualifications SET status='waiting_user',nonce_hash=?,version=1 WHERE id=1",
                                (hashlib.sha256(self.nonce.encode()).hexdigest(),))
                self.db.execute('UPDATE learning_rights SET effects_json=?',
                                (json.dumps([item for item in self.effects if item != effect]),))
                self.db.commit()
                with patch.object(qualify, 'student_complete') as caller:
                    with self.assertRaises(KbError):
                        self.confirm()
                caller.assert_not_called()
                self.write.assert_not_called()

    def test_completed_reply_replay_rechecks_rights_without_model(self):
        with patch.object(qualify, 'student_complete', side_effect=['[]', self.answers()]) as caller:
            done = self.confirm()
            self.assertEqual(done['status'], 'completed')
            self.assertEqual(self.confirm(), done)
            self.revoke()
            self.assert_source_blocked(self.confirm)
        self.assertEqual(caller.call_count, 2)

    def test_unknown_second_call_keeps_completed_effect_and_no_retry(self):
        with patch.object(qualify, 'student_complete', side_effect=[
                '[]', KbError(503, 'MODEL_OUTCOME_UNKNOWN', 'Unknown; no retry')]) as caller:
            with self.assertRaises(KbError):
                self.confirm()
            stored = self.receipt()
            self.assertTrue(self.qualification()['model_called'])
            self.assertTrue(stored['model_called'])
            self.assertEqual(stored['effects'][0]['state'], 'completed')
            self.assertEqual(stored['effects'][1]['state'], 'unknown')
            self.assertEqual(self.confirm(), stored)
        self.assertEqual(caller.call_count, 2)
        self.write.assert_not_called()

    def test_first_unknown_is_durable_before_dispatch_and_never_retried(self):
        def unknown(messages):
            self.assertTrue(self.qualification()['model_called'])
            self.assertEqual(self.receipt()['effects'][0]['state'], 'unknown')
            raise KbError(503, 'MODEL_OUTCOME_UNKNOWN', 'Unknown; no retry')
        with patch.object(qualify, 'student_complete', side_effect=unknown) as caller:
            with self.assertRaises(KbError):
                self.confirm()
            self.assertTrue(self.receipt()['model_called'])
            self.confirm()
        self.assertEqual(caller.call_count, 1)

    def test_known_pre_dispatch_denial_does_not_claim_a_model_call(self):
        exc = KbError(403, 'MODEL_BUDGET_REQUIRED', 'Blocked before dispatch')
        exc.dispatched = False
        with patch.object(qualify, 'student_complete', side_effect=exc):
            with self.assertRaises(KbError):
                self.confirm()
        self.assertFalse(self.qualification()['model_called'])
        self.assertFalse(self.receipt()['model_called'])
        self.assertEqual(self.receipt()['effects'][0]['state'], 'not_dispatched')

    def test_known_second_pre_dispatch_denial_keeps_first_completed_effect(self):
        exc = KbError(403, 'MODEL_BUDGET_REQUIRED', 'Blocked before second dispatch')
        exc.dispatched, exc.usage_status = False, 'none'
        with patch.object(qualify, 'student_complete', side_effect=['[]', exc]) as caller:
            with self.assertRaises(KbError):
                self.confirm()
            self.assertTrue(self.qualification()['model_called'])
            self.assertTrue(self.receipt()['model_called'])
            self.assertEqual([item['state'] for item in self.receipt()['effects']], ['completed', 'not_dispatched'])
            self.confirm()
        self.assertEqual(caller.call_count, 2)

    def test_abrupt_interruption_leaves_durable_unknown_and_blocks_replay(self):
        with patch.object(qualify, 'student_complete', side_effect=KeyboardInterrupt) as caller:
            with self.assertRaises(KeyboardInterrupt):
                self.confirm()
            self.assertEqual(self.receipt()['status'], 'running')
            self.assertEqual(self.receipt()['effects'][0]['state'], 'unknown')
            self.assertTrue(self.qualification()['model_called'])
            with self.assertRaises(KbError):
                self.confirm()
        self.assertEqual(caller.call_count, 1)

    def test_qualification_view_rechecks_rights(self):
        self.assertEqual(qualify._view(self.db, self.qid)['id'], self.qid)
        self.revoke()
        self.assert_source_blocked(lambda: qualify._view(self.db, self.qid))

    def test_success_keeps_two_effects_but_does_not_assign_mastery(self):
        with patch.object(qualify, 'student_complete', side_effect=['[]', self.answers()]) as caller:
            result = self.confirm()
        self.assertEqual(caller.call_count, 2)
        self.assertTrue(result['model_called'])
        self.assertEqual([item['state'] for item in self.receipt()['effects']], ['completed', 'completed'])
        self.assertEqual(self.db.execute('SELECT status FROM kb_competencies').fetchone()[0], 'partial')
        self.assertEqual(result['data']['verdict'], 'verified')  # Only the finite rubric, not mastery.

    def test_read_practice_rechecks_each_status_and_helper(self):
        self.assertIn('CLOSED_CARD', json.dumps(practice.read_practice(self.db, self.pid)))
        self.revoke()
        for status in ('completed', 'waiting_user', 'blocked', 'cancelled'):
            self.db.execute('UPDATE kb_practice SET status=?', (status,))
            self.db.commit()
            for helper in (practice.read_practice, practice._view, practice._practice):
                with self.subTest(status=status, helper=helper.__name__):
                    self.assert_source_blocked(lambda: helper(self.db, self.pid))

    def test_practice_result_reads_require_all_source_effects(self):
        for effect in ('read', 'retain', 'infer', 'derived'):
            with self.subTest(effect=effect):
                self.db.execute('UPDATE learning_rights SET effects_json=?',
                                (json.dumps([item for item in self.effects if item != effect]),))
                self.db.commit()
                self.assert_source_blocked(lambda: practice.read_practice(self.db, self.pid))

    def test_uuid_confirm_replay_cannot_return_cached_closed_cards(self):
        payload = {'nonce': self.nonce, 'expected_version': 1}
        result = {'data': practice.read_practice(self.db, self.pid)}
        self.db.execute('INSERT INTO kb_idempotency VALUES (?,?,?,?,?)',
                        ('practice.confirm:' + self.pid, self.key, digest(payload), json.dumps(result), self.stamp))
        self.db.commit()
        self.revoke()
        with patch('uchenik.kb.articles.refresh'):
            self.assert_source_blocked(lambda: practice.confirm_practice(self.db, self.pid, payload, self.key, 'human'))

    def test_queue_replay_cannot_return_cached_closed_cards(self):
        payload = {'competency_id': 'competency-unit'}
        self.db.execute('INSERT INTO kb_idempotency VALUES (?,?,?,?,?)',
                        ('practice.queue', self.key, digest(payload), json.dumps({'data': {'cards': ['CLOSED_CARD']}}), self.stamp))
        self.db.commit()
        self.revoke()
        with patch('uchenik.kb.articles.refresh'):
            self.assert_source_blocked(lambda: practice.queue_practice(self.db, payload, self.key, 'human'))

    def test_local_evaluator_revoke_blocks_result_file_and_completion(self):
        self.db.execute("UPDATE kb_practice SET status='waiting_user'")
        self.db.commit()
        def run(*args, **kwargs):
            self.revoke()
            return {'ok': True, 'isolation': 'ci_skip', 'batches': {}}
        with patch('uchenik.kb.articles.refresh'), \
             patch.object(practice, '_spec', return_value={'unit': True}), \
             patch.object(practice, 'held_out', return_value=[]), \
             patch.object(practice, 'run_job', side_effect=run), \
             patch.object(practice, '_write_result') as write:
            self.assert_source_blocked(lambda: practice.confirm_practice(
                self.db, self.pid, {'nonce': self.nonce, 'expected_version': 1}, self.key, 'human'))
        write.assert_not_called()

    def test_student_complete_preserves_dispatch_and_usage_metadata(self):
        from uchenik.provider_errors import ProviderError
        for dispatched, usage in ((True, 'unknown'), (False, 'none')):
            with self.subTest(dispatched=dispatched):
                exc = ProviderError(503, 'MODEL_OUTCOME_UNKNOWN', 'Safe diagnostic')
                exc.dispatched, exc.usage_status = dispatched, usage
                with patch.object(qualify, 'load_provider_route', return_value={'model': 'unit', 'base_url': 'https://provider.invalid'}), \
                     patch.object(dialogue, 'openai_complete', side_effect=exc):
                    with self.assertRaises(KbError) as caught:
                        qualify.student_complete([])
                self.assertEqual(caught.exception.dispatched, dispatched)
                self.assertEqual(caught.exception.usage_status, usage)
                self.assertNotIn('Повтори', caught.exception.next_action)


class PracticeHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='uchenik-practice-rights-')
        self.guards = ExitStack()
        self.guards.enter_context(patch.dict(os.environ, UCHENIK_HOME=self.temp.name, UCHENIK_VAULT='memory'))
        self.guards.enter_context(patch('socket.socket.connect', side_effect=AssertionError('Network forbidden')))
        self.guards.enter_context(patch.object(dialogue, 'require_model_start'))
        self.guards.enter_context(patch.object(dialogue, 'load_provider_route', return_value={'model': 'unit', 'base_url': 'https://provider.invalid'}))
        self.guards.enter_context(patch.object(dialogue, '_model_may_see', return_value=True))
        self.db = store.connect()
        store.add_document(self.db, 'method.txt', 'Метод учебного расчёта',
                           'Метод: выбор режима охлаждения.\n1. Измерить начальную температуру.\n'
                           '2. Сравнить её с порогом из условия.\n3. Выбрать разрешённый режим.\n'
                           'Критерии: результат содержит исходное измерение и выбранный режим.\n'
                           'Условия: только вымышленные учебные детали.\n'
                           'Ограничения: не оформлять реальные заказы и не выдумывать измерения.')
        self.db.commit()
        from uchenik.kb.articles import refresh
        refresh(self.db)
        self.skill = self.db.execute('SELECT * FROM kb_competencies').fetchone()
        self.task = 'Описание упражнения. ' * 200 + '\nFINAL_TASK_EXCEPTION: уточнить при пустом измерении.'
        store.add_turn(self.db, 'uchenik', self.task, True, context_id='practice-history')
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.guards.close()
        self.temp.cleanup()

    def invoke(self, competency_id):
        with patch.object(dialogue, 'openai_complete', return_value='Unit response, not inference') as boundary:
            result = dialogue.reply(self.db, 'Реши упражнение', context_id='practice-history', competency_id=competency_id)
        self.assertEqual(result['status'], 'completed')
        return boundary.call_args.args[3]

    def test_explicit_practice_delivers_complete_generated_task_history(self):
        messages = self.invoke(self.skill['public_id'])
        self.assertIn(self.task, [message['content'] for message in messages])

    def test_oversize_explicit_history_hits_existing_limit_without_reservation(self):
        from uchenik import model_policy
        store.add_turn(self.db, 'uchenik', 'я' * 500001 + 'FINAL_LIMIT_EXCEPTION', True,
                       context_id='practice-history')
        self.db.commit()
        public = {'model': 'unit', 'base_url': 'https://provider.invalid'}
        with patch('uchenik.settings.load_provider_route', return_value=public):
            preview = model_policy.prepare({'currency': 'supplier_managed', 'max_calls': 2,
                                            'hours': 1, 'local_materials': True})
            model_policy.confirm({'preview_id': preview['preview_id'], 'digest': preview['digest'],
                                  'accept_supplier_managed_costs': True})
            def boundary(base, key, model, messages, **kwargs):
                self.assertIn('FINAL_LIMIT_EXCEPTION', messages[-2]['content'])
                model_policy.reserve('dialogue.openai_complete', base, model, messages, purpose='dialogue')
                return 'Unexpected accepted oversize request'
            with patch.object(dialogue, 'openai_complete', side_effect=boundary) as complete:
                result = dialogue.reply(self.db, 'Реши упражнение', context_id='practice-history',
                                        competency_id=self.skill['public_id'])
            self.assertEqual(complete.call_count, 1)  # Only the patched local boundary.
            self.assertEqual(result['status'], 'blocked')
            self.assertFalse(result['model_called'])
            self.assertEqual(model_policy.status()['remaining_calls'], 2)
            with model_policy._db() as journal:
                self.assertEqual(journal.execute('SELECT count(*) FROM requests').fetchone()[0], 0)

    def test_ordinary_dialogue_keeps_existing_1500_character_contract(self):
        messages = self.invoke(None)
        self.assertIn(self.task[:1500], [message['content'] for message in messages])
        self.assertNotIn('FINAL_TASK_EXCEPTION', '\n'.join(message['content'] for message in messages))


if __name__ == '__main__':
    unittest.main()
