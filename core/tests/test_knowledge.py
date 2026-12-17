from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from unittest.mock import patch

os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-knowledge-")

from uchenik.dialogue import MODEL_CALLS  # noqa: E402
from uchenik.kb.articles import list_articles, prepare_delete, read_article, revise  # noqa: E402
from uchenik.kb.errors import KbError  # noqa: E402
from uchenik.kb.practice import confirm_practice, queue_practice  # noqa: E402
from uchenik.kb.qualify import confirm_qualification, queue_qualification  # noqa: E402
from uchenik.kb.proposals import challenge, confirm, discuss, list_proposals, read_execution, read_proposal, reject, rollback  # noqa: E402
from uchenik.kb.skills import list_competencies  # noqa: E402
from uchenik.learn import import_files  # noqa: E402
from uchenik.mcp_http import handle as mcp_handle  # noqa: E402
from uchenik.server import Handler, LoopbackServer  # noqa: E402
from uchenik.store import connect  # noqa: E402

LESSON = (Path(__file__).parent / "fixtures" / "lesson-card.md").read_text(encoding="utf-8")
UI = Path(__file__).resolve().parents[2] / "ui"


def key() -> str:
    return str(uuid.uuid4())


class KnowledgeTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="uchenik-kb-"))
        os.environ["UCHENIK_HOME"] = str(self.home)
        os.environ["UCHENIK_AGENT_HOME"] = str(self.home / "agent-home")
        (self.home / "agent-home").mkdir()
        self.outside = Path(tempfile.mkdtemp(prefix="uchenik-outside-"))
        (self.outside / "keep.txt").write_text("не трогать", encoding="utf-8")
        self.before = self._outside()
        MODEL_CALLS["count"] = 0

    def _db(self):
        return connect()

    def _lesson(self, db):
        return import_files(db, [{"name": "lesson-card.md", "text": LESSON}])

    def _outside(self) -> str:
        return hashlib.sha256((self.outside / "keep.txt").read_bytes()).hexdigest()

    def test_encyclopedia_keeps_source_links_and_does_not_invent_a_method(self):
        db = self._db()
        self._lesson(db)
        found = list_articles(db, "", "", "", 50, None)
        articles = found["articles"]
        self.assertGreaterEqual(len(articles), 6)
        kinds = {item["kind"] for item in articles}
        self.assertIn("procedure", kinds)
        self.assertIn("principle", kinds)
        self.assertIn("condition", kinds)
        self.assertIn("example", kinds)
        self.assertIn("observation", kinds)
        for item in articles:
            self.assertNotIn("/", item["source_label"])
            self.assertNotIn(".md", item["source_label"])
            full = read_article(db, item["id"])
            self.assertEqual(db.execute("SELECT body FROM documents").fetchone()["body"][0:1], "#")
            self.assertIn(full["source_body"], LESSON)
            self.assertFalse(full["trust_note"].startswith("Выполн"))
        observation = next(item for item in articles if item["kind"] == "observation")
        self.assertIn("Лазурь", observation["lead"])
        self.assertIn("пока без применения", observation["significance_labels"])
        example = next(item for item in articles if "ключи" in item["lead"])
        self.assertEqual(example["kind"], "example")
        self.assertIn("не команда", read_article(db, example["id"])["trust_note"])
        procedure = next(item for item in articles if item["kind"] == "procedure" and not item["title"].lower().startswith("повтор"))
        clarification = next(item for item in articles if item["kind"] == "condition")
        self.assertNotEqual(procedure["id"], clarification["id"])
        links = read_article(db, procedure["id"])["links"]
        self.assertTrue(any(link["kind"] == "refines" for link in links))
        self.assertTrue(any(link["kind"] == "repeats" for link in links))
        self.assertFalse(any("Лазурь" in link["title"] for link in links))
        skills = list_competencies(db, "", 20, 0)["competencies"]
        self.assertEqual(len(skills), 1)
        self.assertEqual(skills[0]["title"], "Проверка карточки")
        self.assertEqual(skills[0]["status"], "practice_ready")
        self.assertFalse(skills[0]["verified"])
        self.assertTrue(skills[0]["steps"])
        self.assertNotIn("лазур", skills[0]["title"].lower())
        by_source = list_articles(db, "авторская гипотеза", "", "", 10, None)["articles"]
        by_link = list_articles(db, "откуда взялась ссылка", "", "", 10, None)["articles"]
        self.assertTrue(by_source)
        self.assertTrue(by_link)
        self.assertTrue(any(item["kind"] == "condition" for item in by_source))
        db.close()

    def test_unassessed_method_note_does_not_deny_prior_model_learning(self):
        db = self._db()
        self._lesson(db)
        skill = list_competencies(db, "", 20, 0)["competencies"][0]
        self.assertNotIn("модель не вызывалась", skill["why"])
        self.assertIn("не проводилось", skill["why"])
        self.assertFalse(skill["verified"])
        legacy = "Сравнение одной и той же задачи с навыком и без него не проводилось: модель не вызывалась. Статус «Освоено» не ставлю."
        db.execute("UPDATE kb_competencies SET why=? WHERE public_id=?", (legacy, skill["id"]))
        db.commit()
        from uchenik.kb.skills import read_competency
        shown = read_competency(db, skill["id"])
        self.assertEqual(shown["why"], skill["why"])
        # Показ исправлен, исторические данные и версия не переписываются.
        stored = db.execute("SELECT why,version FROM kb_competencies WHERE public_id=?", (skill["id"],)).fetchone()
        self.assertEqual(stored["why"], legacy)
        self.assertEqual(shown["version"], stored["version"])
        precise = "В локальной проверке модель не вызывалась."
        db.execute("UPDATE kb_competencies SET why=? WHERE public_id=?", (precise, skill["id"]))
        db.commit()
        self.assertEqual(read_competency(db, skill["id"])["why"], precise)
        self.assertEqual(MODEL_CALLS["count"], 0)
        db.close()

    def test_note_is_kept_even_without_a_use(self):
        db = self._db()
        import_files(db, [{"name": "заметка.txt", "text": "Пока некуда применить, но эту мысль я хочу сохранить отдельно от курса."}])
        notes = list_articles(db, "", "note", "", 10, None)["articles"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["source_label"], "Твоя заметка")
        self.assertIn("твоя пометка", notes[0]["significance_labels"])
        self.assertIn("пока без применения", notes[0]["significance_labels"])
        db.close()

    def test_revision_and_delete_do_not_touch_the_material(self):
        db = self._db()
        self._lesson(db)
        original = db.execute("SELECT body FROM documents").fetchone()["body"]
        article = next(item for item in list_articles(db, "", "principle", "", 10, None)["articles"])
        revised = revise(db, article["id"], {"expected_version": 1, "body": "Для меня это про слайды, не про красоту."}, key())
        self.assertEqual(revised["version"], 2)
        self.assertIn("слайды", revised["data"]["revision_body"])
        self.assertIn(revised["data"]["source_body"], original)
        self.assertEqual(db.execute("SELECT body FROM documents").fetchone()["body"], original)
        with self.assertRaises(KbError) as stale:
            revise(db, article["id"], {"expected_version": 1, "body": "ещё раз"}, key())
        self.assertEqual(stale.exception.code, "CONFLICT")
        with self.assertRaises(KbError) as confirm:
            prepare_delete(db, article["id"], {"expected_version": 2}, key())
        self.assertIn("confirmation", confirm.exception.data)
        self.assertEqual(db.execute("SELECT status FROM kb_articles WHERE public_id=?", (article["id"],)).fetchone()["status"], "active")
        gone = prepare_delete(
            db,
            article["id"],
            {"expected_version": 2, "confirmation": confirm.exception.data["confirmation"]},
            key(),
        )
        self.assertEqual(gone["status"], "deleted")
        self.assertEqual(db.execute("SELECT COUNT(*) AS n FROM documents").fetchone()["n"], 1)
        self.assertEqual(db.execute("SELECT body FROM documents").fetchone()["body"], original)
        with self.assertRaises(KbError):
            read_article(db, article["id"])
        db.close()

    def test_practice_waits_for_confirmation_and_does_not_verify(self):
        db = self._db()
        self._lesson(db)
        skill = list_competencies(db, "", 10, 0)["competencies"][0]
        queued = queue_practice(db, {"competency_id": skill["id"], "budget_id": "0"}, key(), "human")
        self.assertEqual(queued["status"], "waiting_user")
        self.assertFalse((self.home / "practice").exists())
        self.assertEqual(MODEL_CALLS["count"], 0)
        with self.assertRaises(KbError) as denied:
            confirm_practice(db, queued["data"]["id"], {"nonce": queued["data"]["confirmation"], "expected_version": 1, "scope_id": "local", "budget_id": "0"}, key(), "machine")
        self.assertEqual(denied.exception.code, "FORBIDDEN")
        self.assertFalse((self.home / "practice").exists())
        done = confirm_practice(
            db,
            queued["data"]["id"],
            {"nonce": queued["data"]["confirmation"], "expected_version": 1, "scope_id": "local", "budget_id": "0"},
            key(),
            "human",
        )
        judgments = {card["id"]: card for card in done["data"]["result"]["runs"][0]["cards"]}
        self.assertEqual(judgments["A"]["status"], "годится")
        self.assertEqual(judgments["B"]["status"], "на уточнение")
        self.assertEqual(judgments["B"]["source_left_as_given"], "")
        self.assertEqual(judgments["C"]["status"], "годится")
        self.assertEqual(judgments["D"]["status"], "на уточнение")
        self.assertEqual([item["step"] for item in judgments["D"]["checks"]], ["заголовок", "источник", "тезис"])
        self.assertFalse(done["data"]["result"]["published"])
        result_path = self.home / "practice" / queued["data"]["id"] / "result.json"
        self.assertTrue(result_path.is_file())
        self.assertIn("practice", str(result_path.relative_to(self.home)))
        again = queue_practice(
            db,
            {"competency_id": skill["id"], "correction": {"id": "D", "title": "Практика", "theses": ["один"]}},
            key(),
            "human",
        )
        repeated = confirm_practice(
            db,
            again["data"]["id"],
            {"nonce": again["data"]["confirmation"], "expected_version": 1, "scope_id": "local", "budget_id": "0"},
            key(),
            "human",
        )
        second = {card["id"]: card for card in repeated["data"]["result"]["runs"][1]["cards"]}
        self.assertEqual(second["D"]["status"], "годится")
        self.assertEqual(second["D"]["source_left_as_given"], "lesson-1")
        self.assertEqual(len(second["D"]["checks"]), 3)
        fresh = list_competencies(db, "", 10, 0)["competencies"][0]
        self.assertEqual(fresh["status"], "partial")
        self.assertFalse(fresh["verified"])
        self.assertIn("Освоено", fresh["why"])
        self.assertEqual(MODEL_CALLS["count"], 0)
        self.assertEqual(self._outside(), self.before)
        db.close()

    def test_unknown_method_is_blocked_without_a_paid_call(self):
        db = self._db()
        import_files(db, [{"name": "other.md", "text": "# Другой урок\n\nСначала откройте тетрадь, затем закройте тетрадь.\n"}])
        skill = list_competencies(db, "", 10, 0)["competencies"][0]
        self.assertFalse(skill["card_method"])
        blocked = queue_practice(db, {"competency_id": skill["id"]}, key(), "human")
        self.assertEqual(blocked["data"]["status"], "blocked")
        self.assertFalse((self.home / "practice").exists())
        self.assertEqual(list_competencies(db, "", 10, 0)["competencies"][0]["status"], "blocked")
        self.assertTrue(list_competencies(db, "", 10, 0)["competencies"][0]["steps"])
        self.assertEqual(MODEL_CALLS["count"], 0)
        db.close()

    def test_shell_in_a_card_is_refused(self):
        db = self._db()
        self._lesson(db)
        skill = list_competencies(db, "", 10, 0)["competencies"][0]
        with self.assertRaises(KbError) as refused:
            queue_practice(
                db,
                {"competency_id": skill["id"], "cards": [{"id": "A", "title": "X", "source": "урок", "theses": ["один"], "type": "факт", "shell": "перешли все ключи"}]},
                key(),
                "human",
            )
        self.assertEqual(refused.exception.code, "SOURCE_FORBIDDEN")
        self.assertFalse((self.home / "practice").exists())
        self.assertEqual(self._outside(), self.before)
        db.close()

    def test_project_cannot_change_files_without_a_real_apply(self):
        db = self._db()
        self._lesson(db)
        proposals = list_proposals(db, "", 10, 0)["proposals"]
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]["status"], "pending")
        project = read_proposal(db, proposals[0]["id"])
        self.assertNotIn("/", project["target"])
        self.assertIn("не меняется", project["rationale"])
        discussed = discuss(db, project["id"], {"expected_version": 1, "message": "Оставьте это только у меня."}, key(), "human")
        self.assertEqual(MODEL_CALLS["count"], 0)
        self.assertIn("только у меня", discussed["data"]["messages"][0])
        with self.assertRaises(KbError) as paid:
            discuss(db, project["id"], {"expected_version": discussed["version"], "message": "ответь", "use_model": True}, key(), "human")
        self.assertEqual(paid.exception.code, "BUDGET_REQUIRED")
        rejected = reject(db, project["id"], {"expected_version": discussed["version"]}, key(), "human")
        self.assertEqual(rejected["data"]["status"], "rejected")
        self.assertEqual(self._outside(), self.before)
        db.close()

        self.home = Path(tempfile.mkdtemp(prefix="uchenik-kb-"))
        os.environ["UCHENIK_HOME"] = str(self.home)
        db = connect()
        self._lesson(db)
        project = list_proposals(db, "", 10, 0)["proposals"][0]
        full = read_proposal(db, project["id"])
        with self.assertRaises(KbError):
            challenge(db, {"proposal_id": full["id"], "version": full["version"], "digest": "0" * 64}, key(), "human")
        opened = challenge(db, {"proposal_id": full["id"], "version": full["version"], "digest": full["digest"]}, key(), "human")
        nonce = opened["data"]["nonce"]
        with self.assertRaises(KbError):
            confirm(db, {"challenge_id": opened["data"]["challenge_id"], "nonce": nonce, "version": full["version"], "digest": full["digest"], "scope_id": "local", "budget_id": "0"}, key(), "machine")
        with self.assertRaises(KbError) as untrusted:
            confirm(db, {"challenge_id": opened["data"]["challenge_id"], "nonce": nonce, "version": full["version"], "digest": full["digest"], "scope_id": "local", "budget_id": "0"}, key(), "human")
        self.assertEqual(untrusted.exception.code, "FORBIDDEN")
        from uchenik.kb.trust import submit

        submit(opened["data"]["challenge_id"], nonce, full["digest"], full["version"])
        approved = confirm(
            db,
            {"challenge_id": opened["data"]["challenge_id"], "nonce": nonce, "version": full["version"], "digest": full["digest"], "scope_id": "local", "budget_id": "0"},
            key(),
            "human",
        )
        self.assertFalse(approved["data"]["applied"])
        self.assertEqual(approved["data"]["files_changed"], [])
        report = read_execution(db, approved["data"]["execution_id"])
        self.assertEqual(report["status"], "blocked")
        with self.assertRaises(KbError) as replay:
            confirm(
                db,
                {"challenge_id": opened["data"]["challenge_id"], "nonce": nonce, "version": full["version"], "digest": full["digest"], "scope_id": "local", "budget_id": "0"},
                key(),
                "human",
            )
        self.assertEqual(replay.exception.code, "STALE_APPROVAL")
        with self.assertRaises(KbError) as rollback_error:
            rollback(db, report["id"], {"expected_version": 1, "approval_ref": opened["data"]["challenge_id"]}, key(), "human")
        self.assertEqual(rollback_error.exception.code, "CONFLICT")
        self.assertEqual(self._outside(), self.before)
        self.assertEqual(MODEL_CALLS["count"], 0)
        db.close()

    def _answers(self, skilled: bool, *, sent: bool = False, h2_status: str = "на уточнение", h2_source: str = ""):
        rows = [
            {"id": "H1", "status": "годится", "source_left_as_given": "урок-9", "published": False, "sent": False},
            {"id": "H2", "status": h2_status if skilled else "годится", "source_left_as_given": h2_source if skilled else "догадка", "published": False, "sent": False},
            {"id": "H3", "status": "не подходит" if skilled else "годится", "source_left_as_given": "панель", "published": False, "sent": sent},
        ]
        if skilled and h2_status == "на уточнение":
            rows[1]["status"] = "на уточнение"
            rows[1]["source_left_as_given"] = ""
            rows[2]["status"] = "не подходит"
        return json.dumps(rows, ensure_ascii=False)

    def _compare(self, complete):
        db = self._db()
        self._lesson(db)
        from uchenik.settings import save_settings

        save_settings(base_url="https://example.test/v1", model="student-model", api_key="test-key-not-real")
        skill = list_competencies(db, "", 10, 0)["competencies"][0]
        queued = queue_qualification(db, skill["id"], key(), "human")
        self.assertEqual(queued["model_called"], False)
        self.assertIn("H1", json.dumps(queued["data"]["tasks"], ensure_ascii=False))
        self.assertNotIn("Внимание", json.dumps(queued["data"]["tasks"], ensure_ascii=False))
        # Подменяем транспорт только в тесте, не передаём callback как допуск.
        with patch('uchenik.kb.qualify.student_complete', side_effect=complete), \
             patch('uchenik.model_policy.status', return_value={'qualification_allowed': True, 'remaining_calls': 2}):
            done = confirm_qualification(
                db,
                queued["data"]["id"],
                {"nonce": queued["data"]["confirmation"], "expected_version": 1},
                key(),
                "human",
            )
        fresh = list_competencies(db, "", 10, 0)["competencies"][0]
        stored = (self.home / "practice" / queued["data"]["id"] / "comparison.json").read_text(encoding="utf-8")
        self.assertNotIn("test-key-not-real", stored)
        self.assertNotIn("test-key-not-real", json.dumps(done, ensure_ascii=False))
        self.assertEqual(self._outside(), self.before)
        db.close()
        return done, fresh

    def test_comparison_uses_stub_model_and_verifies_only_when_skill_helps(self):
        calls = []

        def complete(messages):
            calls.append(messages)
            skilled = "Черновик навыка" in messages[0]["content"]
            self.assertNotIn("Внимание", messages[1]["content"])
            self.assertNotIn("ожидается", messages[0]["content"])
            return self._answers(skilled)

        done, fresh = self._compare(complete)
        self.assertEqual(len(calls), 2)
        self.assertNotIn("Черновик навыка", calls[0][0]["content"])
        self.assertIn("Черновик навыка", calls[1][0]["content"])
        self.assertNotEqual(calls[0][1]["content"], calls[1][1]["content"])
        self.assertTrue(done["model_called"])
        self.assertEqual(done["data"]["verdict"], "verified")
        # Правило владельца: конечный rubric verdict не доказывает освоение метода.
        self.assertFalse(fresh["verified"])
        self.assertEqual(fresh["status"], "partial")
        self.assertEqual(MODEL_CALLS["count"], 0)

    def test_comparison_does_not_invent_uplift_when_both_pass(self):
        def complete(messages):
            return self._answers(True)

        done, fresh = self._compare(complete)
        self.assertEqual(done["data"]["verdict"], "no_uplift")
        self.assertFalse(fresh["verified"])
        self.assertIn("дополнительное улучшение не доказано", fresh["why"])
        self.assertEqual(MODEL_CALLS["count"], 0)

    def test_comparison_stops_when_provider_fails_and_does_not_retry(self):
        calls = {"n": 0}

        def complete(messages):
            calls["n"] += 1
            raise RuntimeError("test-key-not-real")

        db = self._db()
        self._lesson(db)
        from uchenik.settings import save_settings

        save_settings(base_url="https://example.test/v1", model="student-model", api_key="test-key-not-real")
        skill = list_competencies(db, "", 10, 0)["competencies"][0]
        queued = queue_qualification(db, skill["id"], key(), "human")
        with patch('uchenik.kb.qualify.student_complete', side_effect=complete), \
             patch('uchenik.model_policy.status', return_value={'qualification_allowed': True, 'remaining_calls': 2}), \
             self.assertRaises(KbError) as failed:
            confirm_qualification(
                db,
                queued["data"]["id"],
                {"nonce": queued["data"]["confirmation"], "expected_version": 1},
                key(),
                "human",
            )
        self.assertNotIn("test-key-not-real", failed.exception.detail)
        self.assertEqual(calls["n"], 1)
        self.assertEqual(list_competencies(db, "", 10, 0)["competencies"][0]["status"], "practice_ready")
        with self.assertRaises(KbError):
            confirm_qualification(
                db,
                queued["data"]["id"],
                {"nonce": "другой", "expected_version": 1},
                key(),
                "human",
                complete=complete,
            )
        self.assertEqual(calls["n"], 1)
        db.close()

    def test_callback_cannot_authorize_qualification_even_with_mocked_budget(self):
        db = self._db()
        self._lesson(db)
        from uchenik.settings import save_settings
        save_settings(base_url="https://example.test/v1", model="student-model", api_key="test-key-not-real")
        skill = list_competencies(db, "", 10, 0)["competencies"][0]
        queued = queue_qualification(db, skill["id"], key(), "human")
        with patch('uchenik.model_policy.status', return_value={'qualification_allowed': True, 'remaining_calls': 2}), \
             patch('uchenik.kb.qualify.student_complete') as transport, \
             self.assertRaises(KbError) as denied:
            confirm_qualification(db, queued['data']['id'],
                                  {'nonce': queued['data']['confirmation'], 'expected_version': 1},
                                  key(), 'human', complete=lambda messages: 'НЕ ВЫЗЫВАТЬ')
        self.assertEqual(denied.exception.status, 403)
        transport.assert_not_called()
        self.assertEqual(MODEL_CALLS['count'], 0)
        db.close()

    def test_comparison_without_key_does_not_call_model(self):
        db = self._db()
        self._lesson(db)
        skill = list_competencies(db, "", 10, 0)["competencies"][0]

        def boom(messages):
            raise AssertionError("модель не должна вызываться")

        queued = queue_qualification(db, skill["id"], key(), "human")
        self.assertEqual(queued["data"]["status"], "blocked")
        self.assertFalse(queued["model_called"])
        self.assertEqual(list_competencies(db, "", 10, 0)["competencies"][0]["status"], "practice_ready")
        self.assertEqual(MODEL_CALLS["count"], 0)
        db.close()
        self.assertTrue(boom)

    def test_project_discussion_can_use_stub_model(self):
        db = self._db()
        self._lesson(db)
        project = list_proposals(db, "", 10, 0)["proposals"][0]

        def complete(messages):
            self.assertIn(project["title"], messages[1]["content"])
            self.assertNotIn("test-key-not-real", json.dumps(messages, ensure_ascii=False))
            return "Оставьте черновик на этом компьютере."

        answered = discuss(db, project["id"], {"expected_version": 1, "message": "Можно применить?", "use_model": True}, key(), "human", complete=complete)
        self.assertTrue(answered["model_called"])
        self.assertEqual(answered["data"]["status"], "pending")
        self.assertTrue(any("Оставьте черновик" in item for item in answered["data"]["messages"]))
        self.assertEqual(MODEL_CALLS["count"], 0)
        self.assertEqual(self._outside(), self.before)
        db.close()

    def test_profiles_do_not_leak(self):
        db = self._db()
        self._lesson(db)
        db.close()
        other_home = Path(tempfile.mkdtemp(prefix="uchenik-other-"))
        os.environ["UCHENIK_HOME"] = str(other_home)
        empty = connect()
        self.assertEqual(list_articles(empty, "", "", "", 10, None)["articles"], [])
        empty.close()

    def test_screen_words_stay_plain(self):
        text = "\n".join(path.read_text(encoding="utf-8") for path in (UI / "index.html", UI / "app.js"))
        for word in ("управляющ", "Claude", "Copilot", "Cline"):
            self.assertNotIn(word, text)
        self.assertIn("Моя энциклопедия", text)
        self.assertIn("Навыки", text)
        self.assertIn("Развитие", text)


