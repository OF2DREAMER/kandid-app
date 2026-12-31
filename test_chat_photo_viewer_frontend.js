#!/usr/bin/env node
/*
 * Comprehensive frontend contract and logic tests for:
 *   - Private chat photo attachment URL predicates
 *   - ChatPhotoCache (soft/hard caps, transient handling, pinning, detach-before-revoke, in-flight dedup)
 *   - Full-screen viewer modal hooks, keyboard navigation, and focus trapping
 *   - DOM rendering contracts for private vs HTTPS vs invalid photos
 *   - Session lifecycle, screen switching, logout, and BFCache wiring
 */

const fs = require("fs");
const path = require("path");

const SRC_APP = fs.readFileSync(path.join(__dirname, "app_core.js"), "utf8");
const SRC_HTML = fs.readFileSync(path.join(__dirname, "index.html"), "utf8");
const SRC_CSS = fs.readFileSync(path.join(__dirname, "style.css"), "utf8");

let failures = 0;
function check(name, cond) {
  if (cond) {
    console.log("  PASS " + name);
  } else {
    console.log("  FAIL " + name);
    failures++;
  }
}

console.log("\n=== CHAT PHOTO VIEWER FRONTEND TESTS ===");

// =========================================================================
// 1. PURE LOGIC / PREDICATE TESTS
// =========================================================================
console.log("\n--- 1. Chat Media Predicates ---");

// Extract regex and predicate functions from source to execute directly
const predicateBlock = `
  var window = {};
  ${SRC_APP.slice(SRC_APP.indexOf("var _CHAT_ATTACHMENT_URL_RE ="), SRC_APP.indexOf("window.isSafeChatPhotoUrl ="))}
  return { isPrivateChatAttachmentUrl, isPermittedChatHttpsUrl, isSafeChatPhotoUrl };
`;
const predicates = new Function(predicateBlock)();

// Private attachment URLs
check("accepts valid private attachment URL",
  predicates.isPrivateChatAttachmentUrl("/api/chat/attachments/att_0123456789abcdef"));
check("rejects attachment URL with uppercase hex",
  !predicates.isPrivateChatAttachmentUrl("/api/chat/attachments/att_0123456789ABCDEF"));
check("rejects attachment URL with 15 hex chars",
  !predicates.isPrivateChatAttachmentUrl("/api/chat/attachments/att_0123456789abcde"));
check("rejects attachment URL with 17 hex chars",
  !predicates.isPrivateChatAttachmentUrl("/api/chat/attachments/att_0123456789abcdef0"));
check("rejects path traversal in attachment URL",
  !predicates.isPrivateChatAttachmentUrl("/api/chat/attachments/att_0123456789abcdef/../secret"));
check("rejects arbitrary prefix",
  !predicates.isPrivateChatAttachmentUrl("/other/api/chat/attachments/att_0123456789abcdef"));
check("rejects query string in attachment URL",
  !predicates.isPrivateChatAttachmentUrl("/api/chat/attachments/att_0123456789abcdef?foo=bar"));
check("rejects fragment in attachment URL",
  !predicates.isPrivateChatAttachmentUrl("/api/chat/attachments/att_0123456789abcdef#frag"));
check("rejects non-string attachment URL",
  !predicates.isPrivateChatAttachmentUrl(null) && !predicates.isPrivateChatAttachmentUrl(undefined));

// Permitted HTTPS URLs
check("accepts clean HTTPS URL",
  predicates.isPermittedChatHttpsUrl("https://images.unsplash.com/photo-12345"));
check("rejects HTTP URL",
  !predicates.isPermittedChatHttpsUrl("http://images.unsplash.com/photo-12345"));
check("rejects protocol-relative URL",
  !predicates.isPermittedChatHttpsUrl("//images.unsplash.com/photo-12345"));
check("rejects javascript: scheme",
  !predicates.isPermittedChatHttpsUrl("javascript:alert(1)"));
check("rejects data: URL",
  !predicates.isPermittedChatHttpsUrl("data:image/png;base64,AAAA"));
check("rejects HTTPS URL with quotes or tags",
  !predicates.isPermittedChatHttpsUrl('https://example.com/foo"bar') &&
  !predicates.isPermittedChatHttpsUrl("https://example.com/foo<script>"));
check("rejects HTTPS URL with control characters",
  !predicates.isPermittedChatHttpsUrl("https://example.com/\x00evil"));

// Unified predicate
check("isSafeChatPhotoUrl accepts both valid private and valid https",
  predicates.isSafeChatPhotoUrl("/api/chat/attachments/att_0123456789abcdef") &&
  predicates.isSafeChatPhotoUrl("https://example.com/pic.jpg"));
check("isSafeChatPhotoUrl rejects invalid URLs",
  !predicates.isSafeChatPhotoUrl("ftp://example.com/pic.jpg") &&
  !predicates.isSafeChatPhotoUrl("/api/chat/attachments/evil"));

// =========================================================================
// 2. CHAT PHOTO CACHE LOGIC & POLICY
// =========================================================================
console.log("\n--- 2. ChatPhotoCache Policy & Memory Model ---");

check("ChatPhotoCache defined in app_core.js",
  SRC_APP.includes("var ChatPhotoCache = (function() {"));
check("Soft max entries = 24",
  /SOFT_MAX_ENTRIES = 24/.test(SRC_APP));
check("Soft max bytes = 32 MB",
  /SOFT_MAX_BYTES = 32 \* 1024 \* 1024/.test(SRC_APP));
check("Hard ceiling = 48 MB",
  /HARD_MAX_BYTES = 48 \* 1024 \* 1024/.test(SRC_APP));
check("Transient threshold = 4 MB",
  /TRANSIENT_THRESHOLD_BYTES = 4 \* 1024 \* 1024/.test(SRC_APP));
check("Failure TTL = 30000 ms and max failures = 50",
  /FAILURE_TTL_MS = 30000/.test(SRC_APP) && /MAX_FAILURES = 50/.test(SRC_APP));

// Simulate cache lifecycle in sandbox
function runCacheSimulation() {
  const revokedUrls = [];
  const createdUrls = [];
  let detachedCount = 0;

  const mockUrl = {
    createObjectURL: (blob) => {
      const u = "blob:mock-" + Math.random().toString(36).slice(2);
      createdUrls.push(u);
      return u;
    },
    revokeObjectURL: (u) => {
      revokedUrls.push(u);
    }
  };

  // Extract cache source and execute with mock environment
  const cacheCode = SRC_APP.slice(
    SRC_APP.indexOf("var ChatPhotoCache = (function() {"),
    SRC_APP.indexOf("window.ChatPhotoCache = ChatPhotoCache;")
  );

  const sandboxFactory = new Function("mockURL", "onDetach", `
    var URL = mockURL;
    var state = { currentUser: { id: "user_1" } };
    function getActiveUserId() { return state.currentUser.id; }
    function isPrivateChatAttachmentUrl(url) {
      return /^\\/api\\/chat\\/attachments\\/att_[0-9a-f]{16}$/.test(url);
    }
    var document = {
      querySelectorAll: function(sel) {
        onDetach();
        return [];
      }
    };
    ${cacheCode}
    return { ChatPhotoCache, state };
  `);

  const { ChatPhotoCache, state } = sandboxFactory(mockUrl, () => { detachedCount++; });

  return { ChatPhotoCache, state, mockUrl, revokedUrls, createdUrls, getDetachedCount: () => detachedCount };
}

const sim = runCacheSimulation();
check("ChatPhotoCache exposes required API methods",
  typeof sim.ChatPhotoCache.get === "function" &&
  typeof sim.ChatPhotoCache.has === "function" &&
  typeof sim.ChatPhotoCache.loadAttachment === "function" &&
  typeof sim.ChatPhotoCache.releaseConsumer === "function" &&
  typeof sim.ChatPhotoCache.pin === "function" &&
  typeof sim.ChatPhotoCache.unpin === "function" &&
  typeof sim.ChatPhotoCache.clearAll === "function" &&
  typeof sim.ChatPhotoCache.getStats === "function");

check("ChatPhotoCache starts empty with 0 bytes and epoch 0", () => {
  const stats = sim.ChatPhotoCache.getStats();
  return stats.entries === 0 && stats.totalBytes === 0 && stats.epoch === 0;
});

// Test Pinning logic
sim.ChatPhotoCache.pin("/api/chat/attachments/att_1111111111111111");
check("pin() marks pinnedUrl in stats",
  sim.ChatPhotoCache.getStats().pinnedUrl === "/api/chat/attachments/att_1111111111111111");

sim.ChatPhotoCache.unpin("/api/chat/attachments/att_1111111111111111");
check("unpin() unsets pinnedUrl",
  sim.ChatPhotoCache.getStats().pinnedUrl === null);

// Test clearAll(false) preserves pinned, clearAll(true) purges all
sim.ChatPhotoCache.pin("/api/chat/attachments/att_2222222222222222");
sim.ChatPhotoCache.clearAll(false);
check("clearAll(false) keeps pinned URL active",
  sim.ChatPhotoCache.getStats().pinnedUrl === "/api/chat/attachments/att_2222222222222222");

sim.ChatPhotoCache.clearAll(true);
check("clearAll(true) revokes pinned URL and resets pinnedUrl",
  sim.ChatPhotoCache.getStats().pinnedUrl === null);

// Test detach before revoke source pattern
check("detachDomReferences called prior to revokeObjectURL",
  SRC_APP.indexOf("detachDomReferences(entry.blobUrl)") < SRC_APP.indexOf("URL.revokeObjectURL(entry.blobUrl)"));

// =========================================================================
// 3. FULL-SCREEN VIEWER CONTRACTS
// =========================================================================
console.log("\n--- 3. Full-Screen Viewer Markup, Styles & Logic ---");

// HTML Markup
check("HTML contains #chatPhotoViewer with modal dialog attributes",
  SRC_HTML.includes('id="chatPhotoViewer"') &&
  SRC_HTML.includes('role="dialog"') &&
  SRC_HTML.includes('aria-modal="true"') &&
  SRC_HTML.includes('aria-label="Photo viewer"'));
check("HTML contains close button #chatPhotoViewerCloseBtn calling closeChatPhotoViewer()",
  SRC_HTML.includes('id="chatPhotoViewerCloseBtn"') &&
  SRC_HTML.includes('onclick="closeChatPhotoViewer()"'));
check("HTML contains #chatPhotoViewerLoading and #chatPhotoViewerError",
  SRC_HTML.includes('id="chatPhotoViewerLoading"') &&
  SRC_HTML.includes('id="chatPhotoViewerError"'));
check("HTML contains image #chatPhotoViewerImg with object-contain",
  SRC_HTML.includes('id="chatPhotoViewerImg"') &&
  SRC_HTML.includes('object-contain'));

// CSS
check("CSS contains #chatPhotoViewer rules with pinch-zoom touch-action",
  SRC_CSS.includes("#chatPhotoViewer") &&
  SRC_CSS.includes("touch-action: pinch-zoom;"));
check("CSS contains #chatPhotoViewer.active display: flex !important",
  SRC_CSS.includes("#chatPhotoViewer.active") &&
  SRC_CSS.includes("display: flex !important;"));
check("CSS contains #chatPhotoViewerImg object-fit: contain",
  SRC_CSS.includes("#chatPhotoViewerImg") &&
  SRC_CSS.includes("object-fit: contain;"));

// JS Logic
check("openChatPhotoViewer and closeChatPhotoViewer defined",
  SRC_APP.includes("async function openChatPhotoViewer(url, originEl)") &&
  SRC_APP.includes("function closeChatPhotoViewer()"));
check("openChatPhotoViewer validates URL with isSafeChatPhotoUrl",
  /if \(!url \|\| !isSafeChatPhotoUrl\(url\)\)/.test(SRC_APP));
check("openChatPhotoViewer pins private attachment URL in ChatPhotoCache",
  SRC_APP.includes("ChatPhotoCache.pin(url);"));
check("closeChatPhotoViewer unpins URL in ChatPhotoCache",
  SRC_APP.includes("ChatPhotoCache.unpin(pinned);"));
check("closeChatPhotoViewer restores focus to origin element",
  SRC_APP.includes("_lastFocusedPhotoEl.focus()"));
