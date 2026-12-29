#!/usr/bin/env python3
"""Regression tests: trusted proxy IP provenance, admin login identity, and capture rate limiting."""

import ast
import json
import os
import secrets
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


class TrustedProxyIpUnitTest(unittest.TestCase):
    def _with_cidrs(self, value):
        if value is None:
            env = {k: v for k, v in os.environ.items() if k != "KANDID_TRUSTED_PROXY_CIDRS"}
            return mock.patch.dict(os.environ, env, clear=True)
        return mock.patch.dict(os.environ, {"KANDID_TRUSTED_PROXY_CIDRS": value}, clear=False)

    def test_missing_proxy_config_falls_back_to_socket_peer(self):
        h = _FakeHandler("198.51.100.7", [("X-Forwarded-For", "203.0.113.1"), ("CF-Connecting-IP", "203.0.113.2")])
        with self._with_cidrs(None):
            self.assertEqual(server._client_ip_for_rate_limit(h), "198.51.100.7")

    def test_invalid_cidr_config_never_grants_trust(self):
        h = _FakeHandler("127.0.0.1", [("X-Forwarded-For", "203.0.113.9"), ("CF-Connecting-IP", "203.0.113.8")])
        with self._with_cidrs("not-a-cidr, 300.1.2.3/8, 999.0.0.0/24"):
            self.assertEqual(server._client_ip_for_rate_limit(h), "127.0.0.1")

    def test_untrusted_socket_peer_ignores_forwarded_headers(self):
        h = _FakeHandler("198.51.100.55", [("X-Forwarded-For", "203.0.113.9"), ("CF-Connecting-IP", "203.0.113.10")])
        with self._with_cidrs("10.0.0.0/8"):
            self.assertEqual(server._client_ip_for_rate_limit(h), "198.51.100.55")

    def test_forged_cf_connecting_ip_is_never_trusted(self):
        h_only_cf = _FakeHandler("10.1.2.3", [("CF-Connecting-IP", "1.2.3.4")])
        h_both = _FakeHandler("10.1.2.3", [("CF-Connecting-IP", "1.2.3.4"), ("X-Forwarded-For", "203.0.113.25")])
        with self._with_cidrs("10.0.0.0/8"):
            self.assertEqual(server._client_ip_for_rate_limit(h_only_cf), "10.1.2.3")
            self.assertEqual(server._client_ip_for_rate_limit(h_both), "203.0.113.25")

    def test_forged_leftmost_xff_ignored_right_to_left(self):
        h = _FakeHandler("10.0.0.2", [("X-Forwarded-For", "9.9.9.9, 203.0.113.42")])
        with self._with_cidrs("10.0.0.0/8"):
            self.assertEqual(server._client_ip_for_rate_limit(h), "203.0.113.42")

    def test_multi_hop_trusted_chain_strips_all_trusted_hops(self):
        h = _FakeHandler("10.0.0.5", [("X-Forwarded-For", "8.8.8.8, 203.0.113.77, 172.16.4.9, 10.0.0.2")])
        with self._with_cidrs("10.0.0.0/8, 172.16.0.0/12"):
            self.assertEqual(server._client_ip_for_rate_limit(h), "203.0.113.77")

    def test_repeated_xff_header_lines_parsed_right_to_left(self):
        h = _FakeHandler("10.0.0.5", [
            ("X-Forwarded-For", "1.1.1.1"),
            ("X-Forwarded-For", "203.0.113.88, 10.0.0.3"),
        ])
        with self._with_cidrs("10.0.0.0/8"):
            self.assertEqual(server._client_ip_for_rate_limit(h), "203.0.113.88")

    def test_malformed_rightmost_xff_falls_back_to_socket_peer(self):
        h = _FakeHandler("10.0.0.5", [("X-Forwarded-For", "203.0.113.88, not-an-ip")])
        with self._with_cidrs("10.0.0.0/8"):
            self.assertEqual(server._client_ip_for_rate_limit(h), "10.0.0.5")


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

    def test_auth_and_admin_login_routes_use_trusted_proxy_helper(self):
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

    def test_login_separates_buckets_behind_configured_trusted_proxy(self):
        with mock.patch.dict(os.environ, {"KANDID_TRUSTED_PROXY_CIDRS": "127.0.0.1/32"}, clear=False):
            for _ in range(10):
                status, _ = self._post(
                    "/api/auth/login",
                    {"identifier": "nobody_a", "password": "wrongpassword"},
                    headers={"X-Forwarded-For": "1.1.1.1, 203.0.113.10", "CF-Connecting-IP": "198.51.100.1"},
                )
                self.assertNotEqual(status, 429)
            # Rotating leftmost XFF and CF-Connecting-IP must NOT bypass client A's bucket
            status_a, _ = self._post(
                "/api/auth/login",
                {"identifier": "nobody_a", "password": "wrongpassword"},
                headers={"X-Forwarded-For": "2.2.2.2, 203.0.113.10", "CF-Connecting-IP": "198.51.100.2"},
            )
            self.assertEqual(status_a, 429)
            # Distinct real client B behind the same trusted proxy is allowed
            status_b, _ = self._post(
                "/api/auth/login",
                {"identifier": "nobody_b", "password": "wrongpassword"},
                headers={"X-Forwarded-For": "203.0.113.11"},
            )
            self.assertNotEqual(status_b, 429)

    def test_admin_login_ignores_spoofed_xff_when_proxy_untrusted(self):
        env = {k: v for k, v in os.environ.items() if k != "KANDID_TRUSTED_PROXY_CIDRS"}
        with mock.patch.dict(os.environ, env, clear=True):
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

    def test_no_raw_xff_parsing_outside_helper(self):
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

    def test_ast_scanner_catches_case_indirection_getattr_and_cf_connecting_ip(self):
        cases = [
            ("lower_xff", 'def f(h):\n    return h.get("x-forwarded-for", "")\n', "f", "x-forwarded-for"),
            ("mixed_xff", 'def f(h):\n    return h.get("X-fOrWaRdEd-FoR", "")\n', "f", "X-fOrWaRdEd-FoR"),
            ("lower_city", 'def f(h):\n    return h.get("cf-ipcity", "")\n', "f", "cf-ipcity"),
            ("lower_region", 'def f(h):\n    return h.get("cf-region", "")\n', "f", "cf-region"),
            ("lower_region_code", 'def f(h):\n    return h.get("cf-region-code", "")\n', "f", "cf-region-code"),
            ("mixed_cf_conn_in_helper", 'def _client_ip_for_rate_limit(h):\n    return h.get("Cf-CoNnEcTiNg-Ip", "")\n', "_client_ip_for_rate_limit", "Cf-CoNnEcTiNg-Ip"),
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

    def test_trusted_proxy_admin_audit_and_capture_use_right_to_left_xff_not_cf_connecting_ip(self):
        # Controlled synthetic test CIDRs only. Production Render/Cloudflare
        # edge topology remains UNVERIFIED; do not assume Cloudflare always
        # fronts Render or treat CF-IPCity/CF-Region as independently trusted.
        admin_id = "u_trusted_audit"
        token = secrets.token_urlsafe(32)
        expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        conn = server.get_db()
        conn.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, role, admin_totp_enabled, campus, is_onboarded, email_verified) VALUES (?, ?, ?, ?, ?, ?, 'admin', 1, 'Real Campus', 1, 1)",
            (admin_id, "trustedaudit@example.com", "trustedaudit", "Trusted Audit", "h", "s"),
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
            ("sess_trusted_audit", admin_id, token, expires),
        )
        conn.execute(
            "INSERT INTO admin_sessions (id, admin_id, admin_handle, token, expires_at) VALUES (?, ?, ?, ?, ?)",
            ("asess_trusted_audit", admin_id, "trustedaudit", token, expires),
        )
        conn.commit()
        conn.close()

        tiny_img = "https://res.cloudinary.com/demo/image/upload/sample.jpg"
        headers = {
            "Authorization": f"Bearer {token}",
            # Client forged leftmost 1.1.1.1; upstream proxy appended 203.0.113.42; trusted hop 10.0.0.9
            "X-Forwarded-For": "1.1.1.1, 203.0.113.42, 10.0.0.9",
            "CF-Connecting-IP": "8.8.8.8",
        }
        with mock.patch.dict(os.environ, {"KANDID_TRUSTED_PROXY_CIDRS": "127.0.0.1/32, 10.0.0.0/8"}, clear=False):
            st_admin, body_admin = self._post("/api/admin/auth/sudo-verify", {"code": "000000"}, headers=headers)
            self.assertEqual(st_admin, 401)
            self.assertIn("Invalid verification code", body_admin.get("error", ""))

            st_cap, body_cap = self._post(
                "/api/moments/capture",
                {"mainImg": tiny_img, "pipImg": tiny_img, "caption": "Trusted proxy test"},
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

    def test_admin_audit_log_ignores_spoofed_xff_from_untrusted_peer(self):
        admin_id = "u_audit_admin"
        token = secrets.token_urlsafe(32)
        expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        conn = server.get_db()
        conn.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, role, admin_totp_enabled, is_onboarded, email_verified) VALUES (?, ?, ?, ?, ?, ?, 'admin', 1, 1, 1)",
            (admin_id, "auditadmin@example.com", "auditadmin", "Audit Admin", "h", "s"),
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

        env = {k: v for k, v in os.environ.items() if k != "KANDID_TRUSTED_PROXY_CIDRS"}
        with mock.patch.dict(os.environ, env, clear=True):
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

    def test_capture_ignores_spoofed_ip_and_cf_geo_from_untrusted_peer(self):
        uid = "u_cap_geo"
        token = secrets.token_urlsafe(32)
        expires = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        conn = server.get_db()
        conn.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, is_onboarded, email_verified) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 1)",
            (uid, "capgeo@example.com", "capgeo", "Cap Geo", "h", "s", "Real Campus"),
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
            ("sess_cap_geo", uid, token, expires),
        )
        conn.commit()
        conn.close()

        tiny_png = "https://res.cloudinary.com/demo/image/upload/sample.jpg"
        env = {k: v for k, v in os.environ.items() if k != "KANDID_TRUSTED_PROXY_CIDRS"}
        with mock.patch.dict(os.environ, env, clear=True):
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
                (hdr_low == "x-forwarded-for" and func_name == "_client_ip_for_rate_limit")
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
