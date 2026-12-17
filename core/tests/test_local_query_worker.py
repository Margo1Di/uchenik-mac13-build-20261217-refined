"""Настоящий локальный SQLite/FTS worker; задержки/отказы отдельно помечены fault injection."""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch

from uchenik import mcp_tasks, store, lifecycle, coursebook
from uchenik.kb.errors import KbError


class LocalQueryWorkerTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(mcp_tasks.stop_query_worker())
        mcp_tasks._QUERY_HALT.clear()  # Новая изолированная инстанция только для теста.
        self.temp = tempfile.TemporaryDirectory(prefix='uchenik-query-test-')
        self.env = patch.dict(os.environ, UCHENIK_HOME=self.temp.name, UCHENIK_VAULT='memory')
        self.env.start()
        self.db = store.connect()
        store.add_document(self.db, 'lesson.txt', 'Локальный урок', 'Локальныймаркер: контрольный порог семнадцать.')
        self.db.commit()
        self.release = threading.Event()

    def tearDown(self):
        self.release.set()
        stopped = mcp_tasks.stop_query_worker()
        self.db.close()
        self.env.stop()
        mcp_tasks._QUERY_HALT.clear()
        self.temp.cleanup()
        self.assertTrue(stopped)

    def submit(self, **updates):
        return mcp_tasks.submit_task({'intent': 'query', 'query': 'Локальныймаркер', 'context_id': 'worker-test', **updates})

    def wait(self, task_id, state):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = mcp_tasks.task_status(task_id)
            if result['status'] == state:
                return result
            time.sleep(.01)
        self.fail(f'Ожидалось {state}, получено {result}')

    def turns(self):
        return self.db.execute("SELECT role,body FROM turns WHERE context_id='worker-test' ORDER BY id").fetchall()

    def slow_search(self):
        entered = threading.Event()
        real = store.search
        def slow(db, query, **kwargs):
            hits = real(db, query, **kwargs)
            entered.set()
            if not self.release.wait(5):
                raise RuntimeError('Контрольная задержка не освобождена')
            return hits
        return entered, slow

    def test_real_fts_result_history_and_idempotent_replay(self):
        with patch('uchenik.dialogue.openai_complete', side_effect=AssertionError('Модель запрещена')):
            made = self.submit(idempotency_key='local-query-key')
            done = self.wait(made['task_id'], 'completed')
            result = mcp_tasks.get_result(made['task_id'])['result']
            self.assertIn('семнадцать', result['answer'])
            self.assertEqual(result['hits'][0]['source'], 'lesson.txt')
            self.assertFalse(result['model_called'])
            self.assertEqual(len(self.turns()), 2)
            self.assertEqual(self.submit(idempotency_key='local-query-key')['task_id'], made['task_id'])
            self.assertEqual(len(self.turns()), 2)
            self.assertGreater(done['version'], 1)

    def test_active_cancel_is_not_ack_until_search_returns(self):
        entered, slow = self.slow_search()
        with patch.object(store, 'search', side_effect=slow):
            made = self.submit()
            self.assertTrue(entered.wait(3))
            current = mcp_tasks.task_status(made['task_id'])
            pending = mcp_tasks.cancel_task(made['task_id'], current['version'])
            self.assertEqual(pending['status'], 'cancelling')
            self.assertFalse(pending['done'])
            self.assertEqual(mcp_tasks.get_result(made['task_id'])['error'], 'NOT_READY')
            self.assertEqual(self.turns(), [])
            self.release.set()
            self.wait(made['task_id'], 'cancelled')
        self.assertIsNone(mcp_tasks.get_result(made['task_id'])['result'])
        self.assertEqual(self.turns(), [])

    def test_stale_cancel_does_not_interrupt_worker(self):
        entered, slow = self.slow_search()
        with patch.object(store, 'search', side_effect=slow):
            made = self.submit()
            self.assertTrue(entered.wait(3))
            self.assertEqual(mcp_tasks.cancel_task(made['task_id'], 1)['error'], 'CONFLICT')
            self.assertFalse(mcp_tasks._QUERY_ACTIVE[1].is_set())
            self.release.set()
            self.wait(made['task_id'], 'completed')
        self.assertEqual(len(self.turns()), 2)

    def course_source(self):
        origin = 'https://school.example/course'
        rights = coursebook.grant_rights(self.db, {'source_scope': {'origin': origin},
            'effects': ['read', 'retain'], 'purpose': 'Контрольный тест',
            'evidence_refs': ['synthetic-owner-consent']}, str(uuid.uuid4()), 'human')['data']['id']
        source = 'course:' + rights + ':' + origin
        store.add_document(self.db, source, 'Разрешённый курс', 'Локальныймаркер: учебное правило.')
        self.db.commit()
        return source, rights

    def test_revocation_before_persistence_discards_answer_and_turns(self):
        source, rights = self.course_source()
        entered, slow = self.slow_search()
        with patch.object(store, 'search', side_effect=slow):
            made = self.submit(source_refs=[source])
            self.assertTrue(entered.wait(3))
            coursebook.revoke_rights(self.db, rights, {'expected_version': 1}, str(uuid.uuid4()), 'human')
            self.release.set()
            self.wait(made['task_id'], 'blocked')
        self.assertEqual(self.turns(), [])
        self.assertIsNone(mcp_tasks.get_result(made['task_id'])['result'])

    def test_scoped_query_filters_before_limit(self):
        for index in range(12):
            store.add_document(self.db, 'other.txt', 'Локальныймаркер', f'Локальныймаркер Локальныймаркер {index}')
        self.db.commit()
        made = self.submit(source_refs=['lesson.txt'])
        self.wait(made['task_id'], 'completed')
        hits = mcp_tasks.get_result(made['task_id'])['result']['hits']
        self.assertEqual([hit['source'] for hit in hits], ['lesson.txt'])

    def test_sqlite_failure_is_failed_not_empty_completed_answer(self):
        with patch.object(store, 'search', side_effect=sqlite3.OperationalError('synthetic read fault')):
            made = self.submit()
            self.wait(made['task_id'], 'failed')
        self.assertIsNone(mcp_tasks.get_result(made['task_id'])['result'])
        self.assertEqual(self.turns(), [])

    def test_result_event_fault_rolls_back_history_and_result(self):
        with patch.object(mcp_tasks, 'start_query_worker'):
            made = self.submit()
        real = lifecycle.append_event
        def event(db, stream, kind, body, **kwargs):
            if kind == 'task.completed':
                raise ValueError('synthetic journal fault')
            return real(db, stream, kind, body, **kwargs)
        with patch.object(lifecycle, 'append_event', side_effect=event):
            mcp_tasks._run_query(made['task_id'])
        self.assertEqual(self.turns(), [])
        self.assertEqual(mcp_tasks.task_status(made['task_id'])['status'], 'failed')
        self.assertIsNone(json.loads(self.db.execute('SELECT detail FROM tasks WHERE id=?', (made['task_id'],)).fetchone()[0])['result'])

    def test_retry_has_child_attempt_and_preserves_original(self):
        with patch.object(store, 'search', side_effect=sqlite3.OperationalError('synthetic read fault')):
            made = self.submit()
            failed = self.wait(made['task_id'], 'failed')
        child = mcp_tasks.resume_task(made['task_id'], failed['version'])
        self.assertNotEqual(child['task_id'], made['task_id'])
        self.assertEqual(child['parent_task_id'], made['task_id'])
        self.assertEqual(child['attempt'], 2)
        self.wait(child['task_id'], 'completed')
        self.assertEqual(mcp_tasks.task_status(made['task_id'])['status'], 'failed')
        self.assertEqual(len(self.turns()), 2)

    def test_stop_timeout_does_not_ack_or_restart_worker(self):
        entered, slow = self.slow_search()
        with patch.object(store, 'search', side_effect=slow):
            made = self.submit()
            self.assertTrue(entered.wait(3))
            self.assertFalse(mcp_tasks.stop_query_worker(timeout=.01))
            worker = mcp_tasks._QUERY_THREAD
            mcp_tasks.start_query_worker()
            self.assertIs(mcp_tasks._QUERY_THREAD, worker)
            self.assertTrue(mcp_tasks._QUERY_HALT.is_set())
            with self.assertRaises(KbError):
                self.submit()
            self.release.set()
            self.assertTrue(mcp_tasks.stop_query_worker())
        self.assertEqual(mcp_tasks.task_status(made['task_id'])['status'], 'cancelled')
        self.assertEqual(self.turns(), [])

    def test_recovery_only_runs_safe_local_query_not_unknown_or_general(self):
        with patch.object(mcp_tasks, 'start_query_worker'):
            safe = self.submit()['task_id']
            unknown = self.submit()['task_id']
            general = mcp_tasks.submit_task({'intent': 'unsupported-action'})['task_id']
        for task in (safe, unknown):
            row = self.db.execute('SELECT detail FROM tasks WHERE id=?', (task,)).fetchone()
            detail = json.loads(row[0])
            if task == unknown:
                detail['unknown_outcome'] = True
            self.db.execute("UPDATE tasks SET status='running',detail=? WHERE id=?", (json.dumps(detail), task))
        self.db.commit()
        recovered = lifecycle.recover_tasks(self.db)
        self.assertIn(safe, recovered['requeued'])
        self.assertIn(unknown, recovered['reconcile'])
        mcp_tasks.start_query_worker()
        self.wait(safe, 'completed')
        self.assertEqual(mcp_tasks.task_status(unknown)['status'], 'reconcile')
        self.assertEqual(mcp_tasks.task_status(general)['status'], 'queued')

    def test_schema_and_payload_reject_unsupported_or_mixed_effects(self):
        from uchenik import mcp_http
        tool = next(t for t in mcp_http._tools() if t['name'] == 'uchenik_submit_task')
        self.assertIn('query', tool['inputSchema']['properties'])
        self.assertFalse(tool['inputSchema']['additionalProperties'])
        for args in ({'intent': 'query'}, {'intent': 'learn', 'query': 'x'},
                     {'intent': 'query', 'query': 'x', 'role': 'human'},
                     {'intent': 'query', 'query': 'x', 'grant': 'forged'}):
            with self.assertRaises(KbError):
                mcp_http._call('uchenik_submit_task', args)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], 0)

    def test_blocked_cleaned_query_can_be_cancelled_without_missing_worker(self):
        source, rights = self.course_source()
        coursebook.revoke_rights(self.db, rights, {'expected_version': 1}, str(uuid.uuid4()), 'human')
        made = self.submit(source_refs=[source])
        blocked = self.wait(made['task_id'], 'blocked')
        cancelled = mcp_tasks.cancel_task(made['task_id'], blocked['version'])
        self.assertEqual(cancelled['status'], 'cancelled')
        self.assertIsNone(mcp_tasks.get_result(made['task_id'])['result'])
        self.assertEqual(self.turns(), [])

    def test_cancel_interrupts_actual_sqlite_computation(self):
        entered = threading.Event()
        def computation(db, query, **kwargs):
            entered.set()
            db.execute('WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n WHERE x<1000000000) SELECT sum(x) FROM n').fetchone()
            self.fail('Контрольное вычисление должно быть прервано через SQLite progress handler')
        with patch.object(store, 'search', side_effect=computation):
            made = self.submit()
            self.assertTrue(entered.wait(3))
            current = mcp_tasks.task_status(made['task_id'])
            pending = mcp_tasks.cancel_task(made['task_id'], current['version'])
            self.assertEqual(pending['status'], 'cancelling')
            self.wait(made['task_id'], 'cancelled')
        self.assertEqual(self.turns(), [])

    def test_runtime_stop_without_worker_ack_has_no_cleanup_receipt(self):
        from http.server import ThreadingHTTPServer
        import http.client
        from uchenik.server import Handler
        from uchenik.auth import token_for
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        connection = http.client.HTTPConnection('127.0.0.1', server.server_address[1], timeout=3)
        before = self.db.execute("SELECT COUNT(*) FROM schema_events WHERE kind='runtime.stopping'").fetchone()[0]
        try:
            with patch.object(mcp_tasks, 'stop_query_worker', return_value=False), patch('uchenik.server.stop_media', return_value={'status': 'completed'}):
                connection.request('POST', '/v1/runtime/stop', json.dumps({'confirmation': True}),
                    {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token_for('human')})
                response = connection.getresponse()
                payload = json.loads(response.read())
                self.assertEqual(response.status, 202)
                self.assertEqual(payload['status'], 'stopping')
                self.assertFalse(payload.get('schema_version') == 1 and payload.get('status') == 'stopping')
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM schema_events WHERE kind='runtime.stopping'").fetchone()[0], before)
        finally:
            connection.close()
            server.shutdown()
            server.server_close()
            thread.join(3)

    def test_mcp_cancel_requires_current_version(self):
        from uchenik import mcp_http
        made = mcp_tasks.submit_task({'intent': 'general controlled task'})
        with self.assertRaises(KbError):
            mcp_http._call('uchenik_cancel_task', {'task_id': made['task_id']})
        self.assertEqual(mcp_http._call('uchenik_cancel_task', {'task_id': made['task_id'], 'expected_version': 2})['error'], 'CONFLICT')
        self.assertEqual(mcp_tasks.task_status(made['task_id'])['status'], 'queued')
        self.assertEqual(mcp_http._call('uchenik_cancel_task', {'task_id': made['task_id'], 'expected_version': 1})['status'], 'cancelled')

    def test_mcp_dialog_history_and_task_rollback_together(self):
        from uchenik import mcp_http
        before = self.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0]
        with patch.object(lifecycle, 'append_event', side_effect=ValueError('synthetic task journal fault')):
            with self.assertRaises(ValueError):
                mcp_http._call('uchenik_dialog', {'message': 'Локальныймаркер', 'context_id': 'worker-test'})
        self.assertEqual(self.turns(), [])
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], before)
        found = mcp_http._call('uchenik_dialog', {'message': 'Локальныймаркер', 'context_id': 'worker-test'})
        self.assertIn('семнадцать', found['summary'])
        self.assertEqual(len(self.turns()), 2)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], before + 1)

    def test_worker_journal_fault_fails_once_then_continues_other_queries(self):
        real = lifecycle.append_event
        tripped = threading.Event()
        def event(db, stream, kind, body, **kwargs):
            if kind == 'task.completed' and not tripped.is_set():
                tripped.set()
                raise ValueError('synthetic one-time commit fault')
            return real(db, stream, kind, body, **kwargs)
        with patch.object(lifecycle, 'append_event', side_effect=event):
            one = self.submit()
            self.wait(one['task_id'], 'failed')
            two = self.submit()
            self.wait(two['task_id'], 'completed')
        self.assertEqual(len(self.turns()), 2)
