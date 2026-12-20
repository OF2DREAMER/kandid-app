#!/usr/bin/env python3
"""Phase 3 regression tests for Community Access P1 authorization fixes."""

import os
os.environ["DATABASE_URL"] = ""
os.environ["ENVIRONMENT"] = "development"

import json
import shutil
import socket
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server
from server import KandidHandler


class TestCommunityAccessP1(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="kindid_access_p1_")
        self._orig_db = server.DB_FILE
        self._orig_static = server.STATIC_DIR
        self._orig_url = server.DATABASE_URL
        self._orig_env = server.ENVIRONMENT
        self._orig_cloudinary = (
            getattr(server, "CLOUDINARY_URL", ""),
            getattr(server, "CLOUDINARY_CLOUD_NAME", ""),
            getattr(server, "CLOUDINARY_API_KEY", ""),
            getattr(server, "CLOUDINARY_API_SECRET", ""),
        )
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(self._tmpdir, "access_p1.db")
        server.STATIC_DIR = self._tmpdir
        server.ENVIRONMENT = "development"
        server.CLOUDINARY_URL = ""
        server.CLOUDINARY_CLOUD_NAME = ""
        server.CLOUDINARY_API_KEY = ""
        server.CLOUDINARY_API_SECRET = ""
        server.rate_limiter.buckets.clear()
        server.init_db()
        self._now = datetime.now(timezone.utc).isoformat()
        self._exp = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()

    def tearDown(self):
        try:
            server.DB_FILE = self._orig_db
            server.STATIC_DIR = self._orig_static
            server.DATABASE_URL = self._orig_url
            server.ENVIRONMENT = self._orig_env
            (server.CLOUDINARY_URL, server.CLOUDINARY_CLOUD_NAME,
             server.CLOUDINARY_API_KEY, server.CLOUDINARY_API_SECRET) = self._orig_cloudinary
        finally:
            shutil.rmtree(self._tmpdir, ignore_errors=True)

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

    def _user(self, uid, campus="Campus P1"):
        handle = uid.lower()
        self._exec(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, email_verified, is_onboarded, account_status) "
            "VALUES (?, ?, ?, ?, 'h', 's', ?, 'student', 1, 1, 'active')",
            (uid, uid + "@example.test", handle, handle.title(), campus),
        )
        token = "tok_" + uid
        self._exec(
            "INSERT INTO sessions (id, token, user_id, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
            ("sess_" + uid, token, uid, "2099-01-01T00:00:00Z", self._now),
        )
        return uid

    def _community(self, cid, name, owner, visibility="public", status="active", moderation_status="active"):
        self._exec(
            "INSERT INTO communities (id, name, type, city, description, creator_id, creator_handle, visibility, status, moderation_status, members_count) "
            "VALUES (?, ?, 'Campus', 'Probe City', 'probe community', ?, ?, ?, ?, ?, 1)",
            (cid, name, owner, owner, visibility, status, moderation_status),
        )

    def _member(self, cid, uid, role="member", status="active"):
        self._exec(
            "INSERT OR REPLACE INTO community_members (community_id, user_id, role, status) VALUES (?, ?, ?, ?)",
            (cid, uid, role, status),
        )

    def _post(self, pid, uid, cid, campus="Campus P1", moderation_status="active", is_private=0):
        self._exec(
            "INSERT INTO posts (id, user_id, author_handle, author_name, main_img, pip_img, caption, campus, circle, is_private, moderation_status, created_at, primary_community_id, context_community_id) "
            "VALUES (?, ?, ?, ?, '/uploads/m.png', '/uploads/p.png', 'probe post', ?, 'campus', ?, ?, ?, ?, ?)",
            (pid, uid, uid.lower(), uid.title(), campus, is_private, moderation_status, self._now, cid, cid),
        )

    def _report(self, rid, cid, reporter, target_type, target_id):
        self._exec(
            "INSERT INTO community_reports (id, community_id, reporter_id, target_type, target_id, reason, details, status) "
            "VALUES (?, ?, ?, ?, ?, 'probe', 'regression report', 'pending')",
            (rid, cid, reporter, target_type, target_id),
        )

    def _invite(self, cid, inviter, code, invite_id="inv_p1"):
        self._exec(
            "INSERT INTO community_invites (id, invite_code, community_id, inviter_user_id, invite_type, status, max_uses, accepted_count, expires_at, created_at) "
            "VALUES (?, ?, ?, ?, 'community', 'active', 5, 0, ?, ?)",
            (invite_id, code, cid, inviter, self._exp, self._now),
        )

    def _req(self, path, method="GET", token=None, body=None):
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

        import threading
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
        s2.settimeout(10.0)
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
        t.join(timeout=10.0)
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

    def test_01_cross_community_report_actions_rejected_for_all_actions(self):
        owner_a = self._user("p1_owner_a")
        mod_a = self._user("p1_mod_a")
        owner_b = self._user("p1_owner_b")
        self._community("comm_p1_a", "Alpha P1 Public", owner_a)
        self._community("comm_p1_b", "Beta P1 Public", owner_b)
        self._member("comm_p1_a", owner_a, "owner")
        self._member("comm_p1_a", mod_a, "moderator")
        self._member("comm_p1_b", owner_b, "owner")
        tok_mod_a = "tok_" + mod_a

        actions = ["dismiss", "review", "hide", "remove", "suspend", "restore"]
        for idx, action in enumerate(actions):
            target_b = self._user(f"p1_target_b_{idx}")
            self._member("comm_p1_b", target_b, "member")
            rid = f"rep_p1_b_{action}"
            self._report(rid, "comm_p1_b", owner_b, "user", target_b)
            before = self._all(
                "SELECT status, action_taken, reviewed_by FROM community_reports WHERE id = ?", (rid,)
            )
            supplied_comm = "comm_p1_a" if idx % 2 == 0 else "Alpha P1 Public"
            status, body = self._req(
                "/api/community/moderation/action", "POST", tok_mod_a,
                {"community_id": supplied_comm, "report_id": rid, "action": action},
            )
            self.assertEqual(status, 403, f"action {action} should reject cross-community report: {body}")
            self.assertEqual(body.get("code"), "REPORT_NOT_IN_COMMUNITY")
            after = self._all(
                "SELECT status, action_taken, reviewed_by FROM community_reports WHERE id = ?", (rid,)
            )
            self.assertEqual(after, before, f"action {action} modified another community's report")

        # A report ID without a supplied community must authorize against the report's community.
        rid_only = "rep_p1_b_only"
        self._report(rid_only, "comm_p1_b", owner_b, "user", self._user("p1_target_b_only"))
        status, body = self._req(
            "/api/community/moderation/action", "POST", tok_mod_a,
            {"report_id": rid_only, "action": "dismiss"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(
            self._all("SELECT status FROM community_reports WHERE id = ?", (rid_only,)),
            [("pending",)],
        )

    def test_02_same_community_moderation_by_id_and_name_preserved(self):
        owner = self._user("p1_owner_same")
        mod = self._user("p1_mod_same")
        member = self._user("p1_member_same")
        self._community("comm_p1_same", "Alpha Same P1", owner)
        self._member("comm_p1_same", owner, "owner")
        self._member("comm_p1_same", mod, "moderator")
        self._member("comm_p1_same", member, "member")
        self._post("post_p1_same_1", member, "comm_p1_same", campus="Different Campus")
        self._post("post_p1_same_2", member, "comm_p1_same", campus="Different Campus")
        self._report("rep_p1_same_1", "comm_p1_same", member, "moment", "post_p1_same_1")
        self._report("rep_p1_same_2", "comm_p1_same", member, "moment", "post_p1_same_2")
        tok_mod = "tok_" + mod
        tok_owner = "tok_" + owner

        status, body = self._req(
            "/api/community/moderation/action", "POST", tok_mod,
            {"community_id": "Alpha Same P1", "report_id": "rep_p1_same_1", "action": "hide"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(self._all("SELECT moderation_status FROM posts WHERE id = 'post_p1_same_1'"), [("hidden",)])
        self.assertEqual(
            self._all("SELECT community_id, action FROM moderation_audit_log WHERE target_id = 'post_p1_same_1'"),
            [("comm_p1_same", "hide")],
        )
        self.assertEqual(
            self._all("SELECT status, action_taken FROM community_reports WHERE id = 'rep_p1_same_1'"),
            [("actioned", "hidden")],
        )

        status, body = self._req(
            "/api/community/moderation/action", "POST", tok_mod,
            {"community_id": "comm_p1_same", "report_id": "rep_p1_same_2", "action": "remove"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            self._all("SELECT moderation_status, is_private FROM posts WHERE id = 'post_p1_same_2'"),
            [("removed", 1)],
        )
        status, body = self._req(
            "/api/community/moderation/action", "POST", tok_owner,
            {"community_id": "Alpha Same P1", "report_id": "rep_p1_same_2", "action": "restore"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            self._all("SELECT moderation_status FROM posts WHERE id = 'post_p1_same_2'"),
            [("active",)],
        )

        # Dismiss and review still work on a report in the same community.
        self._report("rep_p1_same_dismiss", "comm_p1_same", owner, "moment", "post_p1_same_1")
        self._report("rep_p1_same_review", "comm_p1_same", mod, "moment", "post_p1_same_1")
        for action, rid in (("dismiss", "rep_p1_same_dismiss"), ("review", "rep_p1_same_review")):
            status, body = self._req(
                "/api/community/moderation/action", "POST", tok_mod,
                {"community_id": "Alpha Same P1", "report_id": rid, "action": action},
            )
            self.assertEqual(status, 200, body)
        self.assertEqual(
            self._all("SELECT status FROM community_reports WHERE id = 'rep_p1_same_dismiss'"),
            [("dismissed",)],
        )
        self.assertEqual(
            self._all("SELECT status FROM community_reports WHERE id = 'rep_p1_same_review'"),
            [("reviewed",)],
        )

        # Same-community suspend/restore still works with canonical writes.
        status, body = self._req(
            "/api/community/moderation/action", "POST", tok_mod,
            {"community_id": "Alpha Same P1", "target_type": "user", "target_id": member, "action": "suspend"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            self._all("SELECT community_id FROM community_suspensions WHERE user_id = ?", (member,)),
            [("comm_p1_same",)],
        )
        self.assertEqual(
            self._all("SELECT status FROM community_members WHERE community_id = 'comm_p1_same' AND user_id = ?", (member,)),
            [("suspended",)],
        )
        status, body = self._req(
            "/api/community/moderation/action", "POST", tok_owner,
            {"community_id": "comm_p1_same", "target_type": "user", "target_id": member, "action": "restore"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            self._all("SELECT status FROM community_members WHERE community_id = 'comm_p1_same' AND user_id = ?", (member,)),
            [("active",)],
        )
        self.assertEqual(
            self._all("SELECT id FROM community_suspensions WHERE user_id = ?", (member,)),
            [],
        )

    def test_03_campus_name_fallback_rejected_for_hide_remove_restore(self):
        owner_a = self._user("p1_camp_owner_a")
        owner_b = self._user("p1_camp_owner_b")
        self._community("comm_p1_camp_a", "Alpha Campus P1", owner_a)
        self._community("comm_p1_camp_b", "Beta Campus P1", owner_b)
        self._member("comm_p1_camp_a", owner_a, "owner")
        self._member("comm_p1_camp_b", owner_b, "owner")
        self._post("post_p1_camp_hide", owner_b, "comm_p1_camp_b", campus="Alpha Campus P1")
        self._post("post_p1_camp_remove", owner_b, "comm_p1_camp_b", campus="Alpha Campus P1")
        self._post("post_p1_camp_restore", owner_b, "comm_p1_camp_b", campus="Alpha Campus P1", moderation_status="removed", is_private=1)
        self._post("post_p1_camp_same", owner_a, "comm_p1_camp_a", campus="Different Campus")
        tok_owner_a = "tok_" + owner_a

        targets = [
            ("hide", "post_p1_camp_hide", "active", 0),
            ("remove", "post_p1_camp_remove", "active", 0),
            ("restore", "post_p1_camp_restore", "removed", 1),
        ]
        for action, pid, expected_status, expected_private in targets:
            status, body = self._req(
                "/api/community/moderation/action", "POST", tok_owner_a,
                {"community_id": "Alpha Campus P1", "action": action, "target_type": "moment", "target_id": pid},
            )
            self.assertEqual(status, 403, f"campus fallback {action} must reject: {body}")
            self.assertEqual(body.get("code"), "MODERATION_TARGET_NOT_IN_COMMUNITY")
            self.assertEqual(
                self._all("SELECT moderation_status, is_private FROM posts WHERE id = ?", (pid,)),
                [(expected_status, expected_private)],
                f"cross-community {action} changed the target post",
            )
        self.assertEqual(
            self._all(
                "SELECT COUNT(*) FROM moderation_audit_log WHERE target_id IN ('post_p1_camp_hide', 'post_p1_camp_remove', 'post_p1_camp_restore')"
            ),
            [(0,)],
        )

        # Same-community target ownership still works without relying on campus text.
        status, body = self._req(
            "/api/community/moderation/action", "POST", tok_owner_a,
            {"community_id": "Alpha Campus P1", "action": "hide", "target_type": "moment", "target_id": "post_p1_camp_same"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            self._all("SELECT moderation_status FROM posts WHERE id = 'post_p1_camp_same'"),
            [("hidden",)],
        )

    def test_04_suspension_by_community_name_writes_canonical_and_revokes_access(self):
        owner = self._user("p1_priv_owner")
        target = self._user("p1_priv_target")
        self._community("comm_p1_priv", "Alpha Private P1", owner, visibility="private")
        self._member("comm_p1_priv", owner, "owner")
        self._member("comm_p1_priv", target, "member")
        self._invite("comm_p1_priv", owner, "P1PRIVINV", invite_id="inv_p1_priv")
        # Seed a legacy name-keyed row to prove suspension normalizes it to the canonical ID.
        self._exec(
            "INSERT INTO community_suspensions (id, community_id, user_id, reason) VALUES ('susp_p1_legacy', 'Alpha Private P1', ?, 'legacy')",
            (target,),
        )
        tok_owner = "tok_" + owner
        tok_target = "tok_" + target

        status, body = self._req(
            "/api/community/moderation/action", "POST", tok_owner,
            {"community_id": "Alpha Private P1", "target_type": "user", "target_id": target, "action": "suspend"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            self._all("SELECT community_id FROM community_suspensions WHERE user_id = ?", (target,)),
            [("comm_p1_priv",)],
        )
        self.assertEqual(
            self._all("SELECT status FROM community_members WHERE community_id = 'comm_p1_priv' AND user_id = ?", (target,)),
            [("suspended",)],
        )
        conn = server.get_db()
        cur = conn.cursor()
        self.assertIsNone(server.get_user_community_role("comm_p1_priv", target, cur))
        self.assertIsNone(server.get_user_community_role("Alpha Private P1", target, cur))
        self.assertTrue(server.is_user_community_suspended(cur, "comm_p1_priv", target))
        conn.close()

        status, body = self._req("/api/community/detail?id=comm_p1_priv", token=tok_target)
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "COMMUNITY_RESTRICTED")

        status, body = self._req("/api/community/room/messages?community_id=comm_p1_priv", token=tok_target)
        self.assertEqual(status, 403, body)
        status, body = self._req(
            "/api/community/room/messages", "POST", tok_target,
            {"community_id": "comm_p1_priv", "content": "blocked room write"},
        )
        self.assertEqual(status, 403, body)

        status, body = self._req("/api/invite/accept", "POST", tok_target, {"invite_code": "P1PRIVINV"})
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "COMMUNITY_SUSPENDED")

        status, body = self._req("/api/community/join-request", "POST", tok_target, {"community_id": "comm_p1_priv"})
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "COMMUNITY_SUSPENDED")

        status, body = self._req(
            "/api/moments/capture", "POST", tok_target,
            {"community_id": "comm_p1_priv", "caption": "blocked capture"},
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "COMMUNITY_SUSPENDED")

        # Canonical ID input path writes the same canonical identifier.
        target2 = self._user("p1_priv_target2")
        self._member("comm_p1_priv", target2, "member")
        status, body = self._req(
            "/api/community/moderation/action", "POST", tok_owner,
            {"community_id": "comm_p1_priv", "target_type": "user", "target_id": target2, "action": "suspend"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            self._all("SELECT community_id FROM community_suspensions WHERE user_id = ?", (target2,)),
            [("comm_p1_priv",)],
        )
        self.assertEqual(
            self._all("SELECT status FROM community_members WHERE community_id = 'comm_p1_priv' AND user_id = ?", (target2,)),
            [("suspended",)],
        )
        status, body = self._req("/api/community/detail?id=comm_p1_priv", token="tok_" + target2)
        self.assertEqual(status, 403, body)

    def test_05_legacy_name_keyed_suspension_blocks_access_and_restore_cleans_it(self):
        owner = self._user("p1_legacy_owner")
        member = self._user("p1_legacy_member")
        self._community("comm_p1_legacy", "Alpha Legacy P1", owner, visibility="private")
        self._member("comm_p1_legacy", owner, "owner")
        self._member("comm_p1_legacy", member, "member")
        self._invite("comm_p1_legacy", owner, "P1LEGACYINV", invite_id="inv_p1_legacy")
        self._exec(
            "INSERT INTO community_suspensions (id, community_id, user_id, reason) VALUES ('susp_p1_legacy_only', 'Alpha Legacy P1', ?, 'legacy')",
            (member,),
        )
        tok_owner = "tok_" + owner
        tok_member = "tok_" + member

        conn = server.get_db()
        cur = conn.cursor()
        self.assertIsNone(server.get_user_community_role("comm_p1_legacy", member, cur))
        self.assertIsNone(server.get_user_community_role("Alpha Legacy P1", member, cur))
        self.assertTrue(server.is_user_community_suspended(cur, "comm_p1_legacy", member))
        conn.close()

        status, body = self._req("/api/community/detail?id=comm_p1_legacy", token=tok_member)
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "COMMUNITY_RESTRICTED")
        status, body = self._req("/api/community/room/messages?community_id=comm_p1_legacy", token=tok_member)
        self.assertEqual(status, 403, body)
        status, body = self._req("/api/invite/accept", "POST", tok_member, {"invite_code": "P1LEGACYINV"})
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "COMMUNITY_SUSPENDED")
        status, body = self._req("/api/community/join-request", "POST", tok_member, {"community_id": "comm_p1_legacy"})
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "COMMUNITY_SUSPENDED")

        status, body = self._req(
            "/api/community/members/restore", "POST", tok_owner,
            {"community_id": "Alpha Legacy P1", "target_user_id": member},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(self._all("SELECT id FROM community_suspensions WHERE user_id = ?", (member,)), [])
        self.assertEqual(
            self._all("SELECT status FROM community_members WHERE community_id = 'comm_p1_legacy' AND user_id = ?", (member,)),
            [("active",)],
        )
        conn = server.get_db()
        cur = conn.cursor()
        self.assertEqual(server.get_user_community_role("comm_p1_legacy", member, cur), "member")
        self.assertFalse(server.is_user_community_suspended(cur, "comm_p1_legacy", member))
        conn.close()


    def test_17_canonical_id_name_collision_does_not_grant_role_or_discover_membership(self):
        owner_a = self._user("p33_id_owner_a")
        owner_b = self._user("p33_id_owner_b")
        target = self._user("p33_id_target")
        self._community("comm_p33_id_a", "Alpha Collision P33", owner_a, visibility="private")
        self._community("comm_p33_id_b", "comm_p33_id_a", owner_b, visibility="private")
        self._member("comm_p33_id_a", owner_a, "owner")
        self._member("comm_p33_id_b", owner_b, "owner")
        self._member("comm_p33_id_a", target, "owner")

        conn = server.get_db()
        cur = conn.cursor()
        self.assertEqual(server.get_user_community_role("comm_p33_id_a", target, cur), "owner")
        self.assertIsNone(server.get_user_community_role("comm_p33_id_b", target, cur))
        roles = server._batch_search_community_roles(
            cur,
            [
                {"id": "comm_p33_id_a", "name": "Alpha Collision P33", "creator_id": owner_a},
                {"id": "comm_p33_id_b", "name": "comm_p33_id_a", "creator_id": owner_b},
            ],
            target,
        )
        conn.close()
        self.assertEqual(roles.get("comm_p33_id_a"), "owner")
        self.assertIsNone(roles.get("comm_p33_id_b"))
        conn = server.get_db()
        cur = conn.cursor()
        cap_cid, cap_err = server._resolve_moment_capture_community(
            cur, "comm_p33_id_b", {"id": target, "role": "student"}, False
        )
        conn.close()
        self.assertIsNone(cap_cid)
        self.assertEqual(cap_err[0], 403)
        self.assertEqual(cap_err[1].get("code"), "COMMUNITY_MEMBERSHIP_REQUIRED")

        status, body = self._req("/api/community/detail?id=comm_p33_id_b", token="tok_" + target)
        self.assertEqual(status, 403, body)
        status, body = self._req("/api/community/room/messages?community_id=comm_p33_id_b", token="tok_" + target)
        self.assertEqual(status, 403, body)

        status, body = self._req("/api/community/discover?limit=50", token="tok_" + target)
        self.assertEqual(status, 200, body)
        all_ids = {c["id"] for c in body.get("all", [])}
        joined_ids = {c["id"] for c in body.get("joined_communities", [])}
        self.assertIn("comm_p33_id_a", all_ids)
        self.assertIn("comm_p33_id_a", joined_ids)
        self.assertNotIn("comm_p33_id_b", all_ids)
        self.assertNotIn("comm_p33_id_b", joined_ids)

    def test_18_case_and_whitespace_collision_does_not_grant_role(self):
        owner_a = self._user("p33_case_owner_a")
        owner_b = self._user("p33_case_owner_b")
        target = self._user("p33_case_target")
        self._community("comm_p33_case_a", "Alpha Case P33", owner_a, visibility="private")
        self._community("comm_p33_case_b", "  COMM_P33_CASE_A  ", owner_b, visibility="private")
        self._member("comm_p33_case_a", owner_a, "owner")
        self._member("comm_p33_case_b", owner_b, "owner")
        self._member("comm_p33_case_a", target, "owner")

        conn = server.get_db()
        cur = conn.cursor()
        self.assertIsNone(server.get_user_community_role("comm_p33_case_b", target, cur))
        roles = server._batch_search_community_roles(
            cur,
            [
                {"id": "comm_p33_case_a", "name": "Alpha Case P33"},
                {"id": "comm_p33_case_b", "name": "  COMM_P33_CASE_A  "},
            ],
            target,
        )
        conn.close()
        self.assertEqual(roles.get("comm_p33_case_a"), "owner")
        self.assertIsNone(roles.get("comm_p33_case_b"))

        status, body = self._req("/api/community/detail?id=comm_p33_case_b", token="tok_" + target)
        self.assertEqual(status, 403, body)
        status, body = self._req("/api/community/room/messages?community_id=comm_p33_case_b", token="tok_" + target)
        self.assertEqual(status, 403, body)

    def test_19_safe_legacy_membership_works_and_inactive_canonical_blocks_fallback(self):
        owner = self._user("p33_safe_owner")
        target = self._user("p33_safe_target")
        blocked = self._user("p33_safe_blocked")
        self._community("comm_p33_safe", "Legacy Safe P33", owner, visibility="private")
        self._member("comm_p33_safe", owner, "owner")
        self._member("  legacy safe p33  ", target, "moderator")
        self._member("comm_p33_safe", blocked, "owner", status="pending")
        self._member("Legacy Safe P33", blocked, "owner", status="active")

        conn = server.get_db()
        cur = conn.cursor()
        before = [tuple(r) for r in cur.execute(
            "SELECT community_id, user_id, role, status FROM community_members WHERE user_id IN (?, ?) ORDER BY community_id, user_id",
            (target, blocked),
        ).fetchall()]
        self.assertEqual(server.get_user_community_role("comm_p33_safe", target, cur), "moderator")
        self.assertIsNone(server.get_user_community_role("comm_p33_safe", blocked, cur))
        roles = server._batch_search_community_roles(
            cur,
            [
                {"id": "comm_p33_safe", "name": "Legacy Safe P33", "creator_id": owner},
            ],
            target,
        )
        self.assertEqual(roles.get("comm_p33_safe"), "moderator")
        blocked_roles = server._batch_search_community_roles(
            cur,
            [
                {"id": "comm_p33_safe", "name": "Legacy Safe P33", "creator_id": owner},
            ],
            blocked,
        )
        self.assertIsNone(blocked_roles.get("comm_p33_safe"))
        after = [tuple(r) for r in cur.execute(
            "SELECT community_id, user_id, role, status FROM community_members WHERE user_id IN (?, ?) ORDER BY community_id, user_id",
            (target, blocked),
        ).fetchall()]
        self.assertIsNone(server.get_user_community_role("unknown_malformed_id", target, cur))
        self.assertIsNone(server.resolve_community_canonical(cur, ""))
        conn.close()
        self.assertEqual(before, after)

        status, body = self._req("/api/community/detail?id=comm_p33_safe", token="tok_" + target)
        self.assertEqual(status, 200, body)
        status, body = self._req("/api/community/detail?id=comm_p33_safe", token="tok_" + blocked)
        self.assertEqual(status, 403, body)

    def test_20_ambiguous_normalized_names_fail_closed(self):
        owner1 = self._user("p33_dup20_owner1")
        owner2 = self._user("p33_dup20_owner2")
        target = self._user("p33_dup20_target")
        self._community("comm_p33_dup20_a", "Dup Name P33", owner1, visibility="private")
        self._community("comm_p33_dup20_b", "  DUP NAME P33 ", owner2, visibility="private")
        self._member("comm_p33_dup20_a", owner1, "owner")
        self._member("comm_p33_dup20_b", owner2, "owner")
        self._member("dup name p33", target, "owner")

        conn = server.get_db()
        cur = conn.cursor()
        self.assertIsNone(server.resolve_community_canonical(cur, "Dup Name P33"))
        self.assertIsNone(server.get_user_community_role("comm_p33_dup20_a", target, cur))
        self.assertIsNone(server.get_user_community_role("comm_p33_dup20_b", target, cur))
        self.assertIsNone(server.get_user_community_role("Dup Name P33", target, cur))
        roles = server._batch_search_community_roles(
            cur,
            [
                {"id": "comm_p33_dup20_a", "name": "Dup Name P33"},
                {"id": "comm_p33_dup20_b", "name": "  DUP NAME P33 "},
            ],
            target,
        )
        conn.close()
        self.assertIsNone(roles.get("comm_p33_dup20_a"))
        self.assertIsNone(roles.get("comm_p33_dup20_b"))

        for cid in ("comm_p33_dup20_a", "comm_p33_dup20_b"):
            status, body = self._req(f"/api/community/detail?id={cid}", token="tok_" + target)
            self.assertEqual(status, 403, body)

    def test_21_duplicate_normalized_names_do_not_grant_roles(self):
        owner_a = self._user("p33_dup_owner_a")
        owner_b = self._user("p33_dup_owner_b")
        target = self._user("p33_dup_target")
        self._community("comm_dup_role_a", "Dup Role", owner_a, visibility="private")
        self._community("comm_dup_role_b", "DUP ROLE ", owner_b, visibility="private")
        self._member("comm_dup_role_a", owner_a, "owner")
        self._member("comm_dup_role_b", owner_b, "owner")
        self._member("Dup Role", target, "owner")

        conn = server.get_db()
        cur = conn.cursor()
        self.assertEqual(server.get_user_community_role("comm_dup_role_a", owner_a, cur), "owner")
        self.assertEqual(server.get_user_community_role("comm_dup_role_b", owner_b, cur), "owner")
        self.assertIsNone(server.get_user_community_role("comm_dup_role_a", target, cur))
        self.assertIsNone(server.get_user_community_role("comm_dup_role_b", target, cur))
        roles = server._batch_search_community_roles(
            cur,
            [
                {"id": "comm_dup_role_a", "name": "Dup Role", "creator_id": owner_a},
                {"id": "comm_dup_role_b", "name": "DUP ROLE ", "creator_id": owner_b},
            ],
            target,
        )
        conn.close()
        self.assertIsNone(roles.get("comm_dup_role_a"))
        self.assertIsNone(roles.get("comm_dup_role_b"))

        status, body = self._req("/api/community/detail?id=comm_dup_role_a", token="tok_" + target)
        self.assertEqual(status, 403, body)
        status, body = self._req("/api/community/detail?id=comm_dup_role_b", token="tok_" + target)
        self.assertEqual(status, 403, body)

    def test_22_suspension_on_a_does_not_leak_role_or_suspension_to_b(self):
        owner_a = self._user("p33_susp_owner_a")
        owner_b = self._user("p33_susp_owner_b")
        target = self._user("p33_susp_target")
        target2 = self._user("p33_susp_target2")
        self._community("comm_p33_susp_a", "Alpha Susp P33", owner_a, visibility="private")
        self._community("comm_p33_susp_b", "comm_p33_susp_a", owner_b, visibility="private")
        self._member("comm_p33_susp_a", owner_a, "owner")
        self._member("comm_p33_susp_b", owner_b, "owner")
        self._member("comm_p33_susp_a", target, "member")
        self._member("comm_p33_susp_b", target, "member")
        self._member("comm_p33_susp_a", target2, "member")
        self._member("comm_p33_susp_b", target2, "member")

        status, body = self._req(
            "/api/community/moderation/action", "POST", "tok_" + owner_a,
            {"community_id": "Alpha Susp P33", "target_type": "user", "target_id": target, "action": "suspend"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            self._all("SELECT community_id FROM community_suspensions WHERE user_id = ?", (target,)),
            [("comm_p33_susp_a",)],
        )
        conn = server.get_db()
        cur = conn.cursor()
        self.assertIsNone(server.get_user_community_role("comm_p33_susp_a", target, cur))
        self.assertEqual(server.get_user_community_role("comm_p33_susp_b", target, cur), "member")
        self.assertFalse(server.is_user_community_suspended(cur, "comm_p33_susp_b", target))
        conn.close()

        status, body = self._req("/api/community/detail?id=comm_p33_susp_b", token="tok_" + target)
        self.assertEqual(status, 200, body)
        status, body = self._req("/api/community/detail?id=comm_p33_susp_a", token="tok_" + target)
        self.assertEqual(status, 403, body)

        # Restoring membership in B must not remove A's canonical suspension.
        self._exec(
            "INSERT INTO moderation_audit_log (id, community_id, moderator_id, target_type, target_id, action, details) "
            "VALUES ('aud_p33_restore_b', 'comm_p33_susp_b', ?, 'user', ?, 'remove_member', 'test')",
            (owner_b, target),
        )
        status, body = self._req(
            "/api/community/members/restore", "POST", "tok_" + owner_b,
            {"community_id": "comm_p33_susp_b", "target_user_id": target},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            self._all("SELECT community_id FROM community_suspensions WHERE user_id = ?", (target,)),
            [("comm_p33_susp_a",)],
        )

        # A legacy suspension keyed by A's canonical ID does not suspend B,
        # whose name collides with that ID.
        self._exec(
            "INSERT INTO community_suspensions (id, community_id, user_id, reason) VALUES ('susp_p33_legacy_a', 'comm_p33_susp_a', ?, 'legacy')",
            (target2,),
        )
        conn = server.get_db()
        cur = conn.cursor()
        self.assertTrue(server.is_user_community_suspended(cur, "comm_p33_susp_a", target2))
        self.assertFalse(server.is_user_community_suspended(cur, "comm_p33_susp_b", target2))
        self.assertIsNone(server.get_user_community_role("comm_p33_susp_a", target2, cur))
        self.assertEqual(server.get_user_community_role("comm_p33_susp_b", target2, cur), "member")
        conn.close()


if __name__ == "__main__":
    unittest.main()
