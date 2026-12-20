#!/usr/bin/env python3
"""Policy 4 corrective Phase 2 tests.

Covers the confirmed Phase 1 review defects with real route handlers on
disposable SQLite or PostgreSQL 16 databases (set KANDID_AUDIT_PG_DSN).
"""

import os
import sys
import threading
import unittest
from urllib.parse import quote

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server
import test_invite_lifecycle_policy4 as _p4

DB_DSN = os.environ.get("KANDID_AUDIT_PG_DSN", "")
IS_PG = bool(DB_DSN)
ADMISSION_STATES = ("hidden", "removed", "suspended", "closed", "archived")
RESTRICTED_STATES = ("hidden", "removed", "suspended")


class _Policy4P2Harness:
    setUp = _p4.Policy4Base.setUp
    tearDown = _p4.Policy4Base.tearDown
    _uid = _p4.Policy4Base._uid
    _cid = _p4.Policy4Base._cid
    _exec = _p4.Policy4Base._exec
    _all = _p4.Policy4Base._all
    _user = _p4.Policy4Base._user
    _admin = _p4.Policy4Base._admin
    _community = _p4.Policy4Base._community
    _member = _p4.Policy4Base._member
    _invite = _p4.Policy4Base._invite
    _legacy_invite = _p4.Policy4Base._legacy_invite
    _invite_row = _p4.Policy4Base._invite_row
    _event_count = _p4.Policy4Base._event_count
    _is_member = _p4.Policy4Base._is_member
    _req = _p4.Policy4Base._req
    _accept = _p4.Policy4Base._accept


