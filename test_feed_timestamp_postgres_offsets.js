#!/usr/bin/env node
/**
 * Focused regression tests for the PostgreSQL timestamp format in the live feed.
 *
 * Production PostgreSQL returns created_at as text with a two-digit zone offset:
 *
 *     2026-11-15 04:24:07.141077+00
 *
 * V8 parses that as an Invalid Date, so parseMomentTimestamp() returned null,
 * formatFeedCardTime() fell back to "just now", and the ticker kept recomputing
 * the same invalid value — every production card was frozen at "just now".
 *
 * The *real* code is extracted from app_core.js and run against a fake clock, so
 * nothing waits for real minutes:
 *
 *   - normalizeMomentTimestampZone / parseMomentTimestamp
 *   - formatTimeAgoClean / formatFeedCardTime
 *   - updateAllMomentTimestamps + the shared ticker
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
const SHARED = sliceBetween('function formatTimeAgoClean(', 'function getApproxLocationString(');

const BASE = Date.parse('2026-12-03T06:00:00Z');

// The exact string production serves for a real post (captured from
// https://kandid-app-1.onrender.com/api/feed). Its server-side timeAgo at BASE
// is "2 WEEKS AGO".
const PROD_CREATED_AT = '2026-11-15 04:24:07.141077+00';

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

function createEnv() {
  intervals = [];
  let cleared = [];

  const listeners = {};
  const elements = [];

  function setIntervalStub(fn, ms) {
    const id = intervals.length + 1;
    intervals.push({ id, fn, ms });
    return id;
  }
  function clearIntervalStub(id) {
    cleared.push(id);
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
    tick() {
      const active = intervals.filter((entry) => !entry.cleared);
      if (!active.length) throw new Error('no active interval to tick');
      active[active.length - 1].fn();
    },
    activeIntervals() {
      return intervals.filter((entry) => !entry.cleared);
    }
  };
}

const ms = (env, raw) => {
  const dt = env.context.parseMomentTimestamp(raw);
  return dt === null ? null : dt.getTime();
};

console.log('=== POSTGRES OFFSET TIMESTAMP TESTS (fake clock) ===');

// ─────────────────────────────────────────────────────────────────────────
// 1. The exact production format: "2026-11-15 04:24:07.141077+00"
// ─────────────────────────────────────────────────────────────────────────
section('1. PostgreSQL two-digit offset "+00"');
{
  const env = createEnv();
  setNow(BASE);

  check('"+00" is not an Invalid Date', ms(env, PROD_CREATED_AT) !== null, ms(env, PROD_CREATED_AT));
  check('"+00" means UTC, to the millisecond',
    ms(env, PROD_CREATED_AT) === Date.parse('2026-11-15T04:24:07.141Z'),
    ms(env, PROD_CREATED_AT));
  check('"+00" matches the equivalent Z notation exactly',
    ms(env, PROD_CREATED_AT) === ms(env, '2026-11-15T04:24:07.141077Z'));
  check('"+00" and "+00:00" are the same instant',
    ms(env, PROD_CREATED_AT) === ms(env, '2026-11-15 04:24:07.141077+00:00'));
  check('the production post reads "2 WEEKS AGO" (server timeAgo agrees)',
    env.context.formatTimeAgoClean(PROD_CREATED_AT) === '2 WEEKS AGO',
    env.context.formatTimeAgoClean(PROD_CREATED_AT));
  check('the production post reads "2w ago" on a compact card',
    env.context.formatFeedCardTime(PROD_CREATED_AT) === '2w ago',
    env.context.formatFeedCardTime(PROD_CREATED_AT));

  // A second real production row: 2026-10-27 08:24:58.085517+00
  check('another production row reads "1 MONTH AGO"',
    env.context.formatTimeAgoClean('2026-10-27 08:24:58.085517+00') === '1 MONTH AGO',
    env.context.formatTimeAgoClean('2026-10-27 08:24:58.085517+00'));
}

// ─────────────────────────────────────────────────────────────────────────
// 2–4. "+05", "+0530", "+05:30" are real offsets, not UTC
// ─────────────────────────────────────────────────────────────────────────
section('2-4. Offset variants are interpreted as offsets');
{
  const env = createEnv();
  setNow(BASE);

  const utc = ms(env, '2026-11-15T04:24:07.141077Z');

  check('"+05" parses (not Invalid Date)', ms(env, '2026-11-15 04:24:07.141077+05') !== null);
  check('"+05" is UTC+05:00',
    ms(env, '2026-11-15 04:24:07.141077+05') === Date.parse('2026-11-14T23:24:07.141Z'),
    ms(env, '2026-11-15 04:24:07.141077+05'));
  check('"+05" is 5 hours from the same clock reading in UTC',
    utc - ms(env, '2026-11-15 04:24:07.141077+05') === 5 * 3600 * 1000,
    utc - ms(env, '2026-11-15 04:24:07.141077+05'));

  check('"+0530" parses (not Invalid Date)', ms(env, '2026-11-15 04:24:07.141077+0530') !== null);
  check('"+0530" is UTC+05:30',
    ms(env, '2026-11-15 04:24:07.141077+0530') === Date.parse('2026-11-14T22:54:07.141Z'),
    ms(env, '2026-11-15 04:24:07.141077+0530'));
  check('"+05:30" parses (not Invalid Date)', ms(env, '2026-11-15 04:24:07.141077+05:30') !== null);
  check('"+0530" and "+05:30" are the same instant',
    ms(env, '2026-11-15 04:24:07.141077+0530') === ms(env, '2026-11-15 04:24:07.141077+05:30'));
  check('"+0530" is 30 minutes from "+05"',
    ms(env, '2026-11-15 04:24:07.141077+05') - ms(env, '2026-11-15 04:24:07.141077+0530') === 30 * 60 * 1000);

  // Negative offsets are offsets too.
  check('"-05" is UTC-05:00',
    ms(env, '2026-11-15 04:24:07.141077-05') === Date.parse('2026-11-15T09:24:07.141Z'),
    ms(env, '2026-11-15 04:24:07.141077-05'));
  check('"-0530" is UTC-05:30',
    ms(env, '2026-11-15 04:24:07.141077-0530') === Date.parse('2026-11-15T09:54:07.141Z'),
    ms(env, '2026-11-15 04:24:07.141077-0530'));

  // A zone that is already correct is never rewritten or given a second "Z".
  check('an existing ISO offset is left alone',
    ms(env, '2026-11-15T04:24:07.141077+05:30') === Date.parse('2026-11-14T22:54:07.141Z'));
  check('an existing Z is left alone',
    ms(env, '2026-11-15T04:24:07.141077Z') === Date.parse('2026-11-15T04:24:07.141Z'));
}

// ─────────────────────────────────────────────────────────────────────────
// 5–6. Existing formats keep working
// ─────────────────────────────────────────────────────────────────────────
section('5-6. NAIVE SQLITE AND ISO "Z" STILL WORK');
{
  const env = createEnv();
  setNow(BASE);

  check('naive SQLite form is still UTC',
    ms(env, '2026-11-15 04:24:07.141077') === Date.parse('2026-11-15T04:24:07.141Z'),
    ms(env, '2026-11-15 04:24:07.141077'));
  check('naive SQLite and "+00" agree',
    ms(env, '2026-11-15 04:24:07.141077') === ms(env, PROD_CREATED_AT));
  check('ISO "Z" is unchanged',
    ms(env, '2026-11-15T04:24:07.141077Z') === Date.parse('2026-11-15T04:24:07.141Z'));
  check('lowercase "z" is unchanged',
    ms(env, '2026-11-15T04:24:07.141077z') === Date.parse('2026-11-15T04:24:07.141Z'));
  check('naive SQLite label at 30m', env.context.formatFeedCardTime('2026-12-03 05:30:00') === '30m ago',
    env.context.formatFeedCardTime('2026-12-03 05:30:00'));
  check('ISO Z label at 30m', env.context.formatFeedCardTime('2026-12-03T05:30:00.000Z') === '30m ago');
  check('fractional seconds survive normalisation',
    ms(env, '2026-12-03 05:59:59.999+00') === Date.parse('2026-12-03T05:59:59.999Z'));
}

// ─────────────────────────────────────────────────────────────────────────
// 7. Relative ages are correct for every zone variant
// ─────────────────────────────────────────────────────────────────────────
section('7. Relative time per offset variant at the same instant');
{
  const env = createEnv();
  setNow(BASE);

  // One instant, written five ways: 2026-12-03T05:29:00Z (31 minutes ago).
  const sameInstant = [
    ['2026-12-03 05:29:00+00', '31m ago'],
    ['2026-12-03 10:29:00+05', '31m ago'],
    ['2026-12-03 10:59:00+0530', '31m ago'],
    ['2026-12-03 10:59:00+05:30', '31m ago'],
    ['2026-12-03T05:29:00Z', '31m ago'],
    ['2026-12-03 05:29:00', '31m ago']
  ];
  sameInstant.forEach(([raw, expected]) => {
    check('"' + raw + '" -> ' + expected,
      env.context.formatFeedCardTime(raw) === expected,
      env.context.formatFeedCardTime(raw));
  });

  // The ladder holds for a "+00" value at each boundary.
  const ladder = [
    ['2026-12-03 05:59:30+00', 'just now'],
    ['2026-12-03 05:59:00+00', '1m ago'],
    ['2026-12-03 05:00:00+00', '1h ago'],
    ['2026-12-02 06:00:00+00', '1d ago'],
    ['2026-11-19 06:00:00+00', '2w ago'],
    ['2026-10-24 06:00:00+00', '1mo ago']
  ];
  ladder.forEach(([raw, expected]) => {
    check('"+00" ladder "' + raw + '" -> ' + expected,
      env.context.formatFeedCardTime(raw) === expected,
      env.context.formatFeedCardTime(raw));
  });
}

// ─────────────────────────────────────────────────────────────────────────
// 8–9. Invalid and future timestamps stay safe
// ─────────────────────────────────────────────────────────────────────────
section('8-9. Invalid and future timestamps');
{
  const env = createEnv();
  setNow(BASE);

  const invalid = ['', '   ', 'not-a-date', null, undefined, '2026-13-45 99:99:99',
    '2026-11-15 04:24:07.141077+', '2026-11-15 04:24:07.141077++00',
    '2026-11-15+00'];
  invalid.forEach((raw) => {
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

  // Values that were already accepted before this change keep their exact
  // meaning: a date-only value is UTC midnight ("Z" appended to a value with no
  // time component), and the degenerate "+00" alone never throws.
  check('date-only value is still UTC midnight',
    ms(env, '2026-11-15') === Date.parse('2026-11-15T00:00:00.000Z'),
    ms(env, '2026-11-15'));
  check('degenerate "+00" alone does not throw',
    (() => { try { env.context.parseMomentTimestamp('+00'); return true; } catch (e) { return false; } })());

  check('future "+00" timestamp never ages into the past',
    env.context.formatTimeAgoClean('2026-12-03 06:05:00+00') === 'JUST NOW',
    env.context.formatTimeAgoClean('2026-12-03 06:05:00+00'));
  check('future "+00" compact reads "just now"',
    env.context.formatFeedCardTime('2026-12-03 06:05:00+00') === 'just now');
  check('future "+0530" reads "just now"',
    env.context.formatFeedCardTime('2026-12-03 11:35:00+0530') === 'just now',
    env.context.formatFeedCardTime('2026-12-03 11:35:00+0530'));
}

// ─────────────────────────────────────────────────────────────────────────
// 10. The live ticker corrects a card that rendered "just now"
// ─────────────────────────────────────────────────────────────────────────
section('10. Live ticker updates the production timestamp without reload');
{
  const env = createEnv();
  setNow(BASE);

  // Exactly what production painted before this fix: the relative label was the
  // "just now" fallback, while data-created-at held the real Postgres value.
  const prodCard = env.addCard({ raw: PROD_CREATED_AT, style: 'compact', text: 'just now' });

  env.tick();
  check('the production card leaves "just now" for "2w ago"',
    prodCard.textContent === '2w ago', prodCard.textContent);
  check('the label was written to the existing node (no reload)',
    prodCard.writes === 1 && env.elements[0] === prodCard, prodCard.writes);

  // It keeps advancing in place afterwards.
  advance(7 * 24 * 3600);
  env.tick();
  check('the same card advances to "3w ago" a week later',
    prodCard.textContent === '3w ago', prodCard.textContent);

  // A fresh "+00" post ticks just now -> 1m -> 2m like the SQLite shape does.
  setNow(BASE);
  const fresh = env.addCard({ raw: '2026-12-03 05:59:59.512345+00', style: 'compact', text: 'just now' });
  env.tick();
  check('fresh "+00" post starts at "just now"', fresh.textContent === 'just now', fresh.textContent);
  advance(60);
  env.tick();
  check('fresh "+00" post advances to "1m ago"', fresh.textContent === '1m ago', fresh.textContent);
  advance(60);
  env.tick();
  check('fresh "+00" post advances to "2m ago"', fresh.textContent === '2m ago', fresh.textContent);

  // The uppercase label row (Community) is corrected by the same tick.
  const community = env.addCard({ raw: PROD_CREATED_AT, text: 'JUST NOW' });
  env.tick();
  check('the label-row style is corrected too', community.textContent === '2 WEEKS AGO', community.textContent);
}

// ── Summary ───────────────────────────────────────────────────────────────
console.log('\n=========================================');
console.log('Checks: ' + (pass + fail) + ' | Passed: ' + pass + ' | Failed: ' + fail);
if (fail > 0) {
  console.error('POSTGRES OFFSET TIMESTAMP TESTS FAILED');
  process.exit(1);
}
console.log('ALL POSTGRES OFFSET TIMESTAMP TESTS PASSED');
