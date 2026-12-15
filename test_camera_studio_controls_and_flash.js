#!/usr/bin/env node
/**
 * Regression suite for Camera Studio UI controls, compiled Tailwind utilities,
 * and Flash / Torch / Screen-Flash lifecycle across rear, front, flip, and close.
 *
 * Run: node test_camera_studio_controls_and_flash.js
 */
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = __dirname;
const HTML = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');
const CSS = fs.readFileSync(path.join(ROOT, 'tailwind.compiled.css'), 'utf8');
const APP_CORE = fs.readFileSync(path.join(ROOT, 'app_core.js'), 'utf8');

let passed = 0;
let failed = 0;

function check(name, cond, detail) {
  if (cond) {
    passed++;
    console.log('  PASS: ' + name);
  } else {
    failed++;
    console.error('  FAIL: ' + name + (detail !== undefined ? ' -> ' + detail : ''));
  }
}

console.log('\n=== 1. HTML & Compiled Tailwind Static Contract ===');
check(
  'Close button renders crisp X cross pill (#cameraStudioCloseBtn)',
  HTML.includes('id="cameraStudioCloseBtn"') &&
    HTML.includes('onclick="closeCameraStudio()"') &&
    HTML.includes('<path d="M18 6L6 18"></path>') &&
    HTML.includes('<path d="M6 6l12 12"></path>')
);
check(
  'Broken close chevron points="6 9 12 15 18 9" removed from Camera Studio',
  !HTML.includes('<polyline points="6 9 12 15 18 9"></polyline>')
);
check(
  'Flash, Flash-slash, and Flip SVGs declare explicit fill="none" stroke="currentColor"',
  (() => {
    const start = HTML.indexOf('id="cameraStudioModal"');
    const end = HTML.indexOf('id="studioShutterTrigger"');
    const slice = HTML.slice(start, end);
    const svgMatches = slice.match(/<svg\b[^>]*>/g) || [];
    return (
      svgMatches.length === 3 &&
      svgMatches.every((tag) => tag.includes('fill="none"') && tag.includes('stroke="currentColor"')) &&
      slice.includes('id="cameraFlashSlashLine"') &&
      slice.includes('stroke="currentColor"')
    );
  })()
);
[
  'max-w-\\[430px\\]',
  'border-\\[4px\\]',
  'p-\\[4\\.5px\\]',
  'bg-black\\/50',
  'bg-black\\/65',
  'border-amber-400\\/50',
  'bg-amber-500\\/20',
  'stroke-current',
  'fill-none',
  'stroke-2',
  'min-h-0',
  'sm\\:rounded-\\[34px\\]'
].forEach((selectorToken) => {
  check(`tailwind.compiled.css contains ${selectorToken}`, CSS.includes(selectorToken));
});

