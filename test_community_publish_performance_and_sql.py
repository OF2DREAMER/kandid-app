#!/usr/bin/env python3
"""Focused regression tests for /api/moments/capture performance, parallel uploads, and SQL/PG safety."""

import base64
import io
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import threading
import time
import unittest
import zlib
from unittest.mock import patch

_TEST_ENV = {
    "ENVIRONMENT": "test",
    "DATABASE_URL": "",
    "BREVO_API_KEY": "",
    "RESEND_API_KEY": "",
    "RENDER": "",
    "RENDER_SERVICE_ID": "",
    "SESSION_SECRET": "community-publish-perf-test-secret-0123456789abcdef",
}
_ORIGINAL_ENV = {k: os.environ.get(k) for k in _TEST_ENV}
os.environ.update(_TEST_ENV)

import server  # noqa: E402

for _k in ("ENVIRONMENT", "BREVO_API_KEY", "RESEND_API_KEY"):
    os.environ.pop(_k, None)

_ORIG_DB_FILE = server.DB_FILE
_ORIG_DATABASE_URL = server.DATABASE_URL
_ORIG_STATIC_DIR = server.STATIC_DIR


def tearDownModule():
    for k, v in _ORIGINAL_ENV.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    server.DB_FILE = _ORIG_DB_FILE
    server.DATABASE_URL = _ORIG_DATABASE_URL
    server.STATIC_DIR = _ORIG_STATIC_DIR


def _make_png_data_url(w=16, h=16):
    raw = b"".join(b"\x00" + (b"\xf5\x9e\x0b\xff" * w) for _ in range(h))

    def chunk(tag, data):
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


class _CaptureRequest(server.KandidHandler):
    def __init__(self, path, payload, token, headers_extra=None, client_ip="127.0.0.1"):
        raw = json.dumps(payload).encode("utf-8")
        self.path = path
        self.headers = {
            "Content-Length": str(len(raw)),
            "Content-Type": "application/json",
            "Authorization": "Bearer " + token,
        }
        if headers_extra:
            self.headers.update(headers_extra)
        self.rfile = io.BytesIO(raw)
        self.client_address = (client_ip, 44321)
        self.close_connection = False
        self.response = None

    def send_json(self, status, data):
        self.response = {"status": status, "body": data}
        return data


