#!/usr/bin/env node
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const jsSrc = fs.readFileSync(path.join(__dirname, 'app_core.js'), 'utf8');
const htmlSrc = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8');

let passed = 0;
let failed = 0;

function check(label, cond, detail) {
  if (cond) {
    console.log('  PASS:', label);
    passed += 1;
  } else {
    console.error('  FAIL:', label, detail || '');
    failed += 1;
  }
}

function sliceBetween(src, startMarker, endMarker) {
  const s = src.indexOf(startMarker);
  if (s < 0) throw new Error('Missing start marker: ' + startMarker);
  const e = src.indexOf(endMarker, s);
  if (e < 0) throw new Error('Missing end marker: ' + endMarker);
  return src.slice(s, e + endMarker.length);
}

console.log('=== IN-APP BROWSER BACK NAVIGATION REGRESSION TESTS ===\n');

// 1. Static check: every registered overlay ID exists in index.html
const navSrc = sliceBetween(
  jsSrc,
  '(function initKandidBrowserHistoryNav() {',
  '  window._kandidNav = {'
);
const idMatches = [...navSrc.matchAll(/\{\s*id:\s*'([^']+)'/g)].map((m) => m[1]);
const missingIds = idMatches.filter((id) => !htmlSrc.includes('id="' + id + '"'));
check(
  'All ' + idMatches.length + ' registered overlay IDs exist in index.html',
  idMatches.length >= 35 && missingIds.length === 0,
  missingIds.length ? 'Missing: ' + missingIds.join(', ') : ''
);

// Extract complete IIFE for VM execution
const fullNavStart = jsSrc.indexOf('// =====================================================================\n// IN-APP BROWSER BACK BUTTON & HISTORY COORDINATOR');
const fullNavEnd = jsSrc.indexOf('})();', fullNavStart) + 5;
const fullNavCode = jsSrc.slice(fullNavStart, fullNavEnd);

function makeNavEnv(opts) {
  opts = opts || {};
  const els = new Map();
  let observerCb = null;
  let queuedTasks = [];

  function makeClassList(initial) {
    const set = new Set(initial || []);
    return {
      add(...cls) { cls.forEach((c) => set.add(c)); },
      remove(...cls) { cls.forEach((c) => set.delete(c)); },
      contains(c) { return set.has(c); }
    };
  }

  function regEl(id, display, classes) {
    const el = {
      id,
      style: { display: display || 'none' },
      classList: makeClassList(classes)
    };
    els.set(id, el);
    return el;
  }

  // Core screens & overlays
  regEl('onboardingFlow', opts.onboarding ? 'flex' : 'none');
  regEl('screen-entry', opts.onboarding ? 'flex' : 'none', opts.onboarding ? ['kandid-screen', 'active'] : ['kandid-screen']);
  regEl('screen-login', 'none', ['kandid-screen']);
  regEl('screen-feed', 'block', ['app-screen', 'active']);
  regEl('momentDetailModal', 'none');
  regEl('storyShareModal', 'none');
  regEl('chatActionSheetModal', 'flex', ['hidden']);
  regEl('chatPrivacyModalContainer', 'flex', ['hidden']);
  regEl('cameraStudioModal', 'none', ['hidden', 'translate-y-full']);
  regEl('reviewContentStream', 'none');
  regEl('state-newmsg', 'block', ['hidden']);
  regEl('search-activity-sheet', 'block', ['hidden']);
  idMatches.forEach((id) => {
    if (!els.has(id)) regEl(id, 'none');
  });

  // Simulated browser History API
  const entries = [{ state: null, url: opts.initialUrl || 'https://kindid.in/' }];
  let cursor = 0;
  const historyCalls = [];
  const listeners = {};
  const closedLog = [];
  const restoredLog = [];

  function dispatchPopstate(newState) {
    const handlers = listeners.popstate || [];
    handlers.forEach((fn) => fn({ state: newState }));
  }

  const sandbox = {
    console,
    state: {
      activeScreen: opts.onboarding ? 'entry' : 'feed',
      activeCircle: 'foryou',
      activePeerUserId: '',
      activeCommunityId: '',
      activeCommunity: '',
      activeChatUser: '',
      activeChatPartner: null,
      activeCollectiveMemoryId: '',
      token: opts.onboarding ? null : 'tok-1'
    },
    queueMicrotask(fn) { queuedTasks.push(fn); },
    Promise,
    Object,
    String,
    Math,
    MutationObserver: class MockMutationObserver {
      constructor(cb) { observerCb = cb; }
      observe() {}
    },
    document: {
      readyState: 'complete',
      title: 'Kindid',
      getElementById(id) { return els.get(id) || null; },
      querySelector(sel) {
        if (sel === '.kandid-screen.active') {
          for (const el of els.values()) {
            if (el.classList.contains('kandid-screen') && el.classList.contains('active')) return el;
          }
        }
        return null;
      },
      addEventListener() {}
    },
    window: null
  };

  sandbox.window = {
    location: { href: opts.initialUrl || 'https://kindid.in/' },
    history: {
      get state() { return entries[cursor] ? entries[cursor].state : null; },
      get length() { return entries.length; },
      replaceState(st, title, url) {
        entries[cursor] = { state: st, url: url || entries[cursor].url };
        historyCalls.push({ type: 'replace', cursor, depth: st && st.__kandidDepth, st });
      },
      pushState(st, title, url) {
        entries.splice(cursor + 1);
        entries.push({ state: st, url: url || 'https://kindid.in/' });
        cursor = entries.length - 1;
        historyCalls.push({ type: 'push', cursor, depth: st && st.__kandidDepth, st });
      },
      go(delta) {
        historyCalls.push({ type: 'go', delta });
        const nextIdx = cursor + delta;
        if (nextIdx >= 0 && nextIdx < entries.length) {
          cursor = nextIdx;
          dispatchPopstate(entries[cursor].state);
        }
      }
    },
    getComputedStyle(el) { return { display: el.style.display || 'block' }; },
    addEventListener(ev, fn) {
      listeners[ev] = listeners[ev] || [];
      listeners[ev].push(fn);
    },
    switchScreenView(scr) {
      const prev = sandbox.state.activeScreen;
      sandbox.state.activeScreen = scr;
      restoredLog.push('switchScreenView:' + scr);
      sandbox.window._kandidNav.onScreenSwitch(scr, prev);
    },
    selectSubTab(circle) {
      const prev = sandbox.state.activeCircle;
      sandbox.state.activeCircle = circle;
      if (sandbox.state.activeScreen !== 'feed') sandbox.window.switchScreenView('feed');
      restoredLog.push('selectSubTab:' + circle);
      sandbox.window._kandidNav.onCircleSwitch(circle, prev);
    },
    switchScreen(screenId) {
      for (const el of els.values()) {
        if (el.classList.contains('kandid-screen')) {
          el.classList.remove('active');
          el.style.display = 'none';
        }
      }
      const target = els.get('screen-' + screenId);
      if (target) {
        target.classList.add('active');
        target.style.display = 'flex';
      }
      restoredLog.push('switchScreen:' + screenId);
      sandbox.window._kandidNav.onOnboardingSwitch(screenId);
    },
    openUserProfile(uid) {
      const prev = sandbox.state.activeScreen;
      sandbox.state.activePeerUserId = uid;
      sandbox.state.activeScreen = 'peer-profile';
      restoredLog.push('openUserProfile:' + uid);
      sandbox.window._kandidNav.onScreenSwitch('peer-profile', prev);
    },
    openChatThread(uid, name) {
      const prev = sandbox.state.activeScreen;
      sandbox.state.activeChatUser = uid;
      sandbox.state.activeChatPartner = { id: uid, name: name || 'Peer' };
      sandbox.state.activeScreen = 'chat-conversation';
      restoredLog.push('openChatThread:' + uid);
      sandbox.window._kandidNav.onScreenSwitch('chat-conversation', prev);
    },
    closeMomentDetail() {
      els.get('momentDetailModal').style.display = 'none';
      closedLog.push('momentDetailModal');
    },
    closeStoryShareModal() {
      els.get('storyShareModal').style.display = 'none';
      closedLog.push('storyShareModal');
    },
    closeChatActionMenu() {
      els.get('chatActionSheetModal').classList.add('hidden');
      closedLog.push('chatActionSheetModal');
    },
    closeChatPrivacyModal() {
      els.get('chatPrivacyModalContainer').classList.add('hidden');
      closedLog.push('chatPrivacyModalContainer');
    },
    closeCameraStudio() {
      const m = els.get('cameraStudioModal');
      m.classList.add('translate-y-full');
      m.classList.add('hidden');
      closedLog.push('cameraStudioModal');
    },
    closeMomentReview() {
      els.get('reviewContentStream').style.display = 'none';
      sandbox.window.selectSubTab(sandbox.state.activeCircle || 'foryou');
      closedLog.push('reviewContentStream');
    },
    exitChatNewMsgState() {
      els.get('state-newmsg').classList.add('hidden');
      closedLog.push('state-newmsg');
    }
  };

  vm.createContext(sandbox);
  vm.runInContext(fullNavCode, sandbox);

  function flushMicrotasks() {
    while (queuedTasks.length) {
      const fn = queuedTasks.shift();
      fn();
    }
  }

  function triggerMutation() {
    if (observerCb) observerCb([]);
    flushMicrotasks();
  }

  function pressPhoneBack() {
    if (cursor <= 0) return false;
    cursor -= 1;
    dispatchPopstate(entries[cursor].state);
    triggerMutation();
    return true;
  }

  return {
    sandbox,
    els,
    entries,
    get cursor() { return cursor; },
    historyCalls,
    closedLog,
    restoredLog,
    triggerMutation,
    pressPhoneBack,
    flushMicrotasks
  };
}

// ── Test 1: Boot anchors root at depth 0 without extra push ─────────────
{
  const env = makeNavEnv();
  check(
    'Boot replaces state at depth 0 without pushing any back entry',
    env.entries.length === 1 && env.cursor === 0 &&
      env.entries[0].state.__kandidDepth === 0 &&
      env.historyCalls.filter((c) => c.type === 'push').length === 0
  );
}

// ── Test 2: Option A tab/sub-tab sequence + dedupe + Back unwind ────────
{
  const env = makeNavEnv();
  env.sandbox.window.selectSubTab('nearby');
  env.sandbox.window.switchScreenView('search');
  env.sandbox.window.switchScreenView('search'); // duplicate should not push
  env.sandbox.window.switchScreenView('chat-home');
  check(
    'Tab switches push step-by-step history and dedupe repeated clicks (depth 3)',
    env.entries.length === 4 && env.cursor === 3 &&
      env.entries[3].state.screen === 'chat-home'
  );

  env.pressPhoneBack();
  check('1st Back returns from chat-home to search', env.sandbox.state.activeScreen === 'search' && env.cursor === 2);
  env.pressPhoneBack();
  check('2nd Back returns from search to feed:nearby', env.sandbox.state.activeScreen === 'feed' && env.sandbox.state.activeCircle === 'nearby' && env.cursor === 1);
  env.pressPhoneBack();
  check('3rd Back returns from feed:nearby to feed:foryou root', env.sandbox.state.activeScreen === 'feed' && env.sandbox.state.activeCircle === 'foryou' && env.cursor === 0);
  check('Next Back reaches browser exit (cursor === 0)', env.cursor === 0 && !env.pressPhoneBack());
}

// ── Test 3: Stacked overlays unwind topmost first via Phone Back ────────
{
  const env = makeNavEnv();
  env.sandbox.window.switchScreenView('search');
  env.els.get('momentDetailModal').style.display = 'flex';
  env.triggerMutation();
  env.els.get('storyShareModal').style.display = 'flex';
  env.triggerMutation();
  check('Opening two stacked modals pushes two overlay history entries (depth 3)', env.cursor === 3 && env.entries.length === 4);

  env.pressPhoneBack();
  check(
    '1st Phone Back closes topmost storyShareModal while keeping momentDetailModal and search open',
    env.els.get('storyShareModal').style.display === 'none' &&
      env.els.get('momentDetailModal').style.display === 'flex' &&
      env.sandbox.state.activeScreen === 'search' &&
      env.cursor === 2
  );

  env.pressPhoneBack();
  check(
    '2nd Phone Back closes momentDetailModal while staying on search',
    env.els.get('momentDetailModal').style.display === 'none' &&
      env.sandbox.state.activeScreen === 'search' &&
      env.cursor === 1
  );
}

// ── Test 4: Same-tick replace modal (closeChatActionMenu; openChatPrivacy)
{
  const env = makeNavEnv();
  env.sandbox.window.openChatThread('u2', 'Sam');
  env.els.get('chatActionSheetModal').classList.remove('hidden');
  env.triggerMutation();
  const depthBeforeSwap = env.cursor;

  // Compound click: close menu then open privacy sheet in same turn
  env.sandbox.window.closeChatActionMenu();
  env.els.get('chatPrivacyModalContainer').classList.remove('hidden');
  env.triggerMutation();

  check(
    'Closing one modal and opening another in same tick replaces entry without closing the new modal',
    env.cursor === depthBeforeSwap &&
      env.els.get('chatActionSheetModal').classList.contains('hidden') &&
      !env.els.get('chatPrivacyModalContainer').classList.contains('hidden')
  );

  env.pressPhoneBack();
  check(
    'Phone Back closes replacement chatPrivacyModalContainer cleanly',
    env.els.get('chatPrivacyModalContainer').classList.contains('hidden') &&
      env.sandbox.state.activeScreen === 'chat-conversation'
  );
}

// ── Test 5: In-app X close syncs history cleanly (zero ghost step) ─────
{
  const env = makeNavEnv();
  env.sandbox.window.switchScreenView('search');
  env.els.get('momentDetailModal').style.display = 'flex';
  env.triggerMutation();
  check('Modal opened at depth 2', env.cursor === 2);

  // User taps in-app X button
  env.sandbox.window.closeMomentDetail();
  env.triggerMutation();
  check(
    'Closing modal via X unwinds browser cursor back to search (depth 1, zero ghost entry)',
    env.cursor === 1 && env.entries[env.cursor].state.screen === 'search'
  );

  // Next Phone Back immediately goes back from search -> feed!
  env.pressPhoneBack();
  check(
    'Immediate Phone Back after in-app X close navigates cleanly from search to feed',
    env.sandbox.state.activeScreen === 'feed' && env.cursor === 0
  );
}

// ── Test 6: Sub-screen UI back button avoids circular duplicates ────────
{
  const env = makeNavEnv();
  env.sandbox.window.switchScreenView('notifications');
  check('Notifications opens at depth 1', env.cursor === 1);
  // Header Back calls switchScreenView('feed')
  env.sandbox.window.switchScreenView('feed');
  env.flushMicrotasks();
  check(
    'UI Back from sub-screen unwinds stack to depth 0 instead of pushing duplicate feed',
    env.cursor === 0 && env.sandbox.state.activeScreen === 'feed' &&
      env.sandbox.window._kandidNav.getStateSnapshot().stack.length === 1
  );
}

// ── Test 7: Camera -> Moment Review -> Phone Back restores circle ───────
{
  const env = makeNavEnv();
  env.sandbox.window.selectSubTab('nearby'); // depth 1
  const cam = env.els.get('cameraStudioModal');
  cam.style.display = 'flex';
  cam.classList.remove('hidden');
  cam.classList.remove('translate-y-full');
  env.triggerMutation();
  check('Camera Studio pushes depth 2', env.cursor === 2);

  // Snapshot transitions Camera Studio -> Review
  env.sandbox.window.closeCameraStudio();
  env.els.get('reviewContentStream').style.display = 'block';
  env.triggerMutation();
  check('Camera -> Review coalesces at depth 2', env.cursor === 2);

  // Phone Back closes Moment Review cleanly and keeps user on nearby (depth 1)
  env.pressPhoneBack();
  check(
    'Phone Back closes Moment Review and keeps user on feed:nearby without circular re-push',
    env.els.get('reviewContentStream').style.display === 'none' &&
      env.sandbox.state.activeScreen === 'feed' &&
      env.sandbox.state.activeCircle === 'nearby' &&
      env.cursor === 1
  );
}

// ── Test 8: Deep context restore (search -> peer-profile -> chat -> back)
{
  const env = makeNavEnv();
  env.sandbox.window.switchScreenView('search'); // depth 1
  env.sandbox.window.openUserProfile('u_alice'); // depth 2
  env.sandbox.window.openChatThread('u_alice', 'Alice'); // depth 3
  env.restoredLog.length = 0;

  env.pressPhoneBack();
  check(
    'Phone Back from chat-conversation opened from peer-profile restores Alice profile at depth 2',
    env.cursor === 2 &&
      env.sandbox.state.activeScreen === 'peer-profile' &&
      env.sandbox.state.activePeerUserId === 'u_alice' &&
      env.restoredLog.includes('openUserProfile:u_alice')
  );
}

// ── Test 9: Onboarding -> Auth login resets back stack to depth 0 ──────
{
  const env = makeNavEnv({ onboarding: true });
  env.sandbox.window.switchScreen('login'); // depth 1
  check('Onboarding forward step pushes depth 1', env.cursor === 1);

  env.pressPhoneBack();
  check('Phone Back in onboarding returns to entry screen', env.cursor === 0 && env.els.get('screen-entry').classList.contains('active'));

  env.sandbox.window.switchScreen('login'); // depth 1 again
  // Complete login -> hide onboardingFlow & switchScreenView('feed')
  env.sandbox.state.token = 'tok-live';
  env.els.get('onboardingFlow').style.display = 'none';
  env.triggerMutation();
  env.sandbox.window.switchScreenView('feed');
  env.flushMicrotasks();
  check(
    'Completing login resets history back stack to authenticated feed root at depth 0',
    env.cursor === 0 &&
      env.sandbox.state.activeScreen === 'feed' &&
      env.sandbox.window._kandidNav.getStateSnapshot().stack.length === 1 &&
      env.sandbox.window._kandidNav.getStateSnapshot().stack[0].kind === 'tab'
  );
}

// ── Test 10: Scoped overlay (state-newmsg) closes cleanly on Back ───────
{
  const env = makeNavEnv();
  env.sandbox.window.switchScreenView('chat-home'); // depth 1
  env.els.get('state-newmsg').classList.remove('hidden');
  env.triggerMutation();
  check('Chat New Message state pushes depth 2', env.cursor === 2);

  env.pressPhoneBack();
  check(
    'Phone Back exits New Message state back to Chat Inbox without leaving chat-home',
    env.els.get('state-newmsg').classList.contains('hidden') &&
      env.sandbox.state.activeScreen === 'chat-home' &&
      env.cursor === 1
  );
}

console.log(`\nChecks: ${passed + failed} | Passed: ${passed} | Failed: ${failed}`);
if (failed > 0) process.exit(1);
