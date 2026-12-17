"""Остановка аудиопотока на fake worker: без аудиоустройств и ASR."""
from __future__ import annotations

import threading
import unittest
from unittest.mock import patch

from uchenik import loopback, capture
from uchenik.voice import speak


class LoopbackStopTests(unittest.TestCase):
    def setUp(self):
        self.release = threading.Event()
        self.worker = threading.Thread(target=lambda: self.release.wait(2))

    def tearDown(self):
        self.release.set()
        if self.worker.ident:
            self.worker.join(2)

    def test_timeout_is_not_final_and_repeat_waits(self):
        self.worker.start()
        with patch.object(loopback, '_thread', self.worker):
            result = loopback.stop_capture(timeout=0.01)
            self.assertFalse(result['stopped'])
            self.assertEqual(result['status'], 'stopping')
            self.release.set()
            self.assertTrue(loopback.stop_capture(timeout=1)['stopped'])
            self.assertTrue(loopback.stop_capture(timeout=1)['stopped'])

    def test_unfinished_audio_does_not_return_final_transcript(self):
        with patch.object(loopback, 'stop_capture', return_value={'stopped': False, 'status': 'stopping'}):
            with self.assertRaises(OSError):
                loopback.stop_listen()

    def test_webinar_does_not_write_partial_as_complete(self):
        from uchenik import program
        with patch.object(loopback, 'stop_capture', return_value={'stopped': False, 'status': 'stopping'}), \
             patch.object(program, 'add_document', side_effect=AssertionError('no completed note')):
            result = program.finish_webinar(None, '')
        self.assertFalse(result['saved'])
        self.assertEqual(result['status'], 'stopping')

    def test_media_requires_audio_ack_as_well(self):
        with patch.object(capture, 'stop_recording', return_value={'status': 'completed', 'running': False}), \
             patch.object(speak, 'stop', return_value={'stopped': True}), \
             patch.object(loopback, 'stop_capture', return_value={'stopped': False}):
            self.assertEqual(capture.stop_media()['status'], 'stopping')

    def test_mcp_cannot_start_system_audio_even_with_forged_consent(self):
        from uchenik.mcp_http import handle
        import json
        with patch.object(loopback, 'start_listen', side_effect=AssertionError('MCP must not open audio')) as start:
            for arguments in ({}, {'system_audio_consent': True, 'role': 'human', 'profile': {'role': 'human'}}):
                result = handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                                 'params': {'name': 'uchenik_webinar_start', 'arguments': arguments}})['result']
                self.assertTrue(result['isError'])
                body = json.loads(result['content'][0]['text'])
                self.assertEqual(body['error'], 'PERMISSION_REQUIRED')
            start.assert_not_called()

    def test_seeing_indicator_requires_a_committed_active_frame(self):
        active = {'running': True, 'cursor': 2}
        with patch.object(capture, 'status', return_value=active):
            self.assertTrue(loopback.sound_status()['see'])
        for state in ({'running':False,'cursor':2}, {'running':True,'cursor':0},
                      *[{**active, flag:True} for flag in ('paused','pausing','stopping','blocked')]):
            with self.subTest(state=state), patch.object(capture, 'status', return_value=state):
                self.assertFalse(loopback.sound_status()['see'])

    def test_receive_batches_small_packets_without_overflow_or_sample_loss(self):
        import queue
        import numpy as np
        from unittest.mock import Mock
        stopped = threading.Event()
        reads = []
        native = {'hwnd': 1, 'pid': 2, 'created': 3}
        client = Mock()
        def read(cap):
            if len(reads) == 40:
                stopped.set()
                return []
            reads.append(True)
            return [(np.full(160, .25, dtype=np.float32), False) for _ in range(10)]
        api = {'com_init': Mock(), 'com_uninit': Mock(),
               'open': Mock(return_value=(client, object())), 'read': read}
        pending, done, errors = queue.Queue(maxsize=64), threading.Event(), []
        with patch.object(loopback, '_stop', stopped), patch.object(loopback, '_finish', threading.Event()), patch.object(loopback, '_ready', threading.Event()), \
             patch.object(loopback, '_selected_process', return_value=native), patch.object(loopback, '_gap') as gaps:
            loopback._receive_process(api, {}, native, pending, done, errors, 0)
        self.assertTrue(done.is_set())
        self.assertEqual(errors, [])
        self.assertEqual(pending.qsize(), 40)
        batches = [pending.get_nowait() for _ in range(pending.qsize())]
        samples = np.concatenate([item[0] for item in batches])
        self.assertEqual(len(samples), 64000)
        self.assertTrue(np.all(samples == .25))
        self.assertTrue(all(len(item[0]) == 1600 for item in batches))
        gaps.assert_not_called()
        client.Stop.assert_called_once()
        api['com_uninit'].assert_called_once()

    def test_receive_enqueues_short_tail_at_scheduled_end(self):
        import queue
        import numpy as np
        from unittest.mock import Mock
        native = {'hwnd': 1, 'pid': 2, 'created': 3}
        stopped = threading.Event()
        client = Mock()
        reads = []
        def read(cap):
            reads.append(True)
            return [(np.zeros(800, dtype=np.float32), False)] if len(reads) == 1 else []
        api = {'com_init': Mock(), 'com_uninit': Mock(),
               'open': Mock(return_value=(client, object())), 'read': read}
        pending, done, errors = queue.Queue(), threading.Event(), []
        with patch.object(loopback, '_stop', stopped), patch.object(loopback, '_finish', threading.Event()), patch.object(loopback, '_ready', threading.Event()), \
             patch.object(loopback, '_selected_process', return_value=native), patch.object(loopback, '_gap') as gaps, \
             patch('uchenik.webinar_plan.capture_deadline_reached', side_effect=[False, True]):
            loopback._receive_process(api, {'schedule_id':'controlled'}, native, pending, done, errors, 0)
        self.assertEqual(errors, [])
        self.assertEqual(len(reads), 2)
        self.assertEqual(len(pending.get_nowait()[0]), 800)
        gaps.assert_not_called()
        self.assertTrue(done.is_set())
        client.Stop.assert_called_once()

    def test_normal_stop_and_pause_finalize_with_long_timeout(self):
        with patch.object(loopback, 'stop_capture', return_value={'stopped': True}) as stop:
            loopback.pause_listen()
            stop.assert_called_once_with(timeout=30.0, finalize=True)
            stop.reset_mock()
            loopback.stop_listen()
            stop.assert_called_once_with(timeout=30.0, finalize=True)

    def test_media_distinguishes_normal_and_emergency_stop(self):
        for finalize in (False, True):
            with self.subTest(finalize=finalize), \
                 patch.object(capture, 'stop_recording', return_value={'status': 'completed', 'running': False}), \
                 patch.object(speak, 'stop', return_value={'stopped': True}), \
                 patch.object(loopback, 'stop_capture', return_value={'stopped': True}) as stop:
                result = capture.stop_media(finalize=True) if finalize else capture.stop_media()
                self.assertEqual(result['status'], 'completed')
                stop.assert_called_once_with(timeout=30.0 if finalize else 2.0, finalize=finalize)

    def test_graceful_stop_does_not_upgrade_emergency_stop(self):
        stopped, finish = threading.Event(), threading.Event()
        with patch.object(loopback, '_stop', stopped), patch.object(loopback, '_finish', finish), \
             patch.object(loopback, '_thread', None):
            loopback.stop_capture()
            loopback.stop_capture(timeout=30.0, finalize=True)
            self.assertFalse(finish.is_set())

    def _check_audio_tail(self, finalize):
        import hashlib
        import sys
        import tempfile
        import wave
        from contextlib import ExitStack
        from datetime import datetime, timezone
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import Mock
        import numpy as np

        stopped, finish, reading = threading.Event(), threading.Event(), threading.Event()
        native = {'hwnd': 1, 'pid': 2, 'created': 3}
        binding = {'session_id': 'test-session', 'source_id': 'test-source',
                   'lesson_id': 'test-lesson', 'context_id': 'test-context', 'native_sha256': 'test-hash'}
        reads, order, recognized, persisted = [], [], [], []
        client = Mock()
        client.Stop.side_effect = lambda: order.append('stop')

        def read(cap):
            reads.append(True)
            order.append('read')
            if len(reads) == 1:
                return [(np.full(32000, .25, dtype=np.float32), False)]
            if len(reads) == 2:
                reading.set()
                if not stopped.wait(3):
                    raise OSError('Тест не получил stop')
                return [(np.full(3200, .5, dtype=np.float32), False)]
            if len(reads) == 3:
                return [(np.full(1600, .75, dtype=np.float32), False)]
            raise AssertionError('Лишнее финальное чтение')

        def recognize(samples, rate, **kwargs):
            recognized.append(samples.copy())
            self.assertEqual(rate, 16000)
            return 'Последние слова занятия'

        api = {'com_init': Mock(), 'com_uninit': Mock(),
               'open': Mock(return_value=(client, object())), 'read': read}
        from asr_fake import fake_recognizer
        from uchenik.voice.worker import StreamingTranscriber
        recognizer = fake_recognizer(recognize=recognize)
        fake_modules = {
            'uchenik.process_loopback_win': SimpleNamespace(_loopback_api=lambda: api),
            'uchenik.voice.worker': SimpleNamespace(_load_recognizer=lambda: recognizer,
                                                   StreamingTranscriber=StreamingTranscriber),
        }
        worker = threading.Thread(target=loopback._listen, kwargs={'phrase_factory': None})
        with tempfile.TemporaryDirectory(prefix='uchenik-audio-tail-') as home, ExitStack() as stack:
            stack.enter_context(patch.dict(sys.modules, fake_modules))
            stack.enter_context(patch.multiple(loopback, _stop=stopped, _finish=finish,
                _ready=threading.Event(), _thread=worker, _binding=binding,
                _started=datetime.now(timezone.utc).isoformat(), _capture_requested=None,
                _lines=[], _segments=[], _failure=''))
            stack.enter_context(patch.object(loopback, 'data_dir', return_value=Path(home)))
            stack.enter_context(patch.object(loopback, '_selected_process', return_value=native))
            stack.enter_context(patch('uchenik.coursebook.trusted_session', return_value=True))
            stack.enter_context(patch.object(loopback, '_persist_segment',
                side_effect=lambda item, **kwargs: persisted.append(dict(item))))
            gaps = stack.enter_context(patch.object(loopback, '_gap'))
            try:
                worker.start()
                self.assertTrue(reading.wait(3))
                result = loopback.stop_capture(timeout=3.0, finalize=finalize)
                self.assertTrue(result['stopped'])
                files = list(Path(home).rglob('*.wav'))
                if finalize:
                    gaps.assert_not_called()
                    self.assertEqual(len(recognized), 1)
                    expected = np.concatenate([np.full(32000, .25), np.full(3200, .5), np.full(1600, .75)])
                    np.testing.assert_array_equal(recognized[0], expected)
                    self.assertEqual(len(persisted), 1)
                    segment = persisted[0]
                    self.assertAlmostEqual(segment['end_seconds'] - segment['start_seconds'], 2.3, places=3)
                    self.assertEqual(loopback._lines, ['Последние слова занятия'])
                    self.assertEqual(len(files), 1)
                    self.assertEqual(Path(home) / segment['audio_ref']['file'], files[0])
                    self.assertEqual(hashlib.sha256(files[0].read_bytes()).hexdigest(), segment['audio_ref']['sha256'])
                    with wave.open(str(files[0]), 'rb') as audio:
                        self.assertEqual(audio.getnframes(), 36800)
                        self.assertEqual(audio.getframerate(), 16000)
                    self.assertEqual(order, ['read', 'read', 'read', 'stop'])
                else:
                    self.assertEqual(recognized, [])
                    self.assertEqual(persisted, [])
                    self.assertEqual(files, [])
                    self.assertEqual(loopback._lines, [])
                    self.assertEqual(order, ['read', 'read', 'stop'])
                client.Stop.assert_called_once()
                api['com_uninit'].assert_called_once()
            finally:
                stopped.set()
                worker.join(3)

    def test_normal_stop_preserves_and_recognizes_2_3_seconds(self):
        self._check_audio_tail(finalize=True)

    def test_emergency_stop_does_not_save_or_recognize_tail(self):
        self._check_audio_tail(finalize=False)

    def test_direct_mcp_helper_also_denies_system_audio(self):
        from uchenik.mcp_tools import вебинар_начать
        from uchenik.kb.errors import KbError
        with patch.object(loopback, 'start_listen', side_effect=AssertionError('must not open')) as start:
            with self.assertRaises(KbError):
                вебинар_начать()
            start.assert_not_called()

