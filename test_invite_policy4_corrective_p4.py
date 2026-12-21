#!/usr/bin/env python3
"""Policy 4 corrective Phase 4 deterministic lock-order race tests.

Covers account deletion versus Community Room moderation/send/upload/delete,
community join, owner deletion preserving communities, and acceptance versus
admin suspension/role removal. Real route handlers run against disposable SQLite or
PostgreSQL 16 (set KANDID_AUDIT_PG_DSN). On PostgreSQL the barrier waits for
the competing backend to block on a real database lock before releasing the
first transaction.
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
from test_chat_attachments_cloudinary import TINY_PNG, _data_uri

IS_PG = bool(os.environ.get("KANDID_AUDIT_PG_DSN", ""))
REPEATS = int(os.environ.get("KANDID_P4_REPEATS", "5" if IS_PG else "2"))


class _Policy4P4Harness:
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


class Policy4CorrectiveP4Tests(_Policy4P4Harness, unittest.TestCase):
    # --- shared deterministic race orchestrator ---------------------------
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
        """Pause first route after it holds its lock; prove second blocks."""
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
                self.assertTrue(
                    blocked,
                    "second route did not block on a real PostgreSQL lock",
                )
            else:
                # SQLite's WAL pragma / write lock blocks the second request in
                # get_db while the first holds the write transaction. Confirm it
                # is still blocked there before releasing the first.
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

    # --- fixtures ---------------------------------------------------------
    def _upload(self, token, cid):
        return self._req(
            "/api/community/room/attachments",
            "POST",
            token,
            {"community_id": cid, "data": _data_uri(TINY_PNG, "image/png")},
        )

    def _send(self, token, cid, content="p4 note", media_url=""):
        body = {"community_id": cid, "content": content}
        if media_url:
            body["media_url"] = media_url
        return self._req("/api/community/room/messages", "POST", token, body)

    def _uploaded_message(self, cid, token):
        up_status, up_body = self._upload(token, cid)
        self.assertEqual(up_status, 201, up_body)
        att_id = up_body["attachment"]["id"]
        att_url = up_body["attachment"]["url"]
        msg_status, msg_body = self._send(token, cid, "p4 attachment note", att_url)
        self.assertEqual(msg_status, 201, msg_body)
        return att_id, msg_body["entry"]["id"], att_url

    def _setup_room_community(self, suffix):
        owner, owner_tok = self._user(f"p4_{suffix}_owner")
        cid = self._community(f"P4 {suffix}", owner, visibility="public")
        self._member(cid, owner, role="owner")
        sender, sender_tok = self._user(f"p4_{suffix}_sender")
        self._member(cid, sender, role="member")
        return owner, owner_tok, cid, sender, sender_tok

    def _assert_attachment_and_message_gone(self, att_id, msg_id):
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM community_room_attachments WHERE id = ?", (att_id,)),
            [(0,)],
        )
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM community_room_messages WHERE id = ?", (msg_id,)),
            [(0,)],
        )
        self.assertEqual(
            self._all(
                "SELECT COUNT(*) FROM community_room_attachment_cleanup_queue WHERE att_id = ?",
                (att_id,),
            ),
            [(0,)],
        )

    # --- 1. Moderation action versus account deletion ---------------------
    def _moderation_vs_deletion(self, moderation_first, iteration):
        suffix = f"moddel_{'mod_first' if moderation_first else 'del_first'}_{iteration}_{secrets.token_hex(2)}"
        owner, owner_tok, cid, sender, sender_tok = self._setup_room_community(suffix)
        att_id, msg_id, _ = self._uploaded_message(cid, sender_tok)

        def moderation_call():
            return self._req(
                "/api/community/moderation/action",
                "POST",
                owner_tok,
                {
                    "community_id": cid,
                    "target_type": "room_message",
                    "target_id": msg_id,
                    "action": "remove",
                    "reason": "p4 race",
                },
            )

        def delete_call():
            return self._delete_account(sender_tok)

        if moderation_first:
            mod_result, del_result = self._run_ordered_race(
                moderation_call,
                "_acquire_room_attachment_locks",
                delete_call,
            )
            self._assert_no_500(mod_result, del_result)
            self.assertEqual(mod_result[0], 200, mod_result)
            self.assertEqual(del_result[0], 200, del_result)
        else:
            del_result, mod_result = self._run_ordered_race(
                delete_call,
                "_acquire_room_attachment_locks",
                moderation_call,
            )
            self._assert_no_500(mod_result, del_result)
            self.assertEqual(del_result[0], 200, del_result)
            self.assertIn(mod_result[0], (403, 404), mod_result)

        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (sender,)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_members WHERE user_id = ?", (sender,)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (cid,)), [(1,)])
        self._assert_attachment_and_message_gone(att_id, msg_id)

    def test_01_moderation_action_versus_account_deletion_both_orders(self):
        for iteration in range(REPEATS):
            with self.subTest(iteration=iteration):
                self._moderation_vs_deletion(True, iteration)
                self._moderation_vs_deletion(False, iteration)

    # --- 2. Plain room send versus account deletion -----------------------
    def _plain_send_vs_deletion(self, send_first, iteration):
        suffix = f"senddel_{'send_first' if send_first else 'del_first'}_{iteration}_{secrets.token_hex(2)}"
        owner, owner_tok, cid, sender, sender_tok = self._setup_room_community(suffix)

        def send_call():
            return self._send(sender_tok, cid, "plain p4 note")

        def delete_call():
            return self._delete_account(sender_tok)

        if send_first:
            send_result, del_result = self._run_ordered_race(
                send_call,
                "_lock_community_rows",
                delete_call,
            )
            self._assert_no_500(send_result, del_result)
            self.assertEqual(send_result[0], 201, send_result)
            self.assertEqual(del_result[0], 200, del_result)
        else:
            # The first deletion must call _lock_community_rows after locking user.
            del_result, send_result = self._run_ordered_race(
                delete_call,
                "_lock_community_rows",
                send_call,
            )
            self._assert_no_500(send_result, del_result)
            self.assertEqual(del_result[0], 200, del_result)
            self.assertEqual(send_result[0], 401, send_result)

        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (sender,)), [(0,)])
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM community_room_messages WHERE user_id = ?", (sender,)),
            [(0,)],
        )
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (cid,)), [(1,)])

    def test_02_plain_room_send_versus_account_deletion_both_orders(self):
        for iteration in range(REPEATS):
            with self.subTest(iteration=iteration):
                self._plain_send_vs_deletion(True, iteration)
                self._plain_send_vs_deletion(False, iteration)

    # --- 3. Room attachment upload versus account deletion ----------------
    def _upload_vs_deletion(self, upload_first, iteration):
        suffix = f"updel_{'up_first' if upload_first else 'del_first'}_{iteration}_{secrets.token_hex(2)}"
        owner, owner_tok, cid, sender, sender_tok = self._setup_room_community(suffix)

        def upload_call():
            return self._upload(sender_tok, cid)

        def delete_call():
            return self._delete_account(sender_tok)

        if upload_first:
            up_result, del_result = self._run_ordered_race(
                upload_call,
                "_lock_community_rows",
                delete_call,
            )
            self._assert_no_500(up_result, del_result)
            self.assertEqual(up_result[0], 201, up_result)
            self.assertEqual(del_result[0], 200, del_result)
            att_id = up_result[1]["attachment"]["id"]
            self.assertEqual(
                self._all("SELECT COUNT(*) FROM community_room_attachments WHERE id = ?", (att_id,)),
                [(0,)],
            )
            self.assertEqual(
                self._all(
                    "SELECT COUNT(*) FROM community_room_attachment_cleanup_queue WHERE att_id = ?",
                    (att_id,),
                ),
                [(0,)],
            )
        else:
            del_result, up_result = self._run_ordered_race(
                delete_call,
                "_lock_community_rows",
                upload_call,
            )
            self._assert_no_500(up_result, del_result)
            self.assertEqual(del_result[0], 200, del_result)
            self.assertEqual(up_result[0], 401, up_result)
            self.assertEqual(
                self._all("SELECT COUNT(*) FROM community_room_attachments WHERE uploader_id = ?", (sender,)),
                [(0,)],
            )

        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (sender,)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (cid,)), [(1,)])

    def test_03_room_attachment_upload_versus_account_deletion_both_orders(self):
        for iteration in range(REPEATS):
            with self.subTest(iteration=iteration):
                self._upload_vs_deletion(True, iteration)
                self._upload_vs_deletion(False, iteration)

    # --- 4. Room message deletion versus account deletion -----------------
    def _message_delete_vs_deletion(self, msg_delete_first, iteration):
        suffix = f"msgdel_{'msg_first' if msg_delete_first else 'del_first'}_{iteration}_{secrets.token_hex(2)}"
        owner, owner_tok, cid, sender, sender_tok = self._setup_room_community(suffix)
        att_id, msg_id, _ = self._uploaded_message(cid, sender_tok)

        def message_delete_call():
            return self._req(
                "/api/community/room/messages/delete",
                "POST",
                sender_tok,
                {"message_id": msg_id, "community_id": cid},
            )

        def delete_call():
            return self._delete_account(sender_tok)

        if msg_delete_first:
            msg_result, del_result = self._run_ordered_race(
                message_delete_call,
                "_acquire_room_attachment_locks",
                delete_call,
            )
            self._assert_no_500(msg_result, del_result)
            self.assertEqual(msg_result[0], 200, msg_result)
            self.assertEqual(del_result[0], 200, del_result)
        else:
            del_result, msg_result = self._run_ordered_race(
                delete_call,
                "_acquire_room_attachment_locks",
                message_delete_call,
            )
            self._assert_no_500(msg_result, del_result)
            self.assertEqual(del_result[0], 200, del_result)
            self.assertIn(msg_result[0], (200, 404), msg_result)

        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (sender,)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (cid,)), [(1,)])
        self._assert_attachment_and_message_gone(att_id, msg_id)

    def test_04_room_message_deletion_versus_account_deletion_both_orders(self):
        for iteration in range(REPEATS):
            with self.subTest(iteration=iteration):
                self._message_delete_vs_deletion(True, iteration)
                self._message_delete_vs_deletion(False, iteration)

    # --- 5. Account deletion (non-owner) versus community join ------------
    def _deletion_vs_join(self, join_first, iteration):
        suffix = f"deljoin_{'join_first' if join_first else 'del_first'}_{iteration}_{secrets.token_hex(2)}"
        owner, owner_tok = self._user(f"p4_{suffix}_owner")
        cid = self._community(f"P4 {suffix}", owner, visibility="public")
        self._member(cid, owner, role="owner")
        leaving, leaving_tok = self._user(f"p4_{suffix}_leaving")
        self._member(cid, leaving, role="member")
        joiner, joiner_tok = self._user(f"p4_{suffix}_joiner")

        def join_call():
            return self._req("/api/community/join", "POST", joiner_tok, {"community_id": cid})

        def delete_call():
            return self._delete_account(leaving_tok)

        if join_first:
            join_result, del_result = self._run_ordered_race(
                join_call,
                "_lock_community_rows",
                delete_call,
            )
            self._assert_no_500(join_result, del_result)
            self.assertEqual(join_result[0], 200, join_result)
            self.assertEqual(del_result[0], 200, del_result)
        else:
            del_result, join_result = self._run_ordered_race(
                delete_call,
                "_lock_community_rows",
                join_call,
            )
            self._assert_no_500(join_result, del_result)
            self.assertEqual(del_result[0], 200, del_result)
            self.assertEqual(join_result[0], 200, join_result)

        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (leaving,)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(1,)])
        self.assertTrue(self._is_member(cid, joiner))
        self.assertEqual(
            self._all(
                "SELECT COUNT(*) FROM community_members WHERE community_id = ? AND user_id = ?",
                (cid, joiner),
            ),
            [(1,)],
        )

    def test_05_account_deletion_versus_community_join_both_orders(self):
        for iteration in range(REPEATS):
            with self.subTest(iteration=iteration):
                self._deletion_vs_join(True, iteration)
                self._deletion_vs_join(False, iteration)

    def _run_paused_first_call(self, first_call, pause_attr, second_call):
        """Pause the first route after its lock is held, then run the second call."""
        paused = threading.Event()
        release = threading.Event()
        orig_attr, wrapper = self._pause_after_factory(pause_attr, paused, release)
        setattr(server, pause_attr, wrapper)
        first_thread = None
        first_out = {}
        try:
            first_thread, first_out = self._start_call(first_call)
            self.assertTrue(paused.wait(30), "first route did not reach its lock")
            second_result = second_call()
            release.set()
            first_thread.join(timeout=30)
            self.assertFalse(first_thread.is_alive(), "first route did not finish")
        finally:
            release.set()
            setattr(server, pause_attr, orig_attr)
            if first_thread is not None:
                first_thread.join(timeout=30)
        return self._result(first_out), second_result

    # --- 6. Owner deletion preserves community versus join ----------------
    def test_06_owner_deletion_preserves_community_race_both_orders(self):
        for iteration in range(REPEATS):
            with self.subTest(iteration=iteration, order="join_first"):
                suffix = f"solejoin_join_first_{iteration}_{secrets.token_hex(2)}"
                owner, owner_tok = self._user(f"p4_{suffix}_owner")
                cid = self._community(f"P4 {suffix}", owner, visibility="public")
                self._member(cid, owner, role="owner")
                joiner, joiner_tok = self._user(f"p4_{suffix}_joiner")

                def join_call():
                    return self._req("/api/community/join", "POST", joiner_tok, {"community_id": cid})

                def delete_call(self=self, tok=owner_tok):
                    return self._delete_account(tok)

                # Join holds the community lock. Deletion waits for that lock,
                # then succeeds and clears the ownership references.
                join_result, del_result = self._run_ordered_race(
                    join_call,
                    "_lock_community_rows",
                    delete_call,
                )
                self._assert_no_500(join_result, del_result)
                self.assertEqual(join_result[0], 200, join_result)
                self.assertEqual(del_result[0], 200, del_result)
                self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(0,)])
                self.assertEqual(
                    self._all(
                        "SELECT creator_id, creator_handle, status, members_count FROM communities WHERE id = ?",
                        (cid,),
                    ),
                    [(None, "", "active", 1)],
                )
                self.assertTrue(self._is_member(cid, joiner))
                self.assertEqual(
                    self._all(
                        "SELECT role FROM community_members WHERE community_id = ? AND user_id = ?",
                        (cid, joiner),
                    ),
                    [("member",)],
                )

            with self.subTest(iteration=iteration, order="deletion_first"):
                suffix = f"solejoin_del_first_{iteration}_{secrets.token_hex(2)}"
                owner, owner_tok = self._user(f"p4_{suffix}_owner")
                cid = self._community(f"P4 {suffix}", owner, visibility="public")
                self._member(cid, owner, role="owner")
                joiner, joiner_tok = self._user(f"p4_{suffix}_joiner")

                del_result = self._delete_account(owner_tok)
                self._assert_no_500(del_result)
                self.assertEqual(del_result[0], 200, del_result)
                self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(0,)])
                self.assertEqual(
                    self._all(
                        "SELECT creator_id, creator_handle, status, members_count FROM communities WHERE id = ?",
                        (cid,),
                    ),
                    [(None, "", "active", 0)],
                )

                join_result = self._req("/api/community/join", "POST", joiner_tok, {"community_id": cid})
                self._assert_no_500(join_result)
                self.assertEqual(join_result[0], 200, join_result)
                self.assertTrue(self._is_member(cid, joiner))
                self.assertEqual(
                    self._all(
                        "SELECT creator_id, creator_handle, status, members_count FROM communities WHERE id = ?",
                        (cid,),
                    ),
                    [(None, "", "active", 1)],
                )

    # --- 7/8. Acceptance versus admin suspension / role removal -----------
    def _acceptance_vs_admin_order(self, action, acceptance_first, iteration):
        suffix = f"p4acc{'sus' if action == 'suspend' else 'role'}_{'acc_first' if acceptance_first else 'admin_first'}_{iteration}_{secrets.token_hex(2)}"
        if action == "suspend":
            actor, actor_tok = self._admin(f"p4_{suffix}_actor", role="admin")
            admin_payload = {"status": "suspended", "reason": "p4 race"}
        else:
            actor, actor_tok = self._admin(f"p4_{suffix}_actor", role="founder")
            admin_payload = {"role": "student", "reason": "p4 race"}
        inviter, _ = self._user(f"p4_{suffix}_inviter", role="admin")
        owner, _ = self._user(f"p4_{suffix}_owner")
        cid = self._community(f"P4 {suffix}", owner, visibility="private")
        self._member(cid, owner, role="owner")
        self._member(cid, inviter, role="member")
        code, _ = self._invite(cid, inviter, max_uses=5)
        cand, cand_tok = self._user(f"p4_{suffix}_cand")
        admin_path = f"/api/admin/users/{inviter}/{'status' if action == 'suspend' else 'role'}"

        def accept_call():
            return self._req("/api/invite/accept", "POST", cand_tok, {"invite_code": code})

        def admin_call():
            return self._req(admin_path, "POST", actor_tok, admin_payload)

        if acceptance_first:
            # Pause acceptance at community_joined while it holds user+community locks.
            paused = threading.Event()
            release = threading.Event()
            orig_track = server.track_invite_event

            def wrapped_track(conn, invite_id, invite_code, event_type, user_id="", commit=True, cursor=None):
                if event_type == "community_joined" and not paused.is_set():
                    paused.set()
                    if not release.wait(30):
                        raise RuntimeError("pause release timed out")
                return orig_track(conn, invite_id, invite_code, event_type, user_id, commit=commit, cursor=cursor)

            server.track_invite_event = wrapped_track
            try:
                accept_result, admin_result = self._run_custom_barrier(
                    accept_call, paused, release, admin_call
                )
            finally:
                release.set()
                server.track_invite_event = orig_track
        else:
            paused = threading.Event()
            release = threading.Event()
            orig_revoke = server._revoke_ineligible_invites_for_community

            def wrapped_revoke(conn, cursor, community_id, inviter_user_id="", actor_user_id=""):
                if not paused.is_set():
                    paused.set()
                    if not release.wait(30):
                        raise RuntimeError("pause release timed out")
                return orig_revoke(conn, cursor, community_id, inviter_user_id=inviter_user_id, actor_user_id=actor_user_id)

            server._revoke_ineligible_invites_for_community = wrapped_revoke
            try:
                admin_result, accept_result = self._run_custom_barrier(
                    admin_call, paused, release, accept_call
                )
            finally:
                release.set()
                server._revoke_ineligible_invites_for_community = orig_revoke

        self._assert_no_500(accept_result, admin_result)
        if acceptance_first:
            self.assertEqual(accept_result[0], 200, accept_result)
            self.assertEqual(admin_result[0], 200, admin_result)
            self.assertTrue(self._is_member(cid, cand))
            self.assertEqual(self._invite_row(code)[1], "revoked")
            self.assertEqual(self._invite_row(code)[2], 1)
            self.assertEqual(self._event_count(code, "community_joined"), 1)
            self.assertEqual(self._event_count(code, "revoked_inviter_ineligible"), 1)
        else:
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

    def _run_custom_barrier(self, first_call, paused, release, second_call):
        """Start first (already instrumented to pause), prove second blocks, release."""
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
            self.assertTrue(paused.wait(30), "first route did not reach its barrier")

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
            server.get_db = orig_get_db
            if first_thread is not None:
                first_thread.join(timeout=30)
            if second_thread is not None:
                second_thread.join(timeout=30)
        return self._result(first_out), self._result(second_out)

    def test_07_acceptance_versus_account_suspension_both_orders(self):
        for iteration in range(REPEATS):
            with self.subTest(iteration=iteration):
                self._acceptance_vs_admin_order("suspend", True, iteration)
                self._acceptance_vs_admin_order("suspend", False, iteration)

    def test_08_acceptance_versus_platform_role_removal_both_orders(self):
        for iteration in range(REPEATS):
            with self.subTest(iteration=iteration):
                self._acceptance_vs_admin_order("role", True, iteration)
                self._acceptance_vs_admin_order("role", False, iteration)

    # --- 9. Account deletion ownership cleanup policy matrix --------------
    def test_09_owner_deletion_policy_matrix(self):
        # Sole owner with zero other active members: deletion succeeds, the
        # community stays active and ownerless.
        owner, owner_tok = self._user(f"pol_zero_{secrets.token_hex(2)}")
        cid = self._community(f"Policy Zero {secrets.token_hex(2)}", owner, visibility="public")
        self._member(cid, owner, role="owner")
        status, body = self._delete_account(owner_tok)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(0,)])
        self.assertEqual(
            self._all("SELECT creator_id, creator_handle, status, members_count FROM communities WHERE id = ?", (cid,)),
            [(None, "", "active", 0)],
        )
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_members WHERE community_id = ?", (cid,)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE creator_id = ?", (owner,)), [(0,)])

        # Owner with one other ordinary member: the member remains unchanged and
        # is not promoted to owner.
        owner_one, owner_one_tok = self._user(f"pol_one_{secrets.token_hex(2)}")
        other_one, _ = self._user(f"pol_one_other_{secrets.token_hex(2)}")
        cid_one = self._community(f"Policy One {secrets.token_hex(2)}", owner_one, visibility="public")
        self._member(cid_one, owner_one, role="owner")
        self._member(cid_one, other_one, role="member")
        self._exec("UPDATE communities SET members_count = 2 WHERE id = ?", (cid_one,))
        status, body = self._delete_account(owner_one_tok)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner_one,)), [(0,)])
        self.assertEqual(
            self._all("SELECT creator_id, creator_handle, status, members_count FROM communities WHERE id = ?", (cid_one,)),
            [(None, "", "active", 1)],
        )
        self.assertEqual(
            self._all("SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?", (cid_one, other_one)),
            [("member", "active")],
        )

        # Owner of multiple active communities: every ownership reference clears.
        owner_multi, owner_multi_tok = self._user(f"pol_multi_{secrets.token_hex(2)}")
        cid_multi_a = self._community(f"Policy Multi A {secrets.token_hex(2)}", owner_multi, visibility="public")
        cid_multi_b = self._community(f"Policy Multi B {secrets.token_hex(2)}", owner_multi, visibility="public")
        self._member(cid_multi_a, owner_multi, role="owner")
        self._member(cid_multi_b, owner_multi, role="owner")
        status, body = self._delete_account(owner_multi_tok)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner_multi,)), [(0,)])
        self.assertEqual(
            self._all("SELECT id, creator_id, creator_handle, status FROM communities WHERE id IN (?, ?) ORDER BY id", (cid_multi_a, cid_multi_b)),
            sorted([(cid_multi_a, None, "", "active"), (cid_multi_b, None, "", "active")]),
        )

        # Closed/archived communities are cleared too and keep their status.
        owner_closed, owner_closed_tok = self._user(f"pol_closed_{secrets.token_hex(2)}")
        cid_closed = self._community(f"Policy Closed {secrets.token_hex(2)}", owner_closed, visibility="public")
        self._member(cid_closed, owner_closed, role="owner")
        self._exec("UPDATE communities SET status = 'closed', moderation_status = 'archived' WHERE id = ?", (cid_closed,))
        status, body = self._delete_account(owner_closed_tok)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner_closed,)), [(0,)])
        self.assertEqual(
            self._all("SELECT creator_id, creator_handle, status, moderation_status FROM communities WHERE id = ?", (cid_closed,)),
            [(None, "", "closed", "archived")],
        )

        # Transfer ownership, then delete: the new owner keeps ownership.
        owner_transfer, owner_transfer_tok = self._user(f"pol_transfer_{secrets.token_hex(2)}")
        new_owner, _ = self._user(f"pol_transfer_new_{secrets.token_hex(2)}")
        cid_transfer = self._community(f"Policy Transfer {secrets.token_hex(2)}", owner_transfer, visibility="public")
        self._member(cid_transfer, owner_transfer, role="owner")
        self._member(cid_transfer, new_owner, role="member")
        status, body = self._req(
            "/api/community/transfer-ownership", "POST", owner_transfer_tok,
            {"community_id": cid_transfer, "new_owner_user_id": new_owner, "confirmation": "TRANSFER"},
        )
        self.assertEqual(status, 200, body)
        status, body = self._delete_account(owner_transfer_tok)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner_transfer,)), [(0,)])
        self.assertEqual(self._all("SELECT creator_id, creator_handle, status FROM communities WHERE id = ?", (cid_transfer,)), [(new_owner, new_owner, "active")])
        self.assertEqual(
            self._all("SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?", (cid_transfer, new_owner)),
            [("owner", "active")],
        )

        # Close community, then delete: status stays closed/archived and ownership clears.
        owner_close, owner_close_tok = self._user(f"pol_close_{secrets.token_hex(2)}")
        other_close, _ = self._user(f"pol_close_other_{secrets.token_hex(2)}")
        cid_close = self._community(f"Policy Close {secrets.token_hex(2)}", owner_close, visibility="public")
        self._member(cid_close, owner_close, role="owner")
        self._member(cid_close, other_close, role="member")
        self._exec("UPDATE communities SET members_count = 2 WHERE id = ?", (cid_close,))
        status, body = self._req(
            "/api/community/close", "POST", owner_close_tok,
            {"community_id": cid_close, "confirmation": "CLOSE"},
        )
        self.assertEqual(status, 200, body)
        status, body = self._delete_account(owner_close_tok)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner_close,)), [(0,)])
        self.assertEqual(
            self._all("SELECT creator_id, creator_handle, status, moderation_status, members_count FROM communities WHERE id = ?", (cid_close,)),
            [(None, "", "closed", "archived", 1)],
        )
        self.assertEqual(
            self._all("SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?", (cid_close, other_close)),
            [("member", "active")],
        )

    # --- 10. Concurrent close versus deletion both orders -----------------
    def test_10_concurrent_close_versus_deletion_both_orders(self):
        for iteration in range(REPEATS):
            with self.subTest(iteration=iteration, order="close_first"):
                suffix = f"closedel_close_first_{iteration}_{secrets.token_hex(2)}"
                owner, owner_tok = self._user(f"p4_{suffix}_owner")
                cid = self._community(f"P4 {suffix}", owner, visibility="public")
                self._member(cid, owner, role="owner")

                def close_call():
                    return self._req(
                        "/api/community/close", "POST", owner_tok,
                        {"community_id": cid, "confirmation": "CLOSE"},
                    )

                def delete_call(self=self, tok=owner_tok):
                    return self._delete_account(tok)

                # Close holds its community lock. Deletion waits for it, then
                # succeeds, clears ownership, and preserves the closed status.
                close_result, del_result = self._run_ordered_race(
                    close_call, "_lock_community_rows", delete_call)
                self._assert_no_500(close_result, del_result)
                self.assertEqual(close_result[0], 200, close_result)
                self.assertEqual(del_result[0], 200, del_result)
                self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(0,)])
                self.assertEqual(
                    self._all("SELECT creator_id, creator_handle, status, moderation_status FROM communities WHERE id = ?", (cid,)),
                    [(None, "", "closed", "archived")],
                )

            with self.subTest(iteration=iteration, order="deletion_first"):
                suffix = f"closedel_del_first_{iteration}_{secrets.token_hex(2)}"
                owner, owner_tok = self._user(f"p4_{suffix}_owner")
                cid = self._community(f"P4 {suffix}", owner, visibility="public")
                self._member(cid, owner, role="owner")

                del_result = self._delete_account(owner_tok)
                self._assert_no_500(del_result)
                self.assertEqual(del_result[0], 200, del_result)
                self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(0,)])
                self.assertEqual(
                    self._all("SELECT creator_id, creator_handle, status FROM communities WHERE id = ?", (cid,)),
                    [(None, "", "active")],
                )

                # The deleted owner's session is gone, so a later close request
                # cannot authenticate and cannot change the community status.
                close_result = self._req(
                    "/api/community/close", "POST", owner_tok,
                    {"community_id": cid, "confirmation": "CLOSE"},
                )
                self._assert_no_500(close_result)
                self.assertEqual(close_result[0], 401, close_result)
                self.assertEqual(
                    self._all("SELECT creator_id, creator_handle, status FROM communities WHERE id = ?", (cid,)),
                    [(None, "", "active")],
                )

    # --- 11. Concurrent transfer versus deletion both orders -------------
    def test_11_concurrent_transfer_versus_deletion_both_orders(self):
        for iteration in range(REPEATS):
            with self.subTest(iteration=iteration, order="owner_transfer_first"):
                suffix = f"transfer_owner_first_{iteration}_{secrets.token_hex(2)}"
                owner, owner_tok = self._user(f"p4_{suffix}_owner")
                target, _ = self._user(f"p4_{suffix}_target")
                cid = self._community(f"P4 {suffix}", owner, visibility="public")
                self._member(cid, owner, role="owner")
                self._member(cid, target, role="member")
                self._exec("UPDATE communities SET members_count = 2 WHERE id = ?", (cid,))

                def transfer_call():
                    return self._req(
                        "/api/community/transfer-ownership", "POST", owner_tok,
                        {"community_id": cid, "new_owner_user_id": target, "confirmation": "TRANSFER"},
                    )

                def delete_owner_call(self=self, tok=owner_tok):
                    return self._delete_account(tok)

                # Transfer holds the user and community locks. Deletion by the
                # old owner waits, then succeeds without touching the new owner.
                transfer_result, del_result = self._run_ordered_race(
                    transfer_call, "_lock_community_rows", delete_owner_call)
                self._assert_no_500(transfer_result, del_result)
                self.assertEqual(transfer_result[0], 200, transfer_result)
                self.assertEqual(del_result[0], 200, del_result)
                self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(0,)])
                self.assertEqual(self._all("SELECT creator_id, creator_handle, status FROM communities WHERE id = ?", (cid,)), [(target, target, "active")])
                self.assertEqual(self._all("SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?", (cid, target)), [("owner", "active")])

            with self.subTest(iteration=iteration, order="owner_deletion_first"):
                suffix = f"transfer_owner_del_first_{iteration}_{secrets.token_hex(2)}"
                owner, owner_tok = self._user(f"p4_{suffix}_owner")
                target, _ = self._user(f"p4_{suffix}_target")
                cid = self._community(f"P4 {suffix}", owner, visibility="public")
                self._member(cid, owner, role="owner")
                self._member(cid, target, role="member")

                del_result = self._delete_account(owner_tok)
                self._assert_no_500(del_result)
                self.assertEqual(del_result[0], 200, del_result)
                self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(0,)])
                self.assertEqual(
                    self._all("SELECT creator_id, creator_handle, status FROM communities WHERE id = ?", (cid,)),
                    [(None, "", "active")],
                )

                # The deleted owner's session is gone, so a later transfer fails.
                transfer_result = self._req(
                    "/api/community/transfer-ownership", "POST", owner_tok,
                    {"community_id": cid, "new_owner_user_id": target, "confirmation": "TRANSFER"},
                )
                self._assert_no_500(transfer_result)
                self.assertEqual(transfer_result[0], 401, transfer_result)
                self.assertEqual(self._all("SELECT creator_id, status FROM communities WHERE id = ?", (cid,)), [(None, "active")])
                self.assertEqual(self._all("SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?", (cid, target)), [("member", "active")])

            with self.subTest(iteration=iteration, order="target_transfer_first"):
                suffix = f"transfer_target_first_{iteration}_{secrets.token_hex(2)}"
                owner, owner_tok = self._user(f"p4_{suffix}_owner")
                target, target_tok = self._user(f"p4_{suffix}_target")
                cid = self._community(f"P4 {suffix}", owner, visibility="public")
                self._member(cid, owner, role="owner")
                self._member(cid, target, role="member")
                self._exec("UPDATE communities SET members_count = 2 WHERE id = ?", (cid,))

                def transfer_call():
                    return self._req(
                        "/api/community/transfer-ownership", "POST", owner_tok,
                        {"community_id": cid, "new_owner_user_id": target, "confirmation": "TRANSFER"},
                    )

                def delete_target_call():
                    return self._delete_account(target_tok)

                # Transfer holds the target user lock and community lock. Target
                # deletion waits, then succeeds and clears the ownership it just
                # received, leaving the community active and ownerless.
                transfer_result, del_result = self._run_ordered_race(
                    transfer_call, "_lock_community_rows", delete_target_call)
                self._assert_no_500(transfer_result, del_result)
                self.assertEqual(transfer_result[0], 200, transfer_result)
                self.assertEqual(del_result[0], 200, del_result)
                self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (target,)), [(0,)])
                self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(1,)])
                self.assertEqual(
                    self._all("SELECT creator_id, creator_handle, status FROM communities WHERE id = ?", (cid,)),
                    [(None, "", "active")],
                )
                self.assertEqual(self._all("SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?", (cid, target)), [])
                self.assertEqual(self._all("SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?", (cid, owner)), [("moderator", "active")])

            with self.subTest(iteration=iteration, order="target_deletion_first"):
                suffix = f"transfer_target_del_first_{iteration}_{secrets.token_hex(2)}"
                owner, owner_tok = self._user(f"p4_{suffix}_owner")
                target, target_tok = self._user(f"p4_{suffix}_target")
                cid = self._community(f"P4 {suffix}", owner, visibility="public")
                self._member(cid, owner, role="owner")
                self._member(cid, target, role="member")

                def transfer_call():
                    return self._req(
                        "/api/community/transfer-ownership", "POST", owner_tok,
                        {"community_id": cid, "new_owner_user_id": target, "confirmation": "TRANSFER"},
                    )

                def delete_target_call():
                    return self._delete_account(target_tok)

                # Deletion holds the target user and community locks; transfer
                # waits and then rejects because the target user is gone.
                del_result, transfer_result = self._run_ordered_race(
                    delete_target_call, "_lock_community_rows", transfer_call)
                self._assert_no_500(del_result, transfer_result)
                self.assertEqual(del_result[0], 200, del_result)
                self.assertEqual(transfer_result[0], 400, transfer_result)
                self.assertEqual(transfer_result[1].get("code"), "TARGET_USER_INELIGIBLE")
                self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (target,)), [(0,)])
                self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(1,)])
                self.assertEqual(self._all("SELECT creator_id, status FROM communities WHERE id = ?", (cid,)), [(owner, "active")])

    # --- 12. Moderation restore creator guard -----------------------------
    def test_12_moderation_restore_rejects_missing_creator(self):
        owner, _ = self._user(f"mod_guard_owner_{secrets.token_hex(2)}")
        target, _ = self._user(f"mod_guard_target_{secrets.token_hex(2)}")
        admin, admin_tok = self._user(f"mod_guard_admin_{secrets.token_hex(2)}", role="admin")
        cid = self._community(f"Mod Guard {secrets.token_hex(2)}", owner, visibility="public")
        self._member(cid, owner, role="owner")
        self._member(cid, target, role="member", status="suspended")
        susp_id = "susp_" + secrets.token_hex(6)
        self._exec(
            "INSERT INTO community_suspensions (id, community_id, user_id, reason) VALUES (?, ?, ?, ?)",
            (susp_id, cid, target, "restore guard review"),
        )

        # Simulate a legacy orphan row by removing the creator user directly.
        self._exec("DELETE FROM sessions WHERE user_id = ?", (owner,))
        self._exec("DELETE FROM community_members WHERE community_id = ? AND user_id = ?", (cid, owner))
        self._exec("DELETE FROM users WHERE id = ?", (owner,))
        self.assertFalse(self._all("SELECT 1 FROM users WHERE id = ?", (owner,)))

        status, body = self._req(
            "/api/community/moderation/action", "POST", admin_tok,
            {"community_id": cid, "target_type": "user", "target_id": target,
             "action": "restore", "reason": "must reject"},
        )
        self.assertEqual(status, 404, body)
        self.assertEqual(body.get("code"), "COMMUNITY_NOT_FOUND")
        self.assertEqual(
            self._all("SELECT status FROM community_members WHERE community_id = ? AND user_id = ?", (cid, target)),
            [("suspended",)],
        )
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM community_suspensions WHERE community_id = ? AND user_id = ?", (cid, target)),
            [(1,)],
        )
        self.assertEqual(
            self._all(
                "SELECT COUNT(*) FROM moderation_audit_log WHERE community_id = ? AND target_type = 'user' AND target_id = ?",
                (cid, target),
            ),
            [(0,)],
        )

        # A valid community still allows moderation restore.
        owner_ok, _ = self._user(f"mod_guard_ok_owner_{secrets.token_hex(2)}")
        target_ok, _ = self._user(f"mod_guard_ok_target_{secrets.token_hex(2)}")
        cid_ok = self._community(f"Mod Guard OK {secrets.token_hex(2)}", owner_ok, visibility="public")
        self._member(cid_ok, owner_ok, role="owner")
        self._member(cid_ok, target_ok, role="member", status="suspended")
        self._exec(
            "INSERT INTO community_suspensions (id, community_id, user_id, reason) VALUES (?, ?, ?, ?)",
            ("susp_" + secrets.token_hex(6), cid_ok, target_ok, "restore valid control"),
        )
        status, body = self._req(
            "/api/community/moderation/action", "POST", admin_tok,
            {"community_id": cid_ok, "target_type": "user", "target_id": target_ok,
             "action": "restore", "reason": "valid restore"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            self._all("SELECT status FROM community_members WHERE community_id = ? AND user_id = ?", (cid_ok, target_ok)),
            [("active",)],
        )
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM community_suspensions WHERE community_id = ? AND user_id = ?", (cid_ok, target_ok)),
            [(0,)],
        )
        self.assertEqual(
            self._all(
                "SELECT COUNT(*) FROM moderation_audit_log WHERE community_id = ? AND target_type = 'user' AND target_id = ? AND action = 'restore'",
                (cid_ok, target_ok),
            ),
            [(1,)],
        )

    def test_13_creator_guard_accepts_ownerless_and_rejects_dangling_creator_ids(self):
        owner, _ = self._user(f"creator_guard_{secrets.token_hex(2)}")
        conn = server.get_db()
        cursor = conn.cursor()
        try:
            self.assertTrue(server._community_creator_exists(cursor, {"creator_id": owner}))
            # Ownerless communities (creator_id NULL/empty) are valid after
            # account deletion and keep working for remaining members/admins.
            self.assertTrue(server._community_creator_exists(cursor, None))
            self.assertTrue(server._community_creator_exists(cursor, {}))
            self.assertTrue(server._community_creator_exists(cursor, {"creator_id": ""}))
            self.assertTrue(server._community_creator_exists(cursor, {"creator_id": "   "}))
            self.assertTrue(server._community_creator_exists(cursor, {"creator_id": None}))
            # A non-empty reference to a missing user is still rejected.
            self.assertFalse(server._community_creator_exists(cursor, {"creator_id": "missing_" + secrets.token_hex(4)}))
            self.assertFalse(server._community_creator_exists(cursor, {"creator_id": 123456789}))
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
