"""Права источников: только временная БД и искусственные страницы."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import unittest
import uuid

from uchenik import coursebook
from uchenik.kb.errors import KbError
from uchenik.store import connect

ORIGIN = 'https://school.example/course'


def key():
    return str(uuid.uuid4())


class SourceRightsTests(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.db.execute('DELETE FROM learning_rights')
        self.db.execute('DELETE FROM learning_sources')
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def grant(self, **updates):
        payload = {'source_scope': {'origin': ORIGIN}, 'effects': ['metadata', 'read'],
                   'purpose': 'synthetic-only', 'evidence_refs': ['synthetic-owner-consent']}
        payload.update(updates)
        return coursebook.grant_rights(self.db, payload, key(), 'human')

    def test_browser_resolves_granted_course_prefix_and_revocation(self):
        from uchenik import browser
        granted = self.grant(effects=['read', 'retain'])
        page = ORIGIN + '/lesson/1'
        self.assertEqual(browser._source_origin(page), ORIGIN)
        self.assertTrue(browser._source_allowed(ORIGIN, page, retain=True))
        self.assertFalse(browser._source_allowed(ORIGIN, 'https://school.example/other', retain=True))
        coursebook.revoke_rights(self.db, granted['data']['id'], {'expected_version': 1}, key(), 'human')
        self.assertEqual(browser._source_origin(page), page)
        self.assertFalse(browser._source_allowed(ORIGIN, page, retain=True))

    def test_browser_does_not_expand_source_scoped_grant(self):
        from uchenik import browser
        source = coursebook.create_source(self.db, {'origin': ORIGIN, 'type': 'browser'}, key(), 'human')['data']['id']
        self.grant(effects=['read', 'retain'], source_scope={'origin': ORIGIN, 'source_ids': [source]})
        page = ORIGIN + '/lesson/1'
        self.assertEqual(browser._source_origin(page), page)
        self.assertFalse(browser._source_allowed(ORIGIN, page, retain=True))

    def test_preflight_does_not_accept_unrelated_global_streams(self):
        from unittest.mock import patch
        source = coursebook.create_source(self.db, {'origin': ORIGIN, 'type': 'meeting'}, key(), 'human')['data']['id']
        self.grant(effects=['capture', 'retain'])
        for selected in (None, 'another-source'):
            with patch('uchenik.capture.status', return_value={'running': True, 'source_id': selected, 'cursor': 9}), \
                 patch('uchenik.loopback.sound_status', return_value={'hear': True, 'source_id': selected}):
                with self.assertRaises(KbError) as gap:
                    coursebook.preflight_session(self.db, source)
                self.assertEqual(gap.exception.code, 'CAPTURE_GAP')

    def test_preflight_paused_or_unproven_frame_is_not_live_sight(self):
        from unittest.mock import patch
        source = coursebook.create_source(self.db, {'origin': ORIGIN, 'type': 'meeting'}, key(), 'human')['data']['id']
        self.grant(effects=['capture', 'retain'])
        for update in ({'paused': True}, {'pausing': True}, {'stopping': True}, {'blocked': True}, {'cursor': 0}):
            state = {'running': True, 'source_id': source, 'cursor': 9, **update}
            with patch('uchenik.capture.status', return_value=state), \
                 patch('uchenik.loopback.sound_status', return_value={'hear': False}):
                with self.assertRaises(KbError) as gap:
                    coursebook.preflight_session(self.db, source)
                self.assertEqual(gap.exception.code, 'CAPTURE_GAP')

    def test_scope_expiry_and_evidence_are_preserved(self):
        source = coursebook.create_source(self.db, {'origin': ORIGIN, 'type': 'browser', 'title': 'Synthetic'}, key(), 'human')['data']['id']
        expiry = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        made = self.grant(source_scope={'origin': ORIGIN, 'source_ids': [source], 'lesson_ids': ['2']}, expires_at=expiry)
        self.assertTrue(made['data']['usable'])
        self.assertIsNone(coursebook.rights_for(self.db, ORIGIN))
        self.assertIsNone(coursebook.rights_for(self.db, ORIGIN, source_id=source, lesson_id='1'))
        allowed = coursebook.rights_for(self.db, ORIGIN, source_id=source, lesson_id='2')
        self.assertEqual(allowed['evidence_refs'], ['synthetic-owner-consent'])
        self.assertEqual(allowed['expires_at'], expiry)

    def test_missing_evidence_and_expired_are_not_effective(self):
        self.grant(evidence_refs=[])
        self.assertIsNone(coursebook.rights_for(self.db, ORIGIN))
        made = self.grant()
        self.db.execute('UPDATE learning_rights SET expires_utc=? WHERE id=?', ('2000-01-01T00:00:00+00:00', made['data']['id']))
        self.db.commit()
        self.assertIsNone(coursebook.rights_for(self.db, ORIGIN))

    def test_revocation_does_not_resurrect_an_older_grant(self):
        self.grant()
        latest = self.grant()
        result = coursebook.revoke_rights(self.db, latest['data']['id'], {'expected_version': 1}, key(), 'human')
        self.assertTrue(result['data']['revoked'])
        self.assertIsNone(coursebook.rights_for(self.db, ORIGIN))
        with self.assertRaises(KbError):
            coursebook.revoke_rights(self.db, latest['data']['id'], {'expected_version': 1}, key(), 'human')

    def test_human_http_reads_exact_recording_scope_without_granting_it(self):
        from urllib.parse import urlencode, urlparse
        from uchenik import learning_http
        source = coursebook.create_source(self.db, {'origin': ORIGIN, 'type': 'meeting'}, key(), 'human')['data']['id']
        made = self.grant(source_scope={'origin': ORIGIN, 'source_ids': [source], 'lesson_ids': ['one']},
                          effects=['read', 'capture', 'retain'])
        class Handler:
            uchenik_role = 'human'
            def _send(inner, status, body):
                inner.status, inner.body = status, body
        handler = Handler()
        path = '/v1/rights?' + urlencode({'origin': ORIGIN, 'source_id': source, 'lesson_id': 'one'})
        self.assertTrue(learning_http.try_get(handler, urlparse(path)))
        self.assertEqual(handler.status, 200)
        self.assertEqual(handler.body['data']['rights']['id'], made['data']['id'])
        other = '/v1/rights?' + urlencode({'origin': ORIGIN, 'source_id': source, 'lesson_id': 'other'})
        learning_http.try_get(handler, urlparse(other))
        self.assertIsNone(handler.body['data']['rights'])
        handler.uchenik_role = 'machine'
        learning_http.try_get(handler, urlparse(path))
        self.assertEqual(handler.status, 403)
        self.assertEqual(self.db.execute('SELECT count(*) FROM learning_rights').fetchone()[0], 1)

    def test_machine_cannot_grant_or_revoke(self):
        made = self.grant()
        with self.assertRaises(KbError):
            coursebook.revoke_rights(self.db, made['data']['id'], {'expected_version': 1}, key(), 'machine')
        with self.assertRaises(KbError):
            coursebook.grant_rights(self.db, {}, key(), 'machine')
        self.assertIsNotNone(coursebook.rights_for(self.db, ORIGIN))

    def test_invalid_expiry_origin_and_wrong_source_are_rejected(self):
        for expiry in ('not-a-date', '2026-12-01T01:00:00', '2000-01-01T00:00:00Z'):
            with self.subTest(expiry=expiry), self.assertRaises(KbError):
                self.grant(expires_at=expiry)
        for origin in ('https://name:pass@school.example/course', 'https://', 'http://school.example', 'https://school.example:broken'):
            with self.subTest(origin=origin), self.assertRaises(KbError):
                self.grant(source_scope={'origin': origin})
        with self.assertRaises(KbError):
            self.grant(source_scope={'origin': ORIGIN, 'source_ids': ['unknown-source']})

    def test_revocation_between_lessons_prevents_next_goto(self):
        rights = {'origin': ORIGIN, 'effects': ['read'], 'revoked': False}
        calls, snapshots = [], []
        class Page:
            def goto(self, url): calls.append(url)
            def metadata(self): return {'url': calls[-1]}
            def snap(self):
                snapshots.append(1)
                return {'title': 'Synthetic lesson', 'url': calls[-1]}
            def player(self): return {'present': False}
        readings = 0
        def read(lesson_id):
            nonlocal readings
            readings += 1
            return rights if readings <= 4 else None
        result = coursebook.walk(Page(), rights, [{'href': ORIGIN + '/lesson/1', 'text': 'Урок 1'},
                                                 {'href': ORIGIN + '/lesson/2', 'text': 'Урок 2'}], rights_reader=read)
        self.assertEqual(calls, [ORIGIN + '/lesson/1'])
        self.assertEqual(len(snapshots), 1)
        self.assertEqual(result['status'], 'partial')

    def test_unrelated_school_and_traversal_never_open(self):
        rights = {'origin': ORIGIN, 'effects': ['read'], 'revoked': False}
        class Page:
            def goto(self, url): raise AssertionError('must not open')
        for target in ('https://other.example/lesson/1', ORIGIN + '/../lesson/1', ORIGIN + '/%2e%2e/lesson/1'):
            result = coursebook.walk(Page(), rights, [{'href': target, 'text': 'Урок 1'}])
            self.assertEqual(result['status'], 'partial')

    def test_v5_migration_preserves_legacy_row_but_does_not_trust_it(self):
        import sqlite3
        from uchenik.migrate import migrate, STEPS, current_version
        other = sqlite3.connect(':memory:')
        other.row_factory = sqlite3.Row
        try:
            migrate(other, STEPS[:4])
            other.execute("INSERT INTO learning_rights VALUES ('legacy',?,?,'synthetic',0,1,'2026-01-01')", (ORIGIN, json.dumps(['read'])))
            other.commit()
            migrate(other)
            from uchenik.migrate import LATEST
            self.assertEqual(current_version(other), LATEST)
            self.assertEqual(other.execute('SELECT COUNT(*) FROM learning_rights').fetchone()[0], 1)
            self.assertIsNone(coursebook.rights_for(other, ORIGIN))
        finally:
            other.close()


class CourseRedirectTests(unittest.TestCase):
    def test_redirect_outside_scope_never_extracts(self):
        calls = []
        class Page:
            def goto(self, url): calls.append(url)
            def metadata(self): return {'url': 'https://other.example/private'}
            def snap(self): raise AssertionError('must not read redirected content')
            def player(self): raise AssertionError('must not read redirected player')
        result = coursebook.walk(Page(), {'origin': ORIGIN, 'effects': ['read']},
                                 [{'href': ORIGIN + '/lesson/1', 'text': 'Урок 1'}])
        self.assertEqual(calls, [ORIGIN + '/lesson/1'])
        self.assertEqual(result['lessons'][0]['state'], 'not_collected')

    def test_revocation_during_snapshot_discards_result(self):
        rights = {'origin': ORIGIN, 'effects': ['read']}
        active = True
        class Page:
            def goto(self, url): pass
            def metadata(self): return {'url': ORIGIN + '/lesson/1'}
            def snap(self):
                nonlocal active
                active = False
                return {'url': ORIGIN + '/lesson/1', 'title': 'not allowed to retain'}
            def player(self): raise AssertionError('must not read after revocation')
        result = coursebook.walk(Page(), rights, [{'href': ORIGIN + '/lesson/1', 'text': 'Урок 1'}],
                                 rights_reader=lambda _id: rights if active else None)
        self.assertEqual(result['lessons'][0]['state'], 'not_collected')
        self.assertNotIn('not allowed to retain', json.dumps(result))

    def test_native_page_snapshot_is_bound_to_metadata_and_reconnected_session(self):
        from uchenik import kurs
        from unittest.mock import patch
        class Session:
            def evaluate(self, expression):
                self.expression = expression
                return {'url': ORIGIN}
        old, current = Session(), Session()
        page = kurs._Page(old)
        self.assertIsNone(page.snap())
        with patch.object(kurs, '_goto', return_value=current):
            page.goto(ORIGIN)
        self.assertIs(page.session, current)
        page.metadata()
        page.snap()
        self.assertIn('if (location.href !== ' + json.dumps(ORIGIN) + ') return null;', current.expression)
        self.assertLess(current.expression.index('location.href !=='), current.expression.index('cloneNode'))


class PlaybackCoverageTests(unittest.TestCase):
    def test_last_second_is_not_complete_coverage(self):
        result = coursebook._player({'present': True, 'duration': 100, 'current': 100, 'ranges': [[99, 100]]})
        self.assertEqual(result['state'], 'partial')
        self.assertFalse(result['played_complete'])
        self.assertFalse(result['processed'])

    def test_full_playback_is_not_processing_proof(self):
        result = coursebook._player({'present': True, 'duration': 100, 'ranges': [[0, 50], [40, 100]]})
        self.assertTrue(result['played_complete'])
        self.assertEqual(result['ranges'], [[0.0, 100.0]])
        self.assertFalse(result['processed'])
        self.assertEqual(result['state'], 'partial')

    def test_gap_and_invalid_ranges_cannot_be_complete(self):
        for ranges in ([[0, 40], [41, 100]], [[0, 101]], [[0, float('nan')]], [[True, 100]], ['bad']):
            with self.subTest(ranges=ranges):
                result = coursebook._player({'present': True, 'duration': 100, 'ranges': ranges})
                self.assertFalse(result['played_complete'])
                self.assertEqual(result['state'], 'partial')


class BrowserSourceGateTests(unittest.TestCase):
    def test_lost_tab_never_attaches_another_tab(self):
        from unittest.mock import Mock, patch
        from uchenik import browser
        session = Mock()
        session.call.side_effect = RuntimeError('selected tab closed')
        with patch.object(browser, '_attach') as attach:
            with self.assertRaises(RuntimeError):
                browser._goto(session, 9222, ORIGIN + '/lesson/2')
            attach.assert_not_called()

    def test_denied_page_reads_only_metadata_and_closes(self):
        from uchenik import browser
        from unittest.mock import patch
        calls = []
        class Session:
            def evaluate(self, code):
                calls.append(code)
                if code != browser._METADATA:
                    raise AssertionError('content read before grant')
                return {'url': ORIGIN, 'locked': False}
            def close(self): calls.append('closed')
        with patch.object(browser, '_page_list', return_value=[{'webSocketDebuggerUrl': 'synthetic'}]), \
             patch.object(browser, 'Cdp', return_value=Session()), \
             patch.object(browser, '_source_allowed', return_value=False):
            result = browser.read_open_page()
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(calls, [browser._METADATA, 'closed'])

    def test_denied_course_never_extracts_or_navigates(self):
        from uchenik import browser
        from unittest.mock import patch
        calls = []
        class Session:
            def evaluate(self, code):
                calls.append(code)
                if code != browser._METADATA:
                    raise AssertionError('content read before grant')
                return {'url': ORIGIN}
            def close(self): calls.append('closed')
        with patch.object(browser, '_attach', return_value=Session()), \
             patch.object(browser, '_source_allowed', return_value=False), \
             patch.object(browser, '_goto', side_effect=AssertionError('must not navigate')):
            result = browser.read_course()
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(calls, [browser._METADATA, 'closed'])

    def test_metadata_then_content_then_recheck(self):
        from uchenik import browser
        from unittest.mock import patch
        calls = []
        class Session:
            def evaluate(self, code):
                calls.append(code)
                return {'url': ORIGIN, 'text': 'synthetic allowed lesson', 'title': 'Synthetic'}
            def close(self): calls.append('closed')
        with patch.object(browser, '_page_list', return_value=[{'webSocketDebuggerUrl': 'synthetic'}]), \
             patch.object(browser, 'Cdp', return_value=Session()), \
             patch.object(browser, '_source_allowed', side_effect=[True, False]):
            result = browser.read_open_page()
        self.assertEqual(result['status'], 'blocked')
        self.assertNotIn('text', result)
        self.assertEqual(calls, [browser._METADATA, browser._EXTRACT, 'closed'])
