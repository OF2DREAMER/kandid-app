#!/usr/bin/env node
/*
 * BeReal-style vertical scrolling Moment Viewer regression test (Phase 1).
 *
 * Verifies that #momentDetailModal:
 *   1. Renders the BeReal-style vertical snap scroll shell reusing the exact
 *      FOR YOU feed card design (no comments, no vanity counts, no duplicate
 *      Save button, no Connections badge, no fake EXIF or placeholder campus).
 *   2. Keeps full-height 100dvh layout, safe-area padding, 40px expanded tap
 *      targets, and prefers-reduced-motion handling in style.css.
 *   3. Executes real viewer JS in a VM: list deduplication, jump-to-target,
 *      stale rAF cancellation, owner vs non-owner action sheets, real-only
 *      Post Details, XSS escaping, Copy Link, Hide (including special IDs),
 *      Report, Delete confirmation sheet without browser confirm(), Escape
 *      sheet-then-modal dismissal, and media/listener cleanup on close.
 */

'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = __dirname;
const html = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');
const css = fs.readFileSync(path.join(ROOT, 'style.css'), 'utf8');
const app = fs.readFileSync(path.join(ROOT, 'app_core.js'), 'utf8');

let checks = 0;
let failures = 0;

function check(name, condition, detail) {
  checks++;
  if (condition) {
    console.log('  PASS ' + name);
  } else {
    console.log('  FAIL ' + name + (detail ? '  [' + detail + ']' : ''));
    failures++;
  }
}

function sliceBetween(startMarker, endMarker) {
  const s = app.indexOf(startMarker);
  const e = app.indexOf(endMarker, s);
  if (s === -1 || e === -1 || e <= s) {
    throw new Error('Could not slice between: ' + startMarker + ' .. ' + endMarker);
  }
  return app.slice(s, e);
}

console.log('BeReal-style Moment Viewer (Phase 1) contracts & runtime');

const modalStart = html.indexOf('id="momentDetailModal"');
const modalBlock = html.slice(html.lastIndexOf('<div', modalStart), html.indexOf('id="momentClusterModal"'));

check('#momentDetailModal dialog roles and backdrop close wired',
  modalBlock.includes('role="dialog"') &&
  modalBlock.includes('aria-modal="true"') &&
  modalBlock.includes('aria-labelledby="momentDetailTitle"') &&
  modalBlock.includes('if(event.target===this) closeMomentDetail()'));

check('#momentDetailModal uses BeReal vertical scroll shell and nested sheets',
  modalBlock.includes('moment-viewer-shell') &&
  modalBlock.includes('id="momentDetailCount"') &&
  modalBlock.includes('id="momentDetailScrollFeed"') &&
  modalBlock.includes('id="momentViewerSheetBackdrop"') &&
  modalBlock.includes('id="momentViewerMoreSheet"') &&
  modalBlock.includes('id="momentViewerDetailsSheet"') &&
  modalBlock.includes('id="momentViewerDeleteSheet"') &&
  modalBlock.includes('id="momentViewerConfirmDeleteBtn"'));

check('#momentDetailModal removes legacy wireframe IDs and fake EXIF text',
  !modalBlock.includes('momentDetailMainImg') &&
  !modalBlock.includes('momentDetailPipImg') &&
  !modalBlock.includes('momentDetailShareWhatsAppBtn') &&
  !modalBlock.includes('ISO 400') &&
  !modalBlock.includes('NORTH CITY UNIVERSITY'));

