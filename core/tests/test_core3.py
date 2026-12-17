"""H01, T19, UC14, UC24, UC26. Уже закрытые H04, A02–A05 и C03 здесь не переписываются."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-core3-")
os.environ["UCHENIK_VAULT"] = "memory"

from uchenik.backup import export_instance, import_instance  # noqa: E402
from uchenik.capture import list_sources  # noqa: E402
from uchenik.dialogue import openai_complete, reply  # noqa: E402
from uchenik.kb.errors import KbError  # noqa: E402
from uchenik.kb.qualify import student_complete  # noqa: E402
from uchenik.mind import _run  # noqa: E402
from uchenik.notify import notify_argv, test_channel as check_channel  # noqa: E402
from uchenik.provider_errors import ProviderError, explain  # noqa: E402
from uchenik.store import add_document, connect  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SECRET = "sk-test-secret-value"


class _Status(Exception):
    def __init__(self, status_code: int, name: str):
        super().__init__(name)
        self.status_code = status_code
        self.__class__.__name__ = name


class Core3Tests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="uchenik-core3-case-")
        os.environ["UCHENIK_HOME"] = self.home
        os.environ["UCHENIK_VAULT"] = "memory"

    def test_sources_are_only_what_the_system_returned(self):
        found = list_sources(lambda: [
            {"kind": "screen", "id": "DISPLAY1", "title": "DISPLAY1"},
            {"kind": "window", "id": "15", "title": "Блокнот"},
            {"kind": "window", "id": "16", "title": ""},
        ])
        self.assertEqual([item["title"] for item in found["sources"]], ["DISPLAY1", "Блокнот"])
        self.assertNotIn("Экран 1", json.dumps(found, ensure_ascii=False))
        missed = list_sources(lambda: (_ for _ in ()).throw(OSError("list")))
        self.assertEqual(missed["sources"], [])
        self.assertIn("не снялся", missed["summary"])

    def test_windows_and_mac_notifications_call_the_system(self):
        self.assertEqual(notify_argv("darwin")[0], "osascript")
        self.assertIn("ShowBalloonTip", " ".join(notify_argv("win32")))
        self.assertEqual(notify_argv("linux"), [])
        shown = []
        ok = check_channel("system", notify=lambda: shown.append("Проверка дошла."))
        self.assertTrue(ok["shown"])
        self.assertEqual(shown, ["Проверка дошла."])
        with self.assertRaises(KbError) as caught:
            check_channel("system", notify=lambda: (_ for _ in ()).throw(OSError("no")))
        self.assertEqual(caught.exception.code, "TOOL_UNAVAILABLE")
        self.assertNotIn("показано", caught.exception.detail)

    def test_model_errors_stay_plain_and_hide_the_key(self):
        samples = {
            401: "Ключ не подошёл",
            429: "Слишком часто",
            503: "недоступна",
        }
        for status, piece in samples.items():
            failure = explain(_Status(status, "APIStatusError"))
            self.assertEqual(failure.status, status)
            self.assertIn(piece, failure.text)
            self.assertNotIn(SECRET, failure.text)
        self.assertEqual(explain(TimeoutError()).code, "TIMEOUT")
        from unittest.mock import Mock, patch
        callback = Mock(side_effect=AssertionError('Callback не является разрешением'))
        with self.assertRaises(ProviderError) as caught:
            openai_complete("http://127.0.0.1:9", SECRET, "fake", [], opener=callback)
        self.assertEqual(caught.exception.status, 403)
        self.assertNotIn(SECRET, caught.exception.text)
        callback.assert_not_called()
        with patch('uchenik.dialogue.require_model_start'):
            with self.assertRaises(ProviderError) as caught:
                openai_complete("http://127.0.0.1:9", SECRET, "fake", [], opener=callback)
        self.assertEqual(caught.exception.status, 403)
        callback.assert_not_called()

        from uchenik.settings import save_settings

        save_settings(base_url="http://127.0.0.1:9", model="fake", api_key=SECRET)

        def boom(base, key, model, messages):
            raise ProviderError(429, "RATE_LIMIT", "Слишком часто. Подожди и повтори. Сам повторно не вызываю.")

        db = connect()
        self.addCleanup(db.close)
        answer = reply(db, "вопрос", complete=boom)
        self.assertFalse(answer['model_called'])
        self.assertEqual(answer['status'], 'blocked')
        self.assertNotIn(SECRET, answer["answer"])
        import uchenik.dialogue as dialogue

        original = dialogue.openai_complete

        def refused(*args, **kwargs):
            raise ProviderError(503, "PROVIDER_UNAVAILABLE", "Нейросеть сейчас недоступна. Повтори позже.")

        dialogue.openai_complete = refused
        try:
            with self.assertRaises(KbError) as caught:
                student_complete([{"role": "user", "content": "привет"}])
        finally:
            dialogue.openai_complete = original
        self.assertEqual(caught.exception.status, 503)
        self.assertNotIn(SECRET, caught.exception.detail)
        with patch('subprocess.run') as launched:
            with self.assertRaises(ProviderError) as timed:
                _run(sys.executable, ["-c", "import time; time.sleep(2)"], "ping", timeout=1)
        launched.assert_not_called()
        self.assertEqual(timed.exception.code, "MODEL_BUDGET_REQUIRED")
        self.assertNotIn(SECRET, timed.exception.text)

    def test_transfer_checks_integrity_before_the_other_instance(self):
        db = connect()
        add_document(db, "урок", "Перенос", "текст занятия")
        db.commit()
        db.close()
        archive = Path(self.home) / "move.zip"
        exported = export_instance(archive)
        self.assertEqual(exported["integrity"], "ok")
        other = Path(tempfile.mkdtemp(prefix="uchenik-other-"))
        imported = import_instance(archive, other)
        self.assertEqual(imported["integrity"], "ok")
        self.assertFalse(imported["live_replaced"])
        opened = connect() if False else __import__("sqlite3").connect(other / "uchenik.sqlite")
        try:
            title = opened.execute("SELECT title FROM documents").fetchone()[0]
        finally:
            opened.close()
        self.assertEqual(title, "Перенос")
        raw = archive.read_bytes()
        archive.write_bytes(raw[:-20] + b"\x00" * 20)
        refused = import_instance(archive, Path(tempfile.mkdtemp(prefix="uchenik-bad-")))
        self.assertEqual(refused["status"], "failed")
        self.assertIn("Существующие данные не изменены", refused["summary"])

    def test_session_sample_stays_under_the_active_goal(self):
        env = os.environ.copy()
        env["UCHENIK_HOME"] = self.home
        env["UCHENIK_VAULT"] = "memory"
        env["PYTHONPATH"] = str(ROOT / "core")
        done = subprocess.run([sys.executable, "-m", "uchenik", "--session"], capture_output=True, text=True, env=env, cwd=str(ROOT), check=False)
        self.assertEqual(done.returncode, 0, done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["paid_calls"], 0)
        self.assertLessEqual(report["peak_rss_mib"], 1800)


if __name__ == "__main__":
    unittest.main()
