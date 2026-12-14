// test_for_you_feed_card_layout.js
// Regression tests verifying that For You feed cards omit the community label
// and its reserved row/space, stack the post timestamp under @username beside the
// avatar, keep the subtle divider above the footer, and preserve ambient audio
// playback, reactions, Share, and untouched layouts for Nearby / Live Pulse /
// Collective Memory / Community / Global.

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
      realmojis: { '🔥': 3, '✨': 1 },
      reaction_users: [{ user_id: 'u-7', handle: 'maya.lens', name: 'Maya', avatar_url: 'https://cdn.example.com/a7.jpg', emoji: '🔥' }],
      reaction_emojis: ['🔥', '✨'],
      my_reaction: '🔥'
    }
  ], feedContainer, { append: false, circle: 'foryou' });

  check('For You container renders 1 card', feedContainer.children.length === 1);
  const card = feedContainer.children[0];
  const html = card.innerHTML;
  const tree = env.parseHtmlTree(html);

  check('For You card omits CENTRAL CAMPUS label text', !html.includes('CENTRAL CAMPUS'));
  check('For You card omits openCampusPage button/link', !html.includes('openCampusPage') && !html.includes('Open Community Page'));

  const detailsBox = env.findAllNodes(tree, (n) =>
    n.tag === 'div' && n.classes.includes('space-y-1.5') && n.classes.includes('px-0.5')
  )[0];
  check('For You card has compact space-y-1.5 px-0.5 details container', Boolean(detailsBox));
  check('First child inside compact details box is caption <p> (no reserved community row)',
    Boolean(detailsBox && detailsBox.children[0] && detailsBox.children[0].tag === 'p' &&
      env.collectText(detailsBox.children[0]).includes('Sunset over the quad'))
  );

  check('For You card preserves 3.0s Ambient Sound player bar and playFeedAudio handler',
    html.includes('3.0s · Ambient Sound') &&
    html.includes("playFeedAudio('https://cdn.example.com/ambient-101.webm')")
  );

  const timestamps = env.findAllNodes(tree, (n) => n.classes.includes('moment-live-timestamp'));
  check('For You card contains exactly 1 .moment-live-timestamp element', timestamps.length === 1);
  check('For You card timestamp renders the compact lowercase time ago (2h ago)',
    timestamps.length === 1 && env.collectText(timestamps[0]) === '2h ago'
  );

  const footerRow = env.findAllNodes(tree, (n) =>
    n.tag === 'div' &&
    n.classes.includes('justify-between') &&
    n.classes.includes('gap-2') &&
    n.classes.includes('border-white/10')
  )[0];
  check('For You card footer row sits below the subtle divider', Boolean(footerRow && footerRow.children.length === 2));
  check('Footer divider keeps breathing room under the Ambient Sound card',
    Boolean(footerRow &&
      footerRow.classes.includes('border-t') &&
      footerRow.classes.includes('mt-2.5') &&
      footerRow.classes.includes('pt-3') &&
      html.indexOf('3.0s · Ambient Sound') < html.indexOf('border-t border-white/10'))
  );

  const authorArea = footerRow && footerRow.children[0];
  check('Footer left author block stacks @handle above the timestamp beside the avatar',
    Boolean(authorArea &&
      authorArea.classes.includes('flex-1') &&
      authorArea.classes.includes('flex') &&
      authorArea.classes.includes('items-center') &&
      authorArea.classes.includes('gap-2') &&
      authorArea.children.length === 2 &&
      env.collectText(authorArea).includes('@maya.lens'))
  );
  check('Author block is the profile link and keeps the avatar',
    Boolean(authorArea &&
      String(authorArea.attrs.onclick || '').includes("openUserProfile('u-42')") &&
      authorArea.children[0].classes.includes('rounded-full') &&
      authorArea.children[0].classes.includes('overflow-hidden') &&
      env.collectText(authorArea.children[0]).trim().length > 0)
  );
  check('Author text column stacks the username above the compact timestamp',
    Boolean(authorArea &&
      authorArea.children[1].classes.includes('flex-col') &&
      authorArea.children[1].children.length === 2 &&
      authorArea.children[1].children[0].classes.includes('truncate') &&
      env.collectText(authorArea.children[1].children[0]) === '@maya.lens' &&
      authorArea.children[1].children[1].classes.includes('moment-live-timestamp') &&
      env.collectText(authorArea.children[1].children[1]) === '2h ago')
  );
  check('Footer no longer uses the inline separator dot',
    !html.includes('aria-hidden="true">·</span>'));

  const actionsArea = footerRow && footerRow.children[1];
  const actionsText = env.collectText(actionsArea);
  const reactBtns = env.findAllNodes(actionsArea, (n) => n.classes.includes('mood-react-btn'));
  const shareBtn = actionsArea && env.findAllNodes(actionsArea, (n) => String(n.attrs.onclick || '').includes('openStoryShareModal'))[0];
  const shareIcon = shareBtn && env.findAllNodes(shareBtn, (n) => n.tag === 'svg')[0];
  check('Footer right actions preserve the circular iOS share button and mood-react-btn trigger',
    Boolean(actionsArea &&
      shareBtn &&
      shareBtn.classes.includes('rounded-full') &&
      shareBtn.attrs.onclick.includes("openStoryShareModal('m-101')") &&
      shareIcon &&
      shareIcon.attrs.stroke === 'currentColor' &&
      env.findAllNodes(shareIcon, (n) => n.tag === 'path' && String(n.attrs.d || '').indexOf('M4 12v8') === 0).length === 1 &&
      env.findAllNodes(shareIcon, (n) => n.tag === 'line').length === 1 &&
      env.findAllNodes(shareIcon, (n) => n.tag === 'polyline').length === 1 &&
      !actionsText.includes('Share') &&
      reactBtns.length === 1)
  );
  check('For You card renders the count-free collective pill and no numeric reaction badges',
    env.findAllNodes(tree, (n) => n.classes.includes('collective-reaction-pill')).length === 1 &&
    env.findAllNodes(tree, (n) => n.classes.includes('collective-reaction-avatar')).length === 1 &&
    env.findAllNodes(tree, (n) => n.classes.includes('collective-reaction-emoji')).length === 2 &&
    env.findAllNodes(tree, (n) => n.classes.includes('reaction-badge-group')).length === 0 &&
    env.findAllNodes(tree, (n) => n.classes.includes('realmoji-btn')).length === 0
  );

  const liveMatches = env.context.document.querySelectorAll('.moment-live-timestamp[data-created-at]');
  check('updateAllMomentTimestamps selector resolves footer timestamp element',
    liveMatches.length === 1 && liveMatches[0].textContent === '2h ago'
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
    n.tag === 'div' && n.classes.includes('space-y-1.5') && n.classes.includes('px-0.5')
  )[0];
  const footerRow = env.findAllNodes(tree, (n) =>
    n.tag === 'div' &&
    n.classes.includes('justify-between') &&
    n.classes.includes('gap-2') &&
    n.classes.includes('border-white/10')
  )[0];

  check('Fallback For You card hides default CENTRAL CAMPUS, omits fake caption, and stacks the timestamp under the handle',
    !html.includes('CENTRAL CAMPUS') &&
    !html.includes('Raw unfiltered moment.') &&
    Boolean(detailsBox && (!detailsBox.children[0] || detailsBox.children[0].tag !== 'p')) &&
    Boolean(footerRow && footerRow.children[0].children[1].children[1].classes.includes('moment-live-timestamp'))
  );
}