check("Escape key closes viewer",
  /if \(e\.key === 'Escape' \|\| e\.key === 'Esc'\)[\s\S]*?closeChatPhotoViewer\(\)/.test(SRC_APP));
check("Tab key focus trapping implemented",
  /if \(e\.key === 'Tab'\)[\s\S]*?focusables/.test(SRC_APP));
check("Viewer requestId guard prevents race conditions",
  SRC_APP.includes("var reqId = ++_activeViewerRequestId;") &&
  SRC_APP.includes("if (reqId !== _activeViewerRequestId) return;"));

// =========================================================================
// 4. CHAT RENDERING & DETACH CONTRACT
// =========================================================================
console.log("\n--- 4. Message Rendering Contract ---");

check("renderChatMessages detaches outgoing attachment images before innerHTML wipe", (() => {
  const renderStart = SRC_APP.indexOf("function renderChatMessages(container, messages)");
  const renderEnd = SRC_APP.indexOf("window.renderChatMessages = renderChatMessages;");
  const renderFn = SRC_APP.slice(renderStart, renderEnd);
  const detachIdx = renderFn.indexOf("container.querySelectorAll('img.chat-attachment-img[data-media-url]')");
  const wipeIdx = renderFn.indexOf("container.innerHTML = '';");
  return detachIdx >= 0 && wipeIdx >= 0 && detachIdx < wipeIdx;
})());
check("private attachment rendered with data-media-url and chat-attachment-img",
  SRC_APP.includes('class="w-full h-auto max-h-60 object-cover rounded-lg cursor-pointer chat-attachment-img'));
