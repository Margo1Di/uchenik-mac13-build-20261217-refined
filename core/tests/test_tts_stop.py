"""Проверка завершения TTS на fake process; никакой реальной озвучки."""
from __future__ import annotations

import subprocess
import threading
import unittest
from unittest.mock import patch

from uchenik.voice import speak, service


class FakeProcess:
    def __init__(self, ignore_terminate=False):
        self.exited = threading.Event()
        self.terminated = threading.Event()
        self.ignore = ignore_terminate
    def poll(self):
        return 0 if self.exited.is_set() else None
    def terminate(self):
        self.terminated.set()
        if not self.ignore:
            self.exited.set()
    def wait(self, timeout=None):
        if not self.exited.wait(timeout):
            raise subprocess.TimeoutExpired('synthetic-tts', timeout)
        return 0


class TtsStopTests(unittest.TestCase):
    def setUp(self):
        self.process = FakeProcess()
        self.created = threading.Event()
        self.release = threading.Event()
        self.done = []
        self.native = patch.object(speak, '_command', return_value=['synthetic-tts'])
        self.native.start()
        speak.bind(None)

    def tearDown(self):
        self.release.set()
        self.process.exited.set()
        speak.stop(timeout=1)
        self.native.stop()

    def popen(self, *args, **kwargs):
        self.created.set()
        return self.process

    def test_stop_terminates_and_waits_for_worker(self):
        with patch.object(speak, 'quiet_popen', side_effect=self.popen):
            self.assertTrue(speak.start('synthetic speech', 10, self.done.append))
            self.assertTrue(self.created.wait(1))
            result = speak.stop(timeout=1)
            self.assertTrue(result['stopped'])
            self.assertTrue(self.process.terminated.is_set())
            self.assertFalse(speak._WORKER.is_alive())
            self.assertEqual(self.done, [10])
            self.assertTrue(speak.stop()['stopped'])

    def test_stop_during_popen_does_not_miss_late_process(self):
        def delayed(*args, **kwargs):
            self.created.set()
            if not self.release.wait(2):
                raise RuntimeError('synthetic popen timed out')
            return self.process
        with patch.object(speak, 'quiet_popen', side_effect=delayed):
            self.assertTrue(speak.start('synthetic speech', 11, self.done.append))
            self.assertTrue(self.created.wait(1))
            self.assertEqual(speak.stop(timeout=0.01)['status'], 'stopping')
            self.release.set()
            self.assertTrue(speak.stop(timeout=1)['stopped'])
            self.assertTrue(self.process.terminated.is_set())
            self.assertEqual(self.done, [11])

    def test_process_ignoring_terminate_is_not_confirmed_stopped(self):
        self.process.ignore = True
        with patch.object(speak, 'quiet_popen', side_effect=self.popen):
            speak.start('synthetic speech', 12, self.done.append)
            self.assertTrue(self.created.wait(1))
            result = speak.stop(timeout=0.01)
            self.assertFalse(result['stopped'])
            self.assertEqual(result['status'], 'stopping')
            self.assertEqual(self.done, [])
            self.process.exited.set()
            self.assertTrue(speak.stop(timeout=1)['stopped'])

    def test_overlapping_speech_is_rejected(self):
        with patch.object(speak, 'quiet_popen', side_effect=self.popen) as popen:
            self.assertTrue(speak.start('first', 13, self.done.append))
            self.assertTrue(self.created.wait(1))
            self.assertFalse(speak.start('second', 14, self.done.append))
            self.assertEqual(popen.call_count, 1)

    def test_service_does_not_announce_stop_before_ack(self):
        with patch.object(service, 'status', return_value={'state': 'speaking'}), \
             patch.object(service, 'stop', return_value={'stopped': False, 'status': 'stopping'}), \
             patch.object(service, 'interrupt', side_effect=AssertionError('must not acknowledge')):
            result = service.interrupt_voice()
        self.assertEqual(result['status'], 'stopping')
        self.assertFalse(result['stopped_playback'])


class MediaStopTests(unittest.TestCase):
    def test_both_components_must_confirm(self):
        from uchenik import capture
        with patch.object(capture, 'stop_recording', return_value={'status': 'completed', 'running': False}), \
             patch.object(speak, 'stop', return_value={'stopped': False, 'status': 'stopping'}):
            self.assertEqual(capture.stop_media()['status'], 'stopping')
        with patch.object(capture, 'stop_recording', return_value={'status': 'completed', 'running': False}), \
             patch.object(speak, 'stop', return_value={'stopped': True, 'status': 'completed'}):
            self.assertEqual(capture.stop_media()['status'], 'completed')

    def test_capture_failure_does_not_skip_speech_stop(self):
        from uchenik import capture
        with patch.object(capture, 'stop_recording', side_effect=RuntimeError('synthetic failure')), \
             patch.object(speak, 'stop', return_value={'stopped': True, 'status': 'completed'}) as stop:
            self.assertEqual(capture.stop_media()['status'], 'stopping')
            stop.assert_called_once()
