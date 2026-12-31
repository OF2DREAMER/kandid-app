#!/usr/bin/env python3
"""
Web Push Phase 2 Stage 2 — DM & Moment Reaction Enqueue Hook Tests (SQLite + HTTP).

Covers:
1. PUSH_ENABLED=0 skips enqueue completely (0 outbox, 0 deliveries).
2. Eligible DM creates exactly 1 outbox row (dm:{msg_id}) + per-device deliveries with generic payload (url="/", no handle/plaintext).
3. DM random_id retry returns 200 deduplicated=True and does not duplicate outbox/deliveries.
4. Eligible Moment reaction creates 1 outbox row (reaction:{owner}:{actor}:{post}) + per-device deliveries with generic payload (url="/", no handle/emoji/caption).
5. Self-reaction, repeated reaction, emoji swap, failed reaction persist (503), and chat message reactions (/api/chat/reactions) enqueue nothing.
6. Notification preferences (missing row, dm_enabled=0, reaction_enabled=0) suppress enqueueing.
7. Quiet hours defer next_attempt_at via _next_quiet_end_utc() (including overnight, DST, and start==end immediate).
8. Eligibility, privacy, block, moderation, account-status, and session-validity checks.
9. Conflict/re-enqueue does not seed deliveries for a newly added device on an existing outbox event.
10. Push enqueue exceptions never alter POST /api/chat/send (201) or POST /api/react (200).
11. Deleted DM message suppresses post-commit enqueue; private/deleted/moderated moment suppresses post-commit enqueue.

Never sends real push notifications.
"""

import base64
import json
import os
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from unittest import mock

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
VALID_PRIV_VAPID = "STAGE2_TEST_PRIVATE_KEY_NEVER_LOG"


