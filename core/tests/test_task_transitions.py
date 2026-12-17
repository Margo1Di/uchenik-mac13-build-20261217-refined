"""F2: локальные переходы SQLite, не реальное выполнение задач/моделей."""
from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from uchenik import mcp_tasks
from uchenik.store import connect


class TaskTransitionTests(unittest.TestCase):
    def create(self, state='queued', **extra):
        made = mcp_tasks.submit_task({'intent': 'synthetic local task'})
        db = connect()
        try:
            row = db.execute('SELECT detail FROM tasks WHERE id=?', (made['task_id'],)).fetchone()
            detail = json.loads(row['detail'])
            detail.update(extra)
            db.execute('UPDATE tasks SET status=?, detail=? WHERE id=?', (state, json.dumps(detail), made['task_id']))
            db.commit()
        finally:
            db.close()
        return made['task_id']

    def test_running_cancel_is_pending_not_cancelled(self):
        task = self.create('running')
        result = mcp_tasks.cancel_task(task, 1)
        self.assertEqual(result['status'], 'cancelling')
        self.assertFalse(result['done'])
        self.assertEqual(mcp_tasks.get_result(task)['error'], 'NOT_READY')
        self.assertEqual(mcp_tasks.resume_task(task, result['version'])['error'], 'CONFLICT')
        again = mcp_tasks.cancel_task(task, result['version'])
        self.assertEqual(again['version'], result['version'])
        self.assertEqual(again['status'], 'cancelling')

    def test_unknown_outcome_requires_reconcile_and_never_retry(self):
        task = self.create('running', unknown_outcome=True)
        result = mcp_tasks.cancel_task(task, 1)
        self.assertEqual(result['status'], 'reconcile')
        self.assertFalse(result['done'])
        self.assertEqual(mcp_tasks.resume_task(task, result['version'])['error'], 'CONFLICT')

    def test_terminal_retry_preserves_original_result_and_creates_attempt(self):
        task = self.create('failed', result='original synthetic artifact')
        retry = mcp_tasks.resume_task(task, 1)
        self.assertEqual(retry['status'], 'queued')
        self.assertNotEqual(retry['task_id'], task)
        self.assertEqual(retry['parent_task_id'], task)
        self.assertEqual(retry['attempt'], 2)
        original = mcp_tasks.get_result(task)
        self.assertEqual(original['status'], 'failed')
        self.assertEqual(original['result'], 'original synthetic artifact')
        self.assertEqual(original['retry_task_id'], retry['task_id'])
        self.assertEqual(mcp_tasks.resume_task(task, 1)['error'], 'CONFLICT')
        self.assertEqual(mcp_tasks.get_result(retry['task_id'])['error'], 'NOT_READY')

    def test_queued_cancel_is_terminal_and_stale_version_does_not_mutate(self):
        task = self.create()
        self.assertEqual(mcp_tasks.cancel_task(task, 2)['error'], 'CONFLICT')
        self.assertEqual(mcp_tasks.task_status(task)['status'], 'queued')
        self.assertEqual(mcp_tasks.cancel_task(task, 1)['status'], 'cancelled')
        self.assertEqual(mcp_tasks.cancel_task(task, 1)['error'], 'CONFLICT')

    def test_event_failure_rolls_back_state(self):
        from uchenik import lifecycle
        task = self.create('running')
        with patch.object(lifecycle, 'append_event', side_effect=RuntimeError('synthetic commit fault')):
            with self.assertRaises(RuntimeError):
                mcp_tasks.cancel_task(task, 1)
        result = mcp_tasks.task_status(task)
        self.assertEqual(result['status'], 'running')
        self.assertEqual(result['version'], 1)


    def test_http_card_cancel_retry_sequence_without_network(self):
        task = self.create()
        self.assertEqual(mcp_tasks.http_task('GET', '/v1/tasks/' + task, None)[0], 200)
        self.assertEqual(mcp_tasks.http_task('GET', '/v1/tasks/' + task + '/result', None)[0], 409)
        self.assertEqual(mcp_tasks.http_task('POST', '/v1/tasks/' + task + '/cancel', {'expected_version': 2})[0], 409)
        cancelled = mcp_tasks.http_task('POST', '/v1/tasks/' + task + '/cancel', {'expected_version': 1})
        self.assertEqual(cancelled[1]['status'], 'cancelled')
        resumed = mcp_tasks.http_task('POST', '/v1/tasks/' + task + '/resume', {'expected_version': cancelled[1]['version']})
        self.assertEqual(resumed[0], 200)
        self.assertEqual(resumed[1]['status'], 'queued')
        self.assertNotEqual(resumed[1]['task_id'], task)
        self.assertEqual(mcp_tasks.task_status(task)['status'], 'cancelled')


class RestartAndLeaseTests(unittest.TestCase):
    def test_unknown_and_legacy_checkpoint_are_not_replayed_or_completed(self):
        from uchenik import lifecycle
        helper = TaskTransitionTests()
        unknown = helper.create('running', unknown_outcome=True, usage_status='unknown')
        cancelling = helper.create('cancelling', cancel_requested=True)
        legacy = helper.create('running')
        db = connect()
        try:
            db.execute('UPDATE tasks SET detail=? WHERE id=?', ('checkpoint:' + legacy, legacy))
            db.commit()
            result = lifecycle.recover_tasks(db)
            for task in (unknown, cancelling, legacy):
                self.assertIn(task, result['reconcile'])
                self.assertEqual(mcp_tasks.task_status(task)['status'], 'reconcile')
            self.assertEqual(result['finished'], [])
            self.assertEqual(result['requeued'], [])
        finally:
            db.close()

    def test_safe_local_retry_and_event_failure_are_atomic(self):
        from uchenik import lifecycle
        task = TaskTransitionTests().create('running', safe_to_retry=True, effect_status='none', usage_status='none')
        db = connect()
        try:
            events = db.execute('SELECT COUNT(*) FROM schema_events').fetchone()[0]
            with patch.object(lifecycle, 'append_event', side_effect=RuntimeError('synthetic event fault')):
                with self.assertRaises(RuntimeError):
                    lifecycle.recover_tasks(db)
            self.assertEqual(mcp_tasks.task_status(task)['status'], 'running')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM schema_events').fetchone()[0], events)
            self.assertIn(task, lifecycle.recover_tasks(db)['requeued'])
            self.assertEqual(mcp_tasks.task_status(task)['status'], 'queued')
        finally:
            db.close()

    def test_lease_cannot_dispatch_cancelled_reconcile_or_other_holder(self):
        from uchenik.lifecycle import claim_lease
        helper = TaskTransitionTests()
        db = connect()
        try:
            for state in ('cancelled', 'cancelling', 'reconcile', 'completed', 'failed'):
                task = helper.create(state)
                self.assertFalse(claim_lease(db, task, 'synthetic-worker'))
            task = helper.create('queued')
            self.assertTrue(claim_lease(db, task, 'synthetic-one'))
            self.assertFalse(claim_lease(db, task, 'synthetic-two'))
        finally:
            db.close()
