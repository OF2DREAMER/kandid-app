#!/usr/bin/env python3
"""Authorization tests for GET /api/moment/<moment_id> (Phase 4).

Covers the two blocking authorization corrections:

* AUTH-1/AUTH-2 - community access is decided only by explicit associations
  (posts.primary_community_id, posts.context_community_id,
  moment_clusters.community_id). posts.campus is never an authorization input,
  so an ordinary personal campus moment stays readable when its campus string
  equals a private or secret community name, and a legacy circle='community'
  row without an explicit association does not gain access by campus name.
* AUTH-3 - primary, context and cluster community associations are resolved and
  authorized independently; one public association never masks a private or
  secret one.

These are handler-level tests: every request goes through KandidHandler over a
socket, exactly like a real deep link.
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

OWNER_TOKEN = "assoc_owner_token"
MEMBER_TOKEN = "assoc_member_token"
OUTSIDER_TOKEN = "assoc_outsider_token"

C_PUB = "comm_assoc_public"
C_PUB2 = "comm_assoc_public_two"
C_PRIV = "comm_assoc_private"
C_PRIV2 = "comm_assoc_private_two"
C_SECRET = "comm_assoc_secret"

PRIV_NAME = "Association Private Community"
SECRET_NAME = "Association Secret Community"
LEGACY_PUBLIC_NAME = "Association Legacy Public Campus"

MISSING_COMM = "comm_assoc_missing"

P_PERSONAL_PRIV_NAME = "post_assoc_personal_private_name"
P_PERSONAL_SECRET_NAME = "post_assoc_personal_secret_name"
P_LEGACY_ORPHAN = "post_assoc_legacy_orphan"
P_EXPLICIT_PRIV = "post_assoc_explicit_private"
P_EXPLICIT_SECRET = "post_assoc_explicit_secret"
P_EXPLICIT_PUB = "post_assoc_explicit_public"
P_CLUSTER_PRIV = "post_assoc_cluster_private"
P_CLUSTER_SECRET = "post_assoc_cluster_secret"
P_PUB_PRIMARY_PRIV_CONTEXT = "post_assoc_pub_primary_priv_context"
P_PUB_PRIMARY_SECRET_CONTEXT = "post_assoc_pub_primary_secret_context"
P_PRIV_PRIMARY_PUB_CONTEXT = "post_assoc_priv_primary_pub_context"
P_PUB_PRIMARY_PRIV_CLUSTER = "post_assoc_pub_primary_priv_cluster"
P_MULTI_SAME_PRIV = "post_assoc_multi_same_private"
P_MISSING_ASSOC = "post_assoc_missing_association"
P_ORPHAN_CLUSTER = "post_assoc_orphan_cluster"
P_PRIVATE_MOMENT = "post_assoc_private_moment"

CL_PRIV = "cluster_assoc_private"
CL_SECRET = "cluster_assoc_secret"
CL_PUB_PRIV = "cluster_assoc_public_primary_private"
CL_MULTI = "cluster_assoc_multi_same_private"
CL_MISSING = "cluster_assoc_missing_row"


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


class MomentCommunityAssociationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_assoc_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "assoc.db")
        server.init_db()

        conn = server.get_db()
        cursor = conn.cursor()
        now_iso = datetime.now().isoformat()
        future_iso = (datetime.now() + timedelta(days=1)).isoformat()
        for uid, email, handle, name in [
            ("u_owner", "owner@assoc.test", "owner_assoc", "Owner Assoc"),
            ("u_member", "member@assoc.test", "member_assoc", "Member Assoc"),
            ("u_outsider", "outsider@assoc.test", "outsider_assoc", "Outsider Assoc"),
        ]:
            cursor.execute(
                "INSERT INTO users (id, email, handle, name, password_hash, salt) VALUES (?, ?, ?, ?, ?, ?)",
                (uid, email, handle, name, "h", "s"),
            )
        for sid, token, uid in [
            ("sess_assoc_owner", OWNER_TOKEN, "u_owner"),
            ("sess_assoc_member", MEMBER_TOKEN, "u_member"),
            ("sess_assoc_outsider", OUTSIDER_TOKEN, "u_outsider"),
        ]:
            cursor.execute(
                "INSERT INTO sessions (id, token, user_id, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
                (sid, token, uid, future_iso, now_iso),
            )

        for cid, name, visibility in [
            (C_PUB, "Association Public Community", "public"),
            (C_PUB2, "Association Public Community Two", "public"),
            (C_PRIV, PRIV_NAME, "private"),
            (C_PRIV2, "Association Private Community Two", "private"),
            (C_SECRET, SECRET_NAME, "secret"),
            ("comm_assoc_legacy_public", LEGACY_PUBLIC_NAME, "public"),
        ]:
            cursor.execute(
                "INSERT INTO communities (id, name, visibility, creator_id, moderation_status) VALUES (?, ?, ?, 'u_owner', 'clear')",
                (cid, name, visibility),
            )
        # u_member is an active member of every non-public fixture community.
        for cid in (C_PRIV, C_PRIV2, C_SECRET):
            cursor.execute(
                "INSERT INTO community_members (community_id, user_id, status, role) VALUES (?, 'u_member', 'active', 'member')",
                (cid,),
            )

        def add_post(pid, extra_cols="", extra_vals=()):
            cursor.execute(
                "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img"
                + ((", " + extra_cols) if extra_cols else "")
                + ") VALUES (?, 'u_owner', 'Owner Assoc', 'owner_assoc', 'main.jpg', 'pip.jpg'"
                + ((", " + ",".join("?" for _ in extra_vals)) if extra_vals else "")
                + ")",
                (pid,) + tuple(extra_vals),
            )

        # Personal campus moments whose campus string equals a private or secret
        # community name (AUTH-1 false-positive authorization regression).
        add_post(P_PERSONAL_PRIV_NAME, "campus, circle", (PRIV_NAME, "campus"))
        add_post(P_PERSONAL_SECRET_NAME, "campus, circle", (SECRET_NAME, "campus"))
        # Legacy community row with no explicit association at all (AUTH-2).
        add_post(P_LEGACY_ORPHAN, "campus, circle", (LEGACY_PUBLIC_NAME, "community"))

        add_post(P_EXPLICIT_PRIV, "primary_community_id", (C_PRIV,))
        add_post(P_EXPLICIT_SECRET, "primary_community_id", (C_SECRET,))
        add_post(P_EXPLICIT_PUB, "primary_community_id", (C_PUB,))
        add_post(P_CLUSTER_PRIV, "cluster_id", (CL_PRIV,))
        add_post(P_CLUSTER_SECRET, "cluster_id", (CL_SECRET,))
        add_post(P_PUB_PRIMARY_PRIV_CONTEXT, "primary_community_id, context_community_id", (C_PUB, C_PRIV))
        add_post(P_PUB_PRIMARY_SECRET_CONTEXT, "primary_community_id, context_community_id", (C_PUB, C_SECRET))
        add_post(P_PRIV_PRIMARY_PUB_CONTEXT, "primary_community_id, context_community_id", (C_PRIV, C_PUB))
        add_post(P_PUB_PRIMARY_PRIV_CLUSTER, "primary_community_id, cluster_id", (C_PUB, CL_PUB_PRIV))
        add_post(P_MULTI_SAME_PRIV, "primary_community_id, context_community_id, cluster_id", (C_PRIV, C_PRIV, CL_MULTI))
        add_post(P_MISSING_ASSOC, "primary_community_id", (MISSING_COMM,))
        add_post(P_ORPHAN_CLUSTER, "cluster_id", (CL_MISSING,))
        add_post(P_PRIVATE_MOMENT, "is_private", (1,))

        for cid, origin, comm, visibility in [
            (CL_PRIV, P_CLUSTER_PRIV, C_PRIV, "private"),
            (CL_SECRET, P_CLUSTER_SECRET, C_SECRET, "private"),
            (CL_PUB_PRIV, P_PUB_PRIMARY_PRIV_CLUSTER, C_PRIV, "private"),
            (CL_MULTI, P_MULTI_SAME_PRIV, C_PRIV, "private"),
        ]:
            cursor.execute(
                "INSERT INTO moment_clusters (id, originator_moment_id, originator_user_id, community_id, visibility) "
                "VALUES (?, ?, 'u_owner', ?, ?)",
                (cid, origin, comm, visibility),
            )
        conn.commit()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        server.DB_FILE = cls._orig_db
        server.DATABASE_URL = cls._orig_url
        shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def _get(self, moment_id, token=OUTSIDER_TOKEN):
        status, _headers, body = _request_raw("/api/moment/" + moment_id, token=token)
        return status, body

    def _assert_404(self, moment_id, token):
        status, body = self._get(moment_id, token=token)
        self.assertEqual(status, 404, body)
        self.assertEqual(body.get("code"), "MOMENT_NOT_FOUND")

    def _assert_200(self, moment_id, token):
        status, body = self._get(moment_id, token=token)
        self.assertEqual(status, 200, body)
        return body

    # --- AUTH-1: campus string is never an authorization input ---------------

    def test_01_personal_campus_post_matching_private_community_name(self):
        """Non-member keeps access when campus == a private community name."""
        body = self._assert_200(P_PERSONAL_PRIV_NAME, OUTSIDER_TOKEN)
        self.assertEqual(body["moment"]["campus"], PRIV_NAME)
        self.assertEqual(body["moment"]["community_name"], "")
        self._assert_200(P_PERSONAL_PRIV_NAME, MEMBER_TOKEN)
        self._assert_200(P_PERSONAL_PRIV_NAME, OWNER_TOKEN)

    def test_02_personal_campus_post_matching_secret_community_name(self):
        """Non-member keeps access when campus == a secret community name."""
        body = self._assert_200(P_PERSONAL_SECRET_NAME, OUTSIDER_TOKEN)
        self.assertEqual(body["moment"]["campus"], SECRET_NAME)
        self.assertEqual(body["moment"]["community_name"], "")
        self._assert_200(P_PERSONAL_SECRET_NAME, MEMBER_TOKEN)

    def test_03_legacy_community_row_gets_no_access_from_campus_name(self):
        """circle='community' without an explicit association stays orphaned."""
        self._assert_404(P_LEGACY_ORPHAN, OUTSIDER_TOKEN)
        self._assert_404(P_LEGACY_ORPHAN, MEMBER_TOKEN)
        self._assert_200(P_LEGACY_ORPHAN, OWNER_TOKEN)

    # --- Explicit associations keep their existing authorization -------------

    def test_04_explicit_private_community_requires_membership(self):
        self._assert_404(P_EXPLICIT_PRIV, OUTSIDER_TOKEN)
        body = self._assert_200(P_EXPLICIT_PRIV, MEMBER_TOKEN)
        self.assertEqual(body["moment"]["community_name"], PRIV_NAME)
        self._assert_200(P_EXPLICIT_PRIV, OWNER_TOKEN)

    def test_05_explicit_secret_community_requires_membership(self):
        self._assert_404(P_EXPLICIT_SECRET, OUTSIDER_TOKEN)
        body = self._assert_200(P_EXPLICIT_SECRET, MEMBER_TOKEN)
        self.assertEqual(body["moment"]["community_name"], SECRET_NAME)

    def test_06_explicit_public_community_stays_public(self):
        body = self._assert_200(P_EXPLICIT_PUB, OUTSIDER_TOKEN)
        self.assertEqual(body["moment"]["community_name"], "Association Public Community")

    def test_07_cluster_private_and_secret_associations_remain_protected(self):
        self._assert_404(P_CLUSTER_PRIV, OUTSIDER_TOKEN)
        self._assert_200(P_CLUSTER_PRIV, MEMBER_TOKEN)
        self._assert_404(P_CLUSTER_SECRET, OUTSIDER_TOKEN)
        self._assert_200(P_CLUSTER_SECRET, MEMBER_TOKEN)

    # --- AUTH-3: primary / context / cluster checked independently -----------

    def test_08_public_primary_with_private_context(self):
        self._assert_404(P_PUB_PRIMARY_PRIV_CONTEXT, OUTSIDER_TOKEN)
        self._assert_200(P_PUB_PRIMARY_PRIV_CONTEXT, MEMBER_TOKEN)

    def test_09_public_primary_with_secret_context(self):
        self._assert_404(P_PUB_PRIMARY_SECRET_CONTEXT, OUTSIDER_TOKEN)
        self._assert_200(P_PUB_PRIMARY_SECRET_CONTEXT, MEMBER_TOKEN)

    def test_10_private_primary_with_public_context(self):
        self._assert_404(P_PRIV_PRIMARY_PUB_CONTEXT, OUTSIDER_TOKEN)
        self._assert_200(P_PRIV_PRIMARY_PUB_CONTEXT, MEMBER_TOKEN)

    def test_11_public_primary_with_private_cluster_community(self):
        self._assert_404(P_PUB_PRIMARY_PRIV_CLUSTER, OUTSIDER_TOKEN)
        self._assert_200(P_PUB_PRIMARY_PRIV_CLUSTER, MEMBER_TOKEN)

    def test_12_multiple_identical_associations_are_checked_once(self):
        self._assert_404(P_MULTI_SAME_PRIV, OUTSIDER_TOKEN)
        body = self._assert_200(P_MULTI_SAME_PRIV, MEMBER_TOKEN)
        self.assertEqual(body["moment"]["primary_community_id"], C_PRIV)
        self.assertEqual(body["moment"]["context_community_id"], C_PRIV)

    def test_13_missing_and_orphaned_associations_fail_safely(self):
        # Explicit reference to a community that no longer exists.
        self._assert_404(P_MISSING_ASSOC, OUTSIDER_TOKEN)
        self._assert_200(P_MISSING_ASSOC, OWNER_TOKEN)
        # Cluster row that no longer exists: no community association at all,
        # so the ordinary campus post stays readable.
        self._assert_200(P_ORPHAN_CLUSTER, OUTSIDER_TOKEN)

    def test_14_owner_access_policy_is_unchanged(self):
        for moment_id in (
            P_PRIVATE_MOMENT,
            P_EXPLICIT_PRIV,
            P_EXPLICIT_SECRET,
            P_PUB_PRIMARY_PRIV_CONTEXT,
            P_MULTI_SAME_PRIV,
        ):
            self._assert_200(moment_id, OWNER_TOKEN)
        self._assert_404(P_PRIVATE_MOMENT, OUTSIDER_TOKEN)
        self._assert_404(P_PRIVATE_MOMENT, MEMBER_TOKEN)

    def test_15_response_does_not_leak_restricted_metadata(self):
        _status, _headers, body = _request_raw(
            "/api/moment/" + P_PUB_PRIMARY_PRIV_CONTEXT, token=MEMBER_TOKEN
        )
        moment = body["moment"]
        for leaked in ("cluster_id", "drop_id", "moderation_status", "is_private",
                       "location_city", "context_location", "email", "salt"):
            self.assertNotIn(leaked, moment, leaked)


if __name__ == "__main__":
    unittest.main(verbosity=2)
