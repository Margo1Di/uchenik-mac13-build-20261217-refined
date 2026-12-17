"""Один номер задачи в кабинете, Telegram и MCP. Первый урок VS Code без ручной правки."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-cross-")
os.environ["UCHENIK_VAULT"] = "memory"
os.environ["UCHENIK_SKIP_OPEN"] = "1"

from uchenik.auth import token_for  # noqa: E402
from uchenik.connect import handle_request  # noqa: E402
from uchenik.mcp_http import handle as mcp_handle  # noqa: E402
from uchenik.mcp_tasks import submit_task, task_status  # noqa: E402
from uchenik.server import Handler  # noqa: E402
from uchenik.store import connect  # noqa: E402
from uchenik.telegram_bot import handle_phrase  # noqa: E402


class CrossPathTests(unittest.TestCase):
    def setUp(self):
        os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-cross-case-")
        os.environ["UCHENIK_VAULT"] = "memory"
        os.environ["UCHENIK_SKIP_OPEN"] = "1"
        self.home = Path(tempfile.mkdtemp(prefix="uchenik-cross-home-"))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_uc16_cabinet_telegram_and_mcp_share_one_task(self):
        created = submit_task({"intent": "сквозной путь", "context_id": "lesson"})
        task_id = created["task_id"]
        activity = self._json("GET", "/v1/activity")
        self.assertEqual(activity[0], 200)
        self.assertIn(task_id, [item["id"] for item in activity[1]["tasks"]])
        card = self._json("GET", f"/v1/tasks/{task_id}")
        self.assertEqual(card[1]["task_id"], task_id)
        self.assertEqual(card[1]["status"], "queued")
        db = connect()
        try:
            listed = handle_phrase(db, "Что нового?", origin="telegram", allow_model=False)
            continued = handle_phrase(db, f"продолжи {task_id}", origin="telegram", allow_model=False)
        finally:
            db.close()
        self.assertIn(task_id, listed["replies"][0])
        self.assertEqual(continued["task_id"], task_id)
        self.assertEqual(continued["status"], "queued")
        self.assertFalse(continued["model_called"])
        seen = _tool("uchenik_task_status", {"task_id": task_id})
        self.assertEqual(seen["task_id"], task_id)
        cancelled = self._json("POST", f"/v1/tasks/{task_id}/cancel", {"expected_version": 1})
        self.assertEqual(cancelled[1]["status"], "cancelled")
        db = connect()
        try:
            again = handle_phrase(db, f"продолжи {task_id}", origin="telegram", allow_model=False)
        finally:
            db.close()
        # Повтор — отдельная попытка, не перезапись отменённой задачи.
        retry_id = again["task_id"]
        self.assertNotEqual(retry_id, task_id)
        retried = task_status(retry_id)
        self.assertEqual(retried["parent_task_id"], task_id)
        self.assertEqual(retried["context_id"], "lesson")
        self.assertEqual(retried["attempt"], 2)
        self.assertEqual(again["status"], "queued")
        self.assertEqual(task_status(task_id)["status"], "cancelled")
        self.assertEqual(task_status(retry_id)["status"], "queued")
        self.assertEqual(_tool("uchenik_task_status", {"task_id": retry_id})["parent_task_id"], task_id)

    def test_uc30_vscode_lesson_steps_without_a_hand_edit(self):
        for system, config in (
            ("Darwin", self.home / "Library" / "Application Support" / "Code" / "User" / "mcp.json"),
            ("Windows", self.home / "Roam" / "Code" / "User" / "mcp.json"),
        ):
            self._windows_env(system)
            config.parents[1].mkdir(parents=True, exist_ok=True)
            self.assertFalse(config.exists())
            prepared = handle_request({"id": "vscode"}, self.home, system)
            self.assertEqual(prepared["status"], "needs_confirm", prepared.get("summary"))
            result = handle_request({"id": "vscode", "confirm": prepared["preview_id"]}, self.home, system)
            self.assertEqual(result["status"], "completed", result)
            saved = json.loads(config.read_text(encoding="utf-8"))
            self.assertEqual(saved["servers"]["uchenik"]["type"], "stdio")
            created = submit_task({"intent": "первый урок"})
            seen = task_status(created["task_id"])
            catalog = _tool("uchenik_course_catalog", {})
            self.assertEqual(seen["task_id"], created["task_id"])
            self.assertEqual(seen["status"], "queued")
            self.assertIn("lessons", catalog)
            self.assertFalse(catalog.get("model_called"))

    def _windows_env(self, system: str) -> None:
        if system == "Windows":
            os.environ["APPDATA"] = str(self.home / "Roam")
            os.environ["LOCALAPPDATA"] = str(self.home / "Local")
        else:
            os.environ.pop("APPDATA", None)
            os.environ.pop("LOCALAPPDATA", None)

    def _json(self, method: str, path: str, payload: dict | None = None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        request.add_header("Host", "127.0.0.1")
        request.add_header("Content-Type", "application/json")
        request.add_header("Authorization", "Bearer " + token_for("human"))
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


def _tool(name: str, arguments: dict) -> dict:
    message = mcp_handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
    return json.loads(message["result"]["content"][0]["text"])
