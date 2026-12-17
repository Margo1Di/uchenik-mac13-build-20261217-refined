"""Адресная проверка выжимки и пометок; адаптеры подменены, не live-приёмка."""
import json
import unittest
from unittest.mock import patch

import test_agent_learning_integration as fixture
from uchenik import program, capture, loopback
from uchenik.voice import service
from uchenik.voice.audio import VoiceError
from uchenik.store import add_document


class PriorityExcerptTests(unittest.TestCase):
    setUp = fixture.AgentLearningIntegrationTests.setUp
    tearDown = fixture.AgentLearningIntegrationTests.tearDown
    budget = fixture.AgentLearningIntegrationTests.budget
    event = fixture.AgentLearningIntegrationTests.event

    def seed(self):
        speech = 'Сначала проверь источник. Затем запиши результат.'
        self.event('lesson.audio.segment', {**self.binding, 'text': speech,
            'start_seconds': 4, 'end_seconds': 6.3})
        mark = {'session_id': self.session, 'context_id': self.session,
            'label': 'вот это сохрани', 'text': speech,
            'at': '2026-12-12T12:00:00+00:00',
            'frame': {'name': 'selected.png', 'sha256': 'a' * 64},
            'context': {'events': [{'data': {'start_seconds': 4, 'end_seconds': 6.3}}]}}
        mark_id = self.event('lesson.moment', mark)
        material = speech + '\n\nПриоритетные пометки:\n' + json.dumps(
            [{'event_id': mark_id, **mark}], ensure_ascii=False)
        add_document(self.db, self.scope, 'Полный текст с пометкой', material)
        self.db.commit()
        identity = self.db.execute('SELECT max(id) FROM documents').fetchone()[0]
        return speech, mark, material, identity

    def test_priority_method_preserves_time_frame_and_source(self):
        _, _, _, identity = self.seed()
        self.tools.read_material(identity, 0)
        result = json.loads(self.tools.save_method(identity, 'Проверить источник',
            'При фактическом ответе', 'Не гарантирует истинность', 'Текст',
            ['Проверь источник [4–6.3 с от начала захвата]'], ['Источник указан'],
            'Пример из урока: сначала проверь источник.'))
        self.assertTrue(result['saved'])
        body = self.db.execute('SELECT body FROM documents WHERE id=?',
            (result['document_id'],)).fetchone()[0]
        for token in ('Приоритетные пометки', 'selected.png', 'start_seconds',
                      'capture_elapsed_seconds', '6.3', 'Условия', 'Критерии'):
            self.assertIn(token, body)
        self.assertEqual(result['status'], 'candidate')

    def test_priority_finish_sends_marks_before_summary(self):
        speech, _, _, _ = self.seed()
        seen = []
        def summarize(material, **kwargs):
            seen.append(material)
            return {'text': 'Пробный разбор', 'status': 'completed', 'model_called': False}
        with patch.object(capture, 'stop_recording', return_value={'status': 'completed'}), \
             patch.object(capture, 'status', return_value={'session_id': self.session}), \
             patch.object(loopback, 'stop_capture', return_value={'stopped': True}), \
             patch.object(loopback, 'stop_listen', return_value=speech), \
             patch.object(loopback, 'lesson_binding', return_value=self.binding), \
             patch.object(loopback, 'segments', return_value=[]), \
             patch.object(program, '_summarize', side_effect=summarize):
            result = program.finish_webinar(self.db, '')
        self.assertTrue(result['saved'])
        self.assertIn('Приоритетные пометки', seen[0])
        self.assertNotIn('selected.png', seen[0])
        self.assertTrue(seen[0].startswith(speech))
        self.assertNotIn('event_id', seen[0])
        saved = self.db.execute("SELECT body FROM documents WHERE title='Конспект вебинара'").fetchone()[0]
        self.assertIn('selected.png', saved)
        self.assertIn('event_id', saved)

    def test_excerpt_rules_reach_both_existing_routes(self):
        from types import SimpleNamespace
        speech, _, _, _ = self.seed()
        captured = []
        def native(**kwargs):
            captured.append(kwargs)
            return SimpleNamespace(id='msg_local', type='message', role='assistant', model='claude-opus-5-5',
                stop_reason='end_turn', content=[SimpleNamespace(type='text', text=json.dumps({
                    'summary': 'Выжимка по материалу', 'priority_marks': [{'mark': 1, 'meaning': 'Проверка источника'}], 'methods': []}))])
        with patch('uchenik.agent_runtime.enabled', return_value=True), \
             patch('uchenik.agent_runtime.PolicyClient.create', side_effect=native), \
             patch('uchenik.agent_runtime.run', side_effect=AssertionError('FREE_RUNNER_FORBIDDEN')):
            result = program._summarize_inner(speech, binding=self.binding)
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(len(captured), 1)
        sent = json.dumps(captured[0], ensure_ascii=False)
        for token in ('Не придумывай цифры', 'по смыслу', 'Приоритетные пометки', 'ASR', 'пример из урока'):
            self.assertIn(token, sent)
        self.assertNotIn('selected.png', sent)
        self.assertNotIn('event_id', sent)
        captured.clear()
        def legacy(*args, **kwargs):
            captured.append(args)
            return 'Выжимка по материалу'
        with patch('uchenik.agent_runtime.enabled', return_value=False), \
             patch('uchenik.dialogue.openai_complete', side_effect=legacy):
            result = program._summarize_inner(speech + '\nОтдельная проверка прежнего пути.', binding=self.binding)
        self.assertEqual(result['status'], 'completed', result)
        self.assertEqual(len(captured), 1)
        for token in ('Не выдумывай цифры', 'Главное в трёх строках', 'пример из урока', 'дословному фрагменту'):
            self.assertIn(token, str(captured[0]))

    def test_priority_voice_recording_uses_current_bound_frame(self):
        self.seed()
        frame = {'name': 'current.png', 'sha256': 'b' * 64}
        with patch.object(capture, 'status', return_value={'running': True, 'session_id': self.session}), \
             patch.object(loopback, 'lesson_binding', return_value=self.binding), \
             patch.object(capture, 'remember_moment', return_value={'status': 'completed',
                 'frame': frame, 'moment': {'context_saved': True}}) as shot:
            result = service._save_from_user(self.db, 'вот это сохрани', '', 'text', conversation=self.session)
        shot.assert_called_once_with(self.db)
        self.assertEqual(result['frame'], frame)

    def test_priority_voice_rejects_foreign_recording_and_failed_frame(self):
        self.seed()
        with patch.object(capture, 'status', return_value={'running': True, 'session_id': 'foreign'}), \
             patch.object(loopback, 'lesson_binding', return_value=self.binding), \
             patch.object(capture, 'remember_moment') as shot:
            with self.assertRaises(VoiceError):
                service._save_from_user(self.db, 'вот это сохрани', '', 'text', conversation=self.session)
            shot.assert_not_called()
        with patch.object(capture, 'status', return_value={'running': True, 'session_id': self.session}), \
             patch.object(loopback, 'lesson_binding', return_value=self.binding), \
             patch.object(capture, 'remember_moment', return_value={'status': 'failed', 'summary': 'Пустой кадр'}):
            with self.assertRaisesRegex(VoiceError, 'Пустой кадр'):
                service._save_from_user(self.db, 'вот это сохрани', '', 'text', conversation=self.session)

    def test_priority_button_exposes_mark_receipt(self):
        with patch.object(capture, 'capture_once', return_value={
                'status': 'completed', 'frame': {'name': 'current.png'}}), \
             patch.object(loopback, 'mark_moment', return_value={'context_saved': True, 'marked': True}) as mark:
            result = capture.remember_moment(self.db)
        mark.assert_called_once_with('вот это сохрани', frame={'name': 'current.png'})
        self.assertTrue(result['moment']['context_saved'])
