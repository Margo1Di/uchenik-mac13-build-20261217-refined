"""Synthetic media only. Запускать через ../safe_pytest.py; ASR/модели — mocks."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import uuid
import wave

import av
import numpy as np
import pytest

from uchenik import coursebook, grants, video_learning as video
from uchenik.store import connect


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    monkeypatch.setenv('UCHENIK_HOME', str(home))
    db = connect()
    origin = 'https://local.invalid/downloaded/' + str(uuid.uuid4())
    source = coursebook.create_source(db, {'type': 'file', 'origin': origin, 'title': 'Synthetic lesson'},
                                    str(uuid.uuid4()), 'human')['data']['id']
    effects = ['read', 'retain', 'infer', 'derived', 'external_model']
    right = coursebook.grant_rights(db, {'source_scope': {'origin': origin}, 'effects': effects,
        'purpose': 'synthetic test', 'evidence_refs': ['synthetic-owner']}, str(uuid.uuid4()), 'human')['data']['id']
    yield SimpleNamespace(db=db, home=home, tmp=tmp_path, source=source, rights=right, origin=origin)
    db.close()


def wav(path, seconds=2):
    samples = (np.sin(np.arange(16000 * seconds) * 0.12) * 1000).astype('<i2')
    with wave.open(str(path), 'wb') as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16000)
        output.writeframes(samples.tobytes())
    return path


def movie(path, *, audio=True, seconds=2):
    with av.open(str(path), 'w', format='matroska') as out:
        stream = out.add_stream('mpeg4', rate=10)
        stream.width, stream.height, stream.pix_fmt = 64, 48, 'yuv420p'
        sound = out.add_stream('pcm_s16le', rate=16000) if audio else None
        if sound:
            sound.layout = 'mono'
        from fractions import Fraction
        for index in range(seconds * 10):
            frame = av.VideoFrame.from_ndarray(np.full((48, 64, 3), index, dtype=np.uint8), format='rgb24')
            frame.pts = index
            frame.time_base = Fraction(1, 10)
            for packet in stream.encode(frame):
                out.mux(packet)
            if sound:
                frame = av.AudioFrame.from_ndarray(np.zeros((1, 1600), dtype=np.int16), format='s16', layout='mono')
                frame.sample_rate = 16000
                frame.pts = index * 1600
                frame.time_base = Fraction(1, 16000)
                for packet in sound.encode(frame):
                    out.mux(packet)
        for packet in stream.encode(None):
            out.mux(packet)
        if sound:
            for packet in sound.encode(None):
                out.mux(packet)
    return path


def register(env, path=None, **kwargs):
    path = path or wav(env.tmp / ('synthetic-' + str(uuid.uuid4()) + '.wav'))
    grant = grants.grant_video_file(str(path))
    assert grant['status'] == 'selected', grant
    return video.register(env.db, grant['grant'], env.source, **kwargs)


def revoke(env):
    coursebook.revoke_rights(env.db, env.rights, {'expected_version': 1}, str(uuid.uuid4()), 'human')


def fake_asr(path):
    with wave.open(str(path), 'rb') as inp:
        assert inp.getframerate() == 16000
        assert inp.getnchannels() == 1
        assert inp.getnframes() <= 30 * 16000
    return 'синтетическая речь'


def process(env, record=None, **kwargs):
    record = record or register(env)
    assert record['status'] == 'registered', record
    with patch.object(video, '_transcribe', side_effect=fake_asr):
        return video.process(env.db, record['job_id'], **kwargs)


def test_opaque_native_selection_is_not_registration_or_learning(env):
    selected = grants.grant_video_file(str(wav(env.tmp / 'synthetic.wav')))
    assert selected['status'] == 'selected'
    assert selected['title'] == 'synthetic.wav' and selected['bytes'] > 64000
    assert len(selected['grant']) == 43 and '/' not in selected['grant']
    assert str(env.tmp) not in str(selected)
    assert selected['learned'] is False and selected['model_called'] is False
    assert not env.db.execute('SELECT 1 FROM documents').fetchone()


def test_register_streaming_sha_exact_read_only_source(env):
    path = wav(env.tmp / 'synthetic.wav')
    before = path.read_bytes()
    result = register(env, path)
    assert result['status'] == 'registered', result
    assert result['sha256'] == hashlib.sha256(before).hexdigest()
    assert (env.home / 'downloaded-video' / result['job_id'] / 'media.bin').read_bytes() == before
    assert path.read_bytes() == before
    assert result['learned'] is False
    assert video.status(env.db, result['job_id'])['status'] == 'registered'
    assert not env.db.execute('SELECT 1 FROM documents').fetchone()


def test_grant_is_one_shot_and_cannot_be_replaced_with_raw_path(env):
    selected = grants.grant_video_file(str(wav(env.tmp / 'synthetic.wav')))
    assert video.register(env.db, selected['grant'], env.source)['status'] == 'registered'
    for token in (selected['grant'], str(env.tmp / 'synthetic.wav'), str(uuid.uuid4()), 'x' * 43):
        assert video.register(env.db, token, env.source)['status'] == 'error'


def test_changed_source_rejected_after_selection(env):
    path = wav(env.tmp / 'synthetic.wav')
    grant = grants.grant_video_file(str(path))
    with path.open('ab') as out:
        out.write(b'changed')
    result = video.register(env.db, grant['grant'], env.source)
    assert result['error'] == 'VIDEO_SOURCE_CHANGED'


def test_replaced_source_same_size_rejected(env):
    path = wav(env.tmp / 'synthetic.wav')
    grant = grants.grant_video_file(str(path))
    original = path.stat()
    other = wav(env.tmp / 'other.wav')
    os.replace(other, path)
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert video.register(env.db, grant['grant'], env.source)['error'] == 'VIDEO_SOURCE_CHANGED'


@pytest.mark.parametrize('raw', ['relative.mp4', '//server/share/file.mp4', '../file.mp4'])
def test_nonlocal_or_relative_selection_forbidden(env, raw):
    assert grants.grant_video_file(raw)['status'] == 'error'


def test_reparse_attributes_rejected_without_resolving(env):
    path = wav(env.tmp / 'synthetic.wav')
    original = Path.lstat
    def lstat(node, *args, **kwargs):
        info = original(node, *args, **kwargs)
        if node == path.parent:
            return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400)
        return info
    with patch.object(Path, 'lstat', lstat):
        assert grants.grant_video_file(str(path))['status'] == 'error'


def test_grant_expiry_and_home_binding(env, monkeypatch):
    path = wav(env.tmp / 'synthetic.wav')
    selected = grants.grant_video_file(str(path))
    with patch.object(grants.time, 'monotonic', return_value=10**15):
        assert video.register(env.db, selected['grant'], env.source)['error'] == 'VIDEO_GRANT_REQUIRED'
    selected = grants.grant_video_file(str(path))
    monkeypatch.setenv('UCHENIK_HOME', str(env.tmp / 'other-home'))
    assert video.register(env.db, selected['grant'], env.source)['error'] == 'VIDEO_GRANT_REQUIRED'


@pytest.mark.skipif(os.name != 'nt', reason='Windows handle sharing')
def test_windows_open_handle_blocks_write_and_replacement(env):
    path = wav(env.tmp / 'synthetic.wav')
    other = wav(env.tmp / 'other.wav')
    with grants._open_video_file(path):
        with pytest.raises(OSError):
            path.open('wb')
        with pytest.raises(OSError):
            os.replace(other, path)


def test_size_limit_before_copy(env):
    result = register(env, limits=video.Limits(max_bytes=10))
    assert result['error'] == 'VIDEO_SIZE_LIMIT'
    assert not (env.home / 'downloaded-video').exists()


def test_free_space_before_copy(env):
    with patch.object(video.shutil, 'disk_usage', return_value=SimpleNamespace(free=1)):
        result = register(env)
    assert result['error'] == 'VIDEO_DISK_SPACE'
    assert not env.db.execute("SELECT 1 FROM schema_events WHERE kind='video.registered'").fetchone()


def test_space_checked_during_copy_and_failure_is_not_registration(env):
    with patch.object(video.shutil, 'disk_usage', side_effect=[SimpleNamespace(free=10**10), SimpleNamespace(free=0)]):
        result = register(env)
    assert result['error'] == 'VIDEO_DISK_SPACE'
    assert video.status(env.db, result['job_id'])['status'] == 'error'


def test_copy_cancel_after_progress_keeps_source_and_no_registration(env):
    path = wav(env.tmp / 'synthetic.wav')
    cancel = __import__('threading').Event()
    result = register(env, path, cancel=cancel, progress=lambda _: cancel.set())
    assert result['status'] == 'cancelled'
    assert path.is_file()
    assert not env.db.execute("SELECT 1 FROM schema_events WHERE kind='video.registered'").fetchone()


def test_copy_rights_revoked_by_progress_blocks_registration(env):
    result = register(env, progress=lambda _: revoke(env))
    assert result['error'] == 'VIDEO_SOURCE_FORBIDDEN'
    assert video.status(env.db, result['job_id'])['status'] == 'blocked'


@pytest.mark.parametrize('effects', [[], ['read'], ['retain']])
def test_storage_requires_both_read_and_retain(env, effects):
    env.db.execute('UPDATE learning_rights SET effects_json=? WHERE id=?', (__import__('json').dumps(effects), env.rights))
    env.db.commit()
    assert register(env)['status'] == 'error'


def test_source_scoped_rights_fail_closed_in_existing_knowledge_gate(env):
    env.db.execute('UPDATE learning_rights SET scope_json=? WHERE id=?',
        (__import__('json').dumps({'origin': env.origin, 'source_ids': [env.source]}), env.rights))
    env.db.commit()
    assert register(env)['error'] == 'VIDEO_KNOWLEDGE_SCOPE_UNSUPPORTED'


def test_real_pyav_wav_decode_mock_sherpa_has_timeline_and_document(env):
    record = register(env)
    observed = []
    result = process(env, record, progress=observed.append)
    assert result['status'] == 'partial', result
    assert result['demux_eof'] is True
    assert result['model_called'] is False and result['learned'] is False
    assert result['segments'][0]['start_seconds'] == pytest.approx(0)
    assert result['segments'][-1]['end_seconds'] == pytest.approx(2)
    assert result['source_sha256'] == record['sha256']
    assert result['document_id']
    document = env.db.execute('SELECT * FROM documents WHERE id=?', (result['document_id'],)).fetchone()
    assert record['sha256'] in document['body']
    assert document['source'] == record['source']
    assert coursebook.document_allowed(env.db, document['id'])
    assert observed[-1]['percent'] is None and observed[-1]['coverage_complete'] is False


def test_real_pyav_mkv_audio_video_frames_and_chunk_bounds(env):
    record = register(env, movie(env.tmp / 'synthetic.mkv'), limits=video.Limits(chunk_seconds=1, frame_interval=1))
    result = process(env, record)
    assert result['status'] == 'partial', result
    assert result['demux_eof'] is True
    assert len(result['segments']) == 2
    assert len(result['frames']) == 2
    assert result['frames'][1]['seconds'] == pytest.approx(1)
    assert result['video_understood'] is False
    assert result['segments'][1]['start_seconds'] == pytest.approx(1)


def test_video_only_does_not_invoke_sherpa_or_claim_learning(env):
    record = register(env, movie(env.tmp / 'silent.mkv', audio=False))
    with patch.object(video, '_transcribe', side_effect=AssertionError('NO_AUDIO')) as asr:
        result = video.process(env.db, record['job_id'])
    assert result['status'] == 'partial', result
    assert result['frames'] and not result['segments'] and result['document_id'] is None
    assert result['learned'] is False
    asr.assert_not_called()


def test_tampered_copy_never_opens_pyav(env):
    record = register(env)
    path = env.home / 'downloaded-video' / record['job_id'] / 'media.bin'
    body = bytearray(path.read_bytes())
    body[-1] ^= 1
    path.write_bytes(body)
    with patch.object(video, '_open_media') as decoder:
        result = video.process(env.db, record['job_id'])
    assert result['error'] == 'VIDEO_COPY_CHANGED'
    decoder.assert_not_called()


def test_invalid_media_is_error_and_no_retry(env):
    path = env.tmp / 'synthetic.mp4'
    path.write_bytes(b'not a movie')
    record = register(env, path)
    result = video.process(env.db, record['job_id'])
    assert result['status'] == 'error'
    assert video.process(env.db, record['job_id'])['error'] == 'VIDEO_ALREADY_ATTEMPTED'


def test_duration_limit_partial_not_complete(env):
    record = register(env, limits=video.Limits(max_seconds=1, chunk_seconds=1))
    result = process(env, record)
    assert result['status'] == 'partial', result
    assert result['error'] == 'VIDEO_DURATION_LIMIT'
    assert result['segments'][-1]['end_seconds'] <= 1
    assert result['coverage_complete'] is False


def test_packet_limit_honest_error(env):
    record = register(env, limits=video.Limits(max_packets=1))
    result = process(env, record)
    assert result['status'] in {'error', 'partial'}
    assert result['error'] == 'VIDEO_PACKET_LIMIT'
    assert not result['coverage_complete']


def test_cancel_after_committed_chunk_preserves_partial_not_unheard_tail(env):
    cancel = __import__('threading').Event()
    record = register(env, limits=video.Limits(chunk_seconds=1))
    result = process(env, record, cancel=cancel, progress=lambda _: cancel.set())
    assert result['status'] == 'cancelled', result
    assert len(result['segments']) == 1
    assert result['document_id']
    assert result['segments'][-1]['end_seconds'] == pytest.approx(1)


def test_asr_failure_after_first_chunk_retains_true_partial(env):
    record = register(env, limits=video.Limits(chunk_seconds=1))
    with patch.object(video, '_transcribe', side_effect=['первая часть', RuntimeError('private/path/error')]):
        result = video.process(env.db, record['job_id'])
    assert result['status'] == 'partial'
    assert result['error'] == 'VIDEO_PROCESSING_FAILED'
    assert len(result['segments']) == 1 and result['document_id']
    assert 'private' not in str(result)


def test_revoke_during_asr_never_commits_or_reveals_text(env):
    record = register(env)
    def asr(_):
        revoke(env)
        return 'запрещённый текст'
    with patch.object(video, '_transcribe', side_effect=asr):
        result = video.process(env.db, record['job_id'])
    assert result['status'] == 'blocked'
    assert 'text' not in result
    assert not env.db.execute('SELECT 1 FROM documents').fetchone()
    assert video.status(env.db, record['job_id'])['status'] == 'blocked'


def test_revoke_hides_existing_knowledge_via_existing_gate(env):
    record = register(env)
    result = process(env, record)
    revoke(env)
    assert not coursebook.document_allowed(env.db, result['document_id'])
    assert video.status(env.db, record['job_id'])['status'] == 'blocked'


def test_local_processing_needs_infer_and_derived_not_external_model(env):
    env.db.execute('UPDATE learning_rights SET effects_json=? WHERE id=?',
                   ('["read","retain","infer","derived"]', env.rights))
    env.db.commit()
    record = register(env)
    result = process(env, record)
    assert result['document_id'] and result['model_called'] is False
    assert video.learn(env.db, record['job_id'], model_consent=True)['error'] == 'VIDEO_SOURCE_FORBIDDEN'


def test_model_consent_is_separate_and_defaults_off(env):
    record = register(env)
    process(env, record)
    with patch('uchenik.agent_runtime.run') as run:
        result = video.learn(env.db, record['job_id'])
        assert result['error'] == 'VIDEO_MODEL_CONSENT_REQUIRED'
        run.assert_not_called()


def test_model_uses_existing_runtime_and_source_guard_without_new_provider(env):
    record = register(env)
    local = process(env, record)
    def run(db, messages, route, **kwargs):
        assert kwargs['sources'] == [record['source']]
        assert kwargs['source_guard']()
        assert kwargs['initial_refs'][0]['document_id'] == local['document_id']
        assert str(local['segments'][0]['text']) in messages[1]['content']
        assert kwargs['supplied_documents'][local['document_id']] == messages[1]['content']
        return 'Синтетический смысловой разбор', kwargs['initial_refs']
    with patch('uchenik.agent_runtime.run', side_effect=run) as runtime, \
         patch('uchenik.settings.load_provider_route', return_value={'provider': 'synthetic'}), \
         patch('uchenik.model_policy.require_model_start'), patch('uchenik.model_policy.require_agent_access'):
        result = video.learn(env.db, record['job_id'], model_consent=True)
        repeated = video.learn(env.db, record['job_id'], model_consent=True)
    assert result['status'] == 'analyzed', result
    assert result['learned'] is False and result['mastery_verified'] is False
    assert repeated['error'] == 'VIDEO_MODEL_ALREADY_ATTEMPTED'
    assert runtime.call_count == 1


def test_model_failure_is_unknown_and_never_retried(env):
    record = register(env)
    process(env, record)
    with patch('uchenik.agent_runtime.run', side_effect=RuntimeError('private')) as runtime, \
         patch('uchenik.settings.load_provider_route', return_value={}), \
         patch('uchenik.model_policy.require_model_start'), patch('uchenik.model_policy.require_agent_access'):
        first = video.learn(env.db, record['job_id'], model_consent=True)
        second = video.learn(env.db, record['job_id'], model_consent=True)
    assert first['status'] == 'unknown' and first['model_called'] is None
    assert second['error'] == 'VIDEO_MODEL_ALREADY_ATTEMPTED'
    assert runtime.call_count == 1


def test_model_policy_denial_never_dispatches(env):
    record = register(env)
    process(env, record)
    with patch('uchenik.agent_runtime.run') as runtime, \
         patch('uchenik.model_policy.require_model_start', side_effect=ValueError('denied')):
        result = video.learn(env.db, record['job_id'], model_consent=True)
    assert result['status'] == 'blocked' and result['model_called'] is False
    runtime.assert_not_called()


def test_sherpa_adapter_uses_file_interface_and_local_only_factory(env):
    path = wav(env.tmp / 'synthetic.wav')
    fake = object()
    def recognize(path_arg, factory):
        assert path_arg == path
        assert factory() is fake
        return 'fake'
    with patch('uchenik.voice.worker.recognize_wav', side_effect=recognize), \
         patch('uchenik.voice.worker._load_recognizer', return_value=fake) as loader:
        assert video._transcribe(path) == 'fake'
        loader.assert_called_once_with(local_only=True)


def test_no_auto_model_download_when_local_sherpa_missing(env):
    record = register(env)
    with patch('uchenik.voice.worker._load_recognizer', side_effect=ValueError('missing')) as loader, \
         patch('uchenik.voice.model.ensure_model', side_effect=AssertionError('NO_DOWNLOAD')) as download:
        result = video.process(env.db, record['job_id'])
    assert result['status'] == 'error'
    loader.assert_called_once_with(local_only=True)
    download.assert_not_called()


def test_external_media_open_is_forbidden():
    with pytest.raises(video.VideoError, match='VIDEO_EXTERNAL_RESOURCE_FORBIDDEN'):
        video._reject_external('https://example.invalid/movie', 0, {})


def test_human_boundary_and_single_worker(env):
    assert video.register(env.db, 'x', env.source, actor='mcp')['status'] == 'blocked'
    assert video.process(env.db, str(uuid.uuid4()), actor='mcp')['status'] == 'blocked'
    assert video.learn(env.db, str(uuid.uuid4()), actor='mcp', model_consent=True)['status'] == 'blocked'
    with video._LOCK:
        assert video.register(env.db, 'x', env.source)['error'] == 'VIDEO_BUSY'


def test_public_start_cancel_and_status_seam(env):
    record = register(env, limits=video.Limits(chunk_seconds=1))
    seen = []
    def progress(value):
        seen.append(video.cancel(value['job_id']))
    with patch.object(video, '_transcribe', side_effect=fake_asr):
        result = video.start(env.db, record['job_id'], progress=progress)
    assert seen[0]['status'] == 'cancelling'
    assert result['status'] == 'cancelled'
    assert len(result['segments']) == 1
    assert video.status(env.db, record['job_id'])['status'] == 'cancelled'
    assert video.cancel(record['job_id'])['status'] == 'not_running'


def test_interrupted_processing_not_falsely_registered_or_restarted(env):
    record = register(env)
    video._event(env.db, record['job_id'], 'processing.started', {'automatic_retry': False})
    assert video.status(env.db, record['job_id'])['status'] == 'interrupted'
    assert video.start(env.db, record['job_id'])['error'] == 'VIDEO_ALREADY_ATTEMPTED'


def test_sha_of_wav_artifact_is_of_whole_file(env):
    record = register(env)
    result = process(env, record)
    segment = result['segments'][0]
    path = env.home / 'downloaded-video' / record['job_id'] / segment['audio_file']
    assert segment['audio_sha256'] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert segment['audio_sha256'] != segment['pcm_sha256']


def test_duration_limit_flushes_short_tail_as_partial(env):
    record = register(env, limits=video.Limits(max_seconds=1))
    result = process(env, record)
    assert result['status'] == 'partial', result
    assert result['error'] == 'VIDEO_DURATION_LIMIT'
    assert result['segments'][-1]['end_seconds'] == pytest.approx(1)
    assert 'demux_eof' not in result


def test_low_sample_rate_resampling_bomb_fails_closed(env):
    path = env.tmp / 'synthetic-low-rate.wav'
    with wave.open(str(path), 'wb') as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(1)
        output.writeframes(b'\x00\x00' * 4)
    record = register(env, path)
    with patch.object(video, '_transcribe') as asr:
        result = video.start(env.db, record['job_id'])
    assert result['error'] == 'VIDEO_AUDIO_FORMAT_LIMIT', result
    asr.assert_not_called()


def test_adaptive_text_limit_keeps_earlier_chunks_no_silent_truncation(env):
    record = register(env, limits=video.Limits(chunk_seconds=1, max_text_chars=20))
    with patch.object(video, '_transcribe', side_effect=['первая часть', 'слишком большая следующая часть']):
        result = video.start(env.db, record['job_id'])
    assert result['status'] == 'partial'
    assert result['error'] == 'VIDEO_TEXT_LIMIT'
    assert result['text'] == 'первая часть'
    assert len(result['segments']) == 1


def test_native_wall_budget_reports_error_without_decode(env):
    # Whole-job timers are opt-in now; explicit trusted ceilings still work.
    record = register(env, limits=video.Limits(wall_seconds=180))
    clock = Mock(side_effect=[100, 1000])
    with patch.object(video.time, 'monotonic', clock), patch.object(video, '_open_media') as decoder:
        result = video.start(env.db, record['job_id'])
    assert result['error'] == 'VIDEO_TIME_LIMIT'
    decoder.assert_not_called()


def test_copy_corruption_is_detected_before_registration(env):
    original_output = video._output
    class CorruptOutput:
        def __init__(self, path):
            self.out = original_output(path)
        def __enter__(self): return self
        def write(self, data):
            corrupted = bytearray(data)
            corrupted[-1] ^= 1
            return self.out.write(corrupted)
        def flush(self): return self.out.flush()
        def fileno(self): return self.out.fileno()
        def __exit__(self, *args): self.out.close()
    with patch.object(video, '_output', CorruptOutput):
        result = register(env)
    assert result['error'] == 'VIDEO_COPY_CHANGED'
    assert not env.db.execute("SELECT 1 FROM schema_events WHERE kind='video.registered'").fetchone()


def test_playlist_cannot_open_external_resource(env):
    # Данные указывают только на синтетическое имя; whitelist отклоняет demuxer
    # до вложенного open. Ни FFmpeg subprocess, ни URL-запроса не запускается.
    path = env.tmp / 'synthetic.m3u8'
    path.write_text('#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nmissing-synthetic.ts\n#EXT-X-ENDLIST\n')
    record = register(env, path)
    with patch.object(video, '_reject_external', side_effect=video.VideoError('VIDEO_EXTERNAL_RESOURCE_FORBIDDEN')) as nested:
        result = video.start(env.db, record['job_id'])
    assert result['status'] == 'error'
    assert not result['segments'] and not result['frames']


def test_progress_observer_error_does_not_restart_or_lose_result(env):
    record = register(env)
    result = process(env, record, progress=Mock(side_effect=RuntimeError('observer')))
    assert result['document_id']
    assert video.status(env.db, record['job_id'])['document_id'] == result['document_id']


def test_stereo_48k_real_resampling_preserves_container_time(env):
    path = env.tmp / 'synthetic-stereo.wav'
    samples = np.zeros((48000, 2), dtype='<i2')
    with wave.open(str(path), 'wb') as output:
        output.setnchannels(2)
        output.setsampwidth(2)
        output.setframerate(48000)
        output.writeframes(samples.tobytes())
    result = process(env, register(env, path))
    assert result['segments'][0]['start_seconds'] == pytest.approx(0, abs=.001)
    assert result['segments'][-1]['end_seconds'] == pytest.approx(1, abs=.001)


def test_native_codec_allocation_limits_passed_to_pyav(env):
    record = register(env, movie(env.tmp / 'synthetic-limits.mkv'))
    original = av.open
    with patch.object(av, 'open', wraps=original) as opened:
        result = process(env, record)
    assert result['frames'] and result['segments']
    options = opened.call_args.kwargs['options']
    assert options['max_pixels'] == str(video.Limits().max_pixels)
    assert options['max_samples'] == str(video.Limits().max_samples)
    assert options['protocol_whitelist'] == ''


@pytest.mark.skipif(os.name != 'nt', reason='Windows mapped drive type')
def test_mapped_network_drive_rejected_before_lstat(env):
    import ctypes
    path = wav(env.tmp / 'synthetic.wav')
    api = SimpleNamespace(GetDriveTypeW=Mock(return_value=4))
    with patch.object(ctypes, 'WinDLL', return_value=api), patch.object(Path, 'lstat') as stat:
        assert grants.grant_video_file(str(path))['status'] == 'error'
        stat.assert_not_called()


@pytest.mark.parametrize('value', [True, 0, -1, 10**20])
def test_limits_cannot_disable_bounds(value):
    with pytest.raises(ValueError, match='VIDEO_INVALID_LIMITS'):
        video.Limits(max_seconds=value)
