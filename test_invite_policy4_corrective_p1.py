#!/usr/bin/env python3
"""Policy 4 corrective P1 tests.

Covers confirmed P1 defects with real route handlers on disposable SQLite or
PostgreSQL 16 databases (set KANDID_AUDIT_PG_DSN).
"""

import contextlib
import os
import sys
import threading
import unittest
from urllib.parse import quote

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server
import test_invite_lifecycle_policy4 as _p4


class _Policy4Harness:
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


class Policy4CorrectiveP1Tests(_Policy4Harness, unittest.TestCase):
    def _assert_db_writable(self, uid):
        # A fresh connection must be able to write immediately after the failure.
        self._exec("UPDATE users SET name = name WHERE id = ?", (uid,))

    @contextlib.contextmanager
    def _forced_audit_failure(self):
        original = server._insert_invite_event_strict

        def boom(*args, **kwargs):
            raise RuntimeError("forced invite audit failure")

        server._insert_invite_event_strict = boom
        try:
            yield
        finally:
            server._insert_invite_event_strict = original

    def _role_request(self, owner_tok, cid, target_uid, role):
        return self._req(
            "/api/community/members/role",
            "POST",
            owner_tok,
            {"community_id": cid, "target_user_id": target_uid, "role": role},
        )

    def _close_community(self, owner_tok, cid):
        return self._req(
            "/api/community/close",
            "POST",
            owner_tok,
            {"community_id": cid, "confirmation": "CLOSE", "reason": "test close"},
        )

    def _moderation_action(self, token, cid, target_uid, action):
        return self._req(
            "/api/community/moderation/action",
            "POST",
            token,
            {
                "community_id": cid,
                "target_type": "user",
                "target_id": target_uid,
                "action": action,
            },
        )

    # --- 1. Real role demotion versus invite acceptance -------------------
    def test_01_role_demotion_locks_first_blocks_acceptance_commit(self):
        owner, owner_tok = self._user("p1_role_first_owner")
        inviter, inviter_tok = self._user("p1_role_first_inviter")
        cand, cand_tok = self._user("p1_role_first_cand")
        cid = self._community("P1 Role First", owner, visibility="private")
        self._member(cid, owner, role="owner")
        self._member(cid, inviter, role="admin")
        code, _ = self._invite(cid, inviter)

        orig_revoke = server._revoke_ineligible_invites_for_community
        orig_begin = server._begin_write_transaction
        role_has_locks = threading.Event()
        release_role = threading.Event()
        accept_started = threading.Event()
        role_out, accept_out = {}, {}

        def paused_revoke(*args, **kwargs):
            role_has_locks.set()
            if not release_role.wait(15):
                raise RuntimeError("role pause timed out")
            return orig_revoke(*args, **kwargs)

        def watched_begin(conn):
            accept_started.set()
            return orig_begin(conn)

        def run_role():
            role_out["result"] = self._role_request(owner_tok, cid, inviter, "member")

        def run_accept():
            accept_out["result"] = self._accept(code, cand_tok)

        server._revoke_ineligible_invites_for_community = paused_revoke
        t_role = threading.Thread(target=run_role, name="p1-role-race")
        t_role.start()
        t_accept = None
        try:
            self.assertTrue(role_has_locks.wait(15), "role route did not acquire locks")
            # Start acceptance only after the demotion transaction holds the
            # community lock. It must wait, then observe the committed demotion.
            server._begin_write_transaction = watched_begin
            t_accept = threading.Thread(target=run_accept, name="p1-accept-race")
            t_accept.start()
            self.assertTrue(accept_started.wait(15), "accept route did not start")
            release_role.set()
            t_role.join(timeout=25)
            t_accept.join(timeout=25)
        finally:
            release_role.set()
            server._revoke_ineligible_invites_for_community = orig_revoke
            server._begin_write_transaction = orig_begin
            if t_accept is not None:
                t_accept.join(timeout=25)

        self.assertFalse(t_role.is_alive())
        self.assertEqual(role_out["result"][0], 200, role_out)
        status, body = accept_out["result"]
        self.assertIn(status, (400, 403), body)
        self.assertIn(body.get("code"), ("INVITE_INACTIVE", "INVITE_INVITER_INELIGIBLE"), body)
        self.assertFalse(self._is_member(cid, cand))
        self.assertEqual(self._invite_row(code)[1], "revoked")
        self.assertEqual(self._invite_row(code)[2], 0)
        self.assertEqual(self._event_count(code, "revoked_inviter_ineligible"), 1)
        self.assertEqual(
            self._all(
                "SELECT role FROM community_members WHERE community_id = ? AND user_id = ?",
                (cid, inviter),
            ),
            [("member",)],
        )

    def test_02_acceptance_locks_first_then_demotion_serializes(self):
        owner, owner_tok = self._user("p1_accept_first_owner")
        inviter, inviter_tok = self._user("p1_accept_first_inviter")
        cand, cand_tok = self._user("p1_accept_first_cand")
        cid = self._community("P1 Accept First", owner, visibility="private")
        self._member(cid, owner, role="owner")
        self._member(cid, inviter, role="admin")
        code, _ = self._invite(cid, inviter, max_uses=5)

        orig_track = server.track_invite_event
        orig_begin = server._begin_write_transaction
        accept_has_locks = threading.Event()
        release_accept = threading.Event()
        role_started = threading.Event()
        accept_out, role_out = {}, {}

        def paused_track(*args, **kwargs):
            accept_has_locks.set()
            if not release_accept.wait(15):
                raise RuntimeError("accept pause timed out")
            return orig_track(*args, **kwargs)

        def watched_begin(conn):
            role_started.set()
            return orig_begin(conn)

        def run_accept():
            accept_out["result"] = self._accept(code, cand_tok)

        def run_role():
            role_out["result"] = self._role_request(owner_tok, cid, inviter, "member")

        server.track_invite_event = paused_track
        t_accept = threading.Thread(target=run_accept, name="p1-accept-first")
        t_accept.start()
        t_role = None
        try:
            self.assertTrue(accept_has_locks.wait(15), "accept route did not acquire locks")
            server._begin_write_transaction = watched_begin
            t_role = threading.Thread(target=run_role, name="p1-role-after-accept")
            t_role.start()
            self.assertTrue(role_started.wait(15), "role route did not start")
            release_accept.set()
            t_accept.join(timeout=25)
            t_role.join(timeout=25)
        finally:
            release_accept.set()
            server.track_invite_event = orig_track
            server._begin_write_transaction = orig_begin
            if t_role is not None:
                t_role.join(timeout=25)

        self.assertFalse(t_accept.is_alive())
        self.assertEqual(accept_out["result"][0], 200, accept_out)
        self.assertEqual(role_out["result"][0], 200, role_out)
        self.assertTrue(self._is_member(cid, cand))
        self.assertEqual(
            self._all(
                "SELECT role FROM community_members WHERE community_id = ? AND user_id = ?",
                (cid, inviter),
            ),
            [("member",)],
        )
        self.assertEqual(self._invite_row(code)[1], "revoked")
        self.assertEqual(self._invite_row(code)[2], 1)
        self.assertEqual(self._event_count(code, "revoked_inviter_ineligible"), 1)

    # --- 2. Legacy name / canonical ID collision --------------------------
    def test_03_invite_collision_fails_closed_and_valid_legacy_ref_works(self):
        owner_a, tok_a = self._user("p1_coll_owner_a")
        owner_b, tok_b = self._user("p1_coll_owner_b")
        cand, cand_tok = self._user("p1_coll_cand")
        cid_b = self._community("P1 Collision B", owner_b, visibility="private")
        # Community A's legacy name is community B's canonical ID.
        cid_a = self._community(cid_b, owner_a, visibility="private")
        self._member(cid_a, owner_a, role="owner")
        self._member(cid_b, owner_b, role="owner")
        code, _ = self._legacy_invite(cid_b, owner_a)

        status, body = self._req("/api/invite/preview?code=" + code, "GET", cand_tok)
        self.assertEqual(status, 404, body)
        self.assertNotEqual(body.get("community", {}).get("id"), cid_b, body)

        status, body = self._accept(code, cand_tok)
        self.assertEqual(status, 404, body)
        self.assertFalse(self._is_member(cid_a, cand))
        self.assertFalse(self._is_member(cid_b, cand))
        self.assertEqual(self._invite_row(code)[1], "active")
        self.assertEqual(self._invite_row(code)[2], 0)
        self.assertEqual(self._event_count(code), 0)

        status, body = self._req(
            "/api/community/join", "POST", cand_tok,
            {"community_id": cid_b, "invite_code": code},
        )
        self.assertEqual(status, 400, body)
        self.assertEqual(body.get("code"), "INVITE_COMMUNITY_MISMATCH", body)
        self.assertFalse(self._is_member(cid_b, cand))

        status, body = self._req(
            "/api/community/join-request", "POST", cand_tok,
            {"community_id": cid_b, "invite_code": code},
        )
        self.assertEqual(status, 400, body)
        self.assertEqual(body.get("code"), "INVITE_COMMUNITY_MISMATCH", body)
        self.assertEqual(
            self._all(
                "SELECT 1 FROM community_join_requests WHERE community_id = ? AND user_id = ?",
                (cid_b, cand),
            ),
            [],
        )

        status, body = self._req(
            "/api/community/invites?community_id=" + quote(cid_a, safe=""),
            "GET", tok_a,
        )
        self.assertEqual(status, 200, body)
        self.assertNotIn(code, {inv.get("invite_code") for inv in body.get("invites", [])}, body)
        status, body = self._req(
            "/api/community/invites?community_id=" + quote(cid_b, safe=""),
            "GET", tok_b,
        )
        self.assertEqual(status, 200, body)
        self.assertNotIn(code, {inv.get("invite_code") for inv in body.get("invites", [])}, body)

        # Cleanup must not redirect the ambiguous reference to another community.
        server.cleanup_ineligible_invites()
        self.assertEqual(self._invite_row(code)[1], "active")
        self.assertEqual(self._event_count(code), 0)

        # A valid unambiguous legacy name reference still works.
        owner_c, _ = self._user("p1_legacy_owner_c")
        legacy_name = "P1 Unique Legacy Name " + self.tag
        cid_c = self._community(legacy_name, owner_c, visibility="private")
        self._member(cid_c, owner_c, role="owner")
        valid_code, _ = self._legacy_invite(legacy_name, owner_c)
        status, body = self._req("/api/invite/preview?code=" + valid_code, "GET", cand_tok)
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("is_valid"), body)
        self.assertEqual(body.get("community", {}).get("id"), cid_c, body)
        status, body = self._accept(valid_code, cand_tok)
        self.assertEqual(status, 200, body)
        self.assertTrue(self._is_member(cid_c, cand))

    # --- 3. Community-suspended platform administrator --------------------
    def test_04_suspended_platform_admin_cannot_create_or_consume(self):
        owner, owner_tok = self._user("p1_susp_owner")
        admin_uid, admin_tok = self._user("p1_susp_platform_admin", role="admin")
        cand, cand_tok = self._user("p1_susp_cand")
        cid = self._community("P1 Suspend Admin", owner, visibility="private")
        self._member(cid, owner, role="owner")
        self._member(cid, admin_uid, role="member")

        status, body = self._req(
            "/api/invite/create", "POST", admin_tok, {"community_id": cid}
        )
        self.assertEqual(status, 201, body)
        old_code = body.get("invite_code") or body.get("invite", {}).get("invite_code")
        self.assertTrue(old_code, body)

        status, body = self._moderation_action(owner_tok, cid, admin_uid, "suspend")
        self.assertEqual(status, 200, body)
        self.assertEqual(self._invite_row(old_code)[1], "revoked")
        self.assertEqual(self._event_count(old_code, "revoked_inviter_ineligible"), 1)

        status, body = self._req(
            "/api/invite/create", "POST", admin_tok, {"community_id": cid}
        )
        self.assertEqual(status, 403, body)
        self.assertFalse(body.get("success"), body)

        # A still-active invite must not be consumable by a suspended admin.
        active_code, _ = self._invite(cid, admin_uid)
        status, body = self._req("/api/invite/preview?code=" + active_code, "GET", cand_tok)
        self.assertIn(status, (200, 400, 403), body)
        self.assertEqual(self._invite_row(active_code)[1], "revoked")
        self.assertEqual(self._event_count(active_code, "revoked_inviter_ineligible"), 1)
        if status == 200:
            self.assertFalse(body.get("is_valid"), body)

        active_code2, _ = self._invite(cid, admin_uid)
        status, body = self._accept(active_code2, cand_tok)
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "INVITE_INVITER_INELIGIBLE", body)
        self.assertEqual(self._invite_row(active_code2)[1], "revoked")
        self.assertEqual(self._event_count(active_code2, "revoked_inviter_ineligible"), 1)
        self.assertFalse(self._is_member(cid, cand))

        active_code3, _ = self._invite(cid, admin_uid)
        status, body = self._req(
            "/api/community/join", "POST", cand_tok,
            {"community_id": cid, "invite_code": active_code3},
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "INVITE_INVITER_INELIGIBLE", body)
        self.assertEqual(self._invite_row(active_code3)[1], "revoked")
        self.assertFalse(self._is_member(cid, cand))

        # Restoring eligibility must not reactivate old revoked invites.
        status, body = self._moderation_action(owner_tok, cid, admin_uid, "restore")
        self.assertEqual(status, 200, body)
        self.assertEqual(self._invite_row(old_code)[1], "revoked")
        self.assertEqual(self._event_count(old_code, "revoked_inviter_ineligible"), 1)
        status, body = self._accept(old_code, cand_tok)
        self.assertIn(status, (400, 403), body)
        self.assertFalse(self._is_member(cid, cand))

    # --- 4. Audit-failure rollback and lock release on every route --------
    def test_05_listing_audit_failure_rolls_back_and_releases_lock(self):
        owner, owner_tok = self._user("p1_audit_list_owner")
        member, _ = self._user("p1_audit_list_member")
        cid = self._community("P1 Audit List", owner, visibility="private")
        self._member(cid, owner, role="owner")
        self._member(cid, member, role="admin")
        code, _ = self._invite(cid, member)
        self._exec(
            "UPDATE community_members SET role = 'member' WHERE community_id = ? AND user_id = ?",
            (cid, member),
        )
        with self._forced_audit_failure():
            status, body = self._req(
                "/api/community/invites?community_id=" + quote(cid, safe=""),
                "GET", owner_tok,
            )
            self.assertEqual(status, 500, body)
        self.assertEqual(self._invite_row(code)[1], "active")
        self.assertEqual(self._event_count(code), 0)
        self._assert_db_writable(owner)

    def test_06_preview_audit_failure_rolls_back_and_releases_lock(self):
        owner, _ = self._user("p1_audit_prev_owner")
        member, _ = self._user("p1_audit_prev_member")
        cand, cand_tok = self._user("p1_audit_prev_cand")
        cid = self._community("P1 Audit Preview", owner, visibility="private")
        self._member(cid, owner, role="owner")
        self._member(cid, member, role="admin")
        code, _ = self._invite(cid, member)
        self._exec(
            "UPDATE community_members SET role = 'member' WHERE community_id = ? AND user_id = ?",
            (cid, member),
        )
        with self._forced_audit_failure():
            status, body = self._req("/api/invite/preview?code=" + code, "GET", cand_tok)
            self.assertEqual(status, 500, body)
        self.assertEqual(self._invite_row(code)[1], "active")
        self.assertEqual(self._event_count(code), 0)
        self._assert_db_writable(owner)

    def test_07_moderation_audit_failure_rolls_back_and_releases_lock(self):
        owner, owner_tok = self._user("p1_audit_mod_owner")
        member, _ = self._user("p1_audit_mod_member")
        cid = self._community("P1 Audit Moderation", owner, visibility="public")
        self._member(cid, owner, role="owner")
        self._member(cid, member, role="member")
        code, _ = self._invite(cid, member)
        with self._forced_audit_failure():
            status, body = self._moderation_action(owner_tok, cid, member, "suspend")
            self.assertEqual(status, 500, body)
        self.assertEqual(self._invite_row(code)[1], "active")
        self.assertEqual(self._event_count(code), 0)
        self.assertEqual(
            self._all(
                "SELECT status FROM community_members WHERE community_id = ? AND user_id = ?",
                (cid, member),
            ),
            [("active",)],
        )
        self.assertEqual(
            self._all(
                "SELECT 1 FROM community_suspensions WHERE community_id = ? AND user_id = ?",
                (cid, member),
            ),
            [],
        )
        self._assert_db_writable(owner)

    def test_08_invite_create_audit_failure_rolls_back_and_releases_lock(self):
        owner, owner_tok = self._user("p1_audit_create_owner")
        cid = self._community("P1 Audit Create", owner, visibility="public")
        self._member(cid, owner, role="owner")
        with self._forced_audit_failure():
            status, body = self._req(
                "/api/invite/create", "POST", owner_tok, {"community_id": cid}
            )
            self.assertEqual(status, 500, body)
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM community_invites WHERE community_id = ?", (cid,)),
            [(0,)],
        )
        self._assert_db_writable(owner)

    def test_09_join_review_audit_failure_rolls_back_and_releases_lock(self):
        owner, owner_tok = self._user("p1_audit_review_owner")
        member, _ = self._user("p1_audit_review_member")
        cand, cand_tok = self._user("p1_audit_review_cand")
        cid = self._community("P1 Audit Review", owner, visibility="private")
        self._member(cid, owner, role="owner")
        self._member(cid, member, role="admin")
        code, _ = self._invite(cid, member)
        status, body = self._req(
            "/api/community/join-request", "POST", cand_tok,
            {"community_id": cid, "invite_code": code},
        )
        self.assertEqual(status, 201, body)
        self._exec(
            "UPDATE community_members SET role = 'member' WHERE community_id = ? AND user_id = ?",
            (cid, member),
        )
        req_row = self._all(
            "SELECT id, status FROM community_join_requests WHERE community_id = ? AND user_id = ?",
            (cid, cand),
        )[0]
        with self._forced_audit_failure():
            status, body = self._req(
                "/api/community/join-requests/review", "POST", owner_tok,
                {"community_id": cid, "request_id": req_row[0], "action": "approve"},
            )
            self.assertEqual(status, 500, body)
        self.assertFalse(self._is_member(cid, cand))
        self.assertEqual(
            self._all(
                "SELECT status FROM community_join_requests WHERE id = ?",
                (req_row[0],),
            ),
            [("pending",)],
        )
        self.assertEqual(self._invite_row(code)[1], "active")
        self.assertEqual(self._invite_row(code)[2], 0)
        self.assertEqual(self._event_count(code), 0)
        self._assert_db_writable(owner)

    # --- 5. Closed and archived community admission -----------------------
    def test_10_closed_and_archived_invite_acceptance_rejected(self):
        owner, owner_tok = self._user("p1_closed_inv_owner")
        cand, cand_tok = self._user("p1_closed_inv_cand")
        cid = self._community("P1 Closed Invite", owner, visibility="private")
        self._member(cid, owner, role="owner")
        code, _ = self._invite(cid, owner)

        status, body = self._close_community(owner_tok, cid)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._invite_row(code)[1], "revoked")
        self.assertEqual(self._event_count(code, "revoked_inviter_ineligible"), 1)

        status, body = self._accept(code, cand_tok)
        self.assertIn(status, (400, 403), body)
        self.assertFalse(self._is_member(cid, cand))

        # Active legacy invite rows must also fail closed on acceptance.
        active_code, _ = self._invite(cid, owner)
        status, body = self._accept(active_code, cand_tok)
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "COMMUNITY_CLOSED", body)
        self.assertEqual(self._invite_row(active_code)[1], "revoked")
        self.assertEqual(self._event_count(active_code, "revoked_inviter_ineligible"), 1)
        self.assertFalse(self._is_member(cid, cand))

        # Existing direct-join behavior is preserved.
        status, body = self._req(
            "/api/community/join", "POST", cand_tok, {"community_id": cid}
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "COMMUNITY_CLOSED", body)

        # Archived moderation state is also blocked and its invite revoked.
        owner2, _ = self._user("p1_arch_inv_owner")
        cid2 = self._community("P1 Archived Invite", owner2, visibility="private")
        self._member(cid2, owner2, role="owner")
        code2, _ = self._invite(cid2, owner2)
        self._exec("UPDATE communities SET moderation_status = 'archived' WHERE id = ?", (cid2,))
        status, body = self._accept(code2, cand_tok)
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "COMMUNITY_CLOSED", body)
        self.assertEqual(self._invite_row(code2)[1], "revoked")
        self.assertEqual(self._event_count(code2, "revoked_inviter_ineligible"), 1)
        self.assertFalse(self._is_member(cid2, cand))

    def test_11_closed_and_archived_join_request_approval_rejected(self):
        owner, owner_tok = self._user("p1_closed_req_owner")
        cand, cand_tok = self._user("p1_closed_req_cand")
        cid = self._community("P1 Closed Request", owner, visibility="private")
        self._member(cid, owner, role="owner")
        code, _ = self._invite(cid, owner)
        status, body = self._req(
            "/api/community/join-request", "POST", cand_tok,
            {"community_id": cid, "invite_code": code},
        )
        self.assertEqual(status, 201, body)
        req_id = self._all(
            "SELECT id FROM community_join_requests WHERE community_id = ? AND user_id = ?",
            (cid, cand),
        )[0][0]

        status, body = self._close_community(owner_tok, cid)
        self.assertEqual(status, 200, body)
        status, body = self._req(
            "/api/community/join-requests/review", "POST", owner_tok,
            {"community_id": cid, "request_id": req_id, "action": "approve"},
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "COMMUNITY_CLOSED", body)
        self.assertFalse(self._is_member(cid, cand))
        self.assertEqual(
            self._all("SELECT status FROM community_join_requests WHERE id = ?", (req_id,)),
            [("pending",)],
        )

        owner2, owner2_tok = self._user("p1_arch_req_owner")
        cid2 = self._community("P1 Archived Request", owner2, visibility="private")
        self._member(cid2, owner2, role="owner")
        code2, _ = self._invite(cid2, owner2)
        status, body = self._req(
            "/api/community/join-request", "POST", cand_tok,
            {"community_id": cid2, "invite_code": code2},
        )
        self.assertEqual(status, 201, body)
        req_id2 = self._all(
            "SELECT id FROM community_join_requests WHERE community_id = ? AND user_id = ?",
            (cid2, cand),
        )[0][0]
        self._exec("UPDATE communities SET moderation_status = 'archived' WHERE id = ?", (cid2,))
        status, body = self._req(
            "/api/community/join-requests/review", "POST", owner2_tok,
            {"community_id": cid2, "request_id": req_id2, "action": "approve"},
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "COMMUNITY_CLOSED", body)
        self.assertEqual(self._invite_row(code2)[1], "revoked")
        self.assertEqual(self._event_count(code2, "revoked_inviter_ineligible"), 1)
        self.assertFalse(self._is_member(cid2, cand))
        self.assertEqual(
            self._all("SELECT status FROM community_join_requests WHERE id = ?", (req_id2,)),
            [("pending",)],
        )

    # --- 6. Restoration never reactivates revoked invites -----------------
    def test_12_restoration_never_reactivates_revoked_invites(self):
        owner, owner_tok = self._user("p1_restore_owner")
        member, member_tok = self._user("p1_restore_member")
        cand, cand_tok = self._user("p1_restore_cand")
        cid = self._community("P1 Restore Invite", owner, visibility="public")
        self._member(cid, owner, role="owner")
        self._member(cid, member, role="member")
        old_code, _ = self._invite(cid, member)

        status, body = self._moderation_action(owner_tok, cid, member, "suspend")
        self.assertEqual(status, 200, body)
        self.assertEqual(self._invite_row(old_code)[1], "revoked")
        self.assertEqual(self._event_count(old_code, "revoked_inviter_ineligible"), 1)

        status, body = self._moderation_action(owner_tok, cid, member, "restore")
        self.assertEqual(status, 200, body)
        self.assertEqual(
            self._all(
                "SELECT status FROM community_members WHERE community_id = ? AND user_id = ?",
                (cid, member),
            ),
            [("active",)],
        )
        self.assertEqual(self._invite_row(old_code)[1], "revoked")
        self.assertEqual(self._event_count(old_code, "revoked_inviter_ineligible"), 1)
        server.cleanup_ineligible_invites()
        self.assertEqual(self._invite_row(old_code)[1], "revoked")
        self.assertEqual(self._event_count(old_code, "revoked_inviter_ineligible"), 1)

        status, body = self._accept(old_code, cand_tok)
        self.assertIn(status, (400, 403), body)
        self.assertFalse(self._is_member(cid, cand))

        # New eligibility creates a new invite; the old invite stays revoked.
        status, body = self._req(
            "/api/invite/create", "POST", member_tok, {"community_id": cid}
        )
        self.assertEqual(status, 201, body)
        new_code = body.get("invite_code") or body.get("invite", {}).get("invite_code")
        self.assertNotEqual(new_code, old_code)
        self.assertEqual(self._invite_row(new_code)[1], "active")
        status, body = self._accept(new_code, cand_tok)
        self.assertEqual(status, 200, body)
        self.assertTrue(self._is_member(cid, cand))
        self.assertEqual(self._invite_row(old_code)[1], "revoked")
        self.assertEqual(self._event_count(old_code, "revoked_inviter_ineligible"), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
