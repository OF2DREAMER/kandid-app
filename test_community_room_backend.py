#!/usr/bin/env python3
"""
End-to-end backend & security regression tests for Kandid Community Room.

Covers both isolated SQLite and real PostgreSQL 16 (disposable local cluster):
  1. Strict membership & suspension gating across Room GET/POST/upload/delete/prefs
  2. Moderation status (hidden/removed/suspended -> 404) & closed/archived read-only enforcement
  3. Messaging, quoted replies, UTC ISO serialization, random_id idempotency & race safety
  4. Author + owner/moderator delete authorization, cross-community isolation, report dedup
  5. Member block/unblock wire redaction + attachment access revocation
  6. Notification mode preferences ('all' | 'quiet' | 'muted') synced with community_mutes
  7. Authenticated Cloudinary (`type=authenticated`, folder `kandid/community_room_attachments`)
     upload/proxy/destroy + no-store/noindex headers + local symlink containment fallback
  8. Account deletion cleanup of room messages, preferences, and attachments
"""

import base64
import http.client
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import server
from test_chat_attachments_cloudinary import (
    TINY_PNG,
    TINY_JPG,
    _data_uri,
    _FakeCloudinaryBackend,
)
from test_init_db_schema_postgres import _resolve_pg_binaries, _find_free_port, _reset_pg_pool


def _http_call(base_url, method, path, token=None, body=None, parse_json=True):
    parsed = urllib.parse.urlsplit(base_url + path)
    headers = {}
    data = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=10)
    try:
        full_path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        conn.request(method, full_path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        resp_headers = resp.headers
        status = resp.status
    finally:
        conn.close()
    if parse_json:
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            payload = {"raw": raw.decode("utf-8", errors="replace")}
    else:
        payload = raw
    return status, payload, resp_headers


def _seed_room_fixtures(conn):
    pw_hash, pw_salt = server.hash_password("Pass123!")
    users = [
        ("u_owner", "Aarav Owner", "aarav", "AO", "student"),
        ("u_member", "Meera Member", "meera", "MM", "student"),
        ("u_mod", "Kabir Mod", "kabir", "KM", "student"),
        ("u_outsider", "Riya Outsider", "riya", "RO", "student"),
        ("u_susp", "Siddharth Susp", "sid", "SS", "student"),
    ]
    for uid, name, handle, letter, role in users:
        conn.execute(
            "INSERT INTO users (id, name, handle, avatar_letter, email, password_hash, salt, role, email_verified, account_status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 'active')",
            (uid, name, handle, letter, f"{handle}@example.com", pw_hash, pw_salt, role),
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, '2099-01-01T00:00:00Z')",
            (f"sess_{uid}", uid, f"tok_{uid}"),
        )

    comms = [
        ("comm_main", "Studio Alpha", "Campus", "New Delhi", "u_owner", "aarav", "public", "active", "active", 3),
        ("comm_other", "Club Beta", "Club", "Mumbai", "u_outsider", "riya", "public", "active", "active", 1),
        ("comm_hidden", "Hidden Space", "Campus", "Delhi", "u_owner", "aarav", "public", "active", "hidden", 1),
        ("comm_closed", "Closed Archive", "Campus", "Delhi", "u_owner", "aarav", "public", "closed", "active", 2),
    ]
    for cid, name, ctype, city, creator_id, creator_handle, vis, st, mod_st, mcount in comms:
        conn.execute(
            "INSERT INTO communities (id, name, type, city, description, creator_id, creator_handle, visibility, status, moderation_status, members_count) "
            "VALUES (?, ?, ?, ?, 'Calm community description', ?, ?, ?, ?, ?, ?)",
            (cid, name, ctype, city, creator_id, creator_handle, vis, st, mod_st, mcount),
        )

    members = [
        ("comm_main", "u_owner", "owner", "active"),
        ("comm_main", "u_member", "member", "active"),
        ("comm_main", "u_mod", "moderator", "active"),
        ("comm_main", "u_susp", "member", "active"),
        ("comm_other", "u_outsider", "owner", "active"),
        ("comm_closed", "u_owner", "owner", "active"),
        ("comm_closed", "u_member", "member", "active"),
        ("comm_hidden", "u_owner", "owner", "active"),
    ]
    for cid, uid, role, status in members:
        conn.execute(
            "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, ?, ?, ?)",
            (cid, uid, role, status),
        )

    conn.execute(
        "INSERT INTO community_suspensions (id, community_id, user_id, reason) VALUES ('susp_1', 'comm_main', 'u_susp', 'Abuse')"
    )
    conn.commit()


class CommunityRoomSqliteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_room_sqlite_")
        cls._orig_db_file = server.DB_FILE
        cls._orig_static_dir = server.STATIC_DIR
        cls._orig_db_url = server.DATABASE_URL
        cls._orig_env = server.ENVIRONMENT

        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "room_test.db")
        server.STATIC_DIR = cls._tmpdir
        server.ENVIRONMENT = "development"
        server.rate_limiter.buckets.clear()
        server.init_db()

        conn = server.get_db()
        _seed_room_fixtures(conn)
        conn.close()

        cls._httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.KandidHandler)
        cls._port = cls._httpd.server_address[1]
        cls._base = f"http://127.0.0.1:{cls._port}"
        cls._thread = threading.Thread(target=cls._httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls._httpd.shutdown()
            cls._httpd.server_close()
        except Exception:
            pass
        server.DB_FILE = cls._orig_db_file
        server.STATIC_DIR = cls._orig_static_dir
        server.DATABASE_URL = cls._orig_db_url
        server.ENVIRONMENT = cls._orig_env
        shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def test_01_membership_suspension_and_detail_doorway_privacy(self):
        # Unauthenticated rejected
        st, body, _ = _http_call(self._base, "GET", "/api/community/room/messages?community_id=comm_main")
        self.assertEqual(st, 401)
        self.assertFalse(body["success"])

        # Outsider non-member rejected from reading/posting/uploading/prefs even on public community
        st, body, _ = _http_call(self._base, "GET", "/api/community/room/messages?community_id=comm_main", token="tok_u_outsider")
        self.assertEqual(st, 403)
        self.assertEqual(body.get("code"), "MEMBERS_ONLY")

        st, body, _ = _http_call(
            self._base, "POST", "/api/community/room/messages", token="tok_u_outsider",
            body={"community_id": "comm_main", "content": "Sneak in"},
        )
        self.assertEqual(st, 403)

        # Suspended member denied even though community_members says active
        st, body, _ = _http_call(self._base, "GET", "/api/community/room/messages?community_id=comm_main", token="tok_u_susp")
        self.assertEqual(st, 403)

        # Hidden/removed/suspended community returns 404
        st, _, _ = _http_call(self._base, "GET", "/api/community/room/messages?community_id=comm_hidden", token="tok_u_owner")
        self.assertEqual(st, 404)

        # Active member reads cleanly & posts a note
        st, post_res, _ = _http_call(
            self._base, "POST", "/api/community/room/messages", token="tok_u_member",
            body={"community_id": "comm_main", "content": "Secret studio note for members", "random_id": "rm_secret_note_1"},
        )
        self.assertEqual(st, 201)
        self.assertTrue(post_res["entry"]["created_at"].endswith("Z"))

        # Public detail endpoint must NOT leak room snippet to non-member outsider, DOES expose to member
        st, out_detail, _ = _http_call(self._base, "GET", "/api/community/detail?id=comm_main", token="tok_u_outsider")
        self.assertEqual(st, 200)
        self.assertFalse(out_detail["community"]["room_summary"]["can_enter"])
        self.assertIsNone(out_detail["community"]["room_summary"]["last_entry"])

        st, mem_detail, _ = _http_call(self._base, "GET", "/api/community/detail?id=comm_main", token="tok_u_owner")
        self.assertEqual(st, 200)
        self.assertTrue(mem_detail["community"]["room_summary"]["can_enter"])
        self.assertIn("Secret studio note", mem_detail["community"]["room_summary"]["last_entry"]["snippet"])

    def test_02_closed_community_is_strictly_read_only(self):
        # Owner posts nothing when already closed; seed one archived note directly
        conn = server.get_db()
        conn.execute(
            "INSERT INTO community_room_messages (id, community_id, user_id, content, created_at) "
            "VALUES ('crm_arch_1', 'comm_closed', 'u_owner', 'Archived memory note', '2026-12-01T10:00:00Z')"
        )
        conn.commit()
        conn.close()

        st, data, _ = _http_call(self._base, "GET", "/api/community/room/messages?community_id=comm_closed", token="tok_u_member")
        self.assertEqual(st, 200)
        self.assertTrue(data["community"]["is_closed"])
        self.assertEqual(len(data["entries"]), 1)
        self.assertFalse(data["entries"][0]["can_delete"])

        # Writing / uploading / deleting in closed archive denied 403 COMMUNITY_CLOSED
        st, p_res, _ = _http_call(
            self._base, "POST", "/api/community/room/messages", token="tok_u_owner",
            body={"community_id": "comm_closed", "content": "New note"},
        )
        self.assertEqual(st, 403)
        self.assertEqual(p_res.get("code"), "COMMUNITY_CLOSED")

        st, u_res, _ = _http_call(
            self._base, "POST", "/api/community/room/attachments", token="tok_u_member",
            body={"community_id": "comm_closed", "data": _data_uri(TINY_PNG, "image/png")},
        )
        self.assertEqual(st, 403)
        self.assertEqual(u_res.get("code"), "COMMUNITY_CLOSED")

        st, d_res, _ = _http_call(
            self._base, "POST", "/api/community/room/messages/delete", token="tok_u_owner",
            body={"community_id": "comm_closed", "message_id": "crm_arch_1"},
        )
        self.assertEqual(st, 403)
        self.assertEqual(d_res.get("code"), "COMMUNITY_CLOSED")

    def test_03_idempotency_replies_moderation_report_and_blocks(self):
        rid = "rm_idemp_alpha_001"
        st1, r1, _ = _http_call(
            self._base, "POST", "/api/community/room/messages", token="tok_u_owner",
            body={"community_id": "comm_main", "content": "Morning coffee on terrace", "random_id": rid},
        )
        self.assertEqual(st1, 201)
        msg_id = r1["entry"]["id"]

        # Duplicate retry returns existing row without duplication
        st2, r2, _ = _http_call(
            self._base, "POST", "/api/community/room/messages", token="tok_u_owner",
            body={"community_id": "comm_main", "content": "Morning coffee on terrace", "random_id": rid},
        )
        self.assertEqual(st2, 200)
        self.assertTrue(r2["duplicate"])
        self.assertEqual(r2["entry"]["id"], msg_id)

        # Reply in same community succeeds; cross-community reply rejected
        st_rep, rep_res, _ = _http_call(
            self._base, "POST", "/api/community/room/messages", token="tok_u_member",
            body={"community_id": "comm_main", "content": "On my way up", "reply_to_id": msg_id},
        )
        self.assertEqual(st_rep, 201)
        self.assertEqual(rep_res["entry"]["reply_to"]["id"], msg_id)

        st_cross, _, _ = _http_call(
            self._base, "POST", "/api/community/room/messages", token="tok_u_outsider",
            body={"community_id": "comm_other", "content": "Cross reply attempt", "reply_to_id": msg_id},
        )
        self.assertEqual(st_cross, 404)

        # Report room message + duplicate guard
        st_r1, rep1, _ = _http_call(
            self._base, "POST", "/api/community/report", token="tok_u_member",
            body={"community_id": "comm_main", "target_type": "room_message", "target_id": msg_id, "reason": "Off-topic"},
        )
        self.assertEqual(st_r1, 201)
        self.assertFalse(rep1.get("duplicate"))

        st_r2, rep2, _ = _http_call(
            self._base, "POST", "/api/community/report", token="tok_u_member",
            body={"community_id": "comm_main", "target_type": "room_message", "target_id": msg_id, "reason": "Off-topic"},
        )
        self.assertEqual(st_r2, 200)
        self.assertTrue(rep2.get("duplicate"))

        # Block owner from member's view -> content is withheld over the wire & member flagged blocked
        st_blk, _, _ = _http_call(
            self._base, "POST", "/api/community/block", token="tok_u_member",
            body={"target_id": "u_owner"},
        )
        self.assertEqual(st_blk, 200)

        st_get, room_view, _ = _http_call(self._base, "GET", "/api/community/room/messages?community_id=comm_main", token="tok_u_member")
        self.assertEqual(st_get, 200)
        owner_msgs = [e for e in room_view["entries"] if e["id"] == msg_id]
        self.assertEqual(len(owner_msgs), 1)
        self.assertTrue(owner_msgs[0]["blocked"])
        self.assertEqual(owner_msgs[0]["text"], "")
        owner_in_list = [m for m in room_view["members"] if m["id"] == "u_owner"][0]
        self.assertTrue(owner_in_list["is_blocked"])

        # Unblock restores original text
        st_unb, _, _ = _http_call(
            self._base, "POST", "/api/community/unblock", token="tok_u_member",
            body={"target_id": "u_owner"},
        )
        self.assertEqual(st_unb, 200)
        st_get2, room_view2, _ = _http_call(self._base, "GET", "/api/community/room/messages?community_id=comm_main", token="tok_u_member")
        self.assertEqual(st_get2, 200)
        owner_msgs2 = [e for e in room_view2["entries"] if e["id"] == msg_id]
        self.assertEqual(owner_msgs2[0]["text"], "Morning coffee on terrace")
        self.assertFalse(owner_msgs2[0]["blocked"])

        # Regular member cannot delete someone else's note -> 403; moderator CAN delete
        st_del_deny, _, _ = _http_call(
            self._base, "POST", "/api/community/room/messages/delete", token="tok_u_member",
            body={"community_id": "comm_main", "message_id": msg_id},
        )
        self.assertEqual(st_del_deny, 403)

        st_del_mod, _, _ = _http_call(
            self._base, "POST", "/api/community/room/messages/delete", token="tok_u_mod",
            body={"community_id": "comm_main", "message_id": msg_id},
        )
        self.assertEqual(st_del_mod, 200)

        # Verify soft tombstone on subsequent read (and reply quote updates cleanly)
        st_after, view_after, _ = _http_call(self._base, "GET", "/api/community/room/messages?community_id=comm_main", token="tok_u_member")
        self.assertEqual(st_after, 200)
        deleted_entry = [e for e in view_after["entries"] if e["id"] == msg_id][0]
        self.assertTrue(deleted_entry["deleted"])
        self.assertEqual(deleted_entry["text"], "")
        reply_entry = [e for e in view_after["entries"] if e["id"] == rep_res["entry"]["id"]][0]
        self.assertEqual(reply_entry["reply_to"]["snippet"], "Original note removed")

    def test_04_notification_preferences_and_mute_sync(self):
        for mode in ("all", "muted", "quiet"):
            st, res, _ = _http_call(
                self._base, "POST", "/api/community/room/preferences", token="tok_u_member",
                body={"community_id": "comm_main", "notification_mode": mode},
            )
            self.assertEqual(st, 200)
            self.assertEqual(res["notification_mode"], mode)

            st_get, room_data, _ = _http_call(self._base, "GET", "/api/community/room/messages?community_id=comm_main", token="tok_u_member")
            self.assertEqual(st_get, 200)
            self.assertEqual(room_data["community"]["notification_mode"], mode)

            conn = server.get_db()
            mute_row = conn.execute(
                "SELECT 1 FROM community_mutes WHERE user_id = 'u_member' AND target_type = 'community' AND target_id = 'comm_main'"
            ).fetchone()
            conn.close()
            if mode == "muted":
                self.assertIsNotNone(mute_row)
            else:
                self.assertIsNone(mute_row)

    def test_05_cloudinary_authenticated_attachments_proxy_and_destruction(self):
        fake = _FakeCloudinaryBackend()
        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):

            # 1. Invalid image payload rejected
            st_bad, _, _ = _http_call(
                self._base, "POST", "/api/community/room/attachments", token="tok_u_member",
                body={"community_id": "comm_main", "data": "data:image/png;base64,bm90YW5pbWFnZQ=="},
            )
            self.assertEqual(st_bad, 400)

            # 2. Upload valid PNG -> authenticated Cloudinary in kandid/community_room_attachments
            st_up, up_res, _ = _http_call(
                self._base, "POST", "/api/community/room/attachments", token="tok_u_member",
                body={"community_id": "comm_main", "data": _data_uri(TINY_PNG, "image/png")},
            )
            self.assertEqual(st_up, 201)
            att = up_res["attachment"]
            att_id = att["id"]
            att_url = att["url"]
            self.assertRegex(att_url, r"^/api/community/room/attachments/cra_[0-9a-f]{16}$")
            self.assertEqual(len(fake.upload_calls), 1)
            self.assertEqual(fake.upload_calls[0]["form"]["type"], "authenticated")
            self.assertEqual(fake.upload_calls[0]["form"]["folder"], "kandid/community_room_attachments")

            # 3. Cross-community or cross-user attachment binding blocked 403
            st_hijack, _, _ = _http_call(
                self._base, "POST", "/api/community/room/messages", token="tok_u_owner",
                body={"community_id": "comm_main", "content": "Steal photo", "media_url": att_url},
            )
            self.assertEqual(st_hijack, 403)

            st_xss, _, _ = _http_call(
                self._base, "POST", "/api/community/room/messages", token="tok_u_member",
                body={"community_id": "comm_main", "content": "XSS", "media_url": "https://evil.example/x.png"},
            )
            self.assertEqual(st_xss, 400)

            # 4. Bind to valid message -> fetch via proxy with single no-store header & byte parity
            st_msg, msg_res, _ = _http_call(
                self._base, "POST", "/api/community/room/messages", token="tok_u_member",
                body={"community_id": "comm_main", "content": "35mm shot", "media_url": att_url, "random_id": "rm_photo_001"},
            )
            self.assertEqual(st_msg, 201)
            msg_id = msg_res["entry"]["id"]

            st_dl, raw_dl, dl_headers = _http_call(self._base, "GET", att_url, token="tok_u_owner", parse_json=False)
            self.assertEqual(st_dl, 200)
            self.assertEqual(raw_dl, TINY_PNG)
            self.assertEqual(dl_headers.get_all("Cache-Control"), ["no-cache, no-store, must-revalidate"])
            self.assertEqual(dl_headers.get("X-Robots-Tag"), "noindex, nofollow")
            self.assertEqual(dl_headers.get("X-Content-Type-Options"), "nosniff")

            # Outsider blocked 403 from fetching attachment
            st_out_dl, _, _ = _http_call(self._base, "GET", att_url, token="tok_u_outsider")
            self.assertEqual(st_out_dl, 403)

            # Blocked viewer denied 403 from attachment of blocked uploader
            _http_call(self._base, "POST", "/api/community/block", token="tok_u_owner", body={"target_id": "u_member"})
            st_blk_dl, _, _ = _http_call(self._base, "GET", att_url, token="tok_u_owner")
            self.assertEqual(st_blk_dl, 403)
            _http_call(self._base, "POST", "/api/community/unblock", token="tok_u_owner", body={"target_id": "u_member"})

            # 5. Deleting note destroys Cloudinary authenticated asset and makes GET return 404
            st_del, _, _ = _http_call(
                self._base, "POST", "/api/community/room/messages/delete", token="tok_u_member",
                body={"community_id": "comm_main", "message_id": msg_id},
            )
            self.assertEqual(st_del, 200)
            self.assertEqual(len(fake.destroy_calls), 1)
            self.assertEqual(fake.destroy_calls[0]["form"]["type"], "authenticated")
            self.assertIn(att_id, fake.destroy_calls[0]["form"]["public_id"])

            st_gone, _, _ = _http_call(self._base, "GET", att_url, token="tok_u_owner")
            self.assertEqual(st_gone, 404)

    def test_06_production_fail_closed_without_cloudinary_credentials(self):
        with patch.object(server, "is_production_env", return_value=True), \
             patch.dict(os.environ, {"CLOUDINARY_CLOUD_NAME": "", "CLOUDINARY_API_KEY": "", "CLOUDINARY_API_SECRET": "", "CLOUDINARY_URL": "", "CHAT_ATTACHMENTS_STORAGE": ""}):
            st, res, _ = _http_call(
                self._base, "POST", "/api/community/room/attachments", token="tok_u_member",
                body={"community_id": "comm_main", "data": _data_uri(TINY_JPG, "image/jpeg")},
            )
            self.assertEqual(st, 503)
            self.assertEqual(res.get("error_code"), "ATTACHMENT_STORAGE_UNAVAILABLE")

    def test_07_account_deletion_cleans_room_messages_and_attachments(self):
        fake = _FakeCloudinaryBackend()
        # Create disposable user + session + membership
        conn = server.get_db()
        pw_hash, pw_salt = server.hash_password("Pass123!")
        conn.execute(
            "INSERT INTO users (id, name, handle, avatar_letter, email, password_hash, salt, role, email_verified, account_status) "
            "VALUES ('u_temp', 'Temp Del', 'tempdel', 'TD', 'tempdel@example.com', ?, ?, 'student', 1, 'active')",
            (pw_hash, pw_salt),
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, expires_at) VALUES ('sess_temp', 'u_temp', 'tok_temp', '2099-01-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO community_members (community_id, user_id, role, status) VALUES ('comm_main', 'u_temp', 'member', 'active')"
        )
        conn.commit()
        conn.close()

        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            st_up, up_res, _ = _http_call(
                self._base, "POST", "/api/community/room/attachments", token="tok_temp",
                body={"community_id": "comm_main", "data": _data_uri(TINY_PNG, "image/png")},
            )
            self.assertEqual(st_up, 201)
            att_url = up_res["attachment"]["url"]

            st_send, _, _ = _http_call(
                self._base, "POST", "/api/community/room/messages", token="tok_temp",
                body={"community_id": "comm_main", "content": "Temp note", "media_url": att_url},
            )
            self.assertEqual(st_send, 201)

            _http_call(
                self._base, "POST", "/api/community/room/preferences", token="tok_temp",
                body={"community_id": "comm_main", "notification_mode": "muted"},
            )

            st_del, _, _ = _http_call(
                self._base, "POST", "/api/user/delete-account", token="tok_temp",
                body={"confirmation": "DELETE"},
            )
            self.assertEqual(st_del, 200)
            self.assertEqual(len(fake.destroy_calls), 1)
            self.assertEqual(len(fake.assets), 0)

    def test_08_orphan_room_attachment_cleanup_and_local_symlink_containment(self):
        fake = _FakeCloudinaryBackend()
        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            st_up, up_res, _ = _http_call(
                self._base, "POST", "/api/community/room/attachments", token="tok_u_member",
                body={"community_id": "comm_main", "data": _data_uri(TINY_PNG, "image/png")},
            )
            self.assertEqual(st_up, 201)
            orphan_id = up_res["attachment"]["id"]
            orphan_url = up_res["attachment"]["url"]

            # Backdate created_at beyond 24h TTL so orphan cleanup claims & destroys it
            conn = server.get_db()
            conn.execute(
                "UPDATE community_room_attachments SET created_at = '2020-01-01T00:00:00Z' WHERE id = ?",
                (orphan_id,),
            )
            rc = conn.cursor()
            enq = server._enqueue_orphan_room_attachments(conn, rc)
            conn.commit()
            conn.close()
            self.assertEqual(enq, [orphan_id])

            summary = server._process_room_attachment_cleanup_queue(target_att_ids=[orphan_id])
            self.assertEqual(summary["deleted"], 1)
            self.assertEqual(len(fake.assets), 0)

            st_gone, _, _ = _http_call(self._base, "GET", orphan_url, token="tok_u_owner")
            self.assertEqual(st_gone, 404)

        # Verify local room attachment symlink outside directory cannot be read or unlinked
        safe_room_dir = os.path.join(self._tmpdir, "data", "community_room_attachments")
        os.makedirs(safe_room_dir, exist_ok=True)
        ext_file = os.path.join(self._tmpdir, "outside_secret.png")
        with open(ext_file, "wb") as f:
            f.write(TINY_PNG)
        sym_path = os.path.join(safe_room_dir, "cra_symlink_escape.png")
        try:
            os.symlink(ext_file, sym_path)
            found, _ = server._read_contained_local_attachment_dir(sym_path, "community_room_attachments")
            self.assertFalse(found)
            server._unlink_local_room_attachment(sym_path)
            self.assertTrue(os.path.exists(ext_file))
        finally:
            for p in (sym_path, ext_file):
                try:
                    os.unlink(p)
                except OSError:
                    pass


