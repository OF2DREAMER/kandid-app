#!/usr/bin/env node
/**
 * Focused regression tests for live relative feed timestamps.
 *
 * The *real* code is extracted from app_core.js and executed against a fake
 * clock, so nothing here waits for real minutes:
 *
 *   - formatTimeAgoClean / formatFeedCardTime  (shared formatters)
 *   - parseMomentTimestamp                     (shared parser)
 *   - updateAllMomentTimestamps + ticker        (live labels, lifecycle)
 *
 * Covered: just now -> 1m -> 2m, the hour/day/week/month/year ladder, existing
 * posts, invalid and future timestamps, live updates while the feed stays open,
 * cards added by pagination, duplicate-timer prevention, timer cleanup, hidden
 * tab behaviour and For You / Nearby / Community consistency.
 *
 * Read-only: app_core.js is parsed, never modified. No server, no database.
 */

'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const APP_JS = path.join(__dirname, 'app_core.js');
const SRC = fs.readFileSync(APP_JS, 'utf8');

function sliceBetween(startMarker, endMarker) {
  const start = SRC.indexOf(startMarker);
  if (start === -1) throw new Error('Missing start marker: ' + startMarker);
  const end = SRC.indexOf(endMarker, start + startMarker.length);
  if (end === -1) throw new Error('Missing end marker: ' + endMarker);
  return SRC.slice(start, end);
}

// The shared timestamp block: formatters, parser, ticker and its registration.
const SHARED = sliceBetween(
  'function formatTimeAgoClean(',
  'function getApproxLocationString('
);
// Card renderers, checked for the shared live-timestamp contract.
const RENDER_FEED = sliceBetween(
  'function renderFeedCards(moments, container, options) {',
  'function attachCardInteractions('
);
const RENDER_COMM = sliceBetween(
  'function renderCommunityCards(moments, container, mode) {',
  'window.renderCommunityCards = renderCommunityCards;'
);

const BASE = Date.parse('2026-12-03T06:00:00Z');

let pass = 0;
let fail = 0;

function check(desc, cond, detail) {
  if (cond) {
    pass++;
    console.log('  PASS: ' + desc);
  } else {
    fail++;
    console.error('  FAIL: ' + desc + (detail === undefined ? '' : ' -> ' + JSON.stringify(detail)));
  }
}

function section(title) {
  console.log('\n--- ' + title + ' ---');
}

// ── Fake clock ────────────────────────────────────────────────────────────
let clockNow = BASE;

class FakeDate extends Date {
  constructor(...args) {
    if (args.length === 0) {
      super(clockNow);
    } else {
      super(...args);
    }
  }
  static now() {
    return clockNow;
  }
}

function setNow(ms) {
  clockNow = ms;
}

function advance(seconds) {
  clockNow += seconds * 1000;
}

// ── Minimal DOM + timer harness ───────────────────────────────────────────
let intervals;
let clearedIds;

function createEnv() {
  intervals = [];
  clearedIds = [];

  const listeners = {};
  const elements = [];

  function setIntervalStub(fn, ms) {
    const id = intervals.length + 1;
    intervals.push({ id, fn, ms, cleared: false });
    return id;
  }
  function clearIntervalStub(id) {
    clearedIds.push(id);
    intervals.forEach((entry) => {
      if (entry.id === id) entry.cleared = true;
    });
  }

  const doc = {
    hidden: false,
    addEventListener(type, fn) {
      (listeners[type] = listeners[type] || []).push(fn);
    },
    dispatch(type) {
      (listeners[type] || []).forEach((fn) => fn());
    },
    querySelectorAll(sel) {
      if (sel !== '.moment-live-timestamp[data-created-at]') return [];
      return elements.filter((el) => Object.prototype.hasOwnProperty.call(el.attrs, 'data-created-at'));
    }
  };

  function addCard(opts) {
    opts = opts || {};
    const el = {
      attrs: {},
      writes: 0,
      _text: opts.text === undefined ? '' : String(opts.text),
      getAttribute(k) {
        return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null;
      },
      get textContent() {
        return this._text;
      },
      set textContent(val) {
        this.writes++;
        this._text = String(val);
      }
    };
    if (Object.prototype.hasOwnProperty.call(opts, 'raw')) el.attrs['data-created-at'] = opts.raw;
    if (opts.style) el.attrs['data-time-style'] = opts.style;
    elements.push(el);
    return el;
  }

  const context = {
    window: {},
    document: doc,
    Date: FakeDate,
    Math,
    String,
    Number,
    Object,
    Array,
    JSON,
    isNaN,
    console,
    setInterval: setIntervalStub,
    clearInterval: clearIntervalStub
  };
  vm.createContext(context);
  vm.runInContext(SHARED, context);

  return {
    context,
    win: context.window,
    doc,
    elements,
    addCard,
    listeners,
    tick() {
      const active = intervals.filter((entry) => !entry.cleared);
      if (!active.length) throw new Error('no active interval to tick');
      active[active.length - 1].fn();
    },
    activeIntervals() {
      return intervals.filter((entry) => !entry.cleared);
    },
    removedCard() {
      elements.length = 0;
    }
  };
}

