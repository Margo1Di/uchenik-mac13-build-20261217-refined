"""Адресная MCP-регрессия; только локальные функции и временные данные.

Не запускает ядро, HTTP, native, модель или внешние клиенты.
"""
from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from uchenik import connect as client_connect
from uchenik import mcp_http, mcp_tasks, mcp_server
from uchenik.coursebook import grant_rights, revoke_rights
from uchenik.kb.articles import list_articles
from uchenik.learn import import_files
from uchenik.store import add_document, connect
from uchenik.voice.save import correct, save_this

METHOD = """# Метод проверки контрольной величины
1. Прочитать входную величину без округления.
2. Умножить величину на три; если величина отрицательна, отказаться.
Критерии:
Результат равен тройному значению и содержит единицу измерения.
Условия:
Применять только к миллиметрам в учебном стенде.
Ограничения:
Не применять к денежным величинам и к отрицательным значениям.
"""


def call(name, **arguments):
    response = mcp_http.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                                'params': {'name': name, 'arguments': arguments}})
    return response['result'], json.loads(response['result']['content'][0]['text'])


class TeamMcpTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        home = self.stack.enter_context(tempfile.TemporaryDirectory(prefix='uchenik-team-mcp-'))
        self.home = Path(home)
        self.stack.enter_context(patch.dict(os.environ, UCHENIK_HOME=home))
        self.stack.enter_context(patch('socket.socket.connect', side_effect=AssertionError('NETWORK_FORBIDDEN')))
        self.stack.enter_context(patch.object(mcp_tasks, '_QUERY_HALT', threading.Event()))
        self.stack.enter_context(patch.object(mcp_tasks, 'start_query_worker'))
        self.db = connect()
        self.addCleanup(lambda: self.db.close())
        self.rights = grant_rights(self.db, {'source_scope': {'origin': 'https://school.example'},
            'effects': ['read', 'retain', 'infer', 'derived'],
            'purpose': 'Обезличенная локальная проверка', 'evidence_refs': ['synthetic-test']}, str(uuid4()), 'human')['data']
        self.source = 'course:' + self.rights['id'] + ':https://school.example'
        import_files(self.db, [{'name': 'method.md', 'text': METHOD}])
        self.db.execute('UPDATE documents SET source=?', (self.source,))
        self.db.commit()
        articles = list_articles(self.db, '', '', '', 20, None)['articles']
        self.article = self.db.execute('SELECT a.public_id FROM kb_articles a JOIN kb_competencies c ON c.article_id=a.id').fetchone()[0]
        self.competency = self.db.execute('SELECT public_id FROM kb_competencies').fetchone()[0]
        self.saved = save_this(self.db, stream='text', selection='Исходная отметка.', conversation='shared-method',
                               selection_refs=[{'source': self.source, 'title': 'Метод'}])
        self.old = correct(self.db, self.saved['saved_id'], body='Старая поправка: выводить сантиметры.', conversation='shared-method')
        self.latest = correct(self.db, self.old['saved_id'], body='Новая поправка: выводить миллиметры, не сантиметры.', conversation='shared-method')

    def test_read_transfers_structured_method_and_latest_context_correction_after_reopen(self):
        self.db.close()
        self.db = connect()  # Новое соединение: не доказательство restart процесса/frozen.
        result, value = call('uchenik_read', knowledge_id=self.article, context_id='shared-method')
        self.assertFalse(result['isError'])
        self.assertEqual(value['method']['steps'], json.loads(self.db.execute('SELECT steps_json FROM kb_competencies').fetchone()[0]))
        for field in ('criteria', 'conditions', 'limitations'):
            self.assertTrue(value['method'][field], field)
        self.assertEqual([c['id'] for c in value['corrections']], [self.latest['saved_id']])
        self.assertNotIn(self.old['saved_id'], json.dumps(value['corrections']))
        self.assertEqual(value['context_id'], 'shared-method')
        self.assertEqual(value['method']['article_id'], self.article)
        self.assertFalse(value['method']['verified'])
        self.assertFalse(value['model_called'])
        self.assertEqual(value['source_refs'][0]['source'], self.source)

    def test_other_context_and_derived_do_not_leak_correction_or_raw_hits(self):
        _, other = call('uchenik_read', knowledge_id=self.article, context_id='another-context')
        self.assertEqual(other['corrections'], [])
        _, derived = call('uchenik_read', knowledge_id=self.article, context_id='shared-method', profile={'effects': ['derived']})
        self.assertEqual(derived['body'], '')
        self.assertNotIn('method', derived)
        self.assertNotIn('corrections', derived)
        _, found = call('uchenik_search', query='величину', profile={'effects': ['derived']})
        self.assertFalse(any(h.get('snippet') for h in found['hits']))

    def test_skill_task_contains_method_correction_and_rechecks_derived_rights(self):
        task = mcp_tasks.submit_task({'intent': 'skill', 'competency_id': self.competency, 'context_id': 'shared-method'})
        mcp_tasks._run_local_handler(task['task_id'])
        value = mcp_tasks.get_result(task['task_id'])
        self.assertEqual(value['status'], 'completed')
        self.assertEqual(value['result']['competency']['id'], self.competency)
        self.assertEqual([c['id'] for c in value['result']['corrections']], [self.latest['saved_id']])
        self.db.execute('UPDATE learning_rights SET effects_json=? WHERE id=?', (json.dumps(['read', 'retain']), self.rights['id']))
        self.db.commit()
        denied = mcp_tasks.get_result(task['task_id'])
        self.assertEqual(denied['error'], 'SOURCE_FORBIDDEN')
        self.assertIsNone(denied['result'])

    def test_query_task_uses_same_context_correction_as_dialogue(self):
        task = mcp_tasks.submit_task({'intent': 'query', 'query': 'величина', 'context_id': 'shared-method'})
        mcp_tasks._run_query(task['task_id'])
        value = mcp_tasks.get_result(task['task_id'])
        self.assertEqual(value['status'], 'completed')
        self.assertIn('Новая поправка', value['result']['answer'])
        self.assertNotIn('Старая поправка', value['result']['answer'])
        self.assertIn('Новая поправка', call('uchenik_dialog', message='величина', context_id='shared-method')[1]['summary'])

    def test_revocation_removes_method_and_correction_not_original_records(self):
        revoke_rights(self.db, self.rights['id'], {'expected_version': 1}, str(uuid4()), 'human')
        result, value = call('uchenik_read', knowledge_id=self.article, context_id='shared-method')
        self.assertTrue(result['isError'])
        self.assertEqual(value['error'], 'SOURCE_FORBIDDEN')
        self.assertIsNotNone(self.db.execute('SELECT id FROM voice_knowledge WHERE id=?', (self.latest['saved_id'],)).fetchone())

    def test_invalid_context_fails_instead_of_crossing_into_default(self):
        for context in ('../default', 'a/b', {'id': 'shared-method'}, False):
            result, value = call('uchenik_read', knowledge_id=self.article, context_id=context)
            self.assertTrue(result['isError'], repr(context))
            self.assertEqual(value['error'], 'VALIDATION_REQUIRED')
            result, value = call('uchenik_dialog', message='величина', context_id=context)
            self.assertTrue(result['isError'], repr(context))

    def test_method_does_not_drop_ninth_independent_correction(self):
        # Distinct marks: independent roots, not obsolete versions of one note.
        # Use public save/correct instead of a second correction engine.
        for index in range(9):
            saved = save_this(self.db, stream='text', selection='Независимая отметка ' + str(uuid4()), conversation='shared-method')
            correct(self.db, saved['saved_id'], body='Дополнительное независимое условие ' + str(index), conversation='shared-method')
        result, value = call('uchenik_read', knowledge_id=self.article, context_id='shared-method')
        self.assertFalse(result['isError'])
        self.assertEqual(len(value['corrections']), 10)
        self.assertTrue(any(c['id'] == self.latest['saved_id'] for c in value['corrections']))

    def test_linked_condition_source_revocation_blocks_whole_method(self):
        rights = grant_rights(self.db, {'source_scope': {'origin': 'https://conditions.example'},
            'effects': ['read', 'retain', 'infer', 'derived'], 'purpose': 'Условия метода',
            'evidence_refs': ['synthetic-test']}, str(uuid4()), 'human')['data']
        neighbor_source = 'course:' + rights['id'] + ':https://conditions.example'
        add_document(self.db, neighbor_source, 'Ограничение метода', 'Ограничение: метод не является проверкой температуры.')
        self.db.commit()
        list_articles(self.db, '', '', '', 20, None)
        source_id = self.db.execute('SELECT id FROM kb_articles WHERE public_id=?', (self.article,)).fetchone()[0]
        target_id = self.db.execute('SELECT a.id FROM kb_articles a JOIN documents d ON d.id=a.document_id WHERE d.source=?', (neighbor_source,)).fetchone()[0]
        self.db.execute('INSERT OR IGNORE INTO kb_links(from_id,to_id,kind,reason) VALUES (?,?,?,?)',
                        (source_id, target_id, 'limits', 'Синтетическая связь условия'))
        self.db.commit()
        _, before = call('uchenik_read', knowledge_id=self.article, context_id='shared-method')
        self.assertTrue(any(ref['source'] == neighbor_source for ref in before['source_refs']))
        revoke_rights(self.db, rights['id'], {'expected_version': 1}, str(uuid4()), 'human')
        result, denied = call('uchenik_read', knowledge_id=self.article, context_id='shared-method')
        self.assertTrue(result['isError'])
        self.assertEqual(denied['error'], 'SOURCE_FORBIDDEN')

    def test_named_context_sources_match_dialogue_and_reject_widening(self):
        self.db.execute('INSERT INTO contexts(id,title,source_refs,version,created_utc) VALUES (?,?,?,?,?)',
                        ('shared-method', 'Общий метод', json.dumps([self.source]), 1, '2026-12-10T00:00:00Z'))
        import_files(self.db, [{'name': 'unrelated.md', 'text': 'Несвязанный материал вне выбранного разговора.'}])
        task = mcp_tasks.submit_task({'intent': 'query', 'query': 'Несвязанный', 'context_id': 'shared-method'})
        mcp_tasks._run_query(task['task_id'])
        value = mcp_tasks.get_result(task['task_id'])
        self.assertEqual(value['result']['hits'], [])
        result, denied = call('uchenik_submit_task', intent='query', query='Несвязанный',
                              context_id='shared-method', source_refs=['unrelated.md'])
        self.assertTrue(result['isError'])
        self.assertEqual(denied['error'], 'SOURCE_FORBIDDEN')

    def test_bridge_rejects_non_loopback_before_capability_or_network(self):
        for url in ('http://127.0.0.1:1234@outside.example', 'http://localhost:1234@outside.example',
                    'https://127.0.0.1:1234', 'http://outside.example:1234',
                    'http://127.0.0.1:1234/other', 'http://127.0.0.1:1234?redirect=x',
                    'http://localhost:99999', 'http://localhost:noport'):
            with patch.dict(os.environ, UCHENIK_CORE_URL=url), \
                 patch.object(mcp_server, '_token', side_effect=AssertionError('CAPABILITY_MUST_NOT_BE_READ')):
                response = mcp_server._forward({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'})
            self.assertIn('error', response, url)
        with patch.dict(os.environ, UCHENIK_CORE_URL='http://127.0.0.1:1234/'):
            self.assertEqual(mcp_server._core_url(), 'http://127.0.0.1:1234')
        self.assertIsNone(mcp_server._NoRedirect().redirect_request(None, None, 302, '', {}, 'http://outside.example'))

    def test_bridge_does_not_read_legacy_shared_temp_capability(self):
        with patch.dict(os.environ, UCHENIK_TOKEN=''), \
             patch('uchenik.auth.token_path', return_value=self.home / 'absent-machine-token'), \
             patch('uchenik.lifecycle.read_instance', return_value={}), \
             patch.object(Path, 'read_text', side_effect=AssertionError('SHARED_TEMP_MUST_NOT_BE_READ')):
            self.assertEqual(mcp_server._token(), '')
            self.assertEqual(mcp_server._port(), 8765)

    def test_launch_keeps_current_frozen_executable_and_root_home(self):
        with patch.object(client_connect.sys, 'frozen', True, create=True), \
             patch.object(client_connect.sys, 'executable', 'C:/standalone/uchenik-core.exe'), \
             patch.object(client_connect, 'installed_core', return_value='C:/other-install/uchenik-core.exe'):
            launch = client_connect.core_launch()
        self.assertEqual(launch['command'], 'C:/standalone/uchenik-core.exe')
        self.assertEqual(Path(launch['env']['UCHENIK_HOME']), self.home)
        self.assertNotIn('UCHENIK_TOKEN', launch['env'])
        self.assertNotIn('API_KEY', json.dumps(launch))


if __name__ == '__main__':
    unittest.main()
