#!/usr/bin/env python3
"""Regression test: trusted proxy-aware client IP on auth endpoints and capture rate limit."""

import json
import os
import secrets
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from unittest import mock

os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("DATABASE_URL", "")

import server


class AuthProxyIpAndCaptureRlTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self._orig_db = server.DB_FILE
        self._orig_db_url = server.DATABASE_URL
        self._orig_buckets = dict(server.rate_limiter.buckets)
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(self.tmpdir.name, "test_auth_proxy_ip.db")
        server.rate_limiter.buckets.clear()
        server.init_db()
        self.httpd = server.KandidThreadingServer(("127.0.0.1", 0), server.KandidHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        server.rate_limiter.buckets.clear()
        server.rate_limiter.buckets.update(self._orig_buckets)
        server.DB_FILE = self._orig_db
        server.DATABASE_URL = self._orig_db_url
        self.tmpdir.cleanup()

    def _post(self, path, payload, headers=None):
        hdrs = {"Content-Type": "application/json"}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers=hdrs,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            body = json.loads(err.read().decode("utf-8"))
            code = err.code
            err.close()
            return code, body

    def test_auth_routes_use_trusted_proxy_helper(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py")
        with open(path, "r", encoding="utf-8") as f:
            src = f.read()
        for route in (
            'if path == "/api/auth/send-otp":',
            'if path == "/api/auth/forgot-password":',
            'if path == "/api/auth/login" or path == "/api/login":',
            'if path == "/api/auth/verify-reset-otp":',
            'if path == "/api/auth/reset-password":',
        ):
            idx = src.index(route)
            snippet = src[idx:idx + 400]
            self.assertIn("_client_ip_for_rate_limit(self)", snippet, f"missing helper in {route}")
            self.assertNotIn("self.client_address[0]", snippet, f"raw peer IP left in {route}")

    def test_login_separates_buckets_when_proxy_is_trusted(self):
        with mock.patch.object(server, "_request_came_through_trusted_proxy", return_value=True):
            # Exhaust client A's 10/60s login bucket
            for _ in range(10):
                status, _ = self._post(
                    "/api/auth/login",
                    {"identifier": "nobody_a", "password": "wrongpassword"},
                    headers={"X-Forwarded-For": "203.0.113.10"},
                )
                self.assertNotEqual(status, 429)
            status_a, _ = self._post(
                "/api/auth/login",
                {"identifier": "nobody_a", "password": "wrongpassword"},
                headers={"X-Forwarded-For": "203.0.113.10"},
            )
            self.assertEqual(status_a, 429)
            # Client B behind the same trusted proxy is NOT blocked
            status_b, _ = self._post(
                "/api/auth/login",
                {"identifier": "nobody_b", "password": "wrongpassword"},
                headers={"X-Forwarded-For": "203.0.113.11"},
            )
            self.assertNotEqual(status_b, 429)

    def test_login_ignores_spoofed_xff_when_proxy_untrusted(self):
        with mock.patch.object(server, "_request_came_through_trusted_proxy", return_value=False):
            for i in range(10):
                status, _ = self._post(
                    "/api/auth/login",
                    {"identifier": f"nobody_{i}", "password": "wrongpassword"},
                    headers={"X-Forwarded-For": f"198.51.100.{i + 1}"},
                )
                self.assertNotEqual(status, 429)
            status_11, _ = self._post(
                "/api/auth/login",
                {"identifier": "nobody_11", "password": "wrongpassword"},
                headers={"X-Forwarded-For": "198.51.100.99"},
            )
            self.assertEqual(status_11, 429)

    def test_moments_capture_rate_limited_after_15_per_minute(self):
        uid = "u_cap_rl"
        token = secrets.token_urlsafe(32)
        expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        conn = server.get_db()
        conn.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, is_onboarded, email_verified) VALUES (?, ?, ?, ?, ?, ?, 1, 1)",
            (uid, "caprl@example.com", "caprl", "Cap RL", "h", "s"),
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
            ("sess_cap_rl", uid, token, expires),
        )
        conn.commit()
        conn.close()

        auth_hdr = {"Authorization": f"Bearer {token}"}
        # Use invalid community_id type so we hit 400 fast after passing the rate limiter
        for _ in range(15):
            status, _ = self._post("/api/moments/capture", {"community_id": 123}, headers=auth_hdr)
            self.assertEqual(status, 400)
        status_16, body_16 = self._post("/api/moments/capture", {"community_id": 123}, headers=auth_hdr)
        self.assertEqual(status_16, 429)
        self.assertEqual(body_16.get("code"), "RATE_LIMITED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