console.log('=== LIVE FEED TIMESTAMP TESTS (fake clock) ===');

// ─────────────────────────────────────────────────────────────────────────
// 1–5. Relative ladder, hour/day formatting and existing posts
// ─────────────────────────────────────────────────────────────────────────
section('1-5. Relative labels from the real creation timestamp');
{
  const env = createEnv();
  setNow(BASE);

  const cases = [
    ['2026-12-03 06:00:00', 'just now', 'JUST NOW', 'just now (0s)'],
    ['2026-12-03 05:59:30', 'just now', 'JUST NOW', 'just now (30s)'],
    ['2026-12-03 05:59:00', '1m ago', '1 MIN AGO', '1 minute'],
    ['2026-12-03 05:58:00', '2m ago', '2 MIN AGO', '2 minutes'],
    ['2026-12-03 05:01:00', '59m ago', '59 MIN AGO', '59 minutes'],
    ['2026-12-03 05:00:00', '1h ago', '1 HR AGO', '1 hour'],
    ['2026-12-03 04:00:00', '2h ago', '2 HR AGO', '2 hours'],
    ['2026-12-02 07:00:00', '23h ago', '23 HR AGO', '23 hours'],
    ['2026-12-02 06:00:00', '1d ago', '1 DAY AGO', '1 day'],
    ['2026-12-01 06:00:00', '2d ago', '2 DAYS AGO', '2 days'],
    ['2026-11-27 06:00:00', '6d ago', '6 DAYS AGO', '6 days'],
    ['2026-11-26 06:00:00', '1w ago', '1 WEEK AGO', '1 week'],
    ['2026-11-19 06:00:00', '2w ago', '2 WEEKS AGO', '2 weeks'],
    ['2026-10-24 06:00:00', '1mo ago', '1 MONTH AGO', '1 month'],
    ['2026-08-15 06:00:00', '3mo ago', '3 MONTHS AGO', '3 months']
  ];

  cases.forEach(([raw, compact, label, name]) => {
    const gotCompact = env.context.formatFeedCardTime(raw);
    const gotLabel = env.context.formatTimeAgoClean(raw);
    check(name + ' -> "' + label + '"', gotLabel === label, gotLabel);
    check(name + ' -> "' + compact + '"', gotCompact === compact, gotCompact);
  });

  // Older than a year falls back to a dated label in both styles.
  const yearOld = env.context.formatTimeAgoClean('2025-07-21 06:00:00');
  check('older than a year falls back to an absolute date', /2025/.test(yearOld) && !/AGO$/.test(yearOld), yearOld);

  // An existing 14m-old post (the age seen on the live feed) reads correctly.
  check('existing post (14m) -> "14m ago"', env.context.formatFeedCardTime('2026-12-03 05:46:00') === '14m ago');
}

// ─────────────────────────────────────────────────────────────────────────
// 6. Invalid and future timestamps are safe
// ─────────────────────────────────────────────────────────────────────────
section('6. Invalid and future timestamps');
{
  const env = createEnv();
  setNow(BASE);

  ['', '   ', 'not-a-date', null, undefined, '2026-13-45 99:99:99'].forEach((raw) => {
    let label;
    let compact;
    try {
      label = env.context.formatTimeAgoClean(raw);
      compact = env.context.formatFeedCardTime(raw);
    } catch (e) {
      label = 'THREW: ' + e.message;
      compact = label;
    }
    check('invalid ' + JSON.stringify(raw) + ' -> "JUST NOW"', label === 'JUST NOW', label);
    check('invalid ' + JSON.stringify(raw) + ' -> "just now"', compact === 'just now', compact);
  });

  // A clock slightly ahead of the server must not age a post into the past.
  check('future +5m never reads "5 MIN AGO"',
    env.context.formatTimeAgoClean('2026-12-03 06:05:00') === 'JUST NOW');
  check('future +5m compact reads "just now"',
    env.context.formatFeedCardTime('2026-12-03 06:05:00') === 'just now');
  check('future +3d reads "JUST NOW"',
    env.context.formatTimeAgoClean('2026-12-06 06:00:00') === 'JUST NOW');

  // Time-zone handling: the same instant in different notations agrees.
  check('offset ISO (+05:30) parses to the same instant',
    env.context.formatFeedCardTime('2026-12-03T11:00:00+05:30') === '30m ago');
  check('an offset instant equal to "now" reads as just now',
    env.context.formatFeedCardTime('2026-12-03T11:30:00+05:30') === 'just now');
  check('naive space form is parsed as UTC',
    env.context.formatFeedCardTime('2026-12-03 05:30:00') === '30m ago');
  check('millisecond UTC form', env.context.formatFeedCardTime('2026-12-03T05:30:00.000Z') === '30m ago');
  check('lowercase zone designator', env.context.formatFeedCardTime('2026-12-03T05:30:00z') === '30m ago');
}

