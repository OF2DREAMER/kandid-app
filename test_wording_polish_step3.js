#!/usr/bin/env node
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = __dirname;
const html = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');
const jsSrc = fs.readFileSync(path.join(ROOT, 'app_core.js'), 'utf8');

let pass = 0;
let fail = 0;
function check(name, cond, detail) {
  if (cond) {
    pass += 1;
    console.log('  PASS: ' + name);
  } else {
    fail += 1;
    console.error('  FAIL: ' + name + (detail ? ' :: ' + detail : ''));
  }
}

function sliceBetween(src, startMarker, endMarker) {
  const s = src.indexOf(startMarker);
  if (s === -1) throw new Error('Missing start marker: ' + startMarker);
  const e = src.indexOf(endMarker, s + startMarker.length);
  if (e === -1) throw new Error('Missing end marker: ' + endMarker);
  return src.slice(s, e);
}

console.log('=== STEP 3 REVIEW STUDIO, SEQUENCE & BRAND CONSISTENCY TESTS ===\n');

const reviewBlock = sliceBetween(html, '<div id="reviewContentStream"', '<!-- Standard Feed Stream');
check(
  'Review Studio uses readable 9px/10px labels and matches Feed audio bar',
  !reviewBlock.includes('text-[7px]') &&
    !reviewBlock.includes('text-[8px]') &&
    !reviewBlock.includes('Near Quad · Supaul') &&
    !reviewBlock.includes('PLAY CLIP') &&
    !reviewBlock.includes('NO FILTERS') &&
    reviewBlock.includes('3.0s · Ambient Sound') &&
    reviewBlock.includes('▶ Play') &&
    reviewBlock.includes('⌖ Around you') &&
    reviewBlock.includes('Captured live. Dual camera + 3.0s audio.')
);

check(
  'Search Radar sheet, Onboarding search, and Invite display replace leftover campus/domain copy',
  html.includes('id="activity-sheet-title">AROUND YOU</h4>') &&
    html.includes('id="activity-sheet-subtitle">Recent Moments nearby</p>') &&
    html.includes('Search people by name or @username.') &&
    !html.includes('Search across students on campus.') &&
    html.includes('id="inviteLinkDisplay"') &&
    html.includes('>kindid.in/invite/@you<') &&
    !html.includes('kindid.network')
);

check(
  'JS removes kindid.network, Near Quad fallback, Be Real wording, and WhatsApp/Insta invite clutter',
  !jsSrc.includes('kindid.network') &&
    !jsSrc.includes('Near Quad · Supaul') &&
    !jsSrc.includes("metaLabel = 'Near Quad'") &&
    !jsSrc.includes("|| 'Near Quad'") &&
    !jsSrc.includes('Be Real & Authentic') &&
    !jsSrc.includes('Be Real, Respect Privacy') &&
    !jsSrc.includes('WhatsApp/Insta') &&
    !jsSrc.includes('Real moment across global coordinates.') &&
    !jsSrc.includes("rawCaption || 'Unfiltered moment.'")
);

function makeEl(tag) {
  return {
    tagName: (tag || 'DIV').toUpperCase(),
    id: '',
    className: '',
    innerHTML: '',
    textContent: '',
    dataset: {},
    style: {},
    children: [],
    classList: {
      add() {},
      remove() {},
    },
    setAttribute() {},
    addEventListener() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
    appendChild(c) { this.children.push(c); return c; }
  };
}

const domMap = {
  reviewApproxLocation: makeEl('span'),
  'search-activity-sheet': makeEl('div'),
  'activity-sheet-title': makeEl('h4'),
  'activity-sheet-subtitle': makeEl('p'),
  'activity-sheet-action-btn': makeEl('button'),
  'radar-footer-status': makeEl('span'),
  'final-username': { value: '' }
};

let copiedLink = '';
const toastCalls = [];

const code =
  sliceBetween(jsSrc, 'function renderGlobalCards(moments, container) {', 'window.renderGlobalCards = renderGlobalCards;') +
  sliceBetween(jsSrc, 'function renderCommunityCards(moments, container, mode) {', 'window.renderCommunityCards = renderCommunityCards;') +
  sliceBetween(jsSrc, 'async function setupReviewContextUI() {', 'window.setupReviewContextUI = setupReviewContextUI;') +
  sliceBetween(jsSrc, 'function openSearchActivitySheet(node) {', 'window.openSearchActivitySheet = openSearchActivitySheet;') +
  sliceBetween(jsSrc, 'window.copyInviteLink = function() {', '};') + '};';

