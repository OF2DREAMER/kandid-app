#!/usr/bin/env python3
"""
Regression tests: optional campus must never create automatic community membership.

Covers the audit findings:
  A. POST /api/onboarding/complete joined/created a community from an empty (or
     sentinel "Independent Creator / City") campus value.
  B. GET /api/me fabricated joined communities: it returned arbitrary public
     communities when the user had none, and treated a community whose name
     equals the user's campus string as a membership.
  C. POST /api/register silently defaulted campus to "North City University".
  D. Profile UI fabricated community names ("North City Community",
     "North City University") when the campus was empty.

Tests run the REAL routes over HTTP against an isolated SQLite database and
assert database side effects, not just response codes.

Read-only w.r.t. the developer DB: DB_FILE/DATABASE_URL are redirected to a
disposable temp file for the whole test class.
"""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server  # noqa: E402

SENTINEL = "Independent Creator / City"
PROJECT_ROOT = PROJECT_DIR


class CampusOptionalMembershipTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_campus_optional_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "kandid_campus_optional.db")
        server.init_db()

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.KandidHandler)
        cls.host, cls.port = "127.0.0.1", cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        finally:
            server.DB_FILE = cls._orig_db
            server.DATABASE_URL = cls._orig_url
            shutil.rmtree(cls._tmpdir, ignore_errors=True)

    # ---- helpers -------------------------------------------------------------
    @classmethod
    def _db(cls):
        conn = sqlite3.connect(server.DB_FILE, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    @classmethod
    def _exec(cls, sql, params=()):
        conn = cls._db()
        conn.execute(sql, params)
        conn.commit()
        conn.close()

    @classmethod
    def _count(cls, sql, params=()):
        conn = cls._db()
        n = conn.execute(sql, params).fetchone()[0]
        conn.close()
        return n

    @classmethod
    def _one(cls, sql, params=()):
        conn = cls._db()
        r = conn.execute(sql, params).fetchone()
        conn.close()
        return dict(r) if r else None

    @classmethod
    def _seed_onboarding_session(cls, sid, email, subject, step=2, handle="", campus="", city=""):
        expires = (datetime.now() + timedelta(hours=24)).isoformat()
        cls._exec(
            """INSERT INTO onboarding_sessions
                   (id, provider, provider_subject, email, google_name, google_avatar,
                    step, chosen_handle, chosen_campus_id, chosen_campus_name, chosen_city, expires_at)
               VALUES (?, 'google', ?, ?, 'Tester', '', ?, ?, '', ?, ?, ?)""",
            (sid, subject, email, step, handle, campus, city, expires),
        )

    @classmethod
    def _seed_user_with_session(cls, uid, handle, campus, token, email=None):
        expires = (datetime.now() + timedelta(days=1)).isoformat()
        cls._exec(
            """INSERT INTO users (id, email, handle, name, password_hash, salt, campus, streak_count)
               VALUES (?, ?, ?, ?, 'x', 's', ?, 1)""",
            (uid, email or f"{handle}@example.test", handle, handle.replace("_", " ").title(), campus),
        )
        cls._exec(
            "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
            (f"sess_{uid}", uid, token, expires),
        )

    @classmethod
    def _seed_community(cls, cid, name, creator_id="u_system", visibility="public", members=1):
        cls._exec(
            """INSERT INTO communities
                   (id, name, type, description, city, creator_id, creator_handle, icon, visibility, members_count)
               VALUES (?, ?, 'Campus', '', '', ?, 'kindid', '*', ?, ?)""",
            (cid, name, creator_id, visibility, members),
        )

    @classmethod
    def _seed_membership(cls, cid, uid, role="member", status="active"):
        cls._exec(
            "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, ?, ?, ?)",
            (cid, uid, role, status),
        )

    def _post(self, path, payload):
        body = json.dumps(payload).encode()
        req = urllib.request.Request(
            f"http://{self.host}:{self.port}{path}", data=body,
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            return e.code, (json.loads(raw) if raw else {})

    def _get(self, path, token=None):
        req = urllib.request.Request(f"http://{self.host}:{self.port}{path}")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            return e.code, (json.loads(raw) if raw else {})

    def _complete(self, sid, handle, name, campus_name, campus_id="", city=""):
        return self._post("/api/onboarding/complete", {
            "session_id": sid, "handle": handle, "name": name,
            "campus_name": campus_name, "campus_id": campus_id, "city": city,
        })

    # ---------------------------------------------------------------- test 01
    def test_01_empty_campus_onboarding_creates_no_community_or_membership(self):
        self._seed_onboarding_session("onb_blank", "blank@example.test", "subj-blank")
        comms_before = self._count("SELECT COUNT(*) FROM communities")
        members_before = self._count("SELECT COUNT(*) FROM community_members")

        status, body = self._complete("onb_blank", "blankcampus", "Blank Campus", "", "", "Supaul")
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("success"))

        self.assertEqual(self._count("SELECT COUNT(*) FROM communities"), comms_before)
        self.assertEqual(self._count("SELECT COUNT(*) FROM community_members"), members_before)
        self.assertEqual(self._count("SELECT COUNT(*) FROM communities WHERE name IS NULL OR TRIM(name) = ''"), 0)

        user = self._one("SELECT campus, campus_id FROM users WHERE LOWER(handle) = ?", ("blankcampus",))
        self.assertIsNotNone(user)
        self.assertEqual(user["campus"], "")
        self.assertEqual(user["campus_id"], "")
        self.assertEqual(body["user"]["campus"], "")

    # ---------------------------------------------------------------- test 02
    def test_02_sentinel_campus_onboarding_creates_no_community_or_membership(self):
        self._seed_onboarding_session("onb_sentinel", "sentinel@example.test", "subj-sentinel")
        comms_before = self._count("SELECT COUNT(*) FROM communities")
        members_before = self._count("SELECT COUNT(*) FROM community_members")

        status, body = self._complete("onb_sentinel", "sentineluser", "Sentinel User", SENTINEL, "none", "Supaul")
        self.assertEqual(status, 200, body)

        self.assertEqual(self._count("SELECT COUNT(*) FROM communities"), comms_before)
        self.assertEqual(self._count("SELECT COUNT(*) FROM community_members"), members_before)
        self.assertEqual(
            self._count("SELECT COUNT(*) FROM communities WHERE LOWER(name) = LOWER(?)", (SENTINEL,)), 0)

        user = self._one("SELECT campus, campus_id FROM users WHERE LOWER(handle) = ?", ("sentineluser",))
        self.assertEqual(user["campus"], "")
        self.assertEqual(user["campus_id"], "")

    # ---------------------------------------------------------------- test 03
    def test_03_user_without_memberships_receives_empty_joined_communities(self):
        # Public communities exist in the DB (seeded by init_db) and must NOT
        # be returned as "joined" for a user who joined nothing.
        self.assertGreater(self._count("SELECT COUNT(*) FROM communities WHERE visibility = 'public'"), 0)
        self._seed_user_with_session("u_nomember", "nomember", "", "token_nomember")

        status, data = self._get("/api/me", token="token_nomember")
        self.assertEqual(status, 200, data)
        self.assertEqual(data["user"]["joined_communities"], [])
        self.assertEqual(data["user"]["campus"], "")

    # ---------------------------------------------------------------- test 04
    def test_04_campus_name_match_is_not_membership(self):
        # comm_1 is seeded as "North City University" (public). This user's campus
        # string matches it but there is no community_members row.
        self._seed_user_with_session("u_namematch", "namematch", "North City University", "token_namematch")

        status, data = self._get("/api/me", token="token_namematch")
        self.assertEqual(status, 200, data)
        joined = data["user"]["joined_communities"]
        self.assertEqual(joined, [])
        self.assertEqual([c["id"] for c in joined], [])

    # ---------------------------------------------------------------- test 05
    def test_05_active_membership_remains_visible(self):
        self._seed_user_with_session("u_active", "activemember", "", "token_active")
        self._seed_community("comm_active", "Active Member Community")
        self._seed_membership("comm_active", "u_active", "member", "active")

        status, data = self._get("/api/me", token="token_active")
        self.assertEqual(status, 200, data)
        ids = [c["id"] for c in data["user"]["joined_communities"]]
        self.assertIn("comm_active", ids)

    # ---------------------------------------------------------------- test 06
    def test_06_created_community_remains_visible(self):
        self._seed_user_with_session("u_creator", "creatoruser", "", "token_creator")
        self._seed_community("comm_owned", "Owned By Creator", creator_id="u_creator", members=1)

        status, data = self._get("/api/me", token="token_creator")
        self.assertEqual(status, 200, data)
        ids = [c["id"] for c in data["user"]["joined_communities"]]
        self.assertIn("comm_owned", ids)

    # ---------------------------------------------------------------- test 07
    def test_07_inactive_membership_states_are_not_joined(self):
        self._seed_user_with_session("u_states", "statesuser", "", "token_states")
        self._seed_community("comm_left", "Left Community")
        self._seed_community("comm_banned", "Banned Community")
        self._seed_community("comm_legacy_null", "Legacy Null Status Community")
        self._seed_membership("comm_left", "u_states", "member", "left")
        self._seed_membership("comm_banned", "u_states", "member", "banned")
        # Legacy rows written before the status column existed read as NULL and
        # must keep behaving as memberships (schema default is 'active').
        self._exec("INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, ?, 'member', NULL)",
                   ("comm_legacy_null", "u_states"))

        status, data = self._get("/api/me", token="token_states")
        self.assertEqual(status, 200, data)
        ids = [c["id"] for c in data["user"]["joined_communities"]]
        self.assertNotIn("comm_left", ids)
        self.assertNotIn("comm_banned", ids)
        self.assertIn("comm_legacy_null", ids)

    # ---------------------------------------------------------------- test 08
    def test_08_repeated_onboarding_does_not_increment_members_count(self):
        self._seed_onboarding_session("onb_repeat_1", "repeat@example.test", "subj-repeat-1")
        status, body = self._complete("onb_repeat_1", "repeatone", "Repeat One", "Alpha Campus", "c_alpha", "Pune")
        self.assertEqual(status, 200, body)

        comm = self._one("SELECT id, members_count FROM communities WHERE LOWER(name) = 'alpha campus'")
        self.assertIsNotNone(comm)
        count_after_first = comm["members_count"]
        self.assertEqual(count_after_first, 1)
        members_before = self._count("SELECT COUNT(*) FROM community_members WHERE community_id = ?", (comm["id"],))

        # Same email, second onboarding session (existing-user update path).
        self._seed_onboarding_session("onb_repeat_2", "repeat@example.test", "subj-repeat-2")
        status, body = self._complete("onb_repeat_2", "repeattwo", "Repeat Two", "Alpha Campus", "c_alpha", "Pune")
        self.assertEqual(status, 200, body)

        comm_after = self._one("SELECT members_count FROM communities WHERE id = ?", (comm["id"],))
        self.assertEqual(comm_after["members_count"], count_after_first)
        self.assertEqual(
            self._count("SELECT COUNT(*) FROM community_members WHERE community_id = ?", (comm["id"],)),
            members_before,
        )

    # ---------------------------------------------------------------- test 09
    def test_09_registration_without_campus_does_not_default_north_city(self):
        status, body = self._post("/api/register", {
            "name": "No Campus", "email": "nocampus@example.test", "handle": "nocampus",
        })
        self.assertEqual(status, 201, body)
        row = self._one("SELECT campus FROM users WHERE LOWER(handle) = 'nocampus'")
        self.assertIsNotNone(row)
        self.assertEqual(row["campus"], "")
        self.assertEqual(body["user"]["campus"], "")

        status, body = self._post("/api/register", {
            "name": "Empty Campus", "email": "emptycampus@example.test", "handle": "emptycampus", "campus": "",
        })
        self.assertEqual(status, 201, body)
        row = self._one("SELECT campus FROM users WHERE LOWER(handle) = 'emptycampus'")
        self.assertEqual(row["campus"], "")

    # ---------------------------------------------------------------- test 10
    def test_10_profile_ui_has_no_fabricated_community_defaults(self):
        with open(os.path.join(PROJECT_ROOT, "app_core.js"), encoding="utf-8") as f:
            js = f.read()
        with open(os.path.join(PROJECT_ROOT, "index.html"), encoding="utf-8") as f:
            html = f.read()

        # Edit Profile must not invent a community name for an empty campus.
        self.assertNotIn(
            "state.currentUser.campus || state.currentUser.community || 'North City Community'", js)
        self.assertIn("Not added yet", js)

        # Profile empty state is neutral: nothing is rendered at all for an
        # empty optional field (no "Not added" placeholder, no fake name).
        you_idx = js.index("function applyUserToYouScreen(u) {")
        you_block = js[you_idx:js.index("window.applyUserToYouScreen", you_idx)]
        self.assertNotIn("'Not added'", you_block)
        self.assertNotIn("<span id=\"youProfileCampusName\">Campus Community</span>", html)
        self.assertIn("<span id=\"youProfileCampusName\"></span>", html)

        # Community hub header has no hardcoded member community name.
        self.assertNotIn("<h2 id=\"headerCampusTitle\" class=\"text-xs font-bold text-white tracking-tight\">North City Community</h2>", html)

        # Skipping campus submits an empty campus, never a fake community name.
        skip_idx = js.index("window.skipCampus = function()")
        skip_block = js[skip_idx:skip_idx + 500]
        self.assertIn("state.onboardingSession.campusName = '';", skip_block)
        self.assertNotIn("'Independent Creator / City'", skip_block)

        # Community header / context defaults are neutral, not a fabricated community.
        self.assertNotIn("state.currentUser.campus : 'North City University'", js)
        self.assertNotIn("state.activeCommunity || 'North City University'", js)
        self.assertIn("currentCommName || 'Community'", js)


if __name__ == "__main__":
    unittest.main(verbosity=2)
