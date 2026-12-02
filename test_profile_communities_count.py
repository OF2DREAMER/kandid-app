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

        # Real Profile UI renderer hides count as "Spaces you're part of." (never "1 community")
        self.assertEqual(self._render_profile_card_text(me["user"]), "Spaces you're part of.")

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
        self.assertEqual(self._render_profile_card_text(me["user"]), "Spaces you're part of.")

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
        self.assertEqual(self._render_profile_card_text(me2["user"]), "Spaces you're part of.")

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
        self.assertEqual(self._render_profile_card_text(me["user"]), "Spaces you're part of.")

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
        self.assertEqual(res["initialDesc"], "Spaces you're part of.")
        self.assertEqual(res["afterJoin1Optimistic"], "1 community")
        self.assertEqual(res["afterJoin1Backend"], "1 community")
        self.assertEqual(res["afterJoin2Optimistic"], "2 communities")
        self.assertEqual(res["afterJoin2Backend"], "2 communities")
        self.assertEqual(res["afterLeave1Optimistic"], "1 community")
        self.assertEqual(res["afterLeave1Backend"], "1 community")
        self.assertEqual(res["afterLeave0Optimistic"], "Spaces you're part of.")
        self.assertEqual(res["afterLeave0Backend"], "Spaces you're part of.")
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
