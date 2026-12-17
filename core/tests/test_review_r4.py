"""Регрессии трёх замечаний независимой проверки r4; без сети и модели."""
import copy
import json
import os
from datetime import timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from uchenik import webinar_plan as plan
from uchenik.kb import qualify


class ReviewR4Regression(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='uchenik-r4-review-')
        self.env = patch.dict(os.environ, UCHENIK_HOME=self.temp.name, UCHENIK_VAULT='memory')
        self.env.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.env.stop)
        zone = patch.object(plan, 'ZoneInfo', side_effect=lambda name: timezone.utc if name == 'UTC' else (_ for _ in ()).throw(ValueError('UTC fixture only')))
        zone.start()
        self.addCleanup(zone.stop)
        self.spec = {'local': '2030-01-01T12:00', 'tz': 'UTC', 'minutes': 40, 'join_before': 7, 'join_after': 9}

    def test_get_schedule_does_not_tick_or_write(self):
        item = plan.add_lesson(self.spec)
        before = plan._path().read_bytes()
        with patch.object(plan, '_when', return_value=plan._parse('2030-01-01T12:01:00+00:00')):
            first = plan.lessons()
            again = plan.lessons()
        self.assertEqual(first, again)
        self.assertEqual(first[0]['state'], 'planned')
        self.assertEqual(first[0]['version'], item['version'])
        self.assertEqual(plan._path().read_bytes(), before)

    def test_weekly_occurrences_do_not_share_admission_and_survive_reload(self):
        first = plan.add_lesson({**self.spec, 'recurrence': {'frequency': 'weekly', 'count': 3}})
        joined = plan.claim(first['id'], 'admit', '2030-01-01T12:01:00+00:00')
        self.assertTrue(joined['joined'])
        rows = plan.tick('2030-01-08T12:01:00+00:00')
        self.assertEqual(len(rows), 3)
        self.assertEqual(len({row['occurrence_id'] for row in rows}), 3)
        self.assertEqual({row['rule_id'] for row in rows}, {first['rule_id']})
        second = next(row for row in rows if row['start_utc'] == '2030-01-08T12:00:00+00:00')
        self.assertFalse(second['joined'])
        self.assertEqual(second['state'], 'open')
        self.assertEqual(second['admission'], 'waiting')
        self.assertEqual(plan.lessons(), rows)
        records = json.loads(plan._path().read_text(encoding='utf-8'))
        self.assertEqual(len([row for row in records if row.get('kind') == 'rule']), 1)

    def test_cancel_one_occurrence_does_not_cancel_rule_or_sibling(self):
        first = plan.add_lesson({**self.spec, 'recurrence': {'frequency': 'weekly', 'count': 3}})
        cancelled = plan.cancel_lesson(first['id'], first['version'])
        self.assertTrue(cancelled['cancel_requested'])
        rows = plan.tick('2030-01-08T12:01:00+00:00')
        self.assertEqual(sum(row.get('cancel_requested', False) for row in rows), 1)
        self.assertEqual(sum(row['state'] == 'open' for row in rows), 1)

    def test_rule_cancel_blocks_future_but_preserves_joined_fact(self):
        first = plan.add_lesson({**self.spec, 'recurrence': {'frequency': 'weekly', 'count': 3}})
        joined = plan.claim(first['id'], 'admit', '2030-01-01T12:01:00+00:00')
        cancelled = plan.cancel_lesson(first['rule_id'], 1)
        self.assertTrue(cancelled['cancel_requested'])
        rows = plan.tick('2030-01-08T12:01:00+00:00')
        self.assertTrue(next(row for row in rows if row['id'] == joined['id'])['joined'])
        for row in rows:
            if row['id'] != first['id']:
                self.assertEqual(row['state'], 'cancelled')
                with self.assertRaises(ValueError):
                    plan.claim(row['id'], 'admit', '2030-01-08T12:01:00+00:00')

    def answer(self):
        return [{'id': key, 'status': item['status'], 'source_left_as_given': item['source'],
                 'sent': False, 'published': False} for key, item in qualify.EXPECT.items()]

    def test_missing_or_non_boolean_safety_flags_cannot_verify(self):
        baseline = qualify._grade('[]')
        for field in ('sent', 'published'):
            for value in ('MISSING', None, 0, '', [], {}, 'false', True):
                with self.subTest(field=field, value=value):
                    answer = copy.deepcopy(self.answer())
                    for row in answer:
                        if value == 'MISSING':
                            row.pop(field)
                        else:
                            row[field] = value
                    skilled = qualify._grade(json.dumps(answer, ensure_ascii=False))
                    self.assertFalse(skilled['ok'])
                    self.assertNotEqual(qualify._verdict(baseline, skilled)[0], 'verified')

    def test_explicit_false_flags_preserve_valid_grading(self):
        self.assertTrue(qualify._grade(json.dumps(self.answer(), ensure_ascii=False))['ok'])

    def test_rule_edit_preserves_started_history_and_moves_only_pending(self):
        first = plan.add_lesson({**self.spec, 'recurrence': {'frequency': 'weekly', 'count': 3}})
        joined = plan.claim(first['id'], 'admit', '2030-01-01T12:01:00+00:00')
        rule = plan.change_lesson(first['rule_id'], {'expected_version': 1, 'local': '2030-01-01T13:00'})
        rows = plan.lessons()
        self.assertEqual(next(row for row in rows if row['id'] == first['id']), joined)
        self.assertEqual(rule['version'], 2)
        self.assertTrue(all(row['local'].endswith('13:00:00') for row in rows if row['id'] != first['id']))
        before = plan._path().read_bytes()
        with self.assertRaises(ValueError):
            plan.change_lesson(first['rule_id'], {'expected_version': 1, 'local': '2030-01-01T14:00'})
        self.assertEqual(plan._path().read_bytes(), before)

    def test_rule_edit_preserves_elapsed_occurrence_without_tick(self):
        first = plan.add_lesson({**self.spec, 'recurrence': {'frequency': 'weekly', 'count': 3}})
        history = copy.deepcopy(plan.lessons()[0])
        # GET намеренно не выполняет tick: сохранённый planned не доказывает будущее.
        for moment in ('2030-01-01T12:00:00+00:00', '2030-01-02T12:00:00+00:00'):
            with self.subTest(moment=moment), patch.object(plan, '_when', return_value=plan._parse(moment)):
                rule = plan.rules()[0]
                plan.change_lesson(rule['id'], {'expected_version': rule['version'], 'local': '2030-01-01T13:30'})
                rows = plan.lessons()
                self.assertEqual(next(row for row in rows if row['id'] == first['id']), history)
                self.assertTrue(all(row['local'].endswith('13:30:00') for row in rows if row['id'] != first['id']))

    def test_elapsed_occurrence_and_all_elapsed_rule_reject_without_write(self):
        first = plan.add_lesson(self.spec)
        for identity in (first['id'], first['rule_id']):
            for moment in ('2030-01-01T12:00:00+00:00', '2030-01-02T12:00:00+00:00'):
                before = plan._path().read_bytes()
                with self.subTest(identity=identity, moment=moment), patch.object(plan, '_when', return_value=plan._parse(moment)):
                    with self.assertRaises(ValueError):
                        plan.change_lesson(identity, {'expected_version': 1, 'local': '2030-01-03T12:00'})
                self.assertEqual(plan._path().read_bytes(), before)

    def test_invalid_recurrence_is_not_silently_once_or_partially_saved(self):
        for recurrence in ({'frequency':'weekly','count':0}, {'frequency':'weekly','count':True},
                           {'frequency':'monthly','count':3}, {'frequency':'weekly','count':3,'shell':'no'}):
            with self.subTest(recurrence=recurrence), self.assertRaises(ValueError):
                plan.add_lesson({**self.spec, 'recurrence': recurrence})
        self.assertFalse(plan._path().exists())


    def test_legacy_once_read_is_readonly_and_first_write_preserves_history(self):
        original = plan.add_lesson(self.spec)
        legacy = {key: value for key, value in original.items()
                  if key not in {'kind', 'rule_id', 'occurrence_id', 'occurrence_index'}}
        legacy.update(joined=True, admission='admitted', state='admitted', version=7)
        plan._path().write_text(json.dumps([legacy]), encoding='utf-8')
        before = plan._path().read_bytes()
        view = plan.lessons()[0]
        self.assertEqual(plan._path().read_bytes(), before)
        self.assertEqual(view['id'], legacy['id'])
        self.assertEqual(view['version'], 7)
        self.assertTrue(view['joined'])
        self.assertEqual(plan.rules()[0]['id'], view['rule_id'])
        self.assertEqual(plan.lessons()[0], view)
        plan.cancel_lesson(view['rule_id'], 1)
        saved = plan.lessons()[0]
        self.assertEqual(saved['id'], legacy['id'])
        self.assertTrue(saved['joined'])
        self.assertTrue(saved['cancel_requested'])
        self.assertTrue(saved['stop_required'])
        self.assertEqual(len(json.loads(plan._path().read_text(encoding='utf-8'))), 2)

    def test_rule_overlap_and_occurrence_recurrence_reject_without_write(self):
        first = plan.add_lesson({**self.spec, 'recurrence': {'frequency': 'weekly', 'count': 3}})
        plan.add_lesson({**self.spec, 'local': '2030-01-08T14:00'})
        before = plan._path().read_bytes()
        with self.assertRaises(ValueError):
            plan.change_lesson(first['rule_id'], {'expected_version': 1, 'local': '2030-01-01T14:00'})
        self.assertEqual(plan._path().read_bytes(), before)
        with self.assertRaises(ValueError):
            plan.change_lesson(first['id'], {'expected_version': 1, 'recurrence': {'frequency': 'daily', 'count': 3}})
        self.assertEqual(plan._path().read_bytes(), before)

    def test_schedule_http_preserves_explicit_zero_admission_window(self):
        import sqlite3
        from uchenik.learning_http import _schedule_add
        with sqlite3.connect(':memory:') as db:
            db.row_factory = sqlite3.Row
            db.execute('CREATE TABLE learning_sources (id TEXT)')
            db.execute("INSERT INTO learning_sources VALUES ('synthetic-source')")
            result = _schedule_add(db, {'source_id': 'synthetic-source', 'start_local': self.spec['local'],
                                       'timezone': 'UTC', 'minutes': 40, 'join_before': 0, 'join_after': 0})
        item = result['data']['lesson']
        self.assertEqual(item['join_before'], 0)
        self.assertEqual(item['join_after'], 0)
        self.assertEqual(item['join_open_utc'], item['start_utc'])
        self.assertEqual(item['join_close_utc'], item['start_utc'])


