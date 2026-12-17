// test_community_hub_ui_regression.js
// Focused regression tests for the member-side Community Hub UI refinement
// (#headerCampusPage, #screen-campus-page, style.css, and app_core.js).

'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const ROOT = __dirname;
const html = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');
const css = fs.readFileSync(path.join(ROOT, 'style.css'), 'utf8');
const tw = fs.readFileSync(path.join(ROOT, 'tailwind.compiled.css'), 'utf8');
const appSrc = fs.readFileSync(path.join(ROOT, 'app_core.js'), 'utf8');

let pass = 0;
let fail = 0;

function check(desc, cond, detail) {
  if (cond) {
    pass++;
    console.log('  PASS: ' + desc);
  } else {
    fail++;
    console.error('  FAIL: ' + desc + (detail ? ' [' + detail + ']' : ''));
  }
}

console.log('=== COMMUNITY HUB UI REFINEMENT REGRESSION TESTS ===\n');

// ---------------------------------------------------------------------------
// 1. Structural HTML & Scoped CSS Invariants
// ---------------------------------------------------------------------------
const campusSectionStart = html.indexOf('id="screen-campus-page"');
const campusSectionEnd = html.indexOf('</section>', campusSectionStart);
const campusHtml = html.slice(campusSectionStart, campusSectionEnd);

const headerCampusStart = html.indexOf('id="headerCampusPage"');
const headerCampusEnd = html.indexOf('</header>', headerCampusStart);
const headerHtml = html.slice(headerCampusStart, headerCampusEnd);

check('Top header preserves Back, Community Hub title truncation, and Options trigger',
  headerHtml.includes('onclick="handleCampusPageBack()"') &&
  headerHtml.includes('id="headerCampusTitle"') &&
  headerHtml.includes('truncate') &&
  headerHtml.includes('onclick="openCampusOptions()"')
);

check('Community header uses minimal surface, description line-clamp-2, and no oversized banner gradient',
  campusHtml.includes('class="campus-hub-header') &&
  !campusHtml.includes('from-zinc-900/90 to-zinc-950') &&
  campusHtml.includes('id="campusPageName"') &&
  campusHtml.includes('id="campusPageDescription"') &&
  campusHtml.includes('line-clamp-2')
);

check('Owner controls and Safety Desk handlers remain preserved untouched',
  campusHtml.includes('id="campusPageCreatorControls"') &&
  campusHtml.includes('onclick="openCreatorOperationsModal(state.activeCommunityId)"') &&
  campusHtml.includes('onclick="openCommunityModerationModal(state.activeCommunityId)"')
);

check('Your Connection strip removes generic default filler headline',
  campusHtml.includes('class="campus-connection-strip') &&
  !campusHtml.includes('>A quiet space with shared context.<') &&
  !campusHtml.includes('A quiet space with shared context.')
);

// Tab bar order and labels
const tabIdxMoments = campusHtml.indexOf('>MOMENTS</button>');
const tabIdxPulse = campusHtml.indexOf('>LIVE PULSE</button>');
const tabIdxMemories = campusHtml.indexOf('>COLLECTIVE MEMORY</button>');
check('Three-tab navigation preserves exact order: MOMENTS, LIVE PULSE, COLLECTIVE MEMORY',
  tabIdxMoments > 0 && tabIdxMoments < tabIdxPulse && tabIdxPulse < tabIdxMemories
);

check('Scoped CSS keeps tab labels single-line and adds responsive narrow-screen rule',
  /#screen-campus-page \.community-tab-btn\s*\{[^}]*white-space:\s*nowrap/.test(css) &&
  css.includes('@media screen and (max-width: 374px)') &&
  /#screen-campus-page\s*\{[^}]*padding-bottom:\s*calc\(var\(--dock-offset,\s*0px\)\s*\+\s*var\(--dock-height,\s*78px\)\s*\+\s*28px\)/.test(css) &&
  css.includes('#headerCampusPage') &&
  css.includes('env(safe-area-inset-top') &&
  css.indexOf('@media screen and (max-width: 640px)') > css.indexOf('MOBILE WEB SHELL LOCKDOWN')
);

