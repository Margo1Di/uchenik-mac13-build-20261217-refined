"""Одна очередь, существующие обработчики; модель и подтверждение не подменяются."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch

from uchenik import mcp_tasks, store, lifecycle, coursebook
from uchenik.kb import practice
from uchenik.kb.articles import refresh
from uchenik.kb.errors import KbError


class LocalHandlerQueueTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(mcp_tasks.stop_query_worker())
        mcp_tasks._QUERY_HALT.clear()
        self.temp = tempfile.TemporaryDirectory(prefix='uchenik-handler-')
        self.env = patch.dict(os.environ, UCHENIK_HOME=self.temp.name, UCHENIK_VAULT='memory')
        self.env.start()
        self.db = store.connect()
        self.release = threading.Event()
        self.no_model = patch('uchenik.dialogue.openai_complete', side_effect=AssertionError('Модель запрещена'))
        self.no_model.start()

    def tearDown(self):
        self.release.set()
        self.assertTrue(mcp_tasks.stop_query_worker())
        self.no_model.stop()
        self.db.close()
        self.env.stop()
        mcp_tasks._QUERY_HALT.clear()
        self.temp.cleanup()

    def wait(self, task_id, state):
        end = time.monotonic() + 5
        while time.monotonic() < end:
            result = mcp_tasks.task_status(task_id)
            if result['status'] == state:
                return result
            time.sleep(.01)
        self.fail(f'{state} не наступил: {result}')

    def skill(self, source='method.txt'):
        body = (Path(__file__).parent/'fixtures/lesson-card.md').read_text(encoding='utf-8')
        store.add_document(self.db, source, 'Проверка карточки', body)
        self.db.commit()
        refresh(self.db)
        return self.db.execute('SELECT * FROM kb_competencies').fetchone()

    def apply(self, skill):
        return mcp_tasks.submit_task({'intent': 'apply', 'competency_id': skill['public_id'],
                                     'cards': [{'id': 'N', 'title': 'Срок', 'source': 'урок', 'theses': ['один'], 'type': 'факт'}],
                                     'context_id': 'handler-context', 'idempotency_key': 'apply-test-key'})

    def test_import_runs_under_original_id_and_replay_does_not_duplicate(self):
        args = {'intent': 'learn', 'files': [{'name': 'lesson.txt', 'text': 'Очередноймаркер: проверяем вход.'}],
                'context_id': 'handler-context', 'idempotency_key': 'import-test-key'}
        made = mcp_tasks.submit_task(args)
        self.wait(made['task_id'], 'completed')
        result = mcp_tasks.get_result(made['task_id'])['result']
        self.assertEqual(result['task_id'], made['task_id'])
        self.assertEqual(result['saved'], 1)
        self.assertFalse(result['understanding_verified'])
        self.assertEqual(mcp_tasks.submit_task(args)['task_id'], made['task_id'])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], 1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM documents').fetchone()[0], 1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM schema_events WHERE kind=\'task.completed\'').fetchone()[0], 1)

    def test_import_and_task_rollback_together_on_event_fault(self):
        with patch.object(mcp_tasks, 'start_query_worker'):
            made = mcp_tasks.submit_task({'intent': 'learn', 'files': [{'name': 'lesson.txt', 'text': 'Не сохранять при сбое.'}]})
        original = lifecycle.append_event
        def fail(db, stream, kind, body, **kwargs):
            if kind == 'task.completed':
                raise RuntimeError('контролируемый отказ журнала')
            return original(db, stream, kind, body, **kwargs)
        with patch.object(lifecycle, 'append_event', side_effect=fail):
            mcp_tasks._run_local_handler(made['task_id'])
        self.assertEqual(mcp_tasks.task_status(made['task_id'])['status'], 'failed')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM documents').fetchone()[0], 0)
        self.assertIsNone(mcp_tasks.get_result(made['task_id'])['result'])

    def test_skill_reads_existing_method_does_not_install_or_change_status(self):
        skill = self.skill()
        made = mcp_tasks.submit_task({'intent': 'skill', 'competency_id': skill['public_id']})
        self.wait(made['task_id'], 'completed')
        result = mcp_tasks.get_result(made['task_id'])['result']
        self.assertEqual(result['competency']['steps'], json.loads(skill['steps_json']))
        self.assertFalse(result['installed_elsewhere'])
        fresh = self.db.execute('SELECT * FROM kb_competencies').fetchone()
        self.assertEqual(fresh['status'], skill['status'])
        self.assertEqual(fresh['version'], skill['version'])

    def test_apply_prepares_same_task_and_machine_cannot_confirm(self):
        skill = self.skill()
        made = self.apply(skill)
        pending = self.wait(made['task_id'], 'waiting_user')
        result = mcp_tasks.get_result(made['task_id'])['result']
        self.assertEqual(result['task_id'], made['task_id'])
        row = self.db.execute('SELECT * FROM kb_practice').fetchone()
        self.assertEqual(row['task_id'], made['task_id'])
        self.assertEqual(row['context_id'], 'handler-context')
        with self.assertRaises(KbError) as denied:
            practice.confirm_practice(self.db, row['public_id'],
                                      {'nonce': result['data']['confirmation'], 'expected_version': 1, 'scope_id': 'local', 'budget_id': '0'},
                                      str(uuid.uuid4()), 'machine')
        self.assertEqual(denied.exception.status, 403)
        self.assertEqual(mcp_tasks.resume_task(made['task_id'], pending['version'])['error'], 'CONFLICT')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM kb_practice').fetchone()[0], 1)

    def test_cancel_waiting_practice_invalidates_confirmation(self):
        made = self.apply(self.skill())
        pending = self.wait(made['task_id'], 'waiting_user')
        prepared = mcp_tasks.get_result(made['task_id'])['result']
        cancelled = mcp_tasks.cancel_task(made['task_id'], pending['version'])
        self.assertEqual(cancelled['status'], 'cancelled')
        row = self.db.execute('SELECT * FROM kb_practice').fetchone()
        self.assertEqual(row['status'], 'cancelled')
        self.assertIsNone(row['nonce_hash'])
        with self.assertRaises(KbError):
            practice.confirm_practice(self.db, row['public_id'],
                                      {'nonce': prepared['data']['confirmation'], 'expected_version': 1, 'budget_id': '0'},
                                      str(uuid.uuid4()), 'human')

    def test_human_confirmation_completes_original_task_and_preserves_metadata(self):
        made = self.apply(self.skill())
        pending = self.wait(made['task_id'], 'waiting_user')
        prepared = mcp_tasks.get_result(made['task_id'])['result']
        done = practice.confirm_practice(self.db, prepared['data']['id'],
                                        {'nonce': prepared['data']['confirmation'], 'expected_version': 1, 'budget_id': '0', 'scope_id': 'local'},
                                        str(uuid.uuid4()), 'human')
        self.assertEqual(done['task_id'], made['task_id'])
        state = mcp_tasks.task_status(made['task_id'])
        self.assertEqual(state['status'], 'completed')
        self.assertGreater(state['version'], pending['version'])
        self.assertEqual(state['context_id'], 'handler-context')
        result = mcp_tasks.get_result(made['task_id'])['result']
        self.assertIn('runs', result['result'])
        self.assertFalse(result['model_called'])

    def test_skill_source_revocation_blocks_cached_result(self):
        origin = 'https://school.example/course'
        grant = coursebook.grant_rights(self.db, {'source_scope': {'origin': origin},
                'effects': ['read', 'retain', 'infer', 'derived'], 'purpose': 'Контрольная практика', 'evidence_refs': ['fixture']},
                str(uuid.uuid4()), 'human')['data']['id']
        skill = self.skill('course:' + grant + ':' + origin)
        made = mcp_tasks.submit_task({'intent': 'skill', 'competency_id': skill['public_id']})
        self.wait(made['task_id'], 'completed')
        coursebook.revoke_rights(self.db, grant, {'expected_version': 1}, str(uuid.uuid4()), 'human')
        self.assertEqual(mcp_tasks.get_result(made['task_id'])['error'], 'SOURCE_FORBIDDEN')

    def test_inputs_cannot_carry_paths_roles_or_unbounded_files(self):
        invalid = [
            {'intent': 'learn'},
            {'intent': 'learn', 'files': [{'name': '../secret', 'text': 'x'}]},
            {'intent': 'learn', 'files': [{'name': 'session:forged', 'text': 'x'}]},
            {'intent': 'learn', 'files': [{'name': 'a', 'text': 'x' * 800001}]},
            {'intent': 'skill', 'competency_id': 'forged'},
            {'intent': 'query', 'query': 'x', 'files': []},
            {'intent': 'apply', 'competency_id': str(uuid.uuid4()), 'cards': [{'command': 'exit'}]},
            {'intent': 'apply', 'competency_id': str(uuid.uuid4()), 'cards': [], 'actor': 'human'},
        ]
        with patch.object(mcp_tasks, 'start_query_worker') as worker:
            for args in invalid:
                with self.subTest(args=str(args)[:100]), self.assertRaises(KbError):
                    mcp_tasks.submit_task(args)
            worker.assert_not_called()

    def test_runtime_stop_waits_for_handler_then_rolls_back_before_ack(self):
        from uchenik import learn
        real = learn.import_files
        entered = threading.Event()
        def slow(*args, **kwargs):
            result = real(*args, **kwargs)
            entered.set()
            if not self.release.wait(5):
                raise RuntimeError('Контрольная задержка не освобождена')
            return result
        with patch.object(learn, 'import_files', side_effect=slow):
            made = mcp_tasks.submit_task({'intent': 'learn', 'files': [{'name': 'a.txt', 'text': 'Остановить до commit'}]})
            self.assertTrue(entered.wait(3))
            self.assertFalse(mcp_tasks.stop_query_worker(timeout=.01))
            self.release.set()
            self.assertTrue(mcp_tasks.stop_query_worker())
        self.assertEqual(mcp_tasks.task_status(made['task_id'])['status'], 'cancelled')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM documents').fetchone()[0], 0)

    def test_retry_creates_child_and_keeps_original_result(self):
        made = mcp_tasks.submit_task({'intent': 'learn', 'files': [{'name': 'a.txt', 'text': 'Один текст'}]})
        done = self.wait(made['task_id'], 'completed')
        original = mcp_tasks.get_result(made['task_id'])['result']
        child = mcp_tasks.resume_task(made['task_id'], done['version'])
        self.assertNotEqual(child['task_id'], made['task_id'])
        self.assertEqual(child['parent_task_id'], made['task_id'])
        self.wait(child['task_id'], 'completed')
        self.assertEqual(mcp_tasks.get_result(made['task_id'])['result'], original)
        retried = mcp_tasks.get_result(child['task_id'])['result']
        self.assertEqual(retried['duplicates'], 1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM documents').fetchone()[0], 1)

    def test_restart_does_not_repeat_potential_local_effect(self):
        with patch.object(mcp_tasks, 'start_query_worker'):
            made = mcp_tasks.submit_task({'intent': 'learn', 'files': [{'name': 'a.txt', 'text': 'Текст'}]})
        self.db.execute("UPDATE tasks SET status='running' WHERE id=?", (made['task_id'],))
        self.db.commit()
        result = lifecycle.recover_tasks(self.db)
        self.assertIn(made['task_id'], result['reconcile'])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM documents').fetchone()[0], 0)