check('style.css configures 100dvh snap scroll shell, safe areas, 40px tap targets, and reduced motion',
  /#momentDetailModal \.moment-viewer-shell\s*\{[^}]*height:\s*100dvh;[^}]*padding-top:\s*env\(safe-area-inset-top,\s*0px\);/.test(css) &&
  /#momentDetailModal \.moment-viewer-scroll\s*\{[^}]*scroll-snap-type:\s*y proximity;[^}]*scrollbar-width:\s*none;[^}]*padding-bottom:\s*max\(20px,\s*env\(safe-area-inset-bottom,\s*20px\)\);/.test(css) &&
  /#momentDetailModal \.moment-viewer-tap-target::before\s*\{[^}]*inset:\s*-8px;/.test(css) &&
  /@media \(prefers-reduced-motion: reduce\)[\s\S]*#momentDetailModal \.moment-viewer-scroll\s*\{[^}]*scroll-behavior:\s*auto !important;/.test(css));

check('All openMomentDetail call sites pass surrounding moments list',
  (app.match(/openMomentDetail\(m,\s*moments\)/g) || []).length >= 5 &&
  app.includes('openMomentDetail(m, memories)'));

check('Preserves exact function signatures required by existing test slices',
  app.includes('function openMomentDetail(m) {') &&
  app.includes('async function handleDeleteCurrentMoment() {') &&
  app.includes('function closeMomentDetail() {'));

check('All viewer utility classes exist in compiled Tailwind CSS and @handle closes viewer', (() => {
  const tw = fs.readFileSync(path.join(ROOT, 'tailwind.compiled.css'), 'utf8');
  const required = [
    'bg-zinc-900\\/80', 'divide-zinc-900', 'hover\\:bg-red-600',
    'hover\\:border-zinc-600', 'hover\\:bg-red-500\\/20', 'bg-\\[\\#0b0b0d\\]',
    'max-w-\\[420px\\]', 'rounded-3xl', 'aspect-\\[4\\/5\\]'
  ];
  const allCompiled = required.every((tok) => tw.includes(tok));
  const hasDivider = /#momentDetailModal \.moment-viewer-sheet-divider\s*\{[^}]*height:\s*1px;/.test(css);
  const closesBeforeProfile = app.includes("closeMomentDetail(); openUserProfile(\\'");
  return allCompiled && hasDivider && closesBeforeProfile;
})());

// Build minimal DOM & VM environment to execute real viewer JS
function makeEl(tag, id) {
  const listeners = {};
  const el = {
    tagName: String(tag || 'DIV').toUpperCase(),
    id: id || '',
    className: '',
    textContent: '',
    _innerHTML: '',
    style: {},
    dataset: {},
    children: [],
    parentNode: null,
    paused: false,
    _scrolledIntoView: 0,
    _scrollArgs: null,
    _rectTop: 0,
    get innerHTML() { return this._innerHTML; },
    set innerHTML(val) {
      this._innerHTML = String(val);
      if (val === '') this.children = [];
    },
    appendChild(child) {
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx !== -1) this.children.splice(idx, 1);
      child.parentNode = null;
    },
    remove() {
      if (this.parentNode) this.parentNode.removeChild(this);
    },
    addEventListener(ev, fn) {
      listeners[ev] = fn;
    },
    removeEventListener(ev, fn) {
      if (!fn || listeners[ev] === fn) delete listeners[ev];
    },
    setAttribute(name, val) {
      this._attrs = this._attrs || {};
      this._attrs[name] = String(val);
    },
    hasListener(ev) {
      return typeof listeners[ev] === 'function';
    },
    trigger(ev, payload) {
      if (listeners[ev]) listeners[ev](payload);
    },
    getBoundingClientRect() {
      return { top: this._rectTop };
    },
    scrollIntoView(opts) {
      this._scrolledIntoView += 1;
      this._scrollArgs = opts;
      // Simulate scrolled viewport positioning where this card sits near the top.
      const parent = this.parentNode;
      if (parent) {
        const myIdx = parent.children.indexOf(this);
        parent.children.forEach((child, i) => {
          child._rectTop = (i - myIdx) * 500;
        });
      }
    },
    pause() {
      this.paused = true;
    },
    querySelectorAll(sel) {
      if (sel === 'article.moment-viewer-card') {
        return this.children.filter((c) => c.tagName === 'ARTICLE' && String(c.className).includes('moment-viewer-card'));
      }
      if (sel === 'video') {
        return this._videos || [];
      }
      return [];
    }
  };
  return el;
}

const els = {};
for (const id of [
  'momentDetailModal', 'momentDetailCount', 'momentDetailScrollFeed',
  'momentViewerSheetBackdrop', 'momentViewerMoreSheet', 'momentViewerMoreTitle',
  'momentViewerMoreList', 'momentViewerDetailsSheet', 'momentViewerDetailsRows',
  'momentViewerEditSheet', 'momentViewerEditCaptionInput', 'momentViewerEditCharCount',
  'momentViewerSaveEditBtn', 'momentViewerDeleteSheet',
  'youTabRecentBtn', 'youTabSavedBtn', 'youMomentsViewAllBtn', 'youMomentsGrid', 'youSavedMomentsGrid'
]) {
  els[id] = makeEl('DIV', id);
}
els.momentDetailModal.style.display = 'none';

