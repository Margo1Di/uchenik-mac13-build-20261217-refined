"""Ответ Стопа: временная БД, синтетические методы, без модели и устройств."""
import json
import uuid
from unittest import TestCase
from unittest.mock import patch
from test_agent_learning_integration import AgentLearningIntegrationTests as Fixture
from uchenik import coursebook, loopback, capture, program
from uchenik.lifecycle import append_event
from uchenik.store import add_document


class WebinarResultTests(TestCase):
    setUp = Fixture.setUp
    tearDown = Fixture.tearDown
    budget = Fixture.budget
    event = Fixture.event
    save = Fixture.save

    def finish(self):
        with patch.object(capture, 'stop_recording', return_value={'status': 'completed'}), \
             patch.object(capture, 'status', return_value={'session_id': self.session}), \
             patch.object(loopback, 'stop_capture', return_value={'stopped': True}), \
             patch.object(loopback, 'stop_listen', return_value='Речь занятия'), \
             patch.object(loopback, 'lesson_binding', return_value=self.binding), \
             patch.object(loopback, 'segments', return_value=getattr(self, 'timeline', [])), \
             patch.object(program, '_summarize', return_value={'text': 'Краткий вывод', 'status': 'completed', 'model_called': False}) as summary, \
             patch('uchenik.agent_runtime.PolicyClient', side_effect=AssertionError('NO_MODEL')), \
             patch('uchenik.kb.practice.queue_practice', side_effect=AssertionError('NO_PRACTICE')), \
             patch('uchenik.kb.practice.model_practice', side_effect=AssertionError('NO_PRACTICE_MODEL')), \
             patch('uchenik.kb.practice.confirm_practice', side_effect=AssertionError('NO_CONFIRM')):
            result = program.finish_webinar(self.db, '')
        return result

    def test_next_step_current_session_pending_and_idempotent_read(self):
        self.assertTrue(self.save()['saved'])
        # Отдельная сессия того же занятия с собственным методом.
        other = {**self.binding, 'session_id': 'foreign', 'context_id': 'foreign'}
        append_event(self.db, 'lesson.session:foreign', 'lesson.bound', other)
        body = self.db.execute('SELECT body FROM documents WHERE id=?', (self.document,)).fetchone()[0]
        add_document(self.db, 'session:foreign', 'Чужой метод', body)
        self.db.commit()
        from uchenik.agent_tools import LearningTools
        foreign_doc = self.db.execute("SELECT id FROM documents WHERE source='session:foreign'").fetchone()[0]
        original_tools, original_document = self.tools, self.document
        self.tools = LearningTools(self.db, ['session:foreign'], context_id='foreign')
        self.document = foreign_doc
        self.assertTrue(self.save()['saved'])
        self.tools, self.document = original_tools, original_document
        from uchenik.kb.articles import refresh
        refresh(self.db)
        self.assertTrue(self.db.execute("SELECT 1 FROM kb_competencies c JOIN documents d ON d.id=c.document_id WHERE d.source='session:foreign'").fetchone())
        result = self.finish()
        self.assertTrue(result['saved'], result)
        step = result['next_step']
        self.assertEqual(step['session_id'], self.session)
        self.assertEqual(step['source'], self.scope)
        self.assertTrue(step['competencies'])
        expected = {r[0] for r in self.db.execute('SELECT c.public_id FROM kb_competencies c JOIN documents d ON d.id=c.document_id WHERE d.source=?', (self.scope,))}
        self.assertEqual({x['public_id'] for x in step['competencies']}, expected)
        for item in step['competencies']:
            self.assertEqual(item['status'], 'practice_ready')
            self.assertEqual(item['proposal']['status'], 'pending')
            self.assertTrue(self.db.execute('SELECT 1 FROM kb_proposals WHERE public_id=?', (item['proposal']['id'],)).fetchone())
        before = [self.db.execute('SELECT count(*) FROM ' + t).fetchone()[0] for t in ('kb_competencies', 'kb_proposals', 'schema_events')]
        self.assertEqual(program._webinar_next_step(self.db, self.session), step)
        after = [self.db.execute('SELECT count(*) FROM ' + t).fetchone()[0] for t in ('kb_competencies', 'kb_proposals', 'schema_events')]
        self.assertEqual(before, after)
        again = self.finish()
        self.assertEqual(again['next_step'], step)
        self.assertEqual([self.db.execute('SELECT count(*) FROM ' + t).fetchone()[0] for t in ('kb_competencies', 'kb_proposals')], before[:2])

    def test_revocation_hides_prepared_next_step_and_blocks_stop(self):
        self.save()
        self.finish()
        coursebook.revoke_rights(self.db, self.rights, {'expected_version': 1}, str(uuid.uuid4()), 'human')
        self.assertEqual(program._webinar_next_step(self.db, self.session)['competencies'], [])
        self.assertFalse(self.finish()['saved'])

    def test_empty_session_has_empty_next_step(self):
        self.assertEqual(program._webinar_next_step(self.db, None), {'session_id': None, 'source': None, 'competencies': []})
        self.assertEqual(program._webinar_next_step(self.db, 'unknown')['competencies'], [])

    def test_frame_only_gap_not_audio(self):
        self.event('capture.gap', {'session_id': self.session, 'cursor': 1, 'reason': 'source_or_storage_unavailable', 'error_type': 'OSError'})
        result = self.finish()
        self.assertEqual((result['audio_gaps'], result['frame_gaps'], result['status']), (0, 1, 'partial'))
        self.assertIn('Запись кадров прерывалась', result['summary'])
        self.assertNotIn('Запись звука прерывалась', result['summary'])
        row = self.db.execute("SELECT body FROM schema_events WHERE kind='lesson.understanding.saved' ORDER BY id DESC").fetchone()
        receipt = json.loads(row[0])
        self.assertEqual(receipt['audio_gap_details'], [])
        self.assertEqual(receipt['frame_gap_details'][0]['error_type'], 'OSError')
        self.assertEqual(receipt['frame_gaps'], 1)

    def test_audio_only_persisted_gap_and_ram_no_duplicate(self):
        gap = {'session_id': self.session, 'source': 'wasapi-process-loopback', 'start_seconds': 1, 'end_seconds': 2, 'gap': 'Звук потерян'}
        self.event('lesson.audio.gap', gap)
        self.timeline = [gap]
        result = self.finish()
        self.assertEqual((result['audio_gaps'], result['frame_gaps']), (1, 0))
        self.assertIn('Запись звука прерывалась', result['summary'])
        self.assertNotIn('Запись кадров прерывалась', result['summary'])
        self.timeline = []
        self.assertEqual(self.finish()['audio_gaps'], 1)

    def test_both_gaps_restart_pair_and_foreign_events(self):
        self.event('lesson.audio.gap', {'session_id': self.session, 'gap': 'final_incomplete_fragment', 'start_seconds': 1, 'end_seconds': 2})
        self.timeline = [{'session_id': self.session, 'gap': 'Последний неполный фрагмент не распознан при остановке.', 'start_seconds': 1, 'end_seconds': 2}]
        for kind in ('capture.gap', 'capture.recovered'):
            self.event(kind, {'session_id': self.session, 'cursor': 3, 'reason': 'restart'})
        self.event('capture.gap', {'reason': 'foreign'}, foreign=True)
        self.event('lesson.audio.gap', {'gap': 'foreign'}, foreign=True)
        result = self.finish()
        self.assertEqual((result['audio_gaps'], result['frame_gaps']), (1, 1))
        self.assertEqual(result['status'], 'partial')

    def test_unpaired_recovered_is_frame_gap(self):
        self.event('capture.recovered', {'cursor': 3, 'reason': 'restart'})
        self.assertEqual(self.finish()['frame_gaps'], 1)

    def test_silence_without_gap_is_not_falsely_counted(self):
        with patch.object(loopback, 'stop_listen', return_value=''):
            # Проверка сборщика не приравнивает отсутствие segments к пропуску.
            self.assertEqual(program._webinar_gaps(self.db, self.session, []), ([], []))


del Fixture
