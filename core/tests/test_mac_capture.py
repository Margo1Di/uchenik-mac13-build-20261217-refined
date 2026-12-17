"""Контракт Mac-адаптера; устройства/права не подменяются реальным доступом."""
import struct
import unittest
from unittest.mock import patch
import numpy as np
from uchenik import capture, mac_capture, loopback


class MacCaptureTests(unittest.TestCase):
    def test_packet_split_and_two_packets(self):
        raw = np.array([.1, -.2, .0], dtype='<f4').tobytes()
        packet = struct.pack('<Id', len(raw), 12.5) + raw
        data = bytearray(packet[:10])
        self.assertIsNone(mac_capture.parse_packet(data))
        data.extend(packet[10:] + packet)
        first, pts = mac_capture.parse_packet(data)
        np.testing.assert_allclose(first, [.1, -.2, 0])
        self.assertEqual(pts, 12.5)
        self.assertIsNotNone(mac_capture.parse_packet(data))
        self.assertEqual(data, bytearray())

    def test_packet_rejects_bad_lengths_and_times(self):
        for size, pts in [(0, 0.), (256004, 0.), (7, 0.), (4, float('nan'))]:
            with self.subTest(size=size, pts=pts), self.assertRaises(OSError):
                mac_capture.parse_packet(bytearray(struct.pack('<Id', size, pts)))

    def test_packet_rejects_nonfinite_samples(self):
        packet = struct.pack('<Idf', 4, 1., float('inf'))
        with self.assertRaises(OSError):
            mac_capture.parse_packet(bytearray(packet))

    def test_identity_rejects_foreign_platform(self):
        with patch.object(mac_capture, '_run') as run:
            with self.assertRaises(OSError):
                mac_capture.identity({'hwnd': 1, 'pid': 3})
            run.assert_not_called()

    def test_mac_dispatch_does_not_use_windows(self):
        native = {'platform': 'darwin', 'pid': 3, 'window_id': 7}
        with patch.object(capture.sys, 'platform', 'darwin'), patch.object(mac_capture, 'identity', return_value=native) as check:
            self.assertEqual(capture.native_identity(native), native)
            check.assert_called_once_with(native)

    def test_stale_identity_blocks_before_pixels(self):
        with patch.object(mac_capture, 'identity', return_value={'pid': 2}), patch.object(mac_capture, '_run') as run:
            with self.assertRaises(OSError):
                mac_capture.capture_window({'pid': 1})
            run.assert_not_called()

    def test_identity_checked_after_pixels(self):
        with patch.object(mac_capture, 'identity', side_effect=[{'pid': 1}, {'pid': 2}]), patch.object(mac_capture, '_run', return_value=b'\x89PNG\r\n\x1a\n'):
            with self.assertRaises(OSError):
                mac_capture.capture_window({'pid': 1})

    def test_black_frame_is_rejected(self):
        import io
        from PIL import Image
        png = io.BytesIO()
        Image.new('RGB', (16, 16), 'black').save(png, format='PNG')
        native = {'pid': 1}
        with patch.object(mac_capture, 'identity', return_value=native), patch.object(mac_capture, '_run', return_value=png.getvalue()):
            with self.assertRaisesRegex(OSError, 'пустой или однородный'):
                mac_capture.capture_window(native)

    def test_valid_frame_checks_identity_after_pixels(self):
        import io
        from PIL import Image
        png = io.BytesIO()
        image = Image.new('RGB', (32, 32))
        image.putdata([(255, 255, 255) if x % 2 else (0, 0, 0) for x in range(1024)])
        image.save(png, format='PNG')
        native = {'pid': 1}
        with patch.object(mac_capture, 'identity', side_effect=[native, {'pid': 2}]) as check, patch.object(mac_capture, '_run', return_value=png.getvalue()):
            with self.assertRaisesRegex(OSError, 'во время съёмки'):
                mac_capture.capture_window(native)
            self.assertEqual(check.call_count, 2)

    def test_receiver_batches_and_drains_short_tail(self):
        import queue
        import threading
        from unittest.mock import MagicMock
        native = {'pid': 3}
        stop, finish, ready = threading.Event(), threading.Event(), threading.Event()
        samples = np.arange(160, dtype='<f4') / 1000
        packets = b'UCKPCM1\n' + b''.join(
            struct.pack('<Id', samples.nbytes, i * .01) + samples.tobytes() for i in range(12))
        child = MagicMock()
        child.wait.return_value = 0
        child.poll.return_value = None
        child.returncode = 0
        selector = MagicMock()
        selector.select.return_value = [object()]
        reads = iter([packets, b''])
        def read(*args):
            data = next(reads)
            if data:
                finish.set()
                stop.set()
            return data
        pending, done, errors = queue.Queue(256), threading.Event(), []
        with patch.object(loopback, '_stop', stop), patch.object(loopback, '_finish', finish), patch.object(loopback, '_ready', ready), \
             patch.object(loopback, '_selected_process', return_value=native) as selected, \
             patch.object(loopback, '_gap') as gap, patch.object(mac_capture, 'identity', return_value=native), \
             patch.object(mac_capture.subprocess, 'Popen', return_value=child), \
             patch.object(mac_capture.selectors, 'DefaultSelector', return_value=selector), \
             patch.object(mac_capture.os, 'read', side_effect=read):
            mac_capture.receive_process(None, {}, native, pending, done, errors, 0.)
        self.assertTrue(done.is_set())
        self.assertFalse(errors)
        self.assertEqual(selected.call_count, 1)
        self.assertEqual(pending.qsize(), 2)
        blocks = [pending.get_nowait(), pending.get_nowait()]
        self.assertEqual([len(item[0]) for item in blocks], [1600, 320])
        self.assertAlmostEqual(blocks[-1][2] - blocks[0][1], .12)
        self.assertFalse(any(item[3] for item in blocks))
        np.testing.assert_allclose(np.concatenate([item[0] for item in blocks]), np.tile(samples, 12))
        gap.assert_not_called()

    def test_receiver_cancel_marks_unrecognized_short_buffer(self):
        import queue
        import threading
        from unittest.mock import MagicMock
        native = {'pid': 3}
        stop, finish, ready = threading.Event(), threading.Event(), threading.Event()
        samples = np.zeros(800, dtype='<f4')
        packets = b'UCKPCM1\n' + struct.pack('<Id', samples.nbytes, 0.) + samples.tobytes()
        child, selector = MagicMock(), MagicMock()
        selector.select.return_value = [object()]
        def select(*args):
            if reader_called[0]:
                stop.set()
                return []
            return [object()]
        reader_called = [False]
        def read(*args):
            reader_called[0] = True
            return packets
        selector.select.side_effect = select
        child.poll.return_value = None
        pending, done, errors = queue.Queue(256), threading.Event(), []
        with patch.object(loopback, '_stop', stop), patch.object(loopback, '_finish', finish), patch.object(loopback, '_ready', ready), \
             patch.object(loopback, '_selected_process', return_value=native), patch.object(loopback, '_gap') as gap, \
             patch.object(mac_capture, 'identity', return_value=native), patch.object(mac_capture.subprocess, 'Popen', return_value=child), \
             patch.object(mac_capture.selectors, 'DefaultSelector', return_value=selector), patch.object(mac_capture.os, 'read', side_effect=read):
            mac_capture.receive_process(None, {}, native, pending, done, errors, 0.)
        self.assertTrue(done.is_set())
        self.assertFalse(errors)
        self.assertTrue(pending.empty())
        gap.assert_called_once()
        self.assertIn('нераспознанный звук', gap.call_args.args[0])
        self.assertAlmostEqual(gap.call_args.args[2] - gap.call_args.args[1], .05)

    def test_final_gap_uses_current_platform_source(self):
        binding = {k: k + '-fixture' for k in ('session_id', 'source_id', 'lesson_id', 'context_id')}
        with patch.object(loopback.sys, 'platform', 'darwin'), patch.object(loopback, '_started', 'fixture'):
            item = {**binding, 'source': 'screencapturekit-application', 'started_utc': 'fixture',
                    'start_seconds': 1., 'end_seconds': 2.,
                    'gap': 'Последний короткий пакет не передан распознаванию при остановке.'}
            self.assertEqual(loopback._final_gap_receipt(item, binding)['gap'], 'final_short_packet')
            with self.assertRaises(OSError):
                loopback._final_gap_receipt({**item, 'source': 'wasapi-process-loopback'}, binding)

    def test_parallel_monitor_rejects_dead_shell_and_replaced_core(self):
        import ast
        import io
        import json
        import threading
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        probe = Path(__file__).resolve().parents[2] / 'probes' / 'verify-mac.py'
        tree = ast.parse(probe.read_text(encoding='utf-8'))
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'watch_app')
        code = compile(ast.Module(body=[function], type_ignores=[]), str(probe), 'exec')
        for exitcode, found, error in [(1, 'original', 'Оболочка'), (None, 'replacement', 'Процесс ядра')]:
            with self.subTest(exitcode=exitcode, found=found):
                context = {'child': SimpleNamespace(poll=lambda: exitcode), 'health': {'instance_id': 'original'},
                           'monitor_stop': threading.Event(), 'monitor_errors': [], 'monitor_samples': [], 'json': json,
                           'urllib': SimpleNamespace(request=SimpleNamespace(urlopen=MagicMock(return_value=io.BytesIO(
                               json.dumps({'instance_id': found, 'status': 'ok', 'uptime_s': 70}).encode()))))}
                exec(code, context)
                context['watch_app']()
                self.assertEqual(len(context['monitor_errors']), 1)
                self.assertIn(error, context['monitor_errors'][0])
                self.assertFalse(context['monitor_samples'])

    def test_mac_source_is_not_wasapi_or_mic(self):
        with patch.object(loopback.sys, 'platform', 'darwin'):
            self.assertEqual(loopback._audio_source(), 'screencapturekit-application')
            self.assertEqual(loopback._audio_scope(), 'selected_application')


if __name__ == '__main__':
    unittest.main()
