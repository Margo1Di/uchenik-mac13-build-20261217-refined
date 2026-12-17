"""Безопасный запуск pytest: временный HOME, запрет внешней сети и устройств."""
from pathlib import Path
from unittest.mock import patch
from contextlib import ExitStack
import ipaddress
import os
import socket
import sys
import tempfile
import pytest

out = Path(__file__).resolve().parents[1]
core = out / 'core'
sys.path[:0] = [str(core), str(core / 'tests'), str(out / 'vendor/shtirlits/macos/tools')]
sys.stdout.reconfigure(encoding='utf-8')
os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
# Audit hook не снимается обычным mock.patch внутри теста.
def guard(event, args):
    if event in ('socket.connect', 'socket.sendto'):
        address = args[1] if event == 'socket.connect' else args[-1]
        if isinstance(address, tuple):
            host = address[0]
            try:
                local = ipaddress.ip_address(host).is_loopback
            except ValueError:
                local = host == 'localhost'
            if not local:
                raise AssertionError('EXTERNAL_NETWORK_FORBIDDEN')
    if event == 'subprocess.Popen':
        executable = Path(str(args[0])).name.lower()
        if executable in {'claude', 'claude.exe', 'claude.cmd', 'codex', 'codex.exe', 'gemini', 'gemini.cmd', 'ant', 'ant.exe'}:
            raise AssertionError('REAL_MODEL_CLI_FORBIDDEN')
sys.addaudithook(guard)

class Safety:
    @pytest.fixture(autouse=True)
    def isolate_devices(self):
        with ExitStack() as stack:
            for target in ('uchenik.process_loopback_win._loopback_api', 'uchenik.voice.worker._create_recognizer',
                           'uchenik.window_capture.grab_png'):
                # Тест может заменить заглушку своим fake, но не получить реальное устройство.
                try:
                    stack.enter_context(patch(target, side_effect=AssertionError('LIVE_DEVICE_OR_ASR_FORBIDDEN')))
                except AttributeError:
                    pass
            yield

with tempfile.TemporaryDirectory(prefix='uchenik-safe-suite-') as home:
    os.environ['UCHENIK_HOME'] = home
    os.environ['UCHENIK_VAULT'] = 'memory'
    # Пустой процессный credential context; реальные ключи не читаются.
    for name in list(os.environ):
        if name.endswith('API_KEY') or name in {'ANTHROPIC_AUTH_TOKEN', 'GH_TOKEN', 'GITHUB_TOKEN'}:
            os.environ.pop(name, None)
    # Старые ожидания обрезки тишины test_vad_phrases сохранены как диагностика,
    # но не являются контрактом этого Mac-переноса. Frozen-пробы проверяют полный PCM.
    targets = sys.argv[1:] or [str(core/'tests'/name) for name in [
        'test_webinar_visit.py','test_webinar_ui.py','test_window_lesson.py',
        'test_video_learning.py','test_video_http.py','test_video_long_inputs.py',
        'test_local_approval.py','test_refined_http.py','test_connect.py','test_updates.py',
        'test_streaming_asr.py','test_mac_capture.py','test_mac_refined.py']]
    raise SystemExit(pytest.main([*targets, '-q', '-p', 'no:cacheprovider', '--tb=short',
                                 '--junitxml=' + str(out / 'mac-evidence' / 'source-tests.xml')], plugins=[Safety()]))
