from __future__ import annotations

import json
import os
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-bot-")

from uchenik.intake import accept_file  # noqa: E402
from uchenik.mcp_http import handle as mcp_handle  # noqa: E402
from uchenik.store import connect  # noqa: E402
from uchenik.telegram_bot import (  # noqa: E402
    Unauthorized,
    UrllibTransport,
    connect_bot,
    disconnect_bot,
    use_api,
    handle_phrase,
    handle_update,
    open_challenge,
    poll_once,
    reset_runtime,
    start_worker,
    stop_worker,
)
from uchenik.telegram_face import post, status  # noqa: E402
from uchenik.server import Handler, LoopbackServer  # noqa: E402

TOKEN = "100000:TESTTOKENTESTTOKENTEST"
NOW = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=2)


def _home() -> None:
    os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-bot-case-")
    reset_runtime()
    me = json.loads((Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "bot-getMe.json").read_text(encoding="utf-8"))

    class RecordedMe:
        def get_me(self, token):
            if not me.get("ok") or token != TOKEN:
                from uchenik.telegram_bot import Unauthorized

                raise Unauthorized()
            return me["result"]

        def close(self):
            return None

    use_api(lambda: RecordedMe())


def _update(update_id, user_id, text="", chat_type="private", voice=None, document=None):
    message = {
        "message_id": update_id,
        "from": {"id": user_id, "is_bot": False},
        "chat": {"id": user_id, "type": chat_type},
        "date": 1,
        "text": text,
    }
    if voice is not None:
        message.pop("text", None)
        message["voice"] = voice
        if text:
            message["caption"] = text
    if document is not None:
        message["document"] = document
    return {"update_id": update_id, "message": message}


class FakeTransport:
    def __init__(self, updates=None, files=None):
        self.updates = list(updates or [])
        self.files = files or {}
        self.sent = []
        self.seen_token = []

    def get_updates(self, token, offset, timeout):
        self.seen_token.append(token)
        return [item for item in self.updates if item["update_id"] >= offset]

    def send_message(self, token, chat_id, text, keyboard=False, inline=None):
        self.sent.append({"chat_id": chat_id, "text": text, "keyboard": keyboard, "inline": inline})

    def get_file_bytes(self, token, file_id):
        return self.files[file_id]


