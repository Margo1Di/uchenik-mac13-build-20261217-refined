"""Шаги только из речи, расписание вебинара, вызов агента, Мозг и журнал."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-learning2-")

from uchenik.brain_link import brain_status, read_schemas  # noqa: E402
from uchenik.kb.changes import invoke_file  # noqa: E402
from uchenik.kb.rubric import compile_method  # noqa: E402
from uchenik.kb.screen import read_lesson  # noqa: E402
from uchenik.ledger import close, note, resume  # noqa: E402
from uchenik.webinar_plan import add_lesson, claim, tick  # noqa: E402


class Learning2Tests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="uchenik-learning2-case-"))
        os.environ["UCHENIK_HOME"] = str(self.home)
        os.environ.pop("UCHENIK_BRAIN_SCHEMAS", None)

    def test_screen_action_is_not_invented(self):
        found = read_lesson(
            "1. Назови источник\n2. Один тезис",
            [
                {"id": "кадр-1", "readable": True, "action": "Назови источник"},
                {"id": "кадр-2", "readable": True, "action": "Нажми отправить"},
                {"id": "кадр-3", "readable": False},
                {"gap": True, "label": "с 12:00 до 12:04 речи нет"},
            ],
        )
        self.assertEqual(found["steps"], ["Назови источник", "Один тезис"])
        self.assertEqual(found["visual_only"], ["Нажми отправить"])
        self.assertEqual(found["unreadable"], ["кадр-3"])
        self.assertIn("речи нет", found["gaps"][0])
        self.assertFalse(found["invented"])

    def test_another_method_gets_its_own_rubric(self):
        spec = compile_method(["Заполни имя", "Поставь номер"], ["не выдумывай источник"], [], ["не заполняй по догадке"])
        self.assertIsNotNone(spec)
        self.assertEqual({item["field"] for item in spec["checks"]}, {"name", "number"})
        self.assertIsNone(compile_method(["Подумай о методе"], [], [], []))

    def test_agent_file_is_invoked_and_a_secret_stays(self):
        secret = self.home / "secret.txt"
        secret.write_text("секрет-вызова", encoding="utf-8")
        agent = self.home / "agent.md"
        agent.write_text("# Метод\n\n## Шаги\n1. Назови источник\n", encoding="utf-8")
        self.assertFalse(invoke_file(agent))
        # Один неполный шаг не доказывает способность. Полный поддержанный
        # формат выполняется в песочнице, но не считается интеллектом клиента.
        agent.write_text('# Метод\n\n## Шаги\n1. Проверить заголовок\n2. Проверить источник\n3. Проверить один основной тезис\n', encoding='utf-8')
        self.assertTrue(invoke_file(agent))
        weak = self.home / "weak.md"
        weak.write_text("нет шагов\n", encoding="utf-8")
        self.assertFalse(invoke_file(weak))
        self.assertFalse(invoke_file(self.home / "missing.md"))
        self.assertEqual(secret.read_text(encoding="utf-8"), "секрет-вызова")

    def test_schedule_handles_dst_overlap_miss_and_one_entry(self):
        with self.assertRaises(ValueError):
            add_lesson({"local": "2026-03-29T02:30", "tz": "Europe/Berlin", "minutes": 60, "join_before": 5, "join_after": 10})
        with self.assertRaises(ValueError):
            add_lesson({"local": "2026-10-25T02:30", "tz": "Europe/Berlin", "minutes": 30, "join_before": 0, "join_after": 5})
        early = add_lesson({"local": "2026-10-25T02:30", "tz": "Europe/Berlin", "minutes": 30, "join_before": 0, "join_after": 5, "fold": 0})
        late = add_lesson({"local": "2026-10-25T02:30", "tz": "Europe/Berlin", "minutes": 30, "join_before": 0, "join_after": 5, "fold": 1})
        self.assertNotEqual(early["start_utc"], late["start_utc"])
        lesson = add_lesson({"local": "2026-06-02T10:00", "tz": "Europe/Moscow", "minutes": 60, "join_before": 10, "join_after": 15})
        with self.assertRaises(ValueError):
            add_lesson({"local": "2026-06-02T10:30", "tz": "Europe/Moscow", "minutes": 30, "join_before": 0, "join_after": 5})
        with self.assertRaises(ValueError):
            claim(lesson["id"], "admit", "2026-06-02T06:40:00+00:00")
        waiting = claim(lesson["id"], "wait", "2026-06-02T07:00:00+00:00")
        self.assertEqual(waiting["state"], "waiting_room")
        self.assertFalse(waiting["joined"])
        joined = claim(lesson["id"], "admit", "2026-06-02T07:05:00+00:00")
        self.assertTrue(joined["joined"])
        with self.assertRaises(ValueError):
            claim(lesson["id"], "admit", "2026-06-02T07:06:00+00:00")
        other = add_lesson({"local": "2026-06-03T10:00", "tz": "Europe/Moscow", "minutes": 60, "join_before": 5, "join_after": 5})
        missed = tick("2026-06-03T12:00:00+00:00")
        states = {item["id"]: item["state"] for item in missed}
        self.assertEqual(states[lesson["id"]], "admitted")
        self.assertEqual(states[other["id"]], "missed")
        with self.assertRaises(ValueError):
            claim(other["id"], "admit", "2026-06-03T12:01:00+00:00")
        denied = add_lesson({"local": "2026-06-04T10:00", "tz": "Europe/Moscow", "minutes": 40, "join_before": 5, "join_after": 10})
        refused = claim(denied["id"], "deny", "2026-06-04T07:00:00+00:00")
        self.assertEqual(refused["admission"], "denied")
        self.assertFalse(refused["joined"])

    def test_brain_is_read_and_not_invented(self):
        from unittest.mock import patch
        # Не обнаруживать и не запускать настоящий Мозг владельца в unit-тесте.
        with patch.dict(os.environ, {'UCHENIK_BRAIN_ROOT': str(self.home/'not-installed-brain')}):
            self.assertEqual(brain_status()["status"], "BLOCKED")
            self.assertEqual(brain_status()["tools"], [])
        folder = self.home / "brain"
        folder.mkdir()
        (folder / "memory.json").write_text(json.dumps({"name": "memory_search"}), encoding="utf-8")
        before = sorted(path.name for path in folder.iterdir())
        found = read_schemas(folder)
        self.assertEqual(found["status"], "BLOCKED")
        self.assertEqual(found["tools"], [{"name": "memory_search", "file": "memory.json"}])
        self.assertFalse(found["changed"])
        self.assertEqual(sorted(path.name for path in folder.iterdir()), before)
        self.assertNotIn("brain_health", json.dumps(found))

    def test_ledger_stops_the_same_reason_and_needs_evidence(self):
        note("UC17", "поставил занятие", "пересечение", "abc123")
        note("UC17", "сдвинул занятие", "пересечение", "abc123")
        with self.assertRaises(ValueError):
            note("UC17", "ещё раз сдвинул", "пересечение", "abc123")
        found = resume()
        self.assertEqual(found["open"]["id"], "R01")
        self.assertEqual(found['completion_gate'], 'BLOCKED_TRUST_ADAPTER')
        self.assertFalse(found["done"])
        from uchenik.ledger import _load
        self.assertEqual(_load()['items'][0]['status'], 'BLOCKED')
        self.assertEqual(_load()['items'][0]['id'], 'UC17')
        for evidence in ('  ', 'core/tests/test_learning2.py'):
            with self.assertRaisesRegex(ValueError, 'VERIFIED_RECEIPT_REQUIRED'):
                close('A25', evidence)
        self.assertEqual(resume(), found)
