"""Ядро, доступ и резерв: то, что комплект требует проверить кодом."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-sec-")

from uchenik.auth import token_for  # noqa: E402
from uchenik.lifecycle import claim_lease  # noqa: E402
from uchenik.mcp_http import handle as mcp_handle  # noqa: E402
from uchenik.migrate import STEPS, current_version, migrate  # noqa: E402
from uchenik.os_vault import MemoryVault, use_vault  # noqa: E402
from uchenik.paths import data_dir  # noqa: E402
from uchenik.proc_guard import is_mcp_bridge, pids_window_may_stop  # noqa: E402
from uchenik.settings import read_key, save_settings  # noqa: E402
from uchenik.store import connect, new_task, search  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


def _cmdline(pid: int, args=None) -> str:
    proc = Path(f"/proc/{pid}/cmdline")
    if proc.is_file():
        return proc.read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace")
    # На Windows и macOS нет /proc: берём командную строку, с которой процесс запущен.
    return " ".join(str(part) for part in (args or []))


def _free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class SecurityTests(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="uchenik-sec-case-")
        os.environ["UCHENIK_HOME"] = self.home
        use_vault(MemoryVault())

    def test_provider_key_is_not_a_file(self):
        save_settings(base_url="https://example.test/v1", model="student", api_key="secret-key-value")
        self.assertFalse((data_dir() / "provider.key").exists())
        self.assertEqual(read_key(), "secret-key-value")
        self.assertNotIn("secret-key-value", json.dumps(save_settings()))
        use_vault(MemoryVault())
        (data_dir() / "provider.key").write_text("legacy-secret", encoding="utf-8")
        self.assertEqual(read_key(), "legacy-secret")
        self.assertFalse((data_dir() / "provider.key").exists())
        source = (ROOT / "core" / "uchenik" / "os_vault.py").read_text(encoding="utf-8")
        self.assertIn("WinVaultKeyring", source)
        self.assertIn("keyring.backends.macOS", source)
        self.assertNotIn("provider.key", source)

    def test_os_vault_separates_custom_home_without_reading_default_key(self):
        from unittest.mock import Mock, patch
        from uchenik.os_vault import OsKeyringVault, SERVICE, service_name
        backend = OsKeyringVault.__new__(OsKeyringVault)
        backend._ring = Mock()
        with patch.dict(os.environ, {'UCHENIK_HOME': ''}):
            self.assertEqual(service_name(), SERVICE)
        with patch.dict(os.environ, {'UCHENIK_HOME': self.home}):
            first = service_name()
            backend.get('api_key')
            backend._ring.get_password.assert_called_once_with(first, 'api_key')
            self.assertNotEqual(first, SERVICE)
            backend.set('api_key', 'synthetic-not-a-real-key')
            backend._ring.set_password.assert_called_once_with(first, 'api_key', 'synthetic-not-a-real-key')
        with patch.dict(os.environ, {'UCHENIK_HOME': str(Path(self.home) / 'other')}):
            second = service_name()
            self.assertNotEqual(first, second)
            backend._ring.get_password.return_value = None
            backend.delete('api_key')
            backend._ring.delete_password.assert_called_once_with(second, 'api_key')
            backend._ring.get_password.assert_called_with(second, 'api_key')

    def test_failed_migration_keeps_the_previous_version(self):
        db = connect()
        from uchenik.migrate import LATEST

        self.assertEqual(current_version(db), LATEST)

        def bad(target) -> None:
            target.execute("CREATE TABLE IF NOT EXISTS migration_probe(note TEXT)")
            target.execute("INSERT INTO migration_probe(note) VALUES ('лишнее')")
            raise RuntimeError("сбой")

        with self.assertRaises(RuntimeError):
            migrate(db, [*STEPS, (LATEST + 1, "bad", bad)])
        self.assertEqual(current_version(db), LATEST)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM migration_probe").fetchone()[0], 0)
        db.close()

    def test_lease_is_not_taken_twice(self):
        db = connect()
        task_id = new_task(db, "learn", "дело")
        self.assertTrue(claim_lease(db, task_id, "первый", 30))
        self.assertFalse(claim_lease(db, task_id, "второй", 30))
        later = datetime.now(timezone.utc) + timedelta(seconds=90)
        self.assertTrue(claim_lease(db, task_id, "второй", 30, now=later))
        db.close()

    def test_kernel_survives_a_dead_parent_and_a_second_copy_does_not_start(self):
        port = _free_port()
        env = os.environ.copy()
        env["UCHENIK_HOME"] = self.home
        env["UCHENIK_PORT"] = str(port)
        env["UCHENIK_PARENT_PID"] = "999999"
        env["PYTHONPATH"] = str(ROOT / "core")
        first = subprocess.Popen(
            [sys.executable, "-m", "uchenik"],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            self.assertTrue(self._healthy(port, first), self._output(first))
            self.assertIsNone(first.poll())
            second_env = dict(env)
            second_env["UCHENIK_PORT"] = str(_free_port())
            second = subprocess.Popen(
                [sys.executable, "-m", "uchenik"],
                cwd=str(ROOT),
                env=second_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            out, _ = second.communicate(timeout=15)
            self.assertEqual(second.returncode, 0)
            self.assertIn("ALREADY", out)
            self.assertIsNone(first.poll())
            self._stop(port)
            first.wait(timeout=10)
        finally:
            if first.poll() is None:
                first.terminate()
                try:
                    first.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    first.kill()

    def test_local_api_rejects_the_forbidden_paths(self):
        port = _free_port()
        env = os.environ.copy()
        env["UCHENIK_HOME"] = self.home
        env["UCHENIK_PORT"] = str(port)
        env["UCHENIK_PARENT_PID"] = "1"
        env["PYTHONPATH"] = str(ROOT / "core")
        proc = subprocess.Popen(
            [sys.executable, "-m", "uchenik"],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        outside = Path(tempfile.mkdtemp(prefix="uchenik-outside-"))
        (outside / "secret.md").write_text("ЧУЖОЙ-СЕКРЕТ", encoding="utf-8")
        try:
            self.assertTrue(self._healthy(port, proc), self._output(proc))
            health = self._json("GET", port, "/health")
            self.assertEqual(health["version"], "0.1.10")
            self.assertNotIn("token", health)
            self.assertEqual(self._status("POST", port, "/v1/settings", {"base_url": "https://evil.example"}), 401)
            refused = self._call(
                "POST",
                port,
                "/v1/settings",
                {"base_url": "https://evil.example"},
                token=token_for("machine"),
                extra={"X-Uchenik-Actor": "human"},
            )
            self.assertEqual(refused[0], 403)
            cross = self._call(
                "POST",
                port,
                "/v1/imports",
                {"files": [{"name": "a.txt", "text": "текст"}]},
                token=token_for("human"),
                extra={"Origin": "https://evil.example"},
            )
            self.assertEqual(cross[0], 403)
            plain = self._call("POST", port, "/v1/imports", None, token=token_for("human"), content_type="text/plain", raw=b"{}")
            self.assertEqual(plain[0], 415)
            stolen = self._call(
                "POST",
                port,
                "/v1/imports",
                {"directory": str(outside)},
                token=token_for("human"),
            )
            self.assertEqual(stolen[0], 400)
            self.assertIn("не принимается", stolen[1]["error"])
            tool = mcp_handle(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "uchenik_submit_task", "arguments": {"directory": str(outside)}},
                }
            )
            text = tool["result"]["content"][0]["text"]
            self.assertTrue(tool['result']['isError'])
            self.assertEqual(json.loads(text)['error'], 'VALIDATION_REQUIRED')
            self.assertNotIn("ЧУЖОЙ-СЕКРЕТ", text)
            db = connect()
            try:
                self.assertFalse(search(db, "ЧУЖОЙ-СЕКРЕТ"))
            finally:
                db.close()
            grant = self._call("POST", port, "/v1/grants", {"path": str(outside)}, token=token_for("human"))
            self.assertEqual(grant[0], 403)
            granted = self._call("POST", port, "/v1/grants", {"path": str(outside)}, token=token_for("picker"))
            self.assertEqual(granted[0], 200)
            imported = self._call(
                "POST",
                port,
                "/v1/imports",
                {"grant": granted[1]["grant"]},
                token=token_for("machine"),
            )
            self.assertEqual(imported[0], 200)
            self.assertEqual(imported[1]["status"], "completed")
            from uchenik.mcp_server import _forward

            status = _forward({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "uchenik_status", "arguments": {}}})
            self.assertIn("result", status)
            self.assertFalse(status["result"].get("isError"))
            self._stop(port)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()

    def test_window_close_leaves_the_kernel_and_the_mcp_bridge(self):
        port = _free_port()
        env = os.environ.copy()
        env["UCHENIK_HOME"] = self.home
        env["UCHENIK_PORT"] = str(port)
        env["UCHENIK_PARENT_PID"] = "999999"
        env["PYTHONPATH"] = str(ROOT / "core")
        kernel = subprocess.Popen(
            [sys.executable, "-m", "uchenik"],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        bridge_home = tempfile.mkdtemp(prefix="uchenik-bridge-")
        bridge_env = dict(env)
        bridge_env["UCHENIK_HOME"] = bridge_home
        bridge = subprocess.Popen(
            [sys.executable, "-m", "uchenik", "mcp"],
            cwd=str(ROOT),
            env=bridge_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            self.assertTrue(self._healthy(port, kernel), self._output(kernel))
            time.sleep(0.3)
            self.assertIsNone(bridge.poll(), "мост mcp завершился сам")
            self.assertIsNone(kernel.poll())
            lock = json.loads((Path(self.home) / "runtime" / "instance.json").read_text(encoding="utf-8"))
            actual_pid = lock['pid']
            if sys.platform == 'win32' and actual_pid != kernel.pid:
                # Windows venv launcher — родитель, а не процесс самого ядра.
                parent = subprocess.check_output(['powershell.exe', '-NoProfile', '-Command',
                    f'(Get-CimInstance Win32_Process -Filter "ProcessId={int(actual_pid)}").ParentProcessId'],
                    text=True, timeout=10).strip()
                self.assertEqual(int(parent), kernel.pid)
            else:
                self.assertEqual(actual_pid, kernel.pid)
            self.assertEqual(lock["version"], "0.1.10")
            commands = {
                actual_pid: _cmdline(actual_pid, kernel.args),
                bridge.pid: _cmdline(bridge.pid, bridge.args),
            }
            self.assertNotIn("mcp", commands[actual_pid].split())
            self.assertTrue(is_mcp_bridge(commands[bridge.pid]))
            self.assertEqual(
                pids_window_may_stop("close", lock_pid=lock["pid"], spawned_pid=None, commands=commands),
                [],
            )
            stopped = pids_window_may_stop("exit", lock_pid=lock["pid"], spawned_pid=actual_pid, commands=commands)
            self.assertEqual(stopped, [actual_pid])
            self.assertNotIn(bridge.pid, stopped)
            strangers = {7001: "uchenik-core mcp", 7002: "uchenik-core.exe mcp", 7003: "Codex uchenik-core mcp"}
            self.assertEqual(
                pids_window_may_stop("replace", lock_pid=7001, spawned_pid=7002, commands=strangers),
                [],
            )
            # Закрытие окна ничего не посылает: и ядро, и мост живы.
            time.sleep(0.4)
            self.assertIsNone(kernel.poll())
            self.assertIsNone(bridge.poll())
            self._stop(port)
            kernel.wait(timeout=10)
            self.assertIsNone(bridge.poll(), "остановка ядра погасила мост")
            token_file = Path(tempfile.gettempdir()) / "uchenik-token.txt"
            from uchenik.auth import token_for

            self.assertEqual(token_file.read_text(encoding="utf-8"), token_for("machine"))
            self.assertNotEqual(token_file.read_text(encoding="utf-8"), token_for("human"))
        finally:
            for stream in (bridge.stdin, bridge.stdout, bridge.stderr, kernel.stdout):
                if stream is not None:
                    stream.close()
            if bridge.poll() is None:
                bridge.terminate()
                try:
                    bridge.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    bridge.kill()
            if kernel.poll() is None:
                kernel.terminate()
                try:
                    kernel.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    kernel.kill()

    def test_installer_stops_old_binaries_and_checks_the_old_tag(self):
        rust = (ROOT / "src-tauri" / "src" / "main.rs").read_text(encoding="utf-8")
        lifecycle = (ROOT / "core" / "uchenik" / "lifecycle.py").read_text(encoding="utf-8")
        hook = (ROOT / "src-tauri" / "windows" / "hooks.nsi").read_text(encoding="utf-8")
        workflow = (ROOT / ".github" / "workflows" / "core-installer.yml").read_text(encoding="utf-8")
        self.assertNotIn("UCHENIK_PARENT_PID", rust)
        self.assertNotIn("stop_stray_cores", rust)
        self.assertNotIn("0x2000", rust)
        self.assertNotIn("uchenik*", rust)
        self.assertNotIn("/IM", rust)
        # Оболочка теперь владеет OS handle дочернего процесса, не убивает PID из JSON.
        self.assertIn('Mutex<Option<tauri_plugin_shell::process::CommandChild>>', rust)
        self.assertIn('CORE_CHILD.lock()', rust)
        self.assertIn('read_token("human")', rust)
        self.assertNotIn('fn is_bridge', rust)
        self.assertIn("Выход", rust)
        self.assertIn("CloseRequested", rust)
        self.assertNotIn("CommandExt", rust)
        self.assertIn("CreateJobObjectW", lifecycle)
        self.assertNotIn("0x2000", lifecycle)
        self.assertNotIn("taskkill", hook)
        self.assertNotIn("Stop-Process", hook)
        self.assertNotIn("Get-Content", hook)
        self.assertIn("ExecutablePath", hook)
        self.assertIn("NSIS_HOOK_PREUNINSTALL", hook)
        self.assertIn("UCHENIK_REQUIRE_FILE_CLOSED", hook)
        self.assertIn("closed-check.nsh", hook)
        self.assertNotIn("$TEMP\\uchenik-stop.ps1", hook)
        self.assertIn("uchenik-0.1.9-2", workflow)
        self.assertNotIn("$APPDATA\\Uchenik", hook)

    def _healthy(self, port: int, proc: subprocess.Popen[str]) -> bool:
        for _ in range(50):
            if proc.poll() is not None:
                return False
            try:
                self._json("GET", port, "/health")
                return True
            except Exception:
                time.sleep(0.1)
        return False

    def _output(self, proc: subprocess.Popen[str]) -> str:
        if proc.poll() is None:
            return ""
        out, _ = proc.communicate(timeout=2)
        return out or ""

    def _stop(self, port: int) -> None:
        self._call("POST", port, "/v1/runtime/stop", {"confirmation": True}, token=token_for("human"))

    def _json(self, method: str, port: int, path: str) -> dict:
        status, payload = self._call(method, port, path, None if method == "GET" else {})
        self.assertEqual(status, 200)
        return payload

    def _status(self, method: str, port: int, path: str, body: dict | None) -> int:
        return self._call(method, port, path, body)[0]

    def _call(
        self,
        method: str,
        port: int,
        path: str,
        body: dict | None,
        token: str = "",
        extra: dict | None = None,
        content_type: str = "application/json",
        raw: bytes | None = None,
    ) -> tuple[int, dict]:
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode("utf-8"))
        headers = {"Host": "127.0.0.1"}
        if data is not None:
            headers["Content-Type"] = content_type
        if token:
            headers["Authorization"] = "Bearer " + token
        if extra:
            headers.update(extra)
        request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


class InstallerSafetyTests(unittest.TestCase):
    def _hook(self):
        return (ROOT / 'src-tauri/windows/hooks.nsi').read_text(encoding='utf-8')

    def _powershell(self):
        # Исполняем точный FileWrite-текст, не перевод его логики на Python.
        import re
        parts = re.findall(r'^  FileWrite \$R8 "(.*)"$', self._hook(), re.MULTILINE)
        self.assertTrue(parts)
        return ''.join(part.replace(r'$\r$\n', '\n').replace('$$', '$') for part in parts)

    def test_install_and_uninstall_abort_instead_of_terminating_processes(self):
        hook = self._hook()
        for forbidden in ('Stop-Process', 'taskkill', 'Get-Content', 'ConvertFrom-Json'):
            self.assertNotIn(forbidden, hook)
        self.assertIn('$PLUGINSDIR', hook)
        self.assertNotIn('$TEMP', hook)
        self.assertIn('ExecWait', hook)
        self.assertIn('${If} $R7 != 0', hook)
        self.assertIn('-NonInteractive', hook)
        self.assertIn('Get-CimInstance Win32_Process -ErrorAction Stop', hook)
        for name in ('NSIS_HOOK_PREINSTALL', 'NSIS_HOOK_PREUNINSTALL'):
            body = hook.split('!macro ' + name + '\n', 1)[1].split('!macroend', 1)[0]
            self.assertIn('!insertmacro UCHENIK_REQUIRE_CLOSED', body)
            self.assertIn('!insertmacro UCHENIK_REQUIRE_FILE_CLOSED', body)
            self.assertIn('closed-check.nsh', body)
        override = (ROOT / 'src-tauri/windows/closed-check.nsh').read_text(encoding='utf-8')
        self.assertIn('!macroundef CheckIfAppIsRunning', override)
        self.assertIn('!macro CheckIfAppIsRunning executablePath productName', override)
        self.assertIn('!insertmacro UCHENIK_REQUIRE_FILE_CLOSED', override)
        calls = '\n'.join(line for line in hook.splitlines() if 'System::Call' in line)
        self.assertIn('RmGetList', calls)
        self.assertNotIn('RmShutdown', calls)
        self.assertIn('RestartManager_EndSession', hook)

    @unittest.skipUnless(sys.platform == 'win32', 'Нужен Windows Restart Manager')
    def test_restart_manager_observes_only_our_controlled_file_without_shutdown(self):
        import ctypes
        from ctypes import wintypes
        rm = ctypes.WinDLL('rstrtmgr', use_last_error=True)
        rm.RmStartSession.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD, wintypes.LPWSTR]
        rm.RmStartSession.restype = wintypes.DWORD
        rm.RmRegisterResources.argtypes = [wintypes.DWORD, wintypes.UINT, ctypes.POINTER(wintypes.LPCWSTR), wintypes.UINT, ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p]
        rm.RmRegisterResources.restype = wintypes.DWORD
        rm.RmGetList.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT), ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
        rm.RmGetList.restype = wintypes.DWORD
        rm.RmEndSession.argtypes = [wintypes.DWORD]
        rm.RmEndSession.restype = wintypes.DWORD
        handle, key = wintypes.DWORD(), ctypes.create_unicode_buffer(33)
        with tempfile.TemporaryDirectory(prefix='uchenik-rm-file-') as tmp:
            path = Path(tmp) / 'controlled.txt'
            path.write_text('controlled fixture', encoding='utf-8')
            self.assertEqual(rm.RmStartSession(ctypes.byref(handle), 0, key), 0)
            child = None
            try:
                files = (wintypes.LPCWSTR * 1)(str(path))
                self.assertEqual(rm.RmRegisterResources(handle, 1, files, 0, None, 0, None), 0)
                needed, count, reasons = wintypes.UINT(), wintypes.UINT(), wintypes.DWORD()
                self.assertEqual(rm.RmGetList(handle, ctypes.byref(needed), ctypes.byref(count), None, ctypes.byref(reasons)), 0)
                self.assertEqual(needed.value, 0)
                code = 'import sys; f=open(sys.argv[1]); print("ready",flush=True); sys.stdin.readline(); f.close()'
                child = subprocess.Popen([sys.executable, '-I', '-c', code, str(path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.assertEqual(child.stdout.readline().strip(), 'ready')
                needed, count, reasons = wintypes.UINT(), wintypes.UINT(), wintypes.DWORD()
                self.assertEqual(rm.RmGetList(handle, ctypes.byref(needed), ctypes.byref(count), None, ctypes.byref(reasons)), 234)
                self.assertGreater(needed.value, 0)
                child.communicate('\n', timeout=10)
                self.assertEqual(child.returncode, 0)
            finally:
                if child is not None and child.poll() is None:
                    child.kill()  # Только собственный Popen/OS handle, никогда PID из данных.
                    child.communicate(timeout=10)
                self.assertEqual(rm.RmEndSession(handle), 0)

    @unittest.skipUnless(sys.platform == 'win32', 'Нужен настоящий Windows PowerShell')
    def test_real_powershell_fail_closed_on_controlled_process_fixtures(self):
        script = self._powershell()
        param, body = script.split('\n', 1)
        # Никаких реальных CIM-запросов, завершений, runtime-файлов или credentials.
        fixtures = [
            ('empty', 'return @()', 0),
            ('selected_core', "return [pscustomobject]@{Name='uchenik-core.exe'; ExecutablePath='C:\\Fixture\\Uchenik\\uchenik-core.exe'; CommandLine='core'}", 2),
            ('mcp', "return [pscustomobject]@{Name='uchenik-core.exe'; ExecutablePath='C:\\Fixture\\Uchenik\\uchenik-core.exe'; CommandLine='mcp'}", 2),
            ('missing_command_line', "return [pscustomobject]@{Name='uchenik-core.exe'; ExecutablePath='C:\\Fixture\\Uchenik\\uchenik-core.exe'; CommandLine=$null}", 2),
            ('missing_path', "return [pscustomobject]@{Name='uchenik-core.exe'; ExecutablePath=$null}", 3),
            ('foreign_directory', "return [pscustomobject]@{Name='uchenik-core.exe'; ExecutablePath='C:\\Other\\uchenik-core.exe'}", 0),
            ('prefix_collision', "return [pscustomobject]@{Name='uchenik-core.exe'; ExecutablePath='C:\\Fixture\\Uchenik-other\\uchenik-core.exe'}", 0),
            ('lookalike_name', "return [pscustomobject]@{Name='uchenik-core.exe.other'; ExecutablePath='C:\\Fixture\\Uchenik\\uchenik-core.exe.other'}", 0),
            ('custom_install', "return [pscustomobject]@{Name='uchenik.exe'; ExecutablePath='D:\\Custom\\uchenik.exe'}", 2),
            ('legacy_path', "return [pscustomobject]@{Name='uchenik.exe'; ExecutablePath=('C:\\Fixture\\' + (-join ([char]0x0423,[char]0x0447,[char]0x0435,[char]0x043D,[char]0x0438,[char]0x043A)) + '\\uchenik.exe')}", 2),
            ('case_insensitive', "return [pscustomobject]@{Name='UCHENIK.EXE'; ExecutablePath='c:\\fixture\\UCHENIK\\UCHENIK.EXE'}", 2),
            ('enumeration_error', "throw 'controlled CIM failure'", 3),
        ]
        with tempfile.TemporaryDirectory(prefix='uchenik-installer-guard-') as tmp:
            path = Path(tmp) / 'controlled.ps1'
            for name, fixture, expected in fixtures:
                with self.subTest(name=name):
                    prelude = (
                        "$env:LOCALAPPDATA = 'C:\\Fixture'\n"
                        'function Get-CimInstance { param($ClassName, $ErrorAction) ' + fixture + ' }\n'
                        "function Stop-Process { throw 'unexpected termination' }\n"
                        "function Get-Process { throw 'unexpected process access' }\n"
                    )
                    path.write_text(param + '\n' + prelude + body, encoding='utf-8-sig')
                    done = subprocess.run(
                        ['powershell.exe', '-NoProfile', '-NonInteractive', '-File', str(path), '-InstallDir', 'D:\\Custom'],
                        capture_output=True, timeout=20,
                    )
                    self.assertEqual(done.returncode, expected, (name, done.stderr.decode('utf-8', 'replace')))


if __name__ == "__main__":
    unittest.main()
