"""Human-only HTTP-адаптер файлового видео; тяжёлая работа вне HTTP-потока."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import threading
import uuid

from uchenik import video_learning as video
from uchenik.kb.errors import KbError
from uchenik.kb.ops import human_only, only
from uchenik.paths import data_dir
from uchenik.store import connect

_LOCK = threading.RLock()
_OPERATIONS = {}


@dataclass
class Operation:
    home: Path
    source_id: str
    rights_id: str
    action: str
    state: str = 'working'
    progress: dict = field(default_factory=dict)
    result: dict = field(default_factory=dict)
    cancel: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None


def _view(operation):
    return {'status': operation.state, 'action': operation.action,
            'progress': video.bounded_view(operation.progress), 'result': video.bounded_view(operation.result),
            'preview': True}


def launch(action, payload, actor):
    human_only(actor)
    fields = {'import': {'grant', 'source_id'}, 'start': {'job_id'}, 'analyze': {'job_id', 'model_consent'}}
    if action not in fields:
        raise KbError(404, 'NOT_FOUND', 'Нет такого действия с видео.')
    only(payload, fields[action])
    if set(payload) != fields[action] or any(not isinstance(payload.get(k), str) or not payload[k]
                                            for k in fields[action] - {'model_consent'}):
        raise KbError(400, 'VALIDATION_REQUIRED', 'Выбери видео в системном окне Ученика.')
    if action == 'analyze' and payload['model_consent'] is not True:
        raise KbError(403, 'PERMISSION_REQUIRED', 'Нужно отдельное разрешение на передачу текста и слайдов модели.')
    db = connect()
    try:
        if action == 'import':
            source_id = payload['source_id']
        else:
            record = video.status(db, payload['job_id'])
            if not record.get('source_id') or record['status'] in {'blocked', 'interrupted'}:
                raise KbError(409, 'SOURCE_FORBIDDEN', 'Материал недоступен. Автоматический повтор не запускается.')
            source_id = record['source_id']
        pinned = video._source(db, source_id, {'read', 'retain'})
    except ValueError:
        raise KbError(403, 'SOURCE_FORBIDDEN', 'Проверь разрешение на этот материал.') from None
    finally:
        db.close()
    with _LOCK:
        if any(op.state == 'working' for op in _OPERATIONS.values()):
            raise KbError(409, 'CONFLICT', 'Другое видео ещё обрабатывается. Дождись завершения или остановки.')
        # Ограничен только процессный журнал; файлы и результаты в SQLite не удаляются.
        while len(_OPERATIONS) >= 64:
            _OPERATIONS.pop(next(iter(_OPERATIONS)))
        operation_id = str(uuid.uuid4())
        operation = Operation(home=data_dir(), source_id=source_id, rights_id=pinned['rights_id'], action=action)
        _OPERATIONS[operation_id] = operation
        def progress(value):
            with _LOCK:
                operation.progress = dict(value)
        def worker():
            db = None
            try:
                if data_dir() != operation.home or operation.cancel.is_set():
                    result = {'status': 'cancelled', 'model_called': False, 'learned': False}
                else:
                    db = connect()
                    if action == 'import':
                        result = video.register(db, payload['grant'], source_id,
                                                cancel=operation.cancel, progress=progress)
                    elif action == 'start':
                        result = video.start(db, payload['job_id'], cancel=operation.cancel, progress=progress)
                    else:
                        result = video.learn(db, payload['job_id'], model_consent=True, cancel=operation.cancel)
                with _LOCK:
                    operation.result = result
                    operation.state = 'done'
            except Exception:
                with _LOCK:
                    operation.result = {'status': 'unknown', 'automatic_retry': False,
                                        'error': 'VIDEO_OPERATION_FAILED', 'model_called': None, 'learned': False}
                    operation.state = 'done'
            finally:
                if db is not None:
                    db.close()
        operation.thread = threading.Thread(target=worker, name='uchenik-file-video', daemon=True)
        operation.thread.start()
        return {'operation_id': operation_id, 'status': 'working', 'model_called': False}


def operation_status(operation_id, actor):
    human_only(actor)
    with _LOCK:
        operation = _OPERATIONS.get(operation_id)
        if operation is None or operation.home != data_dir():
            raise KbError(404, 'NOT_FOUND', 'Этот запуск не найден. Прерванную работу автоматически не повторяем.')
        source_id = operation.source_id
    db = connect()
    try:
        # Даже cached расшифровка не выдаётся после отзыва прав.
        video._source(db, source_id, {'read', 'retain'}, expected=operation.rights_id)
        with _LOCK:
            return _view(operation)
    except ValueError:
        raise KbError(403, 'SOURCE_FORBIDDEN', 'Разрешение на материал отозвано.') from None
    finally:
        db.close()


def cancel_operation(payload, actor):
    human_only(actor)
    only(payload, {'operation_id'})
    with _LOCK:
        operation = _OPERATIONS.get(str(payload.get('operation_id') or ''))
        if operation is None or operation.home != data_dir():
            raise KbError(404, 'NOT_FOUND', 'Этот запуск не найден.')
        operation.cancel.set()
        return {'status': 'cancelling' if operation.state == 'working' else 'not_running',
                'model_called': None if operation.action == 'analyze' else False}


def stop_worker(timeout=5):
    with _LOCK:
        operations = list(_OPERATIONS.values())
        for op in operations:
            op.cancel.set()
    import time
    deadline = time.monotonic() + timeout
    for op in operations:
        if op.thread and op.thread.is_alive():
            op.thread.join(max(0, deadline-time.monotonic()))
    return all(not op.thread or not op.thread.is_alive() for op in operations)
