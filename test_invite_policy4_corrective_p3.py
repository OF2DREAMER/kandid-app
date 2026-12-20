#!/usr/bin/env python3
"""Policy 4 corrective Phase 3 lock-order race tests.

Uses real route handlers, deterministic pause/release barriers, and a disposable
SQLite or PostgreSQL 16 database (set KANDID_AUDIT_PG_DSN).
"""

import os
import secrets
import sys
import threading
import time
import unittest

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server
import test_invite_lifecycle_policy4 as _p4

IS_PG = bool(os.environ.get("KANDID_AUDIT_PG_DSN", ""))
REPEATS = int(os.environ.get("KANDID_P3_REPEATS", "5" if IS_PG else "2"))


class _Policy4P3Harness:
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
    _invite_row = _p4.Policy4Base._invite_row
    _event_count = _p4.Policy4Base._event_count
    _is_member = _p4.Policy4Base._is_member
    _req = _p4.Policy4Base._req
    _accept = _p4.Policy4Base._accept


class Policy4CorrectiveP3Tests(_Policy4P3Harness, unittest.TestCase):
    def _delete_account(self, token):
        return self._req(
            "/api/user/delete-account",
            "POST",
            token,
            {"confirmation": "DELETE"},
        )

    def _assert_no_500(self, *results):
        for result in results:
            self.assertNotEqual(result[0], 500, result)
            self.assertNotIn("DeadlockDetected", str(result[1]), result)

    @staticmethod
    def _start_call(fn):
        out = {}

        def run():
            try:
                out["result"] = fn()
            except BaseException as exc:  # keep worker failures visible
                out["error"] = exc

        thread = threading.Thread(target=run)
        thread.start()
        return thread, out

    @staticmethod
    def _result(out):
        if "error" in out:
            raise out["error"]
        return out["result"]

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

    def _run_ordered_race(self, first_call, pause_attr, wrapper_factory, second_call):
        """Pause the first route, prove the second blocks on a real lock, release."""
        paused = threading.Event()
        release = threading.Event()
        orig = getattr(server, pause_attr)
        setattr(server, pause_attr, wrapper_factory(orig, paused, release))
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
            self.assertTrue(paused.wait(30), "first route did not reach the pause point")

            def second_marked():
                second_active["on"] = True
                return second_call()

            second_thread, second_out = self._start_call(second_marked)
            if IS_PG:
                blocked = self._wait_for_pg_lock_wait(second_thread, second_pids, timeout=20.0)
                self.assertTrue(
                    blocked,
                    "second route did not block on a real PostgreSQL lock",
                )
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
            setattr(server, pause_attr, orig)
            server.get_db = orig_get_db
            if second_thread is not None:
                second_thread.join(timeout=30)
            if first_thread is not None:
                first_thread.join(timeout=30)
        return self._result(first_out), self._result(second_out)

    @staticmethod
    def _first_call_before_factory(orig, paused, release):
        lock = threading.Lock()
        state = {"calls": 0}

        def wrapper(*args, **kwargs):
            should_pause = False
            with lock:
                if state["calls"] == 0:
                    should_pause = True
                state["calls"] += 1
            if should_pause:
                paused.set()
                if not release.wait(20):
                    raise RuntimeError("pause release timed out")
            return orig(*args, **kwargs)

        return wrapper

    @staticmethod
    def _community_joined_factory(orig, paused, release):
        def wrapper(conn, invite_id, invite_code, event_type, user_id="", commit=True, cursor=None):
            if event_type == "community_joined" and not paused.is_set():
                paused.set()
                if not release.wait(20):
                    raise RuntimeError("pause release timed out")
            return orig(
                conn,
                invite_id,
                invite_code,
                event_type,
                user_id,
                commit=commit,
                cursor=cursor,
            )

        return wrapper

    # --- 1. Acceptance versus account suspension ---------------------------
    def _acceptance_vs_admin_order(self, action, acceptance_first, iteration):
        suffix = f"{action}_{'accept_first' if acceptance_first else 'admin_first'}_{iteration}_{secrets.token_hex(2)}"
        if action == "suspend":
            actor, actor_tok = self._admin(f"p3_{suffix}_actor", role="admin")
            admin_path = None
            admin_payload = {"status": "suspended", "reason": "p3 race"}
        else:
            actor, actor_tok = self._admin(f"p3_{suffix}_actor", role="founder")
            admin_path = None
            admin_payload = {"role": "student", "reason": "p3 race"}
        inviter, _ = self._user(f"p3_{suffix}_inviter", role="admin")
        owner, _ = self._user(f"p3_{suffix}_owner")
        cid = self._community(f"P3 {action} {suffix}", owner, visibility="private")
        self._member(cid, owner, role="owner")
        self._member(cid, inviter, role="member")
        code, _ = self._invite(cid, inviter, max_uses=5)
        cand, cand_tok = self._user(f"p3_{suffix}_cand")
        if action == "suspend":
            admin_path = f"/api/admin/users/{inviter}/status"
        else:
            admin_path = f"/api/admin/users/{inviter}/role"

        def accept_call():
            return self._accept(code, cand_tok)

        def admin_call():
            return self._req(admin_path, "POST", actor_tok, admin_payload)

        if acceptance_first:
            accept_result, admin_result = self._run_ordered_race(
                accept_call,
                "track_invite_event",
                self._community_joined_factory,
                admin_call,
            )
            self._assert_no_500(accept_result, admin_result)
            self.assertEqual(accept_result[0], 200, accept_result)
            self.assertEqual(admin_result[0], 200, admin_result)
            self.assertTrue(self._is_member(cid, cand))
            self.assertEqual(self._invite_row(code)[1], "revoked")
            self.assertEqual(self._invite_row(code)[2], 1)
            self.assertEqual(self._event_count(code, "community_joined"), 1)
            self.assertEqual(self._event_count(code, "revoked_inviter_ineligible"), 1)
            if action == "suspend":
                self.assertEqual(
                    self._all("SELECT account_status FROM users WHERE id = ?", (inviter,)),
                    [("suspended",)],
                )
            else:
                self.assertEqual(
                    self._all("SELECT role FROM users WHERE id = ?", (inviter,)),
                    [("student",)],
                )
        else:
            admin_result, accept_result = self._run_ordered_race(
                admin_call,
                "_revoke_ineligible_invites_for_community",
                self._first_call_before_factory,
                accept_call,
            )
            self._assert_no_500(accept_result, admin_result)
            self.assertEqual(admin_result[0], 200, admin_result)
            self.assertIn(accept_result[0], (400, 403), accept_result)
            self.assertIn(
                accept_result[1].get("code"),
                ("INVITE_INACTIVE", "INVITE_INVITER_INELIGIBLE"),
                accept_result,
            )
            self.assertFalse(self._is_member(cid, cand))
            self.assertEqual(self._invite_row(code)[1], "revoked")
            self.assertEqual(self._invite_row(code)[2], 0)
            self.assertEqual(self._event_count(code, "community_joined"), 0)
            self.assertEqual(self._event_count(code, "revoked_inviter_ineligible"), 1)
            if action == "suspend":
                self.assertEqual(
                    self._all("SELECT account_status FROM users WHERE id = ?", (inviter,)),
                    [("suspended",)],
                )
            else:
                self.assertEqual(
                    self._all("SELECT role FROM users WHERE id = ?", (inviter,)),
                    [("student",)],
                )

    def test_01_acceptance_versus_account_suspension_both_orders(self):
        for iteration in range(REPEATS):
            with self.subTest(iteration=iteration):
                self._acceptance_vs_admin_order("suspend", True, iteration)
                self._acceptance_vs_admin_order("suspend", False, iteration)

    def test_02_acceptance_versus_platform_role_removal_both_orders(self):
        for iteration in range(REPEATS):
            with self.subTest(iteration=iteration):
                self._acceptance_vs_admin_order("role", True, iteration)
                self._acceptance_vs_admin_order("role", False, iteration)

    # --- 3. Account deletion versus invite creation -----------------------
    def _deletion_vs_creation_order(self, create_first, iteration):
        suffix = f"{'create_first' if create_first else 'delete_first'}_{iteration}_{secrets.token_hex(2)}"
        owner, _ = self._user(f"p3_delcreate_{suffix}_owner")
        cid = self._community(f"P3 DelCreate {suffix}", owner, visibility="public")
        self._member(cid, owner, role="owner")
        target, target_tok = self._user(f"p3_delcreate_{suffix}_target")
        self._member(cid, target, role="member")

        def create_call():
            return self._req("/api/invite/create", "POST", target_tok, {"community_id": cid})

        def delete_call():
            return self._delete_account(target_tok)

        if create_first:
            create_result, delete_result = self._run_ordered_race(
                create_call,
                "_lock_community_rows",
                self._first_call_before_factory,
                delete_call,
            )
            self._assert_no_500(create_result, delete_result)
            self.assertEqual(create_result[0], 201, create_result)
            self.assertEqual(delete_result[0], 200, delete_result)
            code = create_result[1].get("invite_code") or create_result[1].get("invite", {}).get("invite_code")
            self.assertTrue(code, create_result)
            self.assertEqual(
                self._all("SELECT COUNT(*) FROM community_invites WHERE invite_code = ?", (code,)),
                [(0,)],
            )
        else:
            delete_result, create_result = self._run_ordered_race(
                delete_call,
                "_lock_community_rows",
                self._first_call_before_factory,
                create_call,
            )
            self._assert_no_500(create_result, delete_result)
            self.assertEqual(delete_result[0], 200, delete_result)
            self.assertEqual(create_result[0], 401, create_result)
            self.assertEqual(
                self._all("SELECT COUNT(*) FROM community_invites WHERE inviter_user_id = ?", (target,)),
                [(0,)],
            )

        # Account deletion is atomic: the deleting user and all direct rows are gone,
        # while the community and its owner remain.
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (target,)), [(0,)])
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM sessions WHERE user_id = ?", (target,)),
            [(0,)],
        )
        self.assertEqual(
            self._all(
                "SELECT COUNT(*) FROM community_members WHERE community_id = ? AND user_id = ?",
                (cid, target),
            ),
            [(0,)],
        )
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (cid,)), [(1,)])

    def test_03_account_deletion_versus_invite_creation_both_orders(self):
        for iteration in range(REPEATS):
            with self.subTest(iteration=iteration):
                self._deletion_vs_creation_order(True, iteration)
                self._deletion_vs_creation_order(False, iteration)

    # --- 4. Account deletion versus admin suspension ----------------------
    def _deletion_vs_suspension_order(self, delete_first, iteration):
        suffix = f"{'delete_first' if delete_first else 'suspend_first'}_{iteration}_{secrets.token_hex(2)}"
        actor, actor_tok = self._admin(f"p3_delsusp_{suffix}_actor", role="admin")
        owner, _ = self._user(f"p3_delsusp_{suffix}_owner")
        cid = self._community(f"P3 DelSusp {suffix}", owner, visibility="public")
        self._member(cid, owner, role="owner")
        target, target_tok = self._user(f"p3_delsusp_{suffix}_target")
        self._member(cid, target, role="member")
        code, _ = self._invite(cid, target, max_uses=5)
        admin_path = f"/api/admin/users/{target}/status"

        def delete_call():
            return self._delete_account(target_tok)

        def admin_call():
            return self._req(
                admin_path,
                "POST",
                actor_tok,
                {"status": "suspended", "reason": "p3 race"},
            )

        if delete_first:
            delete_result, admin_result = self._run_ordered_race(
                delete_call,
                "_lock_community_rows",
                self._first_call_before_factory,
                admin_call,
            )
            self._assert_no_500(delete_result, admin_result)
            self.assertEqual(delete_result[0], 200, delete_result)
            self.assertEqual(admin_result[0], 404, admin_result)
            self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (target,)), [(0,)])
        else:
            admin_result, delete_result = self._run_ordered_race(
                admin_call,
                "_revoke_ineligible_invites_for_community",
                self._first_call_before_factory,
                delete_call,
            )
            self._assert_no_500(admin_result, delete_result)
            self.assertEqual(admin_result[0], 200, admin_result)
            self.assertIn(delete_result[0], (200, 401), delete_result)
            if delete_result[0] == 200:
                self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (target,)), [(0,)])
                self.assertEqual(
                    self._all(
                        "SELECT COUNT(*) FROM community_members WHERE community_id = ? AND user_id = ?",
                        (cid, target),
                    ),
                    [(0,)],
                )
                self.assertIsNone(self._invite_row(code))
            else:
                # Admin suspension won before deletion authenticated. Deletion
                # changed nothing; the suspended user remains intact apart from
                # the admin action.
                self.assertEqual(
                    self._all("SELECT account_status FROM users WHERE id = ?", (target,)),
                    [("suspended",)],
                )
                self.assertEqual(
                    self._all(
                        "SELECT COUNT(*) FROM community_members WHERE community_id = ? AND user_id = ?",
                        (cid, target),
                    ),
                    [(1,)],
                )
                self.assertEqual(self._invite_row(code)[1], "revoked")
            self.assertEqual(
                self._all("SELECT COUNT(*) FROM sessions WHERE user_id = ?", (target,)),
                [(0,)],
            )

    def test_04_account_deletion_versus_admin_suspension_both_orders(self):
        for iteration in range(REPEATS):
            with self.subTest(iteration=iteration):
                self._deletion_vs_suspension_order(True, iteration)
                self._deletion_vs_suspension_order(False, iteration)

    # --- 5. Acceptance versus account deletion ----------------------------
    def _acceptance_vs_deletion_order(self, acceptance_first, iteration):
        suffix = f"{'accept_first' if acceptance_first else 'delete_first'}_{iteration}_{secrets.token_hex(2)}"
        owner, _ = self._user(f"p3_accdel_{suffix}_owner")
        cid = self._community(f"P3 AccDel {suffix}", owner, visibility="private")
        self._member(cid, owner, role="owner")
        inviter, inviter_tok = self._user(f"p3_accdel_{suffix}_inviter")
        self._member(cid, inviter, role="admin")
        code, invite_id = self._invite(cid, inviter, max_uses=5)
        cand, cand_tok = self._user(f"p3_accdel_{suffix}_cand")

        def accept_call():
            return self._accept(code, cand_tok)

        def delete_call():
            return self._delete_account(inviter_tok)

        if acceptance_first:
            accept_result, delete_result = self._run_ordered_race(
                accept_call,
                "track_invite_event",
                self._community_joined_factory,
                delete_call,
            )
            self._assert_no_500(accept_result, delete_result)
            self.assertEqual(accept_result[0], 200, accept_result)
            self.assertEqual(delete_result[0], 200, delete_result)
            self.assertTrue(self._is_member(cid, cand))
            self.assertEqual(
                self._all("SELECT COUNT(*) FROM community_invites WHERE id = ?", (invite_id,)),
                [(0,)],
            )
            self.assertEqual(
                self._all("SELECT COUNT(*) FROM community_invite_events WHERE invite_id = ?", (invite_id,)),
                [(0,)],
            )
        else:
            delete_result, accept_result = self._run_ordered_race(
                delete_call,
                "_lock_community_rows",
                self._first_call_before_factory,
                accept_call,
            )
            self._assert_no_500(accept_result, delete_result)
            self.assertEqual(delete_result[0], 200, delete_result)
            self.assertEqual(accept_result[0], 404, accept_result)
            self.assertFalse(self._is_member(cid, cand))
            self.assertEqual(
                self._all("SELECT COUNT(*) FROM community_members WHERE community_id = ? AND user_id = ?", (cid, cand)),
                [(0,)],
            )
            self.assertEqual(
                self._all("SELECT COUNT(*) FROM community_invites WHERE id = ?", (invite_id,)),
                [(0,)],
            )

        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (inviter,)), [(0,)])
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM sessions WHERE user_id = ?", (inviter,)),
            [(0,)],
        )
        self.assertEqual(
            self._all(
                "SELECT COUNT(*) FROM community_members WHERE community_id = ? AND user_id = ?",
                (cid, inviter),
            ),
            [(0,)],
        )
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(1,)])

    def test_05_acceptance_versus_account_deletion_both_orders(self):
        for iteration in range(REPEATS):
            with self.subTest(iteration=iteration):
                self._acceptance_vs_deletion_order(True, iteration)
                self._acceptance_vs_deletion_order(False, iteration)

    # --- 6. Member restore versus join-request approval -------------------
    def _restore_vs_approval_order(self, restore_first, iteration):
        suffix = f"{'restore_first' if restore_first else 'approve_first'}_{iteration}_{secrets.token_hex(2)}"
        owner, owner_tok = self._user(f"p3_restappr_{suffix}_owner")
        cid = self._community(f"P3 RestAppr {suffix}", owner, visibility="private")
        self._member(cid, owner, role="owner")
        target, _ = self._user(f"p3_restappr_{suffix}_target")
        code, _ = self._invite(cid, owner, max_uses=5)
        req_id = f"req_p3_{suffix}"
        self._exec(
            "INSERT INTO community_join_requests (id, community_id, user_id, status, invite_code, created_at) "
            "VALUES (?, ?, ?, 'pending', ?, ?)",
            (req_id, cid, target, code, self._now),
        )
        self._member(cid, target, role="member", status="removed")
        self._exec(
            "INSERT INTO moderation_audit_log (id, community_id, moderator_id, target_type, target_id, action, reason, details) "
            "VALUES (?, ?, ?, 'user', ?, 'remove_member', 'p3 setup', 'p3 setup')",
            ("aud_p3_setup_" + suffix, cid, owner, target),
        )

        def restore_call():
            return self._req(
                "/api/community/members/restore",
                "POST",
                owner_tok,
                {"community_id": cid, "target_user_id": target},
            )

        def approve_call():
            return self._req(
                "/api/community/join-requests/review",
                "POST",
                owner_tok,
                {"community_id": cid, "request_id": req_id, "action": "approve"},
            )

        if restore_first:
            restore_result, approve_result = self._run_ordered_race(
                restore_call,
                "_lock_community_rows",
                self._first_call_before_factory,
                approve_call,
            )
            self._assert_no_500(restore_result, approve_result)
            self.assertEqual(restore_result[0], 200, restore_result)
            self.assertEqual(approve_result[0], 200, approve_result)
            self.assertTrue(approve_result[1].get("already_member"), approve_result)
            self.assertEqual(self._invite_row(code)[2], 0)
            self.assertEqual(self._event_count(code, "community_joined"), 0)
        else:
            approve_result, restore_result = self._run_ordered_race(
                approve_call,
                "track_invite_event",
                self._community_joined_factory,
                restore_call,
            )
            self._assert_no_500(restore_result, approve_result)
            self.assertEqual(approve_result[0], 200, approve_result)
            self.assertEqual(restore_result[0], 200, restore_result)
            self.assertEqual(self._invite_row(code)[2], 1)
            self.assertEqual(self._event_count(code, "community_joined"), 1)

        self.assertTrue(self._is_member(cid, target))
        self.assertEqual(
            self._all(
                "SELECT COUNT(*) FROM community_members WHERE community_id = ? AND user_id = ?",
                (cid, target),
            ),
            [(1,)],
        )
        self.assertEqual(
            self._all("SELECT status FROM community_join_requests WHERE id = ?", (req_id,)),
            [("approved",)],
        )
        self.assertEqual(
            self._all(
                "SELECT COUNT(*) FROM moderation_audit_log "
                "WHERE community_id = ? AND target_id = ? AND action = 'restore_member'",
                (cid, target),
            ),
            [(1,)],
        )
        self.assertEqual(
            self._all(
                "SELECT COUNT(*) FROM moderation_audit_log "
                "WHERE community_id = ? AND target_id = ? AND action = 'join_request_approve'",
                (cid, target),
            ),
            [(1,)],
        )

    def test_06_member_restore_versus_join_request_approval_both_orders(self):
        for iteration in range(REPEATS):
            with self.subTest(iteration=iteration):
                self._restore_vs_approval_order(True, iteration)
                self._restore_vs_approval_order(False, iteration)

    # --- 7. Member restore versus role change -----------------------------
    def _restore_vs_role_order(self, restore_first, iteration):
        suffix = f"{'restore_first' if restore_first else 'role_first'}_{iteration}_{secrets.token_hex(2)}"
        owner, owner_tok = self._user(f"p3_restrole_{suffix}_owner")
        cid = self._community(f"P3 RestRole {suffix}", owner, visibility="private")
        self._member(cid, owner, role="owner")
        target, _ = self._user(f"p3_restrole_{suffix}_target")
        self._member(cid, target, role="member", status="active")
        susp_id = "susp_p3_" + suffix
        self._exec(
            "INSERT INTO community_suspensions (id, community_id, user_id, reason, created_at) "
            "VALUES (?, ?, ?, 'p3 setup', ?)",
            (susp_id, cid, target, self._now),
        )

        def restore_call():
            return self._req(
                "/api/community/members/restore",
                "POST",
                owner_tok,
                {"community_id": cid, "target_user_id": target},
            )

        def role_call():
            return self._req(
                "/api/community/members/role",
                "POST",
                owner_tok,
                {"community_id": cid, "target_user_id": target, "role": "moderator"},
            )

        if restore_first:
            restore_result, role_result = self._run_ordered_race(
                restore_call,
                "_lock_community_rows",
                self._first_call_before_factory,
                role_call,
            )
        else:
            role_result, restore_result = self._run_ordered_race(
                role_call,
                "_lock_community_rows",
                self._first_call_before_factory,
                restore_call,
            )

        self._assert_no_500(restore_result, role_result)
        self.assertEqual(restore_result[0], 200, restore_result)
        self.assertEqual(role_result[0], 200, role_result)
        self.assertEqual(
            self._all(
                "SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?",
                (cid, target),
            ),
            [("moderator", "active")],
        )
        self.assertEqual(
            self._all(
                "SELECT COUNT(*) FROM community_members WHERE community_id = ? AND user_id = ?",
                (cid, target),
            ),
            [(1,)],
        )
        self.assertEqual(
            self._all(
                "SELECT COUNT(*) FROM community_suspensions WHERE community_id = ? AND user_id = ?",
                (cid, target),
            ),
            [(0,)],
        )
        self.assertEqual(
            self._all(
                "SELECT COUNT(*) FROM moderation_audit_log "
                "WHERE community_id = ? AND target_id = ? AND action = 'restore_member'",
                (cid, target),
            ),
            [(1,)],
        )
        self.assertEqual(
            self._all(
                "SELECT COUNT(*) FROM moderation_audit_log "
                "WHERE community_id = ? AND target_id = ? AND action = 'assign_moderator'",
                (cid, target),
            ),
            [(1,)],
        )

    def test_07_member_restore_versus_role_change_both_orders(self):
        for iteration in range(REPEATS):
            with self.subTest(iteration=iteration):
                self._restore_vs_role_order(True, iteration)
                self._restore_vs_role_order(False, iteration)

    # --- 8. Repeated full matrix is provided by the loops above -----------


if __name__ == "__main__":
    unittest.main(verbosity=2)
