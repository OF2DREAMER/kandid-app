#!/usr/bin/env python3
"""Content-derived asset cache-busting and service-worker compatibility.

Proves that asset query keys come from asset bytes (identical bytes -> identical
key, changed bytes -> changed key), that the served shell uses those keys, and
that the service-worker strategy cannot resurrect a stale asset after a release.
"""

import os
import re
import tempfile
import unittest

ROOT = os.path.dirname(os.path.abspath(__file__))

import release_identity as release  # noqa: E402


class AssetVersionTests(unittest.TestCase):
    def test_identical_bytes_produce_identical_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = os.path.join(tmp, "first.js")
            second = os.path.join(tmp, "second.js")
            for path in (first, second):
                with open(path, "wb") as handle:
                    handle.write(b"var kindid = 1;\n")
            self.assertEqual(release.asset_content_version(first), release.asset_content_version(second))
            self.assertEqual(release.get_asset_version(first), release.get_asset_version(second))

    def test_changed_bytes_produce_changed_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "asset.js")
            with open(path, "wb") as handle:
                handle.write(b"var kindid = 1;\n")
            before = release.get_asset_version(path)
            with open(path, "wb") as handle:
                handle.write(b"var kindid = 2;\n")
            after = release.get_asset_version(path)
            self.assertNotEqual(before, after)

    def test_same_length_content_change_still_changes_the_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "asset.css")
            with open(path, "wb") as handle:
                handle.write(b"body{color:red}")
            before = release.get_asset_version(path)
            with open(path, "wb") as handle:
                handle.write(b"body{color:tan}")
            self.assertEqual(len(before), len(release.get_asset_version(path)))
            self.assertNotEqual(before, release.get_asset_version(path))

    def test_key_shape_is_twelve_lowercase_hex_characters(self):
        version = release.get_asset_version(os.path.join(ROOT, "app_core.js"))
        self.assertRegex(version, r"^[0-9a-f]{12}$")

    def test_missing_asset_has_no_version(self):
        self.assertIsNone(release.get_asset_version(os.path.join(ROOT, "definitely-not-an-asset.js")))


class IndexRenderTests(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as handle:
            self.html = handle.read()

    def test_render_is_deterministic(self):
        first = release.render_index_html(self.html, ROOT, commit="a" * 40)
        second = release.render_index_html(self.html, ROOT, commit="a" * 40)
        self.assertEqual(first, second)

    def test_render_uses_content_derived_keys_for_every_reference(self):
        rendered = release.render_index_html(self.html, ROOT, commit="a" * 40)
        references = re.findall(r'(?:src|href)="(/[^"?#\s]+?\.(?:js|css))(?:\?v=([^"]*))?"', rendered)
        self.assertGreaterEqual(len(references), 2)
        for asset_path, key in references:
            expected = release.get_asset_version(os.path.join(ROOT, asset_path.lstrip("/")))
            self.assertEqual(key, expected, asset_path)

    def test_render_drops_manual_version_literals(self):
        rendered = release.render_index_html(self.html, ROOT, commit="a" * 40)
        for literal in ("?v=3.4.1", "?v=3.3.3", "?v=4.3.3", "?v=1.0.0"):
            self.assertNotIn(literal, rendered)

    def test_render_is_idempotent(self):
        once = release.render_index_html(self.html, ROOT, commit="a" * 40)
        twice = release.render_index_html(once, ROOT, commit="a" * 40)
        self.assertEqual(once, twice)

    def test_render_writes_exactly_one_build_meta_tag(self):
        rendered = release.render_index_html(self.html, ROOT, commit="a" * 40)
        self.assertEqual(rendered.count('name="build-commit"'), 1)
        rerendered = release.render_index_html(rendered, ROOT, commit="a" * 40)
        self.assertEqual(rerendered.count('name="build-commit"'), 1)

    def test_render_never_invents_a_key_for_a_missing_file(self):
        html = '<html><head></head><body><script src="/ghost-asset.js?v=9.9.9"></script></body></html>'
        rendered = release.render_index_html(html, ROOT, commit="a" * 40)
        self.assertIn('src="/ghost-asset.js?v=9.9.9"', rendered)

    def test_render_leaves_absolute_external_urls_alone(self):
        html = '<html><head></head><body><script src="https://cdn.example.com/lib.js"></script></body></html>'
        self.assertEqual(release.render_index_html(html, ROOT, commit="a" * 40), html.replace("<head>", '<head>\n  <meta name="build-commit" content="%s">' % ("a" * 40)))


class ServiceWorkerCompatibilityTests(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(ROOT, "sw.js"), encoding="utf-8") as handle:
            self.sw = handle.read()

    def test_caches_are_keyed_by_the_full_request_url(self):
        # The Request object includes ?v=<content hash>, so a new build is a new
        # cache entry and an old entry can never satisfy a new request.
        self.assertIn("cache.put(event.request", self.sw)
        self.assertIn("caches.match(event.request)", self.sw)

    def test_strategy_stays_network_first(self):
        self.assertLess(
            self.sw.index("fetch(event.request)"),
            self.sw.index("caches.match(event.request)"),
            "network-first ordering is what keeps an online client on the new release",
        )

    def test_api_and_health_are_never_cached(self):
        self.assertIn("url.pathname === '/api'", self.sw)
        self.assertIn("url.pathname === '/health'", self.sw)

    def test_no_asset_filename_is_hardcoded(self):
        for asset in ("app_core.js", "style.css", "tailwind.compiled.css", "observability.js"):
            self.assertNotIn(asset, self.sw)

    def test_cache_name_is_versioned(self):
        self.assertRegex(self.sw, r"CACHE_NAME\s*=\s*'kandid-v[0-9][0-9.]*'")

    def test_shell_urls_are_build_specific(self):
        with open(os.path.join(ROOT, "index.html"), encoding="utf-8") as handle:
            rendered = release.render_index_html(handle.read(), ROOT, commit="a" * 40)
        keys = re.findall(r"/app_core\.js\?v=([0-9a-f]{12})", rendered)
        self.assertEqual(len(keys), 1, "the shell must reference the bundle exactly once")
        self.assertEqual(keys[0], release.get_asset_version(os.path.join(ROOT, "app_core.js")))


if __name__ == "__main__":
    unittest.main(verbosity=2)
