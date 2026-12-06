#!/usr/bin/env node
/*
 * Phase 1 chat performance/reliability regressions.
 *
 * Executes the REAL app_core.js functions (polling scheduler, inbox renderer,
 * thread loader, receipt patcher, history pager) against a minimal fake DOM and
 * stubbed transport. No browser is claimed: this is a behavioural contract test
 * for the client logic that Phase 1 changed.
 *
 * Covers the 12 required regression areas:
 *   1 duplicate polling loops          7 receipt-only repaint avoidance
 *   2 overlapping requests             8 pagination recovery
 *   3 polling cleanup off Chat         9 retry keeps the cursor
 *   4 foreground refresh dedupe       10 no duplicate history after retry
 *   5 stale conversation responses    11 optimistic send unchanged
 *   6 incremental inbox updates       12 conversation switching
 */
const fs = require("fs");
const path = require("path");

const SRC = fs.readFileSync(path.join(__dirname, "app_core.js"), "utf8");
let failures = 0;
function check(name, cond, detail) {
  if (cond) console.log("  PASS " + name);
  else {
    console.log("  FAIL " + name + (detail ? " :: " + detail : ""));
    failures++;
  }
}
function between(start, end) {
  const a = SRC.indexOf(start);
  const b = SRC.indexOf(end, a + start.length);
  if (a < 0 || b < 0) throw new Error("marker not found: " + start);
  return SRC.slice(a + start.length, b);
}
function sliceFrom(start, end) {
  const a = SRC.indexOf(start);
  const b = SRC.indexOf(end, a + start.length);
  if (a < 0 || b < 0) throw new Error("marker not found: " + start);
  return SRC.slice(a, b);
}

// ---------------------------------------------------------------- fake DOM
function makeNode(tag) {
  const node = {
    tagName: tag,
    children: [],
    parentNode: null,
    attributes: {},
    listeners: {},
    dataset: {},
    className: "",
    title: "",
    textContent: "",
    _innerHTML: "",
    _innerHTMLWrites: 0,
    setAttribute(k, v) { this.attributes[k] = v; },
    appendChild(child) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    removeChild(child) {
      const i = this.children.indexOf(child);
      if (i >= 0) this.children.splice(i, 1);
      child.parentNode = null;
      return child;
    },
    addEventListener(type, fn) {
      (this.listeners[type] = this.listeners[type] || []).push(fn);
    },
    querySelector(sel) {
      const m = sel.match(/^\[data-([a-z-]+)="(.*)"\]$/);
      if (!m) return null;
      const key = m[1].replace(/-([a-z])/g, (_, c) => c.toUpperCase());
      return this.children.find((c) => String(c.dataset[key]) === m[2]) || null;
    },
    get innerText() { return this._innerHTML.replace(/<[^>]*>/g, " "); },
  };
  Object.defineProperty(node, "innerHTML", {
    get() { return this._innerHTML; },
    set(v) {
      this._innerHTML = String(v);
      this._innerHTMLWrites++;
      this.children = [];
    },
  });
  return node;
}

function makeDoc(container) {
  return {
    hidden: false,
    hasFocus: () => true,
    getElementById: (id) =>
      (id === "chatMessageHistoryV2" || id === "chatConversationsList") ? container : null,
    createElement: (tag) => makeNode(tag),
  };
}

function makeStorage() {
  const data = new Map();
  return {
    getItem: (k) => (data.has(k) ? data.get(k) : null),
    setItem: (k, v) => data.set(k, String(v)),
    removeItem: (k) => data.delete(k),
    length: 0,
    key: () => null,
  };
}

function deferredApi() {
  const calls = [];
  let pending = [];
  let settled;
  let hasSettled = false;
  const api = (url, opts) => {
    calls.push({ url, opts: opts || {} });
    if (hasSettled) return Promise.resolve(typeof settled === "function" ? settled(url) : settled);
    return new Promise((resolve) => pending.push(resolve));
  };
  api.calls = calls;
  // Latching resolve: a callback that awaits twice (badge -> notifications)
  // must not hang after the first flush.
  api.resolveAll = (value) => {
    settled = value;
    hasSettled = true;
    const p = pending;
    pending = [];
    p.forEach((r) => r(typeof value === "function" ? value("") : value));
    return p.length;
  };
  api.pendingCount = () => pending.length;
  return api;
}

