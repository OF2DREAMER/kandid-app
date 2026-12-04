#!/usr/bin/env python3
"""Tests for scripts/verify_deploy.py against a local fixture repo and server.

No production access is required or attempted: the fixture serves controlled
bytes and a throwaway Git repository supplies the expected blobs.
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

ROOT = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(ROOT, "scripts", "verify_deploy.py")

import release_identity as release  # noqa: E402


def _load_script():
    spec = importlib.util.spec_from_file_location("verify_deploy_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


verify_deploy = _load_script()

SHELL_TEMPLATE = """<!DOCTYPE html>
<html>
<head>
  <title>Fixture</title>
  <link rel="stylesheet" href="/style.css?v=3.3.3">
</head>
<body>
  <script src="/app_core.js?v=3.4.1" defer></script>
</body>
</html>
"""


class FixtureState:
    served = {}
    health_commit = ""
    forbidden_status = 403
    redirect_status = 301


class FixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        return

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/health":
            payload = {"status": "ok", "version": "v5.2.2", "commit": FixtureState.health_commit}
            return self._send(200, json.dumps(payload).encode("utf-8"), "application/json")
        if path == "/index.html":
            return self._send(FixtureState.redirect_status, b"", "text/html", {"Location": "/"})
        if path == "/requirements.txt":
            return self._send(FixtureState.forbidden_status, b"", "text/plain")
        body = FixtureState.served.get(path)
        if body is None:
            return self._send(404, b"not found", "text/plain")
        return self._send(200, body, "text/html" if path == "/" else "application/octet-stream")

    def _send(self, status, body, content_type, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)


class VerifyDeployScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.repo = os.path.join(cls.tmp.name, "repo")
        os.makedirs(cls.repo)
        cls.blobs = {}
        for entry in verify_deploy.MANIFEST + verify_deploy.ACCESS_CONTROL:
            if entry.blob_path in cls.blobs:
                continue
            if entry.blob_path == "index.html":
                content = SHELL_TEMPLATE.encode("utf-8")
            else:
                content = ("/* fixture %s */\n" % entry.blob_path).encode("utf-8")
            cls.blobs[entry.blob_path] = content
            with open(os.path.join(cls.repo, entry.blob_path), "wb") as handle:
                handle.write(content)
        git = ["git", "-c", "user.email=fixture@example.com", "-c", "user.name=Fixture"]
        subprocess.run(["git", "init", "-q"], cwd=cls.repo, check=True)
        subprocess.run(git + ["add", "-A"], cwd=cls.repo, check=True)
        subprocess.run(git + ["commit", "-q", "-m", "fixture"], cwd=cls.repo, check=True)
        cls.commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=cls.repo, text=True
        ).strip()

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.httpd.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=5)
        cls.tmp.cleanup()

    def setUp(self):
        FixtureState.health_commit = self.commit
        FixtureState.forbidden_status = 403
        FixtureState.redirect_status = 301
        FixtureState.served = {
            entry.url_path: self.blobs[entry.blob_path] for entry in verify_deploy.MANIFEST
        }
        FixtureState.served["/"] = release.render_index_html(
            SHELL_TEMPLATE, self.repo, commit=self.commit
        ).encode("utf-8")

    def run_script(self, *args):
        return subprocess.run(
            [sys.executable, SCRIPT, *args, "--base-url", self.base, "--repo", self.repo],
            capture_output=True,
            text=True,
        )

    def test_matching_deployment_passes(self):
        result = self.run_script(self.commit)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASSED", result.stdout)

    def test_changed_asset_fails_with_the_asset_named(self):
        FixtureState.served["/app_core.js"] = b"/* tampered */\n"
        result = self.run_script(self.commit)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("/app_core.js", result.stdout)
        self.assertIn("content differs", result.stdout)

    def test_build_identity_mismatch_fails(self):
        FixtureState.health_commit = "b" * 40
        result = self.run_script(self.commit)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("/health commit", result.stdout)

    def test_missing_asset_is_a_failure_not_a_skip(self):
        del FixtureState.served["/style.css"]
        result = self.run_script(self.commit)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("/style.css", result.stdout)
        self.assertIn("404", result.stdout)

    def test_missing_build_meta_fails(self):
        FixtureState.served["/"] = SHELL_TEMPLATE.encode("utf-8")
        result = self.run_script(self.commit)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("build meta", result.stdout)

    def test_stale_cache_key_is_reported(self):
        rendered = release.render_index_html(SHELL_TEMPLATE, self.repo, commit=self.commit)
        stale = re.sub(r"/app_core\.js\?v=[0-9a-f]{12}", "/app_core.js?v=3.4.1", rendered)
        FixtureState.served["/"] = stale.encode("utf-8")
        result = self.run_script(self.commit)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("stale cache key", result.stdout)

    def test_open_forbidden_path_fails(self):
        FixtureState.forbidden_status = 200
        result = self.run_script(self.commit)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("/requirements.txt", result.stdout)

    def test_abbreviated_sha_is_a_usage_error(self):
        result = self.run_script(self.commit[:7])
        self.assertEqual(result.returncode, 2)
        self.assertIn("40-character", result.stderr)

    def test_unknown_commit_is_a_usage_error(self):
        result = self.run_script("b" * 40)
        self.assertEqual(result.returncode, 2)
        self.assertIn("not found", result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
