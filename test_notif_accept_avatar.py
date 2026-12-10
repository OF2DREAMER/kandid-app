#!/usr/bin/env python3
"""Regression tests for the notification-card Accept button and avatar fallbacks.

Frontend-only: the tests run the real functions from app_core.js in a Node VM
with a small fake DOM. No server, no database, no network, no production.

Covers:
  * Accept during an overlapping list refresh (the old bug: no POST at all).
  * Exactly one POST per user action (double tap).
  * Correct target_user_id payload.
  * Card removed on success, list reconciled once.
  * Failed POST restores the button and shows the error.
  * Avatar fallbacks: empty, missing, dicebear, broken and valid URLs.
"""

import json
import os
import re
import subprocess
import tempfile
import unittest

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))

NODE_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const src = fs.readFileSync(process.argv[2], 'utf8');
const out = { fatal: null };

function slice(from, to) {
  const i = src.indexOf(from);
  if (i < 0) { out.fatal = 'missing start marker: ' + from; return ''; }
  const j = src.indexOf(to, i);
  if (j < 0) { out.fatal = 'missing end marker: ' + to; return ''; }
  return src.slice(i, j + to.length);
}

const ESC = (src.match(/function escapeHtml\(str\) \{[\s\S]*?\n\}/) || [])[0];
const AVATAR = slice('function _isUsableAvatarUrl(url) {', 'window.buildAvatarMarkup = buildAvatarMarkup;');
const LOADER = slice('async function loadConnectionRequests() {', 'window.loadConnectionRequests = loadConnectionRequests;');

function tick(ms) { return new Promise(r => setTimeout(r, ms || 0)); }

function makeEl(tag) {
  const el = {
    tagName: String(tag || 'div').toUpperCase(),
    style: {}, dataset: {}, disabled: false, isConnected: true,
    children: [], removed: false,
    _html: '',
    appendChild(c) { this.children.push(c); return c; },
    remove() { this.removed = true; this.isConnected = false; },
    querySelector(sel) {
      if (!this._q) this._q = {};
      if (!this._q[sel]) this._q[sel] = makeEl('button');
      return this._q[sel];
    },
    addEventListener(type, fn) { this._listeners = this._listeners || {}; this._listeners[type] = fn; }
  };
  Object.defineProperty(el, 'innerHTML', {
    get() { return this._html; },
    set(v) { this._html = String(v); }
  });
  return el;
}

function makeHarness(cfg) {
  cfg = cfg || {};
  const toasts = [], posts = [], getCalls = [];
  const requestsQueue = (cfg.requests || []).slice();
  const acceptQueue = (cfg.accepts || []).slice();
  let guard = true;
  let guardCalls = 0;
  let gen = 0;

  const containerEl = makeEl('div');
  const sectionEl = makeEl('div');
  const headerEl = makeEl('div');
  const badgeEl = makeEl('div');

  const sandbox = {
    state: { pendingRequestsCount: 0, activeScreen: 'notifications', currentUser: { id: 'u_me' } },
    console,
    showToast: m => toasts.push(String(m)),
    playTactileFeedback: () => {},
    openUserProfile: () => {},
    _beginScopedAsyncRequest: () => ({ bucket: 'scoped', channel: 'connectionRequests', requestGen: ++gen }),
    _isScopedAsyncRequestCurrent: () => { guardCalls++; return guard; },
    apiRequest: async (endpoint, opts) => {
      if (endpoint === '/api/friend/accept') {
        posts.push({ endpoint, method: opts && opts.method, body: opts && opts.body, guardCallsAtPost: guardCalls });
        return acceptQueue.length ? acceptQueue.shift() : { success: true };
      }
      getCalls.push(endpoint);
      const next = requestsQueue.length ? requestsQueue.shift() : [];
      return { success: true, requests: next };
    },
    document: {
      body: { contains: () => true },
      getElementById(id) {
        if (id === 'notificationsRequestsContainer') return containerEl;
        if (id === 'notificationsRequestsSection') return sectionEl;
        if (id === 'notificationsRequestsHeader') return headerEl;
        if (id === 'youRequestsBadge') return badgeEl;
        return null;
      },
      createElement: t => makeEl(t)
    }
  };
  sandbox.window = sandbox;

  vm.createContext(sandbox);
  vm.runInContext(ESC + '\n' + AVATAR + '\n' + LOADER, sandbox);

  return {
    sandbox, containerEl, sectionEl, toasts, posts, getCalls,
    setGuard(v) { guard = v; },
    resetGuard() { guardCalls = 0; },
    guardCalls: () => guardCalls
  };
}