// ─────────────────────────────────────────────────────────────────────────
// 7–8. Live updates in place, including cards added by pagination
// ─────────────────────────────────────────────────────────────────────────
section('7-8. Live updates while the feed stays open');
{
  const env = createEnv();
  setNow(BASE);

  const fresh = env.addCard({ raw: '2026-12-03 06:00:00', style: 'compact', text: 'just now' });
  const older = env.addCard({ raw: '2026-12-03 00:00:00', style: 'compact', text: '6h ago' });
  const cardRef = fresh;

  env.context.updateAllMomentTimestamps();
  check('fresh card starts at "just now"', fresh.textContent === 'just now', fresh.textContent);

  advance(60);
  env.tick();
  check('after 60s the open feed shows "1m ago"', fresh.textContent === '1m ago', fresh.textContent);

  advance(60);
  env.tick();
  check('after 120s it shows "2m ago"', fresh.textContent === '2m ago', fresh.textContent);
  check('the same DOM node is updated (no re-render)', fresh === cardRef && env.elements[0] === cardRef);
  check('only labels that changed are written', older.writes === 0, older.writes);

  // Pagination appends fresh cards after the initial render.
  const paged = env.addCard({ raw: '2026-12-03 05:59:00', style: 'compact', text: 'just now' });
  const pagedLabelRow = env.addCard({ raw: '2026-12-03 05:58:00', text: '2 MIN AGO' });
  env.tick();
  check('a paginated compact card is picked up by the ticker', paged.textContent === '3m ago', paged.textContent);
  check('a paginated label-row card is picked up by the ticker',
    pagedLabelRow.textContent === '4 MIN AGO', pagedLabelRow.textContent);

  advance(3600);
  env.tick();
  check('paginated cards keep advancing', paged.textContent === '1h ago', paged.textContent);
  check('label-row timestamps stay uppercase and in sync',
    pagedLabelRow.textContent === '1 HR AGO', pagedLabelRow.textContent);

  // A card whose timestamp is missing keeps its fallback text and never throws.
  const empty = env.addCard({ raw: '', style: 'compact', text: 'just now' });
  env.tick();
  check('empty timestamp card is left untouched', empty.textContent === 'just now', empty.textContent);
}

// ─────────────────────────────────────────────────────────────────────────
// 9. No duplicate timers, and cleanup when the feed is removed
// ─────────────────────────────────────────────────────────────────────────
section('9. Timer lifecycle');
{
  const env = createEnv();

  check('exactly one ticker at startup', env.activeIntervals().length === 1, env.activeIntervals().length);
  check('ticker runs every 10s', env.activeIntervals()[0].ms === 10000, env.activeIntervals()[0].ms);
  check('ticker interval is exposed for reuse', env.win._momentTimestampInterval === env.activeIntervals()[0].id);

  env.addCard({ raw: '2026-12-03 06:00:00', style: 'compact', text: 'just now' });
  env.context.startMomentTimestampTicker();
  env.context.startMomentTimestampTicker();
  env.tick();
  env.context.updateAllMomentTimestamps();
  check('repeated starts and ticks never duplicate the ticker', env.activeIntervals().length === 1, env.activeIntervals().length);

  // Feed removed (screen torn down): the ticker releases itself.
  env.removedCard();
  env.tick();
  check('ticker stops when no timestamp elements remain', env.activeIntervals().length === 0);
  check('stopped ticker clears its handle', env.win._momentTimestampInterval === null, env.win._momentTimestampInterval);
  check('the interval was cleared, not leaked', clearedIds.length === 1, clearedIds.length);

  env.tick; // no-op guard for readability
  check('further updates with no cards do not restart the ticker', (() => {
    env.context.updateAllMomentTimestamps();
    return env.activeIntervals().length === 0;
  })());

  // Re-render/pagination after teardown restarts exactly one ticker.
  env.addCard({ raw: '2026-12-03 06:00:00', style: 'compact', text: 'just now' });
  env.context.updateAllMomentTimestamps();
  check('a later render restarts a single ticker', env.activeIntervals().length === 1, env.activeIntervals().length);
  check('restart does not register a second ticker alongside it', intervals.length === 2, intervals.length);
}

