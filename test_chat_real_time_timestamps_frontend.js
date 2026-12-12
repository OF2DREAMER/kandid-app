#!/usr/bin/env node
/**
 * Focused frontend regressions for real-time Chat timestamps, timezone/PG offset
 * parsing, live ticker updates, real-time send/receive conversation list sync,
 * chronological ordering, and duplicate prevention.
 *
 * Extracts the REAL functions from app_core.js and runs them against a fake clock
 * and minimal fake DOM/storage. Never reads/modifies databases or starts a server.
 */

'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');
const { execFileSync } = require('child_process');

const SRC = fs.readFileSync(path.join(__dirname, 'app_core.js'), 'utf8');

function sliceBetween(startMarker, endMarker) {
  const start = SRC.indexOf(startMarker);
  if (start === -1) throw new Error('Missing start marker: ' + startMarker);
  const end = SRC.indexOf(endMarker, start + startMarker.length);
  if (end === -1) throw new Error('Missing end marker: ' + endMarker);
  return SRC.slice(start, end);
}

let pass = 0;
let fail = 0;
function check(name, cond, detail) {
  if (cond) {
    pass++;
    console.log('  PASS ' + name);
  } else {
    fail++;
    console.error('  FAIL ' + name + (detail === undefined ? '' : ' :: ' + JSON.stringify(detail)));
  }
}

// Local calendar baseline helper: 2026-12-12 14:30:00 LOCAL
function makeLocalNowDate(y = 2026, m = 11, d = 12, hh = 14, mm = 30, ss = 0) {
  return new Date(y, m, d, hh, mm, ss, 0);
}