const docListeners = {};
const rafQueue = [];
const apiCalls = [];
const toasts = [];
const copied = [];
const attached = [];
let confirmCalls = 0;
let activeAudio = { _kandidAborted: false, paused: false, pause() { this.paused = true; } };
const mockVideo = makeEl('VIDEO', 'v1');
els.momentDetailScrollFeed._videos = [mockVideo];

const ctx = vm.createContext({
  window: { location: { origin: 'https://kindid.in' } },
  navigator: {
    clipboard: {
      writeText(text) {
        copied.push(text);
        return Promise.resolve();
      }
    }
  },
  state: {
    currentUser: { id: 'u1', handle: 'mdsarebaj', avatar_url: 'https://cdn.example/u1.jpg' },
    momentCache: {},
    _savedMomentIds: {},
    _savedMomentsLoaded: true,
    _savedMomentsCache: []
  },
  _momentDetailActiveId: '',
  _momentDetailSeq: 0,
  activeAudioInstance: activeAudio,
  escapeHtml: (s) => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;'),
  jsAttr: (s) => String(s ?? '').replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/"/g, '\\"').replace(/</g, '&lt;').replace(/>/g, '&gt;'),
  formatFeedCardTime: (v) => String(v || 'just now'),
  formatTimeAgoClean: (v) => String(v || '2d ago'),
  collectiveReactionPillHtml: () => '<span class="pill-mock">🔥</span>',
  _safeYouMediaUrl: (u) => String(u || ''),
  _resolveYouMomentTime: (m) => String((m && m.timeAgo) || 'TODAY'),
  _buildYouMomentMediaHtml: (img) => '<img src="' + String(img || '') + '">',
  attachCardInteractions: (card, data) => { attached.push({ card, data }); },
  showToast: (msg) => { toasts.push(msg); },
  confirm: () => { confirmCalls += 1; return false; },
  requestAnimationFrame: (fn) => { rafQueue.push(fn); return rafQueue.length; },
  apiRequest: (url, opts) => {
    apiCalls.push({ url, opts: opts || {} });
    return Promise.resolve({ success: true });
  },
  document: {
    getElementById: (id) => els[id] || null,
    createElement: (tag) => makeEl(tag),
    addEventListener: (ev, fn) => { docListeners[ev] = fn; },
    removeEventListener: (ev, fn) => { if (docListeners[ev] === fn) delete docListeners[ev]; }
  }
});

const openAndHelpersSlice = sliceBetween('function openMomentDetail(m) {', '// Resolve a Moment by id');
const deleteSlice = sliceBetween('async function handleDeleteCurrentMoment() {', 'window.handleDeleteCurrentMoment = handleDeleteCurrentMoment;');
const closeSlice = sliceBetween('function closeMomentDetail() {', 'window.closeMomentDetail = closeMomentDetail;');
vm.runInContext(openAndHelpersSlice + '\n' + deleteSlice + '\n' + closeSlice, ctx);

const m1 = {
  id: 'm1',
  user_id: 'u1',
  author_handle: 'mdsarebaj',
  main_img: 'https://cdn.example/m1.jpg',
  pip_img: 'https://cdn.example/m1-pip.jpg',
  caption: 'Evening <script>alert(1)</script>',
  location_city: 'Supaul',
  created_at: '2026-12-29T10:00:00Z',
  audio_url: 'https://cdn.example/m1.mp3',
  audio_duration: '3.0s'
};
const m2 = {
  id: 'm2"weird',
  user_id: 'u2',
  author_handle: 'ji1953637',
  main_img: 'https://cdn.example/m2.jpg',
  pip_img: 'https://cdn.example/m2-pip.jpg',
  caption: 'Window view',
  location_city: 'Bathinda',
  exif_iso: 'ISO 800',
  exif_aperture: 'f/1.8',
  exif_shutter: '1/120s'
};
const m3 = {
  id: 'm3',
  user_id: 'u1',
  author_handle: 'mdsarebaj',
  main_img: 'https://cdn.example/m3.jpg'
};

