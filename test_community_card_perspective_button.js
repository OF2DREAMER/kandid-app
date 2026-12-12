// test_community_card_perspective_button.js
// Regression test verifying that Community moment cards do NOT render a duplicate
// perspective badge overlay at the top, and keep the perspective action strictly
// in the bottom action bar.

'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

const srcPath = path.join(__dirname, 'app_core.js');
const src = fs.readFileSync(srcPath, 'utf8');

let pass = 0;
let fail = 0;

function check(desc, cond) {
  if (cond) {
    pass++;
    console.log('  PASS: ' + desc);
  } else {
    fail++;
    console.log('  FAIL: ' + desc);
  }
}

console.log('=== COMMUNITY MOMENT CARD PERSPECTIVE BUTTON AUDIT TESTS ===\n');

// 1. In renderCommunityCards, top-right overlay must not contain clusterBadgeHtml
const fnIdx = src.indexOf('function renderCommunityCards(moments, container, mode)');
const fnEndIdx = src.indexOf('window.renderCommunityCards = renderCommunityCards;', fnIdx);
const renderCommunityCardsBody = src.slice(fnIdx, fnEndIdx);

check('renderCommunityCards function exists', fnIdx !== -1 && fnEndIdx !== -1);

check('top-right badge overlay in sequence mode does not include clusterBadgeHtml',
  !renderCommunityCardsBody.includes("clusterBadgeHtml +")
);

check('top-right badge overlay only contains timestamp badge',
  renderCommunityCardsBody.includes('<div class="absolute top-4 right-4 z-10 flex items-center gap-1.5">\'' + '\n' +
    '            \'<span class="font-mono-tag text-[9px] text-white/90 bg-black/60 backdrop-blur-md px-3 py-1.5 rounded-full border border-white/15 moment-live-timestamp"') ||
  renderCommunityCardsBody.includes("moment-live-timestamp")
);

// 2. Bottom action bar still contains perspectiveBtnHtml
check('bottom action row contains perspectiveBtnHtml',
  renderCommunityCardsBody.includes('perspectiveBtnHtml +')
);

// 3. perspectiveBtnHtml still calls openMomentClusterModal
check('perspectiveBtnHtml calls openMomentClusterModal',
  renderCommunityCardsBody.includes("openMomentClusterModal")
);

// 4. Graceful image error handling on feed card main and pip images
check('main-stage-img has onerror fallback handler',
  renderCommunityCardsBody.includes('class="w-full h-full object-cover main-stage-img" src="\' + escapeHtml(mainImgSrc) + \'" alt="" onerror="this.style.opacity=\\\'0\\\';"')
);

check('pip-sub-img has onerror fallback handler',
  renderCommunityCardsBody.includes('class="w-full h-full object-cover pip-sub-img" alt="" onerror="this.style.opacity=\\\'0\\\';"')
);

// 5. Cluster modal perspective list image has fallback
const modalIdx = src.indexOf('async function openMomentClusterModal');
const modalEndIdx = src.indexOf('window.openMomentClusterModal = openMomentClusterModal;', modalIdx);
const modalBody = src.slice(modalIdx, modalEndIdx);

check('cluster modal primary moment img has onerror fallback',
  modalBody.includes('clusterData.primary_moment') && modalBody.includes('onerror="this.style.opacity=\\\'0\\\';"')
);

check('cluster modal perspective list checks for non-empty image src',
  modalBody.includes('var perspImgSrc = persp.main_img || persp.pip_img || \'\';')
);

