#!/usr/bin/env node
/**
 * Frontend tests: reaction notification click resolves the original Moment.
 *
 * Exercises the real findCachedMomentById/openMomentDetailModal helpers from
 * app_core.js with controllable API promises:
 *   - For You cache, Nearby cache, Community cache
 *   - cache miss + successful API (fresh login, old moment)
 *   - deleted / inaccessible / network failure / invalid response
 *   - duplicate clicks and stale responses
 *   - actual renderNotifItem click handler (DOM stub) + renderGlobalCards cache
 */

const fs = require('fs');
const vm = require('vm');

const SRC = fs.readFileSync('app_core.js', 'utf8');

let pass = 0;
let fail = 0;
function check(name, condition, detail) {
  if (condition) {
    pass += 1;
    console.log('  PASS ' + name);
  } else {
    fail += 1;
    console.log('  FAIL ' + name + (detail ? ' — ' + detail : ''));
  }
}

function extractFunction(name) {
  const start = SRC.indexOf('function ' + name + '(');
  if (start === -1) return null;
  let depth = 0;
  let started = false;
  for (let i = start; i < SRC.length; i += 1) {
    if (SRC[i] === '{') {
      depth += 1;
      started = true;
    } else if (SRC[i] === '}') {
      depth -= 1;
      if (started && depth === 0) return SRC.slice(start, i + 1);
    }
  }
  return null;
}

function makeElement(tagName) {
  return {
    tagName: tagName,
    children: [],
    className: '',
    innerHTML: '',
    dataset: {},
    style: {},
    _listeners: {},
    appendChild: function (child) { this.children.push(child); return child; },
    addEventListener: function (type, handler) { this._listeners[type] = handler; },
    click: function () {
      if (this._listeners.click) {
        this._listeners.click({ stopPropagation: function () {}, preventDefault: function () {} });
      }
    },
  };
}

function buildNotifEnv() {
  const calls = { detail: [], screens: [], toasts: [] };
  const env = {
    document: { createElement: makeElement },
    state: { momentCache: {}, currentUser: null },
    window: {},
    calls: calls,
    escapeHtml: function (value) { return String(value == null ? '' : value); },
    openMomentDetailModal: function (id) { calls.detail.push(id); },
    switchScreenView: function (screen) { calls.screens.push(screen); },
    showToast: function (msg) { calls.toasts.push(msg); },
    openUserProfile: function () {},
    openChatThread: function () {},
    openCampusPage: function () {},
    openCollectiveMemoryPage: function () {},
    console: console,
  };
  const source = [
    extractFunction('renderNotifItem'),
    'this.renderNotifItem = renderNotifItem;',
  ].join('\n');
  vm.runInNewContext(source, env);
  return env;
}

function buildGlobalEnv() {
  const state = { momentCache: {} };
  const container = makeElement('div');
  const env = {
    document: { createElement: makeElement },
    state: state,
    window: {},
    container: container,
    escapeHtml: function (value) { return String(value == null ? '' : value); },
    jsAttr: function (value) { return String(value == null ? '' : value); },
    kandidCloudinaryFeedUrl: function (url) { return url; },
    KANDID_FEED_MAIN_MAX_WIDTH: 1200,
    KANDID_FEED_PIP_MAX_WIDTH: 400,
    attachCardInteractions: function () {},
    console: console,
  };
  const source = [
    extractFunction('renderGlobalCards'),
    'this.renderGlobalCards = renderGlobalCards;',
  ].join('\n');
  vm.runInNewContext(source, env);
  return env;
}

