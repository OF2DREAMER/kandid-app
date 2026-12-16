#!/usr/bin/env python3
"""
Strict Feed / Nearby vs. Community Separation Regression Suite.

Tests both the authoritative SQL filtering + capture normalization in server.py
and the real frontend rendering/cache/pagination code in app_core.js (via Node VM).

Uses only isolated temporary SQLite databases and mocked media/network
boundaries; never connects to production databases, never touches data/kandid.db,
and never calls Cloudinary.
"""

import glob
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from unittest.mock import patch

_TEST_ENV = {
    "ENVIRONMENT": "test",
    "DATABASE_URL": "",
    "BREVO_API_KEY": "",
    "RESEND_API_KEY": "",
    "RENDER": "",
    "RENDER_SERVICE_ID": "",
    "SESSION_SECRET": "feed-community-separation-test-secret-0123456789abcd",
}
_ORIGINAL_ENV = {k: os.environ.get(k) for k in _TEST_ENV}
os.environ.update(_TEST_ENV)

import server  # noqa: E402

for _k in ("ENVIRONMENT", "BREVO_API_KEY", "RESEND_API_KEY"):
    os.environ.pop(_k, None)

_ORIG_DB = server.DB_FILE
_ORIG_URL = server.DATABASE_URL
PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))

TOKEN_VIEWER = "tok_sep_viewer"
TOKEN_AUTHOR = "tok_sep_author"
TOKEN_OUTSIDER = "tok_sep_outsider"
TOKEN_BLOCKED = "tok_sep_blocked"
TOKEN_BLOCKER = "tok_sep_blocker"

UID_VIEWER = "u_sep_viewer"
UID_AUTHOR = "u_sep_author"
UID_OUTSIDER = "u_sep_outsider"
UID_BLOCKED = "u_sep_blocked"
UID_BLOCKER = "u_sep_blocker"

COMM_PUBLIC = "comm_sep_public"
COMM_PRIVATE = "comm_sep_private"

# Nearby is geographic: a valid request needs a viewer location, and a seeded
# post needs coordinates to be a distance candidate. Co-locating the seeds in
# this suite keeps its original purpose (community exclusion) intact.
NEARBY_LAT = 12.9716
NEARBY_LON = 77.5946
NEARBY_ACCURACY = 20


NEARBY_ENDPOINT = "/api/nearby/feed"


def _nearby_body(cursor="", limit=None):
    # The viewer fix travels in the JSON body: a URL query string would put a
    # precise coordinate into access logs and proxy diagnostics.
    body = {"lat": NEARBY_LAT, "lon": NEARBY_LON, "accuracy": NEARBY_ACCURACY}
    if cursor:
        body["cursor"] = cursor
    if limit is not None:
        body["limit"] = limit
    return body


def tearDownModule():
    for key, value in _ORIGINAL_ENV.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    server.DB_FILE = _ORIG_DB
    server.DATABASE_URL = _ORIG_URL


