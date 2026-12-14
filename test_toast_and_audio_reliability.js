#!/usr/bin/env node
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const cssSrc = fs.readFileSync(path.join(__dirname, 'style.css'), 'utf8');
const jsSrc = fs.readFileSync(path.join(__dirname, 'app_core.js'), 'utf8');

let passed = 0;
let failed = 0;

function check(label, cond, detail) {
  if (cond) {
    console.log('  PASS:', label);
    passed += 1;
  } else {
    console.error('  FAIL:', label, detail || '');
    failed += 1;
  }
}

function sliceBetween(src, startMarker, endMarker) {
  const s = src.indexOf(startMarker);
  if (s < 0) throw new Error('Missing start marker: ' + startMarker);
  const e = src.indexOf(endMarker, s);
  if (e < 0) throw new Error('Missing end marker: ' + endMarker);
  return src.slice(s, e + endMarker.length);
}

console.log('=== TOAST & AMBIENT AUDIO RELIABILITY REGRESSION TESTS ===\n');

// 1. CSS checks: zero translateX(-50%) / width: max-content / header overlap
const toastCssBlock = sliceBetween(cssSrc, '.toast-banner {', '.toast-banner.show {') +
  cssSrc.slice(cssSrc.indexOf('.toast-banner.show {'), cssSrc.indexOf('}', cssSrc.indexOf('.toast-banner.show {')) + 1);

check(
  'Toast CSS centers using layout insets (left: 16px; right: 16px; margin auto) without translateX(-50%)',
  toastCssBlock.includes('left: 16px;') &&
    toastCssBlock.includes('right: 16px;') &&
    toastCssBlock.includes('margin-left: auto;') &&
    toastCssBlock.includes('margin-right: auto;') &&
    !toastCssBlock.includes('translateX(-50%)')
);

check(
  'Toast CSS uses width: fit-content + max-width: calc(100% - 32px) + overflow-wrap: anywhere instead of width: max-content',
  toastCssBlock.includes('width: fit-content;') &&
    toastCssBlock.includes('max-width: calc(100% - 32px);') &&
    toastCssBlock.includes('overflow-wrap: anywhere;') &&
    !toastCssBlock.includes('width: max-content;')
);

check(
  'Toast CSS avoids transition: all and clears the KINDID header top bar',
  !toastCssBlock.includes('transition: all') &&
    toastCssBlock.includes('top: max(56px')
);

// 2. showToast timer debounce + playFeedAudio/playReviewAudio behavioral VM tests
const toastAndAudioCode =
  sliceBetween(jsSrc, 'var _kandidToastTimer = null;', "}, 2600);\n}") + '\n' +
  sliceBetween(jsSrc, 'async function playReviewAudio() {', 'window.playFeedAudio = playFeedAudio;');

function makeSandbox(opts) {
  opts = opts || {};
  let now = 0;
  let nextTimerId = 1;
  let timers = [];
  const audioInstances = [];
  const toastLog = [];
  const classSet = new Set(['toast-banner']);
  const toastEl = {
    textContent: '',
    classList: {
      add(c) { classSet.add(c); },
      remove(c) { classSet.delete(c); },
      contains(c) { return classSet.has(c); }
    }
  };

  class MockAudio {
    constructor(url) {
      this.src = url;
      this.paused = true;
      this.ended = false;
      this.onerror = null;
      this.onended = null;
      this.playCalls = 0;
      this.pauseCalls = 0;
      audioInstances.push(this);
    }
    play() {
      this.playCalls += 1;
      const mode = typeof opts.playBehavior === 'function'
        ? opts.playBehavior(this.src, this)
        : 'ok';
      if (mode === 'error_and_reject') {
        if (this.onerror) this.onerror(new Error('load failed'));
        const err = new Error('The operation is not supported.');
        err.name = 'NotSupportedError';
        return Promise.reject(err);
      }
      if (mode === 'reject_not_supported') {
        const err = new Error('The operation is not supported.');
        err.name = 'NotSupportedError';
        return Promise.reject(err);
      }
      if (mode === 'onerror_then_reject') {
        const self = this;
        queueMicrotask(() => {
          if (self.onerror) self.onerror(new Error('MEDIA_ERR_SRC_NOT_SUPPORTED'));
        });
        return new Promise((_, reject) => {
          setTimeout(() => {
            const err = new Error('The operation is not supported.');
            err.name = 'NotSupportedError';
            reject(err);
          }, 5);
        });
      }
      this.paused = false;
      return Promise.resolve();
    }
    pause() {
      this.pauseCalls += 1;
      this.paused = true;
    }
  }

  const ctx = {
    window: {},
    navigator: opts.userAgent !== undefined ? { userAgent: opts.userAgent } : undefined,
    document: {
      getElementById(id) { return id === 'toastBanner' ? toastEl : null; }
    },
    console: { log() {}, warn() {}, error() {} },
    state: opts.state || { capturedMomentData: null },
    activeAudioInstance: null,
    Audio: MockAudio,
    KandidCameraEngine: null,
    setTimeout(fn, ms) {
      const id = nextTimerId++;
      timers.push({ id, fn, at: now + ms });
      return id;
    },
    clearTimeout(id) {
      timers = timers.filter((t) => t.id !== id);
    }
  };
  ctx.window = ctx;
  vm.createContext(ctx);
  vm.runInContext(toastAndAudioCode, ctx);

  // Spy on showToast while running real implementation too
  const origShowToast = ctx.showToast;
  ctx.showToast = function(msg) {
    toastLog.push(msg);
    return origShowToast(msg);
  };

  function advanceTimers(ms) {
    now += ms;
    while (true) {
      timers.sort((a, b) => a.at - b.at);
      if (!timers.length || timers[0].at > now) break;
      const t = timers.shift();
      t.fn();
    }
  }

  return { ctx, toastEl, classSet, toastLog, audioInstances, advanceTimers };
}

