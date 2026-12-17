"""Уроки Markdown и конспект вебинара без живого экрана и без нейросети."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ["UCHENIK_HOME"] = tempfile.mkdtemp(prefix="uchenik-program-")

from uchenik.loopback import sound_status  # noqa: E402
from uchenik.voice.model import model_ready  # noqa: E402
from uchenik.voice.worker import recognize_wav  # noqa: E402
from uchenik.program import add_from_folder, catalog, finish_webinar, mark_done, remove_card  # noqa: E402
from uchenik.store import connect, list_documents  # noqa: E402


class ProgramTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="uchenik-program-case-"))
        os.environ["UCHENIK_HOME"] = str(self.home)

    def test_lessons_come_from_markdown_and_progress_is_saved(self):
        found = catalog()
        titles = [item["title"] for item in found["lessons"]]
        self.assertIn("Штирлиц", titles)
        self.assertIn("Связки нейросетей", titles)
        shtirlits = next(item for item in found["lessons"] if item["id"] == "01-shtirlits")
        self.assertFalse(shtirlits["body"].lstrip().startswith("#"))
        self.assertIn(shtirlits["mode"], {"поставить", "использовать"})
        updated = mark_done("01-shtirlits")
        done = next(item for item in updated["lessons"] if item["id"] == "01-shtirlits")
        self.assertTrue(done["done"])

    def test_webinar_note_lands_in_knowledge(self):
        db = connect()
        try:
            result = finish_webinar(db, "Спикер показал порог 17.")
            titles = [item["title"] for item in list_documents(db)]
        finally:
            db.close()
        self.assertTrue(result["saved"])
        self.assertIn("Конспект вебинара", titles)

    def test_unknown_lesson_is_refused(self):
        with self.assertRaises(ValueError):
            mark_done("нет-такого")

    def test_own_card_is_the_instruction_without_a_model(self):
        folder = self.home / "Мой агент"
        folder.mkdir()
        (folder / "AGENTS.md").write_text("Делай уроки коротко.\n", encoding="utf-8")
        found = add_from_folder(str(folder))
        card = next(item for item in found["lessons"] if item["own"])
        self.assertIn("Делай уроки коротко.", card["body"])
        self.assertNotIn("# ", card["body"][:5])
        left = remove_card(card["id"])
        self.assertFalse(any(item["id"] == card["id"] for item in left["lessons"]))

    def test_sound_source_is_named(self):
        status = sound_status()
        self.assertIn(status["source"], {"wasapi-process-loopback", "unavailable"})
        self.assertTrue(status["label"].strip())
        self.assertFalse(status["teacher_isolated"])
        self.assertFalse(status["owner_microphone_captured"])

    def test_catalog_has_the_ten_lessons_and_globs(self):
        from uchenik.program import _sign_ready

        cards = catalog()["lessons"]
        titles = [item["title"] for item in cards]
        self.assertNotIn("agent-instructions", {item["id"] for item in cards})
        from uchenik.program import lesson_dir
        self.assertTrue((lesson_dir() / "agent-instructions.md").is_file())
        self.assertEqual(len(titles), 10)
        self.assertIn("Claude Code", titles)
        self.assertIn("Как учиться на вебинаре с Учеником", titles)
        folder = self.home / "extensions"
        (folder / "anthropic.claude-code-9").mkdir(parents=True)
        self.assertTrue(_sign_ready([str(folder / "anthropic.claude-code-*")]))
        self.assertFalse(_sign_ready([str(folder / "missing-*")]))

    def test_same_frame_is_skipped_and_there_is_no_cap_of_24(self):
        from uchenik.capture import frame_changed, start_recording

        same = b"\x89PNG\r\n\x1a\nsame"
        changed, digest = frame_changed("", same)
        self.assertTrue(changed)
        again, _digest = frame_changed(digest, same)
        self.assertFalse(again)
        started = start_recording(lambda: None, grab=lambda: same, interval=0.01)
        self.assertNotIn("24", started["summary"])
        from uchenik.capture import stop_recording

        stop_recording()

    def test_bundle_check_rejects_missing_declared_telegram_dependency(self):
        import builtins
        import json
        from unittest.mock import patch
        from uchenik.__main__ import _bundle_check
        original = builtins.__import__
        def without_aiogram(name, *args, **kwargs):
            if name == 'aiogram' or name.startswith('aiogram.'):
                raise ModuleNotFoundError('controlled missing aiogram')
            return original(name, *args, **kwargs)
        target = self.home / 'bundle-check.json'
        with patch('builtins.__import__', side_effect=without_aiogram):
            self.assertEqual(_bundle_check(str(target)), 1)
        result = json.loads(target.read_text(encoding='utf-8'))
        self.assertFalse(result['telegram_bot'])
        self.assertFalse(result['ok'])
        self.assertEqual(result['telegram_bot_error'], 'ModuleNotFoundError')

    def test_russian_clip_transcript_is_not_empty(self):
        wav = Path(__file__).resolve().parent / "fixtures" / "ru-short.wav"
        self.assertTrue(wav.is_file())
        if not model_ready():
            self.skipTest("модель речи ещё не скачана")
        text = recognize_wav(wav)
        self.assertTrue(text.strip())
