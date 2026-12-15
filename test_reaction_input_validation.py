"""Malformed /api/react request fields are rejected with 400 before any DB or
storage side effect, and valid formats stay unchanged."""
import base64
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

os.environ["DATABASE_URL"] = ""
os.environ["ENVIRONMENT"] = "development"

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server
from server import KandidHandler

OWNER_TOKEN = "tok_val_owner"
REACTOR_TOKEN = "tok_val_reactor"
POST_ID = "p_validation"


def _png_data_url(size=12):
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * size for _ in range(size))

    def chunk(tag, data):
        body = struct.pack(">I", len(data)) + tag + data
        return body + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
           + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
    return "data:image/png;base64," + base64.b64encode(png).decode()


class ReactionInputValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_react_validation_")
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
        server.DB_FILE = os.path.join(cls._tmpdir, "validation.db")
        server.init_db()
        conn = server.get_db()
        cur = conn.cursor()
        now = datetime.now().isoformat()
        fut = (datetime.now() + timedelta(days=1)).isoformat()
        for uid in ("u_owner", "u_reactor"):
            cur.execute(
                "INSERT INTO users (id,email,handle,name,password_hash,salt) VALUES (?,?,?,?,?,?)",
                (uid, uid + "@val.test", uid + "_h", uid, "h", "s"),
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
        self._upload_dir = tempfile.mkdtemp(prefix="kandid_val_uploads_")
        server.STATIC_DIR = self._upload_dir
        conn = server.get_db()
        conn.execute("DELETE FROM reactions")
        conn.execute("DELETE FROM notifications")
        conn.commit()
        conn.close()
        self._photo = _png_data_url()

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

    def _react(self, body):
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

    def _assert_rejected(self, body, expected_code):
        status, parsed = self._react(body)
        self.assertEqual(status, 400, (body, parsed))
        self.assertFalse(parsed.get("success"), (body, parsed))
        self.assertEqual(parsed.get("code"), expected_code, (body, parsed))
        self.assertEqual(self._counts(), (0, 0), body)
        self.assertEqual(self._uploads(), [], body)

    def test_01_post_id_malformed_types_rejected(self):
        self._assert_rejected({"postId": ["p_validation"], "emoji": "\U0001f525"}, "INVALID_POST_ID")
        self._assert_rejected({"postId": {"id": "p_validation"}, "emoji": "\U0001f525"}, "INVALID_POST_ID")
        self._assert_rejected({"postId": 123, "emoji": "\U0001f525"}, "INVALID_POST_ID")
        self._assert_rejected({"postId": True, "emoji": "\U0001f525"}, "INVALID_POST_ID")

    def test_02_post_id_missing_or_null_rejected(self):
        status, parsed = self._react({"emoji": "\U0001f525"})
        self.assertEqual(status, 400, parsed)
        self.assertEqual(parsed.get("code"), "MISSING_POST_ID", parsed)
        status, parsed = self._react({"postId": None, "emoji": "\U0001f525"})
        self.assertEqual(status, 400, parsed)
        self.assertEqual(parsed.get("code"), "MISSING_POST_ID", parsed)
        status, parsed = self._react({"postId": "", "emoji": "\U0001f525"})
        self.assertEqual(status, 400, parsed)
        self.assertEqual(parsed.get("code"), "MISSING_POST_ID", parsed)
        self.assertEqual(self._counts(), (0, 0))
        self.assertEqual(self._uploads(), [])

    def test_03_custom_photo_malformed_types_rejected(self):
        for bad in (123, ["data:image/png;base64,AAAA"], {"uri": "data:image/png;base64,AAAA"}):
            self._assert_rejected(
                {"postId": POST_ID, "emoji": "\U0001f525", "customPhoto": bad},
                "INVALID_CUSTOM_PHOTO",
            )
        self._assert_rejected(
            {"postId": POST_ID, "emoji": "\U0001f525", "photo": 7},
            "INVALID_CUSTOM_PHOTO",
        )

    def test_04_null_optional_values_preserved(self):
        status, parsed = self._react(
            {"postId": POST_ID, "emoji": "\U0001f525", "customPhoto": None, "photo": None}
        )
        self.assertEqual(status, 200, parsed)
        self.assertTrue(parsed.get("success"), parsed)
        self.assertEqual(parsed.get("photoUrl"), "")
        self.assertEqual(self._uploads(), [])
        self.assertEqual(self._counts(), (1, 1))

    def test_05_valid_string_values_and_aliases_preserved(self):
        status, parsed = self._react(
            {"postId": POST_ID, "emoji": "\U0001f525", "customPhoto": self._photo}
        )
        self.assertEqual(status, 200, parsed)
        self.assertTrue(parsed.get("success"), parsed)
        self.assertTrue(parsed.get("photoUrl", "").startswith("/uploads/realmoji_"), parsed)
        self.assertEqual(len(self._uploads()), 1)
        self.assertEqual(self._counts(), (1, 1))

        for alias_body in (
            {"post_id": POST_ID, "emoji": "\U0001f525"},
            {"id": POST_ID, "emoji": "\U0001f525"},
            {"postId": POST_ID, "emoji": "\U0001f525", "photo": self._photo},
        ):
            conn = server.get_db()
            conn.execute("DELETE FROM reactions")
            conn.execute("DELETE FROM notifications")
            conn.commit()
            conn.close()
            status, parsed = self._react(alias_body)
            self.assertEqual(status, 200, (alias_body, parsed))
            self.assertTrue(parsed.get("success"), (alias_body, parsed))


if __name__ == "__main__":
    unittest.main(verbosity=2)