check('Community Privacy section stays clean at bottom without heavy box border',
  campusHtml.includes('id="campusPagePrivacyNotice"') &&
  !/id="campusPagePrivacyNotice"[^>]*border-white/.test(campusHtml)
);

// Check custom classes exist either in style.css or tailwind.compiled.css
check('New header/section utility classes are compiled or defined in style.css',
  css.includes('.campus-hub-eyebrow') &&
  css.includes('.campus-section-label') &&
  css.includes('.campus-moments-toolbar') &&
  tw.includes('.line-clamp-2') &&
  !campusHtml.includes('bg-white/[0.0') &&
  !campusHtml.includes('tracking-[.14em]')
);

// ---------------------------------------------------------------------------
// 2. Runtime VM Behavior Tests (openCampusPage, selectCampusTab, toggleJoinCommunity)
// ---------------------------------------------------------------------------
function makeEl(id) {
  const classes = new Set();
  const el = {
    id: id || '',
    textContent: '',
    innerHTML: '',
    value: '',
    className: '',
    disabled: false,
    onclick: null,
    dataset: {},
    style: {},
    children: [],
    attrs: {},
    classList: {
      add() { Array.from(arguments).forEach(c => classes.add(c)); },
      remove() { Array.from(arguments).forEach(c => classes.delete(c)); },
      toggle(c, force) {
        const next = force === undefined ? !classes.has(c) : Boolean(force);
        if (next) classes.add(c); else classes.delete(c);
        return next;
      },
      contains(c) { return classes.has(c); }
    },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    removeAttribute(k) { delete this.attrs[k]; },
    appendChild(c) { this.children.push(c); return c; }
  };
  return el;
}

function runHubHarness(apiHandler) {
  const byId = new Map();
  [
    'screen-campus-page', 'headerCampusPage', 'campusHubTabLine', 'unifiedDock', 'appContainer',
    'campusOptionsMenuModal', 'campusOptionsModalHeading', 'campusOptionsModalMeta',
    'campusOptionsAboutBox', 'campusOptionsMembershipBtn', 'campusOptionsMembershipLabel',
    'headerCampusTitle', 'campusPageName', 'campusPageTypeTag', 'campusPageLocation',
    'campusPageDescription', 'campusPageJoinBtn', 'campusPageActiveAreasCount',
    'campusPagePulseDot', 'campusPagePulseTag', 'campusPagePulseHeading',
    'campusPagePulseTiles', 'campusPageAreasList', 'campusPageMomentsContainer',
    'campusPageMemoriesGrid', 'campusPagePeopleList', 'campusTabBar',
    'campusPageRestrictedView', 'campusPageCreatorControls', 'campusPageOwnerOpsBtn',
    'campusPageModDeskBtn', 'campusPagePublishMemoryBtn', 'campusPageHostBtn',
    'campusShareMomentBtn', 'campusMomentsToolbarAction', 'campusNonMemberNotice',
    'campusPageConnectionCard', 'campusPageConnectionStatus', 'campusPageAttendedCount',
    'campusPageContributedCount', 'campusPageReturnContextHeadline',
    'campusTabBtnMoments', 'campusTabBtnPulse', 'campusTabBtnMemories',
    'campusPanelMoments', 'campusPanelPulse', 'campusPanelMemories'
  ].forEach(id => byId.set(id, makeEl(id)));

  const renderedCommunityPosts = [];
  const captureCalls = [];
  const win = {
    location: { origin: 'http://localhost' },
    addEventListener() {},
    document: {
      getElementById(id) { return byId.get(id) || null; },
      createElement() { return makeEl(); },
      querySelector() { return null; },
      querySelectorAll() { return []; },
      addEventListener() {}
    },
    navigator: { userAgent: 'node' },
    localStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
    sessionStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
    setTimeout: () => 1,
    clearTimeout() {},
    setInterval: () => 1,
    clearInterval() {},
    console
  };
  win.window = win;
  win.document.defaultView = win;

  const ctx = vm.createContext(win);
  vm.runInContext(appSrc, ctx);

  ctx.state.currentUser = { id: 'u_member', handle: 'member1', role: 'student', joined_communities: [] };
  ctx.state.token = 'tok_member';
  if (typeof ctx._syncFeedSessionOwner === 'function') {
    ctx._syncFeedSessionOwner('u_member', true);
  }
  ctx.switchScreenView = (screenName) => { ctx.state.activeScreen = screenName; };
  ctx.playTactileFeedback = () => {};
  ctx.showToast = () => {};
  ctx.applyUserToYouScreen = () => {};
  ctx.renderYouCommunitiesList = () => {};
  ctx.openCameraStudio = (src, cid) => captureCalls.push({ src, cid });
  ctx.renderCommunityCards = (moments, container) => {
    renderedCommunityPosts.push({ count: moments.length, containerId: container.id });
    container.innerHTML = moments.map(m => '<article data-post-id="' + m.id + '">' + (m.caption || '') + '</article>').join('');
  };
  ctx.apiRequest = apiHandler;

  return { ctx, byId, renderedCommunityPosts, captureCalls };
}

