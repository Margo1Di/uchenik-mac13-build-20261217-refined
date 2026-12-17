"""Короткий разбор на синтетических данных; сеть и внешние модели запрещены."""
import hashlib
import json
import socket
import threading
from contextlib import ExitStack
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from test_agent_learning_integration import AgentLearningIntegrationTests as Fixture
from uchenik import agent_runtime, model_policy, program
from uchenik.agent_tools import LearningTools
from uchenik.lesson_summary import compact_material, _parse
from uchenik.lifecycle import append_event
from uchenik.settings import load_provider_route


class LessonPipelineTests(TestCase):
    budget = Fixture.budget
    setUp = Fixture.setUp
    tearDown = Fixture.tearDown
    event = Fixture.event
    frame = Fixture.frame

    def payload(self, *, bad=False, two=False):
        body = self.db.execute('SELECT body FROM documents WHERE id=?', (self.document,)).fetchone()[0]
        method = {'title': 'Проверка источника', 'when': 'Перед ответом', 'limitations': 'Истинность не доказана',
                  'inputs': 'Текст', 'steps': ['Проверь источник'], 'criteria': ['Есть источник'],
                  'example': 'Пример из урока не предоставлен', 'evidence': [{'start': 0, 'quote': body[:22]}]}
        if bad:
            method['evidence'][0]['quote'] = 'ЭТОГО НЕТ В ИСТОЧНИКЕ'
        methods = [method]
        if two:
            methods = [dict(method, title='Подтверждённый', evidence=[{'start': 0, 'quote': body[:22]}]), method]
        return {'summary': 'Главное: проверять источник, не выдумывать недостающее.', 'priority_marks': [], 'methods': methods}

    def run_summary(self, answers, *, calls=5, marks=False):
        text = self.db.execute('SELECT body FROM documents WHERE id=?', (self.document,)).fetchone()[0]
        original_status = model_policy.status
        self.calls = []
        owner = self
        class Client:
            def __init__(self, *args, **kwargs):
                self.requests = 0
                owner.client_options = kwargs
            def create(self, **kwargs):
                owner.calls.append(kwargs)
                self.requests += 1
                item = answers[len(owner.calls)-1]
                if callable(item):
                    item = item()
                if isinstance(item, Exception):
                    item.dispatched = True
                    raise item
                return SimpleNamespace(id='msg_test', type='message', role='assistant', model=load_provider_route()['model'],
                    stop_reason='end_turn', content=[SimpleNamespace(type='text', text=json.dumps(item, ensure_ascii=False))])
        def status():
            return {**original_status(), 'remaining_calls': max(0, calls - len(self.calls))}
        with patch('uchenik.agent_runtime.enabled', return_value=True), \
             patch('uchenik.agent_runtime.PolicyClient', Client), patch('uchenik.model_policy.status', side_effect=status):
            return program._summarize(text, binding=self.binding)

    def test_one_request_verifies_and_saves_method_and_reuses_completed(self):
        result = self.run_summary([self.payload()])
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(result['saved_methods']), 1)
        self.assertEqual(self.client_options['call_limit'], 2)
        self.assertTrue(self.client_options['short_lesson'])
        self.assertNotIn('read_lesson', json.dumps(self.calls[0]['messages']))
        self.assertEqual(self.calls[0]['max_tokens'], 4096)
        self.assertEqual(self.calls[0]['output_config'], {'effort': 'low'})
        self.assertEqual(self.calls[0]['system'][-1]['cache_control'], {'type': 'ephemeral'})
        again = self.run_summary([])
        self.assertTrue(again['resumed_without_model'])
        self.assertFalse(again['model_called'])
        self.assertEqual(self.calls, [])

    def test_second_request_only_repairs_invalid_quotes_and_prefix_is_stable(self):
        bad = self.payload(bad=True, two=True)
        fixed = {'methods': [self.payload()['methods'][0]]}
        result = self.run_summary([bad, fixed])
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(result['saved_methods']), 2)
        self.assertEqual(self.calls[0]['system'], self.calls[1]['system'])
        self.assertEqual(self.calls[0]['messages'][0], self.calls[1]['messages'][0])
        repair = self.calls[1]['messages'][-1]['content']
        self.assertNotIn('Подтверждённый', repair)
        self.assertIn('ЭТОГО НЕТ', repair)

    def test_no_remaining_call_preserves_summary_and_valid_methods(self):
        result = self.run_summary([self.payload(bad=True, two=True)], calls=1)
        self.assertEqual(result['status'], 'partial', result)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(result['saved_methods']), 1)
        self.assertTrue(result['text'])
        self.assertTrue(self.db.execute("SELECT 1 FROM schema_events WHERE kind='lesson.understanding.chunk'").fetchone())

    def test_repair_failure_does_not_lose_committed_progress_or_retry(self):
        result = self.run_summary([self.payload(bad=True, two=True), ValueError('synthetic')])
        self.assertEqual(result['status'], 'partial', result)
        self.assertTrue(result['model_called'])
        self.assertEqual(len(result['saved_methods']), 1)
        self.assertEqual(len(self.calls), 2)
        retry = self.run_summary([])
        self.assertEqual(retry['status'], 'partial', retry)
        self.assertEqual(self.calls, [])
        count = self.db.execute("SELECT count(*) FROM schema_events WHERE kind='agent.method.saved'").fetchone()[0]
        self.assertEqual(count, 1)

    def test_started_without_result_allows_explicit_attempt(self):
        text = self.db.execute('SELECT body FROM documents WHERE id=?', (self.document,)).fetchone()[0]
        stream = 'lesson.session:' + self.session + ':agent:' + hashlib.sha256(text.encode()).hexdigest()
        append_event(self.db, stream, 'lesson.agent.started', {'automatic_retry': False})
        result = self.run_summary([self.payload()])
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(len(self.calls), 1)

    def test_unknown_expense_blocks_new_attempt(self):
        original = model_policy.status
        with patch('uchenik.model_policy.status', side_effect=lambda: {**original(), 'unknown_requests': 1}), \
             patch('uchenik.agent_runtime.enabled', return_value=True), \
             patch('uchenik.agent_runtime.PolicyClient', side_effect=AssertionError('no model')):
            text = self.db.execute('SELECT body FROM documents WHERE id=?', (self.document,)).fetchone()[0]
            result = program._summarize(text, binding=self.binding)
        self.assertEqual(result['status'], 'blocked')
        self.assertFalse(result['model_called'])

    def test_busy_is_not_started_twice(self):
        agent_runtime._LOCK.acquire()
        try:
            result = self.run_summary([])
            self.assertEqual(result['status'], 'blocked')
            self.assertFalse(self.calls)
        finally:
            agent_runtime._LOCK.release()

    def test_revoked_source_never_calls_model(self):
        from uchenik import coursebook
        import uuid
        coursebook.revoke_rights(self.db, self.rights, {'expected_version': 1}, str(uuid.uuid4()), 'human')
        result = self.run_summary([])
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(self.calls, [])

    def test_quotes_and_json_are_strict(self):
        body = self.db.execute('SELECT body FROM documents WHERE id=?', (self.document,)).fetchone()[0]
        self.assertTrue(json.loads(self.tools.verify_quote(self.document, 0, body[:10]))['matches_source_text'])
        self.assertFalse(json.loads(self.tools.verify_quote(self.document, 1, body[:10]))['matches_source_text'])
        self.assertFalse(json.loads(self.tools.verify_quote(self.document, 10000, 'нет'))['matches_source_text'])
        for answer in ('```json\n{}\n```', '{"summary":"x","summary":"y","methods":[],"priority_marks":[]}', '{}'):
            with self.assertRaises(ValueError):
                _parse(answer, 0)
        with self.assertRaises(ValueError):
            self.tools.verify_quote(self.document, True, 'текст')

    def test_full_supplied_text_not_pointers_or_partial(self):
        row = self.db.execute('SELECT * FROM documents WHERE id=?', (self.document,)).fetchone()
        self.tools.refs.append({'document_id': self.document, 'sha256': row['sha256']})
        self.assertFalse(self.tools._full(self.document, len(row['body'])))
        with self.assertRaises(ValueError):
            self.tools.register_supplied(self.document, row['body'][:10])
        self.tools.register_supplied(self.document, row['body'])
        read = json.loads(self.tools.read_material(self.document, 0))
        self.assertTrue(read['already_in_context'])
        self.assertTrue(read['full_read'])
        self.db.execute('UPDATE documents SET body=? WHERE id=?', ('подмена', self.document))
        self.db.commit()
        with self.assertRaises(ValueError):
            self.tools.register_supplied(self.document, 'подмена')

    def test_prompt_size_one_and_twenty_five_minutes_and_no_metadata(self):
        sizes = []
        for minutes in (1, 25):
            phrases = ['Сначала проверь исходник, затем запиши вывод.'] * (minutes * 15)
            text, cursor, refs = ' '.join(phrases), 0, []
            for index, phrase in enumerate(phrases):
                refs.append({'transcript_start': cursor, 'transcript_end': cursor + len(phrase),
                    'start_seconds': index * 4, 'end_seconds': index * 4 + 4,
                    'event_sha256': 'TECHNICAL_HASH', 'session_id': 'TECHNICAL_UUID'})
                cursor += len(phrase) + 1
            compact = compact_material(text, refs, [{'label': 'Вот это сохрани', 'text': 'Проверка',
                'event_id': 999, 'sha256': 'TECHNICAL_HASH', 'path': 'PRIVATE_PATH'}])
            self.assertEqual(compact.count(phrases[0]), len(phrases))
            for marker in ('TECHNICAL_HASH', 'TECHNICAL_UUID', 'PRIVATE_PATH', 'event_id'):
                self.assertNotIn(marker, compact)
            sizes.append({'minutes': minutes, 'chars': len(compact), 'utf8_bytes': len(compact.encode())})
        self.assertLess(sizes[1]['chars'], sizes[0]['chars'] * 27)
        print('PROMPT_SIZE', json.dumps(sizes))

    def test_three_reduced_frames_prioritize_mark_and_hide_frame_metadata(self):
        import base64
        import io
        from pathlib import Path
        from PIL import Image
        self.budget(vision=True)
        folder = Path(self.temp.name) / 'captures'
        folder.mkdir()
        frames = []
        for index in range(5):
            target = io.BytesIO()
            Image.new('RGB', (1000, 800), (index * 40, 30, 50)).save(target, 'PNG')
            raw = target.getvalue()
            frame = {'name': f'urok-choice-{index}.png', 'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
            (folder / frame['name']).write_bytes(raw)
            self.event('capture.frame', {'frame': frame})
            frames.append(frame)
        self.event('lesson.moment', {'label': 'Важно', 'text': 'Правило', 'frame': frames[-1]})
        payload = self.payload()
        payload['priority_marks'] = [{'mark': 1, 'meaning': 'Проверить источник'}]
        result = self.run_summary([payload])
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(result['frames_analyzed'], [frames[i]['sha256'] for i in (4, 0, 2)])
        content = self.calls[0]['messages'][0]['content']
        images = [item for item in content if item['type'] == 'image']
        self.assertEqual(len(images), 3)
        for image in images:
            raw = base64.b64decode(image['source']['data'])
            self.assertLessEqual(len(raw), 200000)
            with Image.open(io.BytesIO(raw)) as actual:
                self.assertLessEqual(max(actual.size), 640)
        for frame in frames:
            self.assertNotIn(frame['name'], json.dumps(content))
            self.assertNotIn(frame['sha256'], json.dumps(content))

    def test_corrupt_frame_prevents_dispatch(self):
        self.budget(vision=True)
        _, path = self.frame()
        path.write_bytes(b'changed')
        result = self.run_summary([])
        self.assertNotEqual(result['status'], 'completed')
        self.assertEqual(self.calls, [])

    def test_known_block_without_response_can_be_explicitly_retried(self):
        first = self.run_summary([ValueError('known failure')])
        self.assertEqual(first['status'], 'failed')
        result = self.run_summary([self.payload()])
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(len(self.calls), 1)

    def test_revoked_financial_grant_after_first_response_prevents_save(self):
        def revoke():
            model_policy.revoke()
            return self.payload()
        result = self.run_summary([revoke])
        self.assertEqual(result['status'], 'blocked', result)
        self.assertEqual(len(self.calls), 1)
        self.assertIsNone(self.db.execute("SELECT 1 FROM schema_events WHERE kind='agent.method.saved'").fetchone())

    def test_invalid_repair_cannot_replace_method_and_cannot_trigger_third_call(self):
        wrong = self.payload()
        wrong['methods'][0]['title'] = 'Подменённый метод'
        result = self.run_summary([self.payload(bad=True, two=True), {'methods': wrong['methods']}])
        self.assertEqual(result['status'], 'partial', result)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(result['saved_methods']), 1)
        self.assertTrue(result['unverified_methods'])
        self.assertEqual(self.run_summary([])['status'], 'partial')
        self.assertEqual(self.calls, [])

    def test_cli_route_uses_only_restricted_cli_not_compatible_api(self):
        from uchenik.connection_settings import save
        save({'connection': {'mode': 'subscription_cli', 'cli_tool': 'claude', 'model': 'claude-opus-5-5'}})
        self.budget(vision=False)
        text = self.db.execute('SELECT body FROM documents WHERE id=?', (self.document,)).fetchone()[0]
        def cli(route, messages, tools, authorized, **kwargs):
            authorized()
            self.assertTrue(kwargs['short_lesson'])
            self.assertNotIn('cache_control', json.dumps(messages))
            self.assertTrue(all(isinstance(m['content'], str) for m in messages))
            return json.dumps(self.payload()), SimpleNamespace(requests=1)
        with patch('uchenik.agent_cli.run_cli', side_effect=cli) as run, \
             patch('uchenik.dialogue.openai_complete', side_effect=AssertionError('WRONG_TRANSPORT')):
            result = program._summarize(text, binding=self.binding)
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(run.call_count, 1)

    def test_restart_after_method_commit_before_receipt_does_not_duplicate_method(self):
        original = LearningTools.save_method
        def committed_then_interrupted(tools, *args, **kwargs):
            original(tools, *args, **kwargs)
            raise OSError('synthetic interruption after commit')
        with patch.object(LearningTools, 'save_method', committed_then_interrupted):
            first = self.run_summary([self.payload()])
        self.assertEqual(first['status'], 'partial', first)
        retry = self.run_summary([])
        self.assertEqual(retry['status'], 'completed', retry)
        self.assertEqual(self.calls, [])
        self.assertEqual(len(retry['saved_methods']), 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM schema_events WHERE kind='agent.method.saved'").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM schema_events WHERE kind='lesson.understanding.chunk'").fetchone()[0], 1)

    def test_changed_marks_do_not_reuse_saved_response_or_make_another_call(self):
        first = self.run_summary([self.payload()])
        self.assertEqual(first['status'], 'completed', first)
        self.event('lesson.moment', {'label': 'Новое', 'text': 'Новая пометка'})
        result = self.run_summary([])
        self.assertNotEqual(result['status'], 'completed')
        self.assertEqual(self.calls, [])

    def test_output_limit_matches_existing_grant(self):
        for limit in (4096, 8192, 12000):
            preview = model_policy.prepare({'currency': 'supplier_managed', 'max_calls': 2, 'hours': 1,
                'max_output_tokens': limit, 'local_materials': True, 'vision': False,
                'lesson_summary': True, 'lesson_processing_version': 2})
            model_policy.confirm({'preview_id': preview['preview_id'], 'digest': preview['digest'], 'accept_supplier_managed_costs': True})
            estimate = model_policy.validate_request(load_provider_route(), [{'role': 'user', 'content': 'Тест'}], purpose='lesson_summary')
            self.assertEqual(estimate['max_output_tokens'], limit)
            with self.assertRaises(model_policy.ModelStartDenied):
                model_policy.validate_request(load_provider_route(), [{'role': 'user', 'content': 'Тест'}], purpose='lesson_summary', max_output_tokens=limit + 1)

# Не собирать импортированный класс-фикстуру повторно как набор тестов.
del Fixture
