from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-tg-")

from uchenik.dialogue import reply  # noqa: E402
from uchenik.secret_file import is_private, is_user_only, secret_path, secret_root  # noqa: E402
from uchenik.store import connect, search  # noqa: E402
from uchenik.telegram_bot import reset_runtime  # noqa: E402
from uchenik.telegram_read import (  # noqa: E402
    FloodWait,
    channels_from_folder,
    clear_api,
    collect_allowed,
    ingest_messages,
    is_chosen_broadcast,
    model_may_quote,
    public_status,
    rescan_folder,
    save_api,
    set_plan,
    study_from_phrase,
    texts_from_messages,
)

HASH = "abcdef1234567890abcdef1234567890"


class Entity:
    def __init__(self, ident, broadcast, title=""):
        self.id = ident
        self.broadcast = broadcast
        self.title = title


class Peer:
    def __init__(self, kind, ident):
        self.kind = kind
        self.id = ident


class Message:
    def __init__(self, ident, text, chat):
        self.id = ident
        self.message = text
        self.chat = chat


class FakeClient:
    def __init__(self, entity, messages, authorized=True):
        self.entity = entity
        self.messages = messages
        self.authorized = authorized
        self.calls = 0
        self.sent = 0

    def is_user_authorized(self):
        return self.authorized

    def get_entity(self, ident):
        self.calls += 1
        return self.entity

    def iter_messages(self, entity, offset_date=None):
        return iter(self.messages)

    def send_message(self, *args, **kwargs):
        self.sent += 1
        raise AssertionError("чтение не должно ничего отправлять")


def _home() -> Path:
    path = Path(tempfile.mkdtemp(prefix="uchenik-tg-case-"))
    os.environ["UCHENIK_HOME"] = str(path)
    reset_runtime()
    return path


def _allow(**rights):
    base = {"read": True, "retain": True, "infer": False, "external_model": False}
    base.update(rights)
    return base


