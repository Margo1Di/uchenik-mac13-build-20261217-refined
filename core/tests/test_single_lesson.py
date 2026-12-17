"""Отдельная ссылка — только опись, не разрешение на чтение или модель."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
import uuid
from unittest.mock import patch
from urllib.parse import urlparse

from uchenik import coursebook, learning_http, store
from uchenik.kb.errors import KbError


class SingleLessonTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='uchenik-single-lesson-')
        self.env = patch.dict(os.environ, UCHENIK_HOME=self.temp.name, UCHENIK_VAULT='memory')
        self.env.start()
        self.db = store.connect()
        self.payload = {'type': 'browser', 'origin': 'https://video.example/watch?v=lesson-one',
                        'title': 'Открытый учебный урок', 'lesson_url': 'https://video.example/watch?v=lesson-one'}
        self.key = str(uuid.uuid4())

    def tearDown(self):
        self.db.close()
        self.env.stop()
        self.temp.cleanup()

    def create(self, payload=None, actor='human', key=None):
        return coursebook.create_source(self.db, self.payload if payload is None else payload,
                                        key or self.key, actor)

    def test_single_link_preserves_query_without_grant_or_content(self):
        with patch('uchenik.browser.open_course') as browser, patch('uchenik.capture.start_recording') as capture, \
                patch('uchenik.loopback.start_listen') as audio, patch('uchenik.dialogue.openai_complete') as model:
            created = self.create()['data']
            self.assertEqual(created['origin'], 'https://video.example/watch')
            self.assertEqual(created['lesson']['url'], self.payload['lesson_url'])
            self.assertTrue(created['lesson']['metadata_only'])
            self.assertEqual(created['lesson']['parts'], [])
            self.assertFalse(created['lesson']['downloaded'])
            self.assertIsNone(coursebook.rights_for(self.db, created['origin'], source_id=created['id'],
                                                   lesson_id=created['lesson']['id']))
            for table in ('documents', 'contexts', 'schema_events', 'learning_rights'):
                self.assertEqual(self.db.execute('SELECT count(*) FROM ' + table).fetchone()[0], 0)
            for effect in (browser, capture, audio, model):
                effect.assert_not_called()

    def test_repeat_keeps_one_source_and_one_lesson(self):
        first = self.create()
        self.assertEqual(self.create(), first)
        self.assertEqual(self.db.execute('SELECT count(*) FROM learning_sources').fetchone()[0], 1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM learning_lessons').fetchone()[0], 1)
        with self.assertRaises(KbError) as caught:
            self.create({**self.payload, 'title': 'Иное название'})
        self.assertEqual(caught.exception.status, 409)

    def test_machine_cannot_register_even_with_human_field(self):
        for payload in (self.payload, {**self.payload, 'actor': 'human'}):
            with self.assertRaises(KbError) as caught:
                self.create(payload, actor='machine')
            self.assertEqual(caught.exception.status, 403)
        self.assertEqual(self.db.execute('SELECT count(*) FROM learning_lessons').fetchone()[0], 0)

    def test_invalid_or_secret_url_never_persists(self):
        for url in ('http://video.example/watch', 'https://user:password@video.example/watch',
                    'https://other.example/watch', 'https://video.example/watch?access_token=private',
                    'https://video.example/watch?apiKey=private', 'https://video.example/watch?code=private',
                    'https://video.example/watch#private', 'https://video.example/elsewhere',
                    'https://video.example/watch?x=one\ntwo', 'https://video.example/watch?v=' + 'a' * 300):
            with self.subTest(url=url), self.assertRaises(KbError):
                self.create({**self.payload, 'lesson_url': url})
        self.assertEqual(self.db.execute('SELECT count(*) FROM learning_sources').fetchone()[0], 0)

    def test_non_string_empty_and_file_source_are_rejected(self):
        for value in ('', {}, [], True, 42):
            with self.subTest(value=value), self.assertRaises(KbError):
                self.create({**self.payload, 'lesson_url': value})
        with self.assertRaises(KbError):
            self.create({**self.payload, 'type': 'file'})

    def test_old_source_contract_is_unchanged(self):
        payload = {k: v for k, v in self.payload.items() if k != 'lesson_url'}
        data = self.create(payload)['data']
        self.assertNotIn('lesson', data)
        self.assertEqual(self.db.execute('SELECT count(*) FROM learning_lessons').fetchone()[0], 0)

    def test_failure_rolls_back_source_and_idempotency(self):
        with patch.object(coursebook, 'save_lessons', side_effect=OSError('controlled failure')):
            with self.assertRaises(OSError):
                self.create()
        for table in ('learning_sources', 'learning_lessons', 'kb_idempotency'):
            self.assertEqual(self.db.execute('SELECT count(*) FROM ' + table).fetchone()[0], 0)
        self.assertFalse(self.db.in_transaction)

    def test_separate_registration_does_not_replace_existing_locked_lesson(self):
        self.db.execute('INSERT INTO learning_lessons VALUES (?,?,?,?,?,?,?)',
                        ('existing', 'https://video.example/watch', 'Закрытый урок', self.payload['lesson_url'], 'locked', '{}', 1))
        self.db.commit()
        new = self.create()['data']['lesson']
        self.assertNotEqual(new['id'], 'existing')
        self.assertEqual(self.db.execute("SELECT state FROM learning_lessons WHERE id='existing'").fetchone()[0], 'locked')
        # Новая ссылка не даёт права записи и не обходит отказ прежнего урока.
        self.assertIsNone(coursebook.rights_for(self.db, 'https://video.example/watch'))

    def test_existing_http_source_route_and_courses_list(self):
        class Handler:
            uchenik_role = 'human'
            headers = {'Idempotency-Key': self.key}
            def _send(inner, status, body):
                inner.status, inner.body = status, body
        handler = Handler()
        self.assertTrue(learning_http.try_post(handler, urlparse('/v1/sources'), self.payload))
        self.assertEqual(handler.status, 200)
        created = handler.body['data']
        self.assertTrue(learning_http.try_get(handler, urlparse('/v1/courses')))
        source = next(x for x in handler.body['data']['courses'] if x['id'] == created['id'])
        self.assertEqual(source['lessons'][0]['url'], self.payload['lesson_url'])
        self.assertEqual(source['lessons'][0]['id'], created['lesson']['id'])
        handler.uchenik_role = 'machine'
        self.assertTrue(learning_http.try_post(handler, urlparse('/v1/sources'), self.payload))
        self.assertEqual(handler.status, 403)


if __name__ == '__main__':
    unittest.main()
