from __future__ import annotations

import os
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class LabelTests(unittest.TestCase):
    def test_back_and_plain_words(self):
        html = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")
        self.assertGreaterEqual(html.count("← Назад"), 9)
        self.assertIn("Дальше", html)
        self.assertIn("Что было на прошлом уроке?", html)
        # Выбранное окно — граница захвата; старый текст подразумевал весь экран.
        self.assertIn("Сохранит кадр только выбранного окна, не весь экран", html)
        self.assertIn("Отметит важный момент: кадр + слова этой минуты", html)
        self.assertIn("Спросит твою нейросеть про то, что сейчас на экране", html)
        self.assertIn("Резервная копия знаний", html)
        self.assertIn("Для опытных", html)
        self.assertIn("moonshot-ai.kimi-code-*", (ROOT / "program" / "08-kimi-code.md").read_text(encoding="utf-8"))
        conf = (ROOT / "src-tauri" / "windows" / "hooks.nsi").read_text(encoding="utf-8")
        self.assertIn("$LOCALAPPDATA\\Uchenik", conf)
        rust = (ROOT / "src-tauri" / "src" / "main.rs").read_text(encoding="utf-8")
        self.assertIn('windows_subsystem = "windows"', rust)
        self.assertIn('use tauri_plugin_shell::ShellExt;', rust)
        self.assertIn('.sidecar("uchenik-core")', rust)
        self.assertNotIn('std::process::Command::new', rust)
        self.assertNotIn("UCHENIK_PARENT_PID", rust)
        self.assertNotIn("stop_stray_cores", rust)
        self.assertIn("Выход", rust)
        self.assertNotIn("Get-Content", conf)
        self.assertIn("ExecutablePath", conf)
        self.assertIn("NSIS_HOOK_PREUNINSTALL", conf)
        self.assertNotIn("Stop-Process", conf)
        self.assertNotIn("taskkill", conf)
        css = (ROOT / "ui" / "style.css").read_text(encoding="utf-8")
        self.assertIn(".btn.back{position:static", css)
        self.assertIn("#wizard-bar{position:fixed", css)
        floating = (ROOT / "ui" / "float.html").read_text(encoding="utf-8")
        for word in ("Учимся вместе", "Слышу", "Вижу", "Запоминаю", "Написать Ученику", "Микрофон", "Сохранить мысль", "Тихий режим", "Пауза", "Завершить"):
            self.assertIn(word, floating)

    def test_health_names_this_core(self):
        import tempfile

        os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-label-")
        from uchenik.server import health

        found = health()
        self.assertEqual(found["name"], "uchenik")
        self.assertNotIn("token", found)
        self.assertEqual(found["version"], "0.1.10")
        self.assertTrue(found["instance_id"])
        self.assertEqual(found["db"], "ok")


if __name__ == "__main__":
    unittest.main()
