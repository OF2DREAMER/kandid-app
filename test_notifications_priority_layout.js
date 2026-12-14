#!/usr/bin/env node
/*
 * Notifications real-first layout, filter state, and resilience regression tests.
 */

'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = __dirname;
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

console.log('Notifications real-first priority & filter behavior');

const notifStart = html.indexOf('id="screen-notifications"');
const notifEnd = html.indexOf('id="screen-mission"', notifStart);
const notifHtml = html.slice(notifStart, notifEnd);

// 1. Section ordering: Requests -> Activity -> People You Know -> Crossed Paths
const idxReq = notifHtml.indexOf('id="notificationsRequestsSection"');
const idxAct = notifHtml.indexOf('id="notificationsActivitySection"');
const idxPeople = notifHtml.indexOf('id="secPeople"');
const idxPaths = notifHtml.indexOf('data-section="paths"');
check('real Activity section precedes secondary discovery placeholders',
  idxReq >= 0 && idxAct > idxReq && idxPeople > idxAct && idxPaths > idxPeople);

// 2. Filter chip ordering puts All, Requests, Activity first
const pAll = notifHtml.indexOf('data-filter="all"');
const pReq = notifHtml.indexOf('data-filter="requests"');
const pAct = notifHtml.indexOf('data-filter="activity"');
const pPpl = notifHtml.indexOf('data-filter="people"');
const pPaths = notifHtml.indexOf('data-filter="paths"');
check('filter chips prioritize All, Requests, and Activity ahead of discovery previews',
  pAll >= 0 && pReq > pAll && pAct > pReq && pPpl > pAct && pPaths > pPpl);

// 3. Header accessibility & clean copy (no leftover Mockup/Dummy HTML comments)
check('back button exposes w-8 h-8 hit target and aria-label="Back to feed"',
  notifHtml.includes('aria-label="Back to feed"') && notifHtml.includes('w-8 h-8'));
check('coming-soon contacts card avoids misleading "Allow Contacts Access" copy',
  !notifHtml.includes('Allow Contacts Access') && notifHtml.includes('requestContactsSync()'));
check('no mockup/dummy HTML comments left inside #screen-notifications',
  !/Mockup for now|Dummy items/i.test(notifHtml));

// 4. Behavioral VM check for filterNotificationsView & loadNotifications error/timestamp polish
function makeEl(id, sectionType) {
  const attrs = {};
  if (sectionType) attrs['data-section'] = sectionType;
  return {
    id,
    className: '',
    innerHTML: '',
    textContent: '',
    style: {},
    children: [],
    getAttribute: (k) => attrs[k] || null,
    addEventListener: () => {},
    appendChild: function (c) { this.children.push(c); return c; }
  };
}

const secReq = makeEl('notificationsRequestsSection', 'requests');
const secAct = makeEl('notificationsActivitySection', 'activity');
const secPeople = makeEl('secPeople', 'people');
const secPaths = makeEl('secPaths', 'paths');
const reqContainer = makeEl('notificationsRequestsContainer');
const reqEmpty = makeEl('notificationsRequestsEmpty');
const listContainer = makeEl('notificationsListContainer');
const filterBtns = [makeEl('fbAll'), makeEl('fbReq'), makeEl('fbAct')];
const sections = [secReq, secAct, secPeople, secPaths];

const ctx = vm.createContext({
  window: {},
  state: {},
  sessionStorage: { getItem: () => null, setItem: () => {} },
  document: {
    getElementById: (id) => ({
      notificationsRequestsContainer: reqContainer,
      notificationsRequestsEmpty: reqEmpty,
      notificationsListContainer: listContainer,
      notificationsRequestsSection: secReq,
      notificationsActivitySection: secAct,
    }[id] || null),
    querySelectorAll: (sel) => {
      if (sel === '.filter-btn') return filterBtns;
      if (sel === '.notif-section') return sections;
      return [];
    },
    createElement: (tag) => makeEl(tag),
  },
  loadConnectionRequests: async () => {},
  buildAvatarMarkup: () => '<span>A</span>',
  escapeHtml: (s) => String(s),
  apiRequest: async () => null,
  setTimeout,
  clearTimeout,
});

const filterSlice = app.slice(
  app.indexOf('window.filterNotificationsView = function'),
  app.indexOf('window.requestContactsSync =')
);
const loadSlice = app.slice(
  app.indexOf('async function loadNotifications() {'),
  app.indexOf('window.loadNotifications = loadNotifications;')
);
vm.runInContext(filterSlice + '\n' + loadSlice, ctx);

ctx.window.filterNotificationsView('all', filterBtns[0]);
check('filter "all" keeps #notificationsRequestsSection hidden when 0 requests exist',
  secReq.style.display === 'none' && secAct.style.display === 'block');

ctx.window.filterNotificationsView('requests', filterBtns[1]);
check('filter "requests" shows section with #notificationsRequestsEmpty when 0 requests exist',
  secReq.style.display === 'block' && reqEmpty.style.display === 'block' && secAct.style.display === 'none');

reqContainer.children.push(makeEl('req1'));
ctx.window.filterNotificationsView('all', filterBtns[0]);
check('filter "all" reveals #notificationsRequestsSection and hides empty placeholder when requests exist',
  secReq.style.display === 'block' && reqEmpty.style.display === 'none');

(async () => {
  ctx.apiRequest = async () => null;
  await ctx.loadNotifications();
  check('loadNotifications renders Retry error card when API fails instead of blank list',
    listContainer.innerHTML.includes('Could not load alerts') && listContainer.innerHTML.includes('loadNotifications()'));

  ctx.apiRequest = async () => ({
    success: true,
    notifications: [{ type: 'reaction', title: 'Sarebaj reacted to your moment', time_ago: '5m ago', is_read: 0 }],
    unreadCount: 1,
  });
  await ctx.loadNotifications();
  check('loadNotifications renders readable 10px TODAY header and 10px line-clamp-2 item row',
    listContainer.children.length === 2 &&
    listContainer.children[0].innerHTML.includes('text-[10px]') &&
    listContainer.children[1].innerHTML.includes('line-clamp-2') &&
    listContainer.children[1].innerHTML.includes('text-[10px] text-zinc-400'));

  console.log('\n' + (checks - failures) + '/' + checks + ' checks passed');
  if (failures > 0) process.exit(1);
})();
