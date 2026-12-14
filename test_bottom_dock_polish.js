#!/usr/bin/env node
/*
 * Bottom dock Option A (Crisp Balanced) polish regression test.
 *
 * Verifies equal 5-column slot symmetry (flex-1 min-w-0), 10px readable dock
 * labels with zinc-400 inactive contrast, preserved shutter/badge/button IDs,
 * and consistent class preservation across switchScreenView() transitions.
 */

'use strict';

const fs = require('fs');
const path = require('path');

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

console.log('Bottom dock Option A polish');

const dockStart = html.indexOf('<nav class="unified-dock');
const dockEnd = html.indexOf('</nav>', dockStart);
const dockHtml = dockStart >= 0 && dockEnd > dockStart ? html.slice(dockStart, dockEnd + 6) : '';

check('#unifiedDock block exists', dockHtml.length > 200);
check('#unifiedDock preserves unified-dock class and flex layout without justify-between',
  /id="unifiedDock"/.test(dockHtml) &&
  dockHtml.includes('px-2 py-2.5 flex items-center') &&
  !dockHtml.includes('justify-between'));
check('#unifiedDock keeps horizontal safe-area insets',
  dockHtml.includes('env(safe-area-inset-left') &&
  dockHtml.includes('env(safe-area-inset-right') &&
  dockHtml.includes('env(safe-area-inset-bottom'));

for (const id of ['dockFeedBtn', 'dockSearchBtn', 'mainShutterTrigger', 'dockChatBtn', 'dockYouBtn']) {
  check('preserves #' + id, dockHtml.includes('id="' + id + '"'));
}
check('preserves chatUnreadBadge and youUnreadBadge',
  dockHtml.includes('id="chatUnreadBadge"') && dockHtml.includes('id="youUnreadBadge"'));

const dockItemButtons = dockHtml.match(/<button class="dock-item [^"]+"/g) || [];
check('all 4 navigation dock buttons use equal flex-1 min-w-0 slots',
  dockItemButtons.length === 4 &&
  dockItemButtons.every((b) => b.includes('flex-1 min-w-0') && b.includes('justify-center')));
check('center shutter button is wrapped inside equal flex-1 min-w-0 slot',
  /<div class="flex-1 min-w-0 flex items-center justify-center">\s*<button[^>]*id="mainShutterTrigger"/.test(dockHtml));

check('inactive dock tabs use crisp text-zinc-400 instead of dim text-zinc-500 in HTML',
  !dockHtml.includes('text-zinc-500') &&
  (dockHtml.match(/text-zinc-400 hover:text-white/g) || []).length === 3);

const labels = dockHtml.match(/<span class="dock-label [^"]+">[^<]+<\/span>/g) || [];
check('all 4 dock labels use 10px crisp sizing and mt-1 spacing',
  labels.length === 4 &&
  labels.every((l) => l.includes('text-[10px] mt-1') && !l.includes('text-[8px]')));

check('style.css defines .dock-label sizing and active bold state',
  /#unifiedDock \.dock-label\s*\{[^}]*font-size:\s*10px;[^}]*line-height:\s*1\.2;[^}]*letter-spacing:\s*0\.08em;/.test(css) &&
  /#unifiedDock \.dock-item\.active \.dock-label\s*\{[^}]*font-weight:\s*700;/.test(css));

// Extract and verify switchScreenView dock-item state assignment in app_core.js
const swStart = app.indexOf("document.querySelectorAll('.dock-item').forEach");
const swEnd = app.indexOf('var subTabs =', swStart);
const swBlock = swStart >= 0 && swEnd > swStart ? app.slice(swStart, swEnd) : '';

check('switchScreenView active dock-item keeps flex-1 min-w-0 justify-center relative active',
  swBlock.includes("btn.className = 'dock-item flex-1 min-w-0 text-amber-500 flex flex-col items-center justify-center cursor-pointer relative active';"));
check('switchScreenView inactive dock-item keeps flex-1 min-w-0 text-zinc-400 justify-center relative',
  swBlock.includes("btn.className = 'dock-item flex-1 min-w-0 text-zinc-400 hover:text-white flex flex-col items-center justify-center transition-colors cursor-pointer relative';") &&
  !swBlock.includes('text-zinc-500'));

console.log('\n' + (checks - failures) + '/' + checks + ' checks passed');
if (failures > 0) {
  process.exit(1);
}