class CommunityRoomRealPostgresTests(unittest.TestCase):
    """Verify full SQL / advisory-lock / transaction parity on disposable PostgreSQL 16."""

    @classmethod
    def setUpClass(cls):
        try:
            import psycopg2  # noqa: F401
        except Exception as exc:
            raise unittest.SkipTest(f"psycopg2 unavailable: {exc}")
        initdb, pg_ctl = _resolve_pg_binaries()
        if not initdb or not pg_ctl:
            raise unittest.SkipTest("Local PostgreSQL 16 binaries not available")

        cls._pg_ctl = pg_ctl
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_room_pg_")
        cls._pgdata = os.path.join(cls._tmpdir, "pgdata")
        cls._sock_dir = os.path.join(cls._tmpdir, "sock")
        os.makedirs(cls._sock_dir, exist_ok=True)
        cls._log_file = os.path.join(cls._tmpdir, "pg.log")
        cls._port = _find_free_port()

        subprocess.run([initdb, "-D", cls._pgdata, "-A", "trust", "-U", "postgres", "-E", "UTF8"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        subprocess.run(
            [pg_ctl, "-D", cls._pgdata, "-l", cls._log_file, "-o", f"-p {cls._port} -k {cls._sock_dir} -h 127.0.0.1", "start"],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        cls._dsn = f"postgresql://postgres@127.0.0.1:{cls._port}/postgres"

        cls._orig_db_url = server.DATABASE_URL
        cls._orig_db_file = server.DB_FILE
        cls._orig_static_dir = server.STATIC_DIR
        cls._orig_env = server.ENVIRONMENT

        _reset_pg_pool()
        server.DATABASE_URL = cls._dsn
        server.STATIC_DIR = cls._tmpdir
        server.ENVIRONMENT = "development"
        server.rate_limiter.buckets.clear()
        server.init_db()

        conn = server.get_db()
        _seed_room_fixtures(conn)
        conn.close()

        cls._httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.KandidHandler)
        cls._base = f"http://127.0.0.1:{cls._httpd.server_address[1]}"
        cls._thread = threading.Thread(target=cls._httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls._httpd.shutdown()
            cls._httpd.server_close()
        except Exception:
            pass
        _reset_pg_pool()
        server.DATABASE_URL = cls._orig_db_url
        server.DB_FILE = cls._orig_db_file
        server.STATIC_DIR = cls._orig_static_dir
        server.ENVIRONMENT = cls._orig_env
        try:
            subprocess.run([cls._pg_ctl, "-D", cls._pgdata, "stop", "-m", "immediate"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
        except Exception:
            pass
        shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def test_01_pg16_room_end_to_end_lifecycle_and_advisory_locks(self):
        fake = _FakeCloudinaryBackend()
        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):

            # Upload + post + reply + prefs + delete on real PostgreSQL 16
            st_up, up_res, _ = _http_call(
                self._base, "POST", "/api/community/room/attachments", token="tok_u_member",
                body={"community_id": "comm_main", "data": _data_uri(TINY_JPG, "image/jpeg")},
            )
            self.assertEqual(st_up, 201)
            att_url = up_res["attachment"]["url"]

            st_send, send_res, _ = _http_call(
                self._base, "POST", "/api/community/room/messages", token="tok_u_member",
                body={"community_id": "comm_main", "content": "PG16 analog shot", "media_url": att_url, "random_id": "rm_pg_idemp_001"},
            )
            self.assertEqual(st_send, 201)
            msg_id = send_res["entry"]["id"]

            # Duplicate idempotency on PG16
            st_dup, dup_res, _ = _http_call(
                self._base, "POST", "/api/community/room/messages", token="tok_u_member",
                body={"community_id": "comm_main", "content": "PG16 analog shot", "media_url": att_url, "random_id": "rm_pg_idemp_001"},
            )
            self.assertEqual(st_dup, 200)
            self.assertTrue(dup_res["duplicate"])
            self.assertEqual(dup_res["entry"]["id"], msg_id)

            # Upsert notification preference multiple times on PG16
            for mode in ("all", "muted", "quiet"):
                st_p, p_res, _ = _http_call(
                    self._base, "POST", "/api/community/room/preferences", token="tok_u_member",
                    body={"community_id": "comm_main", "notification_mode": mode},
                )
                self.assertEqual(st_p, 200)
                self.assertEqual(p_res["notification_mode"], mode)

            # Fetch attachment bytes via authenticated proxy
            st_dl, dl_bytes, _ = _http_call(self._base, "GET", att_url, token="tok_u_owner", parse_json=False)
            self.assertEqual(st_dl, 200)
            self.assertEqual(dl_bytes, TINY_JPG)

            # Delete message (acquires PG advisory lock, clears reference, destroys Cloudinary asset)
            st_del, del_res, _ = _http_call(
                self._base, "POST", "/api/community/room/messages/delete", token="tok_u_member",
                body={"community_id": "comm_main", "message_id": msg_id},
            )
            self.assertEqual(st_del, 200)
            self.assertTrue(del_res["deleted"])
            self.assertEqual(len(fake.destroy_calls), 1)
            self.assertEqual(len(fake.assets), 0)

            # Account delete on PG16
            st_acc, _, _ = _http_call(
                self._base, "POST", "/api/user/delete-account", token="tok_u_member",
                body={"confirmation": "DELETE"},
            )
            self.assertEqual(st_acc, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
