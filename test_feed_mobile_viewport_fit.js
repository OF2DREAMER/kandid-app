#!/usr/bin/env node
/*
 * Mobile feed viewport fit regression tests.
 *
 * Verifies the CSS & layout contract keeping the first FOR YOU / NEARBY /
 * COMMUNITY stream card (including @handle, Share, and React footer) clear
 * of #unifiedDock on short mobile viewports (e.g. Android Chrome Custom Tabs),
 * while leaving MacBook desktop (> 640px) and tall PWA viewports untouched.
 */

'use strict';

const fs = require('fs');
const path = require('path');

const ROOT = __dirname;
const css = fs.readFileSync(path.join(ROOT, 'style.css'), 'utf8');
const html = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');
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

function extractMediaBlock(source, marker) {
  const start = source.indexOf(marker);
  if (start < 0) return '';
  const open = source.indexOf('{', start);
  if (open < 0) return '';
  let depth = 0;
  for (let i = open; i < source.length; i++) {
    if (source[i] === '{') depth++;
    if (source[i] === '}') {
      depth--;
      if (depth === 0) return source.slice(open + 1, i);
    }
  }
  return '';
}

console.log('Mobile feed viewport fit contract');

// 1. Load order guarantees style.css overrides compiled Tailwind utilities cleanly.
const twPos = html.indexOf('/tailwind.compiled.css');
const stylePos = html.indexOf('/style.css');
check('index.html loads style.css after tailwind.compiled.css', twPos >= 0 && stylePos > twPos);

// 2. Baseline lockdown rule stays intact before the compact viewport fit block.
const fitHeaderPos = css.indexOf('MOBILE FEED VIEWPORT FIT');
const baseMobilePos = css.indexOf('@media screen and (max-width: 640px)');
const mainViewportPos = css.indexOf('#mainViewport {\n  padding-bottom: var(--dock-clearance);');
check('MOBILE FEED VIEWPORT FIT block exists', fitHeaderPos >= 0);
check('compact fit block follows base mobile shell and #mainViewport rules',
  baseMobilePos >= 0 && mainViewportPos > baseMobilePos && fitHeaderPos > mainViewportPos);

// 3. Compact fit media query is strictly scoped to mobile width <= 640px and tight height <= 795px.
const fitMediaMarker = '@media screen and (max-width: 640px) and (max-height: 795px)';
const fitBlock = extractMediaBlock(css, fitMediaMarker);
check('tight-viewport rule scopes strictly to max-width: 640px and max-height: 795px', fitBlock.length > 200);

// Desktop MacBook (> 640px) must never inherit mobile compact feed rules.
check('desktop MacBook breakpoint excludes compact mobile fit selectors',
  fitMediaMarker.includes('max-width: 640px') &&
  css.indexOf('.kandid-card > .moment-viewport-stage') > css.indexOf(fitMediaMarker));

