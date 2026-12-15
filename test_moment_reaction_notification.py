#!/usr/bin/env python3
"""Tests for moment reaction notifications (/api/react).

Covers:
  - another user's new reaction creates exactly one owner notification
  - self-reaction creates none
  - duplicate request does not duplicate the notification
  - reaction removal creates none
  - reaction-type change creates no additional notification
  - notification insert failure does not fail or roll back the reaction
  - blocked users cannot react and create no notification
  - existing unread/read notification behaviour is preserved
"""

import os

os.environ["DATABASE_URL"] = ""
os.environ["ENVIRONMENT"] = "development"

import json
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server
from server import KandidHandler

OWNER_TOKEN = "test_token_owner"
REACTOR_TOKEN = "test_token_reactor"
POST_ID = "post_reaction_notify"


class ReactionNotificationBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_react_notif_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "kandid_react_notif.db")
        server.init_db()

        conn = server.get_db()
        cursor = conn.cursor()
        now_iso = datetime.now().isoformat()
        future_iso = (datetime.now() + timedelta(days=1)).isoformat()
        cursor.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt) VALUES (?, ?, ?, ?, ?, ?)",
            ("u_owner", "owner@example.test", "owner_handle", "Owner User", "test_hash", "test_salt"),
        )
        cursor.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt) VALUES (?, ?, ?, ?, ?, ?)",
            ("u_reactor", "reactor@example.test", "reactor_handle", "Reactor User", "test_hash", "test_salt"),
        )
        cursor.execute(
            "INSERT INTO sessions (id, token, user_id, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
            ("sess_owner", OWNER_TOKEN, "u_owner", future_iso, now_iso),
        )
        cursor.execute(
            "INSERT INTO sessions (id, token, user_id, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
            ("sess_reactor", REACTOR_TOKEN, "u_reactor", future_iso, now_iso),
        )
        cursor.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img) VALUES (?, ?, ?, ?, ?, ?)",
            (POST_ID, "u_owner", "Owner User", "owner_handle", "main.jpg", "pip.jpg"),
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
        conn.execute("DELETE FROM reactions")
        conn.execute("DELETE FROM notifications")
        conn.execute("DELETE FROM blocks")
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
        status_line = headers_part.splitlines()[0]
        status_code = int(status_line.split()[1])
        try:
            parsed = json.loads(body_part)
        except Exception:
            parsed = body_part
        return status_code, parsed

    def _react(self, emoji="🔥", token=REACTOR_TOKEN, post_id=POST_ID):
        return self._request("/api/react", token=token, method="POST",
                             body={"postId": post_id, "emoji": emoji})

    def _notifications(self, user_id="u_owner"):
        conn = server.get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM notifications WHERE user_id = ? ORDER BY created_at ASC", (user_id,))
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows

    def _reaction_rows(self):
        conn = server.get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM reactions WHERE post_id = ?", (POST_ID,))
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows

    def test_01_other_user_reaction_creates_one_notification(self):
        status, body = self._react("🔥")
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("success"))
        notes = self._notifications()
        self.assertEqual(len(notes), 1, notes)
        n = notes[0]
        self.assertEqual(n["title"], "Reactor User reacted to your moment.")
        self.assertEqual(n["type"], "reaction")
        self.assertEqual(n["is_read"], 0)
        self.assertEqual(n["sender_id"], "u_reactor")
        self.assertEqual(n["actor_handle"], "reactor_handle")
        self.assertEqual(n["actor_name"], "Reactor User")
        self.assertEqual(n["target_id"], POST_ID)

    def test_02_self_reaction_creates_no_notification(self):
        status, body = self._react("🔥", token=OWNER_TOKEN)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._notifications(), [])
        self.assertEqual(len(self._reaction_rows()), 1)

    def test_03_duplicate_reaction_does_not_duplicate_notification(self):
        first_status, first = self._react("🔥")
        second_status, second = self._react("🔥")
        self.assertEqual(first_status, 200, first)
        self.assertEqual(second_status, 200, second)
        self.assertEqual(len(self._notifications()), 1)
        self.assertEqual(len(self._reaction_rows()), 1)

    def test_04_reaction_removal_creates_no_notification(self):
        self._react("🔥")
        self.assertEqual(len(self._notifications()), 1)

        # There is no reaction-removal API; removal is a direct row delete.
        conn = server.get_db()
        conn.execute("DELETE FROM reactions WHERE post_id = ? AND user_id = ?", (POST_ID, "u_reactor"))
        conn.commit()
        conn.close()

        self.assertEqual(len(self._reaction_rows()), 0)
        self.assertEqual(len(self._notifications()), 1, "removal must not create a notification")

    def test_05_reaction_type_change_no_additional_notification(self):
        self._react("🔥")
        status, body = self._react("⚡")
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self._notifications()), 1, "type change must not notify again")
        self.assertEqual(len(self._reaction_rows()), 2)

    def test_06_notification_failure_does_not_fail_reaction(self):
        conn = server.get_db()
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS test_block_reaction_notifications "
            "BEFORE INSERT ON notifications BEGIN SELECT RAISE(ABORT, 'simulated notification failure'); END"
        )
        conn.commit()
        conn.close()
        try:
            status, body = self._react("🔥")
            self.assertEqual(status, 200, body)
            self.assertTrue(body.get("success"), body)
            self.assertEqual(len(self._reaction_rows()), 1, "reaction must persist")
            self.assertEqual(self._notifications(), [], "notification insert was forced to fail")
        finally:
            conn = server.get_db()
            conn.execute("DROP TRIGGER IF EXISTS test_block_reaction_notifications")
            conn.commit()
            conn.close()

    def test_07_blocked_user_cannot_react_or_notify(self):
        conn = server.get_db()
        conn.execute("INSERT INTO blocks (user_id, blocked_user_id) VALUES (?, ?)", ("u_owner", "u_reactor"))
        conn.commit()
        conn.close()

        status, body = self._react("🔥")
        self.assertEqual(status, 403, body)
        self.assertEqual(self._reaction_rows(), [])
        self.assertEqual(self._notifications(), [])

    def test_08_unread_and_mark_read_state_preserved(self):
        self._react("🔥")

        status, listing = self._request("/api/notifications", token=OWNER_TOKEN)
        self.assertEqual(status, 200, listing)
        self.assertEqual(listing.get("unreadCount"), 1)
        reaction_notes = [n for n in listing.get("notifications", []) if n.get("type") == "reaction"]
        self.assertEqual(len(reaction_notes), 1)
        self.assertEqual(reaction_notes[0].get("target_id"), POST_ID)
        self.assertEqual(reaction_notes[0].get("is_read"), 0)

        status, marked = self._request("/api/notifications/mark-read", token=OWNER_TOKEN, method="POST", body={})
        self.assertEqual(status, 200, marked)
        self.assertEqual(marked.get("unreadCount"), 0)

        status, listing = self._request("/api/notifications", token=OWNER_TOKEN)
        self.assertEqual(status, 200, listing)
        self.assertEqual(listing.get("unreadCount"), 0)
        reaction_notes = [n for n in listing.get("notifications", []) if n.get("type") == "reaction"]
        self.assertEqual(reaction_notes[0].get("is_read"), 1)

    def test_09_missing_moment_creates_no_notification(self):
        status, body = self._react("🔥", post_id="post_does_not_exist")
        self.assertEqual(status, 404, body)
        self.assertEqual(self._notifications(), [])


    def test_10_reaction_persist_failure_returns_error(self):
        conn = server.get_db()
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS test_block_reaction_insert "
            "BEFORE INSERT ON reactions BEGIN SELECT RAISE(ABORT, 'simulated reaction persist failure'); END"
        )
        conn.commit()
        conn.close()
        try:
            status, body = self._react("🔥")
            self.assertGreaterEqual(status, 500, body)
            self.assertFalse(body.get("success"), body)
            self.assertEqual(body.get("code"), "REACTION_NOT_SAVED", body)
            self.assertEqual(self._reaction_rows(), [], "no reaction may be persisted")
            self.assertEqual(self._notifications(), [], "no notification may be created")
        finally:
            conn = server.get_db()
            conn.execute("DROP TRIGGER IF EXISTS test_block_reaction_insert")
            conn.commit()
            conn.close()

    def test_11_private_moment_reaction_rejected(self):
        conn = server.get_db()
        conn.execute("UPDATE posts SET is_private = 1 WHERE id = ?", (POST_ID,))
        conn.commit()
        conn.close()
        try:
            status, body = self._react("🔥")
            self.assertEqual(status, 404, body)
            self.assertFalse(body.get("success"), body)
            self.assertEqual(body.get("code"), "MOMENT_NOT_FOUND", body)
            self.assertEqual(self._reaction_rows(), [], "no reaction may be persisted")
            self.assertEqual(self._notifications(), [], "no notification may be created")

            # The owner keeps access to their own private moment.
            owner_status, owner_body = self._react("🔥", token=OWNER_TOKEN)
            self.assertEqual(owner_status, 200, owner_body)
            self.assertEqual(len(self._reaction_rows()), 1)
            self.assertEqual(self._notifications(), [], "self-reaction never notifies")
        finally:
            conn = server.get_db()
            conn.execute("UPDATE posts SET is_private = 0 WHERE id = ?", (POST_ID,))
            conn.commit()
            conn.close()

    def test_12_secret_community_requires_membership(self):
        secret_post = "p_secret_react_test"
        secret_comm = "c_secret_react_test"
        conn = server.get_db()
        conn.execute(
            "INSERT INTO communities (id, name, visibility, creator_id) VALUES (?, ?, 'secret', ?)",
            (secret_comm, "Secret Reaction Test Community", "u_owner"),
        )
        conn.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, primary_community_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (secret_post, "u_owner", "Owner User", "owner_handle", "main.jpg", "pip.jpg", secret_comm),
        )
        conn.commit()
        conn.close()
        try:
            status, body = self._react("🔥", post_id=secret_post)
            self.assertEqual(status, 403, body)
            self.assertFalse(body.get("success"), body)
            self.assertEqual(body.get("code"), "COMMUNITY_RESTRICTED", body)
            self.assertEqual(self._reaction_rows_for(secret_post), [])
            self.assertEqual(self._notifications(), [])

            conn = server.get_db()
            conn.execute(
                "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, ?, 'member', 'active')",
                (secret_comm, "u_reactor"),
            )
            conn.commit()
            conn.close()

            status, body = self._react("🔥", post_id=secret_post)
            self.assertEqual(status, 200, body)
            self.assertTrue(body.get("success"), body)
            self.assertEqual(len(self._reaction_rows_for(secret_post)), 1)
            self.assertEqual(len(self._notifications()), 1)
        finally:
            conn = server.get_db()
            conn.execute("DELETE FROM reactions WHERE post_id = ?", (secret_post,))
            conn.execute("DELETE FROM notifications")
            conn.execute("DELETE FROM community_members WHERE community_id = ?", (secret_comm,))
            conn.execute("DELETE FROM posts WHERE id = ?", (secret_post,))
            conn.execute("DELETE FROM communities WHERE id = ?", (secret_comm,))
            conn.commit()
            conn.close()

    def _reaction_rows_for(self, post_id):
        conn = server.get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM reactions WHERE post_id = ?", (post_id,))
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows


if __name__ == "__main__":
    unittest.main(verbosity=2)
