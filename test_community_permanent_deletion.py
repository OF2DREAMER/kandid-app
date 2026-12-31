#!/usr/bin/env python3
"""Phase 2: controlled permanent community deletion.

Runs against disposable SQLite by default and PostgreSQL 16 when
KANDID_AUDIT_PG_DSN points at a disposable database.
"""

import base64
import json
import os
import secrets
import socket
import sqlite3
import struct
import sys
import threading
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from urllib.parse import quote

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server
import test_invite_lifecycle_policy4 as _p4

IS_PG = bool(os.environ.get("KANDID_AUDIT_PG_DSN", ""))


class DeletionHarness:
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


class CommunityPermanentDeletionTests(DeletionHarness, unittest.TestCase):
    # --- helpers ----------------------------------------------------------
    def _delete(self, token, cid, name, confirmation="DELETE", extra=None):
        payload = {"community_id": cid}
        if name is not None:
            payload["community_name"] = name
        if confirmation is not None:
            payload["confirmation"] = confirmation
        if extra:
            payload.update(extra)
        return self._req("/api/community/delete", "POST", token, payload)

    def _setup_community(self, label, visibility="public"):
        suffix = secrets.token_hex(3)
        name = f"P2 {label} {suffix}"
        owner, owner_tok = self._user(f"p2_{label}_owner_{suffix}")
        admin, admin_tok = self._user(f"p2_{label}_admin_{suffix}")
        member, member_tok = self._user(f"p2_{label}_member_{suffix}")
        cid = self._community(name, owner, visibility=visibility)
        self._exec("UPDATE communities SET members_count = 3 WHERE id = ?", (cid,))
        self._member(cid, owner, role="owner")
        self._member(cid, admin, role="admin")
        self._member(cid, member, role="member")
        return {
            "suffix": suffix,
            "name": name,
            "cid": cid,
            "owner": owner,
            "owner_tok": owner_tok,
            "admin": admin,
            "admin_tok": admin_tok,
            "member": member,
            "member_tok": member_tok,
        }

    def _post(self, post_id, uid, cid, campus="P2 Campus", caption="p2 moment"):
        self._exec(
            "INSERT INTO posts (id, user_id, author_handle, author_name, main_img, pip_img, "
            "caption, campus, circle, is_private, moderation_status, created_at, primary_community_id, context_community_id) "
            "VALUES (?, ?, ?, ?, 'https://example.test/main.jpg', 'https://example.test/pip.jpg', "
            "?, ?, 'community', 0, 'active', ?, ?, '')",
            (post_id, uid, uid.lower(), uid.title(), caption, campus, self._now, cid),
        )

    def _room_attachment(self, att_id, cid, uploader, provider="cloudinary", public_id=None):
        public_id = public_id if public_id is not None else f"kandid/rooms/{att_id}"
        self._exec(
            "INSERT INTO community_room_attachments (id, community_id, uploader_id, file_path, mime_type, "
            "file_size, created_at, storage_provider, cloudinary_public_id, cloudinary_format, storage_deleted_at) "
            "VALUES (?, ?, ?, ?, 'image/png', 12, ?, ?, ?, 'png', NULL)",
            (
                att_id, cid, uploader,
                f"cloudinary://authenticated/{public_id}" if provider == "cloudinary" else os.path.join(server.STATIC_DIR, att_id),
                self._now, provider, public_id,
            ),
        )

    def _chat_attachment(self, att_id, uploader, conversation_id="conv_a:b"):
        self._exec(
            "INSERT INTO chat_attachments (id, conversation_id, uploader_id, file_path, mime_type, "
            "file_size, created_at, storage_provider, cloudinary_public_id, cloudinary_format, storage_deleted_at) "
            "VALUES (?, ?, ?, ?, 'image/png', 12, ?, 'cloudinary', ?, 'png', NULL)",
            (att_id, conversation_id, uploader, f"cloudinary://authenticated/kandid/chat/{att_id}", self._now, f"kandid/chat/{att_id}"),
        )

    def _seed_rich_community(self, label):
        fx = self._setup_community(label)
        cid = fx["cid"]
        owner = fx["owner"]
        member = fx["member"]
        post_id = f"post_p2_{label}_{fx['suffix']}"
        self._post(post_id, owner, cid, campus=fx["name"])
        fx["post_id"] = post_id

        mem_id = f"mem_p2_{label}_{fx['suffix']}"
        self._exec(
            "INSERT INTO collective_memories (id, campus, community_id, community_name, title, date_str, moments_count, story, created_at) "
            "VALUES (?, ?, ?, ?, 'P2 Memory', 'Dec 25', 1, 'archive', ?)",
            (mem_id, fx["name"], cid, fx["name"], self._now),
        )
        self._exec(
            "INSERT INTO collective_memory_moments (id, memory_id, moment_id, sort_order, created_at) VALUES (?, ?, ?, 0, ?)",
            (f"cmm_p2_{label}_{fx['suffix']}", mem_id, post_id, self._now),
        )
        fx["mem_id"] = mem_id

        code, invite_id = self._invite(cid, owner)
        self._exec(
            "INSERT INTO community_invite_events (id, invite_id, invite_code, event_type, user_id, created_at) "
            "VALUES (?, ?, ?, 'created', ?, ?)",
            (f"ievt_p2_{label}_{fx['suffix']}", invite_id, code, owner, self._now),
        )
        fx["invite_code"] = code
        fx["invite_id"] = invite_id

        report_id = f"rep_p2_{label}_{fx['suffix']}"
        self._exec(
            "INSERT INTO community_reports (id, community_id, reporter_id, target_type, target_id, reason, details, status, created_at) "
            "VALUES (?, ?, ?, 'moment', ?, 'p2 report', 'details', 'pending', ?)",
            (report_id, cid, member, post_id, self._now),
        )
        audit_id = f"maud_p2_{label}_{fx['suffix']}"
        self._exec(
            "INSERT INTO moderation_audit_log (id, community_id, moderator_id, target_type, target_id, action, reason, details, created_at) "
            "VALUES (?, ?, ?, 'moment', ?, 'hide', 'pre-existing', 'kept', ?)",
            (audit_id, cid, fx["admin"], post_id, self._now),
        )
        fx["report_id"] = report_id
        fx["audit_id"] = audit_id
        return fx

    # --- 1-3 authorization allowed paths ---------------------------------
    def test_01_owner_can_delete_and_community_content_is_removed(self):
        fx = self._seed_rich_community("owner")
        cid = fx["cid"]
        status, body = self._delete(fx["owner_tok"], cid, fx["name"])
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("success"))
        self.assertEqual(body["tombstone"]["community_id"], cid)

        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (cid,)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM posts WHERE id = ?", (fx["post_id"],)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM collective_memories WHERE id = ?", (fx["mem_id"],)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM collective_memory_moments WHERE moment_id = ?", (fx["post_id"],)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_members WHERE community_id = ?", (cid,)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_invites WHERE id = ?", (fx["invite_id"],)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_invite_events WHERE invite_id = ?", (fx["invite_id"],)), [(0,)])

    def test_02_community_admin_can_delete(self):
        fx = self._setup_community("commadmin")
        cid = fx["cid"]
        status, body = self._delete(fx["admin_tok"], cid, fx["name"])
        self.assertEqual(status, 200, body)
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (cid,)), [(0,)])
        # Community member and outsider are denied.
        fx2 = self._setup_community("commadmin_deny")
        st_member, body_member = self._delete(fx2["member_tok"], fx2["cid"], fx2["name"])
        self.assertEqual(st_member, 403, body_member)
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (fx2["cid"],)), [(1,)])

    def test_03_platform_admin_can_delete_without_community_role(self):
        fx = self._setup_community("platadmin")
        platform_admin, platform_tok = self._admin(f"p2_platform_admin_{fx['suffix']}")
        status, body = self._delete(platform_tok, fx["cid"], fx["name"])
        self.assertEqual(status, 200, body)
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (fx["cid"],)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (platform_admin,)), [(1,)])

    # --- 4 founder denial ------------------------------------------------
    def test_04_platform_founder_is_explicitly_denied_even_as_owner(self):
        suffix = secrets.token_hex(3)
        founder, founder_tok = self._user(f"p2_founder_{suffix}", role="founder")
        name = f"P2 Founder Owned {suffix}"
        cid = self._community(name, founder)
        self._member(cid, founder, role="owner")
        status, body = self._delete(founder_tok, cid, name)
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "FOUNDER_FORBIDDEN")
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (cid,)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM deleted_communities WHERE id = ?", (cid,)), [(0,)])

        # A founder with no community role is also denied.
        fx = self._setup_community("founder_other")
        st2, body2 = self._delete(founder_tok, fx["cid"], fx["name"])
        self.assertEqual(st2, 403, body2)
        self.assertEqual(body2.get("code"), "FOUNDER_FORBIDDEN")
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (fx["cid"],)), [(1,)])

    # --- 5-7 exact confirmations ----------------------------------------
    def test_05_incorrect_community_name_is_rejected_exactly(self):
        fx = self._setup_community("badname")
        for bad_name in (fx["name"].lower(), fx["name"].upper(), " " + fx["name"], fx["name"] + " ", fx["name"][:-1]):
            status, body = self._delete(fx["owner_tok"], fx["cid"], bad_name)
            self.assertEqual(status, 400, (bad_name, body))
            self.assertEqual(body.get("code"), "INVALID_COMMUNITY_NAME", body)
            self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (fx["cid"],)), [(1,)])
            self.assertEqual(self._all("SELECT COUNT(*) FROM deleted_communities WHERE id = ?", (fx["cid"],)), [(0,)])

    def test_06_incorrect_confirmation_is_rejected_exactly(self):
        fx = self._setup_community("badconfirm")
        for bad_confirm in ("delete", "Delete", " DELETE", "DELETE ", "REMOVE", ""):
            status, body = self._delete(fx["owner_tok"], fx["cid"], fx["name"], confirmation=bad_confirm)
            self.assertEqual(status, 400, (bad_confirm, body))
            self.assertIn(body.get("code"), ("INVALID_CONFIRMATION", "CONFIRMATION_REQUIRED"), body)
            self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (fx["cid"],)), [(1,)])

    def test_07_missing_confirmation_fields_are_rejected(self):
        fx = self._setup_community("missing")
        status, body = self._delete(fx["owner_tok"], fx["cid"], None, confirmation="DELETE")
        self.assertEqual(status, 400, body)
        self.assertEqual(body.get("code"), "COMMUNITY_NAME_REQUIRED")
        status, body = self._delete(fx["owner_tok"], fx["cid"], fx["name"], confirmation=None)
        self.assertEqual(status, 400, body)
        self.assertEqual(body.get("code"), "CONFIRMATION_REQUIRED")
        status, body = self._delete(fx["owner_tok"], fx["cid"], None, confirmation=None)
        self.assertEqual(status, 400, body)
        self.assertEqual(body.get("code"), "COMMUNITY_NAME_REQUIRED")
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (fx["cid"],)), [(1,)])
        # Unauthenticated call is rejected.
        st_unauth, body_unauth = self._delete(None, fx["cid"], fx["name"])
        self.assertEqual(st_unauth, 401, body_unauth)

    # --- 8 tombstone and name release -----------------------------------
    def test_08_tombstone_is_created_and_name_is_released(self):
        suffix = secrets.token_hex(3)
        creator, creator_tok = self._user(f"p2_names_creator_{suffix}")
        self._exec("UPDATE users SET is_creator = 1 WHERE id = ?", (creator,))
        name = f"P2 Name Release {suffix}"
        cid = self._community(name, creator)
        self._member(cid, creator, role="owner")
        status, body = self._delete(creator_tok, cid, name)
        self.assertEqual(status, 200, body)

        rows = self._all(
            "SELECT id, name, normalized_name, deleted_by_user_id, deleted_by_handle, snapshot_json "
            "FROM deleted_communities WHERE id = ?",
            (cid,),
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], cid)
        self.assertEqual(rows[0][1], name)
        self.assertEqual(rows[0][2], name.lower())
        self.assertEqual(rows[0][3], creator)
        self.assertTrue(json.loads(rows[0][5]).get("id") == cid)

        # Name is released for reuse after the committed tombstone.
        st_create, created = self._req("/api/community/create", "POST", creator_tok, {"name": name, "type": "Interest"})
        self.assertEqual(st_create, 201, created)
        self.assertNotEqual(created["community"]["id"], cid)

    # --- 9 invite history ------------------------------------------------
    def test_09_invitation_history_is_preserved_and_codes_become_unusable(self):
        fx = self._seed_rich_community("invites")
        cid = fx["cid"]
        status, body = self._delete(fx["owner_tok"], cid, fx["name"])
        self.assertEqual(status, 200, body)

        invites = self._all(
            "SELECT invite_code, inviter_user_id, status, deleted_community_id FROM deleted_community_invites WHERE id = ?",
            (fx["invite_id"],),
        )
        self.assertEqual(invites, [(fx["invite_code"], fx["owner"], "active", cid)])
        events = self._all(
            "SELECT event_type, user_id, deleted_community_id FROM deleted_community_invite_events WHERE invite_id = ?",
            (fx["invite_id"],),
        )
        self.assertEqual(events, [("created", fx["owner"], cid)])

        cand, cand_tok = self._user("p2_invite_cand")
        st_acc, body_acc = self._req("/api/invite/accept", "POST", cand_tok, {"invite_code": fx["invite_code"]})
        self.assertEqual(st_acc, 404, body_acc)
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_invites WHERE id = ?", (fx["invite_id"],)), [(0,)])

    # --- 10 reports/audit preserve --------------------------------------
    def test_10_reports_and_audit_history_are_preserved(self):
        fx = self._seed_rich_community("history")
        cid = fx["cid"]
        status, body = self._delete(fx["owner_tok"], cid, fx["name"])
        self.assertEqual(status, 200, body)

        report_rows = self._all(
            "SELECT community_id, status, details FROM community_reports WHERE id = ?", (fx["report_id"],)
        )
        self.assertEqual(report_rows, [(cid, "pending", "details")])
        mod_rows = self._all(
            "SELECT community_id, action FROM moderation_audit_log WHERE id = ?", (fx["audit_id"],)
        )
        self.assertEqual(mod_rows, [(cid, "hide")])
        delete_audit = self._all(
            "SELECT action, moderator_id FROM moderation_audit_log WHERE community_id = ? AND action = 'delete_community'",
            (cid,),
        )
        self.assertEqual(delete_audit, [("delete_community", fx["owner"])])
        admin_rows = self._all(
            "SELECT action, target_type, target_id FROM admin_audit_log WHERE target_type = 'community' AND target_id = ?",
            (cid,),
        )
        self.assertIn(("community_deleted", "community", cid), admin_rows)

    # --- 11 historical lookup -------------------------------------------
    def test_11_historical_lookup_is_platform_admin_only(self):
        fx = self._seed_rich_community("lookup")
        cid = fx["cid"]
        status, body = self._delete(fx["owner_tok"], cid, fx["name"])
        self.assertEqual(status, 200, body)

        path = f"/api/admin/communities/deleted?id={quote(cid, safe='')}"
        st_unauth, _ = self._req(path, "GET", None)
        self.assertEqual(st_unauth, 401)
        for denied_tok in (fx["owner_tok"], fx["admin_tok"], fx["member_tok"]):
            st_deny, deny_body = self._req(path, "GET", denied_tok)
            self.assertEqual(st_deny, 403, deny_body)
        founder, founder_tok = self._user("p2_lookup_founder", role="founder")
        st_founder, founder_body = self._req(path, "GET", founder_tok)
        self.assertEqual(st_founder, 403, founder_body)
        self.assertEqual(founder_body.get("code"), "FOUNDER_FORBIDDEN")

        platform_admin, platform_tok = self._admin("p2_lookup_admin")
        st_admin, admin_body = self._req(path, "GET", platform_tok)
        self.assertEqual(st_admin, 200, admin_body)
        self.assertEqual(admin_body["deleted_community"]["id"], cid)
        self.assertEqual(admin_body["deleted_community"]["name"], fx["name"])
        self.assertTrue(admin_body["invite_history"])
        self.assertTrue(admin_body["invite_event_history"])
        self.assertTrue(any(r["id"] == fx["report_id"] for r in admin_body["reports"]))
        self.assertTrue(any(a["id"] == fx["audit_id"] for a in admin_body["moderation_audit"]))
        self.assertTrue(any(a["action"] == "community_deleted" for a in admin_body["admin_audit"]))

        st_list, list_body = self._req("/api/admin/communities/deleted", "GET", platform_tok)
        self.assertEqual(st_list, 200, list_body)
        self.assertTrue(any(r["id"] == cid for r in list_body["deleted_communities"]))
        st_member_list, _ = self._req("/api/admin/communities/deleted", "GET", fx["owner_tok"])
        self.assertEqual(st_member_list, 403)

        # Existing community moderation endpoints still refuse a deleted community.
        st_reports, _ = self._req(
            f"/api/community/moderation/reports?community_id={quote(cid, safe='')}", "GET", fx["owner_tok"]
        )
        self.assertEqual(st_reports, 404)

        # A reused name must not change the historical lookup by old id.
        reuse_id = f"comm_reuse_lookup_{fx['suffix']}"
        self._exec(
            "INSERT INTO communities (id, name, type, creator_id, visibility, status, moderation_status, members_count) "
            "VALUES (?, ?, 'Interest', ?, 'public', 'active', 'active', 1)",
            (reuse_id, fx["name"], platform_admin),
        )
        st_still, still_body = self._req(path, "GET", platform_tok)
        self.assertEqual(st_still, 200, still_body)
        self.assertEqual(still_body["deleted_community"]["id"], cid)

    # --- 12 legacy name-keyed ownership isolation -----------------------
    def test_12_legacy_name_keyed_ownership_is_isolated_after_name_reuse(self):
        suffix = secrets.token_hex(3)
        name = f"P2 Legacy Reuse {suffix}"
        owner, owner_tok = self._user(f"p2_legacy_owner_{suffix}")
        legacy_user, legacy_tok = self._user(f"p2_legacy_stale_{suffix}")
        new_owner, new_owner_tok = self._user(f"p2_legacy_new_{suffix}")
        cid = self._community(name, owner)
        self._member(cid, owner, role="owner")
        # Legacy name-keyed rows that used to grant stale ownership.
        self._exec(
            "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, ?, 'owner', 'active')",
            (name.lower(), legacy_user),
        )
        self._exec(
            "INSERT INTO community_suspensions (id, community_id, user_id, reason) VALUES (?, ?, ?, 'legacy')",
            (f"susp_p2_legacy_{suffix}", name.lower(), legacy_user),
        )
        self._exec(
            "INSERT INTO community_mutes (id, user_id, target_type, target_id) VALUES (?, ?, 'community', ?)",
            (f"mute_p2_legacy_{suffix}", legacy_user, name.lower()),
        )
        legacy_post = f"post_p2_legacy_{suffix}"
        self._exec(
            "INSERT INTO posts (id, user_id, author_handle, author_name, main_img, pip_img, caption, campus, circle, "
            "is_private, moderation_status, created_at, primary_community_id, context_community_id) "
            "VALUES (?, ?, ?, ?, 'https://example.test/m.jpg', 'https://example.test/p.jpg', 'legacy', ?, 'community', "
            "0, 'active', ?, '', '')",
            (legacy_post, legacy_user, legacy_user.lower(), legacy_user.title(), name, self._now),
        )
        legacy_mem = f"mem_p2_legacy_{suffix}"
        self._exec(
            "INSERT INTO collective_memories (id, campus, community_name, title, date_str, moments_count, story, created_at) "
            "VALUES (?, ?, ?, 'Legacy memory', 'Dec 1', 1, 'old', ?)",
            (legacy_mem, name, name, self._now),
        )

        status, body = self._delete(owner_tok, cid, name)
        self.assertEqual(status, 200, body)

        self.assertEqual(
            self._all("SELECT COUNT(*) FROM community_members WHERE LOWER(TRIM(community_id)) = ?", (name.lower(),)),
            [(0,)],
        )
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM community_suspensions WHERE LOWER(TRIM(community_id)) = ?", (name.lower(),)),
            [(0,)],
        )
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM community_mutes WHERE target_type = 'community' AND LOWER(TRIM(target_id)) = ?", (name.lower(),)),
            [(0,)],
        )
        self.assertEqual(self._all("SELECT COUNT(*) FROM posts WHERE id = ?", (legacy_post,)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM collective_memories WHERE id = ?", (legacy_mem,)), [(0,)])

        # Reuse the exact name.
        new_cid = f"comm_p2_reuse_{suffix}"
        self._exec(
            "INSERT INTO communities (id, name, type, creator_id, visibility, status, moderation_status, members_count) "
            "VALUES (?, ?, 'Interest', ?, 'public', 'active', 'active', 1)",
            (new_cid, name, new_owner),
        )
        self._member(new_cid, new_owner, role="owner")
        conn = server.get_db()
        try:
            cur = conn.cursor()
            self.assertIsNone(server.get_user_community_role(new_cid, legacy_user, cur))
            self.assertFalse(server.is_user_community_suspended(cur, new_cid, legacy_user))
            counts = server._load_community_discover_post_counts(cur, [name], self._now)
            self.assertEqual(counts.get(name), (0, 0))
        finally:
            conn.close()
        st_detail, detail_body = self._req(f"/api/community/detail?id={quote(new_cid, safe='')}", "GET", new_owner_tok)
        self.assertEqual(st_detail, 200, detail_body)

    # --- 13 personal campus posts stay ----------------------------------
    def test_13_personal_campus_posts_are_not_deleted(self):
        fx = self._setup_community("personal")
        cid = fx["cid"]
        personal_id = f"post_p2_personal_{fx['suffix']}"
        self._exec(
            "INSERT INTO posts (id, user_id, author_handle, author_name, main_img, pip_img, caption, campus, circle, "
            "is_private, moderation_status, created_at, primary_community_id, context_community_id) "
            "VALUES (?, ?, ?, ?, 'https://example.test/m.jpg', 'https://example.test/p.jpg', 'personal campus text', ?, 'campus', "
            "0, 'active', ?, '', '')",
            (personal_id, fx["member"], fx["member"].lower(), fx["member"].title(), fx["name"], self._now),
        )
        other_id = f"post_p2_other_{fx['suffix']}"
        self._exec(
            "INSERT INTO posts (id, user_id, author_handle, author_name, main_img, pip_img, caption, campus, circle, "
            "is_private, moderation_status, created_at, primary_community_id, context_community_id) "
            "VALUES (?, ?, ?, ?, 'https://example.test/m.jpg', 'https://example.test/p.jpg', 'other personal', 'Other Campus', 'campus', "
            "0, 'active', ?, '', '')",
            (other_id, fx["member"], fx["member"].lower(), fx["member"].title(), self._now),
        )
        status, body = self._delete(fx["owner_tok"], cid, fx["name"])
        self.assertEqual(status, 200, body)
        self.assertEqual(
            self._all("SELECT caption, campus, circle FROM posts WHERE id = ?", (personal_id,)),
            [("personal campus text", fx["name"], "campus")],
        )
        self.assertEqual(self._all("SELECT COUNT(*) FROM posts WHERE id = ?", (other_id,)), [(1,)])

    # --- 14 closed/archived publishing restrictions ---------------------
    def test_14_closed_and_archived_communities_reject_publishing(self):
        for status_value, mod_value in (("closed", "archived"), ("active", "archived")):
            with self.subTest(status=status_value, moderation_status=mod_value):
                fx = self._setup_community(f"closed_{status_value}_{mod_value}")
                cid = fx["cid"]
                post_id = f"post_p2_closed_{fx['suffix']}"
                self._post(post_id, fx["owner"], cid, campus=fx["name"])
                self._exec(
                    "UPDATE communities SET status = ?, moderation_status = ? WHERE id = ?",
                    (status_value, mod_value, cid),
                )
                conn = server.get_db()
                try:
                    cur = conn.cursor()
                    cap_cid, cap_err = server._resolve_moment_capture_community(
                        cur, cid, {"id": fx["owner"], "role": "student"}, False
                    )
                    self.assertIsNone(cap_cid)
                    self.assertEqual(cap_err[0], 403)
                    self.assertEqual(cap_err[1].get("code"), "COMMUNITY_CLOSED")
                finally:
                    conn.close()

                st_pub, pub_body = self._req(
                    "/api/community/memories/publish", "POST", fx["owner_tok"],
                    {"community_id": cid, "title": "Closed Archive", "moment_ids": [post_id]},
                )
                self.assertEqual(st_pub, 403, pub_body)
                self.assertEqual(pub_body.get("code"), "COMMUNITY_CLOSED")

                payload = {
                    "caption": "closed capture", "community_id": cid, "primary_community_id": cid,
                    "mainImg": "data:image/png;base64,AAAA", "pipImg": "data:image/png;base64,BBBB",
                    "audioData": "",
                }
                with patch.object(server, "save_base64_image", return_value="/uploads/p2.png"):
                    st_cap, cap_body = self._req("/api/moments/capture", "POST", fx["owner_tok"], payload)
                self.assertEqual(st_cap, 403, cap_body)
                self.assertEqual(cap_body.get("code"), "COMMUNITY_CLOSED")
                self.assertEqual(
                    self._all("SELECT COUNT(*) FROM posts WHERE primary_community_id = ?", (cid,)),
                    [(1,)],  # only the pre-existing post remains
                )

    # --- 15 concurrent publishing vs deletion ---------------------------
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
                    cur.execute("SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", (pid,))
                    row = cur.fetchone()
                    if row and row[0] == "Lock":
                        blocked = True
                        break
                if blocked or not second_thread.is_alive():
                    break
                time.sleep(0.02)
        finally:
            cur.close()
            watcher.close()
        return blocked

    def _run_ordered_race(self, first_call, pause_attr, second_call):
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
        first_thread = second_thread = None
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
                self.assertTrue(second_at_db.wait(20), "second route did not enter the database boundary")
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

    def test_15_concurrent_publish_versus_deletion_is_serialized(self):
        # Deletion holds the community lock; memory publish must wait and then see 404.
        fx = self._seed_rich_community("race_mem")
        cid = fx["cid"]

        def delete_call():
            return self._delete(fx["owner_tok"], cid, fx["name"])

        def publish_call():
            return self._req(
                "/api/community/memories/publish", "POST", fx["owner_tok"],
                {"community_id": cid, "title": "Racing Archive", "moment_ids": [fx["post_id"]]},
            )

        del_res, pub_res = self._run_ordered_race(delete_call, "_lock_community_rows", publish_call)
        self.assertNotEqual(del_res[0], 500, del_res)
        self.assertEqual(del_res[0], 200, del_res)
        self.assertEqual(pub_res[0], 404, pub_res)
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM collective_memories WHERE community_id = ?", (cid,)), [(0,)]
        )

        # Same for capture: after deletion commits the waiting capture creates no orphan.
        fx2 = self._setup_community("race_cap")
        cid2 = fx2["cid"]

        def delete_call2():
            return self._delete(fx2["owner_tok"], cid2, fx2["name"])

        def capture_call():
            payload = {
                "caption": "racing capture", "community_id": cid2, "primary_community_id": cid2,
                "mainImg": "data:image/png;base64,AAAA", "pipImg": "data:image/png;base64,BBBB",
                "audioData": "",
            }
            with patch.object(server, "save_base64_image", return_value="/uploads/race.png"):
                return self._req("/api/moments/capture", "POST", fx2["owner_tok"], payload)

        del_res2, cap_res2 = self._run_ordered_race(delete_call2, "_lock_community_rows", capture_call)
        self.assertNotEqual(del_res2[0], 500, del_res2)
        self.assertEqual(del_res2[0], 200, del_res2)
        self.assertIn(cap_res2[0], (403, 404), cap_res2)
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM posts WHERE primary_community_id = ?", (cid2,)), [(0,)]
        )

    # --- 16 rollback behavior -------------------------------------------
    def test_16_transaction_rollback_restores_all_state(self):
        fx = self._seed_rich_community("rollback")
        cid = fx["cid"]
        att_id = f"cra_p2_rb_{fx['suffix']}"
        self._room_attachment(att_id, cid, fx["owner"])
        trigger = f"trg_p2_fail_del_{fx['suffix']}"
        func = f"fn_p2_fail_del_{fx['suffix']}"
        if IS_PG:
            self._exec(
                f"CREATE OR REPLACE FUNCTION {func}() RETURNS trigger AS $$ "
                "BEGIN RAISE EXCEPTION 'forced rollback'; END; $$ LANGUAGE plpgsql"
            )
            self._exec(
                f"CREATE TRIGGER {trigger} BEFORE DELETE ON communities FOR EACH ROW "
                f"WHEN (OLD.id = '{cid}') EXECUTE FUNCTION {func}()"
            )
        else:
            self._exec(
                f"CREATE TRIGGER {trigger} BEFORE DELETE ON communities "
                f"WHEN OLD.id = '{cid}' BEGIN SELECT RAISE(ABORT, 'forced rollback'); END"
            )
        try:
            with patch.object(server, "_process_room_attachment_cleanup_queue", return_value={"processed": 0}), \
                 patch.object(server, "_process_chat_attachment_cleanup_queue", return_value={"processed": 0}):
                status, body = self._delete(fx["owner_tok"], cid, fx["name"])
        finally:
            if IS_PG:
                self._exec(f"DROP TRIGGER IF EXISTS {trigger} ON communities")
                self._exec(f"DROP FUNCTION IF EXISTS {func}()")
            else:
                self._exec(f"DROP TRIGGER IF EXISTS {trigger}")

        self.assertEqual(status, 500, body)
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (cid,)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM posts WHERE id = ?", (fx["post_id"],)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_invites WHERE id = ?", (fx["invite_id"],)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_invite_events WHERE invite_id = ?", (fx["invite_id"],)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM deleted_communities WHERE id = ?", (cid,)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM deleted_community_invites WHERE id = ?", (fx["invite_id"],)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM deleted_community_invite_events WHERE invite_id = ?", (fx["invite_id"],)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_room_attachment_cleanup_queue WHERE att_id = ?", (att_id,)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_room_attachments WHERE id = ?", (att_id,)), [(1,)])

        with patch.object(server, "_process_room_attachment_cleanup_queue", return_value={"processed": 0}), \
             patch.object(server, "_process_chat_attachment_cleanup_queue", return_value={"processed": 0}):
            retry_status, retry_body = self._delete(fx["owner_tok"], cid, fx["name"])
        self.assertEqual(retry_status, 200, retry_body)
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (cid,)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM deleted_communities WHERE id = ?", (cid,)), [(1,)])

    # --- 17 cleanup queue creation --------------------------------------
    def test_17_cloudinary_cleanup_queue_is_created_and_processed_after_commit(self):
        fx = self._setup_community("queue")
        cid = fx["cid"]
        post_id = f"post_p2_queue_{fx['suffix']}"
        self._post(post_id, fx["owner"], cid, campus=fx["name"])
        room_att = f"cra_p2_q_{fx['suffix']}"
        self._room_attachment(room_att, cid, fx["owner"])
        chat_att = f"att_p2_q_{fx['suffix']}"
        self._chat_attachment(chat_att, fx["member"])
        msg_id = f"msg_p2_q_{fx['suffix']}"
        self._exec(
            "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type, moment_id, media_url) "
            "VALUES (?, ?, ?, 'queued shared moment', ?, 'moment', ?, ?)",
            (msg_id, fx["member"], fx["owner"], self._now, post_id, f"/api/chat/attachments/{chat_att}"),
        )

        with patch.object(server, "_process_room_attachment_cleanup_queue") as room_proc, \
             patch.object(server, "_process_chat_attachment_cleanup_queue") as chat_proc:
            status, body = self._delete(fx["owner_tok"], cid, fx["name"])
        self.assertEqual(status, 200, body)
        room_rows = self._all(
            "SELECT storage_provider, cloudinary_public_id, cloudinary_format, attempts, claim_token "
            "FROM community_room_attachment_cleanup_queue WHERE att_id = ?",
            (room_att,),
        )
        self.assertEqual(room_rows, [("cloudinary", f"kandid/rooms/{room_att}", "png", 0, None)])
        chat_rows = self._all(
            "SELECT storage_provider, cloudinary_public_id, cloudinary_format, attempts, claim_token "
            "FROM chat_attachment_cleanup_queue WHERE att_id = ?",
            (chat_att,),
        )
        self.assertEqual(chat_rows, [("cloudinary", f"kandid/chat/{chat_att}", "png", 0, None)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_room_attachments WHERE id = ?", (room_att,)), [(0,)])
        # Processors are called only after the commit and only with queued ids.
        self.assertEqual(room_proc.call_count, 1)
        self.assertEqual(chat_proc.call_count, 1)
        self.assertEqual(room_proc.call_args.kwargs.get("target_att_ids"), [room_att])
        self.assertEqual(chat_proc.call_args.kwargs.get("target_att_ids"), [chat_att])

    # --- 18 cleanup retry and idempotency -------------------------------
    def test_18_cleanup_retry_and_idempotency_are_safe(self):
        fx = self._setup_community("retry")
        cid = fx["cid"]
        att_id = f"cra_p2_retry_{fx['suffix']}"
        self._room_attachment(att_id, cid, fx["owner"])
        with patch.object(server, "_process_room_attachment_cleanup_queue", return_value={"processed": 0}):
            status, body = self._delete(fx["owner_tok"], cid, fx["name"])
        self.assertEqual(status, 200, body)
        self.assertEqual(self._all("SELECT attempts FROM community_room_attachment_cleanup_queue WHERE att_id = ?", (att_id,)), [(0,)])

        with patch.object(server, "_destroy_cloudinary_authenticated_asset", return_value=(False, "temporary failure")):
            first = server._process_room_attachment_cleanup_queue(target_att_ids=[att_id])
        self.assertEqual(first["failed"], 1)
        q = self._all(
            "SELECT attempts, last_error, claim_token, lease_expires_at, next_retry_at "
            "FROM community_room_attachment_cleanup_queue WHERE att_id = ?",
            (att_id,),
        )
        self.assertEqual(len(q), 1)
        self.assertEqual(q[0][0], 1)
        self.assertEqual(q[0][1], "temporary failure")
        self.assertIsNone(q[0][2])
        self.assertIsNone(q[0][3])

        self._exec(
            "UPDATE community_room_attachment_cleanup_queue SET next_retry_at = '2020-01-01T00:00:00.000000Z' WHERE att_id = ?",
            (att_id,),
        )
        with patch.object(server, "_destroy_cloudinary_authenticated_asset", return_value=(True, "")) as destroy:
            second = server._process_room_attachment_cleanup_queue(target_att_ids=[att_id])
        self.assertEqual(second["deleted"], 1)
        self.assertEqual(destroy.call_count, 1)
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM community_room_attachment_cleanup_queue WHERE att_id = ?", (att_id,)),
            [(0,)],
        )
        # Re-running is a safe no-op.
        with patch.object(server, "_destroy_cloudinary_authenticated_asset") as destroy_again:
            third = server._process_room_attachment_cleanup_queue(target_att_ids=[att_id])
        self.assertEqual(third["processed"], 0)
        self.assertEqual(destroy_again.call_count, 0)

    # --- 19 chat text preservation --------------------------------------
    def test_19_chat_message_text_is_preserved_with_references_and_attachments_removed(self):
        fx = self._setup_community("chat")
        cid = fx["cid"]
        post_id = f"post_p2_chat_{fx['suffix']}"
        self._post(post_id, fx["owner"], cid, campus=fx["name"])
        att_id = f"att_p2_chat_{fx['suffix']}"
        self._chat_attachment(att_id, fx["member"])
        shared_msg = f"msg_p2_shared_{fx['suffix']}"
        plain_msg = f"msg_p2_plain_{fx['suffix']}"
        self._exec(
            "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type, moment_id, media_url) "
            "VALUES (?, ?, ?, 'keep this conversation text', ?, 'moment', ?, ?)",
            (shared_msg, fx["member"], fx["owner"], self._now, post_id, f"/api/chat/attachments/{att_id}"),
        )
        self._exec(
            "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type, moment_id, media_url) "
            "VALUES (?, ?, ?, 'unrelated chat stays', ?, 'text', NULL, 'https://example.test/photo.png')",
            (plain_msg, fx["owner"], fx["member"], self._now),
        )
        with patch.object(server, "_process_room_attachment_cleanup_queue", return_value={"processed": 0}), \
             patch.object(server, "_process_chat_attachment_cleanup_queue", return_value={"processed": 0}):
            status, body = self._delete(fx["owner_tok"], cid, fx["name"])
        self.assertEqual(status, 200, body)

        shared = self._all(
            "SELECT content, moment_id, media_url, sender_id, receiver_id FROM messages WHERE id = ?", (shared_msg,)
        )
        self.assertEqual(shared, [("keep this conversation text", None, None, fx["member"], fx["owner"])])
        plain = self._all("SELECT content, moment_id, media_url FROM messages WHERE id = ?", (plain_msg,))
        self.assertEqual(plain, [("unrelated chat stays", None, "https://example.test/photo.png")])
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM chat_attachment_cleanup_queue WHERE att_id = ?", (att_id,)),
            [(1,)],
        )

    # --- 20 notification removal ----------------------------------------
    def test_20_community_related_notifications_are_removed(self):
        fx = self._seed_rich_community("notif")
        cid = fx["cid"]
        cluster_id = f"cls_p2_notif_{fx['suffix']}"
        self._exec(
            "INSERT INTO moment_clusters (id, originator_moment_id, originator_user_id, community_id, status, created_at) "
            "VALUES (?, ?, ?, ?, 'active', ?)",
            (cluster_id, fx["post_id"], fx["owner"], cid, self._now),
        )
        ids = {
            "approved": f"notif_p2_approved_{fx['suffix']}",
            "invite": f"notif_p2_invite_{fx['suffix']}",
            "joined": f"notif_p2_joined_{fx['suffix']}",
            "cluster": f"notif_p2_cluster_{fx['suffix']}",
            "keep": f"notif_p2_keep_{fx['suffix']}",
        }
        self._exec(
            "INSERT INTO notifications (id, user_id, title, body, type, is_read, created_at) VALUES (?, ?, 'Join', ?, 'community', 0, ?)",
            (ids["approved"], fx["member"], f"Your request to join {fx['name']} has been approved!", self._now),
        )
        self._exec(
            "INSERT INTO notifications (id, user_id, title, body, type, is_read, created_at) VALUES (?, ?, 'Invite', ?, 'community_invite', 0, ?)",
            (ids["invite"], fx["member"], f"@someone invited you to join {fx['name']}. Code: {fx['invite_code']}", self._now),
        )
        self._exec(
            "INSERT INTO notifications (id, user_id, title, body, type, is_read, created_at) VALUES (?, ?, 'Member', ?, 'moment', 0, ?)",
            (ids["joined"], fx["owner"], f"Someone joined {fx['name']} through your invite.", self._now),
        )
        self._exec(
            "INSERT INTO notifications (id, user_id, title, body, type, is_read, target_id, created_at) VALUES (?, ?, 'Perspective', 'body', 'cluster_perspective', 0, ?, ?)",
            (ids["cluster"], fx["owner"], cluster_id, self._now),
        )
        self._exec(
            "INSERT INTO notifications (id, user_id, title, body, type, is_read, created_at) VALUES (?, ?, 'Message', 'New message from @x', 'message', 0, ?)",
            (ids["keep"], fx["owner"], self._now),
        )
        status, body = self._delete(fx["owner_tok"], cid, fx["name"])
        self.assertEqual(status, 200, body)
        for key in ("approved", "invite", "joined", "cluster"):
            self.assertEqual(
                self._all("SELECT COUNT(*) FROM notifications WHERE id = ?", (ids[key],)),
                [(0,)],
                f"notification {key} should be removed",
            )
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM notifications WHERE id = ?", (ids["keep"],)),
            [(1,)],
        )

    # --- 21 viral graph cleanup -----------------------------------------
    def test_21_community_specific_viral_graph_events_are_removed(self):
        fx = self._seed_rich_community("viral")
        cid = fx["cid"]
        cluster_id = f"cls_p2_viral_{fx['suffix']}"
        self._exec(
            "INSERT INTO moment_clusters (id, originator_moment_id, originator_user_id, community_id, status, created_at) "
            "VALUES (?, ?, ?, ?, 'active', ?)",
            (cluster_id, fx["post_id"], fx["owner"], cid, self._now),
        )
        self._exec("UPDATE posts SET cluster_id = ? WHERE id = ?", (cluster_id, fx["post_id"]))
        events = {
            "by_comm": f"vge_p2_comm_{fx['suffix']}",
            "by_moment": f"vge_p2_moment_{fx['suffix']}",
            "by_cluster": f"vge_p2_cluster_{fx['suffix']}",
            "by_invite": f"vge_p2_invite_{fx['suffix']}",
            "keep": f"vge_p2_keep_{fx['suffix']}",
        }
        rows = [
            (events["by_comm"], "COMM", cid, "", "", ""),
            (events["by_moment"], "MOM", "", fx["post_id"], "", ""),
            (events["by_cluster"], "CLS", "", "", cluster_id, ""),
            (events["by_invite"], "INV", "", "", "", fx["invite_id"]),
            (events["keep"], "KEEP", "other_comm", "other_post", "other_cluster", "other_invite"),
        ]
        for eid, etype, comm, moment, cluster, invite in rows:
            self._exec(
                "INSERT INTO viral_graph_events (id, event_type, actor_user_id, moment_id, cluster_id, community_id, invite_id, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (eid, etype, fx["member"], moment, cluster, comm, invite, self._now),
            )
        status, body = self._delete(fx["owner_tok"], cid, fx["name"])
        self.assertEqual(status, 200, body)
        for key in ("by_comm", "by_moment", "by_cluster", "by_invite"):
            self.assertEqual(
                self._all("SELECT COUNT(*) FROM viral_graph_events WHERE id = ?", (events[key],)),
                [(0,)],
                f"viral event {key} should be removed",
            )
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM viral_graph_events WHERE id = ?", (events["keep"],)),
            [(1,)],
        )

    # --- 22 regression for other communities -----------------------------
    def test_22_other_communities_members_and_publishing_remain_untouched(self):
        fx_a = self._seed_rich_community("reg_a")
        fx_b = self._setup_community("reg_b")
        post_b = f"post_p2_reg_b_{fx_b['suffix']}"
        self._post(post_b, fx_b["owner"], fx_b["cid"], campus=fx_b["name"])
        code_b, invite_b = self._invite(fx_b["cid"], fx_b["owner"])

        status, body = self._delete(fx_a["owner_tok"], fx_a["cid"], fx_a["name"])
        self.assertEqual(status, 200, body)

        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (fx_b["cid"],)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM posts WHERE id = ?", (post_b,)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_invites WHERE id = ?", (invite_b,)), [(1,)])
        self.assertTrue(self._is_member(fx_b["cid"], fx_b["owner"]))
        self.assertTrue(self._is_member(fx_b["cid"], fx_b["admin"]))
        st_pub, pub_body = self._req(
            "/api/community/memories/publish", "POST", fx_b["owner_tok"],
            {"community_id": fx_b["cid"], "title": "Healthy Community Archive", "moment_ids": [post_b]},
        )
        self.assertEqual(st_pub, 201, pub_body)
        st_accept, acc_body = self._req(
            "/api/invite/accept", "POST", fx_b["member_tok"], {"invite_code": code_b}
        )
        # Member is already a member; accept still resolves the live invite safely.
        self.assertIn(st_accept, (200,), acc_body)

    # --- 23 F-04 legacy name-keyed primary/context refs and reuse ---------
    def test_23_legacy_name_keyed_primary_and_context_posts_are_removed(self):
        suffix = secrets.token_hex(3)
        name = f"P2 Legacy Name Ref {suffix}"
        owner, owner_tok = self._user(f"p2_legacy_ref_owner_{suffix}")
        cid = self._community(name, owner)
        self._member(cid, owner, role="owner")
        ids = {k: f"post_p2_lref_{k}_{suffix}" for k in ("primary", "context", "personal")}
        self._exec(
            "INSERT INTO posts (id, user_id, author_handle, author_name, main_img, pip_img, caption, campus, circle, "
            "is_private, moderation_status, created_at, primary_community_id, context_community_id) "
            "VALUES (?, ?, ?, ?, 'https://example.test/m.jpg', 'https://example.test/p.jpg', 'legacy primary', ?, 'community', "
            "0, 'active', ?, ?, '')",
            (ids["primary"], owner, owner.lower(), owner.title(), name, self._now, name),
        )
        self._exec(
            "INSERT INTO posts (id, user_id, author_handle, author_name, main_img, pip_img, caption, campus, circle, "
            "is_private, moderation_status, created_at, primary_community_id, context_community_id) "
            "VALUES (?, ?, ?, ?, 'https://example.test/m.jpg', 'https://example.test/p.jpg', 'legacy context', ?, 'community', "
            "0, 'active', ?, '', ?)",
            (ids["context"], owner, owner.lower(), owner.title(), name, self._now, name.upper()),
        )
        self._exec(
            "INSERT INTO posts (id, user_id, author_handle, author_name, main_img, pip_img, caption, campus, circle, "
            "is_private, moderation_status, created_at, primary_community_id, context_community_id) "
            "VALUES (?, ?, ?, ?, 'https://example.test/m.jpg', 'https://example.test/p.jpg', 'personal campus', ?, 'campus', "
            "0, 'active', ?, '', '')",
            (ids["personal"], owner, owner.lower(), owner.title(), name, self._now),
        )
        status, body = self._delete(owner_tok, cid, name)
        self.assertEqual(status, 200, body)
        self.assertEqual(self._all("SELECT COUNT(*) FROM posts WHERE id = ?", (ids["primary"],)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM posts WHERE id = ?", (ids["context"],)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM posts WHERE id = ?", (ids["personal"],)), [(1,)])

        # Exact-name reuse must not attach any old legacy content.
        new_owner, new_owner_tok = self._user(f"p2_legacy_ref_new_{suffix}")
        new_cid = f"comm_p2_lref_reuse_{suffix}"
        self._exec(
            "INSERT INTO communities (id, name, type, creator_id, visibility, status, moderation_status, members_count) "
            "VALUES (?, ?, 'Interest', ?, 'public', 'active', 'active', 1)",
            (new_cid, name, new_owner),
        )
        self._member(new_cid, new_owner, role="owner")
        conn = server.get_db()
        try:
            cur = conn.cursor()
            for old_id in (ids["primary"], ids["context"]):
                self.assertFalse(server._post_belongs_to_canonical_community(cur, old_id, new_cid))
            cur.execute(
                "SELECT COUNT(*) FROM posts WHERE LOWER(TRIM(COALESCE(primary_community_id, ''))) = ? "
                "OR LOWER(TRIM(COALESCE(context_community_id, ''))) = ?",
                (name.lower(), name.lower()),
            )
            self.assertEqual(cur.fetchone()[0], 0)
        finally:
            conn.close()
        st_detail, detail_body = self._req(f"/api/community/detail?id={quote(new_cid, safe='')}", "GET", new_owner_tok)
        self.assertEqual(st_detail, 200, detail_body)

    def test_24_ambiguous_legacy_name_reference_is_preserved_conservatively(self):
        suffix = secrets.token_hex(3)
        name = f"P2 Ambiguous Name {suffix}"
        owner, owner_tok = self._user(f"p2_amb_owner_{suffix}")
        cid_a = self._community(name, owner)
        self._member(cid_a, owner, role="owner")
        # Another community's canonical ID matches the normalized name, making
        # that legacy name key ambiguous without relying on duplicate names.
        cid_b = name.strip().lower()
        self._exec(
            "INSERT INTO communities (id, name, type, creator_id, visibility, status, moderation_status, members_count) "
            "VALUES (?, ?, 'Interest', ?, 'public', 'active', 'active', 1)",
            (cid_b, f"Other {suffix}", owner),
        )
        ambiguous_post = f"post_p2_amb_{suffix}"
        self._exec(
            "INSERT INTO posts (id, user_id, author_handle, author_name, main_img, pip_img, caption, campus, circle, "
            "is_private, moderation_status, created_at, primary_community_id, context_community_id) "
            "VALUES (?, ?, ?, ?, 'https://example.test/m.jpg', 'https://example.test/p.jpg', 'ambiguous', ?, 'community', "
            "0, 'active', ?, ?, '')",
            (ambiguous_post, owner, owner.lower(), owner.title(), name, self._now, name),
        )
        status, body = self._delete(owner_tok, cid_a, name)
        self.assertEqual(status, 200, body)
        # Duplicate name is ambiguous; do not destroy content that may belong to the other community.
        self.assertEqual(self._all("SELECT COUNT(*) FROM posts WHERE id = ?", (ambiguous_post,)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (cid_b,)), [(1,)])

    # --- 25 notification exact-target and similar-name regressions --------
    def test_25_notification_cleanup_uses_exact_targets_and_preserves_similar_names(self):
        fx = self._seed_rich_community("notif_exact")
        other_name = fx["name"] + " Club"
        other_owner, other_tok = self._user(f"p2_notif_other_{fx['suffix']}")
        other_cid = self._community(other_name, other_owner)
        self._member(other_cid, other_owner, role="owner")
        other_code, other_invite = self._invite(other_cid, other_owner)

        other_ids = {"approved": f"notif_p2_oapp_{fx['suffix']}", "joined": f"notif_p2_ojoin_{fx['suffix']}",
                     "invite": f"notif_p2_oinv_{fx['suffix']}", "target": f"notif_p2_otgt_{fx['suffix']}"}
        self._exec(
            "INSERT INTO notifications (id, user_id, title, body, type, is_read, created_at) VALUES (?, ?, 'Join', ?, 'community', 0, ?)",
            (other_ids["approved"], other_owner, f"Your request to join {other_name} has been approved!", self._now),
        )
        self._exec(
            "INSERT INTO notifications (id, user_id, title, body, type, is_read, created_at) VALUES (?, ?, 'Member', ?, 'moment', 0, ?)",
            (other_ids["joined"], other_owner, f"Someone joined {other_name} through your invite.", self._now),
        )
        self._exec(
            "INSERT INTO notifications (id, user_id, title, body, type, is_read, created_at) VALUES (?, ?, 'Invite', ?, 'community_invite', 0, ?)",
            (other_ids["invite"], other_owner, f"@x invited you to join {other_name}. Code: {other_code}", self._now),
        )
        self._exec(
            "INSERT INTO notifications (id, user_id, title, body, type, is_read, target_id, created_at) "
            "VALUES (?, ?, 'C', 'body', 'community', 0, ?, ?)",
            (other_ids["target"], other_owner, other_cid, self._now),
        )

        cluster_id = f"cls_p2_nx_{fx['suffix']}"
        self._exec(
            "INSERT INTO moment_clusters (id, originator_moment_id, originator_user_id, community_id, status, created_at) "
            "VALUES (?, ?, ?, ?, 'active', ?)",
            (cluster_id, fx["post_id"], fx["owner"], fx["cid"], self._now),
        )
        deleted_ids = {k: f"notif_p2_del_{k}_{fx['suffix']}" for k in (
            "reaction", "target", "approved", "joined", "invite", "cluster")}
        self._exec(
            "INSERT INTO notifications (id, user_id, title, body, type, is_read, target_id, created_at) "
            "VALUES (?, ?, 'Reaction', '@x reacted', 'reaction', 0, ?, ?)",
            (deleted_ids["reaction"], fx["owner"], fx["post_id"], self._now),
        )
        self._exec(
            "INSERT INTO notifications (id, user_id, title, body, type, is_read, target_id, created_at) "
            "VALUES (?, ?, 'Community', 'legacy target', 'moment', 0, ?, ?)",
            (deleted_ids["target"], fx["owner"], fx["cid"], self._now),
        )
        self._exec(
            "INSERT INTO notifications (id, user_id, title, body, type, is_read, created_at) VALUES (?, ?, 'Join', ?, 'community', 0, ?)",
            (deleted_ids["approved"], fx["owner"], f"Your request to join {fx['name']} has been approved!", self._now),
        )
        self._exec(
            "INSERT INTO notifications (id, user_id, title, body, type, is_read, created_at) VALUES (?, ?, 'Member', ?, 'moment', 0, ?)",
            (deleted_ids["joined"], fx["owner"], f"Someone joined {fx['name']} through your invite.", self._now),
        )
        self._exec(
            "INSERT INTO notifications (id, user_id, title, body, type, is_read, created_at) VALUES (?, ?, 'Invite', ?, 'community_invite', 0, ?)",
            (deleted_ids["invite"], fx["owner"], f"@x invited you to join {fx['name']}. Code: {fx['invite_code']}", self._now),
        )
        self._exec(
            "INSERT INTO notifications (id, user_id, title, body, type, is_read, target_id, created_at) "
            "VALUES (?, ?, 'Perspective', 'body', 'cluster_perspective', 0, ?, ?)",
            (deleted_ids["cluster"], fx["owner"], cluster_id, self._now),
        )

        status, body = self._delete(fx["owner_tok"], fx["cid"], fx["name"])
        self.assertEqual(status, 200, body)
        for key, nid in deleted_ids.items():
            self.assertEqual(self._all("SELECT COUNT(*) FROM notifications WHERE id = ?", (nid,)), [(0,)], key)
        for key, nid in other_ids.items():
            self.assertEqual(self._all("SELECT COUNT(*) FROM notifications WHERE id = ?", (nid,)), [(1,)], key)
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (other_cid,)), [(1,)])

    # --- 26 migration table list and copy coverage ------------------------
    def test_26_migration_includes_deletion_history_tables_and_preserves_rows(self):
        import migrate_sqlite_to_postgres as mig
        for tbl in ("deleted_communities", "deleted_community_invites", "deleted_community_invite_events"):
            self.assertIn(tbl, mig.KANDID_TABLES)
        suffix = secrets.token_hex(3)
        src_path = os.path.join(self._tmpdir, "migration_src.db")
        src = sqlite3.connect(src_path)
        try:
            src.execute(
                "CREATE TABLE deleted_communities (id TEXT PRIMARY KEY, name TEXT NOT NULL, normalized_name TEXT DEFAULT '', "
                "type TEXT DEFAULT '', description TEXT DEFAULT '', city TEXT DEFAULT '', location_context TEXT DEFAULT '', "
                "creator_id TEXT DEFAULT '', creator_handle TEXT DEFAULT '', icon TEXT DEFAULT '', visibility TEXT DEFAULT '', "
                "members_count INTEGER DEFAULT 0, status TEXT DEFAULT '', moderation_status TEXT DEFAULT '', "
                "deleted_by_user_id TEXT DEFAULT '', deleted_by_handle TEXT DEFAULT '', deleted_by_role TEXT DEFAULT '', "
                "deletion_reason TEXT DEFAULT '', snapshot_json TEXT DEFAULT '{}', deleted_at TEXT NOT NULL)"
            )
            src.execute(
                "CREATE TABLE deleted_community_invites (id TEXT PRIMARY KEY, deleted_community_id TEXT NOT NULL, "
                "invite_code TEXT DEFAULT '', inviter_user_id TEXT DEFAULT '', community_id TEXT DEFAULT '', "
                "drop_id TEXT DEFAULT '', moment_id TEXT DEFAULT '', cluster_id TEXT DEFAULT '', invite_type TEXT DEFAULT '', "
                "created_at TEXT DEFAULT '', expires_at TEXT DEFAULT '', accepted_count INTEGER DEFAULT 0, "
                "max_uses INTEGER DEFAULT 0, status TEXT DEFAULT '', archived_at TEXT NOT NULL)"
            )
            src.execute(
                "CREATE TABLE deleted_community_invite_events (id TEXT PRIMARY KEY, deleted_community_id TEXT NOT NULL, "
                "invite_id TEXT DEFAULT '', invite_code TEXT DEFAULT '', event_type TEXT DEFAULT '', user_id TEXT DEFAULT '', "
                "created_at TEXT DEFAULT '', archived_at TEXT NOT NULL)"
            )
            tomb_id = f"comm_mig_{suffix}"
            inv_id = f"inv_mig_{suffix}"
            evt_id = f"ievt_mig_{suffix}"
            src.execute(
                "INSERT INTO deleted_communities (id, name, normalized_name, deleted_at) VALUES (?, ?, ?, ?)",
                (tomb_id, f"M {suffix}", f"m {suffix}", self._now),
            )
            src.execute(
                "INSERT INTO deleted_community_invites (id, deleted_community_id, invite_code, archived_at) VALUES (?, ?, ?, ?)",
                (inv_id, tomb_id, f"INV{suffix.upper()}", self._now),
            )
            src.execute(
                "INSERT INTO deleted_community_invite_events (id, deleted_community_id, invite_id, invite_code, archived_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (evt_id, tomb_id, inv_id, f"INV{suffix.upper()}", self._now),
            )
            src.commit()
        finally:
            src.close()

        if IS_PG:
            self._exec("DELETE FROM deleted_community_invite_events")
            self._exec("DELETE FROM deleted_community_invites")
            self._exec("DELETE FROM deleted_communities")
            self.assertTrue(mig.migrate_database(sqlite_path=src_path, target_pg_url=os.environ["KANDID_AUDIT_PG_DSN"], dry_run=False))
            self.assertEqual(self._all("SELECT COUNT(*) FROM deleted_communities WHERE id = ?", (tomb_id,)), [(1,)])
            self.assertEqual(self._all("SELECT COUNT(*) FROM deleted_community_invites WHERE id = ?", (inv_id,)), [(1,)])
            self.assertEqual(self._all("SELECT COUNT(*) FROM deleted_community_invite_events WHERE id = ?", (evt_id,)), [(1,)])
        else:
            self.assertTrue(mig.migrate_database(sqlite_path=src_path, dry_run=True))

    # --- 27 existing database schema upgrade -----------------------------
    def test_27_existing_database_upgrade_recreates_deletion_schema(self):
        fx = self._setup_community("upgrade")
        self._exec("DROP TABLE deleted_community_invite_events")
        self._exec("DROP TABLE deleted_community_invites")
        self._exec("DROP TABLE deleted_communities")
        server.init_db()
        conn = server.get_db()
        try:
            cur = conn.cursor()
            for table in ("deleted_communities", "deleted_community_invites", "deleted_community_invite_events"):
                cur.execute(f"SELECT COUNT(*) FROM {table}")
                cur.fetchone()
            idx_names = (
                "idx_deleted_comm_norm", "idx_deleted_comm_deleted_at",
                "idx_deleted_comm_inv_comm", "idx_deleted_comm_ievt_comm",
            )
            if IS_PG:
                cur.execute(
                    "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() "
                    "AND indexname IN (?, ?, ?, ?)", idx_names
                )
                found = {r[0] for r in cur.fetchall()}
            else:
                cur.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' AND name IN (?, ?, ?, ?)", idx_names
                )
                found = {r[0] for r in cur.fetchall()}
            self.assertEqual(found, set(idx_names))
        finally:
            conn.close()
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (fx["cid"],)), [(1,)])

    # --- 28 platform-admin 2FA policy ------------------------------------
    def test_28_platform_admin_deletion_applies_existing_2fa_policy(self):
        fx = self._setup_community("adm2fa")
        no2fa_admin, no2fa_tok = self._user(f"p2_adm_no2fa_{fx['suffix']}", role="admin")
        status, body = self._delete(no2fa_tok, fx["cid"], fx["name"])
        self.assertEqual(status, 403, body)
        self.assertTrue(body.get("requires_2fa_setup"), body)
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (fx["cid"],)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM deleted_communities WHERE id = ?", (fx["cid"],)), [(0,)])

        ok_admin, ok_tok = self._admin(f"p2_adm_2fa_{fx['suffix']}")
        status2, body2 = self._delete(ok_tok, fx["cid"], fx["name"])
        self.assertEqual(status2, 200, body2)
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (no2fa_admin,)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM users WHERE id = ?", (ok_admin,)), [(1,)])

    # --- helper for injected retryable DB errors -------------------------
    class _RetryableDbError(Exception):
        pgcode = "40001"

    def test_29_concurrent_role_and_account_status_changes_are_rejected(self):
        # Founder role change during a retried deletion attempt must be denied.
        fx = self._setup_community("rolechange")
        cid = fx["cid"]
        upload_actor = fx["owner"]
        delete_ids_orig = server._delete_ids_in
        lock_orig = server._lock_user_rows
        state = {"fail_once": True, "lock_calls": 0}

        def fail_delete_ids(cursor, table, column, ids, chunk_size=400):
            if state["fail_once"] and table == "community_invite_events":
                state["fail_once"] = False
                raise self._RetryableDbError("simulated transient conflict")
            return delete_ids_orig(cursor, table, column, ids, chunk_size=chunk_size)

        def lock_and_promote(conn, cursor, user_ids):
            state["lock_calls"] += 1
            if state["lock_calls"] == 2 and upload_actor in [str(u) for u in user_ids]:
                cursor.execute("UPDATE users SET role = 'founder' WHERE id = ?", (upload_actor,))
            return lock_orig(conn, cursor, user_ids)

        with patch.object(server, "_delete_ids_in", side_effect=fail_delete_ids), \
             patch.object(server, "_lock_user_rows", side_effect=lock_and_promote):
            status, body = self._delete(fx["owner_tok"], cid, fx["name"])
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "FOUNDER_FORBIDDEN")
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (cid,)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM deleted_communities WHERE id = ?", (cid,)), [(0,)])

        # Account suspension change during a retried attempt must also be denied.
        fx2 = self._setup_community("statuschange")
        cid2 = fx2["cid"]
        actor2 = fx2["owner"]
        state2 = {"fail_once": True, "lock_calls": 0}

        def fail_delete_ids2(cursor, table, column, ids, chunk_size=400):
            if state2["fail_once"] and table == "community_invite_events":
                state2["fail_once"] = False
                raise self._RetryableDbError("simulated transient conflict")
            return delete_ids_orig(cursor, table, column, ids, chunk_size=chunk_size)

        def lock_and_suspend(conn, cursor, user_ids):
            state2["lock_calls"] += 1
            if state2["lock_calls"] == 2 and actor2 in [str(u) for u in user_ids]:
                cursor.execute("UPDATE users SET account_status = 'suspended' WHERE id = ?", (actor2,))
            return lock_orig(conn, cursor, user_ids)

        with patch.object(server, "_delete_ids_in", side_effect=fail_delete_ids2), \
             patch.object(server, "_lock_user_rows", side_effect=lock_and_suspend):
            status2, body2 = self._delete(fx2["owner_tok"], cid2, fx2["name"])
        self.assertEqual(status2, 403, body2)
        self.assertEqual(body2.get("code"), "ACCOUNT_RESTRICTED")
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (cid2,)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM deleted_communities WHERE id = ?", (cid2,)), [(0,)])

    @unittest.skipUnless(IS_PG, "requires disposable PostgreSQL 16")
    def test_30_postgres_retry_success_exhaustion_and_permanent_error(self):
        # Successful retry: fail once inside the transaction, retry whole tx.
        fx = self._setup_community("retry_ok")
        orig_exec = server.PostgresCursorWrapper.execute
        state = {"attempts": 0}

        def fail_first_tombstone(cur_self, sql, params=None):
            if "INSERT INTO deleted_communities" in str(sql):
                state["attempts"] += 1
                if state["attempts"] == 1:
                    raise self._RetryableDbError("40P01 simulated deadlock")
            return orig_exec(cur_self, sql, params)

        with patch.object(server.PostgresCursorWrapper, "execute", fail_first_tombstone):
            status, body = self._delete(fx["owner_tok"], fx["cid"], fx["name"])
        self.assertEqual(status, 200, body)
        self.assertEqual(state["attempts"], 2)
        self.assertEqual(self._all("SELECT COUNT(*) FROM deleted_communities WHERE id = ?", (fx["cid"],)), [(1,)])
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM moderation_audit_log WHERE community_id = ? AND action = 'delete_community'", (fx["cid"],)),
            [(1,)],
        )
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM admin_audit_log WHERE target_type = 'community' AND target_id = ? AND action = 'community_deleted'", (fx["cid"],)),
            [(1,)],
        )

        # Retry exhaustion: bounded attempts, no partial state or side effects.
        fx2 = self._setup_community("retry_exhaust")
        _, inv2_id = self._invite(fx2["cid"], fx2["owner"])
        state2 = {"attempts": 0}

        def always_fail_tombstone(cur_self, sql, params=None):
            if "INSERT INTO deleted_communities" in str(sql):
                state2["attempts"] += 1
                raise self._RetryableDbError("40001 simulated serialization failure")
            return orig_exec(cur_self, sql, params)

        with patch.object(server.PostgresCursorWrapper, "execute", always_fail_tombstone):
            status2, body2 = self._delete(fx2["owner_tok"], fx2["cid"], fx2["name"])
        self.assertEqual(status2, 503, body2)
        self.assertEqual(body2.get("code"), "COMMUNITY_DELETION_RETRY_EXHAUSTED")
        self.assertEqual(state2["attempts"], 6)
        self.assertEqual(self._all("SELECT COUNT(*) FROM communities WHERE id = ?", (fx2["cid"],)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM deleted_communities WHERE id = ?", (fx2["cid"],)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_invites WHERE id = ?", (inv2_id,)), [(1,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM moderation_audit_log WHERE community_id = ? AND action = 'delete_community'", (fx2["cid"],)), [(0,)])

        # Permanent integrity error must not be retried.
        fx3 = self._setup_community("retry_perm")
        state3 = {"attempts": 0}

        class _PermanentError(Exception):
            pgcode = "23505"

        def permanent_fail(cur_self, sql, params=None):
            if "INSERT INTO deleted_communities" in str(sql):
                state3["attempts"] += 1
                raise _PermanentError("duplicate key")
            return orig_exec(cur_self, sql, params)

        with patch.object(server.PostgresCursorWrapper, "execute", permanent_fail):
            status3, body3 = self._delete(fx3["owner_tok"], fx3["cid"], fx3["name"])
        self.assertEqual(status3, 500, body3)
        self.assertEqual(state3["attempts"], 1)
        self.assertEqual(self._all("SELECT COUNT(*) FROM deleted_communities WHERE id = ?", (fx3["cid"],)), [(0,)])

    # --- 31 real PostgreSQL chat send vs deletion race -------------------
    def _run_custom_race(self, first_call, install_pause, second_call):
        paused = threading.Event()
        release = threading.Event()
        restore = install_pause(paused, release)
        second_active = {"on": False}
        second_pids = set()
        orig_get_db = server.get_db

        def watched_get_db(*args, **kwargs):
            is_second = second_active["on"]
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
        first_thread = second_thread = None
        first_out = {}
        second_out = {}
        try:
            first_thread, first_out = self._start_call(first_call)
            self.assertTrue(paused.wait(30), "first call did not reach pause point")

            def second_marked():
                second_active["on"] = True
                return second_call()

            second_thread, second_out = self._start_call(second_marked)
            if IS_PG:
                self.assertTrue(self._wait_for_pg_lock_wait(second_thread, second_pids, timeout=20.0),
                                "second call did not block on a real PostgreSQL lock")
            else:
                time.sleep(0.1)
            release.set()
            first_thread.join(timeout=30)
            second_thread.join(timeout=30)
            self.assertFalse(first_thread.is_alive(), "first call did not finish")
            self.assertFalse(second_thread.is_alive(), "second call did not finish")
        finally:
            release.set()
            restore()
            server.get_db = orig_get_db
            if first_thread is not None:
                first_thread.join(timeout=30)
            if second_thread is not None:
                second_thread.join(timeout=30)
        return self._result(first_out), self._result(second_out)

    @unittest.skipUnless(IS_PG, "requires disposable PostgreSQL 16")
    def test_31_postgres_chat_send_blocks_on_deletion_and_cannot_use_stale_moment(self):
        fx = self._setup_community("chatrace_del")
        cid = fx["cid"]
        post_id = f"post_p2_chatrace_{fx['suffix']}"
        self._post(post_id, fx["owner"], cid, campus=fx["name"])
        sender, sender_tok = fx["member"], fx["member_tok"]
        receiver = fx["owner"]
        pair = sorted([sender, receiver])
        conv_id = f"conv_{pair[0]}:{pair[1]}"
        att_existing = "att_" + secrets.token_hex(8)
        self._chat_attachment(att_existing, sender, conversation_id=conv_id)
        existing_msg = f"msg_p2_cr_existing_{fx['suffix']}"
        self._exec(
            "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type, moment_id, media_url) "
            "VALUES (?, ?, ?, 'existing shared', ?, 'moment', ?, ?)",
            (existing_msg, sender, receiver, self._now, post_id, f"/api/chat/attachments/{att_existing}"),
        )
        att_new = "att_" + secrets.token_hex(8)
        self._chat_attachment(att_new, sender, conversation_id=conv_id)

        orig_delete_ids = server._delete_ids_in
        state = {"paused": False}

        def install_pause(paused, release):
            def paused_delete_ids(cursor, table, column, ids, chunk_size=400):
                if table == "posts" and not state["paused"]:
                    state["paused"] = True
                    paused.set()
                    if not release.wait(30):
                        raise RuntimeError("pause release timed out")
                return orig_delete_ids(cursor, table, column, ids, chunk_size=chunk_size)

            p = patch.object(server, "_delete_ids_in", side_effect=paused_delete_ids)
            p.start()
            return p.stop

        def send_call():
            return self._req(
                "/api/chat/send", "POST", sender_tok,
                {"receiverId": receiver, "content": "racing send", "message_type": "moment",
                 "moment_id": post_id, "media_url": f"/api/chat/attachments/{att_new}"},
            )

        with patch.object(server, "_process_chat_attachment_cleanup_queue", return_value={"processed": 0}), \
             patch.object(server, "_process_room_attachment_cleanup_queue", return_value={"processed": 0}):
            del_res, send_res = self._run_custom_race(
                lambda: self._delete(fx["owner_tok"], cid, fx["name"]), install_pause, send_call
            )
        self.assertTrue(state["paused"])
        self.assertEqual(del_res[0], 200, del_res)
        self.assertEqual(send_res[0], 404, send_res)
        self.assertEqual(self._all("SELECT COUNT(*) FROM posts WHERE id = ?", (post_id,)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM messages WHERE moment_id = ?", (post_id,)), [(0,)])
        existing = self._all("SELECT content, moment_id, media_url FROM messages WHERE id = ?", (existing_msg,))
        self.assertEqual(existing, [("existing shared", None, None)])
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM chat_attachment_cleanup_queue WHERE att_id = ?", (att_existing,)), [(1,)]
        )

    @unittest.skipUnless(IS_PG, "requires disposable PostgreSQL 16")
    def test_32_postgres_chat_send_first_is_serialized_and_attachment_cleanup_not_missed(self):
        fx = self._setup_community("chatrace_send")
        cid = fx["cid"]
        post_id = f"post_p2_chatrace_send_{fx['suffix']}"
        self._post(post_id, fx["owner"], cid, campus=fx["name"])
        sender, sender_tok = fx["member"], fx["member_tok"]
        receiver = fx["owner"]
        pair = sorted([sender, receiver])
        conv_id = f"conv_{pair[0]}:{pair[1]}"
        att_id = "att_" + secrets.token_hex(8)
        self._chat_attachment(att_id, sender, conversation_id=conv_id)
        orig_exec = server.PostgresCursorWrapper.execute
        state = {"paused": False}

        def install_pause(paused, release):
            def paused_insert(cur_self, sql, params=None):
                if "INSERT INTO messages" in str(sql) and not state["paused"]:
                    state["paused"] = True
                    paused.set()
                    if not release.wait(30):
                        raise RuntimeError("pause release timed out")
                return orig_exec(cur_self, sql, params)

            p = patch.object(server.PostgresCursorWrapper, "execute", paused_insert)
            p.start()
            return p.stop

        def send_call():
            return self._req(
                "/api/chat/send", "POST", sender_tok,
                {"receiverId": receiver, "content": "send first", "message_type": "moment",
                 "moment_id": post_id, "media_url": f"/api/chat/attachments/{att_id}"},
            )

        with patch.object(server, "_process_chat_attachment_cleanup_queue", return_value={"processed": 0}), \
             patch.object(server, "_process_room_attachment_cleanup_queue", return_value={"processed": 0}):
            send_res, del_res = self._run_custom_race(
                send_call, install_pause, lambda: self._delete(fx["owner_tok"], cid, fx["name"])
            )
        self.assertTrue(state["paused"])
        self.assertEqual(send_res[0], 201, send_res)
        self.assertEqual(del_res[0], 200, del_res)
        msg_id = send_res[1]["message"]["id"]
        row = self._all("SELECT content, moment_id, media_url FROM messages WHERE id = ?", (msg_id,))
        self.assertEqual(row, [("send first", None, None)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM posts WHERE id = ?", (post_id,)), [(0,)])
        self.assertEqual(
            self._all("SELECT COUNT(*) FROM chat_attachment_cleanup_queue WHERE att_id = ?", (att_id,)), [(1,)]
        )

    # --- 33 real PostgreSQL invite event vs deletion race ----------------
    @unittest.skipUnless(IS_PG, "requires disposable PostgreSQL 16")
    def test_33_postgres_invite_event_blocks_on_deletion_and_deleted_invite_rejects_event(self):
        fx = self._seed_rich_community("invrace_del")
        cid = fx["cid"]

        def event_call():
            return self._req(
                "/api/invite/event", "POST", fx["owner_tok"],
                {"invite_code": fx["invite_code"], "event_type": "opened"},
            )

        del_res, evt_res = self._run_ordered_race(
            lambda: self._delete(fx["owner_tok"], cid, fx["name"]),
            "_lock_community_rows", event_call,
        )
        self.assertEqual(del_res[0], 200, del_res)
        self.assertEqual(evt_res[0], 404, evt_res)
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_invite_events WHERE invite_id = ?", (fx["invite_id"],)), [(0,)])
        archived = self._all(
            "SELECT event_type FROM deleted_community_invite_events WHERE invite_id = ? ORDER BY created_at, id",
            (fx["invite_id"],),
        )
        self.assertEqual(archived, [("created",)])

    @unittest.skipUnless(IS_PG, "requires disposable PostgreSQL 16")
    def test_34_postgres_invite_event_committed_before_deletion_is_archived(self):
        fx = self._setup_community("invrace_evt")
        cid = fx["cid"]
        code, invite_id = self._invite(cid, fx["owner"])
        self._exec(
            "INSERT INTO community_invite_events (id, invite_id, invite_code, event_type, user_id, created_at) "
            "VALUES (?, ?, ?, 'created', ?, ?)",
            (f"ievt_p2_evt_first_{fx['suffix']}", invite_id, code, fx["owner"], self._now),
        )
        orig_insert = server._insert_invite_event_strict
        state = {"paused": False}

        def install_pause(paused, release):
            def paused_insert(cursor, invite_id_arg, invite_code_arg, event_type, user_id=""):
                if not state["paused"]:
                    state["paused"] = True
                    paused.set()
                    if not release.wait(30):
                        raise RuntimeError("pause release timed out")
                return orig_insert(cursor, invite_id_arg, invite_code_arg, event_type, user_id)

            p = patch.object(server, "_insert_invite_event_strict", side_effect=paused_insert)
            p.start()
            return p.stop

        def event_call():
            return self._req(
                "/api/invite/event", "POST", fx["owner_tok"],
                {"invite_code": code, "event_type": "opened"},
            )

        evt_res, del_res = self._run_custom_race(
            event_call, install_pause,
            lambda: self._delete(fx["owner_tok"], cid, fx["name"]),
        )
        self.assertTrue(state["paused"])
        self.assertEqual(evt_res[0], 200, evt_res)
        self.assertEqual(del_res[0], 200, del_res)
        self.assertEqual(self._all("SELECT COUNT(*) FROM community_invite_events WHERE invite_id = ?", (invite_id,)), [(0,)])
        archived = self._all(
            "SELECT event_type FROM deleted_community_invite_events WHERE invite_id = ? ORDER BY event_type",
            (invite_id,),
        )
        self.assertEqual(sorted(r[0] for r in archived), ["created", "opened"])

    # --- 35-37 capture cleanup and sorted multi-community locks -----------
    @staticmethod
    def _png_data_url():
        ihdr_data = struct.pack(">II", 16, 16) + b"\x08\x02\x00\x00\x00"
        chunk = b"IHDR" + ihdr_data
        png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr_data)) + chunk + b"\x00\x00\x00\x00"
        return "data:image/png;base64," + base64.b64encode(png).decode("ascii")

    @staticmethod
    def _audio_data_url():
        return "data:audio/webm;base64," + base64.b64encode(b"\x1aE\xdf\xa3" + b"\x00" * 32).decode("ascii")

    def _uploaded_files(self):
        uploads_dir = os.path.join(self._tmpdir, "uploads")
        if not os.path.isdir(uploads_dir):
            return []
        return [f for f in os.listdir(uploads_dir) if not f.startswith(".")]

    def test_35_capture_uploaded_media_is_cleaned_when_deletion_wins(self):
        fx = self._setup_community("capclean_del")
        cid = fx["cid"]
        payload = {
            "caption": "cleanup race", "community_id": cid, "primary_community_id": cid,
            "mainImg": self._png_data_url(), "pipImg": self._png_data_url(),
            "audioData": self._audio_data_url(),
        }

        def capture_call():
            return self._req("/api/moments/capture", "POST", fx["owner_tok"], payload)

        del_res, cap_res = self._run_ordered_race(
            lambda: self._delete(fx["owner_tok"], cid, fx["name"]),
            "_lock_community_rows", capture_call,
        )
        self.assertEqual(del_res[0], 200, del_res)
        self.assertIn(cap_res[0], (403, 404), cap_res)
        self.assertEqual(self._uploaded_files(), [])

    def test_36_capture_uploaded_media_is_cleaned_when_community_closed_or_archived(self):
        for status_value, mod_value in (("closed", "active"), ("active", "archived")):
            with self.subTest(status=status_value, moderation_status=mod_value):
                fx = self._setup_community(f"capclean_{status_value}_{mod_value}")
                cid = fx["cid"]
                payload = {
                    "caption": "closed cleanup", "community_id": cid, "primary_community_id": cid,
                    "mainImg": self._png_data_url(), "pipImg": self._png_data_url(),
                    "audioData": self._audio_data_url(),
                }
                orig_lock = server._lock_user_rows
                mutated = {"done": False}

                def close_on_lock(conn, cursor, user_ids):
                    if not mutated["done"]:
                        mutated["done"] = True
                        cursor.execute(
                            "UPDATE communities SET status = ?, moderation_status = ? WHERE id = ?",
                            (status_value, mod_value, cid),
                        )
                    return orig_lock(conn, cursor, user_ids)

                with patch.object(server, "_lock_user_rows", side_effect=close_on_lock):
                    st_cap, cap_body = self._req("/api/moments/capture", "POST", fx["owner_tok"], payload)
                self.assertEqual(st_cap, 403, cap_body)
                self.assertEqual(cap_body.get("code"), "COMMUNITY_CLOSED")
                self.assertEqual(self._uploaded_files(), [])
                self.assertEqual(
                    self._all("SELECT status, moderation_status FROM communities WHERE id = ?", (cid,)),
                    [("active", "active")],
                )

    # --- 38-39 historical lookup authorization ---------------------------
    def _deleted_fixture(self, label):
        fx = self._seed_rich_community(label)
        status, body = self._delete(fx["owner_tok"], fx["cid"], fx["name"])
        self.assertEqual(status, 200, body)
        return fx

    def _assert_no_history_data(self, body, cid, name):
        if isinstance(body, dict):
            for key in (
                "deleted_community", "deleted_communities", "invite_history",
                "invite_event_history", "reports", "moderation_audit", "admin_audit",
            ):
                self.assertNotIn(key, body)
        text = json.dumps(body, default=str)
        self.assertNotIn(cid, text)
        self.assertNotIn(name, text)

    def _admin_session_token(self, uid, token):
        self._exec(
            "INSERT INTO admin_sessions (id, admin_id, admin_handle, token, sudo_expires_at, expires_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("asess_" + token, uid, uid.lower(), token,
             "2099-01-01T00:00:00Z", "2099-01-01T00:00:00Z", self._now),
        )
        return token

    def test_38_historical_lookup_enforces_admin_2fa_and_account_status(self):
        fx = self._deleted_fixture("lookup_authz")
        cid, name = fx["cid"], fx["name"]
        path = f"/api/admin/communities/deleted?id={quote(cid, safe='')}"

        no2fa, no2fa_session = self._user("lookup_no2fa", role="admin")
        no2fa_adm = self._admin_session_token(no2fa, "adm_" + no2fa)
        for label, tok in (("ordinary_session_token", no2fa_session), ("admin_session_token", no2fa_adm)):
            st, body = self._req(path, "GET", tok)
            self.assertEqual(st, 403, (label, body))
            self.assertTrue(body.get("requires_2fa_setup"), (label, body))
            self._assert_no_history_data(body, cid, name)
            st_list, list_body = self._req("/api/admin/communities/deleted", "GET", tok)
            self.assertEqual(st_list, 403, (label, list_body))
            self._assert_no_history_data(list_body, cid, name)
        # Parity with the established admin overview surface.
        st_ov, body_ov = self._req("/api/admin/overview", "GET", no2fa_adm)
        self.assertEqual(st_ov, 403, body_ov)
        self.assertTrue(body_ov.get("requires_2fa_setup"), body_ov)

        ok_admin, ok_adm = self._admin("lookup_2fa_ok")
        ok_session = "tok_" + ok_admin
        for label, tok in (("admin_session_token", ok_adm), ("ordinary_session_token", ok_session)):
            st, body = self._req(path, "GET", tok)
            self.assertEqual(st, 200, (label, body))
            self.assertEqual(body["deleted_community"]["id"], cid)
            self.assertTrue(body["invite_history"], (label, body))
            self.assertTrue(body["invite_event_history"], (label, body))
            self.assertTrue(any(r["id"] == fx["report_id"] for r in body["reports"]))
            self.assertTrue(any(a["id"] == fx["audit_id"] for a in body["moderation_audit"]))
            self.assertTrue(any(a["action"] == "community_deleted" for a in body["admin_audit"]))

        for label in ("suspended", "banned"):
            uid, session_tok = self._user("lookup_" + label, role="admin", account_status=label)
            self._exec("UPDATE users SET admin_totp_enabled = 1 WHERE id = ?", (uid,))
            adm_tok = self._admin_session_token(uid, "adm_" + uid)
            for tok_label, tok in (("ordinary_session_token", session_tok), ("admin_session_token", adm_tok)):
                st, body = self._req(path, "GET", tok)
                self.assertIn(st, (401, 403), (label, tok_label, body))
                self._assert_no_history_data(body, cid, name)

    def test_39_historical_lookup_denies_founder_moderator_and_ordinary_users(self):
        fx = self._deleted_fixture("lookup_roles")
        cid, name = fx["cid"], fx["name"]
        path = f"/api/admin/communities/deleted?id={quote(cid, safe='')}"

        founder, founder_adm = self._admin("lookup_founder2fa", role="founder")
        founder_session = "tok_" + founder
        for label, tok in (("founder_admin_session", founder_adm), ("founder_session", founder_session)):
            st, body = self._req(path, "GET", tok)
            self.assertEqual(st, 403, (label, body))
            self.assertEqual(body.get("code"), "FOUNDER_FORBIDDEN", (label, body))
            self._assert_no_history_data(body, cid, name)

        moderator, mod_tok = self._user("lookup_moderator", role="moderator")
        ordinary, ord_tok = self._user("lookup_ordinary")
        for label, tok in (("moderator", mod_tok), ("ordinary_user", ord_tok)):
            st, body = self._req(path, "GET", tok)
            self.assertEqual(st, 403, (label, body))
            self._assert_no_history_data(body, cid, name)
            st_list, list_body = self._req("/api/admin/communities/deleted", "GET", tok)
            self.assertEqual(st_list, 403, (label, list_body))
            self._assert_no_history_data(list_body, cid, name)

    # --- 40 PostgreSQL SQLSTATE classification ---------------------------
    def test_40_retryable_pg_tx_error_classification(self):
        import pg8000.dbapi as pg8000_dbapi
        try:
            from psycopg2 import errors as pg_errors
        except Exception:
            pg_errors = None

        class PgCodeError(Exception):
            def __init__(self, code):
                super().__init__("pg error")
                self.pgcode = code

        for code in ("40001", "40P01"):
            exc = pg8000_dbapi.DatabaseError({"S": "ERROR", "C": code, "M": "test"})
            self.assertTrue(server._is_retryable_pg_tx_error(exc), code)
        permanent = pg8000_dbapi.DatabaseError({"S": "ERROR", "C": "23505", "M": "unique violation"})
        self.assertFalse(server._is_retryable_pg_tx_error(permanent))

        self.assertTrue(server._is_retryable_pg_tx_error(PgCodeError("40001")))
        self.assertTrue(server._is_retryable_pg_tx_error(PgCodeError("40P01")))
        self.assertFalse(server._is_retryable_pg_tx_error(PgCodeError("23505")))
        if pg_errors is not None:
            self.assertTrue(server._is_retryable_pg_tx_error(pg_errors.SerializationFailure("serialization failure")))
            self.assertTrue(server._is_retryable_pg_tx_error(pg_errors.DeadlockDetected("deadlock detected")))
            self.assertFalse(server._is_retryable_pg_tx_error(pg_errors.UniqueViolation("duplicate key")))

        self.assertFalse(server._is_retryable_pg_tx_error(RuntimeError("unknown database error")))
        self.assertFalse(server._is_retryable_pg_tx_error(None))

        wrapped = RuntimeError("outer")
        wrapped.__cause__ = pg8000_dbapi.DatabaseError({"C": "40001"})
        self.assertTrue(server._is_retryable_pg_tx_error(wrapped))
        arbitrary = RuntimeError("outer")
        arbitrary.__cause__ = RuntimeError({"C": "40001"})
        self.assertFalse(server._is_retryable_pg_tx_error(arbitrary))

    # --- 41-43 capture failure cleanup and success preservation ----------
    def _install_failing_posts_insert_trigger(self):
        if IS_PG:
            self._exec(
                "CREATE OR REPLACE FUNCTION fail_capture_posts_insert() RETURNS trigger AS $$ "
                "BEGIN RAISE EXCEPTION 'forced capture insert failure'; END; $$ LANGUAGE plpgsql"
            )
            self._exec("DROP TRIGGER IF EXISTS fail_capture_posts_insert ON posts")
            self._exec(
                "CREATE TRIGGER fail_capture_posts_insert BEFORE INSERT ON posts "
                "FOR EACH ROW EXECUTE FUNCTION fail_capture_posts_insert()"
            )
        else:
            self._exec(
                "CREATE TRIGGER fail_capture_posts_insert BEFORE INSERT ON posts "
                "BEGIN SELECT RAISE(ABORT, 'forced capture insert failure'); END"
            )

    def _remove_failing_posts_insert_trigger(self):
        try:
            if IS_PG:
                self._exec("DROP TRIGGER IF EXISTS fail_capture_posts_insert ON posts")
                self._exec("DROP FUNCTION IF EXISTS fail_capture_posts_insert()")
            else:
                self._exec("DROP TRIGGER IF EXISTS fail_capture_posts_insert")
        except Exception:
            pass

    def test_41_capture_insert_failure_rolls_back_and_cleans_uploaded_media(self):
        suffix = secrets.token_hex(3)
        uid, tok = self._user(f"capfail_{suffix}")
        before_user = self._all("SELECT last_ip, last_city FROM users WHERE id = ?", (uid,))
        payload = {
            "caption": "insert failure cleanup",
            "mainImg": self._png_data_url(),
            "pipImg": self._png_data_url(),
        }
        self._install_failing_posts_insert_trigger()
        try:
            status, body = self._req("/api/moments/capture", "POST", tok, payload)
        finally:
            self._remove_failing_posts_insert_trigger()
        self.assertEqual(status, 500, body)
        self.assertEqual(body.get("error"), "Internal server error", body)
        self.assertEqual(self._uploaded_files(), [])
        self.assertEqual(self._all("SELECT COUNT(*) FROM posts WHERE user_id = ?", (uid,)), [(0,)])
        self.assertEqual(self._all("SELECT COUNT(*) FROM quest_progress WHERE user_id = ?", (uid,)), [(0,)])
        self.assertEqual(self._all("SELECT last_ip, last_city FROM users WHERE id = ?", (uid,)), before_user)

    def test_42_successful_capture_keeps_uploaded_media(self):
        suffix = secrets.token_hex(3)
        uid, tok = self._user(f"capok_{suffix}")
        payload = {
            "caption": "successful capture keeps media",
            "mainImg": self._png_data_url(),
            "pipImg": self._png_data_url(),
        }
        status, body = self._req("/api/moments/capture", "POST", tok, payload)
        self.assertEqual(status, 201, body)
        post_id = body["post"]["id"]
        files = self._uploaded_files()
        self.assertGreaterEqual(len(files), 2, files)
        self.assertEqual(self._all("SELECT COUNT(*) FROM posts WHERE id = ?", (post_id,)), [(1,)])
        main_img = body["post"]["main_img"]
        self.assertTrue(any(main_img.endswith(f) for f in files), (main_img, files))

    def _req_with_headers(self, path, method, token, body, extra_headers, timeout=20.0):
        s1, s2 = socket.socketpair()

        class DummyServer:
            pass

        def run_handler():
            try:
                server.KandidHandler(s1, ("127.0.0.1", 12345), DummyServer())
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
        for key, value in (extra_headers or {}).items():
            req += f"{key}: {value}\r\n"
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

    # --- 43 deletion audit IP uses the public-ingress helper ---
    def test_43_deletion_audit_ip_uses_cf_connecting_ip_in_render_mode_and_peer_fallback(self):
        headers = {
            "X-Forwarded-For": "1.1.1.1, 203.0.113.42, 10.0.0.9",
            "CF-Connecting-IP": "203.0.113.42",
        }
        with patch.dict(os.environ, {"KANDID_PUBLIC_INGRESS_MODE": server.RENDER_FREE_PUBLIC_INGRESS_MODE}, clear=False):
            fx = self._setup_community("auditip_trusted")
            payload = {"community_id": fx["cid"], "community_name": fx["name"], "confirmation": "DELETE"}
            status, body = self._req_with_headers(
                "/api/community/delete", "POST", fx["owner_tok"], payload, headers
            )
            self.assertEqual(status, 200, body)
            rows = self._all(
                "SELECT ip_address FROM admin_audit_log WHERE target_id = ? AND action = 'community_deleted'",
                (fx["cid"],),
            )
            self.assertEqual(rows, [("203.0.113.42",)])

        env = {
            k: v for k, v in os.environ.items()
            if k not in ("KANDID_TRUSTED_PROXY_CIDRS", "KANDID_PUBLIC_INGRESS_MODE")
        }
        with patch.dict(os.environ, env, clear=True):
            fx2 = self._setup_community("auditip_untrusted")
            payload2 = {"community_id": fx2["cid"], "community_name": fx2["name"], "confirmation": "DELETE"}
            status2, body2 = self._req_with_headers(
                "/api/community/delete", "POST", fx2["owner_tok"], payload2, headers
            )
            self.assertEqual(status2, 200, body2)
            rows2 = self._all(
                "SELECT ip_address FROM admin_audit_log WHERE target_id = ? AND action = 'community_deleted'",
                (fx2["cid"],),
            )
            self.assertEqual(rows2, [("127.0.0.1",)])

    def test_37_capture_acquires_multiple_community_locks_sorted(self):
        suffix = secrets.token_hex(3)
        owner, owner_tok = self._user(f"p2_caplock_{suffix}")
        cid_b = f"comm_p2_caplock_a_{suffix}"
        cid_a = f"comm_p2_caplock_z_{suffix}"
        for cid, name in ((cid_b, f"P2 Lock A {suffix}"), (cid_a, f"P2 Lock Z {suffix}")):
            self._exec(
                "INSERT INTO communities (id, name, type, city, description, creator_id, creator_handle, visibility, status, moderation_status, members_count) "
                "VALUES (?, ?, 'Campus', 'Lock City', 'lock order', ?, ?, 'public', 'active', 'active', 1)",
                (cid, name, owner, owner),
            )
            self._member(cid, owner, role="owner")
        origin_post = f"post_p2_caplock_{suffix}"
        self._post(origin_post, owner, cid_a, campus=f"P2 Lock Z {suffix}")
        cluster_id = f"cls_p2_caplock_{suffix}"
        self._exec(
            "INSERT INTO moment_clusters (id, originator_moment_id, originator_user_id, community_id, status, created_at) "
            "VALUES (?, ?, ?, ?, 'active', ?)",
            (cluster_id, origin_post, owner, cid_a, self._now),
        )
        orig_lock = server._lock_community_rows
        calls = []

        def spy_lock(conn, cursor, community_ids):
            calls.append([str(c) for c in (community_ids or [])])
            return orig_lock(conn, cursor, community_ids)

        payload = {
            "caption": "multi-lock", "community_id": cid_b, "primary_community_id": cid_b,
            "cluster_id": cluster_id,
            "mainImg": "/uploads/cap_lock_m.jpg", "pipImg": "/uploads/cap_lock_p.jpg",
        }
        with patch.object(server, "_lock_community_rows", side_effect=spy_lock):
            status, body = self._req("/api/moments/capture", "POST", owner_tok, payload)
        self.assertEqual(status, 201, body)
        multi_calls = [c for c in calls if set(c) == {cid_a, cid_b}]
        self.assertTrue(multi_calls, calls)
        self.assertTrue(all(c == sorted(c) for c in calls), calls)
        self.assertEqual(multi_calls[0], sorted([cid_a, cid_b]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
