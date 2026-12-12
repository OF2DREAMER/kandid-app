#!/usr/bin/env python3
"""Accepting a connection must never award XP or points.

The acceptance paths used to call award_xp(conn, user_id, 25, ...) twice:
  * POST /api/friend/accept (normal acceptance)
  * POST /api/friends/connect (reverse-request auto-accept)

These tests prove that acceptance still creates the connection and its
informational notification, but writes no XP history row and leaves
users.xp unchanged. They also prove the other XP awards were not touched.

Harness: real KandidHandler over a socketpair, disposable SQLite database.
No production database, no production data, no network.
"""

import json
import os
import re
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta

os.environ["DATABASE_URL"] = ""
os.environ["ENVIRONMENT"] = "development"

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server
from server import KandidHandler

TOKEN_REQ = "test_token_xp_req"
TOKEN_ACC = "test_token_xp_acc"
TOKEN_CREATOR = "test_token_xp_creator"

REWARD_WORDS = re.compile(r"\bxp\b|points|\+\s*\d+", re.IGNORECASE)


class ConnectionAcceptXpBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_accept_xp_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "kandid_accept_xp.db")
        server.init_db()

        now_iso = datetime.now().isoformat()
        future_iso = (datetime.now() + timedelta(days=1)).isoformat()

        conn = server.get_db()
        cursor = conn.cursor()
        for uid, handle, name, token, is_creator in [
            ("u_xp_req", "xp_req", "Req User", TOKEN_REQ, 0),
            ("u_xp_acc", "xp_acc", "Acc User", TOKEN_ACC, 0),
            ("u_xp_creator", "xp_creator", "Creator User", TOKEN_CREATOR, 1),
        ]:
            cursor.execute(
                "INSERT OR REPLACE INTO users (id, email, handle, name, password_hash, salt, xp, is_creator) "
                "VALUES (?, ?, ?, ?, 'hash', 'salt', 10, ?)",
                (uid, f"{handle}@test.local", handle, name, is_creator),
            )
            cursor.execute(
                "INSERT OR REPLACE INTO sessions (id, token, user_id, expires_at, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (f"sess_{uid}", token, uid, future_iso, now_iso),
            )
        conn.commit()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        server.DB_FILE = cls._orig_db
        server.DATABASE_URL = cls._orig_url
        shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def setUp(self):
        conn = server.get_db()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM friendships WHERE user_id LIKE 'u_xp_%' OR friend_id LIKE 'u_xp_%'")
        cursor.execute("DELETE FROM notifications WHERE user_id LIKE 'u_xp_%' OR sender_id LIKE 'u_xp_%'")
        cursor.execute("DELETE FROM xp_history WHERE user_id LIKE 'u_xp_%'")
        cursor.execute("UPDATE users SET xp = 10 WHERE id LIKE 'u_xp_%'")
        conn.commit()
        conn.close()

    def _request(self, path, token=None, method="GET", body=None):
        s1, s2 = socket.socketpair()

        class DummyServer:
            pass

        def run_handler():
            try:
                KandidHandler(s1, ("127.0.0.1", 12345), DummyServer())
            except Exception:
                pass
            finally:
                try:
                    s1.close()
                except Exception:
                    pass

        t = threading.Thread(target=run_handler)
        t.start()

        body_bytes = b""
        if body is not None:
            body_bytes = json.dumps(body).encode("utf-8")

        req = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
        if token:
            req += f"Authorization: Bearer {token}\r\n"
        if body_bytes:
            req += f"Content-Type: application/json\r\nContent-Length: {len(body_bytes)}\r\n"
        req += "\r\n"

        s2.settimeout(5.0)
        s2.sendall(req.encode("utf-8") + body_bytes)
        try:
            s2.shutdown(socket.SHUT_WR)
        except OSError:
            pass

        chunks = []
        while True:
            try:
                chunk = s2.recv(8192)
                if not chunk:
                    break
                chunks.append(chunk)
            except socket.timeout:
                break
        s2.close()
        t.join(timeout=5.0)

        raw = b"".join(chunks).decode("utf-8")
        headers_part, _, body_part = raw.partition("\r\n\r\n")
        status_code = int(headers_part.splitlines()[0].split()[1])
        try:
            parsed = json.loads(body_part)
        except Exception:
            parsed = body_part
        return status_code, parsed

    # ---- helpers -----------------------------------------------------

    def _xp(self, user_id):
        conn = server.get_db()
        row = conn.execute("SELECT xp FROM users WHERE id = ?", (user_id,)).fetchone()
        conn.close()
        return row[0]

    def _xp_history_count(self, user_id):
        conn = server.get_db()
        row = conn.execute("SELECT COUNT(*) FROM xp_history WHERE user_id = ?", (user_id,)).fetchone()
        conn.close()
        return row[0]

    def _friend_status(self, user_id, friend_id):
        conn = server.get_db()
        rows = conn.execute(
            "SELECT status FROM friendships WHERE user_id = ? AND friend_id = ?",
            (user_id, friend_id),
        ).fetchall()
        conn.close()
        return [r[0] for r in rows]

    def _pending(self, requester, accepter, fr_id):
        conn = server.get_db()
        conn.execute(
            "INSERT OR REPLACE INTO friendships (id, user_id, friend_id, status) VALUES (?, ?, ?, 'pending')",
            (fr_id, requester, accepter),
        )
        conn.commit()
        conn.close()

    def _assert_no_reward_wording(self, payload):
        text = json.dumps(payload)
        self.assertNotRegex(text, REWARD_WORDS, f"response still mentions a reward: {text}")

    # ---- normal acceptance -------------------------------------------

    def test_01_normal_accept_awards_no_xp(self):
        self._pending("u_xp_req", "u_xp_acc", "fr_xp_norm")
        xp_before = self._xp("u_xp_acc")
        hist_before = self._xp_history_count("u_xp_acc")

        status, res = self._request(
            "/api/friend/accept", token=TOKEN_ACC, method="POST",
            body={"target_user_id": "u_xp_req"},
        )

        self.assertEqual(status, 200, res)
        self.assertTrue(res.get("success"), res)
        self.assertEqual(res.get("status"), "connected", res)
        self._assert_no_reward_wording(res)
        self.assertEqual(self._xp("u_xp_acc"), xp_before, "accept must not change users.xp")
        self.assertEqual(self._xp_history_count("u_xp_acc"), hist_before,
                         "accept must not insert an xp_history row")

        self.assertIn("accepted", self._friend_status("u_xp_acc", "u_xp_req"))
        self.assertIn("accepted", self._friend_status("u_xp_req", "u_xp_acc"))

        conn = server.get_db()
        row = conn.execute(
            "SELECT title FROM notifications WHERE user_id = 'u_xp_req' AND type = 'connection_accepted'"
        ).fetchone()
        conn.close()
        self.assertIsNotNone(row, "the informational acceptance notification must stay")
        self.assertNotRegex(row[0], REWARD_WORDS)

    def test_02_accept_alias_awards_no_xp(self):
        self._pending("u_xp_req", "u_xp_acc", "fr_xp_alias")
        xp_before = self._xp("u_xp_acc")

        status, res = self._request(
            "/api/friends/accept", token=TOKEN_ACC, method="POST",
            body={"target_user_id": "u_xp_req"},
        )

        self.assertEqual(status, 200, res)
        self.assertTrue(res.get("success"), res)
        self._assert_no_reward_wording(res)
        self.assertEqual(self._xp("u_xp_acc"), xp_before)
        self.assertEqual(self._xp_history_count("u_xp_acc"), 0)

    # ---- reverse-request auto-accept ---------------------------------

    def test_03_reverse_auto_accept_awards_no_xp(self):
        # The requester already sent a pending request to the actor.
        self._pending("u_xp_req", "u_xp_acc", "fr_xp_rev")
        xp_before = self._xp("u_xp_acc")
        hist_before = self._xp_history_count("u_xp_acc")

        status, res = self._request(
            "/api/friends/connect", token=TOKEN_ACC, method="POST",
            body={"friendId": "u_xp_req"},
        )

        self.assertEqual(status, 200, res)
        self.assertTrue(res.get("success"), res)
        self.assertEqual(res.get("status"), "connected", res)
        self._assert_no_reward_wording(res)
        self.assertEqual(self._xp("u_xp_acc"), xp_before,
                         "reverse auto-accept must not change users.xp")
        self.assertEqual(self._xp_history_count("u_xp_acc"), hist_before,
                         "reverse auto-accept must not insert an xp_history row")
        self.assertIn("accepted", self._friend_status("u_xp_acc", "u_xp_req"))
        self.assertIn("accepted", self._friend_status("u_xp_req", "u_xp_acc"))

    # ---- repeated acceptance -----------------------------------------

    def test_04_repeated_accept_cannot_farm_xp(self):
        self._pending("u_xp_req", "u_xp_acc", "fr_xp_repeat")
        xp_before = self._xp("u_xp_acc")
        hist_before = self._xp_history_count("u_xp_acc")

        for _ in range(3):
            status, res = self._request(
                "/api/friend/accept", token=TOKEN_ACC, method="POST",
                body={"target_user_id": "u_xp_req"},
            )
            self.assertEqual(status, 200, res)
            self.assertTrue(res.get("success"), res)
            self._assert_no_reward_wording(res)

        self.assertEqual(self._xp("u_xp_acc"), xp_before,
                         "repeated acceptance must not move users.xp")
        self.assertEqual(self._xp_history_count("u_xp_acc"), hist_before,
                         "repeated acceptance must not add xp_history rows")
        self.assertIn("accepted", self._friend_status("u_xp_acc", "u_xp_req"))
        self.assertIn("accepted", self._friend_status("u_xp_req", "u_xp_acc"))

        conn = server.get_db()
        reward_like = conn.execute(
            "SELECT COUNT(*) FROM notifications WHERE type = 'connection_accepted' "
            "AND (LOWER(title) LIKE '%xp%' OR LOWER(body) LIKE '%xp%')"
        ).fetchone()[0]
        conn.close()
        self.assertEqual(reward_like, 0, "no reward notification may be created")

    # ---- other XP systems stay intact --------------------------------

    def test_05_award_xp_helper_still_works(self):
        conn = server.get_db()
        before = self._xp("u_xp_creator")
        server.award_xp(conn, "u_xp_creator", 50, "Created a community")
        conn.commit()
        conn.close()
        self.assertEqual(self._xp("u_xp_creator"), before + 50)
        self.assertEqual(self._xp_history_count("u_xp_creator"), 1)

    def test_06_community_creation_still_awards_xp(self):
        xp_before = self._xp("u_xp_creator")
        status, res = self._request(
            "/api/community/create", token=TOKEN_CREATOR, method="POST",
            body={"name": "XP Audit Space", "type": "Interest", "description": "audit"},
        )
        self.assertIn(status, (200, 201), res)
        self.assertTrue(res.get("success"), res)
        self.assertEqual(self._xp("u_xp_creator"), xp_before + 50,
                         "community creation must still award 50 XP")

    def test_07_moment_and_mission_xp_awards_are_intact(self):
        with open(os.path.join(PROJECT_DIR, "server.py"), "r", encoding="utf-8") as f:
            src = f.read()
        self.assertIn('award_xp(conn, user["id"], 50, "Kindid Moment captured")', src)
        self.assertIn('award_xp(conn, user["id"], 100, "Daily Mission completed")', src)
        self.assertEqual(src.count('"Kindid Moment captured"'), 2)
        self.assertEqual(src.count('"Daily Mission completed"'), 2)

    def test_08_no_accept_related_award_xp_call_remains(self):
        with open(os.path.join(PROJECT_DIR, "server.py"), "r", encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("Connected with friend", src)
        self.assertNotIn("Connected with @", src)
        self.assertNotRegex(src, r"award_xp\([^)]*,\s*25\s*,")
        self.assertEqual(len(re.findall(r"^\s+award_xp\(conn", src, re.MULTILINE)), 5,
                         "only the 5 unrelated XP award call sites may remain")


if __name__ == "__main__":
    unittest.main(verbosity=2)
