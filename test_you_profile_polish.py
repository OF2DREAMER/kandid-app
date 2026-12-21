#!/usr/bin/env python3
"""Regression tests for YOU (Own Profile) UI, copy, counts, and Settings Share."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import HTTPServer

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("JWT_SECRET", "test-you-profile-polish-secret-0123456789abcdef")

import server  # noqa: E402


def _read(name):
    with open(os.path.join(PROJECT_ROOT, name), encoding="utf-8") as fh:
        return fh.read()


class YouProfileBackendTests(unittest.TestCase):
    def setUp(self):
        self._orig_db = server.DB_FILE
        self._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self._tmp.close()
        server.DB_FILE = self._tmp.name
        server.init_db()

        conn = sqlite3.connect(self._tmp.name)
        now_iso = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """INSERT INTO users (id, email, handle, name, password_hash, salt, campus, location_city,
                                  is_onboarded, onboarding_status, account_status, created_at)
               VALUES ('u_main', 'main@test.local', 'sarebaj', 'sarebaj', 'h', 's',
                       'North City Community', 'Supaul, Bihar', 1, 'active', 'active', ?)""",
            (now_iso,),
        )
        for uid, handle in [("u_p1", "p1"), ("u_p2", "p2"), ("u_pend", "pend")]:
            conn.execute(
                """INSERT INTO users (id, email, handle, name, password_hash, salt, is_onboarded, onboarding_status, account_status, created_at)
                   VALUES (?, ?, ?, ?, 'h', 's', 1, 'active', 'active', ?)""",
                (uid, f"{handle}@test.local", handle, handle, now_iso),
            )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, expires_at) VALUES ('s_main', 'u_main', 'tok_main', ?)",
            ((datetime.now(timezone.utc) + timedelta(days=7)).isoformat(),),
        )
        # Accepted connection 1 (bidirectional duplicate rows -> should count as 1)
        conn.execute("INSERT INTO friendships (id, user_id, friend_id, status) VALUES ('f1', 'u_main', 'u_p1', 'accepted')")
        conn.execute("INSERT INTO friendships (id, user_id, friend_id, status) VALUES ('f2', 'u_p1', 'u_main', 'accepted')")
        # Accepted connection 2 (single directional row -> should count as 1, total = 2)
        conn.execute("INSERT INTO friendships (id, user_id, friend_id, status) VALUES ('f3', 'u_p2', 'u_main', 'connected')")
        # Pending inbound request -> excluded from connections_count, included in pending_requests_count
        conn.execute("INSERT INTO friendships (id, user_id, friend_id, status) VALUES ('f4', 'u_pend', 'u_main', 'pending')")

        one_day_ago = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
        conn.execute(
            """INSERT INTO posts (id, user_id, author_name, author_handle, campus, main_img, pip_img,
                                  caption, circle, location_city, is_private, created_at)
               VALUES ('post_1day', 'u_main', 'sarebaj', 'sarebaj', 'Near Quad · North City Community',
                       '/uploads/main1.jpg', '/uploads/pip1.jpg', 'Real shot', 'foryou',
                       'Supaul, Bihar', 0, ?)""",
            (one_day_ago,),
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
        if os.path.exists(self._tmp.name):
            os.unlink(self._tmp.name)

    def _get_json(self, path):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self._port}{path}",
            headers={"Authorization": "Bearer tok_main"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_01_format_time_ago_singular_day(self):
        one_day = (datetime.now(timezone.utc) - timedelta(hours=28)).isoformat()
        two_days = (datetime.now(timezone.utc) - timedelta(hours=54)).isoformat()
        self.assertEqual(server.format_time_ago(one_day), "1 DAY AGO")
        self.assertEqual(server.format_time_ago(two_days), "2 DAYS AGO")

    def test_02_me_returns_deduped_connections_count_and_one_day_moment(self):
        status, me_data = self._get_json("/api/me")
        self.assertEqual(status, 200)
        self.assertTrue(me_data.get("success"))
        u = me_data["user"]
        self.assertEqual(u["connections_count"], 2)
        self.assertEqual(u["pending_requests_count"], 1)

        status_m, moments_data = self._get_json("/api/me/moments")
        self.assertEqual(status_m, 200)
        moments = moments_data["moments"]
        self.assertEqual(len(moments), 1)
        self.assertEqual(moments[0]["timeAgo"], "1 DAY AGO")
        self.assertEqual(moments[0]["pipImg"], "/uploads/pip1.jpg")
        self.assertEqual(moments[0]["locationCity"], "Supaul, Bihar")


class YouProfileMarkupAndCssTests(unittest.TestCase):
    def test_01_index_html_structure(self):
        html = _read("index.html")
        start = html.index('id="screen-you"')
        peer_start = html.index('id="screen-peer-profile"')
        you_html = html[start:peer_start]

        # Cover height preserved and no duplicate Edit Cover button
        self.assertIn('id="youCoverContainer"', you_html)
        self.assertIn("h-[120px]", you_html)
        self.assertNotIn("Edit Cover", you_html)

        # Profile header has Share, Edit Profile, and Settings (no stats pills)
        self.assertIn('id="youShareProfileBtn"', you_html)
        self.assertIn('aria-label="Share Profile"', you_html)
        self.assertIn('onclick="shareUserProfile()"', you_html)
        self.assertIn('aria-label="Edit Profile"', you_html)
        self.assertIn('id="youSettingsBtn"', you_html)

        # Clean YOUR JOURNAL card
        self.assertNotIn('id="youJournalCardBg"', you_html)
        self.assertIn('id="youJournalCountLabel"', you_html)
        self.assertIn("Real moments, kept just as they happened.", you_html)
        self.assertIn('class="you-journal-strip" role="list" aria-label="Journal moment previews" id="youJournalThumbnailsStrip"', you_html)

        # Recent Moments uses outer px-5 wrapper so 2 fitted cards align flush with sections
        self.assertIn('<div class="px-5 mt-3">\n                <section class="flex gap-2.5 overflow-x-auto no-scrollbar" id="youMomentsGrid"', you_html)

        # Dock bottom clearance in YOUR WORLD
        self.assertIn('<section class="px-5 mt-6 pb-28" aria-labelledby="your-world-heading">', you_html)

        # Settings no longer duplicates Share Profile, fake toggles, or dev jargon
        settings_start = html.index('id="screen-settings"')
        settings_end = html.index('id="screen-empty-search"')
        settings_html = html[settings_start:settings_end]
        self.assertNotIn('id="settingsShareProfileBtn"', settings_html)
        self.assertNotIn('PBKDF2 hashed', settings_html)
        self.assertNotIn('V2 LOCKED', settings_html)
        self.assertNotIn('toggleTrack_', settings_html)
        self.assertIn('PRIVACY &amp; DATA', settings_html)
        self.assertIn('onclick="downloadUserData()"', settings_html)

    def test_02_style_css_and_tailwind_coverage(self):
        css = _read("style.css")
        tw = _read("tailwind.compiled.css")
        for selector in (
            ".you-journal-title",
            ".you-journal-strip",
            ".you-journal-tile",
            ".you-journal-tile-more",
            ".you-journal-empty",
            ".you-moment-card",
            ".you-moment-pip",
            ".you-journal-pip",
            ".you-moment-fallback",
        ):
            self.assertIn(selector, css)

        for tw_cls in (".mt-3\\.5{", ".mt-1\\.5{", ".pb-28{", ".text-amber-300{", ".bg-amber-500\\/10{", ".border-amber-500\\/30{"):
            self.assertIn(tw_cls, tw)


class YouProfileFrontendBehaviorTests(unittest.TestCase):
    def test_01_shipped_js_behavior(self):
        node_script = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync('app_core.js', 'utf8');

function slice(start, end) {
  const s = src.indexOf(start);
  const e = src.indexOf(end, s);
  if (s === -1 || e === -1) throw new Error('Slice missing: ' + start);
  return src.slice(s, e + end.length);
}

function makeEl(tag) {
  const el = {
    tagName: String(tag || 'div').toUpperCase(),
    id: '',
    className: '',
    textContent: '',
    title: '',
    value: '',
    src: '',
    type: '',
    style: {},
    dataset: {},
    attrs: {},
    children: [],
    _html: '',
    classList: {
      _set: new Set(['text-gray-400']),
      add(c) { this._set.add(c); },
      remove(c) { this._set.delete(c); },
      contains(c) { return this._set.has(c); }
    },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    removeAttribute(k) { delete this.attrs[k]; },
    addEventListener(evt, fn) { this['on' + evt] = fn; },
    appendChild(child) { this.children.push(child); return child; }
  };
  Object.defineProperty(el, 'innerHTML', {
    get() { return this._html; },
    set(v) { this._html = String(v); this.children = []; }
  });
  return el;
}

const byId = {};
[
  'youProfileAvatar', 'youProfileInitials', 'youProfileName', 'youProfileUsername',
  'youProfileCampus', 'youProfileBio', 'youStreakVal', 'youMomentsCountVal',
  'youMemoriesCountVal', 'youCoverImg', 'youProfileCampusName', 'youProfileCampusCity',
  'youProfileCampusRow', 'youProfileCampusCityRow', 'youProfileLocationRow',
  'youWorldPeopleDesc', 'youWorldCommunitiesDesc', 'modalEditName', 'modalEditBio',
  'modalEditCampus', 'modalEditCity', 'youJournalThumbnailsStrip', 'youJournalCountLabel',
  'youMomentsGrid', 'youMomentsHorizontalContainer', 'youUnreadBadge', 'youPeopleBadge',
  'youPeopleDot', 'youInlinePendingRequests', 'youInlinePendingRequestsList'
].forEach(id => {
  const e = makeEl('div');
  e.id = id;
  byId[id] = e;
});

const openedDetails = [];
let archiveOpened = 0;
const toasts = [];
const clipboardWrites = [];
let shareCalls = [];
let shareMode = 'native';

const ctx = {
  window: { location: { origin: 'https://kindid.in' } },
  navigator: {
    share(payload) {
      shareCalls.push(payload);
      if (shareMode === 'abort') return Promise.reject({ name: 'AbortError' });
      if (shareMode === 'reject') return Promise.reject(new Error('denied'));
      return Promise.resolve();
    },
    clipboard: {
      writeText(t) { clipboardWrites.push(t); return Promise.resolve(); }
    }
  },
  document: {
    getElementById: (id) => byId[id] || null,
    createElement: (tag) => makeEl(tag)
  },
  state: {
    currentUser: null,
    myMoments: [],
    pendingRequestsCount: 0,
    _activeFeedSessionOwnerKey: 'user:u1'
  },
  showToast: (msg) => toasts.push(msg),
  switchScreenView: () => {},
  openMomentDetail: (m) => openedDetails.push(m.id),
  openMemoryArchive: () => { archiveOpened += 1; },
  apiRequest: async (url) => global.__nextApiResponse,
  _beginScopedAsyncRequest: () => ({ id: 1 }),
  _isScopedAsyncRequestCurrent: () => true,
  console,
  Math, Number, String, Array, Object, Date, isFinite
};

const code = [
  slice('function escapeHtml(str) {', 'function _isUsableAvatarUrl(url)').replace(/function _isUsableAvatarUrl\(url\)$/, ''),
  slice('function formatTimeAgoClean(createdStr) {', 'window.parseMomentTimestamp = parseMomentTimestamp;'),
  slice('function formatFeedCardTime(createdStr) {', 'window.formatFeedCardTime = formatFeedCardTime;'),
  slice('function cleanProfileText(value) {', 'window.cleanProfileText = cleanProfileText;'),
  slice('function applyUserToYouScreen(u) {', 'window.applyUserToYouScreen = applyUserToYouScreen;'),
  slice('async function loadYouJournalThumbnails() {', 'window.loadYouJournalThumbnails = loadYouJournalThumbnails;'),
  slice('async function loadMyMoments() {', 'function openMomentDetail(m) {').replace(/function openMomentDetail\(m\) \{$/, ''),
  slice('window.closeSettings = function() {', 'window.shareUserProfile = shareUserProfile;'),
  slice('function updatePendingRequestsUI(count, reqs) {', 'window.updatePendingRequestsUI = updatePendingRequestsUI;')
].join('\n');

vm.createContext(ctx);
vm.runInContext(code, ctx);

(async () => {
  // 1. Connections count preserved across applyUserToYouScreen + updatePendingRequestsUI(0), and connections_from alone never triggers "1 connection"
  ctx.state.currentUser = {
    id: 'u1', name: 'sarebaj', handle: 'mdsarebaj',
    campus: 'North City Community', location_city: 'Supaul, Bihar',
    bio: 'Capturing ordinary days.',
    connections_from: 'everyone',
    connections_count: 0,
    pending_requests_count: 0
  };
  ctx.applyUserToYouScreen(ctx.state.currentUser);
  assert.strictEqual(byId.youWorldPeopleDesc.textContent, 'People who matter.');

  ctx.state.currentUser.connections_count = 6;
  ctx.applyUserToYouScreen(ctx.state.currentUser);
  assert.strictEqual(byId.youWorldPeopleDesc.textContent, '6 connections');
  ctx.updatePendingRequestsUI(0);
  assert.strictEqual(byId.youWorldPeopleDesc.textContent, '6 connections', 'updatePendingRequestsUI(0) must preserve connection count');
  ctx.updatePendingRequestsUI(2);
  assert.strictEqual(byId.youWorldPeopleDesc.textContent, '6 connections · 2 pending');
  assert.ok(byId.youWorldPeopleDesc.classList.contains('text-amber-400'));

  // 2. Journal thumbnail counts: 0 -> empty + CTA; 5 -> 5 tiles (no +1); 9 -> 4 tiles + "+5"
  global.__nextApiResponse = { success: true, memories: [] };
  await ctx.loadYouJournalThumbnails();
  assert.strictEqual(byId.youJournalCountLabel.style.display, 'none');
  assert.ok(byId.youJournalThumbnailsStrip.innerHTML.includes('you-journal-empty'));

  const five = Array.from({ length: 5 }, (_, i) => ({ id: 'm' + i, main_img: '/img/' + i + '.jpg' }));
  global.__nextApiResponse = { success: true, memories: five };
  await ctx.loadYouJournalThumbnails();
  assert.strictEqual(byId.youJournalCountLabel.textContent, '5 moments');
  assert.strictEqual(byId.youJournalThumbnailsStrip.children.length, 5);
  assert.ok(!byId.youJournalThumbnailsStrip.children[4].textContent.includes('+1'));

  const nine = Array.from({ length: 9 }, (_, i) => ({
    id: 'n' + i,
    main_img: i === 0 ? 'javascript:alert(1)' : '/img/' + i + '.jpg',
    pip_img: i === 1 ? '/pip/1.jpg' : ''
  }));
  global.__nextApiResponse = { success: true, memories: nine };
  await ctx.loadYouJournalThumbnails();
  assert.strictEqual(byId.youJournalCountLabel.textContent, '9 moments');
  assert.strictEqual(byId.youJournalThumbnailsStrip.children.length, 5);
  assert.strictEqual(byId.youJournalThumbnailsStrip.children[4].textContent, '+5');
  assert.ok(!byId.youJournalThumbnailsStrip.children[0].innerHTML.includes('javascript:'));
  assert.ok(byId.youJournalThumbnailsStrip.children[0].innerHTML.includes('you-moment-fallback'));
  assert.ok(byId.youJournalThumbnailsStrip.children[1].innerHTML.includes('you-journal-pip'));
  // Tapping thumbnail opens specific moment; tapping +5 opens archive
  byId.youJournalThumbnailsStrip.children[1].onclick();
  assert.deepStrictEqual(openedDetails, ['n1']);
  byId.youJournalThumbnailsStrip.children[4].onclick();
  assert.strictEqual(archiveOpened, 1);

  // 3. Recent moments grid: "1 DAYS AGO" fixed, "Near Quad · " stripped, PiP & fallback rendered, empty CTA rendered
  global.__nextApiResponse = { success: true, moments: [] };
  await ctx.loadMyMoments();
  assert.ok(byId.youMomentsGrid.innerHTML.includes('NO MOMENTS CAPTURED YET'));
  assert.ok(byId.youMomentsGrid.innerHTML.includes('openCameraStudio'));

  const yesterdayIso = new Date(Date.now() - 30 * 3600 * 1000).toISOString();
  global.__nextApiResponse = {
    success: true,
    moments: [
      { id: 'r1', main_img: '', pip_img: '/pip/a.jpg', campus: 'Near Quad · North City Community', timeAgo: '1 DAYS AGO' },
      { id: 'r2', main_img: '/img/ok.jpg', pipUrl: '/pip/b.jpg', campus: 'Near Quad · North City Community', locationCity: 'Supaul, Bihar', createdAt: yesterdayIso }
    ]
  };
  await ctx.loadMyMoments();
  assert.strictEqual(byId.youMomentsGrid.children.length, 2);
  const c0 = byId.youMomentsGrid.children[0];
  const c1 = byId.youMomentsGrid.children[1];
  assert.strictEqual(c0.className, 'you-moment-card group');
  assert.ok(c0.innerHTML.includes('1 DAY AGO') && !c0.innerHTML.includes('1 DAYS AGO'));
  assert.ok(c0.innerHTML.includes('North City Community') && !c0.innerHTML.includes('Near Quad'));
  assert.ok(c0.innerHTML.includes('you-moment-fallback'));
  assert.ok(c0.innerHTML.includes('you-moment-pip'));
  assert.ok(c1.innerHTML.includes('1 DAY AGO') && !c1.innerHTML.includes('1 DAYS AGO'));
  assert.ok(c1.innerHTML.includes('Supaul, Bihar'));
  assert.ok(c1.innerHTML.includes('onerror='));
  assert.ok(c1.innerHTML.includes('you-moment-pip'));

  // 4. Compact formatter backwards compatibility with "1 DAYS AGO"
  assert.strictEqual(ctx.formatFeedCardTime(yesterdayIso), '1d ago');

  // 5. Settings -> shareUserProfile works via Web Share and Clipboard fallback without AbortError fallback noise
  ctx.shareUserProfile();
  assert.strictEqual(shareCalls.length, 1);
  assert.ok(shareCalls[0].text.includes('@mdsarebaj'));

  shareMode = 'abort';
  ctx.shareUserProfile();
  await Promise.resolve();
  assert.strictEqual(clipboardWrites.length, 0, 'AbortError should not trigger fallback copy');

  shareMode = 'reject';
  ctx.shareUserProfile();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(clipboardWrites.length, 1);
  assert.ok(clipboardWrites[0].includes('@mdsarebaj'));
  assert.ok(clipboardWrites[0].includes('https://kindid.in'));

  console.log('ALL FRONTEND YOU PROFILE CHECKS PASSED');
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""
        proc = subprocess.run(
            ["node", "-e", node_script],
            cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        self.assertIn("ALL FRONTEND YOU PROFILE CHECKS PASSED", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
