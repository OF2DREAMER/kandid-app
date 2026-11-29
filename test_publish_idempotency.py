#!/usr/bin/env python3
"""
Publish idempotency coverage for POST /api/moments/capture.

The failure being fixed:
  client times out (or is double-tapped) while the server is still uploading
  media / committing -> the retry creates a SECOND post for one capture.

These tests drive the REAL request handler (no mocked endpoint) over a socket
pair against a temporary SQLite database:

  A. Sequential replay of the same client_post_id returns the first post and
     creates exactly one row.
  B. Concurrent duplicates resolve to exactly one row through the partial
     unique index (not through the pre-INSERT SELECT).
  C. Side effects (XP, quest progress, cluster membership, viral graph events)
     execute exactly once.
  D. Idempotency is scoped to the authenticated user.
  E. Legacy clients without client_post_id keep working unchanged.
  F. Malformed ids are rejected before any upload.
  G. The database itself rejects a duplicate (user_id, client_post_id) insert,
     which is the property that makes the endpoint safe under concurrency.

A PostgreSQL class runs only when KANDID_TEST_POSTGRES_URL is set; it never
touches any other database. Without it the SQLite coverage above still runs.

Run: python3 test_publish_idempotency.py
"""

import json
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
import unittest
import urllib.parse
import uuid
from datetime import datetime, timedelta
from unittest.mock import patch

# Configure the environment BEFORE importing server (project convention).
os.environ.pop("DATABASE_URL", None)
os.environ["ENVIRONMENT"] = "development"

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server
from server import KandidHandler

TOKEN_A = "test_token_pub_user_a"
TOKEN_B = "test_token_pub_user_b"
MEDIA_MAIN = "/uploads/idem_main.jpg"
MEDIA_PIP = "/uploads/idem_pip.jpg"


class PublishIdempotencyBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_idem_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "kandid_idem.db")
        server.init_db()

        conn = server.get_db()
        cursor = conn.cursor()
        now_iso = datetime.now().isoformat()
        future_iso = (datetime.now() + timedelta(days=1)).isoformat()
        for uid, email, handle, token in (
            ("u_pub_a", "pub_a@example.test", "pub_a", TOKEN_A),
            ("u_pub_b", "pub_b@example.test", "pub_b", TOKEN_B),
        ):
            cursor.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt) VALUES (?, ?, ?, ?, ?, ?)",
                (uid, email, handle, "User " + handle, "test_hash", "test_salt"),
            )
            cursor.execute(
                "INSERT INTO sessions (id, token, user_id, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
                ("sess_" + uid, token, uid, future_iso, now_iso),
            )
        conn.commit()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        server.DATABASE_URL = cls._orig_url
        server.DB_FILE = cls._orig_db
        shutil.rmtree(cls._tmpdir, ignore_errors=True)

    # -- helpers ---------------------------------------------------------
    def _request(self, path, token=None, method="POST", body=None):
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

        body_bytes = json.dumps(body).encode("utf-8") if body is not None else b""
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

        raw = b"".join(chunks).decode("utf-8", "replace")
        headers_part, _, body_part = raw.partition("\r\n\r\n")
        status_line = headers_part.splitlines()[0] if headers_part else "HTTP/1.1 0"
        status_code = int(status_line.split()[1])
        try:
            parsed = json.loads(body_part)
        except Exception:
            parsed = body_part
        return status_code, parsed

    def _capture(self, token, client_post_id=None, **overrides):
        body = {
            "caption": "idempotency test",
            "mainImg": MEDIA_MAIN,
            "pipImg": MEDIA_PIP,
        }
        if client_post_id is not None:
            body["client_post_id"] = client_post_id
        body.update(overrides)
        return self._request("/api/moments/capture", token=token, body=body)

    def _rows(self, sql, params=()):
        conn = server.get_db()
        try:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            return cursor.fetchall()
        finally:
            conn.close()

    def _count(self, sql, params=()):
        return len(self._rows(sql, params))

    def _make_cluster(self):
        """Insert an originator post + active public cluster; returns cluster id."""
        conn = server.get_db()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, caption) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("post_origin_idem", "u_pub_b", "Origin", "pub_b", MEDIA_MAIN, MEDIA_PIP, "origin"),
        )
        cursor.execute(
            "INSERT INTO moment_clusters (id, cluster_type, originating_context, originator_moment_id, "
            "originator_user_id, community_id, visibility, status) VALUES (?, 'context', 'Quad', ?, ?, '', 'public', 'active')",
            ("cls_idem_1", "post_origin_idem", "u_pub_b"),
        )
        conn.commit()
        conn.close()
        return "cls_idem_1"


