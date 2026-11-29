#!/usr/bin/env python3
"""
Media asset ledger coverage for POST /api/moments/capture.

What this verifies:
  1. A successful capture records the EXACT Cloudinary public_id of every
     uploaded asset (main, pip, ambient audio, motion video) against the
     capture's client_post_id and its own publish_attempt_id, then attaches
     them to the created post.
  2. A replay of the same client_post_id uploads nothing and records nothing.
  3. A capture that fails after uploading keeps its ledger rows (post_id NULL,
     status 'uploaded') because those rows commit on their own connection.
  4. Assets without a Cloudinary public_id (local /uploads fallback) are not
     recorded.
  5. A ledger database failure is explicit: the publish still succeeds, a
     loud log is emitted, and nothing claims the asset was tracked.
  6. PostgreSQL concurrency: only the winning attempt's assets are attached;
     a losing attempt's assets remain separately identifiable.

PostgreSQL coverage runs only when KANDID_TEST_POSTGRES_URL points at a
loopback database whose name ends in "_test"; it never touches anything else.

Run: python3 test_media_asset_ledger.py
"""

import base64
import itertools
import os
import struct
import threading
import time
import unittest
import uuid
import zlib
from unittest.mock import patch

import server
from test_pg8000_row_shape import BDriverParity  # noqa: E402
from test_publish_idempotency import (  # noqa: E402  (env configured there)
    GPostgresParity,
    MEDIA_PIP,
    PublishIdempotencyBase,
    TOKEN_A,
    TOKEN_B,
    _pg_request,
)


