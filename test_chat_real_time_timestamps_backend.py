#!/usr/bin/env python3
"""
Backend regression tests for real-time Chat UTC timestamps & conversation ordering.

Exercises the REAL HTTP handlers (`POST /api/chat/send`, `GET /api/chat/conversations`,
`GET /api/chat/messages`) against an isolated temporary SQLite database. Never touches
production or workspace `data/kandid.db`.
"""

import glob
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server  # noqa: E402
from server import KandidHandler  # noqa: E402


class ChatRealTimeTimestampsBackendTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_chat_ts_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "chat_ts.db")
        server.init_db()

        conn = server.get_db()
        for uid, handle, name in [
            ("u_ts_1", "ts_alice", "Alice"),
            ("u_ts_2", "ts_bob", "Bob"),
            ("u_ts_3", "ts_carol", "Carol"),
            ("u_ts_4", "ts_dave", "Dave"),
            ("u_ts_5", "ts_eve", "Eve"),
        ]:
            conn.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt, role, email_verified) VALUES (?, ?, ?, ?, ?, ?, 'user', 1)",
                (uid, f"{uid}@example.test", handle, name, "h", "s"),
            )
            conn.execute(
                "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
                (f"sess_{uid}", uid, f"tok_{uid}", "2999-01-01T00:00:00Z"),
            )
        conn.commit()
        conn.close()

        cls._httpd = ThreadingHTTPServer(("127.0.0.1", 0), KandidHandler)
        cls._port = cls._httpd.server_address[1]
        cls._thread = threading.Thread(target=cls._httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls._httpd.shutdown()
            cls._httpd.server_close()
        finally:
            server.DB_FILE = cls._orig_db
            server.DATABASE_URL = cls._orig_url

    def _req(self, method, path, token, payload=None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Authorization": f"Bearer {token}"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"http://127.0.0.1:{self._port}{path}",
            data=data,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_01_send_emits_utc_z_timestamp_and_immediate_top_order(self):
        # Pre-seed an older conversation with Carol 5 hours ago (UTC).
        old_ts = (datetime.now(timezone.utc) - timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        conn = server.get_db()
        conn.execute(
            "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type) VALUES (?, ?, ?, ?, ?, 'text')",
            ("m_old_carol", "u_ts_3", "u_ts_1", "older ping", old_ts),
        )
        conn.commit()
        conn.close()

        before_utc = datetime.now(timezone.utc) - timedelta(seconds=5)
        status, sent = self._req(
            "POST",
            "/api/chat/send",
            "tok_u_ts_1",
            {"receiver_id": "u_ts_2", "content": "hi", "message_type": "text"},
        )
        after_utc = datetime.now(timezone.utc) + timedelta(seconds=5)

        self.assertEqual(status, 201, sent)
        created_at = sent["message"]["created_at"]
        self.assertTrue(created_at.endswith("Z"), f"Expected UTC 'Z' suffix, got {created_at!r}")

        parsed_dt = server._parse_chat_utc_instant(created_at)
        self.assertIsNotNone(parsed_dt)
        self.assertGreaterEqual(parsed_dt, before_utc)
        self.assertLessEqual(parsed_dt, after_utc)

        # Boundary validator accepts newly emitted UTC 'Z' timestamp
        self.assertTrue(server._chat_sync_timestamp_ok(created_at))

        # Conversations list places Bob ('hi') at index 0 before Carol ('older ping')
        st_list, convos_res = self._req("GET", "/api/chat/conversations", "tok_u_ts_1")
        self.assertEqual(st_list, 200, convos_res)
        convos = convos_res["conversations"]
        self.assertGreaterEqual(len(convos), 2)
        self.assertEqual(convos[0]["participant"]["id"], "u_ts_2")
        self.assertEqual(convos[0]["last_message"]["preview"], "hi")
        self.assertEqual(convos[0]["last_message"]["created_at"], created_at)
        self.assertEqual(convos[1]["participant"]["id"], "u_ts_3")

    def test_02_incoming_message_moves_sender_to_top_without_duplicates(self):
        # Dave sends a new message to Alice -> Dave must rise above Bob/Carol
        time.sleep(0.02)
        status, sent = self._req(
            "POST",
            "/api/chat/send",
            "tok_u_ts_4",
            {"receiver_id": "u_ts_1", "content": "incoming hello", "message_type": "text"},
        )
        self.assertEqual(status, 201, sent)

        st_list, convos_res = self._req("GET", "/api/chat/conversations", "tok_u_ts_1")
        self.assertEqual(st_list, 200)
        partner_ids = [c["participant"]["id"] for c in convos_res["conversations"]]
        self.assertEqual(partner_ids[0], "u_ts_4")
        self.assertEqual(len(partner_ids), len(set(partner_ids)), f"Duplicate partner rows: {partner_ids}")
        self.assertEqual(convos_res["conversations"][0]["last_message"]["preview"], "incoming hello")

    def test_03_postgres_and_offset_timestamps_sort_by_utc_instant(self):
        # Mix PostgreSQL "+00" (space separator), "+05:30", naive SQLite UTC, and ISO "Z"
        base = datetime(2030, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
        conn = server.get_db()
        # Mixed chronological times intentionally crafted to break naive lexicographical sort:
        # '2030-06-15T11:50:00Z' vs '2030-06-15 11:55:00+00' ('T' > ' ' lex, but 11:55 > 11:50!)
        # Wait: ensure these messages only belong to Eve <-> Alice/Bob/Carol tests; use isolated sender pair (u_ts_5 <-> u_ts_2/3/4)
        rows = [
            ("m_mix_z", "u_ts_2", "u_ts_5", "older T-Z", "2030-06-15T11:50:00.000000Z"),
            ("m_mix_pg", "u_ts_3", "u_ts_5", "newer PG space +00", "2030-06-15 11:55:00.141077+00"),
            # 17:28+0530 == 11:58 UTC (strictly newest!) vs naive '11:56' (UTC)
            ("m_mix_ist", "u_ts_4", "u_ts_5", "newest IST +05:30", "2030-06-15 17:28:00+05:30"),
            # 17:27+0530 == 11:57 UTC
            ("m_mix_naive", "u_ts_1", "u_ts_5", "middle naive SQLite", "2030-06-15 11:57:00"),
        ]
        for mid, snd, rcv, txt, ts in rows:
            conn.execute(
                "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type) VALUES (?, ?, ?, ?, ?, 'text')",
                (mid, snd, rcv, txt, ts),
            )
        conn.commit()
        conn.close()

        st_list, res = self._req("GET", "/api/chat/conversations", "tok_u_ts_5")
        self.assertEqual(st_list, 200, res)
        got_order = [c["participant"]["id"] for c in res["conversations"]]
        self.assertEqual(
            got_order,
            ["u_ts_4", "u_ts_1", "u_ts_3", "u_ts_2"],
            f"Expected chronological UTC instant ordering, got {got_order}",
        )

    def test_04_utc_parser_and_boundary_validator_variants(self):
        cases = [
            ("2026-11-15 04:24:07.141077+00", "2026-11-15T04:24:07.141077+00:00"),
            ("2026-12-03 10:59:00+0530", "2026-12-03T05:29:00+00:00"),
            ("2026-12-03 10:29:00+05", "2026-12-03T05:29:00+00:00"),
            ("2026-12-03T05:29:00Z", "2026-12-03T05:29:00+00:00"),
            ("2026-12-03 05:29:00", "2026-12-03T05:29:00+00:00"),
        ]
        for raw, expected_iso in cases:
            parsed = server._parse_chat_utc_instant(raw)
            self.assertIsNotNone(parsed, raw)
            self.assertEqual(parsed.isoformat(), expected_iso)
            self.assertTrue(server._chat_sync_timestamp_ok(raw), raw)

        for bad in ["", "not-a-date", "2026-11-15+00", "2026-12-03 05:29:00; DROP TABLE messages"]:
            if bad == "2026-11-15+00":
                self.assertIsNone(server._parse_chat_utc_instant(bad))
            self.assertFalse(server._chat_sync_timestamp_ok(bad), bad)

    def test_05_last_active_and_is_online_after_chat_send_and_aware_values(self):
        # Alice sends a DM to Bob -> messages.created_at is UTC 'Z', while users.last_active stays naive
        status, sent = self._req(
            "POST",
            "/api/chat/send",
            "tok_u_ts_1",
            {"receiver_id": "u_ts_2", "content": "online check ping", "message_type": "text"},
        )
        self.assertEqual(status, 201, sent)
        self.assertTrue(sent["message"]["created_at"].endswith("Z"))

        # Make Bob and Alice accepted friends so /api/chat/connections includes Alice
        conn = server.get_db()
        conn.execute(
            "INSERT OR REPLACE INTO friendships (id, user_id, friend_id, status) VALUES ('fr_ts_12', 'u_ts_1', 'u_ts_2', 'accepted')"
        )
        row_alice = conn.execute("SELECT last_active FROM users WHERE id = 'u_ts_1'").fetchone()
        self.assertTrue(row_alice and row_alice["last_active"])
        self.assertFalse(row_alice["last_active"].endswith("Z"), f"Expected naive last_active, got {row_alice['last_active']!r}")
        conn.commit()
        conn.close()

        # Verify Bob sees Alice online across conversations, connections, and profile without TypeError
        st_c, convos_res = self._req("GET", "/api/chat/conversations", "tok_u_ts_2")
        self.assertEqual(st_c, 200, convos_res)
        alice_conv = next(c for c in convos_res["conversations"] if c["participant"]["id"] == "u_ts_1")
        self.assertTrue(alice_conv["is_online"], f"Expected Alice is_online=True in conversations, got {alice_conv}")

        st_k, conns_res = self._req("GET", "/api/chat/connections", "tok_u_ts_2")
        self.assertEqual(st_k, 200, conns_res)
        alice_conn = next(c for c in conns_res["connections"] if c["id"] == "u_ts_1")
        self.assertTrue(alice_conn["is_online"], f"Expected Alice is_online=True in connections, got {alice_conn}")

        st_p, prof_res = self._req("GET", "/api/user/profile?id=u_ts_1", "tok_u_ts_2")
        self.assertEqual(st_p, 200, prof_res)
        self.assertTrue(prof_res["user"]["is_online"], f"Expected Alice is_online=True in profile, got {prof_res['user']}")

        # Also verify tolerance if a DB row holds explicit UTC 'Z' or PG '+00' in users.last_active
        conn = server.get_db()
        recent_z = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        stale_z = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        conn.execute("UPDATE users SET last_active = ? WHERE id = 'u_ts_1'", (recent_z,))
        conn.commit()
        conn.close()

        _, convos_z = self._req("GET", "/api/chat/conversations", "tok_u_ts_2")
        self.assertTrue(next(c for c in convos_z["conversations"] if c["participant"]["id"] == "u_ts_1")["is_online"])
        _, conns_z = self._req("GET", "/api/chat/connections", "tok_u_ts_2")
        self.assertTrue(next(c for c in conns_z["connections"] if c["id"] == "u_ts_1")["is_online"])
        _, prof_z = self._req("GET", "/api/user/profile?id=u_ts_1", "tok_u_ts_2")
        self.assertTrue(prof_z["user"]["is_online"])

        conn = server.get_db()
        conn.execute("UPDATE users SET last_active = ? WHERE id = 'u_ts_1'", (stale_z,))
        conn.commit()
        conn.close()
        _, prof_stale = self._req("GET", "/api/user/profile?id=u_ts_1", "tok_u_ts_2")
        self.assertFalse(prof_stale["user"]["is_online"])

    def test_06_single_conversation_mixed_formats_last_m_selection(self):
        # Create isolated pair u_ts_6 <-> u_ts_7 with >20 'T' rows plus a newer space-separated '+00' row,
        # and u_ts_6 <-> u_ts_8 mixing '+05:30' (17:20 = 11:50Z) with newer '12:00:00Z'.
        conn = server.get_db()
        for uid, handle in [("u_ts_6", "ts_six"), ("u_ts_7", "ts_seven"), ("u_ts_8", "ts_eight")]:
            conn.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt, role, email_verified) VALUES (?, ?, ?, ?, 'h', 's', 'user', 1)",
                (uid, f"{uid}@example.test", handle, handle.upper()),
            )
            conn.execute(
                "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, '2999-01-01T00:00:00Z')",
                (f"sess_{uid}", uid, f"tok_{uid}"),
            )

        for i in range(25):
            conn.execute(
                "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type) VALUES (?, 'u_ts_7', 'u_ts_6', ?, ?, 'text')",
                (f"m_t25_{i:02d}", f"older T {i}", f"2031-05-10T10:00:{i:02d}.000000Z"),
            )
        # Newer space-separated PG row on same date (in ASCII ' ' < 'T', so raw LIMIT 1/20 would miss it!)
        conn.execute(
            "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type) VALUES ('m_pg_newest', 'u_ts_7', 'u_ts_6', 'newest space PG', '2031-05-10 10:05:00.141077+00', 'text')"
        )

        # Conversation 2: older 17:20+05:30 (=11:50 UTC) vs newer 12:00:00Z
        conn.execute(
            "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type) VALUES ('m_off_old', 'u_ts_8', 'u_ts_6', 'older +05:30', '2031-05-11 17:20:00+05:30', 'text')"
        )
        conn.execute(
            "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type) VALUES ('m_off_new', 'u_ts_8', 'u_ts_6', 'newer UTC Z', '2031-05-11T12:00:00.000000Z', 'text')"
        )
        conn.commit()
        conn.close()

        st, res = self._req("GET", "/api/chat/conversations", "tok_u_ts_6")
        self.assertEqual(st, 200, res)
        by_partner = {c["participant"]["id"]: c for c in res["conversations"]}
        self.assertEqual(by_partner["u_ts_7"]["last_message"]["id"], "m_pg_newest")
        self.assertEqual(by_partner["u_ts_7"]["last_message"]["preview"], "newest space PG")
        self.assertEqual(by_partner["u_ts_8"]["last_message"]["id"], "m_off_new")
        self.assertEqual(by_partner["u_ts_8"]["last_message"]["preview"], "newer UTC Z")


class ChatConversationsPostgresRegressionTests(unittest.TestCase):
    """Real isolated PostgreSQL regression for >=20-message conversation loading."""

    _tmp_base = None
    _pgdata = None
    _sock_dir = None
    _log_file = None
    _pg_ctl = None
    _pgserver_handle = None
    _dsn = None
    _orig_state = None
    _httpd = None
    _thread = None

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
            base = os.path.abspath(cls._tmp_base)
            tmp_root = os.path.realpath(tempfile.gettempdir())
            if (
                os.path.isdir(base)
                and (base.startswith(tmp_root + os.sep) or base.startswith("/tmp/"))
                and os.path.basename(base).startswith("kandid_chat_pg_")
            ):
                shutil.rmtree(base, ignore_errors=True)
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

        cls._tmp_base = tempfile.mkdtemp(prefix="kandid_chat_pg_")
        initdb_bin, pg_ctl_bin = cls._resolve_pg_binaries()
        if initdb_bin and pg_ctl_bin:
            cls._pg_ctl = pg_ctl_bin
            cls._pgdata = os.path.join(cls._tmp_base, "pgdata")
            cls._sock_dir = os.path.join(cls._tmp_base, "sock")
            cls._log_file = os.path.join(cls._tmp_base, "postgres.log")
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
                [pg_ctl_bin, "-D", cls._pgdata, "-l", cls._log_file, "-o", f"-k {cls._sock_dir} -h '' -p {port} -F", "-w", "start"],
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
        server.SESSION_SECRET = server.SESSION_SECRET or "chat-pg-regression-secret-0123456789abcdef01"
        server.init_db()

        conn = server.get_db()
        try:
            for uid, handle in (("u_pg_1", "pg_alice"), ("u_pg_2", "pg_bob")):
                conn.execute(
                    "INSERT INTO users (id, email, handle, name, password_hash, salt, role, email_verified, is_onboarded, account_status) "
                    "VALUES (?, ?, ?, ?, 'h', 's', 'user', 1, 1, 'active')",
                    (uid, f"{uid}@example.test", handle, handle.upper()),
                )
                conn.execute(
                    "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, '2999-01-01T00:00:00Z')",
                    (f"sess_{uid}", uid, f"tok_{uid}"),
                )
            for i in range(25):
                conn.execute(
                    "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type) VALUES (?, 'u_pg_2', 'u_pg_1', ?, ?, 'text')",
                    (f"m_pg_t_{i:02d}", f"older T {i}", f"2031-05-10T10:00:{i:02d}.000000Z"),
                )
            conn.execute(
                "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type) "
                "VALUES ('m_pg_newest', 'u_pg_2', 'u_pg_1', 'newest space PG', '2031-05-10 10:05:00.141077+00', 'text')"
            )
            conn.commit()
        finally:
            conn.close()

        cls._httpd = ThreadingHTTPServer(("127.0.0.1", 0), KandidHandler)
        cls._port = cls._httpd.server_address[1]
        cls._thread = threading.Thread(target=cls._httpd.serve_forever, daemon=True)
        cls._thread.start()

    def setUp(self):
        self._reset_pg_pool()
        server.DATABASE_URL = self._dsn
        server.ENVIRONMENT = "production"

    def test_conversations_with_20_plus_messages_does_not_raise_indexerror(self):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self._port}/api/chat/conversations",
            headers={"Authorization": "Bearer tok_u_pg_1"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                status = resp.status
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            with err:
                status = err.code
                body = json.loads(err.read().decode("utf-8"))

        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("success"))
        convos = body.get("conversations") or []
        self.assertEqual(len(convos), 1)
        self.assertEqual(convos[0]["last_message"]["id"], "m_pg_newest")
        self.assertEqual(convos[0]["last_message"]["preview"], "newest space PG")


if __name__ == "__main__":
    unittest.main(verbosity=2)
