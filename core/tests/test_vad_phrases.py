"""Контракты кандидата VAD; границы задаёт fake, качество ASR здесь не доказано."""
from types import SimpleNamespace
from unittest.mock import Mock
import numpy as np
import pytest
from uchenik.voice.audio import VoiceError
from uchenik.voice.worker import VadPhraseTranscriber


class FakeVad:
    def __init__(self, events=(), active=None):
        self.events = list(events)
        self.active = active
        self.reset()

    def reset(self):
        self.received = 0
        self.queue = []
        self.emitted = set()
        self.flushes = 0

    def accept_waveform(self, samples):
        self.received += len(samples)
        for i, (start, end, available) in enumerate(self.events):
            if i not in self.emitted and self.received >= available:
                self.queue.append(SimpleNamespace(start=start, samples=np.zeros(end-start)))
                self.emitted.add(i)

    def empty(self):
        return not self.queue

    @property
    def front(self):
        assert self.queue
        return self.queue[0]

    def pop(self):
        self.queue.pop(0)

    def is_speech_detected(self):
        return self._active_start() is not None

    def _active_start(self):
        if self.active is not None and self.received >= self.active:
            return self.active
        return next((start for i, (start, end, available) in enumerate(self.events)
                     if i not in self.emitted and self.received >= start), None)

    @property
    def current_segment(self):
        return SimpleNamespace(start=self._active_start())

    def flush(self):
        self.flushes += 1
        start = self._active_start()
        if start is not None and self.received > start:
            self.queue.append(SimpleNamespace(start=start, samples=np.zeros(self.received-start)))


def subject(events=(), active=None, **kwargs):
    vad = FakeVad(events, active)
    recognizer = Mock()
    recognizer.create_stream.return_value.result = SimpleNamespace(text='Целая фраза')
    return VadPhraseTranscriber(vad, recognizer, **kwargs), vad, recognizer


def events_seconds(spans):
    return [(round(a * 16000), round(b * 16000), round((b + .16) * 16000)) for a, b in spans]


def test_merge_close_phrases_including_real_pause_without_decode_in_push():
    t, _, decoder = subject(events_seconds([(1, 2), (2.5, 4)]))
    x = np.arange(5 * 16000, dtype=np.float32)
    chunks = t.push(x) + t.finish()
    assert len(chunks) == 1
    p = chunks[0]
    assert (p['start_sample'], p['end_sample']) == (12800, 72000)
    assert p['vad_segments'] == [(16000, 32000), (40000, 64000)]
    np.testing.assert_array_equal(p['samples'], x[12800:72000])
    assert 'context_samples' not in p and 'core_start_sample' not in p
    decoder.decode_stream.assert_not_called()
    assert t.decode(p) == 'Целая фраза'
    supplied = decoder.create_stream.return_value.accept_waveform.call_args.args[1]
    np.testing.assert_array_equal(supplied, p['samples'])


def test_gap_over_700ms_closes_group_at_actual_pause_midpoint():
    t, _, _ = subject(events_seconds([(1, 2), (2.75, 4)]))
    x = np.arange(80000, dtype=np.float32)
    chunks = t.push(x) + t.finish()
    assert [(p['start_sample'], p['end_sample']) for p in chunks] == [(12800, 38000), (40800, 72000)]
    for p in chunks:
        np.testing.assert_array_equal(p['samples'], x[p['start_sample']:p['end_sample']])


def test_long_group_uses_longest_pause_inside_28s_window():
    t, _, _ = subject(events_seconds([(0, 6), (6.2, 12), (12.6, 20), (20.7, 33)]))
    x = np.arange(34 * 16000, dtype=np.float32)
    chunks = t.push(x) + t.finish()
    assert len(chunks) == 2
    assert chunks[0]['cut_kind'] == 'longest_pause'
    assert chunks[0]['end_sample'] == round(20.35 * 16000)
    assert chunks[0]['cut_pause']['duration_samples'] == 11200
    assert chunks[1]['start_sample'] == chunks[0]['end_sample']
    assert max(len(p['samples']) for p in chunks) <= 28 * 16000
    for p in chunks:
        np.testing.assert_array_equal(p['samples'], x[p['start_sample']:p['end_sample']])


