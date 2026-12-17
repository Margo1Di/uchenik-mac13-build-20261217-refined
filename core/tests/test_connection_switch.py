"""Переключение подключений на обезличенных данных; сеть и настоящие ключи запрещены."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import socket
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from uchenik import settings, model_policy as policy
from uchenik.connection_settings import save
from uchenik.agent_runtime import run, configure
from uchenik.store import connect, add_document


class ConnectionSwitchTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.home = self.stack.enter_context(tempfile.TemporaryDirectory(prefix='uchenik-connections-'))
        self.stack.enter_context(patch.dict(os.environ, UCHENIK_HOME=self.home, UCHENIK_VAULT='memory'))
        self.stack.enter_context(patch.object(socket.socket, 'connect', side_effect=AssertionError('EXTERNAL_NETWORK_FORBIDDEN')))
        self.addCleanup(self.stack.close)
        self.db = connect()
        self.addCleanup(self.db.close)
        add_document(self.db, 'local:fixture', 'Правило', 'Сначала прочитай задачу, затем проверь источник. Проверка: каждый факт имеет ссылку.')
        self.db.commit()
        self.messages = [{'role': 'user', 'content': 'Изучи материал и сохрани метод.'}]

    def select(self, base='https://first.example/v1', fmt='openai', key='fixture-first', model='fixture-model'):
        payload = {'connection': {'mode': 'api_key', 'api_format': fmt, 'base_url': base, 'model': model}}
        if key:
            payload['api_key'] = key
        return save(payload)

    def grant(self, **extra):
        preview = policy.prepare({'currency': 'supplier_managed', 'max_calls': 8, 'hours': 1,
                                  'max_output_tokens': 4096, 'local_materials': True, **extra})
        return policy.confirm({'preview_id': preview['preview_id'], 'digest': preview['digest'],
                               'accept_supplier_managed_costs': True})

    def test_unknown_is_scoped_history_and_knowledge_preserved(self):
        first = self.select()
        route = settings.load_provider_route()
        self.grant()
        op = policy.reserve('dialogue.openai_complete', route['base_url'], route['model'], self.messages,
                            purpose='dialogue', provider_route=route)
        with self.assertRaises(ValueError):
            self.grant()
        second = self.select('https://second.example/v1', key='fixture-second')
        self.assertFalse(policy.status()['model_starts_allowed'])
        self.grant()
        state = policy.status()
        self.assertTrue(state['model_starts_allowed'])
        self.assertEqual(state['unknown_requests'], [])
        self.assertEqual(state['other_connection_unknown_requests'], [op['id']])
        self.assertEqual(settings.read_provider_key(settings.load_provider_route()), 'fixture-second')
        save({'connection_id': first['connection_id']})
        self.assertFalse(policy.status()['model_starts_allowed'])
        self.assertIn(op['id'], policy.status()['unknown_requests'])
        self.select(key='fixture-replacement', model='another-model')
        with self.assertRaises(ValueError):
            self.grant()
        with policy._db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM requests').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT state FROM requests').fetchone()[0], 'unknown')
        self.assertEqual(self.db.execute('SELECT count(*) FROM documents').fetchone()[0], 1)
        save({'connection_id': second['connection_id']})
        self.grant()
        self.assertEqual(settings.read_provider_key(settings.load_provider_route()), 'fixture-second')
        self.assertNotIn('fixture-second', json.dumps(settings.load_public()))

    def test_no_key_transfer_on_new_endpoint(self):
        self.select()
        self.select('https://second.example/v1', key='')
        self.grant()
        with self.assertRaisesRegex(ValueError, 'ключ не сохранён'):
            settings.read_provider_key(settings.load_provider_route())

    def test_reconcile_old_unknown_does_not_revoke_independent_grant(self):
        self.select()
        route = settings.load_provider_route()
        self.grant()
        op = policy.reserve('dialogue.openai_complete', route['base_url'], route['model'], self.messages,
                            purpose='dialogue', provider_route=route)
        self.select('https://second.example/v1', key='fixture-second')
        self.grant()
        policy.reconcile({'request_id': op['id'], 'actual_usd': '0', 'supplier_reference': 'fixture-record'})
        self.assertTrue(policy.status()['model_starts_allowed'])

    def test_format_change_same_account_does_not_bypass_unknown(self):
        self.select()
        route = settings.load_provider_route()
        self.grant()
        policy.reserve('dialogue.openai_complete', route['base_url'], route['model'], self.messages,
                       purpose='dialogue', provider_route=route)
        self.select('https://first.example/v1', fmt='anthropic', key='fixture-other-format')
        with self.assertRaises(ValueError):
            self.grant()

    def test_subscription_receives_no_api_key(self):
        self.select()
        with self.assertRaises(ValueError):
            save({'connection': {'mode': 'subscription_cli', 'cli_tool': 'claude'}, 'api_key': 'fixture-key'})
        save({'connection': {'mode': 'subscription_cli', 'cli_tool': 'claude'}})
        self.grant()
        with self.assertRaises(ValueError):
            settings.read_provider_key(settings.load_provider_route())
        self.assertEqual(self.db.execute('SELECT count(*) FROM documents').fetchone()[0], 1)

    def test_openai_sdk_tool_calls_actual_methods_and_provenance(self):
        self.select()
        self.grant()
        configure({'enabled': True})
        from openai.types.chat import ChatCompletion
        requests = []
        def create(**kwargs):
            requests.append(kwargs)
            n = len(requests)
            calls = [{'id': 'call-' + str(n), 'type': 'function', 'function': {
                'name': 'read_material' if n == 1 else 'save_result',
                'arguments': json.dumps({'document_id': 1, 'offset': 0} if n == 1 else {
                    'document_id': 1, 'title': 'Применение', 'result': 'Проверить источник каждого факта.',
                    'verification': 'Независимая проверка не выполнена.'})}}] if n < 3 else []
            return ChatCompletion.model_validate({'id': 'response-' + str(n), 'created': 1,
                'model': 'fixture-model', 'object': 'chat.completion', 'usage': {'prompt_tokens': 100, 'completion_tokens': 100, 'total_tokens': 200},
                'choices': [{'index': 0, 'finish_reason': 'tool_calls' if calls else 'stop',
                    'message': {'role': 'assistant', 'content': None if calls else 'Результат сохранён, независимо не проверен.', 'tool_calls': calls}}]})
        class Client:
            def __init__(self, **kwargs):
                assert kwargs['api_key'] == 'fixture-first'
                assert kwargs['base_url'] == 'https://first.example/v1'
                assert kwargs['max_retries'] == 0
                self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))
            def __enter__(self): return self
            def __exit__(self, *args): pass
        with patch('openai.OpenAI', Client):
            answer, refs = run(self.db, self.messages, settings.load_provider_route())
        self.assertEqual(len(requests), 3)
        self.assertIn('сохранён', answer)
        self.assertTrue(refs)
        self.assertEqual(self.db.execute('SELECT count(*) FROM documents').fetchone()[0], 2)
        self.assertEqual(policy.status()['remaining_calls'], 5)

    def test_invalid_addresses_and_models_rejected_before_key_change(self):
        self.select()
        before = Path(self.home, 'settings.json').read_bytes()
        for base in ('https://user:pass@first.example/v1', 'https://first.example/?token=x', 'http://first.example/v1'):
            with self.assertRaises(ValueError):
                self.select(base)
        with self.assertRaises(ValueError):
            self.select(model='model; command')
        self.assertEqual(Path(self.home, 'settings.json').read_bytes(), before)


    def test_original_connection_can_be_selected_without_copying_its_key(self):
        settings.save_settings(base_url='https://legacy.example/v1', model='original-model', api_key='fixture-legacy-key')
        self.select()
        self.assertTrue(any(row['id'] == 'legacy' for row in settings.load_public()['connections']))
        save({'connection_id': 'legacy'})
        route = settings.load_provider_route()
        self.assertEqual(route['base_url'], 'https://legacy.example/v1')
        self.assertNotIn('connection_id', route)
        self.grant()
        self.assertEqual(settings.read_provider_key(route), 'fixture-legacy-key')
        self.assertEqual(self.db.execute('SELECT count(*) FROM documents').fetchone()[0], 1)

    def test_grant_revoked_after_dispatch_blocks_tool_side_effects(self):
        self.select()
        self.grant()
        configure({'enabled': True})
        from openai.types.chat import ChatCompletion
        def create(**kwargs):
            policy.revoke()
            return ChatCompletion.model_validate({'id': 'fixture-revoked', 'created': 1,
                'model': 'fixture-model', 'object': 'chat.completion',
                'usage': {'prompt_tokens': 10, 'completion_tokens': 10, 'total_tokens': 20},
                'choices': [{'index': 0, 'finish_reason': 'tool_calls', 'message': {'role': 'assistant', 'content': None,
                    'tool_calls': [{'id': 'call-forbidden', 'type': 'function', 'function': {'name': 'save_result',
                        'arguments': json.dumps({'document_id': 1, 'title': 'Запрещено', 'result': 'Не сохранять', 'verification': 'нет'})}}]}}]})
        class Client:
            def __init__(self, **kwargs): self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))
            def __enter__(self): return self
            def __exit__(self, *args): pass
        with patch('openai.OpenAI', Client):
            with self.assertRaises(policy.ModelStartDenied):
                run(self.db, self.messages, settings.load_provider_route())
        self.assertEqual(self.db.execute('SELECT count(*) FROM documents').fetchone()[0], 1)

    def test_anthropic_compatible_uses_selected_address_and_real_sdk_runner(self):
        self.select('https://anthropic-compatible.example/v1', fmt='anthropic', model='compatible-model')
        self.grant()
        configure({'enabled': True})
        from anthropic.types.beta import BetaMessage
        seen = []
        def create(**kwargs):
            seen.append(kwargs)
            self.assertNotIn('thinking', kwargs)
            self.assertNotIn('output_config', kwargs)
            response = BetaMessage.model_validate({'id': 'msg-fixture', 'type': 'message', 'role': 'assistant',
                'model': 'compatible-model', 'content': [{'type': 'text', 'text': 'Ответ совместимого подключения.'}],
                'stop_reason': 'end_turn', 'stop_sequence': None, 'usage': {'input_tokens': 100, 'output_tokens': 100}})
            response._request_id = 'fixture'
            response._workspace_id = None
            return response
        outer = self
        class Client:
            def __init__(self, **kwargs):
                outer.assertEqual(kwargs['base_url'], 'https://anthropic-compatible.example')
                outer.assertEqual(kwargs['api_key'], 'fixture-first')
                outer.assertEqual(kwargs['max_retries'], 0)
                self.beta = SimpleNamespace(messages=SimpleNamespace(create=create))
            def __enter__(self): return self
            def __exit__(self, *args): pass
        with patch('anthropic.Anthropic', Client):
            answer, _ = run(self.db, self.messages, settings.load_provider_route())
        self.assertIn('совместимого', answer)
        self.assertEqual(len(seen), 1)

    def test_auto_endpoint_format_is_frozen_before_endpoint_normalization(self):
        self.select('https://custom.example/v1/messages', fmt='auto')
        route = settings.load_provider_route()
        self.assertEqual(route['provider'], 'anthropic')
        self.assertEqual(route['base_url'], 'https://custom.example')

    def test_unknown_is_not_evaded_by_v1_suffix_or_case(self):
        self.select()
        self.grant()
        route = settings.load_provider_route()
        policy.reserve('dialogue.openai_complete', route['base_url'], route['model'], self.messages,
                       purpose='dialogue', provider_route=route)
        self.select('https://FIRST.example', fmt='anthropic')
        with self.assertRaises(ValueError): self.grant()


if __name__ == '__main__':
    unittest.main()
