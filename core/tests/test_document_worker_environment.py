"""Граница окружения обработчика документов; без EXE, ключей и сети."""
from pathlib import Path
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from uchenik.document_text import DocumentError, extract_file


class DocumentWorkerEnvironmentTests(unittest.TestCase):
    def run_case(self, *, frozen):
        with tempfile.TemporaryDirectory(prefix='uchenik-document-test-') as directory:
            source=Path(directory) / 'example.docx'
            source.write_bytes(b'synthetic-document-for-environment-test')
            captured={}
            def worker(command, **kwargs):
                captured.update(command=command, **kwargs)
                Path(command[-1]).write_text(json.dumps({'units':[{'text':'Пример'}],
                    'file_sha256':hashlib.sha256(source.read_bytes()).hexdigest()}),encoding='utf-8')
                return SimpleNamespace(returncode=0)
            private={'_PYI_ARCHIVE_FILE':sys.executable,'_PYI_APPLICATION_HOME_DIR':directory,
                '_PYI_PARENT_PROCESS_LEVEL':'1','ANTHROPIC_API_KEY':'synthetic-forbidden-key',
                'OPENAI_API_KEY':'synthetic-forbidden-key','PYTHONPATH':'synthetic-forbidden-path',
                'UCHENIK_HOME':'synthetic-personal-home','PYINSTALLER_RESET_ENVIRONMENT':'1',
                'UCHENIK_BRAIN_ROOT':'synthetic-private-profile','_PYI_SPLASH_IPC':'synthetic-unneeded'}
            with patch.dict(os.environ, private), patch.object(sys,'frozen',frozen,create=True), \
                    patch('uchenik.document_text.subprocess.run',side_effect=worker):
                result=extract_file(source)
            self.assertTrue(result['units'])
            self.assertEqual(captured['timeout'],25)
            self.assertEqual(captured['stdout'],subprocess.DEVNULL)
            self.assertNotEqual(captured['env']['HOME'],'synthetic-personal-home')
            self.assertEqual(captured['env']['HOME'],captured['env']['USERPROFILE'])
            for name in ('ANTHROPIC_API_KEY','OPENAI_API_KEY','PYTHONPATH','UCHENIK_HOME',
                         'PYINSTALLER_RESET_ENVIRONMENT','UCHENIK_BRAIN_ROOT','_PYI_SPLASH_IPC'):
                self.assertNotIn(name,captured['env'])
            return captured,private

    def test_frozen_worker_retains_only_required_bootloader_environment(self):
        captured,private=self.run_case(frozen=True)
        for name in ('_PYI_ARCHIVE_FILE','_PYI_APPLICATION_HOME_DIR','_PYI_PARENT_PROCESS_LEVEL'):
            self.assertEqual(captured['env'][name],private[name])
        self.assertEqual(captured['command'][:2],[sys.executable,'--extract-document'])

    def test_source_worker_does_not_inherit_bootloader_state(self):
        captured,_=self.run_case(frozen=False)
        self.assertFalse(any(name.startswith('_PYI_') for name in captured['env']))
        self.assertEqual(captured['command'][1],'-I')

    def test_timeout_remains_a_failure_without_retry(self):
        with tempfile.TemporaryDirectory(prefix='uchenik-document-test-') as directory:
            source=Path(directory) / 'example.docx'
            source.write_bytes(b'synthetic')
            with patch('uchenik.document_text.subprocess.run',side_effect=subprocess.TimeoutExpired('worker',25)) as run:
                with self.assertRaisesRegex(DocumentError,'25 секунд'):
                    extract_file(source)
                self.assertEqual(run.call_count,1)


if __name__ == '__main__':
    unittest.main()