def _png_bytes(width=16, height=16):
    """A minimal, valid RGB PNG (inspect_image_binary validates the header)."""

    def chunk(tag, data):
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    raw = b"".join(b"\x00" + b"\x00\x10\x20" * width for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(_png_bytes()).decode("ascii")
AUDIO_DATA_URL = "data:audio/mp4;base64,QUFBQQ=="
MOTION_DATA_URL = "data:video/webm;base64,QUFBQQ=="


class FakeCloudinary:
    """Stand-in for upload_to_cloudinary that fills meta_out like the real one."""

    def __init__(self, with_public_id=True, sleep=0.0):
        self.with_public_id = with_public_id
        self.sleep = sleep
        self.calls = []
        self._lock = threading.Lock()
        self._seq = itertools.count(1)

    def __call__(self, data_str, resource_type="image", folder="kandid/moments", meta_out=None):
        with self._lock:
            n = next(self._seq)
        if self.sleep:
            # Widen the pre-INSERT upload window so overlapping attempts really
            # race the unique index instead of serialising behind an early replay.
            time.sleep(self.sleep)
        public_id = "kandid/dev/asset_%d_%s" % (n, uuid.uuid4().hex[:6])
        self.calls.append((public_id, resource_type, folder))
        if meta_out is not None and self.with_public_id:
            meta_out.update(
                {
                    "public_id": public_id,
                    "resource_type": resource_type,
                    "format": "png" if resource_type == "image" else "mp4",
                    "bytes": 42,
                    "asset_id": "asset_%d" % n,
                    "version": "1",
                }
            )
        return "https://res.cloudinary.com/demo/%s/upload/v1/%s" % (resource_type, public_id)


class LAssetLedgerSQLite(PublishIdempotencyBase):
    def setUp(self):
        self.uploads = FakeCloudinary()
        self._orig_failures = server.ASSET_LEDGER_FAILURES
        server.ASSET_LEDGER_FAILURES = 0
        self._patchers = [patch.object(server, "upload_to_cloudinary", side_effect=self.uploads)]
        for p in self._patchers:
            p.start()

    def tearDown(self):
        for p in reversed(self._patchers):
            p.stop()
        server.ASSET_LEDGER_FAILURES = self._orig_failures

    def _capture_media(self, token, client_post_id, **overrides):
        kwargs = dict(
            mainImg=PNG_DATA_URL,
            pipImg=PNG_DATA_URL,
            audioData=AUDIO_DATA_URL,
            motionData=MOTION_DATA_URL,
        )
        kwargs.update(overrides)
        return self._capture(token, client_post_id, **kwargs)

    def _assets(self, cid):
        return self._rows(
            "SELECT public_id, asset_type, resource_type, user_id, client_post_id, "
            "publish_attempt_id, post_id, status, delivery_url FROM media_assets "
            "WHERE client_post_id = ? ORDER BY public_id",
            (cid,),
        )

    # -- 1 ---------------------------------------------------------------
    def test_01_successful_capture_records_and_attaches_every_asset(self):
        cid = "cid-ledger-000001"
        status, body = self._capture_media(TOKEN_A, cid)
        self.assertEqual(status, 201, body)
        post_id = body["post"]["id"]

        rows = self._assets(cid)
        self.assertEqual(len(rows), 4, rows)
        self.assertEqual(len(self.uploads.calls), 4, self.uploads.calls)

        recorded_ids = {row["public_id"] for row in rows}
        uploaded_ids = {call[0] for call in self.uploads.calls}
        self.assertEqual(recorded_ids, uploaded_ids, "public_id must come from the upload response")

        types = {row["asset_type"] for row in rows}
        self.assertEqual(types, {"image", "audio", "video"}, types)

        for row in rows:
            self.assertEqual(row["user_id"], "u_pub_a")
            self.assertEqual(row["client_post_id"], cid)
            self.assertEqual(row["post_id"], post_id)
            self.assertEqual(row["status"], "attached")
            self.assertTrue(row["publish_attempt_id"].startswith("pubatt_"))
            # Never reconstructed from the URL.
            self.assertNotIn(".png", row["public_id"])
            self.assertNotIn("res.cloudinary.com", row["public_id"])

        attempts = {row["publish_attempt_id"] for row in rows}
        self.assertEqual(len(attempts), 1, "one HTTP publish attempt == one attempt id")

    # -- 2 ---------------------------------------------------------------
    def test_02_replay_uploads_nothing_and_records_nothing(self):
        cid = "cid-ledger-000002"
        status, body = self._capture_media(TOKEN_B, cid)
        self.assertEqual(status, 201, body)
        uploads_before = len(self.uploads.calls)
        rows_before = len(self._assets(cid))

        status2, body2 = self._capture_media(TOKEN_B, cid)
        self.assertEqual(status2, 200, body2)
        self.assertTrue(body2.get("duplicate") or body2.get("idempotent_replay"), body2)
        self.assertEqual(len(self.uploads.calls), uploads_before, "replay must not re-upload")
        self.assertEqual(len(self._assets(cid)), rows_before, "replay must not add asset rows")
        self.assertEqual(self._count("SELECT id FROM posts WHERE client_post_id = ?", (cid,)), 1)

    # -- 3 ---------------------------------------------------------------
    def test_03_failed_capture_keeps_ledger_rows(self):
        cid = "cid-ledger-000003"
        # XP is only granted while the day's quest is unfinished; reset it so the
        # injected failure really lands inside the capture transaction.
        conn = server.get_db()
        conn.execute("DELETE FROM quest_progress WHERE user_id = ?", ("u_pub_a",))
        conn.commit()
        conn.close()
        with patch.object(server, "award_xp", side_effect=RuntimeError("ledger rollback probe")):
            status, body = self._capture_media(TOKEN_A, cid)
        self.assertEqual(status, 500, body)
        self.assertEqual(self._count("SELECT id FROM posts WHERE client_post_id = ?", (cid,)), 0)

        rows = self._assets(cid)
        self.assertEqual(len(rows), 4, rows)
        for row in rows:
            self.assertIsNone(row["post_id"])
            self.assertEqual(row["status"], "uploaded")
        self.assertEqual(len({row["publish_attempt_id"] for row in rows}), 1)

    # -- 4 ---------------------------------------------------------------
    def test_04_local_fallback_assets_are_not_recorded(self):
        cid = "cid-ledger-000004"
        self._patchers[0].stop()
        with patch.object(server, "upload_to_cloudinary", return_value=None):
            status, body = self._capture_media(TOKEN_A, cid)
        try:
            self.assertEqual(status, 201, body)
            self.assertEqual(self._assets(cid), [], "no Cloudinary id -> nothing to track")
            post = self._rows("SELECT main_img, pip_img, audio_url, motion_url FROM posts "
                              "WHERE client_post_id = ?", (cid,))[0]
            for url in post:
                if url and str(url).startswith("/uploads/"):
                    try:
                        os.remove(os.path.join(server.STATIC_DIR, str(url).lstrip("/")))
                    except OSError:
                        pass
        finally:
            self._patchers[0] = patch.object(server, "upload_to_cloudinary", side_effect=self.uploads)
            self._patchers[0].start()

    # -- 5 ---------------------------------------------------------------
    def test_05_upload_without_public_id_is_not_fabricated(self):
        cid = "cid-ledger-000005"
        self._patchers[0].stop()
        blind = FakeCloudinary(with_public_id=False)
        with patch.object(server, "upload_to_cloudinary", side_effect=blind):
            status, body = self._capture_media(TOKEN_A, cid)
        try:
            self.assertEqual(status, 201, body)
            self.assertEqual(len(blind.calls), 4, blind.calls)
            self.assertEqual(self._assets(cid), [], "a URL alone must never be recorded as an id")
            self.assertEqual(server.ASSET_LEDGER_FAILURES, 0)
        finally:
            self._patchers[0] = patch.object(server, "upload_to_cloudinary", side_effect=self.uploads)
            self._patchers[0].start()


    # -- 6 ---------------------------------------------------------------
    def test_06_one_cloudinary_asset_has_one_ledger_row(self):
        """The unique index keeps a re-recorded public_id from duplicating."""
        ledger = server.AssetLedger("u_pub_a", "cid-ledger-000006", "pubatt_test_dup")
        meta = {"public_id": "kandid/dev/dup_asset", "resource_type": "image", "format": "png", "bytes": 10}
        self.assertTrue(ledger.record("main", meta, "https://res.cloudinary.com/demo/dup.png"))
        self.assertTrue(ledger.record("main", meta, "https://res.cloudinary.com/demo/dup.png"))
        rows = self._rows("SELECT public_id FROM media_assets WHERE public_id = ?", ("kandid/dev/dup_asset",))
        self.assertEqual(len(rows), 1, rows)


class MAssetLedgerPersistenceFailure(PublishIdempotencyBase):
    """The ledger table is unavailable: behaviour must be explicit, not silent."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        conn = server.get_db()
        cursor = conn.cursor()
        cursor.execute("DROP TABLE IF EXISTS media_assets")
        conn.commit()
        conn.close()

    def test_publish_succeeds_but_reports_the_untracked_asset(self):
        server.ASSET_LEDGER_FAILURES = 0
        uploads = FakeCloudinary()
        cid = "cid-ledger-fail-01"
        with patch.object(server, "upload_to_cloudinary", side_effect=uploads):
            status, body = self._capture(
                TOKEN_A,
                cid,
                mainImg=PNG_DATA_URL,
                pipImg=PNG_DATA_URL,
                audioData=AUDIO_DATA_URL,
                motionData=MOTION_DATA_URL,
            )
        self.assertEqual(status, 201, body)
        self.assertEqual(self._count("SELECT id FROM posts WHERE client_post_id = ?", (cid,)), 1)
        self.assertEqual(len(uploads.calls), 4)
        self.assertEqual(
            server.ASSET_LEDGER_FAILURES,
            5,
            "4 failed asset writes + the failed attach must be counted, not swallowed",
        )


@unittest.skipUnless(
    os.environ.get("KANDID_TEST_POSTGRES_URL"),
    "set KANDID_TEST_POSTGRES_URL to a disposable PostgreSQL database to run the PG ledger checks",
)
class NAssetLedgerPostgres(GPostgresParity):
    """Winner/loser asset attribution under real PostgreSQL concurrency."""

    def _asset_rows(self, cid):
        return self._sql(
            "SELECT public_id, publish_attempt_id, post_id, status, asset_type, user_id "
            "FROM media_assets WHERE client_post_id = ?",
            (cid,),
            fetch=True,
        )

    def _capture_media(self, token, cid):
        return _pg_request(
            "/api/moments/capture",
            token,
            {
                "caption": "pg ledger",
                "mainImg": PNG_DATA_URL,
                "pipImg": PNG_DATA_URL,
                "audioData": AUDIO_DATA_URL,
                "motionData": MOTION_DATA_URL,
                "client_post_id": cid,
            },
        )

    def test_10_single_attempt_records_and_attaches(self):
        uid, token = self._make_user("pgledger")
        cid = "pgledger-" + uuid.uuid4().hex[:12]
        uploads = FakeCloudinary()
        with patch.object(server, "upload_to_cloudinary", side_effect=uploads):
            status, body = self._capture_media(token, cid)
        self.assertEqual(status, 201, body)
        post_id = body["post"]["id"]

        rows = self._asset_rows(cid)
        self.assertEqual(len(rows), 4, rows)
        self.assertEqual({r["public_id"] for r in rows}, {c[0] for c in uploads.calls})
        for row in rows:
            self.assertEqual(row["post_id"], post_id)
            self.assertEqual(row["status"], "attached")
            self.assertEqual(row["user_id"], uid)
            self.assertTrue(str(row["publish_attempt_id"]).startswith("pubatt_"))
            self.assertIn(row["asset_type"], ("image", "audio", "video"))

    def test_11_replay_uploads_nothing(self):
        uid, token = self._make_user("pgledger")
        cid = "pgledger-" + uuid.uuid4().hex[:12]
        uploads = FakeCloudinary()
        with patch.object(server, "upload_to_cloudinary", side_effect=uploads):
            first_status, first_body = self._capture_media(token, cid)
            self.assertEqual(first_status, 201, first_body)
            calls_after_first = len(uploads.calls)
            second_status, second_body = self._capture_media(token, cid)
        self.assertEqual(second_status, 200, second_body)
        self.assertEqual(len(uploads.calls), calls_after_first)
        self.assertEqual(len(self._asset_rows(cid)), 4)

    def test_13_ledger_persists_through_pg8000(self):
        """The ledger SQL must work on the pg8000 fallback, not only psycopg2."""
        helper = BDriverParity("test_10_pg8000_is_really_active_and_returns_tuples")
        public_id = "kandid/dev/pg8_" + uuid.uuid4().hex[:8]
        with helper.driver_mode("pg8000"):
            ledger = server.AssetLedger("u_pg8_ledger", "cid-pg8-ledger", "pubatt_pg8")
            ok = ledger.record(
                "main",
                {"public_id": public_id, "resource_type": "image", "format": "png", "bytes": 7},
                "https://res.cloudinary.com/demo/%s.png" % public_id,
            )
            attached = ledger.attach("post_pg8_probe")
        self.assertTrue(ok, "pg8000 must persist the ledger row")
        self.assertTrue(attached)
        rows = self._sql(
            "SELECT public_id, status, post_id, publish_attempt_id FROM media_assets "
            "WHERE public_id = ?",
            (public_id,),
            fetch=True,
        )
        self.assertEqual(len(rows), 1, rows)
        row = rows[0]
        self.assertEqual(row["status"], "attached")
        self.assertEqual(row["post_id"], "post_pg8_probe")
        self.assertEqual(row["publish_attempt_id"], "pubatt_pg8")
        self._sql("DELETE FROM media_assets WHERE public_id = ?", (public_id,))

    def test_12_concurrent_attempts_keep_winner_and_loser_distinguishable(self):
        self.assertIsNotNone(
            self._driver,
            "psycopg2 is required for the PostgreSQL capture endpoint",
        )
        uid, token = self._make_user("pgledger")
        cid = "pgledger-" + uuid.uuid4().hex[:12]
        uploads = FakeCloudinary(sleep=0.15)
        barrier = threading.Barrier(4)
        results = []
        errors = []
        lock = threading.Lock()

        def worker():
            try:
                barrier.wait(timeout=20)
                status, body = self._capture_media(token, cid)
                with lock:
                    results.append((status, body))
            except BaseException:
                import traceback as _tb

                with lock:
                    errors.append(_tb.format_exc())

        with patch.object(server, "upload_to_cloudinary", side_effect=uploads):
            threads = [threading.Thread(target=worker, daemon=True) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=90)

        self.assertEqual(errors, [], errors)
        self.assertEqual(len(results), 4, results)
        statuses = sorted(status for status, _ in results)
        self.assertEqual(statuses, [200, 200, 200, 201], statuses)

        self.assertEqual(
            self._scalar("SELECT COUNT(*) FROM posts WHERE user_id = ? AND client_post_id = ?", (uid, cid)),
            1,
        )

        rows = self._asset_rows(cid)
        self.assertEqual(len(rows), 16, "4 assets per attempt, 4 attempts")
        attempts = {r["publish_attempt_id"] for r in rows}
        self.assertEqual(len(attempts), 4, "each attempt must stay separately identifiable")
        attached = [r for r in rows if r["post_id"] is not None]
        unassociated = [r for r in rows if r["post_id"] is None]
        self.assertEqual(len(attached), 4, rows)
        self.assertEqual(len(unassociated), 12, rows)
        self.assertEqual({r["status"] for r in attached}, {"attached"})
        self.assertEqual({r["status"] for r in unassociated}, {"uploaded"})
        self.assertEqual(len({r["publish_attempt_id"] for r in attached}), 1, "only one attempt may win")
        winner_attempt = attached[0]["publish_attempt_id"]
        self.assertTrue(all(r["publish_attempt_id"] != winner_attempt for r in unassociated))


if __name__ == "__main__":
    unittest.main(verbosity=2)
