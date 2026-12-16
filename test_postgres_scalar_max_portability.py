#!/usr/bin/env python3
"""Focused regression tests for scalar MAX() SQL portability fixes.

Covers the three community member-count expressions changed from scalar
MAX(a, b) to standard SQL CASE/subquery expressions. SQLite tests run against
an isolated temporary database; PostgreSQL tests run against an isolated
disposable pgserver 16 cluster. No external/production database is used.
"""

import json
import os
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


class _RouteHelpers:
    """Minimal real-handler HTTP helper and shared fixture builders."""

    def _req(self, path, method="GET", token=None, body=None):
        s1, s2 = socket.socketpair()

        class DummyServer:
            pass

        def run_handler():
            try:
                server.KandidHandler(s1, ("127.0.0.1", 12345), DummyServer())
            except Exception:
                pass
            finally:
                try:
                    s1.close()
                except Exception:
                    pass

        t = threading.Thread(target=run_handler)
        t.daemon = True
        t.start()

        body_bytes = b""
        if body is not None:
            body_bytes = json.dumps(body).encode("utf-8")

        req = f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
        if token:
            req += f"Authorization: Bearer {token}\r\nCookie: session_token={token}\r\n"
        if body_bytes:
            req += f"Content-Type: application/json\r\nContent-Length: {len(body_bytes)}\r\n"
        req += "Connection: close\r\n\r\n"

        s2.sendall(req.encode("utf-8") + body_bytes)
        s2.settimeout(15)
        resp = b""
        while True:
            try:
                chunk = s2.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            resp += chunk
        s2.close()
        t.join(timeout=15)

        header_part, _, body_part = resp.partition(b"\r\n\r\n")
        lines = header_part.decode("latin1", errors="replace").split("\r\n")
        status_code = int(lines[0].split()[1]) if lines and len(lines[0].split()) > 1 else 500
        data = {}
        if body_part:
            try:
                data = json.loads(body_part.decode("utf-8", errors="replace"))
            except Exception:
                pass
        return status_code, data

    def _seed_user(self, cursor, uid, role="student"):
        email = f"{uid}@example.test"
        cursor.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, role, "
            "email_verified, is_onboarded, account_status) "
            "VALUES (?, ?, ?, ?, 'h', 's', ?, 1, 1, 'active')",
            (uid, email, uid, uid, role),
        )
        token = "tok_" + uid
        expires = (datetime.now() + timedelta(days=1)).isoformat()
        cursor.execute(
            "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
            ("sess_" + uid, uid, token, expires),
        )
        return token

    def _seed_community(self, cursor, cid, creator_id, members_count):
        cursor.execute(
            "INSERT INTO communities (id, name, type, description, city, creator_id, "
            "creator_handle, icon, visibility, members_count, status) "
            "VALUES (?, ?, 'Interest', '', '', ?, ?, '', 'public', ?, 'active')",
            (cid, cid, creator_id, creator_id, members_count),
        )

    def _add_member(self, cursor, cid, uid, role="member", status="active"):
        cursor.execute(
            "INSERT INTO community_members (community_id, user_id, role, status) "
            "VALUES (?, ?, ?, ?)",
            (cid, uid, role, status),
        )

    def _scalar(self, sql, params):
        conn = server.get_db()
        cursor = conn.cursor()
        cursor.execute(sql, params)
        row = cursor.fetchone()
        conn.close()
        return row[0] if row else None

    def _membership_count(self, cid):
        return self._scalar(
            "SELECT COUNT(*) FROM community_members WHERE community_id = ? AND status = 'active'",
            (cid,),
        )


