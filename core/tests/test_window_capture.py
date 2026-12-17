"""Проверка адаптера на fake native API; не нативная приёмка захвата."""
from __future__ import annotations

import copy
import ctypes
from ctypes import wintypes
import io
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from uchenik import capture, window_capture


class SelectedWindowTests(unittest.TestCase):
    def setUp(self):
        self.identity = {"hwnd": 10, "pid": 20, "created": 30}
        self.native_state = copy.deepcopy(self.identity)
        self.calls = []
        test = self
        class Native:
            def identity(self, hwnd):
                test.calls.append(("identity", hwnd))
                return copy.deepcopy(test.native_state)
            def render(self, selected):
                test.calls.append(("render", selected["hwnd"]))
                return capture.png_frame("synthetic")
        self.api = Native()

    def test_selected_identity_is_checked_twice(self):
        with patch.object(window_capture, "_native", return_value=self.api):
            png = window_capture.capture_window(self.identity)
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertEqual(self.calls, [("identity", 10), ("render", 10), ("identity", 10)])

    def test_changed_process_is_rejected_before_render(self):
        self.native_state["created"] = 31
        with patch.object(window_capture, "_native", return_value=self.api):
            with self.assertRaises(window_capture.NativeWindowError):
                window_capture.capture_window(self.identity)
        self.assertEqual(self.calls, [("identity", 10)])

    def test_change_during_render_discards_frame(self):
        def render(hwnd):
            self.native_state["pid"] = 21
            return capture.png_frame("synthetic")
        self.api.render = render
        with patch.object(window_capture, "_native", return_value=self.api):
            with self.assertRaises(window_capture.NativeWindowError):
                window_capture.capture_window(self.identity)

    def test_native_failure_does_not_fallback(self):
        with patch.object(self.api, "render", side_effect=OSError("synthetic failure")) as render:
            with patch.object(window_capture, "_native", return_value=self.api):
                with self.assertRaises(OSError):
                    window_capture.capture_window(self.identity)
            render.assert_called_once_with(self.identity)

    def test_invalid_bindings_never_open_native(self):
        with patch.object(window_capture, "_native", side_effect=AssertionError("native must not run")):
            for value in ({}, None, {"hwnd": True, "pid": 2, "created": 3}, {"hwnd": 1, "pid": 0, "created": 3}):
                with self.subTest(value=value), self.assertRaises(window_capture.NativeWindowError):
                    window_capture.capture_window(value)

    def test_capture_routes_only_selected_native_binding(self):
        with patch.object(capture, "_catalog", [{"id": "win:10", "title": "Synthetic lesson", "native": self.identity}]), \
             patch.object(capture, "_selected_id", ""), patch.object(capture, "_selected_native", {}), \
             patch.object(capture, "_selected_title", ""), patch.object(capture.sys, "platform", "win32"), \
             patch.object(window_capture, "capture_window", return_value=b"synthetic png") as grab:
            with self.assertRaises(OSError):
                capture.grab_png()
            capture.select_source("win:10")
            self.assertEqual(capture.grab_png(), b"synthetic png")
            grab.assert_called_once_with(self.identity)


class RenderBufferTests(unittest.TestCase):
    def render_api(self, black=False, print_ok=True):
        calls = []
        class User:
            def GetWindowRect(self, hwnd, rect):
                rect._obj.left = rect._obj.top = 0
                rect._obj.right = rect._obj.bottom = 4
                return True
            def GetDC(self, hwnd):
                return 1
            def PrintWindow(self, hwnd, dc, flags):
                calls.append(("print", hwnd, flags))
                return print_ok
            def ReleaseDC(self, hwnd, dc):
                calls.append("release-dc")
        class Gdi:
            def CreateCompatibleDC(self, dc):
                return 2
            def CreateCompatibleBitmap(self, dc, width, height):
                return 3
            def SelectObject(self, dc, bitmap):
                calls.append(("select", bitmap))
                return 4
            def PatBlt(self, *args):
                calls.append("clear")
                return True
            def GetDIBits(self, dc, bitmap, start, height, buffer, header, usage):
                # Тест падает, если bitmap ещё выбран в контекст рисования.
                if not calls or calls[-1] != ("select", 4):
                    raise AssertionError("bitmap must be deselected before GetDIBits")
                payload = bytes(64) if black else bytes([0, 0, 255, 0, 255, 255, 255, 0]) * 8
                ctypes.memmove(buffer, payload, len(payload))
                return height
            def DeleteObject(self, bitmap):
                calls.append("delete-bitmap")
            def DeleteDC(self, dc):
                calls.append("delete-dc")
        api = window_capture._Win32.__new__(window_capture._Win32)
        api.ctypes, api.wt, api.user, api.gdi = ctypes, wintypes, User(), Gdi()
        return api, calls

    def test_pixels_and_cleanup_without_native_capture(self):
        from PIL import Image
        api, calls = self.render_api()
        payload = api._render_printwindow(10)
        with Image.open(io.BytesIO(payload)) as image:
            self.assertEqual(image.size, (4, 4))
            self.assertEqual(list(image.getdata()), [(255, 0, 0), (255, 255, 255)] * 8)
        self.assertLess(calls.index("clear"), calls.index(("print", 10, 2)))
        self.assertEqual(calls[-3:], ["delete-bitmap", "delete-dc", "release-dc"])

    def test_black_or_failed_frame_is_rejected_and_cleaned(self):
        for black, print_ok in ((True, True), (False, False)):
            api, calls = self.render_api(black=black, print_ok=print_ok)
            with self.assertRaises(window_capture.NativeWindowError):
                api._render_printwindow(10)
            self.assertEqual(calls[-3:], ["delete-bitmap", "delete-dc", "release-dc"])


