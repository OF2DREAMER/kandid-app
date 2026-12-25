#!/usr/bin/env python3
"""Regression test: legacy unvalidated POST /api/auth/signup route is removed."""

import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("DATABASE_URL", "")

import server


class LegacySignupRemovedTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self._orig_db = server.DB_FILE
        self._orig_db_url = server.DATABASE_URL
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(self.tmpdir.name, "test_legacy_signup.db")
        server.init_db()
        self.httpd = server.KandidThreadingServer(("127.0.0.1", 0), server.KandidHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        server.DB_FILE = self._orig_db
        server.DATABASE_URL = self._orig_db_url
        self.tmpdir.cleanup()

    def test_post_legacy_signup_returns_404_and_creates_no_user(self):
        payload = json.dumps({
            "email": "attacker@example.com",
            "handle": "attacker_legacy",
            "name": "Attacker",
        }).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/auth/signup",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 404)
        ctx.exception.close()

        conn = sqlite3.connect(server.DB_FILE)
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM users WHERE email = ? OR handle = ?",
                ("attacker@example.com", "attacker_legacy"),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)

    def test_route_removed_from_server_source(self):
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py")
        with open(path, "r", encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn('"/api/auth/signup"', src)
        self.assertNotIn('"pass123"', src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