class _ScalarMaxPortabilityRouteTests(_RouteHelpers):
    """Route-level scenarios shared by SQLite and PostgreSQL."""

    def test_leave_community_decrements_and_respects_floor(self):
        owner = "smx_l_owner"
        leaver = "smx_l_leaver"
        other = "smx_l_other"
        floor_leaver = "smx_l_floor_leaver"
        conn = server.get_db()
        cursor = conn.cursor()
        self._seed_user(cursor, owner)
        token = self._seed_user(cursor, leaver)
        self._seed_user(cursor, other)
        token_floor = self._seed_user(cursor, floor_leaver)
        self._seed_community(cursor, "smx_c_leave", owner, 3)
        self._add_member(cursor, "smx_c_leave", owner, "owner")
        self._add_member(cursor, "smx_c_leave", leaver)
        self._add_member(cursor, "smx_c_leave", other)
        self._seed_community(cursor, "smx_c_leave_floor", owner, 1)
        self._add_member(cursor, "smx_c_leave_floor", owner, "owner")
        self._add_member(cursor, "smx_c_leave_floor", floor_leaver)
        self._seed_community(cursor, "smx_c_leave_floor_zero", owner, 0)
        self._add_member(cursor, "smx_c_leave_floor_zero", owner, "owner")
        self._add_member(cursor, "smx_c_leave_floor_zero", floor_leaver)
        conn.commit()
        conn.close()

        status, data = self._req(
            "/api/community/join", method="POST", token=token,
            body={"community_id": "smx_c_leave"},
        )
        self.assertEqual(status, 200, data)
        self.assertFalse(data.get("is_joined"), data)
        self.assertEqual(self._membership_count("smx_c_leave"), 2)
        self.assertEqual(self._scalar("SELECT members_count FROM communities WHERE id = ?", ("smx_c_leave",)), 2)

        status, data = self._req(
            "/api/community/join", method="POST", token=token_floor,
            body={"community_id": "smx_c_leave_floor"},
        )
        self.assertEqual(status, 200, data)
        self.assertEqual(self._scalar("SELECT members_count FROM communities WHERE id = ?", ("smx_c_leave_floor",)), 1)

        status, data = self._req(
            "/api/community/join", method="POST", token=token_floor,
            body={"community_id": "smx_c_leave_floor_zero"},
        )
        self.assertEqual(status, 200, data)
        self.assertEqual(self._scalar("SELECT members_count FROM communities WHERE id = ?", ("smx_c_leave_floor_zero",)), 1)

    def test_remove_member_recalculates_active_count(self):
        owner = "smx_r_owner"
        target = "smx_r_target"
        active_other = "smx_r_active_other"
        inactive = "smx_r_inactive"
        admin = "smx_r_admin"
        target_only = "smx_r_target_only"
        comm_creator = "smx_r_comm_creator"
        conn = server.get_db()
        cursor = conn.cursor()
        token_owner = self._seed_user(cursor, owner)
        self._seed_user(cursor, target)
        self._seed_user(cursor, active_other)
        self._seed_user(cursor, inactive)
        token_admin = self._seed_user(cursor, admin, role="admin")
        self._seed_user(cursor, target_only)
        self._seed_user(cursor, comm_creator)
        self._seed_community(cursor, "smx_c_remove", owner, 3)
        self._add_member(cursor, "smx_c_remove", owner, "owner")
        self._add_member(cursor, "smx_c_remove", target)
        self._add_member(cursor, "smx_c_remove", active_other)
        self._add_member(cursor, "smx_c_remove", inactive, status="inactive")
        self._seed_community(cursor, "smx_c_remove_zero", comm_creator, 1)
        self._add_member(cursor, "smx_c_remove_zero", target_only)
        conn.commit()
        conn.close()

        status, data = self._req(
            "/api/community/members/remove", method="POST", token=token_owner,
            body={"community_id": "smx_c_remove", "target_user_id": target},
        )
        self.assertEqual(status, 200, data)
        self.assertTrue(data.get("success"), data)
        self.assertEqual(self._scalar(
            "SELECT COUNT(*) FROM community_members WHERE community_id = ? AND user_id = ?",
            ("smx_c_remove", target),
        ), 0)
        self.assertEqual(self._membership_count("smx_c_remove"), 2)
        self.assertEqual(self._scalar("SELECT members_count FROM communities WHERE id = ?", ("smx_c_remove",)), 2)

        status, data = self._req(
            "/api/community/members/remove", method="POST", token=token_admin,
            body={"community_id": "smx_c_remove_zero", "target_user_id": target_only},
        )
        self.assertEqual(status, 200, data)
        self.assertTrue(data.get("success"), data)
        self.assertEqual(self._membership_count("smx_c_remove_zero"), 0)
        self.assertEqual(self._scalar("SELECT members_count FROM communities WHERE id = ?", ("smx_c_remove_zero",)), 0)

    def test_account_deletion_decrements_and_respects_floor(self):
        del_user = "smx_del_user"
        owner = "smx_del_owner"
        owner2 = "smx_del_owner2"
        conn = server.get_db()
        cursor = conn.cursor()
        token = self._seed_user(cursor, del_user)
        self._seed_user(cursor, owner)
        self._seed_user(cursor, owner2)
        self._seed_community(cursor, "smx_c_delete", owner, 2)
        self._add_member(cursor, "smx_c_delete", owner, "owner")
        self._add_member(cursor, "smx_c_delete", del_user)
        self._seed_community(cursor, "smx_c_delete_floor", owner2, 0)
        self._add_member(cursor, "smx_c_delete_floor", del_user)
        conn.commit()
        conn.close()

        status, data = self._req(
            "/api/user/delete-account", method="POST", token=token,
            body={"confirmation": "DELETE"},
        )
        self.assertEqual(status, 200, data)
        self.assertTrue(data.get("success"), data)
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM users WHERE id = ?", (del_user,)), 0)
        self.assertEqual(self._scalar(
            "SELECT COUNT(*) FROM community_members WHERE user_id = ?", (del_user,),
        ), 0)
        self.assertEqual(self._membership_count("smx_c_delete"), 1)
        self.assertEqual(self._scalar("SELECT members_count FROM communities WHERE id = ?", ("smx_c_delete",)), 1)
        self.assertEqual(self._membership_count("smx_c_delete_floor"), 0)
        self.assertEqual(self._scalar("SELECT members_count FROM communities WHERE id = ?", ("smx_c_delete_floor",)), 0)


    def test_leave_community_preserves_null_members_count(self):
        owner = "smx_null_leave_owner"
        leaver = "smx_null_leave_member"
        conn = server.get_db()
        cursor = conn.cursor()
        self._seed_user(cursor, owner)
        token = self._seed_user(cursor, leaver)
        self._seed_community(cursor, "smx_c_leave_null", owner, None)
        self._add_member(cursor, "smx_c_leave_null", owner, "owner")
        self._add_member(cursor, "smx_c_leave_null", leaver)
        conn.commit()
        conn.close()

        status, data = self._req(
            "/api/community/join", method="POST", token=token,
            body={"community_id": "smx_c_leave_null"},
        )
        self.assertEqual(status, 200, data)
        self.assertFalse(data.get("is_joined"), data)
        self.assertEqual(self._scalar(
            "SELECT COUNT(*) FROM community_members WHERE community_id = ? AND user_id = ?",
            ("smx_c_leave_null", leaver),
        ), 0)
        self.assertIsNone(self._scalar(
            "SELECT members_count FROM communities WHERE id = ?",
            ("smx_c_leave_null",),
        ))

    def test_account_deletion_preserves_null_members_count(self):
        del_user = "smx_null_del_user"
        owner = "smx_null_del_owner"
        conn = server.get_db()
        cursor = conn.cursor()
        token = self._seed_user(cursor, del_user)
        self._seed_user(cursor, owner)
        self._seed_community(cursor, "smx_c_delete_null", owner, None)
        self._add_member(cursor, "smx_c_delete_null", owner, "owner")
        self._add_member(cursor, "smx_c_delete_null", del_user)
        conn.commit()
        conn.close()

        status, data = self._req(
            "/api/user/delete-account", method="POST", token=token,
            body={"confirmation": "DELETE"},
        )
        self.assertEqual(status, 200, data)
        self.assertTrue(data.get("success"), data)
        self.assertEqual(self._scalar("SELECT COUNT(*) FROM users WHERE id = ?", (del_user,)), 0)
        self.assertEqual(self._scalar(
            "SELECT COUNT(*) FROM community_members WHERE user_id = ?", (del_user,),
        ), 0)
        self.assertIsNone(self._scalar(
            "SELECT members_count FROM communities WHERE id = ?",
            ("smx_c_delete_null",),
        ))


