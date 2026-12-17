from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("UCHENIK_HOME", tempfile.mkdtemp(prefix="uchenik-connect-"))

from uchenik.connect import cli_sees, handle_request, list_apps, snippet  # noqa: E402
from uchenik.mcp_http import handle  # noqa: E402


def _extensions(home: Path) -> None:
    root = home / ".vscode" / "extensions"
    for name in ("anthropic.claude-code-9", "openai.chatgpt-9", "moonshot-ai.kimi-code-9"):
        (root / name).mkdir(parents=True, exist_ok=True)


def _confirm(payload: dict, home: Path, system: str = "Darwin") -> tuple[dict, dict]:
    prepared = handle_request(payload, home, system)
    if prepared["status"] != "needs_confirm":
        return prepared, prepared
    body = dict(payload)
    body["confirm"] = prepared["preview_id"]
    return prepared, handle_request(body, home, system)


def _globals(home: Path) -> dict[Path, bytes]:
    kept = {}
    for relative in ("AGENTS.md", ".claude/CLAUDE.md", ".codex/AGENTS.md", ".kimi-code/AGENTS.md"):
        path = home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("KEEP-GLOBAL\n", encoding="utf-8")
        kept[path] = path.read_bytes()
    return kept


class ConnectTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="uchenik-home-"))
        self.env = patch.dict(os.environ, UCHENIK_HOME=tempfile.mkdtemp(prefix="uchenik-data-"),
                              UCHENIK_SKIP_OPEN="1", UCHENIK_RUNNING_FOR_TEST="")
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_vscode_backup_and_undo_keep_other_servers(self):
        folder = self.home / "Library" / "Application Support" / "Code"
        folder.mkdir(parents=True)
        config = folder / "User" / "mcp.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"servers": {"other": {"command": "keep"}}}), encoding="utf-8")
        before = config.read_text(encoding="utf-8")
        prepared = handle_request({"id": "vscode"}, self.home, "Darwin")
        self.assertEqual(prepared["status"], "needs_confirm", prepared)
        self.assertEqual(config.read_text(encoding="utf-8"), before)
        result = handle_request({"id": "vscode", "confirm": prepared["preview_id"]}, self.home, "Darwin")
        found = {item["id"]: item for item in list_apps(self.home, "Darwin")}
        self.assertTrue(found["vscode"]["installed"])
        self.assertTrue(found["cherry"]["can_connect"])
        self.assertIn("Установить", found["cherry"]["plain"])
        self.assertIn("переключателем", found["cherry"]["plain"])
        self.assertTrue(found["chatgpt"]["can_connect"])
        self.assertIn("Обычный чат ChatGPT", found["chatgpt"]["plain"])
        for item in found.values():
            self.assertNotIn("~/", item["plain"])
            self.assertNotIn("mcp.json", item["plain"])
            self.assertNotIn(".toml", item["plain"])
            self.assertNotIn("скопир", item["plain"].lower())
        self.assertIn("127.0.0.1", snippet()["http"])
        self.assertNotIn("0.0.0.0", snippet()["http"] + snippet()["stdio"])
        self.assertEqual(result["status"], "completed", result)
        self.assertIn("Открой VS Code", result["summary"])
        self.assertNotIn("SECRET", prepared["preview"])
        saved = json.loads(config.read_text(encoding="utf-8"))
        self.assertEqual(saved["servers"]["other"]["command"], "keep")
        self.assertEqual(saved["servers"]["uchenik"]["type"], "stdio")
        undone = handle_request({"id": "vscode", "undo": True}, self.home, "Darwin")
        self.assertEqual(undone["status"], "completed")
        self.assertIn("Открой", undone["summary"])
        restored = json.loads(config.read_text(encoding="utf-8"))
        self.assertNotIn("uchenik", restored["servers"])
        self.assertEqual(restored["servers"]["other"]["command"], "keep")

    def test_vscode_button_does_not_touch_global_instructions(self):
        folder = self.home / "Library" / "Application Support" / "Code" / "User"
        folder.mkdir(parents=True)
        _extensions(self.home)
        config = folder / "mcp.json"
        config.write_text(json.dumps({"servers": {"other": {"command": "keep"}}}), encoding="utf-8")
        claude = self.home / ".claude.json"
        claude.write_text(json.dumps({"mcpServers": {"foreign": {"command": "stay"}}, "oauth": "SECRET-TOKEN-VALUE"}), encoding="utf-8")
        kept = _globals(self.home)
        prepared, result = _confirm({"vscode": True}, self.home)
        self.assertEqual(result["status"], "completed", result)
        self.assertNotIn("SECRET-TOKEN-VALUE", prepared["preview"])
        self.assertNotIn("SECRET-TOKEN-VALUE", json.dumps(prepared["proposal"], ensure_ascii=False))
        saved = json.loads(config.read_text(encoding="utf-8"))
        self.assertEqual(saved["servers"]["other"]["command"], "keep")
        self.assertIn("uchenik", saved["servers"])
        claude_saved = json.loads(claude.read_text(encoding="utf-8"))
        self.assertEqual(claude_saved["mcpServers"]["foreign"]["command"], "stay")
        self.assertEqual(claude_saved["oauth"], "SECRET-TOKEN-VALUE")
        self.assertIn("uchenik", claude_saved["mcpServers"])
        skill = (self.home / ".claude" / "skills" / "uchenik" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("uchenik_open_course", skill)
        self.assertIn("Не вызывай", skill)
        self.assertNotIn("пройти_курс", skill)
        self.assertNotIn("поиск_в_знаниях", skill)
        for path, blob in kept.items():
            self.assertEqual(path.read_bytes(), blob, str(path))
        self.assertIn("Открой", result["summary"])
        toml = (self.home / ".codex" / "config.toml").read_text(encoding="utf-8")
        self.assertIn("[mcp_servers.uchenik]", toml)
        self.assertNotIn("AGENTS.md", toml)
        kimi = json.loads((self.home / ".kimi-code" / "mcp.json").read_text(encoding="utf-8"))
        self.assertIn("uchenik", kimi["mcpServers"])
        agent = (self.home / ".claude" / "agents" / "uchenik.md").read_text(encoding="utf-8")
        self.assertIn("name: uchenik", agent)
        self.assertIn("mcp__uchenik__uchenik_search", agent)
        self.assertNotIn("пройти_курс", agent)
        undone = handle_request({"id": "claude-code", "undo": True}, self.home, "Darwin")
        self.assertEqual(undone["status"], "completed")
        restored = json.loads(claude.read_text(encoding="utf-8"))
        self.assertNotIn("uchenik", restored["mcpServers"])
        self.assertEqual(restored["oauth"], "SECRET-TOKEN-VALUE")
        self.assertFalse((self.home / ".claude" / "agents" / "uchenik.md").exists())
        self.assertFalse((self.home / ".claude" / "skills" / "uchenik" / "SKILL.md").exists())
        for path, blob in kept.items():
            self.assertEqual(path.read_bytes(), blob, str(path))

    def test_button_replaces_old_path_and_keeps_duplicate_project_keys(self):
        folder = self.home / "Library" / "Application Support" / "Code"
        folder.mkdir(parents=True)
        _extensions(self.home)
        claude = self.home / ".claude.json"
        raw = '{"history":[{"a":1}],"C:/proj":{"a":1},"c:/proj":{"a":2},"user":"keep-me","mcpServers":{"foreign":{"command":"stay"},"uchenik":{"command":"C:\\\\Users\\\\student\\\\AppData\\\\Local\\\\Ученик\\\\uchenik-core.exe","args":["mcp"]}}}'
        claude.write_text(raw, encoding="utf-8")
        codex = self.home / ".codex" / "config.toml"
        codex.parent.mkdir(parents=True)
        codex.write_text(
            "[keep]\ny = 1\n\n[mcp_servers.uchenik]\ncommand = \"C:\\\\Users\\\\student\\\\AppData\\\\Local\\\\Ученик\\\\uchenik-core.exe\"\nargs = [\"mcp\"]\n\n[other]\nx = 2\n",
            encoding="utf-8",
        )
        prepared, result = _confirm({"vscode": True}, self.home)
        self.assertEqual(result["status"], "completed", result)
        self.assertNotIn("Local\\\\Ученик", prepared["preview"])
        text = claude.read_text(encoding="utf-8")
        self.assertIn("C:/proj", text)
        self.assertIn("c:/proj", text)
        saved = json.loads(text)
        self.assertEqual(saved["user"], "keep-me")
        self.assertEqual(saved["history"][0]["a"], 1)
        self.assertEqual(saved["mcpServers"]["foreign"]["command"], "stay")
        self.assertEqual(saved["mcpServers"]["uchenik"]["command"], sys.executable)
        toml = codex.read_text(encoding="utf-8")
        self.assertIn("[keep]", toml)
        self.assertIn("[other]", toml)
        self.assertEqual(sum(1 for line in toml.splitlines() if line.strip() == "[mcp_servers.uchenik]"), 1)
        self.assertNotIn("uchenik-core.exe", toml)
        self.assertIn("Открой", result["summary"])

    def test_prepare_does_not_write_and_stale_confirm_is_refused(self):
        _extensions(self.home)
        (self.home / ".claude").mkdir()
        claude = self.home / ".claude.json"
        claude.write_text('{"user":"keep"}\n', encoding="utf-8")
        prepared = handle_request({"id": "claude-code"}, self.home, "Darwin")
        self.assertEqual(prepared["status"], "needs_confirm")
        self.assertEqual(claude.read_text(encoding="utf-8"), '{"user":"keep"}\n')
        self.assertFalse((self.home / ".claude" / "agents" / "uchenik.md").exists())
        claude.write_text('{"user":"changed"}\n', encoding="utf-8")
        refused = handle_request({"id": "claude-code", "confirm": prepared["preview_id"]}, self.home, "Darwin")
        self.assertEqual(refused["status"], "failed")
        self.assertNotIn("uchenik", claude.read_text(encoding="utf-8"))
        self.assertFalse((self.home / "AGENTS.md").exists())
        self.assertFalse((self.home / ".claude" / "CLAUDE.md").exists())
        self.assertFalse((self.home / ".codex" / "AGENTS.md").exists())

    def test_button_creates_configs_and_cli_list_when_present(self):
        folder = self.home / "Library" / "Application Support" / "Code"
        folder.mkdir(parents=True)
        _extensions(self.home)
        prepared, result = _confirm({"vscode": True}, self.home)
        saved = json.loads((self.home / ".claude.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["mcpServers"]["uchenik"]["args"][-1], "mcp")
        self.assertIn("uchenik_search", prepared["preview"])
        self.assertIn("[mcp_servers.uchenik]", (self.home / ".codex" / "config.toml").read_text(encoding="utf-8"))
        self.assertIn("Открой", result["summary"])
        self.assertTrue((self.home / ".claude" / "agents" / "uchenik.md").is_file())
        # Контракт адаптера отдельно от установленного CLI и его авторизации.
        for program in ("claude", "codex"):
            with patch("uchenik.connect.shutil.which", return_value="controlled-cli"), \
                 patch("uchenik.winquiet.run", return_value=subprocess.CompletedProcess([], 0, "uchenik", "")) as run:
                self.assertTrue(cli_sees(self.home, program))
                self.assertEqual(run.call_args.args[0], ["controlled-cli", "mcp", "list"])
                self.assertEqual(run.call_args.kwargs["cwd"], str(self.home))
                self.assertEqual(run.call_args.kwargs["env"]["USERPROFILE"], str(self.home))
            with patch("uchenik.connect.shutil.which", return_value="controlled-cli"), \
                 patch("uchenik.winquiet.run", return_value=subprocess.CompletedProcess([], 0, "other", "")):
                self.assertFalse(cli_sees(self.home, program))

    def test_every_writable_card_and_honest_unsupported(self):
        ids = ["claude-code", "cursor", "claude-desktop", "windsurf", "lmstudio", "jan", "zed", "codex", "kimi", "vscode"]
        for app_id in ids:
            home = Path(tempfile.mkdtemp(prefix="uchenik-card-"))
            os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-card-data-")
            _extensions(home)
            (home / "Library" / "Application Support" / "Code").mkdir(parents=True)
            (home / ".claude").mkdir()
            (home / ".codex").mkdir()
            (home / ".kimi-code").mkdir()
            (home / ".cursor").mkdir()
            (home / ".lmstudio").mkdir()
            (home / ".codeium" / "windsurf").mkdir(parents=True)
            (home / "Library" / "Application Support" / "Claude").mkdir(parents=True)
            (home / "Library" / "Application Support" / "Jan").mkdir(parents=True)
            (home / ".config" / "zed").mkdir(parents=True)
            if app_id == "claude-code":
                (home / ".claude.json").write_text(
                    '{"C:/proj":{"a":1},"c:/proj":{"a":2},"mcpServers":{"foreign":{"command":"stay"}}}',
                    encoding="utf-8",
                )
            prepared, result = _confirm({"id": app_id}, home)
            self.assertEqual(prepared["status"], "needs_confirm", app_id)
            self.assertEqual(result["status"], "completed", result)
            self.assertIn("Открой", result["summary"])
            if app_id == "windsurf":
                editor = json.loads((home / ".codeium" / "windsurf" / "mcp_config.json").read_text(encoding="utf-8"))
                cascade = json.loads((home / ".config" / "devin" / "mcp_config.json").read_text(encoding="utf-8"))
                self.assertIn("uchenik", editor["mcpServers"])
                self.assertIn("uchenik", cascade["mcpServers"])
            if app_id == "jan":
                jan = json.loads((home / "Library" / "Application Support" / "Jan" / "data" / "mcp_config.json").read_text(encoding="utf-8"))
                self.assertTrue(jan["mcpServers"]["uchenik"]["active"])
                self.assertEqual(jan["mcpServers"]["uchenik"]["type"], "stdio")
            if app_id == "zed":
                zed = json.loads((home / ".config" / "zed" / "settings.json").read_text(encoding="utf-8"))
                self.assertIsInstance(zed["context_servers"]["uchenik"]["command"], str)
        home = Path(tempfile.mkdtemp(prefix="uchenik-dup-"))
        os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-dup-data-")
        _extensions(home)
        (home / "Library" / "Application Support" / "Code").mkdir(parents=True)
        (home / ".claude.json").write_text(
            '{"C:/proj":{"a":1},"c:/proj":{"a":2},"mcpServers":{"foreign":{"command":"stay"}}}',
            encoding="utf-8",
        )
        _confirm({"vscode": True}, home)
        text = (home / ".claude.json").read_text(encoding="utf-8")
        self.assertIn("C:/proj", text)
        self.assertIn("c:/proj", text)
        self.assertIn("foreign", text)
        self.assertIn("uchenik", text)
        cherry = handle_request({"id": "cherry"}, home, "Darwin")
        self.assertEqual(cherry["status"], "failed")
        self.assertIn("не найден", cherry["summary"])
        self.assertNotIn("скопир", cherry["summary"].lower())
        chatgpt = handle_request({"id": "chatgpt"}, home, "Darwin")
        self.assertEqual(chatgpt["status"], "failed")
        self.assertNotIn("скопир", chatgpt["summary"].lower())

    def test_zed_comments_are_left_alone_and_windows_path_is_capitalized(self):
        folder = self.home / ".config" / "zed"
        folder.mkdir(parents=True)
        settings = folder / "settings.json"
        settings.write_text('{\n  // не трогать\n  "theme": "one"\n}\n', encoding="utf-8")
        refused = handle_request({"id": "zed"}, self.home, "Darwin")
        self.assertEqual(refused["status"], "failed")
        self.assertIn("не менял", refused["summary"])
        self.assertIn("// не трогать", settings.read_text(encoding="utf-8"))
        roaming = self.home / "AppData" / "Roaming"
        (roaming / "Zed").mkdir(parents=True)
        previous = os.environ.get("APPDATA")
        os.environ["APPDATA"] = str(roaming)
        try:
            prepared = handle_request({"id": "zed"}, self.home, "Windows")
        finally:
            if previous is None:
                os.environ.pop("APPDATA", None)
            else:
                os.environ["APPDATA"] = previous
        self.assertEqual(prepared["status"], "needs_confirm", prepared)
        self.assertIn(str(roaming / "Zed" / "settings.json"), prepared["preview"])
        self.assertNotIn(str(roaming / "zed" / "settings.json"), prepared["preview"])

    def test_linux_jan_uses_local_share(self):
        (self.home / ".local" / "share" / "Jan").mkdir(parents=True)
        prepared, result = _confirm({"id": "jan"}, self.home, "Linux")
        self.assertEqual(result["status"], "completed", result)
        path = self.home / ".local" / "share" / "Jan" / "data" / "mcp_config.json"
        saved = json.loads(path.read_text(encoding="utf-8"))
        self.assertTrue(saved["mcpServers"]["uchenik"]["active"])
        self.assertIn(str(path), prepared["preview"])

    def test_cherry_link_asks_install_and_chatgpt_is_codex_only(self):
        import base64
        from urllib.parse import parse_qs, unquote, urlparse

        folder = self.home / "Library" / "Application Support" / "Cherry Studio"
        folder.mkdir(parents=True)
        (self.home / "Library" / "Application Support" / "Programs" / "ChatGPT").mkdir(parents=True)
        (self.home / ".codex").mkdir()
        prepared = handle_request({"id": "cherry"}, self.home, "Darwin")
        self.assertEqual(prepared["status"], "needs_confirm", prepared)
        self.assertEqual(prepared["confirm_label"], "Открыть Cherry")
        self.assertIn("Установить", prepared["preview"])
        self.assertIn("переключателем", prepared["preview"])
        self.assertNotIn("isActive", prepared["preview"])
        result = handle_request({"id": "cherry", "confirm": prepared["preview_id"]}, self.home, "Darwin")
        url = result["open_url"]
        self.assertTrue(url.startswith("cherrystudio://mcp/install?servers="))
        encoded = parse_qs(urlparse(url).query)["servers"][0]
        payload = json.loads(base64.b64decode(unquote(encoded)))
        server = payload["mcpServers"]["uchenik"]
        self.assertEqual(server["type"], "stdio")
        self.assertEqual(server["name"], "uchenik")
        self.assertEqual(server["args"][-1], "mcp")
        self.assertNotIn("isActive", server)
        self.assertFalse(any(folder.rglob("*.json")))
        chat = handle_request({"id": "chatgpt"}, self.home, "Darwin")
        self.assertEqual(chat["status"], "needs_confirm")
        self.assertIn("обычного чата ChatGPT", chat["preview"])
        plain = {item["id"]: item for item in list_apps(self.home, "Darwin")}["chatgpt"]["plain"]
        self.assertIn("Обычный чат ChatGPT", plain)
        self.assertIn("config.toml", chat["preview"])

    def test_restart_button_waits_for_confirmation(self):
        folder = self.home / "Library" / "Application Support" / "Code"
        folder.mkdir(parents=True)
        os.environ["UCHENIK_RUNNING_FOR_TEST"] = "vscode"
        try:
            prepared, result = _confirm({"id": "vscode"}, self.home)
            self.assertTrue(result["restart"][0]["running"])
            self.assertIn("Перезапустить VS Code", result["summary"])
            self.assertNotIn("Перезапустил", result["summary"])
            done = handle_request({"id": "vscode", "confirm_restart": True}, self.home, "Darwin")
            self.assertEqual(done["summary"], "Перезапустил VS Code.")
        finally:
            os.environ["UCHENIK_RUNNING_FOR_TEST"] = ""
        idle = handle_request({"id": "vscode", "confirm_restart": True}, self.home, "Darwin")
        self.assertEqual(idle["status"], "failed")
        self.assertIn("не запущена", idle["summary"])

    def test_windows_restart_splits_claude_by_path_and_waits(self):
        from uchenik.connect import wait_until_gone, windows_pids

        processes = [
            {"pid": 1, "name": "claude.exe", "path": r"C:\Users\m\AppData\Roaming\npm\claude.exe"},
            {"pid": 2, "name": "Claude.exe", "path": r"C:\Users\m\AppData\Local\Programs\Claude\Claude.exe"},
            {"pid": 3, "name": "Code.exe", "path": r"C:\Program Files\Microsoft VS Code\Code.exe"},
        ]
        self.assertEqual(windows_pids("claude-code", processes), [1])
        self.assertEqual(windows_pids("claude-desktop", processes), [2])
        self.assertEqual(windows_pids("vscode", processes), [3])
        self.assertNotIn('"/IM"', (Path(__file__).resolve().parents[1] / "uchenik" / "connect.py").read_text(encoding="utf-8"))
        alive = {"on": True}
        ticks = {"t": 0.0}

        def still() -> bool:
            return alive["on"]

        def now() -> float:
            return ticks["t"]

        def pause(seconds: float) -> None:
            ticks["t"] += seconds
            if ticks["t"] >= 0.4:
                alive["on"] = False

        self.assertTrue(wait_until_gone(still, timeout=15, now=now, sleep=pause))
        self.assertLess(ticks["t"], 15)
        alive["on"] = True
        ticks["t"] = 0.0

        def stuck(seconds: float) -> None:
            ticks["t"] += 15

        self.assertFalse(wait_until_gone(still, timeout=15, now=now, sleep=stuck))

    def test_windows_program_files_writes_the_official_config(self):
        previous = {key: os.environ.get(key) for key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA", "APPDATA")}
        os.environ["PROGRAMFILES"] = str(self.home / "PF")
        os.environ["PROGRAMFILES(X86)"] = str(self.home / "PF86")
        os.environ["LOCALAPPDATA"] = str(self.home / "Local")
        os.environ["APPDATA"] = str(self.home / "Roam")
        cases = (
            ("Microsoft VS Code", "vscode", self.home / "Roam" / "Code" / "User" / "mcp.json"),
            ("Claude", "claude-desktop", self.home / "Roam" / "Claude" / "claude_desktop_config.json"),
            ("Cursor", "cursor", self.home / ".cursor" / "mcp.json"),
            ("Windsurf", "windsurf", self.home / ".codeium" / "windsurf" / "mcp_config.json"),
            ("LM Studio", "lmstudio", self.home / ".lmstudio" / "mcp.json"),
            ("Jan", "jan", self.home / "Roam" / "Jan" / "data" / "mcp_config.json"),
            ("Zed", "zed", self.home / "Roam" / "Zed" / "settings.json"),
            ("Cherry Studio", "cherry", None),
            ("ChatGPT", "chatgpt", self.home / ".codex" / "config.toml"),
        )
        try:
            for folder, app_id, config in cases:
                (self.home / "PF" / folder).mkdir(parents=True)
                found = {item["id"]: item for item in list_apps(self.home, "Windows")}
                self.assertTrue(found[app_id]["installed"], app_id)
                prepared, result = _confirm({"id": app_id}, self.home, "Windows")
                self.assertEqual(result["status"], "completed", result)
                if config is not None:
                    self.assertTrue(config.is_file(), app_id)
                    self.assertIn(str(config), prepared["preview"])
                else:
                    self.assertEqual(prepared["proposal"]["files"][0]["path"], "cherrystudio://mcp/install")
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_http_mcp_searches_without_a_model(self):
        answer = handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(answer["result"]["serverInfo"]["name"], "uchenik")
        tools = handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [item["name"] for item in tools["result"]["tools"]]
        self.assertIn("uchenik_search", names)
        self.assertIn("uchenik_task_status", names)
        self.assertIn("uchenik_get_result", names)
        self.assertIn("uchenik_dialog", names)
        self.assertIn("uchenik_cancel_task", names)
        found = handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "uchenik_search", "arguments": {"query": "порог"}}})
        self.assertIn("model_called", found["result"]["content"][0]["text"])
        self.assertNotIn("0.0.0.0", json.dumps(answer))


if __name__ == "__main__":
    unittest.main()
