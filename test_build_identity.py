#!/usr/bin/env python3
"""Build identity contract for the release-safety patch.

``/health`` and the served SPA shell must report the same build commit, taken
only from ``RENDER_GIT_COMMIT``. A missing or malformed value must be reported
as ``unknown``, never guessed, and the product version must stay a separate
field that is never used as a commit id.
"""

import hashlib
import json
import os
import re
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest.mock import patch

ROOT = os.path.dirname(os.path.abspath(__file__))

# Pin the test process before importing server so an ambient .env cannot select
# a real database or a production media provider.
_TEST_ENV = {
    "ENVIRONMENT": "test",
    "DATABASE_URL": "",
    "BREVO_API_KEY": "",
    "RESEND_API_KEY": "",
    "RENDER": "",
    "RENDER_GIT_COMMIT": "",
}
os.environ.update(_TEST_ENV)

import release_identity  # noqa: E402
import server  # noqa: E402

VALID_SHA = "6a2aa9287ffe4a2ba916430cd2dacd0660a4c434"
META_RE = re.compile(r'<meta name="build-commit" content="([^"]*)"')
ASSET_REF_RE = re.compile(r'(?:src|href)="(/[^"?#\s]+?\.(?:js|css))(?:\?v=([^"]*))?"')


class BuildCommitNormalizationTests(unittest.TestCase):
    def test_full_sha1_is_accepted_and_lowercased(self):
        self.assertEqual(
            release_identity.normalize_build_commit(VALID_SHA.upper()),
            VALID_SHA,
        )

    def test_full_sha256_is_accepted(self):
        sha256 = "a" * 64
        self.assertEqual(release_identity.normalize_build_commit(sha256), sha256)

    def test_missing_variable_is_unknown_and_sourced_as_unavailable(self):
        self.assertEqual(release_identity.get_build_commit({}), "unknown")
        self.assertEqual(release_identity.get_build_commit_source({}), "unavailable")

    def test_abbreviated_sha_is_rejected(self):
        self.assertEqual(release_identity.get_build_commit({"RENDER_GIT_COMMIT": "6a2aa92"}), "unknown")

    def test_truncated_and_overlong_values_are_rejected(self):
        for value in ("6a2aa9287ffe4a2ba916430cd2dacd0660a4c43", VALID_SHA + "0", "a" * 65):
            self.assertEqual(
                release_identity.get_build_commit({"RENDER_GIT_COMMIT": value}),
                "unknown",
                value,
            )

    def test_malformed_values_are_rejected(self):
        for value in ("", "   ", "not-a-sha", "zzzz", "6a2a a9287ffe4a2ba916430cd2dacd0660a4c434",
                      "sha=6a2aa9287ffe4a2ba916430cd2dacd0660a4c434"):
            self.assertEqual(
                release_identity.get_build_commit({"RENDER_GIT_COMMIT": value}),
                "unknown",
                value,
            )

    def test_non_string_values_are_rejected(self):
        for value in (None, 12345, b"6a2aa9287ffe4a2ba916430cd2dacd0660a4c434", [], {}):
            self.assertEqual(
                release_identity.get_build_commit({"RENDER_GIT_COMMIT": value}),
                "unknown",
                value,
            )

    def test_source_names_the_environment_variable(self):
        self.assertEqual(
            release_identity.get_build_commit_source({"RENDER_GIT_COMMIT": VALID_SHA}),
            "RENDER_GIT_COMMIT",
        )

    def test_product_version_is_never_a_commit_id(self):
        self.assertIsNone(release_identity.normalize_build_commit("v5.2.2"))


class _HandlerFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.chdir(ROOT)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.KandidHandler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.httpd.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)

    def request(self, path, headers=None):
        request = urllib.request.Request(
            self.base + path,
            headers={"Connection": "close", **(headers or {})},
        )
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                return response.status, response.read(), dict(response.headers)
        except urllib.error.HTTPError as error:
            try:
                body = error.read()
            except Exception:
                body = b""
            return error.code, body, dict(error.headers or {})


