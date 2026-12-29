#!/usr/bin/env node
/*
 * Regression tests for the Phase C Chat synchronization client.
 *
 * These execute the REAL loadChatMessages() from app_core.js against a fake DOM
 * and a fake server that implements the new contract (after_id + boundary +
 * known_ids -> deleted_ids/tombstones, plus `sync` advertisement). The fake
 * server keeps a real chronological message list, real per-user hidden rows and
 * real tombstones, so the window/cursor semantics are genuine rather than
 * re-stated in the client.
 *
 * Covered:
 *   1. zero-overlap window slide (the original 120 + 60 repro)
 *   2. 120-message arrival burst
 *   3. 260-message multi-page arrival burst
 *   4. delete-for-me on a message held only in chatOlderMessages
 *   5. delete-for-me at the history boundary (cursor rotation)
 *   6. delete-for-everyone while the thread stays open
 *   7. receipt-only update with no full repaint
 *   8. cache hydration followed by deletion reconciliation
 *   9. conversation switch during an in-flight sync
 *  10. invalid cursor recovery
 *  11. legacy server without sync capability
 *  12. no duplicates, gaps or incorrect ordering
 */
const fs = require("fs");
const path = require("path");

const SRC = fs.readFileSync(process.env.KANDID_APP_CORE || path.join(__dirname, "app_core.js"), "utf8");

function slice(startMarker, endMarker) {
  const a = SRC.indexOf(startMarker);
  if (a < 0) throw new Error("start marker not found: " + startMarker);
  const b = SRC.indexOf(endMarker, a + startMarker.length);
  if (b < 0) throw new Error("end marker not found: " + endMarker);
  return SRC.slice(a, b);
}

const supportSrc = slice("var CHAT_CACHE_PREFIX =", "function isUserOnline(");
const loaderSrc = slice("async function loadChatMessages(userId, isSilent = false) {", "window.loadChatMessages = loadChatMessages;");

let pass = 0, fail = 0;
function check(name, cond, detail) {
  if (cond) { pass++; console.log("  PASS " + name); }
  else { fail++; console.log("  FAIL " + name + (detail ? " :: " + detail : "")); }
}

