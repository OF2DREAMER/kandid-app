#!/usr/bin/env python3
"""Tests for Active Sessions management and Capture Mic toggle."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import HTTPServer

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("JWT_SECRET", "test-active-sessions-mic-secret-0123456789abcdef")

import server  # noqa: E402


class ActiveSessionsBackendTests(unittest.TestCase):
    def setUp(self):
        self._orig_db = server.DB_FILE
        self._orig_pg = server.DATABASE_URL
        server.DATABASE_URL = ""
        self._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self._tmp.close()
        server.DB_FILE = self._tmp.name
        server.init_db()

        conn = sqlite3.connect(self._tmp.name)
        now = datetime.now()
        exp_future = (now + timedelta(days=7)).isoformat()
        exp_past = (now - timedelta(days=1)).isoformat()
        conn.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, is_onboarded, onboarding_status, account_status, created_at) "
            "VALUES ('u_a', 'a@test.local', 'alice', 'Alice', 'h', 's', 1, 'active', 'active', ?)",
            (now.isoformat(),),
        )
        conn.execute(
            "INSERT INTO users (id, email, handle, name, password_hash, salt, is_onboarded, onboarding_status, account_status, created_at) "
            "VALUES ('u_b', 'b@test.local', 'bob', 'Bob', 'h', 's', 1, 'active', 'active', ?)",
            (now.isoformat(),),
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, user_agent, ip_address, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("sess_a_cur", "u_a", "tok_a_cur", "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 Chrome/130.0", "203.0.113.42", exp_future, (now - timedelta(minutes=5)).isoformat()),
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, user_agent, ip_address, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("sess_a_mob", "u_a", "tok_a_mob", "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Mobile Safari/604.1", "198.51.100.7", exp_future, (now - timedelta(hours=2)).isoformat()),
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, user_agent, ip_address, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("sess_a_tab", "u_a", "tok_a_tab", "Mozilla/5.0 (Linux; Android 14) Chrome/130.0", "192.0.2.88", exp_future, (now - timedelta(hours=5)).isoformat()),
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, user_agent, ip_address, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("sess_a_exp", "u_a", "tok_a_exp", "Mozilla/5.0 (Windows NT 10.0) Firefox/130.0", "192.0.2.99", exp_past, (now - timedelta(days=2)).isoformat()),
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, user_agent, ip_address, expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("sess_b_cur", "u_b", "tok_b_cur", "Mozilla/5.0 (Windows NT 10.0) Edg/130.0", "10.0.0.9", exp_future, now.isoformat()),
        )
        conn.commit()
        conn.close()

        self._srv = HTTPServer(("127.0.0.1", 0), server.KandidHandler)
        self._port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self):
        self._srv.shutdown()
        self._srv.server_close()
        self._thread.join(timeout=2)
        server.DB_FILE = self._orig_db
        server.DATABASE_URL = self._orig_pg
        if os.path.exists(self._tmp.name):
            os.unlink(self._tmp.name)

    def _req(self, method, path, token=None, body=None):
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"http://127.0.0.1:{self._port}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_01_list_sessions_unauth_and_safe_fields(self):
        st, _ = self._req("GET", "/api/auth/sessions")
        self.assertEqual(st, 401)

        st, data = self._req("GET", "/api/auth/sessions", token="tok_a_cur")
        self.assertEqual(st, 200)
        self.assertTrue(data["success"])
        sessions = data["sessions"]
        # Expired and other users' sessions excluded
        ids = [s["id"] for s in sessions]
        self.assertEqual(ids, ["sess_a_cur", "sess_a_mob", "sess_a_tab"])
        for s in sessions:
            self.assertNotIn("token", s)
        self.assertTrue(sessions[0]["is_current"])
        self.assertEqual(sessions[0]["device_label"], "Chrome · macOS")
        self.assertEqual(sessions[0]["ip_masked"], "203.0.113.x")
        self.assertFalse(sessions[1]["is_current"])
        self.assertEqual(sessions[1]["device_label"], "Safari · iPhone")
        self.assertEqual(sessions[2]["device_label"], "Chrome · Android")

    def test_02_revoke_single_session_and_idor_blocked(self):
        # Alice cannot revoke Bob's session
        st, _ = self._req("POST", "/api/auth/revoke-session", token="tok_a_cur", body={"session_id": "sess_b_cur"})
        self.assertEqual(st, 404)

        # Alice can revoke her own mobile session
        st, data = self._req("POST", "/api/auth/revoke-session", token="tok_a_cur", body={"session_id": "sess_a_mob"})
        self.assertEqual(st, 200)
        self.assertTrue(data["success"])
        self.assertFalse(data["revoked_current"])

        st, list_data = self._req("GET", "/api/auth/sessions", token="tok_a_cur")
        self.assertEqual([s["id"] for s in list_data["sessions"]], ["sess_a_cur", "sess_a_tab"])
        # Bob's session still intact
        st_b, list_b = self._req("GET", "/api/auth/sessions", token="tok_b_cur")
        self.assertEqual(st_b, 200)
        self.assertEqual([s["id"] for s in list_b["sessions"]], ["sess_b_cur"])

    def test_03_revoke_other_sessions_preserves_current_and_other_users(self):
        st, data = self._req("POST", "/api/auth/revoke-other-sessions", token="tok_a_cur", body={})
        self.assertEqual(st, 200)
        self.assertTrue(data["success"])
        self.assertEqual(data["revoked_count"], 3)  # mob + tab + expired row

        st, list_a = self._req("GET", "/api/auth/sessions", token="tok_a_cur")
        self.assertEqual([s["id"] for s in list_a["sessions"]], ["sess_a_cur"])

        # Bob untouched
        st_b, list_b = self._req("GET", "/api/auth/sessions", token="tok_b_cur")
        self.assertEqual([s["id"] for s in list_b["sessions"]], ["sess_b_cur"])

    def test_04_backfills_current_session_only_and_labels_old_null_honestly(self):
        conn = sqlite3.connect(self._tmp.name)
        now = datetime.now()
        exp = (now + timedelta(days=7)).isoformat()
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, user_agent, ip_address, expires_at, created_at) VALUES (?, ?, ?, NULL, NULL, ?, ?)",
            ("sess_a_null_cur", "u_a", "tok_a_null_cur", exp, now.isoformat()),
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, user_agent, ip_address, expires_at, created_at) VALUES (?, ?, ?, NULL, NULL, ?, ?)",
            ("sess_a_null_old", "u_a", "tok_a_null_old", exp, (now - timedelta(hours=3)).isoformat()),
        )
        conn.commit()
        conn.close()

        req = urllib.request.Request(
            f"http://127.0.0.1:{self._port}/api/auth/sessions",
            headers={
                "Authorization": "Bearer tok_a_null_cur",
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 Version/18.0 Safari/605.1.15",
            },
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        by_id = {s["id"]: s for s in data["sessions"]}
        self.assertEqual(by_id["sess_a_null_cur"]["device_label"], "Safari · macOS")
        self.assertEqual(by_id["sess_a_null_cur"]["ip_masked"], "127.0.0.x")
        self.assertEqual(by_id["sess_a_null_old"]["device_label"], "Earlier session")
        self.assertEqual(by_id["sess_a_null_old"]["ip_masked"], "")


class CaptureMicAndMarkupTests(unittest.TestCase):
    def test_01_markup_present(self):
        with open(os.path.join(PROJECT_ROOT, "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn('id="settingsActiveSessionsBtn"', html)
        self.assertIn('id="activeSessionsModal"', html)
        self.assertIn('id="btnRevokeOtherSessions"', html)
        self.assertIn('id="cameraPreviewMicBtn"', html)
        self.assertIn('id="cameraMicSlashLine"', html)
        self.assertIn('onclick="toggleCaptureMic()"', html)

    def test_02_mic_muted_skips_getusermedia(self):
        node_script = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync('app_core.js', 'utf8');
const s = src.indexOf('function isCaptureMicEnabled() {');
const e = src.indexOf('window.toggleCaptureMic = toggleCaptureMic;', s);
const rStart = src.indexOf('function record3SecAmbientAudio() {');
const rEnd = src.indexOf('window.record3SecAmbientAudio =', rStart);
assert(s !== -1 && e !== -1 && rStart !== -1, 'markers missing');
const rBlock = rEnd !== -1 ? src.slice(rStart, rEnd) : src.slice(rStart, src.indexOf('\n// ', rStart + 10));

let store = {};
let gumCalls = 0;
const elements = {
  cameraPreviewMicBtn: { classList: { add(){}, remove(){} }, setAttribute(k, v){ this[k]=v; }, title: '' },
  cameraMicSlashLine: { style: {} },
  cameraDualStatusSub: { textContent: '' },
};
const ctx = {
  localStorage: { getItem: k => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); } },
  document: { getElementById: id => elements[id] || null },
  navigator: { mediaDevices: { getUserMedia: async () => { gumCalls++; return null; } } },
  window: {},
  Promise,
  setTimeout,
  clearTimeout,
  console,
  showToast: () => {},
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(src.slice(s, e + 'window.toggleCaptureMic = toggleCaptureMic;'.length), ctx);
vm.runInContext(rBlock, ctx);

(async () => {
  assert.strictEqual(ctx.isCaptureMicEnabled(), true);
  ctx.toggleCaptureMic();
  assert.strictEqual(ctx.isCaptureMicEnabled(), false);
  assert.strictEqual(elements.cameraMicSlashLine.style.display, 'block');
  assert.strictEqual(elements.cameraDualStatusSub.textContent, '🔇 Ambient audio muted');
  const mutedVal = await ctx.record3SecAmbientAudio();
  assert.strictEqual(mutedVal, '');
  assert.strictEqual(gumCalls, 0);

  ctx.toggleCaptureMic();
  assert.strictEqual(ctx.isCaptureMicEnabled(), true);
  assert.strictEqual(elements.cameraMicSlashLine.style.display, 'none');
  const onVal = await ctx.record3SecAmbientAudio();
  assert.strictEqual(onVal, '');
  assert.ok(gumCalls >= 1, 'expected getUserMedia to be called when mic is enabled');
  console.log('MIC_GUARD_OK');
})().catch(err => { console.error(err); process.exit(1); });
"""
        proc = subprocess.run(["node", "-e", node_script], cwd=PROJECT_ROOT, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertIn("MIC_GUARD_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
