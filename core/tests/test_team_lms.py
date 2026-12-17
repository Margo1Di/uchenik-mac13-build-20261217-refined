"""LMS unit-only regressions. No kernel, HTTP, browser, credentials or models."""
from copy import deepcopy
from datetime import datetime, timezone
import sqlite3
import unittest
from unittest.mock import Mock, patch

from uchenik import browser, coursebook, kurs, webinar_plan as plan
from uchenik.kb.errors import KbError

SCHOOL = 'https://school.example/course'
OTHER = 'https://second.example/course'


class LessonIdentityTests(unittest.TestCase):
    def anchors(self, origin, numbers):
        return [{'href': f'{origin}/lesson/{n}', 'text': f'Урок {n}'} for n in numbers]

    def test_scoped_ids_are_stable_across_order_and_schools(self):
        first = coursebook.discover(SCHOOL, self.anchors(SCHOOL, [1, 2]))['lessons']
        reordered = coursebook.discover(SCHOOL, self.anchors(SCHOOL, [2, 1]))['lessons']
        other = coursebook.discover(OTHER, self.anchors(OTHER, [1, 2]))['lessons']
        self.assertEqual({x['url']: x['id'] for x in first}, {x['url']: x['id'] for x in reordered})
        self.assertTrue({x['id'] for x in first}.isdisjoint(x['id'] for x in other))

    def test_scoped_walk_does_not_reuse_legacy_id_when_resuming(self):
        url = SCHOOL + '/lesson/1'
        page = Mock(gotos=[])
        previous = [{'id': '1', 'url': url, 'state': 'covered', 'parts': []}]
        rights = {'origin': SCHOOL, 'effects': ['read']}
        result = coursebook.walk(page, rights, self.anchors(SCHOOL, [1]), previous=previous)
        expected = coursebook.discover(SCHOOL, self.anchors(SCHOOL, [1]))['lessons'][0]['id']
        self.assertEqual(result['lessons'][0]['id'], expected)
        self.assertNotEqual(expected, '1')
        page.goto.assert_not_called()
        self.assertEqual(previous[0]['id'], '1')

    def db(self):
        db = sqlite3.connect(':memory:')
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        db.execute('CREATE TABLE learning_lessons (id TEXT PRIMARY KEY, origin TEXT, title TEXT, url TEXT, state TEXT, coverage_json TEXT, position INTEGER)')
        return db

    def test_two_real_scoped_inventories_survive_storage(self):
        db = self.db()
        for origin in (SCHOOL, OTHER):
            lessons = coursebook.discover(origin, self.anchors(origin, [1, 2]))['lessons']
            coursebook.save_lessons(db, origin, lessons)
        rows = db.execute('SELECT origin, COUNT(*) FROM learning_lessons GROUP BY origin').fetchall()
        self.assertEqual({row[0]: row[1] for row in rows}, {SCHOOL: 2, OTHER: 2})

    def test_legacy_collision_does_not_delete_or_partially_write(self):
        db = self.db()
        coursebook.save_lessons(db, SCHOOL, [{'id': '1', 'url': SCHOOL + '/lesson/1', 'title': 'Original'}])
        before = [tuple(row) for row in db.execute('SELECT * FROM learning_lessons')]
        with self.assertRaises(KbError):
            coursebook.save_lessons(db, OTHER, [
                {'id': 'new', 'url': OTHER + '/lesson/2'},
                {'id': '1', 'url': OTHER + '/lesson/1'},
            ])
        self.assertEqual([tuple(row) for row in db.execute('SELECT * FROM learning_lessons')], before)

    def test_same_id_cannot_silently_change_url(self):
        db = self.db()
        lesson = {'id': 'fixed', 'url': SCHOOL + '/lesson/1', 'title': 'Original'}
        coursebook.save_lessons(db, SCHOOL, [lesson])
        with self.assertRaises(KbError):
            coursebook.save_lessons(db, SCHOOL, [{**lesson, 'url': SCHOOL + '/lesson/2'}])
        self.assertEqual(db.execute('SELECT url FROM learning_lessons').fetchone()[0], lesson['url'])

    def test_batch_collision_is_rejected_before_any_insert(self):
        db = self.db()
        with self.assertRaises(KbError):
            coursebook.save_lessons(db, SCHOOL, [
                {'id': 'same', 'url': SCHOOL + '/lesson/1'},
                {'id': 'same', 'url': SCHOOL + '/lesson/2'},
            ])
        self.assertEqual(db.execute('SELECT COUNT(*) FROM learning_lessons').fetchone()[0], 0)

    def test_uuid_inventory_preserves_display_order(self):
        db = self.db()
        lessons = coursebook.discover(SCHOOL, self.anchors(SCHOOL, [2, 1]))['lessons']
        coursebook.save_lessons(db, SCHOOL, lessons)
        rows = db.execute('SELECT url, position FROM learning_lessons ORDER BY position').fetchall()
        self.assertEqual([row['url'] for row in rows], [x['url'] for x in lessons])
        self.assertEqual([row['position'] for row in rows], [0, 1])

    def test_same_lesson_can_update_coverage(self):
        db = self.db()
        lesson = {'id': 'fixed', 'url': SCHOOL + '/lesson/1', 'state': 'partial'}
        coursebook.save_lessons(db, SCHOOL, [lesson])
        coursebook.save_lessons(db, SCHOOL, [{**lesson, 'state': 'covered'}])
        self.assertEqual(db.execute('SELECT state FROM learning_lessons').fetchone()[0], 'covered')


