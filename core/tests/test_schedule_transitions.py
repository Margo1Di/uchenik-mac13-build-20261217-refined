"""Адресные состояния расписания, без реального входа на вебинар."""
import json
from datetime import timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uchenik import webinar_plan as plan


class ScheduleTransitions(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="uchenik-schedule-")
        self.environment = patch.dict(os.environ, {"UCHENIK_HOME": self.temp.name})
        self.environment.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.environment.stop)
        # Только state transitions. IANA/DST не проверяем: tzdata в этом Python отсутствует.
        zone = patch.object(plan, "ZoneInfo", side_effect=lambda name: timezone.utc if name == "UTC" else (_ for _ in ()).throw(AssertionError("only synthetic UTC")))
        zone.start()
        self.addCleanup(zone.stop)
        self.item = plan.add_lesson({"local": "2030-01-01T12:00", "tz": "UTC", "minutes": 40, "join_before": 7, "join_after": 9})
        self.moment = "2030-01-01T12:01:00+00:00"

    def test_cancelled_never_reenters_and_cancel_is_idempotent(self):
        cancelled = plan.cancel_lesson(self.item["id"], 1)
        for decision in ("admit", "wait", "deny"):
            with self.subTest(decision=decision), self.assertRaises(ValueError):
                plan.claim(self.item["id"], decision, self.moment)
        repeated = plan.cancel_lesson(self.item["id"], 1)
        self.assertEqual(repeated, cancelled)
        self.assertEqual(plan.tick(self.moment)[0]["state"], "cancelled")

    def test_active_cancel_keeps_fact_and_requires_real_stop(self):
        admitted = plan.claim(self.item["id"], "admit", self.moment)
        cancelled = plan.cancel_lesson(self.item["id"], admitted["version"])
        self.assertTrue(cancelled["joined"])
        self.assertTrue(cancelled["stop_required"])
        self.assertTrue(cancelled["cancel_requested"])
        self.assertEqual(cancelled["state"], "admitted")
        with self.assertRaises(ValueError):
            plan.claim(self.item["id"], "admit", self.moment)
        with self.assertRaises(ValueError):
            plan.change_lesson(self.item["id"], {"expected_version": cancelled["version"], "local": "2030-01-02T12:00"})

    def test_waiting_room_and_denial_are_not_silent_readmission(self):
        waiting = plan.claim(self.item["id"], "wait", self.moment)
        self.assertEqual(plan.tick(self.moment)[0]["state"], "waiting_room")
        self.assertEqual(plan.tick(self.moment)[0]["version"], waiting["version"])
        denied = plan.claim(self.item["id"], "deny", self.moment)
        with self.assertRaises(ValueError):
            plan.claim(self.item["id"], "admit", self.moment)
        self.assertEqual(plan.tick(self.moment)[0], denied)

    def test_edit_preserves_window_and_rejects_invalid_duration_without_writes(self):
        before = plan._path().read_bytes()
        with self.assertRaises(ValueError):
            plan.change_lesson(self.item["id"], {"expected_version": 1, "minutes": -1})
        self.assertEqual(plan._path().read_bytes(), before)
        edited = plan.change_lesson(self.item["id"], {"expected_version": 1, "local": "2030-01-02T12:00"})
        self.assertEqual(edited["join_before"], 7)
        self.assertEqual(edited["join_after"], 9)
        self.assertEqual(edited["join_open_utc"], "2030-01-02T11:53:00+00:00")
        self.assertEqual(edited["end_utc"], "2030-01-02T12:40:00+00:00")

    def test_failed_atomic_write_and_corrupt_file_do_not_reset_schedule(self):
        before = plan._path().read_bytes()
        with patch.object(plan.os, "replace", side_effect=OSError("synthetic disk failure")):
            with self.assertRaises(OSError):
                plan.cancel_lesson(self.item["id"], 1)
        self.assertEqual(plan._path().read_bytes(), before)
        plan._path().write_text("{broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            plan.tick(self.moment)
        self.assertEqual(plan._path().read_text(encoding="utf-8"), "{broken")
