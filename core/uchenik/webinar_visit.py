"""Human-only посещение точной ссылки через существующее расписание/capture.

Никаких моделей, credentials, кликов по кнопкам или нового media backend.
Durable claim браузера и штатный claim dispatch сделаны до каждого эффекта.
"""
from __future__ import annotations

import threading
import time
import uuid
from datetime import timedelta, timezone

from uchenik import browser, coursebook, webinar_plan as plan
from uchenik.kb.errors import KbError
from uchenik.kb.ops import human_only, only

_TERMINAL = {'completed', 'stopped', 'blocked', 'unknown', 'cancelled'}
_THREADS = {}
_THREAD_LOCK = threading.Lock()


def _get(identity):
    items, item = plan._one(identity)
    if not item.get('visit'):
        raise KbError(404, 'NOT_FOUND', 'Такого посещения нет.')
    return items, item


def _state(item):
    visit, execution = item['visit'], item.get('execution') or {}
    if execution:
        return {'dispatching': 'ready', 'running': 'learning', 'finishing': 'learning',
                'completed': 'completed', 'stopped': 'stopped', 'blocked': 'blocked',
                'unknown': 'unknown'}.get(execution.get('state'), 'unknown')
    if item.get('cancel_requested'):
        return 'stopped'
    return visit['state']


def _view(item):
    visit = item['visit']
    state = _state(item)
    messages = {'waiting_time': 'Ждёт назначенного времени. Приложение должно оставаться открытым.',
        'opening': 'Открывает собственное окно браузера.',
        'waiting_login': 'Войди или введи имя в открытом браузере, затем нажми «Я вошёл». Пароль Ученик не читает.',
        'ready': 'Страница и собственное окно проверены. Запускает занятие.',
        'learning': 'Занятие запущено. Доступность звука и кадров проверяется отдельно.',
        'completed': 'Занятие завершено. Расшифровка и модельный конспект — разные результаты.',
        'stopped': 'Посещение остановлено.', 'blocked': 'Посещение заблокировано; автоматически повторяться не будет.',
        'unknown': 'Прежний запуск не подтверждён. Автоповтора нет.'}
    result = {'id': item['id'], 'schedule_id': item['id'], 'state': state,
        'message': messages.get(state, state), 'url': item['authorization']['lesson_url'],
        'source_id': item['source_id'], 'lesson_id': item['authorization']['lesson_id'],
        'session_id': (item.get('execution') or {}).get('session_id'),
        'start_at': item['start_utc'], 'end_at': item['end_utc'],
        'model_consent': item['authorization']['understanding_consent'],
        'system_audio_consent': item['authorization']['system_audio_consent'],
        'player_consent': item['authorization'].get('player_consent', False),
        'requires_open_application': True}
    if state == 'blocked' and visit.get('message'):
        result['message'] = visit['message']
    return result


def visit_list(db, actor):
    human_only(actor)
    return {'ok': True, 'visits': [_view(item) for item in plan.lessons() if item.get('visit')]}


def visit_status(db, identity, actor):
    human_only(actor)
    with plan._LOCK:
        _, item = _get(identity)
        return {'ok': True, 'visit': _view(item)}


