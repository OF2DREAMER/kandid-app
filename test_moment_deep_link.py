#!/usr/bin/env python3
"""
Tests for ?moment=<id> deep linking and secure Open Graph link previews:
  - Backend GET /?moment=<id>:
      * Emits dynamic OG tags (escaped caption/handle/img, URL-encoded canonical/og:url)
        only for truly public, active, non-Drop, non-perspective moments.
      * Blocks private, moderated, Drop, perspective, private/secret community,
        and orphaned circle='community' moments (falls back to generic Kindid OG tags).
      * Rejects unsafe image schemes (javascript:, data:, //evil) and oversized/whitespace IDs.
  - Frontend checkIncomingMomentUrl() executed in Node VM:
      * Logged-in boot opens openMomentDetailModal(id) directly and strips only ?moment=
        while preserving ?invite= and __kandidNav history state.
      * Logged-out visit stashes pending ID in sessionStorage, shows sign-in toast,
        and post-login call consumes it once to open the target moment.
      * Rejects whitespace, control chars, and >200-char IDs.
      * logoutUser() clears kandid_pending_moment_id.
"""

import json
import os
import socket
import subprocess
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
from datetime import datetime, timezone

os.environ.setdefault("KANDID_SKIP_STARTUP_NETWORK", "1")
os.environ.setdefault("DATABASE_URL", "")