function createHarness(initialNowMs) {
  let clockNow = initialNowMs;
  class FakeDate extends Date {
    constructor(...args) {
      if (args.length === 0) super(clockNow);
      else super(...args);
    }
    static now() {
      return clockNow;
    }
  }

  const intervals = [];
  const clearedIds = [];
  const docListeners = {};
  const winListeners = {};
  const storageMap = new Map();

  function makeElement(tag) {
    const el = {
      tagName: tag.toUpperCase(),
      children: [],
      parentNode: null,
      attributes: {},
      dataset: {},
      className: '',
      _text: '',
      _html: '',
      _writes: 0,
      listeners: {},
      classList: {
        _set: new Set(),
        add(c) { this._set.add(c); },
        remove(c) { this._set.delete(c); },
        contains(c) { return this._set.has(c); }
      },
      style: {},
      value: '',
      setAttribute(k, v) { this.attributes[k] = String(v); },
      getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; },
      addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); },
      appendChild(child) {
        if (child.parentNode) child.parentNode.removeChild(child);
        child.parentNode = this;
        this.children.push(child);
        return child;
      },
      removeChild(child) {
        const i = this.children.indexOf(child);
        if (i >= 0) this.children.splice(i, 1);
        child.parentNode = null;
        return child;
      },
      closest(sel) {
        if (sel === 'article') {
          let cur = this;
          while (cur) {
            if (cur.tagName === 'ARTICLE') return cur;
            cur = cur.parentNode;
          }
        }
        return null;
      },
      querySelectorAll(sel) {
        if (sel !== '[data-chat-convo-time][data-created-at]') return [];
        const out = [];
        function walk(node) {
          for (const ch of node.children || []) {
            if (ch.attributes && ch.attributes['data-chat-convo-time'] && ch.attributes['data-created-at']) {
              out.push(ch);
            }
            walk(ch);
          }
        }
        walk(this);
        return out;
      },
      get textContent() { return this._text; },
      set textContent(v) { this._text = String(v); },
    };
    Object.defineProperty(el, 'innerHTML', {
      get() { return this._html; },
      set(v) {
        this._html = String(v);
        this._writes++;
        this.children = [];
        // Lightweight parse of <span ... data-chat-convo-time="1" data-created-at="...">label</span>
        const re = /<span[^>]*data-chat-convo-time="1"[^>]*data-created-at="([^"]*)"[^>]*>([^<]*)<\/span>/g;
        let m;
        while ((m = re.exec(this._html)) !== null) {
          const span = makeElement('span');
          span.setAttribute('data-chat-convo-time', '1');
          span.setAttribute('data-created-at', m[1]);
          span.textContent = m[2];
          span.parentNode = this;
          this.children.push(span);
        }
      },
    });
    return el;
  }

  const listContainer = makeElement('div');
  listContainer.id = 'chatConversationsList';
  const searchInput = makeElement('input');
  searchInput.id = 'chatSearchInput';
  const badgeEl = makeElement('span');
  badgeEl.id = 'chatUnreadBadge';
  const historyEl = makeElement('div');
  historyEl.id = 'chatMessageHistoryV2';

  const elementsById = {
    chatConversationsList: listContainer,
    chatSearchInput: searchInput,
    chatUnreadBadge: badgeEl,
    chatMessageHistoryV2: historyEl,
  };

  const doc = {
    hidden: false,
    hasFocus: () => true,
    getElementById: (id) => elementsById[id] || null,
    createElement: (tag) => makeElement(tag),
    addEventListener(t, fn) { (docListeners[t] = docListeners[t] || []).push(fn); },
    dispatch(t) { (docListeners[t] || []).forEach((fn) => fn()); },
  };
  const win = {
    addEventListener(t, fn) { (winListeners[t] = winListeners[t] || []).push(fn); },
    dispatch(t) { (winListeners[t] || []).forEach((fn) => fn()); },
  };

  const state = {
    activeScreen: 'chat-home',
    currentUser: { id: 'u_me', name: 'Me', handle: 'me' },
    activeChatUser: null,
    activeChatPartner: null,
    chatPendingSends: {},
    chatLoadedMessages: [],
    chatOlderMessages: [],
    chatHiddenIds: [],
    chatLoadToken: 0,
    chatInboxLoadToken: 0,
  };
  const _chatPollState = {
    badgeTickAt: 0,
    badgeLastAt: 0,
    unreadInFlight: false,
    unreadLastAt: 0,
    inboxInFlight: false,
    threadInFlight: false,
    foregroundAt: 0,
  };

  const apiCalls = [];
  let apiHandler = async () => ({ success: true });

  const tsShared = sliceBetween('function normalizeMomentTimestampZone(', 'function formatFeedCardTime(');
  const cacheBlock = sliceBetween('var CHAT_CACHE_PREFIX =', 'function isUserOnline(');
  const convoBlock = sliceBetween('var cachedChatConversations =', 'async function startNewChatFromConnections() {');

  const ctx = {
    window: win,
    document: doc,
    Date: FakeDate,
    Math,
    String,
    Number,
    Object,
    Array,
    JSON,
    Promise,
    isNaN,
    console,
    state,
    _chatPollState,
    chatHomeCurrentState: 'populated',
    localStorage: {
      getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
      setItem: (k, v) => storageMap.set(k, String(v)),
      removeItem: (k) => storageMap.delete(k),
      get length() { return storageMap.size; },
      key: (i) => Array.from(storageMap.keys())[i] || null,
    },
    sessionStorage: {
      getItem: () => null,
      setItem: () => {},
    },
    setInterval(fn, ms) {
      const id = intervals.length + 1;
      intervals.push({ id, fn, ms, cleared: false });
      return id;
    },
    clearInterval(id) {
      clearedIds.push(id);
      intervals.forEach((entry) => { if (entry.id === id) entry.cleared = true; });
    },
    escapeHtml: (s) => String(s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'),
    getActiveUserId: () => state.currentUser ? state.currentUser.id : '',
    getChatSkeletonHTML: () => '<div>loading</div>',
    apiRequest: async (url, opts) => {
      apiCalls.push({ url, opts: opts || {} });
      return apiHandler(url, opts);
    },
    updatePendingRequestsUI: () => {},
    openChatThread: () => {},
    setChatHomeState: (s) => { ctx.chatHomeCurrentState = s; },
    renderChatMessages: () => {},
  };

  vm.createContext(ctx);
  vm.runInContext(
    tsShared + '\n' + cacheBlock + '\n' + convoBlock + '\nfunction getCachedConvos(){ return cachedChatConversations; }\nfunction setCachedConvos(v){ cachedChatConversations = v; }',
    ctx
  );

  // Also test standalone extraction of formatChatTime WITHOUT parseMomentTimestamp in scope
  const formatOnlySrc = sliceBetween('function formatChatTime(isoString) {', '\nfunction setChatHomeState(');
  const standaloneFormatChatTime = vm.runInContext(
    '(function(){ var Date = FakeDate; ' + formatOnlySrc + ' return formatChatTime; })()',
    vm.createContext({ FakeDate, Date: FakeDate, Math, String, isNaN })
  );

  return {
    ctx,
    doc,
    win,
    listContainer,
    searchInput,
    state,
    _chatPollState,
    storageMap,
    intervals,
    clearedIds,
    apiCalls,
    setApiHandler: (fn) => { apiHandler = fn; },
    setNow: (ms) => { clockNow = ms; },
    advanceSec: (s) => { clockNow += s * 1000; },
    standaloneFormatChatTime,
  };
}

