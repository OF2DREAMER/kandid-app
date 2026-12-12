#!/usr/bin/env python3
"""Regression tests for the Decline connection request frontend flow.

Frontend-only: the real functions from app_core.js run in a Node VM with a
small fake DOM. No server, no database, no network, no production.

Covers all three Decline entry points:
  * The connection request card in notifications.
  * The inline request row on the YOU screen.
  * declinePeerConnection() on the profile.

And the behaviour the audit found broken:
  * A tap during the 3 second polling window still sends its POST.
  * The card is removed only after the backend confirms.
  * A failed POST keeps the card and shows the error.
  * Exactly one POST per tap, with the button disabled while in flight.
"""

import json
import os
import subprocess
import tempfile
import unittest

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))

NODE_HARNESS = r"""
const fs = require('fs');
const vm = require('vm');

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
const GET_UID = slice('function getActiveUserId() {', 'window.getActiveUserId = getActiveUserId;');
const LOADER = slice('var _acceptInFlightUserIds = {};', 'window.loadConnectionRequests = loadConnectionRequests;');
const YOU = slice('function updatePendingRequestsUI(', 'window.updatePendingRequestsUI = updatePendingRequestsUI;');
const PEER = slice('var _declinePeerConnectionInFlight = false;', 'window.declinePeerConnection = declinePeerConnection;');

function tick(ms) { return new Promise(r => setTimeout(r, ms || 0)); }

function makeEl(tag) {
  const el = {
    tagName: String(tag || 'div').toUpperCase(),
    style: {}, dataset: {}, disabled: false, isConnected: true,
    children: [], removed: false, _html: '',
    classList: { _s: {}, add(c) { this._s[c] = true; }, remove(c) { delete this._s[c]; }, contains(c) { return !!this._s[c]; } },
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
    set(v) {
      this._html = String(v);
      if (this._html === '' && this.children) {
        this.children.forEach(function(c) { c.isConnected = false; });
        this.children = [];
      }
    }
  });
  return el;
}

function makeHarness(cfg) {
  cfg = cfg || {};
  const toasts = [], rejects = [], accepts = [], getCalls = [], uiCalls = [];
  let youReloads = 0;
  const requestsQueue = (cfg.requests || []).slice();
  const rejectQueue = (cfg.rejects || []).slice();
  const pendingDeclines = [];
  let account = cfg.account || 'u_me';
  let guard = cfg.staleGuard === undefined ? true : cfg.staleGuard;
  let guardCalls = 0;

  const containerEl = makeEl('div');
  const sectionEl = makeEl('div');
  const headerEl = makeEl('div');
  const inlineBox = makeEl('div');
  const inlineList = makeEl('div');
  const named = {};

  const sandbox = {
    state: {
      pendingRequestsCount: 0,
      activeScreen: 'notifications',
      currentUser: { id: cfg.account || 'u_me' },
      token: null,
      activePeerUserId: cfg.activePeerUserId || null,
      activePeerConnectionStatus: cfg.activePeerStatus || 'pending_received'
    },
    localStorage: {
      _d: {},
      setItem(k, v) { this._d[k] = String(v); },
      getItem(k) { return Object.prototype.hasOwnProperty.call(this._d, k) ? this._d[k] : null; },
      removeItem(k) { delete this._d[k]; }
    },
    console,
    showToast: m => { toasts.push(String(m)); },
    playTactileFeedback: () => {},
    openUserProfile: () => {},
    loadYouScreen: () => { youReloads++; },
    updatePeerConnectionUI: s => { uiCalls.push(s); },
    _beginScopedAsyncRequest: () => ({ bucket: 'scoped', channel: 'connectionRequests' }),
    _isScopedAsyncRequestCurrent: () => { guardCalls++; return guard; },
    apiRequest: async (endpoint, opts) => {
      if (endpoint === '/api/friend/reject') {
        rejects.push({ endpoint, method: opts && opts.method, body: opts && opts.body, guardCallsAtPost: guardCalls });
        if (cfg.manualDeclines) {
          return new Promise(function(resolve) { pendingDeclines.push({ resolve: resolve }); });
        }
        return rejectQueue.length ? rejectQueue.shift() : { success: true, status: 'declined' };
      }
      if (endpoint === '/api/friend/accept') {
        accepts.push({ body: opts && opts.body });
        return { success: true, status: 'connected' };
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
        if (id === 'youInlinePendingRequests') return inlineBox;
        if (id === 'youInlinePendingRequestsList') return inlineList;
        if (!named[id]) named[id] = makeEl('div');
        return named[id];
      },
      createElement: t => makeEl(t)
    }
  };
  sandbox.window = sandbox;

  vm.createContext(sandbox);
  vm.runInContext(ESC + '\n' + AVATAR + '\n' + GET_UID + '\n' + LOADER + '\n' + YOU + '\n' + PEER, sandbox);

  return {
    sandbox, containerEl, sectionEl, inlineBox, inlineList,
    toasts, rejects, accepts, getCalls, uiCalls, pendingDeclines,
    youReloads: () => youReloads,
    setAccount(id) { sandbox.state.currentUser = { id: id }; },
    setGuard(v) { guard = v; },
    resetGuard() { guardCalls = 0; }
  };
}

function clickDecline(card) {
  const btn = card.querySelector('.decline-btn');
  const p = btn._listeners.click({ stopPropagation() {}, currentTarget: btn });
  return { btn, p };
}

(async () => {
  if (out.fatal) { console.log(JSON.stringify(out)); return; }
  try {
    const R1 = { id: 'u_req1', name: 'AB', handle: 'ab', campus: 'C' };

    // T1: tap while a polling refresh has invalidated the old load context.
    const h1 = makeHarness({ requests: [[R1], []], rejects: [{ success: true, status: 'declined' }] });
    await h1.sandbox.loadConnectionRequests();
    const card1 = h1.containerEl.children[0];
    h1.setGuard(false);
    h1.resetGuard();
    const c1 = clickDecline(card1);
    await c1.p;
    out.t1_poll_window = {
      rejects: h1.rejects.length,
      method: h1.rejects.length ? h1.rejects[0].method : null,
      target: h1.rejects.length ? h1.rejects[0].body.target_user_id : null,
      guardCallsBeforePost: h1.rejects.length ? h1.rejects[0].guardCallsAtPost : -1,
      cardRemoved: card1.removed === true,
      lastToast: h1.toasts[h1.toasts.length - 1] || '',
      reloads: h1.getCalls.length
    };

    // T2: double tap sends one POST.
    const h2 = makeHarness({ requests: [[R1], []], rejects: [{ success: true }] });
    await h2.sandbox.loadConnectionRequests();
    const card2 = h2.containerEl.children[0];
    const c2 = clickDecline(card2);
    const c2b = clickDecline(card2);
    await Promise.all([c2.p, c2b.p]);
    out.t2_double_tap = { rejects: h2.rejects.length, reloads: h2.getCalls.length };

    // T3: in flight state is immediate and the response is awaited.
    const h3 = makeHarness({ requests: [[R1]], manualDeclines: true });
    await h3.sandbox.loadConnectionRequests();
    const card3 = h3.containerEl.children[0];
    const c3 = clickDecline(card3);
    await tick(0);
    out.t3_in_flight = {
      rejects: h3.rejects.length,
      declineDisabled: c3.btn.disabled === true,
      declineInFlight: c3.btn.dataset.inFlight === '1',
      acceptDisabled: card3.querySelector('.accept-btn').disabled === true,
      cardOpacity: card3.style.opacity,
      toastsBeforeResponse: h3.toasts.length,
      cardStillMounted: card3.isConnected === true
    };
    h3.pendingDeclines[0].resolve({ success: true, status: 'declined' });
    await c3.p;
    out.t3_after_success = {
      cardRemoved: card3.removed === true,
      lastToast: h3.toasts[h3.toasts.length - 1] || '',
      reloads: h3.getCalls.length
    };

    // T4: a failed POST keeps the card and reports the error.
    const h4 = makeHarness({ requests: [[R1]], rejects: [{ success: false, error: 'Server error (500)' }] });
    await h4.sandbox.loadConnectionRequests();
    const card4 = h4.containerEl.children[0];
    const c4 = clickDecline(card4);
    await c4.p;
    out.t4_failure = {
      rejects: h4.rejects.length,
      cardStillMounted: card4.isConnected === true,
      declineDisabled: c4.btn.disabled,
      declineInFlight: c4.btn.dataset.inFlight === undefined ? null : c4.btn.dataset.inFlight,
      acceptDisabled: card4.querySelector('.accept-btn').disabled,
      cardOpacity: card4.style.opacity,
      lastToast: h4.toasts[h4.toasts.length - 1] || '',
      claimedDeclined: h4.toasts.indexOf('Request declined.') >= 0,
      reloads: h4.getCalls.length
    };

    // T5: a stale request (already gone on the server) shows the reason and reconciles.
    const h5 = makeHarness({
      requests: [[R1], []],
      rejects: [{ success: false, code: 'NOT_PENDING', error: 'This request is no longer pending.' }]
    });
    await h5.sandbox.loadConnectionRequests();
    const card5 = h5.containerEl.children[0];
    const c5 = clickDecline(card5);
    await c5.p;
    out.t5_not_pending = {
      lastToast: h5.toasts[h5.toasts.length - 1] || '',
      claimedDeclined: h5.toasts.indexOf('Request declined.') >= 0,
      reloads: h5.getCalls.length,
      cardsLeft: h5.containerEl.children.length
    };

    // T6: a late response for another account must not touch the screen.
    const h6 = makeHarness({ requests: [[R1]], manualDeclines: true, account: 'u_a' });
    await h6.sandbox.loadConnectionRequests();
    const card6 = h6.containerEl.children[0];
    const c6 = clickDecline(card6);
    await tick(0);
    h6.setAccount('u_b');
    const toastsBefore6 = h6.toasts.length;
    h6.pendingDeclines[0].resolve({ success: true });
    await c6.p;
    await tick(0);
    out.t6_account_switch = {
      newToasts: h6.toasts.length - toastsBefore6,
      cardConnected: card6.isConnected === true
    };

    // T7: inline YOU row, success path.
    const h7 = makeHarness({ requests: [], rejects: [{ success: true }] });
    h7.sandbox.updatePendingRequestsUI(1, [R1]);
    const row7 = h7.inlineList.children[0];
    const btn7 = row7.querySelector('.inline-decline');
    await btn7._listeners.click({ stopPropagation() {}, currentTarget: btn7 });
    out.t7_inline_success = {
      rejects: h7.rejects.length,
      target: h7.rejects.length ? h7.rejects[0].body.target_user_id : null,
      rowRemoved: row7.removed === true,
      lastToast: h7.toasts[h7.toasts.length - 1] || '',
      youReloads: h7.youReloads()
    };

    // T8: inline YOU row, failure path.
    const h8 = makeHarness({ requests: [], rejects: [{ success: false, error: 'Server error (500)' }] });
    h8.sandbox.updatePendingRequestsUI(1, [R1]);
    const row8 = h8.inlineList.children[0];
    const btn8 = row8.querySelector('.inline-decline');
    await btn8._listeners.click({ stopPropagation() {}, currentTarget: btn8 });
    out.t8_inline_failure = {
      rejects: h8.rejects.length,
      rowStillMounted: row8.isConnected === true,
      buttonEnabled: btn8.disabled === false,
      rowOpacity: row8.style.opacity,
      lastToast: h8.toasts[h8.toasts.length - 1] || '',
      claimedDeclined: h8.toasts.indexOf('Request declined.') >= 0,
      youReloads: h8.youReloads()
    };

    // T9: profile flow, success path.
    const h9 = makeHarness({ requests: [], rejects: [{ success: true }], activePeerUserId: 'u_peer9' });
    await h9.sandbox.declinePeerConnection();
    out.t9_profile_success = {
      rejects: h9.rejects.length,
      target: h9.rejects.length ? h9.rejects[0].body.target_user_id : null,
      status: h9.sandbox.state.activePeerConnectionStatus,
      lastUi: h9.uiCalls[h9.uiCalls.length - 1],
      lastToast: h9.toasts[h9.toasts.length - 1] || ''
    };

    // T10: profile flow, failure path.
    const h10 = makeHarness({ requests: [], rejects: [{ success: false, error: 'Server error (500)' }], activePeerUserId: 'u_peer10' });
    await h10.sandbox.declinePeerConnection();
    out.t10_profile_failure = {
      rejects: h10.rejects.length,
      status: h10.sandbox.state.activePeerConnectionStatus,
      lastUi: h10.uiCalls[h10.uiCalls.length - 1],
      lastToast: h10.toasts[h10.toasts.length - 1] || '',
      claimedDeclined: h10.toasts.indexOf('Connection request declined.') >= 0
    };

    // T11: profile flow sends one POST while in flight.
    const h11 = makeHarness({ requests: [], manualDeclines: true, activePeerUserId: 'u_peer11' });
    const p11a = h11.sandbox.declinePeerConnection();
    const p11b = h11.sandbox.declinePeerConnection();
    await tick(0);
    h11.pendingDeclines[0].resolve({ success: true });
    await Promise.all([p11a, p11b]);
    out.t11_profile_double = { rejects: h11.rejects.length };

    // Static checks on the delivered source.
    const cardSlice = slice("item.querySelector('.decline-btn').addEventListener('click'", 'container.appendChild(item);');
    const peerSlice = PEER;
    out.static = {
      cardWithoutLoadGuard: cardSlice.indexOf('_isScopedAsyncRequestCurrent') < 0,
      cardChecksSuccess: cardSlice.indexOf('declineRes.success') >= 0 || cardSlice.indexOf('.success') >= 0,
      acceptStillGuardedByLoader: /if \(!_isScopedAsyncRequestCurrent\(reqCtx\)\) return;/.test(LOADER),
      acceptHandlerStillPosts: /apiRequest\('\/api\/friend\/accept'/.test(LOADER),
      peerAwaitsBeforeUi: peerSlice.indexOf("apiRequest('/api/friend/reject'") < peerSlice.indexOf("showToast('Connection request declined.')"),
      inlineChecksSuccess: slice("row.querySelector('.inline-decline').addEventListener", 'inlineList.appendChild(row);').indexOf('res && res.success') >= 0
    };
  } catch (e) {
    out.fatal = 'exception: ' + (e && e.stack ? e.stack : e);
  }
  console.log(JSON.stringify(out));
})();
"""


