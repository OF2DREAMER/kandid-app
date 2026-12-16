'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const ROOT = __dirname;
const SW_SRC = fs.readFileSync(path.join(ROOT, 'sw.js'), 'utf8');
const APP_SRC = fs.readFileSync(path.join(ROOT, 'app_core.js'), 'utf8');
const HTML_SRC = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');

let passed = 0;
let failed = 0;

function check(label, cond, detail) {
  if (cond) {
    passed += 1;
    console.log('  PASS ' + label);
  } else {
    failed += 1;
    console.error('  FAIL ' + label + (detail ? ' :: ' + detail : ''));
  }
}

function tick() {
  return new Promise(resolve => setTimeout(resolve, 0));
}

function makeDeferred() {
  let resolve, reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function createFakeElement(id) {
  const classes = new Set();
  const attrs = {};
  const listeners = {};
  const el = {
    id: id || '',
    style: {},
    textContent: '',
    src: '',
    disabled: false,
    className: '',
    dataset: {},
    children: [],
    _innerHTML: '',
    onclick: null,
    onkeydown: null,
    onload: null,
    onerror: null,
    isConnected: true,
    get innerHTML() {
      return this._innerHTML;
    },
    set innerHTML(val) {
      this._innerHTML = String(val == null ? '' : val);
      if (this._innerHTML === '') this.children = [];
    },
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    remove() {
      this.isConnected = false;
    },
    querySelector() { return null; },
    setAttribute(k, v) {
      attrs[k] = String(v);
    },
    getAttribute(k) {
      return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null;
    },
    removeAttribute(k) {
      delete attrs[k];
      if (k === 'src') this.src = '';
    },
    addEventListener(type, fn) {
      listeners[type] = fn;
    },
    classList: {
      add(c) { classes.add(c); },
      remove(c) { classes.delete(c); },
      contains(c) { return classes.has(c); }
    },
    _classes: classes,
    _listeners: listeners
  };
  return el;
}

function makeSwHeaders(init) {
  const map = new Map();
  if (init) {
    Object.keys(init).forEach(k => map.set(k.toLowerCase(), String(init[k])));
  }
  return {
    get(name) {
      const v = map.get(String(name || '').toLowerCase());
      return v === undefined ? null : v;
    }
  };
}

function makeSwResponse(body, opts = {}) {
  const status = opts.status !== undefined ? opts.status : 200;
  const type = opts.type !== undefined ? opts.type : 'basic';
  const redirected = Boolean(opts.redirected);
  const headers = opts.headers ? makeSwHeaders(opts.headers) : makeSwHeaders({});
  return {
    status,
    type,
    redirected,
    headers,
    body,
    clone() {
      return makeSwResponse(body, { status, type, redirected, headers: opts.headers });
    }
  };
}

function buildSwHarness(fetchHandler) {
  const listeners = {};
  const store = new Map();
  const putLog = [];
  const fetchCalls = [];
  const waitUntilPromises = [];

  const cacheObj = {
    async put(req, res) {
      const url = typeof req === 'string' ? req : req.url;
      putLog.push(url);
      store.set(url, res);
    },
    async match(req) {
      const url = typeof req === 'string' ? req : req.url;
      return store.get(url);
    }
  };

  const sandbox = {
    URL,
    self: {
      location: { origin: 'https://kindid.in' },
      skipWaiting() {},
      clients: { claim: () => Promise.resolve() },
      addEventListener(type, fn) {
        listeners[type] = fn;
      }
    },
    caches: {
      async open() { return cacheObj; },
      async match(req) { return cacheObj.match(req); },
      async keys() { return []; },
      async delete() { return true; }
    },
    fetch(req) {
      const url = typeof req === 'string' ? req : req.url;
      fetchCalls.push(url);
      return fetchHandler(req, url);
    },
    console,
    Promise
  };

  vm.runInNewContext(SW_SRC, sandbox, { filename: 'sw.js' });

  async function dispatchFetch(url, opts = {}) {
    let respondWithPromise = null;
    const req = {
      url,
      method: opts.method || 'GET',
      mode: opts.mode || '',
      headers: makeSwHeaders(opts.headers || {})
    };
    const event = {
      request: req,
      respondWith(p) {
        respondWithPromise = Promise.resolve(p);
      },
      waitUntil(p) {
        waitUntilPromises.push(Promise.resolve(p));
      }
    };
    listeners.fetch(event);
    if (!respondWithPromise) {
      return { intercepted: false, response: null };
    }
    try {
      const response = await respondWithPromise;
      return { intercepted: true, response };
    } catch (err) {
      return { intercepted: true, error: err, response: null };
    }
  }

  return { dispatchFetch, store, putLog, fetchCalls, waitUntilPromises };
}

async function runSwTests() {
  console.log('\n=== 1. Service Worker P1 Strategy, Normalization & Rejection Guards ===');
  let networkMode = 'online';
  let dynamicVersion = 1;
  let deferredReval = null;
  let nextResponseOpts = null;

  const sw = buildSwHarness((req, url) => {
    if (networkMode === 'offline') {
      return Promise.reject(new Error('offline'));
    }
    if (url === 'https://kindid.in/manifest.json' && deferredReval) {
      return deferredReval.promise;
    }
    if (nextResponseOpts) {
      const opts = nextResponseOpts;
      nextResponseOpts = null;
      return Promise.resolve(makeSwResponse('body:' + url + ':custom', opts));
    }
    if (url.endsWith('/sw.js')) {
      return Promise.resolve(makeSwResponse('// sw v' + dynamicVersion));
    }
    return Promise.resolve(makeSwResponse('body:' + url + ':v' + dynamicVersion));
  });

  // Sensitive & normalized route bypasses (never enter respondWith or Cache Storage)
  for (const pathUrl of [
    'https://kindid.in/api/notifications',
    'https://kindid.in/API/me',
    'https://kindid.in/api;bypass=1/me',
    'https://kindid.in/api/me%3Fbypass',
    'https://kindid.in/health',
    'https://kindid.in/healthz',
    'https://kindid.in/HEALTHZ',
    'https://kindid.in/admin',
    'https://kindid.in/admin/users',
    'https://kindid.in/admin.html',
    'https://kindid.in/admin.js',
    'https://kindid.in/ADMIN.JS',
    'https://kindid.in/%61dmin.js',
    'https://kindid.in/static/../admin.js',
    'https://kindid.in/auth/google',
    'https://kindid.in/media/private-chat.jpg',
    'https://kindid.in/data/chat_attachments/secret.png',
    'https://kindid.in/CHAT_ATTACHMENTS/secret.png'
  ]) {
    const r = await sw.dispatchFetch(pathUrl);
    check('SW bypasses ' + new URL(pathUrl).pathname, r.intercepted === false);
  }
  const postRes = await sw.dispatchFetch('https://kindid.in/app_core.js?v=0123456789ab', { method: 'POST' });
  check('SW ignores non-GET requests', postRes.intercepted === false);

  // Canonical 12-hex lowercase ?v= gets Cache-First
  sw.fetchCalls.length = 0;
  const vCanon1 = 'https://kindid.in/app_core.js?v=0123456789ab';
  const r1 = await sw.dispatchFetch(vCanon1);
  await tick();
  check('Cold canonical 12-hex ?v= asset fetches once & caches',
    r1.intercepted && r1.response.body === 'body:' + vCanon1 + ':v1' && sw.fetchCalls.length === 1 && sw.store.has(vCanon1));

  sw.fetchCalls.length = 0;
  dynamicVersion = 2;
  const r2 = await sw.dispatchFetch(vCanon1);
  check('Repeat canonical 12-hex ?v= asset uses Cache-First with 0 network fetches',
    r2.intercepted && r2.response.body === 'body:' + vCanon1 + ':v1' && sw.fetchCalls.length === 0);

  const vCanon2 = 'https://kindid.in/app_core.js?v=fedcba987654';
  const r3 = await sw.dispatchFetch(vCanon2);
  check('New deploy 12-hex ?v= misses old cache and fetches fresh bytes',
    r3.intercepted && r3.response.body === 'body:' + vCanon2 + ':v2' && sw.fetchCalls.length === 1);

  // Non-canonical query variations & /uploads/ NEVER get immutable Cache-First
  for (const nonCanonUrl of [
    'https://kindid.in/app_core.js?v=3.4.1',
    'https://kindid.in/app_core.js?v=0123456789AB',
    'https://kindid.in/app_core.js?v=0123456789ab&extra=1',
    'https://kindid.in/style.css?v=short',
    'https://kindid.in/uploads/photo.jpg?v=0123456789ab'
  ]) {
    dynamicVersion += 1;
    await sw.dispatchFetch(nonCanonUrl);
    await tick();
    dynamicVersion += 1;
    sw.fetchCalls.length = 0;
    const second = await sw.dispatchFetch(nonCanonUrl);
    check('Non-canonical or /uploads/ URL stays network-first (' + nonCanonUrl.split('kindid.in')[1] + ')',
      sw.fetchCalls.length === 1 && second.response.body.endsWith(':v' + dynamicVersion));
  }

  // _swPutInCache rejects redirected, no-store, non-200, opaque, and authenticated responses
  const redirUrl = 'https://kindid.in/manifest-redir.json';
  nextResponseOpts = { status: 200, type: 'basic', redirected: true };
  await sw.dispatchFetch(redirUrl);
  await tick();
  check('_swPutInCache rejects redirected responses', !sw.store.has(redirUrl));

  const noStoreUrl = 'https://kindid.in/?moment=m_secret';
  nextResponseOpts = { status: 200, type: 'basic', headers: { 'Cache-Control': 'no-cache, no-store, must-revalidate' } };
  await sw.dispatchFetch(noStoreUrl, { mode: 'navigate' });
  await tick();
  check('_swPutInCache rejects Cache-Control: no-store responses', !sw.store.has(noStoreUrl));

  const partialUrl = 'https://kindid.in/chunk.js?v=0123456789ab';
  nextResponseOpts = { status: 206, type: 'basic' };
  await sw.dispatchFetch(partialUrl);
  await tick();
  check('_swPutInCache rejects non-200 responses', !sw.store.has(partialUrl));

  const opaqueUrl = 'https://cdn.example.com/lib.js';
  nextResponseOpts = { status: 0, type: 'opaque' };
  await sw.dispatchFetch(opaqueUrl);
  await tick();
  check('_swPutInCache rejects opaque cross-origin responses', !sw.store.has(opaqueUrl));

  const authHtmlUrl = 'https://kindid.in/';
  sw.store.delete(authHtmlUrl);
  nextResponseOpts = { status: 200, type: 'basic' };
  await sw.dispatchFetch(authHtmlUrl, { mode: 'navigate', headers: { Authorization: 'Bearer secret_jwt' } });
  await tick();
  check('Requests with Authorization header never populate cache', !sw.store.has(authHtmlUrl));

  // Unversioned static asset SWR
  sw.fetchCalls.length = 0;
  const manifestUrl = 'https://kindid.in/manifest.json';
  const m1 = await sw.dispatchFetch(manifestUrl);
  await tick();
  check('Cold unversioned static asset fetches & caches', m1.intercepted && sw.store.has(manifestUrl));

  sw.fetchCalls.length = 0;
  deferredReval = makeDeferred();
  const m2 = await sw.dispatchFetch(manifestUrl);
  check('Warm unversioned static asset returns cached immediately while background revalidating',
    m2.intercepted && sw.fetchCalls.length === 1);
  deferredReval.resolve(makeSwResponse('manifest-updated'));
  await Promise.all(sw.waitUntilPromises);
  await tick();
  check('Background SWR updates cache via event.waitUntil', sw.store.get(manifestUrl).body === 'manifest-updated');
  deferredReval = null;

  // HTML network-first + offline fallback
  dynamicVersion = 10;
  await sw.dispatchFetch('https://kindid.in/', { mode: 'navigate' });
  await tick();
  networkMode = 'offline';
  const offHtml = await sw.dispatchFetch('https://kindid.in/', { mode: 'navigate' });
  check('Offline HTML navigation falls back to cached non-no-store HTML',
    offHtml.intercepted && offHtml.response && offHtml.response.body === 'body:https://kindid.in/:v10');

  networkMode = 'online';
  await sw.dispatchFetch('https://kindid.in/sw.js');
  await tick();
  check('/sw.js is never written into cache', !sw.store.has('https://kindid.in/sw.js'));
}

async function runNotificationTests() {
  console.log('\n=== 2. Notifications Parallel & Independent Rendering + Race Guards ===');
  const start = APP_SRC.indexOf('async function loadNotifications() {');
  const endMarker = 'window.loadNotifications = loadNotifications;';
  const end = APP_SRC.indexOf(endMarker, start) + endMarker.length;
  const slice = APP_SRC.slice(start, end);

  const reqQueue = [];
  const notifQueue = [];
  let activeAcct = 'acct_notif_1';

  const listEl = createFakeElement('notificationsListContainer');
  const dotEl = createFakeElement('notifDot');
  const notifBtn = createFakeElement('notifBtn');
  const clearedPeers = [];

  const sandbox = {
    window: { _notifPulseTimer: null },
    sessionStorage: { getItem: () => null, setItem() {} },
    state: { notificationsFilter: 'all' },
    document: {
      getElementById(id) {
        if (id === 'notificationsListContainer') return listEl;
        if (id === 'notifDot') return dotEl;
        if (id === 'notifBtn') return notifBtn;
        return null;
      },
      createElement(tag) { return createFakeElement(tag); }
    },
    _acceptAccountId() { return activeAcct; },
    _clearPeerProfileCache(uid) { clearedPeers.push(uid); },
    loadConnectionRequests() {
      const d = makeDeferred();
      reqQueue.push(d);
      return d.promise;
    },
    apiRequest(url) {
      if (url === '/api/notifications') {
        const d = makeDeferred();
        notifQueue.push(d);
        return d.promise;
      }
      return Promise.resolve(null);
    },
    buildAvatarMarkup() { return '<span>A</span>'; },
    escapeHtml(s) { return String(s || ''); },
    openUserProfile() {},
    openChatThread() {},
    openMomentDetailModal() {},
    openCampusPage() {},
    openCollectiveMemoryPage() {},
    switchScreenView() {},
    clearTimeout() {},
    setTimeout() { return 1; },
    console,
    Promise
  };

  vm.runInNewContext(slice, sandbox, { filename: 'loadNotifications.js' });

  // Case A: Notifications resolve BEFORE slow connectionRequests — renders immediately without waiting
  const p1 = sandbox.loadNotifications();
  await tick();
  check('Both loadConnectionRequests and /api/notifications dispatch concurrently',
    reqQueue.length === 1 && notifQueue.length === 1);

  notifQueue[0].resolve({
    success: true,
    unreadCount: 1,
    notifications: [
      { id: 'n1', type: 'connection_accepted', sender_id: 'u_conn_1', title: 'Accepted', is_read: 0, created_at: new Date().toISOString() }
    ]
  });
  await tick();
  await tick();
  check('Notifications list renders immediately while connectionRequests is STILL pending',
    listEl.children.length > 0 && listEl.children.some(c => c.innerHTML && c.innerHTML.includes('Accepted')));
  check('Connection/block notifications invalidate corresponding peer SWR entry',
    clearedPeers.includes('u_conn_1'));

  reqQueue[0].reject(new Error('slow req failed'));
  await p1;
  check('Failed loadConnectionRequests does not erase already-rendered notifications',
    listEl.children.some(c => c.innerHTML && c.innerHTML.includes('Accepted')));

  // Case B: Overlapping loadNotifications — older slow response ignored, newer wins
  const pSlow = sandbox.loadNotifications();
  const pFast = sandbox.loadNotifications();
  await tick();
  notifQueue[2].resolve({
    success: true,
    notifications: [{ id: 'n_fresh', type: 'reaction', title: 'FRESH_ALERT', is_read: 1, created_at: new Date().toISOString() }]
  });
  await tick();
  await tick();
  notifQueue[1].resolve({
    success: true,
    notifications: [{ id: 'n_stale', type: 'reaction', title: 'STALE_ALERT', is_read: 1, created_at: new Date().toISOString() }]
  });
  reqQueue[1].resolve();
  reqQueue[2].resolve();
  await Promise.all([pSlow, pFast]);
  const renderedText = listEl.children.map(c => c.innerHTML || '').join('|');
  check('Overlapping loadNotifications discards stale response and keeps newer list',
    renderedText.includes('FRESH_ALERT') && !renderedText.includes('STALE_ALERT'), renderedText);

  // Case C: Account switch before response resolves drops stale notifications
  const pAcct = sandbox.loadNotifications();
  await tick();
  activeAcct = 'acct_notif_2';
  notifQueue[3].resolve({
    success: true,
    notifications: [{ id: 'n_old_acct', type: 'reaction', title: 'OLD_ACCT_SECRET', is_read: 0, created_at: new Date().toISOString() }]
  });
  reqQueue[3].resolve();
  await pAcct;
  const afterSwitchText = listEl.children.map(c => c.innerHTML || '').join('|');
  check('Account switch mid-fetch drops stale notifications payload',
    !afterSwitchText.includes('OLD_ACCT_SECRET'));

  // Case D: Rejected notifications API renders Retry card cleanly without throwing
  const pErr = sandbox.loadNotifications();
  await tick();
  notifQueue[4].reject(new Error('502'));
  reqQueue[4].resolve();
  await pErr;
  check('Rejected /api/notifications renders recoverable Retry error card',
    listEl.innerHTML.includes('Could not load alerts') && listEl.innerHTML.includes('loadNotifications()'));
}

async function runPeerProfileTests() {
  console.log('\n=== 3. Peer Profile SWR P1/P2 Privacy, Auth, Block & Mutation Invalidation ===');
  const cdnHelperStart = APP_SRC.indexOf('var KANDID_FEED_MAIN_MAX_WIDTH');
  const cdnHelperEnd = APP_SRC.indexOf('function showToast(', cdnHelperStart);
  const cdnSlice = APP_SRC.slice(cdnHelperStart, cdnHelperEnd);

  const peerStart = APP_SRC.indexOf('var _peerProfileRequestSeq = 0;');
  const peerEndMarker = 'window.declinePeerConnection = declinePeerConnection;';
  const peerEnd = APP_SRC.indexOf(peerEndMarker, peerStart) + peerEndMarker.length;
  const peerSlice = APP_SRC.slice(peerStart, peerEnd);

  // Also grab executeChatPrivacyBlock & submitBlockUser to verify real block invalidation wiring
  const chatBlockStart = APP_SRC.indexOf('async function executeChatPrivacyBlock() {');
  const chatBlockEnd = APP_SRC.indexOf('window.executeChatPrivacyBlock = executeChatPrivacyBlock;', chatBlockStart) + 'window.executeChatPrivacyBlock = executeChatPrivacyBlock;'.length;
  const chatBlockSlice = APP_SRC.slice(chatBlockStart, chatBlockEnd);

  const elemMap = {};
  for (const id of [
    'peerProfileLoading', 'peerProfileError', 'peerPublicView', 'peerPrivateView',
    'peerPublicName', 'peerPublicUsername', 'peerPublicInitial',
    'peerPublicCampus', 'peerPublicCity', 'peerPublicCampusRow', 'peerPublicCityRow', 'peerPublicLocationRow',
    'peerPublicBio', 'peerPublicAbout', 'peerPublicAvatar', 'peerPublicCoverImg', 'peerPublicMessageBtn',
    'peerPublicConnectBtn', 'peerPublicConnectText', 'peerPublicConnectIcon', 'peerPublicDeclineBtn',
    'peerPublicMomentsGrid', 'peerPublicMomentsViewAll',
    'peerPublicSharedWorld', 'peerPublicSharedCommCard', 'peerPublicSharedCommText',
    'peerPublicMutualConnCard', 'peerPublicMutualConnText',
    'peerPrivateName', 'peerPrivateUsername', 'peerPrivateBio', 'peerPrivateAvatar', 'peerPrivateCoverImg',
    'peerPrivateConnectBtn', 'peerPrivateConnectText', 'peerPrivateConnectIcon',
    'chatPrivacyConfirmBlockBtn'
  ]) {
    elemMap[id] = createFakeElement(id);
  }

  let activeAccountId = 'acct_1';
  let feedEpoch = 1;
  let profileDeferred = null;
  let sharedDeferred = null;
  let mutDeferred = null;
  const apiCalls = [];

  const sandbox = {
    window: {},
    state: { activeScreen: 'feed', activePeerUserId: null, activePeerConnectionStatus: 'none', activeChatUser: null },
    document: {
      getElementById(id) { return elemMap[id] || null; },
      createElement(tag) { return createFakeElement(tag); }
    },
    switchScreenView(name) { sandbox.state.activeScreen = name; },
    cleanProfileText(v) { return v == null ? '' : String(v).trim(); },
    escapeHtml(s) { return String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'); },
    formatTimeAgoClean() { return '2H AGO'; },
    openChatThread() {},
    openCampusPage() {},
    openProfileActionsMenu() {},
    closeChatPrivacyModal() {},
    handlePeerProfileBack() { sandbox.state.activeScreen = 'feed'; },
    loadChatConversations() {},
    loadConnectionRequests() {},
    showToast() {},
    _acceptAccountId() { return activeAccountId; },
    _getFeedSessionEpoch() { return feedEpoch; },
    apiRequest(url, opts) {
      apiCalls.push(url);
      if (url.startsWith('/api/user/profile?')) {
        profileDeferred = makeDeferred();
        return profileDeferred.promise;
      }
      if (url.startsWith('/api/user/shared-context?')) {
        sharedDeferred = makeDeferred();
        return sharedDeferred.promise;
      }
      if (url.startsWith('/api/chat/block') || url.startsWith('/api/friend/')) {
        mutDeferred = makeDeferred();
        return mutDeferred.promise;
      }
      return Promise.resolve({ success: true });
    },
    console,
    Date,
    Promise,
    Object,
    String,
    Array,
    Boolean
  };

  vm.runInNewContext(cdnSlice + '\n' + peerSlice + '\n' + chatBlockSlice, sandbox, { filename: 'peer_swr_full.js' });

  const cloudAvatar = 'https://res.cloudinary.com/kandid/image/upload/v1/ava.jpg';
  const signedMoment = 'https://res.cloudinary.com/kandid/image/upload/s--Sig123--/v1/private.jpg';
  const authMoment = 'https://res.cloudinary.com/kandid/image/authenticated/v1/chat_img.jpg';

  // 1. Refuse SWR reads & writes when _acceptAccountId() is empty (no 'anon' key)
  activeAccountId = '';
  const pEmptyAcct = sandbox.openUserProfile('u_pub1');
  await tick();
  profileDeferred.resolve({
    success: true,
    connection_status: 'none',
    user: { id: 'u_pub1', name: 'Public One', handle: 'pub1', profile_visibility: 'public', avatar_url: cloudAvatar },
    moments: [{ id: 'm1', main_img: signedMoment }, { id: 'm2', main_img: authMoment }]
  });
  sharedDeferred.resolve({ success: true, shared_communities: [], mutual_connections: [] });
  await pEmptyAcct;
  check('Signed & /authenticated/ Cloudinary URLs left untouched in peer profile moments',
    elemMap.peerPublicMomentsGrid.children[0].innerHTML.includes(signedMoment) &&
    elemMap.peerPublicMomentsGrid.children[1].innerHTML.includes(authMoment));

  sandbox.state.activeScreen = 'feed';
  const pEmptyAcct2 = sandbox.openUserProfile('u_pub1');
  await tick();
  check('Empty _acceptAccountId refuses SWR cache read & write (spinner stays flex, no anon cache)',
    elemMap.peerProfileLoading.style.display === 'flex' && elemMap.peerPublicView.style.display === 'none');
  profileDeferred.resolve({ success: true, user: { id: 'u_pub1', name: 'Public One', handle: 'pub1' }, moments: [] });
  sharedDeferred.resolve({ success: true, shared_communities: [], mutual_connections: [] });
  await pEmptyAcct2;

  // 2. Private account NEVER caches public content in SWR (guards connected private accounts against remote disconnect/block)
  activeAccountId = 'acct_1';
  sandbox.state.activeScreen = 'feed';
  const pPrivAcct = sandbox.openUserProfile('u_priv_conn');
  await tick();
  profileDeferred.resolve({
    success: true,
    is_private: false,
    connection_status: 'connected',
    user: { id: 'u_priv_conn', name: 'Priv Conn', handle: 'privc', profile_visibility: 'private', bio: 'Secret Bio' },
    moments: [{ id: 'pm1', main_img: '/uploads/pm1.jpg' }]
  });
  sharedDeferred.resolve({ success: true, shared_communities: [], mutual_connections: [] });
  await pPrivAcct;

  sandbox.state.activeScreen = 'feed';
  const pPrivRevisit = sandbox.openUserProfile('u_priv_conn');
  await tick();
  check('Private-visibility peer waits for live authorization check before rendering cached content',
    elemMap.peerProfileLoading.style.display === 'flex' && elemMap.peerPublicView.style.display === 'none');
  profileDeferred.resolve({
    success: true,
    is_private: true,
    connection_status: 'none',
    user: { id: 'u_priv_conn', name: 'Priv Conn', handle: 'privc', profile_visibility: 'private' }
  });
  sharedDeferred.resolve({ success: false });
  await pPrivRevisit;
  check('Re-locked private peer clears stale public bio/moments DOM and shows peerPrivateView',
    elemMap.peerPrivateView.style.display === 'flex' &&
    elemMap.peerPublicBio.textContent === '' &&
    elemMap.peerPublicMomentsGrid.children.length === 0);

  // 3. Public account caches cleanly, flips cleanly when server turns private, & executeChatPrivacyBlock() invalidates it
  sandbox.state.activeScreen = 'feed';
  const pPub1 = sandbox.openUserProfile('u_pub2');
  await tick();
  profileDeferred.resolve({
    success: true,
    is_private: false,
    connection_status: 'connected',
    user: { id: 'u_pub2', name: 'Pub Two', handle: 'pub2', profile_visibility: 'public', bio: 'Hello Public' },
    moments: [{ id: 'm_p2', main_img: cloudAvatar }]
  });
  sharedDeferred.resolve({ success: true, shared_communities: [{ name: 'Film' }], mutual_connections: [] });
  await pPub1;

  // Immediate cache hit when public & unchanged
  sandbox.state.activeScreen = 'feed';
  const pPub2 = sandbox.openUserProfile('u_pub2');
  await tick();
  check('Authorized public account hits SWR immediately within TTL',
    elemMap.peerProfileLoading.style.display === 'none' &&
    elemMap.peerPublicName.textContent === 'Pub Two' &&
    elemMap.peerPublicBio.textContent === 'Hello Public');

  // Revalidation returns is_private: true -> immediately wipes public DOM & hides public view
  profileDeferred.resolve({
    success: true,
    is_private: true,
    connection_status: 'none',
    user: { id: 'u_pub2', name: 'Pub Two', handle: 'pub2', profile_visibility: 'private' }
  });
  sharedDeferred.resolve({ success: true, shared_communities: [], mutual_connections: [] });
  await pPub2;
  check('Server transition to is_private=true clears cached bio/moments/shared world from DOM',
    elemMap.peerPrivateView.style.display === 'flex' &&
    elemMap.peerPublicView.style.display === 'none' &&
    elemMap.peerPublicBio.textContent === '' &&
    elemMap.peerPublicSharedCommText.textContent === '' &&
    elemMap.peerPublicMomentsGrid.children.length === 0);

  // Re-cache public u_pub2, then block from Chat via executeChatPrivacyBlock() -> cache invalidated!
  sandbox.state.activeScreen = 'feed';
  const pPub3 = sandbox.openUserProfile('u_pub2');
  await tick();
  profileDeferred.resolve({
    success: true,
    is_private: false,
    connection_status: 'connected',
    user: { id: 'u_pub2', name: 'Pub Two', handle: 'pub2', profile_visibility: 'public', bio: 'Public Again' },
    moments: []
  });
  sharedDeferred.resolve({ success: true, shared_communities: [], mutual_connections: [] });
  await pPub3;

  sandbox.state.activeChatUser = 'u_pub2';
  const pBlk = sandbox.executeChatPrivacyBlock();
  await tick();
  mutDeferred.resolve({ success: true });
  await pBlk;

  sandbox.state.activeScreen = 'feed';
  const pAfterBlock = sandbox.openUserProfile('u_pub2');
  await tick();
  check('executeChatPrivacyBlock invalidates peer SWR cache (no cached profile shown after block)',
    elemMap.peerProfileLoading.style.display === 'flex' && elemMap.peerPublicView.style.display === 'none');
  profileDeferred.resolve({ success: false });
  sharedDeferred.resolve({ success: false });
  await pAfterBlock;

  // 4. Connection mutation invalidates cache cleanly (declinePeerConnection NOT_PENDING + togglePeerConnection cancel)
  sandbox.state.activeScreen = 'feed';
  const pConnCache = sandbox.openUserProfile('u_pub3');
  await tick();
  profileDeferred.resolve({
    success: true,
    is_private: false,
    connection_status: 'pending_received',
    user: { id: 'u_pub3', name: 'Pub Three', handle: 'pub3', profile_visibility: 'public' },
    moments: []
  });
  sharedDeferred.resolve({ success: true, shared_communities: [], mutual_connections: [] });
  await pConnCache;

  const pDec = sandbox.declinePeerConnection();
  await tick();
  mutDeferred.resolve({ success: false, code: 'NOT_PENDING' });
  await pDec;
  sandbox.state.activeScreen = 'feed';
  const pAfterDecline = sandbox.openUserProfile('u_pub3');
  await tick();
  check('declinePeerConnection NOT_PENDING invalidates SWR cache before next open',
    elemMap.peerProfileLoading.style.display === 'flex');
  profileDeferred.resolve({ success: true, is_private: false, connection_status: 'none', user: { id: 'u_pub3', name: 'Pub Three', handle: 'pub3' }, moments: [] });
  sharedDeferred.resolve({ success: true, shared_communities: [], mutual_connections: [] });
  await pAfterDecline;

  // 5. Session epoch / logout / _resetFeedSessionState invalidation
  feedEpoch += 1;
  sandbox.state.activeScreen = 'feed';
  const pEpochChanged = sandbox.openUserProfile('u_pub3');
  await tick();
  check('Session epoch increment invalidates prior peer SWR entries even for same accountId',
    elemMap.peerProfileLoading.style.display === 'flex');
  profileDeferred.resolve({ success: true, user: { id: 'u_pub3', name: 'Pub Three', handle: 'pub3' }, moments: [] });
  sharedDeferred.resolve({ success: true, shared_communities: [], mutual_connections: [] });
  await pEpochChanged;

  // Verify global invalidation wiring exists across all mutation functions in app_core.js
  for (const fnCheck of [
    ['executeChatPrivacyBlock calls _clearPeerProfileCache', /executeChatPrivacyBlock[\s\S]*?_clearPeerProfileCache\(targetUserId\)/],
    ['loadConnectionRequests accept & decline call _clearPeerProfileCache', /loadConnectionRequests[\s\S]*?acceptRes\.success[\s\S]*?_clearPeerProfileCache\(r\.id\)[\s\S]*?declineRes\.success[\s\S]*?_clearPeerProfileCache\(r\.id\)/],
    ['updatePendingRequestsUI inline accept & decline call _clearPeerProfileCache', /updatePendingRequestsUI[\s\S]*?\.inline-accept[\s\S]*?_clearPeerProfileCache\(r\.id\)[\s\S]*?\.inline-decline[\s\S]*?_clearPeerProfileCache\(r\.id\)/],
    ['connectWithUser calls _clearPeerProfileCache', /connectWithUser[\s\S]*?_clearPeerProfileCache\(userId\)/],
    ['_resetFeedSessionState calls _clearPeerProfileCache', /function _resetFeedSessionState[\s\S]*?_clearPeerProfileCache\(\)/]
  ]) {
    check(fnCheck[0], fnCheck[1].test(APP_SRC));
  }

  // 6. P2 preloadedData: private preloadedData stays in spinner; public preload disables Connect/Message during load
  sandbox._clearPeerProfileCache();
  sandbox.state.activeScreen = 'feed';
  const pPrivPre = sandbox.openUserProfile('u_pre_priv', { name: 'Hidden', handle: 'hid', profile_visibility: 'private' });
  await tick();
  check('Private preloadedData refuses public pre-hydration and shows loading spinner',
    elemMap.peerProfileLoading.style.display === 'flex' && elemMap.peerPublicView.style.display === 'none');
  profileDeferred.resolve({ success: true, is_private: true, user: { id: 'u_pre_priv', name: 'Hidden', handle: 'hid', profile_visibility: 'private' } });
  sharedDeferred.resolve({ success: false });
  await pPrivPre;

  sandbox.state.activeScreen = 'feed';
  const preCallsBefore = apiCalls.length;
  const pPubPre = sandbox.openUserProfile('u_pre_pub', { name: 'Pre Public', handle: 'prepub', avatar_url: cloudAvatar });
  await tick();
  await sandbox.togglePeerConnection();
  check('preloadedData sets connection status to loading, disables Connect/Message buttons, and blocks spurious POSTs',
    elemMap.peerProfileLoading.style.display === 'none' &&
    elemMap.peerPublicConnectBtn.disabled === true &&
    elemMap.peerPublicMessageBtn.disabled === true &&
    elemMap.peerPublicConnectText.textContent === 'LOADING...' &&
    apiCalls.length === preCallsBefore + 2);
  profileDeferred.resolve({ success: true, connection_status: 'connected', user: { id: 'u_pre_pub', name: 'Pre Public', handle: 'prepub' }, moments: [] });
  sharedDeferred.resolve({ success: true, shared_communities: [], mutual_connections: [] });
  await pPubPre;
  check('Authoritative server resolution restores accurate enabled connection UI',
    elemMap.peerPublicConnectBtn.disabled === false &&
    elemMap.peerPublicConnectText.textContent === 'CONNECTED' &&
    elemMap.peerPublicMessageBtn.disabled === false);
}

async function runReactionTests() {
  console.log('\n=== 4. Reaction Overlapping Ref-Counting, Stale Order & Reduced Motion ===');
  check('index.html defines .mood-react-btn.is-reacting CSS & prefers-reduced-motion override',
    HTML_SRC.includes('.mood-react-btn.is-reacting') &&
    HTML_SRC.includes('@keyframes moodReactPulse') &&
    HTML_SRC.includes('prefers-reduced-motion: reduce'));

  const start = APP_SRC.indexOf('async function triggerReaction(');
  const end = APP_SRC.indexOf('// ====', start);
  const slice = APP_SRC.slice(start, end);

  const queue = [];
  const toasts = [];
  const pills = [];
  const tactiles = [];

  const sandbox = {
    playTactileFeedback(k) { tactiles.push(k); },
    showToast(m) { toasts.push(m); },
    updateCollectiveReactionPills(pid, d) { pills.push({ pid, d }); },
    apiRequest() {
      const d = makeDeferred();
      queue.push(d);
      return d.promise;
    }
  };
  vm.runInNewContext(slice, sandbox, { filename: 'triggerReaction.js' });

  // Overlapping rapid taps on same post & button:
  const btn = createFakeElement('reactBtn');
  const pTap1 = sandbox.triggerReaction('post_rapid', '🔥', btn);
  const pTap2 = sandbox.triggerReaction('post_rapid', '❤️', btn);

  check('Two overlapping taps keep aria-busy=true & is-reacting active',
    btn.classList.contains('is-reacting') && btn.getAttribute('aria-busy') === 'true' && toasts.length === 0 && pills.length === 0);

  // Resolve newer Tap 2 FIRST, then stale Tap 1 SECOND (out-of-order network)
  queue[1].resolve({ success: true, my_reaction: '❤️' });
  await pTap2;
  check('Newer Tap 2 updates pill cleanly while keeping aria-busy until Tap 1 also settles',
    pills.length === 1 && pills[0].d.my_reaction === '❤️' &&
    toasts[0] === 'Reacted ❤️ ✦' &&
    btn.classList.contains('is-reacting') && btn.getAttribute('aria-busy') === 'true');

  queue[0].resolve({ success: true, my_reaction: '🔥' });
  await pTap1;
  check('Stale Tap 1 does NOT overwrite Tap 2 pill or show stale toast, and settling all taps clears aria-busy',
    pills.length === 1 && toasts.length === 1 &&
    !btn.classList.contains('is-reacting') && btn.getAttribute('aria-busy') === null);

  // Rejection cleanup check
  const pFail = sandbox.triggerReaction('post_fail', '😮', btn);
  check('Pending failure tap marks aria-busy & is-reacting', btn.getAttribute('aria-busy') === 'true');
  queue[2].reject(new Error('timeout'));
  let threw = false;
  try { await pFail; } catch (e) { threw = true; }
  check('Rejection releases aria-busy & is-reacting cleanly in finally',
    threw && !btn.classList.contains('is-reacting') && btn.getAttribute('aria-busy') === null);
}

async function main() {
  await runSwTests();
  await runNotificationTests();
  await runPeerProfileTests();
  await runReactionTests();

  console.log('\n=== SUMMARY ===');
  console.log('Passed: ' + passed + ' | Failed: ' + failed);
  assert.strictEqual(failed, 0, 'Expected zero failures in Phase 2 frontend suite');
}

main().catch(err => {
  console.error(err);
  process.exit(1);
});
