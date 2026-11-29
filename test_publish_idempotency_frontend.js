#!/usr/bin/env node
/**
 * Frontend coverage for the publish idempotency work.
 *
 * The real `app_core.js` runs inside a Node VM; only browser boundaries are
 * stubbed (DOM, network, toasts). Covered behaviour:
 *
 *   1. A rapid double tap while awaitPendingAudio() is pending issues ONE request.
 *   2. The publish payload carries a stable client_post_id.
 *   3. An ambiguous timeout keeps the capture AND the id, and warns instead of
 *      claiming failure.
 *   4. A retry after that timeout reuses the same client_post_id.
 *   5. Confirmed success LOCKS the intent (key kept, further taps are no-ops)
 *      until a new capture or a retake releases it.
 *   6. A new capture gets a new id; retake/discard clears the old one.
 *   7. The guard is released on error and the button is restored.
 *   8. Publish sends its own _timeout; every other apiRequest keeps 12000 ms.
 *
 * Run: node test_publish_idempotency_frontend.js
 */

const fs = require('fs');
const vm = require('vm');

let passed = 0;
let failed = 0;
const failures = [];

function check(name, cond, detail) {
  if (cond) {
    passed++;
    console.log('PASS  ' + name);
  } else {
    failed++;
    failures.push(name);
    console.log('FAIL  ' + name + (detail !== undefined ? '  [' + detail + ']' : ''));
  }
}

function makeEl(id) {
  return {
    id: id || '',
    style: {},
    innerHTML: '',
    textContent: '',
    value: '',
    disabled: false,
    dataset: {},
    children: [],
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    querySelector() { return null; },
    querySelectorAll() { return []; },
    addEventListener() {},
    removeEventListener() {},
    appendChild(c) { this.children.push(c); },
    setAttribute() {}, removeAttribute() {},
    focus() {}, blur() {},
    closest() { return null; },
    play() { return Promise.resolve(); },
    pause() {}
  };
}

const APP = fs.readFileSync('app_core.js', 'utf8');

function makeContext() {
  const elements = {};
  const getEl = id => elements[id] || (elements[id] = makeEl(id));
  const publishBtn = makeEl('publishBtn');
  let uuidSeq = 0;

  const mockWindow = {
    location: { origin: 'http://localhost:8080' },
    addEventListener() {},
    removeEventListener() {},
    document: {
      getElementById: id => getEl(id),
      querySelectorAll() { return []; },
      querySelector(sel) {
        return sel === 'button[onclick="publishCapturedMoment()"]' ? publishBtn : null;
      },
      createElement: () => makeEl(),
      addEventListener() {}
    },
    navigator: { userAgent: 'node', mediaDevices: {} },
    localStorage: { getItem() { return null; }, setItem() {}, removeItem() {}, clear() {} },
    setTimeout() { return 1; },
    clearTimeout() {},
    setInterval() { return 1; },
    clearInterval() {},
    console,
    performance: { now: () => Date.now() },
    crypto: {
      randomUUID() {
        uuidSeq++;
        return 'uuid-0000-4000-8000-' + String(uuidSeq).padStart(12, '0');
      },
      getRandomValues(arr) {
        for (let i = 0; i < arr.length; i++) arr[i] = (i * 7 + 3) % 256;
        return arr;
      }
    }
  };
  mockWindow.window = mockWindow;
  mockWindow.document.defaultView = mockWindow;

  const context = vm.createContext(mockWindow);
  vm.runInContext(APP, context);

  // Camera + feed boundaries only.
  context.KandidCameraEngine.initialize = async function () {};
  context.KandidCameraEngine.stop = function () {};
  context.KandidCameraEngine.awaitPendingAudio = async function () {};
  context.openCameraStudio = async function () {};
  context.closeCameraStudio = function () {};
  context.selectSubTab = function () {};
  context.loadFeedMoments = async function () {};
  context.loadCampusScreen = async function () {};
  context.loadYouScreen = async function () {};
  context.markDailyAlertCompleted = function () {};
  context.openMomentClusterModal = function () {};

  const harness = {
    context,
    publishBtn,
    getEl,
    requests: [],
    idsDuringRequest: [],
    toasts: [],
    closeReviewCalls: 0,
    nextResponse: { success: true, post: { id: 'post_test' } },
    audioDeferred: null
  };

  context.apiRequest = async function (url, options) {
    // Snapshot the id exactly as the request sees it, before success clears it.
    harness.idsDuringRequest.push(context.state.publishClientPostId);
    harness.requests.push({ url, options });
    if (typeof harness.nextResponse === 'function') return harness.nextResponse(url, options);
    return harness.nextResponse;
  };
  context.showToast = function (msg) { harness.toasts.push(String(msg)); };
  context.closeMomentReview = function () { harness.closeReviewCalls++; };
  context.markDailyAlertCompleted = function () {};

  return harness;
}