class TelegramBotTests(unittest.TestCase):
    def setUp(self):
        _home()
        self.db = connect()

    def tearDown(self):
        self.db.close()
        stop_worker()

    def test_token_is_hidden_and_only_the_code_binds(self):
        public = connect_bot(TOKEN, now=NOW, autostart=False)
        blob = json.dumps(public)
        self.assertNotIn(TOKEN, blob)
        self.assertTrue(public["pairing"])
        code = public["pairing_code"]
        self.assertEqual(len(code), 6)
        paired = handle_update(self.db, _update(1, 42, code), now=NOW)
        self.assertEqual(paired["reason"], "paired")
        foreign = handle_update(self.db, _update(2, 99, "Моё обучение"), now=NOW)
        self.assertEqual(foreign["reason"], "foreign")
        self.assertNotIn("пусто", " ".join(foreign["replies"]))
        group = handle_update(self.db, _update(3, 42, "секрет группы", chat_type="group"), now=NOW)
        self.assertEqual(group["reason"], "not_private")
        self.assertEqual(group["replies"], [])
        duplicate = handle_update(self.db, _update(1, 42, code), now=NOW)
        self.assertEqual(duplicate["reason"], "duplicate")
        self.assertFalse(any(path.name.endswith(".session") for path in Path(os.environ["UCHENIK_HOME"]).rglob("*")))
        for path in Path(os.environ["UCHENIK_HOME"]).rglob("*"):
            if path.is_file():
                self.assertNotIn(TOKEN.encode(), path.read_bytes())

    def test_question_save_voice_and_reminder_stay_local(self):
        connect_bot(TOKEN, now=NOW, autostart=False)
        code = status()["bot"]["pairing_code"]
        handle_update(self.db, _update(1, 7, code), now=NOW)
        asked = handle_update(self.db, _update(2, 7, "Что мы изучали про порог?"), now=NOW, complete=lambda *args: (_ for _ in ()).throw(AssertionError("модель")))
        self.assertFalse(asked["model_called"])
        self.assertIn("Запуск модели запрещён", " ".join(asked["replies"]))
        saved = handle_update(self.db, _update(3, 7, "вот это сохрани https://school.example/lesson"), now=NOW)
        self.assertIn("Сохранено", " ".join(saved["replies"]))
        voice = handle_update(
            self.db,
            _update(4, 7, "", voice={"file_id": "voice-1", "mime_type": "audio/ogg"}),
            now=NOW,
            file_loader=lambda file_id: b"ogg-bytes",
        )
        self.assertIn("Голосовое сохранено", " ".join(voice["replies"]))
        stored = list(Path(os.environ["UCHENIK_HOME"]).rglob("*.ogg"))
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0].read_bytes(), b"ogg-bytes")
        self.assertNotIn("распознан", stored[0].read_text(encoding="utf-8", errors="ignore"))
        reminded = handle_update(self.db, _update(5, 7, "напомни о практике через 2 часа"), now=NOW)
        self.assertIn("Напоминание", " ".join(reminded["replies"]))
        transport = FakeTransport()
        poll_once(transport, now=NOW + timedelta(hours=3), db=self.db)
        self.assertTrue(any("Напоминание о практике" in item["text"] for item in transport.sent))
        self.assertTrue(all(item["chat_id"] == 7 for item in transport.sent))
        window = handle_phrase(self.db, "вот это сохрани конспект урока", origin="окно", now=NOW, allow_model=False)
        self.assertIn("Сохранено", " ".join(window["replies"]))

    def test_fake_approval_and_foreign_code_do_not_confirm(self):
        connect_bot(TOKEN, now=NOW, autostart=False)
        code = status()["bot"]["pairing_code"]
        handle_update(self.db, _update(1, 7, code), now=NOW)
        opened = open_challenge(title="Смена конспекта", version="3", digest="abc", now=NOW)
        fake = handle_update(self.db, _update(2, 7, "одобряю"), now=NOW)
        self.assertEqual(fake["reason"], "fake_approval")
        foreign = handle_update(self.db, _update(3, 99, opened["code"]), now=NOW)
        self.assertEqual(foreign["reason"], "foreign")
        confirmed = handle_update(self.db, _update(4, 7, opened["code"]), now=NOW)
        self.assertIn("Подтверждение принято", " ".join(confirmed["replies"]))
        self.assertIn("не применяется", " ".join(confirmed["replies"]))
        again = handle_update(self.db, _update(5, 7, opened["code"]), now=NOW)
        self.assertIn("уже не действует", " ".join(again["replies"]))

    def test_gap_is_honest_and_worker_does_not_listen(self):
        connect_bot(TOKEN, now=NOW, autostart=False)
        code = status()["bot"]["pairing_code"]
        transport = FakeTransport([_update(1, 7, code), _update(4, 7, "Моё обучение")])
        poll_once(transport, now=NOW, db=self.db)
        view = status()
        self.assertTrue(view["bot"]["gaps"])
        self.assertIn("недоступн", view["bot"]["note"])
        self.assertNotIn(TOKEN, json.dumps(view))
        self.assertTrue(start_worker(transport))
        self.assertFalse(start_worker(transport))
        stop_worker()

    def test_transport_error_does_not_include_the_token(self):
        def opener(request, timeout=0):
            raise urllib.error.URLError("https://api.telegram.org/bot" + TOKEN + "/getUpdates")

        transport = UrllibTransport(opener)
        with self.assertRaises(OSError) as caught:
            transport.get_updates(TOKEN, 0, 0)
        self.assertNotIn(TOKEN, str(caught.exception))

        def denied(request, timeout=0):
            raise urllib.error.HTTPError(request.full_url, 401, "no", hdrs=None, fp=None)

        with self.assertRaises(Unauthorized):
            UrllibTransport(denied).get_updates(TOKEN, 0, 0)

    def test_window_and_mcp_share_the_task(self):
        phrase = "Изучи канал нашего курса с начала обучения"
        window = post(self.db, {"phrase": phrase})
        remote = mcp_handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "uchenik_telegram", "arguments": {"phrase": phrase}}}
        )
        text = remote["result"]["content"][0]["text"]
        self.assertIn("model_called", text)
        self.assertIn("false", text.lower())
        self.assertIn("канал", " ".join(window["replies"]))

    def test_http_status_does_not_echo_the_token(self):
        server = LoopbackServer(("127.0.0.1", 0), Handler)
        import threading
        from urllib.request import Request, urlopen

        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        from uchenik.auth import token_for

        human = {"Content-Type": "application/json", "Host": "127.0.0.1", "Authorization": "Bearer " + token_for("human")}
        try:
            request = Request(
                f"http://127.0.0.1:{port}/v1/telegram",
                data=json.dumps({"bot_token": TOKEN}).encode(),
                headers=human,
                method="POST",
            )
            with urlopen(request, timeout=5) as response:
                body = response.read().decode("utf-8")
            self.assertNotIn(TOKEN, body)
            self.assertIn("pairing_code", body)
            gone = Request(
                f"http://127.0.0.1:{port}/v1/telegram",
                data=json.dumps({"bot_clear": True}).encode(),
                headers=human,
                method="POST",
            )
            with urlopen(gone, timeout=5) as response:
                cleared = json.loads(response.read().decode("utf-8"))
            self.assertFalse(cleared["bot"]["token_set"])
        finally:
            server.shutdown()
            server.server_close()
        self.assertFalse(disconnect_bot()["token_set"])

    def test_voice_intake_does_not_transcribe(self):
        saved = accept_file(self.db, kind="voice", filename="голос.ogg", data=b"abc", source="telegram:голосовое")
        self.assertEqual(saved["folder"], "voice")
        self.assertEqual((Path(os.environ["UCHENIK_HOME"]) / "intake" / "voice" / saved["name"]).read_bytes(), b"abc")
        text = " ".join(row["body"] for row in self.db.execute("SELECT body FROM documents").fetchall())
        self.assertIn("не выполнялось", text)
        self.assertNotIn("abc", text)

    def test_recorded_bot_api_binds_owner_and_shares_the_window(self):
        from uchenik.voice.service import handle_dialogue

        window = handle_dialogue(self.db, {"message": "что было на вебинаре"})
        raw = json.loads(
            (Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "bot-getUpdates.json").read_text(encoding="utf-8")
        )
        self.assertTrue(raw["ok"])
        transport = FakeTransport(raw["result"])
        connect_bot(TOKEN, now=NOW, autostart=False)
        polled = poll_once(transport, now=NOW, db=self.db, complete=lambda *args: "ответ из ядра")
        sent = " ".join(item["text"] for item in transport.sent)
        self.assertIn("Готово", sent)
        self.assertIn("Запуск модели запрещён", sent)
        self.assertNotIn(TOKEN, sent)
        self.assertTrue(all(item["chat_id"] == 7 for item in transport.sent))
        phone = handle_update(self.db, _update(4, 7, "ещё вопрос"), now=NOW)
        self.assertEqual(phone["context_id"], window["context_id"])
        contexts = {row["context_id"] for row in self.db.execute("SELECT context_id FROM turns").fetchall()}
        self.assertEqual(contexts, {phone["context_id"]})
        self.assertEqual(phone["reason"], "question")


if __name__ == "__main__":
    unittest.main()