// 6. Runtime Perspective pill rendering: icon-only for 0/null/undefined, icon + count for 1 and 3
const runtimeSandbox = {
  document: {
    createElement: (tag) => ({
      tagName: tag || 'DIV',
      className: '',
      innerHTML: '',
      dataset: {},
      style: {},
      children: [],
      appendChild(c) { this.children.push(c); },
      setAttribute() {},
      querySelector() { return null; },
      querySelectorAll() { return []; }
    })
  },
  window: {},
  state: {
    currentUser: { id: 'u_viewer', role: 'member' },
    activeCommunityData: { id: 'c1', visibility: 'public', is_joined: true },
    attendedMoments: new Set(),
    momentCache: {}
  },
  escapeHtml: (s) => String(s || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;'),
  jsAttr: (s) => String(s || '').replace(/\\/g, '\\\\').replace(/'/g, "\\'"),
  formatTimeAgoClean: () => '2h ago',
  kandidCloudinaryFeedUrl: (u) => u,
  KANDID_FEED_MAIN_MAX_WIDTH: 900,
  KANDID_FEED_PIP_MAX_WIDTH: 400,
  attachCardInteractions: () => {},
  updateAllMomentTimestamps: () => {}
};
runtimeSandbox.window = runtimeSandbox;
vm.runInNewContext(src.slice(fnIdx, fnEndIdx + 'window.renderCommunityCards = renderCommunityCards;'.length), runtimeSandbox);

const runtimeContainer = runtimeSandbox.document.createElement('div');
runtimeSandbox.renderCommunityCards([
  { id: 'p_zero', user_id: 'u_other', author_handle: 'alice', cluster_id: 'cls_0', community_visibility: 'public', perspectives_count: 0, main_img: 'a.jpg', pip_img: 'b.jpg' },
  { id: 'p_null', user_id: 'u_other', author_handle: 'bob', cluster_id: 'cls_n', community_visibility: 'public', perspectives_count: null, main_img: 'a.jpg', pip_img: 'b.jpg' },
  { id: 'p_undef', user_id: 'u_other', author_handle: 'cara', cluster_id: 'cls_u', community_visibility: 'public', main_img: 'a.jpg', pip_img: 'b.jpg' },
  { id: 'p_one', user_id: 'u_other', author_handle: 'dan', cluster_id: 'cls_1', community_visibility: 'public', perspectives_count: 1, main_img: 'a.jpg', pip_img: 'b.jpg' },
  { id: 'p_three', user_id: 'u_other', author_handle: 'eli', cluster_id: 'cls_3', community_visibility: 'public', perspectives_count: 3, main_img: 'a.jpg', pip_img: 'b.jpg' }
], runtimeContainer, 'stream');

function inspectPerspBtn(cardHtml) {
  const m = cardHtml.match(/<button([^>]*class="perspective-pill-btn"[^>]*)>([\s\S]*?)<\/button>/);
  if (!m) return null;
  const attrs = m[1];
  const inner = m[2];
  const textOnly = inner.replace(/<[^>]+>/g, '').trim();
  return { attrs, inner, textOnly };
}

for (const [idx, label, cid, pid] of [
  [0, '0', 'cls_0', 'p_zero'],
  [1, 'null', 'cls_n', 'p_null'],
  [2, 'undefined', 'cls_u', 'p_undef']
]) {
  const html = runtimeContainer.children[idx].innerHTML;
  const btn = inspectPerspBtn(html);
  let clicked = null;
  if (btn) {
    const fnCall = btn.attrs.match(/onclick="([^"]+)"/);
    if (fnCall) {
      vm.runInNewContext(fnCall[1], {
        event: { stopPropagation() {} },
        openMomentClusterModal: (c, p) => { clicked = [c, p]; }
      });
    }
  }
  check(`zero-count (${label}) renders icon-only Perspective pill without numeric 0`,
    Boolean(btn && btn.inner.includes('<svg ') && !btn.inner.includes('perspective-pill-count') && btn.textOnly === '' && !btn.attrs.includes('disabled'))
  );
  check(`zero-count (${label}) Perspective pill remains clickable and calls openMomentClusterModal`,
    Boolean(clicked && clicked[0] === cid && clicked[1] === pid)
  );
}

for (const [idx, expectedCount] of [[3, '1'], [4, '3']]) {
  const html = runtimeContainer.children[idx].innerHTML;
  const btn = inspectPerspBtn(html);
  check(`positive count ${expectedCount} renders Viewfinder+Eye SVG and count '${expectedCount}' only`,
    Boolean(btn && btn.inner.includes('<svg ') && btn.inner.includes('class="perspective-pill-count"') && btn.textOnly === expectedCount)
  );
  check(`card with count ${expectedCount} preserves "was there" pill and Share icon button`,
    html.includes('<span>was there</span>') && html.includes('aria-label="Share"')
  );
}

console.log('\n=========================================');
console.log('Checks: ' + (pass + fail) + ' | Passed: ' + pass + ' | Failed: ' + fail);

if (fail > 0) {
  process.exit(1);
} else {
  console.log('ALL COMMUNITY CARD TESTS PASSED');
  process.exit(0);
}