class ASequentialReplay(PublishIdempotencyBase):
    def test_01_first_request_creates_and_second_replays(self):
        cid = "cid-seq-00000001"
        s1, b1 = self._capture(TOKEN_A, cid)
        s2, b2 = self._capture(TOKEN_A, cid)

        self.assertEqual(s1, 201, b1)
        self.assertTrue(b1.get("success"))
        self.assertFalse(b1.get("duplicate"), "a first request must not be marked duplicate")
        first_id = b1["post"]["id"]

        self.assertEqual(s2, 200, b2)
        self.assertTrue(b2.get("success"))
        self.assertTrue(b2.get("duplicate"), "a replay must be identified explicitly")
        self.assertEqual(b2["post"]["id"], first_id, "replay must return the SAME post id")

        self.assertEqual(
            self._count("SELECT id FROM posts WHERE user_id = ? AND client_post_id = ?", ("u_pub_a", cid)),
            1,
            "exactly one row may exist for (user, client_post_id)",
        )

    def test_02_replay_does_not_award_xp_or_quest_twice(self):
        cid = "cid-seq-00000002"
        self._capture(TOKEN_B, cid)
        self._capture(TOKEN_B, cid)

        xp_rows = self._rows("SELECT amount, reason FROM xp_history WHERE user_id = ?", ("u_pub_b",))
        self.assertEqual(len(xp_rows), 1, f"XP granted {len(xp_rows)} times: {xp_rows}")
        self.assertEqual(xp_rows[0][0], 50)

        quest_rows = self._rows("SELECT moment_captured FROM quest_progress WHERE user_id = ?", ("u_pub_b",))
        self.assertEqual(len(quest_rows), 1)
        self.assertEqual(quest_rows[0][0], 1)

    def test_03_payload_camelcase_alias_and_media_are_stable(self):
        cid = "cid-seq-00000003"
        s1, b1 = self._capture(TOKEN_A, None, clientPostId=cid)
        s2, b2 = self._capture(TOKEN_A, None, clientPostId=cid)
        self.assertEqual((s1, s2), (201, 200))
        self.assertEqual(b1["post"]["id"], b2["post"]["id"])
        self.assertEqual(b2["post"]["main_img"], MEDIA_MAIN)


class BConcurrentDuplicates(PublishIdempotencyBase):
    def test_04_concurrent_same_id_creates_one_post(self):
        cid = "cid-conc-0000001"
        n = 6
        barrier = threading.Barrier(n)
        results = []
        lock = threading.Lock()

        def worker():
            barrier.wait()
            out = self._capture(TOKEN_A, cid)
            with lock:
                results.append(out)

        threads = [threading.Thread(target=worker) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(len(results), n)
        for status, body in results:
            self.assertIn(status, (200, 201), f"unexpected response: {status} {body}")
            self.assertTrue(body.get("success"), body)
        ids = {body["post"]["id"] for _, body in results}
        self.assertEqual(len(ids), 1, f"concurrent duplicates produced {len(ids)} posts: {ids}")
        self.assertEqual(
            self._count("SELECT id FROM posts WHERE user_id = ? AND client_post_id = ?", ("u_pub_a", cid)),
            1,
        )
        self.assertEqual(
            self._count("SELECT id FROM xp_history WHERE user_id = ? AND reason = ?", ("u_pub_a", "Kindid Moment captured")),
            1,
            "XP must be granted once even under concurrency",
        )


class CClusterSideEffectsOnce(PublishIdempotencyBase):
    def test_05_perspective_replay_keeps_one_membership_and_one_event(self):
        cluster_id = self._make_cluster()
        cid = "cid-clst-0000001"

        s1, b1 = self._capture(TOKEN_A, cid, cluster_id=cluster_id)
        s2, b2 = self._capture(TOKEN_A, cid, cluster_id=cluster_id)

        self.assertEqual((s1, s2), (201, 200), (b1, b2))
        self.assertEqual(b1["post"]["id"], b2["post"]["id"])

        self.assertEqual(
            self._count("SELECT id FROM posts WHERE user_id = ? AND client_post_id = ?", ("u_pub_a", cid)), 1
        )
        self.assertEqual(
            self._count("SELECT id FROM moment_cluster_members WHERE cluster_id = ? AND user_id = ?", (cluster_id, "u_pub_a")),
            1,
            "cluster membership must not be duplicated by a replay",
        )
        self.assertEqual(
            self._count(
                "SELECT id FROM viral_graph_events WHERE event_type = ? AND cluster_id = ?", ("PERSPECTIVE_ADDED", cluster_id)
            ),
            1,
            "viral graph events must not be replayed",
        )


class DUserScoping(PublishIdempotencyBase):
    def test_06_same_id_different_users_are_independent(self):
        cid = "cid-shared-000001"
        s_a, b_a = self._capture(TOKEN_A, cid)
        s_b, b_b = self._capture(TOKEN_B, cid)

        self.assertEqual((s_a, s_b), (201, 201), (b_a, b_b))
        self.assertNotEqual(b_a["post"]["id"], b_b["post"]["id"], "each user gets their own post")
        self.assertEqual(b_a["post"]["user_id"], "u_pub_a")
        self.assertEqual(b_b["post"]["user_id"], "u_pub_b")

    def test_07_user_b_cannot_replay_user_as_post(self):
        cid = "cid-scope-0000001"
        self._capture(TOKEN_A, cid)
        # B reuses A's id: must create B's own post, never return A's.
        status, body = self._capture(TOKEN_B, cid)
        self.assertEqual(status, 201, body)
        self.assertEqual(body["post"]["user_id"], "u_pub_b")


class ELegacyAndValidation(PublishIdempotencyBase):
    def test_08_missing_client_id_still_creates_posts(self):
        before = self._count("SELECT id FROM posts WHERE user_id = ?", ("u_pub_a",))
        s1, b1 = self._capture(TOKEN_A, None)
        s2, b2 = self._capture(TOKEN_A, None)
        self.assertEqual((s1, s2), (201, 201), (b1, b2))
        self.assertEqual(self._count("SELECT id FROM posts WHERE user_id = ?", ("u_pub_a",)), before + 2)
        self.assertIsNone(b1["post"].get("client_post_id"))
        self.assertIsNone(b2["post"].get("client_post_id"))

    def test_09_invalid_client_id_rejected_without_writing(self):
        before = self._count("SELECT id FROM posts", ())
        for bad in ("short", "has space here", "x" * 65, "semi;colon;value", "../../etc/passwd"):
            status, body = self._capture(TOKEN_A, bad)
            self.assertEqual(status, 400, f"{bad!r} -> {status} {body}")
            self.assertEqual(body.get("code"), "INVALID_CLIENT_POST_ID")
        self.assertEqual(self._count("SELECT id FROM posts", ()), before)


class FDatabaseAuthority(PublishIdempotencyBase):
    def test_10_partial_unique_index_exists_and_rejects_duplicates(self):
        rows = self._rows(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name = 'idx_posts_user_client_post'"
        )
        self.assertEqual(len(rows), 1, "the partial unique index must exist")

        cid = "cid-dbguar-000001"
        self._capture(TOKEN_A, cid)

        conn = server.get_db()
        try:
            import sqlite3

            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, client_post_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("post_forced_dup", "u_pub_a", "Dup", "pub_a", MEDIA_MAIN, MEDIA_PIP, cid),
                )
            conn.rollback()
        finally:
            conn.close()

    def test_11_multiple_nulls_remain_allowed(self):
        for _ in range(2):
            status, body = self._capture(TOKEN_A, None)
            self.assertEqual(status, 201, body)
        nulls = self._count(
            "SELECT id FROM posts WHERE user_id = ? AND client_post_id IS NULL", ("u_pub_a",)
        )
        self.assertGreaterEqual(nulls, 2, "the partial index must not constrain NULL keys")


