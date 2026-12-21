#!/usr/bin/env python3
"""Stage 2-4 regression tests: invite eligibility, lookup collisions, join, owner deletion."""

import json
import os
import secrets
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server
from server import KandidHandler

DB_DSN = os.environ.get("KANDID_AUDIT_PG_DSN", "")


class TestInviteMembershipHardening(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="kindid_invite_hard_")
        self._orig_db = server.DB_FILE
        self._orig_static = server.STATIC_DIR
        self._orig_url = server.DATABASE_URL
        self._orig_env = server.ENVIRONMENT
        server.DATABASE_URL = DB_DSN
        server.DB_FILE = os.path.join(self._tmpdir, "invite_hard.db")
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
            "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, email_verified, is_onboarded, account_status) "
            "VALUES (?, ?, ?, ?, 'h', 's', ?, ?, 1, 1, ?)",
            (uid, uid + "@example.test", handle, handle.title(), "Campus Hard", role, account_status),
        )
        token = "tok_" + uid
        self._exec(
            "INSERT INTO sessions (id, token, user_id, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
            ("sess_" + uid, token, uid, "2099-01-01T00:00:00Z", self._now),
        )
        return uid

    def _community(self, name, owner, visibility="public"):
        cid = self._cid(name)
        self._exec(
            "INSERT INTO communities (id, name, type, city, description, creator_id, creator_handle, visibility, status, moderation_status, members_count) "
            "VALUES (?, ?, 'Campus', 'Probe City', 'probe community', ?, ?, ?, 'active', 'active', 1)",
            (cid, name, owner, owner, visibility),
        )
        return cid

    def _member(self, cid, uid, role="member", status="active"):
        self._exec(
            "INSERT OR REPLACE INTO community_members (community_id, user_id, role, status) VALUES (?, ?, ?, ?)",
            (cid, uid, role, status),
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

    def _invite(self, cid, inviter):
        return self._exec(
            "INSERT INTO community_invites (id, invite_code, community_id, inviter_user_id, invite_type, status, max_uses, accepted_count, expires_at, created_at) "
            "VALUES (?, ?, ?, ?, 'community', 'active', 5, 0, ?, ?)",
            ("inv_" + secrets.token_hex(6), "INV" + secrets.token_hex(4).upper(), cid, inviter, self._exp, self._now),
        )

    def test_01_private_invite_rejected_after_inviter_demoted_or_removed(self):
        owner = self._user("owner")
        admin = self._user("admin")
        cand = self._user("cand")
        cand2 = self._user("cand2")
        cid = self._community("Private Hard", owner, visibility="private")
        self._member(cid, owner, "owner")
        self._member(cid, admin, "admin")

        status, body = self._req(
            "/api/invite/create", "POST", "tok_" + admin, {"community_id": cid}
        )
        self.assertEqual(status, 201, body)
        code1 = body["invite_code"]
        self._exec(
            "UPDATE community_members SET role = 'member' WHERE community_id = ? AND user_id = ?",
            (cid, admin),
        )
        status, body = self._req(
            "/api/invite/accept", "POST", "tok_" + cand, {"invite_code": code1}
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "INVITE_INVITER_INELIGIBLE")
        self.assertEqual(
            self._all("SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ?", (cid, cand)),
            [],
        )
        self.assertEqual(
            self._all("SELECT accepted_count FROM community_invites WHERE invite_code = ?", (code1,)),
            [(0,)],
        )
        status, prev = self._req(f"/api/invite/preview?code={code1}")
        self.assertEqual(status, 200, prev)
        self.assertFalse(prev.get("is_valid"))
        self.assertEqual(prev.get("code"), "INVITE_INVITER_INELIGIBLE")

        # Admin creates another private invite, then the admin row is removed.
        self._exec(
            "UPDATE community_members SET role = 'admin' WHERE community_id = ? AND user_id = ?",
            (cid, admin),
        )
        status, body = self._req(
            "/api/invite/create", "POST", "tok_" + admin, {"community_id": cid}
        )
        self.assertEqual(status, 201, body)
        code2 = body["invite_code"]
        self._exec(
            "DELETE FROM community_members WHERE community_id = ? AND user_id = ?",
            (cid, admin),
        )
        status, body = self._req(
            "/api/invite/accept", "POST", "tok_" + cand2, {"invite_code": code2}
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "INVITE_INVITER_INELIGIBLE")
        self.assertEqual(
            self._all("SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ?", (cid, cand2)),
            [],
        )

    def test_02_public_invite_rejected_after_inviter_removed_or_suspended(self):
        owner = self._user("owner")
        member = self._user("member")
        cand = self._user("cand")
        cand2 = self._user("cand2")
        cid = self._community("Public Hard", owner, visibility="public")
        self._member(cid, owner, "owner")
        self._member(cid, member, "member")

        status, body = self._req(
            "/api/invite/create", "POST", "tok_" + member, {"community_id": cid}
        )
        self.assertEqual(status, 201, body)
        code1 = body["invite_code"]
        self._exec(
            "DELETE FROM community_members WHERE community_id = ? AND user_id = ?",
            (cid, member),
        )
        status, body = self._req(
            "/api/invite/accept", "POST", "tok_" + cand, {"invite_code": code1}
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "INVITE_INVITER_INELIGIBLE")
        self.assertEqual(
            self._all("SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ?", (cid, cand)),
            [],
        )

        # Restore membership, create another invite, then suspend the inviter.
        self._member(cid, member, "member")
        status, body = self._req(
            "/api/invite/create", "POST", "tok_" + member, {"community_id": cid}
        )
        self.assertEqual(status, 201, body)
        code2 = body["invite_code"]
        self._exec(
            "UPDATE community_members SET status = 'suspended' WHERE community_id = ? AND user_id = ?",
            (cid, member),
        )
        self._exec(
            "INSERT INTO community_suspensions (id, community_id, user_id, reason) VALUES (?, ?, ?, 'probe')",
            ("susp_" + secrets.token_hex(4), cid, member),
        )
        status, body = self._req(
            "/api/invite/accept", "POST", "tok_" + cand2, {"invite_code": code2}
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "INVITE_INVITER_INELIGIBLE")
        self.assertEqual(
            self._all("SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ?", (cid, cand2)),
            [],
        )

    def test_03_deleted_inviter_and_revoked_or_exhausted_invites_cannot_be_used(self):
        owner = self._user("owner")
        member = self._user("member")
        cand = self._user("cand")
        cand2 = self._user("cand2")
        cid = self._community("Deleted Hard", owner, visibility="public")
        self._member(cid, owner, "owner")
        self._member(cid, member, "member")

        status, body = self._req(
            "/api/invite/create", "POST", "tok_" + member, {"community_id": cid}
        )
        self.assertEqual(status, 201, body)
        code_deleted = body["invite_code"]
        self._exec("DELETE FROM users WHERE id = ?", (member,))
        status, body = self._req(
            "/api/invite/accept", "POST", "tok_" + cand, {"invite_code": code_deleted}
        )
        self.assertIn(status, (403, 404), body)
        self.assertEqual(
            self._all("SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ?", (cid, cand)),
            [],
        )

        # Re-seed an active member to create revoked/exhausted invites.
        member2 = self._user("member2")
        self._member(cid, member2, "member")
        status, body = self._req(
            "/api/invite/create", "POST", "tok_" + member2, {"community_id": cid}
        )
        self.assertEqual(status, 201, body)
        revoke_code = body["invite_code"]
        status, body = self._req(
            "/api/community/invites/revoke", "POST", "tok_" + owner,
            {"community_id": cid, "invite_code": revoke_code},
        )
        self.assertEqual(status, 200, body)
        status, body = self._req(
            "/api/invite/accept", "POST", "tok_" + cand, {"invite_code": revoke_code}
        )
        self.assertEqual(status, 400, body)
        self.assertEqual(body.get("code"), "INVITE_INACTIVE")

        status, body = self._req(
            "/api/invite/create", "POST", "tok_" + member2,
            {"community_id": cid, "max_uses": 1},
        )
        self.assertEqual(status, 201, body)
        one_code = body["invite_code"]
        status, body = self._req(
            "/api/invite/accept", "POST", "tok_" + cand, {"invite_code": one_code}
        )
        self.assertEqual(status, 200, body)
        status, body = self._req(
            "/api/invite/accept", "POST", "tok_" + cand2, {"invite_code": one_code}
        )
        self.assertEqual(status, 400, body)
        self.assertEqual(body.get("code"), "INVITE_MAX_USES")
        self.assertEqual(
            self._all("SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ?", (cid, cand2)),
            [],
        )
        self.assertTrue(
            self._all("SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ?", (cid, cand))
        )

    def test_04_concurrent_same_user_invite_accept_is_idempotent(self):
        owner = self._user("owner")
        member = self._user("member")
        cand = self._user("cand")
        cid = self._community("Concurrent Invite", owner, visibility="public")
        self._member(cid, owner, "owner")
        self._member(cid, member, "member")
        status, body = self._req(
            "/api/invite/create", "POST", "tok_" + member,
            {"community_id": cid, "max_uses": 5},
        )
        self.assertEqual(status, 201, body)
        code = body["invite_code"]
        barrier = threading.Barrier(2)
        results = []

        def worker():
            barrier.wait()
            results.append(self._req(
                "/api/invite/accept", "POST", "tok_" + cand, {"invite_code": code}
            ))

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        self.assertEqual(len(results), 2, results)
        self.assertEqual([status for status, _ in results], [200, 200], results)
        self.assertEqual(
            self._all(
                "SELECT COUNT(*) FROM community_members WHERE community_id = ? AND user_id = ?",
                (cid, cand),
            ),
            [(1,)],
        )
        self.assertEqual(
            self._all("SELECT accepted_count FROM community_invites WHERE invite_code = ?", (code,)),
            [(1,)],
        )

    def test_05_invite_create_requires_active_inviter_and_canonical_identity(self):
        owner_a = self._user("owner_a")
        owner_b = self._user("owner_b")
        member_a = self._user("member_a")
        outsider = self._user("outsider")
        cid_a = self._community("Alpha Coll " + self.tag, owner_a, visibility="public")
        cid_b = self._community(cid_a, owner_b, visibility="public")
        # Normalized duplicate community names must be ambiguous for invite creation.
        dup1 = self._community("Dup Invite " + self.tag, owner_a, visibility="public")
        dup2 = self._community("  dup invite " + self.tag + "  ", owner_b, visibility="public")
        self._member(cid_a, owner_a, "owner")
        self._member(cid_a, member_a, "member")
        self._member(cid_b, owner_b, "owner")
        self._member(dup1, owner_a, "owner")
        self._member(dup2, owner_b, "owner")

        status, body = self._req(
            "/api/invite/create", "POST", "tok_" + outsider, {"community_id": cid_a}
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "FORBIDDEN")

        status, body = self._req(
            "/api/invite/create", "POST", "tok_" + member_a,
            {"community_id": "  " + cid_a.upper() + "  "},
        )
        self.assertEqual(status, 201, body)
        self.assertEqual(body.get("invite", {}).get("community_id"), cid_a)

        # Canonical ID wins even when another community uses it as its name.
        status, body = self._req(
            "/api/invite/create", "POST", "tok_" + member_a, {"community_id": cid_a}
        )
        self.assertEqual(status, 201, body)
        self.assertEqual(body.get("invite", {}).get("community_id"), cid_a)

        status, body = self._req(
            "/api/invite/create", "POST", "tok_" + owner_b, {"community_id": cid_a}
        )
        self.assertEqual(status, 403, body)

        status, body = self._req(
            "/api/invite/create", "POST", "tok_" + owner_a,
            {"community_id": "Dup Invite " + self.tag},
        )
        self.assertEqual(status, 404, body)

    def test_06_all_invite_consumption_paths_revalidate_inviter(self):
        owner = self._user("owner")
        admin = self._user("admin")
        cand = self._user("cand")
        cand2 = self._user("cand2")
        cid = self._community("Paths Hard", owner, visibility="private")
        self._member(cid, owner, "owner")
        self._member(cid, admin, "admin")

        # /api/community/join path
        status, body = self._req(
            "/api/invite/create", "POST", "tok_" + admin, {"community_id": cid}
        )
        self.assertEqual(status, 201, body)
        join_code = body["invite_code"]
        self._exec(
            "UPDATE community_members SET role = 'member' WHERE community_id = ? AND user_id = ?",
            (cid, admin),
        )
        status, body = self._req(
            "/api/community/join", "POST", "tok_" + cand,
            {"community_id": cid, "invite_code": join_code},
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "INVITE_INVITER_INELIGIBLE")
        self.assertEqual(
            self._all("SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ?", (cid, cand)),
            [],
        )

        # /api/community/join-request and review paths
        self._exec(
            "UPDATE community_members SET role = 'admin' WHERE community_id = ? AND user_id = ?",
            (cid, admin),
        )
        status, body = self._req(
            "/api/invite/create", "POST", "tok_" + admin, {"community_id": cid}
        )
        self.assertEqual(status, 201, body)
        req_code = body["invite_code"]
        self._exec(
            "UPDATE community_members SET role = 'member' WHERE community_id = ? AND user_id = ?",
            (cid, admin),
        )
        status, body = self._req(
            "/api/community/join-request", "POST", "tok_" + cand2,
            {"community_id": cid, "invite_code": req_code},
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "INVITE_INVITER_INELIGIBLE")
        self.assertEqual(
            self._all(
                "SELECT 1 FROM community_join_requests WHERE community_id = ? AND user_id = ?",
                (cid, cand2),
            ),
            [],
        )

        # Create a fresh valid invite after restoring, then demote before approval.
        self._exec(
            "UPDATE community_members SET role = 'admin' WHERE community_id = ? AND user_id = ?",
            (cid, admin),
        )
        status, body = self._req(
            "/api/invite/create", "POST", "tok_" + admin, {"community_id": cid}
        )
        self.assertEqual(status, 201, body)
        req_code = body["invite_code"]
        status, body = self._req(
            "/api/community/join-request", "POST", "tok_" + cand2,
            {"community_id": cid, "invite_code": req_code},
        )
        self.assertEqual(status, 201, body)
        self._exec(
            "UPDATE community_members SET role = 'member' WHERE community_id = ? AND user_id = ?",
            (cid, admin),
        )
        req_rows = self._all(
            "SELECT id FROM community_join_requests WHERE community_id = ? AND user_id = ?",
            (cid, cand2),
        )
        self.assertEqual(len(req_rows), 1)
        req_id = req_rows[0][0]
        status, body = self._req(
            "/api/community/join-requests/review", "POST", "tok_" + owner,
            {"community_id": cid, "request_id": req_id, "action": "approve"},
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "INVITE_INVITER_INELIGIBLE")
        self.assertEqual(
            self._all("SELECT status FROM community_join_requests WHERE id = ?", (req_id,)),
            [("pending",)],
        )
        self.assertEqual(
            self._all("SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ?", (cid, cand2)),
            [],
        )
        self.assertEqual(
            self._all("SELECT accepted_count FROM community_invites WHERE invite_code = ?", (req_code,)),
            [(0,)],
        )

        # The invitation was permanently revoked by the failed approval attempt.
        self.assertEqual(
            self._all("SELECT status FROM community_invites WHERE invite_code = ?", (req_code,)),
            [("revoked",)],
        )

        # Restoring the inviter's role must not reactivate the revoked invite.
        self._exec(
            "UPDATE community_members SET role = 'admin' WHERE community_id = ? AND user_id = ?",
            (cid, admin),
        )
        status, body = self._req(
            "/api/community/join-requests/review", "POST", "tok_" + owner,
            {"community_id": cid, "request_id": req_id, "action": "approve"},
        )
        self.assertEqual(status, 400, body)
        self.assertEqual(body.get("code"), "INVITE_REVOKED")
        self.assertEqual(
            self._all("SELECT status FROM community_join_requests WHERE id = ?", (req_id,)),
            [("pending",)],
        )
        self.assertEqual(
            self._all("SELECT 1 FROM community_members WHERE community_id = ? AND user_id = ?", (cid, cand2)),
            [],
        )
        self.assertEqual(
            self._all("SELECT accepted_count FROM community_invites WHERE invite_code = ?", (req_code,)),
            [(0,)],
        )

    def test_07_member_management_rejects_ambiguous_names_and_handles_case_whitespace(self):
        owner_a = self._user("owner_a")
        owner_b = self._user("owner_b")
        target = self._user("target")
        amb_a = self._community("Ambiguous Hard " + self.tag, owner_a, visibility="public")
        amb_b = self._community("  ambiguous hard " + self.tag + "  ", owner_b, visibility="public")
        # Give both communities normalized-identical names to force real ambiguity.
        same_name = "Same Name Hard " + self.tag
        self._exec(
            "UPDATE communities SET name = ? WHERE id = ?", (same_name, amb_a)
        )
        self._exec(
            "UPDATE communities SET name = ? WHERE id = ?",
            ("  same name hard " + self.tag + "  ", amb_b),
        )
        self._member(amb_a, owner_a, "owner")
        self._member(amb_b, owner_b, "owner")
        self._member(amb_a, target, "member")
        self._member(amb_b, target, "member")

        # Renaming to a normalized duplicate must be rejected even with whitespace/case variants.
        status, body = self._req(
            "/api/community/settings", "POST", "tok_" + owner_a,
            {"community_id": amb_a, "name": same_name},
        )
        self.assertEqual(status, 400, body)
        self.assertEqual(body.get("code"), "NAME_EXISTS")

        encoded = quote(same_name)
        status, body = self._req(
            f"/api/community/members?community_id={encoded}", "GET", "tok_" + owner_a
        )
        self.assertEqual(status, 404, body)
        status, body = self._req(
            "/api/community/members/role", "POST", "tok_" + owner_a,
            {"community_id": same_name, "target_user_id": target, "role": "moderator"},
        )
        self.assertEqual(status, 404, body)
        self.assertEqual(
            {row[0]: row[1] for row in self._all(
                "SELECT community_id, role FROM community_members WHERE community_id IN (?, ?) AND user_id = ?",
                (amb_a, amb_b, target),
            )},
            {amb_a: "member", amb_b: "member"},
        )

        padded = "  " + amb_a.upper() + "  "
        status, body = self._req(
            f"/api/community/members?community_id={quote(padded)}", "GET", "tok_" + owner_a
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body.get("community_id"), amb_a)
        status, body = self._req(
            "/api/community/members/role", "POST", "tok_" + owner_a,
            {"community_id": padded, "target_user_id": target, "role": "moderator"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body.get("community_id"), amb_a)
        self.assertEqual(
            {row[0]: row[1] for row in self._all(
                "SELECT community_id, role FROM community_members WHERE community_id IN (?, ?) AND user_id = ?",
                (amb_a, amb_b, target),
            )},
            {amb_a: "moderator", amb_b: "member"},
        )
        status, body = self._req(
            f"/api/community/context?community_id={quote(same_name)}", "GET", "tok_" + owner_a
        )
        self.assertEqual(status, 404, body)

    def test_08_join_repeated_post_toggles_and_preserves_single_row(self):
        owner = self._user("owner")
        cand = self._user("cand")
        cid = self._community("Toggle Hard", owner, visibility="public")
        self._member(cid, owner, "owner")
        expected = [(True, 1, 2), (False, 0, 1), (True, 1, 2)]
        for joined, row_count, members_count in expected:
            status, body = self._req(
                "/api/community/join", "POST", "tok_" + cand, {"community_id": cid}
            )
            self.assertEqual(status, 200, body)
            self.assertEqual(bool(body.get("is_joined")), joined)
            self.assertEqual(
                self._all(
                    "SELECT COUNT(*) FROM community_members WHERE community_id = ? AND user_id = ?",
                    (cid, cand),
                ),
                [(row_count,)],
            )
            self.assertEqual(
                self._all("SELECT members_count FROM communities WHERE id = ?", (cid,)),
                [(members_count,)],
            )

    def test_09_concurrent_join_same_user_has_no_duplicate_membership(self):
        owner = self._user("owner")
        cand = self._user("cand")
        cid = self._community("Concurrent Join", owner, visibility="public")
        self._member(cid, owner, "owner")
        barrier = threading.Barrier(2)
        results = []

        def worker():
            barrier.wait()
            results.append(self._req(
                "/api/community/join", "POST", "tok_" + cand, {"community_id": cid}
            ))

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        self.assertEqual(len(results), 2, results)
        self.assertEqual([status for status, _ in results], [200, 200], results)
        rows = self._all(
            "SELECT COUNT(*) FROM community_members WHERE community_id = ? AND user_id = ?",
            (cid, cand),
        )
        self.assertIn(rows, ([(0,)], [(1,)]), rows)
        members_count = self._all(
            "SELECT members_count FROM communities WHERE id = ?", (cid,)
        )[0][0]
        self.assertIn(members_count, (1, 2), (rows, members_count))

    def _post(self, pid, uid, cid_or_name):
        self._exec(
            "INSERT INTO posts (id, user_id, author_handle, author_name, main_img, pip_img, caption, campus, circle, is_private, moderation_status, created_at, primary_community_id, context_community_id) "
            "VALUES (?, ?, ?, ?, '/uploads/m.png', '/uploads/p.png', 'probe', 'Probe City', 'community', 0, 'active', ?, ?, ?)",
            (pid, uid, uid.lower(), uid.title(), self._now, cid_or_name, cid_or_name),
        )

    def test_11_moment_and_reaction_legacy_name_resolution_is_collision_safe(self):
        owner = self._user("owner")
        viewer = self._user("viewer")
        safe_name = "Legacy Safe " + self.tag
        safe_cid = self._community(safe_name, owner, visibility="public")
        self._member(safe_cid, owner, "owner")
        post_safe = "post_safe_" + self.tag
        self._post(post_safe, owner, safe_name)

        status, body = self._req(f"/api/moment/{post_safe}", "GET", "tok_" + viewer)
        self.assertEqual(status, 200, body)
        status, body = self._req(
            "/api/react", "POST", "tok_" + viewer,
            {"postId": post_safe, "emoji": "\U0001F525"},
        )
        self.assertEqual(status, 200, body)

        # Two communities with normalized-identical names make the legacy name ambiguous.
        amb_name = "Dup Moment " + self.tag
        amb_a = self._community(amb_name, owner, visibility="public")
        amb_b = self._community("  dup moment " + self.tag + "  ", owner, visibility="public")
        self._member(amb_a, owner, "owner")
        self._member(amb_b, owner, "owner")
        post_amb = "post_amb_" + self.tag
        self._post(post_amb, owner, amb_name)
        status, body = self._req(f"/api/moment/{post_amb}", "GET", "tok_" + viewer)
        self.assertEqual(status, 404, body)
        status, body = self._req(
            "/api/react", "POST", "tok_" + viewer,
            {"postId": post_amb, "emoji": "\U0001F525"},
        )
        self.assertEqual(status, 404, body)

    def test_10_owner_deletion_preserves_community_without_owner(self):
        # Deleting an owner must preserve the community, its members, roles, and
        # status while clearing the ownership references.
        owner = self._user("owner")
        other = self._user("other")
        cid = self._community("Owner Delete", owner, visibility="public")
        self._exec("UPDATE communities SET moderation_status = 'active' WHERE id = ?", (cid,))
        self._member(cid, owner, "owner")
        self._member(cid, other, "moderator")
        self._exec("UPDATE communities SET members_count = 2 WHERE id = ?", (cid,))

        status, body = self._req(
            "/api/user/delete-account", "POST", "tok_" + owner,
            {"confirmation": "DELETE"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM users WHERE id = ?", (owner,)), [(0,)]
        )
        self.assertEqual(
            self._all(
                "SELECT creator_id, creator_handle, status, moderation_status, members_count "
                "FROM communities WHERE id = ?",
                (cid,),
            ),
            [(None, "", "active", "active", 1)],
        )
        self.assertEqual(
            self._all(
                "SELECT role, status FROM community_members WHERE community_id = ? AND user_id = ?",
                (cid, other),
            ),
            [("moderator", "active")],
        )
        self.assertEqual(
            self._all(
                "SELECT COUNT(*) FROM community_members WHERE community_id = ?",
                (cid,),
            ),
            [(1,)],
        )

        # A sole owner with no other members can also delete. The community
        # remains active with no owner and no member is promoted.
        sole_owner = self._user("sole_owner")
        sole_cid = self._community("Sole Owner Delete", sole_owner, visibility="public")
        self._member(sole_cid, sole_owner, "owner")
        status, body = self._req(
            "/api/user/delete-account", "POST", "tok_" + sole_owner,
            {"confirmation": "DELETE"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM users WHERE id = ?", (sole_owner,)), [(0,)]
        )
        self.assertEqual(
            self._all(
                "SELECT creator_id, creator_handle, status, members_count FROM communities WHERE id = ?",
                (sole_cid,),
            ),
            [(None, "", "active", 0)],
        )
        self.assertEqual(
            self._all(
                "SELECT COUNT(*) FROM community_members WHERE community_id = ?",
                (sole_cid,),
            ),
            [(0,)],
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
