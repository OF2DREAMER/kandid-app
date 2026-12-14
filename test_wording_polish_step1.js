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

console.log('=== STEP 1 WORDING & AUTHENTIC CAPTION POLISH TESTS ===\n');

// 1. HTML Copy Verification
check(
  'Daily alert banner replaces TIME FOR KINDID / SNAP NOW with calm MOMENT WINDOW / CAPTURE',
  html.includes('>MOMENT WINDOW<') &&
    html.includes('Your daily moment window is open.') &&
    !html.includes('TIME FOR KINDID') &&
    !html.includes('SNAP NOW')
);

check(
  'Capture review screen replaces ME + MY MOMENT and [ SHARE MOMENT ] brackets',
  html.includes('>REVIEW MOMENT<') &&
    html.includes('placeholder="Add a caption (optional)..."') &&
    !html.includes('ME + MY MOMENT') &&
    !html.includes('[ SHARE MOMENT ]')
);

check(
  'Reaction modal replaces KindMoji branding with REACT TO MOMENT',
  html.includes('>REACT TO MOMENT<') &&
    !html.includes('React with KindMoji')
);

check(
  'Share modal removes ANTI-FILTER FLEX CARD / Hinglish quote / Flex buttons',
  html.includes('>SHARE MOMENT<') &&
    html.includes('>Share to Instagram Story<') &&
    html.includes('>Share via WhatsApp<') &&
    !html.includes('ANTI-FILTER FLEX CARD') &&
    !html.includes('FLEX TO INSTAGRAM STORY') &&
    !html.includes('Duniya filters')
);

// 2. JS & Backend Empty-Caption Verification
check(
  'publishCapturedMoment no longer invents "Late evening. Finally quiet."',
  !jsSrc.includes('Late evening. Finally quiet.')
);

check(
  'Backend capture route no longer invents "Unfiltered moment." when caption is empty',
  serverSrc.includes('caption = str(body.get("caption") or "").strip()') &&
    !serverSrc.includes('body.get("caption", "Unfiltered moment.")')
);

check(
  'JS removes remaining user-facing "Flex to Story", "Flex Card", and "KindMoji" wording',
  !jsSrc.includes('Flex to Story') &&
    !jsSrc.includes('Flex Card') &&
    !jsSrc.includes('KindMoji Reaction') &&
    !jsSrc.includes('Selfie KindMoji') &&
    !jsSrc.includes('selfie KindMoji')
);

// 3. VM runtime checks for renderFeedCards & openStoryShareModal
function makeMockEl(tag) {
  return {
    tagName: tag.toUpperCase(),
    className: '',
    innerHTML: '',
    textContent: '',
    dataset: {},
    style: { setProperty(k, v) { this[k] = v; } },
    children: [],
    setAttribute() {},
    addEventListener() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
    appendChild(ch) { this.children.push(ch); return ch; }
  };
}

const storyDom = {
  storyShareModal: makeMockEl('div'),
  storyModalImg: makeMockEl('img'),
  storyModalLoc: makeMockEl('span'),
  storyModalVibe: makeMockEl('p'),
  storyModalHandle: makeMockEl('span'),
};

const feedRenderSrc =
  sliceBetween(jsSrc, 'function renderFeedCards(moments, container, options) {', 'function attachCardInteractions(') +
  sliceBetween(jsSrc, '// Calm Kindid Share Quotes', 'function closeStoryShareModal(');

const ctx = {
  window: {},
  document: {
    createElement: makeMockEl,
    getElementById: (id) => storyDom[id] || null,
    querySelectorAll: () => [],
    querySelector: () => null,
  },
  state: {
    activeCircle: 'foryou',
    momentCache: {
      m_cap: { id: 'm_cap', main_img: 'https://res.cloudinary.com/kandid/image/upload/v1/x.jpg', caption: 'Morning chai', author_handle: 'sarebaj', location_city: 'Supaul' },
      m_blank: { id: 'm_blank', main_img: 'https://res.cloudinary.com/kandid/image/upload/v1/y.jpg', caption: '', author_handle: 'sarebaj', location_city: 'Supaul' },
    },
  },
  KANDID_FEED_MAIN_MAX_WIDTH: 1080,
  KANDID_FEED_PIP_MAX_WIDTH: 360,
  escapeHtml: (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])),
  jsAttr: (s) => String(s == null ? '' : s),
  formatTimeAgoClean: () => 'JUST NOW',
  formatFeedCardTime: () => 'just now',
  kandidCloudinaryFeedUrl: (u) => String(u || ''),
  collectiveReactionPillHtml: () => '',
  attachCardInteractions: () => {},
  updateAllMomentTimestamps: () => {},
  _feedEnsureState: () => ({ nextCursor: '', hasMore: false, isLoading: false, loadedIds: new Set() }),
  _filterNonCommunityFeedPosts: (arr) => arr,
  _recordKnownClustersFromPosts: () => {},
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(feedRenderSrc, ctx);

const box = makeMockEl('div');
ctx.renderFeedCards([
  { id: 'm_blank', author_handle: 'sarebaj', caption: '', main_img: 'https://res.cloudinary.com/kandid/image/upload/v1/y.jpg', created_at: '2026-12-14T00:00:00Z' },
  { id: 'm_cap', author_handle: 'sarebaj', caption: 'Afternoon rain', main_img: 'https://res.cloudinary.com/kandid/image/upload/v1/x.jpg', created_at: '2026-12-14T00:00:00Z' }
], box, { append: false, circle: 'foryou' });

const blankHtml = box.children[0].innerHTML;
const capHtml = box.children[1].innerHTML;

check(
  'Feed card with empty caption omits fake <p> caption block completely',
  !blankHtml.includes('<p class="text-[12px]') &&
    !blankHtml.includes('Raw unfiltered moment.') &&
    blankHtml.includes('title="Share Moment"')
);

check(
  'Feed card with user-typed caption displays exact caption',
  capHtml.includes('"Afternoon rain"')
);

ctx.openStoryShareModal('m_cap');
check(
  'openStoryShareModal displays the moment’s own real caption when available',
  storyDom.storyModalVibe.textContent === '"Afternoon rain"' || storyDom.storyModalVibe.textContent === '"Morning chai"'
);

console.log('\n' + pass + '/' + (pass + fail) + ' checks passed');
if (fail > 0) process.exit(1);
