from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["UCHENIK_HOME"] = str(Path(tempfile.mkdtemp(prefix="uchenik-upd-")).resolve())

from uchenik import update_source  # noqa: E402
from uchenik.paths import data_dir  # noqa: E402
from uchenik.update_source import INVITE, UPDATE_REPOSITORY, asset_name, check_update, download_update, version_from_tag  # noqa: E402
from uchenik.update_verify import checksum_line, reset_public_key, use_public_key  # noqa: E402


class UpdateSourceTests(unittest.TestCase):
    def setUp(self):
        # macOS /var → /private/var: искусственный профиль не должен быть ссылкой.
        os.environ["UCHENIK_HOME"] = str(Path(tempfile.mkdtemp(prefix="uchenik-upd-case-")).resolve())
        os.environ["GH_TOKEN"] = "token-must-not-leak"
        self.calls = []
        self.repo_patch = patch("uchenik.update_source.UPDATE_REPOSITORY", "example/uchenik")
        self.repo_patch.start()
        self.addCleanup(self.repo_patch.stop)
        reset_public_key()

    def tearDown(self):
        reset_public_key()

    def _gh(self, payload, code=0, write=None):
        def run(argv, capture_output, text, timeout, env, check, **_extra):
            self.calls.append((argv, env))
            if write:
                write()
            stdout = payload if isinstance(payload, str) else json.dumps(payload)
            return subprocess.CompletedProcess(argv, code, stdout=stdout, stderr="secret-from-gh")

        return run

    def test_portable_package_has_no_update_account(self):
        self.assertEqual(UPDATE_REPOSITORY, "")
        source = Path(update_source.__file__).read_text(encoding="utf-8")
        self.assertNotIn("uchenik-build", source)
        self.assertNotIn("ghp_", source)
        self.assertNotIn("github_pat_", source)

    def test_tags(self):
        self.assertEqual(version_from_tag("uchenik-v0.1.6-47573630256"), "0.1.6")
        self.assertEqual(version_from_tag("uchenik-0.1.5"), "0.1.5")
        self.assertEqual(asset_name("0.1.6", "win32"), "Uchenik_0.1.6_windows-setup.exe")
        self.assertEqual(asset_name("0.1.6", "darwin", "arm64"), "Uchenik_0.1.6_mac-apple-silicon.dmg")
        self.assertEqual(asset_name("0.1.6", "darwin", "x86_64"), "Uchenik_0.1.6_mac-intel.dmg")

    def test_missing_gh_asks_for_the_cabinet_invite(self):
        with patch("uchenik.update_source.shutil.which", return_value=None):
            result = check_update()
        self.assertEqual(result["summary"], INVITE)
        self.assertNotIn("token-must-not-leak", json.dumps(result))

    def test_gh_without_access_asks_for_the_cabinet_invite(self):
        with patch("uchenik.update_source.shutil.which", return_value="/usr/bin/gh"), patch(
            "uchenik.update_source.subprocess.run", self._gh([], code=4)
        ):
            result = check_update()
        self.assertEqual(result["summary"], INVITE)
        self.assertNotIn("GH_TOKEN", self.calls[0][1])
        self.assertNotIn("token-must-not-leak", json.dumps(result))
        self.assertNotIn("secret-from-gh", json.dumps(result))
        self.assertEqual(self.calls[0][0][1:5], ["release", "list", "--repo", "example/uchenik"])

    def _signed_installer(self):
        import base64
        import hashlib

        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        private = Ed25519PrivateKey.generate()
        public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        key_id = b"testkey!"
        name = asset_name("0.2.0") or "Uchenik_0.2.0_windows-setup.exe"
        payload = b"installer"
        sums = checksum_line(hashlib.sha256(payload).hexdigest(), name)
        signature = private.sign(hashlib.blake2b(sums).digest())
        comment = "uchenik"
        comment_sig = private.sign(signature + comment.encode())
        public_text = "untrusted comment: minisign public key test\n" + base64.b64encode(b"Ed" + key_id + public).decode() + "\n"
        signature_text = "\n".join(
            [
                "untrusted comment: signature from minisign secret key",
                base64.b64encode(b"ED" + key_id + signature).decode(),
                "trusted comment: " + comment,
                base64.b64encode(comment_sig).decode(),
            ]
        ) + "\n"
        use_public_key(public_text)
        return name, payload, sums.decode(), signature_text.encode()

    def test_newer_release_can_be_downloaded_without_launching_it(self):
        listed = [{"tagName": "uchenik-0.2.0", "isDraft": False}, {"tagName": "uchenik-0.1.5", "isDraft": True}]
        name, payload, sums, signature = self._signed_installer()

        def write():
            argv = self.calls[-1][0] if self.calls else []
            if "download" not in argv:
                return
            folder = Path(argv[argv.index("--dir") + 1])
            folder.mkdir(parents=True, exist_ok=True)
            pattern = argv[argv.index("--pattern") + 1]
            if pattern == "SHA256SUMS.sig":
                (folder / pattern).write_bytes(signature)
            elif pattern == "SHA256SUMS":
                (folder / pattern).write_text(sums, encoding="utf-8")
            else:
                (folder / pattern).write_bytes(payload)

        with patch("uchenik.update_source.shutil.which", return_value="/usr/bin/gh"), patch(
            "uchenik.update_source.subprocess.run", self._gh(listed, write=write)
        ):
            checked = check_update()
            saved = download_update()
        self.assertTrue(checked["can_download"])
        self.assertEqual(checked["seen"], "0.2.0")
        self.assertIn("0.2.0", checked["summary"])
        self.assertEqual(saved.get("status"), "completed", saved)
        self.assertEqual(saved["name"], name)
        self.assertTrue(saved["verified"])
        self.assertIn("не запускает", saved["summary"])
        self.assertTrue((data_dir() / "updates" / "ready" / name).is_file())
        download = self.calls[-1][0]
        self.assertIn("download", download)
        self.assertIn("uchenik-0.2.0", download)
        self.assertNotIn("GH_TOKEN", self.calls[-1][1])

    def test_unsigned_update_is_not_kept(self):
        listed = [{"tagName": "uchenik-0.2.0", "isDraft": False}]
        ready = data_dir() / "updates" / "ready"
        ready.mkdir(parents=True)
        name = asset_name("0.2.0") or "Uchenik_0.2.0_windows-setup.exe"
        previous = ready / name
        previous.write_bytes(b"old-good")

        def write():
            argv = self.calls[-1][0] if self.calls else []
            if "download" not in argv or argv[argv.index("--pattern") + 1] != name:
                return
            folder = Path(argv[argv.index("--dir") + 1])
            folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(b"new-untrusted")

        with patch("uchenik.update_source.shutil.which", return_value="/usr/bin/gh"), patch(
            "uchenik.update_source.subprocess.run", self._gh(listed, write=write)
        ):
            saved = download_update()
        self.assertEqual(saved["status"], "failed")
        self.assertFalse(saved["verified"])
        self.assertIn("не запускает", saved["summary"])
        self.assertEqual(previous.read_bytes(), b"old-good")
        self.assertFalse((data_dir() / "updates" / "staging" / name).exists())

    def test_current_release_is_not_offered_again(self):
        listed = [{"tagName": "uchenik-0.1.5", "isDraft": False}]
        with patch("uchenik.update_source.shutil.which", return_value="/usr/bin/gh"), patch(
            "uchenik.update_source.subprocess.run", self._gh(listed)
        ):
            result = check_update()
        self.assertIn("У тебя уже", result["summary"])
        self.assertNotIn("can_download", result)

    def test_signing_status_does_not_print_secret_values(self):
        script = Path(__file__).resolve().parents[2] / "probes" / "signing-status.py"
        env = dict(os.environ)
        env["WINDOWS_CERTIFICATE"] = "super-secret-certificate"
        env["WINDOWS_CERTIFICATE_PASSWORD"] = "super-secret-password"
        env["TAURI_SIGNING_PRIVATE_KEY"] = "super-secret-minisign"
        env["UPDATE_SIGNING_KEY"] = "super-secret-update-key"
        done = subprocess.run([sys.executable, "-X", "utf8", str(script)], capture_output=True,
                              text=True, encoding="utf-8", env=env, check=True)
        self.assertNotIn("super-secret", done.stdout)
        data = json.loads(done.stdout)
        self.assertTrue(data["windows_signing_ready"])
        self.assertTrue(data["updater_ready"])
        self.assertTrue(data["update_signing_ready"])
        self.assertFalse(data["purchased"])
        self.assertFalse(data["macos_signing_ready"])


if __name__ == "__main__":
    unittest.main()