function flushMicrotasks() {
  return new Promise((resolve) => setTimeout(resolve, 25));
}

async function runTests() {
  // Test A: showToast debounces previous timeout
  {
    const env = makeSandbox();
    env.ctx.showToast('First');
    env.advanceTimers(2000);
    env.ctx.showToast('Second');
    env.advanceTimers(700); // 2700ms total (>2600ms since First, only 700ms since Second)
    check(
      'showToast clears earlier timeout so a second toast stays visible for its full 2.6s window',
      env.classSet.has('show') && env.toastEl.textContent === 'Second'
    );
    env.advanceTimers(2000); // now 2700ms since Second
    check(
      'showToast hides after 2.6s from the latest toast',
      !env.classSet.has('show')
    );
  }

  // Test B: Safari proactively requests Cloudinary .mp3 for .webm clips and keeps pause toggle
  {
    const env = makeSandbox({
      userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.0 Safari/605.1.15'
    });
    const webmUrl = 'https://res.cloudinary.com/demo/video/upload/v1700000000/kandid/audio/clip.webm';
    env.ctx.playFeedAudio(webmUrl);
    await flushMicrotasks();
    check(
      'Safari plays Cloudinary .mp3 delivery URL on initial tap for .webm recordings',
      env.audioInstances.length === 1 &&
        env.audioInstances[0].src === 'https://res.cloudinary.com/demo/video/upload/v1700000000/kandid/audio/clip.mp3' &&
        env.toastLog.includes('Playing 3.0s Ambient Sound 🔊')
    );
    env.ctx.playFeedAudio(webmUrl);
    check(
      'Second tap still toggles pause against original moment audio URL on Safari',
      env.audioInstances[0].pauseCalls === 1 &&
        env.toastLog[env.toastLog.length - 1] === 'Paused ambient sound'
    );
  }

  // Test C: Non-Safari .webm failure falls back cleanly to Cloudinary .mp3 without showing error toast
  {
    const env = makeSandbox({
      userAgent: 'Mozilla/5.0 Chrome/130.0.0.0',
      playBehavior(src) {
        return src.endsWith('.webm') ? 'error_and_reject' : 'ok';
      }
    });
    const webmUrl = 'https://res.cloudinary.com/demo/video/upload/v1700000000/kandid/audio/clip.webm';
    env.ctx.playFeedAudio(webmUrl);
    await flushMicrotasks();
    check(
      'WebM playback failure falls back once to Cloudinary .mp3 and shows only Playing toast',
      env.audioInstances.length === 1 &&
        env.audioInstances[0].src === 'https://res.cloudinary.com/demo/video/upload/v1700000000/kandid/audio/clip.mp3' &&
        env.audioInstances[0].playCalls === 2 &&
        env.toastLog.length === 1 &&
        env.toastLog[0] === 'Playing 3.0s Ambient Sound 🔊'
    );
  }

  // Test D: Unrecoverable missing /uploads/ file shows single clean toast, clears activeAudioInstance, never shows Playing toast
  {
    const env = makeSandbox({
      userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Version/26.0 Safari/605.1.15',
      playBehavior() { return 'error_and_reject'; }
    });
    env.ctx.playFeedAudio('/uploads/ambient_gone.m4a');
    await flushMicrotasks();
    check(
      'Broken /uploads/ audio reports a single error toast (never premature Playing toast or duplicate error)',
      env.toastLog.length === 1 &&
        env.toastLog[0] === 'Ambient audio unavailable for this moment' &&
        env.ctx.activeAudioInstance === null
    );
  }

  // Test E: Signed Cloudinary URLs (s--...--/) are never mutated
  {
    const env = makeSandbox({
      userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Version/26.0 Safari/605.1.15'
    });
    const signed = 'https://res.cloudinary.com/demo/video/upload/s--AbCdEf12--/v1/clip.webm';
    env.ctx.playFeedAudio(signed);
    await flushMicrotasks();
    check(
      'Signed Cloudinary audio URLs are left unmodified',
      env.audioInstances.length === 1 && env.audioInstances[0].src === signed
    );
  }

  // Test F: Switching away from an errored audio track ignores stale onerror from aborted track
  {
    let rejectPending;
    const env = makeSandbox({
      playBehavior(src) {
        if (src.includes('first')) return 'onerror_then_reject';
        return 'ok';
      }
    });
    env.ctx.playFeedAudio('https://res.cloudinary.com/demo/video/upload/v1/first.mp3');
    env.ctx.playFeedAudio('https://res.cloudinary.com/demo/video/upload/v1/second.mp3');
    await flushMicrotasks();
    check(
      'Switching tracks aborts old audio instance cleanly without stale error toasts',
      env.audioInstances[0].pauseCalls >= 1 &&
        env.audioInstances[0]._kandidAborted === true &&
        !env.toastLog.includes('Ambient audio unavailable for this moment') &&
        env.toastLog.includes('Playing 3.0s Ambient Sound 🔊')
    );
  }

  console.log(`\nChecks: ${passed + failed} | Passed: ${passed} | Failed: ${failed}`);
  if (failed > 0) process.exit(1);
}

runTests().catch((e) => {
  console.error(e);
  process.exit(1);
});
