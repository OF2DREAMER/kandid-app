#!/usr/bin/env python3
"""
Tests for tools/orphan_asset_review.py (grouped review queue, READ-ONLY).

Covers the required matrix:
  multiple assets per attempt, multiple attempts per client key, multiple users,
  mixed classifications, recent/referenced exclusion, ambiguous assets that can
  never be approved, missing asset, changed metadata, newly referenced asset,
  tampered manifest digest, repeated approval, rejected/investigation excluded
  from approval, empty queue, missing ledger, deterministic digest, SQLite
  read-only behaviour, PostgreSQL read-only behaviour on psycopg2 and pg8000,
  no database writes, and tampered review state.

Run: python3 test_orphan_asset_review.py
PostgreSQL checks need KANDID_TEST_POSTGRES_URL pointing at a disposable
loopback database whose name ends in "_test".
"""

import copy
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
from datetime import datetime, timedelta
from unittest.mock import patch

os.environ.pop("DATABASE_URL", None)
os.environ["ENVIRONMENT"] = "development"

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server  # noqa: E402

TOOLS = os.path.join(PROJECT_DIR, "tools")


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(TOOLS, filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RV = _load("orphan_asset_review", "orphan_asset_review.py")
R = RV.R

NOW = datetime(2026, 4, 1, 12, 0, 0)
OLD = "2026-03-01T00:00:00"
FRESH = "2026-04-01T11:00:00"

URL = "https://res.cloudinary.com/demo/image/upload/v1/%s.png"


def asset_url(public_id):
    return URL % public_id


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


class ReviewBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_review_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "review.db")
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
        self.state_path = os.path.join(self._tmpdir, "state_%s.json" % uuid.uuid4().hex[:8])
        self.addCleanup(self._cleanup_state)

    def _cleanup_state(self):
        for path in (self.state_path, self.state_path + ".tmp"):
            try:
                os.remove(path)
            except OSError:
                pass

    # -- fixtures --------------------------------------------------------
    def ensure_user(self, uid):
        conn = server.get_db()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT id FROM users WHERE id = ?", (uid,))
            if not cursor.fetchone():
                cursor.execute(
                    "INSERT INTO users (id, email, handle, name, password_hash, salt) "
                    "VALUES (?, ?, ?, 'U', 'h', 's')",
                    (uid, uid + "@review.test", "h_" + uid),
                )
                conn.commit()
        finally:
            conn.close()

    def add_post(self, post_id, uid, client_post_id=None, **fields):
        self.ensure_user(uid)
        conn = server.get_db()
        try:
            conn.execute(
                "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, "
                "caption, client_post_id) VALUES (?, ?, 'U', 'u', '', '', 'c', ?)",
                (post_id, uid, client_post_id),
            )
            for field in R.MEDIA_FIELDS:
                if field in fields:
                    conn.execute("UPDATE posts SET %s = ? WHERE id = ?" % field, (fields[field], post_id))
            conn.commit()
        finally:
            conn.close()

    def add_asset(self, ledger_id, public_id, uid, client_post_id, attempt_id,
                  post_id=None, asset_type="image", resource_type="image",
                  created_at=OLD, delivery_url=None):
        conn = server.get_db()
        try:
            conn.execute(
                "INSERT INTO media_assets (id, public_id, asset_type, resource_type, delivery_url, "
                "format, bytes, user_id, client_post_id, publish_attempt_id, post_id, status, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'png', 42, ?, ?, ?, ?, ?, ?, ?)",
                (ledger_id, public_id, asset_type, resource_type,
                 delivery_url or asset_url(public_id), uid, client_post_id, attempt_id, post_id,
                 "attached" if post_id else "uploaded", created_at, created_at),
            )
            conn.commit()
        finally:
            conn.close()

    def update_asset(self, ledger_id, **fields):
        conn = server.get_db()
        try:
            for key, value in fields.items():
                conn.execute("UPDATE media_assets SET %s = ? WHERE id = ?" % key, (value, ledger_id))
            conn.commit()
        finally:
            conn.close()

    # -- tool helpers ----------------------------------------------------
    def fresh(self, min_age=24.0):
        return RV.fresh_report(db_file=server.DB_FILE, min_age_hours=min_age, now=NOW)

    def queue(self):
        return RV.build_queue(self.fresh(), state={"decisions": {}})

    def decide(self, ledger_id, decision, reviewer="alice", decisions=None):
        decisions = {} if decisions is None else decisions
        report = self.fresh()
        result = RV.decide(ledger_id, decision, reviewer, report, decisions, now=NOW)
        return result, decisions

    def cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            code = RV.main(argv + ["--db-file", server.DB_FILE, "--state", self.state_path])
        return code, out.getvalue(), err.getvalue()