// ─────────────────────────────────────────────────────────────────────────
// 9b. Hidden tab: paused work, immediate refresh on return
// ─────────────────────────────────────────────────────────────────────────
section('9b. Hidden tab behaviour');
{
  const env = createEnv();
  setNow(BASE);
  const card = env.addCard({ raw: '2026-12-03 06:00:00', style: 'compact', text: 'just now' });
  env.context.updateAllMomentTimestamps();

  env.doc.hidden = true;
  advance(300);
  env.context.updateAllMomentTimestamps();
  check('a hidden tab does no label work', card.textContent === 'just now', card.textContent);

  env.doc.dispatch('visibilitychange');
  check('hiding the tab stops the ticker', env.activeIntervals().length === 0, env.activeIntervals().length);

  env.doc.hidden = false;
  env.doc.dispatch('visibilitychange');
  check('returning to the tab refreshes labels immediately', card.textContent === '5m ago', card.textContent);
  check('returning to the tab restarts exactly one ticker', env.activeIntervals().length === 1, env.activeIntervals().length);

  // Repeated hide/show cycles must not accumulate timers.
  for (let i = 0; i < 3; i++) {
    env.doc.hidden = true;
    env.doc.dispatch('visibilitychange');
    env.doc.hidden = false;
    env.doc.dispatch('visibilitychange');
  }
  check('three hide/show cycles leave one ticker', env.activeIntervals().length === 1, env.activeIntervals().length);
}

// ─────────────────────────────────────────────────────────────────────────
// 10. For You, Nearby and Community stay consistent
// ─────────────────────────────────────────────────────────────────────────
section('10. Feed consistency');
{
  const env = createEnv();
  setNow(BASE);

  check('For You/Nearby cards carry data-created-at live timestamps',
    RENDER_FEED.includes('moment-live-timestamp') && RENDER_FEED.includes('data-created-at="'));
  check('Community cards carry the same data-created-at live timestamps',
    RENDER_COMM.includes('moment-live-timestamp') && RENDER_COMM.includes('data-created-at="'));
  check('both feed renderers read the server creation timestamp',
    RENDER_FEED.includes('m.created_at') && RENDER_COMM.includes('m.created_at'));
  check('renderers no longer freeze a snake_case-only value',
    !RENDER_FEED.includes("escapeHtml(m.created_at || '')") && !RENDER_COMM.includes("escapeHtml(m.created_at || '')"));
  check('For You and Nearby share one compact timestamp markup',
    (RENDER_FEED.match(/data-time-style="compact"/g) || []).length === 1);
  check('For You/Nearby use the shared compact formatter', RENDER_FEED.includes('formatFeedCardTime('));
  check('Community uses the shared formatter', RENDER_COMM.includes('formatTimeAgoClean('));

  // Live updates never rebuild markup.
  const tickSrc = sliceBetween('function updateAllMomentTimestamps() {', 'window.updateAllMomentTimestamps = updateAllMomentTimestamps;');
  check('live updates write text only (no innerHTML rebuild)', !tickSrc.includes('innerHTML') && tickSrc.includes('el.textContent = next'));

  // Same instant, same age, across every surface, and all advance together.
  const compact = env.addCard({ raw: '2026-12-03 04:00:00', style: 'compact', text: '2h ago' });
  const nearby = env.addCard({ raw: '2026-12-03 04:00:00', style: 'compact', text: '2h ago' });
  const community = env.addCard({ raw: '2026-12-03 04:00:00', text: '2 HR AGO' });

  env.tick();
  check('For You, Nearby and Community agree on a 2h-old post',
    compact.textContent === '2h ago' && nearby.textContent === '2h ago' && community.textContent === '2 HR AGO',
    [compact.textContent, nearby.textContent, community.textContent]);

  advance(22 * 3600);
  env.tick();
  check('all three surfaces advance to 1 day together',
    compact.textContent === '1d ago' && nearby.textContent === '1d ago' && community.textContent === '1 DAY AGO',
    [compact.textContent, nearby.textContent, community.textContent]);
}

// ── Summary ───────────────────────────────────────────────────────────────
console.log('\n=========================================');
console.log('Checks: ' + (pass + fail) + ' | Passed: ' + pass + ' | Failed: ' + fail);
if (fail > 0) {
  console.error('LIVE FEED TIMESTAMP TESTS FAILED');
  process.exit(1);
}
console.log('ALL LIVE FEED TIMESTAMP TESTS PASSED');