def _read(name):
    with open(os.path.join(PROJECT_DIR, name), "r", encoding="utf-8") as f:
        return f.read()


class DeclineUiBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = _read("app_core.js")
        tmpdir = tempfile.mkdtemp(prefix="kindid_decline_ui_")
        js_path = os.path.join(tmpdir, "harness.js")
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


class TestDeclineCard(DeclineUiBase):
    def test_01_tap_during_polling_window_still_posts(self):
        t = self.out["t1_poll_window"]
        self.assertEqual(t["rejects"], 1, "a stale list refresh must not swallow the tap")
        self.assertEqual(t["method"], "POST")
        self.assertEqual(t["target"], "u_req1")
        self.assertEqual(t["guardCallsBeforePost"], 0,
                         "the load-generation guard must not gate the decline POST")

    def test_02_card_removed_only_with_confirmation(self):
        t = self.out["t1_poll_window"]
        self.assertTrue(t["cardRemoved"])
        self.assertEqual(t["lastToast"], "Request declined.")
        self.assertEqual(t["reloads"], 2, "one initial load plus one reconcile")

    def test_03_exactly_one_post_per_tap(self):
        t = self.out["t2_double_tap"]
        self.assertEqual(t["rejects"], 1, "a double tap must not send two POSTs")
        self.assertEqual(t["reloads"], 2)

    def test_04_in_flight_state_is_immediate(self):
        t = self.out["t3_in_flight"]
        self.assertEqual(t["rejects"], 1)
        self.assertTrue(t["declineDisabled"], "the decline button must disable at once")
        self.assertTrue(t["declineInFlight"])
        self.assertTrue(t["acceptDisabled"], "accept must be blocked while declining")
        self.assertEqual(t["cardOpacity"], "0.5")
        self.assertEqual(t["toastsBeforeResponse"], 0,
                         "no toast may claim success before the backend answers")
        self.assertTrue(t["cardStillMounted"])

    def test_05_success_removes_the_card(self):
        t = self.out["t3_after_success"]
        self.assertTrue(t["cardRemoved"])
        self.assertEqual(t["lastToast"], "Request declined.")

    def test_06_failure_keeps_the_card_and_shows_the_error(self):
        t = self.out["t4_failure"]
        self.assertEqual(t["rejects"], 1)
        self.assertTrue(t["cardStillMounted"], "a failed decline must keep the request visible")
        self.assertFalse(t["declineDisabled"], "the button must be usable again")
        self.assertIsNone(t["declineInFlight"], "the in-flight flag must be cleared")
        self.assertFalse(t["acceptDisabled"])
        self.assertEqual(t["cardOpacity"], "", "the card must not stay dimmed")
        self.assertIn("Server error (500)", t["lastToast"])
        self.assertFalse(t["claimedDeclined"], "a failure must not claim the request was declined")
        self.assertEqual(t["reloads"], 1, "a failed decline must not reload the list")

    def test_07_stale_request_reports_the_reason_and_reconciles(self):
        t = self.out["t5_not_pending"]
        self.assertIn("no longer pending", t["lastToast"])
        self.assertFalse(t["claimedDeclined"])
        self.assertEqual(t["reloads"], 2)

    def test_08_late_response_for_another_account_is_ignored(self):
        t = self.out["t6_account_switch"]
        self.assertEqual(t["newToasts"], 0, "no toast may leak across accounts")
        self.assertTrue(t["cardConnected"])


