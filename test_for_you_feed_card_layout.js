// test_for_you_feed_card_layout.js
// Regression tests verifying that For You feed cards omit the community label
// and its reserved row/space, move the post timestamp onto the author row beside
// @username, and preserve ambient audio playback, reactions, Share, and
// untouched layouts for Nearby / Live Pulse / Collective Memory / Community / Global.

'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const srcPath = path.join(__dirname, 'app_core.js');
const src = fs.readFileSync(srcPath, 'utf8');

function extractBetween(startMarker, endMarker) {
  const start = src.indexOf(startMarker);
  assert.notStrictEqual(start, -1, 'Missing start marker: ' + startMarker);
  const end = src.indexOf(endMarker, start);
  assert.notStrictEqual(end, -1, 'Missing end marker: ' + endMarker);
  return src.slice(start, end);
}

// Lightweight DOM + HTML tree helper for testing renderFeedCards output accurately.
function createMockEnvironment() {
  const allElements = [];

  function parseClasses(attrStr) {
    const m = /\bclass="([^"]*)"/.exec(attrStr || '');
    return m ? m[1].split(/\s+/).filter(Boolean) : [];
  }

  function parseAttrs(attrStr) {
    const attrs = {};
    const re = /([a-zA-Z0-9_:-]+)="([^"]*)"/g;
    let m;
    while ((m = re.exec(attrStr || '')) !== null) {
      attrs[m[1]] = m[2];
    }
    return attrs;
  }

  // Parses HTML fragment into a nested node tree supporting class/attribute queries.
  function parseHtmlTree(html) {
    const root = { tag: '#root', classes: [], attrs: {}, children: [], text: '' };
    const stack = [root];
    const tokenRe = /<\/([a-zA-Z0-9]+)\s*>|<([a-zA-Z0-9]+)(\s[^>]*)?\/?>|([^<]+)/g;
    const voidTags = new Set(['img', 'br', 'hr', 'input', 'source', 'meta', 'link', 'circle', 'path']);
    let match;
    while ((match = tokenRe.exec(html)) !== null) {
      if (match[1]) {
        const closeTag = match[1].toLowerCase();
        for (let i = stack.length - 1; i > 0; i--) {
          if (stack[i].tag === closeTag) {
            stack.length = i;
            break;
          }
        }
      } else if (match[2]) {
        const tag = match[2].toLowerCase();
        const attrStr = match[3] || '';
        const selfClosing = match[0].endsWith('/>') || voidTags.has(tag);
        const node = {
          tag,
          classes: parseClasses(attrStr),
          attrs: parseAttrs(attrStr),
          children: [],
          text: ''
        };
        stack[stack.length - 1].children.push(node);
        if (!selfClosing) {
          stack.push(node);
        }
      } else if (match[4]) {
        const chunk = match[4];
        stack[stack.length - 1].text += chunk;
      }
    }
    return root;
  }

  function findAllNodes(node, predicate, out) {
    out = out || [];
    if (!node) return out;
    if (predicate(node)) out.push(node);
    for (const child of node.children || []) {
      findAllNodes(child, predicate, out);
    }
    return out;
  }

  function collectText(node) {
    if (!node) return '';
    let s = node.text || '';
    for (const child of node.children || []) {
      s += collectText(child);
    }
    return s;
  }

  function makeElement(tagName, id) {
    const el = {
      tagName: String(tagName || 'DIV').toUpperCase(),
      id: id || '',
      className: '',
      children: [],
      dataset: {},
      style: {},
      attributes: {},
      _innerHTML: '',
      _textContent: '',
      get innerHTML() {
        return this._innerHTML;
      },
      set innerHTML(val) {
        this._innerHTML = String(val || '');
        if (!val) this.children = [];
      },
      get textContent() {
        return this._textContent;
      },
      set textContent(val) {
        this._textContent = String(val || '');
      },
      setAttribute(k, v) {
        this.attributes[k] = String(v);
        if (k === 'id') this.id = String(v);
        if (k === 'data-created-at') this.dataset.createdAt = String(v);
      },
      getAttribute(k) {
        if (k === 'data-created-at') return this.dataset.createdAt || this.attributes[k] || null;
        return this.attributes[k] || null;
      },
      appendChild(child) {
        this.children.push(child);
        return child;
      },
      querySelector(sel) {
        const list = this.querySelectorAll(sel);
        return list.length ? list[0] : null;
      },
      querySelectorAll(sel) {
        if (sel === '.moment-live-timestamp[data-created-at]') {
          const matched = [];
          for (const card of allElements) {
            const tree = parseHtmlTree(card.innerHTML || '');
            const nodes = findAllNodes(tree, (n) =>
              n.classes.includes('moment-live-timestamp') && 'data-created-at' in n.attrs
            );
            for (const n of nodes) {
              matched.push({
                getAttribute: (k) => (k === 'data-created-at' ? n.attrs['data-created-at'] : n.attrs[k]),
                _node: n,
                _text: collectText(n),
                set textContent(v) {
                  this._text = String(v);
                  n.text = String(v);
                },
                get textContent() {
                  return this._text;
                }
              });
            }
          }
          return matched;
        }
        return [];
      }
    };
    allElements.push(el);
    return el;
  }

  const documentMock = {
    createElement(tag) {
      return makeElement(tag, '');
    },
    querySelectorAll(sel) {
      return makeElement('div').querySelectorAll(sel);
    }
  };

  const context = {
    console,
    Date,
    Math,
    Set,
    Array,
    String,
    Object,
    document: documentMock,
    state: { activeCircle: 'foryou', feedPagination: {} },
    attachCardInteractions: function() {},
    setInterval: function() { return 0; },
    window: {}
  };

  const extractedCode = [
    extractBetween('function escapeHtml(str) {', 'function showToast(msg) {'),
    extractBetween('function _feedEnsureState(', 'async function loadFeedMoments('),
    extractBetween('function formatTimeAgoClean(', 'function renderFeedCards('),
    extractBetween('function renderFeedCards(moments, container, options) {', 'function attachCardInteractions(')
  ].join('\n');

  vm.createContext(context);
  vm.runInContext(extractedCode, context);

  return {
    context,
    makeContainer: (id) => makeElement('div', id),
    parseHtmlTree,
    findAllNodes,
    collectText
  };
}

