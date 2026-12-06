#!/usr/bin/env node
/*
 * Phase 1 before/after measurement harness.
 *
 * Loads the ORIGINAL app_core.js (git a8f3f99) and the WORKING TREE app_core.js,
 * executes the same real functions under identical fake-DOM/stub conditions, and
 * prints deterministic operation counts. These are measured counts from the real
 * code. Wall-clock timings are deliberately excluded: a fake DOM cannot represent
 * real layout/paint cost, so only operation counts are reported.
 */
const fs = require("fs");
const path = require("path");
const { execSync } = require("child_process");

const NEW_SRC = fs.readFileSync(path.join(__dirname, "app_core.js"), "utf8");
const OLD_SRC = execSync("git show a8f3f99:app_core.js", {
  cwd: __dirname,
  maxBuffer: 64 * 1024 * 1024,
}).toString();

function between(src, start, end) {
  const a = src.indexOf(start);
  const b = src.indexOf(end, a + start.length);
  if (a < 0 || b < 0) throw new Error("marker missing: " + start);
  return src.slice(a + start.length, b);
}
function slice(src, start, end) {
  const a = src.indexOf(start);
  const b = src.indexOf(end, a + start.length);
  if (a < 0 || b < 0) throw new Error("marker missing: " + start);
  return src.slice(a, b);
}

// ------------------------------------------------------------- fake DOM
let domWrites = 0;
let nodesCreated = 0;

function makeNode(tag) {
  const n = {
    tagName: tag, children: [], parentNode: null, attributes: {}, listeners: {},
    dataset: {}, className: "", _innerHTML: "",
    setAttribute(k, v) { this.attributes[k] = v; },
    appendChild(c) { if (c.parentNode) c.parentNode.removeChild(c); c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) { const i = this.children.indexOf(c); if (i >= 0) this.children.splice(i, 1); c.parentNode = null; return c; },
    addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); },
    querySelector() { return null; },
  };
  Object.defineProperty(n, "innerHTML", {
    get() { return n._innerHTML; },
    set(v) { n._innerHTML = String(v); domWrites++; n.children = []; },
  });
  Object.defineProperty(n, "innerText", { get() { return n._innerHTML.replace(/<[^>]*>/g, " "); } });
  return n;
}
const doc = {
  hidden: false,
  hasFocus: () => true,
  createElement: (t) => { nodesCreated++; return makeNode(t); },
};
const storage = { getItem: () => null, setItem: () => {}, removeItem: () => {}, length: 0, key: () => null };
const escapeHtml = (s) => String(s == null ? "" : s);
const noop = () => {};

// ---------------------------------------------------------------- poller
function pollerBody(src) {
  return between(src, "window.chatSyncGlobalInterval = setInterval(function() {", "}, 2500);");
}
function simulatePolling(src) {
  const state = { activeScreen: "chat-home", activeChatUser: "u_b", currentUser: { id: "u_a" } };
  const body = new Function("state", "document", "_chatBadgePollDue", "checkChatUnreadBadge",
    "loadChatMessages", "loadChatConversations", pollerBody(src));
  const pollState = { unreadInFlight: false, unreadLastAt: 0 };
  let due = () => true;
  if (src === NEW_SRC) {
    due = new Function("state", "_chatPollState",
      slice(src, "function _chatScreenName() {", "var CHAT_CACHE_PREFIX = ") +
      "\nreturn _chatBadgePollDue;")(state, pollState);
  }
  const results = {};
  const realNow = Date.now;
  for (const screen of ["chat-conversation", "chat-home", "feed"]) {
    let clock = 1_000_000;
    Date.now = () => clock;
    pollState.unreadLastAt = 0;
    pollState.unreadInFlight = false;
    const counts = { ticks: 24, badge_calls: 0, thread_calls: 0, inbox_calls: 0, http_requests: 0 };
    state.activeScreen = screen;
    for (let i = 0; i < 24; i++) {
      body(state, { hidden: false }, due,
        () => { counts.badge_calls++; counts.http_requests += 2; pollState.unreadLastAt = Date.now(); },
        () => { counts.thread_calls++; counts.http_requests += 1; },
        () => { counts.inbox_calls++; counts.http_requests += 1; });
      clock += 2500;
    }
    results[screen] = counts;
  }
  Date.now = realNow;
  return results;
}