class TestInlineAndProfileDecline(DeclineUiBase):
    def test_10_inline_row_removed_after_confirmation(self):
        t = self.out["t7_inline_success"]
        self.assertEqual(t["rejects"], 1)
        self.assertEqual(t["target"], "u_req1")
        self.assertTrue(t["rowRemoved"])
        self.assertEqual(t["lastToast"], "Request declined.")
        self.assertEqual(t["youReloads"], 1)

    def test_11_inline_row_failure_keeps_the_row(self):
        t = self.out["t8_inline_failure"]
        self.assertEqual(t["rejects"], 1)
        self.assertTrue(t["rowStillMounted"])
        self.assertTrue(t["buttonEnabled"])
        self.assertEqual(t["rowOpacity"], "")
        self.assertIn("Server error (500)", t["lastToast"])
        self.assertFalse(t["claimedDeclined"])
        self.assertEqual(t["youReloads"], 0, "a failed decline must not reload the YOU screen")

    def test_12_profile_decline_updates_ui_after_confirmation(self):
        t = self.out["t9_profile_success"]
        self.assertEqual(t["rejects"], 1)
        self.assertEqual(t["target"], "u_peer9")
        self.assertEqual(t["status"], "none")
        self.assertEqual(t["lastUi"], "none")
        self.assertEqual(t["lastToast"], "Connection request declined.")

    def test_13_profile_decline_failure_keeps_pending_state(self):
        t = self.out["t10_profile_failure"]
        self.assertEqual(t["rejects"], 1)
        self.assertEqual(t["status"], "pending_received",
                         "a failed decline must not clear the pending state")
        self.assertEqual(t["lastUi"], "pending_received")
        self.assertIn("Server error (500)", t["lastToast"])
        self.assertFalse(t["claimedDeclined"])

    def test_14_profile_decline_sends_one_post(self):
        self.assertEqual(self.out["t11_profile_double"]["rejects"], 1)


class TestDeclineSourceShape(DeclineUiBase):
    def test_20_card_decline_has_no_load_guard_and_checks_success(self):
        s = self.out["static"]
        self.assertTrue(s["cardWithoutLoadGuard"],
                        "the click-time load-generation guard must be gone")
        self.assertTrue(s["cardChecksSuccess"])
        self.assertTrue(s["inlineChecksSuccess"])

    def test_21_accept_path_is_unchanged(self):
        s = self.out["static"]
        self.assertTrue(s["acceptStillGuardedByLoader"])
        self.assertTrue(s["acceptHandlerStillPosts"])

    def test_22_profile_decline_waits_for_the_backend(self):
        self.assertTrue(self.out["static"]["peerAwaitsBeforeUi"],
                        "the UI must not report a decline before the backend confirms")


if __name__ == "__main__":
    unittest.main(verbosity=2)
