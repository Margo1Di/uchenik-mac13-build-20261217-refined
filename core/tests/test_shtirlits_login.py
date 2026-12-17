"""Вход Штирлица без живого аккаунта: их функции, не наш повтор."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "vendor" / "shtirlits" / "windows" / "tools"
sys.path.insert(0, str(TOOLS))

from analytics import Invalid  # noqa: E402
from desktop_login import selected_folder  # noqa: E402
from desktop_setup import standard_desktop_folder  # noqa: E402
from personal import dpapi  # noqa: E402
from telegram_reader import collect  # noqa: E402


class ShtirlitsLoginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="uchenik-sht-"))
        self.tdata = self.home / "Telegram Desktop" / "tdata"
        self.tdata.mkdir(parents=True)
        (self.tdata / "key_datas").write_bytes(b"fictional-not-a-telegram-key")
        self.appdata = os.environ.get("APPDATA")

    def tearDown(self):
        if self.appdata is None:
            os.environ.pop("APPDATA", None)
        else:
            os.environ["APPDATA"] = self.appdata

    def test_finds_desktop_and_refuses_without_it(self):
        os.environ["APPDATA"] = str(self.home)
        self.assertEqual(standard_desktop_folder(), self.tdata)
        os.environ["APPDATA"] = str(self.home / "empty")
        with self.assertRaises(Invalid):
            selected_folder(standard_desktop_folder())
        with self.assertRaises(Invalid):
            selected_folder(self.home / "other")
        if not any(path.is_symlink() for path in self.tdata.parents):
            self.assertEqual(selected_folder(self.tdata), self.tdata)

    def test_refuses_symlink_and_does_not_store_clear_session(self):
        link_parent = self.home / "jump"
        try:
            link_parent.symlink_to(self.tdata.parent, target_is_directory=True)
        except OSError:
            self.skipTest("ссылку создать нельзя")
        linked = link_parent / "tdata"
        if any(path.is_symlink() for path in (linked, *linked.parents)):
            with self.assertRaises(Invalid):
                selected_folder(linked)
        before = list(self.home.rglob("*"))
        if sys.platform == "win32":
            blob = dpapi(b"fictional-new-session")
            self.assertNotIn(b"fictional-new-session", blob)
        else:
            with self.assertRaises(Invalid) as caught:
                dpapi(b"fictional-new-session")
            self.assertIn("Windows", str(caught.exception))
        self.assertEqual(before, list(self.home.rglob("*")))

    async def test_mock_read_stops_on_flood_wait(self):
        class FloodWaitError(Exception):
            pass

        class Client:
            def __init__(self):
                self.dialogs = 0

            async def is_user_authorized(self):
                return True

            async def get_entity(self, target):
                return type("Entity", (), {"id": 100, "broadcast": True})()

            def iter_messages(self, entity, offset_date=None, wait_time=None):
                class Cursor:
                    def __aiter__(self_inner):
                        return self_inner

                    async def __anext__(self_inner):
                        raise FloodWaitError("hidden")

                return Cursor()

            async def get_dialogs(self):
                self.dialogs += 1
                raise AssertionError("dialogs")

        moment = datetime.now(timezone.utc)
        client = Client()
        found = await collect(
            client,
            {
                "start": (moment - timedelta(days=2)).isoformat(),
                "end": (moment - timedelta(hours=1)).isoformat(),
                "sources": [{"id": "100", "title": "Урок", "role": "source", "username": None}],
            },
            pause_seconds=0,
        )
        self.assertEqual(found["coverage"][0]["reason"], "FloodWaitError")
        self.assertEqual(found["posts"], [])
        self.assertEqual(client.dialogs, 0)

    def test_screen_has_their_button_and_no_botfather(self):
        html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertIn("Подключить Telegram", html)
        self.assertIn("@BotFather", html)
        self.assertIn("/newbot", html)
        self.assertNotIn("Номер приложения", html)
        self.assertNotIn("tg-token", html)

    @unittest.skipUnless(sys.platform == "win32", "их запись сессии вызывает DPAPI")
    def test_their_windows_suite(self):
        suite_path = ROOT / "vendor" / "shtirlits" / "windows" / "tests" / "test_desktop_login.py"
        import subprocess

        result = subprocess.run(
            [sys.executable, "-m", "unittest", "test_desktop_login"],
            cwd=suite_path.parent,
            env={**os.environ, "PYTHONPATH": str(TOOLS)},
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