class BrowserLifetimeTests(unittest.TestCase):
    def test_walk_failure_only_disconnects_and_never_closes_browser(self):
        session = Mock()
        with patch.object(kurs, '_attach', return_value=session), \
             patch.object(kurs, '_metadata', return_value={'locked': True}), \
             patch.object(kurs, '_remember'):
            kurs._walk()
        session.close.assert_called_once()
        session.call.assert_not_called()

    def test_walk_exception_only_disconnects(self):
        session = Mock()
        with patch.object(kurs, '_attach', return_value=session), \
             patch.object(kurs, '_metadata', side_effect=OSError('fixture')), \
             patch.object(kurs, '_remember'):
            kurs._walk()
        session.close.assert_called_once()
        session.call.assert_not_called()


class RightsBoundaryTests(unittest.TestCase):
    def test_expired_or_revoked_right_never_navigates(self):
        for rights in ({'effects': ['read'], 'revoked': True},
                       {'effects': ['read'], 'expires_at': '2000-01-01T00:00:00+00:00'}):
            with self.subTest(rights=rights):
                page = Mock(gotos=[])
                result = coursebook.walk(page, rights, [{'href': SCHOOL + '/lesson/1', 'text': 'Урок'}])
                self.assertEqual(result['status'], 'blocked')
                page.goto.assert_not_called()

    def test_revocation_after_navigation_prevents_read(self):
        page = Mock(gotos=[])
        rights = {'origin': SCHOOL, 'effects': ['read']}
        result = coursebook.walk(page, rights, [{'href': SCHOOL + '/lesson/1', 'text': 'Урок'}],
                                 rights_reader=Mock(side_effect=[rights, None]))
        page.goto.assert_called_once()
        page.snap.assert_not_called()
        page.player.assert_not_called()
        self.assertEqual(result['lessons'][0]['state'], 'not_collected')

    def test_foreign_redirect_prevents_content_read(self):
        page = Mock(gotos=[])
        page.metadata.return_value = {'url': OTHER + '/lesson/1'}
        rights = {'origin': SCHOOL, 'effects': ['read']}
        result = coursebook.walk(page, rights, [{'href': SCHOOL + '/lesson/1', 'text': 'Урок'}])
        page.snap.assert_not_called()
        self.assertEqual(result['lessons'][0]['state'], 'not_collected')


