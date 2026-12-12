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
const LOADER = slice('var _acceptInFlightUserIds = {};', 'window.loadConnectionRequests = loadConnectionRequests;');
const GET_UID = slice('function getActiveUserId() {', 'window.getActiveUserId = getActiveUserId;');
const SWITCHER = slice('async function switchUserAccount(handle) {', 'window.switchUserAccount = switchUserAccount;');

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
  const toasts = [], posts = [], getCalls = [], rejects = [];
  const requestsQueue = (cfg.requests || []).slice();
  const acceptQueue = (cfg.accepts || []).slice();
  const pendingAccepts = [], pendingDeclines = [];
  let account = cfg.account || 'u_me';
  let guard = true;
  let guardCalls = 0;
  let gen = 0;

  const containerEl = makeEl('div');
  const sectionEl = makeEl('div');
  const headerEl = makeEl('div');
  const badgeEl = makeEl('div');

  const sandbox = {
    state: { pendingRequestsCount: 0, activeScreen: 'notifications', currentUser: { id: cfg.account || 'u_me' }, token: null },
    localStorage: {
      _d: {},
      setItem(k, v) { this._d[k] = String(v); },
      getItem(k) { return Object.prototype.hasOwnProperty.call(this._d, k) ? this._d[k] : null; },
      removeItem(k) { delete this._d[k]; }
    },
    closeYouSettings: () => {},
    loadYouScreen: async () => {},
    loadFeedMoments: async () => {},
    loadCampusScreen: async () => {},
    loadChatConversations: async () => {},
    loadNotifications: async () => { await sandbox.loadConnectionRequests(); },
    _prepareFeedTabForAuthTransition: () => {},
    console,
    showToast: m => {
      toasts.push(String(m));
      if (cfg.toastThrowsAt && toasts.length === cfg.toastThrowsAt) throw new Error('toast DOM failure');
    },
    playTactileFeedback: () => {},
    openUserProfile: () => {},
    _beginScopedAsyncRequest: () => ({ bucket: 'scoped', channel: 'connectionRequests', requestGen: ++gen }),
    _isScopedAsyncRequestCurrent: () => { guardCalls++; return guard; },
    apiRequest: async (endpoint, opts) => {
      if (endpoint === '/api/friend/accept') {
        posts.push({ endpoint, method: opts && opts.method, body: opts && opts.body, guardCallsAtPost: guardCalls });
        if (cfg.manualAccepts) {
          return new Promise(function(resolve) {
            pendingAccepts.push({ body: opts && opts.body, resolve: resolve });
          });
        }
        return acceptQueue.length ? acceptQueue.shift() : { success: true };
      }
      if (endpoint === '/api/auth/switch') {
        const obj = opts && opts.body ? JSON.parse(opts.body) : {};
        const handle = obj.handle || '';
        const id = (cfg.switchAccounts || {})[handle] || 'u_me';
        return { success: true, token: 'tok_' + id, user: { id: id, handle: handle } };
      }
      if (endpoint === '/api/friend/reject') {
        rejects.push({ endpoint, method: opts && opts.method, body: opts && opts.body });
        if (cfg.manualDeclines) {
          return new Promise(function(resolve) {
            pendingDeclines.push({ body: opts && opts.body, resolve: resolve });
          });
        }
        return { success: true };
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
  vm.runInContext(ESC + '\n' + AVATAR + '\n' + GET_UID + '\n' + LOADER + '\n' + SWITCHER, sandbox);

  return {
    sandbox, containerEl, sectionEl, toasts, posts, getCalls, pendingAccepts, pendingDeclines, rejects,
    setAccount(id) { sandbox.state.currentUser = { id: id }; },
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
    // T6: repaint while the Accept POST is still pending. The replacement
    // card must be disabled, a tap on it must not POST, and success must
    // clear the guard and reconcile the list.
    const req6 = { id: 'u_req6', name: 'AB', handle: 'ab', campus: 'C' };
    const h6 = makeHarness({ requests: [[req6], [req6]], manualAccepts: true });
    await h6.sandbox.loadConnectionRequests();
    const item6 = h6.containerEl.children[0];
    const c6 = clickAccept(item6);
    await tick(0);
    await h6.sandbox.loadConnectionRequests();
    const newItem6 = h6.containerEl.children[h6.containerEl.children.length - 1];
    const newBtn6 = newItem6.querySelector('.accept-btn');
    const c6b = clickAccept(newItem6);
    await tick(0);
    out.t6_repaint_pending = {
      repainted: newItem6 !== item6,
      oldCardDetached: item6.isConnected === false,
      posts: h6.posts.length,
      newButtonDisabled: newBtn6.disabled === true,
      newButtonInFlight: newBtn6.dataset.inFlight === '1',
      guardSize: Object.keys(h6.sandbox._acceptInFlightUserIds || {}).length
    };
    h6.pendingAccepts[0].resolve({ success: true });
    await Promise.all([c6.p, c6b.p]);
    out.t6_success = {
      posts: h6.posts.length,
      cardsLeft: h6.containerEl.children.length,
      guardSize: Object.keys(h6.sandbox._acceptInFlightUserIds || {}).length
    };

    // T7: failure after the repaint must re-enable the card that is on
    // screen now, clear the guard, and permit a retry.
    const req7 = { id: 'u_req7', name: 'AB', handle: 'ab', campus: 'C' };
    const h7 = makeHarness({ requests: [[req7], [req7]], manualAccepts: true });
    await h7.sandbox.loadConnectionRequests();
    const item7 = h7.containerEl.children[0];
    const c7 = clickAccept(item7);
    await tick(0);
    await h7.sandbox.loadConnectionRequests();
    const newItem7 = h7.containerEl.children[h7.containerEl.children.length - 1];
    const newBtn7 = newItem7.querySelector('.accept-btn');
    const c7b = clickAccept(newItem7);
    await tick(0);
    const postsBeforeFailure = h7.posts.length;
    h7.pendingAccepts[0].resolve({ success: false, error: 'Server error (500)' });
    await Promise.all([c7.p, c7b.p]);
    out.t7_failure = {
      posts: postsBeforeFailure,
      newButtonDisabled: newBtn7.disabled,
      newButtonInFlight: newBtn7.dataset.inFlight === undefined ? null : newBtn7.dataset.inFlight,
      cardOpacity: newItem7.style.opacity,
      lastToast: h7.toasts.length ? h7.toasts[h7.toasts.length - 1] : '',
      guardSize: Object.keys(h7.sandbox._acceptInFlightUserIds || {}).length
    };
    const c7c = clickAccept(newItem7);
    await tick(0);
    out.t7_retry_started = {
      posts: h7.posts.length,
      retryTarget: h7.pendingAccepts.length > 1 ? h7.pendingAccepts[1].body.target_user_id : null
    };
    h7.pendingAccepts[1].resolve({ success: true });
    await c7c.p;
    out.t7_after_retry = {
      posts: h7.posts.length,
      cardsLeft: h7.containerEl.children.length,
      guardSize: Object.keys(h7.sandbox._acceptInFlightUserIds || {}).length
    };

    // T8: two different requesters can be accepted at the same time.
    const h8 = makeHarness({
      requests: [[{ id: 'u_a', name: 'AA', handle: 'a', campus: 'C' }, { id: 'u_b', name: 'BB', handle: 'b', campus: 'C' }]],
      manualAccepts: true
    });
    await h8.sandbox.loadConnectionRequests();
    const cardA = h8.containerEl.children[0];
    const cardB = h8.containerEl.children[1];
    const ca8 = clickAccept(cardA);
    const cb8 = clickAccept(cardB);
    await tick(0);
    out.t8_concurrent = {
      posts: h8.posts.length,
      ids: h8.pendingAccepts.map(function(p) { return p.body && p.body.target_user_id; }),
      bothDisabled: cardA.querySelector('.accept-btn').disabled === true && cardB.querySelector('.accept-btn').disabled === true,
      guardSize: Object.keys(h8.sandbox._acceptInFlightUserIds || {}).length
    };
    h8.pendingAccepts[0].resolve({ success: true });
    h8.pendingAccepts[1].resolve({ success: true });
    await Promise.all([ca8.p, cb8.p]);
    out.t8_after = {
      posts: h8.posts.length,
      guardSize: Object.keys(h8.sandbox._acceptInFlightUserIds || {}).length
    };


    // T9: an exception after the guard is set must release it.
    const req9 = { id: 'u_req9', name: 'AB', handle: 'ab', campus: 'C' };
    const h9 = makeHarness({ requests: [[req9], [req9]], manualAccepts: true, toastThrowsAt: 1 });
    await h9.sandbox.loadConnectionRequests();
    const item9 = h9.containerEl.children[0];
    await clickAccept(item9).p;
    out.t9_exception = {
      posts: h9.posts.length,
      guardSize: Object.keys(h9.sandbox._acceptInFlightUserIds || {}).length,
      acceptEnabled: item9.querySelector('.accept-btn').disabled === false,
      lastToast: h9.toasts.length ? h9.toasts[h9.toasts.length - 1] : ''
    };
    await h9.sandbox.loadConnectionRequests();
    const newItem9 = h9.containerEl.children[h9.containerEl.children.length - 1];
    const newBtn9 = newItem9.querySelector('.accept-btn');
    out.t9_after_repaint = { enabled: newBtn9.disabled === false };
    const c9b = clickAccept(newItem9);
    await tick(0);
    out.t9_retry_started = { posts: h9.posts.length };
    h9.pendingAccepts[0].resolve({ success: true });
    await c9b.p;
    out.t9_retry_done = { posts: h9.posts.length, cardsLeft: h9.containerEl.children.length };

    // T10: account A's pending accept must not disable account B's card, and
    // switching back to A while its POST is pending must not allow a repeat.
    const req10 = { id: 'u_req10', name: 'AB', handle: 'ab', campus: 'C' };
    const h10 = makeHarness({ requests: [[req10], [req10], [req10], [req10]], manualAccepts: true, account: 'u_acctA' });
    await h10.sandbox.loadConnectionRequests();
    const c10 = clickAccept(h10.containerEl.children[0]);
    await tick(0);
    h10.setAccount('u_acctB');
    h10.sandbox._clearAcceptCardsForOtherAccounts();
    const keysAfterDrop = Object.keys(h10.sandbox._acceptRequestCards || {});
    await h10.sandbox.loadConnectionRequests();
    const bCardKeys = Object.keys(h10.sandbox._acceptRequestCards || {});
    const bCard = h10.containerEl.children[h10.containerEl.children.length - 1];
    const bBtn = bCard.querySelector('.accept-btn');
    const bCardEnabled = bBtn.disabled === false;
    const cb10 = clickAccept(bCard);
    await tick(0);
    const postsAfterB = h10.posts.length;
    h10.setAccount('u_acctA');
    h10.sandbox._clearAcceptCardsForOtherAccounts();
    await h10.sandbox.loadConnectionRequests();
    const aCard2 = h10.containerEl.children[h10.containerEl.children.length - 1];
    const aBtn2 = aCard2.querySelector('.accept-btn');
    const aDisabledOnReturn = aBtn2.disabled === true;
    clickAccept(aCard2);
    await tick(0);
    out.t10_account_switch = {
      cardKeysAfterDrop: keysAfterDrop,
      cardKeysAfterSwitch: bCardKeys,
      postsAfterA: 1,
      bCardEnabled: bCardEnabled,
      postsAfterB: postsAfterB,
      aCardDisabledOnReturn: aDisabledOnReturn,
      postsAfterReturnTap: h10.posts.length,
      ids: h10.pendingAccepts.map(function(p) { return p.body && p.body.target_user_id; }),
      guardSize: Object.keys(h10.sandbox._acceptInFlightUserIds || {}).length
    };

    // T11: a late response from account A must not touch account B's screen.
    const req11 = { id: 'u_req11', name: 'AB', handle: 'ab', campus: 'C' };
    const h11 = makeHarness({ requests: [[req11], [req11]], manualAccepts: true, account: 'u_acctA' });
    await h11.sandbox.loadConnectionRequests();
    const c11 = clickAccept(h11.containerEl.children[0]);
    await tick(0);
    h11.setAccount('u_acctB');
    h11.sandbox._clearAcceptCardsForOtherAccounts();
    await h11.sandbox.loadConnectionRequests();
    const bCard11 = h11.containerEl.children[h11.containerEl.children.length - 1];
    const toastsBefore = h11.toasts.length;
    h11.pendingAccepts[0].resolve({ success: true });
    await c11.p;
    await tick(0);
    out.t11_late_response = {
      posts: h11.posts.length,
      bCardConnected: bCard11.isConnected === true,
      bButtonEnabled: bCard11.querySelector('.accept-btn').disabled === false,
      newToasts: h11.toasts.length - toastsBefore,
      guardSize: Object.keys(h11.sandbox._acceptInFlightUserIds || {}).length
    };

    // T12: a pending accept blocks decline on the same card.
    const req12 = { id: 'u_req12', name: 'AB', handle: 'ab', campus: 'C' };
    const h12 = makeHarness({ requests: [[req12]], manualAccepts: true, manualDeclines: true });
    await h12.sandbox.loadConnectionRequests();
    const card12 = h12.containerEl.children[0];
    const c12 = clickAccept(card12);
    await tick(0);
    const dBtn12 = card12.querySelector('.decline-btn');
    const declineDisabled = dBtn12.disabled === true;
    await dBtn12._listeners.click({ stopPropagation() {} });
    out.t12_decline_blocked = {
      rejects: h12.rejects.length,
      declineDisabled: declineDisabled,
      acceptPosts: h12.posts.length
    };
    h12.pendingAccepts[0].resolve({ success: true });
    await c12.p;

    // T13: a pending decline blocks accept on the same card.
    const h13 = makeHarness({ requests: [[req12]], manualAccepts: true, manualDeclines: true });
    await h13.sandbox.loadConnectionRequests();
    const card13 = h13.containerEl.children[0];
    const dBtn13 = card13.querySelector('.decline-btn');
    const d13 = dBtn13._listeners.click({ stopPropagation() {} });
    await tick(0);
    const aBtn13 = card13.querySelector('.accept-btn');
    const acceptDisabled = aBtn13.disabled === true;
    await aBtn13._listeners.click({ stopPropagation() {}, currentTarget: aBtn13 });
    await tick(0);
    out.t13_accept_blocked = {
      posts: h13.posts.length,
      declines: h13.rejects.length,
      acceptDisabled: acceptDisabled
    };
    h13.pendingDeclines[0].resolve({ success: true });
    await d13;


    // T14: the real switchUserAccount() runs the account isolation. A's POST
    // stays pending across both switches.
    const req14 = { id: 'u_reqX', name: 'AB', handle: 'ab', campus: 'C' };
    const h14 = makeHarness({
      account: 'u_acctA',
      requests: [[req14], [req14], [req14], []],
      manualAccepts: true,
      switchAccounts: { bob: 'u_acctB', alice: 'u_acctA' }
    });
    await h14.sandbox.loadConnectionRequests();
    const cardA1_14 = h14.containerEl.children[0];
    const acceptA14 = clickAccept(cardA1_14);
    await tick(0);
    await h14.sandbox.switchUserAccount('bob');
    const keysAfterSwitchToB = Object.keys(h14.sandbox._acceptRequestCards || {});
    const cardB14 = h14.containerEl.children[h14.containerEl.children.length - 1];
    const bBtn14 = cardB14.querySelector('.accept-btn');
    const bEnabled14 = bBtn14.disabled === false;
    const acceptB14 = clickAccept(cardB14);
    await tick(0);
    const afterB = {
      posts: h14.posts.length,
      payloads: h14.posts.map(function(p) { return p.body && p.body.target_user_id; }),
      guardKeys: Object.keys(h14.sandbox._acceptInFlightUserIds || {}).sort(),
      bEnabled: bEnabled14,
      cardKeys: keysAfterSwitchToB,
      switchToastSeen: h14.toasts.some(function(t) { return t.indexOf('Switched user to @bob') === 0; }),
      connectedToastBeforeResolve: h14.toasts.filter(function(t) { return t.indexOf('Connected with') === 0; }).length,
      tokenAfterSwitch: h14.sandbox.state.token,
      storedUser: h14.sandbox.localStorage.getItem('kandid_active_uid')
    };
    await h14.sandbox.switchUserAccount('alice');
    const keysAfterBackToA14 = Object.keys(h14.sandbox._acceptRequestCards || {});
    const cardA2_14 = h14.containerEl.children[h14.containerEl.children.length - 1];
    const aBtn2_14 = cardA2_14.querySelector('.accept-btn');
    const aDisabled14 = aBtn2_14.disabled === true;
    clickAccept(cardA2_14);
    await tick(0);
    const postsAfterReturnTap = h14.posts.length;
    h14.pendingAccepts[0].resolve({ success: true });
    await acceptA14;
    await tick(0);
    out.t14_real_switch = Object.assign({}, afterB, {
      keysAfterBackToA: keysAfterBackToA14,
      aCardDisabled: aDisabled14,
      postsAfterReturnTap: postsAfterReturnTap,
      postsFinal: h14.posts.length,
      guardKeysFinal: Object.keys(h14.sandbox._acceptInFlightUserIds || {}).sort(),
      cardKeysFinal: Object.keys(h14.sandbox._acceptRequestCards || {}),
      cardsLeft: h14.containerEl.children.length,
      connectedToastCount: h14.toasts.filter(function(t) { return t.indexOf('Connected with') === 0; }).length,
      acceptedAccount: h14.sandbox.state.currentUser.id
    });
    h14.pendingAccepts[1].resolve({ success: true });
    await acceptB14;
    await tick(0);
    out.t14_after_b_resolve = {
      guardSize: Object.keys(h14.sandbox._acceptInFlightUserIds || {}).length,
      cardKeys: Object.keys(h14.sandbox._acceptRequestCards || {}),
      cardsLeft: h14.containerEl.children.length,
      connectedToastCount: h14.toasts.filter(function(t) { return t.indexOf('Connected with') === 0; }).length
    };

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


class TestAcceptAcrossRepaints(NotificationAcceptAvatarBase):
    def test_20_repaint_while_pending_keeps_one_post_and_disables_new_card(self):
        t = self.out["t6_repaint_pending"]
        self.assertTrue(t["repainted"], "the refresh must replace the card")
        self.assertTrue(t["oldCardDetached"], "the old card must no longer be in the list")
        self.assertEqual(t["posts"], 1, "a tap on the replacement card must not POST again")
        self.assertTrue(t["newButtonDisabled"], "the replacement button must stay disabled")
        self.assertTrue(t["newButtonInFlight"])
        self.assertEqual(t["guardSize"], 1, "one requester must be guarded while its POST is pending")

    def test_21_pending_repaint_success_clears_guard_and_list(self):
        t = self.out["t6_success"]
        self.assertEqual(t["posts"], 1)
        self.assertEqual(t["guardSize"], 0, "the guard must be cleared on success")
        self.assertEqual(t["cardsLeft"], 0, "the accepted request must leave the list")

    def test_22_failure_after_repaint_restores_live_card_and_allows_retry(self):
        t = self.out["t7_failure"]
        self.assertEqual(t["posts"], 1)
        self.assertFalse(t["newButtonDisabled"], "the card on screen must be usable again")
        self.assertIsNone(t["newButtonInFlight"], "the in-flight flag must be cleared")
        self.assertEqual(t["cardOpacity"], "", "the card must not stay dimmed")
        self.assertIn("Server error (500)", t["lastToast"])
        self.assertEqual(t["guardSize"], 0, "a failed accept must release the guard")
        r = self.out["t7_retry_started"]
        self.assertEqual(r["posts"], 2, "a retry after a failure must send a new POST")
        self.assertEqual(r["retryTarget"], "u_req7")
        a = self.out["t7_after_retry"]
        self.assertEqual(a["posts"], 2)
        self.assertEqual(a["guardSize"], 0)
        self.assertEqual(a["cardsLeft"], 0)

    def test_23_independent_requesters_accept_concurrently(self):
        t = self.out["t8_concurrent"]
        self.assertEqual(t["posts"], 2, "two requesters must send two POSTs")
        self.assertEqual(t["ids"], ["u_a", "u_b"])
        self.assertTrue(t["bothDisabled"])
        self.assertEqual(t["guardSize"], 2)
        a = self.out["t8_after"]
        self.assertEqual(a["posts"], 2, "no extra POST after both complete")
        self.assertEqual(a["guardSize"], 0, "both guards must be cleared")



class TestGuardLifecycle(NotificationAcceptAvatarBase):
    def test_24_exception_after_guard_releases_and_allows_retry(self):
        t = self.out["t9_exception"]
        self.assertEqual(t["posts"], 0, "the POST must not start when the toast throws")
        self.assertEqual(t["guardSize"], 0, "the guard must be released after an exception")
        self.assertTrue(t["acceptEnabled"], "the card must be usable again")
        self.assertIn("Could not accept", t["lastToast"])
        self.assertTrue(self.out["t9_after_repaint"]["enabled"], "a repainted card must be enabled")
        r = self.out["t9_retry_started"]
        self.assertEqual(r["posts"], 1, "the retry must send exactly one POST")
        d = self.out["t9_retry_done"]
        self.assertEqual(d["posts"], 1, "no second POST after the retry completes")
        self.assertEqual(d["cardsLeft"], 0)

    def test_25_pending_accept_does_not_disable_another_account(self):
        t = self.out["t10_account_switch"]
        self.assertEqual(t["cardKeysAfterDrop"], [],
                         "the previous account's card reference must be dropped")
        self.assertEqual(t["cardKeysAfterSwitch"], ["u_acctB|u_req10"],
                         "only the current account's card reference is kept")
        self.assertTrue(t["bCardEnabled"], "account B's card must stay usable")
        self.assertEqual(t["postsAfterB"], 2, "account B must be able to accept its own request")
        self.assertTrue(t["aCardDisabledOnReturn"], "switching back must not allow a repeat tap")
        self.assertEqual(t["postsAfterReturnTap"], 2, "no third POST after switching back")
        self.assertEqual(t["ids"], ["u_req10", "u_req10"])
        self.assertEqual(t["guardSize"], 2, "each account keeps its own pending guard")

    def test_26_late_response_does_not_touch_the_other_account(self):
        t = self.out["t11_late_response"]
        self.assertEqual(t["posts"], 1)
        self.assertTrue(t["bCardConnected"], "account B's card must stay on screen")
        self.assertTrue(t["bButtonEnabled"])
        self.assertEqual(t["newToasts"], 0, "no toast from the previous account")
        self.assertEqual(t["guardSize"], 0, "the settled guard must be released")

    def test_27_pending_accept_blocks_decline(self):
        t = self.out["t12_decline_blocked"]
        self.assertTrue(t["declineDisabled"], "the decline button must be disabled")
        self.assertEqual(t["rejects"], 0, "no reject POST while the accept is pending")
        self.assertEqual(t["acceptPosts"], 1)

    def test_28_pending_decline_blocks_accept(self):
        t = self.out["t13_accept_blocked"]
        self.assertTrue(t["acceptDisabled"], "the accept button must be disabled")
        self.assertEqual(t["posts"], 0, "no accept POST while the decline is pending")
        self.assertEqual(t["declines"], 1)



class TestRealAccountSwitch(NotificationAcceptAvatarBase):
    def test_29_real_switch_user_account_keeps_account_isolation(self):
        t = self.out["t14_real_switch"]
        self.assertEqual(t["posts"], 2, "one POST per account")
        self.assertEqual(t["payloads"], ["u_reqX", "u_reqX"])
        self.assertTrue(t["tokenAfterSwitch"].endswith("u_acctB"),
                        "the real switchUserAccount body ran")
        self.assertEqual(t["storedUser"], "u_acctB")
        self.assertTrue(t["switchToastSeen"])
        self.assertTrue(t["bEnabled"], "B's card must be enabled after the real switch")
        self.assertEqual(t["cardKeys"], ["u_acctB|u_reqX"],
                         "switchUserAccount must drop A's card reference")
        self.assertEqual(t["guardKeys"], ["u_acctA|u_reqX", "u_acctB|u_reqX"])
        self.assertEqual(t["connectedToastBeforeResolve"], 0,
                         "no cross-account success toast")
        self.assertTrue(t["aCardDisabled"], "A's card must stay disabled while its POST is pending")
        self.assertEqual(t["postsAfterReturnTap"], 2, "no third POST after switching back")
        self.assertEqual(t["keysAfterBackToA"], ["u_acctA|u_reqX"])
        self.assertEqual(t["postsFinal"], 2)
        self.assertEqual(t["cardKeysFinal"], [], "the settled card is dropped after reconcile")
        self.assertEqual(t["cardsLeft"], 0)
        self.assertEqual(t["guardKeysFinal"], ["u_acctB|u_reqX"],
                         "B's pending accept must stay guarded")
        self.assertEqual(t["connectedToastCount"], 1, "the accept toast belongs to A")
        self.assertEqual(t["acceptedAccount"], "u_acctA")

    def test_30_b_response_after_switch_does_not_touch_a(self):
        t = self.out["t14_after_b_resolve"]
        self.assertEqual(t["guardSize"], 0, "the late B response releases its guard")
        self.assertEqual(t["cardsLeft"], 0)
        self.assertEqual(t["connectedToastCount"], 1,
                         "A's toast count must not grow after B settles")


class TestAcceptRewardWordingRemoved(unittest.TestCase):
    """Connection acceptance must not promise XP in any acceptance surface."""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(PROJECT_DIR, "app_core.js"), "r", encoding="utf-8") as f:
            cls.src = f.read()

    def _slice(self, start, end):
        i = self.src.index(start)
        j = self.src.index(end, i)
        return self.src[i:j]

    def test_31_no_accept_toast_promises_xp(self):
        self.assertNotIn("+25 XP", self.src)
        loader = self._slice(
            "async function loadConnectionRequests()",
            "window.loadConnectionRequests = loadConnectionRequests;",
        )
        self.assertNotIn("XP", loader)
        self.assertIn("'Connected with @'", loader)
        you = self._slice(
            "function updatePendingRequestsUI(",
            "window.updatePendingRequestsUI = updatePendingRequestsUI;",
        )
        self.assertNotIn("XP", you)
        self.assertIn("'Connected with @'", you)
        connect = self._slice("async function connectWithUser(", "window.connectWithUser = connectWithUser;")
        self.assertNotIn("XP", connect)
        self.assertIn("Connection established", connect)

    def test_32_other_xp_messages_are_untouched(self):
        # Community creation, moment share and invite rewards keep their wording.
        self.assertIn("+50 XP", self.src)
        self.assertIn("+100 XP", self.src)
        self.assertIn("Community", self.src)


if __name__ == "__main__":
    unittest.main(verbosity=2)
