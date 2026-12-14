#!/usr/bin/env python3
"""Bio character limit (150 graphemes) — backend enforcement and counting."""
import os
import re
import sys
import unittest

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server


class TestBioCharacterCounting(unittest.TestCase):
    def test_limit_is_150(self):
        self.assertEqual(server.BIO_MAX_CHARS, 150)

    def test_empty_and_none_count_zero(self):
        self.assertEqual(server.bio_grapheme_length(""), 0)
        self.assertEqual(server.bio_grapheme_length(None), 0)

    def test_ascii_boundaries(self):
        self.assertEqual(server.bio_grapheme_length("a" * 149), 149)
        self.assertEqual(server.bio_grapheme_length("a" * 150), 150)
        self.assertEqual(server.bio_grapheme_length("a" * 151), 151)

    def test_emoji_counts_once(self):
        self.assertEqual(server.bio_grapheme_length("😀"), 1)
        self.assertEqual(server.bio_grapheme_length("😀" * 150), 150)
        self.assertEqual(server.bio_grapheme_length("😀" * 151), 151)

    def test_zwj_family_counts_once(self):
        family = "👨‍👩‍👧‍👦"
        self.assertEqual(server.bio_grapheme_length(family), 1)
        self.assertEqual(server.bio_grapheme_length(family * 150), 150)

    def test_skin_tone_and_variation_selector(self):
        self.assertEqual(server.bio_grapheme_length("👍🏽"), 1)
        self.assertEqual(server.bio_grapheme_length("❤️"), 1)

    def test_flags_count_once(self):
        self.assertEqual(server.bio_grapheme_length("🇮🇳"), 1)
        self.assertEqual(server.bio_grapheme_length("🇮🇳" * 150), 150)

    def test_devanagari_syllable(self):
        # क + ि is one visible character, not two.
        self.assertEqual(server.bio_grapheme_length("कि"), 1)
        self.assertEqual(server.bio_grapheme_length("कि" * 150), 150)

    def test_devanagari_conjuncts(self):
        # A conjunct (consonant + virama + consonant) is one user-perceived
        # character. The old counter split it, so the frontend and the backend
        # disagreed on the same bio.
        for conjunct in ("क्ष", "स्ते", "क्र", "द्ध", "क्‍ष"):
            self.assertEqual(server.bio_grapheme_length(conjunct), 1, conjunct)
        self.assertEqual(server.bio_grapheme_length("स्ते" * 150), 150)

    def test_keycap_and_tag_flag(self):
        self.assertEqual(server.bio_grapheme_length("1️⃣"), 1)
        self.assertEqual(server.bio_grapheme_length("🏴󠁧󠁢󠁳󠁣󠁴󠁿"), 1)

    def test_independent_scripts(self):
        # Korean jamo combine, Thai and Arabic marks attach to their base.
        self.assertEqual(server.bio_grapheme_length("각"), 1)
        self.assertEqual(server.bio_grapheme_length("가"), 1)
        self.assertEqual(server.bio_grapheme_length("e\u0301"), 1)
        self.assertGreater(server.bio_grapheme_length("ภาษาไทย"), 1)
        self.assertGreater(server.bio_grapheme_length("مَرْحَبًا"), 1)

    def test_uses_unicode_segmentation_not_the_fallback(self):
        # The browser counts with Intl.Segmenter (UAX #29). The server must use
        # the same standard, so the dependency has to be installed.
        self.assertIsNotNone(
            server._GRAPHEME_CLUSTER,
            "install requirements.txt: the bio limit needs the regex module",
        )
        self.assertEqual(server.BIO_COUNTER_MODE, "regex")


class TestCounterModeIsObservable(unittest.TestCase):
    """A missing dependency must never fall back without anyone noticing."""

    @classmethod
    def setUpClass(cls):
        path = os.path.join(PROJECT_DIR, "server.py")
        with open(path, "r", encoding="utf-8") as handle:
            cls.source = handle.read()

    def test_health_reports_the_active_counter(self):
        start = self.source.index('if path in ["/health", "/healthz", "/api/health"]:')
        block = self.source[start:start + 1200]
        self.assertIn('"bio_grapheme_counter": BIO_COUNTER_MODE', block)

    def test_fallback_prints_a_warning(self):
        self.assertIn("WARNING: the 'regex' module is not installed", self.source)
        self.assertIn('BIO_COUNTER_MODE = "approximate-fallback"', self.source)


class TestBioUpdateEndpoint(unittest.TestCase):
    """Source contract of the /api/user/update guard."""

    @classmethod
    def setUpClass(cls):
        path = os.path.join(PROJECT_DIR, "server.py")
        with open(path, "r", encoding="utf-8") as handle:
            cls.source = handle.read()
        start = cls.source.index('if path == "/api/user/update"')
        end = cls.source.index('if path in ["/api/user/photo", "/api/user/avatar"]', start)
        cls.handler = cls.source[start:end]

    def test_guard_exists_before_any_write(self):
        guard = self.handler.index("bio_grapheme_length(bio)")
        write = self.handler.index('UPDATE users SET bio = ?')
        self.assertLess(guard, write)

    def test_guard_rejects_over_limit(self):
        self.assertIn("bio_length > BIO_MAX_CHARS", self.handler)
        self.assertRegex(self.handler, r"send_json\(400")
        self.assertIn('"max_length": BIO_MAX_CHARS', self.handler)

    def test_error_message_is_clear(self):
        self.assertIn("Bio must be", self.handler)
        self.assertIn("characters or fewer", self.handler)


class TestNoSilentTruncation(unittest.TestCase):
    def test_handler_never_slices_bio(self):
        path = os.path.join(PROJECT_DIR, "server.py")
        with open(path, "r", encoding="utf-8") as handle:
            source = handle.read()
        self.assertNotRegex(source, r"bio\s*=\s*bio\[:")
        self.assertNotIn("bio[:BIO_MAX_CHARS]", source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
