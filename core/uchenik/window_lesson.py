"""Локальное занятие без ссылки: точная привязка к выбранному окну, не URL."""
from __future__ import annotations

import hashlib
import json
import uuid

from uchenik.kb.errors import KbError, ok_body
from uchenik.kb.ops import human_only, only


def create_window_lesson(db, payload: dict, actor: str) -> dict:
    human_only(actor)
    only(payload, {'window_id'})
    from uchenik import capture
    from uchenik.coursebook import save_lessons
    from uchenik.lifecycle import append_event
    from uchenik.store import now

    window_id = str(payload.get('window_id') or '')
    listing = capture.list_sources()
    row = next((item for item in listing.get('sources', [])
                if item.get('id') == window_id and item.get('kind') == 'window'), None)
    if row is None:
        raise KbError(409, 'CONFLICT', 'Выбранное окно больше недоступно. Обнови список окон.')
    capture.select_source(window_id)
    selected, native = capture.selected_identity()
    if selected != window_id or not native or capture.native_identity(native) != native:
        raise KbError(409, 'CONFLICT', 'Окно изменилось. Выбери его заново.')
    source_id, lesson_id = str(uuid.uuid4()), str(uuid.uuid4())
    origin = 'window:' + source_id
    title = row['title']
    lesson = {'id': lesson_id, 'url': origin, 'title': title, 'state': 'available',
              'metadata_only': True, 'downloaded': False, 'parts': [],
              'reason': 'Локальное окно выбрано человеком; содержимое ещё не записывалось.'}
    db.execute("INSERT INTO learning_sources(id,origin,title,type,state,version,created_utc) VALUES (?,?,?,'meeting','draft',1,?)",
               (source_id, origin, title, now()))
    save_lessons(db, origin, [lesson])
    append_event(db, 'window.source:' + source_id, 'window.source.bound', {
        'source_id': source_id, 'lesson_id': lesson_id, 'window_id': window_id,
        'native_sha256': _digest(native)})
    db.commit()
    return ok_body('Окно связано с занятием. Запись ещё не начата.',
                   {'id': source_id, 'origin': origin, 'lesson': lesson})


def _digest(native: dict) -> str:
    return hashlib.sha256(json.dumps(native, sort_keys=True).encode()).hexdigest()


def check_window_binding(db, source_id: str, lesson_id: str, window_id: str, native: dict) -> None:
    row = db.execute("SELECT body FROM schema_events WHERE stream=? AND kind='window.source.bound' ORDER BY id DESC LIMIT 1",
                     ('window.source:' + source_id,)).fetchone()
    bound = json.loads(row['body']) if row else {}
    if (bound.get('lesson_id') != lesson_id or bound.get('window_id') != window_id
            or bound.get('native_sha256') != _digest(native)):
        raise KbError(409, 'CONFLICT', 'Разрешение относится к другому окну. Подтверди новое занятие.')