import server  # noqa: E402


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class TestMomentDeepLinkAndOG(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db = server.DB_FILE
        cls._orig_db_url = server.DATABASE_URL
        cls._tmpdir = tempfile.TemporaryDirectory()
        server.DB_FILE = os.path.join(cls._tmpdir.name, "test_deeplink.db")
        server.DATABASE_URL = ""
        server.init_db()

        now = datetime.now(timezone.utc).isoformat()
        conn = server.get_db()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO users (id, name, handle, email, password_hash, salt, role) "
            "VALUES ('u_alice', 'Alice', 'alice', 'alice@example.com', 'ph', '0011', 'member')"
        )
        cur.execute(
            "INSERT INTO users (id, name, handle, email, password_hash, salt, role, profile_visibility) "
            "VALUES ('u_priv_prof', 'PrivUser', 'privuser', 'priv@example.com', 'ph', '0011', 'member', 'private')"
        )
        cur.execute(
            "INSERT INTO communities (id, name, type, creator_id, visibility, status) "
            "VALUES ('comm_pub', 'PubComm', 'Interest', 'u_alice', 'public', 'active')"
        )
        cur.execute(
            "INSERT INTO communities (id, name, type, creator_id, visibility, status) "
            "VALUES ('comm_priv', 'PrivComm', 'Interest', 'u_alice', 'private', 'active')"
        )
        cur.execute(
            "INSERT INTO communities (id, name, type, creator_id, visibility, status) "
            "VALUES ('comm_secret', 'SecretComm', 'Interest', 'u_alice', 'secret', 'active')"
        )

        def add_post(pid, caption, main_img="https://res.cloudinary.com/demo/image/upload/v1/ok.jpg",
                     is_private=0, mod="active", drop_id="", pcomm="", ccomm="", circle="campus"):
            cur.execute(
                "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, caption, "
                "is_private, moderation_status, drop_id, primary_community_id, context_community_id, circle, created_at) "
                "VALUES (?, 'u_alice', 'Alice', 'alice', ?, 'https://cdn.example/p.jpg', ?, ?, ?, ?, ?, ?, ?, ?)",
                (pid, main_img, caption, is_private, mod, drop_id, pcomm, ccomm, circle, now),
            )

        add_post("p_public", "Public sunset <script>x</script>")
        add_post("p_pub_comm", "Public community moment", pcomm="comm_pub", circle="community")
        add_post("p_priv", "SECRET_PRIV_CAPTION", is_private=1)
        add_post("p_hidden", "SECRET_MOD_CAPTION", mod="hidden")
        add_post("p_drop", "SECRET_DROP_CAPTION", drop_id="drop_1")
        add_post("p_priv_comm", "SECRET_PRIV_COMM_CAPTION", pcomm="comm_priv", circle="community")
        add_post("p_secret_comm", "SECRET_COMM_CAPTION", pcomm="comm_secret", circle="community")
        add_post("p_mixed_comm", "SECRET_MIXED_COMM_CAPTION", pcomm="comm_pub", ccomm="comm_secret")
        add_post("p_orphan_comm", "SECRET_ORPHAN_COMM_CAPTION", circle="community")
        add_post("p_perspective", "SECRET_PERSP_CAPTION")
        cur.execute(
            "INSERT INTO moment_clusters (id, originator_moment_id, originator_user_id, visibility, status) "
            "VALUES ('cls1', 'p_public', 'u_alice', 'public', 'active')"
        )
        cur.execute(
            "INSERT INTO moment_cluster_members (id, cluster_id, moment_id, user_id, participation_type) "
            "VALUES ('mcm1', 'cls1', 'p_perspective', 'u_alice', 'perspective')"
        )
        add_post("p_bad_img", "Bad scheme img", main_img="javascript:alert(1)")
        add_post("p_proto_rel", "Protocol rel img", main_img="//evil.example/x.jpg")
        add_post("p_enc&id", "Encoded URL moment")
        cur.execute(
            "INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, caption, "
            "is_private, moderation_status, circle, created_at) "
            "VALUES ('p_priv_author', 'u_priv_prof', 'PrivUser', 'privuser', "
            "'https://res.cloudinary.com/demo/image/upload/v1/priv.jpg', 'https://cdn.example/p.jpg', "
            "'SECRET_PRIVATE_PROFILE_CAPTION', 0, 'active', 'campus', ?)",
            (now,),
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

    def _get_html(self, mid):
        q = urllib.parse.urlencode({"moment": mid})
        with urllib.request.urlopen(f"{self.base}/?{q}", timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")

    def test_01_public_og_tags_escaped_and_url_encoded(self):
        st, html = self._get_html("p_public")
        self.assertEqual(st, 200)
        self.assertIn("Moment by @alice on Kindid", html)
        self.assertIn("Public sunset &lt;script&gt;x&lt;/script&gt;", html)
        self.assertNotIn("<script>x</script>", html)
        self.assertIn("https://res.cloudinary.com/demo/image/upload/v1/ok.jpg", html)

        st_pub_c, html_pub_c = self._get_html("p_pub_comm")
        self.assertEqual(st_pub_c, 200)
        self.assertIn("Public community moment", html_pub_c)

        st_enc, html_enc = self._get_html("p_enc&id")
        self.assertEqual(st_enc, 200)
        self.assertIn("https://kindid.in/?moment=p_enc%26id", html_enc)

    def test_02_non_public_moments_never_leak_og_metadata(self):
        for pid, secret in [
            ("p_priv", "SECRET_PRIV_CAPTION"),
            ("p_hidden", "SECRET_MOD_CAPTION"),
            ("p_drop", "SECRET_DROP_CAPTION"),
            ("p_priv_comm", "SECRET_PRIV_COMM_CAPTION"),
            ("p_secret_comm", "SECRET_COMM_CAPTION"),
            ("p_mixed_comm", "SECRET_MIXED_COMM_CAPTION"),
            ("p_orphan_comm", "SECRET_ORPHAN_COMM_CAPTION"),
            ("p_perspective", "SECRET_PERSP_CAPTION"),
            ("p_priv_author", "SECRET_PRIVATE_PROFILE_CAPTION"),
        ]:
            st, html = self._get_html(pid)
            self.assertEqual(st, 200, pid)
            self.assertNotIn(secret, html, pid)
            self.assertNotIn("Moment by @alice on Kindid", html, pid)
            self.assertNotIn("Moment by @privuser on Kindid", html, pid)

    def test_03_unsafe_og_image_schemes_fall_back_to_default(self):
        for pid in ("p_bad_img", "p_proto_rel"):
            st, html = self._get_html(pid)
            self.assertEqual(st, 200, pid)
            self.assertIn('property="og:image" content="https://kindid.in/og-image.png"', html, pid)
            self.assertNotIn("javascript:alert", html, pid)
            self.assertNotIn("//evil.example", html, pid)

    def test_04_frontend_deep_link_vm_flows(self):
        script = r'''
const fs = require('fs');
const vm = require('vm');
const app = fs.readFileSync('app_core.js', 'utf8');
const fnSlice = app.slice(
  app.indexOf('function checkIncomingMomentUrl() {'),
  app.indexOf('window.checkIncomingMomentUrl = checkIncomingMomentUrl;') + 'window.checkIncomingMomentUrl = checkIncomingMomentUrl;'.length
);
const logoutSlice = app.slice(
  app.indexOf('function logoutUser() {'),
  app.indexOf('window.logoutUser = logoutUser;') + 'window.logoutUser = logoutUser;'.length
);

function makeEnv(search, authed) {
  const store = {};
  const opened = [];
  const toasts = [];
  const replaced = [];
  const ctx = vm.createContext({
    URLSearchParams,
    window: {
      location: { pathname: '/', search: search || '', hash: '' },
      history: {
        state: { __kandidNav: true, cursor: 1 },
        replaceState(st, title, url) {
          replaced.push({ st, url });
          const u = new URL(url, 'https://kindid.in');
          ctx.window.location.pathname = u.pathname;
          ctx.window.location.search = u.search;
          ctx.window.location.hash = u.hash;
        }
      }
    },
    document: { title: 'Kindid', getElementById: () => null },
    sessionStorage: {
      getItem: (k) => (k in store ? store[k] : null),
      setItem: (k, v) => { store[k] = String(v); },
      removeItem: (k) => { delete store[k]; }
    },
    localStorage: { removeItem() {} },
    setTimeout: () => {},
    state: authed ? { currentUser: { id: 'u1' }, token: 'tok1' } : { currentUser: null, token: null },
    _hasActiveAuthToken: () => Boolean(ctx.state.token),
    showToast: (m) => toasts.push(m),
    openMomentDetailModal: (id) => opened.push(id),
    clearChatCachesForUser: () => {},
    _resetFeedSessionState: () => {}
  });
  vm.runInContext(fnSlice + '\n' + logoutSlice, ctx);
  return { ctx, store, opened, toasts, replaced };
}

// 1. Logged-in user opens /?moment=post_123&invite=abc
const e1 = makeEnv('?moment=post_123&invite=abc', true);
const r1 = e1.ctx.checkIncomingMomentUrl();
if (!r1 || e1.opened.join(',') !== 'post_123') throw new Error('authed open failed');
if (e1.replaced[0].url !== '/?invite=abc' || !e1.replaced[0].st.__kandidNav) throw new Error('url/state preserve failed: ' + JSON.stringify(e1.replaced));
if (e1.store.kandid_pending_moment_id) throw new Error('pending should be empty after consume');

// 2. Logged-out visit stashes ID, toast shown, login consumes it once
const e2 = makeEnv('?moment=post_xyz', false);
const r2 = e2.ctx.checkIncomingMomentUrl();
if (r2 !== false || e2.opened.length !== 0 || e2.store.kandid_pending_moment_id !== 'post_xyz') throw new Error('stash failed');
if (!e2.toasts.includes('Sign in to view this moment')) throw new Error('missing sign-in toast');
e2.ctx.state.currentUser = { id: 'u2' };
e2.ctx.state.token = 'tok2';
const r2b = e2.ctx.checkIncomingMomentUrl();
const r2c = e2.ctx.checkIncomingMomentUrl();
if (r2b !== true || r2c !== false || e2.opened.join(',') !== 'post_xyz') throw new Error('one-shot consume failed');

// 3. Invalid IDs rejected
const e3 = makeEnv('?moment=' + encodeURIComponent('bad id'), true);
if (e3.ctx.checkIncomingMomentUrl() !== false || e3.opened.length !== 0) throw new Error('whitespace ID should reject');
const e4 = makeEnv('?moment=' + 'a'.repeat(201), true);
if (e4.ctx.checkIncomingMomentUrl() !== false || e4.opened.length !== 0) throw new Error('oversized ID should reject');

// 4. logoutUser clears pending moment ID
e2.store.kandid_pending_moment_id = 'post_stale';
e2.ctx.logoutUser();
if (e2.store.kandid_pending_moment_id) throw new Error('logout did not clear pending moment ID');

console.log('FRONTEND_DEEPLINK_VM_OK');
'''
        proc = subprocess.run(
            ["node", "-e", script],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("FRONTEND_DEEPLINK_VM_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
