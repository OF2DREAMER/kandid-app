#!/usr/bin/env python3
"""Nearby geographic feed regression suite.

Covers the release-blocking invariants:
  * Nearby is geographic, never a circle-label filter.
  * Community posts cannot enter Nearby through any path (radius, expansion,
    same-city fallback, pagination, cursor continuation, forged cursors).
  * Precise coordinates never leave the server.
  * Radius expansion is bounded, deterministic and labelled.
  * Pagination has stable cursors with no duplicates or skipped rows.
  * The additive migration is idempotent and never invents coordinates.

Absolute coordinates are documented in the test names so the intent is
readable. Runs against the real HTTP handler with an isolated temporary SQLite
database; no production database, no network geocoder, no Cloudinary.
"""

import base64
import contextlib
import glob
import http.client
import importlib.util
import io
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

_TEST_ENV = {
    "ENVIRONMENT": "test",
    "DATABASE_URL": "",
    "BREVO_API_KEY": "",
    "RESEND_API_KEY": "",
    "RENDER": "",
    "RENDER_SERVICE_ID": "",
    "SESSION_SECRET": "nearby-geographic-test-secret-0123456789abcdef",
}
_ORIGINAL_ENV = {k: os.environ.get(k) for k in _TEST_ENV}
os.environ.update(_TEST_ENV)

import nearby_geo  # noqa: E402
import server  # noqa: E402

for _k in ("ENVIRONMENT", "BREVO_API_KEY", "RESEND_API_KEY"):
    os.environ.pop(_k, None)
os.environ.pop("KANDID_PUBLIC_INGRESS_MODE", None)

_ORIG_DB = server.DB_FILE
_ORIG_URL = server.DATABASE_URL

TOKEN_VIEWER = "tok_near_viewer"
TOKEN_AUTHOR = "tok_near_author"
TOKEN_OTHER = "tok_near_other"
TOKEN_BLOCKED = "tok_near_blocked"
TOKEN_BLOCKER = "tok_near_blocker"

UID_VIEWER = "u_near_viewer"
UID_AUTHOR = "u_near_author"
UID_OTHER = "u_near_other"
UID_BLOCKED = "u_near_blocked"
UID_BLOCKER = "u_near_blocker"

COMM_PUBLIC = "comm_near_public"
COMM_PRIVATE = "comm_near_private"

# Viewer sits in Bengaluru. Distances below are approximate great-circle km.
VIEWER_LAT = 12.9716
VIEWER_LON = 77.5946
HERE = (12.9720, 77.5950)          # ~0.06 km
NEARBY_3KM = (12.9980, 77.5946)    # ~2.9 km
NEARBY_10KM = (13.0616, 77.5946)   # ~10 km
FAR_100KM = (13.8716, 77.5946)     # ~100 km
DELHI = (28.6139, 77.2090)         # ~1740 km


def tearDownModule():
    os.environ.pop("KANDID_TRUSTED_PROXY_CIDRS", None)
    os.environ.pop("KANDID_PUBLIC_INGRESS_MODE", None)
    for key, value in _ORIGINAL_ENV.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    server.DB_FILE = _ORIG_DB
    server.DATABASE_URL = _ORIG_URL


class _FakeHandler:
    """Minimal stand-in for the handler's socket peer and headers."""

    def __init__(self, peer="203.0.113.9", headers=None):
        self.client_address = (peer, 1234)
        self.headers = headers or {}


