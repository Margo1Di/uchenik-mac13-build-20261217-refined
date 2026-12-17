"""Provider-only unit transport: no model, credentials, native core or network."""
import copy
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, patch

import httpx
import openai
from uchenik import dialogue, model_policy as policy
from uchenik.provider_errors import ProviderError


class ProviderTransportTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.home = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.dict(os.environ, {'UCHENIK_HOME': self.home}))
        self.public = {'base_url': 'https://provider.invalid/v1', 'model': 'own-model', 'provider': 'openai-compatible'}
        self.stack.enter_context(patch('uchenik.dialogue.load_provider_route', return_value=self.public))
        self.stack.enter_context(patch('uchenik.settings.load_provider_route', return_value=self.public))
        self.addCleanup(self.stack.close)
        self.messages = [{'role': 'user', 'content': 'Обезличенный учебный пример'}]
        self.wire = []
        self.sdk_args = []
        self.grant()

    def grant(self):
        preview = policy.prepare({'currency': 'supplier_managed', 'max_calls': 1,
                                  'hours': 1, 'max_output_tokens': 4096})
        policy.confirm({'preview_id': preview['preview_id'], 'digest': preview['digest'],
                        'accept_supplier_managed_costs': True})

    def response(self, content='Обычный полный ответ', finish='stop'):
        return {'id': 'synthetic-response', 'object': 'chat.completion', 'created': 1,
                'model': 'own-model', 'choices': [{'index': 0,
                    'message': {'role': 'assistant', 'content': content}, 'finish_reason': finish}],
                'usage': {'prompt_tokens': 2174, 'completion_tokens': 4096,
                          'total_tokens': 6270, 'completion_tokens_details': {'reasoning_tokens': 4000}}}

    def call(self, payload=None, *, status=200, html=None):
        real_client = openai.OpenAI
        def transport(request):
            self.wire.append({'url': str(request.url), 'body': json.loads(request.content)})
            if html is not None:
                return httpx.Response(status, text=html, headers={'content-type': 'text/html'})
            return httpx.Response(status, json=payload)
        def sdk(**kwargs):
            self.sdk_args.append({'max_retries': kwargs['max_retries'],
                                  'base_url': kwargs['base_url']})
            hooks = kwargs['http_client'].event_hooks
            kwargs['http_client'] = httpx.Client(transport=httpx.MockTransport(transport),
                event_hooks=hooks, trust_env=False, follow_redirects=False)
            return real_client(**kwargs)
        with patch.object(openai, 'OpenAI', sdk), patch('socket.socket.connect',
                side_effect=AssertionError('NETWORK_FORBIDDEN')):
            return dialogue.openai_complete(self.public['base_url'], 'synthetic-key',
                self.public['model'], self.messages, purpose='dialogue')

    def receipt(self):
        with policy._db() as db:
            row = db.execute('SELECT state,receipt FROM requests ORDER BY created DESC LIMIT 1').fetchone()
        return row['state'], json.loads(row['receipt'])

    def assert_failed(self, payload, code):
        with self.assertRaises(ProviderError) as caught:
            self.call(payload)
        self.assertEqual(caught.exception.code, code)
        self.assertTrue(caught.exception.dispatched)
        self.assertEqual(len(self.wire), 1)
        self.assertEqual(self.sdk_args[0]['max_retries'], 0)
        self.assertFalse(policy.status()['model_starts_allowed'])
        return caught.exception

    def test_stop_returns_only_text_and_preserves_exact_output_limit_and_route(self):
        payload = self.response('  Полный ответ  ')
        payload['choices'][0]['message']['reasoning_content'] = 'private-synthetic-value'
        self.assertEqual(self.call(payload), 'Полный ответ')
        self.assertEqual(len(self.wire), 1)
        self.assertEqual(self.wire[0]['url'], 'https://provider.invalid/v1/chat/completions')
        self.assertEqual(self.wire[0]['body']['max_tokens'], 4096)
        self.assertNotIn('max_completion_tokens', self.wire[0]['body'])
        self.assertNotIn('reasoning', self.wire[0]['body'])
        self.assertEqual(self.sdk_args[0]['max_retries'], 0)
        state, value = self.receipt()
        self.assertEqual(state, 'reported')
        self.assertEqual(value['reasoning_tokens'], 4000)
        self.assertIsNone(value['supplier_billed_usd'])
        self.assertNotIn('private-synthetic-value', json.dumps(value))

    def test_nonempty_length_is_not_success_or_learned_method(self):
        failure = self.assert_failed(self.response('Оборванный ответ: {', 'length'), 'MODEL_INCOMPLETE_RESPONSE')
        self.assertEqual(failure.provider_diagnostic['finish_reason'], 'length')
        self.assertEqual(self.receipt()[0], 'reported')

    def test_nonempty_content_filter_is_not_success(self):
        self.assert_failed(self.response('Неполный отфильтрованный ответ', 'content_filter'), 'MODEL_RESPONSE_FILTERED')

    def test_tool_finish_never_becomes_text_completion(self):
        self.assert_failed(self.response('Сейчас вызову инструмент', 'tool_calls'), 'MODEL_UNSUPPORTED_RESPONSE')

    def test_legacy_function_finish_never_becomes_text_completion(self):
        self.assert_failed(self.response('Сейчас вызову функцию', 'function_call'), 'MODEL_UNSUPPORTED_RESPONSE')

    def test_tool_payload_even_with_stop_is_not_a_completed_action(self):
        payload = self.response('Готово', 'stop')
        payload['choices'][0]['message']['tool_calls'] = [
            {'id': 'fake', 'type': 'function', 'function': {'name': 'not_executed', 'arguments': '{}'}}]
        self.assert_failed(payload, 'MODEL_UNSUPPORTED_RESPONSE')

    def test_refusal_is_not_success_and_never_echoes_provider_refusal(self):
        payload = self.response('Не выполнять', 'stop')
        payload['choices'][0]['message']['refusal'] = 'private-synthetic-value'
        failure = self.assert_failed(payload, 'MODEL_RESPONSE_REFUSED')
        self.assertNotIn('private-synthetic-value', str(failure) + str(failure.provider_diagnostic))

    def test_unknown_finish_with_nonempty_text_is_not_success_or_diagnostic_leak(self):
        failure = self.assert_failed(self.response('Неизвестная остановка', 'private-synthetic-value'),
                                     'MODEL_INVALID_RESPONSE')
        self.assertEqual(failure.provider_diagnostic['finish_reason'], 'other')
        self.assertNotIn('private-synthetic-value', json.dumps(failure.provider_diagnostic))

    def test_missing_finish_with_nonempty_text_is_not_success(self):
        payload = self.response()
        del payload['choices'][0]['finish_reason']
        self.assert_failed(payload, 'MODEL_INVALID_RESPONSE')

    def test_empty_with_reasoning_is_failure_and_usage_retained(self):
        failure = self.assert_failed(self.response(None, 'length'), 'MODEL_EMPTY_RESPONSE')
        self.assertEqual(failure.usage_status, 'reported_tokens')
        self.assertEqual(self.receipt()[1]['answer_chars'], 0)
        self.assertEqual(self.receipt()[1]['reasoning_tokens'], 4000)
        self.assertNotIn('reasoning_content', failure.provider_diagnostic)

    def test_empty_choices_preserves_received_usage_without_false_unknown(self):
        payload = self.response()
        payload['choices'] = []
        failure = self.assert_failed(payload, 'MODEL_INVALID_RESPONSE')
        state, value = self.receipt()
        self.assertEqual(state, 'reported')
        self.assertEqual(value['prompt_tokens'], 2174)
        self.assertEqual(failure.usage_status, 'reported_tokens')
        self.assertEqual(policy.status()['unknown_requests'], [])

    def test_list_content_is_not_chat_completion_text_but_usage_is_retained(self):
        payload = self.response([{'type': 'text', 'text': 'Не конвертировать молча'}])
        self.assert_failed(payload, 'MODEL_INVALID_RESPONSE')
        self.assertEqual(self.receipt()[0], 'reported')

    def test_missing_message_is_not_text_but_usage_is_retained(self):
        payload = self.response()
        del payload['choices'][0]['message']
        self.assert_failed(payload, 'MODEL_INVALID_RESPONSE')
        self.assertEqual(self.receipt()[0], 'reported')

    def test_wrong_role_is_not_an_assistant_answer(self):
        payload = self.response()
        payload['choices'][0]['message']['role'] = 'user'
        self.assert_failed(payload, 'MODEL_INVALID_RESPONSE')

    def test_multiple_choices_are_not_silently_reduced_to_first(self):
        payload = self.response()
        payload['choices'].append(copy.deepcopy(payload['choices'][0]))
        payload['choices'][1]['index'] = 1
        self.assert_failed(payload, 'MODEL_INVALID_RESPONSE')

    def test_unknown_usage_wins_over_nonempty_or_truncated_content(self):
        payload = self.response('Не принимать', 'length')
        payload['usage'] = None
        self.assert_failed(payload, 'MODEL_USAGE_NOT_ACCEPTED')
        self.assertEqual(self.receipt()[0], 'unknown')
        with self.assertRaises(policy.ModelStartDenied):
            self.call(self.response())
        self.assertEqual(len(self.wire), 1)

    def test_over_limit_usage_remains_blocked_and_unretried(self):
        payload = self.response()
        payload['usage']['completion_tokens'] = 4097
        self.assert_failed(payload, 'MODEL_USAGE_NOT_ACCEPTED')
        self.assertTrue(self.receipt()[1]['output_limit_violation'])
        self.assertEqual(self.receipt()[0], 'unknown')
        with self.assertRaises(policy.ModelStartDenied):
            self.call(self.response())
        self.assertEqual(len(self.wire), 1)

    def test_http_failure_keeps_unknown_and_does_not_echo_body_or_retry(self):
        with self.assertRaises(ProviderError) as caught:
            self.call({'error': {'message': 'private-synthetic-value'}}, status=403)
        self.assertEqual(caught.exception.code, 'MODEL_OUTCOME_UNKNOWN')
        self.assertEqual(caught.exception.provider_diagnostic['http_status'], 403)
        self.assertNotIn('private-synthetic-value', str(caught.exception) + str(caught.exception.provider_diagnostic))
        self.assertEqual(self.receipt()[0], 'unknown')
        self.assertEqual(len(self.wire), 1)
        with self.assertRaises(policy.ModelStartDenied):
            self.call(self.response())
        self.assertEqual(len(self.wire), 1)

    def test_html_keeps_safe_diagnostic_and_unknown(self):
        with self.assertRaises(ProviderError) as caught:
            self.call(html='<html>private-synthetic-value</html>')
        self.assertEqual(caught.exception.code, 'MODEL_OUTCOME_UNKNOWN')
        self.assertEqual(caught.exception.provider_diagnostic['response_kind'], 'html')
        self.assertNotIn('private-synthetic-value', str(caught.exception))
        self.assertEqual(self.receipt()[0], 'unknown')


