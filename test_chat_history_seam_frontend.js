#!/usr/bin/env node
/*
 * Regression tests for the live-insert / history-seam defect.
 *
 * Reported repro (Chromium QA): 120-message conversation, initial 50 loaded,
 * two older pages loaded (121 bubbles), a new live message arrives while the
 * user reads older history, and one already-loaded message (u_1_m71) vanishes
 * because the server's newest-50 window slid forward while the message sat
 * between chatOlderMessages and the new window.
 *
 * These tests execute the real loadChatMessages() / loadOlderChatMessages() /
 * _chatSeamOrphans() from app_core.js against a fake DOM and a fake server that
 * returns real newest-N windows, so the window boundary is genuine.
 */
const fs = require("fs");
const path = require("path");

// KANDID_APP_CORE lets this suite run against another build (used to prove the
// checks fail on the pre-fix code). Defaults to the working tree.
const SRC = fs.readFileSync(process.env.KANDID_APP_CORE || path.join(__dirname, "app_core.js"), "utf8");
const HAS_SEAM_HELPER = SRC.indexOf("function _chatSeamOrphans(") !== -1;

function slice(startMarker, endMarker) {
  const a = SRC.indexOf(startMarker);
  if (a < 0) throw new Error("start marker not found: " + startMarker);
  const b = SRC.indexOf(endMarker, a + startMarker.length);
  if (b < 0) throw new Error("end marker not found: " + endMarker);
  return SRC.slice(a, b);
}

const supportSrc = slice("var CHAT_CACHE_PREFIX =", "function appendFreshChatMessages(container, cached, fresh) {");
const loaderSrc = slice("async function loadChatMessages(userId, isSilent = false) {", "window.loadChatMessages = loadChatMessages;");
const olderSrc = slice("async function loadOlderChatMessages() {", "window.loadOlderChatMessages = loadOlderChatMessages;");

let pass = 0, fail = 0;
function check(name, cond, detail) {
  if (cond) { pass++; console.log("  PASS " + name); }
  else { fail++; console.log("  FAIL " + name + (detail ? " :: " + detail : "")); }
}

// ------------------------------------------------------------------ server
const UID = "u_1";
function makeServer(count) {
  const messages = [];
  for (let i = 0; i < count; i++) {
    messages.push({
      id: UID + "_m" + i,
      sender_id: i % 2 ? "u_me" : UID,
      receiver_id: i % 2 ? UID : "u_me",
      content: "msg " + i,
      created_at: new Date(Date.UTC(2026, 0, 1) + i * 60000).toISOString(),
      read_at: null, reactions: [],
    });
  }
  return { messages: messages, live: 0 };
}
function pushLive(server, text) {
  const id = UID + "_live" + (++server.live);
  server.messages.push({
    id: id, sender_id: UID, receiver_id: "u_me",
    content: text || ("live " + server.live),
    created_at: new Date(Date.UTC(2026, 0, 1) + (server.messages.length + 1) * 60000).toISOString(),
    read_at: null, reactions: [],
  });
  return id;
}
function apiFor(server, hooks) {
  hooks = hooks || {};
  return async function (url) {
    if (hooks.before) { const r = hooks.before(url); if (r) return r; }
    const beforeIdx = /[?&]before_id=([^&]*)/.exec(url);
    if (beforeIdx) {
      const beforeId = decodeURIComponent(beforeIdx[1]);
      let at = server.messages.findIndex(m => m.id === beforeId);
      if (at < 0) at = server.messages.length;
      const start = Math.max(0, at - 50);
      const page = server.messages.slice(start, at);
      let out = page;
      if (hooks.olderOverride) out = hooks.olderOverride(page, server);
      return { success: true, messages: out, has_more: start > 0 };
    }
    const page = server.messages.slice(-50);
    return {
      success: true, resolved_chat_id: UID, resolved_user_id: "u_me",
      messages: hooks.threadOverride ? hooks.threadOverride(page, server) : page,
      has_more: server.messages.length > page.length,
    };
  };
}

// ------------------------------------------------------------------ harness
const storage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };

function makeState() {
  return {
    activeScreen: "chat-conversation",
    activeChatUser: UID,
    activeChatPartner: { id: UID },
    currentUser: { id: "u_me" },
    chatOlderForUser: null,
    chatOlderMessages: [],
    chatLoadedMessages: [],
    chatHasMore: true,
    chatOldestId: null,
    chatOlderLoading: false,
    chatOlderError: false,
    chatOlderAttempts: 0,
    chatOlderRetryAt: 0,
    chatOlderRetryTimer: null,
    chatLastReadReceipt: null,
    chatLoadToken: 0,
    chatMyId: "u_me",
    chatPartnerId: UID,
    chatPendingSends: {},
  };
}
function makeContainer() {
  return {
    children: [{}], innerText: "", innerHTML: "",
    scrollTop: 2000, scrollHeight: 5000, clientHeight: 800,
    dataset: {},
  };
}

