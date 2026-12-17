"""Выдача рабочих документов: настоящее сохранение и HTTP, без внешней модели."""
from contextlib import ExitStack
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest
import uuid
from unittest.mock import patch

from uchenik import coursebook, model_policy
from uchenik.agent_tools import LearningTools
from uchenik.document_export import render_html
from uchenik.learn import list_materials, material_bytes
from uchenik.kb.errors import KbError
from uchenik.settings import save_settings
from uchenik.store import connect, add_document


class DocumentExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='uchenik-document-export-')
        self.stack = ExitStack()
        self.stack.enter_context(patch.dict(os.environ, UCHENIK_HOME=self.temp.name, UCHENIK_VAULT='memory'))
        original = socket.socket.connect
        def local_only(sock, address):
            if address[0] != '127.0.0.1':
                raise AssertionError('EXTERNAL_NETWORK_FORBIDDEN')
            return original(sock, address)
        self.stack.enter_context(patch.object(socket.socket, 'connect', local_only))
        save_settings(provider='anthropic', model='claude-opus-5-5', credential_service='synthetic-only', credential_account='api_key')
        preview = model_policy.prepare({'currency':'supplier_managed', 'max_calls':2, 'hours':1,
                                       'max_output_tokens':4096, 'local_materials':True})
        model_policy.confirm({'preview_id':preview['preview_id'], 'digest':preview['digest'],
                              'accept_supplier_managed_costs':True})
        self.db = connect()
        self.rights = coursebook.grant_rights(self.db, {'source_scope':{'origin':'https://lesson.example'},
            'effects':['read','retain','infer','external_model','derived'],
            'purpose':'Обезличенная проверка', 'evidence_refs':['synthetic-consent']}, str(uuid.uuid4()), 'human')['data']['id']
        self.source = coursebook.retained_source(self.db, 'https://lesson.example', 'https://lesson.example/lesson/1')
        add_document(self.db, self.source, 'Материал', 'Метод: проверь входные данные, выполни расчёт, назови пробелы.')
        self.db.commit()
        self.original = self.db.execute('SELECT id FROM documents').fetchone()[0]
        self.tools = LearningTools(self.db, [self.source])
        self.tools.read_material(self.original, 0)
        self.saved = json.loads(self.tools.save_result(self.original, 'Проверка вымышленного отчёта',
            '| Поле | Проверка |\n| --- | --- |\n| Итог | Сверить сумму |\n\n'
            '1. Прочитай данные\n  - Отметь пробелы\n2. Проверь сумму\n\n'
            '```python\nprint("пример, не выполнен")\n```', 'Данных для расчёта нет. Независимая проверка не проводилась.'))

    def tearDown(self):
        self.db.close()
        self.stack.close()
        self.temp.cleanup()

    def exports(self):
        return list_materials(self.db)['document_exports']

    def revoke(self):
        coursebook.revoke_rights(self.db, self.rights, {'expected_version':1}, str(uuid.uuid4()), 'human')

    def test_md_exact_html_offline_and_no_model_calls(self):
        rows = self.exports()
        self.assertEqual([row['format'] for row in rows], ['md', 'html'])
        body = self.db.execute('SELECT body FROM documents WHERE id=?', (self.saved['document_id'],)).fetchone()[0]
        for row in rows:
            name, raw = material_bytes(self.db, row['id'])
            self.assertEqual(name, row['name'])
            self.assertEqual(hashlib.sha256(raw).hexdigest(), row['sha256'])
            self.assertEqual(len(raw), row['bytes'])
            self.assertFalse(row['independently_verified'])
            if row['format'] == 'md':
                self.assertEqual(raw, body.encode('utf-8'))
            else:
                self.assertIn(b'<table>', raw)
                self.assertIn(b'<pre><code>', raw)
                self.assertIn(b'<ol><li>', raw)
                self.assertIn('Все использованные источники', raw.decode())
                self.assertNotIn(b'<script', raw)
                self.assertNotIn(b'<link', raw)
        with model_policy._db() as policy_db:
            self.assertEqual(policy_db.execute('SELECT count(*) FROM requests').fetchone()[0], 0)

    def test_local_export_needs_no_active_financial_permission(self):
        model_policy.revoke()
        self.assertFalse(model_policy.status()['model_starts_allowed'])
        self.assertEqual(len(self.exports()), 2)
        self.assertTrue(material_bytes(self.db, self.exports()[0]['id'])[1])

    def test_revocation_hides_list_and_denies_retained_link(self):
        identity = self.exports()[0]['id']
        self.revoke()
        self.assertEqual(self.exports(), [])
        with self.assertRaises(KbError) as caught:
            material_bytes(self.db, identity)
        self.assertEqual(caught.exception.status, 403)

    def test_tampered_result_denied_and_hidden(self):
        identity = self.exports()[0]['id']
        self.db.execute('UPDATE documents SET body=? WHERE id=?', ('подмена', self.saved['document_id']))
        self.db.commit()
        self.assertEqual(self.exports(), [])
        with self.assertRaises(KbError) as caught:
            material_bytes(self.db, identity)
        self.assertEqual(caught.exception.status, 409)

    def test_changed_parent_denies_result(self):
        identity = self.exports()[0]['id']
        self.db.execute('UPDATE documents SET body=? WHERE id=?', ('подмена исходника', self.original))
        self.db.commit()
        self.assertEqual(self.exports(), [])
        with self.assertRaises(KbError) as caught:
            material_bytes(self.db, identity)
        self.assertEqual(caught.exception.status, 403)

    def test_plain_import_is_not_derived_even_with_guessed_id(self):
        row = self.db.execute('SELECT * FROM documents WHERE id=?', (self.original,)).fetchone()
        with self.assertRaises(KbError) as caught:
            material_bytes(self.db, f'document-{row["id"]}-{row["sha256"]}.md')
        self.assertEqual(caught.exception.status, 404)

    def test_no_path_or_alternate_format(self):
        for identity in ('document-../../secret.html', 'document-1-x.html',
                         self.exports()[0]['id'] + '/../../secret',
                         self.exports()[0]['id'].replace('.md', '.exe')):
            with self.assertRaises(KbError) as caught:
                material_bytes(self.db, identity)
            self.assertEqual(caught.exception.status, 404)

    def test_second_source_revocation_denies_composite(self):
        other = coursebook.grant_rights(self.db, {'source_scope':{'origin':'https://other.example'},
            'effects':['read','retain','infer','external_model','derived'],
            'purpose':'Второй учебный источник', 'evidence_refs':['synthetic-consent']}, str(uuid.uuid4()), 'human')['data']['id']
        source = coursebook.retained_source(self.db, 'https://other.example', 'https://other.example/lesson/1')
        add_document(self.db, source, 'Другой материал', 'Ограничение метода: пропущенные данные не равны нулю.')
        self.db.commit()
        identity = self.db.execute('SELECT id FROM documents WHERE source=?', (source,)).fetchone()[0]
        tools = LearningTools(self.db)
        tools.read_material(self.original, 0)
        tools.read_material(identity, 0)
        saved = json.loads(tools.save_result(self.original, 'Составной отчёт', 'Пробелы отделены от нулей.', 'Нужна независимая проверка.'))
        exported = [row['id'] for row in self.exports() if row['id'].startswith(f'document-{saved["document_id"]}-')]
        self.assertEqual(len(exported), 2)
        coursebook.revoke_rights(self.db, other, {'expected_version':1}, str(uuid.uuid4()), 'human')
        self.assertEqual(len(self.exports()), 2)  # Первый результат не использовал второй источник.
        for public_id in exported:
            with self.assertRaises(KbError) as caught:
                material_bytes(self.db, public_id)
            self.assertEqual(caught.exception.status, 403)

    def test_real_http_human_only_attachment_and_revocation(self):
        from uchenik.auth import token_for
        from uchenik.server import LoopbackServer, Handler
        server = LoopbackServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def get(path, role):
            client = http.client.HTTPConnection('127.0.0.1', server.server_address[1], timeout=10)
            try:
                client.request('GET', path, headers={'Authorization':'Bearer ' + token_for(role)})
                response = client.getresponse()
                return response.status, dict(response.getheaders()), response.read()
            finally:
                client.close()
        try:
            status, _, body = get('/v1/materials', 'human')
            self.assertEqual(status, 200)
            row = json.loads(body)['document_exports'][1]
            path = '/v1/materials/' + row['id']
            status, headers, raw = get(path, 'human')
            self.assertEqual(status, 200)
            self.assertEqual(headers['Cache-Control'], 'no-store')
            self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
            self.assertTrue(headers['Content-Disposition'].startswith('attachment;'))
            self.assertEqual(hashlib.sha256(raw).hexdigest(), row['sha256'])
            self.assertEqual(get(path, 'machine')[0], 403)
            self.assertEqual(get(path, 'picker')[0], 403)
            self.revoke()
            self.assertEqual(get(path, 'human')[0], 403)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