let pass = 0;
let fail = 0;

function check(desc, cond) {
  if (cond) {
    pass++;
    console.log('  PASS: ' + desc);
  } else {
    fail++;
    console.error('  FAIL: ' + desc);
  }
}

console.log('=== FOR YOU FEED CARD LAYOUT REGRESSION TESTS ===\n');

// ---------------------------------------------------------------------------
// 1. For You feed card strips community label, preserves space-less caption,
//    places timestamp on the right of the author area, and preserves audio/Share/reactions
// ---------------------------------------------------------------------------
{
  const env = createMockEnvironment();
  const feedContainer = env.makeContainer('feedStreamContainer');
  const twoHoursAgo = new Date(Date.now() - 2 * 3600 * 1000).toISOString();

  env.context.renderFeedCards([
    {
      id: 'm-101',
      user_id: 'u-42',
      author_handle: 'maya.lens',
      community_name: 'CENTRAL CAMPUS',
      primary_community_name: 'CENTRAL CAMPUS',
      primary_community_id: 'comm-central',
      main_img: 'https://res.cloudinary.com/demo/image/upload/v1/sample.jpg',
      pip_img: 'https://res.cloudinary.com/demo/image/upload/v1/selfie.jpg',
      caption: 'Sunset over the quad',
      created_at: twoHoursAgo,
      audio_url: 'https://cdn.example.com/ambient-101.webm',
      realmojis: { '🔥': 3, '✨': 1 }
    }
  ], feedContainer, { append: false, circle: 'foryou' });

  check('For You container renders 1 card', feedContainer.children.length === 1);
  const card = feedContainer.children[0];
  const html = card.innerHTML;
  const tree = env.parseHtmlTree(html);

  check('For You card omits CENTRAL CAMPUS label text', !html.includes('CENTRAL CAMPUS'));
  check('For You card omits openCampusPage button/link', !html.includes('openCampusPage') && !html.includes('Open Community Page'));

  const detailsBox = env.findAllNodes(tree, (n) =>
    n.tag === 'div' && n.classes.includes('space-y-2') && n.classes.includes('px-0.5')
  )[0];
  check('For You card has space-y-2 px-0.5 details container', Boolean(detailsBox));
  check('First child inside space-y-2 details box is caption <p> (no reserved community row)',
    Boolean(detailsBox && detailsBox.children[0] && detailsBox.children[0].tag === 'p' &&
      env.collectText(detailsBox.children[0]).includes('Sunset over the quad'))
  );

  check('For You card preserves 3.0s Ambient Sound player bar and playFeedAudio handler',
    html.includes('3.0s · Ambient Sound') &&
    html.includes("playFeedAudio('https://cdn.example.com/ambient-101.webm')")
  );

  const timestamps = env.findAllNodes(tree, (n) => n.classes.includes('moment-live-timestamp'));
  check('For You card contains exactly 1 .moment-live-timestamp element', timestamps.length === 1);
  check('For You card timestamp renders formatted time ago (2 HR AGO)',
    timestamps.length === 1 && env.collectText(timestamps[0]) === '2 HR AGO'
  );

  const footerRow = env.findAllNodes(tree, (n) =>
    n.tag === 'div' && n.classes.includes('border-t') && n.classes.includes('border-zinc-900')
  )[0];
  check('For You card footer row exists', Boolean(footerRow && footerRow.children.length === 2));

  const authorArea = footerRow && footerRow.children[0];
  check('Footer left author area uses flex-1 flex items-center justify-between on same horizontal line',
    Boolean(authorArea &&
      authorArea.classes.includes('flex-1') &&
      authorArea.classes.includes('flex') &&
      authorArea.classes.includes('items-center') &&
      authorArea.classes.includes('justify-between') &&
      authorArea.children.length === 2)
  );
  check('Author area first child is avatar + @maya.lens profile link',
    Boolean(authorArea &&
      String(authorArea.children[0].attrs.onclick || '').includes("openUserProfile('u-42')") &&
      env.collectText(authorArea.children[0]).includes('@maya.lens'))
  );
  check('Author area second child is .moment-live-timestamp immediately to the right of username',
    Boolean(authorArea &&
      authorArea.children[1].classes.includes('moment-live-timestamp') &&
      env.collectText(authorArea.children[1]) === '2 HR AGO')
  );

  const actionsArea = footerRow && footerRow.children[1];
  const actionsText = env.collectText(actionsArea);
  const reactBtns = env.findAllNodes(actionsArea, (n) => n.classes.includes('mood-react-btn'));
  check('Footer right actions preserve Share button and mood-react-btn trigger',
    Boolean(actionsArea &&
      actionsText.includes('Share') &&
      html.includes("openStoryShareModal('m-101')") &&
      reactBtns.length === 1)
  );
  check('For You card preserves reaction badge group and realmoji pills',
    env.findAllNodes(tree, (n) => n.classes.includes('reaction-badge-group')).length === 1 &&
    env.findAllNodes(tree, (n) => n.classes.includes('realmoji-btn')).length === 2
  );

  const liveMatches = env.context.document.querySelectorAll('.moment-live-timestamp[data-created-at]');
  check('updateAllMomentTimestamps selector resolves footer timestamp element',
    liveMatches.length === 1 && liveMatches[0].textContent === '2 HR AGO'
  );
}

