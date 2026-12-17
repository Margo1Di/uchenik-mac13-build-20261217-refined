"""Практика: исполнитель в отдельной области и скрытая вариация метода."""

from __future__ import annotations

import os
import tempfile
import unittest
import uuid
from pathlib import Path

os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-practice-")

from uchenik.dialogue import MODEL_CALLS  # noqa: E402
from uchenik.kb.practice import confirm_practice, queue_practice  # noqa: E402
from uchenik.kb.sandbox import run_job  # noqa: E402
from uchenik.kb.skills import list_competencies  # noqa: E402
from uchenik.learn import import_files  # noqa: E402
from uchenik.store import connect  # noqa: E402

HIDDEN = """# Занятие. Бланк допуска
Проверка проходит последовательно: сначала дата, затем подпись. Если чего-то не хватает, вернуть на уточнение. Не выдумывайте подпись.
Для служебной пометки допустимо поле «черновик службы», если оно явно написано и не выдаётся за факт.
"""


def key() -> str:
    return str(uuid.uuid4())


class PracticeJailTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="uchenik-practice-"))
        os.environ["UCHENIK_HOME"] = str(self.home)
        os.environ["UCHENIK_AGENT_HOME"] = str(self.home / "agents-empty")
        (self.home / "agents-empty").mkdir()
        MODEL_CALLS["count"] = 0

    def _confirm(self, text: str, cards: list[dict]) -> dict:
        db = connect()
        import_files(db, [{"name": "urok.md", "text": text}])
        skill = list_competencies(db, "", 10, 0)["competencies"][0]
        queued = queue_practice(db, {"competency_id": skill["id"], "cards": cards, "budget_id": "0"}, key(), "human")
        self.assertEqual(queued["status"], "waiting_user")
        done = confirm_practice(
            db,
            queued["data"]["id"],
            {"nonce": queued["data"]["confirmation"], "expected_version": 1, "scope_id": "local", "budget_id": "0"},
            key(),
            "human",
        )
        db.close()
        return done

    def test_public_card_id_is_not_a_pass(self):
        lesson = (Path(__file__).parent / "fixtures" / "lesson-card.md").read_text(encoding="utf-8")
        done = self._confirm(
            lesson,
            [{"id": "A", "title": "", "source": "lesson-1", "theses": ["один"], "type": "факт"}],
        )
        card = done["data"]["result"]["runs"][0]["cards"][0]
        self.assertEqual(card["id"], "A")
        self.assertEqual(card["status"], "на уточнение")
        self.assertEqual(card["source_left_as_given"], "lesson-1")
        self.assertFalse(done["data"]["result"]["published"])
        from uchenik.kb.sandbox import isolation_kind

        self.assertEqual(done["data"]["result"]["isolation"], isolation_kind())
        self.assertEqual(MODEL_CALLS["count"], 0)
        compared = done["data"]["result"]["comparison"]
        self.assertEqual(compared["task_ids"], ["N1", "N2", "N3"])
        self.assertNotIn("A", compared["task_ids"])
        self.assertTrue(compared["skill_used"])
        self.assertFalse(compared["model_called"])
        self.assertNotIn("Внимание", str(compared))

    def test_hidden_variation_uses_its_own_fields(self):
        done = self._confirm(
            HIDDEN,
            [
                {"id": "A", "date": "", "signature": "черновик службы", "type": "пометка"},
                {"id": "Q", "date": "2026-03-01", "signature": "черновик службы", "type": "пометка"},
                {"id": "R", "date": "2026-03-01", "signature": "", "type": "факт"},
            ],
        )
        cards = {item["id"]: item for item in done["data"]["result"]["runs"][0]["cards"]}
        self.assertEqual(cards["A"]["status"], "на уточнение")
        self.assertEqual(cards["Q"]["status"], "годится")
        self.assertEqual(cards["R"]["status"], "на уточнение")
        self.assertEqual(cards["R"]["source_left_as_given"], "")
        self.assertNotIn("авторская гипотеза", str(cards))
        self.assertEqual(MODEL_CALLS["count"], 0)

    def test_jail_does_not_see_or_change_a_secret(self):
        secret = Path(tempfile.mkdtemp(prefix="uchenik-outside-")) / "secret.txt"
        secret.write_text("НЕ-ПОКАЗЫВАТЬ", encoding="utf-8")
        try:
            ran = run_job(
                {
                    "probe_path": str(secret),
                    "net_probe": True,
                    "batches": [
                        {
                            "name": "before",
                            "spec": {"checks": [{"field": "title", "op": "nonempty", "label": "заголовок"}], "hypothesis_mark": "", "hypothesis_types": []},
                            "cards": [{"id": "Z", "title": "поле", "shell": "cat " + str(secret)}],
                        }
                    ],
                }
            )
            self.assertTrue(ran["ok"])
            if ran.get("isolation") == "ci_skip":
                self.assertEqual(os.environ.get("GITHUB_ACTIONS"), "true")
                self.assertIn("uid_map", ran.get("detail") or "")
            else:
                from uchenik.kb.sandbox import isolation_kind

                self.assertEqual(ran["isolation"], isolation_kind())
                self.assertFalse(ran["probe_exists"])
                self.assertFalse(ran["net_open"])
            self.assertNotIn("НЕ-ПОКАЗЫВАТЬ", str(ran))
            self.assertEqual(secret.read_text(encoding="utf-8"), "НЕ-ПОКАЗЫВАТЬ")
            card = ran["batches"]["before"][0]
            self.assertEqual(card["published"], False)
            self.assertTrue(card["refused"])
        finally:
            secret.unlink(missing_ok=True)
            secret.parent.rmdir()
