"""Первый конверт ошибки сохраняет факт эффекта; только подставные ответы."""
import unittest
from unittest.mock import patch
import test_team_practice_rights as fixtures
from uchenik.kb import qualify
from uchenik.kb.errors import KbError, fail_body


class ResidualRightsTests(unittest.TestCase):
    def test_qualification_queue_replay_rechecks_revocation(self):
        fixture = fixtures.PracticeRightsTests()
        fixture.setUp()
        try:
            with patch('uchenik.kb.articles.refresh'), patch.object(qualify, 'load_public', return_value={'key_set': False}):
                qualify.queue_qualification(fixture.db, 'competency-unit', fixture.key, 'human')
                fixture.revoke()
                with self.assertRaises(KbError) as caught:
                    qualify.queue_qualification(fixture.db, 'competency-unit', fixture.key, 'human')
            self.assertEqual(caught.exception.code, 'SOURCE_FORBIDDEN')
        finally:
            fixture.tearDown()

    def test_cancel_after_revoke_returns_only_service_metadata(self):
        fixture = fixtures.PracticeRightsTests()
        fixture.setUp()
        try:
            fixture.db.execute("UPDATE kb_practice SET status='waiting_user'")
            fixture.db.commit()
            fixture.revoke()
            with patch.object(fixtures.practice, 'touch_task'):
                for _ in range(2):
                    body = fixtures.practice.cancel_practice(fixture.db, fixture.pid, {'expected_version': 1}, fixture.key)
                    self.assertEqual(body['status'], 'cancelled')
                    self.assertEqual(set(body['data']), {'id', 'version', 'status'})
                    self.assertNotIn('CLOSED', str(body))
            self.assertIsNone(fixture.db.execute('SELECT nonce_hash FROM kb_practice').fetchone()[0])
        finally:
            fixture.tearDown()

    def test_provider_failure_does_not_return_newly_forbidden_hits(self):
        fixture = fixtures.PracticeHistoryTests()
        fixture.setUp()
        try:
            from uchenik import dialogue
            from uchenik.provider_errors import ProviderError
            failure = ProviderError(503, 'MODEL_OUTCOME_UNKNOWN', 'Исход не подтверждён')
            failure.dispatched = True
            hit = {'document_id': 1, 'source': 'method.txt', 'title': 'Закрытый материал', 'snippet': 'CLOSED_SNIPPET'}
            with patch.object(dialogue, 'search', return_value=[hit]), \
                 patch.object(dialogue, 'openai_complete', side_effect=failure), \
                 patch('uchenik.coursebook.references_allowed', return_value=False):
                body = dialogue.reply(fixture.db, 'Вопрос', context_id='practice-history')
            self.assertEqual(body['error'], 'SOURCE_FORBIDDEN')
            self.assertTrue(body['model_called'])
            self.assertEqual(body['hits'], [])
            self.assertNotIn('CLOSED_SNIPPET', str(body))
        finally:
            fixture.tearDown()


class FailureEnvelopeTests(unittest.TestCase):
    def test_validation_is_not_a_dispatch(self):
        self.assertIs(fail_body(KbError(400, 'VALIDATION_REQUIRED', 'Ошибка'))['model_called'], False)

    def test_dispatch_unknown_is_not_false(self):
        exc = KbError(503, 'PROVIDER_UNKNOWN', 'Исход неизвестен')
        exc.dispatched = None
        self.assertIsNone(fail_body(exc)['model_called'])

    def test_first_unknown_qualification_matches_durable_receipt(self):
        fixture = fixtures.PracticeRightsTests('test_unknown_second_call_keeps_completed_effect_and_no_retry')
        fixture.setUp()
        try:
            exc = KbError(503, 'PROVIDER_UNKNOWN', 'Исход неизвестен')
            exc.dispatched = True
            with patch.object(qualify, 'student_complete', side_effect=['[]', exc]) as caller:
                with self.assertRaises(KbError) as caught:
                    fixture.confirm()
            self.assertEqual(caller.call_count, 2)
            self.assertIs(fail_body(caught.exception)['model_called'], True)
            self.assertIs(fixture.receipt()['model_called'], True)
        finally:
            fixture.tearDown()