def _ts(offset_seconds=0):
    base = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    return (base + timedelta(seconds=offset_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


NEARBY_ENDPOINT = "/api/nearby/feed"


def _nearby_body(lat=VIEWER_LAT, lon=VIEWER_LON, accuracy=20, cursor="", limit=None):
    body = {"lat": lat, "lon": lon, "accuracy": accuracy}
    if cursor:
        body["cursor"] = cursor
    if limit is not None:
        body["limit"] = limit
    return body


def _seed(
    conn,
    pid,
    coords=HERE,
    circle="campus",
    city="Bengaluru",
    campus="Central Campus",
    user_id=UID_AUTHOR,
    handle="near_author",
    primary_community_id="",
    context_community_id="",
    drop_id="",
    cluster_id="",
    is_private=0,
    moderation_status="active",
    created_at=None,
):
    if created_at is None:
        created_at = _ts(0)
    lat, lon = (coords if coords else (None, None))
    conn.execute(
        """
        INSERT OR REPLACE INTO posts (
            id, user_id, author_name, author_handle, avatar_letter, avatar_url,
            campus, main_img, pip_img, caption, circle, region, location_city,
            location_coords, location_lat, location_lon, is_private, moderation_status,
            primary_community_id, context_community_id, drop_id, cluster_id, created_at
        ) VALUES (
            ?, ?, 'Near Author', ?, 'N', '',
            ?, 'https://example.test/main.jpg', 'https://example.test/pip.jpg',
            'Moment', ?, 'all', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        )
        """,
        (
            pid,
            user_id,
            handle,
            campus,
            circle,
            city,
            nearby_geo.coords_to_text(lat, lon) if lat is not None else "",
            lat,
            lon,
            is_private,
            moderation_status,
            primary_community_id,
            context_community_id,
            drop_id,
            cluster_id,
            created_at,
        ),
    )


class NearbyGeoPolicyTest(unittest.TestCase):
    """Pure policy: validation, distance, tiers, labels, cursors."""

    def test_01_viewer_location_validation(self):
        self.assertIsNone(nearby_geo.parse_viewer_location("", "", None))
        self.assertIsNone(nearby_geo.parse_viewer_location(None, None, None))
        parsed = nearby_geo.parse_viewer_location(str(VIEWER_LAT), str(VIEWER_LON), "25")
        self.assertAlmostEqual(parsed["lat"], VIEWER_LAT)
        self.assertAlmostEqual(parsed["accuracy"], 25.0)
        for bad in (("91", "0"), ("0", "181"), ("-90.1", "0"), ("abc", "1"), ("1", "1", "99999"), ("1", "1", "-3")):
            with self.assertRaises(nearby_geo.InvalidLocation):
                nearby_geo.parse_viewer_location(*bad)

    def test_02_stored_coordinate_parsing_never_invents(self):
        self.assertIsNone(nearby_geo.coords_from_text(""))
        self.assertIsNone(nearby_geo.coords_from_text("not-a-coord"))
        self.assertIsNone(nearby_geo.coords_from_text("200,400"))
        self.assertIsNone(nearby_geo.coords_from_text('{"lat": 91, "lon": 0}'))
        self.assertEqual(nearby_geo.coords_from_text("12.9,77.6"), (12.9, 77.6))
        self.assertEqual(nearby_geo.coords_from_text('{"lat": 12.9, "lon": 77.6}'), (12.9, 77.6))

    def test_03_distance_matches_reference(self):
        here_to_3km = nearby_geo.haversine_km((VIEWER_LAT, VIEWER_LON), NEARBY_3KM)
        self.assertAlmostEqual(here_to_3km, 2.94, delta=0.1)
        here_to_delhi = nearby_geo.haversine_km((VIEWER_LAT, VIEWER_LON), DELHI)
        self.assertAlmostEqual(here_to_delhi, 1740, delta=30)
        self.assertEqual(nearby_geo.haversine_km(HERE, HERE), 0.0)
        self.assertIsNone(nearby_geo.haversine_km(None, HERE))

    def test_04_adaptive_tier_selection_is_bounded(self):
        self.assertEqual(nearby_geo.select_radius_tier([0.1] * 25, 20), (0, 1.0))
        self.assertEqual(nearby_geo.select_radius_tier([0.1] * 20, 20), (0, 1.0))
        self.assertEqual(nearby_geo.select_radius_tier([0.1] * 2 + [3.0] * 20, 20), (1, 5.0))
        self.assertEqual(nearby_geo.select_radius_tier([], 20), (2, 25.0))
        self.assertEqual(nearby_geo.select_radius_tier([60.0], 20), (2, 25.0))
        self.assertEqual(nearby_geo.NEARBY_MAX_RADIUS_KM, 25.0)

    def test_05_labels_are_coarse_never_coordinates(self):
        self.assertEqual(nearby_geo.distance_bucket(0.2), "Within 1 km")
        self.assertEqual(nearby_geo.distance_bucket(2.0), "1-5 km")
        self.assertEqual(nearby_geo.distance_bucket(9.0), "5-25 km")
        self.assertEqual(nearby_geo.distance_bucket(None), "Same city")
        label = nearby_geo.public_location_label("Bengaluru", nearby_geo.RADIUS_SCOPE, 0.2)
        self.assertIn("Bengaluru", label)
        self.assertIn("Within 1 km", label)
        self.assertNotIn("12.97", label)
        city_label = nearby_geo.public_location_label("Bengaluru", nearby_geo.CITY_SCOPE)
        self.assertIn("Same city", city_label)

    def test_06_city_label_normalisation(self):
        for raw, expected in (
            ("Near Quad \u00b7 Supaul", "Supaul"),
            ("Near Quad . Supaul", "Supaul"),
            ("Near Supaul", "Supaul"),
            ("Supaul, Bihar", "Supaul"),
            ("  bengaluru  ", "bengaluru"),
        ):
            self.assertEqual(nearby_geo.normalize_city_label(raw), expected)

    def test_07_cursor_is_versioned_and_tamper_evident(self):
        secret = "unit-cursor-secret-0123456789abcdef"
        cursor = nearby_geo.encode_nearby_cursor({
            "v": nearby_geo.NEARBY_ELIGIBILITY_VERSION,
            "m": nearby_geo.RADIUS_SCOPE,
            "t": 1,
            "d": 2.5,
            "ts": _ts(0),
            "id": "post_abc",
        }, secret=secret)
        self.assertTrue(cursor.startswith("enc2."))
        # Ciphertext never leaks JSON or float distance to clients.
        raw_blob = base64.urlsafe_b64decode(cursor[5:] + "=" * (-len(cursor[5:]) % 4))
        self.assertNotIn(b'"d"', raw_blob)
        self.assertNotIn(b'"ts"', raw_blob)
        self.assertNotIn(b"post_abc", raw_blob)
        self.assertFalse(raw_blob.lstrip().startswith(b"{"))

        decoded = nearby_geo.decode_nearby_cursor(cursor, secret=secret)
        self.assertEqual(decoded["t"], 1)
        self.assertEqual(decoded["d"], 2.5)
        self.assertIsNone(nearby_geo.decode_nearby_cursor(cursor, secret="wrong-secret"))
        # Plaintext unsigned JSON Base64 cursors are rejected.
        unsigned = base64.urlsafe_b64encode(
            json.dumps({"v": nearby_geo.NEARBY_ELIGIBILITY_VERSION, "m": "radius", "t": 0, "d": 0.0, "ts": _ts(0), "id": "post_abc"}).encode("utf-8")
        ).decode("ascii").rstrip("=")
        self.assertIsNone(nearby_geo.decode_nearby_cursor(unsigned, secret=secret))
        # Another eligibility version is not reinterpreted.
        self.assertIsNone(nearby_geo.decode_nearby_cursor(
            nearby_geo.encode_nearby_cursor({
                "v": "old-version", "m": "radius", "t": 0, "d": 0.0,
                "ts": _ts(0), "id": "post_abc",
            }, secret=secret),
            secret=secret,
        ))
        for bad in (
            "not-base64!!",
            "enc2.not-base64!!",
            cursor[:-4] + "AAAA",
            nearby_geo.encode_nearby_cursor({"v": nearby_geo.NEARBY_ELIGIBILITY_VERSION, "m": "radius", "t": 99, "d": 1.0, "ts": _ts(0), "id": "post_abc"}, secret=secret),
            nearby_geo.encode_nearby_cursor({"v": nearby_geo.NEARBY_ELIGIBILITY_VERSION, "m": "radius", "t": 0, "d": "far", "ts": _ts(0), "id": "post_abc"}, secret=secret),
            "x" * (nearby_geo.NEARBY_CURSOR_MAX_LEN + 1),
        ):
            self.assertIsNone(nearby_geo.decode_nearby_cursor(bad, secret=secret))

    def test_08_ordering_is_deterministic_on_ties(self):
        rows = [
            {"id": "p_b", "created_at": _ts(1), "_distance_km": 0.5},
            {"id": "p_a", "created_at": _ts(1), "_distance_km": 0.5},
            {"id": "p_c", "created_at": _ts(2), "_distance_km": 2.0},
            {"id": "p_d", "created_at": _ts(3), "_distance_km": 0.1},
        ]
        ordered = nearby_geo.sort_radius_rows(list(rows))
        self.assertEqual([r["id"] for r in ordered], ["p_d", "p_b", "p_a", "p_c"])

    def test_09_publish_coordinates_validation(self):
        self.assertIsNone(nearby_geo.parse_publish_coordinates(""))
        self.assertEqual(nearby_geo.parse_publish_coordinates("12.97,77.59", "15"), (12.97, 77.59, 15.0))
        for bad in (("999,999", None), ("abc", None), ("12.97,77.59", "99999"), ("12.97,77.59", "-1")):
            with self.assertRaises(nearby_geo.InvalidLocation):
                nearby_geo.parse_publish_coordinates(*bad)


class NearbyGeographicFeedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_nearby_geo_")
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "nearby_geo.db")
        server.init_db()
        # Same-city fallback requires a provably trusted proxy path. This suite
        # talks to the server over loopback, so loopback is that proxy here.
        os.environ["KANDID_TRUSTED_PROXY_CIDRS"] = "127.0.0.1/32"

        conn = server.get_db()
        try:
            future = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
            for uid, email, handle, name, campus, tok in (
                (UID_VIEWER, "viewer@near.test", "near_viewer", "Viewer", "North City University", TOKEN_VIEWER),
                (UID_AUTHOR, "author@near.test", "near_author", "Author", "North City University", TOKEN_AUTHOR),
                (UID_OTHER, "other@near.test", "near_other", "Other", "Other Place", TOKEN_OTHER),
                (UID_BLOCKED, "blocked@near.test", "near_blocked", "Blocked", "Other Place", TOKEN_BLOCKED),
                (UID_BLOCKER, "blocker@near.test", "near_blocker", "Blocker", "Other Place", TOKEN_BLOCKER),
            ):
                conn.execute(
                    "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, "
                    "role, email_verified, is_onboarded, account_status) "
                    "VALUES (?, ?, ?, ?, 'h', 's', ?, 'student', 1, 1, 'active')",
                    (uid, email, handle, name, campus),
                )
                conn.execute(
                    "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
                    ("sess_" + uid, uid, tok, future),
                )
            conn.execute(
                "INSERT INTO communities (id, name, type, city, description, creator_id, creator_handle, visibility, members_count, moderation_status) "
                "VALUES (?, 'Nearby Public Hub', 'Interest', 'Bengaluru', 'Public', ?, 'near_author', 'public', 2, 'active')",
                (COMM_PUBLIC, UID_AUTHOR),
            )
            conn.execute(
                "INSERT INTO communities (id, name, type, city, description, creator_id, creator_handle, visibility, members_count, moderation_status) "
                "VALUES (?, 'Nearby Private Vault', 'Interest', 'Bengaluru', 'Private', ?, 'near_author', 'private', 1, 'active')",
                (COMM_PRIVATE, UID_AUTHOR),
            )
            conn.execute(
                "INSERT INTO blocks (id, user_id, blocked_user_id) VALUES ('blk_n1', ?, ?)",
                (UID_VIEWER, UID_BLOCKED),
            )
            conn.execute(
                "INSERT INTO blocks (id, user_id, blocked_user_id) VALUES ('blk_n2', ?, ?)",
                (UID_BLOCKER, UID_VIEWER),
            )
            conn.commit()
        finally:
            conn.close()

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.KandidHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        finally:
            server.DB_FILE = _ORIG_DB
            server.DATABASE_URL = _ORIG_URL
            shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def setUp(self):
        # Each test starts with empty rate-limit buckets: every request in this
        # process comes from 127.0.0.1 and would otherwise share one client cap.
        server.rate_limiter.buckets.clear()
        conn = server.get_db()
        try:
            for table in ("collective_memory_moments", "collective_memories", "reactions", "moment_cluster_members", "moment_clusters", "posts"):
                conn.execute("DELETE FROM " + table)
            conn.commit()
        finally:
            conn.close()

    # -- helpers ---------------------------------------------------------
    def _request(self, path, token=None, city=None, method="GET", body=None, headers_extra=None):
        headers = dict(headers_extra or {})
        if token:
            headers["Authorization"] = "Bearer " + token
        if city:
            headers["CF-IPCity"] = city
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path), data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8")), dict(resp.headers)
        except urllib.error.HTTPError as err:
            try:
                raw = err.read().decode("utf-8")
                code = err.code
                hdrs = dict(err.headers)
            finally:
                err.close()
            try:
                return code, json.loads(raw), hdrs
            except Exception:
                return code, {"raw": raw}, hdrs

    def _nearby(self, token=None, city=None, lat=VIEWER_LAT, lon=VIEWER_LON, accuracy=20,
                cursor="", limit=None, body_extra=None):
        body = _nearby_body(lat, lon, accuracy, cursor, limit)
        if body_extra:
            body.update(body_extra)
        return self._request(NEARBY_ENDPOINT, token=token, city=city, method="POST", body=body)

    def _walk_nearby(self, token=TOKEN_VIEWER, city=None, limit=None, limit_pages=30):
        seen, pages, cursor = [], [], ""
        for _ in range(limit_pages):
            status, body, _headers = self._nearby(token=token, city=city, cursor=cursor, limit=limit)
            self.assertEqual(status, 200, body)
            pages.append(body)
            seen.extend(self._ids(body.get("feed", [])))
            cursor = body.get("next_cursor") or ""
            if not cursor or not body.get("has_more"):
                break
        return seen, pages

    def _ids(self, feed):
        return [p["id"] for p in feed]

    def _walk(self, path, token=TOKEN_VIEWER, city=None, limit_pages=30):
        seen, pages, cursor = [], [], ""
        for _ in range(limit_pages):
            url = path + ("&cursor=" + urllib.parse.quote(cursor) if cursor else "")
            status, body, _headers = self._request(url, token=token, city=city)
            self.assertEqual(status, 200, body)
            pages.append(body)
            seen.extend(self._ids(body.get("feed", [])))
            cursor = body.get("next_cursor") or ""
            if not cursor or not body.get("has_more"):
                break
        return seen, pages

    def _seed_conn(self, conn, *args, **kwargs):
        _seed(conn, *args, **kwargs)

    # -- geographic eligibility -----------------------------------------
    def test_10_close_normal_post_appears_with_distance_bucket(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_close", coords=HERE, created_at=_ts(1))
            _seed(conn, "p_3km", coords=NEARBY_3KM, created_at=_ts(2))
            conn.commit()
        finally:
            conn.close()

        status, body, headers = self._nearby(token=TOKEN_VIEWER)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._ids(body["feed"]), ["p_close", "p_3km"])
        by_id = {p["id"]: p for p in body["feed"]}
        self.assertEqual(by_id["p_close"]["location_scope"], "radius")
        self.assertEqual(by_id["p_close"]["distance_bucket"], "Within 1 km")
        self.assertEqual(by_id["p_3km"]["distance_bucket"], "1-5 km")
        self.assertEqual(body["nearby_scope"], "radius")
        self.assertEqual(body["eligibility_version"], nearby_geo.NEARBY_ELIGIBILITY_VERSION)
        self.assertEqual(headers.get("Cache-Control"), "private, no-store")
        # Privacy: no precise coordinate field or value may be serialised.
        raw = json.dumps(body)
        for key in ("location_coords", "location_lat", "location_lon", "location_accuracy"):
            self.assertNotIn(key, raw)
        self.assertNotIn("12.972", raw)
        self.assertNotIn("77.595", raw)

    def test_11_distant_post_is_excluded_even_when_circle_says_nearby(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_close", coords=HERE, created_at=_ts(1))
            _seed(conn, "p_delhi_nearby", coords=DELHI, circle="nearby", city="Delhi", created_at=_ts(2))
            _seed(conn, "p_far_nearby", coords=FAR_100KM, circle="nearby", created_at=_ts(3))
            conn.commit()
        finally:
            conn.close()

        status, body, _ = self._nearby(token=TOKEN_VIEWER, city="Bengaluru", limit=20)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._ids(body["feed"]), ["p_close"])

    def test_12_campus_label_is_never_proximity(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_campus_far", coords=FAR_100KM, circle="campus", campus="Central Campus", created_at=_ts(1))
            _seed(conn, "p_campus_delhi", coords=DELHI, circle="campus", campus="Central Campus", created_at=_ts(2))
            conn.commit()
        finally:
            conn.close()

        status, body, _ = self._nearby(token=TOKEN_VIEWER, limit=20)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["feed"], [])
        self.assertEqual(body["nearby_scope"], "radius")

    def test_13_community_posts_never_appear_through_primary_radius(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_ok", coords=HERE, created_at=_ts(1))
            _seed(conn, "p_comm_primary", coords=HERE, primary_community_id=COMM_PUBLIC, created_at=_ts(2))
            _seed(conn, "p_comm_context", coords=HERE, context_community_id=COMM_PUBLIC, created_at=_ts(3))
            _seed(conn, "p_comm_drop", coords=HERE, drop_id="drop_near", created_at=_ts(4))
            _seed(conn, "p_comm_circle", coords=HERE, circle=" Community ", created_at=_ts(5))
            _seed(conn, "p_comm_private", coords=HERE, primary_community_id=COMM_PRIVATE, created_at=_ts(6))
            conn.commit()
        finally:
            conn.close()

        status, body, _ = self._nearby(token=TOKEN_VIEWER, limit=50)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._ids(body["feed"]), ["p_ok"])

    def test_14_community_posts_never_appear_on_later_pages(self):
        conn = server.get_db()
        try:
            for idx in range(6):
                _seed(conn, "p_page_%02d" % idx, coords=HERE, created_at=_ts(idx * 10))
                _seed(conn, "p_page_comm_%02d" % idx, coords=HERE, primary_community_id=COMM_PUBLIC, created_at=_ts(idx * 10 + 1))
                _seed(conn, "p_page_ctx_%02d" % idx, coords=HERE, context_community_id=COMM_PUBLIC, created_at=_ts(idx * 10 + 2))
                _seed(conn, "p_page_drop_%02d" % idx, coords=HERE, drop_id="drop_%d" % idx, created_at=_ts(idx * 10 + 3))
            conn.commit()
        finally:
            conn.close()

        seen, pages = self._walk_nearby(limit=2, token=TOKEN_VIEWER)
        self.assertEqual(len(seen), 6)
        self.assertEqual(len(seen), len(set(seen)))
        self.assertTrue(all(i.startswith("p_page_") and "_comm_" not in i and "_ctx_" not in i and "_drop_" not in i for i in seen))
        self.assertGreater(len(pages), 1)

    def test_15_community_posts_never_appear_through_radius_expansion(self):
        conn = server.get_db()
        try:
            # Only community posts are close; the single eligible post is 10 km
            # away, forcing expansion from the 1 km tier to the 25 km tier.
            _seed(conn, "p_comm_close", coords=HERE, primary_community_id=COMM_PUBLIC, created_at=_ts(9))
            _seed(conn, "p_comm_close2", coords=HERE, circle=" Community ", created_at=_ts(8))
            _seed(conn, "p_ok_10km", coords=NEARBY_10KM, created_at=_ts(1))
            conn.commit()
        finally:
            conn.close()

        status, body, _ = self._nearby(token=TOKEN_VIEWER, limit=2)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._ids(body["feed"]), ["p_ok_10km"])
        self.assertGreaterEqual(body["radius_km"], 5.0)
        self.assertEqual(body["feed"][0]["distance_bucket"], "5-25 km")

    def test_16_community_posts_never_appear_through_same_city_fallback(self):
        conn = server.get_db()
        try:
            # No usable coordinates: only the city fallback could surface these.
            _seed(conn, "p_city_ok", coords=None, city="Bengaluru", created_at=_ts(2))
            _seed(conn, "p_city_comm", coords=None, city="Bengaluru", primary_community_id=COMM_PUBLIC, created_at=_ts(3))
            _seed(conn, "p_city_comm_ctx", coords=None, city="Bengaluru", context_community_id=COMM_PUBLIC, created_at=_ts(4))
            _seed(conn, "p_city_comm_circle", coords=None, city="Bengaluru", circle="community", created_at=_ts(5))
            conn.commit()
        finally:
            conn.close()

        status, body, _ = self._nearby(token=TOKEN_VIEWER, city="Bengaluru", limit=20)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._ids(body["feed"]), ["p_city_ok"])
        self.assertEqual(body["feed"][0]["location_scope"], "city")
        self.assertEqual(body["nearby_scope"], "city")

    def test_17_missing_coordinates_are_not_fabricated_into_proximity(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_no_coords", coords=None, city="Bengaluru", created_at=_ts(1))
            conn.commit()
        finally:
            conn.close()

        # With no verified viewer city the post cannot appear at all.
        status, body, _ = self._nearby(token=TOKEN_VIEWER, limit=20)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["feed"], [])

        # With a verified city it appears only as labelled same-city content.
        status, body, _ = self._nearby(token=TOKEN_VIEWER, city="Bengaluru", limit=20)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._ids(body["feed"]), ["p_no_coords"])
        post = body["feed"][0]
        self.assertEqual(post["location_scope"], "city")
        self.assertEqual(post["distance_bucket"], "Same city")
        self.assertIn("Same city", post["location_label"])
        self.assertNotIn("Within", post["location_label"])

    def test_18_city_fallback_requires_verified_city_not_client_input(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_no_coords", coords=None, city="Bengaluru", created_at=_ts(1))
            conn.commit()
        finally:
            conn.close()

        # A client-supplied city query parameter must not enable the fallback.
        status, body, _ = self._nearby(token=TOKEN_VIEWER, limit=20, body_extra={"city": "Bengaluru"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["feed"], [])

        # A different verified city also yields nothing (no cross-city leak).
        status, body, _ = self._nearby(token=TOKEN_VIEWER, city="Delhi", limit=20)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["feed"], [])

    def test_19_invalid_and_out_of_range_coordinates_are_rejected(self):
        for body in (
            {"lat": 91, "lon": 0},
            {"lat": 0, "lon": 181},
            {"lat": "abc", "lon": 77},
            {"lat": 12, "lon": 77, "accuracy": 99999},
        ):
            status, res, _ = self._request(NEARBY_ENDPOINT, token=TOKEN_VIEWER, method="POST", body=body)
            self.assertEqual(status, 400, (body, res))
            self.assertEqual(res.get("code"), "INVALID_LOCATION")

        # The same values in a URL are refused for transport reasons, before
        # any coordinate is parsed or echoed.
        status, res, _ = self._request("/api/feed?circle=nearby&lat=91&lon=0", token=TOKEN_VIEWER)
        self.assertEqual(status, 400, res)
        self.assertEqual(res.get("code"), "LOCATION_IN_BODY_REQUIRED")

    def test_20_no_location_returns_explicit_location_required(self):
        status, body, headers = self._request("/api/feed?circle=nearby", token=TOKEN_VIEWER)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["location_required"])
        self.assertEqual(body["nearby_scope"], "location_required")
        self.assertEqual(body["feed"], [])
        self.assertEqual(headers.get("Cache-Control"), "private, no-store")

    def test_21_geocoding_failure_does_not_break_the_feed(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_close", coords=HERE, created_at=_ts(1))
            _seed(conn, "p_no_coords", coords=None, city="Bengaluru", created_at=_ts(2))
            conn.commit()
        finally:
            conn.close()

        # No CF-IPCity header simulates an unavailable/blocked geocoder: the
        # radius results still work and the unlabelled post is simply omitted.
        status, body, _ = self._nearby(token=TOKEN_VIEWER, limit=20)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._ids(body["feed"]), ["p_close"])

    # -- pagination ------------------------------------------------------
    def test_22_pagination_has_no_duplicates_or_skipped_rows(self):
        conn = server.get_db()
        try:
            expected = []
            # Seven posts inside the 1 km tier, each ~0.055 km further out. The
            # whole run stays inside 0.93 km including the grid/accuracy bound,
            # so a limit=2 walk needs four pages and every page boundary falls
            # inside the frozen radius.
            for idx in range(7):
                pid = "p_walk_%02d" % idx
                _seed(conn, pid, coords=(VIEWER_LAT + idx * 0.0005, VIEWER_LON), created_at=_ts(idx))
                expected.append(pid)
            conn.commit()
        finally:
            conn.close()

        seen, pages = self._walk_nearby(limit=2, token=TOKEN_VIEWER)
        self.assertEqual(seen, expected)
        self.assertEqual(len(seen), len(set(seen)))
        self.assertGreater(len(pages), 1)
        self.assertEqual(pages[0]["radius_km"], 1.0)

    def test_23_tampered_cursor_cannot_bypass_eligibility(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_ok", coords=HERE, created_at=_ts(1))
            _seed(conn, "p_comm", coords=HERE, primary_community_id=COMM_PUBLIC, created_at=_ts(2))
            conn.commit()
        finally:
            conn.close()

        forged = [
            nearby_geo.encode_nearby_cursor({"v": nearby_geo.NEARBY_ELIGIBILITY_VERSION, "m": "radius", "t": 0, "d": 0.0, "ts": "", "id": "post_x"}),
            nearby_geo.encode_nearby_cursor({"v": "spoofed", "m": "radius", "t": 0, "d": 0.0, "ts": _ts(0), "id": "post_x"}),
            urllib.parse.quote("../../etc/passwd"),
            "A" * 400,
        ]
        for cursor in forged:
            status, body, _ = self._nearby(token=TOKEN_VIEWER, limit=20, cursor=cursor)
            self.assertEqual(status, 200, body)
            self.assertEqual(self._ids(body["feed"]), ["p_ok"])
            self.assertNotIn("p_comm", self._ids(body["feed"]))

    # -- privacy / visibility -------------------------------------------
    def test_24_visibility_blocking_and_moderation_are_unchanged(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_public", coords=HERE, created_at=_ts(1))
            _seed(conn, "p_own_private", coords=HERE, user_id=UID_VIEWER, is_private=1, created_at=_ts(2))
            _seed(conn, "p_other_private", coords=HERE, is_private=1, created_at=_ts(3))
            _seed(conn, "p_hidden", coords=HERE, moderation_status="hidden", created_at=_ts(4))
            _seed(conn, "p_removed", coords=HERE, moderation_status="removed", created_at=_ts(5))
            _seed(conn, "p_by_blocked", coords=HERE, user_id=UID_BLOCKED, handle="near_blocked", created_at=_ts(6))
            _seed(conn, "p_blocker", coords=HERE, user_id=UID_BLOCKER, handle="near_blocker", created_at=_ts(7))
            conn.commit()
        finally:
            conn.close()

        status, body, _ = self._nearby(token=TOKEN_VIEWER, limit=50)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._ids(body["feed"]), ["p_own_private", "p_public"])

        # Anonymous viewers get no viewer-specific private content. Blocking is
        # viewer-specific, so an anonymous request is not subject to it.
        status, body, _ = self._nearby(limit=50)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._ids(body["feed"]), ["p_blocker", "p_by_blocked", "p_public"])

    def test_25_for_you_is_unchanged(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_for_you_far", coords=DELHI, circle="foryou", city="Delhi", created_at=_ts(1))
            _seed(conn, "p_nearby", coords=HERE, circle="nearby", created_at=_ts(2))
            _seed(conn, "p_comm", coords=HERE, primary_community_id=COMM_PUBLIC, created_at=_ts(3))
            conn.commit()
        finally:
            conn.close()

        status, body, _ = self._request("/api/feed?circle=all", token=TOKEN_VIEWER)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._ids(body["feed"]), ["p_nearby", "p_for_you_far"])
        self.assertNotIn("p_comm", self._ids(body["feed"]))
        self.assertNotIn("nearby_scope", body)

    def test_26_location_scopes_are_isolated_between_viewers(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_bengaluru", coords=HERE, created_at=_ts(1))
            _seed(conn, "p_delhi", coords=DELHI, city="Delhi", created_at=_ts(2))
            conn.commit()
        finally:
            conn.close()

        s1, b1, _ = self._nearby(token=TOKEN_VIEWER)
        s2, b2, _ = self._nearby(lat=DELHI[0], lon=DELHI[1], token=TOKEN_VIEWER)
        self.assertEqual(s1, 200)
        self.assertEqual(s2, 200)
        self.assertEqual(self._ids(b1["feed"]), ["p_bengaluru"])
        self.assertEqual(self._ids(b2["feed"]), ["p_delhi"])
        self.assertNotIn("p_delhi", self._ids(b1["feed"]))
        self.assertNotIn("p_bengaluru", self._ids(b2["feed"]))

    # -- capture / migration --------------------------------------------
    def test_27_capture_persists_valid_coordinates_privately(self):
        payload = {
            "caption": "Nearby capture",
            "circle": "nearby",
            "mainImg": "data:image/png;base64,AAAA",
            "pipImg": "data:image/png;base64,BBBB",
            "locationCoords": "12.9720,77.5950",
            "locationAccuracy": 12,
        }
        with patch("server.save_base64_image", return_value="/uploads/near_test.png"):
            status, body, _ = self._request(
                "/api/moments/capture", method="POST", token=TOKEN_VIEWER, body=payload
            )
        self.assertEqual(status, 201, body)
        post_id = body["post"]["id"]

        conn = server.get_db()
        try:
            row = conn.execute(
                "SELECT location_lat, location_lon, location_accuracy, location_coords "
                "FROM posts WHERE id = ?", (post_id,)
            ).fetchone()
        finally:
            conn.close()
        self.assertAlmostEqual(row[0], 12.9720)
        self.assertAlmostEqual(row[1], 77.5950)
        self.assertAlmostEqual(row[2], 12.0)
        self.assertEqual(row[3], "12.972000,77.595000")

        status, feed, _ = self._nearby(token=TOKEN_VIEWER, limit=20)
        self.assertEqual(status, 200)
        self.assertIn(post_id, self._ids(feed["feed"]))

    def test_28_capture_rejects_invalid_coordinates_without_writing(self):
        payload = {
            "caption": "Bad coords",
            "circle": "nearby",
            "mainImg": "data:image/png;base64,AAAA",
            "pipImg": "data:image/png;base64,BBBB",
            "locationCoords": "999,999",
        }
        with patch("server.save_base64_image", return_value="/uploads/near_test.png"):
            status, body, _ = self._request(
                "/api/moments/capture", method="POST", token=TOKEN_VIEWER, body=payload
            )
        self.assertEqual(status, 400, body)
        conn = server.get_db()
        try:
            count = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)

    def test_31_viewer_fix_is_snapped_to_a_grid(self):
        a = nearby_geo.snap_viewer_location({"lat": 12.9716, "lon": 77.5946, "accuracy": 10})
        b = nearby_geo.snap_viewer_location({"lat": 12.9718, "lon": 77.5948, "accuracy": 10})
        c = nearby_geo.snap_viewer_location({"lat": 13.1000, "lon": 77.5946, "accuracy": 10})
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertIsNone(nearby_geo.snap_viewer_location(None))
        # Snapping coarsens the origin; it cannot move the viewer outside range.
        edge = nearby_geo.snap_viewer_location({"lat": 90.0, "lon": 180.0, "accuracy": 0})
        self.assertLessEqual(edge["lat"], 90.0)
        self.assertLessEqual(edge["lon"], 180.0)

    def test_32_rate_limit_keys_never_contain_location_or_raw_ip(self):
        class _Handler:
            headers = {"CF-Connecting-IP": "203.0.113.77", "X-Forwarded-For": "203.0.113.77"}
            client_address = ("203.0.113.77", 1234)

        keys = server._nearby_rate_limit_keys("u_near_viewer", _Handler())
        names = [k for k, _limit in keys]
        self.assertEqual(len(names), 3)
        self.assertIn("nearby:user:u_near_viewer", names)
        self.assertTrue(any(n.startswith("nearby:peer:") for n in names))
        for name in names:
            self.assertNotIn("203.0.113.77", name)
            self.assertNotIn(str(VIEWER_LAT), name)
            self.assertNotIn(str(VIEWER_LON), name)
            self.assertNotIn(".", name.split(":")[-1])
        # Different accounts share the client bucket but not the account bucket.
        other = [k for k, _ in server._nearby_rate_limit_keys("u_near_author", _Handler())]
        self.assertIn("nearby:user:u_near_author", other)
        self.assertEqual([n for n in names if n.startswith("nearby:ip:")], [n for n in other if n.startswith("nearby:ip:")])

    def test_33_repeated_requests_are_bounded_regardless_of_location(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_ok", coords=HERE, created_at=_ts(1))
            conn.commit()
        finally:
            conn.close()

        limited = None
        for i in range(server.NEARBY_RATE_LIMIT_PER_CLIENT + 5):
            # Every request uses a different grid cell, so changing location can
            # never reset the bound.
            lat = 12.0 + i * 0.05
            status, body, headers = self._nearby(lat=lat, token=TOKEN_VIEWER)
            if status == 429:
                limited = (body, headers)
                break
            self.assertEqual(status, 200, body)
        self.assertIsNotNone(limited, "repeated probing was never rate limited")
        body, headers = limited
        self.assertEqual(body.get("code"), "NEARBY_RATE_LIMITED")
        self.assertFalse(body.get("success"))
        self.assertEqual(headers.get("Retry-After"), str(server.NEARBY_RATE_WINDOW_SECONDS))
        self.assertEqual(headers.get("Cache-Control"), "private, no-store")
        raw = json.dumps(body)
        self.assertNotIn("feed", body)
        self.assertNotIn("nearby_scope", body)
        self.assertNotIn(str(VIEWER_LAT), raw)

    def test_34_identity_change_cannot_bypass_the_client_bound(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_ok", coords=HERE, created_at=_ts(1))
            conn.commit()
        finally:
            conn.close()

        # Exhaust the shared client bucket, alternating identities.
        tokens = [TOKEN_VIEWER, TOKEN_AUTHOR, TOKEN_OTHER, ""]
        limited = False
        for i in range(server.NEARBY_RATE_LIMIT_PER_CLIENT + 5):
            token = tokens[i % len(tokens)] or None
            status, body, _headers = self._nearby(lat=12.0 + i * 0.01, token=token)
            if status == 429:
                limited = True
                break
            self.assertEqual(status, 200, body)
        self.assertTrue(limited, "rotating identities bypassed the client bound")

    def test_35_nearby_queries_inside_one_cell_are_indistinguishable(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_a", coords=HERE, created_at=_ts(1))
            _seed(conn, "p_b", coords=NEARBY_3KM, created_at=_ts(2))
            conn.commit()
        finally:
            conn.close()

        bodies = []
        for lat, lon in ((12.9716, 77.5946), (12.9718, 77.5948), (12.9712, 77.5943)):
            status, body, _headers = self._nearby(lat=lat, lon=lon, token=TOKEN_VIEWER)
            self.assertEqual(status, 200, body)
            bodies.append(json.dumps(body, sort_keys=True))
        self.assertEqual(bodies[0], bodies[1])
        self.assertEqual(bodies[0], bodies[2])

    def test_36_responses_never_carry_raw_distance_or_coordinates(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_close_1", coords=HERE, created_at=_ts(1))
            _seed(conn, "p_close_2", coords=NEARBY_3KM, created_at=_ts(2))
            conn.commit()
        finally:
            conn.close()

        status, body, _ = self._nearby(token=TOKEN_VIEWER, city="Bengaluru", limit=1)
        self.assertEqual(status, 200, body)
        post = body["feed"][0]
        for key in ("distance_km", "_distance_km", "distance", "lat", "lon", "location_coords", "location_lat", "location_lon"):
            self.assertNotIn(key, post)
        raw = json.dumps(body)
        self.assertNotIn("12.972", raw)
        self.assertNotIn("77.595", raw)
        # Only a coarse bucket is exposed.
        self.assertIn(post["distance_bucket"], ("Within 1 km", "1-5 km", "5-25 km", "Same city"))
        # Next cursor is encrypted and never exposes distance for trilateration.
        nc = body.get("next_cursor") or ""
        self.assertTrue(nc.startswith("enc2."), nc)
        decoded_raw = base64.urlsafe_b64decode(nc[5:] + "=" * (-len(nc[5:]) % 4))
        self.assertNotIn(b'"d"', decoded_raw)
        self.assertNotIn(b'"ts"', decoded_raw)
        self.assertFalse(decoded_raw.lstrip().startswith(b"{"))
        self.assertIsNone(nearby_geo.decode_nearby_cursor(nc, secret="wrong-secret"))

    # -- transport: location never travels in a URL ----------------------
    def test_37_get_with_coordinates_is_refused(self):
        for url in (
            "/api/feed?circle=nearby&lat=%s&lon=%s&accuracy=20" % (VIEWER_LAT, VIEWER_LON),
            "/api/feed?circle=nearby&%%6cat=%s&%%6con=%s&accuracy=20" % (VIEWER_LAT, VIEWER_LON),
        ):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                status, body, headers = self._request(url, token=TOKEN_VIEWER)
            log_text = out.getvalue() + err.getvalue()
            # Even a refused coordinate URL (raw or percent-encoded) is redacted before logging.
            self.assertIn("[redacted]", log_text)
            self.assertNotIn(str(VIEWER_LAT), log_text)
            self.assertNotIn(str(VIEWER_LON), log_text)
            self.assertEqual(status, 400, body)
            self.assertEqual(body.get("code"), "LOCATION_IN_BODY_REQUIRED")
            self.assertEqual(headers.get("Cache-Control"), "private, no-store")
            raw = json.dumps(body)
            self.assertNotIn(str(VIEWER_LAT), raw)
            self.assertNotIn(str(VIEWER_LON), raw)
        # The endpoint this suite drives carries no coordinates at all.
        self.assertNotIn("lat=", NEARBY_ENDPOINT)
        self.assertNotIn("lon=", NEARBY_ENDPOINT)

    def test_38_post_body_is_not_logged(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_logged", coords=HERE, created_at=_ts(1))
            conn.commit()
        finally:
            conn.close()

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status, body, _headers = self._nearby(token=TOKEN_VIEWER, limit=5)
        self.assertEqual(status, 200, body)
        logs = out.getvalue() + err.getvalue()
        # The access log names the route, and never the coordinates.
        self.assertIn("/api/nearby/feed", logs)
        self.assertNotIn(str(VIEWER_LAT), logs)
        self.assertNotIn(str(VIEWER_LON), logs)
        self.assertNotIn("lat=", logs)
        self.assertNotIn("accuracy", logs)

    def test_39_get_without_location_still_says_location_required(self):
        status, body, headers = self._request("/api/feed?circle=nearby", token=TOKEN_VIEWER)
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("location_required"))
        self.assertEqual(body["nearby_scope"], nearby_geo.LOCATION_REQUIRED_SCOPE)
        self.assertEqual(body["feed"], [])
        self.assertEqual(headers.get("Cache-Control"), "private, no-store")

    # -- CF-IPCity is only trusted through a configured proxy ------------
    def _city_only_seed(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_city_only", coords=None, city="Bengaluru", created_at=_ts(1))
            conn.commit()
        finally:
            conn.close()

    def _without_trusted_proxy(self):
        previous = os.environ.pop("KANDID_TRUSTED_PROXY_CIDRS", None)
        return previous

    def test_40_spoofed_city_header_from_direct_client_is_ignored(self):
        self._city_only_seed()
        previous = self._without_trusted_proxy()
        try:
            status, body, _ = self._nearby(token=TOKEN_VIEWER, city="Bengaluru")
        finally:
            if previous is not None:
                os.environ["KANDID_TRUSTED_PROXY_CIDRS"] = previous
        self.assertEqual(status, 200, body)
        self.assertEqual(body["feed"], [])
        self.assertNotEqual(body.get("nearby_scope"), nearby_geo.CITY_SCOPE)

    def test_41_spoofed_forwarding_headers_do_not_grant_trust(self):
        self._city_only_seed()
        previous = self._without_trusted_proxy()
        try:
            status, body, _ = self._request(
                NEARBY_ENDPOINT,
                token=TOKEN_VIEWER,
                method="POST",
                body=_nearby_body(),
                headers_extra={"CF-IPCity": "Bengaluru", "CF-Connecting-IP": "1.2.3.4", "X-Forwarded-For": "5.6.7.8"},
            )
        finally:
            if previous is not None:
                os.environ["KANDID_TRUSTED_PROXY_CIDRS"] = previous
        self.assertEqual(status, 200, body)
        self.assertEqual(body["feed"], [])

    def test_42_trusted_proxy_path_enables_the_labelled_fallback(self):
        self._city_only_seed()
        status, body, _ = self._nearby(token=TOKEN_VIEWER, city="Bengaluru")
        self.assertEqual(status, 200, body)
        self.assertEqual(self._ids(body["feed"]), ["p_city_only"])
        self.assertEqual(body["feed"][0]["distance_bucket"], "Same city")
        self.assertIn("Same city", body["feed"][0]["location_label"])

    def test_43_malformed_proxy_allowlist_grants_no_trust(self):
        previous = os.environ.get("KANDID_TRUSTED_PROXY_CIDRS")
        os.environ["KANDID_TRUSTED_PROXY_CIDRS"] = "not-a-cidr, 300.1.2.3/8"
        try:
            self.assertFalse(server._request_came_through_trusted_proxy(_FakeHandler()))
        finally:
            if previous is None:
                os.environ.pop("KANDID_TRUSTED_PROXY_CIDRS", None)
            else:
                os.environ["KANDID_TRUSTED_PROXY_CIDRS"] = previous

    # -- grid displacement and conservative distance claims --------------
    def test_44_uncertainty_bound_covers_every_cell_corner(self):
        step = nearby_geo.NEARBY_VIEWER_GRID_DEG
        self.assertGreaterEqual(nearby_geo.NEARBY_VIEWER_GRID_MAX_DISPLACEMENT_KM, 0.3927)
        self.assertAlmostEqual(nearby_geo.viewer_uncertainty_km(0), nearby_geo.NEARBY_VIEWER_GRID_MAX_DISPLACEMENT_KM)
        self.assertAlmostEqual(nearby_geo.viewer_uncertainty_km(20), 0.42)
        for base_lat in (0.0, 12.9716, 45.0, 60.0, 78.0):
            centre_lat = round(base_lat / step) * step
            centre_lon = round(77.5946 / step) * step
            for dlat in (-step / 2.0, step / 2.0):
                for dlon in (-step / 2.0, step / 2.0):
                    actual = (centre_lat + dlat, centre_lon + dlon)
                    snapped = nearby_geo.snap_viewer_location(
                        {"lat": actual[0], "lon": actual[1], "accuracy": 0}
                    )
                    drift = nearby_geo.haversine_km((snapped["lat"], snapped["lon"]), actual)
                    self.assertLessEqual(drift, nearby_geo.NEARBY_VIEWER_GRID_MAX_DISPLACEMENT_KM + 1e-9)

    def test_45_tier_boundary_never_claims_unsupported_proximity(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_300m", coords=(12.9716 + 0.3 / 111.32, 77.5946), created_at=_ts(1))
            _seed(conn, "p_950m", coords=(12.9716 + 0.95 / 111.32, 77.5946), created_at=_ts(2))
            conn.commit()
        finally:
            conn.close()

        status, body, _ = self._nearby(token=TOKEN_VIEWER, limit=10)
        self.assertEqual(status, 200, body)
        buckets = dict((p["id"], p["distance_bucket"]) for p in body["feed"])
        self.assertEqual(buckets["p_300m"], "Within 1 km")
        # 950 m plus the grid bound exceeds 1 km, so a 1 km claim is not made.
        self.assertEqual(buckets["p_950m"], "1-5 km")

    def test_46_coarse_fix_uses_a_coarser_label_not_a_tighter_one(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_close", coords=(12.9716 + 0.3 / 111.32, 77.5946), created_at=_ts(1))
            conn.commit()
        finally:
            conn.close()

        status, body, _ = self._nearby(accuracy=4000, token=TOKEN_VIEWER, limit=10)
        self.assertEqual(status, 200, body)
        self.assertGreaterEqual(body["radius_km"], 5.0)
        post = body["feed"][0]
        # 0.3 km plus a 4.4 km bound is 4.7 km: a 1 km claim is unsupportable.
        self.assertEqual(post["distance_bucket"], "1-5 km")
        self.assertNotIn("Within 1 km", post["location_label"])

    def test_47_uncertainty_narrows_eligibility_instead_of_widening_it(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_247km", coords=(12.9716 + 24.7 / 111.32, 77.5946), created_at=_ts(1))
            conn.commit()
        finally:
            conn.close()

        # 24.7 km + 1.4 km uncertainty is beyond the 25 km tier: excluded.
        status, body, _ = self._nearby(accuracy=1000, token=TOKEN_VIEWER, limit=10)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["feed"], [])

        conn = server.get_db()
        try:
            _seed(conn, "p_22km", coords=(12.9716 + 22.0 / 111.32, 77.5946), created_at=_ts(2))
            conn.commit()
        finally:
            conn.close()
        status, body, _ = self._nearby(accuracy=1000, token=TOKEN_VIEWER, limit=10)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._ids(body["feed"]), ["p_22km"])
        self.assertEqual(body["feed"][0]["distance_bucket"], "5-25 km")

    # -- request context isolation (keep-alive handler reuse) -------------
    def test_48_nearby_context_is_cleared_after_an_early_return(self):
        handler = server.KandidHandler.__new__(server.KandidHandler)
        handler.path = "/api/nearby/feed"
        with patch.object(server.KandidHandler, "do_GET", return_value=None):
            result = handler._serve_nearby_feed_post({"lat": 1.0, "lon": 2.0})
        self.assertIsNone(result)
        self.assertIsNone(handler._nearby_location_body)
        self.assertEqual(handler.path, "/api/nearby/feed")

    def test_49_nearby_context_is_cleared_when_the_pipeline_raises(self):
        handler = server.KandidHandler.__new__(server.KandidHandler)
        handler.path = "/api/nearby/feed"
        with patch.object(server.KandidHandler, "do_GET", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                handler._serve_nearby_feed_post({"lat": 1.0, "lon": 2.0})
        self.assertIsNone(handler._nearby_location_body)
        self.assertEqual(handler.path, "/api/nearby/feed")

    def test_50_sequential_requests_share_no_nearby_state(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_ctx_a", coords=HERE, created_at=_ts(1))
            _seed(conn, "p_ctx_b1", coords=DELHI, city="Delhi", created_at=_ts(2))
            _seed(conn, "p_ctx_b2", coords=(DELHI[0] + 0.0005, DELHI[1]), city="Delhi", created_at=_ts(3))
            _seed(conn, "p_ctx_b3", coords=(DELHI[0] + 0.0010, DELHI[1]), city="Delhi", created_at=_ts(4))
            _seed(conn, "p_ctx_fy", coords=FAR_100KM, circle="foryou", created_at=_ts(5))
            conn.commit()
        finally:
            conn.close()

        created = []
        original_init = server.KandidHandler.__init__

        def counting_init(handler_self, *args, **kwargs):
            created.append(1)
            return original_init(handler_self, *args, **kwargs)

        server.KandidHandler.__init__ = counting_init
        http_conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        auth = {"Authorization": "Bearer " + TOKEN_VIEWER}

        def call(method, path, body=None):
            headers = {"Connection": "keep-alive"}
            headers.update(auth)
            data = None
            if body is not None:
                data = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            http_conn.request(method, path, body=data, headers=headers)
            resp = http_conn.getresponse()
            return resp.status, json.loads(resp.read().decode("utf-8"))

        try:
            # 1. A valid Nearby POST with limit=1.
            status, first = call("POST", "/api/nearby/feed", {
                "lat": VIEWER_LAT, "lon": VIEWER_LON, "accuracy": 20, "limit": 1,
            })
            self.assertEqual(status, 200, first)
            self.assertEqual(self._ids(first["feed"]), ["p_ctx_a"])

            # 2. An invalid Nearby POST returns early with 400.
            status, invalid = call("POST", "/api/nearby/feed", {"lat": 91, "lon": 0})
            self.assertEqual(status, 400, invalid)
            self.assertEqual(invalid.get("code"), "INVALID_LOCATION")

            # 3. A plain Nearby GET must not inherit the earlier body.
            status, plain_get = call("GET", "/api/feed?circle=nearby")
            self.assertEqual(status, 200, plain_get)
            self.assertTrue(plain_get.get("location_required"), plain_get)
            self.assertEqual(plain_get["feed"], [])

            # 4. A second POST at another place with no cursor and no limit.
            status, second_post = call("POST", "/api/nearby/feed", {
                "lat": DELHI[0], "lon": DELHI[1], "accuracy": 20,
            })
            self.assertEqual(status, 200, second_post)
            ids = self._ids(second_post["feed"])
            self.assertEqual(sorted(ids), ["p_ctx_b1", "p_ctx_b2", "p_ctx_b3"])
            self.assertNotIn("p_ctx_a", ids)
            # The first request's limit=1 must not carry over.
            self.assertGreater(len(ids), 1)

            # 5. For You is untouched by any of it.
            status, for_you = call("GET", "/api/feed?circle=foryou")
            self.assertEqual(status, 200, for_you)
            for_you_ids = self._ids(for_you["feed"])
            self.assertIn("p_ctx_fy", for_you_ids)
            # For You stays the plain feed: no nearby scope, no distance label.
            self.assertIsNone(for_you.get("nearby_scope"))
            self.assertIsNone(for_you.get("radius_km"))
        finally:
            http_conn.close()
            server.KandidHandler.__init__ = original_init

        # The server answers HTTP/1.0, so this client opens a fresh handler per
        # request; the count is recorded rather than asserted. Keep-alive reuse
        # safety is proved directly in test_51.
        self.assertGreaterEqual(len(created), 1)
        self._handler_instances = len(created)

    def test_51_one_handler_instance_never_sees_a_previous_nearby_body(self):
        handler = server.KandidHandler.__new__(server.KandidHandler)
        handler.path = "/api/feed?circle=nearby"
        seen = []

        def fake_get(handler_self):
            seen.append(dict(handler_self._nearby_location_body or {}))
            return None

        with patch.object(server.KandidHandler, "do_GET", new=fake_get):
            handler._serve_nearby_feed_post({"lat": 1.0, "lon": 2.0, "limit": 1, "cursor": "old"})
            self.assertIsNone(handler._nearby_location_body)
            handler._serve_nearby_feed_post({"lat": 3.0, "lon": 4.0, "accuracy": 9})
            self.assertIsNone(handler._nearby_location_body)

        self.assertEqual(seen, [
            {"lat": 1.0, "lon": 2.0, "limit": 1, "cursor": "old"},
            {"lat": 3.0, "lon": 4.0, "accuracy": 9},
        ])
        self.assertEqual(handler.path, "/api/feed?circle=nearby")

    def test_30_coarse_fix_never_advertises_tighter_proximity(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_here", coords=HERE, created_at=_ts(1))
            _seed(conn, "p_here2", coords=(12.9721, 77.5951), created_at=_ts(2))
            conn.commit()
        finally:
            conn.close()

        status, body, _ = self._nearby(accuracy=4000, token=TOKEN_VIEWER, limit=1)
        self.assertEqual(status, 200, body)
        # A 4 km-accurate fix cannot support a 1 km claim.
        self.assertGreaterEqual(body["radius_km"], 5.0)
        post = body["feed"][0]
        self.assertNotEqual(post["distance_bucket"], "Within 1 km")
        self.assertNotIn("Within 1 km", post["location_label"])

        # The same post with an accurate fix is truthfully labelled.
        status, body, _ = self._nearby(accuracy=15, token=TOKEN_VIEWER, limit=1)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["radius_km"], 1.0)
        self.assertEqual(body["feed"][0]["distance_bucket"], "Within 1 km")

    def test_29_migration_is_additive_idempotent_and_never_invents(self):
        conn = server.get_db()
        try:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(posts)").fetchall()]
            for column in ("location_lat", "location_lon", "location_accuracy"):
                self.assertIn(column, columns)
            indexes = [row[1] for row in conn.execute("PRAGMA index_list(posts)").fetchall()]
            self.assertIn("idx_posts_geo", indexes)

            # Existing rows with a stored pair are backfilled on the next init.
            _seed(conn, "p_backfill_ok", coords=None, created_at=_ts(1))
            _seed(conn, "p_backfill_bad", coords=None, created_at=_ts(2))
            conn.execute("UPDATE posts SET location_coords = '12.9720,77.5950' WHERE id = 'p_backfill_ok'")
            conn.execute("UPDATE posts SET location_coords = 'not-a-coordinate' WHERE id = 'p_backfill_bad'")
            conn.commit()
        finally:
            conn.close()

        server.init_db()  # idempotent: must not raise or duplicate anything

        conn = server.get_db()
        try:
            good = conn.execute("SELECT location_lat, location_lon FROM posts WHERE id = 'p_backfill_ok'").fetchone()
            bad = conn.execute("SELECT location_lat, location_lon, location_coords, location_geo_status FROM posts WHERE id = 'p_backfill_bad'").fetchone()
            total = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
            columns = [row[1] for row in conn.execute("PRAGMA table_info(posts)").fetchall()]
        finally:
            conn.close()
        self.assertAlmostEqual(good[0], 12.9720)
        self.assertAlmostEqual(good[1], 77.5950)
        self.assertIsNone(bad[0])
        self.assertIsNone(bad[1])
        self.assertEqual(bad[2], "not-a-coordinate")
        self.assertEqual(bad[3], "unparseable")
        self.assertEqual(total, 2)
        self.assertEqual(columns.count("location_lat"), 1)
        self.assertEqual(columns.count("location_geo_status"), 1)

    def test_29b_sqlite_bounded_backfill_prevents_malformed_starvation(self):
        conn = server.get_db()
        try:
            for idx in range(600):
                pid = f"sq_bad_{idx:04d}"
                _seed(conn, pid, coords=None, created_at=_ts(idx % 60))
                conn.execute("UPDATE posts SET location_coords = 'not-a-coord' WHERE id = ?", (pid,))
            for idx in range(60):
                pid = f"sq_ok_{idx:04d}"
                _seed(conn, pid, coords=None, created_at=_ts(idx % 60))
                conn.execute("UPDATE posts SET location_coords = '12.972000,77.595000' WHERE id = ?", (pid,))
            conn.commit()
        finally:
            conn.close()

        # Pass 1 handles the first 500 early malformed rows and marks them unparseable without inventing coords.
        server.init_db()
        conn = server.get_db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts WHERE location_geo_status = 'unparseable'").fetchone()[0], 500)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts WHERE id LIKE 'sq_ok_%' AND location_lat IS NOT NULL").fetchone()[0], 0)
        finally:
            conn.close()

        # Pass 2 skips the first 500 unparseable rows, processes remaining 100 invalid + all 60 valid rows.
        server.init_db()
        conn = server.get_db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts WHERE location_geo_status = 'unparseable'").fetchone()[0], 600)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts WHERE id LIKE 'sq_ok_%' AND location_lat IS NOT NULL AND location_lon IS NOT NULL").fetchone()[0], 60)
            sample_bad = conn.execute("SELECT location_lat, location_lon, location_coords FROM posts WHERE id = 'sq_bad_0000'").fetchone()
            self.assertIsNone(sample_bad[0])
            self.assertIsNone(sample_bad[1])
            self.assertEqual(sample_bad[2], "not-a-coord")
        finally:
            conn.close()

    def test_52_rate_limit_ignores_spoofed_ip_headers_from_untrusted_peer(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_rl_ok", coords=HERE, created_at=_ts(1))
            conn.commit()
        finally:
            conn.close()

        prev = os.environ.pop("KANDID_TRUSTED_PROXY_CIDRS", None)
        prev_mode = os.environ.pop("KANDID_PUBLIC_INGRESS_MODE", None)
        try:
            hit_429 = False
            for i in range(server.NEARBY_RATE_LIMIT_PER_CLIENT + 5):
                status, body, _ = self._request(
                    NEARBY_ENDPOINT,
                    method="POST",
                    body=_nearby_body(lat=12.0 + i * 0.05),
                    headers_extra={
                        "CF-Connecting-IP": f"198.51.100.{(i % 250) + 1}",
                        "X-Forwarded-For": f"203.0.113.{(i % 250) + 1}",
                    },
                )
                if status == 429:
                    hit_429 = True
                    self.assertEqual(body.get("code"), "NEARBY_RATE_LIMITED")
                    break
                self.assertEqual(status, 200, body)
            self.assertTrue(hit_429, "Untrusted spoofed IP headers bypassed per-client rate limit")
        finally:
            server.rate_limiter.buckets.clear()
            if prev is not None:
                os.environ["KANDID_TRUSTED_PROXY_CIDRS"] = prev
            if prev_mode is not None:
                os.environ["KANDID_PUBLIC_INGRESS_MODE"] = prev_mode

    def test_53_memories_detail_never_exposes_raw_coordinates(self):
        conn = server.get_db()
        try:
            _seed(conn, "m_mem_pub_root", coords=(12.972111, 77.595222), circle="campus", primary_community_id=COMM_PUBLIC, cluster_id="cls_mem_pub", created_at=_ts(1))
            _seed(conn, "m_mem_pub_persp", coords=(12.972333, 77.595444), circle="campus", primary_community_id=COMM_PUBLIC, cluster_id="cls_mem_pub", created_at=_ts(2))
            _seed(conn, "m_mem_priv_root", coords=(12.972555, 77.595666), circle="campus", primary_community_id=COMM_PRIVATE, created_at=_ts(3))
            conn.execute(
                "INSERT INTO moment_clusters (id, cluster_type, originator_moment_id, originator_user_id, community_id, drop_id, visibility, status) "
                "VALUES ('cls_mem_pub', 'context', 'm_mem_pub_root', ?, ?, '', 'public', 'active')",
                (UID_AUTHOR, COMM_PUBLIC),
            )
            conn.execute(
                "INSERT INTO moment_cluster_members (id, cluster_id, moment_id, user_id, participation_type) "
                "VALUES ('mcm_mem_p1', 'cls_mem_pub', 'm_mem_pub_persp', ?, 'perspective')",
                (UID_OTHER,),
            )
            conn.execute(
                "INSERT INTO collective_memories (id, campus, community_id, community_name, title, creator_id) "
                "VALUES ('mem_pub_1', 'Nearby Public Hub', ?, 'Nearby Public Hub', 'Public Memory', ?)",
                (COMM_PUBLIC, UID_AUTHOR),
            )
            conn.execute(
                "INSERT INTO collective_memories (id, campus, community_id, community_name, title, creator_id) "
                "VALUES ('mem_priv_1', 'Nearby Private Vault', ?, 'Nearby Private Vault', 'Private Memory', ?)",
                (COMM_PRIVATE, UID_AUTHOR),
            )
            conn.execute(
                "INSERT INTO collective_memory_moments (id, memory_id, moment_id, sort_order) "
                "VALUES ('cmm_1', 'mem_pub_1', 'm_mem_pub_root', 0)"
            )
            conn.execute(
                "INSERT INTO collective_memory_moments (id, memory_id, moment_id, sort_order) "
                "VALUES ('cmm_2', 'mem_priv_1', 'm_mem_priv_root', 0)"
            )
            conn.commit()
        finally:
            conn.close()

        st_pub, body_pub, _ = self._request("/api/community/memories/detail?id=mem_pub_1")
        self.assertEqual(st_pub, 200, body_pub)
        self.assertEqual(len(body_pub["moments"]), 1)
        m_pub = body_pub["moments"][0]
        self.assertEqual(len(m_pub["perspectives"]), 1)
        p_pub = m_pub["perspectives"][0]
        for obj in (m_pub, p_pub):
            for field in server.PRIVATE_LOCATION_FIELDS:
                self.assertNotIn(field, obj)
        raw_pub = json.dumps(body_pub)
        for coord_part in ("12.972111", "77.595222", "12.972333", "77.595444"):
            self.assertNotIn(coord_part, raw_pub)

        st_priv, body_priv, _ = self._request("/api/community/memories/detail?id=mem_priv_1", token=TOKEN_AUTHOR)
        self.assertEqual(st_priv, 200, body_priv)
        m_priv = body_priv["moments"][0]
        for field in server.PRIVATE_LOCATION_FIELDS:
            self.assertNotIn(field, m_priv)
        raw_priv = json.dumps(body_priv)
        for coord_part in ("12.972555", "77.595666"):
            self.assertNotIn(coord_part, raw_priv)

    def test_54_nearby_tier_probing_city_fallback_starvation_boundary_and_antimeridian(self):
        conn = server.get_db()
        try:
            for idx in range(2100):
                _seed(conn, f"p_edge_{idx:04d}", coords=NEARBY_10KM, created_at=_ts(5000 + idx))
            _seed(conn, "p_ultra_close_1", coords=HERE, created_at=_ts(1))
            _seed(conn, "p_ultra_close_2", coords=HERE, created_at=_ts(2))

            for idx in range(2100):
                _seed(conn, f"p_mum_city_{idx:04d}", coords=None, city="Mumbai", created_at=_ts(5000 + idx))
            _seed(conn, "p_blr_city_1", coords=None, city="Bengaluru", created_at=_ts(10))
            _seed(conn, "p_blr_city_2", coords=None, city="Bengaluru", created_at=_ts(11))
            conn.commit()
        finally:
            conn.close()

        st_a, body_a, _ = self._nearby(token=TOKEN_VIEWER, city="Bengaluru", limit=20)
        self.assertEqual(st_a, 200, body_a)
        ids_a = self._ids(body_a["feed"])
        self.assertIn("p_ultra_close_1", ids_a)
        self.assertIn("p_ultra_close_2", ids_a)

        conn = server.get_db()
        try:
            conn.execute("DELETE FROM posts WHERE id LIKE 'p_edge_%' OR id LIKE 'p_ultra_close_%'")
            _seed(conn, "p_25k_a", coords=NEARBY_10KM, created_at=_ts(20))
            _seed(conn, "p_25k_b", coords=(13.0716, 77.5946), created_at=_ts(21))
            conn.commit()
        finally:
            conn.close()

        seen, pages = self._walk_nearby(token=TOKEN_VIEWER, city="Bengaluru", limit=2, limit_pages=5)
        self.assertEqual(seen, ["p_25k_a", "p_25k_b", "p_blr_city_2", "p_blr_city_1"])
        self.assertTrue(pages[0]["has_more"])
        self.assertTrue(pages[0]["next_cursor"])

        conn = server.get_db()
        try:
            conn.execute("DELETE FROM posts")
            _seed(conn, "p_seam", coords=(0.0, -179.999), created_at=_ts(1))
            conn.commit()
        finally:
            conn.close()
        bands = nearby_geo.longitude_bands(0.0, 179.999, 1.0)
        self.assertEqual(len(bands), 2)
        st_seam, body_seam, _ = self._nearby(lat=0.0, lon=179.999, accuracy=10, token=TOKEN_VIEWER, limit=10)
        self.assertEqual(st_seam, 200, body_seam)
        self.assertEqual(self._ids(body_seam["feed"]), ["p_seam"])

    # -- progressive radius expansion (1 km -> 5 km -> 25 km) ---------------
    def test_55_inner_tier_pages_fully_before_expansion(self):
        """A filled inner ring must be returned completely before any wider ring."""
        conn = server.get_db()
        try:
            for idx in range(5):
                _seed(conn, "p_in_%d" % idx, coords=(12.9720 + 0.0002 * idx, 77.5950), created_at=_ts(idx))
            for idx in range(2):
                _seed(conn, "p_out_%d" % idx, coords=NEARBY_10KM, created_at=_ts(20 + idx))
            conn.commit()
        finally:
            conn.close()

        seen, pages = self._walk_nearby(token=TOKEN_VIEWER, limit=2)
        self.assertEqual(
            seen,
            ["p_in_0", "p_in_1", "p_in_2", "p_in_3", "p_in_4", "p_out_1", "p_out_0"],
        )
        self.assertEqual(len(seen), len(set(seen)))
        # No wider-ring post may appear on a page that still has inner-ring content.
        self.assertEqual(seen.index("p_out_1"), 5)
        self.assertEqual(pages[0]["radius_km"], 1.0)

    def test_56_expands_one_km_to_five_km_to_twenty_five_km(self):
        """Each exhausted ring continues into the next one instead of ending."""
        conn = server.get_db()
        try:
            _seed(conn, "p_t1_a", coords=(12.9730, 77.5950), created_at=_ts(1))
            _seed(conn, "p_t1_b", coords=(12.9740, 77.5950), created_at=_ts(2))
            _seed(conn, "p_t5_a", coords=(12.9980, 77.5946), created_at=_ts(3))
            _seed(conn, "p_t5_b", coords=(13.0050, 77.5946), created_at=_ts(4))
            _seed(conn, "p_t25_a", coords=NEARBY_10KM, created_at=_ts(5))
            _seed(conn, "p_t25_b", coords=(13.0716, 77.5946), created_at=_ts(6))
            conn.commit()
        finally:
            conn.close()

        seen, pages = self._walk_nearby(token=TOKEN_VIEWER, limit=1)
        self.assertEqual(
            seen,
            ["p_t1_a", "p_t1_b", "p_t5_a", "p_t5_b", "p_t25_a", "p_t25_b"],
        )
        self.assertEqual([p["radius_km"] for p in pages], [1.0, 1.0, 5.0, 5.0, 25.0, 25.0])
        self.assertEqual([p["has_more"] for p in pages], [True, True, True, True, True, False])
        self.assertTrue(all(p["nearby_scope"] == "radius" for p in pages))
        self.assertEqual(pages[-1]["next_cursor"], "")

    def test_57_last_tier_exhausted_reports_no_more_without_city(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_25_a", coords=NEARBY_10KM, created_at=_ts(1))
            _seed(conn, "p_25_b", coords=(13.0716, 77.5946), created_at=_ts(2))
            conn.commit()
        finally:
            conn.close()

        seen, pages = self._walk_nearby(token=TOKEN_VIEWER, limit=1)
        self.assertEqual(seen, ["p_25_a", "p_25_b"])
        self.assertFalse(pages[-1]["has_more"])
        self.assertEqual(pages[-1]["next_cursor"], "")
        self.assertEqual(pages[-1]["radius_km"], 25.0)

    def test_58_same_city_fallback_only_after_the_last_tier(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_25_a", coords=NEARBY_10KM, created_at=_ts(1))
            _seed(conn, "p_25_b", coords=(13.0716, 77.5946), created_at=_ts(2))
            _seed(conn, "p_city_a", coords=None, city="Bengaluru", created_at=_ts(30))
            _seed(conn, "p_city_b", coords=None, city="Bengaluru", created_at=_ts(31))
            conn.commit()
        finally:
            conn.close()

        seen, pages = self._walk_nearby(token=TOKEN_VIEWER, city="Bengaluru", limit=1)
        self.assertEqual(seen, ["p_25_a", "p_25_b", "p_city_b", "p_city_a"])
        # While the 25 km ring still has rows, no city-level row is admitted.
        self.assertNotIn("p_city", str(pages[0]["feed"]))
        self.assertNotIn("p_city", str(pages[1]["feed"]))
        self.assertEqual(pages[2]["nearby_scope"], "city")
        self.assertIsNone(pages[2]["radius_km"])

    def test_59_community_never_enters_any_tier_or_transition(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_ok_in_1", coords=(12.9720, 77.5950), created_at=_ts(1))
            _seed(conn, "p_ok_in_2", coords=(12.9730, 77.5950), created_at=_ts(2))
            _seed(conn, "p_ok_5km", coords=(12.9980, 77.5946), created_at=_ts(3))
            _seed(conn, "p_ok_25km", coords=NEARBY_10KM, created_at=_ts(4))
            # Every community vector, co-located with the viewer (closest possible).
            _seed(conn, "p_com_primary", coords=HERE, primary_community_id=COMM_PUBLIC, circle="nearby", created_at=_ts(10))
            _seed(conn, "p_com_context", coords=HERE, context_community_id=COMM_PUBLIC, created_at=_ts(11))
            _seed(conn, "p_com_drop", coords=HERE, drop_id="drop_transition", created_at=_ts(12))
            _seed(conn, "p_com_circle", coords=HERE, circle=" Community ", created_at=_ts(13))
            _seed(conn, "p_com_city", coords=None, city="Bengaluru", primary_community_id=COMM_PUBLIC, created_at=_ts(14))
            conn.commit()
        finally:
            conn.close()

        seen, pages = self._walk_nearby(token=TOKEN_VIEWER, city="Bengaluru", limit=1)
        self.assertEqual(seen, ["p_ok_in_1", "p_ok_in_2", "p_ok_5km", "p_ok_25km"])
        self.assertEqual(len(seen), len(set(seen)))
        self.assertFalse(any(i.startswith("p_com") for i in seen))
        for page in pages:
            self.assertFalse(any(p["id"].startswith("p_com") for p in page["feed"]))

    def test_60_cursor_tamper_and_cell_mismatch_fail_closed_across_tiers(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_in_1", coords=(12.9720, 77.5950), created_at=_ts(1))
            _seed(conn, "p_in_2", coords=(12.9730, 77.5950), created_at=_ts(2))
            _seed(conn, "p_out", coords=NEARBY_10KM, created_at=_ts(3))
            _seed(conn, "p_com", coords=HERE, primary_community_id=COMM_PUBLIC, created_at=_ts(4))
            conn.commit()
        finally:
            conn.close()

        st1, page1, _ = self._nearby(token=TOKEN_VIEWER, limit=1)
        self.assertEqual(self._ids(page1["feed"]), ["p_in_1"])
        st2, page2, _ = self._nearby(token=TOKEN_VIEWER, limit=1, cursor=page1["next_cursor"])
        self.assertEqual(self._ids(page2["feed"]), ["p_in_2"])
        transition_cursor = page2["next_cursor"]
        self.assertTrue(transition_cursor)

        st3, page3, _ = self._nearby(token=TOKEN_VIEWER, limit=1, cursor=transition_cursor)
        self.assertEqual(self._ids(page3["feed"]), ["p_out"])

        tampered = transition_cursor[:8] + ("A" if transition_cursor[8:9] != "A" else "B") + transition_cursor[9:]
        st4, page4, _ = self._nearby(token=TOKEN_VIEWER, limit=1, cursor=tampered)
        self.assertEqual(st4, 200)
        self.assertEqual(self._ids(page4["feed"]), ["p_in_1"])
        self.assertFalse(any(p["id"] == "p_com" for p in page4["feed"]))

        st5, page5, _ = self._nearby(lat=DELHI[0], lon=DELHI[1], token=TOKEN_VIEWER, limit=1, cursor=transition_cursor)
        self.assertEqual(st5, 200)
        self.assertEqual(page5["feed"], [])

    def test_61_a_new_walk_never_inherits_the_previous_tier(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_nw_in_1", coords=(12.9720, 77.5950), created_at=_ts(1))
            _seed(conn, "p_nw_in_2", coords=(12.9730, 77.5950), created_at=_ts(2))
            _seed(conn, "p_nw_out", coords=NEARBY_10KM, created_at=_ts(3))
            conn.commit()
        finally:
            conn.close()

        _seen1, pages1 = self._walk_nearby(token=TOKEN_VIEWER, limit=1)
        self.assertEqual(pages1[0]["radius_km"], 1.0)
        self.assertEqual([p["radius_km"] for p in pages1], [1.0, 1.0, 25.0])

        # A fresh request with no cursor must start over at the tightest ring and
        # must not continue the previous walk's tier or position.
        st, fresh, _ = self._nearby(token=TOKEN_VIEWER, limit=1)
        self.assertEqual(st, 200)
        self.assertEqual(self._ids(fresh["feed"]), ["p_nw_in_1"])
        self.assertEqual(fresh["radius_km"], 1.0)
        self.assertTrue(fresh["has_more"])

    def test_62_capture_rejects_invalid_accuracy_and_never_fabricates_without_gps(self):
        # 1. Invalid accuracy values must fail with HTTP 400 and never persist.
        for bad_acc in (-5, 5001, "nan", "bad"):
            payload = {
                "caption": "Bad accuracy capture",
                "circle": "foryou",
                "mainImg": "data:image/png;base64,AAAA",
                "pipImg": "data:image/png;base64,BBBB",
                "locationCoords": "12.9720,77.5950",
                "locationAccuracy": bad_acc,
            }
            with patch("server.save_base64_image", return_value="/uploads/near_bad_acc.png"):
                status, body, _ = self._request(
                    "/api/moments/capture", method="POST", token=TOKEN_VIEWER, body=payload
                )
            self.assertEqual(status, 400, f"bad_acc={bad_acc}: {body}")

        # 2. Explicit null camelCase still falls back cleanly to snake_case.
        with patch("server.save_base64_image", return_value="/uploads/near_snake.png"):
            st_fb, b_fb, _ = self._request(
                "/api/moments/capture",
                method="POST",
                token=TOKEN_VIEWER,
                body={
                    "caption": "Snake fallback capture",
                    "circle": "foryou",
                    "mainImg": "data:image/png;base64,AAAA",
                    "pipImg": "data:image/png;base64,BBBB",
                    "locationCoords": None,
                    "location_coords": "12.9720,77.5950",
                    "locationAccuracy": None,
                    "location_accuracy": 14,
                },
            )
        self.assertEqual(st_fb, 201, b_fb)
        fb_id = b_fb["post"]["id"]

        # 3. Publishing without GPS still succeeds even with city/edge hints,
        #    and never fabricates lat/lon/accuracy.
        with patch("server.save_base64_image", return_value="/uploads/near_no_gps.png"):
            st_no, b_no, _ = self._request(
                "/api/moments/capture",
                method="POST",
                token=TOKEN_VIEWER,
                city="Bengaluru",
                headers_extra={"CF-Region": "KA"},
                body={
                    "caption": "No GPS capture",
                    "circle": "foryou",
                    "locationCity": "Near Bengaluru",
                    "mainImg": "data:image/png;base64,AAAA",
                    "pipImg": "data:image/png;base64,BBBB",
                },
            )
        self.assertEqual(st_no, 201, b_no)
        no_id = b_no["post"]["id"]

        conn = server.get_db()
        try:
            fb_row = conn.execute(
                "SELECT location_lat, location_lon, location_accuracy, location_coords "
                "FROM posts WHERE id = ?",
                (fb_id,),
            ).fetchone()
            no_row = conn.execute(
                "SELECT location_lat, location_lon, location_accuracy, location_coords, location_city "
                "FROM posts WHERE id = ?",
                (no_id,),
            ).fetchone()
        finally:
            conn.close()

        self.assertAlmostEqual(fb_row[0], 12.9720)
        self.assertAlmostEqual(fb_row[1], 77.5950)
        self.assertAlmostEqual(fb_row[2], 14.0)
        self.assertEqual(fb_row[3], "12.972000,77.595000")

        self.assertIsNone(no_row[0])
        self.assertIsNone(no_row[1])
        self.assertIsNone(no_row[2])
        self.assertEqual(no_row[3], "")
        self.assertEqual(no_row[4], "Near Bengaluru")

    def test_63_public_ingress_rate_limit_separates_clients_and_ignores_rotating_xff(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_rl_mode_ok", coords=HERE, created_at=_ts(1))
            conn.commit()
        finally:
            conn.close()

        prev = os.environ.pop("KANDID_TRUSTED_PROXY_CIDRS", None)
        prev_mode = os.environ.pop("KANDID_PUBLIC_INGRESS_MODE", None)
        os.environ["KANDID_PUBLIC_INGRESS_MODE"] = server.RENDER_FREE_PUBLIC_INGRESS_MODE
        try:
            for i in range(server.NEARBY_RATE_LIMIT_PER_CLIENT):
                status, body, _ = self._request(
                    NEARBY_ENDPOINT,
                    method="POST",
                    body=_nearby_body(lat=12.0 + i * 0.05),
                    headers_extra={
                        "CF-Connecting-IP": "198.51.100.10",
                        "X-Forwarded-For": f"203.0.113.{(i % 250) + 1}",
                    },
                )
                self.assertEqual(status, 200, body)

            status_a, body_a, _ = self._request(
                NEARBY_ENDPOINT,
                method="POST",
                body=_nearby_body(lat=13.5),
                headers_extra={
                    "CF-Connecting-IP": "198.51.100.10",
                    "X-Forwarded-For": "203.0.113.99",
                },
            )
            self.assertEqual(status_a, 429, body_a)
            self.assertEqual(body_a.get("code"), "NEARBY_RATE_LIMITED")

            status_b, body_b, _ = self._request(
                NEARBY_ENDPOINT,
                method="POST",
                body=_nearby_body(lat=13.5),
                headers_extra={
                    "CF-Connecting-IP": "198.51.100.11",
                    "X-Forwarded-For": "203.0.113.99",
                },
            )
            self.assertEqual(status_b, 200, body_b)
        finally:
            server.rate_limiter.buckets.clear()
            if prev is not None:
                os.environ["KANDID_TRUSTED_PROXY_CIDRS"] = prev
            if prev_mode is not None:
                os.environ["KANDID_PUBLIC_INGRESS_MODE"] = prev_mode
            else:
                os.environ.pop("KANDID_PUBLIC_INGRESS_MODE", None)

    def test_64_public_ingress_peer_backstop_does_not_share_global_limit(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_rl_peer_isolation", coords=HERE, created_at=_ts(1))
            conn.commit()
        finally:
            conn.close()

        prev = os.environ.pop("KANDID_TRUSTED_PROXY_CIDRS", None)
        prev_mode = os.environ.pop("KANDID_PUBLIC_INGRESS_MODE", None)
        os.environ["KANDID_PUBLIC_INGRESS_MODE"] = server.RENDER_FREE_PUBLIC_INGRESS_MODE
        try:
            client_ips = [f"198.51.100.{20 + i}" for i in range(5)]
            for client_ip in client_ips:
                for _ in range(server.NEARBY_RATE_LIMIT_PER_CLIENT):
                    status, body, _ = self._request(
                        NEARBY_ENDPOINT,
                        method="POST",
                        body=_nearby_body(lat=VIEWER_LAT, lon=VIEWER_LON, limit=1),
                        headers_extra={"CF-Connecting-IP": client_ip},
                    )
                    self.assertEqual(status, 200, body)

            # The 301st request from another valid client must not hit a shared
            # 300/minute peer bucket; the old bucket blocked this request.
            status_sixth, body_sixth, _ = self._request(
                NEARBY_ENDPOINT,
                method="POST",
                body=_nearby_body(lat=VIEWER_LAT, lon=VIEWER_LON, limit=1),
                headers_extra={"CF-Connecting-IP": "198.51.100.25"},
            )
            self.assertEqual(status_sixth, 200, body_sixth)

            # Existing per-client limit is still enforced for the first client.
            status_limited, body_limited, _ = self._request(
                NEARBY_ENDPOINT,
                method="POST",
                body=_nearby_body(lat=VIEWER_LAT, lon=VIEWER_LON, limit=1),
                headers_extra={"CF-Connecting-IP": client_ips[0]},
            )
            self.assertEqual(status_limited, 429, body_limited)
            self.assertEqual(body_limited.get("code"), "NEARBY_RATE_LIMITED")
            self.assertFalse(any(key.startswith("nearby:peer:") for key in server.rate_limiter.buckets))
        finally:
            server.rate_limiter.buckets.clear()
            if prev is not None:
                os.environ["KANDID_TRUSTED_PROXY_CIDRS"] = prev
            if prev_mode is not None:
                os.environ["KANDID_PUBLIC_INGRESS_MODE"] = prev_mode
            else:
                os.environ.pop("KANDID_PUBLIC_INGRESS_MODE", None)

    def test_65_public_ingress_missing_or_invalid_header_uses_shared_peer_client_bucket(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_rl_peer_fallback", coords=HERE, created_at=_ts(1))
            conn.commit()
        finally:
            conn.close()

        prev = os.environ.pop("KANDID_TRUSTED_PROXY_CIDRS", None)
        prev_mode = os.environ.pop("KANDID_PUBLIC_INGRESS_MODE", None)
        os.environ["KANDID_PUBLIC_INGRESS_MODE"] = server.RENDER_FREE_PUBLIC_INGRESS_MODE
        try:
            for i in range(server.NEARBY_RATE_LIMIT_PER_CLIENT):
                headers = {} if i % 2 == 0 else {
                    "CF-Connecting-IP": "not-an-ip",
                    "X-Forwarded-For": f"203.0.113.{(i % 250) + 1}",
                }
                status, body, _ = self._request(
                    NEARBY_ENDPOINT,
                    method="POST",
                    body=_nearby_body(lat=VIEWER_LAT, lon=VIEWER_LON, limit=1),
                    headers_extra=headers,
                )
                self.assertEqual(status, 200, body)

            status_limited, body_limited, _ = self._request(
                NEARBY_ENDPOINT,
                method="POST",
                body=_nearby_body(lat=VIEWER_LAT, lon=VIEWER_LON, limit=1),
                headers_extra={"CF-Connecting-IP": "203.0.113.1, 203.0.113.2"},
            )
            self.assertEqual(status_limited, 429, body_limited)
            self.assertEqual(body_limited.get("code"), "NEARBY_RATE_LIMITED")

            # A client with a valid distinct CF address still has its own bucket.
            status_valid, body_valid, _ = self._request(
                NEARBY_ENDPOINT,
                method="POST",
                body=_nearby_body(lat=VIEWER_LAT, lon=VIEWER_LON, limit=1),
                headers_extra={"CF-Connecting-IP": "198.51.100.30"},
            )
            self.assertEqual(status_valid, 200, body_valid)
            self.assertFalse(any(key.startswith("nearby:peer:") for key in server.rate_limiter.buckets))
        finally:
            server.rate_limiter.buckets.clear()
            if prev is not None:
                os.environ["KANDID_TRUSTED_PROXY_CIDRS"] = prev
            if prev_mode is not None:
                os.environ["KANDID_PUBLIC_INGRESS_MODE"] = prev_mode
            else:
                os.environ.pop("KANDID_PUBLIC_INGRESS_MODE", None)

    def test_66_peer_key_backstop_retains_300_limit_when_public_ingress_disabled(self):
        """Verify the nearby:peer key-level 300/minute backstop only.

        The effective disabled-mode HTTP route limit is 60/minute because
        nearby:ip is evaluated first and, without a trusted proxy, uses the same
        socket peer address as nearby:peer.
        """
        prev_mode = os.environ.pop("KANDID_PUBLIC_INGRESS_MODE", None)
        prev_trusted = os.environ.pop("KANDID_TRUSTED_PROXY_CIDRS", None)
        try:
            handler = _FakeHandler("198.51.100.40", {"CF-Connecting-IP": "203.0.113.1"})
            keys = server._nearby_rate_limit_keys("u_near_viewer", handler)
            peer_keys = [(k, limit) for k, limit in keys if k.startswith("nearby:peer:")]
            self.assertEqual(len(peer_keys), 1)
            peer_key, limit = peer_keys[0]
            self.assertEqual(limit, 300)
            self.assertEqual(server.NEARBY_RATE_LIMIT_PER_PEER, 300)

            limiter = server.RateLimiter()
            for _ in range(300):
                self.assertTrue(limiter.check_rate_limit(
                    peer_key, max_requests=limit, window_seconds=server.NEARBY_RATE_WINDOW_SECONDS
                ))
            self.assertFalse(limiter.check_rate_limit(
                peer_key, max_requests=limit, window_seconds=server.NEARBY_RATE_WINDOW_SECONDS
            ))
        finally:
            if prev_trusted is not None:
                os.environ["KANDID_TRUSTED_PROXY_CIDRS"] = prev_trusted
            if prev_mode is not None:
                os.environ["KANDID_PUBLIC_INGRESS_MODE"] = prev_mode
            else:
                os.environ.pop("KANDID_PUBLIC_INGRESS_MODE", None)


class NearbyGeographicFeedPostgresTest(unittest.TestCase):
    """Real isolated PostgreSQL verification for Nearby geography & exclusion."""

    _tmp_base = None
    _pgdata = None
    _sock_dir = None
    _log_file = None
    _pg_ctl = None
    _pgserver_handle = None
    _dsn = None
    _target_host = None
    _orig_state = None
    _orig_trusted_proxy = None
    _httpd = None
    _thread = None

    @classmethod
    def _reset_pg_pool(cls):
        pool = getattr(server, "_PG_POOL", None)
        if pool is not None:
            try:
                pool.close_all()
            except Exception:
                pass
        server._PG_POOL = None
        server._PG_POOL_DSN = None
        if hasattr(server, "_release_checked_out_pooled_connections"):
            try:
                server._release_checked_out_pooled_connections()
            except Exception:
                pass

    @classmethod
    def _resolve_pg_binaries(cls):
        initdb = shutil.which("initdb")
        pg_ctl = shutil.which("pg_ctl")
        if initdb and pg_ctl:
            return initdb, pg_ctl
        candidates = [
            "/opt/homebrew/opt/postgresql@16/bin",
            "/usr/local/opt/postgresql@16/bin",
            "/opt/homebrew/bin",
        ] + sorted(glob.glob("/usr/lib/postgresql/*/bin"))
        for prefix in candidates:
            ci = os.path.join(prefix, "initdb")
            cp = os.path.join(prefix, "pg_ctl")
            if os.path.isfile(ci) and os.path.isfile(cp):
                return ci, cp
        try:
            import pgserver
            pg_bin = os.path.join(os.path.dirname(os.path.abspath(pgserver.__file__)), "pginstall", "bin")
            ci = os.path.join(pg_bin, "initdb")
            cp = os.path.join(pg_bin, "pg_ctl")
            if os.path.isfile(ci) and os.path.isfile(cp):
                return ci, cp
        except Exception:
            pass
        return None, None

    @classmethod
    def _stop_and_cleanup(cls):
        if cls._httpd is not None:
            try:
                cls._httpd.shutdown()
                cls._httpd.server_close()
            except Exception:
                pass
            cls._httpd = None
        cls._reset_pg_pool()
        if cls._orig_trusted_proxy is None:
            os.environ.pop("KANDID_TRUSTED_PROXY_CIDRS", None)
        else:
            os.environ["KANDID_TRUSTED_PROXY_CIDRS"] = cls._orig_trusted_proxy
        if cls._orig_state is not None:
            server.DATABASE_URL, server.ENVIRONMENT, server.SESSION_SECRET, server.DB_FILE = cls._orig_state
            cls._orig_state = None
        if cls._pgserver_handle is not None:
            try:
                cls._pgserver_handle.cleanup()
            except Exception:
                pass
            cls._pgserver_handle = None
        if cls._pg_ctl and cls._pgdata and os.path.isdir(cls._pgdata):
            try:
                subprocess.run(
                    [cls._pg_ctl, "-D", cls._pgdata, "-m", "immediate", "stop"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=15,
                    check=False,
                )
            except Exception:
                pass
        if cls._tmp_base:
            base = os.path.abspath(cls._tmp_base)
            tmp_root = os.path.realpath(tempfile.gettempdir())
            if (
                os.path.isdir(base)
                and (base.startswith(tmp_root + os.sep) or base.startswith("/tmp/"))
                and os.path.basename(base).startswith("kandid_nearby_pg_")
            ):
                shutil.rmtree(base, ignore_errors=True)
            cls._tmp_base = None

    @classmethod
    def setUpClass(cls):
        try:
            import psycopg2  # noqa: F401
        except Exception as exc:
            raise unittest.SkipTest(f"psycopg2 unavailable: {exc}")

        cls._orig_state = (
            server.DATABASE_URL,
            server.ENVIRONMENT,
            server.SESSION_SECRET,
            server.DB_FILE,
        )
        cls._orig_trusted_proxy = os.environ.get("KANDID_TRUSTED_PROXY_CIDRS")
        cls.addClassCleanup(cls._stop_and_cleanup)

        cls._tmp_base = tempfile.mkdtemp(prefix="kandid_nearby_pg_")
        initdb_bin, pg_ctl_bin = cls._resolve_pg_binaries()
        if initdb_bin and pg_ctl_bin:
            cls._pg_ctl = pg_ctl_bin
            cls._pgdata = os.path.join(cls._tmp_base, "pgdata")
            cls._sock_dir = os.path.join(cls._tmp_base, "sock")
            cls._log_file = os.path.join(cls._tmp_base, "postgres.log")
            os.makedirs(cls._sock_dir, exist_ok=True)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            subprocess.run(
                [initdb_bin, "-D", cls._pgdata, "-U", "postgres", "-A", "trust", "--encoding=UTF8", "--no-locale"],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            subprocess.run(
                [pg_ctl_bin, "-D", cls._pgdata, "-l", cls._log_file, "-o", f"-k {cls._sock_dir} -h '' -p {port} -F", "-w", "start"],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            cls._dsn = f"postgresql://postgres:@/postgres?host={cls._sock_dir}&port={port}"
            cls._target_host = cls._sock_dir
        else:
            try:
                import pgserver
                cls._pgdata = os.path.join(cls._tmp_base, "pgserver_data")
                cls._pgserver_handle = pgserver.get_server(cls._pgdata, cleanup_mode="delete")
                info = cls._pgserver_handle.get_postmaster_info()
                cls._dsn = f"postgresql://postgres:@/postgres?host={info.socket_dir}&port={info.port}"
                cls._target_host = info.socket_dir
            except Exception as exc:
                raise unittest.SkipTest(f"Local PostgreSQL binaries and pgserver unavailable: {exc}")

        cls._reset_pg_pool()
        server.DATABASE_URL = cls._dsn
        server.ENVIRONMENT = "production"
        server.SESSION_SECRET = server.SESSION_SECRET or "nearby-geo-pg-test-secret-0123456789abcdef"
        os.environ["KANDID_TRUSTED_PROXY_CIDRS"] = "127.0.0.1/32"
        server.init_db()

        conn = server.get_db()
        try:
            future = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
            for uid, email, handle, name, campus, tok in (
                (UID_VIEWER, "pg_viewer@near.test", "near_viewer", "Viewer", "North City University", TOKEN_VIEWER),
                (UID_AUTHOR, "pg_author@near.test", "near_author", "Author", "North City University", TOKEN_AUTHOR),
                (UID_OTHER, "pg_other@near.test", "near_other", "Other", "Other Place", TOKEN_OTHER),
                (UID_BLOCKED, "pg_blocked@near.test", "near_blocked", "Blocked", "Other Place", TOKEN_BLOCKED),
                (UID_BLOCKER, "pg_blocker@near.test", "near_blocker", "Blocker", "Other Place", TOKEN_BLOCKER),
            ):
                conn.execute(
                    "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, "
                    "role, email_verified, is_onboarded, account_status) "
                    "VALUES (?, ?, ?, ?, 'h', 's', ?, 'student', 1, 1, 'active')",
                    (uid, email, handle, name, campus),
                )
                conn.execute(
                    "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
                    ("sess_pg_" + uid, uid, tok, future),
                )
            conn.execute(
                "INSERT INTO communities (id, name, type, city, description, creator_id, creator_handle, visibility, members_count, moderation_status) "
                "VALUES (?, 'Nearby Public Hub', 'Interest', 'Bengaluru', 'Public', ?, 'near_author', 'public', 2, 'active')",
                (COMM_PUBLIC, UID_AUTHOR),
            )
            conn.execute(
                "INSERT INTO communities (id, name, type, city, description, creator_id, creator_handle, visibility, members_count, moderation_status) "
                "VALUES (?, 'Nearby Private Vault', 'Interest', 'Bengaluru', 'Private', ?, 'near_author', 'private', 1, 'active')",
                (COMM_PRIVATE, UID_AUTHOR),
            )
            conn.execute(
                "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, ?, 'owner', 'active')",
                (COMM_PUBLIC, UID_AUTHOR),
            )
            conn.execute(
                "INSERT INTO blocks (id, user_id, blocked_user_id) VALUES ('blk_pg_n1', ?, ?)",
                (UID_VIEWER, UID_BLOCKED),
            )
            conn.execute(
                "INSERT INTO blocks (id, user_id, blocked_user_id) VALUES ('blk_pg_n2', ?, ?)",
                (UID_BLOCKER, UID_VIEWER),
            )
            conn.commit()
        finally:
            conn.close()

        cls._httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.KandidHandler)
        cls.port = cls._httpd.server_address[1]
        cls._thread = threading.Thread(target=cls._httpd.serve_forever, daemon=True)
        cls._thread.start()

    def setUp(self):
        self._reset_pg_pool()
        server.DATABASE_URL = self._dsn
        server.ENVIRONMENT = "production"
        os.environ["KANDID_TRUSTED_PROXY_CIDRS"] = "127.0.0.1/32"
        server.rate_limiter.buckets.clear()
        conn = server.get_db()
        try:
            for table in ("collective_memory_moments", "collective_memories", "reactions", "moment_cluster_members", "moment_clusters", "posts"):
                conn.execute("DELETE FROM " + table)
            conn.commit()
        finally:
            conn.close()

    def _request(self, path, token=None, city=None, method="GET", body=None, headers_extra=None):
        headers = dict(headers_extra or {})
        if token:
            headers["Authorization"] = "Bearer " + token
        if city:
            headers["CF-IPCity"] = city
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8")), dict(resp.headers)
        except urllib.error.HTTPError as err:
            try:
                raw = err.read().decode("utf-8")
                code = err.code
                hdrs = dict(err.headers)
            finally:
                err.close()
            try:
                return code, json.loads(raw), hdrs
            except Exception:
                return code, {"raw": raw}, hdrs

    def _ids(self, feed):
        return [item["id"] for item in feed]

    def _nearby(self, token=None, city=None, lat=VIEWER_LAT, lon=VIEWER_LON, accuracy=20, cursor="", limit=None):
        return self._request(
            NEARBY_ENDPOINT,
            token=token,
            city=city,
            method="POST",
            body=_nearby_body(lat, lon, accuracy, cursor, limit),
        )

    def _walk_nearby(self, token=TOKEN_VIEWER, city=None, limit=None, limit_pages=30):
        seen, pages, cursor = [], [], ""
        for _ in range(limit_pages):
            status, body, _ = self._nearby(token=token, city=city, cursor=cursor, limit=limit)
            self.assertEqual(status, 200, body)
            pages.append(body)
            seen.extend(item["id"] for item in body.get("feed", []))
            cursor = body.get("next_cursor") or ""
            if not cursor or not body.get("has_more"):
                break
        return seen, pages

    def test_01_postgres_schema_precision_index_and_idempotent_backfill(self):
        conn = server.get_db()
        try:
            self.assertIsInstance(conn, server.PostgresConnectionWrapper)
            rows = conn.execute(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_name = 'posts' AND column_name IN ('location_lat', 'location_lon', 'location_accuracy')"
            ).fetchall()
            col_types = {r["column_name"]: r["data_type"] for r in rows}
            self.assertEqual(col_types["location_lat"], "double precision")
            self.assertEqual(col_types["location_lon"], "double precision")
            self.assertEqual(col_types["location_accuracy"], "double precision")

            idx_rows = conn.execute(
                "SELECT i.indisvalid "
                "FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_class t ON t.oid = i.indrelid "
                "JOIN pg_namespace n ON n.oid = t.relnamespace "
                "WHERE n.nspname = current_schema() AND t.relname = 'posts' AND c.relname = 'idx_posts_geo'"
            ).fetchall()
            self.assertEqual(len(idx_rows), 1)
            self.assertTrue(bool(idx_rows[0][0]), "idx_posts_geo must be valid")

            _seed(conn, "pg_bf_ok", coords=None, created_at=_ts(1))
            _seed(conn, "pg_bf_bad", coords=None, created_at=_ts(2))
            conn.execute("UPDATE posts SET location_coords = '12.972012,77.595034' WHERE id = 'pg_bf_ok'")
            conn.execute("UPDATE posts SET location_coords = '999,999' WHERE id = 'pg_bf_bad'")
            conn.commit()
        finally:
            conn.close()

        server.init_db()

        conn = server.get_db()
        try:
            good = conn.execute("SELECT location_lat, location_lon FROM posts WHERE id = 'pg_bf_ok'").fetchone()
            bad = conn.execute("SELECT location_lat, location_lon FROM posts WHERE id = 'pg_bf_bad'").fetchone()
            total = conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
        finally:
            conn.close()

        self.assertAlmostEqual(good[0], 12.972012, places=6)
        self.assertAlmostEqual(good[1], 77.595034, places=6)
        self.assertIsNone(bad[0])
        self.assertIsNone(bad[1])
        self.assertEqual(total, 2)

    def test_02_postgres_community_posts_never_enter_nearby_across_all_vectors(self):
        conn = server.get_db()
        try:
            _seed(conn, "pg_ok_foryou", coords=HERE, circle="foryou", created_at=_ts(1))
            _seed(conn, "pg_ok_campus", coords=HERE, circle="campus", created_at=_ts(2))
            _seed(conn, "pg_ok_nearby", coords=HERE, circle="nearby", created_at=_ts(3))
            _seed(conn, "pg_ok_10km", coords=NEARBY_10KM, circle="campus", created_at=_ts(4))
            _seed(conn, "pg_pers_root", coords=HERE, circle="campus", cluster_id="cls_pg_open", created_at=_ts(5))

            # Every Community leakage vector co-located at HERE (~60m) + same-city uncoord fallback
            _seed(conn, "pg_leak_primary", coords=HERE, circle="nearby", primary_community_id=COMM_PUBLIC, created_at=_ts(10))
            _seed(conn, "pg_leak_primary_ws", coords=HERE, circle="nearby", primary_community_id=f"  {COMM_PUBLIC}  ", created_at=_ts(11))
            _seed(conn, "pg_leak_ctx", coords=HERE, circle="nearby", context_community_id=COMM_PUBLIC, created_at=_ts(12))
            _seed(conn, "pg_leak_ctx_ws", coords=HERE, circle="campus", context_community_id=f"  {COMM_PRIVATE}  ", created_at=_ts(13))
            _seed(conn, "pg_leak_drop", coords=HERE, circle="nearby", drop_id="drop_pg_1", created_at=_ts(14))
            _seed(conn, "pg_leak_drop_ws", coords=HERE, circle="nearby", drop_id="  drop_pg_2  ", created_at=_ts(15))
            _seed(conn, "pg_leak_circle_lc", coords=HERE, circle="community", created_at=_ts(16))
            _seed(conn, "pg_leak_circle_ws", coords=HERE, circle="  CoMmUnItY  ", created_at=_ts(17))
            _seed(conn, "pg_leak_cls_comm", coords=HERE, circle="nearby", cluster_id="cls_pg_comm", created_at=_ts(18))
            _seed(conn, "pg_leak_cls_drop", coords=HERE, circle="nearby", cluster_id="cls_pg_drop", created_at=_ts(19))
            _seed(conn, "pg_leak_cls_type", coords=HERE, circle="nearby", cluster_id="cls_pg_type", created_at=_ts(20))
            _seed(conn, "pg_leak_persp", coords=HERE, circle="nearby", cluster_id="cls_pg_open", created_at=_ts(21))
            _seed(conn, "pg_leak_city_comm", coords=None, city="Bengaluru", circle="campus", primary_community_id=COMM_PUBLIC, created_at=_ts(22))

            conn.execute(
                "INSERT INTO moment_clusters (id, cluster_type, originator_moment_id, originator_user_id, community_id, drop_id, visibility, status) "
                "VALUES ('cls_pg_open', 'context', 'pg_pers_root', ?, '', '', 'public', 'active')",
                (UID_AUTHOR,),
            )
            conn.execute(
                "INSERT INTO moment_clusters (id, cluster_type, originator_moment_id, originator_user_id, community_id, drop_id, visibility, status) "
                "VALUES ('cls_pg_comm', 'community', 'pg_leak_primary', ?, ?, '', 'public', 'active')",
                (UID_AUTHOR, COMM_PUBLIC),
            )
            conn.execute(
                "INSERT INTO moment_clusters (id, cluster_type, originator_moment_id, originator_user_id, community_id, drop_id, visibility, status) "
                "VALUES ('cls_pg_drop', 'context', 'pg_leak_drop', ?, '', 'drop_pg_cls', 'public', 'active')",
                (UID_AUTHOR,),
            )
            conn.execute(
                "INSERT INTO moment_clusters (id, cluster_type, originator_moment_id, originator_user_id, community_id, drop_id, visibility, status) "
                "VALUES ('cls_pg_type', ' Community ', 'pg_leak_cls_type', ?, '', '', 'public', 'active')",
                (UID_AUTHOR,),
            )
            conn.execute(
                "INSERT INTO moment_cluster_members (id, cluster_id, user_id, moment_id, participation_type) "
                "VALUES ('mcm_pg_persp', 'cls_pg_open', ?, 'pg_leak_persp', 'perspective')",
                (UID_AUTHOR,),
            )
            conn.commit()
        finally:
            conn.close()

        # When 4 posts sit inside 1 km and limit=2, Nearby pages the 1 km ring
        # first and then expands through 5 km to 25 km, so the 10 km
        # non-community post is reached as well. No community post is admitted at
        # any point of the walk.
        seen, pages = self._walk_nearby(token=TOKEN_VIEWER, city="Bengaluru", limit=2)
        self.assertTrue(pages)
        self.assertEqual(
            set(seen),
            {"pg_pers_root", "pg_ok_nearby", "pg_ok_campus", "pg_ok_foryou", "pg_ok_10km"},
        )
        self.assertEqual(seen[-1], "pg_ok_10km")
        self.assertEqual(len(seen), len(set(seen)))

        # With a larger page size the same expansion happens inside one page and
        # falls back to same city, without ever admitting any of the 13
        # co-located or city community posts.
        st_wide, res_wide, _ = self._nearby(token=TOKEN_VIEWER, city="Bengaluru", limit=20)
        self.assertEqual(st_wide, 200, res_wide)
        self.assertEqual(
            set(m["id"] for m in res_wide["feed"]),
            {"pg_pers_root", "pg_ok_nearby", "pg_ok_campus", "pg_ok_foryou", "pg_ok_10km"},
        )

    def test_03_postgres_boundaries_missing_and_invalid_coords_and_fallback(self):
        # Missing location
        st_req, body_req, _ = self._request("/api/feed?circle=nearby", token=TOKEN_VIEWER)
        self.assertEqual(st_req, 200)
        self.assertTrue(body_req["location_required"])
        self.assertEqual(body_req["feed"], [])

        # Query-string coordinates forbidden
        st_qs, body_qs, _ = self._request("/api/feed?circle=nearby&lat=12.97&lon=77.59", token=TOKEN_VIEWER)
        self.assertEqual(st_qs, 400)
        self.assertEqual(body_qs.get("code"), "LOCATION_IN_BODY_REQUIRED")

        # Invalid body coordinates rejected
        for bad_lat, bad_lon, bad_acc in ((91.0, 0.0, 10), (0.0, 181.0, 10), ("nan", 77.5, 10), (12.9, 77.5, 9999)):
            st_bad, body_bad, _ = self._nearby(token=TOKEN_VIEWER, lat=bad_lat, lon=bad_lon, accuracy=bad_acc)
            self.assertEqual(st_bad, 400, body_bad)
            self.assertEqual(body_bad.get("code"), "INVALID_LOCATION")

        conn = server.get_db()
        try:
            _seed(conn, "pg_near", coords=HERE, created_at=_ts(1))
            _seed(conn, "pg_far_100", coords=FAR_100KM, circle="nearby", created_at=_ts(2))
            _seed(conn, "pg_no_coords", coords=None, city="Bengaluru", created_at=_ts(3))
            _seed(conn, "pg_city_other", coords=None, city="Mumbai", created_at=_ts(4))
            _seed(conn, "pg_half_null", coords=None, city="Bengaluru", created_at=_ts(5))
            conn.execute("UPDATE posts SET location_lon = 77.595 WHERE id = 'pg_half_null'")
            _seed(conn, "pg_invalid_stored", coords=None, city="Bengaluru", created_at=_ts(6))
            conn.execute("UPDATE posts SET location_lat = 95.0, location_lon = 77.595 WHERE id = 'pg_invalid_stored'")
            _seed(conn, "pg_blocked_author", coords=HERE, user_id=UID_BLOCKED, handle="near_blocked", created_at=_ts(7))
            _seed(conn, "pg_blocker_author", coords=HERE, user_id=UID_BLOCKER, handle="near_blocker", created_at=_ts(8))
            _seed(conn, "pg_hidden", coords=HERE, moderation_status="hidden", created_at=_ts(9))
            _seed(conn, "pg_private", coords=HERE, is_private=1, created_at=_ts(10))
            conn.commit()
        finally:
            conn.close()

        # Trusted proxy city fills short page with uncoord & half-null Bengaluru posts only
        st, res, hdrs = self._nearby(token=TOKEN_VIEWER, city="Bengaluru", limit=10)
        self.assertEqual(st, 200, res)
        self.assertEqual(hdrs.get("Cache-Control"), "private, no-store")
        ids = [m["id"] for m in res["feed"]]
        self.assertEqual(ids, ["pg_near", "pg_half_null", "pg_no_coords"])
        by_id = {m["id"]: m for m in res["feed"]}
        self.assertEqual(by_id["pg_near"]["location_scope"], "radius")
        self.assertEqual(by_id["pg_no_coords"]["location_scope"], "city")
        self.assertEqual(by_id["pg_no_coords"]["distance_bucket"], "Same city")

        # Without trusted proxy allowlist, city fallback is disabled completely
        os.environ.pop("KANDID_TRUSTED_PROXY_CIDRS", None)
        st_untrusted, res_untrusted, _ = self._nearby(token=TOKEN_VIEWER, city="Bengaluru", limit=10)
        self.assertEqual(st_untrusted, 200)
        self.assertEqual([m["id"] for m in res_untrusted["feed"]], ["pg_near"])

    def test_04_postgres_cursor_pagination_handler_isolation_and_midwalk_updates(self):
        conn = server.get_db()
        try:
            for idx in range(7):
                _seed(conn, f"pg_page_{idx}", coords=HERE, created_at=_ts(10 + idx * 2))
                _seed(conn, f"pg_comm_noise_{idx}", coords=HERE, circle="nearby", primary_community_id=COMM_PUBLIC, created_at=_ts(11 + idx * 2))
            _seed(conn, "pg_page_far", coords=DELHI, circle="nearby", created_at=_ts(99))
            conn.commit()
        finally:
            conn.close()

        seen, pages = self._walk_nearby(token=TOKEN_VIEWER, limit=2)
        expected = [f"pg_page_{idx}" for idx in range(6, -1, -1)]
        self.assertEqual(seen, expected)
        self.assertEqual(len(pages), 4)

        # Forged legacy / bad cursors cannot widen eligibility or bypass filters
        for forged in (
            _ts(99),
            "tampered!!",
            nearby_geo.encode_nearby_cursor({"v": "v0", "m": "radius", "t": 2, "d": 0.0, "ts": _ts(99), "id": "x"}),
        ):
            st_f, res_f, _ = self._nearby(token=TOKEN_VIEWER, cursor=forged, limit=2)
            self.assertEqual(st_f, 200)
            self.assertEqual([m["id"] for m in res_f["feed"]], ["pg_page_6", "pg_page_5"])

        # Mid-walk deletion removes deleted row from subsequent page
        st_1, page_1, _ = self._nearby(token=TOKEN_VIEWER, limit=2)
        self.assertEqual(st_1, 200)
        self.assertEqual([m["id"] for m in page_1["feed"]], ["pg_page_6", "pg_page_5"])
        conn = server.get_db()
        try:
            conn.execute("DELETE FROM posts WHERE id = 'pg_page_4'")
            conn.commit()
        finally:
            conn.close()
        st_2, page_2, _ = self._nearby(token=TOKEN_VIEWER, cursor=page_1["next_cursor"], limit=2)
        self.assertEqual(st_2, 200)
        self.assertEqual([m["id"] for m in page_2["feed"]], ["pg_page_3", "pg_page_2"])

        # Sequential GET after POST must not inherit prior _nearby_location_body
        st_get, res_get, _ = self._request("/api/feed?circle=nearby", token=TOKEN_VIEWER)
        self.assertEqual(st_get, 200)
        self.assertTrue(res_get["location_required"])
        self.assertEqual(res_get["feed"], [])

    def test_05_postgres_private_coordinates_never_serialized_across_endpoints(self):
        with patch("server.save_base64_image", return_value="/uploads/pg_priv_geo.png"):
            st_cap, body_cap, _ = self._request(
                "/api/moments/capture",
                token=TOKEN_AUTHOR,
                method="POST",
                body={
                    "mainImg": "data:image/png;base64,A",
                    "pipImg": "data:image/png;base64,B",
                    "circle": "foryou",
                    "caption": "Privacy check post",
                    "locationCity": "Bengaluru",
                    "locationCoords": f"{HERE[0]},{HERE[1]}",
                    "locationAccuracy": 15,
                },
            )
            self.assertEqual(st_cap, 201, body_cap)
            personal_id = body_cap["post"]["id"]

            st_comm, body_comm, _ = self._request(
                "/api/moments/capture",
                token=TOKEN_AUTHOR,
                method="POST",
                body={
                    "mainImg": "data:image/png;base64,A",
                    "pipImg": "data:image/png;base64,B",
                    "circle": "community",
                    "primary_community_id": COMM_PUBLIC,
                    "caption": "Community privacy post",
                    "locationCity": "Bengaluru",
                    "locationCoords": f"{HERE[0]},{HERE[1]}",
                    "locationAccuracy": 15,
                },
            )
            self.assertEqual(st_comm, 201, body_comm)
            comm_post_id = body_comm["post"]["id"]

        conn = server.get_db()
        try:
            conn.execute(
                "INSERT INTO moment_clusters (id, cluster_type, originating_context, originator_moment_id, originator_user_id, community_id, drop_id, visibility, status) "
                "VALUES ('cls_pg_priv', 'context', 'Quad', ?, ?, '', '', 'public', 'active')",
                (personal_id, UID_AUTHOR),
            )
            conn.execute("UPDATE posts SET cluster_id = 'cls_pg_priv' WHERE id = ?", (personal_id,))
            conn.commit()
        finally:
            conn.close()

        endpoints = [
            ("capture_personal", (st_cap, body_cap)),
            ("capture_community", (st_comm, body_comm)),
            ("nearby", self._nearby(token=TOKEN_VIEWER)[:2]),
            ("foryou", self._request("/api/feed?circle=all", token=TOKEN_VIEWER)[:2]),
            ("moment_detail", self._request(f"/api/moment/{personal_id}", token=TOKEN_VIEWER)[:2]),
            ("cluster_detail", self._request("/api/cluster/cls_pg_priv", token=TOKEN_VIEWER)[:2]),
            ("me", self._request("/api/me", token=TOKEN_AUTHOR)[:2]),
            ("me_memories", self._request("/api/me/memories", token=TOKEN_AUTHOR)[:2]),
            ("user_profile", self._request("/api/user/profile?handle=near_author", token=TOKEN_VIEWER)[:2]),
            ("public_feed", self._request("/api/community/public-feed?view=moments", token=TOKEN_VIEWER)[:2]),
            ("public_pulse", self._request("/api/community/public-feed?view=pulse", token=TOKEN_VIEWER)[:2]),
            ("community_pulse", self._request(f"/api/community/pulse?community={COMM_PUBLIC}", token=TOKEN_VIEWER)[:2]),
            ("search", self._request("/api/search?q=Privacy", token=TOKEN_VIEWER)[:2]),
        ]
        for label, (status, payload) in endpoints:
            self.assertIn(status, (200, 201), f"{label} returned {status}: {payload}")
        by_label = {label: payload for label, (_st, payload) in endpoints}
        self.assertIn(personal_id, [m["id"] for m in by_label["nearby"]["feed"]])
        self.assertNotIn(comm_post_id, [m["id"] for m in by_label["nearby"]["feed"]])
        for label, (_status, payload) in endpoints:
            serialized = json.dumps(payload)
            for forbidden in ("location_coords", "location_lat", "location_lon", "location_accuracy", "12.972", "77.595"):
                self.assertNotIn(forbidden, serialized, f"{forbidden} leaked in {label}")

    @staticmethod
    def _load_migration_module():
        script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts", "migrate_posts_geo_index.py")
        spec = importlib.util.spec_from_file_location("migrate_posts_geo_index", script_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod, script_path

    def test_06_postgres_bounded_backfill_concurrency_partial_and_real_compat(self):
        # 1. Seed 550 eligible rows (> 500 cap), 3 malformed, 2 partial, and 1 already-complete row.
        conn = server.get_db()
        try:
            for idx in range(550):
                pid = f"pg_cap_{idx:04d}"
                _seed(conn, pid, coords=None, created_at=_ts(idx % 60))
                conn.execute(
                    "UPDATE posts SET location_coords = ? WHERE id = ?",
                    (f"{12.9716 + (idx % 20) * 0.0001:.6f},{77.5946 + (idx % 20) * 0.0001:.6f}", pid),
                )
            for m_idx in range(3):
                pid = f"pg_zmal_{m_idx}"
                _seed(conn, pid, coords=None, created_at=_ts(m_idx))
                conn.execute("UPDATE posts SET location_coords = 'not-coords' WHERE id = ?", (pid,))
            # Partial coordinates with stored location_coords should be repaired cleanly.
            _seed(conn, "pg_zpart_lat", coords=None, created_at=_ts(1))
            conn.execute("UPDATE posts SET location_coords = '12.972500,77.595500', location_lat = NULL, location_lon = 77.5955 WHERE id = 'pg_zpart_lat'")
            _seed(conn, "pg_zpart_lon", coords=None, created_at=_ts(2))
            conn.execute("UPDATE posts SET location_coords = '12.972600,77.595600', location_lat = 12.9726, location_lon = NULL WHERE id = 'pg_zpart_lon'")
            # Partial without stored location_coords must NOT invent coordinates.
            _seed(conn, "pg_zpart_nocoord", coords=None, created_at=_ts(3))
            conn.execute("UPDATE posts SET location_coords = '', location_lat = 12.9727, location_lon = NULL WHERE id = 'pg_zpart_nocoord'")
            # Already-complete row must NOT be rewritten even if legacy location_coords differs.
            _seed(conn, "pg_zcomplete", coords=(10.1111, 20.2222), created_at=_ts(4))
            conn.execute("UPDATE posts SET location_coords = '12.979900,77.599900' WHERE id = 'pg_zcomplete'")
            conn.commit()
        finally:
            conn.close()

        # Pass 1 via init_db(): bounded to 500 examined rows in chunks of 100.
        stats1 = server._backfill_posts_geo_pg(self._dsn)
        self.assertEqual(stats1["examined"], 500)
        self.assertEqual(stats1["updated"], 500)
        self.assertEqual(stats1["chunks"], 5)

        conn = server.get_db()
        try:
            cap_done = conn.execute("SELECT COUNT(*) FROM posts WHERE id LIKE 'pg_cap_%' AND location_lat IS NOT NULL AND location_lon IS NOT NULL").fetchone()[0]
            self.assertEqual(cap_done, 500)
        finally:
            conn.close()

        # Pass 2 finishes remaining 50 valid rows + 2 partials, skips/marks 3 malformed & leaves no-coord partial and complete intact.
        stats2 = server._backfill_posts_geo_pg(self._dsn)
        self.assertEqual(stats2["examined"], 55)
        self.assertEqual(stats2["updated"], 52)
        self.assertEqual(stats2["unparseable"], 3)
        stats3 = server._backfill_posts_geo_pg(self._dsn)
        self.assertEqual(stats3, {"examined": 0, "updated": 0, "unparseable": 0, "chunks": 0})
        conn = server.get_db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts WHERE id LIKE 'pg_cap_%' AND location_lat IS NOT NULL AND location_lon IS NOT NULL").fetchone()[0], 550)
            p_lat = conn.execute("SELECT location_lat, location_lon FROM posts WHERE id = 'pg_zpart_lat'").fetchone()
            p_lon = conn.execute("SELECT location_lat, location_lon FROM posts WHERE id = 'pg_zpart_lon'").fetchone()
            p_nc = conn.execute("SELECT location_lat, location_lon FROM posts WHERE id = 'pg_zpart_nocoord'").fetchone()
            p_cmp = conn.execute("SELECT location_lat, location_lon FROM posts WHERE id = 'pg_zcomplete'").fetchone()
            p_mal = conn.execute("SELECT location_lat, location_lon, location_coords, location_geo_status FROM posts WHERE id = 'pg_zmal_0'").fetchone()
            self.assertAlmostEqual(p_lat[0], 12.9725, places=6)
            self.assertAlmostEqual(p_lat[1], 77.5955, places=6)
            self.assertAlmostEqual(p_lon[0], 12.9726, places=6)
            self.assertAlmostEqual(p_lon[1], 77.5956, places=6)
            self.assertAlmostEqual(p_nc[0], 12.9727, places=6)
            self.assertIsNone(p_nc[1])
            self.assertAlmostEqual(p_cmp[0], 10.1111, places=6)
            self.assertAlmostEqual(p_cmp[1], 20.2222, places=6)
            self.assertIsNone(p_mal[0])
            self.assertIsNone(p_mal[1])
            self.assertEqual(p_mal[2], "not-coords")
            self.assertEqual(p_mal[3], "unparseable")
        finally:
            conn.close()

        # 2. Interrupted backfill recovery & concurrent SKIP LOCKED workers.
        conn = server.get_db()
        try:
            conn.execute("DELETE FROM posts")
            for idx in range(250):
                pid = f"pg_conc_{idx:04d}"
                _seed(conn, pid, coords=None, created_at=_ts(idx % 60))
                conn.execute("UPDATE posts SET location_coords = '12.972012,77.595034' WHERE id = ?", (pid,))
            conn.commit()
        finally:
            conn.close()

        def fail_chunk_2(chunk_num, rows, updates, raw_conn):
            if chunk_num == 2:
                raise RuntimeError("simulated interruption on chunk 2")

        with self.assertRaises(RuntimeError):
            server._backfill_posts_geo_pg(self._dsn, limit=250, chunk_size=100, per_chunk_hook=fail_chunk_2)

        conn = server.get_db()
        try:
            # Chunk 1 stayed committed cleanly despite Chunk 2 rollback.
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts WHERE location_lat IS NOT NULL").fetchone()[0], 100)
        finally:
            conn.close()

        worker_stats = []
        worker_errors = []

        def run_worker():
            try:
                worker_stats.append(server._backfill_posts_geo_pg(self._dsn, limit=250, chunk_size=25))
            except BaseException as exc:
                worker_errors.append(exc)

        threads = [threading.Thread(target=run_worker) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        self.assertEqual(worker_errors, [])
        conn = server.get_db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts WHERE location_lat IS NOT NULL").fetchone()[0], 250)
        finally:
            conn.close()

        # 3. Existing PostgreSQL REAL (float4) columns preserved cleanly by init_db() & backfill.
        raw = server._create_raw_postgres_connection(self._dsn)
        try:
            raw.autocommit = True
            with raw.cursor() as cur:
                cur.execute(
                    "ALTER TABLE posts "
                    "ALTER COLUMN location_lat TYPE REAL, "
                    "ALTER COLUMN location_lon TYPE REAL, "
                    "ALTER COLUMN location_accuracy TYPE REAL"
                )
        finally:
            raw.close()

        try:
            server.init_db()
            conn = server.get_db()
            try:
                rows = conn.execute(
                    "SELECT column_name, data_type FROM information_schema.columns "
                    "WHERE table_name = 'posts' AND column_name IN ('location_lat', 'location_lon', 'location_accuracy')"
                ).fetchall()
                col_types = {r["column_name"]: r["data_type"] for r in rows}
                self.assertEqual(col_types["location_lat"], "real")
                self.assertEqual(col_types["location_lon"], "real")
                self.assertEqual(col_types["location_accuracy"], "real")
                conn.execute("DELETE FROM posts WHERE id LIKE 'pg_conc_%' AND id <> 'pg_conc_0000'")
                _seed(conn, "pg_real_ok", coords=None, created_at=_ts(200))
                conn.execute("UPDATE posts SET location_coords = '12.972012,77.595034' WHERE id = 'pg_real_ok'")
                conn.commit()
            finally:
                conn.close()

            server.init_db()
            st_real, res_real, _ = self._nearby(token=TOKEN_VIEWER, limit=10)
            self.assertEqual(st_real, 200, res_real)
            self.assertIn("pg_real_ok", [m["id"] for m in res_real["feed"]])
        finally:
            raw = server._create_raw_postgres_connection(self._dsn)
            try:
                raw.autocommit = True
                with raw.cursor() as cur:
                    cur.execute(
                        "ALTER TABLE posts "
                        "ALTER COLUMN location_lat TYPE DOUBLE PRECISION, "
                        "ALTER COLUMN location_lon TYPE DOUBLE PRECISION, "
                        "ALTER COLUMN location_accuracy TYPE DOUBLE PRECISION"
                    )
            finally:
                raw.close()

    def test_07_postgres_migration_script_concurrency_invalid_recovery_and_rolling_deploy(self):
        mig, script_path = self._load_migration_module()
        env = dict(os.environ, TEST_GEO_MIGRATION_DSN=self._dsn)

        # 1. Safety guard & CLI validation (no DSN exposure, target database check, confirm flag).
        self.assertEqual(mig.redact_dsn("postgresql://admin:supersecret@db.example.com:5432/prod"), "postgresql://db.example.com:5432/prod")
        secured = mig.enforce_secure_postgres_dsn("postgresql://u:pw@db.example.com:5432/prod")
        self.assertIn("sslmode=require", secured)
        # hostaddr & empty host override must NOT bypass TLS enforcement.
        secured_ha = mig.enforce_secure_postgres_dsn("postgresql://u:pw@localhost:5432/prod?hostaddr=203.0.113.10&sslmode=disable")
        self.assertIn("sslmode=require", secured_ha)
        self.assertNotIn("sslmode=disable", secured_ha)

        p_no_confirm = subprocess.run(
            [sys.executable, script_path, "--dsn-env", "TEST_GEO_MIGRATION_DSN", "--target-database", "postgres", "--target-host", self._target_host, "--apply"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p_no_confirm.returncode, 2)

        p_no_host = subprocess.run(
            [sys.executable, script_path, "--dsn-env", "TEST_GEO_MIGRATION_DSN", "--target-database", "postgres", "--apply", "--confirm-apply"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p_no_host.returncode, 2)

        p_mismatch = subprocess.run(
            [sys.executable, script_path, "--dsn-env", "TEST_GEO_MIGRATION_DSN", "--target-database", "wrong_db_name", "--target-host", self._target_host, "--verify-only"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p_mismatch.returncode, 1)

        # 2. Simulate pre-PR-#82 origin/main schema (no geo columns, no idx_posts_geo) + 1200 existing rows.
        raw = server._create_raw_postgres_connection(self._dsn)
        try:
            raw.autocommit = True
            with raw.cursor() as cur:
                cur.execute("DROP INDEX IF EXISTS idx_posts_geo")
                cur.execute(
                    "ALTER TABLE posts "
                    "DROP COLUMN IF EXISTS location_lat, "
                    "DROP COLUMN IF EXISTS location_lon, "
                    "DROP COLUMN IF EXISTS location_accuracy, "
                    "DROP COLUMN IF EXISTS location_geo_status"
                )
                for idx in range(1200):
                    cur.execute(
                        "INSERT INTO posts (id, user_id, author_name, author_handle, campus, main_img, pip_img, caption, circle, location_city, location_coords, is_private, moderation_status, created_at) "
                        "VALUES (%s, %s, 'Author', 'near_author', 'Central Campus', '/m.png', '/p.png', 'c', 'campus', 'Bengaluru', '12.972012,77.595034', 0, 'active', %s)",
                        (f"pg_roll_{idx:04d}", UID_AUTHOR, _ts(idx % 60)),
                    )
        finally:
            raw.close()

        # Verify-only must fail non-zero when geo columns / idx_posts_geo are missing.
        p_pre = subprocess.run(
            [sys.executable, script_path, "--dsn-env", "TEST_GEO_MIGRATION_DSN", "--target-database", "postgres", "--verify-only"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p_pre.returncode, 1, p_pre.stdout + p_pre.stderr)

        # Run concurrent readers and writers alongside standalone CONCURRENTLY migration.
        stop_rw = threading.Event()
        rw_errors = []
        rw_counts = {"reads": 0, "writes": 0}

        def concurrent_reader_writer():
            c = server._create_raw_postgres_connection(self._dsn)
            try:
                c.autocommit = True
                wcur = c.cursor()
                seq = 0
                while not stop_rw.is_set() and seq < 400:
                    wcur.execute("SELECT COUNT(*) FROM posts WHERE is_private = 0")
                    _ = wcur.fetchone()[0]
                    rw_counts["reads"] += 1
                    wcur.execute(
                        "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, circle, location_city, location_coords, moderation_status, created_at) "
                        "VALUES (%s, %s, 'Author', 'near_author', '/m.png', '/p.png', 'foryou', 'Bengaluru', '12.9720,77.5950', 'active', %s)",
                        (f"pg_live_w_{seq}", UID_AUTHOR, _ts(seq % 60)),
                    )
                    rw_counts["writes"] += 1
                    seq += 1
            except BaseException as exc:
                rw_errors.append(exc)
            finally:
                c.close()

        rw_thread = threading.Thread(target=concurrent_reader_writer)
        rw_thread.start()
        try:
            time.sleep(0.02)
            p_apply = subprocess.run(
                [sys.executable, script_path, "--dsn-env", "TEST_GEO_MIGRATION_DSN", "--target-database", "postgres", "--target-host", self._target_host, "--apply", "--confirm-apply"],
                env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_apply.returncode, 0, p_apply.stdout + p_apply.stderr)
        finally:
            stop_rw.set()
            rw_thread.join(timeout=15)

        self.assertEqual(rw_errors, [])
        self.assertGreater(rw_counts["reads"], 0)
        self.assertGreater(rw_counts["writes"], 0)
        apply_payload = json.loads(p_apply.stdout)
        self.assertTrue(apply_payload["ok"])
        self.assertTrue(apply_payload["index_valid"])

        # Re-running migration is idempotent (already_valid_noop).
        p_reapply = subprocess.run(
            [sys.executable, script_path, "--dsn-env", "TEST_GEO_MIGRATION_DSN", "--target-database", "postgres", "--target-host", self._target_host, "--apply", "--confirm-apply"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p_reapply.returncode, 0, p_reapply.stdout + p_reapply.stderr)
        self.assertEqual(json.loads(p_reapply.stdout)["actions"], ["already_valid_noop"])

        # 3. Simulate invalid index (indisvalid=false): verify-only fails non-zero, init_db() refuses silent skip,
        #    and migration script drops invalid index CONCURRENTLY and rebuilds valid one.
        raw = server._create_raw_postgres_connection(self._dsn)
        try:
            raw.autocommit = True
            with raw.cursor() as cur:
                cur.execute(
                    "UPDATE pg_index SET indisvalid = false "
                    "WHERE indexrelid = 'idx_posts_geo'::regclass"
                )
        finally:
            raw.close()

        p_invalid_verify = subprocess.run(
            [sys.executable, script_path, "--dsn-env", "TEST_GEO_MIGRATION_DSN", "--target-database", "postgres", "--verify-only"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p_invalid_verify.returncode, 1)

        # App startup (init_db) must NOT silently make invalid index look valid or run blocking DDL.
        server.init_db()
        p_still_invalid = subprocess.run(
            [sys.executable, script_path, "--dsn-env", "TEST_GEO_MIGRATION_DSN", "--target-database", "postgres", "--verify-only"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p_still_invalid.returncode, 1)

        p_recover = subprocess.run(
            [sys.executable, script_path, "--dsn-env", "TEST_GEO_MIGRATION_DSN", "--target-database", "postgres", "--target-host", self._target_host, "--apply", "--confirm-apply"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p_recover.returncode, 0, p_recover.stdout + p_recover.stderr)
        recover_payload = json.loads(p_recover.stdout)
        self.assertIn("dropped_invalid_index:idx_posts_geo", recover_payload["actions"])
        self.assertIn("created_index_concurrently:idx_posts_geo", recover_payload["actions"])
        self.assertTrue(recover_payload["index_valid"])

        # 4. Concurrent multi-worker init_db() after migration runs zero CREATE INDEX on posts and zero deadlocks.
        init_errors = []

        def concurrent_init():
            try:
                server.init_db()
            except BaseException as exc:
                init_errors.append(exc)

        init_threads = [threading.Thread(target=concurrent_init) for _ in range(4)]
        for t in init_threads:
            t.start()
        for t in init_threads:
            t.join(timeout=20)
        self.assertEqual(init_errors, [])

        # Confirm rolling-start steady-state _init_db_schema skips CREATE INDEX on posts when valid.
        executed_sql = []
        orig_pg_execute = server.PostgresCursorWrapper.execute

        def trace_execute(cur_self, sql, params=None):
            executed_sql.append(" ".join(str(sql).split()))
            return orig_pg_execute(cur_self, sql, params)

        server.PostgresCursorWrapper.execute = trace_execute
        try:
            server.init_db()
        finally:
            server.PostgresCursorWrapper.execute = orig_pg_execute

        post_idx_ddl = [
            s for s in executed_sql
            if "CREATE INDEX" in s and ("idx_posts_search" in s or "idx_posts_feed_cursor" in s or "idx_posts_geo" in s)
        ]
        self.assertEqual(post_idx_ddl, [], f"Unexpected CREATE INDEX on steady-state PG boot: {post_idx_ddl}")

        # 5. Populated table missing idx_posts_geo does not run blocking CREATE INDEX in init_db();
        #    explicit migration restores valid idx_posts_geo CONCURRENTLY.
        raw = server._create_raw_postgres_connection(self._dsn)
        try:
            raw.autocommit = True
            with raw.cursor() as cur:
                cur.execute("DROP INDEX IF EXISTS idx_posts_geo")
        finally:
            raw.close()

        executed_missing = []
        server.PostgresCursorWrapper.execute = lambda cur_self, sql, params=None: (
            executed_missing.append(" ".join(str(sql).split())),
            orig_pg_execute(cur_self, sql, params),
        )[1]
        try:
            server.init_db()
        finally:
            server.PostgresCursorWrapper.execute = orig_pg_execute
        self.assertEqual(
            [s for s in executed_missing if "CREATE INDEX" in s and "idx_posts_geo" in s],
            [],
        )
        p_rebuild = subprocess.run(
            [sys.executable, script_path, "--dsn-env", "TEST_GEO_MIGRATION_DSN", "--target-database", "postgres", "--target-host", self._target_host, "--apply", "--confirm-apply"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(p_rebuild.returncode, 0, p_rebuild.stdout + p_rebuild.stderr)
        self.assertTrue(json.loads(p_rebuild.stdout)["index_valid"])

    def test_08_postgres_backfill_starvation_recovery_concurrent_and_interrupted(self):
        # 1. Seed 600 malformed early rows (> 500 budget) lexically BEFORE 120 valid rows + 1 partial malformed + 1 already-valid row.
        conn = server.get_db()
        try:
            malformed_samples = ("not-coords", "999,999", "12.97", "nan,77.59")
            for idx in range(600):
                pid = f"pg_a_bad_{idx:04d}"
                _seed(conn, pid, coords=None, created_at=_ts(idx % 60))
                conn.execute(
                    "UPDATE posts SET location_coords = ? WHERE id = ?",
                    (malformed_samples[idx % len(malformed_samples)], pid),
                )
            _seed(conn, "pg_b_bad_part", coords=None, created_at=_ts(5))
            conn.execute(
                "UPDATE posts SET location_coords = 'invalid-partial', location_lat = 12.9711, location_lon = NULL WHERE id = 'pg_b_bad_part'"
            )
            for idx in range(120):
                pid = f"pg_c_ok_{idx:04d}"
                _seed(conn, pid, coords=None, created_at=_ts(idx % 60))
                conn.execute(
                    "UPDATE posts SET location_coords = ? WHERE id = ?",
                    (f"{12.9716 + (idx % 10) * 0.0001:.6f},{77.5946 + (idx % 10) * 0.0001:.6f}", pid),
                )
            _seed(conn, "pg_d_existing", coords=(10.2222, 20.3333), created_at=_ts(10))
            conn.execute("UPDATE posts SET location_coords = '12.9800,77.6000' WHERE id = 'pg_d_existing'")
            conn.commit()
        finally:
            conn.close()

        # Startup/Pass 1: bounded 500-row budget marks first 500 early malformed rows unparseable without inventing or erasing data.
        s1 = server._backfill_posts_geo_pg(self._dsn)
        self.assertEqual(s1, {"examined": 500, "updated": 0, "unparseable": 500, "chunks": 5})

        conn = server.get_db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts WHERE location_geo_status = 'unparseable'").fetchone()[0], 500)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts WHERE id LIKE 'pg_c_ok_%' AND location_lat IS NOT NULL").fetchone()[0], 0)
            row0 = conn.execute("SELECT location_lat, location_lon, location_coords, location_geo_status FROM posts WHERE id = 'pg_a_bad_0000'").fetchone()
            self.assertIsNone(row0[0])
            self.assertIsNone(row0[1])
            self.assertEqual(row0[2], "not-coords")
            self.assertEqual(row0[3], "unparseable")
        finally:
            conn.close()

        # Pass 2: skips first 500, processes remaining 101 malformed + all 120 later valid rows in chunks of 100.
        s2 = server._backfill_posts_geo_pg(self._dsn)
        self.assertEqual(s2, {"examined": 221, "updated": 120, "unparseable": 101, "chunks": 3})

        # Pass 3: completely converged no-op.
        s3 = server._backfill_posts_geo_pg(self._dsn)
        self.assertEqual(s3, {"examined": 0, "updated": 0, "unparseable": 0, "chunks": 0})

        conn = server.get_db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts WHERE id LIKE 'pg_c_ok_%' AND location_lat IS NOT NULL AND location_lon IS NOT NULL").fetchone()[0], 120)
            b_part = conn.execute("SELECT location_lat, location_lon, location_coords, location_geo_status FROM posts WHERE id = 'pg_b_bad_part'").fetchone()
            self.assertAlmostEqual(b_part[0], 12.9711, places=6)
            self.assertIsNone(b_part[1])
            self.assertEqual(b_part[2], "invalid-partial")
            self.assertEqual(b_part[3], "unparseable")
            d_ex = conn.execute("SELECT location_lat, location_lon FROM posts WHERE id = 'pg_d_existing'").fetchone()
            self.assertAlmostEqual(d_ex[0], 10.2222, places=6)
            self.assertAlmostEqual(d_ex[1], 20.3333, places=6)
        finally:
            conn.close()

        # 2. Interrupted chunk rollback + retry + 3 concurrent SKIP LOCKED workers over mixed malformed & valid rows.
        conn = server.get_db()
        try:
            conn.execute("DELETE FROM posts")
            for idx in range(180):
                pid = f"pg_mix_bad_{idx:04d}"
                _seed(conn, pid, coords=None, created_at=_ts(idx % 60))
                conn.execute("UPDATE posts SET location_coords = 'bad-coord' WHERE id = ?", (pid,))
            for idx in range(120):
                pid = f"pg_mix_ok_{idx:04d}"
                _seed(conn, pid, coords=None, created_at=_ts(idx % 60))
                conn.execute("UPDATE posts SET location_coords = '12.972012,77.595034' WHERE id = ?", (pid,))
            conn.commit()
        finally:
            conn.close()

        def fail_chunk_2(chunk_num, rows, updates, raw_conn):
            if chunk_num == 2:
                raise RuntimeError("simulated interruption on chunk 2")

        with self.assertRaises(RuntimeError):
            server._backfill_posts_geo_pg(self._dsn, limit=300, chunk_size=100, per_chunk_hook=fail_chunk_2)

        conn = server.get_db()
        try:
            # Chunk 1 marked 100 malformed rows atomically; chunk 2 rolled back cleanly.
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts WHERE location_geo_status = 'unparseable'").fetchone()[0], 100)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts WHERE location_lat IS NOT NULL").fetchone()[0], 0)
        finally:
            conn.close()

        worker_errors = []

        def worker():
            try:
                server._backfill_posts_geo_pg(self._dsn, limit=300, chunk_size=25)
            except BaseException as exc:
                worker_errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        self.assertEqual(worker_errors, [])
        conn = server.get_db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts WHERE location_geo_status = 'unparseable'").fetchone()[0], 180)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts WHERE id LIKE 'pg_mix_ok_%' AND location_lat IS NOT NULL AND location_lon IS NOT NULL").fetchone()[0], 120)
        finally:
            conn.close()

    def test_09_postgres_migration_target_server_identity_guards(self):
        mig, script_path = self._load_migration_module()
        initdb_bin, pg_ctl_bin = self._resolve_pg_binaries()
        if not initdb_bin or not pg_ctl_bin:
            raise unittest.SkipTest("initdb/pg_ctl required for TCP endpoint identity verification")

        # Start an isolated local PostgreSQL TCP server (127.0.0.1:<port>) with pre-PR-#82 posts schema.
        tcp_dir = tempfile.mkdtemp(prefix="kandid_mig_tcp_")
        tcp_pgdata = os.path.join(tcp_dir, "pgdata")
        tcp_sock = os.path.join(tcp_dir, "sock")
        tcp_log = os.path.join(tcp_dir, "postgres.log")
        os.makedirs(tcp_sock, exist_ok=True)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            tcp_port = s.getsockname()[1]

        subprocess.run(
            [initdb_bin, "-D", tcp_pgdata, "-U", "postgres", "-A", "trust", "--encoding=UTF8", "--no-locale"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        subprocess.run(
            [pg_ctl_bin, "-D", tcp_pgdata, "-l", tcp_log, "-o", f"-k {tcp_sock} -h 127.0.0.1 -p {tcp_port} -F", "-w", "start"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        try:
            tcp_dsn = f"postgresql://postgres:secret_pw@127.0.0.1:{tcp_port}/postgres"
            raw = server._create_raw_postgres_connection(tcp_dsn)
            try:
                raw.autocommit = True
                with raw.cursor() as cur:
                    cur.execute("CREATE TABLE posts (id TEXT PRIMARY KEY, location_coords TEXT DEFAULT '')")
            finally:
                raw.close()

            env_tcp = dict(os.environ, TEST_TCP_MIG_DSN=tcp_dsn)

            # A. Verify-only with matching identity reports missing schema read-only (no DDL changes).
            p_vo = subprocess.run(
                [sys.executable, script_path, "--dsn-env", "TEST_TCP_MIG_DSN", "--target-database", "postgres", "--target-host", "127.0.0.1", "--target-port", str(tcp_port), "--verify-only"],
                env=env_tcp, capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_vo.returncode, 1, p_vo.stdout + p_vo.stderr)
            self.assertNotIn("secret_pw", p_vo.stdout + p_vo.stderr)

            # B. Matching database / wrong host fails closed without DDL.
            for bad_host in ("127.0.0.2", "wrong-server.invalid"):
                p_bad_host = subprocess.run(
                    [sys.executable, script_path, "--dsn-env", "TEST_TCP_MIG_DSN", "--target-database", "postgres", "--target-host", bad_host, "--apply", "--confirm-apply"],
                    env=env_tcp, capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_bad_host.returncode, 1, p_bad_host.stdout + p_bad_host.stderr)
                self.assertNotIn("secret_pw", p_bad_host.stdout + p_bad_host.stderr)

            # C. Wrong database / matching host fails closed without DDL.
            p_bad_db = subprocess.run(
                [sys.executable, script_path, "--dsn-env", "TEST_TCP_MIG_DSN", "--target-database", "wrong_db", "--target-host", "127.0.0.1", "--apply", "--confirm-apply"],
                env=env_tcp, capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_bad_db.returncode, 1, p_bad_db.stdout + p_bad_db.stderr)
            self.assertNotIn("secret_pw", p_bad_db.stdout + p_bad_db.stderr)

            # D. Matching database / matching host / wrong port fails closed without DDL.
            wrong_port = tcp_port + 1 if tcp_port < 65000 else tcp_port - 1
            p_bad_port = subprocess.run(
                [sys.executable, script_path, "--dsn-env", "TEST_TCP_MIG_DSN", "--target-database", "postgres", "--target-host", f"127.0.0.1:{wrong_port}", "--apply", "--confirm-apply"],
                env=env_tcp, capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_bad_port.returncode, 1, p_bad_port.stdout + p_bad_port.stderr)

            # E. Confirm no columns/index were created during rejected runs.
            raw = server._create_raw_postgres_connection(tcp_dsn)
            try:
                with raw.cursor() as cur:
                    cur.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'posts'")
                    self.assertEqual({r[0] for r in cur.fetchall()}, {"id", "location_coords"})
            finally:
                raw.close()

            # F. Unavailable identity fails closed: TCP expectation against Unix socket & null SQL server_addr.
            p_unix_vs_tcp = subprocess.run(
                [sys.executable, script_path, "--dsn-env", "TEST_GEO_MIGRATION_DSN", "--target-database", "postgres", "--target-host", "127.0.0.1", "--apply", "--confirm-apply"],
                env=dict(os.environ, TEST_GEO_MIGRATION_DSN=self._dsn), capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_unix_vs_tcp.returncode, 1, p_unix_vs_tcp.stdout + p_unix_vs_tcp.stderr)

            p_bad_sock = subprocess.run(
                [sys.executable, script_path, "--dsn-env", "TEST_GEO_MIGRATION_DSN", "--target-database", "postgres", "--target-host", "/nonexistent/pg/sock", "--apply", "--confirm-apply"],
                env=dict(os.environ, TEST_GEO_MIGRATION_DSN=self._dsn), capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_bad_sock.returncode, 1, p_bad_sock.stdout + p_bad_sock.stderr)

            class _UnavailableIdentityCursor:
                def __init__(self):
                    self._q = ""
                def execute(self, sql, params=None):
                    self._q = sql
                def fetchone(self):
                    if "inet_server_addr" in self._q:
                        return ("postgres", "public", None, None, None, None)
                    return ("posts",)
                def fetchall(self):
                    return []
                def close(self):
                    pass

            class _UnavailableIdentityConn:
                autocommit = True
                def get_dsn_parameters(self):
                    return {"host": "127.0.0.1", "port": "5432", "dbname": "postgres"}
                def cursor(self):
                    return _UnavailableIdentityCursor()
                def close(self):
                    pass

            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                mig.run_migration(
                    "postgresql://postgres@127.0.0.1:5432/postgres",
                    target_database="postgres",
                    target_host="127.0.0.1",
                    apply=True,
                    confirm_apply=True,
                    connect_fn=lambda _dsn: _UnavailableIdentityConn(),
                )

            # G. Matching database + matching TCP host + port succeeds, builds CONCURRENTLY, and redacts secret.
            p_ok = subprocess.run(
                [sys.executable, script_path, "--dsn-env", "TEST_TCP_MIG_DSN", "--target-database", "postgres", "--target-host", "127.0.0.1", "--target-port", str(tcp_port), "--apply", "--confirm-apply"],
                env=env_tcp, capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)
            self.assertNotIn("secret_pw", p_ok.stdout + p_ok.stderr)
            ok_payload = json.loads(p_ok.stdout)
            self.assertTrue(ok_payload["ok"])
            self.assertTrue(ok_payload["index_valid"])
            self.assertEqual(ok_payload["server"]["transport"], "tcp")
            self.assertEqual(ok_payload["server"]["server_addr"], "127.0.0.1")
            self.assertEqual(ok_payload["server"]["server_port"], tcp_port)

            p_vo_after = subprocess.run(
                [sys.executable, script_path, "--dsn-env", "TEST_TCP_MIG_DSN", "--target-database", "postgres", "--target-host", "127.0.0.1", "--verify-only"],
                env=env_tcp, capture_output=True, text=True, check=False,
            )
            self.assertEqual(p_vo_after.returncode, 0, p_vo_after.stdout + p_vo_after.stderr)
            self.assertTrue(json.loads(p_vo_after.stdout)["ok"])
        finally:
            subprocess.run(
                [pg_ctl_bin, "-D", tcp_pgdata, "-m", "immediate", "stop"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False,
            )
            shutil.rmtree(tcp_dir, ignore_errors=True)

    @contextlib.contextmanager
    def _temp_pg_cluster(self, *, ssl_cert=None, ssl_key=None):
        initdb_bin, pg_ctl_bin = self._resolve_pg_binaries()
        if not initdb_bin or not pg_ctl_bin:
            raise unittest.SkipTest("initdb/pg_ctl required for PostgreSQL migration tests")
        tmp_dir = tempfile.mkdtemp(prefix="kandid_mig_pg_")
        pgdata = os.path.join(tmp_dir, "pgdata")
        sock_dir = os.path.join(tmp_dir, "sock")
        log_path = os.path.join(tmp_dir, "postgres.log")
        os.makedirs(sock_dir, exist_ok=True)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        try:
            subprocess.run(
                [initdb_bin, "-D", pgdata, "-U", "postgres", "-A", "trust", "--encoding=UTF8", "--no-locale"],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            )
            if ssl_cert and ssl_key:
                shutil.copy(ssl_key, os.path.join(pgdata, "server.key"))
                shutil.copy(ssl_cert, os.path.join(pgdata, "server.crt"))
                os.chmod(os.path.join(pgdata, "server.key"), 0o600)
                with open(os.path.join(pgdata, "postgresql.conf"), "a", encoding="utf-8") as cfg:
                    cfg.write("\nssl = on\nssl_cert_file = 'server.crt'\nssl_key_file = 'server.key'\n")
            subprocess.run(
                [pg_ctl_bin, "-D", pgdata, "-l", log_path, "-o", f"-k {sock_dir} -h 127.0.0.1 -p {port} -F", "-w", "start"],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            )
            yield tmp_dir, port
        finally:
            subprocess.run(
                [pg_ctl_bin, "-D", pgdata, "-m", "immediate", "stop"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False,
            )
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_09b_postgres_migration_neon_proxy_tls_and_identity_matrix(self):
        mig, script_path = self._load_migration_module()
        openssl_bin = shutil.which("openssl")
        if not openssl_bin:
            raise unittest.SkipTest("openssl required for TLS proxy identity verification")

        # 1. DSN/TLS parser & rewriter matrix (spaces/%20 preservation, triple-slash, ?host=, multi-host, service, sslmode).
        neon_host = "ep-icy-forest-123456.us-east-2.aws.neon.tech"
        sys_dsn = mig.enforce_secure_postgres_dsn(
            f"postgresql://app:p%40ss@{neon_host}/neondb?options=-c%20endpoint%3Dep-icy-forest-123456&sslrootcert=system"
        )
        self.assertIn("sslmode=verify-full", sys_dsn)
        self.assertNotIn("sslmode=require", sys_dsn)
        self.assertIn("options=-c%20endpoint%3Dep-icy-forest-123456", sys_dsn)
        self.assertNotIn("+", sys_dsn)

        plus_dsn = mig.enforce_secure_postgres_dsn(
            f"postgresql://app:pw@{neon_host}/neondb?options=-c%20application_name%3Da%2Bb"
        )
        self.assertEqual(mig._parse_dsn_params(plus_dsn)["options"], "-c application_name=a+b")

        triple_sys = mig.enforce_secure_postgres_dsn(
            f"postgresql:///neondb?host={neon_host}&sslrootcert=system"
        )
        self.assertTrue(triple_sys.startswith("postgresql:///neondb?"), triple_sys)
        self.assertIn("sslmode=verify-full", triple_sys)

        qhost_override = mig.enforce_secure_postgres_dsn(
            f"postgresql://app:pw@localhost/neondb?host={neon_host}&sslmode=disable"
        )
        self.assertIn("sslmode=require", qhost_override)
        self.assertNotIn("sslmode=disable", qhost_override)

        multihost_dsn = mig.enforce_secure_postgres_dsn(
            f"postgresql://app:pw@127.0.0.1:5432,{neon_host}:5432/neondb?sslmode=disable"
        )
        self.assertIn("sslmode=require", multihost_dsn)
        self.assertNotIn("sslmode=disable", multihost_dsn)

        self.assertEqual(
            mig.enforce_secure_postgres_dsn(f"postgresql://app:pw@{neon_host}/neondb?sslmode=verify-full&sslmode=disable"),
            f"postgresql://app:pw@{neon_host}/neondb?sslmode=verify-full",
        )
        self.assertEqual(
            mig.enforce_secure_postgres_dsn(f"postgresql://app:pw@{neon_host}/neondb?sslmode=disable&sslmode=prefer"),
            f"postgresql://app:pw@{neon_host}/neondb?sslmode=require",
        )
        self.assertEqual(
            mig.enforce_secure_postgres_dsn(f"host={neon_host} dbname=neondb options='-c endpoint=ep-icy' sslrootcert=system"),
            f"host={neon_host} dbname=neondb options='-c endpoint=ep-icy' sslrootcert=system sslmode=verify-full",
        )
        # Preserve valid percent-encoded credentials, IPv6 zone IDs, %2F Unix socket authority, and query ?user=a@b.
        valid_pct_creds = f"postgresql://app_user%2F1:s%23%2F%3F%40%25%3Apw@{neon_host}:5432/neondb?sslmode=verify-full"
        self.assertEqual(mig.redact_dsn(valid_pct_creds), f"postgresql://{neon_host}:5432/neondb")
        self.assertEqual(mig.enforce_secure_postgres_dsn(valid_pct_creds), valid_pct_creds)
        self.assertEqual(
            mig.redact_dsn(f"postgresql://app_user:secret_pw_123@[fe80::1%25en0]:5432/neondb"),
            "postgresql://fe80::1%en0:5432/neondb",
        )
        pct_sock_dsn = f"postgresql://app_user:secret_pw_123@%2Fvar%2Frun%2Fpostgresql:5432/neondb"
        self.assertEqual(mig.redact_dsn(pct_sock_dsn), "postgresql:///var/run/postgresql:5432/neondb")
        self.assertEqual(mig.enforce_secure_postgres_dsn(pct_sock_dsn), pct_sock_dsn)
        self.assertEqual(
            mig.enforce_secure_postgres_dsn(f"postgresql://{neon_host}/neondb?user=alice@example.com"),
            f"postgresql://{neon_host}/neondb?user=alice%40example.com&sslmode=require",
        )
        self.assertEqual(
            mig.redact_dsn(f"postgresql://{neon_host}/neondb?user=alice@example.com"),
            f"postgresql://{neon_host}/neondb",
        )

        # Reject service-only DSNs, invalid/empty sslmode, unbalanced conninfo quotes, bad ports, malformed schemes,
        # bad percent-encoding, multi-@ authority, arbitrary KV options, and unencoded URI secrets.
        malformed_secret_dsns = (
            "postgresql://app_user:secret_pw_123#frag@ep-icy.neon.tech/neondb",
            "postgresql://app_user:12345#frag@ep-icy.neon.tech/neondb",
            "postgresql://app_user:secret_pw_123/slash@ep-icy.neon.tech/neondb",
            "postgresql://app_user:12345/slash@ep-icy.neon.tech/neondb",
            "postgresql://app_user:secret_pw_123?x=1@ep-icy.neon.tech/neondb",
            "postgresql://app_user:12345?x=1@ep-icy.neon.tech/neondb",
            "postgresql://app_user:12345?user=1@ep-icy.neon.tech/neondb",
            "postgresql://app_user:secret_pw_123%ZZ@ep-icy.neon.tech/neondb",
            "postgresql://app_user:secret_pw_123%2@ep-icy.neon.tech/neondb",
            "postgresql://app_user:secret_pw_123%@ep-icy.neon.tech/neondb",
            "postgresql://app_user:secret_pw_123@ep-icy.neon.tech/neondb?options=-c%ZZ",
            "postgresql://app_user:part1@secret_pw_123@ep-icy.neon.tech/neondb",
            "postgresql://app_user@extra:secret_pw_123@ep-icy.neon.tech/neondb",
            "postgresql:app_user:secret_pw_123@ep-icy.neon.tech/neondb?sslmode=disable",
            "postgres:app_user:secret_pw_123@ep-icy.neon.tech/neondb?sslmode=disable",
            "postgresql:/app_user:secret_pw_123@ep-icy.neon.tech/neondb",
            "postgresql:////app_user:secret_pw_123@ep-icy.neon.tech/neondb",
            "mysql://app_user:secret_pw_123@ep-icy.neon.tech/neondb",
            f"postgresql://app_user:secret_pw_123@{neon_host}:abc/neondb",
            f"postgresql://app_user:secret_pw_123@{neon_host}:0/neondb",
            f"postgresql://app_user:secret_pw_123@{neon_host}:-1/neondb",
            f"postgresql://app_user:secret_pw_123@{neon_host}:65536/neondb",
            f"postgresql://app_user:secret_pw_123@{neon_host}:/neondb",
            f"postgresql://app_user:secret_pw_123@{neon_host}/neondb?port=badport",
            f"postgresql://app_user:secret_pw_123@{neon_host}/neondb?x=1",
            "postgresql://app_user:secret_pw_123@[::1]:abc/neondb",
            "postgresql://app_user:secret_pw_123@[::1]:0/neondb",
            "postgresql://app_user:secret_pw_123@[::1]:-5/neondb",
            "postgresql://app_user:secret_pw_123@[::1]:65536/neondb",
            "postgresql://app_user:secret_pw_123@[127.0.0.1]/neondb",
            "postgresql://app_user:secret_pw_123@[localhost]/neondb",
            "postgresql://app_user:secret_pw_123@[%2Ftmp]/neondb",
            "postgresql://app_user:secret_pw_123@evil%2Fhost/neondb",
            "postgresql://app_user:secret_pw_123@localhost/neondb?sslmode=require@evil",
        )
        for bad_uri in malformed_secret_dsns:
            with self.subTest(malformed_uri=bad_uri):
                red = mig.redact_dsn(bad_uri)
                self.assertEqual(red, "postgresql://<redacted>")
                self.assertNotIn("secret_pw_123", red)
                self.assertNotIn("12345", red)
                self.assertNotIn("app_user", red)
                with self.assertRaises(ValueError) as ctx:
                    mig.enforce_secure_postgres_dsn(bad_uri)
                self.assertNotIn("secret_pw_123", str(ctx.exception))
                self.assertNotIn("12345", str(ctx.exception))
                self.assertNotIn("app_user", str(ctx.exception))

        # KV conninfo with non-numeric/out-of-range ports or unknown options/bare tokens must reject & redact cleanly.
        for bad_kv in (
            f"host={neon_host} port=abc password=secret_pw_123 dbname=neondb",
            f"host={neon_host} port=0 password=secret_pw_123 dbname=neondb",
            f"host={neon_host} port=70000 password=secret_pw_123 dbname=neondb",
            f"host={neon_host} secret_pw_123=1 dbname=neondb",
            f"host={neon_host} dbname=neondb secret_pw_123",
        ):
            self.assertEqual(mig.redact_dsn(bad_kv), "postgresql://<redacted>")
            with self.assertRaises(ValueError) as ctx:
                mig.enforce_secure_postgres_dsn(bad_kv)
            self.assertNotIn("secret_pw_123", str(ctx.exception))

        for bad_dsn in (
            "service=kandid_neon dbname=neondb",
            "postgresql:///neondb?service=kandid_neon",
            f"postgresql://app:pw@{neon_host}/neondb?sslmode=bogus",
            f"postgresql://app:pw@{neon_host}/neondb?sslmode=",
            f"host='{neon_host} dbname=neondb",
            f"postgresql://app:pw@{neon_host}/neondb?bareflag",
        ):
            with self.subTest(bad_dsn=bad_dsn):
                with self.assertRaises(ValueError):
                    mig.enforce_secure_postgres_dsn(bad_dsn)

        # 2. Spin up real TLS-enabled PostgreSQL TCP server with SAN DNS:localhost only (no IP SAN)
        #    so trusted CA + wrong hostname (@127.0.0.1) can be tested alongside wrong CA.
        tls_prep = tempfile.mkdtemp(prefix="kandid_mig_certs_")
        try:
            cert_key = os.path.join(tls_prep, "server.key")
            cert_crt = os.path.join(tls_prep, "server.crt")
            wrong_key = os.path.join(tls_prep, "wrong.key")
            wrong_crt = os.path.join(tls_prep, "wrong.crt")
            for k, c, cn, san in (
                (cert_key, cert_crt, "localhost", "subjectAltName=DNS:localhost"),
                (wrong_key, wrong_crt, "wrong.invalid", "subjectAltName=DNS:wrong.invalid"),
            ):
                subprocess.run(
                    [
                        openssl_bin, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-keyout", k, "-out", c, "-days", "1",
                        "-subj", f"/CN={cn}", "-addext", san,
                    ],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                )

            with self._temp_pg_cluster(ssl_cert=cert_crt, ssl_key=cert_key) as (_tls_dir, tls_port):
                su_dsn = f"postgresql://postgres@localhost:{tls_port}/postgres?sslmode=verify-full&sslrootcert={cert_crt}"
                raw_su = server._create_raw_postgres_connection(su_dsn)
                try:
                    raw_su.autocommit = True
                    with raw_su.cursor() as cur:
                        cur.execute("CREATE DATABASE neondb")
                        cur.execute("CREATE ROLE app_migrator LOGIN PASSWORD 'pw'")
                        cur.execute('CREATE ROLE sock_migrator LOGIN PASSWORD \'pw\' IN ROLE pg_read_all_settings')
                        cur.execute('CREATE ROLE "alice@example.com" LOGIN PASSWORD \'pw\'')
                finally:
                    raw_su.close()

                neondb_su = f"postgresql://postgres@localhost:{tls_port}/neondb?sslmode=verify-full&sslrootcert={cert_crt}"
                raw_nd = server._create_raw_postgres_connection(neondb_su)
                try:
                    raw_nd.autocommit = True
                    with raw_nd.cursor() as cur:
                        cur.execute(
                            "CREATE TABLE posts ("
                            "id TEXT PRIMARY KEY, "
                            "location_coords TEXT DEFAULT '', "
                            "location_lat DOUBLE PRECISION DEFAULT NULL, "
                            "location_lon DOUBLE PRECISION DEFAULT NULL, "
                            "location_accuracy DOUBLE PRECISION DEFAULT NULL, "
                            "location_geo_status TEXT DEFAULT '')"
                        )
                        cur.execute("ALTER TABLE posts OWNER TO app_migrator")
                        cur.execute("GRANT CREATE ON SCHEMA public TO app_migrator")
                        cur.execute('GRANT SELECT ON posts TO sock_migrator, "alice@example.com"')
                finally:
                    raw_nd.close()

                # A. Untrusted CA cert AND trusted-CA hostname mismatch (@127.0.0.1 vs DNS:localhost) fail verify-full.
                with self.assertRaises(Exception):
                    mig.run_migration(
                        f"postgresql://app_migrator:pw@localhost:{tls_port}/neondb?sslmode=verify-full&sslrootcert={wrong_crt}",
                        target_database="neondb", target_host="localhost", target_port=tls_port, apply=False,
                    )
                with self.assertRaises(Exception):
                    mig.run_migration(
                        f"postgresql://app_migrator:pw@127.0.0.1:{tls_port}/neondb?sslmode=verify-full&sslrootcert={cert_crt}",
                        target_database="neondb", target_host="127.0.0.1", target_port=tls_port, apply=False,
                    )

                class _ProxyServerAddrCursor:
                    def __init__(self, inner):
                        self._inner = inner
                        self._last_sql = ""
                    def execute(self, sql, params=None):
                        self._last_sql = str(sql)
                        return self._inner.execute(sql, params)
                    def fetchone(self):
                        row = self._inner.fetchone()
                        if row and "inet_server_addr" in self._last_sql:
                            return (row[0], row[1], "169.254.254.254", 5432, row[4], row[5])
                        return row
                    def fetchall(self):
                        return self._inner.fetchall()
                    def close(self):
                        return self._inner.close()

                class _ProxyServerAddrConn:
                    def __init__(self, real_conn):
                        self._real = real_conn
                        self.info = real_conn.info
                    @property
                    def autocommit(self):
                        return self._real.autocommit
                    @autocommit.setter
                    def autocommit(self, val):
                        self._real.autocommit = val
                    def fileno(self):
                        return self._real.fileno()
                    def get_dsn_parameters(self):
                        return self._real.get_dsn_parameters()
                    def cursor(self):
                        return _ProxyServerAddrCursor(self._real.cursor())
                    def close(self):
                        return self._real.close()

                # B. Real libpq env override checks (PGSSLMODE, PGHOSTADDR, PGOPTIONS, PGHOST).
                clean_pg_env = {k: os.environ.get(k) for k in ("PGSSLMODE", "PGHOSTADDR", "PGOPTIONS", "PGHOST", "PGSERVICE")}
                vf_dsn = f"postgresql://app_migrator:pw@localhost:{tls_port}/neondb?sslmode=verify-full&sslrootcert={cert_crt}"
                try:
                    os.environ["PGSSLMODE"] = "disable"
                    # Without explicit sslmode=verify-full, PGSSLMODE=disable results in unencrypted local conn -> rejected by proxy guard.
                    with self.assertRaisesRegex(RuntimeError, "verify-full"):
                        mig.run_migration(
                            f"postgresql://app_migrator:secret_pw_123@localhost:{tls_port}/neondb",
                            target_database="neondb", target_host="localhost", target_port=tls_port, apply=False,
                            connect_fn=lambda d: _ProxyServerAddrConn(server._create_raw_postgres_connection(d)),
                            resolve_fn=lambda _h: {ipaddress.ip_address("127.0.0.1")},
                        )
                    # On remote DSNs, enforce_secure_postgres_dsn overrides PGSSLMODE=disable with sslmode=require -> still rejected on proxy.
                    self.assertIn("sslmode=require", mig.enforce_secure_postgres_dsn(f"postgresql://u:pw@{neon_host}/neondb"))
                    # PGSSLMODE=disable + explicit sslmode=verify-full preserves verify-full and overrides env.
                    pre_res = mig.run_migration(
                        vf_dsn, target_database="neondb", target_host="localhost", target_port=tls_port, apply=False,
                        connect_fn=lambda d: _ProxyServerAddrConn(server._create_raw_postgres_connection(d)),
                        resolve_fn=lambda _h: {ipaddress.ip_address("127.0.0.1")},
                    )
                    self.assertFalse(pre_res["ok"])
                    self.assertEqual(pre_res["server"]["transport"], "tls_proxy")
                    os.environ.pop("PGSSLMODE", None)

                    # PGHOSTADDR set in environment is observed via libpq get_dsn_parameters() and rejected.
                    os.environ["PGHOSTADDR"] = "127.0.0.1"
                    with self.assertRaisesRegex(RuntimeError, "hostaddr override is forbidden"):
                        mig.run_migration(
                            vf_dsn, target_database="neondb", target_host="localhost", target_port=tls_port, apply=False,
                            connect_fn=lambda d: _ProxyServerAddrConn(server._create_raw_postgres_connection(d)),
                        )
                    os.environ.pop("PGHOSTADDR", None)

                    # PGOPTIONS="-capplication_name=audit" flows through real libpq get_dsn_parameters()["options"].
                    os.environ["PGOPTIONS"] = "-capplication_name=audit"
                    pgopt_seen = []
                    def _capture_pgopt(d):
                        c = _ProxyServerAddrConn(server._create_raw_postgres_connection(d))
                        pgopt_seen.append(c.get_dsn_parameters().get("options", ""))
                        return c
                    ok_app_opt = mig.run_migration(
                        vf_dsn, target_database="neondb", target_host="localhost", target_port=tls_port, apply=False,
                        connect_fn=_capture_pgopt,
                        resolve_fn=lambda _h: {ipaddress.ip_address("127.0.0.1")},
                    )
                    self.assertFalse(ok_app_opt["ok"])
                    self.assertEqual(pgopt_seen, ["-capplication_name=audit"])
                    os.environ.pop("PGOPTIONS", None)

                    # PGSERVICE without explicit host fails closed; PGHOST=neon_host forces TLS on hostless DSNs.
                    os.environ.pop("PGHOST", None)
                    os.environ["PGSERVICE"] = "kandid_neon"
                    with self.assertRaises(ValueError):
                        mig.enforce_secure_postgres_dsn("dbname=neondb")
                    os.environ.pop("PGSERVICE", None)
                    os.environ["PGHOST"] = neon_host
                    self.assertIn("sslmode=require", mig.enforce_secure_postgres_dsn("service=kandid_neon"))
                    self.assertIn("sslmode=require", mig.enforce_secure_postgres_dsn("postgresql:///neondb"))
                    os.environ.pop("PGHOST", None)
                finally:
                    for k, val in clean_pg_env.items():
                        if val is None:
                            os.environ.pop(k, None)
                        else:
                            os.environ[k] = val

                # Reject sslmode=require and verify-ca when proxy reports 169.254.254.254, then succeed on verify-full.
                with self.assertRaisesRegex(RuntimeError, "verify-full"):
                    mig.run_migration(
                        f"postgresql://app_migrator:pw@localhost:{tls_port}/neondb?sslmode=require",
                        target_database="neondb", target_host="localhost", target_port=tls_port,
                        apply=True, confirm_apply=True,
                        connect_fn=lambda d: _ProxyServerAddrConn(server._create_raw_postgres_connection(d)),
                    )
                with self.assertRaisesRegex(RuntimeError, "verify-full"):
                    mig.run_migration(
                        f"postgresql://app_migrator:pw@localhost:{tls_port}/neondb?sslmode=verify-ca&sslrootcert={cert_crt}",
                        target_database="neondb", target_host="localhost", target_port=tls_port,
                        apply=True, confirm_apply=True,
                        connect_fn=lambda d: _ProxyServerAddrConn(server._create_raw_postgres_connection(d)),
                    )

                apply_res = mig.run_migration(
                    vf_dsn, target_database="neondb", target_host="localhost", target_port=tls_port,
                    apply=True, confirm_apply=True,
                    connect_fn=lambda d: _ProxyServerAddrConn(server._create_raw_postgres_connection(d)),
                    resolve_fn=lambda _h: {ipaddress.ip_address("127.0.0.1")},
                )
                self.assertTrue(apply_res["ok"])
                self.assertTrue(apply_res["index_valid"])
                self.assertEqual(apply_res["actions"], ["created_index_concurrently:idx_posts_geo"])

                # Real triple-slash URI entering needs_rewrite=True passed directly to real psycopg2.connect() + run_migration(verify-only).
                raw_triple_rewrite = (
                    f"postgresql:///neondb?host=localhost&port={tls_port}"
                    f"&user=app_migrator&password=pw&sslrootcert={cert_crt}&sslmode=disable&sslmode=verify-full"
                )
                rewritten_triple = mig.enforce_secure_postgres_dsn(raw_triple_rewrite)
                self.assertNotEqual(rewritten_triple, raw_triple_rewrite)
                self.assertTrue(rewritten_triple.startswith("postgresql:///neondb?"), rewritten_triple)
                self.assertTrue(rewritten_triple.endswith("sslmode=verify-full"))
                import psycopg2 as _real_psycopg2
                real_triple_conn = _real_psycopg2.connect(rewritten_triple)
                try:
                    self.assertTrue(real_triple_conn.info.ssl_in_use)
                    real_params = real_triple_conn.get_dsn_parameters()
                    self.assertEqual(real_params.get("sslmode"), "verify-full")
                    self.assertEqual(real_params.get("host"), "localhost")
                    with real_triple_conn.cursor() as tcur:
                        tcur.execute("SELECT current_database(), host(inet_server_addr())")
                        self.assertEqual(tcur.fetchone(), ("neondb", "127.0.0.1"))
                finally:
                    real_triple_conn.close()

                # Certificate verification actually enforces cert_crt on the rewritten triple-slash DSN (wrong_crt fails).
                bad_triple = mig.enforce_secure_postgres_dsn(
                    f"postgresql:///neondb?host=localhost&port={tls_port}"
                    f"&user=app_migrator&password=pw&sslrootcert={wrong_crt}&sslmode=disable&sslmode=verify-full"
                )
                with self.assertRaises(_real_psycopg2.OperationalError):
                    _real_psycopg2.connect(bad_triple)

                triple_res = mig.run_migration(
                    raw_triple_rewrite,
                    target_database="neondb", target_host="localhost", target_port=tls_port, apply=False,
                    resolve_fn=lambda _h: {ipaddress.ip_address("127.0.0.1")},
                )
                self.assertTrue(triple_res["ok"])
                self.assertEqual(triple_res["database"], "neondb")
                self.assertEqual(triple_res["server"]["transport"], "tcp")
                self.assertEqual(triple_res["server"]["server_addr"], "127.0.0.1")

                # On local host=localhost, trailing sslmode=require yields require, which still fails closed on proxied 169.254.254.254.
                with self.assertRaisesRegex(RuntimeError, "verify-full"):
                    mig.run_migration(
                        f"postgresql:///neondb?host=localhost&port={tls_port}&user=app_migrator&password=pw&sslrootcert={cert_crt}&sslmode=verify-full&sslmode=require",
                        target_database="neondb", target_host="localhost", target_port=tls_port, apply=False,
                        connect_fn=lambda d: _ProxyServerAddrConn(server._create_raw_postgres_connection(d)),
                    )

                # Real libpq behavior for ?sslmode=require&sslrootcert=system: must reject weak require with system CA.
                req_sys_dsn = f"postgresql://app_migrator:pw@localhost:{tls_port}/neondb?sslmode=require&sslrootcert=system"
                rewritten_req_sys = mig.enforce_secure_postgres_dsn(req_sys_dsn)
                self.assertIn("sslmode=require", rewritten_req_sys)
                with self.assertRaisesRegex(_real_psycopg2.OperationalError, "verify-full"):
                    mig.run_migration(
                        req_sys_dsn, target_database="neondb", target_host="localhost", target_port=tls_port, apply=False,
                    )

                direct_res = mig.run_migration(
                    f"host=localhost port={tls_port} dbname=neondb user=app_migrator password=pw sslmode=verify-full sslrootcert={cert_crt}",
                    target_database="neondb", target_host="localhost", target_port=tls_port, apply=False,
                    resolve_fn=lambda _h: {ipaddress.ip_address("127.0.0.1")},
                )
                self.assertTrue(direct_res["ok"])
                self.assertEqual(direct_res["server"]["transport"], "tcp")

                # Real libpq coverage for valid %2F Unix socket URI authority and query ?user=alice@example.com.
                tls_sock_dir = os.path.join(_tls_dir, "sock")
                enc_sock_uri = (
                    f"postgresql://app_migrator:secret_pw_123@{urllib.parse.quote(tls_sock_dir, safe='')}:{tls_port}/neondb"
                )
                self.assertEqual(mig.redact_dsn(enc_sock_uri), f"postgresql://{tls_sock_dir}:{tls_port}/neondb")
                secured_sock_uri = mig.enforce_secure_postgres_dsn(enc_sock_uri)
                sock_conn = _real_psycopg2.connect(secured_sock_uri)
                try:
                    with sock_conn.cursor() as scur:
                        scur.execute("SELECT current_database(), inet_server_addr()")
                        self.assertEqual(scur.fetchone(), ("neondb", None))
                finally:
                    sock_conn.close()
                sock_res = mig.run_migration(
                    f"postgresql://sock_migrator:secret_pw_123@{urllib.parse.quote(tls_sock_dir, safe='')}:{tls_port}/neondb",
                    target_database="neondb", target_host=tls_sock_dir, target_port=tls_port, apply=False,
                )
                self.assertTrue(sock_res["ok"])
                self.assertEqual(sock_res["server"]["transport"], "unix")
                self.assertEqual(sock_res["server"]["server_host"], os.path.realpath(tls_sock_dir))

                q_at_uri = (
                    f"postgresql://localhost:{tls_port}/neondb"
                    f"?user=alice@example.com&password=pw&sslrootcert={cert_crt}&sslmode=disable&sslmode=verify-full"
                )
                secured_q_at = mig.enforce_secure_postgres_dsn(q_at_uri)
                self.assertNotEqual(secured_q_at, q_at_uri)
                q_at_conn = _real_psycopg2.connect(secured_q_at)
                try:
                    self.assertTrue(q_at_conn.info.ssl_in_use)
                    with q_at_conn.cursor() as qcur:
                        qcur.execute("SELECT current_user, current_database()")
                        self.assertEqual(qcur.fetchone(), ("alice@example.com", "neondb"))
                finally:
                    q_at_conn.close()
                q_at_res = mig.run_migration(
                    q_at_uri,
                    target_database="neondb", target_host="localhost", target_port=tls_port, apply=False,
                    resolve_fn=lambda _h: {ipaddress.ip_address("127.0.0.1")},
                )
                self.assertTrue(q_at_res["ok"])

                # CLI subprocess secret redaction on success JSON (--verify-only) and failure JSON/stderr
                # (malformed URIs, percent-escapes, multi-@, scheme missing //, unknown KV keys, real driver failures).
                env_secret = dict(
                    os.environ,
                    TEST_TLS_CLI_DSN=f"postgresql://secret_user_123:secret_pw_123@localhost:{tls_port}/neondb?sslmode=verify-full&sslrootcert={cert_crt}",
                    TEST_REAL_ROLE_FAIL_DSN=f"postgresql://secret_user_123:secret_pw_123@localhost:{tls_port}/neondb?sslmode=verify-full&sslrootcert={cert_crt}",
                    TEST_REAL_REQ_SYS_DSN=f"postgresql://secret_user_123:secret_pw_123@localhost:{tls_port}/neondb?sslmode=require&sslrootcert=system",
                    TEST_BAD_KV_DSN="host=ep-icy-forest-123456.us-east-2.aws.neon.tech password=secret_pw_123 dbname='unterminated",
                    TEST_BAD_KV_OPT_DSN="host=ep-icy-forest-123456.us-east-2.aws.neon.tech secret_pw_123=1 dbname=neondb",
                    TEST_POOLER_CLI_DSN=f"postgresql://secret_user_123:secret_pw_123@localhost:{tls_port}/neondb?sslmode=verify-full&sslrootcert={cert_crt}",
                    TEST_BAD_HASH_DSN="postgresql://secret_user_123:secret_pw_123#frag@ep-icy.neon.tech/neondb",
                    TEST_BAD_SLASH_DSN="postgresql://secret_user_123:secret_pw_123/slash@ep-icy.neon.tech/neondb",
                    TEST_BAD_QMARK_DSN="postgresql://secret_user_123:secret_pw_123?x=1@ep-icy.neon.tech/neondb",
                    TEST_BAD_PORT_DSN=f"postgresql://secret_user_123:secret_pw_123@{neon_host}:99999/neondb",
                    TEST_BAD_PCT_HEX_DSN="postgresql://secret_user_123:secret_pw_123%ZZ@127.0.0.1:1/neondb?sslmode=require",
                    TEST_BAD_PCT_TRUNC_DSN="postgresql://secret_user_123:secret_pw_123%2@127.0.0.1:1/neondb?sslmode=require",
                    TEST_BAD_PCT_TRAIL_DSN="postgresql://secret_user_123:secret_pw_123%@127.0.0.1:1/neondb?sslmode=require",
                    TEST_BAD_MULTI_AT_DSN="postgresql://secret_user_123:part1@secret_pw_123@127.0.0.1:1/neondb?sslmode=require",
                    TEST_BAD_NO_SLASHES_DSN="postgresql:secret_user_123:secret_pw_123@127.0.0.1:1/neondb?sslmode=disable",
                    TEST_BAD_POSTGRES_NO_SLASH_DSN="postgres:secret_user_123:secret_pw_123@127.0.0.1:1/neondb?sslmode=disable",
                )
                env_secret_valid = dict(
                    env_secret,
                    TEST_TLS_OK_DSN=f"postgresql://app_migrator:secret_pw_123@localhost:{tls_port}/neondb?sslmode=verify-full&sslrootcert={cert_crt}",
                )
                p_cli_ok = subprocess.run(
                    [sys.executable, script_path, "--dsn-env", "TEST_TLS_OK_DSN", "--target-database", "neondb", "--target-host", "localhost", "--verify-only"],
                    env=env_secret_valid, capture_output=True, text=True, check=False,
                )
                self.assertEqual(p_cli_ok.returncode, 0, p_cli_ok.stdout + p_cli_ok.stderr)
                self.assertNotIn("secret_pw_123", p_cli_ok.stdout + p_cli_ok.stderr)
                ok_json = json.loads(p_cli_ok.stdout)
                self.assertTrue(ok_json["ok"])
                self.assertEqual(ok_json["target"], f"postgresql://localhost:{tls_port}/neondb")

                for env_key, args in (
                    ("TEST_TLS_OK_DSN", ["--dsn-env", "TEST_TLS_OK_DSN", "--target-database", "wrong_db", "--target-host", "localhost", "--verify-only"]),
                    ("TEST_REAL_ROLE_FAIL_DSN", ["--dsn-env", "TEST_REAL_ROLE_FAIL_DSN", "--target-database", "neondb", "--target-host", "localhost", "--verify-only"]),
                    ("TEST_REAL_REQ_SYS_DSN", ["--dsn-env", "TEST_REAL_REQ_SYS_DSN", "--target-database", "neondb", "--target-host", "localhost", "--verify-only"]),
                    ("TEST_BAD_KV_DSN", ["--dsn-env", "TEST_BAD_KV_DSN", "--target-database", "neondb", "--verify-only"]),
                    ("TEST_BAD_KV_OPT_DSN", ["--dsn-env", "TEST_BAD_KV_OPT_DSN", "--target-database", "neondb", "--verify-only"]),
                    ("TEST_POOLER_CLI_DSN", ["--dsn-env", "TEST_POOLER_CLI_DSN", "--target-database", "neondb", "--target-host", f"{neon_host.replace('.us-east', '-pooler.us-east')}", "--apply", "--confirm-apply"]),
                    ("TEST_BAD_HASH_DSN", ["--dsn-env", "TEST_BAD_HASH_DSN", "--target-database", "neondb", "--verify-only"]),
                    ("TEST_BAD_SLASH_DSN", ["--dsn-env", "TEST_BAD_SLASH_DSN", "--target-database", "neondb", "--verify-only"]),
                    ("TEST_BAD_QMARK_DSN", ["--dsn-env", "TEST_BAD_QMARK_DSN", "--target-database", "neondb", "--verify-only"]),
                    ("TEST_BAD_PORT_DSN", ["--dsn-env", "TEST_BAD_PORT_DSN", "--target-database", "neondb", "--verify-only"]),
                    ("TEST_BAD_PCT_HEX_DSN", ["--dsn-env", "TEST_BAD_PCT_HEX_DSN", "--target-database", "neondb", "--verify-only"]),
                    ("TEST_BAD_PCT_TRUNC_DSN", ["--dsn-env", "TEST_BAD_PCT_TRUNC_DSN", "--target-database", "neondb", "--verify-only"]),
                    ("TEST_BAD_PCT_TRAIL_DSN", ["--dsn-env", "TEST_BAD_PCT_TRAIL_DSN", "--target-database", "neondb", "--verify-only"]),
                    ("TEST_BAD_MULTI_AT_DSN", ["--dsn-env", "TEST_BAD_MULTI_AT_DSN", "--target-database", "neondb", "--verify-only"]),
                    ("TEST_BAD_NO_SLASHES_DSN", ["--dsn-env", "TEST_BAD_NO_SLASHES_DSN", "--target-database", "neondb", "--verify-only"]),
                    ("TEST_BAD_POSTGRES_NO_SLASH_DSN", ["--dsn-env", "TEST_BAD_POSTGRES_NO_SLASH_DSN", "--target-database", "neondb", "--verify-only"]),
                ):
                    with self.subTest(cli_failure=env_key):
                        proc = subprocess.run(
                            [sys.executable, script_path, *args],
                            env=env_secret_valid, capture_output=True, text=True, check=False,
                        )
                        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                        combined = proc.stdout + proc.stderr
                        self.assertNotIn("secret_pw_123", combined)
                        self.assertNotIn("secret_user_123", combined)
                        self.assertNotIn("Traceback", combined)
                        err_json = json.loads(proc.stderr)
                        self.assertFalse(err_json["ok"])
                        self.assertTrue(err_json["error"])
                        if env_key.startswith("TEST_BAD_"):
                            self.assertEqual(err_json["target"], "postgresql://<redacted>")

                # External/unexpected exception messages (e.g. raw psycopg2/OSError containing secrets) must never reach CLI stderr.
                for sim_exc in (
                    RuntimeError("FATAL: password authentication failed for user secret_user_123 password=secret_pw_123"),
                    OSError("could not connect: postgresql://secret_user_123:secret_pw_123@ep-icy.neon.tech/neondb"),
                ):
                    out_buf, err_buf = io.StringIO(), io.StringIO()
                    with patch.dict(os.environ, {"TEST_SIM_EXC_DSN": f"postgresql://secret_user_123:secret_pw_123@localhost:{tls_port}/neondb?sslmode=verify-full&sslrootcert={cert_crt}"}):
                        with patch.object(mig, "run_migration", side_effect=sim_exc):
                            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                                rc_sim = mig.main(["--dsn-env", "TEST_SIM_EXC_DSN", "--target-database", "neondb", "--verify-only"])
                    self.assertEqual(rc_sim, 1)
                    sim_out = out_buf.getvalue() + err_buf.getvalue()
                    self.assertNotIn("secret_pw_123", sim_out)
                    self.assertNotIn("secret_user_123", sim_out)
                    self.assertFalse(json.loads(err_buf.getvalue())["ok"])

                # Real AF_INET6 socket peer extraction test (kernel fd via dual-stack or loopback if supported).
                sock6 = None
                try:
                    srv6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
                    srv6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                    srv6.bind(("::1", 0))
                    srv6.listen(1)
                    p6 = srv6.getsockname()[1]
                    sock6 = socket.create_connection(("::1", p6))
                    acc6, _ = srv6.accept()
                    try:
                        self.assertEqual(mig._extract_socket_peer(sock6), ("::1", p6))
                    finally:
                        acc6.close()
                        srv6.close()
                except OSError:
                    pass
                finally:
                    if sock6 is not None:
                        sock6.close()
        finally:
            shutil.rmtree(tls_prep, ignore_errors=True)

        # 3. Full Neon proxy, endpoint options bypasses, IPv6, and identity failure matrix.
        def _fake_proxied_conn(
            *,
            db="neondb",
            host=neon_host,
            port="5432",
            hostaddr="",
            sslmode="verify-full",
            ssl_in_use=True,
            tls_protocol="TLSv1.3",
            options="",
            server_addr="169.254.254.254",
            server_port=5432,
            index_valid=True,
            omit_info=False,
        ):
            class _FakeCur:
                def __init__(self):
                    self._q = ""
                def execute(self, sql, params=None):
                    self._q = str(sql)
                def fetchone(self):
                    if "inet_server_addr" in self._q:
                        return (db, "public", server_addr, server_port, None, str(server_port) if server_port else None)
                    if "information_schema.tables" in self._q:
                        return ("posts",)
                    if "pg_index" in self._q:
                        return (index_valid,) if index_valid is not None else None
                    if "pg_try_advisory_lock" in self._q:
                        return (True,)
                    return (1,)
                def fetchall(self):
                    if "information_schema.columns" in self._q:
                        return [
                            ("location_accuracy", "double precision"),
                            ("location_geo_status", "text"),
                            ("location_lat", "double precision"),
                            ("location_lon", "double precision"),
                        ]
                    return []
                def close(self):
                    pass

            class _FakeConn:
                autocommit = True
                def __init__(self):
                    params = {"host": host, "hostaddr": hostaddr, "port": port, "sslmode": sslmode, "options": options, "dbname": db}
                    if not omit_info:
                        self.info = SimpleNamespace(
                            ssl_in_use=ssl_in_use,
                            ssl_attribute=lambda name: tls_protocol if name == "protocol" else None,
                            options=options,
                            dsn_parameters=params,
                        )
                    self._params = params
                def get_dsn_parameters(self):
                    return dict(self._params)
                def cursor(self):
                    return _FakeCur()
                def close(self):
                    pass

            return _FakeConn()

        neon_ips = {
            ipaddress.ip_address("3.14.15.92"),
            ipaddress.ip_address("18.216.10.20"),
            ipaddress.ip_address("2600:1f16::1"),
        }

        # 3a. Direct Neon endpoint, IPv4-mapped IPv6 peer, IPv6 proxy link-local fe80::1 + IPv6 peer, slug with "pooler".
        ok_neon = mig.run_migration(
            f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full&channel_binding=require",
            target_database="neondb", target_host=neon_host, apply=True, confirm_apply=True,
            connect_fn=lambda _d: _fake_proxied_conn(), resolve_fn=lambda _h: neon_ips, peer_fn=lambda _c: ("18.216.10.20", 5432),
        )
        self.assertTrue(ok_neon["ok"])
        self.assertEqual(ok_neon["server"]["neon_endpoint_id"], "ep-icy-forest-123456")
        self.assertFalse(ok_neon["server"]["neon_pooled"])

        ok_v6_proxy = mig.run_migration(
            f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full",
            target_database="neondb", target_host=neon_host, apply=False,
            connect_fn=lambda _d: _fake_proxied_conn(server_addr="fe80::1"),
            resolve_fn=lambda _h: neon_ips, peer_fn=lambda _c: ("2600:1f16::1", 5432),
        )
        self.assertTrue(ok_v6_proxy["ok"])
        self.assertEqual(ok_v6_proxy["server"]["peer_addr"], "2600:1f16::1")

        ok_mapped = mig.run_migration(
            f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full",
            target_database="neondb", target_host=neon_host, apply=False,
            connect_fn=lambda _d: _fake_proxied_conn(),
            resolve_fn=lambda _h: neon_ips, peer_fn=lambda _c: ("::ffff:3.14.15.92", 5432),
        )
        self.assertEqual(ok_mapped["server"]["peer_addr"], "3.14.15.92")

        slug_pooler_host = "ep-icy-pooler-123456.us-east-2.aws.neon.tech"
        ok_slug = mig.run_migration(
            f"postgresql://role:secret@{slug_pooler_host}/neondb?sslmode=verify-full",
            target_database="neondb", target_host=slug_pooler_host, apply=True, confirm_apply=True,
            connect_fn=lambda _d: _fake_proxied_conn(host=slug_pooler_host),
            resolve_fn=lambda _h: neon_ips, peer_fn=lambda _c: ("3.14.15.92", 5432),
        )
        self.assertFalse(ok_slug["server"]["neon_pooled"])

        # All equivalent endpoint option syntaxes pass with matching ID on --apply & --verify-only.
        for opt_fmt in (
            "endpoint=ep-icy-forest-123456",
            "-c endpoint=ep-icy-forest-123456",
            "-cendpoint=ep-icy-forest-123456",
            "--endpoint=ep-icy-forest-123456",
            "-C ENDPOINT=EP-ICY-FOREST-123456",
        ):
            with self.subTest(opt_fmt=opt_fmt):
                enc = urllib.parse.quote(opt_fmt, safe="=")
                res = mig.run_migration(
                    f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full&options={enc}",
                    target_database="neondb", target_host=neon_host, apply=True, confirm_apply=True,
                    connect_fn=lambda _d, o=opt_fmt: _fake_proxied_conn(options=o),
                    resolve_fn=lambda _h: neon_ips, peer_fn=lambda _c: ("3.14.15.92", 5432),
                )
                self.assertTrue(res["ok"])

        # 3b. Pooled endpoint (-pooler) rejected across host AND ALL endpoint option syntaxes on --apply.
        pooler_host = "ep-icy-forest-123456-pooler.us-east-2.aws.neon.tech"
        bare_neon_proxy = "us-east-2.aws.neon.tech"
        with self.assertRaisesRegex(RuntimeError, "pooled endpoint"):
            mig.run_migration(
                f"postgresql://role:secret@{pooler_host}/neondb?sslmode=verify-full",
                target_database="neondb", target_host=pooler_host, apply=True, confirm_apply=True,
                connect_fn=lambda _d: _fake_proxied_conn(host=pooler_host),
                resolve_fn=lambda _h: neon_ips, peer_fn=lambda _c: ("3.14.15.92", 5432),
            )
        for pooler_opt in (
            "endpoint=ep-icy-forest-123456-pooler",
            "-c endpoint=ep-icy-forest-123456-pooler",
            "-cendpoint=ep-icy-forest-123456-pooler",
            "--endpoint=ep-icy-forest-123456-pooler",
        ):
            with self.subTest(pooler_opt=pooler_opt):
                enc = urllib.parse.quote(pooler_opt, safe="=")
                # Against direct host: rejected as mismatch (not allowed on ep-icy-forest-123456).
                with self.assertRaisesRegex(RuntimeError, "endpoint option mismatch"):
                    mig.run_migration(
                        f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full&options={enc}",
                        target_database="neondb", target_host=neon_host, apply=True, confirm_apply=True,
                        connect_fn=lambda _d, o=pooler_opt: _fake_proxied_conn(options=o),
                        resolve_fn=lambda _h: neon_ips, peer_fn=lambda _c: ("3.14.15.92", 5432),
                    )
                # Against bare proxy host: strictly rejected by pooled endpoint guard on --apply.
                with self.assertRaisesRegex(RuntimeError, "pooled endpoint"):
                    mig.run_migration(
                        f"postgresql://role:secret@{bare_neon_proxy}/neondb?sslmode=verify-full&options={enc}",
                        target_database="neondb", target_host=bare_neon_proxy, apply=True, confirm_apply=True,
                        connect_fn=lambda _d, o=pooler_opt: _fake_proxied_conn(host=bare_neon_proxy, options=o),
                        resolve_fn=lambda _h: neon_ips, peer_fn=lambda _c: ("3.14.15.92", 5432),
                    )
        pooler_vo = mig.run_migration(
            f"postgresql://role:secret@{pooler_host}/neondb?sslmode=verify-full",
            target_database="neondb", target_host=pooler_host, apply=False,
            connect_fn=lambda _d: _fake_proxied_conn(host=pooler_host),
            resolve_fn=lambda _h: neon_ips, peer_fn=lambda _c: ("3.14.15.92", 5432),
        )
        self.assertTrue(pooler_vo["ok"])
        self.assertTrue(pooler_vo["server"]["neon_pooled"])

        # 3c. Reject wrong endpoint/options, multi-host, wrong db, hostaddr bypass, DNS/TLS/peer failures.
        failure_cases = [
            ("wrong_db", f"postgresql://role:secret@{neon_host}/stagingdb?sslmode=verify-full", neon_host, None,
             _fake_proxied_conn(db="stagingdb"), neon_ips, ("3.14.15.92", 5432), "Target database mismatch"),
            ("wrong_endpoint_host", "postgresql://role:secret@ep-staging-999.us-east-2.aws.neon.tech/neondb?sslmode=verify-full", neon_host, None,
             _fake_proxied_conn(host="ep-staging-999.us-east-2.aws.neon.tech"), neon_ips, ("3.14.15.92", 5432), "Target host mismatch"),
            ("multihost_conn_host", f"postgresql://role:secret@localhost,{neon_host}/neondb?sslmode=verify-full", neon_host, None,
             _fake_proxied_conn(host=f"localhost,{neon_host}"), neon_ips, ("3.14.15.92", 5432), "Target host mismatch"),
            ("hostaddr_bypass", f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full&hostaddr=3.14.15.92", neon_host, None,
             _fake_proxied_conn(hostaddr="3.14.15.92"), neon_ips, ("3.14.15.92", 5432), "hostaddr override is forbidden"),
            ("conflicting_opt_c_nospace", f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full&options=-cendpoint%3Dep-other-999", neon_host, None,
             _fake_proxied_conn(options="-cendpoint=ep-other-999"), neon_ips, ("3.14.15.92", 5432), "endpoint option mismatch"),
            ("conflicting_opt_long", f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full&options=--endpoint%3Dep-other-999", neon_host, None,
             _fake_proxied_conn(options="--endpoint=ep-other-999"), neon_ips, ("3.14.15.92", 5432), "endpoint option mismatch"),
            ("ambiguous_dup_opts", f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full&options=-c%20endpoint%3Dep-a%20--endpoint%3Dep-b", neon_host, None,
             _fake_proxied_conn(options="-c endpoint=ep-a --endpoint=ep-b"), neon_ips, ("3.14.15.92", 5432), "Ambiguous Neon endpoint"),
            ("empty_endpoint_opt", f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full&options=-cendpoint%3D", neon_host, None,
             _fake_proxied_conn(options="-cendpoint="), neon_ips, ("3.14.15.92", 5432), "Empty Neon endpoint"),
            ("malformed_endpoint_opt", f"postgresql://role:secret@{bare_neon_proxy}/neondb?sslmode=verify-full&options=--endpoint%3Dbad_id", bare_neon_proxy, None,
             _fake_proxied_conn(host=bare_neon_proxy, options="--endpoint=bad_id"), neon_ips, ("3.14.15.92", 5432), "Malformed Neon endpoint"),
            ("unclosed_opt_quote", f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full", neon_host, None,
             _fake_proxied_conn(options="-c 'endpoint=ep-a"), neon_ips, ("3.14.15.92", 5432), "Malformed PostgreSQL connection options"),
            ("ambiguous_neon_host", f"postgresql://role:secret@{bare_neon_proxy}/neondb?sslmode=verify-full", bare_neon_proxy, None,
             _fake_proxied_conn(host=bare_neon_proxy), neon_ips, ("3.14.15.92", 5432), "Ambiguous Neon endpoint identity"),
            ("wrong_proxy_port", f"postgresql://role:secret@{neon_host}:5433/neondb?sslmode=verify-full", f"{neon_host}:5433", None,
             _fake_proxied_conn(port="5433"), neon_ips, ("3.14.15.92", 5432), "port mismatch"),
            ("dns_changed_unexpected_peer", f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full", neon_host, None,
             _fake_proxied_conn(), {ipaddress.ip_address("198.51.100.1"), ipaddress.ip_address("198.51.100.2")}, ("3.14.15.92", 5432), "socket peer IP mismatch"),
            ("dns_empty", f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full", neon_host, None,
             _fake_proxied_conn(), set(), ("3.14.15.92", 5432), "no addresses resolved"),
            ("ip_literal_target_on_link_local", f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full", "169.254.254.254", None,
             _fake_proxied_conn(), neon_ips, ("3.14.15.92", 5432), "link-local"),
            ("link_local_peer_ip", f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full", neon_host, None,
             _fake_proxied_conn(), {ipaddress.ip_address("169.254.254.254")}, ("169.254.254.254", 5432), "Invalid client TCP socket peer"),
            ("missing_peer_info", f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full", neon_host, None,
             _fake_proxied_conn(), neon_ips, None, "peer address unavailable"),
            ("weak_sslmode_require", f"postgresql://role:secret@{neon_host}/neondb?sslmode=require", neon_host, None,
             _fake_proxied_conn(sslmode="require"), neon_ips, ("3.14.15.92", 5432), "verify-full"),
            ("weak_sslmode_verify_ca", f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-ca", neon_host, None,
             _fake_proxied_conn(sslmode="verify-ca"), neon_ips, ("3.14.15.92", 5432), "verify-full"),
            ("dup_sslmode_downgrade", f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full&sslmode=require", neon_host, None,
             _fake_proxied_conn(sslmode="require"), neon_ips, ("3.14.15.92", 5432), "verify-full"),
            ("ssl_not_in_use", f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full", neon_host, None,
             _fake_proxied_conn(ssl_in_use=False), neon_ips, ("3.14.15.92", 5432), "ssl_in_use"),
            ("missing_conn_info", f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full", neon_host, None,
             _fake_proxied_conn(omit_info=True), neon_ips, ("3.14.15.92", 5432), "ssl_in_use"),
            ("weak_tls_protocol", f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full", neon_host, None,
             _fake_proxied_conn(tls_protocol="TLSv1.1"), neon_ips, ("3.14.15.92", 5432), "below TLSv1.2"),
        ]
        for label, dsn_val, thost, tport, fconn, rips, pinfo, err_pat in failure_cases:
            with self.subTest(case=label):
                with self.assertRaisesRegex(RuntimeError, err_pat):
                    mig.run_migration(
                        dsn_val, target_database="neondb", target_host=thost, target_port=tport, apply=False,
                        connect_fn=lambda _d, c=fconn: c, resolve_fn=lambda _h, r=rips: r, peer_fn=lambda _c, p=pinfo: p,
                    )

        with self.assertRaises(ValueError):
            mig.run_migration(
                f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full",
                target_database="neondb", target_host=f"localhost,{neon_host}", apply=False,
                connect_fn=lambda _d: _fake_proxied_conn(),
            )

        def _raise_dns(_h):
            raise OSError("temporary failure in name resolution")
        with self.assertRaisesRegex(RuntimeError, "failed resolving"):
            mig.run_migration(
                f"postgresql://role:secret@{neon_host}/neondb?sslmode=verify-full",
                target_database="neondb", target_host=neon_host, apply=False,
                connect_fn=lambda _d: _fake_proxied_conn(), resolve_fn=_raise_dns, peer_fn=lambda _c: ("3.14.15.92", 5432),
            )

    def test_09c_postgres_pg_control_system_and_neon_guc_semantics(self):
        with self._temp_pg_cluster() as (_d, port):
            c_su = server._create_raw_postgres_connection(f"postgresql://postgres@127.0.0.1:{port}/postgres")
            try:
                c_su.autocommit = True
                with c_su.cursor() as cur:
                    cur.execute("CREATE DATABASE prod_db")
                    cur.execute("CREATE DATABASE branch_db")
                    cur.execute("CREATE ROLE least_priv LOGIN PASSWORD 'pw'")
            finally:
                c_su.close()

            sys_ids = []
            for dbname in ("prod_db", "branch_db"):
                conn = server._create_raw_postgres_connection(f"postgresql://least_priv:pw@127.0.0.1:{port}/{dbname}")
                try:
                    with conn.cursor() as cur:
                        cur.execute("SELECT system_identifier FROM pg_control_system()")
                        sys_ids.append(cur.fetchone()[0])
                        cur.execute("SELECT current_setting('neon.timeline_id', true)")
                        self.assertIsNone(cur.fetchone()[0])
                        cur.execute("SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()")
                        self.assertFalse(bool(cur.fetchone()[0]))
                finally:
                    conn.close()
            self.assertEqual(sys_ids[0], sys_ids[1])

    def test_52_rate_limit_ignores_spoofed_ip_headers_from_untrusted_peer(self):
        conn = server.get_db()
        try:
            _seed(conn, "p_rl_ok", coords=HERE, created_at=_ts(1))
            conn.commit()
        finally:
            conn.close()

        prev = os.environ.pop("KANDID_TRUSTED_PROXY_CIDRS", None)
        prev_mode = os.environ.pop("KANDID_PUBLIC_INGRESS_MODE", None)
        try:
            hit_429 = False
            for i in range(server.NEARBY_RATE_LIMIT_PER_CLIENT + 5):
                status, body, _ = self._request(
                    NEARBY_ENDPOINT,
                    method="POST",
                    body=_nearby_body(lat=12.0 + i * 0.05),
                    headers_extra={
                        "CF-Connecting-IP": f"198.51.100.{(i % 250) + 1}",
                        "X-Forwarded-For": f"203.0.113.{(i % 250) + 1}",
                    },
                )
                if status == 429:
                    hit_429 = True
                    self.assertEqual(body.get("code"), "NEARBY_RATE_LIMITED")
                    break
                self.assertEqual(status, 200, body)
            self.assertTrue(hit_429, "Untrusted spoofed IP headers bypassed per-client rate limit")
        finally:
            server.rate_limiter.buckets.clear()
            if prev is not None:
                os.environ["KANDID_TRUSTED_PROXY_CIDRS"] = prev
            if prev_mode is not None:
                os.environ["KANDID_PUBLIC_INGRESS_MODE"] = prev_mode

    def test_53_memories_detail_never_exposes_raw_coordinates(self):
        conn = server.get_db()
        try:
            _seed(conn, "m_mem_pub_root", coords=(12.972111, 77.595222), circle="campus", primary_community_id=COMM_PUBLIC, cluster_id="cls_mem_pub", created_at=_ts(1))
            _seed(conn, "m_mem_pub_persp", coords=(12.972333, 77.595444), circle="campus", primary_community_id=COMM_PUBLIC, cluster_id="cls_mem_pub", created_at=_ts(2))
            _seed(conn, "m_mem_priv_root", coords=(12.972555, 77.595666), circle="campus", primary_community_id=COMM_PRIVATE, created_at=_ts(3))
            conn.execute(
                "INSERT INTO moment_clusters (id, cluster_type, originator_moment_id, originator_user_id, community_id, drop_id, visibility, status) "
                "VALUES ('cls_mem_pub', 'context', 'm_mem_pub_root', ?, ?, '', 'public', 'active')",
                (UID_AUTHOR, COMM_PUBLIC),
            )
            conn.execute(
                "INSERT INTO moment_cluster_members (id, cluster_id, moment_id, user_id, participation_type) "
                "VALUES ('mcm_mem_p1', 'cls_mem_pub', 'm_mem_pub_persp', ?, 'perspective')",
                (UID_OTHER,),
            )
            conn.execute(
                "INSERT INTO collective_memories (id, campus, community_id, community_name, title, creator_id) "
                "VALUES ('mem_pub_1', 'Nearby Public Hub', ?, 'Nearby Public Hub', 'Public Memory', ?)",
                (COMM_PUBLIC, UID_AUTHOR),
            )
            conn.execute(
                "INSERT INTO collective_memories (id, campus, community_id, community_name, title, creator_id) "
                "VALUES ('mem_priv_1', 'Nearby Private Vault', ?, 'Nearby Private Vault', 'Private Memory', ?)",
                (COMM_PRIVATE, UID_AUTHOR),
            )
            conn.execute(
                "INSERT INTO collective_memory_moments (id, memory_id, moment_id, sort_order) "
                "VALUES ('cmm_1', 'mem_pub_1', 'm_mem_pub_root', 0)"
            )
            conn.execute(
                "INSERT INTO collective_memory_moments (id, memory_id, moment_id, sort_order) "
                "VALUES ('cmm_2', 'mem_priv_1', 'm_mem_priv_root', 0)"
            )
            conn.commit()
        finally:
            conn.close()

        st_pub, body_pub, _ = self._request("/api/community/memories/detail?id=mem_pub_1")
        self.assertEqual(st_pub, 200, body_pub)
        self.assertEqual(len(body_pub["moments"]), 1)
        m_pub = body_pub["moments"][0]
        self.assertEqual(len(m_pub["perspectives"]), 1)
        p_pub = m_pub["perspectives"][0]
        for obj in (m_pub, p_pub):
            for field in server.PRIVATE_LOCATION_FIELDS:
                self.assertNotIn(field, obj)
        raw_pub = json.dumps(body_pub)
        for coord_part in ("12.972111", "77.595222", "12.972333", "77.595444"):
            self.assertNotIn(coord_part, raw_pub)

        st_priv, body_priv, _ = self._request("/api/community/memories/detail?id=mem_priv_1", token=TOKEN_AUTHOR)
        self.assertEqual(st_priv, 200, body_priv)
        m_priv = body_priv["moments"][0]
        for field in server.PRIVATE_LOCATION_FIELDS:
            self.assertNotIn(field, m_priv)
        raw_priv = json.dumps(body_priv)
        for coord_part in ("12.972555", "77.595666"):
            self.assertNotIn(coord_part, raw_priv)

    def test_54_nearby_tier_probing_city_fallback_starvation_boundary_and_antimeridian(self):
        conn = server.get_db()
        try:
            for idx in range(2100):
                _seed(conn, f"p_edge_{idx:04d}", coords=NEARBY_10KM, created_at=_ts(5000 + idx))
            _seed(conn, "p_ultra_close_1", coords=HERE, created_at=_ts(1))
            _seed(conn, "p_ultra_close_2", coords=HERE, created_at=_ts(2))

            for idx in range(2100):
                _seed(conn, f"p_mum_city_{idx:04d}", coords=None, city="Mumbai", created_at=_ts(5000 + idx))
            _seed(conn, "p_blr_city_1", coords=None, city="Bengaluru", created_at=_ts(10))
            _seed(conn, "p_blr_city_2", coords=None, city="Bengaluru", created_at=_ts(11))
            conn.commit()
        finally:
            conn.close()

        st_a, body_a, _ = self._nearby(token=TOKEN_VIEWER, city="Bengaluru", limit=20)
        self.assertEqual(st_a, 200, body_a)
        ids_a = self._ids(body_a["feed"])
        self.assertIn("p_ultra_close_1", ids_a)
        self.assertIn("p_ultra_close_2", ids_a)

        conn = server.get_db()
        try:
            conn.execute("DELETE FROM posts WHERE id LIKE 'p_edge_%' OR id LIKE 'p_ultra_close_%'")
            _seed(conn, "p_25k_a", coords=NEARBY_10KM, created_at=_ts(20))
            _seed(conn, "p_25k_b", coords=(13.0716, 77.5946), created_at=_ts(21))
            conn.commit()
        finally:
            conn.close()

        seen, pages = self._walk_nearby(token=TOKEN_VIEWER, city="Bengaluru", limit=2, limit_pages=5)
        self.assertEqual(seen, ["p_25k_a", "p_25k_b", "p_blr_city_2", "p_blr_city_1"])
        self.assertTrue(pages[0]["has_more"])
        self.assertTrue(pages[0]["next_cursor"])

        conn = server.get_db()
        try:
            conn.execute("DELETE FROM posts")
            _seed(conn, "p_seam", coords=(0.0, -179.999), created_at=_ts(1))
            conn.commit()
        finally:
            conn.close()
        bands = nearby_geo.longitude_bands(0.0, 179.999, 1.0)
        self.assertEqual(len(bands), 2)
        st_seam, body_seam, _ = self._nearby(lat=0.0, lon=179.999, accuracy=10, token=TOKEN_VIEWER, limit=10)
        self.assertEqual(st_seam, 200, body_seam)
        self.assertEqual(self._ids(body_seam["feed"]), ["p_seam"])

    # -- F1: the optional geo backfill must never block startup --------------
    def _insert_legacy_geo_rows(self, *ids):
        conn = server.get_db()
        try:
            for pid in ids:
                conn.execute(
                    "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, "
                    "caption, circle, created_at, location_coords) VALUES (?, ?, 'A', 'a', 'm', 'p', "
                    "'c', 'campus', ?, ?)",
                    (pid, UID_AUTHOR, _ts(1), "12.900000,77.500000"),
                )
            conn.commit()
        finally:
            conn.close()

    def _legacy_geo_state(self, pid):
        conn = server.get_db()
        try:
            row = conn.execute(
                "SELECT location_lat, location_lon, location_geo_status FROM posts WHERE id = ?",
                (pid,),
            ).fetchone()
            return row
        finally:
            conn.close()

    def test_10_optional_geo_backfill_success_still_runs(self):
        self._insert_legacy_geo_rows("pg_legacy_ok")
        server.init_db()
        row = self._legacy_geo_state("pg_legacy_ok")
        self.assertAlmostEqual(float(row["location_lat"]), 12.9, places=6)
        self.assertAlmostEqual(float(row["location_lon"]), 77.5, places=6)
        self.assertEqual(row["location_geo_status"], "backfilled")

    def test_11_backfill_failure_is_non_fatal_and_logs_no_secrets(self):
        self._insert_legacy_geo_rows("pg_legacy_fail")
        leaking = RuntimeError(
            "connection to postgresql://kandid:hunter2_secret@db.internal:5432/app failed "
            "while parsing 12.971600,77.594600"
        )
        out, err = io.StringIO(), io.StringIO()
        with patch.object(server, "_backfill_posts_geo_pg", side_effect=leaking):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                server.init_db()  # must return normally, not raise
        logs = out.getvalue() + err.getvalue()
        self.assertIn("nearby_geo_backfill_failed", logs)
        self.assertIn("RuntimeError", logs)
        for forbidden in ("hunter2_secret", "postgresql://", "db.internal", "12.971600", "77.594600"):
            self.assertNotIn(forbidden, logs)
        # Startup continued, the schema is usable, and the failed row was not
        # marked as processed (so the next attempt can retry it).
        row = self._legacy_geo_state("pg_legacy_fail")
        self.assertIsNone(row["location_lat"])
        self.assertNotEqual(row["location_geo_status"], "unparseable")
        conn = server.get_db()
        try:
            self.assertIsNotNone(conn.execute("SELECT COUNT(*) AS c FROM posts").fetchone())
        finally:
            conn.close()

    def test_12_mandatory_schema_failure_still_propagates(self):
        with patch.object(server, "_init_db_schema", side_effect=RuntimeError("schema boom")):
            with self.assertRaises(RuntimeError):
                server.init_db()

    def test_13_failed_backfill_is_retried_on_next_startup(self):
        self._insert_legacy_geo_rows("pg_legacy_retry")
        real = server._backfill_posts_geo_pg
        calls = {"n": 0}

        def flaky(dsn, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("transient failure")
            return real(dsn, *args, **kwargs)

        with patch.object(server, "_backfill_posts_geo_pg", side_effect=flaky):
            server.init_db()
            self.assertIsNone(self._legacy_geo_state("pg_legacy_retry")["location_lat"])
            server.init_db()

        row = self._legacy_geo_state("pg_legacy_retry")
        self.assertAlmostEqual(float(row["location_lat"]), 12.9, places=6)
        self.assertEqual(row["location_geo_status"], "backfilled")
        self.assertEqual(calls["n"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