class TestCommunityPublishSQLAndParallelUploads(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="kindid_pub_perf_")
        fd, self.db_path = tempfile.mkstemp(prefix="kindid_pub_perf_", suffix=".db", dir=self.tmpdir)
        os.close(fd)
        server.DB_FILE = self.db_path
        server.DATABASE_URL = ""
        server.STATIC_DIR = self.tmpdir
        os.makedirs(os.path.join(self.tmpdir, "uploads"), exist_ok=True)
        server.init_db()

        conn = server.get_db()
        try:
            ph, salt = server.hash_password("PublishPerfPass123!")
            for uid, handle, email, xp_val in [
                ("u_owner", "owner_pub", "owner@pub.test", None),
                ("u_mod", "mod_pub", "mod@pub.test", 10),
                ("u_null", "null_pub", "null@pub.test", 0),
                ("u_out", "out_pub", "out@pub.test", 0),
            ]:
                conn.execute(
                    "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, email_verified, is_onboarded, account_status, xp) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'North City University', 'student', 1, 1, 'active', ?)",
                    (uid, email, handle, handle.upper(), ph, salt, xp_val),
                )
                conn.execute(
                    "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, '2099-01-01T00:00:00')",
                    ("sess_" + uid, uid, "tok_" + uid),
                )

            conn.execute(
                "INSERT INTO communities (id, name, type, creator_id, visibility, members_count) VALUES ('comm_pub', 'Publish Space', 'Place', 'u_owner', 'public', 3)"
            )
            conn.execute(
                "INSERT INTO communities (id, name, type, creator_id, visibility, members_count) VALUES ('comm_priv', 'Private Space', 'Place', 'u_owner', 'private', 2)"
            )
            conn.execute("INSERT INTO community_members (community_id, user_id, role, status) VALUES ('comm_pub', 'u_mod', 'moderator', 'active')")
            conn.execute("INSERT INTO community_members (community_id, user_id, role, status) VALUES ('comm_pub', 'u_null', 'member', NULL)")
            conn.execute("INSERT INTO community_members (community_id, user_id, role, status) VALUES ('comm_priv', 'u_null', 'member', 'active')")
            conn.commit()
        finally:
            conn.close()

        self.png = _make_png_data_url()

    def tearDown(self):
        server.DB_FILE = _ORIG_DB_FILE
        server.DATABASE_URL = _ORIG_DATABASE_URL
        server.STATIC_DIR = _ORIG_STATIC_DIR
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _capture(self, token, overrides=None, headers_extra=None, client_ip="127.0.0.1"):
        payload = {
            "caption": "Hello community",
            "community_id": "comm_pub",
            "primary_community_id": "comm_pub",
            "mainImg": self.png,
            "pipImg": self.png,
            "audioData": "",
        }
        if overrides:
            payload.update(overrides)
        req = _CaptureRequest("/api/moments/capture", payload, token, headers_extra=headers_extra, client_ip=client_ip)
        req.do_POST()
        return req.response

    def test_01_single_sql_query_resolves_community_eligibility_and_fixes_moderator_and_null_status(self):
        # 1. Helper runs exactly ONE SQL query per authorization check
        conn = server.get_db()
        sql_count = 0
        try:
            def _trace(_stmt):
                nonlocal sql_count
                sql_count += 1

            conn.set_trace_callback(_trace)
            cid, err = server._resolve_moment_capture_community(conn.cursor(), "comm_pub", {"id": "u_mod", "role": "student"}, False)
            conn.set_trace_callback(None)
        finally:
            conn.close()
        self.assertEqual(cid, "comm_pub")
        self.assertIsNone(err)
        self.assertEqual(sql_count, 1)

        # 2. Moderator publish succeeds (201)
        res_mod = self._capture("tok_u_mod")
        self.assertEqual(res_mod["status"], 201, res_mod)

        # 3. Legacy NULL membership status publish succeeds (201)
        res_null = self._capture("tok_u_null")
        self.assertEqual(res_null["status"], 201, res_null)

        # 4. Non-member on public space ordinary capture remains blocked (403 COMMUNITY_MEMBERSHIP_REQUIRED)
        res_out = self._capture("tok_u_out")
        self.assertEqual(res_out["status"], 403, res_out)
        self.assertEqual(res_out["body"].get("code"), "COMMUNITY_MEMBERSHIP_REQUIRED")

        # 5. Creator without community_members row succeeds, unless suspended (by id OR lowercase name)
        res_owner = self._capture("tok_u_owner")
        self.assertEqual(res_owner["status"], 201, res_owner)

        conn = server.get_db()
        try:
            conn.execute("INSERT INTO community_suspensions (id, community_id, user_id) VALUES ('susp_1', 'publish space', 'u_mod')")
            conn.execute("UPDATE community_members SET status = 'removed' WHERE community_id = 'comm_pub' AND user_id = 'u_null'")
            conn.commit()
        finally:
            conn.close()

        res_susp = self._capture("tok_u_mod")
        self.assertEqual(res_susp["status"], 403, res_susp)
        self.assertEqual(res_susp["body"].get("code"), "COMMUNITY_SUSPENDED")

        res_rem = self._capture("tok_u_null")
        self.assertEqual(res_rem["status"], 403, res_rem)
        self.assertEqual(res_rem["body"].get("code"), "COMMUNITY_RESTRICTED")

    def test_02_parallel_cloudinary_uploads_and_production_audio_502(self):
        audio_b64 = "data:audio/mp4;base64," + base64.b64encode(b"\x00\x00\x00\x18ftypmp42" + b"\x11" * 24).decode("ascii")
        threads_seen = set()
        lock = threading.Lock()

        def fake_cloudinary(data_str, resource_type="image", folder="kandid/moments", with_meta=False):
            with lock:
                threads_seen.add(threading.current_thread().ident)
            time.sleep(0.22)
            ext = "m4a" if resource_type == "video" else "jpg"
            url = f"https://res.cloudinary.com/demo/{resource_type}/upload/v1/{folder}/test_{len(threads_seen)}.{ext}"
            if with_meta:
                return {"url": url, "public_id": f"{folder}/p1", "resource_type": resource_type}
            return url

        with patch.object(server, "CLOUDINARY_CLOUD_NAME", "demo"), \
             patch.object(server, "CLOUDINARY_API_KEY", "k"), \
             patch.object(server, "CLOUDINARY_API_SECRET", "s"), \
             patch.object(server, "upload_to_cloudinary", side_effect=fake_cloudinary):
            t0 = time.monotonic()
            res = self._capture("tok_u_owner", overrides={"audioData": audio_b64})
            elapsed = time.monotonic() - t0

        self.assertEqual(res["status"], 201, res)
        self.assertLess(elapsed, 0.58, f"Expected parallel upload (<0.58s vs >=0.66s sequential), took {elapsed:.3f}s")
        self.assertGreaterEqual(len(threads_seen), 2)
        post = res["body"]["post"]
        self.assertTrue(post["main_img"].startswith("https://res.cloudinary.com/"))
        self.assertTrue(post["pip_img"].startswith("https://res.cloudinary.com/"))
        self.assertTrue(post["audio_url"].startswith("https://res.cloudinary.com/"))

        # Strict production fail-closed on audio upload failure still returns 502
        def fake_audio_fail(data_str, resource_type="image", folder="kandid/moments", with_meta=False):
            if resource_type == "video":
                return ""
            img_url = "https://res.cloudinary.com/demo/image/upload/v1/ok.jpg"
            return {"url": img_url, "public_id": folder + "/ok", "resource_type": resource_type} if with_meta else img_url

        with patch.object(server, "CLOUDINARY_CLOUD_NAME", "demo"), \
             patch.object(server, "CLOUDINARY_API_KEY", "k"), \
             patch.object(server, "CLOUDINARY_API_SECRET", "s"), \
             patch.object(server, "is_production_env", return_value=True), \
             patch.object(server, "upload_to_cloudinary", side_effect=fake_audio_fail):
            res_aud_fail = self._capture("tok_u_owner", overrides={"audioData": audio_b64})
        self.assertEqual(res_aud_fail["status"], 502, res_aud_fail)
        self.assertIn("ambient audio", res_aud_fail["body"].get("error", "").lower())

    def test_03_null_xp_coalesce_and_concurrent_first_capture_quest_upsert(self):
        # u_owner starts with xp = NULL
        barrier = threading.Barrier(2)
        results = []

        def worker():
            barrier.wait(timeout=5.0)
            results.append(self._capture("tok_u_owner"))

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)

        self.assertEqual([r["status"] for r in results], [201, 201], results)
        conn = server.get_db()
        try:
            u = conn.execute("SELECT xp FROM users WHERE id = 'u_owner'").fetchone()
            xp_rows = conn.execute("SELECT COUNT(*) FROM xp_history WHERE user_id = 'u_owner'").fetchone()[0]
            qp_rows = conn.execute("SELECT moment_captured FROM quest_progress WHERE user_id = 'u_owner'").fetchall()
        finally:
            conn.close()
        self.assertEqual(u["xp"], 50, "NULL xp must coalesce cleanly and award first-capture XP once")
        self.assertEqual(xp_rows, 1)
        self.assertEqual(len(qp_rows), 1)
        self.assertEqual(qp_rows[0]["moment_captured"], 1)

    def test_04_defer_helper_commits_batches_without_breaking_standalone_calls(self):
        class _SpyConn:
            def __init__(self, inner):
                self._inner = inner
                self.commits = 0

            def cursor(self):
                return self._inner.cursor()

            def commit(self):
                self.commits += 1
                self._inner.commit()

            def close(self):
                self._inner.close()

        conn = server.get_db()
        spy = _SpyConn(conn)
        try:
            with server._defer_helper_commits(spy):
                server.award_xp(spy, "u_owner", 10, "Batched 1")
                server.award_xp(spy, "u_owner", 15, "Batched 2")
                self.assertEqual(spy.commits, 0, "award_xp must defer commit inside _defer_helper_commits")
            # Outside context manager (and even after cleanup), standalone commit works
            server.award_xp(spy, "u_owner", 5, "Standalone")
            self.assertEqual(spy.commits, 1)
        finally:
            conn.close()


