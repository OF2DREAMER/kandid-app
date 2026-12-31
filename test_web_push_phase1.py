#!/usr/bin/env python3
"""
Web Push Notifications Phase 1 — Security, API, Cleanup, SW & Frontend Tests.

Uses mocked DNS resolution and mocked browser push APIs (never sends real pushes).
"""

import base64
import json
import os
import socket
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

os.environ.setdefault("KANDID_SKIP_STARTUP_NETWORK", "1")
os.environ.setdefault("DATABASE_URL", "")

import server  # noqa: E402


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _b64u(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


VALID_P256DH = _b64u(b"\x04" + bytes(range(64)))
VALID_AUTH = _b64u(b"0123456789abcdef")
VALID_PUB_VAPID = _b64u(b"\x04" + b"\x11" * 64)
VALID_PRIV_VAPID = "TOP_SECRET_VAPID_PRIVATE_KEY_DO_NOT_LEAK"


class TestWebPushPhase1(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db = server.DB_FILE
        cls._orig_db_url = server.DATABASE_URL
        cls._orig_resolve = server._resolve_push_host_ips
        cls._tmpdir = tempfile.TemporaryDirectory()
        server.DB_FILE = os.path.join(cls._tmpdir.name, "test_push_p1.db")
        server.DATABASE_URL = ""
        server._resolve_push_host_ips = lambda host: ["142.250.183.106"]
        server.init_db()

        cls.pw = "CorrectPass!1"
        cls.salt = "00112233445566778899aabbccddeeff"
        ph = server.hash_password(cls.pw, cls.salt)
        if isinstance(ph, tuple):
            cls.ph, cls.salt = ph
        else:
            cls.ph = ph

        conn = server.get_db()
        cur = conn.cursor()
        for uid, handle, role in [
            ("u_a", "alice", "member"),
            ("u_b", "bob", "member"),
            ("u_del", "deluser", "member"),
            ("u_adm", "adminpush", "founder"),
            ("u_rst", "resetuser", "member"),
            ("u_atgt", "admintgt", "member"),
            ("u_race", "raceuser", "member"),
        ]:
            cur.execute(
                "INSERT INTO users (id, name, handle, email, password_hash, salt, role) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (uid, handle.title(), handle, f"{handle}@example.com", cls.ph, cls.salt, role),
            )
        for sid, uid, tok in [
            ("sess_a1", "u_a", "tok_a1"),
            ("sess_a2", "u_a", "tok_a2"),
            ("sess_a3", "u_a", "tok_a3"),
            ("sess_b1", "u_b", "tok_b1"),
            ("sess_del", "u_del", "tok_del"),
            ("sess_rst1", "u_rst", "tok_rst1"),
            ("sess_at1", "u_atgt", "tok_at1"),
            ("sess_at2", "u_atgt", "tok_at2"),
            ("sess_race", "u_race", "tok_race"),
        ]:
            cur.execute(
                "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, '2099-01-01T00:00:00')",
                (sid, uid, tok),
            )
        cur.execute(
            "INSERT INTO admin_sessions (id, admin_id, admin_handle, token, sudo_expires_at, expires_at) "
            "VALUES ('asess_1', 'u_adm', 'adminpush', 'adm_test_token_123', '2099-01-01T00:00:00', '2099-01-01T00:00:00')"
        )
        cur.execute("UPDATE users SET admin_totp_enabled = 1 WHERE id = 'u_adm'")
        conn.commit()
        conn.close()

        class _TestServer(server.KandidThreadingServer):
            request_queue_size = 64

        cls.port = _free_port()
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.httpd = _TestServer(("127.0.0.1", cls.port), server.KandidHandler)
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        server._resolve_push_host_ips = cls._orig_resolve
        server.DB_FILE = cls._orig_db
        server.DATABASE_URL = cls._orig_db_url
        cls._tmpdir.cleanup()

    def setUp(self):
        self._env_backup = {k: os.environ.get(k) for k in ("PUSH_ENABLED", "VAPID_PUBLIC_KEY", "VAPID_PRIVATE_KEY", "VAPID_SUBJECT")}
        self._orig_rl = server.rate_limiter
        server.rate_limiter = server.RateLimiter()
        server._resolve_push_host_ips = lambda host: ["142.250.183.106"]

    def tearDown(self):
        server.rate_limiter = self._orig_rl
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _enable_push(self):
        os.environ["PUSH_ENABLED"] = "1"
        os.environ["VAPID_PUBLIC_KEY"] = VALID_PUB_VAPID
        os.environ["VAPID_PRIVATE_KEY"] = VALID_PRIV_VAPID
        os.environ["VAPID_SUBJECT"] = "mailto:support@kindid.in"

    def _req(self, method, path, body=None, token=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        r = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8")), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8")), dict(e.headers)

    def test_01_unauthenticated_rejected_with_no_store(self):
        for method, path, body in [
            ("GET", "/api/push/vapid-public-key", None),
            ("GET", "/api/push/preferences", None),
            ("POST", "/api/push/preferences", {"dm_enabled": True}),
            ("POST", "/api/push/subscribe", {"endpoint": "https://fcm.googleapis.com/fcm/send/abc", "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}),
            ("POST", "/api/push/unsubscribe", {"endpoint": "https://fcm.googleapis.com/fcm/send/abc"}),
        ]:
            st, body_out, headers = self._req(method, path, body)
            self.assertEqual(st, 401, path)
            self.assertFalse(body_out.get("success"))
            self.assertIn("no-store", headers.get("Cache-Control", "").lower())

    def test_02_disabled_by_default_and_missing_vapid(self):
        for k in ("PUSH_ENABLED", "VAPID_PUBLIC_KEY", "VAPID_PRIVATE_KEY", "VAPID_SUBJECT"):
            os.environ.pop(k, None)
        st, d, h = self._req("GET", "/api/push/vapid-public-key", token="tok_a1")
        self.assertEqual(st, 200)
        self.assertFalse(d["enabled"])
        self.assertFalse(d["configured"])
        self.assertEqual(d["publicKey"], "")
        self.assertIn("no-store", h.get("Cache-Control", "").lower())

        st_sub, d_sub, _ = self._req(
            "POST", "/api/push/subscribe",
            {"endpoint": "https://fcm.googleapis.com/fcm/send/disabled1", "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}},
            token="tok_a1",
        )
        self.assertEqual(st_sub, 503)
        self.assertEqual(d_sub.get("code"), "PUSH_DISABLED")

        # PUSH_ENABLED=1 with missing private key or invalid subject stays safely disabled
        os.environ["PUSH_ENABLED"] = "1"
        os.environ["VAPID_PUBLIC_KEY"] = VALID_PUB_VAPID
        os.environ["VAPID_SUBJECT"] = "invalid-subject"
        st2, d2, _ = self._req("GET", "/api/push/vapid-public-key", token="tok_a1")
        self.assertEqual(st2, 200)
        self.assertFalse(d2["enabled"])
        self.assertFalse(d2["configured"])
        self.assertEqual(d2["publicKey"], "")

        # When fully configured, returns public key only and NEVER leaks private key or subject
        self._enable_push()
        st3, d3, _ = self._req("GET", "/api/push/vapid-public-key", token="tok_a1")
        self.assertEqual(st3, 200)
        self.assertTrue(d3["enabled"])
        self.assertTrue(d3["configured"])
        self.assertEqual(d3["publicKey"], VALID_PUB_VAPID)
        raw = json.dumps(d3)
        self.assertNotIn(VALID_PRIV_VAPID, raw)
        self.assertNotIn("support@kindid.in", raw)

    def test_03_ssrf_and_key_validation(self):
        self._enable_push()
        bad_endpoints = [
            "http://fcm.googleapis.com/fcm/send/http1",
            "https://127.0.0.1/fcm/send/loop",
            "https://localhost/fcm/send/local",
            "https://169.254.169.254/latest/meta-data",
            "https://evil.example/push/abc",
            "https://user:pass@fcm.googleapis.com/fcm/send/cred",
            "https://fcm.googleapis.com:8443/fcm/send/port",
            "https://fcm.googleapis.com:abc/fcm/send/badport",
            "https://fcm.googleapis.com:/fcm/send/emptyport",
            "https://fcm.googleapis.com./fcm/send/trailingdot",
            "https://..fcm.googleapis.com/fcm/send/doubledot",
            " https://fcm.googleapis.com/fcm/send/leadingws",
            "https://fcm.googleapis.com/fcm/send/trailingws ",
            "https://updates-autopush.stage.mozaws.net/wpush/v2/staging1",
            "https://fcm.googleapis.com/bad\nline",
            "short",
        ]
        for ep in bad_endpoints:
            st, b, _ = self._req(
                "POST", "/api/push/subscribe",
                {"endpoint": ep, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}},
                token="tok_a1",
            )
            self.assertEqual(st, 400, ep)
            self.assertEqual(b.get("code"), "INVALID_ENDPOINT", ep)

        # Reset rate limiter before DNS SSRF probes
        server.rate_limiter = server.RateLimiter()
        # DNS resolving to private/loopback/CGNAT/site-local/NAT64/IPv4-mapped IPv6 must fail closed
        for bad_ip_list in [
            ["127.0.0.1"],
            ["10.0.0.5"],
            ["100.64.0.1"],
            ["192.168.1.1"],
            ["169.254.169.254"],
            ["::1"],
            ["::ffff:127.0.0.1"],
            ["::ffff:100.64.0.1"],
            ["fec0::1"],
            ["64:ff9b::127.0.0.1"],
            [],
        ]:
            server._resolve_push_host_ips = lambda host, ips=bad_ip_list: ips
            st, b, _ = self._req(
                "POST", "/api/push/subscribe",
                {"endpoint": "https://fcm.googleapis.com/fcm/send/dnsbad", "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}},
                token="tok_a1",
            )
            self.assertEqual(st, 400, bad_ip_list)
            self.assertEqual(b.get("code"), "INVALID_ENDPOINT", bad_ip_list)

        # DNS exception fails closed
        def _boom(host):
            raise OSError("dns failure")
        server._resolve_push_host_ips = _boom
        st_dns, _, _ = self._req(
            "POST", "/api/push/subscribe",
            {"endpoint": "https://fcm.googleapis.com/fcm/send/dnsfail", "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}},
            token="tok_a1",
        )
        self.assertEqual(st_dns, 400)
        server._resolve_push_host_ips = lambda host: ["142.250.183.106"]

        # Canonical URL check: uppercase host lowercased
        canon_ep = server._validate_push_endpoint("HTTPS://FCM.GOOGLEAPIS.COM:443/fcm/send/canon1")
        self.assertEqual(canon_ep, "https://fcm.googleapis.com/fcm/send/canon1")

        # Bad keys rejected (reset rate limiter after SSRF probes above)
        server.rate_limiter = server.RateLimiter()
        # Craft auth with non-zero trailing pad bits (16 bytes -> 22 chars; last char low 4 bits must be 0)
        non_canon_auth = VALID_AUTH[:-1] + ("B" if VALID_AUTH[-1] != "B" else "D")
        for p256, auth in [
            ("short", VALID_AUTH),
            (_b64u(b"\x02" + b"\x11" * 64), VALID_AUTH),  # wrong EC prefix
            (VALID_P256DH, _b64u(b"short")),
            (VALID_P256DH, "not!valid!b64"),
            (VALID_P256DH, "AAAA="),
            (VALID_P256DH, VALID_AUTH + "\n"),
            (VALID_P256DH, non_canon_auth),
        ]:
            st_k, bk, _ = self._req(
                "POST", "/api/push/subscribe",
                {"endpoint": "https://fcm.googleapis.com/fcm/send/badkey", "keys": {"p256dh": p256, "auth": auth}},
                token="tok_a1",
            )
            self.assertEqual(st_k, 400, (p256, auth))
            self.assertEqual(bk.get("code"), "INVALID_KEYS")
        # Direct decoder checks for bogus padding and len % 4 == 1
        self.assertIsNone(server._decode_push_b64url("AAAA="))
        self.assertIsNone(server._decode_push_b64url("AAAAA"))
        self.assertIsNone(server._decode_push_b64url(VALID_AUTH + "\n"))
        self.assertIsNone(server._decode_push_b64url(non_canon_auth))

    def test_04_ownership_transfer_cap_and_cross_account_privacy(self):
        self._enable_push()
        ep_shared = "https://fcm.googleapis.com/fcm/send/shared_device_1"
        st1, d1, _ = self._req("POST", "/api/push/subscribe", {"endpoint": ep_shared, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_a1")
        self.assertEqual(st1, 201)
        self.assertNotIn(ep_shared, json.dumps(d1))
        self.assertNotIn(VALID_P256DH, json.dumps(d1))
        self.assertNotIn(VALID_AUTH, json.dumps(d1))

        # User B cannot unsubscribe User A's endpoint
        st_x, dx, _ = self._req("POST", "/api/push/unsubscribe", {"endpoint": ep_shared}, token="tok_b1")
        self.assertEqual(st_x, 200)
        self.assertFalse(dx["removed"])

        # Shared device switches to User B -> ownership transfers atomically from A to B
        st_t, _, _ = self._req("POST", "/api/push/subscribe", {"endpoint": ep_shared, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_b1")
        self.assertEqual(st_t, 201)
        _, pa, _ = self._req("GET", "/api/push/preferences", token="tok_a1")
        _, pb, _ = self._req("GET", "/api/push/preferences", token="tok_b1")
        self.assertEqual(pa["activeSubscriptionCount"], 0)
        self.assertEqual(pb["activeSubscriptionCount"], 1)
        self.assertNotIn(ep_shared, json.dumps(pb))

        # Fill Alice to cap 10; updating existing active endpoint still succeeds; 11th rejected with 429
        eps = [f"https://fcm.googleapis.com/fcm/send/cap_{i}" for i in range(11)]
        for i in range(10):
            st_i, _, _ = self._req("POST", "/api/push/subscribe", {"endpoint": eps[i], "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_a1")
            self.assertEqual(st_i, 201, i)
        st_upd, _, _ = self._req("POST", "/api/push/subscribe", {"endpoint": eps[0], "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_a1")
        self.assertEqual(st_upd, 201)
        st_11, b_11, _ = self._req("POST", "/api/push/subscribe", {"endpoint": eps[10], "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_a1")
        self.assertEqual(st_11, 429)
        self.assertEqual(b_11.get("code"), "SUBSCRIPTION_LIMIT_REACHED")

    def test_05_preferences_defaults_and_validation(self):
        st, d, h = self._req("GET", "/api/push/preferences", token="tok_b1")
        self.assertEqual(st, 200)
        self.assertIn("no-store", h.get("Cache-Control", "").lower())
        self.assertFalse(d["preferences"]["dm_enabled"])
        self.assertFalse(d["preferences"]["reaction_enabled"])
        self.assertFalse(d["preferences"]["daily_reminder_enabled"])
        self.assertEqual(d["preferences"]["timezone"], "UTC")

        st_ok, d_ok, _ = self._req(
            "POST", "/api/push/preferences",
            {"dm_enabled": True, "reminder_hour_local": 19, "timezone": "Asia/Kolkata", "quiet_start_hour": 23, "quiet_end_hour": 7},
            token="tok_b1",
        )
        self.assertEqual(st_ok, 200)
        self.assertTrue(d_ok["preferences"]["dm_enabled"])
        self.assertFalse(d_ok["preferences"]["reaction_enabled"])
        self.assertEqual(d_ok["preferences"]["timezone"], "Asia/Kolkata")
        self.assertEqual(d_ok["preferences"]["reminder_hour_local"], 19)

        for bad in [
            {"dm_enabled": "true"},
            {"reminder_hour_local": 24},
            {"reminder_hour_local": -1},
            {"reminder_hour_local": True},
            {"timezone": "Fake/Nowhere"},
        ]:
            st_b, _, _ = self._req("POST", "/api/push/preferences", bad, token="tok_b1")
            self.assertEqual(st_b, 400, bad)

    def test_06_logout_session_revoke_and_account_delete_cleanup(self):
        self._enable_push()
        ep_a2 = "https://fcm.googleapis.com/fcm/send/alice_s2"
        ep_a3 = "https://fcm.googleapis.com/fcm/send/alice_s3"
        ep_del = "https://fcm.googleapis.com/fcm/send/del_sub"
        # Clean Alice's cap_0..9 first
        self._req("POST", "/api/push/unsubscribe", {"all": True}, token="tok_a1")
        self.assertEqual(self._req("POST", "/api/push/subscribe", {"endpoint": ep_a2, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_a2")[0], 201)
        self.assertEqual(self._req("POST", "/api/push/subscribe", {"endpoint": ep_a3, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_a3")[0], 201)

        # Logout sess_a2 deactivates only ep_a2
        self.assertEqual(self._req("POST", "/api/auth/logout", token="tok_a2")[0], 200)
        conn = server.get_db()
        s2_active = conn.execute("SELECT is_active FROM push_subscriptions WHERE endpoint = ?", (ep_a2,)).fetchone()[0]
        s3_active = conn.execute("SELECT is_active FROM push_subscriptions WHERE endpoint = ?", (ep_a3,)).fetchone()[0]
        conn.close()
        self.assertEqual((s2_active, s3_active), (0, 1))

        # Revoke other sessions from sess_a1 deactivates ep_a3
        self.assertEqual(self._req("POST", "/api/auth/revoke-other-sessions", token="tok_a1")[0], 200)
        conn = server.get_db()
        s3_after = conn.execute("SELECT is_active FROM push_subscriptions WHERE endpoint = ?", (ep_a3,)).fetchone()[0]
        conn.close()
        self.assertEqual(s3_after, 0)

        # Account delete purges push_subscriptions, notification_preferences, push_delivery_outbox
        self.assertEqual(self._req("POST", "/api/push/subscribe", {"endpoint": ep_del, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_del")[0], 201)
        self.assertEqual(self._req("POST", "/api/push/preferences", {"dm_enabled": True}, token="tok_del")[0], 200)
        conn = server.get_db()
        conn.execute(
            "INSERT INTO push_delivery_outbox (id, user_id, category, dedupe_key, payload_json) VALUES ('ob1', 'u_del', 'dm', 'dm:1:u_del', '{}')"
        )
        conn.commit()
        conn.close()

        st_d, _, _ = self._req("POST", "/api/user/delete-account", {"password": self.pw, "confirmation": "DELETE"}, token="tok_del")
        self.assertEqual(st_d, 200)
        conn = server.get_db()
        for tbl in ("push_subscriptions", "notification_preferences", "push_delivery_outbox"):
            cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl} WHERE user_id = 'u_del'").fetchone()[0]
            self.assertEqual(cnt, 0, tbl)
        conn.close()

    def test_07_service_worker_and_frontend_vm_tests(self):
        script = r'''
const fs = require('fs');
const vm = require('vm');
const swCode = fs.readFileSync('sw.js', 'utf8');
const appCode = fs.readFileSync('app_core.js', 'utf8');

// 1. Service worker push + notificationclick + URL validation
const listeners = {};
const shown = [];
const opened = [];
const focused = [];
const swCtx = vm.createContext({
  URL,
  self: {
    location: { origin: 'https://kindid.in' },
    skipWaiting() {},
    addEventListener: (ev, fn) => { listeners[ev] = fn; },
    registration: { showNotification: (title, opts) => { shown.push({ title, opts }); return Promise.resolve(); } },
    clients: {
      matchAll: () => Promise.resolve([]),
      openWindow: (url) => { opened.push(url); return Promise.resolve(); }
    }
  }
});
vm.runInContext(swCode, swCtx);
if (swCtx._safeNotificationUrl('https://evil.com/x') !== '/') throw new Error('external url allowed');
if (swCtx._safeNotificationUrl('//evil.com/x') !== '/') throw new Error('proto-rel url allowed');
if (swCtx._safeNotificationUrl('javascript:alert(1)') !== '/') throw new Error('js scheme allowed');
if (swCtx._safeNotificationUrl('/\\evil.com') !== '/') throw new Error('backslash url allowed');
if (swCtx._safeNotificationUrl('/?moment=post_123') !== '/?moment=post_123') throw new Error('valid relative blocked');

(async () => {
  let waitP = null;
  listeners.push({
    data: { json: () => ({ title: 'Hi', body: 'New message', url: 'https://evil.com/phish', tag: 'dm' }) },
    waitUntil: (p) => { waitP = p; }
  });
  await waitP;
  if (shown[0].opts.data.url !== '/') throw new Error('push did not sanitize url');

  let clickP = null;
  listeners.notificationclick({
    notification: { close() {}, data: { url: '/?moment=post_abc' } },
    waitUntil: (p) => { clickP = p; }
  });
  await clickP;
  if (opened[0] !== '/?moment=post_abc') throw new Error('notificationclick wrong url: ' + opened[0]);

  // 2. Frontend: never calls requestPermission on load; handles denied/ios/unsupported; SW register present
  if (!appCode.includes("navigator.serviceWorker.register('/sw.js'")) throw new Error('missing SW register');
  if (appCode.includes('registration.unregister()')) throw new Error('legacy SW unregister still present');

  const pushSlice = appCode.slice(
    appCode.indexOf('function _isIosNonStandalonePush() {'),
    appCode.indexOf('window.cleanupCurrentDevicePushOnLogout = cleanupCurrentDevicePushOnLogout;') + 'window.cleanupCurrentDevicePushOnLogout = cleanupCurrentDevicePushOnLogout;'.length
  );
  const els = {};
  for (const id of ['settingsPushStatusBadge', 'settingsPushHint', 'settingsPushEnableBtn', 'settingsPushDmToggle', 'settingsPushReactionToggle', 'settingsPushDailyToggle']) {
    els[id] = { textContent: '', className: '', disabled: false, checked: false };
  }
  let permCalls = 0;
  const notifMock = { permission: 'denied', requestPermission: () => { permCalls++; return Promise.resolve('denied'); } };
  const feCtx = vm.createContext({
    window: { PushManager: function(){}, Notification: notifMock, navigator: { standalone: false }, matchMedia: () => ({ matches: false }) },
    navigator: { userAgent: 'Mozilla/5.0 Chrome/120', maxTouchPoints: 0, serviceWorker: { getRegistration: () => Promise.resolve(null), register: () => Promise.resolve({ pushManager: { getSubscription: () => Promise.resolve(null) } }) } },
    Notification: notifMock,
    state: { token: 't1', _feedSessionEpoch: 1 },
    _getFeedSessionEpoch: () => 1,
    _getActiveAuthTokenValue: () => 't1',
    document: { getElementById: (id) => els[id] || null },
    showToast: () => {},
    atob: (s) => Buffer.from(s, 'base64').toString('binary'),
    apiRequest: (url, opts) => {
      if (url === '/api/push/preferences' && !opts) return Promise.resolve({ success: true, enabled: true, preferences: { dm_enabled: true, reaction_enabled: false, daily_reminder_enabled: false, timezone: 'UTC' } });
      return Promise.resolve({ success: false, error: 'fail' });
    }
  });
  vm.runInContext(pushSlice, feCtx);
  await feCtx.loadPushSettingsUI();
  if (permCalls !== 0) throw new Error('permission requested automatically on load!');
  if (els.settingsPushStatusBadge.textContent !== 'BLOCKED') throw new Error('expected BLOCKED badge');
  if (!els.settingsPushDmToggle.checked) throw new Error('pref did not load');

  // Toggle failure reverts checkbox
  els.settingsPushReactionToggle.checked = true;
  await feCtx.togglePushPreference('reaction_enabled', true);
  if (els.settingsPushReactionToggle.checked !== false) throw new Error('toggle did not revert on error');

  console.log('SW_AND_FRONTEND_PUSH_VM_OK');
})().catch((e) => { console.error(e); process.exit(1); });
'''
        proc = subprocess.run(
            ["node", "-e", script],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("SW_AND_FRONTEND_PUSH_VM_OK", proc.stdout)

    def test_08_admin_token_rejected_and_transfer_id_rotation(self):
        self._enable_push()
        for method, path, body in [
            ("GET", "/api/push/vapid-public-key", None),
            ("GET", "/api/push/preferences", None),
            ("POST", "/api/push/preferences", {"dm_enabled": True}),
            ("POST", "/api/push/subscribe", {"endpoint": "https://fcm.googleapis.com/fcm/send/adm1", "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}),
            ("POST", "/api/push/unsubscribe", {"endpoint": "https://fcm.googleapis.com/fcm/send/adm1"}),
        ]:
            st, b, h = self._req(method, path, body, token="adm_test_token_123")
            self.assertEqual(st, 401, path)
            self.assertFalse(b.get("success"))
            self.assertIn("no-store", h.get("Cache-Control", "").lower())

        # Cross-account transfer rotates id and created_at; same-user refresh preserves id
        ep_rot = "https://fcm.googleapis.com/fcm/send/rotate_owner_1"
        st1, d1, _ = self._req("POST", "/api/push/subscribe", {"endpoint": ep_rot, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_a1")
        self.assertEqual(st1, 201)
        id_a1 = d1["id"]

        st2, d2, _ = self._req("POST", "/api/push/subscribe", {"endpoint": ep_rot, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_a1")
        self.assertEqual(st2, 201)
        self.assertEqual(d2["id"], id_a1)

        conn = server.get_db()
        created_a = conn.execute("SELECT created_at FROM push_subscriptions WHERE endpoint = ?", (ep_rot,)).fetchone()[0]
        conn.close()

        st3, d3, _ = self._req("POST", "/api/push/subscribe", {"endpoint": ep_rot, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_b1")
        self.assertEqual(st3, 201)
        self.assertNotEqual(d3["id"], id_a1)

        conn = server.get_db()
        row_b = conn.execute("SELECT id, user_id, created_at FROM push_subscriptions WHERE endpoint = ?", (ep_rot,)).fetchone()
        conn.close()
        self.assertEqual(row_b[0], d3["id"])
        self.assertEqual(row_b[1], "u_b")
        self.assertNotEqual(row_b[2], created_a)

    def test_09_password_reset_admin_revoke_and_suspend_cleanup(self):
        self._enable_push()
        # 1. Password reset deactivates existing push subs
        ep_rst = "https://fcm.googleapis.com/fcm/send/rst_sub_1"
        self.assertEqual(
            self._req("POST", "/api/push/subscribe", {"endpoint": ep_rst, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_rst1")[0],
            201,
        )
        raw_rtok = "rtok_push_test_12345"
        conn = server.get_db()
        conn.execute(
            "INSERT INTO password_resets (id, email, token, expires_at) VALUES (?, ?, ?, ?)",
            ("pr_push_1", "resetuser@example.com", server.hash_reset_token(raw_rtok), "2099-01-01T00:00:00"),
        )
        conn.commit()
        conn.close()
        st_rst, b_rst, _ = self._req(
            "POST", "/api/auth/reset-password",
            {"reset_token": raw_rtok, "new_password": "NewStrongPassword!9"},
        )
        self.assertEqual(st_rst, 200, b_rst)
        conn = server.get_db()
        row_rst = conn.execute("SELECT is_active, session_id FROM push_subscriptions WHERE endpoint = ?", (ep_rst,)).fetchone()
        conn.close()
        self.assertEqual((row_rst[0], row_rst[1]), (0, None))

        # 2. Admin revoke-sessions deactivates push subs
        ep_at1 = "https://fcm.googleapis.com/fcm/send/adm_tgt_1"
        self.assertEqual(
            self._req("POST", "/api/push/subscribe", {"endpoint": ep_at1, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_at1")[0],
            201,
        )
        st_rev, b_rev, _ = self._req(
            "POST", "/api/admin/users/u_atgt/revoke-sessions",
            {},
            token="adm_test_token_123",
        )
        self.assertEqual(st_rev, 200, b_rev)
        conn = server.get_db()
        row_at1 = conn.execute("SELECT is_active, session_id FROM push_subscriptions WHERE endpoint = ?", (ep_at1,)).fetchone()
        conn.close()
        self.assertEqual((row_at1[0], row_at1[1]), (0, None))

        # 3. Admin suspend deactivates push subs (create fresh session since revoke-sessions deleted all)
        conn = server.get_db()
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, expires_at) VALUES ('sess_at3', 'u_atgt', 'tok_at3', '2099-01-01T00:00:00')"
        )
        conn.commit()
        conn.close()
        ep_at2 = "https://fcm.googleapis.com/fcm/send/adm_tgt_2"
        self.assertEqual(
            self._req("POST", "/api/push/subscribe", {"endpoint": ep_at2, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_at3")[0],
            201,
        )
        st_sus, b_sus, _ = self._req(
            "POST", "/api/admin/users/u_atgt/status",
            {"status": "suspended", "reason": "test"},
            token="adm_test_token_123",
        )
        self.assertEqual(st_sus, 200, b_sus)
        conn = server.get_db()
        row_at2 = conn.execute("SELECT is_active, session_id FROM push_subscriptions WHERE endpoint = ?", (ep_at2,)).fetchone()
        conn.close()
        self.assertEqual((row_at2[0], row_at2[1]), (0, None))

    def test_10_sqlite_concurrent_cap_10_race(self):
        self._enable_push()
        statuses = []
        lock = threading.Lock()
        barrier = threading.Barrier(12)

        def _worker(i):
            ep = f"https://fcm.googleapis.com/fcm/send/race_cap_{i}"
            barrier.wait()
            st, _, _ = self._req(
                "POST", "/api/push/subscribe",
                {"endpoint": ep, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}},
                token="tok_race",
            )
            with lock:
                statuses.append(st)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(len(statuses), 12)
        self.assertNotIn(500, statuses, statuses)
        self.assertEqual(statuses.count(201), 10, statuses)
        self.assertEqual(statuses.count(429), 2, statuses)
        conn = server.get_db()
        active_cnt = conn.execute("SELECT COUNT(*) FROM push_subscriptions WHERE user_id = 'u_race' AND is_active = 1").fetchone()[0]
        conn.close()
        self.assertEqual(active_cnt, 10)

    def test_11_frontend_round2_lifecycle_and_settings_integration(self):
        script = r'''
const fs = require('fs');
const vm = require('vm');
const appCode = fs.readFileSync('app_core.js', 'utf8');
const htmlCode = fs.readFileSync('index.html', 'utf8');

// Verify Settings logout row invokes handleSettingsLogout()
if (!htmlCode.includes('onclick="handleSettingsLogout()"')) {
  throw new Error('Settings Log Out row does not invoke handleSettingsLogout()');
}

const settingsStart = appCode.indexOf('async function loadSettingsScreen() {');
const pushEndMarker = 'window.cleanupCurrentDevicePushOnLogout = cleanupCurrentDevicePushOnLogout;';
const pushEnd = appCode.indexOf(pushEndMarker) + pushEndMarker.length;
const slice = appCode.slice(settingsStart, pushEnd);

function makeEls() {
  const els = {};
  for (const id of [
    'settingsProfilePrivacyLabel', 'settingsUsername', 'settingsEmail', 'settingsEmailVerified',
    'settingsPushStatusBadge', 'settingsPushHint', 'settingsPushEnableBtn',
    'settingsPushDmToggle', 'settingsPushReactionToggle', 'settingsPushDailyToggle'
  ]) {
    els[id] = { textContent: '', className: '', disabled: false, checked: false };
  }
  // Explicitly omit settingsChatRetentionSubtext (null) to prove loadPushSettingsUI still runs!
  return els;
}

(async () => {
  // A. loadSettingsScreen() invokes loadPushSettingsUI() even without settingsChatRetentionSubtext
  {
    const els = makeEls();
    const apiCalls = [];
    const notif = { permission: 'default', requestPermission: async () => 'granted' };
    const ctx = vm.createContext({
      window: { PushManager: function(){}, Notification: notif, navigator: { standalone: false }, matchMedia: () => ({ matches: false }) },
      navigator: { userAgent: 'Chrome/120', maxTouchPoints: 0, serviceWorker: { getRegistration: async () => null, register: async () => ({ pushManager: { getSubscription: async () => null } }) } },
      Notification: notif,
      state: { token: 't1', currentUser: { handle: 'alice', email: 'a@b.c', email_verified: true, profile_visibility: 'public' }, _feedSessionEpoch: 1 },
      _getFeedSessionEpoch: () => 1,
      _getActiveAuthTokenValue: () => 't1',
      document: { getElementById: (id) => els[id] || null },
      showToast: () => {},
      updateSettingSwitchUI: () => {},
      getSettingValue: () => true,
      atob: (s) => Buffer.from(s, 'base64').toString('binary'),
      apiRequest: async (url) => {
        apiCalls.push(url);
        if (url === '/api/settings') return { success: true, user: { handle: 'alice', email: 'a@b.c', email_verified: true } };
        if (url === '/api/push/preferences') return { success: true, enabled: true, preferences: { dm_enabled: true, reaction_enabled: false, daily_reminder_enabled: true, timezone: 'UTC' } };
        return { success: true };
      },
      logoutUser: () => {},
      Intl
    });
    vm.runInContext(slice, ctx);
    await ctx.loadSettingsScreen();
    await new Promise((r) => setTimeout(r, 20));
    if (!apiCalls.includes('/api/push/preferences')) throw new Error('loadSettingsScreen did not call loadPushSettingsUI');
    if (els.settingsPushStatusBadge.textContent !== 'DISABLED') throw new Error('expected DISABLED badge, got ' + els.settingsPushStatusBadge.textContent);
    if (!els.settingsPushDmToggle.checked || !els.settingsPushDailyToggle.checked) throw new Error('toggles not populated from loadSettingsScreen');
  }

  // B. Subscribe server failure unsubscribes newly created browser subscription (no orphan)
  {
    const els = makeEls();
    let orphanUnsubCalls = 0;
    const fakeKey = Buffer.concat([Buffer.from([4]), Buffer.alloc(64, 7)]).toString('base64url');
    const createdSub = {
      endpoint: 'https://fcm.googleapis.com/fcm/send/orphan_1',
      toJSON: () => ({ endpoint: 'https://fcm.googleapis.com/fcm/send/orphan_1', keys: { p256dh: fakeKey, auth: 'AAAAAAAAAAAAAAAAAAAAAA' } }),
      unsubscribe: async () => { orphanUnsubCalls++; return true; }
    };
    const notif = { permission: 'default', requestPermission: async () => 'granted' };
    const reg = { pushManager: { getSubscription: async () => null, subscribe: async () => createdSub } };
    const ctx = vm.createContext({
      window: { PushManager: function(){}, Notification: notif, navigator: { standalone: false }, matchMedia: () => ({ matches: false }) },
      navigator: { userAgent: 'Chrome/120', maxTouchPoints: 0, serviceWorker: { getRegistration: async () => reg, register: async () => reg } },
      Notification: notif,
      state: { token: 't1', _feedSessionEpoch: 1, _pushSubscribedOnDevice: false, _pushActionMode: 'enable' },
      _getFeedSessionEpoch: () => 1,
      _getActiveAuthTokenValue: () => 't1',
      document: { getElementById: (id) => els[id] || null },
      showToast: () => {},
      updateSettingSwitchUI: () => {},
      getSettingValue: () => true,
      atob: (s) => Buffer.from(s, 'base64').toString('binary'),
      apiRequest: async (url) => {
        if (url === '/api/push/vapid-public-key') return { success: true, enabled: true, publicKey: fakeKey };
        if (url === '/api/push/subscribe') return { success: false, error: 'cap reached' };
        if (url === '/api/push/preferences') return { success: true, enabled: true, activeForCurrentSession: false, preferences: { dm_enabled: false, reaction_enabled: false, daily_reminder_enabled: false, timezone: 'UTC' } };
        return { success: true };
      },
      logoutUser: () => {},
      Intl
    });
    vm.runInContext(slice, ctx);
    await ctx.handlePushPermissionAction();
    if (orphanUnsubCalls !== 1) throw new Error('expected orphan unsubscribe=1, got ' + orphanUnsubCalls);
    if (ctx.state._pushSubscribedOnDevice !== false) throw new Error('should remain unsubscribed on error');
  }

  // C. Disable refuses local unsubscribe when server unsubscribe fails
  {
    const els = makeEls();
    let localUnsubCalls = 0;
    const existingSub = {
      endpoint: 'https://fcm.googleapis.com/fcm/send/keep_1',
      unsubscribe: async () => { localUnsubCalls++; return true; }
    };
    const notif = { permission: 'granted', requestPermission: async () => 'granted' };
    const reg = { pushManager: { getSubscription: async () => existingSub } };
    const ctx = vm.createContext({
      window: { PushManager: function(){}, Notification: notif, navigator: { standalone: false }, matchMedia: () => ({ matches: false }) },
      navigator: { userAgent: 'Chrome/120', maxTouchPoints: 0, serviceWorker: { getRegistration: async () => reg, register: async () => reg } },
      Notification: notif,
      state: { token: 't1', _feedSessionEpoch: 1, _pushSubscribedOnDevice: true, _pushActionMode: 'disable' },
      _getFeedSessionEpoch: () => 1,
      _getActiveAuthTokenValue: () => 't1',
      document: { getElementById: (id) => els[id] || null },
      showToast: () => {},
      updateSettingSwitchUI: () => {},
      getSettingValue: () => true,
      atob: (s) => Buffer.from(s, 'base64').toString('binary'),
      apiRequest: async (url) => {
        if (url === '/api/push/unsubscribe') return { success: false, error: 'network fail' };
        if (url === '/api/push/preferences') return { success: true, enabled: true, activeSubscriptionCount: 1, activeForCurrentSession: true, preferences: { dm_enabled: false, reaction_enabled: false, daily_reminder_enabled: false, timezone: 'UTC' } };
        return { success: true };
      },
      logoutUser: () => {},
      Intl
    });
    vm.runInContext(slice, ctx);
    await ctx.handlePushPermissionAction();
    if (localUnsubCalls !== 0) throw new Error('must not locally unsubscribe when server fails');
    if (ctx.state._pushSubscribedOnDevice !== true) throw new Error('must stay subscribed when server fails');
  }

  // D. Epoch change mid-subscribe unsubscribes newly created sub and does not mutate new user state
  {
    const els = makeEls();
    let epoch = 1;
    let orphanUnsubCalls = 0;
    let subPostCalls = 0;
    const fakeKey = Buffer.concat([Buffer.from([4]), Buffer.alloc(64, 9)]).toString('base64url');
    const createdSub = {
      endpoint: 'https://fcm.googleapis.com/fcm/send/drift_1',
      toJSON: () => ({ endpoint: 'https://fcm.googleapis.com/fcm/send/drift_1', keys: { p256dh: fakeKey, auth: 'AAAAAAAAAAAAAAAAAAAAAA' } }),
      unsubscribe: async () => { orphanUnsubCalls++; return true; }
    };
    const notif = { permission: 'default', requestPermission: async () => 'granted' };
    const reg = { pushManager: { getSubscription: async () => null, subscribe: async () => { epoch = 2; return createdSub; } } };
    const ctx = vm.createContext({
      window: { PushManager: function(){}, Notification: notif, navigator: { standalone: false }, matchMedia: () => ({ matches: false }) },
      navigator: { userAgent: 'Chrome/120', maxTouchPoints: 0, serviceWorker: { getRegistration: async () => reg, register: async () => reg } },
      Notification: notif,
      state: { token: 't1', _feedSessionEpoch: 1, _pushSubscribedOnDevice: false, _pushActionMode: 'enable' },
      _getFeedSessionEpoch: () => epoch,
      _getActiveAuthTokenValue: () => (epoch === 1 ? 't1' : 't2'),
      document: { getElementById: (id) => els[id] || null },
      showToast: () => {},
      updateSettingSwitchUI: () => {},
      getSettingValue: () => true,
      atob: (s) => Buffer.from(s, 'base64').toString('binary'),
      apiRequest: async (url) => {
        if (url === '/api/push/vapid-public-key') return { success: true, enabled: true, publicKey: fakeKey };
        if (url === '/api/push/subscribe') { subPostCalls++; return { success: true }; }
        return { success: true };
      },
      logoutUser: () => {},
      Intl
    });
    vm.runInContext(slice, ctx);
    await ctx.handlePushPermissionAction();
    if (orphanUnsubCalls !== 1) throw new Error('epoch drift did not unsubscribe created sub');
    if (subPostCalls !== 0) throw new Error('epoch drift still posted /api/push/subscribe');
    if (ctx.state._pushSubscribedOnDevice !== false) throw new Error('epoch drift mutated state');
  }

  // E. VAPID key rotation replaces stale browser subscription
  {
    const els = makeEls();
    let oldUnsubCalls = 0;
    let subscribeCalls = 0;
    let subPostCalls = 0;
    const oldKey = Buffer.concat([Buffer.from([4]), Buffer.alloc(64, 1)]);
    const newKeyBuf = Buffer.concat([Buffer.from([4]), Buffer.alloc(64, 2)]);
    const newKeyB64 = newKeyBuf.toString('base64url');
    const oldSub = {
      endpoint: 'https://fcm.googleapis.com/fcm/send/old_key',
      options: { applicationServerKey: oldKey.buffer.slice(oldKey.byteOffset, oldKey.byteOffset + oldKey.byteLength) },
      unsubscribe: async () => { oldUnsubCalls++; return true; }
    };
    const newSub = {
      endpoint: 'https://fcm.googleapis.com/fcm/send/new_key',
      toJSON: () => ({ endpoint: 'https://fcm.googleapis.com/fcm/send/new_key', keys: { p256dh: newKeyB64, auth: 'AAAAAAAAAAAAAAAAAAAAAA' } }),
      unsubscribe: async () => true
    };
    const notif = { permission: 'granted', requestPermission: async () => 'granted' };
    const reg = { pushManager: { getSubscription: async () => oldSub, subscribe: async () => { subscribeCalls++; return newSub; } } };
    const ctx = vm.createContext({
      window: { PushManager: function(){}, Notification: notif, navigator: { standalone: false }, matchMedia: () => ({ matches: false }) },
      navigator: { userAgent: 'Chrome/120', maxTouchPoints: 0, serviceWorker: { getRegistration: async () => reg, register: async () => reg } },
      Notification: notif,
      state: { token: 't1', _feedSessionEpoch: 1, _pushSubscribedOnDevice: false, _pushActionMode: 'enable' },
      _getFeedSessionEpoch: () => 1,
      _getActiveAuthTokenValue: () => 't1',
      document: { getElementById: (id) => els[id] || null },
      showToast: () => {},
      updateSettingSwitchUI: () => {},
      getSettingValue: () => true,
      atob: (s) => Buffer.from(s, 'base64').toString('binary'),
      apiRequest: async (url) => {
        if (url === '/api/push/vapid-public-key') return { success: true, enabled: true, publicKey: newKeyB64 };
        if (url === '/api/push/subscribe') { subPostCalls++; return { success: true }; }
        if (url === '/api/push/preferences') return { success: true, enabled: true, activeForCurrentSession: true, preferences: { dm_enabled: false, reaction_enabled: false, daily_reminder_enabled: false, timezone: 'Asia/Kolkata' } };
        return { success: true };
      },
      logoutUser: () => {},
      Intl
    });
    vm.runInContext(slice, ctx);
    await ctx.handlePushPermissionAction();
    if (oldUnsubCalls !== 1 || subscribeCalls !== 1 || subPostCalls !== 1) {
      throw new Error(`rotation failed: oldUnsub=${oldUnsubCalls} sub=${subscribeCalls} post=${subPostCalls}`);
    }
  }

  // F. Out-of-order togglePushPreference response ignored by per-key sequence guard
  {
    const els = makeEls();
    const pending = [];
    const ctx = vm.createContext({
      window: { PushManager: function(){}, Notification: { permission: 'default' }, navigator: { standalone: false }, matchMedia: () => ({ matches: false }) },
      navigator: { userAgent: 'Chrome/120', maxTouchPoints: 0, serviceWorker: {} },
      Notification: { permission: 'default' },
      state: { token: 't1', _feedSessionEpoch: 1, _pushPrefs: { dm_enabled: false } },
      _getFeedSessionEpoch: () => 1,
      _getActiveAuthTokenValue: () => 't1',
      document: { getElementById: (id) => els[id] || null },
      showToast: () => {},
      updateSettingSwitchUI: () => {},
      getSettingValue: () => true,
      atob: (s) => Buffer.from(s, 'base64').toString('binary'),
      apiRequest: () => new Promise((resolve) => pending.push(resolve)),
      logoutUser: () => {},
      Intl
    });
    vm.runInContext(slice, ctx);
    const p1 = ctx.togglePushPreference('dm_enabled', true);
    const p2 = ctx.togglePushPreference('dm_enabled', false);
    pending[1]({ success: true, preferences: { dm_enabled: false } });
    await p2;
    pending[0]({ success: true, preferences: { dm_enabled: true } });
    await p1;
    if (ctx.state._pushPrefs.dm_enabled !== false) throw new Error('stale out-of-order pref overwrote newer state');
  }

  // G. handleSettingsLogout() calls push unsubscribe + /api/auth/logout + resets state/checkboxes via logoutUser slice
  {
    const els = makeEls();
    els.settingsPushDmToggle.checked = true;
    els.settingsPushReactionToggle.checked = true;
    els.settingsPushDailyToggle.checked = true;
    const calls = [];
    const logoutUnsubCalls = [];
    const sub = { endpoint: 'https://fcm.googleapis.com/fcm/send/logout_1', unsubscribe: async () => { logoutUnsubCalls.push(1); return true; } };
    const reg = { pushManager: { getSubscription: async () => sub } };
    let logoutResetRan = false;
    const logoutStart = appCode.indexOf('state._pushPrefs = null;', appCode.indexOf('function logoutUser() {'));
    const logoutResetSnippet = appCode.slice(logoutStart, appCode.indexOf('state._savedMomentIds = {};', logoutStart));
    const ctx = vm.createContext({
      window: { PushManager: function(){}, Notification: { permission: 'granted' }, navigator: { standalone: false }, matchMedia: () => ({ matches: false }) },
      navigator: { userAgent: 'Chrome/120', maxTouchPoints: 0, serviceWorker: { getRegistration: async () => reg } },
      Notification: { permission: 'granted' },
      state: { token: 't1', _feedSessionEpoch: 1, _pushSubscribedOnDevice: true, _pushPrefs: { dm_enabled: true }, _pushServerEnabled: true },
      _getFeedSessionEpoch: () => 1,
      _getActiveAuthTokenValue: () => 't1',
      document: { getElementById: (id) => els[id] || null },
      showToast: () => {},
      updateSettingSwitchUI: () => {},
      getSettingValue: () => true,
      atob: (s) => Buffer.from(s, 'base64').toString('binary'),
      setTimeout,
      apiRequest: async (url) => { calls.push(url); return { success: true }; },
      logoutUser: () => {
        logoutResetRan = true;
        vm.runInContext(logoutResetSnippet, ctx);
      },
      Intl
    });
    vm.runInContext(slice, ctx);
    await ctx.handleSettingsLogout();
    if (!calls.includes('/api/push/unsubscribe') || !calls.includes('/api/auth/logout')) {
      throw new Error('handleSettingsLogout missing expected calls: ' + JSON.stringify(calls));
    }
    if (calls.indexOf('/api/push/unsubscribe') > calls.indexOf('/api/auth/logout')) {
      throw new Error('push unsubscribe must run before /api/auth/logout');
    }
    if (!logoutResetRan || logoutUnsubCalls.length < 1) throw new Error('logout reset/unsub did not run');
    if (ctx.state._pushSubscribedOnDevice !== false || ctx.state._pushPrefs !== null) {
      throw new Error('logout did not reset push state');
    }
    if (els.settingsPushDmToggle.checked || els.settingsPushReactionToggle.checked || els.settingsPushDailyToggle.checked) {
      throw new Error('logout did not uncheck push checkboxes');
    }
  }

  console.log('FRONTEND_ROUND2_LIFECYCLE_OK');
})().catch((e) => { console.error(e); process.exit(1); });
'''
        proc = subprocess.run(
            ["node", "-e", script],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("FRONTEND_ROUND2_LIFECYCLE_OK", proc.stdout)

    def test_12_round3_audit_fixes(self):
        self._enable_push()
        # 1. Non-canonical unsubscribe URL deactivates canonical DB row
        ep_raw = "https://fcm.googleapis.com/fcm/send/noncanon_unsub_1"
        self.assertEqual(
            self._req("POST", "/api/push/subscribe", {"endpoint": ep_raw, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_a1")[0],
            201,
        )
        st_u, du, _ = self._req(
            "POST", "/api/push/unsubscribe",
            {"endpoint": "HTTPS://FCM.GOOGLEAPIS.COM:443/fcm/send/noncanon_unsub_1#frag"},
            token="tok_a1",
        )
        self.assertEqual(st_u, 200)
        self.assertTrue(du.get("removed"), du)

        # 2. Expired user cookie + valid admin cookie rejected 401 on push endpoints
        conn = server.get_db()
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, expires_at) VALUES ('sess_exp1', 'u_adm', 'tok_expired_1', '2000-01-01T00:00:00')"
        )
        conn.commit()
        conn.close()
        req = urllib.request.Request(
            self.base + "/api/push/preferences",
            headers={"Cookie": "kandid_token=tok_expired_1; kindid_admin_session=adm_test_token_123"},
            method="GET",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 401)
        ctx.exception.close()

        # 3. Logout returns 500 when DB fails (never falsely returns 200 success:true)
        orig_get_db = server.get_db
        class _BrokenConn:
            def cursor(self): raise RuntimeError("db boom")
            def rollback(self): pass
            def close(self): pass
        server.get_db = lambda: _BrokenConn()
        try:
            st_l, dl, _ = self._req("POST", "/api/auth/logout", token="tok_a1")
        finally:
            server.get_db = orig_get_db
        self.assertEqual(st_l, 500, dl)
        self.assertFalse(dl.get("success"))

        # 4. Concurrent partial prefs update on SQLite (BEGIN IMMEDIATE prevents lost update)
        bar = threading.Barrier(2)
        pref_statuses = []
        lock = threading.Lock()
        def _pref_worker(payload):
            bar.wait()
            s, _ = self._req("POST", "/api/push/preferences", payload, token="tok_a1")[:2]
            with lock: pref_statuses.append(s)
        ts = [
            threading.Thread(target=_pref_worker, args=({"dm_enabled": True},)),
            threading.Thread(target=_pref_worker, args=({"reaction_enabled": True},)),
        ]
        for t in ts: t.start()
        for t in ts: t.join(timeout=10)
        self.assertEqual(pref_statuses, [200, 200], pref_statuses)
        _, gp, _ = self._req("GET", "/api/push/preferences", token="tok_a1")
        self.assertTrue(gp["preferences"]["dm_enabled"])
        self.assertTrue(gp["preferences"]["reaction_enabled"])

        # 5. SW no-store guard + Frontend activeSubscriptionCount===0 + UNAVAILABLE + seq snapshot + cross-key merge
        script = r'''
const fs = require('fs');
const vm = require('vm');
const swCode = fs.readFileSync('sw.js', 'utf8');
const appCode = fs.readFileSync('app_core.js', 'utf8');

(async () => {
  // SW skips caching no-store and private responses, caches public static assets
  const listeners = {};
  const putUrls = [];
  const swCtx = vm.createContext({
    URL,
    caches: {
      open: async () => ({ put: async (req) => { putUrls.push(req.url); } }),
      match: async () => undefined,
      keys: async () => [],
      delete: async () => true
    },
    fetch: async (req) => {
      if (req.url.includes('/private-page')) {
        return { status: 200, type: 'basic', headers: { get: (k) => k.toLowerCase() === 'cache-control' ? 'private, no-store' : '' }, clone() { return this; } };
      }
      return { status: 200, type: 'basic', headers: { get: (k) => k.toLowerCase() === 'cache-control' ? 'public, max-age=3600' : '' }, clone() { return this; } };
    },
    self: { location: { origin: 'https://kindid.in' }, skipWaiting() {}, addEventListener: (e, fn) => { listeners[e] = fn; } }
  });
  vm.runInContext(swCode, swCtx);
  let p1 = null, p2 = null;
  listeners.fetch({ request: { method: 'GET', url: 'https://kindid.in/private-page' }, respondWith: (p) => { p1 = p; } });
  listeners.fetch({ request: { method: 'GET', url: 'https://kindid.in/app.js' }, respondWith: (p) => { p2 = p; } });
  await p1; await p2;
  await new Promise((r) => setTimeout(r, 10));
  if (putUrls.includes('https://kindid.in/private-page')) throw new Error('SW cached no-store page');
  if (!putUrls.includes('https://kindid.in/app.js')) throw new Error('SW did not cache static asset');

  // Frontend slice
  const pushSlice = appCode.slice(
    appCode.indexOf('function _isIosNonStandalonePush() {'),
    appCode.indexOf('window.cleanupCurrentDevicePushOnLogout = cleanupCurrentDevicePushOnLogout;') + 'window.cleanupCurrentDevicePushOnLogout = cleanupCurrentDevicePushOnLogout;'.length
  );
  function makeEls() {
    const els = {};
    for (const id of ['settingsPushStatusBadge', 'settingsPushHint', 'settingsPushEnableBtn', 'settingsPushDmToggle', 'settingsPushReactionToggle', 'settingsPushDailyToggle']) {
      els[id] = { textContent: '', className: '', disabled: false, checked: false };
    }
    return els;
  }

  // activeSubscriptionCount === 0 must show DISABLED even if browser has granted+sub
  {
    const els = makeEls();
    const reg = { pushManager: { getSubscription: async () => ({ endpoint: 'https://fcm.googleapis.com/fcm/send/stale' }) } };
    const notif = { permission: 'granted', requestPermission: async () => 'granted' };
    const ctx = vm.createContext({
      window: { PushManager: function(){}, Notification: notif, navigator: { standalone: false }, matchMedia: () => ({ matches: false }) },
      navigator: { userAgent: 'Chrome/120', maxTouchPoints: 0, serviceWorker: { getRegistration: async () => reg } },
      Notification: notif,
      state: { token: 't1', _feedSessionEpoch: 1, _pushSubscribedOnDevice: true },
      _getFeedSessionEpoch: () => 1, _getActiveAuthTokenValue: () => 't1',
      document: { getElementById: (id) => els[id] || null },
      showToast: () => {}, atob: (s) => Buffer.from(s, 'base64').toString('binary'),
      apiRequest: async () => ({ success: true, enabled: true, activeSubscriptionCount: 0, activeForCurrentSession: false, preferences: { dm_enabled: false, reaction_enabled: false, daily_reminder_enabled: false, timezone: 'UTC' } })
    });
    vm.runInContext(pushSlice, ctx);
    await ctx.loadPushSettingsUI();
    if (ctx.state._pushSubscribedOnDevice !== false) throw new Error('expected false when activeSubscriptionCount===0');
    if (els.settingsPushStatusBadge.textContent !== 'DISABLED') throw new Error('expected DISABLED, got ' + els.settingsPushStatusBadge.textContent);
  }

  // Preferences GET failure shows UNAVAILABLE
  {
    const els = makeEls();
    const notif = { permission: 'granted' };
    const ctx = vm.createContext({
      window: { PushManager: function(){}, Notification: notif, navigator: { standalone: false }, matchMedia: () => ({ matches: false }) },
      navigator: { userAgent: 'Chrome/120', maxTouchPoints: 0, serviceWorker: { getRegistration: async () => null } },
      Notification: notif,
      state: { token: 't1', _feedSessionEpoch: 1 },
      _getFeedSessionEpoch: () => 1, _getActiveAuthTokenValue: () => 't1',
      document: { getElementById: (id) => els[id] || null },
      showToast: () => {}, atob: (s) => Buffer.from(s, 'base64').toString('binary'),
      apiRequest: async () => ({ success: false, error: 'offline' })
    });
    vm.runInContext(pushSlice, ctx);
    await ctx.loadPushSettingsUI();
    if (els.settingsPushStatusBadge.textContent !== 'UNAVAILABLE') throw new Error('expected UNAVAILABLE, got ' + els.settingsPushStatusBadge.textContent);
  }

  // Concurrent toggle during loadPushSettingsUI GET is not clobbered + cross-key merge
  {
    const els = makeEls();
    let resolveGet;
    const notif = { permission: 'default' };
    const pendingPosts = [];
    const ctx = vm.createContext({
      window: { PushManager: function(){}, Notification: notif, navigator: { standalone: false }, matchMedia: () => ({ matches: false }) },
      navigator: { userAgent: 'Chrome/120', maxTouchPoints: 0, serviceWorker: { getRegistration: async () => null } },
      Notification: notif,
      state: { token: 't1', _feedSessionEpoch: 1, _pushPrefs: { dm_enabled: false, reaction_enabled: false, daily_reminder_enabled: false } },
      _getFeedSessionEpoch: () => 1, _getActiveAuthTokenValue: () => 't1',
      document: { getElementById: (id) => els[id] || null },
      showToast: () => {}, atob: (s) => Buffer.from(s, 'base64').toString('binary'),
      apiRequest: (url, opts) => {
        if (!opts) return new Promise((r) => { resolveGet = r; });
        return new Promise((r) => pendingPosts.push(r));
      }
    });
    vm.runInContext(pushSlice, ctx);
    const loadP = ctx.loadPushSettingsUI();
    els.settingsPushDmToggle.checked = true;
    const tDm = ctx.togglePushPreference('dm_enabled', true);
    const tRx = ctx.togglePushPreference('reaction_enabled', true);
    pendingPosts[0]({ success: true, preferences: { dm_enabled: true, reaction_enabled: false, daily_reminder_enabled: false } });
    await tDm;
    pendingPosts[1]({ success: true, preferences: { dm_enabled: false, reaction_enabled: true, daily_reminder_enabled: false } });
    await tRx;
    if (!ctx.state._pushPrefs.dm_enabled || !ctx.state._pushPrefs.reaction_enabled) {
      throw new Error('cross-key merge lost dm_enabled or reaction_enabled: ' + JSON.stringify(ctx.state._pushPrefs));
    }
    resolveGet({ success: true, enabled: true, activeSubscriptionCount: 0, preferences: { dm_enabled: false, reaction_enabled: false, daily_reminder_enabled: true } });
    await loadP;
    if (!els.settingsPushDmToggle.checked || !ctx.state._pushPrefs.dm_enabled) throw new Error('in-flight GET clobbered concurrent dm toggle');
    if (!els.settingsPushDailyToggle.checked) throw new Error('GET did not apply untouched daily pref');
  }

  console.log('ROUND3_SW_FE_AUDIT_FIXES_OK');
})().catch((e) => { console.error(e); process.exit(1); });
'''
        proc = subprocess.run(
            ["node", "-e", script],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("ROUND3_SW_FE_AUDIT_FIXES_OK", proc.stdout)

    def test_13_retry_button_and_multidevice_session_status(self):
        self._enable_push()
        # 1. Backend multi-device status: activeForCurrentSession is scoped strictly to caller session
        conn = server.get_db()
        for uid, handle in [("u_md", "multidev"), ("u_md_other", "multidev2")]:
            conn.execute(
                "INSERT INTO users (id, name, handle, email, password_hash, salt, role) VALUES (?, ?, ?, ?, ?, ?, 'member')",
                (uid, handle, handle, f"{handle}@example.com", self.ph, self.salt),
            )
        for sid, uid, tok in [
            ("sess_md1", "u_md", "tok_md1"),
            ("sess_md2", "u_md", "tok_md2"),
            ("sess_md_other", "u_md_other", "tok_md_other"),
        ]:
            conn.execute(
                "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, '2099-01-01T00:00:00')",
                (sid, uid, tok),
            )
        conn.commit()
        conn.close()

        ep_md1 = "https://fcm.googleapis.com/fcm/send/md_device_1"
        self.assertEqual(
            self._req("POST", "/api/push/subscribe", {"endpoint": ep_md1, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_md1")[0],
            201,
        )
        # Device 1 sees active count 1 and activeForCurrentSession True
        st1, p1, _ = self._req("GET", "/api/push/preferences", token="tok_md1")
        self.assertEqual(st1, 200)
        self.assertEqual(p1["activeSubscriptionCount"], 1)
        self.assertIs(p1["activeForCurrentSession"], True)
        raw1 = json.dumps(p1)
        for secret in (ep_md1, VALID_P256DH, VALID_AUTH, "sess_md1", "sess_md2"):
            self.assertNotIn(secret, raw1)

        # Device 2 (same account, different session) sees count 1 BUT activeForCurrentSession False
        st2, p2, _ = self._req("GET", "/api/push/preferences", token="tok_md2")
        self.assertEqual(st2, 200)
        self.assertEqual(p2["activeSubscriptionCount"], 1)
        self.assertIs(p2["activeForCurrentSession"], False)

        # Other account sees count 0 and activeForCurrentSession False
        st3, p3, _ = self._req("GET", "/api/push/preferences", token="tok_md_other")
        self.assertEqual(st3, 200)
        self.assertEqual(p3["activeSubscriptionCount"], 0)
        self.assertIs(p3["activeForCurrentSession"], False)

        # Device 2 subscribes -> both sessions True and count 2; unsubscribe Device 2 -> Device 1 True, Device 2 False
        ep_md2 = "https://fcm.googleapis.com/fcm/send/md_device_2"
        self.assertEqual(
            self._req("POST", "/api/push/subscribe", {"endpoint": ep_md2, "keys": {"p256dh": VALID_P256DH, "auth": VALID_AUTH}}, token="tok_md2")[0],
            201,
        )
        _, p2_on, _ = self._req("GET", "/api/push/preferences", token="tok_md2")
        self.assertEqual(p2_on["activeSubscriptionCount"], 2)
        self.assertIs(p2_on["activeForCurrentSession"], True)
        self.assertEqual(self._req("POST", "/api/push/unsubscribe", {"endpoint": ep_md2}, token="tok_md2")[0], 200)
        _, p1_after, _ = self._req("GET", "/api/push/preferences", token="tok_md1")
        _, p2_after, _ = self._req("GET", "/api/push/preferences", token="tok_md2")
        self.assertEqual(p1_after["activeSubscriptionCount"], 1)
        self.assertIs(p1_after["activeForCurrentSession"], True)
        self.assertEqual(p2_after["activeSubscriptionCount"], 1)
        self.assertIs(p2_after["activeForCurrentSession"], False)

        # 2. Frontend Retry button + multi-device session UI + Disable guard + none-mode guard
        script = r'''
const fs = require('fs');
const vm = require('vm');
const appCode = fs.readFileSync('app_core.js', 'utf8');
const pushSlice = appCode.slice(
  appCode.indexOf('function _isIosNonStandalonePush() {'),
  appCode.indexOf('window.cleanupCurrentDevicePushOnLogout = cleanupCurrentDevicePushOnLogout;') + 'window.cleanupCurrentDevicePushOnLogout = cleanupCurrentDevicePushOnLogout;'.length
);
function makeEls() {
  const els = {};
  for (const id of ['settingsPushStatusBadge', 'settingsPushHint', 'settingsPushEnableBtn', 'settingsPushDmToggle', 'settingsPushReactionToggle', 'settingsPushDailyToggle']) {
    els[id] = { textContent: '', className: '', disabled: false, checked: false };
  }
  return els;
}

(async () => {
  const fakeKey = Buffer.concat([Buffer.from([4]), Buffer.alloc(64, 5)]).toString('base64url');

  // A. UNAVAILABLE -> Retry ONLY reloads status; never calls register/requestPermission/subscribe
  {
    const els = makeEls();
    let prefsAttempt = 0, permCalls = 0, swRegCalls = 0, subCalls = 0, subPosts = 0;
    const notif = { permission: 'default', requestPermission: async () => { permCalls++; return 'granted'; } };
    const reg = { pushManager: { getSubscription: async () => null, subscribe: async () => { subCalls++; return { toJSON: () => ({ endpoint: 'https://fcm.googleapis.com/fcm/send/r1', keys: { p256dh: fakeKey, auth: 'AAAAAAAAAAAAAAAAAAAAAA' } }), unsubscribe: async () => true }; } } };
    const ctx = vm.createContext({
      window: { PushManager: function(){}, Notification: notif, navigator: { standalone: false }, matchMedia: () => ({ matches: false }) },
      navigator: { userAgent: 'Chrome/120', maxTouchPoints: 0, serviceWorker: { getRegistration: async () => reg, register: async () => { swRegCalls++; return reg; } } },
      Notification: notif,
      state: { token: 't1', _feedSessionEpoch: 1 },
      _getFeedSessionEpoch: () => 1, _getActiveAuthTokenValue: () => 't1',
      document: { getElementById: (id) => els[id] || null },
      showToast: () => {}, atob: (s) => Buffer.from(s, 'base64').toString('binary'), Intl,
      apiRequest: async (url) => {
        if (url === '/api/push/preferences') {
          prefsAttempt++;
          if (prefsAttempt === 1) return { success: false, error: 'offline' };
          return { success: true, enabled: true, activeSubscriptionCount: 0, activeForCurrentSession: false, preferences: { dm_enabled: false, reaction_enabled: false, daily_reminder_enabled: false, timezone: 'UTC' } };
        }
        if (url === '/api/push/vapid-public-key') return { success: true, enabled: true, publicKey: fakeKey };
        if (url === '/api/push/subscribe') { subPosts++; return { success: true }; }
        return { success: true };
      }
    });
    vm.runInContext(pushSlice, ctx);
    await ctx.loadPushSettingsUI();
    if (els.settingsPushStatusBadge.textContent !== 'UNAVAILABLE' || els.settingsPushEnableBtn.textContent !== 'Retry') {
      throw new Error('expected UNAVAILABLE / Retry');
    }
    if (ctx.state._pushActionMode !== 'retry') throw new Error('expected retry mode');

    // Click Retry after server recovers -> MUST only reload status
    await ctx.handlePushPermissionAction();
    if (prefsAttempt !== 2) throw new Error('Retry did not reload preferences');
    if (permCalls !== 0 || swRegCalls !== 0 || subCalls !== 0 || subPosts !== 0) {
      throw new Error(`Retry must not request permission/subscribe: perm=${permCalls} sw=${swRegCalls} sub=${subCalls} post=${subPosts}`);
    }
    if (els.settingsPushStatusBadge.textContent !== 'DISABLED' || els.settingsPushEnableBtn.textContent !== 'Enable') {
      throw new Error('Retry did not transition to DISABLED / Enable');
    }
    if (ctx.state._pushActionMode !== 'enable') throw new Error('expected enable mode after Retry');

    // Explicit second click on Enable DOES request permission and subscribe
    await ctx.handlePushPermissionAction();
    if (permCalls !== 1 || subCalls !== 1 || subPosts !== 1) {
      throw new Error(`Explicit Enable failed: perm=${permCalls} sub=${subCalls} post=${subPosts}`);
    }
  }

  // B. Multi-device: activeSubscriptionCount=2 with activeForCurrentSession=false MUST show DISABLED
  {
    const els = makeEls();
    const reg = { pushManager: { getSubscription: async () => ({ endpoint: 'https://fcm.googleapis.com/fcm/send/md_stale' }) } };
    const notif = { permission: 'granted', requestPermission: async () => 'granted' };
    let serverActiveForSession = false;
    const ctx = vm.createContext({
      window: { PushManager: function(){}, Notification: notif, navigator: { standalone: false }, matchMedia: () => ({ matches: false }) },
      navigator: { userAgent: 'Chrome/120', maxTouchPoints: 0, serviceWorker: { getRegistration: async () => reg } },
      Notification: notif,
      state: { token: 't1', _feedSessionEpoch: 1 },
      _getFeedSessionEpoch: () => 1, _getActiveAuthTokenValue: () => 't1',
      document: { getElementById: (id) => els[id] || null },
      showToast: () => {}, atob: (s) => Buffer.from(s, 'base64').toString('binary'), Intl,
      apiRequest: async () => ({ success: true, enabled: true, activeSubscriptionCount: 2, activeForCurrentSession: serverActiveForSession, preferences: { dm_enabled: true, reaction_enabled: false, daily_reminder_enabled: false, timezone: 'UTC' } })
    });
    vm.runInContext(pushSlice, ctx);
    await ctx.loadPushSettingsUI();
    if (ctx.state._pushSubscribedOnDevice !== false || ctx.state._pushActionMode !== 'enable') {
      throw new Error('multi-device false session must show unsubscribed/enable');
    }
    if (els.settingsPushStatusBadge.textContent !== 'DISABLED') throw new Error('expected DISABLED');

    serverActiveForSession = true;
    await ctx.loadPushSettingsUI();
    if (ctx.state._pushSubscribedOnDevice !== true || ctx.state._pushActionMode !== 'disable') {
      throw new Error('active session must show subscribed/disable');
    }
    if (els.settingsPushStatusBadge.textContent !== 'ENABLED') throw new Error('expected ENABLED');
  }

  // C. Disable mode with missing existingSub and none mode must NEVER request permission/subscribe
  {
    const els = makeEls();
    let permCalls = 0, subCalls = 0;
    const notif = { permission: 'default', requestPermission: async () => { permCalls++; return 'granted'; } };
    const reg = { pushManager: { getSubscription: async () => null, subscribe: async () => { subCalls++; return {}; } } };
    const ctx = vm.createContext({
      window: { PushManager: function(){}, Notification: notif, navigator: { standalone: false }, matchMedia: () => ({ matches: false }) },
      navigator: { userAgent: 'Chrome/120', maxTouchPoints: 0, serviceWorker: { getRegistration: async () => reg, register: async () => reg } },
      Notification: notif,
      state: { token: 't1', _feedSessionEpoch: 1, _pushSubscribedOnDevice: true, _pushActionMode: 'disable' },
      _getFeedSessionEpoch: () => 1, _getActiveAuthTokenValue: () => 't1',
      document: { getElementById: (id) => els[id] || null },
      showToast: () => {}, atob: (s) => Buffer.from(s, 'base64').toString('binary'), Intl,
      apiRequest: async () => ({ success: true, enabled: true, activeSubscriptionCount: 1, activeForCurrentSession: false, preferences: { dm_enabled: false, reaction_enabled: false, daily_reminder_enabled: false, timezone: 'UTC' } })
    });
    vm.runInContext(pushSlice, ctx);
    await ctx.handlePushPermissionAction();
    ctx.state._pushActionMode = 'none';
    await ctx.handlePushPermissionAction();
    if (permCalls !== 0 || subCalls !== 0) {
      throw new Error(`disable/none guard leaked into enable: perm=${permCalls} sub=${subCalls}`);
    }
  }

  console.log('RETRY_AND_MULTIDEVICE_OK');
})().catch((e) => { console.error(e); process.exit(1); });
'''
        proc = subprocess.run(
            ["node", "-e", script],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("RETRY_AND_MULTIDEVICE_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
