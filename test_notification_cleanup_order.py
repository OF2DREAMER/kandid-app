#!/usr/bin/env python3
"""Migration tests for canonical reaction-notification cleanup ordering.

The unique identity remains (user_id, sender_id, target_id) for
type='reaction' with a non-empty target_id. Cleanup keeps the earliest
created_at and uses id as the deterministic tie-breaker.
"""

import os

os.environ["DATABASE_URL"] = ""
os.environ["ENVIRONMENT"] = "development"

import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server

OWNER = "u_cleanup_owner"
ACTOR = "u_cleanup_actor"
TARGET = "post_cleanup_target"


class NotificationCleanupOrderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_cleanup_order_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "cleanup.db")
        server.init_db()
        conn = server.get_db()
        conn.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt) VALUES (?, ?, ?, ?, ?, ?)",
            (OWNER, "cleanup-owner@test.local", "cleanup_owner", "Cleanup Owner", "h", "s"),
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
        conn.execute("DELETE FROM notifications")
        conn.execute("DROP INDEX IF EXISTS idx_notifications_reaction_unique")
        conn.commit()
        conn.close()

    def _add(self, notif_id, created_at, ntype="reaction", target=TARGET,
             sender=ACTOR, owner=OWNER):
        conn = server.get_db()
        conn.execute(
            """INSERT INTO notifications
               (id, user_id, title, body, type, is_read, created_at,
                sender_id, actor_name, actor_handle, actor_avatar, target_id)
               VALUES (?, ?, 'title', 'body', ?, 0, ?, ?, 'Actor', 'actor', '', ?)""",
            (notif_id, owner, ntype, created_at, sender, target),
        )
        conn.commit()
        conn.close()

    def _migrate(self):
        server.init_db()

    def _ids(self, ntype=None):
        conn = server.get_db()
        cursor = conn.cursor()
        if ntype:
            cursor.execute("SELECT id FROM notifications WHERE type = ? ORDER BY id", (ntype,))
        else:
            cursor.execute("SELECT id FROM notifications ORDER BY id")
        rows = [r["id"] for r in cursor.fetchall()]
        conn.close()
        return rows

    def test_01_earliest_created_at_wins_even_when_id_sorts_last(self):
        self._add("notif_z_first", "2026-01-01T00:00:00")
        self._add("notif_a_last", "2026-01-03T00:00:00")
        self._add("notif_m_middle", "2026-01-02T00:00:00")
        self._migrate()
        self.assertEqual(self._ids(), ["notif_z_first"])

    def test_02_equal_timestamps_use_id_as_tie_breaker(self):
        self._add("notif_tie_b", "2026-02-02T02:02:02")
        self._add("notif_tie_a", "2026-02-02T02:02:02")
        self._migrate()
        self.assertEqual(self._ids(), ["notif_tie_a"])

    def test_03_missing_and_empty_timestamps_sort_after_real_timestamps(self):
        self._add("notif_null", None)
        self._add("notif_empty", "")
        self._add("notif_real", "2026-03-03T03:03:03")
        self._migrate()
        self.assertEqual(self._ids(), ["notif_real"])

    def test_04_two_missing_timestamps_use_id_tie_breaker(self):
        self._add("notif_null_z", None)
        self._add("notif_empty_a", "")
        self._migrate()
        self.assertEqual(self._ids(), ["notif_empty_a"])

    def test_05_unrelated_notification_types_and_legacy_rows_are_preserved(self):
        self._add("notif_follow", "2026-04-01T00:00:00", ntype="follow")
        self._add("notif_follow_dup", "2026-04-02T00:00:00", ntype="follow")
        self._add("notif_legacy_a", "2026-04-01T00:00:00", target="")
        self._add("notif_legacy_b", "2026-04-02T00:00:00", target="")
        self._add("notif_reaction_a", "2026-04-01T00:00:00")
        self._add("notif_reaction_b", "2026-04-02T00:00:00")
        self._migrate()
        self.assertEqual(self._ids("follow"), ["notif_follow", "notif_follow_dup"])
        self.assertEqual(self._ids(), [
            "notif_follow", "notif_follow_dup", "notif_legacy_a",
            "notif_legacy_b", "notif_reaction_a",
        ])

    def test_06_cleanup_is_idempotent_and_index_rejects_duplicates(self):
        self._add("notif_first", "2026-05-01T00:00:00")
        self._add("notif_second", "2026-05-02T00:00:00")
        self._migrate()
        self._migrate()
        self.assertEqual(self._ids(), ["notif_first"])
        conn = server.get_db()
        conn.execute(
            """INSERT OR IGNORE INTO notifications
               (id, user_id, title, body, type, is_read, created_at,
                sender_id, actor_name, actor_handle, actor_avatar, target_id)
               VALUES ('notif_after_index', ?, 't', 'b', 'reaction', 0,
                       '2026-05-03T00:00:00', ?, 'Actor', 'actor', '', ?)""",
            (OWNER, ACTOR, TARGET),
        )
        conn.commit()
        conn.close()
        self.assertEqual(self._ids(), ["notif_first"])

    def test_07_different_targets_and_actors_keep_separate_notifications(self):
        self._add("notif_target_a", "2026-06-01T00:00:00", target="post_a")
        self._add("notif_target_b", "2026-06-02T00:00:00", target="post_b")
        self._add("notif_actor_b", "2026-06-03T00:00:00", sender="u_other_actor")
        self._migrate()
        self.assertEqual(self._ids(), [
            "notif_actor_b", "notif_target_a", "notif_target_b",
        ])


if __name__ == "__main__":
    unittest.main(verbosity=2)