class CaptureTruthfulnessTests(unittest.TestCase):
    def test_failed_moment_is_not_reported_saved(self):
        with patch.object(capture, "capture_once", return_value={"status": "failed", "summary": "synthetic failure"}), \
             patch.object(capture, "import_files", side_effect=AssertionError("must not save success note")):
            self.assertEqual(capture.remember_moment(None), {"status": "failed", "summary": "synthetic failure"})

    def test_screen_question_denied_before_capture_or_credentials(self):
        with patch.object(capture, "capture_once", side_effect=AssertionError("must not capture")):
            result = capture.ask_screen(None)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["error"], "MODEL_BUDGET_REQUIRED")
        self.assertFalse(result["model_called"])


class IsolatedWgcTests(unittest.TestCase):
    selected = {"hwnd": 10, "pid": 20, "created": 30}

    def test_two_successive_children_and_crashes_leave_parent_alive(self):
        import os
        import sys
        parent = os.getpid()
        png = window_capture._video_png(WgcTests().image())
        children = []
        def command(selected, folder):
            self.assertEqual(selected, self.selected)
            script = ("import os,pathlib; "
                      f"pathlib.Path({str(Path(folder) / 'frame.png')!r}).write_bytes({png!r}); "
                      f"pathlib.Path({str(Path(folder) / 'pid')!r}).write_text(str(os.getpid()))")
            return [sys.executable, "-c", script]
        real_run = window_capture.subprocess.run
        def run(args, **kwargs):
            result = real_run(args, **kwargs)
            children.append(result.returncode)
            return result
        with patch.object(window_capture, "_worker_command", side_effect=command), \
             patch.object(window_capture.subprocess, "run", side_effect=run):
            for _ in range(2):
                self.assertTrue(window_capture._render_isolated(self.selected).startswith(b"\x89PNG"))
        self.assertEqual(children, [0, 0])
        # Настоящий аварийный выход двух дочерних процессов (не mock исключения).
        with patch.object(window_capture, "_worker_command", return_value=[sys.executable, "-c", "import os; os._exit(7)"]):
            for _ in range(2):
                with self.assertRaisesRegex(window_capture.NativeWindowError, "0x00000007"):
                    window_capture._render_isolated(self.selected)
        self.assertEqual(os.getpid(), parent)

    def test_timeout_is_bounded_and_worker_is_reaped(self):
        import sys
        with patch.object(window_capture, "_worker_command", return_value=[sys.executable, "-c", "import time; time.sleep(30)"]), \
             patch.object(window_capture, "_WORKER_TIMEOUT", 0.15):
            with self.assertRaisesRegex(window_capture.NativeWindowError, "5 секунд"):
                window_capture._render_isolated(self.selected)

    def test_frozen_and_development_commands_keep_exact_identity(self):
        import json
        import sys
        for frozen in (False, True):
            with patch.object(sys, "frozen", frozen, create=True):
                args = window_capture._worker_command(self.selected, "folder")
            self.assertEqual(args[0], sys.executable)
            self.assertEqual(json.loads(args[-2]), self.selected)
            self.assertEqual(args[-3], "--wgc-frame-worker")
            self.assertEqual("-m" in args, not frozen)

    def test_worker_rejects_changed_identity_before_and_after_capture(self):
        import json
        import tempfile
        from types import SimpleNamespace
        for identities in ([dict(self.selected, pid=21)], [self.selected, dict(self.selected, created=31)]):
            with tempfile.TemporaryDirectory(prefix="uchenik-wgc-") as folder, \
                 patch.object(window_capture, "_native", return_value=SimpleNamespace(identity=Mock(side_effect=identities))), \
                 patch.object(window_capture, "_render_wgc", return_value=b"png") as render:
                self.assertEqual(window_capture.wgc_frame_worker(json.dumps(self.selected), folder), 3)
                self.assertEqual(render.call_count, len(identities) - 1)
                self.assertFalse((Path(folder) / "frame.png").exists())


