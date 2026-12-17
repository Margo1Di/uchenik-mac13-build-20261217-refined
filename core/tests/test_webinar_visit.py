"""Синтетические Chrome/CDP/media; реальные SQLite и durable расписание, без сети/модели."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import os
import tempfile
import threading
import uuid
from unittest.mock import Mock, patch

import pytest
from uchenik import browser, capture, coursebook, loopback, store, webinar_plan as plan, webinar_visit as visit
from uchenik.kb.errors import KbError

REAL_VISIT_PAGE = browser.visit_page
REAL_OPEN_VISIT = browser.open_visit


@pytest.fixture
def runtime():
    with tempfile.TemporaryDirectory(prefix='uchenik-visit-test-') as home, ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, UCHENIK_HOME=home, UCHENIK_VAULT='memory'))
        stack.enter_context(patch.object(plan, '_RUNTIME_HALT', threading.Event()))
        stack.enter_context(patch.object(plan, 'start_schedule_worker'))
        stack.enter_context(patch.object(plan, 'ZoneInfo', return_value=timezone.utc))
        clock = [datetime.now(timezone.utc) + timedelta(hours=1)]
        stack.enter_context(patch.object(plan, '_when', side_effect=lambda value: datetime.fromisoformat(value) if value else clock[0]))
        for obj, attr, value in [(coursebook, '_ACTIVE_SESSION', None), (capture, '_worker', None),
            (capture, '_selected_id', ''), (capture, '_selected_native', {}), (capture, '_lesson_binding', None),
            (loopback, '_thread', None), (loopback, '_binding', None)]:
            stack.enter_context(patch.object(obj, attr, value))
        native = {'hwnd': 10, 'pid': 20, 'created': 30}
        stack.enter_context(patch.object(capture, '_catalog', [{'kind': 'window', 'id': 'owned', 'title': 'Own', 'native': native}]))
        stack.enter_context(patch.object(capture, 'native_identity', return_value=native))
        video = stack.enter_context(patch.object(capture, 'start_recording', return_value={'status': 'starting'}))
        audio = stack.enter_context(patch.object(loopback, 'start_listen', return_value={'status': 'starting'}))
        spawn = stack.enter_context(patch.object(visit, '_spawn'))
        launch = stack.enter_context(patch.object(browser, 'open_visit'))
        stack.enter_context(patch.object(browser, 'close_visit'))
        binding = {'visit_id': '', 'native': native, 'window_id': 'owned', 'pid': 20,
                   'port': 9311, 'target_id': 'owned-target', 'cdp_window_id': 3}
        launch.side_effect = lambda identity, url: {**binding, 'visit_id': identity}
        page = {'id': 'owned-target', 'url': 'https://school.example/webinar/1',
                'webSocketDebuggerUrl': 'ws://127.0.0.1:9311/devtools/page/owned-target'}
        meta = {'url': page['url'], 'locked': False}
        inspect = stack.enter_context(patch.object(browser, 'visit_page', side_effect=lambda *a, **k: (page, dict(meta))))
        db = store.connect()
        yield {'db': db, 'clock': clock, 'video': video, 'audio': audio, 'launch': launch,
               'spawn': spawn, 'page': page, 'meta': meta, 'inspect': inspect, 'stack': stack}
        db.close()


def start(r, **extra):
    payload = {'url': r['page']['url'], 'minutes': 2, 'timezone': 'UTC', 'confirmation': True,
               'model_consent': False, 'system_audio_consent': False, 'player_consent': False, **extra}
    return visit.start_visit(r['db'], payload, 'human')['visit']


def prepare(r, row):
    visit.prepare_due_visits()
    r['spawn'].assert_called_once_with(row['id'])
    visit._open_worker(row['id'], False)


def test_create_without_ready_browser_or_window_and_narrow_scopes(runtime):
    r = runtime
    row = start(r)
    assert row['state'] == 'waiting_time'
    r['launch'].assert_not_called()
    rights = coursebook.rights_for(r['db'], row['url'], source_id=row['source_id'], lesson_id=row['lesson_id'])
    assert set(rights['effects']) == {'read', 'capture', 'retain', 'derived'}
    assert rights['source_scope']['source_ids'] == [row['source_id']]
    assert rights['source_scope']['lesson_ids'] == [row['lesson_id']]
    assert visit.visit_list(r['db'], 'human')['visits'][0]['id'] == row['id']
    prepare(r, row)
    assert visit.visit_status(r['db'], row['id'], 'human')['visit']['state'] == 'ready'
    r['video'].assert_not_called()


def test_due_dispatch_uses_existing_session_and_exact_owned_tab_once(runtime):
    r = runtime
    row = start(r)
    prepare(r, row)
    session = Mock()
    session.evaluate.side_effect = lambda expression, **kwargs: (
        {'url': row['url'], 'text': 'Обезличенный урок', 'locked': False}
        if expression == browser._EXTRACT else dict(r['meta']))
    with patch.object(browser, 'Cdp', return_value=session):
        assert len(plan.dispatch_due()) == 1
        assert plan.dispatch_due() == []
    assert visit.visit_status(r['db'], row['id'], 'human')['visit']['state'] == 'learning'
    r['video'].assert_called_once()
    r['audio'].assert_not_called()
    auth = plan.lessons()[0]['authorization']
    assert auth['browser_port'] == 9311 and auth['browser_target'] == 'owned-target'
    assert auth['owned_browser']['native'] == {'hwnd': 10, 'pid': 20, 'created': 30}


def test_future_uses_same_durable_path_no_browser_until_time(runtime):
    r = runtime
    due = r['clock'][0] + timedelta(hours=1)
    row = start(r, start_local=due.replace(tzinfo=None).isoformat())
    visit.prepare_due_visits()
    r['spawn'].assert_not_called()
    plan.recover_schedule_runs()
    assert visit.visit_status(r['db'], row['id'], 'human')['visit']['state'] == 'waiting_time'
    r['clock'][0] = due
    prepare(r, row)
    r['launch'].assert_called_once()


def test_wait_login_reads_no_content_capture_or_player_then_one_resume(runtime):
    r = runtime
    row = start(r)
    r['meta'].update(locked=True, url='https://login.example/signin')
    prepare(r, row)
    assert visit.visit_status(r['db'], row['id'], 'human')['visit']['state'] == 'waiting_login'
    assert plan.dispatch_due() == []
    r['video'].assert_not_called()
    r['meta'].update(locked=False, url=row['url'])
    visit.resume_visit(r['db'], row['id'], {'confirmation': True}, 'human')
    visit._open_worker(row['id'], True)
    r['launch'].assert_called_once()
    assert visit.visit_status(r['db'], row['id'], 'human')['visit']['state'] == 'ready'
    with pytest.raises(KbError):
        visit.resume_visit(r['db'], row['id'], {'confirmation': True}, 'human')


def test_resume_with_form_still_present_fails_closed_without_second_prompt(runtime):
    r = runtime
    row = start(r)
    r['meta']['locked'] = True
    prepare(r, row)
    visit.resume_visit(r['db'], row['id'], {'confirmation': True}, 'human')
    visit._open_worker(row['id'], True)
    assert visit.visit_status(r['db'], row['id'], 'human')['visit']['state'] == 'blocked'
    assert plan.dispatch_due() == []
    r['video'].assert_not_called()


@pytest.mark.parametrize('kind', ['revoke', 'cancel', 'redirect', 'window'])
def test_revocation_cancel_redirect_lost_window_never_capture(runtime, kind):
    r = runtime
    row = start(r)
    if kind == 'revoke':
        rights = r['db'].execute('SELECT id FROM learning_rights').fetchone()['id']
        coursebook.revoke_rights(r['db'], rights, {'expected_version': 1}, str(uuid.uuid4()), 'human')
    if kind == 'cancel':
        visit.cancel_visit(r['db'], row['id'], {'confirmation': True}, 'human')
    if kind == 'redirect':
        r['meta']['url'] = 'https://school.example/other'
        r['stack'].enter_context(patch.object(visit.time, 'monotonic', side_effect=[0, 20]))
    if kind == 'window':
        r['inspect'].side_effect = ValueError('Окно потеряно')
    visit.prepare_due_visits()
    if kind != 'cancel':
        visit._open_worker(row['id'], False)
    plan.dispatch_due()
    r['video'].assert_not_called()
    if kind == 'revoke':
        r['launch'].assert_not_called()


def test_open_failure_and_restart_of_inflight_visit_never_relaunch(runtime):
    r = runtime
    row = start(r)
    visit.prepare_due_visits()
    with patch.object(plan, '_RUNTIME_OWNER', 'new-process'):
        plan.recover_schedule_runs()
        visit.prepare_due_visits()
        assert visit.visit_status(r['db'], row['id'], 'human')['visit']['state'] == 'unknown'
        plan.dispatch_due()
    r['spawn'].assert_called_once()
    r['video'].assert_not_called()


def test_launcher_failure_is_terminal_and_not_retried(runtime):
    r = runtime
    row = start(r)
    visit.prepare_due_visits()
    r['launch'].side_effect = OSError('synthetic')
    visit._open_worker(row['id'], False)
    visit.prepare_due_visits()
    plan.dispatch_due()
    r['spawn'].assert_called_once()
    assert visit.visit_status(r['db'], row['id'], 'human')['visit']['state'] == 'blocked'
    r['video'].assert_not_called()


def test_durable_launch_claim_failure_has_no_browser_effect(runtime):
    r = runtime
    start(r)
    with patch.object(plan, '_save', side_effect=OSError('disk-full')):
        with pytest.raises(OSError):
            visit.prepare_due_visits()
    r['spawn'].assert_not_called()
    r['launch'].assert_not_called()


def test_human_only_and_separate_confirmation(runtime):
    r = runtime
    with pytest.raises(KbError):
        visit.start_visit(r['db'], {}, 'machine')
    with pytest.raises(KbError):
        start(r, confirmation=False)
    with pytest.raises(KbError):
        start(r, model_consent='yes')
    assert plan.lessons() == []


def test_player_prepared_only_by_consent_and_runtime_play_has_durable_claim(runtime):
    r = runtime
    row = start(r, player_consent=True)
    with patch.object(plan, '_prepare_player', return_value='one-play') as player:
        prepare(r, row)
    player.assert_called_once_with(r['page'], row['url'])
    session = Mock()
    session.evaluate.side_effect = lambda expression, **kwargs: (
        {'url': row['url'], 'text': 'Урок', 'locked': False} if expression == browser._EXTRACT else dict(r['meta']))
    def play(_session, _auth):
        assert plan.lessons()[0]['execution']['state'] == 'dispatching'
        raise ValueError('autoplay declined')
    with patch.object(browser, 'Cdp', return_value=session), patch.object(plan, '_start_prepared_player', side_effect=play) as start_player:
        plan.dispatch_due()
        plan.dispatch_due()
    start_player.assert_called_once()
    r['video'].assert_not_called()


def test_end_time_finishes_existing_runtime_without_model_by_default(runtime):
    r = runtime
    row = start(r)
    prepare(r, row)
    with patch.object(plan, '_connect_execution_source', return_value=None):
        plan.dispatch_due()
    r['clock'][0] += timedelta(minutes=2)
    with patch('uchenik.program.finish_webinar', return_value={'saved': True, 'status': 'partial'}) as finish:
        plan.dispatch_due()
    assert finish.call_args.kwargs['allow_understanding'] is False
    assert visit.visit_status(r['db'], row['id'], 'human')['visit']['state'] == 'completed'


def test_owned_binding_rejects_other_pid_window_target_and_extra_tabs(runtime):
    r = runtime
    binding = {'visit_id': 'binding-test', 'native': {'hwnd': 10, 'pid': 20, 'created': 30},
               'window_id': 'owned', 'pid': 20, 'port': 9311, 'target_id': 'owned-target', 'cdp_window_id': 3}
    proc = Mock(pid=20)
    proc.poll.return_value = None
    session = Mock()
    session.call.return_value = {'result': {'windowId': 3}}
    session.evaluate.return_value = dict(r['meta'])
    with patch.object(browser, '_VISIT_PROCESSES', {'binding-test': proc}), \
         patch.object(browser, '_visit_native', return_value={'id': 'owned', 'native': binding['native']}), \
         patch.object(browser, '_page_list', return_value=[r['page']]) as pages, \
         patch.object(browser, 'Cdp', return_value=session):
        assert REAL_VISIT_PAGE(binding)[1] == r['meta']
        for bad in ([{**r['page'], 'id': 'other'}], [r['page'], r['page']]):
            pages.return_value = bad
            with pytest.raises(ValueError):
                REAL_VISIT_PAGE(binding)
        pages.return_value = [r['page']]
        session.call.return_value = {'result': {'windowId': 99}}
        with pytest.raises(ValueError):
            REAL_VISIT_PAGE(binding)
        session.call.return_value = {'result': {'windowId': 3}}
        proc.poll.return_value = 0
        with pytest.raises(ValueError):
            REAL_VISIT_PAGE(binding)
        proc.poll.return_value = None
        proc.pid = 21
        with pytest.raises(ValueError):
            REAL_VISIT_PAGE(binding)
    with patch.object(capture, 'list_sources', return_value={'sources': [
             {'kind': 'window', 'id': 'one', 'native': binding['native']},
             {'kind': 'window', 'id': 'two', 'native': binding['native']}]}):
        with pytest.raises(ValueError):
            browser._visit_native(20)


def test_launcher_creates_browser_without_existing_window_and_proves_endpoint(runtime):
    from pathlib import Path
    r = runtime
    native = {'hwnd': 10, 'pid': 20, 'created': 30}
    page = {**r['page'], 'url': 'about:blank'}
    process = Mock(pid=20)
    process.poll.return_value = None
    session = Mock()
    commands = []
    def launch(args, **kwargs):
        commands.extend(args)
        folder = Path(next(arg.split('=', 1)[1] for arg in args if arg.startswith('--user-data-dir=')))
        (folder / 'DevToolsActivePort').write_text('9311\n/devtools/browser/own-browser', encoding='ascii')
        return process
    def call(method, params=None):
        if method == 'Browser.getBrowserCommandLine':
            return {'result': {'arguments': commands}}
        if method == 'Browser.getWindowForTarget':
            return {'result': {'windowId': 3}}
        if method == 'Page.navigate':
            assert params == {'url': r['page']['url']}
            assert '--uchenik-visit-new' in commands
            return {'result': {}}
        raise AssertionError(method)
    session.call.side_effect = call
    with patch.object(browser, 'find_browser', return_value=('C:/Chrome/chrome.exe', 'Chrome')), \
         patch.object(browser, 'quiet_popen', side_effect=launch) as popen, \
         patch.object(browser, '_page_list', return_value=[page]), \
         patch.object(browser, '_visit_native', return_value={'id': 'owned', 'native': native}), \
         patch.object(browser, 'Cdp', return_value=session):
        binding = REAL_OPEN_VISIT('new', r['page']['url'])
    popen.assert_called_once()
    assert '--new-window' in commands and commands[-1] == 'about:blank'
    assert '--remote-debugging-address=127.0.0.1' in commands
    assert binding['target_id'] == 'owned-target' and binding['native'] == native
    assert binding['pid'] == 20 and binding['port'] == 9311


def test_lost_owning_process_never_attaches_existing_browser(runtime):
    r = runtime
    process = Mock(pid=20)
    process.poll.return_value = 0
    with patch.object(browser, 'find_browser', return_value=('C:/Chrome/chrome.exe', 'Chrome')), \
         patch.object(browser, 'quiet_popen', return_value=process), \
         patch.object(browser, 'Cdp') as cdp:
        with pytest.raises(ValueError):
            REAL_OPEN_VISIT('lost', r['page']['url'])
    cdp.assert_not_called()


def test_cancel_and_revoke_after_browser_ready_block_source_and_capture(runtime):
    r = runtime
    row = start(r)
    prepare(r, row)
    rights = r['db'].execute('SELECT id FROM learning_rights').fetchone()['id']
    coursebook.revoke_rights(r['db'], rights, {'expected_version': 1}, str(uuid.uuid4()), 'human')
    with patch.object(plan, '_connect_execution_source') as content:
        plan.dispatch_due()
        plan.dispatch_due()
    content.assert_not_called()
    r['video'].assert_not_called()


@pytest.mark.skipif(os.environ.get('UCHENIK_TEST_LIVE_BROWSER') != '1',
                    reason='Отдельная локальная проверка настоящего браузера, без capture/ASR/модели')
def test_live_local_owned_browser(tmp_path, monkeypatch):
    """Настоящие Popen/CDP/HWND, только искусственная страница на loopback."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import time
    if os.name != 'nt' or browser.find_browser() is None:
        pytest.skip('Нужны Windows и уже установленный Chrome/Edge')
    monkeypatch.setenv('UCHENIK_HOME', str(tmp_path))
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = ('<!doctype html><meta charset=utf-8><title>Synthetic webinar</title>'
                    '<main>Обезличенный локальный урок. Без модели и записи.</main>').encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *_):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    binding = None
    try:
        url = f'http://127.0.0.1:{server.server_port}/webinar'
        binding = REAL_OPEN_VISIT('live-local-' + uuid.uuid4().hex, url)
        deadline = time.monotonic() + 15
        while True:
            page, meta = REAL_VISIT_PAGE(binding)
            if meta['url'] == url:
                break
            assert time.monotonic() < deadline
            time.sleep(0.2)
        assert meta == {'url': url, 'locked': False}
        assert page['id'] == binding['target_id']
        assert binding['native']['pid'] == binding['pid']
        assert capture.native_identity(binding['native']) == binding['native']
    finally:
        if binding:
            process = browser._VISIT_PROCESSES[binding['visit_id']]
            try:
                browser.close_visit(binding)
            except RuntimeError:
                pass  # Browser.close может закрыть CDP до ответа.
            process.wait(timeout=15)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_opening_does_not_hold_schedule_lock(runtime):
    r = runtime
    row = start(r)
    original_launch = r['launch'].side_effect
    def launch(identity, url):
        acquired = threading.Event()
        def other_thread():
            with plan._LOCK:
                acquired.set()
        other = threading.Thread(target=other_thread, daemon=True)
        other.start()
        assert acquired.wait(2), 'browser launcher held global schedule lock'
        other.join(timeout=2)
        return original_launch(identity, url)
    r['launch'].side_effect = launch
    prepare(r, row)