def start_visit(db, payload, actor):
    human_only(actor)
    only(payload, {'url', 'start_local', 'timezone', 'minutes', 'confirmation',
                   'model_consent', 'system_audio_consent', 'player_consent'})
    if payload.get('confirmation') is not True:
        raise KbError(400, 'VALIDATION_REQUIRED', 'Подтверди запись, локальное хранение и создание производных материалов этого занятия.')
    for flag in ('model_consent', 'system_audio_consent', 'player_consent'):
        if type(payload.get(flag, False)) is not bool:
            raise KbError(400, 'VALIDATION_REQUIRED', 'Для звука, плеера и модели нужен отдельный выбор.')
    minutes = payload.get('minutes')
    if type(minutes) is not int or not 1 <= minutes <= 1440:
        raise KbError(400, 'VALIDATION_REQUIRED', 'Укажи длительность от 1 до 1440 минут.')
    url = str(payload.get('url') or '').strip()
    origin = coursebook._origin(url)
    # create_source дополнительно отвергает секретные query/fragment до записи.
    tz = str(payload.get('timezone') or 'UTC')
    now = plan._when(None)
    local = payload.get('start_local')
    if local:
        start = plan._aware(str(local), tz, None)
        if start <= now:
            raise KbError(400, 'VALIDATION_REQUIRED', 'Время старта должно быть в будущем; для старта сейчас оставь его пустым.')
    else:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        try:
            start = now.astimezone(ZoneInfo(tz))
        except ZoneInfoNotFoundError as exc:
            raise KbError(400, 'VALIDATION_REQUIRED', 'Такого часового пояса нет.') from exc
        local = start.replace(tzinfo=None).isoformat()
    expiry = plan._stamp(start.astimezone(timezone.utc) + timedelta(minutes=minutes + 15))
    source = coursebook.create_source(db, {'type': 'browser', 'origin': origin,
        'lesson_url': url, 'title': 'Вебинар'}, str(uuid.uuid4()), actor)['data']
    effects = ['read', 'capture', 'retain', 'derived']
    if payload.get('model_consent'):
        effects += ['infer', 'external_model']
    coursebook.grant_rights(db, {'source_scope': {'origin': origin,
        'source_ids': [source['id']], 'lesson_ids': [source['lesson']['id']]},
        'effects': effects, 'purpose': 'Подтверждённое человеком посещение одного вебинара',
        'evidence_refs': ['human:webinar-visit-confirmation:' + source['id']],
        'expires_at': expiry}, str(uuid.uuid4()), actor)
    with plan._LOCK:
        item = plan.add_lesson({'local': local, 'tz': tz, 'minutes': minutes, 'fold': start.fold,
            'join_after': minutes, 'source_id': source['id']})
        plan.authorize_execution(db, item['id'], {'expected_version': item['version'],
            'lesson_id': source['lesson']['id'], 'prepare_browser': True,
            'confirmation': True, 'system_audio_consent': payload.get('system_audio_consent', False),
            'understanding_consent': payload.get('model_consent', False),
            'player_consent': payload.get('player_consent', False)}, actor)
        items, item = plan._one(item['id'])
        item['visit'] = {'state': 'waiting_time', 'created_utc': plan._stamp(now)}
        item['version'] += 1
        plan._save(items)
        result = {'ok': True, 'visit': _view(item)}
    plan.start_schedule_worker()
    return result


def resume_visit(db, identity, payload, actor):
    human_only(actor)
    only(payload, {'confirmation'})
    if payload.get('confirmation') is not True:
        raise KbError(400, 'VALIDATION_REQUIRED', 'Подтверди, что вошёл на площадке.')
    with plan._LOCK:
        items, item = _get(identity)
        visit = item['visit']
        if (_state(item) != 'waiting_login' or visit.get('resume_claimed')
                or visit.get('owner') != plan._RUNTIME_OWNER):
            raise KbError(409, 'CONFLICT', 'Это посещение не ожидает подтверждения входа; повторный запуск запрещён.')
        _check_pending(db, item)
        visit.update(state='opening', resume_claimed=True)
        item['version'] += 1
        plan._save(items)  # До перепроверки/плеера; повтор подтверждения не повторяет эффект.
    _spawn(identity, resume=True)
    return visit_status(db, identity, actor)


def cancel_visit(db, identity, payload, actor):
    human_only(actor)
    only(payload, {'confirmation'})
    if payload.get('confirmation') is not True:
        raise KbError(400, 'VALIDATION_REQUIRED', 'Подтверди остановку этого посещения.')
    with plan._LOCK:
        _, item = _get(identity)
        plan.cancel_lesson(identity, item['version'])
    return visit_status(db, identity, actor)


def _check_pending(db, item):
    auth = item['authorization']
    if (plan._RUNTIME_HALT.is_set() or not plan._authorization_valid(item, auth, plan._when(None))
            or plan._when(None) >= plan._parse(item['end_utc']) or item.get('execution')):
        raise ValueError('Условия посещения изменились или время закончилось.')
    source = db.execute('SELECT * FROM learning_sources WHERE id=?', (auth['source_id'],)).fetchone()
    lesson = db.execute('SELECT * FROM learning_lessons WHERE id=?', (auth['lesson_id'],)).fetchone()
    needed = {'read', 'capture', 'retain', 'derived'}
    if auth['understanding_consent']:
        needed |= {'infer', 'external_model'}
    rights = coursebook.rights_for(db, source['origin'], source_id=source['id'], lesson_id=auth['lesson_id']) if source else None
    if (not source or not lesson or lesson['url'] != auth['lesson_url']
            or lesson['state'] in {'locked', 'unknown'} or not rights
            or rights['id'] != auth['rights_id'] or not needed <= set(rights['effects'])):
        raise ValueError('Права на точное занятие изменились. Захват не разрешён.')
    return auth


def _update(identity, **fields):
    with plan._LOCK:
        items, item = _get(identity)
        item['visit'].update(fields)
        item['version'] += 1
        plan._save(items)