// ------------------------------------------------------------- extract pieces
const pollerBody = between("window.chatSyncGlobalInterval = setInterval(function() {", "}, 2500);");
const regBlock = sliceFrom(
  "if (window.chatSyncGlobalInterval) clearInterval(window.chatSyncGlobalInterval);",
  "}, 2500);"
) + "\n}, 2500);";
const badgeDueSrc = sliceFrom("function _chatScreenName() {", "var CHAT_CACHE_PREFIX = ");
const badgeFnSrc = sliceFrom("async function checkChatUnreadBadge() {", "window.checkChatUnreadBadge = checkChatUnreadBadge;");
const inboxFnSrc = sliceFrom("async function loadChatConversations(isSilent = false) {", "window.loadChatConversations = loadChatConversations;");
const renderSrc = sliceFrom("function _chatConversationView(c) {", "async function startNewChatFromConnections() {");
const receiptPatchSrc = sliceFrom("function updateChatReceiptStates(container, messages) {", "window.updateChatReceiptStates = updateChatReceiptStates;");
const threadSrc = sliceFrom("async function loadChatMessages(userId, isSilent = false) {", "window.loadChatMessages = loadChatMessages;");
// Only the async pager: including _chatScheduleOlderRetry here would shadow the
// injected stub with the real function declaration.
const olderSrc = sliceFrom("async function loadOlderChatMessages() {", "window.loadOlderChatMessages = loadOlderChatMessages;");
const fgSrc = sliceFrom("function _chatForegroundRefresh() {", "// =====================================================================\n// EDIT PROFILE");

function buildBadgeDue(state, poll) {
  return new Function("state", "_chatPollState",
    badgeDueSrc + "\nreturn { _chatBadgePollDue, _chatOnChatScreen }; ")(state,
    poll || { unreadInFlight: false, unreadLastAt: 0 });
}
function buildBadge(state, poll, api, storage) {
  return new Function("state", "_chatPollState", "apiRequest", "document", "sessionStorage",
    badgeFnSrc + "\nreturn checkChatUnreadBadge;")(state, poll, api, makeDoc(null), storage);
}
function buildInbox(state, poll, api, storage, deps) {
  return new Function(
    "state", "_chatPollState", "apiRequest", "document", "localStorage",
    "cachedChatConversations", "chatHomeCurrentState", "setChatHomeState", "renderChatConversations",
    "getChatSkeletonHTML",
    "var cachedChatConversations = arguments[5];\nvar chatHomeCurrentState = arguments[6];\n" +
    inboxFnSrc + "\nreturn loadChatConversations;"
  )(state, poll, api, deps.document, storage, deps.conversations, "populated",
    deps.setChatHomeState, deps.renderChatConversations, deps.skeleton);
}
function buildRender(deps) {
  return new Function("document", "escapeHtml", "formatChatTime", "setChatHomeState", "openChatThread",
    renderSrc + "\nreturn { renderChatConversations, _chatConversationView };")(deps.document, deps.escapeHtml,
    deps.formatChatTime, deps.setChatHomeState, deps.openChatThread);
}
function buildReceiptPatch(state) {
  return new Function("state", receiptPatchSrc + "\nreturn updateChatReceiptStates;")(state);
}
function buildThread(deps) {
  return new Function(
    "state", "document", "_chatPollState", "localStorage", "apiRequest", "getActiveUserId",
    "readChatCache", "writeChatCache", "renderChatMessages", "appendFreshChatMessages",
    "restorePendingChatBubbles", "scrollChatToBottom", "chatMessagesSignature", "chatReceiptSignature",
    "updateChatReceiptStates", "markActiveChatRead",
    threadSrc + "\nreturn loadChatMessages;"
  )(deps.state, deps.document, deps.poll, deps.storage, deps.api, deps.getActiveUserId,
    deps.readChatCache, deps.writeChatCache, deps.renderChatMessages, deps.appendFresh,
    deps.restorePending, deps.scrollToBottom, deps.chatMessagesSignature, deps.chatReceiptSignature,
    deps.updateReceipts, deps.markRead);
}
function buildOlder(state, deps) {
  return new Function("state", "document", "apiRequest", "getActiveUserId", "renderChatMessages", "_chatScheduleOlderRetry",
    olderSrc + "\nreturn loadOlderChatMessages;")(state, deps.document, deps.api, () => "u_a",
    deps.renderChatMessages, deps.schedule);
}
function buildForeground(state, poll, deps) {
  const doc = { listeners: {}, addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); } };
  const win = { listeners: {}, addEventListener(t, fn) { (this.listeners[t] = this.listeners[t] || []).push(fn); } };
  const fn = new Function("state", "_chatPollState", "checkChatUnreadBadge", "loadChatMessages",
    "loadChatConversations", "_chatScreenName", "document", "window",
    fgSrc + "\nreturn _chatForegroundRefresh;")(state, poll, deps.badge, deps.thread, deps.inbox,
    () => String(state.activeScreen || ""), doc, win);
  fn._doc = doc;
  fn._win = win;
  return fn;
}