def test_long_silence_never_overflows_waiting_for_next_phrase():
    t, _, _ = subject(events_seconds([(1, 2), (70, 71)]))
    chunks = []
    for _ in range(750):
        chunks.extend(t.push(np.ones(1600)))
        assert t.buffered_samples <= 32 * 16000
    chunks.extend(t.finish())
    assert len(chunks) == 2
    assert chunks[0]['cut_pause']['open_silence']
    assert chunks[0]['end_sample'] <= chunks[1]['start_sample']
    assert all(0 < len(p['samples']) <= 28 * 16000 for p in chunks)
    assert [(p['vad_start_sample'], p['vad_end_sample']) for p in chunks] == [(16000, 32000), (70 * 16000, 71 * 16000)]


def test_28s_limit_trims_only_silence_when_speech_itself_fits():
    t, _, _ = subject(events_seconds([(2, 29)]))
    chunks = t.push(np.ones(31 * 16000)) + t.finish()
    assert len(chunks) == 1
    p = chunks[0]
    assert p['cut_kind'] == 'group_end'
    assert p['start_sample'] <= 2 * 16000
    assert p['end_sample'] >= 29 * 16000
    assert len(p['samples']) <= 28 * 16000


def test_right_midpoint_waits_for_actual_next_speech():
    t, _, _ = subject(events_seconds([(0, 1), (3, 4)]))
    assert t.push(np.ones(2 * 16000)) == []
    chunks = t.push(np.ones(2 * 16000)) + t.finish()
    assert chunks[0]['end_sample'] == 2 * 16000
    assert chunks[1]['start_sample'] == round(2.8 * 16000)


def test_continuous_speech_uses_quiet_window_not_single_zero():
    t, _, _ = subject(active=0)
    x = np.ones(31 * 16000, dtype=np.float32)
    x[10 * 16000] = 0
    x[20 * 16000:20 * 16000 + 640] = .001
    chunks = t.push(x) + t.finish()
    assert len(chunks) == 2
    assert chunks[0]['cut_kind'] == 'quiet_speech'
    assert 20 * 16000 <= chunks[0]['end_sample'] <= 20 * 16000 + 640
    assert chunks[1]['start_sample'] == chunks[0]['end_sample']
    np.testing.assert_array_equal(np.concatenate([p['samples'] for p in chunks]), x)
    assert max(len(p['samples']) for p in chunks) <= 28 * 16000


def test_touching_and_tiny_pause_speech_is_merged_not_rejected():
    t, _, _ = subject(events_seconds([(0, 1), (1, 2), (2.05, 3)]))
    chunks = t.push(np.ones(4 * 16000)) + t.finish()
    assert len(chunks) == 1
    assert len(chunks[0]['vad_segments']) == 3


def test_overlapping_vad_speech_is_rejected():
    t, _, decoder = subject(events_seconds([(0, 1), (.9, 2)]))
    with pytest.raises(VoiceError, match='пересекаются'):
        t.push(np.ones(3 * 16000))
    decoder.decode_stream.assert_not_called()


def test_flush_short_tail_once_without_synthetic_asr_samples():
    t, vad, _ = subject(active=0)
    x = np.arange(36800, dtype=np.float32)
    assert t.push(x) == []
    p = t.finish()[0]
    assert (p['start_sample'], p['end_sample']) == (0, 36800)
    np.testing.assert_array_equal(p['samples'], x)
    assert t.finish() == []
    assert vad.flushes == 1
    with pytest.raises(VoiceError):
        t.push(np.ones(1))


def test_vad_always_receives_512_even_for_irregular_packets_and_finish():
    t, vad, _ = subject(active=0)
    original = vad.accept_waveform
    sizes = []
    def accept(x):
        sizes.append(len(x))
        original(x)
    vad.accept_waveform = accept
    x = np.arange(17003, dtype=np.float32)
    for start in range(0, len(x), 273):
        t.push(x[start:start + 273])
    chunks = t.finish()
    assert set(sizes) == {512}
    np.testing.assert_array_equal(chunks[0]['samples'], x)


