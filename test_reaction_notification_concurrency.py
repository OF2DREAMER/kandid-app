#!/usr/bin/env python3
"""Concurrency and database-idempotency tests for reaction notifications.

Covers:
  - two simultaneous identical reactions -> exactly one notification
  - two simultaneous different-emoji reactions -> exactly one notification
  - two different actors -> two notifications
  - sequential repeats -> one notification
  - self-reaction -> none
  - block / private-community restrictions
  - the partial unique index and duplicate-cleanup migration
"""

import os

os.environ["DATABASE_URL"] = ""
os.environ["ENVIRONMENT"] = "development"

import json
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server
from server import KandidHandler

OWNER_TOKEN = "conc_token_owner"
REACTOR_TOKEN = "conc_token_reactor"
REACTOR2_TOKEN = "conc_token_reactor2"
POST_ID = "post_conc_public"
PRIVATE_COMMUNITY_POST = "post_conc_private_community"
PRIVATE_COMMUNITY_ID = "comm_conc_private"


def _request(path, token=None, method="GET", body=None):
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

    s2.settimeout(10.0)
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
    t.join(timeout=10.0)

    raw = b"".join(chunks).decode("utf-8")
    headers_part, _, body_part = raw.partition("\r\n\r\n")
    status_line = headers_part.splitlines()[0]
    status_code = int(status_line.split()[1])
    try:
        parsed = json.loads(body_part)
    except Exception:
        parsed = body_part
    return status_code, parsed


class ReactionConcurrencyBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_react_conc_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "kandid_react_conc.db")
        server.init_db()

        conn = server.get_db()
        cursor = conn.cursor()
        now_iso = datetime.now().isoformat()
        future_iso = (datetime.now() + timedelta(days=1)).isoformat()
        users = [
            ("u_owner", "owner@conc.test", "owner_conc", "Owner Conc"),
            ("u_reactor", "reactor@conc.test", "reactor_conc", "Reactor Conc"),
            ("u_reactor2", "reactor2@conc.test", "reactor2_conc", "Reactor Two"),
        ]
        for uid, email, handle, name in users:
            cursor.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt) VALUES (?, ?, ?, ?, ?, ?)",
                (uid, email, handle, name, "test_hash", "test_salt"),
            )
        sessions = [
            ("sess_owner", OWNER_TOKEN, "u_owner"),
            ("sess_reactor", REACTOR_TOKEN, "u_reactor"),
            ("sess_reactor2", REACTOR2_TOKEN, "u_reactor2"),
        ]
        for sid, token, uid in sessions:
            cursor.execute(
                "INSERT INTO sessions (id, token, user_id, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
                (sid, token, uid, future_iso, now_iso),
            )
        cursor.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img) VALUES (?, ?, ?, ?, ?, ?)",
            (POST_ID, "u_owner", "Owner Conc", "owner_conc", "main.jpg", "pip.jpg"),
        )
        cursor.execute(
            "INSERT INTO communities (id, name, visibility, creator_id, moderation_status) VALUES (?, ?, ?, ?, ?)",
            (PRIVATE_COMMUNITY_ID, "Conc Private", "private", "u_owner", "clear"),
        )
        cursor.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, primary_community_id, campus) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (PRIVATE_COMMUNITY_POST, "u_owner", "Owner Conc", "owner_conc", "main.jpg", "pip.jpg",
             PRIVATE_COMMUNITY_ID, "Conc Private"),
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
        conn.execute("DELETE FROM community_members")
        conn.execute("DELETE FROM community_suspensions")
        conn.commit()
        conn.close()

    def _react(self, emoji="🔥", token=REACTOR_TOKEN, post_id=POST_ID):
        return _request("/api/react", token=token, method="POST",
                        body={"postId": post_id, "emoji": emoji})

    def _react_parallel(self, emojis, token=REACTOR_TOKEN, post_id=POST_ID):
        barrier = threading.Barrier(len(emojis))
        results = [None] * len(emojis)

        def worker(index, emoji):
            barrier.wait(timeout=10)
            results[index] = self._react(emoji, token=token, post_id=post_id)

        threads = [threading.Thread(target=worker, args=(i, e)) for i, e in enumerate(emojis)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        return results

    def _notifications(self):
        conn = server.get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM notifications WHERE user_id = ? ORDER BY created_at ASC", ("u_owner",))
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows

    def _reaction_rows(self, post_id=POST_ID):
        conn = server.get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM reactions WHERE post_id = ?", (post_id,))
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows

    def test_01_concurrent_identical_reactions_one_notification(self):
        results = self._react_parallel(["🔥", "🔥"])
        self.assertEqual([r[0] for r in results], [200, 200], results)
        self.assertEqual(len(self._reaction_rows()), 1)
        self.assertEqual(len(self._notifications()), 1)

    def test_02_concurrent_different_emoji_one_notification(self):
        results = self._react_parallel(["🔥", "⚡"])
        self.assertEqual([r[0] for r in results], [200, 200], results)
        self.assertEqual(len(self._reaction_rows()), 2)
        self.assertEqual(len(self._notifications()), 1)

    def test_03_different_actors_get_separate_notifications(self):
        self._react("🔥", token=REACTOR_TOKEN)
        self._react("⚡", token=REACTOR2_TOKEN)
        notes = self._notifications()
        self.assertEqual(len(notes), 2)
        self.assertEqual({n["sender_id"] for n in notes}, {"u_reactor", "u_reactor2"})

    def test_04_repeated_sequential_reactions_one_notification(self):
        for _ in range(3):
            status, body = self._react("🔥")
            self.assertEqual(status, 200, body)
        self.assertEqual(len(self._reaction_rows()), 1)
        self.assertEqual(len(self._notifications()), 1)

    def test_05_self_reaction_no_notification(self):
        status, body = self._react("🔥", token=OWNER_TOKEN)
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self._reaction_rows()), 1)
        self.assertEqual(self._notifications(), [])

    def test_06_blocked_user_creates_nothing(self):
        conn = server.get_db()
        conn.execute("INSERT INTO blocks (user_id, blocked_user_id) VALUES (?, ?)", ("u_owner", "u_reactor"))
        conn.commit()
        conn.close()
        status, body = self._react("🔥")
        self.assertEqual(status, 403, body)
        self.assertEqual(self._reaction_rows(), [])
        self.assertEqual(self._notifications(), [])

    def test_07_private_community_requires_membership(self):
        # Retrieval parity: a non-member gets the same not-found shape as
        # GET /api/moment/<id>, and nothing is written.
        status, body = self._react("🔥", post_id=PRIVATE_COMMUNITY_POST)
        self.assertEqual(status, 404, body)
        self.assertEqual(body.get("code"), "MOMENT_NOT_FOUND", body)
        self.assertEqual(self._notifications(), [])

        conn = server.get_db()
        conn.execute(
            "INSERT INTO community_members (community_id, user_id, status, role) VALUES (?, ?, 'active', 'member')",
            (PRIVATE_COMMUNITY_ID, "u_reactor"),
        )
        conn.commit()
        conn.close()

        status, body = self._react("🔥", post_id=PRIVATE_COMMUNITY_POST)
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self._notifications()), 1)