function build(server, hooks) {
  const state = makeState();
  const container = makeContainer();
  const renders = [];
  const appends = [];
  const api = apiFor(server, hooks);
  const pollState = { threadInFlight: false };
  const params = [
    "state", "document", "apiRequest", "getActiveUserId", "localStorage",
    "renderChatMessages", "appendFreshChatMessages", "restorePendingBubbles",
    "scrollChatToBottom", "markActiveChatRead", "updateChatReceiptStates",
    "_chatPollState", "_chatScheduleOlderRetry",
  ];
  const body = new Function(...params,
    supportSrc + "\n" + loaderSrc + "\n" + olderSrc +
    "\nreturn { loadChatMessages: loadChatMessages, loadOlderChatMessages: loadOlderChatMessages, " +
    "_chatSeamOrphans: (typeof _chatSeamOrphans === 'function' ? _chatSeamOrphans : function () { return []; }) };");
  const api2 = hooks && hooks.api ? hooks.api : api;
  const built = body(
    state,
    { getElementById: () => container, hidden: false, hasFocus: () => true },
    async (url) => api2(url),
    () => "u_me",
    storage,
    (c, msgs) => { renders.push(msgs.map(m => String(m.id))); },
    (c, cached, fresh) => { appends.push(fresh.map(m => String(m.id))); return !!(hooks && hooks.appendWorks); },
    () => {},
    () => {},
    async () => {},
    () => false,
    pollState,
    () => {},
  );
  return {
    state, container, renders, appends, pollState,
    load: (silent) => built.loadChatMessages(UID, !!silent),
    older: () => built.loadOlderChatMessages(),
    seam: built._chatSeamOrphans,
    lastRender: () => renders.length ? renders[renders.length - 1] : null,
  };
}
const idsOf = (h) => h.lastRender() || [];
const dupCount = (arr) => arr.length - new Set(arr).size;
function expectedIds(server) { return server.messages.map(m => m.id); }
function missingFrom(expected, actual) { return expected.filter(id => actual.indexOf(id) === -1); }

async function openWithPages(server, pages) {
  const h = build(server, { appendWorks: false });
  await h.load(false);                 // initial newest-50 window
  for (let p = 0; p < pages; p++) {
    h.container.scrollTop = 0;
    await h.older();
  }
  return h;
}

