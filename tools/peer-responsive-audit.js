#!/usr/bin/env node
/*
 * Other-user public profile: responsive audit helpers.
 *
 * The module has two jobs:
 *   1. describe the viewport matrix and the profile fixture (CASES, setupPage)
 *   2. read real layout geometry out of a rendered page (collectInPage)
 *
 * `collectInPage` is serialised into the browser, so it must stay free of
 * Node-only references. `test_peer_profile_responsive.js` asserts on the
 * measurements it returns.
 */

/* ── Viewport matrix ──────────────────────────────────────────────────── */
/* CSS viewport sizes, not physical device resolutions. `fit` marks the
   standard-height phones where the whole profile must fit without scrolling. */
const CASES = [
  { id: "android-360x640", w: 360, h: 640, group: "android", fit: false },
  { id: "android-360x800", w: 360, h: 800, group: "android", fit: true },
  { id: "android-393x873", w: 393, h: 873, group: "android", fit: true },
  { id: "android-412x915", w: 412, h: 915, group: "android", fit: true },
  { id: "iphone-375x667", w: 375, h: 667, group: "iphone", fit: false },
  { id: "iphone-375x812", w: 375, h: 812, group: "iphone", fit: true },
  { id: "iphone-390x844", w: 390, h: 844, group: "iphone", fit: true },
  { id: "iphone-393x852", w: 393, h: 852, group: "iphone", fit: true },
  { id: "iphone-402x874", w: 402, h: 874, group: "iphone", fit: true },
  { id: "desktop-1280x900", w: 1280, h: 900, group: "desktop", fit: true },
  { id: "landscape-844x390", w: 844, h: 390, group: "landscape", fit: false },
  { id: "landscape-667x375", w: 667, h: 375, group: "landscape", fit: false },
  { id: "zoom-150-390x844", w: 260, h: 563, group: "zoom", fit: false },
  { id: "textscale-125-390x844", w: 390, h: 844, group: "textscale", fit: false, textScale: 1.25 },

  /* Content variants at the reference phone size. */
  { id: "content-long-name", w: 390, h: 844, group: "content", fit: false, variant: "long-name" },
  { id: "content-sparse", w: 390, h: 844, group: "content", fit: true, variant: "sparse" },
  { id: "content-no-images", w: 390, h: 844, group: "content", fit: true, variant: "no-images" },
  { id: "content-max-bio", w: 390, h: 844, group: "content", fit: true, variant: "long-bio" }
];

/* ── Fixture ──────────────────────────────────────────────────────────── */
const AVATAR =
  "data:image/svg+xml;charset=utf-8," +
  encodeURIComponent(
    '<svg xmlns="http://www.w3.org/2000/svg" width="160" height="160" viewBox="0 0 160 160">' +
      '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#4a3a22"/>' +
      '<stop offset="1" stop-color="#c98a2e"/></linearGradient></defs>' +
      '<rect width="160" height="160" fill="url(#g)"/></svg>'
  );

const COVER =
  "data:image/svg+xml;charset=utf-8," +
  encodeURIComponent(
    '<svg xmlns="http://www.w3.org/2000/svg" width="780" height="320" viewBox="0 0 780 320">' +
      '<defs><linearGradient id="c" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#1b2a33"/>' +
      '<stop offset="0.6" stop-color="#3d2a17"/><stop offset="1" stop-color="#0d0d10"/></linearGradient></defs>' +
      '<rect width="780" height="320" fill="url(#c)"/></svg>'
  );

function momentImage(hue) {
  return (
    "data:image/svg+xml;charset=utf-8," +
    encodeURIComponent(
      '<svg xmlns="http://www.w3.org/2000/svg" width="600" height="750" viewBox="0 0 600 750">' +
        '<rect width="600" height="750" fill="hsl(' + hue + ',32%,26%)"/>' +
        '<circle cx="300" cy="300" r="150" fill="hsl(' + hue + ',40%,44%)"/></svg>'
    )
  );
}

const BIO =
  "Designing quiet interfaces for loud cities. Film photography, filter coffee, and long walks through Bandra at 6am.";

/* MOMENT_INDEX is used by the optional long-bio / sparse variants. */
function buildProfile(variant) {
  const user = {
    id: "u_ananya",
    name: "Ananya Iyer",
    handle: "ananya.iyer",
    campus: "IIT Bombay · IDC School of Design",
    location_city: "Mumbai, IN",
    bio: BIO,
    avatar_url: AVATAR,
    cover_url: COVER
  };

  if (variant === "long-name") {
    user.name = "Ananyaa Sriram Krishnamurthy Venkatesan";
    user.handle = "ananyaa.sriram.krishnamurthy.venkatesan";
  }
  if (variant === "sparse") {
    user.campus = "";
    user.location_city = "";
    user.bio = "";
  }
  if (variant === "no-images") {
    user.avatar_url = "";
    user.cover_url = "";
  }
  if (variant === "long-bio") {
    user.bio = "a".repeat(150);
  }

  const moments = [0, 1, 2, 3].map(function (i) {
    return {
      id: "m_" + i,
      main_img: momentImage(20 + i * 60),
      campus: ["Bandra", "Colaba", "Versova", "Fort"][i],
      time_ago: ["2H AGO", "1D AGO", "3D AGO", "1W AGO"][i]
    };
  });

  return {
    success: true,
    connection_status: "none",
    is_private: false,
    user: user,
    moments: moments
  };
}