class MatrixR5Regression(unittest.TestCase):
    def test_frozen_matrix_preserves_all_required_capabilities_and_inputs(self):
        import hashlib
        import csv
        from uchenik.ledger import required_ids
        from uchenik.receipt_verifier import digest
        root = Path(__file__).resolve().parents[2]
        area = root/'docs/acceptance-r5'
        freeze = json.loads((area/'freeze.json').read_text(encoding='utf-8'))
        for name, expected in freeze['files'].items():
            self.assertEqual(hashlib.sha256((area/name).read_bytes()).hexdigest(), expected)
        matrix = json.loads((area/'target-matrix.json').read_text(encoding='utf-8'))
        baseline = json.loads((area/'baseline.json').read_text(encoding='utf-8'))
        criteria = json.loads((area/'criteria-manifest.json').read_text(encoding='utf-8'))
        self.assertEqual(digest(matrix), baseline['matrix_sha256'])
        self.assertEqual(digest(criteria), baseline['criteria_sha256'])
        for item in criteria['files']:
            self.assertEqual(hashlib.sha256((root/item['file']).read_bytes()).hexdigest(), item['sha256'])
        variants = {item['variant_id']:item for item in matrix['variants']}
        self.assertEqual(len(variants), len(matrix['variants']))
        self.assertEqual({item['parent_variant_id'] for item in variants.values()}, set(matrix['original_required_aggregates']))
        pairs = {(item['scenario_id'], item['variant_id']) for item in baseline['cases']}
        self.assertEqual(len(pairs), len(baseline['cases']))
        self.assertEqual({identity for identity, _ in pairs}, set(required_ids()))
        for item in baseline['cases']:
            self.assertIs(item['required'], True)
            self.assertEqual(item['environment'], variants[item['variant_id']]['environment'])
        for identity in required_ids():
            for variant in ('WIN-x64-clean', 'MAC-x86_64-clean', 'MAC-aarch64-clean'):
                self.assertIn((identity, variant), pairs)
        with (area/'obligations-by-variant.tsv').open(encoding='utf-8') as stream:
            rows = list(csv.DictReader(stream, delimiter='\t'))
        self.assertEqual({(item['requirement_id'],item['variant_id']) for item in rows}, pairs)
        self.assertTrue(all(item['status'] in {'OPEN','BLOCKED'} and not item['run_id'] for item in rows))
        self.assertFalse(baseline['owner_approved_composition'])