async function runTests() {
  console.log('\n=== CHAT REAL-TIME TIMESTAMPS FRONTEND REGRESSIONS ===');

  const nowLocal = makeLocalNowDate(2026, 11, 12, 14, 30, 0); // Dec 12, 2026 14:30:00 local
  const h = createHarness(nowLocal.getTime());
  const f = h.ctx.formatChatTime;
  const fStandalone = h.standaloneFormatChatTime;

  console.log('\n--- 1. Relative timestamp ladder (now, Xm, Xh, Yesterday, Oct 26, Oct 26, 2025) ---');
  const secAgo = (s) => new Date(nowLocal.getTime() - s * 1000).toISOString();
  check('< 1 min -> now', f(secAgo(0)) === 'now' && f(secAgo(59)) === 'now', f(secAgo(59)));
  check('1m -> 1m', f(secAgo(60)) === '1m', f(secAgo(60)));
  check('59m -> 59m', f(secAgo(59 * 60 + 50)) === '59m');
  check('60m -> 1h', f(secAgo(3600)) === '1h');
  check('23h59m -> 23h', f(secAgo(23 * 3600 + 59 * 60)) === '23h');

  // Previous calendar day (>24h): Dec 11, 2026 09:00 local (29h30m ago)
  const yestLocal = makeLocalNowDate(2026, 11, 11, 9, 0, 0).toISOString();
  check('previous local calendar day -> Yesterday', f(yestLocal) === 'Yesterday', f(yestLocal));

  // Cross midnight test for "23h -> Yesterday when local calendar day changes":
  // Sent Dec 11 10:00 AM local. At Dec 12 09:30 AM (23.5h) -> 23h. At Dec 12 10:00 AM (24h, dayDiff=1) -> Yesterday.
  // Then at Dec 13 00:05 AM (local calendar day changed again -> dayDiff=2) -> Dec 11.
  const msg11At10 = makeLocalNowDate(2026, 11, 11, 10, 0, 0).toISOString();
  h.setNow(makeLocalNowDate(2026, 11, 12, 9, 30, 0).getTime());
  check('23h before 24h boundary', f(msg11At10) === '23h', f(msg11At10));
  h.setNow(makeLocalNowDate(2026, 11, 12, 10, 0, 0).getTime());
  check('23h transitions to Yesterday', f(msg11At10) === 'Yesterday', f(msg11At10));
  h.setNow(makeLocalNowDate(2026, 11, 13, 0, 5, 0).getTime());
  check('midnight rollover drops Yesterday to Dec 11', f(msg11At10) === 'Dec 11', f(msg11At10));

  h.setNow(nowLocal.getTime());
  const oct26ThisYear = makeLocalNowDate(2026, 9, 26, 11, 0, 0).toISOString();
  const oct26PrevYear = makeLocalNowDate(2025, 9, 26, 11, 0, 0).toISOString();
  check('same-year older -> Oct 26', f(oct26ThisYear) === 'Oct 26', f(oct26ThisYear));
  check('prior-year older -> Oct 26, 2025', f(oct26PrevYear) === 'Oct 26, 2025', f(oct26PrevYear));

  // Dec 31, 2026 viewed on Jan 1, 2027 -> Yesterday; on Jan 2, 2027 -> Dec 31, 2026
  const dec31Prev = makeLocalNowDate(2026, 11, 31, 8, 0, 0).toISOString();
  h.setNow(makeLocalNowDate(2027, 0, 1, 12, 0, 0).getTime());
  check('year-boundary Yesterday -> Yesterday', f(dec31Prev) === 'Yesterday', f(dec31Prev));
  h.setNow(makeLocalNowDate(2027, 0, 2, 12, 0, 0).getTime());
  check('year-boundary 2 days later -> Dec 31, 2026', f(dec31Prev) === 'Dec 31, 2026', f(dec31Prev));

  console.log('\n--- 2. UTC & PostgreSQL offsets + standalone extraction + no future/missing fallback ---');
  h.setNow(Date.parse('2026-12-12T09:00:00Z'));
  const variants30s = [
    '2026-12-12T08:59:30.123456Z',
    '2026-12-12T08:59:30',
    '2026-12-12 08:59:30',
    '2026-12-12 08:59:30.141077+00',
    '2026-12-12 13:59:30+05',
    '2026-12-12 14:29:30+0530',
    '2026-12-12T14:29:30+05:30',
    '2026-12-12 03:59:30-05',
  ];
  check('all UTC/PG variants at -30s read "now"', variants30s.every((v) => f(v) === 'now' && fStandalone(v) === 'now'));

  const variants5h = [
    '2026-12-12 03:59:30.141077+00',
    '2026-12-12T09:30:00+05:30',
    '2026-12-12 04:00:00',
  ];
  check('all UTC/PG variants at -5h read "5h"', variants5h.every((v) => f(v) === '5h' && fStandalone(v) === '5h'));

  check('missing/invalid never replaced with "now"',
    ['', null, undefined, '   ', 'not-a-date', '2026-11-15+00'].every((v) => f(v) === '' && fStandalone(v) === ''));
  check('future skew timestamp clamps to "now", never negative',
    f('2026-12-12T09:00:08Z') === 'now' && fStandalone('2026-12-12T09:00:08Z') === 'now');

  check('normalizeChatTimestamp handles PG offsets too',
    h.ctx.normalizeChatTimestamp('2026-11-15 04:24:07.141077+00') === '2026-11-15T04:24:07.141077+00:00' &&
    h.ctx.normalizeChatTimestamp('2026-12-12T08:59:30') === '2026-12-12T08:59:30Z');

  // Verify sub-process TZ=Asia/Kolkata produces "now" (NOT "5h") for fresh UTC Z and naive UTC server strings
  const tzOut = execFileSync(process.execPath, [
    '-e',
    `
      const fs = require('fs');
      const src = fs.readFileSync(${JSON.stringify(path.join(__dirname, 'app_core.js'))}, 'utf8');
      const tsShared = src.slice(src.indexOf('function normalizeMomentTimestampZone('), src.indexOf('function formatFeedCardTime('));
      const fmtSrc = src.slice(src.indexOf('function formatChatTime(isoString) {'), src.indexOf('\\nfunction setChatHomeState('));
      const fn = new Function('window', tsShared + '\\n' + fmtSrc + '\\nreturn formatChatTime;')({});
      const justNowUtc = new Date().toISOString();
      const justNowNaiveUtc = justNowUtc.slice(0, -1);
      const justNowPg = justNowNaiveUtc.replace('T', ' ') + '+00';
      console.log(JSON.stringify([fn(justNowUtc), fn(justNowNaiveUtc), fn(justNowPg)]));
    `
  ], { env: Object.assign({}, process.env, { TZ: 'Asia/Kolkata' }), encoding: 'utf8' });
  check('TZ=Asia/Kolkata freshly sent UTC / naive / PG+00 -> ["now","now","now"]',
    tzOut.trim() === '["now","now","now"]', tzOut.trim());

  console.log('\n--- 3. Immediate send update, conversation ordering, no stale 5h, no duplicates ---');
  h.setNow(Date.parse('2026-12-12T10:00:00Z'));
  const oldFiveH = '2026-12-12T05:00:00Z';
  const twoMinAgo = '2026-12-12T09:58:00Z';
  h.ctx.setCachedConvos([
    {
      participant: { id: 'u_top', name: 'Top', handle: 'top' },
      last_message: { id: 'm_t1', preview: 'recent msg', type: 'text', created_at: twoMinAgo },
      unread_count: 0
    },
    {
      participant: { id: 'u_old', name: 'Old', handle: 'old' },
      last_message: { id: 'm_o1', preview: 'old msg', type: 'text', created_at: oldFiveH },
      unread_count: 0
    },
    // Duplicate entry in cache must never create duplicate DOM rows
    {
      participant: { id: 'u_old', name: 'Old', handle: 'old' },
      last_message: { id: 'm_o0', preview: 'stale dup', type: 'text', created_at: '2026-12-12T01:00:00Z' },
      unread_count: 0
    }
  ]);
  h.ctx.renderChatConversations(h.ctx._dedupeAndSortChatConversations(h.ctx.getCachedConvos()), '');
  check('duplicate conversation deduplicated before DOM render', h.listContainer.children.length === 2, h.listContainer.children.length);
  check('initial row order puts 2m before 5h',
    h.listContainer.children[0].attributes['data-user-id'] === 'u_top' &&
    h.listContainer.children[1].attributes['data-user-id'] === 'u_old');
  check('old conversation initially shows 5h',
    h.listContainer.querySelectorAll('[data-chat-convo-time][data-created-at]')[1].textContent === '5h');

  // Send "hi" to u_old right now -> immediately moves u_old to top & reads "now" (NOT "5h")
  h.setApiHandler(async (url) => {
    if (url === '/api/chat/conversations') {
      return {
        success: true,
        conversations: [
          {
            participant: { id: 'u_old', name: 'Old', handle: 'old' },
            last_message: { id: 'm_hi', preview: 'hi', type: 'text', created_at: '2026-12-12T10:00:00.000000Z' },
            unread_count: 0
          },
          {
            participant: { id: 'u_top', name: 'Top', handle: 'top' },
            last_message: { id: 'm_t1', preview: 'recent msg', type: 'text', created_at: twoMinAgo },
            unread_count: 0
          }
        ]
      };
    }
    return { success: true };
  });

  h.ctx._syncSentChatMessageToInbox('u_old', {
    id: 'm_hi', sender_id: 'u_me', content: 'hi', created_at: '2026-12-12T10:00:00.000000Z', message_type: 'text'
  });
  check('sent "hi" moves conversation to index 0 immediately',
    h.listContainer.children[0].attributes['data-user-id'] === 'u_old' &&
    h.ctx.getCachedConvos()[0].last_message.preview === 'hi');
  check('sent "hi" displays "now" immediately (no stale 5h)',
    h.listContainer.querySelectorAll('[data-chat-convo-time][data-created-at]')[0].textContent === 'now');
  await new Promise((r) => setTimeout(r, 10));

  // Verify stale in-flight loadChatConversations started BEFORE send cannot revert "now" back to "5h"
  let resolveStale;
  h.state.activeScreen = 'chat-home';
  h.setApiHandler((url) => {
    if (url === '/api/chat/conversations') {
      return new Promise((res) => { resolveStale = res; });
    }
    return Promise.resolve({ success: true });
  });
  const stalePollPromise = h.ctx.loadChatConversations(true);
  // While poll is in flight, send a newer message to u_top
  h.setNow(Date.parse('2026-12-12T10:00:10Z'));
  h.ctx._syncSentChatMessageToInbox('u_top', {
    id: 'm_top_new', sender_id: 'u_me', content: 'just sent', created_at: '2026-12-12T10:00:10.000000Z', message_type: 'text'
  });
  // Prepare handler for queued resync when stale settles
  h.setApiHandler(async () => ({
    success: true,
    conversations: [
      {
        participant: { id: 'u_top', name: 'Top', handle: 'top' },
        last_message: { id: 'm_top_new', preview: 'just sent', type: 'text', created_at: '2026-12-12T10:00:10.000000Z' },
        unread_count: 0
      },
      {
        participant: { id: 'u_old', name: 'Old', handle: 'old' },
        last_message: { id: 'm_hi', preview: 'hi', type: 'text', created_at: '2026-12-12T10:00:00.000000Z' },
        unread_count: 0
      }
    ]
  }));
  resolveStale({
    success: true,
    conversations: [{
      participant: { id: 'u_top', name: 'Top', handle: 'top' },
      last_message: { id: 'm_t1', preview: 'stale overwrite', type: 'text', created_at: twoMinAgo },
      unread_count: 0
    }]
  });
  await stalePollPromise;
  await new Promise((r) => setTimeout(r, 10));
  check('stale in-flight poll dropped & newest message kept at top with "now"',
    h.ctx.getCachedConvos()[0].last_message.preview === 'just sent' &&
    h.listContainer.querySelectorAll('[data-chat-convo-time][data-created-at]')[0].textContent === 'now');

  console.log('\n--- 4. Automatic DOM timestamp aging & ticker lifecycle cleanup ---');
  check('exactly one ticker registered while chat list populated',
    h.intervals.filter((x) => !x.cleared).length === 1);
  // Advance 70 seconds -> 10:00:10 -> 10:01:20 -> top becomes 1m, second (10:00:00) becomes 1m
  h.advanceSec(70);
  h.intervals[0].fn();
  const labelsAfter70s = h.listContainer.querySelectorAll('[data-chat-convo-time][data-created-at]').map((n) => n.textContent);
  check('live DOM ticker transitions now -> 1m', labelsAfter70s[0] === '1m' && labelsAfter70s[1] === '1m', labelsAfter70s);

  // Advance 59m -> 1h
  h.advanceSec(59 * 60);
  h.intervals[0].fn();
  const labelsAfter1h = h.listContainer.querySelectorAll('[data-chat-convo-time][data-created-at]').map((n) => n.textContent);
  check('live DOM ticker transitions 59m -> 1h', labelsAfter1h[0] === '1h', labelsAfter1h);

  // Hidden tab stops ticker, returning restarts one ticker and refreshes labels immediately
  h.advanceSec(60 * 60); // now 2h
  h.doc.hidden = true;
  h.doc.dispatch('visibilitychange');
  check('hiding tab clears ticker', h.intervals.filter((x) => !x.cleared).length === 0);
  h.doc.hidden = false;
  h.doc.dispatch('visibilitychange');
  const labelsAfterVisible = h.listContainer.querySelectorAll('[data-chat-convo-time][data-created-at]').map((n) => n.textContent);
  check('returning visible refreshes to 2h & restarts exactly one ticker',
    labelsAfterVisible[0] === '2h' && h.intervals.filter((x) => !x.cleared).length === 1, labelsAfterVisible);

  // Incoming message detected via unread count increase on chat-home triggers conversation refresh
  h.state._lastChatUnreadBadgeCount = 0;
  h.setNow(Date.parse('2026-12-12T12:05:00Z'));
  h.setApiHandler(async (url) => {
    if (url === '/api/chat/unread-count') return { success: true, count: 1 };
    if (url === '/api/chat/conversations') {
      return {
        success: true,
        conversations: [
          {
            participant: { id: 'u_new_sender', name: 'New Sender', handle: 'ns' },
            last_message: { id: 'm_inc', preview: 'hey from friend', type: 'text', created_at: '2026-12-12T12:05:00.000000Z' },
            unread_count: 1
          },
          ...h.ctx.getCachedConvos()
        ]
      };
    }
    return { success: true };
  });
  await h.ctx.checkChatUnreadBadge();
  await new Promise((r) => setTimeout(r, 10));
  check('incoming unread count change refreshes conversation list & puts sender on top at "now"',
    h.listContainer.children.length === 3 &&
    h.listContainer.children[0].attributes['data-user-id'] === 'u_new_sender' &&
    h.listContainer.querySelectorAll('[data-chat-convo-time][data-created-at]')[0].textContent === 'now');

  // Leaving chat-home stops ticker cleanly
  h.state.activeScreen = 'feed';
  h.intervals.find((x) => !x.cleared).fn();
  check('leaving chat-home stops ticker automatically', h.intervals.filter((x) => !x.cleared).length === 0);

  // Returning empty clears ticker
  h.state.activeScreen = 'chat-home';
  h.ctx.renderChatConversations([], '');
  check('empty list keeps ticker stopped', h.intervals.filter((x) => !x.cleared).length === 0);

  console.log('\n--- 5. Account switch & logout inbox cache isolation ---');
  // Load Alice's cached conversations and simulate switching in-place to Bob and back
  h.state.currentUser = { id: 'u_alice', name: 'Alice', handle: 'alice' };
  h.ctx._syncChatInboxCacheOwner({ clearActiveThread: true, force: true });
  h.ctx.setCachedConvos([]);
  h.setApiHandler(async (url) => {
    if (url === '/api/chat/conversations') {
      if (h.state.currentUser.id === 'u_alice') {
        return {
          success: true,
          conversations: [{
            participant: { id: 'u_p_alice', name: 'Alice Secret Peer', handle: 'asecret' },
            last_message: { id: 'ma1', preview: 'alice private dm', type: 'text', created_at: '2026-12-12T12:00:00Z' },
            unread_count: 1
          }]
        };
      }
      if (h.state.currentUser.id === 'u_bob') {
        return {
          success: true,
          conversations: [{
            participant: { id: 'u_p_bob', name: 'Bob Friend', handle: 'bfriend' },
            last_message: { id: 'mb1', preview: 'bob dm', type: 'text', created_at: '2026-12-12T12:04:00Z' },
            unread_count: 0
          }]
        };
      }
    }
    return { success: true };
  });
  await h.ctx.loadChatConversations();
  check('Alice cache hydrated for u_alice',
    h.ctx.getCachedConvos().length === 1 &&
    h.ctx.getCachedConvos()[0].last_message.preview === 'alice private dm' &&
    !h.storageMap.has('kandid_cached_chat_conversations'));

  // Run the real switchUserAccount() slice against our isolated harness
  const switchSrc = sliceBetween('async function switchUserAccount(handle) {', 'window.switchUserAccount = switchUserAccount;');
  h.ctx._resetFeedSessionState = () => { h.ctx._syncChatInboxCacheOwner({ clearActiveThread: true, force: true }); };
  h.ctx._clearAcceptCardsForOtherAccounts = () => {};
  h.ctx._prepareFeedTabForAuthTransition = () => {};
  h.ctx.showToast = () => {};
  h.ctx.closeYouSettings = () => {};
  h.ctx.loadYouScreen = async () => {};
  h.ctx.loadFeedMoments = async () => {};
  h.ctx.loadCampusScreen = async () => {};
  h.ctx.loadNotifications = async () => {};
  vm.runInContext(switchSrc, h.ctx);

  // Switch to Bob, making Bob's /api/chat/conversations fail first to verify Alice's cache cannot linger
  let failBobConvo = true;
  h.setApiHandler(async (url, opts) => {
    if (url === '/api/auth/switch') {
      return { success: true, token: 'tok_bob', user: { id: 'u_bob', name: 'Bob', handle: 'bob' } };
    }
    if (url === '/api/chat/conversations') {
      if (failBobConvo) return { success: false };
      return {
        success: true,
        conversations: [{
          participant: { id: 'u_p_bob', name: 'Bob Friend', handle: 'bfriend' },
          last_message: { id: 'mb1', preview: 'bob dm', type: 'text', created_at: '2026-12-12T12:04:00Z' },
          unread_count: 0
        }]
      };
    }
    return { success: true };
  });
  await h.ctx.switchUserAccount('bob');
  check('switching to Bob while network fails does NOT expose Alice conversations',
    h.ctx.getCachedConvos().length === 0 && h.listContainer.children.length === 0);

  // Now Bob's fetch succeeds
  failBobConvo = false;
  await h.ctx.loadChatConversations();
  check('Bob loads and caches his own conversation',
    h.ctx.getCachedConvos().length === 1 &&
    h.ctx.getCachedConvos()[0].last_message.preview === 'bob dm');

  // Switching back to Alice restores Alice's own per-user cache cleanly even before network fetch completes
  h.setApiHandler(async (url) => {
    if (url === '/api/auth/switch') {
      return { success: true, token: 'tok_alice', user: { id: 'u_alice', name: 'Alice', handle: 'alice' } };
    }
    if (url === '/api/chat/conversations') return { success: false };
    return { success: true };
  });
  await h.ctx.switchUserAccount('alice');
  check('switching back to Alice preserves Alice normal same-account cache',
    h.ctx.getCachedConvos().length === 1 &&
    h.ctx.getCachedConvos()[0].last_message.preview === 'alice private dm');

  h.ctx._clearAllChatConversationCaches();
  check('logout cache purge removes all scoped/unscoped conversation caches',
    h.ctx.getCachedConvos().length === 0 &&
    !Array.from(h.storageMap.keys()).some((k) => k.indexOf('kandid_cached_chat_conversations') === 0));

  console.log('\n--- 6. P3 DST 25-hour fall-back day boundary check (America/New_York) ---');
  const dstOut = execFileSync(process.execPath, [
    '-e',
    `
      const fs = require('fs');
      const src = fs.readFileSync(${JSON.stringify(path.join(__dirname, 'app_core.js'))}, 'utf8');
      const tsShared = src.slice(src.indexOf('function normalizeMomentTimestampZone('), src.indexOf('function formatFeedCardTime('));
      const fmtSrc = src.slice(src.indexOf('function formatChatTime(isoString) {'), src.indexOf('\\nfunction setChatHomeState('));
      let clockNow = Date.parse('2026-11-02T04:55:00Z'); // 2026-11-01 23:55 EST (24h45m after 00:10 EDT!)
      class FakeDate extends Date {
        constructor(...a) { if (a.length === 0) super(clockNow); else super(...a); }
        static now() { return clockNow; }
      }
      const ctx = { window: {}, Date: FakeDate, Math, String, Number, Object, Array, isNaN };
      const fn = new Function('window', 'Date', 'Math', 'String', 'Number', 'isNaN',
        tsShared + '\\n' + fmtSrc + '\\nreturn formatChatTime;')(ctx.window, FakeDate, Math, String, Number, isNaN);
      const sent = '2026-11-01T04:10:00Z'; // 2026-11-01 00:10 EDT (same local calendar day as 23:55 EST!)
      const beforeMidnight = fn(sent);
      clockNow = Date.parse('2026-11-02T05:05:00Z'); // 2026-11-02 00:05 EST (local calendar day changed!)
      const afterMidnight = fn(sent);
      console.log(JSON.stringify([beforeMidnight, afterMidnight]));
    `
  ], { env: Object.assign({}, process.env, { TZ: 'America/New_York' }), encoding: 'utf8' });
  check('DST 25h fall-back day holds "23h" until midnight then becomes "Yesterday"',
    dstOut.trim() === '["23h","Yesterday"]', dstOut.trim());

  console.log('\n=========================================');
  console.log('Checks: ' + (pass + fail) + ' | Passed: ' + pass + ' | Failed: ' + fail);
  if (fail > 0) process.exit(1);
  console.log('ALL CHAT REAL-TIME TIMESTAMP FRONTEND TESTS PASSED');
}

runTests().catch((err) => {
  console.error(err);
  process.exit(1);
});
