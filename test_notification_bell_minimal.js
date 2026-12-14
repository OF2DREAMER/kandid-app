#!/usr/bin/env node
'use strict';

const fs = require('fs');
const path = require('path');

const html = fs.readFileSync(path.join(__dirname, 'index.html'), 'utf8');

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

console.log('=== MINIMAL NOTIFICATION BELL HEADER TESTS ===\n');

const cssBlock = html.slice(html.indexOf('.singularity-btn {'), html.indexOf('.mood-react-btn {'));

check(
  '.singularity-btn drops outer 42px circular border and background in favor of clean 36px transparent icon button',
  cssBlock.includes('width: 36px;') &&
    cssBlock.includes('height: 36px;') &&
    cssBlock.includes('background: transparent;') &&
    cssBlock.includes('border: none;') &&
    !cssBlock.includes('width: 42px') &&
    !cssBlock.includes('border: 1.5px solid rgba(245, 158, 11') &&
    !cssBlock.includes('border: 1.5px solid rgba(255, 255, 255')
);

check(
  '.singularity-icon scales to 20px and keeps clean unread ::after dots for active/passive states',
  cssBlock.includes('.singularity-btn .singularity-icon') &&
    cssBlock.includes('width: 20px;') &&
    cssBlock.includes('.singularity-btn.has-notifications::after') &&
    cssBlock.includes('.singularity-btn.passive-notifications::after')
);

const feedHeader = html.slice(html.indexOf('id="mainGlobalHeader"'), html.indexOf('id="subTabsBar"'));
check(
  'Feed #notifBtn renders accessible 20x20 bell icon with aria-label',
  feedHeader.includes('id="notifBtn"') &&
    feedHeader.includes('type="button"') &&
    feedHeader.includes('aria-label="Notifications"') &&
    feedHeader.includes('width="20" height="20"') &&
    feedHeader.includes('M4.9 15.9')
);

const chatHeader = html.slice(html.indexOf('id="screen-chat-home"'), html.indexOf('<!-- CHAT Editorial Heading'));
check(
  'Chat #chatNotifBtn matches 20x20 bell icon and aria-label',
  chatHeader.includes('id="chatNotifBtn"') &&
    chatHeader.includes('type="button"') &&
    chatHeader.includes('aria-label="Notifications"') &&
    chatHeader.includes('width="20" height="20"') &&
    chatHeader.includes('M4.9 15.9')
);

console.log('\n' + pass + '/' + (pass + fail) + ' checks passed');
if (fail > 0) process.exit(1);
