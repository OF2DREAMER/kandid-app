#!/usr/bin/env python3
"""Regression, semantic parity, bounded-query, and PostgreSQL tests for GET /api/search N+1 optimization.

Covers:
1. Query-count tests across Small/Medium/Large cardinalities and every `type` param
   (`all`, `people`, `moments`, `campuses`, `communities`, `places`, empty results, 0-row DB),
   counting ALL SQL statements including auth/session/last_active/COMMIT.
2. Full JSON response parity against the pre-optimization a7a4f5c reference flow
   across all 26 required semantic and security invariants, plus alignment with
   case-insensitive legacy-name community suspensions.
3. Unit guards ensuring empty ID/name inputs execute zero SQL queries.
4. PostgreSQL compatibility via both `PostgresCursorWrapper` simulation and a real
   disposable PostgreSQL 16 UNIX-socket cluster when local binaries/drivers exist.
"""

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta

os.environ["DATABASE_URL"] = ""
os.environ["ENVIRONMENT"] = "development"

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import server


def _http_get_search(path, token=None):
    """Issue a real HTTP GET through KandidHandler over a socketpair."""
    s1, s2 = socket.socketpair()

    class _DummyServer:
        pass

    def _run():
        try:
            server.KandidHandler(s1, ("127.0.0.1", 12345), _DummyServer())
        except Exception:
            pass
        finally:
            try:
                s1.close()
            except Exception:
                pass

    th = threading.Thread(target=_run)
    th.start()

    req = f"GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
    if token:
        req += f"Authorization: Bearer {token}\r\n"
    req += "\r\n"

    s2.settimeout(15.0)
    s2.sendall(req.encode("utf-8"))
    try:
        s2.shutdown(socket.SHUT_WR)
    except OSError:
        pass

    chunks = []
    while True:
        try:
            chunk = s2.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
        except socket.timeout:
            break
    s2.close()
    th.join(timeout=15.0)

    raw = b"".join(chunks).decode("utf-8", "replace")
    head, _, body = raw.partition("\r\n\r\n")
    status = int(head.split(" ")[1]) if head else 0
    return status, json.loads(body) if body.strip() else {}


def _legacy_search_reference(db_path, raw_q="", type_param="all", viewer_id=""):
    """Exact pre-optimization reference logic for GET /api/search (a7a4f5c semantics,
    with community suspension matching by both ID and case-insensitive legacy name)."""
    q = " ".join((raw_q or "").strip().lower().split())[:80]
    if q.startswith("@"):
        q = q.lstrip("@").strip()
    type_param = (type_param or "all").lower()
    user_id = viewer_id or ""

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    blocked_ids = set()
    if user_id:
        cursor.execute(
            """
            SELECT blocked_user_id FROM blocks WHERE user_id = ?
            UNION
            SELECT user_id FROM blocks WHERE blocked_user_id = ?
            """,
            (user_id, user_id),
        )
        blocked_ids = {r[0] for r in cursor.fetchall()}

    cursor.execute(
        """
        SELECT campus as name, COUNT(*) as count FROM posts
        WHERE is_private = 0 AND moderation_status != 'removed' AND campus != ''
        GROUP BY campus ORDER BY count DESC LIMIT 6
        """
    )
    db_sectors = cursor.fetchall()
    icon_map = {
        0: {"icon": "☕", "category": "Cafe & Creative Space"},
        1: {"icon": "💻", "category": "Tech & Creator Hub"},
        2: {"icon": "🌿", "category": "Open Commons & Lawns"},
        3: {"icon": "📚", "category": "Study & Reading Wing"},
        4: {"icon": "🎨", "category": "Arts & Design Collective"},
    }
    sectors = []
    for i, r in enumerate(db_sectors):
        meta = icon_map.get(i % 5, {"icon": "📍", "category": "Community Space"})
        sectors.append({
            "id": f"sec_{i+1}",
            "number": f"0{i+1}",
            "icon": meta["icon"],
            "name": (r["name"] or "COMMUNITY QUAD").upper(),
            "momentsCount": r["count"],
            "area": meta["category"],
        })

    if not sectors:
        cursor.execute(
            """
            SELECT name, city FROM communities
            WHERE type = 'Place'
              AND (visibility IS NULL OR visibility != 'private')
              AND (status IS NULL OR LOWER(TRIM(status)) != 'closed')
              AND (moderation_status IS NULL OR LOWER(TRIM(moderation_status)) NOT IN ('hidden', 'removed', 'suspended', 'archived'))
            LIMIT 4
            """
        )
        for idx, pr in enumerate(cursor.fetchall(), 1):
            cursor.execute("SELECT COUNT(*) FROM posts WHERE campus = ? AND is_private = 0", (pr[0],))
            real_cnt = cursor.fetchone()[0]
            sectors.append({
                "id": f"s_{idx}",
                "number": f"0{idx}",
                "icon": "📍",
                "name": pr[0].upper(),
                "momentsCount": real_cnt,
                "area": pr[1] or "Shared Space",
            })

    cursor.execute("SELECT caption FROM posts WHERE is_private = 0 AND moderation_status != 'removed' AND caption IS NOT NULL")
    captions = [r[0] for r in cursor.fetchall()]
    tag_counts = {}
    for cap in captions:
        for w in cap.split():
            if w.startswith("#") and len(w) > 1:
                ct = w.upper()
                tag_counts[ct] = tag_counts.get(ct, 0) + 1

    frequencies = []
    if tag_counts:
        sorted_tags = sorted(tag_counts.items(), key=lambda x: x[1], reverse=True)[:4]
        for idx, (t, c) in enumerate(sorted_tags, 1):
            frequencies.append({"number": f"0{idx}", "tag": t, "postsCount": c})
    else:
        cursor.execute("SELECT COUNT(*) FROM posts WHERE is_private = 0")
        total_real_posts = cursor.fetchone()[0]
        frequencies = [{"number": "01", "tag": "#CAMPUS", "postsCount": total_real_posts}]

    cursor.execute("SELECT COUNT(DISTINCT user_id) FROM posts WHERE is_private = 0")
    node_cnt = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM users WHERE role != 'banned'")
    user_cnt = cursor.fetchone()[0]
    active_nodes = max(node_cnt, user_cnt, 3)

    people_results = []
    places_results = []
    moments_results = []
    community_results = []
    campus_results = []

    if type_param in ["people", "all"] or (type_param not in ["campuses", "places", "communities", "moments"] and q):
        if q:
            q_clean = q.strip().lower()
            q_alt = (
                q_clean.replace("anum", "anam")
                if "anum" in q_clean
                else (q_clean.replace("anam", "anum") if "anam" in q_clean else q_clean)
            )
            cursor.execute(
                """
                SELECT id, name, handle, avatar_url, avatar_letter, campus, bio FROM users
                WHERE (LOWER(handle) LIKE ? OR LOWER(name) LIKE ? OR LOWER(campus) LIKE ?
                    OR LOWER(handle) LIKE ? OR LOWER(name) LIKE ? OR LOWER(campus) LIKE ?)
                  AND (role IS NULL OR role != 'banned')
                ORDER BY CASE WHEN LOWER(handle) = ? THEN 0 ELSE 1 END, name ASC LIMIT 20
                """,
                (f"%{q_clean}%", f"%{q_clean}%", f"%{q_clean}%", f"%{q_alt}%", f"%{q_alt}%", f"%{q_alt}%", q_clean),
            )
        else:
            cursor.execute(
                """
                SELECT id, name, handle, avatar_url, avatar_letter, campus, bio FROM users
                WHERE (role IS NULL OR role != 'banned')
                ORDER BY streak_count DESC LIMIT 20
                """
            )
        people_results = [dict(r) for r in cursor.fetchall()]
        if user_id:
            people_results = [p for p in people_results if p["id"] not in blocked_ids and p["id"] != user_id]
            for p in people_results:
                p["avatar_url"] = p.get("avatar_url") or ""
                cursor.execute(
                    """
                    SELECT status FROM friendships
                    WHERE (user_id = ? AND friend_id = ?) OR (user_id = ? AND friend_id = ?)
                    ORDER BY CASE WHEN status IN ('accepted', 'connected') THEN 1 WHEN status = 'pending' THEN 2 ELSE 3 END
                    LIMIT 1
                    """,
                    (user_id, p["id"], p["id"], user_id),
                )
                f_row = cursor.fetchone()
                if f_row:
                    st = f_row["status"]
                    p["connection_status"] = "connected" if st in ("accepted", "connected") else ("requested" if st == "pending" else "connect")
                else:
                    p["connection_status"] = "connect"
                p["is_connected"] = p["connection_status"] == "connected"
                p["is_requested"] = p["connection_status"] == "requested"
        else:
            for p in people_results:
                p["avatar_url"] = p.get("avatar_url") or ""
                p["connection_status"] = "connect"
                p["is_connected"] = False
                p["is_requested"] = False

    if type_param in ["communities", "places", "all"] or (type_param not in ["campuses", "people", "moments"] and q):
        if q:
            cursor.execute(
                """
                SELECT id, name, type, city, description, icon, members_count, creator_id, visibility
                FROM communities
                WHERE (visibility IS NULL OR visibility != 'private')
                  AND (status IS NULL OR LOWER(TRIM(status)) != 'closed')
                  AND (moderation_status IS NULL OR LOWER(TRIM(moderation_status)) NOT IN ('hidden', 'removed', 'suspended', 'archived'))
                  AND (LOWER(name) LIKE ? OR LOWER(city) LIKE ? OR LOWER(description) LIKE ?)
                ORDER BY members_count DESC LIMIT 20
                """,
                (f"%{q}%", f"%{q}%", f"%{q}%"),
            )
        else:
            cursor.execute(
                """
                SELECT id, name, type, city, description, icon, members_count, creator_id, visibility
                FROM communities
                WHERE (visibility IS NULL OR visibility != 'private')
                  AND (status IS NULL OR LOWER(TRIM(status)) != 'closed')
                  AND (moderation_status IS NULL OR LOWER(TRIM(moderation_status)) NOT IN ('hidden', 'removed', 'suspended', 'archived'))
                ORDER BY members_count DESC LIMIT 10
                """
            )
        for crow in cursor.fetchall():
            c_dict = dict(crow)
            is_joined = False
            if user_id:
                cursor.execute(
                    """
                    SELECT 1 FROM community_suspensions
                    WHERE user_id = ?
                      AND (community_id = ? OR LOWER(TRIM(community_id)) = LOWER(TRIM(?)))
                    """,
                    (user_id, c_dict["id"], c_dict["name"] or ""),
                )
                if cursor.fetchone():
                    user_role = None
                elif c_dict.get("creator_id") and c_dict["creator_id"] == user_id:
                    user_role = "owner"
                else:
                    user_role = server.get_user_community_role(c_dict["id"], user_id, cursor)
                is_joined = bool(user_role)
            c_dict["is_joined"] = is_joined
            c_dict["is_community"] = True
            community_results.append(c_dict)

    if type_param in ["campuses", "all"] or (q and type_param not in ["people", "places", "communities", "moments"]):
        if q:
            cursor.execute(
                """
                SELECT id, name, city, state, country, verified
                FROM campuses
                WHERE LOWER(name) LIKE ? OR LOWER(city) LIKE ? OR LOWER(state) LIKE ?
                ORDER BY verified DESC, name ASC LIMIT 10
                """,
                (f"%{q}%", f"%{q}%", f"%{q}%"),
            )
        else:
            cursor.execute(
                """
                SELECT id, name, city, state, country, verified
                FROM campuses ORDER BY verified DESC, name ASC LIMIT 10
                """
            )
        for cr in cursor.fetchall():
            c_dict = dict(cr)
            cursor.execute("SELECT COUNT(*) FROM posts WHERE campus = ? AND is_private = 0", (c_dict["name"],))
            c_dict["moments_count"] = cursor.fetchone()[0]
            campus_results.append(c_dict)

    if type_param in ["places", "all"]:
        if q:
            places_results = [s for s in sectors if q in s["name"].lower() or q in s["area"].lower()]
            cursor.execute(
                """
                SELECT DISTINCT campus as name, COUNT(*) as momentsCount FROM posts
                WHERE is_private = 0 AND moderation_status != 'removed' AND LOWER(campus) LIKE ?
                GROUP BY campus
                """,
                (f"%{q}%",),
            )
            for dp in cursor.fetchall():
                dname = (dp["name"] or "").upper()
                if not any(dname == p["name"].upper() for p in places_results):
                    places_results.append({
                        "id": "p_" + dname.lower().replace(" ", "_"),
                        "number": f"0{len(places_results)+1}",
                        "name": dname,
                        "momentsCount": dp["momentsCount"],
                        "area": "Campus Location",
                    })
            for cr in community_results:
                if cr.get("type") == "Place":
                    cname = cr["name"].upper()
                    if not any(cname == p["name"].upper() for p in places_results):
                        places_results.append({
                            "id": cr["id"],
                            "number": f"0{len(places_results)+1}",
                            "name": cname,
                            "momentsCount": cr.get("members_count", 1),
                            "area": cr.get("city") or "Community Space",
                            "is_community": True,
                            "is_joined": cr["is_joined"],
                        })
        else:
            places_results = sectors

    if type_param in ["moments", "all"] or (q and type_param not in ["campuses", "people", "places", "communities"]):
        if q:
            clean_q = q.replace("#", "")
            cursor.execute(
                """
                SELECT p.*, u.name as author_name FROM posts p
                LEFT JOIN users u ON p.user_id = u.id
                WHERE p.is_private = 0 AND p.moderation_status != 'removed' AND (
                    LOWER(p.caption) LIKE ? OR
                    LOWER(p.campus) LIKE ? OR
                    LOWER(p.location_city) LIKE ? OR
                    LOWER(p.author_handle) LIKE ?
                )
                ORDER BY p.created_at DESC LIMIT 30
                """,
                (f"%{clean_q}%", f"%{clean_q}%", f"%{clean_q}%", f"%{clean_q}%"),
            )
        else:
            cursor.execute(
                """
                SELECT p.*, u.name as author_name FROM posts p
                LEFT JOIN users u ON p.user_id = u.id
                WHERE p.is_private = 0 AND p.moderation_status != 'removed'
                ORDER BY p.created_at DESC LIMIT 20
                """
            )
        moments_results = [dict(r) for r in cursor.fetchall()]
        if user_id and blocked_ids:
            moments_results = [m for m in moments_results if m.get("user_id") not in blocked_ids]
        for m in moments_results:
            server._strip_private_location(m)
            cursor.execute("SELECT emoji, COUNT(*) as cnt FROM reactions WHERE post_id = ? GROUP BY emoji", (m["id"],))
            m["realmojis"] = {r["emoji"]: r["cnt"] for r in cursor.fetchall()}
            m["timeAgo"] = server.format_time_ago(m.get("created_at", ""))

    conn.close()
    return {
        "success": True,
        "query": q,
        "type": type_param,
        "activeNodes": active_nodes,
        "sectors": sectors,
        "frequencies": frequencies,
        "people": people_results,
        "places": places_results,
        "communities": community_results,
        "campuses": campus_results,
        "moments": moments_results,
    }