class Policy4CorrectiveP2Tests(_Policy4P2Harness, unittest.TestCase):
    def _set_state(self, cid, state):
        if state in RESTRICTED_STATES:
            self._exec(
                "UPDATE communities SET status = 'active', moderation_status = ? WHERE id = ?",
                (state, cid),
            )
        elif state == "closed":
            self._exec(
                "UPDATE communities SET status = 'closed', moderation_status = 'active' WHERE id = ?",
                (cid,),
            )
        elif state == "archived":
            self._exec(
                "UPDATE communities SET status = 'active', moderation_status = 'archived' WHERE id = ?",
                (cid,),
            )
        elif state == "active":
            self._exec(
                "UPDATE communities SET status = 'active', moderation_status = 'active' WHERE id = ?",
                (cid,),
            )
        else:
            raise ValueError(state)

    def _expected_denial(self, state):
        if state in ("closed", "archived"):
            return 403, "COMMUNITY_CLOSED"
        return 404, "COMMUNITY_NOT_FOUND"

    def _approve(self, owner_tok, cid, request_id):
        return self._req(
            "/api/community/join-requests/review",
            "POST",
            owner_tok,
            {"community_id": cid, "request_id": request_id, "action": "approve"},
        )

    def _join_request(self, tok, cid, invite_code=""):
        payload = {"community_id": cid}
        if invite_code:
            payload["invite_code"] = invite_code
        return self._req("/api/community/join-request", "POST", tok, payload)

    def _join(self, tok, cid, invite_code=""):
        payload = {"community_id": cid}
        if invite_code:
            payload["invite_code"] = invite_code
        return self._req("/api/community/join", "POST", tok, payload)

    def _request_id(self, cid, uid):
        rows = self._all(
            "SELECT id FROM community_join_requests WHERE community_id = ? AND user_id = ?",
            (cid, uid),
        )
        return rows[0][0] if rows else None

    # --- Fix 1: all five admission states ---------------------------------
    def test_01_all_admission_states_reject_preview_accept_join_request_and_join(self):
        for state in ADMISSION_STATES:
            with self.subTest(state=state):
                owner, owner_tok = self._user(f"p2_{state}_owner")
                cid = self._community(f"P2 {state} Admission", owner, visibility="private")
                self._member(cid, owner, role="owner")

                # Prepare one pending request while the community is active.
                req_cand, req_tok = self._user(f"p2_{state}_req_cand")
                req_code, _ = self._invite(cid, owner)
                status, body = self._join_request(req_tok, cid, req_code)
                self.assertEqual(status, 201, body)
                req_id = self._request_id(cid, req_cand)
                self.assertTrue(req_id)

                self._set_state(cid, state)
                expected_status, expected_code = self._expected_denial(state)

                # Invite preview must not expose a valid joinable invite.
                preview_cand, preview_tok = self._user(f"p2_{state}_preview")
                preview_code, _ = self._invite(cid, owner)
                status, body = self._req(
                    "/api/invite/preview?code=" + quote(preview_code), "GET", preview_tok
                )
                self.assertEqual(status, 200, body)
                self.assertFalse(body.get("is_valid"), body)
                self.assertTrue(body.get("is_revoked"), body)
                self.assertEqual(self._invite_row(preview_code)[1], "revoked")
                self.assertEqual(self._invite_row(preview_code)[2], 0)
                self.assertEqual(self._event_count(preview_code, "revoked_inviter_ineligible"), 1)
                self.assertNotIn("community", body)

                # Invite acceptance must reject without membership or quota use.
                accept_cand, accept_tok = self._user(f"p2_{state}_accept")
                accept_code, _ = self._invite(cid, owner)
                status, body = self._accept(accept_code, accept_tok)
                self.assertEqual(status, expected_status, body)
                self.assertEqual(body.get("code"), expected_code, body)
                self.assertFalse(self._is_member(cid, accept_cand))
                self.assertEqual(self._invite_row(accept_code)[1], "revoked")
                self.assertEqual(self._invite_row(accept_code)[2], 0)
                self.assertEqual(self._event_count(accept_code, "revoked_inviter_ineligible"), 1)

                # Join-request approval must reject and revoke the backing invite.
                status, body = self._approve(owner_tok, cid, req_id)
                self.assertEqual(status, expected_status, body)
                self.assertEqual(body.get("code"), expected_code, body)
                self.assertFalse(self._is_member(cid, req_cand))
                self.assertEqual(self._invite_row(req_code)[1], "revoked")
                self.assertEqual(self._invite_row(req_code)[2], 0)
                self.assertEqual(self._event_count(req_code, "revoked_inviter_ineligible"), 1)
                self.assertEqual(
                    self._all("SELECT status FROM community_join_requests WHERE id = ?", (req_id,)),
                    [("pending",)],
                )

                # Join-request creation must reject before creating a request row.
                create_cand, create_tok = self._user(f"p2_{state}_req_create")
                create_code, _ = self._invite(cid, owner)
                status, body = self._join_request(create_tok, cid, create_code)
                self.assertEqual(status, expected_status, body)
                self.assertEqual(body.get("code"), expected_code, body)
                self.assertIsNone(self._request_id(cid, create_cand))
                self.assertFalse(self._is_member(cid, create_cand))
                self.assertEqual(self._invite_row(create_code)[1], "revoked")
                self.assertEqual(self._invite_row(create_code)[2], 0)
                self.assertEqual(self._event_count(create_code, "revoked_inviter_ineligible"), 1)

                # Private invite-based /api/community/join must reject the same way.
                join_cand, join_tok = self._user(f"p2_{state}_join")
                join_code, _ = self._invite(cid, owner)
                status, body = self._join(join_tok, cid, join_code)
                self.assertEqual(status, expected_status, body)
                self.assertEqual(body.get("code"), expected_code, body)
                self.assertFalse(self._is_member(cid, join_cand))
                self.assertEqual(self._invite_row(join_code)[1], "revoked")
                self.assertEqual(self._invite_row(join_code)[2], 0)
                self.assertEqual(self._event_count(join_code, "revoked_inviter_ineligible"), 1)

    def test_02_restoring_each_admission_state_never_reactivates_revoked_invites(self):
        for state in ADMISSION_STATES:
            with self.subTest(state=state):
                owner, owner_tok = self._user(f"p2_restore_{state}_owner")
                old_cand, old_tok = self._user(f"p2_restore_{state}_old")
                new_cand, new_tok = self._user(f"p2_restore_{state}_new")
                cid = self._community(f"P2 Restore {state}", owner, visibility="private")
                self._member(cid, owner, role="owner")
                old_code, _ = self._invite(cid, owner)

                self._set_state(cid, state)
                status, body = self._req(
                    "/api/invite/preview?code=" + quote(old_code), "GET", old_tok
                )
                self.assertEqual(status, 200, body)
                self.assertFalse(body.get("is_valid"), body)
                self.assertEqual(self._invite_row(old_code)[1], "revoked")
                self.assertEqual(self._event_count(old_code, "revoked_inviter_ineligible"), 1)

                self._set_state(cid, "active")
                self.assertEqual(self._invite_row(old_code)[1], "revoked")
                self.assertEqual(self._event_count(old_code, "revoked_inviter_ineligible"), 1)
                status, body = self._accept(old_code, old_tok)
                self.assertIn(status, (400, 403), body)
                self.assertFalse(self._is_member(cid, old_cand))

                status, body = self._req(
                    "/api/invite/create", "POST", owner_tok, {"community_id": cid}
                )
                self.assertEqual(status, 201, body)
                new_code = body.get("invite_code") or body.get("invite", {}).get("invite_code")
                self.assertNotEqual(new_code, old_code)
                self.assertEqual(self._invite_row(new_code)[1], "active")
                status, body = self._accept(new_code, new_tok)
                self.assertEqual(status, 200, body)
                self.assertTrue(self._is_member(cid, new_cand))
                self.assertEqual(self._invite_row(old_code)[1], "revoked")
                self.assertEqual(self._event_count(old_code, "revoked_inviter_ineligible"), 1)

    # --- Fix 3: existing-member join-request approval ----------------------
    def test_03_existing_active_member_approval_preserves_role_and_invite_quota(self):
        for role in ("admin", "moderator", "member"):
            with self.subTest(role=role):
                owner, owner_tok = self._user(f"p2_existing_{role}_owner")
                cand, cand_tok = self._user(f"p2_existing_{role}_cand")
                cid = self._community(f"P2 Existing {role}", owner, visibility="private")
                self._member(cid, owner, role="owner")
                code, _ = self._invite(cid, owner, max_uses=2)
                status, body = self._join_request(cand_tok, cid, code)
                self.assertEqual(status, 201, body)
                req_id = self._request_id(cid, cand)
                self.assertTrue(req_id)

                # Candidate becomes an active member with an elevated/existing role.
                self._member(cid, cand, role=role, status="active")
                status, body = self._approve(owner_tok, cid, req_id)
                self.assertEqual(status, 200, body)
                self.assertTrue(body.get("success"), body)
                self.assertTrue(body.get("already_member"), body)
                self.assertEqual(body.get("role"), role, body)
                self.assertEqual(
                    self._all(
                        "SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?",
                        (cid, cand),
                    ),
                    [(role, "active")],
                )
                self.assertEqual(self._invite_row(code)[1], "active")
                self.assertEqual(self._invite_row(code)[2], 0)
                self.assertEqual(self._event_count(code), 0)
                self.assertEqual(
                    self._all("SELECT status FROM community_join_requests WHERE id = ?", (req_id,)),
                    [("approved",)],
                )

                # A second review is a consistent conflict and changes nothing.
                status, body = self._approve(owner_tok, cid, req_id)
                self.assertEqual(status, 409, body)
                self.assertEqual(body.get("code"), "REQUEST_ALREADY_REVIEWED", body)
                self.assertEqual(
                    self._all(
                        "SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?",
                        (cid, cand),
                    ),
                    [(role, "active")],
                )
                self.assertEqual(self._invite_row(code)[1], "active")
                self.assertEqual(self._invite_row(code)[2], 0)
                self.assertEqual(self._event_count(code), 0)

    # --- Fix 4: optional analytics failure --------------------------------
    def _install_viral_failure_trigger(self):
        trig = f"trg_fail_viral_{self.tag}"
        if IS_PG:
            fn = f"fn_fail_viral_{self.tag}"
            self._exec(
                f"CREATE OR REPLACE FUNCTION {fn}() RETURNS trigger AS $$ "
                "BEGIN RAISE EXCEPTION 'forced analytics failure'; END; $$ LANGUAGE plpgsql"
            )
            self._exec(
                f"CREATE TRIGGER {trig} BEFORE INSERT ON viral_graph_events "
                f"FOR EACH ROW EXECUTE FUNCTION {fn}()"
            )
            return "pg", trig, fn
        self._exec(
            f"CREATE TRIGGER {trig} BEFORE INSERT ON viral_graph_events "
            "BEGIN SELECT RAISE(ABORT, 'forced analytics failure'); END"
        )
        return "sqlite", trig, None

    def _drop_viral_failure_trigger(self, trigger_info):
        if not trigger_info:
            return
        kind, trig, fn = trigger_info
        if kind == "pg":
            self._exec(f"DROP TRIGGER IF EXISTS {trig} ON viral_graph_events")
            self._exec(f"DROP FUNCTION IF EXISTS {fn}()")
        else:
            self._exec(f"DROP TRIGGER IF EXISTS {trig}")

    def test_04_optional_viral_graph_failure_does_not_abort_acceptance(self):
        owner, _ = self._user("p2_analytics_owner")
        cand, cand_tok = self._user("p2_analytics_cand")
        cid = self._community("P2 Analytics Failure", owner, visibility="private")
        self._member(cid, owner, role="owner")
        code, invite_id = self._invite(cid, owner)
        self._exec(
            "UPDATE community_invites SET cluster_id = ? WHERE invite_code = ?",
            (f"cluster_p2_{self.tag}", code),
        )
        trigger_info = None
        try:
            trigger_info = self._install_viral_failure_trigger()
            status, body = self._accept(code, cand_tok)
            self.assertEqual(status, 200, body)
            self.assertTrue(body.get("success"), body)
            self.assertEqual(body.get("accepted_count"), 1, body)
            self.assertTrue(self._is_member(cid, cand))
            self.assertEqual(self._invite_row(code)[1], "active")
            self.assertEqual(self._invite_row(code)[2], 1)
            self.assertEqual(self._event_count(code, "community_joined"), 1)
            self.assertEqual(
                self._all(
                    "SELECT COUNT(*) FROM viral_graph_events WHERE invite_id = ?", (invite_id,)
                ),
                [(0,)],
            )
        finally:
            self._drop_viral_failure_trigger(trigger_info)

        # The database and acceptance path remain usable after the optional failure.
        cand2, cand2_tok = self._user("p2_analytics_cand2")
        status, body = self._accept(code, cand2_tok)
        self.assertEqual(status, 200, body)
        self.assertTrue(self._is_member(cid, cand2))
        self.assertEqual(self._invite_row(code)[2], 2)
        self.assertEqual(self._event_count(code, "community_joined"), 2)

    # --- Fix 2: admin suspension/role removal versus invite creation ------
    def _run_create_vs_admin_race(self, action):
        if action == "suspend":
            actor, actor_tok = self._admin(f"p2_race_suspend_actor")
            admin_path = None
            admin_payload = {"status": "suspended", "reason": "phase2 race"}
        else:
            actor, actor_tok = self._admin(f"p2_race_role_actor", role="founder")
            admin_payload = {"role": "student", "reason": "phase2 race"}
        target, target_tok = self._user(f"p2_race_{action}_target", role="admin")
        owner, _ = self._user(f"p2_race_{action}_owner")
        cid = self._community(f"P2 Race {action}", owner, visibility="private")
        self._member(cid, owner, role="owner")
        self._member(cid, target, role="member")
        self.assertEqual(
            self._all(
                "SELECT COUNT(*) FROM community_invites WHERE inviter_user_id = ? AND community_id = ?",
                (target, cid),
            ),
            [(0,)],
        )
        if action == "suspend":
            admin_path = f"/api/admin/users/{target}/status"
        else:
            admin_path = f"/api/admin/users/{target}/role"

        orig_track = server.track_invite_event
        orig_user_lock = getattr(server, "_lock_user_row", None)
        orig_comm_lock = server._lock_community_rows
        orig_begin = server._begin_write_transaction

        create_inserted = threading.Event()
        release_create = threading.Event()
        admin_started = threading.Event()
        create_out = {}
        admin_out = {}
        threads = {}

        def paused_track(conn, invite_id, invite_code, event_type, user_id="", commit=True, cursor=None):
            # Route handlers run in per-request server threads; only the invite
            # creation route emits a 'created' event while this hook is active.
            if event_type == "created":
                create_inserted.set()
                if not release_create.wait(20):
                    raise RuntimeError("invite create pause timed out")
            return orig_track(conn, invite_id, invite_code, event_type, user_id, commit=commit, cursor=cursor)

        # Invite creation calls the same lock helpers before it pauses. Only
        # calls made after create_inserted mark the admin route as started.
        def observed_user_lock(*args, **kwargs):
            if create_inserted.is_set():
                admin_started.set()
            return orig_user_lock(*args, **kwargs)

        def observed_comm_lock(*args, **kwargs):
            if create_inserted.is_set():
                admin_started.set()
            return orig_comm_lock(*args, **kwargs)

        def observed_begin(conn):
            if create_inserted.is_set():
                admin_started.set()
            return orig_begin(conn)

        server.track_invite_event = paused_track
        if IS_PG:
            if orig_user_lock is not None:
                server._lock_user_row = observed_user_lock
            else:
                # Baseline fallback: signal after the admin route's pre-lock snapshot.
                server._lock_community_rows = observed_comm_lock
        else:
            server._begin_write_transaction = observed_begin

        def run_create():
            create_out["result"] = self._req(
                "/api/invite/create", "POST", target_tok, {"community_id": cid}
            )

        def run_admin():
            admin_out["result"] = self._req(admin_path, "POST", actor_tok, admin_payload)

        try:
            t_create = threading.Thread(target=run_create, name="p2-race-create")
            threads["create"] = t_create
            t_create.start()
            self.assertTrue(create_inserted.wait(20), "invite creation did not reach insert pause")
            t_admin = threading.Thread(target=run_admin, name="p2-race-admin")
            threads["admin"] = t_admin
            t_admin.start()
            self.assertTrue(admin_started.wait(20), "admin route did not start")
            release_create.set()
            t_create.join(timeout=30)
            t_admin.join(timeout=30)
            self.assertFalse(t_create.is_alive(), "invite creation thread did not finish")
            self.assertFalse(t_admin.is_alive(), "admin route thread did not finish")
        finally:
            release_create.set()
            server.track_invite_event = orig_track
            server._lock_community_rows = orig_comm_lock
            server._begin_write_transaction = orig_begin
            if orig_user_lock is not None:
                server._lock_user_row = orig_user_lock

        self.assertEqual(create_out["result"][0], 201, create_out)
        self.assertEqual(admin_out["result"][0], 200, admin_out)
        body = create_out["result"][1]
        code = body.get("invite_code") or body.get("invite", {}).get("invite_code")
        self.assertTrue(code, body)
        self.assertEqual(self._invite_row(code)[1], "revoked", self._invite_row(code))
        self.assertEqual(self._invite_row(code)[2], 0)
        self.assertEqual(self._event_count(code, "revoked_inviter_ineligible"), 1)

        conn = server.get_db()
        cur = conn.cursor()
        eligible = server._invite_inviter_is_eligible(cur, cid, target)
        conn.close()
        self.assertFalse(eligible)
        if action == "suspend":
            self.assertEqual(
                self._all("SELECT account_status FROM users WHERE id = ?", (target,)),
                [("suspended",)],
            )
        else:
            self.assertEqual(
                self._all("SELECT role FROM users WHERE id = ?", (target,)),
                [("student",)],
            )

    def test_05_account_suspension_race_with_invite_creation_revokes_invite(self):
        self._run_create_vs_admin_race("suspend")

    def test_06_platform_role_removal_race_with_invite_creation_revokes_invite(self):
        self._run_create_vs_admin_race("role")


if __name__ == "__main__":
    unittest.main(verbosity=2)
