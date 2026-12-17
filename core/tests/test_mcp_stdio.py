"""MCP ядра: десять методов, латинские имена, мост не открывает свою базу."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

os.environ.setdefault("UCHENIK_HOME", tempfile.mkdtemp(prefix="uchenik-mcp-"))

from uchenik import __version__  # noqa: E402
from uchenik.mcp_http import CONTRACT_TOOLS, handle  # noqa: E402
from uchenik.server import Handler, LoopbackServer  # noqa: E402
from uchenik.store import add_document, connect  # noqa: E402

_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
ROOT = Path(__file__).resolve().parents[2]


def _frame(payload: dict) -> bytes:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


def _read_frame(stream) -> dict:
    headers = {}
    while True:
        line = stream.readline()
        if not line:
            raise AssertionError("мост закрылся")
        if line in (b"\r\n", b"\n"):
            break
        name, value = line.split(b":", 1)
        headers[name.strip().lower()] = value.strip()
    length = int(headers[b"content-length"])
    return json.loads(stream.read(length).decode("utf-8"))


class McpToolsTests(unittest.TestCase):
    def test_contract_names_are_latin_and_have_no_approve(self):
        tools = handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = [item["name"] for item in tools["result"]["tools"]]
        for required in CONTRACT_TOOLS:
            self.assertIn(required, names)
        self.assertEqual(len(CONTRACT_TOOLS), 10)
        for name in names:
            self.assertRegex(name, _NAME)
            self.assertFalse(any("а" <= char.lower() <= "я" or char in "ёЁ" for char in name))
        self.assertFalse(any("approve" in name for name in names))
        source = (ROOT / "core" / "uchenik" / "mcp_server.py").read_text(encoding="utf-8")
        self.assertNotIn("uchenik.store", source)
        self.assertNotIn("sqlite", source)
        self.assertNotIn("import_directory", source)

    def test_search_read_dialog_and_task_roundtrip_do_not_call_a_model(self):
        db = connect()
        add_document(db, "урок", "Порог", "Порог входа в практику равен трём примерам.")
        db.commit()
        db.close()
        found = handle(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "uchenik_search", "arguments": {"query": "порог"}}}
        )
        text = found["result"]["content"][0]["text"]
        self.assertIn("model_called", text)
        self.assertIn("false", text.lower())
        self.assertNotIn("directory", json.dumps(handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}), ensure_ascii=False))
        submitted = _payload(
            handle(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "uchenik_submit_task",
                        "arguments": {"intent": "разобрать порог", "idempotency_key": "same-key-1", "context_id": "ctx1"},
                    },
                }
            )
        )
        self.assertEqual(submitted["status"], "queued")
        self.assertFalse(submitted["done"])
        self.assertNotIn("выполнено", submitted["summary"].lower())
        again = _payload(
            handle(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "uchenik_submit_task",
                        "arguments": {"intent": "разобрать порог", "idempotency_key": "same-key-1", "context_id": "ctx1"},
                    },
                }
            )
        )
        self.assertEqual(again["task_id"], submitted["task_id"])
        status = _payload(
            handle(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "uchenik_task_status", "arguments": {"task_id": submitted["task_id"]}},
                }
            )
        )
        self.assertEqual(status["status"], "queued")
        self.assertEqual(status["context_id"], "ctx1")
        early = _payload(
            handle(
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "uchenik_get_result", "arguments": {"task_id": submitted["task_id"]}},
                }
            )
        )
        self.assertEqual(early["error"], "NOT_READY")
        refused = handle(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "uchenik_submit_task", "arguments": {"intent": "прочитать", "directory": "/tmp/secret"}},
            }
        )
        self.assertTrue(refused["result"]["isError"])
        self.assertIn("нельзя", refused["result"]["content"][0]["text"])
        cancelled = _payload(
            handle(
                {
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {"name": "uchenik_cancel_task", "arguments": {"task_id": submitted["task_id"], "expected_version": status["version"]}},
                }
            )
        )
        self.assertEqual(cancelled["status"], "cancelled")
        spoken = _payload(
            handle(
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {"name": "uchenik_dialog", "arguments": {"message": "что за порог", "context_id": "ctx1"}},
                }
            )
        )
        self.assertEqual(spoken["context_id"], "ctx1")
        self.assertFalse(spoken["model_called"])
        self.assertIn("Порог", spoken["summary"])
        health = _payload(handle({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "uchenik_status", "arguments": {}}}))
        self.assertEqual(health["core"], "running")
        self.assertEqual(health["version"], __version__)

    @unittest.skipUnless(sys.platform == 'win32', 'Windows windowless pipe handles')
    def test_windowless_process_restores_inherited_mcp_pipes(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        class Echo(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_POST(self):
                message = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                raw = json.dumps({'jsonrpc': '2.0', 'id': message['id'], 'result': {'restored_pipes': True}}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers(); self.wfile.write(raw)
        server = ThreadingHTTPServer(('127.0.0.1', 0), Echo)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        env = {k: v for k, v in os.environ.items() if k.upper() in {'SYSTEMROOT', 'WINDIR', 'PATH', 'TEMP', 'TMP'}}
        env.update(PYTHONPATH=str(ROOT / 'core'), UCHENIK_TOKEN='fixture-only',
                   UCHENIK_CORE_URL='http://127.0.0.1:' + str(server.server_address[1]))
        code = 'import sys; from uchenik.mcp_server import main; sys.stdin=None; sys.stdout=None; main()'
        try:
            result = subprocess.run([sys.executable, '-c', code], input=b'{"jsonrpc":"2.0","id":1,"method":"initialize"}\n',
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors='replace'))
            self.assertTrue(json.loads(result.stdout)['result']['restored_pipes'])
        finally:
            server.shutdown(); server.server_close(); thread.join(timeout=5)

    def test_stdio_bridge_calls_the_running_core(self):
        core_home = tempfile.mkdtemp(prefix="uchenik-core-home-")
        bridge_home = tempfile.mkdtemp(prefix="uchenik-bridge-home-")
        previous = os.environ.get("UCHENIK_HOME")
        os.environ["UCHENIK_HOME"] = core_home
        db = connect()
        add_document(db, "урок", "Мост", "Мост ходит в ядро, а не в свою базу.")
        db.commit()
        db.close()
        server = LoopbackServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=0.2) as response:
                    if response.status == 200:
                        break
            except OSError:
                time.sleep(0.05)
        env = os.environ.copy()
        env["UCHENIK_HOME"] = bridge_home
        env["UCHENIK_CORE_URL"] = f"http://127.0.0.1:{port}"
        env["PYTHONPATH"] = str(ROOT / "core")
        from uchenik.auth import token_for

        # Мост в другой папке данных: секрет машины передаём явно, как в настройке клиента.
        env["UCHENIK_TOKEN"] = token_for("machine")
        proc = subprocess.Popen(
            [sys.executable, "-m", "uchenik", "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            cwd=bridge_home,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(_frame({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}))
            proc.stdin.write(
                _frame(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "uchenik_search", "arguments": {"query": "мост"}},
                    }
                )
            )
            proc.stdin.write(
                _frame(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "uchenik_submit_task", "arguments": {"intent": "проверить мост"}},
                    }
                )
            )
            proc.stdin.flush()
            started = _read_frame(proc.stdout)
            self.assertEqual(started["result"]["serverInfo"]["name"], "uchenik")
            found = _read_frame(proc.stdout)
            body = json.loads(found["result"]["content"][0]["text"])
            self.assertTrue(any(item["title"] == "Мост" for item in body["hits"]))
            task = json.loads(_read_frame(proc.stdout)["result"]["content"][0]["text"])
            self.assertEqual(task["status"], "queued")
            saved = connect()
            try:
                row = saved.execute("SELECT status FROM tasks WHERE id=?", (task["task_id"],)).fetchone()
            finally:
                saved.close()
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], "queued")
            self.assertFalse((Path(bridge_home) / "uchenik.sqlite").exists())
            proc.stdin.write(b'{"jsonrpc":"2.0","id":9,"method":"initialize","params":{"protocolVersion":"2025-11-25"}}\n')
            proc.stdin.flush()
            line = proc.stdout.readline()
            answered = json.loads(line.decode("utf-8"))
            self.assertEqual(answered["result"]["protocolVersion"], "2025-11-25")
            self.assertEqual(answered["result"]["serverInfo"]["name"], "uchenik")
        finally:
            if proc.stdin:
                proc.stdin.close()
            if proc.stdout:
                proc.stdout.close()
            proc.kill()
            proc.wait(timeout=5)
            server.shutdown()
            server.server_close()
            if previous is None:
                os.environ.pop("UCHENIK_HOME", None)
            else:
                os.environ["UCHENIK_HOME"] = previous


def _payload(message: dict) -> dict:
    return json.loads(message["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