function clickAccept(item) {
  const btn = item.querySelector('.accept-btn');
  const ev = { stopPropagation() {}, currentTarget: btn };
  return { btn, p: btn._listeners.click(ev) };
}

(async () => {
  if (out.fatal) { console.log(JSON.stringify(out)); return; }
  try {
    // T1: tap during an overlapping list refresh. The guard is stale (a newer
    // load started after this card was painted) and must not block the POST.
    const h1 = makeHarness({
      requests: [[{ id: 'u_req1', name: 'AB', handle: 'ab', campus: 'C' }], []],
      accepts: [{ success: true, status: 'connected' }]
    });
    await h1.sandbox.loadConnectionRequests();
    const item1 = h1.containerEl.children[0];
    h1.setGuard(false);
    h1.resetGuard();
    const c1 = clickAccept(item1);
    await c1.p;
    out.t1_overlap = {
      posts: h1.posts.length,
      target: h1.posts.length ? h1.posts[0].body && h1.posts[0].body.target_user_id : null,
      method: h1.posts.length ? h1.posts[0].method : null,
      cardRemoved: item1.removed === true,
      reloads: h1.getCalls.length,
      guardCallsBeforePost: h1.posts.length ? h1.posts[0].guardCallsAtPost : -1
    };

    // T2: double tap. Exactly one POST, and the button is held disabled.
    const h2 = makeHarness({
      requests: [[{ id: 'u_req2', name: 'AB', handle: 'ab', campus: 'C' }], []],
      accepts: [{ success: true }]
    });
    await h2.sandbox.loadConnectionRequests();
    const item2 = h2.containerEl.children[0];
    const c2 = clickAccept(item2);
    const c2b = clickAccept(item2);
    await Promise.all([c2.p, c2b.p]);
    out.t2_double_tap = {
      posts: h2.posts.length,
      target: h2.posts.length ? h2.posts[0].body.target_user_id : null,
      reloads: h2.getCalls.length
    };

    // T3: failed POST restores the card and shows the error.
    const h3 = makeHarness({
      requests: [[{ id: 'u_req3', name: 'AB', handle: 'ab', campus: 'C' }]],
      accepts: [{ success: false, error: 'Server error (500)' }]
    });
    await h3.sandbox.loadConnectionRequests();
    const item3 = h3.containerEl.children[0];
    const c3 = clickAccept(item3);
    await c3.p;
    out.t3_failure = {
      posts: h3.posts.length,
      cardStillMounted: item3.isConnected === true,
      buttonDisabled: c3.btn.disabled,
      inFlightFlag: c3.btn.dataset.inFlight === undefined ? null : c3.btn.dataset.inFlight,
      opacity: item3.style.opacity,
      lastToast: h3.toasts.length ? h3.toasts[h3.toasts.length - 1] : '',
      reloads: h3.getCalls.length
    };

    // T4: re-rendered card during the POST is not touched after the await.
    const h4 = makeHarness({
      requests: [[{ id: 'u_req4', name: 'AB', handle: 'ab', campus: 'C' }], []],
      accepts: [{ success: true }]
    });
    await h4.sandbox.loadConnectionRequests();
    const item4 = h4.containerEl.children[0];
    const c4 = clickAccept(item4);
    item4.isConnected = false; // a refresh replaced it while in flight
    await c4.p;
    out.t4_detached = { posts: h4.posts.length, noThrow: true };

    // T5: avatar fallbacks.
    const av = makeHarness({});
    const B = av.sandbox.buildAvatarMarkup;
    out.avatars = {
      empty: B({ url: '', name: 'AB' }),
      missing: B({ url: undefined, name: 'AB' }),
      nullUrl: B({ url: null, name: 'zoya' }),
      dicebear: B({ url: 'https://api.dicebear.com/7.x/avataaars/svg?seed=x', name: 'AB' }),
      unsplash: B({ url: 'https://images.unsplash.com/photo-1', name: 'AB' }),
      letterPreferred: B({ url: '', letter: 'q', name: 'AB' }),
      letterOnly: B({ url: '', letter: 'q' }),
      valid: B({ url: 'https://res.cloudinary.com/kandid/image/upload/a.png', name: 'AB' }),
      hostile: B({ url: 'https://x.example/a.png" onerror="alert(1)', name: 'AB' }),
      noLetterNoName: B({}),
      spacedUrl: B({ url: '   https://cdn.example/a.png  ', name: 'AB' })
    };
    out.avatarUsesHelper = {
      requestCard: /avatarMarkup\s*\+/.test(src.slice(src.indexOf('async function loadConnectionRequests()'), src.indexOf('window.loadConnectionRequests = loadConnectionRequests;'))),
      notificationList: /notifAvatarMarkup\s*\+/.test(src)
    };
    const loaderSrc = src.slice(src.indexOf('async function loadConnectionRequests()'), src.indexOf('window.loadConnectionRequests = loadConnectionRequests;'));
    const chatStart = src.indexOf('function renderChatNewUserList(users, container, title) {');
    const chatSrc = chatStart < 0 ? '' : src.slice(chatStart, src.indexOf('\nwindow.', chatStart) + 1);
    out.emptySrcLeft = (loaderSrc.match(/escapeHtml\(avSrc\)/g) || []).length +
      (loaderSrc.match(/escapeHtml\(avatarSrc\)/g) || []).length +
      (chatSrc.match(/escapeHtml\(avatarSrc\)/g) || []).length;
    out.profileAcceptUntouched = /target_user_id: state\.activePeerUserId/.test(src);
  } catch (e) {
    out.fatal = 'exception: ' + (e && e.stack ? e.stack : e);
  }
  console.log(JSON.stringify(out));
})();
"""


def _read(name):
    with open(os.path.join(PROJECT_DIR, name), "r", encoding="utf-8") as f:
        return f.read()


class NotificationAcceptAvatarBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = _read("app_core.js")
        cls._tmpdir = tempfile.mkdtemp(prefix="kindid_notif_avatar_")
        js_path = os.path.join(cls._tmpdir, "harness.js")
        with open(js_path, "w", encoding="utf-8") as f:
            f.write(NODE_HARNESS)
        proc = subprocess.run(
            ["node", js_path, os.path.join(PROJECT_DIR, "app_core.js")],
            capture_output=True, text=True, timeout=120,
        )
        if proc.returncode != 0:
            raise AssertionError("node harness failed: %s\n%s" % (proc.stderr[-2000:], proc.stdout[-2000:]))
        cls.out = json.loads(proc.stdout.strip().splitlines()[-1])
        if cls.out.get("fatal"):
            raise AssertionError("harness fatal: %s" % cls.out["fatal"])


class TestAcceptHandler(NotificationAcceptAvatarBase):
    def test_01_accept_during_overlapping_refresh_still_posts(self):
        t = self.out["t1_overlap"]
        self.assertEqual(t["posts"], 1, "the tap must always send its POST")
        self.assertEqual(t["method"], "POST")
        self.assertEqual(t["guardCallsBeforePost"], 0,
                         "the stale load-generation guard must not gate the accept POST")

    def test_02_payload_carries_requester_user_id(self):
        self.assertEqual(self.out["t1_overlap"]["target"], "u_req1")

    def test_03_card_removed_and_list_reconciled_once(self):
        t = self.out["t1_overlap"]
        self.assertTrue(t["cardRemoved"], "the accepted card must leave the list")
        self.assertEqual(t["reloads"], 2, "one initial load + one reconcile")

    def test_04_exactly_one_post_per_user_action(self):
        t = self.out["t2_double_tap"]
        self.assertEqual(t["posts"], 1, "a double tap must not send two POSTs")
        self.assertEqual(t["target"], "u_req2")
        self.assertEqual(t["reloads"], 2)

    def test_05_failed_post_restores_button_and_shows_error(self):
        t = self.out["t3_failure"]
        self.assertEqual(t["posts"], 1)
        self.assertTrue(t["cardStillMounted"], "a failed accept must keep the card")
        self.assertFalse(t["buttonDisabled"], "the button must be usable again")
        self.assertIsNone(t["inFlightFlag"], "the in-flight flag must be cleared")
        self.assertEqual(t["opacity"], "", "the card must not stay dimmed")
        self.assertIn("Server error (500)", t["lastToast"])
        self.assertEqual(t["reloads"], 1, "a failed accept must not reload the list")

    def test_06_detached_card_is_not_touched_after_await(self):
        t = self.out["t4_detached"]
        self.assertEqual(t["posts"], 1)
        self.assertTrue(t["noThrow"])

    def test_07_profile_accept_flow_unchanged(self):
        self.assertTrue(self.out["profileAcceptUntouched"],
                        "togglePeerConnection must keep using state.activePeerUserId")


class TestAvatarFallback(NotificationAcceptAvatarBase):
    def test_10_empty_url_renders_letter_not_empty_src(self):
        html = self.out["avatars"]["empty"]
        self.assertNotIn("<img", html)
        self.assertIn('data-avatar-fallback="1"', html)
        self.assertIn(">A<", html)

    def test_11_missing_url_renders_letter(self):
        for key in ("missing", "nullUrl", "noLetterNoName"):
            html = self.out["avatars"][key]
            self.assertNotIn("<img", html, key)
            self.assertIn('data-avatar-fallback="1"', html, key)
        self.assertIn(">A<", self.out["avatars"]["missing"])
        self.assertIn(">Z<", self.out["avatars"]["nullUrl"])
        self.assertIn(">K<", self.out["avatars"]["noLetterNoName"])

    def test_12_placeholder_urls_render_letter(self):
        for key in ("dicebear", "unsplash"):
            self.assertNotIn("<img", self.out["avatars"][key], key)

    def test_13_name_initial_wins_then_stored_letter(self):
        self.assertIn(">A<", self.out["avatars"]["letterPreferred"])
        self.assertIn(">Q<", self.out["avatars"]["letterOnly"])

    def test_14_valid_url_keeps_image_and_has_error_fallback(self):
        html = self.out["avatars"]["valid"]
        self.assertIn('src="https://res.cloudinary.com/kandid/image/upload/a.png"', html)
        self.assertIn("onerror=", html)
        self.assertIn("this.onerror=null", html, "a failed image must not retry")
        self.assertIn('class="w-full h-full object-cover"', html)

    def test_15_hostile_url_is_escaped(self):
        html = self.out["avatars"]["hostile"]
        self.assertNotIn('" onerror="alert(1)', html)
        self.assertIn("&quot;", html)

    def test_16_url_is_trimmed(self):
        self.assertIn('src="https://cdn.example/a.png"', self.out["avatars"]["spacedUrl"])

    def test_17_no_empty_src_image_left_in_cards(self):
        self.assertEqual(self.out["emptySrcLeft"], 0)
        self.assertTrue(self.out["avatarUsesHelper"]["requestCard"])
        self.assertTrue(self.out["avatarUsesHelper"]["notificationList"])

    def test_18_all_three_surfaces_use_the_helper(self):
        src = self.src
        loader = src[src.index("async function loadConnectionRequests() {"):src.index("window.loadConnectionRequests = loadConnectionRequests;")]
        self.assertIn("buildAvatarMarkup({ url: r.avatar_url", loader)
        self.assertIn("notifAvatarMarkup", src)
        self.assertIn("buildAvatarMarkup({ url: u.avatar_url", src)
        loader = src[src.index("async function loadConnectionRequests() {"):src.index("window.loadConnectionRequests = loadConnectionRequests;")]
        self.assertNotIn("escapeHtml(avSrc)", loader)
        self.assertNotIn("escapeHtml(avatarSrc)", loader)


if __name__ == "__main__":
    unittest.main(verbosity=2)
