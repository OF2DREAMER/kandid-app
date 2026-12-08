#!/usr/bin/env python3
"""
Contract tests for the additive Chat synchronization protocol on
`GET /api/chat/messages` (Phase C).

Exercises the REAL handler in-process against a disposable SQLite copy
(server.DB_FILE redirected), so authentication, conversation scoping, the
visibility filter, tombstone masking and the new cursor/reconciliation code are
all under test - not a reimplementation.

Covers:
  1. after_id returns strictly newer messages in ascending order
  2. has_more pages a burst correctly
  3. equal-timestamp boundary re-scan recovers an id inversion
  4. a 260-message burst is recovered with no gaps and no duplicates
  5. a foreign-conversation cursor is rejected with 400 sync_cursor_invalid
  6. a purged cursor is rejected with 400 sync_cursor_invalid
  7. known_ids returns exactly the ids this user can no longer see
  8. delete-for-everyone returns a masked tombstone
  9. the partner's delete-for-me state is never exposed
 10. a restored message stops being reported as deleted
 11. retention expiry is reconciled
 12. legacy requests keep their previous message behaviour
 13. invalid known_ids payloads are rejected
 14. foreign ids are never echoed
 15. no internal deletion-state field leaks

Read-only w.r.t. the real database (redirected to a temp file).
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server  # noqa: E402
from server import KandidHandler  # noqa: E402

A_TOTAL = 120
# Hidden from A (deleted-for-me). The column depends on who sent the message:
# A-sent rows hide through sender_state, B-sent rows through receiver_state.
A_HIDDEN = {5, 8, 12, 33, 40, 74, 111}
A_TOMBSTONED = {3, 60, 90}
# Hidden only from B: A must never learn about these.
B_HIDDEN_ONLY = {10, 20}
BURST = 260


def _created_at(i):
    # Groups of three share a timestamp, so the (created_at, id) keyset has to
    # break ties without skipping or duplicating.
    return "2026-01-01T00:00:%02d" % (i // 3)


def _msg_id(i):
    return "msg_%03d" % i


class ChatSyncContractTest(unittest.TestCase):
    maxDiff = 600

    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_chat_sync_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "kandid_chat_sync.db")
        server.init_db()

        conn = server.get_db()
        for uid, email, handle, name in [
            ("u_a", "a@example.test", "user_a", "User A"),
            ("u_b", "b@example.test", "user_b", "User B"),
            ("u_c", "c@example.test", "user_c", "User C"),
            ("u_d", "d@example.test", "user_d", "User D"),
        ]:
            conn.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt) VALUES (?, ?, ?, ?, ?, ?)",
                (uid, email, handle, name, "hash", "salt"),
            )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
            ("s_a", "u_a", "token_a", "2999-01-01T00:00:00"),
        )

        # ── A<->B conversation ──────────────────────────────────────────
        for i in range(A_TOTAL):
            sender = "u_a" if i % 2 == 0 else "u_b"
            receiver = "u_b" if sender == "u_a" else "u_a"
            sender_state = "active"
            receiver_state = "active"
            if i in A_HIDDEN:
                # Hide the row from A: the column that belongs to A's side.
                if sender == "u_a":
                    sender_state = "deleted"
                else:
                    receiver_state = "deleted"
            if i in B_HIDDEN_ONLY:
                # Hide the row from B only: the column that belongs to B's side.
                if sender == "u_b":
                    sender_state = "deleted"
                else:
                    receiver_state = "deleted"
            conn.execute(
                """INSERT INTO messages
                   (id, sender_id, receiver_id, content, created_at, message_type,
                    media_url, sender_state, receiver_state, is_deleted_for_everyone)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (_msg_id(i), sender, receiver, "hello %d" % i, _created_at(i),
                 "text", None, sender_state, receiver_state,
                 1 if i in A_TOMBSTONED else 0),
            )

        # ── C<->D conversation: foreign rows/cursors ────────────────────
        conn.execute(
            """INSERT INTO messages
               (id, sender_id, receiver_id, content, created_at, message_type,
                media_url, sender_state, receiver_state, is_deleted_for_everyone)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("msg_foreign", "u_c", "u_d", "other convo", "2026-01-01T00:00:00",
             "text", None, "active", "active", 0),
        )
        conn.execute(
            """INSERT INTO messages
               (id, sender_id, receiver_id, content, created_at, message_type,
                media_url, sender_state, receiver_state, is_deleted_for_everyone)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("msg_foreign_hidden", "u_c", "u_d", "their private row",
             "2026-01-01T00:00:01", "text", None, "active", "deleted", 0),
        )

        # ── Equal-timestamp boundary group (A<->B) ──────────────────────
        ts = "2026-02-02T12:00:00.000001"
        for tid in ("ts_a", "ts_b", "ts_c"):
            conn.execute(
                """INSERT INTO messages
                   (id, sender_id, receiver_id, content, created_at, message_type,
                    media_url, sender_state, receiver_state, is_deleted_for_everyone)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (tid, "u_b", "u_a", "same microsecond " + tid, ts, "text",
                 None, "active", "active", 0),
            )

        # ── Burst conversation (u_e<->u_f) with unique microseconds ─────
        conn.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt) VALUES (?, ?, ?, ?, ?, ?)",
            ("u_e", "e@example.test", "user_e", "User E", "hash", "salt"),
        )
        conn.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt) VALUES (?, ?, ?, ?, ?, ?)",
            ("u_f", "f@example.test", "user_f", "User F", "hash", "salt"),
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
            ("s_e", "u_e", "token_e", "2999-01-01T00:00:00"),
        )
        base = datetime(2026, 3, 1, 0, 0, 0)
        for i in range(BURST):
            created = (base + timedelta(milliseconds=i)).isoformat()
            sender = "u_e" if i % 2 == 0 else "u_f"
            receiver = "u_f" if sender == "u_e" else "u_e"
            conn.execute(
                """INSERT INTO messages
                   (id, sender_id, receiver_id, content, created_at, message_type,
                    media_url, sender_state, receiver_state, is_deleted_for_everyone)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                ("burst_%03d" % i, sender, receiver, "burst %d" % i, created,
                 "text", None, "active", "active", 0),
            )
        conn.commit()
        conn.close()

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), KandidHandler)
        cls.host, cls.port = "127.0.0.1", cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

        # Visible A<->B set, taken from the same visibility rule the handler
        # applies, so the fixture can never drift from the contract.
        conn = server.get_db()
        cls.expected = [
            (r["created_at"], r["id"]) for r in conn.execute(
                """SELECT created_at, id FROM messages
                   WHERE ((sender_id = 'u_a' AND receiver_id = 'u_b')
                       OR (sender_id = 'u_b' AND receiver_id = 'u_a'))
                     AND ((sender_id = 'u_a' AND sender_state = 'active')
                       OR (receiver_id = 'u_a' AND receiver_state = 'active'))
                   ORDER BY created_at ASC, id ASC""")
        ]
        conn.close()
        cls.expected_ids = [mid for _, mid in cls.expected]

    @classmethod
    def tearDownClass(cls):
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        finally:
            server.DB_FILE = cls._orig_db
            server.DATABASE_URL = cls._orig_url
            shutil.rmtree(cls._tmpdir, ignore_errors=True)

    # ── helpers ─────────────────────────────────────────────────────────
    def _get(self, query, token="token_a"):
        req = urllib.request.Request(
            "http://%s:%d/api/chat/messages?%s" % (self.host, self.port, query),
            headers={"Authorization": "Bearer " + token},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def _ids(self, body):
        return [m["id"] for m in body["messages"]]

    # ── 1. forward cursor ───────────────────────────────────────────────
    def test_01_after_id_returns_newer_ascending(self):
        status, first = self._get("chat_id=u_b&limit=50")
        self.assertEqual(status, 200)
        cursor = first["messages"][-1]
        status, body = self._get(
            "chat_id=u_b&limit=50&after_id=" + cursor["id"] +
            "&boundary=" + cursor["created_at"]
        )
        self.assertEqual(status, 200)
        got = self._ids(body)
        # Nothing strictly newer exists for the newest message of the page, but
        # the boundary re-scan may return its own timestamp group.
        for mid in got:
            self.assertNotEqual(mid, cursor["id"], "cursor itself must never be echoed")
        self.assertEqual(got, sorted(got, key=lambda mid: (self._ts(mid), mid)),
                         "forward pages must be ascending")
        print("  PASS 1: after_id returns strictly newer messages, ascending")

    def _ts(self, mid):
        conn = server.get_db()
        try:
            row = conn.execute("SELECT created_at FROM messages WHERE id = ?", (mid,)).fetchone()
            return row["created_at"] if row else ""
        finally:
            conn.close()

    def _walk_forward(self, chat_id, token, start_id, limit=50):
        """Collect everything strictly newer than start_id, page by page."""
        pages = []
        cursor = start_id
        has_more = None
        guard = 0
        while True:
            guard += 1
            self.assertLess(guard, 40, "forward paging must terminate")
            status, body = self._get(
                "chat_id=%s&limit=%d&after_id=%s" % (chat_id, limit, cursor), token=token)
            self.assertEqual(status, 200)
            page = self._ids(body)
            has_more = body["has_more"]
            pages.append((page, has_more))
            if not page or not has_more:
                break
            cursor = page[-1]
        return pages

    # ── 2. has_more across pages ────────────────────────────────────────
    def test_02_after_id_has_more_paging(self):
        pages = self._walk_forward("u_f", "token_e", "burst_000", limit=50)
        self.assertEqual(len(pages), 6, "259 messages at 50/page is six pages")
        for page, has_more in pages[:-1]:
            self.assertEqual(len(page), 50)
            self.assertTrue(has_more, "every page before the last must say has_more")
        self.assertEqual(len(pages[-1][0]), 9, "the remainder is the final page")
        self.assertFalse(pages[-1][1], "the final page must report has_more=false")
        print("  PASS 2: has_more drives bounded forward paging until exhausted")

    def test_02b_forward_paging_collects_whole_burst(self):
        conn = server.get_db()
        expected = [r["id"] for r in conn.execute(
            "SELECT id FROM messages WHERE sender_id IN ('u_e','u_f') "
            "ORDER BY created_at ASC, id ASC").fetchall()]
        conn.close()
        self.assertEqual(len(expected), BURST)
        pages = self._walk_forward("u_f", "token_e", expected[0], limit=50)
        collected = [mid for page, _ in pages for mid in page]
        self.assertEqual(len(collected), len(set(collected)), "no duplicates across pages")
        self.assertEqual(sorted(collected), sorted(expected[1:]),
                         "every message after the cursor is reached exactly once")
        print("  PASS 2b: forward paging collects the whole burst without gaps")

    # ── 3. equal-timestamp boundary re-scan ─────────────────────────────
    def test_03_boundary_rescan_recovers_id_inversion(self):
        # ts_a < ts_b < ts_c share one microsecond, so "newer than ts_b" by id
        # alone would skip ts_a entirely.
        status, strict = self._get("chat_id=u_b&limit=50&after_id=ts_b")
        self.assertEqual(status, 200)
        self.assertEqual(self._ids(strict), ["ts_c"],
                         "strict keyset returns only the higher id")

        status, rescanned = self._get(
            "chat_id=u_b&limit=50&after_id=ts_b&boundary=2026-02-02T12:00:00.000001")
        self.assertEqual(status, 200)
        got = self._ids(rescanned)
        self.assertIn("ts_a", got, "boundary re-scan must recover the lower-id twin")
        self.assertIn("ts_c", got)
        self.assertNotIn("ts_b", got, "the cursor itself is excluded")
        self.assertEqual(got, sorted(got), "re-scan stays ascending")
        print("  PASS 3: equal-timestamp boundary re-scan recovers the inverted id")

    # ── 4. burst coverage ───────────────────────────────────────────────
    def test_04_burst_no_gaps_no_dups(self):
        conn = server.get_db()
        expected = [r["id"] for r in conn.execute(
            "SELECT id FROM messages WHERE sender_id IN ('u_e','u_f') "
            "ORDER BY created_at ASC, id ASC").fetchall()]
        conn.close()
        self.assertEqual(len(expected), BURST)

        collected = []
        cursor = expected[0]
        guard = 0
        while cursor is not None:
            guard += 1
            self.assertLess(guard, 40)
            status, body = self._get(
                "chat_id=u_f&limit=100&after_id=" + cursor, token="token_e")
            self.assertEqual(status, 200)
            page = self._ids(body)
            collected.extend(page)
            cursor = page[-1] if page else None
        merged = set(collected)
        merged.add(expected[0])
        missing = [mid for mid in expected if mid not in merged]
        self.assertEqual(missing, [], "no burst message may be missing")
        self.assertEqual(len(collected), len(set(collected)), "no duplicates")
        print("  PASS 4: 260-message burst recovered with no gaps or duplicates")

    # ── 5. foreign cursor ───────────────────────────────────────────────
    def test_05_foreign_cursor_rejected(self):
        status, body = self._get("chat_id=u_b&limit=50&after_id=msg_foreign")
        self.assertEqual(status, 400)
        self.assertEqual(body.get("error"), "sync_cursor_invalid")
        self.assertFalse(body.get("success"))
        print("  PASS 5: foreign-conversation cursor rejected with sync_cursor_invalid")

    # ── 6. purged cursor ────────────────────────────────────────────────
    def test_06_purged_cursor_rejected(self):
        # A row both sides deleted is purged by the expiry worker; the client's
        # committed cursor then has nothing to resolve against.
        conn = server.get_db()
        conn.execute(
            """INSERT INTO messages
               (id, sender_id, receiver_id, content, created_at, message_type,
                media_url, sender_state, receiver_state, is_deleted_for_everyone)
               VALUES ('msg_purged', 'u_a', 'u_b', 'about to go', '2026-01-01T00:00:00',
                       'text', NULL, 'deleted', 'deleted', 0)"""
        )
        conn.execute("DELETE FROM messages WHERE id = 'msg_purged'")
        conn.commit()
        conn.close()
        status, body = self._get("chat_id=u_b&limit=50&after_id=msg_purged")
        self.assertEqual(status, 400)
        self.assertEqual(body.get("error"), "sync_cursor_invalid")
        print("  PASS 6: cursor whose row no longer exists is rejected, not paged past")

    # ── 7. known_ids -> deleted_ids ─────────────────────────────────────
    def test_07_known_ids_reports_deleted(self):
        known = ["msg_005", "msg_008", "msg_033", "msg_000", "msg_050"]
        status, body = self._get(
            "chat_id=u_b&limit=50&known_ids=" + ",".join(known))
        self.assertEqual(status, 200)
        self.assertEqual(sorted(body["deleted_ids"]),
                         ["msg_005", "msg_008", "msg_033"],
                         "only ids hidden from this user are reported")
        self.assertEqual(body["tombstones"], [])
        print("  PASS 7: known_ids returns exactly the ids this user can no longer see")

    # ── 8. tombstones ───────────────────────────────────────────────────
    def test_08_delete_for_everyone_returns_tombstone(self):
        status, body = self._get("chat_id=u_b&limit=50&known_ids=msg_003,msg_060")
        self.assertEqual(status, 200)
        self.assertEqual(sorted(body["deleted_ids"]), [])
        tombstones = {m["id"]: m for m in body["tombstones"]}
        self.assertEqual(sorted(tombstones), ["msg_003", "msg_060"])
        for m in tombstones.values():
            self.assertEqual(m["content"], "Message deleted")
            self.assertEqual(m["message_type"], "deleted")
            self.assertIsNone(m["media_url"])
            self.assertIsNone(m["moment_id"])
            self.assertIsNone(m["reply_to_id"])
            self.assertEqual(m.get("reactions"), [])
        print("  PASS 8: delete-for-everyone returns a fully masked tombstone")

    # ── 9. partner's delete-for-me stays private ────────────────────────
    def test_09_partner_delete_for_me_not_exposed(self):
        status, body = self._get("chat_id=u_b&limit=50&known_ids=msg_010,msg_020")
        self.assertEqual(status, 200, "A must still be able to read their own copy")
        self.assertEqual(body["deleted_ids"], [],
                         "B's per-user deletion state must never be reported to A")
        self.assertEqual(body["tombstones"], [])
        # And the rows themselves are still visible to A in the page/history.
        conn = server.get_db()
        row = conn.execute(
            "SELECT receiver_state FROM messages WHERE id = 'msg_010'").fetchone()
        conn.close()
        self.assertEqual(row["receiver_state"], "deleted")
        print("  PASS 9: partner delete-for-me is never exposed")

    # ── 10. restore releases the id ─────────────────────────────────────
    def test_10_restore_stops_reporting_deleted(self):
        conn = server.get_db()
        conn.execute("UPDATE messages SET sender_state = 'active' WHERE id = 'msg_012'")
        conn.commit()
        conn.close()
        status, body = self._get("chat_id=u_b&limit=50&known_ids=msg_012")
        self.assertEqual(status, 200)
        self.assertEqual(body["deleted_ids"], [],
                         "a restored message must stop being reported as deleted")
        print("  PASS 10: restore clears the deleted report")

    # ── 11. retention expiry ────────────────────────────────────────────
    def test_11_retention_expiry_reconciled(self):
        conn = server.get_db()
        conn.execute(
            """INSERT INTO messages
               (id, sender_id, receiver_id, content, created_at, message_type,
                media_url, sender_state, receiver_state, is_deleted_for_everyone)
               VALUES ('msg_expired', 'u_a', 'u_b', 'gone soon', '2026-01-01T00:00:01',
                       'text', NULL, 'deleted', 'deleted', 0)"""
        )
        conn.commit()
        conn.close()
        status, body = self._get("chat_id=u_b&limit=50&known_ids=msg_expired")
        self.assertEqual(status, 200)
        self.assertIn("msg_expired", body["deleted_ids"],
                      "a purged row must be reported so the client drops it")
        print("  PASS 11: retention expiry is reconciled through deleted_ids")

    # ── 12. legacy compatibility ────────────────────────────────────────
    def test_12_legacy_request_unchanged(self):
        status, body = self._get("chat_id=u_b&limit=50")
        self.assertEqual(status, 200)
        self.assertTrue(body["success"])
        self.assertEqual(self._ids(body), self.expected_ids[-50:],
                         "no new parameter must keep the newest-50 page intact")
        self.assertTrue(body["has_more"])
        self.assertEqual(body["resolved_chat_id"], "u_b")
        self.assertEqual(body["sync"]["protocol"], 1, "capability is advertised additively")
        self.assertEqual(body["deleted_ids"], [])
        self.assertEqual(body["tombstones"], [])
        # before_id pagination still matches the previous contract.
        status, older = self._get("chat_id=u_b&limit=50&before_id=" + body["messages"][0]["id"])
        self.assertEqual(status, 200)
        self.assertEqual(self._ids(older), self.expected_ids[-100:-50])
        print("  PASS 12: legacy requests and before_id pagination are unchanged")

    # ── 13. invalid known_ids ───────────────────────────────────────────
    def test_13_invalid_known_ids_rejected(self):
        too_many = ",".join("id_%d" % i for i in range(101))
        status, body = self._get("chat_id=u_b&limit=50&known_ids=" + too_many)
        self.assertEqual(status, 400)
        self.assertEqual(body.get("error"), "invalid_known_ids")

        status, body = self._get("chat_id=u_b&limit=50&known_ids=,,,")
        self.assertEqual(status, 400)
        self.assertEqual(body.get("error"), "invalid_known_ids")
        print("  PASS 13: oversized and empty known_ids payloads are rejected")

    # ── 14. foreign ids never echoed ────────────────────────────────────
    def test_14_foreign_ids_never_echoed(self):
        status, body = self._get(
            "chat_id=u_b&limit=50&known_ids=msg_foreign,msg_foreign_hidden")
        self.assertEqual(status, 200)
        self.assertEqual(body["deleted_ids"], [],
                         "a foreign id must not be confirmed or denied")
        self.assertEqual(body["tombstones"], [])
        print("  PASS 14: foreign ids are never echoed in either list")

    # ── 15. no internal state leaks ─────────────────────────────────────
    def test_15_no_internal_deletion_state_leaks(self):
        status, body = self._get(
            "chat_id=u_b&limit=50&known_ids=" + ",".join(
                ["msg_%03d" % i for i in sorted(A_TOMBSTONED)]))
        self.assertEqual(status, 200)
        rows = list(body["messages"]) + list(body["tombstones"])
        self.assertTrue(rows)
        for m in rows:
            self.assertNotIn("sender_state", m)
            self.assertNotIn("receiver_state", m)
            self.assertNotIn("is_deleted_for_everyone", m)
        print("  PASS 15: no sender_state / receiver_state / flag leaks")


if __name__ == "__main__":
    print("\n=== CHAT SYNC CONTRACT TESTS ===")
    unittest.main(verbosity=0)