// ---------------------------------------------------------------------------
// 2. For You card with missing community/handle fallback & no audio & append=true
// ---------------------------------------------------------------------------
{
  const env = createMockEnvironment();
  const feedContainer = env.makeContainer('feedStreamContainer');
  env.context.renderFeedCards([
    {
      id: 'm-202',
      created_at: new Date(Date.now() - 45 * 1000).toISOString()
    }
  ], feedContainer, { append: true, circle: 'foryou' });

  const card = feedContainer.children[0];
  const html = card.innerHTML;
  const tree = env.parseHtmlTree(html);
  const detailsBox = env.findAllNodes(tree, (n) =>
    n.tag === 'div' && n.classes.includes('space-y-2') && n.classes.includes('px-0.5')
  )[0];
  const footerRow = env.findAllNodes(tree, (n) =>
    n.tag === 'div' && n.classes.includes('border-t') && n.classes.includes('border-zinc-900')
  )[0];

  check('Fallback For You card hides default CENTRAL CAMPUS and places timestamp on author row',
    !html.includes('CENTRAL CAMPUS') &&
    Boolean(detailsBox && detailsBox.children[0] && detailsBox.children[0].tag === 'p') &&
    Boolean(footerRow && footerRow.children[0].children[1].classes.includes('moment-live-timestamp'))
  );
}