class TelegramReadTests(unittest.TestCase):
    def setUp(self):
        self.home = _home()

    def test_only_confirmed_broadcast_text_is_kept(self):
        channel = Entity(17, True, "Учебный канал")
        group = Entity(18, False, "Группа")
        self.assertTrue(is_chosen_broadcast(channel, "17"))
        self.assertFalse(is_chosen_broadcast(group, "18"))
        self.assertFalse(is_chosen_broadcast(channel, "99"))
        found = texts_from_messages(
            "17",
            [
                Message(1, "Первый урок про порог.", channel),
                Message(2, "   ", channel),
                Message(3, "Личное сообщение", group),
                Message(1, "Первый урок про порог.", channel),
            ],
        )
        self.assertEqual(len(found["posts"]), 1)
        self.assertEqual(found["posts"][0]["text"], "Первый урок про порог.")
        self.assertTrue(found["read_only"])
        folder = channels_from_folder(
            [Peer("channel", 17), Peer("chat", 18), Peer("user", 4)],
            {"17": channel, "18": group},
        )
        self.assertEqual(folder["channels"], [{"id": "17", "title": "Учебный канал"}])
        self.assertEqual(folder["skipped"], 2)

    def test_api_secret_is_not_in_the_public_status(self):
        save_api("123456", HASH, consent=True)
        public = public_status()
        blob = json.dumps(public)
        self.assertTrue(public["api_set"])
        self.assertNotIn(HASH, blob)
        self.assertNotIn("123456", blob)
        secret = secret_path("telegram.api")
        self.assertTrue(secret.is_file())
        self.assertFalse(secret.is_symlink())
        self.assertTrue(is_private(secret))
        raw = secret.read_bytes()
        if sys.platform == "win32":
            # chmod 0600 на Windows не ограничивает файл. Нужен DPAPI или ACL пользователя.
            sealed = raw.startswith(b"UCHENIK-DPAPI1\n")
            self.assertTrue(sealed or is_user_only(secret))
            if sealed:
                self.assertNotIn(HASH.encode(), raw)
                self.assertNotIn(b"123456", raw)
        else:
            self.assertEqual(secret.stat().st_mode & 0o077, 0)
        for path in self.home.rglob("*"):
            if not path.is_file() or path.resolve() == secret.resolve():
                continue
            self.assertNotIn(HASH.encode(), path.read_bytes())
        self.assertFalse(clear_api()["api_set"])
        self.assertFalse(secret.exists())

    def test_windows_session_file_lives_in_local_appdata(self):
        home = Path(r"C:\Users\student")
        env = {
            "LOCALAPPDATA": r"C:\Users\student\AppData\Local",
            "APPDATA": r"C:\Users\student\AppData\Roaming",
        }
        path = secret_root("win32", env, home)
        self.assertEqual(path, Path(env["LOCALAPPDATA"]) / "Uchenik")
        self.assertNotIn("Roaming", str(path))
        fallback = secret_root("win32", {}, home)
        self.assertEqual(fallback, home / "AppData" / "Local" / "Uchenik")
        overridden = secret_root("win32", {"UCHENIK_HOME": r"D:\tests", **env}, home)
        self.assertEqual(overridden, Path(r"D:\tests"))

    def test_symlink_is_not_followed(self):
        if sys.platform == "win32":
            self.skipTest("симлинк в каталоге теста на Windows требует отдельного права")
        outside = self.home / "outside"
        outside.write_text("чужое", encoding="utf-8")
        secret_path("telegram.api").symlink_to(outside)
        with self.assertRaises(ValueError):
            save_api("123456", HASH, consent=True)
        self.assertEqual(outside.read_text(encoding="utf-8"), "чужое")
        self.assertNotIn(HASH, outside.read_text(encoding="utf-8"))

    def _plan(self, **extra):
        save_api("123456", HASH, consent=True)
        spec = {
            "consent_read": True,
            "mode": "once",
            "rights": _allow(),
            "peers": [{"id": "17", "kind": "channel", "broadcast": True, "title": "Учебный канал"}],
        }
        spec.update(extra)
        return set_plan(spec)

    def test_personal_chats_bots_and_automatic_folders_are_refused(self):
        save_api("123456", HASH, consent=True)
        with self.assertRaises(ValueError):
            set_plan({"consent_read": True, "mode": "once", "rights": _allow(), "peers": [{"id": "4", "kind": "user", "title": "Я"}]})
        with self.assertRaises(ValueError):
            set_plan({"consent_read": True, "mode": "once", "rights": _allow(), "peers": [{"id": "8", "kind": "bot", "title": "Бот"}]})
        with self.assertRaises(ValueError):
            set_plan(
                {
                    "consent_read": True,
                    "mode": "once",
                    "rights": _allow(),
                    "qualified_groups": [{"id": "9", "kind": "bot", "qualified": True, "participants_ok": True, "content_ok": True}],
                }
            )
        with self.assertRaises(ValueError):
            set_plan(
                {
                    "consent_read": True,
                    "mode": "once",
                    "rights": _allow(send=True),
                    "peers": [{"id": "17", "kind": "channel", "broadcast": True, "title": "Канал"}],
                }
            )
        with self.assertRaises(ValueError):
            set_plan(
                {
                    "consent_read": True,
                    "mode": "once",
                    "rights": _allow(),
                    "folders": [{"id": 3, "title": "Все", "automatic": True, "include": []}],
                }
            )
        with self.assertRaises(ValueError):
            set_plan(
                {
                    "consent_read": True,
                    "mode": "once",
                    "rights": _allow(),
                    "qualified_groups": [{"id": "9", "title": "Группа", "qualified": True, "participants_ok": False, "content_ok": True}],
                }
            )

    def test_new_folder_channel_is_not_added_silently(self):
        self._plan(
            peers=[],
            folders=[
                {
                    "id": 3,
                    "title": "Обучение",
                    "automatic": False,
                    "include": [{"id": "17", "kind": "channel", "broadcast": True, "title": "Учебный канал"}],
                    "pinned": [],
                    "exclude": [],
                }
            ],
        )
        found = rescan_folder(
            {
                "id": 3,
                "title": "Обучение",
                "automatic": False,
                "include": [
                    {"id": "17", "kind": "channel", "broadcast": True, "title": "Учебный канал"},
                    {"id": "19", "kind": "channel", "broadcast": True, "title": "Новый"},
                ],
            }
        )
        self.assertEqual(found["added"], [])
        self.assertEqual(found["pending"], ["19"])
        self.assertEqual(public_status()["plan"]["sources"], [{"id": "17", "title": "Учебный канал", "kind": "broadcast"}])

    def test_ingest_dedup_edit_and_model_gate(self):
        self._plan()
        db = connect()
        moment = datetime(2026, 12, 1, tzinfo=timezone.utc)
        post = {"peer": {"id": "17", "broadcast": True}, "message_id": 1, "text": "Первый урок про порог."}
        first = ingest_messages(db, [post, post], now=moment)
        self.assertEqual(first["saved"], 1)
        self.assertFalse(first["model_called"])
        again = ingest_messages(db, [post], now=moment)
        self.assertEqual(again["saved"], 0)
        edited = ingest_messages(db, [{"peer": {"id": "17", "broadcast": True}, "message_id": 1, "text": "Первый урок про порог, правка."}], now=moment)
        self.assertEqual(edited["edited"], 1)
        self.assertFalse(model_may_quote("telegram:канал:17:1"))
        hits = search(db, "порог")
        self.assertTrue(hits)

        def complete(base_url, api_key, model, messages):
            self.assertNotIn("Первый урок", messages[-1]["content"])
            return "Ответ без чужого канала."

        from uchenik.settings import save_settings

        save_settings(base_url="https://example.test/v1", model="student-model", api_key="test-key-not-real")
        from unittest.mock import patch
        from uchenik.dialogue import _model_may_see
        with patch("uchenik.dialogue.openai_complete", side_effect=AssertionError("модель запрещена")) as provider:
            answer = reply(db, "Что мы изучали про порог?", complete=complete)
            provider.assert_not_called()
        # Локальные цитаты разрешены; отправка их поставщику — отдельное право.
        self.assertIn("Первый урок про порог", answer["answer"])
        self.assertFalse(_model_may_see({"source": "telegram:канал:17:1"}))
        self.assertFalse(answer["model_called"])
        self.assertEqual(answer["error"], "MODEL_BUDGET_REQUIRED")
        self.assertEqual(answer["answer_mode"], "local_excerpts")
        db.close()

    def test_flood_stops_and_does_not_send(self):
        self._plan()
        now = datetime(2026, 12, 2, tzinfo=timezone.utc)
        entity = Entity(17, True, "Учебный канал")
        message = Message(1, "Текст урока про лазурь.", entity)
        message.date = now - timedelta(days=1)

        class FloodClient(FakeClient):
            def get_entity(self, ident):
                self.calls += 1
                raise FloodWait(30)

        client = FloodClient(entity, [message])
        stopped = collect_allowed(client, now=now)
        self.assertEqual(stopped["reason"] if stopped.get("reason") else stopped["coverage"][0]["reason"], "FloodWait")
        self.assertEqual(client.sent, 0)
        second = collect_allowed(client, now=now)
        self.assertEqual(second["reason"], "flood_wait")
        self.assertEqual(client.calls, 1)

    def test_study_phrase_does_not_invent_a_live_read(self):
        db = connect()
        missing = study_from_phrase(db, "Ученик, изучи канал нашего курса с начала обучения", origin="окно")
        self.assertEqual(missing["status"], "failed")
        self.assertFalse(missing["model_called"])
        self._plan(mode="regular")
        queued = study_from_phrase(db, "Изучи новые материалы в папке Обучение", origin="окно")
        self.assertEqual(queued["status"], "queued")
        self.assertIn("не открывалась", queued["summary"])
        group = study_from_phrase(db, "Покажи, что нового в учебной группе", origin="окно")
        self.assertEqual(group["status"], "failed")
        db.close()

    def test_same_channel_id_as_user_is_not_confused(self):
        save_api("123456", HASH, consent=True)
        set_plan(
            {
                "consent_read": True,
                "mode": "once",
                "rights": _allow(),
                "peers": [{"id": "5", "kind": "channel", "broadcast": True, "title": "Канал"}],
                "qualified_groups": [{"id": "5", "title": "Группа курса", "qualified": True, "participants_ok": True, "content_ok": True}],
            }
        )
        kinds = {item["kind"] for item in public_status()["plan"]["sources"]}
        self.assertEqual(kinds, {"broadcast", "group"})


if __name__ == "__main__":
    unittest.main()
