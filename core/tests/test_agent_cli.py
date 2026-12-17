"""MCP исполнитель: настоящий дочерний процесс и stdio-мост, модель заменена фикстурой."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from uchenik import settings, model_policy as policy
from uchenik.connection_settings import save
from uchenik.agent_runtime import run, configure
from uchenik.store import connect, add_document

_FIXTURE = r'''
import json,os,subprocess,sys
from pathlib import Path
prompt=sys.stdin.buffer.read()
assert b'messages' in prompt
config=json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))['mcpServers']['uchenik']
assert not any(k.endswith('API_KEY') or k=='ANTHROPIC_AUTH_TOKEN' for k in os.environ)
env=dict(os.environ,**config['env'])
p=subprocess.Popen([config['command'],*config['args']],env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
def rpc(identity,method,params=None):
 p.stdin.write((json.dumps({'jsonrpc':'2.0','id':identity,'method':method,'params':params or {}})+'\n').encode());p.stdin.flush()
 value=json.loads(p.stdout.readline())
 assert 'error' not in value,value
 return value['result']
rpc(1,'initialize',{'protocolVersion':'2025-11-25'})
tools=rpc(2,'tools/list')['tools']
assert len(tools)==16
assert not any(t['name'] in ('shell','reconcile','approve','execute') for t in tools)
text=rpc(3,'tools/call',{'name':'read_material','arguments':{'document_id':1,'offset':0}})
assert not text['isError']
result=rpc(4,'tools/call',{'name':'save_result','arguments':{'document_id':1,'title':'MCP результат','result':'Прочитан вымышленный материал.','verification':'Независимая проверка не выполнена.'}})
assert not result['isError']
p.stdin.close();p.wait(timeout=10)
assert p.returncode==0
print(json.dumps({'type':'result','subtype':'success','is_error':False,'result':'MCP результат сохранён; это фикстура, не реальная модель.','usage':{'input_tokens':100,'output_tokens':100}}))
'''


class AgentCliTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.home = self.stack.enter_context(tempfile.TemporaryDirectory(prefix='uchenik-cli-test-'))
        self.stack.enter_context(patch.dict(os.environ, UCHENIK_HOME=self.home, UCHENIK_VAULT='memory',
                                           OPENAI_API_KEY='synthetic-never-forward', ANTHROPIC_AUTH_TOKEN='synthetic-never-forward'))
        original = socket.socket.connect
        def local_only(sock, address):
            if address[0] != '127.0.0.1':
                raise AssertionError('EXTERNAL_NETWORK_FORBIDDEN')
            return original(sock, address)
        self.stack.enter_context(patch.object(socket.socket, 'connect', local_only))
        self.addCleanup(self.stack.close)
        self.db = connect()
        self.addCleanup(self.db.close)
        add_document(self.db, 'local:fixture', 'Материал', 'Прочитай задачу и проверь источник каждого факта.')
        self.db.commit()
        save({'connection': {'mode': 'subscription_cli', 'cli_tool': 'claude', 'model': 'claude-opus-5-5'}})
        configure({'enabled': True})

    def grant(self, **changes):
        config = {'currency': 'supplier_managed', 'max_calls': 2, 'hours': 1, 'local_materials': True, **changes}
        preview = policy.prepare(config)
        policy.confirm({'preview_id': preview['preview_id'], 'digest': preview['digest'],
                        'accept_supplier_managed_costs': config['currency'] == 'supplier_managed',
                        'accept_estimated_not_supplier_cap': config['currency'] == 'USD'})

    def result_fixture(self, value, *, short_lesson=False):
        fake = Path(self.home) / 'result_client.py'
        fake.write_text('import sys\nsys.stdin.buffer.read()\nprint(' + repr(json.dumps(value)) + ')\n', encoding='utf-8')
        def command(route, executable, config, directory, **kwargs):
            if short_lesson:
                self.assertEqual(kwargs['max_turns'], 1)
                self.assertEqual(json.loads(Path(config).read_text())['mcpServers'], {})
            return [sys.executable, str(fake)]
        with patch('uchenik.connection_settings.find_cli', return_value=sys.executable), \
             patch('uchenik.agent_cli._supported'), \
             patch('uchenik.agent_cli.command', side_effect=command):
            if short_lesson:
                from uchenik.agent_cli import run_cli
                return run_cli(settings.load_provider_route(), [{'role': 'user', 'content': 'Фикстура'}], None,
                    lambda: None, purpose='lesson_summary', short_lesson=True)
            return run(self.db, [{'role': 'user', 'content': 'Локальная проверка протокола.'}], settings.load_provider_route())

    def test_short_lesson_one_turn_child_without_tools_or_sdk(self):
        self.grant(lesson_summary=True, lesson_processing_version=2)
        answer, state = self.result_fixture({'type': 'result', 'subtype': 'success', 'is_error': False,
            'result': '{"summary":"Фикстура","methods":[],"priority_marks":[]}',
            'usage': {'input_tokens': 10, 'output_tokens': 10}, 'num_turns': 1}, short_lesson=True)
        self.assertEqual(json.loads(answer)['summary'], 'Фикстура')
        self.assertEqual(state.requests, 1)
        self.assertFalse(policy.status()['unknown_requests'])
        self.assertEqual(policy.status()['remaining_calls'], 1)

    def test_short_lesson_unconfirmed_internal_turns_remain_unknown(self):
        self.grant(lesson_summary=True, lesson_processing_version=2)
        with self.assertRaises(Exception):
            self.result_fixture({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': '{}',
                'usage': {'input_tokens': 10, 'output_tokens': 10}, 'num_turns': 2}, short_lesson=True)
        self.assertEqual(len(policy.status()['unknown_requests']), 1)

    def test_short_lesson_command_disables_all_tools_and_limits_turns(self):
        from uchenik.agent_cli import command
        args = command(settings.load_provider_route(), 'claude.exe', 'synthetic-config', Path(self.home), max_turns=1)
        self.assertEqual(args[args.index('--tools') + 1], '')
        self.assertEqual(args[args.index('--allowedTools') + 1], '')
        self.assertEqual(args[args.index('--max-turns') + 1], '1')

    def test_zero_exit_error_is_unknown_with_safe_diagnosis_and_no_replay(self):
        from uchenik.provider_errors import ProviderError
        self.grant()
        with self.assertRaises(ProviderError) as error:
            self.result_fixture({'type': 'result', 'subtype': 'error', 'is_error': True,
                                 'result': 'usage limit; SECRET_SYNTHETIC_NEVER_SAVE'})
        self.assertEqual(error.exception.code, 'CLIENT_OUTCOME_UNKNOWN')
        self.assertEqual(error.exception.usage_status, 'unknown')
        self.assertNotIn('SECRET_SYNTHETIC', str(error.exception))
        with policy._db() as db:
            rows = db.execute('SELECT state,receipt FROM requests').fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['state'], 'unknown')
        diagnostic = json.loads(rows[0]['receipt'])['provider_diagnostic']
        self.assertEqual(diagnostic['client_exit_code'], 0)
        self.assertEqual(diagnostic['client_stage'], 'result')
        self.assertEqual(diagnostic['client_reason'], 'quota')
        self.assertNotIn('SECRET_SYNTHETIC', rows[0]['receipt'])
        self.assertNotIn('SECRET_SYNTHETIC', json.dumps(policy.status()))
        with patch('uchenik.agent_cli.subprocess.Popen') as start:
            with self.assertRaises(policy.ModelStartDenied):
                run(self.db, [{'role': 'user', 'content': 'Повтор запрещён.'}], settings.load_provider_route())
            start.assert_not_called()

    def test_success_without_usable_usage_stays_unknown(self):
        from uchenik.provider_errors import ProviderError
        self.grant()
        with self.assertRaises(ProviderError) as error:
            self.result_fixture({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'Ответ',
                                 'usage': {'input_tokens': True, 'output_tokens': 1}})
        self.assertEqual(error.exception.provider_diagnostic['client_stage'], 'usage')
        self.assertEqual(len(policy.status()['unknown_requests']), 1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM documents').fetchone()[0], 1)

    def test_usd_receipt_requires_cost_turns_and_exact_model(self):
        from uchenik.agent_cli import _reported_cost
        from uchenik.provider_errors import ProviderError
        good = {'client_total_cost_usd': '0.03', 'client_num_turns': 3, 'client_models': ['claude-opus-5-5']}
        self.assertEqual(_reported_cost(good, '10', 'claude-opus-5-5'), '0.03')
        self.assertIsNone(_reported_cost({}, None, 'claude-opus-5-5'))
        for field, values, stage in (
            ('client_total_cost_usd', [None, True, 'NaN', 'Infinity', '-1', '10.000001'], 'cost'),
            ('client_num_turns', [None, True, 0, 25], 'turns'),
            ('client_models', [None, [], ['other'], ['claude-opus-5-5', 'other']], 'models'),
        ):
            for value in values:
                with self.subTest(field=field, value=value), self.assertRaises(ProviderError) as error:
                    _reported_cost({**good, field: value}, '10', 'claude-opus-5-5')
                self.assertEqual(error.exception.provider_diagnostic['client_stage'], stage)

    def test_usd_child_receipt_is_saved_without_claiming_supplier_charge(self):
        self.grant(currency='USD', reserve_usd='10', max_calls=1)
        answer, _ = self.result_fixture({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'Фикстура.',
            'usage': {'input_tokens': 100, 'output_tokens': 100}, 'total_cost_usd': 0.03,
            'num_turns': 3, 'modelUsage': {'claude-opus-5-5': {}}})
        self.assertEqual(answer, 'Фикстура.')
        with policy._db() as db:
            row = db.execute('SELECT state,receipt FROM requests').fetchone()
        receipt = json.loads(row['receipt'])
        self.assertEqual(row['state'], 'reported')
        self.assertEqual(receipt['client_reported_cost_usd'], '0.03')
        self.assertIsNone(receipt['supplier_billed_usd'])
        self.assertIsNone(receipt['internal_model_calls'])
        self.assertEqual(policy.status()['remaining_calls'], 0)

    def test_malformed_client_json_does_not_leak_output(self):
        from uchenik.agent_cli import _result
        from uchenik.provider_errors import ProviderError
        for tool, raw in [('claude', b'SECRET_RAW_OUTPUT'), ('claude', b'[]'), ('claude', b'\xff'),
                          ('codex', b'[]'), ('codex', b'{"type":"item.completed","item":null}')]:
            with self.subTest(tool=tool, raw=raw), self.assertRaises(ProviderError) as error:
                _result(tool, raw)
            self.assertEqual(error.exception.provider_diagnostic['client_stage'], 'result')
            self.assertNotIn('SECRET_RAW_OUTPUT', str(error.exception))

    def test_codex_completed_turn_requires_usage(self):
        from uchenik.agent_cli import _result
        from uchenik.provider_errors import ProviderError
        messages = [{'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Фикстура.'}},
                    {'type': 'turn.completed', 'usage': {'input_tokens': 100, 'output_tokens': 1}}]
        answer, usage = _result('codex', '\n'.join(json.dumps(e) for e in messages).encode())
        self.assertEqual(answer, 'Фикстура.')
        self.assertEqual(usage['output_tokens'], 1)
        messages[-1]['usage'] = None
        with self.assertRaises(ProviderError) as error:
            _result('codex', '\n'.join(json.dumps(e) for e in messages).encode())
        self.assertEqual(error.exception.provider_diagnostic['client_stage'], 'usage')

    def test_actual_child_mcp_reads_saves_and_receipts_without_real_client_or_model(self):
        self.grant()
        fake = Path(self.home) / 'fake_client.py'
        fake.write_text(_FIXTURE, encoding='utf-8')
        real_popen = subprocess.Popen
        seen = []
        def popen(args, **kwargs):
            seen.append(args)
            return real_popen([sys.executable, str(fake), args[1]], **kwargs)
        with patch('uchenik.connection_settings.find_cli', return_value=sys.executable), \
             patch('uchenik.agent_cli._supported'), \
             patch('uchenik.agent_cli.command', side_effect=lambda route, executable, config, directory, **kwargs: [sys.executable, str(config)]), \
             patch('uchenik.agent_cli.subprocess.Popen', side_effect=popen):
            answer, refs = run(self.db, [{'role': 'user', 'content': 'Изучи материал и сохрани результат.'}], settings.load_provider_route())
        self.assertEqual(len(seen), 1)
        self.assertIn('MCP результат сохранён', answer)
        self.assertTrue(refs)
        self.assertEqual(self.db.execute('SELECT count(*) FROM documents').fetchone()[0], 2)
        with policy._db() as db:
            rows = db.execute('SELECT state,receipt FROM requests').fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['state'], 'reported')
            self.assertEqual(json.loads(rows[0]['receipt'])['accounting_unit'], 'agent_task_launch')
            self.assertIsNone(json.loads(rows[0]['receipt'])['internal_model_calls'])
        self.assertEqual(policy.status()['remaining_calls'], 1)

    def test_unverified_clients_do_not_launch_or_reserve(self):
        for client in ('codex', 'kimi', 'minimax'):
            with self.subTest(client=client):
                save({'connection': {'mode': 'subscription_cli', 'cli_tool': client, 'model': 'fixture'}})
                self.grant()
                with patch('uchenik.connection_settings.find_cli', return_value=sys.executable), \
                     patch('uchenik.agent_cli.subprocess.Popen') as start:
                    with self.assertRaisesRegex(ValueError, 'MCP'):
                        run(self.db, [{'role': 'user', 'content': 'Не запускать неподтверждённый клиент.'}], settings.load_provider_route())
                    start.assert_not_called()
                with policy._db() as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM requests').fetchone()[0], 0)

    def test_no_grant_cannot_start_cli_or_help(self):
        with patch('uchenik.agent_cli.subprocess.Popen') as start:
            with self.assertRaises(policy.ModelStartDenied):
                run(self.db, [{'role': 'user', 'content': 'Задача'}], settings.load_provider_route())
            start.assert_not_called()

    def test_supported_command_has_no_builtin_shell_or_other_mcp(self):
        from uchenik.agent_cli import command
        with tempfile.TemporaryDirectory() as folder:
            config = Path(folder) / 'mcp.json'
            config.write_text(json.dumps({'mcpServers': {'uchenik': {'command': 'python', 'args': ['mcp'], 'env': {}}}}))
            route = settings.load_provider_route()
            args = command(route, 'claude.exe', config, Path(folder))
            self.assertIn('--strict-mcp-config', args)
            self.assertIn('--restricted', args)
            self.assertEqual(args[args.index('--tools')+1], '')
            self.assertIn('mcp__uchenik__*', args)
            route['cli_tool'] = 'codex'
            args = command(route, 'codex.exe', config, Path(folder))
            self.assertIn('features.shell_tool=false', args)
            self.assertNotIn('model_providers.openai.request_max_retries=0', args)
            self.assertNotIn('model_providers.openai.stream_max_retries=0', args)
            self.assertIn('--ignore-user-config', args)
            self.assertIn('--sandbox', args)


if __name__ == '__main__':
    unittest.main()
