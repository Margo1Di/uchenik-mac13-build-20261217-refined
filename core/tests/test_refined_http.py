"""Проверка новых loopback-маршрутов; без внешней сети, браузера и модели."""
from unittest.mock import patch
import uuid

from test_video_learning import env, fake_asr
from test_video_http import http, registered, wait
from uchenik import coursebook, video_learning


def test_video_index_pages_and_revoke(env, http):
    record, _ = registered(env, http)
    with patch.object(video_learning, '_transcribe', side_effect=fake_asr):
        code, operation = http('POST', '/v1/videos/start', {'job_id': record['job_id']})
        assert code == 202
        result = wait(http, operation['operation_id'])
    assert result['segments']
    path = '/v1/videos/' + record['job_id'] + '/index'
    code, page = http('GET', path + '?kind=segment&limit=1')
    assert code == 200 and len(page['items']) == 1 and page['next'] > 0
    code, following = http('GET', path + '?kind=segment&limit=1&after=' + str(page['next']))
    assert code == 200 and following['next'] >= page['next']
    assert http('GET', path + '?kind=frame&limit=1')[0] == 200
    assert http('GET', path + '?limit=17')[0] == 400
    assert http('GET', path + '?after=no')[0] == 400
    assert http('GET', path, role='machine')[0] == 403
    coursebook.revoke_rights(env.db, env.rights, {'expected_version': 1}, str(uuid.uuid4()), 'human')
    assert http('GET', path)[0] == 400


def test_visit_http_roles_and_future_lifecycle(env, http):
    base = '/v1/webinar/visits'
    assert http('GET', base, role='machine')[0] == 403
    assert http('POST', base, {}, role='machine')[0] == 403
    assert http('POST', '/v1/webinar/window-lesson', {}, role='machine')[0] == 403
    assert http('POST', base, {})[0] == 400
    payload = {'url': 'https://example.test/lesson', 'start_local': '2099-12-17T12:00',
               'timezone': 'UTC', 'minutes': 60, 'confirmation': True,
               'model_consent': False, 'system_audio_consent': False, 'player_consent': False}
    code, created = http('POST', base, payload)
    assert code == 200, created
    visit = created['visit']
    assert visit['state'] == 'waiting_time'
    assert http('GET', base)[0] == 200
    endpoint = base + '/' + visit['id']
    assert http('GET', endpoint)[1]['visit']['state'] == 'waiting_time'
    assert http('POST', endpoint + '/cancel', {})[0] == 400
    code, cancelled = http('POST', endpoint + '/cancel', {'confirmation': True})
    assert code == 200 and cancelled['visit']['state'] == 'stopped', cancelled
    with patch('uchenik.capture.list_sources', return_value={'sources': []}):
        assert http('POST', '/v1/webinar/window-lesson', {})[0] == 409
