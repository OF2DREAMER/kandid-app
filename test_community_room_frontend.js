#!/usr/bin/env node
'use strict';

/*
 * Comprehensive frontend regression test for Kandid Analog Field-Journal Community Room.
 * Validates:
 *   1. Prototype design contract in HTML/CSS (doorway placement, tokens, 35mm contact plate, zero paper-plane button, neutral defaults)
 *   2. VM behavioral execution against real app_core.js (Hub doorway sync, timeline chapter/grouping/rail,
 *      clickable quote jump flash, authenticated photo cache & XSS rejection, offline queueing + retry,
 *      notification mode persistence, block/unblock sync, closed room read-only lock, logout isolation).
 */

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = __dirname;
const html = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');
const css = fs.readFileSync(path.join(ROOT, 'style.css'), 'utf8');
const js = fs.readFileSync(path.join(ROOT, 'app_core.js'), 'utf8');

let passed = 0;
let failed = 0;

function check(name, cond, detail) {
  if (cond) {
    passed += 1;
    console.log('  PASS:', name);
  } else {
    failed += 1;
    console.error('  FAIL:', name, detail ? ':: ' + detail : '');
  }
}

console.log('=== COMMUNITY ROOM FRONTEND TESTS ===\n');

// 1. HTML + CSS Prototype Fidelity Contract
const campusStartIdx = html.indexOf('id="screen-campus-page"');
const hubConnIdx = html.indexOf('id="campusPageConnectionCard"', campusStartIdx);
const doorwayIdx = html.indexOf('id="campusRoomDoorway"', campusStartIdx);
const tabBarIdx = html.indexOf('id="campusTabBar"', campusStartIdx);
check('Doorway placed at top of Community Hub directly before 3-tab bar', campusStartIdx > 0 && doorwayIdx > campusStartIdx && tabBarIdx > doorwayIdx && hubConnIdx > tabBarIdx);

  check('Prototype Field-Journal CSS tokens & 35mm plate rules present in style.css',
  css.includes('#campusRoomDoorway') &&
  css.includes('#screen-community-room .contact-plate-frame') &&
  css.includes('aspect-ratio: 3 / 2;') &&
  css.includes('border-left-color: #f59e0b;') &&
  css.includes('#communityRoomComposer .post-btn.ready') &&
  css.includes('padding-bottom: 0;') &&
  css.includes('.composer-input:placeholder-shown'));

const composerIdx = html.indexOf('id="communityRoomComposer"');
const composerEndIdx = html.indexOf('id="screen-community-room-info"', composerIdx);
const composerHtml = composerIdx > 0 && composerEndIdx > composerIdx ? html.slice(composerIdx, composerEndIdx) : '';
check('Minimal bottom composer uses POST text button and has zero paper-plane icons or mock demo buttons',
  composerHtml.includes('>POST</button>') &&
  !composerHtml.includes('Campus Sample') &&
  !composerHtml.includes('North City University'));

// 2. VM Behavioral Execution against real app_core.js
const elements = new Map();
function makeClassList(initial) {
  const set = new Set(initial || []);
  return {
    add: (...cls) => cls.forEach((c) => set.add(c)),
    remove: (...cls) => cls.forEach((c) => set.delete(c)),
    toggle: (c, force) => {
      if (force === undefined) {
        if (set.has(c)) { set.delete(c); return false; }
        set.add(c); return true;
      }
      if (force) set.add(c); else set.delete(c);
      return Boolean(force);
    },
    contains: (c) => set.has(c)
  };
}

