"""Локальное согласие: системное окно заменено заглушкой, файлы только вымышленные."""
import json
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

from uchenik.kb.changes import outcome, apply_change
from uchenik.kb.errors import KbError
from uchenik.kb.local_approval import preview, authorize, _TICKETS
from uchenik.kb.proposals import challenge, confirm
from uchenik.learn import import_files
from uchenik.store import connect


def key():
    return str(uuid.uuid4())


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    monkeypatch.setenv('UCHENIK_HOME', str(tmp_path / 'data'))
    monkeypatch.setenv('UCHENIK_AGENT_HOME', str(tmp_path / 'agents'))
    writer = tmp_path / 'agents/.claude/agents/writer.md'
    writer.parent.mkdir(parents=True)
    writer.write_text('# Писатель\nПишет тексты.\n', encoding='utf-8')
    original = writer.read_bytes()
    db = connect()
    lesson = (Path(__file__).parent / 'fixtures/lesson-card.md').read_text(encoding='utf-8')
    import_files(db, [{'name': 'lesson.md', 'text': lesson}])
    item = outcome(db)['give'][0]
    with patch('uchenik.kb.phone_approval.offer_button', side_effect=AssertionError('Telegram запрещён')):
        opened = challenge(db, dict(proposal_id=item['id'], version=item['version'], digest=item['digest'], channel='local'), key(), 'human')['data']
    try:
        yield db, writer, original, item, opened
    finally:
        db.close()
        _TICKETS.clear()


def ticket(opened):
    return preview({'challenge_id': opened['challenge_id'], 'nonce': opened['nonce']})['ticket']


def approval_body(opened):
    return {name: opened[name] for name in ('challenge_id', 'nonce', 'digest', 'version', 'scope_id', 'budget_id')}


def test_preview_and_reject_never_write(prepared):
    db, writer, original, item, opened = prepared
    selected = ticket(opened)
    assert writer.read_bytes() == original
    with patch('uchenik.kb.os_confirm.confirm_owner', return_value=(False, 'Отказ')):
        assert authorize({'ticket': selected}) == {'ok': False}
    assert writer.read_bytes() == original
    assert db.execute('SELECT count(*) FROM kb_approval_grants').fetchone()[0] == 0
    with pytest.raises(KbError):
        confirm(db, approval_body(opened), key(), 'human')
    with pytest.raises(KbError):
        authorize({'ticket': selected})


def test_local_os_grant_and_exact_apply_without_telegram(prepared):
    db, writer, original, item, opened = prepared
    shown = preview({'challenge_id': opened['challenge_id'], 'nonce': opened['nonce']})
    assert item['target'] in shown['text'] and item['digest'] in shown['text']
    with patch('uchenik.kb.os_confirm.confirm_owner', return_value=(True, 'Проверочный допуск')):
        assert authorize({'ticket': shown['ticket']}) == {'ok': True}
    assert writer.read_bytes() == original
    approved = confirm(db, approval_body(opened), key(), 'human')
    assert writer.read_bytes() == original
    applied = apply_change(db, item['id'], dict(expected_version=approved['version'], approval_id=opened['challenge_id']), key(), 'human')
    assert applied['data']['production_written'] is True
    assert writer.read_bytes() != original
    assert item['target'] in applied['data']['files_changed']
    with pytest.raises(KbError):
        authorize({'ticket': shown['ticket']})


def test_changed_file_during_system_dialog_is_blocked(prepared):
    db, writer, original, item, opened = prepared
    selected = ticket(opened)
    def changed(_reason):
        writer.write_text('Изменено человеком', encoding='utf-8')
        return True, ''
    with patch('uchenik.kb.os_confirm.confirm_owner', side_effect=changed):
        with pytest.raises(KbError):
            authorize({'ticket': selected})
    assert writer.read_text(encoding='utf-8') == 'Изменено человеком'
    assert db.execute('SELECT count(*) FROM kb_approval_grants').fetchone()[0] == 0


def test_wrong_nonce_and_arbitrary_text_rejected(prepared):
    _db, _writer, _original, _item, opened = prepared
    with pytest.raises(KbError):
        preview({'challenge_id': opened['challenge_id'], 'nonce': 'не тот код'})
    with pytest.raises(KbError):
        preview({'challenge_id': opened['challenge_id'], 'nonce': opened['nonce'], 'text': 'подмена'})


def test_native_routes_reject_page_and_machine_roles():
    from uchenik.server import Handler
    handler = object.__new__(Handler)
    handler.command = 'POST'
    replies = []
    handler._send = lambda status, body: replies.append(status)
    for path in ('/v1/grants/approval-preview', '/v1/grants/approval-confirm'):
        assert not handler._allowed(path, 'human')
        assert not handler._allowed(path, 'machine')
        assert handler._allowed(path, 'picker')
    assert replies == [403, 403, 403, 403]
