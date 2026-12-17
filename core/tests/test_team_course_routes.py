"""Маршруты итога курса: настоящая SQLite, без HTTP-сокета и inference."""
import json
import unittest
import uuid
from unittest.mock import patch
from urllib.parse import urlparse
import test_team_course as fixtures
from uchenik.server import Handler


class CourseRouteTests(unittest.TestCase):
    def setUp(self):
        self.fx = fixtures.CourseTeamTests()
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)
        self.binding = self.fx.bind()
        self.fx.chunk(self.binding)
        self.fx.model.side_effect = None
        self.fx.model.return_value = 'Сводный результат по двум свидетельствам. Не независимая приёмка.'
        self.handler = object.__new__(Handler)
        self.handler.uchenik_role = 'human'
        self.key = str(uuid.uuid4())
        self.handler.headers = {'Idempotency-Key': self.key}
        self.sent = []
        self.handler._send = lambda status, body: self.sent.append((status, body))
        self.base = '/v1/courses/' + self.fx.source

    def route(self, suffix, body=None, query=''):
        self.assertTrue(self.handler._course_route(urlparse(self.base + suffix + query), body))
        return self.sent[-1]

    def test_get_scope_has_no_material_or_model(self):
        code, body = self.route('/scope')
        self.assertEqual(code, 200)
        self.assertNotIn('material', body['data'])
        self.assertFalse(body['data']['coverage']['all_selected_understood'])
        self.fx.model.assert_not_called()

    def test_get_summary_does_not_start_inference(self):
        code, body = self.route('/summary')
        self.assertEqual(code, 200)
        self.assertEqual(body['data']['status'], 'not_found')
        self.fx.model.assert_not_called()

    def test_machine_cannot_start_summary(self):
        self.handler.uchenik_role = 'machine'
        code, body = self.route('/summary', {'lesson_ids': ['one']})
        self.assertEqual(code, 403)
        self.fx.model.assert_not_called()

    def test_source_role_spoof_denied(self):
        self.handler.uchenik_role = 'machine'
        code, body = self.route('/summary', {'lesson_ids': ['one'], 'role': 'human'})
        self.assertEqual(code, 403)
        self.fx.model.assert_not_called()

    def test_durable_idempotent_request_does_not_repeat_model(self):
        code, first = self.route('/summary', {'lesson_ids': ['one']})
        self.assertEqual(code, 200)
        self.assertEqual(first['data']['status'], 'completed')
        self.assertTrue(first['model_called'])
        self.fx.model.assert_called_once()
        code, second = self.route('/summary', {'lesson_ids': ['one']})
        self.assertEqual(code, 200)
        self.assertEqual(first, second)
        self.fx.model.assert_called_once()
        code, changed = self.route('/summary', {'lesson_ids': ['two']})
        self.assertEqual(code, 409)
        self.fx.model.assert_called_once()

    def test_interrupted_running_request_never_restarts_effect(self):
        with patch('uchenik.program.summarize_course', side_effect=OSError('synthetic crash')):
            code, _ = self.route('/summary', {'lesson_ids': ['one']})
        self.assertEqual(code, 503)
        code, cached = self.route('/summary', {'lesson_ids': ['one']})
        self.assertEqual(code, 200)
        self.assertEqual(cached['data']['status'], 'running')
        self.fx.model.assert_not_called()

    def test_new_request_after_revoke_does_not_infer(self):
        from uchenik import coursebook
        code, first = self.route('/summary', {'lesson_ids': ['one']})
        self.assertEqual(code, 200)
        coursebook.revoke_rights(self.fx.db, self.fx.rights, {'expected_version': 1}, str(uuid.uuid4()), 'human')
        code, second = self.route('/summary', {'lesson_ids': ['one']})
        self.assertEqual(code, 403)
        self.assertNotIn(first['data']['text'], json.dumps(second, ensure_ascii=False))
        self.fx.model.assert_called_once()

    def test_revoked_empty_course_does_not_expose_scope_or_summary(self):
        from uchenik import coursebook
        self.fx.db.execute("DELETE FROM schema_events WHERE kind='lesson.bound'")
        self.fx.db.commit()
        coursebook.revoke_rights(self.fx.db, self.fx.rights, {'expected_version': 1}, str(uuid.uuid4()), 'human')
        for suffix in ('/scope', '/summary'):
            code, body = self.route(suffix)
            self.assertEqual(code, 403)
            self.assertEqual(body['error']['code'], 'SOURCE_FORBIDDEN')
        self.fx.model.assert_not_called()

    def test_prior_instance_running_is_unknown_without_dispatch(self):
        with patch('uchenik.program.summarize_course', side_effect=OSError('synthetic crash')):
            self.route('/summary', {'lesson_ids': ['one']})
        with patch('uchenik.lifecycle.instance_id', return_value='different-core-instance'):
            code, body = self.route('/summary', {'lesson_ids': ['one']})
        self.assertEqual(code, 200)
        self.assertEqual(body['data']['status'], 'unknown')
        self.assertIsNone(body['model_called'])
        self.fx.model.assert_not_called()

    def test_invalid_lessons_and_unrelated_route(self):
        code, _ = self.route('/summary', {'lesson_ids': ['foreign']})
        self.assertEqual(code, 400)
        self.assertFalse(self.handler._course_route(urlparse('/unrelated')))
        self.fx.model.assert_not_called()


if __name__ == '__main__':
    unittest.main()