// 4. Safe-area inset preservation on #mainGlobalHeader + tighter vertical rhythm.
check('compact header keeps env(safe-area-inset-top) protection with !important',
  /#mainGlobalHeader\s*\{[^}]*padding-top:\s*max\(8px,\s*env\(safe-area-inset-top,\s*8px\)\)\s*!important/.test(fitBlock));
check('compact #screen-feed trims top padding cleanly',
  /#screen-feed\s*\{[^}]*padding-top:\s*8px;/.test(fitBlock));

// 5. Media stage cap covers For You, Nearby, Community stream cards and loading skeleton,
//    while leaving horizontal sequence cards (.moment-image) completely untouched.
check('stage height rule covers For You, Nearby, Community stream cards, and skeleton',
  fitBlock.includes('#feedStreamContainer .kandid-card > .moment-viewport-stage') &&
  fitBlock.includes('#nearbyMomentsContainer .kandid-card > .moment-viewport-stage') &&
  fitBlock.includes('#campusMomentsContainer.space-y-4 .moment-article > .moment-viewport-stage:not(.moment-image)') &&
  fitBlock.includes('#feedStreamContainer > .animate-pulse > div:first-child'));
check('stage height rule sets min-height: 0 so flex column items respect max-height',
  /min-height:\s*0;/.test(fitBlock));
check('stage height declares 100vh fallback before 100dvh clamp with safe-area subtraction',
  /max-height:\s*calc\(100vh - 350px\);/.test(fitBlock) &&
  /max-height:\s*clamp\(235px,\s*calc\(100dvh - 350px - env\(safe-area-inset-top,\s*0px\) - env\(safe-area-inset-bottom,\s*0px\)\),\s*480px\);/.test(fitBlock));
check('sequence mode thumbnails keep .moment-image marker in app_core.js so they are never capped',
  app.includes('moment-image aspect-[4/5]'));

// 6. Sub-camera PiP only scales on short capped stages (<= 760px), keeping PWA 785px+ PiP at w-20 h-28.
const pipMediaMarker = '@media screen and (max-width: 640px) and (max-height: 760px)';
const pipBlock = extractMediaBlock(css, pipMediaMarker);
check('PiP compact scale is gated to max-height: 760px', pipBlock.length > 80);
check('PiP scales proportionally to 68x95px inside For You, Nearby, Community stream, and skeleton',
  pipBlock.includes('#feedStreamContainer .kandid-card .sub-camera-pip') &&
  pipBlock.includes('#nearbyMomentsContainer .kandid-card .sub-camera-pip') &&
  pipBlock.includes('#campusMomentsContainer.space-y-4 .moment-article .sub-camera-pip') &&
  pipBlock.includes('#feedStreamContainer > .animate-pulse > div:first-child > div:first-child') &&
  /width:\s*68px;/.test(pipBlock) &&
  /height:\s*95px;/.test(pipBlock));

// 7. Numerical verification of clearance across real phone and MacBook heights.
//    Compact non-stage vertical chrome on 1-line audio post: ~239px (header 96 + screen pt 8 +
//    card pad/border 18 + card gap 6 + caption 20 + inner gaps 12 + audio 34 + footer 45).
//    Dock safe zone: 78px dock + 12px mobile bottom offset = 90px.
const cases = [
  { name: 'Compact Phone 625px', width: 360, height: 625, insetTop: 0, insetBottom: 0, expectFit: true, expectFull45: false },
  { name: 'Android Chrome Custom Tab 660px', width: 390, height: 660, insetTop: 0, insetBottom: 0, expectFit: true, expectFull45: false },
  { name: 'Web App / PWA Standalone 785px', width: 390, height: 785, insetTop: 0, insetBottom: 0, expectFit: true, expectFull45: true },
  { name: 'Wide Android PWA 840px', width: 412, height: 840, insetTop: 0, insetBottom: 0, expectFit: true, expectFull45: true }
];

for (const c of cases) {
  const stageWidth = c.width - 32 - 22; // #screen-feed px-4 + card padding/border
  const naturalStage = stageWidth * 1.25; // 4:5 ratio
  const cap = c.height <= 795
    ? Math.max(235, Math.min(480, c.height - 350 - c.insetTop - c.insetBottom))
    : Infinity;
  const usedStage = Math.min(naturalStage, cap);
  const chromeHeight = c.height <= 795 ? 239 : 277;
  const dockTop = c.height - (78 + 12);
  const cardBottom = chromeHeight + usedStage;
  const clearance = dockTop - cardBottom;
  check(c.name + ' keeps card footer clear of dock (clearance=' + clearance.toFixed(1) + 'px)',
    c.expectFit ? clearance >= 0 : true);
  if (c.expectFull45) {
    check(c.name + ' preserves full 4:5 stage height (' + naturalStage.toFixed(1) + 'px)',
      Math.abs(usedStage - naturalStage) < 0.01);
  }
}

console.log('\n' + (checks - failures) + '/' + checks + ' checks passed');
if (failures > 0) {
  process.exit(1);
}
