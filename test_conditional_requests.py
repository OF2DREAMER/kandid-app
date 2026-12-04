#!/usr/bin/env python3
"""Unit coverage for RFC 9110 If-None-Match parsing and weak comparison."""

import unittest

import conditional_requests as conditional

STRONG = '"cbccffccf16b8f03240f7961b6015b1d"'


class ParseTests(unittest.TestCase):
    def test_wildcard(self):
        self.assertEqual(conditional.parse_if_none_match("*"), ["*"])
        self.assertEqual(conditional.parse_if_none_match("  *  "), ["*"])

    def test_single_strong_tag(self):
        self.assertEqual(conditional.parse_if_none_match(STRONG), [STRONG])

    def test_single_weak_tag(self):
        self.assertEqual(conditional.parse_if_none_match("W/" + STRONG), [STRONG])

    def test_lowercase_weak_prefix_is_accepted(self):
        self.assertEqual(conditional.parse_if_none_match("w/" + STRONG), [STRONG])

    def test_multiple_validators(self):
        header = '"one", W/"two",\t"three"'
        self.assertEqual(conditional.parse_if_none_match(header), ['"one"', '"two"', '"three"'])

    def test_commas_inside_an_entity_tag_are_preserved(self):
        self.assertEqual(conditional.parse_if_none_match('"a,b"'), ['"a,b"'])

    def test_empty_and_invalid_headers(self):
        for value in (None, "", "   ", ",,,", "not-a-tag"):
            self.assertEqual(conditional.parse_if_none_match(value), [], value)

    def test_unterminated_tag_is_ignored(self):
        self.assertEqual(conditional.parse_if_none_match('"unterminated'), [])


class NotModifiedTests(unittest.TestCase):
    def test_strong_match(self):
        self.assertTrue(conditional.not_modified(STRONG, STRONG))

    def test_weak_validator_matches_strong_entity_tag(self):
        self.assertTrue(conditional.not_modified("W/" + STRONG, STRONG))

    def test_weak_entity_tag_matches_strong_validator(self):
        self.assertTrue(conditional.not_modified(STRONG, "W/" + STRONG))

    def test_weak_matches_weak(self):
        self.assertTrue(conditional.not_modified("W/" + STRONG, "W/" + STRONG))

    def test_multiple_validators_match_on_any(self):
        self.assertTrue(conditional.not_modified('"other", W/' + STRONG, STRONG))

    def test_wildcard_matches(self):
        self.assertTrue(conditional.not_modified("*", STRONG))

    def test_non_matching_validator(self):
        self.assertFalse(conditional.not_modified('"stale-etag"', STRONG))

    def test_missing_header_or_etag(self):
        self.assertFalse(conditional.not_modified(None, STRONG))
        self.assertFalse(conditional.not_modified("", STRONG))
        self.assertFalse(conditional.not_modified(STRONG, ""))

    def test_wildcard_without_a_representation_is_not_matched(self):
        self.assertFalse(conditional.not_modified("*", ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
