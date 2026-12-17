"""Настоящий агент меняется только после кнопки привязанного Telegram."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path

os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-phone-")

from uchenik.kb.changes import apply_change, outcome, rollback_change  # noqa: E402
from uchenik.kb.phone_approval import pending  # noqa: E402
from uchenik.kb.proposals import challenge, confirm  # noqa: E402
from uchenik.learn import import_files  # noqa: E402
from uchenik.server import Handler, LoopbackServer  # noqa: E402
from uchenik.store import connect  # noqa: E402
from uchenik.telegram_bot import connect_bot, handle_update, reset_runtime, use_api  # noqa: E402

LESSON = (Path(__file__).parent / "fixtures" / "lesson-card.md").read_text(encoding="utf-8")
TOKEN = "100000:TESTTOKENTESTTOKENTEST"


def key() -> str:
    return str(uuid.uuid4())


class PhoneGrantTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="uchenik-phone-"))
        self.agents = self.home / "agent-home"
        os.environ["UCHENIK_HOME"] = str(self.home)
        os.environ["UCHENIK_AGENT_HOME"] = str(self.agents)
        reset_runtime()
        use_api(lambda: type("Me", (), {"get_me": lambda self, token: {"id": 1, "is_bot": True}, "close": lambda self: None})())
        self.writer = self.agents / ".claude" / "agents" / "writer.md"
        self.writer.parent.mkdir(parents=True)
        self.original = "# Писатель\nПишет тексты.\n".encode()
        self.writer.write_bytes(self.original)
        self.claude = self.agents / ".claude" / "CLAUDE.md"
        self.claude.write_text("глобальная инструкция\n", encoding="utf-8")
        connect_bot(TOKEN, autostart=False)
        db = connect()
        paired = handle_update(
            db,
            {"update_id": 1, "message": {"message_id": 1, "from": {"id": 7, "is_bot": False}, "chat": {"id": 7, "type": "private"}, "text": "/start"}},
        )
        self.assertEqual(paired["reason"], "paired")
        import_files(db, [{"name": "lesson-card.md", "text": LESSON}])
        self.db = db

    def tearDown(self):
        self.db.close()
        reset_runtime()

    def _callback(self, user_id: int, data: str, update_id: int) -> dict:
        return handle_update(
            self.db,
            {
                "update_id": update_id,
                "callback_query": {
                    "id": str(update_id),
                    "from": {"id": user_id, "is_bot": False},
                    "message": {"chat": {"id": user_id, "type": "private"}},
                    "data": data,
                },
            },
        )

    def test_only_the_paired_button_writes_and_rollback_is_exact(self):
        item = outcome(self.db)["give"][0]
        opened = challenge(self.db, {"proposal_id": item["id"], "version": item["version"], "digest": item["digest"]}, key(), "human")
        body = json.dumps(opened)
        button = pending()[-1]
        token = button["inline"]
        self.assertTrue(token.startswith("y:"))
        self.assertNotIn(token, body)
        self.assertIn(item["digest"], button["text"])
        self.assertIn("Разрешить", button["text"])
        nonce = opened["data"]["nonce"]
        self.server = LoopbackServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{self.server.server_address[1]}/v1/human-approval/confirm"
        try:
            request = urllib.request.Request(
                url,
                data=json.dumps(
                    {
                        "challenge_id": opened["data"]["challenge_id"],
                        "nonce": nonce,
                        "version": item["version"],
                        "digest": item["digest"],
                        "scope_id": "test-agent",
                        "budget_id": "0",
                    }
                ).encode(),
                method="POST",
            )
            request.add_header("Content-Type", "application/json")
            request.add_header("Idempotency-Key", key())
            request.add_header("X-Uchenik-Actor", "human")
            from uchenik.auth import token_for

            request.add_header("Authorization", "Bearer " + token_for("human"))
            with self.assertRaises(urllib.error.HTTPError) as http_error:
                urllib.request.urlopen(request)
            self.assertEqual(http_error.exception.code, 403)
            forged = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "from uchenik.kb.trust import grant_phone\n"
                    "import os\n"
                    "grant_phone(os.environ['CID'], os.environ['NONCE'], os.environ['DIG'], int(os.environ['VER']), 'ab'*16)\n",
                ],
                cwd=str(Path(__file__).resolve().parents[2]),
                env={
                    **os.environ,
                    "PYTHONPATH": "core",
                    "UCHENIK_HOME": str(self.home),
                    "CID": opened["data"]["challenge_id"],
                    "NONCE": nonce,
                    "DIG": item["digest"],
                    "VER": str(item["version"]),
                },
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(forged.returncode, 0)
            self.assertEqual(self.writer.read_bytes(), self.original)
            foreign = self._callback(99, token, 2)
            self.assertNotEqual(foreign.get("reason"), "allowed")
            self.assertEqual(self.writer.read_bytes(), self.original)
            allowed = self._callback(7, token, 3)
            self.assertEqual(allowed["reason"], "allowed")
            replay = self._callback(7, token, 4)
            self.assertNotEqual(replay.get("reason"), "allowed")
            approved = confirm(
                self.db,
                {
                    "challenge_id": opened["data"]["challenge_id"],
                    "nonce": nonce,
                    "version": item["version"],
                    "digest": item["digest"],
                    "scope_id": "test-agent",
                    "budget_id": "0",
                },
                key(),
                "human",
            )
            applied = apply_change(
                self.db,
                item["id"],
                {"expected_version": approved["version"], "approval_id": opened["data"]["challenge_id"]},
                key(),
                "human",
            )
            self.assertTrue(applied["data"]["production_written"])
            self.assertIn("## Шаги", self.writer.read_text(encoding="utf-8"))
            self.assertNotEqual(self.writer.read_bytes(), self.original)
            self.assertEqual(self.claude.read_text(encoding="utf-8"), "глобальная инструкция\n")
            rolled = rollback_change(
                self.db,
                applied["data"]["execution_id"],
                {"expected_version": 1, "approval_ref": opened["data"]["challenge_id"]},
                key(),
                "human",
            )
            self.assertFalse(rolled["data"]["applied"])
            self.assertEqual(self.writer.read_bytes(), self.original)
            self.assertEqual(hashlib.sha256(self.writer.read_bytes()).hexdigest(), hashlib.sha256(self.original).hexdigest())
        finally:
            self.server.shutdown()
            self.server.server_close()
