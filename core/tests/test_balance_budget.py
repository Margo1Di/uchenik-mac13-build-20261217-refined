"""Резерв балансовых токенов в прежнем финансовом журнале, без сети."""
import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

from uchenik import model_policy as policy


class BalanceBudgetTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.dict(os.environ, {'UCHENIK_HOME': self.temp}))
        self.stack.enter_context(patch('uchenik.settings.load_provider_route', return_value={
            'base_url': 'https://provider.invalid/v1', 'model': 'own-model', 'provider': 'openai-compatible'}))
        self.addCleanup(self.stack.close)
        self.messages = [{'role': 'user', 'content': 'Учебный текст'}]

    def grant(self, cap=1000000):
        preview = policy.prepare({'currency': 'balance_tokens', 'budget_tokens': cap,
            'token_multipliers': {'input': '2', 'output': '10', 'cache_write': '2.5', 'cache_read': '.1'},
            'max_calls': 6, 'hours': 1})
        return policy.confirm({'preview_id': preview['preview_id'], 'digest': preview['digest'],
                               'accept_estimated_not_supplier_cap': True})

    def reserve(self):
        return policy.reserve('dialogue.openai_complete', 'https://provider.invalid/v1',
                              'own-model', self.messages, purpose='dialogue')

    def response(self):
        return SimpleNamespace(id='supplier-request-1', usage=SimpleNamespace(prompt_tokens=12, completion_tokens=5))

    def test_complete_method_above_input_limit_is_refused_without_reservation(self):
        preview = policy.prepare({'currency':'supplier_managed','max_calls':2,'hours':1,'local_materials':True})
        policy.confirm({'preview_id':preview['preview_id'],'digest':preview['digest'],
                        'accept_supplier_managed_costs':True})
        # Полный метод не обрезается ради прохождения лимита: запрос не отправляется.
        messages = [{'role':'user','content':'я' * 500001}]
        with self.assertRaises(policy.ModelStartDenied):
            policy.reserve('dialogue.openai_complete', 'https://provider.invalid/v1',
                           'own-model', messages, purpose='dialogue')
        self.assertEqual(policy.status()['remaining_calls'], 2)
        with policy._db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM requests').fetchone()[0], 0)

    def test_supplier_managed_costs_need_no_money_reserve_but_explicit_consent(self):
        preview = policy.prepare({'currency':'supplier_managed','max_calls':2,'hours':1,'max_output_tokens':4096})
        self.assertIsNone(preview['total_reserved_usd'])
        with self.assertRaises(ValueError):
            policy.confirm({'preview_id':preview['preview_id'],'digest':preview['digest'],
                            'accept_estimated_not_supplier_cap':True})
        state = policy.confirm({'preview_id':preview['preview_id'],'digest':preview['digest'],
                                'accept_supplier_managed_costs':True})
        self.assertTrue(state['model_starts_allowed'])
        self.assertEqual(state['currency'],'supplier_managed')
        self.assertIsNone(state['cap'])
        operation = self.reserve()
        self.assertEqual(operation['max_output_tokens'],4096)
        self.assertFalse(policy.status()['model_starts_allowed'])
        with self.assertRaises(policy.ModelStartDenied):
            self.reserve()
        self.assertTrue(policy.receipt(operation['id'],self.response()))
        self.assertTrue(policy.status()['model_starts_allowed'])
        self.assertEqual(policy.status()['remaining_calls'],1)

    def test_supplier_managed_exhaustion_revoke_and_unknown_remain_effective(self):
        preview = policy.prepare({'currency':'supplier_managed','max_calls':2,'hours':1,'max_output_tokens':4096})
        policy.confirm({'preview_id':preview['preview_id'],'digest':preview['digest'],
                        'accept_supplier_managed_costs':True})
        for remaining in (1, 0):
            operation = self.reserve()
            response = SimpleNamespace(usage=SimpleNamespace(prompt_tokens=12, completion_tokens=900))
            self.assertTrue(policy.receipt(operation['id'], response))
            self.assertEqual(policy.status()['remaining_calls'], remaining)
        self.assertFalse(policy.status()['model_starts_allowed'])
        with self.assertRaises(policy.ModelStartDenied):
            self.reserve()
        preview = policy.prepare({'currency':'supplier_managed','max_calls':1,'hours':1})
        policy.confirm({'preview_id':preview['preview_id'],'digest':preview['digest'],
                        'accept_supplier_managed_costs':True})
        operation = self.reserve()
        policy.revoke()
        self.assertIn(operation['id'], policy.status()['unknown_requests'])
        self.assertEqual(policy.status()['currency'], 'supplier_managed')
        with self.assertRaises(ValueError):
            policy.prepare({'currency':'supplier_managed','max_calls':1,'hours':1})
        with self.assertRaises(policy.ModelStartDenied):
            self.reserve()

    def test_output_size_is_separate_from_supplier_spending_control(self):
        for value in (True,0,16385,'4096'):
            with self.assertRaises(ValueError):
                policy.prepare({'currency':'supplier_managed','max_calls':1,'hours':1,'max_output_tokens':value})

    def test_requires_separate_charge_before_next_request(self):
        self.grant()
        operation = self.reserve()
        self.assertGreater(operation['reserved_balance_tokens'], 7000)
        self.assertFalse(policy.status()['model_starts_allowed'])
        self.assertTrue(policy.receipt(operation['id'], self.response()))
        with self.assertRaises(policy.ModelStartDenied):
            self.reserve()
        policy.reconcile({'request_id': operation['id'], 'actual_balance_tokens': '74',
                          'supplier_reference': 'supplier-row-1'})
        state = policy.status()
        self.assertTrue(state['model_starts_allowed'])
        self.assertEqual(state['currency'], 'balance_tokens')
        self.assertEqual(state['reserved_balance_tokens'], operation['reserved_balance_tokens'])
        self.assertEqual(state['remaining_calls'], 5)
        with policy._db() as db:
            value = json.loads(db.execute('SELECT receipt FROM requests').fetchone()[0])
        self.assertEqual(value['supplier_billed_balance_tokens'], '74')

    def test_insufficient_budget_never_dispatches(self):
        self.grant(cap=1)
        with self.assertRaises(policy.ModelStartDenied):
            self.reserve()
        with policy._db() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM requests').fetchone()[0], 0)

    def test_above_hold_revokes_and_keeps_unknown(self):
        self.grant()
        op = self.reserve()
        policy.receipt(op['id'], self.response())
        with self.assertRaises(ValueError):
            policy.reconcile({'request_id': op['id'], 'actual_balance_tokens': op['reserved_balance_tokens'] + 1,
                              'supplier_reference': 'supplier-row-2'})
        self.assertFalse(policy.status()['model_starts_allowed'])
        self.assertIn(op['id'], policy.status()['unknown_requests'])

    def test_invalid_rates_images_and_model_denied(self):
        for invalid in ('NaN', '-1', 'Infinity'):
            with self.assertRaises(ValueError):
                policy.prepare({'currency': 'balance_tokens', 'budget_tokens': 10,
                    'token_multipliers': {'input': invalid, 'output': '10', 'cache_write': '2', 'cache_read': '.1'},
                    'max_calls': 6, 'hours': 1})
        self.grant()
        self.messages = [{'role': 'user', 'content': [{'type': 'image_url', 'image_url': {'url': 'data:x'}}]}]
        with self.assertRaises(policy.ModelStartDenied):
            self.reserve()

    def test_provider_output_above_limit_revokes_even_after_charge_reconciliation(self):
        self.grant()
        op = self.reserve()
        response = SimpleNamespace(id='supplier-over-limit', usage=SimpleNamespace(prompt_tokens=1706, completion_tokens=1377))
        self.assertFalse(policy.receipt(op['id'], response))
        policy.reconcile({'request_id': op['id'], 'actual_balance_tokens': '17930',
                          'supplier_reference': 'verified-over-limit-row'})
        self.assertFalse(policy.status()['model_starts_allowed'])
        with policy._db() as db:
            value = json.loads(db.execute('SELECT receipt FROM requests').fetchone()[0])
            self.assertTrue(value['output_limit_violation'])
            self.assertEqual(value['supplier_billed_balance_tokens'], '17930')

    def test_revoked_pending_keeps_correct_budget_unit(self):
        self.grant()
        op = self.reserve()
        policy.receipt(op['id'], self.response())
        policy.revoke()
        state = policy.status()
        self.assertFalse(state['model_starts_allowed'])
        self.assertEqual(state['currency'], 'balance_tokens')
        self.assertEqual(state['cap'], 1000000)
        self.assertEqual(state['reserved_balance_tokens'], op['reserved_balance_tokens'])
        policy.reconcile({'request_id': op['id'], 'actual_balance_tokens': '74',
                          'supplier_reference': 'verified-after-revoke'})
        self.assertFalse(policy.status()['model_starts_allowed'])

    def test_usd_cannot_erase_balance_reservation(self):
        self.grant()
        op = self.reserve()
        with self.assertRaises(ValueError):
            policy.reconcile({'request_id': op['id'], 'actual_usd': '0',
                              'supplier_reference': 'wrong-unit-reference'})
        self.assertIn(op['id'], policy.status()['unknown_requests'])
        self.assertEqual(policy.status()['reserved_balance_tokens'], op['reserved_balance_tokens'])

    def test_old_receipt_violation_detected_during_reconciliation(self):
        self.grant()
        op = self.reserve()
        policy.receipt(op['id'], self.response())
        with policy._db() as db:
            value = json.loads(db.execute('SELECT receipt FROM requests').fetchone()[0])
            value.pop('output_limit_violation', None)
            value['completion_tokens'] = 1377
            db.execute("UPDATE requests SET state='unknown',receipt=?", (json.dumps(value),))
        policy.reconcile({'request_id': op['id'], 'actual_balance_tokens': '17930',
                          'supplier_reference': 'old-confirmed-supplier-row'})
        self.assertFalse(policy.status()['model_starts_allowed'])
        with self.assertRaises(policy.ModelStartDenied):
            self.reserve()
        with policy._db() as db:
            value = json.loads(db.execute('SELECT receipt FROM requests').fetchone()[0])
            self.assertTrue(value['output_limit_violation'])
            self.assertEqual(value['reserved_balance_tokens'], op['reserved_balance_tokens'])

    def test_cannot_lower_charge_to_clear_known_overrun(self):
        self.grant()
        op = self.reserve()
        policy.receipt(op['id'], self.response())
        for amount in (op['reserved_balance_tokens'] + 1, 0):
            with self.assertRaises(ValueError):
                policy.reconcile({'request_id': op['id'], 'actual_balance_tokens': amount,
                                  'supplier_reference': 'overrun-supplier-row'})
        self.assertIn(op['id'], policy.status()['unknown_requests'])
        self.assertFalse(policy.status()['model_starts_allowed'])

    def test_sdk_output_violation_is_not_success_and_never_retried(self):
        import httpx
        import openai
        from uchenik import dialogue
        from uchenik.provider_errors import ProviderError
        self.grant()
        wire = []
        real_client = openai.OpenAI
        def transport(request):
            wire.append(json.loads(request.content))
            return httpx.Response(200, json={
                'id': 'overrun-response', 'object': 'chat.completion', 'created': 1, 'model': 'own-model',
                'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'Не принимать как успешную пробу'}, 'finish_reason': 'stop'}],
                'usage': {'prompt_tokens': 1706, 'completion_tokens': 1377, 'total_tokens': 3083}})
        def sdk(**kwargs):
            kwargs['http_client'] = httpx.Client(transport=httpx.MockTransport(transport), trust_env=False)
            return real_client(**kwargs)
        with patch.object(openai, 'OpenAI', sdk), patch('socket.socket.connect', side_effect=AssertionError('NETWORK_FORBIDDEN')):
            with self.assertRaises(ProviderError) as failed:
                dialogue.openai_complete('https://provider.invalid/v1', 'synthetic-only', 'own-model', self.messages, purpose='dialogue')
            self.assertEqual(failed.exception.code, 'MODEL_USAGE_NOT_ACCEPTED')
            self.assertTrue(failed.exception.dispatched)
            self.assertEqual(wire[0]['max_tokens'], 700)
            with self.assertRaises(policy.ModelStartDenied):
                dialogue.openai_complete('https://provider.invalid/v1', 'synthetic-only', 'own-model', self.messages, purpose='dialogue')
        self.assertEqual(len(wire), 1)

    def test_known_gateway_uses_v1_once_without_network_or_key_migration(self):
        import httpx
        import openai
        from uchenik import dialogue
        from uchenik.provider_errors import ProviderError
        wire = []
        real_client = openai.OpenAI
        def transport(request):
            wire.append(str(request.url))
            return httpx.Response(200, json={'id':'synthetic','object':'chat.completion','created':1,
                'model':'own-model','choices':[{'index':0,'message':{'role':'assistant','content':'Учебный ответ'},'finish_reason':'stop'}],
                'usage':{'prompt_tokens':12,'completion_tokens':5,'total_tokens':17}})
        def sdk(**kwargs):
            hooks = kwargs['http_client'].event_hooks
            kwargs['http_client'] = httpx.Client(transport=httpx.MockTransport(transport), event_hooks=hooks, trust_env=False)
            return real_client(**kwargs)
        with patch('uchenik.settings.load_provider_route', return_value={'base_url':'https://api.mwapi.dev','model':'own-model','provider':'openai-compatible'}):
            self.grant()
            with patch.object(openai, 'OpenAI', sdk), patch('socket.socket.connect', side_effect=AssertionError('NETWORK_FORBIDDEN')):
                self.assertEqual(dialogue.openai_complete('https://api.mwapi.dev','synthetic-only','own-model',self.messages,purpose='dialogue'),'Учебный ответ')
        self.assertEqual(wire, ['https://api.mwapi.dev/v1/chat/completions'])

    def test_html_response_has_safe_diagnostic_but_unknown_still_blocks_retry(self):
        import httpx
        import openai
        from uchenik import dialogue
        from uchenik.provider_errors import ProviderError
        self.grant()
        wire = []
        real_client = openai.OpenAI
        def transport(request):
            wire.append(str(request.url))
            return httpx.Response(200, text='<html>synthetic-secret-do-not-echo</html>',headers={'Content-Type':'text/html; charset=utf-8','Set-Cookie':'synthetic-secret-do-not-echo'})
        def sdk(**kwargs):
            hooks = kwargs['http_client'].event_hooks
            kwargs['http_client'] = httpx.Client(transport=httpx.MockTransport(transport), event_hooks=hooks, trust_env=False)
            return real_client(**kwargs)
        with patch.object(openai, 'OpenAI', sdk), patch('socket.socket.connect', side_effect=AssertionError('NETWORK_FORBIDDEN')):
            with self.assertRaises(ProviderError) as failed:
                dialogue.openai_complete('https://provider.invalid/v1','synthetic-secret-do-not-echo','own-model',self.messages,purpose='dialogue')
            self.assertEqual(failed.exception.code,'MODEL_OUTCOME_UNKNOWN')
            self.assertEqual(failed.exception.provider_diagnostic,{'error_kind':'AttributeError','http_status':200,'response_kind':'html','transport_cause_class':'unknown'})
            self.assertNotIn('synthetic-secret-do-not-echo',str(failed.exception)+json.dumps(failed.exception.provider_diagnostic))
            self.assertIn('страницу сайта',str(failed.exception))
            with self.assertRaises(policy.ModelStartDenied):
                dialogue.openai_complete('https://provider.invalid/v1','synthetic-only','own-model',self.messages,purpose='dialogue')
        self.assertEqual(len(wire),1)
        self.assertEqual(len(policy.status()['unknown_requests']),1)

    def test_empty_sdk_answer_is_failure_with_receipt_and_no_retry(self):
        import httpx
        import openai
        from uchenik import dialogue
        from uchenik.provider_errors import ProviderError
        for finish in ('length', 'stop', 'private-synthetic-value'):
            with self.subTest(finish=finish):
                preview = policy.prepare({'currency':'supplier_managed','max_calls':1,'hours':1,
                                          'max_output_tokens':4096})
                policy.confirm({'preview_id':preview['preview_id'],'digest':preview['digest'],
                                'accept_supplier_managed_costs':True})
                wire = []
                real_client = openai.OpenAI
                def transport(request):
                    wire.append(json.loads(request.content))
                    return httpx.Response(200, json={'id':'empty-response','object':'chat.completion',
                        'created':1,'model':'own-model','choices':[{'index':0,
                        'message':{'role':'assistant','content':None,'reasoning_content':'private-synthetic-value'},
                        'finish_reason':finish}], 'usage':{'prompt_tokens':2174,'completion_tokens':4096,
                        'total_tokens':6270,'completion_tokens_details':{'reasoning_tokens':4096}}})
                def sdk(**kwargs):
                    hooks = kwargs['http_client'].event_hooks
                    kwargs['http_client'] = httpx.Client(transport=httpx.MockTransport(transport),
                                                        event_hooks=hooks,trust_env=False)
                    self.assertEqual(kwargs['max_retries'], 0)
                    return real_client(**kwargs)
                with patch.object(openai,'OpenAI',sdk), patch('socket.socket.connect',side_effect=AssertionError('NETWORK_FORBIDDEN')):
                    with self.assertRaises(ProviderError) as caught:
                        dialogue.openai_complete('https://provider.invalid/v1','synthetic-key','own-model',self.messages,purpose='dialogue')
                self.assertEqual(caught.exception.code,'MODEL_EMPTY_RESPONSE')
                self.assertEqual(caught.exception.usage_status,'reported_tokens')
                self.assertTrue(caught.exception.dispatched)
                self.assertEqual(len(wire),1)
                self.assertFalse(policy.status()['model_starts_allowed'])
                self.assertEqual(policy.status()['unknown_requests'],[])
                with policy._db() as db:
                    row = db.execute('SELECT state,receipt FROM requests ORDER BY created DESC LIMIT 1').fetchone()
                self.assertEqual(row['state'],'reported')
                value = json.loads(row['receipt'])
                self.assertEqual(value['finish_reason'],finish if finish in {'stop','length'} else 'other')
                self.assertEqual(value['reasoning_tokens'],4096)
                self.assertEqual(value['answer_chars'],0)
                self.assertNotIn('private-synthetic-value',row['receipt']+str(caught.exception.provider_diagnostic))
                self.assertNotIn('synthetic-key',row['receipt'])

    def test_unknown_usage_and_parallel_reserve_remain_blocked(self):
        self.grant()
        op = self.reserve()
        with self.assertRaises(policy.ModelStartDenied):
            self.reserve()
        self.assertFalse(policy.receipt(op['id'], SimpleNamespace(usage=None)))
        with self.assertRaises(ValueError):
            policy.reconcile({'request_id': op['id'], 'actual_balance_tokens': 0, 'supplier_reference': 'unknown-row'})
        self.assertFalse(policy.status()['model_starts_allowed'])


if __name__ == '__main__':
    unittest.main()
