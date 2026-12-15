#!/usr/bin/env python3
"""Regression tests for /api/notifications mixed timestamp ordering & time_ago formatting."""

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

os.environ["DATABASE_URL"] = ""
os.environ["ENVIRONMENT"] = "development"

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

import server


class _MockSocket:
    def __init__(self, raw_bytes):
        self.rfile = io.BytesIO(raw_bytes)
        self.wfile = io.BytesIO()

    def makefile(self, mode, *args, **kwargs):
        return self.rfile if "r" in mode else self.wfile

    def sendall(self, data):
        self.wfile.write(data)

    def close(self):
        pass


class _DummyServer:
    server_address = ("127.0.0.1", 8080)


class NotificationsOrderingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="kandid_notif_order_")
        cls._orig_db = server.DB_FILE
        cls._orig_url = server.DATABASE_URL
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "notif.db")
        server.init_db()

        conn = server.get_db()
        conn.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt) VALUES (?, ?, ?, ?, ?, ?)",
            ("u_notif_1", "notif1@test.local", "notif1", "Notif User", "h", "s"),
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
            ("sess_notif_1", "u_notif_1", "tok_notif_1", "2099-01-01T00:00:00Z"),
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
        conn.execute("DELETE FROM notifications")
        conn.commit()
        conn.close()

    def _request(self, method, path, body=None):
        payload = json.dumps(body).encode("utf-8") if body is not None else b""
        headers = (
            f"{method} {path} HTTP/1.1\r\n"
            "Host: localhost\r\n"
            "Authorization: Bearer tok_notif_1\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\n\r\n"
        ).encode("ascii") + payload
        sock = _MockSocket(headers)
        server.KandidHandler(sock, ("127.0.0.1", 50001), _DummyServer())
        raw_resp = sock.wfile.getvalue()
        head_raw, body_raw = raw_resp.split(b"\r\n\r\n", 1)
        status = int(head_raw.split(b"\r\n")[0].split()[1])
        return status, json.loads(body_raw.decode("utf-8"))

    def test_mixed_space_iso_and_offset_timestamps_sort_chronologically_newest_first(self):
        now_utc = datetime.now(timezone.utc)
        # Same-day CURRENT_TIMESTAMP style (space separator, newest: 10 min ago)
        ts_newest_space = (now_utc - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
        # Earlier same-day ISO 'T' separator (40 min ago): naive TEXT sort puts 'T' > ' ', must sort AFTER 10 min ago
        ts_older_iso = (now_utc - timedelta(minutes=40)).strftime("%Y-%m-%dT%H:%M:%S.%f")
        # Timezone-offset ISO timestamp (+05:30 equivalent to 20 min ago UTC)
        ist_dt = (now_utc - timedelta(minutes=20)).astimezone(timezone(timedelta(hours=5, minutes=30)))
        ts_mid_ist = ist_dt.isoformat()
        # 36 days old (weeks >= 5 -> "1 MONTH AGO")
        ts_old_month = (now_utc - timedelta(days=36)).strftime("%Y-%m-%d %H:%M:%S")

        conn = server.get_db()
        rows = [
            ("n_old_month", "Reaction from @founder", "1mo old", "reaction", 0, ts_old_month),
            ("n_older_iso", "Older ISO T notif", "40m old", "message", 0, ts_older_iso),
            ("n_mid_ist", "Middle IST offset notif", "20m old", "message", 0, ts_mid_ist),
            ("n_newest_space", "Newest space CURRENT_TIMESTAMP notif", "10m old", "message", 0, ts_newest_space),
        ]
        for nid, title, body, ntype, is_read, created_at in rows:
            conn.execute(
                "INSERT INTO notifications (id, user_id, title, body, type, is_read, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (nid, "u_notif_1", title, body, ntype, is_read, created_at),
            )
        conn.commit()
        conn.close()

        status, data = self._request("GET", "/api/notifications")
        self.assertEqual(status, 200)
        self.assertTrue(data.get("success"))
        ids = [n["id"] for n in data["notifications"]]
        self.assertEqual(ids, ["n_newest_space", "n_mid_ist", "n_older_iso", "n_old_month"])
        self.assertIn("MIN AGO", data["notifications"][0]["time_ago"])
        self.assertIn("MIN AGO", data["notifications"][1]["time_ago"])
        self.assertIn("MIN AGO", data["notifications"][2]["time_ago"])
        self.assertEqual(data["notifications"][3]["time_ago"], "1 MONTH AGO")

        hb_status, hb_data = self._request("POST", "/api/heartbeat", body={})
        self.assertEqual(hb_status, 200)
        self.assertEqual((hb_data.get("latestNotification") or {}).get("id"), "n_newest_space")


if __name__ == "__main__":
    unittest.main()