function buildEnv() {
  const calls = { detail: [], screens: [], toasts: [], api: [] };
  const pending = [];
  const state = { momentCache: {}, campusLastLoadedMoments: [] };
  const env = {
    state: state,
    window: {},
    calls: calls,
    pending: pending,
    openMomentDetail: function (m) { calls.detail.push(m && m.id); },
    switchScreenView: function (screen) { calls.screens.push(screen); },
    showToast: function (msg) { calls.toasts.push(msg); },
    apiRequest: function (url) {
      calls.api.push(url);
      return new Promise(function (resolve, reject) {
        pending.push({ url: url, resolve: resolve, reject: reject });
      });
    },
    encodeURIComponent: encodeURIComponent,
    Promise: Promise,
    Array: Array,
    Object: Object,
    console: console,
  };
  const source = [
    SRC.slice(SRC.indexOf('var _momentDetailInflight'), SRC.indexOf('window.openMomentDetailModal = openMomentDetailModal;') + 'window.openMomentDetailModal = openMomentDetailModal;'.length),
    extractFunction('findCachedMomentById'),
    'this.openMomentDetailModal = openMomentDetailModal;',
    'this.findCachedMomentById = findCachedMomentById;',
  ].join('\n');
  vm.runInNewContext(source, env);
  return env;
}

function tick() {
  return new Promise(function (resolve) { setTimeout(resolve, 0); });
}