def _ts(offset_seconds=0):
    base = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
    return (base + timedelta(seconds=offset_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _recent_ts(minutes_ago=5):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()


def _seed_post(
    conn,
    pid,
    user_id=UID_AUTHOR,
    handle="sep_author",
    name="Sep Author",
    caption="Moment",
    circle="campus",
    campus="Central Campus",
    location_city="Supaul",
    primary_community_id="",
    context_community_id="",
    drop_id="",
    cluster_id="",
    is_private=0,
    moderation_status="active",
    created_at=None,
    lat=NEARBY_LAT,
    lon=NEARBY_LON,
):
    if created_at is None:
        created_at = _ts(0)
    conn.execute(
        """
        INSERT OR REPLACE INTO posts (
            id, user_id, author_name, author_handle, avatar_letter, avatar_url,
            campus, main_img, pip_img, caption, circle, region, location_city,
            location_coords, location_lat, location_lon, is_private, moderation_status,
            primary_community_id, context_community_id, drop_id, cluster_id, created_at
        ) VALUES (
            ?, ?, ?, ?, 'S', '', ?, 'https://example.test/main.jpg',
            'https://example.test/pip.jpg', ?, ?, 'all', ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?
        )
        """,
        (
            pid,
            user_id,
            name,
            handle,
            campus,
            caption,
            circle,
            location_city,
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


class FeedCommunitySeparationBackendTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_feed_sep_")
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "feed_sep.db")
        server.init_db()

        conn = server.get_db()
        try:
            future = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()
            users = [
                (UID_VIEWER, "viewer@sep.test", "sep_viewer", "Viewer User", "North City Community", TOKEN_VIEWER),
                (UID_AUTHOR, "author@sep.test", "sep_author", "Author User", "North City University", TOKEN_AUTHOR),
                (UID_OUTSIDER, "outsider@sep.test", "sep_outsider", "Outsider User", "Other Place", TOKEN_OUTSIDER),
                (UID_BLOCKED, "blocked@sep.test", "sep_blocked", "Blocked User", "Other Place", TOKEN_BLOCKED),
                (UID_BLOCKER, "blocker@sep.test", "sep_blocker", "Blocker User", "Other Place", TOKEN_BLOCKER),
            ]
            for uid, email, handle, name, campus, tok in users:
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
                "VALUES (?, 'Public Builders Hub', 'Interest', 'Bengaluru', 'Public community', ?, 'sep_author', 'public', 2, 'active')",
                (COMM_PUBLIC, UID_AUTHOR),
            )
            conn.execute(
                "INSERT INTO communities (id, name, type, city, description, creator_id, creator_handle, visibility, members_count, moderation_status) "
                "VALUES (?, 'Private Vault Circle', 'Interest', 'Delhi', 'Private community', ?, 'sep_author', 'private', 1, 'active')",
                (COMM_PRIVATE, UID_AUTHOR),
            )
            conn.execute(
                "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, ?, 'owner', 'active')",
                (COMM_PUBLIC, UID_AUTHOR),
            )
            conn.execute(
                "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, ?, 'member', 'active')",
                (COMM_PUBLIC, UID_VIEWER),
            )
            conn.execute(
                "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, ?, 'owner', 'active')",
                (COMM_PRIVATE, UID_AUTHOR),
            )

            # Viewer blocked UID_BLOCKED; UID_BLOCKER blocked UID_VIEWER.
            conn.execute(
                "INSERT INTO blocks (id, user_id, blocked_user_id) VALUES ('blk_1', ?, ?)",
                (UID_VIEWER, UID_BLOCKED),
            )
            conn.execute(
                "INSERT INTO blocks (id, user_id, blocked_user_id) VALUES ('blk_2', ?, ?)",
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

    def _clear_dynamic_rows(self):
        conn = server.get_db()
        try:
            conn.execute("DELETE FROM reactions")
            conn.execute("DELETE FROM moment_cluster_members")
            conn.execute("DELETE FROM moment_clusters")
            conn.execute("DELETE FROM posts")
            conn.commit()
        finally:
            conn.close()

    def _request(self, path, method="GET", token=None, body=None):
        if path == "nearby":
            # The suite's placeholder for the Nearby feed: location lives in the
            # JSON body, never in the URL.
            path, method, body = NEARBY_ENDPOINT, "POST", _nearby_body()
        data_bytes = None
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            data_bytes = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data_bytes,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            try:
                raw = err.read().decode("utf-8")
                code = err.code
            finally:
                err.close()
            try:
                return code, json.loads(raw)
            except Exception:
                return code, {"raw": raw}

    def _capture(self, token, payload):
        with patch("server.save_base64_image", return_value="/uploads/sep_test.png"):
            return self._request("/api/moments/capture", method="POST", token=token, body=payload)

    def _nearby(self, token=None, cursor="", limit=None):
        return self._request(NEARBY_ENDPOINT, method="POST", token=token, body=_nearby_body(cursor, limit))

    def _walk_nearby(self, token=TOKEN_VIEWER, limit=None):
        seen, pages, cursor = [], [], ""
        while len(pages) < 50:
            status, res = self._nearby(token=token, cursor=cursor, limit=limit)
            self.assertEqual(status, 200, res)
            pages.append(res)
            seen.extend(item["id"] for item in res.get("feed", []))
            cursor = res.get("next_cursor", "")
            if not res.get("has_more"):
                self.assertEqual(cursor, "")
                break
            self.assertTrue(cursor)
        return seen, pages

    def _walk_feed(self, base_path, token=TOKEN_VIEWER):
        seen = []
        pages = []
        cursor = ""
        while len(pages) < 50:
            sep = "&" if "?" in base_path else "?"
            url = base_path + (f"{sep}cursor={urllib.parse.quote(cursor)}" if cursor else "")
            status, res = self._request(url, token=token)
            self.assertEqual(status, 200, res)
            pages.append(res)
            seen.extend(item["id"] for item in res.get("feed", []))
            if not res.get("has_more"):
                self.assertEqual(res.get("next_cursor", ""), "")
                break
            cursor = res.get("next_cursor", "")
            self.assertTrue(cursor)
        return seen, pages

    def test_01_personal_post_in_for_you_and_community_fields_empty(self):
        self._clear_dynamic_rows()
        status, created = self._capture(
            TOKEN_VIEWER,
            {
                "caption": "Morning walk around town",
                "circle": "foryou",
                "locationCity": "Near Quad · North City Community",
                "community": "Personal (Feed)",
                "community_id": "",
                "primary_community_id": "",
                "mainImg": "data:image/png;base64,AAAA",
                "pipImg": "data:image/png;base64,BBBB",
            },
        )
        self.assertEqual(status, 201, created)
        pid = created["post"]["id"]

        s_feed, feed_res = self._request("/api/feed?circle=all", token=TOKEN_VIEWER)
        self.assertEqual(s_feed, 200)
        items = {m["id"]: m for m in feed_res["feed"]}
        self.assertIn(pid, items)
        row = items[pid]
        for empty_key in (
            "community_id",
            "community_name",
            "primary_community_id",
            "primary_community_name",
            "context_community_id",
            "drop_id",
        ):
            self.assertEqual(row.get(empty_key), "")

    def test_02_primary_community_id_excluded_from_for_you_and_normalized_on_capture(self):
        self._clear_dynamic_rows()
        # Simulate user capturing into a public community while on the FOR YOU tab (circle='foryou')
        s_cap, cap = self._capture(
            TOKEN_AUTHOR,
            {
                "caption": "Community build night captured from For You tab",
                "circle": "foryou",
                "locationCity": "Bengaluru",
                "community": "Public Builders Hub",
                "community_id": COMM_PUBLIC,
                "primary_community_id": COMM_PUBLIC,
                "mainImg": "data:image/png;base64,AAAA",
                "pipImg": "data:image/png;base64,BBBB",
            },
        )
        self.assertEqual(s_cap, 201, cap)
        comm_post_id = cap["post"]["id"]
        self.assertEqual(cap["post"]["circle"], "community")

        conn = server.get_db()
        try:
            _seed_post(
                conn,
                "p_ws_primary",
                circle="campus",
                primary_community_id=f"  {COMM_PUBLIC}  ",
                created_at=_ts(20),
            )
            _seed_post(conn, "p_personal_ok", circle="foryou", created_at=_ts(10))
            conn.commit()
        finally:
            conn.close()

        for path in ("/api/feed?circle=all", "/api/feed", "/api/feed?circle=campus"):
            s, r = self._request(path, token=TOKEN_VIEWER)
            self.assertEqual(s, 200)
            ids = [m["id"] for m in r["feed"]]
            self.assertNotIn(comm_post_id, ids, path)
            self.assertNotIn("p_ws_primary", ids, path)

        # Must remain visible in COMMUNITY feed despite original client circle='foryou'
        s_comm, r_comm = self._request("/api/community/public-feed?view=moments", token=TOKEN_VIEWER)
        self.assertEqual(s_comm, 200)
        self.assertIn(comm_post_id, [m["id"] for m in r_comm["moments"]])

    def test_03_04_05_context_drop_and_circle_variants_excluded(self):
        self._clear_dynamic_rows()
        conn = server.get_db()
        try:
            _seed_post(conn, "p_ctx", context_community_id=COMM_PUBLIC, circle="campus", created_at=_ts(10))
            _seed_post(conn, "p_ctx_ws", context_community_id="  " + COMM_PUBLIC + "  ", circle="nearby", created_at=_ts(11))
            _seed_post(conn, "p_drop", drop_id="drop_123", circle="campus", created_at=_ts(12))
            _seed_post(conn, "p_drop_ws", drop_id="  drop_456  ", circle="nearby", created_at=_ts(13))
            _seed_post(conn, "p_c_lower", circle="community", created_at=_ts(14))
            _seed_post(conn, "p_c_upper", circle="COMMUNITY", created_at=_ts(15))
            _seed_post(conn, "p_c_mixed_ws", circle="  CoMmUnItY  ", created_at=_ts(16))
            _seed_post(conn, "p_personal", circle="foryou", created_at=_ts(1))
            conn.commit()
        finally:
            conn.close()

        excluded = {
            "p_ctx",
            "p_ctx_ws",
            "p_drop",
            "p_drop_ws",
            "p_c_lower",
            "p_c_upper",
            "p_c_mixed_ws",
        }
        for path in ("/api/feed?circle=all", "nearby"):
            s, r = (self._request(path, token=TOKEN_VIEWER) if path != "nearby" else self._nearby(token=TOKEN_VIEWER))
            self.assertEqual(s, 200)
            ids = set(m["id"] for m in r["feed"])
            self.assertTrue(excluded.isdisjoint(ids), f"Leak in {path}: {excluded & ids}")

        s_all, r_all = self._request("/api/feed?circle=all", token=TOKEN_VIEWER)
        self.assertEqual([m["id"] for m in r_all["feed"]], ["p_personal"])

    def test_06_07_perspective_and_community_cluster_posts_excluded(self):
        self._clear_dynamic_rows()
        conn = server.get_db()
        try:
            # Originating posts & clusters
            _seed_post(conn, "p_comm_orig", primary_community_id=COMM_PUBLIC, circle="community", created_at=_ts(1))
            _seed_post(conn, "p_drop_orig", drop_id="drop_orig", circle="campus", created_at=_ts(2))
            _seed_post(conn, "p_circle_comm_orig", circle=" Community ", created_at=_ts(3))
            _seed_post(conn, "p_personal_orig", circle="campus", created_at=_ts(4))

            # Community-linked clusters covering every signal variant
            conn.execute(
                "INSERT INTO moment_clusters (id, cluster_type, originator_moment_id, originator_user_id, community_id, drop_id, visibility, status) "
                "VALUES ('cls_by_comm', 'community', 'p_comm_orig', ?, ?, '', 'public', 'active')",
                (UID_AUTHOR, COMM_PUBLIC),
            )
            conn.execute(
                "INSERT INTO moment_clusters (id, cluster_type, originator_moment_id, originator_user_id, community_id, drop_id, visibility, status) "
                "VALUES ('cls_by_drop', 'context', 'p_personal_orig', ?, '', 'drop_77', 'public', 'active')",
                (UID_AUTHOR,),
            )
            conn.execute(
                "INSERT INTO moment_clusters (id, cluster_type, originator_moment_id, originator_user_id, community_id, drop_id, visibility, status) "
                "VALUES ('cls_by_type', ' Community ', 'p_personal_orig', ?, '', '', 'public', 'active')",
                (UID_AUTHOR,),
            )
            conn.execute(
                "INSERT INTO moment_clusters (id, cluster_type, originator_moment_id, originator_user_id, community_id, drop_id, visibility, status) "
                "VALUES ('cls_by_orig_comm', 'context', 'p_comm_orig', ?, '', '', 'public', 'active')",
                (UID_AUTHOR,),
            )
            conn.execute(
                "INSERT INTO moment_clusters (id, cluster_type, originator_moment_id, originator_user_id, community_id, drop_id, visibility, status) "
                "VALUES ('cls_by_orig_drop', 'context', 'p_drop_orig', ?, '', '', 'public', 'active')",
                (UID_AUTHOR,),
            )
            conn.execute(
                "INSERT INTO moment_clusters (id, cluster_type, originator_moment_id, originator_user_id, community_id, drop_id, visibility, status) "
                "VALUES ('cls_by_orig_circle', 'context', 'p_circle_comm_orig', ?, '', '', 'public', 'active')",
                (UID_AUTHOR,),
            )
            # Non-community personal cluster
            _seed_post(conn, "p_ctx_personal_ok", circle="campus", cluster_id="cls_personal_only", created_at=_ts(5))
            conn.execute(
                "INSERT INTO moment_clusters (id, cluster_type, originator_moment_id, originator_user_id, community_id, drop_id, visibility, status) "
                "VALUES ('cls_personal_only', 'context', 'p_ctx_personal_ok', ?, '', '', 'public', 'active')",
                (UID_AUTHOR,),
            )
            # Reverse originator link even with empty primary_community_id and cluster_id on post
            _seed_post(conn, "p_rev_orig_comm", circle="campus", cluster_id="", created_at=_ts(6))
            conn.execute(
                "INSERT INTO moment_clusters (id, cluster_type, originator_moment_id, originator_user_id, community_id, drop_id, visibility, status) "
                "VALUES ('cls_rev_orig', 'community', 'p_rev_orig_comm', ?, ?, '', 'public', 'active')",
                (UID_AUTHOR, COMM_PUBLIC),
            )

            # Child posts referencing those community clusters directly without primary_community_id
            _seed_post(conn, "p_in_cls_comm", circle="nearby", cluster_id="cls_by_comm", created_at=_ts(10))
            _seed_post(conn, "p_in_cls_drop", circle="campus", cluster_id="cls_by_drop", created_at=_ts(11))
            _seed_post(conn, "p_in_cls_type", circle="nearby", cluster_id="cls_by_type", created_at=_ts(12))
            _seed_post(conn, "p_in_cls_orig_c", circle="campus", cluster_id="cls_by_orig_comm", created_at=_ts(13))
            _seed_post(conn, "p_in_cls_orig_d", circle="nearby", cluster_id="cls_by_orig_drop", created_at=_ts(14))
            _seed_post(conn, "p_in_cls_orig_cir", circle="campus", cluster_id="cls_by_orig_circle", created_at=_ts(15))

            # Perspectives (mixed case + whitespace) and NULL moment_id row (NOT IN NULL trap test)
            _seed_post(conn, "p_persp_1", circle="campus", cluster_id="cls_personal_only", created_at=_ts(16))
            _seed_post(conn, "p_persp_2", circle="nearby", cluster_id="", created_at=_ts(17))
            conn.execute(
                "INSERT INTO moment_cluster_members (id, cluster_id, user_id, moment_id, participation_type) "
                "VALUES ('mcm_1', 'cls_personal_only', ?, 'p_persp_1', 'perspective')",
                (UID_VIEWER,),
            )
            conn.execute(
                "INSERT INTO moment_cluster_members (id, cluster_id, user_id, moment_id, participation_type) "
                "VALUES ('mcm_2', 'cls_personal_only', ?, 'p_persp_2', '  PeRsPeCtIvE  ')",
                (UID_OUTSIDER,),
            )
            conn.execute(
                "INSERT INTO moment_cluster_members (id, cluster_id, user_id, moment_id, participation_type) "
                "VALUES ('mcm_null_trap', 'cls_personal_only', ?, NULL, 'perspective')",
                (UID_AUTHOR,),
            )
            conn.commit()
        finally:
            conn.close()

        # Also test API capture of a perspective into a public community cluster
        s_pc, r_pc = self._capture(
            TOKEN_OUTSIDER,
            {
                "caption": "Community perspective via API",
                "circle": "nearby",
                "cluster_id": "cls_by_comm",
                "mainImg": "data:image/png;base64,AAAA",
                "pipImg": "data:image/png;base64,BBBB",
            },
        )
        self.assertEqual(s_pc, 201, r_pc)
        self.assertEqual(r_pc["post"]["circle"], "community")
        persp_api_id = r_pc["post"]["id"]

        for path in ("/api/feed?circle=all", "nearby"):
            s, r = self._request(path, token=TOKEN_VIEWER)
            self.assertEqual(s, 200)
            ids = [m["id"] for m in r["feed"]]
            self.assertIn("p_ctx_personal_ok", ids, path)
            for forbidden in (
                "p_comm_orig",
                "p_drop_orig",
                "p_circle_comm_orig",
                "p_rev_orig_comm",
                "p_in_cls_comm",
                "p_in_cls_drop",
                "p_in_cls_type",
                "p_in_cls_orig_c",
                "p_in_cls_orig_d",
                "p_in_cls_orig_cir",
                "p_persp_1",
                "p_persp_2",
                persp_api_id,
            ):
                self.assertNotIn(forbidden, ids, f"{forbidden} leaked into {path}")

    def test_08_09_nearby_separation_and_personal_eligibility(self):
        self._clear_dynamic_rows()
        conn = server.get_db()
        try:
            _seed_post(conn, "p_near_ok_1", circle="nearby", campus="Central Campus", location_city="Bengaluru", created_at=_ts(1))
            _seed_post(conn, "p_near_ok_2", circle="  Campus  ", campus="North City University", location_city="Delhi", created_at=_ts(2))
            _seed_post(conn, "p_foryou_only", circle="foryou", campus="Bengaluru", location_city="Bengaluru", created_at=_ts(3))
            _seed_post(conn, "p_near_comm_campus", circle="campus", primary_community_id=COMM_PUBLIC, location_city="Bengaluru", created_at=_ts(4))
            _seed_post(conn, "p_near_comm_nearby", circle="nearby", primary_community_id=COMM_PUBLIC, location_city="Bengaluru", created_at=_ts(5))
            _seed_post(conn, "p_near_comm_priv", circle="nearby", primary_community_id=COMM_PRIVATE, location_city="Delhi", created_at=_ts(6))
            conn.commit()
        finally:
            conn.close()

        s_near, r_near = self._nearby(token=TOKEN_VIEWER)
        self.assertEqual(s_near, 200)
        near_ids = [m["id"] for m in r_near["feed"]]
        # Nearby is proximity-based: every eligible personal post at the
        # viewer's location is included regardless of its circle label, while
        # every community-associated post stays out.
        self.assertEqual(near_ids, ["p_foryou_only", "p_near_ok_2", "p_near_ok_1"])

        s_all, r_all = self._request("/api/feed?circle=all", token=TOKEN_VIEWER)
        self.assertEqual(s_all, 200)
        self.assertEqual([m["id"] for m in r_all["feed"]], ["p_foryou_only", "p_near_ok_2", "p_near_ok_1"])

    def test_10_backend_personal_post_with_community_name_coincidence_remains_visible(self):
        self._clear_dynamic_rows()
        conn = server.get_db()
        try:
            _seed_post(
                conn,
                "p_coincidence_campus",
                circle="campus",
                campus="Public Builders Hub",
                location_city="Public Builders Hub",
                primary_community_id="",
                context_community_id="",
                created_at=_ts(1),
            )
            _seed_post(
                conn,
                "p_coincidence_north",
                circle="nearby",
                campus="North City University",
                location_city="Near Quad · North City Community",
                primary_community_id="",
                context_community_id="",
                created_at=_ts(2),
            )
            conn.commit()
        finally:
            conn.close()

        for path in ("/api/feed?circle=all", "nearby"):
            s, r = self._request(path, token=TOKEN_OUTSIDER)
            self.assertEqual(s, 200)
            ids = [m["id"] for m in r["feed"]]
            self.assertEqual(ids, ["p_coincidence_north", "p_coincidence_campus"])

    def test_11_backend_community_feeds_still_return_eligible_community_posts(self):
        self._clear_dynamic_rows()
        conn = server.get_db()
        try:
            _seed_post(
                conn,
                "p_pub_live",
                primary_community_id=COMM_PUBLIC,
                circle="community",
                created_at=_recent_ts(5),
            )
            _seed_post(
                conn,
                "p_priv_live",
                primary_community_id=COMM_PRIVATE,
                circle="community",
                created_at=_recent_ts(3),
            )
            conn.commit()
        finally:
            conn.close()

        s_pub, r_pub = self._request("/api/community/public-feed?view=moments", token=TOKEN_OUTSIDER)
        self.assertEqual(s_pub, 200)
        pub_ids = [m["id"] for m in r_pub["moments"]]
        self.assertIn("p_pub_live", pub_ids)
        self.assertNotIn("p_priv_live", pub_ids)

        s_pulse, r_pulse = self._request(f"/api/community/pulse?community={COMM_PUBLIC}", token=TOKEN_OUTSIDER)
        self.assertEqual(s_pulse, 200)
        self.assertIn("p_pub_live", [m["id"] for m in r_pulse["moments"]])

        s_det, r_det = self._request(f"/api/community/detail?id={COMM_PUBLIC}", token=TOKEN_OUTSIDER)
        self.assertEqual(s_det, 200)
        self.assertIn("p_pub_live", [m["id"] for m in r_det["moments"]])

    def test_12_cursor_pagination_never_reintroduces_community_posts(self):
        self._clear_dynamic_rows()
        conn = server.get_db()
        try:
            _seed_post(conn, "p_pag_origin", circle="community", primary_community_id=COMM_PUBLIC, created_at=_ts(0))
            conn.execute(
                "INSERT INTO moment_clusters (id, cluster_type, originator_moment_id, originator_user_id, community_id, drop_id, visibility, status) "
                "VALUES ('cls_pag', 'community', 'p_pag_origin', ?, ?, '', 'public', 'active')",
                (UID_AUTHOR, COMM_PUBLIC),
            )
            expected_all = []
            expected_near = []
            for idx in range(9):
                pid_p = f"p_pag_ok_{idx:02d}"
                circle_val = "nearby" if idx % 2 == 0 else "campus"
                _seed_post(conn, pid_p, circle=circle_val, created_at=_ts(idx * 10))
                expected_all.append(pid_p)
                expected_near.append(pid_p)

                # Interleave community, drop, perspective, and cluster noise between every personal post
                _seed_post(conn, f"p_pag_comm_{idx:02d}", circle="campus", primary_community_id=COMM_PUBLIC, created_at=_ts(idx * 10 + 1))
                _seed_post(conn, f"p_pag_ctx_{idx:02d}", circle="nearby", context_community_id=COMM_PUBLIC, created_at=_ts(idx * 10 + 2))
                _seed_post(conn, f"p_pag_drop_{idx:02d}", circle="campus", drop_id=f"drop_{idx}", created_at=_ts(idx * 10 + 3))
                _seed_post(conn, f"p_pag_ccir_{idx:02d}", circle=" Community ", created_at=_ts(idx * 10 + 4))
                persp_id = f"p_pag_persp_{idx:02d}"
                _seed_post(conn, persp_id, circle="nearby", created_at=_ts(idx * 10 + 5))
                conn.execute(
                    "INSERT INTO moment_cluster_members (id, cluster_id, user_id, moment_id, participation_type) "
                    "VALUES (?, 'cls_pag', ?, ?, 'perspective')",
                    (f"mcm_pag_{idx}", UID_AUTHOR, persp_id),
                )
            conn.commit()
        finally:
            conn.close()

        expected_all.reverse()
        expected_near.reverse()

        seen_all, pages_all = self._walk_feed("/api/feed?circle=all&limit=2")
        self.assertEqual(seen_all, expected_all)
        self.assertEqual(len(seen_all), len(set(seen_all)))
        for page in pages_all[:-1]:
            self.assertEqual(len(page["feed"]), 2)

        seen_near, pages_near = self._walk_nearby(limit=2)
        self.assertEqual(seen_near, expected_near)
        self.assertEqual(len(seen_near), len(set(seen_near)))
        for page in pages_near[:-1]:
            self.assertEqual(len(page["feed"]), 2)

        # For You keeps its legacy ISO timestamp cursor semantics unchanged.
        s_leg, r_leg = self._request(
            "/api/feed?circle=all&limit=3&cursor=" + urllib.parse.quote(_ts(55)),
            token=TOKEN_VIEWER,
        )
        self.assertEqual(s_leg, 200)
        self.assertEqual([m["id"] for m in r_leg["feed"]], ["p_pag_ok_05", "p_pag_ok_04", "p_pag_ok_03"])

        # Nearby cursors are opaque and versioned: a forged legacy-style value
        # cannot bypass eligibility, it only restarts the first page.
        s_forged, r_forged = self._nearby(token=TOKEN_VIEWER, limit=3, cursor=_ts(55))
        self.assertEqual(s_forged, 200)
        forged_ids = [m["id"] for m in r_forged["feed"]]
        self.assertEqual(forged_ids, ["p_pag_ok_08", "p_pag_ok_07", "p_pag_ok_06"])
        self.assertTrue(all(i.startswith("p_pag_ok_") for i in forged_ids))

    def test_14_existing_privacy_moderation_block_auth_and_deletion_unchanged(self):
        self._clear_dynamic_rows()
        conn = server.get_db()
        try:
            _seed_post(conn, "p_vis_ok", user_id=UID_AUTHOR, circle="nearby", created_at=_ts(1))
            _seed_post(conn, "p_self_priv", user_id=UID_VIEWER, circle="nearby", is_private=1, created_at=_ts(2))
            _seed_post(conn, "p_other_priv", user_id=UID_AUTHOR, circle="nearby", is_private=1, created_at=_ts(3))
            _seed_post(conn, "p_hidden", user_id=UID_AUTHOR, circle="nearby", moderation_status="hidden", created_at=_ts(4))
            _seed_post(conn, "p_removed", user_id=UID_AUTHOR, circle="nearby", moderation_status="removed", created_at=_ts(5))
            _seed_post(conn, "p_suspended", user_id=UID_AUTHOR, circle="nearby", moderation_status="suspended", created_at=_ts(6))
            _seed_post(conn, "p_blocked_user", user_id=UID_BLOCKED, handle="sep_blocked", circle="nearby", created_at=_ts(7))
            _seed_post(conn, "p_blocker_user", user_id=UID_BLOCKER, handle="sep_blocker", circle="nearby", created_at=_ts(8))
            _seed_post(conn, "p_priv_comm", user_id=UID_AUTHOR, primary_community_id=COMM_PRIVATE, circle="community", created_at=_recent_ts(2))
            conn.commit()
        finally:
            conn.close()

        # Viewer sees own private + public unblocked non-moderated personal posts
        for path in ("/api/feed?circle=all", "nearby"):
            s, r = self._request(path, token=TOKEN_VIEWER)
            self.assertEqual(s, 200)
            self.assertEqual([m["id"] for m in r["feed"]], ["p_self_priv", "p_vis_ok"])

        # Outsider does not see viewer's private post
        s_out, r_out = self._request("/api/feed?circle=all", token=TOKEN_OUTSIDER)
        self.assertEqual(s_out, 200)
        self.assertNotIn("p_self_priv", [m["id"] for m in r_out["feed"]])

        # Private community auth remains intact (401 anon, 403 non-member, 200 member)
        s_anon, _ = self._request(f"/api/community/detail?id={COMM_PRIVATE}")
        self.assertEqual(s_anon, 401)
        s_nonmem, _ = self._request(f"/api/community/detail?id={COMM_PRIVATE}", token=TOKEN_VIEWER)
        self.assertEqual(s_nonmem, 403)
        s_mem, r_mem = self._request(f"/api/community/detail?id={COMM_PRIVATE}", token=TOKEN_AUTHOR)
        self.assertEqual(s_mem, 200)
        self.assertIn("p_priv_comm", [m["id"] for m in r_mem["moments"]])

        s_anon_p, _ = self._request(f"/api/community/pulse?community={COMM_PRIVATE}")
        self.assertEqual(s_anon_p, 401)
        s_nonmem_p, _ = self._request(f"/api/community/pulse?community={COMM_PRIVATE}", token=TOKEN_VIEWER)
        self.assertEqual(s_nonmem_p, 403)

        # Deletion removes author's personal post cleanly from FOR YOU & NEARBY
        s_del, r_del = self._request(
            "/api/moments/delete",
            method="POST",
            token=TOKEN_AUTHOR,
            body={"postId": "p_vis_ok"},
        )
        self.assertEqual(s_del, 200, r_del)
        s_after, r_after = self._nearby(token=TOKEN_VIEWER)
        self.assertEqual(s_after, 200)
        self.assertNotIn("p_vis_ok", [m["id"] for m in r_after["feed"]])

    def test_15_capture_drop_id_type_validation_and_normalization(self):
        self._clear_dynamic_rows()
        base_media = {
            "caption": "Validation test capture",
            "circle": "foryou",
            "mainImg": "data:image/png;base64,AAAA",
            "pipImg": "data:image/png;base64,BBBB",
        }

        invalid_payloads = [
            {"drop_id": 123},
            {"drop_id": []},
            {"dropId": {}},
            {"drop_id": False},
            {"dropId": 0},
            {"drop_id": "", "dropId": []},
            {"cluster_id": 123},
            {"community_id": []},
            {"primary_community_id": {}},
        ]
        for extra in invalid_payloads:
            payload = dict(base_media, **extra)
            status, body = self._capture(TOKEN_VIEWER, payload)
            self.assertEqual(status, 400, f"Expected 400 for {extra!r}, got {status}: {body}")
            self.assertFalse(body.get("success"))

        conn = server.get_db()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0], 0)
        finally:
            conn.close()

        # Whitespace-only drop_id follows empty-value behavior (remains personal capture)
        s_ws, r_ws = self._capture(
            TOKEN_VIEWER,
            dict(base_media, caption="Whitespace drop", drop_id="   \t "),
        )
        self.assertEqual(s_ws, 201, r_ws)
        ws_post = r_ws["post"]
        self.assertEqual(ws_post["drop_id"], "")
        self.assertEqual(ws_post["circle"], "foryou")

        s_ws_nearby, r_ws_nearby = self._capture(
            TOKEN_VIEWER,
            dict(
                base_media,
                circle="nearby",
                caption="Whitespace nearby drop",
                dropId="   ",
                # Nearby is geographic: the capture carries the same fix the
                # viewer queries with, so it is a distance candidate.
                locationCoords="%s,%s" % (NEARBY_LAT, NEARBY_LON),
                locationAccuracy=NEARBY_ACCURACY,
            ),
        )
        self.assertEqual(s_ws_nearby, 201, r_ws_nearby)
        ws_nearby_post = r_ws_nearby["post"]
        self.assertEqual(ws_nearby_post["drop_id"], "")
        self.assertEqual(ws_nearby_post["circle"], "nearby")

        # Valid string drop_id and dropId trim and classify post into community isolation
        s_str, r_str = self._capture(
            TOKEN_VIEWER,
            dict(base_media, caption="Snake drop", drop_id="  drop_valid_snake_1  "),
        )
        self.assertEqual(s_str, 201, r_str)
        self.assertEqual(r_str["post"]["drop_id"], "drop_valid_snake_1")
        self.assertEqual(r_str["post"]["circle"], "community")

        s_cam, r_cam = self._capture(
            TOKEN_VIEWER,
            dict(base_media, caption="Camel drop", dropId="  drop_valid_camel_2 "),
        )
        self.assertEqual(s_cam, 201, r_cam)
        self.assertEqual(r_cam["post"]["drop_id"], "drop_valid_camel_2")
        self.assertEqual(r_cam["post"]["circle"], "community")

        st_all, d_all = self._request("/api/feed?circle=all", token=TOKEN_VIEWER)
        self.assertEqual(st_all, 200)
        ids_all = {m["id"] for m in d_all["feed"]}
        self.assertIn(ws_post["id"], ids_all)
        self.assertIn(ws_nearby_post["id"], ids_all)
        self.assertNotIn(r_str["post"]["id"], ids_all)
        self.assertNotIn(r_cam["post"]["id"], ids_all)

        st_near, d_near = self._nearby(token=TOKEN_VIEWER)
        self.assertEqual(st_near, 200)
        ids_near = {m["id"] for m in d_near["feed"]}
        self.assertIn(ws_nearby_post["id"], ids_near)
        self.assertNotIn(r_str["post"]["id"], ids_near)
        self.assertNotIn(r_cam["post"]["id"], ids_near)


FRONTEND_NODE_SCRIPT = r"""
'use strict';
const fs = require('fs');
const path = require('path');

const src = fs.readFileSync(path.join(process.cwd(), 'app_core.js'), 'utf8');

function sliceBetween(startMarker, endMarker) {
  const start = src.indexOf(startMarker);
  if (start < 0) throw new Error('Missing start: ' + startMarker);
  const end = src.indexOf(endMarker, start);
  if (end < 0) throw new Error('Missing end: ' + endMarker);
  return src.slice(start, end);
}

const HELPERS = sliceBetween('function _feedApiCircle(circle) {', 'async function loadFeedMoments(circle, isRefresh) {');
const FORMAT_FEED_CARD_TIME = sliceBetween('function formatFeedCardTime(createdStr) {', 'window.formatFeedCardTime = formatFeedCardTime;');
const PUBLISH_GEO_HELPERS = sliceBetween('function _publishGeoFields() {', '// COUNT-FREE COLLECTIVE REACTIONS');
const COLLECTIVE_REACTION_PILL = sliceBetween('function collectiveReactionPillHtml(reactionUsers, reactionEmojis, myReaction) {', 'window.collectiveReactionPillHtml = collectiveReactionPillHtml;');
const LOAD_FEED = sliceBetween('async function loadFeedMoments(circle, isRefresh) {', 'function formatPostTime(createdStr) {');
const RENDER = sliceBetween('function renderFeedCards(moments, container, options) {', 'function attachCardInteractions(card, momentData) {');
const SETUP_SCROLL = sliceBetween('function setupFeedInfiniteScroll(container, circle) {', 'async function loadMoreFeedMoments(circle) {');
const LOAD_MORE = sliceBetween('async function loadMoreFeedMoments(circle) {', 'function attachCardInteractions(card, momentData) {');
const SELECT_SUB_TAB = sliceBetween('function selectSubTab(circleName) {', 'function requestLocation() {');
const LOAD_NEARBY = sliceBetween('// NEARBY SCREEN ENGINE', 'window.loadNearbyScreen = loadNearbyScreen;');
// Nearby now has a single authoritative implementation: the former shadowed
// first definition was removed. Both names are kept so the existing race
// scenarios keep compiling, and both exercise the shipped function.
const LOAD_NEARBY_FIRST = LOAD_NEARBY;
const LIVE_PULSE = sliceBetween('async function openLivePulse(communityName) {', 'window.openLivePulse = openLivePulse;');
const RENDER_COMM = sliceBetween('function renderCommunityCards(moments, container, mode) {', 'window.renderCommunityCards = renderCommunityCards;');
const OPEN_CLUSTER_MODAL = sliceBetween('async function openMomentClusterModal(clusterId, momentId) {', 'window.openMomentClusterModal = openMomentClusterModal;');
const CLOSE_CLUSTER_MODAL = sliceBetween('function closeMomentClusterModal() {', 'window.closeMomentClusterModal = closeMomentClusterModal;');
const SWITCH_ACCOUNT = sliceBetween('async function switchUserAccount(handle) {', 'window.switchUserAccount = switchUserAccount;');
const HANDLE_GOOGLE = sliceBetween('window.handleGoogleCredentialResponse = async function(response) {', 'function populateOnboardingIdentityFields(');
const SUBMIT_ONBOARDING = sliceBetween('window.submitFinalOnboarding = async function() {', 'window.copyInviteLink = function() {');
const CHECK_ONBOARDING = sliceBetween('async function checkOnboarding() {', 'window.submitUserLogin = async function() {');
const SUBMIT_LOGIN = sliceBetween('window.submitUserLogin = async function() {', 'window.openResetPasswordModal = function() {');
const SUBMIT_RESET = sliceBetween('window.submitResetPassword = async function() {', '// =====================================================================\n// EXCLUSIVE FOUNDER WELCOME MODAL');
const LOGOUT = sliceBetween('function logoutUser() {', 'window.logoutUser = logoutUser;');

// Extended M-1 / M-2 slices (opted-in via makeSandbox(..., { includeExtendedScreens: true }))
const LOAD_GLOBAL = sliceBetween('async function loadGlobalScreen(region) {', 'window.loadGlobalScreen = loadGlobalScreen;');
const RENDER_GLOBAL = sliceBetween('function renderGlobalCards(moments, container) {', 'window.renderGlobalCards = renderGlobalCards;');
const SWITCH_SCREEN_VIEW = sliceBetween('function switchScreenView(screenName) {', 'window.switchScreenView = switchScreenView;');
const LOAD_COMM = sliceBetween('// Community Stream Loader (Unified Public Communities Live Pulse & Recent Moments)', 'window.loadCommunityScreen = loadCommunityScreen;');
const RENDER_PULSE_WIDGET = sliceBetween('function renderCommunityPulseWidget(pulseData) {', 'window.renderCommunityPulseWidget = renderCommunityPulseWidget;');
const LOAD_MORE_COMM = sliceBetween('async function loadMoreCampusMoments() {', 'window.loadMoreCampusMoments = loadMoreCampusMoments;');
const CLOSE_PULSE = sliceBetween('function handleLivePulseBack() {', 'window.closeLivePulse = closeLivePulse;');
const SWITCH_COMM = sliceBetween('function switchCommunity(commId, commName) {', 'window.switchCommunity = switchCommunity;');
const OPEN_CAMPUS_PAGE = sliceBetween('async function openCampusPage(campusName, initialTab) {', 'window.openCampusPage = openCampusPage;');
const LOAD_COMM_DISCOVERY = sliceBetween('async function loadCommunityDiscovery(options) {', 'window.loadCommunityDiscovery = loadCommunityDiscovery;');
const LOAD_AROUND_YOU = sliceBetween('async function loadMoreAroundYou(opts) {', 'window.loadMoreAroundYou = loadMoreAroundYou;');
const CLEAN_PROFILE_TEXT = sliceBetween('function cleanProfileText(value) {', 'window.cleanProfileText = cleanProfileText;');
const APPLY_YOU = sliceBetween('function applyUserToYouScreen(u) {', 'window.applyUserToYouScreen = applyUserToYouScreen;');
const LOAD_YOU_JOURNAL = sliceBetween('async function loadYouJournalThumbnails() {', 'window.loadYouJournalThumbnails = loadYouJournalThumbnails;');
const LOAD_YOU_AND_PROGRESS = sliceBetween('async function loadYouScreen() {', 'window.loadProgressScreen = loadProgressScreen;');
const LOAD_MY_MOMENTS_AND_RENDERERS = sliceBetween('async function loadMyMoments() {', 'function openMomentDetail(m) {');
const FIND_CACHED_MOMENT = sliceBetween('function findCachedMomentById(momentId) {', 'window.findCachedMomentById = findCachedMomentById;');
const OPEN_DETAIL_MODAL = sliceBetween('var _momentDetailInflight = {};', 'window.openMomentDetailModal = openMomentDetailModal;');
const CLOSE_DETAIL = sliceBetween('function closeMomentDetail() {', 'window.closeMomentDetail = closeMomentDetail;');
const AVATAR_MARKUP = sliceBetween('function _isUsableAvatarUrl(url) {', 'window.buildAvatarMarkup = buildAvatarMarkup;');
const LOAD_CONN_REQS = sliceBetween('var _acceptInFlightUserIds = {};', 'window.loadConnectionRequests = loadConnectionRequests;');
const UPDATE_PENDING_REQS = sliceBetween('function updatePendingRequestsUI(count, reqs) {', 'window.updatePendingRequestsUI = updatePendingRequestsUI;');
const LOAD_NOTIFICATIONS = sliceBetween('async function loadNotifications() {', 'window.loadNotifications = loadNotifications;');
const BOOT_INIT = sliceBetween('function getStoredAuthToken()', 'function escapeHtml(');
const GET_ACTIVE_UID = sliceBetween('function getActiveUserId() {', 'function sanitizeHeaderValue(');
const TOGGLE_ALL_CAMPUS = sliceBetween('function toggleAllCampusMomentsView() {', 'window.toggleAllCampusMomentsView = toggleAllCampusMomentsView;');
const CLOSE_MOMENT_REVIEW = sliceBetween('function closeMomentReview() {', 'window.closeMomentReview = closeMomentReview;');
const PUBLISH_CAPTURED = sliceBetween('async function publishCapturedMoment() {', 'window.publishCapturedMoment = publishCapturedMoment;');
const DELETE_CURRENT = sliceBetween('async function handleDeleteCurrentMoment() {', 'window.handleDeleteCurrentMoment = handleDeleteCurrentMoment;');
const DELETE_PERSPECTIVE = sliceBetween('async function handleDeletePerspectiveMoment(postId) {', 'window.handleDeletePerspectiveMoment = handleDeletePerspectiveMoment;');
const BOOT_LISTENER1_BODY = sliceBetween('  // 5. Initialize Sub-modules', '  // 5b. Real-time Heartbeat, Notification, & Presence Poller');

function makeElement(tag) {
  const el = {
    tagName: String(tag || 'div').toUpperCase(),
    id: '',
    className: '',
    textContent: '',
    dataset: {},
    style: {},
    parentNode: null,
    children: [],
    _html: '',
    _listeners: {},
    classList: {
      _s: new Set(),
      add(c) { this._s.add(c); },
      remove(c) { this._s.delete(c); },
      contains(c) { return this._s.has(c); }
    },
    addEventListener(evt, fn) {
      if (!el._listeners[evt]) el._listeners[evt] = [];
      el._listeners[evt].push(fn);
    },
    removeEventListener() {},
    remove() {
      if (el.parentNode && Array.isArray(el.parentNode.children)) {
        el.parentNode.children = el.parentNode.children.filter(c => c !== el);
      }
      el.parentNode = null;
    },
    setAttribute() {},
    getAttribute() { return null; },
    removeAttribute() {},
    closest() { return null; },
    get firstChild() {
      return el.children[0] || null;
    },
    appendChild(child) {
      if (child && typeof child.remove === 'function' && child.parentNode) {
        child.remove();
      }
      child.parentNode = el;
      el.children.push(child);
      return child;
    },
    querySelector(sel) {
      if (sel === '#feedScrollSentinel') {
        return el.children.find(c => c.id === 'feedScrollSentinel') || null;
      }
      if (typeof sel === 'string' && sel.startsWith('.')) {
        el._classBtnMap = el._classBtnMap || Object.create(null);
        if (!el._classBtnMap[sel]) {
          el._classBtnMap[sel] = makeElement('button');
        }
        return el._classBtnMap[sel];
      }
      return null;
    },
    querySelectorAll(sel) {
      if (sel === '[data-post-id]') {
        return el.children.filter(c => c.dataset && c.dataset.postId);
      }
      if (sel === 'img') return [];
      return [];
    }
  };
  Object.defineProperty(el, 'innerHTML', {
    get() { return el._html; },
    set(v) {
      el._html = String(v);
      el.children = [];
    }
  });
  return el;
}

function makeSandbox(initialCircle, opts) {
  const options = opts || {};
  const byId = new Map();
  const storageMap = new Map();
  const sessionStorageMap = new Map();
  const calls = [];
  const toasts = [];
  const openedDetails = [];
  const followOnCalls = [];
  const timers = [];
  let timerSeq = 1;
  let apiHandler = async (url) => ({ success: true, feed: [] });

  if (options.preSeedStorage) {
    Object.keys(options.preSeedStorage).forEach(k => {
      if (options.preSeedStorage[k] !== null && options.preSeedStorage[k] !== undefined) {
        storageMap.set(k, String(options.preSeedStorage[k]));
      }
    });
  }
  if (options.preSeedSessionStorage) {
    Object.keys(options.preSeedSessionStorage).forEach(k => {
      if (options.preSeedSessionStorage[k] !== null && options.preSeedSessionStorage[k] !== undefined) {
        sessionStorageMap.set(k, String(options.preSeedSessionStorage[k]));
      }
    });
  }

  const doc = {
    hidden: false,
    getElementById(id) {
      if (!byId.has(id)) {
        const el = makeElement('div');
        el.id = id;
        byId.set(id, el);
      }
      return byId.get(id);
    },
    createElement(tag) { return makeElement(tag); },
    querySelector(sel) {
      if (typeof sel === 'string' && sel.startsWith('#')) {
        return doc.getElementById(sel.slice(1));
      }
      return null;
    },
    querySelectorAll() { return []; },
    addEventListener() {}
  };

  const storage = {
    getItem(k) { return storageMap.has(k) ? storageMap.get(k) : null; },
    setItem(k, v) { storageMap.set(k, String(v)); },
    removeItem(k) { storageMap.delete(k); },
    clear() { storageMap.clear(); },
    key(i) { return Array.from(storageMap.keys())[i] ?? null; },
    get length() { return storageMap.size; },
    _map: storageMap
  };

  const sessionStorageMock = {
    getItem(k) { return sessionStorageMap.has(k) ? sessionStorageMap.get(k) : null; },
    setItem(k, v) { sessionStorageMap.set(k, String(v)); },
    removeItem(k) { sessionStorageMap.delete(k); },
    clear() { sessionStorageMap.clear(); },
    key(i) { return Array.from(sessionStorageMap.keys())[i] ?? null; },
    get length() { return sessionStorageMap.size; },
    _map: sessionStorageMap
  };

  const defaultUser = Object.prototype.hasOwnProperty.call(options, 'currentUser')
    ? options.currentUser
    : { id: 'u_viewer_1', campus: 'North City Community' };
  const defaultToken = options.token || null;
  const hasInitialOwner = Object.prototype.hasOwnProperty.call(options, 'initialOwnerKey');
  const defaultOwnerKey = hasInitialOwner
    ? options.initialOwnerKey
    : (defaultUser && defaultUser.id ? ('user:' + defaultUser.id) : (defaultToken ? 'auth_pending' : 'anon'));

  const state = {
    activeCircle: initialCircle || 'foryou',
    activeScreen: 'feed',
    activeCommunity: '',
    currentUser: defaultUser,
    token: defaultToken,
    _activeFeedSessionOwnerKey: defaultOwnerKey,
    _feedSessionEpoch: 0,
    _communityAuthoritativeWriterRev: 0,
    attendedMoments: new Set(),
    momentCache: {}
  };

  const env = {
    window: { KandidObservability: null, location: { reload() {} } },
    // Nearby is geographic: it asks for a browser fix before querying, so the
    // sandbox provides a deterministic one and the request stays observable.
    navigator: {
      geolocation: {
        getCurrentPosition: (success) => success({
          coords: { latitude: 12.9716, longitude: 77.5946, accuracy: 10 }
        })
      }
    },
    document: doc,
    state: state,
    localStorage: storage,
    sessionStorage: sessionStorageMock,
    calls: calls,
    toasts: toasts,
    openedDetails: openedDetails,
    followOnCalls: followOnCalls,
    timers: timers,
    setTimeout: (fn, ms) => {
      const id = timerSeq++;
      if (options.captureTimers) {
        timers.push({ id, fn, ms, cleared: false });
      }
      return id;
    },
    clearTimeout: (id) => {
      const found = timers.find(t => t.id === id);
      if (found) found.cleared = true;
    },
    setApi: (fn) => { apiHandler = fn; },
    apiRequest: async function(url, reqOpts) {
      calls.push(url);
      return apiHandler(url, reqOpts);
    },
    getStoredAuthToken: () => (env._liveState ? env._liveState.token : null) || storage.getItem('kindid_jwt_token') || storage.getItem('kandid_jwt_token') || storage.getItem('kandid_token') || sessionStorageMock.getItem('kindid_jwt_token') || sessionStorageMock.getItem('kandid_jwt_token') || sessionStorageMock.getItem('kandid_token') || '',
    kandidCloudinaryFeedUrl: (u) => u || '',
    KANDID_FEED_MAIN_MAX_WIDTH: 1080,
    KANDID_FEED_PIP_MAX_WIDTH: 360,
    escapeHtml: (s) => String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#039;'),
    jsAttr: (s) => String(s == null ? '' : s).replace(/'/g, "\\'"),
    formatTimeAgoClean: () => 'JUST NOW',
    updateAllMomentTimestamps: () => {},
    attachCardInteractions: () => {},
    switchScreenView: (scr) => {
      const prev = state.activeScreen;
      state.activeScreen = scr;
      if (prev === 'feed' && scr !== 'feed' && env._invalidateFeedFn) {
        env._invalidateFeedFn();
      }
    },
    switchScreen: (scr) => { followOnCalls.push('switchScreen:' + scr); },
    loadCampusScreen: async () => {},
    loadYouScreen: async () => {},
    loadGlobalScreen: async () => {},
    loadCommunityScreen: async () => {},
    loadNotifications: async () => { followOnCalls.push('notifications'); },
    loadChatConversations: async () => { followOnCalls.push('chat'); },
    closeYouSettings: () => {},
    closeGoogleAuthModal: () => {},
    closeResetPasswordModal: () => {},
    showToast: (msg) => { toasts.push(String(msg || '')); },
    clearChatCachesForUser: () => {},
    IntersectionObserver: function() { return { observe() {}, disconnect() {} }; }
  };
  env._liveState = state;

  const commonPrefix = [
    'var window = env.window;',
    'var document = env.document;',
    'var navigator = env.navigator;',
    'var localStorage = env.localStorage;',
    'var sessionStorage = env.sessionStorage;',
    'var apiRequest = env.apiRequest;',
    'var kandidCloudinaryFeedUrl = env.kandidCloudinaryFeedUrl;',
    'var KANDID_FEED_MAIN_MAX_WIDTH = env.KANDID_FEED_MAIN_MAX_WIDTH;',
    'var KANDID_FEED_PIP_MAX_WIDTH = env.KANDID_FEED_PIP_MAX_WIDTH;',
    'var escapeHtml = env.escapeHtml;',
    'var jsAttr = env.jsAttr;',
    'var formatTimeAgoClean = env.formatTimeAgoClean;',
    FORMAT_FEED_CARD_TIME,
    PUBLISH_GEO_HELPERS,
    COLLECTIVE_REACTION_PILL,
    'var updateAllMomentTimestamps = env.updateAllMomentTimestamps;',
    'var attachCardInteractions = env.attachCardInteractions;',
    'var switchScreen = env.switchScreen;',
    'var loadChatConversations = env.loadChatConversations;',
    'var closeYouSettings = env.closeYouSettings;',
    'var closeGoogleAuthModal = env.closeGoogleAuthModal;',
    'var closeResetPasswordModal = env.closeResetPasswordModal;',
    'var showToast = env.showToast;',
    'var clearChatCachesForUser = env.clearChatCachesForUser;',
    'var IntersectionObserver = env.IntersectionObserver;',
    'var setTimeout = env.setTimeout;',
    'var clearTimeout = env.clearTimeout;',
    'var confirm = function() { return true; };',
    'function setupCameraStudio() {}',
    'function _invalidatePendingSearch() {}',
    'function closeChatPhotoViewer() {}',
    'function resetReviewDestinationState() {}',
    'function getReviewSelectedCommunity() { return (typeof state !== "undefined" && state && state._selectedReviewCommunity) ? state._selectedReviewCommunity : null; }',
    'function closeCameraStudio() {}',
    'function handleNewUserFeedEntry() {}',
    'function handleNewUserFeedExit() {}',
    'function _searchShowView() {}',
    'function performSearch() {}',
    'function loadSearchDiscovery() { env.followOnCalls.push("search"); return Promise.resolve(); }',
    'function loadMemoriesScreen() {}',
    'function loadSettingsScreen() {}',
    'function loadBlockList() {}',
    'function loadRecentlyDeletedScreen() {}',
    'function loadChatNewSuggestions() {}',
    'function closeCommunitySwitcher() {}',
    'function playTactileFeedback() {}',
    'function selectCampusTab(t) { state.activeCampusTab = t || "moments"; }',
    'function openPlacePage() {}',
    'function toggleJoinCommunity() {}',
    'function markDailyAlertCompleted() {}',
    'function openMomentDetail(m) { state.activeDetailMoment = m; env.openedDetails.push(m); }'
  ];

  const stateBinding = options.useRealBootState
    ? [BOOT_INIT, 'env._liveState = state; env.state = state;']
    : ['var state = env.state;', 'var getStoredAuthToken = env.getStoredAuthToken;'];

  const factoryParts = options.includeExtendedScreens
    ? [
        ...commonPrefix,
        ...stateBinding,
        GET_ACTIVE_UID,
        HELPERS,
        LOAD_FEED,
        SETUP_SCROLL,
        LOAD_MORE,
        SELECT_SUB_TAB,
        LOAD_NEARBY,
        LOAD_GLOBAL,
        RENDER_GLOBAL,
        SWITCH_SCREEN_VIEW,
        LOAD_COMM,
        'var loadCampusScreen = loadCommunityScreen;',
        RENDER_PULSE_WIDGET,
        LOAD_MORE_COMM,
        TOGGLE_ALL_CAMPUS,
        CLOSE_MOMENT_REVIEW,
        PUBLISH_CAPTURED,
        LIVE_PULSE,
        CLOSE_PULSE,
        SWITCH_COMM,
        OPEN_CAMPUS_PAGE,
        LOAD_COMM_DISCOVERY,
        LOAD_AROUND_YOU,
        RENDER_COMM,
        OPEN_CLUSTER_MODAL,
        CLOSE_CLUSTER_MODAL,
        CLEAN_PROFILE_TEXT,
        APPLY_YOU,
        LOAD_YOU_JOURNAL,
        LOAD_YOU_AND_PROGRESS,
        LOAD_MY_MOMENTS_AND_RENDERERS,
        FIND_CACHED_MOMENT,
        OPEN_DETAIL_MODAL,
        DELETE_CURRENT,
        DELETE_PERSPECTIVE,
        CLOSE_DETAIL,
        AVATAR_MARKUP,
        LOAD_CONN_REQS,
        UPDATE_PENDING_REQS,
        options.trackFollowOnCalls ? 'var loadNotifications = env.loadNotifications;' : LOAD_NOTIFICATIONS,
        SWITCH_ACCOUNT,
        HANDLE_GOOGLE,
        SUBMIT_ONBOARDING,
        CHECK_ONBOARDING,
        SUBMIT_LOGIN,
        SUBMIT_RESET,
        'function renderFeedCards_marker() {}',
        RENDER,
        LOGOUT,
        'async function runBootListener1() {\n' + BOOT_LISTENER1_BODY + '\n}',
        'env._invalidateFeedFn = _invalidatePendingFeedRequests;',
        'return { window: window, state: state, doc: document, storage: localStorage, sessionStorage: sessionStorage, calls: env.calls, toasts: env.toasts, openedDetails: env.openedDetails, followOnCalls: env.followOnCalls, timers: env.timers, setApi: env.setApi, getActiveUserId: getActiveUserId, getStoredAuthToken: getStoredAuthToken, switchScreenView: switchScreenView, selectSubTab: selectSubTab, loadFeedMoments: loadFeedMoments, loadMoreFeedMoments: loadMoreFeedMoments, loadNearbyScreen: loadNearbyScreen, loadGlobalScreen: loadGlobalScreen, renderGlobalCards: renderGlobalCards, loadCommunityScreen: loadCommunityScreen, loadCampusScreen: loadCampusScreen, loadMoreCampusMoments: loadMoreCampusMoments, toggleAllCampusMomentsView: toggleAllCampusMomentsView, publishCapturedMoment: publishCapturedMoment, handleDeleteCurrentMoment: handleDeleteCurrentMoment, handleDeletePerspectiveMoment: handleDeletePerspectiveMoment, switchCommunity: switchCommunity, openCampusPage: openCampusPage, loadMoreAroundYou: loadMoreAroundYou, openLivePulse: openLivePulse, closeLivePulse: closeLivePulse, handleLivePulseBack: handleLivePulseBack, renderCommunityCards: renderCommunityCards, openMomentClusterModal: openMomentClusterModal, closeMomentClusterModal: closeMomentClusterModal, loadYouScreen: loadYouScreen, loadYouJournalThumbnails: loadYouJournalThumbnails, loadProgressScreen: loadProgressScreen, loadMyMoments: loadMyMoments, findCachedMomentById: findCachedMomentById, openMomentDetailModal: openMomentDetailModal, closeMomentDetail: closeMomentDetail, loadConnectionRequests: loadConnectionRequests, updatePendingRequestsUI: updatePendingRequestsUI, loadNotifications: loadNotifications, switchUserAccount: switchUserAccount, submitUserLogin: window.submitUserLogin, handleGoogleCredentialResponse: window.handleGoogleCredentialResponse, submitFinalOnboarding: window.submitFinalOnboarding, submitResetPassword: window.submitResetPassword, checkOnboarding: checkOnboarding, runBootListener1: runBootListener1, renderFeedCards: renderFeedCards, logoutUser: logoutUser, _feedEnsureState: _feedEnsureState, _isCommunityClusterMeta: _isCommunityClusterMeta, _buildClusterLookup: _buildClusterLookup, _isCommunityAssociatedPost: _isCommunityAssociatedPost, _filterNonCommunityFeedPosts: _filterNonCommunityFeedPosts, _feedCacheOwnerId: _feedCacheOwnerId, _hasActiveAuthToken: _hasActiveAuthToken, _getActiveAuthTokenValue: _getActiveAuthTokenValue, _syncFeedSessionOwner: _syncFeedSessionOwner, _getFeedSessionEpoch: _getFeedSessionEpoch, _isBootAuthAttemptCurrent: _isBootAuthAttemptCurrent, _settleBootAuthAttempt: _settleBootAuthAttempt, _createBootAuthAttempt: _createBootAuthAttempt, _isCommunityStreamVisible: _isCommunityStreamVisible, _isVisibleCommunityRequestCurrent: _isVisibleCommunityRequestCurrent, _isBackgroundCommunityRequestCurrent: _isBackgroundCommunityRequestCurrent, _hasActiveVisibleCommunityLoad: _hasActiveVisibleCommunityLoad, _isCommunityWriterCurrent: _isCommunityWriterCurrent, _releaseCommunityUiControls: _releaseCommunityUiControls, _renderCommunityStateToDom: _renderCommunityStateToDom, _clearFeedLocalCaches: _clearFeedLocalCaches, _invalidatePendingFeedRequests: _invalidatePendingFeedRequests, _invalidateFeedSessionRequests: _invalidateFeedSessionRequests, _nextScopedChannelGen: _nextScopedChannelGen, _getScopedChannelGen: _getScopedChannelGen, _beginScopedAsyncRequest: _beginScopedAsyncRequest, _isScopedAsyncRequestCurrent: _isScopedAsyncRequestCurrent };'
      ]
    : [
        'var window = env.window;',
        'var document = env.document;',
        'var navigator = env.navigator;',
        'var localStorage = env.localStorage;',
        'var sessionStorage = env.sessionStorage;',
        'var apiRequest = env.apiRequest;',
        ...stateBinding,
        GET_ACTIVE_UID,
        'var kandidCloudinaryFeedUrl = env.kandidCloudinaryFeedUrl;',
        'var KANDID_FEED_MAIN_MAX_WIDTH = env.KANDID_FEED_MAIN_MAX_WIDTH;',
        'var KANDID_FEED_PIP_MAX_WIDTH = env.KANDID_FEED_PIP_MAX_WIDTH;',
        'var escapeHtml = env.escapeHtml;',
        'var jsAttr = env.jsAttr;',
        'var formatTimeAgoClean = env.formatTimeAgoClean;',
        FORMAT_FEED_CARD_TIME,
        COLLECTIVE_REACTION_PILL,
        'var updateAllMomentTimestamps = env.updateAllMomentTimestamps;',
        'var attachCardInteractions = env.attachCardInteractions;',
        'var switchScreenView = env.switchScreenView;',
        'var switchScreen = env.switchScreen;',
        'var loadCampusScreen = env.loadCampusScreen;',
        'var loadYouScreen = env.loadYouScreen;',
        'var loadGlobalScreen = env.loadGlobalScreen;',
        'var loadCommunityScreen = env.loadCommunityScreen;',
        'var loadNotifications = env.loadNotifications;',
        'var loadChatConversations = env.loadChatConversations;',
        'var closeYouSettings = env.closeYouSettings;',
        'var closeGoogleAuthModal = env.closeGoogleAuthModal;',
        'var closeResetPasswordModal = env.closeResetPasswordModal;',
        'var showToast = env.showToast;',
        'var clearChatCachesForUser = env.clearChatCachesForUser;',
        'var IntersectionObserver = env.IntersectionObserver;',
        'var setTimeout = env.setTimeout;',
        'var clearTimeout = env.clearTimeout;',
        HELPERS,
        LOAD_FEED,
        SETUP_SCROLL,
        LOAD_MORE,
        SELECT_SUB_TAB,
        options.useFirstNearby ? LOAD_NEARBY_FIRST : LOAD_NEARBY,
        LIVE_PULSE,
        RENDER_COMM,
        OPEN_CLUSTER_MODAL,
        SWITCH_ACCOUNT,
        HANDLE_GOOGLE,
        SUBMIT_ONBOARDING,
        CHECK_ONBOARDING,
        SUBMIT_LOGIN,
        SUBMIT_RESET,
        'function renderFeedCards_marker() {}',
        RENDER,
        LOGOUT,
        'env._invalidateFeedFn = _invalidatePendingFeedRequests;',
        'return { window: window, state: state, doc: document, storage: localStorage, sessionStorage: sessionStorage, calls: env.calls, timers: env.timers, setApi: env.setApi, getActiveUserId: getActiveUserId, getStoredAuthToken: getStoredAuthToken, switchScreenView: switchScreenView, selectSubTab: selectSubTab, loadFeedMoments: loadFeedMoments, loadMoreFeedMoments: loadMoreFeedMoments, loadNearbyScreen: loadNearbyScreen, openLivePulse: openLivePulse, renderCommunityCards: renderCommunityCards, openMomentClusterModal: openMomentClusterModal, switchUserAccount: switchUserAccount, checkOnboarding: checkOnboarding, renderFeedCards: renderFeedCards, logoutUser: logoutUser, _feedEnsureState: _feedEnsureState, _isCommunityClusterMeta: _isCommunityClusterMeta, _buildClusterLookup: _buildClusterLookup, _isCommunityAssociatedPost: _isCommunityAssociatedPost, _filterNonCommunityFeedPosts: _filterNonCommunityFeedPosts, _feedCacheOwnerId: _feedCacheOwnerId, _hasActiveAuthToken: _hasActiveAuthToken, _syncFeedSessionOwner: _syncFeedSessionOwner, _clearFeedLocalCaches: _clearFeedLocalCaches, _invalidateFeedSessionRequests: _invalidateFeedSessionRequests };'
      ];

  const factory = new Function('env', factoryParts.join('\n'));

  return factory(env);
}

(async () => {
  const out = {};

  // Scenario A: Personal post label sanitization & non-clickable header across For You (stripped label per #63) + Nearby (plain location per #60) (Test 10)
  {
    const s = makeSandbox('foryou');
    const c = s.doc.getElementById('feedStreamContainer');
    const personalSamplePosts = [
      {
        id: 'p_placeholder',
        author_handle: 'alice',
        campus: 'Near Quad · North City Community',
        location_city: 'Near Quad · North City Community',
        caption: 'Quiet tea',
        main_img: 'a.jpg',
        pip_img: 'b.jpg',
        primary_community_id: '',
        community_id: '',
        community_name: ''
      },
      {
        id: 'p_city_plus_campus',
        author_handle: 'bob',
        campus: 'North City Community',
        location_city: 'Indiranagar, Bengaluru',
        caption: 'Coffee walk',
        main_img: 'a.jpg',
        pip_img: 'b.jpg'
      },
      {
        id: 'p_coincide_comm_name',
        author_handle: 'carol',
        campus: 'North City University',
        location_city: '',
        caption: 'Campus coincidence',
        main_img: 'a.jpg',
        pip_img: 'b.jpg'
      }
    ];
    s.renderFeedCards(personalSamplePosts, c, { append: false, circle: 'foryou' });

    const sNearby = makeSandbox('nearby');
    const cNearby = sNearby.doc.getElementById('nearbyMomentsContainer');
    sNearby.renderFeedCards(personalSamplePosts, cNearby, { append: false, circle: 'nearby' });

    const cNearbyLabelled = sNearby.doc.createElement('div');
    sNearby.renderFeedCards([{
      id: 'p_nearby_labelled',
      author_handle: 'dan',
      campus: 'North City Community',
      location_city: 'Bengaluru',
      location_label: 'Bengaluru · Within 1 km',
      caption: 'Geographic fix',
      main_img: 'a.jpg',
      pip_img: 'b.jpg'
    }], cNearbyLabelled, { append: false, circle: 'nearby' });

    const sLegacy = makeSandbox('campus');
    const cLegacy = sLegacy.doc.createElement('div');
    sLegacy.renderFeedCards(personalSamplePosts, cLegacy);

    out.scenarioA = {
      ids: c.children.map(n => n.dataset && n.dataset.postId).filter(Boolean),
      htmls: c.children.map(n => n.innerHTML),
      nearbyIds: cNearby.children.map(n => n.dataset && n.dataset.postId).filter(Boolean),
      nearbyHtmls: cNearby.children.map(n => n.innerHTML),
      nearbyLabelledHtml: cNearbyLabelled.children.map(n => n.innerHTML),
      legacyIds: cLegacy.children.map(n => n.dataset && n.dataset.postId).filter(Boolean),
      legacyHtmls: cLegacy.children.map(n => n.innerHTML)
    };
  }

  // Scenario B: Stale / contaminated cache + cross-user cache + logout cleanup + defensive API filtering (Test 13)
  {
    const s = makeSandbox('foryou');
    const c = s.doc.getElementById('feedStreamContainer');
    s.storage.setItem('kandid_feed_cache_foryou', JSON.stringify({
      success: true,
      user_id: 'u_viewer_1',
      feed: [
        { id: 'c_leaked_comm', primary_community_id: 'comm_1', caption: 'Leaked cached comm', main_img: 'a.jpg', pip_img: 'b.jpg' },
        { id: 'c_leaked_circle', circle: ' Community ', caption: 'Leaked cached circle', main_img: 'a.jpg', pip_img: 'b.jpg' },
        { id: 'c_leaked_drop', drop_id: 'drop_1', caption: 'Leaked cached drop', main_img: 'a.jpg', pip_img: 'b.jpg' },
        { id: 'c_personal', campus: 'Near Quad · North City Community', location_city: 'Supaul', caption: 'Personal cached', main_img: 'a.jpg', pip_img: 'b.jpg' }
      ],
      next_cursor: '',
      has_more: false
    }));
    // Network fails offline: sanitized cache must keep only c_personal and strip dirty items on disk
    s.setApi(async () => ({ success: false, error: 'offline' }));
    await s.loadFeedMoments('foryou');
    const offlineIds = c.children.map(n => n.dataset && n.dataset.postId).filter(Boolean);
    const sanitizedCache = JSON.parse(s.storage.getItem('kandid_feed_cache_foryou'));

    // Cross-user cache must be evicted cleanly
    s.storage.setItem('kandid_feed_cache_foryou', JSON.stringify({
      success: true,
      user_id: 'u_previous_user',
      feed: [{ id: 'c_prev_user_post', caption: 'Other user post', main_img: 'a.jpg', pip_img: 'b.jpg' }],
      next_cursor: '',
      has_more: false
    }));
    s.setApi(async () => ({
      success: true,
      feed: [
        { id: 'api_comm_sneak', primary_community_id: 'comm_9', main_img: 'a.jpg', pip_img: 'b.jpg' },
        { id: 'api_ok', location_city: 'Patna', main_img: 'a.jpg', pip_img: 'b.jpg' }
      ],
      next_cursor: 'cur1',
      has_more: true
    }));
    await s.loadFeedMoments('foryou');
    const apiIds = c.children.map(n => n.dataset && n.dataset.postId).filter(Boolean);

    // Defensive filtering on loadMoreFeedMoments pagination
    s.setApi(async () => ({
      success: true,
      feed: [
        { id: 'page2_comm_sneak', context_community_id: 'comm_2', main_img: 'a.jpg', pip_img: 'b.jpg' },
        { id: 'page2_ok', location_city: 'Delhi', main_img: 'a.jpg', pip_img: 'b.jpg' }
      ],
      next_cursor: '',
      has_more: false
    }));
    s.state.feedState.foryou.nextCursor = 'cur1';
    s.state.feedState.foryou.hasMore = true;
    await s.loadMoreFeedMoments('foryou');
    const afterMoreIds = c.children.map(n => n.dataset && n.dataset.postId).filter(Boolean);

    // Logout clears feed caches while preserving unrelated user preferences
    s.storage.setItem('kandid_feed_cache_nearby', '{"feed":[]}');
    s.storage.setItem('kandid_unrelated_pref', 'keep_me');
    s.logoutUser();

    out.scenarioB = {
      offlineIds,
      sanitizedCacheIds: sanitizedCache.feed.map(x => x.id),
      apiIds,
      afterMoreIds,
      cacheClearedForyou: s.storage.getItem('kandid_feed_cache_foryou') === null,
      cacheClearedNearby: s.storage.getItem('kandid_feed_cache_nearby') === null,
      unrelatedKept: s.storage.getItem('kandid_unrelated_pref') === 'keep_me'
    };
  }

  // Scenario C: Active loadNearbyScreen filters defensively, clears stale nearby cache, uses plain location text
  {
    const s = makeSandbox('nearby');
    s.storage.setItem('kandid_feed_cache_nearby', JSON.stringify({
      feed: [{ id: 'stale_near_comm', primary_community_id: 'comm_1' }]
    }));
    s.setApi(async () => ({
      success: true,
      feed: [
        { id: 'near_comm_leak', primary_community_id: 'comm_1', main_img: 'a.jpg', pip_img: 'b.jpg' },
        { id: 'near_personal', campus: 'North City Community', location_city: 'Near Quad · North City Community', main_img: 'a.jpg', pip_img: 'b.jpg' }
      ]
    }));
    await s.loadNearbyScreen();
    const nearbyBox = s.doc.getElementById('nearbyMomentsContainer');
    const innerHtml = nearbyBox.children.map(ch => ch.children.map(card => card.innerHTML).join('')).join('');
    out.scenarioC = {
      cacheRemoved: s.storage.getItem('kandid_feed_cache_nearby') === null,
      cardIds: nearbyBox.children.flatMap(ch => ch.children.map(card => card.dataset.postId)),
      hasOpenCampusPage: innerHtml.includes('openCampusPage'),
      hasMisleadingLabel: innerHtml.includes('NORTH CITY COMMUNITY')
    };
  }

  // Scenario D: Genuine community moments keep openCampusPage navigation in COMMUNITY & Live Pulse (Test 11)
  {
    const s = makeSandbox('foryou'); // Deliberately start from 'foryou' tab to verify options.communityContext overrides it
    const commContainer = s.doc.getElementById('campusMomentsContainer');
    s.renderCommunityCards([
      {
        id: 'comm_card_1',
        community_name: 'Public Builders Hub',
        primary_community_id: 'comm_sep_public',
        community_visibility: 'public',
        location_city: 'Indiranagar',
        main_img: 'a.jpg',
        pip_img: 'b.jpg'
      }
    ], commContainer, 'stream');

    s.setApi(async () => ({
      success: true,
      community: { id: 'comm_sep_public', name: 'Public Builders Hub', location: 'Bengaluru', active_count: 1 },
      moments: [
        {
          id: 'pulse_card_1',
          primary_community_id: 'comm_sep_public',
          location_city: 'Indiranagar',
          main_img: 'a.jpg',
          pip_img: 'b.jpg'
        }
      ]
    }));
    await s.openLivePulse('Public Builders Hub');
    const pulseContainer = s.doc.getElementById('livePulseMomentsContainer');
    const pulseHtml = pulseContainer.children.map(n => n.innerHTML).join('');
    const commHtml = commContainer.children.map(n => n.innerHTML).join('');

    out.scenarioD = {
      commHasOpenCampusPage: commHtml.includes('openCampusPage(') && commHtml.includes('Public Builders Hub'),
      pulseHasOpenCampusPage: pulseHtml.includes('openCampusPage(') && pulseHtml.includes('Public Builders Hub'),
      pulseLabel: pulseHtml.includes('PUBLIC BUILDERS HUB')
    };
  }

  // Scenario E: Fix A — cluster_id filtering using authoritative cluster metadata without heuristics or blanket rejection
  {
    const s = makeSandbox('foryou');
    const feedContainer = s.doc.getElementById('feedStreamContainer');

    // E1: Cached/response feed carries authoritative clusters map
    s.storage.setItem('kandid_feed_cache_foryou', JSON.stringify({
      success: true,
      user_id: 'u_viewer_1',
      clusters: {
        cls_comm_map: { id: 'cls_comm_map', cluster_type: 'community', community_id: 'comm_pub_1' },
        cls_pers_map: { id: 'cls_pers_map', cluster_type: 'context', community_id: '', drop_id: '' }
      },
      feed: [
        { id: 'p_comm_cls_only', cluster_id: 'cls_comm_map', location_city: 'Indiranagar', main_img: 'a.jpg', pip_img: 'b.jpg' },
        { id: 'p_pers_cls', cluster_id: 'cls_pers_map', location_city: 'Koramangala', main_img: 'a.jpg', pip_img: 'b.jpg' },
        { id: 'p_unknown_cls', cluster_id: 'cls_unknown_xyz', campus: 'North City Community', location_city: 'HSR Layout', main_img: 'a.jpg', pip_img: 'b.jpg' }
      ]
    }));
    s.setApi(async () => ({ success: false, error: 'offline' }));
    await s.loadFeedMoments('foryou');
    const e1OfflineIds = feedContainer.children.map(n => n.dataset && n.dataset.postId).filter(Boolean);
    const e1SanitizedIds = JSON.parse(s.storage.getItem('kandid_feed_cache_foryou')).feed.map(x => x.id);

    // E2: Community cluster learned via openMomentClusterModal & renderCommunityCards excludes cluster-only cached post offline
    const s2 = makeSandbox('foryou');
    s2.setApi(async (url) => {
      if (url.startsWith('/api/cluster/cls_modal_comm')) {
        return {
          success: true,
          cluster: { id: 'cls_modal_comm', cluster_type: 'community', community_id: 'comm_pub_1', perspectives: [], participants: [] }
        };
      }
      if (url.startsWith('/api/cluster/cls_modal_pers')) {
        return {
          success: true,
          cluster: { id: 'cls_modal_pers', cluster_type: 'context', community_id: '', drop_id: '', perspectives: [], participants: [] }
        };
      }
      return { success: false, error: 'offline' };
    });
    await s2.openMomentClusterModal('cls_modal_comm', 'orig_comm');
    await s2.openMomentClusterModal('cls_modal_pers', 'orig_pers');
    s2.renderCommunityCards([
      { id: 'cm_rendered', cluster_id: 'cls_rendered_comm', primary_community_id: 'comm_pub_2', community_visibility: 'public', main_img: 'a.jpg', pip_img: 'b.jpg' }
    ], s2.doc.getElementById('campusMomentsContainer'), 'stream');

    s2.storage.setItem('kandid_feed_cache_foryou', JSON.stringify({
      success: true,
      user_id: 'u_viewer_1',
      feed: [
        { id: 'sneak_modal_comm', cluster_id: 'cls_modal_comm', main_img: 'a.jpg', pip_img: 'b.jpg' },
        { id: 'sneak_card_comm', cluster_id: 'cls_rendered_comm', main_img: 'a.jpg', pip_img: 'b.jpg' },
        { id: 'keep_modal_pers', cluster_id: 'cls_modal_pers', main_img: 'a.jpg', pip_img: 'b.jpg' },
        { id: 'keep_unknown_cls', cluster_id: 'cls_brand_new_no_meta', campus: 'North City Community', main_img: 'a.jpg', pip_img: 'b.jpg' }
      ]
    }));
    const c2 = s2.doc.getElementById('feedStreamContainer');
    await s2.loadFeedMoments('foryou');
    const e2OfflineIds = c2.children.map(n => n.dataset && n.dataset.postId).filter(Boolean);

    out.scenarioE = {
      e1OfflineIds,
      e1SanitizedIds,
      e2OfflineIds,
      unknownClassifiedAsComm: s2._isCommunityAssociatedPost({ id: 'u', cluster_id: 'cls_no_meta_at_all', campus: 'North City Community' }),
      personalClassifiedAsComm: s2._isCommunityAssociatedPost({ id: 'p', cluster_id: 'cls_modal_pers' }),
      commClassifiedAsComm: s2._isCommunityAssociatedPost({ id: 'c', cluster_id: 'cls_modal_comm' })
    };
  }

  // Scenario F: Fix B — strict owner check (ownerless legacy cache rejection, cross-user eviction, account switch, anonymous, logout)
  {
    const s = makeSandbox('foryou');
    s.state.token = 'tok_alice';
    s.state.currentUser = { id: 'u_alice', campus: 'North City University' };
    s.storage.setItem('kandid_unrelated_pref', 'preserve_me');
    const c = s.doc.getElementById('feedStreamContainer');

    // F1: Authenticated user + ownerless legacy cache -> evicted and NOT rendered offline
    s.storage.setItem('kandid_feed_cache_foryou', JSON.stringify({
      success: true,
      feed: [{ id: 'legacy_ownerless_post', location_city: 'Patna', main_img: 'a.jpg', pip_img: 'b.jpg' }]
    }));
    s.setApi(async () => ({ success: false, error: 'offline' }));
    await s.loadFeedMoments('foryou');
    const ownerlessRenderedIds = c.children.map(n => n.dataset && n.dataset.postId).filter(Boolean);
    const ownerlessEvicted = s.storage.getItem('kandid_feed_cache_foryou') === null;

    // F2: Authenticated user + another user's cache -> evicted and NOT rendered offline
    s.storage.setItem('kandid_feed_cache_foryou', JSON.stringify({
      success: true,
      user_id: 'u_bob',
      feed: [{ id: 'bob_private_post', location_city: 'Delhi', main_img: 'a.jpg', pip_img: 'b.jpg' }]
    }));
    await s.loadFeedMoments('foryou');
    const crossUserRenderedIds = c.children.map(n => n.dataset && n.dataset.postId).filter(Boolean);
    const crossUserEvicted = s.storage.getItem('kandid_feed_cache_foryou') === null;

    // F3: Authenticated network fetch writes user_id, and matching cache is retained offline
    s.setApi(async () => ({
      success: true,
      feed: [{ id: 'alice_post_1', location_city: 'Bengaluru', main_img: 'a.jpg', pip_img: 'b.jpg' }],
      next_cursor: '',
      has_more: false
    }));
    await s.loadFeedMoments('foryou');
    const writtenCache = JSON.parse(s.storage.getItem('kandid_feed_cache_foryou'));

    s.setApi(async () => ({ success: false, error: 'offline' }));
    await s.loadFeedMoments('foryou');
    const matchingCacheIds = c.children.map(n => n.dataset && n.dataset.postId).filter(Boolean);

    // F4: Account switch u_alice -> u_bob in same session clears previous user's cache & DOM
    s.state.currentUser = { id: 'u_bob', campus: 'Delhi' };
    s.state.token = 'tok_bob';
    await s.loadFeedMoments('foryou');
    const afterSwitchIds = c.children.map(n => n.dataset && n.dataset.postId).filter(Boolean);
    const cacheClearedOnSwitch = s.storage.getItem('kandid_feed_cache_foryou') === null;

    // F5: Logout clears feed & cluster caches while preserving unrelated storage
    s.storage.setItem('kandid_feed_cache_foryou', '{"user_id":"u_bob","feed":[]}');
    s.storage.setItem('kandid_feed_cache_nearby', '{"user_id":"u_bob","feed":[]}');
    s.storage.setItem('kandid_cluster_metadata_cache', '{"user_id":"u_bob","clusters":{}}');
    s.logoutUser();
    const logoutClearedAllFeed = (
      s.storage.getItem('kandid_feed_cache_foryou') === null &&
      s.storage.getItem('kandid_feed_cache_nearby') === null &&
      s.storage.getItem('kandid_cluster_metadata_cache') === null
    );
    const unrelatedPreserved = s.storage.getItem('kandid_unrelated_pref') === 'preserve_me';

    // F6: Anonymous session rejects user-owned & legacy unlabelled caches, preserves explicit anonymous-scoped cache
    const sa = makeSandbox('foryou');
    sa.state.currentUser = null;
    sa.state.token = null;
    const ca = sa.doc.getElementById('feedStreamContainer');
    sa.storage.setItem('kandid_feed_cache_foryou', JSON.stringify({
      success: true,
      user_id: 'u_alice',
      feed: [{ id: 'auth_only_post', main_img: 'a.jpg', pip_img: 'b.jpg' }]
    }));
    sa.setApi(async () => ({ success: false, error: 'offline' }));
    await sa.loadFeedMoments('foryou');
    const anonRejectedUserCache = ca.children.map(n => n.dataset && n.dataset.postId).filter(Boolean).length === 0 &&
      sa.storage.getItem('kandid_feed_cache_foryou') === null;

    sa.storage.setItem('kandid_feed_cache_foryou', JSON.stringify({
      success: true,
      feed: [{ id: 'legacy_unscoped', main_img: 'a.jpg', pip_img: 'b.jpg' }]
    }));
    await sa.loadFeedMoments('foryou');
    const anonRejectedLegacyCache = ca.children.map(n => n.dataset && n.dataset.postId).filter(Boolean).length === 0 &&
      sa.storage.getItem('kandid_feed_cache_foryou') === null;

    sa.setApi(async () => ({
      success: true,
      feed: [{ id: 'anon_public_post', main_img: 'a.jpg', pip_img: 'b.jpg' }],
      next_cursor: '',
      has_more: false
    }));
    await sa.loadFeedMoments('foryou');
    const anonWritten = JSON.parse(sa.storage.getItem('kandid_feed_cache_foryou'));
    sa.setApi(async () => ({ success: false, error: 'offline' }));
    await sa.loadFeedMoments('foryou');
    const anonOfflineIds = ca.children.map(n => n.dataset && n.dataset.postId).filter(Boolean);

    out.scenarioF = {
      ownerlessRenderedIds,
      ownerlessEvicted,
      crossUserRenderedIds,
      crossUserEvicted,
      writtenUserId: writtenCache && writtenCache.user_id,
      writtenScope: writtenCache && writtenCache.cache_scope,
      matchingCacheIds,
      afterSwitchIds,
      cacheClearedOnSwitch,
      logoutClearedAllFeed,
      unrelatedPreserved,
      anonRejectedUserCache,
      anonRejectedLegacyCache,
      anonWrittenHasUserId: Object.prototype.hasOwnProperty.call(anonWritten || {}, 'user_id'),
      anonWrittenScope: anonWritten && anonWritten.cache_scope,
      anonOfflineIds
    };
  }

  // Scenario G: Fix 2 — Backend primary_moment & originator_moment cluster metadata shapes + single-cluster indexing
  {
    const s = makeSandbox('foryou');
    s.state.token = 'tok_cls';
    s.state.currentUser = { id: 'u_cls_viewer' };

    // Untyped cluster objects lacking top-level community_id and cluster_type
    const primaryMomentCommCluster = {
      id: 'cls_pm_comm',
      primary_moment: { id: 'p_pm_orig', primary_community_id: 'comm_pub_1', campus: 'Quad' }
    };
    const primaryMomentPersCluster = {
      id: 'cls_pm_pers',
      primary_moment: { id: 'p_pm_pers_orig', campus: 'North City Community', location_city: 'Supaul' }
    };
    const origMomentCommCluster = {
      id: 'cls_om_comm',
      originator_moment: { id: 'p_om_orig', drop_id: 'drop_1' }
    };

    const singlePmLookup = s._buildClusterLookup(primaryMomentCommCluster);
    const singleOmLookup = s._buildClusterLookup(origMomentCommCluster);
    const pmFilteredFeed = s._filterNonCommunityFeedPosts([
      { id: 'post_pm_comm', cluster_id: 'cls_pm_comm', main_img: 'a.jpg', pip_img: 'b.jpg' },
      { id: 'post_om_comm', cluster_id: 'cls_om_comm', main_img: 'a.jpg', pip_img: 'b.jpg' },
      { id: 'post_pm_pers', cluster_id: 'cls_pm_pers', campus: 'North City Community', main_img: 'a.jpg', pip_img: 'b.jpg' },
      { id: 'post_unknown_only', cluster_id: 'cls_never_seen', campus: 'North City Community', main_img: 'a.jpg', pip_img: 'b.jpg' }
    ], {
      clusters: {
        cls_pm_comm: primaryMomentCommCluster,
        cls_om_comm: origMomentCommCluster,
        cls_pm_pers: primaryMomentPersCluster
      }
    });

    // End-to-end /api/cluster/:id backend payload shape carrying primary_moment with empty top-level community_id
    s.setApi(async (url) => {
      if (url.startsWith('/api/cluster/cls_backend_pm')) {
        return {
          success: true,
          cluster: {
            id: 'cls_backend_pm',
            cluster_type: 'context',
            community_id: '',
            drop_id: '',
            primary_moment: { id: 'orig_m_1', primary_community_id: 'comm_pub_2' },
            perspectives: [],
            participants: []
          }
        };
      }
      return { success: false, error: 'offline' };
    });
    await s.openMomentClusterModal('cls_backend_pm', 'orig_m_1');
    s.storage.setItem('kandid_feed_cache_foryou', JSON.stringify({
      success: true,
      user_id: 'u_cls_viewer',
      feed: [
        { id: 'offline_sneak_pm', cluster_id: 'cls_backend_pm', main_img: 'a.jpg', pip_img: 'b.jpg' },
        { id: 'offline_keep_unknown', cluster_id: 'cls_offline_unknown', campus: 'North City Community', main_img: 'a.jpg', pip_img: 'b.jpg' }
      ]
    }));
    const containerG = s.doc.getElementById('feedStreamContainer');
    await s.loadFeedMoments('foryou');

    out.scenarioG = {
      pmMetaClassified: s._isCommunityClusterMeta(primaryMomentCommCluster),
      pmPersonalClassified: s._isCommunityClusterMeta(primaryMomentPersCluster),
      omMetaClassified: s._isCommunityClusterMeta(origMomentCommCluster),
      pmSingleIndexed: Boolean(singlePmLookup && singlePmLookup.cls_pm_comm),
      omSingleIndexed: Boolean(singleOmLookup && singleOmLookup.cls_om_comm),
      pmSingleDirectAssoc: s._isCommunityAssociatedPost({ id: 'x1', cluster_id: 'cls_pm_comm' }, primaryMomentCommCluster),
      omSingleDirectAssoc: s._isCommunityAssociatedPost({ id: 'x2', cluster_id: 'cls_om_comm' }, origMomentCommCluster),
      pmFilteredIds: pmFilteredFeed.map(x => x.id),
      modalPmOfflineDomIds: containerG.children.map(n => n.dataset && n.dataset.postId).filter(Boolean),
      modalPmPersistedIsComm: Boolean(s.state.clusterMetadataById.cls_backend_pm && s.state.clusterMetadataById.cls_backend_pm.is_community)
    };
  }

  // Scenario H: Fix 1 — Concurrent async session-transition & screen/tab race protection
  {
    function makeDeferredEnv(initialCircle, userId, token, opts) {
      const s = makeSandbox(initialCircle, opts);
      s.state.currentUser = userId ? { id: userId } : null;
      s.state.token = token || null;
      s.state._activeFeedSessionOwnerKey = userId ? ('user:' + userId) : (token ? 'auth_pending' : 'anon');
      if (token) s.storage.setItem('kandid_token', token);
      if (userId) s.storage.setItem('kandid_user', JSON.stringify({ id: userId }));
      const pending = [];
      s.setApi((url, reqOpts) => new Promise(resolve => pending.push({ url, reqOpts, resolve })));
      return { s, pending };
    }

    // H1: FOR YOU Alice request in flight -> logoutUser() -> switch to Bob -> Alice's stale response resolves
    const h1 = makeDeferredEnv('foryou', 'u_alice', 'tok_alice');
    const pAliceFy = h1.s.loadFeedMoments('foryou');
    h1.s.logoutUser();
    h1.s.state.currentUser = { id: 'u_bob' };
    h1.s.state.token = 'tok_bob';
    h1.s.storage.setItem('kandid_token', 'tok_bob');
    h1.s.storage.setItem('kandid_user', JSON.stringify({ id: 'u_bob' }));
    h1.pending[0].resolve({
      success: true,
      feed: [{ id: 'alice_private_m1', is_private: 1, location_city: 'Supaul', main_img: 'a.jpg', pip_img: 'b.jpg' }],
      next_cursor: 'cur_alice',
      has_more: true
    });
    await pAliceFy;
    const h1CacheAfterAlice = h1.s.storage.getItem('kandid_feed_cache_foryou');
    const h1DomAfterAlice = h1.s.doc.getElementById('feedStreamContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);
    const h1MomentCacheAfterAlice = Object.keys(h1.s.state.momentCache || {});

    // Bob now loads his own feed and paginates -> legitimate current-session load & pagination still succeed
    const pBobFy = h1.s.loadFeedMoments('foryou');
    h1.pending[1].resolve({
      success: true,
      feed: [{ id: 'bob_post_1', location_city: 'Delhi', main_img: 'a.jpg', pip_img: 'b.jpg' }],
      next_cursor: 'bob_cur_1',
      has_more: true
    });
    await pBobFy;
    const pBobMore = h1.s.loadMoreFeedMoments('foryou');
    h1.pending[2].resolve({
      success: true,
      feed: [{ id: 'bob_post_2', location_city: 'Delhi', main_img: 'a.jpg', pip_img: 'b.jpg' }],
      next_cursor: '',
      has_more: false
    });
    await pBobMore;
    const h1BobIds = h1.s.doc.getElementById('feedStreamContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);
    const h1BobCache = JSON.parse(h1.s.storage.getItem('kandid_feed_cache_foryou') || 'null');

    // H1b: Alice resolves AFTER Bob already started/rendered his feed -> cannot clobber Bob's cache, DOM, momentCache, or cursor
    const h1b = makeDeferredEnv('foryou', 'u_alice', 'tok_alice');
    const pSlowAlice = h1b.s.loadFeedMoments('foryou');
    h1b.s.logoutUser();
    h1b.s.state.currentUser = { id: 'u_bob' };
    h1b.s.state.token = 'tok_bob';
    h1b.s.storage.setItem('kandid_token', 'tok_bob');
    h1b.s.storage.setItem('kandid_user', JSON.stringify({ id: 'u_bob' }));
    const pFastBob = h1b.s.loadFeedMoments('foryou');
    h1b.pending[1].resolve({
      success: true,
      feed: [{ id: 'bob_own_1', location_city: 'Patna', main_img: 'a.jpg', pip_img: 'b.jpg' }],
      next_cursor: 'cur_bob',
      has_more: true
    });
    await pFastBob;
    h1b.pending[0].resolve({
      success: true,
      feed: [{ id: 'alice_clobber_attempt', is_private: 1, location_city: 'Jaipur', main_img: 'a.jpg', pip_img: 'b.jpg' }],
      next_cursor: 'cur_evil',
      has_more: false
    });
    await pSlowAlice;
    const h1bDomIds = h1b.s.doc.getElementById('feedStreamContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);
    const h1bCache = JSON.parse(h1b.s.storage.getItem('kandid_feed_cache_foryou') || 'null');
    const h1bMomentCacheKeys = Object.keys(h1b.s.state.momentCache || {});

    const flushMicrotasks = () => new Promise(resolve => setImmediate(resolve));

    // H2: NEARBY active loadNearbyScreen — Alice in flight -> logoutUser() -> switch to Bob -> Alice resolves late
    const h2 = makeDeferredEnv('nearby', 'u_alice', 'tok_alice');
    const pAliceNb = h2.s.loadNearbyScreen();
    await flushMicrotasks();
    h2.s.logoutUser();
    h2.s.state.currentUser = { id: 'u_bob' };
    h2.s.state.token = 'tok_bob';
    h2.s.storage.setItem('kandid_token', 'tok_bob');
    h2.s.storage.setItem('kandid_user', JSON.stringify({ id: 'u_bob' }));
    h2.pending[0].resolve({
      success: true,
      feed: [{ id: 'alice_nearby_priv', is_private: 1, location_city: 'Supaul', main_img: 'a.jpg', pip_img: 'b.jpg' }]
    });
    await pAliceNb;
    const h2DomIds = h2.s.doc.getElementById('nearbyMomentsContainer').children.flatMap(ch => ch.children.map(c => c.dataset && c.dataset.postId)).filter(Boolean);
    const h2MomentCacheKeys = Object.keys(h2.s.state.momentCache || {});

    // H3: NEARBY first (shadowed) loadNearbyScreen — Alice in flight -> logoutUser() -> switch to Bob -> Alice resolves late
    const h3 = makeDeferredEnv('nearby', 'u_alice', 'tok_alice', { useFirstNearby: true });
    h3.s.storage.setItem('kandid_location_status', 'granted');
    const pAliceNbFirst = h3.s.loadNearbyScreen();
    await flushMicrotasks();
    h3.s.logoutUser();
    h3.s.state.currentUser = { id: 'u_bob' };
    h3.s.state.token = 'tok_bob';
    h3.pending[0].resolve({
      success: true,
      feed: [{ id: 'alice_first_nearby_priv', is_private: 1, location_city: 'Supaul', main_img: 'a.jpg', pip_img: 'b.jpg' }]
    });
    await pAliceNbFirst;
    const h3DomIds = h3.s.doc.getElementById('nearbyMomentsContainer').children.map(c => c.dataset && c.dataset.postId).filter(Boolean);
    const h3MomentCacheKeys = Object.keys(h3.s.state.momentCache || {});

    // H4: Anonymous -> in-page Auth transitions (submitUserLogin, handleGoogleCredentialResponse, submitFinalOnboarding, submitResetPassword, checkOnboarding, switchUserAccount)

    async function runAuthTransitionCheck(triggerFn) {
      const ha = makeDeferredEnv('foryou', null, null);
      const pAnon = ha.s.loadFeedMoments('foryou');
      await flushMicrotasks();
      const authPromise = triggerFn(ha);
      await flushMicrotasks();
      // Resolve auth call before anon feed call resolves
      const authReq = ha.pending[1];
      authReq.resolve(authReq._authReply);
      await flushMicrotasks();
      const postAuthFeedReq = ha.pending[2];
      if (postAuthFeedReq && postAuthFeedReq.url.indexOf('/api/feed') === 0) {
        postAuthFeedReq.resolve({
          success: true,
          feed: [{ id: 'authed_post', location_city: 'Bengaluru', main_img: 'a.jpg', pip_img: 'b.jpg' }],
          next_cursor: '',
          has_more: false
        });
      }
      await authPromise;
      // Now stale anonymous response settles late
      ha.pending[0].resolve({
        success: true,
        feed: [{ id: 'stale_anon_post', location_city: 'Old', main_img: 'a.jpg', pip_img: 'b.jpg' }],
        next_cursor: 'cur_anon',
        has_more: true
      });
      await pAnon;
      const domIds = ha.s.doc.getElementById('feedStreamContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);
      const cached = JSON.parse(ha.s.storage.getItem('kandid_feed_cache_foryou') || 'null');
      return {
        staleRejectedFromDom: !domIds.includes('stale_anon_post'),
        staleRejectedFromCache: !(cached && cached.feed.some(x => x.id === 'stale_anon_post')),
        staleRejectedFromMomentCache: !Object.prototype.hasOwnProperty.call(ha.s.state.momentCache || {}, 'stale_anon_post'),
        cacheOwner: cached && cached.user_id
      };
    }

    const loginTransition = await runAuthTransitionCheck((ha) => {
      ha.s.doc.getElementById('loginIdentifier').value = 'bob';
      ha.s.doc.getElementById('loginPassword').value = 'secret';
      const p = ha.s.window.submitUserLogin();
      ha.pending[1]._authReply = { success: true, token: 'tok_bob_login', user: { id: 'u_bob_login', name: 'Bob' } };
      return p;
    });

    const googleTransition = await runAuthTransitionCheck((ha) => {
      const p = ha.s.window.handleGoogleCredentialResponse({ credential: 'goog_tok' });
      ha.pending[1]._authReply = { success: true, status: 'ACTIVE_USER', token: 'tok_bob_goog', user: { id: 'u_bob_goog', handle: 'bobg' } };
      return p;
    });

    const onboardingTransition = await runAuthTransitionCheck((ha) => {
      ha.s.doc.getElementById('final-name').value = 'Bob';
      ha.s.doc.getElementById('final-email').value = 'bob@test.local';
      ha.s.doc.getElementById('final-username').value = 'bobonb';
      ha.s.doc.getElementById('final-password').value = 'pass1234';
      const p = ha.s.window.submitFinalOnboarding();
      ha.pending[1]._authReply = { success: true, token: 'tok_bob_onb', user: { id: 'u_bob_onb', handle: 'bobonb' } };
      return p;
    });

    const resetTransition = await runAuthTransitionCheck((ha) => {
      ha.s.doc.getElementById('resetIdentifier').value = 'bob@test.local';
      ha.s.doc.getElementById('resetOtpCode').value = '123456';
      ha.s.doc.getElementById('resetNewPassword').value = 'newpass123';
      const p = ha.s.window.submitResetPassword();
      ha.pending[1]._authReply = { success: true, token: 'tok_bob_rst', user: { id: 'u_bob_rst', name: 'Bob' } };
      return p;
    });

    // H5: checkOnboarding user mismatch + invalid token + switchUserAccount + sub-tab / screen switch + loadMoreFeedMoments race
    const hc = makeDeferredEnv('foryou', 'u_alice', 'tok_alice');
    const pAliceBeforeMeMismatch = hc.s.loadFeedMoments('foryou');
    await flushMicrotasks();
    const pMe = hc.s.checkOnboarding();
    await flushMicrotasks();
    hc.pending[1].resolve({ success: true, user: { id: 'u_charlie', handle: 'charlie' } });
    await pMe;
    hc.pending[0].resolve({
      success: true,
      feed: [{ id: 'stale_pre_me_post', is_private: 1, location_city: 'X', main_img: 'a.jpg', pip_img: 'b.jpg' }]
    });
    await pAliceBeforeMeMismatch;
    const checkMeMismatchRejected = (
      hc.s.storage.getItem('kandid_feed_cache_foryou') === null &&
      hc.s.doc.getElementById('feedStreamContainer').children.length === 0 &&
      !hc.s.state.momentCache.stale_pre_me_post
    );

    const hsw = makeDeferredEnv('foryou', 'u_alice', 'tok_alice');
    const pAliceBeforeSwitchAcct = hsw.s.loadFeedMoments('foryou');
    await flushMicrotasks();
    const pSw = hsw.s.switchUserAccount('bob');
    await flushMicrotasks();
    hsw.pending[1].resolve({ success: true, token: 'tok_bob_sw', user: { id: 'u_bob_sw', handle: 'bob' } });
    await flushMicrotasks();
    if (hsw.pending[2] && hsw.pending[2].url.indexOf('/api/feed') === 0) {
      hsw.pending[2].resolve({ success: true, feed: [{ id: 'bob_sw_ok', main_img: 'a.jpg', pip_img: 'b.jpg' }], next_cursor: '', has_more: false });
    }
    await pSw;
    hsw.pending[0].resolve({
      success: true,
      feed: [{ id: 'alice_pre_switch_post', is_private: 1, main_img: 'a.jpg', pip_img: 'b.jpg' }]
    });
    await pAliceBeforeSwitchAcct;
    const switchAcctDomIds = hsw.s.doc.getElementById('feedStreamContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);

    // Sub-tab / screen switch & pagination invalidation
    const hnav = makeDeferredEnv('foryou', 'u_alice', 'tok_alice');
    const pFyTab = hnav.s.loadFeedMoments('foryou');
    hnav.s.selectSubTab('nearby');
    hnav.pending[0].resolve({
      success: true,
      feed: [{ id: 'late_foryou_after_tab_switch', main_img: 'a.jpg', pip_img: 'b.jpg' }]
    });
    await pFyTab;
    const tabSwitchRejected = (
      hnav.s.storage.getItem('kandid_feed_cache_foryou') === null &&
      hnav.s.doc.getElementById('feedStreamContainer').children.length === 0 &&
      !hnav.s.state.momentCache.late_foryou_after_tab_switch
    );

    const hpg = makeDeferredEnv('foryou', 'u_alice', 'tok_alice');
    const pPage1 = hpg.s.loadFeedMoments('foryou');
    hpg.pending[0].resolve({
      success: true,
      feed: [{ id: 'alice_p1', main_img: 'a.jpg', pip_img: 'b.jpg' }],
      next_cursor: 'c1',
      has_more: true
    });
    await pPage1;
    const pPage2 = hpg.s.loadMoreFeedMoments('foryou');
    hpg.s.logoutUser();
    hpg.s.state.currentUser = { id: 'u_bob' };
    hpg.s.state.token = 'tok_bob';
    hpg.pending[1].resolve({
      success: true,
      feed: [{ id: 'alice_p2_leaked', is_private: 1, main_img: 'a.jpg', pip_img: 'b.jpg' }],
      next_cursor: 'c2',
      has_more: false
    });
    await pPage2;
    const staleMoreRejected = (
      hpg.s.doc.getElementById('feedStreamContainer').children.length === 0 &&
      !hpg.s.state.momentCache.alice_p2_leaked
    );

    // Same-session superseded reload (pull-to-refresh) + screen switch invalidation + invalid-token checkOnboarding
    const hrefresh = makeDeferredEnv('foryou', 'u_alice', 'tok_alice');
    const pOldRefresh = hrefresh.s.loadFeedMoments('foryou');
    const pNewRefresh = hrefresh.s.loadFeedMoments('foryou', true);
    hrefresh.pending[1].resolve({
      success: true,
      feed: [{ id: 'newer_refresh_post', location_city: 'Kochi', main_img: 'a.jpg', pip_img: 'b.jpg' }],
      next_cursor: '',
      has_more: false
    });
    await pNewRefresh;
    hrefresh.pending[0].resolve({
      success: true,
      feed: [{ id: 'older_refresh_post', location_city: 'OldCity', main_img: 'a.jpg', pip_img: 'b.jpg' }],
      next_cursor: '',
      has_more: false
    });
    await pOldRefresh;
    const supersededRefreshDomIds = hrefresh.s.doc.getElementById('feedStreamContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);

    const hscr = makeDeferredEnv('nearby', 'u_alice', 'tok_alice');
    const pNbBeforeLeave = hscr.s.loadNearbyScreen();
    await flushMicrotasks();
    hscr.s.switchScreenView('you');
    hscr.pending[0].resolve({
      success: true,
      feed: [{ id: 'late_nearby_after_leave', main_img: 'a.jpg', pip_img: 'b.jpg' }]
    });
    await pNbBeforeLeave;
    const screenLeaveRejected = (
      hscr.s.doc.getElementById('nearbyMomentsContainer').children.length === 0 &&
      !hscr.s.state.momentCache.late_nearby_after_leave
    );

    const hinv = makeDeferredEnv('foryou', 'u_alice', 'tok_alice');
    const pFyBeforeInvalid = hinv.s.loadFeedMoments('foryou');
    await flushMicrotasks();
    const pMeInv = hinv.s.checkOnboarding();
    await flushMicrotasks();
    hinv.pending[1].resolve({ success: false, error: 'Unauthorized' });
    await pMeInv;
    hinv.pending[0].resolve({
      success: true,
      feed: [{ id: 'alice_after_invalid_tok', is_private: 1, main_img: 'a.jpg', pip_img: 'b.jpg' }]
    });
    await pFyBeforeInvalid;
    const invalidTokenRejected = (
      hinv.s.storage.getItem('kandid_feed_cache_foryou') === null &&
      hinv.s.doc.getElementById('feedStreamContainer').children.length === 0 &&
      !hinv.s.state.momentCache.alice_after_invalid_tok
    );

    out.scenarioH = {
      h1CacheCleared: h1CacheAfterAlice === null,
      h1DomAfterAlice,
      h1MomentCacheAfterAlice,
      h1BobIds,
      h1BobCacheOwner: h1BobCache && h1BobCache.user_id,
      h1bDomIds,
      h1bCacheOwner: h1bCache && h1bCache.user_id,
      h1bCacheIds: h1bCache && h1bCache.feed.map(x => x.id),
      h1bMomentCacheKeys,
      h2DomIds,
      h2MomentCacheKeys,
      h3DomIds,
      h3MomentCacheKeys,
      loginTransition,
      googleTransition,
      onboardingTransition,
      resetTransition,
      checkMeMismatchRejected,
      switchAcctDomIds,
      tabSwitchRejected,
      staleMoreRejected,
      supersededRefreshDomIds,
      screenLeaveRejected,
      invalidTokenRejected
    };
  }

  // Scenarios I - L: M-1 / M-2 Non-Feed Async, You Loaders (Y1-Y3), Connection Requests, Modals, Campus/Pulse/Community Exact Match, and Bucket Isolation
  {
    const flushMicrotasks = async (n = 8) => {
      for (let i = 0; i < n; i++) await Promise.resolve();
    };

    function makeDeferredExt(initialCircle, userId, token) {
      const s = makeSandbox(initialCircle, { includeExtendedScreens: true });
      s.state.currentUser = userId ? { id: userId, name: userId === 'u_alice' ? 'Alice' : 'Bob', handle: userId === 'u_alice' ? 'alice' : 'bob', campus: userId === 'u_alice' ? 'Alice Campus' : 'Bob Campus' } : null;
      s.state.token = token || null;
      s.state._activeFeedSessionOwnerKey = userId ? ('user:' + userId) : (token ? 'auth_pending' : 'anon');
      if (token) s.storage.setItem('kandid_token', token);
      if (userId) {
        s.storage.setItem('kandid_user', JSON.stringify(s.state.currentUser));
        s.storage.setItem('kandid_active_uid', userId);
      }
      const pending = [];
      s.setApi((url, reqOpts) => new Promise(resolve => pending.push({ url, reqOpts, resolve })));
      return { s, pending };
    }

    function transitionSessionToBob(envObj, opts) {
      const o = opts || {};
      envObj.s.logoutUser();
      envObj.s.state.currentUser = { id: 'u_bob', name: 'Bob', handle: 'bob', campus: o.campus || 'Bob Campus' };
      envObj.s.state.token = 'tok_bob';
      envObj.s.storage.setItem('kandid_token', 'tok_bob');
      envObj.s.storage.setItem('kandid_user', JSON.stringify(envObj.s.state.currentUser));
      envObj.s.storage.setItem('kandid_active_uid', 'u_bob');
    }

    // ---------------- SCENARIO I: You Screen, Y1-Y3, and Standalone Connection Requests (Test 19) ----------------
    // I1: loadYouScreen /api/me -> /api/user/profile fallback -> transition to Bob -> delayed Alice fallback rejected
    const iYou = makeDeferredExt('foryou', 'u_alice', 'tok_alice');
    const pYouAlice = iYou.s.loadYouScreen();
    await flushMicrotasks();
    iYou.pending[0].resolve({ success: false }); // trigger /api/user/profile fallback
    await flushMicrotasks();
    transitionSessionToBob(iYou);
    iYou.pending[1].resolve({
      success: true,
      user: { id: 'u_alice', name: 'Alice Leaked', handle: 'alice_leaked', campus: 'Alice Campus', pending_requests_count: 9 }
    });
    await pYouAlice;
    const iYouAfterStaleFallback = {
      uid: iYou.s.state.currentUser && iYou.s.state.currentUser.id,
      activeUidStorage: iYou.s.storage.getItem('kandid_active_uid'),
      profileName: iYou.s.doc.getElementById('youProfileName').textContent,
      pendingCount: iYou.s.state.pendingRequestsCount
    };

    // I2: loadYouScreen resolves /api/me for Alice (kicking off background /api/friend/requests & loadMyMoments), then switches to Bob -> neither callback nor subsequent subloaders leak
    const iYouMid = makeDeferredExt('foryou', 'u_alice', 'tok_alice');
    const pYouMid = iYouMid.s.loadYouScreen();
    await flushMicrotasks();
    iYouMid.pending[0].resolve({
      success: true,
      user: { id: 'u_alice', name: 'Alice', handle: 'alice', campus: 'Alice Campus', pending_requests_count: 4 }
    });
    await flushMicrotasks();
    // pending[1] is background /api/friend/requests, pending[2] is loadMyMoments (/api/me/moments)
    const midUrls = iYouMid.pending.map(p => p.url);
    transitionSessionToBob(iYouMid);
    iYouMid.pending[1].resolve({ success: true, requests: [{ id: 'req_a1' }, { id: 'req_a2' }, { id: 'req_a3' }, { id: 'req_a4' }] });
    iYouMid.pending[2].resolve({ success: true, moments: [{ id: 'alice_mid_m1', main_img: 'a.jpg', campus: 'Alice Campus' }] });
    await pYouMid;
    const callsAfterMid = iYouMid.pending.map(p => p.url);
    const iYouMidState = {
      initialUrls: midUrls,
      callsAfterTransition: callsAfterMid,
      didNotCallMemoriesOrProgress: !callsAfterMid.includes('/api/me/memories') && !callsAfterMid.includes('/api/me/progress'),
      pendingCountAfterStaleReq: iYouMid.s.state.pendingRequestsCount,
      momentsChildCount: iYouMid.s.doc.getElementById('youMomentsHorizontalContainer').children.length
    };

    // Y1: Standalone loadMyMoments() Alice -> Bob -> stale rejected, Bob positive control renders
    const y1 = makeDeferredExt('foryou', 'u_alice', 'tok_alice');
    const pY1Alice = y1.s.loadMyMoments();
    await flushMicrotasks();
    transitionSessionToBob(y1);
    y1.pending[0].resolve({
      success: true,
      moments: [{ id: 'alice_my_1', main_img: 'a.jpg', campus: 'ALICE_SECRET_CAMPUS' }]
    });
    await pY1Alice;
    const y1AfterStaleHtml = y1.s.doc.getElementById('youMomentsHorizontalContainer').children.map(c => c.innerHTML).join('|');
    const y1GridAfterStaleHtml = y1.s.doc.getElementById('youMomentsGrid').children.map(c => c.innerHTML).join('|');
    const pY1Bob = y1.s.loadMyMoments();
    await flushMicrotasks();
    y1.pending[1].resolve({
      success: true,
      moments: [{ id: 'bob_my_1', main_img: 'b.jpg', campus: 'BOB_POSITIVE_CAMPUS' }]
    });
    await pY1Bob;
    const y1BobHtml = y1.s.doc.getElementById('youMomentsHorizontalContainer').children.map(c => c.innerHTML).join('|');
    const y1BobGridHtml = y1.s.doc.getElementById('youMomentsGrid').children.map(c => c.innerHTML).join('|');

    // Y2: Standalone loadYouJournalThumbnails() Alice -> Bob -> stale rejected (both populated and empty fallback), Bob positive control renders
    const y2 = makeDeferredExt('foryou', 'u_alice', 'tok_alice');
    y2.s.state.myMoments = [{ id: 'alice_fallback_mem', main_img: 'https://cdn.test/alice_mem.jpg' }];
    const pY2Alice = y2.s.loadYouJournalThumbnails();
    await flushMicrotasks();
    transitionSessionToBob(y2);
    y2.pending[0].resolve({
      success: true,
      memories: [{ id: 'mem_alice_secret', main_img: 'https://cdn.test/alice_secret_journal.jpg' }]
    });
    await pY2Alice;
    const y2ChildrenAfterStale = y2.s.doc.getElementById('youJournalThumbnailsStrip').children.length;
    const y2HtmlAfterStale = y2.s.doc.getElementById('youJournalThumbnailsStrip').innerHTML;
    const pY2Bob = y2.s.loadYouJournalThumbnails();
    await flushMicrotasks();
    y2.pending[1].resolve({
      success: true,
      memories: [{ id: 'mem_bob_ok', main_img: 'https://cdn.test/bob_journal.jpg' }]
    });
    await pY2Bob;
    const y2BobHtml = y2.s.doc.getElementById('youJournalThumbnailsStrip').children.map(c => c.innerHTML).join('|');

    // Y3: Standalone loadProgressScreen() Alice -> Bob -> stale rejected, Bob positive control renders
    const y3 = makeDeferredExt('foryou', 'u_alice', 'tok_alice');
    y3.s.doc.getElementById('youXpSnippet').textContent = '0 XP';
    const pY3Alice = y3.s.loadProgressScreen();
    await flushMicrotasks();
    transitionSessionToBob(y3);
    y3.s.doc.getElementById('youXpSnippet').textContent = '0 XP';
    y3.pending[0].resolve({
      success: true,
      xp: 9999,
      quests: { moment_captured: true },
      history: [{ amount: 9999, reason: 'Alice Secret Quest' }]
    });
    await pY3Alice;
    const y3AfterStale = {
      youXp: y3.s.doc.getElementById('youXpSnippet').textContent,
      progressXp: y3.s.doc.getElementById('progressXpTxt').textContent,
      historyLen: y3.s.doc.getElementById('progressHistoryList').children.length
    };
    const pY3Bob = y3.s.loadProgressScreen();
    await flushMicrotasks();
    y3.pending[1].resolve({
      success: true,
      xp: 100,
      quests: { moment_captured: true },
      history: [{ amount: 100, reason: 'Bob First Moment' }]
    });
    await pY3Bob;
    const y3Bob = {
      youXp: y3.s.doc.getElementById('youXpSnippet').textContent,
      progressLevel: y3.s.doc.getElementById('progressLevelTxt').textContent,
      historyHtml: y3.s.doc.getElementById('progressHistoryList').children.map(c => c.innerHTML).join('|')
    };

    // Standalone loadConnectionRequests() + loadNotifications() + overlapping + action click stale protection
    const cr = makeDeferredExt('foryou', 'u_alice', 'tok_alice');
    const pCrAlice = cr.s.loadConnectionRequests();
    await flushMicrotasks();
    transitionSessionToBob(cr);
    cr.pending[0].resolve({
      success: true,
      requests: [{ id: 'req_alice_1', name: 'Alice Caller', handle: 'alice_caller', campus: 'North City' }]
    });
    await pCrAlice;
    const crAfterStaleSession = {
      pendingCount: cr.s.state.pendingRequestsCount,
      secDisplay: cr.s.doc.getElementById('notificationsRequestsSection').style.display || '',
      containerCount: cr.s.doc.getElementById('notificationsRequestsContainer').children.length
    };

    // Same-user overlapping via loadNotifications() + direct loadConnectionRequests()
    const pCrViaNotif = cr.s.loadNotifications();
    await flushMicrotasks();
    const pCrDirectNewer = cr.s.loadConnectionRequests();
    await flushMicrotasks();
    const crFriendReqs = cr.pending.filter(p => p.url === '/api/friend/requests');
    // Resolve newer direct call FIRST, then older call from loadNotifications()
    crFriendReqs[2].resolve({
      success: true,
      requests: [{ id: 'req_bob_fresh', name: 'Bob Fresh', handle: 'bob_fresh', campus: 'Bob Campus' }]
    });
    await pCrDirectNewer;
    crFriendReqs[1].resolve({
      success: true,
      requests: [{ id: 'req_bob_stale', name: 'Bob Stale', handle: 'bob_stale', campus: 'Old Campus' }]
    });
    await flushMicrotasks();
    // Finish /api/notifications call spawned alongside loadConnectionRequests() in pCrViaNotif
    const notifReq = cr.pending.find(p => p.url === '/api/notifications');
    if (notifReq) notifReq.resolve({ notifications: [], unreadCount: 0 });
    await pCrViaNotif;
    const crRenderedHtml = cr.s.doc.getElementById('notificationsRequestsContainer').children.map(c => c.innerHTML).join('|');
    const crFreshCount = cr.s.state.pendingRequestsCount;

    // Stale Accept button click when user logs out while POST /api/friend/accept is in flight
    const firstItem = cr.s.doc.getElementById('notificationsRequestsContainer').children[0];
    const acceptBtn = firstItem && firstItem.querySelector('.accept-btn');
    const pAccept = acceptBtn._listeners.click[0]({ stopPropagation() {} });
    await flushMicrotasks();
    // Transition away from Bob -> logout and switch back to Alice
    cr.s.logoutUser();
    cr.s.state.currentUser = { id: 'u_alice', name: 'Alice', handle: 'alice', campus: 'Alice Campus' };
    cr.s.state.token = 'tok_alice';
    cr.s.storage.setItem('kandid_token', 'tok_alice');
    cr.s.storage.setItem('kandid_user', JSON.stringify(cr.s.state.currentUser));
    cr.s.storage.setItem('kandid_active_uid', 'u_alice');
    const acceptReq = cr.pending.find(p => p.url === '/api/friend/accept');
    if (acceptReq) acceptReq.resolve({ success: true });
    await pAccept;
    const acceptDidNotReloadForBob = !cr.pending.slice(cr.pending.indexOf(acceptReq) + 1).some(p => p.url === '/api/friend/requests');

    out.scenarioI = {
      iYouAfterStaleFallback,
      iYouMidState,
      y1AfterStaleHtml,
      y1GridAfterStaleHtml,
      y1BobHtml,
      y1BobGridHtml,
      y2ChildrenAfterStale,
      y2HtmlAfterStale,
      y2BobHtml,
      y3AfterStale,
      y3Bob,
      crAfterStaleSession,
      crRenderedHtml,
      crFreshCount,
      acceptDidNotReloadForBob
    };

    // ---------------- SCENARIO J: Detail Modal, Cluster Modal (all 3 awaits), Campus Page + Callbacks, Live Pulse, Global Feed (Test 20) ----------------
    // J1: openMomentDetailModal session transition, closeMomentDetail, AND isolated snippet fallback
    const jm = makeDeferredExt('foryou', 'u_alice', 'tok_alice');
    jm.s.openMomentDetailModal('m_shared_1');
    await flushMicrotasks();
    transitionSessionToBob(jm);
    // Bob requests the SAME moment ID immediately -> must NOT be blocked by Alice's stale _momentDetailInflight!
    jm.s.openMomentDetailModal('m_shared_1');
    await flushMicrotasks();
    const bobIssuedSecondRequest = jm.pending.length === 2;
    // Delayed Alice resolves first -> rejected
    jm.pending[0].resolve({ success: true, moment: { id: 'm_shared_1', caption: 'ALICE_SECRET_CAPTION', main_img: 'a.jpg', pip_img: 'b.jpg' } });
    await flushMicrotasks();
    const afterAliceDetail = {
      activeDetailId: jm.s.state.activeDetailMoment && jm.s.state.activeDetailMoment.id,
      cachedAlice: Boolean(jm.s.state.momentCache && jm.s.state.momentCache.m_shared_1),
      openedCount: jm.s.openedDetails.length
    };
    // Bob's legitimate response resolves
    jm.pending[1].resolve({ success: true, moment: { id: 'm_shared_1', caption: 'BOB_LEGIT_CAPTION', main_img: 'b.jpg', pip_img: 'b2.jpg' } });
    await flushMicrotasks();
    const afterBobDetail = {
      caption: jm.s.state.activeDetailMoment && jm.s.state.activeDetailMoment.caption,
      cachedCaption: jm.s.state.momentCache && jm.s.state.momentCache.m_shared_1 && jm.s.state.momentCache.m_shared_1.caption
    };
    // closeMomentDetail mid-flight rejects in-flight detail response
    jm.s.openMomentDetailModal('m_closed_mid');
    await flushMicrotasks();
    jm.s.closeMomentDetail();
    jm.pending[2].resolve({ success: true, moment: { id: 'm_closed_mid', caption: 'SHOULD_NOT_OPEN', main_img: 'x.jpg' } });
    await flushMicrotasks();
    const detailClosedMidRejected = jm.s.state.activeDetailMoment === null && !(jm.s.state.momentCache && jm.s.state.momentCache.m_closed_mid);

    // Isolated snippet test (exact test_reaction_notification_click_frontend pattern WITHOUT HELPERS) verifies non-permissive fallback
    const isoState = { currentUser: { id: 'u_alice' }, token: 'tok_alice', _feedSessionEpoch: 1, momentCache: {} };
    const isoPending = [];
    const isoOpened = [];
    const isoEnv = {
      window: {},
      state: isoState,
      apiRequest: (url) => new Promise(resolve => isoPending.push({ url, resolve })),
      findCachedMomentById: () => null,
      openMomentDetail: (m) => isoOpened.push(m),
      switchScreenView: () => {},
      showToast: () => {}
    };
    const isoFn = new Function('env', [
      'var window = env.window, state = env.state, apiRequest = env.apiRequest, findCachedMomentById = env.findCachedMomentById, openMomentDetail = env.openMomentDetail, switchScreenView = env.switchScreenView, showToast = env.showToast;',
      OPEN_DETAIL_MODAL,
      'return { openMomentDetailModal: openMomentDetailModal };'
    ].join('\n'))(isoEnv);
    isoFn.openMomentDetailModal('m_iso_1');
    isoState.currentUser = { id: 'u_bob' };
    isoState.token = 'tok_bob';
    isoState._feedSessionEpoch = 2;
    isoPending[0].resolve({ success: true, moment: { id: 'm_iso_1', caption: 'ALICE_ISO_SECRET' } });
    await flushMicrotasks();
    const isolatedFallbackRejected = isoOpened.length === 0 && !isoState.momentCache.m_iso_1;

    // J2: openMomentClusterModal across all 3 await boundaries + closeMomentClusterModal + positive control
    // Await 1 (/api/cluster/:id) -> transition to Bob -> rejected + no /eligibility fallback call
    const cm1 = makeDeferredExt('foryou', 'u_alice', 'tok_alice');
    const pCm1 = cm1.s.openMomentClusterModal('cls_alice_1', 'm_a1');
    await flushMicrotasks();
    transitionSessionToBob(cm1);
    cm1.pending[0].resolve({
      success: true,
      cluster: { id: 'cls_alice_1', cluster_type: 'community', community_id: 'comm_alice', perspectives_count: 1, primary_moment: { author_handle: 'alice', caption: 'Alice 1' }, perspectives: [] }
    });
    await pCm1;
    const cm1RejectedAll = cm1.s.state.currentViewingCluster === null && cm1.pending.length === 1 && !cm1.s.state.clusterMetadataById.cls_alice_1;

    // Await 2 (/api/moment/:id/eligibility) -> transition to Bob -> stops before 3rd await (/api/cluster/:eligId)
    const cm2 = makeDeferredExt('foryou', 'u_alice', 'tok_alice');
    const pCm2 = cm2.s.openMomentClusterModal('', 'm_elig_2');
    await flushMicrotasks();
    transitionSessionToBob(cm2);
    cm2.pending[0].resolve({ success: true, cluster_id: 'cls_from_elig_2' });
    await pCm2;
    const cm2StoppedBeforeThirdAwait = cm2.pending.length === 1 && cm2.s.state.currentViewingCluster === null;

    // Await 3 (/api/cluster/:eligId) -> eligibility passes while Alice active -> transition to Bob before 3rd await resolves -> rejected
    const cm3 = makeDeferredExt('foryou', 'u_alice', 'tok_alice');
    const pCm3 = cm3.s.openMomentClusterModal('', 'm_elig_3');
    await flushMicrotasks();
    cm3.pending[0].resolve({ success: true, cluster_id: 'cls_from_elig_3' });
    await flushMicrotasks();
    transitionSessionToBob(cm3);
    cm3.pending[1].resolve({
      success: true,
      cluster: { id: 'cls_from_elig_3', cluster_type: 'context', originating_context: 'Alice Late', perspectives_count: 1, primary_moment: { author_handle: 'alice' }, perspectives: [{ id: 'p3', author_handle: 'alice', main_img: 'a.jpg' }] }
    });
    await pCm3;
    const cm3ThirdAwaitRejected = cm3.pending.length === 2 && cm3.s.state.currentViewingCluster === null && !cm3.s.state.clusterMetadataById.cls_from_elig_3;

    // Close mid-flight + Positive control for Bob
    const pCmClose = cm3.s.openMomentClusterModal('cls_bob_closed');
    await flushMicrotasks();
    cm3.s.closeMomentClusterModal();
    cm3.pending[2].resolve({
      success: true,
      cluster: { id: 'cls_bob_closed', cluster_type: 'context', perspectives_count: 0, perspectives: [] }
    });
    await pCmClose;
    const cmCloseMidRejected = cm3.s.state.currentViewingCluster === null;

    const pCmBobOk = cm3.s.openMomentClusterModal('cls_bob_ok');
    await flushMicrotasks();
    cm3.pending[3].resolve({
      success: true,
      cluster: {
        id: 'cls_bob_ok',
        cluster_type: 'context',
        originating_context: 'Bob Sunset Walk',
        perspectives_count: 1,
        primary_moment: { author_handle: 'bob', main_img: 'b.jpg', caption: 'Bob primary' },
        perspectives: [{ id: 'bp1', user_id: 'u_bob', author_handle: 'bob_persp', main_img: 'bp.jpg', caption: 'Bob angle' }]
      }
    });
    await pCmBobOk;
    const cmBobOk = {
      clusterId: cm3.s.state.currentViewingCluster && cm3.s.state.currentViewingCluster.id,
      perspHtml: cm3.s.doc.getElementById('momentClusterPerspectivesList').children.map(c => c.innerHTML).join('|')
    };

    // J3: openCampusPage initial + /context & /return-context callbacks across switch A -> B & session transition
    const cp = makeDeferredExt('foryou', 'u_alice', 'tok_alice');
    const pCpAlpha = cp.s.openCampusPage('Alpha Hub');
    await flushMicrotasks();
    const pCpBeta = cp.s.openCampusPage('Beta Hub');
    await flushMicrotasks();
    // Resolve Beta FIRST
    cp.pending[1].resolve({
      success: true,
      campus: { id: 'comm_beta', name: 'Beta Hub', tag: 'TECH', location: 'BLR', is_joined: true },
      areas: [],
      moments: [{ id: 'm_beta_1', primary_community_id: 'comm_beta', community_name: 'Beta Hub', main_img: 'b.jpg', pip_img: 'p.jpg' }],
      collective_memories: [],
      people: []
    });
    await pCpBeta;
    // Now delayed Alpha detail settles -> must NOT clobber Beta!
    cp.pending[0].resolve({
      success: true,
      campus: { id: 'comm_alpha', name: 'Alpha Hub', tag: 'ART', location: 'DEL' },
      areas: [],
      moments: [{ id: 'm_alpha_stale', primary_community_id: 'comm_alpha', main_img: 'a.jpg', pip_img: 'p.jpg' }]
    });
    await pCpAlpha;
    const cpAfterStaleDetail = {
      activeCommId: cp.s.state.activeCommunityId,
      activeCommName: cp.s.state.activeCommunity,
      headerTitle: cp.s.doc.getElementById('headerCampusTitle').textContent
    };

    // Context & return-context callback isolation across A -> B
    const cpCb = makeDeferredExt('foryou', 'u_bob', 'tok_bob');
    const pCp1 = cpCb.s.openCampusPage('Alpha Hub');
    await flushMicrotasks();
    cpCb.pending[0].resolve({
      success: true,
      campus: { id: 'comm_alpha', name: 'Alpha Hub', location: 'DEL', is_joined: true },
      moments: []
    });
    await pCp1;
    // Now Alpha spawned pending[1] (/context) and pending[2] (/return-context). Switch to Beta Hub!
    const pCp2 = cpCb.s.openCampusPage('Beta Hub');
    await flushMicrotasks();
    cpCb.pending[3].resolve({
      success: true,
      campus: { id: 'comm_beta', name: 'Beta Hub', location: 'BLR', is_joined: true },
      moments: []
    });
    await pCp2;
    // Reset Beta headline & status to sentinel, then resolve Beta context (pending[4],[5]) AND stale Alpha callbacks (pending[1],[2]) OUT OF ORDER!
    cpCb.pending[4].resolve({ success: true, community_id: 'comm_beta', membership_status: 'member', is_member: true, participation: { moments_contributed: 7 } });
    cpCb.pending[5].resolve({ success: true, community_id: 'comm_beta', calm_headline: 'Beta calm headline' });
    await flushMicrotasks();
    cpCb.pending[1].resolve({ success: true, community_id: 'comm_alpha', membership_status: 'owner', is_member: true, participation: { moments_contributed: 99 } });
    cpCb.pending[2].resolve({ success: true, community_id: 'comm_alpha', calm_headline: 'ALPHA STALE HEADLINE' });
    await flushMicrotasks();
    const cpCallbackResult = {
      status: cpCb.s.doc.getElementById('campusPageConnectionStatus').textContent,
      contributed: cpCb.s.doc.getElementById('campusPageContributedCount').textContent,
      headline: cpCb.s.doc.getElementById('campusPageReturnContextHeadline').textContent
    };

    // J4: openLivePulse screen-leave / session transition + closeLivePulse + positive control
    const lp = makeDeferredExt('foryou', 'u_alice', 'tok_alice');
    const pLp1 = lp.s.openLivePulse('Alpha Hub');
    await flushMicrotasks();
    lp.s.switchScreenView('feed');
    lp.pending[0].resolve({
      success: true,
      community: { id: 'comm_alpha', name: 'Alpha Hub', location: 'DEL', active_count: 5 },
      moments: [{ id: 'pulse_stale_1', primary_community_id: 'comm_alpha', main_img: 'a.jpg', pip_img: 'p.jpg' }]
    });
    await pLp1;
    const lpAfterLeaveLen = lp.s.doc.getElementById('livePulseMomentsContainer').children.length;

    const pLpBob = lp.s.openLivePulse('Beta Hub');
    await flushMicrotasks();
    lp.pending[1].resolve({
      success: true,
      community: { id: 'comm_beta', name: 'Beta Hub', location: 'BLR', active_count: 2 },
      moments: [{ id: 'pulse_bob_ok', primary_community_id: 'comm_beta', community_name: 'Beta Hub', main_img: 'b.jpg', pip_img: 'p.jpg' }]
    });
    await pLpBob;
    const lpBobIds = lp.s.doc.getElementById('livePulseMomentsContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);

    // J5: loadGlobalScreen rapid region filter race, sub-tab leave, session transition
    const gf = makeDeferredExt('global', 'u_alice', 'tok_alice');
    const pGfSlow = gf.s.loadGlobalScreen('europe');
    await flushMicrotasks();
    const pGfFast = gf.s.loadGlobalScreen('asia');
    await flushMicrotasks();
    gf.pending[1].resolve({ success: true, moments: [{ id: 'asia_ok_1', main_img: 'a.jpg', pip_img: 'p.jpg' }] });
    await pGfFast;
    gf.pending[0].resolve({ success: true, moments: [{ id: 'europe_stale_1', main_img: 'e.jpg', pip_img: 'p.jpg' }] });
    await pGfSlow;
    const gfRegionRaceIds = gf.s.doc.getElementById('globalMomentsContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);

    // Leave global tab before response
    const pGfLeave = gf.s.loadGlobalScreen('all');
    await flushMicrotasks();
    gf.s.selectSubTab('foryou');
    gf.pending[2].resolve({ success: true, moments: [{ id: 'global_after_leave', main_img: 'g.jpg', pip_img: 'p.jpg' }] });
    await pGfLeave;
    const gfAfterTabLeaveIds = gf.s.doc.getElementById('globalMomentsContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);

    // Session transition on global tab
    gf.s.state.activeCircle = 'global';
    const pGfSess = gf.s.loadGlobalScreen('all');
    await flushMicrotasks();
    transitionSessionToBob(gf);
    gf.s.state.activeCircle = 'global';
    gf.pending[4].resolve({ success: true, moments: [{ id: 'alice_global_stale', main_img: 'a.jpg', pip_img: 'p.jpg' }] });
    await pGfSess;
    const gfAfterSessionIds = gf.s.doc.getElementById('globalMomentsContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);

    out.scenarioJ = {
      bobIssuedSecondRequest,
      afterAliceDetail,
      afterBobDetail,
      detailClosedMidRejected,
      isolatedFallbackRejected,
      cm1RejectedAll,
      cm2StoppedBeforeThirdAwait,
      cm3ThirdAwaitRejected,
      cmCloseMidRejected,
      cmBobOk,
      cpAfterStaleDetail,
      cpCallbackResult,
      lpAfterLeaveLen,
      lpBobIds,
      gfRegionRaceIds,
      gfAfterTabLeaveIds,
      gfAfterSessionIds
    };

    // ---------------- SCENARIO K: Exact Community Matching, loadCommunityScreen, loadMoreCampusMoments & loadMoreAroundYou (Test 21) ----------------
    const ck = makeDeferredExt('community', 'u_alice', 'tok_alice');
    ck.s.state.activeCommunityId = 'comm_a';
    ck.s.state.activeCommunity = 'Alpha';
    const pCommA = ck.s.loadCommunityScreen();
    await flushMicrotasks();
    const callsBeforeSwitch = ck.pending.length;
    // User switches Community A -> Community B via switchCommunity (must NOT trigger duplicate loadCommunityScreen!)
    ck.s.switchCommunity('comm_b', 'Beta');
    await flushMicrotasks();
    const publicFeedRequestsFromSwitch = ck.pending.slice(callsBeforeSwitch).filter(p => p.url.startsWith('/api/community/public-feed')).length;

    // Resolve stale A's detail (pending[0]) and stale A's public-feed (pending[1]) AFTER switching to B -> BOTH rejected!
    ck.pending[0].resolve({ success: true, campus: { id: 'comm_a', name: 'Alpha', location: 'DEL' } });
    ck.pending[1].resolve({
      success: true,
      moments: [{ id: 'comm_a_stale', primary_community_id: 'comm_a', community_name: 'Alpha', main_img: 'a.jpg', pip_img: 'p.jpg' }],
      next_cursor: 'cur_a_stale',
      has_more: true
    });
    await pCommA;
    const afterStaleCommA = {
      activeCommId: ck.s.state.activeCommunityId,
      activeCommName: ck.s.state.activeCommunity,
      momentsCount: ck.s.doc.getElementById('campusMomentsContainer').children.length,
      stillLoadingB: ck.s.state.campusFeedLoading
    };

    // Now test exact Community detail payload mismatch protection on Community B: server erroneously returns comm_wrong
    const detailB = ck.pending[callsBeforeSwitch];
    const feedB = ck.pending[callsBeforeSwitch + 1];
    detailB.resolve({ success: true, campus: { id: 'comm_wrong', name: 'Wrong Hub', location: 'NOWHERE' } });
    await flushMicrotasks();
    const mismatchedDetailRejected = ck.s.state.activeCommunityId === 'comm_b' && ck.s.state.activeCommunity === 'Beta';

    // Resolve legitimate Community B feed + check loadMoreAroundYou exact community matching
    feedB.resolve({
      success: true,
      moments: [{ id: 'comm_b_post_1', primary_community_id: 'comm_b', community_name: 'Beta', main_img: 'b.jpg', pip_img: 'p.jpg' }],
      next_cursor: 'cur_b_page2',
      has_more: true
    });
    await flushMicrotasks();
    // feedB finished -> loadMoreAroundYou started for comm_b (discover?...)
    const aroundB = ck.pending[ck.pending.length - 1];
    // Test loadMoreCampusMoments overlap guard + switchCommunity stale finally & DOM guard
    const pMoreB1 = ck.s.loadMoreCampusMoments();
    const pMoreB2 = ck.s.loadMoreCampusMoments(); // overlapping must NO-OP
    await flushMicrotasks();
    const loadMoreRequestsCount = ck.pending.filter(p => p.url.includes('cursor=cur_b_page2')).length;
    const moreBReq = ck.pending.find(p => p.url.includes('cursor=cur_b_page2'));

    // Switch to Community C BEFORE aroundB and moreBReq settle!
    ck.s.switchCommunity('comm_c', 'Gamma');
    await flushMicrotasks();
    aroundB.resolve({ success: true, near_you: [{ name: 'Beta Neighbor Stale', visibility: 'public' }] });
    moreBReq.resolve({
      success: true,
      moments: [{ id: 'comm_b_page2_stale', primary_community_id: 'comm_b', community_name: 'Beta', main_img: 'b2.jpg', pip_img: 'p.jpg' }],
      next_cursor: 'cur_b_page3',
      has_more: false
    });
    await pMoreB1;
    await pMoreB2;
    const afterSwitchToC = {
      activeCommId: ck.s.state.activeCommunityId,
      campusFeedLoadingStillTrueForC: ck.s.state.campusFeedLoading === true,
      aroundYouNotClobberedByB: !ck.s.doc.getElementById('moreAroundYouContainer').innerHTML.includes('Beta Neighbor Stale'),
      momentsNotClobberedByB: ck.s.doc.getElementById('campusMomentsContainer').children.length === 0
    };

    // Resolve Community C legitimate detail, feed, and aroundYou
    const detailC = ck.pending.find((p, idx) => idx >= ck.pending.indexOf(moreBReq) + 1 && p.url.startsWith('/api/community/detail'));
    const feedC = ck.pending.find((p, idx) => idx >= ck.pending.indexOf(moreBReq) + 1 && p.url.startsWith('/api/community/public-feed'));
    detailC.resolve({ success: true, campus: { id: 'comm_c', name: 'Gamma', location: 'IND' } });
    feedC.resolve({
      success: true,
      moments: [{ id: 'comm_c_post_1', primary_community_id: 'comm_c', community_name: 'Gamma', main_img: 'c.jpg', pip_img: 'p.jpg' }],
      next_cursor: 'cur_c_2',
      has_more: true
    });
    await flushMicrotasks();
    const aroundC = ck.pending[ck.pending.length - 1];
    aroundC.resolve({ success: true, near_you: [{ name: 'Gamma Neighbor OK', visibility: 'public' }] });
    await flushMicrotasks();
    const commCPositive = {
      cardIds: ck.s.doc.getElementById('campusMomentsContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean),
      aroundHtml: ck.s.doc.getElementById('moreAroundYouContainer').innerHTML
    };

    // Test loadMoreCampusMoments leave-and-return on same community
    const pMoreC = ck.s.loadMoreCampusMoments();
    await flushMicrotasks();
    const moreCReq = ck.pending[ck.pending.length - 1];
    ck.s.switchScreenView('you');
    ck.s.switchScreenView('feed');
    ck.s.state.activeCircle = 'community';
    moreCReq.resolve({
      success: true,
      moments: [{ id: 'comm_c_leave_return_stale', primary_community_id: 'comm_c', main_img: 'c2.jpg', pip_img: 'p.jpg' }],
      next_cursor: '',
      has_more: false
    });
    await pMoreC;
    const moreAfterLeaveIds = ck.s.doc.getElementById('campusMomentsContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);

    out.scenarioK = {
      publicFeedRequestsFromSwitch,
      afterStaleCommA,
      mismatchedDetailRejected,
      loadMoreRequestsCount,
      afterSwitchToC,
      commCPositive,
      moreAfterLeaveIds
    };

    // ---------------- SCENARIO L: Bidirectional Bucket Isolation & Fail-Closed Unknown Buckets (Test 22) ----------------
    const bk = makeDeferredExt('foryou', 'u_alice', 'tok_alice');
    // 1. Unknown buckets fail closed
    const badBucketCtx = bk.s._beginScopedAsyncRequest({ bucket: 'unknown_bucket', channel: 'youScreen' });
    const badReloadBucketCtx = bk.s._beginScopedAsyncRequest({ bucket: 'tab', channel: 'feed', reloadChannel: 'parent', reloadBucket: 'unknown_reload' });
    const spoofedCtxValid = bk.s._isScopedAsyncRequestCurrent({
      bucket: 'other',
      channel: 'test',
      requestGen: 0,
      sessionEpoch: bk.s.state._feedSessionEpoch || 0,
      ownerKey: 'user:u_alice'
    });
    const nextNeg = bk.s._nextScopedChannelGen('unknown_bucket', 'c1');
    const getNeg = bk.s._getScopedChannelGen('unknown_bucket', 'c1');

    // 2. 'scoped' is immune to 'tab' invalidation (_invalidatePendingFeedRequests & _nextScopedChannelGen('tab', ...))
    const scopedCtx = bk.s._beginScopedAsyncRequest({ bucket: 'scoped', channel: 'youScreen' });
    bk.s._invalidatePendingFeedRequests();
    bk.s._nextScopedChannelGen('tab', 'feed');
    bk.s._nextScopedChannelGen('tab', 'youScreen'); // same channel name in 'tab' must NOT touch 'scoped'!
    const scopedSurvivesTabSweep = bk.s._isScopedAsyncRequestCurrent(scopedCtx);

    // Also verify end-to-end: start loadYouScreen while tab switches sweep 'tab' bucket -> loadYouScreen STILL completes!
    const pYouDuringTabSwitch = bk.s.loadYouScreen();
    await flushMicrotasks();
    const yTabIdx = bk.pending.length - 1;
    bk.s.selectSubTab('global');
    bk.s.selectSubTab('foryou');
    bk.pending[yTabIdx].resolve({ success: true, user: { id: 'u_alice', name: 'Alice Isolated', handle: 'alice' } });
    // Sequentially resolve awaited sub-loaders spawned by loadYouScreen (/api/me/moments -> /memories -> /progress)
    for (let step = 0; step < 5; step++) {
      await flushMicrotasks();
      for (const p of bk.pending.slice(yTabIdx + 1)) {
        if (!p._resolved && p.url.startsWith('/api/me/')) {
          p._resolved = true;
          p.resolve({ success: true, moments: [], memories: [], xp: 50, history: [] });
        }
      }
    }
    await pYouDuringTabSwitch;
    const youCompletedAcrossTabSwitches = bk.s.doc.getElementById('youProfileName').textContent === 'Alice Isolated';

    // 3. 'tab' is immune to 'scoped' invalidation
    bk.s.state.activeScreen = 'feed';
    bk.s.state.activeCircle = 'community';
    bk.s.state.activeCommunityId = 'comm_1';
    bk.s.state.activeCommunity = 'Alpha';
    const tabCtx = bk.s._beginScopedAsyncRequest({ bucket: 'tab', channel: 'communityFeed', activeScreen: 'feed', activeCircles: ['community'], commId: 'comm_1', commName: 'Alpha' });
    bk.s._nextScopedChannelGen('scoped', 'communityFeed'); // same channel name in 'scoped' must NOT touch 'tab'!
    bk.s._nextScopedChannelGen('scoped', 'youScreen');
    bk.s.closeMomentDetail();
    bk.s.closeMomentClusterModal();
    bk.s.closeLivePulse();
    const tabSurvivesScopedOps = bk.s._isScopedAsyncRequestCurrent(tabCtx);

    // 4. Session invalidation sweeps BOTH buckets
    bk.s._invalidateFeedSessionRequests();
    const bothInvalidatedOnSession = !bk.s._isScopedAsyncRequestCurrent(scopedCtx) && !bk.s._isScopedAsyncRequestCurrent(tabCtx);

    out.scenarioL = {
      unknownBucketInvalidFlag: badBucketCtx.invalidBucket === true && badBucketCtx.requestGen === -1,
      unknownBucketRejected: bk.s._isScopedAsyncRequestCurrent(badBucketCtx) === false,
      unknownReloadBucketRejected: badReloadBucketCtx.invalidBucket === true && bk.s._isScopedAsyncRequestCurrent(badReloadBucketCtx) === false,
      spoofedCtxValid,
      nextNeg,
      getNeg,
      scopedSurvivesTabSweep,
      youCompletedAcrossTabSwitches,
      tabSurvivesScopedOps,
      bothInvalidatedOnSession
    };
  }

  // ---------------- SCENARIO M: F-1 Boot Identity, Watchdog Cases A-D, and Settlement Contract ----------------
  {
    const flushMicrotasks = async (n = 10) => {
      for (let i = 0; i < n; i++) await Promise.resolve();
    };
    const takePending = (pending, prefix) => {
      const idx = pending.findIndex(p => !p._resolved && p.url.indexOf(prefix) === 0);
      return idx >= 0 ? pending[idx] : null;
    };
    const resolveUrl = (pending, prefix, payload) => {
      const req = takePending(pending, prefix);
      if (req) {
        req._resolved = true;
        req.resolve(payload);
      }
      return req;
    };
    function makeRealBoot(preSeedStorage, opts) {
      const s = makeSandbox('foryou', Object.assign({
        includeExtendedScreens: true,
        useRealBootState: true,
        trackFollowOnCalls: true,
        captureTimers: true,
        preSeedStorage: preSeedStorage || {}
      }, opts || {}));
      const pending = [];
      s.setApi((url, reqOpts) => new Promise(resolve => pending.push({ url, reqOpts, resolve, _resolved: false })));
      return { s, pending };
    }

    // M1: No token + stale kandid_user & kandid_active_uid -> zero trust, anon, 0 /api/auth/me calls
    const m1 = makeRealBoot({
      kandid_user: JSON.stringify({ id: 'u_stale_alice', name: 'Stale Alice' }),
      kandid_active_uid: 'u_stale_alice',
      kandid_feed_cache_foryou: JSON.stringify({ success: true, user_id: 'u_stale_alice', feed: [{ id: 'stale_alice_post', main_img: 'a.jpg', pip_img: 'b.jpg' }] })
    });
    const m1Boot = {
      currentUserNull: m1.s.state.currentUser === null,
      ownerKey: m1.s.state._activeFeedSessionOwnerKey,
      attemptNull: m1.s.state._bootAuthAttempt === null,
      activeUidEmpty: m1.s.getActiveUserId() === '' && m1.s._feedCacheOwnerId() === ''
    };
    await m1.s.checkOnboarding();
    const m1AuthMeCalls = m1.pending.filter(p => p.url.indexOf('/api/auth/me') === 0).length;
    const pM1Feed = m1.s.loadFeedMoments('foryou');
    await flushMicrotasks();
    resolveUrl(m1.pending, '/api/feed', { success: true, feed: [{ id: 'public_ok_1', location_city: 'Delhi', main_img: 'a.jpg', pip_img: 'b.jpg' }], next_cursor: '', has_more: false });
    await pM1Feed;
    const m1PostIds = m1.s.doc.getElementById('feedStreamContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);

    // M2: Token + matching legacy kandid_user + cached Alice feed -> dormant until /api/auth/me 200, then promotes in epoch 0
    const m2 = makeRealBoot({
      kandid_token: 'tok_alice',
      kandid_user: JSON.stringify({ id: 'u_alice', name: 'Alice Old' }),
      kandid_active_uid: 'u_alice',
      kandid_feed_cache_foryou: JSON.stringify({ success: true, user_id: 'u_alice', feed: [{ id: 'alice_cached_m2', location_city: 'Patna', main_img: 'a.jpg', pip_img: 'b.jpg' }] })
    });
    const m2BootOwner = m2.s.state._activeFeedSessionOwnerKey;
    const m2PreActiveUid = m2.s.getActiveUserId();
    await m2.s.loadFeedMoments('foryou');
    const m2PreAuth = {
      feedRequestsDuringPending: m2.pending.filter(p => p.url.indexOf('/api/feed') === 0).length,
      dormantCacheKept: m2.s.storage.getItem('kandid_feed_cache_foryou') !== null,
      preAuthCardsLen: m2.s.doc.getElementById('feedStreamContainer').children.length,
      skeletonShown: m2.s.doc.getElementById('feedStreamContainer').innerHTML.includes('animate-pulse')
    };
    const pM2Onb = m2.s.checkOnboarding();
    await flushMicrotasks();
    resolveUrl(m2.pending, '/api/auth/me', { user: { id: 'u_alice', name: 'Alice Fresh', handle: 'alice' } });
    await pM2Onb;
    const pM2AfterFeed = m2.s.loadFeedMoments('foryou'); // offline fallback uses preserved u_alice cache after promotion
    await flushMicrotasks();
    resolveUrl(m2.pending, '/api/feed', { success: false, error: 'offline' });
    await pM2AfterFeed;
    const m2PostPromote = {
      ownerKey: m2.s.state._activeFeedSessionOwnerKey,
      epoch: m2.s._getFeedSessionEpoch(),
      postIds: m2.s.doc.getElementById('feedStreamContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean)
    };

    // M3: Token for Bob + mismatched stale Alice kandid_user & cache -> evicts Alice, renders Bob only
    const m3 = makeRealBoot({
      kandid_token: 'tok_bob',
      kandid_user: JSON.stringify({ id: 'u_alice', name: 'Stale Alice' }),
      kandid_active_uid: 'u_alice',
      kandid_feed_cache_foryou: JSON.stringify({ success: true, user_id: 'u_alice', feed: [{ id: 'alice_stale_m3', main_img: 'a.jpg', pip_img: 'b.jpg' }] })
    });
    const pM3Onb = m3.s.checkOnboarding();
    await flushMicrotasks();
    resolveUrl(m3.pending, '/api/auth/me', { user: { id: 'u_bob', name: 'Bob', handle: 'bob' } });
    await pM3Onb;
    const pM3Feed = m3.s.loadFeedMoments('foryou');
    await flushMicrotasks();
    const m3AliceEvicted = m3.s.storage.getItem('kandid_feed_cache_foryou') === null;
    resolveUrl(m3.pending, '/api/feed', { success: true, feed: [{ id: 'bob_live_m3', location_city: 'Jaipur', main_img: 'a.jpg', pip_img: 'b.jpg' }], next_cursor: '', has_more: false });
    await pM3Feed;
    const m3BobIds = m3.s.doc.getElementById('feedStreamContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);

    // M4: Watchdog Case A — settles Attempt #1 unresolved; delayed 200 u_alice arrives & is REJECTED
    const ma = makeRealBoot({ kandid_token: 'tok_alice' });
    const attemptA1 = ma.s.state._bootAuthAttempt;
    const pAOnb = ma.s.checkOnboarding();
    const pAYou = ma.s.loadYouScreen();
    await flushMicrotasks();
    const wdA = ma.s.timers.find(t => !t.cleared && t.ms === 15000);
    wdA.fn();
    await flushMicrotasks();
    const wdASettled = attemptA1.settled === true && attemptA1.outcome.status === 'unresolved';
    resolveUrl(ma.pending, '/api/auth/me', { user: { id: 'u_alice', name: 'Alice Late', handle: 'alice' } });
    resolveUrl(ma.pending, '/api/me', { success: true, user: { id: 'u_alice', name: 'Alice Late', handle: 'alice' } });
    await Promise.all([pAOnb, pAYou]);
    const wdAOutcome = {
      settled: wdASettled,
      currentCheckFalse: ma.s._isBootAuthAttemptCurrent(attemptA1) === false,
      ownerKey: ma.s.state._activeFeedSessionOwnerKey,
      currentUserNull: ma.s.state.currentUser === null,
      kandidUserNull: ma.s.storage.getItem('kandid_user') === null,
      kandidUidNull: ma.s.storage.getItem('kandid_active_uid') === null,
      tokenPreserved: ma.s.storage.getItem('kandid_token') === 'tok_alice',
      youDomEmpty: ma.s.doc.getElementById('youProfileName').textContent === ''
    };

    // M5: Watchdog Cases B & C — Attempt #1 times out; Retry Attempt #2 succeeds Alice; Attempt #1 late 401 (B) & late 200 Bob (C) rejected
    const mb = makeRealBoot({ kandid_token: 'tok_alice' });
    const pB1 = mb.s.checkOnboarding();
    await flushMicrotasks();
    const reqB1 = mb.pending.find(p => p.url.indexOf('/api/auth/me') === 0);
    mb.s.timers.find(t => !t.cleared && t.ms === 15000).fn();
    await flushMicrotasks();
    const pB2 = mb.s.checkOnboarding();
    await flushMicrotasks();
    const attemptB2 = mb.s.state._bootAuthAttempt;
    const reqB2 = mb.pending.find(p => p !== reqB1 && p.url.indexOf('/api/auth/me') === 0);
    reqB2._resolved = true;
    reqB2.resolve({ user: { id: 'u_alice', name: 'Alice Attempt2', handle: 'alice' } });
    await pB2;
    reqB1._resolved = true;
    reqB1.resolve({ success: false, _status: 401, error: 'Unauthenticated' });
    await pB1;
    const wdBOutcome = {
      attemptId2: attemptB2.attemptId === 2,
      aliceStaysUser: mb.s.state.currentUser && mb.s.state.currentUser.id === 'u_alice',
      ownerAlice: mb.s.state._activeFeedSessionOwnerKey === 'user:u_alice',
      tokenKept: mb.s.storage.getItem('kandid_token') === 'tok_alice'
    };

    const mc = makeRealBoot({ kandid_token: 'tok_alice' });
    const pC1 = mc.s.checkOnboarding();
    await flushMicrotasks();
    const reqC1 = mc.pending.find(p => p.url.indexOf('/api/auth/me') === 0);
    mc.s.timers.find(t => !t.cleared && t.ms === 15000).fn();
    await flushMicrotasks();
    const pC2 = mc.s.checkOnboarding();
    await flushMicrotasks();
    const reqC2 = mc.pending.find(p => p !== reqC1 && p.url.indexOf('/api/auth/me') === 0);
    reqC2._resolved = true;
    reqC2.resolve({ user: { id: 'u_alice', name: 'Alice Safe', handle: 'alice' } });
    await pC2;
    reqC1._resolved = true;
    reqC1.resolve({ user: { id: 'u_bob', name: 'Bob Evil', handle: 'bob' } });
    await pC1;
    const wdCOutcome = {
      aliceOnly: mc.s.state.currentUser && mc.s.state.currentUser.id === 'u_alice',
      ownerAlice: mc.s.state._activeFeedSessionOwnerKey === 'user:u_alice',
      storedUidAlice: mc.s.storage.getItem('kandid_active_uid') === 'u_alice'
    };

    // M6: Watchdog Case D1 (logout settles anonymous) & D2 (switch settles superseded) + delayed 200 u_alice rejected
    const md1 = makeRealBoot({ kandid_token: 'tok_alice' });
    const pD1Onb = md1.s.checkOnboarding();
    const pD1You = md1.s.loadYouScreen();
    await flushMicrotasks();
    md1.s.logoutUser();
    resolveUrl(md1.pending, '/api/auth/me', { user: { id: 'u_alice', name: 'Alice Ghost' } });
    resolveUrl(md1.pending, '/api/me', { success: true, user: { id: 'u_alice', name: 'Alice Ghost' } });
    await Promise.all([pD1Onb, pD1You]);
    const wdD1Outcome = {
      currentUserNull: md1.s.state.currentUser === null,
      ownerAnon: md1.s.state._activeFeedSessionOwnerKey === 'anon',
      noToken: md1.s.storage.getItem('kandid_token') === null,
      noYouDom: md1.s.doc.getElementById('youProfileName').textContent === ''
    };

    const md2 = makeRealBoot({ kandid_token: 'tok_alice' });
    const pD2Onb = md2.s.checkOnboarding();
    const pD2You = md2.s.loadYouScreen();
    await flushMicrotasks();
    const d2AliceAuthReq = takePending(md2.pending, '/api/auth/me');
    const d2AliceMeReq = takePending(md2.pending, '/api/me');
    let d2SwDone = false;
    const pD2Sw = md2.s.switchUserAccount('bob').then(() => { d2SwDone = true; });
    for (let i = 0; i < 40 && !d2SwDone; i++) {
      await flushMicrotasks();
      for (const p of md2.pending) {
        if (p._resolved || p === d2AliceAuthReq || p === d2AliceMeReq) continue;
        p._resolved = true;
        if (p.url.startsWith('/api/auth/switch')) {
          p.resolve({ success: true, token: 'tok_bob', user: { id: 'u_bob', name: 'Bob Sw', handle: 'bob' } });
        } else if (p.url.startsWith('/api/me?')) {
          p.resolve({ success: true, user: { id: 'u_bob', name: 'Bob Sw', handle: 'bob' } });
        } else if (p.url === '/api/me') {
          p.resolve({ success: true, user: { id: 'u_bob', name: 'Bob Sw', handle: 'bob' } });
        } else {
          p.resolve({ success: true, feed: [], moments: [], memories: [], xp: 10, history: [], campus: { id: 'comm_a', name: 'Alpha' } });
        }
      }
    }
    await pD2Sw;
    if (d2AliceAuthReq && !d2AliceAuthReq._resolved) {
      d2AliceAuthReq._resolved = true;
      d2AliceAuthReq.resolve({ user: { id: 'u_alice', name: 'Alice Late' } });
    }
    if (d2AliceMeReq && !d2AliceMeReq._resolved) {
      d2AliceMeReq._resolved = true;
      d2AliceMeReq.resolve({ success: true, user: { id: 'u_alice', name: 'Alice Late' } });
    }
    await Promise.all([pD2Onb, pD2You]);
    const wdD2Outcome = {
      bobPreserved: md2.s.state.currentUser && md2.s.state.currentUser.id === 'u_bob',
      bobTokenPreserved: md2.s.storage.getItem('kandid_token') === 'tok_bob',
      bobYouDom: md2.s.doc.getElementById('youProfileName').textContent === 'Bob Sw'
    };

    // M7: Settlement edge cases (transient fail preserves token, /api/me 401 after 200 auth/me, /api/me 500 fallback, UID conflict, raw token swap, undefined->user fail-closed, Listener 1->2 & 2->1 orders)
    const ms1 = makeRealBoot({ kandid_token: 'tok_alice' });
    const pS1L1 = ms1.s.runBootListener1();
    const pS1Onb = ms1.s.checkOnboarding();
    await flushMicrotasks();
    resolveUrl(ms1.pending, '/api/auth/me', { success: false, _timeout: true, error: 'Timeout' });
    resolveUrl(ms1.pending, '/api/me', { success: true, user: { id: 'u_alice', name: 'Alice You', handle: 'alice' } });
    await Promise.all([pS1L1, pS1Onb]);
    const timeoutUnresolved = {
      ownerPending: ms1.s.state._activeFeedSessionOwnerKey === 'auth_pending',
      tokenKept: ms1.s.storage.getItem('kandid_token') === 'tok_alice',
      currentUserNull: ms1.s.state.currentUser === null,
      waitDone: ms1.s.state._bootListenerWaitCompleted === true,
      noFollowOnCalls: ms1.s.followOnCalls.filter(c => c === 'notifications' || c === 'chat').length === 0
    };
    const pS1Retry = ms1.s.checkOnboarding();
    await flushMicrotasks();
    resolveUrl(ms1.pending, '/api/auth/me', { user: { id: 'u_alice', name: 'Alice Retry', handle: 'alice' } });
    await flushMicrotasks();
    const feedRetryReq = resolveUrl(ms1.pending, '/api/feed', { success: true, feed: [{ id: 'alice_retry_feed_1', location_city: 'Delhi', main_img: 'a.jpg', pip_img: 'b.jpg' }], next_cursor: '', has_more: false });
    await pS1Retry;
    await flushMicrotasks();
    const retryAfterTimeout = {
      feedRequested: Boolean(feedRetryReq),
      attempt2Ok: ms1.s.state.currentUser && ms1.s.state.currentUser.id === 'u_alice',
      feedIds: ms1.s.doc.getElementById('feedStreamContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean),
      notifAndChatDispatched: ms1.s.followOnCalls.includes('notifications') && ms1.s.followOnCalls.includes('chat'),
      youScreenRetried: ms1.pending.some(p => p.url.indexOf('/api/me') === 0)
    };

    // /api/me 401 after /api/auth/me 200 -> preserves verified session & token, skips /api/user/profile fallback, writes zero You aggregates
    const msMe401 = makeRealBoot({ kandid_token: 'tok_alice' });
    const pMe401Onb = msMe401.s.checkOnboarding();
    await flushMicrotasks();
    resolveUrl(msMe401.pending, '/api/auth/me', { user: { id: 'u_alice', name: 'Alice Core', handle: 'alice' } });
    await pMe401Onb;
    const callsBeforeYou = msMe401.pending.length;
    const pMe401You = msMe401.s.loadYouScreen();
    await flushMicrotasks();
    resolveUrl(msMe401.pending, '/api/me', { success: false, _status: 401, error: 'Unauthenticated' });
    await pMe401You;
    const youUrls401 = msMe401.pending.slice(callsBeforeYou).map(p => p.url);
    const me401Outcome = {
      skippedProfileFallback: !youUrls401.some(u => u.indexOf('/api/user/profile') === 0 || u.indexOf('/api/me/moments') === 0),
      tokenPreserved: msMe401.s.storage.getItem('kandid_token') === 'tok_alice',
      ownerPreserved: msMe401.s.state._activeFeedSessionOwnerKey === 'user:u_alice'
    };

    // /api/me 500 + /api/user/profile 500 after /api/auth/me 200 -> core name rendered, no logout, no loadMyMoments
    const msMe500 = makeRealBoot({ kandid_token: 'tok_alice' });
    const p500Onb = msMe500.s.checkOnboarding();
    await flushMicrotasks();
    resolveUrl(msMe500.pending, '/api/auth/me', { user: { id: 'u_alice', name: 'Alice Verified Core', handle: 'alice' } });
    await p500Onb;
    const callsBefore500 = msMe500.pending.length;
    const p500You = msMe500.s.loadYouScreen();
    await flushMicrotasks();
    resolveUrl(msMe500.pending, '/api/me', { success: false, _status: 500, error: 'DB err' });
    await flushMicrotasks();
    resolveUrl(msMe500.pending, '/api/user/profile', { success: false, _status: 500, error: 'DB err' });
    await p500You;
    const me500Outcome = {
      coreNameShown: msMe500.s.doc.getElementById('youProfileName').textContent === 'Alice Verified Core',
      noMomentsSubCall: !msMe500.pending.slice(callsBefore500).some(p => p.url.indexOf('/api/me/moments') === 0),
      stillAuthed: msMe500.s.state._activeFeedSessionOwnerKey === 'user:u_alice'
    };

    // UID conflict on /api/me (u_bob after /api/auth/me u_alice) & raw token swap rejection
    const msConf = makeRealBoot({ kandid_token: 'tok_alice' });
    const pConfOnb = msConf.s.checkOnboarding();
    await flushMicrotasks();
    resolveUrl(msConf.pending, '/api/auth/me', { user: { id: 'u_alice', name: 'Alice Real', handle: 'alice' } });
    await pConfOnb;
    const pConfYou = msConf.s.loadYouScreen();
    await flushMicrotasks();
    resolveUrl(msConf.pending, '/api/me', { success: true, user: { id: 'u_bob', name: 'Bob Spoof', handle: 'bob' } });
    await pConfYou;
    const uidConflictRejected = msConf.s.state.currentUser.id === 'u_alice' && msConf.s.doc.getElementById('youProfileName').textContent !== 'Bob Spoof';

    const msSwap = makeRealBoot({ kandid_token: 'tok_alice' });
    const pSwapOnb = msSwap.s.checkOnboarding();
    await flushMicrotasks();
    msSwap.s.storage.setItem('kandid_token', 'tok_bob');
    msSwap.s.state.token = 'tok_bob';
    resolveUrl(msSwap.pending, '/api/auth/me', { user: { id: 'u_alice', name: 'Alice OldTok' } });
    await pSwapOnb;
    const tokenSwapRejected = msSwap.s.state.currentUser === null && msSwap.s.state._activeFeedSessionOwnerKey === 'auth_pending';

    // undefined -> user:<id> fail-closed reset
    const sUndef = makeSandbox('foryou', { includeExtendedScreens: true, currentUser: { id: 'u_alice' }, token: 'tok_alice', initialOwnerKey: undefined });
    sUndef.storage.setItem('kandid_feed_cache_foryou', JSON.stringify({ success: true, user_id: 'u_alice', feed: [{ id: 'stale_undef', main_img: 'a.jpg', pip_img: 'b.jpg' }] }));
    sUndef.setApi(async () => ({ success: false, error: 'offline' }));
    await sUndef.loadFeedMoments('foryou');
    const undefinedOwnerReset = sUndef.storage.getItem('kandid_feed_cache_foryou') === null && sUndef.doc.getElementById('feedStreamContainer').children.length === 0;

    // Listener #1 -> Listener #2 (slow /api/me doesn't block notifications/chat once /api/auth/me 200 succeeds!)
    const ml12 = makeRealBoot({ kandid_token: 'tok_alice' });
    let l12Done = false;
    const pL12_1 = ml12.s.runBootListener1().then(() => { l12Done = true; });
    const pL12_2 = ml12.s.checkOnboarding();
    await flushMicrotasks();
    resolveUrl(ml12.pending, '/api/auth/me', { user: { id: 'u_alice', name: 'Alice L12', handle: 'alice' } });
    await flushMicrotasks();
    const l12CallsAfterAuthMe = {
      notifCount: ml12.s.followOnCalls.filter(x => x === 'notifications').length,
      chatCount: ml12.s.followOnCalls.filter(x => x === 'chat').length,
      feedReloadDispatched: ml12.pending.filter(p => p.url.indexOf('/api/feed') === 0).length === 1
    };
    for (let i = 0; i < 40 && !l12Done; i++) {
      await flushMicrotasks();
      for (const p of ml12.pending) {
        if (p._resolved) continue;
        p._resolved = true;
        if (p.url.indexOf('/api/feed') === 0) {
          p.resolve({ success: true, feed: [{ id: 'alice_l12_1', main_img: 'a.jpg', pip_img: 'b.jpg' }], next_cursor: '', has_more: false });
        } else if (p.url === '/api/me') {
          p.resolve({ success: true, user: { id: 'u_alice', name: 'Alice L12', handle: 'alice' } });
        } else {
          p.resolve({ success: true, moments: [], memories: [], xp: 20, history: [] });
        }
      }
    }
    await Promise.all([pL12_1, pL12_2]);

    // Listener #2 -> Listener #1 order & 401 aborts /api/me
    const ml21 = makeRealBoot({ kandid_token: 'tok_alice' });
    let l21Done = false;
    const pL21_2 = ml21.s.checkOnboarding();
    const pL21_1 = ml21.s.runBootListener1().then(() => { l21Done = true; });
    await flushMicrotasks();
    resolveUrl(ml21.pending, '/api/auth/me', { user: { id: 'u_alice', name: 'Alice L21', handle: 'alice' } });
    for (let i = 0; i < 40 && !l21Done; i++) {
      await flushMicrotasks();
      for (const p of ml21.pending) {
        if (p._resolved) continue;
        p._resolved = true;
        if (p.url.indexOf('/api/feed') === 0) {
          p.resolve({ success: true, feed: [{ id: 'alice_l21_1', main_img: 'a.jpg', pip_img: 'b.jpg' }], next_cursor: '', has_more: false });
        } else if (p.url === '/api/me') {
          p.resolve({ success: true, user: { id: 'u_alice', name: 'Alice L21', handle: 'alice' } });
        } else {
          p.resolve({ success: true, moments: [], memories: [], xp: 20, history: [] });
        }
      }
    }
    await Promise.all([pL21_1, pL21_2]);

    // Explicit login after anonymous boot -> bumps epoch 0 -> >=1, sets user:u_bob
    const mAnonLogin = makeRealBoot({});
    await mAnonLogin.s.checkOnboarding();
    mAnonLogin.s.doc.getElementById('loginIdentifier').value = 'bob';
    mAnonLogin.s.doc.getElementById('loginPassword').value = 'secret';
    let anonLoginDone = false;
    const pAnonLogin = mAnonLogin.s.submitUserLogin().then(() => { anonLoginDone = true; });
    for (let i = 0; i < 40 && !anonLoginDone; i++) {
      await flushMicrotasks();
      for (const p of mAnonLogin.pending) {
        if (p._resolved) continue;
        p._resolved = true;
        if (p.url.indexOf('/api/auth/login') === 0) {
          p.resolve({ success: true, token: 'tok_bob_login', user: { id: 'u_bob_login', name: 'Bob Login', handle: 'bob' } });
        } else if (p.url === '/api/me') {
          p.resolve({ success: true, user: { id: 'u_bob_login', name: 'Bob Login', handle: 'bob' } });
        } else {
          p.resolve({ success: true, feed: [], moments: [], memories: [], xp: 10, history: [], campus: { id: 'comm_a', name: 'Alpha' } });
        }
      }
    }
    await pAnonLogin;
    const anonLoginOutcome = {
      epochBumped: mAnonLogin.s._getFeedSessionEpoch() >= 1,
      ownerBob: mAnonLogin.s.state._activeFeedSessionOwnerKey === 'user:u_bob_login',
      uidBob: mAnonLogin.s.getActiveUserId() === 'u_bob_login'
    };

    const ml401 = makeRealBoot({ kandid_token: 'tok_bad' });
    const p401_1 = ml401.s.runBootListener1();
    const p401_2 = ml401.s.checkOnboarding();
    await flushMicrotasks();
    resolveUrl(ml401.pending, '/api/auth/me', { success: false, _status: 401, error: 'Unauthenticated' });
    await flushMicrotasks();
    resolveUrl(ml401.pending, '/api/me', { success: true, user: { id: 'u_alice', name: 'Late Me After 401' } });
    await Promise.all([p401_1, p401_2]);

    // Finding A1: Switching Feed sub-tab to 'community' before boot auth settles reloads Community (not hidden For You)
    const mSub = makeRealBoot({ kandid_token: 'tok_alice' });
    let subL1Done = false;
    const pSubL1 = mSub.s.runBootListener1().then(() => { subL1Done = true; });
    const pSubOnb = mSub.s.checkOnboarding();
    await flushMicrotasks();
    mSub.s.selectSubTab('community');
    await flushMicrotasks();
    const pendingBeforeSubSettle = mSub.pending.length;
    resolveUrl(mSub.pending, '/api/auth/me', { success: true, user: { id: 'u_alice', name: 'Alice Sub', campus: 'Alpha' } });
    await flushMicrotasks();
    const callsAfterSubSettle = mSub.pending.slice(pendingBeforeSubSettle).map(p => p.url);
    for (let i = 0; i < 40 && !subL1Done; i++) {
      await flushMicrotasks();
      for (const p of mSub.pending) {
        if (p._resolved) continue;
        p._resolved = true;
        if (p.url.indexOf('/api/community/detail') === 0) {
          p.resolve({ success: true, campus: { id: 'comm_a', name: 'Alpha', location: 'DEL' } });
        } else if (p.url.indexOf('/api/community/public-feed') === 0) {
          p.resolve({ success: true, moments: [{ id: 'sub_comm_1', primary_community_id: 'comm_a', main_img: 'a.jpg', pip_img: 'p.jpg' }], next_cursor: '', has_more: false });
        } else if (p.url.indexOf('/api/community/discover') === 0) {
          p.resolve({ success: true, near_you: [] });
        } else if (p.url === '/api/me') {
          p.resolve({ success: true, user: { id: 'u_alice', name: 'Alice Sub', campus: 'Alpha' } });
        } else {
          p.resolve({ success: true, moments: [], memories: [], xp: 20, history: [] });
        }
      }
    }
    await Promise.all([pSubL1, pSubOnb]);
    const subTabBeforeAuth = {
      communityDispatched: callsAfterSubSettle.some(u => u.indexOf('/api/community/') === 0),
      noForYouReloadOnCommunity: !callsAfterSubSettle.some(u => u.indexOf('/api/feed?circle=all') === 0),
      notifChatOk: mSub.s.followOnCalls.includes('notifications') && mSub.s.followOnCalls.includes('chat'),
      communityDomRendered: mSub.s.doc.getElementById('campusMomentsContainer').children.some(n => n.dataset && n.dataset.postId === 'sub_comm_1')
    };

    // Finding A2: Watchdog/unresolved boot -> switch to 'nearby' -> explicit retry reloads Nearby + notifications + chat + You
    const mRetryNearby = makeRealBoot({ kandid_token: 'tok_alice' });
    const pRnL1 = mRetryNearby.s.runBootListener1();
    const pRnOnb = mRetryNearby.s.checkOnboarding();
    await flushMicrotasks();
    resolveUrl(mRetryNearby.pending, '/api/auth/me', { success: false, _timeout: true, error: 'Timeout' });
    for (let i = 0; i < 40; i++) {
      await flushMicrotasks();
      const meReq = resolveUrl(mRetryNearby.pending, '/api/me', { success: true, user: { id: 'u_alice', name: 'Alice Before' } });
      if (!meReq && !mRetryNearby.pending.some(p => !p._resolved && p.url.indexOf('/api/auth/me') !== 0)) break;
      for (const p of mRetryNearby.pending) {
        if (p._resolved || p.url.indexOf('/api/auth/me') === 0) continue;
        p._resolved = true;
        p.resolve({ success: true, moments: [], memories: [], xp: 20, history: [] });
      }
    }
    await Promise.all([pRnL1, pRnOnb]);
    mRetryNearby.s.selectSubTab('nearby');
    for (let i = 0; i < 10; i++) {
      await flushMicrotasks();
      for (const p of mRetryNearby.pending) {
        if (!p._resolved) {
          p._resolved = true;
          p.resolve({ success: true, feed: [] });
        }
      }
    }
    const pendingBeforeRetryNearby = mRetryNearby.pending.length;
    const pRnRetry = mRetryNearby.s.checkOnboarding();
    await flushMicrotasks();
    resolveUrl(mRetryNearby.pending, '/api/auth/me', { success: true, user: { id: 'u_alice', name: 'Alice Retry Nearby' } });
    for (let i = 0; i < 40; i++) {
      await flushMicrotasks();
      let didWork = false;
      for (const p of mRetryNearby.pending) {
        if (p._resolved) continue;
        p._resolved = true;
        didWork = true;
        if (p.url === '/api/nearby/feed' || p.url.indexOf('/api/feed?circle=nearby') === 0) {
          p.resolve({ success: true, feed: [{ id: 'nearby_retry_1', location_city: 'Delhi', location_label: 'Delhi · Within 1 km', main_img: 'n.jpg', pip_img: 'p.jpg' }], next_cursor: '', has_more: false });
        } else if (p.url === '/api/me') {
          p.resolve({ success: true, user: { id: 'u_alice', name: 'Alice Retry Nearby' } });
        } else {
          p.resolve({ success: true, moments: [], memories: [], xp: 20, history: [] });
        }
      }
      if (!didWork && i > 2) break;
    }
    await pRnRetry;
    await flushMicrotasks();
    const callsAfterRetryNearby = mRetryNearby.pending.slice(pendingBeforeRetryNearby).map(p => p.url);
    const retryNearbyOutcome = {
      nearbyDispatched: callsAfterRetryNearby.some(u => u === '/api/nearby/feed' || u.indexOf('/api/feed?circle=nearby') === 0),
      noForYouReload: !callsAfterRetryNearby.some(u => u.indexOf('/api/feed?circle=all') === 0),
      notifChatYouDispatched:
        mRetryNearby.s.followOnCalls.includes('notifications') &&
        mRetryNearby.s.followOnCalls.includes('chat') &&
        callsAfterRetryNearby.some(u => u.indexOf('/api/me') === 0),
      youDomUpdated: mRetryNearby.s.doc.getElementById('youProfileName').textContent === 'Alice Retry Nearby'
    };

    // Finding A3: User switches to Search before auth settles -> keeps feed blocked flag until user returns to Feed
    const mSrch = makeRealBoot({ kandid_token: 'tok_alice' });
    let srL1Done = false;
    const pSrL1 = mSrch.s.runBootListener1().then(() => { srL1Done = true; });
    const pSrOnb = mSrch.s.checkOnboarding();
    await flushMicrotasks();
    mSrch.s.switchScreenView('search');
    const pendingBeforeSrSettle = mSrch.pending.length;
    resolveUrl(mSrch.pending, '/api/auth/me', { success: true, user: { id: 'u_alice', name: 'Alice Search' } });
    await flushMicrotasks();
    const callsWhileOnSearch = mSrch.pending.slice(pendingBeforeSrSettle).map(p => p.url);
    for (let i = 0; i < 40 && !srL1Done; i++) {
      await flushMicrotasks();
      for (const p of mSrch.pending) {
        if (p._resolved) continue;
        p._resolved = true;
        if (p.url === '/api/me') {
          p.resolve({ success: true, user: { id: 'u_alice', name: 'Alice Search' } });
        } else {
          p.resolve({ success: true, moments: [], memories: [], xp: 20, history: [] });
        }
      }
    }
    await Promise.all([pSrL1, pSrOnb]);
    const blockedFlagStillSetOnSearch = mSrch.s.state._feedBlockedByAuthPending === true;
    const pendingBeforeReturnFeed = mSrch.pending.length;
    mSrch.s.switchScreenView('feed');
    await flushMicrotasks();
    const callsAfterReturnFeed = mSrch.pending.slice(pendingBeforeReturnFeed).map(p => p.url);
    resolveUrl(mSrch.pending, '/api/feed?circle=all', { success: true, feed: [{ id: 'feed_after_search_1', main_img: 'a.jpg', pip_img: 'p.jpg' }], next_cursor: '', has_more: false });
    await flushMicrotasks();
    const searchThenFeedOutcome = {
      noHiddenFeedWhileOnSearch: !callsWhileOnSearch.some(u => u.indexOf('/api/feed') === 0),
      searchAndNotifChatRan:
        mSrch.s.followOnCalls.includes('search') &&
        mSrch.s.followOnCalls.includes('notifications') &&
        mSrch.s.followOnCalls.includes('chat'),
      blockedFlagStillSetOnSearch,
      reloadedOnReturnToFeed: callsAfterReturnFeed.some(u => u.indexOf('/api/feed?circle=all') === 0),
      feedDomRenderedAfterReturn: mSrch.s.doc.getElementById('feedStreamContainer').children.some(n => n.dataset && n.dataset.postId === 'feed_after_search_1')
    };

    out.scenarioM = {
      m1Boot,
      m1AuthMeCalls,
      m1PostIds,
      m2BootOwner,
      m2PreActiveUid,
      m2PreAuth,
      m2PostPromote,
      m3AliceEvicted,
      m3BobIds,
      wdAOutcome,
      wdBOutcome,
      wdCOutcome,
      wdD1Outcome,
      wdD2Outcome,
      timeoutUnresolved,
      retryAfterTimeout,
      me401Outcome,
      me500Outcome,
      uidConflictRejected,
      tokenSwapRejected,
      undefinedOwnerReset,
      l12Done,
      l12CallsAfterAuthMe,
      l12YouOk: ml12.s.doc.getElementById('youProfileName').textContent === 'Alice L12',
      l21SingleAuthMe: ml21.pending.filter(p => p.url.indexOf('/api/auth/me') === 0).length === 1,
      l21SingleNotifChat: ml21.s.followOnCalls.filter(x => x === 'notifications').length === 1 && ml21.s.followOnCalls.filter(x => x === 'chat').length === 1,
      l401BlockedNotifChat: ml401.s.followOnCalls.filter(x => x === 'notifications' || x === 'chat').length === 0 && ml401.s.state._activeFeedSessionOwnerKey === 'anon' && ml401.s.doc.getElementById('youProfileName').textContent === '',
      anonLoginOutcome,
      subTabBeforeAuth,
      retryNearbyOutcome,
      searchThenFeedOutcome
    };
  }

  // ---------------- SCENARIO N: F-2 Visible vs Background Community Writers, Mutations, and Dock Scenario A/B ----------------
  {
    const flushMicrotasks = async (n = 10) => {
      for (let i = 0; i < n; i++) await Promise.resolve();
    };
    const makeCommEnv = (circle, screen) => {
      const s = makeSandbox(circle, { includeExtendedScreens: true, currentUser: { id: 'u_alice', name: 'Alice', campus: 'Alpha' }, token: 'tok_alice' });
      s.state.activeScreen = screen || 'feed';
      s.state.activeCommunityId = 'comm_a';
      s.state.activeCommunity = 'Alpha';
      const pending = [];
      s.setApi((url, reqOpts) => new Promise(resolve => pending.push({ url, reqOpts, resolve, _resolved: false })));
      return { s, pending };
    };
    const resNext = (pending, substr, payload) => {
      const r = pending.find(p => !p._resolved && p.url.includes(substr));
      if (r) { r._resolved = true; r.resolve(payload); }
      return r;
    };

    // N1 Order A: Background starts off-tab ('foryou') -> user opens visible 'community' -> visible wins, late background ignored
    const na = makeCommEnv('foryou', 'feed');
    const pBgA = na.s.loadCommunityScreen();
    await flushMicrotasks();
    const bgFeedReqA = na.pending.find(p => p.url.includes('public-feed'));
    na.s.selectSubTab('community');
    await flushMicrotasks();
    const visFeedReqA = na.pending.filter(p => p.url.includes('public-feed') && p !== bgFeedReqA)[0];
    visFeedReqA._resolved = true;
    visFeedReqA.resolve({ success: true, moments: [{ id: 'vis_a1', primary_community_id: 'comm_a', main_img: 'v.jpg', pip_img: 'p.jpg' }], next_cursor: 'cur_vis_2', has_more: true });
    await flushMicrotasks();
    resNext(na.pending, '/api/community/detail', { success: true, campus: { id: 'comm_a', name: 'Alpha', location: 'DEL' } });
    resNext(na.pending, '/api/community/detail', { success: true, campus: { id: 'comm_a', name: 'Alpha', location: 'DEL' } });
    resNext(na.pending, '/api/community/discover', { success: true, near_you: [] });
    bgFeedReqA._resolved = true;
    bgFeedReqA.resolve({ success: true, moments: [{ id: 'bg_stale_a', primary_community_id: 'comm_a', main_img: 'b.jpg', pip_img: 'p.jpg' }], next_cursor: 'cur_bg_stale', has_more: false });
    const bgAResult = await pBgA;
    const orderAIds = na.s.doc.getElementById('campusMomentsContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);

    // N2 Order B + Completed Snapshot: Visible active or completed refuses explicit { background: true } pre-fetch cleanly
    const nb = makeCommEnv('community', 'feed');
    const pVisB = nb.s.loadCommunityScreen();
    await flushMicrotasks();
    const callsDuringVis = nb.pending.length;
    const revBeforeBgRefuse = nb.s.state._communityAuthoritativeWriterRev;
    const bgSkipActive = await nb.s.loadCommunityScreen({ background: true });
    const zeroCallsOnActiveRefuse = nb.pending.length === callsDuringVis && nb.s.state._communityAuthoritativeWriterRev === revBeforeBgRefuse;
    resNext(nb.pending, '/api/community/detail', { success: true, campus: { id: 'comm_a', name: 'Alpha', location: 'DEL' } });
    resNext(nb.pending, 'public-feed', { success: true, moments: [{ id: 'vis_b1', primary_community_id: 'comm_a', main_img: 'v.jpg', pip_img: 'p.jpg' }], next_cursor: 'cur_b_2', has_more: true });
    await pVisB;
    resNext(nb.pending, '/api/community/discover', { success: true, near_you: [] });
    await flushMicrotasks();
    const callsAfterComplete = nb.pending.length;
    const bgSkipCompleted = await nb.s.loadCommunityScreen({ background: true });
    const completedSnapshotIntact = (
      nb.pending.length === callsAfterComplete &&
      nb.s.state.campusFeedCursor === 'cur_b_2' &&
      nb.s.doc.getElementById('campusMomentsContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean)[0] === 'vis_b1'
    );

    // N3 Dock Scenario A (preserve Page 1+2 DOM & cursor) vs Dock Scenario B (background replaces Page 1 off-screen & renders on return, invalidating old Page 2)
    const nd = makeCommEnv('community', 'feed');
    nd.s.loadCommunityScreen();
    await flushMicrotasks();
    resNext(nd.pending, '/api/community/detail', { success: true, campus: { id: 'comm_a', name: 'Alpha', location: 'DEL' } });
    resNext(nd.pending, 'public-feed', { success: true, moments: [{ id: 'm1', primary_community_id: 'comm_a', main_img: '1.jpg', pip_img: 'p.jpg' }], next_cursor: 'cur_2', has_more: true });
    await flushMicrotasks();
    resNext(nd.pending, '/api/community/discover', { success: true, near_you: [] });
    const pNdMore = nd.s.loadMoreCampusMoments();
    await flushMicrotasks();
    resNext(nd.pending, 'cursor=cur_2', { success: true, moments: [{ id: 'm2', primary_community_id: 'comm_a', main_img: '2.jpg', pip_img: 'p.jpg' }], next_cursor: 'cur_3', has_more: true });
    await pNdMore;
    nd.s.switchScreenView('you');
    nd.s.switchScreenView('feed');
    const dockScenarioA = {
      ids: nd.s.doc.getElementById('campusMomentsContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean),
      cursor: nd.s.state.campusFeedCursor,
      btnDisabled: nd.s.doc.getElementById('campusMomentsLoadMoreBtn').disabled
    };

    // Scenario B: go off-screen to 'you', run background loadCommunityScreen, keep DOM untouched until returning to 'feed'
    nd.s.switchScreenView('you');
    const pBgB = nd.s.loadCommunityScreen({ background: true });
    await flushMicrotasks();
    const domBeforeBgSettle = nd.s.doc.getElementById('campusMomentsContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);
    resNext(nd.pending, '/api/community/detail', { success: true, campus: { id: 'comm_a', name: 'Alpha', location: 'MUM' } });
    resNext(nd.pending, 'public-feed', {
      success: true,
      moments: [
        { id: 'm_f1', primary_community_id: 'comm_a', main_img: 'f1.jpg', pip_img: 'p.jpg' },
        { id: 'm_f1', primary_community_id: 'comm_a', main_img: 'f1.jpg', pip_img: 'p.jpg' }
      ],
      next_cursor: 'cur_f_2',
      has_more: true
    });
    const bgBRes = await pBgB;
    const domAfterBgSettleStillOld = nd.s.doc.getElementById('campusMomentsContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);
    const netCountBeforeReturn = nd.pending.length;
    nd.s.switchScreenView('feed');
    const netCountAfterReturn = nd.pending.length;
    const domAfterScenarioBReturn = nd.s.doc.getElementById('campusMomentsContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);
    const pMoreB2 = nd.s.loadMoreCampusMoments();
    await flushMicrotasks();
    resNext(nd.pending, 'cursor=cur_f_2', { success: true, moments: [{ id: 'm_f2', primary_community_id: 'comm_a', main_img: 'f2.jpg', pip_img: 'p.jpg' }], next_cursor: '', has_more: false });
    await pMoreB2;
    const domAfterBPage2 = nd.s.doc.getElementById('campusMomentsContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);
    nd.s.toggleAllCampusMomentsView();
    const seqIdsAfterToggle = nd.s.doc.getElementById('campusMomentsContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);

    // Failed background pre-fetch must NOT clobber good cached state or mark _campusNeedsDomSync
    nd.s.switchScreenView('you');
    const bgFailRes = await (() => {
      const p = nd.s.loadCommunityScreen({ background: true });
      return flushMicrotasks().then(() => {
        resNext(nd.pending, '/api/community/detail', { success: false });
        resNext(nd.pending, 'public-feed', { success: false, _status: 500 });
        return p;
      });
    })();
    const failedBgNoWipe = bgFailRes.error === true && nd.s.state._campusNeedsDomSync === false && nd.s.state.campusLastLoadedMoments.length === 2;

    // N4 Mutation callers: publishCapturedMoment / handleDeleteCurrentMoment / handleDeletePerspectiveMoment & mutEpoch logout guard
    const nm = makeCommEnv('foryou', 'feed');
    nm.s.doc.getElementById('reviewCaptionInput').value = 'New moment';
    let pubDone = false;
    const pPub = nm.s.publishCapturedMoment().then(() => { pubDone = true; });
    for (let i = 0; i < 40 && !pubDone; i++) {
      await flushMicrotasks();
      for (const p of nm.pending) {
        if (p._resolved) continue;
        p._resolved = true;
        if (p.url.startsWith('/api/moments/capture')) {
          p.resolve({ success: true, post: { id: 'p_new_1' } });
        } else if (p.url.startsWith('/api/feed')) {
          p.resolve({ success: true, feed: [], next_cursor: '', has_more: false });
        } else if (p.url.startsWith('/api/community/detail')) {
          p.resolve({ success: true, campus: { id: 'comm_a', name: 'Alpha', location: 'DEL' } });
        } else if (p.url.includes('public-feed')) {
          p.resolve({ success: true, moments: [{ id: 'pub_bg_1', main_img: '1.jpg', pip_img: 'p.jpg' }], next_cursor: '', has_more: false });
        } else if (p.url === '/api/me') {
          p.resolve({ success: true, user: { id: 'u_alice', name: 'Alice' } });
        } else {
          p.resolve({ success: true, moments: [], memories: [], xp: 10, history: [] });
        }
      }
    }
    await pPub;
    const pubBgNeedsSync = nm.s.state._campusNeedsDomSync === true && nm.s.state.campusLastLoadedMoments.some(m => m.id === 'pub_bg_1');

    // handleDeletePerspectiveMoment while Community visible updates DOM directly
    const nmp = makeCommEnv('community', 'feed');
    nmp.s.state.currentViewingCluster = { id: 'cls_1', primary_moment: { id: 'pm_1' } };
    const pDelPersp = nmp.s.handleDeletePerspectiveMoment('p_persp_1');
    await flushMicrotasks();
    resNext(nmp.pending, '/api/moments/delete', { success: true });
    for (let i = 0; i < 20; i++) {
      await flushMicrotasks();
      for (const p of nmp.pending) {
        if (p._resolved) continue;
        p._resolved = true;
        if (p.url.includes('public-feed')) {
          p.resolve({ success: true, moments: [{ id: 'after_persp_del', primary_community_id: 'comm_a', main_img: '1.jpg', pip_img: 'p.jpg' }], next_cursor: '', has_more: false });
        } else if (p.url.startsWith('/api/community/detail')) {
          p.resolve({ success: true, campus: { id: 'comm_a', name: 'Alpha', location: 'DEL' } });
        } else {
          p.resolve({ success: true, feed: [], cluster: { id: 'cls_1', perspectives: [] }, moments: [], memories: [], near_you: [] });
        }
      }
    }
    await pDelPersp;
    const perspDelVisibleIds = nmp.s.doc.getElementById('campusMomentsContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);

    // Logout mid-delete stops post-mutation reloads via mutEpoch
    const nmd = makeCommEnv('community', 'feed');
    nmd.s.state.activeDetailMoment = { id: 'p_del_1' };
    const pDel = nmd.s.handleDeleteCurrentMoment();
    await flushMicrotasks();
    const callsBeforeLogoutDel = nmd.pending.length;
    nmd.s.logoutUser();
    resNext(nmd.pending, '/api/moments/delete', { success: true });
    await pDel;
    const deleteAfterLogoutNoReload = nmd.pending.length === callsBeforeLogoutDel;

    out.scenarioN = {
      orderABgSkipped: bgAResult && bgAResult.skipped === true,
      orderAIds,
      orderBBgSkipped: bgSkipActive && bgSkipActive.skipped === true && zeroCallsOnActiveRefuse,
      completedSnapshotIntact: bgSkipCompleted && bgSkipCompleted.skipped === true && completedSnapshotIntact,
      dockScenarioA,
      dockScenarioB: {
        bgOk: bgBRes && bgBRes.updated === true && bgBRes.count === 1,
        domBeforeBgSettle,
        domAfterBgSettleStillOld,
        noExtraFetchOnReturn: netCountBeforeReturn === netCountAfterReturn,
        domAfterScenarioBReturn,
        domAfterBPage2,
        seqIdsAfterToggle
      },
      failedBgNoWipe,
      pubBgNeedsSync,
      perspDelVisibleIds,
      deleteAfterLogoutNoReload
    };
  }

  // ---------------- SCENARIO O: F-3 Pending Page-2 Dock Leave/Return, Immediate Retry M2, Stale finally Alpha->Beta ----------------
  {
    const flushMicrotasks = async (n = 10) => {
      for (let i = 0; i < n; i++) await Promise.resolve();
    };
    const resNext = (pending, substr, payload) => {
      const r = pending.find(p => !p._resolved && p.url.includes(substr));
      if (r) { r._resolved = true; r.resolve(payload); }
      return r;
    };
    const makeF3Env = () => {
      const s = makeSandbox('community', { includeExtendedScreens: true, currentUser: { id: 'u_alice', name: 'Alice' }, token: 'tok_alice' });
      s.state.activeCommunityId = 'comm_a';
      s.state.activeCommunity = 'Alpha';
      const pending = [];
      s.setApi((url, reqOpts) => new Promise(resolve => pending.push({ url, reqOpts, resolve, _resolved: false })));
      return { s, pending };
    };

    // O1: Page 1 done -> Page 2 pending (M1) -> Dock You -> Dock Feed before M1 settles -> Immediate Retry (M2) -> M1 settles first -> M2 wins
    const o1 = makeF3Env();
    await (() => {
      const p = o1.s.loadCommunityScreen();
      return flushMicrotasks().then(() => {
        resNext(o1.pending, '/api/community/detail', { success: true, campus: { id: 'comm_a', name: 'Alpha', location: 'DEL' } });
        resNext(o1.pending, 'public-feed', { success: true, moments: [{ id: 'a_m1', primary_community_id: 'comm_a', main_img: '1.jpg', pip_img: 'p.jpg' }], next_cursor: 'cur_2', has_more: true });
        return p;
      });
    })();
    resNext(o1.pending, '/api/community/discover', { success: true, near_you: [] });

    const btn = o1.s.doc.getElementById('campusMomentsLoadMoreBtn');
    const pM1 = o1.s.loadMoreCampusMoments();
    await flushMicrotasks();
    const m1Req = o1.pending.find(p => !p._resolved && p.url.includes('cursor=cur_2'));
    const btnLockedDuringM1 = btn.disabled === true && btn.textContent === 'LOADING...';

    o1.s.switchScreenView('you');
    o1.s.switchScreenView('feed');
    const dockReturnRecoverable = (
      btn.disabled === false &&
      btn.textContent === 'LOAD MORE MOMENTS ↓' &&
      o1.s.state.campusFeedLoading === false &&
      o1.s.state.campusFeedCursor === 'cur_2'
    );

    const pM2 = o1.s.loadMoreCampusMoments();
    await flushMicrotasks();
    const m2Req = o1.pending.find(p => !p._resolved && p !== m1Req && p.url.includes('cursor=cur_2'));
    m1Req._resolved = true;
    m1Req.resolve({ success: true, moments: [{ id: 'a_m1_stale', primary_community_id: 'comm_a', main_img: 's.jpg', pip_img: 'p.jpg' }], next_cursor: 'cur_bad', has_more: false });
    await pM1;
    const afterM1SettledM2StillLocked = (
      btn.disabled === true &&
      btn.textContent === 'LOADING...' &&
      o1.s.state.campusFeedLoading === true &&
      !o1.s.doc.getElementById('campusMomentsContainer').children.some(n => n.dataset && n.dataset.postId === 'a_m1_stale')
    );

    m2Req._resolved = true;
    m2Req.resolve({ success: true, moments: [{ id: 'a_m2_ok', primary_community_id: 'comm_a', main_img: '2.jpg', pip_img: 'p.jpg' }], next_cursor: 'cur_3', has_more: false });
    await pM2;
    const afterM2Normalized = {
      ids: o1.s.doc.getElementById('campusMomentsContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean),
      hasMoreNormalized: o1.s.state.campusFeedHasMore === false,
      paginationHidden: o1.s.doc.getElementById('campusMomentsPagination').style.display === 'none',
      btnRestored: btn.disabled === false && btn.textContent === 'LOAD MORE MOMENTS ↓'
    };

    // O2: Stale Alpha Page 2 finally while Beta Page 1/Page 2 loads + empty next_cursor normalization + network reject recovery
    const o2 = makeF3Env();
    await (() => {
      const p = o2.s.loadCommunityScreen();
      return flushMicrotasks().then(() => {
        resNext(o2.pending, '/api/community/detail', { success: true, campus: { id: 'comm_a', name: 'Alpha', location: 'DEL' } });
        resNext(o2.pending, 'public-feed', { success: true, moments: [{ id: 'alpha_1', primary_community_id: 'comm_a', main_img: '1.jpg', pip_img: 'p.jpg' }], next_cursor: 'cur_a_2', has_more: true });
        return p;
      });
    })();
    resNext(o2.pending, '/api/community/discover', { success: true, near_you: [] });
    const pAlphaMore = o2.s.loadMoreCampusMoments();
    await flushMicrotasks();
    const reqAlphaMore = o2.pending.find(p => !p._resolved && p.url.includes('cursor=cur_a_2'));

    o2.s.switchCommunity('comm_b', 'Beta');
    await flushMicrotasks();
    // Test stale Alpha Page 2 finally while Beta Page 1 is still loading -> Beta spinner & campusFeedLoading stay active
    const reqBetaFeed = o2.pending.find(p => !p._resolved && p !== reqAlphaMore && p.url.includes('public-feed'));
    reqAlphaMore._resolved = true;
    reqAlphaMore.resolve({ success: false, _network: true, error: 'Aborted' });
    await pAlphaMore;
    const betaPage1StillLoadingAfterAlphaMore = o2.s.state.campusFeedLoading === true;

    resNext(o2.pending, '/api/community/detail', { success: true, campus: { id: 'comm_b', name: 'Beta', location: 'MUM' } });
    reqBetaFeed._resolved = true;
    reqBetaFeed.resolve({ success: true, moments: [{ id: 'beta_1', primary_community_id: 'comm_b', main_img: 'b1.jpg', pip_img: 'p.jpg' }], next_cursor: 'cur_b_2', has_more: true });
    await flushMicrotasks();
    resNext(o2.pending, '/api/community/discover', { success: true, near_you: [] });
    const pBetaMore = o2.s.loadMoreCampusMoments();
    await flushMicrotasks();
    const reqBetaMore = o2.pending.find(p => !p._resolved && p.url.includes('cursor=cur_b_2'));
    const o2Btn = o2.s.doc.getElementById('campusMomentsLoadMoreBtn');
    const betaLockedAfterStaleAlphaFinally = (
      betaPage1StillLoadingAfterAlphaMore &&
      o2Btn.disabled === true &&
      o2Btn.textContent === 'LOADING...' &&
      o2.s.state.campusFeedLoading === true
    );
    // Test empty next_cursor with has_more:true normalizes to hasMore=false & toggle keeps View All parity
    reqBetaMore._resolved = true;
    reqBetaMore.resolve({ success: true, moments: [{ id: 'beta_2', primary_community_id: 'comm_b', main_img: 'b2.jpg', pip_img: 'p.jpg' }], next_cursor: '', has_more: true });
    await pBetaMore;
    o2.s.toggleAllCampusMomentsView();
    o2.s.toggleAllCampusMomentsView();
    const emptyCursorHiddenEvenAfterToggle = (
      o2.s.state.campusFeedHasMore === false &&
      o2.s.doc.getElementById('campusMomentsPagination').style.display === 'none'
    );

    // O3: Active network reject recovers button cleanly so retry succeeds
    const o3 = makeF3Env();
    await (() => {
      const p = o3.s.loadCommunityScreen();
      return flushMicrotasks().then(() => {
        resNext(o3.pending, '/api/community/detail', { success: true, campus: { id: 'comm_a', name: 'Alpha', location: 'DEL' } });
        resNext(o3.pending, 'public-feed', { success: true, moments: [{ id: 'o3_1', primary_community_id: 'comm_a', main_img: '1.jpg', pip_img: 'p.jpg' }], next_cursor: 'cur_o3_2', has_more: true });
        return p;
      });
    })();
    resNext(o3.pending, '/api/community/discover', { success: true, near_you: [] });
    const o3Btn = o3.s.doc.getElementById('campusMomentsLoadMoreBtn');
    const pO3Fail = o3.s.loadMoreCampusMoments();
    await flushMicrotasks();
    resNext(o3.pending, 'cursor=cur_o3_2', { success: false, _network: true });
    await pO3Fail;
    const recoveredAfterReject = o3Btn.disabled === false && o3Btn.textContent === 'LOAD MORE MOMENTS ↓' && !o3.s.state.campusFeedLoading && o3.s.state.campusFeedCursor === 'cur_o3_2';
    const pO3Retry = o3.s.loadMoreCampusMoments();
    await flushMicrotasks();
    resNext(o3.pending, 'cursor=cur_o3_2', { success: true, moments: [{ id: 'o3_2', primary_community_id: 'comm_a', main_img: '2.jpg', pip_img: 'p.jpg' }], next_cursor: 'cur_o3_3', has_more: true });
    await pO3Retry;
    const o3RetryIds = o3.s.doc.getElementById('campusMomentsContainer').children.map(n => n.dataset && n.dataset.postId).filter(Boolean);

    out.scenarioO = {
      btnLockedDuringM1,
      dockReturnRecoverable,
      afterM1SettledM2StillLocked,
      afterM2Normalized,
      betaLockedAfterStaleAlphaFinally,
      emptyCursorHiddenEvenAfterToggle,
      recoveredAfterReject,
      o3RetryIds
    };
  }

  process.stdout.write(JSON.stringify(out));
})().catch(function(err) {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
"""


class FeedCommunitySeparationFrontendTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".js",
            prefix="kandid_feed_sep_harness_",
            encoding="utf-8",
            delete=False,
        )
        try:
            tmp.write(FRONTEND_NODE_SCRIPT)
            tmp.close()
            proc = subprocess.run(
                ["node", tmp.name],
                cwd=PROJECT_DIR,
                capture_output=True,
                text=True,
                timeout=60,
            )
        finally:
            try:
                os.unlink(tmp.name)
            except OSError:
                pass
        if proc.returncode != 0:
            raise AssertionError("Frontend Node VM harness failed:\n" + proc.stderr + "\n" + proc.stdout)
        cls.res = json.loads(proc.stdout)

    def test_10_frontend_personal_posts_render_ordinary_location_never_clickable_community(self):
        a = self.res["scenarioA"]
        self.assertEqual(a["ids"], ["p_placeholder", "p_city_plus_campus", "p_coincide_comm_name"])
        for html in a["htmls"]:
            self.assertNotIn("openCampusPage", html)
            self.assertNotIn("Open Community Page", html)
            self.assertNotIn("NORTH CITY COMMUNITY", html)
        self.assertNotIn("AROUND YOU", a["htmls"][0])
        self.assertNotIn("INDIRANAGAR, BENGALURU", a["htmls"][1])
        self.assertNotIn("NORTH CITY UNIVERSITY", a["htmls"][2])

        self.assertEqual(a["nearbyIds"], ["p_placeholder", "p_city_plus_campus", "p_coincide_comm_name"])
        for html in a["nearbyHtmls"]:
            self.assertNotIn("openCampusPage", html)
            self.assertNotIn("Open Community Page", html)
            self.assertNotIn("NORTH CITY COMMUNITY", html)
            self.assertNotIn("NORTH CITY UNIVERSITY", html)
            self.assertNotIn("INDIRANAGAR, BENGALURU", html)
        self.assertEqual(len(a["nearbyLabelledHtml"]), 1)
        self.assertIn("Bengaluru · Within 1 km", a["nearbyLabelledHtml"][0])
        self.assertNotIn("openCampusPage", a["nearbyLabelledHtml"][0])
        self.assertNotIn("Open Community Page", a["nearbyLabelledHtml"][0])
        self.assertNotIn("NORTH CITY COMMUNITY", a["nearbyLabelledHtml"][0])

        self.assertEqual(a["legacyIds"], ["p_placeholder", "p_city_plus_campus", "p_coincide_comm_name"])
        for html in a["legacyHtmls"]:
            self.assertNotIn("openCampusPage", html)
            self.assertNotIn("Open Community Page", html)
            self.assertNotIn("NORTH CITY COMMUNITY", html)
        self.assertIn("AROUND YOU", a["legacyHtmls"][0])
        self.assertIn("INDIRANAGAR, BENGALURU", a["legacyHtmls"][1])
        self.assertIn("NORTH CITY UNIVERSITY", a["legacyHtmls"][2])

    def test_11_frontend_community_and_live_pulse_keep_navigation(self):
        d = self.res["scenarioD"]
        self.assertTrue(d["commHasOpenCampusPage"])
        self.assertTrue(d["pulseHasOpenCampusPage"])
        self.assertTrue(d["pulseLabel"])

    def test_13_frontend_stale_cache_eviction_and_defensive_filtering(self):
        b = self.res["scenarioB"]
        self.assertEqual(b["offlineIds"], ["c_personal"])
        self.assertEqual(b["sanitizedCacheIds"], ["c_personal"])
        self.assertEqual(b["apiIds"], ["api_ok"])
        self.assertEqual(b["afterMoreIds"], ["api_ok", "page2_ok"])
        self.assertTrue(b["cacheClearedForyou"])
        self.assertTrue(b["cacheClearedNearby"])
        self.assertTrue(b["unrelatedKept"])

        c = self.res["scenarioC"]
        self.assertTrue(c["cacheRemoved"])
        self.assertEqual(c["cardIds"], ["near_personal"])
        self.assertFalse(c["hasOpenCampusPage"])
        self.assertFalse(c["hasMisleadingLabel"])

    def test_15_frontend_community_cluster_cache_filtering(self):
        e = self.res["scenarioE"]
        self.assertEqual(e["e1OfflineIds"], ["p_pers_cls", "p_unknown_cls"])
        self.assertEqual(e["e1SanitizedIds"], ["p_pers_cls", "p_unknown_cls"])
        self.assertEqual(e["e2OfflineIds"], ["keep_modal_pers", "keep_unknown_cls"])
        self.assertFalse(e["unknownClassifiedAsComm"])
        self.assertFalse(e["personalClassifiedAsComm"])
        self.assertTrue(e["commClassifiedAsComm"])

    def test_16_frontend_cache_ownership_legacy_eviction_and_account_switch(self):
        f = self.res["scenarioF"]
        self.assertEqual(f["ownerlessRenderedIds"], [])
        self.assertTrue(f["ownerlessEvicted"])
        self.assertEqual(f["crossUserRenderedIds"], [])
        self.assertTrue(f["crossUserEvicted"])
        self.assertEqual(f["writtenUserId"], "u_alice")
        self.assertEqual(f["writtenScope"], "user")
        self.assertEqual(f["matchingCacheIds"], ["alice_post_1"])
        self.assertEqual(f["afterSwitchIds"], [])
        self.assertTrue(f["cacheClearedOnSwitch"])
        self.assertTrue(f["logoutClearedAllFeed"])
        self.assertTrue(f["unrelatedPreserved"])
        self.assertTrue(f["anonRejectedUserCache"])
        self.assertTrue(f["anonRejectedLegacyCache"])
        self.assertFalse(f["anonWrittenHasUserId"])
        self.assertEqual(f["anonWrittenScope"], "anonymous")
        self.assertEqual(f["anonOfflineIds"], ["anon_public_post"])

    def test_17_frontend_backend_primary_moment_and_originator_moment_clusters(self):
        g = self.res["scenarioG"]
        self.assertTrue(g["pmMetaClassified"])
        self.assertFalse(g["pmPersonalClassified"])
        self.assertTrue(g["omMetaClassified"])
        self.assertTrue(g["pmSingleIndexed"])
        self.assertTrue(g["omSingleIndexed"])
        self.assertTrue(g["pmSingleDirectAssoc"])
        self.assertTrue(g["omSingleDirectAssoc"])
        self.assertEqual(g["pmFilteredIds"], ["post_pm_pers", "post_unknown_only"])
        self.assertEqual(g["modalPmOfflineDomIds"], ["offline_keep_unknown"])
        self.assertTrue(g["modalPmPersistedIsComm"])

    def test_18_frontend_async_session_transition_race_protection(self):
        h = self.res["scenarioH"]
        self.assertTrue(h["h1CacheCleared"])
        self.assertEqual(h["h1DomAfterAlice"], [])
        self.assertEqual(h["h1MomentCacheAfterAlice"], [])
        self.assertEqual(h["h1BobIds"], ["bob_post_1", "bob_post_2"])
        self.assertEqual(h["h1BobCacheOwner"], "u_bob")
        self.assertEqual(h["h1bDomIds"], ["bob_own_1"])
        self.assertEqual(h["h1bCacheOwner"], "u_bob")
        self.assertEqual(h["h1bCacheIds"], ["bob_own_1"])
        self.assertEqual(h["h1bMomentCacheKeys"], ["bob_own_1"])
        self.assertEqual(h["h2DomIds"], [])
        self.assertEqual(h["h2MomentCacheKeys"], [])
        self.assertEqual(h["h3DomIds"], [])
        self.assertEqual(h["h3MomentCacheKeys"], [])
        for name, res in (
            ("login", h["loginTransition"]),
            ("google", h["googleTransition"]),
            ("onboarding", h["onboardingTransition"]),
            ("reset", h["resetTransition"]),
        ):
            self.assertTrue(res["staleRejectedFromDom"], f"{name} stale DOM leak")
            self.assertTrue(res["staleRejectedFromCache"], f"{name} stale cache leak")
            self.assertTrue(res["staleRejectedFromMomentCache"], f"{name} stale momentCache leak")
            self.assertNotEqual(res["cacheOwner"], "")
        self.assertTrue(h["checkMeMismatchRejected"])
        self.assertNotIn("alice_pre_switch_post", h["switchAcctDomIds"])
        self.assertEqual(h["switchAcctDomIds"], ["bob_sw_ok"])
        self.assertTrue(h["tabSwitchRejected"])
        self.assertTrue(h["staleMoreRejected"])
        self.assertEqual(h["supersededRefreshDomIds"], ["newer_refresh_post"])
        self.assertTrue(h["screenLeaveRejected"])
        self.assertTrue(h["invalidTokenRejected"])

    def test_19_frontend_you_screen_y1_y2_y3_and_standalone_connection_requests(self):
        i = self.res["scenarioI"]
        # loadYouScreen fallback & mid-flight session transitions
        self.assertEqual(i["iYouAfterStaleFallback"]["uid"], "u_bob")
        self.assertEqual(i["iYouAfterStaleFallback"]["activeUidStorage"], "u_bob")
        self.assertNotEqual(i["iYouAfterStaleFallback"]["profileName"], "Alice Leaked")
        self.assertNotEqual(i["iYouAfterStaleFallback"]["pendingCount"], 9)

        self.assertTrue(i["iYouMidState"]["didNotCallMemoriesOrProgress"])
        self.assertEqual(i["iYouMidState"]["pendingCountAfterStaleReq"], 0)
        self.assertEqual(i["iYouMidState"]["momentsChildCount"], 0)

        # Y1: standalone loadMyMoments
        self.assertNotIn("ALICE_SECRET_CAMPUS", i["y1AfterStaleHtml"])
        self.assertNotIn("ALICE_SECRET_CAMPUS", i["y1GridAfterStaleHtml"])
        self.assertIn("BOB_POSITIVE_CAMPUS", i["y1BobHtml"])
        self.assertIn("BOB_POSITIVE_CAMPUS", i["y1BobGridHtml"])

        # Y2: standalone loadYouJournalThumbnails
        self.assertEqual(i["y2ChildrenAfterStale"], 0)
        self.assertEqual(i["y2HtmlAfterStale"], "")
        self.assertIn("https://cdn.test/bob_journal.jpg", i["y2BobHtml"])

        # Y3: standalone loadProgressScreen
        self.assertEqual(i["y3AfterStale"]["youXp"], "0 XP")
        self.assertEqual(i["y3AfterStale"]["historyLen"], 0)
        self.assertEqual(i["y3Bob"]["youXp"], "100 XP")
        self.assertEqual(i["y3Bob"]["progressLevel"], "01")
        self.assertIn("Bob First Moment", i["y3Bob"]["historyHtml"])

        # Standalone loadConnectionRequests & loadNotifications
        self.assertEqual(i["crAfterStaleSession"]["pendingCount"], 0)
        self.assertNotEqual(i["crAfterStaleSession"]["secDisplay"], "block")
        self.assertEqual(i["crAfterStaleSession"]["containerCount"], 0)
        self.assertEqual(i["crFreshCount"], 1)
        self.assertIn("BOB_FRESH", i["crRenderedHtml"])
        self.assertNotIn("BOB_STALE", i["crRenderedHtml"])
        self.assertTrue(i["acceptDidNotReloadForBob"])

    def test_20_frontend_detail_cluster_campus_pulse_and_global_races(self):
        j = self.res["scenarioJ"]
        # Detail modal + close + isolated non-permissive fallback
        self.assertTrue(j["bobIssuedSecondRequest"])
        self.assertIsNone(j["afterAliceDetail"]["activeDetailId"])
        self.assertFalse(j["afterAliceDetail"]["cachedAlice"])
        self.assertEqual(j["afterAliceDetail"]["openedCount"], 0)
        self.assertEqual(j["afterBobDetail"]["caption"], "BOB_LEGIT_CAPTION")
        self.assertEqual(j["afterBobDetail"]["cachedCaption"], "BOB_LEGIT_CAPTION")
        self.assertTrue(j["detailClosedMidRejected"])
        self.assertTrue(j["isolatedFallbackRejected"])

        # Cluster modal across all 3 awaits + close + positive control
        self.assertTrue(j["cm1RejectedAll"])
        self.assertTrue(j["cm2StoppedBeforeThirdAwait"])
        self.assertTrue(j["cm3ThirdAwaitRejected"])
        self.assertTrue(j["cmCloseMidRejected"])
        self.assertEqual(j["cmBobOk"]["clusterId"], "cls_bob_ok")
        self.assertIn("bob_persp", j["cmBobOk"]["perspHtml"])

        # Campus page + context/return-context callbacks
        self.assertEqual(j["cpAfterStaleDetail"]["activeCommId"], "comm_beta")
        self.assertEqual(j["cpAfterStaleDetail"]["activeCommName"], "Beta Hub")
        self.assertEqual(j["cpAfterStaleDetail"]["headerTitle"], "Beta Hub")
        self.assertEqual(j["cpCallbackResult"]["status"], "Member")
        self.assertEqual(j["cpCallbackResult"]["contributed"], "7 moments")
        self.assertEqual(j["cpCallbackResult"]["headline"], "Beta calm headline")

        # Live pulse & global feed
        self.assertEqual(j["lpAfterLeaveLen"], 0)
        self.assertEqual(j["lpBobIds"], ["pulse_bob_ok"])
        self.assertEqual(j["gfRegionRaceIds"], ["asia_ok_1"])
        self.assertEqual(j["gfAfterTabLeaveIds"], ["asia_ok_1"])
        self.assertEqual(j["gfAfterSessionIds"], ["asia_ok_1"])

    def test_21_frontend_exact_community_match_pagination_and_around_you(self):
        k = self.res["scenarioK"]
        self.assertEqual(k["publicFeedRequestsFromSwitch"], 1)
        self.assertEqual(k["afterStaleCommA"]["activeCommId"], "comm_b")
        self.assertEqual(k["afterStaleCommA"]["activeCommName"], "Beta")
        self.assertEqual(k["afterStaleCommA"]["momentsCount"], 0)
        self.assertTrue(k["afterStaleCommA"]["stillLoadingB"])
        self.assertTrue(k["mismatchedDetailRejected"])
        self.assertEqual(k["loadMoreRequestsCount"], 1)
        self.assertEqual(k["afterSwitchToC"]["activeCommId"], "comm_c")
        self.assertTrue(k["afterSwitchToC"]["campusFeedLoadingStillTrueForC"])
        self.assertTrue(k["afterSwitchToC"]["aroundYouNotClobberedByB"])
        self.assertTrue(k["afterSwitchToC"]["momentsNotClobberedByB"])
        self.assertEqual(k["commCPositive"]["cardIds"], ["comm_c_post_1"])
        self.assertIn("Gamma Neighbor OK", k["commCPositive"]["aroundHtml"])
        self.assertEqual(k["moreAfterLeaveIds"], ["comm_c_post_1"])

    def test_22_frontend_strict_bucket_isolation_and_fail_closed_unknown_buckets(self):
        l = self.res["scenarioL"]
        self.assertTrue(l["unknownBucketInvalidFlag"])
        self.assertTrue(l["unknownBucketRejected"])
        self.assertTrue(l["unknownReloadBucketRejected"])
        self.assertFalse(l["spoofedCtxValid"])
        self.assertEqual(l["nextNeg"], -1)
        self.assertEqual(l["getNeg"], -1)
        self.assertTrue(l["scopedSurvivesTabSweep"])
        self.assertTrue(l["youCompletedAcrossTabSwitches"])
        self.assertTrue(l["tabSurvivesScopedOps"])
        self.assertTrue(l["bothInvalidatedOnSession"])

    def test_23_frontend_f1_boot_auth_watchdog_and_settlement(self):
        m = self.res["scenarioM"]
        # M1: No token + stale storage
        self.assertTrue(m["m1Boot"]["currentUserNull"])
        self.assertEqual(m["m1Boot"]["ownerKey"], "anon")
        self.assertTrue(m["m1Boot"]["attemptNull"])
        self.assertTrue(m["m1Boot"]["activeUidEmpty"])
        self.assertEqual(m["m1AuthMeCalls"], 0)
        self.assertEqual(m["m1PostIds"], ["public_ok_1"])

        # M2: Token + matching legacy kandid_user -> auth_pending dormant -> promotes on /api/auth/me 200
        self.assertEqual(m["m2BootOwner"], "auth_pending")
        self.assertEqual(m["m2PreActiveUid"], "")
        self.assertEqual(m["m2PreAuth"]["feedRequestsDuringPending"], 0)
        self.assertTrue(m["m2PreAuth"]["dormantCacheKept"])
        self.assertEqual(m["m2PreAuth"]["preAuthCardsLen"], 0)
        self.assertTrue(m["m2PreAuth"]["skeletonShown"])
        self.assertEqual(m["m2PostPromote"]["ownerKey"], "user:u_alice")
        self.assertEqual(m["m2PostPromote"]["epoch"], 0)
        self.assertEqual(m["m2PostPromote"]["postIds"], ["alice_cached_m2"])

        # M3: Mismatched Bob token + stale Alice cache -> evicts Alice cache, renders Bob
        self.assertTrue(m["m3AliceEvicted"])
        self.assertEqual(m["m3BobIds"], ["bob_live_m3"])

        # Watchdog Cases A-D
        wd_a = m["wdAOutcome"]
        self.assertTrue(wd_a["settled"])
        self.assertTrue(wd_a["currentCheckFalse"])
        self.assertEqual(wd_a["ownerKey"], "auth_pending")
        self.assertTrue(wd_a["currentUserNull"])
        self.assertTrue(wd_a["kandidUserNull"])
        self.assertTrue(wd_a["kandidUidNull"])
        self.assertTrue(wd_a["tokenPreserved"])
        self.assertTrue(wd_a["youDomEmpty"])

        wd_b = m["wdBOutcome"]
        self.assertTrue(wd_b["attemptId2"])
        self.assertTrue(wd_b["aliceStaysUser"])
        self.assertTrue(wd_b["ownerAlice"])
        self.assertTrue(wd_b["tokenKept"])

        wd_c = m["wdCOutcome"]
        self.assertTrue(wd_c["aliceOnly"])
        self.assertTrue(wd_c["ownerAlice"])
        self.assertTrue(wd_c["storedUidAlice"])

        self.assertTrue(all(m["wdD1Outcome"].values()), m["wdD1Outcome"])
        self.assertTrue(all(m["wdD2Outcome"].values()), m["wdD2Outcome"])

        # Settlement matrix: transient timeout, retry, /api/me 401/500, UID conflict, token swap, undefined, Listener order
        self.assertTrue(all(m["timeoutUnresolved"].values()), m["timeoutUnresolved"])
        self.assertTrue(m["retryAfterTimeout"]["attempt2Ok"])
        self.assertEqual(m["retryAfterTimeout"]["feedIds"], ["alice_retry_feed_1"])
        self.assertTrue(m["retryAfterTimeout"]["notifAndChatDispatched"])
        self.assertTrue(m["retryAfterTimeout"]["youScreenRetried"])
        self.assertTrue(all(m["subTabBeforeAuth"].values()), m["subTabBeforeAuth"])
        self.assertTrue(all(m["retryNearbyOutcome"].values()), m["retryNearbyOutcome"])
        self.assertTrue(all(m["searchThenFeedOutcome"].values()), m["searchThenFeedOutcome"])
        self.assertTrue(all(m["me401Outcome"].values()), m["me401Outcome"])
        self.assertTrue(all(m["me500Outcome"].values()), m["me500Outcome"])
        self.assertTrue(m["uidConflictRejected"])
        self.assertTrue(m["tokenSwapRejected"])
        self.assertTrue(m["undefinedOwnerReset"])
        self.assertTrue(m["l12Done"])
        self.assertTrue(all(m["l12CallsAfterAuthMe"].values()), m["l12CallsAfterAuthMe"])
        self.assertTrue(m["l12YouOk"])
        self.assertTrue(m["l21SingleAuthMe"])
        self.assertTrue(m["l21SingleNotifChat"])
        self.assertTrue(m["l401BlockedNotifChat"])
        self.assertTrue(all(m["anonLoginOutcome"].values()), m["anonLoginOutcome"])

    def test_24_frontend_f2_community_background_visible_and_mutations(self):
        n = self.res["scenarioN"]
        self.assertTrue(n["orderABgSkipped"])
        self.assertEqual(n["orderAIds"], ["vis_a1"])
        self.assertTrue(n["orderBBgSkipped"])
        self.assertTrue(n["completedSnapshotIntact"])
        self.assertEqual(n["dockScenarioA"]["ids"], ["m1", "m2"])
        self.assertEqual(n["dockScenarioA"]["cursor"], "cur_3")
        self.assertFalse(n["dockScenarioA"]["btnDisabled"])

        sb = n["dockScenarioB"]
        self.assertTrue(sb["bgOk"])
        self.assertEqual(sb["domBeforeBgSettle"], ["m1", "m2"])
        self.assertEqual(sb["domAfterBgSettleStillOld"], ["m1", "m2"])
        self.assertTrue(sb["noExtraFetchOnReturn"])
        self.assertEqual(sb["domAfterScenarioBReturn"], ["m_f1"])
        self.assertEqual(sb["domAfterBPage2"], ["m_f1", "m_f2"])
        self.assertEqual(sb["seqIdsAfterToggle"], ["m_f1", "m_f2"])

        self.assertTrue(n["failedBgNoWipe"])
        self.assertTrue(n["pubBgNeedsSync"])
        self.assertEqual(n["perspDelVisibleIds"], ["after_persp_del"])
        self.assertTrue(n["deleteAfterLogoutNoReload"])

    def test_25_frontend_f3_pagination_controls_and_dock_recovery(self):
        o = self.res["scenarioO"]
        self.assertTrue(o["btnLockedDuringM1"])
        self.assertTrue(o["dockReturnRecoverable"])
        self.assertTrue(o["afterM1SettledM2StillLocked"])
        self.assertEqual(o["afterM2Normalized"]["ids"], ["a_m1", "a_m2_ok"])
        self.assertTrue(o["afterM2Normalized"]["hasMoreNormalized"])
        self.assertTrue(o["afterM2Normalized"]["paginationHidden"])
        self.assertTrue(o["afterM2Normalized"]["btnRestored"])
        self.assertTrue(o["betaLockedAfterStaleAlphaFinally"])
        self.assertTrue(o["emptyCursorHiddenEvenAfterToggle"])
        self.assertTrue(o["recoveredAfterReject"])
        self.assertEqual(o["o3RetryIds"], ["o3_1", "o3_2"])


