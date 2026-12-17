"""Проверки финансового фасада на fake SDK, без сети и настоящих ключей."""
import json
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from test_agent_learning_integration import AgentLearningIntegrationTests as Fixture
from uchenik import agent_runtime, model_policy
from uchenik.anthropic_provider import cache_fields
from uchenik.settings import load_provider_route


class RequestLimitsTests(TestCase):
    budget = Fixture.budget
    setUp = Fixture.setUp
    tearDown = Fixture.tearDown

    def invoke(self, *, call_limit=1, tool_reply=False, short=False):
        route = load_provider_route()
        schemas = [] if short else [{'name': 'read_material', 'description': 'Чтение', 'input_schema': {'type': 'object'}}]
        self.dispatched = []
        owner = self
        response = SimpleNamespace(id='msg_fake', model=route['model'], type='message', role='assistant',
            stop_reason='tool_use' if tool_reply else 'end_turn',
            content=[SimpleNamespace(type='tool_use', name='read_material')] if tool_reply else [SimpleNamespace(type='text', text='Итог')],
            usage=SimpleNamespace(input_tokens=10, output_tokens=5, cache_read_input_tokens=0, cache_creation_input_tokens=0))
        class Transport:
            def __init__(self, **kwargs): pass
            def __enter__(self): return self
            def __exit__(self, *args): pass
        class SDK(Transport):
            def __init__(self, **kwargs):
                self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))
            def create(self, **kwargs):
                owner.dispatched.append(kwargs)
                return response
        fields = cache_fields({'tools': schemas, 'system': [{'type': 'text', 'text': 'Стабильная инструкция'}],
            'messages': [{'role': 'user', 'content': [{'type': 'text', 'text': 'Материал'}]}],
            'thinking': {'type': 'adaptive'}, 'output_config': {'effort': 'low' if short else 'high'}})
        client = agent_runtime.PolicyClient(route, fields['tools'], lambda: None, call_limit=call_limit, short_lesson=short)
        with patch.dict(sys.modules, {'anthropic': SimpleNamespace(Anthropic=SDK, DefaultHttpxClient=Transport)}), \
             patch('uchenik.settings.read_provider_key', return_value='synthetic-not-a-key'):
            answer = client.create(model=route['model'], max_tokens=4096, **fields)
        return answer, client

    def test_last_call_forces_final_without_tools_and_accounts_usage(self):
        _, client = self.invoke()
        self.assertEqual(client.requests, 1)
        self.assertEqual(self.dispatched[0]['tool_choice'], {'type': 'none'})
        self.assertIn('1', self.dispatched[0]['messages'][-1]['content'])
        self.assertEqual(model_policy.status()['remaining_calls'], 23)
        self.assertFalse(model_policy.status()['unknown_requests'])

    def test_nonfinal_call_reports_remaining_without_forcing_tools(self):
        self.invoke(call_limit=2)
        self.assertNotIn('tool_choice', self.dispatched[0])
        self.assertIn('2', self.dispatched[0]['messages'][-1]['content'])

    def test_zero_task_limit_denies_before_sdk_dispatch(self):
        with self.assertRaises(model_policy.ModelStartDenied):
            self.invoke(call_limit=0)
        self.assertFalse(self.dispatched)
        self.assertEqual(model_policy.status()['remaining_calls'], 24)

    def test_last_call_tool_response_rejected_after_known_receipt(self):
        with self.assertRaisesRegex(Exception, 'инструменты'):
            self.invoke(tool_reply=True)
        self.assertEqual(len(self.dispatched), 1)
        self.assertFalse(model_policy.status()['unknown_requests'])

    def test_short_lesson_low_effort_without_tools(self):
        self.invoke(short=True)
        self.assertEqual(self.dispatched[0]['output_config'], {'effort': 'low'})
        self.assertEqual(self.dispatched[0]['tools'], [])
        self.assertEqual(self.dispatched[0]['max_tokens'], 4096)

    def test_compatible_last_request_has_no_anthropic_fields_or_tool_execution(self):
        from uchenik.settings import save_settings
        from uchenik.agent_connections import run_connected
        save_settings(provider='openai-compatible')
        save_settings(base_url='https://api.example.invalid/v1', model='synthetic')
        self.budget(vision=False)
        route = load_provider_route()
        preview = model_policy.prepare({'currency': 'supplier_managed', 'max_calls': 1, 'hours': 1,
            'local_materials': True, 'max_output_tokens': 4096})
        model_policy.confirm({'preview_id': preview['preview_id'], 'digest': preview['digest'], 'accept_supplier_managed_costs': True})
        sent = []
        response = SimpleNamespace(id='response_fake', object='chat.completion', choices=[SimpleNamespace(index=0, finish_reason='stop',
            message=SimpleNamespace(role='assistant', content='Итог', tool_calls=[], refusal=None))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5))
        class SDK:
            def __init__(self, **kwargs): self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))
            def create(self, **kwargs): sent.append(kwargs); return response
            def __enter__(self): return self
            def __exit__(self, *args): pass
        with patch.dict(sys.modules, {'openai': SimpleNamespace(OpenAI=SDK, pydantic_function_tool=lambda *a, **k: {})}), \
             patch('uchenik.agent_connections.function_models', return_value={}), \
             patch('uchenik.settings.read_provider_key', return_value='synthetic-not-a-key'):
            answer, state = run_connected(route, [{'role': 'user', 'content': 'Фикстура'}], None, lambda: None, purpose='dialogue')
        self.assertEqual(answer, 'Итог')
        self.assertEqual(state.requests, 1)
        self.assertEqual(sent[0]['tool_choice'], 'none')
        for forbidden in ('cache_control', 'thinking', 'output_config'):
            self.assertNotIn(forbidden, json.dumps(sent))
        self.assertEqual(model_policy.status()['remaining_calls'], 0)

    def test_cache_markers_are_bounded_and_strict(self):
        base = {'model': 'test', 'messages': [{'role': 'user', 'content': 'Материал'}]}
        for extra in ({'tool_choice': {'type': 'any'}}, {'system': [{'type': 'text', 'text': 'x', 'cache_control': {'type': 'ephemeral', 'ttl': '1h'}}]},
                      {'system': [{'type': 'text', 'text': 'x', 'cache_control': {'type': 'ephemeral'}}] * 5}):
            with self.assertRaises(ValueError):
                agent_runtime._native({**base, **extra})
        fields = cache_fields({'tools': [{'name': 'test'}], 'system': [{'type': 'text', 'text': 's'}],
            'messages': [{'role': 'user', 'content': [{'type': 'text', 'text': 'm'}]}]})
        self.assertEqual(json.dumps(fields).count('cache_control'), 3)


del Fixture