async function main() {
  console.log('\n=== REACTION NOTIFICATION CLICK TESTS ===\n');

  // Cache hits
  {
    const env = buildEnv();
    env.state.momentCache.m_foryou = { id: 'm_foryou' };
    env.openMomentDetailModal('m_foryou');
    check('For You cache hit opens detail', env.calls.detail[0] === 'm_foryou');
    check('For You cache hit makes no API request', env.calls.api.length === 0);
  }
  {
    const env = buildEnv();
    env.state.momentCache.m_nearby = { id: 'm_nearby' };
    env.openMomentDetailModal('m_nearby');
    check('Nearby cache hit opens detail', env.calls.detail[0] === 'm_nearby');
  }
  {
    const env = buildEnv();
    env.state.campusLastLoadedMoments = [{ id: 'm_community' }];
    env.openMomentDetailModal('m_community');
    check('Community cache hit opens detail', env.calls.detail[0] === 'm_community');
  }

  // Cache miss + API success
  {
    const env = buildEnv();
    env.openMomentDetailModal('m_api');
    check('cache miss requests the single-moment endpoint',
      env.calls.api[0] === '/api/moment/m_api', JSON.stringify(env.calls.api));
    env.pending[0].resolve({ success: true, moment: { id: 'm_api', caption: 'x' } });
    await tick();
    check('API success opens the fetched moment', env.calls.detail[0] === 'm_api');
    check('fetched moment is cached', env.state.momentCache.m_api && env.state.momentCache.m_api.id === 'm_api');
  }

  // Fresh login / old moment (identical resolution path, empty caches)
  {
    const env = buildEnv();
    check('fresh session starts with empty caches',
      Object.keys(env.state.momentCache).length === 0 && env.state.campusLastLoadedMoments.length === 0);
    env.openMomentDetailModal('m_old');
    env.pending[0].resolve({ success: true, moment: { id: 'm_old' } });
    await tick();
    check('old moment outside latest feed opens via API', env.calls.detail[0] === 'm_old');
  }

  // Deleted / private / network / invalid response
  {
    const env = buildEnv();
    env.openMomentDetailModal('m_deleted');
    env.pending[0].resolve({ success: false, error: 'Moment not found', code: 'MOMENT_NOT_FOUND', _status: 404 });
    await tick();
    check('deleted moment opens nothing', env.calls.detail.length === 0);
    check('deleted moment reports failure', env.calls.toasts.length === 1 && /Moment not found/.test(env.calls.toasts[0]));
  }
  {
    const env = buildEnv();
    env.openMomentDetailModal('m_private');
    env.pending[0].resolve({ success: false, error: 'Moment not found', _status: 404 });
    await tick();
    check('inaccessible moment opens nothing', env.calls.detail.length === 0);
    check('inaccessible moment reports failure', env.calls.toasts.length === 1);
  }
  {
    const env = buildEnv();
    env.openMomentDetailModal('m_network');
    env.pending[0].reject(new Error('network down'));
    await tick();
    check('network failure opens nothing', env.calls.detail.length === 0);
    check('network failure reports failure', env.calls.toasts.length === 1);
  }
  {
    const env = buildEnv();
    env.openMomentDetailModal('m_expected');
    env.pending[0].resolve({ success: true, moment: { id: 'm_wrong' } });
    await tick();
    check('mismatched response id opens nothing', env.calls.detail.length === 0);
    check('mismatched response reports failure', env.calls.toasts.length === 1);
  }

  // Duplicate clicks and stale responses
  {
    const env = buildEnv();
    env.openMomentDetailModal('m_same');
    env.openMomentDetailModal('m_same');
    check('duplicate click issues one request', env.calls.api.length === 1);
    env.pending[0].resolve({ success: true, moment: { id: 'm_same' } });
    await tick();
    check('duplicate click opens once', env.calls.detail.length === 1);
  }
  {
    const env = buildEnv();
    env.openMomentDetailModal('m_a');
    env.openMomentDetailModal('m_b');
    check('different clicks issue separate requests', env.calls.api.length === 2);
    env.pending[1].resolve({ success: true, moment: { id: 'm_b' } });
    await tick();
    env.pending[0].resolve({ success: true, moment: { id: 'm_a' } });
    await tick();
    check('only the latest click opens detail', env.calls.detail.length === 1 && env.calls.detail[0] === 'm_b',
      JSON.stringify(env.calls.detail));
  }

  // Missing / invalid target id
  {
    const env = buildEnv();
    env.openMomentDetailModal('');
    check('empty target id makes no request', env.calls.api.length === 0);
    check('empty target id falls back to feed', env.calls.screens[0] === 'feed');
    check('empty target id is not silent', env.calls.toasts.length === 1);
  }

  // Stale response protection when the newer click is a cache hit.
  {
    const env = buildEnv();
    env.openMomentDetailModal('m_pending');
    env.state.momentCache.m_cached = { id: 'm_cached' };
    env.openMomentDetailModal('m_cached');
    check('cache hit opens immediately while another request is pending',
      env.calls.detail.length === 1 && env.calls.detail[0] === 'm_cached',
      JSON.stringify(env.calls.detail));
    env.pending[0].resolve({ success: true, moment: { id: 'm_pending' } });
    await tick();
    check('late response cannot replace a newer cache-hit moment',
      env.calls.detail.length === 1 && env.calls.detail[0] === 'm_cached',
      JSON.stringify(env.calls.detail));
  }

  // Execute the actual renderNotifItem click handler with a DOM stub.
  {
    const env = buildNotifEnv();
    const item = env.renderNotifItem({
      type: 'reaction', target_id: 'm_notif_target', title: 'Actor reacted', is_read: 1,
    });
    item.click();
    check('renderNotifItem reaction click opens the target moment',
      env.calls.detail.length === 1 && env.calls.detail[0] === 'm_notif_target',
      JSON.stringify(env.calls.detail));
  }
  {
    const env = buildNotifEnv();
    const item = env.renderNotifItem({
      type: 'reaction', target_id: '', moment_id: '', title: 'Legacy reaction', is_read: 1,
    });
    item.click();
    check('legacy reaction without target safely falls back to the feed',
      env.calls.detail.length === 0 && env.calls.screens[0] === 'feed',
      JSON.stringify({ detail: env.calls.detail, screens: env.calls.screens }));
  }

  // Execute the actual renderGlobalCards cache write.
  {
    const env = buildGlobalEnv();
    env.renderGlobalCards([{
      id: 'm_nearby_rendered', caption: 'near', main_img: 'm.jpg', pip_img: 'p.jpg',
    }], env.container);
    check('renderGlobalCards puts the Nearby moment into state.momentCache',
      env.state.momentCache.m_nearby_rendered &&
        env.state.momentCache.m_nearby_rendered.id === 'm_nearby_rendered',
      JSON.stringify(Object.keys(env.state.momentCache)));
    check('renderGlobalCards renders the moment card', env.container.children.length === 1);
  }

  console.log('\n' + pass + '/' + (pass + fail) + ' checks passed');
  if (fail > 0) {
    console.log('REACTION NOTIFICATION CLICK TESTS FAILED');
    process.exit(1);
  }
  console.log('ALL REACTION NOTIFICATION CLICK TESTS PASSED');
}

main().catch(function (err) {
  console.error(err);
  process.exit(1);
});