class SQLiteScalarMaxPortabilityTests(_ScalarMaxPortabilityRouteTests, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_scalar_max_sqlite_")
        cls._orig_state = (server.DATABASE_URL, server.DB_FILE, server.ENVIRONMENT, server.STATIC_DIR)
        cls.addClassCleanup(cls._cleanup)
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "kandid_test.db")
        server.ENVIRONMENT = "development"
        server.STATIC_DIR = os.path.join(cls._tmpdir, "static")
        os.makedirs(server.STATIC_DIR, exist_ok=True)
        server.init_db()

    @classmethod
    def _cleanup(cls):
        pool = getattr(server, "_PG_POOL", None)
        if pool is not None:
            try:
                pool.close_all()
            except Exception:
                pass
        server._PG_POOL = None
        server._PG_POOL_DSN = None
        server.DATABASE_URL, server.DB_FILE, server.ENVIRONMENT, server.STATIC_DIR = cls._orig_state
        shutil.rmtree(cls._tmpdir, ignore_errors=True)


class PostgresScalarMaxPortabilityTests(_ScalarMaxPortabilityRouteTests, unittest.TestCase):
    _tmp_base = None
    _pg = None
    _dsn = None
    _orig_state = None

    @classmethod
    def setUpClass(cls):
        try:
            import pgserver
            import psycopg2
        except Exception as exc:
            raise unittest.SkipTest(f"disposable PostgreSQL dependencies unavailable: {exc}")

        cls._orig_state = (server.DATABASE_URL, server.DB_FILE, server.ENVIRONMENT, server.STATIC_DIR)
        cls._tmp_base = tempfile.mkdtemp(prefix="kandid_scalar_max_pg_")
        cls.addClassCleanup(cls._cleanup_all)

        try:
            cls._pg = pgserver.get_server(
                os.path.join(cls._tmp_base, "data"), cleanup_mode="delete"
            )
            cls._pg.ensure_postgres_running()
            info = cls._pg.get_postmaster_info()
            cls._dsn = "postgresql://postgres:@/postgres?host=%s&port=%s" % (
                info.socket_dir, info.port,
            )
            probe = psycopg2.connect(cls._dsn)
            probe.close()

            server.DATABASE_URL = cls._dsn
            server.ENVIRONMENT = "development"
            server.STATIC_DIR = os.path.join(cls._tmp_base, "static")
            os.makedirs(server.STATIC_DIR, exist_ok=True)
            server.DB_FILE = os.path.join(cls._tmp_base, "unused_sqlite.db")
            server._PG_POOL = None
            server._PG_POOL_DSN = None
            server.init_db()
        except BaseException:
            cls._cleanup_all()
            raise

    @classmethod
    def _cleanup_all(cls):
        pool = getattr(server, "_PG_POOL", None)
        if pool is not None:
            try:
                pool.close_all()
            except Exception:
                pass
        server._PG_POOL = None
        server._PG_POOL_DSN = None
        pg, cls._pg = cls._pg, None
        if pg is not None:
            try:
                pg.cleanup()
            except Exception:
                pass
        if cls._orig_state is not None:
            server.DATABASE_URL, server.DB_FILE, server.ENVIRONMENT, server.STATIC_DIR = cls._orig_state
            cls._orig_state = None
        if cls._tmp_base:
            shutil.rmtree(cls._tmp_base, ignore_errors=True)
            cls._tmp_base = None

    def test_account_deletion_rolls_back_when_later_user_delete_fails(self):
        del_user = "smx_rb_del"
        owner = "smx_rb_owner"
        comm = "smx_rb_comm"
        func_name = "smx_rb_fail_user_delete_fn"
        trigger_name = "smx_rb_fail_user_delete_trg"
        conn = server.get_db()
        cursor = conn.cursor()
        token = self._seed_user(cursor, del_user)
        self._seed_user(cursor, owner)
        self._seed_community(cursor, comm, owner, 2)
        self._add_member(cursor, comm, owner, "owner")
        self._add_member(cursor, comm, del_user)
        conn.commit()
        conn.close()

        conn = server.get_db()
        cursor = conn.cursor()
        cursor.execute(
            f"CREATE OR REPLACE FUNCTION {func_name}() RETURNS trigger AS $$ "
            "BEGIN RAISE EXCEPTION 'intentional later failure'; END; $$ LANGUAGE plpgsql"
        )
        cursor.execute(
            f"CREATE TRIGGER {trigger_name} BEFORE DELETE ON users "
            f"FOR EACH ROW EXECUTE FUNCTION {func_name}()"
        )
        conn.commit()
        conn.close()
        try:
            status, data = self._req(
                "/api/user/delete-account", method="POST", token=token,
                body={"confirmation": "DELETE"},
            )
            self.assertEqual(status, 500, data)
            self.assertFalse(data.get("success"), data)
        finally:
            conn = server.get_db()
            cursor = conn.cursor()
            cursor.execute(f"DROP TRIGGER IF EXISTS {trigger_name} ON users")
            cursor.execute(f"DROP FUNCTION IF EXISTS {func_name}()")
            conn.commit()
            conn.close()

        self.assertEqual(self._scalar("SELECT COUNT(*) FROM users WHERE id = ?", (del_user,)), 1)
        self.assertEqual(self._scalar(
            "SELECT COUNT(*) FROM sessions WHERE user_id = ?", (del_user,),
        ), 1)
        self.assertEqual(self._scalar(
            "SELECT COUNT(*) FROM community_members WHERE community_id = ? AND user_id = ?",
            (comm, del_user),
        ), 1)
        self.assertEqual(self._membership_count(comm), 2)
        self.assertEqual(self._scalar("SELECT members_count FROM communities WHERE id = ?", (comm,)), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
