from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from uchenik import backup, update_source, update_verify


class WindowsSafetyTests(unittest.TestCase):
    """Unit-only: no kernel/server/CDP/installer/credentials/network."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="uchenik-team-windows-")
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name)
        self.environment = patch.dict(os.environ, UCHENIK_HOME=str(self.home), UCHENIK_VAULT="memory")
        self.environment.start()
        self.addCleanup(self.environment.stop)
        update_verify.reset_public_key()
        self.addCleanup(update_verify.reset_public_key)

    def test_reject_links_rejects_outside_root_without_infinite_parent_walk(self):
        with self.assertRaises(ValueError):
            backup._reject_links(self.home.parent / "outside", self.home)

    def test_integrity_does_not_create_missing_database(self):
        path = self.home / "missing.sqlite"
        with self.assertRaises((ValueError, sqlite3.Error)):
            backup._integrity(path)
        self.assertFalse(path.exists())

    def test_manifest_reparse_is_checked_before_resolve(self):
        folder = self.home / "backups"
        folder.mkdir()
        name = "uchenik-20261210-fixture.sqlite"
        manifest = folder / "uchenik-20261210-fixture.manifest.json"
        manifest.write_text(json.dumps({"schema_version": 3, "secrets_included": False}), encoding="utf-8")
        original = backup.linked
        with patch.object(backup, "linked", side_effect=lambda path: path == manifest or original(path)):
            found, error = backup._load_manifest(name)
        self.assertIsNone(found)
        self.assertTrue(error)

    def test_import_refuses_reparse_parent_before_opening_archive(self):
        parent = self.home / "junction-parent"
        parent.mkdir()
        target = parent / "imported"
        archive = self.home / "never-read.zip"
        archive.write_bytes(b"untrusted")
        original = backup.linked
        with patch.object(backup, "linked", side_effect=lambda path: path == parent or original(path)), patch.object(backup.zipfile, "ZipFile") as reader:
            result = backup.import_instance(archive, target)
        self.assertEqual(result["status"], "failed")
        reader.assert_not_called()
        self.assertFalse(target.exists())

    def test_invalid_signature_encoding_is_bad_not_exception(self):
        self.assertEqual(update_verify.verify_minisign(b"fixture", b"\xff\xfe", "public-fixture"), "bad")

    def test_duplicate_checksum_filename_refused(self):
        digest = hashlib.sha256(b"fixture").hexdigest()
        self.assertEqual(update_verify.parse_sums(f"{digest}  exact.exe\n{digest}  exact.exe\n", "exact.exe"), "")

    def _update(self, download):
        available = {"status": "completed", "current": "0.1.0", "can_download": True,
                     "tag": "uchenik-0.2.0", "asset": "Uchenik_0.2.0_windows-setup.exe"}
        return (patch.object(update_source, "check_update", return_value=available),
                patch.object(update_source, "_lesson_running", return_value=False),
                patch.object(update_source, "_run_gh", side_effect=download),
                patch.object(update_source, "_lock_file", return_value=None),
                patch.object(update_source.sys, "platform", "win32"))

    def test_update_reparse_ready_refused_without_downloading(self):
        ready = self.home / "updates" / "ready"
        ready.mkdir(parents=True)
        original = update_source.linked
        calls = []
        patches = self._update(lambda args, timeout: calls.append(args))
        with patches[0], patches[1], patches[2], patches[3], patches[4], patch.object(update_source, "linked", side_effect=lambda path: path == ready or original(path)):
            result = update_source.download_update()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(calls, [])

    def test_update_busy_lock_refuses_without_downloading(self):
        patches = self._update(lambda args, timeout: self.fail("download during occupied writer lock"))
        with patches[0], patches[1], patches[2], patches[4], patch.object(update_source, "_lock_file", side_effect=BlockingIOError):
            result = update_source.download_update()
        self.assertEqual(result["status"], "blocked")

    def test_update_unique_stage_never_reuses_legacy_signed_files(self):
        legacy = self.home / "updates" / "staging"
        legacy.mkdir(parents=True)
        (legacy / "SHA256SUMS").write_bytes(b"stale signed metadata")
        calls = []
        def download(args, timeout):
            calls.append(args)
            stage = Path(args[args.index("--dir") + 1])
            pattern = args[args.index("--pattern") + 1]
            if pattern.endswith("setup.exe"):
                (stage / pattern).write_bytes(b"fixture installer")
            return subprocess.CompletedProcess(args, 0, "", "")
        patches = self._update(download)
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            result = update_source.download_update()
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["verified"])
        stages = {Path(args[args.index("--dir") + 1]) for args in calls}
        self.assertEqual(len(stages), 1)
        self.assertNotIn(legacy, stages)
        self.assertEqual((legacy / "SHA256SUMS").read_bytes(), b"stale signed metadata")
        self.assertTrue(all(not stage.exists() for stage in stages))

    def test_failed_metadata_download_cannot_promote_even_valid_leftovers(self):
        calls = []
        def download(args, timeout):
            calls.append(args)
            stage = Path(args[args.index("--dir") + 1])
            pattern = args[args.index("--pattern") + 1]
            (stage / pattern).write_bytes(b"fixture")
            return subprocess.CompletedProcess(args, 1 if pattern == "SHA256SUMS" else 0, "", "")
        patches = self._update(download)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patch.object(update_source, "verdict", return_value={"verified": True, "hash_ok": True, "signature": "ok"}) as verifier:
            result = update_source.download_update()
        self.assertEqual(result["status"], "failed")
        verifier.assert_not_called()
        self.assertFalse(any((self.home / "updates" / "ready").glob("*.exe")))
        self.assertEqual(len(calls), 2)

    def test_lesson_status_failure_blocks_update(self):
        with patch("uchenik.capture.status", side_effect=RuntimeError("fixture")):
            self.assertTrue(update_source._lesson_running())

    def test_success_promotes_verified_exact_payload_and_keeps_previous(self):
        asset = "Uchenik_0.2.0_windows-setup.exe"
        ready = self.home / "updates" / "ready"
        ready.mkdir(parents=True)
        (ready / asset).write_bytes(b"old verified fixture")
        def download(args, timeout):
            stage = Path(args[args.index("--dir") + 1])
            pattern = args[args.index("--pattern") + 1]
            (stage / pattern).write_bytes(b"new verified fixture" if pattern == asset else b"fixture")
            return subprocess.CompletedProcess(args, 0, "", "")
        patches = self._update(download)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patch.object(update_source, "verdict", return_value={"verified": True, "hash_ok": True, "signature": "ok"}):
            result = update_source.download_update()
        self.assertTrue(result["verified"])
        self.assertEqual((ready / asset).read_bytes(), b"new verified fixture")
        self.assertEqual((self.home / "updates" / "previous" / asset).read_bytes(), b"old verified fixture")
    def test_integrity_rejects_empty_file_and_reads_valid_database_without_writing(self):
        empty = self.home / "empty.sqlite"
        empty.touch()
        with self.assertRaises(ValueError):
            backup._integrity(empty)
        self.assertEqual(empty.read_bytes(), b"")
        valid = self.home / "valid.sqlite"
        db = sqlite3.connect(valid)
        try:
            db.execute("CREATE TABLE fixture(value TEXT)")
            db.execute("INSERT INTO fixture VALUES ('kept')")
            db.commit()
        finally:
            db.close()
        before = valid.read_bytes()
        original = backup.sqlite3.connect
        with patch.object(backup.sqlite3, "connect", wraps=original) as opener:
            self.assertEqual(backup._integrity(valid), "ok")
        self.assertIn("?mode=ro", opener.call_args.args[0])
        self.assertIs(opener.call_args.kwargs["uri"], True)
        self.assertEqual(valid.read_bytes(), before)

    def test_reject_links_also_rejects_lexical_parent_escape(self):
        with self.assertRaises(ValueError):
            backup._reject_links(self.home / ".." / "outside", self.home)

    def test_restore_reparse_database_refused_before_manifest(self):
        folder = self.home / "backups"
        folder.mkdir()
        name = "uchenik-fixture.sqlite"
        database = folder / name
        database.write_bytes(b"must-not-be-opened")
        original = backup.linked
        with patch.object(backup, "linked", side_effect=lambda path: path == database or original(path)), patch.object(backup, "_load_manifest") as loader:
            result = backup.restore_backup(name)
        self.assertEqual(result["status"], "failed")
        loader.assert_not_called()
        self.assertEqual(database.read_bytes(), b"must-not-be-opened")

    def test_export_reparse_parent_refused_before_creating_backup(self):
        parent = self.home / "junction-parent"
        parent.mkdir()
        original = backup.linked
        with patch.object(backup, "linked", side_effect=lambda path: path == parent or original(path)), patch.object(backup, "create_backup") as creator:
            result = backup.export_instance(parent / "new.zip")
        self.assertEqual(result["status"], "failed")
        creator.assert_not_called()
        self.assertFalse((parent / "new.zip").exists())

    def test_original_selection_with_no_database_does_not_create_one(self):
        self.assertEqual(backup.select_instance("original", True)["status"], "failed")
        self.assertFalse((self.home / "uchenik.sqlite").exists())
        self.assertFalse((self.home / "active-instance.json").exists())

    def test_duplicate_malformed_checksum_filename_also_refused(self):
        digest = hashlib.sha256(b"fixture").hexdigest()
        for malformed in (f"{digest} extra exact.exe", "not-a-hash exact.exe", "exact.exe"):
            with self.subTest(malformed=malformed):
                self.assertEqual(update_verify.parse_sums(f"{digest}  exact.exe\n{malformed}\n", "exact.exe"), "")
        self.assertEqual(update_verify.parse_sums(f"{digest.upper()}  exact.exe\n", "exact.exe"), digest)

    def test_lesson_status_missing_or_non_boolean_is_not_an_update_permit(self):
        for state in ({}, None, {"running": None}, {"running": 0}, {"running": "false"}, {"running": True}):
            with self.subTest(state=state), patch("uchenik.capture.status", return_value=state):
                self.assertTrue(update_source._lesson_running())
        with patch("uchenik.capture.status", return_value={"running": False}):
            self.assertFalse(update_source._lesson_running())

    def test_lesson_status_failure_does_not_even_check_remote_releases(self):
        with patch("uchenik.capture.status", side_effect=RuntimeError("fixture")), patch.object(update_source, "check_update") as listing:
            self.assertEqual(update_source.download_update()["status"], "failed")
        listing.assert_not_called()

    def test_real_stdlib_writer_lock_blocks_second_handle_and_releases_on_close(self):
        calls = []
        patches = self._update(lambda args, timeout: calls.append(args))
        folder = self.home / "updates"
        folder.mkdir()
        lock = folder / "writer.lock"
        # Настоящий byte/flock lock, не ядро и не другой процесс.
        with lock.open("a+b") as first:
            update_source._lock_file(first)
            with patches[0], patches[1], patches[2], patches[4]:
                result = update_source.download_update()
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(calls, [])
        with lock.open("a+b") as again:
            update_source._lock_file(again)

    def test_update_all_reparse_locations_refused_before_download(self):
        asset = "Uchenik_0.2.0_windows-setup.exe"
        for relative in ("updates", "updates/writer.lock", "updates/staging", "updates/ready", "updates/ready/" + asset, "updates/previous", "updates/previous/" + asset):
            with self.subTest(relative=relative):
                marked = self.home / relative
                original = update_source.linked
                patches = self._update(lambda args, timeout: self.fail("reparse download"))
                with patches[0], patches[1], patches[2], patches[3], patches[4], patch.object(update_source, "linked", side_effect=lambda path: path == marked or original(path)):
                    self.assertEqual(update_source.download_update()["status"], "failed")

    def test_signature_download_exit_failure_never_verifies_or_promotes(self):
        calls = []
        def download(args, timeout):
            calls.append(args)
            stage = Path(args[args.index("--dir") + 1])
            pattern = args[args.index("--pattern") + 1]
            (stage / pattern).write_bytes(b"fixture")
            return subprocess.CompletedProcess(args, 2 if pattern.endswith(".sig") else 0, "", "")
        patches = self._update(download)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patch.object(update_source, "verdict") as verifier:
            result = update_source.download_update()
        self.assertEqual(result["status"], "failed")
        verifier.assert_not_called()
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(not Path(args[args.index("--dir") + 1]).exists() for args in calls))

    def test_invalid_utf8_downloaded_sums_keeps_ready_and_cleans_stage(self):
        asset = "Uchenik_0.2.0_windows-setup.exe"
        ready = self.home / "updates" / "ready" / asset
        ready.parent.mkdir(parents=True)
        ready.write_bytes(b"old verified fixture")
        stages = []
        def download(args, timeout):
            stage = Path(args[args.index("--dir") + 1])
            stages.append(stage)
            pattern = args[args.index("--pattern") + 1]
            (stage / pattern).write_bytes(b"\xff" if pattern == "SHA256SUMS" else b"fixture")
            return subprocess.CompletedProcess(args, 0, "", "")
        patches = self._update(download)
        with patches[0], patches[1], patches[2], patches[3], patches[4]:
            result = update_source.download_update()
        self.assertEqual(result["status"], "failed")
        self.assertEqual(ready.read_bytes(), b"old verified fixture")
        self.assertTrue(all(not stage.exists() for stage in stages))

    def test_installer_guards_both_binaries_without_termination(self):
        root = Path(__file__).resolve().parents[2]
        hook = (root / "src-tauri/windows/hooks.nsi").read_text(encoding="utf-8")
        override = (root / "src-tauri/windows/closed-check.nsh").read_text(encoding="utf-8")
        for name in ("NSIS_HOOK_PREINSTALL", "NSIS_HOOK_PREUNINSTALL"):
            body = hook.split("!macro " + name + "\n", 1)[1].split("!macroend", 1)[0]
            self.assertIn('!insertmacro UCHENIK_REQUIRE_FILE_CLOSED "$INSTDIR\\${MAINBINARYNAME}.exe"', body)
            self.assertIn('!insertmacro UCHENIK_REQUIRE_FILE_CLOSED "$INSTDIR\\uchenik-core.exe"', body)
        self.assertIn("!ifmacrodef CheckIfAppIsRunning", override)
        for forbidden in ("Stop-Process", "taskkill", "RmShutdown("):
            self.assertNotIn(forbidden, hook)
        self.assertIn("RmGetList", hook)


if __name__ == "__main__":
    unittest.main()