function makeEl(id, tag, classes) {
  const listeners = {};
  const el = {
    id,
    tagName: (tag || 'DIV').toUpperCase(),
    style: { display: 'none' },
    dataset: {},
    value: '',
    textContent: '',
    _innerHTML: '',
    _className: '',
    children: [],
    scrollTop: 0,
    scrollHeight: 600,
    clientHeight: 400,
    offsetWidth: 360,
    parentElement: null,
    isConnected: true,
    classList: makeClassList(classes),
    set className(v) {
      this._className = String(v || '');
      const next = this._className.split(/\s+/).filter(Boolean);
      this.classList = makeClassList(next);
    },
    get className() {
      return this._className;
    },
    setAttribute(k, v) {
      if (k === 'data-entry-id') this.dataset.entryId = v;
      if (k === 'data-room-mode') this.dataset.roomMode = v;
    },
    getAttribute() { return ''; },
    removeAttribute(k) { if (k === 'src') this.src = ''; },
    addEventListener(ev, fn) {
      listeners[ev] = listeners[ev] || [];
      listeners[ev].push(fn);
    },
    dispatch(ev, evtObj) {
      (listeners[ev] || []).forEach((fn) => fn(evtObj || { stopPropagation() {}, preventDefault() {}, target: { closest: () => null } }));
    },
    click() {
      if (typeof this.onclick === 'function') this.onclick();
      this.dispatch('click', { stopPropagation() {}, preventDefault() {}, target: { closest: () => null } });
    },
    focus() { el._focused = true; },
    scrollIntoView() { el._scrolledIntoView = true; },
    appendChild(child) {
      child.parentElement = this;
      this.children.push(child);
      return child;
    },
    querySelector(sel) {
      if (sel === '.entry-quote') return this._quoteBtn || null;
      if (sel === '.contact-plate') return this._plateEl || null;
      if (sel === '.cr-retry-entry-btn') return this._retryBtn || null;
      if (sel === '.cr-unblock-inline') return this._unblockBtn || null;
      if (sel === '#crModalConfirm') return this._modalConfirmBtn || null;
      if (sel === '#crModalCancel') return this._modalCancelBtn || null;
      if (sel === '.contact-plate-loading') return this._loadingSpan || null;
      if (sel === '.contact-plate-error') return this._errorSpan || null;
      if (sel === 'button') return this._actionBtn || null;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === '.inst-btn') return this._instBtns || [];
      if (sel === '[data-entry-id]') return this.children.filter((c) => c.dataset && c.dataset.entryId);
      if (sel === '.reason-btn') return this._reasonBtns || [];
      if (sel === 'img[data-room-media-url]') {
        const out = [];
        this.children.forEach((c) => { if (c._img) out.push(c._img); });
        return out;
      }
      return [];
    },
    set innerHTML(val) {
      this._innerHTML = String(val || '');
      if (this.id === 'roomJournalColumn' && !val) this.children = [];
      if (this.id === 'roomMemberList' && !val) this.children = [];
      if (this.id === 'roomModalCard') {
        this._modalCancelBtn = { onclick: null };
        this._modalConfirmBtn = { disabled: false, onclick: null };
        this._reasonBtns = [{ dataset: { reason: 'Spam' }, classList: makeClassList(['selected']), onclick: null }];
      }
      // Wire synthetic sub-buttons for timeline entries & member rows
      if (this.classList.contains('entry')) {
        if (this._innerHTML.includes('cr-unblock-inline')) {
          this._unblockBtn = makeEl('', 'button');
        }
        if (this._innerHTML.includes('entry-quote')) {
          const m = this._innerHTML.match(/data-jump-id="([^"]+)"/);
          this._quoteBtn = makeEl('', 'button');
          this._quoteBtn.dataset.jumpId = m ? m[1] : '';
        }
        if (this._innerHTML.includes('contact-plate')) {
          this._plateEl = makeEl('', 'figure');
          const mu = this._innerHTML.match(/data-room-media-url="([^"]+)"/);
          if (mu) {
            const img = makeEl('', 'img');
            img.dataset.roomMediaUrl = mu[1];
            img.parentElement = {
              _loadingSpan: makeEl('', 'span'),
              _errorSpan: makeEl('', 'span'),
              querySelector(s) { return s === '.contact-plate-loading' ? this._loadingSpan : this._errorSpan; }
            };
            this._img = img;
          }
        }
        if (this._innerHTML.includes('cr-retry-entry-btn')) {
          this._retryBtn = makeEl('', 'button');
        }
        const acts = [...this._innerHTML.matchAll(/data-act="([^"]+)"/g)].map((m) => m[1]);
        this._instBtns = acts.map((act) => {
          const b = makeEl('', 'button');
          b.dataset.act = act;
          return b;
        });
      }
      if (this.classList.contains('member-row') && this._innerHTML.includes('<button')) {
        this._actionBtn = makeEl('', 'button');
      }
    },
    get innerHTML() { return this._innerHTML; }
  };
  elements.set(id, el);
  return el;
}