// 1. Open list with duplicate ID targeting the 2nd moment
ctx.openMomentDetail(m2, [m1, m2, m3, { ...m2 }]);
const cardsAfterOpen = els.momentDetailScrollFeed.children.filter((c) => c.tagName === 'ARTICLE');
check('openMomentDetail deduplicates list and renders exact FOR YOU card markup',
  cardsAfterOpen.length === 3 &&
  els.momentDetailScrollFeed.children.length === 4 &&
  els.momentDetailScrollFeed.children[3].textContent === 'END OF MOMENTS' &&
  cardsAfterOpen[0].className.includes('bg-[#0b0b0d]') &&
  cardsAfterOpen[0].className.includes('rounded-3xl') &&
  cardsAfterOpen[0].innerHTML.includes('aspect-[4/5]') &&
  cardsAfterOpen[0].innerHTML.includes('w-20 h-28 rounded-xl overflow-hidden border-2 border-white/20') &&
  !cardsAfterOpen[0].innerHTML.includes('⇄') &&
  !cardsAfterOpen[0].innerHTML.toLowerCase().includes('comment') &&
  !cardsAfterOpen[0].innerHTML.toLowerCase().includes('connection') &&
  !cardsAfterOpen[0].innerHTML.toLowerCase().includes('save') &&
  cardsAfterOpen[0].innerHTML.includes('mood-react-btn react-trigger-btn') &&
  cardsAfterOpen[0].innerHTML.includes('openMomentViewerMenu('));

check('openMomentDetail escapes caption HTML (XSS guard) and attaches interactions',
  !cardsAfterOpen[0].innerHTML.includes('<script>') &&
  cardsAfterOpen[0].innerHTML.includes('&lt;script&gt;alert(1)&lt;/script&gt;') &&
  attached.length === 3 &&
  ctx.state.momentCache.m1 === m1 &&
  ctx.state.momentCache['m2"weird'] === m2);

check('openMomentDetail keeps audio bar below photo stage', (() => {
  const h = cardsAfterOpen[0].innerHTML;
  return h.indexOf('moment-viewport-stage') < h.indexOf('Ambient Sound') &&
    h.indexOf('Ambient Sound') < h.indexOf('openMomentViewerMenu');
})());

// Run rAF scroll jump
const initialRaf = rafQueue.shift();
initialRaf();
check('openMomentDetail jumps straight to clicked moment and updates count to 2/3',
  cardsAfterOpen[1]._scrolledIntoView === 1 &&
  cardsAfterOpen[1]._scrollArgs.block === 'start' &&
  els.momentDetailCount.textContent === '2/3' &&
  els.momentDetailModal.style.display === 'flex' &&
  els.momentDetailScrollFeed.hasListener('scroll') &&
  typeof docListeners.keydown === 'function');

// 2. Owner vs non-owner menu sheet
ctx.openMomentViewerMenu('m1');
check('Owner menu shows Edit Moment, Save Moment, Share, Copy Link, Post Details, Delete Moment (no Report/Hide)',
  els.momentViewerMoreTitle.textContent === 'Manage Moment' &&
  els.momentViewerMoreList.innerHTML.includes('Edit Moment') &&
  els.momentViewerMoreList.innerHTML.includes('Save Moment') &&
  els.momentViewerMoreList.innerHTML.includes('Share') &&
  els.momentViewerMoreList.innerHTML.includes('Copy Link') &&
  els.momentViewerMoreList.innerHTML.includes('Post Details') &&
  els.momentViewerMoreList.innerHTML.includes('Delete Moment') &&
  !els.momentViewerMoreList.innerHTML.includes('Report Content') &&
  !els.momentViewerMoreList.innerHTML.includes('Hide this Moment') &&
  els.momentViewerMoreSheet.style.display === 'block');

// First Escape closes nested sheet, leaves modal open
docListeners.keydown({ key: 'Escape', preventDefault() {} });
check('First Escape closes nested action sheet while keeping viewer modal open',
  els.momentViewerMoreSheet.style.display === 'none' &&
  els.momentDetailModal.style.display === 'flex' &&
  typeof docListeners.keydown === 'function');

ctx.openMomentViewerMenu('m2"weird');
check('Non-owner menu shows Save Moment, Hide & Report Content and omits Edit/Delete',
  els.momentViewerMoreTitle.textContent === 'Post Options' &&
  els.momentViewerMoreList.innerHTML.includes('Save Moment') &&
  els.momentViewerMoreList.innerHTML.includes('Hide this Moment') &&
  els.momentViewerMoreList.innerHTML.includes('Report Content') &&
  !els.momentViewerMoreList.innerHTML.includes('Edit Moment') &&
  !els.momentViewerMoreList.innerHTML.includes('Delete Moment'));