// ------------------------------------------------------- inbox rendering
function renderHarness(src) {
  // Phase 1 extracts the row view/HTML helpers above the renderer; include them.
  const start = src.indexOf("function _chatConversationView") !== -1
    ? "function _chatConversationView(c) {"
    : "function renderChatConversations(convos, filterQuery = '') {";
  const block = slice(src, start, "async function startNewChatFromConnections() {");
  return new Function("document", "escapeHtml", "formatChatTime", "setChatHomeState", "openChatThread",
    block + "\nreturn renderChatConversations;")(doc, escapeHtml, () => "5m", noop, noop);
}
function conversations(n) {
  const out = [];
  for (let i = 0; i < n; i++) {
    out.push({
      participant: { id: "u_" + i, name: "User " + i, handle: "u" + i, avatar_url: "https://x/a" + i + ".jpg", campus: "North", is_online: false },
      last_message: { preview: "hello " + i, type: "text", created_at: "2026-01-01T10:00:00" },
      unread_count: 0,
    });
  }
  return out;
}
function measureInbox(src) {
  const listContainer = makeNode("div");
  doc.getElementById = () => listContainer;
  const render = renderHarness(src);

  let w = domWrites, n = nodesCreated;
  render(conversations(30));
  const firstPaintWrites = domWrites - w;
  const firstPaintNodes = nodesCreated - n;

  w = domWrites; n = nodesCreated;
  for (let i = 0; i < 5; i++) render(conversations(30));
  const unchangedWrites = domWrites - w;
  const unchangedNodes = nodesCreated - n;

  w = domWrites;
  const changed = conversations(30);
  changed[3].last_message.preview = "brand new message";
  render(changed);
  const oneChangeWrites = domWrites - w;

  return {
    rows: 30,
    first_paint_row_writes: firstPaintWrites,
    row_nodes_created_first_paint: firstPaintNodes,
    row_writes_over_5_unchanged_polls: unchangedWrites,
    row_nodes_created_over_5_unchanged_polls: unchangedNodes,
    row_writes_for_1_changed_conversation: oneChangeWrites,
  };
}

// ------------------------------------------------------ thread + receipts
function threadHarness(src, deps) {
  const fn = slice(src, "async function loadChatMessages(userId, isSilent = false) {", "window.loadChatMessages = loadChatMessages;");
  const params = ["state", "document", "apiRequest", "getActiveUserId", "readChatCache", "writeChatCache",
    "renderChatMessages", "appendFreshChatMessages", "restorePendingChatBubbles", "scrollChatToBottom",
    "markActiveChatRead", "chatMessagesSignature", "chatReceiptSignature", "updateChatReceiptStates", "_chatPollState"];
  return new Function(...params, fn + "\nreturn loadChatMessages;")(
    deps.state, deps.document, deps.api, () => "u_a", () => [], noop,
    deps.render, deps.append, noop, noop, noop,
    deps.sig, deps.receiptSig, deps.patch, deps.poll);
}
async function measureReceipts(src) {
  const base = [
    { id: "m1", sender_id: "u_b", receiver_id: "u_a", content: "hi", created_at: "2026-01-01T00:00:00", read_at: null, reactions: [] },
    { id: "m2", sender_id: "u_a", receiver_id: "u_b", content: "yo", created_at: "2026-01-01T00:00:01", read_at: null, reactions: [] },
  ];
  const sigBlock = between(src, "var CHAT_CACHE_PREFIX =", "function isUserOnline(");
  const hasReceiptSig = sigBlock.indexOf("function chatReceiptSignature") !== -1;
  const sigs = new Function("state", "getActiveUserId", "localStorage", "renderChatMessages",
    sigBlock + "\nreturn { chatMessagesSignature, chatReceiptSignature: " +
    (hasReceiptSig ? "chatReceiptSignature" : "null") + " };")(
    { chatPendingSends: {} }, () => "u_a", storage, noop);
  const receiptSig = sigs.chatReceiptSignature || (() => "");

  const history = makeNode("div");
  history.scrollTop = 120;
  history.clientHeight = 500;
  history.scrollHeight = 900;
  history.dataset.msgSig = sigs.chatMessagesSignature(base);
  history.dataset.receiptSig = receiptSig(base);

  let renders = 0, appends = 0, patches = 0;
  const state = {
    activeChatUser: "u_b", activeScreen: "chat-conversation", chatOlderForUser: "u_b",
    chatLoadedMessages: base, chatOlderMessages: [], chatHasMore: true, chatOldestId: "m1",
    chatMyId: "u_a", chatPartnerId: "u_b", chatPendingSends: {},
  };
  const api = async () => ({
    success: true, resolved_chat_id: "u_b",
    messages: base.map((m) => Object.assign({}, m, m.id === "m2" ? { read_at: "2026-01-01T00:00:09" } : {})),
  });
  const fn = threadHarness(src, {
    state, document: { getElementById: () => history }, api,
    render: () => { renders++; }, append: () => { appends++; return false; },
    sig: sigs.chatMessagesSignature, receiptSig,
    patch: () => { patches++; return true; },
    poll: { threadInFlight: false },
  });
  await fn("u_b", true);
  return {
    full_thread_repaints: renders,
    append_path_invocations: appends,
    in_place_receipt_patches: patches,
  };
}

