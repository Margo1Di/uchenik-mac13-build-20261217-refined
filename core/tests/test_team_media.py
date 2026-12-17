"""Проверка существующих медиа-границ без устройств, сети и модели."""
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from uchenik import capture, loopback


class MediaBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = patch.dict(os.environ, {'UCHENIK_HOME': self.temp.name, 'UCHENIK_VAULT': 'memory'})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_unsaved_frame_removed_after_rights_revoke(self):
        db = Mock()
        binding = {'session_id': 'own-lesson'}
        with patch.object(capture, '_lesson_binding', binding), patch('uchenik.coursebook.session_allowed', return_value=False):
            with self.assertRaises(OSError):
                capture._save_frame(db, capture.png_frame('own'))
        self.assertEqual(list((Path(self.temp.name) / 'captures').glob('*.png')), [])
        db.rollback.assert_called_once()

    def test_unsaved_frame_removed_after_commit_failure(self):
        db = Mock()
        db.commit.side_effect = OSError('synthetic disk failure')
        with patch.object(capture, '_lesson_binding', {'session_id': 'own'}), patch('uchenik.coursebook.session_allowed', return_value=True), patch('uchenik.store.add_document'):
            with self.assertRaises(OSError):
                capture._save_frame(db, capture.png_frame('own'))
        self.assertEqual(list((Path(self.temp.name) / 'captures').glob('*.png')), [])
        db.rollback.assert_called_once()

    def test_committed_frame_is_kept(self):
        db = Mock()
        with patch.object(capture, '_lesson_binding', {'session_id': 'own'}), patch('uchenik.coursebook.session_allowed', return_value=True), patch('uchenik.store.add_document'):
            result = capture._save_frame(db, capture.png_frame('own'))
        self.assertEqual(result['saved'], 1)
        self.assertEqual(len(list((Path(self.temp.name) / 'captures').glob('*.png'))), 1)
        db.rollback.assert_not_called()

    def test_screen_answer_not_shown_after_revoke(self):
        binding = {'session_id': 'own'}
        with patch.object(capture, '_lesson_binding', binding), patch.object(capture, '_selected_id', 'controlled'), patch.object(capture, '_selected_native', {'hwnd': 1}), patch.object(capture, 'grab_png', return_value=capture.png_frame('own')), patch('uchenik.model_policy.require_model_start'), patch('uchenik.model_policy.status', return_value={'vision_allowed': True}), patch('uchenik.coursebook.trusted_session', return_value=True), patch('uchenik.coursebook.session_allowed', side_effect=[True, False]), patch('uchenik.dialogue.openai_complete', return_value='DO_NOT_SHOW'), patch('uchenik.settings.load_public', return_value={'base_url': 'https://provider.invalid/v1', 'model': 'synthetic'}), patch('uchenik.settings.read_key', return_value='synthetic'):
            result = capture.ask_screen(Mock())
        self.assertEqual(result['status'], 'blocked')
        self.assertTrue(result['model_called'])
        self.assertNotIn('DO_NOT_SHOW', str(result))
        self.assertFalse(result['persisted'])

    def test_screen_answer_not_shown_after_selection_change(self):
        def reply(*a, **kw):
            capture._selected_id = 'changed'
            return 'DO_NOT_SHOW'
        with patch.object(capture, '_lesson_binding', None), patch.object(capture, '_selected_id', 'controlled'), patch.object(capture, '_selected_native', {'hwnd': 1}), patch.object(capture, 'grab_png', return_value=capture.png_frame('own')), patch('uchenik.model_policy.require_model_start'), patch('uchenik.model_policy.status', return_value={'vision_allowed': True}), patch('uchenik.dialogue.openai_complete', side_effect=reply), patch('uchenik.settings.load_public', return_value={'base_url': 'https://provider.invalid/v1', 'model': 'synthetic'}), patch('uchenik.settings.read_key', return_value='synthetic'):
            result = capture.ask_screen(Mock())
        self.assertEqual(result['status'], 'blocked')
        self.assertNotIn('DO_NOT_SHOW', str(result))

    def test_gap_uses_existing_durable_journal(self):
        with patch.object(loopback, '_binding', None), patch.object(loopback, '_segments', []), patch.object(loopback, '_persist_segment') as persist:
            loopback._gap('controlled discontinuity', 1.1234, 2.1234)
            item = loopback.segments()[0]
            persist.assert_called_once_with(item, kind='lesson.audio.gap')
            self.assertEqual(item['start_seconds'], 1.123)
            self.assertNotIn('text', item)
            self.assertNotIn('audio_ref', item)

    def test_gap_storage_failure_is_visible_and_cleanup_does_not_throw(self):
        with patch.object(loopback, '_binding', None), patch.object(loopback, '_segments', []), patch.object(loopback, '_failure', ''), patch.object(loopback, '_persist_segment', side_effect=OSError('no rights')):
            loopback._gap('controlled discontinuity', 1, 2)
            self.assertEqual(len(loopback.segments()), 1)
            self.assertIn('не сохранена', loopback._failure)


if __name__ == '__main__':
    unittest.main()
