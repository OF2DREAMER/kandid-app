#!/usr/bin/env python3
"""Connection request cards must show no campus or Community affiliation.

The request card used to print ``@handle · <users.campus>`` and invented
"North City University" when campus was empty. Campus is free-text profile
data; it is not proof of an active Community membership.

These tests run the real ``loadConnectionRequests()`` from app_core.js in a
Node VM with a fake DOM. No server, no database, no network, no production.
"""

import json
import os
import re
import subprocess
import tempfile
import unittest

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))

HARNESS = r"""
const fs = require('fs');
const vm = require('vm');

const src = fs.readFileSync(process.argv[2], 'utf8');
const out = { fatal: null, cards: [], html: '' };

function slice(from, to) {
  const i = src.indexOf(from);
  if (i < 0) { out.fatal = 'missing start marker: ' + from; return ''; }
  const j = src.indexOf(to, i);
  if (j < 0) { out.fatal = 'missing end marker: ' + to; return ''; }
  return src.slice(i, j + to.length);
}

const ESC = (src.match(/function escapeHtml\(str\) \{[\s\S]*?\n\}/) || [])[0];
const AVATAR = slice('function _isUsableAvatarUrl(url) {', 'window.buildAvatarMarkup = buildAvatarMarkup;');
const LOADER = slice('var _acceptInFlightUserIds = {};', 'window.loadConnectionRequests = loadConnectionRequests;');
const GET_UID = slice('function getActiveUserId() {', 'window.getActiveUserId = getActiveUserId;');

function makeEl(tag) {
  const el = {
    tagName: String(tag || 'div').toUpperCase(),
    style: {}, dataset: {}, disabled: false, isConnected: true,
    children: [], _html: '',
    appendChild(c) { this.children.push(c); return c; },
    remove() { this.isConnected = false; },
    querySelector(sel) {
      if (!this._q) this._q = {};
      if (!this._q[sel]) this._q[sel] = makeEl('button');
      return this._q[sel];
    },
    addEventListener() {}
  };
  Object.defineProperty(el, 'innerHTML', {
    get() { return this._html; },
    set(v) {
      this._html = String(v);
      if (this._html === '') {
        this.children.forEach(function(c) { c.isConnected = false; });
        this.children = [];
      }
    }
  });
  return el;
}

const containerEl = makeEl('div');
const sectionEl = makeEl('div');
const headerEl = makeEl('div');
const badgeEl = makeEl('div');

const REQUESTS = [
  {
    id: 'u_salena',
    name: 'Salena',
    handle: 'salena',
    campus: 'North City University',
    avatar_url: '',
    avatar_letter: 'S',
    time_ago: '2h',
    communities: [{ name: 'North City University' }, { name: 'Delhi Photographers' }]
  },
  {
    id: 'u_plain',
    name: 'Plain User',
    handle: 'plainuser',
    campus: '',
    avatar_url: '',
    avatar_letter: 'P',
    time_ago: '1h',
    communities: [{ name: 'Delhi Photographers' }]
  }
];

const sandbox = {
  state: { pendingRequestsCount: 2, activeScreen: 'notifications', currentUser: { id: 'u_me' } },
  localStorage: { _d: {}, setItem(k, v) { this._d[k] = String(v); }, getItem(k) { return this._d[k] || null; }, removeItem(k) { delete this._d[k]; } },
  console,
  showToast: () => {},
  playTactileFeedback: () => {},
  openUserProfile: () => {},
  updatePendingRequestsUI: () => {},
  _beginScopedAsyncRequest: () => ({ bucket: 'scoped', channel: 'connectionRequests' }),
  _isScopedAsyncRequestCurrent: () => true,
  apiRequest: async () => ({ success: true, requests: REQUESTS }),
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
vm.runInContext(ESC + '\n' + AVATAR + '\n' + GET_UID + '\n' + LOADER, sandbox);

(async () => {
  await sandbox.loadConnectionRequests();
  out.cards = containerEl.children.map(c => c.innerHTML);
  out.html = out.cards.join('\n');
  process.stdout.write(JSON.stringify(out));
})().catch(e => {
  out.fatal = String(e && e.stack || e);
  process.stdout.write(JSON.stringify(out));
});
"""


class RequestCardAffiliationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(PROJECT_DIR, "app_core.js"), "r", encoding="utf-8") as f:
            cls.src = f.read()
        cls._tmpdir = tempfile.mkdtemp(prefix="kindid_request_card_")
        js_path = os.path.join(cls._tmpdir, "harness.js")
        with open(js_path, "w", encoding="utf-8") as f:
            f.write(HARNESS)
        proc = subprocess.run(
            ["node", js_path, os.path.join(PROJECT_DIR, "app_core.js")],
            capture_output=True, text=True, timeout=120,
        )
        if proc.returncode != 0:
            raise AssertionError("node harness failed: %s\n%s" % (proc.stderr[-2000:], proc.stdout[-2000:]))
        cls.out = json.loads(proc.stdout.strip().splitlines()[-1])
        if cls.out.get("fatal"):
            raise AssertionError("harness fatal: %s" % cls.out["fatal"])

    def test_01_campus_never_rendered(self):
        self.assertEqual(len(self.out["cards"]), 2)
        self.assertNotIn("North City", self.out["html"])
        self.assertNotIn("north city", self.out["html"].lower())

    def test_02_community_names_never_rendered(self):
        self.assertNotIn("Delhi Photographers", self.out["html"])
        for card in self.out["cards"]:
            self.assertNotIn("communit", card.lower(),
                             "no community wording or membership may appear on the card")

    def test_03_empty_campus_gets_no_fabricated_fallback(self):
        second = self.out["cards"][1]
        self.assertNotIn("North City", second)
        self.assertNotIn("campus", second.lower())
        self.assertIn("@PLAINUSER", second)

    def test_04_card_keeps_identity_and_actions(self):
        first = self.out["cards"][0]
        self.assertIn("SALENA", first)
        self.assertIn("@SALENA", first)
        self.assertIn("accept-btn", first)
        self.assertIn("decline-btn", first)
        self.assertIn(">ACCEPT<", first)

    def test_05_avatar_fallback_unchanged(self):
        first = self.out["cards"][0]
        self.assertIn('data-avatar-fallback="1"', first)
        self.assertIn(">S<", first)
        self.assertNotIn("<img", first)

    def test_06_loader_no_longer_reads_campus(self):
        start = self.src.index("async function loadConnectionRequests() {")
        end = self.src.index("window.loadConnectionRequests = loadConnectionRequests;")
        loader = self.src[start:end]
        self.assertNotIn("r.campus", loader)
        self.assertNotIn("North City University", loader)


if __name__ == "__main__":
    unittest.main(verbosity=2)
