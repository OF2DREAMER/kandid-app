#!/usr/bin/env python3
"""
Web Push Phase 2 Stage 1 — Durable Foundation Tests (SQLite + HTTP + Pure Helpers).

Covers:
1. Phase 1 -> Stage 1 schema migration preserving populated outbox rows.
2. SQLite schema, UNIQUE(outbox_id, subscription_id), secret non-duplication, FK cascades.
3. Cross-account subscription endpoint transfer with existing push_deliveries rows.
4. Independent per-subscription delivery state and cross-account seeding guard.
5. Concurrent worker claims on outbox and per-subscription deliveries.
6. Expired lease recovery and active-lease protection.
7. Claim-token guarded finalization and error sanitization.
8. Quiet-hours daytime, overnight, disabled (start == end), DST boundaries, invalid TZ fallback.
9. POST /api/react rate limit (30/60s -> 429 before DB writes / realmoji processing).
10. Delete-account cleanup of push_deliveries alongside Phase 1 push tables.

Never sends real push notifications.
"""

import base64
import json
import os
import socket
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

os.environ.setdefault("KANDID_SKIP_STARTUP_NETWORK", "1")
os.environ.setdefault("DATABASE_URL", "")

import server  # noqa: E402


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _b64u(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


VALID_P256DH = _b64u(b"\x04" + bytes(range(64)))
VALID_AUTH = _b64u(b"0123456789abcdef")
VALID_PUB_VAPID = _b64u(b"\x04" + b"\x11" * 64)
VALID_PRIV_VAPID = "STAGE1_TEST_PRIVATE_KEY_NEVER_LOG"


class TestQuietHoursHelpers(unittest.TestCase):
    def test_daytime_overnight_and_disabled(self):
        # Overnight 22 -> 08 UTC
        p_night = {"timezone": "UTC", "quiet_start_hour": 22, "quiet_end_hour": 8}
        self.assertTrue(server._is_in_quiet_hours(p_night, datetime(2026, 6, 1, 22, 0, tzinfo=timezone.utc)))
        self.assertTrue(server._is_in_quiet_hours(p_night, datetime(2026, 6, 2, 7, 59, tzinfo=timezone.utc)))
        self.assertFalse(server._is_in_quiet_hours(p_night, datetime(2026, 6, 2, 8, 0, tzinfo=timezone.utc)))
        self.assertFalse(server._is_in_quiet_hours(p_night, datetime(2026, 6, 2, 21, 59, tzinfo=timezone.utc)))
        self.assertEqual(
            server._next_quiet_end_utc(p_night, datetime(2026, 6, 1, 23, 30, tzinfo=timezone.utc)),
            datetime(2026, 6, 2, 8, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            server._next_quiet_end_utc(p_night, datetime(2026, 6, 2, 3, 15, tzinfo=timezone.utc)),
            datetime(2026, 6, 2, 8, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            server._next_quiet_end_utc(p_night, datetime(2026, 6, 2, 12, 0, tzinfo=timezone.utc)),
            datetime(2026, 6, 2, 12, 0, tzinfo=timezone.utc),
        )

        # Same-day window 13 -> 17 Asia/Kolkata (+05:30)
        p_day = {"timezone": "Asia/Kolkata", "quiet_start_hour": 13, "quiet_end_hour": 17}
        # 13:00 IST == 07:30 UTC; 17:00 IST == 11:30 UTC
        self.assertTrue(server._is_in_quiet_hours(p_day, datetime(2026, 6, 1, 7, 30, tzinfo=timezone.utc)))
        self.assertTrue(server._is_in_quiet_hours(p_day, datetime(2026, 6, 1, 11, 29, tzinfo=timezone.utc)))
        self.assertFalse(server._is_in_quiet_hours(p_day, datetime(2026, 6, 1, 11, 30, tzinfo=timezone.utc)))
        self.assertEqual(
            server._next_quiet_end_utc(p_day, datetime(2026, 6, 1, 8, 0, tzinfo=timezone.utc)),
            datetime(2026, 6, 1, 11, 30, tzinfo=timezone.utc),
        )

        # start == end disables quiet hours
        p_off = {"timezone": "UTC", "quiet_start_hour": 22, "quiet_end_hour": 22}
        self.assertFalse(server._is_in_quiet_hours(p_off, datetime(2026, 6, 1, 22, 0, tzinfo=timezone.utc)))
        self.assertEqual(
            server._next_quiet_end_utc(p_off, datetime(2026, 6, 1, 22, 0, tzinfo=timezone.utc)),
            datetime(2026, 6, 1, 22, 0, tzinfo=timezone.utc),
        )

    def test_dst_spring_forward_and_fall_back(self):
        # America/New_York spring forward: 2026-03-08 02:00 EST jumps to 03:00 EDT (07:00 UTC)
        p_gap = {"timezone": "America/New_York", "quiet_start_hour": 23, "quiet_end_hour": 2}
        now_gap = datetime(2026, 3, 8, 6, 30, tzinfo=timezone.utc)  # 01:30 EST
        self.assertTrue(server._is_in_quiet_hours(p_gap, now_gap))
        end_gap = server._next_quiet_end_utc(p_gap, now_gap)
        self.assertEqual(end_gap.tzinfo, timezone.utc)
        self.assertGreater(end_gap, now_gap)
        self.assertFalse(server._is_in_quiet_hours(p_gap, end_gap))
        self.assertEqual(end_gap, datetime(2026, 3, 8, 7, 0, tzinfo=timezone.utc))

        # Standard overnight across spring forward: 22:00 EST -> 08:00 EDT (12:00 UTC)
        p_ny = {"timezone": "America/New_York", "quiet_start_hour": 22, "quiet_end_hour": 8}
        now_sf = datetime(2026, 3, 8, 4, 0, tzinfo=timezone.utc)  # 23:00 EST on Mar 7
        self.assertTrue(server._is_in_quiet_hours(p_ny, now_sf))
        self.assertEqual(
            server._next_quiet_end_utc(p_ny, now_sf),
            datetime(2026, 3, 8, 12, 0, tzinfo=timezone.utc),
        )

        # America/New_York fall back: 2026-11-01 01:00-01:59 occurs twice (EDT then EST)
        # 22:00 EDT on Oct 31 = 2026-11-01T02:00Z; 08:00 EST on Nov 1 = 2026-11-01T13:00Z
        now_fb = datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc)  # 01:30 EDT
        self.assertTrue(server._is_in_quiet_hours(p_ny, now_fb))
        end_fb = server._next_quiet_end_utc(p_ny, now_fb)
        self.assertEqual(end_fb, datetime(2026, 11, 1, 13, 0, tzinfo=timezone.utc))
        self.assertFalse(server._is_in_quiet_hours(p_ny, end_fb))

        # Fall-back with end hour == 1 (ambiguous wall hour)
        p_amb = {"timezone": "America/New_York", "quiet_start_hour": 23, "quiet_end_hour": 1}
        now_amb = datetime(2026, 11, 1, 4, 30, tzinfo=timezone.utc)  # 00:30 EDT
        self.assertTrue(server._is_in_quiet_hours(p_amb, now_amb))
        end_amb = server._next_quiet_end_utc(p_amb, now_amb)
        self.assertEqual(end_amb, datetime(2026, 11, 1, 5, 0, tzinfo=timezone.utc))  # 01:00 EDT (fold=0)
        self.assertFalse(server._is_in_quiet_hours(p_amb, end_amb))

    def test_invalid_timezone_and_hours_fallback_to_utc(self):
        for bad_tz in ("Mars/Olympus", "", None, 123, "Invalid/Zone"):
            p = {"timezone": bad_tz, "quiet_start_hour": 22, "quiet_end_hour": 8}
            self.assertTrue(server._is_in_quiet_hours(p, datetime(2026, 6, 1, 23, 0, tzinfo=timezone.utc)), bad_tz)
            self.assertFalse(server._is_in_quiet_hours(p, datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)), bad_tz)
        # Bool or out-of-range hours fall back to defaults (22 -> 8)
        p_bad_h = {"timezone": "UTC", "quiet_start_hour": True, "quiet_end_hour": 99}
        self.assertTrue(server._is_in_quiet_hours(p_bad_h, datetime(2026, 6, 1, 23, 0, tzinfo=timezone.utc)))
        self.assertFalse(server._is_in_quiet_hours(p_bad_h, datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)))