// 3. Post Details real metadata only
ctx.openMomentViewerDetails('m1');
check('Post Details omits fake EXIF when absent and shows real stored fields',
  els.momentViewerDetailsRows.innerHTML.includes('Dual-cam live capture') &&
  els.momentViewerDetailsRows.innerHTML.includes('Supaul') &&
  els.momentViewerDetailsRows.innerHTML.includes('3.0s ambient sound') &&
  !els.momentViewerDetailsRows.innerHTML.includes('ISO 400') &&
  !els.momentViewerDetailsRows.innerHTML.includes('Camera'));

ctx.openMomentViewerDetails('m2"weird');
check('Post Details renders explicit EXIF metadata when genuinely present',
  els.momentViewerDetailsRows.innerHTML.includes('Camera') &&
  els.momentViewerDetailsRows.innerHTML.includes('ISO 800 · f/1.8 · 1/120s'));

// 4. Non-owner cannot open delete confirm sheet
ctx.openMomentViewerDeleteConfirm('m2"weird');
check('Non-owner is blocked from opening delete confirmation sheet',
  els.momentViewerDeleteSheet.style.display !== 'block');

// 5. Copy Link & Report & Hide (including ID with quote char)
(async () => {
  ctx.copyMomentViewerLink('m2"weird');
  await Promise.resolve();
  check('copyMomentViewerLink copies encoded moment URL',
    copied[0] === 'https://kindid.in/?moment=' + encodeURIComponent('m2"weird'));

  await ctx.reportMomentFromViewer('m1');
  check('reportMomentFromViewer refuses reporting own moment', apiCalls.length === 0);

  await ctx.reportMomentFromViewer('m2"weird');
  const repBody = JSON.parse(apiCalls[0].opts.body);
  check('reportMomentFromViewer posts real payload to /api/report for other user',
    apiCalls[0].url === '/api/report' &&
    apiCalls[0].opts.method === 'POST' &&
    repBody.reportedUserId === 'u2' &&
    repBody.details.includes('m2"weird'));

  ctx.hideMomentFromViewer('m2"weird');
  const afterHide = els.momentDetailScrollFeed.children.filter((c) => c.tagName === 'ARTICLE');
  check('hideMomentFromViewer safely removes card even when ID contains special characters',
    afterHide.length === 2 &&
    afterHide.every((c) => c.dataset.postId !== 'm2"weird'));

  // 6. Owner delete confirmation sheet deletes without browser confirm()
  ctx.openMomentViewerDeleteConfirm('m1');
  const sheetOpened = els.momentViewerDeleteSheet.style.display === 'block';
  ctx.confirmMomentViewerDelete();
  await new Promise((r) => setImmediate(r));
  const afterDel = els.momentDetailScrollFeed.children.filter((c) => c.tagName === 'ARTICLE');
  check('confirmMomentViewerDelete bypasses browser confirm(), calls /api/moments/delete, keeps remaining card',
    sheetOpened &&
    confirmCalls === 0 &&
    apiCalls[1].url === '/api/moments/delete' &&
    JSON.parse(apiCalls[1].opts.body).postId === 'm1' &&
    afterDel.length === 1 &&
    afterDel[0].dataset.postId === 'm3' &&
    els.momentDetailModal.style.display === 'flex');

  // Deleting final remaining moment closes viewer and stops audio/video
  ctx.openMomentViewerDeleteConfirm('m3');
  ctx.confirmMomentViewerDelete();
  await new Promise((r) => setImmediate(r));
  check('Deleting final moment closes viewer, stops audio/video, clears feed and listeners',
    els.momentDetailModal.style.display === 'none' &&
    els.momentDetailScrollFeed.innerHTML === '' &&
    !els.momentDetailScrollFeed.hasListener('scroll') &&
    !docListeners.keydown &&
    activeAudio._kandidAborted === true &&
    activeAudio.paused === true &&
    mockVideo.paused === true &&
    mockVideo.style.display === 'none' &&
    ctx.state.activeDetailMoment === null);

  // 7. Single-moment open + stale rAF guard + second Escape closes modal
  ctx.openMomentDetail(m1);
  const singleCards = els.momentDetailScrollFeed.children.filter((c) => c.tagName === 'ARTICLE');
  check('Single-moment open hides count and omits END OF MOMENTS footer',
    singleCards.length === 1 &&
    els.momentDetailScrollFeed.children.length === 1 &&
    els.momentDetailCount.textContent === '');
  const staleRaf = rafQueue.shift();
  docListeners.keydown({ key: 'Escape', preventDefault() {} });
  const scrolledBeforeStale = singleCards[0]._scrolledIntoView;
  staleRaf();
  check('Escape closes modal and stale requestAnimationFrame does not scroll closed viewer',
    els.momentDetailModal.style.display === 'none' &&
    !docListeners.keydown &&
    singleCards[0]._scrolledIntoView === scrolledBeforeStale);

  // 8. Phase 2: Edit caption + Save/Unsave + Profile Saved tab (no vanity counts, no duplicate card Save button)
  const editSliceOk = html.includes('id="momentViewerEditSheet"') &&
    html.includes('id="momentViewerEditCaptionInput"') &&
    html.includes('id="youTabSavedBtn"') &&
    html.includes('id="youSavedMomentsGrid"');
  check('index.html includes Edit Moment sheet and Profile Saved tab markup', editSliceOk);

  ctx.openMomentDetail(m1);
  ctx.openMomentViewerEdit('m2"weird');
  check('Non-owner is blocked from opening Edit Moment sheet',
    els.momentViewerEditSheet.style.display !== 'block');

  ctx.openMomentViewerEdit('m1');
  els.momentViewerEditCaptionInput.value = 'Updated line\nwith newline';
  ctx.updateMomentViewerEditCount();
  const countText = els.momentViewerEditCharCount.textContent;
  ctx.apiRequest = (url, opts) => {
    apiCalls.push({ url, opts: opts || {} });
    if (url === '/api/moments/edit') {
      const b = JSON.parse(opts.body);
      return Promise.resolve({ success: true, moment: { id: b.postId, caption: b.caption, edited_at: '2026-12-31T07:30:00+00:00' } });
    }
    if (url === '/api/moments/save') {
      const b = JSON.parse(opts.body);
      return Promise.resolve({ success: true, postId: b.postId, saved: b.saved });
    }
    if (url === '/api/me/saved-moments') {
      return Promise.resolve({
        success: true,
        saved_ids: ctx.state._savedMomentIds && ctx.state._savedMomentIds.m1 ? ['m1'] : [],
        moments: ctx.state._savedMomentIds && ctx.state._savedMomentIds.m1 ? [{ ...m1, is_saved: true }] : []
      });
    }
    return Promise.resolve({ success: true });
  };
  await ctx.confirmMomentViewerEdit();
  const editCall = apiCalls.find((c) => c.url === '/api/moments/edit');
  check('Owner Edit Moment normalizes newlines, updates caption/edited_at, and closes sheet',
    els.momentViewerEditSheet.style.display === 'none' &&
    countText === '25/280' &&
    Boolean(editCall) &&
    JSON.parse(editCall.opts.body).caption === 'Updated line with newline' &&
    m1.caption === 'Updated line with newline' &&
    m1.edited_at === '2026-12-31T07:30:00+00:00');

  ctx.openMomentViewerDetails('m1');
  check('Post Details shows real Edited row after caption edit',
    els.momentViewerDetailsRows.innerHTML.includes('Edited'));

  // Toggle Save ON then verify menu reflects Saved, then toggle OFF
  await ctx.toggleSaveMomentFromViewer('m1');
  ctx.openMomentViewerMenu('m1');
  const savedMenuShown = els.momentViewerMoreList.innerHTML.includes('Saved') && Boolean(ctx.state._savedMomentIds.m1);
  await ctx.toggleSaveMomentFromViewer('m1');
  ctx.openMomentViewerMenu('m1');
  const unsavedMenuShown = els.momentViewerMoreList.innerHTML.includes('Save Moment') && !ctx.state._savedMomentIds.m1;
  check('Save Moment toggles ON (Saved) and OFF (Save Moment) inside three-dot sheet',
    savedMenuShown && unsavedMenuShown);

  ctx.switchYouMomentsTab('saved');
  await new Promise((r) => setImmediate(r));
  check('Profile SAVED tab toggles grids, hides VIEW ALL, and renders clean empty state',
    els.youMomentsGrid.style.display === 'none' &&
    els.youSavedMomentsGrid.style.display === 'flex' &&
    els.youMomentsViewAllBtn.style.display === 'none' &&
    els.youSavedMomentsGrid.innerHTML.includes('NO SAVED MOMENTS YET'));

  // M2: Saved grid does NOT silently truncate at 20 and renders LOAD MORE when has_more=true
  const twentyFive = Array.from({ length: 25 }, (_, i) => ({
    id: 'sv_' + i,
    user_id: 'u2',
    author_handle: 'peer' + i,
    main_img: 'https://cdn.example/' + i + '.jpg',
    is_saved: true
  }));
  const pageTwo = [{ id: 'sv_25', user_id: 'u2', author_handle: 'peer25', main_img: 'https://cdn.example/25.jpg', is_saved: true }];
  ctx.apiRequest = (url) => {
    if (url.includes('cursor=cur_p2')) {
      return Promise.resolve({ success: true, saved_ids: ['sv_25'], moments: pageTwo, has_more: false, next_cursor: '' });
    }
    return Promise.resolve({
      success: true,
      saved_ids: twentyFive.map((x) => x.id),
      moments: twentyFive,
      has_more: true,
      next_cursor: 'cur_p2'
    });
  };
  await ctx.loadSavedMoments({ silent: true });
  const cardsPage1 = els.youSavedMomentsGrid.children.filter((c) => c.tagName === 'ARTICLE');
  const loadMoreBtn = els.youSavedMomentsGrid.children.find((c) => c.tagName === 'BUTTON' && c.textContent === 'LOAD MORE');
  loadMoreBtn.onclick();
  await new Promise((r) => setImmediate(r));
  const cardsPage2 = els.youSavedMomentsGrid.children.filter((c) => c.tagName === 'ARTICLE');
  check('Saved grid renders all 25 items without slice(0,20) cap and appends next page via LOAD MORE',
    cardsPage1.length === 25 &&
    Boolean(loadMoreBtn) &&
    cardsPage2.length === 26 &&
    !els.youSavedMomentsGrid.children.some((c) => c.tagName === 'BUTTON'));

  // L4: Failed follow-up refresh after unsave must NOT resurrect the unsaved moment in _savedMomentsCache
  ctx.state._savedMomentIds = { sv_0: true, sv_1: true };
  ctx.state._savedMomentsCache = [twentyFive[0], twentyFive[1]];
  ctx.apiRequest = (url) => {
    if (url === '/api/moments/save') {
      return Promise.resolve({ success: true, postId: 'sv_0', saved: false });
    }
    return Promise.reject(new Error('offline'));
  };
  await ctx.toggleSaveMomentFromViewer('sv_0');
  check('Unsave updates _savedMomentsCache and DOM immediately even when follow-up refresh fails',
    ctx.state._savedMomentIds.sv_0 === false &&
    ctx.state._savedMomentsCache.length === 1 &&
    ctx.state._savedMomentsCache[0].id === 'sv_1' &&
    els.youSavedMomentsGrid.children.filter((c) => c.tagName === 'ARTICLE').length === 1);

  // M2 edge case: empty page with has_more=true still renders LOAD MORE (no pagination trap)
  ctx.apiRequest = () => Promise.resolve({ success: true, saved_ids: [], moments: [], has_more: true, next_cursor: 'cur_after_scan' });
  await ctx.loadSavedMoments({ silent: true });
  check('Empty saved page with has_more=true still renders LOAD MORE button',
    els.youSavedMomentsGrid.children.some((c) => c.tagName === 'BUTTON' && c.textContent === 'LOAD MORE') &&
    !els.youSavedMomentsGrid.innerHTML.includes('NO SAVED MOMENTS YET'));

  // L4 tombstone: unsave writes explicit false so stale object copy with is_saved:true renders as Save Moment
  const staleCopy = { id: 'sv_tomb', user_id: 'u2', author_handle: 'peer', main_img: 'https://cdn.example/t.jpg', is_saved: true };
  ctx.state._savedMomentIds = { sv_tomb: false };
  ctx.openMomentDetail(staleCopy);
  ctx.openMomentViewerMenu('sv_tomb');
  check('Explicit false tombstone prevents stale m.is_saved=true fallback in three-dot sheet',
    els.momentViewerMoreList.innerHTML.includes('Save Moment') &&
    !els.momentViewerMoreList.innerHTML.includes('Remove from your private Saved tab'));

  ctx.closeMomentDetail();

  console.log('\n' + (checks - failures) + '/' + checks + ' checks passed');
  if (failures > 0) {
    process.exit(1);
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