class ReactionNotificationIndexTest(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="kandid_react_index_")
        self._orig_db = server.DB_FILE
        self._orig_url = server.DATABASE_URL
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(self._tmpdir, "kandid_react_index.db")
        server.init_db()

    def tearDown(self):
        server.DB_FILE = self._orig_db
        server.DATABASE_URL = self._orig_url
        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def test_01_unique_index_exists_and_blocks_duplicates(self):
        conn = server.get_db()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name = 'idx_notifications_reaction_unique'"
        )
        self.assertIsNotNone(cursor.fetchone())
        cursor.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt) VALUES (?, ?, ?, ?, ?, ?)",
            ("u_idx", "idx@test", "idx_handle", "Idx", "h", "s"),
        )
        insert_sql = (
            "INSERT INTO notifications (id, user_id, title, body, type, is_read, sender_id, target_id) "
            "VALUES (?, 'u_idx', 't', 'b', 'reaction', 0, 'actor', 'moment_idx')"
        )
        cursor.execute(insert_sql, ("notif_one",))
        conn.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            cursor.execute(insert_sql, ("notif_two",))
            conn.commit()
        conn.rollback()
        conn.close()

    def test_02_migration_collapses_existing_duplicates_only(self):
        conn = server.get_db()
        cursor = conn.cursor()
        cursor.execute("DROP INDEX IF EXISTS idx_notifications_reaction_unique")
        cursor.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt) VALUES (?, ?, ?, ?, ?, ?)",
            ("u_mig", "mig@test", "mig_handle", "Mig", "h", "s"),
        )
        rows = [
            ("notif_dup_a", "reaction", "moment_dup", "actor_1"),
            ("notif_dup_b", "reaction", "moment_dup", "actor_1"),
            ("notif_other_type", "follow", "moment_dup", "actor_1"),
            ("notif_legacy", "reaction", "", "actor_1"),
        ]
        for nid, ntype, target, sender in rows:
            cursor.execute(
                "INSERT INTO notifications (id, user_id, title, body, type, is_read, sender_id, target_id) "
                "VALUES (?, 'u_mig', 't', 'b', ?, 0, ?, ?)",
                (nid, ntype, sender, target),
            )
        conn.commit()
        conn.close()

        server.init_db()

        conn = server.get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM notifications WHERE user_id = 'u_mig' ORDER BY id")
        ids = [r[0] for r in cursor.fetchall()]
        conn.close()
        self.assertEqual(ids, ["notif_dup_a", "notif_legacy", "notif_other_type"])
        # The index must now exist and enforce one reaction per actor/moment.
        conn = server.get_db()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name = 'idx_notifications_reaction_unique'"
        )
        self.assertIsNotNone(cursor.fetchone())
        with self.assertRaises(sqlite3.IntegrityError):
            cursor.execute(
                "INSERT INTO notifications (id, user_id, title, body, type, is_read, sender_id, target_id) "
                "VALUES ('notif_dup_c', 'u_mig', 't', 'b', 'reaction', 0, 'actor_1', 'moment_dup')"
            )
            conn.commit()
        conn.rollback()
        conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