def test_silence_never_reaches_decoder_and_has_bounded_buffer():
    t, _, decoder = subject()
    for _ in range(200):
        assert t.push(np.zeros(16000)) == []
        assert t.buffered_samples <= 32000
    assert t.finish() == []
    decoder.decode_stream.assert_not_called()


def test_no_mandatory_commit_at_4_8_12_seconds():
    t, _, decoder = subject(active=0)
    for _ in range(130):
        assert t.push(np.ones(1600)) == []
    p = t.finish()[0]
    assert p['end_sample'] == 13 * 16000
    decoder.decode_stream.assert_not_called()


def test_safety_limit_blocks_instead_of_overflow_or_decode():
    t, _, decoder = subject(active=0, max_buffer_samples=32000)
    assert t.push(np.ones(32000)) == []
    with pytest.raises(VoiceError, match='Длинная непрерывная речь'):
        t.push(np.ones(1))
    assert t.buffered_samples <= 32000
    decoder.decode_stream.assert_not_called()


def test_reset_drops_incomplete_speech_without_flush_or_decode():
    t, vad, decoder = subject(active=0)
    t.push(np.full(16003, .25))
    t.reset()
    assert vad.flushes == 0
    t.push(np.full(3200, .5))
    p = t.finish()[0]
    assert p['start_sample'] == 0
    np.testing.assert_array_equal(p['samples'], np.full(3200, .5, dtype=np.float32))
    decoder.decode_stream.assert_not_called()


def test_long_recording_drains_groups_with_bounded_buffer():
    events = events_seconds([(i * 20, i * 20 + 18) for i in range(4)])
    t, _, decoder = subject(events)
    phrases = []
    for _ in range(800):
        phrases.extend(t.push(np.ones(1600)))
        assert t.buffered_samples <= t.max_buffer_samples
    phrases.extend(t.finish())
    assert len(phrases) == 4
    assert [p['vad_start_sample'] for p in phrases] == [e[0] for e in events]
    assert [p['vad_end_sample'] for p in phrases] == [e[1] for e in events]
    decoder.decode_stream.assert_not_called()


def test_decoder_keeps_real_repetitions_digits_latin_and_punctuation_without_timestamps():
    t, _, decoder = subject(active=0)
    t.push(np.ones(32000))
    p = t.finish()[0]
    decoder.create_stream.return_value.result = SimpleNamespace(text='три три 3 Landbook com, всё идеальное.')
    assert t.decode(p) == 'три три 3 Landbook com, всё идеальное.'
    assert not hasattr(VadPhraseTranscriber, '_timed_words')



@pytest.mark.parametrize(('raw', 'expected'), [
    ('АЧтобы делать крутые', 'А Чтобы делать крутые'),
    ('словоСледующее', 'слово Следующее'),
    ('яЁлка', 'я Ёлка'),
    ('БТекст', 'Б Текст'),
    ('тестТестСнова', 'тест Тест Снова'),
    ('РФ СССР МГУ AI NASA', 'РФ СССР МГУ AI NASA'),
    ('АБВ', 'АБВ'),
    ('аА', 'а А'),
    ('Целая фраза 3 Landbook com.', 'Целая фраза 3 Landbook com.'),
])
def test_decoder_separates_case_boundaries_without_dictionary(raw, expected):
    t, _, decoder = subject(active=0)
    p = (t.push(np.ones(16000)) + t.finish())[0]
    decoder.create_stream.return_value.result = SimpleNamespace(text=raw)
    assert t.decode(p) == expected


