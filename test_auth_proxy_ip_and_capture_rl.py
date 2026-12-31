#!/usr/bin/env python3
"""Regression tests: Render public-ingress client IP provenance, admin login identity, and capture rate limiting."""

import ast
import json
import os
import secrets
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.client import HTTPMessage
from unittest import mock

os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("DATABASE_URL", "")

import server


class _FakeHandler:
    def __init__(self, peer_ip, header_pairs=None):
        self.client_address = (peer_ip, 54321)
        msg = HTTPMessage()
        for k, v in (header_pairs or []):
            msg.add_header(k, v)
        self.headers = msg


def _env_with_ingress_mode(mode=None, trusted_cidrs=None):
    env = {
        k: v for k, v in os.environ.items()
        if k not in ("KANDID_PUBLIC_INGRESS_MODE", "KANDID_TRUSTED_PROXY_CIDRS")
    }
    if mode is not None:
        env["KANDID_PUBLIC_INGRESS_MODE"] = mode
    if trusted_cidrs is not None:
        env["KANDID_TRUSTED_PROXY_CIDRS"] = trusted_cidrs
    return mock.patch.dict(os.environ, env, clear=True)


class PublicIngressClientIpUnitTest(unittest.TestCase):
    def test_mode_disabled_falls_back_to_socket_peer(self):
        h = _FakeHandler(
            "198.51.100.7",
            [("X-Forwarded-For", "203.0.113.1"), ("CF-Connecting-IP", "203.0.113.2")],
        )
        with _env_with_ingress_mode(None):
            self.assertEqual(server._client_ip_for_rate_limit(h), "198.51.100.7")

    def test_unknown_and_paid_modes_never_trust_cf_connecting_ip(self):
        h = _FakeHandler(
            "198.51.100.8",
            [("X-Forwarded-For", "203.0.113.1"), ("CF-Connecting-IP", "203.0.113.2")],
        )
        for mode in ("", "off", "render_paid", "unknown", "render_free_public_preview"):
            with self.subTest(mode=mode), _env_with_ingress_mode(mode):
                self.assertEqual(server._client_ip_for_rate_limit(h), "198.51.100.8")

    def test_render_free_public_ingress_uses_valid_ipv4_cf_connecting_ip(self):
        h = _FakeHandler(
            "10.1.2.3",
            [("X-Forwarded-For", "203.0.113.25"), ("CF-Connecting-IP", "203.0.113.2")],
        )
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
            self.assertEqual(server._client_ip_for_rate_limit(h), "203.0.113.2")

    def test_render_free_public_ingress_uses_stripped_valid_ipv6_cf_connecting_ip(self):
        h = _FakeHandler(
            "10.1.2.3",
            [("CF-Connecting-IP", "  2001:0DB8:0000:0000:0000:0000:0000:0001  ")],
        )
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
            self.assertEqual(server._client_ip_for_rate_limit(h), "2001:db8::1")

    def test_missing_header_falls_back_to_socket_peer(self):
        h = _FakeHandler("10.1.2.3", [("X-Forwarded-For", "203.0.113.9")])
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
            self.assertEqual(server._client_ip_for_rate_limit(h), "10.1.2.3")

    def test_invalid_header_falls_back_to_socket_peer(self):
        bad_values = (
            "",
            "   ",
            "not-an-ip",
            "999.1.1.1",
            "203.0.113.1:80",
            "203.0.113.1/32",
            "203.0.113.1, 203.0.113.2",
            "203.0.113.1,",
            ",203.0.113.1",
        )
        for bad in bad_values:
            h = _FakeHandler("10.1.2.3", [("CF-Connecting-IP", bad)])
            with self.subTest(value=bad), _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
                self.assertEqual(server._client_ip_for_rate_limit(h), "10.1.2.3")

    def test_comma_separated_header_is_rejected(self):
        h = _FakeHandler(
            "10.1.2.3",
            [("CF-Connecting-IP", "203.0.113.1, 203.0.113.2")],
        )
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
            self.assertEqual(server._client_ip_for_rate_limit(h), "10.1.2.3")

    def test_multiple_header_lines_are_rejected(self):
        h = _FakeHandler(
            "10.1.2.3",
            [("CF-Connecting-IP", "203.0.113.1"), ("CF-Connecting-IP", "203.0.113.2")],
        )
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
            self.assertEqual(server._client_ip_for_rate_limit(h), "10.1.2.3")

    def test_xff_is_ignored_even_when_present(self):
        h_with_cf = _FakeHandler(
            "10.1.2.3",
            [("X-Forwarded-For", "203.0.113.25"), ("CF-Connecting-IP", "203.0.113.2")],
        )
        h_only_xff = _FakeHandler("10.1.2.4", [("X-Forwarded-For", "203.0.113.25")])
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
            self.assertEqual(server._client_ip_for_rate_limit(h_with_cf), "203.0.113.2")
            self.assertEqual(server._client_ip_for_rate_limit(h_only_xff), "10.1.2.4")
        with _env_with_ingress_mode(None):
            self.assertEqual(server._client_ip_for_rate_limit(h_with_cf), "10.1.2.3")

    def test_trusted_proxy_cidrs_not_required_for_public_ingress(self):
        h = _FakeHandler("10.1.2.3", [("CF-Connecting-IP", "203.0.113.2")])
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE, trusted_cidrs=None):
            self.assertEqual(server._client_ip_for_rate_limit(h), "203.0.113.2")

    def test_geo_headers_stay_fail_closed_until_proxy_is_separately_verified(self):
        h = _FakeHandler(
            "10.1.2.3",
            [("CF-Connecting-IP", "203.0.113.2"), ("CF-IPCity", "SpoofedCity"), ("CF-Region", "SpoofedRegion")],
        )
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
            self.assertEqual(server._client_ip_for_rate_limit(h), "203.0.113.2")
            self.assertFalse(server._request_came_through_trusted_proxy(h))
            self.assertEqual(server._verified_viewer_city(h.headers, h), "")

        trusted = _FakeHandler("127.0.0.1", [("CF-IPCity", "Bengaluru")])
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE, trusted_cidrs="127.0.0.1/32"):
            self.assertEqual(server._verified_viewer_city(trusted.headers, trusted), "Bengaluru")


class AuthProxyIpAndCaptureRlTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self._orig_db = server.DB_FILE
        self._orig_db_url = server.DATABASE_URL
        self._rl_patch = mock.patch.object(server, "rate_limiter", server.RateLimiter())
        self._admin_rl_patch = mock.patch.object(server, "_admin_login_rate_limiter", server.RateLimiter())
        self._rl_patch.start()
        self._admin_rl_patch.start()
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(self.tmpdir.name, "test_auth_proxy_ip.db")
        server.init_db()
        self.httpd = server.KandidThreadingServer(("127.0.0.1", 0), server.KandidHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        self._admin_rl_patch.stop()
        self._rl_patch.stop()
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

    def _insert_user(self, uid, email, handle, password="password123", role="student"):
        pw, salt = server.hash_password(password)
        conn = server.get_db()
        conn.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, role, campus, is_onboarded, email_verified) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'Real Campus', 1, 1)",
            (uid, email, handle, handle.title(), pw, salt, role),
        )
        conn.commit()
        conn.close()

    def _insert_session(self, uid, token):
        expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        conn = server.get_db()
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
            ("sess_" + uid + "_" + secrets.token_hex(3), uid, token, expires),
        )
        conn.commit()
        conn.close()

    def _query_one(self, sql, params=()):
        conn = server.get_db()
        try:
            return conn.execute(sql, params).fetchone()
        finally:
            conn.close()

    def _latest_session_ip(self, user_id):
        row = self._query_one(
            "SELECT ip_address FROM sessions WHERE user_id = ? ORDER BY created_at DESC LIMIT 1",
            (user_id,),
        )
        self.assertIsNotNone(row)
        return row[0]

    def _latest_email_otp_ip(self, email):
        row = self._query_one(
            "SELECT ip_address FROM email_otps WHERE email = ? ORDER BY created_at DESC LIMIT 1",
            (email,),
        )
        self.assertIsNotNone(row)
        return row[0]

    def _latest_admin_audit_ip(self, admin_id, action):
        row = self._query_one(
            "SELECT ip_address FROM admin_audit_log WHERE admin_id = ? AND action = ? ORDER BY created_at DESC LIMIT 1",
            (admin_id, action),
        )
        self.assertIsNotNone(row)
        return row[0]

    def _latest_admin_session_ip(self, admin_id):
        row = self._query_one(
            "SELECT ip_address FROM admin_sessions WHERE admin_id = ? ORDER BY created_at DESC LIMIT 1",
            (admin_id,),
        )
        self.assertIsNotNone(row)
        return row[0]

    def _seed_otp(self, email, code="123456"):
        otp_hash, salt = server.hash_otp_code(code)
        expires = (datetime.now() + timedelta(minutes=10)).isoformat()
        created = datetime.now().isoformat()
        conn = server.get_db()
        conn.execute(
            "INSERT INTO email_otps (id, email, otp_hash, salt, attempts, max_attempts, expires_at, is_used, ip_address, created_at) "
            "VALUES (?, ?, ?, ?, 0, 5, ?, 0, '', ?)",
            ("otp_" + secrets.token_hex(6), email, otp_hash, salt, expires, created),
        )
        conn.commit()
        conn.close()

    def _seed_reset_token(self, email, raw_token):
        expires = (datetime.now() + timedelta(minutes=10)).isoformat()
        created = datetime.now().isoformat()
        conn = server.get_db()
        conn.execute(
            "INSERT INTO password_resets (id, email, token, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
            ("pr_" + secrets.token_hex(6), email, server.hash_reset_token(raw_token), expires, created),
        )
        conn.commit()
        conn.close()

    def _seed_onboarding_session(self, sid, email, handle, provider_subject):
        expires = (datetime.now() + timedelta(hours=1)).isoformat()
        conn = server.get_db()
        conn.execute(
            "INSERT INTO onboarding_sessions (id, provider, provider_subject, email, google_name, google_avatar, step, chosen_handle, expires_at) "
            "VALUES (?, 'google', ?, ?, ?, '', 3, ?, ?)",
            (sid, provider_subject, email, handle.title(), handle, expires),
        )
        conn.commit()
        conn.close()

    def _raw_post(self, path, payload, raw_headers):
        body = json.dumps(payload).encode("utf-8")
        head = (
            f"POST {path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{self.port}\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n"
        ).encode("ascii")
        chunks = []
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.sendall(head + raw_headers + b"\r\n" + body)
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            while True:
                chunk = sock.recv(8192)
                if not chunk:
                    break
                chunks.append(chunk)
        raw = b"".join(chunks)
        header_part, _, body_part = raw.partition(b"\r\n\r\n")
        try:
            status = int(header_part.splitlines()[0].split()[1])
        except Exception:
            status = 0
        try:
            parsed = json.loads(body_part.decode("utf-8"))
        except Exception:
            parsed = body_part.decode("utf-8", "replace")
        return status, parsed

    def test_auth_and_admin_login_routes_use_client_ip_helper(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py")
        with open(path, "r", encoding="utf-8") as f:
            src = f.read()
        for route in (
            'if path == "/api/admin/auth/login":',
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
            self.assertNotIn('self.headers.get("X-Forwarded-For"', snippet, f"raw XFF left in {route}")

    def test_login_rate_limit_rotating_xff_stays_in_cf_connecting_ip_bucket(self):
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
            for i in range(10):
                status, _ = self._post(
                    "/api/auth/login",
                    {"identifier": "nobody_rot", "password": "wrongpassword"},
                    headers={
                        "CF-Connecting-IP": "198.51.100.1",
                        "X-Forwarded-For": f"203.0.113.{i + 1}",
                    },
                )
                self.assertNotEqual(status, 429)
            status_11, _ = self._post(
                "/api/auth/login",
                {"identifier": "nobody_rot", "password": "wrongpassword"},
                headers={
                    "CF-Connecting-IP": "198.51.100.1",
                    "X-Forwarded-For": "203.0.113.99",
                },
            )
            self.assertEqual(status_11, 429)

    def test_login_rate_limit_distinct_cf_connecting_ips_get_separate_buckets(self):
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
            for _ in range(10):
                status, _ = self._post(
                    "/api/auth/login",
                    {"identifier": "nobody_a", "password": "wrongpassword"},
                    headers={"CF-Connecting-IP": "198.51.100.10", "X-Forwarded-For": "203.0.113.10"},
                )
                self.assertNotEqual(status, 429)
            status_a, _ = self._post(
                "/api/auth/login",
                {"identifier": "nobody_a", "password": "wrongpassword"},
                headers={"CF-Connecting-IP": "198.51.100.10", "X-Forwarded-For": "203.0.113.11"},
            )
            self.assertEqual(status_a, 429)
            status_b, _ = self._post(
                "/api/auth/login",
                {"identifier": "nobody_b", "password": "wrongpassword"},
                headers={"CF-Connecting-IP": "198.51.100.11", "X-Forwarded-For": "203.0.113.11"},
            )
            self.assertNotEqual(status_b, 429)

    def test_login_mode_disabled_uses_socket_peer_for_all_clients(self):
        with _env_with_ingress_mode(None):
            for i in range(10):
                status, _ = self._post(
                    "/api/auth/login",
                    {"identifier": "nobody_peer", "password": "wrongpassword"},
                    headers={"CF-Connecting-IP": f"198.51.100.{i + 1}", "X-Forwarded-For": f"203.0.113.{i + 1}"},
                )
                self.assertNotEqual(status, 429)
            status_11, _ = self._post(
                "/api/auth/login",
                {"identifier": "nobody_peer", "password": "wrongpassword"},
                headers={"CF-Connecting-IP": "198.51.100.99", "X-Forwarded-For": "203.0.113.99"},
            )
            self.assertEqual(status_11, 429)

    def test_admin_login_rate_limit_uses_cf_connecting_ip_and_ignores_rotating_xff(self):
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
            for i in range(5):
                status, _ = self._post(
                    "/api/admin/auth/login",
                    {"email": "admin@example.com", "password": "wrongpassword"},
                    headers={"CF-Connecting-IP": "203.0.113.20", "X-Forwarded-For": f"198.51.100.{i + 1}"},
                )
                self.assertNotEqual(status, 429)
            status_6, _ = self._post(
                "/api/admin/auth/login",
                {"email": "admin@example.com", "password": "wrongpassword"},
                headers={"CF-Connecting-IP": "203.0.113.20", "X-Forwarded-For": "198.51.100.99"},
            )
            self.assertEqual(status_6, 429)
            status_other, _ = self._post(
                "/api/admin/auth/login",
                {"email": "admin@example.com", "password": "wrongpassword"},
                headers={"CF-Connecting-IP": "203.0.113.21", "X-Forwarded-For": "198.51.100.99"},
            )
            self.assertNotEqual(status_other, 429)

    def test_admin_login_mode_disabled_uses_socket_peer_and_ignores_xff(self):
        with _env_with_ingress_mode(None):
            for i in range(5):
                status, _ = self._post(
                    "/api/admin/auth/login",
                    {"email": "admin@example.com", "password": "wrongpassword"},
                    headers={"X-Forwarded-For": f"198.51.100.{i + 1}", "CF-Connecting-IP": f"203.0.113.{i + 1}"},
                )
                self.assertNotEqual(status, 429)
            status_6, _ = self._post(
                "/api/admin/auth/login",
                {"email": "admin@example.com", "password": "wrongpassword"},
                headers={"X-Forwarded-For": "198.51.100.99", "CF-Connecting-IP": "203.0.113.99"},
            )
            self.assertEqual(status_6, 429)

    def test_login_session_stores_cf_connecting_ip_and_ignores_xff(self):
        uid = "u_sess_cf_ip"
        self._insert_user(uid, "sesscf@example.com", "sesscf", "password123")
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
            status, body = self._post(
                "/api/auth/login",
                {"identifier": "sesscf@example.com", "password": "password123"},
                headers={"CF-Connecting-IP": "203.0.113.60", "X-Forwarded-For": "198.51.100.77"},
            )
        self.assertEqual(status, 200, body)
        conn = server.get_db()
        row = conn.execute(
            "SELECT ip_address FROM sessions WHERE user_id = ? ORDER BY created_at DESC LIMIT 1",
            (uid,),
        ).fetchone()
        conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "203.0.113.60")

    def test_send_otp_stores_cf_connecting_ip_and_ignores_xff(self):
        email = "otpcf@example.com"
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE), mock.patch(
            "server.send_email_resend",
            return_value={"success": True, "id": "msg_1", "status_code": 200, "delivery_status": "accepted"},
        ):
            status, body = self._post(
                "/api/auth/send-otp",
                {"email": email},
                headers={"CF-Connecting-IP": "203.0.113.61", "X-Forwarded-For": "198.51.100.88"},
            )
        self.assertEqual(status, 200, body)
        conn = server.get_db()
        row = conn.execute(
            "SELECT ip_address FROM email_otps WHERE email = ? ORDER BY created_at DESC LIMIT 1",
            (email,),
        ).fetchone()
        conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "203.0.113.61")

    def test_raw_http_boundary_cf_connecting_ip_header_forms(self):
        cases = (
            ("valid_ipv4", b"CF-Connecting-IP: 203.0.113.80\r\n", "203.0.113.80", False),
            ("valid_ipv6", b"CF-Connecting-IP: 2001:0DB8:0:0:0:0:0:1\r\n", "2001:db8::1", False),
            ("missing", b"", "127.0.0.1", False),
            ("empty", b"CF-Connecting-IP:\r\n", "127.0.0.1", False),
            ("invalid_ip", b"CF-Connecting-IP: not-an-ip\r\n", "127.0.0.1", False),
            ("comma_separated", b"CF-Connecting-IP: 203.0.113.81, 203.0.113.82\r\n", "127.0.0.1", False),
            (
                "duplicate_mixed_case",
                b"CF-Connecting-IP: 203.0.113.83\r\ncf-connecting-ip: 203.0.113.84\r\n",
                "127.0.0.1",
                False,
            ),
            # Obsolete line folding and malformed header syntax may be rejected
            # by the HTTP parser before KandidHandler runs, depending on Python.
            # When the parser accepts the request, the application must still
            # reject ambiguity and fall back to the socket peer.
            (
                "folded_header",
                b"CF-Connecting-IP: 203.0.113.85\r\n CF-Connecting-IP: 203.0.113.86\r\n",
                "127.0.0.1",
                True,
            ),
            (
                "space_before_colon",
                b"CF-Connecting-IP : 203.0.113.87\r\n",
                "127.0.0.1",
                True,
            ),
            (
                "missing_colon",
                b"CF-Connecting-IP 203.0.113.88\r\n",
                "127.0.0.1",
                True,
            ),
        )
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
            for name, raw_headers, expected_ip, allow_parser_reject in cases:
                with self.subTest(name=name):
                    server.rate_limiter.buckets.clear()
                    status, body = self._raw_post(
                        "/api/auth/login",
                        {"identifier": "nobody_raw", "password": "wrongpassword"},
                        raw_headers,
                    )
                    if allow_parser_reject and status >= 400 and not isinstance(body, dict):
                        # Parser rejected the request before the app ran.
                        self.assertEqual(server.rate_limiter.buckets, {})
                        continue
                    self.assertEqual(status, 404, body)
                    # This assertion fails if production switches from get_all()
                    # to a single-value lookup: duplicate lines would then trust
                    # the first CF address instead of falling back to the peer.
                    self.assertEqual(set(server.rate_limiter.buckets), {f"login:{expected_ip}"})

    def test_forgot_password_otp_stores_cf_connecting_ip_and_ignores_xff(self):
        uid = "u_forgot_cf"
        email = "forgotcf@example.com"
        self._insert_user(uid, email, "forgotcf", "password123")
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE), mock.patch(
            "server.send_email_resend",
            return_value={"success": True, "id": "msg_fp_cf", "status_code": 200, "delivery_status": "accepted"},
        ):
            status, body = self._post(
                "/api/auth/forgot-password",
                {"identifier": email},
                headers={"CF-Connecting-IP": "203.0.113.90", "X-Forwarded-For": "198.51.100.90"},
            )
            server.drain_otp_dispatch_queue()
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("success"))
        self.assertEqual(self._latest_email_otp_ip(email), "203.0.113.90")

    def test_forgot_password_otp_mode_disabled_uses_socket_peer(self):
        uid = "u_forgot_peer"
        email = "forgotpeer@example.com"
        self._insert_user(uid, email, "forgotpeer", "password123")
        with _env_with_ingress_mode(None), mock.patch(
            "server.send_email_resend",
            return_value={"success": True, "id": "msg_fp_peer", "status_code": 200, "delivery_status": "accepted"},
        ):
            status, body = self._post(
                "/api/auth/forgot-password",
                {"identifier": email},
                headers={"CF-Connecting-IP": "203.0.113.91", "X-Forwarded-For": "198.51.100.91"},
            )
            server.drain_otp_dispatch_queue()
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("success"))
        self.assertEqual(self._latest_email_otp_ip(email), "127.0.0.1")

    def test_verify_reset_otp_rate_limit_uses_cf_connecting_ip(self):
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
            for i in range(15):
                status, body = self._post(
                    "/api/auth/verify-reset-otp",
                    {"identifier": "nobody_vr", "otp": "000000"},
                    headers={
                        "CF-Connecting-IP": "203.0.113.92",
                        "X-Forwarded-For": f"198.51.100.{i + 1}",
                    },
                )
                self.assertEqual(status, 400, body)
            status_16, body_16 = self._post(
                "/api/auth/verify-reset-otp",
                {"identifier": "nobody_vr", "otp": "000000"},
                headers={"CF-Connecting-IP": "203.0.113.92", "X-Forwarded-For": "198.51.100.99"},
            )
            self.assertEqual(status_16, 429, body_16)
            self.assertEqual(body_16.get("error_code"), "KANDID_RATE_LIMITED")
            status_other, body_other = self._post(
                "/api/auth/verify-reset-otp",
                {"identifier": "nobody_vr", "otp": "000000"},
                headers={"CF-Connecting-IP": "203.0.113.93", "X-Forwarded-For": "198.51.100.99"},
            )
            self.assertEqual(status_other, 400, body_other)

    def test_verify_reset_otp_rate_limit_mode_disabled_uses_socket_peer(self):
        with _env_with_ingress_mode(None):
            for i in range(15):
                status, body = self._post(
                    "/api/auth/verify-reset-otp",
                    {"identifier": "nobody_vr", "otp": "000000"},
                    headers={
                        "CF-Connecting-IP": f"203.0.113.{i + 1}",
                        "X-Forwarded-For": f"198.51.100.{i + 1}",
                    },
                )
                self.assertEqual(status, 400, body)
            status_16, body_16 = self._post(
                "/api/auth/verify-reset-otp",
                {"identifier": "nobody_vr", "otp": "000000"},
                headers={"CF-Connecting-IP": "203.0.113.99", "X-Forwarded-For": "198.51.100.99"},
            )
            self.assertEqual(status_16, 429, body_16)
            self.assertEqual(body_16.get("error_code"), "KANDID_RATE_LIMITED")

    def test_google_login_session_stores_cf_connecting_ip_and_ignores_xff(self):
        uid = "u_google_cf"
        email = "googlecf@example.com"
        self._insert_user(uid, email, "googlecf", "password123")
        conn = server.get_db()
        conn.execute(
            "INSERT INTO auth_identities (id, user_id, provider, provider_subject, email) VALUES (?, ?, 'google', ?, ?)",
            ("auth_gid_cf", uid, "gid_cf", email),
        )
        conn.commit()
        conn.close()
        claims = {"sub": "gid_cf", "email": email, "name": "Google CF", "picture": ""}
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE), mock.patch(
            "server.verify_google_id_token", return_value=claims
        ):
            status, body = self._post(
                "/api/auth/google",
                {"id_token": "test-google-token"},
                headers={"CF-Connecting-IP": "203.0.113.94", "X-Forwarded-For": "198.51.100.94"},
            )
        self.assertEqual(status, 200, body)
        self.assertEqual(body.get("status"), "ACTIVE_USER")
        self.assertEqual(self._latest_session_ip(uid), "203.0.113.94")

    def test_google_login_session_mode_disabled_uses_socket_peer(self):
        uid = "u_google_peer"
        email = "googlepeer@example.com"
        self._insert_user(uid, email, "googlepeer", "password123")
        conn = server.get_db()
        conn.execute(
            "INSERT INTO auth_identities (id, user_id, provider, provider_subject, email) VALUES (?, ?, 'google', ?, ?)",
            ("auth_gid_peer", uid, "gid_peer", email),
        )
        conn.commit()
        conn.close()
        claims = {"sub": "gid_peer", "email": email, "name": "Google Peer", "picture": ""}
        with _env_with_ingress_mode(None), mock.patch("server.verify_google_id_token", return_value=claims):
            status, body = self._post(
                "/api/auth/google",
                {"id_token": "test-google-token"},
                headers={"CF-Connecting-IP": "203.0.113.95", "X-Forwarded-For": "198.51.100.95"},
            )
        self.assertEqual(status, 200, body)
        self.assertEqual(body.get("status"), "ACTIVE_USER")
        self.assertEqual(self._latest_session_ip(uid), "127.0.0.1")

    def test_onboarding_complete_session_stores_cf_connecting_ip_and_ignores_xff(self):
        email = "onboardcf@example.com"
        handle = "onboardcf"
        self._seed_onboarding_session("onb_cf", email, handle, "gid_onb_cf")
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
            status, body = self._post(
                "/api/onboarding/complete",
                {
                    "session_id": "onb_cf",
                    "campus_id": "camp_2",
                    "campus_name": "North City University",
                    "city": "New Delhi",
                },
                headers={"CF-Connecting-IP": "203.0.113.96", "X-Forwarded-For": "198.51.100.96"},
            )
        self.assertEqual(status, 200, body)
        row = self._query_one("SELECT id FROM users WHERE LOWER(email) = ?", (email,))
        self.assertIsNotNone(row)
        self.assertEqual(self._latest_session_ip(row[0]), "203.0.113.96")

    def test_onboarding_complete_session_mode_disabled_uses_socket_peer(self):
        email = "onboardpeer@example.com"
        handle = "onboardpeer"
        self._seed_onboarding_session("onb_peer", email, handle, "gid_onb_peer")
        with _env_with_ingress_mode(None):
            status, body = self._post(
                "/api/onboarding/complete",
                {
                    "session_id": "onb_peer",
                    "campus_id": "camp_2",
                    "campus_name": "North City University",
                    "city": "New Delhi",
                },
                headers={"CF-Connecting-IP": "203.0.113.97", "X-Forwarded-For": "198.51.100.97"},
            )
        self.assertEqual(status, 200, body)
        row = self._query_one("SELECT id FROM users WHERE LOWER(email) = ?", (email,))
        self.assertIsNotNone(row)
        self.assertEqual(self._latest_session_ip(row[0]), "127.0.0.1")

    def test_verify_otp_session_stores_cf_connecting_ip_and_ignores_xff(self):
        uid = "u_verifyotp_cf"
        email = "verifyotpcf@example.com"
        self._insert_user(uid, email, "verifyotpcf", "password123")
        self._seed_otp(email, "123456")
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
            status, body = self._post(
                "/api/auth/verify-otp",
                {"email": email, "otp": "123456"},
                headers={"CF-Connecting-IP": "203.0.113.98", "X-Forwarded-For": "198.51.100.98"},
            )
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("success"))
        self.assertEqual(self._latest_session_ip(uid), "203.0.113.98")

    def test_verify_otp_session_mode_disabled_uses_socket_peer(self):
        uid = "u_verifyotp_peer"
        email = "verifyotppeer@example.com"
        self._insert_user(uid, email, "verifyotppeer", "password123")
        self._seed_otp(email, "123456")
        with _env_with_ingress_mode(None):
            status, body = self._post(
                "/api/auth/verify-otp",
                {"email": email, "otp": "123456"},
                headers={"CF-Connecting-IP": "203.0.113.99", "X-Forwarded-For": "198.51.100.99"},
            )
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("success"))
        self.assertEqual(self._latest_session_ip(uid), "127.0.0.1")

    def test_reset_password_session_stores_cf_connecting_ip_and_ignores_xff(self):
        uid = "u_resetpw_cf"
        email = "resetpwcf@example.com"
        raw_token = "prt_reset_cf_token_0123456789abcdef"
        self._insert_user(uid, email, "resetpwcf", "password123")
        self._seed_reset_token(email, raw_token)
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
            status, body = self._post(
                "/api/auth/reset-password",
                {"reset_token": raw_token, "new_password": "newpassword123"},
                headers={"CF-Connecting-IP": "203.0.113.100", "X-Forwarded-For": "198.51.100.100"},
            )
        self.assertEqual(status, 200, body)
        self.assertEqual(self._latest_session_ip(uid), "203.0.113.100")

    def test_reset_password_session_mode_disabled_uses_socket_peer(self):
        uid = "u_resetpw_peer"
        email = "resetpwpeer@example.com"
        raw_token = "prt_reset_peer_token_0123456789abcdef"
        self._insert_user(uid, email, "resetpwpeer", "password123")
        self._seed_reset_token(email, raw_token)
        with _env_with_ingress_mode(None):
            status, body = self._post(
                "/api/auth/reset-password",
                {"reset_token": raw_token, "new_password": "newpassword123"},
                headers={"CF-Connecting-IP": "203.0.113.101", "X-Forwarded-For": "198.51.100.101"},
            )
        self.assertEqual(status, 200, body)
        self.assertEqual(self._latest_session_ip(uid), "127.0.0.1")

    def test_admin_login_audit_and_session_store_cf_connecting_ip(self):
        admin_id = "u_admin_login_cf"
        email = "adminlogincf@example.com"
        handle = "adminlogincf"
        self._insert_user(admin_id, email, handle, "adminpass123", role="admin")
        headers = {"CF-Connecting-IP": "203.0.113.102", "X-Forwarded-For": "198.51.100.102"}
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
            status_bad, body_bad = self._post(
                "/api/admin/auth/login",
                {"email": email, "password": "wrongpassword"},
                headers=headers,
            )
            self.assertEqual(status_bad, 401, body_bad)
            status_ok, body_ok = self._post(
                "/api/admin/auth/login",
                {"email": email, "password": "adminpass123"},
                headers=headers,
            )
            self.assertEqual(status_ok, 200, body_ok)
            self.assertTrue(body_ok.get("success"))
        self.assertEqual(self._latest_admin_audit_ip(admin_id, "admin_login_failed_password"), "203.0.113.102")
        self.assertEqual(self._latest_admin_audit_ip(admin_id, "admin_login_success"), "203.0.113.102")
        self.assertEqual(self._latest_admin_session_ip(admin_id), "203.0.113.102")

    def test_admin_login_audit_and_session_mode_disabled_use_socket_peer(self):
        admin_id = "u_admin_login_peer"
        email = "adminloginpeer@example.com"
        handle = "adminloginpeer"
        self._insert_user(admin_id, email, handle, "adminpass123", role="admin")
        headers = {"CF-Connecting-IP": "203.0.113.103", "X-Forwarded-For": "198.51.100.103"}
        with _env_with_ingress_mode(None):
            status_bad, body_bad = self._post(
                "/api/admin/auth/login",
                {"email": email, "password": "wrongpassword"},
                headers=headers,
            )
            self.assertEqual(status_bad, 401, body_bad)
            status_ok, body_ok = self._post(
                "/api/admin/auth/login",
                {"email": email, "password": "adminpass123"},
                headers=headers,
            )
            self.assertEqual(status_ok, 200, body_ok)
            self.assertTrue(body_ok.get("success"))
        self.assertEqual(self._latest_admin_audit_ip(admin_id, "admin_login_failed_password"), "127.0.0.1")
        self.assertEqual(self._latest_admin_audit_ip(admin_id, "admin_login_success"), "127.0.0.1")
        self.assertEqual(self._latest_admin_session_ip(admin_id), "127.0.0.1")

    def test_admin_audit_and_capture_use_cf_connecting_ip_not_xff(self):
        admin_id = "u_cf_audit"
        token = secrets.token_urlsafe(32)
        expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        conn = server.get_db()
        conn.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, role, admin_totp_enabled, campus, is_onboarded, email_verified) "
            "VALUES (?, ?, ?, ?, 'h', 's', 'admin', 1, 'Real Campus', 1, 1)",
            (admin_id, "cfaudit@example.com", "cfaudit", "CF Audit"),
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
            ("sess_cf_audit", admin_id, token, expires),
        )
        conn.execute(
            "INSERT INTO admin_sessions (id, admin_id, admin_handle, token, expires_at) VALUES (?, ?, ?, ?, ?)",
            ("asess_cf_audit", admin_id, "cfaudit", token, expires),
        )
        conn.commit()
        conn.close()

        tiny_img = "https://res.cloudinary.com/demo/image/upload/sample.jpg"
        headers = {
            "Authorization": f"Bearer {token}",
            "X-Forwarded-For": "1.1.1.1, 10.0.0.9",
            "CF-Connecting-IP": "203.0.113.42",
        }
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
            st_admin, body_admin = self._post("/api/admin/auth/sudo-verify", {"code": "000000"}, headers=headers)
            self.assertEqual(st_admin, 401)
            self.assertIn("Invalid verification code", body_admin.get("error", ""))

            st_cap, body_cap = self._post(
                "/api/moments/capture",
                {"mainImg": tiny_img, "pipImg": tiny_img, "caption": "Public ingress IP test"},
                headers=headers,
            )
            self.assertEqual(st_cap, 201, f"capture failed: {body_cap}")

        conn = server.get_db()
        audit_row = conn.execute(
            "SELECT ip_address FROM admin_audit_log WHERE admin_id = ? AND action = 'admin_sudo_verification_failed' ORDER BY created_at DESC LIMIT 1",
            (admin_id,),
        ).fetchone()
        user_row = conn.execute("SELECT last_ip FROM users WHERE id = ?", (admin_id,)).fetchone()
        conn.close()
        self.assertIsNotNone(audit_row)
        self.assertEqual(audit_row[0], "203.0.113.42")
        self.assertEqual(user_row[0], "203.0.113.42")

    def test_admin_audit_log_mode_disabled_falls_back_to_socket_peer(self):
        admin_id = "u_audit_admin"
        token = secrets.token_urlsafe(32)
        expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        conn = server.get_db()
        conn.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, role, admin_totp_enabled, is_onboarded, email_verified) "
            "VALUES (?, ?, ?, ?, 'h', 's', 'admin', 1, 1, 1)",
            (admin_id, "auditadmin@example.com", "auditadmin", "Audit Admin"),
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
            ("sess_audit_admin", admin_id, token, expires),
        )
        conn.execute(
            "INSERT INTO admin_sessions (id, admin_id, admin_handle, token, expires_at) VALUES (?, ?, ?, ?, ?)",
            ("asess_audit", admin_id, "auditadmin", token, expires),
        )
        conn.commit()
        conn.close()

        with _env_with_ingress_mode(None):
            status, body = self._post(
                "/api/admin/auth/sudo-verify",
                {"code": "000000"},
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Forwarded-For": "1.2.3.4",
                    "CF-Connecting-IP": "5.6.7.8",
                },
            )
            self.assertEqual(status, 401)
            self.assertIn("Invalid verification code", body.get("error", ""))

        conn = server.get_db()
        row = conn.execute(
            "SELECT ip_address FROM admin_audit_log WHERE action = 'admin_sudo_verification_failed' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        conn.close()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], "127.0.0.1")

    def test_capture_trusts_cf_connecting_ip_but_keeps_cf_geo_fail_closed(self):
        uid = "u_cap_cf_geo"
        token = secrets.token_urlsafe(32)
        self._insert_user(uid, "capcfgeo@example.com", "capcfgeo")
        self._insert_session(uid, token)

        tiny_png = "https://res.cloudinary.com/demo/image/upload/sample.jpg"
        with _env_with_ingress_mode(server.RENDER_FREE_PUBLIC_INGRESS_MODE):
            status, body = self._post(
                "/api/moments/capture",
                {"mainImg": tiny_png, "pipImg": tiny_png, "caption": "CF IP with blocked geo"},
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Forwarded-For": "9.9.9.9",
                    "CF-Connecting-IP": "203.0.113.70",
                    "CF-IPCity": "SpoofedCity",
                    "CF-Region": "SpoofedRegion",
                    "CF-Region-Code": "ZZ",
                },
            )
            self.assertEqual(status, 201, f"capture failed: {body}")

        conn = server.get_db()
        u_row = conn.execute("SELECT last_ip, last_city, last_region FROM users WHERE id = ?", (uid,)).fetchone()
        p_row = conn.execute("SELECT location_city, region FROM posts WHERE user_id = ? LIMIT 1", (uid,)).fetchone()
        conn.close()
        self.assertEqual(u_row[0], "203.0.113.70")
        self.assertNotEqual(u_row[1] or "", "SpoofedCity")
        self.assertNotEqual(u_row[2] or "", "SpoofedRegion")
        self.assertEqual(p_row[0], "Real Campus")
        self.assertEqual(p_row[1], "")

    def test_capture_mode_disabled_uses_socket_peer_and_ignores_cf_geo(self):
        uid = "u_cap_geo"
        token = secrets.token_urlsafe(32)
        conn = server.get_db()
        conn.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, is_onboarded, email_verified) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 1)",
            (uid, "capgeo@example.com", "capgeo", "Cap Geo", "h", "s", "Real Campus"),
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
            ("sess_cap_geo", uid, token, (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()),
        )
        conn.commit()
        conn.close()

        tiny_png = "https://res.cloudinary.com/demo/image/upload/sample.jpg"
        with _env_with_ingress_mode(None):
            status, body = self._post(
                "/api/moments/capture",
                {"mainImg": tiny_png, "pipImg": tiny_png, "caption": "Test capture"},
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Forwarded-For": "9.9.9.9",
                    "CF-Connecting-IP": "8.8.8.8",
                    "CF-IPCity": "SpoofedCity",
                    "CF-Region": "SpoofedRegion",
                },
            )
            self.assertEqual(status, 201, f"capture failed: {body}")

        conn = server.get_db()
        u_row = conn.execute("SELECT last_ip, last_city, last_region FROM users WHERE id = ?", (uid,)).fetchone()
        p_row = conn.execute("SELECT location_city, region FROM posts WHERE user_id = ? LIMIT 1", (uid,)).fetchone()
        conn.close()
        self.assertEqual(u_row[0], "127.0.0.1")
        self.assertNotEqual(u_row[1] or "", "SpoofedCity")
        self.assertNotEqual(u_row[2] or "", "SpoofedRegion")
        self.assertEqual(p_row[0], "Real Campus")
        self.assertEqual(p_row[1], "")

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
        for _ in range(15):
            status, _ = self._post("/api/moments/capture", {"community_id": 123}, headers=auth_hdr)
            self.assertEqual(status, 400)
        status_16, body_16 = self._post("/api/moments/capture", {"community_id": 123}, headers=auth_hdr)
        self.assertEqual(status_16, 429)
        self.assertEqual(body_16.get("code"), "RATE_LIMITED")

    def test_no_raw_xff_parsing_anywhere(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py")
        with open(path, "r", encoding="utf-8") as f:
            source = f.read()
        offenders = _find_raw_forwarding_header_reads(source)
        self.assertEqual(offenders, [], f"Unexpected raw forwarding header reads: {offenders}")

    def test_ast_check_resilient_to_preceding_insertions_and_catches_rogue_read(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py")
        with open(path, "r", encoding="utf-8") as f:
            source = f.read()
        padded = ("# unrelated inserted line\n" * 500) + source
        self.assertEqual(_find_raw_forwarding_header_reads(padded), [])
        rogue = padded + '\ndef rogue_handler(self):\n    return self.headers.get("X-Forwarded-For", "")\n'
        offenders = _find_raw_forwarding_header_reads(rogue)
        self.assertTrue(any("rogue_handler" in item and "X-Forwarded-For" in item for item in offenders), offenders)

    def test_ast_scanner_rejects_invalid_proxy_gates(self):
        cases = [
            ("negated", 'def f(headers, _trusted_proxy_req):\n    if not _trusted_proxy_req:\n        return headers.get("CF-Region", "")\n'),
            ("tautology_or_true", 'def f(headers, _trusted_proxy_req):\n    if True or _trusted_proxy_req:\n        return headers.get("CF-Region", "")\n'),
            ("unsafe_or_false", 'def f(headers, _trusted_proxy_req):\n    if False or _trusted_proxy_req:\n        return headers.get("CF-Region", "")\n'),
            ("unsafe_or_var", 'def f(headers, flag, _trusted_proxy_req):\n    return headers.get("CF-Region", "") if (flag or _trusted_proxy_req) else ""\n'),
            ("else_branch", 'def f(headers, _trusted_proxy_req):\n    if _trusted_proxy_req:\n        return ""\n    else:\n        return headers.get("CF-Region", "")\n'),
            ("ifexp_else", 'def f(headers, _trusted_proxy_req):\n    return "" if _trusted_proxy_req else headers.get("CF-Region", "")\n'),
            ("same_func_unrelated_branch", 'def f(headers, _trusted_proxy_req):\n    if _trusted_proxy_req:\n        pass\n    return headers.get("CF-Region", "")\n'),
            ("nested_def_does_not_inherit_gate", 'def f(headers, _trusted_proxy_req):\n    if _trusted_proxy_req:\n        def inner():\n            return headers.get("CF-Region", "")\n        return inner\n'),
        ]
        for label, code in cases:
            with self.subTest(label=label):
                offenders = _find_raw_forwarding_header_reads(code)
                self.assertTrue(offenders, f"Expected scanner to reject {label}")
                self.assertTrue(any("CF-Region" in item for item in offenders), offenders)

        # Positive AND guard remains accepted
        valid_and = 'def f(headers, extra_ok, _trusted_proxy_req):\n    if extra_ok and _trusted_proxy_req:\n        return headers.get("CF-Region", "")\n'
        self.assertEqual(_find_raw_forwarding_header_reads(valid_and), [])

    def test_ast_scanner_allows_cf_connecting_ip_only_in_helper_and_rejects_xff_everywhere(self):
        cases = [
            ("lower_xff", 'def f(h):\n    return h.get("x-forwarded-for", "")\n', "f", "x-forwarded-for"),
            ("mixed_xff", 'def f(h):\n    return h.get("X-fOrWaRdEd-FoR", "")\n', "f", "X-fOrWaRdEd-FoR"),
            ("xff_in_helper", 'def _client_ip_for_rate_limit(h):\n    return h.get("X-Forwarded-For", "")\n', "_client_ip_for_rate_limit", "X-Forwarded-For"),
            ("cf_conn_outside_helper", 'def f(h):\n    return h.get("CF-Connecting-IP", "")\n', "f", "CF-Connecting-IP"),
            ("lower_city", 'def f(h):\n    return h.get("cf-ipcity", "")\n', "f", "cf-ipcity"),
            ("lower_region", 'def f(h):\n    return h.get("cf-region", "")\n', "f", "cf-region"),
            ("lower_region_code", 'def f(h):\n    return h.get("cf-region-code", "")\n', "f", "cf-region-code"),
            ("local_const_get", 'def f(h):\n    hdr = "X-Forwarded-For"\n    return h.get(hdr, "")\n', "f", "X-Forwarded-For"),
            ("module_const_get", 'HDR = "x-forwarded-for"\ndef f(h):\n    return h.get(HDR, "")\n', "f", "x-forwarded-for"),
            ("const_subscript", 'def f(headers):\n    hdr = "X-Forwarded-For"\n    return headers[hdr]\n', "f", "X-Forwarded-For"),
            ("aliased_obj_get", 'def f(headers):\n    h = headers\n    return h.get("X-Forwarded-For", "")\n', "f", "X-Forwarded-For"),
            ("getattr_get", 'def f(h):\n    return getattr(h, "get")("X-Forwarded-For", "")\n', "f", "X-Forwarded-For"),
            ("getattr_const_method", 'def f(h):\n    m = "get_all"\n    hdr = "X-Forwarded-For"\n    return getattr(h, m)(hdr)\n', "f", "X-Forwarded-For"),
        ]
        for label, code, expected_fn, expected_hdr in cases:
            with self.subTest(label=label):
                offenders = _find_raw_forwarding_header_reads(code)
                self.assertTrue(
                    any(expected_fn in item and expected_hdr in item for item in offenders),
                    f"{label}: expected ({expected_fn}, {expected_hdr}) in {offenders}",
                )

        valid_cf = 'def _client_ip_for_rate_limit(h):\n    return h.get("CF-Connecting-IP", "")\n'
        self.assertEqual(_find_raw_forwarding_header_reads(valid_cf), [])


def _find_raw_forwarding_header_reads(source):
    """AST-based check for raw forwarding-header reads regardless of line numbers.

    Intentionally limited to statically resolvable string literals, simple
    module/local constant bindings, aliased header objects via method/subscript
    calls, and getattr(obj, "get"|"get_all")(header). Arbitrary dynamic runtime
    expressions (e.g. string assembly or cross-module constants) are outside
    static AST analysis.
    """
    tree = ast.parse(source)
    watched_headers = {
        "x-forwarded-for",
        "cf-connecting-ip",
        "cf-ipcity",
        "cf-region",
        "cf-region-code",
    }
    offenders = []

    def _is_positive_trusted_proxy_test(expr):
        if isinstance(expr, ast.Name) and expr.id == "_trusted_proxy_req":
            return True
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "_request_came_through_trusted_proxy":
            return True
        if isinstance(expr, ast.BoolOp) and isinstance(expr.op, ast.And):
            return any(_is_positive_trusted_proxy_test(v) for v in expr.values)
        # Reject UnaryOp(Not), BoolOp(Or), and arbitrary expressions.
        return False

    def _resolve_str(expr, consts):
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return expr.value
        if isinstance(expr, ast.Name) and expr.id in consts:
            return consts[expr.id]
        return None

    def _record_binding(target, value, consts):
        if not isinstance(target, ast.Name):
            return
        resolved = _resolve_str(value, consts)
        if resolved is not None:
            consts[target.id] = resolved
        else:
            consts.pop(target.id, None)

    def _header_name_from_node(node, consts):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr in ("get", "get_all") and node.args:
                resolved = _resolve_str(node.args[0], consts)
                if resolved is not None and resolved.lower() in watched_headers:
                    return resolved
            if (
                isinstance(node.func, ast.Call)
                and isinstance(node.func.func, ast.Name)
                and node.func.func.id == "getattr"
                and len(node.func.args) >= 2
                and node.args
            ):
                method_name = _resolve_str(node.func.args[1], consts)
                if method_name in ("get", "get_all"):
                    resolved = _resolve_str(node.args[0], consts)
                    if resolved is not None and resolved.lower() in watched_headers:
                        return resolved
        if isinstance(node, ast.Subscript):
            resolved = _resolve_str(node.slice, consts)
            if resolved is not None and resolved.lower() in watched_headers:
                return resolved
        return None

    def _visit(node, func_name, gated_by_proxy, consts):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # New function scope never inherits an enclosing branch's proxy gate.
            local_consts = dict(consts)
            for stmt in node.body:
                _visit(stmt, node.name, False, local_consts)
            return
        if isinstance(node, ast.Assign):
            _visit(node.value, func_name, gated_by_proxy, consts)
            for tgt in node.targets:
                _record_binding(tgt, node.value, consts)
            return
        if isinstance(node, ast.AnnAssign) and node.value is not None:
            _visit(node.value, func_name, gated_by_proxy, consts)
            _record_binding(node.target, node.value, consts)
            return
        if isinstance(node, ast.IfExp):
            body_gated = gated_by_proxy or _is_positive_trusted_proxy_test(node.test)
            _visit(node.test, func_name, gated_by_proxy, consts)
            _visit(node.body, func_name, body_gated, dict(consts))
            _visit(node.orelse, func_name, gated_by_proxy, dict(consts))
            return
        if isinstance(node, ast.If):
            body_gated = gated_by_proxy or _is_positive_trusted_proxy_test(node.test)
            _visit(node.test, func_name, gated_by_proxy, consts)
            body_consts = dict(consts)
            for stmt in node.body:
                _visit(stmt, func_name, body_gated, body_consts)
            else_consts = dict(consts)
            for stmt in node.orelse:
                _visit(stmt, func_name, gated_by_proxy, else_consts)
            return

        hdr = _header_name_from_node(node, consts)
        if hdr is not None:
            hdr_low = hdr.lower()
            allowed = (
                (hdr_low == "cf-connecting-ip" and func_name == "_client_ip_for_rate_limit")
                or (hdr_low == "cf-ipcity" and func_name == "_verified_viewer_city")
                or (hdr_low in ("cf-region", "cf-region-code") and gated_by_proxy)
            )
            if not allowed:
                offenders.append(f"{func_name}:{getattr(node, 'lineno', '?')}: raw {hdr} read")

        for child in ast.iter_child_nodes(node):
            _visit(child, func_name, gated_by_proxy, consts)

    _visit(tree, "<module>", False, {})
    return offenders


if __name__ == "__main__":
    unittest.main(verbosity=2)
