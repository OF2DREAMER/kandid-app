#!/usr/bin/env python3
"""Phase 1: account deletion preserves communities and clears ownership.

Runs against disposable SQLite by default and PostgreSQL 16 when
KANDID_AUDIT_PG_DSN points at a disposable database.
"""

import os
import secrets
import sys
import threading
import time
import unittest
from urllib.parse import quote

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server
import test_invite_lifecycle_policy4 as _p4

IS_PG = bool(os.environ.get("KANDID_AUDIT_PG_DSN", ""))
REPEATS = int(os.environ.get("KANDID_P1_REPEATS", "3" if IS_PG else "2"))


class Phase1Harness:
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
    _is_member = _p4.Policy4Base._is_member
    _req = _p4.Policy4Base._req


class Phase1AccountDeletionTests(Phase1Harness, unittest.TestCase):
    # --- shared helpers ---------------------------------------------------
    def _delete_account(self, token):
        return self._req(
            "/api/user/delete-account",
            "POST",
            token,
            {"confirmation": "DELETE"},
        )

    def _creator(self, name):
        uid, token = self._user(name)
        self._exec("UPDATE users SET is_creator = 1 WHERE id = ?", (uid,))
        return uid, token

    def _post(self, post_id, uid, cid, caption="phase1 moment"):
        handle = uid.lower()
        self._exec(
            "INSERT INTO posts (id, user_id, author_handle, author_name, main_img, pip_img, "
            "caption, is_private, primary_community_id, campus, moderation_status, created_at) "
            "VALUES (?, ?, ?, ?, 'https://example.test/main.jpg', 'https://example.test/pip.jpg', "
            "?, 0, ?, 'Phase1 Campus', 'active', ?)",
            (post_id, uid, handle, handle.title(), caption, cid, self._now),
        )

    def _room_message(self, message_id, cid, uid, content):
        self._exec(
            "INSERT INTO community_room_messages (id, community_id, user_id, content, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (message_id, cid, uid, content, self._now),
        )

    def _direct_message(self, message_id, sender_id, receiver_id, content):
        self._exec(
            "INSERT INTO messages (id, sender_id, receiver_id, content, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (message_id, sender_id, receiver_id, content, self._now),
        )

    def _assert_no_dangling_creator(self, user_id):
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM communities WHERE creator_id = ?", (user_id,)),
            [(0,)],
            f"dangling creator_id reference remains for {user_id}",
        )

    def _assert_ownerless_community(self, cid, status="active", moderation_status="active"):
        self.assertEqual(
            self._all(
                "SELECT creator_id, creator_handle, status, moderation_status FROM communities WHERE id = ?",
                (cid,),
            ),
            [(None, "", status, moderation_status)],
        )

    def _assert_no_500(self, *results):
        for result in results:
            self.assertNotEqual(result[0], 500, result)
            self.assertNotIn("DeadlockDetected", str(result[1]), result)

    # --- race orchestration (same barriers as policy4 Phase 4) ------------
    @staticmethod
    def _start_call(fn):
        out = {}

        def run():
            try:
                out["result"] = fn()
            except BaseException as exc:
                out["error"] = exc

        thread = threading.Thread(target=run)
        thread.start()
        return thread, out

    @staticmethod
    def _result(out):
        if "error" in out:
            raise out["error"]
        return out["result"]

    @staticmethod
    def _pause_after_factory(attr, paused, release):
        orig = getattr(server, attr)
        lock = threading.Lock()
        state = {"calls": 0}

        def wrapper(*args, **kwargs):
            result = orig(*args, **kwargs)
            trigger = False
            with lock:
                if state["calls"] == 0:
                    trigger = True
                state["calls"] += 1
            if trigger:
                paused.set()
                if not release.wait(30):
                    raise RuntimeError("pause release timed out")
            return result

        return orig, wrapper

    def _wait_for_pg_lock_wait(self, second_thread, second_pids, timeout=20.0):
        import psycopg2

        secure_dsn = server._ensure_secure_sslmode(server.DATABASE_URL)
        watcher = psycopg2.connect(secure_dsn)
        watcher.autocommit = True
        cur = watcher.cursor()
        deadline = time.time() + timeout
        blocked = False
        try:
            while time.time() < deadline:
                for pid in list(second_pids):
                    cur.execute(
                        "SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s",
                        (pid,),
                    )
                    row = cur.fetchone()
                    if row and row[0] == "Lock":
                        blocked = True
                        break
                if blocked:
                    break
                if not second_thread.is_alive():
                    break
                time.sleep(0.02)
        finally:
            cur.close()
            watcher.close()
        return blocked

    def _run_ordered_race(self, first_call, pause_attr, second_call):
        """Pause the first route after it holds its lock; prove the second blocks."""
        paused = threading.Event()
        release = threading.Event()
        orig_attr, wrapper = self._pause_after_factory(pause_attr, paused, release)
        setattr(server, pause_attr, wrapper)

        second_active = {"on": False}
        second_pids = set()
        second_at_db = threading.Event()
        orig_get_db = server.get_db

        def watched_get_db(*args, **kwargs):
            is_second = second_active["on"]
            if is_second and not IS_PG and not second_at_db.is_set():
                second_at_db.set()
            conn = orig_get_db(*args, **kwargs)
            if is_second:
                raw = getattr(conn, "raw_conn", None)
                if raw is not None and hasattr(raw, "get_backend_pid"):
                    try:
                        second_pids.add(raw.get_backend_pid())
                    except Exception:
                        pass
            return conn

        server.get_db = watched_get_db

        first_thread = None
        second_thread = None
        first_out = {}
        second_out = {}
        try:
            first_thread, first_out = self._start_call(first_call)
            self.assertTrue(paused.wait(30), "first route did not reach its lock")

            def second_marked():
                second_active["on"] = True
                return second_call()

            second_thread, second_out = self._start_call(second_marked)
            if IS_PG:
                blocked = self._wait_for_pg_lock_wait(second_thread, second_pids, timeout=20.0)
                self.assertTrue(blocked, "second route did not block on a real PostgreSQL lock")
            else:
                self.assertTrue(
                    second_at_db.wait(20),
                    "second route did not enter the database boundary",
                )
                time.sleep(0.10)
                self.assertTrue(
                    second_thread.is_alive() and "result" not in second_out,
                    "second route completed instead of waiting on the first writer",
                )

            release.set()
            first_thread.join(timeout=30)
            second_thread.join(timeout=30)
            self.assertFalse(first_thread.is_alive(), "first route did not finish")
            self.assertFalse(second_thread.is_alive(), "second route did not finish")
        finally:
            release.set()
            setattr(server, pause_attr, orig_attr)
            server.get_db = orig_get_db
            if first_thread is not None:
                first_thread.join(timeout=30)
            if second_thread is not None:
                second_thread.join(timeout=30)
        return self._result(first_out), self._result(second_out)

    # --- matrix 1: owner with existing community admin --------------------
    def test_01_owner_with_community_admin_preserves_roles_and_content(self):
        suffix = secrets.token_hex(3)
        owner, owner_tok = self._user(f"p1_admin_owner_{suffix}")
        admin, admin_tok = self._user(f"p1_admin_admin_{suffix}")
        moderator, _ = self._user(f"p1_admin_mod_{suffix}")
        member, member_tok = self._user(f"p1_admin_member_{suffix}")
        cid = self._community(f"P1 Admin {suffix}", owner, visibility="public")
        self._exec("UPDATE communities SET members_count = 4, moderation_status = 'active' WHERE id = ?", (cid,))
        self._member(cid, owner, role="owner")
        self._member(cid, admin, role="admin")
        self._member(cid, moderator, role="moderator")
        self._member(cid, member, role="member")

        owner_post = f"post_p1_owner_{suffix}"
        member_post = f"post_p1_member_{suffix}"
        self._post(owner_post, owner, cid, "owner moment")
        self._post(member_post, member, cid, "member moment")
        self._room_message(f"rm_p1_owner_{suffix}", cid, owner, "owner room note")
        self._room_message(f"rm_p1_member_{suffix}", cid, member, "member room note")
        self._direct_message(f"dm_p1_{suffix}", owner, member, "personal note")

        status, body = self._delete_account(owner_tok)
        self.assertEqual(status, 200, body)

        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM sessions WHERE user_id = ?", (owner,)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_members WHERE user_id = ?", (owner,)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM posts WHERE user_id = ?", (owner,)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM messages WHERE sender_id = ? OR receiver_id = ?", (owner, owner)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_room_messages WHERE user_id = ?", (owner,)), [(0,)])

        self.assertEqual(self._all("SELECT COUNT(*) FROM posts WHERE id = ?", (member_post,)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_room_messages WHERE id = ?", (f"rm_p1_member_{suffix}",)), [(1,)])
        self._assert_ownerless_community(cid)
        self.assertEqual(
            self._all("SELECT members_count FROM communities WHERE id = ?", (cid,)),
            [(3,)],
        )
        self.assertEqual(
            self._all("SELECT role, status FROM community_members WHERE community_id = ? ORDER BY role", (cid,)),
            [("admin", "active"), ("member", "active"), ("moderator", "active")],
        )
        self.assertNotIn(("owner", "active"), self._all(
            "SELECT role, status FROM community_members WHERE community_id = ?", (cid,)
        ))
        self._assert_no_dangling_creator(owner)

        st_detail, detail = self._req(f"/api/community/detail?id={quote(cid, safe='')}", "GET", member_tok)
        self.assertEqual(st_detail, 200, detail)
        st_admin, admin_detail = self._req(f"/api/community/detail?id={quote(cid, safe='')}", "GET", admin_tok)
        self.assertEqual(st_admin, 200, admin_detail)

    # --- matrix 2: owner with moderators but no admin ---------------------
    def test_02_owner_with_moderators_no_admin_keeps_moderators(self):
        suffix = secrets.token_hex(3)
        owner, owner_tok = self._user(f"p1_mod_owner_{suffix}")
        mod_a, _ = self._user(f"p1_mod_a_{suffix}")
        mod_b, _ = self._user(f"p1_mod_b_{suffix}")
        cid = self._community(f"P1 Mods {suffix}", owner, visibility="public")
        self._exec("UPDATE communities SET members_count = 3 WHERE id = ?", (cid,))
        self._member(cid, owner, role="owner")
        self._member(cid, mod_a, role="moderator")
        self._member(cid, mod_b, role="moderator")

        status, body = self._delete_account(owner_tok)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(0,)])
        self._assert_ownerless_community(cid)
        self.assertEqual(self._all("SELECT members_count FROM communities WHERE id = ?", (cid,)), [(2,)])
        self.assertEqual(
            self._all("SELECT user_id, role, status FROM community_members WHERE community_id = ? ORDER BY user_id", (cid,)),
            sorted([(mod_a, "moderator", "active"), (mod_b, "moderator", "active")]),
        )
        self._assert_no_dangling_creator(owner)

    # --- matrix 3: owner with ordinary members only -----------------------
    def test_03_owner_with_ordinary_members_only_keeps_members(self):
        suffix = secrets.token_hex(3)
        owner, owner_tok = self._user(f"p1_mem_owner_{suffix}")
        member_a, member_tok = self._user(f"p1_mem_a_{suffix}")
        member_b, _ = self._user(f"p1_mem_b_{suffix}")
        joiner, joiner_tok = self._user(f"p1_mem_joiner_{suffix}")
        cid = self._community(f"P1 Members {suffix}", owner, visibility="public")
        self._exec("UPDATE communities SET members_count = 3 WHERE id = ?", (cid,))
        self._member(cid, owner, role="owner")
        self._member(cid, member_a, role="member")
        self._member(cid, member_b, role="member")
        member_post = f"post_p1_mem_{suffix}"
        self._post(member_post, member_a, cid, "still here")

        status, body = self._delete_account(owner_tok)
        self.assertEqual(status, 200, body)
        self._assert_ownerless_community(cid)
        self.assertEqual(self._all("SELECT members_count FROM communities WHERE id = ?", (cid,)), [(2,)])
        self.assertEqual(
            self._all("SELECT user_id, role, status FROM community_members WHERE community_id = ? ORDER BY user_id", (cid,)),
            sorted([(member_a, "member", "active"), (member_b, "member", "active")]),
        )
        self.assertEqual(self._all("SELECT COUNT(*) FROM posts WHERE id = ?", (member_post,)), [(1,)])
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM community_members WHERE community_id = ? AND role = 'owner'", (cid,)),
            [(0,)],
        )
        self._assert_no_dangling_creator(owner)

        st_detail, detail = self._req(f"/api/community/detail?id={quote(cid, safe='')}", "GET", member_tok)
        self.assertEqual(st_detail, 200, detail)
        st_join, join_body = self._req("/api/community/join", "POST", joiner_tok, {"community_id": cid})
        self.assertEqual(st_join, 200, join_body)
        self.assertTrue(self._is_member(cid, joiner))

    # --- matrix 4: owner with no other members ----------------------------
    def test_04_owner_with_no_other_members_keeps_community(self):
        suffix = secrets.token_hex(3)
        owner, owner_tok = self._user(f"p1_sole_owner_{suffix}")
        cid = self._community(f"P1 Sole {suffix}", owner, visibility="public")
        self._exec("UPDATE communities SET members_count = 1 WHERE id = ?", (cid,))
        self._member(cid, owner, role="owner")

        status, body = self._delete_account(owner_tok)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(0,)])
        self._assert_ownerless_community(cid)
        self.assertEqual(self._all("SELECT members_count FROM communities WHERE id = ?", (cid,)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_members WHERE community_id = ?", (cid,)), [(0,)])
        self._assert_no_dangling_creator(owner)

    # --- matrix 5: user owning multiple active communities ----------------
    def test_05_owner_of_multiple_active_communities_clears_all(self):
        suffix = secrets.token_hex(3)
        owner, owner_tok = self._user(f"p1_multi_owner_{suffix}")
        other_owner, _ = self._user(f"p1_multi_other_owner_{suffix}")
        admin_a, _ = self._user(f"p1_multi_admin_a_{suffix}")
        member_b, _ = self._user(f"p1_multi_member_b_{suffix}")
        member_other, _ = self._user(f"p1_multi_member_other_{suffix}")

        cid_a = self._community(f"P1 Multi A {suffix}", owner, visibility="public")
        cid_b = self._community(f"P1 Multi B {suffix}", owner, visibility="public")
        cid_c = self._community(f"P1 Multi C {suffix}", owner, visibility="public")
        cid_other = self._community(f"P1 Multi Other {suffix}", other_owner, visibility="public")
        self._exec("UPDATE communities SET members_count = 2 WHERE id = ?", (cid_a,))
        self._exec("UPDATE communities SET members_count = 2 WHERE id = ?", (cid_b,))
        self._exec("UPDATE communities SET members_count = 1 WHERE id = ?", (cid_c,))
        self._exec("UPDATE communities SET members_count = 2 WHERE id = ?", (cid_other,))
        self._member(cid_a, owner, role="owner")
        self._member(cid_a, admin_a, role="admin")
        self._member(cid_b, owner, role="owner")
        self._member(cid_b, member_b, role="member")
        self._member(cid_c, owner, role="owner")
        self._member(cid_other, other_owner, role="owner")
        self._member(cid_other, owner, role="member")
        self._member(cid_other, member_other, role="member")

        status, body = self._delete_account(owner_tok)
        self.assertEqual(status, 200, body)
        for cid in (cid_a, cid_b, cid_c):
            self._assert_ownerless_community(cid)
        self.assertEqual(self._all("SELECT creator_id, status FROM communities WHERE id = ?", (cid_other,)), [(other_owner, "active")])
        counts = dict(self._all("SELECT id, members_count FROM communities WHERE id IN (?, ?, ?, ?)", (cid_a, cid_b, cid_c, cid_other)))
        self.assertEqual(counts[cid_a], 1)
        self.assertEqual(counts[cid_b], 1)
        self.assertEqual(counts[cid_c], 0)
        self.assertEqual(counts[cid_other], 1)
        self.assertEqual(self._all("SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?", (cid_a, admin_a)), [("admin", "active")])
        self.assertEqual(self._all("SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?", (cid_b, member_b)), [("member", "active")])
        self.assertEqual(self._all("SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?", (cid_other, other_owner)), [("owner", "active")])
        self._assert_no_dangling_creator(owner)

    # --- matrix 6: user owning active and closed/archived communities -----
    def test_06_owner_of_active_and_closed_communities_clears_all(self):
        suffix = secrets.token_hex(3)
        owner, owner_tok = self._user(f"p1_mixed_owner_{suffix}")
        keeper_active, _ = self._user(f"p1_mixed_active_{suffix}")
        keeper_closed, _ = self._user(f"p1_mixed_closed_{suffix}")
        cid_active = self._community(f"P1 Mixed Active {suffix}", owner, visibility="public")
        cid_closed = self._community(f"P1 Mixed Closed {suffix}", owner, visibility="public")
        self._exec("UPDATE communities SET members_count = 2 WHERE id = ?", (cid_active,))
        self._exec("UPDATE communities SET members_count = 2, status = 'closed', moderation_status = 'archived' WHERE id = ?", (cid_closed,))
        self._member(cid_active, owner, role="owner")
        self._member(cid_active, keeper_active, role="moderator")
        self._member(cid_closed, owner, role="owner")
        self._member(cid_closed, keeper_closed, role="admin")

        status, body = self._delete_account(owner_tok)
        self.assertEqual(status, 200, body)
        self._assert_ownerless_community(cid_active, "active", "active")
        self._assert_ownerless_community(cid_closed, "closed", "archived")
        self.assertEqual(self._all("SELECT members_count FROM communities WHERE id = ?", (cid_active,)), [(1,)])
        self.assertEqual(self._all("SELECT members_count FROM communities WHERE id = ?", (cid_closed,)), [(1,)])
        self.assertEqual(self._all("SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?", (cid_active, keeper_active)), [("moderator", "active")])
        self.assertEqual(self._all("SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?", (cid_closed, keeper_closed)), [("admin", "active")])
        self._assert_no_dangling_creator(owner)

    # --- matrix 7: pending invitations and join requests ------------------
    def test_07_pending_invitations_and_join_requests(self):
        suffix = secrets.token_hex(3)
        owner, owner_tok = self._user(f"p1_pending_owner_{suffix}")
        other_owner, _ = self._user(f"p1_pending_other_{suffix}")
        inviter, _ = self._user(f"p1_pending_inviter_{suffix}")
        requester, _ = self._user(f"p1_pending_requester_{suffix}")
        cid = self._community(f"P1 Pending {suffix}", owner, visibility="public")
        cid_other = self._community(f"P1 Pending Other {suffix}", other_owner, visibility="public")
        self._member(cid, owner, role="owner")
        self._member(cid, inviter, role="admin")
        self._member(cid_other, other_owner, role="owner")
        self._member(cid_other, owner, role="member")

        owner_invite_code, owner_invite_id = self._invite(cid_other, owner)
        other_invite_code, other_invite_id = self._invite(cid, inviter)
        owner_req_id = f"jreq_p1_owner_{suffix}"
        requester_req_id = f"jreq_p1_requester_{suffix}"
        self._exec(
            "INSERT INTO community_join_requests (id, community_id, user_id, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
            (owner_req_id, cid_other, owner, self._now),
        )
        self._exec(
            "INSERT INTO community_join_requests (id, community_id, user_id, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
            (requester_req_id, cid, requester, self._now),
        )

        status, body = self._delete_account(owner_tok)
        self.assertEqual(status, 200, body)
        self._assert_ownerless_community(cid)
        self.assertEqual(self._all("SELECT creator_id, status FROM communities WHERE id = ?", (cid_other,)), [(other_owner, "active")])
        # The deleted user's own invite and join request are removed by the
        # existing deletion contract (user-owned rows), while another user's
        # invite and join request on the preserved community remain pending.
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_invites WHERE id = ?", (owner_invite_id,)), [(0,)])
        self.assertEqual(
            self._all("SELECT status FROM community_invites WHERE id = ?", (other_invite_id,)),
            [("active",)],
        )
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_join_requests WHERE id = ?", (owner_req_id,)), [(0,)])
        self.assertEqual(
            self._all("SELECT status FROM community_join_requests WHERE id = ?", (requester_req_id,)),
            [("pending",)],
        )
        self._assert_no_dangling_creator(owner)

    # --- matrix 8: remaining moderators/admins keep access and powers ----
    def test_08_remaining_moderator_operates_ownerless_community(self):
        suffix = secrets.token_hex(3)
        owner, owner_tok = self._user(f"p1_ops_owner_{suffix}")
        admin, _ = self._user(f"p1_ops_admin_{suffix}")
        moderator, moderator_tok = self._user(f"p1_ops_mod_{suffix}")
        candidate, candidate_tok = self._user(f"p1_ops_candidate_{suffix}")
        invited, invited_tok = self._user(f"p1_ops_invited_{suffix}")
        suspended, suspended_tok = self._user(f"p1_ops_suspended_{suffix}")
        cid = self._community(f"P1 Ops {suffix}", owner, visibility="private")
        self._exec("UPDATE communities SET members_count = 4 WHERE id = ?", (cid,))
        self._member(cid, owner, role="owner")
        self._member(cid, admin, role="admin")
        self._member(cid, moderator, role="moderator")
        self._member(cid, suspended, role="member", status="suspended")
        self._exec(
            "INSERT INTO community_suspensions (id, community_id, user_id, reason) VALUES (?, ?, ?, ?)",
            (f"susp_p1_{suffix}", cid, suspended, "phase1 restore check"),
        )
        invite_code, _ = self._invite(cid, admin)
        request_id = f"jreq_p1_ops_{suffix}"
        self._exec(
            "INSERT INTO community_join_requests (id, community_id, user_id, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
            (request_id, cid, candidate, self._now),
        )

        status, body = self._delete_account(owner_tok)
        self.assertEqual(status, 200, body)
        self._assert_ownerless_community(cid)

        st_req, req_body = self._req(
            "/api/community/join-requests/review",
            "POST",
            moderator_tok,
            {"community_id": cid, "request_id": request_id, "action": "approve"},
        )
        self.assertEqual(st_req, 200, req_body)
        self.assertTrue(self._is_member(cid, candidate))

        st_inv, inv_body = self._req("/api/invite/accept", "POST", invited_tok, {"invite_code": invite_code})
        self.assertEqual(st_inv, 200, inv_body)
        self.assertTrue(self._is_member(cid, invited))

        st_restore, restore_body = self._req(
            "/api/community/moderation/action",
            "POST",
            moderator_tok,
            {
                "community_id": cid,
                "target_type": "user",
                "target_id": suspended,
                "action": "restore",
                "reason": "ownerless restore",
            },
        )
        self.assertEqual(st_restore, 200, restore_body)
        self.assertEqual(
            self._all("SELECT status FROM community_members WHERE community_id = ? AND user_id = ?", (cid, suspended)),
            [("active",)],
        )
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(0,)])
        self._assert_no_dangling_creator(owner)

    # --- matrix 10: transaction rollback restores all affected state ------
    def test_09_transaction_rollback_restores_all_affected_state(self):
        suffix = secrets.token_hex(3)
        owner, owner_tok = self._user(f"p1_rollback_owner_{suffix}")
        member, _ = self._user(f"p1_rollback_member_{suffix}")
        cid = self._community(f"P1 Rollback {suffix}", owner, visibility="public")
        self._exec("UPDATE communities SET members_count = 2 WHERE id = ?", (cid,))
        self._member(cid, owner, role="owner")
        self._member(cid, member, role="member")
        post_id = f"post_p1_rollback_{suffix}"
        self._post(post_id, owner, cid, "rollback moment")

        trigger = f"trg_p1_fail_del_{suffix}"
        func = f"fn_p1_fail_del_{suffix}"
        if IS_PG:
            self._exec(
                f"CREATE OR REPLACE FUNCTION {func}() RETURNS trigger AS $$ "
                "BEGIN RAISE EXCEPTION 'forced rollback'; END; $$ LANGUAGE plpgsql"
            )
            self._exec(
                f"CREATE TRIGGER {trigger} BEFORE DELETE ON users FOR EACH ROW "
                f"WHEN (OLD.id = '{owner}') EXECUTE FUNCTION {func}()"
            )
        else:
            self._exec(
                f"CREATE TRIGGER {trigger} BEFORE DELETE ON users "
                f"WHEN OLD.id = '{owner}' BEGIN SELECT RAISE(ABORT, 'forced rollback'); END"
            )

        try:
            status, body = self._delete_account(owner_tok)
        finally:
            if IS_PG:
                self._exec(f"DROP TRIGGER IF EXISTS {trigger} ON users")
                self._exec(f"DROP FUNCTION IF EXISTS {func}()")
            else:
                self._exec(f"DROP TRIGGER IF EXISTS {trigger}")

        self.assertEqual(status, 500, body)
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM sessions WHERE user_id = ?", (owner,)), [(1,)])
        self.assertEqual(
            self._all("SELECT creator_id, creator_handle, status, members_count FROM communities WHERE id = ?", (cid,)),
            [(owner, owner, "active", 2)],
        )
        self.assertEqual(
            self._all("SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?", (cid, owner)),
            [("owner", "active")],
        )
        self.assertEqual(self._all("SELECT COUNT(*) FROM posts WHERE id = ?", (post_id,)), [(1,)])

        # Retry after the forced failure succeeds and clears ownership.
        retry_status, retry_body = self._delete_account(owner_tok)
        self.assertEqual(retry_status, 200, retry_body)
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(0,)])
        self._assert_ownerless_community(cid)
        self.assertEqual(self._all("SELECT members_count FROM communities WHERE id = ?", (cid,)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM posts WHERE id = ?", (post_id,)), [(0,)])
        self._assert_no_dangling_creator(owner)

    # --- matrix 11: concurrent deletion versus community creation ---------
    def test_10_concurrent_community_creation_versus_account_deletion(self):
        for iteration in range(REPEATS):
            with self.subTest(iteration=iteration, order="creation_first"):
                suffix = f"p1_race_create_first_{iteration}_{secrets.token_hex(2)}"
                owner, owner_tok = self._creator(suffix)
                community_name = f"P1 Race Create {suffix}"

                def create_call(name=community_name, token=owner_tok):
                    return self._req(
                        "/api/community/create",
                        "POST",
                        token,
                        {"name": name, "type": "Interest"},
                    )

                def delete_call(token=owner_tok):
                    return self._delete_account(token)

                create_result, del_result = self._run_ordered_race(
                    create_call, "_lock_user_row", delete_call
                )
                self._assert_no_500(create_result, del_result)
                self.assertEqual(create_result[0], 201, create_result)
                self.assertEqual(del_result[0], 200, del_result)
                rows = self._all(
                    "SELECT creator_id, creator_handle, status, members_count FROM communities WHERE name = ?",
                    (community_name,),
                )
                self.assertEqual(rows, [(None, "", "active", 0)])
                self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(0,)])
                self.assertEqual(self._all("SELECT COUNT(*) FROM community_members WHERE user_id = ?", (owner,)), [(0,)])
                self._assert_no_dangling_creator(owner)

            with self.subTest(iteration=iteration, order="deletion_first"):
                suffix = f"p1_race_del_first_{iteration}_{secrets.token_hex(2)}"
                owner, owner_tok = self._creator(suffix)
                community_name = f"P1 Race Del {suffix}"

                def create_call(name=community_name, token=owner_tok):
                    return self._req(
                        "/api/community/create",
                        "POST",
                        token,
                        {"name": name, "type": "Interest"},
                    )

                def delete_call(token=owner_tok):
                    return self._delete_account(token)

                del_result, create_result = self._run_ordered_race(
                    delete_call, "_lock_user_row", create_call
                )
                self._assert_no_500(del_result, create_result)
                self.assertEqual(del_result[0], 200, del_result)
                self.assertEqual(create_result[0], 401, create_result)
                self.assertEqual(
                    self._all("SELECT COUNT(*) FROM communities WHERE name = ?", (community_name,)),
                    [(0,)],
                )
                self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(0,)])
                self._assert_no_dangling_creator(owner)

    # --- matrix 13: repeated deletion request -----------------------------
    def test_11_repeated_deletion_request_is_safe(self):
        suffix = secrets.token_hex(3)
        owner, owner_tok = self._user(f"p1_repeat_owner_{suffix}")
        member, _ = self._user(f"p1_repeat_member_{suffix}")
        cid = self._community(f"P1 Repeat {suffix}", owner, visibility="public")
        self._exec("UPDATE communities SET members_count = 2 WHERE id = ?", (cid,))
        self._member(cid, owner, role="owner")
        self._member(cid, member, role="member")

        first_status, first_body = self._delete_account(owner_tok)
        self.assertEqual(first_status, 200, first_body)
        second_status, second_body = self._delete_account(owner_tok)
        self.assertEqual(second_status, 401, second_body)
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(0,)])
        self._assert_ownerless_community(cid)
        self.assertEqual(self._all("SELECT members_count FROM communities WHERE id = ?", (cid,)), [(1,)])
        self.assertEqual(
            self._all("SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?", (cid, member)),
            [("member", "active")],
        )
        self._assert_no_dangling_creator(owner)

    # --- matrix 14: authorization boundaries on an ownerless community ---
    def test_12_ownerless_community_authorization_boundaries(self):
        suffix = secrets.token_hex(3)
        owner, owner_tok = self._user(f"p1_auth_owner_{suffix}")
        admin, admin_tok = self._user(f"p1_auth_admin_{suffix}")
        member, member_tok = self._user(f"p1_auth_member_{suffix}")
        candidate, candidate_tok = self._user(f"p1_auth_candidate_{suffix}")
        platform_admin, platform_admin_tok = self._user(f"p1_auth_platform_{suffix}", role="admin")
        cid = self._community(f"P1 Auth {suffix}", owner, visibility="private")
        self._exec("UPDATE communities SET members_count = 3 WHERE id = ?", (cid,))
        self._member(cid, owner, role="owner")
        self._member(cid, admin, role="admin")
        self._member(cid, member, role="member")

        status, body = self._delete_account(owner_tok)
        self.assertEqual(status, 200, body)
        self._assert_ownerless_community(cid)

        # A remaining community admin keeps settings and role powers.
        st_settings, settings_body = self._req(
            "/api/community/settings",
            "POST",
            admin_tok,
            {"community_id": cid, "description": "admin updated ownerless community"},
        )
        self.assertEqual(st_settings, 200, settings_body)
        self.assertEqual(
            self._all("SELECT description FROM communities WHERE id = ?", (cid,)),
            [("admin updated ownerless community",)],
        )
        st_role, role_body = self._req(
            "/api/community/members/role",
            "POST",
            admin_tok,
            {"community_id": cid, "target_user_id": member, "role": "moderator"},
        )
        self.assertEqual(st_role, 200, role_body)
        self.assertEqual(
            self._all("SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?", (cid, member)),
            [("moderator", "active")],
        )

        # A community admin cannot use owner-only powers.
        st_transfer, transfer_body = self._req(
            "/api/community/transfer-ownership",
            "POST",
            admin_tok,
            {"community_id": cid, "new_owner_user_id": candidate, "confirmation": "TRANSFER"},
        )
        self.assertEqual(st_transfer, 403, transfer_body)
        self.assertEqual(transfer_body.get("code"), "OWNER_REQUIRED")
        st_close, close_body = self._req(
            "/api/community/close",
            "POST",
            admin_tok,
            {"community_id": cid, "confirmation": "CLOSE"},
        )
        self.assertEqual(st_close, 403, close_body)
        self.assertEqual(close_body.get("code"), "OWNER_REQUIRED")

        # An ordinary member cannot use admin or owner operations.
        for path, payload in (
            ("/api/community/settings", {"community_id": cid, "description": "member edit"}),
            ("/api/community/members/role", {"community_id": cid, "target_user_id": admin, "role": "member"}),
            ("/api/community/transfer-ownership", {"community_id": cid, "new_owner_user_id": admin, "confirmation": "TRANSFER"}),
            ("/api/community/close", {"community_id": cid, "confirmation": "CLOSE"}),
        ):
            st_denied, denied_body = self._req(path, "POST", member_tok, payload)
            self.assertEqual(st_denied, 403, (path, denied_body))
            self.assertEqual(denied_body.get("code"), "OWNER_REQUIRED", (path, denied_body))

        # A private ownerless community still requires a valid invite to join.
        st_join, join_body = self._req("/api/community/join", "POST", candidate_tok, {"community_id": cid})
        self.assertEqual(st_join, 403, join_body)
        self.assertEqual(join_body.get("code"), "PRIVATE_COMMUNITY_INVITE_REQUIRED")
        invite_code, _ = self._invite(cid, admin)
        st_invite, invite_body = self._req(
            "/api/community/join",
            "POST",
            candidate_tok,
            {"community_id": cid, "invite_code": invite_code},
        )
        self.assertEqual(st_invite, 200, invite_body)
        self.assertTrue(self._is_member(cid, candidate))

        # A platform admin can update settings and transfer an ownerless community.
        st_platform_settings, platform_settings_body = self._req(
            "/api/community/settings",
            "POST",
            platform_admin_tok,
            {"community_id": cid, "description": "platform updated ownerless community"},
        )
        self.assertEqual(st_platform_settings, 200, platform_settings_body)
        self.assertEqual(
            self._all("SELECT description FROM communities WHERE id = ?", (cid,)),
            [("platform updated ownerless community",)],
        )
        st_platform_transfer, platform_transfer_body = self._req(
            "/api/community/transfer-ownership",
            "POST",
            platform_admin_tok,
            {"community_id": cid, "new_owner_user_id": candidate, "confirmation": "TRANSFER"},
        )
        self.assertEqual(st_platform_transfer, 200, platform_transfer_body)
        self.assertEqual(
            self._all("SELECT creator_id, creator_handle FROM communities WHERE id = ?", (cid,)),
            [(candidate, candidate.lower())],
        )
        self.assertEqual(
            self._all("SELECT role FROM community_members WHERE community_id = ? AND user_id = ?", (cid, candidate)),
            [("owner",)],
        )
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (platform_admin,)), [(1,)])
        self.assertNotEqual(owner, platform_admin)


if __name__ == "__main__":
    unittest.main(verbosity=2)