class TestPhraseReceiver:
    def run_receiver(self, tmp_path, monkeypatch, *, final=True, revoke=False, live=False, discontinuity=False, decode_error=False, default=False):
        import sys
        import threading
        from datetime import datetime, timezone
        from uchenik import loopback, coursebook
        stop, finish, early, saved_event = (threading.Event() for _ in range(4))
        saved, gaps, order = [], [], []
        binding = dict(session_id='test', source_id='source', lesson_id='lesson',
                       context_id='context', native_sha256='native')
        # При live речь закрывается до stop; при final — только через flush.
        t, vad, decoder = subject(events_seconds([(0, 1), (1.8, 2)]) if live else (), active=None if live else 0)
        original_decode = t.decode
        if decode_error:
            decoder.decode_stream.side_effect = RuntimeError('controlled decode failure')
        permission = [True]
        def decode(phrase):
            result = original_decode(phrase)
            if revoke:
                permission[0] = False
            return result
        t.decode = decode
        def receive(api, bound, native, pending, done, errors, offset, requested):
            order.append('audio')
            pending.put((np.full(32000, .25, dtype=np.float32), 0.0, 2.0))
            early.set()
            if live:
                if not saved_event.wait(3):
                    errors.append('no live transcript')
            else:
                pending.put((np.full(3200, .5, dtype=np.float32), 2.0, 2.2, discontinuity))
                pending.put((np.full(1600, .75, dtype=np.float32), 2.2, 2.3))
            if final:
                finish.set()
            stop.set()
            done.set()
        def factory():
            assert early.wait(2)
            order.append('recognizer')
            return t
        def persist(item, **kwargs):
            saved.append(item)
            saved_event.set()
        fake_api = SimpleNamespace(_loopback_api=lambda: {})
        monkeypatch.setitem(sys.modules, 'uchenik.process_loopback_win', fake_api)
        for name, value in dict(_stop=stop, _finish=finish, _ready=threading.Event(),
                                _binding=binding, _started=datetime.now(timezone.utc).isoformat(),
                                _capture_requested=None, _lines=[], _segments=[], _failure='').items():
            monkeypatch.setattr(loopback, name, value)
        monkeypatch.setattr(loopback, '_receive_process', receive)
        monkeypatch.setattr(loopback, 'data_dir', lambda: tmp_path)
        monkeypatch.setattr(loopback, '_selected_process', lambda b: {'pid': 1} if permission[0] else None)
        monkeypatch.setattr(coursebook, 'trusted_session', lambda b: permission[0])
        monkeypatch.setattr(loopback, '_persist_segment', persist)
        monkeypatch.setattr(loopback, '_gap', lambda *args: gaps.append(args))
        if default:
            from pathlib import Path
            from uchenik.voice import worker
            def bundled_factory(models):
                assert models == Path(sys._MEIPASS) / 'models'
                return factory()
            monkeypatch.setattr(sys, 'frozen', True, raising=False)
            monkeypatch.setattr(sys, '_MEIPASS', str(tmp_path / 'bundled'), raising=False)
            monkeypatch.setattr(worker, 'create_vad_phrase_transcriber', bundled_factory)
            loopback._listen()
        else:
            loopback._listen(phrase_factory=factory)
        assert order == ['audio', 'recognizer']
        return t, vad, decoder, saved, gaps, loopback

    @pytest.mark.parametrize('case', ['tail', 'live', 'emergency', 'revoke', 'gap', 'decode_error'])
    def test_default_uses_bundled_vad_path_and_preserves_safety(self, tmp_path, monkeypatch, case):
        options = {'default': True}
        if case == 'live':
            options['live'] = True
        elif case == 'emergency':
            options['final'] = False
        elif case == 'revoke':
            options['revoke'] = True
        elif case == 'gap':
            options['discontinuity'] = True
        elif case == 'decode_error':
            options['decode_error'] = True
        _, vad, decoder, saved, gaps, loopback = self.run_receiver(tmp_path, monkeypatch, **options)
        if case in ('emergency', 'revoke', 'decode_error'):
            assert saved == [] and loopback._lines == []
            assert not list(tmp_path.rglob('*.wav'))
            if case == 'emergency':
                decoder.decode_stream.assert_not_called()
                assert vad.flushes == 0
            else:
                decoder.decode_stream.assert_called_once()
                assert loopback._failure
        else:
            assert loopback._failure == ''
            assert len(saved) == (2 if case == 'live' else 1)
            if case == 'tail':
                assert saved[0]['end_seconds'] == 2.3
                assert not gaps
            if case == 'gap':
                assert saved[0]['start_seconds'] == 2.0
                assert gaps
            assert vad.flushes == 1

    def test_graceful_real_tail_2_3_seconds(self, tmp_path, monkeypatch):
        import wave
        t, vad, decoder, saved, gaps, loopback = self.run_receiver(tmp_path, monkeypatch)
        assert loopback._failure == ''
        assert len(saved) == 1
        assert saved[0]['end_seconds'] - saved[0]['start_seconds'] == 2.3
        supplied = decoder.create_stream.return_value.accept_waveform.call_args.args[1]
        np.testing.assert_array_equal(supplied, np.concatenate([
            np.full(32000, .25), np.full(3200, .5), np.full(1600, .75)]))
        with wave.open(str(next(tmp_path.rglob('*.wav'))), 'rb') as w:
            assert w.getnframes() == 36800
        assert not gaps
        assert vad.flushes == 1

    def test_failed_graceful_decode_records_exact_tail_gap(self, tmp_path, monkeypatch):
        _, vad, decoder, saved, gaps, loopback = self.run_receiver(tmp_path, monkeypatch, decode_error=True)
        decoder.decode_stream.assert_called_once()
        assert vad.flushes == 1
        assert saved == []
        assert loopback._lines == []
        assert not list(tmp_path.rglob('*.wav'))
        assert loopback._failure
        assert gaps == [('Последний неполный фрагмент не распознан при остановке.', 0.0, 2.3)]

    def test_emergency_does_not_decode_or_flush(self, tmp_path, monkeypatch):
        _, vad, decoder, saved, _, _ = self.run_receiver(tmp_path, monkeypatch, final=False)
        decoder.decode_stream.assert_not_called()
        assert vad.flushes == 0
        assert saved == []
        assert not list(tmp_path.rglob('*.wav'))

    def test_permission_revoked_during_decode_prevents_commit(self, tmp_path, monkeypatch):
        _, _, decoder, saved, _, loopback = self.run_receiver(tmp_path, monkeypatch, revoke=True)
        decoder.decode_stream.assert_called_once()
        assert saved == []
        assert loopback._lines == []
        assert not list(tmp_path.rglob('*.wav'))
        assert loopback._failure

    def test_phrase_is_saved_while_lesson_is_running(self, tmp_path, monkeypatch):
        _, _, decoder, saved, gaps, loopback = self.run_receiver(tmp_path, monkeypatch, live=True)
        assert loopback._failure == ''
        assert len(saved) == 2
        assert saved[0]['end_seconds'] == 1.4
        assert saved[1]['start_seconds'] == 1.6
        assert saved[1]['end_seconds'] == 2.0
        assert decoder.decode_stream.call_count == 2
        assert not gaps

    def test_discontinuity_resets_without_decoding_previous_speech(self, tmp_path, monkeypatch):
        _, _, decoder, saved, gaps, loopback = self.run_receiver(tmp_path, monkeypatch, discontinuity=True)
        assert loopback._failure == ''
        assert len(saved) == 1
        assert saved[0]['start_seconds'] == 2.0
        assert saved[0]['end_seconds'] == 2.3
        supplied = decoder.create_stream.return_value.accept_waveform.call_args.args[1]
        np.testing.assert_array_equal(supplied, np.concatenate([np.full(3200, .5), np.full(1600, .75)]))
        assert any('перед пропуском' in gap[0] for gap in gaps)

@pytest.mark.parametrize('samples', [[], [[1]], [float('nan')], [float('inf')]])
def test_reject_invalid_samples(samples):
    t, _, _ = subject()
    with pytest.raises(VoiceError):
        t.push(samples)


def test_invalid_vad_indices_refused_before_decode():
    t, _, decoder = subject([(-1, 100, 512)])
    with pytest.raises(VoiceError, match='интервал'):
        t.push(np.ones(512))
    decoder.decode_stream.assert_not_called()
