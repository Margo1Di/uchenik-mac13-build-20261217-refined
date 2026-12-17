"""Права до чтения, все уроки, закрытые уроки, плеер без скачивания."""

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

os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-course-")

from uchenik.coursebook import grant_rights, lesson_coverage, save_lessons, walk  # noqa: E402
from uchenik.kurs import adopt  # noqa: E402
from uchenik.server import Handler, LoopbackServer  # noqa: E402
from uchenik.store import connect  # noqa: E402

SCHOOL = "https://school.example/course"
OTHER = "https://second.example/course"


def key() -> str:
    return str(uuid.uuid4())


def anchors(count: int, locked_at: int | None = None) -> list[dict]:
    rows = []
    for number in range(1, count + 1):
        text = f"Урок {number}"
        if locked_at == number:
            text = "Урок закрыт до мая"
        rows.append({"href": f"{SCHOOL}/lesson/{number}", "text": text})
    return rows


class FakePage:
    def __init__(self, pages: dict):
        self.pages = pages
        self.gotos: list[str] = []
        self.url = ""

    def goto(self, url: str) -> None:
        self.gotos.append(url)
        self.url = url
        if self.pages.get(url, {}).get("boom"):
            raise RuntimeError("страница не ответила")

    def snap(self) -> dict:
        return self.pages.get(self.url, {})

    def player(self) -> dict:
        return self.pages.get(self.url, {}).get("player") or {"present": False}


class CourseBookTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="uchenik-course-"))
        os.environ["UCHENIK_HOME"] = str(self.home)

    def test_without_rights_nothing_is_opened(self):
        page = FakePage({})
        result = walk(page, None, anchors(4))
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(page.gotos, [])
        self.assertIn("разрешение", result["summary"])
        self.assertTrue(all(item["downloaded"] is False for item in result["lessons"]))
        self.assertEqual(len(result["lessons"]), 4)

    def test_all_lessons_locked_and_player_without_download(self):
        pages = {}
        for number in range(1, 16):
            pages[f"{SCHOOL}/lesson/{number}"] = {"title": f"Урок {number}", "player": {"present": False}}
        pages[f"{SCHOOL}/lesson/3"] = {
            "title": "Урок 3",
            "player": {"present": True, "current": 12.4, "duration": 100, "ranges": [[0, 12.4]]},
        }
        page = FakePage(pages)
        rights = {"effects": ["metadata", "read"], "revoked": False}
        result = walk(page, rights, anchors(15, locked_at=2))
        self.assertEqual(len(result["lessons"]), 15)
        self.assertNotIn(f"{SCHOOL}/lesson/2", page.gotos)
        locked = next(item for item in result["lessons"] if item["id"] == "2")
        self.assertEqual(locked["state"], "locked")
        played = next(item for item in result["lessons"] if item["id"] == "3")
        self.assertEqual(played["state"], "partial")
        self.assertEqual(played["minute"], "0:12")
        self.assertFalse(played["downloaded"])
        self.assertNotIn("mp4", json.dumps(played))
        self.assertEqual(result["status"], "partial")
        self.assertNotIn("завершён", result["summary"].replace("не завершён", ""))
        self.assertFalse(result["downloaded"])

    def test_two_schools_and_a_stop_reason(self):
        rights = {"effects": ["read"], "revoked": False}
        first = walk(FakePage({}), rights, anchors(2))
        second_anchors = [{"href": f"{OTHER}/lesson/{number}", "text": f"Урок {number}"} for number in (1, 2)]
        second = walk(FakePage({}), rights, second_anchors)
        schools = {SCHOOL: first, OTHER: second}
        self.assertEqual(set(schools), {SCHOOL, OTHER})
        self.assertEqual(first["coverage"]["known"], 2)
        self.assertEqual(second["coverage"]["known"], 2)
        broken = FakePage({f"{SCHOOL}/lesson/1": {"boom": True}})
        stopped = walk(broken, rights, anchors(1))
        self.assertEqual(stopped["status"], "failed")
        self.assertIn("страница не ответила", stopped["summary"])
        self.assertNotIn("Проход остановился", stopped["summary"])

    def test_resume_skips_covered_lessons(self):
        rights = {"effects": ["read"], "revoked": False}
        page = FakePage({f"{SCHOOL}/lesson/{number}": {"title": f"Урок {number}"} for number in range(1, 5)})
        first = walk(page, rights, anchors(4))
        done = [item for item in first["lessons"] if item["id"] in {"1", "2"}]
        for item in done:
            item["state"] = "covered"
        again = FakePage({f"{SCHOOL}/lesson/{number}": {"title": f"Урок {number}"} for number in range(1, 5)})
        second = walk(again, rights, anchors(4), previous=done)
        self.assertNotIn(f"{SCHOOL}/lesson/1", again.gotos)
        self.assertNotIn(f"{SCHOOL}/lesson/2", again.gotos)
        self.assertIn(f"{SCHOOL}/lesson/3", again.gotos)
        self.assertEqual(len(second["lessons"]), 4)

    def test_adopt_does_not_write_a_file(self):
        adopt("нет-такого")
        self.assertFalse((self.home / "agents").exists())

    def test_source_has_no_downloader_or_console_spawn(self):
        text = Path(__file__).resolve().parents[1].joinpath("uchenik", "kurs.py").read_text(encoding="utf-8")
        self.assertNotIn("yt-dlp", text)
        self.assertNotIn("subprocess", text)


class CourseHttpTests(unittest.TestCase):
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
        os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-course-http-")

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

    def test_rights_plan_and_coverage_over_http(self):
        status, denied = self.call("POST", "/v1/rights", {"source_scope": {"origin": SCHOOL}, "effects": ["read"], "purpose": ""})
        self.assertEqual(status, 400)
        status, rights = self.call(
            "POST",
            "/v1/rights",
            {"source_scope": {"origin": SCHOOL}, "effects": ["metadata", "read"], "purpose": "пройти свой курс"},
        )
        self.assertEqual(status, 200, rights)
        self.assertIn("read", rights["data"]["effects"])
        status, source = self.call("POST", "/v1/sources", {"type": "browser", "origin": SCHOOL, "title": "Первая школа"})
        self.assertEqual(status, 200)
        self.assertEqual(source["data"]["state"], "draft")
        status, other = self.call("POST", "/v1/sources", {"type": "browser", "origin": OTHER, "title": "Вторая школа"})
        self.assertEqual(status, 200)
        status, courses = self.call("GET", "/v1/courses")
        self.assertEqual(len(courses["data"]["courses"]), 2)
        status, plan = self.call(
            "POST",
            "/v1/learning-plans",
            {"source_id": source["data"]["id"], "lesson_ids": ["1", "2"], "scope_id": "course"},
        )
        self.assertEqual(status, 200, plan)
        db = connect()
        save_lessons(
            db,
            SCHOOL,
            [{"id": "2", "title": "Урок закрыт до мая", "url": SCHOOL + "/lesson/2", "state": "locked", "reason": "Урок закрыт. Не обхожу ограничение школы."}],
        )
        db.commit()
        db.close()
        status, coverage = self.call("GET", "/v1/lessons/2/coverage")
        self.assertEqual(status, 200)
        self.assertEqual(coverage["data"]["state"], "locked")
        self.assertNotEqual(coverage["data"]["state"], "covered")