def _open_worker(identity, resume):
    from uchenik.store import connect
    db = connect()
    binding = None
    try:
        with plan._LOCK:
            _, item = _get(identity)
            auth = _check_pending(db, item)
            binding = item['visit'].get('browser')
        if not resume:
            binding = browser.open_visit(identity, auth['lesson_url'])
            _update(identity, browser=binding)
        # Только URL и наличие формы, без текста страницы/значений/скриншотов.
        deadline = time.monotonic() + 15
        while True:
            with plan._LOCK:
                _, item = _get(identity)
                auth = _check_pending(db, item)
            page, meta = browser.visit_page(binding, allow_login=True)
            if meta.get('locked'):
                if resume:
                    raise ValueError('Вход ещё не завершён. Повторных действий с формой Ученик не выполняет.')
                _update(identity, state='waiting_login')
                return
            if meta.get('url') == auth['lesson_url']:
                break
            if time.monotonic() >= deadline:
                raise ValueError('Редирект за пределы точной ссылки. Чтение и запись не начинались.')
            plan._RUNTIME_HALT.wait(0.2)
        token = plan._prepare_player(page, auth['lesson_url']) if auth.get('player_consent') else None
        # Финальная повторная проверка URL, окна, согласия и прав после подготовки.
        _, meta = browser.visit_page(binding)
        if meta['url'] != auth['lesson_url']:
            raise ValueError('Страница изменилась до запуска.')
        with plan._LOCK:
            items, item = _get(identity)
            auth = _check_pending(db, item)
            auth.update(owned_browser=binding, browser_port=binding['port'],
                browser_target=binding['target_id'], native=binding['native'], window_id=binding['window_id'])
            if token:
                auth['player_token'] = token
            item['visit']['state'] = 'ready'
            item['version'] += 1
            plan._save(items)
    except Exception as exc:
        # Никакой traceback/URL формы/введённых значений в UI.
        message = str(exc) if isinstance(exc, ValueError) else 'Не удалось подготовить собственное окно. Автоповтора нет.'
        _update(identity, state='blocked', message=message)
    finally:
        db.close()


def _spawn(identity, *, resume=False):
    def work():
        try:
            _open_worker(identity, resume)
        finally:
            with _THREAD_LOCK:
                _THREADS.pop(identity, None)
    with _THREAD_LOCK:
        # Старый worker мог только что отдать waiting_login и ещё закрывает db.
        old = _THREADS.get(identity)
        if old is not None and old.is_alive():
            def after():
                old.join()
                _spawn(identity, resume=resume)
            threading.Thread(target=after, daemon=True, name='uchenik-visit-resume').start()
            return
        thread = threading.Thread(target=work, daemon=True, name='uchenik-visit')
        _THREADS[identity] = thread
        thread.start()


def prepare_due_visits():
    """Короткий проход scheduler: не держит lock во время открытия Chrome/CDP."""
    for snapshot in plan.lessons():
        visit = snapshot.get('visit')
        if not visit:
            continue
        state = _state(snapshot)
        if state == 'waiting_time' and plan._when(None) >= plan._parse(snapshot['start_utc']):
            with plan._LOCK:
                items, item = _get(snapshot['id'])
                if _state(item) != 'waiting_time':
                    continue
                if plan._when(None) >= plan._parse(item['end_utc']):
                    item['visit'].update(state='blocked', message='Время занятия закончилось. Повтора нет.')
                else:
                    item['visit'].update(state='opening', owner=plan._RUNTIME_OWNER)
                item['version'] += 1
                plan._save(items)  # Claim BEFORE launcher, включая failure/перезапуск.
            if item['visit']['state'] == 'opening':
                _spawn(item['id'])
        elif state in {'waiting_login', 'ready'} and plan._when(None) >= plan._parse(snapshot['end_utc']):
            _update(snapshot['id'], state='blocked', message='Время занятия закончилось. Захват не начинался.')
        # Закрывается только проверенное собственное окно; при утере binding — не kill.
        if (state in _TERMINAL and visit.get('browser') and not visit.get('close_claimed')
                and visit.get('owner') == plan._RUNTIME_OWNER):
            _update(snapshot['id'], close_claimed=True)
            def close(binding=visit['browser']):
                try:
                    browser.close_visit(binding)
                except Exception:
                    pass  # Не закрываем чужое окно и не повторяем неопределённый эффект.
            threading.Thread(target=close, daemon=True, name='uchenik-visit-close').start()


def recover_visits(items):
    """Вызывается под scheduler lock. Будущее сохраняется, прежний эффект — unknown."""
    changed = False
    for item in items:
        visit = item.get('visit')
        if visit and visit['state'] in {'opening', 'waiting_login', 'ready'} and visit.get('owner') != plan._RUNTIME_OWNER:
            visit.update(state='unknown', message='Предыдущий процесс остановлен. Повтора нет.')
            # Не позволить старой готовой authorization войти в dispatch после restart.
            item['authorization'].pop('owned_browser', None)
            item['version'] += 1
            changed = True
    return changed