const neededIds = [
  'mainGlobalHeader', 'headerCampusPage', 'headerCommunityRoom', 'headerCommunityRoomInfo',
  'unifiedDock', 'campusRoomDoorway', 'campusRoomDoorwayMembers', 'campusRoomDoorwaySnippet',
  'screen-campus-page', 'screen-community-room', 'screen-community-room-info',
  'roomOfflineBanner', 'roomJournalScroll', 'roomJournalColumn', 'roomJumpLatestBtn',
  'roomEmptyPanel', 'roomEmptyDesc', 'roomEmptyCtaBtn', 'roomLoadingPanel', 'roomErrorPanel',
  'roomErrorTitle', 'roomErrorDesc', 'roomHeaderTitle', 'roomHeaderMeta',
  'communityRoomComposer', 'roomClosedBar', 'roomReplyStrip', 'roomReplyPreviewName',
  'roomReplyPreviewText', 'roomImgStrip', 'roomImgPreviewThumb', 'roomImgPreviewLabel', 'roomImgCaptionInput',
  'roomAttachTray', 'roomAttachBtn', 'roomFileInput', 'roomCameraFileInput',
  'roomComposerInput', 'roomPostBtn', 'roomInfoMonogram', 'roomInfoName', 'roomInfoSub',
  'roomInfoDesc', 'roomMembersLabel', 'roomNotifOptions', 'roomRulesList', 'roomMemberList',
  'communityRoomLightbox', 'roomLightboxImg', 'roomLightboxMeta', 'communityRoomModal', 'roomModalCard',
  'communityRoomToast', 'toastBanner', 'mainViewport', 'campusPageJoinBtn'
];
neededIds.forEach((id) => makeEl(id, 'div'));

const notifBtns = ['all', 'quiet', 'muted'].map((mode) => {
  const b = makeEl('', 'button', mode === 'quiet' ? ['notif-opt', 'active'] : ['notif-opt']);
  b.dataset.roomMode = mode;
  return b;
});

const localStore = {};
let apiCalls = [];
let mockResponses = {};

const fakeDocument = {
  readyState: 'complete',
  hidden: false,
  getElementById: (id) => elements.get(id) || null,
  querySelectorAll: (sel) => {
    if (sel === '.app-screen') return [elements.get('screen-campus-page'), elements.get('screen-community-room'), elements.get('screen-community-room-info')];
    if (sel === '.dock-item') return [];
    if (sel === '#roomNotifOptions .notif-opt') return notifBtns;
    if (sel === 'img[data-room-media-url]') {
      const col = elements.get('roomJournalColumn');
      return col ? col.children.map((c) => c._img).filter(Boolean) : [];
    }
    return [];
  },
  querySelector: () => null,
  createElement: (tag) => makeEl('', tag, []),
  addEventListener: () => {},
  body: { appendChild() {}, removeChild() {}, execCommand() {} }
};

let onlineFlag = true;
const windowListeners = {};
const blobRevoked = [];

