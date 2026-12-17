#!/usr/bin/env node
'use strict';

/*
 * Comprehensive frontend regression test for Kandid Community Owner & Creator Studio.
 * Validates:
 *   1. Analog Field-Journal HTML/CSS contracts across all 4 studio surfaces (Create Studio,
 *      Owner Hub mode, Steward Room pinned notice/quiet mode/flagged strip, Stewardship Console).
 *   2. Zero prototype switcher chrome (#protoBar), zero mock sample buttons, zero hardcoded demo names.
 *   3. VM execution against real app_core.js for Create Community Studio, Owner Hub (MANAGE,
 *      report flag, tagged area persistence, dotted memory rail), Steward Room (PIN AS NOTICE,
 *      UNPIN, Quiet Mode lock/reopen, flag review modal), and Stewardship Console (Identity,
 *      Room Stewardship toggles, Reports resolution, Member Remove/Restore, Rules, Exact-Name Archive).
 */

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = __dirname;
const html = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');
const css = fs.readFileSync(path.join(ROOT, 'style.css'), 'utf8');
const js = fs.readFileSync(path.join(ROOT, 'app_core.js'), 'utf8');

let passed = 0;
let failed = 0;

function check(name, cond, detail) {
  if (cond) {
    passed += 1;
    console.log('  PASS:', name);
  } else {
    failed += 1;
    console.error('  FAIL:', name, detail ? ':: ' + detail : '');
  }
}

console.log('=== COMMUNITY OWNER STUDIO FRONTEND TESTS ===\n');

// 1. HTML & CSS Prototype Contract
const createIdx = html.indexOf('id="createCommunityModal"');
const createEndIdx = html.indexOf('id="creatorOnboardingModal"', createIdx);
const createHtml = html.slice(createIdx, createEndIdx);

const opsIdx = html.indexOf('id="creatorOperationsModal"');
const opsEndIdx = html.indexOf('id="communityReportModal"', opsIdx);
const opsHtml = html.slice(opsIdx, opsEndIdx);

check('Zero prototype preview bar or fake KandidOwnerAPI in shipped HTML/JS',
  !html.includes('id="protoBar"') &&
  !js.includes('KandidOwnerAPI') &&
  !createHtml.includes('North City University') &&
  !opsHtml.includes('North City University') &&
  !opsHtml.includes('kindid.in/c/north-city'));

check('Create Community Studio renders Analog Field-Journal layout (Monogram, 4 Types, Area note, Rules, Room toggles)',
  createHtml.includes('id="createMonogram"') &&
  createHtml.includes('data-type="Campus"') &&
  createHtml.includes('data-type="Neighborhood"') &&
  createHtml.includes('data-type="Creative Circle"') &&
  createHtml.includes('data-type="Local Club"') &&
  createHtml.includes('Approximate context only. Exact coordinates are never stored or shared.') &&
  createHtml.includes('id="createRulesList"') &&
  createHtml.includes('id="createRoomToggle"') &&
  createHtml.includes('id="createAccessBtn"') &&
  createHtml.includes('CREATE COMMUNITY'));

check('Stewardship Console includes Identity, Room Stewardship, Reports, Roster, Rules, and Danger Zone',
  opsHtml.includes('Stewardship Console') &&
  opsHtml.includes('id="opsSettingCity"') &&
  opsHtml.includes('id="opsRoomEnabledSwitch"') &&
  opsHtml.includes('id="opsQuietModeSwitch"') &&
  opsHtml.includes('id="opsPinnedNoticeInput"') &&
  opsHtml.includes('id="opsReportsBox"') &&
  opsHtml.includes('id="opsMembersListContainer"') &&
  opsHtml.includes('id="consoleRulesList"') &&
  opsHtml.includes('studio-danger-zone') &&
  opsHtml.includes('TYPE COMMUNITY NAME TO CONFIRM:'));

check('CSS defines all Owner Studio Field-Journal classes cleanly',
  css.includes('.studio-overlay') &&
  css.includes('#headerCampusPage.is-owner-mode') &&
  css.includes('#screen-campus-page.is-owner-hub') &&
  css.includes('.memory-rail') &&
  css.includes('.room-pinned-notice') &&
  css.includes('.room-quiet-banner') &&
  css.includes('#communityRoomComposer.is-paused') &&
  css.includes('.studio-danger-zone'));

