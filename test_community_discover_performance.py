#!/usr/bin/env python3
"""Focused regression & query-count tests for GET /api/community/discover N+1 optimization.

Verifies:
1. Exact semantic equivalence between the grouped aggregation query and the
   legacy per-community COUNT(*) queries across:
   - posts matching only `campus`
   - posts matching only `circle`
   - posts matching both `campus` and `circle` with the same community name (counted once)
   - posts matching two different communities via `campus` and `circle`
   - NULL and empty `campus`/`circle` values
   - private posts (`is_private = 1` and `is_private IS NULL`) excluded
   - moderated posts (`hidden`, `removed`, `suspended`) excluded
   - recent (< 7 days), older (>= 7 days), and NULL `created_at` posts
   - exact `recent_moments_count`, `activity_state` (`ACTIVE`/`QUIET`/`DORMANT`),
     and `context_score` parity
2. Bounded constant query count across 5, 20, and 50 communities (and >400 fallback),
   plus 0 `posts` queries when no eligible communities match filters.
"""

import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

import server


class CommunityDiscoverPerformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_discover_n1_")
        cls._orig_db = server.DB_FILE
        cls._orig_pg = server.DATABASE_URL
        cls._orig_env = server.ENVIRONMENT

        cls._db_path = os.path.join(cls._tmpdir, "discover.db")
        server.DATABASE_URL = ""
        server.DB_FILE = cls._db_path
        server.ENVIRONMENT = "development"
        server.init_db()

        cls.httpd = server.KandidThreadingServer(("127.0.0.1", 0), server.KandidHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        finally:
            server.DB_FILE = cls._orig_db
            server.DATABASE_URL = cls._orig_pg
            server.ENVIRONMENT = cls._orig_env
            shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def setUp(self):
        conn = sqlite3.connect(self._db_path)
        for tbl in (
            "posts",
            "communities",
            "community_members",
            "community_suspensions",
            "community_mutes",
            "blocks",
            "sessions",
            "users",
        ):
            conn.execute(f"DELETE FROM {tbl}")
        conn.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, location_city, role, is_onboarded) "
            "VALUES ('u_viewer', 'viewer@kindid.in', 'viewer', 'Viewer', 'h', 's', 'Campus Match Club', 'Delhi', 'student', 1)"
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, expires_at) "
            "VALUES ('sess_viewer', 'u_viewer', 'tok_viewer', '2099-01-01T00:00:00')"
        )
        conn.commit()
        conn.close()

    def _req(self, path, token="tok_viewer"):
        headers = {"Connection": "close"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.base + path, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def _trace_discover(self, path="/api/community/discover?limit=50", token="tok_viewer"):
        recorded = []
        orig_get_db = server.get_db

        class _TracingConn:
            def __init__(self, real):
                self._real = real
                real.set_trace_callback(lambda sql: recorded.append(" ".join(sql.split())))

            def __getattr__(self, item):
                return getattr(self._real, item)

            def close(self):
                self._real.close()

        server.get_db = lambda: _TracingConn(orig_get_db())
        try:
            t0 = time.perf_counter()
            status, payload = self._req(path, token=token)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return status, payload, recorded, elapsed_ms
        finally:
            server.get_db = orig_get_db

    @staticmethod
    def _legacy_counts_for(conn, community_name, seven_days_ago_iso):
        recent = conn.execute(
            """
            SELECT COUNT(*) FROM posts
            WHERE (campus = ? OR circle = ?)
              AND is_private = 0
              AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
              AND created_at >= ?
            """,
            (community_name, community_name, seven_days_ago_iso),
        ).fetchone()[0]
        total = conn.execute(
            """
            SELECT COUNT(*) FROM posts
            WHERE (campus = ? OR circle = ?)
              AND is_private = 0
              AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
            """,
            (community_name, community_name),
        ).fetchone()[0]
        return recent, total

    def test_01_post_counting_semantics_and_activity_parity(self):
        now = datetime.now()
        recent_ts = (now - timedelta(days=1)).isoformat()
        edge_recent_ts = (now - timedelta(days=6, hours=23)).isoformat()
        old_ts = (now - timedelta(days=10)).isoformat()

        conn = sqlite3.connect(self._db_path)
        communities = [
            # id, name, type, city
            ("c_both", "Dual Match Club", "Interest", "Mumbai"),
            ("c_camp", "Campus Only Club", "Interest", "Mumbai"),
            ("c_circ", "Circle Only Club", "Interest", "Mumbai"),
            ("c_quiet", "Quiet Archive Club", "Interest", "Mumbai"),
            ("c_null_ts", "Null Date Archive Club", "Interest", "Mumbai"),
            ("c_dormant", "Dormant Empty Club", "Interest", "Mumbai"),
            ("c_ctx", "Campus Match Club", "Campus", "Delhi"),
            ("c_excl", "Excluded Noise Club", "Interest", "Mumbai"),
        ]
        for idx, (cid, cname, ctype, city) in enumerate(communities):
            conn.execute(
                "INSERT INTO communities (id, name, type, description, city, creator_id, visibility, status, moderation_status, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'u_other', 'public', 'active', 'active', ?)",
                (cid, cname, ctype, f"Desc {cname}", city, (now - timedelta(minutes=idx)).isoformat()),
            )

        posts = [
            # 1. Recent post matching ONLY campus -> Campus Only Club (+1 recent, +1 total)
            ("p_camp_only", "Campus Only Club", "global", 0, "active", recent_ts),
            # 2. Recent post matching ONLY circle -> Circle Only Club (+1 recent, +1 total)
            ("p_circ_only", "Unrelated Campus", "Circle Only Club", 0, "active", edge_recent_ts),
            # 3. Recent post matching BOTH campus and circle with SAME community name -> Dual Match Club (+1 ONCE, not +2)
            ("p_dual_same", "Dual Match Club", "Dual Match Club", 0, "active", recent_ts),
            # 4. Recent post matching two DIFFERENT communities -> +1 Campus Only Club AND +1 Circle Only Club
            ("p_cross", "Campus Only Club", "Circle Only Club", 0, "active", recent_ts),
            # 5. Older (>=7d) post -> Quiet Archive Club (+0 recent, +1 total -> QUIET, score=5)
            ("p_old", "Quiet Archive Club", "", 0, "active", old_ts),
            # 6. NULL created_at post -> Null Date Archive Club (+0 recent, +1 total -> QUIET, score=5)
            ("p_null_dt", "Null Date Archive Club", None, 0, "active", None),
            # 7. Private and moderated posts on Excluded Noise Club and Dual Match Club -> MUST be excluded
            ("p_priv_1", "Excluded Noise Club", "Excluded Noise Club", 1, "active", recent_ts),
            ("p_priv_null", "Excluded Noise Club", None, None, "active", recent_ts),
            ("p_hidden", "Excluded Noise Club", "global", 0, "hidden", recent_ts),
            ("p_removed", "Dual Match Club", "Dual Match Club", 0, "removed", recent_ts),
            ("p_susp", "Dual Match Club", "Dual Match Club", 0, "suspended", recent_ts),
            # 8. Empty & NULL campus/circle noise -> must not affect any club
            ("p_empty", "", "", 0, "active", recent_ts),
            ("p_null", None, None, 0, "active", recent_ts),
            # 9. Case mismatch test: SQL '=' is case-sensitive -> must NOT match "Dual Match Club"
            ("p_case", "dual match club", "dual match club", 0, "active", recent_ts),
        ]
        for pid, camp, circ, priv, mod, cts in posts:
            conn.execute(
                "INSERT INTO posts (id, user_id, author_name, author_handle, campus, main_img, pip_img, circle, is_private, moderation_status, created_at) "
                "VALUES (?, 'u_other', 'Other', 'other', ?, 'a.jpg', 'b.jpg', ?, ?, ?, ?)",
                (pid, camp, circ, priv, mod, cts),
            )
        conn.commit()

        threshold = (now - timedelta(days=7)).isoformat()
        legacy = {
            cname: self._legacy_counts_for(conn, cname, threshold)
            for _, cname, _, _ in communities
        }
        conn.close()

        expected_counts = {
            "Dual Match Club": (1, 1),          # counted ONCE despite matching campus & circle; moderated rows excluded; lowercase ignored
            "Campus Only Club": (2, 2),         # p_camp_only + p_cross
            "Circle Only Club": (2, 2),         # p_circ_only + p_cross
            "Quiet Archive Club": (0, 1),       # old post only -> QUIET
            "Null Date Archive Club": (0, 1),   # NULL created_at -> QUIET
            "Dormant Empty Club": (0, 0),       # no posts -> DORMANT
            "Campus Match Club": (0, 0),        # viewer campus+city match, 0 posts
            "Excluded Noise Club": (0, 0),      # only private/NULL-private/hidden posts -> DORMANT
        }
        self.assertEqual(legacy, expected_counts)

        status, body = self._req("/api/community/discover?limit=50")
        self.assertEqual(status, 200)
        by_id = {c["id"]: c for c in body["all"]}
        self.assertEqual(set(by_id.keys()), {c[0] for c in communities})

        # Verify exact recent_moments_count, activity_state, and context_score ordering
        expected_states = {
            "c_both": (1, "ACTIVE"),
            "c_camp": (2, "ACTIVE"),
            "c_circ": (2, "ACTIVE"),
            "c_quiet": (0, "QUIET"),
            "c_null_ts": (0, "QUIET"),
            "c_dormant": (0, "DORMANT"),
            "c_ctx": (0, "DORMANT"),
            "c_excl": (0, "DORMANT"),
        }
        for cid, (exp_recent, exp_state) in expected_states.items():
            self.assertEqual(by_id[cid]["recent_moments_count"], exp_recent, cid)
            self.assertEqual(by_id[cid]["activity_state"], exp_state, cid)

        # Verify context_score ordering in `for_you` reflects exact legacy weights:
        # c_ctx (campus+city = 150) > ACTIVE clubs (15) > QUIET clubs (5) > DORMANT clubs (0)
        for_you_ids = [c["id"] for c in body["for_you"]]
        self.assertEqual(for_you_ids[0], "c_ctx")
        active_slice = set(for_you_ids[1:4])
        quiet_slice = set(for_you_ids[4:6])
        dormant_slice = set(for_you_ids[6:8])
        self.assertEqual(active_slice, {"c_both", "c_camp", "c_circ"})
        self.assertEqual(quiet_slice, {"c_quiet", "c_null_ts"})
        self.assertEqual(dormant_slice, {"c_dormant", "c_excl"})

    def test_02_posts_query_count_remains_bounded_across_5_20_and_50_communities(self):
        counts_observed = []
        now = datetime.now()
        recent_ts = (now - timedelta(days=2)).isoformat()
        old_ts = (now - timedelta(days=15)).isoformat()

        for n_comms in (5, 20, 50):
            conn = sqlite3.connect(self._db_path)
            conn.execute("DELETE FROM posts")
            conn.execute("DELETE FROM communities")
            for i in range(n_comms):
                conn.execute(
                    "INSERT INTO communities (id, name, type, description, city, creator_id, visibility, status, moderation_status, created_at) "
                    "VALUES (?, ?, 'Interest', 'Desc', 'Mumbai', 'u_other', 'public', 'active', 'active', ?)",
                    (f"c_scale_{i}", f"Scale Club {i}", (now - timedelta(seconds=i)).isoformat()),
                )
            for p_i in range(120):
                cname = f"Scale Club {p_i % n_comms}"
                ts = recent_ts if p_i % 2 == 0 else old_ts
                camp = cname if p_i % 3 != 1 else "Other"
                circ = cname if p_i % 3 != 0 else "global"
                conn.execute(
                    "INSERT INTO posts (id, user_id, author_name, author_handle, campus, main_img, pip_img, circle, is_private, moderation_status, created_at) "
                    "VALUES (?, 'u_other', 'O', 'o', ?, 'a.jpg', 'b.jpg', ?, 0, 'active', ?)",
                    (f"p_scale_{p_i}", camp, circ, ts),
                )
            conn.commit()
            conn.close()

            status, body, sql_log, elapsed_ms = self._trace_discover("/api/community/discover?limit=50")
            self.assertEqual(status, 200)
            self.assertEqual(len(body["all"]), n_comms)

            posts_queries = [q for q in sql_log if "FROM POSTS" in q.upper()]
            counts_observed.append((n_comms, len(posts_queries), len(sql_log), elapsed_ms))

            # Strictly bounded: exactly ONE grouped aggregation query on `posts` regardless of N
            self.assertEqual(
                len(posts_queries),
                1,
                f"Expected 1 grouped posts query for {n_comms} communities, got {len(posts_queries)}: {posts_queries}",
            )

        # Verify query count did not grow between 5, 20, and 50 communities
        self.assertEqual([c[1] for c in counts_observed], [1, 1, 1])

        # Also verify filtered discover returning 0 eligible communities issues ZERO posts queries
        st_zero, body_zero, sql_zero, _ = self._trace_discover(
            "/api/community/discover?q=" + urllib.parse.quote("nonexistent_xyz_club")
        )
        self.assertEqual(st_zero, 200)
        self.assertEqual(body_zero["all"], [])
        self.assertEqual([q for q in sql_zero if "FROM POSTS" in q.upper()], [])

    def test_03_fallback_branch_above_400_communities_remains_constant_and_accurate(self):
        """Exercise >400 community names fallback in _load_community_discover_post_counts."""
        now = datetime.now()
        recent_ts = (now - timedelta(days=1)).isoformat()
        conn = sqlite3.connect(self._db_path)
        for i in range(420):
            conn.execute(
                "INSERT INTO communities (id, name, type, description, city, creator_id, visibility, status, moderation_status, created_at) "
                "VALUES (?, ?, 'Interest', 'Desc', 'Mumbai', 'u_other', 'public', 'active', 'active', ?)",
                (f"c_many_{i}", f"Many Club {i}", (now - timedelta(seconds=i)).isoformat()),
            )
        conn.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, campus, main_img, pip_img, circle, is_private, moderation_status, created_at) "
            "VALUES ('p_many_0', 'u_other', 'O', 'o', 'Many Club 0', 'a.jpg', 'b.jpg', 'Many Club 0', 0, 'active', ?)",
            (recent_ts,),
        )
        conn.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, campus, main_img, pip_img, circle, is_private, moderation_status, created_at) "
            "VALUES ('p_many_419', 'u_other', 'O', 'o', 'Many Club 1', 'a.jpg', 'b.jpg', 'Many Club 419', 0, 'active', ?)",
            (recent_ts,),
        )
        conn.commit()
        conn.close()

        status, body, sql_log, _ = self._trace_discover("/api/community/discover?limit=50")
        self.assertEqual(status, 200)
        posts_queries = [q for q in sql_log if "FROM POSTS" in q.upper()]
        self.assertEqual(len(posts_queries), 1)
        by_id = {c["id"]: c for c in body["for_you"]}
        self.assertEqual(by_id["c_many_0"]["recent_moments_count"], 1)
        self.assertEqual(by_id["c_many_1"]["recent_moments_count"], 1)
        self.assertEqual(by_id["c_many_419"]["recent_moments_count"], 1)

    @staticmethod
    def _legacy_discover_post_counts(cursor, community_names, seven_days_ago_iso):
        """Reference implementation executing the pre-optimization 2N COUNT queries."""
        out = {}
        for cname in community_names:
            cursor.execute(
                """
                SELECT COUNT(*) FROM posts
                WHERE (campus = ? OR circle = ?)
                  AND is_private = 0
                  AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
                  AND created_at >= ?
                """,
                (cname, cname, seven_days_ago_iso),
            )
            recent = cursor.fetchone()[0]
            cursor.execute(
                """
                SELECT COUNT(*) FROM posts
                WHERE (campus = ? OR circle = ?)
                  AND is_private = 0
                  AND (moderation_status IS NULL OR moderation_status NOT IN ('hidden', 'removed', 'suspended'))
                """,
                (cname, cname),
            )
            total = cursor.fetchone()[0]
            out[cname] = (recent, total)
        return out

    def test_04_direct_helper_duplicate_none_empty_and_empty_list(self):
        now = datetime.now()
        recent_ts = (now - timedelta(days=1)).isoformat()
        old_ts = (now - timedelta(days=10)).isoformat()
        threshold = (now - timedelta(days=7)).isoformat()

        conn = sqlite3.connect(self._db_path)
        rows = [
            ("p_h1", "A", "A", 0, "active", recent_ts),
            ("p_h2", "A", "other", 0, "active", old_ts),
            ("p_h3", "other", "A", 0, "active", recent_ts),
            ("p_h4", "other", "", 0, "active", recent_ts),
            ("p_h5", None, "", 0, "active", old_ts),
            ("p_h_priv", "A", "A", 1, "active", recent_ts),
            ("p_h_mod", "", "", 0, "removed", recent_ts),
        ]
        for pid, camp, circ, priv, mod, cts in rows:
            conn.execute(
                "INSERT INTO posts (id, user_id, author_name, author_handle, campus, main_img, pip_img, circle, is_private, moderation_status, created_at) "
                "VALUES (?, 'u_viewer', 'V', 'viewer', ?, 'a.jpg', 'b.jpg', ?, ?, ?, ?)",
                (pid, camp, circ, priv, mod, cts),
            )
        conn.commit()

        traced = []
        conn.set_trace_callback(lambda s: traced.append(s.strip()))
        cur = conn.cursor()

        # ["A", "A"] -> deduplicated key, campus == circle counted once -> (2 recent, 3 total)
        self.assertEqual(
            server._load_community_discover_post_counts(cur, ["A", "A"], threshold),
            {"A": (2, 3)},
        )
        # [None, "A"] -> None filtered cleanly without error
        self.assertEqual(
            server._load_community_discover_post_counts(cur, [None, "A"], threshold),
            {"A": (2, 3)},
        )
        # ["", "A"] -> empty string matches empty campus/circle only, excludes NULL & removed
        self.assertEqual(
            server._load_community_discover_post_counts(cur, ["", "A"], threshold),
            {"": (1, 2), "A": (2, 3)},
        )

        # [] and [None] -> empty map and ZERO SQL queries executed
        traced.clear()
        self.assertEqual(server._load_community_discover_post_counts(cur, [], threshold), {})
        self.assertEqual(server._load_community_discover_post_counts(cur, [None], threshold), {})
        self.assertEqual(traced, [])
        conn.close()

    def test_05_full_response_parity_against_legacy_implementation(self):
        now = datetime.now()
        recent_ts = (now - timedelta(days=2)).isoformat()
        old_ts = (now - timedelta(days=12)).isoformat()

        conn = sqlite3.connect(self._db_path)
        comm_specs = [
            ("c_p1", "Campus Match Club", "Campus", "Delhi"),
            ("c_p2", "Dual Interest", "Interest", "Delhi"),
            ("c_p3", "Circle Space", "Place", "Mumbai"),
            ("c_p4", "Old Archive", "Interest", "Bengaluru"),
            ("c_p5", "Empty Quiet", "Interest", "Mumbai"),
            ("c_p6", "Joined Active", "Interest", "Delhi"),
        ]
        for idx, (cid, cname, ctype, city) in enumerate(comm_specs):
            conn.execute(
                "INSERT INTO communities (id, name, type, description, city, creator_id, visibility, status, moderation_status, created_at) "
                "VALUES (?, ?, ?, ?, ?, 'u_other', 'public', 'active', 'active', ?)",
                (cid, cname, ctype, f"Description for {cname}", city, (now - timedelta(minutes=idx)).isoformat()),
            )
        conn.execute(
            "INSERT INTO community_members (community_id, user_id, role, status) VALUES ('c_p6', 'u_viewer', 'member', 'active')"
        )

        post_specs = [
            ("pp_1", "Campus Match Club", "global", 0, "active", recent_ts),
            ("pp_2", "Dual Interest", "Dual Interest", 0, "active", recent_ts),
            ("pp_3", "Unrelated", "Circle Space", 0, "active", recent_ts),
            ("pp_4", "Old Archive", "", 0, "active", old_ts),
            ("pp_5", None, "Joined Active", 0, "active", recent_ts),
            ("pp_6", "Dual Interest", "Circle Space", 1, "active", recent_ts),
            ("pp_7", "Empty Quiet", "Empty Quiet", 0, "hidden", recent_ts),
            ("pp_8", "Empty Quiet", None, 0, "removed", recent_ts),
            ("pp_9", "Empty Quiet", "", 0, "suspended", recent_ts),
        ]
        for pid, camp, circ, priv, mod, cts in post_specs:
            conn.execute(
                "INSERT INTO posts (id, user_id, author_name, author_handle, campus, main_img, pip_img, circle, is_private, moderation_status, created_at) "
                "VALUES (?, 'u_other', 'O', 'o', ?, 'a.jpg', 'b.jpg', ?, ?, ?, ?)",
                (pid, camp, circ, priv, mod, cts),
            )
        conn.commit()
        conn.close()

        variants = [
            ("/api/community/discover?limit=50", "tok_viewer"),
            ("/api/community/discover?limit=50", None),
            ("/api/community/discover?type=Interest&limit=50", "tok_viewer"),
            ("/api/community/discover?q=Dual&limit=50", "tok_viewer"),
        ]
        for path, tok in variants:
            st_opt, opt_body = self._req(path, token=tok)
            with unittest.mock.patch.object(
                server,
                "_load_community_discover_post_counts",
                side_effect=self._legacy_discover_post_counts,
            ):
                st_leg, leg_body = self._req(path, token=tok)

            self.assertEqual(st_opt, 200, path)
            self.assertEqual(st_leg, 200, path)
            self.assertEqual(opt_body, leg_body, f"Full JSON parity mismatch on {path} (token={tok})")
            for key in ("joined_communities", "for_you", "near_you", "upcoming", "all", "context"):
                self.assertIn(key, opt_body)

    def test_06_authorization_filtering_and_nearby_only_parity(self):
        now = datetime.now()
        recent_ts = (now - timedelta(days=1)).isoformat()

        conn = sqlite3.connect(self._db_path)
        for uid in ("u_other", "u_blk_1", "u_blk_2"):
            conn.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, location_city, role, is_onboarded) "
                "VALUES (?, ?, ?, ?, 'h', 's', 'Other', 'Delhi', 'student', 1)",
                (uid, f"{uid}@kindid.in", uid, uid),
            )

        comm_rows = [
            ("c_auth_join_pub", "Joined Public Club", "Interest", "Delhi", "u_other", "public"),
            ("c_auth_join_priv", "Joined Private Club", "Interest", "Delhi", "u_other", "private"),
            ("c_auth_unjoin_priv", "Hidden Private Club", "Interest", "Delhi", "u_other", "private"),
            ("c_auth_blk1", "Blocked By Viewer Club", "Interest", "Delhi", "u_blk_1", "public"),
            ("c_auth_blk2", "Blocked Viewer Club", "Interest", "Delhi", "u_blk_2", "public"),
            ("c_auth_susp_id", "Suspended By Id Club", "Interest", "Delhi", "u_other", "public"),
            ("c_auth_susp_name", "Suspended Name Club", "Interest", "Delhi", "u_other", "public"),
            ("c_auth_muted", "Muted Club", "Interest", "Delhi", "u_other", "public"),
            ("c_auth_mumbai", "Mumbai Nearby Club", "Interest", "Mumbai", "u_other", "public"),
            ("c_auth_blr", "Bengaluru Nearby Club", "Interest", "Bengaluru", "u_other", "public"),
        ]
        for idx, (cid, cname, ctype, city, creator_id, vis) in enumerate(comm_rows):
            conn.execute(
                "INSERT INTO communities (id, name, type, description, city, creator_id, visibility, status, moderation_status, created_at) "
                "VALUES (?, ?, ?, 'Desc', ?, ?, ?, 'active', 'active', ?)",
                (cid, cname, ctype, city, creator_id, vis, (now - timedelta(minutes=idx)).isoformat()),
            )

        for cid in ("c_auth_join_pub", "c_auth_join_priv", "c_auth_susp_id", "c_auth_susp_name", "c_auth_muted"):
            conn.execute(
                "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, 'u_viewer', 'member', 'active')",
                (cid,),
            )

        conn.execute("INSERT INTO blocks (id, user_id, blocked_user_id) VALUES ('b_1', 'u_viewer', 'u_blk_1')")
        conn.execute("INSERT INTO blocks (id, user_id, blocked_user_id) VALUES ('b_2', 'u_blk_2', 'u_viewer')")
        conn.execute("INSERT INTO community_suspensions (id, user_id, community_id) VALUES ('cs_1', 'u_viewer', 'c_auth_susp_id')")
        conn.execute("INSERT INTO community_suspensions (id, user_id, community_id) VALUES ('cs_2', 'u_viewer', 'suspended name club')")
        conn.execute("INSERT INTO community_mutes (id, user_id, target_id, target_type) VALUES ('cm_1', 'u_viewer', 'c_auth_muted', 'community')")

        # Seed posts across included & excluded spaces
        for idx, (_, cname, _, _, _, _) in enumerate(comm_rows):
            conn.execute(
                "INSERT INTO posts (id, user_id, author_name, author_handle, campus, main_img, pip_img, circle, is_private, moderation_status, created_at) "
                "VALUES (?, 'u_other', 'O', 'o', ?, 'a.jpg', 'b.jpg', ?, 0, 'active', ?)",
                (f"pa_{idx}", cname, cname, recent_ts),
            )
        conn.commit()
        conn.close()

        for path in ("/api/community/discover?limit=50", "/api/community/discover?nearby_only=1&limit=50"):
            st_opt, opt_body, sql_log, _ = self._trace_discover(path)
            with unittest.mock.patch.object(
                server,
                "_load_community_discover_post_counts",
                side_effect=self._legacy_discover_post_counts,
            ):
                st_leg, leg_body = self._req(path)

            self.assertEqual(st_opt, 200, path)
            self.assertEqual(st_leg, 200, path)
            self.assertEqual(opt_body, leg_body, f"Auth/filter parity mismatch on {path}")
            self.assertEqual(len([q for q in sql_log if "FROM POSTS" in q.upper()]), 1, path)

            all_ids = {c["id"] for c in opt_body["all"]}
            joined_ids = {c["id"] for c in opt_body["joined_communities"]}
            self.assertEqual(joined_ids, {"c_auth_join_pub", "c_auth_join_priv"})
            for hidden_id in ("c_auth_unjoin_priv", "c_auth_blk1", "c_auth_blk2", "c_auth_muted"):
                self.assertNotIn(hidden_id, all_ids)
                self.assertNotIn(hidden_id, joined_ids)
            for item in opt_body["all"]:
                if item["id"] in ("c_auth_susp_id", "c_auth_susp_name"):
                    self.assertFalse(item["is_member"])
                    self.assertIsNone(item["role"])

            if "nearby_only=1" in path:
                # nearby_only=1 returns strict nearby public fallback (>= 3 items) and excludes private spaces
                near_vis = {c["visibility"] for c in opt_body["near_you"]}
                self.assertEqual(near_vis, {"public"})
                self.assertGreaterEqual(len(opt_body["near_you"]), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