class AQueue(ReviewBase):
    def test_01_multiple_assets_in_one_attempt_form_one_group(self):
        for index in range(3):
            self.add_asset("ma_multi_%d" % index, "kandid/dev/multi_%d" % index,
                           "u1", "cid-multi", "pubatt_multi",
                           asset_type=("image" if index < 2 else "audio"),
                           resource_type=("image" if index < 2 else "video"))
        queue = self.queue()
        self.assertEqual(len(queue["groups"]), 1)
        group = queue["groups"][0]
        self.assertEqual(group["publish_attempt_id"], "pubatt_multi")
        self.assertEqual(group["asset_count"], 3)
        self.assertEqual(group["asset_types"], ["audio", "image"])
        self.assertEqual(group["resource_types"], ["image", "video"])
        self.assertEqual(queue["counts"]["eligible"], 3)
        self.assertEqual({a["ledger_id"] for a in group["assets"]},
                         {"ma_multi_0", "ma_multi_1", "ma_multi_2"})

    def test_02_multiple_attempts_sharing_a_client_key(self):
        self.add_post("post_win2", "u2", "cid-shared",
                      main_img=asset_url("kandid/dev/shared_win"))
        self.add_asset("ma_win2", "kandid/dev/shared_win", "u2", "cid-shared", "pubatt_win2",
                       post_id="post_win2")
        for index in (1, 2):
            self.add_asset("ma_lose2_%d" % index, "kandid/dev/lose2_%d" % index,
                           "u2", "cid-shared", "pubatt_lose2_%d" % index)
        queue = self.queue()
        attempts = [g["publish_attempt_id"] for g in queue["groups"]]
        self.assertEqual(sorted(attempts), ["pubatt_lose2_1", "pubatt_lose2_2"])
        for group in queue["groups"]:
            self.assertIn("pubatt_win2", group["winning_attempt_ids"])
            self.assertEqual(group["client_post_ids"], ["cid-shared"])

    def test_03_multiple_users_are_separate_groups(self):
        self.add_asset("ma_u1", "kandid/dev/u1_asset", "user_one", "cid-u1", "pubatt_u1")
        self.add_asset("ma_u2", "kandid/dev/u2_asset", "user_two", "cid-u2", "pubatt_u2")
        queue = self.queue()
        self.assertEqual(len(queue["groups"]), 2)
        by_attempt = {g["publish_attempt_id"]: g for g in queue["groups"]}
        self.assertEqual(by_attempt["pubatt_u1"]["user_ids"], ["user_one"])
        self.assertEqual(by_attempt["pubatt_u2"]["user_ids"], ["user_two"])

    def test_04_mixed_classifications_stay_asset_level(self):
        self.add_post("post_mixed", "u4", "cid-mixed",
                      main_img=asset_url("kandid/dev/mixed_attached"))
        self.add_asset("ma_mixed_attached", "kandid/dev/mixed_attached", "u4", "cid-mixed",
                       "pubatt_mixed", post_id="post_mixed")
        self.add_asset("ma_mixed_stale", "kandid/dev/mixed_stale", "u4", "cid-mixed", "pubatt_mixed")
        queue = self.queue()
        self.assertEqual(queue["counts"]["eligible"], 1)
        self.assertEqual(queue["counts"]["excluded"], 1)
        self.assertEqual(queue["groups"][0]["asset_count"], 1)
        # There is no group-level approval path at all.
        self.assertFalse(hasattr(RV, "approve_group"))
        self.assertFalse(hasattr(RV, "approve_attempt"))
        with self.assertRaises(RV.ReviewError) as ctx:
            self.decide("pubatt_mixed", "approved_for_future_cleanup")
        self.assertEqual(ctx.exception.exit_code, 4)

    def test_05_recent_and_referenced_are_excluded(self):
        self.add_post("post_ref", "u5", "cid-ref",
                      main_img=asset_url("kandid/dev/ref_asset"))
        self.add_asset("ma_ref", "kandid/dev/ref_asset", "u5", "cid-ref", "pubatt_ref",
                       post_id="post_ref")
        self.add_asset("ma_fresh", "kandid/dev/fresh_asset", "u5", "cid-fresh", "pubatt_fresh",
                       created_at=FRESH)
        queue = self.queue()
        self.assertEqual(queue["groups"], [])
        self.assertEqual(queue["counts"]["eligible"], 0)
        self.assertEqual(queue["counts"]["excluded"], 2)
        self.assertEqual({a["classification"] for a in queue["excluded"]}, {"referenced", "recent"})

    def test_13_empty_queue_previews_cleanly(self):
        code, out, err = self.cli(["preview"])
        self.assertEqual(code, 0, err)
        self.assertIn("approval queue is empty", out)
        self.assertIn("eligible (stale_candidate) : 0", out)

    def test_14_missing_ledger_exits_three(self):
        tmpdir = tempfile.mkdtemp(prefix="review_empty_")
        path = os.path.join(tmpdir, "empty.db")
        sqlite3.connect(path).close()
        try:
            err = io.StringIO()
            with patch("sys.stderr", err):
                code = RV.main(["preview", "--db-file", path, "--state", self.state_path])
            self.assertEqual(code, 3)
            self.assertIn("media_assets ledger table is missing", err.getvalue())
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class BDecisions(ReviewBase):
    def test_06_ambiguous_cannot_be_approved(self):
        self.add_post("post_other", "u6", "cid-other",
                      main_img=asset_url("kandid/dev/reused"))
        self.add_asset("ma_reused", "kandid/dev/reused", "u6", "cid-mine", "pubatt_mine")
        report = self.fresh()
        asset = {a["ledger_id"]: a for a in report["assets"]}["ma_reused"]
        self.assertEqual(asset["classification"], "ambiguous")
        code, out, err = self.cli([
            "decide", "ma_reused", "--decision", "approved_for_future_cleanup", "--reviewer", "alice",
        ])
        self.assertEqual(code, 4, out + err)
        self.assertFalse(os.path.exists(self.state_path))

    def test_06b_ambiguous_can_be_marked_for_investigation(self):
        self.add_post("post_other2", "u6b", "cid-other",
                      main_img=asset_url("kandid/dev/reused2"))
        self.add_asset("ma_reused2", "kandid/dev/reused2", "u6b", "cid-mine", "pubatt_mine")
        code, out, err = self.cli([
            "decide", "ma_reused2", "--decision", "needs_investigation", "--reviewer", "alice",
        ])
        self.assertEqual(code, 0, out + err)
        state = RV.load_state(self.state_path)
        self.assertEqual(state["decisions"]["ma_reused2"]["decision"], "needs_investigation")

    def test_07_missing_asset_is_refused(self):
        code, out, err = self.cli([
            "decide", "ma_does_not_exist", "--decision", "approved_for_future_cleanup",
            "--reviewer", "alice",
        ])
        self.assertEqual(code, 4)
        self.assertIn("not in the current ledger report", err)

    def test_08_changed_metadata_is_refused(self):
        self.add_asset("ma_changed", "kandid/dev/changed", "u8", "cid-changed", "pubatt_changed")
        decisions = {}
        self.decide("ma_changed", "approved_for_future_cleanup", decisions=decisions)
        RV.save_state(self.state_path, decisions)

        self.update_asset("ma_changed", public_id="kandid/dev/changed_v2",
                          delivery_url=asset_url("kandid/dev/changed_v2"))
        code, out, err = self.cli([
            "decide", "ma_changed", "--decision", "approved_for_future_cleanup", "--reviewer", "alice",
        ])
        self.assertEqual(code, 4)
        self.assertIn("public_id changed", err)

    def test_09_newly_referenced_asset_blocks_export(self):
        self.add_asset("ma_later", "kandid/dev/later", "u9", "cid-later", "pubatt_later")
        decisions = {}
        self.decide("ma_later", "approved_for_future_cleanup", decisions=decisions)
        RV.save_state(self.state_path, decisions)

        # After the decision, a post starts referencing the asset.
        self.add_post("post_later", "u9", "cid-other",
                      main_img=asset_url("kandid/dev/later"))
        code, out, err = self.cli(["export", "--reviewer", "alice", "--out",
                                   os.path.join(self._tmpdir, "later.json")])
        self.assertEqual(code, 4, out + err)
        self.assertIn("no longer clean candidates", err)

    def test_11_repeated_approval_is_idempotent(self):
        self.add_asset("ma_repeat", "kandid/dev/repeat", "u11", "cid-repeat", "pubatt_repeat")
        decisions = {}
        first, _ = self.decide("ma_repeat", "approved_for_future_cleanup", decisions=decisions)
        RV.save_state(self.state_path, decisions)
        second, _ = self.decide("ma_repeat", "approved_for_future_cleanup", decisions=decisions)
        self.assertFalse(first["already_recorded"])
        self.assertTrue(second["already_recorded"])
        state = RV.load_state(self.state_path)
        self.assertEqual(len(state["decisions"]), 1)
        self.assertEqual(state["decisions"]["ma_repeat"]["decided_at"], NOW.strftime("%Y-%m-%dT%H:%M:%SZ"))

    def test_12_rejected_and_investigation_are_not_approved(self):
        for index, decision in ((1, "approved_for_future_cleanup"), (2, "rejected"),
                                (3, "needs_investigation")):
            self.add_asset("ma_d%d" % index, "kandid/dev/d%d" % index, "u12",
                           "cid-d%d" % index, "pubatt_d%d" % index)
            self.decide("ma_d%d" % index, decision)
        # Decide through the CLI so the state file is written by the tool itself.
        for index, decision in ((1, "approved_for_future_cleanup"), (2, "rejected"),
                                (3, "needs_investigation")):
            code, out, err = self.cli([
                "decide", "ma_d%d" % index, "--decision", decision, "--reviewer", "alice",
            ])
            self.assertEqual(code, 0, out + err)

        out_path = os.path.join(self._tmpdir, "manifest_mixed.json")
        code, out, err = self.cli(["export", "--reviewer", "alice", "--out", out_path])
        self.assertEqual(code, 0, out + err)
        with open(out_path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
        self.assertEqual([r["ledger_id"] for r in manifest["approved"]], ["ma_d1"])
        self.assertEqual([r["ledger_id"] for r in manifest["rejected"]], ["ma_d2"])
        self.assertEqual([r["ledger_id"] for r in manifest["needs_investigation"]], ["ma_d3"])
        self.assertEqual(manifest["counts"], {"approved": 1, "rejected": 1, "needs_investigation": 1})
        self.assertEqual(manifest["approval_scope"], "future_cleanup_review_only")
        self.assertFalse(manifest["immediate_deletion_authorized"])
        self.assertEqual(RV.validate_manifest(manifest), [])

    def test_12b_tampered_state_file_fails_safely(self):
        self.add_asset("ma_state", "kandid/dev/state", "u12b", "cid-state", "pubatt_state")
        code, out, err = self.cli([
            "decide", "ma_state", "--decision", "approved_for_future_cleanup", "--reviewer", "alice",
        ])
        self.assertEqual(code, 0, out + err)
        with open(self.state_path, "r", encoding="utf-8") as handle:
            payload = json.load(handle)
        payload["decisions"]["ma_state"]["decision"] = "rejected"
        with open(self.state_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        err = io.StringIO()
        with patch("sys.stderr", err):
            code = RV.main(["preview", "--db-file", server.DB_FILE, "--state", self.state_path])
        self.assertEqual(code, 2)
        self.assertIn("integrity check", err.getvalue())


class CManifest(ReviewBase):
    def test_10_tampered_manifest_digest_is_detected(self):
        self.add_asset("ma_tamper", "kandid/dev/tamper", "u10", "cid-tamper", "pubatt_tamper")
        decisions = {}
        self.decide("ma_tamper", "approved_for_future_cleanup", decisions=decisions)
        report = self.fresh()
        queue = RV.build_queue(report, state={"decisions": decisions})
        manifest = RV.build_manifest(report, queue, decisions, "alice", now=NOW)
        self.assertEqual(RV.validate_manifest(manifest), [])

        manifest["approved"][0]["public_id"] = "kandid/dev/tampered"
        problems = RV.validate_manifest(manifest)
        self.assertTrue(any("digest mismatch" in p for p in problems), problems)

        path = os.path.join(self._tmpdir, "tampered.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle)
        err = io.StringIO()
        with patch("sys.stderr", err):
            code = RV.main(["validate", path])
        self.assertEqual(code, 5)
        self.assertIn("digest mismatch", err.getvalue())

    def test_15_digest_is_deterministic(self):
        self.add_asset("ma_det", "kandid/dev/det", "u15", "cid-det", "pubatt_det")
        decisions = {}
        self.decide("ma_det", "approved_for_future_cleanup", decisions=decisions)
        report = self.fresh()
        queue = RV.build_queue(report, state={"decisions": decisions})
        first = RV.build_manifest(report, queue, decisions, "alice", now=NOW)
        second = RV.build_manifest(report, queue, decisions, "alice", now=NOW)
        self.assertEqual(first["integrity"]["digest"], second["integrity"]["digest"])
        self.assertEqual(RV.canonical_json(first), RV.canonical_json(second))

        other_reviewer = RV.build_manifest(report, queue, decisions, "bob", now=NOW)
        self.assertNotEqual(first["integrity"]["digest"], other_reviewer["integrity"]["digest"])

    def test_15b_empty_decisions_cannot_be_exported(self):
        code, out, err = self.cli(["export", "--reviewer", "alice",
                                   "--out", os.path.join(self._tmpdir, "empty.json")])
        self.assertEqual(code, 4)
        self.assertIn("no review decisions", err)

    def test_15c_validate_rejects_missing_and_malformed_files(self):
        err = io.StringIO()
        with patch("sys.stderr", err):
            self.assertEqual(RV.main(["validate", os.path.join(self._tmpdir, "absent.json")]), 5)
        bad = os.path.join(self._tmpdir, "bad.json")
        with open(bad, "w", encoding="utf-8") as handle:
            handle.write("{not json")
        with patch("sys.stderr", err):
            self.assertEqual(RV.main(["validate", bad]), 5)

    def test_15d_cli_export_roundtrip_validates(self):
        self.add_asset("ma_round", "kandid/dev/round", "u15d", "cid-round", "pubatt_round")
        code, out, err = self.cli([
            "decide", "ma_round", "--decision", "approved_for_future_cleanup", "--reviewer", "alice",
        ])
        self.assertEqual(code, 0, out + err)
        path = os.path.join(self._tmpdir, "roundtrip.json")
        code, out, err = self.cli(["export", "--reviewer", "alice", "--out", path])
        self.assertEqual(code, 0, out + err)
        self.assertIn("approval scope: future_cleanup_review_only", out)
        self.assertEqual(RV.main(["validate", path]), 0)


class DSafety(ReviewBase):
    def test_16_sqlite_reader_is_read_only(self):
        conn, label, is_postgres = RV.open_reader(db_file=server.DB_FILE)
        try:
            self.assertIn("read-only", label)
            self.assertFalse(is_postgres)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO media_assets (id) VALUES ('ma_forbidden')")
        finally:
            conn.close()

    def test_18_full_workflow_does_not_touch_the_database(self):
        self.add_asset("ma_safe1", "kandid/dev/safe1", "u18", "cid-safe", "pubatt_safe1")
        self.add_asset("ma_safe2", "kandid/dev/safe2", "u18", "cid-safe", "pubatt_safe2")

        def snapshot():
            conn = server.get_db()
            try:
                schema = [tuple(row) for row in conn.execute(
                    "SELECT type, name, sql FROM sqlite_master ORDER BY type, name")]
                rows = {}
                for table in ("media_assets", "posts"):
                    rows[table] = sorted(tuple(str(v) for v in row)
                                         for row in conn.execute("SELECT * FROM %s" % table))
                return schema, rows
            finally:
                conn.close()

        before = snapshot()
        before_hash = sha256_file(server.DB_FILE)
        self.assertEqual(self.cli(["preview"])[0], 0)
        self.assertEqual(self.cli(["decide", "ma_safe1", "--decision",
                                   "approved_for_future_cleanup", "--reviewer", "alice"])[0], 0)
        path = os.path.join(self._tmpdir, "safe.json")
        self.assertEqual(self.cli(["export", "--reviewer", "alice", "--out", path])[0], 0)
        self.assertEqual(RV.main(["validate", path]), 0)
        after = snapshot()
        self.assertEqual(before, after)
        self.assertEqual(before_hash, sha256_file(server.DB_FILE))

    def test_18b_cli_show_and_json_preview(self):
        self.add_asset("ma_show", "kandid/dev/show", "u18b", "cid-show", "pubatt_show")
        code, out, err = self.cli(["show", "--attempt", "pubatt_show"])
        self.assertEqual(code, 0, out + err)
        self.assertIn("ma_show", out)
        self.assertIn("evidence:", out)

        code, out, err = self.cli(["preview", "--json"])
        self.assertEqual(code, 0, out + err)
        payload = json.loads(out)
        self.assertEqual(payload["counts"]["eligible"], 1)
        self.assertEqual(payload["groups"][0]["publish_attempt_id"], "pubatt_show")

        code, out, err = self.cli(["show", "--attempt", "pubatt_absent"])
        self.assertEqual(code, 4)


@unittest.skipUnless(
    os.environ.get("KANDID_TEST_POSTGRES_URL"),
    "set KANDID_TEST_POSTGRES_URL to a disposable PostgreSQL database for the PG review checks",
)
class EPostgresReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import urllib.parse

        url = os.environ["KANDID_TEST_POSTGRES_URL"]
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        dbname = (parsed.path or "").lstrip("/")
        if host not in ("127.0.0.1", "localhost", "::1") and not host.startswith("/"):
            raise AssertionError("refusing non-loopback host %r" % host)
        if not dbname.endswith("_test"):
            raise AssertionError("database name must end with _test (got %r)" % dbname)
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
        self.uid = "revpg_" + uuid.uuid4().hex[:10]
        self.cid = "cidpg-" + uuid.uuid4().hex[:8]
        self.attempt = "pubatt_pg_" + uuid.uuid4().hex[:8]
        self.ledger_id = "ma_pg_" + uuid.uuid4().hex[:8]
        self.public_id = "kandid/dev/pg_" + uuid.uuid4().hex[:8]
        conn = server.get_db()
        try:
            conn.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt) "
                "VALUES (?, ?, ?, 'PG', 'h', 's')",
                (self.uid, self.uid + "@review.test", self.uid),
            )
            conn.execute(
                "INSERT INTO media_assets (id, public_id, asset_type, resource_type, delivery_url, "
                "format, bytes, user_id, client_post_id, publish_attempt_id, post_id, status, "
                "created_at, updated_at) VALUES (?, ?, 'image', 'image', ?, 'png', 42, ?, ?, ?, "
                "NULL, 'uploaded', ?, ?)",
                (self.ledger_id, self.public_id, asset_url(self.public_id), self.uid, self.cid,
                 self.attempt, OLD, OLD),
            )
            conn.commit()
        finally:
            conn.close()
        self.state_path = os.path.join(tempfile.mkdtemp(prefix="pgrev_"), "state.json")

    def tearDown(self):
        conn = server.get_db()
        try:
            conn.execute("DELETE FROM media_assets WHERE user_id = ?", (self.uid,))
            conn.execute("DELETE FROM posts WHERE user_id = ?", (self.uid,))
            conn.commit()
        finally:
            conn.close()
        shutil.rmtree(os.path.dirname(self.state_path), ignore_errors=True)

    def _preview(self, prefer):
        report = RV.fresh_report(database_url=self._url, driver=prefer)
        queue = RV.build_queue(report, state={"decisions": {}})
        return {a["ledger_id"]: a for a in report["assets"]}, queue

    def test_17a_read_only_enforced_for_both_drivers(self):
        for prefer in ("psycopg2", "pg8000"):
            conn, label, is_postgres = RV.open_reader(database_url=self._url, driver=prefer)
            try:
                self.assertTrue(is_postgres)
                self.assertIn("read-only", label)
                self.assertIn(prefer, label)
                with self.assertRaises(Exception):
                    conn.cursor().execute("INSERT INTO media_assets (id) VALUES ('ma_forbidden_pg')")
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

    def test_17b_queue_is_identical_across_drivers(self):
        results = {}
        for prefer in ("psycopg2", "pg8000"):
            assets, queue = self._preview(prefer)
            results[prefer] = (
                assets[self.ledger_id]["classification"],
                queue["counts"]["eligible"],
                [g["publish_attempt_id"] for g in queue["groups"] if g["publish_attempt_id"] == self.attempt],
            )
        self.assertEqual(results["psycopg2"], results["pg8000"])
        self.assertEqual(results["psycopg2"][0], "stale_candidate")

    def test_17c_cli_decide_and_export_against_postgres(self):
        env = {"KANDID_TEST_POSTGRES_URL": self._url}
        with patch.dict(os.environ, env):
            base = ["--database-url", self._url, "--state", self.state_path]
            out, err = io.StringIO(), io.StringIO()
            with patch("sys.stdout", out), patch("sys.stderr", err):
                code = RV.main(["decide", self.ledger_id, "--decision",
                                "approved_for_future_cleanup", "--reviewer", "pg_reviewer"] + base)
            self.assertEqual(code, 0, out.getvalue() + err.getvalue())

            manifest_path = os.path.join(os.path.dirname(self.state_path), "pg_manifest.json")
            out, err = io.StringIO(), io.StringIO()
            with patch("sys.stdout", out), patch("sys.stderr", err):
                code = RV.main(["export", "--reviewer", "pg_reviewer", "--out", manifest_path] + base)
            self.assertEqual(code, 0, out.getvalue() + err.getvalue())

            with open(manifest_path, "r", encoding="utf-8") as handle:
                manifest = json.load(handle)
            self.assertEqual([r["ledger_id"] for r in manifest["approved"]], [self.ledger_id])
            self.assertEqual(RV.validate_manifest(manifest), [])

            out, err = io.StringIO(), io.StringIO()
            with patch("sys.stdout", out), patch("sys.stderr", err):
                self.assertEqual(RV.main(["validate", manifest_path]), 0)

    def test_17d_decision_workflow_does_not_write_rows(self):
        def snapshot():
            conn = server.get_db()
            try:
                return sorted(tuple(str(v) for v in row) for row in
                              conn.execute("SELECT * FROM media_assets WHERE user_id = ?", (self.uid,)))
            finally:
                conn.close()

        before = snapshot()
        decisions = {}
        report = RV.fresh_report(database_url=self._url)
        RV.decide(self.ledger_id, "approved_for_future_cleanup", "drv", report, decisions, now=NOW)
        queue = RV.build_queue(report, state={"decisions": decisions})
        RV.build_manifest(report, queue, decisions, "drv", now=NOW)
        self.assertEqual(before, snapshot())


class FManifestSemantics(ReviewBase):
    """Phase 3A: strict, fail-closed semantic validation for manifest version 1.

    Every mutation below recomputes the unkeyed SHA-256 digest, so only semantic
    checks can catch it. A valid digest must never bypass structural validation.
    """

    # -- fixtures --------------------------------------------------------
    def valid_manifest(self):
        record = {
            "ledger_id": "ma_valid",
            "public_id": "kandid/dev/valid",
            "resource_type": "image",
            "asset_type": "image",
            "publish_attempt_id": "pubatt_valid",
            "client_post_id": "cid-valid",
            "post_id": "",
            "delivery_url": "https://res.cloudinary.com/demo/image/upload/v1/kandid/dev/valid.png",
            "created_at": "2026-03-01T00:00:00",
            "bytes": 42,
            "classification": "stale_candidate",
            "evidence": ["attempt pubatt_win is attached to post post_valid"],
            "decision": "approved_for_future_cleanup",
            "reviewer": "alice",
            "decided_at": "2026-04-01T12:00:00Z",
        }
        manifest = {
            "manifest_format_version": 1,
            "approval_scope": RV.APPROVAL_SCOPE,
            "immediate_deletion_authorized": False,
            "deletion_performed": False,
            "notice": "Approval is not a digital signature or proof of identity.",
            "created_at": "2026-04-01T12:00:00Z",
            "reviewer": "alice",
            "source_report": {
                "digest": "a" * 64,
                "generated_at": "2026-04-01T12:00:00Z",
                "source": "sqlite (read-only)",
                "min_age_hours": 24.0,
            },
            "counts": {"approved": 1, "rejected": 0, "needs_investigation": 0},
            "approved": [copy.deepcopy(record)],
            "rejected": [],
            "needs_investigation": [],
            "integrity": {
                "algorithm": "sha256",
                "canonicalization": RV.MANIFEST_CANONICALIZATION,
            },
        }
        manifest["integrity"]["digest"] = RV.manifest_digest(manifest)
        return manifest

    def resealed(self, mutate):
        manifest = self.valid_manifest()
        mutate(manifest)
        integrity = manifest.get("integrity")
        if not isinstance(integrity, dict):
            integrity = {"algorithm": "sha256", "canonicalization": RV.MANIFEST_CANONICALIZATION}
            manifest["integrity"] = integrity
        integrity["digest"] = RV.manifest_digest(manifest)
        return manifest

    def assert_rejected(self, label, manifest):
        problems = RV.validate_manifest(manifest)
        self.assertTrue(problems, "%s was accepted by validate_manifest" % label)
        return problems

    def write_manifest(self, name, manifest):
        path = os.path.join(self._tmpdir, name)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle)
        return path

    # -- baseline --------------------------------------------------------
    def test_30_valid_manifest_passes_and_is_deterministic(self):
        manifest = self.valid_manifest()
        self.assertEqual(RV.validate_manifest(manifest), [])
        self.assertEqual(RV.validate_manifest(copy.deepcopy(manifest)), [])
        self.assertEqual(RV.validate_manifest(copy.deepcopy(manifest)), [])
        # Survives a JSON round trip unchanged.
        self.assertEqual(RV.validate_manifest(json.loads(json.dumps(manifest))), [])
        self.assertEqual(manifest["integrity"]["digest"], RV.manifest_digest(manifest))

    # -- adversarial matrix ---------------------------------------------
    def test_31_semantic_mutations_are_rejected_with_a_recomputed_digest(self):
        def second_approved(manifest, **overrides):
            record = copy.deepcopy(manifest["approved"][0])
            record.update(overrides)
            manifest["approved"].append(record)
            manifest["counts"]["approved"] = len(manifest["approved"])

        cases = {
            "missing counts": lambda m: m.pop("counts"),
            "missing source_report": lambda m: m.pop("source_report"),
            "missing created_at": lambda m: m.pop("created_at"),
            "missing top-level reviewer": lambda m: m.pop("reviewer"),
            "missing approved section": lambda m: m.pop("approved"),
            "approved is not a list": lambda m: m.__setitem__("approved", "nope"),
            "duplicate ledger_id in approved":
                lambda m: m["approved"].append(copy.deepcopy(m["approved"][0])),
            "same ledger_id in approved and rejected":
                lambda m: m["rejected"].append(
                    dict(copy.deepcopy(m["approved"][0]), decision="rejected")),
            "duplicate asset identity":
                lambda m: second_approved(m, ledger_id="ma_other"),
            "same public_id with conflicting resource types":
                lambda m: second_approved(m, ledger_id="ma_video", resource_type="video"),
            "invalid resource_type": lambda m: m["approved"][0].__setitem__("resource_type", "exe"),
            "empty reviewer": lambda m: m["approved"][0].__setitem__("reviewer", ""),
            "whitespace-only reviewer": lambda m: m["approved"][0].__setitem__("reviewer", "   "),
            "untrimmed reviewer": lambda m: m["approved"][0].__setitem__("reviewer", " alice "),
            "invalid decided_at": lambda m: m["approved"][0].__setitem__("decided_at", "2026-13-01T00:00:00Z"),
            "non-string decided_at": lambda m: m["approved"][0].__setitem__("decided_at", 1700000000),
            "evidence as a string": lambda m: m["approved"][0].__setitem__("evidence", "because"),
            "empty evidence list": lambda m: m["approved"][0].__setitem__("evidence", []),
            "blank evidence item": lambda m: m["approved"][0].__setitem__("evidence", ["  "]),
            "missing evidence": lambda m: m["approved"][0].pop("evidence"),
            "missing ledger_id": lambda m: m["approved"][0].pop("ledger_id"),
            "empty ledger_id": lambda m: m["approved"][0].__setitem__("ledger_id", ""),
            "empty publish_attempt_id":
                lambda m: m["approved"][0].__setitem__("publish_attempt_id", ""),
            "empty client_post_id on approved":
                lambda m: m["approved"][0].__setitem__("client_post_id", ""),
            "invalid classification":
                lambda m: m["approved"][0].__setitem__("classification", "bogus"),
            "approved record not classified stale_candidate":
                lambda m: m["approved"][0].__setitem__("classification", "referenced"),
            "decision inconsistent with section":
                lambda m: m["approved"][0].__setitem__("decision", "rejected"),
            "rejected record carrying the approved decision":
                lambda m: m["rejected"].append(
                    dict(copy.deepcopy(m["approved"][0]), ledger_id="ma_r",
                         public_id="kandid/dev/r")),
            "incorrect counts": lambda m: m["counts"].__setitem__("approved", 9),
            "negative count": lambda m: m["counts"].__setitem__("rejected", -1),
            "boolean used as a count": lambda m: m["counts"].__setitem__("approved", True),
            "count for a missing section key": lambda m: m["counts"].pop("rejected"),
            "extra count key": lambda m: m["counts"].__setitem__("pending", 0),
            "boolean approval flag": lambda m: m.__setitem__("immediate_deletion_authorized", True),
            "integer approval flag": lambda m: m.__setitem__("deletion_performed", 0),
            "unsupported manifest version": lambda m: m.__setitem__("manifest_format_version", 2),
            "boolean manifest version": lambda m: m.__setitem__("manifest_format_version", True),
            "unexpected top-level field": lambda m: m.__setitem__("surprise", {"x": 1}),
            "empty notice": lambda m: m.__setitem__("notice", "  "),
            "empty top-level reviewer": lambda m: m.__setitem__("reviewer", " "),
            "invalid created_at": lambda m: m.__setitem__("created_at", "not-a-date"),
            "source report is not an object": lambda m: m.__setitem__("source_report", []),
            "invalid source report digest":
                lambda m: m["source_report"].__setitem__("digest", "abc"),
            "uppercase source report digest":
                lambda m: m["source_report"].__setitem__("digest", "A" * 64),
            "invalid source report generated_at":
                lambda m: m["source_report"].__setitem__("generated_at", "yesterday"),
            "empty source report source":
                lambda m: m["source_report"].__setitem__("source", ""),
            "zero min_age_hours":
                lambda m: m["source_report"].__setitem__("min_age_hours", 0),
            "negative min_age_hours":
                lambda m: m["source_report"].__setitem__("min_age_hours", -24),
            "boolean min_age_hours":
                lambda m: m["source_report"].__setitem__("min_age_hours", True),
            "string min_age_hours":
                lambda m: m["source_report"].__setitem__("min_age_hours", "24"),
            "NaN min_age_hours":
                lambda m: m["source_report"].__setitem__("min_age_hours", float("nan")),
            "infinity min_age_hours":
                lambda m: m["source_report"].__setitem__("min_age_hours", float("inf")),
        }
        for label, mutate in cases.items():
            with self.subTest(label=label):
                self.assert_rejected(label, self.resealed(mutate))

    def test_32_integrity_structure_and_digest_format_are_enforced(self):
        manifest = self.valid_manifest()
        manifest["integrity"]["digest"] = "not-a-digest"
        self.assert_rejected("invalid digest format", manifest)

        manifest = self.resealed(lambda m: m["integrity"].__setitem__("algorithm", "md5"))
        self.assert_rejected("wrong hash algorithm", manifest)

        manifest = self.resealed(
            lambda m: m["integrity"].__setitem__("canonicalization", "whatever"))
        self.assert_rejected("wrong canonicalization", manifest)

        manifest = self.resealed(lambda m: m["integrity"].__setitem__("extra", True))
        self.assert_rejected("unexpected integrity field", manifest)

    def test_33_tampering_without_resealing_is_detected(self):
        manifest = self.valid_manifest()
        manifest["approved"][0]["public_id"] = "kandid/dev/tampered"
        problems = self.assert_rejected("tampered approved record", manifest)
        self.assertTrue(any("digest mismatch" in p for p in problems), problems)

        manifest = self.valid_manifest()
        manifest["counts"]["approved"] = 99
        problems = self.assert_rejected("tampered counts", manifest)
        self.assertTrue(any("digest mismatch" in p for p in problems), problems)

        # Removing the whole integrity block cannot be re-sealed away.
        manifest = self.valid_manifest()
        manifest.pop("integrity")
        problems = self.assert_rejected("missing integrity", manifest)
        self.assertTrue(any("missing integrity digest" in p for p in problems), problems)

    def test_34_cli_rejects_semantically_invalid_manifest_with_exit_five(self):
        path = self.write_manifest("semantic.json", self.resealed(lambda m: m.pop("counts")))
        err = io.StringIO()
        with patch("sys.stderr", err):
            code = RV.main(["validate", path])
        self.assertEqual(code, 5)
        self.assertIn("counts", err.getvalue())

        path = self.write_manifest(
            "semantic_counts.json",
            self.resealed(lambda m: m["counts"].__setitem__("approved", 5)))
        err = io.StringIO()
        with patch("sys.stderr", err):
            code = RV.main(["validate", path])
        self.assertEqual(code, 5)
        self.assertIn("does not match", err.getvalue())

        path = self.write_manifest("valid.json", self.valid_manifest())
        self.assertEqual(RV.main(["validate", path]), 0)

    def test_35_exporter_output_passes_strict_validation(self):
        self.add_asset("ma_exp", "kandid/dev/exp", "u_exp", "cid-exp", "pubatt_exp")
        code, out, err = self.cli([
            "decide", "ma_exp", "--decision", "approved_for_future_cleanup", "--reviewer", "alice",
        ])
        self.assertEqual(code, 0, out + err)
        path = os.path.join(self._tmpdir, "strict_export.json")
        code, out, err = self.cli(["export", "--reviewer", "alice", "--out", path])
        self.assertEqual(code, 0, out + err)
        with open(path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
        self.assertEqual(RV.validate_manifest(manifest), [])
        self.assertEqual(RV.main(["validate", path]), 0)

    def test_36_rejected_stale_candidate_stays_exportable(self):
        # A rejection of an eligible asset keeps the reporter's classification.
        # That record must remain valid (it is not a deletion candidate).
        self.add_asset("ma_rej", "kandid/dev/rej", "u_rej", "cid-rej", "pubatt_rej")
        code, out, err = self.cli([
            "decide", "ma_rej", "--decision", "rejected", "--reviewer", "alice",
        ])
        self.assertEqual(code, 0, out + err)
        path = os.path.join(self._tmpdir, "rejected.json")
        code, out, err = self.cli(["export", "--reviewer", "alice", "--out", path])
        self.assertEqual(code, 0, out + err)
        with open(path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
        self.assertEqual([r["ledger_id"] for r in manifest["rejected"]], ["ma_rej"])
        self.assertEqual(manifest["approved"], [])
        self.assertEqual(manifest["rejected"][0]["classification"], "stale_candidate")
        self.assertEqual(RV.validate_manifest(manifest), [])

    def test_37_investigation_of_legacy_asset_without_client_post_id_exports(self):
        # client_post_id is nullable in the ledger schema; such an asset is
        # classified ambiguous and can only be marked for investigation.
        self.add_asset("ma_legacy", "kandid/dev/legacy", "u_leg", None, "pubatt_legacy")
        code, out, err = self.cli([
            "decide", "ma_legacy", "--decision", "needs_investigation", "--reviewer", "alice",
        ])
        self.assertEqual(code, 0, out + err)
        path = os.path.join(self._tmpdir, "legacy.json")
        code, out, err = self.cli(["export", "--reviewer", "alice", "--out", path])
        self.assertEqual(code, 0, out + err)
        with open(path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
        self.assertEqual(manifest["needs_investigation"][0]["client_post_id"], "")
        self.assertEqual(RV.validate_manifest(manifest), [])


PREFLIGHT_NOW = datetime(2026, 11, 16, 12, 0, 0)


class GPreflight(ReviewBase):
    """Phase 3B: database-bound, read-only preflight on disposable SQLite."""

    def record_for(self, ledger_id, report=None, **overrides):
        report = report or RV.fresh_report(db_file=server.DB_FILE, now=PREFLIGHT_NOW)
        asset = next(a for a in report["assets"] if a["ledger_id"] == ledger_id)
        record = {
            "ledger_id": asset["ledger_id"],
            "public_id": asset.get("public_id") or "",
            "resource_type": asset.get("resource_type") or "",
            "asset_type": asset.get("asset_type") or "",
            "publish_attempt_id": asset.get("publish_attempt_id") or "",
            "client_post_id": asset.get("client_post_id") or "",
            "post_id": asset.get("post_id") or "",
            "delivery_url": asset.get("delivery_url") or "",
            "created_at": asset.get("created_at") or "",
            "bytes": asset.get("bytes", 0),
            "classification": asset.get("classification"),
            "evidence": list(asset.get("evidence") or []),
            "decision": "approved_for_future_cleanup",
            "reviewer": "alice",
            "decided_at": RV._format_utc(PREFLIGHT_NOW),
        }
        record.update(overrides)
        return record

    def manifest(self, approved=None, rejected=None, investigation=None, created_at=None,
                 reviewer="alice"):
        approved = list(approved or [])
        rejected = list(rejected or [])
        investigation = list(investigation or [])
        manifest = {
            "manifest_format_version": 1,
            "approval_scope": RV.APPROVAL_SCOPE,
            "immediate_deletion_authorized": False,
            "deletion_performed": False,
            "notice": "Approval is not a digital signature or proof of identity.",
            "created_at": created_at or RV._format_utc(PREFLIGHT_NOW),
            "reviewer": reviewer,
            "source_report": {
                "digest": "a" * 64,
                "generated_at": RV._format_utc(PREFLIGHT_NOW),
                "source": "sqlite (read-only)",
                "min_age_hours": 24.0,
            },
            "counts": {
                "approved": len(approved),
                "rejected": len(rejected),
                "needs_investigation": len(investigation),
            },
            "approved": approved,
            "rejected": rejected,
            "needs_investigation": investigation,
            "integrity": {
                "algorithm": "sha256",
                "canonicalization": RV.MANIFEST_CANONICALIZATION,
            },
        }
        manifest["integrity"]["digest"] = RV.manifest_digest(manifest)
        return manifest

    def preflight(self, manifest, **kwargs):
        kwargs.setdefault("db_file", server.DB_FILE)
        kwargs.setdefault("now", PREFLIGHT_NOW)
        return RV.run_preflight(manifest, **kwargs)

    def assert_refused(self, manifest, exit_code=4, contains=None, **kwargs):
        with self.assertRaises(RV.ReviewError) as caught:
            self.preflight(manifest, **kwargs)
        exc = caught.exception
        self.assertEqual(exc.exit_code, exit_code, str(exc))
        if contains:
            self.assertIn(contains, str(exc))
        return exc

    def test_40_valid_manifest_passes_with_receipt(self):
        self.add_asset("ma_pf1", "kandid/dev/pf1", "u_pf", "cid-pf", "pubatt_pf1")
        self.add_asset("ma_pf2", "kandid/dev/pf2", "u_pf", "cid-pf", "pubatt_pf2")
        manifest = self.manifest([self.record_for("ma_pf1"), self.record_for("ma_pf2")])
        receipt = self.preflight(manifest)
        self.assertEqual(RV.validate_receipt(receipt, now=PREFLIGHT_NOW), [])
        self.assertEqual(receipt["receipt_format_version"], RV.RECEIPT_FORMAT_VERSION)
        self.assertEqual(receipt["approved_count"], 2)
        self.assertEqual([v["ledger_id"] for v in receipt["verified"]], ["ma_pf1", "ma_pf2"])
        self.assertEqual(receipt["manifest"]["digest"], manifest["integrity"]["digest"])
        self.assertEqual(receipt["database"]["backend"], "sqlite")
        self.assertTrue(receipt["snapshot"]["read_only"])
        self.assertTrue(receipt["snapshot"]["statements_share_snapshot"])
        self.assertFalse(receipt["deletion_authorized"])
        self.assertFalse(receipt["deletion_performed"])
        self.assertEqual(receipt["approval_scope"], "future_cleanup_review_only")
        self.assertIn("cannot eliminate", receipt["race_warning"])
        self.assertEqual(receipt["policy"]["max_approval_age_hours"], 24.0)
        self.assertEqual(receipt["policy"]["min_age_hours"], 24.0)
        verified = receipt["verified"][0]
        self.assertEqual(verified["eligibility"], "eligible_at_preflight")
        self.assertEqual(verified["classification"], "stale_candidate")
        self.assertTrue(verified["evidence"])
        self.assertGreaterEqual(verified["age_hours"], 24.0)

    def test_41_invalid_manifest_is_refused_before_any_database_access(self):
        self.add_asset("ma_pf_bad", "kandid/dev/pfb", "u_pfb", "cid-pfb", "pubatt_pfb")
        manifest = self.manifest([self.record_for("ma_pf_bad")])
        manifest["counts"]["approved"] = 9
        manifest["integrity"]["digest"] = RV.manifest_digest(manifest)
        with patch("sqlite3.connect", side_effect=AssertionError("database was opened")):
            self.assert_refused(manifest, exit_code=5, contains="counts")

        broken = self.manifest([])
        broken.pop("source_report")
        broken["integrity"]["digest"] = RV.manifest_digest(broken)
        with patch("sqlite3.connect", side_effect=AssertionError("database was opened")):
            self.assert_refused(broken, exit_code=5, contains="source_report")

    def test_42_identity_mismatches_are_refused(self):
        cases = {
            "public_id": "kandid/dev/other",
            "resource_type": "video",
            "publish_attempt_id": "pubatt_other",
            "client_post_id": "cid-other",
        }
        for field, value in cases.items():
            with self.subTest(field=field):
                self.add_asset("ma_pf_id", "kandid/dev/pfid", "u_pfid", "cid-pfid", "pubatt_pfid")
                manifest = self.manifest([self.record_for("ma_pf_id", **{field: value})])
                exc = self.assert_refused(manifest, exit_code=4)
                self.assertIn(field, str(exc))
                conn = server.get_db()
                try:
                    conn.execute("DELETE FROM media_assets WHERE id = 'ma_pf_id'")
                    conn.commit()
                finally:
                    conn.close()

    def test_43_missing_ledger_row_is_refused(self):
        self.add_asset("ma_pf_gone", "kandid/dev/pfgone", "u_pfg", "cid-pfg", "pubatt_pfg")
        manifest = self.manifest([self.record_for("ma_pf_gone")])
        conn = server.get_db()
        try:
            conn.execute("DELETE FROM media_assets WHERE id = 'ma_pf_gone'")
            conn.commit()
        finally:
            conn.close()
        self.assert_refused(manifest, exit_code=4, contains="no longer present in the ledger")

    def test_44_newly_referenced_asset_is_refused(self):
        self.add_asset("ma_pf_ref", "kandid/dev/pfref", "u_pfr", "cid-pfr", "pubatt_pfr")
        manifest = self.manifest([self.record_for("ma_pf_ref")])
        self.add_post("post_pf_ref", "u_pfr", "cid-somewhere",
                      main_img=asset_url("kandid/dev/pfref"))
        self.assert_refused(manifest, exit_code=4, contains="classified")

    def test_45_ambiguous_and_recent_assets_are_refused(self):
        self.add_asset("ma_pf_amb", "kandid/dev/pfamb", "u_pfa", "cid-pfa", "pubatt_pfa",
                       post_id="post_that_does_not_exist")
        manifest = self.manifest([
            self.record_for("ma_pf_amb", classification="stale_candidate")])
        self.assert_refused(manifest, exit_code=4, contains="ambiguous")

        recent = RV._format_utc(PREFLIGHT_NOW - timedelta(hours=1))
        self.add_asset("ma_pf_recent", "kandid/dev/pfrecent", "u_pfr2", "cid-pfr2",
                       "pubatt_pfr2", created_at=recent)
        manifest = self.manifest([
            self.record_for("ma_pf_recent", classification="stale_candidate")])
        self.assert_refused(manifest, exit_code=4, contains="recent")

    def test_46_minimum_age_threshold_is_enforced(self):
        self.add_asset("ma_pf_age", "kandid/dev/pfage", "u_pfage", "cid-pfage", "pubatt_pfage")
        manifest = self.manifest([self.record_for("ma_pf_age")])
        self.assert_refused(manifest, exit_code=4, contains="classified", min_age_hours=1000000)

    def test_47_expired_and_future_timestamps_are_refused(self):
        self.add_asset("ma_pf_fresh", "kandid/dev/pffresh", "u_pff", "cid-pff", "pubatt_pff")
        old = RV._format_utc(PREFLIGHT_NOW - timedelta(hours=30))
        future = RV._format_utc(PREFLIGHT_NOW + timedelta(hours=2))

        self.assert_refused(self.manifest([self.record_for("ma_pf_fresh")], created_at=old),
                            exit_code=4, contains="approval window")
        self.assert_refused(self.manifest([self.record_for("ma_pf_fresh")], created_at=future),
                            exit_code=4, contains="future-dated")
        self.assert_refused(self.manifest([self.record_for("ma_pf_fresh", decided_at=old)]),
                            exit_code=4, contains="approval is")
        self.assert_refused(self.manifest([self.record_for("ma_pf_fresh", decided_at=future)]),
                            exit_code=4, contains="future-dated")

        receipt = self.preflight(
            self.manifest([self.record_for("ma_pf_fresh", decided_at=old)], created_at=old),
            max_approval_age_hours=48.0)
        self.assertEqual(receipt["approved_count"], 1)
        self.assertEqual(receipt["policy"]["max_approval_age_hours"], 48.0)

    def test_48_out_of_range_approval_window_is_refused(self):
        self.add_asset("ma_pf_win", "kandid/dev/pfwin", "u_pfw", "cid-pfw", "pubatt_pfw")
        manifest = self.manifest([self.record_for("ma_pf_win")])
        for value in (0.5, 73.0):
            with self.assertRaises(RV.ReviewError) as caught:
                self.preflight(manifest, max_approval_age_hours=value)
            self.assertEqual(caught.exception.exit_code, 6)

    def test_49_database_failures_fail_closed(self):
        self.add_asset("ma_pf_db", "kandid/dev/pfdb", "u_pfdb", "cid-pfdb", "pubatt_pfdb")
        manifest = self.manifest([self.record_for("ma_pf_db")])
        self.assert_refused(manifest, exit_code=2,
                            db_file=os.path.join(self._tmpdir, "absent.db"))

        bare = os.path.join(self._tmpdir, "bare.db")
        conn = sqlite3.connect(bare)
        conn.execute("CREATE TABLE users (id TEXT PRIMARY KEY)")
        conn.commit()
        conn.close()
        self.assert_refused(manifest, exit_code=3, db_file=bare)

        with patch.object(RV.R, "build_report", side_effect=RV.R.ReportError("reporter exploded", 2)):
            self.assert_refused(manifest, exit_code=2, contains="reporter exploded")

    def test_50_empty_approved_section_passes_with_zero_verified(self):
        receipt = self.preflight(self.manifest([]))
        self.assertEqual(receipt["approved_count"], 0)
        self.assertEqual(receipt["verified"], [])
        self.assertEqual(RV.validate_receipt(receipt, now=PREFLIGHT_NOW), [])

    def test_51_multiple_approved_assets_one_failure_refuses_all(self):
        self.add_asset("ma_pf_ok", "kandid/dev/pfok", "u_pfok", "cid-pfok", "pubatt_pfok")
        self.add_asset("ma_pf_drop", "kandid/dev/pfdrop", "u_pfdrop", "cid-pfdrop", "pubatt_pfdrop")
        manifest = self.manifest([self.record_for("ma_pf_ok"), self.record_for("ma_pf_drop")])
        conn = server.get_db()
        try:
            conn.execute("DELETE FROM media_assets WHERE id = 'ma_pf_drop'")
            conn.commit()
        finally:
            conn.close()
        exc = self.assert_refused(manifest, exit_code=4)
        self.assertIn("ma_pf_drop", str(exc))
        self.assertNotIn("ma_pf_ok", str(exc))

    def test_52_rejected_and_investigation_records_never_enter_verified(self):
        self.add_asset("ma_pf_app", "kandid/dev/pfapp", "u_pfap", "cid-pfap", "pubatt_pfap")
        self.add_asset("ma_pf_rej", "kandid/dev/pfrej", "u_pfrj", "cid-pfrj", "pubatt_pfrj")
        self.add_asset("ma_pf_inv", "kandid/dev/pfinv", "u_pfinv", "cid-pfinv", "pubatt_pfinv")
        manifest = self.manifest(
            approved=[self.record_for("ma_pf_app")],
            rejected=[self.record_for("ma_pf_rej", decision="rejected")],
            investigation=[self.record_for("ma_pf_inv", decision="needs_investigation")],
        )
        receipt = self.preflight(manifest)
        self.assertEqual([v["ledger_id"] for v in receipt["verified"]], ["ma_pf_app"])
        self.assertEqual(receipt["approved_count"], 1)

    def test_53_receipt_tampering_is_detected(self):
        self.add_asset("ma_pf_rc", "kandid/dev/pfrc", "u_pfrc", "cid-pfrc", "pubatt_pfrc")
        receipt = self.preflight(self.manifest([self.record_for("ma_pf_rc")]))
        self.assertEqual(RV.validate_receipt(receipt, now=PREFLIGHT_NOW), [])

        tampered = copy.deepcopy(receipt)
        tampered["verified"][0]["public_id"] = "kandid/dev/tampered"
        self.assertIn("digest mismatch", "; ".join(RV.validate_receipt(tampered, now=PREFLIGHT_NOW)))

        tampered = copy.deepcopy(receipt)
        tampered["deletion_authorized"] = True
        tampered["integrity"]["digest"] = RV.receipt_digest(tampered)
        self.assertTrue(any("deletion_authorized" in p for p in RV.validate_receipt(tampered, now=PREFLIGHT_NOW)))

        tampered = copy.deepcopy(receipt)
        tampered["approved_count"] = 5
        tampered["integrity"]["digest"] = RV.receipt_digest(tampered)
        self.assertTrue(any("approved_count" in p for p in RV.validate_receipt(tampered, now=PREFLIGHT_NOW)))

        tampered = copy.deepcopy(receipt)
        tampered["snapshot"]["statements_share_snapshot"] = False
        tampered["integrity"]["digest"] = RV.receipt_digest(tampered)
        self.assertTrue(any("snapshot" in p for p in RV.validate_receipt(tampered, now=PREFLIGHT_NOW)))

    def test_54_receipt_digest_is_deterministic(self):
        self.add_asset("ma_pf_det", "kandid/dev/pfdet", "u_pfdet", "cid-pfdet", "pubatt_pfdet")
        manifest = self.manifest([self.record_for("ma_pf_det")])
        first = self.preflight(manifest)
        second = self.preflight(manifest)
        self.assertEqual(first["integrity"]["digest"], second["integrity"]["digest"])
        self.assertEqual(RV.canonical_json(first), RV.canonical_json(second))

    def test_55_receipt_contains_no_secrets_or_paths(self):
        self.add_asset("ma_pf_sec", "kandid/dev/pfsec", "u_pfsec", "cid-pfsec", "pubatt_pfsec")
        receipt = self.preflight(self.manifest([self.record_for("ma_pf_sec")]))
        blob = json.dumps(receipt)
        for secret in (server.DB_FILE, self._tmpdir, "postgresql://", "password", "pgtest",
                       "DATABASE_URL"):
            self.assertNotIn(secret, blob)
        self.assertIn("database_identity", receipt["database"])

    def test_56_cli_preflight_writes_receipt_and_preserves_existing_on_failure(self):
        self.add_asset("ma_pf_cli", "kandid/dev/pfcli", "u_pfcli", "cid-pfcli", "pubatt_pfcli")
        manifest_path = os.path.join(self._tmpdir, "cli_manifest.json")
        receipt_path = os.path.join(self._tmpdir, "cli_receipt.json")
        # The CLI stamps the receipt with the real clock, so this test pins its
        # own clock to one captured instant instead of a hardcoded date: the
        # manifest is created 30s behind it and the receipt is validated 60s
        # ahead of it. That keeps the fixture internally consistent and inside
        # the recorded clock skew without relaxing the validator's own
        # future-dating and freshness checks.
        fixture_now = datetime.utcnow()
        fresh_stamp = RV._format_utc(fixture_now - timedelta(seconds=30))
        validate_at = fixture_now + timedelta(seconds=60)
        with open(manifest_path, "w", encoding="utf-8") as handle:
            json.dump(self.manifest(
                [self.record_for("ma_pf_cli", decided_at=fresh_stamp)],
                created_at=fresh_stamp), handle)

        code, out, err = self.cli(["preflight", manifest_path, "--receipt-out", receipt_path])
        self.assertEqual(code, 0, out + err)
        self.assertIn("deletion authorized: false", out)
        self.assertIn("cannot eliminate", out)
        with open(receipt_path, "r", encoding="utf-8") as handle:
            receipt = json.load(handle)
        self.assertEqual(RV.validate_receipt(receipt, now=validate_at), [])
        self.assertFalse(os.path.exists(receipt_path + ".tmp"))

        with open(receipt_path, "rb") as handle:
            preserved = handle.read()
        bad = self.manifest(
            [self.record_for("ma_pf_cli", public_id="kandid/dev/tampered",
                             decided_at=fresh_stamp)],
            created_at=fresh_stamp)
        with open(manifest_path, "w", encoding="utf-8") as handle:
            json.dump(bad, handle)
        code, out, err = self.cli(["preflight", manifest_path, "--receipt-out", receipt_path])
        self.assertEqual(code, 4, out + err)
        with open(receipt_path, "rb") as handle:
            self.assertEqual(handle.read(), preserved)
        self.assertFalse(os.path.exists(receipt_path + ".tmp"))

        missing = os.path.join(self._tmpdir, "never_written.json")
        code, out, err = self.cli(["preflight", manifest_path, "--receipt-out", missing])
        self.assertEqual(code, 4)
        self.assertFalse(os.path.exists(missing))

    def test_57_sqlite_database_is_unchanged_and_read_only(self):
        self.add_asset("ma_pf_ro", "kandid/dev/pfro", "u_pfro", "cid-pfro", "pubatt_pfro")
        manifest = self.manifest([self.record_for("ma_pf_ro")])
        before = hashlib.sha256(open(server.DB_FILE, "rb").read()).hexdigest()
        self.preflight(manifest)
        after = hashlib.sha256(open(server.DB_FILE, "rb").read()).hexdigest()
        self.assertEqual(before, after)

        conn, label, is_postgres = RV.open_reader(db_file=server.DB_FILE)
        try:
            self.assertFalse(is_postgres)
            RV._begin_read_snapshot(conn, is_postgres, label)
            with self.assertRaises(Exception):
                conn.execute(
                    "INSERT INTO media_assets (id, public_id, asset_type, resource_type, "
                    "delivery_url, user_id, publish_attempt_id) VALUES ('x','x','image','image','x','u','a')"
                )
            conn.rollback()
        finally:
            conn.close()


@unittest.skipUnless(os.environ.get("KANDID_TEST_POSTGRES_URL"),
                     "KANDID_TEST_POSTGRES_URL not set")
class HPreflightPostgres(unittest.TestCase):
    """Phase 3B preflight against disposable PostgreSQL on both drivers."""

    @classmethod
    def setUpClass(cls):
        import urllib.parse

        url = os.environ["KANDID_TEST_POSTGRES_URL"]
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        dbname = (parsed.path or "").lstrip("/")
        if host not in ("127.0.0.1", "localhost", "::1") and not host.startswith("/"):
            raise AssertionError("refusing non-loopback host %r" % host)
        if not dbname.endswith("_test"):
            raise AssertionError("database name must end with _test (got %r)" % dbname)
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
        self.uid = "pfpg_" + uuid.uuid4().hex[:10]
        self.ledger_id = "ma_pfpg_" + uuid.uuid4().hex[:8]
        self.public_id = "kandid/dev/pfpg_" + uuid.uuid4().hex[:8]
        self.attempt = "pubatt_pfpg_" + uuid.uuid4().hex[:8]
        self.client = "cidpfpg-" + uuid.uuid4().hex[:8]
        conn = server.get_db()
        try:
            conn.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt) "
                "VALUES (?, ?, ?, 'PG', 'h', 's')",
                (self.uid, self.uid + "@review.test", self.uid),
            )
            conn.execute(
                "INSERT INTO media_assets (id, public_id, asset_type, resource_type, delivery_url, "
                "format, bytes, user_id, client_post_id, publish_attempt_id, post_id, status, "
                "created_at, updated_at) VALUES (?, ?, 'image', 'image', ?, 'png', 42, ?, ?, ?, "
                "NULL, 'uploaded', ?, ?)",
                (self.ledger_id, self.public_id, asset_url(self.public_id), self.uid,
                 self.client, self.attempt, OLD, OLD),
            )
            conn.commit()
        finally:
            conn.close()

    def tearDown(self):
        conn = server.get_db()
        try:
            conn.execute("DELETE FROM media_assets WHERE user_id = ?", (self.uid,))
            conn.execute("DELETE FROM posts WHERE user_id = ?", (self.uid,))
            conn.commit()
        finally:
            conn.close()

    def record(self):
        report = RV.fresh_report(database_url=self._url, now=PREFLIGHT_NOW)
        asset = next(a for a in report["assets"] if a["ledger_id"] == self.ledger_id)
        return {
            "ledger_id": asset["ledger_id"], "public_id": asset["public_id"],
            "resource_type": asset["resource_type"], "asset_type": asset["asset_type"],
            "publish_attempt_id": asset["publish_attempt_id"],
            "client_post_id": asset["client_post_id"], "post_id": "",
            "delivery_url": asset["delivery_url"], "created_at": asset["created_at"],
            "bytes": asset.get("bytes", 0), "classification": asset["classification"],
            "evidence": list(asset["evidence"]), "decision": "approved_for_future_cleanup",
            "reviewer": "alice", "decided_at": RV._format_utc(PREFLIGHT_NOW),
        }

    def manifest(self, records):
        return GPreflight.manifest(self, records)

    def _write_post(self, url):
        conn = server.get_db()
        try:
            conn.execute(
                "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, "
                "caption, client_post_id) VALUES (?, ?, 'U', 'u', ?, '', 'c', ?)",
                ("pfpg_post_" + uuid.uuid4().hex[:8], self.uid, url, self.client),
            )
            conn.commit()
        finally:
            conn.close()

    def test_60_preflight_passes_on_both_drivers(self):
        for driver in ("psycopg2", "pg8000"):
            with self.subTest(driver=driver):
                receipt = RV.run_preflight(
                    self.manifest([self.record()]), database_url=self._url,
                    driver=driver, now=PREFLIGHT_NOW)
                self.assertEqual(RV.validate_receipt(receipt, now=PREFLIGHT_NOW), [])
                self.assertEqual(receipt["database"]["backend"], "postgres")
                self.assertIn(driver, receipt["database"]["driver"])
                self.assertEqual(receipt["snapshot"]["observed_transaction_isolation"],
                                 "repeatable read")
                self.assertEqual(receipt["snapshot"]["observed_transaction_read_only"], "on")
                self.assertEqual(receipt["approved_count"], 1)
                self.assertFalse(receipt["deletion_authorized"])

    def test_61_identity_mismatch_is_refused_on_postgres(self):
        record = self.record()
        record["public_id"] = "kandid/dev/pfpg-tampered"
        manifest = self.manifest([record])
        for driver in ("psycopg2", "pg8000"):
            with self.subTest(driver=driver), self.assertRaises(RV.ReviewError) as caught:
                RV.run_preflight(manifest, database_url=self._url, driver=driver,
                                 now=PREFLIGHT_NOW)
            self.assertEqual(caught.exception.exit_code, 4)
            self.assertIn("public_id", str(caught.exception))

    def test_62_newly_referenced_asset_is_refused(self):
        manifest = self.manifest([self.record()])
        self._write_post(asset_url(self.public_id))
        for driver in ("psycopg2", "pg8000"):
            with self.subTest(driver=driver), self.assertRaises(RV.ReviewError) as caught:
                RV.run_preflight(manifest, database_url=self._url, driver=driver,
                                 now=PREFLIGHT_NOW)
            self.assertEqual(caught.exception.exit_code, 4)

    def test_63_no_rows_or_schema_changes(self):
        def snapshot():
            conn = server.get_db()
            try:
                return sorted(tuple(str(v) for v in row) for row in
                              conn.execute("SELECT * FROM media_assets WHERE user_id = ?", (self.uid,)))
            finally:
                conn.close()

        before = snapshot()
        RV.run_preflight(self.manifest([self.record()]), database_url=self._url,
                         driver="psycopg2", now=PREFLIGHT_NOW)
        self.assertEqual(before, snapshot())

    def test_64_snapshot_consistency_under_concurrent_write(self):
        """All reads must observe one snapshot; a later commit must not leak in."""
        conn, label, is_postgres = RV.open_reader(database_url=self._url, driver="psycopg2")
        try:
            self.assertTrue(is_postgres)
            RV._begin_read_snapshot(conn, is_postgres, label)
            report = RV.R.build_report(conn, label, is_postgres, 24.0, PREFLIGHT_NOW)
            classification = next(a for a in report["assets"]
                                  if a["ledger_id"] == self.ledger_id)["classification"]
            self.assertEqual(classification, "stale_candidate")

            # A committed write from another connection must be invisible here.
            self._write_post(asset_url(self.public_id))
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM posts WHERE user_id = %s", (self.uid,))
            self.assertEqual(int(RV.R._scalar(cursor.fetchone())), 0)

            # The snapshot transaction must reject writes (no more queries after this).
            with self.assertRaises(Exception):
                conn.cursor().execute(
                    "INSERT INTO media_assets (id) VALUES ('ma_pfpg_forbidden')")

            # ...but a fresh connection sees it, so a fresh report is not stale.
            fresh_conn, fresh_label, fresh_pg = RV.open_reader(database_url=self._url,
                                                               driver="psycopg2")
            try:
                fresh = RV.R.build_report(fresh_conn, fresh_label, fresh_pg, 24.0, PREFLIGHT_NOW)
                self.assertNotEqual(
                    next(a for a in fresh["assets"]
                         if a["ledger_id"] == self.ledger_id)["classification"],
                    "stale_candidate")
            finally:
                fresh_conn.close()
            conn.rollback()
        finally:
            conn.close()

        record = self.record()
        record["classification"] = "stale_candidate"
        with self.assertRaises(RV.ReviewError) as caught:
            RV.run_preflight(self.manifest([record]), database_url=self._url,
                             driver="psycopg2", now=PREFLIGHT_NOW)
        self.assertEqual(caught.exception.exit_code, 4)

    def test_65_preflight_receipt_binds_to_manifest_on_both_drivers(self):
        fingerprints = []
        for driver in ("psycopg2", "pg8000"):
            with self.subTest(driver=driver):
                manifest = self.manifest([self.record()])
                receipt = RV.run_preflight(manifest, database_url=self._url,
                                           driver=driver, now=PREFLIGHT_NOW)
                self.assertEqual(RV.validate_receipt(receipt, now=PREFLIGHT_NOW), [])
                self.assertEqual(RV.receipt_binding_problems(manifest, receipt), [])
                self.assertRegex(receipt["database"]["database_identity"], r"^[0-9a-f]{32}$")
                self.assertIn("host:port/database", receipt["database"]["identity_basis"])
                fingerprints.append(receipt["database"]["database_identity"])
        self.assertEqual(fingerprints[0], fingerprints[1])


class IReceiptHardening(GPreflight):
    """Remediation of the independent receipt-trust audit findings."""

    def reseal(self, receipt):
        receipt["integrity"]["digest"] = RV.receipt_digest(receipt)
        return receipt

    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdout", out), patch("sys.stderr", err):
            code = RV.main(argv)
        return code, out.getvalue(), err.getvalue()

    def base_receipt(self, ledger_id="ma_hr"):
        self.add_asset(ledger_id, "kandid/dev/" + ledger_id, "u_" + ledger_id,
                       "cid-" + ledger_id, "pubatt_" + ledger_id)
        manifest = self.manifest([self.record_for(ledger_id)])
        return manifest, self.preflight(manifest)

    def test_70_forged_verified_records_are_rejected(self):
        _, receipt = self.base_receipt("ma_hr70")
        self.assertEqual(RV.validate_receipt(receipt, now=PREFLIGHT_NOW), [])

        forged = copy.deepcopy(receipt)
        forged["verified"][0]["classification"] = "referenced"
        self.assertIn("classification", "; ".join(
            RV.validate_receipt(self.reseal(forged), now=PREFLIGHT_NOW)))

        forged = copy.deepcopy(receipt)
        forged["verified"][0]["eligibility"] = "deleted"
        self.assertIn("eligibility", "; ".join(
            RV.validate_receipt(self.reseal(forged), now=PREFLIGHT_NOW)))

        duplicate = copy.deepcopy(receipt)
        duplicate["verified"].append(copy.deepcopy(receipt["verified"][0]))
        duplicate["approved_count"] = 2
        self.assertIn("duplicates", "; ".join(
            RV.validate_receipt(self.reseal(duplicate), now=PREFLIGHT_NOW)))

        duplicate_identity = copy.deepcopy(receipt)
        extra = copy.deepcopy(receipt["verified"][0])
        extra["ledger_id"] = "ma_hr70_other"
        duplicate_identity["verified"].append(extra)
        duplicate_identity["approved_count"] = 2
        self.assertIn("duplicates the identity", "; ".join(
            RV.validate_receipt(self.reseal(duplicate_identity), now=PREFLIGHT_NOW)))

        conflicting = copy.deepcopy(receipt)
        other_resource = copy.deepcopy(receipt["verified"][0])
        other_resource["ledger_id"] = "ma_hr70_video"
        other_resource["resource_type"] = "video"
        conflicting["verified"].append(other_resource)
        conflicting["approved_count"] = 2
        self.assertIn("conflicting resource_type", "; ".join(
            RV.validate_receipt(self.reseal(conflicting), now=PREFLIGHT_NOW)))

    def test_71_unknown_and_missing_receipt_fields_are_rejected(self):
        _, receipt = self.base_receipt("ma_hr71")
        mutations = (
            ("top-level field", lambda r: r.__setitem__("note2", "x"), "unknown field"),
            ("missing race warning", lambda r: r.pop("race_warning"), "race_warning"),
            ("verified field", lambda r: r["verified"][0].__setitem__("claimed_deleted", True),
             "unknown field"),
            ("policy field", lambda r: r["policy"].__setitem__("extra", 1), "unknown field"),
            ("integrity field", lambda r: r["integrity"].__setitem__("extra", 1), "unknown field"),
            ("database field", lambda r: r["database"].pop("identity_basis"), "identity_basis"),
            ("snapshot field", lambda r: r["snapshot"].pop("observed_query_only"),
             "observed_query_only"),
            ("manifest version", lambda r: r["manifest"].__setitem__("format_version", 2),
             "unsupported manifest.format_version"),
            ("receipt version", lambda r: r.__setitem__("receipt_format_version", 1),
             "unsupported receipt_format_version"),
        )
        for label, mutate, needle in mutations:
            with self.subTest(mutation=label):
                tampered = copy.deepcopy(receipt)
                mutate(tampered)
                problems = RV.validate_receipt(self.reseal(tampered), now=PREFLIGHT_NOW)
                self.assertIn(needle, "; ".join(problems), label)

    def test_72_receipt_freshness_is_enforced(self):
        _, receipt = self.base_receipt("ma_hr72")
        generated = RV._parse_utc(receipt["generated_at"])
        window = timedelta(hours=receipt["policy"]["max_approval_age_hours"])

        self.assertEqual(RV.validate_receipt(receipt, now=generated + window), [])
        self.assertIn("above the recorded", "; ".join(
            RV.validate_receipt(receipt, now=generated + window + timedelta(seconds=1))))
        self.assertEqual(RV.validate_receipt(receipt, now=generated - timedelta(seconds=300)), [])
        self.assertIn("future-dated", "; ".join(
            RV.validate_receipt(receipt, now=generated - timedelta(seconds=301))))
        self.assertIn("above the recorded", "; ".join(
            RV.validate_receipt(receipt, now=generated + window * 2)))

        broken = copy.deepcopy(receipt)
        broken["generated_at"] = "2026-13-01T00:00:00Z"
        self.assertIn("generated_at", "; ".join(
            RV.validate_receipt(self.reseal(broken), now=PREFLIGHT_NOW)))

        missing_policy = copy.deepcopy(receipt)
        missing_policy.pop("policy")
        self.assertIn("policy", "; ".join(
            RV.validate_receipt(self.reseal(missing_policy), now=PREFLIGHT_NOW)))

        wide = copy.deepcopy(receipt)
        wide["policy"]["max_approval_age_hours"] = 0.5
        self.assertIn("outside the supported range", "; ".join(
            RV.validate_receipt(self.reseal(wide), now=PREFLIGHT_NOW)))

        skewed = copy.deepcopy(receipt)
        skewed["policy"]["clock_skew_seconds"] = 100000
        self.assertIn("clock_skew_seconds", "; ".join(
            RV.validate_receipt(self.reseal(skewed), now=PREFLIGHT_NOW)))

        inconsistent = copy.deepcopy(receipt)
        inconsistent["reporter"]["min_age_hours"] = 12.0
        self.assertIn("reporter.min_age_hours", "; ".join(
            RV.validate_receipt(self.reseal(inconsistent), now=PREFLIGHT_NOW)))

    def test_73_receipt_is_bound_to_its_manifest(self):
        self.add_asset("ma_hr73", "kandid/dev/hr73", "u_hr73", "cid-hr73", "pubatt_hr73")
        manifest = self.manifest([self.record_for("ma_hr73")])
        receipt = self.preflight(manifest)
        self.assertEqual(RV.receipt_binding_problems(manifest, receipt), [])

        altered = copy.deepcopy(receipt)
        altered["verified"][0]["public_id"] = "kandid/dev/other"
        self.assertIn("public_id", "; ".join(
            RV.receipt_binding_problems(manifest, self.reseal(altered))))

        missing = copy.deepcopy(receipt)
        missing["verified"] = []
        missing["approved_count"] = 0
        self.assertIn("missing from the receipt", "; ".join(
            RV.receipt_binding_problems(manifest, self.reseal(missing))))

        extra = copy.deepcopy(receipt)
        extra_record = copy.deepcopy(receipt["verified"][0])
        extra_record["ledger_id"] = "ma_hr73_extra"
        extra_record["public_id"] = "kandid/dev/hr73extra"
        extra["verified"].append(extra_record)
        extra["approved_count"] = 2
        self.reseal(extra)
        self.assertEqual(RV.validate_receipt(extra, now=PREFLIGHT_NOW), [])
        self.assertIn("does not approve", "; ".join(
            RV.receipt_binding_problems(manifest, extra)))

        self.add_asset("ma_hr73b", "kandid/dev/hr73b", "u_hr73b", "cid-hr73b", "pubatt_hr73b")
        other_manifest = self.manifest([self.record_for("ma_hr73b")])
        problems = "; ".join(RV.receipt_binding_problems(other_manifest, receipt))
        self.assertIn("does not match the supplied manifest", problems)
        self.assertIn("missing from the receipt", problems)

        fresh_stamp = RV._format_utc(datetime.utcnow() - timedelta(seconds=30))
        real_manifest = self.manifest(
            [self.record_for("ma_hr73", decided_at=fresh_stamp)], created_at=fresh_stamp)
        real_receipt = RV.run_preflight(real_manifest, db_file=server.DB_FILE,
                                        now=datetime.utcnow())
        manifest_path = os.path.join(self._tmpdir, "verify_manifest.json")
        receipt_path = os.path.join(self._tmpdir, "verify_receipt.json")
        other_path = os.path.join(self._tmpdir, "verify_other.json")
        with open(manifest_path, "w", encoding="utf-8") as handle:
            json.dump(real_manifest, handle)
        with open(receipt_path, "w", encoding="utf-8") as handle:
            json.dump(real_receipt, handle)
        other = dict(real_manifest)
        other["reviewer"] = "bob"
        other["integrity"] = dict(real_manifest["integrity"])
        other["integrity"]["digest"] = RV.manifest_digest(other)
        with open(other_path, "w", encoding="utf-8") as handle:
            json.dump(other, handle)

        code, out, err = self.run_cli(["verify-receipt", manifest_path, receipt_path])
        self.assertEqual(code, 0, out + err)
        self.assertIn("not a deletion authorization", out)

        code, out, err = self.run_cli(["verify-receipt", other_path, receipt_path])
        self.assertEqual(code, 4, out + err)
        self.assertIn("does not match the supplied manifest", err)

        tampered = copy.deepcopy(real_receipt)
        tampered["verified"][0]["public_id"] = "kandid/dev/tampered"
        tampered_path = os.path.join(self._tmpdir, "verify_tampered.json")
        with open(tampered_path, "w", encoding="utf-8") as handle:
            json.dump(tampered, handle)
        code, out, err = self.run_cli(["verify-receipt", manifest_path, tampered_path])
        self.assertEqual(code, 5, out + err)
        self.assertIn("digest mismatch", err)

        expired = copy.deepcopy(real_receipt)
        expired_stamp = RV._format_utc(datetime.utcnow() - timedelta(hours=25))
        expired["generated_at"] = expired_stamp
        expired["verified"][0]["decided_at"] = expired_stamp
        self.reseal(expired)
        expired_path = os.path.join(self._tmpdir, "verify_expired.json")
        with open(expired_path, "w", encoding="utf-8") as handle:
            json.dump(expired, handle)
        code, out, err = self.run_cli(["verify-receipt", manifest_path, expired_path])
        self.assertEqual(code, 5, out + err)
        self.assertIn("above the recorded", err)

    def test_74_output_path_is_protected(self):
        self.add_asset("ma_hr74", "kandid/dev/hr74", "u_hr74", "cid-hr74", "pubatt_hr74")
        fresh_stamp = RV._format_utc(datetime.utcnow() - timedelta(seconds=30))
        manifest_path = os.path.join(self._tmpdir, "guard_manifest.json")
        receipt_path = os.path.join(self._tmpdir, "guard_receipt.json")
        manifest = self.manifest(
            [self.record_for("ma_hr74", decided_at=fresh_stamp)], created_at=fresh_stamp)
        with open(manifest_path, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle)

        for target in (manifest_path,
                       os.path.join(self._tmpdir, ".", "guard_manifest.json")):
            with self.subTest(target=target):
                code, out, err = self.run_cli(
                    ["preflight", manifest_path, "--receipt-out", target,
                     "--db-file", server.DB_FILE])
                self.assertEqual(code, 6, out + err)
                self.assertIn("must not be the manifest path", err)
                with open(manifest_path, "r", encoding="utf-8") as handle:
                    self.assertEqual(json.load(handle)["manifest_format_version"], 1)

        unrelated = os.path.join(self._tmpdir, "keep_me.txt")
        with open(unrelated, "w", encoding="utf-8") as handle:
            handle.write("DO NOT OVERWRITE")
        code, out, err = self.run_cli(
            ["preflight", manifest_path, "--receipt-out", unrelated, "--db-file", server.DB_FILE])
        self.assertEqual(code, 6, out + err)
        self.assertIn("refusing to overwrite", err)
        with open(unrelated, "r", encoding="utf-8") as handle:
            self.assertEqual(handle.read(), "DO NOT OVERWRITE")

        code, out, err = self.run_cli(
            ["preflight", manifest_path, "--receipt-out", unrelated, "--force",
             "--db-file", server.DB_FILE])
        self.assertEqual(code, 0, out + err)
        with open(unrelated, "r", encoding="utf-8") as handle:
            self.assertIn("receipt_format_version", json.load(handle))

        code, out, err = self.run_cli(
            ["preflight", manifest_path, "--receipt-out", receipt_path,
             "--db-file", server.DB_FILE])
        self.assertEqual(code, 0, out + err)
        self.assertTrue(os.path.exists(receipt_path))

        interrupted = os.path.join(self._tmpdir, "interrupted_receipt.json")
        with patch.object(RV.os, "replace", side_effect=OSError("simulated crash")):
            code, out, err = self.run_cli(
                ["preflight", manifest_path, "--receipt-out", interrupted,
                 "--db-file", server.DB_FILE])
        self.assertEqual(code, 2, out + err)
        self.assertIn("could not write", err)
        self.assertFalse(os.path.exists(interrupted))
        self.assertFalse(os.path.exists(interrupted + ".tmp"))

    def test_75_fingerprint_distinguishes_servers_and_documents_limits(self):
        report = {"assets": []}
        first = RV._preflight_fingerprint(
            report, True, "psycopg2", None,
            "postgresql://user:s3cr3tPass@db1.example/kandid_prod", "16.2")
        same = RV._preflight_fingerprint(
            report, True, "pg8000", None,
            "postgresql://other:hunter2Pass@db1.example:5432/kandid_prod", "16.2")
        other_host = RV._preflight_fingerprint(
            report, True, "psycopg2", None,
            "postgresql://user:s3cr3tPass@db2.example/kandid_prod", "16.2")
        other_port = RV._preflight_fingerprint(
            report, True, "psycopg2", None,
            "postgresql://user:s3cr3tPass@db1.example:6543/kandid_prod", "16.2")

        self.assertEqual(first["database_identity"], same["database_identity"])
        self.assertNotEqual(first["database_identity"], other_host["database_identity"])
        self.assertNotEqual(first["database_identity"], other_port["database_identity"])
        self.assertRegex(first["database_identity"], r"^[0-9a-f]{32}$")
        self.assertIn("host:port/database", first["identity_basis"])
        blob = json.dumps([first, same, other_host, other_port])
        for secret in ("db1.example", "db2.example", "s3cr3tPass", "hunter2Pass",
                       "kandid_prod", "6543", "postgresql://"):
            self.assertNotIn(secret, blob)

        here = RV._preflight_fingerprint(
            report, False, "sqlite (read-only)", os.path.join(self._tmpdir, "a.db"), None, "3.45")
        there = RV._preflight_fingerprint(
            report, False, "sqlite (read-only)", os.path.join(self._tmpdir, "b.db"), None, "3.45")
        self.assertNotEqual(here["database_identity"], there["database_identity"])
        self.assertIn("moving", here["identity_basis"])
        self.assertIn("path-dependent", here["note"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