def _trace_search_requests(path, token=None):
    """Wrap server.get_db temporarily to record EVERY SQL statement & COMMIT executed."""
    orig_get_db = server.get_db
    recorded = []

    class _TracedCursor:
        def __init__(self, real_cur):
            self._cur = real_cur

        def execute(self, sql, params=()):
            clean = " ".join(sql.split())
            recorded.append(clean)
            return self._cur.execute(sql, params)

        def executemany(self, sql, seq):
            return self._cur.executemany(sql, seq)

        def fetchone(self):
            return self._cur.fetchone()

        def fetchall(self):
            return self._cur.fetchall()

        def __getattr__(self, item):
            return getattr(self._cur, item)

    class _TracedConn:
        def __init__(self, real_conn):
            self._conn = real_conn

        def cursor(self):
            return _TracedCursor(self._conn.cursor())

        def execute(self, sql, params=()):
            recorded.append(" ".join(sql.split()))
            return self._conn.execute(sql, params)

        def commit(self):
            recorded.append("COMMIT")
            return self._conn.commit()

        def close(self):
            return self._conn.close()

        def __getattr__(self, item):
            return getattr(self._conn, item)

    server.get_db = lambda: _TracedConn(orig_get_db())
    try:
        status, body = _http_get_search(path, token=token)
        return status, body, recorded
    finally:
        server.get_db = orig_get_db


def _count_handler_vs_total(sql_log):
    """Split auth+last_active+COMMIT statements from search handler queries without omitting any."""
    auth_stmts = []
    handler_stmts = []
    for sql in sql_log:
        if sql == "COMMIT" or "FROM users u JOIN sessions s" in sql or sql.startswith("UPDATE users SET last_active"):
            auth_stmts.append(sql)
        else:
            handler_stmts.append(sql)
    return len(handler_stmts), len(auth_stmts), len(sql_log)


class SearchQueryCountTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_search_perf_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        cls._orig_env = server.ENVIRONMENT
        cls._db_path = os.path.join(cls._tmpdir, "search_perf.db")
        server.DATABASE_URL = ""
        server.DB_FILE = cls._db_path
        server.ENVIRONMENT = "development"
        server.init_db()

    @classmethod
    def tearDownClass(cls):
        server.DB_FILE = cls._orig_db
        server.DATABASE_URL = cls._orig_url
        server.ENVIRONMENT = cls._orig_env
        shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def _reset_and_seed(self, n_users, n_comms, n_campuses, n_posts, *, with_hashtags=True):
        conn = sqlite3.connect(self._db_path)
        for tbl in (
            "reactions", "friendships", "blocks", "community_members",
            "community_suspensions", "posts", "communities", "campuses",
            "sessions", "users",
        ):
            conn.execute(f"DELETE FROM {tbl}")
        now = datetime.now()
        future = (now + timedelta(days=1)).isoformat()

        conn.executemany(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, streak_count, bio) "
            "VALUES (?, ?, ?, ?, 'h', 's', ?, 'student', ?, 'bio')",
            [
                (
                    f"u_{i}",
                    f"match_user_{i}@test.local",
                    f"match_user_{i}",
                    f"Match Student {i}",
                    f"Match Campus {i % max(1, n_campuses)}",
                    n_users - i,
                )
                for i in range(n_users)
            ],
        )
        if n_users > 0:
            conn.execute(
                "INSERT INTO sessions (id, token, user_id, expires_at, created_at) VALUES ('s0', 'tok_v', 'u_0', ?, ?)",
                (future, now.isoformat()),
            )
        if n_campuses > 0:
            conn.executemany(
                "INSERT INTO campuses (id, name, city, state, country, verified) VALUES (?, ?, 'Delhi', 'DL', 'India', 1)",
                [(f"camp_{i}", f"Match Campus {i}") for i in range(n_campuses)],
            )
        if n_comms > 0:
            conn.executemany(
                "INSERT INTO communities (id, name, type, description, city, creator_id, creator_handle, visibility, members_count, status, moderation_status) "
                "VALUES (?, ?, ?, ?, 'Delhi', 'u_1', 'match_user_1', 'public', ?, 'active', 'active')",
                [
                    (
                        f"c_{i}",
                        f"Match Comm {i}",
                        "Place" if i < 4 else "Interest",
                        f"Match desc {i}",
                        500 - i,
                    )
                    for i in range(n_comms)
                ],
            )
        if n_users > 2 and n_comms > 0:
            conn.executemany(
                "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, 'u_0', 'member', 'active')",
                [(f"c_{i}",) for i in range(min(5, n_comms))],
            )
        if n_users > 10:
            conn.executemany(
                "INSERT INTO friendships (id, user_id, friend_id, status) VALUES (?, 'u_0', ?, ?)",
                [(f"fr_{i}", f"u_{i}", "accepted" if i % 2 == 0 else "pending") for i in range(1, min(15, n_users))],
            )
        if n_posts > 0:
            tag_suffix = " #campus #nightlife match moment" if with_hashtags else " plain match moment"
            posts_data = []
            react_data = []
            for i in range(n_posts):
                pid = f"p_{i}"
                uid = f"u_{i % max(1, n_users)}"
                camp = f"Match Campus {i % max(1, n_campuses)}"
                ts = (now - timedelta(minutes=i)).isoformat()
                posts_data.append((
                    pid, uid, f"Author {i}", f"match_user_{i % max(1, n_users)}",
                    camp, "m.jpg", "p.jpg", f"post {i}{tag_suffix}", "campus", "all", 0, ts, "active"
                ))
                if i % 2 == 0:
                    react_data.append((f"r_{i}_a", pid, "u_0", "🔥"))
                    react_data.append((f"r_{i}_b", pid, "u_1", "⚡"))
            conn.executemany(
                "INSERT INTO posts (id, user_id, author_name, author_handle, campus, main_img, pip_img, caption, circle, region, is_private, created_at, moderation_status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                posts_data,
            )
            conn.executemany(
                "INSERT INTO reactions (id, post_id, user_id, emoji) VALUES (?, ?, ?, ?)",
                react_data,
            )
        conn.commit()
        conn.close()

    def test_01_bounded_constant_query_counts_across_scales_and_types(self):
        small = self._measure_scale(5, 5, 5, 10)
        medium = self._measure_scale(25, 20, 10, 80)
        large = self._measure_scale(60, 50, 25, 200)

        for label, counts in (("small", small), ("medium", medium), ("large", large)):
            # Verify bounded target <= 14 handler queries across ALL endpoint paths
            for key, (h_cnt, a_cnt, tot_cnt) in counts.items():
                self.assertLessEqual(
                    h_cnt, 14,
                    f"{label} {key}: handler queries={h_cnt} (auth={a_cnt}, total={tot_cnt}) exceeded 14",
                )

        # Scaling invariance: Medium (20 returned comms, 10 campuses, 30 moments, 20 people)
        # must execute the exact same bounded query counts as Large (50 comms, 25 campuses, 200 posts).
        for key in medium:
            self.assertEqual(
                medium[key], large[key],
                f"Query count grew from medium to large for {key}: {medium[key]} vs {large[key]}",
            )

    def _measure_scale(self, nu, nco, nca, np):
        self._reset_and_seed(nu, nco, nca, np)
        paths = [
            ("anon_all", "/api/search?type=all", None),
            ("auth_all", "/api/search?type=all", "tok_v"),
            ("auth_q_all", "/api/search?q=match&type=all", "tok_v"),
            ("auth_people", "/api/search?type=people&q=match", "tok_v"),
            ("auth_moments", "/api/search?type=moments&q=match", "tok_v"),
            ("auth_campuses", "/api/search?type=campuses&q=match", "tok_v"),
            ("auth_communities", "/api/search?type=communities&q=match", "tok_v"),
            ("auth_places", "/api/search?type=places&q=match", "tok_v"),
        ]
        results = {}
        for name, path, tok in paths:
            st, body, log = _trace_search_requests(path, token=tok)
            self.assertEqual(st, 200, (name, body))
            results[name] = _count_handler_vs_total(log)
        return results

    def test_02_empty_results_and_empty_database_zero_id_guards(self):
        # Empty DB (0 users/posts/communities/campuses/reactions): batch helpers must NOT execute IN ()
        self._reset_and_seed(1, 0, 0, 0)
        for path in ("/api/search?type=all", "/api/search?q=nomatch999&type=all", "/api/search?type=people&q="):
            st, body, log = _trace_search_requests(path, token="tok_v")
            self.assertEqual(st, 200, body)
            h_cnt, _a_cnt, _tot = _count_handler_vs_total(log)
            self.assertLessEqual(h_cnt, 11)
            self.assertFalse(any("friendships" in s for s in log), log)
            self.assertFalse(any("FROM reactions" in s for s in log), log)
            self.assertFalse(any("FROM community_members" in s for s in log), log)

        # Populated DB, zero-matching query -> 0 friendships / reactions / role / campus post queries
        self._reset_and_seed(10, 10, 5, 20)
        st, body, log = _trace_search_requests("/api/search?q=zzzz_unmatched_token_42&type=all", token="tok_v")
        self.assertEqual(st, 200)
        self.assertEqual(body["people"], [])
        self.assertEqual(body["communities"], [])
        self.assertEqual(body["campuses"], [])
        self.assertEqual(body["moments"], [])
        self.assertFalse(any("FROM friendships" in s for s in log), log)
        self.assertFalse(any("FROM reactions" in s for s in log), log)
        self.assertFalse(any("FROM community_members" in s for s in log), log)
        self.assertFalse(any("AND campus IN" in s for s in log), log)

    def test_03_helper_unit_guards_and_caption_hashtag_filter(self):
        conn = sqlite3.connect(self._db_path)
        calls = []
        conn.set_trace_callback(lambda s: calls.append(s))
        cur = conn.cursor()

        self.assertEqual(server._batch_count_public_posts_by_campus(cur, []), {})
        self.assertEqual(server._batch_count_public_posts_by_campus(cur, [None]), {})
        self.assertEqual(server._batch_load_friendship_statuses(cur, "", ["u_1"]), {})
        self.assertEqual(server._batch_load_friendship_statuses(cur, "u_0", []), {})
        self.assertEqual(server._batch_load_friendship_statuses(cur, "u_0", [None, ""]), {})
        self.assertEqual(server._batch_search_community_roles(cur, [], "u_0"), {})
        self.assertEqual(server._batch_search_community_roles(cur, [{"id": "c_1"}], ""), {})
        self.assertEqual(server._batch_search_community_roles(cur, [{"name": "NoId"}], "u_0"), {})
        self.assertEqual(server._batch_load_moment_reactions(cur, []), {})
        self.assertEqual(server._batch_load_moment_reactions(cur, [None, ""]), {})
        self.assertEqual(calls, [], f"Zero-ID guards executed SQL: {calls}")
        conn.close()

        # Verify caption LIKE '%#%' query predicate is present so non-hashtag captions are not transferred
        self._reset_and_seed(5, 2, 2, 10, with_hashtags=False)
        st, body, log = _trace_search_requests("/api/search?type=all", token=None)
        self.assertEqual(st, 200)
        self.assertTrue(any("caption LIKE ?" in s for s in log), log)
        self.assertEqual(body["frequencies"], [{"number": "01", "tag": "#CAMPUS", "postsCount": 10}])


class SearchSemanticParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_search_parity_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        cls._orig_env = server.ENVIRONMENT
        cls._db_path = os.path.join(cls._tmpdir, "parity.db")
        server.DATABASE_URL = ""
        server.DB_FILE = cls._db_path
        server.ENVIRONMENT = "development"
        server.init_db()

    @classmethod
    def tearDownClass(cls):
        server.DB_FILE = cls._orig_db
        server.DATABASE_URL = cls._orig_url
        server.ENVIRONMENT = cls._orig_env
        shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def _wipe(self):
        conn = sqlite3.connect(self._db_path)
        for tbl in (
            "reactions", "friendships", "blocks", "community_members",
            "community_suspensions", "posts", "communities", "campuses",
            "sessions", "users",
        ):
            conn.execute(f"DELETE FROM {tbl}")
        conn.commit()
        conn.close()

    def _seed_comprehensive_fixture(self, *, empty_sectors=False, with_hashtags=True):
        self._wipe()
        now = datetime.now()
        future = (now + timedelta(days=1)).isoformat()
        conn = sqlite3.connect(self._db_path)

        users = [
            # id, handle, name, campus, role, streak, profile_visibility
            ("u_viewer", "viewer", "Viewer Self", "Alpha Quad", "student", 99, "public"),
            ("u_exact", "sam", "Zebra Last Alphabetical", "Alpha Quad", "student", 10, "public"),
            ("u_sam_part", "sam_friend", "Alpha First Alphabetical", "Alpha Quad", "student", 50, "public"),
            ("u_sam_pend", "sam_pend", "Sam Pending", "Beta Hub", "student", 40, "public"),
            ("u_sam_dup", "sam_dup", "Sam Duplicate", "Alpha Quad", "student", 45, "public"),
            ("u_sam_rej", "sam_rej", "Sam Rejected", "Beta Hub", "student", 35, "public"),
            ("u_sam_priv", "sam_private", "Sam PrivateProfile", "Alpha Quad", "student", 60, "private"),
            ("u_sam_ban", "sam_banned", "Sam Banned", "Alpha Quad", "banned", 80, "public"),
            ("u_blk_out", "sam_blocked_out", "Sam Blocked Out", "Alpha Quad", "student", 70, "public"),
            ("u_blk_in", "sam_blocked_in", "Sam Blocked In", "Alpha Quad", "student", 70, "public"),
            ("u_anum", "hanum", "Hanum Match", "Gamma Quad", "student", 30, "public"),
            ("u_anam", "hanam", "Hanam Match", "Gamma Quad", "student", 31, "public"),
            ("u_other", "other_owner", "Other Owner", "Beta Hub", "student", 5, "public"),
        ]
        conn.executemany(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, streak_count, bio, profile_visibility) "
            "VALUES (?, ?, ?, ?, 'h', 's', ?, ?, ?, 'bio', ?)",
            [(u[0], f"{u[1]}@t.local", u[1], u[2], u[3], u[4], u[5], u[6]) for u in users],
        )
        conn.execute(
            "INSERT INTO sessions (id, token, user_id, expires_at, created_at) VALUES ('s_view', 'tok_view', 'u_viewer', ?, ?)",
            (future, now.isoformat()),
        )

        # Friendships covering directions, precedence, duplicate rows, unknown status
        friendships = [
            # 1. Bidirectional reverse accepted (u_exact -> u_viewer)
            ("f1", "u_exact", "u_viewer", "accepted"),
            # 2. Reverse pending (u_sam_pend -> u_viewer)
            ("f2", "u_sam_pend", "u_viewer", "pending"),
            # 3. Duplicate directional rows: forward pending AND reverse connected -> must win 'connected'
            ("f3a", "u_viewer", "u_sam_dup", "pending"),
            ("f3b", "u_sam_dup", "u_viewer", "connected"),
            # 4. Pending + rejected -> pending must win ('requested')
            ("f4a", "u_viewer", "u_sam_part", "declined"),
            ("f4b", "u_sam_part", "u_viewer", "pending"),
            # 5. Rejected only -> 'connect'
            ("f5", "u_viewer", "u_sam_rej", "rejected"),
        ]
        conn.executemany(
            "INSERT INTO friendships (id, user_id, friend_id, status) VALUES (?, ?, ?, ?)",
            friendships,
        )

        # Bidirectional blocks
        conn.executemany(
            "INSERT INTO blocks (id, user_id, blocked_user_id) VALUES (?, ?, ?)",
            [
                ("b1", "u_viewer", "u_blk_out"),
                ("b2", "u_blk_in", "u_viewer"),
            ],
        )

        # Campuses
        conn.executemany(
            "INSERT INTO campuses (id, name, city, state, country, verified) VALUES (?, ?, ?, 'DL', 'India', ?)",
            [
                ("camp_a", "Alpha Quad", "Delhi", 1),
                ("camp_b", "Beta Hub", "Mumbai", 1),
                ("camp_z", "Zero Posts Campus", "Pune", 0),
            ],
        )

        # Communities covering roles, null/left/pending/rejected, private, closed, moderated, ID & case-insensitive name suspensions, suspended creators
        communities = [
            # id, name, type, visibility, creator_id, status, moderation_status, members_count
            ("c_owned", "Match Owned Place", "Place", "public", "u_viewer", "active", "active", 900),
            ("c_admin", "Match Admin Club", "Interest", "public", "u_other", "active", "active", 850),
            ("c_mod", "Match Moderator Club", "Interest", "public", "u_other", "active", "active", 800),
            ("c_null", "Match NullStatus Club", "Interest", "public", "u_other", None, None, 750),
            ("c_pend", "Match Pending Club", "Interest", "public", "u_other", "active", "active", 700),
            ("c_rej", "Match Rejected Club", "Interest", "public", "u_other", "active", "active", 650),
            ("c_left", "Match Left Club", "Interest", "public", "u_other", "active", "active", 600),
            ("c_susp_id", "Match SuspById Club", "Interest", "public", "u_other", "active", "active", 550),
            ("c_susp_nm", "Match SuspByName Club", "Interest", "public", "u_other", "active", "active", 500),
            ("c_susp_own", "Match Suspended Creator Place", "Place", "public", "u_viewer", "active", "active", 450),
            ("c_priv", "Match Secret Private Club", "Interest", "private", "u_viewer", "active", "active", 999),
            ("c_closed", "Match Closed Club", "Place", "public", "u_other", " closed ", "active", 998),
            ("c_hidden", "Match Hidden Club", "Interest", "public", "u_other", "active", " Hidden ", 997),
            ("c_removed", "Match Removed Club", "Interest", "public", "u_other", "active", "REMOVED", 996),
            ("c_susp_mod", "Match ModSuspended Place", "Place", "public", "u_other", "active", " suspended ", 995),
            ("c_arch", "Match Archived Place", "Place", "public", "u_other", "active", "ARCHIVED", 994),
        ]
        conn.executemany(
            "INSERT INTO communities (id, name, type, description, city, creator_id, creator_handle, visibility, status, moderation_status, members_count) "
            "VALUES (?, ?, ?, 'Match community desc', 'Delhi', ?, 'other_owner', ?, ?, ?, ?)",
            [(c[0], c[1], c[2], c[4], c[3], c[5], c[6], c[7]) for c in communities],
        )

        members = [
            ("c_admin", "u_viewer", "admin", "active"),
            ("c_mod", "u_viewer", "moderator", " Active "),
            ("c_null", "u_viewer", "member", None),
            ("c_pend", "u_viewer", "member", "pending"),
            ("c_rej", "u_viewer", "member", "rejected"),
            ("c_left", "u_viewer", "member", "left"),
            ("c_susp_id", "u_viewer", "member", "active"),
            ("c_susp_nm", "u_viewer", "member", "active"),
        ]
        conn.executemany(
            "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, ?, ?, ?)",
            members,
        )
        conn.executemany(
            "INSERT INTO community_suspensions (id, community_id, user_id, reason) VALUES (?, ?, 'u_viewer', 'test')",
            [
                ("s_id", "c_susp_id"),
                ("s_nm", "  match suspbyname club  "),
                ("s_own", "c_susp_own"),
            ],
        )

        if not empty_sectors:
            posts = [
                # id, user_id, author_handle, campus, city, caption, is_private, mod_status, coords, lat, lon, acc, ts_offset_m
                ("p_sam_1", "u_exact", "sam", "Alpha Quad", "Delhi",
                 "Sunset match #Cafe #cafe!" if with_hashtags else "Sunset match without hash", 0, "active", "28.61,77.20", 28.61, 77.20, 12.0, 1),
                ("p_sam_2", "u_exact", "sam", "Alpha Quad", "Delhi",
                 "Quiet # #\t#Study\n#study" if with_hashtags else "Quiet post sam", 0, "active", "19.07,72.87", 19.07, 72.87, 10.0, 2),
                ("p_empty_react", "u_sam_part", "sam_friend", "Beta Hub", "Mumbai",
                 "Zero reactions sam match", 0, "active", "12.97,77.59", 12.97, 77.59, 8.0, 3),
                ("p_priv", "u_exact", "sam", "Alpha Quad", "Delhi",
                 "Secret sam #hidden_tag", 1, "active", "1.1,2.2", 1.1, 2.2, 5.0, 4),
                ("p_rem", "u_exact", "sam", "Alpha Quad", "Delhi",
                 "Removed sam #removed_tag", 0, "removed", "3.3,4.4", 3.3, 4.4, 5.0, 5),
                ("p_blk_out", "u_blk_out", "sam_blocked_out", "Alpha Quad", "Delhi",
                 "Blocked out sam moment", 0, "active", "", None, None, None, 6),
                ("p_blk_in", "u_blk_in", "sam_blocked_in", "Beta Hub", "Mumbai",
                 "Blocked in sam moment", 0, "active", "", None, None, None, 7),
                ("p_anum", "u_anum", "hanum", "Gamma Quad", "Pune",
                 "Anam anum moment", 0, "active", "", None, None, None, 8),
            ]
            conn.executemany(
                "INSERT INTO posts (id, user_id, author_name, author_handle, campus, location_city, main_img, pip_img, caption, "
                "circle, region, is_private, moderation_status, location_coords, location_lat, location_lon, location_accuracy, created_at) "
                "VALUES (?, ?, 'Author', ?, ?, ?, 'm.jpg', 'p.jpg', ?, 'campus', 'all', ?, ?, ?, ?, ?, ?, ?)",
                [
                    (p[0], p[1], p[2], p[3], p[4], p[5], p[6], p[7], p[8], p[9], p[10], p[11], (now - timedelta(minutes=p[12])).isoformat())
                    for p in posts
                ],
            )
            reactions = [
                ("rx1", "p_sam_1", "u_viewer", "🔥"),
                ("rx2", "p_sam_1", "u_exact", "🔥"),
                ("rx3", "p_sam_1", "u_other", "⚡"),
                ("rx4", "p_sam_2", "u_viewer", "❤️"),
            ]
            conn.executemany(
                "INSERT INTO reactions (id, post_id, user_id, emoji) VALUES (?, ?, ?, ?)",
                reactions,
            )
        conn.commit()
        conn.close()

    def _assert_parity(self, path, raw_q, type_param, token="tok_view", viewer_id="u_viewer"):
        st, got = _http_get_search(path, token=token)
        self.assertEqual(st, 200, (path, got))
        expected = _legacy_search_reference(self._db_path, raw_q=raw_q, type_param=type_param, viewer_id=viewer_id)
        # Normalize timeAgo to avoid clock-second boundary flakes; keep timeAgo presence verified separately
        for m_list in (got.get("moments", []), expected.get("moments", [])):
            for m in m_list:
                self.assertIn("timeAgo", m)
                m["timeAgo"] = "__TIME_AGO__"
        # For non-empty q, q-based Moments eliminates SQLite's duplicate-column shadowing so SQLite matches PG
        # (COALESCE(u.name, p.author_name)); verify keys + authoritative author_name explicitly before full equality.
        if got.get("query") and got.get("moments"):
            conn = sqlite3.connect(self._db_path)
            auth_rows = dict(conn.execute(
                "SELECT p.id, COALESCE(u.name, p.author_name) FROM posts p LEFT JOIN users u ON p.user_id = u.id"
            ).fetchall())
            conn.close()
            self.assertEqual(len(got["moments"]), len(expected["moments"]))
            for gm, em in zip(got["moments"], expected["moments"]):
                self.assertEqual(set(gm.keys()), set(em.keys()))
                self.assertEqual(gm["id"], em["id"])
                self.assertEqual(gm["author_name"], auth_rows[gm["id"]])
                em["author_name"] = auth_rows[em["id"]]
        self.assertEqual(got, expected, f"Mismatch on {path} (token={bool(token)})")
        return got

    def test_01_full_json_parity_all_queries_and_invariants(self):
        self._seed_comprehensive_fixture(empty_sectors=False, with_hashtags=True)

        # Empty query & all types (authed + anon)
        self._assert_parity("/api/search?type=all", "", "all", token="tok_view", viewer_id="u_viewer")
        self._assert_parity("/api/search?type=all", "", "all", token=None, viewer_id="")

        # Exact handle / @ normalization / whitespace / case folding / ranking
        res_sam = self._assert_parity("/api/search?q=sam&type=all", "sam", "all")
        self._assert_parity("/api/search?q=%40sam&type=all", "@sam", "all")
        self._assert_parity("/api/search?q=%20%20%40%20SAM%20&type=all", "  @ SAM ", "all")
        # Exact handle 'sam' first, private profile still discoverable, banned/blocked excluded
        handles = [p["handle"] for p in res_sam["people"]]
        self.assertEqual(handles[0], "sam")
        self.assertIn("sam_private", handles)
        for bad_h in ("sam_banned", "sam_blocked_out", "sam_blocked_in"):
            self.assertNotIn(bad_h, handles)
        # Friendships directions & precedence
        by_handle = {p["handle"]: p for p in res_sam["people"]}
        self.assertEqual(by_handle["sam"]["connection_status"], "connected")
        self.assertEqual(by_handle["sam_dup"]["connection_status"], "connected")
        self.assertEqual(by_handle["sam_friend"]["connection_status"], "requested")
        self.assertEqual(by_handle["sam_pend"]["connection_status"], "requested")
        self.assertEqual(by_handle["sam_rej"]["connection_status"], "connect")

        # Communities roles, NULL/inactive statuses, and ID + case-insensitive name + creator suspensions
        res_comm = self._assert_parity("/api/search?q=Match&type=all", "Match", "all")
        c_map = {c["id"]: c for c in res_comm["communities"]}
        self.assertTrue(c_map["c_owned"]["is_joined"])
        self.assertTrue(c_map["c_admin"]["is_joined"])
        self.assertTrue(c_map["c_mod"]["is_joined"])
        self.assertTrue(c_map["c_null"]["is_joined"])
        self.assertFalse(c_map["c_pend"]["is_joined"])
        self.assertFalse(c_map["c_rej"]["is_joined"])
        self.assertFalse(c_map["c_left"]["is_joined"])
        self.assertFalse(c_map["c_susp_id"]["is_joined"])
        self.assertFalse(c_map["c_susp_nm"]["is_joined"])
        self.assertFalse(c_map["c_susp_own"]["is_joined"])
        for excl in ("c_priv", "c_closed", "c_hidden", "c_removed", "c_susp_mod", "c_arch"):
            self.assertNotIn(excl, c_map)

        # Private location stripped, blocks/private/removed excluded, empty & multiple reactions
        res_mom = self._assert_parity("/api/search?q=sam&type=moments", "sam", "moments")
        m_ids = {m["id"] for m in res_mom["moments"]}
        self.assertIn("p_sam_1", m_ids)
        self.assertIn("p_empty_react", m_ids)
        for bad_m in ("p_priv", "p_rem", "p_blk_out", "p_blk_in"):
            self.assertNotIn(bad_m, m_ids)
        m_map = {m["id"]: m for m in res_mom["moments"]}
        self.assertEqual(m_map["p_sam_1"]["realmojis"], {"🔥": 2, "⚡": 1})
        self.assertEqual(m_map["p_empty_react"]["realmojis"], {})
        raw_json = json.dumps(res_mom)
        for priv_key in ("location_coords", "location_lat", "location_lon", "location_accuracy", "28.61", "77.20"):
            self.assertNotIn(priv_key, raw_json)

        # Hashtag case normalization & q_alt anum/anam swap & campuses/places & unknown types
        self.assertEqual(res_sam["frequencies"][0], {"number": "01", "tag": "#STUDY", "postsCount": 2})
        self._assert_parity("/api/search?q=hanum&type=people", "hanum", "people")
        self._assert_parity("/api/search?type=campuses&q=Quad", "Quad", "campuses")
        self._assert_parity("/api/search?type=places&q=Alpha", "Alpha", "places")
        self._assert_parity("/api/search?type=unknown_type&q=", "", "unknown_type")
        self._assert_parity("/api/search?type=unknown_type&q=sam", "sam", "unknown_type")
        self._assert_parity("/api/search?q=" + ("a" * 95) + "&type=all", "a" * 95, "all")
        self._assert_parity("/api/search?q=%25_%25&type=all", "%_%", "all")

    def test_02_empty_hashtags_and_empty_sectors_place_fallback_parity(self):
        # 1. Posts exist with NO hashtags -> #CAMPUS fallback with exact public post count
        self._seed_comprehensive_fixture(empty_sectors=False, with_hashtags=False)
        res_no_tags = self._assert_parity("/api/search?type=all", "", "all")
        self.assertEqual(res_no_tags["frequencies"][0]["tag"], "#CAMPUS")

        # 2. Zero posts -> sectors falls back to eligible Place communities + batched 0 counts
        self._seed_comprehensive_fixture(empty_sectors=True, with_hashtags=False)
        res_empty_sec = self._assert_parity("/api/search?type=all", "", "all")
        sector_names = {s["name"] for s in res_empty_sec["sectors"]}
        self.assertIn("MATCH OWNED PLACE", sector_names)
        self.assertNotIn("MATCH CLOSED CLUB", sector_names)
        self.assertNotIn("MATCH ARCHIVED PLACE", sector_names)
        self.assertEqual(res_empty_sec["frequencies"], [{"number": "01", "tag": "#CAMPUS", "postsCount": 0}])

    def test_03_places_beyond_top_six_sectors_and_moments_over_thirty_parity(self):
        self._wipe()
        now = datetime.now()
        future = (now + timedelta(days=1)).isoformat()
        conn = sqlite3.connect(self._db_path)

        users = [
            ("u_view", "viewer", "Viewer User", "Beyond Campus 0", "student", 10, "public"),
            ("u_auth", "match_author", "Live Users Name", "Beyond Campus 1", "student", 20, "public"),
            ("u_blk", "match_blocked", "Blocked Author", "Beyond Campus 2", "student", 5, "public"),
        ]
        conn.executemany(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, streak_count, bio, profile_visibility) "
            "VALUES (?, ?, ?, ?, 'h', 's', ?, ?, ?, 'bio', ?)",
            [(u[0], f"{u[1]}@t.local", u[1], u[2], u[3], u[4], u[5], u[6]) for u in users],
        )
        conn.execute(
            "INSERT INTO sessions (id, token, user_id, expires_at, created_at) VALUES ('sv3', 'tok_v3', 'u_view', ?, ?)",
            (future, now.isoformat()),
        )
        conn.execute("INSERT INTO blocks (id, user_id, blocked_user_id) VALUES ('blk3', 'u_view', 'u_blk')")

        posts_rows = []
        # 8 campuses: Campus 0..5 take top-6 sectors (9 down to 4 posts); Campus 6 (2 posts) & Campus 7 (1 post) fall outside top-6.
        minute_cursor = 100
        for ci in range(8):
            cnt = 9 - ci if ci < 6 else (2 if ci == 6 else 1)
            for j in range(cnt):
                posts_rows.append((
                    f"pc_{ci}_{j}", "u_auth", "Stale Post Name", "match_author",
                    f"Beyond Campus {ci}", "Indore", f"Sector fill {ci} {j}", 0, "active",
                    (now - timedelta(minutes=minute_cursor)).isoformat(),
                ))
                minute_cursor += 1

        # 36 newer matching moments across caption (#TagMatch), campus, location_city, author_handle, plus missing user & excluded rows
        for k in range(36):
            minute_cursor = k + 1
            if k == 0:
                uid, handle, camp, city, cap, priv, mod = ("u_blk", "match_blocked", "Other", "Jaipur", "Blocked matchmoment", 0, "active")
            elif k == 1:
                uid, handle, camp, city, cap, priv, mod = ("u_auth", "match_author", "Other", "Jaipur", "Private matchmoment", 1, "active")
            elif k == 2:
                uid, handle, camp, city, cap, priv, mod = ("u_auth", "match_author", "Other", "Jaipur", "Removed matchmoment", 0, "removed")
            elif k == 3:
                uid, handle, camp, city, cap, priv, mod = ("ghost_user_missing", "ghost_h", "Other", "Jaipur", "Ghost matchmoment", 0, "active")
            elif k % 4 == 0:
                uid, handle, camp, city, cap, priv, mod = ("u_auth", "other_h", "Other", "Jaipur", f"Cap #MatchMoment {k}", 0, "active")
            elif k % 4 == 1:
                uid, handle, camp, city, cap, priv, mod = ("u_auth", "other_h", "MatchMoment Quad", "Jaipur", f"Campus hit {k}", 0, "active")
            elif k % 4 == 2:
                uid, handle, camp, city, cap, priv, mod = ("u_auth", "other_h", "Other", "MatchMoment City", f"City hit {k}", 0, "active")
            else:
                uid, handle, camp, city, cap, priv, mod = ("u_auth", "matchmoment_h", "Other", "Jaipur", f"Handle hit {k}", 0, "active")
            posts_rows.append((
                f"pm_{k}", uid, "Stale Snapshot", handle, camp, city, cap, priv, mod,
                (now - timedelta(minutes=minute_cursor)).isoformat(),
            ))

        conn.executemany(
            "INSERT INTO posts (id, user_id, author_name, author_handle, campus, location_city, main_img, pip_img, caption, is_private, moderation_status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'm.jpg', 'p.jpg', ?, ?, ?, ?)",
            posts_rows,
        )
        conn.execute("INSERT INTO reactions (id, post_id, user_id, emoji) VALUES ('rx3_1', 'pm_4', 'u_view', '🔥')")
        conn.commit()
        conn.close()

        res_places_all = self._assert_parity("/api/search?q=beyond%20campus&type=all", "beyond campus", "all", token="tok_v3", viewer_id="u_view")
        res_places_only = self._assert_parity("/api/search?q=beyond%20campus&type=places", "beyond campus", "places", token="tok_v3", viewer_id="u_view")
        places_by_name = {p["name"]: p for p in res_places_only["places"]}
        self.assertEqual(len(res_places_all["sectors"]), 6)
        self.assertEqual(places_by_name["BEYOND CAMPUS 6"]["momentsCount"], 2)
        self.assertEqual(places_by_name["BEYOND CAMPUS 7"]["momentsCount"], 1)

        self._assert_parity("/api/search?q=beyond%20campus%207&type=places", "beyond campus 7", "places", token="tok_v3", viewer_id="u_view")
        res_empty = self._assert_parity("/api/search?q=nomatch_place_xyz&type=places", "nomatch_place_xyz", "places", token="tok_v3", viewer_id="u_view")
        self.assertEqual(res_empty["places"], [])

        res_mom = self._assert_parity("/api/search?q=matchmoment&type=moments", "matchmoment", "moments", token="tok_v3", viewer_id="u_view")
        self._assert_parity("/api/search?q=%23matchmoment&type=all", "#matchmoment", "all", token="tok_v3", viewer_id="u_view")
        mom_by_id = {m["id"]: m for m in res_mom["moments"]}
        # 33 non-private non-removed rows match -> SQL LIMIT 30 cuts at pm_31 (because pm_0 is blocked after LIMIT), => 29 rows
        self.assertEqual(len(res_mom["moments"]), 29)
        self.assertEqual(mom_by_id["pm_4"]["author_name"], "Live Users Name")
        self.assertEqual(mom_by_id["pm_4"]["author_handle"], "other_h")
        self.assertEqual(mom_by_id["pm_4"]["realmojis"], {"🔥": 1})
        self.assertEqual(mom_by_id["pm_3"]["author_name"], "Stale Snapshot")
        for excl in ("pm_0", "pm_1", "pm_2", "pm_32", "pm_33", "pm_34", "pm_35"):
            self.assertNotIn(excl, mom_by_id)


