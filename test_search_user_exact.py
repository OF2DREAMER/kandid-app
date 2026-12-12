#!/usr/bin/env python3
"""Exact user search must return the profile, not only Moments.

Runs the real KandidHandler /api/search endpoint over a socketpair against a
disposable SQLite database. No production database, no production data, no
network.

Covers: exact handle, @handle, case-insensitivity, exact-match ranking,
banned and unknown accounts, blocking, renamed handles with a stale
denormalized posts.author_handle, and the response schema.
"""

import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta

os.environ["DATABASE_URL"] = ""
os.environ["ENVIRONMENT"] = "development"

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server
from server import KandidHandler

TOKEN_VIEWER = "test_token_sv_viewer"

USERS = [
    # id, handle, name, campus, role
    ("u_sv_viewer", "viewer", "Viewer User", "North City University", "student"),
    # Name sorts last on purpose: exact-handle ranking must not depend on name.
    ("u_sv_salena", "salena", "Zara", "North City University", "student"),
    ("u_sv_fan", "salena_fan", "Salena Fan", "Delhi", "student"),
    ("u_sv_two", "salena_two", "Salena Two", "Mumbai", "student"),
    ("u_sv_banned", "bannedsalena", "Salena Banned", "North City University", "banned"),
    ("u_sv_blocked", "salena_blocked", "Salena Blocked", "Pune", "student"),
    ("u_sv_new", "salena_new", "Salena New", "Chennai", "student"),
]

POSTS = [
    # id, user_id, author_handle, caption
    ("p_sv_salena", "u_sv_salena", "salena", "hello from salena"),
    ("p_sv_banned", "u_sv_banned", "bannedsalena", "banned moment"),
    ("p_sv_ghost", "u_sv_salena", "ghostsalena", "moment whose author handle matches no profile"),
    ("p_sv_old", "u_sv_new", "salena_old", "old handle moment"),
]


class SearchUserExactBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kindid_search_user_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "kindid_search_user.db")
        server.init_db()

        now_iso = datetime.now().isoformat()
        future_iso = (datetime.now() + timedelta(days=1)).isoformat()

        conn = server.get_db()
        cursor = conn.cursor()
        for uid, handle, name, campus, role in USERS:
            cursor.execute(
                "INSERT OR REPLACE INTO users (id, email, handle, name, password_hash, salt, campus, role) "
                "VALUES (?, ?, ?, ?, 'hash', 'salt', ?, ?)",
                (uid, f"{handle}@test.local", handle, name, campus, role),
            )
        cursor.execute(
            "INSERT OR REPLACE INTO sessions (id, token, user_id, expires_at, created_at) "
            "VALUES ('sess_sv_viewer', ?, 'u_sv_viewer', ?, ?)",
            (TOKEN_VIEWER, future_iso, now_iso),
        )
        for pid, uid, ahandle, caption in POSTS:
            cursor.execute(
                "INSERT OR REPLACE INTO posts (id, user_id, author_name, author_handle, campus, "
                "main_img, pip_img, caption, circle, region, is_private) "
                "VALUES (?, ?, 'Author', ?, 'North City University', 'i.jpg', 'p.jpg', ?, 'campus', 'all', 0)",
                (pid, uid, ahandle, caption),
            )
        cursor.execute("DELETE FROM blocks WHERE user_id = 'u_sv_viewer'")
        cursor.execute(
            "INSERT OR REPLACE INTO blocks (user_id, blocked_user_id) VALUES ('u_sv_viewer', 'u_sv_blocked')"
        )
        conn.commit()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        server.DB_FILE = cls._orig_db
        server.DATABASE_URL = cls._orig_url
        shutil.rmtree(cls._tmpdir, ignore_errors=True)

    def _request(self, path, token=None):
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

        s2.settimeout(5.0)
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
        t.join(timeout=5.0)

        raw = b"".join(chunks).decode("utf-8", "replace")
        head, _, body = raw.partition("\r\n\r\n")
        status = int(head.split(" ")[1]) if head else 0
        return status, json.loads(body) if body.strip() else {}

    def _search(self, q, type_param="all", token=TOKEN_VIEWER):
        status, body = self._request(
            "/api/search?q=" + q + "&type=" + type_param, token=token
        )
        self.assertEqual(status, 200, body)
        return body

    @staticmethod
    def _handles(body):
        return [p.get("handle") for p in body.get("people", [])]

    @staticmethod
    def _moment_ids(body):
        return [m.get("id") for m in body.get("moments", [])]


