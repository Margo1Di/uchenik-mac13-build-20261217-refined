"""Изолированные проверки Mac 12; не открывают устройства и не устанавливают драйвер."""
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch, Mock
from uchenik import mac_audio, loopback


class Mac12AudioTests(unittest.TestCase):
    def test_version_strategy(self):
        for version, expected in [('12.0', True), ('12.7.6', True), ('13.0', False), ('15.0', False), ('', False)]:
            with self.subTest(version=version), patch.object(mac_audio.sys, 'platform', 'darwin'), \
                    patch.object(mac_audio.platform, 'mac_ver', return_value=(version, (), '')):
                self.assertEqual(mac_audio.uses_blackhole(), expected)

    def test_modern_mac_does_not_probe_or_require_driver(self):
        with patch.object(mac_audio, 'uses_blackhole', return_value=False), \
                patch.object(mac_audio.subprocess, 'run') as run:
            self.assertEqual(mac_audio.status(), {})
            run.assert_not_called()

    def test_missing_driver_status_is_read_only(self):
        result = Mock(returncode=0, stdout=json.dumps({'major': 12, 'blackhole_installed': False}))
        with patch.object(mac_audio, 'uses_blackhole', return_value=True), \
                patch.object(mac_audio.subprocess, 'run', return_value=result) as run:
            found = mac_audio.status()
            self.assertFalse(found['available'])
            self.assertTrue(found['install_required'])
            self.assertEqual(found['capture_scope'], 'computer_output')
            self.assertIn('весь звук', found['label'])
            self.assertEqual(run.call_args.args[0], [str(mac_audio.legacy_path()), 'status'])

    def test_broken_helper_does_not_assert_driver_missing(self):
        for result in (Mock(returncode=2, stdout=b''), Mock(returncode=0, stdout=b'{}')):
            with patch.object(mac_audio, 'uses_blackhole', return_value=True), \
                    patch.object(mac_audio.subprocess, 'run', return_value=result):
                found = mac_audio.status()
                self.assertFalse(found['available'])
                self.assertFalse(found['install_required'])

    def test_existing_system_audio_consent_is_not_global_output_consent(self):
        with patch.object(mac_audio, 'status') as status:
            for binding in ({}, {'system_audio_consent': True}, {'computer_output_consent': True},
                            {'system_audio_consent': True, 'computer_output_consent': 'yes'}):
                with self.subTest(binding=binding), self.assertRaises(OSError):
                    mac_audio.audio_args(binding)
            status.assert_not_called()

    def test_both_consents_and_present_driver_select_only_blackhole(self):
        binding = {'system_audio_consent': True, 'computer_output_consent': True}
        with patch.object(mac_audio, 'status', return_value={'available': True}):
            self.assertEqual(mac_audio.audio_args(binding),
                             [str(mac_audio.legacy_path()), 'audio', '--consent-computer-output'])
        with patch.object(mac_audio, 'status', return_value={'available': False, 'note': 'missing'}):
            with self.assertRaisesRegex(OSError, 'missing'):
                mac_audio.audio_args(binding)

    def test_blackhole_scope_is_not_selected_app(self):
        with patch.object(loopback.sys, 'platform', 'darwin'), \
                patch.object(mac_audio, 'uses_blackhole', return_value=True):
            self.assertEqual(loopback._audio_source(), 'blackhole-output')
            self.assertEqual(loopback._audio_scope(), 'computer_output')

    def test_old_schedule_cannot_enable_global_route(self):
        binding = {'system_audio_consent': True}
        with patch('uchenik.coursebook.trusted_session', return_value=True), \
                patch.object(loopback, '_audio_source', return_value='blackhole-output'), \
                patch.object(loopback, 'sound_status', return_value={'source': 'blackhole-output'}), \
                patch.object(loopback.threading, 'Thread') as thread:
            found = loopback.start_listen(binding=binding)
            self.assertEqual(found['status'], 'blocked')
            self.assertFalse(found['hear'])
            thread.assert_not_called()


if __name__ == '__main__':
    unittest.main()