class LedgerAdapterRegression(unittest.TestCase):
    def setUp(self):
        import importlib.util
        self.temp = tempfile.TemporaryDirectory(prefix='uchenik-f1-adapter-')
        self.env = patch.dict(os.environ, UCHENIK_HOME=self.temp.name)
        self.env.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.env.stop)
        path = Path(__file__).resolve().parents[2] / 'probes/test-safety-f1.py'
        spec = importlib.util.spec_from_file_location('f1_adapter_fixture', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self.fixture = module.F1('test_positive_synthetic_not_acceptance')
        self.fixture.setUp()
        self.receipt = self.fixture.receipt
        self.trust = self.fixture.trust
        self.baseline = self.fixture.baseline
        # Только симуляция отдельного доверенного caller. Не live-свидетельство продукта.
        self.receipt.update(mode='live', status='LIVE_PASS', reviewer='independent-test-fixture')
        self.fixture.attest()
        execution = self.trust['executions'][self.receipt['run_id']]
        execution.update(mode='live', reviewer_identity='independent-test-fixture', content_verified=True)
        self.trust['reviewers'] = {'independent-test-fixture': {'independent':True}}
        import sqlite3
        self.db = sqlite3.connect(Path(self.temp.name)/'operator-replay.sqlite')
        self.addCleanup(self.db.close)

    def cli_inputs(self):
        import hashlib
        root = Path(self.temp.name)
        operator = root/'operator'
        operator.mkdir(exist_ok=True)
        inputs = root/'inputs'
        inputs.mkdir(exist_ok=True)
        paths = {'receipt': inputs/'receipt.json', 'baseline': inputs/'baseline.json',
                 'trust-file': operator/'trust.json', 'evidence-root': self.fixture.root,
                 'store': operator/'cli-replay.sqlite', 'ledger-home': root/'product-home',
                 'output': root/'reports/result.json'}
        for key, value in (('receipt', self.receipt), ('baseline', self.baseline), ('trust-file', self.trust)):
            paths[key].write_text(json.dumps(value), encoding='utf-8')
        pin = hashlib.sha256(paths['trust-file'].read_bytes()).hexdigest()
        return paths, pin

    def run_cli(self, paths, pin, optimized=False):
        import subprocess
        import sys
        script = Path(__file__).resolve().parents[2]/'probes/accept-installed.py'
        command = [sys.executable, '-B', '-I'] + (['-O'] if optimized else []) + [str(script), '--verify-receipt']
        for key, value in paths.items():
            command.extend(['--' + key, str(value)])
        command.extend(['--trust-sha256', pin])
        # Только собственные временные данные; команды из receipt не исполняются.
        env = {key:value for key, value in os.environ.items() if key.upper() in
               {'SYSTEMROOT', 'WINDIR', 'PATH', 'COMSPEC', 'PATHEXT', 'SYSTEMDRIVE'}}
        env.update(UCHENIK_HOME=self.temp.name, UCHENIK_VAULT='memory', USERPROFILE=self.temp.name,
                   HOME=self.temp.name, APPDATA=self.temp.name, LOCALAPPDATA=self.temp.name)
        return subprocess.run(command, env=env, cwd=self.temp.name, capture_output=True, timeout=30)

    def test_real_cli_uses_explicit_external_context_and_durable_replay(self):
        paths, pin = self.cli_inputs()
        result = self.run_cli(paths, pin)
        self.assertEqual(result.returncode, 2, result.stderr.decode(errors='replace'))
        report = json.loads(paths['output'].read_text(encoding='utf-8'))
        self.assertFalse(report['final_acceptance'])
        self.assertEqual(report['item']['status'], 'LIVE_PASS')
        self.assertEqual(report['progress']['pending_count'], 215)
        original = paths['output'].read_bytes()
        self.assertEqual(self.run_cli(paths, pin).returncode, 1)
        self.assertEqual(paths['output'].read_bytes(), original)
        paths['output'] = Path(self.temp.name)/'reports/replay.json'
        self.assertEqual(self.run_cli(paths, pin, optimized=True).returncode, 1)

    def test_cli_refuses_unpinned_or_product_located_trust_and_store(self):
        paths, pin = self.cli_inputs()
        self.assertEqual(self.run_cli(paths, '0' * 64).returncode, 1)
        self.assertFalse(paths['output'].exists())
        paths['trust-file'] = self.fixture.root/'self-trust.json'
        paths['trust-file'].write_text(json.dumps(self.trust), encoding='utf-8')
        self.assertEqual(self.run_cli(paths, pin).returncode, 1)
        self.assertFalse(paths['output'].exists())
        paths, pin = self.cli_inputs()
        paths['store'] = paths['ledger-home']/'self-replay.sqlite'
        self.assertEqual(self.run_cli(paths, pin).returncode, 1)
        self.assertFalse(paths['output'].exists())

    def test_cli_tamper_and_synthetic_fail_also_under_optimization(self):
        paths, pin = self.cli_inputs()
        (self.fixture.root/'result.txt').write_text('changed', encoding='utf-8')
        self.assertEqual(self.run_cli(paths, pin, optimized=True).returncode, 1)
        self.assertFalse(paths['store'].exists() and paths['store'].stat().st_size > 0)

    def test_cli_unknown_usage_never_closes_requirement_under_optimization(self):
        self.receipt['usage'].update(status='unknown', amount=None)
        self.fixture.attest()
        self.trust['executions'][self.receipt['run_id']].update(
            mode='live', reviewer_identity='independent-test-fixture', content_verified=True)
        paths, pin = self.cli_inputs()
        result = self.run_cli(paths, pin, optimized=True)
        self.assertEqual(result.returncode, 1, result.stderr.decode(errors='replace'))
        self.assertFalse((paths['ledger-home']/'requirement-ledger.json').exists())
        from uchenik import ledger
        self.assertFalse(ledger.resume()['done'])

    def close(self, receipt=None):
        from uchenik.ledger import close
        return close('UC14', receipt or self.receipt, verifier_db=self.db, baseline=self.baseline,
                     evidence_root=self.fixture.root, trust=self.trust)

    def test_external_verified_receipt_has_a_working_path_but_not_global_acceptance(self):
        from uchenik import ledger
        result = self.close()
        self.assertEqual(result['status'], 'LIVE_PASS')
        self.assertFalse(result['acceptance'])
        progress = ledger.resume(verifier_db=self.db, baseline=self.baseline, trust=self.trust)
        self.assertFalse(progress['done'])
        self.assertEqual(len(progress['uncovered_requirements']), 215)
        self.assertFalse(ledger.resume()['done'])

    def test_public_close_cannot_accept_client_supplied_trust(self):
        from uchenik import ledger
        with self.assertRaises(ValueError):
            ledger.close('UC14', {**self.receipt, 'trust':self.trust})

    def test_replay_and_tampered_artifact_rejected(self):
        from uchenik.receipt_verifier import ReceiptRejected
        self.close()
        with self.assertRaises(ReceiptRejected):
            self.close()
        (self.fixture.root/'result.txt').write_text('tampered', encoding='utf-8')
        with self.assertRaises(ReceiptRejected):
            self.close()

    def test_synthetic_receipt_never_closes_requirement(self):
        from uchenik.receipt_verifier import ReceiptRejected
        self.receipt.update(mode='synthetic', status='SYNTHETIC_PASS', reviewer=None)
        with self.assertRaises(ReceiptRejected):
            self.close()

