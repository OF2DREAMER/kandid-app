#!/usr/bin/env python3
"""
Focused regression, security, concurrency, and PostgreSQL tests for
Cloudinary-authenticated chat attachments migration.
"""

import base64
import hashlib
import http.client
import io
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer
from unittest.mock import patch

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import server
from server import KandidHandler


TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\rIDATx\x9cc`\x00\x00\x00"
    b"\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)
# Minimal 1x1 JPEG with SOF0 header for dimension validation
TINY_JPG = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    b"\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00\xff\xd9"
)
# Minimal 1x1 GIF89a
TINY_GIF = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"


def _data_uri(raw_bytes, mime="image/png"):
    return f"data:{mime};base64,{base64.b64encode(raw_bytes).decode('ascii')}"


class _MockHttpResp:
    def __init__(self, status=200, body=b"", headers=None):
        self.status = status
        self._buf = io.BytesIO(body)
        self.headers = headers or {}

    def read(self, n=-1):
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeCloudinaryBackend:
    """In-memory fake Cloudinary server verifying signing, endpoints, and failure injection."""

    def __init__(self, cloud_name="cloud_demo", api_key="key_demo_123", api_secret="sec_demo_xyz"):
        self.cloud_name = cloud_name
        self.api_key = api_key
        self.api_secret = api_secret
        self.assets = {}  # (type, public_id, format) -> bytes
        self.upload_calls = []
        self.download_calls = []
        self.destroy_calls = []
        self.upload_error = None
        self.download_error = None
        self.destroy_error = None
        self.download_content_type = None
        self.download_body_override = None
        self.destroy_hook = None
        self._lock = threading.Lock()

    def env_patch(self):
        return patch.dict(
            os.environ,
            {
                "CLOUDINARY_CLOUD_NAME": self.cloud_name,
                "CLOUDINARY_API_KEY": self.api_key,
                "CLOUDINARY_API_SECRET": self.api_secret,
            },
            clear=False,
        )

    def urlopen(self, req, context=None, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        parsed = urllib.parse.urlsplit(url)
        if parsed.netloc != "api.cloudinary.com":
            raise AssertionError(f"Unexpected remote URL: {url}")

        path = parsed.path
        if path == f"/v1_1/{self.cloud_name}/image/upload":
            form = dict(urllib.parse.parse_qsl(req.data.decode("utf-8")))
            with self._lock:
                self.upload_calls.append({"url": url, "form": dict(form)})
                if self.upload_error is not None:
                    err = self.upload_error
                    raise err() if callable(err) else err
            # Verify signature per Cloudinary alphabetical signing spec
            expected_sig = server._sign_cloudinary_params(
                {k: v for k, v in form.items() if k not in ("file", "api_key", "signature")},
                self.api_secret,
            )
            if form.get("signature") != expected_sig:
                raise urllib.error.HTTPError(url, 401, "Invalid signature", {}, io.BytesIO(b"bad sig"))
            if form.get("type") != "authenticated":
                raise AssertionError(f"Expected type=authenticated, got {form.get('type')!r}")
            folder = form.get("folder", "").strip("/")
            pub_leaf = form.get("public_id", "").strip("/")
            full_pub = f"{folder}/{pub_leaf}" if folder else pub_leaf
            file_uri = form.get("file", "")
            hdr, b64 = file_uri.split(",", 1)
            raw_bytes = base64.b64decode(b64)
            fmt = "png" if "png" in hdr else ("gif" if "gif" in hdr else ("webp" if "webp" in hdr else "jpg"))
            with self._lock:
                self.assets[("authenticated", full_pub, fmt)] = raw_bytes
            resp_obj = {
                "public_id": full_pub,
                "format": fmt,
                "version": 1734123456,
                "type": "authenticated",
                "secure_url": f"https://res.cloudinary.com/{self.cloud_name}/image/authenticated/s--fake--/v1734123456/{full_pub}.{fmt}",
            }
            return _MockHttpResp(200, json.dumps(resp_obj).encode("utf-8"), {"Content-Type": "application/json"})

        if path == f"/v1_1/{self.cloud_name}/image/download":
            q = dict(urllib.parse.parse_qsl(parsed.query))
            with self._lock:
                self.download_calls.append({"url": url, "query": dict(q)})
                if self.download_error is not None:
                    err = self.download_error
                    raise err() if callable(err) else err
            expected_sig = server._sign_cloudinary_params(
                {k: v for k, v in q.items() if k not in ("api_key", "signature")},
                self.api_secret,
            )
            if q.get("signature") != expected_sig or q.get("api_key") != self.api_key:
                raise urllib.error.HTTPError(url, 401, "Invalid download sig", {}, io.BytesIO(b"bad sig"))
            expires_at = int(q.get("expires_at", "0"))
            if expires_at <= int(time.time()):
                raise urllib.error.HTTPError(url, 401, "Expired", {}, io.BytesIO(b"expired"))
            if q.get("type") != "authenticated":
                raise AssertionError(f"Expected authenticated download type, got {q.get('type')!r}")
            pub = q.get("public_id", "")
            fmt = q.get("format", "")
            with self._lock:
                data = self.download_body_override if self.download_body_override is not None else self.assets.get(("authenticated", pub, fmt))
                ct_override = self.download_content_type
            if data is None:
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b"missing"))
            ct = ct_override or (f"image/{'jpeg' if fmt == 'jpg' else fmt}")
            return _MockHttpResp(200, data, {"Content-Type": ct, "Content-Length": str(len(data))})

        if path == f"/v1_1/{self.cloud_name}/image/destroy":
            form = dict(urllib.parse.parse_qsl(req.data.decode("utf-8")))
            hook = None
            with self._lock:
                self.destroy_calls.append({"url": url, "form": dict(form)})
                hook = self.destroy_hook
            if hook is not None:
                hook(form)
            with self._lock:
                if self.destroy_error is not None:
                    err = self.destroy_error
                    raise err() if callable(err) else err
            expected_sig = server._sign_cloudinary_params(
                {k: v for k, v in form.items() if k not in ("api_key", "signature")},
                self.api_secret,
            )
            if form.get("signature") != expected_sig or form.get("type") != "authenticated":
                raise urllib.error.HTTPError(url, 401, "Invalid destroy sig", {}, io.BytesIO(b"bad sig"))
            pub = form.get("public_id", "")
            removed = False
            with self._lock:
                for key in list(self.assets.keys()):
                    if key[0] == "authenticated" and key[1] == pub:
                        del self.assets[key]
                        removed = True
            return _MockHttpResp(200, json.dumps({"result": "ok" if removed else "not found"}).encode("utf-8"), {"Content-Type": "application/json"})

        raise urllib.error.HTTPError(url, 404, "Unknown endpoint", {}, io.BytesIO(b"unknown"))


class CloudinaryAndSqliteLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_chat_cloud_sqlite_")
        cls._orig_db_file = server.DB_FILE
        cls._orig_static_dir = server.STATIC_DIR
        cls._orig_db_url = server.DATABASE_URL
        cls._orig_env = server.ENVIRONMENT

        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "kandid_cloud_test.db")
        server.STATIC_DIR = cls._tmpdir
        server.ENVIRONMENT = "development"
        server.init_db()

        conn = server.get_db()
        pw_hash, pw_salt = server.hash_password("Pass123!")
        for uid, handle in [("u_alice", "alice"), ("u_bob", "bob"), ("u_charlie", "charlie"), ("u_eve", "eve")]:
            conn.execute(
                "INSERT INTO users (id, name, handle, email, password_hash, salt, role, email_verified, account_status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'student', 1, 'active')",
                (uid, handle.title(), handle, f"{handle}@example.com", pw_hash, pw_salt),
            )
            conn.execute(
                "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, '2099-01-01T00:00:00Z')",
                (f"s_{uid}", uid, f"tok_{handle}"),
            )
        for p1, p2 in [("u_alice", "u_bob"), ("u_alice", "u_charlie"), ("u_alice", "u_eve")]:
            conn.execute(
                "INSERT INTO friendships (id, user_id, friend_id, status) VALUES (?, ?, ?, 'connected')",
                (f"fr_{p1}_{p2}", p1, p2),
            )
        conn.commit()
        conn.close()

        cls._httpd = ThreadingHTTPServer(("127.0.0.1", 0), KandidHandler)
        cls._port = cls._httpd.server_address[1]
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

    def _req(self, path, method="GET", token="tok_alice", body=None, extra_headers=None):
        headers = dict(extra_headers or {})
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        hc = http.client.HTTPConnection("127.0.0.1", self._port, timeout=10)
        try:
            hc.request(method, path, body=data, headers=headers)
            resp = hc.getresponse()
            raw = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            ct = hdrs.get("content-type", "")
            if "application/json" in ct:
                return resp.status, json.loads(raw.decode("utf-8")), hdrs
            return resp.status, raw, hdrs
        finally:
            hc.close()

    def test_01_cloudinary_signing_endpoint_upload_proxy_and_no_leak(self):
        fake = _FakeCloudinaryBackend()
        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            st, up, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
                "partner_id": "u_bob",
                "data": _data_uri(TINY_PNG, "image/png"),
                "mime_type": "image/png",
            })
            self.assertEqual(st, 201, up)
            att = up["attachment"]
            att_url = att["url"]
            att_id = att["id"]
            self.assertEqual(att_url, f"/api/chat/attachments/{att_id}")
            self.assertNotIn("cloudinary", json.dumps(up).lower())

            # Verify exact upload endpoint and signed params
            self.assertEqual(len(fake.upload_calls), 1)
            ucall = fake.upload_calls[0]
            self.assertEqual(ucall["url"], "https://api.cloudinary.com/v1_1/cloud_demo/image/upload")
            self.assertEqual(ucall["form"]["type"], "authenticated")
            self.assertEqual(ucall["form"]["folder"], "kandid/chat_attachments")
            self.assertEqual(ucall["form"]["public_id"], att_id)

            # Verify DB row stores sentinel + metadata
            conn = server.get_db()
            row = dict(conn.execute("SELECT * FROM chat_attachments WHERE id = ?", (att_id,)).fetchone())
            conn.close()
            self.assertEqual(row["storage_provider"], "cloudinary")
            self.assertEqual(row["cloudinary_public_id"], f"kandid/chat_attachments/{att_id}")
            self.assertEqual(row["cloudinary_format"], "png")
            self.assertEqual(row["file_path"], f"cloudinary://authenticated/kandid/chat_attachments/{att_id}")

            # Verify server-side proxy GET returns image bytes, no-store, and zero Cloudinary leakage
            gst, gbody, ghdrs = self._req(att_url, method="GET", token="tok_bob")
            self.assertEqual(gst, 200)
            self.assertEqual(gbody, TINY_PNG)
            self.assertEqual(ghdrs.get("content-type"), "image/png")
            self.assertIn("no-store", ghdrs.get("cache-control", ""))
            self.assertEqual(ghdrs.get("x-content-type-options"), "nosniff")
            self.assertEqual(ghdrs.get("x-robots-tag"), "noindex, nofollow")
            ghdrs_no_csp = {k: v for k, v in ghdrs.items() if k != "content-security-policy"}
            hdr_blob = json.dumps(ghdrs_no_csp).lower()
            for leaked_token in ("cloudinary", "cloud_demo", "kandid/chat_attachments", "sec_demo_xyz", "key_demo_123", "signature"):
                self.assertNotIn(leaked_token, hdr_blob)
            self.assertIsNone(ghdrs.get("location"))

            # Verify short-lived expires_at (~60s) in download API call
            self.assertEqual(len(fake.download_calls), 1)
            dq = fake.download_calls[0]["query"]
            ttl = int(dq["expires_at"]) - int(dq["timestamp"])
            self.assertGreaterEqual(ttl, 30)
            self.assertLessEqual(ttl, 120)

    def test_02_proxy_error_handling_and_production_fail_closed(self):
        fake = _FakeCloudinaryBackend()
        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            st, up, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
                "partner_id": "u_bob", "data": _data_uri(TINY_JPG, "image/jpeg"),
            })
            self.assertEqual(st, 201, up)
            att_url = up["attachment"]["url"]

            # 404, 429->503, timeout->504, 500->502, oversized->502, bad type->502
            for injected, expected_code in [
                (lambda: urllib.error.HTTPError("https://api.cloudinary.com/...", 404, "missing", {}, io.BytesIO(b"")), 404),
                (lambda: urllib.error.HTTPError("https://api.cloudinary.com/...", 429, "limit", {}, io.BytesIO(b"")), 503),
                (lambda: TimeoutError("timed out"), 504),
                (lambda: urllib.error.HTTPError("https://api.cloudinary.com/...", 500, "err", {}, io.BytesIO(b"")), 502),
            ]:
                fake.download_error = injected
                gst, gdata, _ = self._req(att_url, method="GET", token="tok_bob")
                self.assertEqual(gst, expected_code)
                self.assertFalse(gdata["success"])
                self.assertNotIn("cloudinary", json.dumps(gdata).lower())
                self.assertNotIn("sec_demo_xyz", json.dumps(gdata))
            fake.download_error = None

            # Oversized body (>10 MB)
            fake.download_body_override = b"X" * (10 * 1024 * 1024 + 5)
            gst, gdata, _ = self._req(att_url, method="GET", token="tok_bob")
            self.assertEqual(gst, 502)
            fake.download_body_override = None

            # Non-image content-type
            fake.download_content_type = "text/html"
            gst, gdata, _ = self._req(att_url, method="GET", token="tok_bob")
            self.assertEqual(gst, 502)
            fake.download_content_type = None

        # Production fail-closed on missing creds or upstream failure (never fallback to disk)
        with patch.object(server, "is_production_env", return_value=True), \
             patch.dict(os.environ, {"CLOUDINARY_CLOUD_NAME": "", "CLOUDINARY_API_KEY": "", "CLOUDINARY_API_SECRET": "", "CLOUDINARY_URL": "", "CHAT_ATTACHMENTS_STORAGE": ""}):
            st, data, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
                "partner_id": "u_bob", "data": _data_uri(TINY_GIF, "image/gif"),
            })
            self.assertEqual(st, 503, data)
            self.assertEqual(data.get("error_code"), "ATTACHMENT_STORAGE_UNAVAILABLE")

        fake2 = _FakeCloudinaryBackend()
        fake2.upload_error = lambda: urllib.error.HTTPError("https://api.cloudinary.com/...", 429, "rate", {}, io.BytesIO(b""))
        with patch.object(server, "is_production_env", return_value=True), \
             fake2.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": ""}), \
             patch("urllib.request.urlopen", side_effect=fake2.urlopen):
            att_local_dir = os.path.join(self._tmpdir, "data", "chat_attachments")
            before_files = set(os.listdir(att_local_dir)) if os.path.isdir(att_local_dir) else set()
            st, data, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
                "partner_id": "u_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            after_files = set(os.listdir(att_local_dir)) if os.path.isdir(att_local_dir) else set()
            self.assertEqual(st, 503, data)
            self.assertEqual(before_files, after_files, "Production failure must never fall back to local disk")

        # Truncated corrupt image bytes rejected cleanly
        st, data, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
            "partner_id": "u_bob", "data": _data_uri(b"\x89PNG\r\n\x1a\ncorrupt", "image/png"),
        })
        self.assertEqual(st, 400, data)

    def test_03_authorization_hardening_and_group_blocks(self):
        fake = _FakeCloudinaryBackend()
        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            st, up, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
                "partner_id": "u_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            self.assertEqual(st, 201)
            att_id = up["attachment"]["id"]
            att_url = up["attachment"]["url"]

            # Non-owner (Bob) cannot attach Alice's uploaded att_id in POST /api/chat/send
            st_bob, d_bob, _ = self._req("/api/chat/send", method="POST", token="tok_bob", body={
                "receiverId": "u_alice", "message_type": "photo", "media_url": att_url, "content": "hijack",
            })
            self.assertEqual(st_bob, 403, d_bob)

            # Cross-conversation send (Alice -> Eve with Bob's att_id) rejected 403
            st_cross, d_cross, _ = self._req("/api/chat/send", method="POST", token="tok_alice", body={
                "receiverId": "u_eve", "message_type": "photo", "media_url": att_url, "content": "leak",
            })
            self.assertEqual(st_cross, 403, d_cross)

            # Random ID idempotency retry succeeds
            rid = "rnd_cloud_retry_001"
            s1, r1, _ = self._req("/api/chat/send", method="POST", token="tok_alice", body={
                "receiverId": "u_bob", "message_type": "photo", "media_url": att_url, "content": "ok", "random_id": rid,
            })
            s2, r2, _ = self._req("/api/chat/send", method="POST", token="tok_alice", body={
                "receiverId": "u_bob", "message_type": "photo", "media_url": att_url, "content": "ok", "random_id": rid,
            })
            self.assertEqual(s1, 201, r1)
            self.assertEqual(s2, 200, r2)
            self.assertTrue(r2.get("deduplicated"))

            # Remove permissive messages LIKE fallback check:
            # Even if a row referencing att_id exists for u_eve in messages, GET must still reject u_eve with 403.
            conn = server.get_db()
            conn.execute(
                "INSERT INTO messages (id, sender_id, receiver_id, content, created_at, message_type, media_url) "
                "VALUES ('m_legacy_leak', 'u_eve', 'u_bob', 'hi', '2026-01-01T00:00:00Z', 'photo', ?)",
                (att_url,),
            )
            conn.commit()
            conn.close()
            st_eve, d_eve, _ = self._req(att_url, method="GET", token="tok_eve")
            self.assertEqual(st_eve, 403, d_eve)

            # Group multi-participant block check: block between u_alice and 3rd participant u_charlie blocks GET
            grp_att = "att_0000111122223333"
            conn = server.get_db()
            conn.execute(
                "INSERT INTO chat_attachments (id, conversation_id, uploader_id, file_path, mime_type, file_size, "
                "created_at, storage_provider, cloudinary_public_id, cloudinary_format) "
                "VALUES (?, 'conv_u_alice:u_bob:u_charlie', 'u_bob', 'cloudinary://authenticated/kandid/chat_attachments/att_0000111122223333', "
                "'image/png', 10, '2026-01-01T00:00:00Z', 'cloudinary', 'kandid/chat_attachments/att_0000111122223333', 'png')",
                (grp_att,),
            )
            conn.execute("INSERT INTO blocks (user_id, blocked_user_id) VALUES ('u_charlie', 'u_alice')")
            conn.commit()
            conn.close()
            fake.assets[("authenticated", "kandid/chat_attachments/att_0000111122223333", "png")] = TINY_PNG
            st_grp, d_grp, _ = self._req(f"/api/chat/attachments/{grp_att}", method="GET", token="tok_alice")
            self.assertEqual(st_grp, 403, d_grp)
            conn = server.get_db()
            conn.execute("DELETE FROM blocks WHERE user_id = 'u_charlie' AND blocked_user_id = 'u_alice'")
            conn.commit()
            conn.close()
            st_grp_ok, d_grp_ok, _ = self._req(f"/api/chat/attachments/{grp_att}", method="GET", token="tok_alice")
            self.assertEqual(st_grp_ok, 200)
            # Clean up synthetic grp_att from test_03 before orphan sweep tests
            conn = server.get_db()
            conn.execute("DELETE FROM chat_attachments WHERE id = ?", (grp_att,))
            conn.commit()
            conn.close()

    def test_04_deletion_refcount_retry_orphan_and_rollback_compatibility(self):
        fake = _FakeCloudinaryBackend()
        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            # Upload shared attachment referenced by two messages m_s1 and m_s2
            _, up, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
                "partner_id": "u_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            att_id = up["attachment"]["id"]
            att_url = up["attachment"]["url"]
            _, sm1, _ = self._req("/api/chat/send", method="POST", token="tok_alice", body={
                "receiverId": "u_bob", "message_type": "photo", "media_url": att_url, "content": "one",
            })
            _, sm2, _ = self._req("/api/chat/send", method="POST", token="tok_alice", body={
                "receiverId": "u_bob", "message_type": "photo", "media_url": att_url, "content": "two",
            })
            m1_id, m2_id = sm1["message"]["id"], sm2["message"]["id"]

            # 1) for_me on m1 never destroys asset
            d_st, _, _ = self._req("/api/chat/messages/delete", method="POST", token="tok_alice", body={
                "message_ids": [m1_id], "type": "for_me",
            })
            self.assertEqual(d_st, 200)
            self.assertEqual(len(fake.destroy_calls), 0)
            self.assertEqual(self._req(att_url, method="GET", token="tok_bob")[0], 200)

            # 2) for_everyone on m1 clears tombstone media_url but retains asset while m2 still references it
            d_st2, _, _ = self._req("/api/chat/messages/delete", method="POST", token="tok_alice", body={
                "message_ids": [m1_id], "type": "for_everyone",
            })
            self.assertEqual(d_st2, 200)
            self.assertEqual(len(fake.destroy_calls), 0)
            conn = server.get_db()
            tomb_row = dict(conn.execute("SELECT is_deleted_for_everyone, media_url FROM messages WHERE id = ?", (m1_id,)).fetchone())
            conn.close()
            self.assertEqual(tomb_row["is_deleted_for_everyone"], 1)
            self.assertIsNone(tomb_row["media_url"])
            self.assertEqual(self._req(att_url, method="GET", token="tok_bob")[0], 200)

            # 3) Simulate Cloudinary 429 during final for_everyone on m2: HTTP delete still succeeds 200,
            # queue retains item, storage_deleted_at stays NULL, and subsequent cleanup retry deletes it cleanly!
            fake.destroy_error = lambda: urllib.error.HTTPError("https://api.cloudinary.com/...", 429, "limit", {}, io.BytesIO(b""))
            d_st3, d_res3, _ = self._req("/api/chat/messages/delete", method="POST", token="tok_alice", body={
                "message_ids": [m2_id], "type": "for_everyone",
            })
            self.assertEqual(d_st3, 200, d_res3)
            # Queued item must already deny GET 404 even before retry completes
            self.assertEqual(self._req(att_url, method="GET", token="tok_bob")[0], 404)
            conn = server.get_db()
            att_mid = dict(conn.execute("SELECT storage_deleted_at FROM chat_attachments WHERE id = ?", (att_id,)).fetchone())
            q_mid = dict(conn.execute("SELECT attempts, next_retry_at FROM chat_attachment_cleanup_queue WHERE att_id = ?", (att_id,)).fetchone())
            conn.close()
            self.assertIsNone(att_mid["storage_deleted_at"])
            self.assertEqual(q_mid["attempts"], 1)

            # Now heal Cloudinary and make queue entry due -> retry succeeds cleanly & marks storage_deleted_at
            fake.destroy_error = None
            conn = server.get_db()
            conn.execute("UPDATE chat_attachment_cleanup_queue SET next_retry_at = '2020-01-01T00:00:00.000000Z' WHERE att_id = ?", (att_id,))
            conn.commit()
            conn.close()
            res_retry = server._process_chat_attachment_cleanup_queue()
            self.assertEqual(res_retry["deleted"], 1)
            conn = server.get_db()
            att_done = dict(conn.execute("SELECT storage_deleted_at FROM chat_attachments WHERE id = ?", (att_id,)).fetchone())
            q_done = conn.execute("SELECT 1 FROM chat_attachment_cleanup_queue WHERE att_id = ?", (att_id,)).fetchone()
            conn.close()
            self.assertIsNotNone(att_done["storage_deleted_at"])
            self.assertIsNone(q_done)

            # Subsequent expiration cycles must NEVER trigger another Cloudinary destroy for this tombstone
            before_destroys = len(fake.destroy_calls)
            conn = server.get_db()
            server._run_chat_expiration_cycle(conn)
            conn.commit()
            conn.close()
            server._process_chat_attachment_cleanup_queue()
            self.assertEqual(len(fake.destroy_calls), before_destroys)

            # 4) Permanent delete when both sides deleted destroys asset immediately
            _, up_perm, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
                "partner_id": "u_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            perm_att_id = up_perm["attachment"]["id"]
            perm_url = up_perm["attachment"]["url"]
            _, sm_perm, _ = self._req("/api/chat/send", method="POST", token="tok_alice", body={
                "receiverId": "u_bob", "message_type": "photo", "media_url": perm_url, "content": "perm",
            })
            perm_mid = sm_perm["message"]["id"]
            self._req("/api/chat/messages/delete", method="POST", token="tok_alice", body={"message_ids": [perm_mid], "type": "for_me"})
            self._req("/api/chat/messages/delete", method="POST", token="tok_bob", body={"message_ids": [perm_mid], "type": "for_me"})
            # Alice permanently deletes -> Bob still in_trash -> kept!
            self._req("/api/chat/messages/permanent-delete", method="POST", token="tok_alice", body={"message_ids": [perm_mid]})
            self.assertEqual(len(fake.destroy_calls), before_destroys)
            # Bob permanently deletes -> both deleted -> purged & Cloudinary destroyed!
            self._req("/api/chat/messages/permanent-delete", method="POST", token="tok_bob", body={"message_ids": [perm_mid]})
            self.assertEqual(len(fake.destroy_calls), before_destroys + 1)
            conn = server.get_db()
            self.assertIsNone(conn.execute("SELECT 1 FROM messages WHERE id = ?", (perm_mid,)).fetchone())
            self.assertIsNotNone(conn.execute("SELECT storage_deleted_at FROM chat_attachments WHERE id = ?", (perm_att_id,)).fetchone()["storage_deleted_at"])
            conn.close()

            # 5) Unsent orphan cleanup: >24h orphan is destroyed; <24h unsent upload stays alive
            _, up_old, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
                "partner_id": "u_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            _, up_fresh, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
                "partner_id": "u_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            old_id, fresh_id = up_old["attachment"]["id"], up_fresh["attachment"]["id"]
            conn = server.get_db()
            conn.execute("UPDATE chat_attachments SET created_at = '2020-01-01T00:00:00.000000Z' WHERE id = ?", (old_id,))
            conn.commit()
            conn.close()
            conn = server.get_db()
            server._run_chat_expiration_cycle(conn)
            conn.commit()
            conn.close()
            server._process_chat_attachment_cleanup_queue()
            conn = server.get_db()
            self.assertIsNotNone(conn.execute("SELECT storage_deleted_at FROM chat_attachments WHERE id = ?", (old_id,)).fetchone()["storage_deleted_at"])
            self.assertIsNone(conn.execute("SELECT storage_deleted_at FROM chat_attachments WHERE id = ?", (fresh_id,)).fetchone()["storage_deleted_at"])
            conn.close()

            # 6) Rollback compatibility: switch CHAT_ATTACHMENTS_STORAGE=local, new upload writes local,
            # yet previously uploaded Cloudinary attachments still read 200!
            _, up_keep, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
                "partner_id": "u_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            keep_url = up_keep["attachment"]["url"]
            with patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "local"}):
                st_loc, up_loc, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
                    "partner_id": "u_bob", "data": _data_uri(TINY_PNG, "image/png"),
                })
                self.assertEqual(st_loc, 201)
                loc_url = up_loc["attachment"]["url"]
                self.assertEqual(self._req(loc_url, method="GET", token="tok_bob")[0], 200)
                # Cloudinary attachment uploaded before rollback still returns 200
                self.assertEqual(self._req(keep_url, method="GET", token="tok_bob")[0], 200)

        # Missing legacy local file returns clean 404 & commonpath rejects sibling dir
        evil_dir = os.path.join(self._tmpdir, "data", "chat_attachments_evil")
        os.makedirs(evil_dir, exist_ok=True)
        evil_file = os.path.join(evil_dir, "att_sibling_secret.png")
        with open(evil_file, "wb") as f:
            f.write(TINY_PNG)
        conn = server.get_db()
        conn.execute(
            "INSERT INTO chat_attachments (id, conversation_id, uploader_id, file_path, mime_type, file_size, created_at, storage_provider) "
            "VALUES ('att_sibling_secret', 'conv_u_alice:u_bob', 'u_alice', ?, 'image/png', 10, '2026-01-01T00:00:00Z', 'local')",
            (evil_file,),
        )
        conn.execute(
            "INSERT INTO chat_attachments (id, conversation_id, uploader_id, file_path, mime_type, file_size, created_at, storage_provider) "
            "VALUES ('att_missing_legacy', 'conv_u_alice:u_bob', 'u_alice', ?, 'image/png', 10, '2026-01-01T00:00:00Z', 'local')",
            (os.path.join(self._tmpdir, "data", "chat_attachments", "att_missing_legacy.png"),),
        )
        conn.commit()
        conn.close()
        self.assertEqual(self._req("/api/chat/attachments/att_sibling_secret", method="GET", token="tok_bob")[0], 404)
        self.assertEqual(self._req("/api/chat/attachments/att_missing_legacy", method="GET", token="tok_bob")[0], 404)

    def test_05_sqlite_unassisted_cycle_vs_concurrent_send(self):
        """Requirement 4: Unassisted _run_chat_expiration_cycle() / _chat_expiration_worker()
        uses BEGIN IMMEDIATE on SQLite without duplicate BEGIN and serializes safely with send.
        """
        fake = _FakeCloudinaryBackend()
        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            _, up_exp, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
                "partner_id": "u_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            aid_exp, url_exp = up_exp["attachment"]["id"], up_exp["attachment"]["url"]

            conn = server.get_db()
            conn.execute("UPDATE chat_attachments SET created_at = '2020-01-01T00:00:00.000000Z' WHERE id = ?", (aid_exp,))
            conn.commit()
            conn.close()

            # A: Verify _chat_expiration_worker() executes BEGIN IMMEDIATE exactly once (no duplicate BEGIN)
            # and blocks concurrent send via SQLite write lock until cycle commits.
            sql_log = []
            worker_in_tx = []
            cycle_entered_write = threading.Event()
            release_worker = threading.Event()
            orig_get_db = server.get_db
            orig_cycle = server._run_chat_expiration_cycle
            orig_sleep = server.time.sleep
            worker_tid = {}

            class _StopWorker(Exception):
                pass

            worker_err = []

            def worker_scoped_get_db():
                c = orig_get_db()
                if threading.get_ident() == worker_tid.get("id") and isinstance(c, sqlite3.Connection):
                    c.set_trace_callback(sql_log.append)
                return c

            def scoped_stop_sleep(sec):
                if threading.get_ident() == worker_tid.get("id"):
                    raise _StopWorker()
                return orig_sleep(sec)

            def capture_cycle(c):
                if threading.get_ident() == worker_tid.get("id"):
                    worker_in_tx.append(getattr(c, "in_transaction", None))
                    out = orig_cycle(c)
                    cycle_entered_write.set()
                    release_worker.wait(timeout=5)
                    return out
                return orig_cycle(c)

            def run_one_worker():
                worker_tid["id"] = threading.get_ident()
                try:
                    server._chat_expiration_worker()
                except _StopWorker:
                    pass
                except Exception as exc:
                    worker_err.append(exc)

            send_res_box = {}
            with patch.object(server, "get_db", side_effect=worker_scoped_get_db), \
                 patch.object(server, "_run_chat_expiration_cycle", side_effect=capture_cycle), \
                 patch.object(server.time, "sleep", side_effect=scoped_stop_sleep):
                t_w = threading.Thread(target=run_one_worker)
                t_w.start()
                self.assertTrue(cycle_entered_write.wait(timeout=5))
                # While worker holds BEGIN IMMEDIATE (before commit), start concurrent send in Thread 2
                t_s = threading.Thread(
                    target=lambda: send_res_box.update({"res": self._req("/api/chat/send", method="POST", token="tok_alice", body={
                        "receiverId": "u_bob", "message_type": "photo", "media_url": url_exp, "content": "race",
                    })})
                )
                t_s.start()
                orig_sleep(0.1)
                release_worker.set()
                t_w.join(timeout=5)
                t_s.join(timeout=5)

            self.assertEqual(worker_err, [])
            self.assertEqual(worker_in_tx, [True])
            self.assertEqual(send_res_box["res"][0], 404, send_res_box["res"])
            pre_commit_sql = sql_log[:sql_log.index("COMMIT")]
            begin_stmts = [s for s in pre_commit_sql if "BEGIN" in s.upper()]
            self.assertEqual(begin_stmts, ["BEGIN IMMEDIATE"], pre_commit_sql)

            # B: Send starts BEGIN IMMEDIATE first and pauses -> unassisted _run_chat_expiration_cycle waits
            # cleanly without SQLITE_BUSY and sees committed message for aid_keep (does NOT destroy aid_keep!).
            _, up_keep, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
                "partner_id": "u_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            aid_keep, url_keep = up_keep["attachment"]["id"], up_keep["attachment"]["url"]
            conn_chk = server.get_db()
            conn_chk.execute("UPDATE chat_attachments SET created_at = '2020-01-01T00:00:00.000000Z' WHERE id = ?", (aid_keep,))
            conn_chk.commit()
            conn_chk.close()

            send_paused = threading.Event()
            release_send = threading.Event()
            tls_hold = threading.local()

            class _SendHoldConn:
                def __init__(self, inner):
                    self._inner = inner

                def __getattr__(self, name):
                    return getattr(self._inner, name)

                def execute(self, sql, *args):
                    res = self._inner.execute(sql, *args)
                    if "INSERT INTO messages" in str(sql):
                        send_paused.set()
                        release_send.wait(timeout=5)
                    return res

                def commit(self):
                    return self._inner.commit()

                def rollback(self):
                    return self._inner.rollback()

                def close(self):
                    return self._inner.close()

            orig_do_post = server.KandidHandler.do_POST

            def tagged_do_post(handler_self):
                tls_hold.tag = handler_self.headers.get("X-Test-Tag", "")
                try:
                    return orig_do_post(handler_self)
                finally:
                    tls_hold.tag = ""

            def hooked_get_db():
                c = orig_get_db()
                if getattr(tls_hold, "tag", "") == "send_hold":
                    return _SendHoldConn(c)
                return c

            cycle_err = []
            send_done = {}

            def run_send_tx():
                send_done["res"] = self._req(
                    "/api/chat/send", method="POST", token="tok_alice",
                    body={"receiverId": "u_bob", "message_type": "photo", "media_url": url_keep, "content": "alive_sqlite"},
                    extra_headers={"X-Test-Tag": "send_hold"},
                )

            def run_cycle_tx():
                self.assertTrue(send_paused.wait(timeout=5))
                c = orig_get_db()
                try:
                    server._run_chat_expiration_cycle(c)
                    c.commit()
                except Exception as exc:
                    cycle_err.append(exc)
                finally:
                    c.close()

            with patch.object(server.KandidHandler, "do_POST", tagged_do_post), \
                 patch.object(server, "get_db", side_effect=hooked_get_db):
                ts = threading.Thread(target=run_send_tx)
                tc = threading.Thread(target=run_cycle_tx)
                ts.start()
                tc.start()
                time.sleep(0.1)
                release_send.set()
                ts.join(timeout=5)
                tc.join(timeout=5)

            self.assertEqual(cycle_err, [])
            self.assertEqual(send_done["res"][0], 201, send_done["res"])
            self.assertEqual(self._req(url_keep, method="GET", token="tok_bob")[0], 200)

    def test_06_worker_crash_lease_expiry_recovery_backlog_and_rowcount(self):
        """Requirements 5 & 6: Lease-expiry recovery after TX3 crash, >50 queue backlog target filtering,
        and rowcount guard against double-counting conditional deletes.
        """
        fake = _FakeCloudinaryBackend()
        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            # 1) Crash in TX3 after Cloudinary destroy succeeded -> lease expiry -> recovery cleanly deletes row
            _, up_c, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
                "partner_id": "u_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            aid_c, url_c = up_c["attachment"]["id"], up_c["attachment"]["url"]
            _, sm_c, _ = self._req("/api/chat/send", method="POST", token="tok_alice", body={
                "receiverId": "u_bob", "message_type": "photo", "media_url": url_c, "content": "crash",
            })
            mid_c = sm_c["message"]["id"]

            # Delete for_everyone while TX3 (in _process_chat_attachment_cleanup_queue) crashes on commit
            orig_get_db = server.get_db
            orig_destroy_fn = server._destroy_cloudinary_authenticated_asset
            destroy_completed = {"flag": False, "crashed": False}

            class _CrashOnTx3Commit:
                def __init__(self, inner):
                    self._inner = inner

                def __getattr__(self, name):
                    return getattr(self._inner, name)

                def commit(self):
                    raise RuntimeError("simulated DB crash before TX3 ack")

            def mark_destroy_done(pub_id):
                res = orig_destroy_fn(pub_id)
                if pub_id == f"kandid/chat_attachments/{aid_c}" and res[0]:
                    destroy_completed["flag"] = True
                return res

            def fail_tx3_get_db():
                c = orig_get_db()
                if destroy_completed["flag"] and not destroy_completed["crashed"]:
                    destroy_completed["crashed"] = True
                    return _CrashOnTx3Commit(c)
                return c

            with patch.object(server, "_destroy_cloudinary_authenticated_asset", side_effect=mark_destroy_done), \
                 patch.object(server, "get_db", side_effect=fail_tx3_get_db):
                st_d, d_res, _ = self._req("/api/chat/messages/delete", method="POST", token="tok_alice", body={
                    "message_ids": [mid_c], "type": "for_everyone",
                })
            self.assertEqual(st_d, 200, d_res)
            self.assertTrue(destroy_completed["crashed"])

            # Asset removed from fake Cloudinary, yet storage_deleted_at is STILL NULL & lease active!
            self.assertNotIn(("authenticated", f"kandid/chat_attachments/{aid_c}", "png"), fake.assets)
            self.assertEqual(self._req(url_c, method="GET", token="tok_bob")[0], 404)
            conn = server.get_db()
            att_mid = dict(conn.execute("SELECT storage_deleted_at FROM chat_attachments WHERE id = ?", (aid_c,)).fetchone())
            q_mid = dict(conn.execute("SELECT claim_token, lease_expires_at FROM chat_attachment_cleanup_queue WHERE att_id = ?", (aid_c,)).fetchone())
            conn.close()
            self.assertIsNone(att_mid["storage_deleted_at"])
            self.assertTrue(q_mid["claim_token"])
            self.assertTrue(q_mid["lease_expires_at"])

            # Before lease expiry, another worker run skips the leased row
            skip_res = server._process_chat_attachment_cleanup_queue(target_att_ids=[aid_c])
            self.assertEqual(skip_res["processed"], 0, skip_res)

            # After lease expires, recovery reclaims, calls destroy -> 'not found' -> completes cleanup
            conn = server.get_db()
            conn.execute("UPDATE chat_attachment_cleanup_queue SET lease_expires_at = '2020-01-01T00:00:00.000000Z' WHERE att_id = ?", (aid_c,))
            conn.commit()
            conn.close()
            rec_res = server._process_chat_attachment_cleanup_queue(target_att_ids=[aid_c])
            self.assertEqual(rec_res["deleted"], 1, rec_res)
            conn = server.get_db()
            self.assertIsNotNone(conn.execute("SELECT storage_deleted_at FROM chat_attachments WHERE id = ?", (aid_c,)).fetchone()["storage_deleted_at"])
            self.assertIsNone(conn.execute("SELECT 1 FROM chat_attachment_cleanup_queue WHERE att_id = ?", (aid_c,)).fetchone())
            conn.close()

            # 2) >50 unrelated overdue queue entries must NOT starve target_att_ids synchronous cleanup
            conn = server.get_db()
            for i in range(55):
                conn.execute(
                    "INSERT OR IGNORE INTO chat_attachment_cleanup_queue "
                    "(att_id, storage_provider, cloudinary_public_id, cloudinary_format, file_path, attempts, last_error, next_retry_at, created_at) "
                    "VALUES (?, 'local', '', '', '/nonexistent/old.png', 1, 'err', '2020-01-01T00:00:00.000000Z', '2020-01-01T00:00:00.000000Z')",
                    (f"att_backlog_{i:03d}",),
                )
            conn.commit()
            conn.close()

            _, up_tgt, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
                "partner_id": "u_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            aid_tgt, url_tgt = up_tgt["attachment"]["id"], up_tgt["attachment"]["url"]
            _, sm_tgt, _ = self._req("/api/chat/send", method="POST", token="tok_alice", body={
                "receiverId": "u_bob", "message_type": "photo", "media_url": url_tgt, "content": "targeted",
            })
            st_tgt, _, _ = self._req("/api/chat/messages/delete", method="POST", token="tok_alice", body={
                "message_ids": [sm_tgt["message"]["id"]], "type": "for_everyone",
            })
            self.assertEqual(st_tgt, 200)
            conn = server.get_db()
            self.assertIsNotNone(conn.execute("SELECT storage_deleted_at FROM chat_attachments WHERE id = ?", (aid_tgt,)).fetchone()["storage_deleted_at"])
            self.assertIsNone(conn.execute("SELECT 1 FROM chat_attachment_cleanup_queue WHERE att_id = ?", (aid_tgt,)).fetchone())
            backlog_cnt = conn.execute("SELECT COUNT(*) FROM chat_attachment_cleanup_queue WHERE att_id LIKE 'att_backlog_%'").fetchone()[0]
            self.assertEqual(backlog_cnt, 55)
            conn.execute("DELETE FROM chat_attachment_cleanup_queue WHERE att_id LIKE 'att_backlog_%'")
            conn.commit()
            conn.close()

            # 3) Conditional DELETE rowcount == 0 must not increment deleted counter
            _, up_rc, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
                "partner_id": "u_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            aid_rc = up_rc["attachment"]["id"]
            conn = server.get_db()
            server._enqueue_unreferenced_chat_attachments(conn, conn.cursor(), [aid_rc])
            conn.commit()
            conn.close()
            orig_destroy = server._destroy_cloudinary_authenticated_asset

            def steal_token_on_destroy(pub_id):
                ok, err = orig_destroy(pub_id)
                c2 = orig_get_db()
                c2.execute("DELETE FROM chat_attachment_cleanup_queue WHERE att_id = ?", (aid_rc,))
                c2.commit()
                c2.close()
                return ok, err

            with patch.object(server, "_destroy_cloudinary_authenticated_asset", side_effect=steal_token_on_destroy):
                rc_summary = server._process_chat_attachment_cleanup_queue(target_att_ids=[aid_rc])
            self.assertEqual(rc_summary["processed"], 1)
            self.assertEqual(rc_summary["deleted"], 0)

    def test_07_sqlite_7col_pre_migration_upgrade_and_legacy_read(self):
        """Requirement 7: SQLite pre-migration 7-column schema upgrades cleanly via init_db()
        and preserves legacy STATIC_DIR/data/chat_attachments/ file retrieval.
        """
        tmp_mig = tempfile.mkdtemp(prefix="kandid_sqlite_mig7_")
        orig_db = server.DB_FILE
        orig_static = server.STATIC_DIR
        try:
            db_mig = os.path.join(tmp_mig, "legacy.db")
            legacy_dir = os.path.join(tmp_mig, "data", "chat_attachments")
            os.makedirs(legacy_dir, exist_ok=True)
            legacy_file = os.path.join(legacy_dir, "att_legacy7col0001.png")
            with open(legacy_file, "wb") as f:
                f.write(TINY_PNG)

            # Build exact pre-migration 7-column SQLite table alongside users/sessions
            server.DB_FILE = db_mig
            server.STATIC_DIR = tmp_mig
            server.init_db()
            c = sqlite3.connect(db_mig)
            c.execute("DROP TABLE chat_attachments")
            c.execute("DROP TABLE chat_attachment_cleanup_queue")
            c.execute("""
                CREATE TABLE chat_attachments (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    uploader_id TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    mime_type TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (uploader_id) REFERENCES users(id) ON DELETE CASCADE
                );
            """)
            pw_h, pw_s = server.hash_password("Pass123!")
            for uid, tok in [("u_m1", "tok_m1"), ("u_m2", "tok_m2")]:
                c.execute(
                    "INSERT INTO users (id, name, handle, email, password_hash, salt, role, email_verified, account_status) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'student', 1, 'active')",
                    (uid, uid, uid, f"{uid}@ex.com", pw_h, pw_s),
                )
                c.execute("INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, '2099-01-01T00:00:00Z')", (f"s_{uid}", uid, tok))
            c.execute(
                "INSERT INTO chat_attachments (id, conversation_id, uploader_id, file_path, mime_type, file_size) "
                "VALUES ('att_legacy7col0001', 'conv_u_m1:u_m2', 'u_m1', ?, 'image/png', ?)",
                (legacy_file, len(TINY_PNG)),
            )
            c.commit()
            c.close()

            # Run init_db() to upgrade 7-column SQLite schema in place
            server.init_db()
            c2 = sqlite3.connect(db_mig)
            cols = {r[1] for r in c2.execute("PRAGMA table_info(chat_attachments)").fetchall()}
            q_exists = c2.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='chat_attachment_cleanup_queue'").fetchone()
            idx_exists = c2.execute("SELECT name FROM sqlite_master WHERE type='index' AND name='idx_chat_att_cleanup_retry'").fetchone()
            c2.close()
            for expected in ("storage_provider", "cloudinary_public_id", "cloudinary_format", "cloudinary_version", "storage_deleted_at"):
                self.assertIn(expected, cols)
            self.assertIsNotNone(q_exists)
            self.assertIsNotNone(idx_exists)

            # Verify migrated legacy attachment still reads 200 through the class HTTP server
            st, body, _ = self._req("/api/chat/attachments/att_legacy7col0001", method="GET", token="tok_m2")
            self.assertEqual(st, 200)
            self.assertEqual(body, TINY_PNG)
        finally:
            server.DB_FILE = orig_db
            server.STATIC_DIR = orig_static
            shutil.rmtree(tmp_mig, ignore_errors=True)

    def test_08_dev_storage_default_and_prod_fail_closed_behavior(self):
        """Requirement 8: Development without CHAT_ATTACHMENTS_STORAGE defaults to local even when
        Cloudinary credentials are configured; production remains Cloudinary-only and fails closed.
        """
        fake = _FakeCloudinaryBackend()
        with patch.object(server, "is_production_env", return_value=False), \
             fake.env_patch(), \
             patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": ""}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            self.assertEqual(server._get_chat_attachments_storage_mode(), "local")
            st, up, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
                "partner_id": "u_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            self.assertEqual(st, 201, up)
            self.assertEqual(len(fake.upload_calls), 0, "Dev default must not upload to Cloudinary automatically")
            aid = up["attachment"]["id"]
            conn = server.get_db()
            row = dict(conn.execute("SELECT storage_provider, file_path FROM chat_attachments WHERE id = ?", (aid,)).fetchone())
            conn.close()
            self.assertEqual(row["storage_provider"], "local")
            self.assertTrue(row["file_path"].startswith(os.path.join(self._tmpdir, "data", "chat_attachments")))
            self.assertEqual(self._req(up["attachment"]["url"], method="GET", token="tok_bob")[0], 200)

        # Explicit opt-in in dev still works for testing Cloudinary
        with patch.object(server, "is_production_env", return_value=False), \
             fake.env_patch(), \
             patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            self.assertEqual(server._get_chat_attachments_storage_mode(), "cloudinary")
            st_opt, _, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
                "partner_id": "u_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            self.assertEqual(st_opt, 201)
            self.assertEqual(len(fake.upload_calls), 1)

        # Production without explicit configuration defaults to cloudinary and fails closed if missing creds
        with patch.object(server, "is_production_env", return_value=True), \
             patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "", "CLOUDINARY_CLOUD_NAME": "", "CLOUDINARY_API_KEY": "", "CLOUDINARY_API_SECRET": "", "CLOUDINARY_URL": ""}):
            self.assertEqual(server._get_chat_attachments_storage_mode(), "cloudinary")
            st_p, d_p, _ = self._req("/api/chat/attachments", method="POST", token="tok_alice", body={
                "partner_id": "u_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            self.assertEqual(st_p, 503, d_p)
            self.assertEqual(d_p.get("error_code"), "ATTACHMENT_STORAGE_UNAVAILABLE")

    def test_09_legacy_path_containment_symlinks_and_unlink_safety(self):
        """Legacy local reads and unlinks enforce canonical realpath containment and block external symlinks."""
        safe_dir = os.path.join(server.STATIC_DIR, "data", "chat_attachments")
        os.makedirs(safe_dir, exist_ok=True)
        ext_dir = tempfile.mkdtemp(prefix="kandid_chat_ext_")
        self.addCleanup(shutil.rmtree, ext_dir, True)
        evil_sibling_dir = os.path.join(server.STATIC_DIR, "data", "chat_attachments_evil")
        os.makedirs(evil_sibling_dir, exist_ok=True)

        norm_file = os.path.join(safe_dir, "legacy_norm.png")
        with open(norm_file, "wb") as f:
            f.write(TINY_PNG)

        int_link = os.path.join(safe_dir, "legacy_int_link.png")
        os.symlink(norm_file, int_link)

        ext_secret = os.path.join(ext_dir, "outside_secret.png")
        with open(ext_secret, "wb") as f:
            f.write(b"OUTSIDE-SECRET-DATA")
        ext_link = os.path.join(safe_dir, "legacy_ext_link.png")
        os.symlink(ext_secret, ext_link)

        evil_sibling_file = os.path.join(evil_sibling_dir, "sibling.png")
        with open(evil_sibling_file, "wb") as f:
            f.write(TINY_PNG)

        missing_file = os.path.join(safe_dir, "does_not_exist.png")
        broken_ext_link = os.path.join(safe_dir, "broken_ext_link.png")
        os.symlink(os.path.join(ext_dir, "nonexistent_outside.png"), broken_ext_link)

        ext_unlink_target = os.path.join(ext_dir, "keep_on_disk.png")
        with open(ext_unlink_target, "wb") as f:
            f.write(b"DO-NOT-DELETE")
        ext_unlink_link = os.path.join(safe_dir, "ext_unlink_link.png")
        os.symlink(ext_unlink_target, ext_unlink_link)

        outside_to_inside_link = os.path.join(ext_dir, "outside_to_inside.png")
        os.symlink(norm_file, outside_to_inside_link)

        conv_id = "conv_u_alice:u_bob"
        now_iso = server._utc_iso_now()
        cases = [
            ("att_leg_norm", norm_file, 200),
            ("att_leg_int", int_link, 200),
            ("att_leg_ext", ext_link, 404),
            ("att_leg_sib", evil_sibling_file, 404),
            ("att_leg_trav", os.path.join(safe_dir, "..", "chat_attachments_evil", "sibling.png"), 404),
            ("att_leg_miss", missing_file, 404),
            ("att_leg_broken", broken_ext_link, 404),
        ]
        conn = server.get_db()
        for aid, fpath, _ in cases:
            conn.execute(
                """
                INSERT INTO chat_attachments
                    (id, conversation_id, uploader_id, file_path, mime_type, file_size, created_at, storage_provider)
                VALUES (?, ?, 'u_alice', ?, 'image/png', 16, ?, 'local')
                """,
                (aid, conv_id, fpath, now_iso),
            )
            conn.execute(
                """
                INSERT INTO messages
                    (id, sender_id, receiver_id, content, media_url, message_type, created_at, sender_state, receiver_state)
                VALUES (?, 'u_alice', 'u_bob', 'legacy', ?, 'photo', ?, 'active', 'active')
                """,
                (f"msg_{aid}", f"/api/chat/attachments/{aid}", now_iso),
            )
        conn.commit()
        conn.close()

        with patch.object(server, "is_production_env", return_value=False), \
             patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "local"}):
            for aid, _, expected_status in cases:
                st, body, _ = self._req(f"/api/chat/attachments/{aid}", method="GET", token="tok_bob")
                self.assertEqual(st, expected_status, f"Unexpected GET status for {aid}: {st} body={body!r}")
                if expected_status == 200:
                    self.assertEqual(body, TINY_PNG, f"Unexpected bytes for {aid}")
                elif isinstance(body, bytes):
                    self.assertNotIn(b"OUTSIDE-SECRET-DATA", body)

        # Unlink safety: external symlinks, outside-to-inside symlinks, sibling dirs, and root dir never delete targets
        self.assertEqual(server._unlink_local_chat_attachment(ext_unlink_link), (True, ""))
        self.assertTrue(os.path.exists(ext_unlink_target))
        with open(ext_unlink_target, "rb") as f:
            self.assertEqual(f.read(), b"DO-NOT-DELETE")

        self.assertEqual(server._unlink_local_chat_attachment(evil_sibling_file), (True, ""))
        self.assertTrue(os.path.exists(evil_sibling_file))

        self.assertEqual(server._unlink_local_chat_attachment(outside_to_inside_link), (True, ""))
        self.assertTrue(os.path.exists(norm_file))

        self.assertEqual(server._unlink_local_chat_attachment(safe_dir), (True, ""))
        self.assertTrue(os.path.isdir(safe_dir))

        self.assertEqual(server._unlink_local_chat_attachment(missing_file), (True, ""))

        # Regular file strictly inside safe_dir is deleted safely
        self.assertEqual(server._unlink_local_chat_attachment(norm_file), (True, ""))
        self.assertFalse(os.path.exists(norm_file))

    def test_10_httperror_streams_closed_on_upload_fetch_and_destroy(self):
        """All Cloudinary HTTP helpers close urllib.error.HTTPError response streams on failure."""
        fake = _FakeCloudinaryBackend()

        class _CloseTrackedFP(io.BytesIO):
            def __init__(self, initial=b"{}"):
                super().__init__(initial)
                self.close_calls = 0

            def close(self):
                self.close_calls += 1
                super().close()

        created_fps = []

        def raise_http_500(req, context=None, timeout=None):
            fp = _CloseTrackedFP(b'{"error":{"message":"server_err"}}')
            created_fps.append(fp)
            raise urllib.error.HTTPError(req.full_url, 500, "Internal Server Error", {}, fp)

        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=raise_http_500):
            with self.assertRaises(server.ChatAttachmentStorageError) as up_ctx:
                server._upload_chat_attachment_to_cloudinary(TINY_PNG, "image/png", "att_err_1", "png")
            self.assertEqual(up_ctx.exception.status_code, 502)
            self.assertEqual(len(created_fps), 1)
            self.assertTrue(created_fps[0].closed)
            self.assertGreaterEqual(created_fps[0].close_calls, 1)

            with self.assertRaises(server.ChatAttachmentStorageError) as fetch_ctx:
                server._fetch_cloudinary_private_attachment("kandid/chat_attachments/att_err_1", "png", "image/png")
            self.assertEqual(fetch_ctx.exception.status_code, 502)
            self.assertEqual(len(created_fps), 2)
            self.assertTrue(created_fps[1].closed)
            self.assertGreaterEqual(created_fps[1].close_calls, 1)

            ok, err_msg = server._destroy_cloudinary_authenticated_asset("kandid/chat_attachments/att_err_1")
            self.assertFalse(ok)
            self.assertEqual(err_msg, "http_500")
            self.assertEqual(len(created_fps), 3)
            self.assertTrue(created_fps[2].closed)
            self.assertGreaterEqual(created_fps[2].close_calls, 1)

    def test_11_input_validation_permanent_delete_and_upload_data_types(self):
        """Reject malformed permanent-delete message_ids and non-string attachment data with HTTP 400."""
        fake = _FakeCloudinaryBackend()
        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch.object(server.rate_limiter, "check_rate_limit", return_value=True), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            for bad_ids in ["msg_1", 123, {"id": "msg_1"}]:
                st, d, _ = self._req(
                    "/api/chat/messages/permanent-delete",
                    method="POST",
                    token="tok_alice",
                    body={"message_ids": bad_ids},
                )
                self.assertEqual(st, 400, f"Expected 400 for permanent-delete message_ids={bad_ids!r}: {d}")

            too_many = [f"msg_{i}" for i in range(101)]
            st_many, d_many, _ = self._req(
                "/api/chat/messages/permanent-delete",
                method="POST",
                token="tok_alice",
                body={"message_ids": too_many},
            )
            self.assertEqual(st_many, 400, d_many)
            self.assertIn("100", d_many.get("error", ""))

            for bad_body in [
                {"partner_id": "u_bob", "data": 123},
                {"partner_id": "u_bob", "data": ["not-a-str"]},
                {"partner_id": "u_bob", "data": {"nested": "bad"}},
                {"partner_id": "u_bob", "data": 123, "file_base64": _data_uri(TINY_PNG, "image/png")},
                {"partner_id": "u_bob", "file_base64": {"nested": "bad"}},
            ]:
                st_up, d_up, _ = self._req(
                    "/api/chat/attachments",
                    method="POST",
                    token="tok_alice",
                    body=bad_body,
                )
                self.assertEqual(st_up, 400, f"Expected 400 for bad upload body {bad_body!r}: {d_up}")
            self.assertEqual(len(fake.upload_calls), 0)


class RealPostgresChatAttachmentsTests(unittest.TestCase):
    """Real PostgreSQL 16 (psycopg2 + pg8000) concurrency, locking, cascade & upgrade tests."""

    _tmp_base = None
    _pgdata = None
    _sock_dir = None
    _log_file = None
    _pg_ctl = None
    _dsn = None
    _orig_state = None
    _httpd = None
    _port = None

    @classmethod
    def _cleanup_all(cls):
        if cls._httpd is not None:
            try:
                cls._httpd.shutdown()
                cls._httpd.server_close()
            except Exception:
                pass
            cls._httpd = None
        pool = getattr(server, "_PG_POOL", None)
        if pool is not None:
            try:
                pool.close_all()
            except Exception:
                pass
        server._PG_POOL = None
        server._PG_POOL_DSN = None
        if cls._orig_state is not None:
            server.DATABASE_URL, server.ENVIRONMENT, server.DB_FILE, server.STATIC_DIR = cls._orig_state
            cls._orig_state = None
        if cls._pg_ctl and cls._pgdata and os.path.isdir(cls._pgdata):
            try:
                subprocess.run(
                    [cls._pg_ctl, "-D", cls._pgdata, "-m", "immediate", "stop"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15, check=False,
                )
            except Exception:
                pass
        if cls._tmp_base and os.path.isdir(cls._tmp_base):
            shutil.rmtree(cls._tmp_base, ignore_errors=True)
        cls._tmp_base = None

    @classmethod
    def setUpClass(cls):
        initdb = shutil.which("initdb") or "/opt/homebrew/bin/initdb"
        pg_ctl = shutil.which("pg_ctl") or "/opt/homebrew/bin/pg_ctl"
        if not (os.path.isfile(initdb) and os.path.isfile(pg_ctl)):
            raise unittest.SkipTest("PostgreSQL binaries unavailable")
        try:
            import psycopg2  # noqa: F401
        except Exception as exc:
            raise unittest.SkipTest(f"psycopg2 unavailable: {exc}")

        cls._orig_state = (server.DATABASE_URL, server.ENVIRONMENT, server.DB_FILE, server.STATIC_DIR)
        tmp_base = tempfile.mkdtemp(prefix="kandid_chat_att_pg_")
        cls._tmp_base = tmp_base
        cls._pgdata = os.path.join(tmp_base, "pgdata")
        cls._sock_dir = os.path.join(tmp_base, "sock")
        cls._log_file = os.path.join(tmp_base, "pg.log")
        cls._pg_ctl = pg_ctl
        os.makedirs(cls._sock_dir, exist_ok=True)

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            pg_port = s.getsockname()[1]

        try:
            subprocess.run(
                [initdb, "-D", cls._pgdata, "-U", "postgres", "-A", "trust", "--encoding=UTF8", "--no-locale"],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            )
            pg_opts = f"-k {cls._sock_dir} -h 127.0.0.1 -p {pg_port} -F"
            subprocess.run(
                [pg_ctl, "-D", cls._pgdata, "-l", cls._log_file, "-o", pg_opts, "-w", "start"],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            )
            cls._dsn = f"postgresql://postgres:@127.0.0.1:{pg_port}/postgres"
            server.DATABASE_URL = cls._dsn
            server.ENVIRONMENT = "production"
            server.STATIC_DIR = tmp_base
            server.DB_FILE = os.path.join(tmp_base, "unused_sqlite.db")

            server.init_db()

            # Replace chat_attachments with legacy 7-column schema, then run init_db() again
            # to verify additive migration upgrade on real PostgreSQL 16.
            import psycopg2
            raw = psycopg2.connect(cls._dsn)
            cur = raw.cursor()
            cur.execute("DROP TABLE chat_attachments")
            cur.execute("""
                CREATE TABLE chat_attachments (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    uploader_id TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    mime_type TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (uploader_id) REFERENCES users(id) ON DELETE CASCADE
                );
            """)
            raw.commit()
            cur.close()
            raw.close()

            server.init_db()

            conn = server.get_db()
            pw_h, pw_s = server.hash_password("Pass123!")
            for uid, handle in [("pg_alice", "pgalice"), ("pg_bob", "pgbob"), ("pg_del", "pgdel")]:
                conn.execute(
                    "INSERT INTO users (id, name, handle, email, password_hash, salt, role, email_verified, account_status) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'student', 1, 'active')",
                    (uid, handle.title(), handle, f"{handle}@example.com", pw_h, pw_s),
                )
                conn.execute(
                    "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, '2099-01-01T00:00:00Z')",
                    (f"pgs_{uid}", uid, f"tok_{handle}"),
                )
            for p1, p2 in [("pg_alice", "pg_bob"), ("pg_del", "pg_bob")]:
                conn.execute(
                    "INSERT INTO friendships (id, user_id, friend_id, status) VALUES (?, ?, ?, 'connected')",
                    (f"pgfr_{p1}_{p2}", p1, p2),
                )
            conn.commit()
            conn.close()

            cls._httpd = ThreadingHTTPServer(("127.0.0.1", 0), KandidHandler)
            cls._port = cls._httpd.server_address[1]
            t = threading.Thread(target=cls._httpd.serve_forever, daemon=True)
            t.start()
        except Exception:
            cls._cleanup_all()
            raise

    @classmethod
    def tearDownClass(cls):
        cls._cleanup_all()

    def _req(self, path, method="GET", token="tok_pgalice", body=None, extra_headers=None):
        headers = dict(extra_headers or {})
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        hc = http.client.HTTPConnection("127.0.0.1", self._port, timeout=10)
        try:
            hc.request(method, path, body=data, headers=headers)
            resp = hc.getresponse()
            raw = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            ct = hdrs.get("content-type", "")
            parsed = json.loads(raw.decode("utf-8")) if "application/json" in ct else raw
            return resp.status, parsed
        finally:
            hc.close()

    def test_01_pg_additive_schema_cascade_account_delete_and_pg8000(self):
        fake = _FakeCloudinaryBackend()
        conn = server.get_db()
        cur = conn.cursor()
        cur.execute("PRAGMA table_info(chat_attachments)")
        cols = {row[1] for row in cur.fetchall()}
        conn.close()
        for expected in ("storage_provider", "cloudinary_public_id", "cloudinary_format", "cloudinary_version", "storage_deleted_at"):
            self.assertIn(expected, cols)

        # Account deletion with ON DELETE CASCADE must still destroy Cloudinary assets for deleted user!
        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            _, up1 = self._req("/api/chat/attachments", method="POST", token="tok_pgdel", body={
                "partner_id": "pg_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            _, up2 = self._req("/api/chat/attachments", method="POST", token="tok_pgbob", body={
                "partner_id": "pg_del", "data": _data_uri(TINY_PNG, "image/png"),
            })
            aid1, aid2 = up1["attachment"]["id"], up2["attachment"]["id"]
            self._req("/api/chat/send", method="POST", token="tok_pgdel", body={
                "receiverId": "pg_bob", "message_type": "photo", "media_url": up1["attachment"]["url"], "content": "from del",
            })
            self._req("/api/chat/send", method="POST", token="tok_pgbob", body={
                "receiverId": "pg_del", "message_type": "photo", "media_url": up2["attachment"]["url"], "content": "to del",
            })

            st_del, d_res = self._req("/api/user/delete-account", method="POST", token="tok_pgdel", body={"confirmation": "DELETE"})
            self.assertEqual(st_del, 200, d_res)

            destroyed_pubs = {c["form"]["public_id"] for c in fake.destroy_calls}
            self.assertIn(f"kandid/chat_attachments/{aid1}", destroyed_pubs)
            self.assertIn(f"kandid/chat_attachments/{aid2}", destroyed_pubs)
            conn = server.get_db()
            self.assertIsNone(conn.execute("SELECT 1 FROM chat_attachments WHERE id = ?", (aid1,)).fetchone())
            self.assertIsNotNone(conn.execute("SELECT storage_deleted_at FROM chat_attachments WHERE id = ?", (aid2,)).fetchone()["storage_deleted_at"])
            self.assertIsNone(conn.execute("SELECT 1 FROM chat_attachment_cleanup_queue WHERE att_id IN (?, ?)", (aid1, aid2)).fetchone())
            conn.close()

        # Verify pg8000 fallback driver works end-to-end against real PG16
        try:
            import pg8000.dbapi  # noqa: F401
        except ImportError as exc:
            self.fail(f"pg8000 should be installed in test environment: {exc}")

        if server._PG_POOL is not None:
            server._PG_POOL.close_all()
        server._PG_POOL = None
        server._PG_POOL_DSN = None
        old_psycopg2 = sys.modules.get("psycopg2")
        sys.modules["psycopg2"] = None
        try:
            with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
                 patch("urllib.request.urlopen", side_effect=fake.urlopen):
                st_p, up_p = self._req("/api/chat/attachments", method="POST", token="tok_pgalice", body={
                    "partner_id": "pg_bob", "data": _data_uri(TINY_PNG, "image/png"),
                })
                self.assertEqual(st_p, 201, up_p)
                st_s, ms_p = self._req("/api/chat/send", method="POST", token="tok_pgalice", body={
                    "receiverId": "pg_bob", "message_type": "photo", "media_url": up_p["attachment"]["url"], "content": "pg8000",
                })
                self.assertEqual(st_s, 201, ms_p)
                st_g, body_g = self._req(up_p["attachment"]["url"], method="GET", token="tok_pgbob")
                self.assertEqual(st_g, 200)
                self.assertEqual(body_g, TINY_PNG)
                destroy_before = len(fake.destroy_calls)
                st_del_pg, d_res_pg = self._req("/api/chat/messages/delete", method="POST", token="tok_pgalice", body={
                    "message_ids": [ms_p["message"]["id"]], "type": "for_everyone",
                })
                self.assertEqual(st_del_pg, 200, d_res_pg)
                self.assertEqual(len(fake.destroy_calls), destroy_before + 1)
                self.assertEqual(
                    fake.destroy_calls[-1]["form"]["public_id"],
                    f"kandid/chat_attachments/{up_p['attachment']['id']}",
                )
        finally:
            if server._PG_POOL is not None:
                server._PG_POOL.close_all()
            server._PG_POOL = None
            server._PG_POOL_DSN = None
            if old_psycopg2 is not None:
                sys.modules["psycopg2"] = old_psycopg2
            else:
                sys.modules.pop("psycopg2", None)

        # Verify pg8000 writes landed directly in PostgreSQL 16 (no SQLite fallback)
        import psycopg2
        raw_check = psycopg2.connect(self._dsn)
        try:
            chk_cur = raw_check.cursor()
            chk_cur.execute("SELECT storage_deleted_at FROM chat_attachments WHERE id = %s", (up_p["attachment"]["id"],))
            row_check = chk_cur.fetchone()
            self.assertIsNotNone(row_check)
            self.assertIsNotNone(row_check[0])
        finally:
            raw_check.close()

    def test_02_pg_concurrent_send_vs_cleanup_and_concurrent_workers(self):
        fake = _FakeCloudinaryBackend()
        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            # Case A: Unassisted _run_chat_expiration_cycle() acquires internal lock FIRST ->
            # concurrent POST /api/chat/send blocks and rejects 404 (no manual test lock calls!)
            _, up_a = self._req("/api/chat/attachments", method="POST", token="tok_pgalice", body={
                "partner_id": "pg_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            aid_a, url_a = up_a["attachment"]["id"], up_a["attachment"]["url"]
            conn = server.get_db()
            conn.execute("UPDATE chat_attachments SET created_at = '2020-01-01T00:00:00.000000Z' WHERE id = ?", (aid_a,))
            conn.commit()
            conn.close()

            lock_acquired = threading.Event()
            release_cleanup = threading.Event()
            send_result = {}
            orig_commit = server.PooledPostgresConnectionWrapper.commit
            cleanup_tid = {}

            def paused_commit(wrapper):
                if threading.get_ident() == cleanup_tid.get("id"):
                    lock_acquired.set()
                    release_cleanup.wait(timeout=5)
                return orig_commit(wrapper)

            def run_cleanup_holder():
                cleanup_tid["id"] = threading.get_ident()
                c = server.get_db()
                try:
                    server._run_chat_expiration_cycle(c)
                    c.commit()
                finally:
                    c.close()

            def run_blocked_send():
                lock_acquired.wait(timeout=5)
                send_result["res"] = self._req("/api/chat/send", method="POST", token="tok_pgalice", body={
                    "receiverId": "pg_bob", "message_type": "photo", "media_url": url_a, "content": "late",
                })

            with patch.object(server.PooledPostgresConnectionWrapper, "commit", paused_commit):
                t_clean = threading.Thread(target=run_cleanup_holder)
                t_send = threading.Thread(target=run_blocked_send)
                t_clean.start()
                t_send.start()
                self.assertTrue(lock_acquired.wait(timeout=5))
                time.sleep(0.15)  # Allow send thread to hit internal pg_advisory_xact_lock barrier
                release_cleanup.set()
                t_clean.join(timeout=5)
                t_send.join(timeout=5)

            self.assertEqual(send_result["res"][0], 404, send_result["res"])

            # Case B: Concurrent workers running _process_chat_attachment_cleanup_queue() on real PostgreSQL
            # (FOR UPDATE SKIP LOCKED + lease) -> destroy executes EXACTLY ONCE for aid_a!
            fake.destroy_calls.clear()
            destroy_entered = threading.Event()
            allow_destroy_finish = threading.Event()

            def slow_destroy(form):
                if form.get("public_id") == f"kandid/chat_attachments/{aid_a}":
                    destroy_entered.set()
                    allow_destroy_finish.wait(timeout=3)

            fake.destroy_hook = slow_destroy
            w1_res = {}
            w2_res = {}

            def w1():
                w1_res["out"] = server._process_chat_attachment_cleanup_queue(target_att_ids=[aid_a])

            def w2():
                destroy_entered.wait(timeout=3)
                w2_res["out"] = server._process_chat_attachment_cleanup_queue(target_att_ids=[aid_a])
                allow_destroy_finish.set()

            tw1 = threading.Thread(target=w1)
            tw2 = threading.Thread(target=w2)
            tw1.start()
            tw2.start()
            tw1.join(timeout=6)
            tw2.join(timeout=6)
            fake.destroy_hook = None

            calls_for_a = [c for c in fake.destroy_calls if c["form"]["public_id"] == f"kandid/chat_attachments/{aid_a}"]
            self.assertEqual(len(calls_for_a), 1, f"Expected exactly 1 destroy call across 2 PG workers, got {len(calls_for_a)}")
            self.assertEqual(w1_res["out"]["deleted"] + w2_res["out"]["deleted"], 1)

            # Case C: Send acquires lock first -> orphan cleanup sees committed message and leaves attachment intact!
            _, up_c = self._req("/api/chat/attachments", method="POST", token="tok_pgalice", body={
                "partner_id": "pg_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            aid_c, url_c = up_c["attachment"]["id"], up_c["attachment"]["url"]
            conn = server.get_db()
            conn.execute("UPDATE chat_attachments SET created_at = '2020-01-01T00:00:00.000000Z' WHERE id = ?", (aid_c,))
            conn.commit()
            conn.close()

            send_status, send_body = self._req("/api/chat/send", method="POST", token="tok_pgalice", body={
                "receiverId": "pg_bob", "message_type": "photo", "media_url": url_c, "content": "alive",
            })
            self.assertEqual(send_status, 201, send_body)
            conn = server.get_db()
            enq_c = server._enqueue_orphan_chat_attachments(conn, conn.cursor())
            conn.commit()
            conn.close()
            self.assertNotIn(aid_c, enq_c)
            self.assertEqual(self._req(url_c, method="GET", token="tok_pgbob")[0], 200)

    def test_03_pg_concurrent_reversed_for_everyone_deadlock_free(self):
        """Requirement 1: Reversed multi-attachment for_everyone requests acquire locks in sorted order
        before mutations and never deadlock under concurrent PostgreSQL transactions.
        """
        fake = _FakeCloudinaryBackend()
        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            _, up1 = self._req("/api/chat/attachments", method="POST", token="tok_pgalice", body={
                "partner_id": "pg_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            _, up2 = self._req("/api/chat/attachments", method="POST", token="tok_pgalice", body={
                "partner_id": "pg_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            _, sm1 = self._req("/api/chat/send", method="POST", token="tok_pgalice", body={
                "receiverId": "pg_bob", "message_type": "photo", "media_url": up1["attachment"]["url"], "content": "r1",
            })
            _, sm2 = self._req("/api/chat/send", method="POST", token="tok_pgalice", body={
                "receiverId": "pg_bob", "message_type": "photo", "media_url": up2["attachment"]["url"], "content": "r2",
            })
            pairs = sorted([
                (up1["attachment"]["id"], sm1["message"]["id"]),
                (up2["attachment"]["id"], sm2["message"]["id"]),
            ])
            (aid_low, mid_low), (aid_high, mid_high) = pairs[0], pairs[1]

            t1_locked = threading.Event()
            release_t1 = threading.Event()
            tls = threading.local()
            t2_locks_observed = []
            orig_do_post = server.KandidHandler.do_POST
            orig_commit = server.PooledPostgresConnectionWrapper.commit
            orig_exec = server.PostgresCursorWrapper.execute

            def tagged_do_post(handler_self):
                tls.tag = handler_self.headers.get("X-Test-Tag", "")
                tls.handler_ready = False
                try:
                    return orig_do_post(handler_self)
                finally:
                    tls.tag = ""
                    tls.handler_ready = False

            def tracked_execute(cur_self, sql, params=None):
                tag = getattr(tls, "tag", "")
                sql_s = str(sql)
                if tag == "t1" and "pg_advisory_xact_lock" in sql_s:
                    tls.handler_ready = True
                elif tag == "t2":
                    if "pg_advisory_xact_lock" in sql_s and params:
                        t2_locks_observed.append(("lock", params[0]))
                    elif "UPDATE messages SET is_deleted_for_everyone = 1" in sql_s:
                        t2_locks_observed.append(("update", None))
                return orig_exec(cur_self, sql, params)

            def paused_commit(wrapper):
                if getattr(tls, "tag", "") == "t1" and getattr(tls, "handler_ready", False):
                    t1_locked.set()
                    release_t1.wait(timeout=5)
                return orig_commit(wrapper)

            r1_box, r2_box = {}, {}

            def run_t1():
                r1_box["res"] = self._req(
                    "/api/chat/messages/delete", method="POST", token="tok_pgalice",
                    body={"message_ids": [mid_low, mid_high], "type": "for_everyone"},
                    extra_headers={"X-Test-Tag": "t1"},
                )

            def run_t2():
                t1_locked.wait(timeout=5)
                # Reversed order [mid_high, mid_low] must still acquire aid_low BEFORE aid_high
                r2_box["res"] = self._req(
                    "/api/chat/messages/delete", method="POST", token="tok_pgalice",
                    body={"message_ids": [mid_high, mid_low], "type": "for_everyone"},
                    extra_headers={"X-Test-Tag": "t2"},
                )

            import psycopg2
            raw_probe = psycopg2.connect(self._dsn)
            saw_waiting_lock = False
            try:
                with patch.object(server.KandidHandler, "do_POST", tagged_do_post), \
                     patch.object(server.PooledPostgresConnectionWrapper, "commit", paused_commit), \
                     patch.object(server.PostgresCursorWrapper, "execute", tracked_execute):
                    t1 = threading.Thread(target=run_t1)
                    t2 = threading.Thread(target=run_t2)
                    t1.start()
                    t2.start()
                    self.assertTrue(t1_locked.wait(timeout=5))
                    deadline = time.monotonic() + 2.0
                    pcur = raw_probe.cursor()
                    while time.monotonic() < deadline:
                        pcur.execute("SELECT COUNT(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
                        if pcur.fetchone()[0] >= 1:
                            saw_waiting_lock = True
                            break
                        time.sleep(0.02)
                    pcur.close()
                    release_t1.set()
                    t1.join(timeout=6)
                    t2.join(timeout=6)
            finally:
                raw_probe.close()

            self.assertTrue(saw_waiting_lock, "Thread 2 must block on sorted advisory lock held by Thread 1")
            self.assertEqual(r1_box["res"][0], 200, r1_box["res"])
            self.assertEqual(r2_box["res"][0], 200, r2_box["res"])
            # Thread 2 acquired locks in sorted ascending order BEFORE any UPDATE messages
            lock_names = [v for k, v in t2_locks_observed if k == "lock"]
            self.assertEqual(lock_names, [f"chat_att:{aid_low}", f"chat_att:{aid_high}"], t2_locks_observed)
            first_update_idx = next((i for i, (k, _) in enumerate(t2_locks_observed) if k == "update"), 999)
            self.assertTrue(all(i < first_update_idx for i, (k, _) in enumerate(t2_locks_observed) if k == "lock"))
            for aid in (aid_low, aid_high):
                self.assertEqual(sum(1 for c in fake.destroy_calls if c["form"]["public_id"] == f"kandid/chat_attachments/{aid}"), 1)

    def test_04_pg_concurrent_reversed_permanent_delete_deadlock_free(self):
        """Requirement 2: Reversed multi-attachment permanent-delete requests acquire all locks
        in sorted order upfront and execute concurrently on PostgreSQL without deadlocking.
        """
        fake = _FakeCloudinaryBackend()
        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            _, up1 = self._req("/api/chat/attachments", method="POST", token="tok_pgalice", body={
                "partner_id": "pg_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            _, up2 = self._req("/api/chat/attachments", method="POST", token="tok_pgalice", body={
                "partner_id": "pg_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            _, sm1 = self._req("/api/chat/send", method="POST", token="tok_pgalice", body={
                "receiverId": "pg_bob", "message_type": "photo", "media_url": up1["attachment"]["url"], "content": "p1",
            })
            _, sm2 = self._req("/api/chat/send", method="POST", token="tok_pgalice", body={
                "receiverId": "pg_bob", "message_type": "photo", "media_url": up2["attachment"]["url"], "content": "p2",
            })
            pairs = sorted([
                (up1["attachment"]["id"], sm1["message"]["id"]),
                (up2["attachment"]["id"], sm2["message"]["id"]),
            ])
            (aid_low, mid_low), (aid_high, mid_high) = pairs[0], pairs[1]

            # Move both messages to trash for both Alice and Bob
            self._req("/api/chat/messages/delete", method="POST", token="tok_pgalice", body={"message_ids": [mid_low, mid_high], "type": "for_me"})
            self._req("/api/chat/messages/delete", method="POST", token="tok_pgbob", body={"message_ids": [mid_low, mid_high], "type": "for_me"})

            t1_locked = threading.Event()
            release_t1 = threading.Event()
            tls = threading.local()
            t2_ops = []
            orig_do_post = server.KandidHandler.do_POST
            orig_commit = server.PooledPostgresConnectionWrapper.commit
            orig_exec = server.PostgresCursorWrapper.execute

            def tagged_do_post(handler_self):
                tls.tag = handler_self.headers.get("X-Test-Tag", "")
                tls.handler_ready = False
                try:
                    return orig_do_post(handler_self)
                finally:
                    tls.tag = ""
                    tls.handler_ready = False

            def tracked_execute(cur_self, sql, params=None):
                tag = getattr(tls, "tag", "")
                sql_s = str(sql)
                if tag == "t1" and "pg_advisory_xact_lock" in sql_s:
                    tls.handler_ready = True
                elif tag == "t2":
                    if "pg_advisory_xact_lock" in sql_s and params:
                        t2_ops.append(("lock", params[0]))
                    elif "UPDATE messages SET" in sql_s or "DELETE FROM messages" in sql_s:
                        t2_ops.append(("mutate", None))
                return orig_exec(cur_self, sql, params)

            def paused_commit(wrapper):
                if getattr(tls, "tag", "") == "t1" and getattr(tls, "handler_ready", False):
                    t1_locked.set()
                    release_t1.wait(timeout=5)
                return orig_commit(wrapper)

            r_alice, r_bob = {}, {}

            def run_alice():
                r_alice["res"] = self._req(
                    "/api/chat/messages/permanent-delete", method="POST", token="tok_pgalice",
                    body={"message_ids": [mid_low, mid_high]},
                    extra_headers={"X-Test-Tag": "t1"},
                )

            def run_bob():
                t1_locked.wait(timeout=5)
                r_bob["res"] = self._req(
                    "/api/chat/messages/permanent-delete", method="POST", token="tok_pgbob",
                    body={"message_ids": [mid_high, mid_low]},
                    extra_headers={"X-Test-Tag": "t2"},
                )

            import psycopg2
            raw_probe = psycopg2.connect(self._dsn)
            saw_waiting_lock = False
            try:
                with patch.object(server.KandidHandler, "do_POST", tagged_do_post), \
                     patch.object(server.PooledPostgresConnectionWrapper, "commit", paused_commit), \
                     patch.object(server.PostgresCursorWrapper, "execute", tracked_execute):
                    t1 = threading.Thread(target=run_alice)
                    t2 = threading.Thread(target=run_bob)
                    t1.start()
                    t2.start()
                    self.assertTrue(t1_locked.wait(timeout=5))
                    deadline = time.monotonic() + 2.0
                    pcur = raw_probe.cursor()
                    while time.monotonic() < deadline:
                        pcur.execute("SELECT COUNT(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
                        if pcur.fetchone()[0] >= 1:
                            saw_waiting_lock = True
                            break
                        time.sleep(0.02)
                    pcur.close()
                    release_t1.set()
                    t1.join(timeout=6)
                    t2.join(timeout=6)
            finally:
                raw_probe.close()

            self.assertTrue(saw_waiting_lock)
            self.assertEqual(r_alice["res"][0], 200, r_alice["res"])
            self.assertEqual(r_bob["res"][0], 200, r_bob["res"])
            first_mut = next((i for i, (k, _) in enumerate(t2_ops) if k == "mutate"), len(t2_ops))
            pre_mutation_locks = [v for k, v in t2_ops[:first_mut] if k == "lock"]
            self.assertEqual(pre_mutation_locks, [f"chat_att:{aid_low}", f"chat_att:{aid_high}"], t2_ops)
            self.assertGreater(first_mut, 1)
            for aid in (aid_low, aid_high):
                self.assertEqual(sum(1 for c in fake.destroy_calls if c["form"]["public_id"] == f"kandid/chat_attachments/{aid}"), 1)
            conn = server.get_db()
            self.assertIsNone(conn.execute("SELECT 1 FROM messages WHERE id IN (?, ?)", (mid_low, mid_high)).fetchone())
            conn.close()

    def test_05_pg_concurrent_delete_account_vs_chat_send(self):
        """Requirement 3: POST /api/user/delete-account acquires attachment advisory locks BEFORE
        deleting messages/users, preventing AB-BA deadlocks and races with concurrent POST /api/chat/send
        in both lock-acquisition orders.
        """
        conn = server.get_db()
        pw_h, pw_s = server.hash_password("Pass123!")
        for uid, tok in [("pg_del2", "tok_pgdel2"), ("pg_del3", "tok_pgdel3")]:
            conn.execute(
                "INSERT INTO users (id, name, handle, email, password_hash, salt, role, email_verified, account_status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'student', 1, 'active')",
                (uid, uid, uid, f"{uid}@example.com", pw_h, pw_s),
            )
            conn.execute("INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, '2099-01-01T00:00:00Z')", (f"pgs_{uid}", uid, tok))
            conn.execute("INSERT INTO friendships (id, user_id, friend_id, status) VALUES (?, ?, 'pg_bob', 'connected')", (f"pgfr_{uid}", uid))
        conn.commit()
        conn.close()

        fake = _FakeCloudinaryBackend()
        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            # Case A: delete-account acquires att_lock FIRST, pauses BEFORE DELETE FROM messages/users ->
            # concurrent send waits on att_lock (NOT users FK) -> returns 404 after delete-account commits!
            _, up1 = self._req("/api/chat/attachments", method="POST", token="tok_pgdel2", body={
                "partner_id": "pg_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            aid1, url1 = up1["attachment"]["id"], up1["attachment"]["url"]

            del_locked_before_msg_delete = threading.Event()
            release_del = threading.Event()
            tls_a = threading.local()
            orig_do_post = server.KandidHandler.do_POST
            orig_exec = server.PostgresCursorWrapper.execute

            def tagged_do_post_a(handler_self):
                tls_a.tag = handler_self.headers.get("X-Test-Tag", "")
                try:
                    return orig_do_post(handler_self)
                finally:
                    tls_a.tag = ""

            def pause_before_msg_del(cur_self, sql, params=None):
                if getattr(tls_a, "tag", "") == "del_a" and "DELETE FROM messages WHERE sender_id" in str(sql):
                    del_locked_before_msg_delete.set()
                    release_del.wait(timeout=5)
                return orig_exec(cur_self, sql, params)

            del_box, send_box = {}, {}

            def run_del_a():
                del_box["res"] = self._req(
                    "/api/user/delete-account", method="POST", token="tok_pgdel2",
                    body={"confirmation": "DELETE"},
                    extra_headers={"X-Test-Tag": "del_a"},
                )

            def run_send_a():
                del_locked_before_msg_delete.wait(timeout=5)
                send_box["res"] = self._req("/api/chat/send", method="POST", token="tok_pgdel2", body={
                    "receiverId": "pg_bob", "message_type": "photo", "media_url": url1, "content": "racing",
                })

            import psycopg2
            raw_probe = psycopg2.connect(self._dsn)
            saw_adv_wait = False
            try:
                with patch.object(server.KandidHandler, "do_POST", tagged_do_post_a), \
                     patch.object(server.PostgresCursorWrapper, "execute", pause_before_msg_del):
                    ta = threading.Thread(target=run_del_a)
                    tb = threading.Thread(target=run_send_a)
                    ta.start()
                    tb.start()
                    self.assertTrue(del_locked_before_msg_delete.wait(timeout=5))
                    deadline = time.monotonic() + 2.0
                    pcur = raw_probe.cursor()
                    while time.monotonic() < deadline:
                        pcur.execute("SELECT COUNT(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
                        if pcur.fetchone()[0] >= 1:
                            saw_adv_wait = True
                            break
                        time.sleep(0.02)
                    pcur.close()
                    release_del.set()
                    ta.join(timeout=6)
                    tb.join(timeout=6)
            finally:
                raw_probe.close()

            self.assertTrue(saw_adv_wait)
            self.assertEqual(del_box["res"][0], 200, del_box["res"])
            self.assertEqual(send_box["res"][0], 404, send_box["res"])
            self.assertNotIn(("authenticated", f"kandid/chat_attachments/{aid1}", "png"), fake.assets)

            # Case B: send acquires att_lock FIRST, pauses BEFORE INSERT INTO messages ->
            # delete-account waits cleanly on att_lock BEFORE DELETE FROM users (no deadlock!) ->
            # send finishes 201, delete-account then cleans up new message, user, and Cloudinary asset.
            _, up2 = self._req("/api/chat/attachments", method="POST", token="tok_pgdel3", body={
                "partner_id": "pg_bob", "data": _data_uri(TINY_PNG, "image/png"),
            })
            aid2, url2 = up2["attachment"]["id"], up2["attachment"]["url"]

            send_locked_before_insert = threading.Event()
            release_send = threading.Event()
            tls_b = threading.local()

            def tagged_do_post_b(handler_self):
                tls_b.tag = handler_self.headers.get("X-Test-Tag", "")
                try:
                    return orig_do_post(handler_self)
                finally:
                    tls_b.tag = ""

            def pause_before_msg_insert(cur_self, sql, params=None):
                if getattr(tls_b, "tag", "") == "send_b" and "INSERT INTO messages" in str(sql):
                    send_locked_before_insert.set()
                    release_send.wait(timeout=5)
                return orig_exec(cur_self, sql, params)

            s2_box, d2_box = {}, {}

            def run_send_b():
                s2_box["res"] = self._req(
                    "/api/chat/send", method="POST", token="tok_pgdel3",
                    body={"receiverId": "pg_bob", "message_type": "photo", "media_url": url2, "content": "before_del"},
                    extra_headers={"X-Test-Tag": "send_b"},
                )

            def run_del_b():
                send_locked_before_insert.wait(timeout=5)
                d2_box["res"] = self._req("/api/user/delete-account", method="POST", token="tok_pgdel3", body={"confirmation": "DELETE"})

            raw_probe2 = psycopg2.connect(self._dsn)
            saw_adv_wait2 = False
            try:
                with patch.object(server.KandidHandler, "do_POST", tagged_do_post_b), \
                     patch.object(server.PostgresCursorWrapper, "execute", pause_before_msg_insert):
                    ts2 = threading.Thread(target=run_send_b)
                    td2 = threading.Thread(target=run_del_b)
                    ts2.start()
                    td2.start()
                    self.assertTrue(send_locked_before_insert.wait(timeout=5))
                    deadline = time.monotonic() + 2.0
                    pcur2 = raw_probe2.cursor()
                    while time.monotonic() < deadline:
                        pcur2.execute("SELECT COUNT(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
                        if pcur2.fetchone()[0] >= 1:
                            saw_adv_wait2 = True
                            break
                        time.sleep(0.02)
                    pcur2.close()
                    release_send.set()
                    ts2.join(timeout=6)
                    td2.join(timeout=6)
            finally:
                raw_probe2.close()

            self.assertTrue(saw_adv_wait2)
            self.assertEqual(s2_box["res"][0], 201, s2_box["res"])
            self.assertEqual(d2_box["res"][0], 200, d2_box["res"])
            self.assertNotIn(("authenticated", f"kandid/chat_attachments/{aid2}", "png"), fake.assets)
            conn = server.get_db()
            self.assertIsNone(conn.execute("SELECT 1 FROM users WHERE id = 'pg_del3'").fetchone())
            self.assertIsNone(conn.execute("SELECT 1 FROM messages WHERE media_url = ?", (url2,)).fetchone())
            conn.close()


    def test_06_pg_expiration_single_sorted_lock_batch_vs_for_everyone(self):
        """Real PG16: expiration acquires ONE sorted batch of attachment locks BEFORE mutations
        (covering expired trash, deleted rows, tombstones, and orphans) without deadlocking against
        concurrent multi-attachment for_everyone, and defers late unlocked concurrent rows cleanly.
        """
        import psycopg2

        conn = server.get_db()
        pw_h, pw_s = server.hash_password("Pass123!")
        for uid, tok in [("pg_exp_a", "tok_pgexpa"), ("pg_exp_b", "tok_pgexpb")]:
            conn.execute(
                "INSERT INTO users (id, name, handle, email, password_hash, salt, role, email_verified, account_status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'student', 1, 'active') ON CONFLICT (id) DO NOTHING",
                (uid, uid, uid, f"{uid}@example.com", pw_h, pw_s),
            )
            conn.execute(
                "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, '2099-01-01T00:00:00Z') "
                "ON CONFLICT (id) DO NOTHING",
                (f"pgs_{uid}", uid, tok),
            )
        conn.execute(
            "INSERT INTO friendships (id, user_id, friend_id, status) VALUES ('pgfr_exp', 'pg_exp_a', 'pg_exp_b', 'connected') "
            "ON CONFLICT (id) DO NOTHING"
        )
        conn.commit()
        conn.close()

        fake = _FakeCloudinaryBackend()
        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            uploads = []
            for _ in range(4):
                st_u, up_u = self._req("/api/chat/attachments", method="POST", token="tok_pgexpa", body={
                    "partner_id": "pg_exp_b", "data": _data_uri(TINY_PNG, "image/png"),
                })
                self.assertEqual(st_u, 201, up_u)
                uploads.append((up_u["attachment"]["id"], up_u["attachment"]["url"]))
            uploads.sort(key=lambda item: item[0])
            (aid_low, url_low), (aid_mid, url_mid), (aid_high, url_high), (aid_late, url_late) = uploads

            # Send m_trash (expired trash -> aid_high), m_shared_fe (active -> aid_high), m_mid (active -> aid_mid)
            _, ms_trash = self._req("/api/chat/send", method="POST", token="tok_pgexpa", body={
                "receiverId": "pg_exp_b", "message_type": "photo", "media_url": url_high, "content": "trash_high",
            })
            _, ms_fe = self._req("/api/chat/send", method="POST", token="tok_pgexpa", body={
                "receiverId": "pg_exp_b", "message_type": "photo", "media_url": url_high, "content": "shared_high",
            })
            _, ms_mid = self._req("/api/chat/send", method="POST", token="tok_pgexpa", body={
                "receiverId": "pg_exp_b", "message_type": "photo", "media_url": url_mid, "content": "mid_fe",
            })
            m_trash_id = ms_trash["message"]["id"]
            m_fe_id = ms_fe["message"]["id"]
            m_mid_id = ms_mid["message"]["id"]

            c = server.get_db()
            c.execute(
                "UPDATE messages SET sender_state = 'deleted', receiver_state = 'in_trash', "
                "trash_expires_at_receiver = '2020-01-01 00:00:00' WHERE id = ?",
                (m_trash_id,),
            )
            # Make aid_low an expired >24h orphan; keep aid_late fresh for Part 2
            c.execute("UPDATE chat_attachments SET created_at = '2020-01-01T00:00:00.000000Z' WHERE id = ?", (aid_low,))
            c.commit()
            c.close()

            lock_batches_observed = []
            writes_seen_before_lock = []
            locks_verified_in_pg = {}
            exp_locked_ready = threading.Event()
            release_exp = threading.Event()
            fe_box = {}
            exp_box = {}

            tls = threading.local()
            orig_acquire = server._acquire_chat_attachment_locks
            orig_do_post = server.KandidHandler.do_POST
            orig_exec = server.PostgresCursorWrapper.execute
            orig_execmany = server.PostgresCursorWrapper.executemany

            def tracked_acquire(conn_arg, cur_arg, att_ids_arg):
                if getattr(tls, "role", "") == "exp1":
                    lock_batches_observed.append(sorted(dict.fromkeys(att_ids_arg)))
                res = orig_acquire(conn_arg, cur_arg, att_ids_arg)
                if getattr(tls, "role", "") == "exp1":
                    # Verify BOTH aid_low and aid_high advisory locks exist in pg_locks BEFORE any UPDATE/DELETE
                    obs_conn = psycopg2.connect(self._dsn)
                    try:
                        obs_cur = obs_conn.cursor()
                        obs_cur.execute(
                            "SELECT count(*) FROM pg_locks "
                            "WHERE locktype = 'advisory' AND granted = true AND objsubid = 1 "
                            "AND (classid::bigint::bit(32) || objid::bigint::bit(32)) IN ("
                            "    hashtext(%s)::bigint::bit(64), hashtext(%s)::bigint::bit(64)"
                            ")",
                            (f"chat_att:{aid_low}", f"chat_att:{aid_high}"),
                        )
                        locks_verified_in_pg["count"] = obs_cur.fetchone()[0]
                    finally:
                        obs_conn.close()
                    exp_locked_ready.set()
                    release_exp.wait(timeout=8)
                return res

            def tracked_exec(cur_self, sql, params=None):
                if getattr(tls, "role", "") == "exp1" and not lock_batches_observed:
                    sql_up = str(sql).lstrip().upper()
                    if sql_up.startswith(("UPDATE ", "DELETE ", "INSERT ")):
                        writes_seen_before_lock.append(sql)
                return orig_exec(cur_self, sql, params)

            def tracked_execmany(cur_self, sql, seq_params):
                if getattr(tls, "role", "") == "exp1" and not lock_batches_observed:
                    writes_seen_before_lock.append(sql)
                return orig_execmany(cur_self, sql, seq_params)

            def tagged_do_post(handler_self):
                tls.role = handler_self.headers.get("X-Test-Role", "")
                try:
                    return orig_do_post(handler_self)
                finally:
                    tls.role = ""

            def run_exp1():
                tls.role = "exp1"
                ec = server.get_db()
                try:
                    exp_box["urls"] = server._run_chat_expiration_cycle(ec)
                    ec.commit()
                    exp_box["ok"] = True
                except Exception as exc:
                    ec.rollback()
                    exp_box["err"] = repr(exc)
                finally:
                    tls.role = ""
                    ec.close()

            def run_fe():
                if not exp_locked_ready.wait(timeout=8):
                    fe_box["err"] = "timeout waiting for expiration lock"
                    return
                fe_box["res"] = self._req(
                    "/api/chat/messages/delete",
                    method="POST",
                    token="tok_pgexpa",
                    body={"message_ids": [m_high_first_mid := m_fe_id, m_mid_id], "type": "for_everyone"},
                    extra_headers={"X-Test-Role": "fe"},
                )

            with patch.object(server, "_acquire_chat_attachment_locks", tracked_acquire), \
                 patch.object(server.KandidHandler, "do_POST", tagged_do_post), \
                 patch.object(server.PostgresCursorWrapper, "execute", tracked_exec), \
                 patch.object(server.PostgresCursorWrapper, "executemany", tracked_execmany):
                t_exp = threading.Thread(target=run_exp1, daemon=True)
                t_fe = threading.Thread(target=run_fe, daemon=True)
                t_exp.start()
                t_fe.start()
                self.assertTrue(exp_locked_ready.wait(timeout=8), f"exp did not pause on lock: {exp_box}")
                time.sleep(0.15)  # Give for_everyone time to acquire id_mid and contend on id_high
                release_exp.set()
                t_exp.join(timeout=10)
                t_fe.join(timeout=10)
                self.assertFalse(t_exp.is_alive())
                self.assertFalse(t_fe.is_alive())

            self.assertTrue(exp_box.get("ok"), exp_box)
            self.assertEqual(len(writes_seen_before_lock), 0, f"Row writes occurred before lock: {writes_seen_before_lock}")
            self.assertEqual(len(lock_batches_observed), 1, f"Expected 1 lock batch, got {lock_batches_observed}")
            self.assertEqual(lock_batches_observed[0], [aid_low, aid_high])
            self.assertEqual(locks_verified_in_pg.get("count"), 2)
            st_fe, body_fe = fe_box["res"]
            self.assertEqual(st_fe, 200, body_fe)

            server._process_chat_attachment_cleanup_queue()

            chk = psycopg2.connect(self._dsn)
            try:
                chk_cur = chk.cursor()
                chk_cur.execute("SELECT id FROM messages WHERE id IN (%s, %s, %s)", (m_trash_id, m_fe_id, m_mid_id))
                remaining_msgs = [r[0] for r in chk_cur.fetchall()]
                self.assertEqual(remaining_msgs, [m_fe_id, m_mid_id])  # tombstones only
                chk_cur.execute(
                    "SELECT id, storage_deleted_at FROM chat_attachments WHERE id IN (%s, %s, %s)",
                    (aid_low, aid_mid, aid_high),
                )
                deleted_map = {r[0]: r[1] for r in chk_cur.fetchall()}
                for aid in (aid_low, aid_mid, aid_high):
                    self.assertIsNotNone(deleted_map.get(aid), f"{aid} was not destroyed")
            finally:
                chk.close()

            # Part 2: Concurrent late double-deleted message after discovery is safely deferred (no split-batch locks)
            st_late, ms_late = self._req("/api/chat/send", method="POST", token="tok_pgexpa", body={
                "receiverId": "pg_exp_b", "message_type": "photo", "media_url": url_late, "content": "late_defer",
            })
            self.assertEqual(st_late, 201, ms_late)
            m_late_id = ms_late["message"]["id"]

            exp2_discovered = threading.Event()
            release_exp2 = threading.Event()
            exp2_batches = []
            exp2_box = {}
            orig_acq2 = server._acquire_chat_attachment_locks

            def pause_after_orphan_discovery(cursor_arg, now_utc_aware=None):
                exp2_discovered.set()
                release_exp2.wait(timeout=8)
                return [], {}

            def rec_acq2(conn_arg, cur_arg, ids_arg):
                exp2_batches.append(sorted(dict.fromkeys(ids_arg)))
                return orig_acq2(conn_arg, cur_arg, ids_arg)

            def run_exp2():
                c2 = server.get_db()
                try:
                    server._run_chat_expiration_cycle(c2)
                    c2.commit()
                    exp2_box["ok"] = True
                except Exception as exc:
                    c2.rollback()
                    exp2_box["err"] = repr(exc)
                finally:
                    c2.close()

            with patch.object(server, "_discover_orphan_chat_attachments", pause_after_orphan_discovery), \
                 patch.object(server, "_acquire_chat_attachment_locks", rec_acq2):
                t_exp2 = threading.Thread(target=run_exp2, daemon=True)
                t_exp2.start()
                self.assertTrue(exp2_discovered.wait(timeout=8))
                # Commit double-deleted m_late while Cycle 2 already passed discovery
                cc = server.get_db()
                cc.execute(
                    "UPDATE messages SET sender_state = 'deleted', receiver_state = 'deleted' WHERE id = ?",
                    (m_late_id,),
                )
                cc.commit()
                cc.close()
                release_exp2.set()
                t_exp2.join(timeout=10)
                self.assertFalse(t_exp2.is_alive())

            self.assertTrue(exp2_box.get("ok"), exp2_box)
            self.assertEqual(exp2_batches, [], "Late unlocked attachment must not trigger split-batch lock acquisition")
            # m_late stays intact and deferred until next cycle
            chk2 = server.get_db()
            late_row = chk2.execute("SELECT id FROM messages WHERE id = ?", (m_late_id,)).fetchone()
            self.assertIsNotNone(late_row)
            server._run_chat_expiration_cycle(chk2)
            chk2.commit()
            late_after = chk2.execute("SELECT id FROM messages WHERE id = ?", (m_late_id,)).fetchone()
            chk2.close()
            self.assertIsNone(late_after)
            server._process_chat_attachment_cleanup_queue()

    def test_07_pg_expiration_vs_permanent_delete_and_restore_concurrency(self):
        """Real PG16: concurrent _run_chat_expiration_cycle() and permanent-delete acquire
        sorted attachment locks before message mutations with zero deadlocks or leaks.
        """
        import psycopg2

        conn = server.get_db()
        pw_h, pw_s = server.hash_password("Pass123!")
        for uid, tok in [("pg_pd_a", "tok_pgpda"), ("pg_pd_b", "tok_pgpdb")]:
            conn.execute(
                "INSERT INTO users (id, name, handle, email, password_hash, salt, role, email_verified, account_status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'student', 1, 'active') ON CONFLICT (id) DO NOTHING",
                (uid, uid, uid, f"{uid}@example.com", pw_h, pw_s),
            )
            conn.execute(
                "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, '2099-01-01T00:00:00Z') "
                "ON CONFLICT (id) DO NOTHING",
                (f"pgs_{uid}", uid, tok),
            )
        conn.execute(
            "INSERT INTO friendships (id, user_id, friend_id, status) VALUES ('pgfr_pd', 'pg_pd_a', 'pg_pd_b', 'connected') "
            "ON CONFLICT (id) DO NOTHING"
        )
        conn.commit()
        conn.close()

        fake = _FakeCloudinaryBackend()
        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            ups = []
            for _ in range(2):
                st_u, up = self._req("/api/chat/attachments", method="POST", token="tok_pgpda", body={
                    "partner_id": "pg_pd_b", "data": _data_uri(TINY_PNG, "image/png"),
                })
                self.assertEqual(st_u, 201, up)
                ups.append((up["attachment"]["id"], up["attachment"]["url"]))
            ups.sort(key=lambda x: x[0])
            (aid_low, url_low), (aid_high, url_high) = ups

            _, ms1 = self._req("/api/chat/send", method="POST", token="tok_pgpda", body={
                "receiverId": "pg_pd_b", "message_type": "photo", "media_url": url_high, "content": "exp_high",
            })
            _, ms2 = self._req("/api/chat/send", method="POST", token="tok_pgpda", body={
                "receiverId": "pg_pd_b", "message_type": "photo", "media_url": url_low, "content": "pd_low",
            })
            _, ms3 = self._req("/api/chat/send", method="POST", token="tok_pgpda", body={
                "receiverId": "pg_pd_b", "message_type": "photo", "media_url": url_high, "content": "pd_high",
            })
            m1_id = ms1["message"]["id"]
            m2_id = ms2["message"]["id"]
            m3_id = ms3["message"]["id"]

            # Put m1 in expired trash, put m2 & m3 in trash (already deleted by receiver) for permanent-delete
            c = server.get_db()
            c.execute(
                "UPDATE messages SET sender_state = 'deleted', receiver_state = 'in_trash', "
                "trash_expires_at_receiver = '2020-01-01 00:00:00' WHERE id = ?",
                (m1_id,),
            )
            c.execute(
                "UPDATE messages SET sender_state = 'in_trash', receiver_state = 'deleted' WHERE id IN (?, ?)",
                (m2_id, m3_id),
            )
            c.commit()
            c.close()

            exp_ready = threading.Event()
            release_exp = threading.Event()
            exp_box, pd_box = {}, {}
            tls = threading.local()
            orig_exec = server.PostgresCursorWrapper.execute

            def pause_before_exp_update(cur_self, sql, params=None):
                if getattr(tls, "role", "") == "exp_pd" and "UPDATE messages SET receiver_state = 'deleted'" in str(sql):
                    exp_ready.set()
                    release_exp.wait(timeout=8)
                return orig_exec(cur_self, sql, params)

            def run_exp():
                tls.role = "exp_pd"
                ec = server.get_db()
                try:
                    server._run_chat_expiration_cycle(ec)
                    ec.commit()
                    exp_box["ok"] = True
                except Exception as exc:
                    ec.rollback()
                    exp_box["err"] = repr(exc)
                finally:
                    tls.role = ""
                    ec.close()

            def run_pd():
                if not exp_ready.wait(timeout=8):
                    pd_box["err"] = "timeout"
                    return
                pd_box["res"] = self._req(
                    "/api/chat/messages/permanent-delete",
                    method="POST",
                    token="tok_pgpda",
                    body={"message_ids": [m3_id, m2_id]},
                )

            with patch.object(server.PostgresCursorWrapper, "execute", pause_before_exp_update):
                t_e = threading.Thread(target=run_exp, daemon=True)
                t_p = threading.Thread(target=run_pd, daemon=True)
                t_e.start()
                t_p.start()
                self.assertTrue(exp_ready.wait(timeout=8))
                time.sleep(0.15)
                release_exp.set()
                t_e.join(timeout=10)
                t_p.join(timeout=10)
                self.assertFalse(t_e.is_alive())
                self.assertFalse(t_p.is_alive())

            self.assertTrue(exp_box.get("ok"), exp_box)
            self.assertEqual(pd_box["res"][0], 200, pd_box["res"])
            server._process_chat_attachment_cleanup_queue()

            chk = psycopg2.connect(self._dsn)
            try:
                chk_cur = chk.cursor()
                chk_cur.execute("SELECT id FROM messages WHERE id IN (%s, %s, %s)", (m1_id, m2_id, m3_id))
                self.assertEqual(chk_cur.fetchall(), [])
                chk_cur.execute(
                    "SELECT id, storage_deleted_at FROM chat_attachments WHERE id IN (%s, %s)",
                    (aid_low, aid_high),
                )
                rows = dict(chk_cur.fetchall())
                self.assertIsNotNone(rows.get(aid_low))
                self.assertIsNotNone(rows.get(aid_high))
            finally:
                chk.close()

    def test_08_pg_delete_account_extra_ids_rollback_reacquire_deadlock_free(self):
        """Real PG16: when delete-account discovers a lower-sorted concurrent attachment (`extra_ids`)
        after locking a higher-sorted attachment, it rolls back before any deletes (releasing the
        higher lock) and retries with a sorted union — preventing AB-BA deadlocks against permanent-delete.
        """
        import psycopg2

        conn = server.get_db()
        pw_h, pw_s = server.hash_password("Pass123!")
        for uid, tok in [("pg_ra_u1", "tok_pgrau1"), ("pg_ra_u2", "tok_pgrau2")]:
            conn.execute(
                "INSERT INTO users (id, name, handle, email, password_hash, salt, role, email_verified, account_status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'student', 1, 'active') ON CONFLICT (id) DO NOTHING",
                (uid, uid, uid, f"{uid}@example.com", pw_h, pw_s),
            )
            conn.execute(
                "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, '2099-01-01T00:00:00Z') "
                "ON CONFLICT (id) DO NOTHING",
                (f"pgs_{uid}", uid, tok),
            )
        conn.execute(
            "INSERT INTO friendships (id, user_id, friend_id, status) VALUES ('pgfr_ra', 'pg_ra_u1', 'pg_ra_u2', 'connected') "
            "ON CONFLICT (id) DO NOTHING"
        )
        conn.commit()
        conn.close()

        fake = _FakeCloudinaryBackend()
        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            _, up1 = self._req("/api/chat/attachments", method="POST", token="tok_pgrau1", body={
                "partner_id": "pg_ra_u2", "data": _data_uri(TINY_PNG, "image/png"),
            })
            _, up2 = self._req("/api/chat/attachments", method="POST", token="tok_pgrau2", body={
                "partner_id": "pg_ra_u1", "data": _data_uri(TINY_PNG, "image/png"),
            })
            aid1, url1 = up1["attachment"]["id"], up1["attachment"]["url"]
            aid2, url2 = up2["attachment"]["id"], up2["attachment"]["url"]
            if aid1 > aid2:
                victim_id, victim_tok = "pg_ra_u1", "tok_pgrau1"
                partner_id, partner_tok = "pg_ra_u2", "tok_pgrau2"
                aid_high, url_high = aid1, url1
                aid_low, url_low = aid2, url2
            else:
                victim_id, victim_tok = "pg_ra_u2", "tok_pgrau2"
                partner_id, partner_tok = "pg_ra_u1", "tok_pgrau1"
                aid_high, url_high = aid2, url2
                aid_low, url_low = aid1, url1

            # victim sends m_high to partner; victim deletes for_me (retention 0 -> deleted), partner puts in trash
            _, ms_high = self._req("/api/chat/send", method="POST", token=victim_tok, body={
                "receiverId": partner_id, "message_type": "photo", "media_url": url_high, "content": "high",
            })
            m_high_id = ms_high["message"]["id"]
            c = server.get_db()
            c.execute("UPDATE messages SET sender_state = 'deleted', receiver_state = 'in_trash' WHERE id = ?", (m_high_id,))
            c.commit()
            c.close()

            del_locked_high = threading.Event()
            release_del_recheck = threading.Event()
            pd_holding_low = threading.Event()
            rollback_counter = {"count": 0}
            del_box, pd_box = {}, {}

            tls = threading.local()
            orig_do_post = server.KandidHandler.do_POST
            orig_acq = server._acquire_chat_attachment_locks
            orig_rollback = server.PooledPostgresConnectionWrapper.rollback

            def tagged_post(handler_self):
                tls.tag = handler_self.headers.get("X-Test-Tag", "")
                try:
                    return orig_do_post(handler_self)
                finally:
                    tls.tag = ""

            def hooked_acq(conn_arg, cur_arg, ids_arg):
                res = orig_acq(conn_arg, cur_arg, ids_arg)
                if getattr(tls, "tag", "") == "del_acct" and aid_high in ids_arg and aid_low not in ids_arg:
                    del_locked_high.set()
                    release_del_recheck.wait(timeout=8)
                elif getattr(tls, "tag", "") == "pd_low_high":
                    # We only reach here after BOTH aid_low and aid_high succeeded, so hook BEFORE aid_high below!
                    pass
                return res

            orig_exec = server.PostgresCursorWrapper.execute

            def hooked_exec(cur_self, sql, params=None):
                # Trigger right when Thread 3 (`pd_low_high`) already acquired aid_low and tries to acquire aid_high
                if getattr(tls, "tag", "") == "pd_low_high" and "pg_advisory_xact_lock" in str(sql) and params and f"chat_att:{aid_high}" in str(params):
                    pd_holding_low.set()
                return orig_exec(cur_self, sql, params)

            def hooked_rollback(wrapper_self):
                if getattr(tls, "tag", "") == "del_acct":
                    rollback_counter["count"] += 1
                return orig_rollback(wrapper_self)

            def run_delete_account():
                del_box["res"] = self._req(
                    "/api/user/delete-account",
                    method="POST",
                    token=victim_tok,
                    body={"confirmation": "DELETE"},
                    extra_headers={"X-Test-Tag": "del_acct"},
                )

            def run_concurrent_send_and_pd():
                if not del_locked_high.wait(timeout=8):
                    pd_box["err"] = "timeout waiting for del_acct initial lock"
                    return
                # Partner binds aid_low to a new message to victim -> commits (201) because aid_low != aid_high!
                st_s, ms_low = self._req("/api/chat/send", method="POST", token=partner_tok, body={
                    "receiverId": victim_id, "message_type": "photo", "media_url": url_low, "content": "low_late",
                })
                if st_s != 201:
                    pd_box["err"] = f"unexpected send status: {st_s} {ms_low}"
                    release_del_recheck.set()
                    return
                m_low_id = ms_low["message"]["id"]
                cc = server.get_db()
                cc.execute("UPDATE messages SET sender_state = 'in_trash', receiver_state = 'deleted' WHERE id = ?", (m_low_id,))
                cc.commit()
                cc.close()
                # Partner now calls permanent-delete([m_low_id, m_high_id]) -> locks aid_low FIRST, then blocks on aid_high!
                pd_box["res"] = self._req(
                    "/api/chat/messages/permanent-delete",
                    method="POST",
                    token=partner_tok,
                    body={"message_ids": [m_high_id, m_low_id]},
                    extra_headers={"X-Test-Tag": "pd_low_high"},
                )

            with patch.object(server.KandidHandler, "do_POST", tagged_post), \
                 patch.object(server, "_acquire_chat_attachment_locks", hooked_acq), \
                 patch.object(server.PostgresCursorWrapper, "execute", hooked_exec), \
                 patch.object(server.PooledPostgresConnectionWrapper, "rollback", hooked_rollback):
                t_del = threading.Thread(target=run_delete_account, daemon=True)
                t_pd = threading.Thread(target=run_concurrent_send_and_pd, daemon=True)
                t_del.start()
                t_pd.start()
                self.assertTrue(pd_holding_low.wait(timeout=8), "permanent-delete did not reach aid_low -> aid_high contention")
                time.sleep(0.15)  # Ensure permanent-delete is actively blocked on pg_advisory_xact_lock(aid_high)
                release_del_recheck.set()
                t_del.join(timeout=10)
                t_pd.join(timeout=10)
                self.assertFalse(t_del.is_alive())
                self.assertFalse(t_pd.is_alive())

            self.assertGreaterEqual(rollback_counter["count"], 1, "delete-account must rollback before reacquiring lower extra_ids")
            self.assertEqual(del_box["res"][0], 200, del_box["res"])
            self.assertEqual(pd_box["res"][0], 200, pd_box["res"])

            chk = psycopg2.connect(self._dsn)
            try:
                chk_cur = chk.cursor()
                chk_cur.execute("SELECT id FROM users WHERE id = %s", (victim_id,))
                self.assertIsNone(chk_cur.fetchone())
                chk_cur.execute("SELECT id FROM messages WHERE sender_id = %s OR receiver_id = %s", (victim_id, victim_id))
                self.assertEqual(chk_cur.fetchall(), [])
                chk_cur.execute("SELECT id, storage_deleted_at FROM chat_attachments WHERE id IN (%s, %s)", (aid_low, aid_high))
                att_map = dict(chk_cur.fetchall())
                self.assertIsNotNone(att_map.get(aid_low))
                self.assertIsNone(att_map.get(aid_high))
                chk_cur.execute("SELECT att_id FROM chat_attachment_cleanup_queue WHERE att_id IN (%s, %s)", (aid_low, aid_high))
                self.assertEqual(chk_cur.fetchall(), [])
            finally:
                chk.close()
            destroyed_pids = {c["form"].get("public_id") for c in fake.destroy_calls}
            self.assertIn(f"kandid/chat_attachments/{aid_low}", destroyed_pids)
            self.assertIn(f"kandid/chat_attachments/{aid_high}", destroyed_pids)

    def test_09_pg_delete_account_empty_candidates_vs_concurrent_upload_and_send(self):
        """Real PG16: when delete-account starts with 0 attachments, concurrent attachment upload
        or chat send committing before `SELECT ... FOR UPDATE` on `users` is caught during the
        post-lock recheck (rolling back and locking sorted union), preventing ON DELETE CASCADE
        metadata loss and orphaned Cloudinary assets.
        """
        import psycopg2

        conn = server.get_db()
        pw_h, pw_s = server.hash_password("Pass123!")
        for uid, tok in [("pg_emp_v", "tok_pgempv"), ("pg_emp_p", "tok_pgempp")]:
            conn.execute(
                "INSERT INTO users (id, name, handle, email, password_hash, salt, role, email_verified, account_status) "
                "VALUES (?, ?, ?, ?, ?, ?, 'student', 1, 'active') ON CONFLICT (id) DO NOTHING",
                (uid, uid, uid, f"{uid}@example.com", pw_h, pw_s),
            )
            conn.execute(
                "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, '2099-01-01T00:00:00Z') "
                "ON CONFLICT (id) DO NOTHING",
                (f"pgs_{uid}", uid, tok),
            )
        conn.execute(
            "INSERT INTO friendships (id, user_id, friend_id, status) VALUES ('pgfr_emp', 'pg_emp_v', 'pg_emp_p', 'connected') "
            "ON CONFLICT (id) DO NOTHING"
        )
        conn.commit()
        conn.close()

        fake = _FakeCloudinaryBackend()
        with fake.env_patch(), patch.dict(os.environ, {"CHAT_ATTACHMENTS_STORAGE": "cloudinary"}), \
             patch("urllib.request.urlopen", side_effect=fake.urlopen):
            initial_scan_done = threading.Event()
            allow_for_update = threading.Event()
            del_box = {}
            up_v_box, send_p_box = {}, {}
            rollback_count = {"n": 0}
            tls = threading.local()

            orig_do_post = server.KandidHandler.do_POST
            orig_exec = server.PostgresCursorWrapper.execute
            orig_rollback = server.PooledPostgresConnectionWrapper.rollback

            def tagged_post(handler_self):
                tls.tag = handler_self.headers.get("X-Test-Tag", "")
                try:
                    return orig_do_post(handler_self)
                finally:
                    tls.tag = ""

            def paused_before_user_lock(cur_self, sql, params=None):
                if getattr(tls, "tag", "") == "del_empty" and "DELETE FROM messages WHERE sender_id" in str(sql):
                    if not initial_scan_done.is_set():
                        initial_scan_done.set()
                        allow_for_update.wait(timeout=8)
                return orig_exec(cur_self, sql, params)

            def counted_rollback(wrapper_self):
                if getattr(tls, "tag", "") == "del_empty":
                    rollback_count["n"] += 1
                return orig_rollback(wrapper_self)

            def run_del_empty():
                del_box["res"] = self._req(
                    "/api/user/delete-account",
                    method="POST",
                    token="tok_pgempv",
                    body={"confirmation": "DELETE"},
                    extra_headers={"X-Test-Tag": "del_empty"},
                )

            def run_concurrent_late_activity():
                if not initial_scan_done.wait(timeout=8):
                    up_v_box["err"] = "timeout waiting for delete-account scan"
                    return
                try:
                    # 1) Victim uploads an attachment concurrently after initial empty scan
                    up_v_box["res"] = self._req(
                        "/api/chat/attachments",
                        method="POST",
                        token="tok_pgempv",
                        body={"partner_id": "pg_emp_p", "data": _data_uri(TINY_PNG, "image/png")},
                    )
                    # 2) Partner uploads and sends an attachment to victim concurrently
                    st_p, up_p = self._req(
                        "/api/chat/attachments",
                        method="POST",
                        token="tok_pgempp",
                        body={"partner_id": "pg_emp_v", "data": _data_uri(TINY_PNG, "image/png")},
                    )
                    if st_p != 201:
                        send_p_box["err"] = f"partner upload failed: {st_p} {up_p}"
                        return
                    send_p_box["up"] = up_p
                    send_p_box["res"] = self._req(
                        "/api/chat/send",
                        method="POST",
                        token="tok_pgempp",
                        body={
                            "receiverId": "pg_emp_v",
                            "message_type": "photo",
                            "media_url": up_p["attachment"]["url"],
                            "content": "late_to_victim",
                        },
                    )
                finally:
                    allow_for_update.set()

            with patch.object(server.KandidHandler, "do_POST", tagged_post), \
                 patch.object(server.PostgresCursorWrapper, "execute", paused_before_user_lock), \
                 patch.object(server.PooledPostgresConnectionWrapper, "rollback", counted_rollback):
                t_del = threading.Thread(target=run_del_empty, daemon=True)
                t_race = threading.Thread(target=run_concurrent_late_activity, daemon=True)
                t_del.start()
                t_race.start()
                t_del.join(timeout=10)
                t_race.join(timeout=10)
                self.assertFalse(t_del.is_alive())
                self.assertFalse(t_race.is_alive())

            self.assertEqual(up_v_box["res"][0], 201, up_v_box)
            self.assertEqual(send_p_box["res"][0], 201, send_p_box)
            self.assertEqual(del_box["res"][0], 200, del_box)
            self.assertGreaterEqual(rollback_count["n"], 1, "delete-account must rollback & reacquire when concurrent attachments arrive after empty initial scan")

            aid_v = up_v_box["res"][1]["attachment"]["id"]
            aid_p = send_p_box["up"]["attachment"]["id"]

            chk = psycopg2.connect(self._dsn)
            try:
                chk_cur = chk.cursor()
                chk_cur.execute("SELECT id FROM users WHERE id = 'pg_emp_v'")
                self.assertIsNone(chk_cur.fetchone())
                chk_cur.execute("SELECT id FROM messages WHERE sender_id = 'pg_emp_v' OR receiver_id = 'pg_emp_v'")
                self.assertEqual(chk_cur.fetchall(), [])
                chk_cur.execute("SELECT att_id FROM chat_attachment_cleanup_queue WHERE att_id IN (%s, %s)", (aid_v, aid_p))
                self.assertEqual(chk_cur.fetchall(), [])
                chk_cur.execute("SELECT id, storage_deleted_at FROM chat_attachments WHERE id IN (%s, %s)", (aid_v, aid_p))
                att_map = dict(chk_cur.fetchall())
                # Victim upload cascaded away on users delete, partner upload remains marked deleted
                self.assertIsNone(att_map.get(aid_v))
                self.assertIsNotNone(att_map.get(aid_p))
            finally:
                chk.close()

            self.assertNotIn(("authenticated", f"kandid/chat_attachments/{aid_v}", "png"), fake.assets)
            self.assertNotIn(("authenticated", f"kandid/chat_attachments/{aid_p}", "png"), fake.assets)
            destroyed_pids = {c["form"].get("public_id") for c in fake.destroy_calls}
            self.assertIn(f"kandid/chat_attachments/{aid_v}", destroyed_pids)
            self.assertIn(f"kandid/chat_attachments/{aid_p}", destroyed_pids)


if __name__ == "__main__":
    unittest.main()
