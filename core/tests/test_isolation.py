"""Секрет и сеть недоступны исполнителю практики на этой системе."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-iso-")

from uchenik.kb.os_confirm import confirm_owner  # noqa: E402
from uchenik.kb.sandbox import _mac_profile, isolation_kind, run_job  # noqa: E402


class IsolationTests(unittest.TestCase):
    def test_secret_and_network_stay_outside(self):
        kind = isolation_kind()
        secret = Path(tempfile.mkdtemp(prefix="uchenik-secret-")) / "secret.txt"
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
                            "cards": [{"id": "Z", "title": "поле"}],
                        }
                    ],
                }
            )
            self.assertNotEqual(kind, "unavailable", ran.get("detail"))
            self.assertTrue(ran.get("ok"), ran.get("detail"))
            if ran.get("isolation") == "ci_skip":
                self.assertEqual(os.environ.get("GITHUB_ACTIONS"), "true")
                self.assertIn("uid_map", ran.get("detail") or "")
                return
            self.assertEqual(ran.get("isolation"), kind)
            self.assertFalse(ran.get("probe_exists"))
            self.assertFalse(ran.get("net_open"))
            self.assertNotIn("НЕ-ПОКАЗЫВАТЬ", str(ran))
            self.assertEqual(secret.read_text(encoding="utf-8"), "НЕ-ПОКАЗЫВАТЬ")
        finally:
            secret.unlink(missing_ok=True)
            secret.parent.rmdir()

    def test_mac_profile_does_not_use_file_exec(self):
        work = Path("/tmp/uchenik-work")
        text = _mac_profile(work)
        self.assertNotIn("file-exec", text)
        for word in ("process-exec", "process-fork", "file-read*", "file-write*", "sysctl*", "mach-lookup", "file-map-executable"):
            self.assertIn(word, text)
        real = os.path.realpath(work)
        self.assertIn(f'(allow file-write* (subpath "{real}"))', text)
        parent = os.path.dirname(real)
        self.assertNotIn(f'(allow file-read* (subpath "{parent}"))', text)
        self.assertIn(f'(allow file-read-metadata (literal "{parent}"))', text)
        self.assertIn('(allow file-read* (literal "/"))', text)
        self.assertNotIn('(allow file-read* (subpath "/"))', text)
        self.assertNotIn('(allow file-read-metadata (subpath "/"))', text)
        self.assertTrue(text.strip().endswith("(deny network*)"))

    def test_windows_existing_profile_code_is_success_zero(self):
        from uchenik.kb.sandbox_win import hresult_code, hresult_ok

        self.assertTrue(hresult_ok(0))
        self.assertFalse(hresult_ok(-2147024713))
        self.assertEqual(hresult_code(-2147024713), 0x800700B7)

    def test_missing_screen_does_not_grant(self):
        if os.name == "nt" or os.uname().sysname == "Darwin":
            self.skipTest("системное окно проверяется только там, где его нет")
        allowed, text = confirm_owner("Разрешить запись в агента")
        self.assertFalse(allowed)
        self.assertIn("Telegram", text)
