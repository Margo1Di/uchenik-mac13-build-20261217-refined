"""Живой loopback HTTP + синтетический PyAV, без устройств и платной модели."""
from http.client import HTTPConnection
import json
import threading
import time
from unittest.mock import patch
import uuid

import pytest

from test_video_learning import env, movie, fake_asr
from uchenik import coursebook, video_http, video_learning
from uchenik.server import Handler, LoopbackServer


@pytest.fixture
def http(env):
    with video_http._LOCK:
        video_http._OPERATIONS.clear()
    class Quiet(Handler):
        def log_message(self, *_args):
            pass
    server = LoopbackServer(('127.0.0.1', 0), Quiet)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    with patch('uchenik.auth.role_for', side_effect=lambda token: {'test-human':'human','test-picker':'picker','test-machine':'machine'}.get(token, '')):
        thread.start()
        def call(method, path, body=None, role='human'):
            connection = HTTPConnection('127.0.0.1', server.server_port, timeout=10)
            headers = {'Authorization':'Bearer test-'+role, 'Content-Type':'application/json'}
            connection.request(method,path,json.dumps(body) if body is not None else None,headers)
            response = connection.getresponse()
            result = response.status, json.loads(response.read())
            connection.close()
            return result
        yield call
        video_http.stop_worker()
        server.shutdown()
        server.server_close()
        thread.join(2)


def wait(http, operation):
    deadline = time.monotonic()+10
    while time.monotonic() < deadline:
        code, state = http('GET','/v1/videos/operations/'+operation)
        assert code == 200, state
        if state['status'] == 'done':
            return state['result']
        time.sleep(0.02)
    raise AssertionError('worker did not complete')


def registered(env, http):
    path = movie(env.tmp/'synthetic.mkv')
    code, picked = http('POST','/v1/grants/video',{'path':str(path)},'picker')
    assert code == 200 and picked['title'] == 'synthetic.mkv'
    assert str(env.tmp) not in str(picked)
    code, operation = http('POST','/v1/videos/import',{'grant':picked['grant'],'source_id':env.source})
    assert code == 202, operation
    record = wait(http,operation['operation_id'])
    assert record['status'] == 'registered',record
    assert record['learned'] is False and record['model_called'] is False
    return record,operation['operation_id']


def test_picker_boundary_and_no_arbitrary_public_path(env,http):
    path = str(movie(env.tmp/'synthetic.mkv'))
    for role in ('human','machine'):
        assert http('POST','/v1/grants/video',{'path':path},role)[0] == 403
    assert http('POST','/v1/videos/import',{'path':path,'source_id':env.source})[0] == 400
    assert http('POST','/v1/videos/import',{'grant':'fake','source_id':env.source},'machine')[0] == 403


def test_http_registration_then_real_decode_and_status(env,http):
    record,_ = registered(env,http)
    assert env.db.execute('SELECT count(*) FROM documents').fetchone()[0] == 0
    with patch.object(video_learning,'_transcribe',side_effect=fake_asr):
        code, operation = http('POST','/v1/videos/start',{'job_id':record['job_id']})
        assert code == 202,operation
        result = wait(http,operation['operation_id'])
    assert result['status'] == 'partial',result
    assert result['document_id'] and result['segments'] and result['frames']
    assert result['model_called'] is False and result['learned'] is False
    assert result['source_sha256'] == record['sha256']
    # Запуск той же попытки не делает повторное распознавание.
    with patch.object(video_learning,'_transcribe',side_effect=AssertionError('no replay')):
        code, second = http('POST','/v1/videos/start',{'job_id':record['job_id']})
        assert code == 202
        assert wait(http,second['operation_id'])['status'] == 'blocked'


def test_cached_operation_hidden_after_revoke(env,http):
    _record,operation = registered(env,http)
    coursebook.revoke_rights(env.db,env.rights,{'expected_version':1},str(uuid.uuid4()),'human')
    assert http('GET','/v1/videos/operations/'+operation)[0] == 403


def test_replacing_rights_does_not_reveal_old_result(env,http):
    _record,operation = registered(env,http)
    coursebook.grant_rights(env.db,{'source_scope':{'origin':env.origin},'effects':['read','retain'],
        'purpose':'новый узкий допуск','evidence_refs':['synthetic']},str(uuid.uuid4()),'human')
    assert http('GET','/v1/videos/operations/'+operation)[0] == 403


def test_no_model_without_exact_consent(env,http):
    record,_ = registered(env,http)
    for consent in (False,'true',1,None):
        code,_ = http('POST','/v1/videos/analyze',{'job_id':record['job_id'],'model_consent':consent})
        assert code == 403
    assert env.db.execute("SELECT count(*) FROM schema_events WHERE kind='video.model.started'").fetchone()[0] == 0


def test_cooperative_cancel_and_worker_shutdown(env,http):
    record,_ = registered(env,http)
    entered,done = threading.Event(),threading.Event()
    def process(_db,_job_id,*,cancel,progress):
        entered.set()
        assert cancel.wait(5)
        done.set()
        return {'status':'cancelled','model_called':False,'learned':False}
    with patch.object(video_learning,'start',side_effect=process):
        code,operation = http('POST','/v1/videos/start',{'job_id':record['job_id']})
        assert code == 202 and entered.wait(2)
        assert http('POST','/v1/videos/start',{'job_id':record['job_id']})[0] == 409
        code,reply = http('POST','/v1/videos/cancel',{'operation_id':operation['operation_id']})
        assert code == 200 and reply['status'] in {'cancelling','not_running'}
        assert wait(http,operation['operation_id'])['status'] == 'cancelled'
        assert done.is_set() and video_http.stop_worker()


def test_operations_cannot_be_read_by_machine(env,http):
    _record,operation = registered(env,http)
    assert http('GET','/v1/videos/operations/'+operation,'',role='machine')[0] == 403