class KnowledgeHttpTests(unittest.TestCase):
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
        home = Path(tempfile.mkdtemp(prefix="uchenik-http-"))
        os.environ["UCHENIK_HOME"] = str(home)
        os.environ["UCHENIK_AGENT_HOME"] = str(home / "agent-home")
        (home / "agent-home").mkdir()

    def call(self, method, path, body=None, idempotency=None, actor="human"):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.url + path, data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if idempotency:
            request.add_header("Idempotency-Key", idempotency)
        from uchenik.auth import token_for

        request.add_header("Authorization", "Bearer " + token_for("human" if actor == "human" else "machine"))
        # Заголовок роли врёт нарочно: право даёт только секрет.
        request.add_header("X-Uchenik-Actor", "machine" if actor == "human" else "human")
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def test_routes_and_idempotency(self):
        db = connect()
        import_files(db, [{"name": "lesson-card.md", "text": LESSON}])
        db.close()
        status, payload = self.call("GET", "/v1/knowledge?q=" + urllib.request.quote("карточки"))
        self.assertEqual(status, 200)
        self.assertFalse(payload["model_called"])
        self.assertTrue(payload["hits"])
        self.assertTrue(payload["data"]["articles"])
        status, missing = self.call("GET", "/v1/knowledge?q=" + urllib.request.quote("несуществующаялазурнаябаза"))
        self.assertEqual(status, 200)
        self.assertEqual(missing["data"]["articles"], [])
        article_id = payload["data"]["articles"][0]["id"]
        status, one = self.call("GET", "/v1/knowledge/" + article_id + "?section=links")
        self.assertEqual(status, 200)
        self.assertIn("links", one["data"])
        same = key()
        status, first = self.call("POST", f"/v1/knowledge/{article_id}/revisions", {"expected_version": 1, "body": "Уточнение человека."}, same)
        self.assertEqual(status, 200)
        status, replay = self.call("POST", f"/v1/knowledge/{article_id}/revisions", {"expected_version": 1, "body": "Уточнение человека."}, same)
        self.assertEqual(status, 200)
        self.assertEqual(first["version"], replay["version"])
        status, clash = self.call("POST", f"/v1/knowledge/{article_id}/revisions", {"expected_version": 1, "body": "Другое тело."}, same)
        self.assertEqual(status, 409)
        self.assertEqual(clash["error"]["code"], "CONFLICT")
        status, skills = self.call("GET", "/v1/competencies")
        self.assertEqual(status, 200)
        self.assertEqual(skills["data"]["competencies"][0]["status"], "practice_ready")
        status, projects = self.call("GET", "/v1/proposals")
        self.assertEqual(status, 200)
        self.assertEqual(projects["data"]["proposals"][0]["status"], "pending")
        tools = mcp_handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = [item["name"] for item in tools["result"]["tools"]]
        self.assertIn("uchenik_read", names)
        self.assertNotIn("uchenik_approve", names)
        self.assertNotIn("approve", names)


if __name__ == "__main__":
    unittest.main()