# ---------------------------------------------------------------------------
# PostgreSQL parity
# ---------------------------------------------------------------------------
PG_CONCURRENT_REQUESTS = 6
PG_CONCURRENCY_ROUNDS = 3


def _sqlstate(exc):
    """PostgreSQL SQLSTATE from a driver exception (psycopg2 or pg8000)."""
    state = getattr(exc, "pgcode", None) or getattr(exc, "sqlstate", None)
    if state:
        return str(state)
    args = getattr(exc, "args", ())
    if args and isinstance(args[0], dict):
        return str(args[0].get("C", ""))
    return ""


def _pg_request(path, token, body, timeout=30.0):
    """Drive the REAL handler over a socket pair. Returns (status, payload)."""
    s1, s2 = socket.socketpair()

    class DummyServer:
        pass

    def run_handler():
        try:
            KandidHandler(s1, ("127.0.0.1", 12345), DummyServer())
        except BaseException:
            pass
        finally:
            try:
                s1.close()
            except Exception:
                pass

    t = threading.Thread(target=run_handler, daemon=True)
    t.start()

    raw_body = json.dumps(body).encode("utf-8")
    req = (
        f"POST {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
        f"Authorization: Bearer {token}\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(raw_body)}\r\n\r\n"
    ).encode("utf-8") + raw_body

    s2.settimeout(timeout)
    s2.sendall(req)
    try:
        s2.shutdown(socket.SHUT_WR)
    except OSError:
        pass

    chunks = []
    while True:
        try:
            chunk = s2.recv(8192)
        except socket.timeout:
            break
        if not chunk:
            break
        chunks.append(chunk)
    s2.close()
    t.join(timeout=timeout)

    raw = b"".join(chunks).decode("utf-8", "replace")
    head_part, _, body_part = raw.partition("\r\n\r\n")
    status_line = head_part.splitlines()[0] if head_part else "HTTP/1.1 0"
    status = int(status_line.split()[1])
    try:
        payload = json.loads(body_part)
    except Exception:
        payload = body_part
    return status, payload



class _FakePgError(Exception):
    """psycopg2-shaped exception (pgcode + diag.constraint_name)."""

    def __init__(self, pgcode, constraint=None, message="fake pg error"):
        Exception.__init__(self, message)
        self.pgcode = pgcode
        if constraint is not None:
            self.diag = type("_Diag", (), {"constraint_name": constraint})()


class _FakePg8000Error(Exception):
    """pg8000-shaped exception (server diagnostic mapping in args[0])."""

    def __init__(self, diagnostic):
        Exception.__init__(self, diagnostic)
        self.args = (diagnostic,)