/* ---------------- Runtime VM Harness ---------------- */
function makeElement(tag, id) {
  const attrs = {};
  const classes = new Set();
  if (id === 'cameraPreviewFlashBtn') {
    classes.add('text-white');
    classes.add('border-white/15');
  }
  const el = {
    tagName: tag.toUpperCase(),
    id,
    title: '',
    textContent: id === 'cameraZoomIndicator' ? '1.0x' : '',
    src: '',
    videoWidth: 1280,
    videoHeight: 720,
    readyState: 4,
    muted: false,
    defaultMuted: false,
    playsInline: false,
    style: { display: '', opacity: id === 'cameraFlashOverlay' ? '0' : '', transform: '', background: '' },
    children: [],
    parentElement: null,
    listeners: {},
    classList: {
      add(...args) { args.forEach((c) => classes.add(c)); },
      remove(...args) { args.forEach((c) => classes.delete(c)); },
      contains(c) { return classes.has(c); }
    },
    setAttribute(k, v) { attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    appendChild(child) { this.children.push(child); child.parentElement = this; return child; },
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    removeEventListener(ev, fn) { this.listeners[ev] = (this.listeners[ev] || []).filter((f) => f !== fn); },
    dispatchEvent(ev) { (this.listeners[ev.type] || []).forEach((f) => f(ev)); },
    play() { return Promise.resolve(); },
    pause() {}
  };
  let srcObject = null;
  Object.defineProperty(el, 'srcObject', {
    get() { return srcObject; },
    set(v) { srcObject = v; }
  });
  return el;
}

function createHarness(options) {
  const opts = options || {};
  const elements = {};
  [
    'cameraStudioModal',
    'cameraMainVideo',
    'cameraMainPreviewImg',
    'cameraDualCaptureHUD',
    'cameraDualCountdown',
    'cameraDualStatusTitle',
    'cameraDualStatusSub',
    'cameraShutterControls',
    'cameraShutterInstruction',
    'cameraFlashOverlay',
    'cameraPreviewFlashBtn',
    'cameraFlashSlashLine',
    'cameraZoomIndicator',
    'studioShutterTrigger'
  ].forEach((id) => { elements[id] = makeElement('div', id); });

  const toasts = [];
  const constraintLog = [];
  const flashTimeline = [];
  const flashEl = elements.cameraFlashOverlay;
  let trackedOpacity = flashEl.style.opacity;
  Object.defineProperty(flashEl.style, 'opacity', {
    get() { return trackedOpacity; },
    set(val) {
      trackedOpacity = String(val);
      flashTimeline.push(String(val));
    }
  });

  function makeTrack(facing) {
    const isRear = facing === 'environment';
    const supportsTorch = isRear ? Boolean(opts.rearTorchSupported) : false;
    return {
      kind: 'video',
      stopped: false,
      readyState: 'live',
      getCapabilities() {
        return { torch: supportsTorch };
      },
      getSettings() {
        return { width: 1280, height: 720, facingMode: facing };
      },
      async applyConstraints(c) {
        constraintLog.push({ facing, constraints: c });
        if (opts.throwTorchError) throw new Error('torch constraint failed');
      },
      addEventListener() {},
      removeEventListener() {},
      stop() { this.stopped = true; this.readyState = 'ended'; }
    };
  }

  const startIdx = APP_CORE.indexOf('const KandidCameraEngine = {');
  const endMarker = 'window.cycleCameraZoom = cycleCameraZoom;';
  const endIdx = APP_CORE.indexOf(endMarker) + endMarker.length;
  const slice = APP_CORE.slice(startIdx, endIdx).replace(/^const KandidCameraEngine/, 'var KandidCameraEngine');

  const sandbox = {
    console,
    setTimeout,
    clearTimeout,
    Promise,
    Date,
    Math,
    Object,
    Boolean,
    String,
    performance: { now: () => 0 },
    window: {},
    document: {
      visibilityState: 'visible',
      getElementById: (id) => elements[id] || null,
      createElement: (tag) => makeElement(tag, ''),
      addEventListener() {}
    },
    state: {
      cameraFacingMode: 'environment',
      mainMediaStream: null,
      cameraContext: { mode: 'NORMAL', source: 'feed' }
    },
    navigator: {
      vibrate() {},
      mediaDevices: {
        async enumerateDevices() { return []; },
        async getUserMedia(constraints) {
          const v = constraints && constraints.video;
          const mode = (v && v.facingMode && (v.facingMode.exact || v.facingMode.ideal || v.facingMode)) || 'environment';
          const track = makeTrack(mode === 'user' ? 'user' : 'environment');
          return {
            getTracks: () => [track],
            getVideoTracks: () => [track]
          };
        }
      }
    },
    showToast(msg) { toasts.push(msg); },
    playTactileFeedback() {},
    captureCurrentGeoLocation() {},
    record3SecAmbientAudio: async () => '',
    kandidDrawVideoFrame(video) { return { width: video.videoWidth || 1080, height: video.videoHeight || 1440 }; },
    kandidSerializeCanvasJpeg: async (_canvas, _q) => 'data:image/jpeg;base64,FAKE_FRAME',
    openMomentReview() {}
  };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(slice, sandbox);
  return { sandbox, elements, toasts, constraintLog, flashTimeline };
}

(async function run() {
  console.log('\n=== 2. Flash UI + Hardware Torch Mode (Android Rear Camera) ===');
  {
    const h = createHarness({ rearTorchSupported: true });
    await h.sandbox.openCameraStudio();

    check('Open starts with Flash Off', h.sandbox.state.cameraFlashEnabled === false);
    check(
      'OFF slash is visible on open',
      h.elements.cameraFlashSlashLine.style.display === 'block' &&
        h.elements.cameraPreviewFlashBtn.getAttribute('aria-pressed') === 'false'
    );

    h.flashTimeline.length = 0;
    await h.sandbox.triggerFlashSimulation();
    check('Flash ON sets amber highlight and hides slash',
      h.elements.cameraPreviewFlashBtn.classList.contains('text-amber-400') &&
      h.elements.cameraFlashSlashLine.style.display === 'none' &&
      h.elements.cameraPreviewFlashBtn.getAttribute('aria-pressed') === 'true'
    );
    check(
      'Rear hardware torch ON constraint applied',
      h.constraintLog.some((e) => e.facing === 'environment' && e.constraints.advanced[0].torch === true)
    );
    check('Honest toast confirms rear hardware torch ON', h.toasts[h.toasts.length - 1] === 'Flash Torch ON ⚡');

    // Flip to Front Selfie while Flash is ON
    await h.sandbox.toggleCameraLens();
    check(
      'Leaving rear stops torch constraint cleanly before closing track',
      h.constraintLog.some((e) => e.facing === 'environment' && e.constraints.advanced[0].torch === false)
    );
    // Flip back to Rear while Flash is STILL ON -> auto re-applies rear torch
    const beforeReapplyCount = h.constraintLog.filter(
      (e) => e.facing === 'environment' && e.constraints.advanced[0].torch === true
    ).length;
    await h.sandbox.toggleCameraLens();
    const afterReapplyCount = h.constraintLog.filter(
      (e) => e.facing === 'environment' && e.constraints.advanced[0].torch === true
    ).length;
    check('Returning to rear lens re-applies hardware torch automatically', afterReapplyCount === beforeReapplyCount + 1);

    // Turning Flash OFF never triggers white screen flash overlay
    h.flashTimeline.length = 0;
    await h.sandbox.triggerFlashSimulation();
    check('Flash OFF disables torch constraint',
      h.constraintLog[h.constraintLog.length - 1].constraints.advanced[0].torch === false
    );
    check('Flash OFF restores slash and removes amber class',
      h.elements.cameraFlashSlashLine.style.display === 'block' &&
      !h.elements.cameraPreviewFlashBtn.classList.contains('text-amber-400') &&
      h.elements.cameraPreviewFlashBtn.getAttribute('aria-pressed') === 'false'
    );
    check('Flash OFF never flashes white overlay to 1', !h.flashTimeline.includes('1'));
    check('Flash OFF shows honest toast', h.toasts[h.toasts.length - 1] === 'Flash Off');

    await h.sandbox.closeCameraStudio();
  }

  console.log('\n=== 3. Screen Flash Fallback (iOS Safari / Non-Torch / Front Selfie) ===');
  {
    const h = createHarness({ rearTorchSupported: false });
    await h.sandbox.openCameraStudio();

    await h.sandbox.triggerFlashSimulation();
    check(
      'Non-torch browser shows honest Screen Flash ON fallback toast instead of claiming LED torch',
      h.toasts[h.toasts.length - 1] === 'Screen Flash ON ⚡ (Torch N/A)'
    );

    await h.sandbox.cycleCameraZoom();
    check('Zoom updates to 2.0x before flip', h.elements.cameraZoomIndicator.textContent === '2.0x');

    await h.sandbox.toggleCameraLens(); // switch to front selfie
    check('Lens switch resets stale zoom badge back to 1.0x', h.elements.cameraZoomIndicator.textContent === '1.0x');

    h.toasts.length = 0;
    await h.sandbox.triggerFlashSimulation(); // OFF
    await h.sandbox.triggerFlashSimulation(); // ON on front camera
    check('Front camera Flash ON shows Screen Selfie Flash toast', h.toasts[h.toasts.length - 1] === 'Screen Selfie Flash ON ⚡');

    // Capture with Screen Flash ON should illuminate white overlay (opacity '1') then settle to '0'
    h.flashTimeline.length = 0;
    await h.sandbox.KandidCameraEngine.capture();
    check(
      'Dual capture with Flash ON illuminates Screen Flash overlay (1) and resets cleanly to 0',
      h.flashTimeline.includes('1') && h.elements.cameraFlashOverlay.style.opacity === '0'
    );
    check(
      'Post-capture close resets Flash UI back to OFF and 1.0x zoom',
      h.sandbox.state.cameraFlashEnabled === false &&
        h.elements.cameraFlashSlashLine.style.display === 'block' &&
        !h.elements.cameraPreviewFlashBtn.classList.contains('text-amber-400') &&
        h.elements.cameraZoomIndicator.textContent === '1.0x'
    );
  }

  console.log('\n=== 4. Close Button Cleanup While Flash Is Active ===');
  {
    const h = createHarness({ rearTorchSupported: true });
    await h.sandbox.openCameraStudio();
    await h.sandbox.triggerFlashSimulation(); // Flash active + torch on
    await h.sandbox.cycleCameraZoom();        // Zoom 2.0x
    h.sandbox.closeCameraStudio();

    check('closeCameraStudio resets flash state & slash UI',
      h.sandbox.state.cameraFlashEnabled === false &&
      h.elements.cameraFlashSlashLine.style.display === 'block' &&
      !h.elements.cameraPreviewFlashBtn.classList.contains('text-amber-400')
    );
    check('closeCameraStudio resets zoom indicator to 1.0x', h.elements.cameraZoomIndicator.textContent === '1.0x');
    check(
      'closeCameraStudio disables rear hardware torch before stopping tracks',
      h.constraintLog[h.constraintLog.length - 1].constraints.advanced[0].torch === false
    );
  }

  console.log(`\nSUMMARY: ${passed} passed, ${failed} failed`);
  process.exit(failed > 0 ? 1 : 0);
})();
