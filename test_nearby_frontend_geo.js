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

  // 8. Exactly two feed tabs; Community keeps its own separate surface.
  const SRC_HTML = fs.readFileSync(path.join(__dirname, "index.html"), "utf8");
  const barStart = SRC_HTML.indexOf('id="subTabsBar"');
  if (barStart < 0) throw new Error("Missing subTabsBar");
  const BAR = SRC_HTML.slice(barStart, SRC_HTML.indexOf("</div>", barStart));
  const circleCount = (BAR.match(/data-circle="/g) || []).length;
  check("feed exposes exactly two tabs", circleCount === 2, String(circleCount));
  check("the two tabs are For You and Nearby", /data-circle="foryou"/.test(BAR) && /data-circle="nearby"/.test(BAR));
  check("no Community feed tab exists", !/data-circle="(campus|community)"/.test(BAR));
  check("Community word is absent from the tab bar", !/>COMMUNITY</.test(BAR));
  check("Community has its own header entry", /id="communityEntryBtn"/.test(SRC_HTML) && /openCommunitySurface\(\)/.test(SRC_HTML));
  check("the tab bar is hidden while the community surface is open", /isCommunityCircle \? 'none' : 'flex'/.test(SRC_APP));

  const communityFn = SRC_APP.slice(SRC_APP.indexOf("function openCommunitySurface"), SRC_APP.indexOf("window.openCommunitySurface"));
  let openedSurface = null;
  vm.runInNewContext(communityFn + "\nopenCommunitySurface();", { selectSubTab: function (c) { openedSurface = c; } });
  check("Community entry opens the community surface", openedSurface === "campus", String(openedSurface));

  console.log("\n" + (failures === 0 ? "OK" : "FAILED") + " - " + checks + " checks, " + failures + " failure(s)");
  process.exit(failures === 0 ? 0 : 1);
}

run().catch(function (err) {
  console.error("Suite crashed:", err && err.stack ? err.stack : err);
  process.exit(1);
});
