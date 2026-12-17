"""Карточка задачи, отмена, продолжение и проверка уведомления окна."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-tasks-")
os.environ["UCHENIK_VAULT"] = "memory"

from uchenik.auth import token_for  # noqa: E402
from uchenik.mcp_tasks import submit_task  # noqa: E402
from uchenik.server import Handler  # noqa: E402
from uchenik.store import connect  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402


class TaskHttpTests(unittest.TestCase):
    def setUp(self):
        os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-tasks-case-")
        os.environ["UCHENIK_VAULT"] = "memory"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_task_card_cancel_and_resume_use_the_version(self):
        created = submit_task({"intent": "разобрать урок", "context_id": "lesson"})
        task_id = created["task_id"]
        card = self._json("GET", f"/v1/tasks/{task_id}")
        self.assertEqual(card[0], 200)
        self.assertEqual(card[2].get("Connection"), "close")
        self.assertEqual(card[1]["status"], "queued")
        self.assertEqual(card[1]["version"], 1)
        self.assertEqual(card[1]["detail"], card[1]["summary"])
        early = self._json("GET", f"/v1/tasks/{task_id}/result")
        self.assertEqual(early[0], 409)
        self.assertEqual(early[1]["error"]["code"], "NOT_READY")
        stale = self._json("POST", f"/v1/tasks/{task_id}/cancel", {"expected_version": 2})
        self.assertEqual(stale[0], 409)
        self.assertEqual(stale[1]["error"]["code"], "CONFLICT")
        self.assertEqual(self._json("GET", f"/v1/tasks/{task_id}")[1]["status"], "queued")
        cancelled = self._json("POST", f"/v1/tasks/{task_id}/cancel", {"expected_version": 1})
        self.assertEqual(cancelled[0], 200)
        self.assertEqual(cancelled[1]["status"], "cancelled")
        self.assertEqual(cancelled[1]["summary"], "Задача отменена.")
        again = self._json("POST", f"/v1/tasks/{task_id}/cancel", {"expected_version": 1})
        self.assertEqual(again[0], 409)
        resumed = self._json("POST", f"/v1/tasks/{task_id}/resume", {"expected_version": cancelled[1]["version"]})
        self.assertEqual(resumed[0], 200)
        self.assertEqual(resumed[1]["status"], "queued")
        self.assertEqual(resumed[1]["summary"], "Задача снова в очереди.")
        missing = self._json("GET", "/v1/tasks/missing-task-id")
        self.assertEqual(missing[0], 404)
        self.assertEqual(missing[1]["error"]["code"], "NOT_FOUND")
        db = connect()
        try:
            kinds = [row["kind"] for row in db.execute("SELECT kind FROM schema_events WHERE stream='tasks'")]
        finally:
            db.close()
        self.assertIn("task.cancel_requested", kinds)
        self.assertIn("task.queued", kinds)

    def test_window_notification_is_recorded_and_other_channels_are_refused(self):
        ok = self._json("POST", "/v1/notifications/test", {"channel": "window"})
        self.assertEqual(ok[0], 200)
        if sys.platform in {"win32", "darwin"}:
            self.assertTrue(ok[1]["shown"])
            self.assertEqual(ok[1]["summary"], "Системное уведомление показано.")
        else:
            self.assertFalse(ok[1]["shown"])
            self.assertEqual(ok[1]["summary"], "Окно получило проверку.")
        refused = self._json("POST", "/v1/notifications/test", {"channel": "telegram"})
        self.assertEqual(refused[0], 503)
        self.assertEqual(refused[1]["error"]["code"], "TOOL_UNAVAILABLE")
        stranger = self._json("POST", "/v1/notifications/test", {"channel": "window"}, token="")
        self.assertEqual(stranger[0], 401)
        db = connect()
        try:
            row = db.execute(
                "SELECT kind, body FROM schema_events WHERE stream='notifications'"
            ).fetchone()
        finally:
            db.close()
        self.assertEqual(row["kind"], "notification.tested")
        body = json.loads(row["body"])
        self.assertEqual(body["channel"], "window")
        self.assertEqual(body["shown"], ok[1]["shown"])

    def _json(self, method: str, path: str, payload: dict | None = None, token: str | None = None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        request.add_header("Host", "127.0.0.1")
        request.add_header("Content-Type", "application/json")
        chosen = token_for("human") if token is None else token
        if chosen:
            request.add_header("Authorization", "Bearer " + chosen)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8")), dict(response.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8")), dict(exc.headers)
