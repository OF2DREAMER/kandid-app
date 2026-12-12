#!/usr/bin/env python3
"""Regression tests for POST /api/friend/reject (Decline a connection request).

Drives the real KandidHandler over a socketpair with a temporary SQLite
database. No network, no production data.

Covers:
  * The recipient declines an incoming pending request.
  * The declined request is gone from the inbox on a fresh fetch.
  * The sender cannot decline their own outgoing request.
  * An unrelated user cannot decline another user's request.
  * An accepted friendship is never deleted by Decline.
  * Duplicate Decline is handled safely.
  * Nonexistent, missing, invalid and self targets.
  * Unauthenticated calls and the wrong HTTP method.
  * Cancel and disconnect keep their existing behaviour.
"""

import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

os.environ["DATABASE_URL"] = ""
os.environ["ENVIRONMENT"] = "development"

import server  # noqa: E402
from server import KandidHandler  # noqa: E402


class _Dummy:
    pass


def _http(method, path, token, body=None, timeout=8.0):
    """Send one HTTP request to a fresh KandidHandler over a socketpair."""
    s1, s2 = socket.socketpair()

    def run():
        try:
            KandidHandler(s1, ("127.0.0.1", 1), _Dummy())
        except Exception:
            pass
        finally:
            try:
                s1.close()
            except Exception:
                pass

    t = threading.Thread(target=run, daemon=True)
    t.start()
    data = json.dumps(body or {}).encode()
    text = "%s %s HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n" % (method, path)
    if token:
        text += "Authorization: Bearer %s\r\n" % token
    if method == "POST":
        text += "Content-Type: application/json\r\nContent-Length: %d\r\n" % len(data)
    text += "\r\n"
    s2.settimeout(timeout)
    s2.sendall(text.encode() + (data if method == "POST" else b""))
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
    t.join(timeout)
    raw = b"".join(chunks).decode("utf-8", "replace")
    head, _, payload = raw.partition("\r\n\r\n")
    try:
        status = int(head.split(" ")[1])
    except Exception:
        status = 0
    try:
        parsed = json.loads(payload) if payload.strip() else {}
    except Exception:
        parsed = {"_raw": payload[:200]}
    return status, parsed