class WgcTests(unittest.TestCase):
    def image(self, center=None):
        from PIL import Image
        image = Image.new("RGB", (80, 80))
        for x in range(80):
            for y in range(80):
                image.putpixel((x, y), (255, 255, 255) if (x + y) % 2 else (20, 20, 20))
        if center is not None:
            image.paste(center, (20, 20, 60, 60))
        return image

    def test_uniform_center_is_rejected_despite_detailed_browser(self):
        for color in (0, 128, 255):
            with self.subTest(color=color), self.assertRaises(window_capture.NativeWindowError):
                window_capture._video_png(self.image((color, color, color)))

    def test_empty_inner_player_is_rejected_with_contrast_at_old_crop_edges(self):
        image = self.image()
        image.paste((40, 38, 34), (30, 30, 50, 50))
        # Прежняя область 20:60 включает контраст страницы вокруг пустого плеера.
        self.assertGreater(image.crop((20, 20, 60, 60)).convert("L").getextrema()[1], 200)
        with self.assertRaises(window_capture.NativeWindowError):
            window_capture._video_png(image)

    def test_contentful_center_is_accepted(self):
        self.assertTrue(window_capture._video_png(self.image()).startswith(b"\x89PNG"))

    def test_native_render_uses_wgc_without_printwindow(self):
        api = window_capture._Win32.__new__(window_capture._Win32)
        selected = {"hwnd": 10, "pid": 20, "created": 30}
        with patch.object(window_capture, "_render_isolated", return_value=b"png") as wgc, \
             patch.object(api, "_render_printwindow", side_effect=AssertionError("no fallback")):
            self.assertEqual(api.render(selected), b"png")
            wgc.assert_called_once_with(selected)
        with patch.object(window_capture, "_render_isolated", side_effect=OSError("unavailable")), \
             patch.object(api, "_render_printwindow", side_effect=AssertionError("no fallback")):
            with self.assertRaises(OSError):
                api.render(selected)

    def fake_wgc(self, image=None, closed=False, timeout=False):
        from types import SimpleNamespace
        from unittest.mock import Mock
        import numpy as np
        events = {}
        outer = Mock()
        internal = Mock()
        constructor = Mock()
        instance = constructor.return_value
        instance.event.side_effect = lambda callback: events.setdefault(callback.__name__, callback)
        def start():
            if closed:
                events["on_closed"]()
            elif not timeout:
                pixels = np.array(image)
                bgra = np.empty((80, 80, 4), dtype=np.uint8)
                bgra[:, :, :3] = pixels[:, :, ::-1]
                bgra[:, :, 3] = 255
                events["on_frame_arrived"](SimpleNamespace(width=80, height=80, frame_buffer=bgra), internal)
            return outer
        instance.start_free_threaded.side_effect = start
        return constructor, outer, internal

    def test_wgc_receives_exact_hwnd_and_returns_rgb(self):
        from PIL import Image
        constructor, outer, internal = self.fake_wgc(self.image())
        with patch.dict("sys.modules", {"windows_capture": type("Binding", (), {"WindowsCapture": constructor})}):
            result = window_capture._render_wgc(10)
        constructor.assert_called_once_with(window_hwnd=10, monitor_index=None,
                                           window_name=None, cursor_capture=False, secondary_window=False)
        with Image.open(io.BytesIO(result)) as image:
            self.assertEqual(image.getpixel((0, 0)), (20, 20, 20))
            self.assertEqual(image.getpixel((0, 1)), (255, 255, 255))
        internal.stop.assert_called_once()
        outer.stop.assert_called_once()

    def test_empty_center_closed_window_and_timeout_fail_closed(self):
        for options in ({"image": self.image((0, 0, 0))}, {"closed": True}, {"timeout": True}):
            constructor, outer, internal = self.fake_wgc(**options)
            with self.subTest(options=list(options)), \
                 patch.dict("sys.modules", {"windows_capture": type("Binding", (), {"WindowsCapture": constructor})}), \
                 patch.object(window_capture, "_WGC_TIMEOUT", 0.001), \
                 self.assertRaises(window_capture.NativeWindowError):
                window_capture._render_wgc(10)
            outer.stop.assert_called_once()
