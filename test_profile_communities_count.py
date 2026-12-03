#!/usr/bin/env python3
"""
Regression test suite for Profile Communities count accuracy.

Exercises the real HTTP endpoints in server.py (/api/me, /api/user/profile,
/api/community/my, /api/community/join, /api/community/create,
/api/community/discover, /api/community/recommendations, /api/onboarding/complete,
/api/register, /api/user/shared-context) against an isolated temporary SQLite
database AND runs the real frontend Profile/Community/Onboarding handlers from
app_core.js in Node VM against those HTTP payloads.
"""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer

PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, PROJECT_DIR)

import server  # noqa: E402

_ORIG_DB_FILE = server.DB_FILE
_ORIG_DATABASE_URL = server.DATABASE_URL


def _restore_server_globals():
    server.DB_FILE = _ORIG_DB_FILE
    server.DATABASE_URL = _ORIG_DATABASE_URL


class ProfileCommunitiesCountTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="kandid_prof_comm_cnt_")
        cls.addClassCleanup(shutil.rmtree, cls.tmpdir, ignore_errors=True)
        cls.addClassCleanup(_restore_server_globals)

        server.DATABASE_URL = ""
        server.DB_FILE = os.path.join(cls.tmpdir, "test.db")
        server.init_db()

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.KandidHandler)
        cls.base_url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.addClassCleanup(cls.httpd.server_close)
        cls.addClassCleanup(cls.httpd.shutdown)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @staticmethod
    def _db():
        conn = sqlite3.connect(server.DB_FILE, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _req(self, path, method="GET", token=None, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            return exc.code, (json.loads(raw) if raw else {})

    def _seed_onboarding_session(self, sid, email, subject, handle="", campus_name="", campus_id=""):
        conn = self._db()
        expires = (datetime.now() + timedelta(hours=24)).isoformat()
        conn.execute(
            """INSERT INTO onboarding_sessions
                   (id, provider, provider_subject, email, google_name, google_avatar,
                    step, chosen_handle, chosen_campus_id, chosen_campus_name, chosen_city, expires_at)
               VALUES (?, 'google', ?, ?, 'Test User', '', 2, ?, ?, ?, 'Bengaluru', ?)""",
            (sid, subject, email, handle, campus_id, campus_name, expires),
        )
        conn.commit()
        conn.close()

    def _seed_user(self, uid, handle, campus="North City University", is_creator=0):
        conn = self._db()
        tok = f"tok_{uid}_{handle}"
        expires = (datetime.now() + timedelta(days=30)).isoformat()
        conn.execute(
            """INSERT INTO users
                   (id, email, handle, name, password_hash, salt, campus, location_city,
                    is_onboarded, onboarding_status, account_status, is_creator)
               VALUES (?, ?, ?, ?, 'h', 's', ?, 'Bengaluru', 1, 'active', 'active', ?)""",
            (uid, f"{handle}@example.test", handle, f"Name {handle}", campus, is_creator),
        )
        conn.execute(
            "INSERT INTO sessions (id, user_id, token, expires_at) VALUES (?, ?, ?, ?)",
            (f"sess_{uid}", uid, tok, expires),
        )
        conn.commit()
        conn.close()
        return tok

    def _render_profile_card_text(self, user_payload):
        node_script = r"""
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const src = fs.readFileSync(path.join(process.cwd(), 'app_core.js'), 'utf8');
function sliceBetween(a, b) {
  const s = src.indexOf(a);
  const e = src.indexOf(b, s);
  if (s === -1 || e === -1) throw new Error('Missing slice: ' + a);
  return src.slice(s, e);
}
const ids = {};
const idsList = [
  'youProfileAvatar', 'youProfileInitials', 'youProfileName', 'youProfileUsername',
  'youProfileCampus', 'youProfileBio', 'youStreakVal', 'youMomentsCountVal',
  'youMemoriesCountVal', 'youCoverImg', 'youProfileCampusName', 'youProfileCampusCity',
  'youProfileCampusRow', 'youProfileCampusCityRow', 'youProfileLocationRow',
  'youWorldPeopleDesc', 'youWorldCommunitiesDesc', 'modalEditName', 'modalEditBio',
  'modalEditCampus', 'modalEditCity'
];
for (const id of idsList) {
  ids[id] = { id, textContent: 'Where you belong.', value: '', title: '', style: {}, removeAttribute() {} };
}
const doc = { getElementById: (id) => ids[id] || null };
const ctx = {
  window: {},
  document: doc,
  state: { currentUser: null, myMoments: [] },
  console
};
const code = [
  sliceBetween('function cleanProfileText(value) {', 'window.cleanProfileText = cleanProfileText;'),
  sliceBetween('function applyUserToYouScreen(u) {', 'window.applyUserToYouScreen = applyUserToYouScreen;'),
  'return { applyUserToYouScreen, descEl: document.getElementById("youWorldCommunitiesDesc") };'
].join('\n');
vm.createContext(ctx);
const mod = vm.runInContext('(function(){\n' + code + '\n})()', ctx);
const payload = JSON.parse(process.argv[1]);
mod.applyUserToYouScreen(payload);
console.log(JSON.stringify({ desc: mod.descEl.textContent }));
"""
        proc = subprocess.run(
            ["node", "-e", node_script, json.dumps(user_payload)],
            cwd=PROJECT_DIR,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        return json.loads(proc.stdout)["desc"]

    def test_01_new_user_onboarding_without_joining_shows_zero(self):
        # Google onboarding without joining any community (skipped / empty campus)
        self._seed_onboarding_session("onb_zero_1", "zero1@example.test", "sub_zero_1", handle="zero1")
        st, body = self._req("/api/onboarding/complete", method="POST", body={
            "session_id": "onb_zero_1",
            "handle": "zero1",
            "name": "Zero One",
            "campus_name": "",
            "campus_id": "",
            "city": "Bengaluru",
        })
        self.assertEqual(st, 200)
        tok = body["token"]
        self.assertEqual(body["user"]["joined_communities"], [])
        self.assertEqual(body["user"]["joined_communities_count"], 0)

        # Ensure DB has 0 community_members rows and no auto-created blank community
        conn = self._db()
        uid = body["user"]["id"]
        cm_cnt = conn.execute("SELECT COUNT(*) FROM community_members WHERE user_id = ?", (uid,)).fetchone()[0]
        owned_cnt = conn.execute("SELECT COUNT(*) FROM communities WHERE creator_id = ?", (uid,)).fetchone()[0]
        conn.close()
        self.assertEqual(cm_cnt, 0)
        self.assertEqual(owned_cnt, 0)

        st_me, me = self._req("/api/me", token=tok)
        self.assertEqual(st_me, 200)
        self.assertEqual(me["user"]["joined_communities"], [])
        self.assertEqual(me["user"]["joined_communities_count"], 0)
        self.assertEqual(me["user"]["communities_count"], 0)

        # Real Profile UI renderer displays "0 communities" (never "1 community" or campus name)
        self.assertEqual(self._render_profile_card_text(me["user"]), "0 communities")

    def test_02_one_actual_membership_produces_one(self):
        tok = self._seed_user("u_one_m", "onemember", campus="Standalone College")
        st_j, res_j = self._req("/api/community/join", method="POST", token=tok, body={"community_id": "comm_2"})
        self.assertEqual(st_j, 200)
        self.assertTrue(res_j["is_joined"])

        st_me, me = self._req("/api/me", token=tok)
        self.assertEqual(st_me, 200)
        self.assertEqual(len(me["user"]["joined_communities"]), 1)
        self.assertEqual(me["user"]["joined_communities_count"], 1)
        self.assertEqual(me["user"]["communities_count"], 1)
        self.assertEqual(me["user"]["joined_communities"][0]["id"], "comm_2")
        self.assertEqual(self._render_profile_card_text(me["user"]), "1 community")

    def test_03_three_and_more_than_six_memberships_show_exact_counts(self):
        tok = self._seed_user("u_three_m", "threemember", campus="Standalone College")
        for cid in ("comm_2", "comm_3", "comm_5"):
            st_j, res_j = self._req("/api/community/join", method="POST", token=tok, body={"community_id": cid})
            self.assertEqual(st_j, 200)
            self.assertTrue(res_j["is_joined"])

        st_me, me = self._req("/api/me", token=tok)
        self.assertEqual(st_me, 200)
        self.assertEqual(len(me["user"]["joined_communities"]), 3)
        self.assertEqual(me["user"]["joined_communities_count"], 3)
        self.assertEqual(self._render_profile_card_text(me["user"]), "3 communities")

        # Also verify > 6 joined communities (not capped by legacy LIMIT 6)
        for cid in ("comm_4", "comm_6", "comm_10", "comm_11"):
            st_j, _ = self._req("/api/community/join", method="POST", token=tok, body={"community_id": cid})
            self.assertEqual(st_j, 200)
        st_me2, me2 = self._req("/api/me", token=tok)
        self.assertEqual(st_me2, 200)
        self.assertEqual(len(me2["user"]["joined_communities"]), 7)
        self.assertEqual(me2["user"]["joined_communities_count"], 7)
        self.assertEqual(self._render_profile_card_text(me2["user"]), "7 communities")

    def test_04_default_or_matching_campus_context_without_membership_is_zero(self):
        # 1) Direct registration with default North City University campus (matches seeded comm_1 by name!)
        st_reg, reg = self._req("/api/register", method="POST", body={
            "name": "Campus Only",
            "handle": "campusonly1",
            "password": "Password123!",
        })
        self.assertEqual(st_reg, 201)
        tok = reg["token"]
        self.assertEqual(reg["user"]["campus"], "North City University")

        st_me, me = self._req("/api/me", token=tok)
        self.assertEqual(st_me, 200)
        self.assertEqual(me["user"]["joined_communities"], [])
        self.assertEqual(me["user"]["joined_communities_count"], 0)
        self.assertEqual(self._render_profile_card_text(me["user"]), "0 communities")

        st_prof, prof = self._req("/api/user/profile", token=tok)
        self.assertEqual(st_prof, 200)
        self.assertEqual(prof["communities"], [])
        self.assertEqual(prof["user"]["joined_communities"], [])
        self.assertEqual(prof["communities_count"], 0)

        st_my, my_res = self._req("/api/community/my", token=tok)
        self.assertEqual(st_my, 200)
        self.assertEqual(my_res["communities"], [])

        # 2) Google onboarding where user picks campus "North City University" OR skips with "Independent Creator / City"
        self._seed_onboarding_session("onb_camp_ctx", "campctx@example.test", "sub_camp_ctx", handle="campctx")
        st_ob, ob = self._req("/api/onboarding/complete", method="POST", body={
            "session_id": "onb_camp_ctx",
            "handle": "campctx",
            "name": "Campus Ctx User",
            "campus_name": "North City University",
            "campus_id": "camp_ncu_02",
            "city": "New Delhi",
        })
        self.assertEqual(st_ob, 200)
        st_me2, me2 = self._req("/api/me", token=ob["token"])
        self.assertEqual(st_me2, 200)
        self.assertEqual(me2["user"]["joined_communities"], [])
        self.assertEqual(me2["user"]["joined_communities_count"], 0)
        self.assertEqual(self._render_profile_card_text(me2["user"]), "0 communities")

        # 3) Google onboarding after skipCampus() sentinel ("Independent Creator / City", campus_id="none")
        self._seed_onboarding_session("onb_skip_sent", "skipsent@example.test", "sub_skip_sent", handle="skipsent")
        st_ob2, ob2 = self._req("/api/onboarding/complete", method="POST", body={
            "session_id": "onb_skip_sent",
            "handle": "skipsent",
            "name": "Skip Sentinel",
            "campus_name": "Independent Creator / City",
            "campus_id": "none",
            "city": "Patna",
        })
        self.assertEqual(st_ob2, 200)
        self.assertEqual(ob2["user"]["campus"], "")
        st_me3, me3 = self._req("/api/me", token=ob2["token"])
        self.assertEqual(me3["user"]["joined_communities_count"], 0)

    def test_05_suggested_recommended_public_and_pending_rows_do_not_count(self):
        tok = self._seed_user("u_sugg_only", "suggonly", campus="Patna University")

        # Confirm public/suggested communities exist and are returned by discovery endpoint
        st_disc, disc = self._req("/api/community/discover", token=tok)
        self.assertEqual(st_disc, 200)
        self.assertGreater(len(disc.get("for_you", [])), 0)
        self.assertGreater(len(disc.get("near_you", [])), 0)
        self.assertEqual(disc["joined_communities"], [])

        # Insert non-active (pending / removed / left) membership rows — must not be counted
        conn = self._db()
        conn.execute(
            "INSERT INTO community_members (community_id, user_id, role, status) VALUES ('comm_3', 'u_sugg_only', 'member', 'pending')"
        )
        conn.execute(
            "INSERT INTO community_members (community_id, user_id, role, status) VALUES ('comm_4', 'u_sugg_only', 'member', 'left')"
        )
        conn.commit()
        conn.close()

        st_me, me = self._req("/api/me", token=tok)
        self.assertEqual(st_me, 200)
        self.assertEqual(me["user"]["joined_communities"], [])
        self.assertEqual(me["user"]["joined_communities_count"], 0)
        self.assertEqual(self._render_profile_card_text(me["user"]), "0 communities")

    def test_06_07_frontend_and_backend_join_then_leave_updates_count(self):
        tok = self._seed_user("u_join_leave", "joinleave", campus="North City University", is_creator=1)

        node_script = r"""
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const baseUrl = process.argv[1];
const token = process.argv[2];
const src = fs.readFileSync(path.join(process.cwd(), 'app_core.js'), 'utf8');
function sliceBetween(a, b) {
  const s = src.indexOf(a);
  const e = src.indexOf(b, s);
  if (s === -1 || e === -1) throw new Error('Missing slice: ' + a);
  return src.slice(s, e);
}
const ids = {};
for (const id of [
  'youProfileAvatar', 'youProfileInitials', 'youProfileName', 'youProfileUsername',
  'youProfileCampus', 'youProfileBio', 'youStreakVal', 'youMomentsCountVal',
  'youMemoriesCountVal', 'youCoverImg', 'youProfileCampusName', 'youProfileCampusCity',
  'youProfileCampusRow', 'youProfileCampusCityRow', 'youProfileLocationRow',
  'youWorldPeopleDesc', 'youWorldCommunitiesDesc', 'modalEditName', 'modalEditBio',
  'modalEditCampus', 'modalEditCity', 'youCommunitiesContainer', 'campusPageJoinBtn',
  'campusShareMomentBtn', 'campusNonMemberNotice', 'campusPageRestrictedView'
]) {
  ids[id] = { id, textContent: 'Where you belong.', value: '', title: '', className: '', innerHTML: '', children: [], style: {}, appendChild(c) { this.children.push(c); return c; }, removeAttribute() {} };
}
const storageMap = new Map();
const ctx = {
  window: {},
  document: {
    getElementById: (id) => ids[id] || null,
    createElement: () => ({ className: '', innerHTML: '', onclick: null })
  },
  localStorage: {
    getItem: (k) => storageMap.has(k) ? storageMap.get(k) : null,
    setItem: (k, v) => storageMap.set(k, String(v))
  },
  state: {
    activeScreen: 'you',
    activeCommunity: 'Indiranagar Coffee & Tech',
    activeCommunityId: 'comm_2',
    activeCommunityData: { id: 'comm_2', name: 'Indiranagar Coffee & Tech', is_joined: false, visibility: 'public' },
    currentUser: null,
    myMoments: [],
    onboardingSession: { id: 'onb_dummy', campusId: 'none', campusName: 'Independent Creator / City' }
  },
  console,
  playTactileFeedback() {},
  showToast() {},
  openCampusPage() {},
  async apiRequest(url, opts) {
    opts = opts || {};
    const headers = Object.assign({ Authorization: 'Bearer ' + token }, opts.headers || {});
    if (opts.body) headers['Content-Type'] = 'application/json';
    const resp = await fetch(baseUrl + url, { method: opts.method || 'GET', headers, body: opts.body });
    return await resp.json();
  }
};
const code = [
  sliceBetween('function escapeHtml(str) {', 'var KANDID_FEED_MAIN_MAX_WIDTH'),
  sliceBetween('function _syncLocalJoinedCommunityMembership(', 'async function submitCommunityJoinRequest('),
  sliceBetween('function cleanProfileText(value) {', 'window.cleanProfileText = cleanProfileText;'),
  sliceBetween('function applyUserToYouScreen(u) {', 'window.applyUserToYouScreen = applyUserToYouScreen;'),
  sliceBetween('function renderYouCommunitiesList(communities) {', 'async function loadProgressScreen() {'),
  sliceBetween('window.skipCampus = function() {', 'window.persistWorldContext = function() {'),
  sliceBetween('window.submitFinalOnboarding = async function() {', 'window.copyInviteLink = function() {')
].join('\n');
vm.createContext(ctx);
vm.runInContext(code, ctx);

(async () => {
  const initialMe = await ctx.apiRequest('/api/me');
  ctx.state.currentUser = initialMe.user;
  ctx.applyUserToYouScreen(ctx.state.currentUser);
  const initialDesc = ids.youWorldCommunitiesDesc.textContent;

  // Join comm_2 via real toggleJoinCommunity()
  await ctx.window.toggleJoinCommunity();
  const afterJoin1Optimistic = ids.youWorldCommunitiesDesc.textContent;
  const meAfterJoin1 = await ctx.apiRequest('/api/me');
  ctx.applyUserToYouScreen(meAfterJoin1.user);
  const afterJoin1Backend = ids.youWorldCommunitiesDesc.textContent;

  // Join comm_3 via real toggleJoinCommunity()
  ctx.state.activeCommunityId = 'comm_3';
  ctx.state.activeCommunity = 'Bandra Street Photography';
  ctx.state.activeCommunityData = { id: 'comm_3', name: 'Bandra Street Photography', is_joined: false, visibility: 'public' };
  await ctx.window.toggleJoinCommunity();
  const afterJoin2Optimistic = ids.youWorldCommunitiesDesc.textContent;
  const meAfterJoin2 = await ctx.apiRequest('/api/me');
  ctx.applyUserToYouScreen(meAfterJoin2.user);
  const afterJoin2Backend = ids.youWorldCommunitiesDesc.textContent;

  // Leave comm_2 via real toggleJoinCommunity() -> count drops 2 -> 1
  ctx.state.activeCommunityId = 'comm_2';
  ctx.state.activeCommunity = 'Indiranagar Coffee & Tech';
  ctx.state.activeCommunityData = { id: 'comm_2', name: 'Indiranagar Coffee & Tech', is_joined: true, visibility: 'public' };
  await ctx.window.toggleJoinCommunity();
  const afterLeave1Optimistic = ids.youWorldCommunitiesDesc.textContent;
  const meAfterLeave1 = await ctx.apiRequest('/api/me');
  ctx.applyUserToYouScreen(meAfterLeave1.user);
  const afterLeave1Backend = ids.youWorldCommunitiesDesc.textContent;

  // Leave comm_3 -> count drops 1 -> 0
  ctx.state.activeCommunityId = 'comm_3';
  ctx.state.activeCommunity = 'Bandra Street Photography';
  ctx.state.activeCommunityData = { id: 'comm_3', name: 'Bandra Street Photography', is_joined: true, visibility: 'public' };
  await ctx.window.toggleJoinCommunity();
  const afterLeave0Optimistic = ids.youWorldCommunitiesDesc.textContent;
  const meAfterLeave0 = await ctx.apiRequest('/api/me');
  ctx.applyUserToYouScreen(meAfterLeave0.user);
  const afterLeave0Backend = ids.youWorldCommunitiesDesc.textContent;

  // Verify skipCampus + submitFinalOnboarding never submits sentinel campus_name
  let capturedCompletePayload = null;
  ctx.apiRequest = async (url, opts) => {
    if (url === '/api/onboarding/complete') capturedCompletePayload = JSON.parse(opts.body);
    return { success: false, error: 'stop_after_capture' };
  };
  ctx.window.skipCampus();
  await ctx.window.submitFinalOnboarding();

  console.log(JSON.stringify({
    initialDesc,
    afterJoin1Optimistic,
    afterJoin1Backend,
    afterJoin2Optimistic,
    afterJoin2Backend,
    afterLeave1Optimistic,
    afterLeave1Backend,
    afterLeave0Optimistic,
    afterLeave0Backend,
    capturedCompletePayload
  }));
})();
"""
        proc = subprocess.run(
            ["node", "-e", node_script, self.base_url, tok],
            cwd=PROJECT_DIR,
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
        res = json.loads(proc.stdout)
        self.assertEqual(res["initialDesc"], "0 communities")
        self.assertEqual(res["afterJoin1Optimistic"], "1 community")
        self.assertEqual(res["afterJoin1Backend"], "1 community")
        self.assertEqual(res["afterJoin2Optimistic"], "2 communities")
        self.assertEqual(res["afterJoin2Backend"], "2 communities")
        self.assertEqual(res["afterLeave1Optimistic"], "1 community")
        self.assertEqual(res["afterLeave1Backend"], "1 community")
        self.assertEqual(res["afterLeave0Optimistic"], "0 communities")
        self.assertEqual(res["afterLeave0Backend"], "0 communities")
        self.assertEqual(res["capturedCompletePayload"]["campus_name"], "")
        self.assertEqual(res["capturedCompletePayload"]["campus_id"], "")

    def test_08_existing_users_with_valid_memberships_retain_exact_counts(self):
        tok = self._seed_user("u_existing", "existingmember", campus="North City University", is_creator=1)
        conn = self._db()
        # Legacy active membership row with NULL status + regular active membership row
        conn.execute("INSERT INTO community_members (community_id, user_id, role, status) VALUES ('comm_3', 'u_existing', 'member', NULL)")
        conn.execute("INSERT INTO community_members (community_id, user_id, role, status) VALUES ('comm_5', 'u_existing', 'member', 'active')")
        conn.commit()
        conn.close()

        # Also create 1 community owned by this existing user -> should total 3 (comm_1 by campus name is NOT counted)
        st_c, created = self._req("/api/community/create", method="POST", token=tok, body={
            "name": "Existing Builders Club",
            "type": "Interest",
            "description": "Created club",
            "visibility": "public",
        })
        self.assertEqual(st_c, 201)

        st_me, me = self._req("/api/me", token=tok)
        self.assertEqual(st_me, 200)
        returned_ids = {c["id"] for c in me["user"]["joined_communities"]}
        self.assertEqual(returned_ids, {"comm_3", "comm_5", created["community"]["id"]})
        self.assertEqual(me["user"]["joined_communities_count"], 3)
        self.assertEqual(self._render_profile_card_text(me["user"]), "3 communities")

        # Peer profile lookup for an unjoined user with campus="North City University" returns 0 communities
        self._seed_user("u_peer_unjoined", "peerunjoined", campus="North City University")
        st_p, peer = self._req("/api/user/profile?user_id=u_peer_unjoined", token=tok)
        self.assertEqual(st_p, 200)
        self.assertEqual(peer["communities"], [])
        self.assertEqual(peer["communities_count"], 0)

    def _run_campus_page_js(self, token, campus_target, also_click_join=False):
        node_script = r"""
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const baseUrl = process.argv[1];
const token = process.argv[2];
const campusTarget = process.argv[3];
const clickJoin = process.argv[4] === '1';
const src = fs.readFileSync(path.join(process.cwd(), 'app_core.js'), 'utf8');
function sliceBetween(a, b) {
  const s = src.indexOf(a);
  const e = src.indexOf(b, s);
  if (s === -1 || e === -1) throw new Error('Missing slice: ' + a);
  return src.slice(s, e);
}
const ids = {};
for (const id of [
  'headerCampusTitle', 'campusPageName', 'campusPageTypeTag', 'campusPageLocation',
  'campusPageDescription', 'campusPageJoinBtn', 'campusPageActiveAreasCount',
  'campusPagePulseDot', 'campusPagePulseTag', 'campusPagePulseHeading',
  'campusPagePulseTiles', 'campusPageAreasList', 'campusPageMomentsContainer',
  'campusPageMemoriesGrid', 'campusPagePeopleList', 'campusTabBar',
  'campusPageRestrictedView', 'campusPageCreatorControls', 'campusPageOwnerOpsBtn',
  'campusPageModDeskBtn', 'campusPagePublishMemoryBtn', 'campusPageHostBtn',
  'campusShareMomentBtn', 'campusNonMemberNotice', 'campusPageConnectionCard',
  'campusPageConnectionStatus', 'campusPageAttendedCount', 'campusPageContributedCount',
  'campusPageReturnContextHeadline',
  'youProfileAvatar', 'youProfileInitials', 'youProfileName', 'youProfileUsername',
  'youProfileCampus', 'youProfileBio', 'youStreakVal', 'youMomentsCountVal',
  'youMemoriesCountVal', 'youCoverImg', 'youProfileCampusName', 'youProfileCampusCity',
  'youProfileCampusRow', 'youProfileCampusCityRow', 'youProfileLocationRow',
  'youWorldPeopleDesc', 'youWorldCommunitiesDesc', 'modalEditName', 'modalEditBio',
  'modalEditCampus', 'modalEditCity', 'youCommunitiesContainer'
]) {
  ids[id] = {
    id, textContent: '', value: '', title: '', className: '', innerHTML: '',
    disabled: false, onclick: null, dataset: {}, children: [],
    style: {}, appendChild(c) { this.children.push(c); return c; }, removeAttribute() {}
  };
}
const storageMap = new Map();
const ctx = {
  window: {},
  document: {
    getElementById: (id) => ids[id] || null,
    createElement: () => ({ className: '', innerHTML: '', onclick: null, style: {}, dataset: {} })
  },
  localStorage: {
    getItem: (k) => storageMap.has(k) ? storageMap.get(k) : null,
    setItem: (k, v) => storageMap.set(k, String(v))
  },
  state: {
    activeScreen: 'you',
    activeCampusTab: 'moments',
    activeCommunity: '',
    activeCommunityId: '',
    activeCommunityData: null,
    currentUser: null,
    myMoments: []
  },
  console,
  switchScreenView() {},
  selectCampusTab() {},
  _resolveActiveCommunityName: () => '',
  _beginScopedAsyncRequest: () => ({ gen: 1 }),
  _isScopedAsyncRequestCurrent: () => true,
  playTactileFeedback() {},
  showToast() {},
  renderCommunityCards() {},
  async apiRequest(url, opts) {
    opts = opts || {};
    const headers = Object.assign({ Authorization: 'Bearer ' + token }, opts.headers || {});
    if (opts.body) headers['Content-Type'] = 'application/json';
    const resp = await fetch(baseUrl + url, { method: opts.method || 'GET', headers, body: opts.body });
    const data = await resp.json();
    data._status = resp.status;
    return data;
  }
};
const code = [
  sliceBetween('function escapeHtml(str) {', 'var KANDID_FEED_MAIN_MAX_WIDTH'),
  sliceBetween('async function openCampusPage(campusName, initialTab) {', 'function openCommunityMomentCapture('),
  sliceBetween('function _syncLocalJoinedCommunityMembership(', 'async function submitCommunityJoinRequest('),
  sliceBetween('function cleanProfileText(value) {', 'window.cleanProfileText = cleanProfileText;'),
  sliceBetween('function applyUserToYouScreen(u) {', 'window.applyUserToYouScreen = applyUserToYouScreen;'),
  sliceBetween('function renderYouCommunitiesList(communities) {', 'async function loadProgressScreen() {')
].join('\n');
vm.createContext(ctx);
vm.runInContext(code, ctx);

(async () => {
  const meBefore = await ctx.apiRequest('/api/me');
  ctx.state.currentUser = meBefore.user;
  ctx.applyUserToYouScreen(ctx.state.currentUser);
  const profileDescBefore = ids.youWorldCommunitiesDesc.textContent;

  await ctx.window.openCampusPage(campusTarget);
  await new Promise((r) => setTimeout(r, 30));

  const btn = ids.campusPageJoinBtn;
  const initialBtnText = btn.textContent;
  const initialBtnDisabled = Boolean(btn.disabled);
  const initialHasOnclick = typeof btn.onclick === 'function';
  const initialIsToggle = btn.onclick === ctx.window.toggleJoinCommunity;
  const shareVisibleBefore = ids.campusShareMomentBtn.style.display;

  let afterClickBtnText = initialBtnText;
  let profileDescAfterClick = profileDescBefore;
  if (clickJoin && typeof btn.onclick === 'function') {
    await btn.onclick();
    afterClickBtnText = btn.textContent;
    profileDescAfterClick = ids.youWorldCommunitiesDesc.textContent;
  }

  console.log(JSON.stringify({
    profileDescBefore,
    initialBtnText,
    initialBtnDisabled,
    initialHasOnclick,
    initialIsToggle,
    shareVisibleBefore,
    afterClickBtnText,
    profileDescAfterClick
  }));
})();
"""
        proc = subprocess.run(
            ["node", "-e", node_script, self.base_url, token, campus_target, "1" if also_click_join else "0"],
            cwd=PROJECT_DIR,
            capture_output=True,
            text=True,
            timeout=20,
            check=True,
        )
        return json.loads(proc.stdout)

    def test_09_campus_context_does_not_imply_membership_and_allows_explicit_join(self):
        # User completes onboarding with North City University (optional campus) -> 0 memberships
        self._seed_onboarding_session(
            "onb_ncu_detail", "ncudetail@example.test", "sub_ncu_detail",
            handle="ncudetail", campus_name="North City University", campus_id="camp_ncu"
        )
        st, body = self._req("/api/onboarding/complete", method="POST", body={
            "session_id": "onb_ncu_detail",
            "handle": "ncudetail",
            "name": "NCU Detail User",
            "campus_name": "North City University",
            "campus_id": "camp_ncu",
            "city": "New Delhi",
        })
        self.assertEqual(st, 200)
        tok = body["token"]
        uid = body["user"]["id"]

        # Role helper & detail/context APIs must NOT treat users.campus as membership
        conn = self._db()
        role = server.get_user_community_role("comm_1", uid, conn.cursor())
        conn.close()
        self.assertIsNone(role)

        st_det, det = self._req("/api/community/detail?id=comm_1", token=tok)
        self.assertEqual(st_det, 200)
        self.assertFalse(det["campus"]["is_joined"])
        self.assertIsNone(det["campus"]["user_role"])

        st_ctx, ctx = self._req("/api/community/context?community_id=comm_1", token=tok)
        self.assertEqual(st_ctx, 200)
        self.assertFalse(ctx["is_member"])
        self.assertIsNone(ctx["role"])
        self.assertEqual(ctx["membership_status"], "non_member")

        # Real frontend openCampusPage() shows enabled [+ JOIN COMMUNITY] (not [ PRIMARY COMMUNITY ]),
        # and clicking it joins comm_1 cleanly so both detail button and Profile count reflect 1.
        js_res = self._run_campus_page_js(tok, "North City University", also_click_join=True)
        self.assertEqual(js_res["profileDescBefore"], "0 communities")
        self.assertEqual(js_res["initialBtnText"], "[ + JOIN COMMUNITY ]")
        self.assertFalse(js_res["initialBtnDisabled"])
        self.assertTrue(js_res["initialHasOnclick"])
        self.assertTrue(js_res["initialIsToggle"])
        self.assertEqual(js_res["shareVisibleBefore"], "none")
        self.assertEqual(js_res["afterClickBtnText"], "[ LEAVE COMMUNITY ]")
        self.assertEqual(js_res["profileDescAfterClick"], "1 community")

        # Backend detail, context, /api/me, and discover now all agree on joined status
        st_det2, det2 = self._req("/api/community/detail?id=comm_1", token=tok)
        self.assertEqual(st_det2, 200)
        self.assertTrue(det2["campus"]["is_joined"])
        self.assertEqual(det2["campus"]["user_role"], "member")

        st_ctx2, ctx2 = self._req("/api/community/context?community_id=comm_1", token=tok)
        self.assertEqual(st_ctx2, 200)
        self.assertTrue(ctx2["is_member"])
        self.assertEqual(ctx2["role"], "member")

        st_me, me = self._req("/api/me", token=tok)
        self.assertEqual(st_me, 200)
        self.assertEqual(me["user"]["joined_communities_count"], 1)
        self.assertEqual([c["id"] for c in me["user"]["joined_communities"]], ["comm_1"])

    def test_10_existing_campus_membership_owner_and_moderator_permissions_intact(self):
        # 1) Existing active Campus member (matching users.campus AND row in community_members)
        tok_mem = self._seed_user("u_camp_mem", "campmem", campus="North City University")
        conn = self._db()
        conn.execute(
            "INSERT INTO community_members (community_id, user_id, role, status) VALUES ('comm_1', 'u_camp_mem', 'member', 'active')"
        )
        conn.commit()
        conn.close()

        st_det_m, det_m = self._req("/api/community/detail?id=comm_1", token=tok_mem)
        self.assertEqual(st_det_m, 200)
        self.assertTrue(det_m["campus"]["is_joined"])
        self.assertEqual(det_m["campus"]["user_role"], "member")
        js_mem = self._run_campus_page_js(tok_mem, "comm_1", also_click_join=False)
        self.assertEqual(js_mem["initialBtnText"], "[ LEAVE COMMUNITY ]")
        self.assertTrue(js_mem["initialIsToggle"])
        self.assertEqual(js_mem["shareVisibleBefore"], "flex")

        # 2) Owner & Moderator permissions + buttons preserved
        tok_own = self._seed_user("u_camp_own", "campown", campus="Custom Campus Hub", is_creator=1)
        tok_mod = self._seed_user("u_camp_mod", "campmod", campus="Custom Campus Hub")
        conn = self._db()
        conn.execute(
            """INSERT INTO communities (id, name, type, creator_id, creator_handle, visibility, status, moderation_status)
               VALUES ('comm_camp_perm', 'Custom Campus Hub', 'Campus', 'u_camp_own', 'campown', 'public', 'active', 'active')"""
        )
        conn.execute(
            "INSERT INTO community_members (community_id, user_id, role, status) VALUES ('comm_camp_perm', 'u_camp_own', 'owner', 'active')"
        )
        conn.execute(
            "INSERT INTO community_members (community_id, user_id, role, status) VALUES ('comm_camp_perm', 'u_camp_mod', 'moderator', 'active')"
        )
        conn.commit()
        conn.close()

        st_det_o, det_o = self._req("/api/community/detail?id=comm_camp_perm", token=tok_own)
        self.assertEqual(st_det_o, 200)
        self.assertTrue(det_o["campus"]["is_joined"])
        self.assertEqual(det_o["campus"]["user_role"], "owner")
        js_own = self._run_campus_page_js(tok_own, "comm_camp_perm", also_click_join=False)
        self.assertEqual(js_own["initialBtnText"], "[ COMMUNITY OWNER ]")

        st_det_mod, det_mod = self._req("/api/community/detail?id=comm_camp_perm", token=tok_mod)
        self.assertEqual(st_det_mod, 200)
        self.assertTrue(det_mod["campus"]["is_joined"])
        self.assertEqual(det_mod["campus"]["user_role"], "moderator")
        js_mod = self._run_campus_page_js(tok_mod, "comm_camp_perm", also_click_join=False)
        self.assertEqual(js_mod["initialBtnText"], "[ COMMUNITY MODERATOR ]")

    def test_11_closed_moderated_suspended_and_legacy_null_status_consistency(self):
        tok_u = self._seed_user("u_status_chk", "statuschk", campus="Standalone", is_creator=1)
        tok_peer = self._seed_user("u_status_peer", "statuspeer", campus="Standalone", is_creator=1)

        conn = self._db()
        # Closed community + moderated variants (hidden, removed, suspended, archived) + active communities
        comm_specs = [
            ("c_st_closed", "Closed Space", "u_status_u_other", "closed", "active"),
            ("c_st_closed_owned", "Closed Owned Space", "u_status_chk", "closed", "archived"),
            ("c_mod_hidden", "Hidden Space", "u_status_u_other", "active", "hidden"),
            ("c_mod_removed", "Removed Space", "u_status_u_other", "active", "removed"),
            ("c_mod_susp", "Suspended Space", "u_status_u_other", "active", "suspended"),
            ("c_mod_arch", "Archived Space", "u_status_u_other", "active", "archived"),
            ("c_susp_rec", "Standalone Suspended Space", "u_status_u_other", "active", "active"),
            ("c_susp_name", "Suspended By Name Space", "u_status_u_other", "active", "active"),
            ("c_act_null", "Legacy Null Member Space", "u_status_u_other", "active", "active"),
            ("c_act_ok", "Active Member Space", "u_status_u_other", "active", "active"),
            ("c_act_owned", "Active Owned Space", "u_status_chk", "active", "active"),
        ]
        for cid, cname, creator_id, st_val, mod_val in comm_specs:
            conn.execute(
                """INSERT INTO communities (id, name, type, creator_id, visibility, status, moderation_status)
                   VALUES (?, ?, 'Interest', ?, 'public', ?, ?)""",
                (cid, cname, creator_id, st_val, mod_val),
            )
            if cid != "c_act_owned":
                # Keep NULL status for legacy row; 'active' for others
                mem_st = None if cid == "c_act_null" else "active"
                conn.execute(
                    "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, 'u_status_chk', 'member', ?)",
                    (cid, mem_st),
                )
            # Peer also active member of all spaces so we verify shared-context consistency
            conn.execute(
                "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, 'u_status_peer', 'member', 'active')",
                (cid,),
            )

        # Standalone active suspension records (without changing community_members.status)
        conn.execute(
            "INSERT INTO community_suspensions (id, community_id, user_id, reason) VALUES ('susp_s1', 'c_susp_rec', 'u_status_chk', 'standalone')"
        )
        conn.execute(
            "INSERT INTO community_suspensions (id, community_id, user_id, reason) VALUES ('susp_s2', 'Suspended By Name Space', 'u_status_chk', 'standalone by name')"
        )
        conn.commit()
        conn.close()

        expected_active_ids = {"c_act_null", "c_act_ok", "c_act_owned"}

        # /api/me
        st_me, me = self._req("/api/me", token=tok_u)
        self.assertEqual(st_me, 200)
        self.assertEqual({c["id"] for c in me["user"]["joined_communities"]}, expected_active_ids)
        self.assertEqual(me["user"]["joined_communities_count"], 3)
        self.assertEqual(self._render_profile_card_text(me["user"]), "3 communities")

        # /api/user/profile (self & peer)
        st_prof, prof = self._req("/api/user/profile", token=tok_u)
        self.assertEqual(st_prof, 200)
        self.assertEqual({c["id"] for c in prof["communities"]}, expected_active_ids)
        self.assertEqual(prof["communities_count"], 3)

        # /api/community/my
        st_my, my_res = self._req("/api/community/my", token=tok_u)
        self.assertEqual(st_my, 200)
        self.assertEqual({c["id"] for c in my_res["communities"]}, expected_active_ids)

        # /api/community/discover must match Profile active-membership semantics & exclude closed/moderated/suspended
        st_disc, disc = self._req("/api/community/discover?limit=50", token=tok_u)
        self.assertEqual(st_disc, 200)
        disc_joined_ids = {c["id"] for c in disc["joined_communities"]}
        self.assertEqual(disc_joined_ids, expected_active_ids)
        disc_all_ids = {c["id"] for c in disc["all"]}
        for excluded_cid in ("c_st_closed", "c_st_closed_owned", "c_mod_hidden", "c_mod_removed", "c_mod_susp", "c_mod_arch"):
            self.assertNotIn(excluded_cid, disc_all_ids)
        for c_item in disc["all"]:
            if c_item["id"] in ("c_susp_rec", "c_susp_name"):
                self.assertFalse(c_item["is_member"])
                self.assertIsNone(c_item["role"])
            if c_item["id"] in expected_active_ids:
                self.assertTrue(c_item["is_member"])

        # Role helper & detail/context endpoints also handle legacy NULL status as active & standalone suspensions as excluded
        conn = self._db()
        cur = conn.cursor()
        self.assertEqual(server.get_user_community_role("c_act_null", "u_status_chk", cur), "member")
        self.assertIsNone(server.get_user_community_role("c_susp_rec", "u_status_chk", cur))
        conn.close()

        st_null_det, null_det = self._req("/api/community/detail?id=c_act_null", token=tok_u)
        self.assertEqual(st_null_det, 200)
        self.assertTrue(null_det["campus"]["is_joined"])
        self.assertEqual(null_det["campus"]["user_role"], "member")

        # /api/user/shared-context matches only active, non-closed, non-moderated, non-suspended shared spaces
        st_sc, sc = self._req("/api/user/shared-context?target_id=u_status_peer", token=tok_u)
        self.assertEqual(st_sc, 200)
        self.assertEqual({c["id"] for c in sc["shared_communities"]}, {"c_act_null", "c_act_ok"})

    def test_12_detail_moderation_and_closed_visibility(self):
        tok_owner = self._seed_user("u_det_own", "detown", campus="Standalone", is_creator=1)
        tok_other = self._seed_user("u_det_other", "detother", campus="Standalone")

        conn = self._db()
        specs = [
            ("c_det_active", "Detail Active Club", "active", "active"),
            ("c_det_null", "Detail Null Status Club", None, None),
            ("c_det_closed", "Detail Closed Archive", " closed ", " archived "),
            ("c_det_hidden", "Detail Hidden Club", "active", " Hidden "),
            ("c_det_removed", "Detail Removed Club", "active", "REMOVED"),
            ("c_det_susp", "Detail Suspended Club", "active", " suspended\t"),
        ]
        try:
            for cid, cname, st_val, mod_val in specs:
                conn.execute(
                    """INSERT INTO communities (id, name, type, description, city, creator_id, creator_handle, visibility, status, moderation_status)
                       VALUES (?, ?, 'Interest', ?, 'Bengaluru', 'u_det_own', 'detown', 'public', ?, ?)""",
                    (cid, cname, f"Desc for {cname}", st_val, mod_val),
                )
                conn.execute(
                    "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, 'u_det_own', 'owner', 'active')",
                    (cid,),
                )
            # Seed a public post and collective memory in c_det_hidden to prove /api/community/detail never leaks them for moderated spaces
            conn.execute(
                """INSERT INTO posts (id, user_id, author_name, author_handle, main_img, pip_img, caption, campus, location_city, primary_community_id, is_private, moderation_status)
                   VALUES ('p_det_hidden', 'u_det_own', 'Owner', 'detown', '/uploads/m.jpg', '/uploads/p.jpg', 'leaked', 'Detail Hidden Club', 'Bengaluru', 'c_det_hidden', 0, 'active')"""
            )
            conn.execute(
                """INSERT INTO collective_memories (id, campus, community_id, community_name, title, date_str, moments_count, story)
                   VALUES ('mem_det_hidden', 'Detail Hidden Club', 'c_det_hidden', 'Detail Hidden Club', 'Secret Mem', '2026', 1, 'Hidden mem')"""
            )
            conn.commit()
        finally:
            conn.close()

        # Active & NULL communities visible with "Active now"
        for cid in ("c_det_active", "c_det_null"):
            st, data = self._req(f"/api/community/detail?id={cid}", token=tok_other)
            self.assertEqual(st, 200)
            self.assertEqual(data["campus"]["id"], cid)
            self.assertEqual(data["campus"]["status"], "Active now")
            self.assertFalse(data["campus"]["is_closed"])

        # Closed/archived read-only visibility preserved with "Closed / Archived" label for both owner and viewer
        for tok in (tok_owner, tok_other):
            st_cl, det_cl = self._req("/api/community/detail?id=c_det_closed", token=tok)
            self.assertEqual(st_cl, 200)
            self.assertEqual(det_cl["campus"]["status"], "Closed / Archived")
            self.assertTrue(det_cl["campus"]["is_closed"])
        # Still excluded from active Profile count ("0 communities")
        _, me_other = self._req("/api/me", token=tok_other)
        self.assertEqual(me_other["user"]["joined_communities_count"], 0)
        self.assertEqual(self._render_profile_card_text(me_other["user"]), "0 communities")

        # Hidden, removed, suspended communities return 404 for BOTH unrelated users AND owners (case/whitespace normalized)
        for cid in ("c_det_hidden", "c_det_removed", "c_det_susp"):
            for tok in (tok_other, tok_owner, None):
                st_m, body_m = self._req(f"/api/community/detail?id={cid}", token=tok)
                self.assertEqual(st_m, 404, f"Expected 404 for {cid}, got {st_m}: {body_m}")
                self.assertFalse(body_m.get("success", True))
                self.assertEqual(body_m.get("code"), "NOT_FOUND")
                self.assertNotIn("moments", body_m)
                self.assertNotIn("areas", body_m)
                self.assertNotIn("collective_memories", body_m)
                self.assertNotIn("campus", body_m)

    def test_13_join_rejects_closed_archived_and_moderated_communities(self):
        tok_owner = self._seed_user("u_jn_own", "jnown", campus="Standalone", is_creator=1)
        tok_joiner = self._seed_user("u_jn_user", "jnuser", campus="North City University")

        conn = self._db()
        specs = [
            ("c_jn_active", "Join Active Pub", "active", "active"),
            ("c_jn_closed", "Join Closed Pub", " Closed ", "active"),
            ("c_jn_archived", "Join Archived Pub", "active", " ARCHIVED "),
            ("c_jn_hidden", "Join Hidden Pub", "active", " hidden "),
            ("c_jn_removed", "Join Removed Pub", "active", "REMOVED"),
            ("c_jn_susp", "Join Suspended Pub", "active", " Suspended "),
        ]
        for cid, cname, st_val, mod_val in specs:
            conn.execute(
                """INSERT INTO communities (id, name, type, creator_id, creator_handle, visibility, members_count, status, moderation_status)
                   VALUES (?, ?, 'Interest', 'u_jn_own', 'jnown', 'public', 1, ?, ?)""",
                (cid, cname, st_val, mod_val),
            )
            conn.execute(
                "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, 'u_jn_own', 'owner', 'active')",
                (cid,),
            )
        conn.commit()
        conn.close()

        # Verify rejected joins never insert rows or increment Profile count (remains "0 communities")
        rejected_cases = [
            ("c_jn_closed", 403),
            ("c_jn_archived", 403),
            ("c_jn_hidden", 404),
            ("c_jn_removed", 404),
            ("c_jn_susp", 404),
        ]
        for cid, expected_status in rejected_cases:
            st, body = self._req("/api/community/join", method="POST", token=tok_joiner, body={"community_id": cid})
            self.assertEqual(st, expected_status, f"{cid}: expected {expected_status}, got {st} {body}")
            self.assertFalse(body.get("success", True))
            self.assertFalse(body.get("is_joined", False))
            conn = self._db()
            cnt = conn.execute(
                "SELECT COUNT(*) FROM community_members WHERE community_id = ? AND user_id = ?",
                (cid, "u_jn_user"),
            ).fetchone()[0]
            conn.close()
            self.assertEqual(cnt, 0)

        _, me_before = self._req("/api/me", token=tok_joiner)
        self.assertEqual(me_before["user"]["joined_communities_count"], 0)
        self.assertEqual(self._render_profile_card_text(me_before["user"]), "0 communities")

        # Owner cannot accidentally leave their own closed/active community
        for own_cid in ("c_jn_active", "c_jn_closed"):
            st_o, body_o = self._req("/api/community/join", method="POST", token=tok_owner, body={"community_id": own_cid})
            self.assertEqual(st_o, 400)
            self.assertEqual(body_o.get("code"), "CREATOR_CANNOT_LEAVE")

        # Joining eligible active community still works and increments Profile count to 1 -> leave brings back to 0
        st_ok, body_ok = self._req("/api/community/join", method="POST", token=tok_joiner, body={"community_id": "c_jn_active"})
        self.assertEqual(st_ok, 200)
        self.assertTrue(body_ok["is_joined"])
        _, me_after = self._req("/api/me", token=tok_joiner)
        self.assertEqual(me_after["user"]["joined_communities_count"], 1)
        self.assertEqual(self._render_profile_card_text(me_after["user"]), "1 community")

        st_lv, body_lv = self._req("/api/community/join", method="POST", token=tok_joiner, body={"community_id": "c_jn_active"})
        self.assertEqual(st_lv, 200)
        self.assertFalse(body_lv["is_joined"])
        _, me_left = self._req("/api/me", token=tok_joiner)
        self.assertEqual(me_left["user"]["joined_communities_count"], 0)
        self.assertEqual(self._render_profile_card_text(me_left["user"]), "0 communities")

    def test_14_search_excludes_closed_and_moderated_communities(self):
        tok_a = self._seed_user("u_srch_a", "srcha", campus="North City University")
        tok_b = self._seed_user("u_srch_b", "srchb", campus="Other Campus")

        conn = self._db()
        # Clear posts so /api/search sectors fallback is also exercised cleanly!
        conn.execute("DELETE FROM posts")
        specs = [
            ("c_sr_act", "Aurora Active Hub", "Place", "active", "active"),
            ("c_sr_null", "Aurora Null Hub", "Interest", None, None),
            ("c_sr_closed", "Aurora Closed Hub", "Place", " closed ", "active"),
            ("c_sr_arch", "Aurora Archived Hub", "Place", "active", " ARCHIVED "),
            ("c_sr_hidden", "Aurora Hidden Hub", "Interest", "active", " hidden "),
            ("c_sr_removed", "Aurora Removed Hub", "Interest", "active", "removed"),
            ("c_sr_susp", "Aurora Suspended Hub", "Place", "active", " SUSPENDED "),
        ]
        for cid, cname, ctype, st_val, mod_val in specs:
            conn.execute(
                """INSERT INTO communities (id, name, type, description, city, creator_id, visibility, members_count, status, moderation_status)
                   VALUES (?, ?, ?, 'Aurora test space', 'Bengaluru', 'u_other_src', 'public', 999, ?, ?)""",
                (cid, cname, ctype, st_val, mod_val),
            )
        # Join only u_srch_b to c_sr_act (u_srch_a has matching campus North City University but 0 memberships!)
        conn.execute(
            "INSERT INTO community_members (community_id, user_id, role, status) VALUES ('c_sr_act', 'u_srch_b', 'member', 'active')"
        )
        conn.commit()
        conn.close()

        excluded = {"c_sr_closed", "c_sr_arch", "c_sr_hidden", "c_sr_removed", "c_sr_susp"}
        excluded_names_upper = {"AURORA CLOSED HUB", "AURORA ARCHIVED HUB", "AURORA SUSPENDED HUB"}

        # Cross-user consistency: community-wide moderation/closure hides from ALL users (tok_a & tok_b)
        for tok, expected_joined_act in ((tok_a, False), (tok_b, True)):
            st_q, res_q = self._req("/api/search?q=Aurora&type=all", token=tok)
            self.assertEqual(st_q, 200)
            comm_ids = {c["id"] for c in res_q["communities"]}
            self.assertEqual(comm_ids, {"c_sr_act", "c_sr_null"})
            self.assertTrue(comm_ids.isdisjoint(excluded))

            place_names = {p["name"] for p in res_q["places"]}
            sector_names = {s["name"] for s in res_q["sectors"]}
            self.assertTrue(place_names.isdisjoint(excluded_names_upper))
            self.assertTrue(sector_names.isdisjoint(excluded_names_upper))

            act_map = {c["id"]: c for c in res_q["communities"]}
            self.assertEqual(act_map["c_sr_act"]["is_joined"], expected_joined_act)

        # Unjoined user with campus="North City University" sees comm_1 in search as is_joined=False and Profile 0 communities
        st_ncu, res_ncu = self._req("/api/search?q=North%20City&type=communities", token=tok_a)
        self.assertEqual(st_ncu, 200)
        ncu_matches = [c for c in res_ncu["communities"] if c["id"] == "comm_1"]
        self.assertEqual(len(ncu_matches), 1)
        self.assertFalse(ncu_matches[0]["is_joined"])

        # Non-community search results (campuses, people) preserved cleanly
        st_camp, res_camp = self._req("/api/search?q=North&type=all", token=tok_a)
        self.assertEqual(st_camp, 200)
        self.assertIn("campuses", res_camp)
        self.assertIn("people", res_camp)

        _, me_a = self._req("/api/me", token=tok_a)
        self.assertEqual(me_a["user"]["joined_communities_count"], 0)
        self.assertEqual(self._render_profile_card_text(me_a["user"]), "0 communities")

    def _assert_no_hidden_leak(self, payload, secret_markers):
        serialized = json.dumps(payload).lower()
        for marker in secret_markers:
            self.assertNotIn(marker.lower(), serialized)

    def test_15_join_request_blocks_closed_archived_and_moderated_without_mutations(self):
        tok_owner = self._seed_user("u_jr_own", "jrown", campus="Standalone", is_creator=1)
        tok_user1 = self._seed_user("u_jr_u1", "jru1", campus="North City University")
        tok_susp = self._seed_user("u_jr_susp", "jrsusp", campus="Standalone")

        conn = self._db()
        specs = [
            ("c_jr_act", "Private Active Space JR", "active", "active"),
            ("c_jr_closed", "Private Closed Space JR", " Closed ", "active"),
            ("c_jr_arch", "Private Archived Space JR", "active", " ARCHIVED "),
            ("c_jr_hidden", "Secret Hidden Space JR", "active", " hidden "),
            ("c_jr_removed", "Secret Removed Space JR", "active", "REMOVED"),
            ("c_jr_susp", "Secret Suspended Space JR", "active", " SUSPENDED "),
        ]
        try:
            for cid, cname, st_val, mod_val in specs:
                conn.execute(
                    """INSERT INTO communities (id, name, type, description, city, creator_id, creator_handle, visibility, members_count, status, moderation_status)
                       VALUES (?, ?, 'Interest', 'Private JR space', 'Bengaluru', 'u_jr_own', 'jrown', 'private', 1, ?, ?)""",
                    (cid, cname, st_val, mod_val),
                )
                conn.execute(
                    "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, 'u_jr_own', 'owner', 'active')",
                    (cid,),
                )
                conn.execute(
                    """INSERT INTO community_invites (id, invite_code, inviter_user_id, community_id, expires_at, max_uses, accepted_count, status)
                       VALUES (?, ?, 'u_jr_own', ?, '2099-01-01T00:00:00Z', 5, 0, 'active')""",
                    (f"inv_{cid}", f"CODE_{cid}", cid),
                )
            # Inactive ('left') membership row on closed space must NOT be reactivated or changed
            conn.execute(
                "INSERT INTO community_members (community_id, user_id, role, status) VALUES ('c_jr_closed', 'u_jr_u1', 'member', 'left')"
            )
            # User-specific suspension for u_jr_susp ONLY on active c_jr_act
            conn.execute(
                "INSERT INTO community_suspensions (id, community_id, user_id, reason) VALUES ('susp_jr_u', 'c_jr_act', 'u_jr_susp', 'user susp')"
            )
            conn.commit()
        finally:
            conn.close()

        blocked = [
            ("c_jr_closed", 403, "COMMUNITY_CLOSED", ()),
            ("c_jr_arch", 403, "COMMUNITY_CLOSED", ()),
            ("c_jr_hidden", 404, "COMMUNITY_NOT_FOUND", ("Secret Hidden Space JR", "private")),
            ("c_jr_removed", 404, "COMMUNITY_NOT_FOUND", ("Secret Removed Space JR", "private")),
            ("c_jr_susp", 404, "COMMUNITY_NOT_FOUND", ("Secret Suspended Space JR", "private")),
        ]
        for cid, exp_st, exp_code, leak_markers in blocked:
            for body_extra in ({}, {"invite_code": f"CODE_{cid}"}):
                payload = {"community_id": cid}
                payload.update(body_extra)
                st, res = self._req("/api/community/join-request", method="POST", token=tok_user1, body=payload)
                self.assertEqual(st, exp_st, f"{cid} got {st}: {res}")
                self.assertFalse(res.get("success", True))
                self.assertEqual(res.get("code"), exp_code)
                if leak_markers:
                    self._assert_no_hidden_leak(res, leak_markers)

                conn = self._db()
                req_cnt = conn.execute(
                    "SELECT COUNT(*) FROM community_join_requests WHERE community_id = ? AND user_id = 'u_jr_u1'", (cid,)
                ).fetchone()[0]
                inv_used = conn.execute(
                    "SELECT accepted_count FROM community_invites WHERE id = ?", (f"inv_{cid}",)
                ).fetchone()[0]
                act_mem = conn.execute(
                    "SELECT COUNT(*) FROM community_members WHERE community_id = ? AND user_id = 'u_jr_u1' AND (status IS NULL OR status = 'active')", (cid,)
                ).fetchone()[0]
                conn.close()
                self.assertEqual(req_cnt, 0)
                self.assertEqual(inv_used, 0)
                self.assertEqual(act_mem, 0)

        # Suspended user u_jr_susp is rejected on active c_jr_act, while unrelated u_jr_u1 succeeds
        st_sp, res_sp = self._req("/api/community/join-request", method="POST", token=tok_susp, body={"community_id": "c_jr_act"})
        self.assertEqual(st_sp, 403)
        self.assertEqual(res_sp.get("code"), "COMMUNITY_SUSPENDED")

        st_ok, res_ok = self._req(
            "/api/community/join-request", method="POST", token=tok_user1,
            body={"community_id": "c_jr_act", "invite_code": "CODE_c_jr_act"}
        )
        self.assertEqual(st_ok, 201)
        self.assertEqual(res_ok.get("status"), "pending")

    def test_16_join_request_review_blocks_closed_archived_and_moderated_without_mutations(self):
        tok_owner = self._seed_user("u_rev_own", "revown", campus="Standalone", is_creator=1)
        tok_outsider = self._seed_user("u_rev_out", "revout", campus="Standalone")
        tok_cand = self._seed_user("u_rev_cand", "revcand", campus="North City University")

        conn = self._db()
        specs = [
            ("c_rv_act", "Review Active Hub", "active", "active"),
            ("c_rv_closed", "Review Closed Hub", " Closed ", "active"),
            ("c_rv_arch", "Review Archived Hub", "active", " ARCHIVED "),
            ("c_rv_hidden", "Secret Hidden Review", "active", " hidden "),
            ("c_rv_removed", "Secret Removed Review", "active", "REMOVED"),
            ("c_rv_susp", "Secret Suspended Review", "active", " suspended "),
        ]
        try:
            for cid, cname, st_val, mod_val in specs:
                conn.execute(
                    """INSERT INTO communities (id, name, type, description, city, creator_id, creator_handle, visibility, members_count, status, moderation_status)
                       VALUES (?, ?, 'Interest', 'Private RV space', 'Bengaluru', 'u_rev_own', 'revown', 'private', 1, ?, ?)""",
                    (cid, cname, st_val, mod_val),
                )
                conn.execute(
                    "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, 'u_rev_own', 'owner', 'active')",
                    (cid,),
                )
                conn.execute(
                    """INSERT INTO community_invites (id, invite_code, inviter_user_id, community_id, expires_at, max_uses, accepted_count, status)
                       VALUES (?, ?, 'u_rev_own', ?, '2099-01-01T00:00:00Z', 1, 0, 'active')""",
                    (f"inv_{cid}", f"RVCODE_{cid}", cid),
                )
                conn.execute(
                    """INSERT INTO community_join_requests (id, community_id, user_id, status, invite_code, created_at)
                       VALUES (?, ?, 'u_rev_cand', 'pending', ?, CURRENT_TIMESTAMP)""",
                    (f"req_{cid}", cid, f"RVCODE_{cid}"),
                )
            conn.commit()
        finally:
            conn.close()

        # Unauthorized outsider still gets 403 FORBIDDEN on active/closed; 404 on hidden/removed/suspended
        st_auth_cl, res_auth_cl = self._req(
            "/api/community/join-requests/review", method="POST", token=tok_outsider,
            body={"community_id": "c_rv_closed", "request_id": "req_c_rv_closed", "action": "approve"}
        )
        self.assertEqual(st_auth_cl, 403)
        self.assertEqual(res_auth_cl.get("code"), "FORBIDDEN")

        blocked = [
            ("c_rv_closed", 403, "COMMUNITY_CLOSED", ()),
            ("c_rv_arch", 403, "COMMUNITY_CLOSED", ()),
            ("c_rv_hidden", 404, "COMMUNITY_NOT_FOUND", ("Secret Hidden Review",)),
            ("c_rv_removed", 404, "COMMUNITY_NOT_FOUND", ("Secret Removed Review",)),
            ("c_rv_susp", 404, "COMMUNITY_NOT_FOUND", ("Secret Suspended Review",)),
        ]
        for cid, exp_st, exp_code, leak_markers in blocked:
            st, res = self._req(
                "/api/community/join-requests/review", method="POST", token=tok_owner,
                body={"community_id": cid, "request_id": f"req_{cid}", "action": "approve"}
            )
            self.assertEqual(st, exp_st, f"{cid} got {st}: {res}")
            self.assertFalse(res.get("success", True))
            self.assertEqual(res.get("code"), exp_code)
            if leak_markers:
                self._assert_no_hidden_leak(res, leak_markers)

            conn = self._db()
            req_row = conn.execute("SELECT status, reviewed_by FROM community_join_requests WHERE id = ?", (f"req_{cid}",)).fetchone()
            inv_row = conn.execute("SELECT accepted_count FROM community_invites WHERE id = ?", (f"inv_{cid}",)).fetchone()
            mem_cnt = conn.execute("SELECT COUNT(*) FROM community_members WHERE community_id = ? AND user_id = 'u_rev_cand'", (cid,)).fetchone()[0]
            notif_cnt = conn.execute("SELECT COUNT(*) FROM notifications WHERE user_id = 'u_rev_cand'").fetchone()[0]
            evt_cnt = conn.execute("SELECT COUNT(*) FROM community_invite_events WHERE invite_id = ?", (f"inv_{cid}",)).fetchone()[0]
            aud_cnt = conn.execute("SELECT COUNT(*) FROM moderation_audit_log WHERE community_id = ?", (cid,)).fetchone()[0]
            comm_mcnt = conn.execute("SELECT members_count FROM communities WHERE id = ?", (cid,)).fetchone()[0]
            conn.close()

            self.assertEqual(req_row["status"], "pending")
            self.assertEqual(req_row["reviewed_by"] or "", "")
            self.assertEqual(inv_row["accepted_count"], 0)
            self.assertEqual(mem_cnt, 0)
            self.assertEqual(notif_cnt, 0)
            self.assertEqual(evt_cnt, 0)
            self.assertEqual(aud_cnt, 0)
            self.assertEqual(comm_mcnt, 1)

        # Active community approval succeeds & updates membership, invite accepted_count, notification, and Profile count
        st_ok, res_ok = self._req(
            "/api/community/join-requests/review", method="POST", token=tok_owner,
            body={"community_id": "c_rv_act", "request_id": "req_c_rv_act", "action": "approve"}
        )
        self.assertEqual(st_ok, 200)
        self.assertTrue(res_ok.get("success"))

        # Re-reviewing already-approved request returns 409 REQUEST_ALREADY_REVIEWED
        st_dup, res_dup = self._req(
            "/api/community/join-requests/review", method="POST", token=tok_owner,
            body={"community_id": "c_rv_act", "request_id": "req_c_rv_act", "action": "approve"}
        )
        self.assertEqual(st_dup, 409)
        self.assertEqual(res_dup.get("code"), "REQUEST_ALREADY_REVIEWED")

        _, me_cand = self._req("/api/me", token=tok_cand)
        self.assertEqual(me_cand["user"]["joined_communities_count"], 1)
        self.assertEqual([c["id"] for c in me_cand["user"]["joined_communities"]], ["c_rv_act"])
        self.assertEqual(self._render_profile_card_text(me_cand["user"]), "1 community")

    def test_17_invite_accept_blocks_closed_archived_and_moderated_without_mutations(self):
        self._seed_user("u_ia_inviter", "iainviter", campus="Standalone", is_creator=1)
        tok_user1 = self._seed_user("u_ia_u1", "iau1", campus="North City University")
        tok_susp = self._seed_user("u_ia_susp", "iasusp", campus="Standalone")

        conn = self._db()
        specs = [
            ("c_ia_act", "Invite Accept Active", "active", "active"),
            ("c_ia_closed", "Invite Accept Closed", " Closed ", "active"),
            ("c_ia_arch", "Invite Accept Archived", "active", " ARCHIVED "),
            ("c_ia_hidden", "Secret Hidden Accept", "active", " hidden "),
            ("c_ia_removed", "Secret Removed Accept", "active", "REMOVED"),
            ("c_ia_susp", "Secret Suspended Accept", "active", " SUSPENDED "),
        ]
        try:
            for cid, cname, st_val, mod_val in specs:
                conn.execute(
                    """INSERT INTO communities (id, name, type, description, city, creator_id, creator_handle, visibility, members_count, status, moderation_status)
                       VALUES (?, ?, 'Interest', 'Invite accept test', 'Bengaluru', 'u_ia_inviter', 'iainviter', 'public', 1, ?, ?)""",
                    (cid, cname, st_val, mod_val),
                )
                conn.execute(
                    "INSERT INTO community_members (community_id, user_id, role, status) VALUES (?, 'u_ia_inviter', 'owner', 'active')",
                    (cid,),
                )
                conn.execute(
                    """INSERT INTO community_invites (id, invite_code, inviter_user_id, community_id, expires_at, max_uses, accepted_count, status)
                       VALUES (?, ?, 'u_ia_inviter', ?, '2099-01-01T00:00:00Z', 5, 0, 'active')""",
                    (f"inv_{cid}", f"IA_{cid.upper()}", cid),
                )
            # Expired invite on active & closed communities must still reject with INVITE_EXPIRED
            conn.execute(
                """INSERT INTO community_invites (id, invite_code, inviter_user_id, community_id, expires_at, max_uses, accepted_count, status)
                   VALUES ('inv_ia_exp_act', 'IA_EXPIRED_ACT', 'u_ia_inviter', 'c_ia_act', '2020-01-01T00:00:00Z', 5, 0, 'active')"""
            )
            conn.execute(
                """INSERT INTO community_invites (id, invite_code, inviter_user_id, community_id, expires_at, max_uses, accepted_count, status)
                   VALUES ('inv_ia_exp_cl', 'IA_EXPIRED_CL', 'u_ia_inviter', 'c_ia_closed', '2020-01-01T00:00:00Z', 5, 0, 'active')"""
            )
            # User-specific suspension for u_ia_susp ONLY on active c_ia_act
            conn.execute(
                "INSERT INTO community_suspensions (id, community_id, user_id, reason) VALUES ('susp_ia_u', 'c_ia_act', 'u_ia_susp', 'user susp')"
            )
            conn.commit()
        finally:
            conn.close()

        blocked = [
            ("c_ia_closed", 403, "COMMUNITY_CLOSED", ()),
            ("c_ia_arch", 403, "COMMUNITY_CLOSED", ()),
            ("c_ia_hidden", 404, "COMMUNITY_NOT_FOUND", ("Secret Hidden Accept",)),
            ("c_ia_removed", 404, "COMMUNITY_NOT_FOUND", ("Secret Removed Accept",)),
            ("c_ia_susp", 404, "COMMUNITY_NOT_FOUND", ("Secret Suspended Accept",)),
        ]
        for cid, exp_st, exp_code, leak_markers in blocked:
            code = f"IA_{cid.upper()}"
            st, res = self._req("/api/invite/accept", method="POST", token=tok_user1, body={"invite_code": code})
            self.assertEqual(st, exp_st, f"{cid} got {st}: {res}")
            self.assertFalse(res.get("success", True))
            self.assertEqual(res.get("code"), exp_code)
            if leak_markers:
                self._assert_no_hidden_leak(res, leak_markers)

            conn = self._db()
            inv_cnt = conn.execute("SELECT accepted_count FROM community_invites WHERE invite_code = ?", (code,)).fetchone()[0]
            mem_cnt = conn.execute("SELECT COUNT(*) FROM community_members WHERE community_id = ? AND user_id = 'u_ia_u1'", (cid,)).fetchone()[0]
            evt_cnt = conn.execute("SELECT COUNT(*) FROM community_invite_events WHERE invite_code = ?", (code,)).fetchone()[0]
            notif_cnt = conn.execute("SELECT COUNT(*) FROM notifications WHERE user_id = 'u_ia_inviter'").fetchone()[0]
            comm_mcnt = conn.execute("SELECT members_count FROM communities WHERE id = ?", (cid,)).fetchone()[0]
            conn.close()

            self.assertEqual(inv_cnt, 0)
            self.assertEqual(mem_cnt, 0)
            self.assertEqual(evt_cnt, 0)
            self.assertEqual(notif_cnt, 0)
            self.assertEqual(comm_mcnt, 1)

        # Expired & invalid invites remain rejected
        for bad_code, exp_st, exp_code in (
            ("IA_EXPIRED_ACT", 400, "INVITE_EXPIRED"),
            ("IA_EXPIRED_CL", 400, "INVITE_EXPIRED"),
            ("DOES_NOT_EXIST_99", 404, None),
        ):
            st_b, res_b = self._req("/api/invite/accept", method="POST", token=tok_user1, body={"invite_code": bad_code})
            self.assertEqual(st_b, exp_st)
            if exp_code:
                self.assertEqual(res_b.get("code"), exp_code)

        # User-specific suspension blocks u_ia_susp on active c_ia_act without blocking unrelated u_ia_u1
        st_sp, res_sp = self._req("/api/invite/accept", method="POST", token=tok_susp, body={"invite_code": "IA_C_IA_ACT"})
        self.assertEqual(st_sp, 403)
        self.assertEqual(res_sp.get("code"), "COMMUNITY_SUSPENDED")

        _, me_before = self._req("/api/me", token=tok_user1)
        self.assertEqual(me_before["user"]["joined_communities_count"], 0)
        self.assertEqual(self._render_profile_card_text(me_before["user"]), "0 communities")

        st_ok, res_ok = self._req("/api/invite/accept", method="POST", token=tok_user1, body={"invite_code": "IA_C_IA_ACT"})
        self.assertEqual(st_ok, 200)
        self.assertTrue(res_ok.get("success"))
        self.assertEqual(res_ok.get("community_id"), "c_ia_act")

        conn = self._db()
        inv_after = conn.execute("SELECT accepted_count FROM community_invites WHERE invite_code = 'IA_C_IA_ACT'").fetchone()[0]
        notif_after = conn.execute("SELECT COUNT(*) FROM notifications WHERE user_id = 'u_ia_inviter'").fetchone()[0]
        conn.close()
        self.assertEqual(inv_after, 1)
        self.assertEqual(notif_after, 1)

        _, me_after = self._req("/api/me", token=tok_user1)
        self.assertEqual(me_after["user"]["joined_communities_count"], 1)
        self.assertEqual([c["id"] for c in me_after["user"]["joined_communities"]], ["c_ia_act"])
        self.assertEqual(self._render_profile_card_text(me_after["user"]), "1 community")


if __name__ == "__main__":
    unittest.main(verbosity=2)
