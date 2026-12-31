#!/usr/bin/env python3
"""
Phase 2 Moment Viewer backend tests:
  - POST /api/moments/edit (owner-only caption edit, edited_at, strict validation, no-store)
  - POST /api/moments/save (private bookmark toggle/explicit, authz parity with GET /api/moment/<id>)
  - GET /api/me/saved-moments (newest-saved-first, no-store, no private coords, no vanity counts,
    revocation filtering for blocked/private/secret/hidden/drop posts)
  - Cleanup on POST /api/moments/delete
"""

import json
import os
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone

os.environ.setdefault("KANDID_SKIP_STARTUP_NETWORK", "1")
os.environ.setdefault("DATABASE_URL", "")

import server  # noqa: E402


def _free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class TestMomentEditAndSave(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db = server.DB_FILE
        cls._orig_db_url = server.DATABASE_URL
        cls._tmpdir = tempfile.TemporaryDirectory()
        server.DB_FILE = os.path.join(cls._tmpdir.name, "test_phase2.db")
        server.DATABASE_URL = ""
        server.init_db()

        now = datetime.now(timezone.utc).isoformat()
        conn = server.get_db()
        cur = conn.cursor()
        for uid, name, handle, tok, role in [
            ("u_alice", "Alice", "alice", "tok_alice_phase2", "member"),
            ("u_bob", "Bob", "bob", "tok_bob_phase2", "member"),
            ("u_founder", "Founder", "founder", "tok_founder_phase2", "founder"),
        ]:
            cur.execute(
                "INSERT INTO users (id, name, handle, email, password_hash, salt, role) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (uid, name, handle, f"{handle}@example.com", "pw_hash_test", "salt_test", role),
            )
            cur.execute(
                "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
                (f"sess_{uid}", uid, tok, "2099-01-01T00:00:00"),
            )

        # Secret community where Bob is NOT a member
        cur.execute(
            "INSERT INTO communities (id, name, type, creator_id, visibility, status) VALUES (?, ?, 'Interest', ?, 'secret', 'active')",
            ("comm_secret", "SecretClub", "u_alice"),
        )
        cur.execute(
            "INSERT INTO community_members (community_id, user_id, status) VALUES (?, ?, 'active')",
            ("comm_secret", "u_alice"),
        )

        # Seed posts
        def add_post(pid, uid, handle, caption, is_private=0, drop_id="", primary_comm="", mod_status="active", coords="26.1,86.6"):
            cur.execute(
                """INSERT INTO posts (
                    id, user_id, author_name, author_handle, campus, main_img, pip_img,
                    caption, circle, is_private, drop_id, primary_community_id,
                    moderation_status, location_city, location_coords, created_at
                ) VALUES (?, ?, ?, ?, 'Supaul', 'https://cdn.example/m.jpg', 'https://cdn.example/p.jpg',
                          ?, 'campus', ?, ?, ?, ?, 'Supaul', ?, ?)""",
                (pid, uid, handle.title(), handle, caption, is_private, drop_id, primary_comm, mod_status, coords, now),
            )

        add_post("p_pub_1", "u_alice", "alice", "Original caption 1")
        add_post("p_pub_2", "u_alice", "alice", "Original caption 2")
        add_post("p_priv", "u_alice", "alice", "Private diary", is_private=1)
        add_post("p_drop", "u_alice", "alice", "Drop exclusive", drop_id="drop_1")
        add_post("p_secret", "u_alice", "alice", "Secret comm post", primary_comm="comm_secret")
        add_post("p_hidden", "u_alice", "alice", "Hidden post", mod_status="hidden")
        add_post("p_del", "u_alice", "alice", "To be deleted")
        add_post("p_revokable", "u_alice", "alice", "Will become private")

        # Add one reaction on p_pub_1 so batched reactions query is exercised
        cur.execute(
            "INSERT INTO reactions (id, post_id, user_id, emoji) VALUES ('r1', 'p_pub_1', 'u_bob', '🔥')"
        )
        conn.commit()
        conn.close()

        cls.port = _free_port()
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.httpd = server.KandidThreadingServer(("127.0.0.1", cls.port), server.KandidHandler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        server.DB_FILE = cls._orig_db
        server.DATABASE_URL = cls._orig_db_url
        cls._tmpdir.cleanup()

    def _req(self, method, path, body=None, token=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8")), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8")), dict(e.headers)

    def test_01_unauthenticated_rejected_with_no_store(self):
        for method, path, payload in [
            ("POST", "/api/moments/edit", {"postId": "p_pub_1", "caption": "x"}),
            ("POST", "/api/moments/save", {"postId": "p_pub_1", "saved": True}),
            ("GET", "/api/me/saved-moments", None),
        ]:
            status, body, headers = self._req(method, path, payload)
            self.assertEqual(status, 401, path)
            self.assertFalse(body.get("success"))
            self.assertIn("no-store", headers.get("Cache-Control", "").lower())

    def test_02_edit_moment_owner_only_and_validation(self):
        # Non-owner and founder cannot edit Alice's authentic caption
        for tok in ("tok_bob_phase2", "tok_founder_phase2"):
            status, _, _ = self._req("POST", "/api/moments/edit", {"postId": "p_pub_1", "caption": "Hacked"}, tok)
            self.assertEqual(status, 403)

        # Validation failures
        st_long, _, _ = self._req("POST", "/api/moments/edit", {"postId": "p_pub_1", "caption": "a" * 281}, "tok_alice_phase2")
        self.assertEqual(st_long, 400)
        st_ctrl, _, _ = self._req("POST", "/api/moments/edit", {"postId": "p_pub_1", "caption": "hi\x00there"}, "tok_alice_phase2")
        self.assertEqual(st_ctrl, 400)
        st_type, _, _ = self._req("POST", "/api/moments/edit", {"postId": "p_pub_1", "caption": 123}, "tok_alice_phase2")
        self.assertEqual(st_type, 400)
        st_missing, _, _ = self._req("POST", "/api/moments/edit", {"postId": "no_such", "caption": "ok"}, "tok_alice_phase2")
        self.assertEqual(st_missing, 404)
        st_hidden, _, _ = self._req("POST", "/api/moments/edit", {"postId": "p_hidden", "caption": "ok"}, "tok_alice_phase2")
        self.assertEqual(st_hidden, 404)

        # Valid owner edit persists and surfaces edited_at on GET /api/moment/<id> & /api/me/moments
        st_ok, data, headers = self._req("POST", "/api/moments/edit", {"postId": "p_pub_1", "caption": "  Updated evening  "}, "tok_alice_phase2")
        self.assertEqual(st_ok, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["moment"]["caption"], "Updated evening")
        self.assertTrue(data["moment"]["edited_at"])
        self.assertIn("no-store", headers.get("Cache-Control", "").lower())

        st_get, gdata, _ = self._req("GET", "/api/moment/p_pub_1", token="tok_bob_phase2")
        self.assertEqual(st_get, 200)
        self.assertEqual(gdata["moment"]["caption"], "Updated evening")
        self.assertEqual(gdata["moment"]["edited_at"], data["moment"]["edited_at"])

        st_me, medata, _ = self._req("GET", "/api/me/moments", token="tok_alice_phase2")
        self.assertEqual(st_me, 200)
        p1 = next(m for m in medata["moments"] if m["id"] == "p_pub_1")
        self.assertEqual(p1["edited_at"], data["moment"]["edited_at"])

        # Empty caption allowed
        st_empty, edata, _ = self._req("POST", "/api/moments/edit", {"postId": "p_pub_2", "caption": "   "}, "tok_alice_phase2")
        self.assertEqual(st_empty, 200)
        self.assertEqual(edata["moment"]["caption"], "")

    def test_03_save_unsave_authz_and_revocation(self):
        # Unauthorized targets all return identical 404
        for pid in ("p_priv", "p_drop", "p_secret", "p_hidden", "nonexistent_post"):
            st, body, _ = self._req("POST", "/api/moments/save", {"postId": pid, "saved": True}, "tok_bob_phase2")
            self.assertEqual(st, 404, pid)
            self.assertEqual(body.get("code"), "MOMENT_NOT_FOUND")

        # Bob saves p_pub_1 twice (idempotent), then saves p_pub_2 (toggle)
        st1, d1, h1 = self._req("POST", "/api/moments/save", {"postId": "p_pub_1", "saved": True}, "tok_bob_phase2")
        st2, d2, _ = self._req("POST", "/api/moments/save", {"postId": "p_pub_1", "saved": True}, "tok_bob_phase2")
        st3, d3, _ = self._req("POST", "/api/moments/save", {"postId": "p_pub_2"}, "tok_bob_phase2")
        self.assertEqual((st1, st2, st3), (200, 200, 200))
        self.assertTrue(d1["saved"] and d2["saved"] and d3["saved"])
        self.assertIn("no-store", h1.get("Cache-Control", "").lower())

        # GET /api/moment/p_pub_1 reflects is_saved only for Bob, not Alice
        _, bob_m, _ = self._req("GET", "/api/moment/p_pub_1", token="tok_bob_phase2")
        _, alice_m, _ = self._req("GET", "/api/moment/p_pub_1", token="tok_alice_phase2")
        self.assertTrue(bob_m["moment"]["is_saved"])
        self.assertFalse(alice_m["moment"]["is_saved"])

        # Saved list: newest saved first, private coords stripped, no save_count/vanity counts, reactions batched
        st_list, ldata, lh = self._req("GET", "/api/me/saved-moments", token="tok_bob_phase2")
        self.assertEqual(st_list, 200)
        self.assertIn("no-store", lh.get("Cache-Control", "").lower())
        self.assertEqual(ldata["saved_ids"], ["p_pub_2", "p_pub_1"])
        for m in ldata["moments"]:
            self.assertNotIn("location_coords", m)
            self.assertNotIn("save_count", m)
            self.assertNotIn("saves_count", m)
            self.assertTrue(m["is_saved"])
        p1_saved = next(m for m in ldata["moments"] if m["id"] == "p_pub_1")
        self.assertEqual(p1_saved["realmojis"], {"🔥": 1})

        # Revocation: Bob saves p_revokable, then Alice makes it private -> disappears from Saved, still unsavable
        self._req("POST", "/api/moments/save", {"postId": "p_revokable", "saved": True}, "tok_bob_phase2")
        conn = server.get_db()
        conn.execute("UPDATE posts SET is_private = 1 WHERE id = 'p_revokable'")
        conn.commit()
        conn.close()
        _, ldata2, _ = self._req("GET", "/api/me/saved-moments", token="tok_bob_phase2")
        self.assertNotIn("p_revokable", ldata2["saved_ids"])
        st_unsave_rev, dun, _ = self._req("POST", "/api/moments/save", {"postId": "p_revokable", "saved": False}, "tok_bob_phase2")
        self.assertEqual(st_unsave_rev, 200)
        self.assertFalse(dun["saved"])

        # Deleting a saved moment cleans up saved_moments rows
        self._req("POST", "/api/moments/save", {"postId": "p_del", "saved": True}, "tok_bob_phase2")
        st_del, _, _ = self._req("POST", "/api/moments/delete", {"postId": "p_del"}, "tok_alice_phase2")
        self.assertEqual(st_del, 200)
        conn = server.get_db()
        rem = conn.execute("SELECT COUNT(*) FROM saved_moments WHERE post_id = 'p_del'").fetchone()[0]
        conn.close()
        self.assertEqual(rem, 0)

        # Double unsave succeeds idempotently
        st_u1, u1, _ = self._req("POST", "/api/moments/save", {"postId": "p_pub_1", "saved": False}, "tok_bob_phase2")
        st_u2, u2, _ = self._req("POST", "/api/moments/save", {"postId": "p_pub_1", "saved": False}, "tok_bob_phase2")
        self.assertEqual((st_u1, st_u2), (200, 200))
        self.assertFalse(u1["saved"] or u2["saved"])

    def test_04_edit_drop_parity_and_unicode_controls(self):
        # M3: Drop post returns identical 404 MOMENT_NOT_FOUND on edit even for owner
        st_drop, b_drop, _ = self._req("POST", "/api/moments/edit", {"postId": "p_drop", "caption": "nope"}, "tok_alice_phase2")
        self.assertEqual(st_drop, 404)
        self.assertEqual(b_drop.get("code"), "MOMENT_NOT_FOUND")

        # L1: Legitimate multilingual text, combining marks, and ZWJ emoji pass
        for good in ["नमस्ते 🙏", "क्षत्रिय", "Cafe\u0301", "👩‍💻 coding", "👨‍👩‍👧 family"]:
            st, data, _ = self._req("POST", "/api/moments/edit", {"postId": "p_pub_1", "caption": good}, "tok_alice_phase2")
            self.assertEqual(st, 200, repr(good))
            self.assertEqual(data["moment"]["caption"], good)

        # L1: Bidi overrides/isolates/marks, C1 controls, and ASCII controls rejected
        for bad in ["hi\u202ebidi", "hi\u2066iso", "hi\u2069end", "hi\u061calm", "hi\u200elrm", "hi\u0085nel", "hi\x9bc1", "hi\x00nul", "hi\nnewline"]:
            st, body, _ = self._req("POST", "/api/moments/edit", {"postId": "p_pub_1", "caption": bad}, "tok_alice_phase2")
            self.assertEqual(st, 400, repr(bad))
            self.assertEqual(body.get("code"), "INVALID_CAPTION")

    def test_05_filter_before_limit_and_deterministic_pagination(self):
        # M2 + L2: 105 newer hidden saved moments must not hide older accessible save;
        # identical timestamps must paginate deterministically by post_id DESC.
        now = datetime.now(timezone.utc).isoformat()
        conn = server.get_db()
        cur = conn.cursor()
        same_ts = "2025-05-01T00:00:00+00:00"
        for pid in ("pg_tie_a", "pg_tie_b", "pg_tie_c"):
            cur.execute(
                "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, caption, created_at) "
                "VALUES (?, 'u_alice', 'Alice', 'alice', 'https://cdn.example/m.jpg', 'https://cdn.example/p.jpg', ?, ?)",
                (pid, pid, now),
            )
            cur.execute("INSERT INTO saved_moments (user_id, post_id, created_at) VALUES ('u_alice', ?, ?)", (pid, same_ts))
        for i in range(105):
            pid = f"p_hid_many_{i:03d}"
            cur.execute(
                "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, caption, moderation_status, created_at) "
                "VALUES (?, 'u_alice', 'Alice', 'alice', 'https://cdn.example/m.jpg', 'https://cdn.example/p.jpg', 'hid', 'hidden', ?)",
                (pid, now),
            )
            cur.execute(
                "INSERT INTO saved_moments (user_id, post_id, created_at) VALUES ('u_alice', ?, ?)",
                (pid, f"2026-12-30T00:{i // 60:02d}:{i % 60:02d}+00:00"),
            )
        conn.commit()
        conn.close()

        # Invalid cursor / limit rejected cleanly
        st_bad_cur, b_bad_cur, _ = self._req("GET", "/api/me/saved-moments?cursor=not_valid_base64!!!", token="tok_alice_phase2")
        self.assertEqual(st_bad_cur, 400)
        self.assertEqual(b_bad_cur.get("code"), "INVALID_CURSOR")
        st_bad_lim, b_bad_lim, _ = self._req("GET", "/api/me/saved-moments?limit=abc", token="tok_alice_phase2")
        self.assertEqual(st_bad_lim, 400)
        self.assertEqual(b_bad_lim.get("code"), "INVALID_LIMIT")

        # Page 1 (limit=2): skips all 105 hidden rows and returns tie_c, tie_b
        st1, p1, _ = self._req("GET", "/api/me/saved-moments?limit=2", token="tok_alice_phase2")
        self.assertEqual(st1, 200)
        self.assertEqual(p1["saved_ids"], ["pg_tie_c", "pg_tie_b"])
        self.assertTrue(p1["has_more"])
        self.assertTrue(p1["next_cursor"])

        # Page 2 returns tie_a and ends cleanly
        st2, p2, _ = self._req("GET", f"/api/me/saved-moments?limit=2&cursor={p1['next_cursor']}", token="tok_alice_phase2")
        self.assertEqual(st2, 200)
        self.assertEqual(p2["saved_ids"], ["pg_tie_a"])
        self.assertFalse(p2["has_more"])
        self.assertTrue(set(p1["saved_ids"]).isdisjoint(set(p2["saved_ids"])))

    def test_06_sqlite_no_orphan_on_save_vs_delete(self):
        # M1: Concurrent saves + delete on SQLite never leave orphan saved_moments rows
        from concurrent.futures import ThreadPoolExecutor
        now = datetime.now(timezone.utc).isoformat()
        conn = server.get_db()
        conn.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, caption, created_at) "
            "VALUES ('p_sq_race', 'u_alice', 'Alice', 'alice', 'https://cdn.example/m.jpg', 'https://cdn.example/p.jpg', 'race', ?)",
            (now,),
        )
        conn.commit()
        conn.close()
        with ThreadPoolExecutor(max_workers=5) as ex:
            fs = [ex.submit(self._req, "POST", "/api/moments/save", {"postId": "p_sq_race", "saved": True}, "tok_bob_phase2") for _ in range(4)]
            fd = ex.submit(self._req, "POST", "/api/moments/delete", {"postId": "p_sq_race"}, "tok_alice_phase2")
            statuses = [f.result()[0] for f in fs] + [fd.result()[0]]
        self.assertTrue(all(s in (200, 404) for s in statuses), statuses)
        conn = server.get_db()
        orphan_cnt = conn.execute("SELECT COUNT(*) FROM saved_moments WHERE post_id = 'p_sq_race'").fetchone()[0]
        conn.close()
        self.assertEqual(orphan_cnt, 0)


if __name__ == "__main__":
    unittest.main()
