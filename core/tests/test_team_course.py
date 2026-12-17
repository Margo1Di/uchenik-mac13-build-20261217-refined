"""Адресные SQLite/unit fixtures. Нет live-модели, native, HTTP или credential access."""
from contextlib import ExitStack
import hashlib
import json
import os
import tempfile
import unittest
import uuid
from unittest.mock import patch

from uchenik import coursebook, program, store
from uchenik.lifecycle import append_event
from uchenik.kb import articles
from uchenik.kb.errors import KbError

METHOD = ('## Метод: Проверка учебного примера\n'
          '1. Сверь условие задачи с исходником.\n'
          '2. Проверь результат по данному критерию.\n'
          'Критерии: результат совпадает с условием.\n'
          'Условия: только учебные примеры.\n'
          'Ограничения: не подменять неизвестное догадкой.')
RAW = '## Метод: Только из сырой расшифровки\n1. Читай исходник.\n2. Запиши пример.'


class CourseTeamTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='uchenik-team-course-')
        self.stack = ExitStack()
        self.stack.enter_context(patch.dict(os.environ, UCHENIK_HOME=self.temp.name, UCHENIK_VAULT='memory'))
        self.policy = {'lesson_summary_allowed': True, 'vision_allowed': False,
                       'local_materials_allowed': True, 'unknown_requests': 0}
        self.stack.enter_context(patch('uchenik.model_policy.status', side_effect=lambda: dict(self.policy)))
        self.stack.enter_context(patch('uchenik.settings.load_public', return_value={'base_url': 'https://fixture.invalid/v1', 'model': 'fixture'}))
        self.key = self.stack.enter_context(patch('uchenik.settings.read_key', return_value='fixture-not-a-key'))
        self.model = self.stack.enter_context(patch('uchenik.dialogue.openai_complete', side_effect=AssertionError('unconfigured model fixture')))
        self.db = store.connect()
        self.origin = 'https://fixture.invalid/course'
        self.source = coursebook.create_source(self.db, {'type': 'meeting', 'origin': self.origin}, str(uuid.uuid4()), 'human')['data']['id']
        self.rights = coursebook.grant_rights(self.db, {'source_scope': {'origin': self.origin},
            'effects': ['read', 'retain', 'capture', 'infer', 'derived', 'external_model'],
            'purpose': 'Обезличенная проверка', 'evidence_refs': ['synthetic-course-fixture']}, str(uuid.uuid4()), 'human')['data']['id']
        for position, (lesson, state) in enumerate([('one', 'available'), ('two', 'available'), ('locked', 'locked')]):
            self.db.execute('INSERT INTO learning_lessons VALUES (?,?,?,?,?,?,?)',
                            (lesson, self.origin, 'Учебный урок ' + lesson, self.origin + '/lesson/' + lesson, state, '{}', position))
        self.db.commit()

    def tearDown(self):
        self.db.close()
        self.stack.close()
        self.temp.cleanup()

    def bind(self, lesson='one', *, source=None):
        session = str(uuid.uuid4())
        binding = {'session_id': session, 'context_id': session, 'source_id': source or self.source,
                   'lesson_id': lesson, 'origin': self.origin, 'rights_id': self.rights}
        append_event(self.db, 'lesson.session:' + session, 'lesson.bound', binding)
        return binding

    def chunk(self, binding, text=METHOD, *, transcript='Учебный исходник', start=0, end=None, total=None):
        end = len(transcript) if end is None else end
        body = {'start': start, 'end': end, 'sha256': hashlib.sha256(transcript[start:end].encode()).hexdigest(),
                'text': text, 'transcript_sha256': hashlib.sha256(transcript.encode()).hexdigest(),
                'session_id': binding['session_id'], 'context_id': binding['context_id'],
                'total_chars': len(transcript) if total is None else total, 'frames': []}
        append_event(self.db, 'lesson.session:' + binding['session_id'], 'lesson.understanding.chunk', body)
        return body

    def document(self, binding, answer=''):
        body = ('Исходная страница:\n' + RAW + '\n\n'
                + ('Вывод модели, не дословная речь преподавателя:\n' + answer + '\n\n' if answer else '')
                + 'Расшифровка:\n' + RAW)
        store.add_document(self.db, 'session:' + binding['session_id'], 'Конспект вебинара', body)
        self.db.commit()
        return body

    def test_empty_model_does_not_promote_raw_session_method(self):
        binding = self.bind()
        self.document(binding)
        articles.refresh(self.db)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM kb_articles').fetchone()[0], 0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM kb_competencies').fetchone()[0], 0)
        self.model.assert_not_called()

    def test_only_durable_answer_is_indexed_with_exact_source_spans(self):
        binding = self.bind()
        self.chunk(binding)
        document = self.document(binding, METHOD)
        articles.refresh(self.db)
        rows = self.db.execute('SELECT * FROM kb_articles').fetchall()
        self.assertTrue(rows)
        for row in rows:
            text = document[row['span_start']:row['span_end']]
            self.assertIn(text, METHOD)
            self.assertNotIn('сырой расшифровки', row['title'])
        self.assertEqual([row['kind'] for row in rows], ['procedure'])

    def test_marker_without_durable_chunk_is_not_model_evidence(self):
        binding = self.bind()
        self.document(binding, METHOD)
        articles.refresh(self.db)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM kb_articles').fetchone()[0], 0)

    def test_durable_chunk_replayed_without_second_model_call(self):
        binding = self.bind()
        transcript = 'А' * 4500
        self.chunk(binding, transcript=transcript, end=4000)
        self.model.side_effect = None
        self.model.return_value = METHOD + '\nУточнение из второго фрагмента.'
        result = program._summarize(transcript, binding=binding)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['covered_chars'], len(transcript))
        self.model.assert_called_once()
        self.model.reset_mock()
        self.policy['unknown_requests'] = 1
        replay = program._summarize(transcript, binding=binding)
        self.assertEqual(replay['text'], result['text'])
        self.assertEqual(replay['status'], 'completed')
        self.assertFalse(replay['model_called'])
        self.model.assert_not_called()

    def test_unknown_blocks_missing_chunk_without_retry(self):
        binding = self.bind()
        transcript = 'А' * 4500
        self.chunk(binding, transcript=transcript, end=4000)
        self.policy['unknown_requests'] = 1
        result = program._summarize(transcript, binding=binding)
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['covered_chars'], 4000)
        self.model.assert_not_called()

    def test_journal_failure_never_counts_unsaved_chunk(self):
        binding = self.bind()
        self.model.side_effect = None
        self.model.return_value = METHOD
        with patch('uchenik.lifecycle.append_event', side_effect=OSError('fixture journal failure')):
            result = program._summarize('Исходник', binding=binding)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['covered_chars'], 0)
        self.assertEqual(result['chunks'], [])
        self.assertEqual(result['text'], '')
        self.assertTrue(result['model_called'])
        self.model.assert_called_once()

    def test_empty_response_stops_and_records_no_method_or_coverage(self):
        binding = self.bind()
        self.model.side_effect = None
        self.model.return_value = '  '
        result = program._summarize('А' * 5000, binding=binding)
        self.assertEqual(result['text'], '')
        self.assertEqual(result['covered_chars'], 0)
        self.model.assert_called_once()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM schema_events WHERE kind='lesson.understanding.chunk'").fetchone()[0], 0)

    def test_rights_revoked_after_response_discards_new_chunk(self):
        binding = self.bind()
        def revoke(*args, **kwargs):
            coursebook.revoke_rights(self.db, self.rights, {'expected_version': 1}, str(uuid.uuid4()), 'human')
            return METHOD
        self.model.side_effect = revoke
        result = program._summarize('Исходник', binding=binding)
        self.assertEqual(result['covered_chars'], 0)
        self.assertEqual(result['text'], '')
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM schema_events WHERE kind='lesson.understanding.chunk'").fetchone()[0], 0)

    def test_course_scope_keeps_missing_locked_lessons_visible_as_gaps(self):
        binding = self.bind()
        self.chunk(binding)
        data = articles.course_scope(self.db, self.source)
        self.assertEqual(data['scope'], 'course')
        self.assertEqual(data['coverage']['lessons'], 3)
        self.assertEqual(data['coverage']['with_understanding'], 1)
        self.assertFalse(data['coverage']['all_selected_understood'])
        self.assertIn(METHOD, data['material'])
        self.assertFalse(data['coverage']['mastered'])
        self.model.assert_not_called()

    def test_scope_isolates_selected_lessons_and_exact_source(self):
        one, two = self.bind(), self.bind('two')
        self.chunk(one, text=METHOD + '\nмаркер-один')
        self.chunk(two, text=METHOD + '\nмаркер-два')
        foreign = self.bind(source='different-source')
        self.chunk(foreign, text='Чужой материал не передавать')
        data = articles.course_scope(self.db, self.source, ['one'])
        self.assertEqual(data['scope'], 'lessons')
        self.assertIn('маркер-один', data['material'])
        self.assertNotIn('маркер-два', data['material'])
        self.assertNotIn('Чужой материал', data['material'])
        self.assertEqual(len(data['source_refs']), 1)
        with self.assertRaises(KbError):
            articles.course_scope(self.db, self.source, ['foreign-lesson'])

    def test_revoked_scope_hides_text_refs_and_previous_summary(self):
        binding = self.bind()
        self.chunk(binding)
        self.model.side_effect = None
        self.model.return_value = 'Сводный вывод по разрешённому учебному уроку.'
        summary = program.summarize_course(self.db, self.source, ['one'])
        self.assertTrue(summary['text'])
        cached = program.read_course_summary(self.db, self.source, ['one'])
        self.assertTrue(cached['cached'])
        coursebook.revoke_rights(self.db, self.rights, {'expected_version': 1}, str(uuid.uuid4()), 'human')
        scope = articles.course_scope(self.db, self.source, ['one'])
        self.assertEqual(scope['material'], '')
        self.assertEqual(scope['source_refs'], [])
        self.assertEqual(program.read_course_summary(self.db, self.source, ['one'])['text'], '')
        self.model.assert_called_once()

    def test_course_summary_reuses_existing_runner_persists_and_reports_partial(self):
        self.chunk(self.bind())
        self.model.side_effect = None
        self.model.return_value = 'Модельная фикстура сравнения, не настоящий конспект.'
        result = program.summarize_course(self.db, self.source)
        self.assertEqual(result['status'], 'partial')
        self.assertFalse(result['quality_proven'])
        self.assertFalse(result['mastered'])
        self.model.assert_called_once()
        self.model.reset_mock()
        replay = program.summarize_course(self.db, self.source)
        self.assertEqual(replay['text'], result['text'])
        self.model.assert_not_called()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM schema_events WHERE kind='course.understanding.chunk'").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM documents WHERE source LIKE 'course.summary:%'").fetchone()[0], 0)

    def test_scope_fingerprint_changes_for_saved_article_revision(self):
        binding = self.bind()
        self.chunk(binding)
        self.document(binding, METHOD)
        articles.refresh(self.db)
        before = articles.course_scope(self.db, self.source, ['one'])
        article = self.db.execute('SELECT public_id, version FROM kb_articles LIMIT 1').fetchone()
        articles.revise(self.db, article['public_id'], {'expected_version': article['version'], 'body': 'Уточнение: не применять вне учебной задачи.'}, str(uuid.uuid4()))
        after = articles.course_scope(self.db, self.source, ['one'])
        self.assertNotEqual(before['sha256'], after['sha256'])
        self.assertEqual(after['article_versions'][0]['version'], 2)
        self.assertIn('не применять вне учебной задачи', after['material'])
        self.assertIn(METHOD, after['material'])
        self.assertTrue(any(ref.get('version') == 2 for ref in after['source_refs']))

    def test_later_partial_version_does_not_inherit_complete_coverage(self):
        self.chunk(self.bind(), transcript='Полная версия')
        self.chunk(self.bind(), transcript='В' * 5000, end=4000)
        data = articles.course_scope(self.db, self.source, ['one'])
        self.assertFalse(data['coverage']['all_selected_understood'])
        self.assertEqual(data['coverage']['with_understanding'], 1)
        self.assertEqual(data['lessons'][0]['chunks'], 2)

    def test_existing_contradictions_are_preserved_not_resolved_or_invented(self):
        one, two = self.bind(), self.bind('two')
        self.chunk(one)
        self.chunk(two, text=METHOD + '\nОграничение: обратная формулировка только в другом условии.')
        self.document(one, METHOD)
        self.document(two, METHOD + '\nОграничение: обратная формулировка только в другом условии.')
        articles.refresh(self.db)
        ids = [row[0] for row in self.db.execute('SELECT id FROM kb_articles ORDER BY id')]
        self.db.execute('INSERT INTO kb_links(from_id,to_id,kind,reason) VALUES (?,?,?,?)',
                        (ids[0], ids[1], 'contradicts', 'Сохранённая тестовая связь, не вердикт модели.'))
        self.db.commit()
        data = articles.course_scope(self.db, self.source, ['one', 'two'])
        self.assertTrue(any(link['kind'] == 'contradicts' for link in data['relations']))
        self.assertIn('contradicts', data['material'])
        one_only = articles.course_scope(self.db, self.source, ['one'])
        self.assertEqual(one_only['relations'], [])
        self.assertNotIn('обратная формулировка', one_only['material'])

    def test_model_receives_distinct_lesson_inputs_and_owner_revision(self):
        one, two = self.bind(), self.bind('two')
        self.chunk(one)
        self.chunk(two, text=METHOD + '\nВторой урок: исключение для другой задачи.')
        self.document(one, METHOD)
        articles.refresh(self.db)
        article = self.db.execute('SELECT public_id FROM kb_articles LIMIT 1').fetchone()[0]
        articles.revise(self.db, article, {'expected_version': 1, 'body': 'Поправка владельца: не применять к продажам.'}, str(uuid.uuid4()))
        seen = []
        def answer(_base, _key, _model, messages, **kwargs):
            seen.extend(message['content'] for message in messages if isinstance(message['content'], list))
            return 'Синтетический результат, не реальная оценка содержания.'
        self.model.side_effect = answer
        result = program.summarize_course(self.db, self.source, ['one', 'two'])
        payload = json.dumps(seen, ensure_ascii=False)
        self.assertIn('Второй урок: исключение', payload)
        self.assertIn('не применять к продажам', payload)
        self.assertEqual(result['status'], 'completed')
        self.assertFalse(result['quality_proven'])

    def test_local_completed_chunk_survives_without_a_session_binding(self):
        self.model.side_effect = None
        self.model.return_value = METHOD
        first = program._summarize('Локальный материал')
        self.assertEqual(first['status'], 'completed')
        self.model.reset_mock()
        second = program._summarize('Локальный материал')
        self.assertEqual(second['text'], first['text'])
        self.assertFalse(second['model_called'])
        self.model.assert_not_called()

    def test_unbound_webinar_empty_answer_does_not_index_raw_method(self):
        from uchenik import capture, loopback
        self.model.side_effect = None
        self.model.return_value = ''
        with patch.object(capture, 'stop_recording', return_value={'status': 'completed'}), \
             patch.object(capture, 'status', return_value={}), \
             patch.object(loopback, 'stop_capture', return_value={'stopped': True}), \
             patch.object(loopback, 'stop_listen', return_value=RAW), \
             patch.object(loopback, 'segments', return_value=[]), \
             patch.object(loopback, 'lesson_binding', return_value=None), \
             patch.object(loopback, 'marks', return_value=[]):
            result = program.finish_webinar(self.db, '')
        self.assertTrue(result['saved'])
        self.assertEqual(result['understanding_status'], 'failed')
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM kb_articles').fetchone()[0], 0)
        self.assertIsNotNone(self.db.execute('SELECT 1 FROM documents').fetchone())

    def test_unbound_webinar_only_indexes_committed_local_model_output(self):
        from uchenik import capture, loopback
        self.model.side_effect = None
        self.model.return_value = METHOD
        with patch.object(capture, 'stop_recording', return_value={'status': 'completed'}), \
             patch.object(capture, 'status', return_value={}), \
             patch.object(loopback, 'stop_capture', return_value={'stopped': True}), \
             patch.object(loopback, 'stop_listen', return_value=RAW), \
             patch.object(loopback, 'segments', return_value=[]), \
             patch.object(loopback, 'lesson_binding', return_value=None), \
             patch.object(loopback, 'marks', return_value=[]):
            result = program.finish_webinar(self.db, '')
        self.assertTrue(result['saved'])
        rows = self.db.execute('SELECT title FROM kb_articles').fetchall()
        self.assertEqual(len(rows), 1)
        self.assertIn('учебного примера', rows[0]['title'])
        self.model.assert_called_once()

    def test_legacy_unbound_marker_is_not_a_durable_model_result(self):
        store.add_document(self.db, 'вебинар', 'Конспект вебинара',
                           'Вывод модели, не дословная речь преподавателя:\n' + METHOD)
        self.db.commit()
        articles.refresh(self.db)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM kb_articles').fetchone()[0], 0)

    def test_no_external_model_right_blocks_synthesis_without_key_read(self):
        self.chunk(self.bind())
        self.db.execute('UPDATE learning_rights SET effects_json=? WHERE id=?',
                        (json.dumps(['read', 'retain', 'infer', 'derived']), self.rights))
        self.db.commit()
        self.assertTrue(articles.course_scope(self.db, self.source, ['one'])['material'])
        result = program.summarize_course(self.db, self.source, ['one'])
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['text'], '')
        self.key.assert_not_called()
        self.model.assert_not_called()


if __name__ == '__main__':
    unittest.main()