// ---------------------------------------------------------------- fake DOM
function makeNode(tag) {
  const node = {
    __tag: tag || "div",
    children: [],
    dataset: {},
    className: "",
    style: {},
    innerHTML: "",
    innerText: "",
    scrollTop: 0,
    scrollHeight: 5000,
    clientHeight: 800,
    parentNode: null,
    appendChild(child) { this.children.push(child); child.parentNode = this; return child; },
    remove() {
      const p = this.parentNode;
      if (!p) return;
      const i = p.children.indexOf(this);
      if (i >= 0) p.children.splice(i, 1);
      this.parentNode = null;
    },
    replaceWith(next) {
      const p = this.parentNode;
      if (!p) return;
      const i = p.children.indexOf(this);
      if (i >= 0) { p.children[i] = next; next.parentNode = p; }
      this.parentNode = null;
    },
    querySelector(sel) {
      const m = /^\[data-msg-id="(.*)"\]$/.exec(sel);
      const want = m ? m[1].replace(/\\"/g, '"') : null;
      for (const c of this.children) {
        if (want !== null && c.dataset && c.dataset.msgId === want) return c;
        const nested = c.querySelector ? c.querySelector(sel) : null;
        if (nested) return nested;
      }
      return null;
    },
    querySelectorAll() { return []; },
    addEventListener() {},
    removeAttribute() {},
  };
  return node;
}

function makeStorage() {
  const map = new Map();
  return {
    getItem(k) { return map.has(k) ? map.get(k) : null; },
    setItem(k, v) { map.set(k, String(v)); },
    removeItem(k) { map.delete(k); },
    key(i) { return Array.from(map.keys())[i]; },
    get length() { return map.size; },
  };
}

// ---------------------------------------------------------------- fake server
const UID = "u_partner";
const ME = "u_me";
const BASE = Date.UTC(2026, 0, 1);

function makeMessage(id, index, extra) {
  return Object.assign({
    id: id,
    sender_id: index % 2 ? UID : ME,
    receiver_id: index % 2 ? ME : UID,
    content: "message " + index,
    created_at: new Date(BASE + index * 60000).toISOString(),
    read_at: null,
    message_type: "text",
    media_url: null,
    moment_id: null,
    reply_to_id: null,
    reply_to: null,
    moment: null,
    reactions: [],
  }, extra || {});
}

function makeServer(count) {
  const server = {
    messages: [],
    hidden: {},
    tombstoned: {},
    sync: true,
    seq: 0,
    requests: [],
    deletedForEveryone: [],
  };
  for (let i = 0; i < count; i++) server.messages.push(makeMessage("m_" + i, i));
  server.seq = count;
  return server;
}

function addMessages(server, n) {
  const ids = [];
  for (let i = 0; i < n; i++) {
    const index = server.seq++;
    const m = makeMessage("m_" + index, index);
    server.messages.push(m);
    ids.push(m.id);
  }
  return ids;
}

function serialize(server, m) {
  if (!server.tombstoned[m.id]) return Object.assign({}, m);
  return Object.assign({}, m, {
    content: "Message deleted",
    message_type: "deleted",
    media_url: null,
    moment_id: null,
    reply_to_id: null,
    reply_to: null,
    moment: null,
    reactions: [],
  });
}

function knownDeleted(server, raw) {
  if (!raw) return [];
  const out = [];
  raw.split(",").forEach(function(id) {
    if (!id) return;
    const exists = server.messages.some(function(m) { return m.id === id; });
    if (!exists || server.hidden[id]) out.push(id);
  });
  return out;
}

function knownTombstones(server, raw) {
  if (!raw) return [];
  const out = [];
  raw.split(",").forEach(function(id) {
    if (!id) return;
    const m = server.messages.find(function(x) { return x.id === id; });
    if (m && !server.hidden[id] && server.tombstoned[id]) out.push(serialize(server, m));
  });
  return out;
}

function byChronology(a, b) {
  if (a.created_at === b.created_at) return a.id < b.id ? -1 : (a.id > b.id ? 1 : 0);
  return a.created_at < b.created_at ? -1 : 1;
}

function parseQuery(url) {
  const out = {};
  const at = url.indexOf("?");
  if (at < 0) return out;
  url.slice(at + 1).split("&").forEach(function(pair) {
    if (!pair) return;
    const eq = pair.indexOf("=");
    const k = decodeURIComponent(eq < 0 ? pair : pair.slice(0, eq));
    const v = eq < 0 ? "" : decodeURIComponent(pair.slice(eq + 1));
    out[k] = v;
  });
  return out;
}

function apiFor(server, hooks) {
  hooks = hooks || {};
  return async function(url) {
    server.requests.push(url);
    const q = parseQuery(url);
    if (hooks.before) {
      const injected = hooks.before(url, q);
      if (injected !== undefined) return injected;
    }
    const limit = Number(q.limit || 50);
    const syncField = server.sync ? { sync: { protocol: 1, after_id: true, boundary: true, known_ids: true, max_known_ids: 100 } } : {};

    if (q.after_id) {
      const cursor = server.messages.find(function(m) { return m.id === q.after_id; });
      if (!cursor) return { success: false, error: "sync_cursor_invalid", messages: [] };
      const candidates = server.messages.filter(function(m) {
        if (server.hidden[m.id]) return false;
        if (m.created_at > cursor.created_at) return true;
        if (m.created_at !== cursor.created_at) return false;
        if (q.boundary) return m.id !== cursor.id;
        return m.id > cursor.id;
      }).sort(byChronology);
      const hasMore = candidates.length > limit;
      const page = candidates.slice(0, limit);
      return Object.assign({
        success: true,
        resolved_chat_id: UID,
        resolved_user_id: ME,
        messages: page.map(function(m) { return serialize(server, m); }),
        has_more: hasMore,
        deleted_ids: knownDeleted(server, q.known_ids),
        tombstones: knownTombstones(server, q.known_ids),
      }, syncField);
    }

    if (q.before_id) {
      const at = server.messages.findIndex(function(m) { return m.id === q.before_id; });
      if (at < 0) return { success: false, error: "Invalid before_id cursor", messages: [] };
      const visible = server.messages.slice(0, at).filter(function(m) { return !server.hidden[m.id]; });
      const page = visible.slice(-limit);
      return Object.assign({
        success: true,
        resolved_chat_id: UID,
        resolved_user_id: ME,
        messages: page.map(function(m) { return serialize(server, m); }),
        has_more: visible.length > page.length,
        deleted_ids: [],
        tombstones: [],
      }, syncField);
    }

    const visible = server.messages.filter(function(m) { return !server.hidden[m.id]; });
    const page = visible.slice(-limit);
    return Object.assign({
      success: true,
      resolved_chat_id: UID,
      resolved_user_id: ME,
      messages: page.map(function(m) { return serialize(server, m); }),
      has_more: visible.length > page.length,
      deleted_ids: knownDeleted(server, q.known_ids),
      tombstones: knownTombstones(server, q.known_ids),
    }, syncField);
  };
}

// ---------------------------------------------------------------- harness
function makeState() {
  return {
    activeScreen: "chat-conversation",
    activeChatUser: UID,
    activeChatPartner: { id: UID },
    currentUser: { id: ME },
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
    chatMyId: ME,
    chatPartnerId: UID,
    chatPendingSends: {},
    chatHiddenIds: [],
  };
}

function build(server, hooks) {
  hooks = hooks || {};
  const state = makeState();
  const container = makeNode("div");
  const storage = hooks.storage || makeStorage();
  const renders = [];
  const receipts = [];
  const pollState = { threadInFlight: false };
  const api = apiFor(server, hooks);
  const document = {
    getElementById: function(id) { return id === "chatMessageHistoryV2" ? container : null; },
    createElement: function(tag) { return makeNode(tag); },
    querySelector: function() { return null; },
    hidden: false,
    hasFocus: function() { return true; },
  };
  const renderChatMessages = function(c, messages, options) {
    const ids = (messages || []).map(function(m) { return String(m.id); });
    renders.push({ ids: ids, append: !!(options && options.append), target: c === container ? "thread" : "scratch" });
    (messages || []).forEach(function(m) {
      const node = makeNode("div");
      node.dataset.msgId = String(m.id);
      node.dataset.renderedContent = String(m.content || "");
      c.appendChild(node);
    });
  };
  const factory = new Function(
    "state", "document", "apiRequest", "getActiveUserId", "localStorage",
    "renderChatMessages", "appendFreshChatMessages", "restorePendingBubbles",
    "scrollChatToBottom", "markActiveChatRead", "updateChatReceiptStates",
    "_chatPollState", "_chatScheduleOlderRetry",
    supportSrc + "\n" + loaderSrc +
    "\nreturn { loadChatMessages: loadChatMessages, readChatCache: readChatCache, writeChatCache: writeChatCache, readChatCacheHidden: (typeof readChatCacheHidden === 'function' ? readChatCacheHidden : function () { return []; }), chatMessagesSignature: chatMessagesSignature };"
  );
  const built = factory(
    state,
    document,
    function(url) { return api(url); },
    function() { return ME; },
    storage,
    renderChatMessages,
    function() { return false; },
    function() {},
    function() {},
    async function() {},
    function(c, messages) { receipts.push((messages || []).map(function(m) { return m.id; })); return true; },
    pollState,
    function() {}
  );
  return {
    state: state,
    container: container,
    storage: storage,
    renders: renders,
    receipts: receipts,
    pollState: pollState,
    built: built,
    load: function(silent) { return built.loadChatMessages(UID, !!silent); },
  };
}

function renderedIds(h) {
  const last = h.renders.length ? h.renders[h.renders.length - 1] : null;
  return last ? last.ids : [];
}
function allStoredIds(h) {
  return h.state.chatOlderMessages.concat(h.state.chatLoadedMessages).map(function(m) { return String(m.id); });
}
function dupCount(list) {
  return list.length - new Set(list).size;
}
function missingFrom(expected, actual) {
  const set = new Set(actual);
  return expected.filter(function(id) { return !set.has(id); });
}

async function openThread(h) {
  await h.load(false);
  return h;
}
// Older history is server-shaped, so a test can place it directly instead of
// driving the (separately covered) before_id pager.
function seedOlderHistory(h, messages) {
  h.state.chatOlderMessages = messages.map(function(m) { return Object.assign({}, m); });
  h.state.chatOldestId = h.state.chatOlderMessages.length ? h.state.chatOlderMessages[0].id : null;
  h.state.chatHasMore = false;
}

(async () => {
  console.log("\n=== CHAT DELTA SYNC FRONTEND REGRESSIONS ===");
  console.log("source: " + (process.env.KANDID_APP_CORE || "working tree") + "\n");

  // ---------------------------------------------------------------- 1
  console.log("--- 1. Zero-overlap window slide (120 loaded + 60 burst) ---");
  {
    const server = makeServer(120);
    const h = build(server, {});
    await openThread(h);
    const beforeOpen = allStoredIds(h);
    check("initial page loads the newest 50", beforeOpen.length === 50, "got " + beforeOpen.length);
    const newIds = addMessages(server, 60);
    const requestStart = server.requests.length;
    await h.load(true);
    const pollRequests = server.requests.slice(requestStart);
    const after = allStoredIds(h);
    check("no previously loaded message disappears", missingFrom(beforeOpen, after).length === 0,
      "missing " + JSON.stringify(missingFrom(beforeOpen, after)));
    check("all 60 new messages are reachable", missingFrom(newIds, after).length === 0,
      "missing " + JSON.stringify(missingFrom(newIds, after)));
    check("110 messages held in total", after.length === 110, "got " + after.length);
    check("no duplicate ids", dupCount(after) === 0, "dups " + dupCount(after));
    check("the arrival used the append path", h.renders.length >= 1 && h.renders[h.renders.length - 1].append === true);
    check("the poll carried after_id and known_ids",
      pollRequests.some(function(u) { return /after_id=/.test(u) && /known_ids=/.test(u); }),
      pollRequests.join(" | "));
    check("only the first page of the poll reconciles known ids",
      pollRequests.filter(function(u) { return /known_ids=/.test(u); }).length === 1);
    const visible = server.messages.filter(function(m) { return !server.hidden[m.id]; }).map(function(m) { return m.id; });
    check("held messages are chronological and contiguous",
      JSON.stringify(after) === JSON.stringify(visible.slice(-after.length)));
  }

  // ---------------------------------------------------------------- 2
  console.log("\n--- 2. 120-message arrival burst ---");
  {
    const server = makeServer(30);
    const h = build(server, {});
    await openThread(h);
    const before = allStoredIds(h);
    const ids = addMessages(server, 120);
    await h.load(true);
    const after = allStoredIds(h);
    check("every burst message arrives", missingFrom(ids, after).length === 0,
      "missing " + missingFrom(ids, after).length);
    check("nothing that was loaded is lost", missingFrom(before, after).length === 0);
    check("150 messages held", after.length === 150, "got " + after.length);
    check("no duplicates", dupCount(after) === 0);
    check("the burst was paged, not truncated", server.requests.filter(function(u) { return /after_id=/.test(u); }).length >= 3);
  }

  // ---------------------------------------------------------------- 3
  console.log("\n--- 3. 260-message multi-page arrival burst ---");
  {
    const server = makeServer(10);
    const h = build(server, {});
    await openThread(h);
    const ids = addMessages(server, 260);
    await h.load(true);
    const after = allStoredIds(h);
    check("all 260 recovered in one poll cycle", missingFrom(ids, after).length === 0,
      "missing " + missingFrom(ids, after).length);
    check("270 messages held", after.length === 270, "got " + after.length);
    check("no duplicates across pages", dupCount(after) === 0, "dups " + dupCount(after));
    check("the committed cursor is the newest message",
      h.state.chatNewestId === server.messages[server.messages.length - 1].id,
      h.state.chatNewestId);
  }

  // ---------------------------------------------------------------- 4
  console.log("\n--- 4. Delete-for-me on a message held only in chatOlderMessages ---");
  {
    const server = makeServer(120);
    const h = build(server, {});
    await openThread(h);
    // m_50 lives only in the older store (the loaded window is m_70..m_119).
    seedOlderHistory(h, server.messages.slice(0, 70));
    const target = "m_50";
    check("target is held in the older store only",
      h.state.chatOlderMessages.some(function(m) { return m.id === target; }) &&
      !h.state.chatLoadedMessages.some(function(m) { return m.id === target; }));
    // Give it a DOM node too, so removal is observable.
    const targetNode = makeNode("div");
    targetNode.dataset.msgId = target;
    h.container.appendChild(targetNode);

    server.hidden[target] = true;
    await h.load(true);
    check("deleted id left chatOlderMessages",
      !h.state.chatOlderMessages.some(function(m) { return m.id === target; }));
    check("deleted id left chatLoadedMessages",
      !h.state.chatLoadedMessages.some(function(m) { return m.id === target; }));
    check("deleted id left the DOM", h.container.querySelector('[data-msg-id="' + target + '"]') === null);
    check("deleted id entered the hidden ledger", h.state.chatHiddenIds.indexOf(target) !== -1);
    check("nothing else was lost", allStoredIds(h).length >= 100);
  }

  // ---------------------------------------------------------------- 5
  console.log("\n--- 5. Delete-for-me at the history boundary ---");
  {
    const server = makeServer(120);
    const h = build(server, {});
    await openThread(h);
    h.state.chatOlderMessages = server.messages.slice(0, 70).slice(-70);
    h.state.chatOldestId = h.state.chatOlderMessages[0].id;
    const boundaryId = h.state.chatOldestId;
    server.hidden[boundaryId] = true;
    // The known-id budget covers the newest 100 ids first, so the oldest id is
    // reached by the rotation on the following poll.
    await h.load(true);
    await h.load(true);
    check("boundary message removed from the older store",
      !h.state.chatOlderMessages.some(function(m) { return m.id === boundaryId; }));
    check("cursor advanced past the removed message",
      h.state.chatOldestId !== boundaryId, String(h.state.chatOldestId));
    check("the cursor still resolves", h.state.chatOldestId !== null);
  }

  // ---------------------------------------------------------------- 6
  console.log("\n--- 6. Delete-for-everyone while the thread stays open ---");
  {
    const server = makeServer(60);
    const h = build(server, {});
    await openThread(h);
    const target = "m_55";
    server.tombstoned[target] = true;
    const rendersBefore = h.renders.length;
    await h.load(true);
    const stored = h.state.chatLoadedMessages.find(function(m) { return m.id === target; });
    check("stored message became a tombstone", !!stored && stored.message_type === "deleted");
    check("tombstone masked the content", !!stored && stored.content === "Message deleted");
    check("the bubble was patched in place",
      h.container.querySelector('[data-msg-id="' + target + '"]') !== null &&
      h.container.querySelector('[data-msg-id="' + target + '"]').dataset.renderedContent === "Message deleted");
    const threadRenders = h.renders.slice(rendersBefore).filter(function(r) { return r.target === "thread"; });
    check("no full-thread repaint", threadRenders.length === 0, JSON.stringify(threadRenders));
    check("no message was dropped", allStoredIds(h).length === 50);
  }

  // ---------------------------------------------------------------- 7
  console.log("\n--- 7. Receipt-only update with no full repaint ---");
  {
    const server = makeServer(40);
    const h = build(server, {});
    await openThread(h);
    // A delta poll yields no new rows: it must not repaint.
    const rendersBefore = h.renders.length;
    await h.load(true);
    check("delta poll with nothing new does not repaint", h.renders.length === rendersBefore);

    // Force the periodic full page (receipt refresh) and mark one read.
    const mine = server.messages.filter(function(m) { return m.sender_id === ME; });
    const target = mine[mine.length - 2];
    target.read_at = new Date(BASE + 999 * 60000).toISOString();
    h.state.chatLastFullSyncAt = 0;
    const receiptsBefore = h.receipts.length;
    await h.load(true);
    check("receipt-only full page does not repaint", h.renders.length === rendersBefore,
      "renders=" + (h.renders.length - rendersBefore));
    check("receipt patch ran once", h.receipts.length === receiptsBefore + 1);
    check("scroll position untouched", h.container.scrollTop === h.container.scrollHeight);
  }

  // ---------------------------------------------------------------- 8
  console.log("\n--- 8. Cache hydration followed by deletion reconciliation ---");
  {
    const server = makeServer(20);
    const h1 = build(server, {});
    await openThread(h1);
    // Seed a v2 cache that still contains an id the user already deleted.
    h1.built.writeChatCache(UID, server.messages.slice(-5), ["m_15"]);
    const raw = h1.storage.getItem("kandid_chat_cache_v1_" + encodeURIComponent(ME) + "_" + encodeURIComponent(UID));
    const parsedCache = raw ? JSON.parse(raw) : {};
    check("cache was written as v2", parsedCache.v === 2, "v=" + parsedCache.v);
    check("cache carries the hidden ledger", Array.isArray(parsedCache.hidden) && parsedCache.hidden.indexOf("m_15") !== -1);

    // Reopen: hydration must not bring the deleted message back.
    const h2 = build(server, { storage: h1.storage });
    server.hidden["m_15"] = true;
    await h2.built.loadChatMessages(UID, false);
    check("hydration excluded the hidden id",
      !h2.state.chatLoadedMessages.some(function(m) { return m.id === "m_15"; }));
    const hydratedDom = h2.renders[0] && h2.renders[0].ids;
    check("the first paint never showed the hidden id",
      !hydratedDom || hydratedDom.indexOf("m_15") === -1, JSON.stringify(hydratedDom));
    await h2.load(true);
    check("a poll cannot resurrect it",
      !h2.state.chatLoadedMessages.some(function(m) { return m.id === "m_15"; }));
  }

  // ---------------------------------------------------------------- 9
  console.log("\n--- 9. Conversation switch during an in-flight sync ---");
  {
    const server = makeServer(40);
    let release = null;
    const h = build(server, {
      before: function(url, q) {
        if (q.after_id && !release) {
          return new Promise(function(resolve) { release = resolve; });
        }
        return undefined;
      },
    });
    await openThread(h);
    const beforeMessages = allStoredIds(h);
    const beforeCursor = h.state.chatNewestId;
    const pending = h.load(true);
    addMessages(server, 5);
    h.state.activeChatUser = "u_someone_else";
    if (release) release(await apiFor(server)("/api/chat/messages?chat_id=" + UID + "&after_id=" + beforeCursor));
    await pending;
    check("stale response did not mutate the stores",
      JSON.stringify(allStoredIds(h)) === JSON.stringify(beforeMessages));
    check("stale response did not commit the cursor", h.state.chatNewestId === beforeCursor);
  }

  // ---------------------------------------------------------------- 10
  console.log("\n--- 10. Invalid cursor recovery ---");
  {
    const server = makeServer(80);
    let rejected = false;
    const h = build(server, {
      before: function(url, q) {
        if (q.after_id && !rejected) {
          rejected = true;
          return { success: false, error: "sync_cursor_invalid", messages: [] };
        }
        return undefined;
      },
    });
    await openThread(h);
    addMessages(server, 3);
    await h.load(true);
    check("the rejected cursor was dropped", rejected === true);
    // The fallback page keeps what was already held and picks up the 3 missed
    // messages, so recovery never costs the thread its history.
    check("the client recovered onto a full page",
      h.state.chatLoadedMessages.length === 53, "got " + h.state.chatLoadedMessages.length);
    check("the missed messages were recovered",
      h.state.chatLoadedMessages.some(function(m) { return m.id === "m_81"; }));
    check("sync capability is advertised again", h.state.chatSyncProtocol === 1);
    check("the newest message is present",
      h.state.chatLoadedMessages[h.state.chatLoadedMessages.length - 1].id ===
      server.messages[server.messages.length - 1].id);
  }

  // ---------------------------------------------------------------- 11
  console.log("\n--- 11. Legacy server without sync capability ---");
  {
    const server = makeServer(120);
    server.sync = false;
    const h = build(server, {});
    await openThread(h);
    check("protocol stays at legacy", h.state.chatSyncProtocol === 0);
    const before = allStoredIds(h);
    addMessages(server, 10);
    await h.load(true);
    const after = allStoredIds(h);
    check("no after_id was ever sent",
      server.requests.every(function(u) { return !/after_id=/.test(u); }),
      server.requests.join(" | "));
    check("no known_ids was ever sent",
      server.requests.every(function(u) { return !/known_ids=/.test(u); }));
    // A legacy server has no delta contract: this path is explicitly degraded
    // (the newest window is re-fetched, so a zero-overlap slide can drop rows).
    // What must hold is that it never invents messages or desynchronises.
    check("legacy path renders the newest page",
      missingFrom(server.messages.slice(-50).map(function(m) { return m.id; }), after).length === 0);
    check("legacy path adds no duplicates", dupCount(after) === 0);
    check("legacy path is at most the newest window", after.length <= 50, "got " + after.length);
  }

  // ---------------------------------------------------------------- 12
  console.log("\n--- 12. Mixed sequence: no duplicates, gaps or ordering errors ---");
  {
    const server = makeServer(100);
    const h = build(server, {});
    await openThread(h);
    addMessages(server, 7);
    await h.load(true);
    server.hidden["m_95"] = true;
    server.tombstoned["m_97"] = true;
    await h.load(true);
    addMessages(server, 13);
    await h.load(true);
    const ids = allStoredIds(h);
    check("no duplicates after the mixed sequence", dupCount(ids) === 0, "dups " + dupCount(ids));
    const visible = server.messages.filter(function(m) { return !server.hidden[m.id]; }).map(function(m) { return m.id; });
    const expectedTail = visible.slice(-ids.length);
    check("the held window is a contiguous tail of the visible thread",
      JSON.stringify(ids) === JSON.stringify(expectedTail),
      "held=" + ids.length + " expected=" + expectedTail.length);
    check("deleted id is gone", ids.indexOf("m_95") === -1);
    check("tombstone is present", ids.indexOf("m_97") !== -1);
    const tomb = h.state.chatLoadedMessages.find(function(m) { return m.id === "m_97"; });
    check("tombstone content is masked", !!tomb && tomb.content === "Message deleted");
  }

  // ---------------------------------------------------------------- units
  console.log("\n--- 13. Signature / ledger units ---");
  {
    const server = makeServer(5);
    const h = build(server, {});
    const sig = h.built.chatMessagesSignature;
    const base = [{ id: "a", content: "hi", message_type: "text", reactions: [], read_at: null }];
    check("receipt-only change keeps the signature",
      sig(base) === sig([{ id: "a", content: "hi", message_type: "text", reactions: [], read_at: "2026-01-01T00:00:09" }]));
    check("content change alters the signature",
      sig(base) !== sig([{ id: "a", content: "bye", message_type: "text", reactions: [], read_at: null }]));
    check("tombstone alters the signature",
      sig(base) !== sig([{ id: "a", content: "Message deleted", message_type: "deleted", reactions: [], read_at: null }]));
    check("media alter the signature",
      sig(base) !== sig([{ id: "a", content: "hi", message_type: "photo", media_url: "https://x/y.jpg", reactions: [], read_at: null }]));
    check("reply target alters the signature",
      sig(base) !== sig([{ id: "a", content: "hi", message_type: "text", reply_to: { id: "z", content: "q" }, reactions: [], read_at: null }]));
    check("reaction alters the signature",
      sig(base) !== sig([{ id: "a", content: "hi", message_type: "text", reactions: [{ emoji: "🔥", user_id: ME }], read_at: null }]));

    h.built.writeChatCache(UID, server.messages, ["m_2"]);
    const back = h.built.readChatCache(UID);
    check("cache reads back without the hidden id",
      !back.some(function(m) { return m.id === "m_2"; }));
    check("cache drops the id it was told to hide", back.length === 4, "got " + back.length);
    check("hidden ledger round-trips", h.built.readChatCacheHidden(UID).indexOf("m_2") !== -1);

    // A v1 cache from the previous release must still hydrate.
    h.storage.setItem("kandid_chat_cache_v1_" + encodeURIComponent(ME) + "_" + encodeURIComponent(UID),
      JSON.stringify({ v: 1, saved_at: "2026-01-01T00:00:00", messages: server.messages.slice(0, 3) }));
    const v1 = h.built.readChatCache(UID);
    check("v1 caches still hydrate", v1.length === 3, "got " + v1.length);
  }

  // ---------------------------------------------------------------- 14
  console.log("\n--- 14. Periodic full page preserves the accumulated thread ---");
  {
    const server = makeServer(120);
    const h = build(server, {});
    await openThread(h);
    addMessages(server, 60);
    await h.load(true);
    const beforeIds = allStoredIds(h);
    check("thread accumulated by delta", beforeIds.length === 110, "got " + beforeIds.length);
    h.state.chatLastFullSyncAt = 0;   // force the periodic full page
    await h.load(true);
    const afterIds = allStoredIds(h);
    check("full page did not shrink the thread to the server window",
      afterIds.length === 110, "got " + afterIds.length);
    check("full page lost no message", missingFrom(beforeIds, afterIds).length === 0,
      "missing " + JSON.stringify(missingFrom(beforeIds, afterIds)));
    check("full page added no duplicates", dupCount(afterIds) === 0);
    check("cursor still points at the newest held message",
      h.state.chatNewestId === beforeIds[beforeIds.length - 1]);
  }

  console.log("\n--- 15. Full page refreshes receipts in place ---");
  {
    const server = makeServer(60);
    const h = build(server, {});
    await openThread(h);
    const mine = server.messages.filter(function(m) { return m.sender_id === ME; });
    const target = mine[mine.length - 1];
    target.read_at = new Date(BASE + 7000 * 60000).toISOString();
    h.state.chatLastFullSyncAt = 0;
    const rendersBefore = h.renders.length;
    const receiptsBefore = h.receipts.length;
    await h.load(true);
    check("full-page receipt refresh does not repaint", h.renders.length === rendersBefore,
      "renders=" + (h.renders.length - rendersBefore));
    check("full-page receipt refresh patches receipts",
      h.receipts.length === receiptsBefore + 1);
    check("the refreshed message is still held",
      h.state.chatLoadedMessages.some(function(m) { return m.id === target.id; }));
  }

  console.log("\n--- 16. Superseded cached open still reconciles chatHasMore ---");
  {
    const server = makeServer(120);
    const h = build(server, {});
    // Simulate a cached thread whose initial open painted 50 cached rows and
    // set chatHasMore=false, chatHasMoreKnown=false, before a silent poll
    // (or quick send) superseded the initial request.
    h.state.chatOlderForUser = UID;
    h.state.chatLoadedMessages = server.messages.slice(-50);
    h.state.chatOldestId = h.state.chatLoadedMessages[0].id;
    h.state.chatNewestId = h.state.chatLoadedMessages[h.state.chatLoadedMessages.length - 1].id;
    h.state.chatNewestCreatedAt = h.state.chatLoadedMessages[h.state.chatLoadedMessages.length - 1].created_at;
    h.state.chatSyncProtocol = 1;
    h.state.chatLastFullSyncAt = Date.now();
    h.state.chatHasMore = false;
    h.state.chatHasMoreKnown = false;
    h.container.children = [makeNode("div")];
    await h.load(true);
    check("silent poll after cached open fetches full page and restores chatHasMore",
      h.state.chatHasMore === true, "chatHasMore=" + h.state.chatHasMore);
    check("chatHasMoreKnown marked true after full page",
      h.state.chatHasMoreKnown === true, "chatHasMoreKnown=" + h.state.chatHasMoreKnown);
  }

  console.log("\n--- 17. Periodic full page does not override exhausted older history ---");
  {
    const server = makeServer(120);
    const h = build(server, {});
    await openThread(h);
    seedOlderHistory(h, server.messages.slice(0, 70));
    h.state.chatHasMore = false;
    h.state.chatHasMoreKnown = true;
    h.state.chatLastFullSyncAt = 0;
    await h.load(true);
    check("exhausted older history keeps chatHasMore false",
      h.state.chatHasMore === false, "chatHasMore=" + h.state.chatHasMore);
  }

  console.log("\n=========================================");
  if (fail) {
    console.log("FAILED: " + fail + " of " + (pass + fail) + " checks");
    process.exit(1);
  }
  console.log("ALL " + pass + " DELTA-SYNC CHECKS PASSED");
})();
