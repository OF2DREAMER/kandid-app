#!/usr/bin/env python3
"""
Tests for tools/orphan_asset_report.py (read-only Cloudinary orphan reporter).

Coverage:
  1. old losing-attempt assets when a different attempt won
  2. winning attempt with a successful attach -> referenced
  3. winning attempt whose attach failed but the post references the URL -> referenced
  4. post exists but the asset-to-post association cannot be proven -> ambiguous
  5. capture failed before post creation -> candidate
  6. recent unassociated assets -> recent
  7. multiple asset types across every media field
  8. same client_post_id across different users
  9. multiple publish_attempt_ids for one user/client key
 10. uncertain URL equivalence (prefix traps, other hosts) -> never a match
 11. empty ledger -> valid empty report, exit 0
 12. missing ledger table -> exit 3, no table created
 13. SQLite read-only enforcement
 14. PostgreSQL read-only enforcement
 15. psycopg2 and pg8000 query compatibility
 16. a full reporter run leaves rows and schema byte-for-byte unchanged

SQLite tests always run. PostgreSQL tests need KANDID_TEST_POSTGRES_URL pointing
at a disposable loopback database whose name ends in "_test".

Run: python3 test_orphan_asset_report.py
"""

import hashlib
import importlib.util
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
import uuid
from datetime import datetime
from unittest.mock import patch

os.environ.pop("DATABASE_URL", None)
os.environ["ENVIRONMENT"] = "development"

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server  # noqa: E402

TOOL_PATH = os.path.join(PROJECT_DIR, "tools", "orphan_asset_report.py")
_spec = importlib.util.spec_from_file_location("orphan_asset_report", TOOL_PATH)
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)

NOW = datetime(2026, 3, 10, 12, 0, 0)
OLD = "2026-03-01T00:00:00"      # ~228h old
FRESH = "2026-03-10T11:00:00"    # 1h old


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


class SqliteReportBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_orphan_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "kandid_orphan.db")
        server.init_db()

    @classmethod
    def tearDownClass(cls):
        server.DB_FILE = cls._orig_db
        server.DATABASE_URL = cls._orig_url
        shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def setUp(self):
        conn = server.get_db()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM media_assets")
        cursor.execute("DELETE FROM posts")
        conn.commit()
        conn.close()

    # -- fixtures --------------------------------------------------------
    def ensure_user(self, user_id):
        conn = server.get_db()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT id FROM users WHERE id = ?", (user_id,))
            if not cursor.fetchone():
                cursor.execute(
                    "INSERT INTO users (id, email, handle, name, password_hash, salt) "
                    "VALUES (?, ?, ?, 'U', 'h', 's')",
                    (user_id, user_id + "@orphan.test", "h_" + user_id),
                )
                conn.commit()
        finally:
            conn.close()

    def add_post(self, post_id, user_id, client_post_id=None, **fields):
        self.ensure_user(user_id)
        conn = server.get_db()
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, "
            "caption, client_post_id) VALUES (?, ?, 'U', 'u', '', '', 'c', ?)",
            (post_id, user_id, client_post_id),
        )
        for field in R.MEDIA_FIELDS:
            if field in fields:
                cursor.execute("UPDATE posts SET %s = ? WHERE id = ?" % field, (fields[field], post_id))
        conn.commit()
        conn.close()

    def add_asset(self, ledger_id, public_id, delivery_url, user_id, client_post_id,
                  attempt_id, post_id=None, asset_type="image", resource_type="image",
                  created_at=OLD, status=None, format="png"):
        conn = server.get_db()
        conn.execute(
            "INSERT INTO media_assets (id, public_id, asset_type, resource_type, delivery_url, "
            "format, bytes, user_id, client_post_id, publish_attempt_id, post_id, status, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 10, ?, ?, ?, ?, ?, ?, ?)",
            (
                ledger_id,
                public_id,
                asset_type,
                resource_type,
                delivery_url,
                format,
                user_id,
                client_post_id,
                attempt_id,
                post_id,
                status or ("attached" if post_id else "uploaded"),
                created_at,
                created_at,
            ),
        )
        conn.commit()
        conn.close()

    def report(self, min_age=24.0, db_file=None):
        conn, label = R._connect_sqlite_readonly(db_file or server.DB_FILE)
        try:
            return R.build_report(conn, label, False, min_age, now=NOW)
        finally:
            conn.close()

    def by_id(self, report):
        return {asset["ledger_id"]: asset for asset in report["assets"]}


