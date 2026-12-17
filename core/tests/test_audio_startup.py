"""Прогрев/старт аудио на fake API, без устройств и скачивания модели."""
import queue
import socket
import sys
import tempfile
import threading
from contextlib import ExitStack
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import numpy as np
from uchenik import loopback
from uchenik.voice import worker


class AudioStartupTests(TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.stack.enter_context(patch.object(socket.socket, 'connect', side_effect=AssertionError('NETWORK_FORBIDDEN')))

    def tearDown(self):
        self.stack.close()

    def test_recognizer_cached_concurrent_load_and_failure_is_retryable(self):
        with patch.object(worker, '_recognizer', None), patch.object(worker, '_create_recognizer', return_value=object()) as create:
            found = []
            threads = [threading.Thread(target=lambda: found.append(worker._load_recognizer())) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(2)
            self.assertEqual(len(found), 8)
            self.assertTrue(all(value is found[0] for value in found))
            create.assert_called_once()
        with patch.object(worker, '_recognizer', None), patch.object(worker, '_create_recognizer', side_effect=[ValueError('cold failure'), object()]) as create:
            with self.assertRaises(ValueError):
                worker._load_recognizer()
            self.assertIsNotNone(worker._load_recognizer())
            self.assertEqual(create.call_count, 2)

    def test_background_warmup_local_only_and_does_not_download(self):
        for ready in (False, True):
            with patch.object(worker, '_recognizer', None), patch.object(worker, '_warmup_thread', None), \
                 patch('uchenik.voice.model.model_ready', return_value=ready), \
                 patch.object(worker, '_create_recognizer', return_value=object()) as create, \
                 patch.object(worker, 'ensure_model', side_effect=AssertionError('DOWNLOAD_FORBIDDEN')):
                worker.warmup_recognizer()
                worker._warmup_thread.join(2)
                if ready:
                    create.assert_called_once_with(local_only=True)
                else:
                    create.assert_not_called()

    def test_separate_stream_per_fragment(self):
        recognizer = Mock()
        recognizer.is_ready.return_value = False
        recognizer.get_result.return_value = 'Пример'
        with patch.object(worker, '_recognizer', recognizer):
            for _ in range(2):
                worker.recognize_samples(np.zeros(1600), 16000)
        self.assertEqual(recognizer.create_stream.call_count, 2)

    def test_startup_gap_includes_activation_but_preserves_resume_clock(self):
        for delay in (0.2, 1.2):
            now = [0.0]
            stopped, finish = threading.Event(), threading.Event()
            reads = []
            def read(cap):
                reads.append(True)
                if len(reads) == 1:
                    return [(np.ones(1600), False)]
                stopped.set()
                return []
            def activate(pid):
                now[0] = delay
                return Mock(), object()
            api = {'com_init': Mock(), 'com_uninit': Mock(), 'open': activate, 'read': read}
            pending, done, errors = queue.Queue(), threading.Event(), []
            with patch.multiple(loopback, _stop=stopped, _finish=finish, _ready=threading.Event()), \
                 patch.object(loopback.time, 'monotonic', side_effect=lambda: now[0]), \
                 patch.object(loopback, '_selected_process', return_value={'pid': 2}), patch.object(loopback, '_gap') as gap:
                loopback._receive_process(api, {}, {'pid': 2}, pending, done, errors, 30.0, 0.0)
            self.assertEqual(errors, [])
            self.assertTrue(done.is_set())
            samples, first, last = pending.get_nowait()
            self.assertEqual(len(samples), 1600)
            self.assertGreaterEqual(first, 30.0)
            if delay > .5:
                gap.assert_called_once()
                self.assertEqual(gap.call_args.args[1], 30.0)
                self.assertAlmostEqual(gap.call_args.args[2], 31.1)
            else:
                gap.assert_not_called()

    def test_missing_first_packet_records_gap_and_releases_com_in_receiver(self):
        for elapsed in (0.4, 1.2):
            stop = threading.Event()
            def read(cap):
                stop.set()
                return []
            api = {'com_init': Mock(), 'com_uninit': Mock(),
                   'open': Mock(return_value=(Mock(), object())), 'read': read}
            done, errors = threading.Event(), []
            with patch.multiple(loopback, _stop=stop, _finish=threading.Event(), _ready=threading.Event()), \
                 patch.object(loopback.time, 'monotonic', return_value=elapsed), \
                 patch.object(loopback, '_selected_process', return_value={'pid': 2}), patch.object(loopback, '_gap') as gap:
                loopback._receive_process(api, {}, {'pid': 2}, queue.Queue(), done, errors, 30.0, 0.0)
            self.assertEqual(errors, [])
            self.assertTrue(done.is_set())
            api['com_init'].assert_called_once()
            api['com_uninit'].assert_called_once()
            if elapsed > .5:
                gap.assert_called_once_with('Аудиофреймы не поступили после запроса захвата.', 30.0, 31.2)
            else:
                gap.assert_not_called()

    def test_pending_queue_overflow_is_a_gap(self):
        stop = threading.Event()
        reads = []
        def read(cap):
            reads.append(1)
            if len(reads) == 1:
                return [(np.ones(1600), False), (np.ones(1600), False)]
            stop.set()
            return []
        api = {'com_init': Mock(), 'com_uninit': Mock(), 'open': Mock(return_value=(Mock(), object())), 'read': read}
        with patch.multiple(loopback, _stop=stop, _finish=threading.Event(), _ready=threading.Event()), \
             patch.object(loopback, '_selected_process', return_value={'pid': 2}), patch.object(loopback, '_gap') as gap:
            loopback._receive_process(api, {}, {'pid': 2}, queue.Queue(maxsize=1), threading.Event(), [], 0)
        self.assertEqual(gap.call_count, 1)
        self.assertIn('не успевает', gap.call_args.args[0])

    def test_receiver_captures_before_cold_recognizer_ready(self):
        first_audio, stop, finish = threading.Event(), threading.Event(), threading.Event()
        captured, saved, order = [], [], []
        binding = {'session_id': 'test', 'context_id': 'test', 'source_id': 'test', 'lesson_id': 'test', 'native_sha256': 'test'}
        reads = []
        def read(cap):
            reads.append(True)
            if len(reads) == 1:
                first_audio.set()
                order.append('audio')
                return [(np.full(1600, .25), False)]
            return []
        def load():
            self.assertTrue(first_audio.wait(2), 'Receiver обязан стартовать до recognizer')
            order.append('recognizer')
            finish.set()
            stop.set()
            return recognizer
        def recognize(samples, rate, **kwargs):
            captured.append(samples.copy())
            return 'Первые слова'
        from asr_fake import fake_recognizer
        recognizer = fake_recognizer(recognize=recognize)
        api = {'com_init': Mock(), 'com_uninit': Mock(), 'open': Mock(return_value=(Mock(), object())), 'read': read}
        fake = {'uchenik.process_loopback_win': SimpleNamespace(_loopback_api=lambda: api),
                'uchenik.voice.worker': SimpleNamespace(_load_recognizer=load, StreamingTranscriber=worker.StreamingTranscriber)}
        with tempfile.TemporaryDirectory() as folder, patch.dict(sys.modules, fake), \
             patch.multiple(loopback, _stop=stop, _finish=finish, _ready=threading.Event(), _binding=binding,
                _capture_requested=None, _started=datetime.now(timezone.utc).isoformat(), _lines=[], _segments=[], _failure=''), \
             patch.object(loopback, 'data_dir', return_value=Path(folder)), \
             patch.object(loopback, '_selected_process', return_value={'pid': 2}), \
             patch('uchenik.coursebook.trusted_session', return_value=True), \
             patch.object(loopback, '_persist_segment', side_effect=lambda item, **kwargs: saved.append(item)), \
             patch.object(loopback, '_gap') as gap:
            loopback._listen(phrase_factory=None)  # Здесь явно проверяется прежний streaming fake.
            self.assertEqual(loopback._failure, '')
        self.assertEqual(order, ['audio', 'recognizer'])
        self.assertEqual(len(captured), 1)
        np.testing.assert_array_equal(captured[0], np.full(1600, .25))
        self.assertEqual(saved[0]['text'], 'Первые слова')
        gap.assert_not_called()

    def test_resume_does_not_reset_lesson_epoch_or_saved_audio(self):
        binding = {'system_audio_consent': True}
        epoch = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
        thread = Mock()
        thread.is_alive.return_value = False
        with patch.multiple(loopback, _thread=None, _binding=binding, _started=epoch, _lines=['Ранее'],
                _segments=[{'text': 'Ранее'}], _capture_requested=None), \
             patch.object(loopback, 'sound_status', return_value={'source': 'wasapi-process-loopback'}), \
             patch('uchenik.coursebook.trusted_session', return_value=True), \
             patch('uchenik.voice.model.model_ready', return_value=True), \
             patch.object(loopback.threading, 'Thread', return_value=thread):
            loopback.start_listen(binding=binding)
            self.assertEqual(loopback._started, epoch)
            self.assertEqual(loopback._lines, ['Ранее'])
            self.assertGreater(loopback._capture_requested[1], 29)
