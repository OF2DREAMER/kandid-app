#!/usr/bin/env python3
"""
Regression tests: an explicit campus skip must clear a previously saved campus.

Fixes the F1 bug found during independent PostgreSQL verification:

  A user selects a campus in step 2 (the session stores it), continues to the
  review step, goes back, presses "Skip campus" and completes. The client
  submits an empty campus, but the backend treated the empty string as a
  *missing* field and restored ``chosen_campus_name`` from the onboarding
  session -- creating a community membership and bumping ``members_count``
  for a campus the user explicitly skipped.

Root cause (both endpoints):
  * ``/api/onboarding/complete``: ``body.get("campus_name") or
    s.get("chosen_campus_name") or ""`` -- "" is falsy, so the saved value won.
  * ``/api/onboarding/update-step``: ``COALESCE(NULLIF(?, ''),
    chosen_campus_name)`` -- an empty value could never clear the session.

Fix: campus resolution now distinguishes three shapes.
  * ``campus_skipped: true``      -> clear (wins over any saved value)
  * campus field present ("" too) -> use it; an explicit "" clears the campus
  * campus field omitted          -> fall back to the saved value (resume)

These tests run the REAL routes over HTTP against an isolated SQLite database
and assert database side effects, not just response codes. DB_FILE/DATABASE_URL
are redirected to a disposable temp file for the whole class, so the developer
database is never opened for writing.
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

PROJECT_ROOT = PROJECT_DIR
SENTINEL = "Independent Creator / City"


class CampusSkipClearsStaleCampusTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_campus_skip_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "kandid_campus_skip.db")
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
    def _seed_session(cls, sid, email, subject, campus_name="", campus_id="", step=2, handle="", city=""):
        expires = (datetime.now() + timedelta(hours=24)).isoformat()
        cls._exec(
            """INSERT INTO onboarding_sessions
                   (id, provider, provider_subject, email, google_name, google_avatar,
                    step, chosen_handle, chosen_campus_id, chosen_campus_name, chosen_city, expires_at)
               VALUES (?, 'google', ?, ?, 'Tester', '', ?, ?, ?, ?, ?, ?)""",
            (sid, subject, email, step, handle, campus_id, campus_name, city, expires),
        )

    @classmethod
    def _seed_community(cls, cid, name, creator_id="u_system", members=1, visibility="public"):
        cls._exec(
            """INSERT INTO communities
                   (id, name, type, description, city, creator_id, creator_handle, icon, visibility, members_count)
               VALUES (?, ?, 'Campus', '', '', ?, 'kindid', '*', ?, ?)""",
            (cid, name, creator_id, visibility, members),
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

    def _complete(self, sid, handle, name, **campus):
        payload = {"session_id": sid, "handle": handle, "name": name}
        payload.update(campus)
        return self._post("/api/onboarding/complete", payload)

    def _update_step(self, sid, step, **campus):
        payload = {"session_id": sid, "step": step}
        payload.update(campus)
        return self._post("/api/onboarding/update-step", payload)

    def _memberships_of(self, handle):
        return self._count(
            """SELECT COUNT(*) FROM community_members
               WHERE user_id IN (SELECT id FROM users WHERE LOWER(handle) = ?)""",
            (handle,),
        )

    def _user_campus(self, handle):
        return self._one("SELECT campus, campus_id FROM users WHERE LOWER(handle) = ?", (handle,))

    # ============================================================ test 01
    def test_01_fresh_session_empty_campus_creates_nothing(self):
        comms_before = self._count("SELECT COUNT(*) FROM communities")
        members_before = self._count("SELECT COUNT(*) FROM community_members")
        self._seed_session("onb_fresh_empty", "fresh1@example.test", "subj-fresh1")

        status, body = self._complete("onb_fresh_empty", "freshone", "Fresh One", campus_name="", campus_id="", city="Pune")
        self.assertEqual(status, 200, body)
        self.assertEqual(self._count("SELECT COUNT(*) FROM communities"), comms_before)
        self.assertEqual(self._count("SELECT COUNT(*) FROM community_members"), members_before)
        user = self._user_campus("freshone")
        self.assertEqual(user["campus"], "")
        self.assertEqual(user["campus_id"], "")
        self.assertEqual(body["user"]["campus"], "")

    # ============================================================ test 02
    def test_02_fresh_session_explicit_skip_creates_nothing(self):
        comms_before = self._count("SELECT COUNT(*) FROM communities")
        members_before = self._count("SELECT COUNT(*) FROM community_members")
        self._seed_session("onb_fresh_skip", "fresh2@example.test", "subj-fresh2")

        status, body = self._complete(
            "onb_fresh_skip", "freshtwo", "Fresh Two",
            campus_name="", campus_id="", campus_skipped=True, city="Pune")
        self.assertEqual(status, 200, body)
        self.assertEqual(self._count("SELECT COUNT(*) FROM communities"), comms_before)
        self.assertEqual(self._count("SELECT COUNT(*) FROM community_members"), members_before)
        user = self._user_campus("freshtwo")
        self.assertEqual(user["campus"], "")
        self.assertEqual(user["campus_id"], "")

    # ============================================================ test 03
    def test_03_update_step_explicit_skip_clears_saved_campus(self):
        self._seed_community("comm_prior_a", "Prior Campus A")
        self._seed_session("onb_clear", "clear@example.test", "subj-clear",
                           campus_name="Prior Campus A", campus_id="comm_prior_a", step=3)
        row = self._one("SELECT chosen_campus_name, chosen_campus_id FROM onboarding_sessions WHERE id = ?", ("onb_clear",))
        self.assertEqual(row["chosen_campus_name"], "Prior Campus A")

        status, body = self._update_step("onb_clear", 3, campus_name="", campus_id="", campus_skipped=True)
        self.assertEqual(status, 200, body)
        row = self._one("SELECT chosen_campus_name, chosen_campus_id, step FROM onboarding_sessions WHERE id = ?", ("onb_clear",))
        self.assertEqual(row["chosen_campus_name"], "")
        self.assertEqual(row["chosen_campus_id"], "")
        self.assertEqual(row["step"], 3)

    # ============================================================ test 04
    def test_04_completion_with_skip_does_not_restore_saved_campus(self):
        self._seed_community("comm_prior_b", "Prior Campus B")
        self._seed_session("onb_nores", "nores@example.test", "subj-nores",
                           campus_name="Prior Campus B", campus_id="comm_prior_b", step=3)
        count_before = self._one("SELECT members_count FROM communities WHERE id = ?", ("comm_prior_b",))["members_count"]

        status, body = self._complete(
            "onb_nores", "noresuser", "No Restore",
            campus_name="", campus_id="", campus_skipped=True)
        self.assertEqual(status, 200, body)
        user = self._user_campus("noresuser")
        self.assertEqual(user["campus"], "", "saved campus must not be restored")
        self.assertEqual(user["campus_id"], "")
        self.assertEqual(body["user"]["campus"], "")
        self.assertEqual(self._memberships_of("noresuser"), 0)
        self.assertEqual(
            self._one("SELECT members_count FROM communities WHERE id = ?", ("comm_prior_b",))["members_count"],
            count_before)

    # ============================================================ test 05
    def test_05_select_then_back_then_skip_then_continue_creates_no_membership(self):
        # Reproduces the reported sequence end to end:
        # select campus -> Continue (step 3 stores it) -> Back -> Skip -> Continue.
        self._seed_community("comm_prior_c", "Prior Campus C")
        self._seed_session("onb_flow", "flow@example.test", "subj-flow",
                           campus_name="Prior Campus C", campus_id="comm_prior_c", step=2)
        count_before = self._one("SELECT members_count FROM communities WHERE id = ?", ("comm_prior_c",))["members_count"]
        members_before = self._memberships_of("flowuser")

        # Back to step 2 and "Skip campus" -> Continue submits step 3 with the skip flag.
        st1, b1 = self._update_step("onb_flow", 2, campus_name="", campus_id="")
        self.assertEqual(st1, 200, b1)
        st2, b2 = self._update_step("onb_flow", 3, campus_name="", campus_id="", campus_skipped=True)
        self.assertEqual(st2, 200, b2)
        self.assertEqual(
            self._one("SELECT chosen_campus_name FROM onboarding_sessions WHERE id = ?", ("onb_flow",))["chosen_campus_name"],
            "")

        st3, b3 = self._complete("onb_flow", "flowuser", "Flow User",
                                 campus_name="", campus_id="", campus_skipped=True, city="Pune")
        self.assertEqual(st3, 200, b3)
        self.assertEqual(self._memberships_of("flowuser"), members_before)
        self.assertEqual(
            self._one("SELECT members_count FROM communities WHERE id = ?", ("comm_prior_c",))["members_count"],
            count_before)
        self.assertEqual(self._user_campus("flowuser")["campus"], "")

    # ============================================================ test 06
    def test_06_resumed_session_explicit_skip_not_restored(self):
        # A resumed session is one whose row already holds a campus; resuming must
        # still not resurrect it once the user explicitly skips.
        self._seed_community("comm_resume", "Resume Campus")
        self._seed_session("onb_resume", "resume@example.test", "subj-resume",
                           campus_name="Resume Campus", campus_id="comm_resume", step=3, handle="resumeuser")
        saved = self._one("SELECT chosen_campus_name FROM onboarding_sessions WHERE id = ?", ("onb_resume",))
        self.assertEqual(saved["chosen_campus_name"], "Resume Campus", "precondition: session has a saved campus")

        status, body = self._complete(
            "onb_resume", "resumeuser", "Resume User",
            campus_name="", campus_id="", campus_skipped=True, city="Supaul")
        self.assertEqual(status, 200, body)
        self.assertEqual(self._user_campus("resumeuser")["campus"], "")
        self.assertEqual(self._memberships_of("resumeuser"), 0)

    # ============================================================ test 07
    def test_07_omitted_campus_field_still_resumes_saved_value(self):
        # No campus keys and no skip flag: legacy/resume behaviour must be kept.
        self._seed_community("comm_keep", "Keep Campus", members=5)
        self._seed_session("onb_omit", "omit@example.test", "subj-omit",
                           campus_name="Keep Campus", campus_id="comm_keep", step=3)

        status, body = self._complete("onb_omit", "omituser", "Omit User")
        self.assertEqual(status, 200, body)
        user = self._user_campus("omituser")
        self.assertEqual(user["campus"], "Keep Campus")
        self.assertEqual(user["campus_id"], "comm_keep")
        self.assertEqual(self._memberships_of("omituser"), 1)
        self.assertEqual(
            self._one("SELECT members_count FROM communities WHERE id = ?", ("comm_keep",))["members_count"], 6)

    # ============================================================ test 08
    def test_08_valid_campus_after_previous_selection_still_joins(self):
        self._seed_community("comm_old", "Old Campus")
        self._seed_community("comm_new", "New Campus", members=2)
        self._seed_session("onb_switch", "switch@example.test", "subj-switch",
                           campus_name="Old Campus", campus_id="comm_old", step=3)

        status, body = self._complete(
            "onb_switch", "switchuser", "Switch User",
            campus_name="New Campus", campus_id="comm_new")
        self.assertEqual(status, 200, body)
        user = self._user_campus("switchuser")
        self.assertEqual(user["campus"], "New Campus")
        self.assertEqual(user["campus_id"], "comm_new")
        rows = self._one(
            "SELECT community_id FROM community_members WHERE user_id = (SELECT id FROM users WHERE LOWER(handle) = 'switchuser')",
            ())
        self.assertEqual(rows["community_id"], "comm_new")
        self.assertEqual(
            self._one("SELECT members_count FROM communities WHERE id = ?", ("comm_new",))["members_count"], 3)
        self.assertEqual(
            self._one("SELECT members_count FROM communities WHERE id = ?", ("comm_old",))["members_count"], 1)

    # ============================================================ test 09
    def test_09_repeated_completion_after_skip_adds_nothing(self):
        self._seed_community("comm_repeat", "Repeat Campus")
        count_before = self._one("SELECT members_count FROM communities WHERE id = ?", ("comm_repeat",))["members_count"]
        total_members_before = self._count("SELECT COUNT(*) FROM community_members")

        self._seed_session("onb_rep1", "repeat@example.test", "subj-rep1",
                           campus_name="Repeat Campus", campus_id="comm_repeat")
        st1, b1 = self._complete("onb_rep1", "repuser", "Repeat User",
                                 campus_name="", campus_id="", campus_skipped=True)
        self.assertEqual(st1, 200, b1)

        # Second completion for the same email (existing-user path), same skip.
        self._seed_session("onb_rep2", "repeat@example.test", "subj-rep2",
                           campus_name="Repeat Campus", campus_id="comm_repeat")
        st2, b2 = self._complete("onb_rep2", "repuser2", "Repeat User",
                                 campus_name="", campus_id="", campus_skipped=True)
        self.assertEqual(st2, 200, b2)

        self.assertEqual(self._count("SELECT COUNT(*) FROM community_members"), total_members_before)
        self.assertEqual(
            self._one("SELECT members_count FROM communities WHERE id = ?", ("comm_repeat",))["members_count"],
            count_before)

    # ============================================================ test 10
    def test_10_sentinel_still_clears_and_skips_stale_session(self):
        # The legacy skip sentinel must keep working, even with a stale session value.
        self._seed_community("comm_sent", "Sentinel Campus")
        self._seed_session("onb_sent", "sent@example.test", "subj-sent",
                           campus_name="Sentinel Campus", campus_id="comm_sent")

        status, body = self._complete("onb_sent", "sentuser", "Sentinel User",
                                      campus_name=SENTINEL, campus_id="none")
        self.assertEqual(status, 200, body)
        self.assertEqual(self._user_campus("sentuser")["campus"], "")
        self.assertEqual(self._memberships_of("sentuser"), 0)
        self.assertEqual(
            self._count("SELECT COUNT(*) FROM communities WHERE LOWER(name) = LOWER(?)", (SENTINEL,)), 0)

    # ============================================================ contract
    def test_11_skip_flag_accepts_truthy_shapes_only(self):
        self._seed_community("comm_flag", "Flag Campus")
        self._seed_session("onb_flag", "flag@example.test", "subj-flag",
                           campus_name="Flag Campus", campus_id="comm_flag")

        # A non-truthy flag is not an explicit skip: the saved campus is resumed.
        status, body = self._complete("onb_flag", "flaguser", "Flag User", campus_skipped=False)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._user_campus("flaguser")["campus"], "Flag Campus")
        self.assertEqual(self._memberships_of("flaguser"), 1)

    def test_12_update_step_without_campus_keys_preserves_session_campus(self):
        self._seed_community("comm_pres", "Preserve Campus")
        self._seed_session("onb_pres", "pres@example.test", "subj-pres",
                           campus_name="Preserve Campus", campus_id="comm_pres", step=2)

        status, body = self._update_step("onb_pres", 3)
        self.assertEqual(status, 200, body)
        row = self._one("SELECT chosen_campus_name, chosen_campus_id, step FROM onboarding_sessions WHERE id = ?", ("onb_pres",))
        self.assertEqual(row["chosen_campus_name"], "Preserve Campus")
        self.assertEqual(row["chosen_campus_id"], "comm_pres")
        self.assertEqual(row["step"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
