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


if __name__ == "__main__":
    unittest.main(verbosity=2)