class HUniqueViolationClassification(PublishIdempotencyBase):
    """Only a real publish duplicate may be treated as an idempotent replay.

    Foreign-key, NOT NULL, CHECK and unrelated unique violations are integrity
    errors too; before this fix every IntegrityError became a 409 PUBLISH_CONFLICT.
    """

    def _exec(self, sql, params=()):
        conn = server.get_db()
        try:
            cursor = conn.cursor()
            cursor.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def test_01_sqlite_publish_duplicate_is_a_conflict(self):
        cid = "cid-cls-" + uuid.uuid4().hex[:8]
        post_sql = (
            "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, client_post_id)"
            " VALUES (?, 'u_pub_a', 'A', 'pub_a', ?, ?, ?)"
        )
        self._exec(post_sql, ("post_cls_" + uuid.uuid4().hex[:8], MEDIA_MAIN, MEDIA_PIP, cid))
        with self.assertRaises(sqlite3.IntegrityError) as ctx:
            self._exec(post_sql, ("post_cls_" + uuid.uuid4().hex[:8], MEDIA_MAIN, MEDIA_PIP, cid))
        exc = ctx.exception
        self.assertTrue(server.is_unique_violation(exc), exc)
        self.assertTrue(server.is_duplicate_publish_violation(exc), exc)

    def test_02_sqlite_unrelated_unique_is_not_a_publish_conflict(self):
        with self.assertRaises(sqlite3.IntegrityError) as ctx:
            self._exec(
                "INSERT INTO users (id, email, handle, name, password_hash, salt)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                ("u_cls_" + uuid.uuid4().hex[:8], "pub_a@example.test",
                 "clsdup" + uuid.uuid4().hex[:6], "Dup", "h", "s"),
            )
        exc = ctx.exception
        self.assertTrue(server.is_unique_violation(exc), exc)
        self.assertFalse(server.is_duplicate_publish_violation(exc), exc)

    def test_03_sqlite_foreign_key_violation_is_not_a_conflict(self):
        with self.assertRaises(sqlite3.IntegrityError) as ctx:
            self._exec(
                "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img)"
                " VALUES (?, 'no_such_user', 'A', 'a', ?, ?)",
                ("post_fk_" + uuid.uuid4().hex[:8], MEDIA_MAIN, MEDIA_PIP),
            )
        exc = ctx.exception
        self.assertFalse(server.is_unique_violation(exc), exc)
        self.assertFalse(server.is_duplicate_publish_violation(exc), exc)

    def test_04_sqlite_not_null_violation_is_not_a_conflict(self):
        with self.assertRaises(sqlite3.IntegrityError) as ctx:
            self._exec(
                "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img)"
                " VALUES (?, 'u_pub_a', 'A', 'a', NULL, ?)",
                ("post_nn_" + uuid.uuid4().hex[:8], MEDIA_PIP),
            )
        exc = ctx.exception
        self.assertFalse(server.is_unique_violation(exc), exc)
        self.assertFalse(server.is_duplicate_publish_violation(exc), exc)

    def test_05_psycopg2_shape_uses_sqlstate_and_constraint(self):
        ours = _FakePgError("23505", server.PUBLISH_UNIQUE_CONSTRAINT)
        self.assertTrue(server.is_unique_violation(ours))
        self.assertTrue(server.is_duplicate_publish_violation(ours))

        foreign = _FakePgError("23505", "users_email_key")
        self.assertTrue(server.is_unique_violation(foreign))
        self.assertFalse(server.is_duplicate_publish_violation(foreign), "another unique index must not be a replay")

        unnamed = _FakePgError("23505")
        self.assertTrue(server.is_unique_violation(unnamed))
        self.assertTrue(server.is_duplicate_publish_violation(unnamed), "23505 with no constraint name falls back")

        fk = _FakePgError("23503", "posts_user_id_fkey")
        self.assertFalse(server.is_unique_violation(fk))
        self.assertFalse(server.is_duplicate_publish_violation(fk))

        not_null = _FakePgError("23502")
        self.assertFalse(server.is_unique_violation(not_null))
        self.assertFalse(server.is_duplicate_publish_violation(not_null))

        check = _FakePgError("23514")
        self.assertFalse(server.is_unique_violation(check))
        self.assertFalse(server.is_duplicate_publish_violation(check))

    def test_06_pg8000_shape_uses_the_diagnostic_mapping(self):
        ours = _FakePg8000Error({"C": "23505", "n": server.PUBLISH_UNIQUE_CONSTRAINT, "M": "duplicate key"})
        self.assertEqual(server._pg_sqlstate(ours), "23505")
        self.assertEqual(server._pg_constraint_name(ours), server.PUBLISH_UNIQUE_CONSTRAINT)
        self.assertTrue(server.is_unique_violation(ours))
        self.assertTrue(server.is_duplicate_publish_violation(ours))

        foreign = _FakePg8000Error({"C": "23505", "n": "sessions_token_key"})
        self.assertTrue(server.is_unique_violation(foreign))
        self.assertFalse(server.is_duplicate_publish_violation(foreign))

        fk = _FakePg8000Error({"C": "23503", "n": "posts_user_id_fkey"})
        self.assertFalse(server.is_unique_violation(fk))
        self.assertFalse(server.is_duplicate_publish_violation(fk))

    def test_07_error_text_alone_is_not_enough(self):
        for exc in (
            Exception("duplicate key value violates unique constraint \"idx_posts_user_client_post\""),
            Exception("UNIQUE constraint failed: posts.user_id, posts.client_post_id"),
            Exception("23505"),
        ):
            self.assertFalse(server.is_unique_violation(exc), exc)
            self.assertFalse(server.is_duplicate_publish_violation(exc), exc)