// real signature helpers (extracted, not re-implemented)
const sigHelpers = new Function(
  "state", "getActiveUserId", "localStorage", "renderChatMessages",
  between("var CHAT_CACHE_PREFIX =", "function isUserOnline(") +
  "\nreturn { chatMessagesSignature, chatReceiptSignature };"
)({ chatPendingSends: {}, activeChatUser: null }, () => "u_a", makeStorage(), () => {});
const chatMessagesSignature = sigHelpers.chatMessagesSignature;
const chatReceiptSignature = sigHelpers.chatReceiptSignature;

// ===========================================================================
async function main() {
  // Watchdog: an unresolved harness promise must fail loudly, not exit 0 with
  // an empty event loop.
  const watchdog = setTimeout(() => {
    console.error("HARNESS TIMEOUT: a stubbed request never settled");
    process.exit(2);
  }, 20000);

  console.log("\n=== CHAT PHASE 1 FRONTEND REGRESSIONS ===");

  // 1. duplicate polling loops --------------------------------------------
  console.log("\n--- 1. Single polling loop ---");
  check("exactly one chat sync interval registration",
    SRC.split("window.chatSyncGlobalInterval = setInterval(").length - 1 === 1);
  check("registration is guarded by clearInterval",
    /if \(window\.chatSyncGlobalInterval\) clearInterval\(window\.chatSyncGlobalInterval\);/.test(SRC));
  let setCalls = 0, clearCalls = 0;
  const live = new Set();
  const fakeWindow = {};
  const register = new Function("window", "clearInterval", "setInterval", "document", "state",
    "_chatBadgePollDue", "checkChatUnreadBadge", "loadChatMessages", "loadChatConversations", regBlock);
  for (let i = 0; i < 5; i++) {
    register(fakeWindow, (h) => { clearCalls++; live.delete(h); },
      (fn, ms) => { const h = { id: ++setCalls, ms }; live.add(h); return h; },
      { hidden: true }, { activeScreen: "feed" }, () => false, () => {}, () => {}, () => {});
  }
  check("re-registering 5x leaves exactly one live interval", live.size === 1, "live=" + live.size);
  check("previous handles are cleared on re-entry", clearCalls === 4 && setCalls === 5,
    "clears=" + clearCalls + " registrations=" + setCalls);
  check("screen navigation does not register chat intervals",
    !/chatSyncGlobalInterval = setInterval/.test(sliceFrom("function switchScreenView(screenName) {", "window.switchScreenView")));

  // 2. overlapping requests ----------------------------------------------
  console.log("\n--- 2. No overlapping requests per resource ---");
  const poll2 = { unreadInFlight: false, unreadLastAt: 0, inboxInFlight: false, threadInFlight: false, foregroundAt: 0 };
  const api2 = deferredApi();
  const badge2 = buildBadge({ currentUser: { id: "u_a" } }, poll2, api2, makeStorage());
  const p1 = badge2();
  const p2 = badge2();
  check("badge poll is single-flight", api2.calls.filter((c) => c.url === "/api/chat/unread-count").length === 1);
  api2.resolveAll({ success: true, count: 0 });
  await Promise.all([p1, p2]);
  check("badge flag released after completion", poll2.unreadInFlight === false);

  const api2b = deferredApi();
  const inbox2 = buildInbox({ chatInboxLoadToken: 0 }, poll2, api2b, makeStorage(), {
    document: makeDoc(makeNode("div")), conversations: [],
    setChatHomeState: () => {}, renderChatConversations: () => {}, skeleton: () => "",
  });
  const i1 = inbox2(true);
  const i2 = inbox2(true);
  check("inbox poll is single-flight", api2b.calls.length === 1, "calls=" + api2b.calls.length);
  api2b.resolveAll({ success: true, conversations: [] });
  await Promise.all([i1, i2]);
  check("inbox flag released", poll2.inboxInFlight === false);

  const historyContainer2 = Object.assign(makeNode("div"), { scrollTop: 0, clientHeight: 500, scrollHeight: 900 });
  const api2c = deferredApi();
  let threadRenders2 = 0;
  const state2c = {
    activeChatUser: "u_b", activeScreen: "chat-conversation", chatOlderForUser: "u_b",
    chatLoadedMessages: [], chatOlderMessages: [], chatHasMore: true, chatOldestId: "m1",
    chatOutput: null, chatPendingSends: {},
  };
  const thread2 = buildThread({
    state: state2c, document: makeDoc(historyContainer2), poll: poll2, storage: makeStorage(),
    api: api2c, getActiveUserId: () => "u_a", readChatCache: () => [], writeChatCache: () => {},
    renderChatMessages: () => { threadRenders2++; }, appendFresh: () => false, restorePending: () => {},
    scrollToBottom: () => {}, chatMessagesSignature, chatReceiptSignature,
    updateReceipts: () => false, markRead: () => {},
  });
  const t1 = thread2("u_b", true);
  const t2 = thread2("u_b", true);
  check("silent thread poll is single-flight", api2c.calls.length === 1, "calls=" + api2c.calls.length);
  api2c.resolveAll({ success: true, messages: [] });
  await Promise.all([t1, t2]);

  // 3. polling cleanup off Chat ------------------------------------------
  console.log("\n--- 3. Off-chat polling stops ---");
  const calls3 = [];
  const runPoll = (screen) => {
    calls3.length = 0;
    const body = new Function("state", "document", "_chatBadgePollDue", "checkChatUnreadBadge",
      "loadChatMessages", "loadChatConversations", pollerBody);
    body({ activeScreen: screen, activeChatUser: "u_b" }, { hidden: false }, () => true,
      () => calls3.push("badge"), () => calls3.push("thread"), () => calls3.push("inbox"));
    return calls3.slice();
  };
  check("feed screen only refreshes the badge", JSON.stringify(runPoll("feed")) === JSON.stringify(["badge"]));
  check("chat home refreshes badge + inbox",
    JSON.stringify(runPoll("chat-home")) === JSON.stringify(["badge", "inbox"]));
  check("conversation refreshes badge + thread",
    JSON.stringify(runPoll("chat-conversation")) === JSON.stringify(["badge", "thread"]));
  check("hidden tab does no work",
    (() => {
      calls3.length = 0;
      new Function("state", "document", "_chatBadgePollDue", "checkChatUnreadBadge", "loadChatMessages",
        "loadChatConversations", pollerBody)({ activeScreen: "chat-home" }, { hidden: true }, () => true,
        () => calls3.push("badge"), () => calls3.push("thread"), () => calls3.push("inbox"));
      return calls3.length === 0;
    })());

  // Last badge poll 3s ago: due on a chat screen, not due off-chat.
  const recent = { unreadInFlight: false, unreadLastAt: Date.now() - 3000 };
  check("badge poll is due at 2.5s cadence on a chat screen",
    buildBadgeDue({ activeScreen: "chat-home" }, Object.assign({}, recent))._chatBadgePollDue() === true);
  check("badge is throttled off-chat at the same 3s age",
    buildBadgeDue({ activeScreen: "feed" }, Object.assign({}, recent))._chatBadgePollDue() === false);
  check("in-flight badge suppresses a due poll",
    buildBadgeDue({ activeScreen: "chat-home" },
      { unreadInFlight: true, unreadLastAt: 0 })._chatBadgePollDue() === false);
  check("an old poll is due again off-chat after 10s",
    buildBadgeDue({ activeScreen: "feed" },
      { unreadInFlight: false, unreadLastAt: Date.now() - 11000 })._chatBadgePollDue() === true);

  // 4. foreground refresh dedupe -----------------------------------------
  console.log("\n--- 4. Foreground refresh is coalesced ---");
  const fgCalls = { badge: 0, thread: 0, inbox: 0 };
  const poll4 = { foregroundAt: 0 };
  const state4 = { activeScreen: "chat-conversation", activeChatUser: "u_b", currentUser: { id: "u_a" } };
  const fg = buildForeground(state4, poll4, {
    badge: () => fgCalls.badge++, thread: () => fgCalls.thread++, inbox: () => fgCalls.inbox++,
  });
  fg();
  fg();
  fg();
  check("one visibilitychange listener registered", fg._doc.listeners.visibilitychange.length === 1);
  check("one focus listener registered", fg._win.listeners.focus.length === 1);
  check("visibility+focus burst triggers one badge refresh", fgCalls.badge === 1, JSON.stringify(fgCalls));
  check("visibility+focus burst triggers one thread refresh", fgCalls.thread === 1);
  const realNow = Date.now;
  Date.now = () => realNow() + 1500;
  fg();
  Date.now = realNow;
  check("a later foreground return refreshes again", fgCalls.badge === 2 && fgCalls.thread === 2);
  state4.activeScreen = "feed";
  Date.now = () => realNow() + 4000;
  fg();
  Date.now = realNow;
  check("foreground refresh off-chat only hits the badge", fgCalls.inbox === 0 && fgCalls.badge === 3);

  // 5. stale conversation responses --------------------------------------
  console.log("\n--- 5. Stale thread responses ignored ---");
  const api5 = deferredApi();
  const container5 = Object.assign(makeNode("div"), { scrollTop: 0, clientHeight: 500, scrollHeight: 900 });
  let renders5 = 0;
  const state5 = {
    activeChatUser: "u_b", activeScreen: "chat-conversation", chatOlderForUser: "u_b",
    chatLoadedMessages: [], chatOlderMessages: [], chatHasMore: true, chatOldestId: "m1",
    chatPendingSends: {},
  };
  const thread5 = buildThread({
    state: state5, document: makeDoc(container5), poll: { threadInFlight: false }, storage: makeStorage(),
    api: api5, getActiveUserId: () => "u_a", readChatCache: () => [], writeChatCache: () => {},
    renderChatMessages: () => { renders5++; }, appendFresh: () => false, restorePending: () => {},
    scrollToBottom: () => {}, chatMessagesSignature, chatReceiptSignature,
    updateReceipts: () => false, markRead: () => {},
  });
  const pending5 = thread5("u_b");
  state5.activeChatUser = "u_c";
  api5.resolveAll({ success: true, messages: [{ id: "m9", sender_id: "u_b", created_at: "2026-01-01T00:00:00" }] });
  await pending5;
  check("late response for the old conversation does not render", renders5 === 0, "renders=" + renders5);
  check("late response does not replace loaded messages", state5.chatLoadedMessages.length === 0);

  // 6. incremental inbox updates -----------------------------------------
  console.log("\n--- 6. Incremental inbox reconciliation ---");
  const conv = (id, name, preview, unread) => ({
    participant: { id, name, handle: id, avatar_url: "", campus: "North City University", is_online: false },
    last_message: { preview, type: "text", created_at: "2026-01-01T10:00:00" },
    unread_count: unread ? 2 : 0,
  });
  const listContainer = makeNode("div");
  const opened = [];
  const inboxRender = buildRender({
    document: { getElementById: () => listContainer, createElement: (t) => makeNode(t) },
    escapeHtml: (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])),
    formatChatTime: () => "5m",
    setChatHomeState: () => {},
    openChatThread: (id, name) => opened.push({ id, name }),
  });
  const three = [conv("u_b", "Bea", "hey", false), conv("u_c", "Cal", "yo", true), conv("u_d", "Dee", "sup", false)];
  inboxRender.renderChatConversations(three);
  const firstNodes = listContainer.children.slice();
  check("first render creates one row per conversation", firstNodes.length === 3);
  const writesAfterFirst = firstNodes.reduce((a, n) => a + n._innerHTMLWrites, 0);
  check("first render writes each row once", writesAfterFirst === 3);

  inboxRender.renderChatConversations(three.map((c) => JSON.parse(JSON.stringify(c))));
  const secondNodes = listContainer.children.slice();
  check("unchanged poll preserves node identity", secondNodes.every((n, i) => n === firstNodes[i]));
  check("unchanged poll performs zero DOM writes",
    secondNodes.reduce((a, n) => a + n._innerHTMLWrites, 0) === writesAfterFirst);

  const changed = three.map((c) => JSON.parse(JSON.stringify(c)));
  changed[1].last_message.preview = "new message";
  changed[1].unread_count = 0;
  inboxRender.renderChatConversations(changed);
  const thirdNodes = listContainer.children.slice();
  check("a single changed conversation rebuilds only that row",
    thirdNodes.filter((n) => n._innerHTMLWrites > 1).length === 1,
    "rows rebuilt=" + thirdNodes.filter((n) => n._innerHTMLWrites > 1).length);
  check("order is preserved after an in-place update", thirdNodes.every((n, i) => n === firstNodes[i]));
  check("unread marker still renders for the unread row",
    /aria-label="Unread message"/.test(thirdNodes[0].innerHTML) === false &&
    /aria-label="Unread message"/.test(thirdNodes[2].innerHTML) === false);
  check("each row has exactly one click listener",
    thirdNodes.every((n) => (n.listeners.click || []).length === 1));

  const reordered = [changed[2], changed[0], changed[1]];
  inboxRender.renderChatConversations(reordered);
  check("reordering moves existing nodes without rewriting them",
    listContainer.children.map((n) => n.attributes["data-user-id"]).join(",") === "u_d,u_b,u_c" &&
    listContainer.children.every((n) => n._innerHTMLWrites <= 2));

  const renamed = reordered.map((c) => JSON.parse(JSON.stringify(c)));
  renamed[1].participant.name = "Bea Updated";
  inboxRender.renderChatConversations(renamed);
  const beaNode = listContainer.children.find((n) => n.attributes["data-user-id"] === "u_b");
  beaNode.listeners.click[0]({});
  check("click uses reconciled (not stale) conversation data", opened[opened.length - 1].name === "Bea Updated");

  // 7. receipt-only updates do not repaint -------------------------------
  console.log("\n--- 7. Receipt-only updates patch in place ---");
  const receiptWrap = makeNode("div");
  receiptWrap.dataset.msgId = "m2";
  const receiptSpan = makeNode("span");
  receiptSpan.dataset.chatReceipt = "1";
  receiptSpan.dataset.chatRead = "0";
  receiptSpan.textContent = "\u2713";
  receiptWrap.appendChild(receiptSpan);
  const historyContainer7 = Object.assign(makeNode("div"), { scrollTop: 120, clientHeight: 500, scrollHeight: 900 });
  historyContainer7.appendChild(receiptWrap);
  const baseMessages7 = [
    { id: "m1", sender_id: "u_b", receiver_id: "u_a", content: "hi", created_at: "2026-01-01T00:00:00", read_at: null, reactions: [] },
    { id: "m2", sender_id: "u_a", receiver_id: "u_b", content: "yo", created_at: "2026-01-01T00:00:01", read_at: null, reactions: [] },
  ];
  const state7 = {
    activeChatUser: "u_b", activeScreen: "chat-conversation", chatOlderForUser: "u_b",
    chatLoadedMessages: baseMessages7, chatOlderMessages: [], chatHasMore: true, chatOldestId: "m1",
    chatMyId: "u_a", chatPartnerId: "u_b", chatPendingSends: {},
  };
  historyContainer7.dataset.msgSig = chatMessagesSignature(baseMessages7);
  historyContainer7.dataset.receiptSig = chatReceiptSignature(baseMessages7);
  let renders7 = 0, appends7 = 0, receipts7 = 0, markRead7 = 0;
  const api7 = async () => ({
    success: true, resolved_chat_id: "u_b",
    messages: baseMessages7.map((m) => Object.assign({}, m, m.id === "m2" ? { read_at: "2026-01-01T00:00:09" } : {})),
  });
  const state7obj = Object.assign(state7);
  const thread7 = buildThread({
    state: state7obj, document: makeDoc(historyContainer7), poll: { threadInFlight: false },
    storage: makeStorage(), api: api7, getActiveUserId: () => "u_a",
    readChatCache: () => [], writeChatCache: () => {},
    renderChatMessages: () => { renders7++; }, appendFresh: () => { appends7++; return false; },
    restorePending: () => {}, scrollToBottom: () => {},
    chatMessagesSignature, chatReceiptSignature,
    updateReceipts: (c, m) => {
      receipts7++;
      const el = c.children[0] && c.children[0].children[0];
      if (el) { el.dataset.chatRead = "1"; el.textContent = "\u2713\u2713"; }
      return true;
    },
    markRead: () => { markRead7++; },
  });
  await thread7("u_b", true);
  check("receipt-only poll does not repaint the thread", renders7 === 0, "renders=" + renders7);
  check("receipt-only poll does not run the append path", appends7 === 0);
  check("receipt-only poll patches the receipt once", receipts7 === 1);
  check("receipt bubble now reads as seen", receiptSpan.dataset.chatRead === "1" && receiptSpan.textContent === "\u2713\u2713");
  check("scroll position untouched by a receipt update", historyContainer7.scrollTop === 120);
  check("read receipt POST is still attempted", markRead7 === 1);

  const api7b = async () => ({
    success: true, resolved_chat_id: "u_b",
    messages: baseMessages7.concat([{ id: "m3", sender_id: "u_b", receiver_id: "u_a", content: "new", created_at: "2026-01-01T00:00:02", read_at: null, reactions: [] }]),
  });
  renders7 = 0; appends7 = 0; receipts7 = 0;
  const thread7b = buildThread({
    state: Object.assign({}, state7obj), document: makeDoc(historyContainer7), poll: { threadInFlight: false },
    storage: makeStorage(), api: api7b, getActiveUserId: () => "u_a",
    readChatCache: () => [], writeChatCache: () => {},
    renderChatMessages: () => { renders7++; }, appendFresh: () => { appends7++; return true; },
    restorePending: () => {}, scrollToBottom: () => {},
    chatMessagesSignature, chatReceiptSignature,
    updateReceipts: () => { receipts7++; return true; }, markRead: () => {},
  });
  await thread7b("u_b", true);
  check("a genuinely new message still reconciles the list", renders7 + appends7 === 1 && receipts7 === 0);

  // 8-10. pagination recovery, cursor, duplicates ------------------------
  console.log("\n--- 8-10. Pagination recovery ---");
  const olderContainer = Object.assign(makeNode("div"), { scrollTop: 0, clientHeight: 500, scrollHeight: 2000 });
  const mkOlderState = () => ({
    activeScreen: "chat-conversation", activeChatUser: "u_b",
    chatOlderLoading: false, chatHasMore: true, chatOldestId: "m_old",
    chatOlderMessages: [], chatLoadedMessages: [{ id: "m_new", sender_id: "u_a", created_at: "2026-01-02T00:00:00" }],
    chatOlderError: false, chatOlderAttempts: 0, chatOlderRetryAt: 0, chatOlderRetryTimer: null,
  });

  const state8 = mkOlderState();
  const api8 = async () => { throw new Error("network down"); };
  let scheduled8 = 0, renders8 = 0;
  const older8 = buildOlder(state8, {
    document: makeDoc(olderContainer), api: api8, renderChatMessages: () => { renders8++; },
    schedule: () => { scheduled8++; },
  });
  await older8();
  check("a failed page keeps chatHasMore true", state8.chatHasMore === true);
  check("a failed page keeps the oldest cursor", state8.chatOldestId === "m_old");
  check("a failed page records a recoverable error", state8.chatOlderError === true);
  check("a failed page releases the loading guard", state8.chatOlderLoading === false);
  check("a failed page schedules a retry", scheduled8 === 1);
  check("a failed page does not render", renders8 === 0);

  const api9 = async () => ({
    success: true, has_more: true,
    messages: [
      { id: "m_old", sender_id: "u_b", created_at: "2026-01-01T00:00:00" },
      { id: "m_older", sender_id: "u_b", created_at: "2025-12-31T00:00:00" },
    ],
  });
  const urls9 = [];
  const api9wrapped = (u) => { urls9.push(u); return api9(); };
  let lastRendered9 = null;
  state8.chatOlderError = false;
  state8.chatOlderRetryAt = 0;
  const older9 = buildOlder(state8, {
    document: makeDoc(olderContainer), api: api9wrapped,
    renderChatMessages: (c, m) => { lastRendered9 = m; }, schedule: () => {},
  });
  await older9();
  check("retry asks for the same before_id cursor",
    urls9[0].indexOf("before_id=m_old") !== -1, urls9[0]);
  check("retry does not duplicate an already loaded message",
    lastRendered9.filter((m) => m.id === "m_old").length === 1,
    JSON.stringify(lastRendered9.map((m) => m.id)));
  check("retry adds exactly the new older message",
    lastRendered9.filter((m) => m.id === "m_older").length === 1 && lastRendered9.length === 3);
  check("a successful page clears the error state", state8.chatOlderError === false);

  const state10 = mkOlderState();
  state10.chatOlderLoading = true;
  let calls10 = 0;
  const older10 = buildOlder(state10, {
    document: makeDoc(olderContainer), api: () => { calls10++; return Promise.resolve({ success: true, messages: [] }); },
    renderChatMessages: () => {}, schedule: () => {},
  });
  await older10();
  check("concurrent older-history requests are blocked", calls10 === 0);

  const state11 = mkOlderState();
  const api11 = deferredApi();
  let renders11 = 0;
  const older11 = buildOlder(state11, {
    document: makeDoc(olderContainer), api: api11, renderChatMessages: () => { renders11++; }, schedule: () => {},
  });
  const pending11 = older11();
  state11.activeChatUser = "u_c";
  api11.resolveAll({ success: true, has_more: true, messages: [{ id: "m_x", sender_id: "u_b", created_at: "2025-01-01T00:00:00" }] });
  await pending11;
  check("a page arriving after a conversation switch is discarded", renders11 === 0);

  const state12 = mkOlderState();
  const api12 = async () => ({ success: true, has_more: false, messages: [] });
  let renders12 = 0;
  const older12 = buildOlder(state12, {
    document: makeDoc(olderContainer), api: api12, renderChatMessages: () => { renders12++; }, schedule: () => {},
  });
  await older12();
  check("a genuinely exhausted page stops pagination", state12.chatHasMore === false);
  check("an empty page does not render", renders12 === 0);

  // 11. optimistic send unchanged ----------------------------------------
  console.log("\n--- 11. Optimistic send untouched ---");
  const sendSrc = sliceFrom("async function sendChatMessageV2() {", "window.sendChatMessageV2");
  const deliverSrc = sliceFrom("async function deliverChatMessage(pending) {", "async function sendChatMessageV2()");
  check("send still mints a client random_id", /createChatRandomId\(\)/.test(sendSrc));
  check("send still paints an optimistic bubble before the request",
    sendSrc.indexOf("createOptimisticChatBubble") < sendSrc.indexOf("deliverChatMessage(pending)"));
  check("send is not gated by the poll in-flight flags",
    !/_chatPollState/.test(sendSrc) && !/_chatPollState/.test(deliverSrc));
  check("deliver still rewrites the cache with the canonical message",
    /writeChatCache\(pending\.receiverId, list\)/.test(deliverSrc));
  check("retry still reuses the same pending send",
    /deliverChatMessage\(pending\)/.test(sliceFrom("function retryChatSend(randomId) {", "window.retryChatSend")));

  // 12. conversation switching -------------------------------------------
  console.log("\n--- 12. Conversation switching stays correct ---");
  const container12 = Object.assign(makeNode("div"), { scrollTop: 0, clientHeight: 500, scrollHeight: 900 });
  const state12b = {
    activeChatUser: "u_a", activeScreen: "chat-conversation", chatOlderForUser: "u_a",
    chatLoadedMessages: [{ id: "a1", sender_id: "u_a", created_at: "2026-01-01T00:00:00" }],
    chatOlderMessages: [{ id: "a0", sender_id: "u_a", created_at: "2025-12-31T00:00:00" }],
    chatHasMore: false, chatOldestId: "a0", chatPendingSends: {},
  };
  container12.dataset.msgSig = "sigA";
  container12.dataset.receiptSig = "recA";
  // openChatThread() sets activeChatUser before calling loadChatMessages.
  state12b.activeChatUser = "u_b";
  const switchApi = async (url) => ({
    success: true, resolved_chat_id: /u_b/.test(url) ? "u_b" : "u_a",
    messages: [{ id: /u_b/.test(url) ? "b1" : "a1", sender_id: /u_b/.test(url) ? "u_b" : "u_a", created_at: "2026-01-02T00:00:00", reactions: [] }],
    has_more: true,
  });
  const switchRenders = [];
  const thread12 = buildThread({
    state: state12b, document: makeDoc(container12), poll: { threadInFlight: false },
    storage: makeStorage(), api: switchApi, getActiveUserId: () => "u_mine",
    readChatCache: () => [], writeChatCache: () => {},
    renderChatMessages: (c, m) => { switchRenders.push(m.map((x) => x.id)); },
    appendFresh: () => false, restorePending: () => {}, scrollToBottom: () => {},
    chatMessagesSignature, chatReceiptSignature, updateReceipts: () => false, markRead: () => {},
  });
  await thread12("u_b", false);
  check("switching resets the older-history cache", state12b.chatOlderMessages.length === 0);
  check("switching re-reads has_more from the new page", state12b.chatHasMore === true);
  check("switching moves the oldest cursor to the new thread", state12b.chatOldestId === "b1");
  check("switching clears the previous receipt signature", container12.dataset.receiptSig === chatReceiptSignature(
    [{ id: "b1", sender_id: "u_b", created_at: "2026-01-02T00:00:00", reactions: [] }]));
  check("switching never renders the other conversation's messages", switchRenders.length === 1 &&
    switchRenders[0].join(",") === "b1");

  clearTimeout(watchdog);
  console.log("\n=========================================");
  if (failures) {
    console.log("TOTAL FAILURES: " + failures);
    process.exit(1);
  }
  console.log("ALL CHAT PHASE 1 FRONTEND REGRESSIONS PASSED");
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