class HealthIdentityTests(_HandlerFixture):
    def test_health_exposes_configured_commit(self):
        with patch.dict(os.environ, {"RENDER_GIT_COMMIT": VALID_SHA}):
            status, body, _ = self.request("/health")
        self.assertEqual(status, 200)
        payload = json.loads(body.decode("utf-8"))
        self.assertEqual(payload["commit"], VALID_SHA)
        self.assertEqual(payload["commit_source"], "RENDER_GIT_COMMIT")

    def test_health_keeps_existing_fields_and_separates_version(self):
        with patch.dict(os.environ, {"RENDER_GIT_COMMIT": VALID_SHA}):
            _, body, _ = self.request("/health")
        payload = json.loads(body.decode("utf-8"))
        for field in ("status", "environment", "database_engine", "app_url", "version", "time"):
            self.assertIn(field, payload)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["version"], "v5.2.2")
        self.assertNotEqual(payload["version"].lower(), payload["commit"])

    def test_health_reports_unknown_without_the_variable(self):
        with patch.dict(os.environ, {}, clear=True):
            status, body, _ = self.request("/health")
        self.assertEqual(status, 200)
        payload = json.loads(body.decode("utf-8"))
        self.assertEqual(payload["commit"], "unknown")
        self.assertEqual(payload["commit_source"], "unavailable")

    def test_health_reports_unknown_for_malformed_values(self):
        for value in ("not-a-commit", "6a2aa92", ""):
            with patch.dict(os.environ, {"RENDER_GIT_COMMIT": value}):
                _, body, _ = self.request("/health")
            payload = json.loads(body.decode("utf-8"))
            self.assertEqual(payload["commit"], "unknown", value)


class ShellIdentityTests(_HandlerFixture):
    def test_shell_meta_matches_health_commit(self):
        with patch.dict(os.environ, {"RENDER_GIT_COMMIT": VALID_SHA}):
            status, body, _ = self.request("/")
            _, health_body, _ = self.request("/health")
        self.assertEqual(status, 200)
        meta = META_RE.search(body.decode("utf-8"))
        self.assertIsNotNone(meta, "served shell has no build-commit meta tag")
        self.assertEqual(meta.group(1), json.loads(health_body.decode("utf-8"))["commit"])

    def test_shell_meta_is_unknown_without_the_variable(self):
        with patch.dict(os.environ, {}, clear=True):
            _, body, _ = self.request("/")
        meta = META_RE.search(body.decode("utf-8"))
        self.assertIsNotNone(meta)
        self.assertEqual(meta.group(1), "unknown")

    def test_shell_references_only_content_derived_keys(self):
        _, body, _ = self.request("/")
        text = body.decode("utf-8")
        references = ASSET_REF_RE.findall(text)
        self.assertGreaterEqual(len(references), 2, "shell should reference local JS/CSS assets")
        for asset_path, served_key in references:
            expected = release_identity.get_asset_version(os.path.join(ROOT, asset_path.lstrip("/")))
            self.assertIsNotNone(expected, asset_path)
            self.assertEqual(served_key, expected, asset_path)

    def test_shell_has_no_manual_version_literals(self):
        _, body, _ = self.request("/")
        text = body.decode("utf-8")
        for literal in ("?v=3.4.1", "?v=3.3.3", "?v=4.3.3", "?v=1.0.0"):
            self.assertNotIn(literal, text)

    def test_shell_revalidates_with_a_content_derived_etag(self):
        _, _, headers = self.request("/")
        etag = headers.get("ETag")
        self.assertTrue(etag, "shell should carry an ETag")
        status, body, second_headers = self.request("/", {"If-None-Match": etag})
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
        self.assertEqual(second_headers.get("ETag"), etag)

    def test_invite_route_serves_the_same_shell_identity(self):
        with patch.dict(os.environ, {"RENDER_GIT_COMMIT": VALID_SHA}):
            _, shell, _ = self.request("/")
            status, invited, _ = self.request("/invite/abc123")
        self.assertEqual(status, 200)
        self.assertEqual(META_RE.search(shell.decode("utf-8")).group(1), VALID_SHA)
        self.assertEqual(META_RE.search(invited.decode("utf-8")).group(1), VALID_SHA)

    def test_static_assets_are_served_unmodified(self):
        with open(os.path.join(ROOT, "app_core.js"), "rb") as handle:
            on_disk = handle.read()
        status, body, _ = self.request("/app_core.js")
        self.assertEqual(status, 200)
        self.assertEqual(body, on_disk)

    def test_every_referenced_asset_resolves_with_matching_bytes(self):
        _, body, _ = self.request("/")
        references = ASSET_REF_RE.findall(body.decode("utf-8"))
        self.assertGreaterEqual(len(references), 2)
        for asset_path, key in references:
            status, served, _ = self.request("%s?v=%s" % (asset_path, key))
            self.assertEqual(status, 200, asset_path)
            with open(os.path.join(ROOT, asset_path.lstrip("/")), "rb") as handle:
                on_disk = handle.read()
            self.assertEqual(served, on_disk, asset_path)
            self.assertEqual(hashlib.sha256(served).hexdigest()[:12], key, asset_path)