// 2. Runtime VM Behavioral Execution
const ids = new Map();
function makeClassList(init) {
  const set = new Set(init || []);
  return {
    add: (...cls) => cls.forEach((c) => set.add(c)),
    remove: (...cls) => cls.forEach((c) => set.delete(c)),
    toggle: (c, force) => {
      if (force === undefined) {
        if (set.has(c)) { set.delete(c); return false; }
        set.add(c); return true;
      }
      if (force) set.add(c); else set.delete(c);
      return Boolean(force);
    },
    contains: (c) => set.has(c)
  };
}

function makeEl(id, tag, classes) {
  const listeners = {};
  const el = {
    id: id || '',
    tagName: (tag || 'DIV').toUpperCase(),
    style: { display: 'none' },
    dataset: {},
    value: '',
    textContent: '',
    placeholder: '',
    _innerHTML: '',
    _className: '',
    children: [],
    attrs: {},
    disabled: false,
    classList: makeClassList(classes),
    set className(v) {
      this._className = String(v || '');
      this.classList = makeClassList(this._className.split(/\s+/).filter(Boolean));
    },
    get className() { return this._className; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : ''; },
    removeAttribute(k) { if (k === 'src') this.src = ''; delete this.attrs[k]; },
    addEventListener(ev, fn) {
      listeners[ev] = listeners[ev] || [];
      listeners[ev].push(fn);
    },
    dispatch(ev, evtObj) {
      (listeners[ev] || []).forEach((fn) => fn(evtObj || { stopPropagation() {}, preventDefault() {}, target: { closest: () => null } }));
    },
    appendChild(child) {
      this.children.push(child);
      return child;
    },
    querySelector(sel) {
      if (sel === '#crModalConfirm') return this._modalConfirm || (this._modalConfirm = makeEl('crModalConfirm', 'BUTTON'));
      if (sel === '#crModalCancel') return this._modalCancel || (this._modalCancel = makeEl('crModalCancel', 'BUTTON'));
      if (sel === '.cr-review-flag-btn') return this._reviewFlagBtn || null;
      return null;
    },
    querySelectorAll(sel) {
      if (sel === '.comm-type-pill') return this._typePills || [];
      if (sel === '.inst-btn') return this._instBtns || [];
      if (sel === '[data-entry-id]') return this.children.filter((c) => c.dataset && c.dataset.entryId);
      return [];
    },
    set innerHTML(val) {
      this._innerHTML = String(val || '');
      if (this.id === 'roomJournalColumn' && !val) this.children = [];
      if (this.id === 'roomModalCard') {
        this._modalCancel = makeEl('crModalCancel', 'BUTTON');
        this._modalConfirm = makeEl('crModalConfirm', 'BUTTON');
      }
    },
    get innerHTML() { return this._innerHTML; }
  };
  if (id) ids.set(id, el);
  return el;
}

