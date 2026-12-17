"""Поправки не теряются из-за неявного limit; только SQLite, без модели."""
import hashlib
import sqlite3
import unittest
from unittest.mock import patch
from uchenik.voice.save import ensure_schema, context_corrections


class FullCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        ensure_schema(self.db)
        self.allowed = patch('uchenik.voice.save._candidates_allowed', return_value=True)
        self.allowed.start()
        self.addCleanup(self.allowed.stop)
        for index in range(12):
            self.add('rule-' + str(index), 'root-' + str(index), 'ctx', 'Правило ' + str(index))
        self.add('foreign', 'foreign-root', 'other', 'Чужая поправка')

    def add(self, identity, parent, context, body):
        self.db.execute('INSERT INTO voice_knowledge VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (identity, context, 'answer', 'Поправка', body, '', '2026-12-10T00:00:00Z',
             hashlib.sha256(body.encode()).hexdigest(), 'correction', parent, 'saved', 'dialogue', '[]'))
        self.db.commit()

    def test_all_twelve_independent_rules_are_kept(self):
        rows = context_corrections(self.db, 'ctx')
        self.assertEqual(len(rows), 12)
        self.assertEqual({row['id'] for row in rows}, {'rule-' + str(i) for i in range(12)})
        self.assertNotIn('foreign', {row['id'] for row in rows})

    def test_superseded_rule_has_only_latest_version(self):
        self.add('replacement', 'rule-0', 'ctx', 'Новая версия нулевого правила')
        rows = context_corrections(self.db, 'ctx')
        self.assertEqual(len(rows), 12)
        self.assertIn('replacement', {row['id'] for row in rows})
        self.assertNotIn('rule-0', {row['id'] for row in rows})

    def test_explicit_view_limit_and_invalid_limits(self):
        self.assertEqual(len(context_corrections(self.db, 'ctx', limit=3)), 3)
        for limit in [0, -1, True, '3']:
            with self.assertRaises(ValueError):
                context_corrections(self.db, 'ctx', limit=limit)


if __name__ == '__main__':
    unittest.main()