class AClassification(SqliteReportBase):
    def test_01_losing_attempt_is_a_candidate(self):
        self.add_post("post_win", "u1", "cid-shared", main_img="https://res.cloudinary.com/demo/image/upload/v1/win_main.png")
        self.add_asset("ma_win", "kandid/dev/win_main", "https://res.cloudinary.com/demo/image/upload/v1/win_main.png",
                       "u1", "cid-shared", "pubatt_win", post_id="post_win")
        self.add_asset("ma_lose", "kandid/dev/lose_main", "https://res.cloudinary.com/demo/image/upload/v1/lose_main.png",
                       "u1", "cid-shared", "pubatt_lose")

        assets = self.by_id(self.report())
        self.assertEqual(assets["ma_lose"]["classification"], "stale_candidate")
        self.assertEqual(assets["ma_win"]["classification"], "referenced")
        self.assertIn("losing attempt", " ".join(assets["ma_lose"]["evidence"]))
        self.assertIn("pubatt_win", " ".join(assets["ma_lose"]["evidence"]))

    def test_02_successful_attach_is_referenced(self):
        self.add_post("post_ok", "u2", "cid-ok", main_img="https://res.cloudinary.com/demo/image/upload/v1/ok.png")
        self.add_asset("ma_ok", "kandid/dev/ok", "https://res.cloudinary.com/demo/image/upload/v1/ok.png",
                       "u2", "cid-ok", "pubatt_ok", post_id="post_ok")
        asset = self.by_id(self.report())["ma_ok"]
        self.assertEqual(asset["classification"], "referenced")
        self.assertIn("main_img", " ".join(asset["evidence"]))

    def test_03_attach_failure_with_referencing_post_is_referenced(self):
        # The winner committed a post but the ledger row was never attached.
        self.add_post("post_attach_fail", "u3", "cid-attach-fail",
                      main_img="https://res.cloudinary.com/demo/image/upload/v1/af.png")
        self.add_asset("ma_af", "kandid/dev/af", "https://res.cloudinary.com/demo/image/upload/v1/af.png",
                       "u3", "cid-attach-fail", "pubatt_af", post_id=None, status="uploaded")
        asset = self.by_id(self.report())["ma_af"]
        self.assertEqual(asset["classification"], "referenced")
        self.assertIn("attach missing", " ".join(asset["evidence"]))

    def test_04_unprovable_association_is_ambiguous(self):
        # Ledger points at a post whose media do not match this asset.
        self.add_post("post_stranger", "u4", "cid-x", main_img="https://res.cloudinary.com/demo/image/upload/v1/other.png")
        self.add_asset("ma_stranger", "kandid/dev/stranger", "https://res.cloudinary.com/demo/image/upload/v1/stranger.png",
                       "u4", "cid-x", "pubatt_x", post_id="post_stranger")
        asset = self.by_id(self.report())["ma_stranger"]
        self.assertEqual(asset["classification"], "ambiguous")
        self.assertIn("none of its media fields reference this asset", " ".join(asset["evidence"]))

    def test_04b_missing_post_for_recorded_association_is_ambiguous(self):
        self.add_asset("ma_ghost", "kandid/dev/ghost", "https://res.cloudinary.com/demo/image/upload/v1/ghost.png",
                       "u4b", "cid-ghost", "pubatt_ghost", post_id="post_deleted")
        asset = self.by_id(self.report())["ma_ghost"]
        self.assertEqual(asset["classification"], "ambiguous")
        self.assertIn("not present in posts", " ".join(asset["evidence"]))

    def test_05_failed_capture_before_post_is_a_candidate(self):
        self.add_asset("ma_failed", "kandid/dev/failed", "https://res.cloudinary.com/demo/image/upload/v1/failed.png",
                       "u5", "cid-failed", "pubatt_failed")
        asset = self.by_id(self.report())["ma_failed"]
        self.assertEqual(asset["classification"], "stale_candidate")
        self.assertIn("no post exists", " ".join(asset["evidence"]))

    def test_06_recent_assets_stay_pending(self):
        self.add_asset("ma_recent", "kandid/dev/recent", "https://res.cloudinary.com/demo/image/upload/v1/recent.png",
                       "u6", "cid-recent", "pubatt_recent", created_at=FRESH)
        asset = self.by_id(self.report())["ma_recent"]
        self.assertEqual(asset["classification"], "recent")
        self.assertLess(asset["age_hours"], 24)
        self.assertEqual(self.report()["summary"]["candidates"], 0)

    def test_06b_min_age_is_configurable(self):
        self.add_asset("ma_recent2", "kandid/dev/recent2", "https://res.cloudinary.com/demo/image/upload/v1/recent2.png",
                       "u6b", "cid-recent2", "pubatt_recent2", created_at=FRESH)
        report = self.report(min_age=0.5)
        self.assertEqual(self.by_id(report)["ma_recent2"]["classification"], "stale_candidate")

    def test_07_multiple_asset_types_and_fields(self):
        self.add_post(
            "post_multi", "u7", "cid-multi",
            main_img="https://res.cloudinary.com/demo/image/upload/v1/m_main.png",
            pip_img="https://res.cloudinary.com/demo/image/upload/v1/m_pip.png",
            audio_url="https://res.cloudinary.com/demo/video/upload/v1/m_audio.mp4",
            motion_url="https://res.cloudinary.com/demo/video/upload/v1/m_motion.mp4",
        )
        for ledger_id, public_id, url, asset_type, resource_type, field in (
            ("ma_m1", "kandid/dev/m_main", "https://res.cloudinary.com/demo/image/upload/v1/m_main.png", "image", "image", "main_img"),
            ("ma_m2", "kandid/dev/m_pip", "https://res.cloudinary.com/demo/image/upload/v1/m_pip.png", "image", "image", "pip_img"),
            ("ma_m3", "kandid/dev/m_audio", "https://res.cloudinary.com/demo/video/upload/v1/m_audio.mp4", "audio", "video", "audio_url"),
            ("ma_m4", "kandid/dev/m_motion", "https://res.cloudinary.com/demo/video/upload/v1/m_motion.mp4", "video", "video", "motion_url"),
        ):
            self.add_asset(ledger_id, public_id, url, "u7", "cid-multi", "pubatt_multi",
                           post_id="post_multi", asset_type=asset_type, resource_type=resource_type)

        assets = self.by_id(self.report())
        for ledger_id, expected_field in (("ma_m1", "main_img"), ("ma_m2", "pip_img"),
                                          ("ma_m3", "audio_url"), ("ma_m4", "motion_url")):
            self.assertEqual(assets[ledger_id]["classification"], "referenced", ledger_id)
            self.assertIn(expected_field, " ".join(assets[ledger_id]["evidence"]))
        self.assertEqual(self.report()["summary"]["by_asset_type"],
                         {"image": 2, "audio": 1, "video": 1})

    def test_08_same_client_post_id_across_users(self):
        self.add_post("post_user_a", "u8a", "cid-shared-users",
                      main_img="https://res.cloudinary.com/demo/image/upload/v1/a.png")
        self.add_asset("ma_a", "kandid/dev/a", "https://res.cloudinary.com/demo/image/upload/v1/a.png",
                       "u8a", "cid-shared-users", "pubatt_a", post_id="post_user_a")
        # Same client id, different owner, same public_id shape but its own URL.
        self.add_asset("ma_b", "kandid/dev/b", "https://res.cloudinary.com/demo/image/upload/v1/b.png",
                       "u8b", "cid-shared-users", "pubatt_b")

        assets = self.by_id(self.report())
        self.assertEqual(assets["ma_a"]["classification"], "referenced")
        self.assertEqual(assets["ma_b"]["classification"], "stale_candidate")
        self.assertIn("no post exists", " ".join(assets["ma_b"]["evidence"]))

    def test_09_multiple_attempts_for_one_key(self):
        self.add_post("post_three", "u9", "cid-three",
                      main_img="https://res.cloudinary.com/demo/image/upload/v1/three_win.png")
        self.add_asset("ma_three_win", "kandid/dev/three_win",
                       "https://res.cloudinary.com/demo/image/upload/v1/three_win.png",
                       "u9", "cid-three", "pubatt_win_3", post_id="post_three")
        for index in (1, 2):
            self.add_asset("ma_three_%d" % index, "kandid/dev/three_%d" % index,
                           "https://res.cloudinary.com/demo/image/upload/v1/three_%d.png" % index,
                           "u9", "cid-three", "pubatt_lose_%d" % index)
        assets = self.by_id(self.report())
        self.assertEqual(assets["ma_three_win"]["classification"], "referenced")
        for index in (1, 2):
            self.assertEqual(assets["ma_three_%d" % index]["classification"], "stale_candidate")
            self.assertIn("losing attempt", " ".join(assets["ma_three_%d" % index]["evidence"]))

    def test_10_uncertain_url_equivalence_never_matches(self):
        # (a) public_id prefix trap: asset_1 must not match asset_10's URL.
        self.add_post("post_prefix", "u10", "cid-prefix",
                      main_img="https://res.cloudinary.com/demo/image/upload/v1/asset_10.png")
        self.add_asset("ma_prefix", "kandid/dev/asset_1",
                       "https://res.cloudinary.com/demo/image/upload/v1/asset_1.png",
                       "u10", "cid-prefix", "pubatt_prefix")
        # (b) same filename on a different host.
        self.add_post("post_otherhost", "u10b", "cid-host",
                      main_img="https://evil.example.test/upload/v1/asset_host.png")
        self.add_asset("ma_host", "kandid/dev/asset_host",
                       "https://res.cloudinary.com/demo/image/upload/v1/asset_host.png",
                       "u10b", "cid-host", "pubatt_host")

        assets = self.by_id(self.report())
        self.assertNotEqual(assets["ma_prefix"]["classification"], "referenced")
        self.assertNotEqual(assets["ma_host"]["classification"], "referenced")

    def test_10b_secondary_rule_matches_version_and_extension_variants(self):
        self.add_post("post_variant", "u10c", "cid-variant",
                      main_img="https://res.cloudinary.com/demo/image/upload/v9/kandid/dev/asset_9.jpg")
        self.add_asset("ma_variant", "kandid/dev/asset_9",
                       "https://res.cloudinary.com/demo/image/upload/v1/kandid/dev/asset_9.png",
                       "u10c", "cid-variant", "pubatt_variant", post_id="post_variant")
        asset = self.by_id(self.report())["ma_variant"]
        self.assertEqual(asset["classification"], "referenced")
        self.assertIn("public_id path match", " ".join(asset["evidence"]))

    def test_10c_url_referenced_by_an_unattached_post_is_ambiguous(self):
        # Another capture's post happens to reference this URL: never a candidate.
        self.add_post("post_other_capture", "u11", "cid-other",
                      main_img="https://res.cloudinary.com/demo/image/upload/v1/reused.png")
        self.add_asset("ma_reused", "kandid/dev/reused",
                       "https://res.cloudinary.com/demo/image/upload/v1/reused.png",
                       "u11", "cid-mine", "pubatt_mine")
        asset = self.by_id(self.report())["ma_reused"]
        self.assertEqual(asset["classification"], "ambiguous")
        self.assertIn("without an attached ledger row", " ".join(asset["evidence"]))


