"""Локальное окно без ссылки и точные границы его допуска."""
import os
import tempfile
import uuid
from unittest.mock import patch

import pytest
from uchenik.store import connect
from uchenik.coursebook import _origin, _within_origin, create_source, grant_rights, rights_for
from uchenik.window_lesson import create_window_lesson, check_window_binding
from uchenik.kb.errors import KbError


def test_window_lesson_exact_identity():
    with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, UCHENIK_HOME=home):
        db = connect()
        native = {'hwnd': 123, 'pid': 42, 'created': 50}
        with patch('uchenik.capture.list_sources', return_value={'sources':[{'id':'chosen','kind':'window','title':'Учебное окно'}]}), \
             patch('uchenik.capture.select_source'), \
             patch('uchenik.capture.selected_identity', return_value=('chosen',native)), \
             patch('uchenik.capture.native_identity', return_value=native):
            value = create_window_lesson(db, {'window_id':'chosen'}, 'human')['data']
        origin, lesson = value['origin'], value['lesson']['id']
        assert origin.startswith('window:') and _origin(origin) == origin
        assert _within_origin(origin,origin)
        assert not _within_origin(origin+'x',origin)
        assert not _within_origin('window:'+str(uuid.uuid4()),origin)
        grant_rights(db, {'source_scope':{'origin':origin,'source_ids':[value['id']],'lesson_ids':[lesson]},
                         'effects':['read','capture','retain'], 'purpose':'Учебная запись',
                         'evidence_refs':['Разрешение владельца на вымышленное окно']}, str(uuid.uuid4()), 'human')
        assert rights_for(db,origin,source_id=value['id'],lesson_id=lesson)
        check_window_binding(db,value['id'],lesson,'chosen',native)
        with pytest.raises(KbError): check_window_binding(db,value['id'],lesson,'another',native)
        with pytest.raises(KbError): check_window_binding(db,value['id'],lesson,'chosen',{**native,'pid':43})
        with pytest.raises(KbError): create_source(db,{'type':'browser','origin':origin},str(uuid.uuid4()),'human')
        db.close()


def test_window_lesson_denied_and_stale():
    with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, UCHENIK_HOME=home):
        db=connect()
        with pytest.raises(KbError): create_window_lesson(db,{'window_id':'chosen'},'machine')
        with patch('uchenik.capture.list_sources',return_value={'sources':[]}):
            with pytest.raises(KbError): create_window_lesson(db,{'window_id':'chosen'},'human')
        db.close()
