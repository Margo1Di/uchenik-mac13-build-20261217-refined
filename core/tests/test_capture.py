from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-cap-")

from uchenik.capture import (  # noqa: E402
    capture_once,
    list_sources,
    pause_recording,
    png_frame,
    resume_recording,
    select_source,
    save_frame,
    start_recording,
    stop_recording,
)
from uchenik.store import connect, search  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"frame"


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory(prefix="uchenik-cap-case-")
        self.addCleanup(self.home.cleanup)
        self.enterContext(patch.dict(os.environ, {"UCHENIK_HOME": self.home.name}))
        stop_recording()
        from uchenik import capture
        self.enterContext(patch.multiple(capture, _selected_id="", _selected_title="",
                                         _selected_native={}, _catalog=[], _last_failure="",
                                         _lesson_binding=None))
        self.addCleanup(stop_recording)
        resume_recording()

    def test_frame_is_saved_without_reading_the_picture(self):
        db = connect()
        result = capture_once(db, grab=lambda: PNG)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(search(db, "кадр урока"))
        body = db.execute("SELECT body FROM documents").fetchone()[0]
        self.assertIn("не распознавался", body)
        self.assertTrue(list((Path(os.environ["UCHENIK_HOME"]) / "captures").glob("urok-*.png")))
        db.close()

    def test_bad_frame_is_rejected(self):
        db = connect()
        with self.assertRaises(ValueError):
            save_frame(db, b"not a picture")
        db.close()

    def test_recording_stops(self):
        calls = {"n": 0}

        def grab():
            calls["n"] += 1
            return PNG

        start_recording(connect, grab=grab, interval=0.01, limit=3)
        stop_recording()
        self.assertLessEqual(calls["n"], 3)

    def test_foreign_png_is_dropped_and_pause_does_not_grab(self):
        listed = list_sources(lambda: [
            {"kind": "window", "id": "7", "title": "Урок"},
            {"kind": "window", "id": "9", "title": "Чужой браузер"},
        ])
        self.assertEqual([item["title"] for item in listed["sources"]], ["Урок", "Чужой браузер"])
        chosen = select_source("7")
        self.assertEqual(chosen["selected"], "7")
        foreign = png_frame("Чужой браузер")
        lesson = png_frame("Урок")
        self.assertTrue(foreign.startswith(b"\x89PNG"))
        self.assertGreater(len(foreign), 32)
        db = connect()
        missed = capture_once(db, grab=lambda: foreign)
        self.assertEqual(missed["status"], "failed")
        self.assertIn("чужое окно", missed["summary"])
        self.assertFalse(list((Path(os.environ["UCHENIK_HOME"]) / "captures").glob("urok-*.png")))
        kept = capture_once(db, grab=lambda: lesson)
        self.assertEqual(kept["status"], "completed")
        self.assertTrue(list((Path(os.environ["UCHENIK_HOME"]) / "captures").glob("urok-*.png")))
        db.close()
        calls = {"n": 0}

        def grab():
            calls["n"] += 1
            return lesson

        pause_recording()
        start_recording(connect, grab=grab, interval=0.02, limit=5)
        time.sleep(0.12)
        self.assertEqual(calls["n"], 0)
        resume_recording()
        time.sleep(0.12)
        self.assertGreater(calls["n"], 0)
        stop_recording()


    def test_empty_player_after_good_frame_does_not_leave_seeing_true(self):
        import threading
        from PIL import Image
        from uchenik import capture, loopback, window_capture
        second = threading.Event()
        release = threading.Event()
        calls = 0

        def grab():
            nonlocal calls
            calls += 1
            if calls == 1:
                return png_frame("Урок")
            second.set()
            if not release.wait(3):
                raise OSError("Тест не освободил захват")
            return window_capture._video_png(Image.new("RGB", (80, 80), "black"))

        self.addCleanup(release.set)
        with patch.object(loopback, "_binding", None):
            start_recording(connect, grab=grab, interval=0.001)
            try:
                self.assertTrue(second.wait(3))
                self.assertTrue(loopback.sound_status()["see"])
            finally:
                release.set()
                capture._worker.join(3)
            self.assertFalse(capture._worker.is_alive())
            self.assertTrue(capture.status()["blocked"])
            self.assertEqual(capture.status()["cursor"], 1)
            self.assertFalse(loopback.sound_status()["see"])

    def test_initial_empty_player_is_not_saved_or_seen(self):
        from PIL import Image
        from uchenik import capture, loopback, window_capture
        with patch.object(loopback, "_binding", None):
            start_recording(connect, grab=lambda: window_capture._video_png(
                Image.new("RGB", (80, 80), "white")), interval=0.001)
            capture._worker.join(3)
            self.assertFalse(capture._worker.is_alive())
            self.assertEqual(capture.status()["cursor"], 0)
            self.assertTrue(capture.status()["blocked"])
            self.assertFalse(loopback.sound_status()["see"])
            self.assertFalse(list((Path(os.environ["UCHENIK_HOME"]) / "captures").glob("urok-*.png")))


if __name__ == "__main__":
    unittest.main()