class FeedCommunitySeparationPostgresTest(unittest.TestCase):
    """Real isolated local PostgreSQL verification for feed separation & capture validation."""

    _tmp_base = None
    _pgdata = None
    _sock_dir = None
    _log_file = None
    _pg_ctl = None
    _pgserver_handle = None
    _dsn = None
    _orig_state = None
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
                and os.path.basename(base).startswith("kandid_feed_sep_pg_")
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
        cls.addClassCleanup(cls._stop_and_cleanup)

        cls._tmp_base = tempfile.mkdtemp(prefix="kandid_feed_sep_pg_")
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
        else:
            try:
                import pgserver
                cls._pgdata = os.path.join(cls._tmp_base, "pgserver_data")
                cls._pgserver_handle = pgserver.get_server(cls._pgdata, cleanup_mode="delete")
                info = cls._pgserver_handle.get_postmaster_info()
                cls._dsn = f"postgresql://postgres:@/postgres?host={info.socket_dir}&port={info.port}"
            except Exception as exc:
                raise unittest.SkipTest(f"Local PostgreSQL binaries and pgserver unavailable: {exc}")

        cls._reset_pg_pool()
        server.DATABASE_URL = cls._dsn
        server.ENVIRONMENT = "production"
        server.SESSION_SECRET = server.SESSION_SECRET or "feed-community-sep-pg-secret-0123456789abcdef01"
        server.init_db()

        future = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
        conn = server.get_db()
        try:
            for uid, tok, handle in ((UID_VIEWER, TOKEN_VIEWER, "sep_viewer"), (UID_AUTHOR, TOKEN_AUTHOR, "sep_author")):
                conn.execute(
                    "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, email_verified, is_onboarded, account_status) "
                    "VALUES (?, ?, ?, ?, 'h', 's', 'North City University', 'student', 1, 1, 'active')",
                    (uid, f"{uid}@example.test", handle, handle),
                )
                conn.execute(
                    "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
                    ("sess_pg_" + uid, uid, tok, future),
                )
            conn.execute(
                "INSERT INTO communities (id, name, type, city, description, creator_id, creator_handle, visibility, members_count, moderation_status) "
                "VALUES (?, 'Public Builders Hub', 'Interest', 'Bengaluru', 'Public community', ?, 'sep_author', 'public', 2, 'active')",
                (COMM_PUBLIC, UID_AUTHOR),
            )
            conn.execute(
                "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, ?, 'owner', 'active')",
                (COMM_PUBLIC, UID_AUTHOR),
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
        server.rate_limiter.buckets.clear()
        server.DATABASE_URL = self._dsn
        server.ENVIRONMENT = "production"
        conn = server.get_db()
        try:
            conn.execute("DELETE FROM moment_cluster_members")
            conn.execute("DELETE FROM moment_clusters")
            conn.execute("DELETE FROM posts")
            conn.commit()
        finally:
            conn.close()

    def _nearby(self, token=None, body=None, cursor="", limit=None):
        payload = _nearby_body(cursor, limit) if body is None else body
        return self._request(NEARBY_ENDPOINT, method="POST", token=token, body=payload)

    def _request(self, path, method="GET", token=None, body=None):
        data_bytes = None
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            data_bytes = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=data_bytes,
            headers=headers,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            try:
                raw = err.read().decode("utf-8")
                code = err.code
            finally:
                err.close()
            try:
                return code, json.loads(raw)
            except Exception:
                return code, {"raw": raw}

    def test_01_postgres_feed_separation_and_drop_id_validation(self):
        conn = server.get_db()
        try:
            rows = [
                ("pg_p_personal", UID_AUTHOR, "North City Community", "foryou", "", "", "", "", 28.6139, 77.2090, "2026-06-01T12:00:01Z"),
                ("pg_p_nearby", UID_AUTHOR, "Supaul", "nearby", "", "", "", "", NEARBY_LAT, NEARBY_LON, "2026-06-01T12:00:02Z"),
                ("pg_p_pers_cls", UID_AUTHOR, "Bengaluru", "foryou", "", "", "", "cls_pg_pers_ok", None, None, "2026-06-01T12:00:03Z"),
                ("pg_c_primary", UID_AUTHOR, "Bengaluru", "community", COMM_PUBLIC, "", "", "", NEARBY_LAT, NEARBY_LON, "2026-06-01T12:00:04Z"),
                ("pg_c_context", UID_AUTHOR, "Bengaluru", "nearby", "", COMM_PUBLIC, "", "", NEARBY_LAT, NEARBY_LON, "2026-06-01T12:00:04.5Z"),
                ("pg_c_drop", UID_AUTHOR, "Bengaluru", "nearby", "", "", "drop_pg_1", "", NEARBY_LAT, NEARBY_LON, "2026-06-01T12:00:05Z"),
                ("pg_c_circle", UID_AUTHOR, "Bengaluru", " Community ", "", "", "", "", NEARBY_LAT, NEARBY_LON, "2026-06-01T12:00:06Z"),
                ("pg_c_cls", UID_AUTHOR, "Bengaluru", "nearby", "", "", "", "cls_pg_comm", NEARBY_LAT, NEARBY_LON, "2026-06-01T12:00:07Z"),
                ("pg_c_persp", UID_AUTHOR, "Bengaluru", "foryou", "", "", "", "cls_pg_pers_ok", NEARBY_LAT, NEARBY_LON, "2026-06-01T12:00:08Z"),
            ]
            for pid, uid, campus, circle, pc, cc, did, clsid, lat, lon, ts in rows:
                conn.execute(
                    "INSERT INTO posts (id, user_id, author_name, author_handle, campus, main_img, pip_img, caption, circle, location_city, location_lat, location_lon, is_private, primary_community_id, context_community_id, drop_id, cluster_id, moderation_status, created_at) "
                    "VALUES (?, ?, 'Author', 'sep_author', ?, '/uploads/m.png', '/uploads/p.png', ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 'active', ?)",
                    (pid, uid, campus, pid, circle, campus, lat, lon, pc, cc, did, clsid, ts),
                )
            conn.execute(
                "INSERT INTO moment_clusters (id, cluster_type, originating_context, originator_moment_id, originator_user_id, community_id, drop_id, visibility, status, created_at, updated_at) "
                "VALUES ('cls_pg_comm', 'community', 'Hub', 'pg_c_primary', ?, ?, '', 'public', 'active', '2026-06-01T12:00:00Z', '2026-06-01T12:00:00Z')",
                (UID_AUTHOR, COMM_PUBLIC),
            )
            conn.execute(
                "INSERT INTO moment_clusters (id, cluster_type, originating_context, originator_moment_id, originator_user_id, community_id, drop_id, visibility, status, created_at, updated_at) "
                "VALUES ('cls_pg_pers_ok', 'context', 'Park Walk', 'pg_p_pers_cls', ?, '', '', 'public', 'active', '2026-06-01T12:00:00Z', '2026-06-01T12:00:00Z')",
                (UID_AUTHOR,),
            )
            conn.execute(
                "INSERT INTO moment_cluster_members (id, cluster_id, user_id, moment_id, participation_type, joined_at) "
                "VALUES ('clsm_pg_1', 'cls_pg_pers_ok', ?, 'pg_c_persp', 'perspective', '2026-06-01T12:00:08Z')",
                (UID_AUTHOR,),
            )
            conn.commit()
        finally:
            conn.close()

        st_all, res_all = self._request("/api/feed?circle=all", token=TOKEN_VIEWER)
        self.assertEqual(st_all, 200, res_all)
        self.assertEqual({m["id"] for m in res_all["feed"]}, {"pg_p_personal", "pg_p_nearby", "pg_p_pers_cls"})

        st_near, res_near = self._nearby(token=TOKEN_VIEWER)
        self.assertEqual(st_near, 200, res_near)
        self.assertEqual({m["id"] for m in res_near["feed"]}, {"pg_p_nearby"})
        self.assertEqual(res_near["nearby_scope"], "radius")

        st_pub, res_pub = self._request("/api/community/public-feed?view=moments", token=TOKEN_VIEWER)
        self.assertEqual(st_pub, 200, res_pub)
        self.assertIn("pg_c_primary", {m["id"] for m in res_pub["moments"]})

        # Fix C on PostgreSQL: non-string drop_id rejected with 400, valid string works cleanly
        with patch("server.save_base64_image", return_value="/uploads/pg_ok.png"):
            st_bad, body_bad = self._request(
                "/api/moments/capture",
                method="POST",
                token=TOKEN_AUTHOR,
                body={"mainImg": "data:image/png;base64,A", "pipImg": "data:image/png;base64,B", "drop_id": []},
            )
            self.assertEqual(st_bad, 400, body_bad)
            self.assertEqual(body_bad.get("code"), "INVALID_DROP_ID")

            st_ok, body_ok = self._request(
                "/api/moments/capture",
                method="POST",
                token=TOKEN_AUTHOR,
                body={"mainImg": "data:image/png;base64,A", "pipImg": "data:image/png;base64,B", "circle": "nearby", "dropId": "  drop_pg_live "},
            )
            self.assertEqual(st_ok, 201, body_ok)
            self.assertEqual(body_ok["post"]["circle"], "community")
            self.assertEqual(body_ok["post"]["drop_id"], "drop_pg_live")

            st_comm, body_comm = self._request(
                "/api/moments/capture",
                method="POST",
                token=TOKEN_AUTHOR,
                body={"mainImg": "data:image/png;base64,A", "pipImg": "data:image/png;base64,B", "circle": "foryou", "primary_community_id": COMM_PUBLIC},
            )
            self.assertEqual(st_comm, 201, body_comm)
            self.assertEqual(body_comm["post"]["circle"], "community")

        st_pub2, res_pub2 = self._request("/api/community/public-feed?view=moments", token=TOKEN_VIEWER)
        self.assertEqual(st_pub2, 200, res_pub2)
        self.assertIn(body_comm["post"]["id"], {m["id"] for m in res_pub2["moments"]})


if __name__ == "__main__":
    unittest.main(verbosity=2)
