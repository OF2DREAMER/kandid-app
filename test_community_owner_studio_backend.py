#!/usr/bin/env python3
"""
Backend regression tests for Kandid Community Owner & Creator Studio.

Covers:
1. New schema columns on communities (rules, room_enabled, room_quiet_mode, room_pinned_notice) & community_areas table
2. POST /api/community/create supporting Studio types, city/area, rules, room_enabled, visibility
3. POST /api/community/areas & merged GET /api/community/detail areas + owner-only pending_reports_count privacy gate
4. POST /api/community/settings for room_enabled, room_quiet_mode, room_pinned_notice, rules (including empty list clearing)
5. Quiet Mode (ROOM_QUIET_MODE) & Disabled Room (ROOM_DISABLED) write enforcement on Room messages & attachments
6. Flagged room note visibility isolation (moderator-only), enriched /api/community/moderation/reports preview, and IDOR-safe room_message removal + attachment cleanup
7. Removed member listing (include_removed=1) & POST /api/community/members/restore
8. POST /api/community/close exact community-name confirmation + legacy 'CLOSE'
"""

import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone

os.environ["DATABASE_URL"] = ""
os.environ["ENVIRONMENT"] = "development"
os.environ["CHAT_ATTACHMENTS_STORAGE"] = "local"

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server
from server import KandidHandler

TOKEN_OWNER = "tok_owner_studio_1"
TOKEN_MEMBER = "tok_member_studio_1"
TOKEN_NONCREATOR = "tok_noncreator_studio_1"
TOKEN_OTHER_OWNER = "tok_other_owner_studio_1"


