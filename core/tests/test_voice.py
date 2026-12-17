from __future__ import annotations

import array
import base64
import hashlib
import io
import json
import math
import os
import tarfile
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path

os.environ.setdefault("UCHENIK_HOME", tempfile.mkdtemp(prefix="uchenik-voice-"))

from uchenik.dialogue import openai_complete  # noqa: E402
from uchenik.learn import import_files  # noqa: E402
from uchenik.server import Handler, LoopbackServer  # noqa: E402
from uchenik.settings import save_settings  # noqa: E402
from uchenik.store import add_turn, connect  # noqa: E402
from uchenik.voice import accept_voice_file  # noqa: E402
from uchenik.voice.audio import VoiceError, decode_audio, write_wav  # noqa: E402
from uchenik.voice.engine import transcribe_wav_file  # noqa: E402
from uchenik.voice.model import MODEL_FILES, MODEL_SHA256, ensure_model, extract_model, model_ready  # noqa: E402
from uchenik.voice.save import correct, latest_pending, save_this, search_saved  # noqa: E402
from uchenik.voice.session import begin_speech, interrupt, may_speak, set_clock, status, update  # noqa: E402
from uchenik.voice.speak import bind, russian_voice  # noqa: E402
from uchenik.voice.text import is_save_command, relate  # noqa: E402
from uchenik.voice.worker import _public, recognize_samples  # noqa: E402
import uchenik.dialogue as dialogue  # noqa: E402
import uchenik.voice.service as service  # noqa: E402