class ICaptureAtomicity(PublishIdempotencyBase):
    """A capture is one transaction: post + quest + XP + cluster effects all or none."""

    _seq = 0

    def _fresh_user(self):
        ICaptureAtomicity._seq += 1
        uid = "u_atomic_%d" % ICaptureAtomicity._seq
        token = "tok_atomic_%d_%s" % (ICaptureAtomicity._seq, uuid.uuid4().hex[:8])
        conn = server.get_db()
        try:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt) VALUES (?, ?, ?, ?, ?, ?)",
                (uid, uid + "@example.test", uid, "Atomic", "h", "s"),
            )
            cursor.execute(
                "INSERT INTO sessions (id, token, user_id, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
                ("sess_" + token, token, uid, "2099-01-01T00:00:00", "2026-01-01T00:00:00"),
            )
            conn.commit()
        finally:
            conn.close()
        return uid, token

    def _ensure_cluster(self):
        """Create the shared origin post + cluster once per class run."""
        conn = server.get_db()
        try:
            exists = conn.execute(
                "SELECT id FROM moment_clusters WHERE id = ?", ("cls_idem_1",)
            ).fetchone()
        finally:
            conn.close()
        if exists:
            return "cls_idem_1"
        return self._make_cluster()

    def test_01_xp_failure_rolls_back_post_and_quest(self):
        uid, token = self._fresh_user()
        cid = "cid-atomic-xp-" + uuid.uuid4().hex[:8]
        with patch.object(server, "award_xp", side_effect=RuntimeError("injected xp failure")):
            status, payload = self._capture(token, cid)
        self.assertIn(status, (0, 500), payload)
        self.assertEqual(
            self._count("SELECT id FROM posts WHERE user_id = ? AND client_post_id = ?", (uid, cid)),
            0, "the post row must not survive a failed side effect",
        )
        self.assertEqual(self._count("SELECT user_id FROM quest_progress WHERE user_id = ?", (uid,)), 0)
        self.assertEqual(self._count("SELECT id FROM xp_history WHERE user_id = ?", (uid,)), 0)

    def test_02_viral_event_failure_rolls_back_membership_and_post(self):
        cluster_id = self._ensure_cluster()
        uid, token = self._fresh_user()
        cid = "cid-atomic-viral-" + uuid.uuid4().hex[:8]
        with patch.object(server, "record_viral_graph_event", side_effect=RuntimeError("injected viral failure")):
            status, payload = self._capture(token, cid, cluster_id=cluster_id)
        self.assertIn(status, (0, 500), payload)
        self.assertEqual(
            self._count("SELECT id FROM posts WHERE user_id = ? AND client_post_id = ?", (uid, cid)), 0
        )
        self.assertEqual(
            self._count("SELECT id FROM moment_cluster_members WHERE cluster_id = ? AND user_id = ?", (cluster_id, uid)),
            0, "cluster membership must roll back with the post",
        )
        self.assertEqual(
            self._count("SELECT id FROM viral_graph_events WHERE cluster_id = ? AND actor_user_id = ?", (cluster_id, uid)),
            0,
        )
        self.assertEqual(self._count("SELECT id FROM xp_history WHERE user_id = ?", (uid,)), 0)

    def test_03_notification_failure_rolls_back_the_capture(self):
        cluster_id = self._ensure_cluster()
        # Give the cluster an existing participant so a notification is attempted.
        conn = server.get_db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO moment_cluster_members (id, cluster_id, user_id, moment_id, participation_type, joined_at)"
                " VALUES ('clsm_origin_idem', ?, 'u_pub_b', 'post_origin_idem', 'perspective', '2026-01-01T00:00:00')",
                (cluster_id,),
            )
            conn.commit()
        finally:
            conn.close()

        uid, token = self._fresh_user()
        cid = "cid-atomic-notif-" + uuid.uuid4().hex[:8]
        with patch.object(server, "send_calm_cluster_notification", side_effect=RuntimeError("injected notif failure")):
            status, payload = self._capture(token, cid, cluster_id=cluster_id)
        self.assertIn(status, (0, 500), payload)
        self.assertEqual(
            self._count("SELECT id FROM posts WHERE user_id = ? AND client_post_id = ?", (uid, cid)), 0
        )
        self.assertEqual(
            self._count(
                "SELECT id FROM notifications WHERE user_id = ? AND type = 'cluster_perspective'",
                ("u_pub_b",),
            ), 0
        )

