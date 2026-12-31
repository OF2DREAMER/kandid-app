"""Authorization parity between POST /api/react and GET /api/moment/<id>.

Every shared rule asserts the two endpoints make the same allow/reject
decision. Documented differences are status codes only (blocked, moderated,
suspended), plus two intentional fail-closed denials where reactions are
stricter: an explicit community_suspensions row also denies a public community
moment, and a malformed (non-string) cluster reference denies reactions while
retrieval ignores an unresolvable cluster id.
"""
import base64
import json
import os
import shutil
import socket
import struct
import tempfile
import threading
import unittest
import zlib
from datetime import datetime, timedelta

import server
from server import KandidHandler

OWNER_TOKEN = "tok_parity_owner"
OTHER_TOKEN = "tok_parity_other"
ADMIN_TOKEN = "tok_parity_admin"
FOUNDER_TOKEN = "tok_parity_founder"
MEMBER_TOKEN = "tok_parity_member"
SUSP_TOKEN = "tok_parity_susp"


def _png_data_url(size=12):
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * size for _ in range(size))

    def chunk(tag, data):
        body = struct.pack(">I", len(data)) + tag + data
        return body + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
           + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    return "data:image/png;base64," + base64.b64encode(png).decode()


class ReactionAuthorizationParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_react_parity_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        cls._orig_static = server.STATIC_DIR
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "parity.db")
        server.init_db()

        conn = server.get_db()
        cur = conn.cursor()
        now = datetime.now().isoformat()
        fut = (datetime.now() + timedelta(days=1)).isoformat()
        for uid, role in (("u_owner", "user"), ("u_other", "user"),
                          ("u_admin", "admin"), ("u_founder", "founder"),
                          ("u_member", "user"), ("u_susp", "user")):
            cur.execute(
                "INSERT INTO users (id,email,handle,name,password_hash,salt,role) VALUES (?,?,?,?,?,?,?)",
                (uid, uid + "@parity.test", uid + "_h", uid, "h", "s", role),
            )
        for uid, tok in (("u_owner", OWNER_TOKEN), ("u_other", OTHER_TOKEN),
                         ("u_admin", ADMIN_TOKEN), ("u_founder", FOUNDER_TOKEN),
                         ("u_member", MEMBER_TOKEN), ("u_susp", SUSP_TOKEN)):
            cur.execute(
                "INSERT INTO sessions (id,token,user_id,expires_at,created_at) VALUES (?,?,?,?,?)",
                ("sess_" + uid, tok, uid, fut, now),
            )
        conn.commit()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        server.DB_FILE = cls._orig_db
        server.DATABASE_URL = cls._orig_url
        server.STATIC_DIR = cls._orig_static
        shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def setUp(self):
        server.rate_limiter.clear()
        conn = server.get_db()
        for table in ("reactions", "notifications", "blocks", "community_suspensions",
                      "community_members", "moment_cluster_members", "moment_clusters",
                      "posts", "communities"):
            conn.execute("DELETE FROM " + table)
        conn.commit()
        conn.close()

    # --- helpers ---------------------------------------------------------
    def _request(self, path, token=None, method="GET", body=None):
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
            try:
                chunk = s2.recv(8192)
                if not chunk:
                    break
                chunks.append(chunk)
            except socket.timeout:
                break
        s2.close()
        t.join(timeout=5.0)
        raw = b"".join(chunks).decode("utf-8", "replace")
        head, _, payload = raw.partition("\r\n\r\n")
        status = int(head.splitlines()[0].split()[1])
        try:
            parsed = json.loads(payload)
        except Exception:
            parsed = payload
        return status, parsed

    def _react(self, post_id, token=OTHER_TOKEN, emoji="🔥", photo=None):
        body = {"postId": post_id, "emoji": emoji}
        if photo:
            body["customPhoto"] = photo
        return self._request("/api/react", token=token, method="POST", body=body)

    def _get(self, post_id, token=OTHER_TOKEN):
        return self._request("/api/moment/" + post_id, token=token)

    def _post(self, pid, **kw):
        conn = server.get_db()
        cols = ["id", "user_id", "author_name", "author_handle", "main_img", "pip_img"]
        vals = [pid, "u_owner", "Owner User", "owner_handle", "main.jpg", "pip.jpg"]
        for key, value in kw.items():
            cols.append(key)
            vals.append(value)
        conn.execute(
            "INSERT INTO posts (%s) VALUES (%s)" % (",".join(cols), ",".join("?" * len(cols))),
            vals,
        )
        conn.commit()
        conn.close()

    def _community(self, cid, visibility, creator="u_owner", moderation="active"):
        conn = server.get_db()
        conn.execute(
            "INSERT INTO communities (id,name,visibility,creator_id,moderation_status) VALUES (?,?,?,?,?)",
            (cid, "Community " + cid, visibility, creator, moderation),
        )
        conn.commit()
        conn.close()

    def _member(self, cid, uid, status="active"):
        conn = server.get_db()
        conn.execute(
            "INSERT INTO community_members (community_id,user_id,role,status) VALUES (?,?,?,?)",
            (cid, uid, "member", status),
        )
        conn.commit()
        conn.close()

    def _counts(self, post_id):
        conn = server.get_db()
        reactions = len(list(conn.execute("SELECT 1 FROM reactions WHERE post_id = ?", (post_id,))))
        notifs = len(list(conn.execute("SELECT 1 FROM notifications WHERE target_id = ?", (post_id,))))
        conn.close()
        return reactions, notifs

    def _assert_rejected(self, post_id, token=OTHER_TOKEN):
        status, body = self._react(post_id, token=token)
        self.assertGreaterEqual(status, 400, body)
        self.assertFalse(body.get("success"), body)
        self.assertEqual(self._counts(post_id), (0, 0), "no reaction and no notification")
        get_status, _ = self._get(post_id, token=token)
        self.assertGreaterEqual(get_status, 400, "retrieval must reject the same moment")
        return status, get_status

    # --- F1 --------------------------------------------------------------
    def test_01_missing_community_association_rejected(self):
        self._post("p_missing", primary_community_id="c_does_not_exist", circle="community")
        react_status, get_status = self._assert_rejected("p_missing")
        self.assertEqual(react_status, 404)
        self.assertEqual(get_status, 404)
        # The author keeps access to their own moment, exactly like retrieval.
        self.assertEqual(self._react("p_missing", token=OWNER_TOKEN)[0], 200)
        self.assertEqual(self._get("p_missing", token=OWNER_TOKEN)[0], 200)

    def test_01b_valid_community_association_preserved(self):
        self._community("c_public", "public")
        self._post("p_valid", primary_community_id="c_public")
        status, body = self._react("p_valid")
        self.assertEqual(status, 200, body)
        self.assertEqual(self._counts("p_valid"), (1, 1))

    # --- F2 --------------------------------------------------------------
    def test_02_drop_moment_rejected(self):
        self._post("p_drop", drop_id="drop_1")
        react_status, get_status = self._assert_rejected("p_drop")
        self.assertEqual(react_status, 404)
        self.assertEqual(get_status, 404)

    def test_02b_normal_moment_still_works(self):
        self._post("p_normal")
        status, body = self._react("p_normal")
        self.assertEqual(status, 200, body)
        self.assertEqual(self._counts("p_normal"), (1, 1))

    # --- F3 --------------------------------------------------------------
    def test_03_perspective_moment_rejected(self):
        self._post("p_persp", cluster_id="cl_persp")
        conn = server.get_db()
        conn.execute(
            "INSERT INTO moment_clusters (id,originator_moment_id,originator_user_id,visibility) VALUES (?,?,?,?)",
            ("cl_persp", "p_persp", "u_owner", "public"),
        )
        conn.execute(
            "INSERT INTO moment_cluster_members (id,cluster_id,moment_id,user_id,participation_type) VALUES (?,?,?,?,?)",
            ("mcm_persp", "cl_persp", "p_persp", "u_owner", "perspective"),
        )
        conn.commit()
        conn.close()
        react_status, get_status = self._assert_rejected("p_persp")
        self.assertEqual(react_status, 404)
        self.assertEqual(get_status, 404)
        # Retrieval lets the author read their own perspective moment.
        self.assertEqual(self._react("p_persp", token=OWNER_TOKEN)[0], 200)
        self.assertEqual(self._get("p_persp", token=OWNER_TOKEN)[0], 200)

    def test_03b_other_participation_type_preserved(self):
        self._post("p_attend", cluster_id="cl_attend")
        conn = server.get_db()
        conn.execute(
            "INSERT INTO moment_clusters (id,originator_moment_id,originator_user_id,visibility) VALUES (?,?,?,?)",
            ("cl_attend", "p_attend", "u_owner", "public"),
        )
        conn.execute(
            "INSERT INTO moment_cluster_members (id,cluster_id,moment_id,user_id,participation_type) VALUES (?,?,?,?,?)",
            ("mcm_attend", "cl_attend", "p_attend", "u_owner", "attended"),
        )
        conn.commit()
        conn.close()
        status, body = self._react("p_attend")
        self.assertEqual(status, 200, body)

    # --- F4 --------------------------------------------------------------
    def test_04_platform_role_grants_no_community_bypass(self):
        self._community("c_secret", "secret")
        self._post("p_secret", primary_community_id="c_secret")

        for token, label in ((ADMIN_TOKEN, "admin"), (FOUNDER_TOKEN, "founder"), (OTHER_TOKEN, "non-member")):
            status, body = self._react("p_secret", token=token)
            self.assertEqual(status, 404, (label, body))
            get_status, _ = self._get("p_secret", token=token)
            self.assertEqual(get_status, 404, label)
            self.assertEqual(self._counts("p_secret"), (0, 0), label)

        status, body = self._react("p_secret", token=OWNER_TOKEN)
        self.assertEqual(status, 200, body)

        self._member("c_secret", "u_member")
        status, body = self._react("p_secret", token=MEMBER_TOKEN)
        self.assertEqual(status, 200, body)

        # A non-active membership row is not a member: retrieval parity (404).
        self._member("c_secret", "u_susp", status="suspended")
        status, body = self._react("p_secret", token=SUSP_TOKEN)
        self.assertEqual(status, 404, body)
        get_status, _ = self._get("p_secret", token=SUSP_TOKEN)
        self.assertEqual(get_status, 404)

        # An explicit community suspension keeps the existing 403 contract.
        conn = server.get_db()
        conn.execute(
            "INSERT INTO community_suspensions (user_id, community_id) VALUES (?, ?)",
            ("u_susp", "c_secret"),
        )
        conn.commit()
        conn.close()
        status, body = self._react("p_secret", token=SUSP_TOKEN)
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "COMMUNITY_SUSPENDED", body)
        get_status, _ = self._get("p_secret", token=SUSP_TOKEN)
        self.assertEqual(get_status, 404)

    def test_04b_private_community_matches_retrieval(self):
        self._community("c_private", "private")
        self._post("p_private_comm", primary_community_id="c_private")
        react_status, get_status = self._assert_rejected("p_private_comm")
        self.assertEqual(react_status, 404)
        self.assertEqual(get_status, 404)

    # --- F5 --------------------------------------------------------------
    def test_05_campus_name_is_not_an_authorization_input(self):
        self._community("c_hidden", "private")
        conn = server.get_db()
        conn.execute("UPDATE communities SET name = ? WHERE id = ?", ("Hidden Campus", "c_hidden"))
        conn.commit()
        conn.close()
        self._post("p_campus", campus="Hidden Campus")
        status, body = self._react("p_campus")
        self.assertEqual(status, 200, body)
        get_status, _ = self._get("p_campus")
        self.assertEqual(get_status, 200)

    # --- F7 --------------------------------------------------------------
    def test_06_malformed_community_identifier_rejected(self):
        self._post("p_null", primary_community_id=None)
        self.assertEqual(self._react("p_null")[0], 200)

        self._post("p_empty", primary_community_id="")
        self.assertEqual(self._react("p_empty")[0], 200)

        self._post("p_blank", primary_community_id="   ")
        self.assertEqual(self._react("p_blank")[0], 200)

        self._post("p_int", primary_community_id=123)
        status, body = self._react("p_int")
        self.assertEqual(status, 404, body)
        self.assertEqual(self._counts("p_int"), (0, 0))

        self._post("p_invalid", primary_community_id="c_invalid_ref")
        status, body = self._react("p_invalid")
        self.assertEqual(status, 404, body)
        self.assertEqual(self._counts("p_invalid"), (0, 0))

        self._community("c_ok", "public")
        self._post("p_ok", primary_community_id="c_ok")
        self.assertEqual(self._react("p_ok")[0], 200)

    # --- F6 --------------------------------------------------------------
    def test_07_realmoji_not_written_before_authorization(self):
        upload_dir = tempfile.mkdtemp(prefix="kandid_uploads_")
        server.STATIC_DIR = upload_dir
        try:
            photo = _png_data_url()

            self._post("p_rm_public")
            self._post("p_rm_private", is_private=1)
            self._community("c_rm_secret", "secret")
            self._post("p_rm_secret", primary_community_id="c_rm_secret")

            conn = server.get_db()
            conn.execute("INSERT INTO blocks (user_id, blocked_user_id) VALUES (?, ?)", ("u_owner", "u_other"))
            conn.commit()
            conn.close()

            status, body = self._react("p_rm_public", photo=photo)
            self.assertEqual(status, 403, body)
            self.assertEqual(body.get("code"), "BLOCKED", body)
            self.assertEqual(os.listdir(os.path.join(upload_dir, "uploads")) if os.path.isdir(os.path.join(upload_dir, "uploads")) else [], [])

            conn = server.get_db()
            conn.execute("DELETE FROM blocks")
            conn.commit()
            conn.close()

            status, body = self._react("p_rm_private", photo=photo)
            self.assertEqual(status, 404, body)
            self.assertFalse(os.path.isdir(os.path.join(upload_dir, "uploads")))

            status, body = self._react("p_rm_secret", photo=photo)
            self.assertEqual(status, 404, body)
            self.assertFalse(os.path.isdir(os.path.join(upload_dir, "uploads")))

            status, body = self._react("p_rm_public", photo=photo)
            self.assertEqual(status, 200, body)
            self.assertTrue(body.get("photoUrl", "").startswith("/uploads/"), body)
            files = os.listdir(os.path.join(upload_dir, "uploads"))
            self.assertEqual(len(files), 1)
            self.assertTrue(files[0].startswith("realmoji_"))

            status, body = self._react("p_rm_public", photo="data:image/png;base64,AAAA")
            self.assertEqual(status, 200, body)
            self.assertEqual(body.get("photoUrl"), "")
            self.assertEqual(len(os.listdir(os.path.join(upload_dir, "uploads"))), 1)
        finally:
            server.STATIC_DIR = self._orig_static
            shutil.rmtree(upload_dir, ignore_errors=True)

    # --- Matrix ----------------------------------------------------------
    def test_08_authorization_matrix_matches_retrieval(self):
        self._community("c_pub", "public")
        self._community("c_priv", "private")
        self._community("c_sec", "secret")
        self._community("c_mod", "public", moderation="suspended")
        self._member("c_sec", "u_member")

        cases = [
            ("public", dict(), OTHER_TOKEN),
            ("private moment", dict(is_private=1), OTHER_TOKEN),
            ("public community", dict(primary_community_id="c_pub"), OTHER_TOKEN),
            ("private community non-member", dict(primary_community_id="c_priv"), OTHER_TOKEN),
            ("secret community non-member", dict(primary_community_id="c_sec"), OTHER_TOKEN),
            ("secret community member", dict(primary_community_id="c_sec"), MEMBER_TOKEN),
            ("secret community creator", dict(primary_community_id="c_sec"), OWNER_TOKEN),
            ("secret community admin", dict(primary_community_id="c_sec"), ADMIN_TOKEN),
            ("secret community founder", dict(primary_community_id="c_sec"), FOUNDER_TOKEN),
            ("missing association", dict(primary_community_id="c_gone", circle="community"), OTHER_TOKEN),
            ("drop moment", dict(drop_id="d1"), OTHER_TOKEN),
            ("moderated community", dict(primary_community_id="c_mod"), OTHER_TOKEN),
            ("moderated moment", dict(moderation_status="hidden"), OTHER_TOKEN),
        ]
        for index, (label, fields, token) in enumerate(cases):
            pid = "p_matrix_%d" % index
            self._post(pid, **fields)
            react_status, _ = self._react(pid, token=token)
            get_status, _ = self._get(pid, token=token)
            react_ok = react_status < 400
            get_ok = get_status < 400
            self.assertEqual(react_ok, get_ok, "%s: react=%s get=%s" % (label, react_status, get_status))
            if not react_ok:
                self.assertEqual(self._counts(pid), (0, 0), label)

        # Blocked user: both reject (documented status difference).
        self._post("p_matrix_block")
        conn = server.get_db()
        conn.execute("INSERT INTO blocks (user_id, blocked_user_id) VALUES (?, ?)", ("u_owner", "u_other"))
        conn.commit()
        conn.close()
        react_status, _ = self._react("p_matrix_block")
        get_status, _ = self._get("p_matrix_block")
        self.assertEqual(react_status, 403)
        self.assertEqual(get_status, 404)
        self.assertEqual(self._counts("p_matrix_block"), (0, 0))

    # --- P2-1 mixed-case moderation --------------------------------------
    def test_09_mixed_case_moderation_rejected_before_side_effects(self):
        upload_dir = tempfile.mkdtemp(prefix="kandid_mod_uploads_")
        server.STATIC_DIR = upload_dir
        try:
            photo = _png_data_url()
            variants = (
                "hidden", "Hidden", "HIDDEN",
                "removed", "Removed", "REMOVED",
                "suspended", "Suspended", "SUSPENDED",
            )
            for index, value in enumerate(variants):
                pid = "p_mod_%d" % index
                self._post(pid, moderation_status=value)
                status, body = self._react(pid, photo=photo)
                self.assertEqual(status, 403, (value, body))
                self.assertFalse(body.get("success"), (value, body))
                self.assertEqual(body.get("code"), "MOMENT_MODERATED", (value, body))
                self.assertEqual(self._counts(pid), (0, 0), value)
                get_status, get_body = self._get(pid)
                self.assertEqual(get_status, 404, (value, get_body))
                self.assertFalse(os.path.isdir(os.path.join(upload_dir, "uploads")), value)
        finally:
            server.STATIC_DIR = self._orig_static
            shutil.rmtree(upload_dir, ignore_errors=True)

    # --- P3-2 intentional stricter denial for explicit suspension ----------
    def test_10_public_community_explicit_suspension_reaction_denied(self):
        self._community("c_pub_susp", "public")
        self._post("p_pub_susp", primary_community_id="c_pub_susp")
        conn = server.get_db()
        conn.execute(
            "INSERT INTO community_suspensions (id, community_id, user_id) VALUES (?,?,?)",
            ("susp_pub_1", "c_pub_susp", "u_other"),
        )
        conn.commit()
        conn.close()

        status, body = self._react("p_pub_susp")
        self.assertEqual(status, 403, body)
        self.assertFalse(body.get("success"), body)
        self.assertEqual(body.get("code"), "COMMUNITY_SUSPENDED", body)
        self.assertEqual(self._counts("p_pub_susp"), (0, 0))

        # Retrieval is intentionally unchanged and still allows the public
        # moment. The reaction endpoint is the stricter fail-closed endpoint.
        get_status, get_body = self._get("p_pub_susp")
        self.assertEqual(get_status, 200, get_body)

    # --- Owner Drop and malformed association references ------------------
    def test_11_owner_drop_and_malformed_refs_denied(self):
        self._post("p_owner_drop", drop_id="drop_owner")
        self.assertEqual(self._react("p_owner_drop", token=OWNER_TOKEN)[0], 404)
        self.assertEqual(self._get("p_owner_drop", token=OWNER_TOKEN)[0], 404)
        self.assertEqual(self._counts("p_owner_drop"), (0, 0))

        self.assertEqual(server._moment_ref("  c1  "), ("c1", False))
        self.assertEqual(server._moment_ref(""), ("", False))
        self.assertEqual(server._moment_ref(None), ("", False))
        self.assertEqual(server._moment_ref(["c1"]), ("", True))
        self.assertEqual(server._moment_ref({"id": "c1"}), ("", True))
        self.assertEqual(server._moment_ref(123), ("", True))

        self._community("c_ref_ok", "public")
        self._post("p_bad_context", context_community_id=b"c_ref_ok")
        react_status, get_status = self._assert_rejected("p_bad_context")
        self.assertEqual(react_status, 404)
        self.assertEqual(get_status, 404)

        # Malformed cluster reference: reaction denies fail-closed. Retrieval
        # ignores the unresolvable cluster id (documented difference).
        self._post("p_bad_cluster", cluster_id=b"cl_malformed")
        status, body = self._react("p_bad_cluster")
        self.assertEqual(status, 404, body)
        self.assertEqual(self._counts("p_bad_cluster"), (0, 0))


if __name__ == "__main__":
    unittest.main(verbosity=2)