// -------------------------------------------------------- concurrency
function measureConcurrency(src) {
  const poll = { unreadInFlight: false, unreadLastAt: 0, inboxInFlight: false, threadInFlight: false, foregroundAt: 0 };
  const started = { badge: 0, inbox: 0, thread: 0 };
  const never = (url) => {
    const u = String(url || "");
    if (u.indexOf("/api/chat/conversations") !== -1) started.inbox++;
    else if (u.indexOf("/api/chat/messages") !== -1) started.thread++;
    else started.badge++;
    return new Promise(() => {});
  };

  const badgeFn = slice(src, "async function checkChatUnreadBadge() {", "window.checkChatUnreadBadge = checkChatUnreadBadge;");
  const badge = new Function("state", "_chatPollState", "apiRequest", "document", "sessionStorage",
    badgeFn + "\nreturn checkChatUnreadBadge;")(
    { currentUser: { id: "u_a" } }, poll, never, { hidden: false, getElementById: () => null }, storage);

  const inboxFn = slice(src, "async function loadChatConversations(isSilent = false) {", "window.loadChatConversations = loadChatConversations;");
  const listC = makeNode("div");
  const inboxDoc = { hidden: false, getElementById: (id) => (id === "chatConversationsList" ? listC : null) };
  const inbox = new Function("state", "_chatPollState", "apiRequest", "document", "localStorage",
    "cachedChatConversations", "chatHomeCurrentState", "setChatHomeState", "renderChatConversations", "getChatSkeletonHTML",
    "var cachedChatConversations = arguments[5];\nvar chatHomeCurrentState = arguments[6];\n" + inboxFn + "\nreturn loadChatConversations;")(
    { chatInboxLoadToken: 0 }, poll, never,
    inboxDoc, storage, [], "populated", noop, noop, () => "");

  const thread = threadHarness(src, {
    state: { activeChatUser: "u_b", activeScreen: "chat-conversation", chatOlderForUser: "u_b", chatLoadedMessages: [], chatOlderMessages: [], chatHasMore: true, chatOldestId: "m1", chatPendingSends: {} },
    document: { getElementById: () => makeNode("div") }, api: never,
    render: noop, append: () => false, sig: () => "s", receiptSig: () => "r", patch: () => false, poll,
  });

  const TICKS = 24;
  for (let i = 0; i < TICKS; i++) {
    badge();
    inbox(true);
    thread("u_b", true);
  }
  return {
    ticks: TICKS,
    requests_started_badge: started.badge,
    requests_started_inbox: started.inbox,
    requests_started_thread: started.thread,
  };
}

(async () => {
  const out = {
    original_commit: "a8f3f99",
    measurement: "deterministic operation counts from the real functions; no wall-clock timing",
    polling_requests_per_60s: {
      original: simulatePolling(OLD_SRC),
      phase1: simulatePolling(NEW_SRC),
    },
    inbox_dom_writes: { original: measureInbox(OLD_SRC), phase1: measureInbox(NEW_SRC) },
    receipt_only_update: { original: await measureReceipts(OLD_SRC), phase1: await measureReceipts(NEW_SRC) },
    slow_server_overlap: { original: measureConcurrency(OLD_SRC), phase1: measureConcurrency(NEW_SRC) },
  };
  console.log(JSON.stringify(out, null, 2));
  process.exit(0);
})();