def _local_pg_available():
    try:
        res = subprocess.run(
            ["psql", "-h", "127.0.0.1", "-p", "5432", "-d", "postgres", "-tAc", "SELECT 1"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        return res.returncode == 0 and res.stdout.strip() == "1"
    except Exception:
        return False


@unittest.skipUnless(_local_pg_available(), "Local PostgreSQL 16 unavailable")
class TestCommunityPublishRealPostgres(unittest.TestCase):
    DB_NAME = "kandid_pub_perf_pg_test"

    def setUp(self):
        subprocess.run(
            ["psql", "-h", "127.0.0.1", "-p", "5432", "-d", "postgres", "-c", f"DROP DATABASE IF EXISTS {self.DB_NAME} WITH (FORCE);"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["psql", "-h", "127.0.0.1", "-p", "5432", "-d", "postgres", "-c", f"CREATE DATABASE {self.DB_NAME};"],
            check=True,
            capture_output=True,
        )
        self.tmpdir = tempfile.mkdtemp(prefix="kindid_pub_pg_")
        os.makedirs(os.path.join(self.tmpdir, "uploads"), exist_ok=True)
        server.STATIC_DIR = self.tmpdir
        server.DATABASE_URL = f"postgresql://mdsarebaj@127.0.0.1:5432/{self.DB_NAME}?sslmode=disable"
        server.init_db()
        self.png = _make_png_data_url()

        conn = server.get_db()
        try:
            ph, salt = server.hash_password("PgPublishPass123!")
            for uid, handle, xp_val in [("pg_owner", "pg_owner", None), ("pg_mod", "pg_mod", 0), ("pg_null", "pg_null", 0)]:
                conn.execute(
                    "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, email_verified, is_onboarded, account_status, xp) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'North City University', 'student', 1, 1, 'active', ?)",
                    (uid, uid + "@pg.test", handle, uid, ph, salt, xp_val),
                )
                conn.execute(
                    "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, '2099-01-01T00:00:00')",
                    ("sess_" + uid, uid, "tok_" + uid),
                )
            conn.execute("INSERT INTO communities (id, name, type, creator_id, visibility, members_count) VALUES ('comm_pg', 'PG Space', 'Place', 'pg_owner', 'public', 3)")
            conn.execute("INSERT INTO community_members (community_id, user_id, role, status) VALUES ('comm_pg', 'pg_mod', 'moderator', 'active')")
            conn.execute("INSERT INTO community_members (community_id, user_id, role, status) VALUES ('comm_pg', 'pg_null', 'member', NULL)")
            conn.commit()
        finally:
            conn.close()

    def tearDown(self):
        pool = getattr(server, "_PG_POOL", None)
        if pool is not None:
            pool.close_all()
            server._PG_POOL = None
            server._PG_POOL_DSN = None
        server.DATABASE_URL = _ORIG_DATABASE_URL
        server.DB_FILE = _ORIG_DB_FILE
        server.STATIC_DIR = _ORIG_STATIC_DIR
        subprocess.run(
            ["psql", "-h", "127.0.0.1", "-p", "5432", "-d", "postgres", "-c", f"DROP DATABASE IF EXISTS {self.DB_NAME} WITH (FORCE);"],
            check=False,
            capture_output=True,
        )
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_pg_moderator_null_status_and_savepoint_recovery(self):
        # Create a trigger that aborts UPDATE users when last_ip == '198.51.100.77'
        conn = server.get_db()
        try:
            conn.execute("""
                CREATE OR REPLACE FUNCTION reject_boom_ip() RETURNS trigger AS $$
                BEGIN
                    IF NEW.last_ip = '198.51.100.77' THEN
                        RAISE EXCEPTION 'simulated telemetry write failure';
                    END IF;
                    RETURN NEW;
                END;
                $$ LANGUAGE plpgsql;
            """)
            conn.execute("""
                CREATE TRIGGER trg_reject_boom_ip
                BEFORE UPDATE ON users
                FOR EACH ROW EXECUTE FUNCTION reject_boom_ip();
            """)
            conn.commit()
        finally:
            conn.close()

        for token, ip in [("tok_pg_owner", "198.51.100.77"), ("tok_pg_mod", "127.0.0.2"), ("tok_pg_null", "127.0.0.3")]:
            req = _CaptureRequest(
                "/api/moments/capture",
                {
                    "caption": "PG real test",
                    "community_id": "comm_pg",
                    "primary_community_id": "comm_pg",
                    "mainImg": self.png,
                    "pipImg": self.png,
                },
                token,
                client_ip=ip,
            )
            req.do_POST()
            self.assertEqual(req.response["status"], 201, f"Failed for {token} ({ip}): {req.response}")

        # Verify NULL xp became 50 after SAVEPOINT rollback + INSERT posts succeeded
        conn = server.get_db()
        try:
            cnt = conn.execute("SELECT COUNT(*) FROM posts WHERE primary_community_id = 'comm_pg'").fetchone()[0]
            xp_owner = conn.execute("SELECT xp FROM users WHERE id = 'pg_owner'").fetchone()["xp"]
        finally:
            conn.close()
        self.assertEqual(cnt, 3)
        self.assertEqual(xp_owner, 50)


if __name__ == "__main__":
    unittest.main(verbosity=2)
