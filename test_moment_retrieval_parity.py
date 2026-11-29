#!/usr/bin/env python3
"""Feed-parity authorization tests for GET /api/moment/<moment_id>.

Covers Drop exclusion, community-cluster-only associations, private/secret
cluster communities, orphaned cluster rows, legacy campus-only community rows,
owner/block/moderation/perspective behavior and the private no-store header.

Phase 4 note: the legacy campus-name authorization fallback was removed, so a
circle='community' row without an explicit primary/context/cluster association
is orphaned for non-owners (404) regardless of its campus string. tests 08/09
assert that corrected behaviour; campus-name based access is covered in
test_moment_community_associations.py.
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

OWNER_TOKEN = "parity_owner_token"
VIEWER_TOKEN = "parity_viewer_token"
STRANGER_TOKEN = "parity_stranger_token"

PUB_COMM = "comm_parity_public"
PRIV_COMM = "comm_parity_private"
SECRET_COMM = "comm_parity_secret"
LEGACY_PRIV_COMM = "comm_parity_legacy_private"
LEGACY_PUB_COMM = "comm_parity_legacy_public"
MISSING_COMM = "comm_parity_missing"

DROP_POST = "post_parity_drop"
CLUSTER_PUBLIC_POST = "post_parity_cluster_public"
CLUSTER_PRIVATE_POST = "post_parity_cluster_private"
CLUSTER_SECRET_POST = "post_parity_cluster_secret"
PRIVATE_POST = "post_parity_private"
MODERATED_POST = "post_parity_moderated"
ORPHAN_CLUSTER_POST = "post_parity_orphan_cluster"
MISSING_CLUSTER_COMM_POST = "post_parity_missing_cluster_comm"
LEGACY_PRIVATE_POST = "post_parity_legacy_private"
LEGACY_PUBLIC_POST = "post_parity_legacy_public"
PERSPECTIVE_POST = "post_parity_perspective"
CLUSTER_CONFLICT_POST = "post_parity_cluster_conflict"

CL_PUB = "cluster_parity_public"
CL_PRIV = "cluster_parity_private"
CL_SECRET = "cluster_parity_secret"
CL_MISSING = "cluster_parity_missing"
CL_MISSING_COMM = "cluster_parity_missing_comm"
CL_CONFLICT = "cluster_parity_conflict"


def _request_raw(path, token=None):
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

    req = f"GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
    if token:
        req += f"Authorization: Bearer {token}\r\n"
    req += "\r\n"
    s2.settimeout(10.0)
    s2.sendall(req.encode("utf-8"))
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
    lines = headers_part.splitlines()
    status_code = int(lines[0].split()[1])
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    try:
        parsed = json.loads(body_part)
    except Exception:
        parsed = body_part
    return status_code, headers, parsed


def _request(path, token=None):
    status, _headers, body = _request_raw(path, token=token)
    return status, body


class MomentRetrievalParityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_parity_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "parity.db")
        server.init_db()

        conn = server.get_db()
        cursor = conn.cursor()
        now_iso = datetime.now().isoformat()
        future_iso = (datetime.now() + timedelta(days=1)).isoformat()
        for uid, email, handle, name in [
            ("u_owner", "owner@parity.test", "owner_parity", "Owner Parity"),
            ("u_viewer", "viewer@parity.test", "viewer_parity", "Viewer Parity"),
            ("u_stranger", "stranger@parity.test", "stranger_parity", "Stranger Parity"),
        ]:
            cursor.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt) VALUES (?, ?, ?, ?, ?, ?)",
                (uid, email, handle, name, "h", "s"),
            )
        for sid, token, uid in [
            ("sess_parity_owner", OWNER_TOKEN, "u_owner"),
            ("sess_parity_viewer", VIEWER_TOKEN, "u_viewer"),
            ("sess_parity_stranger", STRANGER_TOKEN, "u_stranger"),
        ]:
            cursor.execute(
                "INSERT INTO sessions (id, token, user_id, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
                (sid, token, uid, future_iso, now_iso),
            )

        for cid, name, visibility in [
            (PUB_COMM, "Parity Public Community", "public"),
            (PRIV_COMM, "Parity Private Community", "private"),
            (SECRET_COMM, "Parity Secret Community", "secret"),
            (LEGACY_PRIV_COMM, "Parity Legacy Private Campus", "private"),
            (LEGACY_PUB_COMM, "Parity Legacy Public Campus", "public"),
        ]:
            cursor.execute(
                "INSERT INTO communities (id, name, visibility, creator_id, moderation_status) VALUES (?, ?, ?, 'u_owner', 'clear')",
                (cid, name, visibility),
            )
        # Viewer is an active member of the private and legacy-private spaces.
        for cid in (PRIV_COMM, LEGACY_PRIV_COMM):
            cursor.execute(
                "INSERT INTO community_members (community_id, user_id, status, role) VALUES (?, 'u_viewer', 'active', 'member')",
                (cid,),
            )

        def add_post(pid, extra_cols="", extra_vals=()):
            cursor.execute(
                "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img"
                + ((", " + extra_cols) if extra_cols else "")
                + ") VALUES (?, 'u_owner', 'Owner Parity', 'owner_parity', 'main.jpg', 'pip.jpg'"
                + ((", " + ",".join("?" for _ in extra_vals)) if extra_vals else "")
                + ")",
                (pid,) + tuple(extra_vals),
            )

        add_post(DROP_POST, "drop_id", ("drop_parity",))
        add_post(CLUSTER_PUBLIC_POST, "cluster_id", (CL_PUB,))
        add_post(CLUSTER_PRIVATE_POST, "cluster_id", (CL_PRIV,))
        add_post(CLUSTER_SECRET_POST, "cluster_id", (CL_SECRET,))
        add_post(PRIVATE_POST, "is_private", (1,))
        add_post(MODERATED_POST, "moderation_status", ("hidden",))
        add_post(ORPHAN_CLUSTER_POST, "cluster_id", (CL_MISSING,))
        add_post(MISSING_CLUSTER_COMM_POST, "cluster_id", (CL_MISSING_COMM,))
        add_post(LEGACY_PRIVATE_POST, "campus, circle", ("Parity Legacy Private Campus", "community"))
        add_post(LEGACY_PUBLIC_POST, "campus, circle", ("Parity Legacy Public Campus", "community"))
        add_post(PERSPECTIVE_POST)
        add_post(CLUSTER_CONFLICT_POST, "primary_community_id, cluster_id", (PUB_COMM, CL_CONFLICT))

        for cid, origin, comm, visibility in [
            (CL_PUB, CLUSTER_PUBLIC_POST, PUB_COMM, "public"),
            (CL_PRIV, CLUSTER_PRIVATE_POST, PRIV_COMM, "private"),
            (CL_SECRET, CLUSTER_SECRET_POST, SECRET_COMM, "private"),
            (CL_MISSING_COMM, MISSING_CLUSTER_COMM_POST, MISSING_COMM, "private"),
            (CL_CONFLICT, CLUSTER_CONFLICT_POST, PRIV_COMM, "private"),
        ]:
            cursor.execute(
                "INSERT INTO moment_clusters (id, originator_moment_id, originator_user_id, community_id, visibility) "
                "VALUES (?, ?, 'u_owner', ?, ?)",
                (cid, origin, comm, visibility),
            )
        cursor.execute(
            "INSERT INTO moment_clusters (id, originator_moment_id, originator_user_id) VALUES (?, ?, 'u_owner')",
            ("cluster_parity_perspective", PERSPECTIVE_POST),
        )
        cursor.execute(
            "INSERT INTO moment_cluster_members (id, cluster_id, user_id, moment_id, participation_type) "
            "VALUES ('mcm_parity_perspective', 'cluster_parity_perspective', 'u_stranger', ?, 'perspective')",
            (PERSPECTIVE_POST,),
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
        conn.execute("UPDATE posts SET moderation_status = 'hidden' WHERE id = ?", (MODERATED_POST,))
        conn.commit()
        conn.close()

    def _get(self, moment_id, token=STRANGER_TOKEN):
        return _request("/api/moment/" + moment_id, token=token)

    def test_01_drop_moment_is_not_retrievable(self):
        for token in (STRANGER_TOKEN, OWNER_TOKEN):
            status, body = self._get(DROP_POST, token=token)
            self.assertEqual(status, 404, body)
            self.assertEqual(body.get("code"), "MOMENT_NOT_FOUND")

    def test_02_cluster_only_public_community_is_visible(self):
        status, body = self._get(CLUSTER_PUBLIC_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["moment"]["community_name"], "Parity Public Community")

    def test_03_cluster_only_private_community_requires_membership(self):
        status, body = self._get(CLUSTER_PRIVATE_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 404, body)
        status, body = self._get(CLUSTER_PRIVATE_POST, token=VIEWER_TOKEN)
        self.assertEqual(status, 200, body)
        status, body = self._get(CLUSTER_PRIVATE_POST, token=OWNER_TOKEN)
        self.assertEqual(status, 200, body)

    def test_04_cluster_only_secret_community_requires_membership(self):
        status, body = self._get(CLUSTER_SECRET_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 404, body)
        status, body = self._get(CLUSTER_SECRET_POST, token=OWNER_TOKEN)
        self.assertEqual(status, 200, body)

    def test_05_private_cluster_cannot_be_bypassed_by_public_primary(self):
        status, body = self._get(CLUSTER_CONFLICT_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 404, body)
        status, body = self._get(CLUSTER_CONFLICT_POST, token=VIEWER_TOKEN)
        self.assertEqual(status, 200, body)
        status, body = self._get(CLUSTER_CONFLICT_POST, token=OWNER_TOKEN)
        self.assertEqual(status, 200, body)

    def test_05b_primary_private_community_member_and_non_member(self):
        status, body = _request("/api/moment/" + CLUSTER_PRIVATE_POST, token=VIEWER_TOKEN)
        self.assertEqual(status, 200, body)
        status, body = _request("/api/moment/" + CLUSTER_PRIVATE_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 404, body)

    def test_06_orphaned_cluster_row_is_ignored_safely(self):
        status, body = self._get(ORPHAN_CLUSTER_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 200, body)

    def test_07_cluster_pointing_to_missing_community_is_inaccessible(self):
        status, body = self._get(MISSING_CLUSTER_COMM_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 404, body)
        status, body = self._get(MISSING_CLUSTER_COMM_POST, token=OWNER_TOKEN)
        self.assertEqual(status, 200, body)

    def test_08_legacy_campus_row_gets_no_authorization_from_campus_name(self):
        """Campus-name matching is gone: the row is orphaned for non-owners.

        Membership in a community whose name equals the campus string no longer
        grants access (that was the AUTH-1 false-positive authorization bug).
        """
        status, body = self._get(LEGACY_PRIVATE_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 404, body)
        status, body = self._get(LEGACY_PRIVATE_POST, token=VIEWER_TOKEN)
        self.assertEqual(status, 404, body)
        status, body = self._get(LEGACY_PRIVATE_POST, token=OWNER_TOKEN)
        self.assertEqual(status, 200, body)

    def test_09_legacy_public_campus_row_is_not_reachable_by_campus_name(self):
        status, body = self._get(LEGACY_PUBLIC_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 404, body)
        self.assertEqual(body.get("code"), "MOMENT_NOT_FOUND")
        status, body = self._get(LEGACY_PUBLIC_POST, token=OWNER_TOKEN)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["moment"]["community_name"], "")

    def test_10_owner_private_moderation_block_and_perspective_rules_hold(self):
        status, body = self._get(PRIVATE_POST, token=OWNER_TOKEN)
        self.assertEqual(status, 200, body)
        status, body = self._get(PRIVATE_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 404, body)

        status, body = self._get(MODERATED_POST, token=OWNER_TOKEN)
        self.assertEqual(status, 404, body)

        status, body = self._get(PERSPECTIVE_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 404, body)
        status, body = self._get(PERSPECTIVE_POST, token=OWNER_TOKEN)
        self.assertEqual(status, 200, body)

        conn = server.get_db()
        conn.execute("INSERT INTO blocks (user_id, blocked_user_id) VALUES ('u_owner', 'u_stranger')")
        conn.commit()
        conn.close()
        status, body = self._get(CLUSTER_PUBLIC_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 404, body)

    def test_11_cache_control_header_on_success_and_errors(self):
        status, headers, body = _request_raw("/api/moment/" + CLUSTER_PUBLIC_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 200, body)
        self.assertEqual(headers.get("cache-control"), "private, no-store")

        status, headers, body = _request_raw("/api/moment/" + DROP_POST, token=STRANGER_TOKEN)
        self.assertEqual(status, 404, body)
        self.assertEqual(headers.get("cache-control"), "private, no-store")

        status, headers, body = _request_raw("/api/moment/" + CLUSTER_PUBLIC_POST)
        self.assertEqual(status, 401, body)
        self.assertEqual(headers.get("cache-control"), "private, no-store")


if __name__ == "__main__":
    unittest.main(verbosity=2)