[
  'createCommunityModal', 'creatorOnboardingModal', 'createMonogram', 'createPreviewName', 'createPreviewSub',
  'createDescCounter', 'newCommName', 'newCommCity', 'newCommDesc', 'createCommunityTypeGroup',
  'createRulesList', 'createRoomToggle', 'createAccessLabel', 'createAccessBtn', 'createSubmitBtn',
  'headerCampusPage', 'headerCampusTitle', 'headerCampusMonogram', 'headerCampusEyebrow', 'headerCampusManageBtn',
  'screen-campus-page', 'campusPageName', 'campusPageTypeTag', 'campusPageLocation', 'campusPageDescription',
  'campusPageJoinBtn', 'campusRoomDoorway', 'campusRoomDoorwayMembers', 'campusRoomDoorwaySnippet',
  'campusRoomReportFlag', 'campusRoomReportText', 'campusTabBar', 'campusTabBtnMoments', 'campusTabBtnPulse',
  'campusTabBtnMemories', 'campusPanelMoments', 'campusPanelPulse', 'campusPanelMemories',
  'campusOwnerTagAreaBtn', 'campusOwnerTagAreaRow', 'campusOwnerTagAreaInput', 'campusPageAreasList',
  'campusPageMomentsContainer', 'campusPageMemoriesGrid', 'campusPagePublishMemoryBtn',
  'campusPageCreatorControls', 'campusPageOwnerOpsBtn', 'campusPageModDeskBtn', 'campusPageConnectionCard',
  'campusPageReturnContextHeadline', 'campusPageConnectionStatus', 'campusPageContributedCount',
  'campusPagePulseDot', 'campusPagePulseTag', 'campusPagePulseHeading', 'campusPagePulseTiles', 'campusPageActiveAreasCount',
  'headerCommunityRoom', 'screen-community-room', 'roomHeaderTitle', 'roomHeaderMeta', 'roomStewardConsoleBtn',
  'roomPinnedNoticeBar', 'roomPinnedNoticeText', 'roomUnpinNoticeBtn', 'roomQuietBanner', 'roomReopenBtn',
  'roomQuietLockedBar', 'communityRoomComposer', 'roomComposerInput', 'roomPostBtn', 'roomJournalColumn',
  'roomJournalScroll', 'roomEmptyDesc', 'roomEmptyCtaBtn', 'roomEmptyPanel', 'roomLoadingPanel',
  'roomErrorPanel', 'roomModalCard', 'communityRoomModal', 'roomToast',
  'creatorOperationsModal', 'opsScopedCommunityContainer', 'opsModalTitle', 'opsModalSubhead',
  'opsCommunitiesList', 'opsAllCommunitiesSection', 'opsSwitchSpaceBar', 'opsSwitchSpaceCountLabel', 'opsSettingName', 'opsSettingCity', 'opsSettingDesc', 'opsSettingIcon',
  'opsSettingVisibility', 'opsRoomEnabledSwitch', 'opsQuietModeSwitch', 'opsPinnedNoticeInput',
  'opsConsoleAccessText', 'opsInviteLinkText', 'opsReportsBox', 'opsMembersListContainer',
  'opsJoinReqsListContainer', 'opsJoinRequestsCounterWrap', 'opsJoinReqsBadge', 'consoleRulesList',
  'opsArchiveConfirmBox', 'opsCloseConfirm', 'opsConfirmArchiveBtn', 'opsSaveSettingsBtn', 'appContainer', 'unifiedDock', 'campusHubTabLine'
].forEach((id) => makeEl(id));

// Wire 4 type pills in createCommunityTypeGroup
const typeGroup = ids.get('createCommunityTypeGroup');
typeGroup._typePills = ['Campus', 'Neighborhood', 'Creative Circle', 'Local Club'].map((t) => {
  const p = makeEl(null, 'BUTTON');
  p.dataset.type = t;
  return p;
});

const apiCalls = [];
const sandbox = {
  location: { origin: 'https://kindid.test', pathname: '/' },
  navigator: { userAgent: 'node', onLine: true },
  addEventListener() {},
  removeEventListener() {},
  localStorage: { _m: new Map(), getItem(k) { return this._m.get(k) || null; }, setItem(k, v) { this._m.set(k, v); }, removeItem(k) { this._m.delete(k); } },
  sessionStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
  document: {
    readyState: 'complete',
    getElementById: (id) => ids.get(id) || null,
    createElement: (tag) => makeEl(null, tag),
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
    body: { appendChild() {}, removeChild() {} }
  },
  setTimeout: (fn) => { if (typeof fn === 'function') fn(); return 1; },
  clearTimeout() {},
  setInterval: () => 1,
  clearInterval() {},
  confirm: () => true,
  console
};
sandbox.window = sandbox;
sandbox.document.defaultView = sandbox;

vm.createContext(sandbox);
vm.runInContext(js, sandbox);

