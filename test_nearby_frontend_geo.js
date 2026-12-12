#!/usr/bin/env node
/*
 * Behavioural tests for the Nearby geographic frontend engine.
 *
 * The real nearby helpers and loadNearbyScreen are sliced out of app_core.js
 * and executed in a minimal DOM sandbox. navigator.geolocation and apiRequest
 * are stubbed so permission outcomes and response ordering are controlled.
 *
 * Run: node test_nearby_frontend_geo.js
 */

const fs = require("fs");
const path = require("path");
const vm = require("vm");

const SRC_APP = fs.readFileSync(path.join(__dirname, "app_core.js"), "utf8");

let failures = 0;
let checks = 0;

function check(name, cond, detail) {
  checks++;
  if (cond) {
    console.log("  PASS " + name);
  } else {
    console.log("  FAIL " + name + (detail ? "  [" + detail + "]" : ""));
    failures++;
  }
}

function sliceBetween(startMarker, endMarker) {
  const start = SRC_APP.indexOf(startMarker);
  if (start < 0) throw new Error("Missing start marker: " + startMarker);
  const end = SRC_APP.indexOf(endMarker, start);
  if (end < 0) throw new Error("Missing end marker: " + endMarker);
  return SRC_APP.slice(start, end + endMarker.length);
}

const NEARBY_BLOCK = sliceBetween(
  "var _nearbyGeoFixCache",
  "window.loadNearbyScreen = loadNearbyScreen;"
);

function makeClassList() {
  const set = new Set();
  return {
    add: function () { for (let i = 0; i < arguments.length; i++) set.add(arguments[i]); },
    remove: function () { for (let i = 0; i < arguments.length; i++) set.delete(arguments[i]); },
    contains: function (c) { return set.has(c); },
  };
}

function makeElement(id) {
  const el = {
    id: id,
    style: {},
    className: "",
    textContent: "",
    value: "",
    dataset: {},
    children: [],
    classList: makeClassList(),
    querySelector: function (sel) {
      if (sel === "p") {
        if (!el._p) el._p = makeElement(id + "-p");
        return el._p;
      }
      return null;
    },
    querySelectorAll: function () { return []; },
    appendChild: function (child) { el.children.push(child); return child; },
  };
  let html = "";
  Object.defineProperty(el, "innerHTML", {
    get: function () { return html; },
    set: function (v) { html = String(v); if (html === "") el.children.length = 0; },
  });
  return el;
}