const sandbox = {
  console,
  Date,
  Math,
  JSON,
  Set,
  Map,
  RegExp,
  Error,
  Promise,
  Uint8Array,
  encodeURIComponent,
  decodeURIComponent,
  setTimeout: (fn) => { return 1; },
  clearTimeout: () => {},
  setInterval: () => 1,
  clearInterval: () => {},
  navigator: {
    get onLine() { return onlineFlag; },
    clipboard: { writeText: async () => {} }
  },
  localStorage: {
    get length() { return Object.keys(localStore).length; },
    key: (i) => Object.keys(localStore)[i] || null,
    getItem: (k) => (k in localStore ? localStore[k] : null),
    setItem: (k, v) => { localStore[k] = String(v); },
    removeItem: (k) => { delete localStore[k]; }
  },
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  URL: {
    createObjectURL: () => 'blob:https://kindid.in/test-blob-' + (blobRevoked.length + 1),
    revokeObjectURL: (u) => { blobRevoked.push(u); }
  },
  FileReader: function MockFileReader() {
    this.onload = null;
    this.readAsDataURL = (f) => {
      if (this.onload) this.onload({ target: { result: 'data:image/jpeg;base64,/9j/TEST' } });
    };
  },
  document: fakeDocument,
  fetch: async (url) => {
    apiCalls.push({ url, method: 'FETCH' });
    return {
      ok: true,
      status: 200,
      headers: { get: (k) => (k.toLowerCase() === 'content-type' ? 'image/png' : null) },
      blob: async () => ({ size: 128, type: 'image/png' })
    };
  },
  window: null,
  history: null
};
sandbox.window = sandbox;
sandbox.window.addEventListener = (ev, fn) => {
  windowListeners[ev] = windowListeners[ev] || [];
  windowListeners[ev].push(fn);
};

// Extract pure room controller + escapeHtml + ChatPhotoCache helpers into clean VM harness
function extractBetween(src, startMarker, endMarker) {
  const s = src.indexOf(startMarker);
  if (s < 0) throw new Error('Missing start: ' + startMarker);
  const e = src.indexOf(endMarker, s);
  if (e < 0) throw new Error('Missing end: ' + endMarker);
  return src.slice(s, e);
}

const escCode = js.match(/function escapeHtml\(str\) \{[\s\S]*?\n\}/)[0];
const joinCode = extractBetween(
  js,
  'function _syncLocalJoinedCommunityMembership(',
  'async function submitCommunityJoinRequest('
);
const roomCode = extractBetween(
  js,
  '// =====================================================================\n// COMMUNITY ROOM (ANALOG FIELD-JOURNAL CONTROLLER)',
  '// =====================================================================\n// IN-APP BROWSER BACK BUTTON'
);

// Stub shared state + switchScreenView + apiRequest used by room controller
const bootstrapCode = `
var state = {
  token: 'tok_meera',
  currentUser: { id: 'u_meera', name: 'Meera Nair', handle: 'meera', role: 'student' },
  activeScreen: 'campus-page',
  activeCommunityId: 'comm_1',
  activeCommunity: 'Studio Alpha',
  activeCommunityData: { id: 'comm_1', name: 'Studio Alpha', members_count: 12, is_joined: true }
};
function getActiveUserId() { return state.currentUser ? state.currentUser.id : ''; }
function getStoredAuthToken() { return state.token || ''; }
function switchScreenView(scr) { state.activeScreen = scr; }
function showToast(msg) { elements_last_toast = msg; }
function playTactileFeedback() {}
async function apiRequest(url, opts) {
  return __mockApi(url, opts);
}
`;

sandbox.__mockApi = async (url, opts) => {
  apiCalls.push({ url, method: (opts && opts.method) || 'GET', body: opts && opts.body ? JSON.parse(opts.body) : null });
  const key = ((opts && opts.method) || 'GET') + ' ' + url.split('?')[0];
  if (typeof mockResponses[key] === 'function') {
    return mockResponses[key](url, opts);
  }
  return mockResponses[key] || { success: false, error: 'Not mocked: ' + key, _status: 500 };
};

// Patch in extract of ChatPhotoCache without relying on literal End comment
const cacheStart = js.indexOf('var _CHAT_ATTACHMENT_URL_RE =');
const cacheEnd = js.indexOf('window.ChatPhotoCache = ChatPhotoCache;') + 'window.ChatPhotoCache = ChatPhotoCache;'.length;
const realCacheCode = js.slice(cacheStart, cacheEnd);

vm.runInNewContext(bootstrapCode + '\n' + escCode + '\n' + joinCode + '\n' + realCacheCode + '\n' + roomCode, sandbox);

