"""Реестр агентов, точный diff и одобрение только через канал окна."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path

os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-agents-")

from uchenik.kb.changes import apply_change, outcome, revoke_change  # noqa: E402
from uchenik.kb.errors import KbError  # noqa: E402
from uchenik.kb.proposals import challenge, confirm  # noqa: E402
from uchenik.kb.trust import address_file  # noqa: E402
from uchenik.learn import import_files  # noqa: E402
from uchenik.server import Handler, LoopbackServer  # noqa: E402
from uchenik.store import connect  # noqa: E402

LESSON = (Path(__file__).parent / "fixtures" / "lesson-card.md").read_text(encoding="utf-8")


def key() -> str:
    return str(uuid.uuid4())


def channel(challenge_id: str, nonce: str, digest: str, version: int) -> dict:
    info = json.loads(address_file().read_text(encoding="utf-8"))
    if info.get("kind") == "unix" and hasattr(socket, "AF_UNIX"):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(info["path"])
    else:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.connect((info.get("host") or "127.0.0.1", int(info["port"])))
    sock.sendall(
        json.dumps(
            {
                "challenge_id": challenge_id,
                "nonce": nonce,
                "digest": digest,
                "version": version,
                "secret": info.get("secret") or "",
            }
        ).encode()
        + b"\n"
    )
    raw = b""
    while b"\n" not in raw:
        raw += sock.recv(1024)
    sock.close()
    return json.loads(raw.decode())


class AgentRegistryTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="uchenik-agents-"))
        self.agents = self.home / "agent-home"
        os.environ["UCHENIK_HOME"] = str(self.home)
        os.environ["UCHENIK_AGENT_HOME"] = str(self.agents)
        self.writer = self.agents / ".claude" / "agents" / "writer.md"
        self.writer.parent.mkdir(parents=True)
        self.writer.write_text("# Писатель\nПишет тексты.\n", encoding="utf-8")
        self.claude = self.agents / ".claude" / "CLAUDE.md"
        self.claude.write_text("глобальная инструкция\n", encoding="utf-8")
        self.agents_md = self.agents / "AGENTS.md"
        self.agents_md.write_text("общий файл\n", encoding="utf-8")
        self.before = self._hashes()

    def _hashes(self) -> dict:
        return {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in (self.writer, self.claude, self.agents_md)}

    def _lesson(self):
        db = connect()
        import_files(db, [{"name": "lesson-card.md", "text": LESSON}])
        return db

    def test_registry_makes_a_real_diff_and_does_not_write(self):
        db = self._lesson()
        data = outcome(db)
        self.assertTrue(data["studied"])
        self.assertTrue(data["give"])
        item = data["give"][0]
        self.assertIn("writer", item["target"])
        self.assertIn("@@", item["diff"])
        self.assertEqual(len(item["digest"]), 64)
        self.assertTrue(data["missing"])
        self.assertIn("create_skill", {row["kind"] for row in data["missing"]})
        self.assertFalse(any(row["target"] in {".claude/CLAUDE.md", "AGENTS.md"} for row in data["give"] + data["missing"]))
        self.assertTrue(any(not row["writable"] for row in data["instructions"]))
        self.assertEqual(self._hashes(), self.before)
        db.close()

    def test_transfer_keeps_criteria_conditions_and_limitations(self):
        db = self._lesson()
        try:
            outcome(db)
            for change in db.execute("SELECT * FROM kb_changes").fetchall():
                skill = db.execute("SELECT * FROM kb_competencies WHERE id=?", (change["competency_id"],)).fetchone()
                for field, title in (("criteria_json", "Критерии"), ("conditions_json", "Условия"),
                                     ("limitations_json", "Ограничения")):
                    values = json.loads(skill[field])
                    if values:
                        self.assertIn("## " + title, change["body"])
                        for value in values:
                            self.assertIn("- " + value, change["body"])
            self.assertEqual(self._hashes(), self.before)
        finally:
            db.close()

    def test_effect_uses_transferred_criterion_not_a_hardcoded_pass(self):
        from uchenik.kb.changes import _effect
        method = "## Шаги\n1. Проверить заголовок.\n2. Проверить источник.\n3. Проверить тезис.\n"
        self.assertFalse(_effect(method))
        self.assertTrue(_effect(method + "\n## Критерии\n- Нужен один основной тезис.\n"))

    def test_fake_approval_changes_nothing_and_test_agent_can_roll_back(self):
        db = self._lesson()
        item = outcome(db)["give"][0]
        opened = challenge(db, {"proposal_id": item["id"], "version": item["version"], "digest": item["digest"]}, key(), "human")
        nonce = opened["data"]["nonce"]
        with self.assertRaises(KbError) as denied:
            confirm(
                db,
                {"challenge_id": opened["data"]["challenge_id"], "nonce": nonce, "version": item["version"], "digest": item["digest"], "scope_id": "test-agent", "budget_id": "0"},
                key(),
                "human",
            )
        self.assertEqual(denied.exception.code, "FORBIDDEN")
        self.assertEqual(self._hashes(), self.before)
        sent = channel(opened["data"]["challenge_id"], nonce, item["digest"], item["version"])
        self.assertTrue(sent["ok"])
        approved = confirm(
            db,
            {"challenge_id": opened["data"]["challenge_id"], "nonce": nonce, "version": item["version"], "digest": item["digest"], "scope_id": "test-agent", "budget_id": "0"},
            key(),
            "human",
        )
        self.assertFalse(approved["data"]["applied"])
        self.assertEqual(self._hashes(), self.before)
        with self.assertRaises(KbError):
            confirm(
                db,
                {"challenge_id": opened["data"]["challenge_id"], "nonce": nonce, "version": item["version"], "digest": item["digest"], "scope_id": "test-agent", "budget_id": "0"},
                key(),
                "human",
            )
        applied = apply_change(db, item["id"], {"expected_version": approved["version"], "approval_id": opened["data"]["challenge_id"]}, key(), "human")
        self.assertTrue(applied["data"]["applied"])
        self.assertFalse(applied["data"]["production_written"])
        copied = self.home / "test-agents" / "work" / item["target"]
        self.assertTrue(copied.is_file())
        self.assertIn("## Шаги", copied.read_text(encoding="utf-8"))
        self.assertEqual(self._hashes(), self.before)
        from uchenik.kb.changes import rollback_change

        execution = applied["data"]["execution_id"]
        rolled = rollback_change(db, execution, {"expected_version": 1, "approval_ref": opened["data"]["challenge_id"]}, key(), "human")
        self.assertFalse(rolled["data"]["applied"])
        self.assertFalse(copied.exists())
        self.assertEqual(self._hashes(), self.before)
        db.close()

    def test_changed_base_and_global_file_are_refused(self):
        db = self._lesson()
        item = outcome(db)["give"][0]
        self.writer.write_text("# Писатель\nУже другой текст.\n", encoding="utf-8")
        opened = challenge(db, {"proposal_id": item["id"], "version": item["version"], "digest": item["digest"]}, key(), "human")
        channel(opened["data"]["challenge_id"], opened["data"]["nonce"], item["digest"], item["version"])
        with self.assertRaises(KbError) as stale:
            confirm(
                db,
                {
                    "challenge_id": opened["data"]["challenge_id"],
                    "nonce": opened["data"]["nonce"],
                    "version": item["version"],
                    "digest": item["digest"],
                    "scope_id": "test-agent",
                    "budget_id": "0",
                },
                key(),
                "human",
            )
        self.assertEqual(stale.exception.code, "STALE_APPROVAL")
        self.assertEqual(self.writer.read_text(encoding="utf-8"), "# Писатель\nУже другой текст.\n")
        digest = "ab" * 32
        db.execute(
            """
            INSERT INTO kb_changes(
              public_id, competency_id, kind, client, target_rel, title, base_sha, after_sha, body, diff, digest,
              status, version, summary, created_utc, updated_utc
            ) VALUES ('forbidden-change', NULL, 'add', 'claude-code', 'AGENTS.md', 'нет', ?, ?, 'текст', 'diff', ?, 'approved', 1, '', 't', 't')
            """,
            (hashlib.sha256("общий файл\n".encode()).hexdigest(), hashlib.sha256("текст".encode()).hexdigest(), digest),
        )
        db.execute(
            """
            INSERT INTO kb_change_approvals(
              public_id, change_id, digest, change_version, nonce_hash, status, version, expires_utc, created_utc
            ) VALUES ('forbidden-approval', (SELECT id FROM kb_changes WHERE public_id='forbidden-change'), ?, 1, 'hash', 'consumed', 2, '2999-01-01T00:00:00+00:00', 't')
            """,
            (digest,),
        )
        db.commit()
        with self.assertRaises(KbError) as forbidden:
            apply_change(db, "forbidden-change", {"expected_version": 1, "approval_id": "forbidden-approval"}, key(), "human")
        self.assertEqual(forbidden.exception.code, "FORBIDDEN")
        self.assertEqual(self.agents_md.read_text(encoding="utf-8"), "общий файл\n")
        self.assertFalse((self.home / "test-agents" / "work" / "AGENTS.md").exists())
        db.close()

    def test_failed_effect_rolls_back_the_test_agent(self):
        from unittest.mock import patch

        db = self._lesson()
        try:
            item = outcome(db)["give"][0]
            opened = challenge(db, {"proposal_id": item["id"], "version": item["version"],
                                    "digest": item["digest"]}, key(), "human")
            approval_id = opened["data"]["challenge_id"]
            nonce = opened["data"]["nonce"]
            self.assertTrue(channel(approval_id, nonce, item["digest"], item["version"])["ok"])
            approved = confirm(db, {"challenge_id": approval_id, "nonce": nonce,
                                   "version": item["version"], "digest": item["digest"],
                                   "scope_id": "test-agent", "budget_id": "0"}, key(), "human")
            # Происхождение и одобрение настоящие. Отказ воспроизводится только
            # на проверке записанного тестового файла, без обхода guard знаний.
            def failed_effect(path):
                self.assertTrue(path.is_file())
                self.assertIn("## Шаги", path.read_text(encoding="utf-8"))
                return False

            with patch("uchenik.kb.changes.invoke_file", side_effect=failed_effect) as effect:
                applied = apply_change(db, item["id"], {"expected_version": approved["version"],
                                                        "approval_id": approval_id}, key(), "human")
            effect.assert_called_once()
            self.assertFalse(applied["data"]["applied"])
            self.assertEqual(applied["data"]["status"], "rolled_back")
            self.assertFalse((self.home / "test-agents" / "work" / item["target"]).exists())
            self.assertEqual(self._hashes(), self.before)
        finally:
            db.close()

    def test_legacy_change_without_provenance_is_refused(self):
        db = self._lesson()
        digest = "cd" * 32
        empty = hashlib.sha256(b"").hexdigest()
        db.execute(
            """
            INSERT INTO kb_changes(
              public_id, competency_id, kind, client, target_rel, title, base_sha, after_sha, body, diff, digest,
              status, version, summary, created_utc, updated_utc
            ) VALUES ('weak-change', NULL, 'create_agent', 'claude-code', '.claude/agents/weak.md', 'слабый', ?, ?, 'нет шагов', 'diff', ?, 'approved', 1, '', 't', 't')
            """,
            (empty, hashlib.sha256("нет шагов".encode()).hexdigest(), digest),
        )
        db.execute(
            """
            INSERT INTO kb_change_approvals(
              public_id, change_id, digest, change_version, nonce_hash, status, version, expires_utc, created_utc
            ) VALUES ('weak-approval', (SELECT id FROM kb_changes WHERE public_id='weak-change'), ?, 1, 'hash', 'consumed', 2, '2999-01-01T00:00:00+00:00', 't')
            """,
            (digest,),
        )
        db.commit()
        with self.assertRaises(KbError) as denied:
            apply_change(db, "weak-change", {"expected_version": 1, "approval_id": "weak-approval"}, key(), "human")
        self.assertEqual(denied.exception.code, "STALE_APPROVAL")
        self.assertFalse((self.home / "test-agents" / "work" / ".claude" / "agents" / "weak.md").exists())
        self.assertEqual(self._hashes(), self.before)
        db.close()

    def test_revoked_approval_does_not_write(self):
        db = self._lesson()
        item = outcome(db)["give"][0]
        opened = challenge(db, {"proposal_id": item["id"], "version": item["version"], "digest": item["digest"]}, key(), "human")
        nonce = opened["data"]["nonce"]
        channel(opened["data"]["challenge_id"], nonce, item["digest"], item["version"])
        confirm(
            db,
            {"challenge_id": opened["data"]["challenge_id"], "nonce": nonce, "version": item["version"], "digest": item["digest"], "scope_id": "test-agent", "budget_id": "0"},
            key(),
            "human",
        )
        revoked = revoke_change(db, opened["data"]["challenge_id"], {"expected_version": 2}, key(), "human")
        self.assertFalse(revoked["data"]["applied"])
        with self.assertRaises(KbError):
            apply_change(db, item["id"], {"expected_version": revoked["version"], "approval_id": opened["data"]["challenge_id"]}, key(), "human")
        self.assertEqual(self._hashes(), self.before)
        self.assertFalse((self.home / "test-agents" / "work" / item["target"]).exists())
        db.close()


class AgentHttpTests(unittest.TestCase):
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
        self.home = Path(tempfile.mkdtemp(prefix="uchenik-agents-http-"))
        self.agents = self.home / "agent-home"
        os.environ["UCHENIK_HOME"] = str(self.home)
        os.environ["UCHENIK_AGENT_HOME"] = str(self.agents)
        writer = self.agents / ".claude" / "agents" / "writer.md"
        writer.parent.mkdir(parents=True)
        writer.write_text("# Писатель\nПишет тексты.\n", encoding="utf-8")
        self.writer = writer

    def call(self, method, path, body=None, idempotency=None, actor="human"):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.url + path, data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if idempotency:
            request.add_header("Idempotency-Key", idempotency)
        request.add_header("X-Uchenik-Actor", actor)
        from uchenik.auth import token_for

        request.add_header("Authorization", "Bearer " + token_for("human" if actor == "human" else "machine"))
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def test_window_channel_is_required_before_the_test_agent(self):
        db = connect()
        import_files(db, [{"name": "lesson-card.md", "text": LESSON}])
        db.close()
        status, payload = self.call("GET", "/v1/learning/outcome")
        self.assertEqual(status, 200)
        self.assertTrue(payload["data"]["give"])
        item = payload["data"]["give"][0]
        original = self.writer.read_bytes()
        status, opened = self.call(
            "POST",
            "/v1/human-approval/challenge",
            {"proposal_id": item["id"], "version": item["version"], "digest": item["digest"]},
            key(),
        )
        self.assertEqual(status, 200)
        challenge_id = opened["data"]["challenge_id"]
        nonce = opened["data"]["nonce"]
        status, denied = self.call(
            "POST",
            "/v1/human-approval/confirm",
            {"challenge_id": challenge_id, "nonce": nonce, "version": item["version"], "digest": item["digest"], "scope_id": "test-agent", "budget_id": "0"},
            key(),
        )
        self.assertEqual(status, 403)
        self.assertEqual(self.writer.read_bytes(), original)
        sent = channel(challenge_id, nonce, item["digest"], item["version"])
        self.assertTrue(sent["ok"])
        status, approved = self.call(
            "POST",
            "/v1/human-approval/confirm",
            {"challenge_id": challenge_id, "nonce": nonce, "version": item["version"], "digest": item["digest"], "scope_id": "test-agent", "budget_id": "0"},
            key(),
        )
        self.assertEqual(status, 200)
        self.assertFalse(approved["data"]["applied"])
        self.assertEqual(self.writer.read_bytes(), original)
        status, applied = self.call(
            "POST",
            f"/v1/changes/{item['id']}/apply",
            {"expected_version": approved["version"], "approval_id": challenge_id},
            key(),
        )
        self.assertEqual(status, 200, applied)
        self.assertTrue(applied["data"]["applied"])
        self.assertFalse(applied["data"]["production_written"])
        self.assertEqual(self.writer.read_bytes(), original)
        copied = self.home / "test-agents" / "work" / item["target"]
        self.assertTrue(copied.is_file())
        status, dismissed = self.call(
            "POST",
            "/v1/learning/dismiss",
            {"change_id": payload["data"]["missing"][0]["id"], "expected_version": payload["data"]["missing"][0]["version"]},
            key(),
        )
        self.assertEqual(status, 200)
        self.assertEqual(dismissed["data"]["status"], "rejected")
        self.assertEqual(self.writer.read_bytes(), original)