class BCliAndSafety(SqliteReportBase):
    def test_11_empty_ledger_is_a_valid_report(self):
        report = self.report()
        self.assertEqual(report["summary"]["total_ledger_rows"], 0)
        self.assertEqual(report["summary"]["candidates"], 0)
        self.assertTrue(report["read_only"])
        text = R.render_human(report)
        self.assertIn("ledger is empty", text)

    def test_12_missing_ledger_table_exits_three(self):
        tmpdir = tempfile.mkdtemp(prefix="kandid_orphan_empty_")
        path = os.path.join(tmpdir, "empty.db")
        sqlite3.connect(path).close()  # valid SQLite file, no tables
        try:
            self.assertEqual(R.main(["--db-file", path]), 3)
            conn = sqlite3.connect(path)
            try:
                tables = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
            finally:
                conn.close()
            self.assertEqual(tables, [], "the reporter must never create tables")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_12b_missing_database_file_exits_two(self):
        errors = io.StringIO()
        with patch("sys.stderr", errors):
            code = R.main(["--db-file", "/nonexistent/kandid_orphan.db"])
        self.assertEqual(code, 2)
        self.assertIn("not found", errors.getvalue())

    def test_13_sqlite_is_opened_read_only(self):
        self.add_asset("ma_ro", "kandid/dev/ro", "https://res.cloudinary.com/demo/image/upload/v1/ro.png",
                       "u_ro", "cid-ro", "pubatt_ro")
        conn, label = R._connect_sqlite_readonly(server.DB_FILE)
        try:
            self.assertIn("read-only", label)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO media_assets (id) VALUES ('ma_forbidden')")
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM media_assets")
        finally:
            conn.close()
        self.assertEqual(
            len(list(server.get_db().execute("SELECT id FROM media_assets WHERE id = 'ma_forbidden'"))), 0
        )

    def test_16_reporter_run_leaves_rows_and_schema_unchanged(self):
        self.add_post("post_safe", "u_safe", "cid-safe",
                      main_img="https://res.cloudinary.com/demo/image/upload/v1/safe.png")
        self.add_asset("ma_safe_win", "kandid/dev/safe",
                       "https://res.cloudinary.com/demo/image/upload/v1/safe.png",
                       "u_safe", "cid-safe", "pubatt_safe_win", post_id="post_safe")
        self.add_asset("ma_safe_lose", "kandid/dev/safe2",
                       "https://res.cloudinary.com/demo/image/upload/v1/safe2.png",
                       "u_safe", "cid-safe", "pubatt_safe_lose")

        # Snapshot into a standalone copy: no writer is open after this point, so
        # any byte change can only come from the reporter.
        copy_path = os.path.join(self._tmpdir, "immutable_%s.db" % uuid.uuid4().hex[:8])
        conn = server.get_db()
        try:
            conn.execute("VACUUM INTO ?", (copy_path,))
        finally:
            conn.close()

        def snapshot():
            reader = sqlite3.connect("file:%s?mode=ro" % copy_path, uri=True)
            try:
                schema = [tuple(row) for row in reader.execute(
                    "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
                )]
                rows = {}
                for table in ("media_assets", "posts"):
                    rows[table] = sorted(
                        tuple(str(value) for value in row)
                        for row in reader.execute("SELECT * FROM %s" % table)
                    )
                return schema, rows
            finally:
                reader.close()

        before = snapshot()
        before_hash = sha256_of(copy_path)
        try:
            stdout = io.StringIO()
            with patch("sys.stdout", stdout):
                self.assertEqual(R.main(["--db-file", copy_path, "--json"]), 0)
                self.assertEqual(R.main(["--db-file", copy_path]), 0)
            after = snapshot()
            self.assertEqual(before[0], after[0], "schema must be unchanged")
            self.assertEqual(before[1], after[1], "rows must be unchanged")
            self.assertEqual(before_hash, sha256_of(copy_path), "the database file must not change")
            self.assertIn("READ-ONLY", stdout.getvalue())
        finally:
            try:
                os.remove(copy_path)
            except OSError:
                pass

    def test_17_json_output_is_machine_readable(self):
        self.add_asset("ma_json", "kandid/dev/json", "https://res.cloudinary.com/demo/image/upload/v1/json.png",
                       "u_json", "cid-json", "pubatt_json")
        buffer = io.StringIO()
        with patch("sys.stdout", buffer):
            code = R.main(["--db-file", server.DB_FILE, "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(buffer.getvalue())
        self.assertEqual(payload["summary"]["total_ledger_rows"], 1)
        asset = payload["assets"][0]
        for key in ("ledger_id", "asset_type", "resource_type", "created_at", "age_hours",
                    "publish_attempt_id", "client_post_id", "post_id", "classification", "evidence"):
            self.assertIn(key, asset)
        self.assertEqual(asset["classification"], "stale_candidate")


@unittest.skipUnless(
    os.environ.get("KANDID_TEST_POSTGRES_URL"),
    "set KANDID_TEST_POSTGRES_URL to a disposable PostgreSQL database to run the PG reporter checks",
)
class CPostgresReporter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        url = os.environ["KANDID_TEST_POSTGRES_URL"]
        import urllib.parse

        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").strip().lower()
        dbname = (parsed.path or "").lstrip("/")
        if host not in ("127.0.0.1", "localhost", "::1") and not host.startswith("/"):
            raise AssertionError("refusing to run against a non-loopback host: %r" % host)
        if not dbname.endswith("_test"):
            raise AssertionError("database name must end with '_test' (got %r)" % dbname)
        cls._url = url
        cls._orig_url = server.DATABASE_URL
        cls._orig_env = os.environ.get("ENVIRONMENT")
        server.DATABASE_URL = url
        os.environ["ENVIRONMENT"] = "development"
        server.init_db()

    @classmethod
    def tearDownClass(cls):
        server.DATABASE_URL = cls._orig_url
        if cls._orig_env is None:
            os.environ.pop("ENVIRONMENT", None)
        else:
            os.environ["ENVIRONMENT"] = cls._orig_env

    def setUp(self):
        self.uid = "orphanpg_" + uuid.uuid4().hex[:10]
        conn = server.get_db()
        conn.execute("DELETE FROM media_assets WHERE user_id = ?", (self.uid,))
        conn.execute("DELETE FROM posts WHERE user_id = ?", (self.uid,))
        conn.commit()
        conn.close()

    def tearDown(self):
        conn = server.get_db()
        conn.execute("DELETE FROM media_assets WHERE user_id = ?", (self.uid,))
        conn.execute("DELETE FROM posts WHERE user_id = ?", (self.uid,))
        conn.commit()
        conn.close()

    def _seed(self):
        conn = server.get_db()
        if not conn.execute("SELECT id FROM users WHERE id = ?", (self.uid,)).fetchone():
            conn.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt) "
                "VALUES (?, ?, ?, 'PG', 'h', 's')",
                (self.uid, self.uid + "@orphan.test", self.uid),
            )
            conn.commit()
        conn.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, "
            "caption, client_post_id) VALUES (?, ?, 'PG', 'pg', ?, '', 'c', ?)",
            ("post_pgwin_" + self.uid, self.uid,
             "https://res.cloudinary.com/demo/image/upload/v1/pg_win.png", "cidpg-" + self.uid),
        )
        for ledger_id, public_id, url, attempt, post_id in (
            ("ma_pgwin_" + self.uid, "kandid/dev/pg_win",
             "https://res.cloudinary.com/demo/image/upload/v1/pg_win.png",
             "pubatt_pgwin_" + self.uid, "post_pgwin_" + self.uid),
            ("ma_pglose_" + self.uid, "kandid/dev/pg_lose",
             "https://res.cloudinary.com/demo/image/upload/v1/pg_lose.png",
             "pubatt_pglose_" + self.uid, None),
        ):
            conn.execute(
                "INSERT INTO media_assets (id, public_id, asset_type, resource_type, delivery_url, "
                "format, bytes, user_id, client_post_id, publish_attempt_id, post_id, status, "
                "created_at, updated_at) VALUES (?, ?, 'image', 'image', ?, 'png', 1, ?, ?, ?, ?, ?, ?, ?)",
                (ledger_id, public_id, url, self.uid, "cidpg-" + self.uid, attempt, post_id,
                 "attached" if post_id else "uploaded", OLD, OLD),
            )
        conn.commit()
        conn.close()
        return "cidpg-" + self.uid

    def _report(self, prefer=None):
        conn, label = R._connect_postgres_readonly(self._url, prefer)
        try:
            report = R.build_report(conn, label, True, 24.0, now=NOW)
        finally:
            conn.close()
        return report

    def _mine(self, report):
        return {a["ledger_id"]: a for a in report["assets"] if a["client_post_id"] == "cidpg-" + self.uid}

    def test_14_postgres_read_only_session_is_enforced(self):
        for prefer, expected in (("psycopg2", "psycopg2"), ("pg8000", "pg8000")):
            conn, label = R._connect_postgres_readonly(self._url, prefer)
            try:
                self.assertIn("read-only", label)
                self.assertIn(expected, label)
                cur = conn.cursor()
                with self.assertRaises(Exception):
                    cur.execute("INSERT INTO media_assets (id) VALUES ('ma_forbidden_pg')")
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

    def test_15_classification_is_driver_independent(self):
        self._seed()
        reports = {}
        for prefer in ("psycopg2", "pg8000"):
            report = self._report(prefer)
            reports[prefer] = {k: v["classification"] for k, v in self._mine(report).items()}
        self.assertEqual(reports["psycopg2"], reports["pg8000"])
        self.assertEqual(reports["psycopg2"]["ma_pgwin_" + self.uid], "referenced")
        self.assertEqual(reports["psycopg2"]["ma_pglose_" + self.uid], "stale_candidate")

    def test_16_cli_runs_read_only_against_postgres(self):
        self._seed()
        buffer = io.StringIO()
        with patch("sys.stdout", buffer):
            code = R.main(["--database-url", self._url, "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(buffer.getvalue())
        self.assertTrue(payload["read_only"])
        self.assertIn("postgres (read-only", payload["source"])
        mine = {a["ledger_id"]: a for a in payload["assets"] if a["client_post_id"] == "cidpg-" + self.uid}
        self.assertEqual(len(mine), 2)

    def test_17_cli_never_echoes_the_database_url(self):
        self._seed()
        buffer = io.StringIO()
        errors = io.StringIO()
        with patch("sys.stdout", buffer), patch("sys.stderr", errors):
            R.main(["--database-url", self._url, "--json"])
        combined = buffer.getvalue() + errors.getvalue()
        self.assertNotIn("pgtest", combined)
        self.assertNotIn(self._url, combined)


if __name__ == "__main__":
    unittest.main(verbosity=2)