def test_cancel_during_opening_never_binds_or_captures(runtime):
    r = runtime
    row = start(r)
    original_launch = r['launch'].side_effect
    def launch(identity, url):
        visit.cancel_visit(r['db'], identity, {'confirmation': True}, 'human')
        return original_launch(identity, url)
    r['launch'].side_effect = launch
    prepare(r, row)
    plan.dispatch_due()
    r['video'].assert_not_called()
    assert visit.visit_status(r['db'], row['id'], 'human')['visit']['state'] == 'stopped'


def test_redirect_at_deadline_never_enables_model_summary(runtime):
    r = runtime
    row = start(r, model_consent=True)
    prepare(r, row)
    with patch.object(plan, '_connect_execution_source', return_value=None):
        plan.dispatch_due()
    r['clock'][0] += timedelta(minutes=2)
    r['meta']['url'] = 'https://school.example/unrelated'
    with patch('uchenik.program.finish_webinar', return_value={'saved': True, 'status': 'partial'}) as finish:
        plan.dispatch_due()
    assert finish.call_args.kwargs['allow_understanding'] is False
    assert visit.visit_status(r['db'], row['id'], 'human')['visit']['state'] == 'stopped'


def test_waiting_login_expires_without_capture(runtime):
    r = runtime
    row = start(r)
    r['meta']['locked'] = True
    prepare(r, row)
    r['clock'][0] += timedelta(minutes=2)
    visit.prepare_due_visits()
    plan.dispatch_due()
    assert visit.visit_status(r['db'], row['id'], 'human')['visit']['state'] == 'blocked'
    r['video'].assert_not_called()
