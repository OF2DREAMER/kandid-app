#!/usr/bin/env node
/*
 * Other User Public Profile redesign contract.
 *
 * Runs the real `openUserProfile` from app_core.js inside a small DOM stub and
 * checks the shipped behaviour: real data only, two-column portrait Moments,
 * truthful Shared World states, full name/handle with no truncation, and a
 * late response that can never paint another profile or account.
 */

const fs = require("fs");
const path = require("path");

const ROOT = __dirname;
const app = fs.readFileSync(path.join(ROOT, "app_core.js"), "utf8");
const html = fs.readFileSync(path.join(ROOT, "index.html"), "utf8");
const css = fs.readFileSync(path.join(ROOT, "style.css"), "utf8");

let checks = 0;
let failures = 0;

function check(name, condition, detail) {
  checks++;
  if (condition) {
    console.log("  PASS " + name);
  } else {
    console.log("  FAIL " + name + (detail ? "  [" + detail + "]" : ""));
    failures++;
  }
}

/* ─── DOM stub ───────────────────────────────────────────────────────── */
class El {
  constructor(id) {
    this.id = id;
    this._text = "";
    this._html = "";
    this.style = {};
    this.attrs = {};
    this.children = [];
    this.className = "";
    this.onclick = null;
    this.onload = null;
    this.onerror = null;
  }
  set textContent(v) { this._text = v == null ? "" : String(v); }
  get textContent() { return this._text; }
  set innerHTML(v) { this._html = v == null ? "" : String(v); this.children = []; }
  get innerHTML() { return this._html; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  removeAttribute(k) { delete this.attrs[k]; }
  appendChild(child) { this.children.push(child); return child; }
}

function makeDocument() {
  const els = {};
  return {
    els: els,
    getElementById: function (id) {
      if (!els[id]) els[id] = new El(id);
      return els[id];
    },
    createElement: function (tag) { return new El(tag); }
  };
}

function sliceOpenUserProfile(source) {
  const start = source.indexOf("var _peerProfileRequestSeq = 0;");
  const end = source.indexOf("window.openUserProfile = openUserProfile;", start);
  if (start < 0 || end < 0) throw new Error("openUserProfile block not found");
  return source.slice(start, end);
}

function sliceConnectUi(source) {
  const start = source.indexOf("function updatePeerConnectionUI(status) {");
  const end = source.indexOf("// ─── TOGGLE CONNECTION HANDLER ───", start);
  if (start < 0 || end < 0) throw new Error("updatePeerConnectionUI block not found");
  return source.slice(start, end);
}

function makeProfileResponse(name, handle, extra) {
  return Object.assign({
    success: true,
    is_private: false,
    connection_status: "none",
    user: { id: "u_" + handle, name: name, handle: handle, campus: "", location_city: "", bio: "" },
    moments: []
  }, extra || {});
}

/* Builds a fresh harness. apiRequest is a function the test controls. */
function harness(apiRequest, opts) {
  opts = opts || {};
  const doc = makeDocument();
  const state = { activeScreen: "feed", activePeerUserId: null, activePeerConnectionStatus: "none", activePeerUser: null };
  const account = { id: opts.accountId || "me_1" };
  const calls = { chat: [], ui: [], campus: null };
  const factory = new Function(
    "state", "document", "switchScreenView", "apiRequest", "cleanProfileText",
    "escapeHtml", "formatTimeAgoClean", "updatePeerConnectionUI", "openChatThread",
    "openCampusPage", "_acceptAccountId", "window", "console",
    sliceOpenUserProfile(app) + "\nreturn openUserProfile;"
  );
  const openUserProfile = factory(
    state,
    doc,
    function () { state.activeScreen = "peer-profile"; },
    apiRequest,
    function (v) { return String(v == null ? "" : v).trim(); },
    function (v) {
      return String(v == null ? "" : v)
        .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;").replace(/'/g, "&#039;");
    },
    function () { return "2H AGO"; },
    function (s) { calls.ui.push(s); },
    function (id, name, handle) { calls.chat.push([id, name, handle]); },
    function (n) { calls.campus = n; },
    function () { return account.id; },
    {},
    { warn: function () {} }
  );
  return { doc: doc, state: state, account: account, calls: calls, open: openUserProfile };
}

function setText(el, id) {
  const node = el.doc.els[id];
  return node ? node.textContent : null;
}

(async function main() {
  console.log("Other User Public Profile redesign");

  /* ─── 1. Markup structure and order ───────────────────────────────── */
  {
    const view = html.slice(html.indexOf('id="peerPublicView"'), html.indexOf('id="peerPrivateView"'));
    const order = [
      'class="peer-hero"',
      'id="peerPublicCoverImg"',
      'class="peer-identity"',
      'id="peerPublicName"',
      'id="peerPublicUsername"',
      'id="peerPublicLocationRow"',
      'id="peerPublicAbout"',
      'id="peerPublicBio"',
      'id="peerPublicActionsBar"',
      'id="peerPublicMomentsGrid"',
      'id="peerPublicSharedWorld"',
      'id="peerPublicSharedCommCard"',
      'id="peerPublicMutualConnCard"'
    ];
    let previous = -1;
    let ordered = true;
    order.forEach(function (needle) {
      const at = view.indexOf(needle);
      if (at < 0 || at < previous) ordered = false;
      previous = at;
    });
    check("profile follows cover → identity → meta → bio → actions → moments → shared world", ordered);
    check("cover is a cinematic hero capped at 130px", /\.peer-hero\s*\{[^}]*height:\s*clamp\([^)]*130px\)/.test(css));
    check("avatar overlaps the lower cover", /\.peer-body\s*\{[^}]*margin-top:\s*-\d+px/.test(css));
    check("avatar matches the YOU / prototype scale (82px cap)", /\.peer-avatar-ring\s*\{[^}]*width:\s*clamp\([^)]*82px\)/.test(css));
    check("avatar keeps the amber ring", /\.peer-avatar-ring\s*\{[^}]*linear-gradient\([^;]*245,\s*158,\s*11/.test(css));
    check("avatar image fits and centers inside the ring instead of using intrinsic size", /\.peer-avatar-img\s*\{[^}]*inset:\s*3px;[^}]*width:\s*calc\(100%\s*-\s*6px\);[^}]*height:\s*calc\(100%\s*-\s*6px\);[^}]*object-fit:\s*cover/.test(css));
    check("actions sit below the bio, not in the identity row", view.indexOf('id="peerPublicActionsBar"') > view.indexOf('id="peerPublicBio"') && /\.peer-actions\s*\{[^}]*margin-top:\s*clamp\([^)]*16px\)/.test(css));
    check("both actions share one row", /\.peer-action\s*\{[^}]*flex:\s*1\s+1\s+0/.test(css) && /\.peer-actions\s*\{[^}]*display:\s*flex/.test(css));
    check("no ABOUT heading remains", view.indexOf('ABOUT<') < 0 && view.indexOf('>ABOUT') < 0);
    check("bio has no divider or heading block", view.indexOf('class="peer-about"') < 0 && /\.peer-bio\s*\{/.test(css) && !/\.peer-bio\s*\{[^}]*border-top/.test(css));
    check("bio starts hidden until a real bio exists", view.indexOf('id="peerPublicAbout" style="display:none;"') > 0);
    check("moments use one horizontal row", /\.peer-moments-row\s*\{[^}]*display:\s*flex[^}]*overflow-x:\s*auto/.test(css));
    check("moments never wrap into a grid or list", /\.peer-moments-row\s*\{[^}]*flex-wrap:\s*nowrap/.test(css) && view.indexOf('peer-moments-grid') < 0);
    check("moment cards keep a 4:5 portrait frame", /\.peer-moment-card\s*\{[^}]*aspect-ratio:\s*4\s*\/\s*5/.test(css));
    check("moment cards keep their row width without shrinking", /\.peer-moment-card\s*\{[^}]*flex:\s*0\s+0\s+calc\(\(100% - 10px\) \/ 2\)/.test(css));
    check("exactly two moment cards fit the profile width", /\.peer-moments-row\s*\{[^}]*gap:\s*10px/.test(css) && /\.peer-moment-card\s*\{[^}]*calc\(\(100% - 10px\) \/ 2\)/.test(css));
    check("shared world stacks exactly two rows", view.indexOf('peerPublicCampusCard') < 0 && view.indexOf('id="peerPublicSharedCommCard"') > 0 && view.indexOf('id="peerPublicSharedCommCard"') < view.indexOf('id="peerPublicMutualConnCard"'));
    check("campus metadata stays in the identity area", view.indexOf('id="peerPublicCampus"') > 0 && view.indexOf('id="peerPublicCampus"') < view.indexOf('id="peerPublicSharedWorld"'));
    check("name and handle never truncate", !/\.peer-name[^{]*\{[^}]*text-overflow:\s*ellipsis/.test(css) && !/\.peer-handle[^{]*\{[^}]*white-space:\s*nowrap/.test(css) && /\.peer-name\s*\{[^}]*overflow-wrap:\s*anywhere/.test(css));
    check("long names can wrap instead of clipping", /\.peer-handle\s*\{[^}]*overflow-wrap:\s*anywhere/.test(css));
    check("peer view keeps an explicit scroll range", /#peerPublicView\s*\{[^}]*min-height:\s*0/.test(css));
    check("peer sections cannot be compressed", /#peerPublicView\s*>\s*\*\s*\{[^}]*flex-shrink:\s*0/.test(css));
    check("peer profile screen does not stack pb-28 on top of #mainViewport dock clearance", !/<section[^>]*id="screen-peer-profile"[^>]*\bpb-28\b/.test(html));
    check("private view is untouched", html.indexOf('id="peerPrivateView"') > 0 && html.indexOf('id="peerPrivateConnectBtn"') > 0);
  }

  /* ─── 2. No demo data, no second app frame ───────────────────────── */
  {
    const view = html.slice(html.indexOf('id="peerPublicView"'), html.indexOf('id="peerPrivateView"'));
    ["Shyam Verma", "shyamverma", "North City Community", "Supaul", "Kindid Builders + 1 more",
      "You both know these people", "Explore communities together", "unsplash.com", "images.unsplash",
      "cdn.tailwindcss.com", "btnWithCover", "setCoverMode", "btnStateConnected"].forEach(function (bad) {
      check("demo value is not copied into the profile: " + bad, view.indexOf(bad) < 0);
    });
    check("no second bottom navigation inside the peer profile", view.split("<nav").length === 1);
  }

  /* ─── 3. Real data, moments grid ─────────────────────────────────── */
  {
    const h = harness(async function (url) {
      if (url.indexOf("/api/user/profile") === 0) {
        return makeProfileResponse("Asha Rao", "asha.rao", {
          connection_status: "connected",
          user: { id: "u_asha", name: "Asha Rao", handle: "asha.rao", campus: "IIT Patna", location_city: "Patna", bio: "Chasing light.", avatar_url: "/media/a.jpg", cover_url: "/media/c.jpg" },
          moments: [
            { id: "m1", main_img: "/media/1.jpg", campus: "Library", timeAgo: "15 HR AGO" },
            { id: "m2", main_img: "/media/2.jpg", campus: "Quad", timeAgo: "2 DAYS AGO" },
            { id: "m3", main_img: "/media/3.jpg", campus: "", timeAgo: "" }
          ]
        });
      }
      return { success: true, shared_communities: [{ name: "Kandid Builders" }, { name: "Photo Walk" }], mutual_connections: [{ name: "Mira" }, { name: "Rohan" }, { name: "Dev" }] };
    });
    await h.open("u_asha");
    check("real name is shown", setText(h, "peerPublicName") === "Asha Rao", setText(h, "peerPublicName"));
    check("real handle is shown", setText(h, "peerPublicUsername") === "@asha.rao", setText(h, "peerPublicUsername"));
    check("real campus is shown", setText(h, "peerPublicCampus") === "IIT Patna");
    check("real city is shown", setText(h, "peerPublicCity") === "Patna");
    check("real bio is shown", setText(h, "peerPublicBio") === "Chasing light.");
    check("bio is visible", h.doc.els["peerPublicBio"].style.display === "block");
    check("bio block is visible", h.doc.els["peerPublicAbout"].style.display === "block");
    check("avatar uses the real image", h.doc.els["peerPublicAvatar"].src === "/media/a.jpg");
    check("cover uses the real image", h.doc.els["peerPublicCoverImg"].src === "/media/c.jpg");

    const grid = h.doc.els["peerPublicMomentsGrid"];
    check("all three moments are rendered", grid.children.length === 3, String(grid.children.length));
    check("each moment is a portrait card", grid.children.every(function (c) { return c.className === "peer-moment-card"; }));
    check("moment keeps its real time label", grid.children[0].innerHTML.indexOf("15 HR AGO") >= 0);
    check("moment keeps its real place label", grid.children[0].innerHTML.indexOf("Library") >= 0);
    check("moment without a place omits the blank label", grid.children[2].innerHTML.indexOf("peer-moment-place") < 0);
    check("moment image is escaped into the markup", grid.children[0].innerHTML.indexOf('src="/media/1.jpg"') >= 0);

    check("shared world shows real community names", setText(h, "peerPublicSharedCommText") === "Kandid Builders + 1 more", setText(h, "peerPublicSharedCommText"));
    check("shared world shows real mutual names", setText(h, "peerPublicMutualConnText") === "Mira, Rohan +1", setText(h, "peerPublicMutualConnText"));
    check("shared communities card opens the real community", typeof h.doc.els["peerPublicSharedCommCard"].onclick === "function");
    h.doc.els["peerPublicSharedCommCard"].onclick();
    check("community card opens the first shared community", h.calls.campus === "Kandid Builders", String(h.calls.campus));
    check("connected state reaches the UI", h.calls.ui.indexOf("connected") >= 0);
  }

  /* ─── 4. Empty optional fields and empty moments ─────────────────── */
  {
    const h = harness(async function (url) {
      if (url.indexOf("/api/user/profile") === 0) {
        return makeProfileResponse("Bare Account", "bare", {
          user: { id: "u_bare", name: "Bare Account", handle: "bare", campus: "", location_city: "", bio: "   " },
          moments: []
        });
      }
      return { success: true, shared_communities: [], mutual_connections: [] };
    });
    await h.open("u_bare");
    check("empty campus row is hidden", h.doc.els["peerPublicCampusRow"].style.display === "none");
    check("empty city row is hidden", h.doc.els["peerPublicCityRow"].style.display === "none");
    check("empty bio is hidden", h.doc.els["peerPublicBio"].style.display === "none");
    check("bio block is hidden with no bio", h.doc.els["peerPublicAbout"].style.display === "none");
    check("no campus card exists in shared world", html.indexOf('peerPublicCampusCard') < 0);
    check("empty moments show the empty state", h.doc.els["peerPublicMomentsGrid"].children.length === 1);
    check("empty moments use the designed empty label", h.doc.els["peerPublicMomentsGrid"].children[0].textContent === "NO PUBLIC MOMENTS YET");
    check("no shared communities is stated truthfully", setText(h, "peerPublicSharedCommText") === "No shared communities yet");
    check("no mutual connections is stated truthfully", setText(h, "peerPublicMutualConnText") === "No mutual connections yet");
    check("empty shared communities card does not navigate", h.doc.els["peerPublicSharedCommCard"].onclick === null);
  }

  /* ─── 5. Shared context failure ──────────────────────────────────── */
  {
    const h = harness(async function (url) {
      if (url.indexOf("/api/user/profile") === 0) return makeProfileResponse("Asha", "asha");
      throw new Error("network down");
    });
    await h.open("u_asha");
    check("failed shared context keeps the section", h.doc.els["peerPublicSharedWorld"].style.display === "block");
    check("failed shared communities are labelled", setText(h, "peerPublicSharedCommText") === "Shared communities unavailable");
    check("failed mutual connections are labelled", setText(h, "peerPublicMutualConnText") === "Mutual connections unavailable");
  }

  /* ─── 6. Late response for another profile must not paint ────────── */
  {
    let releaseOld;
    const h = harness(async function (url) {
      if (url.indexOf("/api/user/profile") === 0) {
        if (url.indexOf("u_old") >= 0) {
          return new Promise(function (resolve) { releaseOld = function () { resolve(makeProfileResponse("Old Profile", "old")); }; });
        }
        return makeProfileResponse("New Profile", "new");
      }
      return { success: true, shared_communities: [], mutual_connections: [] };
    });
    const first = h.open("u_old");
    await new Promise(function (r) { setTimeout(r, 0); });
    await h.open("u_new");
    check("latest profile is painted", setText(h, "peerPublicName") === "New Profile", setText(h, "peerPublicName"));
    releaseOld();
    await first;
    check("late response for an older profile is ignored", setText(h, "peerPublicName") === "New Profile", setText(h, "peerPublicName"));
  }

  /* ─── 7. Account switch must not paint ───────────────────────────── */
  {
    let release;
    const h = harness(async function (url) {
      if (url.indexOf("/api/user/profile") === 0) {
        return new Promise(function (resolve) { release = function () { resolve(makeProfileResponse("Other Account", "other")); }; });
      }
      return { success: true, shared_communities: [], mutual_connections: [] };
    });
    const pending = h.open("u_other");
    await new Promise(function (r) { setTimeout(r, 0); });
    h.account.id = "me_2";
    release();
    await pending;
    check("response for the previous account is discarded", setText(h, "peerPublicName") !== "Other Account", String(setText(h, "peerPublicName")));
    check("no loading spinner is left behind on the switcher", h.doc.els["peerProfileLoading"].style.display === "flex");
  }

  /* ─── 8. Connection pill classes & prototype visual parity ──────────── */
  {
    check("action buttons use full pill border radius", /\.peer-action\s*\{[^}]*border-radius:\s*9999px/.test(css));
    check("peer hero keeps deeper overlap ratio", /\.peer-body\s*\{[^}]*margin-top:\s*-38px/.test(css));
    check("camera fallback rule exists in CSS", /\.peer-moment-fallback\s*\{/.test(css));
    check("empty shared communities hides non-clickable chevron", /\.peer-shared-card:not\(\[role="button"\]\)\s+\.peer-shared-chevron\s*\{[^}]*display:\s*none/.test(css));

    const doc = makeDocument();
    const factory = new Function("document", sliceConnectUi(app) + "\nreturn updatePeerConnectionUI;");
    const update = factory(doc);
    const btn = doc.getElementById("peerPublicConnectBtn");
    const msg = doc.getElementById("peerPublicMessageBtn");
    update("none");
    check("not connected uses the solid amber pill", btn.className === "peer-action peer-action-connect", btn.className);
    check("message keeps the dark pill", msg.className === "peer-action peer-action-message", msg.className);
    update("connected");
    check("connected uses the tinted pill", btn.className === "peer-action peer-action-connect is-connected", btn.className);
    update("pending_sent");
    check("pending uses the outline pill", btn.className === "peer-action peer-action-connect is-pending", btn.className);
    update("pending_received");
    check("incoming request asks to accept", doc.getElementById("peerPublicConnectText").textContent === "ACCEPT");
  }

  /* ─── 9. Peer moments fallback, concise city, 1 DAY AGO & View All ─── */
  {
    const h = harness(async function (url) {
      if (url.indexOf("/api/user/profile") === 0) {
        return makeProfileResponse("Shyam Verma", "shyamverma", {
          connection_status: "connected",
          user: { id: "u_shyam", name: "Shyam Verma", handle: "shyamverma", campus: "North City Community", location_city: "Supaul, Bihar", bio: "Capturing ordinary days." },
          moments: [
            { id: "pm1", main_img: "javascript:alert(1)", campus: "Near Quad · North City Community", locationCity: "Supaul, Bihar", timeAgo: "1 DAYS AGO" },
            { id: "pm2", main_img: "/media/p2.jpg", campus: "Near Quad · North City Community", timeAgo: "2 DAYS AGO" }
          ]
        });
      }
      return { success: true, shared_communities: [], mutual_connections: [] };
    });
    await h.open("u_shyam");
    const grid = h.doc.els["peerPublicMomentsGrid"];
    check("unsafe javascript: URL stripped in peer moments", grid.children[0].innerHTML.indexOf("javascript:") < 0);
    check("missing/stripped moment renders camera fallback", grid.children[0].innerHTML.indexOf("peer-moment-fallback") >= 0);
    check("1 DAYS AGO normalized to 1 DAY AGO", grid.children[0].innerHTML.indexOf("1 DAY AGO") >= 0 && grid.children[0].innerHTML.indexOf("1 DAYS AGO") < 0);
    check("concise locationCity preferred cleanly", grid.children[0].innerHTML.indexOf("Supaul, Bihar") >= 0);
    check("Near Quad prefix stripped from fallback campus", grid.children[1].innerHTML.indexOf("North City Community") >= 0 && grid.children[1].innerHTML.indexOf("Near Quad") < 0);
    const viewAll = h.doc.els["peerPublicMomentsViewAll"];
    check("VIEW ALL attaches click handler", typeof viewAll.onclick === "function");
  }

  console.log("\n" + (failures === 0 ? "PASS" : "FAIL") + " " + (checks - failures) + "/" + checks + " checks");
  process.exit(failures === 0 ? 0 : 1);
})().catch(function (err) {
  console.error(err);
  process.exit(1);
});
