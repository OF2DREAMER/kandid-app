#!/usr/bin/env node
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = __dirname;
const html = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');
const jsSrc = fs.readFileSync(path.join(ROOT, 'app_core.js'), 'utf8');
const serverSrc = fs.readFileSync(path.join(ROOT, 'server.py'), 'utf8');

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

console.log('=== STEP 2 COMMUNITY TYPOGRAPHY & UNIVERSAL COPY TESTS ===\n');

const commStream = html.slice(html.indexOf('id="campusContentStream"'), html.indexOf('id="campusMomentsLoading"'));

check(
  'Community tab removes tiny 8px/9px labels, raw bullet glyph, and SCROLL DOWN / PUBLIC COMMUNITIES clutter',
  !commStream.includes('text-[8px]') &&
    !commStream.includes('text-[9px]') &&
    !commStream.includes('◉ VIEW COMMUNITY') &&
    !commStream.includes('SCROLL DOWN') &&
    !commStream.includes('PUBLIC COMMUNITIES') &&
    !commStream.includes('4 people active') &&
    commStream.includes('>VIEW COMMUNITY<') &&
    commStream.includes('text-[10px]')
);

check(
  'Search Radar and Daily Mission replace CAMPUS BLK and Your walk to class',
  html.includes('>LOCAL AREA</text>') &&
    !html.includes('>CAMPUS BLK</text>') &&
    html.includes('>Your walk outside<') &&
    !html.includes('>Your walk to class<')
);

check(
  'HTML removes hardcoded "Student" and "@student" fallback strings',
  !html.includes('>Student<') &&
    !html.includes('>@student<') &&
    html.includes('>Kindid Member<') &&
    html.includes('>@member<')
);

check(
  'JS and server replace "Shared a Moment · Campus", "IT\'S TOO QUIET AROUND HERE", and "Student" fallbacks',
  !jsSrc.includes("'Student'") &&
    !jsSrc.includes("'@student'") &&
    !jsSrc.includes('Shared a Moment · Campus') &&
    !jsSrc.includes("IT\\'S TOO QUIET AROUND HERE") &&
    !jsSrc.includes("'4 people active'") &&
    !serverSrc.includes('Shared a Moment · Campus') &&
    serverSrc.includes('Shared a Moment · Community')
);

// VM checks for renderCommunityPulseWidget, renderCommunityCards, and _formatChatConvoPreview
function makeEl(tag) {
  return {
    tagName: (tag || 'div').toUpperCase(),
    id: '',
    className: '',
    innerHTML: '',
    textContent: '',
    dataset: {},
    style: {},
    children: [],
    setAttribute() {},
    addEventListener() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
    appendChild(c) { this.children.push(c); return c; }
  };
}

const domMap = {
  communityPulseDot: makeEl('span'),
  communityPulseStatusLabel: makeEl('p'),
  communityActiveCount: makeEl('span'),
  communityPulsePreviewTiles: makeEl('div'),
};

const code =
  sliceBetween(jsSrc, 'function renderCommunityPulseWidget(pulseData) {', 'window.renderCommunityPulseWidget = renderCommunityPulseWidget;') +
  sliceBetween(jsSrc, 'function renderCommunityCards(moments, container, mode) {', 'window.renderCommunityCards = renderCommunityCards;') +
  sliceBetween(jsSrc, 'function _formatChatConvoPreview(msg, existingPreview) {', 'function _upsertChatConversationPreview(');

const ctx = {
  window: {},
  document: {
    getElementById: (id) => domMap[id] || null,
    createElement: makeEl,
    querySelectorAll: () => [],
  },
  state: {
    currentUser: { id: 'u1' },
    activeCommunityData: { id: 'c1', visibility: 'public', is_joined: true },
    attendedMoments: new Set(),
    momentCache: {},
  },
  escapeHtml: (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])),
  jsAttr: (s) => String(s == null ? '' : s),
  formatTimeAgoClean: () => 'JUST NOW',
  kandidCloudinaryFeedUrl: (u) => String(u || ''),
  KANDID_FEED_MAIN_MAX_WIDTH: 1080,
  KANDID_FEED_PIP_MAX_WIDTH: 360,
  attachCardInteractions: () => {},
  updateAllMomentTimestamps: () => {},
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(code, ctx);

ctx.renderCommunityPulseWidget({ has_live_activity: false, active_count: 0, live_moments: [] });
check(
  'renderCommunityPulseWidget sets crisp 10px HAPPENING NOW label, honest "Quiet right now", and 10px tiles',
  domMap.communityPulseStatusLabel.className.includes('text-[10px]') &&
    !domMap.communityPulseStatusLabel.className.includes('text-[8px]') &&
    domMap.communityActiveCount.textContent === 'Quiet right now' &&
    domMap.communityPulsePreviewTiles.children[2].innerHTML.includes('text-[10px]')
);

const commBox = makeEl('div');
ctx.renderCommunityCards([{
  id: 'c_1',
  user_id: 'u2',
  author_handle: '',
  main_img: 'https://res.cloudinary.com/kandid/image/upload/v1/m.jpg',
  pip_img: 'https://res.cloudinary.com/kandid/image/upload/v1/p.jpg',
  audio_url: 'https://res.cloudinary.com/kandid/video/upload/v1/a.webm',
  created_at: '2026-12-14T00:00:00Z'
}], commBox, 'stream');

const commHtml = commBox.children[0].innerHTML;
check(
  'renderCommunityCards upgrades audio bar to 10px parity and uses @member fallback',
  commHtml.includes('@member') &&
    commHtml.includes('text-[10px] text-zinc-300 font-mono-tag') &&
    commHtml.includes('aria-label="Play ambient sound"')
);

check(
  '_formatChatConvoPreview formats generic moment share as "Shared a Moment · Community"',
  ctx._formatChatConvoPreview({ message_type: 'moment', content: 'Shared a Moment' }, '') === 'Shared a Moment · Community'
);

console.log('\n' + pass + '/' + (pass + fail) + ' checks passed');
if (fail > 0) process.exit(1);
