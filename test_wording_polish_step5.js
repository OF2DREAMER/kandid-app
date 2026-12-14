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

console.log('=== STEP 5 LIVE PULSE, HEADER & SWITCHER TESTS ===\n');

const campusHeader = sliceBetween(html, 'id="headerCampusPage"', '</header>');
check(
  'Community Hub top header defaults to Local Community instead of North City Community',
  campusHeader.includes('id="headerCampusTitle"') &&
    campusHeader.includes('>Local Community</h2>') &&
    !campusHeader.includes('North City Community')
);

const communityIdentity = sliceBetween(html, 'id="campusContentStream"', 'id="communityPulseCard"');
check(
  'Community tab default identity uses Local Community and Around you instead of North City University / New Delhi',
  communityIdentity.includes('id="communityActiveName">Local Community</span>') &&
    communityIdentity.includes('id="communityActiveLocation">Around you</span>') &&
    !communityIdentity.includes('New Delhi, India')
);

const livePulseScreen = sliceBetween(html, 'id="screen-live-pulse"', 'id="livePulseMomentsContainer"');
check(
  'Live Pulse screen uses Local Community / Shared community space and 10px tags',
  livePulseScreen.includes('id="livePulseCommunityName"') &&
    livePulseScreen.includes('>Local Community</h2>') &&
    livePulseScreen.includes('>Shared community space</p>') &&
    !livePulseScreen.includes('North City University') &&
    !livePulseScreen.includes('Supaul, Bihar') &&
    !livePulseScreen.includes('text-[8px]') &&
    !livePulseScreen.includes('text-[9px]') &&
    livePulseScreen.includes('text-[10px]')
);

const pulseModal = sliceBetween(html, 'id="livePulseModal"', 'id="reviewCommunityPickerModal"');
check(
  'Live Pulse modal uses Local Community default',
  pulseModal.includes('id="pulseModalCampusName">Local Community</h3>') &&
    !pulseModal.includes('North City University')
);

const pickerModal = sliceBetween(html, 'id="reviewCommunityPickerModal"', 'id="switcherModal"');
check(
  'Review community picker upgrades CAPTURE CONTEXT eyebrow from 8px to 10px',
  !pickerModal.includes('text-[8px]') &&
    pickerModal.includes('text-[10px]')
);

const switcherModal = sliceBetween(html, 'id="switcherModal"', 'id="momentModal"');
check(
  'Switcher modal replaces hardcoded demo list and raw bullet glyph with neutral Loading skeleton',
  !switcherModal.includes('Downtown Photography') &&
    !switcherModal.includes('Campus Tech Hub') &&
    !switcherModal.includes('◉ Open Full Community Page') &&
    switcherModal.includes('Loading your communities...') &&
    switcherModal.includes('Open Full Community Page →')
);

// Runtime VM check for openCommunitySwitcher badges at 10px
const domMap = {
  switcherModal: { style: {} },
  switcherCommunityList: { innerHTML: '' },
};
const ctx = {
  window: {},
  document: { getElementById: (id) => domMap[id] || null },
  state: { activeCommunityId: 'c1', activeCommunity: 'Local Walkers', currentUser: { campus: 'Local Walkers' } },
  apiRequest: async (url) => url.includes('/my')
    ? { success: true, communities: [{ id: 'c1', name: 'Local Walkers', type: 'Place', city: 'Patna', icon: '📍' }] }
    : { success: true, communities: [] },
  escapeHtml: (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])),
  jsAttr: (s) => String(s || '').replace(/\\/g, '\\\\').replace(/'/g, "\\'"),
};
ctx.window = ctx;
vm.runInNewContext(sliceBetween(jsSrc, 'async function openCommunitySwitcher() {', 'window.openCommunitySwitcher = openCommunitySwitcher;') + 'window.openCommunitySwitcher = openCommunitySwitcher;', ctx);

(async () => {
  await ctx.openCommunitySwitcher();
  check(
    'openCommunitySwitcher renders community items with 10px badge and city label',
    domMap.switcherCommunityList.innerHTML.includes('text-[10px]') &&
      !domMap.switcherCommunityList.innerHTML.includes('text-[9px]') &&
      domMap.switcherCommunityList.innerHTML.includes('Patna')
  );
  console.log('\n=========================================');
  console.log('Checks: ' + (pass + fail) + ' | Passed: ' + pass + ' | Failed: ' + fail);
  process.exit(fail > 0 ? 1 : 0);
})();
