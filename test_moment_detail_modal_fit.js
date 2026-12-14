#!/usr/bin/env node
/*
 * Moment Detail Modal responsive viewport fit and authenticity regression test.
 *
 * Verifies that #momentDetailModal:
 *   1. Caps its 4:5 media stage safely on tight mobile viewports (<= 795px),
 *      centers cleanly via margin:auto inside a scrollable backdrop so top close
 *      and bottom WhatsApp/Delete actions never clip offscreen.
 *   2. Scales .moment-detail-pip proportionally on compact heights (<= 720px).
 *   3. Avoids fake EXIF or hardcoded NORTH CITY UNIVERSITY fallbacks when absent,
 *      keeps 10px/11px readable action/meta labels, supports Escape and backdrop
 *      dismissal, and resets image opacity cleanly across opens/swaps.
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

console.log('Moment detail modal responsive fit & authenticity');

const modalStart = html.indexOf('id="momentDetailModal"');
const modalBlock = html.slice(html.lastIndexOf('<div', modalStart), html.indexOf('id="momentClusterModal"'));

check('#momentDetailModal dialog roles and backdrop close wired',
  modalBlock.includes('role="dialog"') &&
  modalBlock.includes('aria-modal="true"') &&
  modalBlock.includes('if(event.target===this) closeMomentDetail()'));

check('#momentDetailModal has moment-detail-card, stage, and pip classes',
  modalBlock.includes('moment-detail-card w-full max-w-[360px]') &&
  modalBlock.includes('moment-detail-stage aspect-[4/5]') &&
  modalBlock.includes('moment-detail-pip'));

check('#momentDetailModal images include decoding="async" and onerror fallback',
  modalBlock.includes('id="momentDetailMainImg"') &&
  modalBlock.includes('id="momentDetailPipImg"') &&
  (modalBlock.match(/decoding="async" onerror="this\.style\.opacity='0';"/g) || []).length === 2);

check('#momentDetailModal replaces hardcoded ISO 400 fallback with RAW DUAL CAPTURE',
  modalBlock.includes('RAW DUAL CAPTURE') && !modalBlock.includes('ISO 400'));

check('#momentDetailModal uses 10px/11px labels instead of 8px/9px micro text',
  !modalBlock.includes('text-[8px]') &&
  !modalBlock.includes('text-[9px]') &&
  modalBlock.includes('id="momentDetailPlayAudioBtn"') &&
  modalBlock.includes('text-[10px]') &&
  modalBlock.includes('text-[11px]'));

check('style.css scrolls #momentDetailModal safely with safe-area padding',
  /#momentDetailModal\s*\{[^}]*padding:\s*max\(12px,\s*env\(safe-area-inset-top,\s*12px\)\)[^}]*overflow-y:\s*auto;/.test(css));

check('style.css centers .moment-detail-card safely with margin: auto and overflow-y: auto',
  /#momentDetailModal \.moment-detail-card\s*\{[^}]*margin:\s*auto;[^}]*max-height:\s*100%;[^}]*overflow-y:\s*auto;/.test(css));

check('style.css caps .moment-detail-stage cleanly on <= 795px viewports with 100dvh clamp',
  /@media screen and \(max-height: 795px\)[\s\S]*#momentDetailModal \.moment-detail-stage\s*\{[^}]*max-height:\s*calc\(100vh - 280px\);[^}]*max-height:\s*clamp\(210px,\s*calc\(100dvh - 280px - env\(safe-area-inset-top,\s*0px\) - env\(safe-area-inset-bottom,\s*0px\)\),\s*405px\);/.test(css));

check('style.css scales .moment-detail-pip on compact <= 720px screens',
  /@media screen and \(max-height: 720px\)[\s\S]*#momentDetailModal \.moment-detail-pip\s*\{[^}]*width:\s*64px;[^}]*height:\s*90px;/.test(css));

// Behavioral VM test of openMomentDetail / swapMomentDetailPip / closeMomentDetail
const els = {};
function makeEl(id) {
  return { id, style: {}, src: '', textContent: '' };
}
for (const id of [
  'momentDetailModal', 'momentDetailMainImg', 'momentDetailPipImg',
  'momentDetailCampus', 'momentDetailCaption', 'momentDetailTime',
  'momentDetailExif', 'momentDetailAuthorHandle', 'momentDetailAudioBar',
  'momentDetailDeleteBtn'
]) {
  els[id] = makeEl(id);
}
const listeners = {};
const ctx = vm.createContext({
  window: {},
  state: { currentUser: { id: 'u1', handle: 'sarebaj' } },
  _momentDetailActiveId: '',
  _momentDetailSeq: 0,
  showToast: () => {},
  document: {
    getElementById: (id) => els[id] || null,
    addEventListener: (ev, fn) => { listeners[ev] = fn; },
    removeEventListener: (ev, fn) => { if (listeners[ev] === fn) delete listeners[ev]; }
  }
});

const openSlice = app.slice(
  app.indexOf('function openMomentDetail(m) {'),
  app.indexOf('// Resolve a Moment by id')
);
const closeSlice = app.slice(
  app.indexOf('function closeMomentDetail() {'),
  app.indexOf('async function openMemoryArchive()')
);
vm.runInContext(openSlice + '\n' + closeSlice, ctx);

// Previous failed image opacity is reset cleanly; absent EXIF/campus never fabricates fake values
els.momentDetailMainImg.style.opacity = '0';
els.momentDetailPipImg.style.opacity = '0';
ctx.openMomentDetail({
  id: 'm1',
  user_id: 'u1',
  author_handle: 'mdsarebaj',
  main_img: 'main.jpg',
  pip_img: 'pip.jpg',
  caption: 'Evening',
  location_city: 'Supaul'
});
check('openMomentDetail resets previous opacity=0 on main & pip images',
  els.momentDetailMainImg.style.opacity === '' && els.momentDetailPipImg.style.opacity === '');
check('openMomentDetail prefers real location_city over NORTH CITY UNIVERSITY fallback',
  els.momentDetailCampus.textContent === 'SUPAUL');
check('openMomentDetail shows RAW DUAL CAPTURE when EXIF metadata is absent',
  els.momentDetailExif.textContent === 'RAW DUAL CAPTURE');
check('openMomentDetail preserves explicit EXIF metadata when provided', (() => {
  ctx.openMomentDetail({ id: 'm2', exif_iso: 'ISO 800', exif_aperture: 'f/1.8', exif_shutter: '1/120s' });
  return els.momentDetailExif.textContent === 'ISO 800 · f/1.8 · 1/120s';
})());

check('Escape key closes open moment detail modal and cleans up listener', (() => {
  const registered = typeof listeners.keydown === 'function';
  if (!registered) return false;
  listeners.keydown({ key: 'Escape', preventDefault: () => {} });
  return els.momentDetailModal.style.display === 'none' && !listeners.keydown;
})());

console.log('\n' + (checks - failures) + '/' + checks + ' checks passed');
if (failures > 0) {
  process.exit(1);
}