class DeclineConnectionRequestEndpoint(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.mkdtemp(prefix="decline_endpoint_")
        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls._tmpdir, "test.db")
        server.init_db()

        cls.tokens = {
            "sender": "tok_sender",
            "recip": "tok_recip",
            "other": "tok_other",
        }
        future = (datetime.now() + timedelta(days=1)).isoformat()
        now = datetime.now().isoformat()
        conn = server.get_db()
        cur = conn.cursor()
        for uid in ("u_sender", "u_recip", "u_other"):
            cur.execute(
                "INSERT OR REPLACE INTO users (id,email,handle,name,password_hash,salt,role) "
                "VALUES (?,?,?,?,'h','s','student')",
                (uid, uid + "@t.local", uid, uid),
            )
        for uid, tok in (("u_sender", cls.tokens["sender"]),
                         ("u_recip", cls.tokens["recip"]),
                         ("u_other", cls.tokens["other"])):
            cur.execute(
                "INSERT OR REPLACE INTO sessions (id,token,user_id,expires_at,created_at) "
                "VALUES (?,?,?,?,?)",
                ("s_" + uid, tok, uid, future, now),
            )
        conn.commit()
        conn.close()

    def setUp(self):
        conn = server.get_db()
        conn.execute("DELETE FROM friendships")
        conn.execute("DELETE FROM notifications")
        conn.commit()
        conn.close()

    # ── helpers ──────────────────────────────────────────────────────────
    def _seed(self, user_id, friend_id, status="pending"):
        conn = server.get_db()
        conn.execute("DELETE FROM friendships")
        conn.execute(
            "INSERT INTO friendships (id,user_id,friend_id,status) VALUES (?,?,?,?)",
            ("fr_" + user_id + "_" + friend_id + "_" + status, user_id, friend_id, status),
        )
        conn.commit()
        conn.close()

    def _seed_pair_accepted(self):
        conn = server.get_db()
        conn.execute("DELETE FROM friendships")
        conn.execute(
            "INSERT INTO friendships (id,user_id,friend_id,status) VALUES ('fr_a','u_sender','u_recip','accepted')"
        )
        conn.execute(
            "INSERT INTO friendships (id,user_id,friend_id,status) VALUES ('fr_b','u_recip','u_sender','accepted')"
        )
        conn.commit()
        conn.close()

    def _rows(self):
        conn = server.get_db()
        rows = conn.execute(
            "SELECT user_id, friend_id, status FROM friendships ORDER BY user_id, friend_id"
        ).fetchall()
        conn.close()
        return [tuple(r) for r in rows]

    def _inbox(self, token):
        status, body = _http("GET", "/api/friend/requests", token)
        self.assertEqual(status, 200, body)
        return [r.get("id") for r in (body.get("requests") or [])]

    # ── tests ────────────────────────────────────────────────────────────
    def test_01_recipient_declines_incoming_pending(self):
        self._seed("u_sender", "u_recip")
        status, body = _http("POST", "/api/friend/reject", self.tokens["recip"],
                             {"target_user_id": "u_sender"})
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("success"), body)
        self.assertEqual(body.get("status"), "declined")
        self.assertEqual(self._rows(), [])

    def test_02_declined_request_stays_absent_after_fresh_fetch(self):
        self._seed("u_sender", "u_recip")
        self.assertIn("u_sender", self._inbox(self.tokens["recip"]))
        _http("POST", "/api/friend/reject", self.tokens["recip"], {"target_user_id": "u_sender"})
        self.assertEqual(self._inbox(self.tokens["recip"]), [])
        self.assertEqual(self._inbox(self.tokens["recip"]), [])

    def test_03_sender_cannot_decline_own_outgoing_request(self):
        self._seed("u_sender", "u_recip")
        status, body = _http("POST", "/api/friend/reject", self.tokens["sender"],
                             {"target_user_id": "u_recip"})
        self.assertEqual(status, 200, body)
        self.assertFalse(body.get("success"), "the sender must not be able to decline")
        self.assertEqual(body.get("code"), "NOT_PENDING")
        self.assertEqual(self._rows(), [("u_sender", "u_recip", "pending")],
                         "the outgoing request must survive")
        self.assertEqual(self._inbox(self.tokens["recip"]), ["u_sender"])

    def test_04_unrelated_user_cannot_decline_another_request(self):
        self._seed("u_sender", "u_recip")
        status, body = _http("POST", "/api/friend/reject", self.tokens["other"],
                             {"target_user_id": "u_sender"})
        self.assertEqual(status, 200, body)
        self.assertFalse(body.get("success"), "an unrelated user must not delete the request")
        self.assertEqual(body.get("code"), "NO_REQUEST")
        self.assertEqual(self._rows(), [("u_sender", "u_recip", "pending")])

    def test_05_unrelated_user_cannot_decline_by_guessing_the_recipient(self):
        self._seed("u_sender", "u_recip")
        status, body = _http("POST", "/api/friend/reject", self.tokens["other"],
                             {"target_user_id": "u_recip"})
        self.assertEqual(status, 200, body)
        self.assertFalse(body.get("success"))
        self.assertEqual(self._rows(), [("u_sender", "u_recip", "pending")])

    def test_06_accepted_friendship_is_never_deleted(self):
        self._seed_pair_accepted()
        status, body = _http("POST", "/api/friend/reject", self.tokens["recip"],
                             {"target_user_id": "u_sender"})
        self.assertEqual(status, 200, body)
        self.assertFalse(body.get("success"), "an accepted friendship must not be declined")
        self.assertEqual(body.get("code"), "NOT_PENDING")
        self.assertEqual(
            self._rows(),
            [("u_recip", "u_sender", "accepted"), ("u_sender", "u_recip", "accepted")],
        )

    def test_07_duplicate_decline_is_safe(self):
        self._seed("u_sender", "u_recip")
        first_status, first = _http("POST", "/api/friend/reject", self.tokens["recip"],
                                    {"target_user_id": "u_sender"})
        second_status, second = _http("POST", "/api/friend/reject", self.tokens["recip"],
                                      {"target_user_id": "u_sender"})
        self.assertEqual((first_status, second_status), (200, 200))
        self.assertTrue(first.get("success"))
        self.assertFalse(second.get("success"), "the second decline must report the truth")
        self.assertEqual(second.get("code"), "NO_REQUEST")
        self.assertEqual(self._rows(), [])

    def test_08_nonexistent_target_is_safe(self):
        self._seed("u_sender", "u_recip")
        status, body = _http("POST", "/api/friend/reject", self.tokens["recip"],
                             {"target_user_id": "u_ghost"})
        self.assertEqual(status, 200, body)
        self.assertFalse(body.get("success"))
        self.assertEqual(body.get("code"), "NO_REQUEST")
        self.assertEqual(self._rows(), [("u_sender", "u_recip", "pending")])

    def test_09_missing_target_is_rejected(self):
        status, body = _http("POST", "/api/friend/reject", self.tokens["recip"], {})
        self.assertEqual(status, 400, body)
        self.assertFalse(body.get("success"))

    def test_10_self_decline_is_rejected(self):
        status, body = _http("POST", "/api/friend/reject", self.tokens["recip"],
                             {"target_user_id": "u_recip"})
        self.assertEqual(status, 400, body)
        self.assertFalse(body.get("success"))
        self.assertEqual(body.get("code"), "SELF_DECLINE")

    def test_11_unauthenticated_is_401(self):
        status, body = _http("POST", "/api/friend/reject", None, {"target_user_id": "u_sender"})
        self.assertEqual(status, 401, body)
        self.assertFalse(body.get("success"))

    def test_12_get_method_has_no_route(self):
        status, _ = _http("GET", "/api/friend/reject", self.tokens["recip"])
        self.assertEqual(status, 404)

    def test_13_cancel_of_outgoing_request_still_works(self):
        self._seed("u_sender", "u_recip")
        status, body = _http("POST", "/api/friend/cancel", self.tokens["sender"],
                             {"target_user_id": "u_recip"})
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("success"), body)
        self.assertEqual(self._rows(), [])

    def test_14_disconnect_of_accepted_friendship_still_works(self):
        self._seed_pair_accepted()
        status, body = _http("POST", "/api/friend/disconnect", self.tokens["recip"],
                             {"target_user_id": "u_sender"})
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("success"), body)
        self.assertEqual(self._rows(), [])

    def test_15_accept_still_connects_both_directions(self):
        self._seed("u_sender", "u_recip")
        status, body = _http("POST", "/api/friend/accept", self.tokens["recip"],
                             {"target_user_id": "u_sender"})
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("success"), body)
        rows = dict(((u, f), s) for u, f, s in self._rows())
        self.assertEqual(rows.get(("u_sender", "u_recip")), "accepted")
        self.assertEqual(rows.get(("u_recip", "u_sender")), "accepted")
        self.assertEqual(self._inbox(self.tokens["recip"]), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
