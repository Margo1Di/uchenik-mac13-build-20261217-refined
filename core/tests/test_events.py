"""Поток событий и отдельный контекст диалога."""

from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid

os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-events-")
os.environ["UCHENIK_VAULT"] = "memory"

from http.server import ThreadingHTTPServer  # noqa: E402

from wsproto import ConnectionType, WSConnection  # noqa: E402
from wsproto.events import Request, TextMessage  # noqa: E402

from uchenik.auth import token_for  # noqa: E402
from uchenik.lifecycle import append_event  # noqa: E402
from uchenik.server import Handler  # noqa: E402
from uchenik.store import connect  # noqa: E402


class EventStreamTests(unittest.TestCase):
    def setUp(self):
        os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-events-case-")
        os.environ["UCHENIK_VAULT"] = "memory"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]
        self.sockets: list[socket.socket] = []
        self.streams: dict[int, WSConnection] = {}
        self.inbox: dict[int, list[dict]] = {}

    def tearDown(self):
        for item in self.sockets:
            try:
                item.close()
            except OSError:
                pass
        self.server.shutdown()
        self.server.server_close()

    def test_stream_replays_after_the_cursor_and_keeps_the_next_event(self):
        first = self._event("tasks", "task.queued", {"task_id": "one"})
        live = self._open("/v1/events?after_sequence=0")
        snapshot = self._frame(live)
        self.assertEqual(snapshot["type"], "snapshot")
        self.assertGreaterEqual(snapshot["sequence"], first)
        seen = self._frame(live)
        self.assertEqual(seen["event_id"], str(first))
        self.assertEqual(seen["type"], "task.queued")
        self.assertFalse(seen["gap"])
        second = self._event("tasks", "task.queued", {"task_id": "two"})
        caught = self._frame(live)
        self.assertEqual(caught["sequence"], second)
        live.close()
        again = self._open(f"/v1/events?after_sequence={first}")
        replay = self._frame(again)
        self.assertEqual(replay["type"], "snapshot")
        only = self._frame(again)
        self.assertEqual(only["event_id"], str(second))
        self.assertNotEqual(only["event_id"], str(first))
        again.close()

    def test_a_hole_in_the_log_is_marked_and_a_future_cursor_asks_to_reconnect(self):
        first = self._event("tasks", "task.queued", {"task_id": "hole"})
        db = connect()
        try:
            db.execute(
                "INSERT INTO schema_events(id, stream, seq, kind, body, created_utc) VALUES (?,?,?,?,?,?)",
                (first + 5, "gap", 1, "gap.marker", "{}", "2026-01-01T00:00:00+00:00"),
            )
            db.commit()
        finally:
            db.close()
        sock = self._open("/v1/events?after_sequence=0")
        self._frame(sock)
        skipped = None
        for _ in range(4):
            frame = self._frame(sock)
            if frame.get("sequence") == first + 5:
                skipped = frame
                break
        self.assertIsNotNone(skipped)
        self.assertTrue(skipped["gap"])
        sock.close()
        ahead = self._open("/v1/events?after_sequence=999999")
        error = self._frame(ahead)
        self.assertEqual(error["error"]["code"], "RECONNECT")
        self.assertLess(error["sequence"], 999999)
        snapshot = self._frame(ahead)
        self.assertEqual(snapshot["type"], "snapshot")
        self.assertEqual(snapshot["sequence"], error["sequence"])
        ahead.close()

    def test_the_same_secret_and_origin_guard_the_stream(self):
        refused = self._http("GET", "/v1/events", token="")
        self.assertEqual(refused[0], 401)
        foreign = self._open("/v1/events", origin="https://evil.example")
        status = foreign.recv(64)
        foreign.close()
        self.assertIn(b" 403 ", status)
        plain = self._http("GET", "/v1/events")
        self.assertEqual(plain[0], 426)
        self.assertEqual(plain[1]["error"]["code"], "RECONNECT")
        bad = self._open("/v1/events?after_sequence=soon")
        status = bad.recv(80)
        bad.close()
        self.assertIn(b" 400 ", status)

    def test_creating_a_context_is_one_event_and_a_repeat_does_not_make_another(self):
        key = str(uuid.uuid4())
        created = self._http("POST", "/v1/contexts", {"title": "Урок", "source_refs": ["lesson-1"]}, key=key)
        self.assertEqual(created[0], 201)
        context_id = created[1]["context_id"]
        self.assertNotIn("secret", json.dumps(created[1]))
        again = self._http("POST", "/v1/contexts", {"title": "Урок", "source_refs": ["lesson-1"]}, key=key)
        self.assertEqual(again[0], 200)
        self.assertEqual(again[1]["context_id"], context_id)
        clash = self._http("POST", "/v1/contexts", {"title": "Другой"}, key=key)
        self.assertEqual(clash[0], 409)
        self.assertEqual(clash[1]["error"]["code"], "CONFLICT")
        stolen = self._http("POST", "/v1/contexts", {"source_refs": ["/tmp/secret"]})
        self.assertEqual(stolen[0], 403)
        self.assertEqual(stolen[1]["error"]["code"], "SOURCE_FORBIDDEN")
        machine = self._http("POST", "/v1/contexts", {"title": "нет"}, token=token_for("machine"), key=str(uuid.uuid4()))
        self.assertEqual(machine[0], 403)
        sock = self._open("/v1/events?after_sequence=0", token=token_for("machine"))
        found = None
        for _ in range(6):
            frame = self._frame(sock)
            if frame.get("type") == "context.created" and frame["payload"]["context_id"] == context_id:
                found = frame
                break
        self.assertIsNotNone(found)
        self.assertEqual(found["stream_id"], "contexts")
        sock.close()

    def _event(self, stream: str, kind: str, body: dict) -> int:
        db = connect()
        try:
            append_event(db, stream, kind, body)
            row = db.execute("SELECT MAX(id) FROM schema_events").fetchone()
            return int(row[0])
        finally:
            db.close()

    def _open(self, path: str, token: str | None = None, origin: str | None = None) -> socket.socket:
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=3)
        self.sockets.append(sock)
        host = f"127.0.0.1:{self.port}"
        chosen = token_for("human") if token is None else token
        headers = [(b"Origin", (origin or f"http://{host}").encode())]
        if chosen:
            headers.append((b"Authorization", b"Bearer " + chosen.encode()))
        ws = WSConnection(ConnectionType.CLIENT)
        sock.sendall(ws.send(Request(host=host, target=path, extra_headers=headers)))
        self.streams[id(sock)] = ws
        return sock

    def _frame(self, sock: socket.socket, timeout: float = 2) -> dict:
        ws = self.streams[id(sock)]
        queued = self.inbox.setdefault(id(sock), [])
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if queued:
                return queued.pop(0)
            sock.settimeout(max(0.05, deadline - time.monotonic()))
            try:
                data = sock.recv(65536)
            except TimeoutError:
                continue
            if not data:
                break
            ws.receive_data(data)
            for event in ws.events():
                if isinstance(event, TextMessage) and event.message_finished:
                    queued.append(json.loads(event.data))
        if queued:
            return queued.pop(0)
        self.fail("кадр потока не пришёл")

    def _http(self, method: str, path: str, payload: dict | None = None, token: str | None = None, key: str | None = None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method)
        request.add_header("Host", "127.0.0.1")
        request.add_header("Content-Type", "application/json")
        chosen = token_for("human") if token is None else token
        if chosen:
            request.add_header("Authorization", "Bearer " + chosen)
        if key:
            request.add_header("Idempotency-Key", key)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