class ConditionalRequestTests(_HandlerFixture):
    """If-None-Match semantics on the dynamic shell and on a static asset."""

    def test_shell_strong_validator_matches(self):
        etag = self.request("/")[2]["ETag"]
        status, body, headers = self.request("/", {"If-None-Match": etag})
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
        self.assertEqual(headers.get("ETag"), etag)

    def test_shell_weak_validator_matches(self):
        etag = self.request("/")[2]["ETag"]
        status, body, _ = self.request("/", {"If-None-Match": "W/" + etag})
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")

    def test_shell_multiple_validators_match(self):
        etag = self.request("/")[2]["ETag"]
        status, _, _ = self.request("/", {"If-None-Match": '"other-etag", W/%s' % etag})
        self.assertEqual(status, 304)

    def test_shell_wildcard_matches(self):
        self.assertEqual(self.request("/", {"If-None-Match": "*"})[0], 304)

    def test_shell_non_matching_validator_returns_full_body(self):
        status, body, headers = self.request("/", {"If-None-Match": '"stale-etag"'})
        self.assertEqual(status, 200)
        self.assertGreater(len(body), 0)
        self.assertEqual(len(body), int(headers["Content-Length"]))

    def test_static_asset_strong_validator_matches(self):
        etag = self.request("/app_core.js")[2]["ETag"]
        status, body, _ = self.request("/app_core.js", {"If-None-Match": etag})
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")

    def test_static_asset_weak_validator_matches(self):
        etag = self.request("/app_core.js")[2]["ETag"]
        self.assertEqual(self.request("/app_core.js", {"If-None-Match": "W/" + etag})[0], 304)

    def test_static_asset_wildcard_matches(self):
        self.assertEqual(self.request("/app_core.js", {"If-None-Match": "*"})[0], 304)

    def test_static_asset_non_matching_validator_serves_body(self):
        status, body, _ = self.request("/app_core.js", {"If-None-Match": '"stale-etag"'})
        self.assertEqual(status, 200)
        with open(os.path.join(ROOT, "app_core.js"), "rb") as handle:
            self.assertEqual(body, handle.read())


class ShellFallbackTests(_HandlerFixture):
    """A shell that cannot be rendered must fail observably, never serve stale keys."""

    def test_untransformed_shell_is_never_served(self):
        with patch.object(server.release_identity, "render_index_html", side_effect=ValueError("boom")):
            with patch("builtins.print") as printed:
                status, body, headers = self.request("/")
        self.assertEqual(status, 503)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertEqual(headers.get("Retry-After"), "5")
        self.assertEqual(len(body), int(headers["Content-Length"]))
        self.assertNotIn(b"?v=3.4.1", body)
        self.assertNotIn(b'name="build-commit"', body)
        self.assertTrue(printed.called, "the failure must be observable")
        logged = " ".join(str(arg) for call in printed.call_args_list for arg in call.args)
        self.assertIn("shell_render_failed", logged)

    def test_shell_recovers_after_a_failure(self):
        with patch.object(server.release_identity, "render_index_html", side_effect=ValueError("boom")):
            self.assertEqual(self.request("/")[0], 503)
        status, body, _ = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn(b'name="build-commit"', body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
