"""Тонкая связка системного диалога Tauri с существующими одноразовыми согласиями.

Вызывается только picker-ролью, чей секрет недоступен странице и модели.
Текст системного диалога строится из текущей редакции базы, не из параметров UI.
"""
from __future__ import annotations

import hashlib
import secrets
import threading
import time

from uchenik.store import connect
from uchenik.kb.errors import KbError
from uchenik.kb.ops import expired

_LOCK = threading.Lock()
_TICKETS = {}


def _current(db, challenge_id):
    approval = db.execute('SELECT * FROM kb_change_approvals WHERE public_id=?', (challenge_id,)).fetchone()
    if not approval or approval['status'] != 'open' or expired(approval['expires_utc']):
        raise KbError(409, 'STALE_APPROVAL', 'Согласие истекло или уже использовано. Открой правку заново.')
    change = db.execute('SELECT * FROM kb_changes WHERE id=?', (approval['change_id'],)).fetchone()
    if not change or change['status'] != 'pending' or change['version'] != approval['change_version'] or change['digest'] != approval['digest']:
        raise KbError(409, 'STALE_APPROVAL', 'Редакция изменилась. Открой её заново.')
    from uchenik.kb.changes import _guard_knowledge
    from uchenik.kb.registry import file_sha
    _guard_knowledge(db, change, 'change')
    if file_sha(change['target_rel']) != change['base_sha']:
        raise KbError(409, 'STALE_APPROVAL', 'Файл агента изменился. Нужна новая редакция.')
    return approval, change


def preview(payload):
    if set(payload) != {'challenge_id', 'nonce'}:
        raise KbError(400, 'VALIDATION_REQUIRED', 'Нужно одно подтверждение.')
    challenge_id = str(payload['challenge_id'])
    nonce = payload['nonce']
    if not isinstance(nonce, str) or not 1 <= len(nonce) <= 200:
        raise KbError(400, 'VALIDATION_REQUIRED', 'Подтверждение не подошло.')
    db = connect()
    try:
        approval, change = _current(db, challenge_id)
        if hashlib.sha256(nonce.encode()).hexdigest() != approval['nonce_hash']:
            raise KbError(403, 'FORBIDDEN', 'Подтверждение не подошло.')
        # Полный diff уже показан в окне Ученика. Системное окно закрепляет
        # получателя и отпечаток именно той же редакции.
        text = (f"Записать метод «{change['title']}» в файл {change['target_rel']}?\n\n"
                f"Редакция: {change['version']}\nSHA-256: {change['digest']}\n\n"
                "Содержимое правки показано в окне Ученика. После согласия потребуется «Применить». "
                "Без согласия настоящий файл не изменится. Telegram не используется.")
        ticket = secrets.token_urlsafe(32)
        with _LOCK:
            for key in list(_TICKETS):
                if _TICKETS[key]['until'] < time.monotonic():
                    _TICKETS.pop(key)
            if len(_TICKETS) >= 32:
                raise KbError(409, 'CONFLICT', 'Закрой прежние окна подтверждения.')
            _TICKETS[ticket] = dict(challenge_id=challenge_id, nonce=nonce, digest=approval['digest'],
                                    version=approval['change_version'], until=time.monotonic() + 300)
        return {'ticket': ticket, 'text': text}
    finally:
        db.close()


def authorize(payload):
    if set(payload) != {'ticket'}:
        raise KbError(400, 'VALIDATION_REQUIRED', 'Нужно системное подтверждение.')
    with _LOCK:
        ticket = _TICKETS.pop(str(payload['ticket']), None)
    if not ticket or ticket['until'] < time.monotonic():
        raise KbError(409, 'STALE_APPROVAL', 'Системное согласие истекло.')
    db = connect()
    try:
        _current(db, ticket['challenge_id'])
    finally:
        db.close()
    # Нативная кнопка подтверждает редакцию; отдельное системное окно — владельца.
    # Во время диалога не держим блокировку базы. После него всё проверяется заново.
    from uchenik.kb.os_confirm import confirm_owner
    allowed, _detail = confirm_owner('Разрешить запись показанной редакции в агента')
    if not allowed:
        return {'ok': False}
    db = connect()
    try:
        approval, _change = _current(db, ticket['challenge_id'])
        if approval['digest'] != ticket['digest'] or approval['change_version'] != ticket['version']:
            raise KbError(409, 'STALE_APPROVAL', 'Разрешена другая редакция.')
    finally:
        db.close()
    from uchenik.kb.trust import grant_os
    grant_os(ticket['challenge_id'], ticket['nonce'], ticket['digest'], ticket['version'])
    return {'ok': True}
