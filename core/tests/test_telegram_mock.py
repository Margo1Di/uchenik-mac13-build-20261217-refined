"""Локальный макет Bot API: сообщение приходит, ответ уходит. Настоящего бота нет."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-mock-")

from uchenik.store import connect  # noqa: E402
from uchenik.telegram_bot import (  # noqa: E402
    AiogramTransport,
    begin_pairing,
    connect_bot,
    handle_update,
    reset_runtime,
    use_api,
)

TOKEN = "100000:TESTTOKENTESTTOKENTEST"


class _BotApi(BaseHTTPRequestHandler):
    def _read(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        text = raw.decode("utf-8", errors="replace")
        if text.startswith("{"):
            try:
                found = json.loads(text)
            except ValueError:
                found = {}
            return found if isinstance(found, dict) else {}
        from urllib.parse import parse_qs

        parsed = parse_qs(text)
        return {key: values[0] for key, values in parsed.items() if values}

    def _answer(self, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        self._handle()

    def do_POST(self) -> None:  # noqa: N802
        self._handle()

    def _handle(self) -> None:
        body = self._read()
        if self.path.endswith("/getMe"):
            self._answer({"ok": True, "result": {"id": 100000, "is_bot": True, "first_name": "Uchenik", "username": "uchenik_test_bot"}})
            return
        if self.path.endswith("/getUpdates"):
            found = list(getattr(self.server, "updates", []))
            if hasattr(self.server, "updates"):
                self.server.updates.clear()
            self._answer({"ok": True, "result": found})
            return
        if self.path.endswith("/sendMessage"):
            self.server.sent.append(body.get("text") or "")
            self._answer({"ok": True, "result": {"message_id": 1, "date": 1, "chat": {"id": 7, "type": "private", "first_name": "Ученик"}, "text": body.get("text") or ""}})
            return
        self._answer({"ok": False, "description": "unknown"})

    def log_message(self, fmt: str, *args) -> None:
        return


class TelegramMockTests(unittest.TestCase):
    def setUp(self):
        os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-mock-case-")
        reset_runtime()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _BotApi)
        self.server.updates = []
        self.server.sent = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        port = self.server.server_address[1]
        self.transport = AiogramTransport(f"http://127.0.0.1:{port}")

        class Confirmed:
            def get_me(self, token):
                return {"id": 100000, "is_bot": True, "username": "uchenik_test_bot"}

        use_api(lambda: Confirmed())

    def tearDown(self):
        self.transport.close()
        self.server.shutdown()
        self.server.server_close()

    def test_message_in_reply_out(self):
        connect_bot(TOKEN, autostart=False)
        code = begin_pairing()
        self.server.updates.append(
            {
                "update_id": 1,
                "message": {
                    "message_id": 1,
                    "date": 1,
                    "text": code,
                    "chat": {"id": 7, "type": "private", "first_name": "Ученик"},
                    "from": {"id": 7, "is_bot": False, "first_name": "Ученик"},
                },
            }
        )
        from uchenik.telegram_bot import poll_once

        result = poll_once(self.transport, timeout=0)
        self.assertTrue(result["polled"])
        self.assertTrue(self.server.sent)
        self.assertIn("Готово", self.server.sent[0])

    def test_forwarded_channel_post_is_saved(self):
        connect_bot(TOKEN, autostart=False)
        code = begin_pairing()
        db = connect()
        handle_update(
            db,
            {
                "update_id": 1,
                "message": {
                    "message_id": 1,
                    "text": code,
                    "chat": {"id": 7, "type": "private", "first_name": "Ученик"},
                    "from": {"id": 7, "is_bot": False, "first_name": "Ученик"},
                },
            },
        )
        result = handle_update(
            db,
            {
                "update_id": 2,
                "message": {
                    "message_id": 2,
                    "text": "Сегодня разбирали порог семнадцать.",
                    "chat": {"id": 7, "type": "private", "first_name": "Ученик"},
                    "from": {"id": 7, "is_bot": False, "first_name": "Ученик"},
                    "forward_origin": {"type": "channel", "chat": {"title": "Нейросети просто", "type": "channel"}},
                },
            },
        )
        self.assertIn("Сохранил пост", " ".join(result["replies"]))
        row = db.execute("SELECT title, body FROM documents").fetchone()
        self.assertEqual(row["title"], "Нейросети просто")
        self.assertIn("порог", row["body"])
        db.close()


if __name__ == "__main__":
    unittest.main()