class SearchUserExactTests(SearchUserExactBase):
    def test_01_exact_handle_returns_profile(self):
        body = self._search("salena")
        self.assertIn("salena", self._handles(body), body.get("people"))

    def test_02_at_prefixed_handle_returns_profile(self):
        body = self._search("%40salena")
        self.assertIn("salena", self._handles(body), body.get("people"))

    def test_03_case_insensitive_handle(self):
        body = self._search("SALENA")
        self.assertIn("salena", self._handles(body), body.get("people"))

    def test_04_exact_match_ranks_above_partial_matches(self):
        body = self._search("salena")
        handles = self._handles(body)
        self.assertTrue(handles, body.get("people"))
        self.assertEqual(handles[0], "salena",
                         "the exact handle must be the first people result")
        self.assertIn("salena_fan", handles, "partial matches must still appear")

    def test_05_at_prefixed_people_only(self):
        body = self._search("%40salena", type_param="people")
        self.assertEqual(self._handles(body)[0], "salena")

    def test_06_banned_user_stays_out_of_people(self):
        body = self._search("bannedsalena")
        self.assertEqual(self._handles(body), [],
                         "a banned account must never appear as a person result")

    def test_07_moment_author_handle_does_not_create_a_profile(self):
        body = self._search("ghostsalena")
        self.assertEqual(self._handles(body), [],
                         "a Moment author handle must not synthesize a people result")
        self.assertIn("p_sv_ghost", self._moment_ids(body))

    def test_08_blocked_user_visibility_unchanged(self):
        authed = self._search("salena_blocked")
        self.assertEqual(self._handles(authed), [],
                         "a blocked account must stay hidden from the blocker")
        anon = self._search("salena_blocked", token=None)
        self.assertIn("salena_blocked", self._handles(anon),
                      "blocking is viewer-scoped, not a global account restriction")

    def test_09_renamed_handle_finds_profile_and_documents_stale_moment_author(self):
        current = self._search("salena_new")
        self.assertIn("salena_new", self._handles(current))

        # Posts keep the handle they were captured with. Searching that old
        # text still matches the Moment, but it must not fabricate a profile.
        stale = self._search("salena_old")
        self.assertEqual(self._handles(stale), [],
                         "a stale posts.author_handle must not expose a profile")
        self.assertIn("p_sv_old", self._moment_ids(stale),
                      "existing Moment authorship is not rewritten by this fix")

    def test_10_moment_of_banned_author_is_unchanged(self):
        body = self._search("bannedsalena")
        self.assertEqual(self._handles(body), [])
        self.assertIn("p_sv_banned", self._moment_ids(body),
                      "Moment visibility is unchanged; only people eligibility is fixed")

    def test_11_response_schema_unchanged(self):
        body = self._search("salena")
        self.assertEqual(
            set(body.keys()),
            {"success", "query", "type", "activeNodes", "sectors", "frequencies",
             "people", "places", "communities", "campuses", "moments"},
        )
        self.assertEqual(body["query"], "salena")
        self.assertEqual(body["type"], "all")
        person = next(p for p in body["people"] if p["handle"] == "salena")
        for key in ("id", "name", "handle", "avatar_url", "avatar_letter", "campus",
                    "bio", "connection_status", "is_connected", "is_requested"):
            self.assertIn(key, person, key)


if __name__ == "__main__":
    unittest.main(verbosity=2)
