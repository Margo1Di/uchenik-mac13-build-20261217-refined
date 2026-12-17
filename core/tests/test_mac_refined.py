"""Mac-допуск браузера без настоящего процесса, сети и устройств."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import pytest
from uchenik import browser


def test_mac_visit_reaches_browser_discovery():
    with patch.object(browser, 'os', SimpleNamespace(name='posix')), \
         patch.object(browser.sys, 'platform', 'darwin'), \
         patch.object(browser, 'validate_course_url', return_value='https://example.test/lesson'), \
         patch.object(browser, 'find_browser', return_value=None) as find:
        with pytest.raises(ValueError, match='Не найдены установленные'):
            browser.open_visit('synthetic', 'https://example.test/lesson')
        find.assert_called_once()


def test_unsupported_platform_does_not_open_browser():
    with patch.object(browser, 'os', SimpleNamespace(name='posix')), \
         patch.object(browser.sys, 'platform', 'linux'), \
         patch.object(browser, 'find_browser') as find:
        with pytest.raises(ValueError, match='Windows или macOS'):
            browser.open_visit('synthetic', 'https://example.test/lesson')
        find.assert_not_called()


@pytest.mark.parametrize('app,binary,label', [
    ('Google Chrome.app','Google Chrome','Chrome'),
    ('Microsoft Edge.app','Microsoft Edge','Edge')])
def test_mac_user_applications_is_searched(tmp_path, app, binary, label):
    executable=tmp_path/'Applications'/app/'Contents/MacOS'/binary
    executable.parent.mkdir(parents=True)
    executable.touch()
    fake_os=SimpleNamespace(name='posix',uname=lambda:SimpleNamespace(sysname='Darwin'))
    with patch.object(browser,'os',fake_os), patch.object(Path,'home',return_value=tmp_path), \
         patch.object(Path,'is_file',autospec=True,side_effect=lambda p:p==executable):
        assert browser.find_browser()==(str(executable),label)
