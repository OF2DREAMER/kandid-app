#!/usr/bin/env node
/**
 * Focused regression tests for Community publish performance, timeout, native file fallback,
 * and review context recovery in app_core.js.
 */
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const SRC = fs.readFileSync(path.join(__dirname, 'app_core.js'), 'utf8');

let passed = 0;
let failed = 0;
function check(label, cond, detail) {
  if (cond) {
    passed += 1;
    console.log('  PASS:', label);
  } else {
    failed += 1;
    console.error('  FAIL:', label, detail ? '(' + detail + ')' : '');
  }
}

function sliceFn(sigStart, endMarker) {
  const start = SRC.indexOf(sigStart);
  assert.notStrictEqual(start, -1, 'Could not find: ' + sigStart);
  const end = SRC.indexOf(endMarker, start);
  assert.notStrictEqual(end, -1, 'Could not find end marker: ' + endMarker);
  return SRC.slice(start, end + endMarker.length);
}

async function run() {
  console.log('\n=== COMMUNITY PUBLISH PERF & RELIABILITY FRONTEND TESTS ===\n');

  const HANDLE_NATIVE = sliceFn('function handleNativeFileCapture(event)', 'window.handleNativeFileCapture = handleNativeFileCapture;');
  const SETUP_REVIEW = sliceFn('async function setupReviewContextUI()', 'window.setupReviewContextUI = setupReviewContextUI;');
  const PUBLISH_MOMENT = sliceFn('async function publishCapturedMoment()', 'window.publishCapturedMoment = publishCapturedMoment;');

  // 1. publishCapturedMoment immediately locks pubBtn, skips 8.5s GPS wait for community posts, sets _timeout=45000, and runs refreshes in parallel
  {
    const btn = { disabled: false, innerHTML: 'PUBLISH', classList: { add() {}, remove() {} } };
    let resolveAudio;
    let awaitGeoCalls = 0;
    const reqOptsSeen = [];
    const activeRefreshPromises = [];
    let resolvedRefreshes = 0;

    const sandbox = {
      console,
      Promise,
      Object,
      Array,
      Boolean,
      String,
      document: {
        getElementById: (id) => (id === 'reviewCaptionInput' ? { value: 'Community moment' } : null),
        querySelector: (sel) => (sel === 'button[onclick="publishCapturedMoment()"]' ? btn : null),
      },
      window: null,
      KandidCameraEngine: {
        awaitPendingAudio: () => new Promise((r) => { resolveAudio = r; }),
      },
      state: {
        activeScreen: 'feed',
        activeCircle: 'campus',
        cameraContext: { mode: 'NORMAL', clusterId: null, clusterName: null, communityId: 'comm_fast', source: 'community' },
        reviewCameraContext: null,
        reviewDestinationMode: 'community',
        activeCommunityId: 'comm_fast',
        currentUser: { id: 'u_1', location_city: 'New Delhi' },
        capturedMomentData: { mainImg: 'data:image/jpeg;base64,AAA', pipImg: 'data:image/jpeg;base64,BBB', audioData: '' },
        _publishMomentInFlight: false,
      },
      showToast: () => {},
      _getFeedSessionEpoch: () => 1,
      _getActiveAuthTokenValue: () => 'tok_1',
      getReviewSelectedCommunity: () => ({ id: 'comm_fast', name: 'Fast Space' }),
      _getFreshPublishGeoFix: () => null,
      _awaitPublishGeoFix: async () => { awaitGeoCalls += 1; return false; },
      _publishGeoFields: () => ({}),
      _publishGeoFailureSuffix: () => ' (geo skipped)',
      markDailyAlertCompleted: () => {},
      closeMomentReview: () => {},
      loadFeedMoments: () => {
        const p = new Promise((r) => setTimeout(() => { resolvedRefreshes += 1; r(); }, 40));
        activeRefreshPromises.push(p);
        return p;
      },
      loadCampusScreen: () => {
        const p = new Promise((r) => setTimeout(() => { resolvedRefreshes += 1; r(); }, 40));
        activeRefreshPromises.push(p);
        return p;
      },
      loadYouScreen: () => {
        const p = new Promise((r) => setTimeout(() => { resolvedRefreshes += 1; r(); }, 40));
        activeRefreshPromises.push(p);
        return p;
      },
      apiRequest: async (url, opts) => {
        reqOptsSeen.push({ url, opts });
        return { success: true, post: { id: 'post_fast_1' } };
      },
    };
    sandbox.window = sandbox;
    vm.createContext(sandbox);
    vm.runInContext(PUBLISH_MOMENT, sandbox);

    const tStart = Date.now();
    const pubPromise = sandbox.publishCapturedMoment();
    check('pubBtn locks immediately BEFORE awaitPendingAudio resolves',
      btn.disabled === true && /PUBLISHING/.test(btn.innerHTML));

    resolveAudio('');
    await pubPromise;
    const totalMs = Date.now() - tStart;

    check('Community publish skips _awaitPublishGeoFix stall when no cached fix exists', awaitGeoCalls === 0, 'calls=' + awaitGeoCalls);
    check('apiRequest receives extended _timeout: 45000',
      reqOptsSeen.length === 1 && reqOptsSeen[0].opts && reqOptsSeen[0].opts._timeout === 45000);
    check('Post-publish refreshes start together in parallel (<100ms for three 40ms tasks)',
      resolvedRefreshes === 3 && activeRefreshPromises.length === 3 && totalMs < 110, 'elapsed=' + totalMs);
    check('pubBtn unlocks after publish completes', btn.disabled === false && btn.innerHTML === 'PUBLISH');
  }

  // 2. handleNativeFileCapture falls back Google/DiceBear avatars to dataUrl and keeps Cloudinary URLs
  {
    let lastReviewOpened = 0;
    const sandbox = {
      console,
      Promise,
      state: {
        currentUser: { id: 'u_google', avatar_url: 'https://lh3.googleusercontent.com/a/ACg8oc-avatar=s96-c' },
        capturedMomentData: null,
      },
      captureCurrentGeoLocation: () => {},
      stopHardwareCameraStreams: () => {},
      closeCameraStudio: () => {},
      openMomentReview: () => { lastReviewOpened += 1; },
      FileReader: function() {
        this.readAsDataURL = () => {
          this.onload({ target: { result: 'data:image/jpeg;base64,GALLERY_MAIN' } });
        };
      },
    };
    sandbox.window = sandbox;
    vm.createContext(sandbox);
    vm.runInContext(HANDLE_NATIVE, sandbox);

    sandbox.handleNativeFileCapture({ target: { files: [{ name: 'photo.jpg' }] } });
    await new Promise((r) => setTimeout(r, 10));
    check('Google avatar_url falls back to captured dataUrl for pipImg (avoids 400 Invalid media URL)',
      lastReviewOpened === 1 &&
      sandbox.state.capturedMomentData.mainImg === 'data:image/jpeg;base64,GALLERY_MAIN' &&
      sandbox.state.capturedMomentData.pipImg === 'data:image/jpeg;base64,GALLERY_MAIN');

    sandbox.state.currentUser.avatar_url = 'https://api.dicebear.com/7.x/avataaars/svg?seed=x';
    sandbox.handleNativeFileCapture({ target: { files: [{ name: 'photo2.jpg' }] } });
    await new Promise((r) => setTimeout(r, 10));
    check('DiceBear avatar_url falls back to captured dataUrl for pipImg',
      sandbox.state.capturedMomentData.pipImg === 'data:image/jpeg;base64,GALLERY_MAIN');

    sandbox.state.currentUser.avatar_url = 'https://res.cloudinary.com/demo/image/upload/v1/avatar.jpg';
    sandbox.handleNativeFileCapture({ target: { files: [{ name: 'photo3.jpg' }] } });
    await new Promise((r) => setTimeout(r, 10));
    check('Verified Cloudinary avatar_url is preserved as pipImg',
      sandbox.state.capturedMomentData.pipImg === 'https://res.cloudinary.com/demo/image/upload/v1/avatar.jpg');
  }

  // 3. setupReviewContextUI recovers reviewCameraContext.communityId after closeCameraStudio clears state.cameraContext
  {
    const sandbox = {
      console,
      Promise,
      Array,
      Boolean,
      String,
      document: {
        getElementById: (id) => {
          if (id === 'reviewCommunityOptionsList') return { innerHTML: '' };
          if (id === 'reviewApproxLocation') return { textContent: '' };
          return null;
        },
      },
      state: {
        currentUser: { id: 'u_1', campus: 'North City University' },
        cameraContext: { mode: 'NORMAL', clusterId: null, clusterName: null, communityId: null, source: 'feed' },
        reviewCameraContext: { mode: 'NORMAL', clusterId: null, clusterName: null, communityId: 'comm_from_snap', source: 'community' },
        activeCommunityId: '',
        selectedReviewCommunity: '',
        reviewJoinedCommunities: [],
      },
      closeReviewCommunityPicker: () => {},
      renderReviewDestinationOptions: () => {},
      escapeHtml: (s) => String(s || ''),
      apiRequest: async () => ({
        success: true,
        communities: [{ id: 'comm_from_snap', name: 'Snapshot Space', type: 'Place', city: 'Patna' }],
      }),
    };
    sandbox.window = sandbox;
    vm.createContext(sandbox);
    vm.runInContext(SETUP_REVIEW, sandbox);

    await sandbox.setupReviewContextUI();
    check('setupReviewContextUI preserves reviewCameraContext.communityId even when cameraContext was cleared',
      sandbox.state.reviewDestinationMode === 'community' &&
      sandbox.state.activeCommunityId === 'comm_from_snap' &&
      sandbox.state.selectedReviewCommunity === 'Snapshot Space');
  }

  console.log('\nChecks:', passed + failed, '| Passed:', passed, '| Failed:', failed);
  process.exit(failed > 0 ? 1 : 0);
}

run().catch((err) => {
  console.error(err);
  process.exit(1);
});
