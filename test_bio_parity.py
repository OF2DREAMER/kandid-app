#!/usr/bin/env python3
"""Frontend/backend parity for the 150-character bio limit.

The browser counts user-perceived characters with Intl.Segmenter (UAX #29).
The server counts with the `regex` module's \\X. This test runs the shipped
`bioCountChars` from app_core.js in Node and checks that every corpus entry
gets the same number from both sides.

The reported bug: the old server counter split Devanagari conjuncts, so a bio
that showed "150/150" in the browser was rejected by the API as too long.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server

CORPUS = [
    "",
    "a",
    "hello world",
    "Designing quiet interfaces for loud cities.",
    # Devanagari: syllables, conjuncts, virama + ZWJ
    "नमस्ते",
    "कि",
    "क्ष",
    "स्ते",
    "क्र",
    "द्ध",
    "क्‍ष",
    "हिन्दी",
    "मनीष गुप्ता",
    # Combining marks
    "e\u0301",
    "a\u0308\u0301",
    "e\u0301\u0327",
    # Emoji
    "😀",
    "👨‍👩‍👧‍👦",
    "👩🏽‍💻",
    "🧑‍🚀🧑🏿‍🚀",
    "👍🏽",
    "❤️",
    "1️⃣",
    "👩‍❤️‍👨",
    # Flags and tag sequences
    "🇮🇳",
    "🇮🇳🇺🇸🇬🇧",
    "🏴󠁧󠁢󠁳󠁣󠁴󠁿",
    # Other scripts
    "한국어",
    "각",
    "が",
    "ภาษาไทย",
    "مَرْحَبًا",
    # Mixed, and boundary shapes
    "Hi 😀 नमस्ते 🇮🇳",
    "A‍B",
    "a" * 150,
    "😀" * 150,
    "👨‍👩‍👧‍👦" * 150,
    "🇮🇳" * 150,
    "क्ष" * 150,
    "😀" * 151,
    "क्ष" * 151,
]

NODE_SCRIPT = r"""
const fs = require('fs');
const app = fs.readFileSync(process.argv[2], 'utf8');
function extract(name) {
  const sig = 'function ' + name + '(';
  const start = app.indexOf(sig);
  if (start < 0) throw new Error('missing ' + name);
  let depth = 0, i = app.indexOf('{', start);
  for (let j = i; j < app.length; j++) {
    if (app[j] === '{') depth++;
    else if (app[j] === '}') { depth--; if (depth === 0) return app.slice(start, j + 1); }
  }
  throw new Error('unbalanced ' + name);
}
const helpers = 'var BIO_MAX_CHARS = 150;\n' + extract('bioCountChars');
const api = new Function(helpers + '\nreturn bioCountChars;')();
const corpus = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
process.stdout.write(JSON.stringify(corpus.map(s => api(s))));
"""


@unittest.skipIf(shutil.which("node") is None, "node is needed to run app_core.js")
class TestBioCountingParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="bio-parity-")
        corpus_path = os.path.join(cls.tmpdir, "corpus.json")
        script_path = os.path.join(cls.tmpdir, "count.js")
        with open(corpus_path, "w", encoding="utf-8") as handle:
            json.dump(CORPUS, handle, ensure_ascii=False)
        with open(script_path, "w", encoding="utf-8") as handle:
            handle.write(NODE_SCRIPT)
        result = subprocess.run(
            ["node", script_path, os.path.join(PROJECT_DIR, "app_core.js"), corpus_path],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            raise AssertionError("node failed: " + result.stderr[:500])
        cls.frontend = json.loads(result.stdout)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def test_same_count_for_every_corpus_entry(self):
        self.assertEqual(len(self.frontend), len(CORPUS))
        mismatches = []
        for text, front in zip(CORPUS, self.frontend):
            back = server.bio_grapheme_length(text)
            if front != back:
                mismatches.append((text, front, back))
        self.assertEqual(mismatches, [], "frontend and backend disagree on: %r" % (mismatches,))

    def test_the_old_mismatch_is_gone(self):
        # Devanagari conjuncts used to count one extra cluster on the server.
        index = CORPUS.index("स्ते")
        self.assertEqual(self.frontend[index], 1)
        self.assertEqual(server.bio_grapheme_length("स्ते"), 1)

    def test_a_full_bio_of_conjuncts_is_exactly_at_the_limit(self):
        bio = "क्ष" * 150
        self.assertEqual(server.bio_grapheme_length(bio), 150)
        self.assertEqual(server.bio_grapheme_length(bio + "क्ष"), 151)
        self.assertEqual(self.frontend[CORPUS.index("क्ष" * 150)], 150)
        self.assertEqual(self.frontend[CORPUS.index("क्ष" * 151)], 151)


if __name__ == "__main__":
    unittest.main(verbosity=2)