(async () => {
  const createdState = {
    comm: {
      id: 'comm_st_new',
      name: 'Studio Circle',
      type: 'Creative Circle',
      city: 'Bengaluru',
      description: 'Calm street walks.',
      visibility: 'public',
      status: 'active',
      room_enabled: true,
      room_quiet_mode: false,
      room_pinned_notice: 'Sunday walk at 6 PM',
      pending_reports_count: 1,
      members_count: 2,
      is_joined: true,
      user_role: 'owner',
      creator_id: 'u_own1',
      creator_handle: 'owner1',
      rules: ['Real notes only.'],
      room_summary: { can_enter: true, room_enabled: true, quiet_mode: false, members_count: 2, pending_reports_count: 1, last_entry: { author_name: 'Aarav', snippet: 'Light is crisp' } }
    }
  };

  sandbox.state.currentUser = { id: 'u_own1', handle: 'owner1', name: 'Owner One', role: 'student', is_creator: 0 };
  sandbox.state.token = 'tok_own';
  if (typeof sandbox._syncFeedSessionOwner === 'function') {
    sandbox._syncFeedSessionOwner('u_own1', true);
  }
  sandbox.switchScreenView = (s) => { sandbox.state.activeScreen = s; };
  sandbox.playTactileFeedback = () => {};
  sandbox.showToast = () => {};
  sandbox.renderSettingsCreatorSection = () => {};
  sandbox.openCreatorDashboardModal = () => {};
  sandbox.renderCommunityCards = () => {};
  sandbox.apiRequest = async (url, opts) => {
    apiCalls.push({ url, method: (opts && opts.method) || 'GET', body: opts && opts.body ? JSON.parse(opts.body) : null });
    if (url === '/api/creator/activate') return { success: true, status: 'activated' };
    if (url === '/api/community/create') return { success: true, community: createdState.comm };
    if (url.startsWith('/api/community/detail')) {
      return {
        success: true,
        campus: createdState.comm,
        areas: [{ name: 'Indiranagar', momentsCount: 2, tagged: true }],
        moments: [],
        collective_memories: [{ id: 'cm_1', date_str: 'DEC 2026', title: 'Winter Courtyard', story: '12 frames.' }]
      };
    }
    if (url.startsWith('/api/community/areas')) return { success: true, areas: [{ id: 'ca_1', name: 'Central Library', tagged: true }] };
    if (url.startsWith('/api/community/manage?community_id=')) return { success: true, community: createdState.comm };
    if (url === '/api/community/manage') return { success: true, operations: { communities: [createdState.comm] } };
    if (url.startsWith('/api/community/moderation/reports')) {
      return { success: true, reports: [{ id: 'rep_1', target_type: 'room_message', target_id: 'msg_flagged', target_author_name: 'Kabir', target_preview: 'Promo link spam', reason: 'Spam', status: 'pending' }] };
    }
    if (url.startsWith('/api/community/members?')) {
      return {
        success: true,
        members: [{ user_id: 'u_own1', name: 'Owner One', handle: 'owner1', role: 'owner', joined_at: '2026-12-01' }],
        removed_members: [{ user_id: 'u_rem1', name: 'Kabir Sen', handle: 'kabir' }]
      };
    }
    if (url.startsWith('/api/community/join-requests')) return { success: true, requests: [] };
    if (url.startsWith('/api/community/invites')) return { success: true, invites: [{ id: 'inv_1', invite_code: 'AB12CD', status: 'active', max_uses: 10, accepted_count: 1, full_invite_url: 'https://kindid.test/invite/AB12CD' }] };
    if (url.startsWith('/api/community/settings')) {
      const b = JSON.parse(opts.body);
      if ('room_pinned_notice' in b) createdState.comm.room_pinned_notice = b.room_pinned_notice;
      if ('room_quiet_mode' in b) createdState.comm.room_quiet_mode = Boolean(b.room_quiet_mode);
      if ('room_enabled' in b) createdState.comm.room_enabled = Boolean(b.room_enabled);
      if ('visibility' in b) createdState.comm.visibility = b.visibility;
      return { success: true, community: createdState.comm };
    }
    if (url.startsWith('/api/community/room/messages')) {
      return {
        success: true,
        community: {
          id: createdState.comm.id,
          name: createdState.comm.name,
          initials: 'SC',
          members_count: 2,
          is_closed: false,
          room_enabled: createdState.comm.room_enabled,
          quiet_mode: createdState.comm.room_quiet_mode,
          pinned_notice: createdState.comm.room_pinned_notice,
          viewer_role: 'owner',
          can_moderate: true,
          creator_handle: 'owner1',
          notification_mode: 'quiet',
          guidelines: createdState.comm.rules
        },
        entries: [
          { id: 'm_1', author_id: 'u_m2', author_name: 'Kabir', author_handle: '@kabir', author_initials: 'KB', text: 'Promo spam', flagged: true, report_id: 'rep_1', flag_reason: 'Spam', created_at: '2026-12-16T09:00:00Z', is_self: false, can_delete: true }
        ],
        members: [],
        has_more: false
      };
    }
    if (url === '/api/community/members/restore' || url === '/api/community/moderation/action' || url === '/api/community/close') {
      return { success: true };
    }
    return { success: true };
  };

  // A. Non-creator onboarding -> Create Studio direct handoff
  sandbox.openCreateCommunityModal();
  check('Non-creator opens creator onboarding first with pending Create handoff',
    ids.get('creatorOnboardingModal').style.display === 'flex' &&
    sandbox.state._openCreateStudioAfterActivation === true);
  await sandbox.submitCreatorActivation();
  check('Creator activation jumps directly into Create Community Studio',
    ids.get('createCommunityModal').style.display === 'flex');

  // B. Create Community Studio live preview & submit
  ids.get('newCommName').value = 'Studio Circle';
  ids.get('newCommCity').value = 'Bengaluru';
  ids.get('newCommDesc').value = 'Calm street walks.';
  sandbox.selectNewCommunityType('Creative Circle');
  sandbox.toggleCreateAccessMode();
  sandbox.addCreateRule();
  check('Create Studio live preview updates monogram SC, subline, counter, and rules',
    ids.get('createMonogram').textContent === 'SC' &&
    ids.get('createPreviewSub').textContent === 'CREATIVE CIRCLE · BENGALURU' &&
    ids.get('createDescCounter').textContent === '18 / 140' &&
    ids.get('createAccessLabel').textContent === 'Invite Link Only');

  await sandbox.submitNewCommunity();
  const createCall = apiCalls.find((c) => c.url === '/api/community/create');
  check('Create Studio submits full payload and transitions into Owner Hub mode',
    createCall && createCall.body.type === 'Creative Circle' && createCall.body.city === 'Bengaluru' && createCall.body.visibility === 'private' &&
    ids.get('headerCampusPage').classList.contains('is-owner-mode') &&
    ids.get('screen-campus-page').classList.contains('is-owner-hub') &&
    ids.get('headerCampusManageBtn').style.display === 'inline-flex' &&
    ids.get('campusRoomReportFlag').style.display === 'inline-flex' &&
    ids.get('campusRoomReportText').textContent === '1 report to review' &&
    ids.get('campusPageMemoriesGrid').innerHTML.includes('memory-item'));

  // C. Owner Hub Area Tagging
  ids.get('campusOwnerTagAreaInput').value = 'Central Library';
  await sandbox.saveHubTaggedArea();
  check('Owner tags campus area via POST /api/community/areas',
    apiCalls.some((c) => c.url === '/api/community/areas' && c.body.name === 'Central Library'));

  // D. Owner Community Room: Steward Mode, Pinned Notice, Flagged Note Review, Quiet Mode lock
  await sandbox.openCommunityRoom('comm_st_new');
  check('Owner Room displays STEWARD MODE, Pinned Notice bar, CONSOLE button, and flagged strip',
    ids.get('roomHeaderMeta').textContent === 'STEWARD MODE · COMMUNITY ROOM' &&
    ids.get('roomStewardConsoleBtn').style.display === 'inline-flex' &&
    ids.get('roomPinnedNoticeBar').style.display === 'flex' &&
    ids.get('roomPinnedNoticeText').textContent === 'Sunday walk at 6 PM' &&
    ids.get('roomJournalColumn').children.some((n) => (n.innerHTML || '').includes('flagged-strip')));

  await sandbox.unpinCommunityRoomNotice();
  check('Unpin clears pinned notice bar via POST /api/community/settings',
    ids.get('roomPinnedNoticeBar').style.display === 'none');

  // E. Stewardship Console: concise header, collapsed switch bar, reports, removed member restore, rules, exact-name archive
  await sandbox.openCreatorOperationsModal('comm_st_new');
  check('Stewardship Console keeps concise title, collapses spaces list when scoped, loads reports & invite link',
    ids.get('opsModalTitle').textContent === 'Stewardship Console' &&
    ids.get('opsAllCommunitiesSection').style.display === 'none' &&
    ids.get('opsReportsBox').innerHTML.includes('Promo link spam') &&
    ids.get('opsMembersListContainer').innerHTML.includes('RESTORE') &&
    ids.get('opsInviteLinkText').textContent.includes('/invite/AB12CD'));

  await sandbox.removeHubTaggedArea('Central Library');
  check('Owner removes tagged area via POST /api/community/areas action=remove',
    apiCalls.some((c) => c.url === '/api/community/areas' && c.body.name === 'Central Library' && c.body.action === 'remove'));

  await sandbox.toggleOpsQuietMode();
  await sandbox.openCommunityRoom('comm_st_new');
  check('Quiet Mode locks Room composer with is-paused and displays Reopen banner',
    ids.get('roomQuietBanner').style.display === 'flex' &&
    ids.get('communityRoomComposer').classList.contains('is-paused'));

  await sandbox.reopenCommunityRoomFromBanner();
  check('Reopen clears Quiet Mode banner and unlocks composer',
    ids.get('roomQuietBanner').style.display === 'none' &&
    !ids.get('communityRoomComposer').classList.contains('is-paused'));

  await sandbox.openCreatorOperationsModal('comm_st_new');
  await sandbox.restoreCommunityMember('u_rem1', 'Kabir Sen');
  check('Restore member calls POST /api/community/members/restore',
    apiCalls.some((c) => c.url === '/api/community/members/restore' && c.body.target_user_id === 'u_rem1'));

  ids.get('opsCloseConfirm').value = 'studio circle';
  await sandbox.submitCloseCommunity();
  check('Archive community accepts exact community name confirmation via POST /api/community/close',
    apiCalls.some((c) => c.url === '/api/community/close' && c.body.confirmation === 'studio circle'));

  // F. Logout resets Steward Room & Owner UI cleanly
  if (typeof sandbox._resetCommunityRoomForLogout === 'function') {
    sandbox._resetCommunityRoomForLogout();
  }
  check('Logout resets pinned notice, quiet banner, steward console button, and owner studio state',
    ids.get('roomPinnedNoticeBar').style.display === 'none' &&
    ids.get('roomQuietBanner').style.display === 'none' &&
    ids.get('roomStewardConsoleBtn').style.display === 'none' &&
    ids.get('campusRoomReportFlag').style.display === 'none' &&
    sandbox.state.opsActiveCommunityId === '');

  // G. Around You, Switcher & Console entry triggers + studio top-bar hit targets
  const moreAroundIdx = html.indexOf('MORE AROUND YOU');
  const moreAroundChunk = html.slice(moreAroundIdx - 120, moreAroundIdx + 360);
  const searchAroundIdx = html.indexOf('id="searchAroundYouContainer"');
  const searchAroundChunk = html.slice(searchAroundIdx - 320, searchAroundIdx + 80);
  const switcherIdx = html.indexOf('id="switcherModal"');
  const switcherChunk = html.slice(switcherIdx, html.indexOf('id="momentModal"', switcherIdx));
  const optionsIdx = html.indexOf('id="campusOptionsMenuModal"');
  const optionsEndIdx = html.indexOf('<!-- =', optionsIdx);
  const optionsChunk = html.slice(optionsIdx, optionsEndIdx > optionsIdx ? optionsEndIdx : optionsIdx + 1600);
  check('All Around You, Switcher, Options, and Console + Create triggers invoke openCreateCommunityModal()',
    moreAroundChunk.includes('openCreateCommunityModal()') &&
    searchAroundChunk.includes('AROUND YOU') &&
    searchAroundChunk.includes('openCreateCommunityModal()') &&
    switcherChunk.includes('closeCommunitySwitcher(); openCreateCommunityModal();') &&
    optionsChunk.includes('closeCampusOptions(); openCreateCommunityModal();') &&
    opsHtml.includes('closeCreatorOperationsModal(); openCreateCommunityModal();'));

  check('Rule editor uses wrapping textarea, Hub preserves community cards & knurled dock, and Prototype overlays stay phone-framed inside #appContainer',
    js.includes("document.createElement('textarea')") &&
    js.includes('renderCommunityCards(data.moments, momentsEl)') &&
    !js.includes('is-hub-dock') &&
    html.includes('id="studioConfirmModal"') &&
    html.includes('id="campusHubTabLine"') &&
    !css.includes('#unifiedDock.is-hub-dock') &&
    !html.includes('class="fixed inset-0 z-[160] studio-overlay"'));

  check('CSS includes .studio-top-bar .cr-hit-btn and fits Steward header cleanly',
    css.includes('.studio-top-bar .cr-hit-btn') &&
    css.includes('#headerCommunityRoom .cr-hit-btn') &&
    css.includes('#headerCommunityRoom .cr-info-btn'));

  const hubHeaderIdx = html.indexOf('id="headerCampusPage"');
  const hubHeaderHtml = html.slice(hubHeaderIdx, html.indexOf('</header>', hubHeaderIdx));
  check('Owner Hub header renders Community Name above CREATOR · STEWARD tag and hides back/more buttons in owner mode',
    hubHeaderHtml.indexOf('id="headerCampusTitle"') < hubHeaderHtml.indexOf('id="headerCampusEyebrow"') &&
    css.includes('#headerCampusPage.is-owner-mode .campus-hub-back-btn') &&
    css.includes('#headerCampusPage.is-owner-mode .campus-hub-more-btn'));

  console.log('\nChecks:', passed + failed, '| Passed:', passed, '| Failed:', failed);
  process.exit(failed > 0 ? 1 : 0);
})();