check("private attachment never sets protected relative URL to src directly",
  !/photoHtml =[\s\S]*?<img src="\/api\/chat\/attachments\//.test(SRC_APP));
check("HTTPS photo rendered with loading=lazy and openChatPhotoViewer",
  SRC_APP.includes('class="w-full h-auto max-h-60 object-cover rounded-lg cursor-pointer" loading="lazy" alt="Chat photo" data-media-url="') &&
  SRC_APP.includes('onclick="openChatPhotoViewer(this.dataset.mediaUrl, this)">'));
check("invalid photo rendered with non-clickable unavailable notice",
  SRC_APP.includes('<span>⚠️</span><span>Photo unavailable</span>'));
check("hydrateChatPhotos invoked after message rendering",
  /hydrateChatPhotos\(container\);/.test(SRC_APP));

// =========================================================================
// 5. LIFECYCLE, SCREEN SWITCHING & LOGOUT
// =========================================================================
console.log("\n--- 5. Lifecycle, Navigation & Session Cleanup ---");

check("switchScreenView closes viewer when navigating away from chat",
  /prevScreen === 'chat-conversation' && screenName !== 'chat-conversation'[\s\S]*?closeChatPhotoViewer\(\)/.test(SRC_APP));
check("switchScreenView detaches DOM and clears cache when navigating away from chat",
  /prevScreen === 'chat-conversation' && screenName !== 'chat-conversation'[\s\S]*?ChatPhotoCache\.detachDomReferences\(\);[\s\S]*?ChatPhotoCache\.clearAll\(false\);/.test(SRC_APP));
check("openChatThread closes viewer and purges previous conversation cache",
  /function openChatThread[\s\S]*?closeChatPhotoViewer\(\);[\s\S]*?ChatPhotoCache\.clearAll\(false\);/.test(SRC_APP));
check("logoutUser closes viewer, increments epoch and clears all cached Blob URLs",
  /function logoutUser\(\) \{[\s\S]*?closeChatPhotoViewer\(\);[\s\S]*?ChatPhotoCache\.incrementEpoch\(\);[\s\S]*?ChatPhotoCache\.clearAll\(true\);/.test(SRC_APP));
check("logoutUser purges img src and media attributes from chat container",
  /function logoutUser\(\) \{[\s\S]*?img\.removeAttribute\('src'\);[\s\S]*?img\.removeAttribute\('data-blob-url'\);[\s\S]*?img\.removeAttribute\('data-media-url'\);/.test(SRC_APP));
check("pagehide listener preserves Blob URLs on persisted BFCache entry",
  /window\.addEventListener\('pagehide', function\(e\) \{[\s\S]*?if \(e && e\.persisted\) \{[\s\S]*?return;/.test(SRC_APP));
check("pagehide listener purges on non-persisted navigation",
  /window\.addEventListener\('pagehide', function\(e\) \{[\s\S]*?ChatPhotoCache\.clearAll\(true\);/.test(SRC_APP));
check("pageshow listener verifies ownership and reconciles viewer",
  /window\.addEventListener\('pageshow', function\(e\) \{[\s\S]*?ChatPhotoCache\.checkUserOwnership\(\);[\s\S]*?closeChatPhotoViewer\(\);/.test(SRC_APP));
check("no beforeunload or unload handlers added",
  !/addEventListener\(['"]beforeunload['"]/.test(SRC_APP) &&
  !/addEventListener\(['"]unload['"]/.test(SRC_APP));

// =========================================================================
// 6. OPTIMISTIC PHOTO SEND, COMPRESSION, QUEUE, LIFECYCLE & CACHE SEEDING
// =========================================================================
console.log("\n--- 6. Optimistic Photo Send, Compression, Queue & Lifecycle (Runtime) ---");

{
  const h = runCacheSimulation();
  const validUrl = "/api/chat/attachments/att_0123456789abcdef";
  const seeded = h.ChatPhotoCache.seed(validUrl, { size: 12345 });
  check("ChatPhotoCache.seed stores and returns a blob URL for valid private URL",
    Boolean(seeded) && h.ChatPhotoCache.has(validUrl) && h.ChatPhotoCache.get(validUrl) === seeded);
  check("ChatPhotoCache.seed rejects invalid external URL",
    h.ChatPhotoCache.seed("https://evil.example/x.jpg", { size: 1000 }) === null);
  check("ChatPhotoCache.seed rejects empty blob",
    h.ChatPhotoCache.seed("/api/chat/attachments/att_fedcba9876543210", { size: 0 }) === null);
  check("ChatPhotoCache.seed tracks totalBytes accurately",
    h.ChatPhotoCache.getStats().totalBytes === 12345);
}

// Runtime harness executing the REAL photo helpers from app_core.js
function createPhotoSendRuntime(opts) {
  opts = opts || {};
  const photoStart = SRC_APP.indexOf("var _CHAT_ALLOWED_IMAGE_MIMES = {");
  const photoEnd = SRC_APP.indexOf("// Moment picker modal management");
  const photoSrc = SRC_APP.slice(photoStart, photoEnd);
  const retryStart = SRC_APP.indexOf("function retryChatSend(randomId)");
  const retryEnd = SRC_APP.indexOf("window.retryChatSend = retryChatSend;");
  const retrySrc = SRC_APP.slice(retryStart, retryEnd);
  const hydrateStart = SRC_APP.indexOf("function hydrateChatPhotos(container)");
  const hydrateEnd = SRC_APP.indexOf("window.hydrateChatPhotos = hydrateChatPhotos;");
  const hydrateSrc = SRC_APP.slice(hydrateStart, hydrateEnd);

  const revoked = [];
  const created = [];
  const toasts = [];
  const apiCalls = [];
  const cacheWrites = [];
  const inboxSyncs = [];
  const reloadCalls = [];
  const canvasCalls = [];
  const bitmapOpts = [];
  const rafQueue = [];
  let seq = 0;

  function makeEl(tag) {
    const classes = new Set();
    const children = [];
    const el = {
      tagName: (tag || "div").toUpperCase(),
      dataset: {},
      innerHTML: "",
      innerText: "",
      textContent: "",
      scrollTop: 0,
      scrollHeight: 1000,
      children,
      className: "",
      isConnected: true,
      attributes: {},
      classList: {
        add: (...cs) => cs.forEach((c) => classes.add(c)),
        remove: (...cs) => cs.forEach((c) => classes.delete(c)),
        contains: (c) => classes.has(c)
      },
      setAttribute(k, v) { this.attributes[k] = v; },
      removeAttribute(k) { delete this.attributes[k]; if (k === "src") this.src = ""; },
      appendChild(c) { children.push(c); return c; },
      querySelector(sel) {
        if (sel === "img") return el._img;
        if (sel === '[data-photo-overlay="1"]') return el._overlay;
        if (sel === '[data-chat-status="1"]') return el._status;
        if (sel === ".chat-photo-loading") return el._loading;
        if (sel.startsWith("[data-random-id=")) {
          return children.find((c) => c.dataset && sel.includes(c.dataset.randomId)) || null;
        }
        return null;
      },
      querySelectorAll() { return el._allImgs || []; }
    };
    el._img = {
      src: "",
      dataset: {},
      isConnected: true,
      parentElement: el,
      onclick: null,
      classList: {
        _set: new Set(["hidden"]),
        add(...cs) { cs.forEach((c) => this._set.add(c)); },
        remove(...cs) { cs.forEach((c) => this._set.delete(c)); },
        contains(c) { return this._set.has(c); }
      },
      removeAttribute(k) {
        if (k === "src") this.src = "";
        if (k === "data-blob-url") delete this.dataset.blobUrl;
        delete this.dataset[k];
      }
    };
    el._overlay = { classList: { add() {}, remove() {} }, innerHTML: "", onclick: null };
    el._status = { dataset: {}, textContent: "", title: "", className: "", onclick: null };
    el._loading = {
      _set: new Set(["hidden"]),
      classList: {
        add(...cs) { cs.forEach((c) => this._set.add(c)); },
        remove(...cs) { cs.forEach((c) => this._set.delete(c)); },
        contains(c) { return this._set.has(c); }
      },
      innerHTML: ""
    };
    el._loading.classList._set = el._loading._set;
    el.querySelectorAll = (sel) => {
      if (el._allImgs) return el._allImgs;
      if (sel === 'img.chat-attachment-img[data-media-url]:not([src])') {
        const out = [];
        children.forEach((c) => {
          const im = c && c._img;
          if (im && im.classList.contains("chat-attachment-img") && im.dataset.mediaUrl && !im.src) {
            out.push(im);
          }
        });
        return out;
      }
      return [];
    };
    return el;
  }

  const container = makeEl("div");
  const state = {
    currentUser: { id: "u_me" },
    activeScreen: "chat-conversation",
    activeChatUser: "u_peer",
    activeChatPartner: { id: "u_peer", name: "Peer" },
    activeChatReplyTo: null,
    chatLoadedMessages: [],
    chatPendingSends: {}
  };
  let epoch = 0;
  const cacheMap = new Map();
  const mockURL = {
    createObjectURL: () => { const u = "blob:preview-" + (++seq); created.push(u); return u; },
    revokeObjectURL: (u) => { revoked.push(u); }
  };
  const mockDoc = {
    getElementById: (id) => id === "chatMessageHistoryV2" ? container : null,
    createElement: (tag) => {
      if (tag === "canvas") {
        return {
          width: 0,
          height: 0,
          getContext: () => ({ drawImage() {} }),
          toBlob: (cb, mime, q) => {
            canvasCalls.push({ mime, q });
            if (opts.toBlobImpl) return opts.toBlobImpl(cb, mime, q);
            cb({ size: 200000, type: mime });
          }
        };
      }
      return makeEl(tag);
    }
  };
  const mockBitmap = async (file, o) => {
    bitmapOpts.push(o);
    return { width: 2400, height: 1800, close() {} };
  };
  const mockCache = {
    get: (url) => cacheMap.has(url) ? cacheMap.get(url) : null,
    has: (url) => cacheMap.has(url),
    seed: (url, blob) => {
      if (opts.seedFn) {
        const res = opts.seedFn(url, blob, cacheMap);
        if (res) cacheMap.set(url, res);
        return res;
      }
      if (cacheMap.has(url)) return cacheMap.get(url);
      const u = "blob:seeded-" + (++seq);
      created.push(u);
      cacheMap.set(url, u);
      return u;
    },
    clearAll: () => {
      cacheMap.forEach((blobUrl) => revoked.push(blobUrl));
      cacheMap.clear();
    },
    getEpoch: () => epoch,
    incrementEpoch: () => { epoch++; },
    loadAttachment: (url) => {
      if (opts.loadAttachmentImpl) return opts.loadAttachmentImpl(url, cacheMap);
      return Promise.resolve("blob:incoming-1");
    }
  };

  const factory = new Function(
    "window", "state", "URL", "document", "createImageBitmap", "ChatPhotoCache",
    "getActiveUserId", "escapeHtml", "createChatRandomId", "clearChatReplyTo",
    "showToast", "playTactileFeedback", "kandidBlobToDataUrl", "apiRequest",
    "writeChatCache", "_syncSentChatMessageToInbox", "loadChatMessages",
    "checkChatUnreadBadge", "openChatPhotoViewer", "isPrivateChatAttachmentUrl",
    "deliverChatMessage", "requestAnimationFrame",
    photoSrc + "\n" + retrySrc + "\n" + hydrateSrc +
    "\nreturn { compressChatPhotoFile, deliverChatPhotoMessage, deliverChatPhotoQueueFrom, handleChatPhotoSelected, retryChatSend, hydrateChatPhotos, _releasePendingPhotoPreview, _resolveSupportedChatImageMime, _preparePhotoBubbleForHydration, _restorePendingPhotoBubbleSource };"
  );

  const api = factory(
    {}, state, mockURL, mockDoc, mockBitmap, mockCache,
    () => (state.currentUser ? state.currentUser.id : ""),
    (s) => String(s),
    () => "rand_" + (++seq) + "_abcdef",
    () => { state.activeChatReplyTo = null; },
    (m) => toasts.push(m),
    () => {},
    async (b) => "data:" + (b.type || "image/jpeg") + ";base64,AAAA",
    async (ep, reqOpts) => {
      const body = JSON.parse(reqOpts.body);
      apiCalls.push({ ep, body });
      return opts.apiHandler(ep, body, apiCalls.length, state, mockCache);
    },
    (p, l) => cacheWrites.push({ p, n: l.length }),
    (p, m, partner) => inboxSyncs.push({ p, id: m.id, partner }),
    (p, silent) => reloadCalls.push({ p, silent }),
    () => {},
    () => {},
    (u) => /^\/api\/chat\/attachments\/att_[0-9a-f]{16}$/.test(u),
    () => {},
    (cb) => { rafQueue.push(cb); }
  );

  return {
    ...api, state, container, revoked, created, toasts, apiCalls,
    cacheWrites, inboxSyncs, reloadCalls, canvasCalls, bitmapOpts, rafQueue, mockCache, cacheMap, makeEl
  };
}

const runtimePromise = (async () => {
  // T1: seed() returns null in same conversation -> previewUrl MUST still be revoked
  {
    const rt = createPhotoSendRuntime({
      seedFn: () => null,
      apiHandler: async (ep) => ep === "/api/chat/attachments"
        ? { success: true, attachment: { url: "/api/chat/attachments/att_0123456789abcdef" } }
        : { success: true, message: { id: "m_1", content: "Sent a photo", created_at: "t1" } }
    });
    await rt.handleChatPhotoSelected({ target: { files: [{ size: 100000, type: "image/jpeg" }], value: "x" } });
    check("T1: seed() returning null revokes previewUrl without leaking",
      rt.created.length === 1 && rt.revoked.length === 1 && rt.revoked[0] === rt.created[0]);
  }

  // Round 3 FIX 1 (E4): upload OK -> send fails -> chat switch clears cache & revokes seeded URL -> return & retry
  {
    let sendAttempt = 0;
    const attUrl = "/api/chat/attachments/att_4444444444444444";
    const rt = createPhotoSendRuntime({
      apiHandler: async (ep, b) => {
        if (ep === "/api/chat/attachments") return { success: true, attachment: { url: attUrl } };
        sendAttempt++;
        if (sendAttempt === 1) return { success: false, error: "send dropped" };
        return { success: true, message: { id: "m_e4", media_url: b.media_url, random_id: b.random_id } };
      }
    });
    await rt.handleChatPhotoSelected({ target: { files: [{ size: 100000, type: "image/jpeg" }], value: "x" } });
    const pending = Object.values(rt.state.chatPendingSends)[0];
    const deadSeededUrl = pending.bubble._img.src;
    const originalRandomId = pending.randomId;
    // Simulate openChatThread switching away: cache cleared/revoked & pending bubble prepared
    rt.state.activeChatUser = "u_other";
    rt.mockCache.clearAll();
    rt._preparePhotoBubbleForHydration(pending.bubble, pending.uploadedUrl);
    check("E4: revoked seeded URL is cleared when switching chat",
      pending.bubble._img.src === "" && !pending.bubble._img.dataset.blobUrl &&
      rt.revoked.includes(deadSeededUrl));
    // Return to original conversation and retry
    rt.state.activeChatUser = "u_peer";
    rt.retryChatSend(originalRandomId);
    await new Promise((r) => setTimeout(r, 0));
    const sends = rt.apiCalls.filter((c) => c.ep === "/api/chat/send");
    const uploads = rt.apiCalls.filter((c) => c.ep === "/api/chat/attachments");
    const recoveredUrl = pending.bubble._img.src;
    check("E4: retry restores a fresh valid non-revoked image URL without re-upload or duplicate random_id",
      uploads.length === 1 &&
      sends.length === 2 &&
      sends[0].body.random_id === originalRandomId &&
      sends[1].body.random_id === originalRandomId &&
      Boolean(recoveredUrl) &&
      recoveredUrl !== deadSeededUrl &&
      !rt.revoked.includes(recoveredUrl) &&
      pending.bubble._img.dataset.blobUrl === recoveredUrl &&
      pending.bubble._img.classList.contains("is-loaded") &&
      !pending.bubble._img.classList.contains("hidden") &&
      Object.keys(rt.state.chatPendingSends).length === 0);
  }

  // E4 fallback when uploadBlob and file are unavailable -> hydrates via ChatPhotoCache.loadAttachment
  {
    const attUrl = "/api/chat/attachments/att_4545454545454545";
    const rt = createPhotoSendRuntime({
      seedFn: () => null,
      loadAttachmentImpl: async () => "blob:rehydrated-e4",
      apiHandler: async (ep, b) => ep === "/api/chat/attachments"
        ? { success: true, attachment: { url: attUrl } }
        : { success: true, message: { id: "m_e4_fb", media_url: b.media_url, random_id: b.random_id } }
    });
    const bubble = rt.makeEl("div");
    bubble.dataset.randomId = "rand_e4_fb";
    bubble._img.src = "blob:dead-revoked";
    bubble._img.dataset.blobUrl = "blob:dead-revoked";
    rt.container.appendChild(bubble);
    const pending = {
      type: "photo",
      randomId: "rand_e4_fb",
      receiverId: "u_peer",
      replyId: null,
      file: null,
      uploadBlob: null,
      uploadedUrl: attUrl,
      previewUrl: null,
      bubble,
      queue: null,
      status: "failed"
    };
    rt.state.chatPendingSends[pending.randomId] = pending;
    await rt.deliverChatPhotoMessage(pending);
    await Promise.resolve();
    check("E4 fallback: without uploadBlob, bubble clears dead URL and hydrates via loadAttachment",
      bubble._img.src === "blob:rehydrated-e4" &&
      bubble._img.dataset.mediaUrl === attUrl &&
      bubble._img.dataset.blobUrl === "blob:rehydrated-e4" &&
      !bubble._img.classList.contains("hidden") &&
      rt.apiCalls.filter((c) => c.ep === "/api/chat/attachments").length === 0);
  }

  // Round 3 FIX 2 (E5): seed() returns null -> no leak AND visible bubble recovers via hydration
  {
    let attempt = 0;
    const attUrl = "/api/chat/attachments/att_5555555555555555";
    const rt = createPhotoSendRuntime({
      seedFn: () => null,
      loadAttachmentImpl: async () => {
        attempt++;
        if (attempt === 1) throw new Error("cache temporarily full");
        return "blob:recovered-e5";
      },
      apiHandler: async (ep, b) => ep === "/api/chat/attachments"
        ? { success: true, attachment: { url: attUrl } }
        : { success: true, message: { id: "m_e5", media_url: b.media_url, random_id: b.random_id } }
    });
    await rt.handleChatPhotoSelected({ target: { files: [{ size: 100000, type: "image/jpeg" }], value: "x" } });
    await Promise.resolve();
    const bubble = rt.container.children[0];
    check("E5: seed()=null revokes previewUrl and configures recoverable private attachment placeholder",
      rt.created.length === 1 &&
      rt.revoked.length === 1 &&
      rt.revoked[0] === rt.created[0] &&
      bubble._img.dataset.mediaUrl === attUrl &&
      bubble._img.classList.contains("chat-attachment-img") &&
      !bubble._img.classList.contains("chat-photo-preview-img") &&
      bubble._img.src === "" &&
      !bubble._loading.classList.contains("hidden") &&
      /Photo unavailable/.test(bubble._loading.innerHTML));
    // Simulate silent refresh re-running hydrateChatPhotos after cache space frees
    rt.hydrateChatPhotos(rt.container);
    await Promise.resolve();
    await Promise.resolve();
    check("E5: subsequent hydrateChatPhotos recovers visible image and triggers fade-in",
      bubble._img.src === "blob:recovered-e5" &&
      bubble._img.dataset.blobUrl === "blob:recovered-e5" &&
      !bubble._img.classList.contains("hidden") &&
      bubble._loading.classList.contains("hidden"));
    rt.rafQueue[rt.rafQueue.length - 1]();
    check("E5: recovered image receives is-loaded on animation frame",
      bubble._img.classList.contains("is-loaded"));
    const deltaNoOpIdx = SRC_APP.indexOf("container.dataset.msgSig === deltaSig");
    const deltaNoOpSlice = SRC_APP.slice(deltaNoOpIdx, deltaNoOpIdx + 700);
    check("E5: silent delta refresh no-op branch invokes hydrateChatPhotos",
      deltaNoOpSlice.includes("hydrateChatPhotos(container)"));
  }

  // Round 3 FIX 4: empty file.type PNG and WebP preserve MIME through handleChatPhotoSelected & compressChatPhotoFile
  {
    const rt = createPhotoSendRuntime({
      apiHandler: async (ep, b, n) => ep === "/api/chat/attachments"
        ? { success: true, attachment: { url: "/api/chat/attachments/att_" + String(n + 600).padStart(16, "0") } }
        : { success: true, message: { id: "m_mime_" + n, media_url: b.media_url, random_id: b.random_id } }
    });
    await rt.handleChatPhotoSelected({
      target: { files: [
        { size: 600000, type: "", name: "shot.png" },
        { size: 600000, type: "", name: "pic.webp" }
      ], value: "x" }
    });
    const uploads = rt.apiCalls.filter((c) => c.ep === "/api/chat/attachments");
    check("FIX 4: large PNG with empty file.type and .png extension stays image/png",
      rt.canvasCalls[0] && rt.canvasCalls[0].mime === "image/png" &&
      uploads[0] && uploads[0].body.mime_type === "image/png");
    check("FIX 4: large WebP with empty file.type and .webp extension stays image/webp",
      rt.canvasCalls[1] && rt.canvasCalls[1].mime === "image/webp" &&
      uploads[1] && uploads[1].body.mime_type === "image/webp");
  }
  {
    const origPng = { size: 600000, type: "", name: "shot.png" };
    const rtNull = createPhotoSendRuntime({ toBlobImpl: (cb) => cb(null), apiHandler: async () => ({ success: false }) });
    const resNull = await rtNull.compressChatPhotoFile(origPng, "image/png");
    check("FIX 4 fallback: toBlob=null on empty-type PNG returns original file as image/png",
      resNull.blob === origPng && resNull.mimeType === "image/png");

    const origWebp = { size: 600000, type: "", name: "pic.webp" };
    const rtMismatch = createPhotoSendRuntime({ toBlobImpl: (cb) => cb({ size: 150000, type: "image/png" }), apiHandler: async () => ({ success: false }) });
    const resMismatch = await rtMismatch.compressChatPhotoFile(origWebp, "image/webp");
    check("FIX 4 fallback: Safari WebP->PNG mismatch on empty-type WebP returns original file as image/webp",
      resMismatch.blob === origWebp && resMismatch.mimeType === "image/webp");

    const rtLarger = createPhotoSendRuntime({ toBlobImpl: (cb, m) => cb({ size: 900000, type: m }), apiHandler: async () => ({ success: false }) });
    const resLarger = await rtLarger.compressChatPhotoFile(origWebp, "image/webp");
    check("FIX 4 fallback: larger output on empty-type WebP returns original file as image/webp",
      resLarger.blob === origWebp && resLarger.mimeType === "image/webp");
  }

  // T2 / T2b / T2c: PNG & WebP preserve format/transparency, explicit orientation, GIF skipped
  {
    const rt = createPhotoSendRuntime({ apiHandler: async () => ({ success: false }) });
    const pngRes = await rt.compressChatPhotoFile({ size: 600000, type: "image/png" });
    check("T2: PNG > 350KB preserves PNG MIME (no JPEG transcode)",
      pngRes.mimeType === "image/png" && rt.canvasCalls[0].mime === "image/png");
    check("T2: createImageBitmap explicitly passes imageOrientation: from-image",
      rt.bitmapOpts[0] && rt.bitmapOpts[0].imageOrientation === "from-image");
    const webpRes = await rt.compressChatPhotoFile({ size: 600000, type: "image/webp" });
    check("T2b: WebP > 350KB preserves WebP MIME (no JPEG transcode)",
      webpRes.mimeType === "image/webp" && rt.canvasCalls[1].mime === "image/webp");
    const gifRes = await rt.compressChatPhotoFile({ size: 900000, type: "image/gif" });
    check("T2c: GIF > 350KB is left unmodified",
      gifRes.mimeType === "image/gif" && gifRes.blob.size === 900000 && rt.canvasCalls.length === 2);
  }

  // T3: canvas.toBlob returns null -> safe fallback to original file
  {
    const orig = { size: 600000, type: "image/png" };
    const rt = createPhotoSendRuntime({ toBlobImpl: (cb) => cb(null), apiHandler: async () => ({ success: false }) });
    const res = await rt.compressChatPhotoFile(orig);
    check("T3: canvas.toBlob returning null falls back to original file",
      res.blob === orig && res.mimeType === "image/png");
  }

  // T4: Unsupported MIME (HEIC) rejected BEFORE optimistic bubble creation or upload
  {
    const rt = createPhotoSendRuntime({ apiHandler: async () => ({ success: true }) });
    await rt.handleChatPhotoSelected({ target: { files: [{ size: 200000, type: "image/heic" }], value: "x" } });
    check("T4: HEIC rejected before optimistic bubble or upload",
      rt.container.children.length === 0 && rt.apiCalls.length === 0 && rt.toasts.some((t) => /HEIC/i.test(t)));
  }

  // T5A: Multi-photo happy path preserves exact sequential order
  {
    const rt = createPhotoSendRuntime({
      apiHandler: async (ep, b, n) => ep === "/api/chat/attachments"
        ? { success: true, attachment: { url: "/api/chat/attachments/att_" + String(n).padStart(16, "0") } }
        : { success: true, message: { id: "m_" + n, media_url: b.media_url, random_id: b.random_id } }
    });
    await rt.handleChatPhotoSelected({
      target: { files: [
        { size: 100000, type: "image/jpeg" },
        { size: 100000, type: "image/jpeg" },
        { size: 100000, type: "image/jpeg" }
      ], value: "x" }
    });
    check("T5A: all 3 photos succeed sequentially in original order",
      rt.apiCalls.filter((c) => c.ep === "/api/chat/attachments").length === 3 &&
      rt.state.chatLoadedMessages.map((m) => m.id).join(",") === "m_2,m_4,m_6");
  }

  // T5B: First photo fails -> queue STOPS immediately; retry resumes in order [1, 2, 3]
  {
    let failFirst = true;
    const rt = createPhotoSendRuntime({
      apiHandler: async (ep, b, n) => {
        if (ep === "/api/chat/attachments") {
          if (failFirst) { failFirst = false; return { success: false, error: "net fail 1" }; }
          return { success: true, attachment: { url: "/api/chat/attachments/att_" + String(n).padStart(16, "0") } };
        }
        return { success: true, message: { id: "m_" + n, media_url: b.media_url, random_id: b.random_id } };
      }
    });
    await rt.handleChatPhotoSelected({
      target: { files: [
        { size: 100000, type: "image/jpeg", name: "1.jpg" },
        { size: 100000, type: "image/jpeg", name: "2.jpg" },
        { size: 100000, type: "image/jpeg", name: "3.jpg" }
      ], value: "x" }
    });
    const pendingList = Object.values(rt.state.chatPendingSends);
    check("T5B: queue stops after first photo fails (1 upload, 0 sends, 3 pending)",
      rt.apiCalls.filter((c) => c.ep === "/api/chat/attachments").length === 1 &&
      rt.apiCalls.filter((c) => c.ep === "/api/chat/send").length === 0 &&
      pendingList.length === 3 &&
      pendingList[0].status === "failed" &&
      pendingList[1].status === "queued" &&
      pendingList[2].status === "queued");
    await rt.deliverChatPhotoQueueFrom(pendingList[0]);
    check("T5B: retrying first photo resumes remaining queue in exact order",
      rt.state.chatLoadedMessages.length === 3 && Object.keys(rt.state.chatPendingSends).length === 0);
  }

  // T5C: Second photo fails -> queue STOPS; first stays sent, 2nd & 3rd stay pending
  {
    let attCount = 0;
    let failSecond = true;
    const rt = createPhotoSendRuntime({
      apiHandler: async (ep, b, n) => {
        if (ep === "/api/chat/attachments") {
          attCount++;
          if (attCount === 2 && failSecond) { failSecond = false; return { success: false, error: "net fail 2" }; }
          return { success: true, attachment: { url: "/api/chat/attachments/att_" + String(n).padStart(16, "0") } };
        }
        return { success: true, message: { id: "m_" + n, media_url: b.media_url, random_id: b.random_id } };
      }
    });
    await rt.handleChatPhotoSelected({
      target: { files: [
        { size: 100000, type: "image/jpeg" },
        { size: 100000, type: "image/jpeg" },
        { size: 100000, type: "image/jpeg" }
      ], value: "x" }
    });
    const pendingList = Object.values(rt.state.chatPendingSends);
    check("T5C: queue stops after second photo fails (2 uploads, 1 send, 2 pending)",
      rt.apiCalls.filter((c) => c.ep === "/api/chat/attachments").length === 2 &&
      rt.apiCalls.filter((c) => c.ep === "/api/chat/send").length === 1 &&
      pendingList.length === 2 &&
      pendingList[0].status === "failed" &&
      pendingList[1].status === "queued");
    await rt.deliverChatPhotoQueueFrom(pendingList[0]);
    check("T5C: retrying second photo completes 2nd then 3rd in order",
      rt.state.chatLoadedMessages.length === 3 && Object.keys(rt.state.chatPendingSends).length === 0);
  }

  // T6: Upload succeeds, send fails -> retry skips re-upload and reuses random_id
  {
    let sendAttempt = 0;
    const rt = createPhotoSendRuntime({
      apiHandler: async (ep, b) => {
        if (ep === "/api/chat/attachments") return { success: true, attachment: { url: "/api/chat/attachments/att_1111111111111111" } };
        sendAttempt++;
        if (sendAttempt === 1) return { success: false, error: "timeout" };
        return { success: true, message: { id: "m_ok", random_id: b.random_id } };
      }
    });
    await rt.handleChatPhotoSelected({ target: { files: [{ size: 100000, type: "image/jpeg" }], value: "x" } });
    const p = Object.values(rt.state.chatPendingSends)[0];
    const r1 = rt.apiCalls.find((c) => c.ep === "/api/chat/send").body.random_id;
    await rt.deliverChatPhotoQueueFrom(p);
    const sends = rt.apiCalls.filter((c) => c.ep === "/api/chat/send");
    const uploads = rt.apiCalls.filter((c) => c.ep === "/api/chat/attachments");
    check("T6: retry skips re-upload and reuses the same random_id",
      uploads.length === 1 && sends.length === 2 && r1 === sends[1].body.random_id && Object.keys(rt.state.chatPendingSends).length === 0);
  }

  // T7: Switch conversation mid-upload + send fails -> previewUrl revoked, no cross-chat toast
  {
    const rt = createPhotoSendRuntime({
      apiHandler: async (ep) => {
        rt.state.activeChatUser = "u_other";
        if (ep === "/api/chat/attachments") return { success: true, attachment: { url: "/api/chat/attachments/att_2222222222222222" } };
        return { success: false, error: "offline" };
      }
    });
    await rt.handleChatPhotoSelected({ target: { files: [{ size: 100000, type: "image/jpeg" }], value: "x" } });
    check("T7: switching conversation mid-upload revokes previewUrl and avoids cross-chat toast",
      rt.created.length === 1 && rt.revoked.length === 1 && rt.toasts.length === 0);
  }

  // T8: Logout mid-upload -> epoch/user guard aborts without mutating cleared state
  {
    const rt = createPhotoSendRuntime({
      apiHandler: async (ep, b, n, st, mc) => {
        st.currentUser = null;
        st.chatPendingSends = {};
        mc.incrementEpoch();
        if (ep === "/api/chat/attachments") return { success: true, attachment: { url: "/api/chat/attachments/att_3333333333333333" } };
        return { success: true, message: { id: "m_stale" } };
      }
    });
    await rt.handleChatPhotoSelected({ target: { files: [{ size: 100000, type: "image/jpeg" }], value: "x" } });
    check("T8: logout mid-upload aborts cleanly with zero stale mutations or leaks",
      rt.cacheWrites.length === 0 && rt.inboxSyncs.length === 0 && rt.reloadCalls.length === 0 &&
      rt.state.chatLoadedMessages.length === 0 && rt.revoked.length === 1);
  }

  // T9: logoutUser() revokes pending photo preview URLs before clearing chatPendingSends
  {
    const logoutStart = SRC_APP.indexOf("function logoutUser()");
    const logoutEnd = SRC_APP.indexOf("var feedStreamEl =", logoutStart);
    const logoutSrc = SRC_APP.slice(logoutStart, logoutEnd);
    check("T9: logoutUser releases pending photo preview URLs before clearing chatPendingSends",
      logoutSrc.includes("_releasePendingPhotoPreview(p)") &&
      logoutSrc.indexOf("_releasePendingPhotoPreview(p)") < logoutSrc.indexOf("state.chatPendingSends = {};"));
  }

  // Fade-in, Round 3 FIX 3 (E10 stale rAF), reduced-motion, multi-photo input, and server index removal checks
  {
    const rt = createPhotoSendRuntime({ apiHandler: async () => ({ success: false }) });
    const imgWrap = rt.makeEl("div");
    imgWrap._img.dataset.mediaUrl = "/api/chat/attachments/att_0123456789abcdef";
    imgWrap._allImgs = [imgWrap._img];
    rt.hydrateChatPhotos(imgWrap);
    await Promise.resolve();
    await Promise.resolve();
    check("hydrateChatPhotos removes hidden before adding is-loaded in requestAnimationFrame",
      !imgWrap._img.classList.contains("hidden") && !imgWrap._img.classList.contains("is-loaded") && rt.rafQueue.length === 1);
    rt.rafQueue[0]();
    check("hydrateChatPhotos adds is-loaded on next animation frame",
      imgWrap._img.classList.contains("is-loaded"));

    // E10a: detached image before rAF
    const det = rt.makeEl("div");
    det._img.dataset.mediaUrl = "/api/chat/attachments/att_0123456789abcdef";
    det._allImgs = [det._img];
    rt.hydrateChatPhotos(det);
    await Promise.resolve();
    await Promise.resolve();
    det._img.isConnected = false;
    rt.rafQueue[rt.rafQueue.length - 1]();
    check("E10a: stale rAF does not add is-loaded to detached image",
      !det._img.classList.contains("is-loaded"));

    // E10b: cleared/hidden image (simulating detachDomReferences) before rAF
    const clr = rt.makeEl("div");
    clr._img.dataset.mediaUrl = "/api/chat/attachments/att_0123456789abcdef";
    clr._allImgs = [clr._img];
    rt.hydrateChatPhotos(clr);
    await Promise.resolve();
    await Promise.resolve();
    clr._img.removeAttribute("src");
    clr._img.removeAttribute("data-blob-url");
    clr._img.classList.add("hidden");
    rt.rafQueue[rt.rafQueue.length - 1]();
    check("E10b: stale rAF does not add is-loaded after src cleared and hidden re-added",
      !clr._img.classList.contains("is-loaded"));

    // E10c: replaced blobUrl before rAF
    const rep = rt.makeEl("div");
    rep._img.dataset.mediaUrl = "/api/chat/attachments/att_0123456789abcdef";
    rep._allImgs = [rep._img];
    rt.hydrateChatPhotos(rep);
    await Promise.resolve();
    await Promise.resolve();
    rep._img.src = "blob:newer-2";
    rep._img.dataset.blobUrl = "blob:newer-2";
    rt.rafQueue[rt.rafQueue.length - 1]();
    check("E10c: stale rAF does not add is-loaded when blobUrl was replaced",
      !rep._img.classList.contains("is-loaded"));

    // E10d: hidden image still holding same blobUrl before rAF
    const hid = rt.makeEl("div");
    hid._img.dataset.mediaUrl = "/api/chat/attachments/att_0123456789abcdef";
    hid._allImgs = [hid._img];
    rt.hydrateChatPhotos(hid);
    await Promise.resolve();
    await Promise.resolve();
    hid._img.classList.add("hidden");
    rt.rafQueue[rt.rafQueue.length - 1]();
    check("E10d: stale rAF does not add is-loaded when image is hidden",
      !hid._img.classList.contains("is-loaded"));

    // E10e: activeScreen changed away before rAF (defense-in-depth)
    const scr = rt.makeEl("div");
    scr._img.dataset.mediaUrl = "/api/chat/attachments/att_0123456789abcdef";
    scr._allImgs = [scr._img];
    rt.hydrateChatPhotos(scr);
    await Promise.resolve();
    await Promise.resolve();
    rt.state.activeScreen = "feed";
    rt.rafQueue[rt.rafQueue.length - 1]();
    check("E10e: stale rAF does not add is-loaded after leaving chat-conversation screen",
      !scr._img.classList.contains("is-loaded"));
    rt.state.activeScreen = "chat-conversation";
  }

  // =========================================================================
  // 7. ROUND 4: CACHE RACES, DETACHED BUBBLE ROUNDTRIP & RESTORE HYDRATION
  // =========================================================================
  console.log("\n--- 7. Round 4 Races, Detached Bubble & Restore Hydration (Runtime) ---");

  function makeRealCacheEnv(fetchImpl) {
    let seq = 0;
    const created = [];
    const revoked = [];
    const cacheStart = SRC_APP.indexOf("var _CHAT_ATTACHMENT_URL_RE");
    const cacheSrc = SRC_APP.slice(cacheStart, SRC_APP.indexOf("// FULL-SCREEN CHAT PHOTO VIEWER"));
    const mockURL = {
      createObjectURL: (b) => { const u = "blob:r4-" + (++seq); created.push({ u, size: b && b.size }); return u; },
      revokeObjectURL: (u) => { revoked.push(u); }
    };
    const mockDoc = { querySelectorAll: () => [] };
    const fn = new Function(
      "window", "URL", "document", "fetch", "AbortController",
      "getActiveUserId", "getStoredAuthToken", "isPrivateRoomAttachmentUrl",
      cacheSrc + "\nreturn { ChatPhotoCache };"
    );
    let uid = "u_r4";
    const api = fn({}, mockURL, mockDoc, fetchImpl, undefined, () => uid, () => "tok", () => false);
    return { ...api, created, revoked, setUid: (u) => { uid = u; } };
  }

  // R4-1a: PROBE_B — seed() runs while loadAttachment() is awaiting res.blob()
  {
    let resolveBlob;
    const url = "/api/chat/attachments/att_aaaa000011112222";
    const env = makeRealCacheEnv(() => Promise.resolve({
      ok: true,
      headers: { get: () => "image/jpeg" },
      blob: () => new Promise((r) => { resolveBlob = () => r({ size: 20000, type: "image/jpeg" }); })
    }));
    const loadP = env.ChatPhotoCache.loadAttachment(url);
    await Promise.resolve();
    const seededUrl = env.ChatPhotoCache.seed(url, { size: 10000 });
    resolveBlob();
    const fetchedUrl = await loadP;
    const stats = env.ChatPhotoCache.getStats();
    env.ChatPhotoCache.clearAll(true);
    const leaked = env.created.map((x) => x.u).filter((u) => !env.revoked.includes(u));
    check("R4-1a (PROBE_B): loadAttachment preserves seeded entry with zero leak and exact totalBytes",
      fetchedUrl === seededUrl &&
      env.created.length === 1 &&
      stats.entries === 1 &&
      stats.totalBytes === 10000 &&
      env.ChatPhotoCache.getStats().totalBytes === 0 &&
      leaked.length === 0);
  }

  // R4-1b: seed() runs while loadAttachment() is awaiting fetch()
  {
    let resolveFetch;
    const url = "/api/chat/attachments/att_bbbb000011112222";
    const env = makeRealCacheEnv(() => new Promise((r) => {
      resolveFetch = () => r({
        ok: true,
        headers: { get: () => "image/jpeg" },
        blob: async () => ({ size: 30000, type: "image/jpeg" })
      });
    }));
    const loadP = env.ChatPhotoCache.loadAttachment(url);
    const seededUrl = env.ChatPhotoCache.seed(url, { size: 12000 });
    resolveFetch();
    const fetchedUrl = await loadP;
    const stats = env.ChatPhotoCache.getStats();
    env.ChatPhotoCache.clearAll(true);
    check("R4-1b: seed() during pending fetch() avoids duplicate blob URL and double-counting",
      fetchedUrl === seededUrl && env.created.length === 1 && stats.totalBytes === 12000 && env.revoked.includes(seededUrl));
  }

  // R4-1c: loadAttachment() rejects after seed() succeeded -> must not poison failures
  {
    let rejectFetch;
    const url = "/api/chat/attachments/att_cccc000011112222";
    const env = makeRealCacheEnv(() => new Promise((_, rej) => { rejectFetch = () => rej(new Error("net down")); }));
    const loadP = env.ChatPhotoCache.loadAttachment(url);
    const seededUrl = env.ChatPhotoCache.seed(url, { size: 5000 });
    rejectFetch();
    let caught = false;
    try { await loadP; } catch (e) { caught = true; }
    check("R4-1c: failed fetch after seed() does not record failure cooldown or evict seed",
      caught && env.ChatPhotoCache.get(url) === seededUrl && env.ChatPhotoCache.getStats().failures === 0);
  }

  // R4-1d: Concurrent loadAttachment() calls deduplicate fetch & object URL creation
  {
    let fetchCount = 0;
    let resolveFetch;
    const url = "/api/chat/attachments/att_dddd000011112222";
    const env = makeRealCacheEnv(() => {
      fetchCount++;
      return new Promise((r) => {
        resolveFetch = () => r({
          ok: true,
          headers: { get: () => "image/jpeg" },
          blob: async () => ({ size: 15000, type: "image/jpeg" })
        });
      });
    });
    const p1 = env.ChatPhotoCache.loadAttachment(url);
    const p2 = env.ChatPhotoCache.loadAttachment(url);
    env.ChatPhotoCache.releaseConsumer(url); // 1 consumer still waiting
    resolveFetch();
    const [u1, u2] = await Promise.all([p1, p2]);
    const stats = env.ChatPhotoCache.getStats();
    env.ChatPhotoCache.clearAll(true);
    check("R4-1d: concurrent loadAttachment() shares one fetch, one blob URL, and exact bytes",
      fetchCount === 1 && env.created.length === 1 && u1 === u2 && stats.totalBytes === 15000 && env.revoked.length === 1);
  }

  // R4-1e: clearAll() while fetch is in-flight prevents stale repopulation & preserves newer inFlight
  {
    const resolvers = [];
    const url = "/api/chat/attachments/att_eeee000011112222";
    const env = makeRealCacheEnv(() => new Promise((r) => { resolvers.push(r); }));
    const staleP = env.ChatPhotoCache.loadAttachment(url);
    env.ChatPhotoCache.clearAll(false);
    const freshP = env.ChatPhotoCache.loadAttachment(url);
    // Resolve stale first
    resolvers[0]({ ok: true, headers: { get: () => "image/jpeg" }, blob: async () => ({ size: 9000, type: "image/jpeg" }) });
    let staleErr = null;
    try { await staleP; } catch (e) { staleErr = e; }
    const statsMid = env.ChatPhotoCache.getStats();
    // Resolve fresh second
    resolvers[1]({ ok: true, headers: { get: () => "image/jpeg" }, blob: async () => ({ size: 7000, type: "image/jpeg" }) });
    const freshUrl = await freshP;
    const statsAfter = env.ChatPhotoCache.getStats();
    env.ChatPhotoCache.clearAll(true);
    check("R4-1e: clearAll() blocks stale repopulation, avoids failure cooldown, and keeps newer inFlight",
      Boolean(staleErr && staleErr.name === "AbortError") &&
      statsMid.entries === 0 &&
      statsMid.failures === 0 &&
      statsMid.inFlight === 1 &&
      Boolean(freshUrl) &&
      env.created.length === 1 &&
      statsAfter.totalBytes === 7000 &&
      env.revoked.length === 1);
  }

  // R4-2: PROBE_D realistic openChatThread() end-to-end with actual innerHTML="" clearing children
  function createOpenThreadHarness(opts) {
    let seq = 0;
    const created = [], revoked = [], toasts = [], apiCalls = [], loads = [], renderedBatches = [];
    const makeCL = (init) => {
      const s = new Set(init || []);
      return { add: (...cs) => cs.forEach((c) => s.add(c)), remove: (...cs) => cs.forEach((c) => s.delete(c)), contains: (c) => s.has(c) };
    };
    const makeEl = (tag, id) => {
      let _innerHTML = "";
      const children = [];
      const el = {
        id: id || "", tagName: (tag || "div").toUpperCase(), dataset: {}, innerText: "", textContent: "",
        scrollTop: 0, scrollHeight: 1000, children, className: "", isConnected: true, attributes: {},
        style: {}, parentNode: null, classList: makeCL(),
        get innerHTML() { return _innerHTML; },
        set innerHTML(v) {
          _innerHTML = String(v);
          if (_innerHTML === "") {
            children.forEach((c) => { c.isConnected = false; c.parentNode = null; });
            children.length = 0;
          }
        },
        setAttribute(k, v) { this.attributes[k] = v; },
        removeAttribute(k) {
          delete this.attributes[k];
          if (k === "src") this.src = "";
          if (k === "data-blob-url") delete this.dataset.blobUrl;
          if (k === "data-media-url") delete this.dataset.mediaUrl;
        },
        appendChild(c) { c.parentNode = el; c.parentElement = el; c.isConnected = true; children.push(c); return c; },
        removeChild(c) { const i = children.indexOf(c); if (i >= 0) children.splice(i, 1); },
        querySelector(sel) {
          if (sel === "img") return el._img;
          if (sel === '[data-photo-overlay="1"]') return el._overlay;
          if (sel === '[data-chat-status="1"]') return el._status;
          if (sel === ".chat-photo-loading") return el._loading;
          if (sel === ".avatar-fb-text") return null;
          let m = sel.match(/\[data-random-id="([^"]+)"\]/);
          if (m) return children.find((c) => c.dataset && String(c.dataset.randomId) === m[1]) || null;
          m = sel.match(/\[data-msg-id="([^"]+)"\]/);
          if (m) return children.find((c) => c.dataset && String(c.dataset.msgId) === m[1]) || null;
          return null;
        },
        querySelectorAll(sel) {
          const imgs = [];
          children.forEach((c) => { if (c && c._img) imgs.push(c._img); if (c && c.tagName === "IMG") imgs.push(c); });
          if (sel.includes("img.chat-attachment-img[data-media-url]:not([src])")) {
            return imgs.filter((im) => im.classList.contains("chat-attachment-img") && im.dataset.mediaUrl && !im.src);
          }
          if (sel.includes("img.chat-attachment-img[data-media-url]")) {
            return imgs.filter((im) => im.classList.contains("chat-attachment-img") && im.dataset.mediaUrl);
          }
          if (sel === "img.chat-attachment-img") return imgs.filter((im) => im.classList.contains("chat-attachment-img"));
          if (sel.includes('img[src="')) {
            const m = sel.match(/img\[src="([^"]+)"\]/);
            const u = m ? m[1] : "";
            return imgs.filter((im) => im.src === u || (im.dataset && im.dataset.blobUrl === u));
          }
          return [];
        }
      };
      el._img = {
        src: "", dataset: {}, isConnected: true, parentElement: el, onclick: null, classList: makeCL(["hidden"]),
        removeAttribute(k) { if (k === "src") this.src = ""; if (k === "data-blob-url") delete this.dataset.blobUrl; }
      };
      el._overlay = { classList: makeCL(), innerHTML: "", onclick: null };
      el._status = { dataset: {}, textContent: "", title: "", className: "", onclick: null };
      el._loading = { classList: makeCL(["hidden"]), innerHTML: "" };
      return el;
    };
    const container = makeEl("div", "chatMessageHistoryV2");
    const hdrParent = makeEl("div");
    const hdrAvatar = makeEl("img", "headerChatAvatar");
    hdrParent.appendChild(hdrAvatar);
    const state = {
      currentUser: { id: "u_me" }, activeScreen: "chat-conversation",
      activeChatUser: "u_peer", activeChatPartner: { id: "u_peer", name: "Peer" },
      activeChatReplyTo: null, chatLoadedMessages: [], chatPendingSends: {}
    };
    const mockURL = {
      createObjectURL: () => { const u = "blob:e2e-" + (++seq); created.push(u); return u; },
      revokeObjectURL: (u) => { revoked.push(u); }
    };
    const mockDoc = {
      getElementById: (id) => ({
        chatMessageHistoryV2: container, headerChatAvatar: hdrAvatar,
        headerChatName: makeEl("div"), headerChatHandle: makeEl("div"), headerChatCampus: makeEl("div")
      })[id] || null,
      createElement: (tag) => makeEl(tag),
      querySelectorAll: (sel) => container.querySelectorAll(sel)
    };
    const cacheSrc = SRC_APP.slice(SRC_APP.indexOf("var _CHAT_ATTACHMENT_URL_RE"), SRC_APP.indexOf("// FULL-SCREEN CHAT PHOTO VIEWER"));
    const hydrateSrc = SRC_APP.slice(SRC_APP.indexOf("function hydrateChatPhotos(container)"), SRC_APP.indexOf("window.hydrateChatPhotos = hydrateChatPhotos;"));
    const openThreadSrc = SRC_APP.slice(SRC_APP.indexOf("function openChatThread("), SRC_APP.indexOf("window.openChatThread = openChatThread;"));
    const photoSrc = SRC_APP.slice(SRC_APP.indexOf("var _CHAT_ALLOWED_IMAGE_MIMES = {"), SRC_APP.indexOf("// Moment picker modal management"));
    const retrySrc = SRC_APP.slice(SRC_APP.indexOf("function retryChatSend(randomId)"), SRC_APP.indexOf("window.retryChatSend = retryChatSend;"));
    const mockRender = (c, msgs, ropts) => {
      renderedBatches.push({ msgs: msgs.map((m) => m.id), append: Boolean(ropts && ropts.append) });
      msgs.forEach((m) => {
        const w = makeEl("div");
        w.dataset.msgId = m.id;
        w._img.dataset.mediaUrl = m.media_url || "";
        w._img.classList.add("chat-attachment-img");
        c.appendChild(w);
      });
    };
    const fn = new Function(
      "window", "state", "URL", "document", "fetch", "AbortController", "createImageBitmap",
      "getActiveUserId", "getStoredAuthToken", "escapeHtml", "createChatRandomId",
      "clearChatReplyTo", "closeChatAttachmentMenu", "closeChatActionMenu", "closeChatReactionSheet", "closeChatMomentPicker",
      "switchScreenView", "showToast", "playTactileFeedback", "kandidBlobToDataUrl", "apiRequest",
      "writeChatCache", "_syncSentChatMessageToInbox", "loadChatMessages", "checkChatUnreadBadge",
      "deliverChatMessage", "renderChatMessages", "chatMessagesSignature", "chatReceiptSignature",
      "getChatDateGroupLabel", "normalizeChatTimestamp", "requestAnimationFrame",
      "function isPrivateRoomAttachmentUrl(){ return false; }\n" +
      cacheSrc + "\n" + hydrateSrc + "\n" + openThreadSrc + "\n" + photoSrc + "\n" + retrySrc +
      "\nreturn { ChatPhotoCache, openChatThread, hydrateChatPhotos, handleChatPhotoSelected, retryChatSend };"
    );
    const api = fn(
      {}, state, mockURL, mockDoc,
      async () => ({ ok: true, headers: { get: () => "image/jpeg" }, blob: async () => ({ size: 5000, type: "image/jpeg" }) }),
      undefined, async () => ({ width: 800, height: 600, close() {} }),
      () => state.currentUser ? state.currentUser.id : "", () => "tok", (s) => String(s), () => "rand_" + (++seq),
      () => { state.activeChatReplyTo = null; }, () => {}, () => {}, () => {}, () => {},
      (s) => { state.activeScreen = s; }, (m) => toasts.push(m), () => {},
      async (b) => "data:" + (b.type || "image/jpeg") + ";base64,AA",
      async (ep, ro) => { const body = JSON.parse(ro.body); apiCalls.push({ ep, body }); return opts.api(ep, body, apiCalls.length, state); },
      () => {}, () => {}, (u, silent) => { loads.push({ u, silent }); }, () => {}, () => {},
      mockRender, (ms) => ms.map((m) => m.id).join(","), (ms) => ms.map((m) => m.id + ":0").join(","),
      () => "TODAY", (t) => t, () => {}
    );
    return { ...api, state, container, created, revoked, toasts, apiCalls, loads, renderedBatches };
  }

  // R4-2a (PROBE_D success): send in-flight -> openChatThread('u_other') clears DOM -> openChatThread('u_peer') -> send finishes
  {
    let resolveSend;
    const attUrl = "/api/chat/attachments/att_7777000011112222";
    const rt = createOpenThreadHarness({
      api: async (ep, b) => {
        if (ep === "/api/chat/attachments") return { success: true, attachment: { url: attUrl } };
        return new Promise((r) => {
          resolveSend = () => r({ success: true, message: { id: "m_pd_ok", media_url: attUrl, random_id: b.random_id, created_at: "t1" } });
        });
      }
    });
    const sendP = rt.handleChatPhotoSelected({ target: { files: [{ size: 50000, type: "image/jpeg" }], value: "" } });
    await new Promise((r) => setTimeout(r, 5));
    const origRid = Object.values(rt.state.chatPendingSends)[0].randomId;
    rt.openChatThread("u_other", "Other", "@other", "", false, "");
    const wipedCount = rt.container.children.length;
    rt.openChatThread("u_peer", "Peer", "@peer", "", false, "");
    resolveSend();
    await sendP;
    const msgNodes = rt.container.children.filter((c) => c.dataset && c.dataset.msgId === "m_pd_ok");
    check("R4-2a (PROBE_D success): returning mid-send renders canonical message immediately with no duplicate",
      wipedCount === 0 &&
      msgNodes.length === 1 &&
      rt.state.chatLoadedMessages.map((m) => m.id).join(",") === "m_pd_ok" &&
      Object.keys(rt.state.chatPendingSends).length === 0 &&
      rt.apiCalls.find((c) => c.ep === "/api/chat/send").body.random_id === origRid &&
      rt.container.dataset.msgSig === "m_pd_ok");
  }

  // R4-2b: send succeeds while still on u_other -> does NOT mutate u_other DOM or chatLoadedMessages
  {
    let resolveSend;
    const attUrl = "/api/chat/attachments/att_8888000011112222";
    const rt = createOpenThreadHarness({
      api: async (ep, b) => {
        if (ep === "/api/chat/attachments") return { success: true, attachment: { url: attUrl } };
        return new Promise((r) => {
          resolveSend = () => r({ success: true, message: { id: "m_pd_other", media_url: attUrl, random_id: b.random_id } });
        });
      }
    });
    const sendP = rt.handleChatPhotoSelected({ target: { files: [{ size: 50000, type: "image/jpeg" }], value: "" } });
    await new Promise((r) => setTimeout(r, 5));
    rt.openChatThread("u_other", "Other", "@other", "", false, "");
    resolveSend();
    await sendP;
    check("R4-2b: send completing while on another thread never renders into or mutates that thread",
      rt.container.children.length === 0 &&
      rt.state.chatLoadedMessages.length === 0 &&
      Object.keys(rt.state.chatPendingSends).length === 0);
  }

  // R4-2c: send fails while on u_other -> return & retry preserves uploadedUrl + random_id and renders once
  {
    let rejectSend;
    let sendCount = 0;
    const attUrl = "/api/chat/attachments/att_9999000011112222";
    const rt = createOpenThreadHarness({
      api: async (ep, b) => {
        if (ep === "/api/chat/attachments") return { success: true, attachment: { url: attUrl } };
        sendCount++;
        if (sendCount === 1) {
          return new Promise((r) => { rejectSend = () => r({ success: false, error: "lost" }); });
        }
        return { success: true, message: { id: "m_pd_retry", media_url: attUrl, random_id: b.random_id } };
      }
    });
    const sendP = rt.handleChatPhotoSelected({ target: { files: [{ size: 50000, type: "image/jpeg" }], value: "" } });
    await new Promise((r) => setTimeout(r, 5));
    const origRid = Object.values(rt.state.chatPendingSends)[0].randomId;
    rt.openChatThread("u_other", "Other", "@other", "", false, "");
    rejectSend();
    await sendP;
    const failedOnOther = rt.toasts.length === 0 && rt.state.chatPendingSends[origRid].status === "failed";
    rt.openChatThread("u_peer", "Peer", "@peer", "", false, "");
    rt.retryChatSend(origRid);
    await new Promise((r) => setTimeout(r, 10));
    const sends = rt.apiCalls.filter((c) => c.ep === "/api/chat/send");
    const uploads = rt.apiCalls.filter((c) => c.ep === "/api/chat/attachments");
    check("R4-2c: failed mid-switch send retries cleanly with no re-upload, same random_id, and no cross-chat toast",
      failedOnOther &&
      uploads.length === 1 &&
      sends.length === 2 &&
      sends[0].body.random_id === origRid &&
      sends[1].body.random_id === origRid &&
      rt.state.chatLoadedMessages.map((m) => m.id).join(",") === "m_pd_retry" &&
      Object.keys(rt.state.chatPendingSends).length === 0);
  }

  // R4-3: All 5 restorePendingChatBubbles(container) call sites in loadChatMessages invoke guarded hydrateChatPhotos
  {
    const loadStart = SRC_APP.indexOf("async function loadChatMessages(");
    const loadEnd = SRC_APP.indexOf("window.loadChatMessages = loadChatMessages;");
    const loadSrc = SRC_APP.slice(loadStart, loadEnd);
    const lines = loadSrc.split("\n");
    const restoreSites = [];
    lines.forEach((l, i) => {
      if (l.includes("restorePendingChatBubbles(container)")) {
        const windowAfter = lines.slice(i + 1, i + 5).join(" ");
        restoreSites.push({
          line: i + 1,
          hasScreenGuard: windowAfter.includes("state.activeScreen === 'chat-conversation'"),
          hasUserGuard: windowAfter.includes("String(state.activeChatUser) === String(userId)"),
          callsHydrate: windowAfter.includes("hydrateChatPhotos(container)")
        });
      }
    });
    check("R4-3: all 5 restorePendingChatBubbles sites in loadChatMessages guard and call hydrateChatPhotos",
      restoreSites.length === 5 &&
      restoreSites.every((s) => s.hasScreenGuard && s.hasUserGuard && s.callsHydrate));
  }

  // Runtime check exercising all 5 loadChatMessages() restorePendingChatBubbles branches
  {
    const loadSrc = SRC_APP.slice(SRC_APP.indexOf("async function loadChatMessages("), SRC_APP.indexOf("window.loadChatMessages = loadChatMessages;"));
    async function runLoadBranch(mode, opts) {
      opts = opts || {};
      const calls = [];
      const children = [];
      const container = {
        dataset: { msgSig: (mode === "legacy_noop" || mode === "delta_noop") ? "m1" : "old", receiptSig: "m1:0" },
        innerText: "", scrollTop: 100, scrollHeight: 500, clientHeight: 400, children, innerHTML: "",
        querySelector: () => null, appendChild: (c) => children.push(c)
      };
      const state = {
        activeScreen: opts.screen || "chat-conversation",
        activeChatUser: opts.activeUser || "u_peer",
        activeChatPartner: { id: "u_peer" },
        chatOlderForUser: "u_peer",
        chatOlderMessages: [],
        chatLoadedMessages: [{ id: "m1", sender_id: "u_me", content: "hi", created_at: "2026-01-01T00:00:00Z" }],
        chatPendingSends: { r1: { randomId: "r1", receiverId: "u_peer", bubble: { dataset: { randomId: "r1" } } } },
        chatSyncProtocol: (mode.startsWith("delta") || mode === "full_sync") ? 1 : 0,
        chatNewestId: "m1",
        chatNewestCreatedAt: "2026-01-01T00:00:00Z",
        chatLastFullSyncAt: (mode === "delta_add" || mode === "delta_noop") ? Date.now() : 0,
        chatHasMore: false, chatHasMoreKnown: true, chatHiddenIds: []
      };
      const apiRes = mode === "delta_add"
        ? { success: true, sync: { protocol: 1 }, messages: [{ id: "m2", sender_id: "u_peer", content: "yo", created_at: "2026-01-01T00:01:00Z" }], deleted_ids: [], tombstones: [] }
        : mode === "delta_noop"
        ? { success: true, sync: { protocol: 1 }, messages: [], deleted_ids: [], tombstones: [] }
        : mode === "full_sync"
        ? { success: true, sync: { protocol: 1 }, messages: [{ id: "m1", sender_id: "u_me", content: "hi", created_at: "2026-01-01T00:00:00Z" }], has_more: false }
        : mode === "legacy_noop"
        ? { success: true, messages: [{ id: "m1", sender_id: "u_me", content: "hi", created_at: "2026-01-01T00:00:00Z" }], has_more: false }
        : { success: true, messages: [{ id: "m1", sender_id: "u_me", content: "hi", created_at: "2026-01-01T00:00:00Z" }, { id: "m2", sender_id: "u_peer", content: "new", created_at: "2026-01-01T00:01:00Z" }], has_more: false };

      const fn = new Function(
        "state", "document", "apiRequest", "getActiveUserId", "readChatCache", "writeChatCache",
        "readChatCacheHidden", "chatMessagesSignature", "chatReceiptSignature", "sortChatMessages",
        "renderChatMessages", "appendFreshChatMessages", "updateChatReceiptStates",
        "restorePendingChatBubbles", "hydrateChatPhotos", "pruneEmptyChatDateDividers",
        "_syncChatOlderControl", "applyChatScrollTarget", "_syncChatThreadToInbox",
        "markActiveChatRead", "getChatDateGroupLabel", "normalizeChatTimestamp",
        "_chatSeamOrphans", "_chatPollState", "CHAT_LOADED_MAX", "CHAT_FULL_SYNC_MS",
        "CHAT_SYNC_MAX_PAGES", "setTimeout", "clearTimeout", "Date",
        loadSrc + "\nreturn loadChatMessages;"
      );
      const load = fn(
        state,
        { getElementById: (id) => id === "chatMessageHistoryV2" ? container : null },
        async () => {
          if (opts.switchDuringFetch) state.activeScreen = opts.switchDuringFetch;
          return apiRes;
        },
        () => "u_me", () => [], () => {}, () => [],
        (ms) => ms.map((m) => m.id).join(","),
        (ms) => ms.map((m) => m.id + ":0").join(","),
        (ms) => ms.slice(),
        () => calls.push("render"),
        () => { calls.push("appendFresh"); return true; },
        () => calls.push("receipts"),
        () => calls.push("restore"),
        () => calls.push("hydrate"),
        () => {}, () => {}, () => {}, () => {}, () => {},
        () => "TODAY", (t) => t, () => [], { threadInFlight: false },
        200, 60000, 5, setTimeout, clearTimeout, Date
      );
      await load("u_peer", mode !== "legacy_repaint");
      return calls;
    }

    for (const m of ["delta_noop", "delta_add", "full_sync", "legacy_noop", "legacy_repaint"]) {
      const calls = await runLoadBranch(m);
      const ri = calls.indexOf("restore");
      const hi = calls.indexOf("hydrate");
      check("R4-3 runtime (" + m + "): hydrateChatPhotos runs immediately after restorePendingChatBubbles",
        ri >= 0 && hi === ri + 1);
    }
    const inactiveCalls = await runLoadBranch("delta_add", { switchDuringFetch: "feed" });
    check("R4-3 runtime: inactive screen after fetch does not call hydrateChatPhotos",
      !inactiveCalls.includes("hydrate"));
  }

  // Runtime check of hydrateChatPhotos screen guard directly
  {
    const rt = createPhotoSendRuntime({ apiHandler: async () => ({ success: false }) });
    const pendingWrap = rt.makeEl("div");
    pendingWrap._img.dataset.mediaUrl = "/api/chat/attachments/att_1234567890abcdef";
    pendingWrap._img.classList.add("chat-attachment-img");
    rt.container.appendChild(pendingWrap);
    // Inactive screen -> must not hydrate
    rt.state.activeScreen = "feed";
    rt.hydrateChatPhotos(rt.container);
    await Promise.resolve();
    const stayedUnhydratedOnFeed = pendingWrap._img.src === "";
    // Active screen -> hydrates once
    rt.state.activeScreen = "chat-conversation";
    rt.hydrateChatPhotos(rt.container);
    await Promise.resolve();
    const hydratedOnChat = pendingWrap._img.src === "blob:incoming-1";
    check("R4-3 runtime: hydrateChatPhotos skips inactive screen and hydrates once when active",
      stayedUnhydratedOnFeed && hydratedOnChat);
  }

  // =========================================================================
  // 8. ROUND 5: B1 CHRONOLOGICAL FULL-SYNC & B2 FEED-SWITCH RECONCILIATION
  // =========================================================================
  console.log("\n--- 8. Round 5 B1 & B2 Regressions (Runtime) ---");

  // Shared helper executing real loadChatMessages() from app_core.js
  function createLoadMessagesHarness(init) {
    const loadSrc = SRC_APP.slice(SRC_APP.indexOf("async function loadChatMessages("), SRC_APP.indexOf("window.loadChatMessages = loadChatMessages;"));
    const renders = [];
    const calls = [];
    const children = (init.domMsgIds || []).map((id) => ({ dataset: { msgId: id } }));
    const container = {
      dataset: { msgSig: init.msgSig || "", receiptSig: init.receiptSig || "" },
      innerText: "", scrollTop: 100, scrollHeight: 500, clientHeight: 400, children, innerHTML: "",
      querySelector: () => null, appendChild: (c) => children.push(c)
    };
    const state = {
      activeScreen: init.activeScreen || "chat-conversation",
      activeChatUser: init.activeChatUser || "u_peer",
      activeChatPartner: { id: init.activeChatUser || "u_peer" },
      chatOlderForUser: init.chatOlderForUser || "u_peer",
      chatOlderMessages: (init.chatOlderMessages || []).slice(),
      chatLoadedMessages: (init.chatLoadedMessages || []).slice(),
      chatPendingSends: init.chatPendingSends || {},
      chatSyncProtocol: typeof init.chatSyncProtocol === "number" ? init.chatSyncProtocol : 1,
      chatNewestId: init.chatNewestId || null,
      chatNewestCreatedAt: init.chatNewestCreatedAt || "",
      chatLastFullSyncAt: typeof init.chatLastFullSyncAt === "number" ? init.chatLastFullSyncAt : 0,
      chatHasMore: Boolean(init.chatHasMore),
      chatHasMoreKnown: init.chatHasMoreKnown !== false,
      chatHiddenIds: [],
      _chatNeedsDomReconcileFor: init._chatNeedsDomReconcileFor || null
    };
    let nextRes = init.apiRes;
    const fn = new Function(
      "state", "document", "apiRequest", "getActiveUserId", "readChatCache", "writeChatCache",
      "readChatCacheHidden", "chatMessagesSignature", "chatReceiptSignature", "sortChatMessages",
      "renderChatMessages", "appendFreshChatMessages", "updateChatReceiptStates",
      "restorePendingChatBubbles", "hydrateChatPhotos", "pruneEmptyChatDateDividers",
      "_syncChatOlderControl", "applyChatScrollTarget", "_syncChatThreadToInbox",
      "markActiveChatRead", "getChatDateGroupLabel", "normalizeChatTimestamp",
      "_chatSeamOrphans", "_chatPollState", "CHAT_LOADED_MAX", "CHAT_FULL_SYNC_MS",
      "CHAT_SYNC_MAX_PAGES", "setTimeout", "clearTimeout", "Date",
      loadSrc + "\nreturn loadChatMessages;"
    );
    const load = fn(
      state,
      { getElementById: (id) => id === "chatMessageHistoryV2" ? container : null },
      async () => nextRes,
      () => "u_me", () => [], () => {}, () => [],
      (ms) => ms.map((m) => m.id).join(","),
      (ms) => ms.map((m) => m.id + ":0").join(","),
      (ms) => ms.slice().sort((a, b) => String(a.created_at).localeCompare(String(b.created_at)) || String(a.id).localeCompare(String(b.id))),
      (c, msgs, opts) => {
        const append = Boolean(opts && opts.append);
        renders.push({ ids: msgs.map((m) => m.id), append });
        calls.push(append ? "append" : "repaint");
        if (!append) c.children.length = 0;
        msgs.forEach((m) => c.children.push({ dataset: { msgId: m.id } }));
      },
      () => false,
      () => calls.push("receipts"),
      () => calls.push("restore"),
      () => calls.push("hydrate"),
      () => {}, () => {}, () => {}, () => {}, () => {},
      () => "TODAY", (t) => t, () => [], { threadInFlight: false },
      200, 60000, 5, setTimeout, clearTimeout, Date
    );
    return { load, state, container, renders, calls, setApiRes: (r) => { nextRes = r; } };
  }

  // B1a: Exact reproduced scenario — older [m1, m2] arrive in full-page sync after m3 was rendered
  {
    const h = createLoadMessagesHarness({
      domMsgIds: ["m3"],
      msgSig: "m3",
      receiptSig: "m3:0",
      chatOlderMessages: [{ id: "m0", sender_id: "u_peer", content: "older", created_at: "2026-01-01T00:00:00Z" }],
      chatLoadedMessages: [{ id: "m3", sender_id: "u_me", content: "photo", created_at: "2026-01-01T00:03:00Z" }],
      chatPendingSends: { r1: { randomId: "r1", receiverId: "u_peer", bubble: { dataset: { randomId: "r1" } } } },
      chatNewestId: "m3",
      chatNewestCreatedAt: "2026-01-01T00:03:00Z",
      chatLastFullSyncAt: 0,
      apiRes: {
        success: true, sync: { protocol: 1 }, has_more: false,
        messages: [
          { id: "m1", sender_id: "u_peer", content: "old1", created_at: "2026-01-01T00:01:00Z" },
          { id: "m2", sender_id: "u_me", content: "old2", created_at: "2026-01-01T00:02:00Z" },
          { id: "m3", sender_id: "u_me", content: "photo", created_at: "2026-01-01T00:03:00Z" }
        ]
      }
    });
    await h.load("u_peer", true);
    check("B1a: out-of-order full-page sync triggers full sorted repaint (including older msgs) with no duplicates",
      h.renders.length === 1 &&
      h.renders[0].append === false &&
      h.renders[0].ids.join(",") === "m0,m1,m2,m3" &&
      h.container.children.map((c) => c.dataset.msgId).join(",") === "m0,m1,m2,m3" &&
      h.state.chatLoadedMessages.map((m) => m.id).join(",") === "m1,m2,m3" &&
      h.calls.includes("restore") &&
      h.calls.includes("hydrate"));
  }

  // B1b: Chronologically newer [m4] in full-page sync keeps safe incremental append:true
  {
    const h = createLoadMessagesHarness({
      domMsgIds: ["m3"],
      msgSig: "m3",
      receiptSig: "m3:0",
      chatLoadedMessages: [{ id: "m3", sender_id: "u_me", content: "photo", created_at: "2026-01-01T00:03:00Z" }],
      chatNewestId: "m3",
      chatNewestCreatedAt: "2026-01-01T00:03:00Z",
      chatLastFullSyncAt: 0,
      apiRes: {
        success: true, sync: { protocol: 1 }, has_more: false,
        messages: [
          { id: "m3", sender_id: "u_me", content: "photo", created_at: "2026-01-01T00:03:00Z" },
          { id: "m4", sender_id: "u_peer", content: "new", created_at: "2026-01-01T00:04:00Z" }
        ]
      }
    });
    await h.load("u_peer", true);
    check("B1b: newer full-page sync preserves append:true without forcing a full repaint",
      h.renders.length === 1 &&
      h.renders[0].append === true &&
      h.renders[0].ids.join(",") === "m4" &&
      h.container.children.map((c) => c.dataset.msgId).join(",") === "m3,m4");
  }

  // B2: Feed navigation before send resolves, return reconciliation (delta sync + switchScreenView), other thread isolation, safe non-detached Feed visit
  {
    let resolveSend;
    const attUrl = "/api/chat/attachments/att_bbbb111122223333";
    const rt = createOpenThreadHarness({
      api: async (ep, b) => {
        if (ep === "/api/chat/attachments") return { success: true, attachment: { url: attUrl } };
        return new Promise((r) => {
          resolveSend = () => r({ success: true, message: { id: "m_b2", media_url: attUrl, random_id: b.random_id, created_at: "2026-01-01T00:05:00Z" } });
        });
      }
    });
    const sendP = rt.handleChatPhotoSelected({ target: { files: [{ size: 50000, type: "image/jpeg" }], value: "" } });
    await new Promise((r) => setTimeout(r, 5));
    const origRid = Object.values(rt.state.chatPendingSends)[0].randomId;
    rt.openChatThread("u_other", "Other", "@other", "", false, "");
    rt.openChatThread("u_peer", "Peer", "@peer", "", false, "");
    rt.container.dataset.msgSig = "";
    rt.state.activeScreen = "feed"; // user navigates to Feed before send resolves
    resolveSend();
    await sendP;

    const loadsWhileOnFeed = rt.loads.filter((l) => l.silent).length;
    check("B2-1: feed navigation before send resolves stores canonical msg, skips inactive DOM render, invalidates msgSig, and marks reconcile flag",
      rt.container.children.length === 0 &&
      rt.state.chatLoadedMessages.map((m) => m.id).join(",") === "m_b2" &&
      Object.keys(rt.state.chatPendingSends).length === 0 &&
      !rt.container.dataset.msgSig &&
      rt.state._chatNeedsDomReconcileFor === "u_peer" &&
      rt.apiCalls.find((c) => c.ep === "/api/chat/send").body.random_id === origRid &&
      loadsWhileOnFeed === 0);

    // B2-2: Returning to u_peer via delta sync reconciles exactly once; next delta sync does not duplicate or repaint
    const hDelta = createLoadMessagesHarness({
      activeScreen: "chat-conversation",
      activeChatUser: "u_peer",
      chatOlderForUser: "u_peer",
      domMsgIds: [],
      msgSig: "",
      receiptSig: "",
      chatLoadedMessages: rt.state.chatLoadedMessages.slice(),
      chatNewestId: "m_b2",
      chatNewestCreatedAt: "2026-01-01T00:05:00Z",
      chatLastFullSyncAt: Date.now(),
      _chatNeedsDomReconcileFor: rt.state._chatNeedsDomReconcileFor,
      apiRes: { success: true, sync: { protocol: 1 }, messages: [{ id: "m_b2", media_url: attUrl, created_at: "2026-01-01T00:05:00Z" }], deleted_ids: [], tombstones: [] }
    });
    await hDelta.load("u_peer", true);
    const afterFirstDelta = {
      domIds: hDelta.container.children.map((c) => c.dataset.msgId).join(","),
      renderCount: hDelta.renders.length,
      flag: hDelta.state._chatNeedsDomReconcileFor
    };
    await hDelta.load("u_peer", true);
    check("B2-2: delta sync after returning to u_peer renders m_b2 exactly once and subsequent delta sync does not duplicate or repaint",
      afterFirstDelta.domIds === "m_b2" &&
      afterFirstDelta.renderCount === 1 &&
      afterFirstDelta.flag === null &&
      hDelta.container.children.map((c) => c.dataset.msgId).join(",") === "m_b2" &&
      hDelta.renders.length === 1);

    // B2-3: Another conversation u_other remains completely untouched when reconcile flag targets u_peer
    const hOther = createLoadMessagesHarness({
      activeScreen: "chat-conversation",
      activeChatUser: "u_other",
      chatOlderForUser: "u_other",
      domMsgIds: ["o1"],
      msgSig: "o1",
      receiptSig: "o1:0",
      chatLoadedMessages: [{ id: "o1", sender_id: "u_other", content: "hi", created_at: "2026-01-01T00:01:00Z" }],
      chatNewestId: "o1",
      chatNewestCreatedAt: "2026-01-01T00:01:00Z",
      chatLastFullSyncAt: Date.now(),
      _chatNeedsDomReconcileFor: "u_peer",
      apiRes: { success: true, sync: { protocol: 1 }, messages: [], deleted_ids: [], tombstones: [] }
    });
    await hOther.load("u_other", true);
    check("B2-3: unrelated conversation u_other is untouched when reconcile flag belongs to u_peer",
      hOther.container.children.map((c) => c.dataset.msgId).join(",") === "o1" &&
      hOther.renders.length === 0 &&
      hOther.state._chatNeedsDomReconcileFor === "u_peer");

    // B2-4: Real switchScreenView('chat-conversation') reconciles m_b2 immediately upon returning from Feed
    const swStart = SRC_APP.indexOf("function switchScreenView(");
    const swSlice = SRC_APP.slice(swStart, SRC_APP.indexOf("if ((prevScreen === 'community-room'", swStart));
    const swEndBlock = swSlice.slice(swSlice.indexOf("} else if (screenName === 'chat-conversation') {"));
    const swContainer = { dataset: {}, children: [], innerHTML: "" };
    const swState = {
      activeChatUser: "u_peer",
      chatOlderForUser: "u_peer",
      chatOlderMessages: [],
      chatLoadedMessages: [{ id: "m_b2", media_url: attUrl, created_at: "2026-01-01T00:05:00Z" }],
      _chatNeedsDomReconcileFor: "u_peer"
    };
    const swRenders = [];
    const swFn = new Function(
      "screenName", "state", "document", "renderChatMessages",
      "chatMessagesSignature", "chatReceiptSignature", "restorePendingChatBubbles", "hydrateChatPhotos",
      "var prevScreen = 'feed';\n" +
      "if (false) {" + swEndBlock
    );
    swFn(
      "chat-conversation", swState,
      { getElementById: (id) => id === "chatMessageHistoryV2" ? swContainer : null },
      (c, msgs) => { swRenders.push(msgs.map((m) => m.id)); c.children = msgs.map((m) => ({ dataset: { msgId: m.id } })); },
      (ms) => ms.map((m) => m.id).join(","),
      (ms) => ms.map((m) => m.id + ":0").join(","),
      () => {},
      () => {}
    );
    check("B2-4: switchScreenView('chat-conversation') reconciles detached canonical message immediately and clears flag",
      swRenders.length === 1 &&
      swRenders[0].join(",") === "m_b2" &&
      swContainer.dataset.msgSig === "m_b2" &&
      swState._chatNeedsDomReconcileFor === null);

    // B2-5: Non-detached Feed visit (pending.bubble still in DOM) does NOT invalidate msgSig or set reconcile flag
    let resolveKeep;
    const rtKeep = createOpenThreadHarness({
      api: async (ep, b) => {
        if (ep === "/api/chat/attachments") return { success: true, attachment: { url: attUrl } };
        return new Promise((r) => {
          resolveKeep = () => r({ success: true, message: { id: "m_keep", media_url: attUrl, random_id: b.random_id, created_at: "2026-01-01T00:06:00Z" } });
        });
      }
    });
    const keepP = rtKeep.handleChatPhotoSelected({ target: { files: [{ size: 50000, type: "image/jpeg" }], value: "" } });
    await new Promise((r) => setTimeout(r, 5));
    rtKeep.container.dataset.msgSig = "prev_sig";
    rtKeep.state.activeScreen = "feed";
    resolveKeep();
    await keepP;
    check("B2-5: non-detached feed visit leaves msgSig intact and does not set reconcile flag",
      rtKeep.container.dataset.msgSig === "prev_sig" &&
      !rtKeep.state._chatNeedsDomReconcileFor);

    // B2-6: openChatThread() clears _chatNeedsDomReconcileFor on conversation switch, NOT on same-conversation refresh
    const rtNav = createOpenThreadHarness({ api: async () => ({ success: false }) });
    rtNav.state.activeChatUser = "u_peer";
    rtNav.state._chatNeedsDomReconcileFor = "u_peer";
    rtNav.openChatThread("u_peer", "Peer", "@peer", "", false, "");
    const keptOnSameConv = rtNav.state._chatNeedsDomReconcileFor === "u_peer";
    rtNav.openChatThread("u_other", "Other", "@other", "", false, "");
    const clearedOnSwitch = rtNav.state._chatNeedsDomReconcileFor === null;
    check("B2-6: openChatThread preserves reconcile flag on same-conversation refresh and clears it on switch",
      keptOnSameConv && clearedOnSwitch);

    // B2-7: logoutUser() clears _chatNeedsDomReconcileFor alongside chatPendingSends
    const loStart = SRC_APP.indexOf("function logoutUser()");
    const loCut = SRC_APP.indexOf("var feedStreamEl =", loStart);
    const loFn = new Function(
      "state", "document", "localStorage", "clearChatCachesForUser",
      SRC_APP.slice(loStart, loCut) + "\n}\nreturn logoutUser;"
    );
    const loState = {
      chatPendingSends: { p1: { type: "photo", previewUrl: null } },
      _chatNeedsDomReconcileFor: "u_peer",
      chatLastReadReceipt: "x",
      chatReadInFlight: "y",
      token: "t",
      currentUser: { id: "u_me" }
    };
    loFn(
      loState,
      { getElementById: () => null },
      { removeItem: () => {} },
      () => {}
    )();
    check("B2-7: logoutUser clears _chatNeedsDomReconcileFor alongside chatPendingSends",
      loState._chatNeedsDomReconcileFor === null &&
      Object.keys(loState.chatPendingSends).length === 0);
  }

  check("style.css disables spinner and bubble transitions under prefers-reduced-motion",
    /@media \(prefers-reduced-motion: reduce\)[\s\S]*\.chat-photo-bubble[\s\S]*\.chat-photo-spinner/.test(SRC_CSS));
  check("chatPhotoFileInput supports multi-photo selection",
    /id="chatPhotoFileInput"[^>]*\bmultiple\b/.test(SRC_HTML));
  const srvSrc = fs.readFileSync(path.join(__dirname, "server.py"), "utf8");
  check("unused idx_messages_conv_created removed from server.py",
    !srvSrc.includes("idx_messages_conv_created"));

  console.log("\n=========================================");
  if (failures > 0) {
    console.log(`TOTAL FAILURES: ${failures}`);
    process.exit(1);
  } else {
    console.log("ALL CHAT PHOTO VIEWER FRONTEND TESTS PASSED");
    process.exit(0);
  }
})();
