#!/usr/bin/env node
'use strict';

const fs = require('fs');
const path = require('path');

const ROOT = __dirname;
const html = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');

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

console.log('=== STEP 4 MEMORIES, DAILY MISSION, MODALS & SKELETON TESTS ===\n');

const memoriesHeader = sliceBetween(html, 'id="memoriesHeaderInfo"', 'id="liveNotificationBanner"');
const headerBanners = sliceBetween(html, 'id="memoriesHeaderInfo"', '<header id="settingsHeader"');
check(
  'Memories header & moment-window banners remove BeReal tagline and tiny 8px/9px pills',
  memoriesHeader.includes('YOUR PRIVATE ARCHIVE OF REAL MOMENTS.') &&
    !memoriesHeader.includes('KEPT AS THEY HAPPENED') &&
    />\s*PRIVATE\s*</.test(memoriesHeader) &&
    !headerBanners.includes('text-[8px]') &&
    !headerBanners.includes('text-[9px]') &&
    headerBanners.includes('MOMENT WINDOW')
);

const memoriesScreen = sliceBetween(html, 'id="screen-memories"', 'id="screen-notifications"');
check(
  'Memories screen upgrades stats labels from 8px to 10px and removes "kept as they happened"',
  !memoriesScreen.includes('text-[8px]') &&
    !memoriesScreen.includes('text-[9px]') &&
    !memoriesScreen.includes('kept as they happened') &&
    memoriesScreen.includes('every moment you chose to keep.')
);

const missionScreen = sliceBetween(html, 'id="screen-mission"', 'id="screen-progress"');
check(
  'Daily Mission replaces contradictory "No retakes." copy and upgrades labels to 10px',
  !missionScreen.includes('No retakes.') &&
    missionScreen.includes('No staging. No performance. Just your moment.') &&
    !missionScreen.includes('text-[9px]')
);

const chatShared = sliceBetween(html, 'id="screen-chat-shared"', 'id="screen-chat-empty"');
check(
  'Chat shared moment preview replaces NORTH BLOCK QUAD and "Between lectures."',
  !chatShared.includes('NORTH BLOCK QUAD') &&
    !chatShared.includes('Between lectures.') &&
    chatShared.includes('>AROUND YOU<') &&
    chatShared.includes('"Evening walk back."')
);

const successModal = sliceBetween(html, 'id="momentSuccessModal"', 'id="screen-campus-page"');
check(
  'Moment success modal removes NORTH BLOCK QUAD, "Kept as it happened", and 9px pills',
  !successModal.includes('NORTH BLOCK QUAD') &&
    !successModal.includes('Kept as it happened') &&
    !successModal.includes('text-[9px]') &&
    successModal.includes('AROUND YOU · JUST NOW') &&
    successModal.includes('Saved in your private Memories archive.')
);

const communitySkeleton = sliceBetween(html, 'id="screen-campus-page"', 'id="campusPageCreatorControls"');
check(
  'Community Hub HTML skeleton defaults to neutral Local Community instead of North City University',
  !communitySkeleton.includes('North City University') &&
    !communitySkeleton.includes('Supaul, Bihar') &&
    !communitySkeleton.includes('Academic & student community life') &&
    communitySkeleton.includes('id="campusPageName" class="campus-hub-title">Local Community</h2>')
);

console.log('\n=========================================');
console.log('Checks: ' + (pass + fail) + ' | Passed: ' + pass + ' | Failed: ' + fail);
process.exit(fail > 0 ? 1 : 0);
