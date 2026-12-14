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

console.log('=== UPGRADE #3: FEED MEDIA & CHAT HEADER POLISH TESTS ===\n');

// 1. Chat Home Header & Bell Icon Parity
const chatStart = html.indexOf('id="screen-chat-home"');
const chatEnd = html.indexOf('id="screen-chat-new"');
const chatSection = html.slice(chatStart, chatEnd);
const chatHeader = chatSection.slice(0, chatSection.indexOf('</header>'));

check(
  'Chat Home header includes Kindid favicon logo + monospace KINDID wordmark',
  chatHeader.includes('src="/favicon.svg"') &&
    chatHeader.includes('font-mono-tag">KINDID</span>') &&
    chatHeader.includes('border-b border-zinc-800/80')
);

check(
  'Chat Home notification bell uses consistent bell icon (no legacy Saturn ellipse) and aria-label',
  chatHeader.includes('id="chatNotifBtn"') &&
    chatHeader.includes('aria-label="Notifications"') &&
    chatHeader.includes('M4.9 15.9') &&
    !chatHeader.includes('<ellipse')
);

check(
  'Chat search clear button includes accessible aria-label',
  chatSection.includes('id="chatSearchClearBtn"') &&
    chatSection.includes('aria-label="Clear chat search"')
);

// 2. Live renderFeedCards, attachCardInteractions, playFeedAudio & _chatConversationRowHTML in VM
function makeMockEl(tag) {
  return {
    tagName: tag.toUpperCase(),
    className: '',
    innerHTML: '',
    dataset: {},
    attributes: {},
    style: {},
    listeners: {},
    nextElementSibling: null,
    children: [],
    setAttribute(k, v) { this.attributes[k] = String(v); },
    removeAttribute(k) { delete this.attributes[k]; },
    addEventListener(t, fn) { this.listeners[t] = fn; },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    appendChild(ch) { this.children.push(ch); return ch; }
  };
}

const audioInstances = [];
const toasts = [];

class FakeAudio {
  constructor(url) {
    this.url = url;
    this.paused = false;
    this.ended = false;
    this.playCalls = 0;
    this.pauseCalls = 0;
    audioInstances.push(this);
  }
  play() {
    this.playCalls += 1;
    this.paused = false;
    return Promise.resolve();
  }
  pause() {
    this.pauseCalls += 1;
    this.paused = true;
  }
}

const renderCode =
  sliceBetween(jsSrc, 'function renderFeedCards(moments, container, options) {', 'function attachCardInteractions(card, momentData) {') +
  sliceBetween(jsSrc, 'function attachCardInteractions(card, momentData) {', 'function triggerReaction(') +
  sliceBetween(jsSrc, 'function playFeedAudio(audioUrl) {', 'window.playFeedAudio = playFeedAudio;') +
  sliceBetween(jsSrc, 'function _chatConversationView(c) {', 'function renderChatConversations(');

