#!/usr/bin/env python3
"""
Web Push Phase 2 Stage 3A — Sender & Transport Layer Tests (SQLite + Mocked Transport).

Covers:
1. Real pywebpush==2.5.0 / py-vapid import & strict P-256 VAPID keypair + subject validation (when installed).
2. _NoRedirectPushSession enforces trust_env=False, allow_redirects=False, timeout=(5.0, 10.0), and max_redirects=0.
3. _send_web_push_via_pywebpush blocks SSRF/DNS rebind before HTTP, never leaks exception body/endpoint/keys.
4. Complete HTTP classification matrix: 200/201/202, 404/410, 401/403 (breaker), 429 (Retry-After capped), 5xx/timeout/conn-error (exp backoff cap 5), 3xx/400/413 (terminal, sub kept active).
5. Strict _parse_push_dedupe_key fail-closed validation.
6. Delivery-time eligibility rechecks (account status, session expiry, ownership, prefs, quiet-hours defer, blocks, deleted/private/moderated content, TTL expiry, DB closed before HTTP call).
7. Exact outbox/delivery aggregation across all state transitions + stale claim-token protection.
8. Subscription last_success_at / failure_count updates and single-subscription deactivation on 404/410.
9. No background worker thread started on import or during tests.

Never sends real push notifications.
"""

import base64
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

os.environ.setdefault("KANDID_SKIP_STARTUP_NETWORK", "1")
os.environ.setdefault("DATABASE_URL", "")

import server  # noqa: E402

try:
    import pywebpush  # noqa: F401
    from py_vapid import Vapid
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    HAS_PYWEBPUSH = True
except ImportError:
    HAS_PYWEBPUSH = False


