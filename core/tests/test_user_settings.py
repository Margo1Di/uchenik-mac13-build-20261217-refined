"""Собственная настройка поставщика: без сети, реальных ключей и чужого vault."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from uchenik import settings
from uchenik.os_vault import MemoryVault, OsKeyringVault, VaultError


class UserProviderSettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='uchenik-own-provider-')
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.environment = patch.dict(os.environ, {'UCHENIK_HOME':str(self.home)})
        self.environment.start();self.addCleanup(self.environment.stop)
        self.store = MemoryVault()
        self.backend = patch.object(settings, 'vault', return_value=self.store)
        self.backend.start();self.addCleanup(self.backend.stop)
        self.network = patch('socket.create_connection', side_effect=AssertionError('Настройка не обращается к поставщику'))
        self.network.start();self.addCleanup(self.network.stop)

    def initial(self):
        settings.save_settings(base_url='https://first.example/v1', model='own-model', api_key='fixture-only-first')
        return (self.home/'settings.json').read_bytes()

    def test_new_user_has_no_owner_provider_and_seller_urls_are_public(self):
        public = settings.load_public()
        self.assertEqual(public['base_url'], '')
        self.assertEqual(public['model'], '')
        self.assertFalse(public['key_set'])
        self.assertTrue(all('base_url' in item for item in public['sellers']))

    def test_known_gateway_root_is_api_path_not_a_new_provider_or_key_transfer(self):
        public = settings.save_settings(base_url='https://api.mwapi.dev', model='own-model', api_key='synthetic-only')
        before = (self.home/'settings.json').read_bytes()
        with patch.object(self.store, 'set') as changed:
            public = settings.load_public()
            changed.assert_not_called()
        self.assertEqual(public['base_url'], 'https://api.mwapi.dev')
        self.assertEqual(public['effective_base_url'], 'https://api.mwapi.dev/v1')
        self.assertEqual((self.home/'settings.json').read_bytes(), before)
        self.assertNotIn('synthetic-only', json.dumps(public))
        for address in ('https://api.mwapi.dev/v1', 'https://api.mwapi.dev/custom',
                        'https://api.mwapi.dev.other.example', 'https://other.example',
                        'http://api.mwapi.dev'):
            self.assertEqual(settings.provider_api_base_url(address), address)

    def test_endpoint_change_needs_explicit_key_and_preserves_previous_setting_on_refusal(self):
        before = self.initial()
        with self.assertRaisesRegex(ValueError, 'не переносится автоматически'):
            settings.save_settings(base_url='https://second.example/v1', model='other-model')
        self.assertEqual((self.home/'settings.json').read_bytes(), before)
        self.assertEqual(settings.read_key(), 'fixture-only-first')

    def test_unreadable_vault_cannot_be_treated_as_absent_key_on_route_change(self):
        before = self.initial()
        with patch.object(self.store, 'get', side_effect=VaultError('controlled locked vault')), \
             patch.object(self.store, 'set') as changed:
            with self.assertRaisesRegex(ValueError, 'хранилище не открылось'):
                settings.save_settings(base_url='https://second.example/v1', model='other-model')
            changed.assert_not_called()
        self.assertEqual((self.home/'settings.json').read_bytes(), before)
        self.assertEqual(settings.read_key(), 'fixture-only-first')

    def test_vault_refusal_does_not_change_endpoint_or_model(self):
        before = self.initial()
        with patch.object(self.store, 'set', side_effect=VaultError('controlled rejection')):
            with self.assertRaises(ValueError):
                settings.save_settings(base_url='https://second.example/v1', model='other-model', api_key='fixture-only-second')
        self.assertEqual((self.home/'settings.json').read_bytes(), before)
        self.assertEqual(settings.read_key(), 'fixture-only-first')

    def test_failed_config_replace_restores_key_and_original_file(self):
        before = self.initial()
        with patch.object(settings.os, 'replace', side_effect=OSError('controlled disk failure')):
            with self.assertRaises(OSError):
                settings.save_settings(base_url='https://second.example/v1', model='other-model', api_key='fixture-only-second')
        self.assertEqual((self.home/'settings.json').read_bytes(), before)
        self.assertEqual(settings.read_key(), 'fixture-only-first')
        self.assertEqual(list(self.home.glob('settings.json.*.tmp')), [])

    def test_new_route_revokes_old_financial_consent_before_key_change(self):
        self.initial()
        events = []
        original = self.store.set
        def set_key(account, value):
            events.append('key')
            original(account, value)
        with patch('uchenik.model_policy.revoke', side_effect=lambda:events.append('revoke')), \
             patch.object(self.store, 'set', side_effect=set_key):
            result = settings.save_settings(base_url='https://second.example/v1', model='other-model', api_key='fixture-only-second')
        self.assertEqual(events, ['revoke','key'])
        self.assertEqual(result['base_url'], 'https://second.example/v1')
        self.assertEqual(result['model'], 'other-model')
        self.assertTrue(result['key_set'])
        self.assertNotIn('fixture-only', json.dumps(result))
        self.assertNotIn('fixture-only', (self.home/'settings.json').read_text(encoding='utf-8'))

    def test_explicit_empty_model_does_not_reuse_previous_provider_model(self):
        self.initial()
        result = settings.save_settings(seller='other', base_url='https://second.example/v1', model='', api_key='fixture-only-second')
        self.assertEqual(result['model'], '')
        self.assertEqual(result['base_url'], 'https://second.example/v1')
        self.assertFalse(result['model_policy']['model_starts_allowed'])

    def test_empty_other_destination_does_not_reuse_previous_endpoint(self):
        self.initial()
        result = settings.save_settings(seller='other', base_url='', model='', clear_key=True)
        self.assertEqual(result['base_url'], '')
        self.assertEqual(result['model'], '')
        self.assertFalse(result['key_set'])

    def test_key_replacement_at_same_endpoint_revokes_previous_consent(self):
        self.initial()
        with patch('uchenik.model_policy.revoke') as revoke:
            settings.save_settings(api_key='fixture-only-second')
        revoke.assert_called_once_with()

    def test_clear_key_must_be_confirmed_by_backend(self):
        before = self.initial()
        with patch.object(self.store, 'delete', side_effect=VaultError('controlled refusal')):
            with self.assertRaises(ValueError):settings.save_settings(clear_key=True)
        self.assertEqual((self.home/'settings.json').read_bytes(), before)
        self.assertTrue(settings.load_public()['key_set'])
        self.assertFalse(settings.save_settings(clear_key=True)['key_set'])


class OsVaultDeleteTests(unittest.TestCase):
    def test_failed_delete_is_not_reported_as_success(self):
        backend = object.__new__(OsKeyringVault)
        backend._ring = Mock()
        backend._ring.delete_password.side_effect = OSError('controlled refusal')
        backend._ring.get_password.return_value = 'fixture-still-present'
        with patch('uchenik.os_vault.service_name', return_value='fixture-only-service'):
            with self.assertRaises(VaultError):backend.delete('fixture-account')
            backend._ring.get_password.return_value = None
            backend.delete('fixture-account')
