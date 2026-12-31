#!/usr/bin/env python3
"""Authorization tests for GET /api/moment/<moment_id> (notification deep link).

Covers owner/recipient access, private moments, blocks in both directions,
public vs private community visibility and membership, deletion, moderation,
perspective exclusion, invalid ids and the response field whitelist.
"""

import os

os.environ["DATABASE_URL"] = ""
os.environ["ENVIRONMENT"] = "development"

import json
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server
from server import KandidHandler

OWNER_TOKEN = "single_owner_token"
VIEWER_TOKEN = "single_viewer_token"
STRANGER_TOKEN = "single_stranger_token"

PUBLIC_POST = "post_single_public"
PRIVATE_POST = "post_single_private"
MODERATED_POST = "post_single_moderated"
PUBLIC_COMM_POST = "post_single_public_comm"
PRIVATE_COMM_POST = "post_single_private_comm"
PERSPECTIVE_POST = "post_single_perspective"
DELETED_POST = "post_single_deleted"

PUBLIC_COMM_ID = "comm_single_public"
PRIVATE_COMM_ID = "comm_single_private"


def _request(path, token=None, method="GET", body=None):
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

    body_bytes = b""
    if body is not None:
        body_bytes = json.dumps(body).encode("utf-8")

    req = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
    if token:
        req += f"Authorization: Bearer {token}\r\n"
    if body_bytes:
        req += f"Content-Type: application/json\r\nContent-Length: {len(body_bytes)}\r\n"
    req += "\r\n"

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

    raw = b"".join(chunks).decode("utf-8")
    headers_part, _, body_part = raw.partition("\r\n\r\n")
    status_line = headers_part.splitlines()[0]
    status_code = int(status_line.split()[1])
    try:
        parsed = json.loads(body_part)
    except Exception:
        parsed = body_part
    return status_code, parsed


class SingleMomentRetrievalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_single_moment_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "kandid_single_moment.db")
        server.init_db()

        conn = server.get_db()
        cursor = conn.cursor()
        now_iso = datetime.now().isoformat()
        future_iso = (datetime.now() + timedelta(days=1)).isoformat()

        for uid, email, handle, name in [
            ("u_owner", "owner@single.test", "owner_single", "Owner Single"),
            ("u_viewer", "viewer@single.test", "viewer_single", "Viewer Single"),
            ("u_stranger", "stranger@single.test", "stranger_single", "Stranger Single"),
        ]:
            cursor.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt) VALUES (?, ?, ?, ?, ?, ?)",
                (uid, email, handle, name, "test_hash", "test_salt"),
            )
        for sid, token, uid in [
            ("sess_owner_single", OWNER_TOKEN, "u_owner"),
            ("sess_viewer_single", VIEWER_TOKEN, "u_viewer"),
            ("sess_stranger_single", STRANGER_TOKEN, "u_stranger"),
        ]:
            cursor.execute(
                "INSERT INTO sessions (id, token, user_id, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
                (sid, token, uid, future_iso, now_iso),
            )

        cursor.execute(
            "INSERT INTO communities (id, name, visibility, creator_id, moderation_status) VALUES (?, ?, ?, ?, ?)",
            (PUBLIC_COMM_ID, "Single Public Community", "public", "u_owner", "clear"),
        )
        cursor.execute(
            "INSERT INTO communities (id, name, visibility, creator_id, moderation_status) VALUES (?, ?, ?, ?, ?)",
            (PRIVATE_COMM_ID, "Single Private Community", "private", "u_owner", "clear"),
        )
        # Viewer is an active member of the private community; stranger is not.
        cursor.execute(
            "INSERT INTO community_members (community_id, user_id, status, role) VALUES (?, ?, 'active', 'member')",
            (PRIVATE_COMM_ID, "u_viewer"),
        )

        def add_post(pid, extra_cols="", extra_vals=()):
            cursor.execute(
                "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img"
                + ((", " + extra_cols) if extra_cols else "")
                + ") VALUES (?, ?, ?, ?, ?, ?"
                + ((", " + ",".join("?" for _ in extra_vals)) if extra_vals else "")
                + ")",
                (pid, "u_owner", "Owner Single", "owner_single", "main.jpg", "pip.jpg") + tuple(extra_vals),
            )

        add_post(PUBLIC_POST, "caption, created_at", ("public caption", now_iso))
        add_post(PRIVATE_POST, "is_private", (1,))
        add_post(MODERATED_POST, "moderation_status", ("hidden",))
        add_post(PUBLIC_COMM_POST, "primary_community_id, campus", (PUBLIC_COMM_ID, "Single Public Community"))
        add_post(PRIVATE_COMM_POST, "primary_community_id, campus", (PRIVATE_COMM_ID, "Single Private Community"))
        add_post(DELETED_POST)

        add_post(PERSPECTIVE_POST)
        cursor.execute(
            "INSERT INTO moment_clusters (id, originator_moment_id, originator_user_id) VALUES (?, ?, ?)",
            ("cluster_single", PERSPECTIVE_POST, "u_owner"),
        )
        cursor.execute(
            "INSERT INTO moment_cluster_members (id, cluster_id, user_id, moment_id, participation_type) "
            "VALUES (?, ?, ?, ?, 'perspective')",
            ("mcm_single", "cluster_single", "u_stranger", PERSPECTIVE_POST),
        )

        conn.commit()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        server.DB_FILE = cls._orig_db
        server.DATABASE_URL = cls._orig_url
        shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def setUp(self):
        conn = server.get_db()
        conn.execute("DELETE FROM blocks")
        conn.execute("DELETE FROM community_suspensions")
        # Restore posts that individual tests may delete/moderate.
        conn.execute("UPDATE posts SET moderation_status = 'hidden' WHERE id = ?", (MODERATED_POST,))
        conn.execute(
            "INSERT OR IGNORE INTO posts (id, user_id, author_name, author_handle, main_img, pip_img) "
            "VALUES (?, 'u_owner', 'Owner Single', 'owner_single', 'main.jpg', 'pip.jpg')",
            (DELETED_POST,),
        )
        conn.commit()
        conn.close()

    def _get(self, moment_id, token=VIEWER_TOKEN):
        return _request("/api/moment/" + moment_id, token=token)

    def test_01_owner_can_retrieve_private_moment(self):
        status, body = self._get(PRIVATE_POST, token=OWNER_TOKEN)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["moment"]["id"], PRIVATE_POST)

    def test_02_authorized_recipient_can_retrieve_public_moment(self):
        status, body = self._get(PUBLIC_POST)
        self.assertEqual(status, 200, body)
        moment = body["moment"]
        self.assertEqual(moment["id"], PUBLIC_POST)
        self.assertEqual(moment["author_handle"], "owner_single")
        self.assertEqual(moment["main_img"], "main.jpg")
        self.assertIn("realmojis", moment)

    def test_03_private_moment_hidden_from_others(self):
        status, body = self._get(PRIVATE_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 404, body)
        self.assertNotIn("moment", body)

    def test_04_moderated_moment_not_exposed(self):
        status, body = self._get(MODERATED_POST, token=OWNER_TOKEN)
        self.assertEqual(status, 404, body)

    def test_05_block_both_directions(self):
        conn = server.get_db()
        conn.execute("INSERT INTO blocks (user_id, blocked_user_id) VALUES (?, ?)", ("u_owner", "u_stranger"))
        conn.commit()
        conn.close()
        status, _ = self._get(PUBLIC_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 404)

        conn = server.get_db()
        conn.execute("DELETE FROM blocks")
        conn.execute("INSERT INTO blocks (user_id, blocked_user_id) VALUES (?, ?)", ("u_stranger", "u_owner"))
        conn.commit()
        conn.close()
        status, _ = self._get(PUBLIC_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 404)

    def test_06_public_community_visible_to_signed_in_user(self):
        status, body = self._get(PUBLIC_COMM_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["moment"]["community_name"], "Single Public Community")

    def test_07_private_community_requires_membership(self):
        status, body = self._get(PRIVATE_COMM_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 404, body)
        status, body = self._get(PRIVATE_COMM_POST, token=VIEWER_TOKEN)
        self.assertEqual(status, 200, body)

    def test_08_suspended_member_cannot_retrieve_private_community_moment(self):
        conn = server.get_db()
        conn.execute(
            "INSERT INTO community_suspensions (id, community_id, user_id, reason) VALUES (?, ?, ?, ?)",
            ("susp_single", PRIVATE_COMM_ID, "u_viewer", "test"),
        )
        conn.commit()
        conn.close()
        status, body = self._get(PRIVATE_COMM_POST, token=VIEWER_TOKEN)
        self.assertEqual(status, 404, body)

    def test_09_deleted_moment_returns_404(self):
        conn = server.get_db()
        conn.execute("DELETE FROM posts WHERE id = ?", (DELETED_POST,))
        conn.commit()
        conn.close()
        status, body = self._get(DELETED_POST)
        self.assertEqual(status, 404, body)

    def test_10_perspective_hidden_from_non_owner(self):
        status, body = self._get(PERSPECTIVE_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 404, body)
        status, body = self._get(PERSPECTIVE_POST, token=OWNER_TOKEN)
        self.assertEqual(status, 200, body)

    def test_11_invalid_ids_rejected(self):
        status, _ = self._get("does_not_exist")
        self.assertEqual(status, 404)
        status, _ = self._get("%20%20")
        self.assertEqual(status, 404)
        status, _ = _request("/api/moment/" + ("x" * 300), token=VIEWER_TOKEN)
        self.assertEqual(status, 404)

    def test_12_authentication_required(self):
        status, body = _request("/api/moment/" + PUBLIC_POST, token=None)
        self.assertEqual(status, 401, body)

    def test_13_response_contains_only_permitted_fields(self):
        status, body = self._get(PUBLIC_POST)
        self.assertEqual(status, 200)
        allowed = {
            "id", "user_id", "author_name", "author_handle", "avatar_url", "avatar_letter",
            "campus", "caption", "main_img", "pip_img", "audio_url", "audio_vibe",
            "audio_duration", "exif_iso", "exif_aperture", "exif_shutter", "circle",
            "created_at", "edited_at", "timeAgo", "realmojis", "is_saved", "primary_community_id",
            "context_community_id", "community_name",
        }
        self.assertEqual(set(body["moment"].keys()) - allowed, set())
        for forbidden in ("email", "password_hash", "salt", "drop_id", "location_coords",
                          "client_post_id", "moderation_status"):
            self.assertNotIn(forbidden, body["moment"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
