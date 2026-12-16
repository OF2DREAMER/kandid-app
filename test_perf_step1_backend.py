#!/usr/bin/env python3
"""Regression tests for Step 1 backend optimizations in server.py.

Covers:
1. get_current_user() last_active DB write throttling within _LAST_ACTIVE_THROTTLE_SECONDS,
   stale/missing refresh, and explicit force_last_active=True on /api/auth/ping.
2. Batched O(1) SQL queries on /api/chat/conversations and /api/chat/connections,
   preserving blocked/banned exclusion, unread counts, moment campus previews,
   is_online accuracy, and mixed-timestamp ordering for >=20 messages.
3. Optional Accept-Encoding: gzip compression on JSON APIs, SPA shell (/), and static
   JS/CSS bundles with distinct gzip ETags, Vary: Accept-Encoding, 304 conditional GET,
   uncompressed fallback without gzip header, and keep-alive header isolation.
"""

import gzip
import http.client
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from unittest.mock import patch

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

        # Total SQL statements across auth + full inbox load must stay O(1), far below N*5!
        self.assertLessEqual(
            len(recorded_sql),
            10,
            f"Expected batched O(1) SQL statements for 12 partners, ran {len(recorded_sql)}: {recorded_sql}",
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
            f"Expected batched O(1) SQL queries for connections, ran {len(recorded_sql)}: {recorded_sql}",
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