// ---------------------------------------------------------------------------
// 3. Option-less / community callers keep community label & original layout
// ---------------------------------------------------------------------------
{
  const nonForYouCases = [
    { containerId: 'nearbyMomentsContainer', options: undefined, label: 'Option-less render in the Nearby container', expectClickableCommunity: false },
    { containerId: 'nearbyMomentsContainer', options: { circle: 'foryou' }, label: 'Nearby container with a For You circle', expectClickableCommunity: false },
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
// 3b. Nearby (explicit circle:'nearby') uses the same compact target layout
// ---------------------------------------------------------------------------
{
  const env = createMockEnvironment();
  env.context.state.activeCircle = 'nearby';
  // Production Nearby renders into an unnamed momentsBox inside
  // nearbyMomentsContainer, so the container id cannot be what gates compact.
  const nearbyBox = env.makeContainer('');
  const twoHoursAgo = new Date(Date.now() - 2 * 3600 * 1000).toISOString();

  env.context.renderFeedCards([
    {
      id: 'n-401',
      user_id: 'u-11',
      author_handle: 'nearby.creator',
      campus: 'North Quad',
      location_city: 'North Quad',
      caption: 'Coffee on the corner',
      created_at: twoHoursAgo,
      audio_url: 'https://cdn.example.com/ambient-401.webm',
      realmojis: { '❤️': 2 },
      reaction_users: [
        { user_id: 'u-2', handle: 'aria', name: 'Aria', avatar_url: 'https://cdn.example.com/a2.jpg', emoji: '❤️' },
        { user_id: 'u-3', handle: 'sam', name: 'Sam', avatar_url: 'https://cdn.example.com/a3.jpg', emoji: '🔥' }
      ],
      reaction_emojis: ['❤️', '🔥'],
      my_reaction: '❤️'
    }
  ], nearbyBox, { append: false, circle: 'nearby' });

  const card = nearbyBox.children[0];
  const html = card.innerHTML;
  const tree = env.parseHtmlTree(html);

  check('Nearby card uses the compact padding and card gap',
    card.className.indexOf('p-2.5') >= 0 && card.className.indexOf('gap-2') >= 0);
  check('Nearby card renders no location label and no community/spaces section',
    !html.includes('NORTH QUAD') && !html.includes('Quad') && !html.includes('⌖') &&
    !html.includes('openCampusPage') && !html.includes('location-chip') &&
    !html.includes('WAS THERE') && !html.includes('Perspective') &&
    !html.includes('border-t border-zinc-900'));

  const detailsBox = env.findAllNodes(tree, (n) =>
    n.tag === 'div' && n.classes.includes('space-y-1.5') && n.classes.includes('px-0.5')
  )[0];
  check('Nearby details box starts directly with the caption, like For You',
    Boolean(detailsBox && detailsBox.children[0] && detailsBox.children[0].tag === 'p' &&
      env.collectText(detailsBox.children[0]).includes('Coffee on the corner')));

  const allTimestamps = env.findAllNodes(tree, (n) => n.classes.includes('moment-live-timestamp'));
  check('Nearby card renders exactly one timestamp, the compact footer one',
    allTimestamps.length === 1 &&
      allTimestamps[0].classes.includes('moment-live-timestamp') &&
      env.collectText(allTimestamps[0]) === '2h ago');

  const footerRow = env.findAllNodes(tree, (n) =>
    n.tag === 'div' && n.classes.includes('justify-between') && n.classes.includes('gap-2') && n.classes.includes('border-white/10')
  )[0];
  check('Nearby footer holds the author group and the action group below the divider',
    Boolean(footerRow && footerRow.children.length === 2 && footerRow.classes.includes('border-t')));

  const authorArea = footerRow && footerRow.children[0];
  check('Nearby footer author group can shrink (min-w-0 flex-1) with a truncating handle',
    Boolean(authorArea &&
      authorArea.classes.includes('min-w-0') &&
      authorArea.classes.includes('flex-1') &&
      env.findAllNodes(authorArea.children[1], (n) => n.classes.includes('truncate')).length === 1));
  check('Nearby footer action group is shrink-0 so Share stays visible at 360px',
    Boolean(footerRow && footerRow.children[1].classes.includes('shrink-0')));
  check('Nearby footer stacks @handle above the compact timestamp beside the avatar',
    Boolean(authorArea &&
      authorArea.children.length === 2 &&
      authorArea.children[1].classes.includes('flex-col') &&
      env.collectText(authorArea.children[1].children[0]) === '@nearby.creator' &&
      env.collectText(authorArea.children[1].children[1]) === '2h ago' &&
      authorArea.children[1].children[1].classes.includes('moment-live-timestamp')));
  check('Nearby footer divider keeps its spacing under the audio card',
    Boolean(footerRow &&
      footerRow.classes.includes('mt-2.5') &&
      footerRow.classes.includes('pt-3') &&
      html.indexOf('3.0s · Ambient Sound') < html.indexOf('border-t border-white/10')));

  const actionsArea = footerRow && footerRow.children[1];
  check('Nearby actions keep the collective pill, icon-only Share button and reaction trigger',
    Boolean(actionsArea &&
      env.findAllNodes(actionsArea, (n) => n.classes.includes('collective-reaction-pill')).length === 1 &&
      env.findAllNodes(actionsArea, (n) => n.classes.includes('collective-reaction-avatar')).length === 2 &&
      env.findAllNodes(actionsArea, (n) => n.classes.includes('collective-reaction-emoji')).length === 2 &&
      env.findAllNodes(actionsArea, (n) => n.classes.includes('mood-react-btn')).length === 1 &&
      !env.collectText(actionsArea).includes('Share') &&
      env.findAllNodes(actionsArea, (n) => String(n.attrs.onclick || '').includes("openStoryShareModal('n-401')")).length === 1));

  check('Nearby card shows overlapping real avatars and emojis with no numeric count',
    env.findAllNodes(tree, (n) => n.classes.includes('collective-reaction-stack')).length === 1 &&
    env.findAllNodes(tree, (n) => n.classes.includes('reaction-badge-group')).length === 0 &&
    env.findAllNodes(tree, (n) => n.classes.includes('realmoji-btn')).length === 0 &&
    !html.includes('emoji-count-num'));

  check('Nearby card keeps the large 4/5 media stage, top-left PiP and ambient audio row',
    html.indexOf('<div class="w-full aspect-[4/5]') === 0 &&
    html.includes('sub-camera-pip absolute top-3 left-3') &&
    html.includes('3.0s · Ambient Sound'));

  check('Nearby timestamp is marked compact for the live updater',
    html.includes('data-time-style="compact"'));
  check('Nearby Share handler is the real story-share call',
    html.includes("openStoryShareModal('n-401')"));

  // 3c. Nearby must be visually identical to For You: identical footer markup
  // (author block, reaction pill, circular iOS Share icon, react trigger) and
  // no Nearby-only location/community chrome. Same moment id and timestamp, so
  // the footer strings are directly comparable.
  const footerMarker = '<div class="flex items-center justify-between gap-2 mt-2.5 pt-3 border-t border-white/10"';
  const nearbyFooter = html.slice(html.indexOf(footerMarker));

  const forYouBox = env.makeContainer('feedStreamContainer');
  env.context.state.activeCircle = 'foryou';
  env.context.renderFeedCards([{
    id: 'n-401',
    user_id: 'u-11',
    author_handle: 'nearby.creator',
    campus: 'North Quad',
    location_city: 'North Quad',
    caption: 'Coffee on the corner',
    created_at: twoHoursAgo,
    audio_url: 'https://cdn.example.com/ambient-401.webm',
    realmojis: { '❤️': 2 },
    reaction_users: [
      { user_id: 'u-2', handle: 'aria', name: 'Aria', avatar_url: 'https://cdn.example.com/a2.jpg', emoji: '❤️' },
      { user_id: 'u-3', handle: 'sam', name: 'Sam', avatar_url: 'https://cdn.example.com/a3.jpg', emoji: '🔥' }
    ],
    reaction_emojis: ['❤️', '🔥'],
    my_reaction: '❤️'
  }], forYouBox, { append: false, circle: 'foryou' });
  const forYouHtml = forYouBox.children[0].innerHTML;
  const forYouFooter = forYouHtml.slice(forYouHtml.indexOf(footerMarker));

  check('Nearby footer markup is byte-identical to the For You footer',
    Boolean(nearbyFooter && forYouFooter && nearbyFooter === forYouFooter));
  check('Nearby caption sits directly above the audio row with no meta row between them',
    Boolean(detailsBox && detailsBox.children[1] &&
      env.collectText(detailsBox.children[1]).includes('3.0s · Ambient Sound')));
  check('Nearby Share control is the circular iOS tray-and-arrow icon used by For You',
    html.includes('rounded-full bg-zinc-900/60 border border-zinc-700') &&
    html.includes('aria-label="Share"') &&
    html.includes('M4 12v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8') &&
    html.includes('points="16 6 12 2 8 6"') &&
    html.includes('<line x1="12" y1="2" x2="12" y2="15"/>') &&
    !html.includes('>Share</span>'));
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