@unittest.skipUnless(
    os.environ.get("KANDID_TEST_POSTGRES_URL"),
    "set KANDID_TEST_POSTGRES_URL to a disposable PostgreSQL database to run the PG parity checks",
)
class GPostgresParity(unittest.TestCase):
    """PostgreSQL parity for publish idempotency.

    SAFETY: refuses to run against any non-loopback host or a database whose name
    does not end in "_test", so it can never point at production or a shared
    application database.

    DRIVER: the concurrency test requires psycopg2 (DictCursor rows). The
    pg8000-only fallback cannot serve POST /api/moments/capture because
    get_current_user() does dict(row) on tuple rows; that is a pre-existing
    runtime issue tracked separately, and this test fails loudly instead of
    skipping when psycopg2 is absent.
    """

    _created_users = []
    _driver = None

    @classmethod
    def setUpClass(cls):
        url = os.environ["KANDID_TEST_POSTGRES_URL"]
        cls._url = url
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").strip().lower()
        dbname = (parsed.path or "").lstrip("/")
        if host not in ("127.0.0.1", "localhost", "::1") and not host.startswith("/"):
            raise AssertionError(
                "refusing to run: KANDID_TEST_POSTGRES_URL must point at a loopback/disposable host "
                f"(got {host!r})"
            )
        if not dbname.endswith("_test"):
            raise AssertionError(
                "refusing to run: database name must end with '_test' (got %r)" % dbname
            )
        try:
            import psycopg2  # noqa: F401
            cls._driver = "psycopg2 " + psycopg2.__version__
        except ImportError:
            cls._driver = None
        os.environ["DB_POOL_MAX"] = os.environ.get("DB_POOL_MAX", "24")
        cls._orig_url = server.DATABASE_URL
        cls._orig_env = os.environ.get("ENVIRONMENT")
        server.DATABASE_URL = url
        os.environ["ENVIRONMENT"] = "development"
        server.init_db()
        print(f"\n[PG] host={host} db={dbname} driver={cls._driver or 'psycopg2 MISSING'}")

    @classmethod
    def tearDownClass(cls):
        # Only rows owned by this test's synthetic users are removed.
        try:
            conn = server.get_db()
            cur = conn.cursor()
            for uid in cls._created_users:
                for table in ("viral_graph_events", "moment_cluster_members", "xp_history",
                              "quest_progress", "notifications", "posts", "sessions"):
                    try:
                        if table == "viral_graph_events":
                            cur.execute("DELETE FROM viral_graph_events WHERE actor_user_id = ?", (uid,))
                        elif table == "notifications":
                            cur.execute("DELETE FROM notifications WHERE user_id = ?", (uid,))
                        else:
                            col = "user_id" if table != "posts" else "user_id"
                            cur.execute(f"DELETE FROM {table} WHERE {col} = ?", (uid,))
                    except Exception:
                        pass
                try:
                    cur.execute("DELETE FROM users WHERE id = ?", (uid,))
                except Exception:
                    pass
            conn.commit()
            conn.close()
        finally:
            server.DATABASE_URL = cls._orig_url
            if cls._orig_env is None:
                os.environ.pop("ENVIRONMENT", None)
            else:
                os.environ["ENVIRONMENT"] = cls._orig_env

    # -- helpers ---------------------------------------------------------
    def _sql(self, sql, params=(), fetch=False):
        conn = server.get_db()
        try:
            cur = conn.cursor()
            cur.execute(sql, params)
            rows = cur.fetchall() if fetch else None
            conn.commit()
            return rows
        finally:
            conn.close()

    def _scalar(self, sql, params=()):
        rows = self._sql(sql, params, fetch=True)
        return rows[0][0] if rows else None

    def _make_user(self, prefix="pgidem"):
        uid = f"{prefix}_{uuid.uuid4().hex[:10]}"
        token = f"tok_{uuid.uuid4().hex}"
        self._sql(
            "INSERT INTO users (id, email, handle, name, password_hash, salt) VALUES (?, ?, ?, ?, ?, ?)",
            (uid, uid + "@example.test", uid, "PG " + uid, "h", "s"),
        )
        self._sql(
            "INSERT INTO sessions (id, token, user_id, expires_at, created_at) "
            "VALUES (?, ?, ?, '2099-01-01T00:00:00', '2026-01-01T00:00:00')",
            ("sess_" + uid, token, uid),
        )
        self._created_users.append(uid)
        return uid, token

    def _capture(self, token, client_post_id=None, caption="pg idem"):
        body = {"caption": caption, "mainImg": MEDIA_MAIN, "pipImg": MEDIA_PIP}
        if client_post_id is not None:
            body["client_post_id"] = client_post_id
        return _pg_request("/api/moments/capture", token, body)

    # -- 1. schema -------------------------------------------------------
    def test_01_column_and_partial_index_exist(self):
        col = self._sql(
            "SELECT data_type, is_nullable FROM information_schema.columns "
            "WHERE table_name = 'posts' AND column_name = 'client_post_id'",
            fetch=True,
        )
        self.assertEqual(len(col), 1, "posts.client_post_id must exist")
        self.assertEqual(str(col[0][0]).lower(), "text")
        self.assertEqual(str(col[0][1]).upper(), "YES", "client_post_id must be nullable")

        rows = self._sql(
            "SELECT indexdef FROM pg_indexes WHERE indexname = 'idx_posts_user_client_post'",
            fetch=True,
        )
        self.assertEqual(len(rows), 1, "partial unique index must exist")
        indexdef = str(rows[0][0])
        lowered = indexdef.lower()
        # Both sides normalised to lower case: PostgreSQL normalises the stored
        # definition to upper case and parenthesises the predicate.
        self.assertIn("unique index", lowered, indexdef)
        self.assertIn("(user_id, client_post_id)", lowered, indexdef)
        self.assertIn("client_post_id is not null", lowered, indexdef)
        self.assertIn("where", lowered, indexdef)

    # -- 2. SQLSTATE -----------------------------------------------------
    def test_02_database_rejects_duplicate_pair_with_sqlstate_23505(self):
        uid, token = self._make_user()
        cid = "pgcid-" + uuid.uuid4().hex[:12]
        status, body = self._capture(token, cid)
        self.assertEqual(status, 201, body)

        conn = server.get_db()
        try:
            cur = conn.cursor()
            with self.assertRaises(Exception) as ctx:
                cur.execute(
                    "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, client_post_id) "
                    "VALUES (?, ?, 'PG', 'pg', ?, ?, ?)",
                    ("post_dup_probe_" + uuid.uuid4().hex[:6], uid, MEDIA_MAIN, MEDIA_PIP, cid),
                )
                conn.commit()
            exc = ctx.exception
            self.assertEqual(_sqlstate(exc), "23505", f"unexpected SQLSTATE for {exc!r}")
            self.assertTrue(server.is_unique_violation(exc))
            conn.rollback()
        finally:
            conn.close()

        self.assertEqual(
            self._scalar("SELECT COUNT(*) FROM posts WHERE user_id = ? AND client_post_id = ?", (uid, cid)),
            1,
        )

    # -- 3. endpoint concurrency (3 rounds, fresh identities each) -------
    def test_03_concurrent_duplicate_publish_creates_single_post(self):
        self.assertIsNotNone(
            self._driver,
            "psycopg2 is required for PostgreSQL endpoint tests: the pg8000 fallback cannot "
            "serve /api/moments/capture (get_current_user rows are tuples). "
            "Install psycopg2-binary to run this test.",
        )

        for round_no in range(1, PG_CONCURRENCY_ROUNDS + 1):
            uid, token = self._make_user()
            cid = "pgconc-" + uuid.uuid4().hex[:12]
            barrier = threading.Barrier(PG_CONCURRENT_REQUESTS)
            results = []
            errors = []
            lock = threading.Lock()

            def worker():
                try:
                    barrier.wait(timeout=20)
                except BaseException as exc:  # BrokenBarrierError and friends
                    with lock:
                        errors.append(f"barrier: {type(exc).__name__}: {exc}")
                    return
                try:
                    status, body = self._capture(token, cid)
                    with lock:
                        results.append((status, body))
                except BaseException:
                    with lock:
                        errors.append(traceback.format_exc())

            threads = [
                threading.Thread(target=worker, daemon=True)
                for _ in range(PG_CONCURRENT_REQUESTS)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=60)
            stuck = [t for t in threads if t.is_alive()]
            self.assertFalse(stuck, f"round {round_no}: {len(stuck)} request thread(s) did not finish")

            self.assertEqual(errors, [], f"round {round_no}: worker exceptions: {errors}")
            self.assertEqual(
                len(results), PG_CONCURRENT_REQUESTS,
                f"round {round_no}: expected {PG_CONCURRENT_REQUESTS} responses, got {len(results)}",
            )

            statuses = sorted(status for status, _ in results)
            created = [body for status, body in results if status == 201]
            replays = [body for status, body in results if status == 200]
            self.assertEqual(
                statuses, [200] * (PG_CONCURRENT_REQUESTS - 1) + [201],
                f"round {round_no}: expected exactly one 201 and {PG_CONCURRENT_REQUESTS - 1} replays, got {statuses}",
            )
            self.assertEqual(len(created), 1, f"round {round_no}: expected one original creation")
            self.assertEqual(len(replays), PG_CONCURRENT_REQUESTS - 1)

            for body in created + replays:
                self.assertTrue(body.get("success"), f"round {round_no}: unsuccessful body {body}")

            winner_id = created[0]["post"]["id"]
            ids = {body["post"]["id"] for body in created + replays}
            self.assertEqual(ids, {winner_id}, f"round {round_no}: multiple post ids returned: {ids}")

            for body in replays:
                self.assertTrue(body.get("duplicate"), f"round {round_no}: replay not flagged duplicate")
                self.assertEqual(
                    body["post"]["id"], winner_id,
                    f"round {round_no}: replay referenced a different post",
                )
            self.assertFalse(created[0].get("duplicate"), f"round {round_no}: winner marked duplicate")

            self.assertEqual(
                self._scalar(
                    "SELECT COUNT(*) FROM posts WHERE user_id = ? AND client_post_id = ?", (uid, cid)
                ),
                1,
                f"round {round_no}: expected exactly one persisted post row",
            )
            self.assertEqual(
                self._scalar("SELECT COUNT(*) FROM xp_history WHERE user_id = ?", (uid,)),
                1,
                f"round {round_no}: expected exactly one XP grant",
            )
            print(
                f"[PG] round {round_no}: statuses={statuses} winner={winner_id} "
                f"rows=1 xp=1"
            )

    # -- 4. NULL multiplicity -------------------------------------------
    def test_04_multiple_null_client_ids_coexist(self):
        uid, token = self._make_user()
        for _ in range(3):
            status, body = self._capture(token, "")
            self.assertEqual(status, 201, body)
        self.assertEqual(
            self._scalar(
                "SELECT COUNT(*) FROM posts WHERE user_id = ? AND client_post_id IS NULL", (uid,)
            ),
            3,
            "legacy/NULL publish keys must remain unconstrained",
        )

    # -- 5. cross-user isolation ----------------------------------------
    def test_05_same_token_different_users_stay_independent(self):
        uid_a, token_a = self._make_user()
        uid_b, token_b = self._make_user()
        shared = "pgshared-" + uuid.uuid4().hex[:10]

        status_a, body_a = self._capture(token_a, shared)
        status_b, body_b = self._capture(token_b, shared)

        self.assertEqual((status_a, status_b), (201, 201), (body_a, body_b))
        self.assertNotEqual(body_a["post"]["id"], body_b["post"]["id"])
        self.assertEqual(body_a["post"]["user_id"], uid_a)
        self.assertEqual(body_b["post"]["user_id"], uid_b)
        self.assertFalse(body_b.get("duplicate"), "another user's post must never be replayed")


    # -- 6. precise unique-violation classification ----------------------
    def test_06_real_pg_errors_are_classified_precisely(self):
        uid, _token = self._make_user()
        cid = "pgcid-" + uuid.uuid4().hex[:12]
        insert = (
            "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, client_post_id)"
            " VALUES (?, ?, 'PG', 'pg', ?, ?, ?)"
        )
        self._sql(insert, ("post_pgcls_" + uuid.uuid4().hex[:8], uid, MEDIA_MAIN, MEDIA_PIP, cid))
        with self.assertRaises(Exception) as ctx:
            self._sql(insert, ("post_pgcls_" + uuid.uuid4().hex[:8], uid, MEDIA_MAIN, MEDIA_PIP, cid))
        exc = ctx.exception
        self.assertEqual(server._pg_sqlstate(exc), "23505", repr(exc))
        self.assertEqual(
            server._pg_constraint_name(exc), server.PUBLISH_UNIQUE_CONSTRAINT,
            "the violated index must be the publish index",
        )
        self.assertTrue(server.is_unique_violation(exc))
        self.assertTrue(server.is_duplicate_publish_violation(exc))

        # Unrelated unique index on another table.
        other = self._make_user()
        with self.assertRaises(Exception) as ctx:
            self._sql(
                "INSERT INTO users (id, email, handle, name, password_hash, salt) VALUES (?, ?, ?, ?, ?, ?)",
                ("pgdup_" + uuid.uuid4().hex[:8], other[0] + "@example.test",
                 "pgdup" + uuid.uuid4().hex[:8], "Dup", "h", "s"),
            )
        exc = ctx.exception
        self.assertTrue(server.is_unique_violation(exc), repr(exc))
        self.assertFalse(server.is_duplicate_publish_violation(exc), repr(exc))

        # Foreign key violation.
        with self.assertRaises(Exception) as ctx:
            self._sql(insert, ("post_pgfk_" + uuid.uuid4().hex[:8], "user_does_not_exist",
                               MEDIA_MAIN, MEDIA_PIP, "pgcid-fk-" + uuid.uuid4().hex[:8]))
        exc = ctx.exception
        self.assertEqual(server._pg_sqlstate(exc), "23503", repr(exc))
        self.assertFalse(server.is_unique_violation(exc))
        self.assertFalse(server.is_duplicate_publish_violation(exc))

        # NOT NULL violation.
        with self.assertRaises(Exception) as ctx:
            self._sql(insert, ("post_pgnn_" + uuid.uuid4().hex[:8], uid, None, MEDIA_PIP,
                               "pgcid-nn-" + uuid.uuid4().hex[:8]))
        exc = ctx.exception
        self.assertEqual(server._pg_sqlstate(exc), "23502", repr(exc))
        self.assertFalse(server.is_unique_violation(exc))
        self.assertFalse(server.is_duplicate_publish_violation(exc))

        # CHECK violation (test-owned table, dropped afterwards).
        self._sql("CREATE TABLE IF NOT EXISTS pg_check_probe (v INTEGER CHECK (v > 0))")
        try:
            with self.assertRaises(Exception) as ctx:
                self._sql("INSERT INTO pg_check_probe (v) VALUES (-1)")
            exc = ctx.exception
            self.assertEqual(server._pg_sqlstate(exc), "23514", repr(exc))
            self.assertFalse(server.is_unique_violation(exc))
            self.assertFalse(server.is_duplicate_publish_violation(exc))
        finally:
            self._sql("DROP TABLE IF EXISTS pg_check_probe")

    @unittest.skipUnless(
        __import__("importlib").util.find_spec("pg8000"),
        "pg8000 is not installed: this test checks pg8000's exception representation",
    )
    def test_07_pg8000_exception_representation(self):
        import pg8000.dbapi
        kwargs = server._get_pg8000_connect_kwargs(server._ensure_secure_sslmode(self._url))
        conn = pg8000.dbapi.connect(**kwargs)
        try:
            cursor = conn.cursor()
            uid, _token = self._make_user()
            cid = "pgcid-pg8-" + uuid.uuid4().hex[:12]
            cursor.execute(
                "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, client_post_id)"
                " VALUES (%s, %s, 'PG8', 'pg8', %s, %s, %s)",
                ("post_pg8_" + uuid.uuid4().hex[:8], uid, MEDIA_MAIN, MEDIA_PIP, cid),
            )
            conn.commit()
            with self.assertRaises(Exception) as ctx:
                cursor.execute(
                    "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, client_post_id)"
                    " VALUES (%s, %s, 'PG8', 'pg8', %s, %s, %s)",
                    ("post_pg8_" + uuid.uuid4().hex[:8], uid, MEDIA_MAIN, MEDIA_PIP, cid),
                )
            exc = ctx.exception
            conn.rollback()
        finally:
            conn.close()

        self.assertEqual(server._pg_sqlstate(exc), "23505", repr(exc))
        self.assertEqual(server._pg_constraint_name(exc), server.PUBLISH_UNIQUE_CONSTRAINT, repr(exc))
        self.assertTrue(server.is_unique_violation(exc))
        self.assertTrue(server.is_duplicate_publish_violation(exc))

    def test_08_capture_keeps_one_transaction_when_xp_fails(self):
        uid, token = self._make_user()
        cid = "pgcid-atomic-" + uuid.uuid4().hex[:12]
        with patch.object(server, "award_xp", side_effect=RuntimeError("injected xp failure")):
            status, payload = self._capture(token, cid)
        self.assertIn(status, (0, 500), payload)
        self.assertEqual(
            self._scalar("SELECT COUNT(*) FROM posts WHERE user_id = ? AND client_post_id = ?", (uid, cid)),
            0, "no post row may survive the failed capture transaction",
        )
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM xp_history WHERE user_id = ?", (uid,)), 0)
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM quest_progress WHERE user_id = ?", (uid,)), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