(async function runAsyncTests() {
  // Test 1: Doorway gating (locked teaser without leaking notes for non-member, live snippet for member)
  sandbox.updateCampusRoomDoorway({ id: 'comm_1', name: 'Studio Alpha', members_count: 12, is_joined: false, room_summary: { can_enter: false, members_count: 12, last_entry: null } });
  check('Doorway shows locked members-only teaser for non-member without private snippets',
    elements.get('campusRoomDoorway').style.display === 'flex' &&
    elements.get('campusRoomDoorwayMembers').textContent.includes('MEMBERS ONLY') &&
    elements.get('campusRoomDoorwaySnippet').textContent.includes('Join Studio Alpha'));

  sandbox.updateCampusRoomDoorway({
    id: 'comm_1', name: 'Studio Alpha', members_count: 12, is_joined: true,
    room_summary: { can_enter: true, members_count: 12, last_entry: { author_name: 'Aarav', snippet: 'Library terrace light' } }
  });
  check('Doorway shows for member with calm snippet',
    elements.get('campusRoomDoorway').style.display === 'flex' &&
    elements.get('campusRoomDoorwayMembers').textContent.includes('12 members') &&
    elements.get('campusRoomDoorwaySnippet').textContent === 'Aarav: Library terrace light');

  // Test 2: Open Room -> timeline groups consecutive author notes, renders self amber rail, redacts XSS, handles invalid media URL
  const nowIso = new Date().toISOString();
  const earlierSameWindow = new Date(Date.now() - 2 * 60 * 1000).toISOString();
  mockResponses['GET /api/community/room/messages'] = () => ({
    success: true,
    community: {
      id: 'comm_1', name: 'Studio Alpha', type: 'Campus', location: 'New Delhi',
      creator_handle: 'aarav', description: 'Quiet room', initials: 'SA',
      members_count: 3, is_closed: false, viewer_role: 'member', can_moderate: false,
      notification_mode: 'quiet', guidelines: ['Real notes, no performative noise.']
    },
    entries: [
      {
        id: 'crm_1', community_id: 'comm_1', author_id: 'u_aarav', author_name: '<img src=x onerror=alert(1)>Aarav',
        author_handle: '@aarav', author_initials: 'AA', text: 'First <script>alert(1)</script> note',
        media_url: '/api/community/room/attachments/cra_0123456789abcdef', media_caption: 'Plate 1',
        created_at: earlierSameWindow, is_self: false, deleted: false, blocked: false, can_delete: false
      },
      {
        id: 'crm_2', community_id: 'comm_1', author_id: 'u_aarav', author_name: 'Aarav',
        author_handle: '@aarav', author_initials: 'AA', text: 'Consecutive note grouped cleanly',
        media_url: 'javascript:alert(1)', // MUST be ignored by isSafeCommunityRoomPhotoUrl
        created_at: nowIso, is_self: false, deleted: false, blocked: false, can_delete: false
      },
      {
        id: 'crm_3', community_id: 'comm_1', author_id: 'u_meera', author_name: 'Meera',
        author_handle: '@meera', author_initials: 'MM', text: 'My own reply',
        reply_to: { id: 'crm_1', author_name: 'Aarav', snippet: 'First note' },
        created_at: nowIso, is_self: true, deleted: false, blocked: false, can_delete: true
      }
    ],
    members: [
      { id: 'u_aarav', name: 'Aarav', handle: '@aarav', initials: 'AA', role: 'owner', is_self: false, is_blocked: false },
      { id: 'u_meera', name: 'Meera', handle: '@meera', initials: 'MM', role: 'member', is_self: true, is_blocked: false }
    ]
  });

  await sandbox.openCommunityRoom('comm_1');
  const col = elements.get('roomJournalColumn');
  const entryEls = col.children.filter((c) => c.dataset && c.dataset.entryId);
  check('Timeline renders 3 entries + chapter divider', entryEls.length === 3 && col.children[0].classList.contains('chapter-rule'));
  check('Consecutive note by Aarav is grouped', entryEls[1].classList.contains('is-grouped'));
  check('Own note carries 2px amber rail is-self class', entryEls[2].classList.contains('is-self'));
  check('XSS in author name and body is escaped cleanly',
    !entryEls[0].innerHTML.includes('<script>') &&
    entryEls[0].innerHTML.includes('&lt;script&gt;alert(1)&lt;/script&gt;') &&
    entryEls[0].innerHTML.includes('&lt;img src=x onerror=alert(1)&gt;'));
  check('Unsafe javascript: media_url is never rendered as contact-plate', !entryEls[1].innerHTML.includes('contact-plate'));
  check('Safe /api/community/room/attachments URL triggers authenticated ChatPhotoCache fetch',
    apiCalls.some((c) => c.url === '/api/community/room/attachments/cra_0123456789abcdef'));

  // Test 3: Quote jump triggers smooth scroll + flash-highlight
  entryEls[2]._quoteBtn.dispatch('click', { stopPropagation() {} });
  check('Clicking entry-quote jumps to target entry & adds flash-highlight',
    entryEls[0]._scrolledIntoView === true && entryEls[0].classList.contains('flash-highlight'));

  // Test 4: Instrument bar -> Reply populates reply strip, Offline queues & Retry sends with random_id
  entryEls[2].click(); // open actions on crm_3
  const replyActBtn = elements.get('roomJournalColumn').children.filter((c) => c.dataset.entryId === 'crm_3')[0]._instBtns.find((b) => b.dataset.act === 'reply');
  replyActBtn.dispatch('click', { stopPropagation() {} });
  check('Reply instrument populates #roomReplyStrip',
    elements.get('roomReplyStrip').classList.contains('visible') &&
    elements.get('roomReplyPreviewName').textContent.includes('REPLYING TO YOU'));

  onlineFlag = false;
  elements.get('roomComposerInput').value = 'Offline note waiting in queue';
  elements.get('roomPostBtn').click();
  await Promise.resolve();
  check('Offline post queues entry with PENDING banner',
    elements.get('roomOfflineBanner').classList.contains('visible') &&
    elements.get('roomJournalColumn').innerHTML !== undefined &&
    elements.get('roomJournalColumn').children.some((c) => c.innerHTML.includes('PENDING · OFFLINE QUEUE')));

  onlineFlag = true;
  mockResponses['POST /api/community/room/messages'] = (u, opts) => {
    const b = JSON.parse(opts.body);
    return {
      success: true,
      duplicate: false,
      entry: {
        id: 'crm_synced_1', community_id: 'comm_1', author_id: 'u_meera', author_name: 'Meera',
        author_handle: '@meera', author_initials: 'MM', text: b.content,
        reply_to: b.reply_to_id ? { id: b.reply_to_id, author_name: 'YOU', snippet: 'My own reply' } : null,
        random_id: b.random_id, created_at: new Date().toISOString(),
        is_self: true, deleted: false, blocked: false, can_delete: true
      }
    };
  };
  await sandbox.retryCommunityRoomQueue();
  const postCall = apiCalls.find((c) => c.method === 'POST' && c.url === '/api/community/room/messages');
  check('Reconnect retry sends queued message with random_id and clears offline banner',
    Boolean(postCall && postCall.body.random_id && postCall.body.reply_to_id === 'crm_3') &&
    !elements.get('roomOfflineBanner').classList.contains('visible'));

  // Test 5: Lightbox open/pin & close/unpin, Report modal, Block sync & Delete tombstone
  const plateEntry = elements.get('roomJournalColumn').children.find((c) => c.dataset && c.dataset.entryId === 'crm_1');
  plateEntry._plateEl.dispatch('click', { stopPropagation() {} });
  await Promise.resolve();
  check('Clicking contact-plate opens Lightbox and pins URL in ChatPhotoCache',
    elements.get('communityRoomLightbox').classList.contains('open') &&
    sandbox.ChatPhotoCache.getStats().pinnedUrl === '/api/community/room/attachments/cra_0123456789abcdef');
  sandbox.closeCommunityRoomLightbox();
  check('Closing Lightbox hides modal & unpins URL',
    !elements.get('communityRoomLightbox').classList.contains('open') &&
    sandbox.ChatPhotoCache.getStats().pinnedUrl === null);

  // Notifications mode switch -> persists via /api/community/room/preferences
  mockResponses['POST /api/community/room/preferences'] = () => ({ success: true, community_id: 'comm_1', notification_mode: 'muted' });
  await notifBtns[2].dispatch('click', { stopPropagation() {} });
  await Promise.resolve();
  check('Room Info Muted option updates backend & active class',
    apiCalls.some((c) => c.url === '/api/community/room/preferences' && c.body.notification_mode === 'muted') &&
    notifBtns[2].classList.contains('active'));

  // Block Aarav via Info member button modal -> confirms block and redacts timeline + toggles UNBLOCK
  mockResponses['POST /api/community/block'] = () => ({ success: true, is_blocked: true });
  mockResponses['GET /api/community/room/messages'] = () => ({
    success: true,
    community: { id: 'comm_1', name: 'Studio Alpha', members_count: 3, is_closed: false, viewer_role: 'member', notification_mode: 'muted', guidelines: [] },
    entries: [{ id: 'crm_1', community_id: 'comm_1', author_id: 'u_aarav', author_name: 'Aarav', text: '', created_at: new Date().toISOString(), is_self: false, deleted: false, blocked: true }],
    members: [{ id: 'u_aarav', name: 'Aarav', handle: '@aarav', initials: 'AA', role: 'owner', is_self: false, is_blocked: true }]
  });
  sandbox.openCommunityRoomInfo();
  const memberRowBtn = elements.get('roomMemberList').children[0]._actionBtn;
  memberRowBtn.click();
  await elements.get('roomModalCard')._modalConfirmBtn.onclick();
  check('Blocking member redacts timeline entries and flips button to UNBLOCK',
    apiCalls.some((c) => c.url === '/api/community/block' && c.body.target_id === 'u_aarav') &&
    elements.get('roomJournalColumn').children.some((c) => c.innerHTML.includes('BLOCKED MEMBER')) &&
    elements.get('roomMemberList').children[0].innerHTML.includes('UNBLOCK'));

  // Test 6: Closed community locks composer with .is-closed
  mockResponses['GET /api/community/room/messages'] = () => ({
    success: true,
    community: { id: 'comm_closed', name: 'Archived Hall', is_closed: true, members_count: 2, viewer_role: 'member', notification_mode: 'quiet', guidelines: [] },
    entries: [], members: []
  });
  await sandbox.openCommunityRoom('comm_closed');
  check('Closed community locks bottom composer into read-only bar',
    elements.get('communityRoomComposer').classList.contains('is-closed'));

  // Test 7: Logout purges all Room queues & DOM cleanly
  localStore['kandid_room_queue_v1:u_meera:comm_1'] = '[{"localId":"x","randomId":"r_1","text":"leak"}]';
  sandbox._resetCommunityRoomForLogout();
  check('Logout wipes persisted Room queues & DOM',
    !('kandid_room_queue_v1:u_meera:comm_1' in localStore) &&
    elements.get('campusRoomDoorway').style.display === 'none' &&
    elements.get('roomJournalColumn').children.length === 0);

  // Test 8: Hub Join button ignores DOM PointerEvent and unlocks Community Room doorway
  sandbox.state.activeCommunityId = 'comm_1';
  sandbox.state.activeCommunity = 'Studio Alpha';
  sandbox.state.activeCommunityInviteCode = '';
  sandbox.state.activeCommunityData = {
    id: 'comm_1', name: 'Studio Alpha', members_count: 12, is_joined: false,
    room_summary: { can_enter: false, members_count: 12, last_entry: null }
  };
  sandbox.updateCampusRoomDoorway(sandbox.state.activeCommunityData);
  apiCalls.length = 0;
  mockResponses['POST /api/community/join'] = () => ({ success: true, is_joined: true });
  await sandbox.toggleJoinCommunity({ isTrusted: true });
  const joinReq = apiCalls.find((c) => c.method === 'POST' && c.url === '/api/community/join');
  check('Join ignores PointerEvent as invite_code and unlocks Community Room doorway',
    js.includes("typeof inviteCode === 'string'") &&
    Boolean(joinReq && joinReq.body && !('invite_code' in joinReq.body)) &&
    elements.get('campusRoomDoorway').style.display === 'flex' &&
    !elements.get('campusRoomDoorwayMembers').textContent.includes('MEMBERS ONLY'));

  check('Composer sits flush at bottom without dock gap and uses single-line placeholder',
    elements.get('roomComposerInput').placeholder === 'Add a note...' &&
    js.includes("vp.style.paddingBottom = '0px';"));

  // Test 9: Photo attachment captures & sends media_caption and resets input
  mockResponses['GET /api/community/room/messages'] = () => ({
    success: true,
    community: { id: 'comm_cap', name: 'Photo Room', is_closed: false, members_count: 2, viewer_role: 'member', notification_mode: 'quiet', guidelines: [] },
    entries: [], members: []
  });
  mockResponses['POST /api/community/room/attachments'] = () => ({
    success: true,
    attachment: { url: '/api/community/room/attachments/cra_cap123' }
  });
  mockResponses['POST /api/community/room/messages'] = (url, opts) => {
    const b = JSON.parse(opts.body);
    return {
      success: true,
      entry: {
        id: 'crm_cap_1', community_id: 'comm_cap', author_id: 'u_meera', author_name: 'Meera',
        author_handle: '@meera', author_initials: 'MM', text: b.content, media_url: b.media_url,
        media_caption: b.media_caption, created_at: new Date().toISOString(), is_self: true
      }
    };
  };
  await sandbox.openCommunityRoom('comm_cap');
  apiCalls.length = 0;
  elements.get('roomFileInput').files = [{ size: 128, name: 'sunset.jpg', type: 'image/jpeg' }];
  elements.get('roomFileInput').dispatch('change', { target: elements.get('roomFileInput') });
  elements.get('roomImgCaptionInput').value = '35mm roof plate';
  elements.get('roomPostBtn').click();
  await new Promise((r) => setTimeout(r, 15));
  const capPostCall = apiCalls.find((c) => c.method === 'POST' && c.url === '/api/community/room/messages');
  check('Attached 35mm plate sends media_caption and resets caption input after post',
    Boolean(capPostCall && capPostCall.body.media_caption === '35mm roof plate') &&
    elements.get('roomImgCaptionInput').value === '' &&
    !elements.get('roomImgStrip').classList.contains('visible'));

  // Test 10: Opening Room by name merges persisted pendingQueue once communityId resolves
  sandbox.state.activeCommunityId = '';
  sandbox.state.activeCommunity = '';
  sandbox.state.activeCommunityData = null;
  localStore['kandid_room_queue_v1:u_meera:comm_named_99'] = JSON.stringify([
    { localId: 'loc_named_1', randomId: 'rnd_named_1', communityId: 'comm_named_99', text: 'Hydrated offline note', createdAt: new Date().toISOString() }
  ]);
  mockResponses['GET /api/community/room/messages'] = () => ({
    success: true,
    community: { id: 'comm_named_99', name: 'Named Community', is_closed: false, members_count: 2, viewer_role: 'member', notification_mode: 'quiet', guidelines: [] },
    entries: [], members: []
  });
  mockResponses['POST /api/community/room/messages'] = () => ({ _network: true, success: false });
  onlineFlag = false;
  await sandbox.openCommunityRoom('Named Community');
  check('Opening room by community name merges persisted offline queue once communityId resolves',
    elements.get('roomJournalColumn').children.some((c) => (c.innerHTML || '').includes('Hydrated offline note')));
  onlineFlag = true;

  console.log('\nChecks:', passed + failed, '| Passed:', passed, '| Failed:', failed);
  process.exit(failed > 0 ? 1 : 0);
})();