def sine_wav(seconds: float = 0.25, amplitude: float = 0.25) -> bytes:
    count = int(16000 * seconds)
    samples = array.array(
        "h",
        (int(amplitude * 32767 * math.sin(2 * math.pi * 220 * i / 16000)) for i in range(count)),
    )
    buf = io.BytesIO()
    with wave.open(buf, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(samples.tobytes())
    return buf.getvalue()


def tiny_archive(names: dict[str, bytes], evil: str | None = None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        for name, data in names.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        if evil:
            info = tarfile.TarInfo(evil)
            raw = b"no"
            info.size = len(raw)
            archive.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


class VoiceTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="uchenik-voice-"))
        os.environ["UCHENIK_HOME"] = str(self.home)
        self.spoken: list[str] = []
        service.bind_transcriber(lambda samples, rate: "вот это сохрани")
        service.bind_page_reader(lambda: None)
        bind(lambda text: self.spoken.append(text) or True)
        dialogue.openai_complete = openai_complete

    def tearDown(self):
        set_clock(None)
        service.bind_transcriber(None)
        service.bind_page_reader(None)
        bind(None)
        dialogue.openai_complete = openai_complete

    def _isolated_light_test(self, method):
        # Другие тесты вправе загрузить av/sherpa. Проверка ленивого импорта
        # должна начинаться в новом процессе, а не зависеть от порядка pytest.
        import subprocess
        import sys
        core = Path(__file__).resolve().parents[1]
        env = dict(os.environ, UCHENIK_LIGHT_PROBE='1')
        code = (
            'import sys, unittest; '
            f'sys.path[:0] = {[str(core), str(core / "tests")]!r}; '
            'from test_voice import VoiceTests; '
            f'r = unittest.TextTestRunner().run(unittest.TestSuite([VoiceTests({method!r})])); '
            'raise SystemExit(not r.wasSuccessful())'
        )
        result = subprocess.run([sys.executable, '-I', '-c', code], env=env,
                                capture_output=True, text=True, timeout=45)
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-5000:])

    def test_00_light_import(self):
        if os.environ.get('UCHENIK_LIGHT_PROBE') != '1':
            self._isolated_light_test('test_00_light_import')
            return
        import sys

        self.assertNotIn("sherpa_onnx", sys.modules)
        self.assertNotIn("av", sys.modules)
        self.assertFalse(service.voice_status()["model_ready"])
        self.assertEqual(service.voice_status()["model_hint"], "около 23 МБ")

    def test_unicode_wav_is_read_in_place_without_public_audio_copy(self):
        from unittest.mock import Mock, patch
        from uchenik.voice.worker import recognize_wav
        folder = self.home / 'Личная запись'
        folder.mkdir()
        wav = folder / 'Речь.wav'
        raw = sine_wav()
        wav.write_bytes(raw)
        public = self.home / 'public-fixture'
        recognizer = Mock()
        recognizer.create_stream.return_value = Mock()
        recognizer.is_ready.return_value = False
        recognizer.get_result.return_value = 'Контрольная речь'
        with patch.dict(os.environ, {'PUBLIC': str(public)}), \
             patch('shutil.copy2', side_effect=AssertionError('Личная речь не копируется')):
            self.assertEqual(recognize_wav(wav, factory=lambda: recognizer), 'Контрольная речь')
        self.assertEqual(wav.read_bytes(), raw)
        self.assertFalse(public.exists())
        self.assertEqual(list(folder.iterdir()), [wav])

    def test_asr_sources_do_not_use_private_github_without_explicit_configuration(self):
        from unittest.mock import patch
        from uchenik.voice import model
        with patch.dict(os.environ, {model.ASR_REPOSITORY_ENV: ''}), \
             patch.object(model.shutil, 'which', return_value='fixture-gh'), \
             patch.object(model, 'quiet_run', side_effect=AssertionError('Нет разрешённого репозитория')) as execute:
            self.assertEqual(model._sources(), (model._github_archive, model._mirror_files))
            with self.assertRaises(VoiceError):
                model._gh_release()
            execute.assert_not_called()
        with patch.dict(os.environ, {model.ASR_REPOSITORY_ENV: 'sample-user/own-models'}), \
             patch.object(model.shutil, 'which', return_value='fixture-gh'):
            self.assertIn(model._gh_release, model._sources())

    def test_command_phrases(self):
        self.assertTrue(is_save_command("Вот это сохрани"))
        self.assertTrue(is_save_command("вот это, сохрани!"))
        self.assertTrue(is_save_command("Сохрани это, пожалуйста"))
        self.assertTrue(is_save_command("Ученик, сохрани вот это"))
        self.assertFalse(is_save_command("не сохрани это"))
        self.assertFalse(is_save_command("преподаватель сказал вот это сохрани в конспекте"))
        self.assertFalse(is_save_command("расскажи про сохранение"))

    def test_selection_wins_and_keeps_context(self):
        db = connect()
        add_turn(db, "uchenik", "Ответ про лазурь на панели.", False)
        db.commit()
        result = save_this(
            db,
            stream="text",
            phrase="вот это сохрани",
            selection="выделенная фраза про порог",
            answer={"text": "Ответ про лазурь на панели.", "at": "2026-12-05T00:00:00+00:00"},
            course_page={"title": "Урок", "text": "Текст страницы курса про лазурь."},
        )
        self.assertEqual(result["status"], "completed")
        self.assertFalse(result["needs_choice"])
        self.assertFalse(result["model_called"])
        self.assertIn("выделение", result["summary"])
        hits = search_saved(db, "порог")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["source"], "Сохранено")
        self.assertIn("личное", hits[0]["tags"])
        self.assertTrue(hits[0]["created_utc"])
        self.assertNotIn("/", hits[0]["source"])
        db.close()

    def test_last_answer_and_old_page(self):
        db = connect()
        add_turn(db, "uchenik", "Свежий ответ про карточку курса.", False)
        db.commit()
        old = {
            "text": "Старый ответ про карточку курса и ещё много лишних слов чтобы отличаться.",
            "at": "2020-01-01T00:00:00+00:00",
        }
        page = {"title": "Урок про порог", "text": "На странице написано про порог семнадцать."}
        result = save_this(db, stream="owner_mic", answer=old, course_page=page, phrase="вот это сохрани")
        self.assertIn("страницу", result["summary"])
        self.assertFalse(result["needs_choice"])
        self.assertIn("Урок про порог", search_saved(db, "порог")[0]["title"])
        db.close()

    def test_ambiguous_mark_and_correction_keep_history(self):
        db = connect()
        add_turn(db, "uchenik", "Свежий ответ про два смысла и лазурь.", False)
        db.commit()
        page = {"title": "Страница", "text": "Текст открытой страницы про другие слова и море."}
        result = save_this(
            db,
            stream="text",
            phrase="вот это сохрани",
            answer={"text": "Свежий ответ про два смысла и лазурь.", "at": "2099-01-01T00:00:00+00:00"},
            course_page=page,
        )
        self.assertTrue(result["needs_choice"])
        self.assertTrue(result["saved_id"])
        self.assertTrue(latest_pending(db))
        fixed = correct(db, result["saved_id"], body="Поправленный смысл про море и лазурь, который надо оставить.")
        self.assertEqual(fixed["relation"], "correction")
        rows = db.execute("SELECT body, relation FROM voice_knowledge ORDER BY created_utc").fetchall()
        self.assertEqual(len(rows), 2)
        self.assertIn("Свежий ответ", rows[0]["body"])
        self.assertEqual(rows[1]["relation"], "correction")
        pending = latest_pending(db)
        self.assertIsNotNone(pending)
        confirmed = correct(db, pending["saved_id"], confirm=True)
        self.assertIn("Оставил", confirmed["summary"])
        self.assertIsNone(latest_pending(db))
        db.close()

    def test_correction_reaches_later_local_dialogue_only_in_its_context(self):
        from uchenik.voice.save import context_corrections
        db = connect()
        self.addCleanup(db.close)
        saved = save_this(db, stream='text', selection='Исходная отметка о пороге.', conversation='lesson-a')
        first = correct(db, saved['saved_id'], body='Порог равен семнадцати.', conversation='lesson-a')
        latest = correct(db, first['saved_id'], body='Порог равен девятнадцати.', conversation='lesson-a')
        for index in range(12):
            add_turn(db, 'user', 'Посторонний вопрос ' + str(index), False, context_id='lesson-a')
        db.commit()
        self.assertEqual([x['id'] for x in context_corrections(db, 'lesson-a')], [latest['saved_id']])
        answer = dialogue.reply(db, 'Продолжим работу.', use_model=False, context_id='lesson-a')
        self.assertIn('Порог равен девятнадцати.', answer['answer'])
        self.assertNotIn('Порог равен семнадцати.', answer['answer'])
        self.assertFalse(answer['model_called'])
        other = dialogue.reply(db, 'Продолжим работу.', use_model=False, context_id='lesson-b')
        self.assertNotIn('девятнадцати', other['answer'])
        sibling = correct(db, saved['saved_id'], body='Новая ветка поправки: порог двадцать один.', conversation='lesson-a')
        self.assertEqual([x['id'] for x in context_corrections(db, 'lesson-a')], [sibling['saved_id']])
        db.execute('BEGIN IMMEDIATE')
        dialogue.reply(db, 'Ещё вопрос.', use_model=False, commit=False, context_id='lesson-a')
        self.assertTrue(db.in_transaction)
        db.rollback()

    def test_correction_prompt_wiring_is_not_model_qualification(self):
        from unittest.mock import patch
        db = connect()
        self.addCleanup(db.close)
        saved = save_this(db, stream='text', selection='Начальное правило.', conversation='lesson-a')
        correct(db, saved['saved_id'], body='Учти только утверждённый порог девятнадцать.', conversation='lesson-a')
        # Уже показанная локальная поправка в истории тоже не должна уйти
        # модели при запрете на внешнее использование локальных материалов.
        dialogue.reply(db, 'Продолжим.', use_model=False, context_id='lesson-a')
        # Подменён только транспорт: проверяем состав сообщения, не интеллект.
        for allowed in (False, True, False):
            with patch.object(dialogue, 'require_model_start'), \
                 patch.object(dialogue, 'load_provider_route', return_value={'base_url':'https://invalid.example/v1','model':'test'}), \
                 patch('uchenik.model_policy.status', return_value={'local_materials_allowed':allowed}), \
                 patch.object(dialogue, 'openai_complete', return_value='Контроль транспорта, не ответ модели.') as wire:
                dialogue.reply(db, 'Продолжим.', context_id='lesson-a')
                prompt = str(wire.call_args.args[3])
                self.assertEqual('Учти только утверждённый порог девятнадцать.' in prompt, allowed)
                dialogue.reply(db, 'Продолжим.', context_id='lesson-b')
                self.assertNotIn('девятнадцать', str(wire.call_args.args[3]))

    def test_course_correction_respects_external_model_and_revocation(self):
        from unittest.mock import patch
        from uuid import uuid4
        from uchenik.coursebook import grant_rights, revoke_rights
        from uchenik.voice.save import context_corrections
        db = connect()
        self.addCleanup(db.close)
        for external in (False, True):
            context = 'rights-' + str(external)
            origin = 'https://course-' + str(external).lower() + '.example'
            rights = grant_rights(db, {'source_scope':{'origin':origin},
                'effects':['read','retain','infer','derived'] + (['external_model'] if external else []),
                'purpose':'Проверка границ поправки', 'evidence_refs':['operator-test']}, str(uuid4()), 'human')['data']
            source = 'course:' + rights['id'] + ':' + origin
            saved = save_this(db, stream='text', selection='Исходный учебный текст.', conversation=context,
                              selection_refs=[{'source':source,'title':'Разрешённый пример'}])
            correction = correct(db, saved['saved_id'], body='coursecorrection: уточнённое правило.', conversation=context)
            local = dialogue.reply(db, 'Продолжим.', use_model=False, context_id=context)
            self.assertIn('coursecorrection', local['answer'])
            with patch.object(dialogue, 'require_model_start'), \
                 patch.object(dialogue, 'load_provider_route', return_value={'base_url':'https://invalid.example/v1','model':'test'}), \
                 patch('uchenik.model_policy.status', return_value={'local_materials_allowed':True}), \
                 patch.object(dialogue, 'openai_complete', return_value='Контроль состава сообщения.') as wire:
                dialogue.reply(db, 'Продолжим.', context_id=context)
                self.assertEqual('coursecorrection' in str(wire.call_args.args[3]), external)
                revoke_rights(db, rights['id'], {'expected_version':1}, str(uuid4()), 'human')
                self.assertEqual(context_corrections(db, context), [])
                dialogue.reply(db, 'Продолжим.', context_id=context)
                self.assertNotIn('coursecorrection', str(wire.call_args.args[3]))
            self.assertIsNotNone(db.execute('SELECT id FROM voice_knowledge WHERE id=?', (correction['saved_id'],)).fetchone())
            self.assertNotIn('coursecorrection', dialogue.reply(db, 'Продолжим.', use_model=False, context_id=context)['answer'])

    def test_duplicate_repeat_revision_alongside(self):
        self.assertEqual(relate("Порог семнадцать!", "порог семнадцать"), "duplicate")
        self.assertEqual(relate("порог семнадцать относится к демонстрации курса целиком", "порог семнадцать"), "revision")
        db = connect()
        body = "Уникальная фраза про лазурную панель курса."
        first = save_this(db, stream="text", selection=body, phrase="вот это сохрани")
        second = save_this(db, stream="text", selection=body, phrase="сохрани это")
        self.assertEqual(second["relation"], "duplicate")
        self.assertEqual(first["saved_id"], second["saved_id"])
        extended = body + " Дополнение про то, как панель ведёт себя на слабом ноутбуке вечером."
        third = save_this(db, stream="text", selection=extended, phrase="вот это сохрани")
        self.assertEqual(third["relation"], "revision")
        self.assertNotEqual(third["saved_id"], first["saved_id"])
        other = save_this(db, stream="text", selection="Уникальная фраза про другую панель мастерской.", phrase="вот это сохрани")
        self.assertEqual(other["relation"], "alongside")
        self.assertEqual(db.execute("SELECT COUNT(*) AS n FROM voice_knowledge").fetchone()["n"], 3)
        db.close()

    def test_teacher_tts_and_echo_are_not_commands(self):
        db = connect()
        blocked = save_this(db, stream="lesson_audio", phrase="вот это сохрани", selection="чужая фраза преподавателя")
        self.assertFalse(blocked["command"])
        self.assertEqual(db.execute("SELECT COUNT(*) AS n FROM voice_knowledge").fetchone()["n"], 0)
        spoken = save_this(db, stream="agent_tts", phrase="вот это сохрани", selection="озвучка")
        self.assertEqual(spoken["status"], "ignored")
        begin_speech("Вот это сохрани, пожалуйста")
        from uchenik.voice.session import echo_of_tts
        from uchenik.voice.text import similar

        self.assertTrue(echo_of_tts("вот это сохрани пожалуйста", similar))
        db.close()

    def test_quiet_does_not_block_saving(self):
        update({"isolation_confirmed": True, "tts_enabled": True, "quiet": True})
        reply_ok, _ = may_speak("reply")
        init_ok, _ = may_speak("initiative")
        self.assertFalse(reply_ok)
        self.assertFalse(init_ok)
        db = connect()
        result = save_this(db, stream="text", selection="тихий режим не мешает сохранить мысль", phrase="вот это сохрани")
        self.assertEqual(result["status"], "completed")
        self.assertFalse(self.spoken)
        db.close()

    def test_interrupt_stops_speech_not_listening(self):
        update({"isolation_confirmed": True, "listening": True})
        begin_speech("сейчас говорю ответ")
        found = interrupt()
        self.assertTrue(found["stopped_playback"])
        self.assertLess(found["latency_ms"], 400)
        self.assertTrue(found["capture_kept"])
        self.assertEqual(found["state"], "listening")
        begin_speech("ещё фраза")
        update({"listening": False})
        again = interrupt()
        self.assertEqual(again["state"], "interrupted")
        self.assertFalse(again["capture_kept"])

    def test_conference_mic_forces_text(self):
        found = status()
        self.assertFalse(found["can_listen"])
        self.assertIn("созвон", found["note"].lower())
        opened = update({"conference_mic": "open", "isolation_confirmed": True})
        self.assertFalse(opened["can_listen"])
        closed = update({"conference_mic": "closed"})
        self.assertTrue(closed["can_listen"])

    def test_version_conflict_and_one_context(self):
        first = status()
        second = status()
        self.assertEqual(first["context_id"], second["context_id"])
        update({"mic_enabled": False, "expected_version": first["version"]})
        with self.assertRaises(Exception):
            update({"mic_enabled": True, "expected_version": first["version"]})
        db = connect()
        saved = save_this(db, stream="text", selection="контекст один", phrase="вот это сохрани")
        self.assertEqual(saved["context_id"], second["context_id"])
        db.close()

    def test_dialogue_save_does_not_call_model(self):
        save_settings(base_url="https://example.test/v1", model="student", api_key="secret-key-value")

        def boom(*_args, **_kwargs):
            raise AssertionError("модель")

        dialogue.openai_complete = boom
        db = connect()
        add_turn(db, "uchenik", "Последний ответ, который надо сохранить целиком.", False)
        db.commit()
        result = service.handle_dialogue(db, {"message": "Вот это сохрани."})
        self.assertFalse(result["model_called"])
        self.assertNotIn("secret-key-value", json.dumps(result, ensure_ascii=False))
        self.assertIn("Сохранил", result["answer"])
        db.close()

    def test_voice_question_sends_text_not_audio(self):
        save_settings(base_url="https://example.test/v1", model="student", api_key="secret-key-value")
        seen = {}

        def fake(base_url, api_key, model, messages, *, purpose):
            self.assertEqual(purpose, 'dialogue')
            seen["key"] = api_key
            seen["content"] = messages[-1]["content"]
            return "Это ответ заглушки."

        dialogue.openai_complete = fake
        service.bind_transcriber(lambda samples, rate: "Что такое лазурь на панели?")
        update({"isolation_confirmed": True, "conference_mic": "closed", "tts_enabled": True})
        db = connect()
        import_files(db, [{"name": "a.md", "text": "Лазурь встречалась на панели и не объяснена."}])
        from unittest.mock import patch
        # Проверяется только преобразование звука в текст на fake-транспорте.
        # Штатный допуск отдельно проверяется тестами запрета, здесь сети нет.
        with patch('uchenik.dialogue.require_model_start'), \
             patch('uchenik.model_policy.status', return_value={'local_materials_allowed': True, 'model_starts_allowed': True}):
            result = service.handle_utterance(db, {"audio_base64": base64.b64encode(sine_wav()).decode(), "stream": "owner_mic"})
        self.assertTrue(result["model_called"], result)
        self.assertIn("Лазурь", seen["content"])
        self.assertNotIn("audio", seen["content"])
        self.assertIsNone(seen["key"])  # Ключ читает только защищённый транспорт.
        self.assertNotIn("secret-key-value", json.dumps({k: v for k, v in result.items() if k != "answer"}))
        self.assertTrue(self.spoken)
        db.close()

    def test_silence_and_echo_do_not_transcribe_into_chat(self):
        update({"isolation_confirmed": True, "conference_mic": "closed"})

        def boom(*_args, **_kwargs):
            raise AssertionError("тишину не распознаём")

        service.bind_transcriber(boom)
        db = connect()
        silent = base64.b64encode(sine_wav(amplitude=0)).decode()
        result = service.handle_utterance(db, {"audio_base64": silent, "stream": "owner_mic"})
        self.assertIn("не расслышал", result["summary"])
        begin_speech("Что такое лазурь на панели курса сегодня")
        service.bind_transcriber(lambda samples, rate: "Что такое лазурь на панели курса сегодня")
        echo = service.handle_utterance(db, {"audio_base64": base64.b64encode(sine_wav()).decode(), "stream": "owner_mic"})
        self.assertIn("эхо", echo["summary"])
        lesson = service.handle_utterance(
            db,
            {"audio_base64": base64.b64encode(sine_wav()).decode(), "stream": "lesson_audio"},
        )
        service.bind_transcriber(lambda samples, rate: "вот это сохрани")
        lesson = service.handle_utterance(
            db,
            {"audio_base64": base64.b64encode(sine_wav()).decode(), "stream": "lesson_audio"},
        )
        self.assertFalse(lesson["command"])
        from uchenik.voice.save import ensure_schema

        ensure_schema(db)
        self.assertEqual(db.execute("SELECT COUNT(*) AS n FROM voice_knowledge").fetchone()["n"], 0)
        db.close()

    def test_telegram_receiver(self):
        db = connect()
        add_turn(db, "uchenik", "Ответ, который человек просит сохранить из телеграма.", False)
        db.commit()
        calls = {"n": 0}

        def hear(samples, rate):
            calls["n"] += 1
            return "вот это сохрани"

        material = accept_voice_file(
            sine_wav(),
            name="voice.ogg",
            source={"channel_id": "42", "message_id": 7, "api_hash": "should-not-stick", "title": "Канал"},
            role="material",
            db=db,
            transcribe=hear,
        )
        self.assertFalse(material["command"])
        self.assertFalse(material["model_called"])
        self.assertNotIn("api_hash", material["source"])
        self.assertEqual(material["source"]["message_id"], 7)
        self.assertEqual(db.execute("SELECT COUNT(*) AS n FROM voice_knowledge").fetchone()["n"], 0)
        owner = accept_voice_file(sine_wav(), name="me.wav", role="owner", db=db, transcribe=hear, source={"message_id": "нет"})
        self.assertTrue(owner["command"])
        self.assertEqual(owner["saved"]["status"], "completed")
        again = accept_voice_file(sine_wav(), name="voice.ogg", source={"channel_id": "42", "message_id": 7, "title": "Канал"}, role="material", db=db, transcribe=hear)
        self.assertTrue(again["duplicate"])
        self.assertEqual(calls["n"], 2)
        db.close()

    def test_wav_and_ogg_decode(self):
        samples, rate = decode_audio(sine_wav(), "mic.wav")
        self.assertEqual(rate, 16000)
        self.assertGreater(len(samples), 1000)
        import av

        raw = array.array("h", (int(0.2 * 32767 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(3200)))
        wav_buf = io.BytesIO()
        with wave.open(wav_buf, "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(16000)
            handle.writeframes(raw.tobytes())
        wav_buf.seek(0)
        source = av.open(wav_buf, format="wav")
        out = io.BytesIO()
        container = av.open(out, mode="w", format="ogg")
        stream = container.add_stream("libopus", rate=16000)
        for frame in source.decode(audio=0):
            frame.pts = None
            for packet in stream.encode(frame):
                container.mux(packet)
        for packet in stream.encode(None):
            container.mux(packet)
        container.close()
        decoded, decoded_rate = decode_audio(out.getvalue(), "voice.ogg")
        self.assertEqual(decoded_rate, 16000)
        self.assertGreater(len(decoded), 1000)
        target = self.home / "round.wav"
        write_wav(target, samples, rate)
        self.assertTrue(target.is_file())

    def test_model_archive_is_checked_and_not_bundled(self):
        repo = Path(__file__).resolve().parents[2]
        self.assertFalse(list(repo.rglob("*.onnx")))
        folder = self.home / "extracted"
        with self.assertRaises(VoiceError):
            extract_model(tiny_archive({"tokens.txt": b"a"}, evil="../evil.txt"), folder)
        self.assertFalse((self.home / "evil.txt").exists())
        payload = tiny_archive({name: b"ok" for name in MODEL_FILES})
        with self.assertRaises(VoiceError):
            ensure_model(fetch=lambda url: payload, digest="0" * 64)
        from uchenik.voice.model import model_dir, model_root

        real = model_dir()
        real.mkdir(parents=True, exist_ok=True)
        for name in MODEL_FILES:
            (real / name).write_bytes(b"x")
        (model_root() / "sherpa-onnx-streaming-zipformer-small-ru-vosk-int8-2025-08-16.sha256").write_text(
            MODEL_SHA256 + "\n", encoding="utf-8"
        )

        def boom(_url):
            raise AssertionError("скачивание")

        self.assertEqual(ensure_model(fetch=boom), real)
        self.assertTrue(model_ready())

    def test_worker_loop_without_library_load(self):
        if os.environ.get('UCHENIK_LIGHT_PROBE') != '1':
            self._isolated_light_test('test_worker_loop_without_library_load')
            return
        import sys

        self.assertNotIn("sherpa_onnx", sys.modules)

        class Fake:
            def __init__(self):
                self.ready = True

            def create_stream(self):
                return self

            def accept_waveform(self, rate, samples):
                self.count = len(samples)

            def input_finished(self):
                pass

            def is_ready(self, _stream):
                if self.ready:
                    self.ready = False
                    return True
                return False

            def decode_stream(self, _stream):
                pass

            def get_result(self, _stream):
                return "я тебя люблю"

        import numpy as np

        text = recognize_samples(np.zeros(1600, dtype=np.float32), 16000, factory=Fake)
        self.assertEqual(text, "я тебя люблю")
        self.assertNotIn("tmp", _public(OSError("/tmp/secret/model.onnx")))
        wav = self.home / "in.wav"
        write_wav(wav, [0.1, -0.1, 0.2], 16000)
        self.assertEqual(transcribe_wav_file(wav, run=lambda path: "готово"), "готово")

    def test_http_save_search_and_conflict(self):
        db = connect()
        add_turn(db, "uchenik", "Ответ для окна про карточку.", False)
        db.commit()
        db.close()
        server = LoopbackServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            saved = self.request(server, "POST", "/v1/dialogue", {"message": "Вот это сохрани"})
            self.assertEqual(saved[0], 200)
            self.assertFalse(saved[1]["model_called"])
            self.assertIn("Сохранил", saved[1]["answer"])
            found = self.request(server, "GET", "/v1/knowledge?q=" + urllib.parse.quote("карточку"))
            self.assertTrue(found[1]["hits"])
            self.assertEqual(found[1]["hits"][0]["source"], "Сохранено")
            voice = self.request(server, "GET", "/v1/voice")
            self.assertIn(voice[1]["state"], {"off", "error", "interrupted", "listening", "thinking", "speaking"})
            changed = self.request(server, "POST", "/v1/voice", {"quiet": True, "expected_version": voice[1]["version"]})
            self.assertEqual(changed[0], 200)
            clash = self.request(server, "POST", "/v1/voice", {"quiet": False, "expected_version": voice[1]["version"]})
            self.assertEqual(clash[0], 409)
            blocked = self.request(
                server,
                "POST",
                "/v1/voice/utterance",
                {"audio_base64": base64.b64encode(sine_wav()).decode(), "stream": "owner_mic"},
            )
            self.assertIn("созвон", blocked[1]["summary"].lower())
        finally:
            server.shutdown()
            server.server_close()

    def test_extract_skips_root_folder(self):
        from uchenik.voice.model import MODEL_NAME, extract_model

        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as archive:
            root = tarfile.TarInfo(MODEL_NAME)
            root.type = tarfile.DIRTYPE
            root.mode = 0o755
            archive.addfile(root)
            raw = b"hello"
            leaf = tarfile.TarInfo(f"{MODEL_NAME}/tokens.txt")
            leaf.size = len(raw)
            archive.addfile(leaf, io.BytesIO(raw))
        folder = self.home / "extracted-root"
        extract_model(buf.getvalue(), folder)
        self.assertEqual((folder / "tokens.txt").read_bytes(), b"hello")

    def test_download_reports_progress_and_falls_back(self):
        from uchenik.voice.model import ARCHIVE_BYTES, download_state, ensure_model, progress_text

        self.assertEqual(progress_text(8 * 1024 * 1024, ARCHIVE_BYTES), "Скачано 8 из 23 МБ")
        payload = tiny_archive({name: b"ok" for name in MODEL_FILES})
        with self.assertRaises(VoiceError) as bad:
            ensure_model(fetch=lambda _url: payload, digest="0" * 64)
        self.assertIn("Контрольная сумма", str(bad.exception))
        self.assertNotIn("http", str(bad.exception))
        digest = hashlib.sha256(payload).hexdigest()
        offline = VoiceError("Нет интернета. Распознавание не скачалось. Писать текстом можно сразу.")

        def fail_offline():
            raise offline

        def good_archive():
            return "archive", payload

        folder = ensure_model(sources=[fail_offline, good_archive], digest=digest)
        self.assertTrue((folder / "tokens.txt").is_file())
        self.assertTrue((folder / "NOTICE.txt").is_file())
        self.assertEqual(download_state()["phase"], "ready")
        self.assertNotIn("http", json.dumps(download_state(), ensure_ascii=False))
        with self.assertRaises(VoiceError) as caught:
            ensure_model(sources=[fail_offline, fail_offline], digest="ab" * 32)
        self.assertIn("Нет интернета", str(caught.exception))
        self.assertNotIn("/", str(caught.exception))

        def site_down():
            raise VoiceError("Сайт с распознаванием не открывается. Писать текстом можно сразу.")

        with self.assertRaises(VoiceError) as blocked:
            ensure_model(sources=[site_down], digest=digest)
        self.assertIn("запасн", str(blocked.exception))
        self.assertNotIn("http", str(blocked.exception))

    def test_voice_names_and_initiative_gap(self):
        self.assertEqual(russian_voice(["Alex en_US", "Milena ru_RU"]), "Milena ru_RU")
        self.assertIsNone(russian_voice(["Samantha"]))
        set_clock(lambda: 1000)
        update({"tts_enabled": True, "quiet": False, "initiative": "normal", "isolation_confirmed": True})
        ok, _ = may_speak("initiative")
        self.assertTrue(ok)
        from uchenik.voice.session import mark_initiative

        mark_initiative()
        again, _ = may_speak("initiative")
        self.assertFalse(again)
        set_clock(lambda: 1130)
        later, _ = may_speak("initiative")
        self.assertTrue(later)
        set_clock(None)

    def request(self, server, method: str, path: str, payload: dict | None = None):
        port = server.server_address[1]
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        from uchenik.auth import token_for

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=data,
            method=method,
            headers={
                "Host": "127.0.0.1",
                "Content-Type": "application/json",
                "Authorization": "Bearer " + token_for("human"),
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