class TestPushPhase2Stage1SQLite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db = server.DB_FILE
        cls._orig_db_url = server.DATABASE_URL
        cls._orig_resolve = server._resolve_push_host_ips
        cls._tmpdir = tempfile.TemporaryDirectory()
        server.DB_FILE = os.path.join(cls._tmpdir.name, "test_p2_s1.db")
        server.DATABASE_URL = ""
        server._resolve_push_host_ips = lambda host: ["142.250.183.106"]
        server.init_db()

        cls.pw = "Stage1Pass!9"
        cls.ph, cls.salt = server.hash_password(cls.pw, "00112233445566778899aabbccddeeff")
        conn = server.get_db()
        cur = conn.cursor()
        for uid, handle in [("u1", "alpha"), ("u2", "beta"), ("u3", "gamma"), ("u_del", "delp2")]:
            cur.execute(
                "INSERT INTO users (id, name, handle, email, password_hash, salt, role) VALUES (?, ?, ?, ?, ?, ?, 'member')",
                (uid, handle.title(), handle, f"{handle}@example.com", cls.ph, cls.salt),
            )
        for sid, uid, tok in [
            ("s1", "u1", "tok_u1"),
            ("s2", "u2", "tok_u2"),
            ("s3", "u3", "tok_u3"),
            ("s_del", "u_del", "tok_del"),
        ]:
            cur.execute(
                "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, '2099-01-01T00:00:00')",
                (sid, uid, tok),
            )
        cur.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, campus, circle, caption, is_private, moderation_status) "
            "VALUES ('post_rl_1', 'u2', 'Beta', 'beta', '/uploads/moments/m.jpg', '/uploads/moments/p.jpg', 'North City', 'all', 'hello', 0, 'approved')"
        )
        conn.commit()
        conn.close()

        class _TS(server.KandidThreadingServer):
            request_queue_size = 64

        cls.port = _free_port()
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.httpd = _TS(("127.0.0.1", cls.port), server.KandidHandler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        server._resolve_push_host_ips = cls._orig_resolve
        server.DB_FILE = cls._orig_db
        server.DATABASE_URL = cls._orig_db_url
        cls._tmpdir.cleanup()

    def setUp(self):
        self._env_backup = {k: os.environ.get(k) for k in ("PUSH_ENABLED", "VAPID_PUBLIC_KEY", "VAPID_PRIVATE_KEY", "VAPID_SUBJECT")}
        self._orig_rl = server.rate_limiter
        server.rate_limiter = server.RateLimiter()
        server._resolve_push_host_ips = lambda host: ["142.250.183.106"]

    def tearDown(self):
        server.rate_limiter = self._orig_rl
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _enable_push(self):
        os.environ["PUSH_ENABLED"] = "1"
        os.environ["VAPID_PUBLIC_KEY"] = VALID_PUB_VAPID
        os.environ["VAPID_PRIVATE_KEY"] = VALID_PRIV_VAPID
        os.environ["VAPID_SUBJECT"] = "mailto:support@kindid.in"

    def _req(self, method, path, body=None, token=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        r = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def _clear_push_queue_tables(self):
        conn = server.get_db()
        conn.execute("DELETE FROM push_deliveries")
        conn.execute("DELETE FROM push_delivery_outbox")
        conn.execute("DELETE FROM push_subscriptions")
        conn.commit()
        conn.close()

    def test_01_phase1_migration_preserves_existing_outbox_rows(self):
        with tempfile.TemporaryDirectory() as mig_dir:
            mig_db = os.path.join(mig_dir, "legacy_phase1.db")
            raw = sqlite3.connect(mig_db)
            raw.execute("CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT, handle TEXT, email TEXT, password_hash TEXT, salt TEXT, role TEXT)")
            raw.execute("INSERT INTO users (id, name, handle, email, password_hash, salt, role) VALUES ('um1', 'M1', 'm1', 'm1@example.com', 'h', 's', 'member')")
            raw.execute('''
                CREATE TABLE push_delivery_outbox (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    category TEXT NOT NULL,
                    dedupe_key TEXT NOT NULL UNIQUE,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TEXT DEFAULT NULL,
                    last_error TEXT DEFAULT NULL,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    sent_at TEXT DEFAULT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
                )
            ''')
            raw.execute(
                "INSERT INTO push_delivery_outbox (id, user_id, category, dedupe_key, payload_json, status) "
                "VALUES ('ob_legacy_1', 'um1', 'dm', 'dm:legacy:um1', '{\"title\":\"New message\"}', 'pending')"
            )
            raw.commit()
            raw.close()

            orig_db = server.DB_FILE
            server.DB_FILE = mig_db
            try:
                server.init_db()
                server.init_db()  # idempotent second run
                conn = server.get_db()
                cols = {r[1] for r in conn.execute("PRAGMA table_info(push_delivery_outbox)").fetchall()}
                self.assertTrue({"claim_token", "lease_expires_at", "updated_at"}.issubset(cols))
                row = dict(conn.execute("SELECT * FROM push_delivery_outbox WHERE id = 'ob_legacy_1'").fetchone())
                self.assertEqual(row["dedupe_key"], "dm:legacy:um1")
                self.assertEqual(row["status"], "pending")
                self.assertIsNone(row["claim_token"])
                self.assertIsNone(row["lease_expires_at"])

                dlv_cols = {r[1] for r in conn.execute("PRAGMA table_info(push_deliveries)").fetchall()}
                self.assertIn("outbox_id", dlv_cols)
                self.assertIn("subscription_id", dlv_cols)
                for forbidden in ("endpoint", "p256dh", "auth"):
                    self.assertNotIn(forbidden, dlv_cols)
                conn.close()
            finally:
                server.DB_FILE = orig_db

    def test_02_constraints_independent_delivery_and_cross_account_guard(self):
        self._clear_push_queue_tables()
        self._enable_push()
        ep1 = "https://fcm.googleapis.com/fcm/send/s1_dev1"
        ep2 = "https://fcm.googleapis.com/fcm/send/s1_dev2"
        ep_b = "https://fcm.googleapis.com/fcm/send/s1_bdev"
        _, r1 = self._req("POST", "/api/push/subscribe", {"endpoint": ep1, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_u1")
        _, r2 = self._req("POST", "/api/push/subscribe", {"endpoint": ep2, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_u1")
        _, rb = self._req("POST", "/api/push/subscribe", {"endpoint": ep_b, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_u2")
        sub1, sub2, sub_b = r1["id"], r2["id"], rb["id"]

        t0 = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)
        conn = server.get_db()
        conn.execute(
            "INSERT INTO push_delivery_outbox (id, user_id, category, dedupe_key, payload_json, status, created_at) "
            "VALUES ('ob_ind_1', 'u1', 'dm', 'dm:ind:1', '{\"title\":\"New message\"}', 'pending', ?)",
            (server._push_utc_iso(t0),),
        )
        conn.commit()
        conn.close()

        # Cross-account sub_b must be ignored; duplicate sub1 inserts only once
        inserted = server._seed_push_deliveries_for_outbox("ob_ind_1", [sub1, sub1, sub2, sub_b], now_utc=t0)
        self.assertEqual(inserted, 2)
        self.assertEqual(server._seed_push_deliveries_for_outbox("ob_ind_1", [sub1, sub2], now_utc=t0), 0)

        # Direct UNIQUE constraint rejects duplicate (outbox_id, subscription_id)
        conn = server.get_db()
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO push_deliveries (id, outbox_id, subscription_id) VALUES ('dup_dlv', 'ob_ind_1', ?)",
                (sub1,),
            )
        conn.close()

        # Claim both; mark sub1 sent and defer sub2 by 60s -> only sub2 returns after 60s
        claimed = server._claim_push_delivery_batch(outbox_id="ob_ind_1", batch_limit=10, lease_seconds=30, now_utc=t0)
        self.assertEqual(len(claimed), 2)
        by_sub = {c["subscription_id"]: c for c in claimed}
        self.assertTrue(
            server._finalize_push_delivery_claim(by_sub[sub1]["id"], by_sub[sub1]["claim_token"], "sent", last_http_status=201, now_utc=t0)
        )
        self.assertTrue(
            server._finalize_push_delivery_claim(
                by_sub[sub2]["id"],
                by_sub[sub2]["claim_token"],
                "pending",
                next_attempt_at=t0 + timedelta(seconds=60),
                last_http_status=503,
                last_error="line1\nline2 " + ("x" * 200),
                now_utc=t0,
            )
        )

        # Before 60s: nothing claimable
        self.assertEqual(server._claim_push_delivery_batch(outbox_id="ob_ind_1", now_utc=t0 + timedelta(seconds=30)), [])
        # At 60s: only sub2 is reclaimed; sub1 remains sent
        reclaimed = server._claim_push_delivery_batch(outbox_id="ob_ind_1", now_utc=t0 + timedelta(seconds=60))
        self.assertEqual([r["subscription_id"] for r in reclaimed], [sub2])
        self.assertEqual(reclaimed[0]["attempts"], 2)

        conn = server.get_db()
        s2_err = conn.execute("SELECT last_error FROM push_deliveries WHERE subscription_id = ?", (sub2,)).fetchone()[0]
        self.assertNotIn("\n", s2_err)
        self.assertLessEqual(len(s2_err), 120)
        conn.close()

        # Cross-account transfer of ep1 from u1 -> u2 must succeed and purge u1's push_deliveries row
        st_tr, r_tr = self._req("POST", "/api/push/subscribe", {"endpoint": ep1, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_u2")
        self.assertEqual(st_tr, 201, r_tr)
        self.assertNotEqual(r_tr["id"], sub1)
        conn = server.get_db()
        left_sub1 = conn.execute("SELECT COUNT(*) FROM push_deliveries WHERE subscription_id = ?", (sub1,)).fetchone()[0]
        conn.close()
        self.assertEqual(left_sub1, 0)

        # Deleting outbox row cascades remaining push_deliveries rows
        conn = server.get_db()
        conn.execute("DELETE FROM push_delivery_outbox WHERE id = 'ob_ind_1'")
        conn.commit()
        rem = conn.execute("SELECT COUNT(*) FROM push_deliveries WHERE outbox_id = 'ob_ind_1'").fetchone()[0]
        conn.close()
        self.assertEqual(rem, 0)

    def test_03_concurrent_claims_lease_expiry_and_claim_token_guard(self):
        self._clear_push_queue_tables()
        t0 = datetime(2026, 12, 31, 13, 0, tzinfo=timezone.utc)
        conn = server.get_db()
        for i in range(4):
            conn.execute(
                "INSERT INTO push_delivery_outbox (id, user_id, category, dedupe_key, payload_json, status, created_at) "
                "VALUES (?, 'u1', 'dm', ?, '{\"title\":\"New message\"}', 'pending', ?)",
                (f"ob_conc_{i}", f"dm:conc:{i}", server._push_utc_iso(t0 + timedelta(seconds=i))),
            )
        conn.commit()
        conn.close()

        barrier = threading.Barrier(4)
        results = []
        lock = threading.Lock()

        def _worker():
            barrier.wait()
            rows = server._claim_push_outbox_batch(batch_limit=4, lease_seconds=60, now_utc=t0)
            with lock:
                results.extend(r["id"] for r in rows)

        ts = [threading.Thread(target=_worker) for _ in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=10)
        self.assertEqual(sorted(results), [f"ob_conc_{i}" for i in range(4)])

        # Before lease expires: nothing claimable
        self.assertEqual(server._claim_push_outbox_batch(batch_limit=4, now_utc=t0 + timedelta(seconds=59)), [])

        # Save original claim token of ob_conc_0 before expiry
        conn = server.get_db()
        old_tok = conn.execute("SELECT claim_token FROM push_delivery_outbox WHERE id = 'ob_conc_0'").fetchone()[0]
        conn.close()

        # After lease expires: reclaimed with NEW claim token and incremented attempts
        reclaimed = server._claim_push_outbox_batch(batch_limit=4, lease_seconds=60, now_utc=t0 + timedelta(seconds=61))
        self.assertEqual(len(reclaimed), 4)
        r0 = next(r for r in reclaimed if r["id"] == "ob_conc_0")
        self.assertNotEqual(r0["claim_token"], old_tok)
        self.assertEqual(r0["attempts"], 2)

        # Stale token cannot finalize; 'processing' is rejected; winning token succeeds
        self.assertFalse(server._finalize_push_outbox_claim("ob_conc_0", old_tok, "sent", now_utc=t0 + timedelta(seconds=62)))
        self.assertFalse(server._finalize_push_outbox_claim("ob_conc_0", r0["claim_token"], "processing", now_utc=t0 + timedelta(seconds=62)))
        self.assertTrue(server._finalize_push_outbox_claim("ob_conc_0", r0["claim_token"], "sent", now_utc=t0 + timedelta(seconds=62)))

        # Second finalize with already-cleared token returns False
        self.assertFalse(server._finalize_push_outbox_claim("ob_conc_0", r0["claim_token"], "failed", now_utc=t0 + timedelta(seconds=63)))

    def test_05_strict_timestamp_normalization_and_boundaries(self):
        # UTC datetime -> canonical fixed-width UTC ISO
        self.assertEqual(
            server._push_utc_iso(datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)),
            "2026-12-31T12:00:00.000000Z",
        )
        # Offset-aware datetime (+05:30 IST -> UTC)
        ist = timezone(timedelta(hours=5, minutes=30))
        self.assertEqual(
            server._push_utc_iso(datetime(2026, 12, 31, 17, 30, 0, tzinfo=ist)),
            "2026-12-31T12:00:00.000000Z",
        )
        # Strict ISO+TZ strings normalized identically (fixes 'Z' > '.' lexical bug)
        s_whole = server._normalize_push_timestamp("2026-12-31T12:00:00Z")
        s_frac = server._normalize_push_timestamp("2026-12-31T12:00:00.500000Z")
        s_ist = server._normalize_push_timestamp("2026-12-31T17:30:00+05:30")
        self.assertEqual(s_whole, s_ist)
        self.assertLess(s_whole, s_frac)
        self.assertIsNone(server._normalize_push_timestamp(None, allow_none=True))

        # Naive datetimes, malformed/naive strings, and bad types rejected with ValueError
        for bad in (
            datetime(2026, 12, 31, 12, 0, 0),
            "",
            "   ",
            "2026-12-31T12:00:00",
            "2026-12-31 12:00:00",
            "not-a-timestamp",
            1234567890,
            True,
        ):
            with self.assertRaises(ValueError, msg=repr(bad)):
                server._push_utc_iso(bad)

        # _finalize_push_outbox_claim and _finalize_push_delivery_claim reject invalid strings/naive datetimes
        self._clear_push_queue_tables()
        self._enable_push()
        t0 = datetime(2026, 12, 31, 15, 0, tzinfo=timezone.utc)
        _, rs = self._req("POST", "/api/push/subscribe", {"endpoint": "https://fcm.googleapis.com/fcm/send/ts_norm_1", "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_u1")
        conn = server.get_db()
        conn.execute(
            "INSERT INTO push_delivery_outbox (id, user_id, category, dedupe_key, payload_json, status, created_at) "
            "VALUES ('ob_ts_1', 'u1', 'dm', 'dm:ts:1', '{}', 'pending', ?)",
            (server._push_utc_iso(t0),),
        )
        conn.commit()
        conn.close()
        server._seed_push_deliveries_for_outbox("ob_ts_1", [rs["id"]], now_utc=t0)
        ob_c = server._claim_push_outbox_batch(batch_limit=1, now_utc=t0)[0]
        dlv_c = server._claim_push_delivery_batch(outbox_id="ob_ts_1", now_utc=t0)[0]

        for bad_ts in ("", "2026-12-31T16:00:00", "bad", datetime(2026, 12, 31, 16, 0)):
            with self.assertRaises(ValueError):
                server._finalize_push_outbox_claim(ob_c["id"], ob_c["claim_token"], "pending", next_attempt_at=bad_ts, now_utc=t0)
            with self.assertRaises(ValueError):
                server._finalize_push_delivery_claim(dlv_c["id"], dlv_c["claim_token"], "pending", next_attempt_at=bad_ts, now_utc=t0)

        # Valid offset-aware string stored canonically; boundary expiry matches exactly
        self.assertTrue(
            server._finalize_push_delivery_claim(
                dlv_c["id"], dlv_c["claim_token"], "pending",
                next_attempt_at="2026-12-31T20:30:05+05:30",  # == 15:00:05Z
                now_utc=t0,
            )
        )
        self.assertEqual(server._claim_push_delivery_batch(outbox_id="ob_ts_1", now_utc=t0 + timedelta(seconds=4)), [])
        due = server._claim_push_delivery_batch(outbox_id="ob_ts_1", now_utc=t0 + timedelta(seconds=5))
        self.assertEqual(len(due), 1)
        # First sent_at preserved even if row is re-claimed and finalized again
        first_sent = datetime(2026, 12, 31, 15, 0, 6, tzinfo=timezone.utc)
        self.assertTrue(server._finalize_push_delivery_claim(due[0]["id"], due[0]["claim_token"], "sent", sent_at=first_sent, now_utc=first_sent))
        conn = server.get_db()
        conn.execute("UPDATE push_deliveries SET status = 'processing', claim_token = 'tok_re2' WHERE id = ?", (due[0]["id"],))
        conn.commit()
        conn.close()
        later_sent = datetime(2026, 12, 31, 15, 5, 0, tzinfo=timezone.utc)
        self.assertTrue(server._finalize_push_delivery_claim(due[0]["id"], "tok_re2", "sent", sent_at=later_sent, now_utc=later_sent))
        conn = server.get_db()
        stored_sent = conn.execute("SELECT sent_at FROM push_deliveries WHERE id = ?", (due[0]["id"],)).fetchone()[0]
        conn.close()
        self.assertEqual(stored_sent, "2026-12-31T15:00:06.000000Z")

    def test_06_attempt_caps_delivery_vs_outbox_lifecycle(self):
        self._clear_push_queue_tables()
        self._enable_push()
        t0 = datetime(2026, 12, 31, 16, 0, tzinfo=timezone.utc)
        _, rs = self._req("POST", "/api/push/subscribe", {"endpoint": "https://fcm.googleapis.com/fcm/send/cap_dlv_1", "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_u1")
        conn = server.get_db()
        # Outbox row already at attempts=5 (delivery cap) MUST still be claimable (< 25)!
        conn.execute(
            "INSERT INTO push_delivery_outbox (id, user_id, category, dedupe_key, payload_json, status, attempts, created_at) "
            "VALUES ('ob_mid', 'u1', 'dm', 'dm:cap:mid', '{}', 'pending', 5, ?)",
            (server._push_utc_iso(t0),),
        )
        # Outbox row at attempts=25 with expired lease MUST transition to failed and NOT be reclaimed
        conn.execute(
            "INSERT INTO push_delivery_outbox (id, user_id, category, dedupe_key, payload_json, status, attempts, claim_token, lease_expires_at, created_at) "
            "VALUES ('ob_exh', 'u1', 'dm', 'dm:cap:exh', '{}', 'processing', 25, 'tok_old', ?, ?)",
            (server._push_utc_iso(t0 - timedelta(seconds=10)), server._push_utc_iso(t0)),
        )
        conn.commit()
        conn.close()

        ob_claimed = server._claim_push_outbox_batch(batch_limit=10, lease_seconds=60, now_utc=t0)
        self.assertEqual([r["id"] for r in ob_claimed], ["ob_mid"])
        self.assertEqual(ob_claimed[0]["attempts"], 6)
        conn = server.get_db()
        exh_row = dict(conn.execute("SELECT status, claim_token, lease_expires_at, last_error FROM push_delivery_outbox WHERE id = 'ob_exh'").fetchone())
        conn.close()
        self.assertEqual(exh_row["status"], "failed")
        self.assertIsNone(exh_row["claim_token"])
        self.assertIsNone(exh_row["lease_expires_at"])
        self.assertEqual(exh_row["last_error"], "MAX_OUTBOX_CLAIMS_EXCEEDED")

        # Per-subscription delivery: recoverable at attempts=4 -> claims as 5; after lease expiry -> failed (never reclaimed)
        server._seed_push_deliveries_for_outbox("ob_mid", [rs["id"]], now_utc=t0)
        conn = server.get_db()
        conn.execute("UPDATE push_deliveries SET attempts = 4 WHERE outbox_id = 'ob_mid'")
        conn.commit()
        conn.close()

        c5 = server._claim_push_delivery_batch(outbox_id="ob_mid", lease_seconds=30, now_utc=t0)
        self.assertEqual(len(c5), 1)
        self.assertEqual(c5[0]["attempts"], 5)

        # Simulate worker crash on attempt 5; after lease expiry it must NOT reclaim and must mark failed
        after_exp = server._claim_push_delivery_batch(outbox_id="ob_mid", lease_seconds=30, now_utc=t0 + timedelta(seconds=31))
        self.assertEqual(after_exp, [])
        conn = server.get_db()
        dlv_exh = dict(conn.execute("SELECT status, claim_token, lease_expires_at, last_error FROM push_deliveries WHERE id = ?", (c5[0]["id"],)).fetchone())
        conn.close()
        self.assertEqual(dlv_exh["status"], "failed")
        self.assertIsNone(dlv_exh["claim_token"])
        self.assertIsNone(dlv_exh["lease_expires_at"])
        self.assertEqual(dlv_exh["last_error"], "MAX_ATTEMPTS_EXCEEDED")

        # Even if flipped back to 'pending' manually with attempts=5, never reclaimed
        conn = server.get_db()
        conn.execute("UPDATE push_deliveries SET status = 'pending', next_attempt_at = NULL WHERE id = ?", (c5[0]["id"],))
        conn.commit()
        conn.close()
        self.assertEqual(server._claim_push_delivery_batch(outbox_id="ob_mid", now_utc=t0 + timedelta(seconds=60)), [])

    def test_04_reaction_rate_limit_and_push_api_non_regression(self):
        # Unauthenticated /api/react still returns 401
        st_unauth, _ = self._req("POST", "/api/react", {"postId": "post_rl_1", "emoji": "🔥"})
        self.assertEqual(st_unauth, 401)

        # First 30 reactions succeed; 31st returns 429 RATE_LIMITED; other user unaffected
        for i in range(30):
            st, d = self._req("POST", "/api/react", {"postId": "post_rl_1", "emoji": "🔥"}, token="tok_u1")
            self.assertEqual(st, 200, (i, d))
        st_31, d_31 = self._req("POST", "/api/react", {"postId": "post_rl_1", "emoji": "🔥"}, token="tok_u1")
        self.assertEqual(st_31, 429, d_31)
        self.assertEqual(d_31.get("code"), "RATE_LIMITED")

        # User 3 is unaffected by User 1's rate limit
        st_u3, d_u3 = self._req("POST", "/api/react", {"postId": "post_rl_1", "emoji": "🔥"}, token="tok_u3")
        self.assertEqual(st_u3, 200, d_u3)

        # Existing push subscription/prefs APIs + delete-account cleanup of push_deliveries
        self._enable_push()
        ep_del = "https://fcm.googleapis.com/fcm/send/s1_del_dev"
        st_sub, r_sub = self._req("POST", "/api/push/subscribe", {"endpoint": ep_del, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_del")
        self.assertEqual(st_sub, 201)
        st_pr, r_pr = self._req("GET", "/api/push/preferences", token="tok_del")
        self.assertEqual(st_pr, 200)
        self.assertIs(r_pr["activeForCurrentSession"], True)
        conn = server.get_db()
        conn.execute(
            "INSERT INTO push_delivery_outbox (id, user_id, category, dedupe_key, payload_json) "
            "VALUES ('ob_del_s1', 'u_del', 'dm', 'dm:del:s1', '{\"title\":\"New message\"}')"
        )
        conn.commit()
        conn.close()
        self.assertEqual(server._seed_push_deliveries_for_outbox("ob_del_s1", [r_sub["id"]]), 1)

        st_d, _ = self._req("POST", "/api/user/delete-account", {"password": self.pw, "confirmation": "DELETE"}, token="tok_del")
        self.assertEqual(st_d, 200)
        conn = server.get_db()
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM push_deliveries WHERE subscription_id = ?", (r_sub["id"],)).fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM push_delivery_outbox WHERE user_id = 'u_del'").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM push_subscriptions WHERE user_id = 'u_del'").fetchone()[0], 0)
        conn.close()

    def test_07_bounded_stale_expiration_drains_across_calls(self):
        self._clear_push_queue_tables()
        t0 = datetime(2026, 12, 31, 17, 0, tzinfo=timezone.utc)
        exp_iso = server._push_utc_iso(t0 - timedelta(seconds=10))
        created_iso = server._push_utc_iso(t0 - timedelta(seconds=60))
        bound = server._PUSH_EXPIRE_BATCH_LIMIT
        total_expired = bound * 2 + 17  # e.g., 117 -> 50, 50, 17

        conn = server.get_db()
        for i in range(total_expired):
            conn.execute(
                "INSERT INTO push_delivery_outbox (id, user_id, category, dedupe_key, payload_json, status, attempts, claim_token, lease_expires_at, created_at) "
                "VALUES (?, 'u1', 'dm', ?, '{}', 'processing', 25, ?, ?, ?)",
                (f"ob_bnd_exp_{i:03d}", f"dm:bnd:exp:{i}", f"tok_{i}", exp_iso, created_iso),
            )
        for i in range(2):
            conn.execute(
                "INSERT INTO push_delivery_outbox (id, user_id, category, dedupe_key, payload_json, status, attempts, created_at) "
                "VALUES (?, 'u1', 'dm', ?, '{}', 'pending', 1, ?)",
                (f"ob_bnd_rec_{i}", f"dm:bnd:rec:{i}", created_iso),
            )
        conn.commit()
        conn.close()

        # Call 1 expires exactly `bound` rows in id order and still claims recoverable rows
        c1 = server._claim_push_outbox_batch(batch_limit=10, lease_seconds=60, now_utc=t0)
        self.assertEqual(sorted(r["id"] for r in c1), ["ob_bnd_rec_0", "ob_bnd_rec_1"])
        conn = server.get_db()
        rem1 = conn.execute("SELECT COUNT(*) FROM push_delivery_outbox WHERE id LIKE 'ob_bnd_exp_%' AND status = 'processing'").fetchone()[0]
        fail1 = conn.execute("SELECT COUNT(*) FROM push_delivery_outbox WHERE id LIKE 'ob_bnd_exp_%' AND status = 'failed'").fetchone()[0]
        conn.close()
        self.assertEqual(fail1, bound)
        self.assertEqual(rem1, total_expired - bound)

        # Call 2 expires next `bound` rows
        self.assertEqual(server._claim_push_outbox_batch(batch_limit=10, lease_seconds=60, now_utc=t0), [])
        conn = server.get_db()
        rem2 = conn.execute("SELECT COUNT(*) FROM push_delivery_outbox WHERE id LIKE 'ob_bnd_exp_%' AND status = 'processing'").fetchone()[0]
        fail2 = conn.execute("SELECT COUNT(*) FROM push_delivery_outbox WHERE id LIKE 'ob_bnd_exp_%' AND status = 'failed'").fetchone()[0]
        conn.close()
        self.assertEqual(fail2, bound * 2)
        self.assertEqual(rem2, total_expired - bound * 2)

        # Call 3 drains the remaining expired rows; none stranded
        self.assertEqual(server._claim_push_outbox_batch(batch_limit=10, lease_seconds=60, now_utc=t0), [])
        conn = server.get_db()
        rem3 = conn.execute("SELECT COUNT(*) FROM push_delivery_outbox WHERE id LIKE 'ob_bnd_exp_%' AND status = 'processing'").fetchone()[0]
        bad3 = conn.execute(
            "SELECT COUNT(*) FROM push_delivery_outbox "
            "WHERE id LIKE 'ob_bnd_exp_%' AND (status != 'failed' OR claim_token IS NOT NULL OR lease_expires_at IS NOT NULL OR last_error != 'MAX_OUTBOX_CLAIMS_EXCEEDED')"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(rem3, 0)
        self.assertEqual(bad3, 0)

        # Now verify bounded stale expiration on push_deliveries across 3 calls
        conn = server.get_db()
        conn.execute(
            "INSERT INTO push_delivery_outbox (id, user_id, category, dedupe_key, payload_json, status, created_at) "
            "VALUES ('ob_dlv_bnd', 'u1', 'dm', 'dm:dlv:bnd', '{}', 'processing', ?)",
            (created_iso,),
        )
        for i in range(total_expired + 2):
            conn.execute(
                "INSERT INTO push_subscriptions (id, user_id, session_id, endpoint, p256dh, auth, is_active) "
                "VALUES (?, 'u1', 's1', ?, ?, ?, 1)",
                (f"sub_bnd_{i:03d}", f"https://fcm.googleapis.com/fcm/send/bnd_{i}", VALID_P256DH, VALID_AUTH),
            )
        for i in range(total_expired):
            conn.execute(
                "INSERT INTO push_deliveries (id, outbox_id, subscription_id, status, attempts, claim_token, lease_expires_at, created_at) "
                "VALUES (?, 'ob_dlv_bnd', ?, 'processing', 5, ?, ?, ?)",
                (f"dlv_bnd_exp_{i:03d}", f"sub_bnd_{i:03d}", f"dtok_{i}", exp_iso, created_iso),
            )
        for i in range(2):
            conn.execute(
                "INSERT INTO push_deliveries (id, outbox_id, subscription_id, status, attempts, created_at) "
                "VALUES (?, 'ob_dlv_bnd', ?, 'pending', 1, ?)",
                (f"dlv_bnd_rec_{i}", f"sub_bnd_{total_expired + i:03d}", created_iso),
            )
        conn.commit()
        conn.close()

        dc1 = server._claim_push_delivery_batch(outbox_id="ob_dlv_bnd", batch_limit=20, lease_seconds=60, now_utc=t0)
        self.assertEqual(sorted(r["id"] for r in dc1), ["dlv_bnd_rec_0", "dlv_bnd_rec_1"])
        conn = server.get_db()
        drem1 = conn.execute("SELECT COUNT(*) FROM push_deliveries WHERE id LIKE 'dlv_bnd_exp_%' AND status = 'processing'").fetchone()[0]
        dfail1 = conn.execute("SELECT COUNT(*) FROM push_deliveries WHERE id LIKE 'dlv_bnd_exp_%' AND status = 'failed'").fetchone()[0]
        conn.close()
        self.assertEqual(dfail1, bound)
        self.assertEqual(drem1, total_expired - bound)

        self.assertEqual(server._claim_push_delivery_batch(outbox_id="ob_dlv_bnd", batch_limit=20, lease_seconds=60, now_utc=t0), [])
        conn = server.get_db()
        drem2 = conn.execute("SELECT COUNT(*) FROM push_deliveries WHERE id LIKE 'dlv_bnd_exp_%' AND status = 'processing'").fetchone()[0]
        conn.close()
        self.assertEqual(drem2, total_expired - bound * 2)

        self.assertEqual(server._claim_push_delivery_batch(outbox_id="ob_dlv_bnd", batch_limit=20, lease_seconds=60, now_utc=t0), [])
        conn = server.get_db()
        drem3 = conn.execute("SELECT COUNT(*) FROM push_deliveries WHERE id LIKE 'dlv_bnd_exp_%' AND status = 'processing'").fetchone()[0]
        dbad3 = conn.execute(
            "SELECT COUNT(*) FROM push_deliveries "
            "WHERE id LIKE 'dlv_bnd_exp_%' AND (status != 'failed' OR claim_token IS NOT NULL OR lease_expires_at IS NOT NULL OR last_error != 'MAX_ATTEMPTS_EXCEEDED')"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(drem3, 0)
        self.assertEqual(dbad3, 0)

    def test_08_empty_outbox_id_does_not_widen_scope(self):
        self._clear_push_queue_tables()
        t0 = datetime(2026, 12, 31, 17, 30, tzinfo=timezone.utc)
        exp_iso = server._push_utc_iso(t0 - timedelta(seconds=10))
        created_iso = server._push_utc_iso(t0 - timedelta(seconds=60))

        conn = server.get_db()
        for oid in ("ob_sc_a", "ob_sc_b"):
            conn.execute(
                "INSERT INTO push_delivery_outbox (id, user_id, category, dedupe_key, payload_json, status, created_at) "
                "VALUES (?, 'u1', 'dm', ?, '{}', 'processing', ?)",
                (oid, f"dm:sc:{oid}", created_iso),
            )
        for sid in ("sub_sc_a1", "sub_sc_a2", "sub_sc_b1", "sub_sc_b2"):
            conn.execute(
                "INSERT INTO push_subscriptions (id, user_id, session_id, endpoint, p256dh, auth, is_active) "
                "VALUES (?, 'u1', 's1', ?, ?, ?, 1)",
                (sid, f"https://fcm.googleapis.com/fcm/send/{sid}", VALID_P256DH, VALID_AUTH),
            )
        conn.execute(
            "INSERT INTO push_deliveries (id, outbox_id, subscription_id, status, attempts, created_at) "
            "VALUES ('dlv_sc_a_rec', 'ob_sc_a', 'sub_sc_a1', 'pending', 0, ?)",
            (created_iso,),
        )
        conn.execute(
            "INSERT INTO push_deliveries (id, outbox_id, subscription_id, status, attempts, claim_token, lease_expires_at, created_at) "
            "VALUES ('dlv_sc_a_exp', 'ob_sc_a', 'sub_sc_a2', 'processing', 5, 'tok_a', ?, ?)",
            (exp_iso, created_iso),
        )
        conn.execute(
            "INSERT INTO push_deliveries (id, outbox_id, subscription_id, status, attempts, created_at) "
            "VALUES ('dlv_sc_b_rec', 'ob_sc_b', 'sub_sc_b1', 'pending', 0, ?)",
            (created_iso,),
        )
        conn.execute(
            "INSERT INTO push_deliveries (id, outbox_id, subscription_id, status, attempts, claim_token, lease_expires_at, created_at) "
            "VALUES ('dlv_sc_b_exp', 'ob_sc_b', 'sub_sc_b2', 'processing', 5, 'tok_b', ?, ?)",
            (exp_iso, created_iso),
        )
        conn.commit()
        conn.close()

        # Invalid now_utc still fails validation even when outbox_id is empty
        with self.assertRaises(ValueError):
            server._claim_push_delivery_batch(outbox_id="", now_utc=datetime(2026, 12, 31, 17, 30))

        # Empty or whitespace-only outbox_id must NOT claim or expire rows from any outbox
        for empty_oid in ("", "   ", "\t\n"):
            self.assertEqual(server._claim_push_delivery_batch(outbox_id=empty_oid, batch_limit=20, now_utc=t0), [])
        conn = server.get_db()
        states = {r[0]: r[1] for r in conn.execute("SELECT id, status FROM push_deliveries").fetchall()}
        conn.close()
        self.assertEqual(
            states,
            {
                "dlv_sc_a_rec": "pending",
                "dlv_sc_a_exp": "processing",
                "dlv_sc_b_rec": "pending",
                "dlv_sc_b_exp": "processing",
            },
        )

        # Valid scoped call only touches ob_sc_a
        scoped = server._claim_push_delivery_batch(outbox_id="ob_sc_a", batch_limit=20, now_utc=t0)
        self.assertEqual([r["id"] for r in scoped], ["dlv_sc_a_rec"])
        conn = server.get_db()
        states_after_a = {r[0]: r[1] for r in conn.execute("SELECT id, status FROM push_deliveries").fetchall()}
        conn.close()
        self.assertEqual(
            states_after_a,
            {
                "dlv_sc_a_rec": "processing",
                "dlv_sc_a_exp": "failed",
                "dlv_sc_b_rec": "pending",
                "dlv_sc_b_exp": "processing",
            },
        )

        # Global scope (None) claims/expires remaining rows in ob_sc_b
        glob = server._claim_push_delivery_batch(outbox_id=None, batch_limit=20, now_utc=t0)
        self.assertEqual([r["id"] for r in glob], ["dlv_sc_b_rec"])
        conn = server.get_db()
        states_after_g = {r[0]: r[1] for r in conn.execute("SELECT id, status FROM push_deliveries").fetchall()}
        conn.close()
        self.assertEqual(
            states_after_g,
            {
                "dlv_sc_a_rec": "processing",
                "dlv_sc_a_exp": "failed",
                "dlv_sc_b_rec": "processing",
                "dlv_sc_b_exp": "failed",
            },
        )


if __name__ == "__main__":
    unittest.main()