const ctx = {
  window: {},
  document: {
    getElementById: (id) => domMap[id] || null,
    createElement: makeEl,
  },
  navigator: {
    clipboard: {
      writeText: (txt) => { copiedLink = txt; return Promise.resolve(); }
    }
  },
  state: {
    currentUser: null,
    activeCommunityData: { id: 'c1', visibility: 'public', is_joined: true },
    attendedMoments: new Set(),
    momentCache: {},
    currentGeoApprox: '',
  },
  escapeHtml: (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])),
  jsAttr: (s) => String(s || '').replace(/\\/g, '\\\\').replace(/'/g, "\\'"),
  formatTimeAgoClean: () => '2h ago',
  kandidCloudinaryFeedUrl: (u) => u,
  KANDID_FEED_MAIN_MAX_WIDTH: 900,
  KANDID_FEED_PIP_MAX_WIDTH: 400,
  attachCardInteractions: () => {},
  updateAllMomentTimestamps: () => {},
  closeReviewCommunityPicker: () => {},
  renderReviewDestinationOptions: () => {},
  apiRequest: async () => ({ success: false }),
  showToast: (msg) => toastCalls.push(msg),
};
ctx.window = ctx;
vm.runInNewContext(code, ctx);

// 1. Global fallback card without caption or location
const globalContainer = makeEl('div');
ctx.renderGlobalCards([{ id: 'g1', main_img: 'm.jpg', pip_img: 'p.jpg' }], globalContainer);
const globalHtml = globalContainer.children[0].innerHTML;
check(
  'renderGlobalCards omits fake caption on empty caption and falls back to member / AROUND YOU',
  !globalHtml.includes('Real moment across global coordinates') &&
    !globalHtml.includes('@hana_k') &&
    globalHtml.includes('@member') &&
    globalHtml.includes('AROUND YOU')
);

// 2. Community sequence and stream card without caption/location
const seqContainer = makeEl('div');
ctx.renderCommunityCards([{ id: 's1', user_id: 'other', main_img: 'm.jpg', pip_img: 'p.jpg', community_visibility: 'public' }], seqContainer, 'sequence');
const seqHtml = seqContainer.children[0].innerHTML;
check(
  'Community sequence card omits fake "Unfiltered moment." and "Near Quad" fallback',
  !seqHtml.includes('Unfiltered moment.') &&
    !seqHtml.includes('Near Quad') &&
    !seqHtml.includes('Near Around You') &&
    seqHtml.includes('Around You')
);

const streamContainer = makeEl('div');
ctx.renderCommunityCards([{ id: 'st1', user_id: 'other', main_img: 'm.jpg', pip_img: 'p.jpg', community_visibility: 'public' }], streamContainer, 'stream');
const streamHtml = streamContainer.children[0].innerHTML;
check(
  'Community stream card uses Around You fallback and 10px "was there" button',
  !streamHtml.includes('Near Quad') &&
    streamHtml.includes('Around You') &&
    streamHtml.includes('text-[10px]') &&
    streamHtml.includes('<span>was there</span>')
);

// 3. setupReviewContextUI without GPS and with user city
(async () => {
  ctx.state.currentUser = null;
  ctx.state.currentGeoApprox = '';
  await ctx.setupReviewContextUI();
  check(
    'setupReviewContextUI falls back cleanly to "⌖ Around you" without fake "Near Quad · Supaul"',
    domMap.reviewApproxLocation.textContent === '⌖ Around you'
  );

  ctx.state.currentUser = { id: 'u1', city: 'Patna' };
  await ctx.setupReviewContextUI();
  check(
    'setupReviewContextUI uses real user city when present',
    domMap.reviewApproxLocation.textContent === '⌖ Near Patna'
  );

  ctx.openSearchActivitySheet({ post_count: 3 });
  check(
    'openSearchActivitySheet falls back title to AROUND YOU instead of CAMPUS',
    domMap['activity-sheet-title'].textContent === 'AROUND YOU'
  );

  ctx.state.currentUser = { handle: 'mdsarebaj' };
  ctx.window.copyInviteLink();
  check(
    'copyInviteLink copies https://kindid.in/invite/@mdsarebaj',
    copiedLink === 'https://kindid.in/invite/@mdsarebaj'
  );

  console.log('\n=========================================');
  console.log('Checks: ' + (pass + fail) + ' | Passed: ' + pass + ' | Failed: ' + fail);
  process.exit(fail > 0 ? 1 : 0);
})();