function makeSandbox(opts) {
  opts = opts || {};
  const byId = new Map();
  const calls = { api: [], apiOptions: [], rendered: [] };
  const document = {
    getElementById: function (id) {
      if (!byId.has(id)) byId.set(id, makeElement(id));
      return byId.get(id);
    },
    createElement: function (tag) { return makeElement(tag); },
    querySelector: function () { return null; },
    querySelectorAll: function () { return []; },
  };

  const sandbox = {
    console: console,
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
    Date: Date,
    Promise: Promise,
    encodeURIComponent: encodeURIComponent,
    JSON: JSON,
    Math: Math,
    Object: Object,
    Array: Array,
    String: String,
    Number: Number,
    isNaN: isNaN,
    document: document,
    localStorage: { getItem: function () { return null; }, setItem: function () {}, removeItem: function () {} },
    state: { activeScreen: "feed", activeCircle: "nearby", feedState: {}, momentCache: {} },
    apiRequest: function (url, options) {
      calls.api.push(url);
      calls.apiOptions.push(options || {});
      return opts.api ? opts.api(url, calls.api.length - 1) : Promise.resolve({ success: true, feed: [] });
    },
    renderFeedCards: function (posts, container, options) {
      calls.rendered.push({ ids: posts.map(function (p) { return p.id; }), circle: options && options.circle });
      return posts;
    },
    _filterNonCommunityFeedPosts: function (moments) { return Array.isArray(moments) ? moments : []; },
    _feedCardSkeletonHtml: function () { return "<skeleton/>"; },
    _feedErrorStateHtml: function () { return "<error/>"; },
    navigator: opts.navigator === undefined ? {} : opts.navigator,
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  return { sandbox: sandbox, calls: calls, byId: byId };
}

function makeNavigator(outcome) {
  return {
    geolocation: {
      getCurrentPosition: function (success, failure) {
        if (outcome === "denied") return failure({ code: 1, message: "denied" });
        if (outcome === "timeout") return failure({ code: 3, message: "timeout" });
        if (outcome === "unavailable") return failure({ code: 2, message: "unavailable" });
        return success({ coords: { latitude: 12.9716, longitude: 77.5946, accuracy: 18 } });
      },
    },
  };
}

function loadNearby(opts) {
  const env = makeSandbox(opts);
  vm.runInContext(NEARBY_BLOCK, env.sandbox);
  env.sandbox.loadNearbyScreen = env.sandbox.window.loadNearbyScreen;
  return env;
}

async function run() {
  console.log("Nearby frontend geographic engine");

  // 1. Permission denied: explicit state, no request.
  {
    const env = loadNearby({ navigator: makeNavigator("denied") });
    await vm.runInContext("loadNearbyScreen()", env.sandbox);
    const loc = env.byId.get("nearbyLocationState");
    check("denied shows the location state", loc && loc.style.display === "flex");
    check("denied asks for permission copy", /Location access is blocked/.test(loc.querySelector("p").textContent));
    check("denied sends no API request", env.calls.api.length === 0, String(env.calls.api.length));
    check("denied hides the empty state", env.byId.get("nearbyEmptyState").style.display === "none");
  }

  // 2. Timeout is distinct from denial.
  {
    const env = loadNearby({ navigator: makeNavigator("timeout") });
    await vm.runInContext("loadNearbyScreen()", env.sandbox);
    const loc = env.byId.get("nearbyLocationState");
    check("timeout state shown", loc && loc.style.display === "flex");
    check("timeout copy is specific", /took too long/.test(loc.querySelector("p").textContent));
    check("timeout sends no API request", env.calls.api.length === 0);
  }

  // 3. Unsupported browser.
  {
    const env = loadNearby({ navigator: {} });
    await vm.runInContext("loadNearbyScreen()", env.sandbox);
    const loc = env.byId.get("nearbyLocationState");
    check("unsupported browsers get a location state", loc && loc.style.display === "flex");
    check("unsupported copy is specific", /does not support location/.test(loc.querySelector("p").textContent));
  }

  // 4. A granted fix produces a geographic request and renders results.
  {
    const env = loadNearby({
      navigator: makeNavigator("granted"),
      api: function () {
        return Promise.resolve({
          success: true,
          nearby_scope: "radius",
          radius_km: 1,
          feed: [{ id: "p_close", location_label: "Bengaluru \u00b7 Within 1 km" }],
        });
      },
    });
    await vm.runInContext("loadNearbyScreen()", env.sandbox);
    const url = env.calls.api[0] || "";
    const callOpts = env.calls.apiOptions[0] || {};
    const sent = callOpts.body || {};
    check("request targets the nearby endpoint", url === "/api/nearby/feed", url);
    check("request URL carries no coordinates", !/[?&](lat|lon|accuracy)=/.test(url), url);
    check("fix is sent as a POST body", callOpts.method === "POST", String(callOpts.method));
    check("body carries latitude", sent.lat === 12.9716, String(sent.lat));
    check("body carries longitude", sent.lon === 77.5946, String(sent.lon));
    check("body carries accuracy", sent.accuracy === 18, String(sent.accuracy));
    check("results rendered once", env.calls.rendered.length === 1, String(env.calls.rendered.length));
    check("results keep the nearby card context", env.calls.rendered[0] && env.calls.rendered[0].circle === "nearby");
    check("location state hidden after success", env.byId.get("nearbyLocationState").style.display === "none");
  }

  // 5. Server-side location_required is surfaced, not rendered as empty content.
  {
    const env = loadNearby({
      navigator: makeNavigator("granted"),
      api: function () {
        return Promise.resolve({ success: true, feed: [], location_required: true, nearby_scope: "location_required" });
      },
    });
    await vm.runInContext("loadNearbyScreen()", env.sandbox);
    const loc = env.byId.get("nearbyLocationState");
    check("location_required shows the location state", loc && loc.style.display === "flex");
    check("location_required renders no cards", env.calls.rendered.length === 0);
  }

  // 6. A stale response cannot overwrite a newer one.
  {
    const pending = [];
    const env = makeSandbox({
      navigator: makeNavigator("granted"),
      api: function () {
        return new Promise(function (resolve) { pending.push(resolve); });
      },
    });
    vm.runInContext(NEARBY_BLOCK, env.sandbox);
    let gen = 0;
    vm.runInContext(
      "var __gen = 0; function _beginFeedAsyncRequest(){ return { gen: ++__gen }; }" +
        "function _isFeedRequestCurrent(ctx){ return ctx.gen === __gen; }",
      env.sandbox
    );

    const tick = function () { return new Promise(function (resolve) { setImmediate(resolve); }); };
    // The first request must already be in flight before the second starts,
    // which is the real stale-response scenario.
    const first = vm.runInContext("loadNearbyScreen()", env.sandbox);
    for (let i = 0; i < 10 && pending.length < 1; i++) await tick();
    const second = vm.runInContext("loadNearbyScreen()", env.sandbox);
    for (let i = 0; i < 10 && pending.length < 2; i++) await tick();
    check("both nearby requests dispatched", pending.length === 2, String(pending.length));
    // Newer request resolves first with the fresh payload.
    pending[1]({ success: true, feed: [{ id: "p_new", location_label: "Bengaluru \u00b7 Within 1 km" }] });
    await second;
    // Older request resolves last with a stale payload.
    pending[0]({ success: true, feed: [{ id: "p_old", location_label: "Bengaluru \u00b7 5-25 km" }] });
    await first;

    const renderedIds = env.calls.rendered.map(function (r) { return r.ids.join(","); });
    check("stale response does not overwrite the newer result", renderedIds.length === 1 && renderedIds[0] === "p_new", renderedIds.join(" | "));
    check("stale response does not clear the active loader", env.byId.get("nearbyMomentsContainer").dataset.nearbyLoading === undefined);
  }

  // 6b. Denied/unavailable/NOT NOW -> granted recovery in the same sandbox restores #nearbyMomentsContainer visibility,
  //     and Load More Nearby paginates using POST body cursor without putting coordinates in the URL.
  {
    let outcome = "denied";
    let pageCalls = 0;
    const env = loadNearby({
      navigator: {
        geolocation: {
          getCurrentPosition: function (success, failure) {
            if (outcome === "denied") return failure({ code: 1, message: "denied" });
            return success({ coords: { latitude: 12.9716, longitude: 77.5946, accuracy: 18 } });
          },
        },
      },
      api: function (url, callIdx) {
        pageCalls++;
        if (pageCalls === 1) {
          return Promise.resolve({
            success: true,
            nearby_scope: "radius",
            radius_km: 1,
            has_more: true,
            next_cursor: "enc2.page1cursor",
            feed: [{ id: "p_rec_1", location_label: "Bengaluru \u00b7 Within 1 km" }],
          });
        }
        return Promise.resolve({
          success: true,
          nearby_scope: "radius",
          radius_km: 1,
          has_more: false,
          next_cursor: "",
          feed: [{ id: "p_rec_2", location_label: "Bengaluru \u00b7 Within 1 km" }],
        });
      },
    });
    await vm.runInContext("loadNearbyScreen()", env.sandbox);
    const cont = env.byId.get("nearbyMomentsContainer");
    check("denied initially hides nearby container", cont && cont.style.display === "none", cont && cont.style.display);
    outcome = "granted";
    await vm.runInContext("loadNearbyScreen()", env.sandbox);
    check("granted recovery restores visible nearby container", cont.style.display === "block", cont.style.display);
    check("recovered nearby renders page 1 cards", env.calls.rendered.length === 1 && env.calls.rendered[0].ids[0] === "p_rec_1");
    await vm.runInContext("loadMoreNearbyMoments()", env.sandbox);
    check("nearby loadMore dispatches cursor via POST body", env.calls.api[1] === "/api/nearby/feed" && env.calls.apiOptions[1].method === "POST" && env.calls.apiOptions[1].body.cursor === "enc2.page1cursor");
    check("nearby loadMore appends page 2 cards", env.calls.rendered.length === 2 && env.calls.rendered[1].ids[0] === "p_rec_2");
  }

  // 7. Static privacy guarantees.
  check("feed cards never render raw coordinates", SRC_APP.indexOf("m.location_coords") === -1);
  check("publish payload can carry a validated fix", /locationCoords:\s*fix\.lat \+ ',' \+ fix\.lon/.test(SRC_APP));
  check("third-party reverse geocoding is not required", SRC_APP.indexOf("bigdatacloud") === -1);
  check("nearby uses location_label when present", /if \(m\.location_label\)/.test(SRC_APP));
  check("no nearby request builds a coordinate URL", SRC_APP.indexOf("circle=nearby&lat=") === -1);
  check("nearby cards render a distance chip", SRC_APP.indexOf("nearby-distance-chip") !== -1);
  check("the distance chip renders only the server label", /nearby-distance-chip[\s\S]{0,400}escapeHtml\(String\(m\.location_label\)\)/.test(SRC_APP));
  check("the distance chip is restricted to the nearby circle", /var isNearbyCard = Boolean\([^)]*explicitCircle === 'nearby'/.test(SRC_APP));

  // 8. Three segmented navigation tabs: FOR YOU, NEARBY, COMMUNITY.
  const SRC_HTML = fs.readFileSync(path.join(__dirname, "index.html"), "utf8");
  const barStart = SRC_HTML.indexOf('id="subTabsBar"');
  if (barStart < 0) throw new Error("Missing subTabsBar");
  const BAR = SRC_HTML.slice(barStart, SRC_HTML.indexOf("</div>", barStart));
  const circleCount = (BAR.match(/data-circle="/g) || []).length;
  check("feed exposes three segmented tabs", circleCount === 3, String(circleCount));
  check("the three tabs are For You, Nearby, and Community", /data-circle="foryou"/.test(BAR) && /data-circle="nearby"/.test(BAR) && /data-circle="campus"/.test(BAR));
  check("tab labels are FOR YOU, NEARBY, COMMUNITY", />FOR YOU</.test(BAR) && />NEARBY</.test(BAR) && />COMMUNITY</.test(BAR));
  check("no separate Community header pill clutters the header", !/id="communityEntryBtn"/.test(SRC_HTML));
  check("the tab bar stays visible while Community is open", !/isCommunityCircle \? 'none' : 'flex'/.test(SRC_APP));

  const communityFn = SRC_APP.slice(SRC_APP.indexOf("function openCommunitySurface"), SRC_APP.indexOf("window.openCommunitySurface"));
  let openedSurface = null;
  vm.runInNewContext(communityFn + "\nopenCommunitySurface();", { selectSubTab: function (c) { openedSurface = c; } });
  check("openCommunitySurface helper routes to the Community tab", openedSurface === "campus", String(openedSurface));

  // 9. End-to-end capture geolocation coordinator & publish payload regressions.
  const CAPTURE_GEO_BLOCK = sliceBetween("state.currentGeoApprox = '';", "// =====================================================================\n// COUNT-FREE COLLECTIVE REACTIONS");
  const CAMERA_ENGINE_SLICE = sliceBetween("const KandidCameraEngine = {", "window.KandidCameraEngine = KandidCameraEngine;").replace(/^const KandidCameraEngine/, "var KandidCameraEngine");
  const OPEN_CAMERA_FN = sliceBetween("// Legacy Adapter Bindings\nasync function openCameraStudio(source, communityId) {", "window.openCameraStudio = openCameraStudio;");
  const NATIVE_CAPTURE_FN = sliceBetween("function handleNativeFileCapture(event) {", "window.handleNativeFileCapture = handleNativeFileCapture;");
  const PUBLISH_FN = sliceBetween("async function publishCapturedMoment() {", "window.publishCapturedMoment = publishCapturedMoment;");
  const LOGOUT_FN = sliceBetween("function logoutUser() {", "window.logoutUser = logoutUser;");

  function makeCaptureEnv(opts) {
    opts = opts || {};
    const byId = new Map();
    const calls = { geoRequests: [], geoOptions: [], publishPayloads: [], toasts: [], warns: [] };
    const document = {
      getElementById: function (id) {
        if (!byId.has(id)) byId.set(id, makeElement(id));
        return byId.get(id);
      },
      createElement: function (tag) { return makeElement(tag); },
      querySelector: function (sel) {
        if (sel === 'button[onclick="publishCapturedMoment()"]') return document.getElementById("publishBtn");
        return null;
      },
      querySelectorAll: function () { return []; },
      addEventListener: function () {},
    };

    const fakeTimers = [];
    let timerId = 1;
    const setTimeoutFn = opts.manualTimers
      ? function (fn, ms) {
          const rec = { id: timerId++, fn: fn, ms: ms, cleared: false };
          fakeTimers.push(rec);
          return rec.id;
        }
      : setTimeout;
    const clearTimeoutFn = opts.manualTimers
      ? function (id) {
          const found = fakeTimers.find(function (t) { return t.id === id; });
          if (found) found.cleared = true;
        }
      : clearTimeout;

    const navigatorObj = opts.unsupported
      ? {}
      : {
          geolocation: {
            getCurrentPosition: function (success, failure, options) {
              calls.geoOptions.push(options || {});
              const req = {
                index: calls.geoRequests.length,
                success: success,
                failure: failure,
              };
              calls.geoRequests.push(req);
              if (typeof opts.onGetCurrentPosition === "function") {
                opts.onGetCurrentPosition(req, calls);
              }
            },
          },
        };

    const sandbox = {
      console: {
        log: function () {},
        warn: function () { calls.warns.push(Array.prototype.slice.call(arguments).join(" ")); },
        error: console.error,
      },
      setTimeout: setTimeoutFn,
      clearTimeout: clearTimeoutFn,
      setInterval: function () { return 1; },
      clearInterval: function () {},
      Date: Date,
      Promise: Promise,
      JSON: JSON,
      Math: Math,
      Object: Object,
      Array: Array,
      String: String,
      Number: Number,
      Boolean: Boolean,
      isFinite: isFinite,
      isNaN: isNaN,
      document: document,
      navigator: navigatorObj,
      localStorage: { getItem: function () { return null; }, setItem: function () {}, removeItem: function () {} },
      location: { reload: function () {} },
      clearChatCachesForUser: function () {},
      cameraModalHideTimer: null,
      FileReader: function () {
        this.onload = null;
        this.readAsDataURL = function () {
          if (this.onload) this.onload({ target: { result: "data:image/jpeg;base64,NATIVE" } });
        };
      },
      state: {
        activeScreen: "feed",
        activeCircle: "foryou",
        cameraContext: { mode: "NORMAL", clusterId: null, clusterName: null, communityId: null, source: "feed" },
        reviewDestinationMode: "personal",
        reviewJoinedCommunities: [],
        capturedMomentData: { mainImg: "data:image/jpeg;base64,MAIN", pipImg: "data:image/jpeg;base64,PIP", audioData: "" },
        currentUser: { id: "u_1", campus: "Delhi", location_city: "Bengaluru" },
        feedState: {},
        momentCache: {},
        _feedSessionEpoch: 0,
      },
      showToast: function (msg) { calls.toasts.push(String(msg || "")); },
      markDailyAlertCompleted: function () {},
      closeMomentReview: function () {},
      loadFeedMoments: async function () {},
      loadCampusScreen: async function () {},
      loadYouScreen: async function () {},
      stopHardwareCameraStreams: function () {},
      closeCameraStudio: function () {},
      openMomentReview: function () {},
      getReviewSelectedCommunity: function () { return null; },
      _getFeedSessionEpoch: function () { return sandbox.state._feedSessionEpoch || 0; },
      _getActiveAuthTokenValue: function () { return "tok_test"; },
      apiRequest: async function (url, reqOpts) {
        if (url === "/api/moments/capture") {
          const parsed = typeof reqOpts.body === "string" ? JSON.parse(reqOpts.body) : reqOpts.body;
          calls.publishPayloads.push(parsed);
          return { success: true, post: { id: "p_cap_" + calls.publishPayloads.length } };
        }
        return { success: true };
      },
    };
    sandbox.window = sandbox;
    sandbox.globalThis = sandbox;
    vm.createContext(sandbox);
    vm.runInContext(
      CAPTURE_GEO_BLOCK + "\n" + CAMERA_ENGINE_SLICE + "\n" + OPEN_CAMERA_FN + "\n" + NATIVE_CAPTURE_FN + "\n" + PUBLISH_FN + "\n" + LOGOUT_FN,
      sandbox
    );
    sandbox.KandidCameraEngine.startMainPreview = async function () { return true; };
    sandbox.KandidCameraEngine.discoverHardwareDevices = async function () {};
    return {
      sandbox: sandbox,
      calls: calls,
      byId: byId,
      fireTimers: function (minMs) {
        for (const t of fakeTimers.slice()) {
          if (!t.cleared && (minMs === undefined || t.ms >= minMs)) {
            t.cleared = true;
            t.fn();
          }
        }
      },
    };
  }

  // 9.1 GPS success before camera opens preserves valid coordinates on publish.
  {
    const env = makeCaptureEnv({
      onGetCurrentPosition: function (req) {
        req.success({ coords: { latitude: 12.9716, longitude: 77.5946, accuracy: 14 } });
      },
    });
    await env.sandbox.captureCurrentGeoLocation();
    await env.sandbox.openCameraStudio();
    await env.sandbox.publishCapturedMoment();
    const sent = env.calls.publishPayloads[0] || {};
    check("9.1 pre-camera GPS success sends locationCoords", sent.locationCoords === "12.9716,77.5946", sent.locationCoords);
    check("9.1 pre-camera GPS success sends locationAccuracy", sent.locationAccuracy === 14, String(sent.locationAccuracy));
    check("9.1 status is ready", env.sandbox.state.currentGeoStatus === "ready", env.sandbox.state.currentGeoStatus);
  }

  // 9.2 GPS success while camera is open carries coordinates into publish payload.
  {
    const env = makeCaptureEnv({
      onGetCurrentPosition: function (req) {
        setTimeout(function () {
          req.success({ coords: { latitude: 12.975, longitude: 77.601, accuracy: 22 } });
        }, 15);
      },
    });
    await env.sandbox.openCameraStudio();
    await new Promise(function (r) { setTimeout(r, 35); });
    await env.sandbox.publishCapturedMoment();
    const sent = env.calls.publishPayloads[0] || {};
    check("9.2 in-camera GPS success attaches locationCoords", sent.locationCoords === "12.975,77.601", sent.locationCoords);
    check("9.2 in-camera GPS success attaches locationAccuracy", sent.locationAccuracy === 22, String(sent.locationAccuracy));
  }

  // 9.3 Publish tapped while camera-open GPS request is still pending awaits the same request.
  {
    const env = makeCaptureEnv({ manualTimers: true });
    await env.sandbox.openCameraStudio();
    check("9.3 camera open starts one pending geo request", env.calls.geoRequests.length === 1);
    check("9.3 coordinates still null while pending", env.sandbox.state.currentGeoCoords === null);
    let publishDone = false;
    const pubPromise = env.sandbox.publishCapturedMoment().then(function () { publishDone = true; });
    await new Promise(function (r) { setImmediate(r); });
    check("9.3 publish waits rather than spawning a second GPS call", env.calls.geoRequests.length === 1 && !publishDone);
    env.calls.geoRequests[0].success({ coords: { latitude: 12.9811, longitude: 77.6122, accuracy: 9 } });
    await pubPromise;
    const sent = env.calls.publishPayloads[0] || {};
    check("9.3 pending request resolved before publish POST", env.calls.publishPayloads.length === 1);
    check("9.3 publish receives pending request coords", sent.locationCoords === "12.9811,77.6122", sent.locationCoords);
    check("9.3 publish receives pending request accuracy", sent.locationAccuracy === 9, String(sent.locationAccuracy));
  }

  // 9.4 GPS permission denied clears stale cache, publishes photo safely, and surfaces failure.
  {
    const env = makeCaptureEnv({
      onGetCurrentPosition: function (req) {
        req.failure({ code: 1, message: "User denied Geolocation" });
      },
    });
    env.sandbox.state.currentGeoCoords = { lat: 12.9, lon: 77.5, accuracy: 10, at: Date.now() };
    await env.sandbox.captureCurrentGeoLocation();
    check("9.4 denied clears cached coordinates", env.sandbox.state.currentGeoCoords === null);
    check("9.4 denied sets explicit status", env.sandbox.state.currentGeoStatus === "denied");
    env.sandbox.state.currentGeoApprox = "Bengaluru";
    await env.sandbox.publishCapturedMoment();
    const sent = env.calls.publishPayloads[0] || {};
    const lastToast = env.calls.toasts[env.calls.toasts.length - 1] || "";
    check("9.4 photo publishes without coordinates on denial", env.calls.publishPayloads.length === 1 && sent.locationCoords === undefined && sent.locationAccuracy === undefined);
    check("9.4 city label never produces fabricated coords", sent.locationCity === "Near Bengaluru" && !("locationCoords" in sent));
    check("9.4 explicit denial reason shown in publish toast", /permission denied/.test(lastToast), lastToast);
    check("9.4 explicit warning logged without coords", env.calls.warns.some(function (w) { return /status=denied/.test(w) && !/12\.9/.test(w); }));
  }

  // 9.5 GPS timeout via watchdog settles publish safely and stale timeout never clobbers a newer fix.
  {
    const env = makeCaptureEnv({ manualTimers: true });
    const pTimeout = env.sandbox.publishCapturedMoment();
    await new Promise(function (r) { setImmediate(r); });
    check("9.5 publish launches GPS attempt when none active", env.calls.geoRequests.length === 1);
    env.fireTimers(8000);
    await pTimeout;
    const sent = env.calls.publishPayloads[0] || {};
    const lastToast = env.calls.toasts[env.calls.toasts.length - 1] || "";
    check("9.5 watchdog timeout allows photo publish to finish", env.calls.publishPayloads.length === 1);
    check("9.5 timeout sends no coords", sent.locationCoords === undefined && env.sandbox.state.currentGeoStatus === "timeout");
    check("9.5 explicit timeout feedback surfaced", /timed out/.test(lastToast), lastToast);

    // Stale timeout from older sequence must NOT overwrite newer valid fix.
    const raceEnv = makeCaptureEnv({ manualTimers: true });
    const req1Promise = raceEnv.sandbox.captureCurrentGeoLocation();
    const staleReq = raceEnv.calls.geoRequests[0];
    // Simulate a newer session/attempt completing before req1 fails
    raceEnv.sandbox.state._geoInFlightPromise = null;
    const req2Promise = raceEnv.sandbox.captureCurrentGeoLocation();
    const freshReq = raceEnv.calls.geoRequests[1];
    freshReq.success({ coords: { latitude: 12.99, longitude: 77.66, accuracy: 11 } });
    await req2Promise;
    staleReq.failure({ code: 3, message: "late timeout" });
    await req1Promise;
    check("9.5 stale timeout does not wipe newer valid fix", raceEnv.sandbox.state.currentGeoCoords && raceEnv.sandbox.state.currentGeoCoords.lat === 12.99);
    check("9.5 stale timeout does not overwrite ready status", raceEnv.sandbox.state.currentGeoStatus === "ready");
  }

  // 9.6 Client-side invalid coordinates never enter payload or get fabricated.
  for (const badCoord of [
    { latitude: NaN, longitude: 77.59, accuracy: 10 },
    { latitude: 999, longitude: 77.59, accuracy: 10 },
    { latitude: 12.97, longitude: -999, accuracy: 10 },
  ]) {
    const env = makeCaptureEnv({
      onGetCurrentPosition: function (req) {
        req.success({ coords: badCoord });
      },
    });
    await env.sandbox.captureCurrentGeoLocation();
    await env.sandbox.publishCapturedMoment();
    const sent = env.calls.publishPayloads[0] || {};
    check("9.6 invalid browser coord rejected cleanly (" + String(badCoord.latitude) + "," + String(badCoord.longitude) + ")",
      env.sandbox.state.currentGeoCoords === null &&
      env.sandbox.state.currentGeoStatus === "invalid_coords" &&
      env.calls.publishPayloads.length === 1 &&
      sent.locationCoords === undefined);
  }

  // 9.7 Client-side invalid/coarse accuracy (>5000m, negative, NaN) does not poison upload.
  for (const badAcc of [-1, 5001, 15000, NaN]) {
    const env = makeCaptureEnv({
      onGetCurrentPosition: function (req) {
        req.success({ coords: { latitude: 12.9716, longitude: 77.5946, accuracy: badAcc } });
      },
    });
    await env.sandbox.captureCurrentGeoLocation();
    await env.sandbox.publishCapturedMoment();
    const sent = env.calls.publishPayloads[0] || {};
    const lastToast = env.calls.toasts[env.calls.toasts.length - 1] || "";
    check("9.7 invalid accuracy (" + String(badAcc) + ") rejected cleanly & publish succeeds",
      env.sandbox.state.currentGeoCoords === null &&
      env.sandbox.state.currentGeoStatus === "invalid_accuracy" &&
      env.calls.publishPayloads.length === 1 &&
      sent.locationCoords === undefined &&
      /accuracy >5km/.test(lastToast));
  }

  // 9.8 Simultaneous GPS requests deduplicate to one call; logout invalidates in-flight callback; native file capture warms GPS.
  {
    const env = makeCaptureEnv({ manualTimers: true });
    const p1 = env.sandbox.captureCurrentGeoLocation();
    const p2 = env.sandbox.captureCurrentGeoLocation();
    const p3 = env.sandbox._awaitPublishGeoFix();
    check("9.8 concurrent callers share single getCurrentPosition request", env.calls.geoRequests.length === 1);
    env.calls.geoRequests[0].success({ coords: { latitude: 12.96, longitude: 77.58, accuracy: 16 } });
    const res = await Promise.all([p1, p2, p3]);
    check("9.8 all concurrent callers resolve true", res[0] === true && res[1] === true && res[2] === true);

    // Cross-session race: pending geo callback resolves AFTER logoutUser()
    const envLogout = makeCaptureEnv({ manualTimers: true });
    const pendingBeforeLogout = envLogout.sandbox.captureCurrentGeoLocation();
    envLogout.sandbox.logoutUser();
    envLogout.calls.geoRequests[0].success({ coords: { latitude: 12.95, longitude: 77.55, accuracy: 10 } });
    const okAfterLogout = await pendingBeforeLogout;
    check("9.8 pre-logout geo ignored after logoutUser", okAfterLogout === false && envLogout.sandbox.state.currentGeoCoords === null);

    // Native file capture warms GPS
    const envNative = makeCaptureEnv({
      onGetCurrentPosition: function (req) {
        req.success({ coords: { latitude: 12.94, longitude: 77.54, accuracy: 12 } });
      },
    });
    envNative.sandbox.handleNativeFileCapture({ target: { files: [{ name: "cam.jpg" }] } });
    check("9.8 handleNativeFileCapture invokes geolocation acquisition", envNative.calls.geoRequests.length === 1);
  }

  // 9.9 Unsupported browser publishes safely with explicit reason and no fabricated coords.
  {
    const env = makeCaptureEnv({ unsupported: true });
    env.sandbox.state.currentGeoApprox = "Mumbai";
    await env.sandbox.openCameraStudio();
    await env.sandbox.publishCapturedMoment();
    const sent = env.calls.publishPayloads[0] || {};
    const lastToast = env.calls.toasts[env.calls.toasts.length - 1] || "";
    check("9.9 unsupported navigator.geolocation publishes without coords",
      env.calls.publishPayloads.length === 1 &&
      sent.locationCoords === undefined &&
      sent.locationAccuracy === undefined &&
      sent.locationCity === "Near Mumbai" &&
      env.sandbox.state.currentGeoStatus === "unsupported" &&
      /unsupported/.test(lastToast));
  }

  // 9.10 Synchronous denial/timeout/unavailable allows subsequent retry & camera reopen recovery,
  //      and expired TTL triggers fresh acquisition or clean timeout without leaking in-flight Promise.
  {
    for (const syncErr of [
      { code: 1, name: "denial" },
      { code: 3, name: "timeout" },
      { code: 2, name: "unavailable" },
    ]) {
      let allowFix = false;
      const env = makeCaptureEnv({
        onGetCurrentPosition: function (req) {
          if (!allowFix) {
            req.failure({ code: syncErr.code, message: syncErr.name });
          } else {
            req.success({ coords: { latitude: 12.9719, longitude: 77.5949, accuracy: 15 } });
          }
        },
      });
      await env.sandbox.openCameraStudio();
      check("9.10a sync " + syncErr.name + " clears _geoInFlightPromise", env.sandbox.state._geoInFlightPromise === null);
      allowFix = true;
      await env.sandbox.publishCapturedMoment();
      const sent = env.calls.publishPayloads[0] || {};
      check("9.10a sync " + syncErr.name + " recovers on publish retry (" + env.calls.geoRequests.length + " calls)",
        env.calls.geoRequests.length === 2 && sent.locationCoords === "12.9719,77.5949" && env.sandbox.state.currentGeoStatus === "ready",
        String(sent.locationCoords) + " calls=" + env.calls.geoRequests.length);
    }

    // Reopen camera after earlier failure recovers cleanly and updates coords
    let phase = "fail";
    const envReopen = makeCaptureEnv({
      onGetCurrentPosition: function (req) {
        if (phase === "fail") {
          req.failure({ code: 3, message: "sync timeout" });
        } else {
          req.success({ coords: { latitude: 12.9822, longitude: 77.6022, accuracy: 12 } });
        }
      },
    });
    await envReopen.sandbox.openCameraStudio();
    check("9.10b first open leaves null coords & clears inFlight", envReopen.sandbox.state.currentGeoCoords === null && envReopen.sandbox.state._geoInFlightPromise === null);
    envReopen.sandbox.KandidCameraEngine.stop();
    phase = "succeed";
    await envReopen.sandbox.openCameraStudio();
    await envReopen.sandbox.publishCapturedMoment();
    check("9.10b reopen acquires coordinates and publishes them",
      envReopen.calls.geoRequests.length === 2 &&
      envReopen.calls.publishPayloads[0] &&
      envReopen.calls.publishPayloads[0].locationCoords === "12.9822,77.6022");

    // Expired synchronous fix triggers fresh acquisition after TTL expiry
    let stepIdx = 0;
    const envTtl = makeCaptureEnv({
      onGetCurrentPosition: function (req) {
        stepIdx++;
        if (stepIdx === 1) {
          req.success({ coords: { latitude: 12.91, longitude: 77.51, accuracy: 20 } });
        } else {
          req.success({ coords: { latitude: 12.995, longitude: 77.615, accuracy: 11 } });
        }
      },
    });
    await envTtl.sandbox.captureCurrentGeoLocation();
    check("9.10c sync success clears _geoInFlightPromise", envTtl.sandbox.state._geoInFlightPromise === null);
    envTtl.sandbox.state.currentGeoCoords.at = Date.now() - 350000;
    await envTtl.sandbox.publishCapturedMoment();
    const sentTtl = envTtl.calls.publishPayloads[0] || {};
    check("9.10c expired cached fix reacquires fresh coordinates",
      envTtl.calls.geoRequests.length === 2 && sentTtl.locationCoords === "12.995,77.615",
      String(sentTtl.locationCoords));

    // Expired cached fix followed by hung request clears expired coords and sets timeout status
    const envExpiredHang = makeCaptureEnv({ manualTimers: true });
    envExpiredHang.sandbox.state.currentGeoCoords = { lat: 12.9, lon: 77.5, accuracy: 10, at: Date.now() - 350000 };
    envExpiredHang.sandbox.state.currentGeoStatus = "ready";
    const hungPub = envExpiredHang.sandbox.publishCapturedMoment();
    await new Promise(function (r) { setImmediate(r); });
    envExpiredHang.fireTimers(8000);
    await hungPub;
    const sentHung = envExpiredHang.calls.publishPayloads[0] || {};
    check("9.10d expired hung publish clears stale coords and marks timeout",
      envExpiredHang.sandbox.state.currentGeoCoords === null &&
      envExpiredHang.sandbox.state.currentGeoStatus === "timeout" &&
      sentHung.locationCoords === undefined &&
      /timed out/.test(envExpiredHang.calls.toasts[envExpiredHang.calls.toasts.length - 1] || ""));

    // Stale late success from an earlier seq must NOT overwrite a newer valid fix
    const envStaleSuccess = makeCaptureEnv({ manualTimers: true });
    const reqOldP = envStaleSuccess.sandbox.captureCurrentGeoLocation();
    const oldReq = envStaleSuccess.calls.geoRequests[0];
    envStaleSuccess.sandbox.state._geoInFlightPromise = null;
    const reqNewP = envStaleSuccess.sandbox.captureCurrentGeoLocation();
    const newReq = envStaleSuccess.calls.geoRequests[1];
    newReq.success({ coords: { latitude: 13.01, longitude: 77.71, accuracy: 10 } });
    await reqNewP;
    oldReq.success({ coords: { latitude: 12.01, longitude: 76.01, accuracy: 30 } });
    await reqOldP;
    check("9.10e stale late success cannot overwrite newer valid fix",
      envStaleSuccess.sandbox.state.currentGeoCoords && envStaleSuccess.sandbox.state.currentGeoCoords.lat === 13.01);
  }

  // 9.11 Duplicate publish prevented while awaiting pending GPS, and button state always restored.
  {
    const env = makeCaptureEnv({ manualTimers: true });
    const pubBtn = env.sandbox.document.getElementById("publishBtn");
    pubBtn.disabled = false;
    pubBtn.innerHTML = "SHARE MOMENT";
    await env.sandbox.openCameraStudio();

    const pFirst = env.sandbox.publishCapturedMoment();
    await new Promise(function (r) { setImmediate(r); });
    check("9.11 pubBtn disabled immediately while awaiting GPS", pubBtn.disabled === true && /PUBLISHING/.test(pubBtn.innerHTML));
    const pSecond = env.sandbox.publishCapturedMoment();
    env.calls.geoRequests[0].success({ coords: { latitude: 12.976, longitude: 77.596, accuracy: 14 } });
    await Promise.all([pFirst, pSecond]);
    check("9.11 duplicate publish prevented during GPS await", env.calls.publishPayloads.length === 1);
    check("9.11 pubBtn restored after success", pubBtn.disabled === false && pubBtn.innerHTML === "SHARE MOMENT");

    // Verify button state restored on failed POST /api/moments/capture too
    const envErr = makeCaptureEnv({
      onGetCurrentPosition: function (req) {
        req.success({ coords: { latitude: 12.977, longitude: 77.597, accuracy: 14 } });
      },
    });
    const errBtn = envErr.sandbox.document.getElementById("publishBtn");
    errBtn.disabled = false;
    errBtn.innerHTML = "SHARE MOMENT";
    envErr.sandbox.apiRequest = async function () {
      throw new Error("network boom");
    };
    let threw = false;
    try {
      await envErr.sandbox.publishCapturedMoment();
    } catch (e) {
      threw = true;
    }
    check("9.11 pubBtn & in-flight flag restored even on request error",
      threw === true && errBtn.disabled === false && errBtn.innerHTML === "SHARE MOMENT" && envErr.sandbox.state._publishMomentInFlight === false);
  }

  console.log("\n" + (failures === 0 ? "OK" : "FAILED") + " - " + checks + " checks, " + failures + " failure(s)");
  process.exit(failures === 0 ? 0 : 1);
}

run().catch(function (err) {
  console.error("Suite crashed:", err && err.stack ? err.stack : err);
  process.exit(1);
});