class TestPushPhase2Stage2SQLite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db = server.DB_FILE
        cls._orig_db_url = server.DATABASE_URL
        cls._orig_resolve = server._resolve_push_host_ips
        cls._tmpdir = tempfile.TemporaryDirectory()
        server.DB_FILE = os.path.join(cls._tmpdir.name, "test_p2_s2.db")
        server.DATABASE_URL = ""
        server._resolve_push_host_ips = lambda host: ["142.250.183.106"]
        server.init_db()

        cls.pw = "Stage2Pass!9"
        cls.ph, cls.salt = server.hash_password(cls.pw, "00112233445566778899aabbccddeeff")
        conn = server.get_db()
        cur = conn.cursor()
        users = [
            ("u_alice", "Alice", "alicehandle", "active", "member"),
            ("u_bob", "Bob", "bobhandle", "active", "member"),
            ("u_carol", "Carol", "carolhandle", "active", "member"),
            ("u_susp", "Susp", "susphandle", "suspended", "member"),
            ("u_ban", "Ban", "banhandle", "active", "banned"),
            ("u_del", "Del", "delhandle", "deleted", "member"),
        ]
        for uid, name, handle, acc_status, role in users:
            cur.execute(
                "INSERT INTO users (id, name, handle, email, password_hash, salt, role, account_status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (uid, name, handle, f"{handle}@example.com", cls.ph, cls.salt, role, acc_status),
            )
        sessions = [
            ("s_alice_1", "u_alice", "tok_alice_1", "2099-01-01T00:00:00"),
            ("s_bob_1", "u_bob", "tok_bob_1", "2099-01-01T00:00:00"),
            ("s_bob_2", "u_bob", "tok_bob_2", "2099-01-01T00:00:00"),
            ("s_bob_exp", "u_bob", "tok_bob_exp", "2020-01-01T00:00:00"),
            ("s_carol_1", "u_carol", "tok_carol_1", "2099-01-01T00:00:00"),
            ("s_susp_1", "u_susp", "tok_susp_1", "2099-01-01T00:00:00"),
            ("s_ban_1", "u_ban", "tok_ban_1", "2099-01-01T00:00:00"),
            ("s_del_1", "u_del", "tok_del_1", "2099-01-01T00:00:00"),
        ]
        for sid, uid, tok, exp in sessions:
            cur.execute(
                "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
                (sid, uid, tok, exp),
            )
        cur.execute(
            "INSERT INTO friendships (id, user_id, friend_id, status) VALUES ('fr_ab', 'u_alice', 'u_bob', 'accepted')"
        )
        cur.execute(
            "INSERT INTO friendships (id, user_id, friend_id, status) VALUES ('fr_ac', 'u_alice', 'u_carol', 'accepted')"
        )
        cur.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, campus, circle, caption, is_private, moderation_status) "
            "VALUES ('post_pub_bob', 'u_bob', 'Bob', 'bobhandle', '/uploads/moments/m.jpg', '/uploads/moments/p.jpg', 'North City', 'all', 'SECRET_CAPTION_XYZ', 0, 'approved')"
        )
        cur.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, campus, circle, caption, is_private, moderation_status) "
            "VALUES ('post_priv_bob', 'u_bob', 'Bob', 'bobhandle', '/uploads/moments/m2.jpg', '/uploads/moments/p2.jpg', 'North City', 'all', 'priv', 1, 'approved')"
        )
        cur.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, campus, circle, caption, is_private, moderation_status) "
            "VALUES ('post_mod_bob', 'u_bob', 'Bob', 'bobhandle', '/uploads/moments/m3.jpg', '/uploads/moments/p3.jpg', 'North City', 'all', 'mod', 0, 'hidden')"
        )
        cur.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, campus, circle, caption, is_private, moderation_status) "
            "VALUES ('post_susp', 'u_susp', 'Susp', 'susphandle', '/uploads/moments/m4.jpg', '/uploads/moments/p4.jpg', 'North City', 'all', 's', 0, 'approved')"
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
        self._reset_dynamic_tables()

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

    def _reset_dynamic_tables(self):
        conn = server.get_db()
        for t in ("push_deliveries", "push_delivery_outbox", "push_subscriptions", "notification_preferences", "blocks", "reactions", "messages", "notifications"):
            conn.execute(f"DELETE FROM {t}")
        conn.commit()
        conn.close()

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

    def _seed_sub(self, sub_id, user_id, session_id, is_active=1):
        conn = server.get_db()
        conn.execute(
            "INSERT INTO push_subscriptions (id, user_id, session_id, endpoint, p256dh, auth, is_active) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (sub_id, user_id, session_id, f"https://fcm.googleapis.com/fcm/send/{sub_id}", VALID_P256DH, VALID_AUTH, is_active),
        )
        conn.commit()
        conn.close()

    def _set_prefs(self, user_id, dm=0, reaction=0, tz="UTC", qs=0, qe=0):
        conn = server.get_db()
        conn.execute(
            "INSERT INTO notification_preferences (user_id, dm_enabled, reaction_enabled, daily_reminder_enabled, reminder_hour_local, timezone, quiet_start_hour, quiet_end_hour) "
            "VALUES (?, ?, ?, 0, 20, ?, ?, ?)",
            (user_id, int(dm), int(reaction), tz, qs, qe),
        )
        conn.commit()
        conn.close()

    def _outbox_rows(self):
        conn = server.get_db()
        rows = [dict(r) for r in conn.execute("SELECT * FROM push_delivery_outbox ORDER BY created_at ASC, id ASC").fetchall()]
        conn.close()
        return rows

    def _delivery_rows(self):
        conn = server.get_db()
        rows = [dict(r) for r in conn.execute("SELECT * FROM push_deliveries ORDER BY subscription_id ASC").fetchall()]
        conn.close()
        return rows

    def test_01_push_disabled_skips_enqueue_completely(self):
        os.environ["PUSH_ENABLED"] = "0"
        self._seed_sub("sub_b1", "u_bob", "s_bob_1")
        self._set_prefs("u_bob", dm=1, reaction=1)

        st_dm, d_dm = self._req("POST", "/api/chat/send", {"recipientId": "u_bob", "content": "Hello while disabled"}, token="tok_alice_1")
        self.assertEqual(st_dm, 201, d_dm)
        st_rx, d_rx = self._req("POST", "/api/react", {"postId": "post_pub_bob", "emoji": "🔥"}, token="tok_alice_1")
        self.assertEqual(st_rx, 200, d_rx)

        with mock.patch.object(server, "get_db", side_effect=AssertionError("get_db must not be called when PUSH_ENABLED=0")):
            self.assertFalse(server._enqueue_dm_push_event("m_none", "u_alice", "u_bob"))
            self.assertFalse(server._enqueue_reaction_push_event("post_pub_bob", "u_bob", "u_alice"))

        self.assertEqual(self._outbox_rows(), [])
        self.assertEqual(self._delivery_rows(), [])

    def test_02_dm_enqueue_generic_payload_multi_device_and_retry_idempotency(self):
        self._enable_push()
        # 2 active valid sessions, 1 expired session, 1 inactive sub, 1 NULL session_id
        self._seed_sub("sub_b1", "u_bob", "s_bob_1", is_active=1)
        self._seed_sub("sub_b2", "u_bob", "s_bob_2", is_active=1)
        self._seed_sub("sub_b_exp", "u_bob", "s_bob_exp", is_active=1)
        self._seed_sub("sub_b_off", "u_bob", "s_bob_1", is_active=0)
        self._seed_sub("sub_b_null", "u_bob", None, is_active=1)
        self._seed_sub("sub_c1", "u_carol", "s_carol_1", is_active=1)
        self._set_prefs("u_bob", dm=1, reaction=0, qs=0, qe=0)

        secret_msg = "SUPER_SECRET_DM_TEXT_98765"
        st1, d1 = self._req(
            "POST",
            "/api/chat/send",
            {"recipientId": "u_bob", "content": secret_msg, "random_id": "rnd_stage2_dm_001"},
            token="tok_alice_1",
        )
        self.assertEqual(st1, 201, d1)
        msg_id = d1["message"]["id"]

        # Retry with same random_id -> deduplicated, no second outbox or deliveries
        st2, d2 = self._req(
            "POST",
            "/api/chat/send",
            {"recipientId": "u_bob", "content": secret_msg, "random_id": "rnd_stage2_dm_001"},
            token="tok_alice_1",
        )
        self.assertEqual(st2, 200, d2)
        self.assertIs(d2.get("deduplicated"), True)

        ob = self._outbox_rows()
        self.assertEqual(len(ob), 1)
        self.assertEqual(ob[0]["user_id"], "u_bob")
        self.assertEqual(ob[0]["category"], "dm")
        self.assertEqual(ob[0]["dedupe_key"], f"dm:{msg_id}")
        self.assertEqual(ob[0]["status"], "pending")
        self.assertIsNone(ob[0]["next_attempt_at"])
        self.assertRegex(ob[0]["created_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$")
        self.assertEqual(ob[0]["created_at"], ob[0]["updated_at"])

        payload = json.loads(ob[0]["payload_json"])
        self.assertEqual(payload["url"], "/")
        self.assertEqual(payload["category"], "dm")
        for forbidden in ("alicehandle", "Alice", "bobhandle", secret_msg, msg_id):
            self.assertNotIn(forbidden, ob[0]["payload_json"])

        dlvs = self._delivery_rows()
        self.assertEqual([d["subscription_id"] for d in dlvs], ["sub_b1", "sub_b2"])
        self.assertTrue(all(d["outbox_id"] == ob[0]["id"] and d["status"] == "pending" for d in dlvs))

        # Adding a new device and re-calling enqueue for the same DM MUST NOT seed deliveries
        self._seed_sub("sub_b3_late", "u_bob", "s_bob_1", is_active=1)
        self.assertFalse(server._enqueue_dm_push_event(msg_id, "u_alice", "u_bob"))
        self.assertEqual([d["subscription_id"] for d in self._delivery_rows()], ["sub_b1", "sub_b2"])

    def test_03_reaction_enqueue_dedupe_self_and_chat_reaction_exclusion(self):
        self._enable_push()
        self._seed_sub("sub_b1", "u_bob", "s_bob_1")
        self._seed_sub("sub_b2", "u_bob", "s_bob_2")
        self._set_prefs("u_bob", dm=1, reaction=1, qs=0, qe=0)

        # Self-reaction never enqueues
        st_self, _ = self._req("POST", "/api/react", {"postId": "post_pub_bob", "emoji": "🔥"}, token="tok_bob_1")
        self.assertEqual(st_self, 200)
        self.assertEqual(self._outbox_rows(), [])

        # Chat message reaction (/api/chat/reactions) never enqueues
        st_msg, d_msg = self._req("POST", "/api/chat/send", {"recipientId": "u_bob", "content": "hi"}, token="tok_alice_1")
        self.assertEqual(st_msg, 201)
        self._reset_dynamic_tables()
        self._seed_sub("sub_b1", "u_bob", "s_bob_1")
        self._seed_sub("sub_b2", "u_bob", "s_bob_2")
        self._set_prefs("u_bob", dm=0, reaction=1, qs=0, qe=0)
        conn = server.get_db()
        conn.execute(
            "INSERT INTO messages (id, sender_id, receiver_id, content) VALUES ('m_crx_1', 'u_bob', 'u_alice', 'msg')"
        )
        conn.commit()
        conn.close()
        st_crx, _ = self._req("POST", "/api/chat/reactions", {"message_id": "m_crx_1", "emoji": "❤️"}, token="tok_alice_1")
        self.assertEqual(st_crx, 200)
        self.assertEqual(self._outbox_rows(), [])

        # First reaction from Alice enqueues 1 outbox + 2 deliveries with generic payload
        st_r1, _ = self._req("POST", "/api/react", {"postId": "post_pub_bob", "emoji": "🔥"}, token="tok_alice_1")
        self.assertEqual(st_r1, 200)
        # Repeat and emoji swap from Alice produce NO duplicate outbox or delivery
        st_r2, _ = self._req("POST", "/api/react", {"postId": "post_pub_bob", "emoji": "🔥"}, token="tok_alice_1")
        st_r3, _ = self._req("POST", "/api/react", {"postId": "post_pub_bob", "emoji": "😂"}, token="tok_alice_1")
        self.assertEqual((st_r2, st_r3), (200, 200))

        ob = self._outbox_rows()
        self.assertEqual(len(ob), 1)
        self.assertEqual(ob[0]["dedupe_key"], "reaction:u_bob:u_alice:post_pub_bob")
        self.assertEqual(ob[0]["category"], "reaction")
        payload = json.loads(ob[0]["payload_json"])
        self.assertEqual(payload["url"], "/")
        for forbidden in ("alicehandle", "Alice", "bobhandle", "SECRET_CAPTION_XYZ", "post_pub_bob", "🔥", "😂"):
            self.assertNotIn(forbidden, ob[0]["payload_json"])
        self.assertEqual([d["subscription_id"] for d in self._delivery_rows()], ["sub_b1", "sub_b2"])

        # Adding a late subscription and repeating reaction does not seed old outbox row
        self._seed_sub("sub_b3_late", "u_bob", "s_bob_1")
        st_r4, _ = self._req("POST", "/api/react", {"postId": "post_pub_bob", "emoji": "👏"}, token="tok_alice_1")
        self.assertEqual(st_r4, 200)
        self.assertEqual([d["subscription_id"] for d in self._delivery_rows()], ["sub_b1", "sub_b2"])

        # Failed reaction persistence (503) does not enqueue
        self._reset_dynamic_tables()
        self._seed_sub("sub_b1", "u_bob", "s_bob_1")
        self._set_prefs("u_bob", dm=0, reaction=1, qs=0, qe=0)
        orig_get_db = server.get_db

        class _FailReactConn:
            def __init__(self, inner):
                self._inner = inner

            def cursor(self):
                return self._inner.cursor()

            def execute(self, sql, params=()):
                if "INSERT OR REPLACE INTO reactions" in sql:
                    raise RuntimeError("simulated persist fail")
                return self._inner.execute(sql, params)

            def commit(self):
                return self._inner.commit()

            def rollback(self):
                return self._inner.rollback()

            def close(self):
                return self._inner.close()

        with mock.patch.object(server, "get_db", side_effect=lambda: _FailReactConn(orig_get_db())):
            st_fail, _ = self._req("POST", "/api/react", {"postId": "post_pub_bob", "emoji": "🔥"}, token="tok_alice_1")
        self.assertEqual(st_fail, 503)
        self.assertEqual(self._outbox_rows(), [])

    def test_04_preferences_and_quiet_hours_deferral(self):
        self._enable_push()
        self._seed_sub("sub_b1", "u_bob", "s_bob_1")

        # Missing preferences row -> default disabled -> 0 rows
        st_dm, d_dm = self._req("POST", "/api/chat/send", {"recipientId": "u_bob", "content": "msg"}, token="tok_alice_1")
        self.assertEqual(st_dm, 201)
        self.assertEqual(self._outbox_rows(), [])

        # reaction_enabled=0 suppresses reaction even when dm_enabled=1
        self._set_prefs("u_bob", dm=1, reaction=0, tz="UTC", qs=22, qe=8)
        st_rx, _ = self._req("POST", "/api/react", {"postId": "post_pub_bob", "emoji": "🔥"}, token="tok_alice_1")
        self.assertEqual(st_rx, 200)
        self.assertEqual(self._outbox_rows(), [])

        # Quiet hours active (overnight across NY spring-forward: 2026-03-08 04:00Z == 23:00 EST -> 08:00 EDT == 12:00Z)
        conn = server.get_db()
        conn.execute("UPDATE notification_preferences SET timezone = 'America/New_York', quiet_start_hour = 22, quiet_end_hour = 8 WHERE user_id = 'u_bob'")
        conn.execute("INSERT INTO messages (id, sender_id, receiver_id, content) VALUES ('m_qh_1', 'u_alice', 'u_bob', 'hello')")
        conn.commit()
        conn.close()
        t_qh = datetime(2026, 3, 8, 4, 0, tzinfo=timezone.utc)
        self.assertTrue(server._enqueue_dm_push_event("m_qh_1", "u_alice", "u_bob", now_utc=t_qh))
        ob = self._outbox_rows()
        self.assertEqual(len(ob), 1)
        self.assertEqual(ob[0]["next_attempt_at"], "2026-03-08T12:00:00.000000Z")

        # Outside quiet hours -> next_attempt_at is None
        conn = server.get_db()
        conn.execute("INSERT INTO messages (id, sender_id, receiver_id, content) VALUES ('m_qh_2', 'u_alice', 'u_bob', 'hello2')")
        conn.commit()
        conn.close()
        t_day = datetime(2026, 3, 8, 15, 0, tzinfo=timezone.utc)
        self.assertTrue(server._enqueue_dm_push_event("m_qh_2", "u_alice", "u_bob", now_utc=t_day))
        ob2 = next(r for r in self._outbox_rows() if r["dedupe_key"] == "dm:m_qh_2")
        self.assertIsNone(ob2["next_attempt_at"])

    def test_05_eligibility_privacy_blocks_moderation_account_status_and_deleted_msg(self):
        self._enable_push()
        t0 = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)

        # Suspended / banned / deleted recipients never receive enqueued pushes
        for uid, sid in (("u_susp", "s_susp_1"), ("u_ban", "s_ban_1"), ("u_del", "s_del_1")):
            self._seed_sub(f"sub_{uid}", uid, sid)
            self._set_prefs(uid, dm=1, reaction=1, qs=0, qe=0)
            st, d = self._req("POST", "/api/chat/send", {"recipientId": uid, "content": "hi"}, token="tok_alice_1")
            self.assertEqual(st, 201, (uid, d))
        self.assertEqual(self._outbox_rows(), [])

        # Private, moderated, and suspended-owner moments cannot enqueue
        self._seed_sub("sub_b1", "u_bob", "s_bob_1")
        self._set_prefs("u_bob", dm=1, reaction=1, qs=0, qe=0)
        conn = server.get_db()
        conn.execute("INSERT INTO reactions (id, post_id, user_id, emoji) VALUES ('rx_priv', 'post_priv_bob', 'u_alice', '🔥')")
        conn.execute("INSERT INTO reactions (id, post_id, user_id, emoji) VALUES ('rx_mod', 'post_mod_bob', 'u_alice', '🔥')")
        conn.execute("INSERT INTO reactions (id, post_id, user_id, emoji) VALUES ('rx_susp', 'post_susp', 'u_alice', '🔥')")
        conn.commit()
        conn.close()
        self.assertFalse(server._enqueue_reaction_push_event("post_priv_bob", "u_bob", "u_alice", now_utc=t0))
        self.assertFalse(server._enqueue_reaction_push_event("post_mod_bob", "u_bob", "u_alice", now_utc=t0))
        self.assertFalse(server._enqueue_reaction_push_event("post_susp", "u_susp", "u_alice", now_utc=t0))

        # Deleted DM message suppresses post-commit enqueue
        conn = server.get_db()
        conn.execute("INSERT INTO messages (id, sender_id, receiver_id, content, is_deleted_for_everyone) VALUES ('m_del_1', 'u_alice', 'u_bob', 'gone', 1)")
        conn.execute("INSERT INTO messages (id, sender_id, receiver_id, content, receiver_state) VALUES ('m_del_2', 'u_alice', 'u_bob', 'trash', 'in_trash')")
        conn.commit()
        conn.close()
        self.assertFalse(server._enqueue_dm_push_event("m_del_1", "u_alice", "u_bob", now_utc=t0))
        self.assertFalse(server._enqueue_dm_push_event("m_del_2", "u_alice", "u_bob", now_utc=t0))

        # Post-commit block in either direction suppresses enqueue
        conn = server.get_db()
        conn.execute("INSERT INTO messages (id, sender_id, receiver_id, content) VALUES ('m_blk_1', 'u_alice', 'u_bob', 'hi')")
        conn.execute("INSERT INTO reactions (id, post_id, user_id, emoji) VALUES ('rx_blk_1', 'post_pub_bob', 'u_alice', '🔥')")
        conn.execute("INSERT INTO blocks (id, user_id, blocked_user_id) VALUES ('blk_ba', 'u_bob', 'u_alice')")
        conn.commit()
        conn.close()
        self.assertFalse(server._enqueue_dm_push_event("m_blk_1", "u_alice", "u_bob", now_utc=t0))
        self.assertFalse(server._enqueue_reaction_push_event("post_pub_bob", "u_bob", "u_alice", now_utc=t0))

        # Missing/expired session only yields 0 rows (no orphan outbox row)
        conn = server.get_db()
        conn.execute("DELETE FROM blocks")
        conn.execute("DELETE FROM push_subscriptions")
        conn.commit()
        conn.close()
        self._seed_sub("sub_exp_only", "u_bob", "s_bob_exp")
        self.assertFalse(server._enqueue_dm_push_event("m_blk_1", "u_alice", "u_bob", now_utc=t0))
        self.assertEqual(self._outbox_rows(), [])

        # Missing actor suspension also fails closed
        self._seed_sub("sub_valid", "u_bob", "s_bob_1")
        conn = server.get_db()
        conn.execute("INSERT INTO messages (id, sender_id, receiver_id, content) VALUES ('m_susp_actor', 'u_susp', 'u_bob', 'hi')")
        conn.commit()
        conn.close()
        self.assertFalse(server._enqueue_dm_push_event("m_susp_actor", "u_susp", "u_bob", now_utc=t0))
        self.assertEqual(self._outbox_rows(), [])

    def test_06_enqueue_failure_never_breaks_api_responses(self):
        self._enable_push()
        self._seed_sub("sub_b1", "u_bob", "s_bob_1")
        self._set_prefs("u_bob", dm=1, reaction=1)

        with mock.patch.object(server, "_enqueue_dm_push_event", side_effect=RuntimeError("boom dm")):
            st_dm, d_dm = self._req("POST", "/api/chat/send", {"recipientId": "u_bob", "content": "still ok"}, token="tok_alice_1")
        self.assertEqual(st_dm, 201, d_dm)
        self.assertTrue(d_dm["success"])

        with mock.patch.object(server, "_enqueue_reaction_push_event", side_effect=RuntimeError("boom react")):
            st_rx, d_rx = self._req("POST", "/api/react", {"postId": "post_pub_bob", "emoji": "🔥"}, token="tok_alice_1")
        self.assertEqual(st_rx, 200, d_rx)
        self.assertTrue(d_rx["success"])

    def test_07_session_expiry_parsing_offsets_spaces_and_explicit_now_utc(self):
        self._enable_push()
        self._set_prefs("u_bob", dm=1, reaction=0, qs=0, qe=0)
        # Fixed UTC reference: 2026-12-31T12:00:00Z
        now_utc = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
        local_ref = now_utc.astimezone().replace(tzinfo=None)

        # Pure helper check: None stays allowed for legacy compatibility (schema is NOT NULL).
        self.assertTrue(server._is_push_session_unexpired(None, now_utc))
        self.assertFalse(server._is_push_session_unexpired(12345, now_utc))
        self.assertFalse(server._is_push_session_unexpired("", now_utc))

        session_cases = [
            # (session_id, expires_at, expected_eligible)
            ("s_exp_space_ok", "2099-01-01 00:00:00", True),
            ("s_exp_z_ok", "2026-12-31T12:00:01Z", True),
            ("s_exp_z_eq", "2026-12-31T12:00:00Z", False),
            ("s_exp_ist_past", "2026-12-31T17:29:59+05:30", False),  # 11:59:59Z (lexically > 12:00!)
            ("s_exp_ist_ok", "2026-12-31T17:30:01+05:30", True),     # 12:00:01Z
            ("s_exp_west_ok", "2026-12-31T07:00:01-05:00", True),    # 12:00:01Z (lexically < 12:00!)
            ("s_exp_local_past", (local_ref - timedelta(seconds=1)).isoformat(), False),
            ("s_exp_local_ok", (local_ref + timedelta(seconds=1)).isoformat(), True),
            ("s_exp_bad", "not-a-timestamp", False),
            ("s_exp_empty", "   ", False),
        ]
        conn = server.get_db()
        for sid, exp, _ in session_cases:
            conn.execute(
                "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, 'u_bob', ?, ?)",
                (sid, f"tok_{sid}", exp),
            )
            conn.execute(
                "INSERT INTO push_subscriptions (id, user_id, session_id, endpoint, p256dh, auth, is_active) "
                "VALUES (?, 'u_bob', ?, ?, ?, ?, 1)",
                (f"sub_{sid}", sid, f"https://fcm.googleapis.com/fcm/send/{sid}", VALID_P256DH, VALID_AUTH),
            )
        conn.execute("INSERT INTO messages (id, sender_id, receiver_id, content) VALUES ('m_sess_exp_1', 'u_alice', 'u_bob', 'hi')")
        conn.commit()
        conn.close()

        try:
            self.assertTrue(server._enqueue_dm_push_event("m_sess_exp_1", "u_alice", "u_bob", now_utc=now_utc))
            got = sorted(d["subscription_id"] for d in self._delivery_rows())
            expected = sorted(f"sub_{sid}" for sid, _, ok in session_cases if ok)
            self.assertEqual(got, expected)
        finally:
            conn = server.get_db()
            for sid, _, _ in session_cases:
                conn.execute("DELETE FROM push_subscriptions WHERE id = ?", (f"sub_{sid}",))
                conn.execute("DELETE FROM sessions WHERE id = ?", (sid,))
            conn.commit()
            conn.close()


if __name__ == "__main__":
    unittest.main()
