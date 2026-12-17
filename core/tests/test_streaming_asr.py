"""Регрессии потока Sherpa и _listen: только синтетические samples и моки."""
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import socket
import sys
import tempfile
import threading
import unittest
import wave
from unittest.mock import patch

import numpy as np
from asr_fake import fake_recognizer
from uchenik import loopback
from uchenik.voice.worker import StreamingTranscriber
from uchenik.voice.audio import VoiceError


class StreamingASRTests(unittest.TestCase):
    def test_one_stream_no_four_second_endpoint_and_finish_once(self):
        recognizer = fake_recognizer('Сформулируйте')
        transcriber = StreamingTranscriber(recognizer)
        for _ in range(45):
            self.assertEqual(transcriber.push(np.ones(1600, dtype=np.float32)), (False, ''))
        self.assertEqual(transcriber.finish(), 'Сформулируйте')
        self.assertEqual(transcriber.finish(), 'Сформулируйте')
        recognizer.create_stream.assert_called_once()
        recognizer.create_stream.return_value.input_finished.assert_called_once()
        recognizer.reset.assert_not_called()
        with self.assertRaises(VoiceError):
            transcriber.push(np.ones(1600, dtype=np.float32))

    def test_endpoint_reset_and_decode_readiness(self):
        recognizer = fake_recognizer(endpoint_samples=3200)
        recognizer.is_ready.side_effect = [True, False, True, False, False]
        transcriber = StreamingTranscriber(recognizer)
        self.assertFalse(transcriber.push(np.zeros(1600, dtype=np.float32))[0])
        self.assertEqual(transcriber.push(np.zeros(1600, dtype=np.float32)), (True, 'Контрольная речь'))
        transcriber.reset()
        self.assertFalse(transcriber.push(np.zeros(1600, dtype=np.float32))[0])
        self.assertEqual(recognizer.decode_stream.call_count, 2)
        recognizer.reset.assert_called_once_with(transcriber.stream)
        recognizer.create_stream.assert_called_once()

    def listen(self, packets, recognizer, *, emergency=False):
        stopped, finish = threading.Event(), threading.Event()
        native = {'hwnd': 1, 'pid': 2, 'created': 3}
        binding = dict(session_id='synthetic', source_id='source', lesson_id='lesson',
                       context_id='context', native_sha256='native')
        saved, gaps, wavs = [], [], []
        def receiver(api, binding, native, pending, done, errors, *args):
            for packet in packets:
                pending.put(packet)
            if not emergency:
                finish.set()
            stopped.set()
            done.set()
        modules = {'uchenik.process_loopback_win': SimpleNamespace(_loopback_api=lambda: {}),
                   'uchenik.voice.worker': SimpleNamespace(_load_recognizer=lambda: recognizer,
                                                          StreamingTranscriber=StreamingTranscriber)}
        with tempfile.TemporaryDirectory() as home, ExitStack() as stack:
            stack.enter_context(patch.dict(sys.modules, modules))
            stack.enter_context(patch.object(socket.socket, 'connect', side_effect=AssertionError('NO_NETWORK')))
            stack.enter_context(patch.multiple(loopback, _stop=stopped, _finish=finish, _ready=threading.Event(),
                _binding=binding, _started=datetime.now(timezone.utc).isoformat(), _capture_requested=None,
                _lines=[], _segments=[], _failure=''))
            stack.enter_context(patch.object(loopback, '_selected_process', return_value=native))
            stack.enter_context(patch.object(loopback, '_receive_process', side_effect=receiver))
            # Тот же синтетический поток на Mac; настоящий capture не запускается.
            stack.enter_context(patch('uchenik.mac_capture.receive_process', side_effect=receiver))
            stack.enter_context(patch.object(loopback, 'data_dir', return_value=Path(home)))
            stack.enter_context(patch('uchenik.coursebook.trusted_session', return_value=True))
            stack.enter_context(patch.object(loopback, '_persist_segment', side_effect=lambda item, **kw: saved.append(item)))
            stack.enter_context(patch.object(loopback, '_gap', side_effect=lambda *args: gaps.append(args)))
            loopback._listen(phrase_factory=None)  # Эти регрессии относятся к StreamingTranscriber.
            for file in sorted(Path(home).rglob('*.wav')):
                with wave.open(str(file)) as audio:
                    wavs.append(audio.getnframes())
        return saved, gaps, wavs

    def test_word_across_four_seconds_and_padding_not_in_wav(self):
        recognizer = fake_recognizer('Сформулируйте', endpoint_samples=72000)
        samples = np.full(73600, .2, dtype=np.float32)
        # Начало не обнуляется после холодного старта распознавателя.
        saved, gaps, wavs = self.listen([(samples, .219, 4.819)], recognizer)
        self.assertEqual([s['text'] for s in saved], ['Сформулируйте', 'Сформулируйте'])
        self.assertEqual(saved[0]['start_seconds'], .219)
        self.assertEqual(saved[0]['end_seconds'], 4.719)
        self.assertEqual(saved[1]['end_seconds'], 4.819)
        self.assertEqual(sorted(wavs), [1600, 72000])
        self.assertEqual(gaps, [])
        recognizer.create_stream.assert_called_once()
        recognizer.create_stream.return_value.input_finished.assert_called_once()

    def test_multiple_endpoints_without_extra_wav_or_gap(self):
        recognizer = fake_recognizer('Целая фраза', endpoint_samples=3200)
        saved, gaps, wavs = self.listen([(np.ones(9600, dtype=np.float32), 0, .6)], recognizer)
        self.assertEqual(len(saved), 3)
        self.assertEqual(wavs, [3200] * 3)
        self.assertEqual(gaps, [])
        self.assertEqual(recognizer.reset.call_count, 3)
        self.assertEqual([(x['start_seconds'], x['end_seconds']) for x in saved], [(0, .2), (.2, .4), (.4, .6)])

    def test_silence_no_segments_no_wavs_no_gaps(self):
        recognizer = fake_recognizer('', endpoint_samples=3200)
        saved, gaps, wavs = self.listen([(np.zeros(9600, dtype=np.float32), 0, .6)], recognizer)
        self.assertEqual((saved, gaps, wavs), ([], [], []))
        self.assertEqual(recognizer.reset.call_count, 3)

    def test_emergency_does_not_feed_or_finish(self):
        recognizer = fake_recognizer()
        saved, gaps, wavs = self.listen([(np.ones(1600, dtype=np.float32), 0, .1)], recognizer, emergency=True)
        self.assertEqual((saved, wavs), ([], []))
        self.assertTrue(gaps)
        recognizer.create_stream.return_value.input_finished.assert_not_called()
        recognizer.create_stream.return_value.accept_waveform.assert_not_called()

    def test_hardware_discontinuity_resets_even_at_contiguous_timestamps(self):
        recognizer = fake_recognizer('Отдельная фраза')
        block = np.ones(1600, dtype=np.float32)
        saved, gaps, wavs = self.listen([(block, 0, .1), (block, .1, .2, True)], recognizer)
        self.assertEqual(len(saved), 2)
        self.assertEqual(wavs, [1600, 1600])
        self.assertEqual(gaps, [])  # Эта отметка уже записана приёмником.
        recognizer.reset.assert_called_once()

    def test_real_time_gap_does_not_glue_words(self):
        recognizer = fake_recognizer('Отдельная фраза')
        block = np.ones(1600, dtype=np.float32)
        saved, gaps, wavs = self.listen([(block, 0, .1), (block, 1, 1.1)], recognizer)
        self.assertEqual(len(saved), 2)
        self.assertEqual(wavs, [1600, 1600])
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0][1:], (.1, 1))
        recognizer.reset.assert_called_once()