const SHARED = {
  success: true,
  shared_communities: [{ name: "Bombay Film Club" }, { name: "Design Systems India" }],
  mutual_connections: [{ name: "Rhea Menon" }, { name: "Kabir Shah" }, { name: "Meera Nair" }]
};

/* ── Page setup (runs in the browser, after load) ─────────────────────── */
function setupPage(arg) {
  var variant = (arg && arg.variant) || "full";
  var onboarding = document.getElementById("onboardingFlow");
  if (onboarding) onboarding.style.display = "none";
  var auth = document.getElementById("authGate");
  if (auth) auth.style.display = "none";

  window.__peerAuditProfile = arg && arg.profile ? arg.profile : null;
  window.apiRequest = function (path) {
    return new Promise(function (resolve) {
      if (String(path).indexOf("/api/user/profile") === 0) {
        resolve(window.__peerAuditProfile);
      } else if (String(path).indexOf("/api/user/shared-context") === 0) {
        resolve(arg && arg.shared ? arg.shared : null);
      } else if (String(path).indexOf("/api/account") === 0) {
        resolve({ success: true, user: { id: "u_me", name: "Me" } });
      } else {
        resolve({ success: false });
      }
    });
  };

  if (typeof window.closePeerProfile === "function" && window.state && window.state.activeScreen === "peer-profile") {
    try { window.closePeerProfile(); } catch (e) { /* view was not open */ }
  }
  return Promise.resolve(window.openUserProfile("u_ananya")).then(function () {
    /* Proxy for Android/iOS text scaling: scale each computed font size once,
       so sizes do not compound down the tree the way an em-based rule would. */
    if (arg && arg.textScale && arg.textScale !== 1) {
      var els = document.querySelectorAll("#peerPublicView, #peerPublicView *");
      for (var i = 0; i < els.length; i++) {
        var size = parseFloat(getComputedStyle(els[i]).fontSize);
        if (!isNaN(size) && size > 0) els[i].style.fontSize = size * arg.textScale + "px";
      }
    }
    return true;
  });
}