function primeCapture(h) {
  h.context.state.capturedMomentData = {
    mainImg: 'data:image/jpeg;base64,AAA',
    pipImg: 'data:image/jpeg;base64,BBB',
    audioData: ''
  };
  h.context.state.reviewCameraContext = null;
  h.context.state.cameraContext = { mode: 'NORMAL', clusterId: null };
  h.context.state.reviewDestinationMode = 'personal';
  h.getEl('reviewCaptionInput').value = 'Test caption';
  h.publishBtn.innerHTML = 'PUBLISH';
}

(async function main() {
  const h = makeContext();

  // ---------------------------------------------------------------- 1
  primeCapture(h);
  let resolveAudio;
  h.context.KandidCameraEngine.awaitPendingAudio = function () {
    return new Promise(res => { resolveAudio = res; });
  };
  const p1 = h.context.publishCapturedMoment();
  const p2 = h.context.publishCapturedMoment(); // taps while audio is still pending
  check('second tap is ignored while a publish is in flight', h.context.state.publishInFlight === true);
  check('publish button is disabled before the audio wait resolves', h.publishBtn.disabled === true);
  resolveAudio();
  await Promise.all([p1, p2]);
  // Only the first publish waits on audio; later scenarios must not reuse the
  // never-resolving stub (it would hang the suite silently).
  h.context.KandidCameraEngine.awaitPendingAudio = async function () {};
  check('double tap produces exactly one network request', h.requests.length === 1, 'requests=' + h.requests.length);

  // ---------------------------------------------------------------- 2
  const firstPayload = JSON.parse(h.requests[0].options.body);
  check('publish payload carries client_post_id', typeof firstPayload.client_post_id === 'string' && firstPayload.client_post_id.length >= 8, firstPayload.client_post_id);
  check(
    'client_post_id matches the capture-scoped state at request time',
    firstPayload.client_post_id === h.idsDuringRequest[0] && /^[A-Za-z0-9_-]{8,64}$/.test(firstPayload.client_post_id),
    firstPayload.client_post_id + ' vs ' + h.idsDuringRequest[0]
  );
  check('publish sends the publish-scoped timeout', h.requests[0].options._timeout === h.context.KANDID_PUBLISH_TIMEOUT_MS, h.requests[0].options._timeout);
  check('other api calls keep their own timeout (12000 default)', h.context.KANDID_PUBLISH_TIMEOUT_MS === 120000);
  check('successful publish keeps the key (not retired prematurely)', h.context.state.publishClientPostId === firstPayload.client_post_id, h.context.state.publishClientPostId);
  check('successful publish sets the completion lock', h.context.state.publishCompleted === true);
  check('successful publish closed the review', h.closeReviewCalls === 1);
  check('button restored after success', h.publishBtn.disabled === false && h.publishBtn.innerHTML !== '');

  // A tap that lands after the success response but before the screen is gone
  // must not mint a new key or post the capture twice.
  const requestsAfterSuccess = h.requests.length;
  await h.context.publishCapturedMoment();
  check('second tap after confirmed success sends no request', h.requests.length === requestsAfterSuccess, 'requests=' + h.requests.length);
  check('second tap after success mints no new id', h.context.state.publishClientPostId === firstPayload.client_post_id, h.context.state.publishClientPostId);
  check('the completion lock survives that tap', h.context.state.publishCompleted === true);

  // A genuinely new capture releases the lock and gets its own key.
  h.context.kandidStartPublishIntent();
  const nextCaptureId = h.context.state.publishClientPostId;
  check(
    'a new capture unlocks publishing and mints a fresh id',
    h.context.state.publishCompleted === false && nextCaptureId !== firstPayload.client_post_id && nextCaptureId.length >= 8,
    nextCaptureId
  );
  primeCapture(h);
  h.nextResponse = { success: true, post: { id: 'post_next' } };
  await h.context.publishCapturedMoment();
  check(
    'the next capture publishes with its own key',
    JSON.parse(h.requests[h.requests.length - 1].options.body).client_post_id === nextCaptureId
  );

  // Navigating away and back: the old review is gone and the review screen now
  // holds a brand-new captured-moment object, with no explicit start-intent call.
  // Publishing must mint a fresh key and send exactly one request -- never reuse
  // or replay the retired key.
  primeCapture(h);
  h.nextResponse = { success: true, post: { id: 'post_nav' } };
  const navRequestsBefore = h.requests.length;
  await h.context.publishCapturedMoment();
  const navPayload = JSON.parse(h.requests[h.requests.length - 1].options.body);
  check(
    'navigation away and back publishes the new capture exactly once',
    h.requests.length === navRequestsBefore + 1,
    'requests=' + h.requests.length
  );
  check(
    'navigation away and back mints a key instead of reusing the retired one',
    navPayload.client_post_id !== nextCaptureId && navPayload.client_post_id !== firstPayload.client_post_id,
    navPayload.client_post_id
  );
  check('the new capture is re-locked after its own success', h.context.state.publishCompleted === true);

  // Navigating away and back must not leak the retired intent into a new capture.
  await h.context.retakeMomentFromReview();
  check('retake/discard clears the lock and the key', h.context.state.publishCompleted === false && h.context.state.publishClientPostId === '', h.context.state.publishClientPostId);
  h.context.kandidStartPublishIntent();
  const afterRetakeId = h.context.state.publishClientPostId;
  check(
    'a capture after retake gets a brand-new id',
    afterRetakeId !== nextCaptureId && afterRetakeId !== firstPayload.client_post_id,
    afterRetakeId
  );

  // ---------------------------------------------------------------- 3
  const h2 = makeContext();
  primeCapture(h2);
  h2.context.state.publishClientPostId = 'capture-id-000001';
  h2.nextResponse = { success: false, error: 'Request timed out', _timeout: true };
  await h2.context.publishCapturedMoment();
  const timeoutToast = h2.toasts[h2.toasts.length - 1] || '';
  check('ambiguous timeout does not claim failure', !/Failed to publish/i.test(timeoutToast), timeoutToast);
  check('ambiguous timeout tells the user retrying is safe', /retrying is safe/i.test(timeoutToast), timeoutToast);
  check('ambiguous timeout keeps the capture data', !!h2.context.state.capturedMomentData);
  check('ambiguous timeout keeps the client id', h2.context.state.publishClientPostId === 'capture-id-000001');
  check('ambiguous timeout does not auto-retry', h2.requests.length === 1, 'requests=' + h2.requests.length);
  check('guard released after ambiguous timeout', h2.context.state.publishInFlight === false);

  // ---------------------------------------------------------------- 4
  h2.nextResponse = { success: true, post: { id: 'post_retry' } };
  await h2.context.publishCapturedMoment();
  const retryPayload = JSON.parse(h2.requests[1].options.body);
  check('retry reuses the same client_post_id', retryPayload.client_post_id === 'capture-id-000001', retryPayload.client_post_id);
  check(
    'confirmed retry keeps its key and locks the intent',
    h2.context.state.publishClientPostId === 'capture-id-000001' && h2.context.state.publishCompleted === true,
    h2.context.state.publishClientPostId
  );

  // ---------------------------------------------------------------- 5
  const idA = h2.context.kandidNewPublishClientId();
  const idB = h2.context.kandidNewPublishClientId();
  check('minted publish ids are unique', idA !== idB, idA + ' / ' + idB);
  primeCapture(h2);
  h2.context.kandidStartPublishIntent();
  const newCaptureId = h2.context.state.publishClientPostId;
  check('a new capture gets a fresh client_post_id', newCaptureId !== 'capture-id-000001' && newCaptureId.length >= 8, newCaptureId);
  check(
    'ensure never remints while the same capture is active',
    h2.context.kandidEnsurePublishClientId() === newCaptureId,
    h2.context.state.publishClientPostId
  );

  // ---------------------------------------------------------------- 6
  const h3 = makeContext();
  h3.context.state.publishClientPostId = 'retake-id-000001';
  await h3.context.retakeMomentFromReview();
  check('retake clears the publish id', h3.context.state.publishClientPostId === '', h3.context.state.publishClientPostId);

  // ---------------------------------------------------------------- 7
  const h4 = makeContext();
  primeCapture(h4);
  h4.nextResponse = () => { throw new Error('boom'); };
  let threw = false;
  try {
    await h4.context.publishCapturedMoment();
  } catch (e) {
    threw = true;
  }
  check('transport exception propagates (no silent success)', threw);
  check('guard released after an exception', h4.context.state.publishInFlight === false);
  check('button restored after an exception', h4.publishBtn.disabled === false);
  h4.nextResponse = { success: true, post: { id: 'post_after_error' } };
  await h4.context.publishCapturedMoment();
  check('a later publish attempt is not blocked by the failed one', h4.requests.length === 2, 'requests=' + h4.requests.length);

  // ---------------------------------------------------------------- 8
  // Real apiRequest: the 12 s feed default must survive for non-publish calls.
  let delays = [];
  const apiWindow = {
    location: { origin: 'http://localhost:8080' },
    addEventListener() {},
    document: { getElementById: () => makeEl(), querySelectorAll: () => [], querySelector: () => null, createElement: () => makeEl(), addEventListener() {} },
    navigator: { userAgent: 'node' },
    localStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
    setTimeout(fn, ms) { delays.push(ms); return delays.length; },
    clearTimeout() {},
    setInterval() { return 1; },
    clearInterval() {},
    console,
    performance: { now: () => Date.now() },
    crypto: { randomUUID: () => 'uuid-api-0001', getRandomValues(a) { return a; } },
    AbortController: class { constructor() { this.signal = { aborted: false }; } abort() { this.signal.aborted = true; } },
    fetch: async () => ({
      status: 200,
      ok: true,
      headers: { get: () => 'application/json; charset=utf-8' },
      json: async () => ({ success: true })
    })
  };
  apiWindow.window = apiWindow;
  apiWindow.document.defaultView = apiWindow;
  const apiCtx = vm.createContext(apiWindow);
  vm.runInContext(APP, apiCtx);
  // app_core.js schedules its own timers while loading; measure only ours.
  delays = [];
  await apiCtx.apiRequest('/api/feed', { method: 'GET' });
  await apiCtx.apiRequest('/api/moments/capture', { method: 'POST', body: '{}', _timeout: 120000 });
  check('apiRequest default timeout stays 12000 ms', delays[0] === 12000, String(delays[0]));
  check('publish-specific timeout is honoured', delays[1] === 120000, String(delays[1]));

  console.log('\n' + passed + ' passed, ' + failed + ' failed');
  if (failed) {
    console.log('Failures:\n - ' + failures.join('\n - '));
  }
  process.exit(failed ? 1 : 0);
})().catch(err => {
  console.error('HARNESS ERROR:', err && err.stack ? err.stack : err);
  process.exit(1);
});