class ProviderDialogueTests(unittest.TestCase):
    def test_explain_preserves_already_classified_provider_error_and_dispatch(self):
        from uchenik.provider_errors import explain
        failure = ProviderError(502, 'MODEL_INCOMPLETE_RESPONSE', 'Незавершённый ответ.')
        failure.dispatched = True
        failure.usage_status = 'reported_tokens'
        self.assertIs(explain(failure), failure)
        self.assertTrue(explain(failure).dispatched)

    def test_dialogue_never_saves_incomplete_model_text_as_completed(self):
        failure = ProviderError(502, 'MODEL_INCOMPLETE_RESPONSE', 'Незавершённый ответ.')
        failure.dispatched = True
        failure.usage_status = 'reported_tokens'
        failure.provider_diagnostic = {'error_kind': 'incomplete_response', 'finish_reason': 'length'}
        db = Mock()
        db.execute.return_value.fetchone.return_value = None
        with ExitStack() as stack:
            for target, value in (
                ('uchenik.dialogue.list_turns', []), ('uchenik.dialogue.search', []),
                ('uchenik.voice.save.context_corrections', []),
                ('uchenik.coursebook.session_for_context', None),
                ('uchenik.dialogue.require_model_start', None),
                ('uchenik.dialogue.load_provider_route', {'base_url': 'https://provider.invalid/v1', 'model': 'own-model'}),
            ):
                stack.enter_context(patch(target, return_value=value))
            complete = stack.enter_context(patch.object(dialogue, 'openai_complete', side_effect=failure))
            turns = stack.enter_context(patch.object(dialogue, 'add_turn'))
            result = dialogue.reply(db, 'Обезличенный вопрос')
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['error'], 'MODEL_INCOMPLETE_RESPONSE')
        self.assertTrue(result['model_called'])
        self.assertEqual(result['usage_status'], 'reported_tokens')
        self.assertEqual(result['answer_mode'], 'error')
        self.assertEqual(result['answer'], failure.text)
        self.assertEqual(complete.call_count, 1)
        self.assertEqual(turns.call_count, 2)
        self.assertFalse(turns.call_args.args[3])
        db.commit.assert_called_once()


if __name__ == '__main__':
    unittest.main()
