"""Realmoji storage cleanup for failed reaction persistence (/api/react).

Cases:
  1. local upload succeeds and reaction succeeds -> file kept, rows written
  2. local upload succeeds, reaction persist fails -> exact new file removed,
     pre-existing files kept, 503 REACTION_NOT_SAVED, no rows
  3. upload fails -> no file, normal reaction still works
  4. cleanup failure -> 503 contract kept, residual logged, never false success
  5. Cloudinary upload/destroy mocked: exact public_id used, no guessing,
     cleanup failure reported as residual
"""
import base64
import contextlib
import io
import json
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import unittest
import zlib
from datetime import datetime, timedelta
from unittest import mock

os.environ["DATABASE_URL"] = ""
os.environ["ENVIRONMENT"] = "development"

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server
from server import KandidHandler

OWNER_TOKEN = "tok_cleanup_owner"
REACTOR_TOKEN = "tok_cleanup_reactor"
POST_ID = "p_cleanup"
CLOUD_URL = "https://res.cloudinary.com/demo_cloud/image/upload/v1/kandid/images/realmoji_mock_abc.png"
CLOUD_PUBLIC_ID = "kandid/images/realmoji_mock_abc"


def _png_data_url(size=12):
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * size for _ in range(size))

    def chunk(tag, data):
        body = struct.pack(">I", len(data)) + tag + data
        return body + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
           + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    return "data:image/png;base64," + base64.b64encode(png).decode()


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class ReactionStorageCleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_react_cleanup_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        cls._orig_static = server.STATIC_DIR
        cls._orig_cloud = (
            server.CLOUDINARY_URL,
            server.CLOUDINARY_CLOUD_NAME,
            server.CLOUDINARY_API_KEY,
            server.CLOUDINARY_API_SECRET,
        )
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "cleanup.db")
        server.init_db()
        conn = server.get_db()
        cur = conn.cursor()
        now = datetime.now().isoformat()
        fut = (datetime.now() + timedelta(days=1)).isoformat()
        for uid, name in (("u_owner", "Owner"), ("u_reactor", "Reactor")):
            cur.execute(
                "INSERT INTO users (id,email,handle,name,password_hash,salt) VALUES (?,?,?,?,?,?)",
                (uid, uid + "@cleanup.test", uid + "_h", name, "h", "s"),
            )
        for uid, tok in (("u_owner", OWNER_TOKEN), ("u_reactor", REACTOR_TOKEN)):
            cur.execute(
                "INSERT INTO sessions (id,token,user_id,expires_at,created_at) VALUES (?,?,?,?,?)",
                ("sess_" + uid, tok, uid, fut, now),
            )
        cur.execute(
            "INSERT INTO posts (id,user_id,author_name,author_handle,main_img,pip_img) VALUES (?,?,?,?,?,?)",
            (POST_ID, "u_owner", "Owner", "owner_h", "m.jpg", "p.jpg"),
        )
        conn.commit()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        server.DB_FILE = cls._orig_db
        server.DATABASE_URL = cls._orig_url
        server.STATIC_DIR = cls._orig_static
        (server.CLOUDINARY_URL, server.CLOUDINARY_CLOUD_NAME,
         server.CLOUDINARY_API_KEY, server.CLOUDINARY_API_SECRET) = cls._orig_cloud
        shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def setUp(self):
        server.CLOUDINARY_URL = ""
        server.CLOUDINARY_CLOUD_NAME = ""
        server.CLOUDINARY_API_KEY = ""
        server.CLOUDINARY_API_SECRET = ""
        self._upload_dir = tempfile.mkdtemp(prefix="kandid_cleanup_uploads_")
        server.STATIC_DIR = self._upload_dir
        conn = server.get_db()
        conn.execute("DELETE FROM reactions")
        conn.execute("DELETE FROM notifications")
        conn.commit()
        conn.close()

    def tearDown(self):
        server.STATIC_DIR = self._orig_static
        shutil.rmtree(self._upload_dir, ignore_errors=True)

    def _request(self, path, token=REACTOR_TOKEN, method="POST", body=None):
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
                c = s2.recv(8192)
                if not c:
                    break
                chunks.append(c)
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

    def _react(self, photo=None):
        body = {"postId": POST_ID, "emoji": "\U0001f525"}
        if photo is not None:
            body["customPhoto"] = photo
        return self._request("/api/react", body=body)

    def _counts(self):
        conn = server.get_db()
        reactions = len(list(conn.execute("SELECT 1 FROM reactions WHERE post_id = ?", (POST_ID,))))
        notifs = len(list(conn.execute("SELECT 1 FROM notifications WHERE target_id = ?", (POST_ID,))))
        conn.close()
        return reactions, notifs

    def _uploads(self):
        updir = os.path.join(self._upload_dir, "uploads")
        if not os.path.isdir(updir):
            return []
        return sorted(os.listdir(updir))

    def _block_reaction_insert(self):
        conn = server.get_db()
        conn.execute(
            "CREATE TRIGGER IF NOT EXISTS test_block_reaction_insert "
            "BEFORE INSERT ON reactions BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
        )
        conn.commit()
        conn.close()

    def _unblock_reaction_insert(self):
        conn = server.get_db()
        conn.execute("DROP TRIGGER IF EXISTS test_block_reaction_insert")
        conn.commit()
        conn.close()

    def test_01_local_upload_and_reaction_success_keeps_file(self):
        status, body = self._react(_png_data_url())
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("success"), body)
        self.assertTrue(body.get("photoUrl", "").startswith("/uploads/realmoji_"), body)
        files = self._uploads()
        self.assertEqual(len(files), 1, files)
        self.assertTrue(files[0].startswith("realmoji_"), files)
        self.assertEqual(self._counts(), (1, 1))

    def test_02_persist_failure_removes_only_new_upload(self):
        updir = os.path.join(self._upload_dir, "uploads")
        os.makedirs(updir, exist_ok=True)
        marker = os.path.join(updir, "user_owned_keep.png")
        with open(marker, "wb") as f:
            f.write(b"pre-existing")
        self._block_reaction_insert()
        try:
            status, body = self._react(_png_data_url())
            self.assertEqual(status, 503, body)
            self.assertFalse(body.get("success"), body)
            self.assertEqual(body.get("code"), "REACTION_NOT_SAVED", body)
            self.assertEqual(self._counts(), (0, 0))
            self.assertEqual(self._uploads(), ["user_owned_keep.png"])
            with open(marker, "rb") as f:
                self.assertEqual(f.read(), b"pre-existing")
        finally:
            self._unblock_reaction_insert()

    def test_03_upload_failure_creates_no_file_and_reaction_succeeds(self):
        status, body = self._react("data:image/png;base64,AAAA")
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("success"), body)
        self.assertEqual(body.get("photoUrl"), "")
        self.assertEqual(self._uploads(), [])
        self.assertEqual(self._counts(), (1, 1))

    def test_04_cleanup_failure_keeps_503_and_reports_residual(self):
        self._block_reaction_insert()
        buf = io.StringIO()
        try:
            with mock.patch.object(server.os, "remove", side_effect=OSError("simulated cleanup failure")):
                with contextlib.redirect_stdout(buf):
                    status, body = self._react(_png_data_url())
            self.assertEqual(status, 503, body)
            self.assertFalse(body.get("success"), body)
            self.assertEqual(body.get("code"), "REACTION_NOT_SAVED", body)
            self.assertEqual(self._counts(), (0, 0))
            self.assertEqual(len(self._uploads()), 1)
            self.assertIn("REALMOJI CLEANUP RESIDUAL", buf.getvalue())
        finally:
            self._unblock_reaction_insert()

    def _fake_upload(self, data_str, resource_type="image", folder="kandid/moments", with_meta=False):
        return {"url": CLOUD_URL, "public_id": CLOUD_PUBLIC_ID, "resource_type": resource_type}

    def test_05a_cloudinary_upload_success_keeps_asset(self):
        with mock.patch.object(server, "upload_to_cloudinary", side_effect=self._fake_upload):
            with mock.patch.object(server.urllib.request, "urlopen",
                                   side_effect=AssertionError("destroy must not run on success")):
                status, body = self._react(_png_data_url())
        self.assertEqual(status, 200, body)
        self.assertEqual(body.get("photoUrl"), CLOUD_URL)
        self.assertEqual(self._uploads(), [])
        self.assertEqual(self._counts(), (1, 1))

    def test_05b_cloudinary_persist_failure_destroys_exact_public_id(self):
        server.CLOUDINARY_CLOUD_NAME = "demo_cloud"
        server.CLOUDINARY_API_KEY = "demo_key"
        server.CLOUDINARY_API_SECRET = "demo_secret"
        calls = []

        def fake_urlopen(req, context=None, timeout=None):
            calls.append(req)
            return _FakeResponse({"result": "ok"})

        self._block_reaction_insert()
        buf = io.StringIO()
        try:
            with mock.patch.object(server, "upload_to_cloudinary", side_effect=self._fake_upload):
                with mock.patch.object(server.urllib.request, "urlopen", side_effect=fake_urlopen):
                    with contextlib.redirect_stdout(buf):
                        status, body = self._react(_png_data_url())
            self.assertEqual(status, 503, body)
            self.assertEqual(body.get("code"), "REACTION_NOT_SAVED", body)
            self.assertEqual(self._counts(), (0, 0))
            self.assertEqual(self._uploads(), [])
            self.assertEqual(len(calls), 1)
            self.assertTrue(calls[0].full_url.endswith("/image/destroy"), calls[0].full_url)
            fields = server.urllib.parse.parse_qs(calls[0].data.decode("utf-8"))
            self.assertEqual(fields.get("public_id"), [CLOUD_PUBLIC_ID])
            self.assertIn("signature", fields)
            self.assertNotIn("REALMOJI CLEANUP RESIDUAL", buf.getvalue())
        finally:
            self._unblock_reaction_insert()

    def test_05c_cloudinary_cleanup_failure_reports_residual(self):
        server.CLOUDINARY_CLOUD_NAME = "demo_cloud"
        server.CLOUDINARY_API_KEY = "demo_key"
        server.CLOUDINARY_API_SECRET = "demo_secret"
        calls = []

        def fake_urlopen(req, context=None, timeout=None):
            calls.append(req)
            return _FakeResponse({"result": "error"})

        self._block_reaction_insert()
        buf = io.StringIO()
        try:
            with mock.patch.object(server, "upload_to_cloudinary", side_effect=self._fake_upload):
                with mock.patch.object(server.urllib.request, "urlopen", side_effect=fake_urlopen):
                    with contextlib.redirect_stdout(buf):
                        status, body = self._react(_png_data_url())
            self.assertEqual(status, 503, body)
            self.assertEqual(body.get("code"), "REACTION_NOT_SAVED", body)
            self.assertEqual(self._counts(), (0, 0))
            self.assertEqual(len(calls), 1)
            self.assertIn("REALMOJI CLEANUP RESIDUAL", buf.getvalue())
        finally:
            self._unblock_reaction_insert()

    def test_05d_cloudinary_missing_public_id_never_guesses(self):
        def upload_without_id(data_str, resource_type="image", folder="kandid/moments", with_meta=False):
            return {"url": CLOUD_URL, "public_id": "", "resource_type": resource_type}

        self._block_reaction_insert()
        buf = io.StringIO()
        try:
            with mock.patch.object(server, "upload_to_cloudinary", side_effect=upload_without_id):
                with mock.patch.object(server.urllib.request, "urlopen",
                                       side_effect=AssertionError("must not call destroy without public_id")):
                    with contextlib.redirect_stdout(buf):
                        status, body = self._react(_png_data_url())
            self.assertEqual(status, 503, body)
            self.assertEqual(body.get("code"), "REACTION_NOT_SAVED", body)
            self.assertEqual(self._counts(), (0, 0))
            self.assertIn("REALMOJI CLEANUP RESIDUAL", buf.getvalue())
            self.assertIn("refusing to guess", buf.getvalue())
        finally:
            self._unblock_reaction_insert()


if __name__ == "__main__":
    unittest.main(verbosity=2)
