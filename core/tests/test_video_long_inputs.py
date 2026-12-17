"""Section 4 regression/load checks: synthetic local media, no paid calls/devices."""
from contextlib import contextmanager
from fractions import Fraction
import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import tracemalloc
import wave

import av
import numpy as np
import pytest

from test_video_learning import env, register, process, movie, revoke, fake_asr
from uchenik import video_learning as video, grants, video_http


def long_movie(path, *, seconds=7200, rate=2):
    with av.open(str(path), 'w', format='matroska') as output:
        visual = output.add_stream('mpeg4', rate=rate)
        visual.width, visual.height, visual.pix_fmt = 64, 48, 'yuv420p'
        sound = output.add_stream('pcm_s16le', rate=16000)
        sound.layout = 'mono'
        for index in range(seconds * rate):
            shade = (index // (45 * rate) % 4) * 60
            frame = av.VideoFrame.from_ndarray(np.full((48, 64, 3), shade, dtype=np.uint8), format='rgb24')
            frame.pts, frame.time_base = index, Fraction(1, rate)
            for packet in visual.encode(frame):
                output.mux(packet)
            audio = av.AudioFrame.from_ndarray(np.zeros((1, 16000 // rate), dtype=np.int16), format='s16', layout='mono')
            audio.sample_rate, audio.pts, audio.time_base = 16000, index * (16000 // rate), Fraction(1, 16000)
            for packet in sound.encode(audio):
                output.mux(packet)
        for stream in (visual, sound):
            for packet in stream.encode(None):
                output.mux(packet)
    return path


@contextmanager
def model_stub(run, *, vision=True):
    with patch('uchenik.agent_runtime.run', side_effect=run) as runtime, \
         patch('uchenik.settings.load_provider_route', return_value={'provider': 'synthetic'}), \
         patch('uchenik.model_policy.require_model_start'), \
         patch('uchenik.model_policy.require_agent_access'), \
         patch('uchenik.model_policy.status', return_value={'vision_allowed': vision}):
        yield runtime


def test_defaults_have_no_whole_input_limits_but_keep_block_guards():
    limits = video.Limits()
    for key in ('max_bytes', 'max_seconds', 'wall_seconds', 'max_packets', 'max_decoded_frames', 'max_frames', 'max_text_chars'):
        assert getattr(limits, key) is None
    assert limits.block_seconds == 180
    assert limits.chunk_seconds <= 30 and limits.max_pixels <= 4096 * 2160
    assert video.Limits(max_seconds=100000, max_bytes=8 * 1024**3).max_seconds == 100000
    for kwargs in ({'block_seconds': None}, {'block_seconds': 0}, {'max_pixels': None}, {'chunk_seconds': 31}):
        with pytest.raises(ValueError):
            video.Limits(**kwargs)


def test_real_stream_copy_larger_than_512mb(env):
    # Generated input, never a user's file. Both SHA passes and copy are real.
    path = env.tmp / 'synthetic-large.bin'
    block = b'\x11' * (1024 * 1024)
    digest = hashlib.sha256()
    with path.open('wb') as output:
        for _ in range(513):
            output.write(block)
            digest.update(block)
    observed = []
    result = register(env, path, progress=observed.append)
    assert result['status'] == 'registered', result
    assert result['bytes'] > 512 * 1024**2
    assert result['sha256'] == digest.hexdigest()
    assert observed[-1]['received_bytes'] == result['bytes']
    assert len(json.dumps(result)) < 10000
    assert path.stat().st_size == result['bytes']


def test_picker_accepts_above_old_2gb_ceiling_without_allocating_large_file(env):
    path = env.tmp / 'synthetic-small.bin'
    path.write_bytes(b'local-test')
    # This one tests grant policy only; actual >512MB IO is tested separately.
    info = path.stat()
    fake = SimpleNamespace(st_size=3 * 1024**3, st_dev=info.st_dev, st_ino=info.st_ino,
                           st_mtime_ns=info.st_mtime_ns, st_ctime_ns=info.st_ctime_ns,
                           st_birthtime_ns=getattr(info, 'st_birthtime_ns', info.st_ctime_ns))
    original_open = grants._open_video_file
    class Handle:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def fileno(self): return -900
    with patch.object(grants, '_open_video_file', return_value=Handle()), patch.object(grants.os, 'fstat', return_value=fake):
        selected = grants.grant_video_file(str(path))
    assert selected['status'] == 'selected' and selected['bytes'] == 3 * 1024**3


def test_real_two_hour_timeline_streamed_text_indexes_and_late_slides(env, record_property):
    path = long_movie(env.tmp / 'synthetic-two-hours.mkv')
    record = register(env, path)
    assert record['status'] == 'registered', record
    calls = 0
    def asr(path):
        nonlocal calls
        fake_asr(path)
        calls += 1
        return 'синтетический учебный материал ' * 128
    observed = []
    tracemalloc.start()
    try:
        with patch.object(video, '_transcribe', side_effect=asr):
            result = video.start(env.db, record['job_id'], progress=observed.append)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result.get('demux_eof') is True, result
    assert result['local_coverage_complete'] is True
    assert result['duration_seconds'] == pytest.approx(7200, abs=1)
    assert result['processed_through_seconds'] == pytest.approx(7200, abs=.01)
    assert result['decoded_frames'] > 20000
    assert calls == result['segment_count'] == 360
    assert result['text_chars'] > 32000 and result['frame_count'] > 12
    assert len(result['segments']) <= 16 and len(result['frames']) <= 16 and len(result['text']) <= 8000
    assert result['preview_truncated'] and not result['learned'] and not result['model_called']
    assert len(json.dumps(result, ensure_ascii=False).encode()) < 160000
    # Python allocations only; PyAV native allocations are not traced here.
    assert peak < 32 * 1024**2
    last = env.db.execute("SELECT body FROM schema_events WHERE kind='video.frame' ORDER BY id DESC LIMIT 1").fetchone()
    frame = json.loads(last['body'])
    assert frame['seconds'] > 7100 and frame['source_sha256'] == record['sha256']
    assert hashlib.sha256((video._folder(record['job_id']) / frame['file']).read_bytes()).hexdigest() == frame['sha256']
    assert observed[-1]['audio_chunks'] == 360
    assert env.db.execute('SELECT count(*) FROM documents').fetchone()[0] == 360
    first_page = video.index_page(env.db, record['job_id'], 'segment', limit=16)
    next_page = video.index_page(env.db, record['job_id'], 'segment', after=first_page['next'], limit=16)
    assert len(first_page['items']) == len(next_page['items']) == 16
    assert next_page['items'][0]['start_seconds'] == 320
    assert video.status(env.db, record['job_id'])['segment_count'] == 360


def test_total_packet_count_is_not_an_implicit_cutoff(env):
    record = register(env)
    stream = SimpleNamespace(type='audio', codec_context=SimpleNamespace(thread_count=1, options={}, sample_rate=16000, channels=1))
    packet = SimpleNamespace(size=0, stream=stream, decode=lambda: [])
    class Container:
        streams = SimpleNamespace(video=[], audio=[stream])
        start_time, duration = 0, 7200 * av.time_base
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def demux(self, streams):
            return (packet for _ in range(100005))
    # len(container.streams) is part of the production format guard.
    class Streams:
        video, audio = [], [stream]
        def __len__(self): return 1
    Container.streams = Streams()
    with patch.object(video, '_open_media', return_value=Container()), \
         patch.object(video, '_check', lambda *args, **kwargs: None), \
         patch.object(video, '_emit', lambda *args, **kwargs: None):
        result = video.start(env.db, record['job_id'])
    assert result.get('demux_eof') is True, result
    assert result['packets'] == 100005


def test_clock_is_per_block_not_total_elapsed():
    limits = video.Limits()
    # Thousands of prior seconds don't affect the next healthy local block.
    with patch.object(video.time, 'monotonic', side_effect=[10000, 10001, 20000, 20001]):
        assert video._block(limits, lambda: 'a') == 'a'
        assert video._block(limits, lambda: 'b') == 'b'
    with patch.object(video.time, 'monotonic', side_effect=[20000, 20200]):
        with pytest.raises(video.VideoError, match='VIDEO_BLOCK_TIME_LIMIT'):
            video._block(limits, lambda: None)


def test_explicit_decoded_and_frame_ceilings_remain_possible(env):
    record = register(env, movie(env.tmp / 'synthetic-explicit.mkv'), limits=video.Limits(max_decoded_frames=1))
    assert process(env, record)['error'] == 'VIDEO_FRAME_LIMIT'
    record = register(env, movie(env.tmp / 'synthetic-explicit-frames.mkv'), limits=video.Limits(max_frames=1, frame_interval=1))
    result = process(env, record)
    assert result['demux_eof'] and result['frame_count'] == 1
    assert 'explicit_frame_limit' in result['limitations']


def test_model_multiple_batches_contain_actual_images_timestamp_hash_and_corresponding_text(env):
    record = register(env, movie(env.tmp / 'synthetic-slides.mkv', seconds=10), limits=video.Limits(frame_interval=1))
    local = process(env, record)
    seen = []
    def run(db, messages, route, **kwargs):
        assert kwargs['source_guard']()
        assert video._last(db, record['job_id'], 'model.batch.started') is not None
        content = messages[1]['content']
        assert isinstance(content, list)
        images = [b for b in content if b['type'] == 'image_url']
        texts = [b['text'] for b in content if b['type'] == 'text']
        assert 1 <= len(images) <= 4
        assert any('синтетическая речь' in text for text in texts), texts
        assert len(''.join(texts)) < video._BATCH_TEXT + 2048
        for block in images:
            data = base64.b64decode(block['image_url']['url'].split(',', 1)[1], validate=True)
            assert data.startswith(b'\xff\xd8') and len(data) <= video._IMAGE_BYTES
            assert any(hashlib.sha256(data).hexdigest() in text and ' s;' in text for text in texts)
        from uchenik.anthropic_provider import request_fields
        from uchenik.agent_runtime import _policy_envelope
        envelope = _policy_envelope(request_fields(messages))
        assert len([b for b in envelope[0]['content'] if b['type'] == 'image_url']) == len(images)
        seen.extend(images)
        return 'порционный разбор', kwargs['initial_refs']
    with model_stub(run) as runtime:
        result = video.learn(env.db, record['job_id'], model_consent=True)
    assert result['status'] == 'analyzed', result
    assert result['completed_batches'] >= 3 and runtime.call_count >= 3
    assert len(seen) == local['frame_count'] == 10
    assert result['input_mode'] == 'asr_text_and_images' and result['analysis_complete']
    assert not result['learned']


def test_no_vision_fails_explicitly_without_text_only_fallback(env):
    record = register(env, movie(env.tmp / 'synthetic-vision.mkv'))
    process(env, record)
    with model_stub(lambda *a, **k: (_ for _ in ()).throw(AssertionError('no model')), vision=False) as runtime:
        result = video.learn(env.db, record['job_id'], model_consent=True)
    assert result['error'] == 'VIDEO_VISION_CONSENT_REQUIRED'
    assert result['model_called'] is False
    runtime.assert_not_called()


def test_model_budget_denial_after_first_batch_reports_range_and_no_retry(env):
    from uchenik.model_policy import ModelStartDenied
    record = register(env, movie(env.tmp / 'synthetic-budget.mkv', seconds=10), limits=video.Limits(frame_interval=1))
    process(env, record)
    count = 0
    def run(db, messages, route, **kwargs):
        nonlocal count
        count += 1
        if count == 2:
            raise ModelStartDenied('call_limit_exhausted')
        return 'первая часть', kwargs['initial_refs']
    with model_stub(run) as runtime:
        result = video.learn(env.db, record['job_id'], model_consent=True)
        repeated = video.learn(env.db, record['job_id'], model_consent=True)
    assert result['status'] == 'partial' and result['model_called'] is True
    assert result['completed_batches'] == 1 and result['processed_through_seconds'] > 0
    assert result['reason'] == 'call_limit_exhausted' and not result['analysis_complete']
    assert result['pending_range'] is not None
    assert repeated['error'] == 'VIDEO_MODEL_ALREADY_ATTEMPTED' and runtime.call_count == 2


def test_unknown_second_batch_is_durable_and_not_automatically_repeated(env):
    record = register(env, movie(env.tmp / 'synthetic-unknown.mkv', seconds=10), limits=video.Limits(frame_interval=1))
    process(env, record)
    with model_stub(None) as runtime:
        runtime.side_effect = [('первая часть', []), RuntimeError('uncertain transport')]
        first = video.learn(env.db, record['job_id'], model_consent=True)
        second = video.learn(env.db, record['job_id'], model_consent=True)
    assert first['status'] == 'unknown' and first['model_called'] is None
    assert first['completed_batches'] == 1 and not first['analysis_complete']
    assert second['error'] == 'VIDEO_MODEL_ALREADY_ATTEMPTED' and runtime.call_count == 2
    assert len(video.index_page(env.db, record['job_id'], 'model.batch.result')['items']) == 1


def test_frame_tamper_and_document_tamper_checked_before_every_send(env):
    record = register(env, movie(env.tmp / 'synthetic-tamper.mkv', seconds=10), limits=video.Limits(frame_interval=1))
    local = process(env, record)
    frames = video.index_page(env.db, record['job_id'], 'frame')['items']
    def run(db, messages, route, **kwargs):
        target = video._folder(record['job_id']) / frames[5]['file']
        target.write_bytes(b'tampered')
        return 'первая часть', []
    with model_stub(run) as runtime:
        result = video.learn(env.db, record['job_id'], model_consent=True)
    assert result['error'] == 'VIDEO_FRAME_CHANGED' and runtime.call_count == 1
    assert not result['analysis_complete']
    # A separate job verifies transcript hashes, not just frame hashes.
    record = register(env)
    local = process(env, record)
    env.db.execute('UPDATE documents SET body=? WHERE id=?', ('changed', local['document_id']))
    env.db.commit()
    with model_stub(lambda *a, **kw: ('no', [])) as runtime:
        result = video.learn(env.db, record['job_id'], model_consent=True)
    assert result['error'] == 'VIDEO_TRANSCRIPT_CHANGED'
    runtime.assert_not_called()


def test_revoke_after_first_batch_does_not_send_more_or_leak_preview(env):
    record = register(env, movie(env.tmp / 'synthetic-revoke.mkv', seconds=10), limits=video.Limits(frame_interval=1))
    process(env, record)
    def run(db, messages, route, **kwargs):
        revoke(env)
        return 'private answer', []
    with model_stub(run) as runtime:
        result = video.learn(env.db, record['job_id'], model_consent=True)
    assert result['error'] == 'VIDEO_SOURCE_FORBIDDEN' and 'text' not in result
    assert runtime.call_count == 1
    with pytest.raises(video.VideoError):
        video.index_page(env.db, record['job_id'], 'frame')


def test_legacy_record_without_block_setting_is_readable_and_analyzable(env):
    record = register(env)
    local = process(env, record)
    local.pop('index_version')
    old_limits = {**record['limits'], 'max_seconds': 300, 'wall_seconds': 180}
    old_limits.pop('block_seconds')
    video._event(env.db, record['job_id'], 'registered', {**record, 'limits': old_limits})
    video._event(env.db, record['job_id'], 'result', local)
    with model_stub(lambda db, messages, route, **kw: ('legacy', kw['initial_refs'])):
        result = video.learn(env.db, record['job_id'], model_consent=True)
    assert result['status'] == 'analyzed', result
    assert result['input_mode'] == 'asr_text_only'


def test_disk_shortage_during_decode_preserves_committed_chunk(env):
    record = register(env, limits=video.Limits(chunk_seconds=1))
    original = video._space
    def space(folder, needed, limits):
        if env.db.execute("SELECT 1 FROM schema_events WHERE kind='video.segment'").fetchone():
            raise video.VideoError('VIDEO_DISK_SPACE')
        original(folder, needed, limits)
    with patch.object(video, '_space', side_effect=space):
        result = process(env, record)
    assert result['error'] == 'VIDEO_DISK_SPACE' and result['status'] == 'partial'
    assert result['segment_count'] == 1 and result['document_id']
    assert video.index_page(env.db, record['job_id'], 'segment')['items'][0]['text']


def test_http_views_bound_legacy_and_worker_payloads(env):
    record = register(env)
    huge = {'job_id': record['job_id'], 'source_id': env.source, 'status': 'partial',
            'text': 'x' * 200000, 'segments': [{'text': 'a' * 20000}] * 1000, 'frames': [{}] * 1000}
    video._event(env.db, record['job_id'], 'result', huge)
    status = video.status(env.db, record['job_id'])
    assert len(status['text']) <= 8000 and len(status['segments']) <= 16
    operation = video_http.Operation(home=env.home, source_id=env.source, rights_id=env.rights, action='start', result=huge)
    view = video_http._view(operation)
    assert view['preview'] is True
    assert len(json.dumps(view)) < 160000


@pytest.mark.parametrize('bad_stamp', [float('nan'), -10, 100, None])
def test_corrupt_or_backward_frame_timestamps_fail_without_learning(env, bad_stamp):
    record = register(env, movie(env.tmp / ('synthetic-time-' + str(bad_stamp) + '.mkv'), audio=False))
    real_open = video._open_media
    class Frame:
        width, height = 64, 48
        def __init__(self, value):
            self.pts = value
            self.time_base = Fraction(1, 1)
        def to_image(self):
            from PIL import Image
            return Image.new('RGB', (64, 48))
    class Packet:
        size = 1
        def __init__(self, stream, value): self.stream, self.value = stream, value
        def decode(self): return [Frame(self.value)]
    class Container:
        start_time, duration = 0, 1000 * av.time_base
        def __enter__(self):
            self.real = real_open(open(video._folder(record['job_id']) / 'media.bin', 'rb'), video.Limits())
            self.streams = self.real.streams
            return self
        def __exit__(self, *args): self.real.close()
        def demux(self, streams):
            # 200 -> 100 tests a backwards timestamp, not a short max duration.
            return iter([Packet(streams[0], 200), Packet(streams[0], bad_stamp)])
    with patch.object(video, '_open_media', return_value=Container()):
        result = video.start(env.db, record['job_id'])
    assert result['error'] in {'VIDEO_FRAME_TIME_INVALID', 'VIDEO_FRAME_TIME_UNKNOWN'}, result
    assert not result['learned'] and not result['model_called']


def test_subscription_cli_does_not_misrepresent_prompt_json_as_images(env):
    record = register(env, movie(env.tmp / 'synthetic-cli.mkv'))
    process(env, record)
    with model_stub(lambda *a, **k: ('not sent', [])) as runtime, \
         patch('uchenik.settings.load_provider_route', return_value={'provider': 'subscription-cli'}):
        result = video.learn(env.db, record['job_id'], model_consent=True)
    assert result['error'] == 'VIDEO_VISION_TRANSPORT_UNSUPPORTED'
    runtime.assert_not_called()


def test_real_runtime_policy_reserves_image_envelopes_with_only_sdk_transport_faked(env):
    # Full video.learn -> agent_runtime.run -> PolicyClient -> real policy.reserve.
    # Only the SDK HTTP transport and runner are replaced; no real key/network.
    from uchenik import agent_runtime, model_policy, settings
    record = register(env, movie(env.tmp / 'synthetic-financial.mkv', seconds=6), limits=video.Limits(frame_interval=1))
    process(env, record)
    settings.save_settings(provider='anthropic', model='claude-opus-5-5',
                           credential_service='synthetic-only', credential_account='api_key')
    prepared = model_policy.prepare({'currency': 'supplier_managed', 'max_calls': 8, 'hours': 1,
                                    'max_output_tokens': 4096, 'local_materials': True, 'vision': True})
    model_policy.confirm({'preview_id': prepared['preview_id'], 'digest': prepared['digest'],
                          'accept_supplier_managed_costs': True})
    agent_runtime.configure({'enabled': True})
    sent = []
    class Transport:
        def __init__(self, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
    class SDK(Transport):
        def __init__(self, **kwargs):
            assert kwargs['max_retries'] == 0
            self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))
        def create(self, **kwargs):
            sent.append(kwargs)
            return SimpleNamespace(id='synthetic-receipt', model=kwargs['model'], type='message',
                                   role='assistant', stop_reason='end_turn',
                                   content=[SimpleNamespace(type='text', text='Синтетический разбор')],
                                   usage=SimpleNamespace(input_tokens=30, output_tokens=10,
                                                         cache_read_input_tokens=0, cache_creation_input_tokens=0))
    class Runner:
        def __init__(self, *, client, params, **kwargs):
            self.client, self.params = client, dict(params)
            self.params.pop('thread')
        def until_done(self):
            return self.client.create(**self.params)
    reserve = model_policy.reserve
    with patch('anthropic.Anthropic', SDK), patch('anthropic.DefaultHttpxClient', Transport), \
         patch('anthropic.lib.tools.BetaToolRunner', Runner), \
         patch('uchenik.settings.read_provider_key', return_value='synthetic-not-a-key'), \
         patch.object(model_policy, 'reserve', wraps=reserve) as reserved:
        result = video.learn(env.db, record['job_id'], model_consent=True)
    assert result['status'] == 'analyzed', result
    assert len(sent) == reserved.call_count == result['completed_batches'] == 2
    for call in reserved.call_args_list:
        envelope = call.args[3]
        images = [p for p in envelope[0]['content'] if p['type'] == 'image_url']
        assert images and all(p['image_url']['url'].startswith('data:image/jpeg;base64,') for p in images)
    assert model_policy.status()['remaining_calls'] == 6
    assert not model_policy.status()['unknown_requests']
    assert all(any(b['type'] == 'image' for b in request['messages'][0]['content']) for request in sent)


def test_model_progress_does_not_count_unsent_slides_as_analyzed(env):
    from uchenik.model_policy import ModelStartDenied
    record = register(env, movie(env.tmp / 'synthetic-range.mkv', seconds=10), limits=video.Limits(frame_interval=1))
    process(env, record)
    with model_stub(None) as runtime:
        runtime.side_effect = [('first', []), ModelStartDenied('call_limit_exhausted')]
        result = video.learn(env.db, record['job_id'], model_consent=True)
    assert result['text_processed_through_seconds'] == pytest.approx(10)
    assert result['frames_processed_through_seconds'] == pytest.approx(3)
    assert result['processed_through_seconds'] == pytest.approx(3)
    assert not result['analysis_complete']