const ctx = {
  window: {},
  document: { createElement: makeMockEl, querySelectorAll: () => [] },
  state: { activeCircle: 'foryou', momentCache: {} },
  Audio: FakeAudio,
  activeAudioInstance: null,
  KANDID_FEED_MAIN_MAX_WIDTH: 1080,
  KANDID_FEED_PIP_MAX_WIDTH: 360,
  escapeHtml: (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])),
  jsAttr: (s) => String(s == null ? '' : s).replace(/['"\\]/g, ''),
  formatTimeAgoClean: () => '2 HR AGO',
  formatFeedCardTime: () => '2h ago',
  formatChatTime: () => '5m ago',
  kandidCloudinaryFeedUrl: (u) => String(u || ''),
  collectiveReactionPillHtml: () => '',
  updateAllMomentTimestamps: () => {},
  _feedEnsureState: () => (ctx.state.feed = ctx.state.feed || { nextCursor: '', hasMore: true, isLoading: false, loadedIds: new Set() }),
  _filterNonCommunityFeedPosts: (arr) => arr,
  _recordKnownClustersFromPosts: () => {},
  showToast: (msg) => toasts.push(msg),
  playTactileFeedback: () => {},
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(renderCode, ctx);

const feedContainer = makeMockEl('div');
ctx.renderFeedCards([
  {
    id: 'p1',
    user_id: 'u1',
    author_handle: 'sam.lens',
    avatar_url: 'https://res.cloudinary.com/kandid/image/upload/v1/av1.jpg',
    caption: 'First card',
    main_img: 'https://res.cloudinary.com/kandid/image/upload/v1/m1.jpg',
    pip_img: 'https://res.cloudinary.com/kandid/image/upload/v1/p1.jpg',
    audio_url: 'https://res.cloudinary.com/kandid/video/upload/v1/a1.webm',
    audio_duration: '3.0s',
    created_at: '2026-12-14T00:00:00Z'
  },
  {
    id: 'p2',
    user_id: 'u2',
    author_handle: '@zara',
    avatar_url: '',
    caption: 'Broken/missing media card',
    main_img: '',
    pip_img: '',
    created_at: '2026-12-14T00:00:00Z'
  },
  {
    id: 'p3',
    user_id: 'u3',
    author_handle: 'third',
    avatar_url: '',
    caption: 'Third lazy card',
    main_img: 'https://res.cloudinary.com/kandid/image/upload/v1/m3.jpg',
    pip_img: 'https://res.cloudinary.com/kandid/image/upload/v1/p3.jpg',
    created_at: '2026-12-14T00:00:00Z'
  }
], feedContainer, { append: false, circle: 'foryou' });

const html1 = feedContainer.children[0].innerHTML;
const html2 = feedContainer.children[1].innerHTML;
const html3 = feedContainer.children[2].innerHTML;

check(
  'First Feed card decodes asynchronously without lazy-loading blocking above-the-fold main image',
  html1.includes('decoding="async"') &&
    !html1.slice(0, html1.indexOf('sub-camera-pip')).includes('loading="lazy"') &&
    html1.includes('class="feed-img-fallback') &&
    html1.indexOf('display:none;') > html1.indexOf('class="feed-img-fallback')
);

check(
  'Third Feed card enables loading="lazy" on main-stage-img',
  html3.slice(0, html3.indexOf('sub-camera-pip')).includes('loading="lazy"')
);

check(
  'Empty media URLs omit empty src="" and reveal placeholder camera fallbacks instead',
  !html2.includes('src=""') &&
    html2.indexOf('style="display:flex;"') > html2.indexOf('feed-img-fallback') &&
    html2.indexOf('style="display:flex;"', html2.indexOf('feed-pip-fallback')) > html2.indexOf('feed-pip-fallback')
);

check(
  'Missing author avatar derives handle initial ("Z" for @zara) and broken avatar URL attaches onerror initial fallback ("S" for sam.lens)',
  html2.includes('>Z</span>') &&
    !html2.includes('>K</span>') &&
    html1.includes('onerror="this.style.display=\'none\';var fb=this.nextElementSibling;if(fb)fb.style.display=\'flex\';"') &&
    html1.includes('>S</span>')
);

check(
  'Feed audio bar raises typography/button contrast to 10px with aria-label and audio_duration support',
  html1.includes('text-[10px] text-zinc-300') &&
    html1.includes('text-[10px] font-mono-tag rounded-md') &&
    html1.includes('aria-label="Play ambient sound"') &&
    html1.includes('3.0s · Ambient Sound')
);

// Test playFeedAudio pause-on-second-tap toggle
ctx.playFeedAudio('https://res.cloudinary.com/kandid/video/upload/v1/a1.webm');
ctx.playFeedAudio('https://res.cloudinary.com/kandid/video/upload/v1/a1.webm');
check(
  'playFeedAudio toggles pause on second tap for active track',
  audioInstances.length === 1 &&
    audioInstances[0].playCalls === 1 &&
    audioInstances[0].pauseCalls === 1 &&
    toasts.includes('Paused ambient sound')
);

// Test Chat Home row avatar fallback
const chatRowWithAvatar = ctx._chatConversationRowHTML(ctx._chatConversationView({
  participant: { id: 'c1', name: 'Noor', handle: 'noor', avatar_url: 'https://res.cloudinary.com/kandid/image/upload/v1/noor.jpg' },
  last_message: { preview: 'Hey there', created_at: '2026-12-14T00:00:00Z' }
}));
check(
  'Chat Home conversation row pairs broken avatar onerror with initial-letter fallback div',
  chatRowWithAvatar.includes('loading="lazy" decoding="async"') &&
    chatRowWithAvatar.includes('var fb=this.nextElementSibling;if(fb)fb.style.display=\'flex\';') &&
    chatRowWithAvatar.includes('>N</div>')
);

console.log('\n' + pass + '/' + (pass + fail) + ' checks passed');
if (fail > 0) process.exit(1);