(async () => {
  // Scenario A: Member opens community with empty moments -> single Share a moment CTA, restrained Leave pill, generic filler suppressed
  const hEmpty = runHubHarness(async (url) => {
    if (url.startsWith('/api/community/detail')) {
      return {
        success: true,
        campus: {
          id: 'comm_1',
          name: 'Very Long Architecture & Design Collective Name That Could Overflow Small Screens',
          tag: 'DESIGN COMMUNITY',
          location: 'Indiranagar, Bengaluru',
          creator_handle: 'founder',
          description: 'A long description exploring calm spaces, everyday studio critiques, and candid moments shared by builders.',
          visibility: 'public',
          is_joined: true,
          user_role: 'member'
        },
        moments: [],
        pulse: { pulse_state: 'QUIET RIGHT NOW', active_areas_count: 0, recent_pulse: [] },
        areas: [],
        collective_memories: [],
        people: []
      };
    }
    if (url.startsWith('/api/community/context')) {
      return { success: true, community_id: 'comm_1', membership_status: 'member', is_member: true, participation: { moments_contributed: 3 } };
    }
    if (url.startsWith('/api/community/return-context')) {
      return { success: true, community_id: 'comm_1', calm_headline: 'A quiet space with shared context.' };
    }
    return { success: true };
  });

  await hEmpty.ctx.openCampusPage('comm_1');
  await new Promise(r => setTimeout(r, 10));

  const joinBtnEmpty = hEmpty.byId.get('campusPageJoinBtn');
  check('Member Leave Community uses restrained secondary styling and keeps verbatim text',
    joinBtnEmpty.className === 'campus-join-btn is-secondary' && joinBtnEmpty.textContent === '[ LEAVE COMMUNITY ]'
  );
  check('Owner controls stay hidden for normal members',
    hEmpty.byId.get('campusPageCreatorControls').style.display === 'none'
  );
  check('Your Connection shows real membership role and real moments count',
    hEmpty.byId.get('campusPageConnectionStatus').textContent === 'Member' &&
    hEmpty.byId.get('campusPageContributedCount').textContent === '3 moments'
  );
  check('Generic fallback headline stays hidden in Your Connection strip',
    hEmpty.byId.get('campusPageReturnContextHeadline').style.display === 'none'
  );
  check('Empty Moments state shows single Share a moment CTA without duplicate Share First Moment',
    hEmpty.byId.get('campusMomentsToolbarAction').style.display === 'none' &&
    hEmpty.byId.get('campusPageMomentsContainer').innerHTML.includes('Your community starts here.') &&
    hEmpty.byId.get('campusPageMomentsContainer').innerHTML.includes('Share a real moment with your community.') &&
    hEmpty.byId.get('campusPageMomentsContainer').innerHTML.includes('>Share a moment</button>') &&
    !hEmpty.byId.get('campusPageMomentsContainer').innerHTML.includes('SHARE FIRST MOMENT')
  );

  // Tab switching works across all three tabs
  hEmpty.ctx.selectCampusTab('pulse');
  check('LIVE PULSE tab switch activates pulse panel, aria-selected, and slides underline bar',
    hEmpty.byId.get('campusPanelPulse').style.display === 'block' &&
    hEmpty.byId.get('campusPanelMoments').style.display === 'none' &&
    hEmpty.byId.get('campusTabBtnPulse').getAttribute('aria-selected') === 'true' &&
    hEmpty.byId.get('campusTabBtnMoments').getAttribute('aria-selected') === 'false' &&
    hEmpty.byId.get('campusHubTabLine').style.transform === 'translateX(100%)'
  );
  hEmpty.ctx.selectCampusTab('memories');
  check('COLLECTIVE MEMORY tab switch activates memories panel and empty state',
    hEmpty.byId.get('campusPanelMemories').style.display === 'block' &&
    hEmpty.byId.get('campusPanelPulse').style.display === 'none' &&
    hEmpty.byId.get('campusTabBtnMemories').getAttribute('aria-selected') === 'true' &&
    hEmpty.byId.get('campusHubTabLine').style.transform === 'translateX(200%)'
  );
  hEmpty.ctx.selectCampusTab('moments');
  check('Switching back to MOMENTS restores moments panel cleanly',
    hEmpty.byId.get('campusPanelMoments').style.display === 'block' &&
    hEmpty.byId.get('campusPanelMemories').style.display === 'none'
  );

  // Scenario B: Populated Moments state + Non-member -> Join updates empty state cleanly
  const hPop = runHubHarness(async (url) => {
    if (url.startsWith('/api/community/detail')) {
      return {
        success: true,
        campus: { id: 'comm_2', name: 'Builders', visibility: 'public', is_joined: true, user_role: 'member' },
        moments: [
          { id: 'm_1', user_id: 'u_other', caption: 'Morning espresso before standup', created_at: '2026-12-05T04:00:00Z' },
          { id: 'm_2', user_id: 'u_other2', caption: 'Evening terrace session', created_at: '2026-12-05T03:00:00Z' }
        ],
        pulse: {
          pulse_state: 'LIVE NOW',
          active_areas_count: 2,
          recent_pulse: [{ area: 'Studio Courtyard', main_img: 'a.jpg', timeAgo: '5m ago' }]
        },
        areas: [{ name: 'Studio Courtyard', momentsCount: 4 }],
        collective_memories: [{ id: 'cm_1', title: 'Launch Night', cover_img: 'c.jpg', moments_count: 6 }],
        people: [{ id: 'u_p1', handle: 'peer1', avatar_letter: 'P' }]
      };
    }
    if (url.startsWith('/api/community/join')) {
      return { success: true, is_joined: true };
    }
    return { success: false };
  });

  await hPop.ctx.openCampusPage('comm_2');
  check('Populated Moments renders dual-camera community cards and toolbar Share CTA while keeping grid tab bar',
    hPop.byId.get('campusTabBar').style.display === 'grid' &&
    hPop.renderedCommunityPosts.length === 1 &&
    hPop.renderedCommunityPosts[0].count === 2 &&
    hPop.byId.get('campusMomentsToolbarAction').style.display === 'block' &&
    hPop.byId.get('campusShareMomentBtn').style.display === 'flex'
  );
  hPop.ctx.openCampusOptions();
  check('Options menu exposes contextual Leave/About controls for members with hidden footer',
    hPop.byId.get('campusOptionsModalHeading').textContent === 'Builders' &&
    hPop.byId.get('campusOptionsMembershipLabel').textContent === '[ LEAVE COMMUNITY ]'
  );
  check('Live Pulse, Tagged Areas, People, and Collective Memories populate cleanly',
    hPop.byId.get('campusPagePulseTiles').children.length === 2 &&
    hPop.byId.get('campusPageAreasList').children.length === 1 &&
    hPop.byId.get('campusPagePeopleList').innerHTML.includes('@peer1') &&
    hPop.byId.get('campusPageMemoriesGrid').innerHTML.includes('Launch Night')
  );

  // Non-member opening empty public space -> single calm join prompt, joins -> updates status to Member & swaps empty state, leaves -> Exploring
  let joinResp = { success: true, is_joined: true };
  let isMemberState = false;
  const hJoinEmpty = runHubHarness(async (url) => {
    if (url.startsWith('/api/community/detail')) {
      return {
        success: true,
        campus: { id: 'comm_3', name: 'Open Space', visibility: 'public', is_joined: isMemberState, user_role: isMemberState ? 'member' : null },
        moments: []
      };
    }
    if (url.startsWith('/api/community/context')) {
      return { success: true, community_id: 'comm_3', membership_status: isMemberState ? 'member' : 'exploring', is_member: isMemberState, participation: { moments_contributed: 0 } };
    }
    if (url.startsWith('/api/community/return-context')) {
      return { success: true, community_id: 'comm_3', calm_headline: 'A quiet space with shared context.' };
    }
    if (url === '/api/community/join') {
      isMemberState = Boolean(joinResp.is_joined);
      return joinResp;
    }
    return { success: false };
  });
  await hJoinEmpty.ctx.openCampusPage('comm_3');
  await new Promise(r => setTimeout(r, 10));
  check('Empty public space for non-member hides redundant notice above empty state and shows primary Join CTA',
    hJoinEmpty.byId.get('campusNonMemberNotice').style.display === 'none' &&
    hJoinEmpty.byId.get('campusPageJoinBtn').className === 'campus-join-btn is-primary' &&
    hJoinEmpty.byId.get('campusPageConnectionStatus').textContent === 'Exploring' &&
    hJoinEmpty.byId.get('campusPageMomentsContainer').innerHTML.includes('Join this community to share moments and experiences.')
  );
  joinResp = { success: true, is_joined: true };
  await hJoinEmpty.ctx.toggleJoinCommunity();
  check('Joining empty space swaps to Share CTA and updates connection status to Member',
    hJoinEmpty.byId.get('campusPageJoinBtn').className === 'campus-join-btn is-secondary' &&
    hJoinEmpty.byId.get('campusPageConnectionStatus').textContent === 'Member' &&
    hJoinEmpty.byId.get('campusMomentsToolbarAction').style.display === 'none' &&
    hJoinEmpty.byId.get('campusPageMomentsContainer').innerHTML.includes('>Share a moment</button>')
  );
  joinResp = { success: true, is_joined: false };
  await hJoinEmpty.ctx.toggleJoinCommunity();
  check('Leaving community reverts button to Join, connection status to Exploring, and empty state CTA cleanly',
    hJoinEmpty.byId.get('campusPageJoinBtn').className === 'campus-join-btn is-primary' &&
    hJoinEmpty.byId.get('campusPageConnectionStatus').textContent === 'Exploring' &&
    hJoinEmpty.byId.get('campusPageMomentsContainer').innerHTML.includes('Join this community to share moments and experiences.')
  );

  // Share CTA invokes existing capture flow
  hJoinEmpty.ctx.openCommunityMomentCapture('comm_3', 'Open Space');
  check('Share moment invokes openCommunityMomentCapture -> openCameraStudio with community context',
    hJoinEmpty.captureCalls.length === 1 && hJoinEmpty.captureCalls[0].cid === 'comm_3'
  );

  // Scenario C: Switching communities resets return-context headline, owner controls, toolbar, and handles errors / logged-out / async races
  const hSwitch = runHubHarness(async (url) => {
    if (url.startsWith('/api/community/detail')) {
      if (url.includes('comm_owner_a')) {
        return {
          success: true,
          campus: { id: 'comm_owner_a', name: 'Owner Space A', visibility: 'public', is_joined: true, user_role: 'owner' },
          moments: [{ id: 'm_a1', user_id: 'u_member', caption: 'Owner moment', created_at: '2026-12-05T03:00:00Z' }]
        };
      }
      if (url.includes('comm_no_headline_b')) {
        return {
          success: true,
          campus: { id: 'comm_no_headline_b', name: 'Quiet Space B', visibility: 'public', is_joined: false, user_role: 'moderator' },
          moments: []
        };
      }
      return { success: false, error: 'Failed to load' };
    }
    if (url.startsWith('/api/community/context')) {
      if (url.includes('comm_owner_a')) {
        return { success: true, community_id: 'comm_owner_a', membership_status: 'owner', is_member: true, participation: { moments_contributed: 5 } };
      }
      return { success: true, community_id: 'comm_no_headline_b', membership_status: 'member', is_member: true, participation: { moments_contributed: 0 } };
    }
    if (url.startsWith('/api/community/return-context')) {
      if (url.includes('comm_owner_a')) {
        return { success: true, community_id: 'comm_owner_a', calm_headline: '3 new moments since yesterday.' };
      }
      return { success: false };
    }
    return { success: false };
  });

  await hSwitch.ctx.openCampusPage('comm_owner_a');
  await new Promise(r => setTimeout(r, 15));
  check('Community A renders owner controls, toolbar share CTA, Creator/Owner role, and custom return headline',
    hSwitch.byId.get('campusPageCreatorControls').style.display === 'flex' &&
    hSwitch.renderedCommunityPosts.some(r => r.count === 1) &&
    hSwitch.byId.get('campusMomentsToolbarAction').style.display === 'block' &&
    hSwitch.byId.get('campusPageConnectionStatus').textContent === 'Creator / Owner' &&
    hSwitch.byId.get('campusPageReturnContextHeadline').style.display === 'block' &&
    hSwitch.byId.get('campusPageReturnContextHeadline').textContent === '3 new moments since yesterday.'
  );

  await hSwitch.ctx.openCampusPage('comm_no_headline_b');
  await new Promise(r => setTimeout(r, 15));
  check('Switching to Community B resets stale headline when API fails and shares moderator eligibility cleanly',
    hSwitch.byId.get('campusPageReturnContextHeadline').textContent === '' &&
    hSwitch.byId.get('campusPageReturnContextHeadline').style.display === 'none' &&
    hSwitch.byId.get('campusMomentsToolbarAction').style.display === 'none' &&
    hSwitch.byId.get('campusPageMomentsContainer').innerHTML.includes('>Share a moment</button>')
  );

  // Switching to failing community or logged-out state clears stale connection/owner/toolbar UI
  await hSwitch.ctx.openCampusPage('comm_owner_a');
  await new Promise(r => setTimeout(r, 15));
  await hSwitch.ctx.openCampusPage('comm_err_c');
  await new Promise(r => setTimeout(r, 15));
  check('Detail error resets stale connection card, headline, creator controls, and toolbar UI',
    hSwitch.byId.get('campusPageCreatorControls').style.display === 'none' &&
    hSwitch.byId.get('campusPageConnectionCard').style.display === 'none' &&
    hSwitch.byId.get('campusPageReturnContextHeadline').style.display === 'none' &&
    hSwitch.byId.get('campusMomentsToolbarAction').style.display === 'none' &&
    hSwitch.byId.get('campusPageMomentsContainer').innerHTML.includes('Unable to load community content')
  );

  // Async race guard: slower Community A cannot overwrite newer Community B
  let resolveSlowA;
  const hRace = runHubHarness((url) => {
    if (url.includes('comm_slow_a') && url.startsWith('/api/community/detail')) {
      return new Promise((r) => { resolveSlowA = r; });
    }
    if (url.includes('comm_fast_b') && url.startsWith('/api/community/detail')) {
      return Promise.resolve({
        success: true,
        campus: { id: 'comm_fast_b', name: 'Fast Community B', visibility: 'public', is_joined: true, user_role: 'member' },
        moments: []
      });
    }
    return Promise.resolve({ success: false });
  });
  const pSlow = hRace.ctx.openCampusPage('comm_slow_a');
  const pFast = hRace.ctx.openCampusPage('comm_fast_b');
  await pFast;
  resolveSlowA({
    success: true,
    campus: { id: 'comm_slow_a', name: 'Slow Community A', visibility: 'public', is_joined: false, user_role: 'owner' },
    moments: [{ id: 'm_slow', caption: 'Should never overwrite B' }]
  });
  await pSlow;
  await new Promise(r => setTimeout(r, 15));
  check('Stale async community detail response does not overwrite newer selected community',
    hRace.byId.get('campusPageName').textContent === 'Fast Community B' &&
    hRace.byId.get('campusPageCreatorControls').style.display === 'none' &&
    !hRace.byId.get('campusPageMomentsContainer').innerHTML.includes('Should never overwrite B')
  );

  console.log('\n=========================================');
  console.log('Checks: ' + (pass + fail) + ' | Passed: ' + pass + ' | Failed: ' + fail);
  if (fail > 0) process.exit(1);
  console.log('ALL COMMUNITY HUB UI REFINEMENT TESTS PASSED');
  process.exit(0);
})();
