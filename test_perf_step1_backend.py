#!/usr/bin/env python3
"""Regression tests for Step 1 backend optimizations in server.py.

Covers:
1. get_current_user() last_active DB write throttling within _LAST_ACTIVE_THROTTLE_SECONDS,
   stale/missing refresh, and explicit force_last_active=True on /api/auth/ping.
2. Batched SQL queries (piecewise-linear O(N/200 + N/500) chunking) on
   /api/chat/conversations and /api/chat/connections, preserving blocked/banned
   exclusion, unread counts, moment campus previews, is_online accuracy, and
   mixed-timestamp ordering for >=20 messages.
3. Optional Accept-Encoding: gzip compression on eligible JSON APIs, SPA shell (/),
   and static JS/CSS bundles with BREACH exclusions on sensitive auth/admin/account/
   credential JSON responses, multi-header Accept-Encoding negotiation, distinct gzip
   ETags, HEAD + 304 conditional GET, and keep-alive header isolation.
"""

import glob
import gzip
import http.client
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import urlparse

import release_identity
import server


ROOT = os.path.dirname(os.path.abspath(__file__))


class _CountingConnectionProxy:
    """Delegate DB calls to real SQLite connection while counting execute() calls."""

    def __init__(self, real_conn, counter):
        self._conn = real_conn
        self._counter = counter

    def cursor(self):
        return _CountingCursorProxy(self._conn.cursor(), self._counter)

    def execute(self, sql, params=None):
        self._counter.append(sql.strip())
        if params is None:
            return self._conn.execute(sql)
        return self._conn.execute(sql, params)

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        return self._conn.close()

    def __getattr__(self, name):
        return getattr(self._conn, name)


class _CountingCursorProxy:
    def __init__(self, real_cursor, counter):
        self._cursor = real_cursor
        self._counter = counter

    def execute(self, sql, params=None):
        self._counter.append(sql.strip())
        if params is None:
            return self._cursor.execute(sql)
        return self._cursor.execute(sql, params)

    def executemany(self, sql, seq):
        self._counter.append(sql.strip())
        return self._cursor.executemany(sql, seq)

    def __getattr__(self, name):
        return getattr(self._cursor, name)