class TargetAndPreflightTests(unittest.TestCase):
    def test_preflight_denies_permission_and_missing_streams(self):
        for allowed, hearing, seeing, code in ((False, True, True, 'PERMISSION_REQUIRED'),
                                             (True, False, False, 'CAPTURE_GAP')):
            with self.subTest(code=code), self.assertRaises(KbError) as error:
                coursebook.judge_streams('session', allowed=allowed, hearing=hearing, seeing=seeing)
            self.assertEqual(error.exception.code, code)
        for hearing, seeing in ((True, False), (False, True)):
            result = coursebook.judge_streams('session', allowed=True, hearing=hearing, seeing=seeing)
            self.assertFalse(result['complete_streams'])
            self.assertFalse(result['model_called'])

    def test_schedule_target_loss_does_not_attach_to_other_tab(self):
        auth = {'browser_target': 'selected', 'lesson_url': SCHOOL + '/lesson/1'}
        foreign = {'id': 'other', 'url': auth['lesson_url'], 'webSocketDebuggerUrl': 'unused'}
        with patch.object(plan, 'execution_allowed', return_value=True), \
             patch.object(browser, '_page_list', return_value=[foreign]), \
             patch.object(browser, 'Cdp') as cdp:
            with self.assertRaises(OSError):
                plan.capture_scheduled_page(auth)
            cdp.assert_not_called()

    def test_schedule_changed_page_discards_frame_and_disconnects(self):
        auth = {'browser_target': 'selected', 'lesson_url': SCHOOL + '/lesson/1'}
        target = {'id': 'selected', 'url': auth['lesson_url'], 'webSocketDebuggerUrl': 'exact-target'}
        session = Mock()
        session.evaluate.side_effect = [{'url': auth['lesson_url'], 'locked': False},
                                       {'url': OTHER + '/lesson/1', 'locked': False}]
        session.call.return_value = {'result': {'data': 'aGVsbG8='}}
        with patch.object(plan, 'execution_allowed', return_value=True), \
             patch.object(browser, '_page_list', return_value=[target]), \
             patch.object(browser, 'Cdp', return_value=session) as cdp:
            with self.assertRaises(OSError):
                plan.capture_scheduled_page(auth)
            cdp.assert_called_once_with('exact-target')
            session.close.assert_called_once()

    def test_schedule_denied_permission_never_lists_tabs(self):
        with patch.object(plan, 'execution_allowed', return_value=False), \
             patch.object(browser, '_page_list') as pages:
            with self.assertRaises(OSError):
                plan.capture_scheduled_page({})
            pages.assert_not_called()


class FutureOccurrenceTests(unittest.TestCase):
    def setUp(self):
        self.records = []
        self.clock = datetime(2030, 1, 1, tzinfo=timezone.utc)
        for name, replacement in (
            ('_load', Mock(side_effect=lambda: deepcopy(self.records))),
            ('_save', Mock(side_effect=lambda value: setattr(self, 'records', deepcopy(value)))),
            ('_when', Mock(side_effect=lambda value: datetime.fromisoformat(value) if value else self.clock)),
            ('ZoneInfo', Mock(return_value=timezone.utc)),
        ):
            mocked = patch.object(plan, name, replacement)
            mocked.start()
            self.addCleanup(mocked.stop)

    def add(self):
        return plan.add_lesson({'local': '2030-01-02T12:00', 'tz': 'UTC', 'minutes': 30,
            'join_before': 5, 'join_after': 5, 'source_id': 'source-one',
            'recurrence': {'frequency': 'daily', 'interval': 1, 'count': 2}})

    def test_future_occurrence_does_not_inherit_join_or_authorization(self):
        first = self.add()
        entered = plan.claim(first['id'], 'admit', '2030-01-02T12:00:00+00:00')
        rows = plan.lessons()
        self.assertTrue(entered['joined'])
        self.assertFalse(rows[1]['joined'])
        self.assertNotIn('authorization', rows[1])
        self.assertNotEqual(rows[0]['id'], rows[1]['id'])

    def test_cancel_rule_keeps_active_fact_and_cancels_future(self):
        first = self.add()
        plan.claim(first['id'], 'admit', '2030-01-02T12:00:00+00:00')
        rule = plan.rules()[0]
        cancelled = plan.cancel_lesson(rule['id'], rule['version'])
        self.assertTrue(cancelled['stop_required'])
        first, second = plan.lessons()
        self.assertTrue(first['joined'])
        self.assertTrue(first['stop_required'])
        self.assertEqual(second['state'], 'cancelled')
        self.assertFalse(second['stop_required'])

    def test_edit_invalidates_pinned_authorization_and_expiry_is_strict(self):
        first = self.add()
        auth = {'plan_sha256': plan._plan_pin(first), 'expires_at': '2030-01-02T13:00:00+00:00'}
        self.assertTrue(plan._authorization_valid(first, auth, self.clock))
        edited = plan.change_lesson(first['id'], {'expected_version': 1, 'local': '2030-01-02T13:00'})
        self.assertFalse(plan._authorization_valid(edited, auth, self.clock))
        at_expiry = datetime.fromisoformat(auth['expires_at'])
        self.assertFalse(plan._authorization_valid(first, auth, at_expiry))


if __name__ == '__main__':
    unittest.main()
