#!/usr/bin/env python3
"""
Strict Feed / Nearby vs. Community Separation Regression Suite.

Tests both the authoritative SQL filtering + capture normalization in server.py
and the real frontend rendering/cache/pagination code in app_core.js (via Node VM).

Uses only isolated temporary SQLite databases and mocked media/network
boundaries; never connects to production databases, never touches data/kandid.db,
and never calls Cloudinary.
"""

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
):
    if created_at is None:
        created_at = _ts(0)
    conn.execute(
        """
        INSERT OR REPLACE INTO posts (
            id, user_id, author_name, author_handle, avatar_letter, avatar_url,
            campus, main_img, pip_img, caption, circle, region, location_city,
            location_coords, is_private, moderation_status,
            primary_community_id, context_community_id, drop_id, cluster_id, created_at
        ) VALUES (
            ?, ?, ?, ?, 'S', '', ?, 'https://example.test/main.jpg',
            'https://example.test/pip.jpg', ?, ?, 'all', ?, '', ?, ?, ?, ?, ?, ?, ?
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
        for path in ("/api/feed?circle=all", "/api/feed?circle=nearby"):
            s, r = self._request(path, token=TOKEN_VIEWER)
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

        for path in ("/api/feed?circle=all", "/api/feed?circle=nearby"):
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

        s_near, r_near = self._request("/api/feed?circle=nearby", token=TOKEN_VIEWER)
        self.assertEqual(s_near, 200)
        near_ids = [m["id"] for m in r_near["feed"]]
        self.assertEqual(near_ids, ["p_near_ok_2", "p_near_ok_1"])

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

        for path in ("/api/feed?circle=all", "/api/feed?circle=nearby"):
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

        seen_near, pages_near = self._walk_feed("/api/feed?circle=nearby&limit=2")
        self.assertEqual(seen_near, expected_near)
        self.assertEqual(len(seen_near), len(set(seen_near)))
        for page in pages_near[:-1]:
            self.assertEqual(len(page["feed"]), 2)

        # Legacy ISO timestamp cursor walk also remains isolated
        s_leg, r_leg = self._request(
            "/api/feed?circle=nearby&limit=3&cursor=" + urllib.parse.quote(_ts(55)),
            token=TOKEN_VIEWER,
        )
        self.assertEqual(s_leg, 200)
        self.assertEqual([m["id"] for m in r_leg["feed"]], ["p_pag_ok_05", "p_pag_ok_04", "p_pag_ok_03"])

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
        for path in ("/api/feed?circle=all", "/api/feed?circle=nearby"):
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
        s_after, r_after = self._request("/api/feed?circle=nearby", token=TOKEN_VIEWER)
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
            dict(base_media, circle="nearby", caption="Whitespace nearby drop", dropId="   "),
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

        st_near, d_near = self._request("/api/feed?circle=nearby", token=TOKEN_VIEWER)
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
const LOAD_FEED = sliceBetween('async function loadFeedMoments(circle, isRefresh) {', 'function formatPostTime(createdStr) {');
const RENDER = sliceBetween('function renderFeedCards(moments, container, options) {', 'function attachCardInteractions(card, momentData) {');
const SETUP_SCROLL = sliceBetween('function setupFeedInfiniteScroll(container, circle) {', 'async function loadMoreFeedMoments(circle) {');
const LOAD_MORE = sliceBetween('async function loadMoreFeedMoments(circle) {', 'function attachCardInteractions(card, momentData) {');
const SELECT_SUB_TAB = sliceBetween('function selectSubTab(circleName) {', 'async function loadNearbyScreen() {');
const LOAD_NEARBY_FIRST = sliceBetween('async function loadNearbyScreen() {', 'function requestLocation() {');
const LOAD_NEARBY = sliceBetween('// NEARBY SCREEN ENGINE', 'window.loadNearbyScreen = loadNearbyScreen;');
const LIVE_PULSE = sliceBetween('async function openLivePulse(communityName) {', 'window.openLivePulse = openLivePulse;');
const RENDER_COMM = sliceBetween('function renderCommunityCards(moments, container, mode) {', 'window.renderCommunityCards = renderCommunityCards;');
const OPEN_CLUSTER_MODAL = sliceBetween('async function openMomentClusterModal(clusterId, momentId) {', 'window.openMomentClusterModal = openMomentClusterModal;');
const SWITCH_ACCOUNT = sliceBetween('async function switchUserAccount(handle) {', 'window.switchUserAccount = switchUserAccount;');
const HANDLE_GOOGLE = sliceBetween('window.handleGoogleCredentialResponse = async function(response) {', 'function populateOnboardingIdentityFields(');
const SUBMIT_ONBOARDING = sliceBetween('window.submitFinalOnboarding = async function() {', 'window.copyInviteLink = function() {');
const CHECK_ONBOARDING = sliceBetween('async function checkOnboarding() {', 'window.submitUserLogin = async function() {');
const SUBMIT_LOGIN = sliceBetween('window.submitUserLogin = async function() {', 'window.openResetPasswordModal = function() {');
const SUBMIT_RESET = sliceBetween('window.submitResetPassword = async function() {', '// =====================================================================\n// EXCLUSIVE FOUNDER WELCOME MODAL');
const LOGOUT = sliceBetween('function logoutUser() {', 'window.logoutUser = logoutUser;');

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
    classList: {
      _s: new Set(),
      add(c) { this._s.add(c); },
      remove(c) { this._s.delete(c); },
      contains(c) { return this._s.has(c); }
    },
    addEventListener() {},
    removeEventListener() {},
    setAttribute() {},
    getAttribute() { return null; },
    removeAttribute() {},
    closest() { return null; },
    appendChild(child) {
      child.parentNode = el;
      el.children.push(child);
      return child;
    },
    querySelector(sel) {
      if (sel === '#feedScrollSentinel') {
        return el.children.find(c => c.id === 'feedScrollSentinel') || null;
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
  const calls = [];
  let apiHandler = async (url) => ({ success: true, feed: [] });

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

  const state = {
    activeCircle: initialCircle || 'foryou',
    activeScreen: 'feed',
    activeCommunity: '',
    currentUser: { id: 'u_viewer_1', campus: 'North City Community' },
    attendedMoments: new Set(),
    momentCache: {}
  };

  const env = {
    window: { KandidObservability: null, location: { reload() {} } },
    document: doc,
    state: state,
    localStorage: storage,
    calls: calls,
    setApi: (fn) => { apiHandler = fn; },
    apiRequest: async function(url, opts) {
      calls.push(url);
      return apiHandler(url, opts);
    },
    getStoredAuthToken: () => (state.token || storage.getItem('kandid_token') || storage.getItem('kindid_jwt_token') || storage.getItem('kandid_jwt_token') || ''),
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
    switchScreen: () => {},
    loadCampusScreen: async () => {},
    loadYouScreen: async () => {},
    loadGlobalScreen: async () => {},
    loadCommunityScreen: async () => {},
    loadNotifications: async () => {},
    loadChatConversations: async () => {},
    closeYouSettings: () => {},
    closeGoogleAuthModal: () => {},
    closeResetPasswordModal: () => {},
    showToast: () => {},
    clearChatCachesForUser: () => {},
    IntersectionObserver: function() { return { observe() {}, disconnect() {} }; }
  };

  const factory = new Function(
    'env',
    [
      'var window = env.window;',
      'var document = env.document;',
      'var state = env.state;',
      'var localStorage = env.localStorage;',
      'var apiRequest = env.apiRequest;',
      'var getStoredAuthToken = env.getStoredAuthToken;',
      'var kandidCloudinaryFeedUrl = env.kandidCloudinaryFeedUrl;',
      'var KANDID_FEED_MAIN_MAX_WIDTH = env.KANDID_FEED_MAIN_MAX_WIDTH;',
      'var KANDID_FEED_PIP_MAX_WIDTH = env.KANDID_FEED_PIP_MAX_WIDTH;',
      'var escapeHtml = env.escapeHtml;',
      'var jsAttr = env.jsAttr;',
      'var formatTimeAgoClean = env.formatTimeAgoClean;',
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
      'var setTimeout = function() { return 1; };',
      'var clearTimeout = function() {};',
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
      'return { window: window, state: state, doc: document, storage: localStorage, calls: env.calls, setApi: env.setApi, switchScreenView: switchScreenView, selectSubTab: selectSubTab, loadFeedMoments: loadFeedMoments, loadMoreFeedMoments: loadMoreFeedMoments, loadNearbyScreen: loadNearbyScreen, openLivePulse: openLivePulse, renderCommunityCards: renderCommunityCards, openMomentClusterModal: openMomentClusterModal, switchUserAccount: switchUserAccount, checkOnboarding: checkOnboarding, renderFeedCards: renderFeedCards, logoutUser: logoutUser, _feedEnsureState: _feedEnsureState, _isCommunityClusterMeta: _isCommunityClusterMeta, _buildClusterLookup: _buildClusterLookup, _isCommunityAssociatedPost: _isCommunityAssociatedPost, _filterNonCommunityFeedPosts: _filterNonCommunityFeedPosts, _feedCacheOwnerId: _feedCacheOwnerId, _clearFeedLocalCaches: _clearFeedLocalCaches, _invalidateFeedSessionRequests: _invalidateFeedSessionRequests };'
    ].join('\n')
  );

  return factory(env);
}

(async () => {
  const out = {};

  // Scenario A: Personal post label sanitization & non-clickable header (Test 10)
  {
    const s = makeSandbox('foryou');
    const c = s.doc.getElementById('feedStreamContainer');
    s.renderFeedCards([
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
    ], c, { append: false, circle: 'foryou' });

    out.scenarioA = {
      ids: c.children.map(n => n.dataset && n.dataset.postId).filter(Boolean),
      htmls: c.children.map(n => n.innerHTML)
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

    // H2: NEARBY active loadNearbyScreen — Alice in flight -> logoutUser() -> switch to Bob -> Alice resolves late
    const h2 = makeDeferredEnv('nearby', 'u_alice', 'tok_alice');
    const pAliceNb = h2.s.loadNearbyScreen();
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
    const flushMicrotasks = () => new Promise(resolve => setImmediate(resolve));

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

  process.stdout.write(JSON.stringify(out));
})().catch(function(err) {
  console.error(err && err.stack ? err.stack : err);
  process.exit(1);
});
"""


class FeedCommunitySeparationFrontendTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        proc = subprocess.run(
            ["node", "-e", FRONTEND_NODE_SCRIPT],
            cwd=PROJECT_DIR,
            capture_output=True,
            text=True,
            timeout=60,
        )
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
        self.assertIn("AROUND YOU", a["htmls"][0])
        self.assertIn("INDIRANAGAR, BENGALURU", a["htmls"][1])
        self.assertIn("NORTH CITY UNIVERSITY", a["htmls"][2])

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


class FeedCommunitySeparationPostgresTest(unittest.TestCase):
    """Real isolated local PostgreSQL verification for feed separation & capture validation."""

    _tmp_base = None
    _pgdata = None
    _sock_dir = None
    _log_file = None
    _pg_ctl = None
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
        for prefix in ("/opt/homebrew/opt/postgresql@16/bin", "/usr/local/opt/postgresql@16/bin", "/opt/homebrew/bin"):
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

        initdb_bin, pg_ctl_bin = cls._resolve_pg_binaries()
        if not initdb_bin or not pg_ctl_bin:
            raise unittest.SkipTest("Local PostgreSQL binaries (initdb/pg_ctl) unavailable")

        cls._orig_state = (
            server.DATABASE_URL,
            server.ENVIRONMENT,
            server.SESSION_SECRET,
            server.DB_FILE,
        )
        cls.addClassCleanup(cls._stop_and_cleanup)

        cls._pg_ctl = pg_ctl_bin
        cls._tmp_base = tempfile.mkdtemp(prefix="kandid_feed_sep_pg_")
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
                ("pg_p_personal", UID_AUTHOR, "North City Community", "foryou", "", "", "", "", "2026-06-01T12:00:01Z"),
                ("pg_p_nearby", UID_AUTHOR, "Supaul", "nearby", "", "", "", "", "2026-06-01T12:00:02Z"),
                ("pg_p_pers_cls", UID_AUTHOR, "Bengaluru", "foryou", "", "", "", "cls_pg_pers_ok", "2026-06-01T12:00:03Z"),
                ("pg_c_primary", UID_AUTHOR, "Bengaluru", "community", COMM_PUBLIC, "", "", "", "2026-06-01T12:00:04Z"),
                ("pg_c_drop", UID_AUTHOR, "Bengaluru", "nearby", "", "", "drop_pg_1", "", "2026-06-01T12:00:05Z"),
                ("pg_c_circle", UID_AUTHOR, "Bengaluru", " Community ", "", "", "", "", "2026-06-01T12:00:06Z"),
                ("pg_c_cls", UID_AUTHOR, "Bengaluru", "nearby", "", "", "", "cls_pg_comm", "2026-06-01T12:00:07Z"),
                ("pg_c_persp", UID_AUTHOR, "Bengaluru", "foryou", "", "", "", "cls_pg_pers_ok", "2026-06-01T12:00:08Z"),
            ]
            for pid, uid, campus, circle, pc, cc, did, clsid, ts in rows:
                conn.execute(
                    "INSERT INTO posts (id, user_id, author_name, author_handle, campus, main_img, pip_img, caption, circle, location_city, is_private, primary_community_id, context_community_id, drop_id, cluster_id, moderation_status, created_at) "
                    "VALUES (?, ?, 'Author', 'sep_author', ?, '/uploads/m.png', '/uploads/p.png', ?, ?, ?, 0, ?, ?, ?, ?, 'active', ?)",
                    (pid, uid, campus, pid, circle, campus, pc, cc, did, clsid, ts),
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

        st_near, res_near = self._request("/api/feed?circle=nearby", token=TOKEN_VIEWER)
        self.assertEqual(st_near, 200, res_near)
        self.assertEqual({m["id"] for m in res_near["feed"]}, {"pg_p_nearby"})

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