def _seed_large_chunking_fixture(db_conn, me_id="u_chk_me", me_tok="tok_chk_me"):
    """Seed >=260 conversation partners (>200) and >=560 friendships (>500) with edge cases."""
    now_naive = datetime.now()
    db_conn.execute(
        "INSERT INTO users (id, email, handle, name, password_hash, salt, role, account_status, email_verified, is_onboarded, campus, last_active) "
        "VALUES (?, ?, ?, ?, 'h', 's', 'user', 'active', 1, 1, 'North City', ?)",
        (me_id, f"{me_id}@example.test", me_id, "Chunk Viewer", (now_naive - timedelta(seconds=5)).isoformat()),
    )
    db_conn.execute(
        "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, '2999-01-01T00:00:00Z')",
        (f"sess_{me_id}", me_id, me_tok),
    )

    total_candidates = 560
    blocked_out = {"u_chk_p0255", "u_chk_p0550"}
    blocked_in = {"u_chk_p0256", "u_chk_p0551"}
    banned_ids = {"u_chk_p0257", "u_chk_p0552"}
    empty_chat_ids = {f"u_chk_p{i:04d}" for i in range(261, total_candidates + 1)}

    for idx in range(1, total_candidates + 1):
        uid = f"u_chk_p{idx:04d}"
        is_banned = uid in banned_ids
        role = "banned" if is_banned else "user"
        status = "banned" if is_banned else "active"
        la = (now_naive - timedelta(seconds=10)).isoformat() if idx % 2 == 1 else (
            now_naive - timedelta(minutes=10)
        ).isoformat()
        db_conn.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, role, account_status, email_verified, is_onboarded, campus, last_active) "
            "VALUES (?, ?, ?, ?, 'h', 's', ?, ?, 1, 1, 'North City', ?)",
            (uid, f"{uid}@example.test", f"chk_p{idx}", f"Chunk Peer {idx}", role, status, la),
        )
        db_conn.execute(
            "INSERT INTO friendships (id, user_id, friend_id, status) VALUES (?, ?, ?, 'accepted')",
            (f"fr_chk_{idx}", me_id, uid),
        )

    for b_i, bid in enumerate(sorted(blocked_out), 1):
        db_conn.execute(
            "INSERT INTO blocks (id, user_id, blocked_user_id) VALUES (?, ?, ?)",
            (f"blk_chk_out_{b_i}", me_id, bid),
        )
    for b_i, bid in enumerate(sorted(blocked_in), 1):
        db_conn.execute(
            "INSERT INTO blocks (id, user_id, blocked_user_id) VALUES (?, ?, ?)",
            (f"blk_chk_in_{b_i}", bid, me_id),
        )

    db_conn.execute(
        "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, caption, campus, circle) "
        "VALUES ('post_chk_1', 'u_chk_p0002', 'Chunk Peer 2', 'chk_p2', '/uploads/a.jpg', '/uploads/b.jpg', 'Quad sunset', 'Central Lawn', 'campus')"
    )

    base = datetime(2033, 4, 1, 10, 0, 0, tzinfo=timezone.utc)
    for idx in range(1, 261):
        pid = f"u_chk_p{idx:04d}"
        if idx == 1:
            for k in range(22):
                db_conn.execute(
                    "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type) VALUES (?, ?, ?, ?, ?, 'text')",
                    (f"m_chk_1_{k}", pid, me_id, f"T msg {k}", f"2033-04-01T09:00:{k:02d}.000000Z"),
                )
            db_conn.execute(
                "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type) VALUES (?, ?, ?, ?, ?, 'text')",
                ("m_chk_1_space", pid, me_id, "Newest space msg", "2033-04-01 09:05:00.141077+00"),
            )
        elif idx == 2:
            ts = (base + timedelta(seconds=idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
            db_conn.execute(
                "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type, moment_id) VALUES (?, ?, ?, '', ?, 'moment', 'post_chk_1')",
                ("m_chk_2_moment", pid, me_id, ts),
            )
        elif idx == 3:
            ts = (base + timedelta(seconds=idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
            db_conn.execute(
                "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type) VALUES (?, ?, ?, '', ?, 'photo')",
                ("m_chk_3_photo", pid, me_id, ts),
            )
        else:
            ts1 = (base + timedelta(seconds=idx * 10)).strftime("%Y-%m-%dT%H:%M:%SZ")
            ts2 = (base + timedelta(seconds=idx * 10 + 1)).strftime("%Y-%m-%dT%H:%M:%SZ")
            db_conn.execute(
                "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, read_at, message_type) VALUES (?, ?, ?, ?, ?, ?, 'text')",
                (f"m_chk_{idx}_a", pid, me_id, f"Read {idx}", ts1, ts1),
            )
            db_conn.execute(
                "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type) VALUES (?, ?, ?, ?, ?, 'text')",
                (f"m_chk_{idx}_b", pid, me_id, f"Unread {idx}", ts2),
            )
    db_conn.commit()
    return {
        "total_candidates": total_candidates,
        "excluded_convo": blocked_out | blocked_in | banned_ids,
        "excluded_conn": blocked_out | blocked_in | banned_ids,
        "empty_chat_ids": empty_chat_ids,
    }


class _AuditSensitivityProbeHandler(server.KandidHandler):
    """Test subclass probing direct send_json behavior on credential-bearing payloads."""

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in (
            "/api/custom/edge-session-result",
            "/api/feed/../me",
            "/api/me/",
            "/api/admin/auth/2fa-setup",
            "/api/internal/health",
        ):
            return self.send_json(
                200,
                {
                    "success": True,
                    "token": "tok_sensitive_" + ("a" * 32),
                    "secret": "totp_secret_" + ("b" * 24),
                    "cloudinary_api_secret": "cloud_sec_" + ("c" * 24),
                    "backup_codes": [f"BC-{i:04d}-XY" for i in range(8)],
                    "padding": "z" * 1200,
                },
            )
        return super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path in (
            "/api/register",
            "/api/onboarding/complete",
            "/api/auth/verify-reset-otp",
            "/api/admin/auth/backup-codes/generate",
        ):
            return self.send_json(
                200,
                {
                    "success": True,
                    "token": "tok_probe_" + ("t" * 32),
                    "reset_token": "prt_probe_" + ("r" * 32),
                    "codes": [f"CODE-{i:04d}" for i in range(8)],
                    "note": "padding_" + ("p" * 1200),
                },
            )
        return super().do_POST()


class Step1BackendOptimizationsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_state = (
            server.DB_FILE,
            server.DATABASE_URL,
            server.ENVIRONMENT,
            server.APP_URL,
        )
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_step1_perf_")
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "step1_perf.db")
        server.ENVIRONMENT = "production"
        server.APP_URL = "https://kindid.in"
        server.init_db()

        conn = sqlite3.connect(server.DB_FILE)
        conn.row_factory = sqlite3.Row
        cls.main_uid = "u_perf_main"
        cls.main_tok = "tok_perf_main"
        users = [(cls.main_uid, "perfmain@example.test", "perfmain", "Perf Main", "user", "active", None)]
        for idx in range(1, 13):
            uid = f"u_perf_p{idx}"
            role = "banned" if idx == 12 else "user"
            status = "banned" if idx == 12 else "active"
            recent = (datetime.now() - timedelta(seconds=10)).isoformat() if idx % 2 == 1 else (
                datetime.now() - timedelta(minutes=10)
            ).isoformat()
            users.append((uid, f"{uid}@example.test", f"perf_p{idx}", f"Partner {idx}", role, status, recent))

        for uid, email, handle, name, role, status, la in users:
            conn.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt, role, account_status, email_verified, is_onboarded, campus, last_active) "
                "VALUES (?, ?, ?, ?, 'h', 's', ?, ?, 1, 1, 'North City', ?)",
                (uid, email, handle, name, role, status, la),
            )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, '2999-01-01T00:00:00Z')",
            ("sess_perf_main", cls.main_uid, cls.main_tok),
        )

        # Blocks: partner 10 blocked by main, partner 11 blocked main
        conn.execute(
            "INSERT INTO blocks (id, user_id, blocked_user_id) VALUES ('blk_1', ?, 'u_perf_p10')",
            (cls.main_uid,),
        )
        conn.execute(
            "INSERT INTO blocks (id, user_id, blocked_user_id) VALUES ('blk_2', 'u_perf_p11', ?)",
            (cls.main_uid,),
        )

        # Friendships for connections test (partners 1..11, where 10/11 are blocked)
        for idx in range(1, 12):
            conn.execute(
                "INSERT INTO friendships (id, user_id, friend_id, status) VALUES (?, ?, ?, 'accepted')",
                (f"fr_perf_{idx}", cls.main_uid, f"u_perf_p{idx}"),
            )

        # Post for moment preview enrichment
        conn.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, caption, campus, circle) "
            "VALUES ('post_perf_1', 'u_perf_p2', 'Partner 2', 'perf_p2', '/uploads/a.jpg', '/uploads/b.jpg', 'Campus sunset', 'Engineering Quad', 'campus')"
        )

        # Conversations with partners 1..12
        base_dt = datetime(2032, 1, 10, 10, 0, 0, tzinfo=timezone.utc)
        for idx in range(1, 13):
            pid = f"u_perf_p{idx}"
            if idx == 1:
                # 25 'T' messages plus newer space-separated PG-style timestamp
                for m_i in range(25):
                    ts = f"2032-01-10T09:00:{m_i:02d}.000000Z"
                    conn.execute(
                        "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type) VALUES (?, ?, ?, ?, ?, 'text')",
                        (f"msg_p1_{m_i}", pid, cls.main_uid, f"T-msg {m_i}", ts),
                    )
                conn.execute(
                    "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type) VALUES (?, ?, ?, ?, ?, 'text')",
                    ("msg_p1_space_newest", pid, cls.main_uid, "Space-separated newest", "2032-01-10 09:05:00.141077+00"),
                )
            elif idx == 2:
                ts = (base_dt + timedelta(minutes=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
                conn.execute(
                    "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type, moment_id) "
                    "VALUES (?, ?, ?, '', ?, 'moment', 'post_perf_1')",
                    ("msg_p2_moment", pid, cls.main_uid, ts),
                )
            elif idx == 3:
                ts = (base_dt + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
                conn.execute(
                    "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type) "
                    "VALUES (?, ?, ?, '', ?, 'photo')",
                    ("msg_p3_photo", pid, cls.main_uid, ts),
                )
            else:
                ts = (base_dt + timedelta(minutes=idx)).strftime("%Y-%m-%dT%H:%M:%SZ")
                conn.execute(
                    "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type) "
                    "VALUES (?, ?, ?, ?, ?, 'text')",
                    (f"msg_p{idx}_1", pid, cls.main_uid, f"Hello from {idx}", ts),
                )
        conn.commit()
        conn.close()

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.KandidHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        finally:
            server.DB_FILE, server.DATABASE_URL, server.ENVIRONMENT, server.APP_URL = cls._orig_state
            shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def _raw_http(self, method, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, headers=headers or {})
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, dict((k.lower(), v) for k, v in resp.getheaders()), body
        finally:
            conn.close()

    # ---------------- 1. last_active write throttle ----------------
    def test_01_last_active_write_throttled_and_ping_forced(self):
        # Reset last_active to NULL -> first authenticated call MUST update last_active
        conn = sqlite3.connect(server.DB_FILE)
        conn.execute("UPDATE users SET last_active = NULL WHERE id = ?", (self.main_uid,))
        conn.commit()
        conn.close()

        recorded_sql = []
        orig_get_db = server.get_db

        def counting_get_db():
            return _CountingConnectionProxy(orig_get_db(), recorded_sql)

        with patch.object(server, "get_db", side_effect=counting_get_db):
            user1 = server.get_current_user({"Authorization": f"Bearer {self.main_tok}"})
        self.assertIsNotNone(user1)
        update_count_1 = sum(1 for q in recorded_sql if "UPDATE users SET last_active" in q)
        self.assertEqual(update_count_1, 1, f"Expected initial UPDATE last_active, got: {recorded_sql}")

        # Second call inside throttle window (< 30s) MUST NOT execute UPDATE users SET last_active
        recorded_sql.clear()
        with patch.object(server, "get_db", side_effect=counting_get_db):
            user2 = server.get_current_user({"Authorization": f"Bearer {self.main_tok}"})
        self.assertIsNotNone(user2)
        update_count_2 = sum(1 for q in recorded_sql if "UPDATE users SET last_active" in q)
        self.assertEqual(update_count_2, 0, f"Expected throttled skip, got: {recorded_sql}")

        # Stale last_active (> 30s) MUST trigger refresh again
        stale_ts = (datetime.now() - timedelta(seconds=server._LAST_ACTIVE_THROTTLE_SECONDS + 5)).isoformat()
        conn = sqlite3.connect(server.DB_FILE)
        conn.execute("UPDATE users SET last_active = ? WHERE id = ?", (stale_ts, self.main_uid))
        conn.commit()
        conn.close()

        recorded_sql.clear()
        with patch.object(server, "get_db", side_effect=counting_get_db):
            user3 = server.get_current_user({"Authorization": f"Bearer {self.main_tok}"})
        self.assertIsNotNone(user3)
        self.assertEqual(sum(1 for q in recorded_sql if "UPDATE users SET last_active" in q), 1)

        # Explicit /api/auth/ping ALWAYS refreshes last_active via force_last_active=True
        recorded_sql.clear()
        with patch.object(server, "get_db", side_effect=counting_get_db):
            status, _hdrs, raw = self._raw_http(
                "GET",
                "/api/auth/ping",
                headers={"Authorization": f"Bearer {self.main_tok}"},
            )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(raw.decode("utf-8")).get("online"))
        self.assertEqual(sum(1 for q in recorded_sql if "UPDATE users SET last_active" in q), 1)

    # ---------------- 2. N+1 batching on chat conversations & connections ----------------
    def test_02_chat_conversations_uses_constant_batched_queries(self):
        recorded_sql = []
        orig_get_db = server.get_db

        def counting_get_db():
            return _CountingConnectionProxy(orig_get_db(), recorded_sql)

        with patch.object(server, "get_db", side_effect=counting_get_db):
            status, _hdrs, raw = self._raw_http(
                "GET",
                "/api/chat/conversations",
                headers={"Authorization": f"Bearer {self.main_tok}"},
            )
        self.assertEqual(status, 200)
        payload = json.loads(raw.decode("utf-8"))
        convos = payload["conversations"]

        # Partners 10 & 11 are blocked, partner 12 is banned -> exactly partners 1..9 remain
        returned_ids = [c["participant"]["id"] for c in convos]
        self.assertEqual(len(returned_ids), 9)
        for excluded in ("u_perf_p10", "u_perf_p11", "u_perf_p12"):
            self.assertNotIn(excluded, returned_ids)

        by_id = {c["participant"]["id"]: c for c in convos}
        self.assertEqual(by_id["u_perf_p1"]["last_message"]["id"], "msg_p1_space_newest")
        self.assertEqual(by_id["u_perf_p1"]["unread_count"], 26)
        self.assertTrue(by_id["u_perf_p1"]["is_online"])
        self.assertEqual(by_id["u_perf_p2"]["last_message"]["preview"], "Shared a Moment · Engineering Quad")
        self.assertFalse(by_id["u_perf_p2"]["is_online"])
        self.assertEqual(by_id["u_perf_p3"]["last_message"]["preview"], "Sent a photo")

        # SQL statement count stays batched / constant for N <= 200 (far below N*5).
        self.assertLessEqual(
            len(recorded_sql),
            10,
            f"Expected batched SQL statements for 12 partners, ran {len(recorded_sql)}: {recorded_sql}",
        )

    def test_03_chat_connections_uses_constant_batched_queries(self):
        recorded_sql = []
        orig_get_db = server.get_db

        def counting_get_db():
            return _CountingConnectionProxy(orig_get_db(), recorded_sql)

        with patch.object(server, "get_db", side_effect=counting_get_db):
            status, _hdrs, raw = self._raw_http(
                "GET",
                "/api/chat/connections",
                headers={"Authorization": f"Bearer {self.main_tok}"},
            )
        self.assertEqual(status, 200)
        conns = json.loads(raw.decode("utf-8"))["connections"]
        ids = [c["id"] for c in conns]
        self.assertEqual(len(ids), 9)
        self.assertNotIn("u_perf_p10", ids)
        self.assertNotIn("u_perf_p11", ids)
        self.assertLessEqual(
            len(recorded_sql),
            6,
            f"Expected batched SQL queries for connections, ran {len(recorded_sql)}: {recorded_sql}",
        )

    # ---------------- 3. Gzip compression, ETag, Vary & keep-alive ----------------
    def test_04_gzip_compression_and_conditional_304_semantics(self):
        # Large JSON endpoint with Accept-Encoding: gzip -> gzipped + Vary includes Accept-Encoding
        s_gz, h_gz, b_gz = self._raw_http(
            "GET",
            "/api/chat/conversations",
            headers={
                "Authorization": f"Bearer {self.main_tok}",
                "Origin": "https://kindid.in",
                "Accept-Encoding": "gzip, deflate, br",
            },
        )
        self.assertEqual(s_gz, 200)
        self.assertEqual(h_gz.get("content-encoding"), "gzip")
        self.assertEqual(h_gz.get("vary"), "Origin, Accept-Encoding")
        decoded = json.loads(gzip.decompress(b_gz).decode("utf-8"))
        self.assertEqual(len(decoded["conversations"]), 9)

        # Small JSON (< 1024 B) or gzip;q=0 -> uncompressed
        s_sm, h_sm, b_sm = self._raw_http(
            "GET",
            "/api/auth/ping",
            headers={"Authorization": f"Bearer {self.main_tok}", "Accept-Encoding": "gzip"},
        )
        self.assertEqual(s_sm, 200)
        self.assertIsNone(h_sm.get("content-encoding"))
        self.assertTrue(json.loads(b_sm.decode("utf-8"))["online"])

        s_q0, h_q0, b_q0 = self._raw_http(
            "GET",
            "/api/chat/conversations",
            headers={
                "Authorization": f"Bearer {self.main_tok}",
                "Origin": "https://kindid.in",
                "Accept-Encoding": "gzip;q=0",
            },
        )
        self.assertEqual(s_q0, 200)
        self.assertIsNone(h_q0.get("content-encoding"))
        self.assertEqual(h_q0.get("vary"), "Origin")
        self.assertEqual(len(json.loads(b_q0.decode("utf-8"))["conversations"]), 9)

        # Static versioned JS bundle compressed with distinct gzip ETag + 304 on If-None-Match
        ver = release_identity.get_asset_version(os.path.join(ROOT, "app_core.js"))
        js_path = f"/app_core.js?v={ver}"
        s_js, h_js, b_js = self._raw_http("GET", js_path, headers={"Accept-Encoding": "gzip"})
        self.assertEqual(s_js, 200)
        self.assertEqual(h_js.get("content-encoding"), "gzip")
        self.assertEqual(h_js.get("vary"), "Accept-Encoding")
        gz_etag = h_js.get("etag", "")
        self.assertTrue(gz_etag.endswith('-gzip"'), gz_etag)
        with open(os.path.join(ROOT, "app_core.js"), "rb") as fh:
            raw_js = fh.read()
        self.assertEqual(gzip.decompress(b_js), raw_js)
        self.assertLess(len(b_js), len(raw_js) // 2)

        s_js_304, h_js_304, b_js_304 = self._raw_http(
            "GET",
            js_path,
            headers={"Accept-Encoding": "gzip", "If-None-Match": gz_etag},
        )
        self.assertEqual(s_js_304, 304)
        self.assertEqual(b_js_304, b"")
        self.assertEqual(h_js_304.get("etag"), gz_etag)
        self.assertEqual(h_js_304.get("vary"), "Accept-Encoding")

        # Keep-alive connection reuse: gzipped SPA shell followed by uncompressed /robots.txt must not leak headers
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", "/", headers={"Origin": "https://kindid.in", "Accept-Encoding": "gzip", "Connection": "keep-alive"})
            r1 = conn.getresponse()
            b1 = r1.read()
            self.assertEqual(r1.status, 200)
            self.assertEqual(r1.getheader("Content-Encoding"), "gzip")
            self.assertEqual(r1.getheader("Vary"), "Origin, Accept-Encoding")
            self.assertIn(b"<!DOCTYPE html", gzip.decompress(b1)[:200])

            conn.request("GET", "/favicon.svg", headers={"Connection": "close"})
            r2 = conn.getresponse()
            r2.read()
            self.assertEqual(r2.status, 200)
            self.assertIsNone(r2.getheader("Content-Encoding"))
            self.assertIsNone(r2.getheader("Vary"))
        finally:
            conn.close()

    # ---------------- 4. Security exclusions, multi-header Accept-Encoding, HEAD & large chunking ----------------
    def test_05_sensitive_responses_excluded_from_gzip(self):
        pw_hash, salt = server.hash_password("CorrectPass123!")
        conn = server.get_db()
        try:
            long_bio = "श्याम वर्मा " * 15
            conn.execute(
                "INSERT OR REPLACE INTO users (id, email, handle, name, password_hash, salt, role, account_status, email_verified, is_onboarded, campus, bio, avatar_url, cover_url, location_city, vibe) "
                "VALUES ('u_sec_login', 'seclogin@example.test', 'seclogin', 'Security User', ?, ?, 'user', 'active', 1, 1, 'North City Community Campus', ?, ?, ?, 'Supaul, Bihar', 'Authentic Creator Vibe')",
                (
                    pw_hash,
                    salt,
                    long_bio,
                    "https://res.cloudinary.com/demo/image/upload/v1/kandid/avatars/" + ("a" * 80) + ".jpg",
                    "https://res.cloudinary.com/demo/image/upload/v1/kandid/covers/" + ("c" * 80) + ".jpg",
                ),
            )
            conn.execute(
                "INSERT OR REPLACE INTO sessions (id, user_id, token, expires_at) VALUES ('sess_sec_1', 'u_sec_login', 'tok_sec_login_1', '2999-01-01T00:00:00Z')"
            )
            conn.execute(
                "INSERT OR REPLACE INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, caption, campus, circle, created_at) "
                "VALUES ('post_sec_today', 'u_sec_login', 'Security User', 'seclogin', '/uploads/main.jpg', '/uploads/pip.jpg', ?, 'North City', 'campus', ?)",
                ("Today caption " + ("x" * 180), datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")),
            )
            conn.execute(
                "INSERT OR REPLACE INTO users (id, email, handle, name, password_hash, salt, role, account_status, email_verified, is_onboarded, admin_totp_enabled) "
                "VALUES ('u_sec_admin', 'secadmin@example.test', 'secadmin', 'Sec Admin', 'h', 's', 'admin', 'active', 1, 1, 1)"
            )
            conn.execute(
                "INSERT OR REPLACE INTO admin_sessions (id, admin_id, admin_handle, token, expires_at, sudo_expires_at) "
                "VALUES ('asess_1', 'u_sec_admin', 'secadmin', 'adm_tok_sec_1', '2999-01-01T00:00:00Z', '2999-01-01T00:00:00Z')"
            )
            conn.commit()
        finally:
            conn.close()

        probe_httpd = ThreadingHTTPServer(("127.0.0.1", 0), _AuditSensitivityProbeHandler)
        probe_port = probe_httpd.server_address[1]
        probe_thread = threading.Thread(target=probe_httpd.serve_forever, daemon=True)
        probe_thread.start()
        try:
            def call_probe(method, path, body_obj=None, hdrs=None):
                payload = None if body_obj is None else json.dumps(body_obj).encode("utf-8")
                req_hdrs = {"Origin": "https://kindid.in", "Accept-Encoding": "gzip, deflate, br"}
                if hdrs:
                    req_hdrs.update(hdrs)
                if payload is not None:
                    req_hdrs["Content-Type"] = "application/json"
                c = http.client.HTTPConnection("127.0.0.1", probe_port, timeout=10)
                try:
                    c.request(method, path, body=payload, headers=req_hdrs)
                    r = c.getresponse()
                    b = r.read()
                    return r.status, dict((k.lower(), v) for k, v in r.getheaders()), b
                finally:
                    c.close()

            # Direct test against real /api/admin/auth/2fa-setup endpoint too (on main test server)
            st_real_2fa, rh_real_2fa, rb_real_2fa = self._raw_http(
                "GET",
                "/api/admin/auth/2fa-setup",
                headers={"Authorization": "Bearer adm_tok_sec_1", "Origin": "https://kindid.in", "Accept-Encoding": "gzip"},
            )
            self.assertEqual(st_real_2fa, 200)
            self.assertIsNone(rh_real_2fa.get("content-encoding"))
            self.assertIn("secret", json.loads(rb_real_2fa.decode("utf-8")))

            sensitive_cases = [
                ("POST", "/api/auth/login", {"identifier": "seclogin", "password": "CorrectPass123!"}, None),
                ("POST", "/api/login", {"identifier": "seclogin", "password": "CorrectPass123!"}, None),
                ("GET", "/api/auth/me", None, {"Authorization": "Bearer tok_sec_login_1"}),
                ("GET", "/api/me", None, {"Authorization": "Bearer tok_sec_login_1"}),
                ("GET", "/api/me/", None, {"Authorization": "Bearer tok_sec_login_1"}),
                ("GET", "/api/feed/../me", None, {"Authorization": "Bearer tok_sec_login_1"}),
                ("GET", "/api/admin/users?limit=25", None, {"Authorization": "Bearer adm_tok_sec_1"}),
                ("GET", "/api/admin/auth/2fa-setup", None, {"Authorization": "Bearer adm_tok_sec_1"}),
                ("GET", "/api/internal/health", None, {"Authorization": "Bearer adm_tok_sec_1"}),
                ("POST", "/api/register", {}, None),
                ("POST", "/api/onboarding/complete", {}, None),
                ("POST", "/api/auth/verify-reset-otp", {}, None),
                ("POST", "/api/admin/auth/backup-codes/generate", {}, None),
                ("GET", "/api/custom/edge-session-result", None, None),
            ]
            for method, path, body_obj, hdrs in sensitive_cases:
                with self.subTest(method=method, path=path):
                    st, rh, rb = call_probe(method, path, body_obj, hdrs)
                    self.assertEqual(st, 200, (path, rb[:200]))
                    self.assertGreaterEqual(len(rb), 1024, f"{path} unexpectedly < 1024B ({len(rb)}B)")
                    self.assertIsNone(rh.get("content-encoding"), f"{path} MUST NOT be gzipped!")
                    self.assertNotIn("accept-encoding", (rh.get("vary") or "").lower())
                    self.assertEqual(int(rh.get("content-length", -1)), len(rb))
                    self.assertIn("no-store", rh.get("cache-control", ""))
                    self.assertNotIn("public", rh.get("cache-control", ""))
                    parsed_json = json.loads(rb.decode("utf-8"))
                    self.assertTrue(parsed_json.get("success") or "user" in parsed_json or "status" in parsed_json)
        finally:
            probe_httpd.shutdown()
            probe_httpd.server_close()

    def test_06_eligible_json_multi_header_accept_encoding_and_head_304(self):
        conn = server.get_db()
        try:
            for i in range(6):
                conn.execute(
                    "INSERT OR REPLACE INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, caption, campus, circle, is_private, created_at) "
                    "VALUES (?, 'u_perf_main', 'Perf Main', 'perfmain', '/uploads/m.jpg', '/uploads/p.jpg', ?, 'North City', 'campus', 0, ?)",
                    (f"post_elig_{i}", f"Eligible caption #{i} " + ("k" * 160), f"2033-01-01T00:0{i}:00Z"),
                )
            conn.commit()
        finally:
            conn.close()

        for path in ("/api/chat/conversations", "/api/feed?circle=all"):
            st, hdrs, raw_gz = self._raw_http(
                "GET",
                path,
                headers={"Authorization": f"Bearer {self.main_tok}", "Origin": "https://kindid.in", "Accept-Encoding": "gzip"},
            )
            self.assertEqual(st, 200, path)
            self.assertEqual(hdrs.get("content-encoding"), "gzip", path)
            self.assertEqual(hdrs.get("vary"), "Origin, Accept-Encoding", path)
            self.assertIn("no-store", hdrs.get("cache-control", ""), path)
            self.assertNotIn("public", hdrs.get("cache-control", ""), path)
            parsed = json.loads(gzip.decompress(raw_gz).decode("utf-8"))
            self.assertTrue(parsed.get("success"))

        def send_multi_ae(ae_list):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                c.putrequest("GET", "/api/chat/conversations")
                c.putheader("Authorization", f"Bearer {self.main_tok}")
                c.putheader("Origin", "https://kindid.in")
                for ae_val in ae_list:
                    c.putheader("Accept-Encoding", ae_val)
                c.endheaders()
                r = c.getresponse()
                b = r.read()
                return r.status, dict((k.lower(), v) for k, v in r.getheaders()), b
            finally:
                c.close()

        st_m, h_m, b_m = send_multi_ae(["br", "gzip"])
        self.assertEqual(st_m, 200)
        self.assertEqual(h_m.get("content-encoding"), "gzip")
        self.assertEqual(h_m.get("vary"), "Origin, Accept-Encoding")
        self.assertEqual(len(json.loads(gzip.decompress(b_m).decode("utf-8"))["conversations"]), 9)

        for ae_val, expect_gz in (("gzip", True), ("gzip;q=0.5", True), ("GZIP;Q=0.5", True), ("gzip;q=0", False), ("br", False)):
            st_s, h_s, b_s = send_multi_ae([ae_val])
            self.assertEqual(st_s, 200, ae_val)
            if expect_gz:
                self.assertEqual(h_s.get("content-encoding"), "gzip", ae_val)
                self.assertEqual(len(json.loads(gzip.decompress(b_s).decode("utf-8"))["conversations"]), 9)
            else:
                self.assertIsNone(h_s.get("content-encoding"), ae_val)
                self.assertEqual(len(json.loads(b_s.decode("utf-8"))["conversations"]), 9)

        js_ver = release_identity.get_asset_version(os.path.join(ROOT, "app_core.js"))
        css_ver = release_identity.get_asset_version(os.path.join(ROOT, "style.css"))
        for asset_path in ("/", f"/app_core.js?v={js_ver}", f"/style.css?v={css_ver}"):
            st_g, h_g, b_g = self._raw_http("GET", asset_path, headers={"Accept-Encoding": "gzip"})
            self.assertEqual(st_g, 200, asset_path)
            self.assertEqual(h_g.get("content-encoding"), "gzip", asset_path)
            gz_etag = h_g.get("etag", "")
            self.assertTrue(gz_etag.endswith('-gzip"'), (asset_path, gz_etag))

            st_h, h_h, b_h = self._raw_http("HEAD", asset_path, headers={"Accept-Encoding": "gzip"})
            self.assertEqual(st_h, 200, asset_path)
            self.assertEqual(b_h, b"", f"HEAD {asset_path} must send no body")
            self.assertEqual(h_h.get("content-encoding"), "gzip", asset_path)
            self.assertEqual(int(h_h.get("content-length", -1)), len(b_g), asset_path)
            self.assertEqual(h_h.get("etag"), gz_etag, asset_path)
            self.assertIn("Accept-Encoding", h_h.get("vary", ""), asset_path)

            for cond_method in ("GET", "HEAD"):
                st_304, h_304, b_304 = self._raw_http(
                    cond_method, asset_path, headers={"Accept-Encoding": "gzip", "If-None-Match": gz_etag}
                )
                self.assertEqual(st_304, 304, (cond_method, asset_path))
                self.assertEqual(b_304, b"", (cond_method, asset_path))
                self.assertEqual(h_304.get("etag"), gz_etag, (cond_method, asset_path))
                self.assertIn("Accept-Encoding", h_304.get("vary", ""), (cond_method, asset_path))

    def test_07_large_chunking_parity_sqlite(self):
        chunk_db = os.path.join(self._tmpdir, "chunk_sqlite.db")
        orig_db = server.DB_FILE
        server.DB_FILE = chunk_db
        try:
            server.init_db()
            c = sqlite3.connect(chunk_db)
            c.row_factory = sqlite3.Row
            meta = _seed_large_chunking_fixture(c, me_id="u_chk_me", me_tok="tok_chk_me")
            c.close()

            recorded_sql = []
            orig_get_db = server.get_db

            def counting_get_db():
                return _CountingConnectionProxy(orig_get_db(), recorded_sql)

            with patch.object(server, "get_db", side_effect=counting_get_db):
                st_c, _hc, raw_c = self._raw_http(
                    "GET", "/api/chat/conversations", headers={"Authorization": "Bearer tok_chk_me", "Accept-Encoding": "gzip"}
                )
            self.assertEqual(st_c, 200)
            convos = json.loads(gzip.decompress(raw_c).decode("utf-8"))["conversations"]
            expected_convos = 260 - len(meta["excluded_convo"] & {f"u_chk_p{i:04d}" for i in range(1, 261)})
            self.assertEqual(len(convos), expected_convos)
            by_id = {x["participant"]["id"]: x for x in convos}
            for ex_id in meta["excluded_convo"] | meta["empty_chat_ids"]:
                self.assertNotIn(ex_id, by_id)
            self.assertEqual(by_id["u_chk_p0001"]["last_message"]["id"], "m_chk_1_space")
            self.assertEqual(by_id["u_chk_p0001"]["unread_count"], 23)
            self.assertTrue(by_id["u_chk_p0001"]["is_online"])
            self.assertEqual(by_id["u_chk_p0002"]["last_message"]["preview"], "Shared a Moment · Central Lawn")
            self.assertFalse(by_id["u_chk_p0002"]["is_online"])
            self.assertEqual(by_id["u_chk_p0003"]["last_message"]["preview"], "Sent a photo")
            self.assertEqual(by_id["u_chk_p0260"]["unread_count"], 1)
            self.assertEqual(by_id["u_chk_p0260"]["last_message"]["preview"], "Unread 260")
            # Piecewise-linear chunking: 2 chunks for 260 (>200), bounded cleanly
            self.assertLessEqual(len(recorded_sql), 12, f"Unexpected query count: {len(recorded_sql)}")

            recorded_sql.clear()
            with patch.object(server, "get_db", side_effect=counting_get_db):
                st_k, _hk, raw_k = self._raw_http(
                    "GET", "/api/chat/connections", headers={"Authorization": "Bearer tok_chk_me", "Accept-Encoding": "gzip"}
                )
            self.assertEqual(st_k, 200)
            conns = json.loads(gzip.decompress(raw_k).decode("utf-8"))["connections"]
            self.assertEqual(len(conns), meta["total_candidates"] - len(meta["excluded_conn"]))
            conn_ids = {x["id"] for x in conns}
            for ex_id in meta["excluded_conn"]:
                self.assertNotIn(ex_id, conn_ids)
            self.assertIn("u_chk_p0560", conn_ids)
            self.assertLessEqual(len(recorded_sql), 7, f"Unexpected connections query count: {len(recorded_sql)}")
        finally:
            server.DB_FILE = orig_db


class Step1ChunkingPostgresRegressionTest(unittest.TestCase):
    """Real PostgreSQL regression covering >200 partner and >500 candidate chunk boundaries."""

    _tmp_base = None
    _pgdata = None
    _sock_dir = None
    _pg_ctl = None
    _pgserver_handle = None
    _dsn = None
    _orig_state = None
    _httpd = None
    _thread = None
    _meta = None

    @classmethod
    def _reset_pg_pool(cls):
        pool = getattr(server, "_PG_POOL", None)
        if pool is not None:
            try:
                pool.close_all()
            except Exception:
                pass
        server._PG_POOL = None
        server._PG_POOL_DSN = None
        if hasattr(server, "_release_checked_out_pooled_connections"):
            try:
                server._release_checked_out_pooled_connections()
            except Exception:
                pass

    @classmethod
    def _resolve_pg_binaries(cls):
        initdb = shutil.which("initdb")
        pg_ctl = shutil.which("pg_ctl")
        if initdb and pg_ctl:
            return initdb, pg_ctl
        candidates = [
            "/opt/homebrew/opt/postgresql@16/bin",
            "/usr/local/opt/postgresql@16/bin",
            "/opt/homebrew/bin",
        ] + sorted(glob.glob("/usr/lib/postgresql/*/bin"))
        for prefix in candidates:
            ci = os.path.join(prefix, "initdb")
            cp = os.path.join(prefix, "pg_ctl")
            if os.path.isfile(ci) and os.path.isfile(cp):
                return ci, cp
        return None, None

    @classmethod
    def _stop_and_cleanup(cls):
        if cls._httpd is not None:
            try:
                cls._httpd.shutdown()
                cls._httpd.server_close()
            except Exception:
                pass
            cls._httpd = None
        cls._reset_pg_pool()
        if cls._orig_state is not None:
            server.DATABASE_URL, server.ENVIRONMENT, server.SESSION_SECRET, server.DB_FILE = cls._orig_state
            cls._orig_state = None
        if cls._pgserver_handle is not None:
            try:
                cls._pgserver_handle.cleanup()
            except Exception:
                pass
            cls._pgserver_handle = None
        if cls._pg_ctl and cls._pgdata and os.path.isdir(cls._pgdata):
            try:
                subprocess.run(
                    [cls._pg_ctl, "-D", cls._pgdata, "-m", "immediate", "stop"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                )
            except Exception:
                pass
        if cls._tmp_base:
            shutil.rmtree(cls._tmp_base, ignore_errors=True)
            cls._tmp_base = None

    @classmethod
    def setUpClass(cls):
        try:
            import psycopg2  # noqa: F401
        except Exception as exc:
            raise unittest.SkipTest(f"psycopg2 unavailable: {exc}")

        cls._orig_state = (
            server.DATABASE_URL,
            server.ENVIRONMENT,
            server.SESSION_SECRET,
            server.DB_FILE,
        )
        cls.addClassCleanup(cls._stop_and_cleanup)

        cls._tmp_base = tempfile.mkdtemp(prefix="kandid_step1_pg_")
        initdb_bin, pg_ctl_bin = cls._resolve_pg_binaries()
        if initdb_bin and pg_ctl_bin:
            cls._pg_ctl = pg_ctl_bin
            cls._pgdata = os.path.join(cls._tmp_base, "pgdata")
            cls._sock_dir = os.path.join(cls._tmp_base, "sock")
            log_file = os.path.join(cls._tmp_base, "postgres.log")
            os.makedirs(cls._sock_dir, exist_ok=True)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            subprocess.run(
                [initdb_bin, "-D", cls._pgdata, "-U", "postgres", "-A", "trust", "--encoding=UTF8", "--no-locale"],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            subprocess.run(
                [pg_ctl_bin, "-D", cls._pgdata, "-l", log_file, "-o", f"-k {cls._sock_dir} -h '' -p {port} -F", "-w", "start"],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            cls._dsn = f"postgresql://postgres:@/postgres?host={cls._sock_dir}&port={port}"
        else:
            try:
                import pgserver
                cls._pgdata = os.path.join(cls._tmp_base, "pgserver_data")
                cls._pgserver_handle = pgserver.get_server(cls._pgdata, cleanup_mode="delete")
                info = cls._pgserver_handle.get_postmaster_info()
                cls._dsn = f"postgresql://postgres:@/postgres?host={info.socket_dir}&port={info.port}"
            except Exception as exc:
                raise unittest.SkipTest(f"Local PostgreSQL binaries and pgserver unavailable: {exc}")

        cls._reset_pg_pool()
        server.DATABASE_URL = cls._dsn
        server.ENVIRONMENT = "production"
        server.SESSION_SECRET = server.SESSION_SECRET or "step1-pg-chunk-secret-0123456789abcdef"
        server.init_db()

        conn = server.get_db()
        try:
            cls._meta = _seed_large_chunking_fixture(conn, me_id="u_chk_me", me_tok="tok_chk_pg")
        finally:
            conn.close()

        cls._httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.KandidHandler)
        cls._port = cls._httpd.server_address[1]
        cls._thread = threading.Thread(target=cls._httpd.serve_forever, daemon=True)
        cls._thread.start()

    def setUp(self):
        self._reset_pg_pool()
        server.DATABASE_URL = self._dsn
        server.ENVIRONMENT = "production"

    def test_postgres_chunked_helpers_and_endpoints_over_200_and_500(self):
        conn = server.get_db()
        try:
            cur = conn.cursor()
            cand_ids = [f"u_chk_p{i:04d}" for i in range(1, self._meta["total_candidates"] + 1)]
            users_map = server._fetch_unblocked_active_users(cur, "u_chk_me", cand_ids)
            self.assertEqual(len(users_map), self._meta["total_candidates"] - len(self._meta["excluded_conn"]))
            batch_latest = server._select_latest_conversation_messages_batch(cur, "u_chk_me", cand_ids[:260])
            self.assertEqual(len(batch_latest), 260)
            self.assertEqual(batch_latest["u_chk_p0001"]["id"], "m_chk_1_space")
        finally:
            conn.close()

        hc = http.client.HTTPConnection("127.0.0.1", self._port, timeout=15)
        try:
            hc.request("GET", "/api/chat/conversations", headers={"Authorization": "Bearer tok_chk_pg", "Accept-Encoding": "gzip"})
            r1 = hc.getresponse()
            b1 = r1.read()
            self.assertEqual(r1.status, 200)
            self.assertEqual(r1.getheader("Content-Encoding"), "gzip")
            convos = json.loads(gzip.decompress(b1).decode("utf-8"))["conversations"]
            expected_convos = 260 - len(self._meta["excluded_convo"] & {f"u_chk_p{i:04d}" for i in range(1, 261)})
            self.assertEqual(len(convos), expected_convos)
            by_id = {x["participant"]["id"]: x for x in convos}
            self.assertEqual(by_id["u_chk_p0001"]["last_message"]["id"], "m_chk_1_space")
            self.assertEqual(by_id["u_chk_p0002"]["last_message"]["preview"], "Shared a Moment · Central Lawn")
            self.assertEqual(by_id["u_chk_p0260"]["unread_count"], 1)

            hc.request("GET", "/api/chat/connections", headers={"Authorization": "Bearer tok_chk_pg", "Accept-Encoding": "gzip"})
            r2 = hc.getresponse()
            b2 = r2.read()
            self.assertEqual(r2.status, 200)
            conns = json.loads(gzip.decompress(b2).decode("utf-8"))["connections"]
            self.assertEqual(len(conns), self._meta["total_candidates"] - len(self._meta["excluded_conn"]))
        finally:
            hc.close()


class Step1GzipSecurityRemediationTest(unittest.TestCase):
    """Regression coverage for gzip URL normalization, sensitive routes, and payload traversal."""

    @classmethod
    def setUpClass(cls):
        cls._orig_state = (
            server.DB_FILE,
            server.DATABASE_URL,
            server.ENVIRONMENT,
            server.APP_URL,
        )
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_gzip_rem_")
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "gzip_rem.db")
        server.ENVIRONMENT = "production"
        server.APP_URL = "https://kindid.in"
        server.init_db()

        pw_hash, salt = server.hash_password("Pass123456!")
        cls.viewer_id = "u_rem_owner"
        cls.viewer_tok = "tok_rem_owner"
        cls.priv_comm_id = "comm_rem_priv"
        cls.invite_code = "REMCODE0"

        conn = sqlite3.connect(server.DB_FILE)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt, role, account_status, email_verified, is_onboarded, campus, bio, avatar_url, cover_url, location_city, last_active) "
                "VALUES (?, 'owner.secret@example.test', 'rem_owner', 'Rem Owner', ?, ?, 'user', 'active', 1, 1, 'CampusMoment University', ?, ?, ?, 'Bengaluru', ?)",
                (
                    cls.viewer_id,
                    pw_hash,
                    salt,
                    "Owner confidential bio " * 65,
                    "https://res.cloudinary.com/demo/image/upload/v1/kandid/avatars/owner.jpg",
                    "https://res.cloudinary.com/demo/image/upload/v1/kandid/covers/owner.jpg",
                    datetime.now().isoformat(),
                ),
            )
            conn.execute(
                "INSERT INTO sessions (id, user_id, token, expires_at) VALUES ('sess_rem_1', ?, ?, '2999-01-01T00:00:00Z')",
                (cls.viewer_id, cls.viewer_tok),
            )
            conn.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt, role, account_status, email_verified, is_onboarded, campus, bio, profile_visibility) "
                "VALUES ('u_rem_priv', 'priv.secret@example.test', 'rem_priv', 'Private Peer', ?, ?, 'user', 'active', 1, 1, 'North City', ?, 'private')",
                (pw_hash, salt, "Private peer bio text " * 60),
            )

            # Long-named private community so /api/invite/create and /api/invite/preview exceed 1,024 B
            long_comm_name = "Private Space " + ("C" * 1050)
            long_comm_desc = "Private Space Description " * 55
            conn.execute(
                "INSERT INTO communities (id, name, type, description, city, creator_id, creator_handle, visibility, members_count) "
                "VALUES (?, ?, 'Interest', ?, 'Delhi', ?, 'rem_owner', 'private', 26)",
                (cls.priv_comm_id, long_comm_name, long_comm_desc, cls.viewer_id),
            )
            conn.execute(
                "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, ?, 'owner', 'active')",
                (cls.priv_comm_id, cls.viewer_id),
            )
            conn.execute(
                "INSERT INTO community_invites (id, invite_code, inviter_user_id, community_id, invite_type, max_uses, accepted_count, status) "
                "VALUES ('inv_rem_0', ?, ?, ?, 'community', 100, 0, 'active')",
                (cls.invite_code, cls.viewer_id, cls.priv_comm_id),
            )
            for idx in range(1, 8):
                conn.execute(
                    "INSERT INTO community_invites (id, invite_code, inviter_user_id, community_id, invite_type, max_uses, accepted_count, status) "
                    "VALUES (?, ?, ?, ?, 'community', 10, 0, 'active')",
                    (f"inv_rem_{idx}", f"REMCODE{idx}", cls.viewer_id, cls.priv_comm_id),
                )

            for idx in range(25):
                pid = f"u_rem_peer_{idx:02d}"
                conn.execute(
                    "INSERT INTO users (id, email, handle, name, password_hash, salt, role, account_status, email_verified, is_onboarded, campus, bio, last_active) "
                    "VALUES (?, ?, ?, ?, 'h', 's', 'user', 'active', 1, 1, 'CampusMoment University', ?, ?)",
                    (
                        pid,
                        f"{pid}@example.test",
                        f"rem_peer_{idx:02d}",
                        f"CampusMoment Peer {idx:02d} " + ("N" * 35),
                        "Peer bio " * 10,
                        datetime.now().isoformat(),
                    ),
                )
                if idx < 18:
                    conn.execute(
                        "INSERT INTO friendships (id, user_id, friend_id, status) VALUES (?, ?, ?, 'accepted')",
                        (f"fr_rem_{idx}", cls.viewer_id, pid),
                    )
                else:
                    conn.execute(
                        "INSERT INTO blocks (id, user_id, blocked_user_id) VALUES (?, ?, ?)",
                        (f"blk_rem_{idx}", cls.viewer_id, pid),
                    )
                if idx < 12:
                    conn.execute(
                        "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type, sender_state) "
                        "VALUES (?, ?, ?, ?, ?, 'text', CASE WHEN ? % 2 = 0 THEN 'active' ELSE 'in_trash' END)",
                        (
                            f"msg_rem_in_{idx}",
                            pid,
                            cls.viewer_id,
                            f"Active DM conversation payload #{idx} " + ("M" * 70),
                            f"2032-02-01T10:{idx:02d}:00Z",
                            idx,
                        ),
                    )
                    conn.execute(
                        "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type, sender_state) "
                        "VALUES (?, ?, ?, ?, ?, 'text', 'in_trash')",
                        (
                            f"msg_rem_trash_{idx}",
                            cls.viewer_id,
                            pid,
                            f"Deleted draft DM payload #{idx} " + ("T" * 95),
                            f"2032-02-02T10:{idx:02d}:00Z",
                        ),
                    )
                    conn.execute(
                        "INSERT INTO posts (id, user_id, author_name, author_handle, campus, main_img, pip_img, caption, is_private, moderation_status, circle, created_at) "
                        "VALUES (?, ?, ?, ?, 'CampusMoment University', 'https://res.cloudinary.com/demo/image/upload/v1/m.jpg', 'https://res.cloudinary.com/demo/image/upload/v1/p.jpg', ?, 0, 'active', 'campus', ?)",
                        (
                            f"post_rem_pub_{idx}",
                            pid,
                            f"CampusMoment Peer {idx:02d}",
                            f"rem_peer_{idx:02d}",
                            f"CampusMoment public story #{idx} " + ("S" * 160),
                            f"2032-02-03T10:{idx:02d}:00Z",
                        ),
                    )
                    conn.execute(
                        "INSERT INTO community_join_requests (id, community_id, user_id, status) VALUES (?, ?, ?, 'pending')",
                        (f"jr_rem_{idx}", cls.priv_comm_id, pid),
                    )
                    conn.execute(
                        "INSERT INTO community_reports (id, community_id, reporter_id, target_type, target_id, reason, details, status) "
                        "VALUES (?, ?, ?, 'post', 'post_1', 'spam', ?, 'pending')",
                        (f"rep_rem_{idx}", cls.priv_comm_id, pid, f"Detailed report payload #{idx} " + ("R" * 90)),
                    )
                    conn.execute(
                        "INSERT INTO moderation_audit_log (id, community_id, moderator_id, target_type, target_id, action, reason, details) "
                        "VALUES (?, ?, ?, 'user', ?, 'warn', 'Policy notice', ?)",
                        (f"aud_rem_{idx}", cls.priv_comm_id, cls.viewer_id, pid, f"Audit detail #{idx} " + ("A" * 90)),
                    )
                    conn.execute(
                        "INSERT INTO recent_searches (id, user_id, query, search_type, created_at) VALUES (?, ?, ?, 'people', ?)",
                        (f"rs_rem_{idx}", cls.viewer_id, f"private search query #{idx} " + ("Q" * 90), f"2032-02-04T10:{idx:02d}:00Z"),
                    )

            for idx in range(25):
                # Additional blocked users so /api/user/blocked easily exceeds 1,024 B
                uid = f"u_rem_blk_{idx:02d}"
                conn.execute(
                    "INSERT INTO users (id, email, handle, name, password_hash, salt, role, account_status, email_verified, is_onboarded, campus) "
                    "VALUES (?, ?, ?, ?, 'h', 's', 'user', 'active', 1, 1, 'North City')",
                    (uid, f"{uid}@example.test", f"blocked_h_{idx:02d}", f"Blocked User {idx:02d} " + ("B" * 40),),
                )
                conn.execute(
                    "INSERT INTO blocks (id, user_id, blocked_user_id) VALUES (?, ?, ?)",
                    (f"blk_rem_extra_{idx}", cls.viewer_id, uid),
                )

            conn.execute(
                "INSERT INTO posts (id, user_id, author_name, author_handle, campus, main_img, pip_img, caption, context_location, is_private, moderation_status, created_at) "
                "VALUES ('post_rem_priv', ?, 'Rem Owner', 'rem_owner', 'CampusMoment University', 'https://res.cloudinary.com/demo/image/upload/v1/priv.jpg', '', ?, 'Secret Dorm Room', 1, 'active', '2032-02-05T10:00:00Z')",
                (cls.viewer_id, "Confidential private journal moment " * 40),
            )
            for idx in range(8):
                conn.execute(
                    "INSERT INTO communities (id, name, type, description, city, creator_id, creator_handle, visibility, members_count) "
                    "VALUES (?, ?, 'Campus', ?, 'Delhi', 'u_rem_peer_00', 'rem_peer_00', 'public', 40)",
                    (f"comm_rem_pub_{idx}", f"CampusMoment Public Hub #{idx}", "Public discovery hub description " * 12),
                )
            conn.commit()
        finally:
            conn.close()

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.KandidHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        finally:
            server.DB_FILE, server.DATABASE_URL, server.ENVIRONMENT, server.APP_URL = cls._orig_state
            shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def _http(self, method, path, body_obj=None, auth=True, extra_headers=None):
        headers = {
            "Origin": "https://kindid.in",
            "Accept-Encoding": "gzip, deflate, br",
        }
        if auth:
            headers["Authorization"] = f"Bearer {self.viewer_tok}"
        if extra_headers:
            headers.update(extra_headers)
        raw_req = None
        if body_obj is not None:
            raw_req = json.dumps(body_obj).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(raw_req))
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=raw_req, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, dict((k.lower(), v) for k, v in resp.getheaders()), raw
        finally:
            conn.close()

    def _assert_uncompressed_sensitive(self, method, path, body_obj=None, expected_status=200, auth=True):
        st, hdrs, raw = self._http(method, path, body_obj=body_obj, auth=auth)
        self.assertEqual(st, expected_status, (method, path, raw[:200]))
        self.assertGreaterEqual(len(raw), 1024, f"{method} {path} unexpectedly < 1024B ({len(raw)}B)")
        self.assertIsNone(hdrs.get("content-encoding"), f"{method} {path} MUST NOT be gzipped!")
        self.assertNotIn("accept-encoding", (hdrs.get("vary") or "").lower(), (method, path))
        self.assertEqual(int(hdrs.get("content-length", -1)), len(raw), (method, path))
        cc = hdrs.get("cache-control", "").lower()
        self.assertIn("no-store", cc, (method, path))
        self.assertNotIn("public", cc, (method, path))
        parsed = json.loads(raw.decode("utf-8"))
        return parsed

    def test_01_url_normalization_and_real_router_bypass_prevention(self):
        # Unit-level checks on path normalization variants matching do_GET/POST/DELETE routing
        excluded_variants = (
            "/api/me",
            "/api/me;bypass=1",
            "/api/me;bypass=1?foo=bar",
            "/api/me/;bypass=1",
            "/api/me/",
            "//api/me",
            "/api//me",
            "/api/feed/../me",
            "/api/feed/../me;bypass=1",
            "/api/%6d%65",
            "/api/%6d%65;bypass=1",
            "/API/ME",
            "/api/me?foo=1",
            "/api/user/blocked;bypass=1",
            "/api/user/profile;bypass=1?handle=rem_owner",
            "/api/invite/preview/REMCODE0;bypass=1?q=1",
            "/api/invite/preview/REMCODE0/",
        )
        for target in excluded_variants:
            self.assertTrue(server.KandidHandler._is_gzip_excluded_json_route(target), target)

        eligible_variants = (
            "/api/feed?q=/api/me",
            "/api/feed;foo=1?circle=all",
            "/api/chat/conversations",
            "/api/chat/connections",
            "/api/community/discover",
            "/api/search?q=CampusMoment",
        )
        for target in eligible_variants:
            self.assertFalse(server.KandidHandler._is_gzip_excluded_json_route(target), target)

        # Real KandidHandler HTTP requests verifying semicolon & double-slash variants stay uncompressed
        for path in ("/api/me", "/api/me;bypass=1", "/api/me;bypass=1?foo=1", "//api/me"):
            with self.subTest(path=path):
                data = self._assert_uncompressed_sensitive("GET", path)
                self.assertEqual(data["user"]["email"], "owner.secret@example.test")

        for path in ("/api/user/blocked", "/api/user/blocked;bypass=1", "/api/user/blocked;x=1?a=2"):
            with self.subTest(path=path):
                data = self._assert_uncompressed_sensitive("GET", path)
                self.assertGreaterEqual(len(data["blocked"]), 25)

        for method, path, body_obj in (
            ("GET", "/api/user/profile;bypass=1?handle=rem_owner", None),
            ("POST", "/api/settings/export-data;bypass=1", {}),
        ):
            with self.subTest(method=method, path=path):
                data = self._assert_uncompressed_sensitive(method, path, body_obj=body_obj)
                self.assertTrue(data.get("success"))

        # Dynamic /api/invite/preview/* forms actually routed by do_GET
        for path in (
            f"/api/invite/preview?code={self.invite_code}",
            f"/api/invite/preview/{self.invite_code}",
            f"/api/invite/preview/{self.invite_code}?extra=1",
            f"/api/invite/preview/{self.invite_code};bypass=1",
        ):
            with self.subTest(path=path):
                data = self._assert_uncompressed_sensitive("GET", path, auth=False)
                self.assertEqual(data["invite"]["invite_code"], self.invite_code)

        # Actual router returns 404 (never compressed) on unrouted trailing-slash, case, encoded, dot variants
        for path in (
            "/api/me/",
            "/api/ME",
            "/api/%6d%65",
            "/api/feed/../me",
            "/api/user/blocked/",
            f"/api/invite/preview/{self.invite_code.lower()}",
            f"/API/invite/preview/{self.invite_code}",
        ):
            with self.subTest(non_routable=path):
                st, hdrs, raw = self._http("GET", path)
                self.assertEqual(st, 404, (path, raw[:120]))
                self.assertIsNone(hdrs.get("content-encoding"), path)

    def test_02_expanded_sensitive_routes_never_compress(self):
        cases = [
            ("POST", "/api/settings/export-data", {}, 200, True),
            ("GET", f"/api/community/invites?community_id={self.priv_comm_id}", None, 200, True),
            ("POST", "/api/invite/create", {"community_id": self.priv_comm_id}, 201, True),
            ("GET", f"/api/invite/preview?code={self.invite_code}", None, 200, False),
            ("GET", f"/api/invite/preview/{self.invite_code}", None, 200, False),
            ("POST", "/api/user/photo", {"avatar_url": "https://res.cloudinary.com/demo/image/upload/v1/kandid/avatars/new1.jpg"}, 200, True),
            ("POST", "/api/user/avatar", {"avatar_url": "https://res.cloudinary.com/demo/image/upload/v1/kandid/avatars/new2.jpg"}, 200, True),
            ("POST", "/api/user/cover", {"cover_url": "https://res.cloudinary.com/demo/image/upload/v1/kandid/covers/new1.jpg"}, 200, True),
            ("GET", "/api/user/profile?handle=rem_owner", None, 200, True),
            ("GET", "/api/user/profile?handle=rem_priv", None, 200, False),
            ("GET", f"/api/community/join-requests?community_id={self.priv_comm_id}", None, 200, True),
            ("GET", f"/api/community/moderation/reports?community_id={self.priv_comm_id}", None, 200, True),
            ("GET", f"/api/community/moderation/audit?community_id={self.priv_comm_id}", None, 200, True),
            ("GET", "/api/chat/trash", None, 200, True),
            ("GET", "/api/search/recent", None, 200, True),
        ]
        for method, path, body_obj, expected_status, auth in cases:
            with self.subTest(method=method, path=path):
                parsed = self._assert_uncompressed_sensitive(
                    method, path, body_obj=body_obj, expected_status=expected_status, auth=auth
                )
                self.assertTrue(parsed.get("success"))

    def test_03_payload_detector_lists_nested_arrays_depth_and_safety(self):
        fn = server.KandidHandler._payload_has_sensitive_keys
        max_depth = server.KandidHandler._GZIP_SENSITIVE_MAX_DEPTH
        self.assertGreaterEqual(max_depth, 4)

        # Positive detections including newly added PII/invite keys and nested lists
        self.assertTrue(fn({"token": "secret"}))
        self.assertTrue(fn({"items": [{"token": "secret"}]}))
        self.assertTrue(fn({"items": [[{"invite_code": "secret"}]]}))
        self.assertTrue(fn([{"token": "secret"}]))
        self.assertTrue(fn([{"nested": {"Email": "a@example.test"}}]))
        for key in ("email", "last_ip", "ip_address", "invite_code", "invite_url", "full_invite_url"):
            self.assertTrue(fn({"items": [{key: "sensitive_val"}]}), key)

        # Helper wrappers for depth-boundary checks (container depth counted from 0)
        def wrap_dict(leaf, layers):
            cur = leaf
            for _ in range(layers):
                cur = {"wrap": cur}
            return cur

        def wrap_mixed(leaf, layers):
            cur = leaf
            for idx in range(layers):
                if idx % 3 == 0:
                    cur = [cur]
                elif idx % 3 == 1:
                    cur = (cur,)
                else:
                    cur = {"wrap": cur}
            return cur

        # 1) Sensitive keys within max_depth (0..max_depth), at max_depth, 1 beyond, and several beyond
        sens_at_limit = wrap_dict({"token": "secret"}, max_depth)
        sens_one_beyond = wrap_dict({"token": "secret"}, max_depth + 1)
        sens_far_beyond = wrap_dict({"token": "secret"}, max_depth + 4)
        self.assertTrue(fn(sens_at_limit))
        self.assertTrue(fn(sens_one_beyond))
        self.assertTrue(fn(sens_far_beyond))

        mixed_sens_at_limit = wrap_mixed({"token": "secret"}, max_depth)
        mixed_sens_one_beyond = wrap_mixed({"token": "secret"}, max_depth + 1)
        mixed_sens_far_beyond = wrap_mixed({"invite_code": "INV_DEEP"}, max_depth + 4)
        self.assertTrue(fn(mixed_sens_at_limit))
        self.assertTrue(fn(mixed_sens_one_beyond))
        self.assertTrue(fn(mixed_sens_far_beyond))

        # 2) Bounded traversal check: deep structures stop at max_depth + 1 (never unbounded)
        with patch.object(server.KandidHandler, "_payload_has_sensitive_keys", wraps=fn) as spy_depth:
            self.assertTrue(server.KandidHandler._payload_has_sensitive_keys(sens_far_beyond))
            self.assertEqual(spy_depth.call_count, max_depth + 2)

        # 3) Benign nested structures within max_depth -> False; beyond max_depth -> True (fail-closed)
        benign_at_limit = wrap_dict({"safe": "ok", "num": 42}, max_depth)
        benign_one_beyond = wrap_dict({"safe": "ok"}, max_depth + 1)
        benign_far_beyond = wrap_dict({"safe": "ok"}, max_depth + 4)
        self.assertFalse(fn(benign_at_limit))
        self.assertTrue(fn(benign_one_beyond))
        self.assertTrue(fn(benign_far_beyond))

        mixed_benign_within = wrap_mixed({"safe": "ok", "count": 1}, max_depth)
        mixed_benign_beyond = wrap_mixed({"safe": "ok"}, max_depth + 1)
        mixed_benign_far_beyond = wrap_mixed(["scalar_leaf"], max_depth + 3)
        self.assertFalse(fn(mixed_benign_within))
        self.assertTrue(fn(mixed_benign_beyond))
        self.assertTrue(fn(mixed_benign_far_beyond))

        # 4) Top-level lists and tuples with shallow vs deeply nested sensitive and benign payloads
        self.assertFalse(fn(["plain", ("tuple_item", {"safe": "ok"})]))
        self.assertFalse(fn(("plain", ["list_item", {"safe": ("a", "b")}])))
        self.assertTrue(fn(tuple(wrap_mixed({"token": "secret"}, max_depth - 1) for _ in range(1))))
        self.assertTrue(fn([wrap_mixed({"invite_code": "X"}, max_depth + 2)]))
        self.assertTrue(fn((wrap_dict({"safe": "ok"}, max_depth),)))
        self.assertFalse(fn((wrap_dict({"safe": "ok"}, max_depth - 1),)))

        # 5) Safe handling of cyclic dicts/lists (fail-closed without RecursionError), unexpected types, and errors
        cyclic_dict = {}
        cyclic_dict["self"] = cyclic_dict
        self.assertTrue(fn(cyclic_dict))
        self.assertTrue(fn({"items": [cyclic_dict]}))
        cyclic_list = []
        cyclic_list.append(cyclic_list)
        self.assertTrue(fn(cyclic_list))
        for benign in (None, 123, 4.5, "ok", True, [], {}, (), [1, "x", None], ("a", 2), set()):
            self.assertFalse(fn(benign), repr(benign))

        class _BrokenKey:
            def __str__(self):
                raise RuntimeError("boom")

        self.assertTrue(fn({_BrokenKey(): "x"}))

        # Large non-sensitive feed and chat payloads must return False
        large_feed = {
            "success": True,
            "feed": [
                {"id": f"p_{i}", "author_handle": f"h_{i}", "caption": "x" * 180, "realmojis": {"❤️": 2}}
                for i in range(50)
            ],
        }
        large_convos = {
            "success": True,
            "conversations": [
                {"participant": {"id": f"u_{i}", "handle": f"h_{i}"}, "last_message": {"id": f"m_{i}", "preview": "hi"}}
                for i in range(550)
            ],
        }
        self.assertFalse(fn(large_feed))
        self.assertFalse(fn(large_convos))

    def test_04_eligible_routes_remain_compressed_and_never_double_compressed(self):
        eligible = (
            "/api/feed?circle=all",
            "/api/chat/conversations",
            "/api/chat/connections",
            "/api/community/discover",
            "/api/search?q=CampusMoment",
        )
        for path in eligible:
            with self.subTest(path=path):
                st, hdrs, wire = self._http("GET", path)
                self.assertEqual(st, 200, (path, wire[:160]))
                self.assertEqual(hdrs.get("content-encoding"), "gzip", path)
                self.assertEqual(hdrs.get("vary"), "Origin, Accept-Encoding", path)
                self.assertEqual(int(hdrs.get("content-length", -1)), len(wire), path)
                cc = hdrs.get("cache-control", "").lower()
                self.assertIn("no-store", cc, path)
                self.assertNotIn("public", cc, path)
                plain = gzip.decompress(wire)
                # Verify single-layer gzip (decompressed bytes are UTF-8 JSON, never gzip magic \x1f\x8b)
                self.assertFalse(plain.startswith(b"\x1f\x8b"), f"Double-compressed payload on {path}")
                parsed = json.loads(plain.decode("utf-8"))
                self.assertTrue(parsed.get("success"), path)

    def test_05_small_responses_skip_eligibility_scanner_and_gzip(self):
        # Seed a short-named community so POST /api/invite/create stays < 1,024 B
        short_cid = "comm_rem_short"
        conn = sqlite3.connect(server.DB_FILE)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO communities (id, name, type, description, city, creator_id, creator_handle, visibility, members_count) "
                "VALUES (?, 'Short Club', 'Interest', 'Small invite club', 'Delhi', ?, 'rem_owner', 'public', 1)",
                (short_cid, self.viewer_id),
            )
            conn.execute(
                "INSERT OR REPLACE INTO community_members (community_id, user_id, role, status) VALUES (?, ?, 'owner', 'active')",
                (short_cid, self.viewer_id),
            )
            conn.commit()
        finally:
            conn.close()

        small_cases = (
            ("GET", "/api/ping", None, 200, "ordinary"),
            ("POST", "/api/invite/create", {"community_id": short_cid}, 201, "sensitive_invite"),
            ("GET", "/api/nonexistent-small-check", None, 404, "error"),
        )
        for method, path, body_obj, expected_status, label in small_cases:
            with (
                self.subTest(case=label, path=path),
                patch.object(
                    server.KandidHandler,
                    "_should_compress_json_response",
                    wraps=server.KandidHandler._should_compress_json_response,
                    autospec=True,
                ) as spy_elig,
                patch.object(
                    server.KandidHandler,
                    "_payload_has_sensitive_keys",
                    wraps=server.KandidHandler._payload_has_sensitive_keys,
                ) as spy_scan,
                patch.object(
                    server.KandidHandler,
                    "_gzip_compress_if_smaller",
                    wraps=server.KandidHandler._gzip_compress_if_smaller,
                ) as spy_gz_helper,
                patch("gzip.compress", wraps=gzip.compress) as spy_gz_comp,
            ):
                st, hdrs, raw = self._http(method, path, body_obj=body_obj)
                self.assertEqual(st, expected_status, (label, raw))
                self.assertLess(len(raw), 1024, (label, len(raw)))
                self.assertEqual(spy_elig.call_count, 0, label)
                self.assertEqual(spy_scan.call_count, 0, label)
                self.assertEqual(spy_gz_helper.call_count, 0, label)
                self.assertEqual(spy_gz_comp.call_count, 0, label)
                self.assertIsNone(hdrs.get("content-encoding"), label)
                self.assertNotIn("accept-encoding", (hdrs.get("vary") or "").lower(), label)
                self.assertEqual(int(hdrs.get("content-length", -1)), len(raw), label)
                cc = hdrs.get("cache-control", "").lower()
                self.assertIn("no-store", cc, label)
                self.assertNotIn("public", cc, label)
                parsed = json.loads(raw.decode("utf-8"))
                if label == "sensitive_invite":
                    self.assertIn("invite_code", parsed)