// ---------------------------------------------------------------------------
// 3. Non-ForYou callers of renderFeedCards keep community label & original layout
// ---------------------------------------------------------------------------
{
  const nonForYouCases = [
    { containerId: 'nearbyMomentsContainer', options: undefined, label: 'Nearby', expectClickableCommunity: false },
    { containerId: 'livePulseMomentsContainer', options: undefined, label: 'Live Pulse', expectClickableCommunity: true },
    { containerId: 'collectiveMemoryMomentsContainer', options: undefined, label: 'Collective Memory', expectClickableCommunity: true },
    { containerId: 'feedStreamContainer', options: { circle: 'campus' }, label: 'Campus circle', expectClickableCommunity: true }
  ];

  for (const tc of nonForYouCases) {
    const env = createMockEnvironment();
    env.context.state.activeCircle = 'foryou';
    const container = env.makeContainer(tc.containerId);
    env.context.renderFeedCards([
      {
        id: 'm-303',
        user_id: 'u-9',
        author_handle: 'campus.user',
        campus: 'North Quad',
        location_city: 'North Quad',
        community_name: tc.expectClickableCommunity ? 'NORTH QUAD' : '',
        caption: 'Library late night',
        created_at: new Date(Date.now() - 5 * 60 * 1000).toISOString()
      }
    ], container, tc.options);

    const html = container.children[0].innerHTML;
    const tree = env.parseHtmlTree(html);
    const detailsBox = env.findAllNodes(tree, (n) =>
      n.tag === 'div' && n.classes.includes('space-y-2') && n.classes.includes('px-0.5')
    )[0];
    const footerRow = env.findAllNodes(tree, (n) =>
      n.tag === 'div' && n.classes.includes('border-t') && n.classes.includes('border-zinc-900')
    )[0];

    const hasCommunityBtn = tc.expectClickableCommunity
      ? html.includes('NORTH QUAD') && html.includes('openCampusPage')
      : html.includes('NORTH QUAD') && !html.includes('openCampusPage');
    check(tc.label + ' preserves NORTH QUAD label and top meta row',
      hasCommunityBtn &&
      Boolean(detailsBox && detailsBox.children[0] && detailsBox.children[0].tag === 'div') &&
      env.findAllNodes(detailsBox.children[0], (n) => n.classes.includes('moment-live-timestamp')).length === 1 &&
      Boolean(footerRow && env.findAllNodes(footerRow, (n) => n.classes.includes('moment-live-timestamp')).length === 0)
    );
  }
}

// ---------------------------------------------------------------------------
// 4. Community/Global renderers & 3s real ambient audio functions preserved
// ---------------------------------------------------------------------------
{
  const communityBody = extractBetween(
    'function renderCommunityCards(moments, container, mode)',
    'window.renderCommunityCards = renderCommunityCards;'
  );
  const globalBody = extractBetween(
    'function renderGlobalCards(moments, container)',
    'window.renderGlobalCards = renderGlobalCards;'
  );

  check('renderCommunityCards preserves community bottom location chip & WAS THERE footer',
    communityBody.includes('WAS THERE') && communityBody.includes('moment-live-timestamp')
  );
  check('renderGlobalCards preserves locBanner and timeAgo meta strip',
    globalBody.includes('locBanner') && globalBody.includes('timeAgo')
  );
  check('3-second ambient audio capture & playback functions remain intact',
    src.includes('function record3SecAmbientAudio(') &&
    src.includes('startAmbientAudioCapture(') &&
    src.includes('awaitPendingAudio(') &&
    src.includes('function playReviewAudio(') &&
    src.includes('function playFeedAudio(')
  );
}

console.log('\n=========================================');
console.log('Checks: ' + (pass + fail) + ' | Passed: ' + pass + ' | Failed: ' + fail);

if (fail > 0) {
  process.exit(1);
} else {
  console.log('ALL FOR YOU FEED CARD LAYOUT TESTS PASSED');
  process.exit(0);
}