class SearchPostgresWrapperAndClusterTests(unittest.TestCase):
    """Validates PostgresCursorWrapper translation AND runs against a real isolated PostgreSQL 16 cluster if installed."""

    _tmp_base = None
    _pgdata = None
    _sock_dir = None
    _log_file = None
    _pg_ctl = None
    _dsn = None
    _orig_state = None

    @classmethod
    def _cleanup_pg(cls):
        pool = getattr(server, "_PG_POOL", None)
        if pool is not None:
            try:
                pool.close_all()
            except Exception:
                pass
        server._PG_POOL = None
        server._PG_POOL_DSN = None
        if cls._orig_state is not None:
            server.DATABASE_URL, server.ENVIRONMENT, server.DB_FILE = cls._orig_state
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
        if cls._tmp_base and os.path.isdir(cls._tmp_base):
            shutil.rmtree(cls._tmp_base, ignore_errors=True)
        cls._tmp_base = None

    def test_01_postgres_cursor_wrapper_translation_for_new_queries(self):
        executed = []

        class _FakeRawCursor:
            def __init__(self):
                self.description = None
                self._rows = []

            def execute(self, sql, params=None):
                executed.append((sql, params))
                lower = sql.lower()
                if "from posts" in lower and "node_cnt" in lower:
                    self.description = [("node_cnt",), ("total_real_posts",), ("user_cnt",)]
                    self._rows = [(2, 5, 4)]
                elif "from friendships" in lower:
                    self.description = [("user_id",), ("friend_id",), ("status",)]
                    self._rows = [("u_0", "u_1", "accepted"), ("u_2", "u_0", "pending")]
                elif "from community_suspensions" in lower:
                    self.description = [("community_id",)]
                    self._rows = [("Susp Name",)]
                elif "from community_members" in lower:
                    self.description = [("community_id",), ("role",), ("status",)]
                    self._rows = [("c_1", "admin", "active"), ("c_2", "member", None), ("c_3", "member", "left")]
                elif "from reactions" in lower:
                    self.description = [("post_id",), ("emoji",), ("cnt",)]
                    self._rows = [("p_1", "🔥", 3)]
                elif "group by campus" in lower:
                    if "moments_count" in lower:
                        self.description = [("name",), ("moments_count",)]
                        self._rows = [("North Extra", 4)]
                    else:
                        self.description = [("campus",), ("cnt",)]
                        self._rows = [("North", 7)]
                elif "from (" in lower and "left join users u" in lower:
                    self.description = [
                        ("id",), ("user_id",), ("stored_author_name",), ("joined_author_name",),
                        ("author_handle",),
                    ]
                    self._rows = [("p_sub_1", "u_1", "Stored Name", "Sub Author", "sub_handle")]
                else:
                    self.description = []
                    self._rows = []

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def fetchall(self):
                return list(self._rows)

        cur = server.PostgresCursorWrapper(_FakeRawCursor())
        self.assertEqual(server._batch_count_public_posts_by_campus(cur, ["North", "South"]), {"North": 7, "South": 0})
        self.assertEqual(server._batch_load_friendship_statuses(cur, "u_0", ["u_1", "u_2", "u_3"]),
                         {"u_1": "connected", "u_2": "requested", "u_3": "connect"})
        roles = server._batch_search_community_roles(
            cur,
            [
                {"id": "c_1", "name": "C1", "creator_id": "x"},
                {"id": "c_2", "name": "C2", "creator_id": "x"},
                {"id": "c_3", "name": "C3", "creator_id": "x"},
                {"id": "c_4", "name": "susp name", "creator_id": "u_0"},
                {"id": "c_5", "name": "Owned", "creator_id": "u_0"},
            ],
            "u_0",
        )
        self.assertEqual(roles, {"c_1": "admin", "c_2": "member", "c_3": None, "c_4": None, "c_5": "owner"})
        self.assertEqual(server._batch_load_moment_reactions(cur, ["p_1", "p_2"]), {"p_1": {"🔥": 3}, "p_2": {}})

        # Also check scalar aggregate + LIKE '%#%' + Places moments_count + Moments subquery ?->%s translation
        cur.execute("SELECT caption FROM posts WHERE is_private = 0 AND moderation_status != 'removed' AND caption IS NOT NULL AND caption LIKE ?", ("%#%",))
        cur.execute("SELECT COUNT(DISTINCT user_id) AS node_cnt, COUNT(*) AS total_real_posts, (SELECT COUNT(*) FROM users WHERE role != 'banned') AS user_cnt FROM posts WHERE is_private = 0")
        cur.execute(
            "SELECT campus as name, COUNT(*) as moments_count FROM posts "
            "WHERE is_private = 0 AND moderation_status != 'removed' AND LOWER(campus) LIKE ? GROUP BY campus",
            ("%north%",),
        )
        placed_row = cur.fetchone()
        self.assertEqual(int(placed_row["moments_count"] or 0), 4)
        cur.execute(
            "SELECT p.id, p.user_id, p.author_name AS stored_author_name, "
            "u.name AS joined_author_name, p.author_handle FROM ("
            "SELECT id, user_id, author_name, author_handle FROM posts WHERE is_private = 0 AND moderation_status != 'removed' AND ("
            "LOWER(caption) LIKE ? OR LOWER(campus) LIKE ? OR LOWER(location_city) LIKE ? OR LOWER(author_handle) LIKE ?"
            ") ORDER BY created_at DESC LIMIT 30"
            ") p LEFT JOIN users u ON p.user_id = u.id ORDER BY p.created_at DESC",
            ("%q%", "%q%", "%q%", "%q%"),
        )
        sub_desc = [col[0] for col in cur.raw_cursor.description]
        self.assertEqual(len(sub_desc), len(set(sub_desc)))
        self.assertNotIn("author_name", sub_desc)
        sub_row = cur.fetchone()
        self.assertEqual(sub_row["stored_author_name"], "Stored Name")
        self.assertEqual(sub_row["joined_author_name"], "Sub Author")
        self.assertEqual(sub_row["author_handle"], "sub_handle")
        for pg_sql, params in executed:
            self.assertNotIn("?", pg_sql)
            self.assertNotIn("IN ()", pg_sql)
            if params is not None:
                self.assertEqual(pg_sql.count("%s"), len(params), (pg_sql, params))

    def test_02_real_postgres16_end_to_end_search_optimization(self):
        try:
            import psycopg2
        except Exception as exc:
            self.skipTest(f"psycopg2 unavailable: {exc}")
        initdb = shutil.which("initdb") or "/opt/homebrew/bin/initdb"
        pg_ctl = shutil.which("pg_ctl") or "/opt/homebrew/bin/pg_ctl"
        if not (os.path.isfile(initdb) and os.path.isfile(pg_ctl)):
            self.skipTest("PostgreSQL binaries (initdb/pg_ctl) unavailable")

        self.__class__._orig_state = (server.DATABASE_URL, server.ENVIRONMENT, server.DB_FILE)
        self.addCleanup(self.__class__._cleanup_pg)

        tmp_base = tempfile.mkdtemp(prefix="kandid_search_pg_")
        self.__class__._tmp_base = tmp_base
        self.__class__._pgdata = os.path.join(tmp_base, "pgdata")
        self.__class__._sock_dir = os.path.join(tmp_base, "sock")
        self.__class__._log_file = os.path.join(tmp_base, "postgres.log")
        self.__class__._pg_ctl = pg_ctl
        os.makedirs(self._sock_dir, exist_ok=True)

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]

        subprocess.run(
            [initdb, "-D", self._pgdata, "-U", "postgres", "-A", "trust", "--encoding=UTF8", "--no-locale"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        pg_opts = f"-k {self._sock_dir} -h '' -p {port} -F"
        subprocess.run(
            [pg_ctl, "-D", self._pgdata, "-l", self._log_file, "-o", pg_opts, "-w", "start"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        dsn = f"postgresql://postgres:@/postgres?host={self._sock_dir}&port={port}"
        server._PG_POOL = None
        server._PG_POOL_DSN = None
        server.DATABASE_URL = dsn
        server.ENVIRONMENT = "production"
        server.init_db()

        conn = server.get_db()
        cur = conn.cursor()
        now = datetime.now()
        future = (now + timedelta(days=1)).isoformat()
        cur.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, streak_count) "
            "VALUES ('pg_u0', 'pg0@t.local', 'pg_viewer', 'PG Viewer', 'h', 's', 'PG Campus', 'student', 10)"
        )
        cur.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, streak_count) "
            "VALUES ('pg_u1', 'pg1@t.local', 'pg_sam', 'PG Sam', 'h', 's', 'PG Campus', 'student', 20)"
        )
        cur.execute(
            "INSERT INTO sessions (id, token, user_id, expires_at, created_at) "
            "VALUES ('pg_s0', 'tok_pg', 'pg_u0', ?, ?)",
            (future, now.isoformat()),
        )
        cur.execute("INSERT INTO friendships (id, user_id, friend_id, status) VALUES ('pg_f1', 'pg_u1', 'pg_u0', 'accepted')")
        cur.execute(
            "INSERT INTO communities (id, name, type, description, city, creator_id, visibility, status, moderation_status, members_count) "
            "VALUES ('pg_c1', 'PG Match Club', 'Interest', 'desc', 'Delhi', 'pg_u1', 'public', 'active', 'active', 50)"
        )
        cur.execute(
            "INSERT INTO communities (id, name, type, description, city, creator_id, visibility, status, moderation_status, members_count) "
            "VALUES ('pg_c2', 'PG Suspended Name', 'Interest', 'desc', 'Delhi', 'pg_u0', 'public', 'active', 'active', 40)"
        )
        cur.execute("INSERT INTO community_members (community_id, user_id, role, status) VALUES ('pg_c1', 'pg_u0', 'member', NULL)")
        cur.execute("INSERT INTO community_suspensions (id, community_id, user_id) VALUES ('pg_sp', 'pg suspended name', 'pg_u0')")
        cur.execute("INSERT INTO campuses (id, name, city, state, country, verified) VALUES ('pg_camp', 'PG Campus', 'Delhi', 'DL', 'India', 1)")
        cur.execute("DELETE FROM communities WHERE id LIKE 'comm_%'")
        cur.execute("INSERT INTO communities (id, name, type, description, city, creator_id, visibility, status, moderation_status, members_count) VALUES ('pg_c3', 'PG Fallback Place', 'Place', 'desc', 'Delhi', 'pg_u1', 'public', 'active', 'active', 10)")
        cur.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, campus, main_img, pip_img, caption, is_private, moderation_status, created_at) "
            "VALUES ('pg_p1', 'pg_u1', 'PG Sam', 'pg_sam', 'PG Campus', 'm.jpg', 'p.jpg', 'Match #PgTag!', 0, 'active', ?)",
            (now.isoformat(),),
        )
        cur.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, campus, main_img, pip_img, caption, is_private, moderation_status, created_at) "
            "VALUES ('pg_p2', 'pg_u1', 'PG Sam', 'pg_sam', 'PG Campus', 'm.jpg', 'p.jpg', 'Match no reactions', 0, 'active', ?)",
            ((now - timedelta(minutes=1)).isoformat(),),
        )
        cur.execute("INSERT INTO reactions (id, post_id, user_id, emoji) VALUES ('pg_r1', 'pg_p1', 'pg_u0', '🔥')")
        conn.commit()
        conn.close()

        for path in (
            "/api/search?type=all",
            "/api/search?q=pg&type=all",
            "/api/search?type=people&q=pg",
            "/api/search?q=nomatch_xyz&type=all",
        ):
            st, data = _http_get_search(path, token="tok_pg")
            self.assertEqual(st, 200, (path, data))
            if "q=pg" in path:
                by_h = {p["handle"]: p for p in data["people"]}
                self.assertTrue(by_h["pg_sam"]["is_connected"])
            if path == "/api/search?q=pg&type=all":
                c_map = {c["id"]: c for c in data["communities"]}
                self.assertTrue(c_map["pg_c1"]["is_joined"])
                self.assertFalse(c_map["pg_c2"]["is_joined"])
                self.assertEqual(data["campuses"][0]["moments_count"], 2)
                m_map = {m["id"]: m for m in data["moments"]}
                self.assertEqual(m_map["pg_p1"]["realmojis"], {"🔥": 1})
                self.assertEqual(m_map["pg_p2"]["realmojis"], {})
                self.assertEqual(data["frequencies"][0]["tag"], "#PGTAG!")

        # Also validate empty-posts PostgreSQL fallback path (empty sectors + #CAMPUS fallback + 0 counts)
        conn2 = server.get_db()
        conn2.cursor().execute("DELETE FROM posts")
        conn2.commit()
        conn2.close()
        st_empty, empty_data = _http_get_search("/api/search?type=all", token="tok_pg")
        self.assertEqual(st_empty, 200, empty_data)
        self.assertEqual(empty_data["frequencies"], [{"number": "01", "tag": "#CAMPUS", "postsCount": 0}])
        self.assertTrue(any(s["name"] == "PG FALLBACK PLACE" and s["momentsCount"] == 0 for s in empty_data["sectors"]))

    def test_03_real_postgres16_places_alias_moments_subquery_and_pg8000(self):
        try:
            import psycopg2
        except Exception as exc:
            self.skipTest(f"psycopg2 unavailable: {exc}")
        initdb = shutil.which("initdb") or "/opt/homebrew/bin/initdb"
        pg_ctl = shutil.which("pg_ctl") or "/opt/homebrew/bin/pg_ctl"
        if not (os.path.isfile(initdb) and os.path.isfile(pg_ctl)):
            self.skipTest("PostgreSQL binaries (initdb/pg_ctl) unavailable")

        self.__class__._orig_state = (server.DATABASE_URL, server.ENVIRONMENT, server.DB_FILE)
        self.addCleanup(self.__class__._cleanup_pg)

        tmp_base = tempfile.mkdtemp(prefix="kandid_search_pg2_")
        self.__class__._tmp_base = tmp_base
        self.__class__._pgdata = os.path.join(tmp_base, "pgdata")
        self.__class__._sock_dir = os.path.join(tmp_base, "sock")
        self.__class__._log_file = os.path.join(tmp_base, "postgres.log")
        self.__class__._pg_ctl = pg_ctl
        os.makedirs(self._sock_dir, exist_ok=True)

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]

        subprocess.run(
            [initdb, "-D", self._pgdata, "-U", "postgres", "-A", "trust", "--encoding=UTF8", "--no-locale"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        pg_opts = f"-k {self._sock_dir} -h 127.0.0.1 -p {port} -F"
        subprocess.run(
            [pg_ctl, "-D", self._pgdata, "-l", self._log_file, "-o", pg_opts, "-w", "start"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        dsn = f"postgresql://postgres:@127.0.0.1:{port}/postgres"
        server._PG_POOL = None
        server._PG_POOL_DSN = None
        server.DATABASE_URL = dsn
        server.ENVIRONMENT = "production"
        server.init_db()

        conn = server.get_db()
        cur = conn.cursor()
        now = datetime.now()
        future = (now + timedelta(days=1)).isoformat()
        cur.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, streak_count) "
            "VALUES ('pg3_u0', 'pg3_0@t.local', 'pg3_viewer', 'PG3 Viewer', 'h', 's', 'Alpha Campus 0', 'student', 10)"
        )
        cur.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, streak_count) "
            "VALUES ('pg3_u1', 'pg3_1@t.local', 'pg3_author', 'Updated PG3 Author', 'h', 's', 'Alpha Campus 1', 'student', 20)"
        )
        cur.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, streak_count) "
            "VALUES ('pg3_u2', 'pg3_2@t.local', 'pg3_second', 'Second PG3 Author', 'h', 's', 'Alpha Campus 3', 'student', 15)"
        )
        cur.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, streak_count) "
            "VALUES ('pg3_blk', 'pg3_b@t.local', 'pg3_blk_h', 'Blocked PG3 User', 'h', 's', 'Alpha Campus 2', 'student', 5)"
        )
        cur.execute(
            "INSERT INTO sessions (id, token, user_id, expires_at, created_at) VALUES ('pg3_s0', 'tok_pg3', 'pg3_u0', ?, ?)",
            (future, now.isoformat()),
        )
        cur.execute("INSERT INTO blocks (id, user_id, blocked_user_id) VALUES ('pg3_b1', 'pg3_u0', 'pg3_blk')")

        # 8 distinct campuses: Alpha Campus 0..5 occupy top-6 sectors (9..4 posts); Alpha Campus 6 (2 posts) and 7 (1 post) fall outside top-6.
        minute_idx = 200
        for ci in range(8):
            cnt = 9 - ci if ci < 6 else (2 if ci == 6 else 1)
            for j in range(cnt):
                cur.execute(
                    "INSERT INTO posts (id, user_id, author_name, author_handle, campus, location_city, main_img, pip_img, caption, is_private, moderation_status, created_at) "
                    "VALUES (?, 'pg3_u1', 'Stale', 'pg3_author', ?, 'Indore', 'm.jpg', 'p.jpg', ?, 0, 'active', ?)",
                    (f"pg3_c_{ci}_{j}", f"Alpha Campus {ci}", f"Sector fill {ci}", (now - timedelta(minutes=minute_idx)).isoformat()),
                )
                minute_idx += 1
        # Private & removed posts on Alpha Campus 7 must NOT be counted
        cur.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, campus, main_img, pip_img, caption, is_private, moderation_status, created_at) "
            "VALUES ('pg3_c7_priv', 'pg3_u1', 'Stale', 'pg3_author', 'Alpha Campus 7', 'm.jpg', 'p.jpg', 'priv', 1, 'active', ?)",
            ((now - timedelta(minutes=300)).isoformat(),),
        )
        cur.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, campus, main_img, pip_img, caption, is_private, moderation_status, created_at) "
            "VALUES ('pg3_c7_rem', 'pg3_u1', 'Stale', 'pg3_author', 'Alpha Campus 7', 'm.jpg', 'p.jpg', 'rem', 0, 'removed', ?)",
            ((now - timedelta(minutes=301)).isoformat(),),
        )

        # 36 newer matching moments for subquery + post-LIMIT users LEFT JOIN verification
        for k in range(36):
            if k == 0:
                uid, cap, priv, mod, camp, city, h = ("pg3_blk", "Blocked findme", 0, "active", "Z", "Indore", "pg3_blk_h")
            elif k == 1:
                uid, cap, priv, mod, camp, city, h = ("pg3_u1", "Private findme", 1, "active", "Z", "Indore", "pg3_author")
            elif k == 2:
                uid, cap, priv, mod, camp, city, h = ("pg3_u1", "Removed findme", 0, "removed", "Z", "Indore", "pg3_author")
            elif k == 3:
                uid, cap, priv, mod, camp, city, h = ("pg3_u2", "Second author findme", 0, "active", "Z", "Indore", "pg3_second")
            elif k % 2 == 0:
                uid, cap, priv, mod, camp, city, h = ("pg3_u1", f"Caption #findme {k}", 0, "active", "Z", "Indore", "other_h")
            else:
                uid, cap, priv, mod, camp, city, h = ("pg3_u1", f"City hit {k}", 0, "active", "Z", "FindMe City", "other_h")
            cur.execute(
                "INSERT INTO posts (id, user_id, author_name, author_handle, campus, location_city, main_img, pip_img, caption, is_private, moderation_status, created_at) "
                "VALUES (?, ?, 'Old Snapshot', ?, ?, ?, 'm.jpg', 'p.jpg', ?, ?, ?, ?)",
                (f"pg3_m_{k}", uid, h, camp, city, cap, priv, mod, (now - timedelta(minutes=k + 1)).isoformat()),
            )
        cur.execute("INSERT INTO reactions (id, post_id, user_id, emoji) VALUES ('pg3_rx1', 'pg3_m_4', 'pg3_u0', '🔥')")
        conn.commit()
        conn.close()

        def _assert_pg_responses(driver_label):
            st_all, res_all = _http_get_search("/api/search?q=alpha%20campus&type=all", token="tok_pg3")
            self.assertEqual(st_all, 200, (driver_label, res_all))
            self.assertEqual(len(res_all["sectors"]), 6, driver_label)
            all_places = {p["name"]: p for p in res_all["places"]}
            for ci in range(8):
                self.assertIn(f"ALPHA CAMPUS {ci}", all_places, (driver_label, all_places))
            self.assertEqual(all_places["ALPHA CAMPUS 6"]["momentsCount"], 2, (driver_label, all_places["ALPHA CAMPUS 6"]))
            self.assertEqual(all_places["ALPHA CAMPUS 6"]["area"], "Campus Location")
            self.assertEqual(all_places["ALPHA CAMPUS 7"]["momentsCount"], 1, (driver_label, all_places["ALPHA CAMPUS 7"]))
            self.assertEqual(
                set(all_places["ALPHA CAMPUS 6"].keys()),
                {"id", "number", "name", "momentsCount", "area"},
                driver_label,
            )

            st_pl, res_pl = _http_get_search("/api/search?q=alpha%20campus&type=places", token="tok_pg3")
            self.assertEqual(st_pl, 200, (driver_label, res_pl))
            pl_map = {p["name"]: p for p in res_pl["places"]}
            self.assertEqual(len(pl_map), 8, driver_label)
            self.assertEqual(pl_map["ALPHA CAMPUS 6"]["momentsCount"], 2)
            self.assertEqual(pl_map["ALPHA CAMPUS 7"]["momentsCount"], 1)

            st_one, res_one = _http_get_search("/api/search?q=alpha%20campus%207&type=places", token="tok_pg3")
            self.assertEqual(st_one, 200, (driver_label, res_one))
            self.assertEqual(len(res_one["places"]), 1)
            self.assertEqual(res_one["places"][0]["name"], "ALPHA CAMPUS 7")
            self.assertEqual(res_one["places"][0]["momentsCount"], 1)

            st_empty, res_empty = _http_get_search("/api/search?q=nonexistent_campus_99&type=places", token="tok_pg3")
            self.assertEqual(st_empty, 200, (driver_label, res_empty))
            self.assertEqual(res_empty["places"], [])

            st_mom, res_mom = _http_get_search("/api/search?q=%23findme&type=moments", token="tok_pg3")
            self.assertEqual(st_mom, 200, (driver_label, res_mom))
            moms = res_mom["moments"]
            expected_ids = [f"pg3_m_{k}" for k in range(3, 32)]
            self.assertEqual([m["id"] for m in moms], expected_ids, driver_label)
            m_map = {m["id"]: m for m in moms}
            self.assertEqual(m_map["pg3_m_4"]["author_name"], "Updated PG3 Author", driver_label)
            self.assertEqual(m_map["pg3_m_4"]["realmojis"], {"🔥": 1}, driver_label)
            self.assertEqual(m_map["pg3_m_3"]["author_name"], "Second PG3 Author", driver_label)

        _assert_pg_responses("psycopg2")

        # Exercise identical queries through real pg8000 + PostgresRowMapping if installed
        try:
            import pg8000.dbapi  # noqa: F401
        except ImportError:
            return
        old_psycopg2 = sys.modules.get("psycopg2")
        pool = getattr(server, "_PG_POOL", None)
        if pool is not None:
            pool.close_all()
        server._PG_POOL = None
        server._PG_POOL_DSN = None
        sys.modules["psycopg2"] = None
        try:
            _assert_pg_responses("pg8000")
        finally:
            if old_psycopg2 is not None:
                sys.modules["psycopg2"] = old_psycopg2
            else:
                sys.modules.pop("psycopg2", None)
            pg8000_pool = getattr(server, "_PG_POOL", None)
            if pg8000_pool is not None:
                pg8000_pool.close_all()
            server._PG_POOL = None
            server._PG_POOL_DSN = None

    def test_04_author_name_duplicate_column_fix_sqlite_psycopg2_pg8000(self):
        """Verify explicit columns & distinct aliases yield identical API JSON across SQLite, psycopg2, and pg8000,
        covering author_handle vs users.name, missing/deleted user, NULL user_id behavior, ordering, and 30-row cap."""
        try:
            import psycopg2
        except Exception as exc:
            self.skipTest(f"psycopg2 unavailable: {exc}")
        initdb = shutil.which("initdb") or "/opt/homebrew/bin/initdb"
        pg_ctl = shutil.which("pg_ctl") or "/opt/homebrew/bin/pg_ctl"
        if not (os.path.isfile(initdb) and os.path.isfile(pg_ctl)):
            self.skipTest("PostgreSQL binaries (initdb/pg_ctl) unavailable")

        self.__class__._orig_state = (server.DATABASE_URL, server.ENVIRONMENT, server.DB_FILE)
        self.addCleanup(self.__class__._cleanup_pg)

        tmp_base = tempfile.mkdtemp(prefix="kandid_search_pg4_")
        self.__class__._tmp_base = tmp_base
        self.__class__._pgdata = os.path.join(tmp_base, "pgdata")
        self.__class__._sock_dir = os.path.join(tmp_base, "sock")
        self.__class__._log_file = os.path.join(tmp_base, "postgres.log")
        self.__class__._pg_ctl = pg_ctl
        os.makedirs(self._sock_dir, exist_ok=True)
        sq_path = os.path.join(tmp_base, "sqlite_author.db")

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]

        subprocess.run(
            [initdb, "-D", self._pgdata, "-U", "postgres", "-A", "trust", "--encoding=UTF8", "--no-locale"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        pg_opts = f"-k {self._sock_dir} -h 127.0.0.1 -p {port} -F"
        subprocess.run(
            [pg_ctl, "-D", self._pgdata, "-l", self._log_file, "-o", pg_opts, "-w", "start"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
        )
        pg_dsn = f"postgresql://postgres:@127.0.0.1:{port}/postgres"

        now = datetime.now()
        future = (now + timedelta(days=1)).isoformat()

        def _seed_dataset(conn, allow_orphan_and_null_uid):
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, streak_count) "
                "VALUES ('a_u1', 'au1@t.local', 'u_handle_1', 'Live Display Name', 'h', 's', 'Campus X', 'student', 10)"
            )
            cur.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, streak_count) "
                "VALUES ('a_u2', 'au2@t.local', 'u_handle_2', '', 'h', 's', 'Campus X', 'student', 5)"
            )
            cur.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, streak_count) "
                "VALUES ('a_del', 'aud@t.local', 'u_handle_del', 'Before Delete Name', 'h', 's', 'Campus X', 'student', 1)"
            )
            cur.execute(
                "INSERT INTO sessions (id, token, user_id, expires_at, created_at) "
                "VALUES ('a_s1', 'tok_auth_fix', 'a_u1', ?, ?)",
                (future, now.isoformat()),
            )
            # Schema validation: posts.user_id NOT NULL must reject NULL on standard schema before any alter
            rows = [
                # 1. author_handle != users.name AND posts.author_name != users.name
                ("m_handle", "a_u1", "Stale Post Name", "diff_post_handle", "Campus X", "City X",
                 "neutral cap", 0, "active", (now - timedelta(minutes=1)).isoformat()),
                # 2. empty users.name ('') must preserve '' (not fall back to stale snapshot)
                ("m_empty_uname", "a_u2", "Fallback Unused When Empty", "diff_empty_h", "Campus X", "City X",
                 "crossdrv case 2", 0, "active", (now - timedelta(minutes=2)).isoformat()),
            ]
            # 3. 32 additional rows so total matching 'crossdrv' > 30 (tests 30-row cap and descending order)
            for idx in range(32):
                rows.append((
                    f"m_extra_{idx:02d}", "a_u1", "Stale Post Name", f"h_ext_{idx}", "Campus X", "City X",
                    f"crossdrv bulk {idx}", 0, "active", (now - timedelta(minutes=10 + idx)).isoformat(),
                ))
            for r in rows:
                cur.execute(
                    "INSERT INTO posts (id, user_id, author_name, author_handle, campus, location_city, "
                    "main_img, pip_img, caption, is_private, moderation_status, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'm.jpg', 'p.jpg', ?, ?, ?, ?)",
                    r,
                )
            if allow_orphan_and_null_uid:
                # Simulate missing/deleted user row and nullable user_id post
                cur.execute(
                    "INSERT INTO posts (id, user_id, author_name, author_handle, campus, location_city, "
                    "main_img, pip_img, caption, is_private, moderation_status, created_at) "
                    "VALUES ('m_deleted_user', 'a_del', 'Deleted User Snapshot', 'del_post_handle', 'Campus X', 'City X', "
                    "'m.jpg', 'p.jpg', 'crossdrv missing user', 0, 'active', ?)",
                    ((now - timedelta(minutes=3)).isoformat(),),
                )
                cur.execute("DELETE FROM users WHERE id = 'a_del'")
                cur.execute(
                    "INSERT INTO posts (id, user_id, author_name, author_handle, campus, location_city, "
                    "main_img, pip_img, caption, is_private, moderation_status, created_at) "
                    "VALUES ('m_null_uid', NULL, 'Null Uid Snapshot', 'null_uid_handle', 'Campus X', 'City X', "
                    "'m.jpg', 'p.jpg', 'crossdrv null uid', 0, 'active', ?)",
                    ((now - timedelta(minutes=4)).isoformat(),),
                )
            conn.commit()

        # 1. Verify schema rejects NULL user_id by default on both SQLite and PG16
        server.DATABASE_URL = ""
        server.DB_FILE = sq_path
        server.ENVIRONMENT = "development"
        server.init_db()
        sq_conn = server.get_db()
        with self.assertRaises(sqlite3.IntegrityError):
            sq_conn.execute(
                "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img) "
                "VALUES ('bad_sq', NULL, 'N', 'h', 'm.jpg', 'p.jpg')"
            )
        sq_conn.rollback()
        # Rebuild SQLite posts preserving all 35 column types & DEFAULTs while allowing NULL user_id for edge test
        cols_meta = sq_conn.execute("PRAGMA table_info(posts)").fetchall()
        col_defs = []
        for _cid, cname, ctype, notnull, dflt, pk in cols_meta:
            parts = [cname, ctype or "TEXT"]
            if pk:
                parts.append("PRIMARY KEY")
            elif notnull and cname != "user_id":
                parts.append("NOT NULL")
            if dflt is not None:
                parts.append(f"DEFAULT {dflt}")
            col_defs.append(" ".join(parts))
        sq_conn.execute("DROP TABLE posts")
        sq_conn.execute(f"CREATE TABLE posts ({', '.join(col_defs)})")
        sq_conn.commit()
        _seed_dataset(sq_conn, allow_orphan_and_null_uid=True)
        sq_conn.close()

        # Initialize disposable PG16 schema, verify strict NOT NULL constraint, then relax FK/NOT NULL ONLY in temp PG DB
        server._PG_POOL = None
        server._PG_POOL_DSN = None
        server.DATABASE_URL = pg_dsn
        server.ENVIRONMENT = "production"
        server.init_db()
        pg_conn = server.get_db()
        pg_cur = pg_conn.cursor()
        with self.assertRaises(Exception):
            pg_cur.execute(
                "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img) "
                "VALUES ('bad_pg', NULL, 'N', 'h', 'm.jpg', 'p.jpg')"
            )
        pg_conn.rollback()
        pg_cur.execute("ALTER TABLE posts DROP CONSTRAINT IF EXISTS posts_user_id_fkey")
        pg_cur.execute("ALTER TABLE posts ALTER COLUMN user_id DROP NOT NULL")
        pg_conn.commit()
        _seed_dataset(pg_conn, allow_orphan_and_null_uid=True)
        pg_conn.close()

        # Verify SQL query emits zero duplicate column names across SQLite, psycopg2, and pg8000
        exact_sql = """
            SELECT p.id, p.user_id, p.author_name AS stored_author_name,
                   u.name AS joined_author_name,
                   p.author_handle, p.avatar_letter, p.avatar_url,
                   p.campus, p.main_img, p.pip_img, p.caption, p.audio_vibe,
                   p.audio_duration, p.circle, p.exif_iso, p.exif_aperture,
                   p.exif_shutter, p.created_at, p.region, p.location_city,
                   p.location_country, p.is_private, p.motion_url, p.event_id,
                   p.audio_url, p.primary_community_id, p.context_community_id,
                   p.context_location, p.drop_id, p.location_geo_status,
                   p.moderation_status, p.cluster_id
            FROM (
                SELECT id, user_id, author_name, author_handle, avatar_letter, avatar_url,
                       campus, main_img, pip_img, caption, audio_vibe, audio_duration,
                       circle, exif_iso, exif_aperture, exif_shutter, created_at, region,
                       location_city, location_country, is_private, motion_url, event_id,
                       audio_url, primary_community_id, context_community_id,
                       context_location, drop_id, location_geo_status,
                       moderation_status, cluster_id
                FROM posts
                WHERE is_private = 0 AND moderation_status != 'removed' AND LOWER(caption) LIKE ?
                ORDER BY created_at DESC LIMIT 30
            ) p
            LEFT JOIN users u ON p.user_id = u.id
            ORDER BY p.created_at DESC
        """
        sq_chk = sqlite3.connect(sq_path)
        sq_chk.row_factory = sqlite3.Row
        sq_cur = sq_chk.execute(exact_sql, ("%crossdrv%",))
        sq_desc = [d[0] for d in sq_cur.description]
        self.assertEqual(len(sq_desc), len(set(sq_desc)))
        self.assertNotIn("author_name", sq_desc)
        sq_rows = {dict(r)["id"]: dict(r) for r in sq_cur.fetchall()}
        self.assertEqual(sq_rows["m_empty_uname"]["joined_author_name"], "")
        self.assertEqual(sq_rows["m_deleted_user"]["joined_author_name"], None)
        self.assertEqual(sq_rows["m_deleted_user"]["stored_author_name"], "Deleted User Snapshot")
        self.assertEqual(sq_rows["m_null_uid"]["joined_author_name"], None)
        self.assertEqual(sq_rows["m_null_uid"]["stored_author_name"], "Null Uid Snapshot")
        sq_chk.close()

        results_by_driver = {}

        # Run HTTP suite against SQLite
        server.DATABASE_URL = ""
        server.DB_FILE = sq_path
        server.ENVIRONMENT = "development"
        _st_h, res_handle = _http_get_search("/api/search?q=diff_post_handle&type=moments", token="tok_auth_fix")
        _st_c, res_cross = _http_get_search("/api/search?q=crossdrv&type=moments", token="tok_auth_fix")
        self.assertEqual((_st_h, _st_c), (200, 200))
        results_by_driver["sqlite"] = (res_handle, res_cross)

        # Run identical SQL cursor + HTTP suite against PG16 psycopg2 and pg8000
        def _run_pg_driver(driver_label):
            chk_conn = server.get_db()
            chk_cur = chk_conn.cursor()
            chk_cur.execute(exact_sql, ("%crossdrv%",))
            pg_desc = [d[0] for d in chk_cur.raw_cursor.description]
            self.assertEqual(len(pg_desc), len(set(pg_desc)), driver_label)
            self.assertNotIn("author_name", pg_desc, driver_label)
            pg_rows = {dict(r)["id"]: dict(r) for r in chk_cur.fetchall()}
            chk_conn.close()
            self.assertEqual(pg_rows["m_empty_uname"]["joined_author_name"], "", driver_label)
            self.assertIsNone(pg_rows["m_deleted_user"]["joined_author_name"], driver_label)
            self.assertEqual(pg_rows["m_deleted_user"]["stored_author_name"], "Deleted User Snapshot", driver_label)
            self.assertIsNone(pg_rows["m_null_uid"]["joined_author_name"], driver_label)
            self.assertEqual(pg_rows["m_null_uid"]["stored_author_name"], "Null Uid Snapshot", driver_label)
            _st_h, res_handle = _http_get_search("/api/search?q=diff_post_handle&type=moments", token="tok_auth_fix")
            _st_c, res_cross = _http_get_search("/api/search?q=crossdrv&type=moments", token="tok_auth_fix")
            self.assertEqual((_st_h, _st_c), (200, 200))
            results_by_driver[driver_label] = (res_handle, res_cross)

        server._PG_POOL = None
        server._PG_POOL_DSN = None
        server.DATABASE_URL = pg_dsn
        server.ENVIRONMENT = "production"
        _run_pg_driver("psycopg2")

        has_pg8000 = True
        try:
            import pg8000.dbapi  # noqa: F401
        except ImportError:
            has_pg8000 = False
        if has_pg8000:
            old_psycopg2 = sys.modules.get("psycopg2")
            if getattr(server, "_PG_POOL", None):
                server._PG_POOL.close_all()
            server._PG_POOL = None
            server._PG_POOL_DSN = None
            sys.modules["psycopg2"] = None
            try:
                _run_pg_driver("pg8000")
            finally:
                if old_psycopg2 is not None:
                    sys.modules["psycopg2"] = old_psycopg2
                else:
                    sys.modules.pop("psycopg2", None)
                if getattr(server, "_PG_POOL", None):
                    server._PG_POOL.close_all()
                server._PG_POOL = None
                server._PG_POOL_DSN = None

        # Normalize timeAgo only, then assert IDENTICAL JSON and exact values across ALL drivers
        for drv, (rh, rc) in results_by_driver.items():
            for payload in (rh, rc):
                for m in payload.get("moments", []):
                    m["timeAgo"] = "__TIME_AGO__"

            # author_handle query match -> u.name != posts.author_handle != posts.author_name
            self.assertEqual(len(rh["moments"]), 1, drv)
            m_h = rh["moments"][0]
            self.assertEqual(m_h["id"], "m_handle", drv)
            self.assertEqual(m_h["author_handle"], "diff_post_handle", drv)
            self.assertEqual(m_h["author_name"], "Live Display Name", drv)

            # crossdrv query -> 30-row cap, exact ordering, empty string preserved, deleted/NULL user_id fallback
            moms = rc["moments"]
            expected_ids = ["m_empty_uname", "m_deleted_user", "m_null_uid"] + [f"m_extra_{i:02d}" for i in range(27)]
            self.assertEqual(len(moms), 30, drv)
            self.assertEqual([m["id"] for m in moms], expected_ids, drv)
            by_id = {m["id"]: m for m in moms}
            self.assertEqual(by_id["m_empty_uname"]["author_name"], "", drv)
            self.assertEqual(by_id["m_deleted_user"]["author_name"], "Deleted User Snapshot", drv)
            self.assertEqual(by_id["m_deleted_user"]["author_handle"], "del_post_handle", drv)
            self.assertEqual(by_id["m_null_uid"]["author_name"], "Null Uid Snapshot", drv)
            self.assertEqual(by_id["m_null_uid"]["author_handle"], "null_uid_handle", drv)
            self.assertEqual(by_id["m_extra_00"]["author_name"], "Live Display Name", drv)

        self.assertEqual(results_by_driver["sqlite"], results_by_driver["psycopg2"])
        if has_pg8000:
            self.assertEqual(results_by_driver["sqlite"], results_by_driver["pg8000"])
            self.assertEqual(results_by_driver["psycopg2"], results_by_driver["pg8000"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