class Step1GzipThresholdOptimizationTest(unittest.TestCase):
    """Exact 1,023 / 1,024 / >1,024 serialized byte boundary tests for send_json()."""

    @classmethod
    def setUpClass(cls):
        cls._orig_state = (
            server.DB_FILE,
            server.DATABASE_URL,
            server.ENVIRONMENT,
            server.APP_URL,
        )
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_gzip_thresh_")
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "gzip_thresh.db")
        server.ENVIRONMENT = "production"
        server.APP_URL = "https://kindid.in"
        server.init_db()

        conn = sqlite3.connect(server.DB_FILE)
        try:
            conn.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt, role, account_status, email_verified, is_onboarded, campus) "
                "VALUES ('u_thr_1', 'thr1@example.test', 'thr_user', 'Threshold User', 'h', 's', 'user', 'active', 1, 1, 'North City')"
            )
            conn.execute(
                "INSERT INTO posts (id, user_id, author_name, author_handle, campus, main_img, pip_img, caption, is_private, moderation_status, circle, created_at) "
                "VALUES ('post_thr_1', 'u_thr_1', 'Threshold User', 'thr_user', 'North City', 'https://res.cloudinary.com/demo/image/upload/v1/m.jpg', '', '', 0, 'active', 'campus', '2032-03-01T10:00:00Z')"
            )
            conn.commit()
        finally:
            conn.close()

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.KandidHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        finally:
            server.DB_FILE, server.DATABASE_URL, server.ENVIRONMENT, server.APP_URL = cls._orig_state
            shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def _get_feed(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(
                "GET",
                "/api/feed?circle=all",
                headers={"Origin": "https://kindid.in", "Accept-Encoding": "gzip"},
            )
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, dict((k.lower(), v) for k, v in resp.getheaders()), raw
        finally:
            conn.close()

    def _set_post_caption(self, caption):
        conn = sqlite3.connect(server.DB_FILE)
        try:
            conn.execute("UPDATE posts SET caption = ? WHERE id = 'post_thr_1'", (caption,))
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _exact_serialized_dict(base_dict, target_bytes, pad_key="pad"):
        """Return a dict copy whose UTF-8 JSON encoding is exactly target_bytes."""
        d = dict(base_dict)
        d[pad_key] = ""
        base_len = len(json.dumps(d).encode("utf-8"))
        delta = target_bytes - base_len
        if delta < 0:
            raise ValueError(f"Base payload already {base_len} > {target_bytes}")
        d[pad_key] = "x" * delta
        actual = len(json.dumps(d).encode("utf-8"))
        if actual != target_bytes:
            raise AssertionError(f"Expected {target_bytes} serialized bytes, got {actual}")
        return d

    @staticmethod
    def _invoke_send_json_direct(status, data, path="/api/feed?circle=all", accept_gzip=True):
        import io
        from email.message import Message

        sent_headers = []
        sent_status = []

        class _DirectHandler(server.KandidHandler):
            def __init__(self):
                self.path = path
                self.headers = Message()
                if accept_gzip:
                    self.headers["Accept-Encoding"] = "gzip"
                self.wfile = io.BytesIO()
                self._emit_vary_accept_encoding = False
                self._cache_control_override = None

            def send_response(self, code, message=None):
                sent_status.append(code)

            def send_header(self, name, value):
                sent_headers.append((name.lower(), value))

            def end_headers(self):
                pass

        handler = _DirectHandler()
        handler.send_json(status, data)
        return sent_status[0], dict(sent_headers), handler.wfile.getvalue()

    def test_01_live_http_exact_1023_1024_1025_serialized_boundaries(self):
        # Measure baseline empty-caption feed response bytes on real KandidHandler
        self._set_post_caption("")
        st0, _h0, raw0 = self._get_feed()
        self.assertEqual(st0, 200)
        base_len = len(raw0)
        self.assertLess(base_len, 1023)

        for target_size, expect_gz in ((1023, False), (1024, True), (1025, True)):
            self._set_post_caption("A" * (target_size - base_len))
            with (
                self.subTest(serialized_bytes=target_size),
                patch.object(
                    server.KandidHandler,
                    "_should_compress_json_response",
                    wraps=server.KandidHandler._should_compress_json_response,
                    autospec=True,
                ) as spy_elig,
                patch.object(
                    server.KandidHandler,
                    "_payload_has_sensitive_keys",
                    wraps=server.KandidHandler._payload_has_sensitive_keys,
                ) as spy_scan,
                patch.object(
                    server.KandidHandler,
                    "_gzip_compress_if_smaller",
                    wraps=server.KandidHandler._gzip_compress_if_smaller,
                ) as spy_gz_helper,
                patch("gzip.compress", wraps=gzip.compress) as spy_gz_comp,
            ):
                st, hdrs, wire = self._get_feed()
                self.assertEqual(st, 200)
                if not expect_gz:
                    self.assertEqual(len(wire), target_size)
                    self.assertEqual(spy_elig.call_count, 0)
                    self.assertEqual(spy_scan.call_count, 0)
                    self.assertEqual(spy_gz_helper.call_count, 0)
                    self.assertEqual(spy_gz_comp.call_count, 0)
                    self.assertIsNone(hdrs.get("content-encoding"))
                    self.assertNotIn("accept-encoding", (hdrs.get("vary") or "").lower())
                    self.assertEqual(int(hdrs.get("content-length", -1)), target_size)
                else:
                    self.assertEqual(spy_elig.call_count, 1)
                    self.assertGreaterEqual(spy_scan.call_count, 1)
                    self.assertEqual(spy_gz_helper.call_count, 1)
                    self.assertEqual(spy_gz_comp.call_count, 1)
                    self.assertEqual(hdrs.get("content-encoding"), "gzip")
                    self.assertEqual(hdrs.get("vary"), "Origin, Accept-Encoding")
                    self.assertEqual(int(hdrs.get("content-length", -1)), len(wire))
                    decompressed = gzip.decompress(wire)
                    self.assertEqual(len(decompressed), target_size)
                    self.assertTrue(json.loads(decompressed.decode("utf-8"))["success"])

    def test_02_direct_send_json_sensitive_and_error_boundary_checks(self):
        # Small sensitive payload (< 1024 B): skips scanner and remains uncompressed
        small_sensitive = {"success": True, "token": "tok_short_123"}
        self.assertLess(len(json.dumps(small_sensitive).encode("utf-8")), 1024)
        with (
            patch.object(
                server.KandidHandler,
                "_should_compress_json_response",
                wraps=server.KandidHandler._should_compress_json_response,
                autospec=True,
            ) as spy_elig,
            patch.object(
                server.KandidHandler,
                "_payload_has_sensitive_keys",
                wraps=server.KandidHandler._payload_has_sensitive_keys,
            ) as spy_scan,
            patch("gzip.compress", wraps=gzip.compress) as spy_gz_comp,
        ):
            st, hdrs, body = self._invoke_send_json_direct(200, small_sensitive)
            self.assertEqual(st, 200)
            self.assertEqual(spy_elig.call_count, 0)
            self.assertEqual(spy_scan.call_count, 0)
            self.assertEqual(spy_gz_comp.call_count, 0)
            self.assertNotIn("content-encoding", hdrs)
            self.assertEqual(int(hdrs["content-length"]), len(body))

        # Exact 1,023 / 1,024 / 1,025 bytes on eligible non-sensitive vs sensitive vs error payloads
        for target_size in (1023, 1024, 1025):
            sens_payload = self._exact_serialized_dict({"success": True, "token": "tok_exact"}, target_size)
            with (
                self.subTest(kind="sensitive_key", size=target_size),
                patch.object(
                    server.KandidHandler,
                    "_should_compress_json_response",
                    wraps=server.KandidHandler._should_compress_json_response,
                    autospec=True,
                ) as spy_elig,
                patch.object(
                    server.KandidHandler,
                    "_payload_has_sensitive_keys",
                    wraps=server.KandidHandler._payload_has_sensitive_keys,
                ) as spy_scan,
                patch.object(
                    server.KandidHandler,
                    "_gzip_compress_if_smaller",
                    wraps=server.KandidHandler._gzip_compress_if_smaller,
                ) as spy_gz_helper,
            ):
                st, hdrs, body = self._invoke_send_json_direct(200, sens_payload)
                self.assertEqual(st, 200)
                self.assertNotIn("content-encoding", hdrs)
                self.assertEqual(len(body), target_size)
                self.assertEqual(spy_gz_helper.call_count, 0)
                if target_size < 1024:
                    self.assertEqual(spy_elig.call_count, 0)
                    self.assertEqual(spy_scan.call_count, 0)
                else:
                    self.assertEqual(spy_elig.call_count, 1)
                    self.assertEqual(spy_scan.call_count, 1)

            err_payload = self._exact_serialized_dict({"success": False, "error": "Bad request"}, target_size)
            with (
                self.subTest(kind="error_status", size=target_size),
                patch.object(
                    server.KandidHandler,
                    "_should_compress_json_response",
                    wraps=server.KandidHandler._should_compress_json_response,
                    autospec=True,
                ) as spy_elig,
                patch.object(
                    server.KandidHandler,
                    "_payload_has_sensitive_keys",
                    wraps=server.KandidHandler._payload_has_sensitive_keys,
                ) as spy_scan,
                patch("gzip.compress", wraps=gzip.compress) as spy_gz_comp,
            ):
                st, hdrs, body = self._invoke_send_json_direct(400, err_payload)
                self.assertEqual(st, 400)
                self.assertNotIn("content-encoding", hdrs)
                self.assertEqual(len(body), target_size)
                self.assertEqual(spy_scan.call_count, 0)
                self.assertEqual(spy_gz_comp.call_count, 0)
                self.assertEqual(spy_elig.call_count, 0 if target_size < 1024 else 1)

    def test_03_fail_closed_deep_payloads_through_send_json(self):
        # 1) Large payload (>= 1,024 B) with deeply nested sensitive key -> never compressed
        deep_sensitive = {
            "success": True,
            "data": [{"l2": [{"l4": [{"l6": {"token": "deep_tok", "pad": "s" * 1300}}]}]}],
        }
        self.assertGreaterEqual(len(json.dumps(deep_sensitive).encode("utf-8")), 1024)
        with (
            patch.object(
                server.KandidHandler,
                "_should_compress_json_response",
                wraps=server.KandidHandler._should_compress_json_response,
                autospec=True,
            ) as spy_elig,
            patch("gzip.compress", wraps=gzip.compress) as spy_gz_comp,
        ):
            st, hdrs, body = self._invoke_send_json_direct(200, deep_sensitive)
            self.assertEqual(st, 200)
            self.assertEqual(spy_elig.call_count, 1)
            self.assertEqual(spy_gz_comp.call_count, 0)
            self.assertNotIn("content-encoding", hdrs)
            self.assertTrue(json.loads(body.decode("utf-8"))["success"])

        # 2) Large benign payload exceeding _GZIP_SENSITIVE_MAX_DEPTH -> fail-closed (never compressed)
        deep_benign = {
            "success": True,
            "l1": {"l2": {"l3": {"l4": {"l5": {"l6": {"safe": "b" * 1300}}}}}},
        }
        self.assertGreaterEqual(len(json.dumps(deep_benign).encode("utf-8")), 1024)
        with patch("gzip.compress", wraps=gzip.compress) as spy_gz_comp:
            st, hdrs, _body = self._invoke_send_json_direct(200, deep_benign)
            self.assertEqual(st, 200)
            self.assertEqual(spy_gz_comp.call_count, 0)
            self.assertNotIn("content-encoding", hdrs)

        # 3) Large ordinary eligible payload within depth limit -> still compressed
        eligible_large = {
            "success": True,
            "feed": [{"id": f"p_{i}", "caption": "Ordinary moment " + ("m" * 120), "realmojis": {"❤️": 1}} for i in range(10)],
        }
        self.assertGreaterEqual(len(json.dumps(eligible_large).encode("utf-8")), 1024)
        st_ok, hdrs_ok, wire_ok = self._invoke_send_json_direct(200, eligible_large)
        self.assertEqual(st_ok, 200)
        self.assertEqual(hdrs_ok.get("content-encoding"), "gzip")
        self.assertTrue(json.loads(gzip.decompress(wire_ok).decode("utf-8"))["success"])

        # 4) Small payload (< 1,024 B) even with deep sensitive key -> skips scanner and gzip completely
        small_deep = {"l1": {"l2": {"l3": {"l4": {"l5": {"l6": {"token": "tiny"}}}}}}}
        self.assertLess(len(json.dumps(small_deep).encode("utf-8")), 1024)
        with (
            patch.object(
                server.KandidHandler,
                "_should_compress_json_response",
                wraps=server.KandidHandler._should_compress_json_response,
                autospec=True,
            ) as spy_elig,
            patch.object(
                server.KandidHandler,
                "_payload_has_sensitive_keys",
                wraps=server.KandidHandler._payload_has_sensitive_keys,
            ) as spy_scan,
            patch("gzip.compress", wraps=gzip.compress) as spy_gz_comp,
        ):
            st_s, hdrs_s, body_s = self._invoke_send_json_direct(200, small_deep)
            self.assertEqual(st_s, 200)
            self.assertEqual(spy_elig.call_count, 0)
            self.assertEqual(spy_scan.call_count, 0)
            self.assertEqual(spy_gz_comp.call_count, 0)
            self.assertNotIn("content-encoding", hdrs_s)
            self.assertEqual(json.loads(body_s.decode("utf-8"))["l1"]["l2"]["l3"]["l4"]["l5"]["l6"]["token"], "tiny")


if __name__ == "__main__":
    unittest.main(verbosity=2)