(async () => {
  console.log("\n=== CHAT LIVE-INSERT / HISTORY-SEAM REGRESSIONS ===");
  console.log("source: " + (process.env.KANDID_APP_CORE || "working tree") +
    (HAS_SEAM_HELPER ? " (fix present)" : " (FIX ABSENT)") + "\n");

  // ---------------------------------------------------------------- 0. helper units
  console.log("--- 0. _chatSeamOrphans unit behaviour ---");
  {
    const h = build(makeServer(3), {});
    const prior = [{ id: "a" }, { id: "b" }, { id: "c" }];
    check("identical window yields no orphans", h.seam(prior, prior).length === 0);
    check("slid-by-one window yields exactly the dropped message",
      JSON.stringify(h.seam(prior, [{ id: "b" }, { id: "c" }, { id: "d" }])) === JSON.stringify([{ id: "a" }]));
    check("slid-by-two keeps chronological order",
      JSON.stringify(h.seam(prior, [{ id: "c" }, { id: "d" }])) === JSON.stringify([{ id: "a" }, { id: "b" }]));
    check("no overlap never guesses", h.seam(prior, [{ id: "x" }]).length === 0);
    check("empty inputs are safe", h.seam([], prior).length === 0 && h.seam(prior, []).length === 0);
  }

  // ------------------------------------------------- 1. 50 + one older page + live
  console.log("\n--- 1. initial 50 + one older page + one live insert ---");
  {
    const server = makeServer(120);
    const h = await openWithPages(server, 1);
    const before = idsOf(h);
    check("100 messages after initial page + one older page", before.length === 100, "got " + before.length);
    const liveId = pushLive(server, "live after one page");
    await h.load(true);
    const after = idsOf(h);
    check("no previously loaded message disappears", missingFrom(before, after).length === 0,
      "missing " + JSON.stringify(missingFrom(before, after)));
    check("every loaded message plus the live one is present",
      missingFrom(before.concat([liveId]), after).length === 0,
      "missing " + JSON.stringify(missingFrom(before.concat([liveId]), after)));
    check("no duplicate ids", dupCount(after) === 0, "dups " + dupCount(after));
    check("101 messages rendered", after.length === 101, "got " + after.length);
  }

  // ------------------------------------ 2. EXACT browser repro: 120 + 2 pages + live
  console.log("\n--- 2. exact browser repro: 120 initial, 2 older pages, 1 live ---");
  {
    const server = makeServer(120);
    pushLive(server, "pre-existing live");          // matches the QA server state
    const h = await openWithPages(server, 2);
    const before = idsOf(h);
    check("121 bubbles before the live insert (QA observed 121)", before.length === 121, "got " + before.length);
    check("u_1_m71 is loaded before the insert", before.indexOf("u_1_m71") !== -1);
    h.container.scrollTop = 2000;
    pushLive(server, "live while reading history");
    await h.load(true);
    const after = idsOf(h);
    const expected = expectedIds(server);
    const missing = missingFrom(expected, after);
    check("no missing ids (was: u_1_m71)", missing.length === 0, "missing " + JSON.stringify(missing));
    check("no duplicate ids", dupCount(after) === 0, "dups " + dupCount(after));
    check("122 messages rendered", after.length === 122, "got " + after.length);
    check("live message is visible", after[after.length - 1] === server.messages[server.messages.length - 1].id);
  }

  // ------------------------------------------------- 3. multiple live inserts
  console.log("\n--- 3. multiple live inserts after older pages loaded ---");
  {
    const server = makeServer(120);
    const h = await openWithPages(server, 2);
    const before = idsOf(h);
    for (let i = 0; i < 3; i++) { pushLive(server, "burst " + i); await h.load(true); }
    const after = idsOf(h);
    check("nothing lost across three inserts", missingFrom(before, after).length === 0,
      "missing " + JSON.stringify(missingFrom(before, after)));
    check("all server messages present", missingFrom(expectedIds(server), after).length === 0);
    check("no duplicates after three inserts", dupCount(after) === 0);
    check("count grows by exactly three", after.length === before.length + 3, before.length + " -> " + after.length);
  }

  // -------------------------------- 4. live response overlapping an older page
  console.log("\n--- 4. live response overlapping an older-history response ---");
  {
    const server = makeServer(120);
    const h = await openWithPages(server, 2);
    pushLive(server, "live one");
    await h.load(true);
    const afterLive = idsOf(h);
    // A late older page still carrying messages already shown must not duplicate.
    h.container.scrollTop = 0;
    await h.older();
    const afterOlder = idsOf(h);
    check("overlapping older page introduces no duplicates", dupCount(afterOlder) === 0, "dups " + dupCount(afterOlder));
    check("overlapping older page loses nothing", missingFrom(afterLive, afterOlder).length === 0,
      "missing " + JSON.stringify(missingFrom(afterLive, afterOlder)));
  }

  // ------------------------------------------- 5. duplicate ids across responses
  console.log("\n--- 5. duplicate message ids across responses ---");
  {
    const server = makeServer(120);
    const h = build(server, {
      appendWorks: false,
      olderOverride: (page) => page.concat([page[page.length - 1]]),   // server repeats an id
      threadOverride: (page) => page,
    });
    await h.load(false);
    h.container.scrollTop = 0;
    await h.older();
    const ids = idsOf(h);
    check("a repeated id from the server renders once", dupCount(ids) === 0, "dups " + dupCount(ids));
    check("repeated id did not shrink the list", ids.length === 100, "got " + ids.length);
  }

  // ------------------------------------------------------- 6. ordering
  console.log("\n--- 6. chronological ordering after merge ---");
  {
    const server = makeServer(120);
    const h = await openWithPages(server, 2);
    pushLive(server, "ordering check");
    await h.load(true);
    const ids = idsOf(h);
    const order = ids.map(id => {
      const m = /_m(\d+)$/.exec(id);
      return m ? Number(m[1]) : 10000 + Number(/_live(\d+)$/.exec(id)[1]);
    });
    const sorted = order.slice().sort((a, b) => a - b);
    check("merged list is chronological", JSON.stringify(order) === JSON.stringify(sorted),
      "first inversion at " + order.findIndex((v, i) => v !== sorted[i]));
    check("oldest first, newest last", ids[0] === "u_1_m0" && /_live/.test(ids[ids.length - 1]));
  }

  // --------------------------------------------------- 7. oldest cursor
  console.log("\n--- 7. oldest cursor after live insertion ---");
  {
    const server = makeServer(120);
    const h = await openWithPages(server, 2);
    check("cursor is the true oldest after paging", h.state.chatOldestId === "u_1_m0", h.state.chatOldestId);
    const hasMoreBefore = h.state.chatHasMore;
    pushLive(server, "cursor check");
    await h.load(true);
    check("cursor unchanged by a live insert", h.state.chatOldestId === "u_1_m0", h.state.chatOldestId);
    check("has_more unchanged by a live insert", h.state.chatHasMore === hasMoreBefore,
      hasMoreBefore + " -> " + h.state.chatHasMore);
  }
  {
    // no older pages loaded: the append fast path stays in charge, nothing moves
    const server = makeServer(120);
    const h = build(server, { appendWorks: true });
    await h.load(false);
    const oldestBefore = h.state.chatOldestId;
    pushLive(server, "append path");
    await h.load(true);
    check("append fast path still used when no older pages are loaded", h.appends.length === 1);
    check("append path does not fabricate older history", h.state.chatOlderMessages.length === 0);
    check("append path keeps the window cursor semantics", h.state.chatOldestId === "u_1_m71" || oldestBefore === "u_1_m71",
      h.state.chatOldestId);
  }

  // ------------------------------------------------------- 8. scroll anchoring
  console.log("\n--- 8. scroll anchoring while reading older messages ---");
  {
    const server = makeServer(120);
    const h = await openWithPages(server, 2);
    h.container.scrollTop = 2000;
    h.container.scrollHeight = 9000;
    pushLive(server, "scroll check");
    await h.load(true);
    check("scroll position preserved exactly", h.container.scrollTop === 2000, String(h.container.scrollTop));
    check("scroll did not clamp (list did not shrink)", idsOf(h).length === 121, String(idsOf(h).length));
  }
  {
    // near the bottom: still jumps to the newest message, as before
    const server = makeServer(120);
    const h = await openWithPages(server, 2);
    h.container.scrollHeight = 5000; h.container.scrollTop = 4300; h.container.clientHeight = 800;
    pushLive(server, "bottom check");
    await h.load(true);
    check("near-bottom users still follow the new message", h.container.scrollTop === h.container.scrollHeight,
      String(h.container.scrollTop));
    check("near-bottom render still has no duplicates", dupCount(idsOf(h)) === 0);
  }

  // --------------------------------- 9. conversation switch during in-flight live
  console.log("\n--- 9. conversation switch during an in-flight live response ---");
  {
    let release;
    const gate = new Promise(res => { release = res; });
    let served = 0;
    const server = makeServer(120);
    const h = build(server, {
      appendWorks: false,
      api: async (url) => {
        served++;
        if (served === 1) { await gate; }          // first request resolves late
        return apiFor(server, {})(url);
      },
    });
    const first = h.load(false);
    await new Promise(r => setTimeout(r, 0));
    // user opens another conversation while the response is outstanding
    h.state.activeChatUser = "u_2";
    h.state.chatLoadToken = h.state.chatLoadToken + 1;
    const rendersBefore = h.renders.length;
    release();
    await first;
    check("stale in-flight response is discarded", h.renders.length === rendersBefore,
      "renders " + h.renders.length);
    check("nothing merged into the older store on switch", h.state.chatOlderMessages.length === 0);
  }

  // ---------------------------------------- 10. repeated polling stability
  console.log("\n--- 10. repeated polling: no loss, no duplication ---");
  {
    const server = makeServer(120);
    const h = await openWithPages(server, 2);
    const before = idsOf(h).length;
    for (let i = 0; i < 8; i++) await h.load(true);         // no new messages at all
    const steady = idsOf(h);
    check("idle polls are idempotent", steady.length === before, before + " -> " + steady.length);
    check("idle polls add no duplicates", dupCount(steady) === 0);
    pushLive(server, "ten-a");
    await h.load(true);
    pushLive(server, "ten-b");
    await h.load(true);
    const after = idsOf(h);
    check("interleaved inserts keep every message", missingFrom(expectedIds(server), after).length === 0,
      "missing " + JSON.stringify(missingFrom(expectedIds(server), after)));
    check("interleaved inserts add no duplicates", dupCount(after) === 0);
  }

  console.log("\n=========================================");
  console.log(fail === 0 ? "ALL " + pass + " HISTORY-SEAM CHECKS PASSED" : "FAILURES: " + fail + " of " + (pass + fail));
  process.exit(fail === 0 ? 0 : 1);
})();
