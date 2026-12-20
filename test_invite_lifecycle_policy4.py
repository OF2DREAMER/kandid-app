#!/usr/bin/env python3
"""Policy 4 tests: permanent invite revocation and transaction-safe acceptance.

Runs against disposable SQLite by default and against PostgreSQL 16 when
KANDID_AUDIT_PG_DSN points at a disposable database.
"""

import json
import os
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server
from server import KandidHandler

DB_DSN = os.environ.get("KANDID_AUDIT_PG_DSN", "")
IS_PG = bool(DB_DSN)


class Policy4Base(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="kindid_policy4_")
        self._orig_db = server.DB_FILE
        self._orig_static = server.STATIC_DIR
        self._orig_url = server.DATABASE_URL
        self._orig_env = server.ENVIRONMENT
        server.DATABASE_URL = DB_DSN
        server.DB_FILE = os.path.join(self._tmpdir, "policy4.db")
        server.STATIC_DIR = self._tmpdir
        server.ENVIRONMENT = "development"
        server.rate_limiter.buckets.clear()
        server.init_db()
        self.tag = secrets.token_hex(4)
        self._now = datetime.now(timezone.utc).isoformat()
        self._exp = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()

    def tearDown(self):
        try:
            server.DB_FILE = self._orig_db
            server.STATIC_DIR = self._orig_static
            server.DATABASE_URL = self._orig_url
            server.ENVIRONMENT = self._orig_env
        finally:
            shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _uid(self, name):
        return f"{name}_{self.tag}"

    def _cid(self, name):
        return f"comm_{name}_{self.tag}"

    def _exec(self, sql, params=()):
        conn = server.get_db()
        cur = conn.cursor()
        cur.execute(sql, params)
        conn.commit()
        conn.close()

    def _all(self, sql, params=()):
        conn = server.get_db()
        cur = conn.cursor()
        cur.execute(sql, params)
        rows = [tuple(r) for r in cur.fetchall()]
        conn.close()
        return rows

    def _user(self, name, role="student", account_status="active"):
        uid = self._uid(name)
        handle = uid.lower()
        self._exec(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, email_verified, is_onboarded, account_status, last_active) "
            "VALUES (?, ?, ?, ?, 'h', 's', ?, ?, 1, 1, ?, ?)",
            (uid, uid + "@example.test", handle, handle.title(), "Campus Policy4", role, account_status, self._now),
        )
        token = "tok_" + uid
        self._exec(
            "INSERT INTO sessions (id, token, user_id, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
            ("sess_" + uid, token, uid, "2099-01-01T00:00:00Z", self._now),
        )
        return uid, token

    def _admin(self, name, role="admin"):
        uid, _ = self._user(name, role=role)
        self._exec("UPDATE users SET admin_totp_enabled = 1 WHERE id = ?", (uid,))
        token = "adm_" + uid
        self._exec(
            "INSERT INTO admin_sessions (id, admin_id, admin_handle, token, sudo_expires_at, expires_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("asess_" + uid, uid, uid.lower(), token, "2099-01-01T00:00:00Z", "2099-01-01T00:00:00Z", self._now),
        )
        return uid, token

    def _community(self, name, owner, visibility="public"):
        cid = self._cid(name)
        self._exec(
            "INSERT INTO communities (id, name, type, city, description, creator_id, creator_handle, visibility, status, moderation_status, members_count) "
            "VALUES (?, ?, 'Campus', 'Policy City', 'policy4 community', ?, ?, ?, 'active', 'active', 1)",
            (cid, name, owner, owner, visibility),
        )
        return cid

    def _member(self, cid, uid, role="member", status="active"):
        self._exec(
            "INSERT OR REPLACE INTO community_members (community_id, user_id, role, status) VALUES (?, ?, ?, ?)",
            (cid, uid, role, status),
        )

    def _invite(self, cid, inviter, ref=None, status="active", max_uses=5):
        code = "INV" + secrets.token_hex(5).upper()
        iid = "inv_" + secrets.token_hex(6)
        self._exec(
            "INSERT INTO community_invites (id, invite_code, community_id, inviter_user_id, invite_type, status, max_uses, accepted_count, expires_at, created_at) "
            "VALUES (?, ?, ?, ?, 'community', ?, ?, 0, ?, ?)",
            (iid, code, ref if ref is not None else cid, inviter, status, max_uses, self._exp, self._now),
        )
        return code, iid

    def _legacy_invite(self, ref, inviter, status="active"):
        code = "INV" + secrets.token_hex(5).upper()
        iid = "inv_" + secrets.token_hex(6)
        conn = server.get_db()
        cur = conn.cursor()
        if IS_PG:
            cur.execute("SET session_replication_role = replica")
        else:
            cur.execute("PRAGMA foreign_keys = OFF")
        cur.execute(
            "INSERT INTO community_invites (id, invite_code, community_id, inviter_user_id, invite_type, status, max_uses, accepted_count, expires_at, created_at) "
            "VALUES (?, ?, ?, ?, 'community', ?, 5, 0, ?, ?)",
            (iid, code, ref, inviter, status, self._exp, self._now),
        )
        if IS_PG:
            cur.execute("SET session_replication_role = origin")
        else:
            cur.execute("PRAGMA foreign_keys = ON")
        conn.commit()
        conn.close()
        return code, iid

    def _invite_row(self, code):
        rows = self._all(
            "SELECT id, status, accepted_count, community_id, inviter_user_id FROM community_invites WHERE invite_code = ?",
            (code,),
        )
        return rows[0] if rows else None

    def _event_count(self, code, event_type=None):
        row = self._invite_row(code)
        if not row:
            return 0
        if event_type:
            return self._all(
                "SELECT COUNT(*) FROM community_invite_events WHERE invite_id = ? AND event_type = ?",
                (row[0], event_type),
            )[0][0]
        return self._all("SELECT COUNT(*) FROM community_invite_events WHERE invite_id = ?", (row[0],))[0][0]

    def _is_member(self, cid, uid):
        return bool(
            self._all(
                "SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ? AND status = 'active'",
                (cid, uid),
            )
        )

    def _req(self, path, method="GET", token=None, body=None, timeout=20.0):
        s1, s2 = socket.socketpair()

        class DummyServer:
            pass

        def run_handler():
            try:
                KandidHandler(s1, ("127.0.0.1", 12345), DummyServer())
            except Exception:
                pass
            finally:
                try:
                    s1.close()
                except Exception:
                    pass

        t = threading.Thread(target=run_handler)
        t.daemon = True
        t.start()
        body_bytes = json.dumps(body).encode("utf-8") if body is not None else b""
        req = f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n"
        if token:
            req += f"Authorization: Bearer {token}\r\n"
        if body_bytes:
            req += f"Content-Type: application/json\r\nContent-Length: {len(body_bytes)}\r\n"
        req += "Connection: close\r\n\r\n"
        s2.settimeout(timeout)
        s2.sendall(req.encode("utf-8") + body_bytes)
        try:
            s2.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        chunks = []
        while True:
            try:
                chunk = s2.recv(8192)
                if not chunk:
                    break
                chunks.append(chunk)
            except socket.timeout:
                break
        s2.close()
        t.join(timeout=timeout)
        raw = b"".join(chunks).decode("utf-8", "replace")
        headers_part, _, body_part = raw.partition("\r\n\r\n")
        try:
            status = int(headers_part.splitlines()[0].split()[1])
        except Exception:
            status = 0
        try:
            parsed = json.loads(body_part)
        except Exception:
            parsed = body_part
        return status, parsed

    def _accept(self, code, token):
        return self._req("/api/invite/accept", "POST", token, {"invite_code": code})

    def _revoke(self, code, token):
        row = self._invite_row(code)
        cid = row[3] if row else ""
        return self._req(
            "/api/community/invites/revoke", "POST", token,
            {"community_id": cid, "invite_code": code},
        )

    def _listing_status(self, code, token, cid):
        status, body = self._req(
            f"/api/community/invites?community_id={quote(cid, safe='')}", "GET", token
        )
        self.assertEqual(status, 200, body)
        items = body.get("invites") if isinstance(body, dict) else None
        if items is None and isinstance(body, dict):
            items = body.get("data") or []
        for item in items:
            if item.get("invite_code") == code:
                return item.get("status"), item.get("is_active")
        self.fail(f"invite {code} missing from listing: {body}")

    def _private_setup(self, name):
        owner, owner_tok = self._user(name + "_owner")
        cid = self._community(name, owner, visibility="private")
        self._member(cid, owner, role="owner")
        return owner, owner_tok, cid

    # --- 01 public leave -------------------------------------------------
    def test_01_public_leave_permanently_revokes_invite(self):
        owner, owner_tok = self._user("leave_owner")
        member, member_tok = self._user("leave_member")
        cand, cand_tok = self._user("leave_cand")
        cid = self._community("Leave Public", owner)
        self._member(cid, owner, role="owner")
        self._member(cid, member)
        code, _ = self._invite(cid, member)
        status, body = self._req("/api/community/join", "POST", member_tok, {"community_id": cid})
        self.assertEqual(status, 200, body)
        self.assertEqual(self._invite_row(code)[1], "revoked")
        self.assertEqual(self._event_count(code, "revoked_inviter_ineligible"), 1)
        # Rejoining the public community must not reactivate the old invite.
        status, body = self._req("/api/community/join", "POST", member_tok, {"community_id": cid})
        self.assertEqual(status, 200, body)
        self.assertEqual(self._invite_row(code)[1], "revoked")
        status, body = self._accept(code, cand_tok)
        self.assertEqual(status, 400, body)
        self.assertFalse(self._is_member(cid, cand))

    # --- 02 member removal -----------------------------------------------
    def test_02_member_removal_revokes_and_restore_does_not_reactivate(self):
        owner, owner_tok = self._user("rm_owner")
        member, member_tok = self._user("rm_member")
        cand, cand_tok = self._user("rm_cand")
        cid = self._community("Remove Public", owner)
        self._member(cid, owner, role="owner")
        self._member(cid, member)
        code, _ = self._invite(cid, member)
        status, body = self._req(
            "/api/community/members/remove", "POST", owner_tok,
            {"community_id": cid, "target_user_id": member, "reason": "policy4"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(self._invite_row(code)[1], "revoked")
        self.assertEqual(self._event_count(code, "revoked_inviter_ineligible"), 1)
        status, body = self._req(
            "/api/community/members/restore", "POST", owner_tok,
            {"community_id": cid, "target_user_id": member},
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(self._is_member(cid, member))
        self.assertEqual(self._invite_row(code)[1], "revoked")
        status, body = self._accept(code, cand_tok)
        self.assertEqual(status, 400, body)
        self.assertFalse(self._is_member(cid, cand))
        listing = self._listing_status(code, owner_tok, cid)
        self.assertEqual(listing, ("revoked", False))

    # --- 03 visibility public -> private ----------------------------------
    def test_03_visibility_change_revokes_member_invites_only(self):
        owner, owner_tok = self._user("vis_owner")
        member, member_tok = self._user("vis_member")
        cand, cand_tok = self._user("vis_cand")
        cid = self._community("Visibility Public", owner)
        self._member(cid, owner, role="owner")
        self._member(cid, member)
        member_code, _ = self._invite(cid, member)
        owner_code, _ = self._invite(cid, owner)
        status, body = self._req(
            "/api/community/settings", "POST", owner_tok,
            {"community_id": cid, "visibility": "private"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(self._invite_row(member_code)[1], "revoked")
        self.assertEqual(self._event_count(member_code, "revoked_inviter_ineligible"), 1)
        self.assertEqual(self._invite_row(owner_code)[1], "active")
        # Restoring public visibility must not reactivate the revoked invite.
        status, body = self._req(
            "/api/community/settings", "POST", owner_tok,
            {"community_id": cid, "visibility": "public"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(self._invite_row(member_code)[1], "revoked")
        status, body = self._accept(member_code, cand_tok)
        self.assertEqual(status, 400, body)
        self.assertFalse(self._is_member(cid, cand))

    # --- 04 moderation suspension -----------------------------------------
    def test_04_moderation_suspension_revokes_and_restore_does_not(self):
        owner, owner_tok = self._user("mod_owner")
        member, member_tok = self._user("mod_member")
        cand, cand_tok = self._user("mod_cand")
        cid = self._community("Moderation Public", owner)
        self._member(cid, owner, role="owner")
        self._member(cid, member)
        code, _ = self._invite(cid, member)
        status, body = self._req(
            "/api/community/moderation/action", "POST", owner_tok,
            {"community_id": cid, "action": "suspend", "target_type": "user", "target_id": member, "reason": "policy4"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(self._invite_row(code)[1], "revoked")
        self.assertEqual(self._event_count(code, "revoked_inviter_ineligible"), 1)
        status, body = self._req(
            "/api/community/moderation/action", "POST", owner_tok,
            {"community_id": cid, "action": "restore", "target_type": "user", "target_id": member},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(self._invite_row(code)[1], "revoked")
        status, body = self._accept(code, cand_tok)
        self.assertEqual(status, 400, body)
        self.assertFalse(self._is_member(cid, cand))

    # --- 05 account suspension and admin role loss ------------------------
    def test_05_account_suspension_and_platform_admin_role_loss(self):
        admin, admin_tok = self._admin("plat_admin")
        founder, founder_tok = self._admin("plat_founder", role="founder")
        target, target_tok = self._user("acct_target", role="admin")
        owner, owner_tok = self._user("acct_owner")
        cand, cand_tok = self._user("acct_cand")
        # Platform admin is eligible for a private invite without membership.
        priv_cid = self._community("Admin Private", owner, visibility="private")
        self._member(priv_cid, owner, role="owner")
        admin_code, _ = self._invite(priv_cid, target)
        status, body = self._req(
            f"/api/admin/users/{target}/role", "POST", founder_tok,
            {"role": "student", "reason": "policy4 role loss"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(self._invite_row(admin_code)[1], "revoked")
        self.assertEqual(self._event_count(admin_code, "revoked_inviter_ineligible"), 1)
        # Re-promotion must not reactivate the revoked invite.
        status, body = self._req(
            f"/api/admin/users/{target}/role", "POST", founder_tok,
            {"role": "admin", "reason": "policy4 re-promotion"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(self._invite_row(admin_code)[1], "revoked")
        status, body = self._accept(admin_code, cand_tok)
        self.assertEqual(status, 400, body)
        self.assertFalse(self._is_member(priv_cid, cand))

        # Account suspension revokes all active invites for the suspended user.
        cid = self._community("Account Public", owner)
        self._member(cid, owner, role="owner")
        member, member_tok = self._user("acct_member")
        self._member(cid, member)
        susp_code, _ = self._invite(cid, member)
        status, body = self._req(
            f"/api/admin/users/{member}/status", "POST", admin_tok,
            {"status": "suspended", "reason": "policy4 suspension"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(self._invite_row(susp_code)[1], "revoked")
        self.assertEqual(self._event_count(susp_code, "revoked_inviter_ineligible"), 1)
        # Unsuspension must not reactivate the invite.
        status, body = self._req(
            f"/api/admin/users/{member}/status", "POST", admin_tok,
            {"status": "active", "reason": "policy4 restore"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(self._invite_row(susp_code)[1], "revoked")
        status, body = self._accept(susp_code, cand_tok)
        self.assertEqual(status, 400, body)
        self.assertFalse(self._is_member(cid, cand))

    # --- 06 ownership transfer --------------------------------------------
    def test_06_ownership_transfer_revokes_old_owner_private_invites(self):
        owner, owner_tok = self._user("tr_owner")
        new_owner, new_owner_tok = self._user("tr_new")
        cand, cand_tok = self._user("tr_cand")
        cid = self._community("Transfer Private", owner, visibility="private")
        self._member(cid, owner, role="owner")
        self._member(cid, new_owner, role="admin")
        code, _ = self._invite(cid, owner)
        status, body = self._req(
            "/api/community/transfer-ownership", "POST", owner_tok,
            {"community_id": cid, "new_owner_user_id": new_owner, "confirmation": "TRANSFER"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(self._invite_row(code)[1], "revoked")
        self.assertEqual(self._event_count(code, "revoked_inviter_ineligible"), 1)
        # Old owner restored to admin still cannot use the revoked invite.
        self._exec(
            "UPDATE community_members SET role = 'admin' WHERE community_id = ? AND user_id = ?",
            (cid, owner),
        )
        self.assertEqual(self._invite_row(code)[1], "revoked")
        status, body = self._accept(code, cand_tok)
        self.assertEqual(status, 400, body)
        self.assertFalse(self._is_member(cid, cand))

    # --- 07 listing and preview persist revocation -------------------------
    def test_07_listing_and_preview_persist_revocation_with_legacy_refs(self):
        owner, owner_tok = self._user("list_owner")
        member, member_tok = self._user("list_member")
        cand, cand_tok = self._user("list_cand")
        cname = "Legacy List " + self.tag
        cid = self._community(cname, owner)
        self._member(cid, owner, role="owner")
        self._member(cid, member)
        legacy_ref = "  " + cname.lower() + "  "
        list_code, _ = self._legacy_invite(legacy_ref, member)
        # Simulate an eligibility loss that bypassed route hooks.
        self._exec(
            "DELETE FROM community_members WHERE community_id = ? AND user_id = ?",
            (cid, member),
        )
        listed = self._listing_status(list_code, owner_tok, cid)
        self.assertEqual(listed, ("revoked", False))
        self.assertEqual(self._invite_row(list_code)[1], "revoked")
        self.assertEqual(self._event_count(list_code, "revoked_inviter_ineligible"), 1)

        preview_code, _ = self._legacy_invite(legacy_ref, member)
        status, body = self._req("/api/invite/preview?code=" + preview_code, "GET")
        self.assertEqual(status, 200, body)
        self.assertFalse(body.get("success"), body)
        self.assertEqual(body.get("status"), "revoked")
        self.assertIs(body.get("is_active"), False)
        self.assertEqual(self._invite_row(preview_code)[1], "revoked")
        self.assertEqual(self._event_count(preview_code, "revoked_inviter_ineligible"), 1)
        # A second preview stays revoked and does not add a second audit event.
        status, body2 = self._req("/api/invite/preview?code=" + preview_code, "GET")
        self.assertEqual(status, 200, body2)
        self.assertEqual(body2.get("status"), "revoked")
        self.assertEqual(self._event_count(preview_code, "revoked_inviter_ineligible"), 1)
        status, body3 = self._accept(preview_code, cand_tok)
        self.assertEqual(status, 400, body3)
        self.assertFalse(self._is_member(cid, cand))

    # --- 08 all consumption routes reject revoked --------------------------
    def test_08_all_consumption_routes_reject_revoked_invite(self):
        owner, owner_tok, cid = self._private_setup("consume")
        cand, cand_tok = self._user("consume_cand")
        cand2, cand2_tok = self._user("consume_cand2")
        code, _ = self._invite(cid, owner)
        # Create a pending join request while the invite is active.
        status, body = self._req(
            "/api/community/join-request", "POST", cand2_tok,
            {"community_id": cid, "invite_code": code},
        )
        self.assertEqual(status, 201, body)
        req_id = self._all(
            "SELECT id FROM community_join_requests WHERE community_id = ? AND user_id = ?",
            (cid, cand2),
        )[0][0]
        status, body = self._revoke(code, owner_tok)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._invite_row(code)[1], "revoked")
        self.assertEqual(self._event_count(code, "revoked_manual"), 1)

        status, body = self._accept(code, cand_tok)
        self.assertEqual(status, 400, body)
        self.assertFalse(self._is_member(cid, cand))
        status, body = self._req("/api/invite/preview?code=" + code, "GET")
        self.assertEqual(status, 200, body)
        self.assertEqual(body.get("status"), "revoked")
        self.assertIs(body.get("is_active"), False)
        status, body = self._req(
            "/api/community/join", "POST", cand_tok,
            {"community_id": cid, "invite_code": code},
        )
        self.assertEqual(status, 400, body)
        self.assertFalse(self._is_member(cid, cand))
        status, body = self._req(
            "/api/community/join-request", "POST", cand_tok,
            {"community_id": cid, "invite_code": code},
        )
        self.assertEqual(status, 400, body)
        status, body = self._req(
            "/api/community/join-requests/review", "POST", owner_tok,
            {"community_id": cid, "request_id": req_id, "action": "approve"},
        )
        self.assertEqual(status, 400, body)
        self.assertFalse(self._is_member(cid, cand2))
        self.assertEqual(
            self._all("SELECT status FROM community_join_requests WHERE id = ?", (req_id,)),
            [("pending",)],
        )

    # --- 09 manual revoke concurrency and idempotency ----------------------
    def test_09_manual_revoke_concurrent_and_idempotent(self):
        owner, owner_tok, cid = self._private_setup("manual")
        code, _ = self._invite(cid, owner)
        results = []
        barrier = threading.Barrier(2)

        def worker():
            barrier.wait(timeout=10)
            results.append(self._revoke(code, owner_tok))

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=25)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(s == 200 for s, _ in results), results)
        self.assertEqual(self._invite_row(code)[1], "revoked")
        self.assertEqual(self._event_count(code, "revoked_manual"), 1)
        status, body = self._revoke(code, owner_tok)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._event_count(code, "revoked_manual"), 1)

    # --- 10 cleanup idempotency and legacy references ----------------------
    def test_10_cleanup_idempotent_and_handles_legacy_refs(self):
        owner, owner_tok = self._user("clean_owner")
        member, member_tok = self._user("clean_member")
        cname = "Legacy Cleanup " + self.tag
        cid = self._community(cname, owner)
        self._member(cid, owner, role="owner")
        self._member(cid, member)
        legacy_ref = "  " + cname.lower() + "  "
        bad_code, _ = self._legacy_invite(legacy_ref, member)
        good_code, _ = self._legacy_invite(legacy_ref, owner)
        already_code, _ = self._legacy_invite(legacy_ref, member, status="revoked")
        self._exec(
            "DELETE FROM community_members WHERE community_id = ? AND user_id = ?",
            (cid, member),
        )
        first = server.cleanup_ineligible_invites()
        second = server.cleanup_ineligible_invites()
        self.assertIn(bad_code, first)
        self.assertNotIn(good_code, first)
        self.assertNotIn(already_code, first)
        self.assertEqual(second, [])
        self.assertEqual(self._invite_row(bad_code)[1], "revoked")
        self.assertEqual(self._invite_row(good_code)[1], "active")
        self.assertEqual(self._invite_row(already_code)[1], "revoked")
        self.assertEqual(self._event_count(bad_code, "revoked_inviter_ineligible"), 1)

    # --- 11 audit failure rollback -----------------------------------------
    def test_11_audit_failure_rolls_back_acceptance_and_revocation_mutation(self):
        owner, owner_tok, cid = self._private_setup("audit")
        member, member_tok = self._user("audit_member")
        cand, cand_tok = self._user("audit_cand")
        self._member(cid, member, role="admin")
        code, _ = self._invite(cid, owner)
        original = server._insert_invite_event_strict

        def boom(*args, **kwargs):
            raise RuntimeError("forced invite audit failure")

        server._insert_invite_event_strict = boom
        try:
            status, body = self._accept(code, cand_tok)
            self.assertEqual(status, 500, body)
            self.assertFalse(self._is_member(cid, cand))
            self.assertEqual(self._invite_row(code)[2], 0)
            self.assertEqual(self._invite_row(code)[1], "active")
            self.assertEqual(self._event_count(code), 0)

            public_code, _ = self._invite(cid, member)
            status, body = self._req(
                "/api/community/members/remove", "POST", owner_tok,
                {"community_id": cid, "target_user_id": member, "reason": "audit failure"},
            )
            self.assertEqual(status, 500, body)
            self.assertTrue(self._is_member(cid, member))
            self.assertEqual(self._invite_row(public_code)[1], "active")
            self.assertEqual(self._event_count(public_code), 0)
        finally:
            server._insert_invite_event_strict = original
        # Normal operation still succeeds after restoring audit insertion.
        status, body = self._accept(code, cand_tok)
        self.assertEqual(status, 200, body)
        self.assertTrue(self._is_member(cid, cand))

    # --- 12 acceptance versus eligibility-loss races -----------------------
    def test_12_acceptance_race_with_demotion(self):
        owner, owner_tok = self._user("race_demote_owner")
        member, member_tok = self._user("race_demote_member")
        cand, cand_tok = self._user("race_demote_cand")
        cid = self._community("Race Demote Private", owner, visibility="private")
        self._member(cid, owner, role="owner")
        self._member(cid, member, role="admin")
        code, _ = self._invite(cid, member)
        dconn = server.get_db()
        dc = dconn.cursor()
        if IS_PG:
            dc.execute("SELECT id FROM communities WHERE id = ? FOR UPDATE", (cid,))
        else:
            dconn.execute("BEGIN IMMEDIATE")
        dc.execute(
            "UPDATE community_members SET role = 'member' WHERE community_id = ? AND user_id = ?",
            (cid, member),
        )
        outcome = {}
        t = threading.Thread(target=lambda: outcome.setdefault("r", self._accept(code, cand_tok)))
        t.start()
        time.sleep(0.35)
        dconn.commit()
        dconn.close()
        t.join(timeout=25)
        status, body = outcome["r"]
        self.assertIn(status, (400, 403), body)
        self.assertFalse(self._is_member(cid, cand))
        self.assertEqual(self._invite_row(code)[1], "revoked")
        self.assertEqual(self._event_count(code, "revoked_inviter_ineligible"), 1)

    def test_13_acceptance_race_with_removal(self):
        # Use fresh owner/member specific to this race through a custom helper.
        owner, owner_tok, cid = self._private_setup("race_rm")
        member, member_tok = self._user("race_rm_member")
        cand, cand_tok = self._user("race_rm_cand")
        self._member(cid, member, role="admin")
        code, _ = self._invite(cid, member)
        dconn = server.get_db()
        dc = dconn.cursor()
        if IS_PG:
            dc.execute("SELECT id FROM communities WHERE id = ? FOR UPDATE", (cid,))
        else:
            dconn.execute("BEGIN IMMEDIATE")
        dc.execute(
            "DELETE FROM community_members WHERE community_id = ? AND user_id = ?",
            (cid, member),
        )
        outcome = {}
        t = threading.Thread(target=lambda: outcome.setdefault("r", self._accept(code, cand_tok)))
        t.start()
        time.sleep(0.35)
        dconn.commit()
        dconn.close()
        t.join(timeout=25)
        status, body = outcome["r"]
        self.assertIn(status, (400, 403), body)
        self.assertFalse(self._is_member(cid, cand))
        self.assertEqual(self._invite_row(code)[1], "revoked")
        self.assertEqual(self._event_count(code, "revoked_inviter_ineligible"), 1)

    def test_14_acceptance_race_with_suspension(self):
        owner, owner_tok, cid = self._private_setup("race_susp")
        member, member_tok = self._user("race_susp_member")
        cand, cand_tok = self._user("race_susp_cand")
        self._member(cid, member)
        code, _ = self._invite(cid, member)
        dconn = server.get_db()
        dc = dconn.cursor()
        if IS_PG:
            dc.execute("SELECT id FROM communities WHERE id = ? FOR UPDATE", (cid,))
        else:
            dconn.execute("BEGIN IMMEDIATE")
        dc.execute(
            "UPDATE users SET account_status = 'suspended' WHERE id = ?",
            (member,),
        )
        outcome = {}
        t = threading.Thread(target=lambda: outcome.setdefault("r", self._accept(code, cand_tok)))
        t.start()
        time.sleep(0.35)
        dconn.commit()
        dconn.close()
        t.join(timeout=25)
        status, body = outcome["r"]
        self.assertIn(status, (400, 403), body)
        self.assertFalse(self._is_member(cid, cand))
        self.assertEqual(self._invite_row(code)[1], "revoked")
        self.assertEqual(self._event_count(code, "revoked_inviter_ineligible"), 1)

    def test_15_acceptance_race_with_visibility_change(self):
        owner, owner_tok = self._user("race_vis_owner")
        member, member_tok = self._user("race_vis_member")
        cand, cand_tok = self._user("race_vis_cand")
        cid = self._community("Race Visibility", owner, visibility="public")
        self._member(cid, owner, role="owner")
        self._member(cid, member)
        code, _ = self._invite(cid, member)
        dconn = server.get_db()
        dc = dconn.cursor()
        if IS_PG:
            dc.execute("SELECT id FROM communities WHERE id = ? FOR UPDATE", (cid,))
        else:
            dconn.execute("BEGIN IMMEDIATE")
        dc.execute("UPDATE communities SET visibility = 'private' WHERE id = ?", (cid,))
        outcome = {}
        t = threading.Thread(target=lambda: outcome.setdefault("r", self._accept(code, cand_tok)))
        t.start()
        time.sleep(0.35)
        dconn.commit()
        dconn.close()
        t.join(timeout=25)
        status, body = outcome["r"]
        self.assertIn(status, (400, 403), body)
        self.assertFalse(self._is_member(cid, cand))
        self.assertEqual(self._invite_row(code)[1], "revoked")
        self.assertEqual(self._event_count(code, "revoked_inviter_ineligible"), 1)

    # --- 16 two accepts vs revocation in both lock orders ------------------
    def test_16_two_accepts_versus_revocation_revocation_wins_first(self):
        owner, owner_tok, cid = self._private_setup("order_revoke")
        cand1, tok1 = self._user("order_cand1")
        cand2, tok2 = self._user("order_cand2")
        code, _ = self._invite(cid, owner)
        dconn = server.get_db()
        dc = dconn.cursor()
        if IS_PG:
            dc.execute("SELECT id FROM communities WHERE id = ? FOR UPDATE", (cid,))
            dc.execute("SELECT id FROM community_invites WHERE invite_code = ? FOR UPDATE", (code,))
        else:
            dconn.execute("BEGIN IMMEDIATE")
        dc.execute("UPDATE community_invites SET status = 'revoked' WHERE invite_code = ?", (code,))
        results = []
        barrier = threading.Barrier(3)

        def worker(tok):
            barrier.wait(timeout=10)
            results.append(self._accept(code, tok))

        threads = [threading.Thread(target=worker, args=(tok,)) for tok in (tok1, tok2)]
        for t in threads:
            t.start()
        barrier.wait(timeout=10)
        time.sleep(0.35)
        dconn.commit()
        dconn.close()
        for t in threads:
            t.join(timeout=25)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(s in (400, 403) for s, _ in results), results)
        self.assertFalse(self._is_member(cid, cand1))
        self.assertFalse(self._is_member(cid, cand2))
        self.assertEqual(self._invite_row(code)[2], 0)

    def test_17_two_accepts_versus_revocation_acceptance_wins_first(self):
        owner, owner_tok, cid = self._private_setup("order_accept")
        cand1, tok1 = self._user("order_accept_cand1")
        cand2, tok2 = self._user("order_accept_cand2")
        code, _ = self._invite(cid, owner, max_uses=5)
        results = []
        barrier = threading.Barrier(2)

        def worker(tok):
            barrier.wait(timeout=10)
            results.append(self._accept(code, tok))

        threads = [threading.Thread(target=worker, args=(tok,)) for tok in (tok1, tok2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=25)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(s == 200 for s, _ in results), results)
        self.assertTrue(self._is_member(cid, cand1))
        self.assertTrue(self._is_member(cid, cand2))
        self.assertEqual(self._invite_row(code)[2], 2)
        status, body = self._revoke(code, owner_tok)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._invite_row(code)[1], "revoked")
        self.assertEqual(self._invite_row(code)[2], 2)
        # Membership grants committed before revocation remain intact.
        self.assertTrue(self._is_member(cid, cand1))
        self.assertTrue(self._is_member(cid, cand2))
        self.assertEqual(self._event_count(code, "revoked_manual"), 1)

    # --- 18 listing versus acceptance race --------------------------------
    def test_18_listing_versus_acceptance_race_never_grants_member(self):
        owner, owner_tok = self._user("listrace_owner")
        member, member_tok = self._user("listrace_member")
        cand, cand_tok = self._user("listrace_cand")
        cid = self._community("List Race Public", owner)
        self._member(cid, owner, role="owner")
        self._member(cid, member)
        code, _ = self._invite(cid, member)
        # Direct demotion bypasses hooks; both listing and acceptance detect it.
        self._exec(
            "UPDATE community_members SET role = 'member' WHERE community_id = ? AND user_id = ?",
            (cid, owner),
        )
        # Make the inviter ineligible by changing the community to private.
        self._exec("UPDATE communities SET visibility = 'private' WHERE id = ?", (cid,))
        barrier = threading.Barrier(2)
        results = {}

        def listing_worker():
            barrier.wait(timeout=10)
            results["listing"] = self._req(
                f"/api/community/invites?community_id={quote(cid, safe='')}", "GET", owner_tok
            )

        def accept_worker():
            barrier.wait(timeout=10)
            results["accept"] = self._accept(code, cand_tok)

        t1 = threading.Thread(target=listing_worker)
        t2 = threading.Thread(target=accept_worker)
        t1.start()
        t2.start()
        t1.join(timeout=25)
        t2.join(timeout=25)
        self.assertIn("listing", results)
        self.assertIn("accept", results)
        lstatus, lbody = results["listing"]
        astatus, abody = results["accept"]
        self.assertEqual(lstatus, 200, lbody)
        self.assertIn(astatus, (400, 403), abody)
        self.assertFalse(self._is_member(cid, cand))
        self.assertEqual(self._invite_row(code)[1], "revoked")
        self.assertGreaterEqual(self._event_count(code, "revoked_inviter_ineligible"), 1)

    # --- 19 public invite creation policy unchanged smoke ------------------
    def test_19_public_invite_creation_policy_unchanged_smoke(self):
        owner, owner_tok = self._user("pub_owner")
        member, member_tok = self._user("pub_member")
        cid = self._community("Public Policy Smoke", owner)
        self._member(cid, owner, role="owner")
        self._member(cid, member)
        status, body = self._req(
            "/api/invite/create", "POST", owner_tok, {"community_id": cid}
        )
        self.assertEqual(status, 201, body)
        self.assertEqual(self._invite_row(body["invite_code"])[1], "active")


    # --- 20 account deletion cascade decision ------------------------------
    def test_20_account_deletion_cascade_removes_invites_and_audit_events(self):
        owner, owner_tok = self._user("del_owner")
        member, member_tok = self._user("del_member")
        cid = self._community("Delete Public", owner)
        self._member(cid, owner, role="owner")
        self._member(cid, member)
        code, _ = self._invite(cid, member)
        status, body = self._req("/api/invite/preview?code=" + code, "GET")
        self.assertEqual(status, 200, body)
        self.assertGreaterEqual(self._event_count(code), 1)
        # Existing FK cascade policy: deleting the inviter cascades to invites
        # and invite audit events. Retention is unchanged by Policy 4.
        self._exec("DELETE FROM users WHERE id = ?", (member,))
        self.assertIsNone(self._invite_row(code))
        self.assertEqual(
            self._all(
                "SELECT COUNT(*) FROM community_invite_events WHERE invite_code = ?",
                (code,),
            )[0][0],
            0,
        )



if __name__ == "__main__":
    unittest.main(verbosity=2)