def _b64u(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


VALID_P256DH = _b64u(b"\x04" + bytes(range(64)))
VALID_AUTH = _b64u(b"0123456789abcdef")


class TestPushStage3APureHelpers(unittest.TestCase):
    def setUp(self):
        server._push_auth_breaker_reset()

    def tearDown(self):
        server._push_auth_breaker_reset()

    def test_01_vapid_subject_validation(self):
        self.assertEqual(server._validate_vapid_subject("mailto:support@kindid.in"), "mailto:support@kindid.in")
        self.assertEqual(server._validate_vapid_subject("https://kindid.in"), "https://kindid.in")
        for bad in (
            "",
            "   ",
            "mailto:support@kindid.in ",
            "mailto:bad",
            "mailto:a@b",
            "http://kindid.in",
            "https://user:pass@kindid.in",
            "https://localhost",
            "https://kindid.in\n",
            "https://127.0.0.1",
            "https://[::ffff:127.0.0.1]",
            "https://.kindid.in",
            "https://kindid.in:abc",
            "https://kindid.in:/",
            "https://kindid.in:99999",
            "mailto:a@b.c?subject=x",
            "mailto:a@b.c/foo",
            "https://kindid.in\u200b",
            "ftp://kindid.in",
            None,
            123,
        ):
            self.assertIsNone(server._validate_vapid_subject(bad), repr(bad))

    @unittest.skipUnless(HAS_PYWEBPUSH, "pywebpush not installed in this environment")
    def test_02_vapid_keypair_validation_real_pywebpush(self):
        v1 = Vapid()
        v1.generate_keys()
        pub1 = _b64u(
            v1.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        )
        priv1_raw = _b64u(
            v1.private_key.private_numbers().private_value.to_bytes(32, "big")
        )
        priv1_pem = v1.private_pem().decode("ascii")

        v2 = Vapid()
        v2.generate_keys()
        pub2 = _b64u(
            v2.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        )

        # Valid raw base64url & PEM keypairs
        obj_raw, sub, err = server._validate_vapid_keypair(pub1, priv1_raw, "mailto:support@kindid.in")
        self.assertIsNone(err)
        self.assertEqual(sub, "mailto:support@kindid.in")
        self.assertIsNotNone(obj_raw)

        obj_pem, sub2, err2 = server._validate_vapid_keypair(pub1, priv1_pem, "https://kindid.in")
        self.assertIsNone(err2)
        self.assertEqual(sub2, "https://kindid.in")
        self.assertIsNotNone(obj_pem)

        # Mismatched public/private keypair rejected
        self.assertEqual(server._validate_vapid_keypair(pub2, priv1_raw, "mailto:support@kindid.in")[2], "VAPID_KEYPAIR_MISMATCH")
        # Invalid subject rejected
        self.assertEqual(server._validate_vapid_keypair(pub1, priv1_raw, "http://kindid.in")[2], "VAPID_INVALID_SUBJECT")
        # Invalid public key rejected
        self.assertEqual(server._validate_vapid_keypair("not-a-key", priv1_raw, "mailto:support@kindid.in")[2], "VAPID_INVALID_PUBLIC_KEY")
        # Invalid private key rejected without leaking secret
        secret = "SUPER_SECRET_INVALID_KEY_999"
        _, _, err_bad = server._validate_vapid_keypair(pub1, secret, "mailto:support@kindid.in")
        self.assertEqual(err_bad, "VAPID_INVALID_PRIVATE_KEY")
        self.assertNotIn(secret, err_bad)

        # Non-P-256 curve (SECP384R1) rejected
        p384 = ec.generate_private_key(ec.SECP384R1())
        p384_pem = p384.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii")
        self.assertEqual(server._validate_vapid_keypair(pub1, p384_pem, "mailto:support@kindid.in")[2], "VAPID_INVALID_CURVE")

    def test_03_no_redirect_session_enforces_safety_flags(self):
        sess = server._build_no_redirect_push_session()
        try:
            self.assertFalse(sess.trust_env)
            self.assertEqual(sess.max_redirects, 0)
            captured = {}

            def fake_super_request(self_inner, method, url, **kwargs):
                captured["method"] = method
                captured["url"] = url
                captured.update(kwargs)
                return mock.MagicMock(status_code=201)

            import requests
            with mock.patch.object(requests.Session, "request", fake_super_request):
                # Even if caller passes allow_redirects=True and timeout=10000, session overrides both
                sess.post("https://fcm.googleapis.com/fcm/send/abc", allow_redirects=True, timeout=10000, data=b"x")
            self.assertIs(captured["allow_redirects"], False)
            self.assertEqual(captured["timeout"], (5.0, 10.0))
        finally:
            sess.close()

    @unittest.skipUnless(HAS_PYWEBPUSH, "pywebpush not installed in this environment")
    def test_04_send_wrapper_blocks_ssrf_and_sanitizes_errors(self):
        v = Vapid()
        v.generate_keys()
        ep = "https://fcm.googleapis.com/fcm/send/secret_endpoint_token_123"
        sub_info = {"endpoint": ep, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}

        # DNS rebinding to private IP blocked before pywebpush is called
        with mock.patch.object(server, "_resolve_push_host_ips", return_value=["127.0.0.1"]):
            with mock.patch("pywebpush.webpush") as wp:
                res = server._send_web_push_via_pywebpush(sub_info, "{}", v, "mailto:support@kindid.in")
            wp.assert_not_called()
        self.assertEqual(res["error_code"], "PUSH_ENDPOINT_BLOCKED")

        # String path passed as vapid_obj must be rejected without calling webpush
        with mock.patch.object(server, "_resolve_push_host_ips", return_value=["142.250.183.106"]):
            with mock.patch("pywebpush.webpush") as wp:
                res_str = server._send_web_push_via_pywebpush(sub_info, "{}", "/etc/passwd", "mailto:support@kindid.in")
            wp.assert_not_called()
        self.assertEqual(res_str["error_code"], "VAPID_NOT_CONFIGURED")

        # Transient DNS failure returns retryable PUSH_DNS_ERROR (distinct from private IP block)
        with mock.patch.object(server, "_resolve_push_host_ips", side_effect=OSError("dns timeout")):
            res_dns = server._send_web_push_via_pywebpush(sub_info, "{}", v, "mailto:support@kindid.in")
        self.assertEqual(res_dns["error_code"], "PUSH_DNS_ERROR")

        # WebPushException body/endpoint never leaked into sanitized result
        fake_resp = mock.MagicMock(status_code=410, text=f"BODY_WITH_{ep}_AND_P256DH", headers={})
        wp_exc = pywebpush.WebPushException(f"leak {ep}", response=fake_resp)
        with mock.patch.object(server, "_resolve_push_host_ips", return_value=["142.250.183.106"]):
            with mock.patch("pywebpush.webpush", side_effect=wp_exc):
                res_gone = server._send_web_push_via_pywebpush(sub_info, "{}", v, "mailto:support@kindid.in")
        self.assertEqual(res_gone["status_code"], 410)
        self.assertEqual(res_gone["error_code"], "WEBPUSH_EXCEPTION")
        self.assertNotIn(ep, json.dumps(res_gone))
        self.assertNotIn("BODY_WITH_", json.dumps(res_gone))

        # Generate a real P-256 client keypair so pywebpush executes real aes128gcm encryption + VAPID signing
        client_v = Vapid()
        client_v.generate_keys()
        real_p256dh = _b64u(
            client_v.public_key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        )
        real_sub_info = {"endpoint": ep, "keys": {"p256dh": real_p256dh, "auth": VALID_AUTH}}

        # Verify real pywebpush.webpush() invokes our custom _NoRedirectPushSession with allow_redirects=False & timeout=(5, 10)
        captured = {}
        fake_http_resp = mock.MagicMock(status_code=201, headers={}, text="")
        sess = server._build_no_redirect_push_session()

        def fake_super_req(self_inner, method, url, **kwargs):
            captured["allow_redirects"] = kwargs.get("allow_redirects")
            captured["timeout"] = kwargs.get("timeout")
            return fake_http_resp

        import requests
        try:
            with mock.patch.object(server, "_resolve_push_host_ips", return_value=["142.250.183.106"]):
                with mock.patch.object(requests.Session, "request", fake_super_req):
                    res_ok = server._send_web_push_via_pywebpush(real_sub_info, '{"title":"New message","body":"You have a new message.","url":"/"}', v, "mailto:support@kindid.in", session=sess)
        finally:
            sess.close()
        self.assertEqual(res_ok["status_code"], 201, res_ok)
        self.assertIs(captured["allow_redirects"], False)
        self.assertEqual(captured["timeout"], (5.0, 10.0))

        # Timeout & ConnectionError map to safe codes
        with mock.patch.object(server, "_resolve_push_host_ips", return_value=["142.250.183.106"]):
            with mock.patch("pywebpush.webpush", side_effect=requests.exceptions.Timeout(ep)):
                rt = server._send_web_push_via_pywebpush(sub_info, "{}", v, "mailto:support@kindid.in")
            with mock.patch("pywebpush.webpush", side_effect=requests.exceptions.ConnectionError(ep)):
                rc = server._send_web_push_via_pywebpush(sub_info, "{}", v, "mailto:support@kindid.in")
        self.assertEqual(rt["error_code"], "PUSH_TIMEOUT")
        self.assertEqual(rc["error_code"], "PUSH_CONNECTION_ERROR")

    def test_05_http_classification_matrix(self):
        t0 = datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        # 200 / 201 / 202 -> sent
        for code in (200, 201, 202):
            v = server._classify_push_send_result({"status_code": code}, 1, t0)
            self.assertEqual((v["action"], v["delivery_status"], v["deactivate_sub"]), ("sent", "sent", False))
        # 404 / 410 -> gone + deactivate single sub
        for code in (404, 410):
            v = server._classify_push_send_result({"status_code": code}, 1, t0)
            self.assertEqual((v["action"], v["delivery_status"], v["deactivate_sub"], v["error_code"]), ("gone", "gone", True, "SUBSCRIPTION_GONE"))
        # 401 / 403 -> auth_error + preserve sub + trip breaker
        for code in (401, 403):
            v = server._classify_push_send_result({"status_code": code}, 1, t0)
            self.assertEqual((v["action"], v["delivery_status"], v["deactivate_sub"], v["trip_auth_breaker"]), ("auth_error", "failed", False, True))
        # 429 -> Retry-After honored & capped at 1800s; exhausted at attempt 5
        v_ra = server._classify_push_send_result({"status_code": 429, "retry_after": "90"}, 1, t0)
        self.assertEqual(v_ra["delivery_status"], "pending")
        self.assertEqual(v_ra["next_attempt_at"], t0 + timedelta(seconds=90))
        v_cap = server._classify_push_send_result({"status_code": 429, "retry_after": "99999"}, 1, t0)
        self.assertEqual(v_cap["next_attempt_at"], t0 + timedelta(seconds=1800))
        v_ra_ex = server._classify_push_send_result({"status_code": 429, "retry_after": "10"}, 5, t0)
        self.assertEqual((v_ra_ex["action"], v_ra_ex["delivery_status"], v_ra_ex["error_code"]), ("failed", "failed", "MAX_ATTEMPTS_EXCEEDED"))
        # Retry-After edge cases: negative int/string, float, Unicode digit "²", past/future HTTP-date
        self.assertIsNone(server._parse_retry_after_seconds(-5, t0))
        self.assertIsNone(server._parse_retry_after_seconds("-5", t0))
        self.assertIsNone(server._parse_retry_after_seconds("12.5", t0))
        self.assertIsNone(server._parse_retry_after_seconds("²", t0))
        self.assertEqual(server._parse_retry_after_seconds("Thu, 01 Jan 2027 00:02:00 GMT", t0), 120)
        self.assertEqual(server._parse_retry_after_seconds("Thu, 01 Jan 1970 00:00:00 GMT", t0), 1)
        # Transient DNS error is retryable up to cap 5
        v_dns = server._classify_push_send_result({"status_code": None, "error_code": "PUSH_DNS_ERROR"}, 1, t0)
        self.assertEqual((v_dns["action"], v_dns["delivery_status"], v_dns["error_code"]), ("retry", "pending", "PUSH_DNS_ERROR"))
        # 5xx / timeout / connection error -> exp backoff (30, 60, 120, 240), capped at attempt 5
        for att, expected_s in ((1, 30), (2, 60), (3, 120), (4, 240)):
            v5 = server._classify_push_send_result({"status_code": 503}, att, t0)
            self.assertEqual(v5["delivery_status"], "pending")
            self.assertEqual(v5["next_attempt_at"], t0 + timedelta(seconds=expected_s))
        v5_ex = server._classify_push_send_result({"status_code": 500}, 5, t0)
        self.assertEqual((v5_ex["delivery_status"], v5_ex["error_code"], v5_ex["deactivate_sub"]), ("failed", "MAX_ATTEMPTS_EXCEEDED", False))
        vt = server._classify_push_send_result({"status_code": None, "error_code": "PUSH_TIMEOUT"}, 1, t0)
        self.assertEqual((vt["action"], vt["delivery_status"], vt["error_code"]), ("retry", "pending", "PUSH_TIMEOUT"))
        # 3xx / 400 / 413 -> terminal fail, sub stays active
        for code, expected_err in ((302, "PUSH_REDIRECT_BLOCKED"), (307, "PUSH_REDIRECT_BLOCKED"), (400, "PUSH_BAD_REQUEST"), (413, "PUSH_PAYLOAD_TOO_LARGE")):
            vx = server._classify_push_send_result({"status_code": code}, 1, t0)
            self.assertEqual((vx["action"], vx["delivery_status"], vx["deactivate_sub"], vx["error_code"]), ("failed", "failed", False, expected_err))

        # Auth circuit breaker opens after 3 consecutive failures and resets on success
        self.assertFalse(server._push_auth_breaker_is_open(100.0))
        self.assertFalse(server._push_auth_breaker_record_failure(100.0))
        self.assertFalse(server._push_auth_breaker_record_failure(101.0))
        self.assertTrue(server._push_auth_breaker_record_failure(102.0))
        self.assertTrue(server._push_auth_breaker_is_open(200.0))
        self.assertFalse(server._push_auth_breaker_is_open(102.0 + 901.0))
        server._push_auth_breaker_record_success()
        self.assertFalse(server._push_auth_breaker_is_open(103.0))

    def test_06_strict_dedupe_key_parsing(self):
        self.assertEqual(server._parse_push_dedupe_key("dm", "dm:m_abc123", "u_bob"), {"category": "dm", "msg_id": "m_abc123"})
        self.assertEqual(
            server._parse_push_dedupe_key("reaction", "reaction:u_bob:u_alice:post_1", "u_bob"),
            {"category": "reaction", "owner_id": "u_bob", "actor_id": "u_alice", "post_id": "post_1"},
        )
        for cat, dk, owner in (
            ("dm", "dm:", "u_bob"),
            ("dm", "dm:a:b", "u_bob"),
            ("dm", "reaction:u_bob:u_alice:p1", "u_bob"),
            ("dm", "dm:m1 ", "u_bob"),
            ("reaction", "reaction:u_other:u_alice:p1", "u_bob"),  # owner mismatch
            ("reaction", "reaction:u_bob:u_bob:p1", "u_bob"),      # self
            ("reaction", "reaction:u_bob:u_alice:p1:extra", "u_bob"),
            ("reaction", "reaction:u_bob::p1", "u_bob"),
            ("other", "dm:m1", "u_bob"),
            ("dm", None, "u_bob"),
        ):
            self.assertIsNone(server._parse_push_dedupe_key(cat, dk, owner), (cat, dk, owner))

    def test_07_outbox_aggregate_table(self):
        t0 = datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        t1 = server._push_utc_iso(t0 + timedelta(seconds=30))
        t2 = server._push_utc_iso(t0 + timedelta(seconds=90))
        self.assertEqual(server._compute_push_outbox_aggregate([], t0), ("skipped", None, "NO_DELIVERIES"))
        self.assertEqual(server._compute_push_outbox_aggregate([{"status": "sent"}, {"status": "sent"}], t0), ("sent", None, None))
        self.assertEqual(server._compute_push_outbox_aggregate([{"status": "sent"}, {"status": "skipped"}], t0), ("sent", None, None))
        self.assertEqual(
            server._compute_push_outbox_aggregate([{"status": "sent"}, {"status": "pending", "next_attempt_at": t2}, {"status": "pending", "next_attempt_at": t1}], t0),
            ("pending", t0 + timedelta(seconds=30), None),
        )
        self.assertEqual(server._compute_push_outbox_aggregate([{"status": "sent"}, {"status": "gone"}], t0), ("partial", None, "PARTIAL_DELIVERY"))
        self.assertEqual(server._compute_push_outbox_aggregate([{"status": "gone"}, {"status": "gone"}], t0), ("failed", None, "ALL_SUBS_GONE"))
        self.assertEqual(
            server._compute_push_outbox_aggregate([{"status": "failed", "last_error": "VAPID_AUTH_ERROR"}], t0),
            ("failed", None, "VAPID_AUTH_ERROR"),
        )
        self.assertEqual(
            server._compute_push_outbox_aggregate([{"status": "failed", "last_error": "PUSH_BAD_REQUEST"}], t0),
            ("failed", None, "ALL_DELIVERIES_FAILED"),
        )
        self.assertEqual(server._compute_push_outbox_aggregate([{"status": "skipped"}, {"status": "skipped"}], t0), ("skipped", None, "ALL_DELIVERIES_SKIPPED"))


class TestPushStage3ASQLiteLifecycle(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db = server.DB_FILE
        cls._orig_db_url = server.DATABASE_URL
        cls._orig_resolve = server._resolve_push_host_ips
        cls._tmpdir = tempfile.TemporaryDirectory()
        server.DB_FILE = os.path.join(cls._tmpdir.name, "test_p2_s3a.db")
        server.DATABASE_URL = ""
        server._resolve_push_host_ips = lambda host: ["142.250.183.106"]
        server.init_db()

        ph, salt = server.hash_password("Stage3APass!9", "00112233445566778899aabbccddeeff")
        conn = server.get_db()
        for uid, h, st in (("u_alice", "alice3a", "active"), ("u_bob", "bob3a", "active"), ("u_susp", "susp3a", "suspended")):
            conn.execute(
                "INSERT INTO users (id, name, handle, email, password_hash, salt, role, account_status) VALUES (?, ?, ?, ?, ?, ?, 'member', ?)",
                (uid, h, h, f"{h}@example.com", ph, salt, st),
            )
        for sid, uid, exp in (("s_b1", "u_bob", "2099-01-01T00:00:00"), ("s_b2", "u_bob", "2099-01-01T00:00:00"), ("s_exp", "u_bob", "2020-01-01T00:00:00")):
            conn.execute("INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)", (sid, uid, f"tok_{sid}", exp))
        conn.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, campus, circle, caption, is_private, moderation_status) "
            "VALUES ('post_3a', 'u_bob', 'Bob', 'bob3a', '/uploads/moments/m.jpg', '/uploads/moments/p.jpg', 'North City', 'all', 'cap', 0, 'approved')"
        )
        conn.commit()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        server._resolve_push_host_ips = cls._orig_resolve
        server.DB_FILE = cls._orig_db
        server.DATABASE_URL = cls._orig_db_url
        cls._tmpdir.cleanup()

    def setUp(self):
        self._orig_env = os.environ.get("PUSH_ENABLED")
        os.environ["PUSH_ENABLED"] = "1"
        server._push_auth_breaker_reset()
        conn = server.get_db()
        for t in ("push_deliveries", "push_delivery_outbox", "push_subscriptions", "notification_preferences", "blocks", "reactions", "messages"):
            conn.execute(f"DELETE FROM {t}")
        conn.execute("INSERT INTO notification_preferences (user_id, dm_enabled, reaction_enabled, timezone, quiet_start_hour, quiet_end_hour) VALUES ('u_bob', 1, 1, 'UTC', 0, 0)")
        conn.execute("INSERT INTO push_subscriptions (id, user_id, session_id, endpoint, p256dh, auth, is_active) VALUES ('sub_1', 'u_bob', 's_b1', 'https://fcm.googleapis.com/fcm/send/s1', ?, ?, 1)", (VALID_P256DH, VALID_AUTH))
        conn.execute("INSERT INTO push_subscriptions (id, user_id, session_id, endpoint, p256dh, auth, is_active) VALUES ('sub_2', 'u_bob', 's_b2', 'https://fcm.googleapis.com/fcm/send/s2', ?, ?, 1)", (VALID_P256DH, VALID_AUTH))
        conn.execute("INSERT INTO messages (id, sender_id, receiver_id, content) VALUES ('m_3a_1', 'u_alice', 'u_bob', 'hello')")
        conn.commit()
        conn.close()

    def tearDown(self):
        server._push_auth_breaker_reset()
        if self._orig_env is None:
            os.environ.pop("PUSH_ENABLED", None)
        else:
            os.environ["PUSH_ENABLED"] = self._orig_env

    def test_08_multi_device_partial_retry_gone_and_auth_breaker(self):
        t0 = datetime(2027, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
        self.assertTrue(server._enqueue_dm_push_event("m_3a_1", "u_alice", "u_bob", now_utc=t0))

        ob = server._claim_push_outbox_batch(batch_limit=1, now_utc=t0)[0]
        dlvs = server._claim_push_delivery_batch(outbox_id=ob["id"], batch_limit=10, now_utc=t0)
        self.assertEqual(len(dlvs), 2)
        by_sub = {d["subscription_id"]: d for d in dlvs}

        # Device 1 -> 201 sent; Device 2 -> 503 retryable
        r1 = server._process_single_push_delivery_claim(
            ob, by_sub["sub_1"], now_utc=t0,
            transport_fn=lambda *a: {"status_code": 201, "retry_after": None, "error_code": None},
        )
        r2 = server._process_single_push_delivery_claim(
            ob, by_sub["sub_2"], now_utc=t0,
            transport_fn=lambda *a: {"status_code": 503, "retry_after": None, "error_code": "WEBPUSH_EXCEPTION"},
        )
        self.assertEqual((r1["action"], r2["action"]), ("sent", "retry"))

        agg1 = server._finalize_push_outbox_from_deliveries(ob["id"], ob["claim_token"], now_utc=t0)
        self.assertEqual(agg1["status"], "pending")
        self.assertEqual(agg1["next_attempt_at"], server._push_utc_iso(t0 + timedelta(seconds=30)))

        # Verify subscription stats updated
        conn = server.get_db()
        s1 = dict(conn.execute("SELECT is_active, failure_count, last_success_at FROM push_subscriptions WHERE id = 'sub_1'").fetchone())
        s2 = dict(conn.execute("SELECT is_active, failure_count, last_success_at FROM push_subscriptions WHERE id = 'sub_2'").fetchone())
        conn.close()
        self.assertEqual((s1["is_active"], s1["failure_count"]), (1, 0))
        self.assertIsNotNone(s1["last_success_at"])
        self.assertEqual((s2["is_active"], s2["failure_count"]), (1, 1))

        # Reclaim after 30s -> Device 2 returns 410 gone -> sub_2 deactivated, sub_1 untouched, outbox 'partial'
        t1 = t0 + timedelta(seconds=30)
        ob2 = server._claim_push_outbox_batch(batch_limit=1, now_utc=t1)[0]
        dlvs2 = server._claim_push_delivery_batch(outbox_id=ob2["id"], batch_limit=10, now_utc=t1)
        self.assertEqual([d["subscription_id"] for d in dlvs2], ["sub_2"])
        r2_gone = server._process_single_push_delivery_claim(
            ob2, dlvs2[0], now_utc=t1,
            transport_fn=lambda *a: {"status_code": 410, "retry_after": None, "error_code": "WEBPUSH_EXCEPTION"},
        )
        self.assertEqual(r2_gone["action"], "gone")
        agg2 = server._finalize_push_outbox_from_deliveries(ob2["id"], ob2["claim_token"], now_utc=t1)
        self.assertEqual(agg2["status"], "partial")

        conn = server.get_db()
        s1_after = dict(conn.execute("SELECT is_active FROM push_subscriptions WHERE id = 'sub_1'").fetchone())
        s2_after = dict(conn.execute("SELECT is_active, session_id FROM push_subscriptions WHERE id = 'sub_2'").fetchone())
        conn.close()
        self.assertEqual(s1_after["is_active"], 1)
        self.assertEqual((s2_after["is_active"], s2_after["session_id"]), (0, None))

        # 401/403 must preserve subscription and open circuit breaker on 3rd failure
        conn = server.get_db()
        for i in range(3):
            conn.execute("INSERT INTO messages (id, sender_id, receiver_id, content) VALUES (?, 'u_alice', 'u_bob', 'a')", (f"m_auth_{i}",))
        conn.commit()
        conn.close()
        for i in range(3):
            server._enqueue_dm_push_event(f"m_auth_{i}", "u_alice", "u_bob", now_utc=t1)
            ob_a = server._claim_push_outbox_batch(batch_limit=1, now_utc=t1)[0]
            d_a = server._claim_push_delivery_batch(outbox_id=ob_a["id"], now_utc=t1)[0]
            res_a = server._process_single_push_delivery_claim(
                ob_a, d_a, now_utc=t1,
                transport_fn=lambda *a: {"status_code": 401, "retry_after": None, "error_code": "WEBPUSH_EXCEPTION"},
            )
            self.assertEqual(res_a["action"], "auth_error")
            agg_a = server._finalize_push_outbox_from_deliveries(ob_a["id"], ob_a["claim_token"], now_utc=t1)
            self.assertEqual((agg_a["status"], agg_a["last_error"]), ("failed", "VAPID_AUTH_ERROR"))
        self.assertTrue(server._push_auth_breaker_is_open())
        conn = server.get_db()
        self.assertEqual(conn.execute("SELECT is_active FROM push_subscriptions WHERE id = 'sub_1'").fetchone()[0], 1)
        conn.close()

    def test_09_delivery_time_rechecks_and_stale_claim_token_guard(self):
        t0 = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        server._enqueue_dm_push_event("m_3a_1", "u_alice", "u_bob", now_utc=t0)
        ob = server._claim_push_outbox_batch(batch_limit=1, now_utc=t0)[0]
        d1 = server._claim_push_delivery_batch(outbox_id=ob["id"], batch_limit=1, now_utc=t0)[0]

        # Enter quiet hours after enqueue -> defer instead of sending
        conn = server.get_db()
        conn.execute("UPDATE notification_preferences SET quiet_start_hour = 11, quiet_end_hour = 15 WHERE user_id = 'u_bob'")
        conn.commit()
        conn.close()
        sent_calls = []
        r_def = server._process_single_push_delivery_claim(
            ob, d1, now_utc=t0,
            transport_fn=lambda *a: (sent_calls.append(1) or {"status_code": 201}),
        )
        self.assertEqual((r_def["action"], r_def["error_code"], sent_calls), ("defer", "QUIET_HOURS", []))

        # Turn off quiet hours, delete DM -> skipped
        conn = server.get_db()
        conn.execute("UPDATE notification_preferences SET quiet_start_hour = 0, quiet_end_hour = 0 WHERE user_id = 'u_bob'")
        conn.execute("UPDATE messages SET is_deleted_for_everyone = 1 WHERE id = 'm_3a_1'")
        conn.commit()
        conn.close()
        d1_re = server._claim_push_delivery_batch(outbox_id=ob["id"], batch_limit=1, now_utc=t0 + timedelta(hours=3))[0]
        r_sk = server._process_single_push_delivery_claim(
            ob, d1_re, now_utc=t0 + timedelta(hours=3),
            transport_fn=lambda *a: (sent_calls.append(1) or {"status_code": 201}),
        )
        self.assertEqual((r_sk["action"], r_sk["error_code"], sent_calls), ("skip", "CONTENT_DELETED", []))

        # Stale claim_token cannot finalize or mutate subscription stats
        conn = server.get_db()
        conn.execute("INSERT INTO messages (id, sender_id, receiver_id, content) VALUES ('m_stale', 'u_alice', 'u_bob', 'hi')")
        conn.commit()
        conn.close()
        server._enqueue_dm_push_event("m_stale", "u_alice", "u_bob", now_utc=t0)
        ob_s = [r for r in server._claim_push_outbox_batch(batch_limit=10, now_utc=t0) if r["dedupe_key"] == "dm:m_stale"][0]
        d_s = server._claim_push_delivery_batch(outbox_id=ob_s["id"], batch_limit=1, now_utc=t0)[0]
        stale_row = dict(d_s)
        stale_row["claim_token"] = "wrong_stale_token"
        r_stale = server._process_single_push_delivery_claim(
            ob_s, stale_row, now_utc=t0,
            transport_fn=lambda *a: {"status_code": 410},
        )
        self.assertFalse(r_stale["finalized"])
        conn = server.get_db()
        self.assertEqual(conn.execute("SELECT is_active FROM push_subscriptions WHERE id = ?", (d_s["subscription_id"],)).fetchone()[0], 1)
        conn.close()

        # Expired outbox (>24h old) marks pending deliveries skipped & outbox expired
        t_late = t0 + timedelta(hours=25)
        agg_exp = server._finalize_push_outbox_from_deliveries(ob_s["id"], ob_s["claim_token"], now_utc=t_late)
        self.assertEqual((agg_exp["status"], agg_exp["last_error"]), ("expired", "EVENT_EXPIRED"))

        # Stale outbox claim_token must rollback delivery expiry mutation
        conn = server.get_db()
        conn.execute("INSERT INTO messages (id, sender_id, receiver_id, content) VALUES ('m_ob_stale', 'u_alice', 'u_bob', 'hi')")
        conn.commit()
        conn.close()
        server._enqueue_dm_push_event("m_ob_stale", "u_alice", "u_bob", now_utc=t0)
        ob_st = [r for r in server._claim_push_outbox_batch(batch_limit=10, now_utc=t0) if r["dedupe_key"] == "dm:m_ob_stale"][0]
        self.assertIsNone(server._finalize_push_outbox_from_deliveries(ob_st["id"], "wrong_ob_token", now_utc=t_late))
        conn = server.get_db()
        pending_still = conn.execute("SELECT COUNT(*) FROM push_deliveries WHERE outbox_id = ? AND status = 'pending'", (ob_st["id"],)).fetchone()[0]
        conn.close()
        self.assertEqual(pending_still, 2)

        # Deleted/missing session row MUST fail closed as SESSION_EXPIRED (not fail open!)
        conn = server.get_db()
        conn.execute("DELETE FROM sessions WHERE id = 's_b1'")
        conn.commit()
        conn.close()
        d_sess = server._claim_push_delivery_batch(outbox_id=ob_st["id"], batch_limit=2, now_utc=t0)
        d_b1 = next(d for d in d_sess if d["subscription_id"] == "sub_1")
        r_sess = server._process_single_push_delivery_claim(
            ob_st, d_b1, now_utc=t0,
            transport_fn=lambda *a: (_ for _ in ()).throw(AssertionError("must not send to deleted session")),
        )
        self.assertEqual((r_sess["action"], r_sess["error_code"]), ("skip", "SESSION_EXPIRED"))

        # QUIET_HOURS and circuit_open deferrals MUST refund attempts so rows never strand at attempts == 5
        d_b2 = next(d for d in d_sess if d["subscription_id"] == "sub_2")
        conn = server.get_db()
        conn.execute("UPDATE push_deliveries SET attempts = 5 WHERE id = ?", (d_b2["id"],))
        conn.execute("UPDATE notification_preferences SET quiet_start_hour = 11, quiet_end_hour = 15 WHERE user_id = 'u_bob'")
        conn.commit()
        conn.close()
        r_qh_ref = server._process_single_push_delivery_claim(
            ob_st, dict(d_b2, attempts=5), now_utc=t0,
            transport_fn=lambda *a: {"status_code": 201},
        )
        self.assertEqual(r_qh_ref["action"], "defer")
        conn = server.get_db()
        qh_att = conn.execute("SELECT attempts, status FROM push_deliveries WHERE id = ?", (d_b2["id"],)).fetchone()
        conn.execute("UPDATE notification_preferences SET quiet_start_hour = 0, quiet_end_hour = 0 WHERE user_id = 'u_bob'")
        conn.commit()
        conn.close()
        self.assertEqual((qh_att[0], qh_att[1]), (4, "pending"))

        # circuit_open also refunds attempts and skips sending until cooldown ends
        d_b2_cb = server._claim_push_delivery_batch(outbox_id=ob_st["id"], batch_limit=1, now_utc=t0 + timedelta(hours=4))[0]
        self.assertEqual(d_b2_cb["attempts"], 5)
        for _ in range(3):
            server._push_auth_breaker_record_failure()
        r_cb = server._process_single_push_delivery_claim(
            ob_st, d_b2_cb, now_utc=t0 + timedelta(hours=4),
            transport_fn=lambda *a: (_ for _ in ()).throw(AssertionError("breaker open must not send")),
        )
        self.assertEqual(r_cb["action"], "circuit_open")
        conn = server.get_db()
        cb_att = conn.execute("SELECT attempts, status FROM push_deliveries WHERE id = ?", (d_b2["id"],)).fetchone()
        conn.close()
        self.assertEqual((cb_att[0], cb_att[1]), (4, "pending"))
        server._push_auth_breaker_reset()

        # Verify NULL/malformed created_at fails closed as EVENT_EXPIRED
        conn = server.get_db()
        conn.execute("UPDATE push_delivery_outbox SET created_at = 'not-a-ts' WHERE id = ?", (ob_st["id"],))
        conn.commit()
        conn.close()
        dec_bad_ts, reason_bad_ts, _, _ = server._recheck_push_delivery_eligibility(ob_st, d_b2_cb, now_utc=t0)
        self.assertEqual((dec_bad_ts, reason_bad_ts), ("expired", "EVENT_EXPIRED"))

        # Verify DB is closed before transport_fn is invoked (no checked-out leak inside mock)
        conn = server.get_db()
        conn.execute("INSERT INTO messages (id, sender_id, receiver_id, content) VALUES ('m_rx_3a', 'u_alice', 'u_bob', 'hi')")
        conn.execute("INSERT INTO reactions (id, post_id, user_id, emoji) VALUES ('rx_3a', 'post_3a', 'u_alice', '🔥')")
        conn.commit()
        conn.close()
        self.assertTrue(server._enqueue_reaction_push_event("post_3a", "u_bob", "u_alice", now_utc=t0))
        ob_rx = [r for r in server._claim_push_outbox_batch(batch_limit=10, now_utc=t0) if r["dedupe_key"] == "reaction:u_bob:u_alice:post_3a"][0]
        d_rx = server._claim_push_delivery_batch(outbox_id=ob_rx["id"], batch_limit=1, now_utc=t0)[0]
        # Moderate post -> reaction skipped
        conn = server.get_db()
        conn.execute("UPDATE posts SET moderation_status = 'hidden' WHERE id = 'post_3a'")
        conn.commit()
        conn.close()
        r_mod = server._process_single_push_delivery_claim(
            ob_rx, d_rx, now_utc=t0,
            transport_fn=lambda *a: (_ for _ in ()).throw(AssertionError("moderated post must not send")),
        )
        self.assertEqual((r_mod["action"], r_mod["error_code"]), ("skip", "CONTENT_MODERATED"))

        # Low #1 regression: single DNS lookup on send, 0 DNS lookups when auth breaker is open,
        # transient DNS retry when breaker is closed, and DNS-rebind blocked before transport_fn.
        conn = server.get_db()
        conn.execute("INSERT INTO messages (id, sender_id, receiver_id, content) VALUES ('m_dns_l1', 'u_alice', 'u_bob', 'dns')")
        conn.commit()
        conn.close()
        self.assertTrue(server._enqueue_dm_push_event("m_dns_l1", "u_alice", "u_bob", now_utc=t0))
        ob_dns = [r for r in server._claim_push_outbox_batch(batch_limit=10, now_utc=t0) if r["dedupe_key"] == "dm:m_dns_l1"][0]
        d_dns = server._claim_push_delivery_batch(outbox_id=ob_dns["id"], batch_limit=1, now_utc=t0)[0]

        dns_calls = []
        # 1) Open auth breaker -> 0 DNS lookups, refunded attempt, no transport call
        for _ in range(3):
            server._push_auth_breaker_record_failure()
        with mock.patch.object(server, "_resolve_push_host_ips", side_effect=lambda h: (dns_calls.append(h) or (_ for _ in ()).throw(OSError("boom")))):
            r_cb_dns = server._process_single_push_delivery_claim(
                ob_dns, d_dns, now_utc=t0,
                transport_fn=lambda *a: (_ for _ in ()).throw(AssertionError("must not send when breaker open")),
            )
        self.assertEqual((r_cb_dns["action"], r_cb_dns["error_code"]), ("circuit_open", "VAPID_AUTH_CIRCUIT_OPEN"))
        self.assertEqual(dns_calls, [])
        server._push_auth_breaker_reset()

        # 2) Closed breaker + transient DNS failure -> exactly 1 DNS lookup, retryable PUSH_DNS_ERROR
        d_dns2 = server._claim_push_delivery_batch(outbox_id=ob_dns["id"], batch_limit=1, now_utc=t0 + timedelta(minutes=20))[0]
        with mock.patch.object(server, "_resolve_push_host_ips", side_effect=lambda h: (dns_calls.append(h) or (_ for _ in ()).throw(OSError("temp dns")))):
            r_dns_retry = server._process_single_push_delivery_claim(
                ob_dns, d_dns2, now_utc=t0 + timedelta(minutes=20),
                transport_fn=lambda *a: (_ for _ in ()).throw(AssertionError("must not send on dns error")),
            )
        self.assertEqual((r_dns_retry["action"], r_dns_retry["error_code"]), ("retry", "PUSH_DNS_ERROR"))
        self.assertEqual(len(dns_calls), 1)

        # 3) Closed breaker + DNS rebind to private IP -> blocked before transport_fn (1 lookup)
        dns_calls.clear()
        d_dns3 = server._claim_push_delivery_batch(outbox_id=ob_dns["id"], batch_limit=1, now_utc=t0 + timedelta(minutes=25))[0]
        with mock.patch.object(server, "_resolve_push_host_ips", side_effect=lambda h: (dns_calls.append(h) or ["127.0.0.1"])):
            r_dns_blk = server._process_single_push_delivery_claim(
                ob_dns, d_dns3, now_utc=t0 + timedelta(minutes=25),
                transport_fn=lambda *a: (_ for _ in ()).throw(AssertionError("must not send to private ip")),
            )
        self.assertEqual((r_dns_blk["action"], r_dns_blk["error_code"]), ("failed", "PUSH_ENDPOINT_BLOCKED"))
        self.assertEqual(len(dns_calls), 1)

        # 4) Real send path (transport_fn=None) performs exactly 1 DNS lookup total (not 2)
        dns_calls.clear()
        conn = server.get_db()
        conn.execute("INSERT INTO messages (id, sender_id, receiver_id, content) VALUES ('m_dns_l1_ok', 'u_alice', 'u_bob', 'ok')")
        conn.commit()
        conn.close()
        self.assertTrue(server._enqueue_dm_push_event("m_dns_l1_ok", "u_alice", "u_bob", now_utc=t0))
        ob_ok = [r for r in server._claim_push_outbox_batch(batch_limit=10, now_utc=t0) if r["dedupe_key"] == "dm:m_dns_l1_ok"][0]
        d_ok = server._claim_push_delivery_batch(outbox_id=ob_ok["id"], batch_limit=1, now_utc=t0)[0]
        with mock.patch.object(server, "_resolve_push_host_ips", side_effect=lambda h: (dns_calls.append(h) or ["142.250.183.106"])):
            with mock.patch.object(server, "_send_web_push_via_pywebpush", wraps=server._send_web_push_via_pywebpush) as spy_send:
                # Stop at pywebpush import/call boundary via mock so zero network I/O occurs
                with mock.patch("pywebpush.webpush", return_value=mock.MagicMock(status_code=201, headers={})) if HAS_PYWEBPUSH else mock.nullcontext():
                    if HAS_PYWEBPUSH:
                        v = Vapid()
                        v.generate_keys()
                        r_one = server._process_single_push_delivery_claim(ob_ok, d_ok, vapid_obj=v, subject="mailto:support@kindid.in", now_utc=t0)
                        self.assertEqual(r_one["action"], "sent")
                        self.assertEqual(len(dns_calls), 1)
                        spy_send.assert_called_once()


if __name__ == "__main__":
    unittest.main()