class TestCommunityOwnerStudioBackend(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_owner_studio_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        cls._orig_static = server.STATIC_DIR
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "studio_test.db")
        server.STATIC_DIR = cls._tmpdir
        os.makedirs(os.path.join(cls._tmpdir, "data", "community_room_attachments"), exist_ok=True)
        server.init_db()

        conn = server.get_db()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, is_creator, email_verified, is_onboarded) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1)",
            ("u_st_owner", "st_owner@test.com", "st_owner", "Studio Owner", "h", "s", "Studio Campus", "student", 1),
        )
        cur.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, is_creator, email_verified, is_onboarded) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1)",
            ("u_st_member", "st_member@test.com", "st_member", "Studio Member", "h", "s", "Studio Campus", "student", 0),
        )
        cur.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, is_creator, email_verified, is_onboarded) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1)",
            ("u_st_noncreator", "st_nc@test.com", "st_noncreator", "Non Creator", "h", "s", "Other", "student", 0),
        )
        cur.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, campus, role, is_creator, email_verified, is_onboarded) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1)",
            ("u_st_other_owner", "st_other@test.com", "st_other_owner", "Other Owner", "h", "s", "Other Campus", "student", 1),
        )

        cur.execute("INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)", ("ss_1", "u_st_owner", TOKEN_OWNER, "2099-01-01T00:00:00Z"))
        cur.execute("INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)", ("ss_2", "u_st_member", TOKEN_MEMBER, "2099-01-01T00:00:00Z"))
        cur.execute("INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)", ("ss_3", "u_st_noncreator", TOKEN_NONCREATOR, "2099-01-01T00:00:00Z"))
        cur.execute("INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)", ("ss_4", "u_st_other_owner", TOKEN_OTHER_OWNER, "2099-01-01T00:00:00Z"))

        cur.execute(
            "INSERT INTO communities (id, name, type, description, city, creator_id, creator_handle, icon, visibility, members_count, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'active')",
            ("comm_st_other", "Rival Space", "Campus", "Separate space", "Mumbai", "u_st_other_owner", "st_other_owner", "🎓", "public"),
        )
        cur.execute(
            "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, ?, 'owner', 'active')",
            ("comm_st_other", "u_st_other_owner"),
        )
        conn.commit()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        server.DB_FILE = cls._orig_db
        server.DATABASE_URL = cls._orig_url
        server.STATIC_DIR = cls._orig_static
        shutil.rmtree(cls._tmpdir, ignore_errors=True)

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
        t.start()
        body_bytes = json.dumps(body).encode("utf-8") if body is not None else b""
        req = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
        if token:
            req += f"Authorization: Bearer {token}\r\n"
        if body_bytes:
            req += f"Content-Type: application/json\r\nContent-Length: {len(body_bytes)}\r\n"
        req += "\r\n"
        s2.settimeout(5.0)
        s2.sendall(req.encode("utf-8") + body_bytes)
        try:
            s2.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        chunks = []
        while True:
            chunk = s2.recv(8192)
            if not chunk:
                break
            chunks.append(chunk)
        s2.close()
        t.join(timeout=5.0)
        raw = b"".join(chunks).decode("utf-8")
        headers_part, _, body_part = raw.partition("\r\n\r\n")
        status_code = int(headers_part.splitlines()[0].split()[1])
        try:
            return status_code, json.loads(body_part)
        except Exception:
            return status_code, body_part

    def test_01_schema_and_create_studio_persistence(self):
        # Non-creator blocked cleanly
        code, data = self._req("/api/community/create", method="POST", token=TOKEN_NONCREATOR, body={
            "name": "Unauthorized Space",
            "type": "Creative Circle",
        })
        self.assertEqual(code, 403)
        self.assertEqual(data.get("code"), "CREATOR_REQUIRED")

        # Creator creates studio space with custom type, area, rules, room_enabled=True
        code, data = self._req("/api/community/create", method="POST", token=TOKEN_OWNER, body={
            "name": "Design Courtyard Circle",
            "type": "Creative Circle",
            "area": "Indiranagar, Bengaluru",
            "description": "Quiet architectural photo critiques.",
            "visibility": "public",
            "room_enabled": True,
            "rules": ["Share unhurried observations.", "Keep critiques constructive."],
        })
        self.assertEqual(code, 201)
        comm = data["community"]
        self.__class__.studio_comm_id = comm["id"]
        self.assertEqual(comm["type"], "Creative Circle")
        self.assertEqual(comm["city"], "Indiranagar, Bengaluru")
        self.assertEqual(comm["rules"], ["Share unhurried observations.", "Keep critiques constructive."])
        self.assertTrue(comm["room_enabled"])

        # Add regular member to this space
        code, join_res = self._req("/api/community/join", method="POST", token=TOKEN_MEMBER, body={"community_id": comm["id"]})
        self.assertEqual(code, 200)
        self.assertTrue(join_res.get("is_joined"))

        # Check Room GET reflects custom rules from guidelines
        code, room_data = self._req(f"/api/community/room/messages?community_id={comm['id']}", token=TOKEN_OWNER)
        self.assertEqual(code, 200)
        self.assertEqual(room_data["community"]["guidelines"], ["Share unhurried observations.", "Keep critiques constructive."])
        self.assertTrue(room_data["community"]["can_moderate"])

    def test_02_tagged_areas_persistence_and_permissions(self):
        cid = self.__class__.studio_comm_id
        # Member cannot tag area
        code, _ = self._req("/api/community/areas", method="POST", token=TOKEN_MEMBER, body={"community_id": cid, "name": "Roof Terrace"})
        self.assertEqual(code, 403)

        # Owner tags area cleanly & idempotently
        code, res = self._req("/api/community/areas", method="POST", token=TOKEN_OWNER, body={"community_id": cid, "name": "Central Library"})
        self.assertEqual(code, 200)
        self.assertTrue(any(a["name"] == "Central Library" for a in res["areas"]))

        code, _ = self._req("/api/community/areas", method="POST", token=TOKEN_OWNER, body={"community_id": cid, "name": "  central library "})
        self.assertEqual(code, 200)

        code, detail = self._req(f"/api/community/detail?id={cid}", token=TOKEN_MEMBER)
        self.assertEqual(code, 200)
        matching = [a for a in detail["areas"] if a["name"].lower() == "central library"]
        self.assertEqual(len(matching), 1)
        self.assertTrue(matching[0]["tagged"])

    def test_03_steward_room_controls_quiet_mode_pinned_notice_and_flagged_notes(self):
        cid = self.__class__.studio_comm_id
        # Member posts a note inside the room
        code, msg_res = self._req("/api/community/room/messages", method="POST", token=TOKEN_MEMBER, body={
            "community_id": cid,
            "content": "Evening roof light was unreal",
            "random_id": "rm_owner_studio_0001",
        })
        self.assertEqual(code, 201)
        msg_id = msg_res["entry"]["id"]

        # Member reports this note
        code, rep_res = self._req("/api/community/report", method="POST", token=TOKEN_OWNER, body={
            "community_id": cid,
            "target_type": "room_message",
            "target_id": msg_id,
            "reason": "Off-topic",
        })
        self.assertEqual(code, 201)
        rep_id = rep_res["report_id"]

        # Non-moderator member must NOT see flagged metadata or pending_reports_count
        code, mem_detail = self._req(f"/api/community/detail?id={cid}", token=TOKEN_MEMBER)
        self.assertEqual(code, 200)
        self.assertEqual(mem_detail["campus"].get("pending_reports_count"), 0)

        code, mem_room = self._req(f"/api/community/room/messages?community_id={cid}", token=TOKEN_MEMBER)
        self.assertEqual(code, 200)
        mem_entry = next(e for e in mem_room["entries"] if e["id"] == msg_id)
        self.assertFalse(mem_entry.get("flagged", False))

        # Owner DOES see pending_reports_count and flagged entry strip data + enriched moderation reports
        code, own_detail = self._req(f"/api/community/detail?id={cid}", token=TOKEN_OWNER)
        self.assertEqual(code, 200)
        self.assertEqual(own_detail["campus"].get("pending_reports_count"), 1)

        code, own_room = self._req(f"/api/community/room/messages?community_id={cid}", token=TOKEN_OWNER)
        self.assertEqual(code, 200)
        own_entry = next(e for e in own_room["entries"] if e["id"] == msg_id)
        self.assertTrue(own_entry.get("flagged"))
        self.assertEqual(own_entry.get("report_id"), rep_id)

        code, rep_list = self._req(f"/api/community/moderation/reports?community_id={cid}&status=pending", token=TOKEN_OWNER)
        self.assertEqual(code, 200)
        self.assertEqual(rep_list["reports"][0]["target_preview"], "Evening roof light was unreal")

        # Cross-community IDOR on room_message moderation action must fail with 403
        code, idor_res = self._req("/api/community/moderation/action", method="POST", token=TOKEN_OTHER_OWNER, body={
            "community_id": "comm_st_other",
            "target_type": "room_message",
            "target_id": msg_id,
            "action": "remove",
        })
        self.assertEqual(code, 403)
        self.assertEqual(idor_res.get("code"), "MODERATION_TARGET_NOT_IN_COMMUNITY")

        # Owner pins a notice & activates Quiet Mode
        code, set_res = self._req("/api/community/settings", method="POST", token=TOKEN_OWNER, body={
            "community_id": cid,
            "room_pinned_notice": "Quiet Sunday printing session.",
            "room_quiet_mode": True,
        })
        self.assertEqual(code, 200)
        self.assertTrue(set_res["community"]["room_quiet_mode"])
        self.assertEqual(set_res["community"]["pinned_notice"], "Quiet Sunday printing session.")

        # Posting note & uploading attachment must fail with 403 ROOM_QUIET_MODE
        code, q_msg = self._req("/api/community/room/messages", method="POST", token=TOKEN_OWNER, body={
            "community_id": cid,
            "content": "Should fail while paused",
        })
        self.assertEqual(code, 403)
        self.assertEqual(q_msg.get("code"), "ROOM_QUIET_MODE")

        code, q_att = self._req("/api/community/room/attachments", method="POST", token=TOKEN_MEMBER, body={
            "community_id": cid,
            "data": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
        })
        self.assertEqual(code, 403)
        self.assertEqual(q_att.get("code"), "ROOM_QUIET_MODE")

        # Disable Room -> ROOM_DISABLED enforced on writes & room_enabled=False on detail
        code, _ = self._req("/api/community/settings", method="POST", token=TOKEN_OWNER, body={
            "community_id": cid,
            "room_quiet_mode": False,
            "room_enabled": False,
        })
        self.assertEqual(code, 200)
        code, dis_msg = self._req("/api/community/room/messages", method="POST", token=TOKEN_MEMBER, body={
            "community_id": cid,
            "content": "Disabled room note",
        })
        self.assertEqual(code, 403)
        self.assertEqual(dis_msg.get("code"), "ROOM_DISABLED")

        # Re-enable Room & unpin notice + explicit empty rules clearing
        code, clr_res = self._req("/api/community/settings", method="POST", token=TOKEN_OWNER, body={
            "community_id": cid,
            "room_enabled": True,
            "room_pinned_notice": "",
            "rules": [],
        })
        self.assertEqual(code, 200)
        self.assertEqual(clr_res["community"]["rules_list"], [])
        self.assertEqual(clr_res["community"]["pinned_notice"], "")

        # Owner removes flagged room note cleanly via moderation/action
        code, act_res = self._req("/api/community/moderation/action", method="POST", token=TOKEN_OWNER, body={
            "community_id": cid,
            "report_id": rep_id,
            "target_type": "room_message",
            "target_id": msg_id,
            "action": "remove",
        })
        self.assertEqual(code, 200)
        code, after_room = self._req(f"/api/community/room/messages?community_id={cid}", token=TOKEN_OWNER)
        deleted_entry = next(e for e in after_room["entries"] if e["id"] == msg_id)
        self.assertTrue(deleted_entry["deleted"])

    def test_04_member_remove_restore_and_archive_by_exact_name(self):
        cid = self.__class__.studio_comm_id
        # Remove member
        code, _ = self._req("/api/community/members/remove", method="POST", token=TOKEN_OWNER, body={
            "community_id": cid,
            "target_user_id": "u_st_member",
        })
        self.assertEqual(code, 200)

        # include_removed returns removed_members only to owner/mod, NOT outsiders/non-members
        code, mlist = self._req(f"/api/community/members?community_id={cid}&include_removed=1", token=TOKEN_OWNER)
        self.assertEqual(code, 200)
        self.assertTrue(any(rm["user_id"] == "u_st_member" for rm in mlist.get("removed_members", [])))

        # Non-member cannot restore
        code, _ = self._req("/api/community/members/restore", method="POST", token=TOKEN_MEMBER, body={
            "community_id": cid,
            "target_user_id": "u_st_member",
        })
        self.assertEqual(code, 403)

        # Owner restores member
        code, rest = self._req("/api/community/members/restore", method="POST", token=TOKEN_OWNER, body={
            "community_id": cid,
            "target_user_id": "u_st_member",
        })
        self.assertEqual(code, 200)
        code, mlist2 = self._req(f"/api/community/members?community_id={cid}&include_removed=1", token=TOKEN_OWNER)
        self.assertTrue(any(m["user_id"] == "u_st_member" for m in mlist2.get("members", [])))
        self.assertFalse(any(rm["user_id"] == "u_st_member" for rm in mlist2.get("removed_members", [])))

        # Wrong archive confirmation rejected, exact community name accepted
        code, _ = self._req("/api/community/close", method="POST", token=TOKEN_OWNER, body={
            "community_id": cid,
            "confirmation": "WRONG NAME",
        })
        self.assertEqual(code, 400)

        code, cls_res = self._req("/api/community/close", method="POST", token=TOKEN_OWNER, body={
            "community_id": cid,
            "confirmation": "design courtyard circle",
        })
        self.assertEqual(code, 200)
        self.assertTrue(cls_res.get("success"))

    def test_05_security_idor_restore_transfer_and_detail_privacy(self):
        # Create fresh space for security/contract regressions
        code, crt = self._req("/api/community/create", method="POST", token=TOKEN_OWNER, body={
            "name": "Field Journal Lab",
            "type": "Local Club",
            "city": "Koramangala",
            "visibility": "public",
        })
        self.assertEqual(code, 201)
        cid = crt["community"]["id"]

        # Member joins
        code, _ = self._req("/api/community/join", method="POST", token=TOKEN_MEMBER, body={"community_id": cid})
        self.assertEqual(code, 200)

        # GET /api/community/detail must not leak global user directory
        code, det = self._req(f"/api/community/detail?id={cid}", token=TOKEN_MEMBER)
        self.assertEqual(code, 200)
        self.assertEqual(det.get("people"), [])

        # GET /api/community/manage works cleanly with UTC cutoff (no SQLite datetime('now') syntax)
        code, mgmt = self._req(f"/api/community/manage?community_id={cid}", token=TOKEN_OWNER)
        self.assertEqual(code, 200)
        self.assertIn("recent_moments_count", mgmt["community"])

        # Report validation rejects missing target_id for user/moment
        code, rep_bad = self._req("/api/community/report", method="POST", token=TOKEN_MEMBER, body={
            "community_id": cid,
            "target_type": "user",
            "target_id": "u_missing_nobody",
            "reason": "Spam",
        })
        self.assertEqual(code, 404)

        # Member posts a captioned room note
        code, att = self._req("/api/community/room/attachments", method="POST", token=TOKEN_MEMBER, body={
            "community_id": cid,
            "data": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=",
        })
        self.assertEqual(code, 201)
        att_url = att["attachment"]["url"]
        code, r_msg = self._req("/api/community/room/messages", method="POST", token=TOKEN_MEMBER, body={
            "community_id": cid,
            "content": "Morning coffee walk",
            "media_url": att_url,
            "media_caption": "Gate 2 morning light",
        })
        self.assertEqual(code, 201)
        self.assertEqual(r_msg["entry"].get("media_caption"), "Gate 2 morning light")
        msg_id = r_msg["entry"]["id"]

        # Create report inside cid
        code, rep_ok = self._req("/api/community/report", method="POST", token=TOKEN_OWNER, body={
            "community_id": cid,
            "target_type": "room_message",
            "target_id": msg_id,
            "reason": "Noise",
        })
        self.assertEqual(code, 201)
        rep_id = rep_ok["report_id"]

        # Name-based moderation/reports and moderation/audit normalize to actual_cid
        code, rep_by_name = self._req("/api/community/moderation/reports?community_id=Field%20Journal%20Lab", token=TOKEN_OWNER)
        self.assertEqual(code, 200)
        self.assertEqual(rep_by_name.get("community_id"), cid)
        self.assertTrue(any(r["id"] == rep_id for r in rep_by_name.get("reports", [])))

        # Cross-community report_id IDOR on /moderation/action must be blocked with 403 REPORT_NOT_IN_COMMUNITY
        code, idor_rep = self._req("/api/community/moderation/action", method="POST", token=TOKEN_OTHER_OWNER, body={
            "community_id": "comm_st_other",
            "report_id": rep_id,
            "action": "dismiss",
        })
        self.assertEqual(code, 403)
        self.assertEqual(idor_rep.get("code"), "REPORT_NOT_IN_COMMUNITY")

        # Restore must reject arbitrary user with no prior removal or suspension
        code, rest_arb = self._req("/api/community/members/restore", method="POST", token=TOKEN_OWNER, body={
            "community_id": cid,
            "target_user_id": "u_st_noncreator",
        })
        self.assertEqual(code, 400)
        self.assertEqual(rest_arb.get("code"), "TARGET_NOT_REMOVED_OR_SUSPENDED")

        # Transfer ownership accepts @handle cleanly
        code, xfer = self._req("/api/community/transfer-ownership", method="POST", token=TOKEN_OWNER, body={
            "community_id": cid,
            "new_owner_user_id": "@st_member",
            "confirmation": "TRANSFER",
        })
        self.assertEqual(code, 200)
        self.assertEqual(xfer["new_owner"]["handle"], "st_member")


if __name__ == "__main__":
    unittest.main(verbosity=2)
