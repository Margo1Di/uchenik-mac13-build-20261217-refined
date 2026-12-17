"""Детерминированная проверка shutdown; ни одного native capture/model вызова."""
from __future__ import annotations

import threading
import os
import tempfile
import json
import hashlib
from pathlib import Path
import unittest
from unittest.mock import patch

from uchenik import capture


class CaptureShutdownTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory(prefix="uchenik-capture-state-")
        self.env = patch.dict(os.environ, {"UCHENIK_HOME": self.home.name})
        self.env.start()
        self.release = threading.Event()
        self.entered = threading.Event()
        self.saved = []
        self.closed = threading.Event()
        capture.stop_recording(timeout=1)
        self.enterContext(patch.multiple(capture, _selected_id="", _selected_title="",
                                         _selected_native={}, _catalog=[], _last_failure="",
                                         _lesson_binding=None))
        capture.resume_recording()

    def tearDown(self):
        self.release.set()
        capture.stop_recording(timeout=2)
        self.env.stop()
        self.home.cleanup()

    def grab(self):
        self.entered.set()
        if not self.release.wait(2):
            raise RuntimeError("synthetic grab timed out")
        return capture.png_frame("synthetic-only")

    def db(self):
        closed = self.closed
        class DB:
            def close(self):
                closed.set()
        return DB()

    def start(self):
        capture.start_recording(self.db, grab=self.grab, interval=0.01, limit=1)
        self.assertTrue(self.entered.wait(1))

    def test_stop_waits_and_discards_late_frame(self):
        with patch.object(capture, "save_frame", side_effect=lambda db, data: self.saved.append(data)):
            self.start()
            replies = []
            caller = threading.Thread(target=lambda: replies.append(capture.stop_recording(timeout=1)))
            caller.start()
            self.assertTrue(capture._stop.wait(1))
            self.assertTrue(caller.is_alive())
            self.release.set()
            caller.join(2)
            self.assertFalse(caller.is_alive())
            self.assertEqual(replies[0]["status"], "completed")
            self.assertFalse(replies[0]["running"])
            self.assertEqual(self.saved, [])

    def test_timeout_is_not_success_and_blocks_restart(self):
        with patch.object(capture, "save_frame", side_effect=lambda db, data: self.saved.append(data)):
            self.start()
            result = capture.stop_recording(timeout=0.01)
            self.assertEqual(result["status"], "stopping")
            self.assertTrue(result["running"])
            self.assertEqual(capture.start_recording(self.db, grab=self.grab)["status"], "blocked")
            self.release.set()
            self.assertEqual(capture.stop_recording(timeout=1)["status"], "completed")
            self.assertEqual(self.saved, [])

    def test_stop_from_paused_is_idempotent(self):
        capture.pause_recording()
        capture.start_recording(self.db, grab=self.grab, interval=0.01)
        for _ in range(2):
            result = capture.stop_recording(timeout=1)
            self.assertEqual(result["status"], "completed")
            self.assertFalse(result["running"])
        self.assertFalse(self.entered.is_set())

    def test_stop_waits_for_database_cleanup(self):
        cleanup = threading.Event()
        release = self.release
        closed = self.closed
        class DB:
            def close(self):
                cleanup.set()
                release.wait(2)
                closed.set()
        with patch.object(capture, "save_frame", return_value={}):
            capture.start_recording(DB, grab=lambda: capture.png_frame("synthetic"), interval=0.01, limit=1)
            self.assertTrue(cleanup.wait(1))
            result = capture.stop_recording(timeout=0.01)
            self.assertEqual(result["status"], "stopping")
            self.assertFalse(closed.is_set())
            self.assertFalse(any(kind == 'capture.stopped' for kind,body in self.events(capture._session_id)))
            release.set()
            self.assertEqual(capture.stop_recording(timeout=1)["status"], "completed")
            self.assertTrue(closed.is_set())


    def test_pause_does_not_acknowledge_inflight_capture(self):
        with patch.object(capture, "save_frame", side_effect=lambda db, data: self.saved.append(data)):
            self.start()
            result = capture.pause_recording(timeout=0.01)
            self.assertEqual(result["status"], "pausing")
            self.assertFalse(result["paused"])
            self.release.set()
            self.assertTrue(capture._idle.wait(1))
            self.assertEqual(capture.pause_recording(timeout=1)["status"], "completed")
            self.assertEqual(self.saved, [])

    def test_failed_capture_stops_instead_of_silent_retry(self):
        calls = []
        def broken():
            calls.append(1)
            raise OSError("synthetic lost source")
        capture.start_recording(self.db, grab=broken, interval=0.01)
        worker = capture._worker
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(calls, [1])
        self.assertTrue(capture._last_failure)

    def events(self, session_id):
        from uchenik.store import connect
        db = connect()
        try:
            return [(row['kind'], json.loads(row['body'])) for row in db.execute(
                'SELECT kind,body FROM schema_events WHERE stream=? ORDER BY seq',
                ('capture.session:' + session_id,))]
        finally:
            db.close()

    def test_real_sqlite_cursor_and_unique_frame_artifacts(self):
        from uchenik.store import connect
        count = 0
        def frame():
            nonlocal count
            count += 1
            return capture.png_frame('synthetic-' + str(count))
        started = capture.start_recording(connect, grab=frame, interval=.001, limit=3)
        capture._worker.join(5)
        self.assertFalse(capture._worker.is_alive())
        records = self.events(started['session_id'])
        frames = [body for kind,body in records if kind == 'capture.frame']
        self.assertEqual([body['cursor'] for body in frames], [1,2,3])
        self.assertEqual(len({body['frame']['name'] for body in frames}), 3)
        for body in frames:
            artifact = Path(self.home.name)/'captures'/body['frame']['name']
            self.assertEqual(hashlib.sha256(artifact.read_bytes()).hexdigest(), body['frame']['sha256'])
        self.assertEqual(records[-1][0], 'capture.stopped')
        self.assertEqual(records[-1][1]['cursor'], 3)
        self.assertTrue(records[-1][1]['worker_cleanup'])
        capture.stop_recording()
        capture.stop_recording()
        self.assertEqual(self.events(started['session_id']), records)
        self.assertEqual(capture.status()['cursor'], 3)

    def test_loss_gap_is_bound_to_session_and_last_committed_cursor(self):
        from uchenik.store import connect
        count = 0
        def frame():
            nonlocal count
            count += 1
            if count == 2:raise OSError('controlled lost window')
            return capture.png_frame('synthetic-loss')
        started = capture.start_recording(connect, grab=frame, interval=.001)
        capture._worker.join(5)
        records = self.events(started['session_id'])
        gaps = [body for kind,body in records if kind=='capture.gap']
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]['session_id'], started['session_id'])
        self.assertEqual(gaps[0]['cursor'], 1)
        self.assertFalse(gaps[0]['resumed'])
        self.assertEqual(gaps[0]['error_type'], 'OSError')
        self.assertNotIn('controlled lost window', json.dumps(gaps[0]))

    def test_journal_failure_cannot_acknowledge_stop_or_allow_restart(self):
        self.start()
        from uchenik import lifecycle
        with patch.object(lifecycle, 'append_event', side_effect=OSError('controlled full disk')):
            self.release.set()
            capture._worker.join(2)
            self.assertFalse(capture._worker.is_alive())
            self.assertEqual(capture.stop_recording(timeout=1)['status'], 'stopping')
            self.assertEqual(capture.start_recording(self.db, grab=self.grab)['status'], 'blocked')
        self.assertEqual(capture.stop_recording(timeout=1)['status'], 'completed')

    def test_restart_preserves_cursor_and_does_not_auto_resume(self):
        from uchenik.store import connect
        from uchenik.lifecycle import append_event, recover_tasks
        db = connect()
        try:
            for kind,cursor in [('capture.started',0),('capture.frame',7)]:
                append_event(db,'capture.session:controlled-crashed-session',kind,
                             {'session_id':'controlled-crashed-session','cursor':cursor,'selected':'controlled-window'})
            recover_tasks(db)
            first = db.execute("SELECT COUNT(*) FROM schema_events WHERE stream='capture.session:controlled-crashed-session'").fetchone()[0]
            recover_tasks(db)
            second = db.execute("SELECT COUNT(*) FROM schema_events WHERE stream='capture.session:controlled-crashed-session'").fetchone()[0]
            self.assertEqual(first, second)
            state = capture.status()
            self.assertEqual(state['cursor'], 7)
            self.assertEqual(state['session_id'], 'controlled-crashed-session')
            self.assertEqual(state['session_state'], 'blocked')
            self.assertTrue(state['blocked'])
            self.assertIn('прервалась', state['note'])
            self.assertFalse(state['running'])
        finally:
            db.close()

