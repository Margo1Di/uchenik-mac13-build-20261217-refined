"""Ручки курса, страница, «это», версии знания и вызов по MCP."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path

os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-learning3-")

from uchenik.coursebook import judge_streams  # noqa: E402
from uchenik.kb.errors import KbError  # noqa: E402
from uchenik.kb.lesson_sense import Sitting, add_position, questions_for_page, read_position  # noqa: E402
from uchenik.learn import import_files  # noqa: E402
from uchenik.mcp_http import handle as mcp_handle  # noqa: E402
from uchenik.server import Handler, LoopbackServer  # noqa: E402
from uchenik.store import connect  # noqa: E402

LESSON = (Path(__file__).parent / "fixtures" / "lesson-card.md").read_text(encoding="utf-8")
SCHOOL = "https://school.example/course"


def key() -> str:
    return str(uuid.uuid4())


class SenseTests(unittest.TestCase):
    def setUp(self):
        os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-sense-")

    def test_page_questions_come_from_the_page(self):
        ready = questions_for_page({"number": 4, "read": True, "text": "Порог 17. Кроме воскресенья."})
        values = {item["value"] for item in ready["questions"]}
        self.assertEqual(ready["status"], "ready")
        self.assertIn("17", values)
        self.assertIn("воскресенья", values)
        self.assertTrue(all(item["from_page"] for item in ready["questions"]))
        for bad in (
            {"number": 5, "read": False, "text": "Порог 99."},
            {"number": 6, "read": True, "damaged": True, "text": "Порог 99."},
        ):
            gap = questions_for_page(bad)
            self.assertEqual(gap["status"], "gap")
            self.assertEqual(gap["questions"], [])
            self.assertNotIn("99", json.dumps(gap))

    def test_this_keeps_the_note_and_the_correction(self):
        sitting = Sitting()
        sitting.mark("моя пометка")
        phrase = sitting.point("Порог семнадцать")
        self.assertEqual(phrase["kind"], "phrase")
        screen = sitting.point("сохрани это", screen="кнопка на кадре")
        self.assertEqual(screen["kind"], "screen")
        self.assertEqual(screen["target"], "кнопка на кадре")
        thought = sitting.point("Сначала кажется, что порог про цвет. Потом видно, что это про порядок блоков на странице.")
        self.assertEqual(thought["kind"], "thought")
        fixed = sitting.point("нет, это про подпись", screen="подпись внизу")
        self.assertEqual(fixed["target"], "подпись внизу")
        self.assertEqual(fixed["note"], "моя пометка")
        self.assertEqual(sitting.bindings[-2]["kind"], "thought")

    def test_two_versions_keep_both_sources(self):
        first = add_position("Порог", "17", "страница 4")
        again = add_position("Порог", "17", "страница 4")
        self.assertTrue(again["duplicate"])
        self.assertEqual(again["version"], first["version"])
        second = add_position("Порог", "18", "поправка ученика")
        self.assertEqual(second["version"], 2)
        self.assertTrue(second["conflict"])
        self.assertEqual(read_position("Порог", 1)["source"], "страница 4")
        self.assertEqual(read_position("Порог", 2)["text"], "18")
        self.assertNotEqual(read_position("Порог", 1)["text"], read_position("Порог", 2)["text"])

    def test_streams_need_permission_and_a_real_signal(self):
        with self.assertRaises(KbError) as denied:
            judge_streams("lesson", allowed=False, hearing=True, seeing=True)
        self.assertEqual(denied.exception.code, "PERMISSION_REQUIRED")
        with self.assertRaises(KbError) as gap:
            judge_streams("lesson", allowed=True, hearing=False, seeing=False)
        self.assertEqual(gap.exception.code, "CAPTURE_GAP")
        ready = judge_streams("lesson", allowed=True, hearing=True, seeing=False)
        self.assertTrue(ready["hear"])
        self.assertFalse(ready["model_called"])

    def test_mcp_pages_raw_and_derived(self):
        db = connect()
        import_files(db, [{"name": "lesson-card.md", "text": LESSON}])
        db.close()
        denied = mcp_handle(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "uchenik_search", "arguments": {"query": "порог", "profile": {"effects": []}}}}
        )
        self.assertTrue(denied["result"]["isError"])
        first = mcp_handle(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "uchenik_search", "arguments": {"query": "", "limit": 2, "profile": {"effects": ["raw"]}}},
            }
        )
        page = json.loads(first["result"]["content"][0]["text"])
        self.assertEqual(len(page["articles"]), 2)
        self.assertTrue(page["next_cursor"])
        self.assertIn("body", page["articles"][0])
        second = mcp_handle(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "uchenik_search",
                    "arguments": {"query": "", "limit": 2, "cursor": page["next_cursor"], "profile": {"effects": ["derived"]}},
                },
            }
        )
        more = json.loads(second["result"]["content"][0]["text"])
        self.assertTrue(more["articles"])
        self.assertNotIn("body", more["articles"][0])
        self.assertNotEqual(page["articles"][0]["id"], more["articles"][0]["id"])
        opened = mcp_handle(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "uchenik_read",
                    "arguments": {"knowledge_id": page["articles"][0]["id"], "version": 1, "profile": {"effects": ["derived"]}},
                },
            }
        )
        body = json.loads(opened["result"]["content"][0]["text"])
        self.assertEqual(body["body"], "")
        self.assertTrue(body["derived"])
        self.assertEqual(body["version"], 1)


class CourseHandleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = LoopbackServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-handles-")

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.url + path, data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", "application/json")
            request.add_header("Idempotency-Key", key())
        request.add_header("X-Uchenik-Actor", "human")
        from uchenik.auth import token_for

        request.add_header("Authorization", "Bearer " + token_for("human"))
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def test_schedule_and_preflight_answer(self):
        status, missing = self.call(
            "POST",
            "/v1/schedules",
            {"source_id": "нет", "start_local": "2027-06-02T10:00", "timezone": "Europe/Moscow", "end_condition": "once", "scope_id": "course", "budget_id": "0"},
        )
        self.assertEqual(status, 403, missing)
        status, source = self.call("POST", "/v1/sources", {"type": "meeting", "origin": SCHOOL, "title": "Вебинар"})
        self.assertEqual(status, 200, source)
        source_id = source["data"]["id"]
        status, made = self.call(
            "POST",
            "/v1/schedules",
            {"source_id": source_id, "start_local": "2027-06-02T10:00", "timezone": "Europe/Moscow", "end_condition": "once", "scope_id": "course", "budget_id": "0"},
        )
        self.assertEqual(status, 200, made)
        lesson = made["data"]["lesson"]
        self.assertEqual(lesson["version"], 1)
        status, moved = self.call(
            "PATCH",
            "/v1/schedules/" + lesson["id"],
            {"expected_version": 1, "start_local": "2027-06-02T11:00", "timezone": "Europe/Moscow"},
        )
        self.assertEqual(status, 200, moved)
        self.assertEqual(moved["data"]["lesson"]["version"], 2)
        status, stale = self.call("POST", "/v1/schedules/" + lesson["id"] + "/cancel", {"expected_version": 1})
        self.assertEqual(status, 400, stale)
        status, cancelled = self.call("POST", "/v1/schedules/" + lesson["id"] + "/cancel", {"expected_version": 2})
        self.assertEqual(status, 200, cancelled)
        self.assertEqual(cancelled["data"]["lesson"]["state"], "cancelled")
        status, gap = self.call("POST", "/v1/sessions/" + source_id + "/preflight", {"expected_version": 1})
        self.assertEqual(gap["error"]["code"], "PERMISSION_REQUIRED")
        status, rights = self.call(
            "POST",
            "/v1/rights",
            {"source_scope": {"origin": SCHOOL}, "effects": ["metadata", "read", "capture", "retain"],
             "purpose": "проверить потоки", "evidence_refs": ["synthetic-session-fixture"]},
        )
        self.assertEqual(status, 200, rights)
        self.assertTrue(rights["data"]["usable"])
        status, checked = self.call("POST", "/v1/sessions/" + source_id + "/preflight", {"expected_version": 1})
        self.assertEqual(status, 409, checked)
        self.assertEqual(checked["error"]["code"], "CAPTURE_GAP")