/* ── Geometry collection (runs in the browser) ────────────────────────── */
function collectInPage(arg) {
  var view = document.getElementById("peerPublicView");
  if (!view) return { error: "missing #peerPublicView" };

  function rect(el) {
    if (!el) return null;
    var b = el.getBoundingClientRect();
    return {
      top: Math.round(b.top * 10) / 10,
      bottom: Math.round(b.bottom * 10) / 10,
      left: Math.round(b.left * 10) / 10,
      right: Math.round(b.right * 10) / 10,
      w: Math.round(b.width * 10) / 10,
      h: Math.round(b.height * 10) / 10
    };
  }
  function px(v) { return Math.round(v * 10) / 10; }
  function clippedText(el) {
    if (!el) return null;
    return {
      id: el.id || el.className,
      overflowX: px(el.scrollWidth - el.clientWidth),
      overflowY: px(el.scrollHeight - el.clientHeight),
      lines: px(el.clientHeight / parseFloat(getComputedStyle(el).lineHeight || "1"))
    };
  }

  var dock = document.getElementById("unifiedDock");
  var shutter = document.getElementById("mainShutterTrigger");
  var hero = document.querySelector(".peer-hero");
  var body = document.querySelector(".peer-body");
  var identity = document.querySelector(".peer-identity");
  var meta = document.querySelector(".peer-meta");
  var bio = document.querySelector(".peer-bio");
  var actions = document.querySelector(".peer-actions");
  var momentsSection = document.querySelector(".peer-section");
  var momentsRow = document.getElementById("peerPublicMomentsGrid");
  var sharedSection = document.getElementById("peerPublicSharedWorld");
  var cards = Array.prototype.slice.call(document.querySelectorAll(".peer-moment-card"));
  var sharedCards = Array.prototype.slice.call(document.querySelectorAll(".peer-shared-card"));
  var viewRect = rect(view);
  var rowRect = rect(momentsRow);
  var dockRect = rect(dock);
  var shutterRect = rect(shutter);

  var visibleH = view.clientHeight;
  var contentH = view.scrollHeight;
  /* Intrinsic content height: the body ends where the last card and its
     padding end, independent of the view being taller than the content. */
  var intrinsicH = body ? px(rect(body).bottom - viewRect.top) : px(contentH);

  /* Moment cards: fully visible, partially visible (a sliver) or fully out. */
  var cardBoxes = cards.map(function (c) {
    var b = rect(c);
    var inside = b.left >= rowRect.left - 0.5 && b.right <= rowRect.right + 0.5;
    var sliver = !inside && b.left < rowRect.right - 0.5 && b.right > rowRect.left + 0.5;
    return { left: b.left, right: b.right, w: b.w, h: b.h, inside: inside, sliver: sliver };
  });

  /* Reachability: scroll to the end and check the last card is fully inside. */
  var scrollStart = view.scrollTop;
  view.scrollTop = view.scrollHeight;
  var lastSharedRect = sharedCards.length ? rect(sharedCards[sharedCards.length - 1]) : null;
  var lastCardBottomAtEnd = lastSharedRect ? px(lastSharedRect.bottom - viewRect.top) : null;
  var maxScroll = view.scrollTop;
  view.scrollTop = scrollStart;

  /* Siblings that must never overlap each other. */
  var stack = [
    ["identity", identity],
    ["meta", meta],
    ["bio", bio],
    ["actions", actions],
    ["moments", momentsSection],
    ["shared", sharedSection]
  ].filter(function (p) { return p[1] && p[1].offsetParent !== null; });

  var overlaps = [];
  for (var i = 0; i < stack.length; i++) {
    for (var j = i + 1; j < stack.length; j++) {
      var a = rect(stack[i][1]);
      var b = rect(stack[j][1]);
      if (b.top < a.bottom - 0.5 && a.top < b.bottom - 0.5) {
        overlaps.push(stack[i][0] + "/" + stack[j][0]);
      }
    }
  }

  var dockTop = Math.min(dockRect ? dockRect.top : 1e9, shutterRect ? shutterRect.top : 1e9);
  var peerScreen = document.getElementById("screen-peer-profile");
  var lastSharedAtTop = sharedCards.length ? px(rect(sharedCards[sharedCards.length - 1]).bottom - viewRect.top) : null;

  return {
    caseId: arg && arg.caseId,
    viewport: {
      innerW: window.innerWidth,
      innerH: window.innerHeight,
      visualH: window.visualViewport ? Math.round(window.visualViewport.height * 10) / 10 : null,
      dpr: window.devicePixelRatio
    },
    doc: {
      scrollW: document.documentElement.scrollWidth,
      clientW: document.documentElement.clientWidth,
      overflowX: px(document.documentElement.scrollWidth - document.documentElement.clientWidth)
    },
    screen: {
      rect: rect(peerScreen),
      paddingBottom: px(parseFloat(getComputedStyle(peerScreen).paddingBottom)),
      display: getComputedStyle(peerScreen).display
    },
    view: {
      rect: viewRect,
      visibleH: visibleH,
      contentH: contentH,
      intrinsicH: intrinsicH,
      fits: intrinsicH <= visibleH + 1,
      overflowBy: px(intrinsicH - visibleH),
      maxScroll: maxScroll,
      scrollW: view.scrollWidth,
      clientW: view.clientWidth,
      overflowX: px(view.scrollWidth - view.clientWidth)
    },
    dock: {
      rect: dockRect,
      shutterTop: shutterRect ? shutterRect.top : null,
      gapToView: dockRect ? px(dockRect.top - viewRect.bottom) : null,
      shutterGapToView: shutterRect ? px(shutterRect.top - viewRect.bottom) : null,
      computedBottom: getComputedStyle(dock).bottom,
      insetBottom: getComputedStyle(dock).paddingBottom
    },
    blocks: {
      hero: rect(hero),
      body: rect(body),
      identity: rect(identity),
      meta: rect(meta),
      bio: rect(bio),
      actions: rect(actions),
      moments: rect(momentsSection),
      momentsRow: rowRect,
      shared: rect(sharedSection),
      sharedCards: sharedCards.map(rect)
    },
    cards: cardBoxes,
    cardCount: cards.length,
    rowOverflowX: px(momentsRow.scrollWidth - momentsRow.clientWidth),
    lastCardBottomAtEnd: lastCardBottomAtEnd,
    lastCardBottomAtTop: lastSharedAtTop,
    dockTop: dockRect ? px(dockRect.top) : null,
    overlaps: overlaps,
    text: {
      name: clippedText(document.getElementById("peerPublicName")),
      handle: clippedText(document.getElementById("peerPublicUsername")),
      bio: clippedText(document.getElementById("peerPublicBio")),
      campus: clippedText(document.getElementById("peerPublicCampus")),
      cardPlace: clippedText(document.querySelector(".peer-moment-place"))
    },
    touch: {
      heroButtons: Array.prototype.map.call(document.querySelectorAll(".peer-hero-btn"), function (b) {
        var r = rect(b);
        return { w: r.w, h: r.h };
      }),
      actions: Array.prototype.map.call(document.querySelectorAll(".peer-action"), function (b) {
        var r = rect(b); return { w: r.w, h: r.h };
      }),
      dockItems: Array.prototype.map.call(document.querySelectorAll("#unifiedDock .dock-item"), function (b) {
        var r = rect(b); return { w: r.w, h: r.h };
      })
    },
    fontScaleApplied: !!(arg && arg.textScale && arg.textScale !== 1),
    bodyFontPx: px(parseFloat(getComputedStyle(document.querySelector(".peer-bio-text") || document.body).fontSize)),
    isCompact: getComputedStyle(document.querySelector(".peer-moment-card")).aspectRatio
  };
}

module.exports = {
  CASES,
  BIO,
  AVATAR,
  COVER,
  buildProfile,
  SHARED,
  setupPage,
  collectInPage
};