class MarkdownRenderingTests(unittest.TestCase):
    def test_hostile_html_links_title_and_images_are_inert(self):
        page = render_html('</title><script>bad()</script>',
            '<script>bad()</script>\n<img src="https://example.test/pixel">\n'
            '[x](https://example.test/"onclick="bad)\n![image](https://example.test/image)\n'
            '[x](javascript:bad)\n`<img src=x>`\n**<iframe>**').decode()
        from html.parser import HTMLParser
        class Parsed(HTMLParser):
            def handle_starttag(self, tag, attrs):
                self.tags.append((tag, dict(attrs)))
        parsed = Parsed()
        parsed.tags = []
        parsed.feed(page)
        self.assertFalse(any(tag in {'script','img','iframe','a','link'} for tag, _ in parsed.tags))
        self.assertFalse(any('src' in attrs or 'href' in attrs or any(key.startswith('on') for key in attrs)
                             for _, attrs in parsed.tags))
        self.assertIn('Content-Security-Policy', page)
        self.assertIn("default-src &#x27;none&#x27;", page)
        self.assertIn('&lt;script&gt;', page)

    def test_unknown_markdown_always_makes_progress(self):
        page = render_html('Разметка', '#без пробела\n####### неизвестно\n---ещё\n|\n***\n> цитата\n```\n<код>').decode()
        self.assertIn('####### неизвестно', page)
        self.assertIn('&lt;код&gt;', page)
        self.assertIn('<blockquote>', page)

    def test_nested_and_mixed_list_tags_are_balanced(self):
        page = render_html('Список', '1. Первый\n  - Деталь\n  1. Другая деталь\n2. Второй\n- Третий').decode()
        for tag in ('ol', 'ul', 'li'):
            self.assertEqual(page.count('<' + tag + '>'), page.count('</' + tag + '>'))
        self.assertIn('</ol><ul><li>Третий', page)

    def test_deep_list_is_bounded(self):
        page = render_html('Глубокий список', '\n'.join(' ' * i + '- пункт' for i in range(100)))
        self.assertEqual(page.count(b'<li>'), 32)

    def test_many_unclosed_link_markers_remain_text(self):
        page = render_html('Незакрытая разметка', '[' * 100_000)
        self.assertIn(b'[' * 100_000, page)

    def test_oversized_document_is_refused_not_truncated(self):
        with self.assertRaises(KbError) as caught:
            render_html('Размер', 'a' * 1_000_001)
        self.assertEqual(caught.exception.status, 413)

    def test_render_is_deterministic(self):
        self.assertEqual(render_html('Заголовок', '# Текст'), render_html('Заголовок', '# Текст'))


if __name__ == '__main__':
    unittest.main()
