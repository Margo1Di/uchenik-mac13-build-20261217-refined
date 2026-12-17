from __future__ import annotations

import unittest

from uchenik.kurs import dangerous, proverit_vyzhimku, scrub_text, zateret


class KursSafetyTests(unittest.TestCase):
    def test_payment_and_logout_are_refused(self):
        self.assertTrue(dangerous("https://school.example/billing/pay"))
        self.assertTrue(dangerous("https://school.example/logout"))
        self.assertFalse(dangerous("http://127.0.0.1:9/urok/1"))

    def test_secrets_are_scrubbed(self):
        self.assertEqual(zateret({"password": "secret", "title": "урок"}), {"password": "***", "title": "урок"})
        self.assertNotIn("secret", scrub_text("token=secret и дальше текст"))

    def test_quote_must_be_in_the_transcript(self):
        transcript = "[00:00:03] я очень люблю этот урок целиком"
        good = "**правила**\n- делай так [00:00:03] «я очень люблю этот урок»\n"
        self.assertEqual(proverit_vyzhimku(good, transcript), [])
        bad = "**правила**\n- делай так [00:00:03] «совсем другие слова здесь»\n"
        self.assertTrue(proverit_vyzhimku(bad, transcript))
        missing_minute = "**правила**\n- делай так без времени\n"
        self.assertTrue(proverit_vyzhimku(missing_minute, transcript))
