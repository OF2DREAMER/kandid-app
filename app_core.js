/**
 * Kindid Web Engine (v3.0.2)
 * Authentic Campus Moments Discovery
 */

function getStoredAuthToken() {
  try {
    return localStorage.getItem('kindid_jwt_token') ||
           localStorage.getItem('kandid_jwt_token') ||
           localStorage.getItem('kandid_token') ||
           sessionStorage.getItem('kindid_jwt_token') ||
           sessionStorage.getItem('kandid_jwt_token') ||
           sessionStorage.getItem('kandid_token') ||
           '';
  } catch(e) {
    return '';
  }
}

function _readBootAuthToken() {
  var keys = ['kindid_jwt_token', 'kandid_jwt_token', 'kandid_token'];
  var candidates = [typeof getStoredAuthToken === 'function' ? getStoredAuthToken() : ''];
  try {
    if (typeof localStorage !== 'undefined' && localStorage) {
      for (var i = 0; i < keys.length; i++) candidates.push(localStorage.getItem(keys[i]));
    }
  } catch (e) {}
  try {
    if (typeof sessionStorage !== 'undefined' && sessionStorage) {
      for (var j = 0; j < keys.length; j++) candidates.push(sessionStorage.getItem(keys[j]));
    }
  } catch (e) {}
  for (var k = 0; k < candidates.length; k++) {
    var v = candidates[k];
    if (typeof v === 'string') {
      var t = v.trim();
      if (t && t !== 'null' && t !== 'undefined') return t;
    }
  }
  return '';
}

var _bootToken = _readBootAuthToken();
var _initialAttempt = null;
if (_bootToken) {
  var _initResolveFn;
  var _initPromise = new Promise(function(resolve) { _initResolveFn = resolve; });
  _initialAttempt = {
    attemptId: 1,
    sessionEpoch: 0,
    authTokenSnapshot: _bootToken,
    claimedByOnboarding: false,
    settled: false,
    outcome: null,
    promise: _initPromise,
    resolveFn: _initResolveFn,
    timerId: null
  };
}

var state = {
  currentUser: null,
  token: _bootToken || null,
  activeCircle: 'foryou',
  activeScreen: 'feed',
  _feedSessionEpoch: 0,
  _communityAuthoritativeWriterRev: 0,
  _activeFeedSessionOwnerKey: _bootToken ? 'auth_pending' : 'anon',
  _bootAuthSeq: _initialAttempt ? 1 : 0,
  _bootAuthAttempt: _initialAttempt
};

if (_initialAttempt && typeof setTimeout === 'function') {
  _initialAttempt.timerId = setTimeout(function() {
    if (!_initialAttempt.settled) {
      _initialAttempt.settled = true;
      _initialAttempt.outcome = { status: 'unresolved', attemptId: 1, reason: 'watchdog_timeout' };
      _initialAttempt.timerId = null;
      _initialAttempt.resolveFn(_initialAttempt.outcome);
    }
  }, 15000);
}

function escapeHtml(str) {
  if (!str) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;');
}

// ---------------------------------------------------------------------
// Avatar markup helper. A card must never render <img src="">: an empty
// src paints a broken-image glyph. A missing, unusable or failed avatar
// falls back to a letter tile, so the wrapper keeps its size, border and
// spacing and the layout does not move.
function _isUsableAvatarUrl(url) {
  if (!url) return false;
  var u = String(url).trim();
  if (!u) return false;
  if (u.indexOf('api.dicebear.com') !== -1) return false;
  if (u.indexOf('unsplash.com') !== -1) return false;
  return true;
}

function buildAvatarMarkup(opts) {
  opts = opts || {};
  var url = _isUsableAvatarUrl(opts.url) ? String(opts.url).trim() : '';
  // Same convention as the YOU request row: the name initial wins, the
  // stored avatar letter is only a fallback (its schema default is 'K').
  var rawLetter = opts.name ? String(opts.name).trim().charAt(0) : '';
  if (!rawLetter && opts.letter) rawLetter = String(opts.letter).trim();
  rawLetter = (rawLetter.charAt(0) || 'K').toUpperCase();
  var letter = escapeHtml(rawLetter);
  var imgClass = opts.imgClass || 'w-full h-full object-cover';
  var letterClass = opts.letterClass || 'w-full h-full flex items-center justify-center text-xs font-bold text-amber-500 font-mono-tag uppercase';
  if (!url) {
    return '<span class="' + letterClass + '" data-avatar-fallback="1">' + letter + '</span>';
  }
  // onerror clears itself, hides the dead image and shows the letter. The
  // failed URL is painted once and never retried, so no error loop.
  return '<img src="' + escapeHtml(url) + '" alt="" loading="lazy" decoding="async" class="' + imgClass + '"' +
    ' onerror="this.onerror=null;this.style.display=\'none\';var fb=this.nextElementSibling;if(fb&&fb.getAttribute(\'data-avatar-fallback\')===\'1\'){fb.style.display=\'flex\';}">' +
    '<span class="' + letterClass + '" data-avatar-fallback="1" style="display:none;">' + letter + '</span>';
}
window.buildAvatarMarkup = buildAvatarMarkup;

// B2-SEC-15: safe encoding for values interpolated into inline JavaScript
// event-handler attributes (e.g. onclick="fn('...')").
// Order matters: JS-string escaping FIRST, then HTML-attribute escaping via
// the existing escapeHtml(). The legacy ordering — HTML-encode first, then
// a trailing JS-level apostrophe backslash-replace on the already-encoded
// text — was a silent no-op: no literal apostrophe remained to escape, yet
// the browser entity-decodes the attribute value before compiling the
// handler, re-materializing a raw apostrophe and breaking out of the
// JavaScript string.
function jsAttr(value) {
  if (value === null || value === undefined) return '';
  return escapeHtml(
    String(value)
      .replace(/\\/g, '\\\\')
      .replace(/'/g, "\\'")
      .replace(/"/g, '\\"')
      .replace(/\r/g, '\\r')
      .replace(/\n/g, '\\n')
      .replace(/\u2028/g, '\\u2028')
      .replace(/\u2029/g, '\\u2029')
  );
}

// =====================================================================
// FEED IMAGE DELIVERY (Cloudinary)
// Feed cards display photos much smaller than the stored originals. Rewrite
// only plain unsigned Cloudinary image-delivery URLs so the CDN returns an
// f_auto/q_auto, width-bounded copy. Stored originals, camera payloads and
// already-transformed or signed URLs are never touched.
// =====================================================================
var KANDID_FEED_MAIN_MAX_WIDTH = 1080;
var KANDID_FEED_PIP_MAX_WIDTH = 360;

function kandidCloudinaryFeedUrl(url, maxWidth) {
  if (typeof url !== 'string' || url === '') return url || '';
  if (!(maxWidth > 0)) return url;
  var match = /^https:\/\/res\.cloudinary\.com\/([A-Za-z0-9_-]+)\/image\/upload\/(.+)$/.exec(url);
  if (!match) return url;
  var rest = match[2];
  // Signed delivery URLs break if parameters are added.
  if (/^s--[^/]+--\//.test(rest)) return url;
  var firstSegment = rest.split('/')[0] || '';
  var isVersion = /^v\d+$/.test(firstSegment);
  // Transformation components look like c_fill,w_800 or q_auto. Keep any
  // existing transformation (and therefore its crop/orientation) untouched.
  var looksTransformed = firstSegment.indexOf(',') !== -1 ||
    /^(?:a|ac|af|ar|b|bo|c|cd|co|cs|d|dl|dn|dpr|du|e|eo|ep|f|fl|fn|fps|g|h|if|ki|l|o|p|pg|q|r|so|sp|t|vc|vs|w|x|y|z)_/i.test(firstSegment);
  if (!isVersion && looksTransformed) return url;
  return 'https://res.cloudinary.com/' + match[1] + '/image/upload/' +
    'c_limit,w_' + Math.floor(maxWidth) + ',f_auto,q_auto/' + rest;
}

var _kandidToastTimer = null;

function showToast(msg) {
  var t = document.getElementById('toastBanner');
  if (!t) return;
  if (_kandidToastTimer) {
    clearTimeout(_kandidToastTimer);
    _kandidToastTimer = null;
  }
  t.textContent = msg;
  t.classList.add('show');
  _kandidToastTimer = setTimeout(function() {
    t.classList.remove('show');
    _kandidToastTimer = null;
  }, 2600);
}

// =====================================================================
// TACTILE HAPTIC & PHYSICAL SOUND SYNTHESIZER ENGINE
// =====================================================================
var audioCtx = null;

function getAudioContext() {
  if (!audioCtx) {
    var AudioCtxClass = window.AudioContext || window.webkitAudioContext;
    if (AudioCtxClass) {
      audioCtx = new AudioCtxClass();
    }
  }
  if (audioCtx && audioCtx.state === 'suspended') {
    audioCtx.resume().catch(function() {});
  }
  return audioCtx;
}

function playTactileFeedback(type) {
  // 1. Hardware Haptic Vibration (Phones)
  // Guard with navigator.userActivation: vibrate is only permitted after a
  // transient user gesture. Skipping silently when not activated is correct
  // (the browser blocks it anyway) and prevents Chromium intervention logs.
  try {
    var hasActivation = navigator.userActivation
      ? navigator.userActivation.isActive || navigator.userActivation.hasBeenActive
      : true; // fallback for browsers that don't expose userActivation
    if (navigator.vibrate && hasActivation) {
      if (type === 'shutter') {
        navigator.vibrate([30]);
      } else if (type === 'success' || type === 'xp') {
        navigator.vibrate([15, 30, 20]);
      } else if (type === 'notif') {
        navigator.vibrate([20, 35, 15]);
      } else {
        navigator.vibrate(12);
      }
    }
  } catch(e){}

  // 2. Synthesized Zero-Latency Web Audio Chime / Clicks
  try {
    var ctx = getAudioContext();
    if (!ctx) return;
    var now = ctx.currentTime;

    if (type === 'shutter') {
      // Leica-style mechanical shutter snap click
      var osc = ctx.createOscillator();
      var gain = ctx.createGain();
      osc.type = 'triangle';
      osc.frequency.setValueAtTime(160, now);
      osc.frequency.exponentialRampToValueAtTime(30, now + 0.05);
      gain.gain.setValueAtTime(0.3, now);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.05);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now);
      osc.stop(now + 0.06);
    } else if (type === 'pop') {
      // KindMoji Bubble Pop
      var osc = ctx.createOscillator();
      var gain = ctx.createGain();
      osc.type = 'sine';
      osc.frequency.setValueAtTime(420, now);
      osc.frequency.exponentialRampToValueAtTime(780, now + 0.04);
      gain.gain.setValueAtTime(0.2, now);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.04);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now);
      osc.stop(now + 0.05);
    } else if (type === 'success' || type === 'xp') {
      // XP Chime & Connected Sound
      var osc1 = ctx.createOscillator();
      var gain1 = ctx.createGain();
      osc1.type = 'sine';
      osc1.frequency.setValueAtTime(523.25, now); // C5
      osc1.frequency.setValueAtTime(659.25, now + 0.08); // E5
      gain1.gain.setValueAtTime(0.18, now);
      gain1.gain.exponentialRampToValueAtTime(0.001, now + 0.28);
      osc1.connect(gain1);
      gain1.connect(ctx.destination);
      osc1.start(now);
      osc1.stop(now + 0.3);
    } else if (type === 'notif') {
      // Soft Ambient Notification Bell
      var osc = ctx.createOscillator();
      var gain = ctx.createGain();
      osc.type = 'sine';
      osc.frequency.setValueAtTime(880, now); // A5
      osc.frequency.setValueAtTime(1174.66, now + 0.06); // D6
      gain.gain.setValueAtTime(0.15, now);
      gain.gain.exponentialRampToValueAtTime(0.001, now + 0.25);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now);
      osc.stop(now + 0.26);
    }
  } catch(e){}
}
window.playTactileFeedback = playTactileFeedback;

// SECURITY B-04: Safe media URL opener — only https:// allowed
function safeOpenMediaUrl(url) {
  if (url && typeof url === 'string' && url.trim().startsWith('https://')) {
    window.open(url, '_blank', 'noopener,noreferrer');
  }
}
window.safeOpenMediaUrl = safeOpenMediaUrl;

function getActiveUserId() {
  if (typeof state !== 'undefined' && state && state.currentUser && state.currentUser.id) {
    return state.currentUser.id;
  }
  return '';
}
window.getActiveUserId = getActiveUserId;

function sanitizeHeaderValue(val) {
  if (!val) return '';
  return String(val).replace(/[^\x20-\x7E]/g, '').trim();
}

async function apiRequest(endpoint, options) {
  options = options || {};
  var headers = options.headers || {};
  headers['Content-Type'] = 'application/json';
  var tok = state.token || getStoredAuthToken();
  if (tok && tok !== 'null' && tok !== 'undefined') {
    var cleanTok = sanitizeHeaderValue(tok);
    if (cleanTok) headers['Authorization'] = 'Bearer ' + cleanTok;
  }
  var uid = getActiveUserId();
  if (uid) {
    var cleanUid = sanitizeHeaderValue(uid);
    if (cleanUid) headers['X-User-Id'] = cleanUid;
  }
  options.headers = headers;
  if (options.body && typeof options.body === 'object' && !(options.body instanceof FormData) && !(options.body instanceof Blob)) {
    options.body = JSON.stringify(options.body);
  }

  // Timeout guard — prevent indefinite hangs (e.g. cold server start, network stall)
  var controller = new AbortController();
  var timeoutMs = options._timeout || 12000;
  var timerId = setTimeout(function() { controller.abort(); }, timeoutMs);
  options.signal = controller.signal;

  var startMs = (typeof performance !== 'undefined' && performance.now) ? performance.now() : Date.now();
  function recordMetric(status, success, errCat) {
    try {
      if (typeof window !== 'undefined' && window.KandidObservability && window.KandidObservability.captureApiMetric) {
        var durationMs = ((typeof performance !== 'undefined' && performance.now) ? performance.now() : Date.now()) - startMs;
        window.KandidObservability.captureApiMetric({
          endpoint: endpoint,
          method: (options && options.method) || 'GET',
          status: status,
          duration_ms: durationMs,
          success: success,
          error_category: errCat || ''
        });
      }
    } catch (e) {}
  }

  try {
    var res = await fetch(endpoint, options);
    clearTimeout(timerId);
    var contentType = res.headers.get('content-type') || '';
    if (!contentType.includes('application/json')) {
      // Server returned non-JSON (HTML error page, cold-start 502, etc.)
      var text = await res.text();
      console.warn('[API] Non-JSON response for', endpoint, 'status:', res.status, 'body:', text.substring(0, 200));
      recordMetric(res.status, false, 'NON_JSON_' + res.status);
      return { success: false, error: 'Server error (' + res.status + ')', _status: res.status };
    }
    var data = await res.json();
    // Propagate HTTP status for auth-specific handling
    if (!data._status) data._status = res.status;
    var isSuccess = Boolean(data && data.success !== false && res.status < 400);
    var errCategory = isSuccess ? '' : (data && (data.code || data.error_code) ? (data.code || data.error_code) : 'HTTP_' + res.status);
    recordMetric(res.status, isSuccess, errCategory);
    return data;
  } catch (err) {
    clearTimeout(timerId);
    var isTimeout = err && err.name === 'AbortError';
    console.warn('[API] fetch error for', endpoint, isTimeout ? 'TIMEOUT' : (err && err.message));
    recordMetric(0, false, isTimeout ? 'TIMEOUT' : 'NETWORK_ERROR');
    return {
      success: false,
      error: isTimeout ? 'Request timed out' : ((err && err.message) ? err.message : 'Network error'),
      _timeout: isTimeout,
      _network: !isTimeout
    };
  }
}

// =====================================================================
// PRIVATE CHAT PHOTO URL VALIDATION & BOUNDED BLOB CACHE
// =====================================================================
var _CHAT_ATTACHMENT_URL_RE = /^\/api\/chat\/attachments\/att_[0-9a-f]{16}$/;
var _COMMUNITY_ROOM_ATTACHMENT_URL_RE = /^\/api\/community\/room\/attachments\/cra_[0-9a-f]{16}$/;

function isPrivateChatAttachmentUrl(url) {
  if (typeof url !== 'string') return false;
  return _CHAT_ATTACHMENT_URL_RE.test(url.trim());
}

function isPrivateRoomAttachmentUrl(url) {
  if (typeof url !== 'string') return false;
  return _COMMUNITY_ROOM_ATTACHMENT_URL_RE.test(url.trim());
}

function isSafeCommunityRoomPhotoUrl(url) {
  return isPrivateRoomAttachmentUrl(url);
}
window.isPrivateRoomAttachmentUrl = isPrivateRoomAttachmentUrl;
window.isSafeCommunityRoomPhotoUrl = isSafeCommunityRoomPhotoUrl;

function isPermittedChatHttpsUrl(url) {
  if (typeof url !== 'string') return false;
  var u = url.trim();
  if (!u.startsWith('https://')) return false;
  for (var i = 0; i < u.length; i++) {
    var code = u.charCodeAt(i);
    if (code <= 0x20 || code === 0x7F || code === 34 || code === 39 || code === 60 || code === 62 || code === 92 || code === 96) {
      return false;
    }
  }
  return true;
}

function isSafeChatPhotoUrl(url) {
  return isPrivateChatAttachmentUrl(url) || isPermittedChatHttpsUrl(url);
}
window.isPrivateChatAttachmentUrl = isPrivateChatAttachmentUrl;
window.isPermittedChatHttpsUrl = isPermittedChatHttpsUrl;
window.isSafeChatPhotoUrl = isSafeChatPhotoUrl;

var ChatPhotoCache = (function() {
  var SOFT_MAX_ENTRIES = 24;
  var SOFT_MAX_BYTES = 32 * 1024 * 1024; // 32 MB
  var HARD_MAX_BYTES = 48 * 1024 * 1024; // 48 MB
  var TRANSIENT_THRESHOLD_BYTES = 4 * 1024 * 1024; // 4 MB
  var FAILURE_TTL_MS = 30000; // 30 seconds
  var MAX_FAILURES = 50;

  var cache = new Map(); // url -> { blobUrl, byteSize, lastAccessed, isTransient }
  var inFlight = new Map(); // url -> { promise, controller, consumerCount }
  var failures = new Map(); // url -> timestamp
  var totalBytes = 0;
  var currentUserId = null;
  var sessionEpoch = 0;
  var pinnedUrl = null;

  function getEpoch() {
    return sessionEpoch;
  }

  function incrementEpoch() {
    sessionEpoch++;
  }

  function checkUserOwnership() {
    var activeUid = (typeof getActiveUserId === 'function') ? getActiveUserId() : '';
    if (activeUid !== currentUserId) {
      clearAll(true);
      currentUserId = activeUid;
    }
  }

  function isFailed(url) {
    var ts = failures.get(url);
    if (!ts) return false;
    if (Date.now() - ts > FAILURE_TTL_MS) {
      failures.delete(url);
      return false;
    }
    return true;
  }

  function recordFailure(url) {
    if (failures.size >= MAX_FAILURES) {
      var oldestKey = failures.keys().next().value;
      failures.delete(oldestKey);
    }
    failures.set(url, Date.now());
  }

  function get(url) {
    checkUserOwnership();
    var entry = cache.get(url);
    if (entry) {
      entry.lastAccessed = Date.now();
      return entry.blobUrl;
    }
    return null;
  }

  function has(url) {
    checkUserOwnership();
    return cache.has(url);
  }

  function pin(url) {
    pinnedUrl = url;
  }

  function unpin(url) {
    if (pinnedUrl === url) {
      pinnedUrl = null;
      var entry = cache.get(url);
      if (entry && entry.isTransient) {
        evictEntry(url);
      }
    }
  }

  function detachDomReferences(blobUrl) {
    if (typeof document === 'undefined') return;
    var selector = blobUrl
      ? ('img[src="' + blobUrl + '"], img[data-blob-url="' + blobUrl + '"]')
      : 'img.chat-attachment-img';
    try {
      var imgs = document.querySelectorAll(selector);
      imgs.forEach(function(img) {
        if (img.id !== 'chatPhotoViewerImg' && img.id !== 'roomLightboxImg') {
          img.removeAttribute('src');
          img.removeAttribute('data-blob-url');
          if (img.dataset && img.dataset.roomMediaUrl) {
            img.style.display = 'none';
            var rFrame = img.parentElement;
            if (rFrame) {
              var rLoading = rFrame.querySelector('.contact-plate-loading');
              if (rLoading) rLoading.style.display = 'block';
            }
            return;
          }
          img.classList.add('hidden');
          var parentDiv = img.parentElement;
          if (parentDiv) {
            parentDiv.classList.add('bg-zinc-800/80', 'min-h-[120px]', 'flex', 'items-center', 'justify-center');
            var loadingDiv = parentDiv.querySelector('.chat-photo-loading');
            if (loadingDiv) loadingDiv.classList.remove('hidden');
          }
        }
      });
    } catch(e) {}
  }

  function evictEntry(url) {
    var entry = cache.get(url);
    if (!entry) return false;
    if (pinnedUrl === url) return false;

    detachDomReferences(entry.blobUrl);

    try {
      if (typeof URL !== 'undefined' && URL.revokeObjectURL) {
        URL.revokeObjectURL(entry.blobUrl);
      }
    } catch(e) {}

    totalBytes -= entry.byteSize;
    if (totalBytes < 0) totalBytes = 0;
    cache.delete(url);
    return true;
  }

  function prune(requiredBytes) {
    requiredBytes = requiredBytes || 0;
    var entries = Array.from(cache.entries()).sort(function(a, b) {
      return a[1].lastAccessed - b[1].lastAccessed;
    });

    for (var i = 0; i < entries.length; i++) {
      var url = entries[i][0];
      var entry = entries[i][1];
      if (url === pinnedUrl) continue;

      var overSoftEntries = cache.size > SOFT_MAX_ENTRIES;
      var overSoftBytes = totalBytes > SOFT_MAX_BYTES;
      var overHardBytes = (totalBytes + requiredBytes) > HARD_MAX_BYTES;
      var isTrans = entry.isTransient;

      if (overSoftEntries || overSoftBytes || overHardBytes || isTrans) {
        evictEntry(url);
        if ((totalBytes + requiredBytes) <= HARD_MAX_BYTES && cache.size <= SOFT_MAX_ENTRIES && totalBytes <= SOFT_MAX_BYTES) {
          break;
        }
      }
    }
  }

  async function loadAttachment(url) {
    checkUserOwnership();

    if (!isPrivateChatAttachmentUrl(url) && !isPrivateRoomAttachmentUrl(url)) {
      return Promise.reject(new Error('Invalid private attachment URL'));
    }

    if (isFailed(url)) {
      return Promise.reject(new Error('Recent failure cooldown for attachment'));
    }

    var cached = cache.get(url);
    if (cached) {
      cached.lastAccessed = Date.now();
      return cached.blobUrl;
    }

    if (inFlight.has(url)) {
      var inf = inFlight.get(url);
      inf.consumerCount++;
      return inf.promise;
    }

    var currentEpoch = sessionEpoch;
    var controller = typeof AbortController !== 'undefined' ? new AbortController() : null;

    var promise = (async function() {
      try {
        var token = '';
        try {
          token = getStoredAuthToken();
        } catch(e) {}

        var headers = {};
        if (token) {
          headers['Authorization'] = 'Bearer ' + token;
        }

        var res = await fetch(url, {
          method: 'GET',
          headers: headers,
          cache: 'no-store',
          signal: controller ? controller.signal : undefined
        });

        if (!res.ok) {
          throw new Error('Attachment fetch failed: HTTP ' + res.status);
        }

        var contentType = res.headers.get('content-type') || '';
        if (!contentType.toLowerCase().startsWith('image/')) {
          throw new Error('Invalid content-type: ' + contentType);
        }

        var blob = await res.blob();
        var byteSize = blob.size;

        if (sessionEpoch !== currentEpoch) {
          throw new Error('Session epoch changed during load');
        }

        if (byteSize > HARD_MAX_BYTES) {
          throw new Error('Image exceeds 48MB hard limit ceiling');
        }

        prune(byteSize);

        if (totalBytes + byteSize > HARD_MAX_BYTES) {
          throw new Error('Cannot fit image within 48MB hard ceiling');
        }

        var blobUrl = URL.createObjectURL(blob);
        var isTransient = byteSize > TRANSIENT_THRESHOLD_BYTES;

        cache.set(url, {
          blobUrl: blobUrl,
          byteSize: byteSize,
          lastAccessed: Date.now(),
          isTransient: isTransient
        });
        totalBytes += byteSize;

        return blobUrl;
      } catch(err) {
        if (err.name !== 'AbortError') {
          recordFailure(url);
        }
        throw err;
      } finally {
        inFlight.delete(url);
      }
    })();

    inFlight.set(url, {
      promise: promise,
      controller: controller,
      consumerCount: 1
    });

    return promise;
  }

  function releaseConsumer(url) {
    if (inFlight.has(url)) {
      var inf = inFlight.get(url);
      inf.consumerCount--;
      if (inf.consumerCount <= 0) {
        if (inf.controller) {
          try { inf.controller.abort(); } catch(e) {}
        }
        inFlight.delete(url);
      }
    }
  }

  function clearAll(revokeActiveViewer) {
    inFlight.forEach(function(inf) {
      if (inf.controller) {
        try { inf.controller.abort(); } catch(e) {}
      }
    });
    inFlight.clear();

    cache.forEach(function(entry, url) {
      if (!revokeActiveViewer && url === pinnedUrl) {
        return;
      }
      detachDomReferences(entry.blobUrl);
      try {
        if (typeof URL !== 'undefined' && URL.revokeObjectURL) {
          URL.revokeObjectURL(entry.blobUrl);
        }
      } catch(e) {}
    });

    if (revokeActiveViewer) {
      pinnedUrl = null;
      cache.clear();
      totalBytes = 0;
    } else {
      var newMap = new Map();
      totalBytes = 0;
      if (pinnedUrl && cache.has(pinnedUrl)) {
        var pEntry = cache.get(pinnedUrl);
        newMap.set(pinnedUrl, pEntry);
        totalBytes = pEntry.byteSize;
      }
      cache = newMap;
    }
    failures.clear();
  }

  function getStats() {
    return {
      entries: cache.size,
      totalBytes: totalBytes,
      inFlight: inFlight.size,
      failures: failures.size,
      epoch: sessionEpoch,
      pinnedUrl: pinnedUrl
    };
  }

  return {
    get: get,
    has: has,
    loadAttachment: loadAttachment,
    releaseConsumer: releaseConsumer,
    pin: pin,
    unpin: unpin,
    prune: prune,
    clearAll: clearAll,
    getStats: getStats,
    checkUserOwnership: checkUserOwnership,
    getEpoch: getEpoch,
    incrementEpoch: incrementEpoch,
    detachDomReferences: detachDomReferences
  };
})();
window.ChatPhotoCache = ChatPhotoCache;

// =====================================================================
// FULL-SCREEN CHAT PHOTO VIEWER
// =====================================================================
var _activeViewerRequestId = 0;
var _lastFocusedPhotoEl = null;

function handleViewerKeydown(e) {
  var viewer = document.getElementById('chatPhotoViewer');
  if (!viewer || viewer.classList.contains('hidden')) return;

  if (e.key === 'Escape' || e.key === 'Esc') {
    e.preventDefault();
    closeChatPhotoViewer();
    return;
  }

  if (e.key === 'Tab') {
    var focusables = viewer.querySelectorAll('button, [tabindex="0"], a, input');
    var focusableList = Array.prototype.slice.call(focusables).filter(function(el) {
      return !el.disabled && el.offsetParent !== null;
    });
    if (focusableList.length === 0) {
      e.preventDefault();
      viewer.focus();
      return;
    }
    var first = focusableList[0];
    var last = focusableList[focusableList.length - 1];
    if (e.shiftKey) {
      if (document.activeElement === first || document.activeElement === viewer) {
        e.preventDefault();
        last.focus();
      }
    } else {
      if (document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    }
  }
}

async function openChatPhotoViewer(url, originEl) {
  if (!url || !isSafeChatPhotoUrl(url)) {
    if (typeof showToast === 'function') {
      showToast('Photo unavailable');
    }
    return;
  }

  var viewer = document.getElementById('chatPhotoViewer');
  var img = document.getElementById('chatPhotoViewerImg');
  var loading = document.getElementById('chatPhotoViewerLoading');
  var errorEl = document.getElementById('chatPhotoViewerError');
  var closeBtn = document.getElementById('chatPhotoViewerCloseBtn');

  if (!viewer || !img) return;

  _lastFocusedPhotoEl = originEl || document.activeElement;
  var reqId = ++_activeViewerRequestId;

  var prevPinned = ChatPhotoCache.getStats().pinnedUrl;
  if (prevPinned && prevPinned !== url) {
    ChatPhotoCache.unpin(prevPinned);
  }

  viewer.classList.remove('hidden');
  viewer.classList.add('active');

  img.classList.add('hidden');
  img.removeAttribute('src');
  if (errorEl) errorEl.classList.add('hidden');
  if (loading) loading.classList.remove('hidden');

  if (closeBtn) closeBtn.focus();
  else viewer.focus();

  window.removeEventListener('keydown', handleViewerKeydown);
  window.addEventListener('keydown', handleViewerKeydown);

  try {
    var displaySrc = '';
    if (isPrivateChatAttachmentUrl(url)) {
      ChatPhotoCache.pin(url);
      displaySrc = await ChatPhotoCache.loadAttachment(url);
    } else if (isPermittedChatHttpsUrl(url)) {
      displaySrc = url;
    }

    if (reqId !== _activeViewerRequestId) return;
    if (viewer.classList.contains('hidden')) return;

    if (loading) loading.classList.add('hidden');
    img.src = displaySrc;
    img.alt = 'Full-screen photo view';
    img.classList.remove('hidden');
  } catch(err) {
    if (reqId !== _activeViewerRequestId) return;
    if (loading) loading.classList.add('hidden');
    if (errorEl) errorEl.classList.remove('hidden');
  }
}

function closeChatPhotoViewer() {
  var viewer = document.getElementById('chatPhotoViewer');
  var img = document.getElementById('chatPhotoViewerImg');
  var loading = document.getElementById('chatPhotoViewerLoading');
  var errorEl = document.getElementById('chatPhotoViewerError');

  _activeViewerRequestId++;

  window.removeEventListener('keydown', handleViewerKeydown);

  var pinned = ChatPhotoCache.getStats().pinnedUrl;
  if (pinned) {
    ChatPhotoCache.unpin(pinned);
  }

  if (viewer) {
    viewer.classList.add('hidden');
    viewer.classList.remove('active');
  }
  if (img) {
    img.classList.add('hidden');
    img.removeAttribute('src');
  }
  if (loading) loading.classList.add('hidden');
  if (errorEl) errorEl.classList.add('hidden');

  if (_lastFocusedPhotoEl && typeof _lastFocusedPhotoEl.focus === 'function') {
    try {
      if (document.body && document.body.contains(_lastFocusedPhotoEl)) {
        _lastFocusedPhotoEl.focus();
      }
    } catch(e) {}
    _lastFocusedPhotoEl = null;
  }
}
window.openChatPhotoViewer = openChatPhotoViewer;
window.closeChatPhotoViewer = closeChatPhotoViewer;

function hydrateChatPhotos(container) {
  if (!container) container = document.getElementById('chatMessageHistoryV2');
  if (!container) return;
  if (state.activeScreen !== 'chat-conversation') return;

  var unhydrated = container.querySelectorAll('img.chat-attachment-img[data-media-url]:not([src])');
  if (!unhydrated.length) return;

  unhydrated.forEach(function(img) {
    var rawUrl = img.dataset.mediaUrl;
    if (!isPrivateChatAttachmentUrl(rawUrl)) return;

    var parentDiv = img.parentElement;
    var loadingDiv = parentDiv ? parentDiv.querySelector('.chat-photo-loading') : null;

    ChatPhotoCache.loadAttachment(rawUrl).then(function(blobUrl) {
      if (!img.isConnected || state.activeScreen !== 'chat-conversation') return;
      img.src = blobUrl;
      img.dataset.blobUrl = blobUrl;
      img.classList.remove('hidden');
      if (parentDiv) parentDiv.classList.remove('bg-zinc-800/80', 'min-h-[120px]', 'flex', 'items-center', 'justify-center');
      if (loadingDiv) loadingDiv.classList.add('hidden');
    }).catch(function(err) {
      if (!img.isConnected) return;
      if (loadingDiv) {
        loadingDiv.innerHTML = '<span class="text-zinc-500 font-mono-tag text-[10px]">⚠️ Photo unavailable</span>';
        loadingDiv.classList.remove('hidden');
      }
    });
  });
}
window.hydrateChatPhotos = hydrateChatPhotos;

// Sub-Tab Switcher (FOR YOU | NEARBY | CAMPUS | GLOBAL)
function selectSubTab(circleName) {
  var prevCircle = state.activeCircle || 'foryou';
  var wasCommunityCircle = (prevCircle === 'campus' || prevCircle === 'community');
  var isCommunityCircle = (circleName === 'campus' || circleName === 'community');
  state.activeCircle = circleName;
  if (prevCircle !== circleName && typeof _invalidatePendingFeedRequests === 'function') {
    _invalidatePendingFeedRequests();
  }
  if (prevCircle !== circleName && wasCommunityCircle) {
    if (state._activeCommunityLoadToken) {
      state._campusInterruptedVisibleLoad = true;
    }
    if (typeof _releaseCommunityUiControls === 'function') {
      _releaseCommunityUiControls({ releaseLoad: true, releaseMore: true, force: true, preserveBgToken: true });
    }
  }
  if (isCommunityCircle) {
    state._campusNeedsDomSync = false;
    state._campusInterruptedVisibleLoad = false;
  }

  if (state.activeScreen !== 'feed') {
    switchScreenView('feed');
  }

  var subTabsBar = document.getElementById('subTabsBar');
  if (subTabsBar) subTabsBar.style.display = 'flex';

  document.querySelectorAll('.sub-tab-btn[data-circle]').forEach(function(t) {
    if (t.dataset.circle === circleName || (isCommunityCircle && t.dataset.circle === 'campus')) {
      t.className = 'sub-tab-btn flex-1 py-1.5 bg-zinc-800 text-white font-bold rounded-lg shadow-sm active transition-all';
    } else {
      t.className = 'sub-tab-btn flex-1 py-1.5 text-zinc-400 hover:text-white transition-colors cursor-pointer';
    }
  });

  var feedStream = document.getElementById('feedContentStream');
  var campusStream = document.getElementById('campusContentStream');
  var globalStream = document.getElementById('globalContentStream');
  var nearbyStream = document.getElementById('nearbyContentStream');
  var statusMode = document.getElementById('statusBarModeTag');

  if (circleName === 'global') {
    if (feedStream) feedStream.style.display = 'none';
    if (campusStream) campusStream.style.display = 'none';
    if (nearbyStream) nearbyStream.style.display = 'none';
    if (globalStream) {
      globalStream.style.display = 'block';
      globalStream.style.visibility = 'visible';
      globalStream.style.opacity = '1';
    }
    if (statusMode) statusMode.textContent = 'GLOBAL WINDOW';
    loadGlobalScreen(state.activeRegion || 'all');
  } else if (circleName === 'campus' || circleName === 'community') {
    if (feedStream) feedStream.style.display = 'none';
    if (globalStream) globalStream.style.display = 'none';
    if (nearbyStream) nearbyStream.style.display = 'none';
    if (campusStream) {
      campusStream.style.display = 'block';
      campusStream.style.visibility = 'visible';
      campusStream.style.opacity = '1';
    }
    if (statusMode) statusMode.textContent = 'COMMUNITY';
    loadCommunityScreen();
  } else if (circleName === 'nearby') {
    if (feedStream) feedStream.style.display = 'none';
    if (campusStream) campusStream.style.display = 'none';
    if (globalStream) globalStream.style.display = 'none';
    if (nearbyStream) {
      nearbyStream.style.display = 'block';
      nearbyStream.style.visibility = 'visible';
      nearbyStream.style.opacity = '1';
    }
    if (statusMode) statusMode.textContent = 'NEARBY';
    loadNearbyScreen();
  } else {
    if (campusStream) campusStream.style.display = 'none';
    if (globalStream) globalStream.style.display = 'none';
    if (nearbyStream) nearbyStream.style.display = 'none';
    if (feedStream) {
      feedStream.style.display = 'block';
      feedStream.style.visibility = 'visible';
      feedStream.style.opacity = '1';
    }
    if (statusMode) statusMode.textContent = 'LIVE';
    loadFeedMoments(circleName);
  }
  if (typeof window !== 'undefined' && window._kandidNav && typeof window._kandidNav.onCircleSwitch === 'function') {
    window._kandidNav.onCircleSwitch(circleName, prevCircle);
  }
}
window.selectSubTab = selectSubTab;

// Community's own entry point. It opens the existing community surface; it is
// deliberately not a third feed tab.
function openCommunitySurface() {
  selectSubTab('campus');
}
window.openCommunitySurface = openCommunitySurface;

function requestLocation() {
  // Requests a real browser fix. Nothing about the viewer's location is
  // persisted; only the in-memory fix used by the current nearby query.
  _nearbyGeoFixCache.at = 0;
  if (!_nearbyGeoSupported()) {
    _showNearbyLocationState('unsupported');
    return;
  }
  _acquireNearbyFix().then(function() { loadNearbyScreen(); });
}
window.requestLocation = requestLocation;

function showNearbyEmptyState() {
  var locState = document.getElementById('nearbyLocationState');
  if (locState) {
    locState.classList.add('hidden');
    locState.style.display = 'none';
  }
  var container = document.getElementById('nearbyMomentsContainer');
  if (container) {
    container.style.display = 'none';
  }
  var emptyState = document.getElementById('nearbyEmptyState');
  if (emptyState) {
    emptyState.classList.remove('hidden');
    emptyState.style.display = 'flex';
  }
}
window.showNearbyEmptyState = showNearbyEmptyState;

function filterGlobalRegion(region) {
  console.log("FILTER GLOBAL REGION:", region);
  state.activeRegion = region;

  document.querySelectorAll('.global-region-btn').forEach(function(btn) {
    if (btn.dataset.region === region) {
      btn.className = 'global-region-btn px-3 py-1 bg-amber-500 text-black rounded-lg font-bold transition-all cursor-pointer';
    } else {
      btn.className = 'global-region-btn px-2.5 py-1 bg-zinc-900 text-zinc-400 hover:text-white rounded-lg border border-zinc-800 transition-all cursor-pointer';
    }
  });

  loadGlobalScreen(region);
}
window.filterGlobalRegion = filterGlobalRegion;

async function loadGlobalScreen(region) {
  var globalContainer = document.getElementById('globalMomentsContainer');
  var quietCard = document.getElementById('globalQuietCard');
  if (!globalContainer) return;

  region = region || state.activeRegion || 'all';
  var reqCtx = _beginScopedAsyncRequest({
    bucket: 'tab',
    channel: 'globalFeed',
    activeScreen: 'feed',
    activeCircles: ['global']
  });
  var endpoint = '/api/global?region=' + encodeURIComponent(region);
  var data = null;
  try {
    data = await apiRequest(endpoint);
  } catch (e) {
    return;
  }
  if (!_isScopedAsyncRequestCurrent(reqCtx)) return;

  if (data && data.success && Array.isArray(data.moments)) {
    if (data.moments.length > 0) {
      renderGlobalCards(data.moments, globalContainer);
      if (quietCard) quietCard.style.display = 'block';
    } else {
      globalContainer.innerHTML = '';
      if (quietCard) quietCard.style.display = 'block';
    }
  }
}
window.loadGlobalScreen = loadGlobalScreen;

function renderGlobalCards(moments, container) {
  container.innerHTML = '';
  moments.forEach(function(m) {
    // Keep rendered Nearby/Global moments resolvable for notification deep links.
    if (m && m.id) {
      if (!state.momentCache) state.momentCache = {};
      state.momentCache[m.id] = m;
    }
    var card = document.createElement('article');
    card.className = 'bg-zinc-950 border border-zinc-800/80 rounded-2xl p-3.5 flex flex-col gap-3.5 shadow-2xl relative kandid-card';
    card.dataset.postId = m.id;

    var authorHandle = escapeHtml(m.author_handle || m.user_handle || 'member');
    var city = escapeHtml((m.location_city || m.campus || 'AROUND YOU').toUpperCase());
    // Precise coordinates are never rendered: the API only exposes a coarse
    // city-level label (and, for Nearby, a distance bucket).
    var locBanner = m.location_label ? escapeHtml(m.location_label) : city;
    var commTarget = m.community_name || m.primary_community_name || m.primary_community_id || (m.campus ? m.campus.replace(/^Near\s+/i, '') : '');
    var timeAgo = escapeHtml((m.timeAgo || m.time_ago || '18 MIN AGO').toUpperCase());
    var rawGlobalCaption = String(m.caption || '').trim();
    var captionHtml = rawGlobalCaption
      ? '<p class="text-xs text-zinc-200 font-normal leading-relaxed">"' + escapeHtml(rawGlobalCaption) + '"</p>'
      : '';
    var iso = escapeHtml(m.exif_iso || 'ISO 400');
    var shutter = escapeHtml(m.exif_shutter || '1/250S');

    var avatarSrc = (m.avatar_url && !m.avatar_url.includes('api.dicebear.com')) ? m.avatar_url : '';
    var avatarHtml = '<img src="' + escapeHtml(avatarSrc) + '" class="w-full h-full object-cover">';

    var realmojis = m.realmojis || {};
    var reactionPillsHtml = '';
    for (var emoji in realmojis) {
      if (realmojis[emoji] > 0) {
        reactionPillsHtml += '<button class="realmoji-btn inline-flex items-center gap-1 px-2 py-0.5 bg-zinc-900 border border-zinc-800 rounded-md text-[10px] font-mono-tag active:scale-95 transition-transform cursor-pointer" data-emoji="' + escapeHtml(emoji) + '">' +
          '<span>' + escapeHtml(emoji) + '</span>' +
          '<span class="emoji-count-num text-[9px] font-bold text-zinc-300">' + realmojis[emoji] + '</span>' +
        '</button>';
      }
    }

    var mainImgSrc = kandidCloudinaryFeedUrl(m.main_img || m.mainImg || '', KANDID_FEED_MAIN_MAX_WIDTH);
    var pipImgSrc = kandidCloudinaryFeedUrl(m.pip_img || m.pipImg || '', KANDID_FEED_PIP_MAX_WIDTH);

    card.innerHTML =
      '<div class="w-full aspect-[4/5] bg-black rounded-xl relative overflow-hidden border border-zinc-800 shadow-inner group select-none moment-viewport-stage cursor-pointer">' +
        '<img src="' + escapeHtml(mainImgSrc) + '" class="w-full h-full object-cover main-stage-img" alt="Moment photo">' +
        '<div class="sub-camera-pip absolute top-3 left-3 w-20 h-28 rounded-lg overflow-hidden border-2 border-white/20 shadow-2xl bg-black cursor-pointer z-10 active:scale-95 transition-transform" title="Tap to Swap Optics">' +
          '<img src="' + escapeHtml(pipImgSrc) + '" class="w-full h-full object-cover pip-sub-img" alt="Selfie Photo">' +
          '<div class="absolute bottom-1.5 left-1.5 px-1.5 py-0.5 bg-black/70 backdrop-blur-md text-[9px] text-zinc-200 font-bold font-mono-tag rounded-md tracking-wider border border-white/10">ME • 50mm</div>' +
        '</div>' +
        '<div class="double-tap-burst">🔥</div>' +
      '</div>' +

      '<div class="space-y-2 px-0.5">' +
        '<div class="flex justify-between items-center text-[10px] text-zinc-400 font-mono-tag font-bold tracking-wider flex-wrap gap-1">' +
          (commTarget
            ? '<button type="button" onclick="event.stopPropagation(); openCampusPage(\'' + jsAttr(commTarget) + '\')" class="text-amber-400/90 hover:text-amber-300 hover:underline cursor-pointer active:scale-95 transition text-left">◉ ' + escapeHtml(locBanner) + '</button>'
            : '<span>' + escapeHtml(locBanner) + '</span>') +
          '<span class="text-amber-400">' + timeAgo + '</span>' +
        '</div>' +

        captionHtml +

        '<div class="flex justify-between items-center pt-1 border-t border-zinc-900 font-mono-tag">' +
          '<div class="flex items-center gap-2">' +
            '<div class="w-5 h-5 rounded-full bg-zinc-800 overflow-hidden border border-zinc-700 flex items-center justify-center">' +
              avatarHtml +
            '</div>' +
            '<span class="text-[11px] text-zinc-400 font-medium font-sans">@' + authorHandle + '</span>' +
            '<span class="text-[9px] text-zinc-600">· ' + iso + ' · ' + shutter + '</span>' +
          '</div>' +

          '<div class="relative flex items-center gap-1.5 reaction-control-container">' +
            '<div class="reaction-badge-group flex items-center gap-1">' +
              reactionPillsHtml +
            '</div>' +
            '<button class="px-3 py-1 bg-zinc-900 hover:bg-zinc-800 transition-all text-[10px] font-semibold text-zinc-300 rounded-lg border border-zinc-800 cursor-pointer react-trigger-btn active:scale-95 flex items-center gap-1">' +
              '<span>✦ React</span>' +
            '</button>' +
          '</div>' +
        '</div>' +
      '</div>';

    container.appendChild(card);
    attachCardInteractions(card, m);
  });
}
window.renderGlobalCards = renderGlobalCards;

// Screen Switcher (FEED | SEARCH | CHAT | YOU)
function switchScreenView(screenName) {
  var prevScreen = state.activeScreen;
  state.activeScreen = screenName;
  var curCircle = String(state.activeCircle || 'foryou').trim().toLowerCase();
  var isCommunityCircle = (curCircle === 'campus' || curCircle === 'community');

  // Leaving Search abandons any search still in flight for that screen.
  if (prevScreen === 'search' && screenName !== 'search') {
    _invalidatePendingSearch();
  }
  if (prevScreen === 'feed' && screenName !== 'feed') {
    if (isCommunityCircle && state._activeCommunityLoadToken) {
      state._campusInterruptedVisibleLoad = true;
    }
    if (typeof _releaseCommunityUiControls === 'function') {
      _releaseCommunityUiControls({ releaseLoad: isCommunityCircle, releaseMore: true, force: true, preserveBgToken: true });
    }
    if (typeof _invalidatePendingFeedRequests === 'function') {
      _invalidatePendingFeedRequests();
    }
  }
  if (prevScreen === 'campus-page' && screenName !== 'campus-page' && typeof _nextScopedChannelGen === 'function') {
    _nextScopedChannelGen('scoped', 'campusPage');
  }
  if (prevScreen === 'live-pulse' && screenName !== 'live-pulse' && typeof _nextScopedChannelGen === 'function') {
    _nextScopedChannelGen('scoped', 'livePulse');
  }

  if (prevScreen === 'chat-conversation' && screenName !== 'chat-conversation') {
    if (typeof closeChatPhotoViewer === 'function') {
      closeChatPhotoViewer();
    }
    if (typeof ChatPhotoCache !== 'undefined') {
      ChatPhotoCache.detachDomReferences();
      ChatPhotoCache.clearAll(false);
    }
  } else if (screenName === 'chat-conversation') {
    var chatHist = document.getElementById('chatMessageHistoryV2');
    if (chatHist && typeof hydrateChatPhotos === 'function') {
      hydrateChatPhotos(chatHist);
    }
  }

  if ((prevScreen === 'community-room' || prevScreen === 'community-room-info') &&
      screenName !== 'community-room' && screenName !== 'community-room-info') {
    if (typeof closeCommunityRoomLightbox === 'function') closeCommunityRoomLightbox();
    if (typeof closeCommunityRoomModal === 'function') closeCommunityRoomModal();
    if (typeof ChatPhotoCache !== 'undefined') {
      ChatPhotoCache.detachDomReferences();
      ChatPhotoCache.clearAll(false);
    }
  } else if (screenName === 'community-room' && typeof _roomHydratePhotos === 'function') {
    _roomHydratePhotos();
  }

  // Cleanup transient camera/review flows on navigation away
  if (!state.isOpeningReview) {
    var reviewStream = document.getElementById('reviewContentStream');
    if (reviewStream && reviewStream.style.display !== 'none') {
      reviewStream.style.display = 'none';
      state.selectedReviewCommunity = null;
      state.reviewCameraContext = null;
      state.cameraContext = {
        mode: 'NORMAL',
        clusterId: null,
        clusterName: null,
        communityId: null,
        source: 'feed'
      };
      state.activeClusterContext = null;
      state.activeClusterCommunityId = null;
      state.activeClusterContextName = null;
      resetReviewDestinationState();
    }
    var cameraModal = document.getElementById('cameraStudioModal');
    if (cameraModal && cameraModal.style.display !== 'none' && typeof closeCameraStudio === 'function') {
      closeCameraStudio();
    }
  }

  if (screenName === 'feed') {
    if (typeof handleNewUserFeedEntry === 'function') {
      handleNewUserFeedEntry();
    }
    if (prevScreen !== 'feed') {
      var _wasBlockedFeedEntry = !!(
        state._feedBlockedByAuthPending &&
        state._activeFeedSessionOwnerKey &&
        state._activeFeedSessionOwnerKey.indexOf('user:') === 0
      );
      if (_wasBlockedFeedEntry && !isCommunityCircle && typeof _reloadActiveFeedSubTab === 'function') {
        _reloadActiveFeedSubTab();
      } else if (_wasBlockedFeedEntry && !isCommunityCircle) {
        state._feedBlockedByAuthPending = false;
      }
      if (isCommunityCircle) {
        state._communityAuthoritativeWriterRev = (typeof state._communityAuthoritativeWriterRev === 'number' ? state._communityAuthoritativeWriterRev : 0) + 1;
        if (typeof _nextScopedChannelGen === 'function') {
          _nextScopedChannelGen('scoped', 'communityFeedBg');
        }
        state._activeCommunityBgToken = null;
        if (state._campusNeedsDomSync && typeof _renderCommunityStateToDom === 'function') {
          _renderCommunityStateToDom();
          state._campusInterruptedVisibleLoad = false;
          state._feedBlockedByAuthPending = false;
        } else if (state._campusInterruptedVisibleLoad) {
          state._campusInterruptedVisibleLoad = false;
          state._feedBlockedByAuthPending = false;
          if (typeof loadCommunityScreen === 'function') {
            loadCommunityScreen();
          }
        } else if (_wasBlockedFeedEntry) {
          state._feedBlockedByAuthPending = false;
          if (typeof loadCommunityScreen === 'function') {
            loadCommunityScreen();
          }
        } else if (typeof _releaseCommunityUiControls === 'function') {
          _releaseCommunityUiControls({ releaseLoad: true, releaseMore: true, force: true, preserveBgToken: true });
        }
      }
    }
  } else {
    if (typeof handleNewUserFeedExit === 'function') {
      handleNewUserFeedExit();
    }
  }

  document.querySelectorAll('.app-screen').forEach(function(scr) {
    scr.classList.remove('active');
    scr.style.display = 'none';
  });

  var target = document.getElementById('screen-' + screenName);
  if (target) {
    target.classList.add('active');
    if (screenName.startsWith('chat-') || screenName === 'empty-search' || screenName === 'error' || screenName === 'block' || screenName === 'block-list' || screenName === 'recently-deleted' || screenName === 'report' || screenName.includes('confirm') || screenName === 'you' || screenName === 'peer-profile' || screenName === 'search' || screenName === 'community-room' || screenName === 'community-room-info') {
        target.style.display = 'flex';
    } else {
        target.style.display = 'block';
    }
  }

  document.querySelectorAll('.dock-item').forEach(function(btn) {
    if (btn.dataset.screen === screenName || ((screenName === 'memories' || screenName === 'progress' || screenName === 'settings' || screenName === 'report' || screenName === 'block' || screenName === 'recently-deleted') && btn.dataset.screen === 'you') || (screenName === 'empty-search' && btn.dataset.screen === 'search') || (screenName.startsWith('chat-') && btn.dataset.screen === 'chat-home')) {
      btn.className = 'dock-item flex-1 min-w-0 text-amber-500 flex flex-col items-center justify-center cursor-pointer relative active';
    } else {
      btn.className = 'dock-item flex-1 min-w-0 text-zinc-400 hover:text-white flex flex-col items-center justify-center transition-colors cursor-pointer relative';
    }
  });

  var subTabs = document.getElementById('subTabsBar');
  if (subTabs) {
    subTabs.style.display = (screenName === 'feed') ? 'flex' : 'none';
  }

  var memoriesHeader = document.getElementById('memoriesHeaderInfo');
  if (memoriesHeader) {
    memoriesHeader.style.display = (screenName === 'memories') ? 'flex' : 'none';
  }

  var statusMode = document.getElementById('statusBarModeTag');
  if (statusMode) {
    if (screenName === 'search') {
      statusMode.textContent = 'SEARCH';
    } else if (screenName === 'feed') {
      statusMode.textContent = (state.activeCircle === 'campus' || state.activeCircle === 'community') ? 'COMMUNITY' : (state.activeCircle === 'global' ? 'GLOBAL WINDOW' : (state.activeCircle === 'nearby' ? 'NEARBY' : 'LIVE'));
    } else if (screenName === 'memories') {
      statusMode.textContent = 'ARCHIVE';
    } else {
      statusMode.textContent = screenName.toUpperCase();
    }
  }

  if (screenName === 'search') {
    if (!state.searchQuery) {
      _searchShowView('idle');
    } else if (prevScreen !== 'search' && state.lastSearchResultsQuery !== state.searchQuery) {
      // A search cancelled by leaving the screen resumes on return.
      performSearch(state.searchQuery, state.searchCategory);
    }
    loadSearchDiscovery();
  } else if (screenName === 'chat-home') {
    loadChatConversations();
  } else if (screenName === 'you') {
    loadYouScreen();
  } else if (screenName === 'memories') {
    loadMemoriesScreen();
  } else if (screenName === 'progress') {
    loadProgressScreen();
  } else if (screenName === 'settings') {
    loadSettingsScreen();
  } else if (screenName === 'notifications') {
    loadNotifications();
  } else if (screenName === 'block-list') {
    loadBlockList();
  } else if (screenName === 'recently-deleted') {
    loadRecentlyDeletedScreen();
  }



  var globalHeader = document.getElementById("mainGlobalHeader");
  var settingsHeader = document.getElementById("settingsHeader");
  var headerEmptySearch = document.getElementById("headerEmptySearch");
  var headerError = document.getElementById("headerError");
  var headerReport = document.getElementById("headerReport");
  var headerBlock = document.getElementById("headerBlock");
  var headerReportConfirm = document.getElementById("headerReportConfirm");
  var headerBlockConfirm = document.getElementById("headerBlockConfirm");
  var headerChatHome = document.getElementById("headerChatHome");
  var headerChatNew = document.getElementById("headerChatNew");
  var headerChatConversation = document.getElementById("headerChatConversation");
  var headerChatShared = document.getElementById("headerChatShared");
  var headerChatEmpty = document.getElementById("headerChatEmpty");
  var headerChatRequest = document.getElementById("headerChatRequest");
  var headerChatSettings = document.getElementById("headerChatSettings");
  var headerPeerProfile = document.getElementById("headerPeerProfile");
  var headerCampusPage = document.getElementById("headerCampusPage");
  var headerCommunityRoom = document.getElementById("headerCommunityRoom");
  var headerCommunityRoomInfo = document.getElementById("headerCommunityRoomInfo");

  if (globalHeader) {
    // Hide all headers first
    globalHeader.style.display = "none";
    if (settingsHeader) settingsHeader.style.display = "none";
    if (headerEmptySearch) headerEmptySearch.style.display = "none";
    if (headerError) headerError.style.display = "none";
    if (headerReport) headerReport.style.display = "none";
    if (headerBlock) headerBlock.style.display = "none";
    if (headerReportConfirm) headerReportConfirm.style.display = "none";
    if (headerBlockConfirm) headerBlockConfirm.style.display = "none";
    if (headerChatHome) headerChatHome.style.display = "none";
    if (headerChatNew) headerChatNew.style.display = "none";
    if (headerChatConversation) headerChatConversation.style.display = "none";
    if (headerChatShared) headerChatShared.style.display = "none";
    if (headerChatEmpty) headerChatEmpty.style.display = "none";
    if (headerChatRequest) headerChatRequest.style.display = "none";
    if (headerChatSettings) headerChatSettings.style.display = "none";
    if (headerPeerProfile) headerPeerProfile.style.display = "none";
    if (headerCampusPage) headerCampusPage.style.display = "none";
    if (headerCommunityRoom) headerCommunityRoom.style.display = "none";
    if (headerCommunityRoomInfo) headerCommunityRoomInfo.style.display = "none";

    // Show the active one
    var statusText = "LIVE";
    var statusColorClass = "text-amber-500";
    var dotClass = "w-1.5 h-1.5 rounded-full bg-amber-500 animate-pulse";

    if (screenName === "settings") {
      if (settingsHeader) settingsHeader.style.display = "block";
      statusText = "SETTINGS";
    } else if (screenName === "empty-search") {
      if (headerEmptySearch) headerEmptySearch.style.display = "flex";
      statusText = "EMPTY STATE";
    } else if (screenName === "error") {
      if (headerError) headerError.style.display = "flex";
      statusText = "ERROR STATE";
    } else if (screenName === "report") {
      if (headerReport) headerReport.style.display = "flex";
      statusText = "REPORT";
    } else if (screenName === "block") {
      if (headerBlock) headerBlock.style.display = "flex";
      statusText = "BLOCK";
    } else if (screenName === "report-confirm") {
      if (headerReportConfirm) headerReportConfirm.style.display = "flex";
      statusText = "CONFIRMATION";
    } else if (screenName === "block-confirm") {
      if (headerBlockConfirm) headerBlockConfirm.style.display = "flex";
      statusText = "BLOCKED";
    } else if (screenName === "chat-home") {
      if (headerChatHome) headerChatHome.style.display = "none";
      statusText = "CHAT HOME";
    } else if (screenName === "chat-new") {
      if (headerChatNew) headerChatNew.style.display = "flex";
      statusText = "NEW MESSAGE";
      loadChatNewSuggestions();
    } else if (screenName === "chat-conversation") {
      if (headerChatConversation) headerChatConversation.style.display = "flex";
      statusText = "CONVERSATION";
    } else if (screenName === "chat-shared") {
      if (headerChatShared) headerChatShared.style.display = "flex";
      statusText = "SHARED MOMENT";
    } else if (screenName === "chat-empty") {
      if (headerChatEmpty) headerChatEmpty.style.display = "flex";
      statusText = "EMPTY STATE";
    } else if (screenName === "chat-request") {
      if (headerChatRequest) headerChatRequest.style.display = "flex";
      statusText = "REQUEST";
    } else if (screenName === "chat-settings" || screenName === "chat-privacy") {
      if (headerChatSettings) headerChatSettings.style.display = "none";
      statusText = "CHAT PRIVACY";
    } else if (screenName === "peer-profile") {
      if (headerPeerProfile) headerPeerProfile.style.display = "none";
      statusText = "USER PROFILE";
    } else if (screenName === "campus-page") {
      var headerCampus = document.getElementById("headerCampusPage");
      if (headerCampus) headerCampus.style.display = "flex";
      statusText = "COMMUNITY";
    } else if (screenName === "community-room") {
      if (headerCommunityRoom) headerCommunityRoom.style.display = "flex";
      statusText = "ROOM";
    } else if (screenName === "community-room-info") {
      if (headerCommunityRoomInfo) headerCommunityRoomInfo.style.display = "flex";
      statusText = "ROOM INFO";
    } else if (screenName === "collective-memory") {
      statusText = "COLLECTIVE MEMORY";
    } else if (screenName === "live-pulse") {
      statusText = "LIVE PULSE";
    } else if (screenName === "memories") {
      statusText = "JOURNAL";
    } else if (screenName === "you") {
      statusText = "YOU";
    } else {
      globalHeader.style.display = "block";
    }

    var modeTag = document.getElementById("statusBarModeTag");
    var modeDot = document.getElementById("statusBarDot");
    if (modeTag) {
        modeTag.textContent = statusText;
        modeTag.className = "text-[9px] font-mono-tag " + statusColorClass;
    }
    if (modeDot) {
        modeDot.className = dotClass;
    }
  }

  var unifiedDock = document.getElementById("unifiedDock");
  var composerMain = document.getElementById("chatComposerMain");
  var composerShared = document.getElementById("chatComposerShared");

  if (unifiedDock) {
    if (screenName === "collective-memory" || screenName === "live-pulse" || screenName === "chat-conversation" || screenName === "chat-shared" || screenName === "chat-privacy" || screenName === "community-room" || screenName === "community-room-info") {
      unifiedDock.style.display = "none";
    } else {
      unifiedDock.style.display = "flex";
    }
  }

  if (composerMain) composerMain.style.display = "none";
  if (composerShared) composerShared.style.display = "none";

  if (screenName === "chat-conversation" && composerMain) composerMain.style.display = "flex";
  if (screenName === "chat-shared" && composerShared) composerShared.style.display = "flex";

  var vp = document.getElementById('mainViewport');
  if (vp) {
    vp.scrollTop = 0;
    if (screenName === 'community-room' || screenName === 'community-room-info') {
      vp.style.paddingBottom = '0px';
    } else {
      vp.style.paddingBottom = '';
    }
  }
  if (typeof window !== 'undefined' && window._kandidNav && typeof window._kandidNav.onScreenSwitch === 'function') {
    window._kandidNav.onScreenSwitch(screenName, prevScreen);
  }
}
window.switchScreenView = switchScreenView;

// Community Stream Loader (Unified Public Communities Live Pulse & Recent Moments)
async function loadCommunityScreen(opts) {
  opts = opts || {};
  var isVisible = !(opts && opts.background === true) && (typeof _isCommunityStreamVisible === 'function' ? _isCommunityStreamVisible() : true);
  var activeName = document.getElementById('communityActiveName');
  var activeLoc = document.getElementById('communityActiveLocation');
  var momentsContainer = document.getElementById('campusMomentsContainer');
  var loadingEl = document.getElementById('campusMomentsLoading');
  var emptyEl = document.getElementById('campusMomentsEmpty');
  var paginationEl = document.getElementById('campusMomentsPagination');

  var currentCommId = String(state.activeCommunityId || '').trim();
  var currentCommName = _resolveActiveCommunityName();

  function _applyDetailResponse(reqCtx, detailRes, updateDom) {
    if (!_isCommunityWriterCurrent(reqCtx)) return;
    if (!detailRes || !detailRes.success || !detailRes.campus) return;
    var c = detailRes.campus;
    var respCommId = String(c.id || '').trim();
    var respCommName = String(c.name || '').trim();
    var idDiffersFromName = Boolean(currentCommId && currentCommId.toLowerCase() !== currentCommName.toLowerCase());
    var idMatches = Boolean(respCommId && currentCommId && respCommId === currentCommId);
    var nameMatches = Boolean(!idDiffersFromName && respCommName && respCommName.toLowerCase() === currentCommName.toLowerCase());
    if (respCommId || respCommName) {
      if (currentCommId && !idMatches && !(nameMatches && !idDiffersFromName)) return;
      if (!currentCommId && currentCommName && respCommName && respCommName.toLowerCase() !== currentCommName.toLowerCase()) return;
    }
    state.activeCommunityId = respCommId;
    state.activeCommunity = respCommName || currentCommName;
    state.activeCommunityLocation = c.location || 'Local Region';
    reqCtx.resolvedCommId = respCommId;
    reqCtx.resolvedCommName = state.activeCommunity;
    if (reqCtx._childAroundCtx) {
      reqCtx._childAroundCtx.resolvedCommId = reqCtx.resolvedCommId;
      reqCtx._childAroundCtx.resolvedCommName = reqCtx.resolvedCommName;
    }
    if (updateDom) {
      if (activeName) {
        activeName.textContent = state.activeCommunity;
        activeName.dataset.communityId = respCommId;
      }
      if (activeLoc) activeLoc.textContent = state.activeCommunityLocation;
    }
  }

  function _dedupeMoments(list, targetSet) {
    var out = [];
    list.forEach(function(m) {
      if (!m) return;
      if (m.id !== undefined && m.id !== null) {
        if (!targetSet.has(m.id)) {
          targetSet.add(m.id);
          out.push(m);
        }
      } else {
        out.push(m);
      }
    });
    return out;
  }

  if (!isVisible) {
    if (
      (typeof _isCommunityStreamVisible === 'function' && _isCommunityStreamVisible()) ||
      (typeof _hasActiveVisibleCommunityLoad === 'function' && _hasActiveVisibleCommunityLoad())
    ) {
      return {
        updated: false,
        skipped: true,
        reason: (typeof _isCommunityStreamVisible === 'function' && _isCommunityStreamVisible()) ? 'community_visible' : 'visible_load_active'
      };
    }

    var bgWriterRev = (typeof state._communityAuthoritativeWriterRev === 'number' ? state._communityAuthoritativeWriterRev : 0) + 1;
    state._communityAuthoritativeWriterRev = bgWriterRev;
    var bgCtx = _beginScopedAsyncRequest({
      bucket: 'scoped',
      channel: 'communityFeedBg',
      commId: currentCommId,
      commName: currentCommName,
      mode: 'background',
      writerRev: bgWriterRev
    });
    var bgToken = {};
    bgCtx.bgToken = bgToken;
    state._activeCommunityBgToken = bgToken;

    var bgTargetParam = currentCommId || currentCommName;
    apiRequest('/api/community/detail?id=' + encodeURIComponent(bgTargetParam) + '&campus=' + encodeURIComponent(bgTargetParam))
      .then(function(detailRes) {
        _applyDetailResponse(bgCtx, detailRes, false);
      }).catch(function() {});

    var bgRes = null;
    try {
      bgRes = await apiRequest('/api/community/public-feed?view=moments&limit=20');
    } catch (bgErr) {
      bgRes = null;
    } finally {
      if (typeof state !== 'undefined' && state && state._activeCommunityBgToken === bgToken) {
        state._activeCommunityBgToken = null;
      }
    }

    if (!_isCommunityWriterCurrent(bgCtx)) {
      return { updated: false, skipped: true };
    }
    if (!bgRes || !bgRes.success || !Array.isArray(bgRes.moments)) {
      return { updated: false, skipped: false, error: true };
    }

    state.campusLastPulse = bgRes.pulse || null;
    var bgLoadedSet = new Set();
    var bgDedupedMoments = _dedupeMoments(bgRes.moments, bgLoadedSet);
    if (typeof _recordKnownClustersFromPosts === 'function') {
      _recordKnownClustersFromPosts(bgDedupedMoments, { communityContext: true });
    }
    var bgNextCursor = bgRes.next_cursor || '';
    var bgHasMore = Boolean(bgRes.has_more && bgNextCursor);
    state.campusLastLoadedMoments = bgDedupedMoments;
    state.campusFeedLoadedIds = bgLoadedSet;
    state.campusFeedCursor = bgNextCursor;
    state.campusFeedHasMore = bgHasMore;
    state.campusMomentsViewMode = 'stream';
    _nextScopedChannelGen('tab', 'communityMore');
    if (typeof _releaseCommunityUiControls === 'function') {
      _releaseCommunityUiControls({ releaseMore: true, force: true, preserveBgToken: true });
    }
    state._campusNeedsDomSync = true;
    state._campusInterruptedVisibleLoad = false;
    return { updated: true, count: bgDedupedMoments.length };
  }

  // Visible mode: invalidate any pending background pre-fetch and pagination requests
  if (typeof _nextScopedChannelGen === 'function') {
    _nextScopedChannelGen('scoped', 'communityFeedBg');
  }
  state._activeCommunityBgToken = null;
  state._campusNeedsDomSync = false;
  state._campusInterruptedVisibleLoad = false;
  _nextScopedChannelGen('tab', 'communityMore');
  if (typeof _releaseCommunityUiControls === 'function') {
    _releaseCommunityUiControls({ releaseMore: true, force: true });
  }

  var nextWriterRev = (typeof state._communityAuthoritativeWriterRev === 'number' ? state._communityAuthoritativeWriterRev : 0) + 1;
  state._communityAuthoritativeWriterRev = nextWriterRev;
  var loadedSet = new Set();
  var feedCtx = _beginScopedAsyncRequest({
    bucket: 'tab',
    channel: 'communityFeed',
    activeScreen: 'feed',
    activeCircles: ['campus', 'community'],
    commId: currentCommId,
    commName: currentCommName,
    loadedIds: loadedSet,
    mode: 'visible',
    writerRev: nextWriterRev
  });
  var loadToken = {};
  feedCtx.loadToken = loadToken;
  state._activeCommunityLoadToken = loadToken;
  state._activeVisibleWriterCtx = feedCtx;

  // 1. Update Active Community Identity in Header
  if (activeName) {
    activeName.textContent = currentCommName;
    activeName.dataset.communityId = currentCommId;
  }
  if (activeLoc) activeLoc.textContent = state.currentGeoApprox || 'New Delhi, India';

  // Fetch canonical community details in background
  var targetParam = currentCommId || currentCommName;
  apiRequest('/api/community/detail?id=' + encodeURIComponent(targetParam) + '&campus=' + encodeURIComponent(targetParam))
    .then(function(detailRes) {
      _applyDetailResponse(feedCtx, detailRes, true);
    }).catch(function() {});

  // 2. Load Public Communities Feed & Live Pulse
  state.campusFeedLoading = true;
  state.campusFeedCursor = '';
  state.campusFeedHasMore = false;
  state.campusFeedLoadedIds = loadedSet;

  if (loadingEl) loadingEl.style.display = 'block';
  if (emptyEl) emptyEl.style.display = 'none';
  if (momentsContainer) momentsContainer.innerHTML = '';
  if (paginationEl) paginationEl.style.display = 'none';

  var res = null;
  try {
    res = await apiRequest('/api/community/public-feed?view=moments&limit=20');
  } catch (err) {
    res = null;
  } finally {
    if (typeof state !== 'undefined' && state) {
      if (state._activeCommunityLoadToken === loadToken) {
        state.campusFeedLoading = false;
        state._activeCommunityLoadToken = null;
      }
      if (state._activeVisibleWriterCtx === feedCtx) {
        state._activeVisibleWriterCtx = null;
      }
    }
    if (_isVisibleCommunityRequestCurrent(feedCtx) && state._communityAuthoritativeWriterRev === feedCtx.writerRev && loadingEl) {
      loadingEl.style.display = 'none';
    }
  }

  if (!_isCommunityWriterCurrent(feedCtx)) return;

  // 3. Populate Live Pulse Widget with original design
  state.campusLastPulse = res ? (res.pulse || null) : null;
  renderCommunityPulseWidget(state.campusLastPulse);

  // 4. Populate Recent Moments Stream
  if (!res || !res.success || !Array.isArray(res.moments) || res.moments.length === 0) {
    state.campusLastLoadedMoments = [];
    state.campusFeedCursor = '';
    state.campusFeedHasMore = false;
    if (paginationEl) paginationEl.style.display = 'none';
    if (emptyEl) {
      emptyEl.style.display = 'block';
      emptyEl.innerHTML =
        '<div class="bg-zinc-950 border border-zinc-800/80 rounded-2xl p-6 text-center space-y-2 shadow-lg w-full">' +
          '<div class="text-amber-500 text-lg font-mono-tag">✦</div>' +
          '<h3 class="text-xs font-bold text-white uppercase font-mono-tag">NO RECENT MOMENTS</h3>' +
          '<p class="text-[11px] text-zinc-400 max-w-xs mx-auto">Moments captured in public communities will appear here in chronological order.</p>' +
          '<button onclick="openCameraStudio()" class="mt-2 px-4 py-2 bg-amber-500 hover:bg-amber-400 text-black font-extrabold text-[10px] rounded-xl font-mono-tag tracking-wider uppercase cursor-pointer">Capture Now 📸</button>' +
        '</div>';
    }
  } else {
    var dedupedMoments = _dedupeMoments(res.moments, loadedSet);
    state.campusLastLoadedMoments = dedupedMoments;
    var currentMode = 'stream';
    state.campusMomentsViewMode = 'stream';
    renderCommunityCards(dedupedMoments, momentsContainer, currentMode);

    var nextCur = res.next_cursor || '';
    state.campusFeedCursor = nextCur;
    state.campusFeedHasMore = Boolean(res.has_more && nextCur);

    if (paginationEl) {
      paginationEl.style.display = state.campusFeedHasMore ? 'block' : 'none';
    }
  }

  // 5. Populate More Around You
  if (typeof loadMoreAroundYou === 'function') {
    loadMoreAroundYou({ parentFeedCtx: feedCtx });
  }
}
window.loadCommunityScreen = loadCommunityScreen;
window.loadCampusScreen = loadCommunityScreen;

function renderCommunityPulseWidget(pulseData) {
  var pulseDot = document.getElementById('communityPulseDot');
  var pulseLabel = document.getElementById('communityPulseStatusLabel');
  var activeCountEl = document.getElementById('communityActiveCount');
  var tilesContainer = document.getElementById('communityPulsePreviewTiles');

  var hasLive = Boolean(pulseData && pulseData.has_live_activity && pulseData.active_count > 0);
  var activeCount = pulseData ? (pulseData.active_count || 0) : 0;
  var liveMoments = (pulseData && Array.isArray(pulseData.live_moments)) ? pulseData.live_moments : [];

  if (pulseDot) {
    pulseDot.className = 'w-1.5 h-1.5 rounded-full bg-amber-500 animate-pulse';
  }
  if (pulseLabel) {
    pulseLabel.textContent = 'HAPPENING NOW';
    pulseLabel.className = 'font-mono-tag text-[10px] uppercase tracking-widest text-amber-400 font-bold';
  }
  if (activeCountEl) {
    activeCountEl.textContent = hasLive
      ? (activeCount + (activeCount === 1 ? ' active moment' : ' active moments'))
      : 'Quiet right now';
  }

  if (!tilesContainer) return;
  tilesContainer.innerHTML = '';

  if (hasLive && liveMoments.length > 0) {
    liveMoments.slice(0, 6).forEach(function(m) {
      var tile = document.createElement('div');
      tile.className = 'w-14 h-16 shrink-0 rounded-xl overflow-hidden relative border border-white/10 bg-zinc-900 shadow-md cursor-pointer select-none group active:scale-95 transition-all';
      tile.onclick = function() {
        var comm = m.community_name || m.primary_community_name || m.campus || '';
        openLivePulse(comm);
      };

      var thumbImg = m.pip_img || m.main_img || '';
      var commLabel = escapeHtml(m.community_name || m.primary_community_name || m.campus || 'Public');
      var timeAgo = escapeHtml(m.timeAgo || 'Now');

      tile.innerHTML =
        '<img src="' + escapeHtml(thumbImg) + '" class="w-full h-full object-cover group-hover:scale-105 transition-transform" alt="Live Moment">' +
        '<div class="absolute inset-0 bg-gradient-to-t from-black/85 via-black/20 to-transparent"></div>' +
        '<div class="absolute top-1.5 right-1.5 w-1.5 h-1.5 rounded-full bg-amber-500 animate-pulse"></div>' +
        '<div class="absolute bottom-1 inset-x-1 space-y-0.5">' +
          '<p class="text-[8px] font-bold text-white truncate font-mono-tag">' + commLabel + '</p>' +
          '<p class="text-[7px] text-zinc-300 font-mono-tag truncate">' + timeAgo + '</p>' +
        '</div>';

      tilesContainer.appendChild(tile);
    });
  } else {
    // Exact original preview tiles (PULSE | LIVE)
    var pulseTile1 = document.createElement('div');
    pulseTile1.className = 'w-14 h-16 shrink-0 rounded-xl overflow-hidden relative border border-white/10 bg-zinc-900 shadow-md cursor-pointer flex items-center justify-center text-zinc-400 font-mono-tag text-[10px]';
    pulseTile1.onclick = function() { openLivePulse(); };
    pulseTile1.innerHTML = '<span>PULSE</span>';
    tilesContainer.appendChild(pulseTile1);

    var pulseTile2 = document.createElement('div');
    pulseTile2.className = 'w-14 h-16 shrink-0 rounded-xl overflow-hidden relative border border-white/10 bg-zinc-900 shadow-md cursor-pointer flex items-center justify-center text-zinc-400 font-mono-tag text-[10px]';
    pulseTile2.onclick = function() { openLivePulse(); };
    pulseTile2.innerHTML = '<span>LIVE</span>';
    tilesContainer.appendChild(pulseTile2);
  }

  // Always append OPEN PULSE card
  var openPulseCard = document.createElement('div');
  openPulseCard.className = 'w-14 h-16 shrink-0 rounded-xl border border-amber-500/40 bg-amber-500/10 flex flex-col items-center justify-center text-center cursor-pointer hover:bg-amber-500/20 active:scale-95 transition shadow-sm';
  openPulseCard.onclick = function() { openLivePulse(); };
  openPulseCard.innerHTML =
    '<span class="text-amber-400 text-[11px] font-bold font-mono-tag">OPEN</span>' +
    '<span class="text-[10px] text-amber-300 font-mono-tag font-bold">PULSE →</span>';
  tilesContainer.appendChild(openPulseCard);
}
window.renderCommunityPulseWidget = renderCommunityPulseWidget;

async function loadMoreCampusMoments() {
  if (state.campusFeedLoading || !state.campusFeedHasMore || !state.campusFeedCursor) return;

  var requestedCursor = state.campusFeedCursor;
  var expectedLoadedIds = state.campusFeedLoadedIds;
  var expectedWriterRev = (typeof state._communityAuthoritativeWriterRev === 'number') ? state._communityAuthoritativeWriterRev : 0;
  var currentCommId = String(state.activeCommunityId || '').trim();
  var currentCommName = _resolveActiveCommunityName();

  var moreCtx = _beginScopedAsyncRequest({
    bucket: 'tab',
    channel: 'communityMore',
    reloadChannel: 'communityFeed',
    reloadBucket: 'tab',
    activeScreen: 'feed',
    activeCircles: ['campus', 'community'],
    loadedIds: expectedLoadedIds,
    requestedCursor: requestedCursor,
    commId: currentCommId,
    commName: currentCommName,
    writerRev: expectedWriterRev
  });
  var moreToken = {};
  state._activeCampusMoreToken = moreToken;
  state.campusFeedLoading = true;

  var paginationBtn = document.getElementById('campusMomentsLoadMoreBtn');
  if (paginationBtn) {
    paginationBtn.textContent = 'LOADING...';
    paginationBtn.disabled = true;
  }

  var res = null;
  try {
    res = await apiRequest('/api/community/public-feed?view=moments&cursor=' + encodeURIComponent(requestedCursor) + '&limit=20');
  } catch (err) {
    res = null;
  } finally {
    if (typeof state !== 'undefined' && state && state._activeCampusMoreToken === moreToken) {
      state.campusFeedLoading = false;
      state._activeCampusMoreToken = null;
      if (paginationBtn) {
        paginationBtn.textContent = 'LOAD MORE MOMENTS ↓';
        paginationBtn.disabled = false;
      }
    }
  }

  if (!_isScopedAsyncRequestCurrent(moreCtx)) return;
  if ((typeof state._communityAuthoritativeWriterRev === 'number' ? state._communityAuthoritativeWriterRev : 0) !== moreCtx.writerRev) return;
  if (!res || !res.success || !Array.isArray(res.moments)) return;

  var container = document.getElementById('campusMomentsContainer');
  if (container) {
    if (!state.campusFeedLoadedIds || state.campusFeedLoadedIds !== moreCtx.loadedIds || typeof state.campusFeedLoadedIds.has !== 'function') {
      return;
    }
    var newMoments = [];
    res.moments.forEach(function(m) {
      if (m && m.id !== undefined && m.id !== null) {
        if (!state.campusFeedLoadedIds.has(m.id)) {
          state.campusFeedLoadedIds.add(m.id);
          newMoments.push(m);
        }
      } else if (m) {
        newMoments.push(m);
      }
    });

    if (newMoments.length > 0) {
      if (!Array.isArray(state.campusLastLoadedMoments)) {
        state.campusLastLoadedMoments = [];
      }
      state.campusLastLoadedMoments = state.campusLastLoadedMoments.concat(newMoments);
      var currentMode = 'stream';
      var tempDiv = document.createElement('div');
      renderCommunityCards(newMoments, tempDiv, currentMode);
      while (tempDiv.firstChild) {
        container.appendChild(tempDiv.firstChild);
      }
    }
  }

  var nextCur = res.next_cursor || '';
  state.campusFeedCursor = nextCur;
  state.campusFeedHasMore = Boolean(res.has_more && nextCur);

  var paginationEl = document.getElementById('campusMomentsPagination');
  if (paginationEl) {
    paginationEl.style.display = state.campusFeedHasMore ? 'block' : 'none';
  }
}
window.loadMoreCampusMoments = loadMoreCampusMoments;
window.loadMorePublicMoments = loadMoreCampusMoments;
window.loadPublicCommunityFeed = loadCommunityScreen;
window.loadSingleCommunityFeed = loadCommunityScreen;
window.setCommunityFeedScope = function() { loadCommunityScreen(); };
window.setPublicFeedSubView = function() { loadCommunityScreen(); };

function renderCommunityCards(moments, container, mode) {
  if (!container) return;
  container.innerHTML = '';
  if (typeof _recordKnownClustersFromPosts === 'function') {
    _recordKnownClustersFromPosts(moments, { communityContext: true });
  }
  var isSequence = (mode === 'sequence');

  moments.forEach(function(m) {
    var card = document.createElement('article');
    card.dataset.postId = m.id;

    var postIdAttr = jsAttr(m.id || '');
    var postIdHtml = escapeHtml(m.id || '');
    var authorHandle = escapeHtml(m.author_handle || m.user_handle || 'member');
    var timeAgo = escapeHtml(m.created_at ? formatTimeAgoClean(m.created_at) : (m.timeAgo || m.time_ago || 'JUST NOW').toUpperCase());
    var rawCaption = (m.caption || '').trim();
    var seqCaptionHtml = rawCaption
      ? '<p class="text-[10px] font-medium text-white/95 leading-tight line-clamp-1">"' + escapeHtml(rawCaption) + '"</p>'
      : '';
    var locName;
    if (m.location_label) {
      // Server-authored, privacy-safe label (city + distance bucket, or
      // "Same city" for the labelled fallback). Used verbatim.
      locName = escapeHtml(m.location_label);
    } else {
      var rawLoc = m.location_city || m.campus || 'Around You';
      if (rawLoc.toUpperCase() === 'INDEPENDENT CREATOR / CITY') {
        rawLoc = m.location_city || 'Around You';
      }
      locName = escapeHtml(rawLoc);
      if (rawLoc !== 'Around You' && !locName.toLowerCase().startsWith('near ')) locName = 'Near ' + locName;
    }
    var commTarget = m.community_name || m.primary_community_name || m.primary_community_id || (m.campus ? m.campus.replace(/^Near\s+/i, '') : '');

    // Deduplicated location / community context
    var rawSpot = (m.location_city || m.context_location || '').trim();
    if (rawSpot && !/^near\s+/i.test(rawSpot) && !/^around you$/i.test(rawSpot)) rawSpot = 'Near ' + rawSpot;
    var rawCommLabel = (
      m.community_name ||
      m.primary_community_name ||
      (state.activeCommunityData && state.activeCommunityData.name) ||
      (m.campus ? m.campus.replace(/^Near\s+/i, '') : '') ||
      ''
    ).trim();
    if (!commTarget && rawCommLabel) commTarget = rawCommLabel;

    var spotNorm = rawSpot.replace(/^near\s+/i, '').trim().toLowerCase();
    var commNorm = rawCommLabel.replace(/^near\s+/i, '').trim().toLowerCase();
    var metaLabel = '';
    if (rawSpot && rawCommLabel && spotNorm !== commNorm) {
      metaLabel = rawSpot + ' · ' + rawCommLabel;
    } else if (rawSpot) {
      metaLabel = rawSpot;
    } else if (rawCommLabel) {
      metaLabel = rawCommLabel;
    } else {
      metaLabel = 'Around You';
    }

    var avatarLetterSeq = escapeHtml((m.author_name || authorHandle).substring(0, 2).toUpperCase());
    var avatarLetter = escapeHtml((m.author_avatar_letter || m.avatar_letter || m.author_name || authorHandle || 'K').substring(0, 1).toUpperCase());
    var avatarSrc = m.author_avatar_url || m.avatar_url || '';

    var mainImgSrc = kandidCloudinaryFeedUrl(m.main_img || m.mainImg || '', KANDID_FEED_MAIN_MAX_WIDTH);
    var pipImgSrc = kandidCloudinaryFeedUrl(m.pip_img || m.pipImg || '', KANDID_FEED_PIP_MAX_WIDTH);
    var audioUrl = m.audio_url || m.audioData || '';
    var motionUrl = m.motion_url || m.motionData || '';

    if (m && m.id) {
      if (!state.momentCache) state.momentCache = {};
      state.momentCache[m.id] = m;
    }

    // Authoritative Community Moment Evaluation
    var isPrivatePost = Boolean(m.is_private);
    var rawVisibility = (
      m.community_visibility ||
      (state.activeCommunityData && state.activeCommunityData.visibility) ||
      ''
    ).toLowerCase();
    var isConfirmedPublic = (rawVisibility === 'public');
    var isAuthorizedMember = Boolean(
      (state.activeCommunityData && state.activeCommunityData.is_joined) ||
      (state.activeCommunityData && state.activeCommunityData.user_role && ['owner', 'admin', 'creator', 'member'].indexOf(state.activeCommunityData.user_role.toLowerCase()) !== -1) ||
      (state.currentUser && ['admin', 'founder'].indexOf(state.currentUser.role) !== -1)
    );

    // Eligible for community actions: not a personal private post, AND (confirmed-public community OR authorized private community member)
    var isEligibleCommunityMoment = !isPrivatePost && (isConfirmedPublic || isAuthorizedMember);

    // Perspectives action button strictly in the bottom action bar (not duplicated on the top photo overlay)
    var iWasThereHtml = '';
    var perspectiveBtnHtml = '';
    if (isEligibleCommunityMoment) {
      var pCount = m.perspectives_count || 0;
      if (isSequence) {
        var perspLabelSeq = pCount > 0 ? (pCount + ' Perspective' + (pCount === 1 ? '' : 's')) : '+ Perspective';
        perspectiveBtnHtml = '<button type="button" onclick="event.stopPropagation(); openMomentClusterModal(\'' + jsAttr(m.cluster_id || '') + '\', \'' + postIdAttr + '\')" class="inline-flex items-center justify-center gap-1 w-full px-2 py-0.5 text-[7px] rounded-full bg-white/5 hover:bg-white/10 border border-white/10 text-amber-400/90 hover:text-amber-300 font-mono-tag font-semibold tracking-wider uppercase cursor-pointer active:scale-95 transition shadow-sm whitespace-nowrap" title="View or add perspective">' +
          '<span>📷</span> <span>' + escapeHtml(perspLabelSeq) + '</span>' +
        '</button>';

        if (!state.currentUser || state.currentUser.id !== m.user_id) {
          var isAttendedSeq = Boolean(m.is_attended || m.user_attended || (state.attendedMoments && state.attendedMoments.has(m.id)));
          if (isAttendedSeq) {
            iWasThereHtml = '<button type="button" onclick="event.stopPropagation(); handleIWasThereClick(\'' + postIdAttr + '\')" class="i-was-there-btn inline-flex items-center justify-center gap-0.5 px-2 py-0.5 text-[7.5px] rounded-full bg-amber-500/10 hover:bg-amber-500/20 border border-amber-500/30 text-amber-400 hover:text-amber-300 font-mono-tag font-semibold tracking-wider uppercase cursor-pointer active:scale-95 transition select-none whitespace-nowrap" data-moment-id="' + postIdHtml + '" data-cluster-id="' + jsAttr(m.cluster_id || '') + '" data-variant="sequence" data-attended="1" aria-pressed="true" title="You marked: WAS THERE">' +
              '<span class="font-bold">✓</span> <span>WAS THERE</span>' +
            '</button>';
          } else {
            iWasThereHtml = '<button type="button" onclick="event.stopPropagation(); handleIWasThereClick(\'' + postIdAttr + '\')" class="i-was-there-btn inline-flex items-center justify-center gap-1 px-2 py-0.5 text-[7.5px] rounded-full bg-white/5 hover:bg-white/10 border border-white/10 text-zinc-300 hover:text-white font-mono-tag font-semibold tracking-wider uppercase cursor-pointer active:scale-95 transition shadow-sm whitespace-nowrap" data-moment-id="' + postIdHtml + '" data-cluster-id="' + jsAttr(m.cluster_id || '') + '" data-variant="sequence" aria-pressed="false" title="Self-assert contextual attendance">' +
              '<span>📍</span> <span>WAS THERE</span>' +
            '</button>';
          }
        }
      } else {
        perspectiveBtnHtml = '<button type="button" onclick="event.stopPropagation(); openMomentClusterModal(\'' + jsAttr(m.cluster_id || '') + '\', \'' + postIdAttr + '\')" class="perspective-pill-btn" title="View or add perspective" aria-label="View or add perspective">' +
          '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">' +
            '<path d="M3 7V4a1 1 0 0 1 1-1h3"/>' +
            '<path d="M17 3h3a1 1 0 0 1 1 1v3"/>' +
            '<path d="M21 17v3a1 1 0 0 1-1 1h-3"/>' +
            '<path d="M7 21H4a1 1 0 0 1-1-1v-3"/>' +
            '<path d="M6 12s2.5-3.5 6-3.5 6 3.5 6 3.5-2.5 3.5-6 3.5-6-3.5-6-3.5z"/>' +
            '<circle cx="12" cy="12" r="1.5"/>' +
          '</svg>' +
          (pCount > 0 ? '<span class="perspective-pill-count">' + escapeHtml(String(pCount)) + '</span>' : '') +
        '</button>';

        if (!state.currentUser || state.currentUser.id !== m.user_id) {
          var isAttended = Boolean(m.is_attended || m.user_attended || (state.attendedMoments && state.attendedMoments.has(m.id)));
          if (isAttended) {
            iWasThereHtml = '<button type="button" onclick="event.stopPropagation(); handleIWasThereClick(\'' + postIdAttr + '\')" class="i-was-there-btn inline-flex items-center justify-center gap-1 h-6 px-2.5 rounded-full bg-amber-500/10 hover:bg-amber-500/20 border border-amber-500/30 text-amber-400 hover:text-amber-300 text-[10px] font-semibold tracking-tight cursor-pointer active:scale-95 transition select-none whitespace-nowrap shadow-sm" data-moment-id="' + postIdHtml + '" data-cluster-id="' + jsAttr(m.cluster_id || '') + '" data-variant="stream" data-attended="1" aria-pressed="true" title="You marked: was there">' +
              '<span class="font-bold">✓</span> <span>was there</span>' +
            '</button>';
          } else {
            iWasThereHtml = '<button type="button" onclick="event.stopPropagation(); handleIWasThereClick(\'' + postIdAttr + '\')" class="i-was-there-btn inline-flex items-center justify-center h-6 px-2.5 rounded-full bg-zinc-900/60 hover:bg-zinc-800 border border-zinc-700 text-zinc-200 hover:text-white text-[10px] font-semibold tracking-tight cursor-pointer active:scale-95 transition whitespace-nowrap shadow-sm" data-moment-id="' + postIdHtml + '" data-cluster-id="' + jsAttr(m.cluster_id || '') + '" data-variant="stream" aria-pressed="false" title="Self-assert contextual attendance">' +
              '<span>was there</span>' +
            '</button>';
          }
        }
      }
    }

    if (isSequence) {
      card.className = 'moment-article w-[155px] shrink-0 space-y-1.5 select-none';
      card.innerHTML =
        '<div class="moment-image aspect-[4/5] rounded-2xl overflow-hidden relative border border-white/10 shadow-lg moment-viewport-stage cursor-pointer select-none bg-zinc-950">' +
          '<img class="w-full h-full object-cover main-stage-img" src="' + escapeHtml(mainImgSrc) + '" alt="" onerror="this.style.opacity=\'0\';">' +
          '<div class="absolute inset-0 bg-gradient-to-t from-black/85 via-black/15 to-black/35 pointer-events-none"></div>' +
          '<div class="absolute top-2 right-2 z-10 flex items-center gap-1">' +
            '<span class="font-mono-tag text-[9px] text-white/90 bg-black/50 backdrop-blur-md px-1.5 py-0.5 rounded-full border border-white/10 moment-live-timestamp" data-created-at="' + escapeHtml(m.created_at || m.createdAt || '') + '">' +
              timeAgo +
            '</span>' +
          '</div>' +
          '<div class="sub-camera-pip absolute top-2 left-2 w-10 h-14 rounded-xl overflow-hidden border border-white/25 shadow-lg bg-black cursor-pointer z-20 active:scale-95 transition-transform" title="Tap to Swap Views">' +
            '<img src="' + escapeHtml(pipImgSrc) + '" class="w-full h-full object-cover pip-sub-img" alt="" onerror="this.style.opacity=\'0\';">' +
          '</div>' +
          '<div class="absolute bottom-2 inset-x-2 z-10 space-y-1">' +
            '<div class="flex items-center gap-1 flex-wrap">' +
              (commTarget
                ? '<button type="button" onclick="event.stopPropagation(); openCampusPage(\'' + jsAttr(commTarget) + '\')" class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md location-chip bg-black/50 backdrop-blur-md border border-white/10 hover:border-amber-500/40 transition cursor-pointer text-left active:scale-95" title="Open Community Page">' +
                    '<span class="text-amber-400 text-[9px]">⌖</span>' +
                    '<span class="text-[9px] text-zinc-200 hover:text-amber-300 font-medium font-mono-tag truncate max-w-[105px]">' + locName + '</span>' +
                  '</button>'
                : '<div class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded-md location-chip bg-black/50 backdrop-blur-md border border-white/10">' +
                    '<span class="text-amber-400 text-[9px]">⌖</span>' +
                    '<span class="text-[9px] text-zinc-200 font-medium truncate max-w-[105px]">' + locName + '</span>' +
                  '</div>') +
            '</div>' +
            seqCaptionHtml +
            '<div class="flex items-center justify-between pt-1 border-t border-white/10">' +
              '<div class="flex items-center gap-1 min-w-0">' +
                '<div class="w-4 h-4 rounded-full bg-zinc-900 border border-white/20 flex items-center justify-center text-[7px] font-bold text-amber-400 font-mono-tag shrink-0">' + avatarLetterSeq + '</div>' +
                '<span class="text-[9px] font-semibold text-white/90 font-mono-tag truncate max-w-[80px]">@' + authorHandle + '</span>' +
              '</div>' +
              '<button onclick="openMomentMenu(\'' + postIdAttr + '\')" class="text-zinc-400 hover:text-white text-[10px] cursor-pointer px-0.5" aria-label="More">···</button>' +
            '</div>' +
          '</div>' +
        '</div>' +
        '<div class="space-y-1 px-0.5">' +
          '<div class="flex items-center justify-between gap-1">' +
            (iWasThereHtml || '<span></span>') +
            '<button onclick="openReactions(\'' + postIdAttr + '\')" class="px-2 py-0.5 rounded-full bg-white/5 hover:bg-white/10 border border-white/10 text-zinc-300 hover:text-white text-[9px] font-mono-tag flex items-center gap-1 cursor-pointer active:scale-95 transition whitespace-nowrap shadow-sm">' +
              '<span class="text-amber-400">✦</span> React' +
            '</button>' +
          '</div>' +
          (perspectiveBtnHtml ? '<div class="w-full">' + perspectiveBtnHtml + '</div>' : '') +
        '</div>';
    } else {
      var motionVideoHtml = motionUrl
        ? '<video src="' + escapeHtml(motionUrl) + '" playsinline loop muted class="live-moment-video absolute inset-0 w-full h-full object-cover z-[5]" style="display:none;"></video>'
        : '';

      var captionHtml = rawCaption
        ? '<p class="text-[12px] text-zinc-200 font-normal leading-relaxed">"' + escapeHtml(rawCaption) + '"</p>'
        : '';

      var audioDurationLabel = escapeHtml(m.audio_duration || '3.0s') + ' · Ambient Sound';
      var audioPlayerBarHtml = audioUrl
        ? '<div class="bg-zinc-900/80 border border-white/[.06] rounded-xl px-3 py-1.5 flex items-center justify-between gap-2 shadow-inner">' +
            '<div class="flex items-center gap-1.5 min-w-0">' +
              '<span class="text-amber-400/90 text-[11px] shrink-0" aria-hidden="true">♬</span>' +
              '<span class="text-[10px] text-zinc-300 font-mono-tag font-medium tracking-wide truncate">' + audioDurationLabel + '</span>' +
            '</div>' +
            '<button type="button" class="px-2.5 py-1 bg-amber-500 hover:bg-amber-400 active:scale-95 text-black font-extrabold text-[10px] font-mono-tag rounded-md flex items-center gap-1 transition shadow-sm cursor-pointer shrink-0 whitespace-nowrap" aria-label="Play ambient sound" onclick="event.stopPropagation(); playFeedAudio(\'' + jsAttr(audioUrl) + '\')">' +
              '<span>▶ Play</span>' +
            '</button>' +
          '</div>'
        : '';

      var avatarInnerHtml = avatarSrc
        ? '<img src="' + escapeHtml(avatarSrc) + '" alt="" class="w-full h-full object-cover" loading="lazy" decoding="async" onerror="this.style.display=\'none\';var fb=this.nextElementSibling;if(fb)fb.style.display=\'flex\';">' +
          '<span style="display:none;" class="w-full h-full items-center justify-center text-[9px] font-mono-tag font-bold text-zinc-300">' + avatarLetter + '</span>'
        : '<span class="w-full h-full flex items-center justify-center text-[9px] font-mono-tag font-bold text-zinc-300">' + avatarLetter + '</span>';

      card.className = 'moment-article bg-[#0b0b0d] border border-zinc-800/80 rounded-3xl p-2.5 flex flex-col gap-2 shadow-2xl relative select-none';

      card.innerHTML =
        '<div class="w-full aspect-[4/5] bg-black rounded-2xl relative overflow-hidden border border-zinc-800/80 shadow-inner group select-none moment-viewport-stage cursor-pointer">' +
          motionVideoHtml +
          '<img class="w-full h-full object-cover main-stage-img" src="' + escapeHtml(mainImgSrc) + '" alt="" onerror="this.style.opacity=\'0\';" loading="lazy" decoding="async">' +
          '<div class="sub-camera-pip absolute top-3 left-3 w-20 h-28 rounded-xl overflow-hidden border-2 border-white/20 shadow-2xl bg-black cursor-pointer z-10 active:scale-95 transition-transform" title="Tap to Swap Optics">' +
            '<img src="' + escapeHtml(pipImgSrc) + '" class="w-full h-full object-cover pip-sub-img" alt="" onerror="this.style.opacity=\'0\';" loading="lazy" decoding="async">' +
          '</div>' +
          '<div class="double-tap-burst">🔥</div>' +
        '</div>' +

        '<div class="space-y-1.5 px-0.5">' +
          '<div class="flex items-center justify-between gap-2 text-[10px] select-none">' +
            (commTarget
              ? '<button type="button" onclick="event.stopPropagation(); openCampusPage(\'' + jsAttr(commTarget) + '\')" class="min-w-0 truncate text-left text-zinc-400 hover:text-amber-300 transition cursor-pointer" style="text-transform:lowercase;" title="Open Community Page">' + escapeHtml(metaLabel) + '</button>'
              : '<span class="min-w-0 truncate text-zinc-400" style="text-transform:lowercase;">' + escapeHtml(metaLabel) + '</span>') +
            '<span class="shrink-0 whitespace-nowrap text-zinc-500 moment-live-timestamp" style="text-transform:lowercase;" data-created-at="' + escapeHtml(m.created_at || m.createdAt || '') + '">' +
              timeAgo +
            '</span>' +
          '</div>' +

          captionHtml +

          audioPlayerBarHtml +

          '<div class="flex items-center justify-between gap-2 mt-2.5 pt-3 border-t border-white/10">' +
            '<div class="min-w-0 flex-1 flex items-center gap-2 cursor-pointer" onclick="event.stopPropagation(); openUserProfile(\'' + jsAttr(m.user_id || '') + '\')">' +
              '<div class="w-6 h-6 shrink-0 rounded-full bg-zinc-800 overflow-hidden border border-zinc-700 flex items-center justify-center text-[9px]">' +
                avatarInnerHtml +
              '</div>' +
              '<span class="min-w-0 truncate text-[11px] text-zinc-300 font-semibold">@' + authorHandle + '</span>' +
            '</div>' +
            '<div class="shrink-0 flex items-center gap-1.5">' +
              iWasThereHtml +
              perspectiveBtnHtml +
              '<button type="button" onclick="event.stopPropagation(); openStoryShareModal(\'' + postIdAttr + '\')" class="inline-flex items-center justify-center w-6 h-6 shrink-0 rounded-full bg-zinc-900/60 border border-zinc-700 text-white transition cursor-pointer active:scale-95 shadow-sm" title="Share Moment" aria-label="Share">' +
                '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="M4 12v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8"/><polyline points="16 6 12 2 8 6"/><line x1="12" y1="2" x2="12" y2="15"/></svg>' +
              '</button>' +
            '</div>' +
          '</div>' +
        '</div>';
    }

    container.appendChild(card);
    attachCardInteractions(card, m);
  });

  if (isSequence && moments.length > 0) {
    var viewAllTile = document.createElement('div');
    viewAllTile.className = 'w-[120px] shrink-0 aspect-[4/5] rounded-2xl border border-white/10 bg-zinc-950/60 backdrop-blur-md flex flex-col items-center justify-center text-center cursor-pointer hover:bg-zinc-900/80 hover:border-amber-500/40 active:scale-95 transition shadow-sm p-3 select-none';
    viewAllTile.onclick = function() { toggleAllCampusMomentsView(); };
    viewAllTile.innerHTML =
      '<span class="text-amber-400 text-[10px] font-bold font-mono-tag tracking-wider">VIEW ALL</span>' +
      '<span class="text-[8px] text-zinc-400 font-mono-tag font-medium mt-1">MOMENTS →</span>';
    container.appendChild(viewAllTile);
  }

  updateAllMomentTimestamps();
}
window.renderCommunityCards = renderCommunityCards;

function toggleAllCampusMomentsView() {
  state.campusMomentsViewMode = (state.campusMomentsViewMode === 'stream') ? 'sequence' : 'stream';
  var viewAllText = document.getElementById('campusMomentsViewAllText');
  var container = document.getElementById('campusMomentsContainer');
  var paginationEl = document.getElementById('campusMomentsPagination');

  if (state.campusMomentsViewMode === 'stream') {
    if (viewAllText) viewAllText.textContent = 'SHOW SEQUENCE';
    if (container) container.className = 'space-y-4 pt-1';
    if (paginationEl) paginationEl.style.display = (state.campusFeedHasMore && state.campusFeedCursor) ? 'block' : 'none';
  } else {
    if (viewAllText) viewAllText.textContent = 'VIEW ALL';
    if (container) container.className = 'flex gap-3 overflow-x-auto no-scrollbar pb-2 pt-1';
    if (paginationEl) paginationEl.style.display = 'none';
  }

  if (state.campusLastLoadedMoments && container) {
    renderCommunityCards(state.campusLastLoadedMoments, container, state.campusMomentsViewMode);
  }
}
window.toggleAllCampusMomentsView = toggleAllCampusMomentsView;

// Community V1 Modals & Actions
var activeTargetMomentId = null;

async function openLivePulse(communityName) {
  communityName = communityName || _resolveActiveCommunityName();
  var reqCommName = String(communityName || '').trim();
  state.previousScreen = state.activeScreen || 'feed';
  switchScreenView('live-pulse');

  var pulseCtx = _beginScopedAsyncRequest({
    bucket: 'scoped',
    channel: 'livePulse',
    activeScreen: 'live-pulse'
  });

  var nameEl = document.getElementById('livePulseCommunityName');
  var locEl = document.getElementById('livePulseLocation');
  var taglineEl = document.getElementById('livePulseTagline');
  var badgeEl = document.getElementById('livePulseActiveCountBadge');
  var container = document.getElementById('livePulseMomentsContainer');

  if (nameEl) nameEl.textContent = communityName;

  var res = await apiRequest('/api/community/pulse?community=' + encodeURIComponent(communityName));
  if (!_isScopedAsyncRequestCurrent(pulseCtx)) return;

  if (res && res.success) {
    if (res.community) {
      var pCommName = String(res.community.name || '').trim();
      var pCommId = String(res.community.id || '').trim();
      if (reqCommName && (pCommName || pCommId)) {
        if (pCommName.toLowerCase() !== reqCommName.toLowerCase() && pCommId !== reqCommName) {
          return;
        }
      }
      if (nameEl) nameEl.textContent = res.community.name;
      if (locEl) locEl.textContent = res.community.location;
      if (taglineEl) taglineEl.textContent = res.community.tagline || "A living layer of what's happening around here right now.";
      if (badgeEl) {
        if (res.community.active_count > 0) {
          badgeEl.textContent = '● ' + res.community.active_count + (res.community.active_count === 1 ? ' Moment captured recently' : ' Moments captured recently');
        } else {
          badgeEl.textContent = '○ No recent activity';
        }
      }
    }
    if (container && Array.isArray(res.moments)) {
      if (res.moments.length === 0) {
        container.innerHTML = '<div class="py-12 text-center text-zinc-500 font-mono-tag text-xs">Quiet right now. No recent moments in this space.</div>';
      } else {
        renderFeedCards(res.moments, container, {
          communityContext: true,
          communityName: (res.community && res.community.name) || communityName
        });
      }
    }
  } else if (res && res.error) {
    showToast(res.error);
  }
}
window.openLivePulse = openLivePulse;

function handleLivePulseBack() {
  _nextScopedChannelGen('scoped', 'livePulse');
  switchScreenView(state.previousScreen || 'feed');
}
window.handleLivePulseBack = handleLivePulseBack;

function closeLivePulse() {
  _nextScopedChannelGen('scoped', 'livePulse');
  var modal = document.getElementById('livePulseModal');
  if (modal) modal.style.display = 'none';
}
window.closeLivePulse = closeLivePulse;

async function openCommunitySwitcher() {
  var modal = document.getElementById('switcherModal');
  var listEl = document.getElementById('switcherCommunityList');
  if (modal) modal.style.display = 'flex';

  if (!listEl) return;
  listEl.innerHTML = '<div class="py-4 text-center text-xs text-zinc-500 font-mono-tag">Loading your communities...</div>';

  var res = await apiRequest('/api/community/my');
  var activeCommId = state.activeCommunityId || '';
  var activeCommName = state.activeCommunity || (state.currentUser ? state.currentUser.campus : 'North City University');

  var commList = (res && res.success && Array.isArray(res.communities) && res.communities.length > 0) ? res.communities : [];
  if (commList.length === 0) {
    var discRes = await apiRequest('/api/community/discover');
    if (discRes && discRes.success && Array.isArray(discRes.communities)) {
      commList = discRes.communities;
    }
  }

  if (commList.length > 0) {
    listEl.innerHTML = commList.map(function(c) {
      var isActive = (activeCommId && c.id === activeCommId) || (c.name.toLowerCase() === activeCommName.toLowerCase());
      var borderClass = isActive ? 'border-amber-500/60 bg-amber-500/10' : 'border-white/[.06] bg-zinc-950 hover:border-zinc-700';
      var textClass = isActive ? 'text-amber-400 font-extrabold' : 'text-zinc-200 font-bold';
      var badge = isActive ? '<span class="font-mono-tag text-[10px] text-amber-400 font-bold bg-amber-500/20 px-2 py-0.5 rounded">● Active</span>' : ('<span class="font-mono-tag text-[10px] text-zinc-400 bg-zinc-900 px-2 py-0.5 rounded border border-zinc-800">' + escapeHtml(c.type || 'Community') + '</span>');

      return '<div onclick="switchCommunity(\'' + jsAttr(c.id) + '\', \'' + jsAttr(c.name) + '\')" class="p-3.5 rounded-2xl ' + borderClass + ' border flex items-center justify-between cursor-pointer active:scale-95 transition shadow-sm group">' +
        '<div class="flex items-center gap-2.5">' +
          '<span class="text-base">' + (c.icon || '📍') + '</span>' +
          '<div>' +
            '<h4 class="text-xs ' + textClass + ' group-hover:text-amber-300 transition-colors">' + escapeHtml(c.name) + '</h4>' +
            (c.city ? '<p class="text-[10px] text-zinc-400 font-mono-tag">' + escapeHtml(c.city) + '</p>' : '') +
          '</div>' +
        '</div>' +
        badge +
      '</div>';
    }).join('');
  } else {
    listEl.innerHTML =
      '<div class="py-6 text-center text-xs text-zinc-400 font-mono-tag">You haven\'t found your world yet.</div>';
  }
}
window.openCommunitySwitcher = openCommunitySwitcher;

function closeCommunitySwitcher() {
  var modal = document.getElementById('switcherModal');
  if (modal) modal.style.display = 'none';
}
window.closeCommunitySwitcher = closeCommunitySwitcher;

function switchCommunity(commId, commName) {
  var targetId = commId || '';
  var targetName = commName || commId || 'North City University';
  _nextScopedChannelGen('tab', 'communityFeed');
  _nextScopedChannelGen('tab', 'communityMore');
  _nextScopedChannelGen('tab', 'communityAround');
  _nextScopedChannelGen('scoped', 'communityFeedBg');
  _nextScopedChannelGen('scoped', 'campusPage');
  _nextScopedChannelGen('scoped', 'livePulse');
  state._communityAuthoritativeWriterRev = (typeof state._communityAuthoritativeWriterRev === 'number' ? state._communityAuthoritativeWriterRev : 0) + 1;
  state._activeCommunityBgToken = null;
  state._campusNeedsDomSync = false;
  state._campusInterruptedVisibleLoad = false;
  state.activeCommunityLocation = '';
  if (typeof _releaseCommunityUiControls === 'function') {
    _releaseCommunityUiControls({ releaseLoad: true, releaseMore: true, force: true });
  }
  state.activeCommunityId = targetId;
  state.activeCommunity = targetName;
  closeCommunitySwitcher();
  playTactileFeedback('click');
  showToast('Switched to ' + targetName + ' ✦');

  if (state.activeScreen === 'campus-page') {
    openCampusPage(targetId || targetName);
  } else {
    selectSubTab('community');
  }
}
window.switchCommunity = switchCommunity;

function submitNewCommunity() {
  var input = document.getElementById('newCommName');
  var name = input ? input.value.trim() : '';
  if (!name) return;
  closeCreateCommunity();
  if (input) input.value = '';
  switchCommunity(name);
  showToast('Community "' + name + '" created! 🚀');
}
window.submitNewCommunity = submitNewCommunity;

function openMomentMenu(postId) {
  activeTargetMomentId = postId;
  var modal = document.getElementById('momentModal');
  if (modal) modal.style.display = 'flex';
}
window.openMomentMenu = openMomentMenu;

function closeMomentMenu() {
  var modal = document.getElementById('momentModal');
  if (modal) modal.style.display = 'none';
}
window.closeMomentMenu = closeMomentMenu;

function openReactions(postId) {
  activeTargetMomentId = postId;
  var modal = document.getElementById('reactionModal');
  if (modal) modal.style.display = 'flex';
}
window.openReactions = openReactions;

function closeReactions() {
  var modal = document.getElementById('reactionModal');
  if (modal) modal.style.display = 'none';
}
window.closeReactions = closeReactions;

async function sendReaction(emoji) {
  closeReactions();
  if (activeTargetMomentId) {
    await submitReaction(activeTargetMomentId, emoji);
  }
  showToast(emoji + ' reaction sent ✦');
}
window.sendReaction = sendReaction;

function selectCampusTab(tabName) {
  var activeTab = tabName || 'moments';
  if (['moments', 'pulse', 'memories'].indexOf(activeTab) === -1) {
    activeTab = 'moments';
  }
  state.activeCampusTab = activeTab;

  var tabItems = [
    { id: 'campusTabBtnMoments', tab: 'moments' },
    { id: 'campusTabBtnPulse', tab: 'pulse' },
    { id: 'campusTabBtnMemories', tab: 'memories' }
  ];

  tabItems.forEach(function(item) {
    var btn = document.getElementById(item.id);
    if (!btn) return;
    var isActive = (activeTab === item.tab);
    if (btn.classList && typeof btn.classList.toggle === 'function') {
      btn.classList.toggle('active', isActive);
    } else {
      btn.className = isActive ? 'community-tab-btn active' : 'community-tab-btn';
    }
    btn.setAttribute('aria-selected', isActive ? 'true' : 'false');
  });

  var panelMoments = document.getElementById('campusPanelMoments');
  var panelPulse = document.getElementById('campusPanelPulse');
  var panelMemories = document.getElementById('campusPanelMemories');

  if (panelMoments) panelMoments.style.display = (activeTab === 'moments') ? 'block' : 'none';
  if (panelPulse) panelPulse.style.display = (activeTab === 'pulse') ? 'block' : 'none';
  if (panelMemories) panelMemories.style.display = (activeTab === 'memories') ? 'block' : 'none';
}
window.selectCampusTab = selectCampusTab;

async function openCampusPage(campusName, initialTab) {
  function _isCommunityMomentEligible(campusObj) {
    return Boolean(
      (campusObj && campusObj.is_joined) ||
      (campusObj && campusObj.user_role && ['owner', 'admin', 'creator', 'moderator', 'member'].indexOf(campusObj.user_role.toLowerCase()) !== -1) ||
      (typeof state !== 'undefined' && state && state.currentUser && (state.currentUser.role === 'admin' || state.currentUser.role === 'founder'))
    );
  }

  function _setCampusHubCleanStage(isClean) {
    var hubContentEl = document.getElementById('campusHubContent');
    if (!hubContentEl || !hubContentEl.classList) return;
    if (typeof hubContentEl.classList.toggle === 'function') {
      hubContentEl.classList.toggle('hub-clean-stage', Boolean(isClean));
    } else if (typeof hubContentEl.classList.add === 'function' && typeof hubContentEl.classList.remove === 'function') {
      if (isClean) hubContentEl.classList.add('hub-clean-stage');
      else hubContentEl.classList.remove('hub-clean-stage');
    }
  }

  function renderCampusEmptyMomentsState(targetEl, isEligible, commId, commName) {
    if (!targetEl) return;
    if (isEligible) {
      targetEl.innerHTML =
        '<div class="campus-empty-card">' +
          '<div class="hub-kicker font-mono-tag">RECENT MOMENTS</div>' +
          '<h3>Your community starts here.</h3>' +
          '<p>Share a real moment with your community.</p>' +
          '<button type="button" onclick="openCommunityMomentCapture(\'' + jsAttr(commId || '') + '\', \'' + jsAttr(commName || '') + '\')" class="campus-empty-cta">Share a moment</button>' +
        '</div>';
    } else {
      targetEl.innerHTML =
        '<div class="campus-empty-card">' +
          '<div class="hub-kicker font-mono-tag">RECENT MOMENTS</div>' +
          '<h3>Your community starts here.</h3>' +
          '<p>Join this community to share moments and experiences.</p>' +
          '<button type="button" onclick="toggleJoinCommunity()" class="campus-empty-cta">[ + JOIN COMMUNITY ]</button>' +
        '</div>';
    }
  }
  if (typeof window !== 'undefined') {
    window._campusRenderEmptyMoments = renderCampusEmptyMomentsState;
  }

  function _resetCampusHubDynamicState(loadingMoments) {
    var hideIds = [
      'campusPageCreatorControls',
      'campusPageOwnerOpsBtn',
      'campusPageModDeskBtn',
      'campusPagePublishMemoryBtn',
      'campusPageHostBtn',
      'campusPageConnectionCard',
      'campusPageReturnContextHeadline',
      'campusMomentsToolbar',
      'campusMomentsToolbarAction',
      'campusNonMemberNotice',
      'campusPagePeopleSection',
      'campusRoomDoorway'
    ];
    hideIds.forEach(function(id) {
      var el = document.getElementById(id);
      if (el) el.style.display = 'none';
    });
    _setCampusHubCleanStage(false);

    var shareBtn = document.getElementById('campusShareMomentBtn');
    if (shareBtn) {
      shareBtn.style.display = 'none';
      shareBtn.onclick = null;
    }

    var headlineEl = document.getElementById('campusPageReturnContextHeadline');
    if (headlineEl) headlineEl.textContent = '';
    var statusEl = document.getElementById('campusPageConnectionStatus');
    if (statusEl) statusEl.textContent = '';
    var contributedEl = document.getElementById('campusPageContributedCount');
    if (contributedEl) contributedEl.textContent = '0 moments';

    var typeTagEl = document.getElementById('campusPageTypeTag');
    if (typeTagEl) typeTagEl.textContent = 'COMMUNITY HUB';
    var locEl = document.getElementById('campusPageLocation');
    if (locEl) locEl.textContent = '';
    var descEl = document.getElementById('campusPageDescription');
    if (descEl) descEl.textContent = '';
    var nameEl = document.getElementById('campusPageName');
    if (nameEl && nameEl.dataset) nameEl.dataset.communityId = '';

    var joinBtn = document.getElementById('campusPageJoinBtn');
    if (joinBtn) {
      joinBtn.style.display = 'none';
      joinBtn.disabled = true;
      joinBtn.textContent = '';
      joinBtn.onclick = null;
    }

    var momentsEl = document.getElementById('campusPageMomentsContainer');
    if (momentsEl) {
      if (momentsEl.dataset) momentsEl.dataset.empty = '0';
      momentsEl.innerHTML = loadingMoments
        ? '<div class="py-6 text-center text-xs text-zinc-500">Loading moments...</div>'
        : '';
    }
    var pulseTilesEl = document.getElementById('campusPagePulseTiles');
    if (pulseTilesEl) pulseTilesEl.innerHTML = '';
    var areasListEl = document.getElementById('campusPageAreasList');
    if (areasListEl) areasListEl.innerHTML = '';
    var memoriesGridEl = document.getElementById('campusPageMemoriesGrid');
    if (memoriesGridEl) memoriesGridEl.innerHTML = '';
    var peopleListEl = document.getElementById('campusPagePeopleList');
    if (peopleListEl) peopleListEl.innerHTML = '';
  }
  if (state.activeScreen && state.activeScreen !== 'campus-page') {
    state.previousScreen = state.activeScreen;
  }
  var initialCommId = String(state.activeCommunityId || '').trim();
  var initialCommName = _resolveActiveCommunityName();
  var targetParam = campusName || state.activeCommunityId || state.activeCommunity || (state.currentUser ? state.currentUser.campus : 'North City University');
  var targetParamStr = String(targetParam || '').trim();
  if (
    initialCommId &&
    targetParamStr !== initialCommId &&
    (!initialCommName || targetParamStr.toLowerCase() !== initialCommName.toLowerCase())
  ) {
    state.activeCommunityId = '';
  }
  state.activeCommunity = targetParamStr;
  switchScreenView('campus-page');

  var campusCtx = _beginScopedAsyncRequest({
    bucket: 'scoped',
    channel: 'campusPage',
    activeScreen: 'campus-page',
    campusTarget: targetParamStr
  });

  var titleEl = document.getElementById('headerCampusTitle');
  var nameEl = document.getElementById('campusPageName');
  var typeTagEl = document.getElementById('campusPageTypeTag');
  var locEl = document.getElementById('campusPageLocation');
  var descEl = document.getElementById('campusPageDescription');
  var joinBtn = document.getElementById('campusPageJoinBtn');
  var activeAreasEl = document.getElementById('campusPageActiveAreasCount');
  var pulseDotEl = document.getElementById('campusPagePulseDot');
  var pulseTagEl = document.getElementById('campusPagePulseTag');
  var pulseHeadingEl = document.getElementById('campusPagePulseHeading');
  var pulseTilesEl = document.getElementById('campusPagePulseTiles');
  var areasListEl = document.getElementById('campusPageAreasList');
  var momentsEl = document.getElementById('campusPageMomentsContainer');
  var memoriesGridEl = document.getElementById('campusPageMemoriesGrid');
  var peopleListEl = document.getElementById('campusPagePeopleList');
  var tabBarEl = document.getElementById('campusTabBar');
  var restrictedEl = document.getElementById('campusPageRestrictedView');

  // Reset tab selection & clear stale dynamic community state while loading
  selectCampusTab(initialTab || 'moments');
  state.activeCommunityData = null;
  _resetCampusHubDynamicState(true);

  // Reset restricted/tab visibility while loading
  if (restrictedEl) restrictedEl.style.display = 'none';
  if (tabBarEl) tabBarEl.style.display = 'flex';

  if (titleEl) titleEl.textContent = targetParamStr;
  if (nameEl) nameEl.textContent = targetParamStr;

  var data = await apiRequest('/api/community/detail?id=' + encodeURIComponent(targetParamStr) + '&campus=' + encodeURIComponent(targetParamStr));
  if (!_isScopedAsyncRequestCurrent(campusCtx)) return;

  if (data && data.success) {
    if (restrictedEl) restrictedEl.style.display = 'none';
    if (tabBarEl) tabBarEl.style.display = 'flex';
    selectCampusTab(state.activeCampusTab || initialTab || 'moments');

    if (data.campus) {
      var c = data.campus;
      var respCampusId = String(c.id || '').trim();
      var respCampusName = String(c.name || '').trim();
      if (targetParamStr && (respCampusId || respCampusName)) {
        var campusIdMatch = Boolean(respCampusId && respCampusId === targetParamStr);
        var campusNameMatch = Boolean(respCampusName && respCampusName.toLowerCase() === targetParamStr.toLowerCase());
        if (!campusIdMatch && !campusNameMatch) return;
      }
      state.activeCommunityId = respCampusId;
      state.activeCommunity = respCampusName || targetParamStr;
      state.activeCommunityData = c;
      campusCtx.resolvedCommId = respCampusId;
      campusCtx.resolvedCommName = state.activeCommunity;
      if (window.KandidObservability && typeof window.KandidObservability.captureEvent === 'function') {
        window.KandidObservability.captureEvent('community_viewed', {
          community_id: String(c.id || ''),
          type: String(c.tag || c.type || 'community')
        });
      }
      if (titleEl) titleEl.textContent = c.name;
      if (nameEl) {
        nameEl.textContent = c.name;
        nameEl.dataset.communityId = c.id || '';
      }
      if (typeTagEl) typeTagEl.textContent = c.tag || 'COMMUNITY HUB';
      if (locEl) locEl.textContent = (c.location || 'Local Region') + (c.creator_handle ? ' · Created by @' + c.creator_handle : '');
      if (descEl) descEl.textContent = c.description || 'Authentic moments and shared daily life.';
      if (typeof updateCampusRoomDoorway === 'function') {
        updateCampusRoomDoorway(c);
      }

      // Creator Ownership Controls Visibility (Owner-Only)
      var myId = state.currentUser ? String(state.currentUser.id || '').trim() : '';
      var myHandle = state.currentUser ? String(state.currentUser.handle || '').trim().toLowerCase() : '';
      var cCreatorId = c.creator_id ? String(c.creator_id).trim() : '';
      var cCreatorHandle = c.creator_handle ? String(c.creator_handle).trim().toLowerCase() : '';
      var cUserRole = c.user_role ? String(c.user_role).trim().toLowerCase() : '';
      var isOwner = Boolean(
        (cCreatorId && myId && cCreatorId === myId) ||
        (cCreatorHandle && myHandle && cCreatorHandle === myHandle) ||
        (cUserRole === 'owner' || cUserRole === 'creator') ||
        (state.currentUser && (state.currentUser.role === 'admin' || state.currentUser.role === 'founder'))
      );
      var isModerator = Boolean(isOwner || cUserRole === 'moderator' || cUserRole === 'admin');

      if (joinBtn) {
        joinBtn.style.display = '';
        if (isOwner) {
          joinBtn.disabled = false;
          joinBtn.textContent = '[ COMMUNITY OWNER ]';
          joinBtn.className = 'campus-join-btn is-badge';
          joinBtn.onclick = null;
        } else if (cUserRole === 'moderator') {
          joinBtn.disabled = false;
          joinBtn.textContent = '[ COMMUNITY MODERATOR ]';
          joinBtn.className = 'campus-join-btn is-badge';
          joinBtn.onclick = null;
        } else if (c.is_joined) {
          joinBtn.disabled = false;
          joinBtn.textContent = '[ LEAVE COMMUNITY ]';
          joinBtn.className = 'campus-join-btn is-secondary';
          joinBtn.onclick = toggleJoinCommunity;
        } else {
          joinBtn.disabled = false;
          joinBtn.textContent = '[ + JOIN COMMUNITY ]';
          joinBtn.className = 'campus-join-btn is-primary';
          joinBtn.onclick = toggleJoinCommunity;
        }
      }

      var creatorControls = document.getElementById('campusPageCreatorControls');
      var ownerOpsBtn = document.getElementById('campusPageOwnerOpsBtn');
      var modDeskBtn = document.getElementById('campusPageModDeskBtn');

      if (creatorControls) {
        creatorControls.style.display = (isOwner || isModerator) ? 'flex' : 'none';
      }
      if (ownerOpsBtn) {
        ownerOpsBtn.style.display = isOwner ? 'flex' : 'none';
      }
      if (modDeskBtn) {
        modDeskBtn.style.display = (isOwner || isModerator) ? 'flex' : 'none';
      }

      var publishMemBtn = document.getElementById('campusPagePublishMemoryBtn');
      if (publishMemBtn) {
        publishMemBtn.style.display = isOwner ? 'inline-flex' : 'none';
      }

      var hostBtn = document.getElementById('campusPageHostBtn');
      if (hostBtn) {
        hostBtn.style.display = isOwner ? 'inline-block' : 'none';
      }
      // Community Share Moment action - Membership Authorized
      var isEligibleMember = _isCommunityMomentEligible(c);

      var shareBtn = document.getElementById('campusShareMomentBtn');
      var toolbarEl = document.getElementById('campusMomentsToolbar');
      var toolbarActionEl = document.getElementById('campusMomentsToolbarAction');
      var nonMemberNotice = document.getElementById('campusNonMemberNotice');
      var hasPopulatedMoments = Array.isArray(data.moments) && data.moments.length > 0;

      _setCampusHubCleanStage(true);
      if (shareBtn) {
        shareBtn.style.display = isEligibleMember ? 'flex' : 'none';
        if (isEligibleMember) {
          shareBtn.onclick = function() {
            openCommunityMomentCapture(c.id, c.name);
          };
        } else {
          shareBtn.onclick = null;
        }
      }
      if (toolbarEl) {
        toolbarEl.style.display = hasPopulatedMoments ? 'flex' : 'none';
      }
      if (toolbarActionEl) {
        toolbarActionEl.style.display = (isEligibleMember && hasPopulatedMoments) ? 'block' : 'none';
      }

      if (nonMemberNotice) {
        var isPublic = (c.visibility || 'public').toLowerCase() === 'public';
        nonMemberNotice.style.display = (!isEligibleMember && isPublic && hasPopulatedMoments) ? 'block' : 'none';
      }
    }

    // Load Personal Community Context & Return Signal (Phase 11)
    var contextCard = document.getElementById('campusPageConnectionCard');
    var statusEl = document.getElementById('campusPageConnectionStatus');
    var contributedEl = document.getElementById('campusPageContributedCount');
    var headlineEl = document.getElementById('campusPageReturnContextHeadline');
    if (headlineEl) {
      headlineEl.textContent = '';
      headlineEl.style.display = 'none';
    }
    if (state.currentUser) {
      var commId = (data.campus && data.campus.id) ? data.campus.id : '';
      var expectedCtxCommName = String((data.campus && data.campus.name) || campusName || targetParamStr || '').trim();
      apiRequest('/api/community/context?name=' + encodeURIComponent(campusName) + (commId ? '&community_id=' + encodeURIComponent(commId) : '')).then(function(ctxRes) {
        if (!_isScopedAsyncRequestCurrent(campusCtx)) return;
        if (ctxRes && ctxRes.success && contextCard) {
          var resCommId = String(ctxRes.community_id || (ctxRes.community && ctxRes.community.id) || '').trim();
          var resCommName = String(ctxRes.community_name || (ctxRes.community && ctxRes.community.name) || '').trim();
          if (commId && resCommId && resCommId !== commId) return;
          if (!resCommId && expectedCtxCommName && resCommName && resCommName.toLowerCase() !== expectedCtxCommName.toLowerCase()) return;
          contextCard.style.display = 'block';
          if (statusEl) {
            var roleName = ctxRes.membership_status === 'owner' ? 'Creator / Owner' : (ctxRes.membership_status === 'admin' ? 'Admin' : (ctxRes.is_member ? 'Member' : 'Exploring'));
            statusEl.textContent = roleName;
          }
          if (contributedEl && ctxRes.participation) {
            contributedEl.textContent = (ctxRes.participation.moments_contributed || 0) + ' moments';
          }
        }
      });

      apiRequest('/api/community/return-context?name=' + encodeURIComponent(campusName) + (commId ? '&community_id=' + encodeURIComponent(commId) : '')).then(function(retRes) {
        if (!_isScopedAsyncRequestCurrent(campusCtx)) return;
        if (retRes && retRes.success && headlineEl && retRes.calm_headline) {
          var retCommId = String(retRes.community_id || (retRes.community && retRes.community.id) || '').trim();
          var retCommName = String(retRes.community_name || (retRes.community && retRes.community.name) || '').trim();
          if (commId && retCommId && retCommId !== commId) return;
          if (!retCommId && expectedCtxCommName && retCommName && retCommName.toLowerCase() !== expectedCtxCommName.toLowerCase()) return;
          headlineEl.textContent = retRes.calm_headline;
          var isGenericFiller = retRes.calm_headline === 'A quiet space with shared context.';
          headlineEl.style.display = isGenericFiller ? 'none' : 'block';
        } else if (headlineEl) {
          headlineEl.textContent = '';
          headlineEl.style.display = 'none';
        }
      });
    } else if (contextCard) {
      contextCard.style.display = 'none';
    }

    // Live Pulse Rendering (Honest server-authoritative states)
    var pulseState = (data.pulse && data.pulse.pulse_state) || (data.pulse && data.pulse.active_areas_count > 0 && Array.isArray(data.pulse.recent_pulse) && data.pulse.recent_pulse.length > 0 ? 'LIVE NOW' : 'QUIET RIGHT NOW');
    var activeAreasCount = (data.pulse && typeof data.pulse.active_areas_count === 'number') ? data.pulse.active_areas_count : 0;
    if (pulseState === 'LIVE NOW') {
      if (pulseDotEl) {
        pulseDotEl.style.display = 'inline-block';
        pulseDotEl.className = 'w-1.5 h-1.5 rounded-full bg-emerald-500 animate-pulse';
      }
      if (pulseTagEl) {
        pulseTagEl.textContent = 'LIVE NOW';
        pulseTagEl.className = 'campus-section-label font-mono-tag text-emerald-400';
      }
      if (pulseHeadingEl) pulseHeadingEl.textContent = 'An experience is happening across the community right now.';
      if (activeAreasEl) {
        activeAreasEl.style.display = 'inline';
        activeAreasEl.textContent = activeAreasCount + ' active areas';
      }
    } else if (pulseState === 'ACTIVE') {
      if (pulseDotEl) {
        pulseDotEl.style.display = 'inline-block';
        pulseDotEl.className = 'w-1.5 h-1.5 rounded-full bg-amber-500';
      }
      if (pulseTagEl) {
        pulseTagEl.textContent = 'ACTIVE';
        pulseTagEl.className = 'campus-section-label font-mono-tag text-amber-400';
      }
      if (pulseHeadingEl) pulseHeadingEl.textContent = 'Life is happening across the community.';
      if (activeAreasEl) {
        activeAreasEl.style.display = 'inline';
        activeAreasEl.textContent = activeAreasCount + ' active areas';
      }
    } else {
      if (pulseDotEl) pulseDotEl.style.display = 'none';
      if (pulseTagEl) {
        pulseTagEl.textContent = 'QUIET RIGHT NOW';
        pulseTagEl.className = 'campus-section-label font-mono-tag';
      }
      if (pulseHeadingEl) pulseHeadingEl.textContent = 'This space is calm right now. Shared moments will appear here.';
      if (activeAreasEl) {
        activeAreasEl.style.display = 'none';
        activeAreasEl.textContent = 'Quiet right now';
      }
    }

    if (data.pulse && Array.isArray(data.pulse.recent_pulse) && data.pulse.recent_pulse.length > 0) {
      if (pulseTilesEl) {
        pulseTilesEl.style.display = 'flex';
        pulseTilesEl.innerHTML = '';
        data.pulse.recent_pulse.forEach(function(p) {
          var tile = document.createElement('div');
          tile.className = 'hub-pulse-tile w-20 shrink-0 p-2 space-y-1 cursor-pointer hover:border-amber-500/40 transition active:scale-95';
          tile.onclick = function() { openPlacePage(p.area); };
          tile.innerHTML =
            '<div class="w-full aspect-square overflow-hidden bg-black">' +
              '<img src="' + escapeHtml(p.main_img || '') + '" class="w-full h-full object-cover">' +
            '</div>' +
            '<p class="text-[10px] font-bold text-white truncate">' + escapeHtml(p.area) + '</p>' +
            '<p class="font-mono-tag text-[8px] text-zinc-500">' + escapeHtml(p.timeAgo) + '</p>';
          pulseTilesEl.appendChild(tile);
        });

        var pulseActionTile = document.createElement('div');
        pulseActionTile.className = 'w-20 shrink-0 border border-amber-500/40 bg-amber-500/10 flex flex-col items-center justify-center text-center cursor-pointer hover:bg-amber-500/20 active:scale-95 transition p-2';
        pulseActionTile.onclick = function() { openLivePulse(campusName); };
        pulseActionTile.innerHTML = '<span class="text-amber-400 text-xs font-bold font-mono-tag">OPEN</span><span class="text-[9px] text-amber-300 font-mono-tag font-bold">PULSE →</span>';
        pulseTilesEl.appendChild(pulseActionTile);
      }
    } else {
      if (pulseTilesEl) {
        pulseTilesEl.style.display = 'none';
        pulseTilesEl.innerHTML = '';
      }
    }

    if (areasListEl) {
      if (Array.isArray(data.areas) && data.areas.length > 0) {
        areasListEl.innerHTML = '';
        data.areas.forEach(function(a) {
          var aRow = document.createElement('div');
          aRow.className = 'hub-area-row p-2.5 flex items-center justify-between gap-2 cursor-pointer hover:border-amber-500/30 transition active:scale-95';
          aRow.onclick = function() { openPlacePage(a.name); };
          aRow.innerHTML =
            '<span class="text-xs font-semibold text-white min-w-0 truncate">' + escapeHtml(a.name) + '</span>' +
            '<span class="font-mono-tag text-[9px] text-zinc-400 shrink-0">' + a.momentsCount + ' Moments</span>';
          areasListEl.appendChild(aRow);
        });
      } else {
        areasListEl.innerHTML = '<div class="hub-card-muted">No areas tagged yet.</div>';
      }
    }

    if (momentsEl) {
      if (Array.isArray(data.moments) && data.moments.length > 0) {
        if (momentsEl.dataset) momentsEl.dataset.empty = '0';
        renderCommunityCards(data.moments, momentsEl);
      } else {
        if (momentsEl.dataset) momentsEl.dataset.empty = '1';
        var curCommId = (data.campus && data.campus.id) ? data.campus.id : '';
        var curCommName = (data.campus && data.campus.name) ? data.campus.name : campusName;
        renderCampusEmptyMomentsState(momentsEl, _isCommunityMomentEligible(data.campus), curCommId, curCommName);
      }
    }

    if (memoriesGridEl) {
      var rawMemories = Array.isArray(data.collective_memories) ? data.collective_memories : [];
      var validMemories = rawMemories.filter(function(m) {
        if (!m || !m.id) return false;
        var isDemo = (m.id === 'mem_1' || m.id === 'mem_2' || m.id === 'mem_3') ||
                     (m.cover_img && m.cover_img.indexOf('unsplash.com') !== -1 && (m.title === 'Campus Welcome & Orientation' || m.title === 'Late Night Architecture Crunch' || m.title === 'Weekend Sunset Street Run'));
        return !isDemo;
      });

      if (validMemories.length > 0) {
        memoriesGridEl.innerHTML = validMemories.map(function(m) {
          var attendeeCount = m.checked_in_count || m.moments_count || 0;
          var attendeeTxt = attendeeCount > 0 ? (attendeeCount + ' moment' + (attendeeCount === 1 ? '' : 's') + ' captured') : 'Archived memory';
          return '<div onclick="openCollectiveMemoryPage(\'' + jsAttr(m.id || '') + '\')" class="campus-surface-card p-2.5 hover:border-amber-500/40 space-y-2 cursor-pointer transition active:scale-95 group">' +
            '<div class="w-full aspect-[4/3] rounded-xl overflow-hidden bg-black">' +
              '<img src="' + (m.cover_img || m.cover_image || '') + '" class="w-full h-full object-cover group-hover:scale-105 transition-transform">' +
            '</div>' +
            '<p class="text-xs font-semibold text-white truncate group-hover:text-amber-400 transition-colors">' + escapeHtml(m.title) + '</p>' +
            '<p class="text-[10px] text-zinc-400">' + attendeeTxt + '</p>' +
          '</div>';
        }).join('');
      } else {
        memoriesGridEl.innerHTML = '<p class="col-span-2 hub-card-muted">No collective memories published yet.</p>';
      }
    }

    var peopleSectionEl = document.getElementById('campusPagePeopleSection');
    if (peopleSectionEl) {
      peopleSectionEl.style.display = (Array.isArray(data.people) && data.people.length > 0) ? 'block' : 'none';
    }
    if (peopleListEl && Array.isArray(data.people)) {
      peopleListEl.innerHTML = data.people.map(function(u) {
        return '<div class="flex items-center justify-between gap-2 py-2 border-b border-zinc-900/80">' +
          '<div class="flex items-center gap-2.5 min-w-0 cursor-pointer" onclick="openUserProfile(\'' + u.id + '\')">' +
            '<div class="w-7 h-7 rounded-full bg-zinc-900 border border-white/10 flex items-center justify-center text-[9px] font-bold text-amber-400 font-mono-tag shrink-0">' + escapeHtml(u.avatar_letter || 'K') + '</div>' +
            '<span class="text-xs font-semibold text-white truncate">@' + escapeHtml(u.handle || 'user') + '</span>' +
          '</div>' +
          '<button onclick="handlePeerProfileConnect(event, \'' + u.id + '\')" class="shrink-0 font-mono-tag text-[9px] text-amber-400 bg-amber-500/10 border border-amber-500/30 px-2.5 py-1 rounded-full cursor-pointer active:scale-95">Connect</button>' +
        '</div>';
      }).join('');
    }
  } else {
    // 403 or restricted community view
    var isRestricted = Boolean(
      (data && (data.code === 'COMMUNITY_RESTRICTED' || data._status === 403)) ||
      (data && data.error && data.error.toLowerCase().indexOf('membership required') !== -1)
    );
    if (isRestricted) {
      if (tabBarEl) tabBarEl.style.display = 'none';
      _setCampusHubCleanStage(false);
      var panelMoments = document.getElementById('campusPanelMoments');
      var panelPulse = document.getElementById('campusPanelPulse');
      var panelMemories = document.getElementById('campusPanelMemories');
      if (panelMoments) panelMoments.style.display = 'none';
      if (panelPulse) panelPulse.style.display = 'none';
      if (panelMemories) panelMemories.style.display = 'none';
      if (restrictedEl) restrictedEl.style.display = 'block';

      var restrictedCommId = (data && data.community_id) ? data.community_id : targetParam;
      var restrictedCommName = (data && data.community_name) ? data.community_name : targetParam;
      state.activeCommunityId = restrictedCommId;
      state.activeCommunity = restrictedCommName;
      if (titleEl) titleEl.textContent = restrictedCommName;
      if (nameEl) {
        nameEl.textContent = restrictedCommName;
        nameEl.dataset.communityId = restrictedCommId;
      }

      var creatorControls = document.getElementById('campusPageCreatorControls');
      if (creatorControls) creatorControls.style.display = 'none';
      var contextCard = document.getElementById('campusPageConnectionCard');
      if (contextCard) contextCard.style.display = 'none';
      var shareBtn = document.getElementById('campusShareMomentBtn');
      if (shareBtn) shareBtn.style.display = 'none';
      var toolbarActionEl = document.getElementById('campusMomentsToolbarAction');
      var hubContentLeave = document.getElementById('campusHubContent');
      if (hubContentLeave && hubContentLeave.classList && typeof hubContentLeave.classList.add === 'function') hubContentLeave.classList.add('hub-clean-stage');
      var toolbarLeaveEl = document.getElementById('campusMomentsToolbar');
      if (toolbarLeaveEl) toolbarLeaveEl.style.display = isMomentsEmpty ? 'none' : 'flex';
      if (toolbarActionEl) toolbarActionEl.style.display = 'none';
      var nonMemberNotice = document.getElementById('campusNonMemberNotice');
      if (nonMemberNotice) nonMemberNotice.style.display = 'none';

      var hasPending = Boolean(data && (data.has_pending_request || data.join_request_status === 'pending'));
      if (joinBtn) {
        joinBtn.style.display = '';
        if (hasPending) {
          joinBtn.textContent = '[ REQUEST PENDING ]';
          joinBtn.className = 'campus-join-btn is-pending';
          joinBtn.disabled = true;
          joinBtn.onclick = null;
        } else {
          joinBtn.textContent = '[ REQUEST TO JOIN ]';
          joinBtn.className = 'campus-join-btn is-primary';
          joinBtn.disabled = false;
          joinBtn.onclick = function() { submitCommunityJoinRequest(restrictedCommId); };
        }
      }
    } else {
      state.activeCommunityData = null;
      _resetCampusHubDynamicState(false);
      if (momentsEl) {
        momentsEl.innerHTML = '<div class="py-6 text-center text-xs text-zinc-500 font-mono-tag">Unable to load community content. Please try again.</div>';
      }
    }
  }
}
window.openCampusPage = openCampusPage;

function openCommunityMomentCapture(commId, commName) {
  var cName = commName || state.activeCommunity || (state.currentUser ? state.currentUser.campus : 'North City University');
  state.activeCommunity = cName;
  state.selectedReviewCommunity = cName;
  if (commId) state.activeCommunityId = commId;
  if (typeof playTactileFeedback === 'function') playTactileFeedback('tap');
  openCameraStudio('community', commId);
}
window.openCommunityMomentCapture = openCommunityMomentCapture;


async function openCreatorOperationsModal(commId) {
  var modal = document.getElementById('creatorOperationsModal');
  if (modal) modal.style.display = 'flex';

  var targetId = commId || state.activeCommunityId || '';
  state.opsActiveCommunityId = targetId;

  var scopedContainer = document.getElementById('opsScopedCommunityContainer');
  var scopedCard = document.getElementById('opsScopedCommunityCard');
  var titleEl = document.getElementById('opsModalTitle');
  var subheadEl = document.getElementById('opsModalSubhead');
  var commsListEl = document.getElementById('opsCommunitiesList');

  if (targetId) {
    if (subheadEl) subheadEl.textContent = 'OWNER CONTROLS';
    if (titleEl) titleEl.textContent = 'Community Controls';
    if (scopedContainer) scopedContainer.style.display = 'block';
    if (typeof switchOpsTab === 'function') switchOpsTab('overview');
    if (scopedCard) {
      scopedCard.innerHTML = '<div class="text-xs text-zinc-400 font-mono-tag p-2">Loading owner controls...</div>';
    }

    var scopedRes = await apiRequest('/api/community/manage?community_id=' + encodeURIComponent(targetId));
    if (scopedRes && scopedRes.success && scopedRes.community) {
      var comm = scopedRes.community;
      if (titleEl) titleEl.textContent = comm.name || 'Community Controls';

      // Prepopulate Settings inputs
      var nameEl = document.getElementById('opsSettingName');
      var descEl = document.getElementById('opsSettingDesc');
      var iconEl = document.getElementById('opsSettingIcon');
      var visEl = document.getElementById('opsSettingVisibility');
      if (nameEl) nameEl.value = comm.name || '';
      if (descEl) descEl.value = comm.description || '';
      if (iconEl) iconEl.value = comm.icon || '📍';
      if (visEl) visEl.value = (comm.visibility || 'public').toLowerCase();

      // Populate Overview card with real DB metrics
      if (scopedCard) {
        var modsHtml = (comm.moderators && comm.moderators.length > 0)
          ? comm.moderators.map(function(m) {
              return '<span class="px-2 py-0.5 rounded bg-zinc-800 text-amber-400 text-[10px] font-mono-tag">@' + escapeHtml(m.handle || 'mod') + '</span>';
            }).join(' ')
          : '<span class="text-zinc-500 text-[10px] font-mono-tag">No active moderators</span>';

        scopedCard.innerHTML =
          '<div class="flex items-center justify-between pb-2 border-b border-white/[.04]">' +
            '<div class="flex items-center gap-2">' +
              '<span class="text-lg">' + (comm.icon || '📍') + '</span>' +
              '<div>' +
                '<span class="text-white font-bold text-xs block">' + escapeHtml(comm.name) + '</span>' +
                '<span class="text-[9px] font-mono-tag text-zinc-500 uppercase">' + escapeHtml(comm.type || 'COMMUNITY') + ' · ' + escapeHtml(comm.visibility || 'PUBLIC') + '</span>' +
              '</div>' +
            '</div>' +
            '<span class="text-[9px] font-mono-tag text-amber-400 font-bold uppercase px-2 py-0.5 rounded bg-amber-500/10 border border-amber-500/30">OWNER</span>' +
          '</div>' +
          '<div class="grid grid-cols-2 gap-2 pt-1 text-[11px] font-mono-tag">' +
            '<div class="bg-zinc-950 p-2 rounded-xl border border-white/[.04]">' +
              '<span class="text-zinc-500 block text-[9px] uppercase">Active Members</span>' +
              '<span class="text-white font-bold text-xs">' + (comm.members_count || 0) + '</span>' +
            '</div>' +
            '<div class="bg-zinc-950 p-2 rounded-xl border border-white/[.04]">' +
              '<span class="text-zinc-500 block text-[9px] uppercase">Pending Reports</span>' +
              '<span class="' + (comm.pending_reports_count > 0 ? 'text-amber-400' : 'text-zinc-400') + ' font-bold text-xs">' + (comm.pending_reports_count || 0) + '</span>' +
            '</div>' +
            '<div class="bg-zinc-950 p-2 rounded-xl border border-white/[.04]">' +
              '<span class="text-zinc-500 block text-[9px] uppercase">Join Requests</span>' +
              '<span class="' + (comm.pending_join_requests_count > 0 ? 'text-amber-400' : 'text-zinc-400') + ' font-bold text-xs">' + (comm.pending_join_requests_count || 0) + '</span>' +
            '</div>' +
            '<div class="bg-zinc-950 p-2 rounded-xl border border-white/[.04]">' +
              '<span class="text-zinc-500 block text-[9px] uppercase">Recent Moments (7d)</span>' +
              '<span class="text-white font-bold text-xs">' + (comm.recent_moments_count || 0) + '</span>' +
            '</div>' +
          '</div>' +
          '<div class="pt-1.5 space-y-1">' +
            '<span class="text-[9px] font-mono-tag text-zinc-500 uppercase block font-bold">Appointed Moderators</span>' +
            '<div class="flex flex-wrap gap-1">' + modsHtml + '</div>' +
          '</div>';
      }

      // Load members, join requests, and invites lists
      loadOpsMembers(targetId);
      loadOpsJoinRequests(targetId);
      loadOpsInvites(targetId);
    } else {
      if (scopedCard) {
        scopedCard.innerHTML = '<div class="text-xs text-rose-400 font-mono-tag p-2">' + (scopedRes ? escapeHtml(scopedRes.error || 'Failed to load community details') : 'Failed to load community details') + '</div>';
      }
    }
  } else {
    if (scopedContainer) scopedContainer.style.display = 'none';
  }

  // Also load list of all managed communities
  var res = await apiRequest('/api/community/manage');
  if (res && res.success && res.operations) {
    var op = res.operations;
    if (commsListEl) {
      if (Array.isArray(op.communities) && op.communities.length > 0) {
        commsListEl.innerHTML = op.communities.map(function(c) {
          return '<div class="p-2.5 rounded-xl bg-zinc-900 border border-white/[.04] flex items-center justify-between text-xs">' +
            '<div class="flex items-center gap-2">' +
              '<span class="text-sm">' + (c.icon || '📍') + '</span>' +
              '<div>' +
                '<span class="text-white font-bold block">' + escapeHtml(c.name) + '</span>' +
                '<span class="text-[9px] font-mono-tag text-zinc-500">' + escapeHtml(c.city || 'Campus') + '</span>' +
              '</div>' +
            '</div>' +
            '<span class="text-[9px] font-mono-tag text-amber-400 font-bold uppercase px-2 py-0.5 rounded bg-amber-500/10 border border-amber-500/30">' + escapeHtml(c.user_role || 'ADMIN') + '</span>' +
          '</div>';
        }).join('');
      } else {
        commsListEl.innerHTML = '<div class="p-2.5 rounded-xl bg-zinc-900 text-xs text-zinc-500 font-mono-tag">No managed communities yet.</div>';
      }
    }
  }
}
window.openCreatorOperationsModal = openCreatorOperationsModal;
window.openCommunityOwnerModal = openCreatorOperationsModal;

function closeCreatorOperationsModal() {
  var modal = document.getElementById('creatorOperationsModal');
  if (modal) modal.style.display = 'none';
}
window.closeCreatorOperationsModal = closeCreatorOperationsModal;

function switchOpsTab(tabName) {
  var tabs = ['overview', 'settings', 'members', 'ownership'];
  tabs.forEach(function(t) {
    var btn = document.getElementById('opsTabBtn' + t.charAt(0).toUpperCase() + t.slice(1));
    var panel = document.getElementById('opsTabPanel' + t.charAt(0).toUpperCase() + t.slice(1));
    if (btn) {
      if (t === tabName) {
        btn.className = 'flex-1 py-1.5 rounded-xl font-bold uppercase text-center bg-amber-500 text-black shadow transition-all cursor-pointer';
      } else {
        btn.className = 'flex-1 py-1.5 rounded-xl font-bold uppercase text-center text-zinc-400 hover:text-white transition-all cursor-pointer';
      }
    }
    if (panel) {
      panel.style.display = (t === tabName) ? 'block' : 'none';
    }
  });
}
window.switchOpsTab = switchOpsTab;

function switchOpsMemberSubtab(subtab) {
  var listPanel = document.getElementById('opsMembersListContainer');
  var reqsPanel = document.getElementById('opsJoinReqsListContainer');
  var invitesPanel = document.getElementById('opsInvitesListContainer');
  var listBtn = document.getElementById('opsMemberSubtabList');
  var reqsBtn = document.getElementById('opsMemberSubtabReqs');
  var invitesBtn = document.getElementById('opsMemberSubtabInvites');

  if (listPanel) listPanel.style.display = (subtab === 'list') ? 'block' : 'none';
  if (reqsPanel) reqsPanel.style.display = (subtab === 'reqs') ? 'block' : 'none';
  if (invitesPanel) invitesPanel.style.display = (subtab === 'invites') ? 'block' : 'none';

  if (listBtn) listBtn.className = (subtab === 'list') ? 'px-2 py-0.5 rounded bg-zinc-800 text-amber-400 font-bold cursor-pointer' : 'px-2 py-0.5 rounded bg-zinc-900 text-zinc-400 font-bold hover:text-white cursor-pointer';
  if (reqsBtn) reqsBtn.className = (subtab === 'reqs') ? 'px-2 py-0.5 rounded bg-zinc-800 text-amber-400 font-bold cursor-pointer' : 'px-2 py-0.5 rounded bg-zinc-900 text-zinc-400 font-bold hover:text-white cursor-pointer';
  if (invitesBtn) invitesBtn.className = (subtab === 'invites') ? 'px-2 py-0.5 rounded bg-zinc-800 text-amber-400 font-bold cursor-pointer' : 'px-2 py-0.5 rounded bg-zinc-900 text-zinc-400 font-bold hover:text-white cursor-pointer';

  var commId = state.opsActiveCommunityId || state.activeCommunityId;
  if (subtab === 'invites' && commId) {
    loadOpsInvites(commId);
  }
}
window.switchOpsMemberSubtab = switchOpsMemberSubtab;

async function submitCommunitySettings() {
  var commId = state.opsActiveCommunityId || state.activeCommunityId;
  if (!commId) {
    showToast('No active community');
    return;
  }
  var nameEl = document.getElementById('opsSettingName');
  var descEl = document.getElementById('opsSettingDesc');
  var iconEl = document.getElementById('opsSettingIcon');
  var visEl = document.getElementById('opsSettingVisibility');
  var btn = document.getElementById('opsSaveSettingsBtn');

  var payload = {
    community_id: commId,
    name: nameEl ? nameEl.value.trim() : '',
    description: descEl ? descEl.value.trim() : '',
    icon: iconEl ? iconEl.value.trim() : '📍',
    visibility: visEl ? visEl.value : 'public'
  };

  if (payload.name.length < 2) {
    showToast('Name must be at least 2 characters');
    return;
  }

  if (btn) { btn.disabled = true; btn.textContent = 'Saving...'; }
  var res = await apiRequest('/api/community/settings', {
    method: 'POST',
    body: JSON.stringify(payload)
  });
  if (btn) { btn.disabled = false; btn.textContent = 'Save Settings'; }

  if (res && res.success) {
    showToast('Settings updated ✓');
    if (typeof openCampusPage === 'function') {
      await openCampusPage(commId);
    }
  } else {
    showToast(res && res.error ? res.error : 'Failed to update settings');
  }
}
window.submitCommunitySettings = submitCommunitySettings;

async function loadOpsMembers(commId) {
  var container = document.getElementById('opsMembersListContainer');
  if (!container) return;
  container.innerHTML = '<div class="p-3 text-center text-zinc-500 text-[10px]">Loading members...</div>';
  var res = await apiRequest('/api/community/members?community_id=' + encodeURIComponent(commId));
  if (res && res.success && Array.isArray(res.members)) {
    if (res.members.length === 0) {
      container.innerHTML = '<div class="p-3 text-center text-zinc-500 text-[10px]">No members found.</div>';
      return;
    }
    var currentUserId = state.currentUser ? state.currentUser.id : '';
    container.innerHTML = res.members.map(function(m) {
      var isSelf = (m.user_id === currentUserId);
      var isOwner = (m.role === 'owner' || m.role === 'creator');
      var isMod = (m.role === 'moderator');
      var roleBadge = isOwner ? '<span class="px-1.5 py-0.5 rounded bg-amber-500/20 text-amber-400 text-[8px] font-bold">OWNER</span>'
        : (isMod ? '<span class="px-1.5 py-0.5 rounded bg-sky-500/20 text-sky-400 text-[8px] font-bold">MOD</span>'
        : '<span class="px-1.5 py-0.5 rounded bg-zinc-800 text-zinc-400 text-[8px]">MEMBER</span>');

      var actionsHtml = '';
      if (!isSelf && !isOwner) {
        var modToggleBtn = isMod
          ? '<button onclick="toggleCommunityMemberRole(\'' + jsAttr(m.user_id) + '\', \'member\')" class="px-1.5 py-1 rounded bg-zinc-800 text-zinc-300 hover:text-white text-[9px] cursor-pointer">Demote</button>'
          : '<button onclick="toggleCommunityMemberRole(\'' + jsAttr(m.user_id) + '\', \'moderator\')" class="px-1.5 py-1 rounded bg-amber-500/10 text-amber-400 hover:bg-amber-500/20 text-[9px] cursor-pointer">Promote Mod</button>';
        var removeBtn = '<button onclick="removeCommunityMember(\'' + jsAttr(m.user_id) + '\', \'' + jsAttr(m.handle || 'member') + '\')" class="px-1.5 py-1 rounded bg-rose-500/10 text-rose-400 hover:bg-rose-500/20 text-[9px] cursor-pointer">Remove</button>';
        actionsHtml = '<div class="flex items-center gap-1">' + modToggleBtn + removeBtn + '</div>';
      }

      return '<div class="p-2 rounded-xl bg-zinc-900 border border-white/[.04] flex items-center justify-between text-xs">' +
        '<div class="flex items-center gap-2 min-w-0">' +
          '<div class="w-6 h-6 rounded-full bg-zinc-800 flex items-center justify-center text-[10px] text-zinc-300 font-bold shrink-0">' + escapeHtml(m.avatar_letter || (m.handle ? m.handle[0].toUpperCase() : 'U')) + '</div>' +
          '<div class="min-w-0 truncate">' +
            '<div class="flex items-center gap-1.5">' +
              '<span class="text-white font-bold text-[11px] truncate">@' + escapeHtml(m.handle || 'user') + '</span>' +
              roleBadge +
            '</div>' +
          '</div>' +
        '</div>' +
        actionsHtml +
      '</div>';
    }).join('');
  } else {
    container.innerHTML = '<div class="p-3 text-center text-rose-400 text-[10px]">' + (res && res.error ? escapeHtml(res.error) : 'Failed to load members') + '</div>';
  }
}
window.loadOpsMembers = loadOpsMembers;

async function loadOpsJoinRequests(commId) {
  var container = document.getElementById('opsJoinReqsListContainer');
  var badge = document.getElementById('opsJoinReqsBadge');
  if (!container) return;
  var res = await apiRequest('/api/community/join-requests?community_id=' + encodeURIComponent(commId));
  if (res && res.success && Array.isArray(res.requests)) {
    if (badge) badge.textContent = res.requests.length;
    if (res.requests.length === 0) {
      container.innerHTML = '<div class="p-3 text-center text-zinc-500 text-[10px]">No pending join requests.</div>';
      return;
    }
    container.innerHTML = res.requests.map(function(r) {
      return '<div class="p-2 rounded-xl bg-zinc-900 border border-white/[.04] flex items-center justify-between text-xs">' +
        '<div class="flex items-center gap-2 min-w-0">' +
          '<div class="w-6 h-6 rounded-full bg-zinc-800 flex items-center justify-center text-[10px] text-zinc-300 font-bold shrink-0">' + escapeHtml(r.avatar_letter || (r.handle ? r.handle[0].toUpperCase() : 'U')) + '</div>' +
          '<div class="min-w-0 truncate">' +
            '<span class="text-white font-bold text-[11px] truncate block">@' + escapeHtml(r.handle || 'user') + '</span>' +
            '<span class="text-[8px] text-zinc-500 font-mono-tag">Requested join</span>' +
          '</div>' +
        '</div>' +
        '<div class="flex items-center gap-1">' +
          '<button onclick="reviewCommunityJoinRequest(\'' + jsAttr(r.id) + '\', \'approve\')" class="px-2 py-1 rounded bg-emerald-500/10 border border-emerald-500/30 text-emerald-400 hover:bg-emerald-500/20 text-[9px] font-bold cursor-pointer">Approve</button>' +
          '<button onclick="reviewCommunityJoinRequest(\'' + jsAttr(r.id) + '\', \'reject\')" class="px-2 py-1 rounded bg-rose-500/10 border border-rose-500/30 text-rose-400 hover:bg-rose-500/20 text-[9px] font-bold cursor-pointer">Reject</button>' +
        '</div>' +
      '</div>';
    }).join('');
  } else {
    if (badge) badge.textContent = '0';
    container.innerHTML = '<div class="p-3 text-center text-zinc-500 text-[10px]">No pending requests.</div>';
  }
}
window.loadOpsJoinRequests = loadOpsJoinRequests;

async function toggleCommunityMemberRole(userId, newRole) {
  var commId = state.opsActiveCommunityId || state.activeCommunityId;
  if (!commId || !userId) return;
  var res = await apiRequest('/api/community/members/role', {
    method: 'POST',
    body: JSON.stringify({ community_id: commId, target_user_id: userId, role: newRole })
  });
  if (res && res.success) {
    showToast('Role updated to ' + newRole + ' ✓');
    await loadOpsMembers(commId);
  } else {
    showToast(res && res.error ? res.error : 'Failed to update role');
  }
}
window.toggleCommunityMemberRole = toggleCommunityMemberRole;

async function removeCommunityMember(userId, handle) {
  var commId = state.opsActiveCommunityId || state.activeCommunityId;
  if (!commId || !userId) return;
  if (!confirm('Are you sure you want to remove @' + handle + ' from this community?')) return;
  var res = await apiRequest('/api/community/members/remove', {
    method: 'POST',
    body: JSON.stringify({ community_id: commId, target_user_id: userId, reason: 'Removed by moderator/owner' })
  });
  if (res && res.success) {
    showToast('Member removed ✓');
    await loadOpsMembers(commId);
  } else {
    showToast(res && res.error ? res.error : 'Failed to remove member');
  }
}
window.removeCommunityMember = removeCommunityMember;

async function reviewCommunityJoinRequest(reqId, action) {
  var commId = state.opsActiveCommunityId || state.activeCommunityId;
  if (!commId || !reqId) return;
  var res = await apiRequest('/api/community/join-requests/review', {
    method: 'POST',
    body: JSON.stringify({ community_id: commId, request_id: reqId, action: action })
  });
  if (res && res.success) {
    showToast('Request ' + action + 'd ✓');
    await loadOpsJoinRequests(commId);
    await loadOpsMembers(commId);
  } else {
    showToast(res && res.error ? res.error : 'Failed to review request');
  }
}
window.reviewCommunityJoinRequest = reviewCommunityJoinRequest;

async function loadOpsInvites(commId) {
  var container = document.getElementById('opsInvitesItemsContainer');
  var badge = document.getElementById('opsInvitesBadge');
  if (!container) return;
  var res = await apiRequest('/api/community/invites?community_id=' + encodeURIComponent(commId));
  if (res && res.success && Array.isArray(res.invites)) {
    var activeCount = res.invites.filter(function(i) { return i.status === 'active'; }).length;
    if (badge) badge.textContent = activeCount;
    if (res.invites.length === 0) {
      container.innerHTML = '<div class="p-3 text-center text-zinc-500 text-[10px]">No invitations created yet.</div>';
      return;
    }
    container.innerHTML = res.invites.map(function(inv) {
      var statusColor = (inv.status === 'active') ? 'bg-emerald-500/10 border-emerald-500/30 text-emerald-400' :
                        (inv.status === 'revoked') ? 'bg-rose-500/10 border-rose-500/30 text-rose-400' :
                        (inv.status === 'exhausted') ? 'bg-amber-500/10 border-amber-500/30 text-amber-400' :
                        'bg-zinc-800 text-zinc-500 border-zinc-700';
      var statusBadge = '<span class="px-1.5 py-0.5 rounded text-[8px] font-bold uppercase border ' + statusColor + '">' + escapeHtml(inv.status) + '</span>';
      var copyUrl = inv.full_invite_url || (window.location.origin + '/invite/' + inv.invite_code);
      var actionsHtml = '';
      if (inv.status === 'active') {
        actionsHtml = '<div class="flex items-center gap-1.5">' +
          '<button onclick="copyInviteUrlText(\'' + jsAttr(copyUrl) + '\')" class="px-2 py-1 rounded bg-amber-500/10 text-amber-400 hover:bg-amber-500/20 text-[9px] font-bold cursor-pointer">Copy Link</button>' +
          '<button onclick="submitRevokeCommunityInvite(\'' + jsAttr(inv.id) + '\', \'' + jsAttr(inv.invite_code) + '\')" class="px-2 py-1 rounded bg-rose-500/10 text-rose-400 hover:bg-rose-500/20 text-[9px] font-bold cursor-pointer">Revoke</button>' +
        '</div>';
      } else {
        actionsHtml = '<span class="text-[9px] text-zinc-500 font-mono-tag">Inactive</span>';
      }

      var usesText = (inv.accepted_count || 0) + ' / ' + inv.max_uses + ' uses';
      var expiryText = inv.expires_at ? ('Expires ' + formatTimeAgoClean(inv.expires_at)) : 'No expiry';

      return '<div class="p-2.5 rounded-xl bg-zinc-900 border border-white/[.04] flex items-center justify-between text-xs">' +
        '<div class="min-w-0 space-y-0.5">' +
          '<div class="flex items-center gap-2">' +
            '<span class="font-mono text-white font-bold text-[11px] tracking-wider">' + escapeHtml(inv.invite_code) + '</span>' +
            statusBadge +
          '</div>' +
          '<div class="flex items-center gap-2 text-[8px] text-zinc-400 font-mono-tag">' +
            '<span>' + escapeHtml(usesText) + '</span>' +
            '<span>•</span>' +
            '<span>' + escapeHtml(expiryText) + '</span>' +
          '</div>' +
        '</div>' +
        actionsHtml +
      '</div>';
    }).join('');
  } else {
    if (badge) badge.textContent = '0';
    container.innerHTML = '<div class="p-3 text-center text-rose-400 text-[10px]">' + (res && res.error ? escapeHtml(res.error) : 'Failed to load invitations') + '</div>';
  }
}
window.loadOpsInvites = loadOpsInvites;

function copyInviteUrlText(url) {
  if (!url) return;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(url).then(function() {
      showToast('Invite link copied to clipboard ✓');
    }).catch(function() {
      showToast('Copied: ' + url);
    });
  } else {
    showToast('Copied: ' + url);
  }
}
window.copyInviteUrlText = copyInviteUrlText;

function copyOpsGeneratedInviteUrl() {
  var urlInput = document.getElementById('opsGeneratedInviteUrl');
  if (urlInput && urlInput.value) {
    copyInviteUrlText(urlInput.value);
  }
}
window.copyOpsGeneratedInviteUrl = copyOpsGeneratedInviteUrl;

async function submitCreateCommunityInvite() {
  var commId = state.opsActiveCommunityId || state.activeCommunityId;
  if (!commId) {
    showToast('Community not found');
    return;
  }
  var maxUsesEl = document.getElementById('opsInviteMaxUses');
  var expiryEl = document.getElementById('opsInviteExpiry');
  var userEl = document.getElementById('opsInviteUsername');

  var maxUses = maxUsesEl ? parseInt(maxUsesEl.value, 10) : 1;
  var expiresInDays = expiryEl ? parseInt(expiryEl.value, 10) : 7;
  var targetUsername = userEl ? userEl.value.trim().replace(/^@/, '') : '';

  var payload = {
    community_id: commId,
    max_uses: maxUses,
    expires_in_days: expiresInDays
  };
  if (targetUsername) {
    payload.target_handle = targetUsername;
  }

  var res = await apiRequest('/api/invite/create', {
    method: 'POST',
    body: JSON.stringify(payload)
  });

  if (res && res.success && res.invite_code) {
    showToast('Invite created ✓');
    var box = document.getElementById('opsGeneratedInviteBox');
    var codeEl = document.getElementById('opsGeneratedInviteCode');
    var urlEl = document.getElementById('opsGeneratedInviteUrl');
    if (box) box.style.display = 'block';
    if (codeEl) codeEl.textContent = res.invite_code;
    var fullUrl = res.full_invite_url || (window.location.origin + '/invite/' + res.invite_code);
    if (urlEl) urlEl.value = fullUrl;
    if (userEl) userEl.value = '';
    await loadOpsInvites(commId);
  } else {
    var errMsg = (res && res.error) ? res.error : 'Failed to create invite';
    showToast(errMsg);
  }
}
window.submitCreateCommunityInvite = submitCreateCommunityInvite;

async function submitRevokeCommunityInvite(inviteId, inviteCode) {
  var commId = state.opsActiveCommunityId || state.activeCommunityId;
  if (!commId || (!inviteId && !inviteCode)) return;
  if (!confirm('Revoke this invite? It will immediately stop working.')) return;

  var res = await apiRequest('/api/community/invites/revoke', {
    method: 'POST',
    body: JSON.stringify({ community_id: commId, invite_code: inviteCode || inviteId })
  });

  if (res && res.success) {
    showToast('Invite revoked ✓');
    await loadOpsInvites(commId);
  } else {
    showToast(res && res.error ? res.error : 'Failed to revoke invite');
  }
}
window.submitRevokeCommunityInvite = submitRevokeCommunityInvite;

async function checkIncomingInviteUrl() {
  var inviteCode = '';
  try {
    var path = window.location.pathname || '';
    var match = path.match(/^\/(?:invite|i)\/([^/?#]+)/);
    if (match && match[1]) {
      inviteCode = decodeURIComponent(match[1]).trim();
    }
    if (!inviteCode && window.location.search) {
      var params = new URLSearchParams(window.location.search);
      inviteCode = (params.get('invite') || params.get('code') || '').trim();
    }
  } catch (e) {}

  if (!inviteCode) {
    try {
      inviteCode = (sessionStorage && sessionStorage.getItem('kandid_pending_invite_code')) || '';
    } catch (e) {}
  }

  if (!inviteCode) return;

  try {
    if (sessionStorage) sessionStorage.setItem('kandid_pending_invite_code', inviteCode);
  } catch (e) {}
  state.activeCommunityInviteCode = inviteCode;

  try {
    if (window.history && window.history.replaceState && (window.location.pathname.startsWith('/invite/') || window.location.pathname.startsWith('/i/') || window.location.search.includes('invite='))) {
      var _preservedHistoryState = (window.history.state && window.history.state.__kandidNav) ? window.history.state : {};
      window.history.replaceState(_preservedHistoryState, document.title, window.location.pathname.replace(/^\/(?:invite|i)\/[^/?#]+/, '/') || '/');
    }
  } catch (e) {}

  try {
    var preview = await apiRequest('/api/invite/preview?code=' + encodeURIComponent(inviteCode));
    if (preview && preview.success && preview.is_valid && preview.community) {
      var comm = preview.community;
      if (!state.currentUser) {
        showToast('Invite link valid! Please sign in or register to join ' + (comm.name || 'this community') + '.');
        var obFlow = document.getElementById('onboardingFlow');
        if (obFlow) {
          obFlow.style.display = 'flex';
          if (typeof switchScreen === 'function') switchScreen('entry');
        }
      } else {
        showToast('Viewing invite for ' + (comm.name || 'community') + '...');
        if (typeof openCampusPage === 'function') {
          await openCampusPage(comm.id);
        }
      }
    } else if (preview && preview.error) {
      showToast('Invitation notice: ' + preview.error);
    }
  } catch (err) {
    console.error('Invite preview check error', err);
  }
}
window.checkIncomingInviteUrl = checkIncomingInviteUrl;

async function submitTransferOwnership() {
  var commId = state.opsActiveCommunityId || state.activeCommunityId;
  var targetEl = document.getElementById('opsTransferTarget');
  var confirmEl = document.getElementById('opsTransferConfirm');
  var target = targetEl ? targetEl.value.trim() : '';
  var confirmStr = confirmEl ? confirmEl.value.trim().toUpperCase() : '';

  if (!commId || !target) {
    showToast('Please enter target user ID or handle');
    return;
  }
  if (confirmStr !== 'TRANSFER') {
    showToast('Type "TRANSFER" to confirm');
    return;
  }

  var res = await apiRequest('/api/community/transfer-ownership', {
    method: 'POST',
    body: JSON.stringify({ community_id: commId, new_owner_user_id: target, confirmation: confirmStr })
  });
  if (res && res.success) {
    showToast('Ownership transferred ✓');
    closeCreatorOperationsModal();
    if (typeof openCampusPage === 'function') {
      await openCampusPage(commId);
    }
  } else {
    showToast(res && res.error ? res.error : 'Failed to transfer ownership');
  }
}
window.submitTransferOwnership = submitTransferOwnership;

async function submitCloseCommunity() {
  var commId = state.opsActiveCommunityId || state.activeCommunityId;
  var confirmEl = document.getElementById('opsCloseConfirm');
  var confirmStr = confirmEl ? confirmEl.value.trim().toUpperCase() : '';

  if (!commId) {
    showToast('No active community');
    return;
  }
  if (confirmStr !== 'CLOSE') {
    showToast('Type "CLOSE" to confirm');
    return;
  }

  var res = await apiRequest('/api/community/close', {
    method: 'POST',
    body: JSON.stringify({ community_id: commId, confirmation: confirmStr, reason: 'Closed by owner' })
  });
  if (res && res.success) {
    showToast('Community closed and archived ✓');
    closeCreatorOperationsModal();
    if (typeof openCampusPage === 'function') {
      await openCampusPage(commId);
    }
  } else {
    showToast(res && res.error ? res.error : 'Failed to close community');
  }
}
window.submitCloseCommunity = submitCloseCommunity;

// Phase 9: Safety & Moderation Client Controllers
var currentReportTarget = { communityId: '', targetType: 'community', targetId: '', reason: 'Spam' };

function openCommunityReportModal(communityId, targetType, targetId, title) {
  currentReportTarget.communityId = communityId || state.activeCommunityId || 'comm_1';
  currentReportTarget.targetType = targetType || 'community';
  currentReportTarget.targetId = targetId || communityId || 'comm_1';
  currentReportTarget.reason = 'Spam';

  var titleEl = document.getElementById('reportTargetTitle');
  if (titleEl) titleEl.textContent = 'Report ' + (targetType ? targetType.toUpperCase() : 'CONTENT');

  var modal = document.getElementById('communityReportModal');
  if (modal) modal.style.display = 'flex';

  selectReportReason('Spam');
}
window.openCommunityReportModal = openCommunityReportModal;

function closeCommunityReportModal() {
  var modal = document.getElementById('communityReportModal');
  if (modal) modal.style.display = 'none';
}
window.closeCommunityReportModal = closeCommunityReportModal;

function selectReportReason(reason) {
  currentReportTarget.reason = reason;
  var btns = document.querySelectorAll('.report-reason-btn');
  btns.forEach(function(b) {
    if (b.textContent.trim().toLowerCase() === reason.toLowerCase()) {
      b.className = 'report-reason-btn p-2 rounded-xl bg-rose-500/20 border border-rose-500 text-rose-300 text-[10px] text-left font-bold';
    } else {
      b.className = 'report-reason-btn p-2 rounded-xl bg-zinc-900 border border-zinc-800 text-zinc-300 hover:border-amber-500/40 text-[10px] text-left';
    }
  });
}
window.selectReportReason = selectReportReason;

async function submitCommunityReport() {
  var detailsInput = document.getElementById('reportDetailsInput');
  var details = detailsInput ? detailsInput.value.trim() : '';

  var res = await apiRequest('/api/community/report', {
    method: 'POST',
    body: JSON.stringify({
      community_id: currentReportTarget.communityId,
      target_type: currentReportTarget.targetType,
      target_id: currentReportTarget.targetId,
      reason: currentReportTarget.reason,
      details: details
    })
  });

  if (res && res.success) {
    playTactileFeedback('click');
    showToast('✓ ' + (res.message || 'Report submitted to safety team.'));
    closeCommunityReportModal();
    if (detailsInput) detailsInput.value = '';
  } else {
    showToast('Failed to submit report: ' + (res ? res.error : 'Error'));
  }
}
window.submitCommunityReport = submitCommunityReport;

async function openCommunityModerationModal(communityId) {
  var commId = communityId || state.activeCommunityId || 'comm_1';
  var modal = document.getElementById('communityModerationModal');
  if (modal) modal.style.display = 'flex';

  var listEl = document.getElementById('moderationReportsList');
  if (listEl) listEl.innerHTML = '<div class="p-3 rounded-xl bg-zinc-900 text-xs text-zinc-400 font-mono-tag text-center">Loading reports...</div>';

  var res = await apiRequest('/api/community/moderation/reports?community_id=' + encodeURIComponent(commId));
  if (res && res.success && Array.isArray(res.reports)) {
    if (listEl) {
      if (res.reports.length > 0) {
        listEl.innerHTML = res.reports.map(function(r) {
          var statusColor = r.status === 'pending' ? 'text-amber-400 bg-amber-500/10 border-amber-500/30' : 'text-zinc-400 bg-zinc-800 border-zinc-700';
          return '<div class="p-3 rounded-xl bg-zinc-900 border border-white/[.04] space-y-2 text-xs font-mono-tag">' +
            '<div class="flex justify-between items-start">' +
              '<div>' +
                '<span class="text-white font-bold block">' + escapeHtml(r.target_type).toUpperCase() + ' · ' + escapeHtml(r.reason) + '</span>' +
                '<span class="text-[9px] text-zinc-500">By @' + escapeHtml(r.reporter_handle || 'user') + ' · ' + escapeHtml(r.created_at || 'Recent') + '</span>' +
              '</div>' +
              '<span class="text-[9px] font-bold uppercase px-2 py-0.5 rounded border ' + statusColor + '">' + escapeHtml(r.status) + '</span>' +
            '</div>' +
            (r.details ? '<p class="text-[10px] text-zinc-300 font-sans bg-zinc-950 p-2 rounded-lg border border-white/[.03]">' + escapeHtml(r.details) + '</p>' : '') +
            '<div class="flex items-center gap-2 pt-1 border-t border-zinc-800">' +
              (r.status === 'pending' ? '<button onclick="handleModerationAction(\'' + jsAttr(r.id) + '\', \'review\', \'' + jsAttr(r.target_type) + '\', \'' + jsAttr(r.target_id) + '\', \'' + jsAttr(commId) + '\')" class="text-amber-400 hover:underline cursor-pointer text-[10px]">Review</button>' : '') +
              (r.status === 'pending' ? '<button onclick="handleModerationAction(\'' + jsAttr(r.id) + '\', \'dismiss\', \'' + jsAttr(r.target_type) + '\', \'' + jsAttr(r.target_id) + '\', \'' + jsAttr(commId) + '\')" class="text-zinc-400 hover:underline cursor-pointer text-[10px]">Dismiss</button>' : '') +
              (r.target_type === 'moment' ? '<button onclick="handleModerationAction(\'' + jsAttr(r.id) + '\', \'hide\', \'' + jsAttr(r.target_type) + '\', \'' + jsAttr(r.target_id) + '\', \'' + jsAttr(commId) + '\')" class="text-rose-400 hover:underline cursor-pointer text-[10px]">Hide Content</button>' : '') +
            '</div>' +
          '</div>';
        }).join('');
      } else {
        listEl.innerHTML = '<div class="p-3 rounded-xl bg-zinc-900 text-xs text-zinc-500 font-mono-tag text-center">No reports filed for this community. Clean record!</div>';
      }
    }
  } else {
    if (listEl) listEl.innerHTML = '<div class="p-3 rounded-xl bg-zinc-900 text-xs text-rose-400 font-mono-tag text-center">' + (res ? res.error : 'Failed to load moderation reports') + '</div>';
  }
}
window.openCommunityModerationModal = openCommunityModerationModal;

function closeCommunityModerationModal() {
  var modal = document.getElementById('communityModerationModal');
  if (modal) modal.style.display = 'none';
}
window.closeCommunityModerationModal = closeCommunityModerationModal;

async function handleModerationAction(reportId, action, targetType, targetId, communityId) {
  var res = await apiRequest('/api/community/moderation/action', {
    method: 'POST',
    body: JSON.stringify({
      report_id: reportId,
      action: action,
      target_type: targetType,
      target_id: targetId,
      community_id: communityId || state.activeCommunityId || 'comm_1'
    })
  });
  if (res && res.success) {
    showToast('✓ Moderation action executed: ' + action);
    openCommunityModerationModal(communityId);
  } else {
    showToast('Failed to apply moderation action: ' + (res ? res.error : 'Error'));
  }
}
window.handleModerationAction = handleModerationAction;

async function loadCommunityDiscovery(options) {
  options = options || {};
  var campus = options.campus || '';
  var city = options.city || '';
  var type = options.type || '';
  var q = options.q || '';
  var limit = options.limit || 20;

  var queryParams = [];
  if (campus) queryParams.push('campus=' + encodeURIComponent(campus));
  if (city) queryParams.push('city=' + encodeURIComponent(city));
  if (type) queryParams.push('type=' + encodeURIComponent(type));
  if (q) queryParams.push('q=' + encodeURIComponent(q));
  if (limit) queryParams.push('limit=' + encodeURIComponent(limit));
  if (options.nearby_only) queryParams.push('nearby_only=1');

  var url = '/api/community/discover' + (queryParams.length ? '?' + queryParams.join('&') : '');
  var res = await apiRequest(url);
  return res;
}
window.loadCommunityDiscovery = loadCommunityDiscovery;

async function loadMoreAroundYou(opts) {
  var container = document.getElementById('moreAroundYouContainer');
  if (!container) return;

  var currentCommId = String(state.activeCommunityId || '').trim();
  var currentCommName = _resolveActiveCommunityName();
  var expectedWriterRev = (opts && opts.parentFeedCtx && typeof opts.parentFeedCtx.writerRev === 'number')
    ? opts.parentFeedCtx.writerRev
    : (typeof state._communityAuthoritativeWriterRev === 'number' ? state._communityAuthoritativeWriterRev : 0);
  var aroundCtx = _beginScopedAsyncRequest({
    bucket: 'tab',
    channel: 'communityAround',
    reloadChannel: 'communityFeed',
    reloadBucket: 'tab',
    activeScreen: 'feed',
    activeCircles: ['campus', 'community'],
    commId: currentCommId,
    commName: currentCommName,
    writerRev: expectedWriterRev
  });
  if (opts && opts.parentFeedCtx) {
    if (opts.parentFeedCtx.resolvedCommId !== undefined) {
      aroundCtx.resolvedCommId = opts.parentFeedCtx.resolvedCommId;
    }
    if (opts.parentFeedCtx.resolvedCommName !== undefined) {
      aroundCtx.resolvedCommName = opts.parentFeedCtx.resolvedCommName;
    }
    opts.parentFeedCtx._childAroundCtx = aroundCtx;
  }

  var userCampus = (state.currentUser && state.currentUser.campus) ? state.currentUser.campus : (state.activeCommunity || '');
  var userCity = (state.currentUser && (state.currentUser.location_city || state.currentUser.city)) ? (state.currentUser.location_city || state.currentUser.city) : '';

  var res = await loadCommunityDiscovery({
    campus: userCampus,
    city: userCity,
    nearby_only: 1,
    limit: 12
  });

  if (!_isScopedAsyncRequestCurrent(aroundCtx)) return;
  if ((typeof state._communityAuthoritativeWriterRev === 'number' ? state._communityAuthoritativeWriterRev : 0) !== aroundCtx.writerRev) return;

  var list = (res && res.success && Array.isArray(res.near_you)) ? res.near_you : [];
  // Ensure strict public visibility and filter out any invalid entries
  list = list.filter(function(c) {
    return c && c.visibility === 'public';
  });

  if (list && list.length > 0) {
    container.innerHTML = list.map(function(c) {
      var badge = c.context_reason || 'Active Community';
      return '<div onclick="openCampusPage(\'' + jsAttr(c.name) + '\')" class="w-36 shrink-0 p-3 rounded-2xl bg-zinc-950 border border-white/[.07] hover:border-amber-500/40 space-y-2 cursor-pointer transition shadow-md active:scale-95 group">' +
        '<div class="flex items-center justify-between">' +
          '<div class="w-8 h-8 rounded-xl bg-amber-500/10 text-amber-400 flex items-center justify-center font-bold text-sm">' + (c.icon || '📍') + '</div>' +
        '</div>' +
        '<div>' +
          '<h3 class="text-xs font-bold text-white group-hover:text-amber-400 transition-colors truncate">' + escapeHtml(c.name) + '</h3>' +
          '<p class="font-mono-tag text-[8px] text-amber-400/90 mt-0.5 truncate">' + escapeHtml(badge) + '</p>' +
        '</div>' +
      '</div>';
    }).join('');
  } else {
    container.innerHTML = '<div class="w-full py-4 text-center text-[10px] font-mono-tag text-zinc-500">No other nearby public spaces right now</div>';
  }

  var pubContainer = document.getElementById('publicMoreAroundYouContainer');
  if (pubContainer) {
    pubContainer.innerHTML = container.innerHTML;
  }
}
window.loadMoreAroundYou = loadMoreAroundYou;

async function loadMemoriesAroundUs() {
  var container = document.getElementById('memoriesAroundUsContainer');
  if (!container) return;

  var res = await apiRequest('/api/community/discover?limit=50');

  if (!res || !res.success) {
    container.innerHTML = '<div class="p-3.5 rounded-xl bg-zinc-900/40 border border-white/[.04] text-center text-[11px] text-zinc-500 font-mono-tag">Unable to load community archives. Please try again later.</div>';
    return;
  }

  var rawJoined = Array.isArray(res.joined_communities) ? res.joined_communities : [];
  var rawAll = Array.isArray(res.all) ? res.all : (Array.isArray(res.communities) ? res.communities : []);

  var seenIds = {};
  var joinedComms = [];
  rawJoined.forEach(function(c) {
    if (c && c.id && c.name && !seenIds[c.id]) {
      seenIds[c.id] = true;
      joinedComms.push(c);
    }
  });

  var publicComms = [];
  rawAll.forEach(function(c) {
    if (c && c.id && c.name && !seenIds[c.id] && !c.is_member && (c.visibility || 'public') !== 'private') {
      seenIds[c.id] = true;
      publicComms.push(c);
    }
  });

  function renderCommunityArchiveRow(c) {
    var metaParts = [];
    if (c.type) metaParts.push(escapeHtml(c.type));
    if (c.city) metaParts.push(escapeHtml(c.city));
    var metaStr = metaParts.join(' · ');

    return '<div class="p-3 rounded-2xl bg-zinc-900/60 border border-white/[.06] hover:border-amber-500/30 flex items-center justify-between gap-3 transition">' +
      '<div class="min-w-0 flex-1 space-y-0.5">' +
        '<p class="text-xs font-bold text-white truncate">' + escapeHtml(c.name) + '</p>' +
        (metaStr ? ('<p class="font-mono-tag text-[9px] text-zinc-400 truncate">' + metaStr + '</p>') : '') +
      '</div>' +
      '<button type="button" onclick="openCampusPage(\'' + jsAttr(c.id) + '\', \'memories\')" class="shrink-0 font-mono-tag text-[9px] text-amber-400 hover:text-amber-300 bg-amber-500/10 hover:bg-amber-500/20 border border-amber-500/30 px-3 py-1.5 rounded-xl font-bold cursor-pointer transition active:scale-95 flex items-center gap-1">' +
        '<span>Explore memories</span> <span>→</span>' +
      '</button>' +
    '</div>';
  }

  var html = '';

  // Section 1: YOUR COMMUNITIES
  html += '<div class="space-y-2">';
  html += '<div class="flex items-center gap-1.5 px-1">';
  html += '<span class="text-[10px] text-amber-400">🌱</span>';
  html += '<span class="font-mono-tag text-[9px] uppercase tracking-wider text-zinc-400 font-bold">YOUR COMMUNITIES</span>';
  html += '</div>';

  if (joinedComms.length > 0) {
    html += '<div class="space-y-2">' + joinedComms.map(renderCommunityArchiveRow).join('') + '</div>';
  } else {
    var emptyJoinedMsg = state.currentUser ? "You haven't joined any communities yet." : "Sign in to see joined communities.";
    html += '<div class="p-3.5 rounded-xl bg-zinc-900/40 border border-white/[.04] text-center text-[11px] text-zinc-500 font-mono-tag">' + emptyJoinedMsg + '</div>';
  }
  html += '</div>';

  // Section 2: PUBLIC COMMUNITIES
  html += '<div class="space-y-2 pt-2 border-t border-white/[.05]">';
  html += '<div class="flex items-center gap-1.5 px-1">';
  html += '<span class="text-[10px] text-zinc-400">🌐</span>';
  html += '<span class="font-mono-tag text-[9px] uppercase tracking-wider text-zinc-400 font-bold">PUBLIC COMMUNITIES</span>';
  html += '</div>';

  if (publicComms.length > 0) {
    html += '<div class="space-y-2">' + publicComms.map(renderCommunityArchiveRow).join('') + '</div>';
  } else {
    html += '<div class="p-3.5 rounded-xl bg-zinc-900/40 border border-white/[.04] text-center text-[11px] text-zinc-500 font-mono-tag">No public community archives available right now.</div>';
  }
  html += '</div>';

  container.innerHTML = html;
}
window.loadMemoriesAroundUs = loadMemoriesAroundUs;

function openMemoriesDirectory() {
  if (state.activeScreen && state.activeScreen !== 'memories-directory') {
    state.previousScreen = state.activeScreen;
  }
  switchScreenView('memories-directory');
  loadMemoriesAroundUs();
}
window.openMemoriesDirectory = openMemoriesDirectory;

function handleMemoriesDirectoryBack() {
  var prev = state.previousScreen || 'feed';
  if (prev === 'memories-directory') prev = 'feed';
  switchScreenView(prev);
  if (prev === 'feed' && typeof selectFeedSubTab === 'function') {
    selectFeedSubTab('community');
  }
}
window.handleMemoriesDirectoryBack = handleMemoriesDirectoryBack;

async function openCollectiveMemoryPage(memoryId) {
  if (!memoryId) {
    switchScreenView('collective-memory');
    var titleEl = document.getElementById('collectiveMemoryTitle');
    var dateEl = document.getElementById('collectiveMemoryDate');
    var badgeEl = document.getElementById('collectiveMemoryCountBadge');
    var commEl = document.getElementById('collectiveMemoryCommunity');
    var storyEl = document.getElementById('collectiveMemoryStory');
    var heroContainer = document.getElementById('collectiveMemoryHeroContainer');
    var capturedByEl = document.getElementById('collectiveMemoryCapturedBy');
    var momentsContainer = document.getElementById('collectiveMemoryMomentsContainer');

    if (titleEl) titleEl.textContent = 'Collective Memory';
    if (dateEl) dateEl.textContent = '';
    if (badgeEl) badgeEl.style.display = 'none';
    if (commEl) commEl.textContent = '';
    if (storyEl) storyEl.textContent = 'No memory archive selected.';
    if (heroContainer) heroContainer.innerHTML = '';
    if (capturedByEl) capturedByEl.textContent = 'No contributors';
    if (momentsContainer) momentsContainer.innerHTML = '<div class="text-center text-zinc-500 font-mono-tag text-xs py-8">No memory archive selected.</div>';
    return;
  }

  switchScreenView('collective-memory');

  var titleEl = document.getElementById('collectiveMemoryTitle');
  var dateEl = document.getElementById('collectiveMemoryDate');
  var badgeEl = document.getElementById('collectiveMemoryCountBadge');
  var commEl = document.getElementById('collectiveMemoryCommunity');
  var storyEl = document.getElementById('collectiveMemoryStory');
  var heroContainer = document.getElementById('collectiveMemoryHeroContainer');
  var capturedByEl = document.getElementById('collectiveMemoryCapturedBy');
  var momentsContainer = document.getElementById('collectiveMemoryMomentsContainer');

  if (titleEl) titleEl.textContent = 'Loading...';
  if (dateEl) dateEl.textContent = '';
  if (badgeEl) badgeEl.style.display = 'none';
  if (commEl) commEl.textContent = '';
  if (storyEl) storyEl.textContent = '';
  if (heroContainer) heroContainer.innerHTML = '';
  if (capturedByEl) capturedByEl.textContent = '...';
  if (momentsContainer) momentsContainer.innerHTML = '<div class="py-8 text-center text-xs text-zinc-500 font-mono-tag flex items-center justify-center gap-2"><span class="w-3.5 h-3.5 border-2 border-amber-500/40 border-t-amber-500 rounded-full animate-spin"></span><span>Loading memory archive...</span></div>';

  var res = await apiRequest('/api/community/memories/detail?id=' + encodeURIComponent(memoryId));
  if (res && res.success && res.memory) {
    var m = res.memory;
    if (titleEl) titleEl.textContent = m.title || 'Collective Memory';
    if (dateEl) dateEl.textContent = m.date_str || '';
    var countVal = m.moments_count != null ? m.moments_count : (Array.isArray(res.moments) ? res.moments.length : 0);
    if (badgeEl) {
      badgeEl.textContent = countVal + ' Moment' + (countVal === 1 ? '' : 's') + ' captured together';
      badgeEl.style.display = 'inline-block';
    }
    if (commEl) commEl.textContent = m.community_name || '';
    if (storyEl) storyEl.textContent = m.story || '';

    // 1. Render Hero Moment
    if (heroContainer) {
      var heroImg = m.cover_img || (res.moments && res.moments[0] ? (res.moments[0].main_img || res.moments[0].image_url) : '');
      var heroCaption = (res.moments && res.moments[0] && res.moments[0].caption) ? res.moments[0].caption : '';
      if (heroImg) {
        heroContainer.innerHTML =
          '<div class="relative w-full aspect-[4/3] bg-zinc-950 overflow-hidden">' +
            '<img src="' + escapeHtml(heroImg) + '" class="w-full h-full object-cover">' +
            '<div class="absolute inset-0 bg-gradient-to-t from-black/80 via-transparent to-transparent flex flex-col justify-end p-4">' +
              '<span class="font-mono-tag text-[8px] text-amber-400 font-bold uppercase tracking-widest block mb-1">⭐ HERO MOMENT</span>' +
              (heroCaption ? ('<p class="text-xs text-white font-medium italic">“' + escapeHtml(heroCaption) + '”</p>') : '') +
            '</div>' +
          '</div>';
      } else {
        heroContainer.innerHTML = '';
      }
    }

    // 2. Render Unique Contributors ("CAPTURED BY")
    if (capturedByEl) {
      if (Array.isArray(res.moments) && res.moments.length > 0) {
        var authors = [];
        res.moments.forEach(function(post) {
          var name = post.author_name || post.user_name || post.author_handle || post.user_handle || 'Member';
          if (!authors.includes(name)) authors.push(name);
        });
        if (authors.length > 0) {
          var displayAuthors = authors.slice(0, 4).join(' · ');
          if (authors.length > 4) {
            displayAuthors += ' · +' + (authors.length - 4) + ' others';
          }
          capturedByEl.textContent = displayAuthors;
        } else {
          capturedByEl.textContent = 'Community members';
        }
      } else {
        capturedByEl.textContent = 'No contributors yet';
      }
    }

    // 3. Render Timeline Moments
    if (momentsContainer) {
      if (Array.isArray(res.moments) && res.moments.length > 0) {
        renderFeedCards(res.moments, momentsContainer, {
          communityContext: true,
          communityName: (res.memory && (res.memory.community_name || res.memory.campus)) || ''
        });
      } else {
        momentsContainer.innerHTML = '<div class="text-center text-zinc-500 font-mono-tag text-xs py-8">No moments captured yet.</div>';
      }
    }
  } else {
    var errMsg = (res && res.error) ? res.error : 'Memory not found or access restricted.';
    if (titleEl) titleEl.textContent = 'Collective Memory';
    if (dateEl) dateEl.textContent = '';
    if (badgeEl) badgeEl.style.display = 'none';
    if (commEl) commEl.textContent = '';
    if (storyEl) storyEl.textContent = errMsg;
    if (heroContainer) heroContainer.innerHTML = '';
    if (capturedByEl) capturedByEl.textContent = 'No contributors';
    if (momentsContainer) momentsContainer.innerHTML = '<div class="text-center text-zinc-500 font-mono-tag text-xs py-8">' + escapeHtml(errMsg) + '</div>';
  }
}
window.openCollectiveMemoryPage = openCollectiveMemoryPage;

function handleCollectiveMemoryBack() {
  switchScreenView('campus-page');
}
window.handleCollectiveMemoryBack = handleCollectiveMemoryBack;

function handleCampusPageBack() {
  var prev = state.previousScreen || 'feed';
  if (prev === 'campus-page') prev = 'feed';
  switchScreenView(prev);
}
window.handleCampusPageBack = handleCampusPageBack;

state.publishingCollectiveMemoryCommId = null;

async function openPublishCollectiveMemoryModal(commId) {
  var targetCommId = commId || state.activeCommunityId || '';
  state.publishingCollectiveMemoryCommId = targetCommId;

  var modal = document.getElementById('publishCollectiveMemoryModal');
  var titleInput = document.getElementById('memPublishTitle');
  var storyInput = document.getElementById('memPublishStory');
  var listContainer = document.getElementById('memPublishMomentsList');
  var countEl = document.getElementById('memPublishSelectedCount');
  var submitBtn = document.getElementById('memPublishSubmitBtn');

  if (titleInput) titleInput.value = '';
  if (storyInput) storyInput.value = '';
  var themeInput = document.getElementById('memPublishTheme');
  var yearInput = document.getElementById('memPublishYear');
  if (themeInput) themeInput.value = '';
  if (yearInput) yearInput.value = '';
  if (countEl) countEl.textContent = '0 selected';
  if (submitBtn) {
    submitBtn.disabled = false;
    submitBtn.textContent = 'Publish Archive →';
  }

  if (modal) modal.style.display = 'flex';

  if (listContainer) {
    listContainer.innerHTML = '<div class="py-4 text-center text-[10px] text-zinc-500 font-mono-tag flex items-center justify-center gap-2"><span class="w-3 h-3 border-2 border-amber-500/40 border-t-amber-500 rounded-full animate-spin"></span><span>Loading community moments...</span></div>';
  }

  // Fetch recent community moments for selection
  var data = await apiRequest('/api/community/detail?id=' + encodeURIComponent(targetCommId) + '&campus=' + encodeURIComponent(targetCommId));
  if (data && data.success && Array.isArray(data.moments) && data.moments.length > 0) {
    if (listContainer) {
      listContainer.innerHTML = data.moments.map(function(m) {
        var captionText = m.caption ? escapeHtml(m.caption) : 'Captured moment';
        var imgUrl = m.main_img || m.image_url || '';
        return '<label class="p-2 rounded-xl bg-zinc-900 border border-white/[.04] hover:border-amber-500/30 flex items-center gap-2.5 cursor-pointer transition select-none">' +
          '<input type="checkbox" name="publish_moment_cb" value="' + jsAttr(m.id) + '" onchange="updatePublishMemorySelectedCount()" class="w-4 h-4 rounded border-zinc-700 bg-zinc-950 text-amber-500 focus:ring-0 cursor-pointer">' +
          (imgUrl ? ('<div class="w-9 h-9 rounded-lg overflow-hidden bg-black shrink-0"><img src="' + escapeHtml(imgUrl) + '" class="w-full h-full object-cover"></div>') : '<div class="w-9 h-9 rounded-lg bg-zinc-800 flex items-center justify-center text-xs shrink-0">📸</div>') +
          '<div class="min-w-0 flex-1">' +
            '<p class="text-[11px] text-white font-bold truncate">' + captionText + '</p>' +
            '<p class="text-[9px] text-zinc-400 font-mono-tag">@' + escapeHtml(m.author_handle || 'user') + ' · ' + escapeHtml(m.timeAgo || 'recent') + '</p>' +
          '</div>' +
        '</label>';
      }).join('');
    }
  } else {
    if (listContainer) {
      listContainer.innerHTML = '<div class="py-4 text-center text-[10px] text-zinc-500 font-mono-tag">No moments available in this community to archive. Share moments first!</div>';
    }
  }
}
window.openPublishCollectiveMemoryModal = openPublishCollectiveMemoryModal;

function closePublishCollectiveMemoryModal() {
  var modal = document.getElementById('publishCollectiveMemoryModal');
  if (modal) modal.style.display = 'none';
  state.publishingCollectiveMemoryCommId = null;
}
window.closePublishCollectiveMemoryModal = closePublishCollectiveMemoryModal;

function updatePublishMemorySelectedCount() {
  var cbs = document.querySelectorAll('input[name="publish_moment_cb"]:checked');
  var countEl = document.getElementById('memPublishSelectedCount');
  if (countEl) {
    countEl.textContent = cbs.length + ' selected';
  }
}
window.updatePublishMemorySelectedCount = updatePublishMemorySelectedCount;

async function submitPublishCollectiveMemory() {
  var commId = state.publishingCollectiveMemoryCommId || state.activeCommunityId;
  var titleInput = document.getElementById('memPublishTitle');
  var storyInput = document.getElementById('memPublishStory');
  var themeInput = document.getElementById('memPublishTheme');
  var yearInput = document.getElementById('memPublishYear');
  var submitBtn = document.getElementById('memPublishSubmitBtn');

  var title = titleInput ? titleInput.value.trim() : '';
  var story = storyInput ? storyInput.value.trim() : '';
  var theme = themeInput ? themeInput.value.trim() : '';
  var year = yearInput ? yearInput.value.trim() : '';

  if (!commId) {
    showToast('Error: No active community selected');
    return;
  }
  if (!title || title.length < 2) {
    showToast('Please enter an archive title (at least 2 characters)');
    if (titleInput) titleInput.focus();
    return;
  }

  var cbs = document.querySelectorAll('input[name="publish_moment_cb"]:checked');
  var momentIds = [];
  cbs.forEach(function(cb) {
    if (cb.value) momentIds.push(cb.value);
  });

  if (momentIds.length === 0) {
    showToast('Please select at least 1 moment to archive');
    return;
  }

  if (submitBtn) {
    submitBtn.disabled = true;
    submitBtn.textContent = 'Publishing...';
  }

  var res = await apiRequest('/api/community/memories/publish', {
    method: 'POST',
    body: JSON.stringify({
      community_id: commId,
      title: title,
      story: story,
      theme: theme,
      year: year,
      moment_ids: momentIds
    })
  });

  if (submitBtn) {
    submitBtn.disabled = false;
    submitBtn.textContent = 'Publish Archive →';
  }

  if (res && res.success) {
    showToast('Collective memory published successfully ✓');
    closePublishCollectiveMemoryModal();
    if (typeof openCampusPage === 'function') {
      await openCampusPage(commId, 'memories');
    }
  } else {
    var errorMsg = (res && res.error) ? res.error : 'Failed to publish collective memory';
    showToast('Error: ' + errorMsg);
  }
}
window.submitPublishCollectiveMemory = submitPublishCollectiveMemory;

function _syncLocalJoinedCommunityMembership(commId, commName, isJoined) {
  if (typeof state === 'undefined' || !state || !state.currentUser) return;
  var curList = Array.isArray(state.currentUser.joined_communities)
    ? state.currentUser.joined_communities.slice()
    : [];
  var cidStr = commId ? String(commId).trim() : '';
  var cnameLower = commName ? String(commName).trim().toLowerCase() : '';
  var matches = function(c) {
    if (!c) return false;
    if (cidStr && c.id && String(c.id).trim() === cidStr) return true;
    return Boolean(cnameLower && c.name && String(c.name).trim().toLowerCase() === cnameLower);
  };
  var filtered = curList.filter(function(c) { return !matches(c); });
  if (isJoined && (cidStr || cnameLower)) {
    var existing = curList.find(matches);
    filtered.unshift(existing || { id: cidStr || cnameLower, name: commName || cidStr });
  }
  state.currentUser.joined_communities = filtered;
  state.currentUser.joined_communities_count = filtered.length;
  state.currentUser.communities_count = filtered.length;
  try {
    if (typeof localStorage !== 'undefined' && localStorage) {
      localStorage.setItem('kandid_user', JSON.stringify(state.currentUser));
    }
  } catch (e) {}
  if (typeof applyUserToYouScreen === 'function') {
    applyUserToYouScreen(state.currentUser);
  }
  if (typeof renderYouCommunitiesList === 'function') {
    renderYouCommunitiesList(filtered);
  }
}

async function toggleJoinCommunity(inviteCode) {
  var btn = document.getElementById('campusPageJoinBtn');
  var activeNameRaw = String(state.activeCommunity || '').trim();
  var name = activeNameRaw || 'North City University';
  var commId = String(state.activeCommunityId || '').trim();
  if (!btn) return;

  var payload = { name: name, community_id: commId, id: commId };
  var code = (typeof inviteCode === 'string' ? inviteCode.trim() : '') || state.activeCommunityInviteCode;
  if (code) {
    payload.invite_code = code;
  }

  btn.style.opacity = '0.5';
  var res = await apiRequest('/api/community/join', {
    method: 'POST',
    body: JSON.stringify(payload)
  });
  btn.style.opacity = '1';

  if (res && res.success) {
    var curCommId = String(state.activeCommunityId || '').trim();
    var curCommName = String(state.activeCommunity || '').trim();
    if (commId && curCommId && curCommId !== commId) return;
    if (!commId && activeNameRaw && curCommName.toLowerCase() !== activeNameRaw.toLowerCase()) return;

    playTactileFeedback('xp');
    var shareBtn = document.getElementById('campusShareMomentBtn');
    var toolbarActionEl = document.getElementById('campusMomentsToolbarAction');
    var nonMemberNotice = document.getElementById('campusNonMemberNotice');
    var statusEl = document.getElementById('campusPageConnectionStatus');
    var momentsEl = document.getElementById('campusPageMomentsContainer');
    var isMomentsEmpty = Boolean(momentsEl && momentsEl.dataset && momentsEl.dataset.empty === '1');
    var resolvedCommId = commId || (state.activeCommunityData && state.activeCommunityData.id) || '';
    var resolvedCommName = (state.activeCommunityData && state.activeCommunityData.name) || name;
    var activeRole = (state.activeCommunityData && state.activeCommunityData.user_role)
      ? String(state.activeCommunityData.user_role).trim().toLowerCase()
      : '';
    var curStatusText = statusEl ? String(statusEl.textContent || '').trim() : '';
    var preservePrivilegedRole = Boolean(
      curStatusText === 'Creator / Owner' ||
      curStatusText === 'Admin' ||
      activeRole === 'owner' ||
      activeRole === 'creator' ||
      activeRole === 'admin'
    );

    _syncLocalJoinedCommunityMembership(resolvedCommId, resolvedCommName, Boolean(res.is_joined));
    if (res.is_joined) {
      if (window.KandidObservability && typeof window.KandidObservability.captureEvent === 'function') {
        window.KandidObservability.captureEvent('community_joined', {
          community_id: String(commId || '')
        });
      }
      showToast('Joined ' + name + '! ✦');
      btn.textContent = '[ LEAVE COMMUNITY ]';
      btn.className = 'campus-join-btn is-secondary';
      if (state.activeCommunityData) {
        state.activeCommunityData.is_joined = true;
        if (!activeRole) state.activeCommunityData.user_role = 'member';
        if (!state.activeCommunityData.room_summary) {
          state.activeCommunityData.room_summary = { can_enter: true, is_closed: Boolean(state.activeCommunityData.is_closed), members_count: state.activeCommunityData.members_count || 1, last_entry: null };
        } else {
          state.activeCommunityData.room_summary.can_enter = true;
        }
        if (typeof updateCampusRoomDoorway === 'function') {
          updateCampusRoomDoorway(state.activeCommunityData);
        }
      }
      if (statusEl && !preservePrivilegedRole) {
        statusEl.textContent = 'Member';
      }
      if (shareBtn) {
        shareBtn.style.display = 'flex';
        shareBtn.onclick = function() {
          openCommunityMomentCapture(state.activeCommunityId || '', name);
        };
      }
      var hubContentJoin = document.getElementById('campusHubContent');
      if (hubContentJoin && hubContentJoin.classList && typeof hubContentJoin.classList.add === 'function') hubContentJoin.classList.add('hub-clean-stage');
      var toolbarEl = document.getElementById('campusMomentsToolbar');
      if (toolbarEl) toolbarEl.style.display = isMomentsEmpty ? 'none' : 'flex';
      if (toolbarActionEl) toolbarActionEl.style.display = isMomentsEmpty ? 'none' : 'block';
      if (nonMemberNotice) nonMemberNotice.style.display = 'none';
      if (momentsEl && isMomentsEmpty && typeof window !== 'undefined' && typeof window._campusRenderEmptyMoments === 'function') {
        window._campusRenderEmptyMoments(momentsEl, true, resolvedCommId, resolvedCommName);
      }
      var restrictedEl = document.getElementById('campusPageRestrictedView');
      if (restrictedEl && restrictedEl.style.display !== 'none') {
        openCampusPage(name);
      } else if (typeof openCampusPage === 'function') {
        apiRequest('/api/community/detail?id=' + encodeURIComponent(resolvedCommId || name) + '&campus=' + encodeURIComponent(name)).then(function(dRes) {
          if (dRes && dRes.success && dRes.campus && state.activeCommunityData && String(state.activeCommunityData.id || '') === String(dRes.campus.id || '')) {
            state.activeCommunityData = dRes.campus;
            if (typeof updateCampusRoomDoorway === 'function') updateCampusRoomDoorway(dRes.campus);
          }
        }).catch(function() {});
      }
    } else {
      showToast('Left ' + name);
      btn.textContent = '[ + JOIN COMMUNITY ]';
      btn.className = 'campus-join-btn is-primary';
      if (state.activeCommunityData) {
        state.activeCommunityData.is_joined = false;
        if (activeRole === 'member') state.activeCommunityData.user_role = null;
        state.activeCommunityData.room_summary = {
          can_enter: false,
          is_closed: Boolean(state.activeCommunityData.is_closed),
          members_count: state.activeCommunityData.members_count || 0,
          last_entry: null
        };
        if (typeof updateCampusRoomDoorway === 'function') {
          updateCampusRoomDoorway(state.activeCommunityData);
        }
      }
      if (statusEl && !preservePrivilegedRole) {
        statusEl.textContent = 'Exploring';
      }
      if (shareBtn) {
        shareBtn.style.display = 'none';
        shareBtn.onclick = null;
      }
      var hubContentLeave = document.getElementById('campusHubContent');
      if (hubContentLeave && hubContentLeave.classList && typeof hubContentLeave.classList.add === 'function') hubContentLeave.classList.add('hub-clean-stage');
      var toolbarLeaveEl = document.getElementById('campusMomentsToolbar');
      if (toolbarLeaveEl) toolbarLeaveEl.style.display = isMomentsEmpty ? 'none' : 'flex';
      if (toolbarActionEl) toolbarActionEl.style.display = 'none';
      if (nonMemberNotice) nonMemberNotice.style.display = isMomentsEmpty ? 'none' : 'block';
      if (momentsEl && isMomentsEmpty && typeof window !== 'undefined' && typeof window._campusRenderEmptyMoments === 'function') {
        window._campusRenderEmptyMoments(momentsEl, false, resolvedCommId, resolvedCommName);
      }
      if (state.activeCommunityData && (state.activeCommunityData.visibility === 'private' || state.activeCommunityData.is_private)) {
        openCampusPage(commId || name);
      }
    }
  } else {
    var errMsg = (res && res.error) ? res.error : 'Failed to update membership';
    showToast(errMsg);
  }
}
window.toggleJoinCommunity = toggleJoinCommunity;

async function submitCommunityJoinRequest(communityId, inviteCode) {
  var targetId = communityId || state.activeCommunityId;
  if (!targetId) {
    showToast('Community not found');
    return;
  }
  var codeToUse = inviteCode || state.activeCommunityInviteCode || (sessionStorage ? sessionStorage.getItem('kandid_pending_invite_code') : '') || '';
  var btn = document.getElementById('campusPageJoinBtn');
  if (btn) {
    btn.disabled = true;
    btn.textContent = 'Submitting request...';
    btn.className = 'campus-join-btn is-pending';
  }

  var payload = { community_id: targetId };
  if (codeToUse) {
    payload.invite_code = codeToUse;
  }

  var res = await apiRequest('/api/community/join-request', {
    method: 'POST',
    body: JSON.stringify(payload)
  });

  if (res && (res.success || res.status === 'pending')) {
    if (typeof playTactileFeedback === 'function') playTactileFeedback('xp');
    showToast('Join request submitted. Awaiting moderator review.');
    try {
      if (sessionStorage) sessionStorage.removeItem('kandid_pending_invite_code');
    } catch (e) {}
    state.activeCommunityInviteCode = '';
    if (btn) {
      btn.textContent = '[ REQUEST PENDING ]';
      btn.className = 'campus-join-btn is-pending';
      btn.disabled = true;
      btn.onclick = null;
    }
  } else if (res && res.code === 'ALREADY_MEMBER') {
    showToast('You are already a member of this community.');
    openCampusPage(targetId);
  } else {
    var errMsg = (res && res.error) ? res.error : 'Failed to submit join request';
    showToast(errMsg);
    if (btn) {
      btn.disabled = false;
      btn.textContent = '[ REQUEST TO JOIN ]';
      btn.className = 'campus-join-btn is-primary';
      btn.onclick = function() { submitCommunityJoinRequest(targetId, codeToUse); };
    }
  }
}
window.submitCommunityJoinRequest = submitCommunityJoinRequest;

state.newCommunityType = 'Interest';

function openCreateCommunityModal() {
  if (state.currentUser && !state.currentUser.is_creator && !['admin', 'founder', 'creator'].includes(state.currentUser.role)) {
    openCreatorOnboardingModal();
    return;
  }
  var modal = document.getElementById('createCommunityModal');
  if (modal) modal.style.display = 'flex';
}
window.openCreateCommunityModal = openCreateCommunityModal;

function closeCreateCommunityModal() {
  var modal = document.getElementById('createCommunityModal');
  if (modal) modal.style.display = 'none';
}
window.closeCreateCommunityModal = closeCreateCommunityModal;

function selectNewCommunityType(type) {
  state.newCommunityType = type;
  var group = document.getElementById('createCommunityTypeGroup');
  if (!group) return;
  group.querySelectorAll('.comm-type-pill').forEach(function(pill) {
    if (pill.dataset.type === type) {
      pill.className = 'comm-type-pill p-2.5 rounded-xl border border-amber-500/60 bg-amber-500/10 text-amber-400 text-xs font-mono-tag font-bold text-left flex items-center gap-2 cursor-pointer';
    } else {
      pill.className = 'comm-type-pill p-2.5 rounded-xl border border-zinc-800 bg-zinc-900 text-zinc-400 text-xs font-mono-tag font-bold text-left flex items-center gap-2 cursor-pointer';
    }
  });
}
window.selectNewCommunityType = selectNewCommunityType;

async function submitNewCommunity() {
  var nameInput = document.getElementById('newCommName');
  var descInput = document.getElementById('newCommDesc');
  var visInput = document.querySelector('input[name="newCommVisibility"]:checked');

  var name = nameInput ? nameInput.value.trim() : '';
  var desc = descInput ? descInput.value.trim() : '';
  var vis = visInput ? visInput.value : 'public';
  var type = state.newCommunityType || 'Interest';

  if (!name || name.length < 3) {
    showToast('Please enter a valid community name (min 3 chars)');
    return;
  }

  showToast('Creating ' + name + '...');
  var res = await apiRequest('/api/community/create', {
    method: 'POST',
    body: JSON.stringify({
      name: name,
      type: type,
      description: desc,
      visibility: vis
    })
  });

  if (res && res.success && res.community) {
    if (window.KandidObservability && typeof window.KandidObservability.captureEvent === 'function') {
      window.KandidObservability.captureEvent('community_created', {
        type: String(type || 'Interest')
      });
    }
    _syncLocalJoinedCommunityMembership(res.community.id, res.community.name || name, true);
    closeCreateCommunityModal();
    playTactileFeedback('xp');
    showToast('Community "' + name + '" created! ✦ +50 XP');
    if (nameInput) nameInput.value = '';
    if (descInput) descInput.value = '';
    await openCampusPage(res.community.name);
    if (typeof loadMoreAroundYou === 'function') loadMoreAroundYou();
  } else {
    if (res && res.error === 'CREATOR_REQUIRED') {
      closeCreateCommunityModal();
      openCreatorOnboardingModal();
      showToast('Community Creator activation required to launch spaces.');
    } else {
      showToast(res && res.error ? res.error : 'Could not create community.');
    }
  }
}
window.submitNewCommunity = submitNewCommunity;

function openPlacePage(placeName) {
  showToast('Opening ' + placeName + ' Place View ⌖');
  selectSubTab('community');
}
window.openPlacePage = openPlacePage;

function openCampusOptions() {
  var modal = document.getElementById('campusOptionsMenuModal');
  if (modal) modal.style.display = 'flex';
}
window.openCampusOptions = openCampusOptions;

function closeCampusOptions() {
  var modal = document.getElementById('campusOptionsMenuModal');
  if (modal) modal.style.display = 'none';
}
window.closeCampusOptions = closeCampusOptions;

// =====================================================================
// FEED KEYSET PAGINATION STATE & SENTINEL
// =====================================================================
function _feedApiCircle(circle) {
  return (circle === 'foryou') ? 'all' : (circle || 'all');
}

function _nonEmptyTrimmedStr(val) {
  return typeof val === 'string' ? val.trim() !== '' : Boolean(val);
}

function _hasDirectCommunityPostFields(m) {
  if (!m || typeof m !== 'object') return false;
  if (_nonEmptyTrimmedStr(m.primary_community_id)) return true;
  if (_nonEmptyTrimmedStr(m.context_community_id)) return true;
  if (_nonEmptyTrimmedStr(m.community_id)) return true;
  if (_nonEmptyTrimmedStr(m.drop_id)) return true;
  if (_nonEmptyTrimmedStr(m.community_name) || _nonEmptyTrimmedStr(m.primary_community_name)) return true;
  if (_nonEmptyTrimmedStr(m.cluster_community_id) || _nonEmptyTrimmedStr(m.cluster_drop_id)) return true;
  if (typeof m.circle === 'string' && m.circle.trim().toLowerCase() === 'community') return true;
  if (typeof m.participation_type === 'string' && m.participation_type.trim().toLowerCase() === 'perspective') return true;
  if (typeof m.cluster_type === 'string' && m.cluster_type.trim().toLowerCase() === 'community') return true;
  return false;
}

function _isCommunityClusterMeta(clusterMeta) {
  if (!clusterMeta || typeof clusterMeta !== 'object') return false;
  if (_nonEmptyTrimmedStr(clusterMeta.community_id)) return true;
  if (_nonEmptyTrimmedStr(clusterMeta.primary_community_id)) return true;
  if (_nonEmptyTrimmedStr(clusterMeta.context_community_id)) return true;
  if (_nonEmptyTrimmedStr(clusterMeta.community_name) || _nonEmptyTrimmedStr(clusterMeta.primary_community_name)) return true;
  if (_nonEmptyTrimmedStr(clusterMeta.drop_id)) return true;
  if (clusterMeta.is_community === true) return true;
  if (typeof clusterMeta.cluster_type === 'string' && clusterMeta.cluster_type.trim().toLowerCase() === 'community') return true;
  if (clusterMeta.primary_moment && typeof clusterMeta.primary_moment === 'object') {
    if (_hasDirectCommunityPostFields(clusterMeta.primary_moment)) return true;
  }
  if (clusterMeta.originator_moment && typeof clusterMeta.originator_moment === 'object') {
    if (_hasDirectCommunityPostFields(clusterMeta.originator_moment)) return true;
  }
  return false;
}

function _looksLikeSingleClusterObject(source) {
  if (!source || typeof source !== 'object' || Array.isArray(source)) return false;
  var singleId = (source.id !== undefined && source.id !== null) ? String(source.id).trim() : '';
  if (!singleId) return false;
  return (
    source.cluster_type !== undefined ||
    source.community_id !== undefined ||
    source.primary_community_id !== undefined ||
    source.context_community_id !== undefined ||
    source.drop_id !== undefined ||
    source.is_community !== undefined ||
    source.primary_moment !== undefined ||
    source.originator_moment !== undefined ||
    source.originator_moment_id !== undefined
  );
}

function _indexClusterSource(source, targetMap) {
  if (!source || !targetMap) return;
  if (Array.isArray(source)) {
    source.forEach(function(item) {
      if (item && typeof item === 'object' && item.id) {
        var cid = String(item.id).trim();
        if (cid) targetMap[cid] = item;
      }
    });
    return;
  }
  if (typeof source === 'object') {
    if (_looksLikeSingleClusterObject(source)) {
      var singleId = String(source.id).trim();
      if (singleId) targetMap[singleId] = source;
      return;
    }
    Object.keys(source).forEach(function(k) {
      var entry = source[k];
      if (entry && typeof entry === 'object') {
        var cid = String(entry.id || k).trim();
        if (cid) targetMap[cid] = entry;
      }
    });
  }
}

function _buildClusterLookup(clusterContext) {
  if (!clusterContext || typeof clusterContext !== 'object') return null;
  var map = Object.create(null);
  var hasAny = false;
  var candidateSources = [
    clusterContext.clusters,
    clusterContext.clusters_by_id,
    clusterContext.clustersById
  ];
  for (var i = 0; i < candidateSources.length; i++) {
    if (candidateSources[i] && typeof candidateSources[i] === 'object') {
      _indexClusterSource(candidateSources[i], map);
      hasAny = true;
    }
  }
  if (!hasAny) {
    _indexClusterSource(clusterContext, map);
  }
  return map;
}

function _isValidAuthTokenStr(val) {
  if (typeof val !== 'string') return Boolean(val && String(val) !== 'null' && String(val) !== 'undefined');
  var trimmed = val.trim();
  return Boolean(trimmed && trimmed !== 'null' && trimmed !== 'undefined');
}

function _getActiveAuthTokenValue() {
  try {
    if (typeof state !== 'undefined' && state && _isValidAuthTokenStr(state.token)) {
      return String(state.token).trim();
    }
    if (typeof getStoredAuthToken === 'function') {
      var storedTok = getStoredAuthToken();
      if (_isValidAuthTokenStr(storedTok)) return String(storedTok).trim();
    }
    if (typeof localStorage !== 'undefined' && localStorage) {
      var lsKeys = ['kindid_jwt_token', 'kandid_jwt_token', 'kandid_token'];
      for (var i = 0; i < lsKeys.length; i++) {
        var v = localStorage.getItem(lsKeys[i]);
        if (_isValidAuthTokenStr(v)) return String(v).trim();
      }
    }
    if (typeof sessionStorage !== 'undefined' && sessionStorage) {
      var ssKeys = ['kindid_jwt_token', 'kandid_jwt_token', 'kandid_token'];
      for (var j = 0; j < ssKeys.length; j++) {
        var sv = sessionStorage.getItem(ssKeys[j]);
        if (_isValidAuthTokenStr(sv)) return String(sv).trim();
      }
    }
  } catch (e) {}
  return '';
}

function _hasActiveAuthToken() {
  return Boolean(_getActiveAuthTokenValue());
}

function _feedCacheOwnerId() {
  if (typeof state !== 'undefined' && state && state.currentUser && state.currentUser.id) {
    return String(state.currentUser.id).trim();
  }
  return '';
}

function _isCacheOwnedBySession(parsedCache, currentOwnerId, hasAuthToken) {
  if (!parsedCache || typeof parsedCache !== 'object') return false;
  var cacheOwnerId = (parsedCache.user_id !== undefined && parsedCache.user_id !== null)
    ? String(parsedCache.user_id).trim()
    : '';
  if (currentOwnerId) {
    return Boolean(cacheOwnerId && cacheOwnerId === currentOwnerId);
  }
  if (hasAuthToken) {
    return false;
  }
  return Boolean(!cacheOwnerId && parsedCache.cache_scope === 'anonymous');
}

function _readPersistedClusterMetaCache() {
  try {
    if (typeof localStorage === 'undefined' || !localStorage) return null;
    var raw = localStorage.getItem('kandid_cluster_metadata_cache');
    if (!raw) return null;
    var parsed = JSON.parse(raw);
    if (!_isCacheOwnedBySession(parsed, _feedCacheOwnerId(), _hasActiveAuthToken())) {
      localStorage.removeItem('kandid_cluster_metadata_cache');
      return null;
    }
    return (parsed && parsed.clusters && typeof parsed.clusters === 'object') ? parsed.clusters : null;
  } catch (e) {
    try { localStorage.removeItem('kandid_cluster_metadata_cache'); } catch (rmErr) {}
    return null;
  }
}

function _persistClusterMetaCache(clustersMap) {
  try {
    if (!clustersMap || typeof clustersMap !== 'object') return;
    if (typeof localStorage === 'undefined' || !localStorage) return;
    var currentOwnerId = _feedCacheOwnerId();
    var hasAuthToken = _hasActiveAuthToken();
    if (!currentOwnerId && hasAuthToken) return;
    var existing = _readPersistedClusterMetaCache() || {};
    var merged = Object.assign({}, existing);
    Object.keys(clustersMap).forEach(function(k) {
      var c = clustersMap[k];
      if (!c || typeof c !== 'object') return;
      var resolvedCommId = (typeof c.community_id === 'string' && c.community_id)
        ? c.community_id
        : (typeof c.primary_community_id === 'string' && c.primary_community_id)
          ? c.primary_community_id
          : (typeof c.context_community_id === 'string' ? c.context_community_id : '');
      merged[k] = {
        id: String(c.id || k).trim(),
        cluster_type: typeof c.cluster_type === 'string' ? c.cluster_type : '',
        community_id: resolvedCommId,
        drop_id: typeof c.drop_id === 'string' ? c.drop_id : '',
        is_community: Boolean(c.is_community || _isCommunityClusterMeta(c))
      };
    });
    var keys = Object.keys(merged);
    if (keys.length > 200) {
      keys.slice(0, keys.length - 200).forEach(function(oldKey) { delete merged[oldKey]; });
    }
    var payload = { clusters: merged };
    if (currentOwnerId) {
      payload.user_id = currentOwnerId;
      payload.cache_scope = 'user';
    } else {
      payload.cache_scope = 'anonymous';
    }
    localStorage.setItem('kandid_cluster_metadata_cache', JSON.stringify(payload));
  } catch (e) {}
}

function _recordKnownClusterMetadata(clusterObj) {
  if (!clusterObj || typeof clusterObj !== 'object' || !clusterObj.id) return;
  var cid = String(clusterObj.id).trim();
  if (!cid) return;
  if (typeof state !== 'undefined' && state) {
    if (!state.clusterMetadataById) state.clusterMetadataById = {};
    var resolvedClusterCommId = (typeof clusterObj.community_id === 'string' && clusterObj.community_id)
      ? clusterObj.community_id
      : (typeof clusterObj.primary_community_id === 'string' && clusterObj.primary_community_id)
        ? clusterObj.primary_community_id
        : (typeof clusterObj.context_community_id === 'string' ? clusterObj.context_community_id : '');
    state.clusterMetadataById[cid] = {
      id: cid,
      cluster_type: typeof clusterObj.cluster_type === 'string' ? clusterObj.cluster_type : '',
      community_id: resolvedClusterCommId,
      drop_id: typeof clusterObj.drop_id === 'string' ? clusterObj.drop_id : '',
      is_community: _isCommunityClusterMeta(clusterObj)
    };
  }
  var patch = {};
  patch[cid] = state && state.clusterMetadataById ? state.clusterMetadataById[cid] : clusterObj;
  _persistClusterMetaCache(patch);
}

function _recordKnownClustersFromPosts(moments, options) {
  if (!Array.isArray(moments) || moments.length === 0) return;
  var opts = options || {};
  var batch = {};
  var count = 0;
  moments.forEach(function(m) {
    if (!m || typeof m !== 'object') return;
    if (m.cluster && typeof m.cluster === 'object' && (m.cluster.id || m.cluster_id)) {
      var embeddedId = String(m.cluster.id || m.cluster_id).trim();
      if (embeddedId) {
        batch[embeddedId] = Object.assign({ id: embeddedId }, m.cluster);
        count++;
      }
    }
    var cid = typeof m.cluster_id === 'string' ? m.cluster_id.trim() : '';
    if (!cid) return;
    var hasAuthCommSignal = Boolean(opts.communityContext === true || _hasDirectCommunityPostFields(m));
    if (hasAuthCommSignal) {
      batch[cid] = {
        id: cid,
        cluster_type: (typeof m.cluster_type === 'string' && m.cluster_type.trim()) ? m.cluster_type.trim() : 'community',
        community_id: String(m.primary_community_id || m.context_community_id || m.community_id || '').trim(),
        drop_id: String(m.drop_id || '').trim(),
        is_community: true
      };
      count++;
    }
  });
  if (count > 0) {
    if (typeof state !== 'undefined' && state) {
      if (!state.clusterMetadataById) state.clusterMetadataById = {};
      Object.keys(batch).forEach(function(cid) {
        state.clusterMetadataById[cid] = batch[cid];
      });
    }
    _persistClusterMetaCache(batch);
  }
}

function _resolveClusterMetadataForPost(m, indexedLookup, persistedClusters) {
  if (!m || typeof m !== 'object') return null;
  var cid = typeof m.cluster_id === 'string' ? m.cluster_id.trim() : '';
  if (!cid) return null;
  if (indexedLookup && indexedLookup[cid]) return indexedLookup[cid];
  if (typeof state !== 'undefined' && state) {
    if (state.clusterMetadataById && state.clusterMetadataById[cid]) return state.clusterMetadataById[cid];
    if (state.clustersById && state.clustersById[cid]) return state.clustersById[cid];
    if (state.clusterCache && state.clusterCache[cid]) return state.clusterCache[cid];
    if (state.currentViewingCluster && String(state.currentViewingCluster.id || '').trim() === cid) {
      return state.currentViewingCluster;
    }
  }
  if (persistedClusters && persistedClusters[cid]) return persistedClusters[cid];
  return null;
}

function _isCommunityAssociatedPost(m, clusterContext, _internalLookup, _internalPersisted) {
  if (!m || typeof m !== 'object') return false;
  if (_hasDirectCommunityPostFields(m)) return true;
  if (m.cluster && typeof m.cluster === 'object' && _isCommunityClusterMeta(m.cluster)) return true;
  if (typeof m.cluster_id === 'string' && m.cluster_id.trim() !== '') {
    var lookup = _internalLookup !== undefined ? _internalLookup : _buildClusterLookup(clusterContext);
    var persisted = _internalPersisted !== undefined ? _internalPersisted : _readPersistedClusterMetaCache();
    var clusterMeta = _resolveClusterMetadataForPost(m, lookup, persisted);
    if (clusterMeta && _isCommunityClusterMeta(clusterMeta)) return true;
  }
  return false;
}

function _filterNonCommunityFeedPosts(moments, clusterContext) {
  if (!Array.isArray(moments)) return [];
  var lookup = _buildClusterLookup(clusterContext);
  var persisted = _readPersistedClusterMetaCache();
  return moments.filter(function(m) {
    return !_isCommunityAssociatedPost(m, clusterContext, lookup, persisted);
  });
}

function _clearFeedLocalCaches() {
  try {
    if (typeof localStorage === 'undefined' || !localStorage) return;
    ['foryou', 'nearby', 'campus', 'global', 'all'].forEach(function(c) {
      localStorage.removeItem('kandid_feed_cache_' + c);
    });
    localStorage.removeItem('kandid_cluster_metadata_cache');
    if (typeof localStorage.length === 'number' && typeof localStorage.key === 'function') {
      var dynamicKeys = [];
      for (var i = 0; i < localStorage.length; i++) {
        var k = localStorage.key(i);
        if (k && k.indexOf('kandid_feed_cache_') === 0) {
          dynamicKeys.push(k);
        }
      }
      dynamicKeys.forEach(function(k) { localStorage.removeItem(k); });
    }
  } catch (e) {}
}

function _computeFeedSessionOwnerKey(currentOwnerId, hasAuthToken) {
  if (currentOwnerId) return 'user:' + currentOwnerId;
  return hasAuthToken ? 'auth_pending' : 'anon';
}

function _currentFeedSessionOwnerKey() {
  return _computeFeedSessionOwnerKey(_feedCacheOwnerId(), _hasActiveAuthToken());
}

function _getFeedSessionEpoch() {
  if (typeof state === 'undefined' || !state) return 0;
  return typeof state._feedSessionEpoch === 'number' ? state._feedSessionEpoch : 0;
}

function _invalidatePendingFeedRequests() {
  if (typeof state === 'undefined' || !state) return;
  if (!state._feedRequestGenByChannel) {
    state._feedRequestGenByChannel = {};
    return;
  }
  Object.keys(state._feedRequestGenByChannel).forEach(function(k) {
    state._feedRequestGenByChannel[k] = (typeof state._feedRequestGenByChannel[k] === 'number' ? state._feedRequestGenByChannel[k] : 0) + 1;
  });
}

function _isBootAuthAttemptCurrent(attempt) {
  if (!attempt || attempt.settled === true || typeof state === 'undefined' || !state) return false;
  if (state._bootAuthAttempt !== attempt) return false;
  if (state._bootAuthSeq !== attempt.attemptId) return false;
  if (_getFeedSessionEpoch() !== attempt.sessionEpoch) return false;
  if (_getActiveAuthTokenValue() !== attempt.authTokenSnapshot) return false;
  return true;
}

function _settleBootAuthAttempt(attempt, outcome) {
  if (!attempt || attempt.settled === true) return attempt ? attempt.outcome : null;
  attempt.settled = true;
  attempt.outcome = outcome;
  if (attempt.timerId && typeof clearTimeout === 'function') {
    clearTimeout(attempt.timerId);
    attempt.timerId = null;
  }
  attempt.resolveFn(outcome);
  return outcome;
}

function _createBootAuthAttempt(reason) {
  if (typeof state === 'undefined' || !state) return null;
  state._bootAuthSeq = (state._bootAuthSeq || 0) + 1;
  var aid = state._bootAuthSeq;
  var prev = state._bootAuthAttempt;
  if (prev && !prev.settled) {
    _settleBootAuthAttempt(prev, { status: 'superseded', attemptId: prev.attemptId, reason: reason || 'superseded' });
  }
  var resFn;
  var p = new Promise(function(resolve) { resFn = resolve; });
  var attempt = {
    attemptId: aid,
    sessionEpoch: _getFeedSessionEpoch(),
    authTokenSnapshot: _getActiveAuthTokenValue(),
    claimedByOnboarding: false,
    settled: false,
    outcome: null,
    promise: p,
    resolveFn: resFn,
    timerId: null
  };
  if (typeof setTimeout === 'function') {
    attempt.timerId = setTimeout(function() {
      _settleBootAuthAttempt(attempt, { status: 'unresolved', attemptId: aid, reason: 'watchdog_timeout' });
    }, 15000);
  }
  state._bootAuthAttempt = attempt;
  return attempt;
}

function _isExplicitHttpAuthRejection(res) {
  if (!res) return false;
  if (res.user) return false;
  if (res._network || res._timeout) return false;
  if (typeof res._status === 'number') {
    return res._status === 401 || res._status === 403;
  }
  if (res.success === false) {
    var msg = String(res.error || '').toLowerCase();
    return msg.indexOf('unauth') !== -1 || msg.indexOf('invalid') !== -1 || msg.indexOf('expired') !== -1 || msg.indexOf('forbidden') !== -1;
  }
  return false;
}

/**
 * Reloads whichever Feed sub-tab is currently visible after boot auth settles,
 * preventing stale reloads against hidden #feedStreamContainer when user switched tabs.
 */
function _reloadActiveFeedSubTab() {
  if (typeof state === 'undefined' || !state || state.activeScreen !== 'feed') {
    return Promise.resolve();
  }
  state._feedBlockedByAuthPending = false;
  var curCircle = String(state.activeCircle || 'foryou').trim().toLowerCase();
  if (curCircle === 'global' && typeof loadGlobalScreen === 'function') {
    return Promise.resolve(loadGlobalScreen(state.activeRegion || 'all'));
  }
  if ((curCircle === 'campus' || curCircle === 'community') && typeof loadCommunityScreen === 'function') {
    state._campusInterruptedVisibleLoad = false;
    return Promise.resolve(loadCommunityScreen());
  }
  if (curCircle === 'nearby' && typeof loadNearbyScreen === 'function') {
    return Promise.resolve(loadNearbyScreen());
  }
  if (typeof loadFeedMoments === 'function') {
    return Promise.resolve(loadFeedMoments(state.activeCircle || 'foryou'));
  }
  return Promise.resolve();
}

function _runAuthenticatedBootFollowOn(opts) {
  opts = opts || {};
  var tasks = [
    _reloadActiveFeedSubTab(),
    (typeof loadNotifications === 'function' ? loadNotifications() : Promise.resolve()),
    (typeof state !== 'undefined' && state && state.activeScreen === 'search' && typeof loadSearchDiscovery === 'function'
      ? loadSearchDiscovery()
      : Promise.resolve()),
    (typeof loadChatConversations === 'function' ? loadChatConversations() : Promise.resolve())
  ];
  if (opts.youPromise) {
    tasks.push(opts.youPromise);
  } else if (opts.reloadYouScreen && typeof loadYouScreen === 'function') {
    tasks.push(loadYouScreen());
  }
  return Promise.allSettled(tasks);
}

function _invalidateFeedSessionRequests() {
  if (typeof state === 'undefined' || !state) return 0;
  state._feedSessionEpoch = _getFeedSessionEpoch() + 1;
  state._feedRequestGenByChannel = {};
  state._scopedRequestGenByChannel = {};
  state._bootAuthSeq = (state._bootAuthSeq || 0) + 1;
  if (state._bootAuthAttempt) {
    _settleBootAuthAttempt(state._bootAuthAttempt, {
      status: state._activeFeedSessionOwnerKey === 'anon' ? 'anonymous' : 'superseded',
      attemptId: state._bootAuthAttempt.attemptId,
      reason: 'session_invalidated'
    });
    state._bootAuthAttempt = null;
  }
  return state._feedSessionEpoch;
}

/**
 * Explicit generation-map isolation contract:
 *   - 'tab'   -> state._feedRequestGenByChannel (Feed, Nearby, Community tab, Global tab).
 *                Swept on sub-tab switches or leaving 'feed' via _invalidatePendingFeedRequests().
 *   - 'scoped'-> state._scopedRequestGenByChannel (You loaders, Connection Requests, Cluster/Detail
 *                modals, Campus Page, Live Pulse). Isolated from _invalidatePendingFeedRequests() so
 *                Feed tab navigation never cancels independent You or modal requests.
 * Unknown buckets fail closed (never fall back permissively).
 */
function _resolveRequestGenBucketMap(bucket, createIfMissing) {
  if (typeof state === 'undefined' || !state) return null;
  if (bucket === 'tab') {
    if (createIfMissing && !state._feedRequestGenByChannel) state._feedRequestGenByChannel = {};
    return state._feedRequestGenByChannel || null;
  }
  if (bucket === 'scoped') {
    if (createIfMissing && !state._scopedRequestGenByChannel) state._scopedRequestGenByChannel = {};
    return state._scopedRequestGenByChannel || null;
  }
  return null;
}

function _nextScopedChannelGen(bucket, channel) {
  var map = _resolveRequestGenBucketMap(bucket, true);
  if (!map || !channel) return -1;
  var key = String(channel);
  var next = (typeof map[key] === 'number' ? map[key] : 0) + 1;
  map[key] = next;
  return next;
}

function _getScopedChannelGen(bucket, channel) {
  var map = _resolveRequestGenBucketMap(bucket, false);
  if (!map || !channel) return -1;
  var val = map[String(channel)];
  return typeof val === 'number' ? val : 0;
}

function _nextFeedRequestGen(channel) {
  return _nextScopedChannelGen('tab', String(channel || 'default'));
}

function _getFeedRequestGen(channel) {
  return _getScopedChannelGen('tab', String(channel || 'default'));
}

function _resetFeedSessionState() {
  _clearFeedLocalCaches();
  if (typeof state !== 'undefined' && state) {
    state._bootAuthSeq = (state._bootAuthSeq || 0) + 1;
    if (state._bootAuthAttempt) {
      _settleBootAuthAttempt(state._bootAuthAttempt, {
        status: state._activeFeedSessionOwnerKey === 'anon' ? 'anonymous' : 'superseded',
        attemptId: state._bootAuthAttempt.attemptId,
        reason: 'session_reset'
      });
      state._bootAuthAttempt = null;
    }
    state.feedState = {};
    state.momentCache = {};
    state.clusterMetadataById = {};
    state.clustersById = {};
    state.clusterCache = {};
    state.campusLastLoadedMoments = [];
    state.campusLastPulse = null;
    state.myMoments = [];
    state.pendingRequestsCount = 0;
    state.campusFeedLoading = false;
    state.campusFeedCursor = '';
    state.campusFeedHasMore = false;
    state.campusFeedLoadedIds = new Set();
    state._activeCommunityLoadToken = null;
    state._activeCommunityBgToken = null;
    state._activeVisibleWriterCtx = null;
    state._activeCampusMoreToken = null;
    state._campusNeedsDomSync = false;
    state._campusInterruptedVisibleLoad = false;
    state._feedBlockedByAuthPending = false;
    state._authPendingPromotedEpoch = -1;
    state._authPendingPromotedOwner = '';
    state._communityAuthoritativeWriterRev = (typeof state._communityAuthoritativeWriterRev === 'number' ? state._communityAuthoritativeWriterRev : 0) + 1;
    state.activeCommunityId = '';
    state.activeCommunity = '';
    state.activeCommunityData = null;
    state.activeDetailMoment = null;
    state.currentViewingCluster = null;
    state.activeClusterMomentId = null;
    if (typeof _resetPublishGeoState === 'function') {
      _resetPublishGeoState();
    } else {
      state.currentGeoCoords = null;
    }
    state._nearbyPagination = null;
    if (typeof _nearbyGeoFixCache !== 'undefined' && _nearbyGeoFixCache) {
      _nearbyGeoFixCache = { lat: null, lon: null, accuracy: 0, at: 0 };
    }
    _invalidateFeedSessionRequests();
    if (typeof _releaseCommunityUiControls === 'function') {
      _releaseCommunityUiControls({ releaseLoad: true, releaseMore: true, force: true, clearDom: true });
    }
  }
  if (typeof _resetMomentDetailState === 'function') {
    _resetMomentDetailState();
  }
  if (typeof _syncChatInboxCacheOwner === 'function') {
    _syncChatInboxCacheOwner({ clearActiveThread: true, force: true });
  }
}

function _syncFeedSessionOwner(currentOwnerId, hasAuthToken, syncOpts) {
  if (typeof state === 'undefined' || !state) return false;
  syncOpts = syncOpts || {};
  var nextKey = _computeFeedSessionOwnerKey(currentOwnerId, hasAuthToken);
  var prevKey = state._activeFeedSessionOwnerKey;
  if (!prevKey) {
    _resetFeedSessionState();
    state._activeFeedSessionOwnerKey = nextKey;
    return true;
  }
  if (prevKey === nextKey) {
    state._activeFeedSessionOwnerKey = nextKey;
    return false;
  }
  if (
    prevKey === 'auth_pending' &&
    nextKey.indexOf('user:') === 0 &&
    syncOpts.allowAuthPendingPromotion === true &&
    hasAuthToken === true &&
    currentOwnerId &&
    state._activeFeedSessionOwnerKey === 'auth_pending' &&
    Object.prototype.hasOwnProperty.call(syncOpts, 'expectedAuthToken') &&
    _getActiveAuthTokenValue() === syncOpts.expectedAuthToken
  ) {
    state._authPendingPromotedEpoch = _getFeedSessionEpoch();
    state._authPendingPromotedOwner = nextKey;
    state._activeFeedSessionOwnerKey = nextKey;
    return false;
  }
  _resetFeedSessionState();
  state._activeFeedSessionOwnerKey = nextKey;
  return true;
}

function _beginFeedAsyncRequest(circle, channel) {
  var currentOwnerId = _feedCacheOwnerId();
  var hasAuthToken = _hasActiveAuthToken();
  var ownerChanged = _syncFeedSessionOwner(currentOwnerId, hasAuthToken);
  var feedState = _feedEnsureState(circle);
  var requestGen = _nextFeedRequestGen(channel);
  return {
    currentOwnerId: currentOwnerId,
    hasAuthToken: hasAuthToken,
    ownerChanged: ownerChanged,
    ownerKey: _computeFeedSessionOwnerKey(currentOwnerId, hasAuthToken),
    sessionEpoch: _getFeedSessionEpoch(),
    authTokenSnapshot: _getActiveAuthTokenValue(),
    channel: channel,
    requestGen: requestGen,
    circle: circle,
    feedState: feedState
  };
}

function _isFeedRequestCurrent(reqCtx) {
  if (!reqCtx || typeof state === 'undefined' || !state) return false;
  if (_getFeedSessionEpoch() !== reqCtx.sessionEpoch) return false;
  if (_currentFeedSessionOwnerKey() !== reqCtx.ownerKey) return false;
  if (!state._activeFeedSessionOwnerKey || state._activeFeedSessionOwnerKey !== reqCtx.ownerKey) return false;
  if (Object.prototype.hasOwnProperty.call(reqCtx, 'authTokenSnapshot') && _getActiveAuthTokenValue() !== reqCtx.authTokenSnapshot) return false;
  if (reqCtx.channel && typeof reqCtx.requestGen === 'number') {
    if (_getFeedRequestGen(reqCtx.channel) !== reqCtx.requestGen) return false;
  }
  if (reqCtx.reloadChannel && typeof reqCtx.reloadGen === 'number') {
    if (_getFeedRequestGen(reqCtx.reloadChannel) !== reqCtx.reloadGen) return false;
  }
  if (reqCtx.feedState) {
    if (!state.feedState || state.feedState[reqCtx.circle] !== reqCtx.feedState) return false;
    if (reqCtx.requestedCursor !== undefined && reqCtx.feedState.nextCursor !== reqCtx.requestedCursor) return false;
  }
  if (state.activeScreen !== 'feed') return false;
  if (reqCtx.circle && (state.activeCircle || 'foryou') !== reqCtx.circle) return false;
  return true;
}

function _resolveActiveCommunityName() {
  if (typeof state === 'undefined' || !state) return 'North City University';
  return String(
    (state.activeCommunity && state.activeCommunity.trim()) ||
    (state.currentUser && state.currentUser.campus && state.currentUser.campus.trim()) ||
    'North City University'
  ).trim();
}

function _beginScopedAsyncRequest(opts) {
  opts = opts || {};
  var bucket = opts.bucket;
  var validBucket = (bucket === 'tab' || bucket === 'scoped');
  var channel = opts.channel ? String(opts.channel) : '';
  var reloadBucket = opts.reloadBucket || bucket;
  var validReloadBucket = !opts.reloadChannel || (reloadBucket === 'tab' || reloadBucket === 'scoped');
  var isValidRequestSpec = Boolean(validBucket && channel && validReloadBucket);
  var currentOwnerId = _feedCacheOwnerId();
  var hasAuthToken = _hasActiveAuthToken();
  if (isValidRequestSpec) {
    _syncFeedSessionOwner(currentOwnerId, hasAuthToken);
  }
  var requestGen = isValidRequestSpec ? _nextScopedChannelGen(bucket, channel) : -1;
  var reloadGen = (isValidRequestSpec && opts.reloadChannel)
    ? _getScopedChannelGen(reloadBucket, String(opts.reloadChannel))
    : 0;
  var ctx = {
    invalidBucket: !isValidRequestSpec || requestGen < 0 || reloadGen < 0,
    bucket: bucket,
    channel: channel,
    requestGen: requestGen,
    reloadChannel: opts.reloadChannel ? String(opts.reloadChannel) : '',
    reloadBucket: reloadBucket,
    reloadGen: reloadGen,
    sessionEpoch: _getFeedSessionEpoch(),
    ownerKey: _currentFeedSessionOwnerKey(),
    authTokenSnapshot: Object.prototype.hasOwnProperty.call(opts, 'authTokenSnapshot') ? String(opts.authTokenSnapshot || '') : _getActiveAuthTokenValue(),
    activeScreen: opts.activeScreen || '',
    activeCircles: Array.isArray(opts.activeCircles) ? opts.activeCircles.slice() : null,
    visibleModalId: opts.requireVisibleModalId || ''
  };
  if (Object.prototype.hasOwnProperty.call(opts, 'mode')) {
    ctx.mode = opts.mode ? String(opts.mode) : '';
  }
  if (Object.prototype.hasOwnProperty.call(opts, 'writerRev')) {
    ctx.writerRev = typeof opts.writerRev === 'number' ? opts.writerRev : 0;
  }
  if (Object.prototype.hasOwnProperty.call(opts, 'loadedIds')) {
    ctx.loadedIds = opts.loadedIds;
  }
  if (Object.prototype.hasOwnProperty.call(opts, 'requestedCursor')) {
    ctx.requestedCursor = opts.requestedCursor;
  }
  if (Object.prototype.hasOwnProperty.call(opts, 'commId')) {
    ctx.commId = String(opts.commId || '').trim();
  }
  if (Object.prototype.hasOwnProperty.call(opts, 'commName')) {
    ctx.commName = String(opts.commName || '').trim();
  }
  if (Object.prototype.hasOwnProperty.call(opts, 'campusTarget')) {
    ctx.campusTarget = String(opts.campusTarget || '').trim();
  }
  return ctx;
}

function _isScopedAsyncRequestCurrent(reqCtx) {
  if (!reqCtx || reqCtx.invalidBucket || typeof state === 'undefined' || !state) return false;
  if (reqCtx.bucket !== 'tab' && reqCtx.bucket !== 'scoped') return false;
  if (_getFeedSessionEpoch() !== reqCtx.sessionEpoch) return false;
  if (_currentFeedSessionOwnerKey() !== reqCtx.ownerKey) return false;
  if (!state._activeFeedSessionOwnerKey || state._activeFeedSessionOwnerKey !== reqCtx.ownerKey) return false;
  if (Object.prototype.hasOwnProperty.call(reqCtx, 'authTokenSnapshot') && _getActiveAuthTokenValue() !== reqCtx.authTokenSnapshot) return false;
  if (_getScopedChannelGen(reqCtx.bucket, reqCtx.channel) !== reqCtx.requestGen) return false;
  if (reqCtx.reloadChannel) {
    if (_getScopedChannelGen(reqCtx.reloadBucket, reqCtx.reloadChannel) !== reqCtx.reloadGen) return false;
  }
  if (reqCtx.activeScreen && state.activeScreen !== reqCtx.activeScreen) return false;
  if (reqCtx.activeCircles) {
    var curCircle = String(state.activeCircle || 'foryou').trim().toLowerCase();
    if (reqCtx.activeCircles.indexOf(curCircle) === -1) return false;
  }
  if (reqCtx.visibleModalId && typeof document !== 'undefined' && document) {
    var modalEl = document.getElementById(reqCtx.visibleModalId);
    if (!modalEl || modalEl.style.display === 'none') return false;
  }
  if (Object.prototype.hasOwnProperty.call(reqCtx, 'loadedIds') && state.campusFeedLoadedIds !== reqCtx.loadedIds) {
    return false;
  }
  if (Object.prototype.hasOwnProperty.call(reqCtx, 'requestedCursor') && state.campusFeedCursor !== reqCtx.requestedCursor) {
    return false;
  }
  if (Object.prototype.hasOwnProperty.call(reqCtx, 'commId')) {
    var curCommId = String(state.activeCommunityId || '').trim();
    var matchesInitialId = (curCommId === reqCtx.commId);
    var matchesResolvedId = Boolean(reqCtx.resolvedCommId && curCommId === reqCtx.resolvedCommId);
    if (!matchesInitialId && !matchesResolvedId) return false;
  }
  if (Object.prototype.hasOwnProperty.call(reqCtx, 'commName')) {
    var curCommName = _resolveActiveCommunityName();
    var matchesInitialName = (curCommName === reqCtx.commName);
    var matchesResolvedName = Boolean(reqCtx.resolvedCommName && curCommName === reqCtx.resolvedCommName);
    if (!matchesInitialName && !matchesResolvedName) return false;
  }
  if (Object.prototype.hasOwnProperty.call(reqCtx, 'campusTarget')) {
    var curCampusName = String(state.activeCommunity || '').trim();
    var matchesTarget = (curCampusName === reqCtx.campusTarget);
    var matchesResolvedCampus = Boolean(reqCtx.resolvedCommName && curCampusName === reqCtx.resolvedCommName);
    if (!matchesTarget && !matchesResolvedCampus) return false;
    if (reqCtx.resolvedCommId !== undefined && String(state.activeCommunityId || '').trim() !== reqCtx.resolvedCommId) {
      return false;
    }
  }
  return true;
}

function _isCommunityStreamVisible() {
  if (typeof state === 'undefined' || !state) return false;
  if (state.activeScreen !== 'feed') return false;
  var circle = String(state.activeCircle || 'foryou').trim().toLowerCase();
  return circle === 'campus' || circle === 'community';
}

function _isVisibleCommunityRequestCurrent(reqCtx) {
  if (!reqCtx || reqCtx.mode !== 'visible') return false;
  if (reqCtx.bucket !== 'tab' || reqCtx.channel !== 'communityFeed') return false;
  if (reqCtx.activeScreen !== 'feed' || !Array.isArray(reqCtx.activeCircles) || !reqCtx.loadedIds) return false;
  if (typeof _getFeedRequestGen === 'function' && _getFeedRequestGen('communityFeed') !== reqCtx.requestGen) return false;
  return _isScopedAsyncRequestCurrent(reqCtx);
}

function _isBackgroundCommunityRequestCurrent(reqCtx) {
  if (!reqCtx || reqCtx.mode !== 'background') return false;
  if (reqCtx.bucket !== 'scoped' || reqCtx.channel !== 'communityFeedBg') return false;
  if (reqCtx.activeScreen || reqCtx.activeCircles) return false;
  if (_isCommunityStreamVisible()) return false;
  if (typeof _getScopedChannelGen === 'function' && _getScopedChannelGen('scoped', 'communityFeedBg') !== reqCtx.requestGen) return false;
  return _isScopedAsyncRequestCurrent(reqCtx);
}

function _hasActiveVisibleCommunityLoad() {
  if (typeof state === 'undefined' || !state) return false;
  var activeCtx = state._activeVisibleWriterCtx;
  if (!state._activeCommunityLoadToken || !activeCtx) return false;
  if (activeCtx.loadToken !== state._activeCommunityLoadToken) return false;
  return _isVisibleCommunityRequestCurrent(activeCtx);
}

function _isCommunityWriterCurrent(reqCtx) {
  if (!reqCtx || typeof state === 'undefined' || !state) return false;
  var currentRev = (typeof state._communityAuthoritativeWriterRev === 'number') ? state._communityAuthoritativeWriterRev : 0;
  if (typeof reqCtx.writerRev !== 'number' || reqCtx.writerRev <= 0 || currentRev !== reqCtx.writerRev) return false;
  if (reqCtx.mode === 'visible') return _isVisibleCommunityRequestCurrent(reqCtx);
  if (reqCtx.mode === 'background') return _isBackgroundCommunityRequestCurrent(reqCtx);
  return false;
}

function _releaseCommunityUiControls(opts) {
  opts = opts || {};
  if (typeof state !== 'undefined' && state) {
    if (opts.releaseLoad) {
      state._activeCommunityLoadToken = null;
      if (state._activeVisibleWriterCtx) {
        state._activeVisibleWriterCtx = null;
      }
      if (!opts.preserveBgToken) {
        state._activeCommunityBgToken = null;
      }
      state.campusFeedLoading = false;
    }
    if (opts.releaseMore) {
      if (opts.force || state._activeCampusMoreToken) {
        state._activeCampusMoreToken = null;
        state.campusFeedLoading = false;
      }
    }
  }
  if (typeof document !== 'undefined' && document) {
    var loadingEl = document.getElementById('campusMomentsLoading');
    if (opts.releaseLoad && loadingEl) {
      loadingEl.style.display = 'none';
    }
    var paginationBtn = document.getElementById('campusMomentsLoadMoreBtn');
    if (opts.releaseMore && paginationBtn) {
      paginationBtn.textContent = 'LOAD MORE MOMENTS ↓';
      paginationBtn.disabled = false;
    }
    if (opts.clearDom) {
      var momentsContainer = document.getElementById('campusMomentsContainer');
      if (momentsContainer) momentsContainer.innerHTML = '';
      var emptyEl = document.getElementById('campusMomentsEmpty');
      if (emptyEl) emptyEl.style.display = 'none';
      var paginationEl = document.getElementById('campusMomentsPagination');
      if (paginationEl) paginationEl.style.display = 'none';
      var aroundEl = document.getElementById('moreAroundYouContainer');
      if (aroundEl) aroundEl.innerHTML = '';
      var pubAroundEl = document.getElementById('publicMoreAroundYouContainer');
      if (pubAroundEl) pubAroundEl.innerHTML = '';
    }
  }
}

function _renderCommunityStateToDom() {
  if (typeof state === 'undefined' || !state) return;
  state._campusNeedsDomSync = false;
  _releaseCommunityUiControls({ releaseLoad: true, releaseMore: true, force: true });
  if (typeof document === 'undefined' || !document) return;

  var activeName = document.getElementById('communityActiveName');
  var activeLoc = document.getElementById('communityActiveLocation');
  var momentsContainer = document.getElementById('campusMomentsContainer');
  var loadingEl = document.getElementById('campusMomentsLoading');
  var emptyEl = document.getElementById('campusMomentsEmpty');
  var paginationEl = document.getElementById('campusMomentsPagination');
  var paginationBtn = document.getElementById('campusMomentsLoadMoreBtn');
  var viewAllText = document.getElementById('campusMomentsViewAllText');

  var currentCommId = String(state.activeCommunityId || '').trim();
  var currentCommName = _resolveActiveCommunityName();

  if (activeName) {
    activeName.textContent = currentCommName;
    activeName.dataset.communityId = currentCommId;
  }
  if (activeLoc) {
    activeLoc.textContent = state.activeCommunityLocation || state.currentGeoApprox || 'New Delhi, India';
  }
  if (loadingEl) loadingEl.style.display = 'none';
  if (paginationBtn) {
    paginationBtn.textContent = 'LOAD MORE MOMENTS ↓';
    paginationBtn.disabled = false;
  }

  if (typeof renderCommunityPulseWidget === 'function') {
    renderCommunityPulseWidget(state.campusLastPulse || null);
  }

  var moments = Array.isArray(state.campusLastLoadedMoments) ? state.campusLastLoadedMoments : [];
  if (moments.length === 0) {
    if (momentsContainer) momentsContainer.innerHTML = '';
    if (paginationEl) paginationEl.style.display = 'none';
    if (emptyEl) {
      emptyEl.style.display = 'block';
      emptyEl.innerHTML =
        '<div class="bg-zinc-950 border border-zinc-800/80 rounded-2xl p-6 text-center space-y-2 shadow-lg w-full">' +
          '<div class="text-amber-500 text-lg font-mono-tag">✦</div>' +
          '<h3 class="text-xs font-bold text-white uppercase font-mono-tag">NO RECENT MOMENTS</h3>' +
          '<p class="text-[11px] text-zinc-400 max-w-xs mx-auto">Moments captured in public communities will appear here in chronological order.</p>' +
          '<button onclick="openCameraStudio()" class="mt-2 px-4 py-2 bg-amber-500 hover:bg-amber-400 text-black font-extrabold text-[10px] rounded-xl font-mono-tag tracking-wider uppercase cursor-pointer">Capture Now 📸</button>' +
        '</div>';
    }
  } else {
    if (emptyEl) emptyEl.style.display = 'none';
    var currentMode = (state.campusMomentsViewMode === 'sequence') ? 'sequence' : 'stream';
    state.campusMomentsViewMode = currentMode;
    if (momentsContainer) {
      momentsContainer.className = (currentMode === 'sequence')
        ? 'flex gap-3 overflow-x-auto no-scrollbar pb-2 pt-1'
        : 'space-y-4 pt-1';
      if (typeof renderCommunityCards === 'function') {
        renderCommunityCards(moments, momentsContainer, currentMode);
      }
    }
    if (viewAllText) {
      viewAllText.textContent = (currentMode === 'sequence') ? 'VIEW ALL' : 'SHOW SEQUENCE';
    }
    if (paginationEl) {
      var hasMore = Boolean(state.campusFeedHasMore && state.campusFeedCursor);
      paginationEl.style.display = (currentMode === 'stream' && hasMore) ? 'block' : 'none';
    }
  }
}

function _prepareFeedTabForAuthTransition() {
  if (typeof state !== 'undefined' && state) {
    state.activeCircle = 'foryou';
    if (typeof _feedCacheOwnerId === 'function' && typeof _hasActiveAuthToken === 'function') {
      state._activeFeedSessionOwnerKey = _computeFeedSessionOwnerKey(_feedCacheOwnerId(), _hasActiveAuthToken());
    }
  }
  if (typeof document !== 'undefined' && document) {
    var feedStream = document.getElementById('feedContentStream');
    var campusStream = document.getElementById('campusContentStream');
    var globalStream = document.getElementById('globalContentStream');
    var nearbyStream = document.getElementById('nearbyContentStream');
    if (campusStream) campusStream.style.display = 'none';
    if (globalStream) globalStream.style.display = 'none';
    if (nearbyStream) nearbyStream.style.display = 'none';
    if (feedStream) {
      feedStream.style.display = 'block';
      feedStream.style.visibility = 'visible';
      feedStream.style.opacity = '1';
    }
  }
}

function _feedEnsureState(circle) {
  state.feedState = state.feedState || {};
  var key = circle || state.activeCircle || 'foryou';
  if (!state.feedState[key]) {
    state.feedState[key] = {
      nextCursor: '',
      hasMore: true,
      isLoading: false,
      loadedIds: new Set()
    };
  }
  return state.feedState[key];
}

function _feedSentinelHtml(status) {
  if (status === 'loading') {
    return '<div class="flex items-center gap-2 text-zinc-500 font-mono-tag text-xs tracking-wider animate-pulse">' +
      '<span class="w-2 h-2 rounded-full bg-amber-500 animate-ping"></span> LOADING MORE MOMENTS...' +
    '</div>';
  }
  if (status === 'end') {
    return '<div class="py-8 text-center text-zinc-600 font-mono-tag text-[11px] uppercase tracking-widest">' +
      '✦ YOU\'RE ALL CAUGHT UP ✦' +
    '</div>';
  }
  if (status === 'error') {
    return '<div class="text-center text-zinc-500 font-mono-tag text-[10px] uppercase tracking-widest">' +
      'COULDN\'T LOAD MORE · SCROLL TO RETRY' +
    '</div>';
  }
  return '<div class="text-center text-zinc-600 font-mono-tag text-[10px] uppercase tracking-widest">SCROLL FOR MORE MOMENTS</div>';
}

function _feedSetSentinelStatus(container, status) {
  if (!container || !container.querySelector) return;
  var sentinel = container.querySelector('#feedScrollSentinel');
  if (!sentinel) return;
  sentinel.innerHTML = _feedSentinelHtml(status);
}

/** Build shimmer card placeholders matching the compact For You / Nearby moment card. */
function _feedCardSkeletonHtml(count) {
  var cardHtml =
    '<div class="w-full bg-[#0b0b0d] border border-zinc-800/80 rounded-3xl p-2.5 flex flex-col gap-2 animate-pulse">' +
      '<div class="w-full aspect-[4/5] rounded-2xl bg-zinc-900/60 relative overflow-hidden">' +
        '<div class="absolute top-3 left-3 w-20 h-28 rounded-xl bg-zinc-800/80 border border-zinc-800/80"></div>' +
      '</div>' +
      '<div class="space-y-2 px-0.5 pt-1">' +
        '<div class="h-2.5 w-44 bg-zinc-800/80 rounded"></div>' +
        '<div class="h-8 w-full bg-zinc-900/80 rounded-xl"></div>' +
        '<div class="flex items-center justify-between pt-3 border-t border-white/10">' +
          '<div class="flex items-center gap-2">' +
            '<div class="w-6 h-6 rounded-full bg-zinc-800/80"></div>' +
            '<div class="space-y-1.5">' +
              '<div class="h-2 w-16 bg-zinc-800/80 rounded"></div>' +
              '<div class="h-1.5 w-10 bg-zinc-900 rounded"></div>' +
            '</div>' +
          '</div>' +
          '<div class="flex items-center gap-1.5">' +
            '<div class="h-6 w-14 rounded-full bg-zinc-800/80"></div>' +
            '<div class="w-6 h-6 rounded-full bg-zinc-800/80"></div>' +
            '<div class="w-6 h-6 rounded-full bg-zinc-800/80"></div>' +
          '</div>' +
        '</div>' +
      '</div>' +
    '</div>';
  var total = Math.max(1, Number(count) || 1);
  var out = '';
  for (var i = 0; i < total; i++) {
    out += cardHtml;
  }
  return out;
}

/** Render shared auth-expired or network/server retry state for feed containers. */
function _feedErrorStateHtml(data, retryAttrExpr, fallbackLabel) {
  if (data && (data._status === 401 || data._status === 403 || (data.error && (data.error + '').toLowerCase().includes('auth')))) {
    return (
      '<div class="flex flex-col items-center justify-center py-16 space-y-3 text-center px-6">' +
        '<div class="w-12 h-12 rounded-full bg-zinc-900 border border-zinc-800 flex items-center justify-center text-amber-500 mx-auto text-xl">🔒</div>' +
        '<h3 class="text-xs font-black text-white uppercase font-mono-tag tracking-wider">SESSION EXPIRED</h3>' +
        '<p class="text-[11px] text-zinc-400">Please log in again to see your feed.</p>' +
        '<button class="mt-2 px-5 py-2.5 bg-amber-500 hover:bg-amber-400 text-black font-extrabold text-xs rounded-xl font-mono-tag tracking-wider uppercase cursor-pointer shadow-lg active:scale-95 transition" onclick="switchScreenView(\'login\')">LOG IN</button>' +
      '</div>'
    );
  }
  var errLabel = (data && data._timeout) ? "Couldn't reach server." : (fallbackLabel || "Couldn't load Moments.");
  return (
    '<div class="flex flex-col items-center justify-center py-16 space-y-3 text-center px-6">' +
      '<div class="w-10 h-10 rounded-full bg-zinc-900 border border-zinc-800 flex items-center justify-center text-zinc-500 mx-auto text-lg">⚠</div>' +
      '<h3 class="text-xs font-black text-white uppercase font-mono-tag tracking-wider">' + errLabel + '</h3>' +
      '<p class="text-[11px] text-zinc-400">Check your connection and try again.</p>' +
      '<button class="mt-2 px-5 py-2.5 bg-zinc-800 hover:bg-zinc-700 text-white font-extrabold text-xs rounded-xl font-mono-tag tracking-wider uppercase cursor-pointer active:scale-95 transition border border-zinc-700" onclick="' + retryAttrExpr + '">TRY AGAIN</button>' +
    '</div>'
  );
}

async function loadFeedMoments(circle, isRefresh) {
  var container = document.getElementById('feedStreamContainer');
  if (!container) return;

  circle = circle || state.activeCircle || 'foryou';
  var reqCtx = _beginFeedAsyncRequest(circle, 'feed:' + circle);
  var currentOwnerId = reqCtx.currentOwnerId;
  var hasAuthToken = reqCtx.hasAuthToken;
  var feedState = reqCtx.feedState;
  if (reqCtx.ownerChanged) {
    container.innerHTML = '';
  }

  var skeletonHtml = _feedCardSkeletonHtml(2);

  if (reqCtx.ownerKey === 'auth_pending') {
    state._feedBlockedByAuthPending = true;
    feedState.nextCursor = '';
    feedState.hasMore = false;
    feedState.isLoading = false;
    if (!container.children || container.children.length === 0) {
      container.innerHTML = skeletonHtml;
    }
    return;
  }
  state._feedBlockedByAuthPending = false;

  var endpoint = '/api/feed?circle=' + encodeURIComponent(_feedApiCircle(circle)) + '&limit=20';

  var cacheKey = 'kandid_feed_cache_' + circle;
  var cachedDataStr = localStorage.getItem(cacheKey);
  var hasCache = false;
  var cacheHadContamination = false;

  if (!isRefresh && cachedDataStr) {
    try {
      var parsedCache = JSON.parse(cachedDataStr);
      if (!_isCacheOwnedBySession(parsedCache, currentOwnerId, hasAuthToken)) {
        parsedCache = null;
        localStorage.removeItem(cacheKey);
      }
      if (parsedCache && Array.isArray(parsedCache.feed) && parsedCache.feed.length > 0) {
        var cacheClusterCtx = parsedCache.clusters || parsedCache.clusters_by_id || parsedCache.clustersById || null;
        var cleanCachedFeed = _filterNonCommunityFeedPosts(parsedCache.feed, cacheClusterCtx);
        if (cleanCachedFeed.length !== parsedCache.feed.length) {
          cacheHadContamination = true;
        }
        if (cleanCachedFeed.length > 0) {
          if (cacheHadContamination) {
            try {
              parsedCache.feed = cleanCachedFeed;
              localStorage.setItem(cacheKey, JSON.stringify(parsedCache));
            } catch (e) {}
          }
          renderFeedCards(cleanCachedFeed, container, { append: false, circle: circle, clusters: cacheClusterCtx });
          hasCache = true;
        } else {
          localStorage.removeItem(cacheKey);
        }
      } else if (parsedCache) {
        localStorage.removeItem(cacheKey);
      }
    } catch(e) {
      try { localStorage.removeItem(cacheKey); } catch (rmErr) {}
    }
  }

  feedState.nextCursor = '';
  feedState.hasMore = false;
  feedState.isLoading = false;

  if (!hasCache) {
    // Show Skeleton Loaders ONLY if no cache is available
    container.innerHTML = skeletonHtml;
  }

  var data = null;
  try {
    data = await apiRequest(endpoint);
  } catch(e) {
    data = { success: false, error: e && e.message ? e.message : 'Network error', _network: true };
  }

  if (!_isFeedRequestCurrent(reqCtx)) {
    return;
  }
  if (_currentFeedSessionOwnerKey() === 'auth_pending' || state._activeFeedSessionOwnerKey === 'auth_pending') {
    return;
  }

  if (data && data.success && Array.isArray(data.feed)) {
    var netClusterCtx = data.clusters || data.clusters_by_id || data.clustersById || null;
    var cleanFeed = _filterNonCommunityFeedPosts(data.feed, netClusterCtx);
    if (window.KandidObservability) {
      window.KandidObservability.captureEvent('feed_loaded', { circle: circle, count: cleanFeed.length });
    }
    // ── STATE A: SUCCESS WITH POSTS ──────────────────────────────────
    var newDataStr = '';
    if (currentOwnerId || !hasAuthToken) {
      var cachePayload = {
        success: true,
        feed: cleanFeed.slice(0, 20),
        next_cursor: data.next_cursor || '',
        has_more: Boolean(data.has_more)
      };
      if (currentOwnerId) {
        cachePayload.user_id = currentOwnerId;
        cachePayload.cache_scope = 'user';
      } else {
        cachePayload.cache_scope = 'anonymous';
      }
      newDataStr = JSON.stringify(cachePayload);
      localStorage.setItem(cacheKey, newDataStr);
    } else {
      localStorage.removeItem(cacheKey);
    }
    if (cleanFeed.length === 0) {
      feedState.nextCursor = '';
      feedState.hasMore = false;
      // ── STATE B: SUCCESS + ZERO POSTS ────────────────────────────
      container.innerHTML = `
          <div class="flex flex-col items-center justify-center py-20 space-y-5 text-center px-6 mt-8">
            <div class="relative">
              <div class="w-20 h-20 rounded-3xl bg-amber-500/10 border border-amber-500/20 flex items-center justify-center text-4xl shadow-inner mb-2 animate-[pulse_3s_ease-in-out_infinite]">📸</div>
              <div class="absolute -top-2 -right-2 w-6 h-6 bg-amber-500 rounded-full flex items-center justify-center text-[10px] shadow-lg animate-bounce text-black font-bold">✨</div>
            </div>
            <div class="space-y-2">
              <h3 class="text-lg font-black text-white tracking-tight">Your Canvas is Empty</h3>
              <p class="text-xs text-zinc-400 max-w-[240px] mx-auto leading-relaxed">No moments in this circle yet. Be the first to drop an authentic dual-camera perspective.</p>
            </div>
            <button class="mt-4 px-6 py-3.5 bg-amber-500 hover:bg-amber-400 text-black font-extrabold text-[11px] rounded-[14px] font-mono-tag tracking-widest uppercase cursor-pointer shadow-[0_4px_20px_rgba(245,158,11,0.3)] active:scale-95 transition-all w-full max-w-[240px]" onclick="openCameraStudio()">
              CAPTURE MOMENT
            </button>
          </div>
        `;
    } else {
      feedState.nextCursor = data.next_cursor || '';
      feedState.hasMore = Boolean(data.has_more && feedState.nextCursor);
      if (!hasCache || cacheHadContamination || newDataStr !== cachedDataStr) {
        renderFeedCards(cleanFeed, container, { append: false, circle: circle, clusters: netClusterCtx });
      }
      setupFeedInfiniteScroll(container, circle);
    }
  } else {
    if (window.KandidObservability) {
      var errCat = (data && data.error) ? String(data.error).substring(0, 32) : 'load_error';
      window.KandidObservability.captureEvent('feed_load_failed', { circle: circle, error_category: errCat });
    }
    if (hasCache && data && !data.success) {
      // Silently fail if we have cache, keep cached cards
    } else {
      var safeCircle = String(circle || 'foryou').replace(/[^a-zA-Z0-9_-]/g, '') || 'foryou';
      container.innerHTML = _feedErrorStateHtml(data, "loadFeedMoments('" + safeCircle + "')", "Couldn't load Moments.");
    }
  }
}

function formatPostTime(createdStr) {
    if (!createdStr) {
        var n = new Date();
        return n.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', hour12: true });
    }
    try {
        var dt = new Date(createdStr);
        if (isNaN(dt.getTime())) {
            var n = new Date();
            return n.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', hour12: true });
        }
        return dt.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', hour12: true });
    } catch(e) {
        var n = new Date();
        return n.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit', hour12: true });
    }
}

function formatTimeAgoClean(createdStr) {
    var dt = parseMomentTimestamp(createdStr);
    if (!dt) return 'JUST NOW';
    var diffSec = Math.floor((Date.now() - dt.getTime()) / 1000);
    // Future timestamps (clock skew, a server running slightly ahead) are never
    // aged into the past: they read as "just now" until the clock catches up.
    if (diffSec < 60) return 'JUST NOW';
    var mins = Math.floor(diffSec / 60);
    if (mins < 60) return mins + ' MIN AGO';
    var hrs = Math.floor(mins / 60);
    if (hrs < 24) return hrs + ' HR AGO';
    var days = Math.floor(hrs / 24);
    if (days <= 6) return days + (days === 1 ? ' DAY AGO' : ' DAYS AGO');
    var weeks = Math.floor(days / 7);
    if (weeks < 5) return weeks + (weeks === 1 ? ' WEEK AGO' : ' WEEKS AGO');
    var months = Math.floor(days / 30);
    if (months < 12) return months + (months === 1 ? ' MONTH AGO' : ' MONTHS AGO');
    return dt.toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' }).toUpperCase();
}
window.formatTimeAgoClean = formatTimeAgoClean;

// Normalise a timestamp's zone designator before parsing. PostgreSQL returns
// timestamptz as text with a two-digit offset ("2026-11-15 04:24:07.141077+00"),
// which V8 rejects as an Invalid Date: the offset hour has no minutes. Left
// unhandled, every production card aged to "just now" forever. Only the offset
// text is rewritten, so the instant, the fractional seconds and every already
// valid notation keep their exact meaning.
function normalizeMomentTimestampZone(createdStr) {
    var str = String(createdStr).trim();
    if (!str) return '';
    if (str.indexOf(' ') !== -1 && str.indexOf('T') === -1) {
        str = str.replace(' ', 'T');
    }
    if (/[zZ]$/.test(str)) return str;              // already UTC
    if (/[+-]\d{2}:\d{2}$/.test(str)) return str;    // already an ISO offset
    // A trailing sign/digits block is only a zone when a time component
    // precedes it, so the date's own dashes are never read as an offset.
    if (!/\d{2}:\d{2}/.test(str)) return str + 'Z';
    if (/[+-]\d{4}$/.test(str)) {
        return str.replace(/([+-])(\d{2})(\d{2})$/, '$1$2:$3'); // +0530 -> +05:30
    }
    if (/[+-]\d{2}$/.test(str)) {
        return str.replace(/([+-]\d{2})$/, '$1:00');             // +00/+05 -> +00:00/+05:00
    }
    return str + 'Z';                               // naive UTC (SQLite)
}

// Single tolerant parser for every server timestamp. The API sends naive UTC
// strings ("2026-12-03 05:53:05"), PostgreSQL's two-digit offset text
// ("2026-12-03 05:53:05.123456+00") and ISO-8601 values with an explicit offset;
// a value without a zone designator is UTC, so it is parsed as UTC instead of
// being reinterpreted in the visitor's local time zone. Unusable input returns
// null and can never age a card.
function parseMomentTimestamp(createdStr) {
    if (createdStr === null || createdStr === undefined) return null;
    try {
        var str = normalizeMomentTimestampZone(createdStr);
        if (!str) return null;
        var dt = new Date(str);
        if (isNaN(dt.getTime())) return null;
        return dt;
    } catch(e) {
        return null;
    }
}
window.parseMomentTimestamp = parseMomentTimestamp;

// Compact, lowercase timestamp used beside the author handle on For You cards:
// "just now", "2m ago", "2h ago", "3d ago". Reuses the relative math in
// formatTimeAgoClean so both formatters always agree.
function formatFeedCardTime(createdStr) {
    var label = String(formatTimeAgoClean(createdStr) || '').toLowerCase();
    if (!label) return 'just now';
    if (label === 'just now') return 'just now';
    var match = label.match(/^(\d+)\s+(min|hr|day|days|week|weeks|month|months)\s+ago$/);
    var units = { min: 'm', hr: 'h', day: 'd', days: 'd', week: 'w', weeks: 'w', month: 'mo', months: 'mo' };
    if (match && units[match[2]]) return match[1] + units[match[2]] + ' ago';
    return label;
}
window.formatFeedCardTime = formatFeedCardTime;

// Live relative timestamps: one shared ticker for every feed surface. Each
// rendered card carries its server timestamp in data-created-at, so a label is
// recomputed in place - cards are never re-rendered, and only labels whose text
// actually changed are written back to the DOM.
var MOMENT_TIMESTAMP_TICK_MS = 10000;
var _momentTimestampTimer = null;

function startMomentTimestampTicker() {
    if (_momentTimestampTimer !== null) return; // never register a second timer
    if (typeof setInterval !== 'function') return;
    _momentTimestampTimer = setInterval(updateAllMomentTimestamps, MOMENT_TIMESTAMP_TICK_MS);
    window._momentTimestampInterval = _momentTimestampTimer;
}
function stopMomentTimestampTicker() {
    if (_momentTimestampTimer !== null && typeof clearInterval === 'function') {
        clearInterval(_momentTimestampTimer);
    }
    _momentTimestampTimer = null;
    window._momentTimestampInterval = null;
}
window.startMomentTimestampTicker = startMomentTimestampTicker;
window.stopMomentTimestampTicker = stopMomentTimestampTicker;

function updateAllMomentTimestamps() {
    if (typeof document !== 'undefined' && document && document.hidden) return;
    var elements = document.querySelectorAll('.moment-live-timestamp[data-created-at]');
    if (!elements || elements.length === 0) {
        stopMomentTimestampTicker(); // nothing on screen: release the timer
        return;
    }
    elements.forEach(function(el) {
        var raw = el.getAttribute('data-created-at');
        if (raw) {
            var next = el.getAttribute('data-time-style') === 'compact' ? formatFeedCardTime(raw) : formatTimeAgoClean(raw);
            if (el.textContent !== next) {
                el.textContent = next;
            }
        }
    });
    startMomentTimestampTicker();
}
window.updateAllMomentTimestamps = updateAllMomentTimestamps;

if (!window._momentTimestampTickerBound) {
    window._momentTimestampTickerBound = true;
    startMomentTimestampTicker();
    // A hidden tab stops ticking entirely and refreshes the moment it is shown
    // again, so a backgrounded feed neither burns timers nor shows stale labels.
    if (typeof document !== 'undefined' && document && typeof document.addEventListener === 'function') {
        document.addEventListener('visibilitychange', function() {
            if (document.hidden) {
                stopMomentTimestampTicker();
            } else {
                updateAllMomentTimestamps();
                startMomentTimestampTicker();
            }
        });
    }
}

function getApproxLocationString(m) {
    var raw = m.location_city || m.locationCity || m.campus || '';
    if (!raw) return 'Near Central Market';
    if (raw.toLowerCase().startsWith('near ')) {
        return raw;
    }
    return 'Near ' + raw;
}

state.currentGeoApprox = '';
// The publish payload's fix. In-memory only: never written to localStorage,
// never logged, never rendered. A moment publishes without it if the user has
// not granted location -- it simply stays out of distance-based Nearby.
state.currentGeoCoords = null;
state.currentGeoStatus = 'idle';
state._geoFixEpoch = 0;
state._geoRequestSeq = 0;
state._geoLatestValidSeq = 0;
state._geoInFlightPromise = null;
state._geoInFlightSeq = 0;
state._geoInFlightEpoch = 0;

function captureCurrentGeoLocation() {
    if (typeof _acquirePublishGeoFix === 'function') {
        return _acquirePublishGeoFix({ source: 'camera_open' });
    }
    return Promise.resolve(false);
}

function _publishGeoFields() {
    var fix = (typeof _getFreshPublishGeoFix === 'function')
        ? _getFreshPublishGeoFix()
        : state.currentGeoCoords;
    if (!fix || typeof fix.lat !== 'number' || !isFinite(fix.lat) || typeof fix.lon !== 'number' || !isFinite(fix.lon)) {
        return {};
    }
    return {
        locationCoords: fix.lat + ',' + fix.lon,
        locationAccuracy: (typeof fix.accuracy === 'number' && isFinite(fix.accuracy)) ? fix.accuracy : 0
    };
}

var _PUBLISH_GEO_MAX_AGE_MS = 300000;
var _PUBLISH_GEO_MAX_ACCURACY_M = 5000;
var _PUBLISH_GEO_TIMEOUT_MS = 8000;
var _PUBLISH_GEO_WATCHDOG_MS = 8500;

function _resetPublishGeoState() {
    state.currentGeoCoords = null;
    state.currentGeoStatus = 'idle';
    state._geoFixEpoch = (state._geoFixEpoch || 0) + 1;
    state._geoInFlightPromise = null;
    state._geoInFlightSeq = 0;
    state._geoInFlightEpoch = state._geoFixEpoch;
    state._geoLatestValidSeq = state._geoRequestSeq || 0;
}

function _normalizePublishGeoFix(rawFix) {
    if (!rawFix || typeof rawFix !== 'object') {
        return { ok: false, reason: 'invalid_coords', fix: null };
    }
    var src = rawFix.coords && typeof rawFix.coords === 'object' ? rawFix.coords : rawFix;
    var lat = (typeof src.latitude === 'number') ? src.latitude : src.lat;
    var lon = (typeof src.longitude === 'number') ? src.longitude : src.lon;
    if (typeof lat !== 'number' || !isFinite(lat) || lat < -90 || lat > 90) {
        return { ok: false, reason: 'invalid_coords', fix: null };
    }
    if (typeof lon !== 'number' || !isFinite(lon) || lon < -180 || lon > 180) {
        return { ok: false, reason: 'invalid_coords', fix: null };
    }
    var rawAcc = src.accuracy;
    var accuracy = 0;
    if (rawAcc !== null && rawAcc !== undefined) {
        if (typeof rawAcc !== 'number' || !isFinite(rawAcc) || rawAcc < 0 || rawAcc > _PUBLISH_GEO_MAX_ACCURACY_M) {
            return { ok: false, reason: 'invalid_accuracy', fix: null };
        }
        accuracy = rawAcc;
    }
    var capturedAt = (typeof rawFix.at === 'number' && isFinite(rawFix.at)) ? rawFix.at : null;
    return {
        ok: true,
        reason: 'ready',
        fix: {
            lat: lat,
            lon: lon,
            accuracy: accuracy,
            at: capturedAt
        }
    };
}

function _getFreshPublishGeoFix() {
    if (!state || !state.currentGeoCoords) return null;
    var check = _normalizePublishGeoFix(state.currentGeoCoords);
    if (!check.ok || !check.fix) {
        state.currentGeoCoords = null;
        return null;
    }
    if (check.fix.at !== null && (Date.now() - check.fix.at) >= _PUBLISH_GEO_MAX_AGE_MS) {
        state.currentGeoCoords = null;
        if (state.currentGeoStatus === 'ready') {
            state.currentGeoStatus = 'idle';
        }
        return null;
    }
    return check.fix;
}

function _publishGeoFailureSuffix(status) {
    switch (status) {
        case 'denied':
            return ' (location permission denied — excluded from Nearby)';
        case 'timeout':
            return ' (GPS timed out — excluded from Nearby)';
        case 'unsupported':
            return ' (location unsupported — excluded from Nearby)';
        case 'invalid_accuracy':
            return ' (location accuracy >5km — excluded from Nearby)';
        case 'invalid_coords':
            return ' (invalid location coordinates — excluded from Nearby)';
        default:
            return ' (location unavailable — excluded from Nearby)';
    }
}

function _acquirePublishGeoFix(opts) {
    opts = opts || {};
    var geoApi = (typeof navigator !== 'undefined' && navigator && navigator.geolocation) ? navigator.geolocation : null;
    if (!geoApi || typeof geoApi.getCurrentPosition !== 'function') {
        state.currentGeoCoords = null;
        state.currentGeoStatus = 'unsupported';
        return Promise.resolve(false);
    }

    var epoch = state._geoFixEpoch || 0;
    if (state._geoInFlightPromise && state._geoInFlightEpoch === epoch) {
        return state._geoInFlightPromise;
    }

    var seq = (state._geoRequestSeq || 0) + 1;
    state._geoRequestSeq = seq;
    state._geoInFlightSeq = seq;
    state._geoInFlightEpoch = epoch;
    if (!_getFreshPublishGeoFix()) {
        state.currentGeoStatus = 'pending';
    }

    var timeoutMs = (typeof opts.timeoutMs === 'number' && opts.timeoutMs > 0) ? opts.timeoutMs : _PUBLISH_GEO_TIMEOUT_MS;
    var watchdogMs = (typeof opts.watchdogMs === 'number' && opts.watchdogMs > timeoutMs) ? opts.watchdogMs : (timeoutMs + 500);

    var settledSync = false;
    var p = new Promise(function(resolve) {
        var settled = false;
        var timer = setTimeout(function() {
            finishFailure('timeout');
        }, watchdogMs);

        function isCurrentEpoch() {
            return (state._geoFixEpoch || 0) === epoch;
        }

        function clearInFlightIfOwner() {
            if (state._geoInFlightSeq === seq && state._geoInFlightEpoch === epoch) {
                state._geoInFlightPromise = null;
                state._geoInFlightSeq = 0;
            }
        }

        function finishSuccess(pos) {
            if (settled) return;
            settled = true;
            settledSync = true;
            if (timer) clearTimeout(timer);
            clearInFlightIfOwner();
            if (!isCurrentEpoch()) {
                resolve(false);
                return;
            }
            if (seq < (state._geoLatestValidSeq || 0)) {
                resolve(Boolean(_getFreshPublishGeoFix()));
                return;
            }
            var parsed = _normalizePublishGeoFix(pos);
            if (!parsed.ok || !parsed.fix) {
                if (seq === state._geoRequestSeq && !_getFreshPublishGeoFix()) {
                    state.currentGeoCoords = null;
                    state.currentGeoStatus = parsed.reason;
                }
                resolve(false);
                return;
            }
            state._geoLatestValidSeq = seq;
            state.currentGeoCoords = {
                lat: parsed.fix.lat,
                lon: parsed.fix.lon,
                accuracy: parsed.fix.accuracy,
                at: Date.now()
            };
            state.currentGeoStatus = 'ready';
            // City-level naming is the server's job. No third-party reverse
            // geocoder is used, so a blocked or unavailable geocoder can never
            // degrade the feed (and the CSP does not permit one).
            if (!state.currentGeoApprox && state.currentUser && state.currentUser.location_city) {
                state.currentGeoApprox = state.currentUser.location_city;
            }
            resolve(true);
        }

        function finishFailure(reason) {
            if (settled) return;
            settled = true;
            settledSync = true;
            if (timer) clearTimeout(timer);
            clearInFlightIfOwner();
            if (!isCurrentEpoch()) {
                resolve(false);
                return;
            }
            // Ignore late error/timeout from an older request once a newer
            // request was launched or a newer valid fix already landed.
            if (seq !== state._geoRequestSeq || seq < (state._geoLatestValidSeq || 0)) {
                resolve(Boolean(_getFreshPublishGeoFix()));
                return;
            }
            if (reason === 'denied') {
                state.currentGeoCoords = null;
                state.currentGeoStatus = 'denied';
                resolve(false);
                return;
            }
            if (_getFreshPublishGeoFix()) {
                state.currentGeoStatus = 'ready';
                resolve(true);
                return;
            }
            state.currentGeoCoords = null;
            state.currentGeoStatus = reason;
            resolve(false);
        }

        try {
            geoApi.getCurrentPosition(
                finishSuccess,
                function(err) {
                    var code = err && typeof err.code === 'number' ? err.code : 2;
                    var reason = code === 1 ? 'denied' : (code === 3 ? 'timeout' : 'unavailable');
                    finishFailure(reason);
                },
                { enableHighAccuracy: false, timeout: timeoutMs, maximumAge: _PUBLISH_GEO_MAX_AGE_MS }
            );
        } catch (err) {
            finishFailure('unavailable');
        }
    });

    if (!settledSync && state._geoInFlightSeq === seq && state._geoInFlightEpoch === epoch) {
        state._geoInFlightPromise = p;
    }
    return p;
}

function _awaitPublishGeoFix() {
    if (_getFreshPublishGeoFix()) {
        state.currentGeoStatus = 'ready';
        return Promise.resolve(true);
    }
    var epoch = state._geoFixEpoch || 0;
    var active = (state._geoInFlightPromise && state._geoInFlightEpoch === epoch)
        ? state._geoInFlightPromise
        : _acquirePublishGeoFix({ source: 'publish', timeoutMs: _PUBLISH_GEO_TIMEOUT_MS, watchdogMs: _PUBLISH_GEO_WATCHDOG_MS });

    return new Promise(function(resolve) {
        var guardDone = false;
        var guardTimer = setTimeout(function() {
            if (guardDone) return;
            guardDone = true;
            var freshFix = _getFreshPublishGeoFix();
            if (!freshFix && state.currentGeoStatus === 'pending') {
                state.currentGeoCoords = null;
                state.currentGeoStatus = 'timeout';
            }
            resolve(Boolean(freshFix));
        }, _PUBLISH_GEO_WATCHDOG_MS);

        Promise.resolve(active).then(function(ok) {
            if (guardDone) return;
            guardDone = true;
            if (guardTimer) clearTimeout(guardTimer);
            resolve(Boolean(ok && _getFreshPublishGeoFix()));
        }, function() {
            if (guardDone) return;
            guardDone = true;
            if (guardTimer) clearTimeout(guardTimer);
            resolve(false);
        });
    });
}

// =====================================================================
// COUNT-FREE COLLECTIVE REACTIONS
// Feed cards show who reacted (real user avatars) and the reaction emojis.
// Numeric reaction counts are never rendered inside this component.
// =====================================================================
function collectiveReactionPillHtml(reactionUsers, reactionEmojis, myReaction) {
  var people = Array.isArray(reactionUsers) ? reactionUsers : [];
  if (!people.length) return '';

  var emojis = [];
  var sourceEmojis = Array.isArray(reactionEmojis) ? reactionEmojis : [];
  var i;
  for (i = 0; i < sourceEmojis.length; i++) {
    var value = String(sourceEmojis[i] || '');
    if (value && emojis.indexOf(value) === -1 && emojis.length < 3) emojis.push(value);
  }
  if (!emojis.length) {
    for (i = 0; i < people.length; i++) {
      var own = String((people[i] && people[i].emoji) || '');
      if (own && emojis.indexOf(own) === -1 && emojis.length < 3) emojis.push(own);
    }
  }

  var stackHtml = '';
  for (i = 0; i < people.length; i++) {
    var person = people[i] || {};
    var handle = String(person.handle || '');
    var initial = (handle.replace(/^@/, '').charAt(0) || 'K').toUpperCase();
    var avatarInner = person.avatar_url
      ? '<img src="' + escapeHtml(person.avatar_url) + '" alt="" loading="lazy">'
      : '<span class="collective-reaction-avatar-initial">' + escapeHtml(initial) + '</span>';
    stackHtml += '<span class="collective-reaction-avatar" title="' +
      escapeHtml(handle ? '@' + handle : String(person.name || '')) + '">' + avatarInner + '</span>';
  }

  var emojiHtml = '';
  for (i = 0; i < emojis.length; i++) {
    emojiHtml += '<span class="collective-reaction-emoji">' + escapeHtml(emojis[i]) + '</span>';
  }

  return '<div class="collective-reaction-pill' + (myReaction ? ' is-reacted' : '') + '" role="img" aria-label="People reacted to this moment">' +
    '<span class="collective-reaction-stack">' + stackHtml + '</span>' +
    (emojiHtml ? '<span class="collective-reaction-emojis">' + emojiHtml + '</span>' : '') +
  '</div>';
}
window.collectiveReactionPillHtml = collectiveReactionPillHtml;

// Re-render every mounted card's pill for one post from server data.
function updateCollectiveReactionPills(postId, payload) {
  if (!postId || !payload) return;
  var slots = document.querySelectorAll('[data-reaction-slot]');
  for (var i = 0; i < slots.length; i++) {
    if (slots[i].getAttribute('data-reaction-slot') !== String(postId)) continue;
    slots[i].innerHTML = collectiveReactionPillHtml(payload.reaction_users, payload.reaction_emojis, payload.my_reaction);
  }
}
window.updateCollectiveReactionPills = updateCollectiveReactionPills;

function renderFeedCards(moments, container, options) {
  options = options || {};
  var append = options.append === true;
  var explicitCircle = options.circle ? String(options.circle).trim().toLowerCase() : '';
  var circle = explicitCircle || state.activeCircle || 'foryou';
  var containerId = (container && container.id) ? String(container.id) : '';
  var isCommunityContainer = (containerId === 'livePulseMomentsContainer' || containerId === 'collectiveMemoryMomentsContainer');
  // The count-free compact card is used by the personal feeds that ask for it
  // explicitly: For You and Nearby. Option-less / legacy callers keep the
  // community-aware layout below even when state.activeCircle is 'foryou', and
  // a For You render must never compact the Nearby container.
  var isCompactCard = Boolean(
    !options.communityContext &&
    !isCommunityContainer &&
    (explicitCircle === 'nearby' ||
      (explicitCircle === 'foryou' && containerId !== 'nearbyMomentsContainer'))
  );
  var isPersonalFeedContext = Boolean(
    !options.communityContext &&
    !isCommunityContainer &&
    (explicitCircle === 'foryou' || explicitCircle === 'nearby' ||
      (!explicitCircle && String(circle).toLowerCase() !== 'campus' && String(circle).toLowerCase() !== 'community'))
  );
  // Nearby keeps the compact card but must say how far away a moment is. The
  // label is server-authored (city + a coarse distance bucket, or "Same city")
  // so no coordinate or raw distance can reach the DOM.
  var isNearbyCard = Boolean(!options.communityContext && !isCommunityContainer && explicitCircle === 'nearby');
  var feedState = _feedEnsureState(options.communityContext ? '__community_context__' : circle);
  var knownIds = new Set();

  if (append) {
    if (container.querySelectorAll) {
      var existingCards = container.querySelectorAll('[data-post-id]');
      for (var ei = 0; ei < existingCards.length; ei++) {
        var eid = existingCards[ei].dataset ? existingCards[ei].dataset.postId : '';
        if (eid) knownIds.add(String(eid));
      }
    }
  } else {
    container.innerHTML = '';
    feedState.loadedIds = new Set();
  }

  if (options.communityContext && typeof _recordKnownClustersFromPosts === 'function') {
    _recordKnownClustersFromPosts(moments, options);
  }

  var renderClusterCtx = options.clusters || options.clusters_by_id || options.clustersById || null;
  var momentsToRender = (isPersonalFeedContext && typeof _filterNonCommunityFeedPosts === 'function')
    ? _filterNonCommunityFeedPosts(moments, renderClusterCtx)
    : (Array.isArray(moments) ? moments : []);

  momentsToRender.forEach(function(m, cardIdx) {
    var postId = m && m.id ? String(m.id) : '';
    if (postId && (feedState.loadedIds.has(postId) || knownIds.has(postId))) return;
    var card = document.createElement('article');
    // Compact variant (For You and Nearby): tighter padding and card gap, no
    // reserved label row, no divider above the footer.
    card.className = isCompactCard
      ? 'bg-[#0b0b0d] border border-zinc-800/80 rounded-3xl p-2.5 flex flex-col gap-2 shadow-2xl relative kandid-card'
      : 'bg-[#0b0b0d] border border-zinc-800/80 rounded-3xl p-3.5 flex flex-col gap-3 shadow-2xl relative kandid-card';
    card.dataset.postId = m.id;

    var authorHandle = escapeHtml(m.author_handle || m.user_handle || 'kindid.creator');
    var explicitCommName = String(m.community_name || m.primary_community_name || '').trim();
    var explicitCommId = String(m.primary_community_id || m.context_community_id || m.community_id || '').trim();
    var contextCommName = (options.communityContext && options.communityName) ? String(options.communityName).trim() : '';
    var isGenuineCommunityCard = Boolean(!isPersonalFeedContext && (explicitCommName || explicitCommId || contextCommName));

    var headerLabelText = '';
    var commTarget = '';
    if (isGenuineCommunityCard) {
      var rawComm = explicitCommName || contextCommName || explicitCommId;
      var cleanCommName = rawComm.replace(/^Near\s+/i, '').trim();
      headerLabelText = escapeHtml(cleanCommName.toUpperCase());
      commTarget = explicitCommName || contextCommName || explicitCommId;
    } else {
      var isPlaceholderLocation = function(val) {
        if (!val) return true;
        var norm = String(val).replace(/^Near\s+/i, '').trim().toUpperCase();
        return norm === 'INDEPENDENT CREATOR / CITY' ||
               norm === 'CENTRAL CAMPUS' ||
               norm === 'NORTH CITY COMMUNITY' ||
               norm === 'QUAD · NORTH CITY COMMUNITY';
      };
      var rawLoc = String(m.location_city || m.locationCity || '').trim();
      if (isPlaceholderLocation(rawLoc)) {
        rawLoc = String(m.campus || '').trim();
      }
      if (isPlaceholderLocation(rawLoc)) {
        rawLoc = '';
      }
      var cleanLoc = rawLoc.replace(/^Near\s+/i, '').trim();
      if (!cleanLoc && m.region && String(m.region).trim().toLowerCase() !== 'all') {
        cleanLoc = String(m.region).trim();
      }
      headerLabelText = escapeHtml((cleanLoc || 'AROUND YOU').toUpperCase());
      commTarget = '';
    }
    var timeAgo = escapeHtml(m.created_at ? formatTimeAgoClean(m.created_at) : (m.timeAgo || m.time_ago || 'JUST NOW').toUpperCase());
    // Compact card: no community label row at all (no reserved space); the
    // lowercase timestamp lives in the footer, beside the author handle.
    var cardTime = isCompactCard
      ? escapeHtml((m.created_at || m.createdAt) ? formatFeedCardTime(m.created_at || m.createdAt) : formatFeedCardTime(m.timeAgo || m.time_ago || ''))
      : '';
    var rawCaption = String(m.caption || '').trim();
    var captionHtml = rawCaption
      ? '<p class="text-[12px] text-zinc-200 font-normal leading-relaxed">"' + escapeHtml(rawCaption) + '"</p>'
      : '';

    var avatarSrc = m.avatar_url;
    var avatarLetter = escapeHtml((m.author_handle || m.user_handle || 'K').replace(/^@/, '').charAt(0).toUpperCase() || 'K');
    var avatarHtml = avatarSrc
      ? '<img src="' + escapeHtml(avatarSrc) + '" alt="" class="w-full h-full object-cover" loading="lazy" decoding="async" onerror="this.style.display=\'none\';var fb=this.nextElementSibling;if(fb)fb.style.display=\'flex\';">' +
        '<span style="display:none;" class="w-full h-full items-center justify-center text-[9px] font-mono-tag font-bold text-zinc-300">' + avatarLetter + '</span>'
      : '<span class="w-full h-full flex items-center justify-center text-[9px] font-mono-tag font-bold text-zinc-300">' + avatarLetter + '</span>';

    // Count-free: real reactors and their emojis, never a numeric count.
    if (!Array.isArray(m.reaction_users)) {
      m.reaction_users = [];
      m.reaction_emojis = [];
      m.my_reaction = '';
    }
    var reactionPillHtml = collectiveReactionPillHtml(m.reaction_users, m.reaction_emojis, m.my_reaction);

    var mainImgSrc = kandidCloudinaryFeedUrl(m.main_img || m.mainImg || '', KANDID_FEED_MAIN_MAX_WIDTH);
    var pipImgSrc = kandidCloudinaryFeedUrl(m.pip_img || m.pipImg || '', KANDID_FEED_PIP_MAX_WIDTH);

    var audioUrl = m.audio_url || m.audioData || '';
    var audioDurationLabel = escapeHtml(m.audio_duration || '3.0s') + ' · Ambient Sound';
    var audioPlayerBarHtml = audioUrl ?
      '<div class="bg-zinc-900/80 border border-white/[.06] rounded-xl px-3 py-1.5 flex items-center justify-between gap-2 shadow-inner">' +
        '<div class="flex items-center gap-1.5 min-w-0">' +
          '<span class="text-amber-400/90 text-[11px] shrink-0" aria-hidden="true">♬</span>' +
          '<span class="text-[10px] text-zinc-300 font-mono-tag font-medium tracking-wide truncate">' + audioDurationLabel + '</span>' +
        '</div>' +
        '<button type="button" class="px-2.5 py-1 bg-amber-500 hover:bg-amber-400 active:scale-95 text-black font-extrabold text-[10px] font-mono-tag rounded-md flex items-center gap-1 transition shadow-sm cursor-pointer shrink-0 whitespace-nowrap" aria-label="Play ambient sound" onclick="event.stopPropagation(); playFeedAudio(\'' + jsAttr(audioUrl) + '\')">' +
          '<span>▶ Play</span>' +
        '</button>' +
      '</div>' : '';

    var motionUrl = m.motion_url || m.motionData || '';
    var liveBadgeHtml = motionUrl ?
      '<div class="live-motion-badge absolute top-3 right-3 px-2 py-0.5 rounded-full bg-black/70 apple-blur border border-amber-500/40 text-[8px] font-extrabold text-amber-400 font-mono-tag tracking-wider uppercase flex items-center gap-1.5 pointer-events-none z-10 shadow-lg">' +
        '<span class="w-1.5 h-1.5 rounded-full bg-amber-500 animate-pulse"></span> LIVE' +
      '</div>' : '';

    var motionVideoHtml = motionUrl ?
      '<video src="' + escapeHtml(motionUrl) + '" playsinline loop muted class="live-moment-video absolute inset-0 w-full h-full object-cover z-[5]" style="display:none;"></video>' : '';

    // Strict Isolation: Personal/Global Feed moments never render Community I WAS THERE or Perspective actions
    var clusterBadgeHtml = '';
    var iWasThereHtml = '';

    if (m && m.id) {
      if (!state.momentCache) state.momentCache = {};
      state.momentCache[m.id] = m;
    }

    var footerClass = isCompactCard
      ? 'flex items-center justify-between gap-2 mt-2.5 pt-3 border-t border-white/10'
      : 'flex items-center justify-between pt-2 border-t border-zinc-900';
    var timestampHtml = '<span class="text-[10px] text-zinc-500 font-mono-tag uppercase select-none shrink-0 whitespace-nowrap moment-live-timestamp" data-created-at="' + escapeHtml(m.created_at || m.createdAt || '') + '">' + timeAgo + '</span>';
    var compactTimestampHtml = '<span class="text-[10px] text-zinc-500 select-none shrink-0 whitespace-nowrap moment-live-timestamp" data-time-style="compact" data-created-at="' + escapeHtml(m.created_at || m.createdAt || '') + '">' + cardTime + '</span>';
    // Compact cards (For You and Nearby) drop the label row entirely, so Nearby
    // no longer renders its location header or any community/space chrome.
    var metaBannerHtml = isCompactCard
      ? ''
      : '<div class="flex items-center justify-between text-[10px] font-mono-tag select-none">' +
          (commTarget
            ? '<div class="font-bold tracking-wider uppercase text-amber-400">' +
                '<button type="button" onclick="event.stopPropagation(); openCampusPage(\'' + jsAttr(commTarget) + '\')" class="hover:text-amber-300 transition cursor-pointer" title="Open Community Page"><span>' + headerLabelText + '</span></button>' +
              '</div>'
            : '<div class="font-medium tracking-wider uppercase text-zinc-400">' +
                '<span class="inline-flex items-center gap-1"><span aria-hidden="true">⌖</span><span>' + headerLabelText + '</span></span>' +
              '</div>') +
          (isCompactCard ? '' : timestampHtml) +
        '</div>';
    var authorAvatarHtml =
      '<div class="w-6 h-6 ' + (isCompactCard ? 'shrink-0 ' : '') + 'rounded-full bg-zinc-800 overflow-hidden border border-zinc-700 flex items-center justify-center text-[9px]">' +
        avatarHtml +
      '</div>';
    var authorLinkHtml =
      '<div class="' + (isCompactCard ? 'min-w-0 flex-1 ' : '') + 'flex items-center gap-2 cursor-pointer" onclick="event.stopPropagation(); openUserProfile(\'' + jsAttr(m.user_id || '') + '\')">' +
        authorAvatarHtml +
        '<span class="' + (isCompactCard ? 'min-w-0 truncate ' : '') + 'text-[11px] text-zinc-300 font-medium">@' + authorHandle + '</span>' +
      '</div>';
    // Compact author block: the avatar sits beside a vertical stack of the
    // @handle and the compact timestamp, so the handle keeps a full line on
    // narrow screens instead of sharing one row with the time.
    var compactAuthorHtml =
      '<div class="min-w-0 flex-1 flex items-center gap-2 cursor-pointer" onclick="event.stopPropagation(); openUserProfile(\'' + jsAttr(m.user_id || '') + '\')">' +
        authorAvatarHtml +
        '<div class="min-w-0 flex flex-col leading-tight">' +
          '<span class="min-w-0 truncate text-[11px] text-zinc-300 font-semibold">@' + authorHandle + '</span>' +
          compactTimestampHtml +
        '</div>' +
      '</div>';
    var footerAuthorHtml = isCompactCard ? compactAuthorHtml : authorLinkHtml;

    var mainLazyAttr = (!append && cardIdx < 2) ? '' : ' loading="lazy"';
    var mainImgAttr = mainImgSrc
      ? 'src="' + escapeHtml(mainImgSrc) + '"' + mainLazyAttr + ' decoding="async" style="opacity:1;" onload="this.style.opacity=\'1\';var fb=this.nextElementSibling;if(fb)fb.style.display=\'none\';" onerror="this.style.opacity=\'0\';var fb=this.nextElementSibling;if(fb)fb.style.display=\'flex\';"'
      : 'style="opacity:0;"';
    var mainFallbackHtml =
      '<div class="feed-img-fallback absolute inset-0 items-center justify-center pointer-events-none text-zinc-700" style="display:' + (mainImgSrc ? 'none' : 'flex') + ';" aria-hidden="true">' +
        '<svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">' +
          '<path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"></path>' +
          '<circle cx="12" cy="13" r="4"></circle>' +
        '</svg>' +
      '</div>';
    var pipImgAttr = pipImgSrc
      ? 'src="' + escapeHtml(pipImgSrc) + '" loading="lazy" decoding="async" style="opacity:1;" onload="this.style.opacity=\'1\';var fb=this.nextElementSibling;if(fb)fb.style.display=\'none\';" onerror="this.style.opacity=\'0\';var fb=this.nextElementSibling;if(fb)fb.style.display=\'flex\';"'
      : 'style="opacity:0;"';
    var pipFallbackHtml =
      '<div class="feed-pip-fallback absolute inset-0 items-center justify-center pointer-events-none text-zinc-700" style="display:' + (pipImgSrc ? 'none' : 'flex') + ';" aria-hidden="true">' +
        '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">' +
          '<path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"></path>' +
          '<circle cx="12" cy="13" r="4"></circle>' +
        '</svg>' +
      '</div>';

    card.innerHTML =
      '<div class="w-full aspect-[4/5] bg-black rounded-2xl relative overflow-hidden border border-zinc-800/80 shadow-inner group select-none moment-viewport-stage cursor-pointer">' +
        liveBadgeHtml +
        motionVideoHtml +
        '<img ' + mainImgAttr + ' class="w-full h-full object-cover main-stage-img" alt="Moment Photo">' +
        mainFallbackHtml +
        '<div class="sub-camera-pip absolute top-3 left-3 w-20 h-28 rounded-xl overflow-hidden border-2 border-white/20 shadow-2xl bg-black cursor-pointer z-10 active:scale-95 transition-transform" title="Tap to Swap Optics">' +
          '<img ' + pipImgAttr + ' class="w-full h-full object-cover pip-sub-img" alt="Selfie Photo">' +
          pipFallbackHtml +
        '</div>' +
        (isNearbyCard && m.location_label
          ? '<div class="nearby-distance-chip absolute bottom-3 left-3 z-10 inline-flex items-center gap-1 px-2 py-1 rounded-md bg-black/70 backdrop-blur-md border border-amber-500/30 text-[9px] font-mono-tag font-bold tracking-wider uppercase text-amber-300 select-none">' +
              '<span aria-hidden="true">⌖</span><span>' + escapeHtml(String(m.location_label)) + '</span>' +
            '</div>'
          : '') +
        clusterBadgeHtml +
        '<div class="double-tap-burst">🔥</div>' +
      '</div>' +

      '<div class="' + (isCompactCard ? 'space-y-1.5 px-0.5' : 'space-y-2 px-0.5') + '">' +
        metaBannerHtml +

        captionHtml +

        audioPlayerBarHtml +

        '<div class="' + footerClass + '">' +
          footerAuthorHtml +

          '<div class="' + (isCompactCard ? 'shrink-0 ' : '') + 'flex items-center gap-1.5">' +
            '<div class="collective-reaction-slot" data-reaction-slot="' + escapeHtml(String(m.id || '')) + '" onclick="event.stopPropagation();">' + reactionPillHtml + '</div>' +
            '<button type="button" onclick="event.stopPropagation(); openStoryShareModal(\'' + m.id + '\')" class="inline-flex items-center justify-center w-6 h-6 shrink-0 rounded-full bg-zinc-900/60 border border-zinc-700 text-white transition cursor-pointer active:scale-95 shadow-sm" title="Share Moment" aria-label="Share">' +
              '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="M4 12v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8"/><polyline points="16 6 12 2 8 6"/><line x1="12" y1="2" x2="12" y2="15"/></svg>' +
            '</button>' +
            iWasThereHtml +
            '<div class="relative flex items-center gap-1 reaction-control-container">' +
              '<button class="mood-react-btn react-trigger-btn" title="React to Post" aria-label="React to Post">' +
                '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" class="mood-glyph" aria-hidden="true" focusable="false">' +
                  '<circle cx="12" cy="12" r="9.5" fill="rgba(245, 158, 11, 0.08)" stroke="currentColor" stroke-width="1.6"></circle>' +
                  '<circle cx="9" cy="10" r="1.2" fill="currentColor"></circle>' +
                  '<circle cx="15" cy="10" r="1.2" fill="currentColor"></circle>' +
                  '<path d="M8.5 14.5C10 16.5 14 16.5 15.5 14.5" stroke-linecap="round" stroke-width="1.6"></path>' +
                '</svg>' +
              '</button>' +
            '</div>' +
          '</div>' +
        '</div>' +
      '</div>';

    if (postId) {
      feedState.loadedIds.add(postId);
      knownIds.add(postId);
    }
    container.appendChild(card);
    attachCardInteractions(card, m);
  });

  var sentinel = container.querySelector ? container.querySelector('#feedScrollSentinel') : null;
  if (sentinel && sentinel.parentNode === container) {
    container.appendChild(sentinel);
  }
  updateAllMomentTimestamps();
}

function setupFeedInfiniteScroll(container, circle) {
  if (!container) return;
  circle = circle || state.activeCircle || 'foryou';
  var feedState = _feedEnsureState(circle);

  var sentinel = container.querySelector ? container.querySelector('#feedScrollSentinel') : null;
  if (!sentinel) {
    sentinel = document.createElement('div');
    sentinel.id = 'feedScrollSentinel';
    sentinel.className = 'w-full py-6 flex items-center justify-center min-h-[60px]';
    sentinel.innerHTML = _feedSentinelHtml('ready');
  }
  // The sentinel must stay below the newest appended card.
  container.appendChild(sentinel);
  _feedSetSentinelStatus(container, feedState.hasMore ? 'ready' : 'end');

  if (typeof IntersectionObserver !== 'undefined') {
    if (container._feedObserver && container._feedObserver.disconnect) {
      container._feedObserver.disconnect();
    }
    container._feedObserver = new IntersectionObserver(function(entries) {
      var visible = false;
      for (var i = 0; i < entries.length; i++) {
        if (entries[i].isIntersecting) visible = true;
      }
      if (!visible) return;
      if (state.activeScreen !== 'feed') return;
      if ((state.activeCircle || 'foryou') !== circle) return;
      loadMoreFeedMoments(circle);
    }, { root: null, rootMargin: '400px', threshold: 0.1 });
    container._feedObserver.observe(sentinel);
  }

  container._feedScrollCircle = circle;
  if (!container._feedScrollFallbackBound) {
    container._feedScrollFallbackBound = true;
    var scrollHost = document.getElementById('mainViewport') || window;
    if (scrollHost && scrollHost.addEventListener) {
      scrollHost.addEventListener('scroll', function() {
        var activeCircle = container._feedScrollCircle || (state.activeCircle || 'foryou');
        if (state.activeScreen !== 'feed') return;
        if ((state.activeCircle || 'foryou') !== activeCircle) return;
        clearTimeout(container._feedScrollTimer);
        container._feedScrollTimer = setTimeout(function() {
          loadMoreFeedMoments(activeCircle);
        }, 140);
      }, { passive: true });
    }
  }
}

async function loadMoreFeedMoments(circle) {
  circle = circle || state.activeCircle || 'foryou';
  var feedState = _feedEnsureState(circle);
  if (!feedState || feedState.isLoading || !feedState.hasMore || !feedState.nextCursor) return;

  var container = document.getElementById('feedStreamContainer');
  if (!container) return;
  if (state.activeScreen !== 'feed') return;
  if ((state.activeCircle || 'foryou') !== circle) return;

  var requestedCursor = feedState.nextCursor;
  var reqCtx = {
    ownerKey: _currentFeedSessionOwnerKey(),
    sessionEpoch: _getFeedSessionEpoch(),
    channel: 'feedMore:' + circle,
    requestGen: _nextFeedRequestGen('feedMore:' + circle),
    reloadChannel: 'feed:' + circle,
    reloadGen: _getFeedRequestGen('feed:' + circle),
    circle: circle,
    feedState: feedState,
    requestedCursor: requestedCursor
  };
  feedState.isLoading = true;
  _feedSetSentinelStatus(container, 'loading');

  var endpoint = '/api/feed?circle=' + encodeURIComponent(_feedApiCircle(circle)) +
    '&limit=20&cursor=' + encodeURIComponent(requestedCursor);

  var data = null;
  try {
    data = await apiRequest(endpoint);
  } catch(e) {
    data = { success: false, error: e && e.message ? e.message : 'Network error', _network: true };
  } finally {
    feedState.isLoading = false;
  }

  if (!_isFeedRequestCurrent(reqCtx)) return;

  if (data && data.success && Array.isArray(data.feed)) {
    var moreClusterCtx = data.clusters || data.clusters_by_id || data.clustersById || null;
    var cleanMoreFeed = _filterNonCommunityFeedPosts(data.feed, moreClusterCtx);
    if (cleanMoreFeed.length > 0) {
      renderFeedCards(cleanMoreFeed, container, { append: true, circle: circle, clusters: moreClusterCtx });
    }
    feedState.nextCursor = data.next_cursor || '';
    feedState.hasMore = Boolean(data.has_more && feedState.nextCursor && data.feed.length > 0);
    setupFeedInfiniteScroll(container, circle);
    _feedSetSentinelStatus(container, feedState.hasMore ? 'ready' : 'end');
  } else {
    _feedSetSentinelStatus(container, 'error');
  }
}

function attachCardInteractions(card, momentData) {
  var stage = card.querySelector('.moment-viewport-stage');
  var pip = card.querySelector('.sub-camera-pip');
  var mainImg = card.querySelector('.main-stage-img');
  var pipImg = card.querySelector('.pip-sub-img');
  var burst = card.querySelector('.double-tap-burst');
  var reactBtn = card.querySelector('.react-trigger-btn');
  var reactContainer = card.querySelector('.reaction-control-container');
  var videoEl = card.querySelector('.live-moment-video');

  // Live Photo Hold to Play
  if (videoEl && stage) {
    var startLivePlay = function(e) {
      if (e.target.closest('.sub-camera-pip')) return;
      videoEl.style.display = 'block';
      videoEl.play().catch(function(){});
      playTactileFeedback('shutter');
      if (momentData.audio_url) {
        playFeedAudio(momentData.audio_url);
      }
    };
    var stopLivePlay = function() {
      videoEl.pause();
      videoEl.style.display = 'none';
    };

    stage.addEventListener('mousedown', startLivePlay);
    stage.addEventListener('mouseup', stopLivePlay);
    stage.addEventListener('mouseleave', stopLivePlay);
    stage.addEventListener('touchstart', startLivePlay, { passive: true });
    stage.addEventListener('touchend', stopLivePlay, { passive: true });
  }

  if (pip && mainImg && pipImg) {
    // Delivery URLs are width-bounded per role, so swapping the two <img> src
    // values directly would show the 360px PiP transform full-stage. Rebuild
    // each role from the unmodified moment URLs instead.
    var rawMainSrc = momentData.main_img || momentData.mainImg || '';
    var rawPipSrc = momentData.pip_img || momentData.pipImg || '';
    var opticsSwapped = false;
    var applyOpticImg = function(imgEl, nextUrl) {
      var fb = imgEl.nextElementSibling;
      if (nextUrl) {
        imgEl.src = nextUrl;
        if (imgEl.style) imgEl.style.opacity = '1';
        if (fb && fb.style) fb.style.display = 'none';
      } else {
        if (typeof imgEl.removeAttribute === 'function') imgEl.removeAttribute('src');
        if (imgEl.style) imgEl.style.opacity = '0';
        if (fb && fb.style) fb.style.display = 'flex';
      }
    };
    pip.addEventListener('click', function(e) {
      e.stopPropagation();
      opticsSwapped = !opticsSwapped;
      var nextMainUrl = kandidCloudinaryFeedUrl(opticsSwapped ? rawPipSrc : rawMainSrc, KANDID_FEED_MAIN_MAX_WIDTH);
      var nextPipUrl = kandidCloudinaryFeedUrl(opticsSwapped ? rawMainSrc : rawPipSrc, KANDID_FEED_PIP_MAX_WIDTH);
      applyOpticImg(mainImg, nextMainUrl);
      applyOpticImg(pipImg, nextPipUrl);
    });
  }

  var lastTap = 0;
  if (stage) {
    stage.addEventListener('click', function(e) {
      if (e.target.closest('.sub-camera-pip')) return;
      var now = Date.now();
      if (now - lastTap < 300) {
        if (burst) {
          burst.classList.add('animate');
          setTimeout(function() { burst.classList.remove('animate'); }, 600);
        }
        triggerReaction(momentData.id || card.dataset.postId, '🔥', reactBtn);
      }
      lastTap = now;
    });
  }

  if (reactBtn && reactContainer) {
    reactBtn.addEventListener('click', function(e) {
      e.stopPropagation();
      var existing = reactContainer.querySelector('.reaction-popover-menu');
      if (existing) {
        existing.remove();
        return;
      }
      var pop = document.createElement('div');
      pop.className = 'reaction-popover-menu';
      var emojis = ['🔥', '⚡', '😮', '❤️', '👏', '☕'];
      emojis.forEach(function(em) {
        var btn = document.createElement('button');
        btn.className = 'reaction-popover-emoji';
        btn.textContent = em;
        btn.addEventListener('click', function(ev) {
          ev.stopPropagation();
          pop.remove();
          triggerReaction(momentData.id || card.dataset.postId, em, reactBtn);
        });
        pop.appendChild(btn);
      });

      var selfieBtn = document.createElement('button');
      selfieBtn.className = 'reaction-popover-emoji text-sm bg-amber-500/20 border border-amber-500/40 rounded-lg flex items-center justify-center';
      selfieBtn.textContent = '🤳';
      selfieBtn.title = 'Selfie Reaction';
      selfieBtn.addEventListener('click', function(ev) {
        ev.stopPropagation();
        pop.remove();
        openRealmojiCapture(momentData.id || card.dataset.postId);
      });
      pop.appendChild(selfieBtn);

      reactContainer.appendChild(pop);
    });
  }
}

async function triggerReaction(postId, emoji, btnEl) {
  playTactileFeedback('xp');
  var data = await apiRequest('/api/react', {
    method: 'POST',
    body: JSON.stringify({ postId: postId, emoji: emoji })
  });
  // Same reaction request as before; the pill re-renders from the server's
  // authoritative reactor list so the viewer's own state stays accurate. The
  // success toast is emitted only after the server confirms the write, so a
  // rejected reaction is never announced as applied.
  if (data && data.success) {
    showToast('Reacted ' + emoji + ' ✦');
    updateCollectiveReactionPills(postId, data);
  } else {
    showToast((data && data.error) ? data.error : 'Reaction could not be saved');
  }
}

// =====================================================================



// =====================================================================
// KINDID DUAL SEQUENTIAL CAMERA & UNIVERSAL 3.0S WAV AUDIO ENGINE
// =====================================================================
state.capturedMomentData = null;
state.cameraCircle = 'campus';
state.cameraFacingMode = 'environment';
state.mainMediaStream = null;
state.pipMediaStream = null;
state.audioStream = null;
state.recordedAudioDataUrl = '';
state.reviewCameraContext = null;
state.reviewJoinedCommunities = [];
state.reviewDestinationMode = 'personal';
state.reviewCommunitiesLoading = false;
state.reviewCommunitiesError = '';
state.reviewContextRequestId = 0;
state.reviewCommunityPickerQuery = '';
state.reviewCommunityPickerLimit = 20;

function setupCameraStudio() {
  // PHASE 1.2: #mainShutterTrigger opens the Feed camera through its inline
  // onclick="openCameraStudio()" (index.html) ONLY. The duplicate addEventListener
  // registered here made a single dock tap run KandidCameraEngine.initialize()
  // twice concurrently, racing two getUserMedia flows and orphaning the losing
  // live stream (cumulative camera-session leak on the NORMAL/Feed path only).
  var momentCapture = document.getElementById('momentCaptureTriggerBtn');
  if (momentCapture) momentCapture.addEventListener('click', openCameraStudio);
}

async function openCameraStudio() {
  var modal = document.getElementById('cameraStudioModal');
  if (!modal) return;
  modal.style.display = 'flex';

  if (window.KandidObservability) {
    var camSrc = (state.cameraContext && state.cameraContext.source) ? state.cameraContext.source : 'dock';
    window.KandidObservability.captureEvent('camera_opened', { source: camSrc });
  }

  captureCurrentGeoLocation();

  state.cameraFacingMode = 'environment';
  // Await hardware acquisition so #cameraMainVideo reliably gets srcObject =
  // the live video stream before the modal/studio becomes interactive. The inline
  // onclick="openCameraStudio()" resolves openCameraStudio() at click time (the
  // long async source/comm variant), and the outer open (no args) is the shared
  // entry used by the dock shutter. Awaiting here makes the video path initialize
  // once and synchronously before the modal is interactive, so there is no window
  // where the feed shows a black #cameraMainVideo.
  await startHardwareCameraStreams('environment');
}
window.openCameraStudio = openCameraStudio;

async function openCameraStudio(source, communityId) {
  var isExplicitPerspective = (source === 'event' || source === 'perspective') &&
                              Boolean(state.cameraContext && state.cameraContext.mode === 'PERSPECTIVE' && state.cameraContext.clusterId);

  if (isExplicitPerspective) {
    state.cameraContext.source = source || 'event';
    if (communityId) state.cameraContext.communityId = communityId;
  } else if (source === 'community') {
    state.cameraContext = {
      mode: 'NORMAL',
      clusterId: null,
      clusterName: null,
      communityId: communityId || state.activeCommunityId || null,
      source: 'community'
    };
    state.activeClusterContext = null;
    state.activeClusterCommunityId = null;
    state.activeClusterContextName = null;
    state.reviewCameraContext = null;
  } else if (source === 'place') {
    state.cameraContext = {
      mode: 'NORMAL',
      clusterId: null,
      clusterName: null,
      communityId: communityId || state.activeCommunityId || null,
      source: 'place'
    };
    state.activeClusterContext = null;
    state.activeClusterCommunityId = null;
    state.activeClusterContextName = null;
    state.reviewCameraContext = null;
  } else {
    // Default: Feed / normal camera entry (no args, 'feed', or any non-perspective source)
    state.cameraContext = {
      mode: 'NORMAL',
      clusterId: null,
      clusterName: null,
      communityId: null,
      source: 'feed'
    };
    state.activeClusterContext = null;
    state.activeClusterCommunityId = null;
    state.activeClusterContextName = null;
    state.reviewCameraContext = null;
  }
  await KandidCameraEngine.initialize();
}
window.openCameraStudio = openCameraStudio;

function stopHardwareVideoStreams() {
  if (state.mainMediaStream) {
    state.mainMediaStream.getTracks().forEach(function(track) { track.stop(); });
    state.mainMediaStream = null;
  }
  var mainVideo = document.getElementById('cameraMainVideo');
  if (mainVideo) {
    mainVideo.srcObject = null;
    try { mainVideo.pause(); } catch(e){}
  }
}

function stopHardwareCameraStreams() {
  stopHardwareVideoStreams();
  if (state.pipMediaStream) {
    state.pipMediaStream.getTracks().forEach(function(track) { track.stop(); });
    state.pipMediaStream = null;
  }
  if (state.audioStream) {
    state.audioStream.getTracks().forEach(function(track) { track.stop(); });
    state.audioStream = null;
  }
}

async function startHardwareCameraStreams(facingMode) {
  facingMode = facingMode || state.cameraFacingMode || 'environment';
  state.cameraFacingMode = facingMode;

  var mainVideo = document.getElementById('cameraMainVideo');
  var mainImg = document.getElementById('cameraMainPreviewImg');

  stopHardwareVideoStreams();
  await new Promise(function(r) { setTimeout(r, 60); });

  try {
    if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {
      var constraints = {
        video: {
          facingMode: facingMode === 'user' ? 'user' : 'environment'
        },
        audio: false
      };

      var videoStream = await navigator.mediaDevices.getUserMedia(constraints);
      state.mainMediaStream = videoStream;

      if (mainVideo) {
        mainVideo.srcObject = videoStream;
        mainVideo.setAttribute('playsinline', 'true');
        mainVideo.setAttribute('webkit-playsinline', 'true');
        mainVideo.setAttribute('autoplay', 'true');
        mainVideo.muted = true;
        mainVideo.style.transform = (facingMode === 'user') ? 'scaleX(-1)' : 'none';
        mainVideo.style.willChange = 'transform';
        mainVideo.classList.remove('hidden');
        if (mainImg) mainImg.classList.add('hidden');
        await mainVideo.play().catch(function() {});
      }
    }
  } catch (err) {
    console.warn('Camera video stream error, trying fallback:', err);
    try {
      var fallbackStream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: { ideal: facingMode } },
        audio: false
      });
      state.mainMediaStream = fallbackStream;
      if (mainVideo) {
        mainVideo.srcObject = fallbackStream;
        mainVideo.setAttribute('playsinline', 'true');
        mainVideo.setAttribute('webkit-playsinline', 'true');
        mainVideo.setAttribute('autoplay', 'true');
        mainVideo.muted = true;
        mainVideo.style.transform = (facingMode === 'user') ? 'scaleX(-1)' : 'none';
        mainVideo.classList.remove('hidden');
        if (mainImg) mainImg.classList.add('hidden');
        await mainVideo.play().catch(function() {});
      }
    } catch(fErr) {
      console.warn('Fallback stream error, trying generic video:', fErr);
      try {
        var genericStream = await navigator.mediaDevices.getUserMedia({ video: true, audio: false });
        state.mainMediaStream = genericStream;
        if (mainVideo) {
          mainVideo.srcObject = genericStream;
          mainVideo.setAttribute('playsinline', 'true');
          mainVideo.setAttribute('webkit-playsinline', 'true');
          mainVideo.setAttribute('autoplay', 'true');
          mainVideo.muted = true;
          mainVideo.classList.remove('hidden');
          if (mainImg) mainImg.classList.add('hidden');
          await mainVideo.play().catch(function() {});
        }
      } catch(gErr) {
        console.error('All camera access failed:', gErr);
      }
    }
  }
}

function closeCameraStudio() {
  stopHardwareCameraStreams();
  var hud = document.getElementById('cameraDualCaptureHUD');
  if (hud) hud.style.display = 'none';
  var modal = document.getElementById('cameraStudioModal');
  if (modal) {
    modal.classList.remove('translate-y-0', 'opacity-100');
    modal.classList.add('translate-y-full', 'opacity-0');
    setTimeout(function() {
      modal.style.display = 'none';
    }, 300);
  }
}
window.closeCameraStudio = closeCameraStudio;

async function toggleCameraLens() {
  var nextMode = (state.cameraFacingMode === 'environment') ? 'user' : 'environment';
  showToast('Switching to ' + (nextMode === 'user' ? 'Front Selfie' : 'Rear Lens') + ' ⇄');
  await startHardwareCameraStreams(nextMode);
}
window.toggleCameraLens = toggleCameraLens;

function triggerFlashSimulation() {
  var flash = document.getElementById('cameraFlashOverlay');
  if (flash) {
    flash.style.opacity = '1';
    setTimeout(function() { flash.style.opacity = '0'; }, 180);
  }
  showToast('Flash Triggered ⚡');
}
window.triggerFlashSimulation = triggerFlashSimulation;

// Universal WAV Encoder Helper (Pure JS, zero dependencies)
function audioBufferToWav(buffer) {
  var numChannels = 1;
  var sampleRate = buffer.sampleRate;
  var format = 1; // PCM
  var bitDepth = 16;

  var samples = buffer.getChannelData(0);
  var blockAlign = numChannels * (bitDepth / 8);
  var byteRate = sampleRate * blockAlign;
  var dataSize = samples.length * (bitDepth / 8);
  var bufferLength = 44 + dataSize;

  var arrayBuffer = new ArrayBuffer(bufferLength);
  var view = new DataView(arrayBuffer);

  function writeString(offset, string) {
    for (var i = 0; i < string.length; i++) {
      view.setUint8(offset + i, string.charCodeAt(i));
    }
  }

  writeString(0, 'RIFF');
  view.setUint32(4, 36 + dataSize, true);
  writeString(8, 'WAVE');
  writeString(12, 'fmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, format, true);
  view.setUint16(22, numChannels, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, byteRate, true);
  view.setUint16(32, blockAlign, true);
  view.setUint16(34, bitDepth, true);
  writeString(36, 'data');
  view.setUint32(40, dataSize, true);

  // Write 16-bit PCM samples
  var offset = 44;
  for (var i = 0; i < samples.length; i++, offset += 2) {
    var s = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7FFF, true);
  }

  return new Blob([view], { type: 'audio/wav' });
}

// Robust Dual-Engine 3.0s Ambient Audio Recorder
function record3SecAmbientAudio() {
  return new Promise(async function(resolve) {
    var micStream = null;
    var activeAudioCtx = null;
    var settled = false;
    var watchdogTimer = null;
    var pendingTimers = [];

    function stopStreamTracks(stream) {
      try {
        if (stream && typeof stream.getTracks === 'function') {
          stream.getTracks().forEach(function(t) {
            try { t.stop(); } catch(e) {}
          });
        }
      } catch(e) {}
    }

    function stopMicTracks() {
      stopStreamTracks(micStream);
      micStream = null;
    }

    // Idempotent: closes at most once and swallows the rejection a second
    // close() (or a close of an already-closed context) would otherwise raise.
    function closeAudioCtx() {
      var ctx = activeAudioCtx;
      activeAudioCtx = null;
      if (!ctx || typeof ctx.close !== 'function') return;
      try {
        var closing = ctx.close();
        if (closing && typeof closing.catch === 'function') {
          closing.catch(function() {});
        }
      } catch(e) {}
    }

    // Every delayed capture step is tracked so finish() can clear it: a settled
    // run must not leave a timer that could later touch a closed context.
    function schedule(fn, ms) {
      var entry = { id: null, fn: fn };
      entry.id = setTimeout(function() {
        pendingTimers = pendingTimers.filter(function(t) { return t !== entry; });
        if (settled) return;
        fn();
      }, ms);
      pendingTimers.push(entry);
      return entry.id;
    }

    function clearPendingTimers() {
      pendingTimers.forEach(function(t) {
        try { clearTimeout(t.id); } catch(e) {}
      });
      pendingTimers = [];
    }

    // Single exit funnel: success, empty capture, codec error and watchdog all
    // land here, so the promise resolves exactly once and no microphone track
    // can be left live.
    function finish(value) {
      if (settled) return;
      settled = true;
      if (watchdogTimer) {
        clearTimeout(watchdogTimer);
        watchdogTimer = null;
      }
      stopMicTracks();
      closeAudioCtx();
      clearPendingTimers();
      resolve(value || '');
    }

    // WebKit can leave MediaRecorder reporting 'recording' with onstop never
    // firing; publishing awaits this promise, so a hard deadline guarantees a
    // moment can never hang on ambient audio.
    watchdogTimer = setTimeout(function() {
      console.warn('Ambient audio capture timed out; continuing without audio');
      finish('');
    }, 6000);

    try {
      if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {
        var acquiredStream = await navigator.mediaDevices.getUserMedia({
          audio: {
            echoCancellation: true,
            noiseSuppression: false,
            autoGainControl: true
          }
        });
        // The watchdog may have already resolved while the permission prompt
        // was open. A stream that arrives after settlement must be stopped at
        // once: starting a recorder here would leave the mic live and could
        // never deliver audio to an already-settled promise.
        if (settled) {
          stopStreamTracks(acquiredStream);
          return;
        }
        micStream = acquiredStream;
      }
    } catch(e) {
      console.warn('Microphone permission or capture error:', e);
      try {
        var fallbackStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        if (settled) {
          stopStreamTracks(fallbackStream);
          return;
        }
        micStream = fallbackStream;
      } catch(e2) {
        console.warn('Standard mic access failed:', e2);
        finish('');
        return;
      }
    }

    if (!micStream || micStream.getAudioTracks().length === 0) {
      finish('');
      return;
    }

    // Engine A: Modern MediaRecorder (Chrome / Android / Modern Safari)
    if (typeof MediaRecorder !== 'undefined') {
      try {
        var mimeType = '';
        var types = [
          'audio/webm;codecs=opus',
          'audio/webm',
          'audio/mp4',
          'audio/aac',
          'audio/ogg;codecs=opus',
          'audio/wav'
        ];
        for (var i = 0; i < types.length; i++) {
          if (MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(types[i])) {
            mimeType = types[i];
            break;
          }
        }

        var recorder = mimeType ? new MediaRecorder(micStream, { mimeType: mimeType }) : new MediaRecorder(micStream);
        var audioChunks = [];

        recorder.ondataavailable = function(evt) {
          if (evt.data && evt.data.size > 0) {
            audioChunks.push(evt.data);
          }
        };

        recorder.onstop = function() {
          try {
            stopMicTracks();
            if (settled) return;
            // The negotiated container is authoritative: Safari rewrites or
            // ignores the requested mime type, and a data: URL whose declared
            // type disagrees with its bytes is refused by the media pipeline.
            var actualType = (recorder && recorder.mimeType) || mimeType || '';
            var audioBlob = actualType ? new Blob(audioChunks, { type: actualType }) : new Blob(audioChunks);
            if (!audioBlob.size) {
              console.warn('Ambient audio recorder produced an empty clip; continuing without audio');
              finish('');
              return;
            }
            var reader = new FileReader();
            reader.onloadend = function() {
              finish(reader.result || '');
            };
            reader.onerror = function() {
              console.warn('Ambient audio serialization failed');
              finish('');
            };
            reader.readAsDataURL(audioBlob);
          } catch(err) {
            console.warn('MediaRecorder blob parse error:', err);
            finish('');
          }
        };

        recorder.start(100);

        schedule(function() {
          if (settled) return;
          if (recorder && recorder.state !== 'inactive') {
            try {
              recorder.stop();
            } catch(stopErr) {
              console.warn('MediaRecorder stop failed:', stopErr);
              finish('');
            }
          }
        }, 3000);
        return;
      } catch(mrErr) {
        console.warn('MediaRecorder init failed, falling back to WebAudio PCM:', mrErr);
      }
    }

    // Engine B: AudioContext Pure 16-bit PCM WAV Encoder Fallback (iOS Safari / WebKit)
    try {
      var AudioCtxClass = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtxClass) {
        finish('');
        return;
      }

      var audioCtx = new AudioCtxClass();
      activeAudioCtx = audioCtx;
      if (audioCtx.state === 'suspended') {
        await audioCtx.resume();
        // resume() is asynchronous: the watchdog can settle the run while the
        // audio hardware is still starting. Never build the capture pipeline
        // afterwards - release the context and the mic instead.
        if (settled) {
          stopMicTracks();
          closeAudioCtx();
          return;
        }
      }

      var source = audioCtx.createMediaStreamSource(micStream);
      var bufferSize = 4096;
      var recorderNode = audioCtx.createScriptProcessor(bufferSize, 1, 1);
      var recordedSamples = [];
      var currentSamplesCount = 0;

      recorderNode.onaudioprocess = function(e) {
        var inputData = e.inputBuffer.getChannelData(0);
        var chunk = new Float32Array(inputData.length);
        chunk.set(inputData);
        recordedSamples.push(chunk);
        currentSamplesCount += chunk.length;
      };

      source.connect(recorderNode);
      recorderNode.connect(audioCtx.destination);

      schedule(function() {
        try {
          source.disconnect();
          recorderNode.disconnect();
          stopMicTracks();

          if (currentSamplesCount <= 0) {
            console.warn('WebAudio fallback captured no samples; continuing without audio');
            closeAudioCtx();
            finish('');
            return;
          }

          var fullBuffer = audioCtx.createBuffer(1, currentSamplesCount, audioCtx.sampleRate);
          var channelData = fullBuffer.getChannelData(0);
          var offset = 0;
          for (var j = 0; j < recordedSamples.length; j++) {
            channelData.set(recordedSamples[j], offset);
            offset += recordedSamples[j].length;
          }

          var wavBlob = audioBufferToWav(fullBuffer);
          var reader = new FileReader();
          reader.onloadend = function() {
            closeAudioCtx();
            finish(reader.result || '');
          };
          reader.onerror = function() {
            closeAudioCtx();
            console.warn('Ambient audio serialization failed');
            finish('');
          };
          reader.readAsDataURL(wavBlob);
        } catch(bufErr) {
          console.warn('WAV encoding error:', bufErr);
          closeAudioCtx();
          finish('');
        }
      }, 3000);

    } catch(acErr) {
      console.warn('AudioContext fallback error:', acErr);
      // The context may already exist when a later setup step throws; close it
      // so a failed fallback cannot leave an AudioContext (and its mic route)
      // alive. finish() is idempotent, so this cannot double-settle.
      closeAudioCtx();
      finish('');
    }
  });
}

// ---------------------------------------------------------------------
// KINDID CAMERA - ASYNC FRAME SERIALIZATION (PERF PHASE 1)
// ---------------------------------------------------------------------
// Converts a canvas to a JPEG Blob asynchronously via HTMLCanvasElement.toBlob
// instead of blocking the main thread with the synchronous canvas.toDataURL().
function kandidCanvasToJpegBlob(canvas, quality) {
  return new Promise(function(resolve) {
    if (canvas && typeof canvas.toBlob === 'function') {
      try {
        canvas.toBlob(function(blob) { resolve(blob || null); }, 'image/jpeg', quality);
        return;
      } catch(e) { /* fall through to synchronous fallback below */ }
    }
    resolve(null);
  });
}

function kandidBlobToDataUrl(blob) {
  return new Promise(function(resolve) {
    if (!blob) { resolve(''); return; }
    try {
      var reader = new FileReader();
      reader.onloadend = function() { resolve(reader.result || ''); };
      reader.onerror = function() { resolve(''); };
      reader.readAsDataURL(blob);
    } catch(e) { resolve(''); }
  });
}

// Serialize a captured canvas frame to a JPEG data URL WITHOUT a synchronous
// toDataURL() on the capture critical path. The data URL is only produced at the
// final compatibility boundary because /api/moments/capture still expects base64
// data URLs for mainImg / pipImg / audioData (no multipart migration in this phase).
async function kandidSerializeCanvasJpeg(canvas, quality) {
  if (!canvas) return '';
  var blob = await kandidCanvasToJpegBlob(canvas, quality);
  if (blob) {
    var url = await kandidBlobToDataUrl(blob);
    if (url) return url;
  }
  try { return canvas.toDataURL('image/jpeg', quality); } catch(e) { return ''; }
}

// ---------------------------------------------------------------------
// BOUNDED DUAL-CAMERA CAPTURE FRAMES
// The live preview requests up to 2560x1440, but feed cards never display
// frames at that size. Bound every captured frame to 1080x1440 (a maximum box,
// not a forced aspect ratio) before JPEG encoding, preserving source aspect,
// orientation, mirroring and the existing 0.98 quality. Smaller sources are
// never upscaled.
// ---------------------------------------------------------------------
var KANDID_CAPTURE_MAX_WIDTH = 1080;
var KANDID_CAPTURE_MAX_HEIGHT = 1440;

function kandidBoundCaptureSize(srcWidth, srcHeight, maxWidth, maxHeight) {
  var w = Number(srcWidth) || 0;
  var h = Number(srcHeight) || 0;
  var limitW = Number(maxWidth) > 0 ? Number(maxWidth) : KANDID_CAPTURE_MAX_WIDTH;
  var limitH = Number(maxHeight) > 0 ? Number(maxHeight) : KANDID_CAPTURE_MAX_HEIGHT;
  if (w <= 0 || h <= 0) return { width: 0, height: 0 };
  var scale = Math.min(1, limitW / w, limitH / h);
  return {
    width: Math.max(1, Math.round(w * scale)),
    height: Math.max(1, Math.round(h * scale))
  };
}

// Draw the current video frame into a bounded canvas. Mirrored selfies keep the
// exact translate/scale(-1, 1) treatment the inline capture code used.
function kandidDrawVideoFrame(video, mirrored, maxWidth, maxHeight) {
  if (!video || !video.videoWidth || !video.videoHeight) return null;
  var size = kandidBoundCaptureSize(video.videoWidth, video.videoHeight, maxWidth, maxHeight);
  if (!size.width || !size.height) return null;
  var canvas = document.createElement('canvas');
  canvas.width = size.width;
  canvas.height = size.height;
  var ctx = canvas.getContext('2d');
  if (!ctx) return null;
  if (mirrored) {
    ctx.translate(canvas.width, 0);
    ctx.scale(-1, 1);
  }
  ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
  return canvas;
}

// =====================================================================
// KINDID DUAL-CAMERA ARCHITECTURE ENGINE (SPECIFICATION V1.0)
// =====================================================================
const KandidCameraEngine = {
  state: 'IDLE',
  step: 1, // 1 = Rear Moment, 2 = Front Selfie
  activeFacing: 'environment',
  mainStream: null,
  pipStream: null,
  rearFrame: null,
  frontFrame: null,
  compositeImage: null,
  audioClip: null,
  isMultiCamSupported: false,
  pendingAudioPromise: null,
  _captureStartedAt: 0,
  _gen: 0, // PHASE 1.2: acquisition generation; stop() invalidates in-flight getUserMedia
  _audioGen: 0, // audio generation token to prevent stale audio across captures

  setState(newState, detail) {
    this.state = newState;
    console.log('[KandidCameraEngine] State -> ' + newState + (detail ? ' : ' + detail : ''));
  },

  // -----------------------------------------------------------------
  // C1 HARDENING: startup failure surfacing + bounded readiness wait.
  // A camera that did not produce decoded frames must never be reported
  // as READY, and every failure must leave a retryable state.
  // -----------------------------------------------------------------
  _lastError: null,
  _readyInfo: null,
  readinessTimeoutMs: 6000,

  // -----------------------------------------------------------------
  // C2 HARDENING: lifecycle-aware recovery.
  // A session interrupted by backgrounding or a dead/muted track may be
  // reacquired automatically at most once per interruption cycle, and
  // never after the user closed the studio.
  // -----------------------------------------------------------------
  _lifecycleBound: false,
  _lifecycleHandlers: null,
  _studioActiveAtHide: false,
  _releasedOnPageHide: false,
  _pageHideInvalidated: false,
  _recoveryInFlight: false,
  _recoveredThisCycle: false,
  _autoRecoveryCount: 0,
  maxAutoRecoveries: 2,
  _muteGraceTimer: null,
  muteGraceMs: 1200,
  _interruptionTrack: null,
  _interruptionHandlers: null,

  // Idempotent: every studio open calls this, but listeners are attached once.
  bindLifecycle() {
    if (this._lifecycleBound) return;
    this._lifecycleBound = true;
    var self = this;
    this._lifecycleHandlers = {
      visibilitychange: function() { self._onVisibilityChange(); },
      pageshow: function() { self._onPageShow(); },
      pagehide: function() { self._onPageHide(); }
    };
    try {
      document.addEventListener('visibilitychange', this._lifecycleHandlers.visibilitychange);
    } catch (e) {}
    try {
      if (window.addEventListener) {
        window.addEventListener('pageshow', this._lifecycleHandlers.pageshow);
        window.addEventListener('pagehide', this._lifecycleHandlers.pagehide);
      }
    } catch (e) {}
    this._diag('lifecycle-bound', { visibilityState: document.visibilityState || 'visible' });
  },

  // Is the camera UI still on screen? (independent of engine state, so an
  // interrupted startup that was normalized back to IDLE still counts as open.)
  _isStudioOpen() {
    var modal = document.getElementById('cameraStudioModal');
    if (modal && modal.style && modal.style.display === 'none') return false;
    return true;
  },

  _isStudioActive() {
    if (!this.state || this.state === 'IDLE') return false;
    return this._isStudioOpen();
  },

  _onVisibilityChange() {
    if (document.visibilityState === 'hidden') this._onHidden();
    else this._onVisible();
  },

  _onHidden() {
    var active = this._isStudioActive();
    this._studioActiveAtHide = active;
    this._recoveredThisCycle = false;
    this._releasedOnPageHide = false;
    this._clearMuteGrace();
    if (active) this._diag('lifecycle-hidden', { state: this.state });
  },

  _onPageHide() {
    this._onHidden();
    // C2.1: bump the generation BEFORE anything else. A getUserMedia() that is
    // still pending keeps matching its token otherwise, and would adopt a live
    // stream and reach READY while the page is hidden. This makes the late
    // resolution take the existing "stale stream" path (tracks stopped, false).
    this._gen++;
    if (this._isStudioActive()) {
      this._detachTrackHandlers();
      this._stopStreamsQuietly();
      this._releasedOnPageHide = true;
      this._pageHideInvalidated = true;
      this._diag('lifecycle-pagehide', { released: true });
    }
    // A startup interrupted mid-flight must not stay INITIALIZING (which would
    // also block a later foreground resume).
    if (this.state === 'INITIALIZING' || this.state === 'REQUESTING_PERMISSION') {
      this.setState('IDLE', 'pagehide');
      this._pageHideInvalidated = true;
    }
  },

  _onPageShow() {
    if (document.visibilityState === 'hidden') return;
    this._onVisible();
  },

  _onVisible() {
    if (!this._studioActiveAtHide) return;   // nothing was active before hiding
    this._studioActiveAtHide = false;        // consume this cycle
    if (!this._isStudioOpen()) {             // user closed it while hidden
      this._pageHideInvalidated = false;
      return;
    }
    if (!this._isStudioActive()) {
      // C2.1: an interrupted startup was normalized to IDLE by pagehide; resume
      // it through the normal path instead of leaving a dead viewfinder.
      if (this._pageHideInvalidated) {
        this._pageHideInvalidated = false;
        this._recoverOrSurface('foreground-resume', true);
      }
      return;
    }
    var video = document.getElementById('cameraMainVideo');
    var track = (this.mainStream && this.mainStream.getVideoTracks) ? this.mainStream.getVideoTracks()[0] : null;
    var healthy = !!(track && track.readyState === 'live' && !track.muted && this._previewReady(video));
    if (healthy) {
      this._diag('lifecycle-visible', { resumed: 'retained' });
      return;
    }
    this._diag('lifecycle-visible', { resumed: 'recover', trackState: track ? track.readyState : 'none' });
    this._recoverOrSurface('foreground');
  },

  // Attempts one recovery, or surfaces the existing retry UI once the budget is
  // spent (a dead preview must never be left looking alive).
  _recoverOrSurface(reason, allowIdle) {
    if (this._recoveryInFlight) return false;
    // C2.1 audit: never touch camera state or show UI while the page is hidden -
    // a queue of track/visibility events must not produce a visible mutation.
    if (document.visibilityState === 'hidden') return false;
    if (this._autoRecoveryCount >= this.maxAutoRecoveries) {
      this._diag('auto-recovery-exhausted', { count: this._autoRecoveryCount, reason: reason });
      this.failStartup(this._lastError, 'timeout');
      return false;
    }
    this._attemptRecovery(reason, allowIdle);
    return true;
  },

  // One bounded automatic reacquisition per interruption cycle, hard-capped per
  // studio session. Never runs while hidden or after close. Falls back to ERROR.
  async _attemptRecovery(reason, allowIdle) {
    if (this._recoveryInFlight) return false;
    if (document.visibilityState === 'hidden') return false;
    if (!this._isStudioOpen()) return false;
    if (!allowIdle && !this._isStudioActive()) return false;
    if (allowIdle) {
      if (this.state !== 'IDLE' && this.state !== 'READY' && this.state !== 'ERROR') return false;
    } else if (this.state !== 'READY' && this.state !== 'ERROR') return false;
    if (this._recoveredThisCycle) return false;
    if (this._autoRecoveryCount >= this.maxAutoRecoveries) return false;

    this._recoveredThisCycle = true;
    this._autoRecoveryCount++;
    this._recoveryInFlight = true;
    this._diag('auto-recovery', { reason: reason, attempt: this._autoRecoveryCount, state: this.state });
    try {
      this._detachTrackHandlers();
      this._clearMuteGrace();
      this._gen++;                 // cancel any stale in-flight acquisition
      this._stopStreamsQuietly();  // release hardware without re-entering handlers
      this.clearCameraError();
      this.setState('IDLE', 'auto-recovery');
      await this.initialize();
    } catch (e) {
      this._diag('auto-recovery-failed', { errorName: (e && e.name) ? String(e.name) : 'unknown' });
    } finally {
      this._recoveryInFlight = false;
      // One attempt per interruption: this attempt is spent, so the next distinct
      // interruption starts a fresh cycle. Loops stay bounded by the session cap.
      this._recoveredThisCycle = false;
    }
    return this.state === 'READY';
  },

  // Stops streams without letting intentional teardown look like a track failure.
  _stopStreamsQuietly() {
    this._releaseStreams();
  },

  _clearMuteGrace() {
    if (this._muteGraceTimer) {
      clearTimeout(this._muteGraceTimer);
      this._muteGraceTimer = null;
    }
  },

  _attachTrackHandlers(stream) {
    this._detachTrackHandlers();
    var track = (stream && stream.getVideoTracks) ? stream.getVideoTracks()[0] : null;
    if (!track) return;
    var self = this;
    var handlers = {
      mute: function() { if (self._interruptionTrack === track) self._onTrackMute(); },
      unmute: function() { if (self._interruptionTrack === track) self._onTrackUnmute(); },
      ended: function() { if (self._interruptionTrack === track) self._onTrackEnded(); }
    };
    Object.keys(handlers).forEach(function(ev) {
      try { track.addEventListener(ev, handlers[ev]); } catch (e) {}
    });
    this._interruptionTrack = track;
    this._interruptionHandlers = handlers;
  },

  _detachTrackHandlers() {
    var track = this._interruptionTrack;
    var handlers = this._interruptionHandlers;
    if (track && handlers) {
      Object.keys(handlers).forEach(function(ev) {
        try { track.removeEventListener(ev, handlers[ev]); } catch (e) {}
      });
    }
    this._interruptionTrack = null;
    this._interruptionHandlers = null;
  },

  // mute can be temporary (OS handover, another app briefly taking the sensor):
  // wait out a bounded grace period before treating it as a failure.
  _onTrackMute() {
    if (!this._isStudioActive()) return;
    this._clearMuteGrace();
    var self = this;
    this._muteGraceTimer = setTimeout(function() {
      self._muteGraceTimer = null;
      if (!self._isStudioActive()) return;
      var track = self._interruptionTrack;
      var video = document.getElementById('cameraMainVideo');
      if (track && track.readyState === 'ended') { self._onTrackEnded(); return; }
      if (self._previewReady(video) && track && track.muted === false) return;
      self._diag('track-muted-persistent', { readyState: track ? track.readyState : 'none' });
      self._attemptRecovery('mute-stalled');
    }, Number(this.muteGraceMs) > 0 ? Number(this.muteGraceMs) : 1200);
  },

  _onTrackUnmute() {
    this._clearMuteGrace();
    if (!this._isStudioActive()) return;
    var video = document.getElementById('cameraMainVideo');
    if (this._previewReady(video)) return;  // resumed by itself - retain the stream
    this._attemptRecovery('unmute-not-ready');
  },

  _onTrackEnded() {
    this._clearMuteGrace();
    if (!this._isStudioActive()) return;
    this._recoverOrSurface('track-ended');
  },

  // Privacy-safe diagnostics: never logs device ids, labels, group ids or media.
  _diag(stage, detail) {
    try {
      var safe = {};
      if (detail) {
        Object.keys(detail).forEach(function(k) {
          if (k === 'deviceId' || k === 'groupId' || k === 'label') return;
          safe[k] = detail[k];
        });
      }
      console.warn('[CameraEngine] ' + stage, safe);
    } catch (e) {}
  },

  _safeTrackSettings(track) {
    if (!track || typeof track.getSettings !== 'function') return null;
    try {
      var s = track.getSettings() || {};
      return {
        width: s.width || null,
        height: s.height || null,
        frameRate: s.frameRate || null,
        facingMode: s.facingMode || null,
        readyState: track.readyState || null
      };
    } catch (e) { return null; }
  },

  _classifyCameraError(err, reason) {
    if (reason === 'track-ended') {
      return { code: 'track-ended', title: 'CAMERA STOPPED', message: 'The camera was interrupted. Tap try again to restart the preview.' };
    }
    if (reason === 'timeout' || reason === 'media-error' || reason === 'no-video-element') {
      return { code: 'preview', title: 'PREVIEW DID NOT START', message: 'The camera was found but no picture appeared. Tap try again, or restart Kindid if this keeps happening.' };
    }
    var name = (err && err.name) ? String(err.name) : '';
    switch (name) {
      case 'NotAllowedError':
      case 'SecurityError':
        return { code: 'permission', title: 'CAMERA ACCESS BLOCKED', message: 'Allow camera access for Kindid in your browser settings, then tap try again.' };
      case 'NotFoundError':
      case 'DevicesNotFoundError':
        return { code: 'unavailable', title: 'NO CAMERA FOUND', message: 'This device did not report a usable camera.' };
      case 'NotReadableError':
      case 'TrackStartError':
        return { code: 'busy', title: 'CAMERA UNAVAILABLE', message: 'Another app may be using the camera. Close it and tap try again.' };
      case 'OverconstrainedError':
      case 'ConstraintNotSatisfiedError':
        return { code: 'constraints', title: 'CAMERA SETTINGS UNSUPPORTED', message: 'This camera did not accept the requested settings.' };
      default:
        return { code: 'unknown', title: 'CAMERA COULD NOT START', message: 'Tap try again. If this keeps happening, restart Kindid.' };
    }
  },

  _stopStreamTracksSafe(stream) {
    if (!stream || !stream.getTracks) return;
    try {
      var tracks = stream.getTracks();
      for (var i = 0; i < tracks.length; i++) {
        var t = tracks[i];
        if (!t) continue;
        if (t.kind === 'video' && t.applyConstraints && t.getCapabilities) {
          try {
            var caps = t.getCapabilities();
            if (caps && caps.torch) {
              var p = t.applyConstraints({ advanced: [{ torch: false }] });
              if (p && p.catch) p.catch(function() {});
            }
          } catch (e) {}
        }
        try { t.stop(); } catch (e) {}
      }
    } catch (e) {}
  },

  async _applyTorchToStream(stream, enableTorch) {
    var target = Boolean(enableTorch);
    if (!target) this._hardwareTorchApplied = false;
    if (!stream || !stream.getVideoTracks) return false;
    var track = stream.getVideoTracks()[0];
    if (!track || !track.getCapabilities || !track.applyConstraints) return false;
    try {
      var caps = track.getCapabilities();
      if (!caps || !caps.torch) return false;
      await track.applyConstraints({ advanced: [{ torch: target }] });
      this._hardwareTorchApplied = target;
      return true;
    } catch (e) {
      if (!target) this._hardwareTorchApplied = false;
      return false;
    }
  },

  // Releases every stream this engine owns, without touching UI state.
  _releaseStreams() {
    this._hardwareTorchApplied = false;
    if (this.mainStream) {
      this._stopStreamTracksSafe(this.mainStream);
      this.mainStream = null;
    }
    var mainVideo = document.getElementById('cameraMainVideo');
    if (mainVideo && mainVideo.srcObject) {
      this._stopStreamTracksSafe(mainVideo.srcObject);
      try { mainVideo.srcObject = null; } catch(e){}
    }
    state.mainMediaStream = null;
  },

  // Builds the recoverable error card inside the existing viewfinder container
  // (no markup or layout changes elsewhere).
  showCameraError(info) {
    var mainVideo = document.getElementById('cameraMainVideo');
    var host = mainVideo && mainVideo.parentElement;
    if (!host) return;
    var el = document.getElementById('cameraErrorOverlay');
    if (!el) {
      el = document.createElement('div');
      el.id = 'cameraErrorOverlay';
      el.setAttribute('role', 'alert');
      el.style.cssText = 'position:absolute;inset:0;z-index:45;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:10px;padding:24px;text-align:center;background:rgba(0,0,0,0.72);';
      var title = document.createElement('p');
      title.id = 'cameraErrorTitle';
      title.style.cssText = 'margin:0;font-size:13px;font-weight:800;letter-spacing:0.06em;text-transform:uppercase;color:#f59e0b;font-family:"JetBrains Mono",monospace;';
      var msg = document.createElement('p');
      msg.id = 'cameraErrorMessage';
      msg.style.cssText = 'margin:0;font-size:11px;line-height:1.5;color:#d4d4d8;max-width:240px;';
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.id = 'cameraErrorRetryBtn';
      btn.textContent = 'TRY AGAIN';
      btn.style.cssText = 'margin-top:6px;padding:10px 18px;border-radius:12px;background:#f59e0b;color:#000;font-size:10px;font-weight:800;letter-spacing:0.08em;border:0;cursor:pointer;';
      btn.addEventListener('click', function() {
        if (window.retryCameraStudio) window.retryCameraStudio();
      });
      el.appendChild(title);
      el.appendChild(msg);
      el.appendChild(btn);
      host.appendChild(el);
    }
    var titleEl = el.querySelector('#cameraErrorTitle');
    var msgEl = el.querySelector('#cameraErrorMessage');
    if (titleEl) titleEl.textContent = info.title;
    if (msgEl) msgEl.textContent = info.message;
    el.style.display = 'flex';
  },

  clearCameraError() {
    var el = document.getElementById('cameraErrorOverlay');
    if (el) el.style.display = 'none';
  },

  // Transitions to ERROR, releases hardware and surfaces a recoverable card.
  failStartup(err, reason) {
    var info = this._classifyCameraError(err, reason);
    this._lastError = { code: info.code, errorName: (err && err.name) ? String(err.name) : '', reason: reason || 'acquire' };
    this._diag('startup-failed', {
      code: info.code,
      errorName: this._lastError.errorName,
      reason: this._lastError.reason,
      readiness: this._readyInfo || null
    });
    this.setState('ERROR', info.code);
    this._releaseStreams();
    this.showCameraError(info);
    return false;
  },

  _previewReady(mainVideo) {
    return !!(mainVideo && mainVideo.videoWidth > 0 && mainVideo.videoHeight > 0 && mainVideo.readyState >= 2);
  },

  // Bounded, event-driven readiness wait. Never rejects, always cleans up its
  // listeners and timers, and returns a diagnostic record.
  waitForPreview(mainVideo, stream) {
    var self = this;
    var timeoutMs = Number(this.readinessTimeoutMs) > 0 ? Number(this.readinessTimeoutMs) : 6000;
    var startedAt = Date.now();

    return new Promise(function(resolve) {
      var track = (stream && stream.getVideoTracks) ? stream.getVideoTracks()[0] : null;
      if (!mainVideo) {
        resolve({ ok: false, reason: 'no-video-element', elapsedMs: 0, width: 0, height: 0, readyState: 0 });
        return;
      }
      // A track that already ended (camera revoked or grabbed by another app
      // during the cooldown) can never produce frames - fail fast.
      if (track && track.readyState === 'ended') {
        resolve({ ok: false, reason: 'track-ended', elapsedMs: 0, width: 0, height: 0, readyState: 0 });
        return;
      }
      if (self._previewReady(mainVideo)) {
        resolve({ ok: true, reason: 'already-ready', elapsedMs: 0, width: mainVideo.videoWidth, height: mainVideo.videoHeight, readyState: mainVideo.readyState });
        return;
      }

      var settled = false;
      var pollId = null;
      var deadlineId = null;

      function snapshot(ok, reason) {
        return {
          ok: ok,
          reason: reason,
          elapsedMs: Date.now() - startedAt,
          width: mainVideo.videoWidth || 0,
          height: mainVideo.videoHeight || 0,
          readyState: mainVideo.readyState || 0
        };
      }
      function finish(ok, reason) {
        if (settled) return;
        settled = true;
        if (pollId) clearInterval(pollId);
        if (deadlineId) clearTimeout(deadlineId);
        Object.keys(mediaHandlers).forEach(function(ev) {
          try { mainVideo.removeEventListener(ev, mediaHandlers[ev]); } catch(e) {}
        });
        if (track) { try { track.removeEventListener('ended', onEnded); } catch(e) {} }
        resolve(snapshot(ok, reason));
      }
      function onMediaEvent() {
        if (self._previewReady(mainVideo)) finish(true, 'event');
      }
      function onMediaError() { finish(false, 'media-error'); }
      function onEnded() { finish(false, 'track-ended'); }

      var mediaHandlers = {
        loadedmetadata: onMediaEvent,
        canplay: onMediaEvent,
        playing: onMediaEvent,
        resize: onMediaEvent,
        error: onMediaError
      };
      Object.keys(mediaHandlers).forEach(function(ev) {
        try { mainVideo.addEventListener(ev, mediaHandlers[ev]); } catch(e) {}
      });
      if (track) { try { track.addEventListener('ended', onEnded); } catch(e) {} }

      // Poll only as a fallback for engines that deliver frames without events.
      pollId = setInterval(function() {
        if (self._previewReady(mainVideo)) finish(true, 'poll');
      }, 100);
      deadlineId = setTimeout(function() { finish(false, 'timeout'); }, timeoutMs);
    });
  },

  updateShutterUI(step) {
    var instr = document.getElementById('cameraShutterInstruction');
    var hud = document.getElementById('cameraDualCaptureHUD');
    if (instr) {
      if (step === 1) {
        instr.textContent = 'STEP 1: TAP TO SNAP MOMENT 📸';
        instr.className = 'text-[11px] font-bold text-zinc-300 font-mono-tag tracking-widest uppercase pb-1';
      } else {
        instr.textContent = 'STEP 2: SMILE & TAP TO SNAP SELFIE 🤳';
        instr.className = 'text-[12px] font-extrabold text-amber-400 font-mono-tag tracking-widest uppercase pb-1 animate-pulse';
      }
    }
    if (hud) hud.style.display = 'none';
  },

  frontDeviceId: null,
  rearDeviceId: null,

  async discoverHardwareDevices() {
    try {
      if (!navigator.mediaDevices || !navigator.mediaDevices.enumerateDevices) return;
      var devices = await navigator.mediaDevices.enumerateDevices();
      var videoDevices = devices.filter(function(d) { return d.kind === 'videoinput'; });

      if (videoDevices.length > 0) {
        // Only trust device labels if they are populated (after permission)
        var front = videoDevices.find(function(d) {
          var l = (d.label || '').toLowerCase();
          return l && (l.includes('front') || l.includes('user') || l.includes('selfie') || l.includes('facetime') || l.includes('facing front'));
        });
        this.frontDeviceId = front ? front.deviceId : null;

        var rear = videoDevices.find(function(d) {
          var l = (d.label || '').toLowerCase();
          return l && (l.includes('back') || l.includes('environment') || l.includes('rear') || l.includes('facing back') || l.includes('wide'));
        });
        this.rearDeviceId = rear ? rear.deviceId : null;
      }
    } catch(e) {
      console.warn('[CameraEngine] Device discovery error', e);
    }
  },

  _isBusy() {
    var s = this.state;
    return s === 'CAPTURING' || s === 'CAPTURING_REAR' || s === 'SWITCHING_TO_FRONT' ||
           s === 'CAPTURING_FRONT' || s === 'PROCESSING' || s === 'COMPOSING' ||
           s === 'READY_FOR_REVIEW' || s === 'READY_TO_POST';
  },

  _setShutterEnabled(enabled) {
    var controls = document.getElementById('cameraShutterControls');
    if (controls) controls.style.pointerEvents = enabled ? '' : 'none';
  },

  // Starts the EXISTING 3.0s ambient recorder as a background promise.
  // The visual capture pipeline never awaits this - only publish does.
  // Recordings are chained so at most one microphone stream is ever active.
  startAmbientAudioCapture() {
    var self = this;
    var currentGen = ++this._audioGen;
    this.audioClip = '';
    state.recordedAudioDataUrl = '';
    if (state.capturedMomentData) {
      state.capturedMomentData.audioData = '';
    }
    var previous = this.pendingAudioPromise || Promise.resolve('');
    var next = previous.catch(function() {}).then(function() {
      return record3SecAmbientAudio();
    }).then(function(url) {
      if (currentGen !== self._audioGen) {
        return '';
      }
      self.audioClip = url || '';
      state.recordedAudioDataUrl = self.audioClip;
      if (state.capturedMomentData) {
        state.capturedMomentData.audioData = self.audioClip;
      }
      return self.audioClip;
    }).catch(function(err) {
      console.warn('[CameraEngine] Ambient audio capture failed:', err);
      if (currentGen === self._audioGen) {
        self.audioClip = '';
      }
      return '';
    });
    this.pendingAudioPromise = next;
    return next;
  },

  // Awaited only by publish / review playback - never by the visual path.
  async awaitPendingAudio() {
    if (this.pendingAudioPromise) {
      try {
        var url = await this.pendingAudioPromise;
        if (url) this.audioClip = url;
      } catch(e) {
        this.audioClip = this.audioClip || '';
      }
    }
    if (state.capturedMomentData) {
      state.capturedMomentData.audioData = this.audioClip || state.capturedMomentData.audioData || '';
    }
    return this.audioClip || '';
  },

  async initialize() {
    // PHASE 1.2 single-flight guard: only IDLE may start a camera flow. A second
    // call while permission/init is pending (REQUESTING_PERMISSION / INITIALIZING),
    // while the studio is already open (READY), or during any capture state must
    // not start a competing getUserMedia flow. Every legitimate (re)open path
    // passes through stop()/closeCameraStudio() -> IDLE first (fresh open,
    // close -> reopen, retake after review), so those remain allowed.
    // C1: ERROR is retryable (failed startup) - only an in-flight or capture
    // state blocks a fresh initialization.
    if (this.state !== 'IDLE' && this.state !== 'ERROR') {
      console.log('[KandidCameraEngine] initialize() skipped - already ' + this.state);
      return;
    }
    this.bindLifecycle();
    this._pageHideInvalidated = false;
    this.clearCameraError();
    this._readyInfo = null;
    var initGen = this._gen; // C2: a close() during init must not resurrect READY
    this.setState('REQUESTING_PERMISSION');
    this.step = 1;
    this.rearFrame = null;
    this.frontFrame = null;
    this.activeFacing = 'environment';
    state.cameraFacingMode = 'environment';
    this.updateShutterUI(1);

    var modal = document.getElementById('cameraStudioModal');
    if (modal) {
      // PHASE 1.2: cancel a pending close-hide so close -> quick reopen cannot hide
      // the modal over a live preview (which would strand state READY while closed).
      if (cameraModalHideTimer) {
        clearTimeout(cameraModalHideTimer);
        cameraModalHideTimer = null;
      }
      modal.style.display = 'flex';
      setTimeout(function() {
        modal.classList.remove('translate-y-full', 'opacity-0');
        modal.classList.add('translate-y-0', 'opacity-100');
      }, 10);
    }
    captureCurrentGeoLocation();

    this.setState('INITIALIZING');
    var previewOk = await this.startMainPreview('environment');
    if (this.state === 'IDLE' || initGen !== this._gen) {
      // PHASE 1.2 / C2: stop() ran while opening (camera closed mid-init or
      // recovery) - do not resurrect READY over a closed modal or stale session.
      return;
    }
    // C1: READY only after the preview really produced frames. Previously this
    // returned false and the engine still reported READY over a black viewfinder.
    if (!previewOk) {
      this.failStartup(this._lastError, (this._readyInfo && this._readyInfo.reason) || 'acquire');
      return;
    }
    await this.discoverHardwareDevices();
    if (this.state === 'IDLE' || initGen !== this._gen) return;
    this.setState('READY');
  },

  async startMainPreview(facing) {
    var engine = this;
    this.activeFacing = facing || 'environment';
    state.cameraFacingMode = this.activeFacing;

    var mainVideo = document.getElementById('cameraMainVideo');
    var mainImg = document.getElementById('cameraMainPreviewImg');
    var gen = this._gen; // PHASE 1.2: ownership token for this acquisition

    // 1. Fully stop and release previous camera hardware streams
    this._detachTrackHandlers();
    this._hardwareTorchApplied = false;
    if (state && typeof state === 'object') state.cameraZoom = 1.0;
    var zoomEl = document.getElementById('cameraZoomIndicator');
    if (zoomEl) zoomEl.textContent = '1.0x';
    if (this.mainStream) {
      this._stopStreamTracksSafe(this.mainStream);
      this.mainStream = null;
    }
    if (state.mainMediaStream) {
      this._stopStreamTracksSafe(state.mainMediaStream);
      state.mainMediaStream = null;
    }
    if (mainVideo && mainVideo.srcObject) {
      this._stopStreamTracksSafe(mainVideo.srcObject);
      mainVideo.srcObject = null;
    }

    // 2. Hardware cooldown to allow OS camera subsystem to release physical sensor
    await new Promise(function(r) { setTimeout(r, 220); });

    var stream = null;
    var targetMode = (this.activeFacing === 'user') ? 'user' : 'environment';
    var preferredDeviceId = (targetMode === 'user') ? this.frontDeviceId : this.rearDeviceId;

    var constraintsList = [];

    // 1. Force exact device if known
    if (preferredDeviceId) {
      constraintsList.push({ video: { deviceId: { exact: preferredDeviceId }, width: { ideal: 2560 }, height: { ideal: 1440 } }, audio: false });
    }
    // 2. Force exact facingMode
    constraintsList.push({ video: { facingMode: { exact: targetMode }, width: { ideal: 2560 }, height: { ideal: 1440 } }, audio: false });
    // 3. Ideal facingMode (fallback for some laptops)
    constraintsList.push({ video: { facingMode: { ideal: targetMode }, width: { ideal: 2560 }, height: { ideal: 1440 } }, audio: false });
    // 4. Loose fallback
    constraintsList.push({ video: { facingMode: targetMode }, audio: false });
    // 5. Ultimate fallback
    constraintsList.push({ video: true, audio: false });

    var lastAcquireError = null;
    for (var i = 0; i < constraintsList.length; i++) {
      try {
        stream = await navigator.mediaDevices.getUserMedia(constraintsList[i]);
        if (stream) break;
      } catch (e) {
        // Keep the first failure category: a permission/user-media error is more
        // informative than a later OverconstrainedError from a looser fallback.
        if (!lastAcquireError) lastAcquireError = e;
      }
    }

    if (!stream) {
      // C1: the failure category is preserved so the UI can distinguish blocked
      // permission from a missing or busy camera.
      this._lastError = lastAcquireError;
      this._diag('getUserMedia-failed', {
        facing: this.activeFacing,
        errorName: (lastAcquireError && lastAcquireError.name) ? String(lastAcquireError.name) : 'unknown'
      });
      return false;
    }

    // PHASE 1.2: stop() ran while this stream was being acquired (camera closed
    // mid-open) - release it immediately instead of adopting a stale stream.
    if (gen !== this._gen) {
      try { stream.getTracks().forEach(function(t) { t.stop(); }); } catch(e) {}
      return false;
    }

    this.mainStream = stream;
    state.mainMediaStream = stream;

    if (mainVideo) {
      mainVideo.muted = true;
      mainVideo.defaultMuted = true;
      mainVideo.playsInline = true;
      mainVideo.setAttribute('playsinline', 'true');
      mainVideo.setAttribute('webkit-playsinline', 'true');
      mainVideo.setAttribute('autoplay', 'true');
      mainVideo.srcObject = stream;
      mainVideo.style.transform = (this.activeFacing === 'user') ? 'scaleX(-1)' : 'none';
      mainVideo.style.willChange = 'transform';
      mainVideo.classList.remove('hidden');

      var playRejected = false;
      try {
        var p = mainVideo.play();
        if (p && p.catch) {
          p.catch(function(playErr) {
            playRejected = true;
            engine._diag('play-rejected', { facing: engine.activeFacing, errorName: (playErr && playErr.name) ? String(playErr.name) : 'unknown' });
          });
        }
      } catch (playErr) {
        playRejected = true;
        this._diag('play-threw', { facing: this.activeFacing, errorName: (playErr && playErr.name) ? String(playErr.name) : 'unknown' });
      }

      // C1: readiness is driven by loadedmetadata/canplay/playing/resize (with a
      // dimension poll as fallback) inside a bounded 6s deadline, instead of a
      // fixed 2.5s poll. Merely late metadata no longer tears down a healthy
      // stream: a stream that never decodes a frame returns false and the caller
      // surfaces a recoverable error instead of a black viewfinder.
      var ready = await this.waitForPreview(mainVideo, stream);
      this._readyInfo = {
        ok: ready.ok,
        reason: ready.reason,
        elapsedMs: ready.elapsedMs,
        width: ready.width,
        height: ready.height,
        readyState: ready.readyState,
        facing: this.activeFacing,
        playRejected: playRejected,
        track: this._safeTrackSettings(stream.getVideoTracks ? stream.getVideoTracks()[0] : null)
      };
      this._diag('preview-readiness', this._readyInfo);

      if (!ready.ok) {
        return false;
      }

      // PHASE 1.2: stop() ran during the readiness wait - stream already stopped.
      if (gen !== this._gen) {
        return false;
      }

      // C2: watch this specific track for interruption while it is the live one.
      if (gen === this._gen) this._attachTrackHandlers(stream);
      if (gen === this._gen && this.activeFacing === 'environment' && state && state.cameraFlashEnabled) {
        await this._applyTorchToStream(stream, true);
      }
      if (mainImg) mainImg.classList.add('hidden');
      return true;
    }
    return false;
  },

  async capture() {
    // C1: never capture from a failed startup (blank preview) - retry instead.
    // C2: an automatic recovery must not run over an in-progress capture.
    if (this._isBusy() || this.state === 'ERROR' || this._recoveryInFlight) return;
    // P0 FIX: snapshot _gen at entry so stale-operation checks throughout this
    // async method have a stable reference. Without this, `gen` was undefined in
    // the entire function body, making `gen !== this._gen` always true and
    // silently aborting before openMomentReview() on every successful capture.
    var gen = this._gen;
    this.setState('CAPTURING_REAR');
    this._captureStartedAt = (typeof performance !== 'undefined' && performance.now) ? performance.now() : Date.now();
    this._setShutterEnabled(false);
    // Start the existing 3.0s ambient recording immediately, but do NOT await it.
    this.startAmbientAudioCapture();

    var flash = document.getElementById('cameraFlashOverlay');
    var mainVideo = document.getElementById('cameraMainVideo');
    var mainImg = document.getElementById('cameraMainPreviewImg');
    var hud = document.getElementById('cameraDualCaptureHUD');
    var countdownEl = document.getElementById('cameraDualCountdown');
    var statusTitle = document.getElementById('cameraDualStatusTitle');
    var statusSub = document.getElementById('cameraDualStatusSub');

    var startFacing = this.activeFacing || 'environment';
    var engineRef = this;
    var flashEnabled = Boolean(state && state.cameraFlashEnabled);
    var triggerCaptureFlash = async function(facingMode) {
      if (!flash) return;
      var activeTrack = (state && state.mainMediaStream && state.mainMediaStream.getVideoTracks)
        ? state.mainMediaStream.getVideoTracks()[0]
        : null;
      var hardwareTorchActive = Boolean(
        flashEnabled &&
        facingMode === 'environment' &&
        activeTrack &&
        activeTrack.getCapabilities &&
        activeTrack.getCapabilities().torch &&
        engineRef._hardwareTorchApplied
      );
      var useScreenFlash = flashEnabled && !hardwareTorchActive;
      flash.style.opacity = useScreenFlash ? '1' : '0.32';
      if (useScreenFlash) {
        await new Promise(function(r) { setTimeout(r, 90); });
      }
    };
    var clearCaptureFlash = function() {
      if (!flash) return;
      setTimeout(function() { flash.style.opacity = '0'; }, 120);
    };

    // ==========================================
    // STEP 1: SNAP FIRST FRAME (CURRENT VIEW)
    // ==========================================
    await triggerCaptureFlash(startFacing);
    if (navigator.vibrate) try { navigator.vibrate(45); } catch(e){}

    var firstCanvas = null;
    var firstFrameData = '';
    if (mainVideo && mainVideo.videoWidth > 0 && mainVideo.videoHeight > 0) {
      firstCanvas = kandidDrawVideoFrame(mainVideo, startFacing === 'user');
      if (firstCanvas) {
        firstFrameData = await kandidSerializeCanvasJpeg(firstCanvas, 0.98);
      }
    }
    clearCaptureFlash();

    if (startFacing === 'user') {
      this.frontFrame = firstFrameData;
    } else {
      this.rearFrame = firstFrameData;
    }

    // Freeze first frame on screen during transition
    if (mainImg && firstFrameData) {
      mainImg.src = firstFrameData;
      mainImg.classList.remove('hidden');
    }

    // Show Transition HUD. The overlay is intentionally translucent so the frozen
    // rear frame stays fully visible while the front camera warms up - no black gap.
    if (hud) {
      hud.style.display = 'flex';
      hud.style.background = 'rgba(0,0,0,0.15)';
    }
    var nextFacing = (startFacing === 'environment') ? 'user' : 'environment';
    if (countdownEl) countdownEl.textContent = (nextFacing === 'user') ? '🤳' : '📸';
    if (statusTitle) statusTitle.textContent = (nextFacing === 'user') ? '1/2 REAR CAPTURED! 📸' : '1/2 SELFIE CAPTURED! 🤳';
    if (statusSub) statusSub.textContent = (nextFacing === 'user') ? 'SMILE FOR FRONT SELFIE...' : 'NOW SNAPPING REAR SCENE...';

    // ==========================================
    // STEP 2: SWITCH TO OPPOSITE CAMERA
    // The frozen rear frame above stays visible for the whole switch, and the live
    // video element is only revealed once the new stream is actually decoding.
    // ==========================================
    this.setState('SWITCHING_TO_FRONT');
    var switchOk = await this.startMainPreview(nextFacing);

    // Poll until second video stream is actively delivering decoded frames
    var pollStart = Date.now();
    var frontReady = false;
    while (switchOk && (Date.now() - pollStart) < 3500) {
      if (mainVideo && mainVideo.videoWidth > 0 && mainVideo.videoHeight > 0 && mainVideo.readyState >= 2) {
        frontReady = true;
        break;
      }
      await new Promise(function(r) { setTimeout(r, 50); });
    }

    // PHASE 1.2: a failed front switch must never silently continue into the
    // selfie step or expose a blank video. Keep the frozen rear frame (mainImg
    // was not hidden), restore the lens that worked, re-enable the shutter,
    // surface a short error, and abort this capture without opening Review
    // with a fabricated selfie.
    if (!switchOk || !frontReady) {
      console.warn('[CameraEngine] Front switch failed - recovering (switchOk=' + switchOk + ', frontReady=' + frontReady + ')');
      if (hud) { hud.style.display = 'none'; hud.style.background = ''; }
      await this.startMainPreview(startFacing); // best-effort: reopen the working lens
      if (this.state !== 'IDLE') {              // camera was not closed mid-recovery
        this.setState('READY');
        this._setShutterEnabled(true);
      }
      showToast('Front camera unavailable. Tap the shutter to try again.');
      return;
    }

    // Delay for sensor auto-focus and exposure settling (hardware stability).
    await new Promise(function(r) { setTimeout(r, 400); });

    // ==========================================
    // STEP 3: SNAP SECOND FRAME
    // ==========================================
    this.setState('CAPTURING_FRONT');
    await triggerCaptureFlash(nextFacing);
    if (navigator.vibrate) try { navigator.vibrate(40); } catch(e){}

    var secondCanvas = null;
    var secondFrameData = '';
    if (mainVideo && mainVideo.videoWidth > 0 && mainVideo.videoHeight > 0) {
      secondCanvas = kandidDrawVideoFrame(mainVideo, nextFacing === 'user');
      if (secondCanvas) {
        secondFrameData = await kandidSerializeCanvasJpeg(secondCanvas, 0.98);
      }
    }
    clearCaptureFlash();

    if (nextFacing === 'user') {
      this.frontFrame = secondFrameData;
    } else {
      this.rearFrame = secondFrameData;
    }

    if (hud) { hud.style.display = 'none'; hud.style.background = ''; }

    // PHASE 1.3: Verify both frames were successfully captured.
    // A missing frame must never silently become a fabricated mirrored image.
    if (!this.frontFrame || !this.rearFrame) {
      console.warn('[CameraEngine] Capture incomplete - missing frame (rear=' + Boolean(this.rearFrame) + ', front=' + Boolean(this.frontFrame) + ')');
      if (hud) { hud.style.display = 'none'; hud.style.background = ''; }
      if (gen === this._gen && this.state !== 'IDLE') {
        await this.startMainPreview(startFacing);
        if (gen === this._gen && this.state !== 'IDLE') {
          this.setState('READY');
          this._setShutterEnabled(true);
        }
      }
      showToast('Capture failed: could not capture both perspectives. Please try again.');
      return;
    }

    if (gen !== this._gen || this.state === 'IDLE') {
      return;
    }

    // ==========================================
    // STEP 4: REVIEW OPENS IMMEDIATELY (NO AUDIO WAIT)
    // ==========================================
    // The existing 3.0s ambient recording is already running in the background
    // (started at shutter via startAmbientAudioCapture). It is NOT awaited here,
    // so the visual pipeline never blocks on it. Publish awaits it when needed.
    // composeMoment() is intentionally NOT invoked: the publish payload sends
    // mainImg + pipImg separately and never uses compositeImg, so building the
    // 1080x1350 composite here was dead work on the critical capture path.
    this.compositeImage = this.rearFrame || this.frontFrame || null;
    this.setState('READY_FOR_REVIEW');
    this.stop();

    // Bind to Review state
    state.capturedMomentData = {
      mainImg: this.rearFrame,
      pipImg: this.frontFrame,
      compositeImg: this.compositeImage,
      audioData: this.audioClip || '',
      iso: 'ISO 400',
      aperture: 'f/2.8',
      shutter: '1/250s'
    };

    showToast('Kindid Dual Moment Captured! 📸🤳');
    // PHASE 1.1: preserve the active camera context for the Review/Publish flow.
    // closeCameraStudio() resets the live camera state, so snapshot the context
    // (e.g. PERSPECTIVE + exact clusterId) BEFORE that reset happens. Review and
    // Publish read this snapshot, falling back to the live context when no capture
    // snapshot exists (e.g. native file capture).
    state.reviewCameraContext = state.cameraContext ? Object.assign({}, state.cameraContext) : null;
    closeCameraStudio();
    openMomentReview();
  },

  async composeMoment(rearSrc, frontSrc) {
    return new Promise(function(resolve) {
      if (!rearSrc || !frontSrc) {
        resolve(rearSrc || frontSrc || '');
        return;
      }

      var rearImg = new Image();
      var frontImg = new Image();
      var loadedCount = 0;

      var drawCenterCrop = function(ctx, img, dx, dy, dw, dh) {
        var srcW = img.naturalWidth || img.width || dw;
        var srcH = img.naturalHeight || img.height || dh;
        var targetRatio = dw / dh;
        var srcRatio = srcW / srcH;
        var sx = 0, sy = 0, sw = srcW, sh = srcH;
        if (srcRatio > targetRatio) {
          sw = srcH * targetRatio;
          sx = (srcW - sw) / 2;
        } else {
          sh = srcW / targetRatio;
          sy = (srcH - sh) / 2;
        }
        ctx.drawImage(img, sx, sy, sw, sh, dx, dy, dw, dh);
      };

      var onLoaded = function() {
        loadedCount++;
        if (loadedCount === 2) {
          try {
            var outCanvas = document.createElement('canvas');
            outCanvas.width = 1080;
            outCanvas.height = 1350; // Standard 4:5 Portrait Ratio
            var ctx = outCanvas.getContext('2d');

            // 1. Draw Rear Environment (Main Canvas with Aspect-Ratio-Aware Center Crop)
            drawCenterCrop(ctx, rearImg, 0, 0, outCanvas.width, outCanvas.height);

            // 2. Draw Front Selfie (PiP Top-Left Window with Rounded Corners, Shadow & Center Crop)
            var pipW = 270;
            var pipH = 360;
            var pipX = 36;
            var pipY = 36;
            var radius = 24;

            ctx.save();
            ctx.shadowColor = 'rgba(0, 0, 0, 0.65)';
            ctx.shadowBlur = 24;
            ctx.shadowOffsetX = 0;
            ctx.shadowOffsetY = 8;

            // Clip Rounded Rect
            ctx.beginPath();
            if (ctx.roundRect) {
              ctx.roundRect(pipX, pipY, pipW, pipH, radius);
            } else {
              ctx.rect(pipX, pipY, pipW, pipH);
            }
            ctx.clip();
            drawCenterCrop(ctx, frontImg, pipX, pipY, pipW, pipH);
            ctx.restore();

            // Stroke White Border
            ctx.save();
            ctx.lineWidth = 4;
            ctx.strokeStyle = '#FFFFFF';
            ctx.beginPath();
            if (ctx.roundRect) {
              ctx.roundRect(pipX, pipY, pipW, pipH, radius);
            } else {
              ctx.rect(pipX, pipY, pipW, pipH);
            }
            ctx.stroke();
            ctx.restore();

            resolve(outCanvas.toDataURL('image/jpeg', 0.92));
          } catch(err) {
            console.warn('[CameraEngine] Composition canvas error:', err);
            resolve(rearSrc);
          }
        }
      };

      rearImg.onload = onLoaded;
      rearImg.onerror = function() { resolve(rearSrc); };
      frontImg.onload = onLoaded;
      frontImg.onerror = function() { resolve(rearSrc); };

      rearImg.src = rearSrc;
      frontImg.src = frontSrc;
    });
  },

  async toggleLens() {
    // PHASE 1.2: never let a lens switch race an in-flight capture switch -
    // two concurrent startMainPreview flows can orphan a stream.
    if (this._isBusy()) return;
    playTactileFeedback('shutter');
    var prevFacing = this.activeFacing;
    var nextFacing = (prevFacing === 'environment') ? 'user' : 'environment';
    showToast('Switching to ' + (nextFacing === 'user' ? 'Front Selfie' : 'Rear Lens') + ' ⇄');
    var ok = await this.startMainPreview(nextFacing);
    if (!ok) {
      // PHASE 1.2: flip failed - restore the previous lens instead of leaving
      // a dead preview (the "flip gets stuck" symptom).
      var restored = await this.startMainPreview(prevFacing);
      if (restored) {
        showToast('Camera switch failed. Please try again.');
      } else {
        // C1: both lenses are unusable - surface a recoverable error state
        // instead of a black preview with live-looking controls.
        this.failStartup(this._lastError, (this._readyInfo && this._readyInfo.reason) || 'acquire');
      }
    }
  },


  stop() {
    this._gen++; // PHASE 1.2: invalidate any in-flight stream acquisition
    // C1: closing the studio always returns to a clean, retryable state.
    // C2: a manual close cancels pending recovery and resets its budget.
    this.clearCameraError();
    this._lastError = null;
    this._readyInfo = null;
    this._hardwareTorchApplied = false;
    this._detachTrackHandlers();
    this._clearMuteGrace();
    this._studioActiveAtHide = false;
    this._releasedOnPageHide = false;
    this._pageHideInvalidated = false;
    this._recoveryInFlight = false;
    this._recoveredThisCycle = false;
    this._autoRecoveryCount = 0;
    if (this.mainStream) {
      this._stopStreamTracksSafe(this.mainStream);
      this.mainStream = null;
    }
    if (this.pipStream) {
      this._stopStreamTracksSafe(this.pipStream);
      this.pipStream = null;
    }
    var mainVideo = document.getElementById('cameraMainVideo');
    if (mainVideo && mainVideo.srcObject) {
      this._stopStreamTracksSafe(mainVideo.srcObject);
      mainVideo.srcObject = null;
    }
    state.mainMediaStream = null;
    state.pipMediaStream = null;
    if (state && typeof state === 'object') {
      state.cameraFlashEnabled = false;
      state.cameraZoom = 1.0;
    }
    this._setShutterEnabled(true);
    this.setState('IDLE');
  }
};
window.KandidCameraEngine = KandidCameraEngine;

// Legacy Adapter Bindings
async function openCameraStudio(source, communityId) {
  var isExplicitPerspective = (source === 'event' || source === 'perspective') &&
                              Boolean(state.cameraContext && state.cameraContext.mode === 'PERSPECTIVE' && state.cameraContext.clusterId);

  if (isExplicitPerspective) {
    state.cameraContext.source = source || 'event';
    if (communityId) state.cameraContext.communityId = communityId;
  } else if (source === 'community') {
    state.cameraContext = {
      mode: 'NORMAL',
      clusterId: null,
      clusterName: null,
      communityId: communityId || state.activeCommunityId || null,
      source: 'community'
    };
    state.activeClusterContext = null;
    state.activeClusterCommunityId = null;
    state.activeClusterContextName = null;
    state.reviewCameraContext = null;
  } else if (source === 'place') {
    state.cameraContext = {
      mode: 'NORMAL',
      clusterId: null,
      clusterName: null,
      communityId: communityId || state.activeCommunityId || null,
      source: 'place'
    };
    state.activeClusterContext = null;
    state.activeClusterCommunityId = null;
    state.activeClusterContextName = null;
    state.reviewCameraContext = null;
  } else {
    // Default: Feed / normal camera entry (no args, 'feed', or any non-perspective source)
    state.cameraContext = {
      mode: 'NORMAL',
      clusterId: null,
      clusterName: null,
      communityId: null,
      source: 'feed'
    };
    state.activeClusterContext = null;
    state.activeClusterCommunityId = null;
    state.activeClusterContextName = null;
    state.reviewCameraContext = null;
  }
  if (KandidCameraEngine.state === 'IDLE' || KandidCameraEngine.state === 'ERROR') {
    if (typeof resetCameraControlsUI === 'function') resetCameraControlsUI();
  }
  await KandidCameraEngine.initialize();
}
window.openCameraStudio = openCameraStudio;

var cameraModalHideTimer = null;
function closeCameraStudio() {
  KandidCameraEngine.stop();
  if (typeof resetCameraControlsUI === 'function') resetCameraControlsUI();
  var hud = document.getElementById('cameraDualCaptureHUD');
  if (hud) hud.style.display = 'none';
  var modal = document.getElementById('cameraStudioModal');
  if (modal) {
    modal.classList.remove('translate-y-0', 'opacity-100');
    modal.classList.add('translate-y-full', 'opacity-0');
    // PHASE 1.2: track the hide timer so a fast reopen (close -> tap shutter
    // again within 300ms) can cancel it instead of hiding the modal over a
    // live preview while the single-flight guard holds state READY.
    if (cameraModalHideTimer) clearTimeout(cameraModalHideTimer);
    cameraModalHideTimer = setTimeout(function() {
      modal.style.display = 'none';
      cameraModalHideTimer = null;
    }, 300);
  }
  state.cameraContext = {
    mode: 'NORMAL',
    clusterId: null,
    clusterName: null,
    communityId: null,
    source: 'feed'
  };
  state.activeClusterContext = null;
  state.activeClusterCommunityId = null;
  state.activeClusterContextName = null;
}
window.closeCameraStudio = closeCameraStudio;

async function toggleCameraLens() {
  await KandidCameraEngine.toggleLens();
}
window.toggleCameraLens = toggleCameraLens;

async function takeSnapshot() {
  if (window.KandidObservability) {
    window.KandidObservability.captureEvent('capture_started', { mode: 'dual' });
  }
  playTactileFeedback('shutter');
  await KandidCameraEngine.capture();
}
window.takeSnapshot = takeSnapshot;

// C1: user-initiated retry after a failed camera startup. Bounded to one attempt
// per tap (no automatic loops); initialize() is single-flight.
window.retryCameraStudio = async function () {
  var engine = window.KandidCameraEngine;
  if (!engine) return;
  engine.clearCameraError();
  engine._gen++;            // invalidate any in-flight acquisition
  engine.setState('IDLE');  // explicit, recoverable reset before re-acquiring
  await engine.initialize();
};

var isFlashEnabled = false;
var currentCameraZoom = 1.0;

function syncCameraFlashUI(enabled) {
  var active = Boolean(enabled);
  var flashBtn = document.getElementById('cameraPreviewFlashBtn');
  var flashSlash = document.getElementById('cameraFlashSlashLine');
  if (flashSlash) flashSlash.style.display = active ? 'none' : 'block';
  if (flashBtn) {
    flashBtn.classList.remove('text-white/90');
    if (active) {
      flashBtn.classList.add('text-amber-400', 'border-amber-400/50', 'bg-amber-500/20');
      flashBtn.classList.remove('text-white', 'border-white/15', 'bg-black/50', 'hover:bg-black/65');
    } else {
      flashBtn.classList.remove('text-amber-400', 'border-amber-400/50', 'bg-amber-500/20');
      flashBtn.classList.add('text-white', 'border-white/15', 'bg-black/50', 'hover:bg-black/65');
    }
    if (flashBtn.setAttribute) {
      flashBtn.setAttribute('aria-pressed', active ? 'true' : 'false');
    }
    flashBtn.title = active ? 'Flash: On' : 'Flash: Off';
  }
}

function resetCameraControlsUI() {
  isFlashEnabled = false;
  currentCameraZoom = 1.0;
  if (typeof state === 'object' && state) {
    state.cameraFlashEnabled = false;
    state.cameraZoom = 1.0;
  }
  syncCameraFlashUI(false);
  var flash = document.getElementById('cameraFlashOverlay');
  if (flash) flash.style.opacity = '0';
  var zoomEl = document.getElementById('cameraZoomIndicator');
  if (zoomEl) zoomEl.textContent = '1.0x';
}

async function triggerFlashSimulation() {
  isFlashEnabled = !isFlashEnabled;
  if (typeof state === 'object' && state) {
    state.cameraFlashEnabled = isFlashEnabled;
  }
  syncCameraFlashUI(isFlashEnabled);

  var stream = (KandidCameraEngine && KandidCameraEngine.mainStream) || (state && state.mainMediaStream) || null;
  var flash = document.getElementById('cameraFlashOverlay');

  if (!isFlashEnabled) {
    if (flash) flash.style.opacity = '0';
    if (KandidCameraEngine && typeof KandidCameraEngine._applyTorchToStream === 'function') {
      await KandidCameraEngine._applyTorchToStream(stream, false);
    }
    showToast('Flash Off');
    return;
  }

  var facing = (KandidCameraEngine && KandidCameraEngine.activeFacing) || (state && state.cameraFacingMode) || 'environment';
  if (facing === 'user') {
    if (KandidCameraEngine) KandidCameraEngine._hardwareTorchApplied = false;
    showToast('Screen Selfie Flash ON ⚡');
    return;
  }

  var torchApplied = false;
  if (KandidCameraEngine && typeof KandidCameraEngine._applyTorchToStream === 'function') {
    torchApplied = await KandidCameraEngine._applyTorchToStream(stream, true);
  }
  showToast(torchApplied ? 'Flash Torch ON ⚡' : 'Screen Flash ON ⚡ (Torch N/A)');
}
window.triggerFlashSimulation = triggerFlashSimulation;

async function cycleCameraZoom() {
  var curr = (typeof state === 'object' && state && state.cameraZoom) ? state.cameraZoom : currentCameraZoom;
  currentCameraZoom = (curr === 1.0) ? 2.0 : 1.0;
  if (typeof state === 'object' && state) {
    state.cameraZoom = currentCameraZoom;
  }
  var zoomEl = document.getElementById('cameraZoomIndicator');
  if (zoomEl) zoomEl.textContent = currentCameraZoom.toFixed(1) + 'x';

  var activeStream = (KandidCameraEngine && KandidCameraEngine.mainStream) || (state && state.mainMediaStream) || null;
  if (activeStream && activeStream.getVideoTracks) {
    try {
      var track = activeStream.getVideoTracks()[0];
      if (track && track.getCapabilities && track.getCapabilities().zoom) {
        var caps = track.getCapabilities().zoom;
        var targetZoom = (currentCameraZoom === 2.0) ? Math.min(caps.max || 2, 2.0) : Math.max(caps.min || 1, 1.0);
        await track.applyConstraints({ advanced: [{ zoom: targetZoom }] });
        return;
      }
    } catch(e) {}
  }
  // Subtle digital preview zoom fallback for preview experience
  var mainVideo = document.getElementById('cameraMainVideo');
  if (mainVideo) {
    var baseTransform = (state.cameraFacingMode === 'user') ? 'scaleX(-1) ' : '';
    mainVideo.style.transform = baseTransform + (currentCameraZoom === 2.0 ? 'scale(1.25)' : 'scale(1)');
  }
}
window.cycleCameraZoom = cycleCameraZoom;

function swapReviewImages() {
  var main = document.getElementById('reviewMainImg');
  var pip = document.getElementById('reviewPipImg');
  if (main && pip && state.capturedMomentData) {
    var tmp = main.src;
    main.src = pip.src;
    pip.src = tmp;
    state.capturedMomentData.mainImg = main.src;
    state.capturedMomentData.pipImg = pip.src;
    showToast('Swapped Main & Selfie Views ⇄');
  }
}
window.swapReviewImages = swapReviewImages;

function handleNativeFileCapture(event) {
  var file = event.target.files && event.target.files[0];
  if (!file) return;

  if (typeof captureCurrentGeoLocation === 'function') {
    captureCurrentGeoLocation();
  }

  var reader = new FileReader();
  reader.onload = function(e) {
    var dataUrl = e.target.result;
    stopHardwareCameraStreams();

    state.capturedMomentData = {
      mainImg: dataUrl,
      pipImg: (state.currentUser && state.currentUser.avatar_url) ? state.currentUser.avatar_url : dataUrl,
      audioData: '',
      iso: 'ISO 200',
      aperture: 'f/1.8',
      shutter: '1/400s'
    };

    closeCameraStudio();
    openMomentReview();
  };
  reader.readAsDataURL(file);
}
window.handleNativeFileCapture = handleNativeFileCapture;

function openMomentReview() {
  if (window.KandidObservability) {
    window.KandidObservability.captureEvent('capture_completed', {
      has_audio: Boolean(state.recordedAudioDataUrl || (state.capturedMomentData && state.capturedMomentData.audioData)),
      duration_ms: 3000
    });
  }
  if (state.activeScreen !== 'feed') {
    state.isOpeningReview = true;
    switchScreenView('feed');
    state.isOpeningReview = false;
  }

  ['feedContentStream', 'campusContentStream', 'globalContentStream', 'nearbyContentStream'].forEach(function(id) {
    var el = document.getElementById(id);
    if (el) el.style.display = 'none';
  });

  var reviewStream = document.getElementById('reviewContentStream');
  if (reviewStream) {
    reviewStream.style.display = 'block';
    reviewStream.classList.remove('hidden');
  }

  // Scroll to top of viewport so review card is immediately visible
  var viewport = document.getElementById('mainViewport');
  if (viewport) viewport.scrollTop = 0;

  // Bind real captured image to review
  var reviewMain = document.getElementById('reviewMainImg');
  var reviewPip = document.getElementById('reviewPipImg');
  if (reviewMain && state.capturedMomentData) reviewMain.src = state.capturedMomentData.mainImg;
  if (reviewPip && state.capturedMomentData) reviewPip.src = state.capturedMomentData.pipImg;

  var statusMode = document.getElementById('statusBarModeTag');
  if (statusMode) statusMode.textContent = 'REVIEW';

  var timeHud = document.getElementById('reviewTimeHUD');
  if (timeHud) {
    var now = new Date();
    timeHud.textContent = now.toLocaleTimeString([], {hour: '2-digit', minute:'2-digit'});
  }

  // Setup Capture Context options
  setupReviewContextUI();
}
window.openMomentReview = openMomentReview;

var REVIEW_COMMUNITY_PAGE_SIZE = 20;

function resetReviewDestinationState() {
  state.reviewJoinedCommunities = [];
  state.reviewDestinationMode = 'personal';
  state.reviewCommunitiesLoading = false;
  state.reviewCommunitiesError = '';
  state.reviewContextRequestId = (state.reviewContextRequestId || 0) + 1;
  state.reviewCommunityPickerQuery = '';
  state.reviewCommunityPickerLimit = REVIEW_COMMUNITY_PAGE_SIZE;
  closeReviewCommunityPicker();
}

function getReviewSelectedCommunity() {
  if (!state.activeCommunityId) return null;
  for (var i = 0; i < state.reviewJoinedCommunities.length; i++) {
    if (String(state.reviewJoinedCommunities[i].id) === String(state.activeCommunityId)) {
      return state.reviewJoinedCommunities[i];
    }
  }
  return null;
}

function renderReviewDestinationOptions() {
  var listEl = document.getElementById('reviewCommunityOptionsList');
  if (!listEl) return;

  var selected = getReviewSelectedCommunity();
  var isCommunitySelected = state.reviewDestinationMode === 'community' && Boolean(selected);
  if (state.reviewDestinationMode === 'community' && !selected) {
    state.reviewDestinationMode = 'personal';
    state.activeCommunityId = '';
    state.selectedReviewCommunity = 'Personal (Feed)';
  }

  var personalBadgeClass = isCommunitySelected
    ? 'font-mono-tag text-[8px] text-zinc-500 bg-zinc-800 px-1.5 py-0.5 rounded'
    : 'font-mono-tag text-[8px] text-amber-400 font-bold bg-amber-500/10 border border-amber-500/30 px-1.5 py-0.5 rounded';
  var personalRowClass = isCommunitySelected
    ? 'border-white/[.04] bg-zinc-900/90'
    : 'border-amber-500/40 bg-amber-500/10';

  var html = '<label id="reviewDestinationPersonalRow" class="flex items-center justify-between p-2.5 rounded-xl border ' + personalRowClass + ' hover:border-amber-500/40 cursor-pointer transition active:scale-[0.99]">' +
    '<div class="flex items-center gap-2">' +
      '<input type="radio" name="reviewCommunityDest" value="Personal (Feed)" data-comm-id="" data-comm-type="Feed" ' + (isCommunitySelected ? '' : 'checked') + ' onchange="onReviewCommunityChange(this)" class="accent-amber-500 w-3.5 h-3.5">' +
      '<span class="text-xs">✨</span>' +
      '<span class="text-xs font-bold text-white">Personal (Feed)</span>' +
    '</div>' +
    '<span class="' + personalBadgeClass + '">' + (isCommunitySelected ? 'FEED' : 'SELECTED') + '</span>' +
  '</label>';

  if (state.reviewCommunitiesLoading) {
    html += '<div class="py-2 text-center text-[10px] text-zinc-500 font-mono-tag animate-pulse">Loading your communities...</div>';
  } else if (state.reviewCommunitiesError) {
    html += '<button type="button" onclick="setupReviewContextUI()" class="w-full p-2.5 rounded-xl bg-zinc-900/90 border border-white/[.04] flex items-center justify-between text-left cursor-pointer hover:border-amber-500/40 transition active:scale-[0.99]">' +
      '<span class="text-[10px] text-zinc-400 font-mono-tag">Communities unavailable</span>' +
      '<span class="font-mono-tag text-[8px] text-amber-400 font-bold">RETRY</span>' +
    '</button>';
  } else if (state.reviewJoinedCommunities.length > 0) {
    var commRowClass = isCommunitySelected
      ? 'border-amber-500/40 bg-amber-500/10'
      : 'border-white/[.04] bg-zinc-900/90';
    var commBadgeClass = isCommunitySelected
      ? 'font-mono-tag text-[8px] text-amber-400 font-bold bg-amber-500/10 border border-amber-500/30 px-1.5 py-0.5 rounded'
      : 'font-mono-tag text-[8px] text-zinc-500 bg-zinc-800 px-1.5 py-0.5 rounded';
    html += '<button type="button" id="reviewDestinationCommunityBtn" onclick="openReviewCommunityPicker()" class="w-full flex items-center justify-between p-2.5 rounded-xl border ' + commRowClass + ' hover:border-amber-500/40 cursor-pointer transition active:scale-[0.99] text-left">' +
      '<span class="flex items-center gap-2 min-w-0">' +
        '<span class="w-7 h-7 rounded-xl bg-amber-500/10 border border-amber-500/30 flex items-center justify-center text-xs shrink-0">' + escapeHtml(selected ? (selected.icon || '📍') : '📍') + '</span>' +
        '<span class="min-w-0">' +
          '<span class="block font-mono-tag text-[8px] text-amber-500 font-bold uppercase tracking-widest">COMMUNITY</span>' +
          '<span id="reviewDestinationCommunityName" class="block text-xs font-bold text-white truncate">' + escapeHtml(selected ? selected.name : 'Choose a community') + '</span>' +
        '</span>' +
      '</span>' +
      '<span class="' + commBadgeClass + '">' + (isCommunitySelected ? 'SELECTED' : 'CHOOSE ⌄') + '</span>' +
    '</button>';
  }

  listEl.innerHTML = html;
}
window.renderReviewDestinationOptions = renderReviewDestinationOptions;

function onReviewCommunityChange(inputEl) {
  if (!inputEl) return;
  var commId = inputEl.getAttribute('data-comm-id') || '';
  if (commId) {
    var found = null;
    for (var i = 0; i < state.reviewJoinedCommunities.length; i++) {
      if (String(state.reviewJoinedCommunities[i].id) === String(commId)) {
        found = state.reviewJoinedCommunities[i];
        break;
      }
    }
    if (!found) {
      renderReviewDestinationOptions();
      return;
    }
    state.reviewDestinationMode = 'community';
    state.activeCommunityId = found.id;
    state.selectedReviewCommunity = found.name;
  } else {
    state.reviewDestinationMode = 'personal';
    state.activeCommunityId = '';
    state.selectedReviewCommunity = 'Personal (Feed)';
  }
  renderReviewDestinationOptions();
}
window.onReviewCommunityChange = onReviewCommunityChange;

function selectReviewDestinationCommunity(commId) {
  var selected = null;
  for (var i = 0; i < state.reviewJoinedCommunities.length; i++) {
    if (String(state.reviewJoinedCommunities[i].id) === String(commId)) {
      selected = state.reviewJoinedCommunities[i];
      break;
    }
  }
  if (!selected) {
    showToast('That community is no longer available.');
    return;
  }
  state.reviewDestinationMode = 'community';
  state.activeCommunityId = selected.id;
  state.selectedReviewCommunity = selected.name;
  closeReviewCommunityPicker();
  renderReviewDestinationOptions();
}
window.selectReviewDestinationCommunity = selectReviewDestinationCommunity;

function selectReviewDestinationPersonal() {
  state.reviewDestinationMode = 'personal';
  state.activeCommunityId = '';
  state.selectedReviewCommunity = 'Personal (Feed)';
  closeReviewCommunityPicker();
  renderReviewDestinationOptions();
}
window.selectReviewDestinationPersonal = selectReviewDestinationPersonal;

function openReviewCommunityPicker() {
  if (!state.reviewJoinedCommunities.length) return;
  var modal = document.getElementById('reviewCommunityPickerModal');
  if (!modal) return;
  state.reviewCommunityPickerQuery = '';
  state.reviewCommunityPickerLimit = REVIEW_COMMUNITY_PAGE_SIZE;
  modal.style.display = 'flex';
  modal.setAttribute('aria-hidden', 'false');
  var searchEl = document.getElementById('reviewCommunitySearchInput');
  if (searchEl) searchEl.value = '';
  renderReviewCommunityPicker();
  var listEl = document.getElementById('reviewCommunityPickerList');
  if (listEl) listEl.scrollTop = 0;
  if (searchEl) setTimeout(function() { try { searchEl.focus(); } catch(e) {} }, 0);
}
window.openReviewCommunityPicker = openReviewCommunityPicker;

function closeReviewCommunityPicker() {
  var modal = document.getElementById('reviewCommunityPickerModal');
  if (!modal || modal.style.display === 'none') return;
  modal.style.display = 'none';
  modal.setAttribute('aria-hidden', 'true');
  var trigger = document.getElementById('reviewDestinationCommunityBtn');
  if (trigger && typeof trigger.focus === 'function') trigger.focus();
}
window.closeReviewCommunityPicker = closeReviewCommunityPicker;

function handleReviewCommunityPickerKeydown(event) {
  if (event && event.key === 'Escape') {
    event.preventDefault();
    closeReviewCommunityPicker();
  }
}
window.handleReviewCommunityPickerKeydown = handleReviewCommunityPickerKeydown;

function filterReviewCommunityPicker(value) {
  state.reviewCommunityPickerQuery = value || '';
  state.reviewCommunityPickerLimit = REVIEW_COMMUNITY_PAGE_SIZE;
  renderReviewCommunityPicker();
  var listEl = document.getElementById('reviewCommunityPickerList');
  if (listEl) listEl.scrollTop = 0;
}
window.filterReviewCommunityPicker = filterReviewCommunityPicker;

function loadMoreReviewCommunities() {
  var listEl = document.getElementById('reviewCommunityPickerList');
  var previousScroll = listEl ? listEl.scrollTop : 0;
  state.reviewCommunityPickerLimit = (state.reviewCommunityPickerLimit || REVIEW_COMMUNITY_PAGE_SIZE) + REVIEW_COMMUNITY_PAGE_SIZE;
  renderReviewCommunityPicker();
  if (listEl) listEl.scrollTop = previousScroll;
}
window.loadMoreReviewCommunities = loadMoreReviewCommunities;

function renderReviewCommunityPicker() {
  var listEl = document.getElementById('reviewCommunityPickerList');
  if (!listEl) return;

  // /api/community/my currently has no reliable recent-activity field, so preserve
  // the server's membership order rather than inventing a recency ranking.
  var query = (state.reviewCommunityPickerQuery || '').trim().toLowerCase();
  var filtered = [];
  for (var i = 0; i < state.reviewJoinedCommunities.length; i++) {
    var c = state.reviewJoinedCommunities[i];
    var haystack = [c.name, c.type, c.city].filter(Boolean).join(' ').toLowerCase();
    if (!query || haystack.indexOf(query) !== -1) filtered.push(c);
  }

  var limit = state.reviewCommunityPickerLimit || REVIEW_COMMUNITY_PAGE_SIZE;
  var shown = filtered.slice(0, limit);
  if (!shown.length) {
    listEl.innerHTML = '<div class="py-8 text-center text-[11px] text-zinc-500 font-mono-tag">' +
      (query ? 'No joined communities match that search.' : 'No communities available to select.') +
    '</div>';
    return;
  }

  var html = shown.map(function(c) {
    var isSelected = state.reviewDestinationMode === 'community' && String(c.id) === String(state.activeCommunityId);
    var rowClass = isSelected
      ? 'border-amber-500/50 bg-amber-500/10'
      : 'border-white/[.06] bg-zinc-950 hover:border-zinc-700';
    var badgeClass = isSelected
      ? 'font-mono-tag text-[8px] text-amber-400 font-bold bg-amber-500/20 px-2 py-0.5 rounded'
      : 'font-mono-tag text-[8px] text-zinc-500 bg-zinc-900 px-2 py-0.5 rounded border border-zinc-800';
    return '<button type="button" onclick="selectReviewDestinationCommunity(\'' + jsAttr(c.id) + '\')" class="w-full p-3 rounded-xl border ' + rowClass + ' flex items-center justify-between gap-2 text-left cursor-pointer active:scale-[0.99] transition">' +
      '<span class="flex items-center gap-2.5 min-w-0">' +
        '<span class="w-7 h-7 rounded-xl bg-amber-500/10 border border-amber-500/30 flex items-center justify-center text-xs shrink-0">' + escapeHtml(c.icon || '📍') + '</span>' +
        '<span class="min-w-0">' +
          '<span class="block text-xs font-bold text-white truncate">' + escapeHtml(c.name) + '</span>' +
          '<span class="block text-[9px] text-zinc-400 font-mono-tag">' + escapeHtml(c.type || 'Community') + (c.city ? ' · ' + escapeHtml(c.city) : '') + '</span>' +
        '</span>' +
      '</span>' +
      '<span class="' + badgeClass + '">' + (isSelected ? 'SELECTED' : 'CHOOSE') + '</span>' +
    '</button>';
  }).join('');

  if (filtered.length > shown.length) {
    html += '<button type="button" onclick="loadMoreReviewCommunities()" class="w-full py-2.5 rounded-xl bg-zinc-900 border border-zinc-800 text-zinc-400 hover:text-white font-mono-tag text-[9px] font-bold uppercase tracking-wider cursor-pointer transition active:scale-[0.99]">Load ' + Math.min(REVIEW_COMMUNITY_PAGE_SIZE, filtered.length - shown.length) + ' more</button>';
  }
  listEl.innerHTML = html;
}
window.renderReviewCommunityPicker = renderReviewCommunityPicker;

async function setupReviewContextUI() {
  var locEl = document.getElementById('reviewApproxLocation');
  var listEl = document.getElementById('reviewCommunityOptionsList');

  var userFallbackLoc = (state.currentUser && (state.currentUser.location_city || state.currentUser.city || state.currentUser.campus)) || '';
  var approxLocName = state.currentGeoApprox ?
    (state.currentGeoApprox.startsWith('Near ') ? state.currentGeoApprox : ('Near ' + state.currentGeoApprox)) :
    (userFallbackLoc ? (userFallbackLoc.startsWith('Near ') ? userFallbackLoc : ('Near ' + userFallbackLoc)) : '');

  if (locEl) locEl.textContent = approxLocName ? ('⌖ ' + approxLocName) : '⌖ Around you';

  if (!listEl) return;

  var reviewCtx = state.reviewCameraContext || state.cameraContext;
  var isPerspective = Boolean(reviewCtx && reviewCtx.mode === 'PERSPECTIVE' && reviewCtx.clusterId);
  state.reviewContextRequestId = (state.reviewContextRequestId || 0) + 1;
  var requestId = state.reviewContextRequestId;
  closeReviewCommunityPicker();

  if (isPerspective) {
    state.reviewJoinedCommunities = [];
    state.reviewDestinationMode = 'personal';
    state.reviewCommunitiesLoading = false;
    state.reviewCommunitiesError = '';
    var clusterName = (reviewCtx && reviewCtx.clusterName) || 'Shared Event';
    listEl.innerHTML =
      '<div class="p-3 rounded-2xl bg-zinc-900 border border-amber-500/30 flex items-center justify-between">' +
        '<div class="flex items-center gap-2.5">' +
          '<div class="w-7 h-7 rounded-xl bg-amber-500/10 border border-amber-500/30 flex items-center justify-center text-xs">📷</div>' +
          '<div>' +
            '<span class="text-[9px] font-mono-tag text-amber-500 font-bold uppercase tracking-wider block">PERSPECTIVE</span>' +
            '<span class="text-xs font-bold text-white">↳ ' + escapeHtml(clusterName) + '</span>' +
          '</div>' +
        '</div>' +
        '<span class="font-mono-tag text-[8px] text-amber-400 font-bold bg-amber-500/10 border border-amber-500/30 px-2 py-0.5 rounded-full uppercase">LOCKED</span>' +
      '</div>';
    return;
  }

  var targetCommId = (state.cameraContext && state.cameraContext.communityId) || state.activeCommunityId || '';
  state.reviewJoinedCommunities = [];
  state.reviewDestinationMode = 'personal';
  state.activeCommunityId = '';
  state.selectedReviewCommunity = 'Personal (Feed)';
  state.reviewCommunitiesLoading = true;
  state.reviewCommunitiesError = '';
  renderReviewDestinationOptions();

  var res = await apiRequest('/api/community/my');
  if (requestId !== state.reviewContextRequestId) return;
  state.reviewCommunitiesLoading = false;

  if (!res || !res.success || !Array.isArray(res.communities)) {
    state.reviewCommunitiesError = 'Communities unavailable';
    renderReviewDestinationOptions();
    return;
  }

  var seen = {};
  var joined = [];
  res.communities.forEach(function(c) {
    if (!c || !c.id || !c.name) return;
    var id = String(c.id);
    if (seen[id]) return;
    if (String(c.name).toLowerCase() === 'personal (feed)') return;
    seen[id] = true;
    joined.push({
      id: c.id,
      name: c.name,
      type: c.type || 'Community',
      icon: c.icon || '📍',
      city: c.city || ''
    });
  });
  state.reviewJoinedCommunities = joined;

  // Default is ALWAYS Personal (Feed) unless this capture was opened with a valid
  // joined-community context. A stale/removed community falls back to Personal.
  var target = null;
  if (targetCommId) {
    for (var i = 0; i < joined.length; i++) {
      if (String(joined[i].id) === String(targetCommId)) {
        target = joined[i];
        break;
      }
    }
  }
  if (target) {
    state.reviewDestinationMode = 'community';
    state.activeCommunityId = target.id;
    state.selectedReviewCommunity = target.name;
  } else {
    state.reviewDestinationMode = 'personal';
    state.activeCommunityId = '';
    state.selectedReviewCommunity = 'Personal (Feed)';
  }
  renderReviewDestinationOptions();
}
window.setupReviewContextUI = setupReviewContextUI;

function closeMomentReview() {
  var reviewStream = document.getElementById('reviewContentStream');
  if (reviewStream) reviewStream.style.display = 'none';
  state.activeCommunityId = null;
  state.selectedReviewCommunity = null;
  state.reviewCameraContext = null;
  state.cameraContext = {
    mode: 'NORMAL',
    clusterId: null,
    clusterName: null,
    communityId: null,
    source: 'feed'
  };
  state.activeClusterContext = null;
  state.activeClusterCommunityId = null;
  state.activeClusterContextName = null;
  resetReviewDestinationState();
  selectSubTab(state.activeCircle || 'foryou');
}
window.closeMomentReview = closeMomentReview;

async function retakeMomentFromReview() {
  if (activeAudioInstance) {
    try { activeAudioInstance.pause(); } catch(e) {}
    activeAudioInstance = null;
  }

  // Preserve user's intended community/destination across retakes
  var savedComm = state.selectedReviewCommunity;
  var savedCommId = state.activeCommunityId;
  var savedCommMode = state.reviewDestinationMode;
  var savedCtx = state.reviewCameraContext || state.cameraContext;

  var reviewStream = document.getElementById('reviewContentStream');
  if (reviewStream) reviewStream.style.display = 'none';

  // Clear previous captured frames to prevent stale reuse
  state.capturedMomentData = null;
  state.recordedAudioDataUrl = '';
  if (window.KandidCameraEngine) {
    KandidCameraEngine.rearFrame = null;
    KandidCameraEngine.frontFrame = null;
    KandidCameraEngine.compositeImage = null;
    KandidCameraEngine.audioClip = null;
  }

  // Restore destination context for subsequent review
  state.selectedReviewCommunity = savedComm;
  state.activeCommunityId = savedCommId;
  state.reviewDestinationMode = savedCommMode || (savedCommId ? 'community' : 'personal');
  if (savedCtx) state.cameraContext = Object.assign({}, savedCtx);

  await openCameraStudio();
}
window.retakeMomentFromReview = retakeMomentFromReview;

var activeAudioInstance = null;

async function playReviewAudio() {
  if ((!state.capturedMomentData || !state.capturedMomentData.audioData) &&
      window.KandidCameraEngine && typeof KandidCameraEngine.awaitPendingAudio === 'function') {
    // Ambient audio may still be finishing in the background; wait for it.
    await KandidCameraEngine.awaitPendingAudio();
  }
  if (state.capturedMomentData && state.capturedMomentData.audioData) {
    if (activeAudioInstance) {
      activeAudioInstance._kandidAborted = true;
      activeAudioInstance.pause();
    }
    var audio = new Audio(state.capturedMomentData.audioData);
    activeAudioInstance = audio;
    var errReported = false;
    var playToastShown = false;
    function reportReviewFailure() {
      if (audio._kandidAborted || errReported) return;
      errReported = true;
      if (activeAudioInstance === audio) activeAudioInstance = null;
      showToast('Ambient audio unavailable on this device');
    }
    audio.onerror = function() {
      console.warn('Ambient audio could not be loaded (unsupported format or blocked by content policy)');
      reportReviewFailure();
    };
    audio.onended = function() {
      if (activeAudioInstance === audio) activeAudioInstance = null;
    };
    var p = audio.play();
    if (p && typeof p.then === 'function') {
      p.then(function() {
        if (!audio._kandidAborted && !errReported && activeAudioInstance === audio && !playToastShown) {
          playToastShown = true;
          showToast('Playing 3.0s Ambient Sound 🔊');
        }
      }).catch(function(e) {
        if (e && e.name === 'AbortError') return;
        console.warn('Playback error', e);
        reportReviewFailure();
      });
    } else {
      showToast('Playing 3.0s Ambient Sound 🔊');
    }
  } else {
    showToast('No ambient audio recorded for this capture');
  }
}
window.playReviewAudio = playReviewAudio;

function playFeedAudio(audioUrl) {
  if (!audioUrl) {
    showToast('Ambient audio unavailable for this moment');
    return;
  }
  if (activeAudioInstance && activeAudioInstance._kandidUrl === audioUrl && !activeAudioInstance.paused && !activeAudioInstance.ended) {
    activeAudioInstance.pause();
    showToast('Paused ambient sound');
    return;
  }
  if (activeAudioInstance) {
    activeAudioInstance._kandidAborted = true;
    activeAudioInstance.pause();
  }

  function cloudinaryAudioMp3Url(url) {
    if (typeof url !== 'string') return '';
    var trimmed = url.trim();
    var m = /^(https:\/\/res\.cloudinary\.com\/[^/]+\/video\/upload\/)(?!s--[^/]+--\/)(.+?)\.(?:webm|ogg|wav|m4a)([?#].*)?$/i.exec(trimmed);
    if (!m) return '';
    return m[1] + m[2] + '.mp3' + (m[3] || '');
  }

  var mp3Fallback = cloudinaryAudioMp3Url(audioUrl);
  var ua = typeof navigator !== 'undefined' && navigator.userAgent ? navigator.userAgent : '';
  var isAppleWebKit = /safari/i.test(ua) && !/chrome|crios|fxios|edg|android/i.test(ua);
  var initialSrc = (isAppleWebKit && mp3Fallback) ? mp3Fallback : audioUrl;
  var alternateSrc = (initialSrc === mp3Fallback && mp3Fallback !== audioUrl)
    ? audioUrl
    : ((mp3Fallback && mp3Fallback !== initialSrc) ? mp3Fallback : '');

  var audio = new Audio(initialSrc);
  audio._kandidUrl = audioUrl;
  activeAudioInstance = audio;

  var attemptToken = 0;
  var triedAlternate = false;
  var errorReported = false;
  var playToastShown = false;

  audio.onended = function() {
    if (activeAudioInstance === audio) activeAudioInstance = null;
  };

  function runAttempt(srcUrl) {
    var myToken = ++attemptToken;
    function handleFailure() {
      if (myToken !== attemptToken || audio._kandidAborted || errorReported) return;
      if (!triedAlternate && alternateSrc && alternateSrc !== srcUrl) {
        triedAlternate = true;
        audio.src = alternateSrc;
        runAttempt(alternateSrc);
        return;
      }
      errorReported = true;
      if (activeAudioInstance === audio) activeAudioInstance = null;
      showToast('Ambient audio unavailable for this moment');
    }

    audio.onerror = function() {
      console.warn('Ambient audio could not be loaded (unsupported format or blocked by content policy)');
      handleFailure();
    };

    var playPromise = audio.play();
    if (playPromise && typeof playPromise.then === 'function') {
      playPromise.then(function() {
        if (myToken !== attemptToken || audio._kandidAborted || errorReported || activeAudioInstance !== audio) return;
        if (!playToastShown) {
          playToastShown = true;
          showToast('Playing 3.0s Ambient Sound 🔊');
        }
      }).catch(function(e) {
        if (e && e.name === 'AbortError') return;
        console.warn('Audio play error', e);
        handleFailure();
      });
    } else if (!audio._kandidAborted && !errorReported && !playToastShown) {
      playToastShown = true;
      showToast('Playing 3.0s Ambient Sound 🔊');
    }
  }

  runAttempt(initialSrc);
}
window.playFeedAudio = playFeedAudio;

async function publishCapturedMoment() {
  if (state._publishMomentInFlight) return;
  var pubBtn = document.querySelector('button[onclick="publishCapturedMoment()"]');
  if (pubBtn && pubBtn.disabled) return;
  state._publishMomentInFlight = true;

  var mutEpoch = typeof _getFeedSessionEpoch === 'function' ? _getFeedSessionEpoch() : 0;
  var mutToken = typeof _getActiveAuthTokenValue === 'function' ? _getActiveAuthTokenValue() : '';
  var captionInput = document.getElementById('reviewCaptionInput');
  var caption = captionInput ? captionInput.value.trim() : '';

  var origText = pubBtn ? pubBtn.innerHTML : '';
  var data = null;
  var payload;
  var isPerspective = false;
  var reviewCtx = null;
  var geoUnavailable = false;

  try {
    showToast('Sharing your Moment...');

    var userFallbackLoc = (state.currentUser && (state.currentUser.location_city || state.currentUser.city || state.currentUser.campus)) || '';
    var approxLocName = state.currentGeoApprox ?
      (state.currentGeoApprox.startsWith('Near ') ? state.currentGeoApprox : ('Near ' + state.currentGeoApprox)) :
      (userFallbackLoc ? (userFallbackLoc.startsWith('Near ') ? userFallbackLoc : ('Near ' + userFallbackLoc)) : '');

    // Ensure the existing 3.0s ambient recording (started at shutter, running in the
    // background) is attached before building the payload. Publish is the ONLY place
    // the visual capture path waits for audio, and only when Publish is tapped.
    if (window.KandidCameraEngine && typeof KandidCameraEngine.awaitPendingAudio === 'function') {
      await KandidCameraEngine.awaitPendingAudio();
    }

    reviewCtx = state.reviewCameraContext || state.cameraContext;
    isPerspective = Boolean(reviewCtx && reviewCtx.mode === 'PERSPECTIVE' && reviewCtx.clusterId);

    if (isPerspective) {
      var perspClusterId = reviewCtx.clusterId;
      var perspCommId = (reviewCtx && reviewCtx.communityId) || '';
      var perspLoc = (reviewCtx && reviewCtx.clusterName) || approxLocName;
      payload = {
        caption: caption,
        circle: 'campus',
        region: 'all',
        locationCity: approxLocName,
        community: '',
        community_id: perspCommId,
        primary_community_id: perspCommId,
        context_community_id: '',
        context_location: perspLoc,
        mainImg: state.capturedMomentData ? state.capturedMomentData.mainImg : '',
        pipImg: state.capturedMomentData ? state.capturedMomentData.pipImg : '',
        audioData: state.capturedMomentData ? state.capturedMomentData.audioData : '',
        audioDuration: '3.0s',
        iso: 'ISO 400',
        aperture: 'f/2.8',
        shutter: '1/250s',
        is_daily_mission: false,
        event_id: state.activeEventId || '',
        cluster_id: perspClusterId
      };
    } else {
      var selectedJoinedCommunity = state.reviewDestinationMode === 'community' ? getReviewSelectedCommunity() : null;
      if (state.reviewDestinationMode === 'community' && !selectedJoinedCommunity) {
        showToast('That community is no longer available. Choose a destination.');
        return;
      }

      var isPersonalFeed = !selectedJoinedCommunity;
      var chosenCommunity = isPersonalFeed ? 'Personal (Feed)' : selectedJoinedCommunity.name;
      var chosenCommId = isPersonalFeed ? '' : selectedJoinedCommunity.id;
      var finalCommId = isPersonalFeed ? '' : chosenCommId;
      var finalPrimaryComm = isPersonalFeed ? '' : chosenCommId;

      payload = {
        caption: caption,
        circle: state.activeCircle || 'campus',
        region: 'all',
        locationCity: approxLocName,
        community: chosenCommunity,
        community_id: finalCommId,
        primary_community_id: finalPrimaryComm,
        context_community_id: '',
        context_location: approxLocName,
        mainImg: state.capturedMomentData ? state.capturedMomentData.mainImg : '',
        pipImg: state.capturedMomentData ? state.capturedMomentData.pipImg : '',
        audioData: state.capturedMomentData ? state.capturedMomentData.audioData : '',
        audioDuration: '3.0s',
        iso: 'ISO 400',
        aperture: 'f/2.8',
        shutter: '1/250s',
        is_daily_mission: (state.activeScreen === 'mission'),
        event_id: state.activeEventId || '',
        cluster_id: ''
      };
    }

    if (pubBtn) {
      pubBtn.disabled = true;
      pubBtn.innerHTML = '<span class="inline-block animate-pulse">🚀</span> PUBLISHING...';
      pubBtn.classList.add('opacity-70', 'cursor-not-allowed');
    }

    var hasFreshFix = (typeof _getFreshPublishGeoFix === 'function')
      ? Boolean(_getFreshPublishGeoFix())
      : Boolean(state.currentGeoCoords);
    if (!hasFreshFix) {
      // Wait for any active camera-open GPS request (or run one bounded attempt)
      // so a capture made straight after opening the camera still carries a fix.
      // A denial or timeout is safe: the moment publishes normally without
      // coordinates and is explicitly excluded from distance-based Nearby.
      try { await _awaitPublishGeoFix(); } catch (e) {}
    }
    Object.assign(payload, _publishGeoFields());
    geoUnavailable = !payload.locationCoords;
    if (geoUnavailable) {
      console.warn('[KandidGeo] Publishing moment without Nearby coordinates (status=' + String(state.currentGeoStatus || 'unavailable') + ')');
    }

    data = await apiRequest('/api/moments/capture', {
      method: 'POST',
      body: JSON.stringify(payload)
    });
  } finally {
    state._publishMomentInFlight = false;
    if (pubBtn) {
      pubBtn.disabled = false;
      pubBtn.innerHTML = origText;
      pubBtn.classList.remove('opacity-70', 'cursor-not-allowed');
    }
  }

  if (data && data.success) {
    if (
      (typeof _getFeedSessionEpoch === 'function' && _getFeedSessionEpoch() !== mutEpoch) ||
      (typeof _getActiveAuthTokenValue === 'function' && _getActiveAuthTokenValue() !== mutToken)
    ) {
      return;
    }
    if (captionInput) captionInput.value = '';
    if (typeof markDailyAlertCompleted === 'function') {
      markDailyAlertCompleted();
    }
    if (isPerspective) {
      var publishedClusterId = (reviewCtx && reviewCtx.clusterId) ? reviewCtx.clusterId : null;
      if (window.KandidObservability) {
        window.KandidObservability.captureEvent('perspective_submitted', { cluster_id: String(publishedClusterId || '') });
      }
      showToast('Perspective added to shared moment cluster! ✦');
      closeMomentReview();
      if (publishedClusterId) {
        openMomentClusterModal(publishedClusterId);
      }
    } else {
      if (window.KandidObservability) {
        window.KandidObservability.captureEvent('post_publish_success', { is_perspective: false, circle: String(payload.circle || 'campus') });
      }
      var chosenName = payload.community || 'Feed';
      var geoNote = (geoUnavailable && !payload.primary_community_id && typeof _publishGeoFailureSuffix === 'function')
        ? _publishGeoFailureSuffix(state.currentGeoStatus)
        : '';
      showToast('Moment shared to ' + chosenName + '! 🔥 +50 XP' + geoNote);
      closeMomentReview();
    }

    // Refresh feeds and profile if session remains unchanged
    if (
      (typeof _getFeedSessionEpoch !== 'function' || _getFeedSessionEpoch() === mutEpoch) &&
      (typeof _getActiveAuthTokenValue !== 'function' || _getActiveAuthTokenValue() === mutToken)
    ) {
      await loadFeedMoments('foryou');
      if (
        (typeof _getFeedSessionEpoch !== 'function' || _getFeedSessionEpoch() === mutEpoch) &&
        (typeof _getActiveAuthTokenValue !== 'function' || _getActiveAuthTokenValue() === mutToken)
      ) {
        await loadCampusScreen();
      }
      if (
        (typeof _getFeedSessionEpoch !== 'function' || _getFeedSessionEpoch() === mutEpoch) &&
        (typeof _getActiveAuthTokenValue !== 'function' || _getActiveAuthTokenValue() === mutToken)
      ) {
        await loadYouScreen();
      }
    }
  } else {
    if (window.KandidObservability) {
      var errCat = (data && data.code) ? data.code : 'publish_failed';
      window.KandidObservability.captureEvent('post_publish_failed', { is_perspective: Boolean(isPerspective), error_category: errCat });
    }
    var errMsg = (data && (data.message || data.error)) ? (data.message || data.error) : 'Network error';
    if (data && data.code === 'COMMUNITY_MEMBERSHIP_REQUIRED') {
      errMsg = 'Active membership required to share moments to this community.';
    }
    showToast('Failed to publish moment: ' + errMsg);
  }
}
window.publishCapturedMoment = publishCapturedMoment;


// =====================================================================
// SECTION 2: SEARCH — MAP-BASED PROXIMITY RADAR & 4 CATEGORIES (APPROVED)
// =====================================================================
state.searchQuery = '';
state.searchCategory = 'people'; // Strict 4 categories: 'people' | 'moments' | 'places' | 'communities'
state.searchFocused = false;
state.lastSearchResults = null;
state.lastSearchResultsQuery = '';
state.selectedRadarNode = null;

var searchDebounceTimer = null;
var searchAbortCtrl = null;
var _recentSearchesCache = null;
// Monotonic identity of the newest search. A request captures this token and
// may only touch the UI while it still owns the current value.
var _searchRequestToken = 0;

// ── View helpers ──────────────────────────────────────────────────────
function _searchShowView(viewName) {
  var views = {
    'idle': document.getElementById('view-idle'),
    'focused': document.getElementById('view-focused'),
    'people': document.getElementById('view-res-people'),
    'moments': document.getElementById('view-res-moments'),
    'places': document.getElementById('view-res-places'),
    'communities': document.getElementById('view-res-communities'),
    'loading': document.getElementById('view-loading'),
    'error': document.getElementById('view-error'),
    'empty': document.getElementById('view-empty')
  };

  Object.keys(views).forEach(function(k) {
    if (views[k]) {
      views[k].classList.add('hidden');
      views[k].classList.remove('flex');
    }
  });

  var target = views[viewName];
  if (target) {
    target.classList.remove('hidden');
    target.classList.add('flex');
  }
}
window._searchShowView = _searchShowView;

// Stale-response guard: a newer search, a cleared query, a discovery reset or
// leaving the Search screen supersedes whatever is still in flight. Aborting is
// best-effort (apiRequest owns its timeout signal); the token is what ensures a
// late response can never render, show an error or switch the category view.
function _invalidatePendingSearch() {
  _searchRequestToken += 1;
  if (searchDebounceTimer) {
    clearTimeout(searchDebounceTimer);
    searchDebounceTimer = null;
  }
  if (searchAbortCtrl) {
    try { searchAbortCtrl.abort(); } catch (e) {}
    searchAbortCtrl = null;
  }
  return _searchRequestToken;
}
window._invalidatePendingSearch = _invalidatePendingSearch;

// ── Category Navigation Pills (People, Moments, Places, Communities) ──
function selectSearchCategory(cat) {
  var validCategories = ['people', 'moments', 'places', 'communities'];
  if (!validCategories.includes(cat)) cat = 'people';
  state.searchCategory = cat;

  validCategories.forEach(function(c) {
    var pill = document.getElementById('cat-pill-' + c);
    if (pill) {
      if (c === cat) {
        pill.className = 'search-cat-pill px-3 py-1 rounded-full bg-amber-500 text-black font-bold flex-shrink-0 cursor-pointer transition';
        pill.setAttribute('aria-selected', 'true');
      } else {
        pill.className = 'search-cat-pill px-3 py-1 rounded-full bg-neutral-900 border border-neutral-800 text-gray-400 hover:text-white transition flex-shrink-0 cursor-pointer';
        pill.setAttribute('aria-selected', 'false');
      }
    }
  });

  if (state.searchQuery && state.searchQuery.trim()) {
    _displayCategoryResults(cat);
  } else {
    loadSearchDiscovery();
  }
}
window.selectSearchCategory = selectSearchCategory;
window.selectSearchFilter = selectSearchCategory; // backward compat

function _displayCategoryResults(cat) {
  var data = state.lastSearchResults;
  if (!data) {
    performSearch(state.searchQuery, cat);
    return;
  }

  var listMap = {
    'people': data.people || [],
    'moments': data.moments || [],
    'places': data.places || [],
    'communities': data.communities || []
  };

  var items = listMap[cat] || [];
  if (items.length > 0) {
    _searchShowView(cat);
  } else {
    _searchShowView('empty');
  }
}

// ── Search Input & Focus ──────────────────────────────────────────────
function handleSearchInput(event) {
  var val = (event.target.value || '').trim();
  if (val.length > 80) {
    val = val.substring(0, 80);
    event.target.value = val;
  }
  state.searchQuery = val;
  var clearBtn = document.getElementById('search-clear-btn');
  if (clearBtn) {
    if (val) clearBtn.classList.remove('hidden');
    else clearBtn.classList.add('hidden');
  }

  if (!val) {
    _invalidatePendingSearch();
    if (state.searchFocused) {
      _searchShowView('focused');
      loadRecentSearches();
    } else {
      _searchShowView('idle');
    }
    return;
  }

  if (searchDebounceTimer) clearTimeout(searchDebounceTimer);
  searchDebounceTimer = setTimeout(function() {
    performSearch(val, state.searchCategory);
  }, 300);
}
window.handleSearchInput = handleSearchInput;

async function onSearchFocus() {
  state.searchFocused = true;
  if (!state.searchQuery) {
    if (_recentSearchesCache === null) {
      try {
        var data = await apiRequest('/api/search/recent');
        _recentSearchesCache = (data && data.success && Array.isArray(data.searches)) ? data.searches : [];
      } catch (e) {
        _recentSearchesCache = [];
      }
    }
    if (_recentSearchesCache && _recentSearchesCache.length > 0) {
      _searchShowView('focused');
      loadRecentSearches();
    } else {
      _searchShowView('idle');
    }
  }
}
window.onSearchFocus = onSearchFocus;

function onSearchBlur() {
  state.searchFocused = false;
  setTimeout(function() {
    if (!state.searchQuery) {
      _searchShowView('idle');
    }
  }, 200);
}
window.onSearchBlur = onSearchBlur;

function clearSearchInput() {
  _invalidatePendingSearch();
  var input = document.getElementById('main-search-input');
  if (input) input.value = '';
  state.searchQuery = '';
  var clearBtn = document.getElementById('search-clear-btn');
  if (clearBtn) clearBtn.classList.add('hidden');
  closeSearchActivitySheet();
  _searchShowView('idle');
  loadSearchDiscovery();
}
window.clearSearchInput = clearSearchInput;

function filterBySector(sectorName) {
  var input = document.getElementById('main-search-input');
  if (input) input.value = sectorName;
  state.searchQuery = sectorName;
  var clearBtn = document.getElementById('search-clear-btn');
  if (clearBtn) clearBtn.classList.remove('hidden');
  performSearch(sectorName, 'places');
}
window.filterBySector = filterBySector;

function filterByFrequency(freqTag) {
  var input = document.getElementById('main-search-input');
  if (input) input.value = freqTag;
  state.searchQuery = freqTag;
  var clearBtn = document.getElementById('search-clear-btn');
  if (clearBtn) clearBtn.classList.remove('hidden');
  performSearch(freqTag, 'moments');
}
window.filterByFrequency = filterByFrequency;

// ── Recent Searches ───────────────────────────────────────────────────
async function loadRecentSearches() {
  var list = document.getElementById('searchRecentList');
  if (!list) return;

  var data = await apiRequest('/api/search/recent');
  _recentSearchesCache = (data && data.success && Array.isArray(data.searches)) ? data.searches : [];

  if (!_recentSearchesCache.length) {
    list.innerHTML = '<div class="py-6 text-center text-xs text-gray-500 font-mono-meta">NO RECENT SEARCHES</div>';
    return;
  }

  list.innerHTML = '';
  _recentSearchesCache.forEach(function(rs) {
    var item = document.createElement('div');
    item.className = 'flex items-center justify-between p-3 bg-[#121215]/60 border border-neutral-800/60 rounded-xl cursor-pointer hover:border-neutral-700 transition select-none';
    item.innerHTML =
      '<div class="flex items-center space-x-3 text-xs text-gray-200 min-w-0">' +
        '<i class="fa-solid fa-clock-rotate-left text-gray-500 flex-shrink-0"></i>' +
        '<span class="truncate">' + escapeHtml(rs.query) + '</span>' +
      '</div>' +
      '<button class="text-gray-500 hover:text-white text-xs p-1 flex-shrink-0 cursor-pointer" aria-label="Delete recent search">' +
        '<i class="fa-solid fa-xmark"></i>' +
      '</button>';

    item.querySelector('button').addEventListener('click', function(e) {
      deleteRecentSearch(e, rs.id);
    });

    item.addEventListener('click', function(e) {
      if (e.target.closest('button')) return;
      var input = document.getElementById('main-search-input');
      if (input) input.value = rs.query;
      state.searchQuery = rs.query;
      var clearBtn = document.getElementById('search-clear-btn');
      if (clearBtn) clearBtn.classList.remove('hidden');
      performSearch(rs.query, state.searchCategory);
    });

    list.appendChild(item);
  });
}
window.loadRecentSearches = loadRecentSearches;

async function saveRecentSearch(query, category) {
  if (!query || !query.trim()) return;
  try {
    await apiRequest('/api/search/recent', 'POST', { query: query.trim(), search_type: category || 'all' });
    _recentSearchesCache = null;
  } catch(e) {}
}

async function deleteRecentSearch(e, rsId) {
  if (e && e.stopPropagation) e.stopPropagation();
  if (!rsId) return;
  await apiRequest('/api/search/recent?id=' + encodeURIComponent(rsId), 'DELETE');
  _recentSearchesCache = null;
  loadRecentSearches();
}
window.deleteRecentSearch = deleteRecentSearch;

async function clearAllRecentSearches() {
  await apiRequest('/api/search/recent', 'DELETE');
  _recentSearchesCache = null;
  loadRecentSearches();
}
window.clearAllRecentSearches = clearAllRecentSearches;

// ── Proximity Radar ───────────────────────────────────────────────────
async function loadRadar() {
  var nodesLayer = document.getElementById('activity-nodes-layer');
  var footerStatus = document.getElementById('radar-footer-status');
  var locOffOverlay = document.getElementById('map-loc-off-overlay');

  if (locOffOverlay) locOffOverlay.classList.add('hidden');

  var data = await apiRequest('/api/search/radar');
  if (!data || !data.success) {
    if (footerStatus) footerStatus.textContent = 'QUIET AROUND HERE';
    if (nodesLayer) nodesLayer.innerHTML = '';
    return;
  }

  var nodes = data.nodes || [];

  if (nodes.length === 0) {
    if (footerStatus) footerStatus.textContent = 'QUIET AROUND HERE';
    if (nodesLayer) nodesLayer.innerHTML = '';
    return;
  }

  if (footerStatus) {
    footerStatus.textContent = 'AROUND YOU · ACTIVITY AROUND HERE';
  }

  if (nodesLayer) {
    nodesLayer.innerHTML = '';
    var nodeCoords = [
      { top: '30%', left: '22%' },
      { top: '58%', left: '64%' },
      { top: '24%', left: '68%' },
      { top: '68%', left: '20%' },
      { top: '18%', left: '44%' },
      { top: '76%', left: '46%' }
    ];

    nodes.slice(0, 6).forEach(function(n, idx) {
      var pos = nodeCoords[idx % nodeCoords.length];
      var isCampus = n.type === 'campus';
      var dotClass = isCampus ? 'bg-amber-400 animate-pulse' : 'bg-neutral-400';

      var nodeEl = document.createElement('div');
      nodeEl.className = 'absolute flex items-center space-x-1.5 bg-[#121215]/95 border border-[#27272A] px-2 py-1 rounded-md shadow-md cursor-pointer hover:border-amber-500 transition select-none';
      nodeEl.style.top = pos.top;
      nodeEl.style.left = pos.left;
      nodeEl.innerHTML =
        '<span class="w-1.5 h-1.5 rounded-full ' + dotClass + '"></span>' +
        '<span class="text-[9px] font-semibold text-gray-200">' + escapeHtml(n.label || (isCampus ? 'Campus' : 'Place')) + '</span>';

      nodeEl.addEventListener('click', function() {
        openSearchActivitySheet(n);
      });
      nodesLayer.appendChild(nodeEl);
    });
  }
}
window.loadRadar = loadRadar;

function openSearchActivitySheet(node) {
  state.selectedRadarNode = node;
  var sheet = document.getElementById('search-activity-sheet');
  var title = document.getElementById('activity-sheet-title');
  var subtitle = document.getElementById('activity-sheet-subtitle');
  var actionBtn = document.getElementById('activity-sheet-action-btn');
  var footerStatus = document.getElementById('radar-footer-status');

  if (title) title.textContent = (node.label || 'AROUND YOU').toUpperCase();
  if (subtitle) {
    var typeName = node.type === 'campus' ? 'Campus' : (node.type === 'place' ? 'Place' : 'Community');
    var count = node.post_count || 1;
    subtitle.textContent = typeName + ' · ' + count + ' recent Moment' + (count !== 1 ? 's' : '');
  }
  if (footerStatus) footerStatus.textContent = 'SELECTED AREA';

  if (actionBtn) {
    actionBtn.onclick = function() {
      closeSearchActivitySheet();
      if (typeof openCampusPage === 'function') {
        openCampusPage(node.label);
      }
    };
  }

  if (sheet) {
    sheet.classList.remove('hidden');
    sheet.classList.add('block');
  }
}
window.openSearchActivitySheet = openSearchActivitySheet;

function closeSearchActivitySheet() {
  state.selectedRadarNode = null;
  var sheet = document.getElementById('search-activity-sheet');
  if (sheet) {
    sheet.classList.add('hidden');
    sheet.classList.remove('block');
  }
  var footerStatus = document.getElementById('radar-footer-status');
  if (footerStatus) {
    footerStatus.textContent = 'AROUND YOU · ACTIVITY AROUND HERE';
  }
}
window.closeSearchActivitySheet = closeSearchActivitySheet;

function enableSearchLocation() {
  if (!navigator.geolocation) {
    showToast('Geolocation is not supported by your browser');
    return;
  }
  navigator.geolocation.getCurrentPosition(
    function(pos) {
      showToast('Location enabled');
      var overlay = document.getElementById('map-loc-off-overlay');
      if (overlay) overlay.classList.add('hidden');
      loadRadar();
    },
    function(err) {
      showToast('Location permission required for nearby discovery');
      var footerStatus = document.getElementById('radar-footer-status');
      if (footerStatus) footerStatus.textContent = 'LOCATION REQUIRED';
    },
    { timeout: 8000 }
  );
}
window.enableSearchLocation = enableSearchLocation;

var _isLoadingSearchDiscovery = false;
async function loadSearchDiscovery() {
  if (_isLoadingSearchDiscovery) return;
  _isLoadingSearchDiscovery = true;

  try {
    loadRadar();

    var aroundContainer = document.getElementById('searchAroundYouContainer');
    if (!aroundContainer) return;

    var data = await apiRequest('/api/search?type=all');
    if (!data || !data.success) {
      if (!aroundContainer.children.length) {
        aroundContainer.innerHTML = '<div class="py-6 text-center text-[11px] text-zinc-400 font-mono-meta">Quiet around here right now.</div>';
      }
      return;
    }

    if (state.searchCategory === 'people') {
      if (Array.isArray(data.people)) {
        // Filter out people we are already connected to or requested
        var suggested = data.people.filter(function(user) {
          return user.connection_status === 'connect' || (!user.is_connected && !user.is_requested);
        });
        if (suggested.length === 0) {
          if (!aroundContainer.children.length) {
            aroundContainer.innerHTML = '<div class="py-6 text-center text-[11px] text-zinc-400 font-mono-meta">Quiet around here right now.</div>';
          }
          return;
        }
        aroundContainer.innerHTML = '';
        suggested.slice(0, 5).forEach(function(p) {
          var card = document.createElement('div');
          card.className = 'bg-[#121215]/60 border border-neutral-800/60 rounded-xl p-3 flex items-center justify-between cursor-pointer hover:border-neutral-700 transition mb-2.5';
          var avatarUrl = escapeHtml(p.avatar_url || '');
          var avatarHtml = avatarUrl
              ? '<img src="'+avatarUrl+'" class="w-full h-full object-cover">'
              : '<span class="font-bold text-amber-500 text-xs">' + escapeHtml(p.avatar_letter || (p.handle ? p.handle.charAt(0).toUpperCase() : 'U')) + '</span>';

          card.innerHTML =
            '<div class="flex items-center space-x-3">' +
              '<div class="w-10 h-10 rounded-full bg-neutral-900 border border-neutral-800 flex items-center justify-center overflow-hidden flex-shrink-0">' +
                avatarHtml +
              '</div>' +
              '<div class="min-w-0 flex flex-col">' +
                '<span class="text-xs font-bold text-white truncate">' + escapeHtml(p.name) + '</span>' +
                '<span class="text-[10px] text-gray-500 font-mono-meta truncate">@' + escapeHtml(p.handle) + '</span>' +
              '</div>' +
            '</div>' +
            '<button class="px-3.5 py-1.5 rounded-full bg-amber-500/10 border border-amber-500/30 text-amber-500 text-[9px] font-bold tracking-wider uppercase hover:bg-amber-500/20 transition active:scale-95 flex-shrink-0">Connect</button>';

          card.addEventListener('click', function(e) {
            if (e.target.tagName === 'BUTTON') {
              e.stopPropagation();
              if (typeof connectWithUser === 'function') connectWithUser(p.id, e.target);
            } else {
              if (typeof openPeerProfile === 'function') openPeerProfile(p.id);
            }
          });
          aroundContainer.appendChild(card);
        });
        return; // Stop here if we rendered people
      }
    }

    var items = [];
    if (Array.isArray(data.sectors) && data.sectors.length > 0) {
      data.sectors.forEach(function(s) {
        items.push({ name: s.name, type: 'Place', subtext: s.area || 'Active area', icon: s.icon || '📍' });
      });
    } else if (Array.isArray(data.campuses) && data.campuses.length > 0) {
      data.campuses.forEach(function(c) {
        items.push({ name: c.name, type: 'Campus', subtext: (c.city || 'Community') + ' · Recent Moments', icon: '🎓' });
      });
    }

    if (Array.isArray(data.communities) && data.communities.length > 0) {
      data.communities.slice(0, 2).forEach(function(c) {
        items.push({ name: c.name, type: 'Community', subtext: c.city || 'Recent Moments', icon: '📸' });
      });
    }

    if (items.length === 0) {
      if (!aroundContainer.children.length) {
        aroundContainer.innerHTML = '<div class="py-6 text-center text-[11px] text-zinc-400 font-mono-meta">Quiet around here right now.</div>';
      }
      return;
    }

    aroundContainer.innerHTML = '';
    items.slice(0, 4).forEach(function(item) {
      var card = document.createElement('div');
      card.className = 'bg-[#121215]/60 border border-neutral-800/60 rounded-xl p-3.5 flex items-center justify-between cursor-pointer hover:border-neutral-700 transition select-none';
      card.innerHTML =
        '<div class="flex items-center space-x-3 min-w-0">' +
          '<div class="w-9 h-9 rounded-lg overflow-hidden bg-neutral-800 flex-shrink-0 flex items-center justify-center text-sm">' +
            item.icon +
          '</div>' +
          '<div class="min-w-0">' +
            '<h4 class="text-xs font-bold text-white truncate">' + escapeHtml(item.name) + '</h4>' +
            '<p class="text-[10px] text-gray-400 mt-0.5 truncate">' + escapeHtml(item.type + ' · ' + item.subtext) + '</p>' +
          '</div>' +
        '</div>' +
        '<i class="fa-solid fa-chevron-right text-[10px] text-gray-500 flex-shrink-0"></i>';

      card.addEventListener('click', function() {
        if (typeof openCampusPage === 'function') openCampusPage(item.name);
      });
      aroundContainer.appendChild(card);
    });
  } finally {
    _isLoadingSearchDiscovery = false;
  }
}
window.loadSearchDiscovery = loadSearchDiscovery;

// ── Search Execution ──────────────────────────────────────────────────
async function performSearch(query, category) {
  query = (typeof query === 'string') ? query : state.searchQuery;
  category = category || state.searchCategory || 'people';

  // Mirror the backend normalization: trim, collapse spaces, lowercase and
  // drop a leading @ so "@handle" finds the same user as "handle".
  function normalizeSearchQuery(value) {
    var s = (value === null || value === undefined) ? '' : String(value);
    s = s.replace(/\s+/g, ' ').trim();
    s = s.replace(/^@+\s*/, '');
    return s.toLowerCase();
  }

  query = normalizeSearchQuery(query);

  if (!query) {
    _invalidatePendingSearch();
    _searchShowView('idle');
    loadSearchDiscovery();
    return;
  }
  // Supersede older searches before this one becomes the visible request.
  var requestCategory = state.searchCategory || category;
  var requestToken = _invalidatePendingSearch();
  closeSearchActivitySheet();
  _searchShowView('loading');

  searchAbortCtrl = (typeof AbortController !== 'undefined') ? new AbortController() : null;

  var endpoint = '/api/search?q=' + encodeURIComponent(query) + '&type=all';
  var data = await apiRequest(endpoint);

  // Dropped silently: superseded by a newer search or navigation, or the query
  // in the search box changed while this request was in flight (debounce gap).
  if (requestToken !== _searchRequestToken) return;
  var currentQuery = normalizeSearchQuery(state.searchQuery || '');
  if (currentQuery && currentQuery !== query) return;

  if (!data || !data.success) {
    _searchShowView('error');
    return;
  }

  state.lastSearchResults = data;
  state.lastSearchResultsQuery = query;

  var people = data.people || [];
  var moments = data.moments || [];
  var places = data.places || [];
  var communities = data.communities || [];

  renderPeopleSearchResults(people);
  renderMomentsSearchResults(moments);
  renderPlacesSearchResults(places);
  renderCommunitiesSearchResults(communities);

  var totalResults = people.length + moments.length + places.length + communities.length;
  if (totalResults === 0) {
    _searchShowView('empty');
    return;
  }

  var counts = {
    'people': people.length,
    'moments': moments.length,
    'places': places.length,
    'communities': communities.length
  };

  // Honour a category chosen while this request was in flight; otherwise keep
  // the category this request was asked for.
  var viewCategory = (state.searchCategory && state.searchCategory !== requestCategory)
    ? state.searchCategory
    : category;

  if (counts[viewCategory] > 0) {
    selectSearchCategory(viewCategory);
    _searchShowView(viewCategory);
  } else {
    var firstCategoryWithResults = ['people', 'moments', 'places', 'communities'].find(function(c) {
      return counts[c] > 0;
    }) || 'people';
    selectSearchCategory(firstCategoryWithResults);
    _searchShowView(firstCategoryWithResults);
  }

  saveRecentSearch(query, category);
}
window.performSearch = performSearch;

// ── Result Renderers ──────────────────────────────────────────────────
function renderPeopleSearchResults(people) {
  var list = document.getElementById('searchPeopleResultsList');
  if (!list) return;
  list.innerHTML = '';

  if (!people || people.length === 0) {
    list.innerHTML = '<div class="py-8 text-center text-xs text-gray-500 font-mono-meta">NO PEOPLE FOUND</div>';
    return;
  }

  people.forEach(function(p) {
    var item = document.createElement('div');
    item.className = 'bg-[#121215]/60 border border-neutral-800/60 rounded-xl p-3.5 flex items-center justify-between select-none';

    var avatarSrc = (p.avatar_url && !p.avatar_url.includes('api.dicebear.com')) ? p.avatar_url : '';
    var name = escapeHtml(p.name || 'Kindid Member');
    var handle = escapeHtml(p.handle || 'user');
    var campus = escapeHtml(p.campus || 'North City University');

    var isConnected = Boolean(p.is_connected || p.connection_status === 'connected' || (state.currentUser && state.currentUser.friends && state.currentUser.friends.includes(p.id)));
    var isRequested = Boolean(p.is_requested || p.connection_status === 'requested');

    var buttonHtml = '';
    if (isConnected) {
      buttonHtml = '<span class="px-3 py-1.5 bg-neutral-900 border border-neutral-700 text-gray-300 rounded-full text-[10px] font-bold flex-shrink-0">CONNECTED</span>';
    } else if (isRequested) {
      buttonHtml = '<span class="px-3 py-1.5 bg-neutral-900 border border-neutral-800 text-amber-400 rounded-full text-[10px] font-bold flex-shrink-0">REQUESTED</span>';
    } else {
      buttonHtml = '<button onclick="event.stopPropagation(); connectWithUser(\'' + jsAttr(p.id) + '\', this)" class="px-3.5 py-1.5 bg-amber-500 hover:bg-amber-400 text-black rounded-full text-[10px] font-bold transition flex-shrink-0 cursor-pointer">CONNECT</button>';
    }

    var initialLetter = escapeHtml((name || handle || 'U').charAt(0).toUpperCase());
    var avatarHtml = avatarSrc
      ? '<div class="relative w-11 h-11 rounded-full overflow-hidden flex-shrink-0 border border-neutral-800 bg-neutral-900 flex items-center justify-center font-bold text-amber-500 text-sm font-mono-tag">' +
          '<span class="text-amber-500 font-mono-tag font-bold">' + initialLetter + '</span>' +
          '<img src="' + escapeHtml(avatarSrc) + '" alt="" class="absolute inset-0 w-full h-full object-cover" onerror="this.style.display=\'none\';">' +
        '</div>'
      : '<div class="w-11 h-11 rounded-full overflow-hidden flex-shrink-0 border border-neutral-800 bg-neutral-900 flex items-center justify-center font-bold text-amber-500 text-sm font-mono-tag">' +
          initialLetter +
        '</div>';

    item.innerHTML =
      '<div class="flex items-center space-x-3.5 min-w-0 cursor-pointer user-profile-target">' +
        avatarHtml +
        '<div class="min-w-0">' +
          '<h4 class="text-xs font-bold text-white truncate">' + name + '</h4>' +
          '<p class="text-[10px] text-gray-400 font-mono-meta truncate">@' + handle + ' · ' + campus + '</p>' +
        '</div>' +
      '</div>' +
      buttonHtml;

    item.querySelector('.user-profile-target').addEventListener('click', function() {
      openUserProfile(p.id, p);
    });

    var btn = item.querySelector('button');
    if (btn) {
      btn.addEventListener('click', function(e) {
        e.stopPropagation();
        connectWithUser(p.id, btn);
      });
    }

    list.appendChild(item);
  });
}
window.renderPeopleSearchResults = renderPeopleSearchResults;

function renderMomentsSearchResults(moments) {
  var grid = document.getElementById('searchMomentsResultsGrid');
  if (!grid) return;
  grid.innerHTML = '';

  if (!moments || moments.length === 0) {
    grid.innerHTML = '<div class="col-span-2 py-8 text-center text-xs text-gray-500 font-mono-meta">NO MOMENTS FOUND</div>';
    return;
  }

  moments.forEach(function(m) {
    var card = document.createElement('article');
    card.className = 'relative h-[180px] rounded-[14px] overflow-hidden border border-neutral-800/80 group cursor-pointer bg-neutral-900 select-none';

    var mainImg = m.main_img || m.mainImg || m.mediaUrl || '';
    var campus = escapeHtml(m.campus || m.location_city || 'Campus');
    var timeAgo = escapeHtml(m.created_at ? formatTimeAgoClean(m.created_at) : (m.timeAgo || 'JUST NOW'));

    var imgHtml = mainImg
      ? '<img src="' + escapeHtml(mainImg) + '" class="w-full h-full object-cover group-hover:scale-105 transition-transform duration-300" alt="">'
      : '<div class="w-full h-full flex items-center justify-center text-2xl text-neutral-700">📷</div>';

    card.innerHTML =
      imgHtml +
      '<div class="absolute inset-0 bg-gradient-to-t from-black/85 via-transparent to-transparent pointer-events-none"></div>' +
      '<div class="absolute bottom-2.5 left-2.5 right-2.5 pointer-events-none">' +
        '<p class="text-[9px] font-mono-meta text-amber-400 font-bold">' + timeAgo + '</p>' +
        '<p class="text-xs font-bold text-white truncate mt-0.5">' + campus + '</p>' +
      '</div>';

    card.addEventListener('click', function() {
      if (typeof openMomentDetail === 'function') openMomentDetail(m);
    });

    grid.appendChild(card);
  });
}
window.renderMomentsSearchResults = renderMomentsSearchResults;

function renderPlacesSearchResults(places) {
  var list = document.getElementById('searchPlacesResultsList');
  if (!list) return;
  list.innerHTML = '';

  if (!places || places.length === 0) {
    list.innerHTML = '<div class="py-8 text-center text-xs text-gray-500 font-mono-meta">NO PLACES FOUND</div>';
    return;
  }

  places.forEach(function(pl) {
    var card = document.createElement('div');
    card.className = 'bg-[#121215]/60 border border-neutral-800/60 rounded-xl p-4 space-y-1 cursor-pointer hover:border-neutral-700 transition select-none';
    var subtitle = pl.area ? (pl.area + ' · Active area') : 'Campus · Recent public Moments';
    card.innerHTML =
      '<h4 class="text-xs font-bold text-white">' + escapeHtml(pl.name) + '</h4>' +
      '<p class="text-[11px] text-gray-400">' + escapeHtml(subtitle) + '</p>';

    card.addEventListener('click', function() {
      if (typeof openCampusPage === 'function') openCampusPage(pl.name);
    });

    list.appendChild(card);
  });
}
window.renderPlacesSearchResults = renderPlacesSearchResults;

function renderCommunitiesSearchResults(communities) {
  var list = document.getElementById('searchCommunitiesResultsList');
  if (!list) return;
  list.innerHTML = '';

  if (!communities || communities.length === 0) {
    list.innerHTML = '<div class="py-8 text-center text-xs text-gray-500 font-mono-meta">NO COMMUNITIES FOUND</div>';
    return;
  }

  communities.forEach(function(c) {
    var card = document.createElement('div');
    card.className = 'bg-[#121215]/60 border border-neutral-800/60 rounded-xl p-4 flex items-center justify-between select-none cursor-pointer hover:border-neutral-700 transition';
    card.innerHTML =
      '<div class="min-w-0 mr-3">' +
        '<h4 class="text-xs font-bold text-white truncate">' + escapeHtml(c.name) + '</h4>' +
        '<p class="text-[11px] text-gray-400 mt-0.5 truncate">' + escapeHtml(c.description || (c.city || 'Where visual storytellers meet.')) + '</p>' +
      '</div>' +
      '<button class="px-3.5 py-1.5 bg-neutral-900 border border-neutral-700 hover:border-neutral-500 text-white rounded-full text-[10px] font-bold transition flex-shrink-0 cursor-pointer">VIEW</button>';

    card.addEventListener('click', function() {
      if (typeof openCampusPage === 'function') openCampusPage(c.name);
    });

    list.appendChild(card);
  });
}
window.renderCommunitiesSearchResults = renderCommunitiesSearchResults;

// =====================================================================
// PUBLIC & PRIVATE PEER PROFILE ENGINE
// =====================================================================
var lastScreenBeforeProfile = 'feed';

function closePeerProfile() {
  switchScreenView(lastScreenBeforeProfile || 'feed');
}
window.closePeerProfile = closePeerProfile;
window.handlePeerProfileBack = closePeerProfile;

function retryLoadPeerProfile() {
  if (state.activePeerUserId) {
    openUserProfile(state.activePeerUserId);
  }
}
window.retryLoadPeerProfile = retryLoadPeerProfile;

var _peerProfileRequestSeq = 0;

async function openUserProfile(userId, preloadedData) {
  if (!userId) return;
  // Every open starts a new generation. A late answer for an older profile,
  // an older screen or a different account must never paint this view.
  var reqSeq = ++_peerProfileRequestSeq;
  var requestAccountId = (typeof _acceptAccountId === 'function') ? _acceptAccountId() : '';
  function _peerRequestIsCurrent() {
    if (reqSeq !== _peerProfileRequestSeq) return false;
    if (state.activePeerUserId !== userId) return false;
    if (state.activeScreen !== 'peer-profile') return false;
    if (requestAccountId && typeof _acceptAccountId === 'function' && _acceptAccountId() !== requestAccountId) return false;
    return true;
  }
  // Always preserve originating screen for proper Back navigation (Feed, Search, Chat, etc.)
  if (state.activeScreen && state.activeScreen !== 'peer-profile') {
    lastScreenBeforeProfile = state.activeScreen;
  }
  state.activePeerUserId = userId;
  state.activePeerConnectionStatus = 'none';

  switchScreenView('peer-profile');

  var loadingEl = document.getElementById('peerProfileLoading');
  var errorEl = document.getElementById('peerProfileError');
  var peerPublicView = document.getElementById('peerPublicView');
  var peerPrivateView = document.getElementById('peerPrivateView');

  // Reset view to clean loading state
  if (peerPublicView) peerPublicView.style.display = 'none';
  if (peerPrivateView) peerPrivateView.style.display = 'none';
  if (errorEl) errorEl.style.display = 'none';
  if (loadingEl) loadingEl.style.display = 'flex';

  // Fetch authoritative profile data from server
  var res = null;
  try {
    res = await apiRequest('/api/user/profile?user_id=' + encodeURIComponent(userId));
  } catch (err) {
    console.warn('[Profile] API request failed:', err);
  }

  if (!_peerRequestIsCurrent()) return;
  if (loadingEl) loadingEl.style.display = 'none';

  // Handle server error, 404, or blocked user
  if (!res || !res.success || !res.user) {
    console.warn('[Profile] Server returned error or user not found');
    if (errorEl) errorEl.style.display = 'flex';
    return;
  }

  var u = res.user;
  var connStatus = res.connection_status || u.connection_status || 'none';
  state.activePeerConnectionStatus = connStatus;
  state.activePeerUser = u;

  var isPrivate = (res.is_private === true) || (u.profile_visibility === 'private' && connStatus !== 'connected' && connStatus !== 'self');

  // Real user attributes with clean fallbacks
  var finalName = u.name || 'User';
  var finalHandle = (u.handle || u.username || 'user').replace('@', '');
  var cleanHandle = '@' + finalHandle.toLowerCase();
  var finalBio = u.bio || '';
  var rawAvatar = (u.avatar_url || u.avatar || '').trim();
  var finalAvatar = (rawAvatar && !rawAvatar.includes('api.dicebear.com')) ? rawAvatar : '';
  var rawCover = (u.cover_url || u.cover || '').trim();
  var finalCover = (rawCover && !rawCover.includes('unsplash.com')) ? rawCover : '';

  if (isPrivate) {
    // ─── PRIVATE PROFILE STATE ───
    if (peerPrivateView) peerPrivateView.style.display = 'flex';
    if (peerPublicView) peerPublicView.style.display = 'none';

    var privName = document.getElementById('peerPrivateName');
    var privUsername = document.getElementById('peerPrivateUsername');
    var privBio = document.getElementById('peerPrivateBio');
    var privAvatar = document.getElementById('peerPrivateAvatar');
    var privCover = document.getElementById('peerPrivateCoverImg');

    if (privName) privName.textContent = finalName;
    if (privUsername) privUsername.textContent = cleanHandle;
    if (privBio) {
      var privBioText = cleanProfileText(finalBio);
      privBio.textContent = privBioText;
      privBio.style.display = privBioText ? 'block' : 'none';
    }
    if (privAvatar) {
      if (finalAvatar) {
        privAvatar.onerror = function() { this.style.display = 'none'; this.removeAttribute('src'); };
        privAvatar.onload = function() { this.style.display = 'block'; };
        privAvatar.src = finalAvatar;
      } else {
        privAvatar.style.display = 'none';
        privAvatar.removeAttribute('src');
      }
    }
    if (privCover) {
      if (finalCover) {
        privCover.onerror = function() { this.style.display = 'none'; this.removeAttribute('src'); };
        privCover.onload = function() { this.style.display = 'block'; };
        privCover.src = finalCover;
      } else {
        privCover.style.display = 'none';
        privCover.removeAttribute('src');
      }
    }

    updatePeerConnectionUI(connStatus);
  } else {
    // ─── PUBLIC PROFILE STATE ───
    if (peerPublicView) peerPublicView.style.display = 'flex';
    if (peerPrivateView) peerPrivateView.style.display = 'none';

    var pubName = document.getElementById('peerPublicName');
    var pubUsername = document.getElementById('peerPublicUsername');
    var pubCampus = document.getElementById('peerPublicCampus');
    var pubCity = document.getElementById('peerPublicCity');
    var pubCampusRow = document.getElementById('peerPublicCampusRow');
    var pubCityRow = document.getElementById('peerPublicCityRow');
    var pubBio = document.getElementById('peerPublicBio');
    var pubAvatar = document.getElementById('peerPublicAvatar');
    var pubCover = document.getElementById('peerPublicCoverImg');
    var pubMsgBtn = document.getElementById('peerPublicMessageBtn');

    if (pubName) pubName.textContent = finalName;
    if (pubUsername) pubUsername.textContent = cleanHandle;
    var pubInit = document.getElementById('peerPublicInitial');
    if (pubInit) {
      pubInit.textContent = (finalName || finalHandle || 'U').charAt(0).toUpperCase();
    }

    var pubCampusText = cleanProfileText(u.campus);
    var pubCityText = cleanProfileText(u.location_city || u.city || '');
    if (pubCampus && pubCampusRow) {
      if (pubCampusText) {
        pubCampus.textContent = pubCampusText;
        pubCampusRow.style.display = 'flex';
      } else {
        pubCampus.textContent = '';
        pubCampusRow.style.display = 'none';
      }
    }
    if (pubCity && pubCityRow) {
      if (pubCityText) {
        pubCity.textContent = pubCityText;
        pubCityRow.style.display = 'flex';
      } else {
        pubCity.textContent = '';
        pubCityRow.style.display = 'none';
      }
    }
    var pubLocationRow = document.getElementById('peerPublicLocationRow');
    if (pubLocationRow) {
      pubLocationRow.style.display = (pubCampusText || pubCityText) ? 'flex' : 'none';
    }

    if (pubBio) {
      var pubBioText = cleanProfileText(finalBio);
      pubBio.textContent = pubBioText;
      pubBio.style.display = pubBioText ? 'block' : 'none';
      var pubAbout = document.getElementById('peerPublicAbout');
      if (pubAbout) pubAbout.style.display = pubBioText ? 'block' : 'none';
    }
    if (pubAvatar) {
      if (finalAvatar) {
        pubAvatar.onerror = function() { this.style.display = 'none'; this.removeAttribute('src'); };
        pubAvatar.onload = function() { this.style.display = 'block'; };
        pubAvatar.src = finalAvatar;
      } else {
        pubAvatar.style.display = 'none';
        pubAvatar.removeAttribute('src');
      }
    }
    if (pubCover) {
      if (finalCover) {
        pubCover.onerror = function() { this.style.display = 'none'; this.removeAttribute('src'); };
        pubCover.onload = function() { this.style.display = 'block'; };
        pubCover.src = finalCover;
      } else {
        pubCover.style.display = 'none';
        pubCover.removeAttribute('src');
      }
    }

    if (pubMsgBtn) {
      pubMsgBtn.onclick = function() {
        openChatThread(u.id, finalName, cleanHandle, finalAvatar, Boolean(u.is_online), u.campus || '');
      };
    }

    updatePeerConnectionUI(connStatus);

    // Moments row (horizontal scroll)
    // Every card keeps its 4:5 frame and only this row scrolls sideways.
    // The profile view remains the only vertical scroll owner.
    var momentsGrid = document.getElementById('peerPublicMomentsGrid');
    var moments = res.moments || [];
    var viewAllLink = document.getElementById('peerPublicMomentsViewAll');
    if (viewAllLink) {
      viewAllLink.onclick = function(ev) {
        if (ev && typeof ev.preventDefault === 'function') ev.preventDefault();
        if (!moments.length) return;
        if (momentsGrid && momentsGrid.scrollWidth > (momentsGrid.clientWidth || 0) + 4 && typeof momentsGrid.scrollBy === 'function') {
          momentsGrid.scrollBy({ left: momentsGrid.clientWidth, behavior: 'smooth' });
        } else if (typeof openMomentDetailModal === 'function') {
          openMomentDetailModal(moments[0].id || moments[0].postId);
        } else if (typeof openMomentDetail === 'function') {
          openMomentDetail(moments[0]);
        }
      };
    }

    if (momentsGrid) {
      momentsGrid.innerHTML = '';
      if (moments.length > 0) {
        moments.forEach(function(m) {
          var article = document.createElement('article');
          article.className = 'peer-moment-card';
          article.setAttribute('role', 'button');
          article.setAttribute('tabindex', '0');

          var rawImg = String(m.main_img || m.mediaUrl || m.media_url || m.mainImg || '').trim();
          var imgUrl = /^\s*(?:javascript|vbscript|data\s*:\s*text\/html):/i.test(rawImg) ? '' : rawImg;

          function _cleanPlace(val) {
            var s = cleanProfileText(val);
            if (!s) return '';
            var stripped = s.replace(/^Near Quad\s*[·.\-]\s*/i, '').trim();
            return stripped || s;
          }
          var locStr = cleanProfileText(m.location_label) ||
            _cleanPlace(m.locationCity || m.location_city) ||
            _cleanPlace(m.campus);

          var rawCreated = m.created_at || m.createdAt;
          var timeStr = rawCreated
            ? String(formatTimeAgoClean(rawCreated) || '').trim().toUpperCase()
            : String(m.timeAgo || m.time_ago || '').trim().toUpperCase().replace(/^1\s+DAYS\s+AGO$/, '1 DAY AGO');

          var fallbackHtml =
            '<div class="peer-moment-fallback" data-moment-fallback="1"' + (imgUrl ? ' style="display:none;"' : '') + '>' +
              '<svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">' +
                '<path d="M14.5 4h-5L7 7H4a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-3l-2.5-3z"></path>' +
                '<circle cx="12" cy="13" r="3"></circle>' +
              '</svg>' +
            '</div>';

          var imgHtml = imgUrl
            ? '<img src="' + escapeHtml(imgUrl) + '" alt="' + escapeHtml(locStr || 'Moment') + '" loading="lazy" decoding="async" onerror="this.onerror=null;this.style.display=\'none\';var fb=this.nextElementSibling;if(fb&&fb.getAttribute(\'data-moment-fallback\')===\'1\'){fb.style.display=\'flex\';}">' + fallbackHtml
            : fallbackHtml;

          article.innerHTML =
            imgHtml +
            '<div class="peer-moment-shade" aria-hidden="true"></div>' +
            '<div class="peer-moment-meta">' +
              (timeStr ? '<span class="peer-moment-time font-mono-tag">' + escapeHtml(timeStr) + '</span>' : '') +
              (locStr ? '<span class="peer-moment-place">' + escapeHtml(locStr) + '</span>' : '') +
            '</div>';

          var openThisMoment = function() {
            if (typeof openMomentDetailModal === 'function') {
              openMomentDetailModal(m.id || m.postId);
            } else if (typeof openMomentDetail === 'function') {
              openMomentDetail(m);
            }
          };
          article.onclick = openThisMoment;
          article.onkeydown = function(ev) {
            if (ev.key === 'Enter' || ev.key === ' ') {
              ev.preventDefault();
              openThisMoment();
            }
          };

          momentsGrid.appendChild(article);
        });
      } else {
        var emptyDiv = document.createElement('div');
        emptyDiv.className = 'peer-moments-empty font-mono-tag';
        emptyDiv.id = 'peerPublicEmptyMoments';
        emptyDiv.textContent = 'NO PUBLIC MOMENTS YET';
        momentsGrid.appendChild(emptyDiv);
      }
    }

    // Shared World: both cards stay visible in every state and their text
    // always reflects the real answer. No fabricated names, ever.
    var pubSharedWorld = document.getElementById('peerPublicSharedWorld');
    var pubSharedCommCard = document.getElementById('peerPublicSharedCommCard');
    var pubSharedCommText = document.getElementById('peerPublicSharedCommText');
    var pubMutualConnCard = document.getElementById('peerPublicMutualConnCard');
    var pubMutualConnText = document.getElementById('peerPublicMutualConnText');

    if (pubSharedWorld) pubSharedWorld.style.display = 'block';
    // Clear the previous profile's names before the new answer arrives.
    if (pubSharedCommText) pubSharedCommText.textContent = 'Loading shared communities';
    if (pubMutualConnText) pubMutualConnText.textContent = 'Loading mutual connections';
    if (pubSharedCommCard) {
      pubSharedCommCard.onclick = null;
      pubSharedCommCard.removeAttribute('role');
      pubSharedCommCard.removeAttribute('tabindex');
    }

    try {
      var sharedRes = await apiRequest('/api/user/shared-context?target_id=' + encodeURIComponent(userId));
      if (!_peerRequestIsCurrent()) return;
      if (sharedRes && sharedRes.success) {
        var sharedComms = sharedRes.shared_communities || [];
        var mutualConns = sharedRes.mutual_connections || [];

        if (pubSharedCommText) {
          if (sharedComms.length > 0) {
            var commNames = sharedComms.map(function(c) { return cleanProfileText(c && c.name); }).filter(Boolean);
            var extraComm = sharedComms.length - 1;
            if (commNames.length) {
              pubSharedCommText.textContent = commNames[0] + (extraComm > 0 ? ' + ' + extraComm + ' more' : '');
              if (pubSharedCommCard && typeof openCampusPage === 'function') {
                pubSharedCommCard.setAttribute('role', 'button');
                pubSharedCommCard.onclick = function() { openCampusPage(commNames[0]); };
              }
            } else {
              pubSharedCommText.textContent = sharedComms.length + (sharedComms.length === 1 ? ' shared community' : ' shared communities');
            }
          } else {
            pubSharedCommText.textContent = 'No shared communities yet';
          }
        }

        if (pubMutualConnText) {
          if (mutualConns.length > 0) {
            var connNames = mutualConns.map(function(c) { return cleanProfileText(c && c.name); }).filter(Boolean);
            if (connNames.length) {
              var shownNames = connNames.slice(0, 2).join(', ');
              var extraConn = mutualConns.length - 2;
              pubMutualConnText.textContent = shownNames + (extraConn > 0 ? ' +' + extraConn : '');
            } else {
              pubMutualConnText.textContent = mutualConns.length + (mutualConns.length === 1 ? ' mutual connection' : ' mutual connections');
            }
          } else {
            pubMutualConnText.textContent = 'No mutual connections yet';
          }
        }
      } else {
        if (pubSharedCommText) pubSharedCommText.textContent = 'Shared communities unavailable';
        if (pubMutualConnText) pubMutualConnText.textContent = 'Mutual connections unavailable';
      }
    } catch (e) {
      if (!_peerRequestIsCurrent()) return;
      console.warn('[Profile] shared context error:', e);
      if (pubSharedCommText) pubSharedCommText.textContent = 'Shared communities unavailable';
      if (pubMutualConnText) pubMutualConnText.textContent = 'Mutual connections unavailable';
    }
  }
}
window.openUserProfile = openUserProfile;

// ─── CONNECTION STATE UI ENGINE ───
function updatePeerConnectionUI(status) {
  var connectText = document.getElementById('peerPublicConnectText');
  var connectBtn = document.getElementById('peerPublicConnectBtn');
  var connectIcon = document.getElementById('peerPublicConnectIcon');
  var declineBtn = document.getElementById('peerPublicDeclineBtn');
  var msgBtn = document.getElementById('peerPublicMessageBtn');

  var privBtn = document.getElementById('peerPrivateConnectBtn');
  var privText = document.getElementById('peerPrivateConnectText');
  var privIcon = document.getElementById('peerPrivateConnectIcon');

  if (connectBtn) connectBtn.style.display = 'flex';
  if (declineBtn) declineBtn.style.display = 'none';
  if (msgBtn) {
    msgBtn.style.display = 'flex';
    msgBtn.className = 'peer-action peer-action-message';
  }
  if (privBtn) privBtn.style.display = 'flex';

  if (status === 'connected') {
    if (connectText) connectText.textContent = 'CONNECTED';
    if (connectIcon) { connectIcon.className = 'fa-solid fa-check'; connectIcon.textContent = ''; }
    if (connectBtn) {
      connectBtn.className = 'peer-action peer-action-connect is-connected';
    }
    if (privText) privText.textContent = 'CONNECTED';
    if (privIcon) { privIcon.className = 'fa-solid fa-check text-[10px]'; privIcon.textContent = ''; }
    if (privBtn) {
      privBtn.className = 'w-full py-2.5 bg-neutral-900 border border-neutral-700 text-amber-400 rounded-full text-xs font-bold tracking-wider flex items-center justify-center space-x-2 transition cursor-pointer';
    }
  } else if (status === 'pending_sent') {
    if (connectText) connectText.textContent = 'REQUESTED';
    if (connectIcon) { connectIcon.className = 'fa-solid fa-clock'; connectIcon.textContent = ''; }
    if (connectBtn) {
      connectBtn.className = 'peer-action peer-action-connect is-pending';
    }
    if (privText) privText.textContent = 'REQUESTED';
    if (privIcon) { privIcon.className = 'fa-solid fa-clock text-[10px]'; privIcon.textContent = ''; }
    if (privBtn) {
      privBtn.className = 'w-full py-2.5 bg-neutral-900 border border-amber-500/50 text-amber-400 rounded-full text-xs font-bold tracking-wider flex items-center justify-center space-x-2 transition cursor-pointer';
    }
  } else if (status === 'pending_received') {
    if (connectText) connectText.textContent = 'ACCEPT';
    if (connectIcon) { connectIcon.className = 'fa-solid fa-user-check'; connectIcon.textContent = ''; }
    if (connectBtn) {
      connectBtn.className = 'peer-action peer-action-connect';
    }
    if (declineBtn) declineBtn.style.display = 'inline-block';

    if (privText) privText.textContent = 'ACCEPT';
    if (privIcon) { privIcon.className = 'fa-solid fa-user-check text-[10px]'; privIcon.textContent = ''; }
    if (privBtn) {
      privBtn.className = 'w-full py-2.5 bg-amber-500 hover:bg-amber-400 text-black rounded-full text-xs font-bold tracking-wider flex items-center justify-center space-x-2 transition shadow-lg shadow-amber-500/10 cursor-pointer active:scale-95';
    }
  } else if (status === 'self') {
    if (connectBtn) connectBtn.style.display = 'none';
    if (msgBtn) msgBtn.style.display = 'none';
    if (privBtn) privBtn.style.display = 'none';
  } else {
    // NOT_CONNECTED / 'none'
    if (connectText) connectText.textContent = 'CONNECT';
    if (connectIcon) { connectIcon.className = 'fa-solid fa-user-plus'; connectIcon.textContent = ''; }
    if (connectBtn) {
      connectBtn.className = 'peer-action peer-action-connect';
    }
    if (privText) privText.textContent = 'CONNECT';
    if (privIcon) { privIcon.className = 'fa-solid fa-user-plus text-[10px]'; privIcon.textContent = ''; }
    if (privBtn) {
      privBtn.className = 'w-full py-2.5 bg-amber-500 hover:bg-amber-400 text-black rounded-full text-xs font-bold tracking-wider flex items-center justify-center space-x-2 transition shadow-lg shadow-amber-500/10 cursor-pointer active:scale-95';
    }
  }
}

// ─── TOGGLE CONNECTION HANDLER ───
var isTogglingConnection = false;
async function togglePeerConnection() {
  if (!state.activePeerUserId || isTogglingConnection) return;
  var currStatus = state.activePeerConnectionStatus || 'none';
  isTogglingConnection = true;

  try {
    if (currStatus === 'none') {
      updatePeerConnectionUI('pending_sent');
      var res = await apiRequest('/api/friend/request', {
        method: 'POST',
        body: { target_user_id: state.activePeerUserId }
      });
      if (res && res.success) {
        state.activePeerConnectionStatus = res.status || 'pending_sent';
        updatePeerConnectionUI(state.activePeerConnectionStatus);
        showToast('Connection request sent! ⏳');
      } else {
        updatePeerConnectionUI('none');
        state.activePeerConnectionStatus = 'none';
        showToast(res && res.error ? res.error : 'Could not send request.');
      }
    } else if (currStatus === 'pending_sent') {
      updatePeerConnectionUI('none');
      var res = await apiRequest('/api/friend/cancel', {
        method: 'POST',
        body: { target_user_id: state.activePeerUserId }
      });
      if (res && res.success) {
        state.activePeerConnectionStatus = 'none';
        updatePeerConnectionUI('none');
        showToast('Connection request cancelled.');
      } else {
        state.activePeerConnectionStatus = 'pending_sent';
        updatePeerConnectionUI('pending_sent');
        showToast(res && res.error ? res.error : 'Could not cancel request.');
      }
    } else if (currStatus === 'pending_received') {
      updatePeerConnectionUI('connected');
      var res = await apiRequest('/api/friend/accept', {
        method: 'POST',
        body: { target_user_id: state.activePeerUserId }
      });
      if (res && res.success) {
        state.activePeerConnectionStatus = 'connected';
        updatePeerConnectionUI('connected');
        showToast('Connection accepted! ✦');
        await openUserProfile(state.activePeerUserId);
      } else {
        state.activePeerConnectionStatus = 'pending_received';
        updatePeerConnectionUI('pending_received');
        showToast(res && res.error ? res.error : 'Could not accept connection.');
      }
    } else if (currStatus === 'connected') {
      openProfileActionsMenu();
    }
  } finally {
    isTogglingConnection = false;
  }
}
window.togglePeerConnection = togglePeerConnection;

var _declinePeerConnectionInFlight = false;

async function declinePeerConnection() {
  if (!state.activePeerUserId) return;
  if (_declinePeerConnectionInFlight) return;
  var targetId = state.activePeerUserId;
  var accountId = (typeof _acceptAccountId === 'function') ? _acceptAccountId() : '';
  var prevStatus = state.activePeerConnectionStatus || 'pending_received';
  _declinePeerConnectionInFlight = true;
  try {
    var res = await apiRequest('/api/friend/reject', {
      method: 'POST',
      body: { target_user_id: targetId }
    });
    // A late answer must not touch a different profile or account.
    if (state.activePeerUserId !== targetId) return;
    if (accountId && typeof _acceptAccountId === 'function' && _acceptAccountId() !== accountId) return;
    if (res && res.success) {
      updatePeerConnectionUI('none');
      state.activePeerConnectionStatus = 'none';
      showToast('Connection request declined.');
      if (typeof loadConnectionRequests === 'function' && state.activeScreen === 'notifications') {
        loadConnectionRequests();
      }
    } else if (res && (res.code === 'NOT_PENDING' || res.code === 'NO_REQUEST')) {
      updatePeerConnectionUI('none');
      state.activePeerConnectionStatus = 'none';
      showToast(res.error || 'This request is no longer available.');
    } else {
      updatePeerConnectionUI(prevStatus);
      state.activePeerConnectionStatus = prevStatus;
      showToast((res && res.error) ? res.error : 'Could not decline request. Please try again.');
    }
  } catch (err) {
    updatePeerConnectionUI(prevStatus);
    state.activePeerConnectionStatus = prevStatus;
    showToast('Could not decline request. Please try again.');
  } finally {
    _declinePeerConnectionInFlight = false;
  }
}
window.declinePeerConnection = declinePeerConnection;
window.declinePeerConnection = declinePeerConnection;

// ─── PROFILE ACTIONS BOTTOM SHEET (⋮ MENU) ───
function openProfileActionsMenu() {
  var overlay = document.getElementById('profileActionsOverlay');
  var removeBtn = document.getElementById('profileActionRemoveConnection');
  if (removeBtn) {
    removeBtn.style.display = (state.activePeerConnectionStatus === 'connected') ? 'flex' : 'none';
  }
  var targetUid = state.activePeerUserId || state.activeChatUser;
  if (targetUid) {
    var mutedList = JSON.parse(localStorage.getItem('kandid_muted_convs') || '[]');
    var isMuted = mutedList.includes(targetUid);
    var profileMuteText = document.getElementById('profileMuteBtnText');
    if (profileMuteText) profileMuteText.textContent = isMuted ? 'Unmute Notifications' : 'Mute Notifications';
  }
  if (overlay) {
    overlay.classList.remove('hidden');
    overlay.style.display = 'flex';
  }
}
window.openProfileActionsMenu = openProfileActionsMenu;

function closeProfileActionsMenu() {
  var overlay = document.getElementById('profileActionsOverlay');
  if (overlay) {
    overlay.classList.add('hidden');
    overlay.style.display = 'none';
  }
}
window.closeProfileActionsMenu = closeProfileActionsMenu;

async function removePeerConnection() {
  closeProfileActionsMenu();
  if (!state.activePeerUserId) return;
  state.activePeerConnectionStatus = 'none';
  updatePeerConnectionUI('none');
  showToast('Connection removed.');
  await apiRequest('/api/friend/disconnect', {
    method: 'POST',
    body: { target_user_id: state.activePeerUserId }
  });
  // Refresh profile to reflect privacy boundary
  await openUserProfile(state.activePeerUserId);
}
window.removePeerConnection = removePeerConnection;

function blockPeerUser() {
  closeProfileActionsMenu();
  openChatPrivacyModal('block');
}
window.blockPeerUser = blockPeerUser;

function reportPeerUser() {
  closeProfileActionsMenu();
  openChatPrivacyModal('report');
}
window.reportPeerUser = reportPeerUser;

function messageFromActionsMenu() {
  closeProfileActionsMenu();
  if (state.activePeerUser) {
    var u = state.activePeerUser;
    var rawH = (u.handle || u.username || 'user').replace('@', '');
    openChatThread(u.id, u.name || 'User', '@' + rawH.toLowerCase(), u.avatar_url || '', u.is_online);
  }
}
window.messageFromActionsMenu = messageFromActionsMenu;

function handlePeerProfileBack() {
  switchScreenView(lastScreenBeforeProfile || 'feed');
}
window.handlePeerProfileBack = handlePeerProfileBack;

// ─── SETTINGS UTILITIES (CHANGE PASSWORD & DELETE ACCOUNT) ───
function openChangePasswordModal() {
  var modal = document.getElementById('changePasswordModal');
  if (modal) modal.style.display = 'flex';
}
window.openChangePasswordModal = openChangePasswordModal;

function closeChangePasswordModal() {
  var modal = document.getElementById('changePasswordModal');
  if (modal) modal.style.display = 'none';
}
window.closeChangePasswordModal = closeChangePasswordModal;

async function submitChangePassword(e) {
  if (e && e.preventDefault) e.preventDefault();
  var curr = (document.getElementById('inputCurrentPassword') || {}).value || '';
  var nw = (document.getElementById('inputNewPassword') || {}).value || '';
  var conf = (document.getElementById('inputConfirmNewPassword') || {}).value || '';

  if (!curr || !nw) {
    showToast('Please enter both current and new password.');
    return;
  }
  if (nw.length < 8) {
    showToast('New password must be at least 8 characters.');
    return;
  }
  if (nw !== conf) {
    showToast('New passwords do not match.');
    return;
  }

  var btn = document.getElementById('btnSubmitChangePassword');
  if (btn) btn.disabled = true;

  var res = await apiRequest('/api/user/change-password', {
    method: 'POST',
    body: { current_password: curr, new_password: nw }
  });

  if (btn) btn.disabled = false;

  if (res && res.success) {
    closeChangePasswordModal();
    if (document.getElementById('inputCurrentPassword')) document.getElementById('inputCurrentPassword').value = '';
    if (document.getElementById('inputNewPassword')) document.getElementById('inputNewPassword').value = '';
    if (document.getElementById('inputConfirmNewPassword')) document.getElementById('inputConfirmNewPassword').value = '';
    // The server revoked every bearer session. Clear local credentials and
    // force a fresh sign-in instead of leaving a dead token in the UI.
    logoutUser();
  } else {
    showToast(res && res.error ? res.error : 'Could not change password.');
  }
}
window.submitChangePassword = submitChangePassword;

async function confirmDeleteAccount() {
  var conf = confirm('⚠️ Are you sure you want to permanently delete your Kindid account?\n\nThis will permanently erase your profile, authentic moments, messages, and memberships. This action cannot be undone.');
  if (!conf) return;
  var secondConf = prompt('Type DELETE to confirm permanent account deletion:');
  if (secondConf !== 'DELETE') {
    showToast('Deletion cancelled.');
    return;
  }
  try {
    var res = await apiRequest('/api/user/delete-account', {
      method: 'POST',
      body: JSON.stringify({ confirmation: 'DELETE' })
    });
    if (res && res.success) {
      showToast('Account permanently deleted.');
      logoutUser();
    } else {
      showToast(res && res.error ? res.error : 'Account deletion failed.');
    }
  } catch (err) {
    showToast('Network error while deleting account.');
  }
}
window.confirmDeleteAccount = confirmDeleteAccount;

// YOU / PROFILE & PERSONAL ARCHIVE MODULE
// =====================================================================
state.activeDetailMoment = null;
state.detailMomentFlipped = false;

function compressImageFile(file, maxWidth, maxHeight, quality, callback) {
  if (!file) return;
  if (!file.type || !file.type.startsWith('image/')) {
    showToast('Please select a valid image file (JPG, PNG, WebP).');
    return;
  }
  var reader = new FileReader();
  reader.onload = function(e) {
    var rawData = e.target.result;
    var img = new Image();
    img.onload = function() {
      try {
        var w = img.width;
        var h = img.height;
        if (w > maxWidth || h > maxHeight) {
          var ratio = Math.min(maxWidth / w, maxHeight / h);
          w = Math.max(1, Math.round(w * ratio));
          h = Math.max(1, Math.round(h * ratio));
        }
        var canvas = document.createElement('canvas');
        canvas.width = w;
        canvas.height = h;
        var ctx = canvas.getContext('2d');
        ctx.drawImage(img, 0, 0, w, h);
        var compressed = canvas.toDataURL('image/jpeg', quality || 0.85);
        callback(compressed);
      } catch (err) {
        callback(rawData);
      }
    };
    img.onerror = function() {
      callback(rawData);
    };
    img.src = rawData;
  };
  reader.onerror = function() {
    showToast('Could not read image file.');
  };
  reader.readAsDataURL(file);
}
window.compressImageFile = compressImageFile;

function triggerDirectAvatarUpload() {
  var input = document.getElementById('youDirectAvatarInput');
  if (input) {
    input.value = '';
    input.click();
  }
}
window.triggerDirectAvatarUpload = triggerDirectAvatarUpload;

async function handleDirectAvatarUpload(event) {
  var file = event && event.target && event.target.files && event.target.files[0];
  if (!file) return;
  if (!file.type || !file.type.startsWith('image/')) {
    showToast('Please select a valid image file.');
    return;
  }
  showToast('Optimizing and updating profile photo...');
  compressImageFile(file, 800, 800, 0.88, async function(base64Data) {
    // Optimistic preview
    var avatarEl = document.getElementById('youProfileAvatar');
    var initsEl = document.getElementById('youProfileInitials');
    if (avatarEl) {
      avatarEl.src = base64Data;
      avatarEl.style.display = 'block';
    }
    if (initsEl) initsEl.style.display = 'none';

    try {
      var res = await apiRequest('/api/user/photo', {
        method: 'POST',
        body: { photo: base64Data }
      });
      if (res && (res.success || res.avatar_url || res.url)) {
        var newUrl = res.avatar_url || res.url;
        if (state.currentUser) {
          state.currentUser.avatar_url = newUrl;
          try {
            localStorage.setItem('kandid_user', JSON.stringify(state.currentUser));
          } catch(err) {}
        }
        showToast('Profile photo updated! ✨');
      } else {
        var updateRes = await apiRequest('/api/user/update', {
          method: 'POST',
          body: { avatar_url: base64Data }
        });
        if (updateRes && (updateRes.success || (updateRes.user && updateRes.user.avatar_url))) {
          var updatedUrl = (updateRes.user && updateRes.user.avatar_url) || base64Data;
          if (state.currentUser) {
            state.currentUser.avatar_url = updatedUrl;
            try {
              localStorage.setItem('kandid_user', JSON.stringify(state.currentUser));
            } catch(err) {}
          }
          showToast('Profile photo updated! ✨');
        } else {
          showToast('Could not update profile photo.');
          if (state.currentUser) applyUserToYouScreen(state.currentUser);
        }
      }
    } catch(err) {
      console.warn('[Avatar] upload error:', err);
      showToast('Error updating photo. Please try again.');
      if (state.currentUser) applyUserToYouScreen(state.currentUser);
    }
  });
}
window.handleDirectAvatarUpload = handleDirectAvatarUpload;

// YOU / PROFILE COVER PHOTO INTERACTION
state.stagedCoverBase64 = null;
state.previousCoverSrc = '';
state.previousCoverDisplay = 'none';

function triggerDirectCoverUpload() {
  var input = document.getElementById('youDirectCoverInput');
  if (input) {
    input.value = '';
    input.click();
  }
}
window.triggerDirectCoverUpload = triggerDirectCoverUpload;

function handleDirectCoverUpload(event) {
  var file = event && event.target && event.target.files && event.target.files[0];
  if (!file) return;
  if (!file.type || !file.type.startsWith('image/')) {
    showToast('Please select a valid image file (JPG, PNG, WebP).');
    return;
  }
  if (file.size > 15 * 1024 * 1024) {
    showToast('Cover photo exceeds maximum size limit (15MB).');
    return;
  }

  var coverImg = document.getElementById('youCoverImg');
  state.previousCoverSrc = coverImg ? (coverImg.getAttribute('src') || '') : '';
  state.previousCoverDisplay = coverImg ? coverImg.style.display : 'none';

  var reader = new FileReader();
  reader.onload = function(e) {
    var base64Data = e.target.result;
    state.stagedCoverBase64 = base64Data;

    // Show preview in cover area
    if (coverImg) {
      coverImg.src = base64Data;
      coverImg.style.display = 'block';
    }

    // Reveal Action Bar [Cancel / Save], hide edit trigger
    var editBtn = document.getElementById('youCoverEditBtn');
    var actionBar = document.getElementById('youCoverActionBar');
    if (editBtn) editBtn.style.display = 'none';
    if (actionBar) actionBar.style.display = 'flex';
  };
  reader.readAsDataURL(file);
}
window.handleDirectCoverUpload = handleDirectCoverUpload;

function cancelCoverUpload() {
  var coverImg = document.getElementById('youCoverImg');
  if (coverImg) {
    if (state.previousCoverSrc && !state.previousCoverSrc.includes('unsplash.com')) {
      coverImg.src = state.previousCoverSrc;
      coverImg.style.display = state.previousCoverDisplay || 'block';
    } else {
      coverImg.style.display = 'none';
      coverImg.removeAttribute('src');
    }
  }

  state.stagedCoverBase64 = null;
  var input = document.getElementById('youDirectCoverInput');
  if (input) input.value = '';

  var editBtn = document.getElementById('youCoverEditBtn');
  var actionBar = document.getElementById('youCoverActionBar');
  if (editBtn) editBtn.style.display = 'inline-flex';
  if (actionBar) actionBar.style.display = 'none';
}
window.cancelCoverUpload = cancelCoverUpload;

async function saveCoverUpload() {
  if (!state.stagedCoverBase64) return;
  var saveBtn = document.getElementById('youSaveCoverBtn');
  var origText = saveBtn ? saveBtn.textContent : 'Save';
  if (saveBtn) {
    saveBtn.disabled = true;
    saveBtn.textContent = 'Saving...';
  }
  showToast('Updating cover photo...');

  try {
    var res = await apiRequest('/api/user/cover', {
      method: 'POST',
      body: { cover: state.stagedCoverBase64 }
    });

    if (!res || !res.success) {
      res = await apiRequest('/api/user/update', {
        method: 'POST',
        body: { cover_url: state.stagedCoverBase64 }
      });
    }

    if (res && (res.success || res.cover_url || (res.user && res.user.cover_url))) {
      var newUrl = res.cover_url || (res.user && res.user.cover_url) || state.stagedCoverBase64;
      if (state.currentUser) {
        state.currentUser.cover_url = newUrl;
        try {
          localStorage.setItem('kandid_user', JSON.stringify(state.currentUser));
        } catch(err) {}
      }

      var coverImg = document.getElementById('youCoverImg');
      if (coverImg) {
        coverImg.src = newUrl;
        coverImg.style.display = 'block';
      }

      state.stagedCoverBase64 = null;
      var editBtn = document.getElementById('youCoverEditBtn');
      var actionBar = document.getElementById('youCoverActionBar');
      if (editBtn) editBtn.style.display = 'inline-flex';
      if (actionBar) actionBar.style.display = 'none';

      showToast('Cover photo updated! ✨');
    } else {
      showToast('Could not update cover photo. Please try again.');
      cancelCoverUpload();
    }
  } catch(err) {
    console.warn('[Cover] upload error:', err);
    showToast('Cover photo upload failed. Please try again.');
    cancelCoverUpload();
  } finally {
    if (saveBtn) {
      saveBtn.disabled = false;
      saveBtn.textContent = origText;
    }
  }
}
window.saveCoverUpload = saveCoverUpload;

// Optional profile metadata (campus/community, city, bio, vibe) is rendered only
// when it holds a genuine user-provided value. Empty, whitespace-only and known
// placeholder/sentinel strings are all treated as "not added".
function cleanProfileText(value) {
  if (value === null || value === undefined) return '';
  var text = String(value).trim();
  if (!text) return '';
  var lowered = text.toLowerCase();
  if (lowered === 'not added' || lowered === 'not added yet' || lowered === 'n/a' ||
      lowered === 'na' || lowered === 'unknown' || lowered === 'independent creator / city') {
    return '';
  }
  return text;
}
window.cleanProfileText = cleanProfileText;

function applyUserToYouScreen(u) {
  if (!u) return;
  var avatarEl = document.getElementById('youProfileAvatar');
  var initialsEl = document.getElementById('youProfileInitials');
  var nameEl = document.getElementById('youProfileName');
  var usernameEl = document.getElementById('youProfileUsername');
  var campusEl = document.getElementById('youProfileCampus');
  var bioEl = document.getElementById('youProfileBio');
  var streakVal = document.getElementById('youStreakVal');
  var momentsCountVal = document.getElementById('youMomentsCountVal');
  var memoriesCountVal = document.getElementById('youMemoriesCountVal');

  // Cover image: real cover or blank dark container
  var coverImg = document.getElementById('youCoverImg');
  if (coverImg) {
    var rawCover = (u.cover_url || u.cover || '').trim();
    if (rawCover && !rawCover.includes('unsplash.com')) {
      coverImg.onerror = function() {
        this.style.display = 'none';
        this.removeAttribute('src');
      };
      coverImg.onload = function() {
        this.style.display = 'block';
      };
      coverImg.src = rawCover;
    } else {
      coverImg.style.display = 'none';
      coverImg.removeAttribute('src');
    }
  }

  var finalName = u.name || (state.currentUser ? state.currentUser.name : 'You');
  var finalHandle = u.username || u.handle || (state.currentUser ? (state.currentUser.username || state.currentUser.handle) : 'user');
  finalHandle = String(finalHandle).replace('@', '');

  if (initialsEl) {
    initialsEl.style.display = 'none';
    initialsEl.textContent = '';
  }

  var rawAvatar = (u.avatar_url || u.avatar || '').trim();
  if (rawAvatar && !rawAvatar.includes('api.dicebear.com')) {
    if (avatarEl) {
      avatarEl.onerror = function() {
        this.style.display = 'none';
        this.removeAttribute('src');
        if (initialsEl) {
          initialsEl.style.display = 'flex';
          initialsEl.textContent = finalName.charAt(0).toUpperCase();
        }
      };
      avatarEl.onload = function() {
        this.style.display = 'block';
      };
      avatarEl.src = rawAvatar;
    }
  } else {
    if (avatarEl) {
      avatarEl.style.display = 'none';
      avatarEl.removeAttribute('src');
    }
    if (initialsEl) {
      initialsEl.style.display = 'flex';
      initialsEl.textContent = finalName.charAt(0).toUpperCase();
    }
  }

  if (nameEl) nameEl.textContent = finalName;
  if (usernameEl) usernameEl.textContent = '@' + finalHandle.toLowerCase();

  var commName = cleanProfileText(u.campus || u.community || (state.currentUser ? state.currentUser.campus : ''));
  var cityName = cleanProfileText(u.location_city || u.city || (state.currentUser ? (state.currentUser.location_city || state.currentUser.city) : ''));
  var campusNameEl = document.getElementById('youProfileCampusName');
  var campusCityEl = document.getElementById('youProfileCampusCity');
  var campusNameRow = document.getElementById('youProfileCampusRow');
  var campusCityRow = document.getElementById('youProfileCampusCityRow');
  var locationRow = document.getElementById('youProfileLocationRow');
  if (campusNameEl) campusNameEl.textContent = commName;
  if (campusCityEl) campusCityEl.textContent = cityName;
  if (campusNameRow) campusNameRow.style.display = commName ? 'flex' : 'none';
  if (campusCityRow) campusCityRow.style.display = cityName ? 'flex' : 'none';
  if (locationRow) locationRow.style.display = (commName || cityName) ? 'flex' : 'none';
  if (campusEl) campusEl.title = commName ? (commName + (cityName ? ' · ' + cityName : '')) : cityName;

  // Real "Your World" card counts
  var peopleDescEl = document.getElementById('youWorldPeopleDesc');
  var commDescEl = document.getElementById('youWorldCommunitiesDesc');
  var connRaw = (u.connections_count != null) ? Number(u.connections_count) : 0;
  var connCount = (isFinite(connRaw) && connRaw > 0) ? Math.floor(connRaw) : 0;
  var pendingRaw = (u.pending_requests_count != null)
    ? Number(u.pending_requests_count)
    : ((typeof state !== 'undefined' && state && state.pendingRequestsCount != null) ? Number(state.pendingRequestsCount) : 0);
  var pendingCount = (isFinite(pendingRaw) && pendingRaw > 0) ? Math.floor(pendingRaw) : 0;
  if (peopleDescEl) {
    if (pendingCount > 0) {
      peopleDescEl.textContent = connCount > 0
        ? (connCount + (connCount === 1 ? ' connection' : ' connections') + ' · ' + pendingCount + ' pending')
        : (pendingCount === 1 ? '1 pending connection request' : pendingCount + ' pending connection requests');
    } else {
      peopleDescEl.textContent = connCount > 0
        ? (connCount + (connCount === 1 ? ' connection' : ' connections'))
        : 'People who matter.';
    }
  }
  if (commDescEl) {
    var rawJc = (typeof u.joined_communities_count === 'number')
      ? u.joined_communities_count
      : (Array.isArray(u.joined_communities) ? u.joined_communities.length : 0);
    var jc = (typeof rawJc === 'number' && isFinite(rawJc) && rawJc > 0) ? Math.floor(rawJc) : 0;
    commDescEl.textContent = jc + (jc === 1 ? ' community' : ' communities');
  }

  var bioText = cleanProfileText(u.bio);
  if (bioEl) {
    bioEl.textContent = bioText;
    bioEl.style.display = bioText ? 'block' : 'none';
  }

  var sNum = (u.streak != null ? u.streak : (u.streak_count != null ? u.streak_count : 1));
  if (streakVal) streakVal.textContent = sNum + (sNum === 1 ? ' DAY' : ' DAYS');
  if (momentsCountVal) momentsCountVal.textContent = (u.momentCount != null ? u.momentCount : (state.myMoments ? state.myMoments.length : 1));
  if (memoriesCountVal) memoriesCountVal.textContent = (u.memoryCount != null ? u.memoryCount : (state.myMoments ? state.myMoments.length : 1));

  var editName = document.getElementById('modalEditName');
  var editBio = document.getElementById('modalEditBio');
  var editCampus = document.getElementById('modalEditCampus');
  var editCity = document.getElementById('modalEditCity');
  if (editName) editName.value = finalName;
  if (editBio) editBio.value = u.bio || '';
  if (editCampus) editCampus.value = commName;
  if (editCity) editCity.value = cityName;
}
window.applyUserToYouScreen = applyUserToYouScreen;

async function loadYouJournalThumbnails() {
  var strip = document.getElementById('youJournalThumbnailsStrip');
  if (!strip) return;

  var journalCtx = _beginScopedAsyncRequest({
    bucket: 'scoped',
    channel: 'youJournal'
  });

  var memData = await apiRequest('/api/me/memories');
  if (!_isScopedAsyncRequestCurrent(journalCtx)) return;
  var memories = (memData && memData.success && Array.isArray(memData.memories)) ? memData.memories : [];

  strip.innerHTML = '';
  if (!memories || memories.length === 0) {
    var myMoments = state.myMoments || [];
    if (myMoments.length === 0) {
      var countEmptyEl = document.getElementById('youJournalCountLabel');
      if (countEmptyEl) {
        countEmptyEl.textContent = '';
        countEmptyEl.style.display = 'none';
      }
      strip.innerHTML =
        '<div class="you-journal-empty py-2 flex items-center justify-between gap-2 text-[10px] text-zinc-500 font-mono-meta tracking-wider">' +
          '<span>NO MEMORIES RECORDED YET</span>' +
          '<button type="button" onclick="if(typeof openCameraStudio===\'function\') openCameraStudio();" class="px-2.5 py-1 rounded-lg bg-amber-500/10 border border-amber-500/30 text-amber-300 font-bold cursor-pointer">CAPTURE</button>' +
        '</div>';
      return;
    }
    memories = myMoments;
  }

  var countEl = document.getElementById('youJournalCountLabel');
  if (countEl) {
    countEl.textContent = memories.length + (memories.length === 1 ? ' moment' : ' moments');
    countEl.style.display = 'inline';
  }

  // Up to 5 tiles fit the 5-column strip cleanly without clipping (+N tile when > 5).
  var showOverflowTile = memories.length > 5;
  var displayList = showOverflowTile ? memories.slice(0, 4) : memories.slice(0, 5);
  var remaining = showOverflowTile ? (memories.length - 4) : 0;

  displayList.forEach(function(m) {
    var thumb = document.createElement('button');
    thumb.type = 'button';
    thumb.className = 'you-journal-tile';
    var imgUrl = _safeYouMediaUrl(m.mediaUrl || m.main_img || m.media_url || m.mainImg || '');
    var pipUrl = _safeYouMediaUrl(m.pipUrl || m.pip_img || m.pipImg || '');
    thumb.innerHTML = _buildYouMomentMediaHtml(imgUrl, pipUrl, 'Memory preview', { isThumb: true });
    thumb.onclick = function() {
      if (typeof openMomentDetail === 'function') {
        openMomentDetail(m);
      } else if (typeof openMemoryArchive === 'function') {
        openMemoryArchive();
      }
    };
    strip.appendChild(thumb);
  });

  if (remaining > 0) {
    var plusBtn = document.createElement('button');
    plusBtn.type = 'button';
    plusBtn.className = 'you-journal-tile you-journal-tile-more text-amber-400 font-bold text-xs';
    plusBtn.setAttribute('aria-label', 'Open ' + remaining + ' more journal moments');
    plusBtn.textContent = '+' + remaining;
    plusBtn.onclick = function() {
      openMemoryArchive();
    };
    strip.appendChild(plusBtn);
  }
}

function _safeYouMediaUrl(raw) {
  if (!raw) return '';
  var s = String(raw).trim();
  if (!s) return '';
  if (/^\s*(?:javascript|vbscript|data\s*:\s*text\/html):/i.test(s)) return '';
  return s;
}

function _buildYouMomentMediaHtml(mainUrl, pipUrl, altText, opts) {
  var isThumb = !!(opts && opts.isThumb);
  var mainClass = isThumb
    ? 'w-full h-full object-cover'
    : 'you-moment-main';
  var pipClass = isThumb ? 'you-journal-pip' : 'you-moment-pip';
  var fallbackIcon = '<svg width="' + (isThumb ? '16' : '22') + '" height="' + (isThumb ? '16' : '22') + '" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true"><path d="M14.5 4h-5L7 7H4a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-3l-2.5-3z"></path><circle cx="12" cy="13" r="3"></circle></svg>';
  var fallbackLabel = isThumb ? '' : '<span class="text-[10px] text-zinc-400 font-medium">Moment photo</span>';

  var fallbackMarkup =
    '<div class="you-moment-fallback" data-moment-fallback="1"' + (mainUrl ? ' style="display:none;"' : '') + '>' +
      fallbackIcon +
      fallbackLabel +
    '</div>';

  var imgMarkup = mainUrl
    ? '<img src="' + escapeHtml(mainUrl) + '" class="' + mainClass + '" alt="' + escapeHtml(altText || 'Moment') + '" loading="lazy" decoding="async" onerror="this.onerror=null;this.style.display=\'none\';var fb=this.nextElementSibling;if(fb&&fb.getAttribute(\'data-moment-fallback\')===\'1\'){fb.style.display=\'flex\';}">' +
      fallbackMarkup
    : fallbackMarkup;

  var pipMarkup = pipUrl
    ? '<img src="' + escapeHtml(pipUrl) + '" class="' + pipClass + '" alt="" loading="lazy" decoding="async" onerror="this.onerror=null;this.style.display=\'none\';">'
    : '';

  return imgMarkup + pipMarkup;
}

function _resolveYouMomentTime(m) {
  var rawCreated = m && (m.created_at || m.createdAt);
  if (rawCreated && typeof formatTimeAgoClean === 'function') {
    return String(formatTimeAgoClean(rawCreated) || 'RECENT').toUpperCase();
  }
  var fallback = String((m && (m.timeAgo || m.time_ago)) || 'RECENT').trim().toUpperCase();
  return fallback.replace(/^1\s+DAYS\s+AGO$/, '1 DAY AGO');
}

function _resolveYouMomentLocation(m) {
  var cleaner = (typeof cleanProfileText === 'function')
    ? cleanProfileText
    : function(v) { return String(v || '').trim(); };
  function stripQuadPrefix(val) {
    var s = cleaner(val);
    if (!s) return '';
    var stripped = s.replace(/^Near Quad\s*[·.\-]\s*/i, '').trim();
    return stripped || s;
  }
  var serverLabel = cleaner(m && m.location_label);
  if (serverLabel) return serverLabel;
  var cityLabel = stripQuadPrefix(m && (m.locationCity || m.location_city));
  if (cityLabel) return cityLabel;
  var campusLabel = stripQuadPrefix(m && m.campus);
  if (campusLabel) return campusLabel;
  var cu = (typeof state !== 'undefined' && state) ? state.currentUser : null;
  var userFallback = stripQuadPrefix(cu && (cu.location_city || cu.city || cu.campus));
  return userFallback || 'Moment';
}
window.loadYouJournalThumbnails = loadYouJournalThumbnails;

async function loadYouScreen() {
  var capturedAttempt = (typeof state !== 'undefined' && state) ? state._bootAuthAttempt : null;
  var youCtx = _beginScopedAsyncRequest({
    bucket: 'scoped',
    channel: 'youScreen',
    authTokenSnapshot: _getActiveAuthTokenValue()
  });

  if (state.currentUser) {
    applyUserToYouScreen(state.currentUser);
  }

  var data = null;
  try {
    data = await apiRequest('/api/me');
  } catch (e) {
    data = { success: false, error: e && e.message ? e.message : 'Network error', _network: true };
  }
  if (typeof state === 'undefined' || !state) return;
  if (_getFeedSessionEpoch() !== youCtx.sessionEpoch) return;
  if (_getScopedChannelGen('scoped', 'youScreen') !== youCtx.requestGen) return;
  if (_getActiveAuthTokenValue() !== (youCtx.authTokenSnapshot || '')) return;

  if (_isExplicitHttpAuthRejection(data)) {
    return;
  }

  if (!data || !data.success || !data.user) {
    var fallbackData = null;
    try {
      fallbackData = await apiRequest('/api/user/profile');
    } catch (e2) {
      fallbackData = { success: false, error: e2 && e2.message ? e2.message : 'Network error', _network: true };
    }
    if (typeof state === 'undefined' || !state) return;
    if (_getFeedSessionEpoch() !== youCtx.sessionEpoch) return;
    if (_getScopedChannelGen('scoped', 'youScreen') !== youCtx.requestGen) return;
    if (_getActiveAuthTokenValue() !== (youCtx.authTokenSnapshot || '')) return;
    if (_isExplicitHttpAuthRejection(fallbackData)) return;
    data = fallbackData;
  }

  var u = (data && data.user && typeof data.user === 'object') ? data.user : null;
  var respUid = (u && u.id !== undefined && u.id !== null) ? String(u.id).trim() : '';

  if (youCtx.ownerKey === 'auth_pending') {
    if (capturedAttempt !== null) {
      if (state._bootAuthAttempt !== capturedAttempt) return;
      if (!capturedAttempt.settled) {
        await capturedAttempt.promise;
      }
      if (typeof state === 'undefined' || !state) return;
      if (_getFeedSessionEpoch() !== youCtx.sessionEpoch) return;
      if (_getScopedChannelGen('scoped', 'youScreen') !== youCtx.requestGen) return;
      if (_getActiveAuthTokenValue() !== (youCtx.authTokenSnapshot || '')) return;
      if (state._bootAuthAttempt !== capturedAttempt) return;
      if (!capturedAttempt.settled || !capturedAttempt.outcome || capturedAttempt.outcome.status !== 'authenticated') {
        return;
      }
      var outcomeUid = capturedAttempt.outcome.uid ? String(capturedAttempt.outcome.uid).trim() : '';
      var activeOwnerUid = _feedCacheOwnerId();
      if (!outcomeUid || !activeOwnerUid || outcomeUid !== activeOwnerUid || state._activeFeedSessionOwnerKey !== ('user:' + outcomeUid)) {
        return;
      }
      if (!u || !respUid) {
        if (state.currentUser && state.currentUser.id && String(state.currentUser.id).trim() === outcomeUid) {
          applyUserToYouScreen(state.currentUser);
        }
        return;
      }
      if (respUid !== outcomeUid) {
        return;
      }
      youCtx.ownerKey = 'user:' + outcomeUid;
    } else if (state._bootAuthAttempt !== null) {
      return;
    } else {
      if (!u || !respUid) return;
      var promoReset = _syncFeedSessionOwner(respUid, _hasActiveAuthToken(), {
        allowAuthPendingPromotion: true,
        expectedAuthToken: youCtx.authTokenSnapshot || ''
      });
      if (promoReset || state._activeFeedSessionOwnerKey !== ('user:' + respUid)) {
        return;
      }
      youCtx.ownerKey = 'user:' + respUid;
    }
  } else {
    if (!_isScopedAsyncRequestCurrent(youCtx)) return;
    if (youCtx.ownerKey.indexOf('user:') !== 0) return;
    if (!u || !respUid) {
      if (state.currentUser && state.currentUser.id && ('user:' + String(state.currentUser.id).trim()) === youCtx.ownerKey) {
        applyUserToYouScreen(state.currentUser);
      }
      return;
    }
    if (('user:' + respUid) !== youCtx.ownerKey) {
      return;
    }
  }

  if (!_isScopedAsyncRequestCurrent(youCtx)) return;
  if (!data || (!data.user && !data.success)) return;

  if (u) {
    state.currentUser = Object.assign({}, state.currentUser || {}, u);
    try {
      localStorage.setItem('kandid_user', JSON.stringify(state.currentUser));
      if (state.currentUser.id) {
        localStorage.setItem('kandid_active_uid', state.currentUser.id);
      }
    } catch(e) {}
    applyUserToYouScreen(state.currentUser);

    // Update Pending Requests Badge & People Section
    var reqCount = u.pending_requests_count || 0;
    if (typeof updatePendingRequestsUI === 'function') {
      updatePendingRequestsUI(reqCount);
      if (reqCount > 0) {
        apiRequest('/api/friend/requests').then(function(res) {
          if (!_isScopedAsyncRequestCurrent(youCtx)) return;
          if (_getActiveAuthTokenValue() !== (youCtx.authTokenSnapshot || '')) return;
          if (res && res.success && Array.isArray(res.requests)) {
            updatePendingRequestsUI(res.requests.length, res.requests);
          }
        }).catch(function(){});
      }
    }

    // Render Dynamic TODAY card (Captured vs Capture Prompt)
    renderYouTodayCard(u);
    if (u.has_captured_today && typeof markDailyAlertCompleted === 'function') {
      markDailyAlertCompleted();
    }

    // Render Dynamic Communities
    renderYouCommunitiesList(u.joined_communities || []);

    // Load Real Moments & Real Journal Previews
    await loadMyMoments();
    if (!_isScopedAsyncRequestCurrent(youCtx)) return;
    await loadYouJournalThumbnails();
    if (!_isScopedAsyncRequestCurrent(youCtx)) return;
    await loadProgressScreen();
  }
}

function renderYouTodayCard(u) {
  var card = document.getElementById('youTodayCaptureCard');
  if (!card) return;

  if (u && (u.has_captured_today || u.today_moment)) {
    var tm = u.today_moment || {};
    var timeTxt = tm.timeAgo || tm.time_str || '12:42 PM';
    var locTxt = tm.campus || tm.location_context || 'Near Campus';
    card.innerHTML =
      '<div class="flex items-center justify-between">' +
        '<div class="space-y-0.5">' +
          '<span class="text-[9px] text-amber-500 font-mono-tag font-bold tracking-widest uppercase block">TODAY</span>' +
          '<h3 class="text-xs font-extrabold text-white font-mono-tag leading-snug">✓ MOMENT CAPTURED</h3>' +
          '<p class="text-[10px] text-zinc-400 font-mono-tag pt-0.5">Captured ' + escapeHtml(timeTxt) + ' · ' + escapeHtml(locTxt) + '</p>' +
        '</div>' +
        '<button class="px-3.5 py-2 bg-amber-500/10 border border-amber-500/30 hover:bg-amber-500 hover:text-black text-amber-400 font-mono-tag text-[10px] font-bold rounded-xl transition cursor-pointer active:scale-95 uppercase flex items-center gap-1" id="youViewTodayMomentBtn">' +
          '<span>VIEW TODAY\'S MOMENT</span>' +
          '<span>→</span>' +
        '</button>' +
      '</div>';

    var viewBtn = document.getElementById('youViewTodayMomentBtn');
    if (viewBtn) {
      viewBtn.onclick = function() {
        if (u.today_moment) openMomentDetail(u.today_moment);
        else openMemoryArchive();
      };
    }
  } else {
    card.innerHTML =
      '<div class="flex items-center justify-between">' +
        '<div class="space-y-1">' +
          '<span class="text-[9px] text-amber-500 font-mono-tag font-bold tracking-widest uppercase block">TODAY</span>' +
          '<h3 class="text-xs font-extrabold text-white font-mono-tag leading-snug">You haven\'t captured<br>your Moment yet.</h3>' +
          '<p class="text-[10px] text-zinc-500 font-mono-tag pt-0.5">Every day is a new story.</p>' +
        '</div>' +
        '<div class="flex flex-col items-center gap-1.5 flex-shrink-0 cursor-pointer active:scale-95 transition" onclick="openCameraStudio()">' +
          '<div class="w-14 h-14 rounded-full border-2 border-dashed border-amber-500/60 bg-amber-500/10 flex items-center justify-center text-amber-400 text-xl font-bold shadow-lg">' +
            '+' +
          '</div>' +
          '<span class="text-[9px] text-amber-400 font-mono-tag font-extrabold tracking-wider uppercase">CAPTURE NOW</span>' +
        '</div>' +
      '</div>';
  }
}

function renderYouCommunitiesList(communities) {
  var container = document.getElementById('youCommunitiesContainer');
  if (!container) return;
  container.innerHTML = '';

  if (!communities || communities.length === 0) {
    container.innerHTML =
      '<div class="bg-zinc-950 border border-zinc-800/60 rounded-2xl p-4 text-center space-y-2 font-mono-tag">' +
        '<p class="text-xs font-bold text-zinc-300">Find your people and places.</p>' +
        '<button class="px-3.5 py-1.5 bg-zinc-900 hover:bg-zinc-800 border border-zinc-700 text-amber-400 text-[10px] font-bold rounded-xl transition cursor-pointer" onclick="openCommunitySwitcher()">DISCOVER COMMUNITIES →</button>' +
      '</div>';
    return;
  }

  communities.slice(0, 3).forEach(function(c) {
    var row = document.createElement('div');
    row.className = 'bg-zinc-950 border border-zinc-800/80 rounded-2xl p-3 flex items-center justify-between hover:border-zinc-700 transition cursor-pointer shadow-md active:scale-95';
    var cType = (c.type || 'COMMUNITY').toUpperCase();
    var cIcon = c.icon || (cType === 'CAMPUS' ? '🎓' : cType === 'PLACE' ? '📍' : '📸');
    var myId = state.currentUser ? String(state.currentUser.id || '').trim() : '';
    var myHandle = state.currentUser ? String(state.currentUser.handle || '').trim().toLowerCase() : '';
    var cCreatorId = c.creator_id ? String(c.creator_id).trim() : '';
    var cCreatorHandle = c.creator_handle ? String(c.creator_handle).trim().toLowerCase() : '';
    var isHost = c.is_owner || c.role === 'owner' || (
      state.currentUser && (
        (cCreatorId && myId && cCreatorId === myId) ||
        (cCreatorHandle && myHandle && cCreatorHandle === myHandle)
      )
    );

    row.innerHTML =
      '<div class="flex items-center gap-3 min-w-0">' +
        '<div class="w-8 h-8 rounded-xl bg-zinc-900 border border-zinc-800 flex items-center justify-center text-sm flex-shrink-0">' +
          cIcon +
        '</div>' +
        '<div class="min-w-0">' +
          '<div class="flex items-center gap-1.5">' +
            '<h4 class="text-xs font-bold text-white font-mono-tag truncate">◉ ' + escapeHtml(c.name) + '</h4>' +
            (isHost ? '<span class="text-[8px] bg-amber-500/15 border border-amber-500/40 text-amber-400 font-bold px-1.5 py-0.2 rounded font-mono-tag tracking-wider flex-shrink-0">HOST</span>' : '') +
          '</div>' +
          '<p class="text-[9px] text-zinc-400 font-mono-tag tracking-wider uppercase">' + escapeHtml(cType) + ' · Active today</p>' +
        '</div>' +
      '</div>' +
      '<span class="text-[10px] text-zinc-500 font-mono-tag">→</span>';

    row.onclick = function() {
      if (typeof openCampusPage === 'function') openCampusPage(c.name);
    };
    container.appendChild(row);
  });
}


async function loadProgressScreen() {
  var progCtx = _beginScopedAsyncRequest({
    bucket: 'scoped',
    channel: 'youProgress'
  });

  var data = await apiRequest('/api/me/progress');
  if (!_isScopedAsyncRequestCurrent(progCtx)) return;
  if (data && data.success) {
    var xp = data.xp || 0;
    var level = 1 + Math.floor(xp / 250);
    var nextXp = level * 250;
    var progressPct = Math.min(100, Math.floor((xp % 250) / 250 * 100));
    var remainingXp = nextXp - xp;

    // Update You Screen Card
    var levelSnippet = document.getElementById('youLevelSnippet');
    var xpSnippet = document.getElementById('youXpSnippet');
    if (levelSnippet) levelSnippet.textContent = (level < 10 ? '0' : '') + level;
    if (xpSnippet) xpSnippet.textContent = xp.toLocaleString() + ' XP';

    // Update Progress Screen
    var pLevel = document.getElementById('progressLevelTxt');
    var pRank = document.getElementById('progressRankTxt');
    var pXp = document.getElementById('progressXpTxt');
    var pNextXp = document.getElementById('progressNextXpTxt');
    var pBar = document.getElementById('progressProgressBar');
    var pNextLevel = document.getElementById('progressNextLevelTxt');
    var pRemXp = document.getElementById('progressRemainingXpTxt');

    var rankName = 'OBSERVER';
    if (level > 2) rankName = 'SCOUT';
    if (level > 5) rankName = 'EXPLORER';
    if (level > 9) rankName = 'LENS MASTER';

    if (pLevel) pLevel.textContent = (level < 10 ? '0' : '') + level;
    if (pRank) pRank.textContent = rankName;
    if (pXp) pXp.textContent = xp.toLocaleString() + ' XP';
    if (pNextXp) pNextXp.textContent = nextXp.toLocaleString() + ' XP TO LEVEL ' + ((level + 1) < 10 ? '0' : '') + (level + 1);
    if (pBar) pBar.style.width = progressPct + '%';
    if (pNextLevel) pNextLevel.textContent = ((level + 1) < 10 ? '0' : '') + (level + 1);
    if (pRemXp) pRemXp.textContent = remainingXp.toLocaleString() + ' XP REMAINING';

    // Quests
    var q = data.quests || {};
    var mcap = document.getElementById('questStatusMoment');
    var dmiss = document.getElementById('questStatusMission');
    var cdisc = document.getElementById('questStatusCampus');

    if (mcap) {
      if (q.moment_captured) {
        mcap.className = 'text-[9px] text-amber-400 font-mono-tag bg-amber-500/10 border border-amber-500/30 px-2.5 py-1 rounded-lg font-bold';
        mcap.textContent = '✓ COMPLETED';
      } else {
        mcap.className = 'text-[9px] text-zinc-400 font-mono-tag bg-zinc-900 border border-zinc-800 px-2.5 py-1 rounded-lg font-bold';
        mcap.textContent = 'PENDING';
      }
    }

    if (dmiss) {
      if (q.daily_mission) {
        dmiss.className = 'text-[9px] text-amber-400 font-mono-tag bg-amber-500/10 border border-amber-500/30 px-2.5 py-1 rounded-lg font-bold';
        dmiss.textContent = '✓ COMPLETED';
      } else {
        dmiss.className = 'text-[9px] text-zinc-400 font-mono-tag bg-zinc-900 border border-zinc-800 px-2.5 py-1 rounded-lg font-bold';
        dmiss.textContent = 'PENDING';
      }
    }

    if (cdisc) {
      if (q.campus_discovered) {
        cdisc.className = 'text-[9px] text-amber-400 font-mono-tag bg-amber-500/10 border border-amber-500/30 px-2.5 py-1 rounded-lg font-bold';
        cdisc.textContent = '✓ COMPLETED';
      } else {
        cdisc.className = 'text-[9px] text-zinc-600 font-mono-tag bg-zinc-900/50 border border-zinc-900 px-2.5 py-1 rounded-lg font-bold';
        cdisc.textContent = 'PENDING';
      }
    }

    // History
    var histList = document.getElementById('progressHistoryList');
    if (histList && data.history) {
      histList.innerHTML = '';
      if (data.history.length === 0) {
        histList.innerHTML = '<div class="text-center text-zinc-500 text-[10px] py-2">No recent progress to show.</div>';
      } else {
        data.history.forEach(function(h, idx) {
          var borderClass = (idx < data.history.length - 1) ? 'border-b border-zinc-900 pb-2.5' : '';
          var el = document.createElement('div');
          el.className = 'flex justify-between items-center ' + borderClass;
          el.innerHTML = '<div class="space-y-0.5"><span class="text-amber-400 font-bold">+' + h.amount + ' XP</span><p class="text-zinc-300 text-[11px] font-sans">' + escapeHtml(h.reason) + '</p></div><span class="text-[9px] text-zinc-500">Today</span>';
          histList.appendChild(el);
        });
      }
    }
  }
}
window.loadProgressScreen = loadProgressScreen;
window.loadYouScreen = loadYouScreen;
window.loadUserProfile = loadYouScreen;

async function loadMyMoments() {
  var container = document.getElementById('youMomentsHorizontalContainer');
  var grid = document.getElementById('youMomentsGrid');
  if (!container && !grid) return;

  var momentsCtx = _beginScopedAsyncRequest({
    bucket: 'scoped',
    channel: 'youMoments'
  });

  var data = await apiRequest('/api/me/moments');
  if (!_isScopedAsyncRequestCurrent(momentsCtx)) return;
  if (data && data.success && Array.isArray(data.moments)) {
    if (container) renderMomentsHorizontal(data.moments, container);
    if (grid) renderMomentsGrid(data.moments, grid);
  }
}
window.loadMyMoments = loadMyMoments;

function renderMomentsHorizontal(moments, container) {
  if (!container) return;
  container.innerHTML = '';

  if (moments && moments.length > 0) {
    moments.slice(0, 6).forEach(function(m) {
      var card = document.createElement('div');
      card.className = 'w-28 h-36 flex-shrink-0 bg-zinc-950 border border-zinc-800/80 rounded-2xl overflow-hidden relative shadow-lg group cursor-pointer active:scale-95 transition-all select-none';

      var timeAgoText = escapeHtml(_resolveYouMomentTime(m));
      var locText = escapeHtml(_resolveYouMomentLocation(m).toUpperCase());
      var imgSrc = _safeYouMediaUrl(m.mediaUrl || m.mainImg || m.main_img || '');
      var pipSrc = _safeYouMediaUrl(m.pipUrl || m.pipImg || m.pip_img || '');
      var imgHtml = _buildYouMomentMediaHtml(imgSrc, pipSrc, locText, { isThumb: true });

      card.innerHTML =
        imgHtml +
        '<div class="absolute inset-0 bg-gradient-to-t from-black/90 via-black/30 to-transparent pointer-events-none"></div>' +
        '<div class="absolute top-1.5 right-2 text-white/80 text-xs font-bold drop-shadow">⋮</div>' +
        '<div class="absolute bottom-2 left-2.5 right-2 space-y-0.5 pointer-events-none">' +
          '<div class="text-[8px] font-bold text-amber-400 font-mono-tag uppercase tracking-wider">' + timeAgoText + '</div>' +
          '<div class="text-[8px] font-bold text-zinc-300 font-mono-tag uppercase truncate">' + locText + '</div>' +
        '</div>';

      card.addEventListener('click', function() {
        openMomentDetail(m);
      });
      container.appendChild(card);
    });
  } else {
    var emptyEl = document.createElement('div');
    emptyEl.className = 'py-4 text-center text-[10px] text-zinc-500 font-mono-meta tracking-wider w-full';
    emptyEl.textContent = 'NO MOMENTS CAPTURED YET';
    container.appendChild(emptyEl);
  }
}

function renderMomentsGrid(moments, grid) {
  if (!grid) return;
  grid.innerHTML = '';
  if (!moments || moments.length === 0) {
    grid.innerHTML =
      '<div class="w-full py-6 px-4 rounded-[14px] border border-neutral-800/80 bg-[#121215] text-center space-y-2 flex-shrink-0">' +
        '<div class="text-[10px] text-zinc-400 font-mono-meta tracking-wider">NO MOMENTS CAPTURED YET</div>' +
        '<button type="button" onclick="if(typeof openCameraStudio===\'function\') openCameraStudio();" class="px-3 py-1.5 rounded-lg bg-amber-500/10 border border-amber-500/30 text-[10px] font-bold text-amber-300 tracking-wider uppercase cursor-pointer">Capture your first moment</button>' +
      '</div>';
    return;
  }

  moments.slice(0, 10).forEach(function(m) {
    var article = document.createElement('article');
    article.className = 'you-moment-card group';
    var imgUrl = _safeYouMediaUrl(m.main_img || m.mediaUrl || m.media_url || m.mainImg || '');
    var pipUrl = _safeYouMediaUrl(m.pip_img || m.pipUrl || m.pip_url || m.pipImg || '');
    var locStr = escapeHtml(_resolveYouMomentLocation(m));
    var timeStr = escapeHtml(_resolveYouMomentTime(m));
    var mediaHtml = _buildYouMomentMediaHtml(imgUrl, pipUrl, locStr, { isThumb: false });

    article.innerHTML =
      mediaHtml +
      '<div class="absolute inset-0 bg-gradient-to-t from-black/85 via-transparent to-transparent pointer-events-none" aria-hidden="true"></div>' +
      '<div class="absolute bottom-2.5 left-2.5 right-2.5 pointer-events-none">' +
        '<p class="text-[9px] font-extrabold text-amber-400 tracking-wider uppercase">' + timeStr + '</p>' +
        '<p class="text-xs font-bold text-white truncate mt-0.5"><i class="fa-solid fa-location-dot text-[8px] mr-1 text-gray-400" aria-hidden="true"></i>' + locStr + '</p>' +
      '</div>';

    article.onclick = function() {
      openMomentDetail(m);
    };
    grid.appendChild(article);
  });
}

function openMomentDetail(m) {
  state.activeDetailMoment = m;
  state.detailMomentFlipped = false;
  var modal = document.getElementById('momentDetailModal');
  var mainImg = document.getElementById('momentDetailMainImg');
  var pipImg = document.getElementById('momentDetailPipImg');
  var campusEl = document.getElementById('momentDetailCampus');
  var captionEl = document.getElementById('momentDetailCaption');
  var timeEl = document.getElementById('momentDetailTime');
  var exifEl = document.getElementById('momentDetailExif');
  var authorHandleEl = document.getElementById('momentDetailAuthorHandle');
  var audioBar = document.getElementById('momentDetailAudioBar');
  var deleteBtn = document.getElementById('momentDetailDeleteBtn');

  if (mainImg) {
    mainImg.style.opacity = '';
    mainImg.src = m.mediaUrl || m.main_img || m.mainImg || '';
  }
  if (pipImg) {
    pipImg.style.opacity = '';
    pipImg.src = m.pipUrl || m.pip_img || m.pipImg || '';
  }
  if (campusEl) campusEl.textContent = (m.campus || m.location_city || 'KINDID').toUpperCase();
  if (captionEl) captionEl.textContent = m.caption || 'Unedited perspective.';
  if (timeEl) timeEl.textContent = m.timeAgo || m.time_ago || 'TODAY';
  if (exifEl) {
    var iso = m.exif_iso || (m.exif && m.exif.iso) || '';
    var ap = m.exif_aperture || (m.exif && m.exif.aperture) || '';
    var sh = m.exif_shutter || (m.exif && m.exif.shutter) || '';
    var exifParts = [iso, ap, sh].filter(Boolean);
    exifEl.textContent = exifParts.length ? exifParts.join(' · ') : 'RAW DUAL CAPTURE';
  }
  if (authorHandleEl) {
    authorHandleEl.textContent = '@' + (m.author_handle || m.user_handle || (state.currentUser ? state.currentUser.handle : 'you'));
  }

  var audioUrl = m.audio_url || m.audioData || '';
  if (audioBar) {
    audioBar.style.display = audioUrl ? 'flex' : 'none';
  }

  var isOwner = !m.user_id || (state.currentUser && (m.user_id === state.currentUser.id || m.author_handle === state.currentUser.handle));
  if (deleteBtn) {
    deleteBtn.style.display = isOwner ? 'flex' : 'none';
  }

  if (modal) modal.style.display = 'flex';
  if (typeof document !== 'undefined' && document && typeof document.addEventListener === 'function') {
    document.removeEventListener('keydown', _handleMomentDetailKeydown);
    document.addEventListener('keydown', _handleMomentDetailKeydown);
  }
}
window.openMomentDetail = openMomentDetail;

function _handleMomentDetailKeydown(event) {
  if (event && (event.key === 'Escape' || event.key === 'Esc')) {
    event.preventDefault();
    closeMomentDetail();
  }
}

// Resolve a Moment by id from already-loaded feed/community data.
// Nearby/Global renders also populate state.momentCache (renderGlobalCards).
function findCachedMomentById(momentId) {
  if (!momentId) return null;
  if (state.momentCache && state.momentCache[momentId]) return state.momentCache[momentId];
  if (state.activeDetailMoment && state.activeDetailMoment.id === momentId) return state.activeDetailMoment;
  if (Array.isArray(state.campusLastLoadedMoments)) {
    for (var i = 0; i < state.campusLastLoadedMoments.length; i++) {
      var m = state.campusLastLoadedMoments[i];
      if (m && m.id === momentId) return m;
    }
  }
  return null;
}
window.findCachedMomentById = findCachedMomentById;

// Notification deep links resolve the exact moment: caches first, then the
// permission-checked single-moment endpoint. One in-flight request per moment;
// only the most recently clicked moment may open a detail view, so a stale
// response can never replace the moment the user actually selected last.
var _momentDetailInflight = {};
var _momentDetailActiveId = '';
var _momentDetailSeq = 0;

function _resetMomentDetailState() {
  _momentDetailInflight = {};
  _momentDetailActiveId = '';
  _momentDetailSeq += 1;
}

function _getMomentDetailSessionIdentity() {
  var st = (typeof state !== 'undefined' && state) ? state : {};
  var epoch = (typeof _getFeedSessionEpoch === 'function')
    ? _getFeedSessionEpoch()
    : (typeof st._feedSessionEpoch === 'number' ? st._feedSessionEpoch : 0);
  var ownerKey;
  if (typeof _currentFeedSessionOwnerKey === 'function') {
    ownerKey = _currentFeedSessionOwnerKey();
  } else {
    var uid = (st.currentUser && st.currentUser.id !== undefined && st.currentUser.id !== null)
      ? String(st.currentUser.id).trim()
      : '';
    var tok = (typeof st.token === 'string' && st.token.trim() && st.token.trim() !== 'null' && st.token.trim() !== 'undefined');
    ownerKey = uid ? ('user:' + uid) : (tok ? 'auth_pending' : 'anon');
  }
  return {
    epoch: epoch,
    ownerKey: ownerKey,
    activeOwnerKey: st._activeFeedSessionOwnerKey || ''
  };
}

function openMomentDetailModal(momentId) {
  if (!momentId || typeof momentId !== 'string' || !momentId.trim()) {
    _momentDetailActiveId = '';
    _momentDetailSeq += 1;
    if (typeof _nextScopedChannelGen === 'function') {
      _nextScopedChannelGen('scoped', 'momentDetail');
    }
    switchScreenView('feed');
    showToast('That moment is no longer available');
    return;
  }
  if (typeof _syncFeedSessionOwner === 'function' && typeof _feedCacheOwnerId === 'function' && typeof _hasActiveAuthToken === 'function') {
    _syncFeedSessionOwner(_feedCacheOwnerId(), _hasActiveAuthToken());
  }
  momentId = momentId.trim();
  _momentDetailActiveId = momentId;

  var cached = findCachedMomentById(momentId);
  if (cached) {
    _momentDetailSeq += 1;
    if (typeof _nextScopedChannelGen === 'function') {
      _nextScopedChannelGen('scoped', 'momentDetail');
    }
    openMomentDetail(cached);
    return;
  }

  var startIdentity = _getMomentDetailSessionIdentity();
  var existingReq = _momentDetailInflight[momentId];
  if (
    existingReq &&
    existingReq.sessionEpoch === startIdentity.epoch &&
    existingReq.ownerKey === startIdentity.ownerKey
  ) {
    return;
  }

  var reqCtx = (typeof _beginScopedAsyncRequest === 'function')
    ? _beginScopedAsyncRequest({ bucket: 'scoped', channel: 'momentDetail' })
    : null;
  var seq = ++_momentDetailSeq;
  var reqToken = {
    sessionEpoch: startIdentity.epoch,
    ownerKey: startIdentity.ownerKey,
    requestSeq: seq
  };
  _momentDetailInflight[momentId] = reqToken;
  switchScreenView('feed');

  function isDetailReqCurrent() {
    if (_momentDetailActiveId !== momentId) return false;
    if (_momentDetailSeq !== seq) return false;
    if (reqCtx && typeof _isScopedAsyncRequestCurrent === 'function') {
      if (!_isScopedAsyncRequestCurrent(reqCtx)) return false;
    }
    var curIdentity = _getMomentDetailSessionIdentity();
    if (curIdentity.epoch !== startIdentity.epoch) return false;
    if (curIdentity.ownerKey !== startIdentity.ownerKey) return false;
    if (curIdentity.activeOwnerKey && curIdentity.activeOwnerKey !== startIdentity.ownerKey) return false;
    return true;
  }

  function finish() {
    if (_momentDetailInflight[momentId] === reqToken) {
      delete _momentDetailInflight[momentId];
    }
  }

  apiRequest('/api/moment/' + encodeURIComponent(momentId)).then(function(res) {
    if (!isDetailReqCurrent()) return;
    var moment = (res && res.success !== false && res.moment) ? res.moment : null;
    if (!moment || typeof moment !== 'object' || moment.id !== momentId) {
      showToast((res && res.error) ? res.error : 'Moment unavailable');
      return;
    }
    if (!state.momentCache) state.momentCache = {};
    state.momentCache[moment.id] = moment;
    openMomentDetail(moment);
  }).catch(function() {
    if (isDetailReqCurrent()) showToast('Could not load that moment');
  }).then(finish, finish);
}
window.openMomentDetailModal = openMomentDetailModal;

// =====================================================================
// SHARE TO WHATSAPP STATUS WITH SUBTLE KINDID WATERMARK
// =====================================================================
function createWatermarkedShareBlob(imgSrc, callback) {
  function renderFromImage(loadedImg) {
    try {
      var canvas = document.createElement('canvas');
      var w = loadedImg.naturalWidth || loadedImg.width || 1080;
      var h = loadedImg.naturalHeight || loadedImg.height || 1350;
      canvas.width = w;
      canvas.height = h;
      var ctx = canvas.getContext('2d');
      if (!ctx) {
        callback(null, new Error('Canvas context unavailable'));
        return;
      }

      // Draw original image untouched (no filters, no color alterations)
      ctx.drawImage(loadedImg, 0, 0, w, h);

      // Subtle, tasteful Kindid watermark badge in safe bottom-right corner
      // Proportional font size: ~2.2% of image width (min 13px, max 32px)
      var fontSize = Math.max(13, Math.min(32, Math.round(w * 0.022)));
      var watermarkText = 'Shot on Kindid · No Filter, Just Vibes.';

      ctx.save();
      ctx.font = '600 ' + fontSize + 'px "JetBrains Mono", monospace';

      var metrics = ctx.measureText(watermarkText);
      var textWidth = metrics.width;
      var padH = Math.round(fontSize * 0.85);
      var padV = Math.round(fontSize * 0.45);
      var dotRadius = Math.round(fontSize * 0.22);
      var dotSpacing = Math.round(fontSize * 0.5);

      var badgeW = textWidth + (padH * 2) + (dotRadius * 2) + dotSpacing;
      var badgeH = fontSize + (padV * 2.2);
      var margin = Math.round(w * 0.038); // ~4% margin from edge
      var badgeX = w - badgeW - margin;
      var badgeY = h - badgeH - margin;
      var radius = Math.round(badgeH / 2); // Pill shape

      // Pill background: semi-translucent dark glass with subtle border for universal contrast
      ctx.fillStyle = 'rgba(10, 10, 12, 0.65)';
      ctx.strokeStyle = 'rgba(255, 255, 255, 0.15)';
      ctx.lineWidth = Math.max(1, Math.round(w * 0.001));

      if (typeof ctx.roundRect === 'function') {
        ctx.beginPath();
        ctx.roundRect(badgeX, badgeY, badgeW, badgeH, radius);
        ctx.fill();
        ctx.stroke();
      } else {
        ctx.beginPath();
        ctx.rect(badgeX, badgeY, badgeW, badgeH);
        ctx.fill();
        ctx.stroke();
      }

      // Camera indicator dot in subtle amber
      var dotX = badgeX + padH + dotRadius;
      var dotY = badgeY + (badgeH / 2);
      ctx.fillStyle = '#f59e0b';
      ctx.beginPath();
      ctx.arc(dotX, dotY, dotRadius, 0, Math.PI * 2);
      ctx.fill();

      // Watermark text in crisp off-white
      ctx.fillStyle = '#ffffff';
      ctx.textBaseline = 'middle';
      ctx.fillText(watermarkText, dotX + dotRadius + dotSpacing, dotY);

      ctx.restore();

      canvas.toBlob(function(blob) {
        if (blob) {
          callback(blob);
        } else {
          callback(null, new Error('Failed to generate image blob'));
        }
      }, 'image/jpeg', 0.94);
    } catch(err) {
      console.error('Error creating watermarked share copy:', err);
      callback(null, err);
    }
  }

  var isDataUrl = typeof imgSrc === 'string' && imgSrc.startsWith('data:');
  var isSameOrigin = typeof imgSrc === 'string' && (imgSrc.startsWith('/') || imgSrc.startsWith(window.location.origin));

  var img = new Image();
  if (!isDataUrl && !isSameOrigin) {
    img.crossOrigin = 'anonymous';
  }
  img.onload = function() {
    renderFromImage(img);
  };
  img.onerror = function() {
    if (!isDataUrl && typeof fetch === 'function') {
      fetch(imgSrc)
        .then(function(res) { return res.blob(); })
        .then(function(b) {
          var blobUrl = URL.createObjectURL(b);
          var retryImg = new Image();
          retryImg.onload = function() {
            renderFromImage(retryImg);
            URL.revokeObjectURL(blobUrl);
          };
          retryImg.onerror = function(e2) {
            URL.revokeObjectURL(blobUrl);
            callback(null, e2);
          };
          retryImg.src = blobUrl;
        })
        .catch(function(fetchErr) {
          callback(null, fetchErr);
        });
    } else {
      callback(null, new Error('Failed to load image for share copy'));
    }
  };
  img.src = imgSrc;
}

async function shareMomentToWhatsAppStatus(momentId) {
  var m = (state.momentCache && state.momentCache[momentId]) || (state.activeDetailMoment && state.activeDetailMoment.id === momentId ? state.activeDetailMoment : null);
  var imgSrc = '';
  if (m) {
    imgSrc = m.main_img || m.mediaUrl || m.media_url || m.mainImg || '';
  }
  if (!imgSrc) {
    var card = document.querySelector('article[data-post-id="' + momentId + '"]');
    if (card) {
      var img = card.querySelector('.main-stage-img');
      if (img) imgSrc = img.src;
    }
  }
  if (!imgSrc && state.activeDetailMoment) {
    imgSrc = state.activeDetailMoment.main_img || state.activeDetailMoment.mediaUrl || state.activeDetailMoment.mainImg || '';
  }
  if (!imgSrc) {
    var detailImg = document.getElementById('momentDetailMainImg');
    if (detailImg && detailImg.src) imgSrc = detailImg.src;
  }

  if (!imgSrc) {
    showToast('Photo not found for sharing.');
    return;
  }

  showToast('Preparing WhatsApp Status... ✦');

  createWatermarkedShareBlob(imgSrc, async function(blob, err) {
    if (err || !blob) {
      showToast('Could not generate share copy.');
      return;
    }

    var fileName = 'kindid-moment-status-' + Date.now() + '.jpg';
    var file = null;
    try {
      file = new File([blob], fileName, { type: 'image/jpeg' });
    } catch (e) {
      file = blob;
    }

    // 1. Check Web Share API Level 2 (supports sharing files)
    if (navigator.canShare && file instanceof File && navigator.canShare({ files: [file] })) {
      try {
        await navigator.share({
          files: [file],
          title: 'Kindid',
          text: 'Shot on Kindid · No Filter, Just Vibes.'
        });
        return;
      } catch (shareErr) {
        if (shareErr && shareErr.name === 'AbortError') {
          return;
        }
        console.warn('Web Share API failed, falling back to download:', shareErr);
      }
    }

    // 2. Fallback: Download watermarked share copy + direct instruction
    var blobUrl = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = blobUrl;
    a.download = fileName;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(function() { URL.revokeObjectURL(blobUrl); }, 10000);

    showToast('Image saved! Open WhatsApp → Status to share ✦');
  });
}
window.shareMomentToWhatsAppStatus = shareMomentToWhatsAppStatus;

function shareCurrentModalToWhatsAppStatus() {
  if (state.activeDetailMoment && state.activeDetailMoment.id) {
    shareMomentToWhatsAppStatus(state.activeDetailMoment.id);
  } else {
    var detailImg = document.getElementById('momentDetailMainImg');
    if (detailImg && detailImg.src) {
      shareMomentToWhatsAppStatus('active_modal');
    } else {
      showToast('No photo selected to share.');
    }
  }
}
window.shareCurrentModalToWhatsAppStatus = shareCurrentModalToWhatsAppStatus;

// Calm Kindid Share Quotes
var antiFilterVibes = [
  "Real moments, shared just as they happened.",
  "No likes, no followers — just real life as it happens.",
  "An ordinary moment, kept unfiltered.",
  "Real people, real places, real life on Kindid."
];

var activeStoryMoment = null;

function openStoryShareModal(momentId) {
  var m = (state.momentCache && state.momentCache[momentId]) || (state.activeDetailMoment && state.activeDetailMoment.id === momentId ? state.activeDetailMoment : null);
  if (!m && state.feedMoments) {
    m = state.feedMoments.find(function(x) { return x && x.id === momentId; });
  }
  if (!m && state.communityMoments) {
    m = state.communityMoments.find(function(x) { return x && x.id === momentId; });
  }
  if (!m) {
    var card = document.querySelector('article[data-post-id="' + momentId + '"]');
    if (card) {
      var img = card.querySelector('.main-stage-img');
      m = {
        id: momentId,
        main_img: img ? img.src : '',
        location_city: 'Supaul',
        author_handle: (state.currentUser && state.currentUser.handle) ? state.currentUser.handle : 'user'
      };
    }
  }
  if (!m) return;
  activeStoryMoment = m;

  var modal = document.getElementById('storyShareModal');
  if (!modal) return;

  var imgEl = document.getElementById('storyModalImg');
  var locEl = document.getElementById('storyModalLoc');
  var vibeEl = document.getElementById('storyModalVibe');
  var handleEl = document.getElementById('storyModalHandle');

  if (imgEl) imgEl.src = m.main_img || m.mediaUrl || m.media_url || m.mainImg || '';
  if (locEl) {
    var rawLoc = m.location_city || m.campus || m.community_name || 'SUPAUL';
    locEl.textContent = rawLoc.replace(/^Near\s+/i, '').toUpperCase();
  }
  if (vibeEl) {
    var realCap = String(m.caption || '').trim();
    var shareQuote = realCap || antiFilterVibes[Math.floor(Math.random() * antiFilterVibes.length)];
    vibeEl.textContent = '"' + shareQuote + '"';
  }
  if (handleEl) {
    handleEl.textContent = '@' + (m.author_handle || m.user_handle || (state.currentUser ? state.currentUser.handle : 'user'));
  }

  modal.style.setProperty('display', 'flex', 'important');
}
window.openStoryShareModal = openStoryShareModal;

function closeStoryShareModal() {
  var modal = document.getElementById('storyShareModal');
  if (modal) modal.style.setProperty('display', 'none', 'important');
}
window.closeStoryShareModal = closeStoryShareModal;

async function triggerStoryShare(platform) {
  if (!activeStoryMoment) return;
  var m = activeStoryMoment;
  closeStoryShareModal();

  var shareUrl = window.location.origin + (m.id ? ('/?moment=' + m.id) : '');
  var vibeText = document.getElementById('storyModalVibe') ? document.getElementById('storyModalVibe').textContent.replace(/"/g, '') : 'Real moments, shared just as they happened.';
  var viralCaption = 'Kindid · Unfiltered\n"' + vibeText + '"\nView on Kindid: ' + shareUrl;

  if (platform === 'whatsapp') {
    var waUrl = 'https://api.whatsapp.com/send?text=' + encodeURIComponent(viralCaption);
    window.open(waUrl, '_blank');
    shareMomentToWhatsAppStatus(m.id);
  } else if (platform === 'instagram') {
    showToast('Preparing share text for Instagram Story...');
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(viralCaption).catch(function() {});
    }
    shareMomentToWhatsAppStatus(m.id);
    showToast('Copied for Instagram Story');
  }
}
window.triggerStoryShare = triggerStoryShare;


function playCurrentModalAudio() {
  if (!state.activeDetailMoment) return;
  var audioUrl = state.activeDetailMoment.audio_url || state.activeDetailMoment.audioData || '';
  if (audioUrl) {
    playFeedAudio(audioUrl);
  } else {
    showToast('No ambient audio for this moment');
  }
}
window.playCurrentModalAudio = playCurrentModalAudio;

async function handleDeleteCurrentMoment() {
  if (!state.activeDetailMoment) return;
  var postId = state.activeDetailMoment.id;
  if (!postId) return;

  if (!confirm('Are you sure you want to permanently delete this moment?')) {
    return;
  }

  var mutEpoch = typeof _getFeedSessionEpoch === 'function' ? _getFeedSessionEpoch() : 0;
  var mutToken = typeof _getActiveAuthTokenValue === 'function' ? _getActiveAuthTokenValue() : '';
  showToast('Deleting moment... 🗑️');
  var res = await apiRequest('/api/moments/delete', {
    method: 'POST',
    body: JSON.stringify({ postId: postId })
  });

  if (
    (typeof _getFeedSessionEpoch === 'function' && _getFeedSessionEpoch() !== mutEpoch) ||
    (typeof _getActiveAuthTokenValue === 'function' && _getActiveAuthTokenValue() !== mutToken)
  ) {
    return;
  }

  if (res && res.success) {
    showToast('Moment deleted successfully! ✨');
    closeMomentDetail();
    // Refresh feeds and profile
    if (typeof loadFeedMoments === 'function') loadFeedMoments('foryou');
    if (typeof loadCampusScreen === 'function') loadCampusScreen();
    if (typeof loadYouScreen === 'function') loadYouScreen();
  } else {
    showToast('Failed to delete: ' + (res ? res.error : 'Network error'));
  }
}
window.handleDeleteCurrentMoment = handleDeleteCurrentMoment;

function closeMomentDetail() {
  if (typeof _handleMomentDetailKeydown === 'function' && typeof document !== 'undefined' && document && typeof document.removeEventListener === 'function') {
    document.removeEventListener('keydown', _handleMomentDetailKeydown);
  }
  _momentDetailActiveId = '';
  _momentDetailSeq += 1;
  if (typeof _nextScopedChannelGen === 'function') {
    _nextScopedChannelGen('scoped', 'momentDetail');
  }
  var modal = document.getElementById('momentDetailModal');
  if (modal) modal.style.display = 'none';
  state.activeDetailMoment = null;
}
window.closeMomentDetail = closeMomentDetail;

function swapMomentDetailPip() {
  var mainImg = document.getElementById('momentDetailMainImg');
  var pipImg = document.getElementById('momentDetailPipImg');
  if (mainImg && pipImg) {
    var tmp = mainImg.src;
    mainImg.style.opacity = '';
    pipImg.style.opacity = '';
    mainImg.src = pipImg.src;
    pipImg.src = tmp;
    showToast('Optics View Swapped ⇄');
  }
}
window.swapMomentDetailPip = swapMomentDetailPip;

async function openMemoryArchive() {
  switchScreenView('memories');
}
window.openMemoryArchive = openMemoryArchive;

function closeMemoryArchive() {
  switchScreenView('you');
}
window.closeMemoryArchive = closeMemoryArchive;

function navigateToCampus() {
  switchScreenView('feed');
  selectSubTab('campus');
}
window.navigateToCampus = navigateToCampus;

// =====================================================================
// Bio character limit (150 user-perceived characters)
// Counts grapheme clusters, so an emoji, a flag or a Devanagari syllable
// counts as one character. The backend enforces the same limit.
// =====================================================================
var BIO_MAX_CHARS = 150;

var BIO_FIELDS = [
  { input: 'editProfileBio', counter: 'editProfileBioCount', message: 'editProfileBioMsg' },
  { input: 'modalEditBio', counter: 'modalEditBioCount', message: 'modalEditBioMsg' }
];

function bioFieldFor(inputId) {
  for (var i = 0; i < BIO_FIELDS.length; i++) {
    if (BIO_FIELDS[i].input === inputId) return BIO_FIELDS[i];
  }
  return null;
}

function bioCountChars(value) {
  var text = (value == null) ? '' : String(value);
  if (!text) return 0;
  try {
    if (typeof Intl !== 'undefined' && typeof Intl.Segmenter === 'function') {
      var segments = new Intl.Segmenter(undefined, { granularity: 'grapheme' }).segment(text);
      var walker = segments[Symbol.iterator]();
      var total = 0;
      while (!walker.next().done) total++;
      return total;
    }
  } catch (e) {
    // Older engines fall through to the code point counter below.
  }
  var chars = Array.from(text);
  var count = 0;
  var regional = 0;
  var joined = false;
  for (var i = 0; i < chars.length; i++) {
    var point = chars[i].codePointAt(0);
    if (point === 0x200D) { joined = true; continue; }
    if ((point >= 0xFE00 && point <= 0xFE0F) || (point >= 0x1F3FB && point <= 0x1F3FF)) continue;
    if (/^\p{M}/u.test(chars[i])) continue;
    if (point >= 0x1F1E6 && point <= 0x1F1FF) {
      regional++;
      if (regional % 2 === 1) count++;
      joined = false;
      continue;
    }
    if (joined) { joined = false; continue; }
    count++;
  }
  return count;
}

function bioLimitChars(value, max) {
  var text = (value == null) ? '' : String(value);
  var limit = max || BIO_MAX_CHARS;
  if (bioCountChars(text) <= limit) return text;
  try {
    if (typeof Intl !== 'undefined' && typeof Intl.Segmenter === 'function') {
      var segments = new Intl.Segmenter(undefined, { granularity: 'grapheme' }).segment(text);
      var walker = segments[Symbol.iterator]();
      var kept = '';
      var used = 0;
      var step = walker.next();
      while (!step.done && used < limit) {
        kept += step.value.segment;
        used++;
        step = walker.next();
      }
      return kept;
    }
  } catch (e) {
    // Older engines fall through to the code point slice below.
  }
  var prefix = '';
  var used = 0;
  var kept = Array.from(text);
  for (var j = 0; j < kept.length; j++) {
    var next = prefix + kept[j];
    if (bioCountChars(next) > limit) break;
    prefix = next;
    used++;
  }
  return prefix;
}

function bioShowMessage(inputId, text) {
  var pair = bioFieldFor(inputId);
  if (!pair) return;
  var messageEl = document.getElementById(pair.message);
  if (!messageEl) return;
  messageEl.textContent = text || '';
  messageEl.style.display = text ? 'block' : 'none';
}

function bioRefreshCounter(inputId) {
  var pair = bioFieldFor(inputId);
  if (!pair) return 0;
  var input = document.getElementById(pair.input);
  var counterEl = document.getElementById(pair.counter);
  var count = bioCountChars(input ? input.value : '');
  if (counterEl) {
    counterEl.textContent = count + '/' + BIO_MAX_CHARS;
    counterEl.classList.toggle('is-over', count > BIO_MAX_CHARS);
  }
  return count;
}

function onBioInput(input) {
  if (!input) return;
  if (bioCountChars(input.value) > BIO_MAX_CHARS) {
    input.value = bioLimitChars(input.value, BIO_MAX_CHARS);
    bioShowMessage(input.id, 'Bio is limited to ' + BIO_MAX_CHARS + ' characters.');
  } else {
    bioShowMessage(input.id, '');
  }
  bioRefreshCounter(input.id);
}
window.onBioInput = onBioInput;

// Returns true when the bio fits. Never truncates saved text: an over-long
// bio is reported so the user can shorten it and choose to save.
function bioValidateForSave(inputId, value) {
  var count = bioCountChars(value);
  bioRefreshCounter(inputId);
  if (count > BIO_MAX_CHARS) {
    bioShowMessage(inputId, 'Bio is ' + count + '/' + BIO_MAX_CHARS + ' characters. Shorten it to ' + BIO_MAX_CHARS + ' or fewer to save.');
    return false;
  }
  bioShowMessage(inputId, '');
  return true;
}
window.bioValidateForSave = bioValidateForSave;
window.bioCountChars = bioCountChars;
window.bioLimitChars = bioLimitChars;
window.bioRefreshCounter = bioRefreshCounter;

function openYouSettings() {
  var modal = document.getElementById('youSettingsModal');
  if (modal) modal.style.display = 'flex';
  bioRefreshCounter('editProfileBio');
}
window.openYouSettings = openYouSettings;

function closeYouSettings() {
  var modal = document.getElementById('youSettingsModal');
  if (modal) modal.style.display = 'none';
}
window.closeYouSettings = closeYouSettings;

async function saveProfileSettings() {
  var name = document.getElementById('editProfileName').value.trim();
  var bio = document.getElementById('editProfileBio').value.trim();
  var campus = document.getElementById('editProfileCampus').value.trim();

  if (!bioValidateForSave('editProfileBio', bio)) {
    showToast('Bio must be ' + BIO_MAX_CHARS + ' characters or fewer');
    return;
  }

  var res = await apiRequest('/api/user/update', {
    method: 'POST',
    body: JSON.stringify({ name: name, bio: bio, campus: campus })
  });

  if (res && res.success) {
    showToast('Profile updated successfully ✓');
    closeYouSettings();
    await loadYouScreen();
  }
}
window.saveProfileSettings = saveProfileSettings;

async function switchUserAccount(handle) {
  var res = await apiRequest('/api/auth/switch', {
    method: 'POST',
    body: JSON.stringify({ handle: handle })
  });

  if (res && res.success) {
    if (typeof _resetFeedSessionState === 'function') _resetFeedSessionState();
    else if (typeof _clearFeedLocalCaches === 'function') _clearFeedLocalCaches();
    if (res.token) {
      localStorage.setItem('kandid_token', res.token);
      state.token = res.token;
    }
    if (res.user) {
      localStorage.setItem('kandid_user', JSON.stringify(res.user));
      if (res.user.id) localStorage.setItem('kandid_active_uid', res.user.id);
      state.currentUser = res.user;
    }
    if (typeof _syncChatInboxCacheOwner === 'function') {
      _syncChatInboxCacheOwner({ clearActiveThread: true, force: true });
    }
    // Card references belong to the account that painted them. Pending guards
    // are kept so switching back cannot repeat an unsettled accept.
    if (typeof _clearAcceptCardsForOtherAccounts === 'function') {
      _clearAcceptCardsForOtherAccounts();
    }
    if (typeof _prepareFeedTabForAuthTransition === 'function') {
      _prepareFeedTabForAuthTransition();
    }
    showToast('Switched user to @' + handle + ' ✦');
    closeYouSettings();
    await loadYouScreen();
    await loadFeedMoments('foryou');
    await loadCampusScreen();
    await loadChatConversations();
    await loadNotifications();
  }
}
window.switchUserAccount = switchUserAccount;


// =====================================================================
// NEW USER DAILY MISSION TRIGGER (SERVER-AUTHORITATIVE & CALM UX)
// =====================================================================
var newUserMissionTimer = null;

function showDailyMissionPrompt(userId) {
  var push = document.getElementById('osPushNotification');
  if (push) {
    push.classList.remove('-translate-y-[150%]');
    setTimeout(function() {
      push.classList.add('-translate-y-[150%]');
    }, 7000);
  }
  if (userId) {
    try {
      localStorage.setItem('kandid_daily_mission_shown_' + userId, 'true');
      localStorage.removeItem('kandid_new_account_' + userId);
      localStorage.removeItem('kandid_feed_entry_time_' + userId);
    } catch(e) {}
  }
}
window.showDailyMissionPrompt = showDailyMissionPrompt;

function handleNewUserFeedExit() {
  if (newUserMissionTimer) {
    clearTimeout(newUserMissionTimer);
    newUserMissionTimer = null;
  }
}
window.handleNewUserFeedExit = handleNewUserFeedExit;

function handleNewUserFeedEntry() {
  var user = state.currentUser;
  if (!user || !user.id) {
    try {
      user = JSON.parse(localStorage.getItem('kandid_user') || 'null');
    } catch(e) {}
  }
  if (!user || !user.id) return;
  var userId = user.id;

  try {
    // Rule 6 & 7: Only for genuinely new user account & never if already shown
    if (localStorage.getItem('kandid_daily_mission_shown_' + userId) === 'true') {
      return;
    }
    if (localStorage.getItem('kandid_new_account_' + userId) !== 'true') {
      return;
    }
  } catch(e) {
    return;
  }

  // Rule 2 & 3: Start 2-minute client-side timer from first Feed entry
  var now = Date.now();
  var entryTimeStr = null;
  try {
    entryTimeStr = localStorage.getItem('kandid_feed_entry_time_' + userId);
    if (!entryTimeStr) {
      entryTimeStr = now.toString();
      localStorage.setItem('kandid_feed_entry_time_' + userId, entryTimeStr);
    }
  } catch(e) {
    entryTimeStr = now.toString();
  }

  var entryTime = parseInt(entryTimeStr, 10) || now;
  var DURATION_MS = 2 * 60 * 1000; // Exactly 2 minutes
  var elapsed = now - entryTime;
  var remainingMs = DURATION_MS - elapsed;

  // Rule 8: Prevent duplicate timers
  handleNewUserFeedExit();

  if (remainingMs <= 0) {
    // 2 minutes already elapsed since first feed entry
    if (state.activeScreen === 'feed') {
      showDailyMissionPrompt(userId);
    }
    return;
  }

  // Rule 3, 4, 5: Schedule prompt after remaining duration
  newUserMissionTimer = setTimeout(function() {
    newUserMissionTimer = null;
    try {
      if (localStorage.getItem('kandid_daily_mission_shown_' + userId) === 'true') {
        return;
      }
    } catch(e) {}

    if (state.activeScreen === 'feed') {
      showDailyMissionPrompt(userId);
    }
  }, remainingMs);
}
window.handleNewUserFeedEntry = handleNewUserFeedEntry;

function handlePushClick() {
  var push = document.getElementById('osPushNotification');
  if (push) {
    push.classList.add('-translate-y-[150%]');
  }
  switchScreenView('mission');
}
window.handlePushClick = handlePushClick;

document.addEventListener('DOMContentLoaded', async function() {
  // 0. Observability Initialization (Fail-Safe)
  try {
    if (window.KandidObservability && typeof window.KandidObservability.init === 'function') {
      apiRequest('/api/public/config').then(function(cfg) {
        if (cfg && cfg.success) {
          window.KandidObservability.init({
            apiKey: cfg.posthog_api_key || '',
            host: cfg.posthog_host || 'https://us.i.posthog.com',
            enabled: Boolean(cfg.posthog_enabled),
            environment: cfg.environment || 'production',
            appVersion: cfg.version || 'v5.2.2'
          });
        }
      }).catch(function() {});
    }
  } catch (e) {}

  // 1. Navigation Dock
  document.querySelectorAll('.dock-item').forEach(function(btn) {
    btn.addEventListener('click', function() {
      switchScreenView(btn.dataset.screen);
    });
  });

  // 2. Sub-Tabs Filter (FOR YOU | NEARBY | CAMPUS | GLOBAL)
  document.querySelectorAll('.sub-tab-btn[data-circle]').forEach(function(tab) {
    tab.addEventListener('click', function(e) {
      e.preventDefault();
      selectSubTab(tab.dataset.circle);
    });
  });

  // 3. Attach card interactions to initial DOM cards
  document.querySelectorAll('.kandid-card').forEach(function(card) {
    attachCardInteractions(card, { id: card.dataset.postId || 'post_sample' });
  });

  // 4. Digital Status Clock (Page Visibility Aware)
  function updateStatusClock() {
    if (document.hidden) return;
    var now = new Date();
    var hours = String(now.getHours()).padStart(2, '0');
    var minutes = String(now.getMinutes()).padStart(2, '0');
    var clockEl = document.getElementById('statusClock');
    if (clockEl) clockEl.textContent = hours + ':' + minutes;
  }
  updateStatusClock();
  if (!window._statusClockInterval) {
    window._statusClockInterval = setInterval(updateStatusClock, 1000);
    document.addEventListener('visibilitychange', function() {
      if (!document.hidden) {
        updateStatusClock();
      }
    });
  }

  // 5. Initialize Sub-modules
  setupCameraStudio();
  // Primary critical screen: render skeleton during auth_pending or public feed if anonymous
  var _bootStartEpoch = _getFeedSessionEpoch();
  var _bootAttempt = state._bootAuthAttempt;
  var _bootYouPromise = (_bootAttempt || state._activeFeedSessionOwnerKey === 'auth_pending')
    ? loadYouScreen()
    : Promise.resolve();
  await loadFeedMoments('foryou');

  var _authOutcome = {
    status: (state._activeFeedSessionOwnerKey && state._activeFeedSessionOwnerKey.indexOf('user:') === 0)
      ? 'authenticated'
      : 'anonymous'
  };
  if (_bootAttempt) {
    _authOutcome = await _bootAttempt.promise;
    while (
      _authOutcome &&
      _authOutcome.status === 'superseded' &&
      _getFeedSessionEpoch() === _bootStartEpoch &&
      state._bootAuthAttempt &&
      state._bootAuthAttempt !== _bootAttempt
    ) {
      _bootAttempt = state._bootAuthAttempt;
      _authOutcome = await _bootAttempt.promise;
    }
  }
  state._bootListenerWaitCompleted = true;

  // Secondary background modules: run authenticated notifications/chat only after server identity settles
  if (_authOutcome && _authOutcome.status === 'authenticated' && _getFeedSessionEpoch() === _bootStartEpoch) {
    await _runAuthenticatedBootFollowOn({ youPromise: _bootYouPromise });
  } else if (_authOutcome && _authOutcome.status === 'anonymous' && _getFeedSessionEpoch() === _bootStartEpoch) {
    await Promise.allSettled([
      (state.activeScreen === 'search' ? loadSearchDiscovery() : Promise.resolve()),
      _bootYouPromise
    ]);
  }

  // 5b. Real-time Heartbeat, Notification, & Presence Poller
  setInterval(function() {
      // D3-3: skip network polling while the tab/document is hidden
      if (document.hidden) return;
      if (state.token) {
          apiRequest('/api/heartbeat', { method: 'POST' }).then(function(hb) {
              if (hb && hb.success) {
                  // Update unread notification dot
                  var notifBtn = document.getElementById('notifBtn');
                  var chatNotifBtn = document.getElementById('chatNotifBtn');

                  if (hb.unreadCount > 0) {
                      var sessionKey = 'kandid_notif_seen_' + hb.unreadCount;
                      var isAlreadySeen = sessionStorage.getItem(sessionKey);
                      var btnState = 'has-notifications';

                      if (isAlreadySeen) {
                          btnState = 'passive-notifications';
                      } else {
                          if (!window._notifPulseTimer) {
                              window._notifPulseTimer = setTimeout(function() {
                                  sessionStorage.setItem(sessionKey, 'true');
                                  var n1 = document.getElementById('notifBtn');
                                  if (n1) { n1.classList.remove('has-notifications'); n1.classList.add('passive-notifications'); }
                                  var n2 = document.getElementById('chatNotifBtn');
                                  if (n2) { n2.classList.remove('has-notifications'); n2.classList.add('passive-notifications'); }
                              }, 15000);
                          }
                      }

                      if (notifBtn) {
                          notifBtn.classList.remove('no-notifications', 'has-notifications', 'passive-notifications');
                          notifBtn.classList.add(btnState);
                      }
                      if (chatNotifBtn) {
                          chatNotifBtn.classList.remove('no-notifications', 'has-notifications', 'passive-notifications');
                          chatNotifBtn.classList.add(btnState);
                      }
                  } else {
                      if (window._notifPulseTimer) { clearTimeout(window._notifPulseTimer); window._notifPulseTimer = null; }
                      if (notifBtn) {
                          notifBtn.classList.remove('has-notifications', 'passive-notifications');
                          notifBtn.classList.add('no-notifications');
                      }
                      if (chatNotifBtn) {
                          chatNotifBtn.classList.remove('has-notifications', 'passive-notifications');
                          chatNotifBtn.classList.add('no-notifications');
                      }
                  }

                  // Update YOU page Requests Badge & People Section
                  var pendingReqCount = hb.pendingRequestsCount || 0;
                  if (typeof updatePendingRequestsUI === 'function') {
                      updatePendingRequestsUI(pendingReqCount);
                  }

                  // Trigger In-App Live Notification Toast Banner
                  if (hb.latestNotification && hb.latestNotification.id) {
                      if (!state.lastAlertedNotifId) {
                          state.lastAlertedNotifId = hb.latestNotification.id;
                      } else if (state.lastAlertedNotifId !== hb.latestNotification.id) {
                          state.lastAlertedNotifId = hb.latestNotification.id;
                          showLiveNotificationBanner(hb.latestNotification);
                      }
                  }
              }
          }).catch(function(){});
      }

      if (state.activeScreen === 'notifications') {
          loadNotifications();
      }
  }, 3000);

  // 6. Register Service Worker
  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.getRegistrations().then(function(registrations) {
      for(let registration of registrations) {
        registration.unregister();
      }
    }).catch(function() {});
  }

  // 7. New User Daily Mission Trigger (Only for genuine new users on Feed)
  if (state.activeScreen === 'feed') {
    handleNewUserFeedEntry();
  }
});

window.openSettings = function() {
    switchScreenView('settings');
};

window.closeSettings = function() {
    switchScreenView('you');
};

function shareUserProfile() {
    var u = (typeof state !== 'undefined' && state && state.currentUser) ? state.currentUser : {};
    var rawHandle = String(u.username || u.handle || '').trim().replace(/^@+/, '');
    var handleTag = rawHandle ? '@' + rawHandle.toLowerCase() : 'Kindid';
    var shareUrl = (typeof window !== 'undefined' && window.location && window.location.origin && /^https?:/i.test(window.location.origin))
        ? window.location.origin
        : 'https://kindid.in';
    var shareText = 'Find me on Kindid (' + handleTag + ') — ' + shareUrl;
    var copyFallback = function() {
        if (typeof navigator !== 'undefined' && navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
            navigator.clipboard.writeText(shareText).then(function() {
                showToast('Profile info copied (' + handleTag + ')');
            }).catch(function() {
                showToast(shareText);
            });
        } else {
            showToast(shareText);
        }
    };
    if (typeof navigator !== 'undefined' && typeof navigator.share === 'function') {
        navigator.share({
            title: 'Kindid Profile (' + handleTag + ')',
            text: 'Find me on Kindid (' + handleTag + ')',
            url: shareUrl
        }).catch(function(err) {
            if (err && err.name === 'AbortError') return;
            copyFallback();
        });
        return;
    }
    copyFallback();
}
window.shareUserProfile = shareUserProfile;


// =====================================================================
// KINDID V4.2 PRODUCTION ONBOARDING & AUTHENTICATION CONTROLLER
// =====================================================================
state.onboardPlaces = {
    campus: '',
    city: '',
    workplace: '',
    community: ''
};
state.onboardAvatarData = '';
state.currentPlaceModalType = '';

const privacyText = `
    <p class="italic text-zinc-400">Last Updated: October 7, 2026</p>
    <p>Kindid (“Kindid”, “we”, “us”, or “our”) is operated at <a href="/privacy" target="_blank" class="text-amber-400 underline font-semibold">kindid.in/privacy</a>.</p>
    <p>Kindid is a social network designed around real people, real places, real relationships, and authentic moments without artificial vanity metrics.</p>
    <h4 class="font-bold text-white uppercase font-mono-tag pt-2">1. Information We Collect</h4>
    <p>We collect account credentials (username, email, password hash or Google OAuth ID token metadata), profile information (display name, bio, campus/city tag, avatar photo), user-created content (dual-camera photos, optional 3-second audio clips, captions, reactions, moments, community posts, direct messages), coarse location context (campus/city tag attached to posts; no continuous GPS tracking), and basic technical request logs.</p>
    <h4 class="font-bold text-white uppercase font-mono-tag pt-2">2. What We Do NOT Collect</h4>
    <p>We do not collect phone numbers or dates of birth during registration, we do not sync or upload device address books/contacts, and we do not sell personal data to third parties.</p>
    <h4 class="font-bold text-white uppercase font-mono-tag pt-2">3. Third-Party Services</h4>
    <p>We utilize Google Identity Services for Google Sign-In, Brevo/Resend for transactional email delivery, and Dicebear API for default avatar rendering.</p>
    <h4 class="font-bold text-white uppercase font-mono-tag pt-2">4. Full Standalone Policy</h4>
    <p>For complete details on data retention, privacy controls, and security, visit our full public page: <a href="/privacy" target="_blank" class="text-amber-400 underline font-semibold">kindid.in/privacy</a>.</p>
    <h4 class="font-bold text-white uppercase font-mono-tag pt-2">5. Contact & Privacy Requests</h4>
    <p>For privacy inquiries or data deletion requests, contact privacy@solvarionx.com or support@kindid.in.</p>
`;

const termsText = `
    <p class="italic text-zinc-400">Last Updated: October 7, 2026</p>
    <p>Welcome to Kindid (“Kindid”, “we”, “us”, or “our”). These Terms of Service govern your access to and use of <a href="/terms" target="_blank" class="text-amber-400 underline font-semibold">kindid.in/terms</a>.</p>
    <h4 class="font-bold text-white uppercase font-mono-tag pt-2">1. What Kindid Is</h4>
    <p>Kindid is a social platform built around real communities, real relationships, real places, and authentic moments.</p>
    <h4 class="font-bold text-white uppercase font-mono-tag pt-2">2. Eligibility & Account Security</h4>
    <p>You must be at least 13 years of age (or legal digital consent age in your jurisdiction) to use Kindid. You are responsible for keeping your login credentials confidential.</p>
    <h4 class="font-bold text-white uppercase font-mono-tag pt-2">3. User Content & Ownership</h4>
    <p>You retain full ownership of photos, audio, captions, comments, and messages you submit. You grant Kindid a non-exclusive license to host and display your content solely as necessary to operate the service.</p>
    <h4 class="font-bold text-white uppercase font-mono-tag pt-2">4. Prohibited Conduct</h4>
    <p>Stolen media, deceptive content, harassment, doxxing, automated scraping, bot accounts, and security manipulation are strictly prohibited.</p>
    <h4 class="font-bold text-white uppercase font-mono-tag pt-2">5. Full Standalone Terms</h4>
    <p>Read our full public agreement: <a href="/terms" target="_blank" class="text-amber-400 underline font-semibold">kindid.in/terms</a>.</p>
    <h4 class="font-bold text-white uppercase font-mono-tag pt-2">6. Contact</h4>
    <p>For legal inquiries, contact legal@solvarionx.com or support@kindid.in.</p>
`;


window.switchScreen = function(screenId) {
    var screens = document.querySelectorAll('.kandid-screen');
    screens.forEach(function(s) {
        s.style.display = 'none';
        s.classList.remove('active');
    });

    var target = document.getElementById('screen-' + screenId);
    if (target) {
        target.style.display = 'flex';
        target.classList.add('active');
    }

    if (screenId === 'identity') {
        state._onboardingStartTime = Date.now();
        if (window.KandidObservability && typeof window.KandidObservability.captureEvent === 'function') {
            window.KandidObservability.captureEvent('onboarding_started', {
                step: 'identity'
            });
        }
    }

    if (screenId === 'inviteSomeone') {
        var usernameInput = document.getElementById('final-username');
        var handle = (state.currentUser && state.currentUser.handle) ? state.currentUser.handle : (usernameInput ? usernameInput.value.trim().replace('@', '') : 'you');
        var inviteDisplay = document.getElementById('inviteLinkDisplay');
        if (inviteDisplay) {
            inviteDisplay.textContent = 'kindid.in/invite/@' + (handle || 'you');
        }
    }
    if (typeof window !== 'undefined' && window._kandidNav && typeof window._kandidNav.onOnboardingSwitch === 'function') {
        window._kandidNav.onOnboardingSwitch(screenId);
    }
};

const aboutText = `
    <p class="italic text-amber-400 font-mono-tag">Kindid 2.0 — Authentic Social Network</p>
    <p>Kindid is built around real life, dual-camera moments, local &amp; shared communities, and genuine connection.</p>
    <h4 class="font-bold text-white uppercase font-mono-tag pt-2">Our Core Principles</h4>
    <p>• <strong>Zero Vanity Metrics:</strong> No follower counts, no public like counts, no popularity rankings.</p>
    <p>• <strong>Authentic Moments:</strong> Live dual-camera captures paired with 3-second ambient audio.</p>
    <p>• <strong>Community Belonging:</strong> Local, place, and shared-interest communities where members connect freely.</p>
    <p>• <strong>Fair Creator Value:</strong> Community hosts help shape real-world connections.</p>
    <p class="pt-2 text-zinc-400">Operated by SolvarionX.</p>
`;

const guidelinesText = `
    <p class="italic text-zinc-400">Community Safety &amp; Respect Standards</p>
    <h4 class="font-bold text-white uppercase font-mono-tag pt-2">1. Real &amp; Unstaged</h4>
    <p>Share genuine moments from your day. No staged, misleading, or stolen media.</p>
    <h4 class="font-bold text-white uppercase font-mono-tag pt-2">2. Respect Consent & Privacy</h4>
    <p>Do not capture or share moments of people who requested privacy. Never publish private coordinates or dox anyone.</p>
    <h4 class="font-bold text-white uppercase font-mono-tag pt-2">3. Zero Tolerance For Harassment</h4>
    <p>Hate speech, bullying, non-consensual sharing, and spam will result in immediate permanent account suspension.</p>
`;

window.openLegalModal = function(type) {
    var heading = document.getElementById('modal-heading');
    var body = document.getElementById('modal-body');
    var modal = document.getElementById('legal-modal');

    if (type === 'privacy') {
        if (heading) heading.innerText = "KINDID PRIVACY POLICY";
        if (body) body.innerHTML = privacyText;
    } else if (type === 'about') {
        if (heading) heading.innerText = "ABOUT KINDID";
        if (body) body.innerHTML = aboutText;
    } else if (type === 'guidelines') {
        if (heading) heading.innerText = "COMMUNITY GUIDELINES";
        if (body) body.innerHTML = guidelinesText;
    } else {
        if (heading) heading.innerText = "KINDID TERMS OF SERVICE";
        if (body) body.innerHTML = termsText;
    }
    if (modal) modal.style.display = 'flex';
};

window.closeLegalModal = function() {
    var modal = document.getElementById('legal-modal');
    if (modal) modal.style.display = 'none';
};

// =====================================================================
// CATEGORIZED RELATABLE ONBOARDING PLACES & COMMUNITIES
// =====================================================================
const PLACE_CATEGORIES_DATA = {
  'Community': {
    title: 'ADD COMMUNITY / HUB',
    subtitle: 'Where you create, learn, collaborate & belong.',
    placeholder: 'e.g. Indiranagar Tech Hub, Bandra Creator Collective...',
    header: 'Relatable Communities & Hubs:',
    items: [
      { name: 'Indiranagar Coffee & Tech Hub', meta: 'Tech & Cafe · Bengaluru', icon: '☕' },
      { name: 'Bandra Creator Collective', meta: 'Creators & Media · Mumbai', icon: '💻' },
      { name: 'North City Community Hub', meta: 'Open Community · Supaul', icon: '🌿' },
      { name: 'Delhi University Campus', meta: 'North Campus · Delhi', icon: '🎓' },
      { name: 'Hauz Khas Design Studio', meta: 'Design & Visual · Delhi', icon: '🎨' },
      { name: 'Koramangala Startup Commons', meta: 'Makers & Founders · Bengaluru', icon: '🚀' },
      { name: 'Central Reading & Research Wing', meta: 'Quiet & Books · Supaul', icon: '📚' }
    ]
  },
  'City': {
    title: 'ADD YOUR CITY / TOWN',
    subtitle: 'Where are you currently living or exploring?',
    placeholder: 'e.g. Bengaluru, Mumbai, Delhi NCR, Supaul, Pune...',
    header: 'Major Cities & Towns:',
    items: [
      { name: 'Bengaluru, KA', meta: 'Silicon Valley of India', icon: '🏙️' },
      { name: 'Mumbai, MH', meta: 'Maximum City & Coast', icon: '🌆' },
      { name: 'Delhi NCR', meta: 'Capital & Heritage Hub', icon: '🏛️' },
      { name: 'Supaul, Bihar', meta: 'North Bihar Region', icon: '📍' },
      { name: 'Patna, Bihar', meta: 'Historic Capital', icon: '📍' },
      { name: 'Pune, MH', meta: 'Oxford of the East', icon: '⛰️' },
      { name: 'Hyderabad, TS', meta: 'Cyber City & Pearls', icon: '🌴' },
      { name: 'Goa / Panaji', meta: 'Coastal Creative Circle', icon: '🏖️' }
    ]
  },
  'Creative Circle': {
    title: 'CHOOSE YOUR VIBE / CIRCLE',
    subtitle: 'What is your primary craft or creative energy?',
    placeholder: 'e.g. Indie Hacker, Street Photographer, Designer...',
    header: 'Relatable Creative Circles:',
    items: [
      { name: 'Indie Hackers & Tech Builders', meta: 'Code, AI & Hardware', icon: '💻' },
      { name: 'Street & Analog Photographers', meta: '35mm, Visual Stories', icon: '📸' },
      { name: 'Visual & UI/UX Designers', meta: 'Figma, Posters & Brand', icon: '🎨' },
      { name: 'Indie Musicians & Beatmakers', meta: 'Synths, Vinyl & Live', icon: '🎵' },
      { name: 'Late Night Cafe Thinkers', meta: 'Coffee, Notes & Ideas', icon: '☕' },
      { name: 'Writers, Essayists & Researchers', meta: 'Substack & Longform', icon: '📚' },
      { name: 'Outdoor & Nature Explorers', meta: 'Trails, Cycles & Treks', icon: '🌿' }
    ]
  },
  'Workplace': {
    title: 'ADD WORKPLACE / STUDIO',
    subtitle: 'Where you build, research, or work from.',
    placeholder: 'e.g. WeWork Galaxy, Indie Studio, Lab...',
    header: 'Workplaces & Studios:',
    items: [
      { name: 'WeWork Galaxy / Co-working', meta: 'Coworking Space', icon: '🏢' },
      { name: 'Indie Garage & Makerspace', meta: 'Hardware & Prototyping', icon: '🛠️' },
      { name: 'Independent Media & Pod Studio', meta: 'Audio & Video Recording', icon: '🎙️' },
      { name: 'Third Wave Coffee Labs', meta: 'Remote Work Cafe', icon: '☕' },
      { name: 'Remote Home Studio', meta: 'Deep Focus Setup', icon: '🏡' },
      { name: 'University Research Lab', meta: 'Campus Science Wing', icon: '🔬' }
    ]
  }
};

window.openPlaceModal = function(type) {
    state.currentPlaceModalType = type;
    var cat = PLACE_CATEGORIES_DATA[type] || PLACE_CATEGORIES_DATA['Community'];

    var title = document.getElementById('place-modal-title');
    var subtitle = document.getElementById('place-modal-subtitle');
    var header = document.getElementById('placeModalSuggestionsHeader');
    var input = document.getElementById('placeModalInput');

    if (title) title.innerText = cat.title;
    if (subtitle) subtitle.innerText = cat.subtitle;
    if (header) header.innerText = cat.header;
    if (input) {
        input.value = '';
        input.placeholder = cat.placeholder;
    }

    renderPlaceSuggestions(type, '');

    var modal = document.getElementById('place-modal');
    if (modal) modal.style.display = 'flex';
};

window.closePlaceModal = function() {
    var modal = document.getElementById('place-modal');
    if (modal) modal.style.display = 'none';
};

function renderPlaceSuggestions(type, filterText) {
    var container = document.getElementById('placeModalSuggestions');
    if (!container) return;

    var cat = PLACE_CATEGORIES_DATA[type] || PLACE_CATEGORIES_DATA['Community'];
    var items = cat.items || [];

    var q = (filterText || '').trim().toLowerCase();
    if (q) {
        items = items.filter(function(it) {
            return it.name.toLowerCase().includes(q) || (it.meta && it.meta.toLowerCase().includes(q));
        });
    }

    if (items.length === 0) {
        container.innerHTML =
            '<div class="p-3 bg-zinc-900/30 border border-zinc-800 rounded-xl text-center text-zinc-500 text-[10px]">' +
                'No exact preset found. Tap "Save Selection" below to add "' + escapeHtml(filterText) + '".' +
            '</div>';
        return;
    }

    container.innerHTML = items.map(function(it) {
        return '<div onclick="selectPlace(\'' + jsAttr(it.name) + '\')" class="p-2.5 bg-zinc-900/60 hover:bg-zinc-900 active:scale-98 border border-zinc-800/80 hover:border-amber-500/40 rounded-xl cursor-pointer flex justify-between items-center transition-all shadow-sm group">' +
            '<div class="flex items-center gap-2.5 min-w-0">' +
                '<span class="text-sm">' + (it.icon || '📍') + '</span>' +
                '<div class="min-w-0">' +
                    '<h4 class="text-xs font-bold text-white group-hover:text-amber-400 transition-colors truncate">' + escapeHtml(it.name) + '</h4>' +
                    '<p class="text-[9px] text-zinc-500 truncate">' + escapeHtml(it.meta || '') + '</p>' +
                '</div>' +
            '</div>' +
            '<span class="text-amber-500 font-mono-tag text-[10px] font-bold opacity-0 group-hover:opacity-100 transition-opacity flex-shrink-0">SELECT +</span>' +
        '</div>';
    }).join('');
}

window.filterPlaceSuggestions = function() {
    var input = document.getElementById('placeModalInput');
    var val = input ? input.value : '';
    renderPlaceSuggestions(state.currentPlaceModalType, val);
};

window.selectPlace = function(name) {
    var type = state.currentPlaceModalType || 'Community';
    playTactileFeedback('pop');
    showToast('Added ' + name + ' 📍');

    if (type === 'Community') {
        state.onboardPlaces.community = name;
        state.onboardPlaces.campus = name;
        var lbl = document.getElementById('world-campus-label');
        var sub = document.getElementById('world-campus-sub');
        var plus = document.getElementById('world-campus-plus');
        if (lbl) lbl.textContent = name;
        if (sub) sub.textContent = 'Your Selected Community';
        if (plus) { plus.textContent = '✓'; plus.className = 'text-amber-500 text-sm font-bold'; }
    } else if (type === 'City') {
        state.onboardPlaces.city = name;
        var lbl = document.getElementById('world-city-label');
        var sub = document.getElementById('world-city-sub');
        var plus = document.getElementById('world-city-plus');
        if (lbl) lbl.textContent = name;
        if (sub) sub.textContent = 'Your Selected City';
        if (plus) { plus.textContent = '✓'; plus.className = 'text-amber-500 text-sm font-bold'; }
    } else if (type === 'Creative Circle') {
        state.onboardPlaces.vibe = name;
        var lbl = document.getElementById('world-place-label');
        var sub = document.getElementById('world-place-sub');
        var plus = document.getElementById('world-place-plus');
        if (lbl) lbl.textContent = name;
        if (sub) sub.textContent = 'Your Vibe & Circle';
        if (plus) { plus.textContent = '✓'; plus.className = 'text-amber-500 text-sm font-bold'; }
    } else if (type === 'Workplace') {
        state.onboardPlaces.workplace = name;
        var lbl = document.getElementById('world-workplace-label');
        var sub = document.getElementById('world-workplace-sub');
        var plus = document.getElementById('world-workplace-plus');
        if (lbl) lbl.textContent = name;
        if (sub) sub.textContent = 'Your Selected Workplace';
        if (plus) { plus.textContent = '✓'; plus.className = 'text-amber-500 text-sm font-bold'; }
    }

    closePlaceModal();
};

window.saveCustomPlace = function() {
    var input = document.getElementById('placeModalInput');
    var val = input ? input.value.trim() : '';
    if (!val) {
        showToast('Please enter or select a place');
        return;
    }
    selectPlace(val);
};

window.updateFinalInitials = function() {
    var nameInput = document.getElementById('final-name');
    var val = nameInput ? nameInput.value.trim() : '';
    var initials = 'K';
    if (val) {
        var parts = val.split(' ').filter(Boolean);
        if (parts.length >= 2) {
            initials = (parts[0][0] + parts[1][0]).toUpperCase();
        } else if (parts.length === 1) {
            initials = parts[0].substring(0, 2).toUpperCase();
        }
    }
    var initialsEl = document.getElementById('final-initials');
    if (initialsEl) initialsEl.textContent = initials;
};

var handleCheckTimer = null;
window.handleUsernameInput = function(input) {
    if (!input) return;
    var val = input.value.trim();
    if (val && !val.startsWith('@')) {
        input.value = '@' + val;
        val = input.value;
    }
    var cleanHandle = val.replace('@', '').toLowerCase();
    var badge = document.getElementById('handleAvailabilityBadge');
    if (!badge) return;

    if (!cleanHandle || cleanHandle.length < 2) {
        badge.classList.add('hidden');
        return;
    }

    clearTimeout(handleCheckTimer);
    badge.classList.remove('hidden');
    badge.textContent = 'Checking...';
    badge.className = 'text-[9px] font-mono-tag font-bold text-zinc-400';

    handleCheckTimer = setTimeout(async function() {
        try {
            var res = await apiRequest('/api/users/check-handle?handle=' + encodeURIComponent(cleanHandle));
            if (res && res.available) {
                badge.textContent = '✓ Available';
                badge.className = 'text-[9px] font-mono-tag font-bold text-emerald-400';
            } else {
                badge.textContent = '✗ ' + (res && res.message ? res.message : 'Taken');
                badge.className = 'text-[9px] font-mono-tag font-bold text-red-400';
            }
        } catch(e) {
            badge.classList.add('hidden');
        }
    }, 250);
};

window.togglePasswordVisibility = function(inputId, iconId) {
    var input = document.getElementById(inputId);
    var icon = document.getElementById(iconId);
    if (!input) return;
    if (input.type === 'password') {
        input.type = 'text';
        if (icon) icon.textContent = '🙈';
    } else {
        input.type = 'password';
        if (icon) icon.textContent = '👁️';
    }
};

window.openGoogleAuthModal = function() {
    var modal = document.getElementById('googleAuthModal');
    if (modal) {
        modal.style.setProperty('display', 'flex', 'important');
        modal.classList.remove('hidden');
        modal.setAttribute('aria-hidden', 'false');
    }
};

window.closeGoogleAuthModal = function() {
    var modal = document.getElementById('googleAuthModal');
    if (modal) {
        modal.style.setProperty('display', 'none', 'important');
        modal.setAttribute('aria-hidden', 'true');
    }
};

window.handleGoogleCredentialResponse = async function(response) {
    var credential = response ? (response.credential || response.id_token) : '';
    if (!credential) {
        if (window.KandidObservability) {
            window.KandidObservability.captureEvent('google_login_failed', { error_category: 'missing_credential' });
        }
        showToast('Google authentication failed: Missing credential');
        return;
    }

    showToast('Verifying Google Identity...');

    try {
        var res = await apiRequest('/api/auth/google', {
            method: 'POST',
            body: JSON.stringify({
                id_token: credential,
                credential: credential
            })
        });

        if (res && res.success) {
            closeGoogleAuthModal();

            // Case 1: Existing Active User -> Direct Instant Feed Login
            if (res.status === 'ACTIVE_USER' && res.token && res.user) {
                if (window.KandidObservability) {
                    window.KandidObservability.captureEvent('google_login_success', { is_new_user: false });
                }
                var _prevGoogleUid = (state && state.currentUser && state.currentUser.id) ? String(state.currentUser.id).trim() : '';
                var _nextGoogleUid = (res.user && res.user.id) ? String(res.user.id).trim() : '';
                if (!_prevGoogleUid || _prevGoogleUid !== _nextGoogleUid) {
                    if (typeof _resetFeedSessionState === 'function') _resetFeedSessionState();
                    else if (typeof _clearFeedLocalCaches === 'function') _clearFeedLocalCaches();
                } else if (typeof _invalidateFeedSessionRequests === 'function') {
                    _invalidateFeedSessionRequests();
                }
                localStorage.setItem('kandid_token', res.token);
                localStorage.setItem('kandid_onboarded', 'true');
                localStorage.setItem('kandid_user', JSON.stringify(res.user));
                if (res.user && res.user.id) {
                    localStorage.setItem('kandid_active_uid', res.user.id);
                }
                state.token = res.token;
                state.currentUser = res.user;

                var obFlow = document.getElementById('onboardingFlow');
                if (obFlow) obFlow.style.display = 'none';

                showToast('Welcome back, @' + res.user.handle + '! ✨');

                switchScreenView('feed');
                if (typeof _prepareFeedTabForAuthTransition === 'function') {
                    _prepareFeedTabForAuthTransition();
                }
                await loadFeedMoments('foryou');
                await loadCampusScreen();
                await loadYouScreen();
                await loadNotifications();
                await loadChatConversations();
                return;
            }

            // Case 2: Resume Pending Onboarding Session
            if (res.status === 'RESUME_ONBOARDING') {
                if (window.KandidObservability) {
                    window.KandidObservability.captureEvent('google_login_success', { is_new_user: false });
                }
                var gp = res.google_profile || {};
                var saved = res.saved_state || {};

                state.onboardingSession = {
                    id: res.session_id,
                    profile: gp,
                    handle: saved.handle || gp.suggested_handle || '',
                    campusId: saved.campus_id || null,
                    campusName: saved.campus_name || null,
                    city: saved.city || null,
                    step: res.step || 1
                };

                populateOnboardingIdentityFields(gp.name || '', gp.email || '', state.onboardingSession.handle, gp.avatar_url || '');

                if (state.onboardingSession.campusName) {
                    selectCampus(state.onboardingSession.campusId, state.onboardingSession.campusName, state.onboardingSession.city);
                }

                showToast('Welcome back! Resuming your setup... 🔄');

                if (res.step === 2) {
                    switchScreen('world');
                } else if (res.step === 3) {
                    goToOnboardingReview();
                } else {
                    switchScreen('identity');
                }
                return;
            }

            // Case 3: New Google User -> Initialize Onboarding Session
            if (res.status === 'NEW_ONBOARDING' || res.is_new) {
                if (window.KandidObservability) {
                    window.KandidObservability.captureEvent('google_login_success', { is_new_user: true });
                }
                var gp = res.google_profile || {};

                state.onboardingSession = {
                    id: res.session_id,
                    profile: gp,
                    handle: gp.suggested_handle || 'user',
                    campusId: null,
                    campusName: null,
                    city: null,
                    step: 1
                };

                populateOnboardingIdentityFields(gp.name || '', gp.email || '', gp.suggested_handle || '', gp.avatar_url || '');

                showToast('Google Identity Verified ✓ Customize your handle & campus');
                switchScreen('identity');
            }
        } else {
            if (window.KandidObservability) {
                var errCat = (res && res.error) ? String(res.error).substring(0, 32) : 'invalid_token';
                window.KandidObservability.captureEvent('google_login_failed', { error_category: errCat });
            }
            showToast('Google verification failed: ' + (res ? (res.error || 'Invalid token') : 'Network error'));
        }
    } catch(e) {
        if (window.KandidObservability) {
            window.KandidObservability.captureEvent('google_login_failed', { error_category: 'exception' });
        }
        console.error('Google Auth error:', e);
        showToast('Google sign-in error.');
    }
};

function populateOnboardingIdentityFields(name, email, handle, avatarUrl) {
    var nameInput = document.getElementById('final-name');
    var emailInput = document.getElementById('final-email');
    var usernameInput = document.getElementById('final-username');
    var box = document.getElementById('final-initials-box');
    var banner = document.getElementById('googleIdentityBanner');

    if (banner) banner.classList.remove('hidden');
    if (nameInput) nameInput.value = name;
    if (emailInput) emailInput.value = email;
    if (usernameInput) {
        usernameInput.value = handle ? ('@' + handle.replace('@', '')) : '';
        if (typeof handleUsernameInput === 'function') {
            handleUsernameInput(usernameInput);
        }
    }
    if (avatarUrl && box) {
        state.onboardAvatarData = avatarUrl;
        box.innerHTML = '<img src="' + escapeHtml(avatarUrl) + '" class="w-full h-full object-cover">';
    }

    if (typeof updateFinalInitials === 'function') {
        updateFinalInitials();
    }
}

window.loginWithGoogle = async function() {
    var clientId = window.GOOGLE_CLIENT_ID || '';
    if (!clientId) {
        try {
            var cfg = await apiRequest('/api/auth/google/config');
            if (cfg && cfg.client_id) {
                clientId = cfg.client_id;
                window.GOOGLE_CLIENT_ID = clientId;
            }
        } catch(e){}
    }

    if (typeof google === 'undefined' || !google.accounts || !google.accounts.id) {
        showToast('Google Sign-In is loading. Please try again in a moment.');
        return;
    }

    if (!clientId) {
        var statusEl = document.getElementById('googleAuthStatusText');
        if (statusEl) {
            statusEl.innerHTML = '<span class="text-amber-400 font-bold">Google Sign-In is not configured on server (Missing GOOGLE_CLIENT_ID).</span>';
        }
        showToast('Google Sign-In is not configured on server (Missing GOOGLE_CLIENT_ID).');
        openGoogleAuthModal();
        return;
    }

    try {
        google.accounts.id.initialize({
            client_id: clientId,
            callback: window.handleGoogleCredentialResponse,
            auto_select: false
        });

        openGoogleAuthModal();

        var btnContainer = document.getElementById('googleSignInBtnContainer');
        if (btnContainer && google.accounts.id.renderButton) {
            btnContainer.innerHTML = '';
            // Presentation only: fit the GIS button to the available card width.
            var buttonWidth = Math.floor(Math.max(200, Math.min(360, btnContainer.clientWidth || 280)));
            google.accounts.id.renderButton(btnContainer, {
                theme: 'outline',
                size: 'large',
                shape: 'pill',
                logo_alignment: 'left',
                width: buttonWidth,
                text: 'continue_with'
            });
        }

        google.accounts.id.prompt();
    } catch (err) {
        console.error('GIS initialization error:', err);
        showToast('Failed to initialize Google Sign-In.');
    }
};

window.formatHandleInput = window.handleUsernameInput;

window.triggerPhotoUpload = function() {
    var fileInput = document.getElementById('final-avatar-input');
    if (fileInput) fileInput.click();
};

window.handlePhotoUpload = function(event) {
    var file = event.target.files && event.target.files[0];
    if (!file) return;
    compressImageFile(file, 800, 800, 0.88, function(compressedData) {
        state.onboardAvatarData = compressedData;
        var box = document.getElementById('final-initials-box');
        if (box) {
            box.innerHTML = '<img src="' + compressedData + '" class="w-full h-full object-cover">';
        }
        var lbl = document.getElementById('photo-upload-label');
        if (lbl) lbl.textContent = 'Photo Selected ✓';
        showToast('Profile photo added 📸');
    });
};

window.validateAndGoToWorld = async function() {
    var nameInput = document.getElementById('final-name');
    var emailInput = document.getElementById('final-email');
    var usernameInput = document.getElementById('final-username');
    var passwordInput = document.getElementById('final-password');

    var nameVal = nameInput ? nameInput.value.trim() : '';
    var emailVal = emailInput ? emailInput.value.trim() : '';
    var userVal = usernameInput ? usernameInput.value.trim().replace('@', '') : '';
    var passVal = passwordInput ? passwordInput.value.trim() : '';

    if (!nameVal) {
        showToast('Please enter your full name');
        if (nameInput) nameInput.focus();
        return;
    }
    if (emailVal && !emailVal.includes('@')) {
        showToast('Please enter a valid email address');
        if (emailInput) emailInput.focus();
        return;
    }
    if (!userVal || userVal.length < 2) {
        showToast('Please choose a username (at least 2 characters)');
        if (usernameInput) usernameInput.focus();
        return;
    }

    if (!state.onboardingSession) {
        state.onboardingSession = {
            id: '',
            profile: { name: nameVal, email: emailVal },
            handle: userVal,
            campusId: null,
            campusName: null,
            city: null,
            step: 2
        };
    } else {
        state.onboardingSession.handle = userVal;
        state.onboardingSession.step = 2;
    }

    if (state.onboardingSession.id) {
        try {
            await apiRequest('/api/onboarding/update-step', {
                method: 'POST',
                body: JSON.stringify({
                    session_id: state.onboardingSession.id,
                    step: 2,
                    handle: userVal
                })
            });
        } catch(e) {}
    }

    switchScreen('world');
    handleCampusSearchInput('');
};

// Campus Search & Selection Logic
var campusSearchTimer = null;
window.handleCampusSearchInput = function(query) {
    clearTimeout(campusSearchTimer);
    campusSearchTimer = setTimeout(function() {
        searchCampuses(query);
    }, 150);
};

window.searchCampuses = async function(query) {
    var dropdown = document.getElementById('onboardCampusDropdown');
    if (!dropdown) return;

    try {
        var res = await apiRequest('/api/campuses/search?q=' + encodeURIComponent((query || '').trim()));
        var campuses = (res && res.campuses) ? res.campuses : [];

        if (campuses.length === 0) {
            dropdown.innerHTML = '<div class="p-3 text-center text-zinc-500 text-xs font-mono-tag">No campuses found. <span onclick="openCampusRequestModal()" class="text-amber-400 underline cursor-pointer">Request to add your campus →</span></div>';
            dropdown.classList.remove('hidden');
            return;
        }

        dropdown.innerHTML = campuses.map(function(c) {
            return '<div onclick="selectCampus(\'' + jsAttr(c.id) + '\', \'' + jsAttr(c.name) + '\', \'' + jsAttr(c.city || '') + '\')" class="p-3 hover:bg-zinc-800/80 cursor-pointer flex items-center justify-between transition-colors group">' +
                '<div>' +
                    '<h5 class="text-xs font-bold text-white group-hover:text-amber-400 transition-colors">' + escapeHtml(c.name) + '</h5>' +
                    '<p class="text-[10px] text-zinc-400 font-mono-tag">' + escapeHtml(c.city + (c.state ? ', ' + c.state : '')) + '</p>' +
                '</div>' +
                '<span class="text-[9px] text-amber-500 font-mono-tag font-bold opacity-0 group-hover:opacity-100 transition-opacity">SELECT +</span>' +
            '</div>';
        }).join('');
        dropdown.classList.remove('hidden');
    } catch(e) {
        console.error('Campus search error:', e);
    }
};

window.selectCampus = function(id, name, city) {
    if (!state.onboardingSession) {
        state.onboardingSession = {};
    }
    state.onboardingSession.campusId = id;
    state.onboardingSession.campusName = name;
    if (city) {
        state.onboardingSession.city = city;
        var cityInput = document.getElementById('onboardCityInput');
        if (cityInput) cityInput.value = city;
    }

    var nameDisplay = document.getElementById('selectedCampusNameDisplay');
    var cityDisplay = document.getElementById('selectedCampusCityDisplay');
    var searchInput = document.getElementById('onboardCampusSearchInput');
    var dropdown = document.getElementById('onboardCampusDropdown');

    if (nameDisplay) nameDisplay.textContent = name;
    if (cityDisplay) cityDisplay.textContent = city || 'Campus';
    if (searchInput) searchInput.value = name;
    if (dropdown) dropdown.classList.add('hidden');

    showToast('Campus Selected: ' + name + ' 🎓');
};

window.quickSelectCity = function(cityName) {
    var input = document.getElementById('onboardCityInput');
    if (input) input.value = cityName;
    if (state.onboardingSession) {
        state.onboardingSession.city = cityName;
    }
    showToast('City set to: ' + cityName + ' 📍');
};

// Campus Request Modal
window.openCampusRequestModal = function() {
    var modal = document.getElementById('campusRequestModal');
    if (modal) modal.style.display = 'flex';
};

window.closeCampusRequestModal = function() {
    var modal = document.getElementById('campusRequestModal');
    if (modal) modal.style.display = 'none';
};

window.submitCampusRequest = async function() {
    var nameInput = document.getElementById('requestCampusName');
    var cityInput = document.getElementById('requestCampusCity');
    var emailInput = document.getElementById('final-email');

    var campusName = nameInput ? nameInput.value.trim() : '';
    var city = cityInput ? cityInput.value.trim() : '';
    var email = emailInput ? emailInput.value.trim() : '';

    if (!campusName || !city) {
        showToast('Please enter both campus name and city');
        return;
    }

    try {
        var res = await apiRequest('/api/campuses/request', {
            method: 'POST',
            body: JSON.stringify({
                campus_name: campusName,
                city: city,
                email: email
            })
        });

        closeCampusRequestModal();
        selectCampus('camp_req_temp', campusName, city);
        showToast('Campus requested! Temporarily applied to your profile ✓');
    } catch(e) {
        showToast('Campus request submitted for review ✓');
        closeCampusRequestModal();
    }
};

window.selectedInterests = [];
window.selectedPlaces = [];

window.toggleChip = function(btn, chipId) {
    if (!btn) return;
    btn.classList.toggle('selected');
    if (btn.classList.contains('selected')) {
        btn.style.background = 'rgba(245, 158, 11, 0.12)';
        btn.style.borderColor = 'rgba(245, 158, 11, 0.5)';
        btn.style.color = '#f59e0b';
        if (chipId && chipId.startsWith('interest_')) {
            if (!window.selectedInterests.includes(chipId)) window.selectedInterests.push(chipId);
        } else if (chipId) {
            if (!window.selectedPlaces.includes(chipId)) window.selectedPlaces.push(chipId);
        }
    } else {
        btn.style.background = '';
        btn.style.borderColor = '';
        btn.style.color = '';
        if (chipId && chipId.startsWith('interest_')) {
            window.selectedInterests = window.selectedInterests.filter(function(x) { return x !== chipId; });
        } else if (chipId) {
            window.selectedPlaces = window.selectedPlaces.filter(function(x) { return x !== chipId; });
        }
    }
};

window.setCity = function(cityName) {
    var input = document.getElementById('cityInput');
    if (input) input.value = cityName;
    if (!state.onboardingSession) state.onboardingSession = {};
    state.onboardingSession.city = cityName;
    showToast('City set to: ' + cityName + ' 📍');
};

window.handleCampusSearch = function(query) {
    var results = document.getElementById('campusResults');
    var addBox = document.getElementById('customCampusAddBox');
    if (!results) return;

    var rawQuery = (query || '').trim();
    var lowerQuery = rawQuery.toLowerCase();

    if (!rawQuery) {
        results.classList.add('hidden');
        if (addBox) addBox.innerHTML = '';
        return;
    }

    if (addBox) {
        var isWork = state.onboardingSession && state.onboardingSession.vibe === 'work';
        var entityType = isWork ? 'Workspace' : 'Campus';
        var safeQDisplay = escapeHtml(rawQuery);
        var safeQAttr = jsAttr(rawQuery);
        addBox.innerHTML = `
            <div onclick="selectCampus('custom_added', '${safeQAttr}', 'Custom Added')" class="p-3 hover:bg-zinc-900 border-t border-amber-500/20 cursor-pointer font-sans bg-amber-500/5">
                <p class="text-xs font-bold text-amber-500">✨ + Add "${safeQDisplay}"</p>
                <p class="text-[9px] text-zinc-400 mono font-mono-tag">Set as your ${entityType}</p>
            </div>
        `;
    }

    results.classList.remove('hidden');
};

window.selectCampus = function(id, name, loc) {
    if (!state.onboardingSession) state.onboardingSession = {};
    state.onboardingSession.campusId = id;
    state.onboardingSession.campusName = name;
    state.onboardingSession.campusLoc = loc;

    var inputContainer = document.getElementById('campusInputContainer');
    var selectedCard = document.getElementById('selectedCampusCard');
    var nameEl = document.getElementById('selectedCampusName');
    var locEl = document.getElementById('selectedCampusLoc');
    var results = document.getElementById('campusResults');

    if (nameEl) nameEl.textContent = name;
    if (locEl) locEl.textContent = loc;
    if (inputContainer) inputContainer.classList.add('hidden');
    if (selectedCard) selectedCard.classList.remove('hidden');
    if (results) results.classList.add('hidden');

    showToast('Selected: ' + name + ' 🎓');
};

window.resetCampusSelection = function() {
    var inputContainer = document.getElementById('campusInputContainer');
    var selectedCard = document.getElementById('selectedCampusCard');
    var searchInput = document.getElementById('campusSearchInput');

    if (selectedCard) selectedCard.classList.add('hidden');
    if (inputContainer) inputContainer.classList.remove('hidden');
    if (searchInput) {
        searchInput.value = '';
        searchInput.focus();
    }
    if (state.onboardingSession) {
        state.onboardingSession.campusId = null;
        state.onboardingSession.campusName = null;
    }
};


window.setWorldVibe = function(vibe) {
    if (!state.onboardingSession) state.onboardingSession = {};
    state.onboardingSession.vibe = vibe;

    var btnCampus = document.getElementById('vibeToggleCampus');
    var btnWork = document.getElementById('vibeToggleWork');
    var label = document.getElementById('lblCampusOrWork');
    var input = document.getElementById('campusSearchInput');
    var skipBtn = document.getElementById('skipCampusBtn');

    if (vibe === 'campus') {
        btnCampus.classList.add('selected');
        btnCampus.style.background = 'rgba(245, 158, 11, 0.12)';
        btnCampus.style.borderColor = 'rgba(245, 158, 11, 0.4)';
        btnCampus.style.color = '#f59e0b';
        btnCampus.style.fontWeight = '700';

        btnWork.classList.remove('selected');
        btnWork.style.background = '';
        btnWork.style.borderColor = '';
        btnWork.style.color = '#d4d4d8';
        btnWork.style.fontWeight = '500';

        if (label) label.textContent = 'CAMPUS / UNIVERSITY';
        if (input) input.placeholder = 'Search university or college (optional)...';
        if (skipBtn) skipBtn.textContent = 'Skip campus';
    } else {
        btnWork.classList.add('selected');
        btnWork.style.background = 'rgba(245, 158, 11, 0.12)';
        btnWork.style.borderColor = 'rgba(245, 158, 11, 0.4)';
        btnWork.style.color = '#f59e0b';
        btnWork.style.fontWeight = '700';

        btnCampus.classList.remove('selected');
        btnCampus.style.background = '';
        btnCampus.style.borderColor = '';
        btnCampus.style.color = '#d4d4d8';
        btnCampus.style.fontWeight = '500';

        if (label) label.textContent = 'WORKSPACE / TECH PARK';
        if (input) input.placeholder = 'Enter office, coworking or tech park...';
        if (skipBtn) skipBtn.textContent = 'Skip workspace';
    }
};

window.skipCampus = function() {
    if (!state.onboardingSession) state.onboardingSession = {};
    state.onboardingSession.campusId = 'none';
    state.onboardingSession.campusName = 'Independent Creator / City';
    showToast('Campus step skipped');
    var cityInput = document.getElementById('cityInput');
    if (cityInput) cityInput.focus();
};

window.persistWorldContext = function() {
    var cityInput = document.getElementById('cityInput');
    var cityVal = cityInput ? cityInput.value.trim() : '';

    if (!state.onboardingSession) state.onboardingSession = {};
    if (cityVal) state.onboardingSession.city = cityVal;

    goToOnboardingReview();
};

// Review Screen Rendering & Editorial Step
window.goToOnboardingReview = async function() {
    var cityInput = document.getElementById('onboardCityInput');
    var cityVal = cityInput ? cityInput.value.trim() : '';

    if (!state.onboardingSession) {
        state.onboardingSession = {};
    }
    if (cityVal) {
        state.onboardingSession.city = cityVal;
    }

    if (state.onboardingSession.id) {
        try {
            await apiRequest('/api/onboarding/update-step', {
                method: 'POST',
                body: JSON.stringify({
                    session_id: state.onboardingSession.id,
                    step: 3,
                    campus_id: state.onboardingSession.campusId || '',
                    campus_name: state.onboardingSession.campusName || '',
                    city: state.onboardingSession.city || ''
                })
            });
        } catch(e) {}
    }

    renderOnboardingReview();
    switchScreen('review');
};

function renderOnboardingReview() {
    var nameInput = document.getElementById('final-name');
    var emailInput = document.getElementById('final-email');
    var usernameInput = document.getElementById('final-username');

    var nameVal = (nameInput && nameInput.value.trim()) || (state.onboardingSession && state.onboardingSession.profile && state.onboardingSession.profile.name) || '';
    var emailVal = (emailInput && emailInput.value.trim()) || (state.onboardingSession && state.onboardingSession.profile && state.onboardingSession.profile.email) || '';
    var handleVal = (usernameInput && usernameInput.value.trim().replace('@', '')) || (state.onboardingSession && state.onboardingSession.handle) || '';
    var campusVal = (state.onboardingSession && state.onboardingSession.campusName && state.onboardingSession.campusId !== 'none') ? state.onboardingSession.campusName.trim() : '';
    var cityVal = (state.onboardingSession && state.onboardingSession.city) ? state.onboardingSession.city.trim() : '';
    if (!cityVal) {
        var cInp = document.getElementById('cityInput');
        if (cInp && cInp.value.trim()) cityVal = cInp.value.trim();
    }

    var rName = document.getElementById('summaryName') || document.getElementById('reviewNameDisplay');
    var rHandle = document.getElementById('summaryHandle') || document.getElementById('reviewHandleDisplay');
    var rEmail = document.getElementById('reviewEmailDisplay');
    var rCampus = document.getElementById('summaryCampusText') || document.getElementById('reviewCampusDisplay');
    var rCity = document.getElementById('summaryCityText') || document.getElementById('reviewCityDisplay');
    var rAvatarBox = document.getElementById('summaryAvatar') || document.getElementById('reviewAvatarBox');
    var rInterests = document.getElementById('summaryInterestsText');

    if (rName) rName.textContent = nameVal || 'Not added';
    if (rHandle) {
        if (handleVal) {
            rHandle.textContent = '@' + handleVal;
            rHandle.classList.remove('hidden');
        } else {
            rHandle.classList.add('hidden');
        }
    }
    if (rEmail) rEmail.textContent = emailVal;
        var rCampusLabel = document.getElementById('summaryCampusLabel');
    var isWork = state.onboardingSession && state.onboardingSession.vibe === 'work';

    if (rCampusLabel) {
        rCampusLabel.textContent = isWork ? 'WORKSPACE' : 'CAMPUS';
    }

    if (rCampus) {
        if (campusVal && campusVal !== 'Independent Creator / City') {
            rCampus.textContent = campusVal;
        } else {
            rCampus.textContent = isWork ? 'Remote / Freelancer' : 'Independent Explorer';
        }
    }
    if (rCity) rCity.textContent = cityVal || 'Not added';

    if (rInterests) {
        var interestMap = {
            'interest_photo': 'Photography',
            'interest_music': 'Music',
            'interest_coding': 'Coding',
            'interest_sports': 'Sports',
            'interest_startups': 'Startups',
            'interest_art': 'Art'
        };
        var selectedList = (window.selectedInterests || []).map(function(id) {
            return interestMap[id] || id.replace('interest_', '');
        }).filter(Boolean);
        rInterests.textContent = selectedList.length > 0 ? selectedList.join(' · ') : 'Not added';
    }

    if (rAvatarBox) {
        rAvatarBox.replaceChildren();
        if (state.onboardAvatarData) {
            var img = document.createElement('img');
            img.src = state.onboardAvatarData;
            img.className = 'w-full h-full object-cover';
            img.alt = nameVal ? (nameVal + "'s profile photo") : 'Profile photo';
            img.onerror = function() {
                rAvatarBox.replaceChildren();
                rAvatarBox.textContent = nameVal ? nameVal.charAt(0).toUpperCase() : '—';
            };
            rAvatarBox.appendChild(img);
        } else if (nameVal) {
            rAvatarBox.textContent = nameVal.charAt(0).toUpperCase();
        } else {
            rAvatarBox.textContent = '—';
        }
    }
}

window.navigateBack = function() {
    switchScreen('world');
};

window.editIdentity = function() {
    switchScreen('identity');
};

window.editWorld = function() {
    switchScreen('world');
};

window.completeOnboarding = function() {
    return window.submitFinalOnboarding();
};

window.loadOnboardingSummary = renderOnboardingReview;

window.editOnboardingStep = function(step) {
    if (step === 1) {
        switchScreen('identity');
    } else if (step === 2) {
        switchScreen('world');
    }
};

// Final Activation: Atomic Account Creation
window.submitFinalOnboarding = async function() {
    var btn = document.getElementById('finalJoinKandidBtn');
    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<span class="animate-pulse">Activating Kindid Account...</span>';
    }

    var nameInput = document.getElementById('final-name');
    var emailInput = document.getElementById('final-email');
    var usernameInput = document.getElementById('final-username');
    var passwordInput = document.getElementById('final-password');

    var nameVal = (nameInput && nameInput.value.trim()) || 'Kindid Member';
    var emailVal = (emailInput && emailInput.value.trim()) || '';
    var userVal = (usernameInput && usernameInput.value.trim().replace('@', '')) || 'user';
    var passVal = (passwordInput && passwordInput.value.trim()) || '';
    var campusVal = (state.onboardingSession && state.onboardingSession.campusName && state.onboardingSession.campusId !== 'none') ? state.onboardingSession.campusName.trim() : '';
    var campusIdVal = (state.onboardingSession && state.onboardingSession.campusId && state.onboardingSession.campusId !== 'none') ? state.onboardingSession.campusId : '';
    var cityVal = (state.onboardingSession && state.onboardingSession.city) || '';
    var avatarVal = state.onboardAvatarData || '';

    try {
        var res;
        // If we have an active onboarding session from Google Identity
        if (state.onboardingSession && state.onboardingSession.id) {
            res = await apiRequest('/api/onboarding/complete', {
                method: 'POST',
                body: JSON.stringify({
                    session_id: state.onboardingSession.id,
                    name: nameVal,
                    handle: userVal,
                    campus_name: campusVal,
                    campus_id: campusIdVal,
                    city: cityVal,
                    password: passVal,
                    avatar_url: avatarVal
                })
            });
        } else {
            // Direct registration fallback
            res = await apiRequest('/api/register', {
                method: 'POST',
                body: JSON.stringify({
                    name: nameVal,
                    email: emailVal,
                    handle: userVal,
                    campus: campusVal,
                    location_city: cityVal,
                    password: passVal,
                    avatar_url: avatarVal
                })
            });
        }

        if (res && res.success && res.token && res.user) {
            if (window.KandidObservability && typeof window.KandidObservability.captureEvent === 'function') {
                var durationMs = state._onboardingStartTime ? (Date.now() - state._onboardingStartTime) : 0;
                window.KandidObservability.captureEvent('onboarding_completed', {
                    duration_ms: durationMs
                });
            }
            var _prevOnbUid = (state && state.currentUser && state.currentUser.id) ? String(state.currentUser.id).trim() : '';
            var _nextOnbUid = (res.user && res.user.id) ? String(res.user.id).trim() : '';
            if (!_prevOnbUid || _prevOnbUid !== _nextOnbUid) {
                if (typeof _resetFeedSessionState === 'function') _resetFeedSessionState();
                else if (typeof _clearFeedLocalCaches === 'function') _clearFeedLocalCaches();
            } else if (typeof _invalidateFeedSessionRequests === 'function') {
                _invalidateFeedSessionRequests();
            }
            localStorage.setItem('kandid_token', res.token);
            localStorage.setItem('kandid_onboarded', 'true');
            localStorage.setItem('kandid_user', JSON.stringify(res.user));
            localStorage.setItem('kandid_new_account_' + res.user.id, 'true');
            if (res.user && res.user.id) {
                localStorage.setItem('kandid_active_uid', res.user.id);
            }
            state.token = res.token;
            state.currentUser = res.user;

            var obFlow = document.getElementById('onboardingFlow');
            if (obFlow) obFlow.style.display = 'none';

            showToast('Welcome to Kindid, @' + res.user.handle + '! 📷 Your world is active.');

            switchScreenView('feed');
            if (typeof _prepareFeedTabForAuthTransition === 'function') {
                _prepareFeedTabForAuthTransition();
            }
            await loadFeedMoments('foryou');
            await loadCampusScreen();
            await loadYouScreen();
            await loadNotifications();
            await loadChatConversations();
            if (typeof checkIncomingInviteUrl === 'function') {
                checkIncomingInviteUrl();
            }
        } else {
            showToast('Activation error: ' + (res ? (res.error || res.message) : 'Please try again'));
            if (btn) {
                btn.disabled = false;
                btn.innerHTML = 'Join Kindid →';
            }
        }
    } catch(e) {
        console.error('Final onboarding error:', e);
        showToast('Error during activation. Please try again.');
        if (btn) {
            btn.disabled = false;
            btn.innerHTML = 'Join Kindid →';
        }
    }
};

window.copyInviteLink = function() {
    var usernameInput = document.getElementById('final-username');
    var handle = (state.currentUser && state.currentUser.handle) ? state.currentUser.handle : (usernameInput ? usernameInput.value.trim().replace('@', '') : 'you');
    var link = 'https://kindid.in/invite/@' + (handle || 'you');

    if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(link).then(function() {
            showToast('Invite link copied to clipboard 📋');
        }).catch(function() {
            showToast('Link: ' + link);
        });
    } else {
        showToast('Link: ' + link);
    }
};

async function checkOnboarding() {
    var token = (typeof _getActiveAuthTokenValue === 'function')
        ? _getActiveAuthTokenValue()
        : (typeof getStoredAuthToken === 'function' ? getStoredAuthToken() : '');
    var obFlow = document.getElementById('onboardingFlow');

    if (!token) {
        if (state._bootAuthAttempt && typeof _settleBootAuthAttempt === 'function') {
            _settleBootAuthAttempt(state._bootAuthAttempt, {
                status: 'anonymous',
                attemptId: state._bootAuthAttempt.attemptId,
                reason: 'no_token'
            });
            state._bootAuthAttempt = null;
        }
        try {
            localStorage.removeItem('kandid_active_uid');
            localStorage.removeItem('kandid_user');
        } catch(e) {}
        state.token = null;
        state.currentUser = null;
        if (state._activeFeedSessionOwnerKey !== 'anon') {
            state._activeFeedSessionOwnerKey = 'anon';
            if (typeof _resetFeedSessionState === 'function') _resetFeedSessionState();
            else if (typeof _clearFeedLocalCaches === 'function') _clearFeedLocalCaches();
        } else {
            if (typeof _clearFeedLocalCaches === 'function') _clearFeedLocalCaches();
        }
        if (obFlow) {
            obFlow.style.display = 'flex';
            switchScreen('entry');
        }
        return;
    }

    state.token = token;
    if (obFlow) obFlow.style.display = 'none';

    var attempt = state._bootAuthAttempt;
    if (
        attempt &&
        !attempt.claimedByOnboarding &&
        typeof _isBootAuthAttemptCurrent === 'function' &&
        _isBootAuthAttemptCurrent(attempt)
    ) {
        attempt.claimedByOnboarding = true;
    } else if (state._activeFeedSessionOwnerKey === 'auth_pending' && typeof _createBootAuthAttempt === 'function') {
        attempt = _createBootAuthAttempt('retry');
        if (attempt) attempt.claimedByOnboarding = true;
        if (typeof _nextScopedChannelGen === 'function') _nextScopedChannelGen('scoped', 'youScreen');
    } else {
        attempt = null;
    }

    var onbEpoch = typeof _getFeedSessionEpoch === 'function' ? _getFeedSessionEpoch() : 0;
    var onbToken = token;
    var onbGen = (state._checkOnboardingSeq = (state._checkOnboardingSeq || 0) + 1);
    var onbAttemptId = attempt ? attempt.attemptId : 0;

    try {
        var res = await apiRequest('/api/auth/me');
        if (attempt && typeof _isBootAuthAttemptCurrent === 'function' && !_isBootAuthAttemptCurrent(attempt)) return;
        if (!attempt && state._checkOnboardingSeq !== onbGen) return;
        if (typeof _getFeedSessionEpoch === 'function' && _getFeedSessionEpoch() !== onbEpoch) return;
        if (typeof _getActiveAuthTokenValue === 'function' && _getActiveAuthTokenValue() !== onbToken) return;

        if (res && res.user) {
            var _nextMeUid = (res.user && res.user.id !== undefined && res.user.id !== null) ? String(res.user.id).trim() : '';
            if (!_nextMeUid) {
                if (attempt && typeof _settleBootAuthAttempt === 'function') {
                    _settleBootAuthAttempt(attempt, { status: 'unresolved', attemptId: onbAttemptId, reason: 'missing_uid' });
                }
                return;
            }
            var wasPending = (state._activeFeedSessionOwnerKey === 'auth_pending');
            if (typeof _syncFeedSessionOwner === 'function') {
                _syncFeedSessionOwner(_nextMeUid, typeof _hasActiveAuthToken === 'function' ? _hasActiveAuthToken() : true, {
                    allowAuthPendingPromotion: wasPending,
                    expectedAuthToken: onbToken
                });
            }
            state.currentUser = res.user;
            try {
                localStorage.setItem('kandid_user', JSON.stringify(res.user));
                localStorage.setItem('kandid_active_uid', res.user.id);
            } catch(e) {}
            if (attempt && typeof _settleBootAuthAttempt === 'function') {
                _settleBootAuthAttempt(attempt, { status: 'authenticated', attemptId: onbAttemptId, uid: _nextMeUid });
            }
            if (wasPending && state._bootListenerWaitCompleted && typeof _runAuthenticatedBootFollowOn === 'function') {
                _runAuthenticatedBootFollowOn({ reloadYouScreen: true });
            }
        } else if (typeof _isExplicitHttpAuthRejection === 'function' ? _isExplicitHttpAuthRejection(res) : (!res || (!res.user && !res._network && !res._timeout))) {
            try {
                localStorage.removeItem('kindid_jwt_token');
                localStorage.removeItem('kandid_jwt_token');
                localStorage.removeItem('kandid_token');
                localStorage.removeItem('kandid_user');
                localStorage.removeItem('kandid_active_uid');
            } catch(e) {}
            state.token = null;
            state.currentUser = null;
            state._activeFeedSessionOwnerKey = 'anon';
            if (attempt && typeof _settleBootAuthAttempt === 'function') {
                _settleBootAuthAttempt(attempt, { status: 'anonymous', attemptId: onbAttemptId, reason: 'unauthenticated' });
            }
            if (typeof _resetFeedSessionState === 'function') _resetFeedSessionState();
            else if (typeof _clearFeedLocalCaches === 'function') _clearFeedLocalCaches();
            if (obFlow) {
                obFlow.style.display = 'flex';
                switchScreen('entry');
            }
        } else {
            if (attempt && typeof _settleBootAuthAttempt === 'function') {
                _settleBootAuthAttempt(attempt, { status: 'unresolved', attemptId: onbAttemptId, reason: 'transient_error' });
            }
        }
    } catch(e) {
        console.error('Auth check failed', e);
        if (attempt && typeof _isBootAuthAttemptCurrent === 'function' && _isBootAuthAttemptCurrent(attempt) && typeof _settleBootAuthAttempt === 'function') {
            _settleBootAuthAttempt(attempt, { status: 'unresolved', attemptId: onbAttemptId, reason: 'exception' });
        }
    } finally {
        if (attempt && typeof _isBootAuthAttemptCurrent === 'function' && _isBootAuthAttemptCurrent(attempt) && typeof _settleBootAuthAttempt === 'function') {
            _settleBootAuthAttempt(attempt, { status: 'unresolved', attemptId: onbAttemptId, reason: 'aborted' });
        }
    }
}

window.submitUserLogin = async function() {
    var identifierInput = document.getElementById('loginIdentifier');
    var passwordInput = document.getElementById('loginPassword');
    var errBox = document.getElementById('loginErrorBox');
    var errText = document.getElementById('loginErrorText');

    if (errBox) errBox.classList.add('hidden');

    var identifier = identifierInput ? identifierInput.value.trim().replace(/^@+/, '') : '';
    var password = passwordInput ? passwordInput.value.trim() : '';

    if (!identifier) {
        showToast('Please enter your username or email');
        if (identifierInput) identifierInput.focus();
        return;
    }
    if (!password) {
        showToast('Please enter your password');
        if (passwordInput) passwordInput.focus();
        return;
    }

    showToast('Logging in...');

    try {
        var res = await apiRequest('/api/auth/login', {
            method: 'POST',
            body: JSON.stringify({ identifier: identifier, password: password })
        });

        if (res && res.success && res.token) {
            var _prevLoginUid = (state && state.currentUser && state.currentUser.id) ? String(state.currentUser.id).trim() : '';
            var _nextLoginUid = (res.user && res.user.id) ? String(res.user.id).trim() : '';
            if (!_prevLoginUid || _prevLoginUid !== _nextLoginUid) {
                if (typeof _resetFeedSessionState === 'function') _resetFeedSessionState();
                else if (typeof _clearFeedLocalCaches === 'function') _clearFeedLocalCaches();
            } else if (typeof _invalidateFeedSessionRequests === 'function') {
                _invalidateFeedSessionRequests();
            }
            localStorage.setItem('kandid_token', res.token);
            localStorage.setItem('kandid_onboarded', 'true');
            localStorage.setItem('kandid_user', JSON.stringify(res.user));
            if (res.user && res.user.id) {
                localStorage.setItem('kandid_active_uid', res.user.id);
            }
            state.token = res.token;
            state.currentUser = res.user;
            if (window.KandidObservability) {
                window.KandidObservability.captureEvent('login_success', { method: 'password' });
            }
            showToast('Welcome back, ' + (res.user.name || res.user.username || 'User') + '! 🎉');

            var obFlow = document.getElementById('onboardingFlow');
            if (obFlow) obFlow.style.display = 'none';

            switchScreenView('feed');
            if (typeof _prepareFeedTabForAuthTransition === 'function') {
                _prepareFeedTabForAuthTransition();
            }
            await loadFeedMoments('foryou');
            await loadCampusScreen();
            await loadYouScreen();
            await loadNotifications();
            await loadChatConversations();
            if (typeof checkIncomingInviteUrl === 'function') {
                checkIncomingInviteUrl();
            }
        } else {
            var errMsg = (res && res.error) ? res.error : 'Invalid username or password.';
            if (window.KandidObservability) {
                var errCat = (res && res._status === 429) ? 'rate_limited' : 'invalid_credentials';
                window.KandidObservability.captureEvent('login_failed', { method: 'password', error_category: errCat });
            }
            if (errBox && errText) {
                if (errMsg.indexOf('Forgot password') !== -1) {
                    errText.innerHTML = escapeHtml(errMsg).replace(
                        /(&#039;|')Forgot password\?(&#039;|')/g,
                        "<button type='button' onclick='openResetPasswordModal()' class='text-amber-400 font-bold underline cursor-pointer bg-transparent border-0 p-0 inline'>Forgot password?</button>"
                    );
                } else {
                    errText.textContent = errMsg;
                }
                errBox.classList.remove('hidden');
            } else {
                showToast(errMsg);
            }
        }
    } catch (e) {
        console.error("Login error", e);
        showToast('Network error during login. Please try again.');
    }
};

window.openResetPasswordModal = function() {
    var modal = document.getElementById('resetPasswordModal');
    var stage1 = document.getElementById('resetPasswordStage1');
    var stage2 = document.getElementById('resetPasswordStage2');
    var loginId = document.getElementById('loginIdentifier');
    var resetId = document.getElementById('resetIdentifier');
    var otpInput = document.getElementById('resetOtpCode');
    var newPwInput = document.getElementById('resetNewPassword');

    if (stage1) stage1.style.display = 'block';
    if (stage2) stage2.style.display = 'none';
    if (otpInput) otpInput.value = '';
    if (newPwInput) newPwInput.value = '';

    if (loginId && resetId && loginId.value.trim()) {
        resetId.value = loginId.value.trim();
    }
    if (modal) {
        modal.style.setProperty('display', 'flex', 'important');
        modal.classList.remove('hidden');
    }
    if (resetId) {
        setTimeout(function() {
            try { resetId.focus(); } catch(e) {}
        }, 50);
    }
};

window.closeResetPasswordModal = function() {
    var modal = document.getElementById('resetPasswordModal');
    if (modal) modal.style.setProperty('display', 'none', 'important');
};

window.resetPasswordGoBack = function() {
    var stage1 = document.getElementById('resetPasswordStage1');
    var stage2 = document.getElementById('resetPasswordStage2');
    if (stage1) stage1.style.display = 'block';
    if (stage2) stage2.style.display = 'none';
};

window.requestResetPasswordOtp = async function() {
    var idInput = document.getElementById('resetIdentifier');
    var btn = document.getElementById('resetSendOtpBtn');
    var identifier = idInput ? idInput.value.trim() : '';

    if (!identifier) {
        showToast('Please enter your username or registered email');
        if (idInput) idInput.focus();
        return;
    }

    if (btn) {
        btn.disabled = true;
        btn.innerHTML = '<span class="animate-pulse">SENDING OTP CODE...</span>';
    }

    try {
        var res = await apiRequest('/api/auth/forgot-password', {
            method: 'POST',
            body: JSON.stringify({ identifier: identifier })
        });

        if (res && res.success) {
            var stage1 = document.getElementById('resetPasswordStage1');
            var stage2 = document.getElementById('resetPasswordStage2');
            var hint = document.getElementById('resetOtpHint');
            var otpInput = document.getElementById('resetOtpCode');

            if (hint && res.masked_email) {
                hint.textContent = 'Check ' + res.masked_email + ' for your verification code.';
            }
            if (stage1) stage1.style.display = 'none';
            if (stage2) stage2.style.display = 'block';
            if (otpInput) otpInput.focus();

            showToast('Check your email for the verification code ✉️');
        } else {
            showToast(res && res.error ? res.error : 'Unable to send verification code. Please try again.');
        }
    } catch(e) {
        showToast('Unable to send verification code. Please try again.');
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = 'SEND VERIFICATION CODE →';
        }
    }
};

window.submitResetPassword = async function() {
    var idInput = document.getElementById('resetIdentifier');
    var otpInput = document.getElementById('resetOtpCode');
    var passInput = document.getElementById('resetNewPassword');

    var identifier = idInput ? idInput.value.trim() : '';
    var otp = otpInput ? otpInput.value.trim() : '';
    var newPassword = passInput ? passInput.value.trim() : '';

    if (!identifier) {
        showToast('Please enter your username or email');
        resetPasswordGoBack();
        return;
    }
    if (!otp || otp.length < 4) {
        showToast('Please enter the 6-digit verification code');
        if (otpInput) otpInput.focus();
        return;
    }
    if (!newPassword || newPassword.length < 4) {
        showToast('Password must be at least 4 characters long');
        if (passInput) passInput.focus();
        return;
    }

    showToast('Verifying code & updating password...');
    var res = await apiRequest('/api/auth/reset-password', {
        method: 'POST',
        body: JSON.stringify({ identifier: identifier, otp: otp, new_password: newPassword })
    });

    if (res && res.success && res.token) {
        var _prevResetUid = (state && state.currentUser && state.currentUser.id) ? String(state.currentUser.id).trim() : '';
        var _nextResetUid = (res.user && res.user.id) ? String(res.user.id).trim() : '';
        if (!_prevResetUid || _prevResetUid !== _nextResetUid) {
            if (typeof _resetFeedSessionState === 'function') _resetFeedSessionState();
            else if (typeof _clearFeedLocalCaches === 'function') _clearFeedLocalCaches();
        } else if (typeof _invalidateFeedSessionRequests === 'function') {
            _invalidateFeedSessionRequests();
        }
        localStorage.setItem('kandid_token', res.token);
        localStorage.setItem('kandid_onboarded', 'true');
        localStorage.setItem('kandid_user', JSON.stringify(res.user));
        if (res.user && res.user.id) {
            localStorage.setItem('kandid_active_uid', res.user.id);
        }
        state.token = res.token;
        state.currentUser = res.user;

        closeResetPasswordModal();
        showToast('Password updated! Welcome, ' + res.user.name + ' 🎉');

        var obFlow = document.getElementById('onboardingFlow');
        if (obFlow) obFlow.style.display = 'none';

        switchScreenView('feed');
        if (typeof _prepareFeedTabForAuthTransition === 'function') {
            _prepareFeedTabForAuthTransition();
        }
        await loadFeedMoments('foryou');
        await loadCampusScreen();
        await loadYouScreen();
        await loadNotifications();
        await loadChatConversations();
    } else {
        showToast(res && res.error ? res.error : 'Could not reset password.');
    }
};

// =====================================================================
// EXCLUSIVE FOUNDER WELCOME MODAL (FIRST LOGIN ONLY)
// =====================================================================
function checkAndShowFounderModal() {
    var seen = localStorage.getItem('kandid_founder_note_seen');
    var token = getStoredAuthToken();
    var onboarded = localStorage.getItem('kandid_onboarded');

    if (token && onboarded && !seen) {
        var modal = document.getElementById('founderWelcomeModal');
        if (modal) {
            modal.style.display = 'flex';
        }
    }
}
window.checkAndShowFounderModal = checkAndShowFounderModal;

function dismissFounderModal() {
    localStorage.setItem('kandid_founder_note_seen', 'true');
    var modal = document.getElementById('founderWelcomeModal');
    if (modal) {
        modal.style.opacity = '0';
        setTimeout(function() {
            modal.style.display = 'none';
            modal.style.opacity = '1';
        }, 250);
    }
    showToast("Let's keep it real! Welcome to Kindid. 🚀");
}
window.dismissFounderModal = dismissFounderModal;

document.addEventListener('DOMContentLoaded', async function() {
    var forgotBtn = document.getElementById('forgotPasswordBtn');
    if (forgotBtn) {
        forgotBtn.addEventListener('click', function(e) {
            e.preventDefault();
            e.stopPropagation();
            openResetPasswordModal();
        });
    }

    await checkOnboarding();
    checkAndShowFounderModal();
    if (typeof checkIncomingInviteUrl === 'function') {
        checkIncomingInviteUrl();
    }
    if (state.activeScreen === 'feed' && typeof handleNewUserFeedEntry === 'function') {
        handleNewUserFeedEntry();
    }
});


// =====================================================================
// CHAT NEW MESSAGE & PEOPLE DISCOVERY
// =====================================================================
var chatNewDebounceTimer = null;

function handleChatNewSearch(event) {
  var q = (event.target.value || '').trim();
  if (chatNewDebounceTimer) clearTimeout(chatNewDebounceTimer);
  chatNewDebounceTimer = setTimeout(function() {
    if (q.length > 0) {
      searchPeopleForChat(q);
    } else {
      loadChatNewSuggestions();
    }
  }, 250);
}
window.handleChatNewSearch = handleChatNewSearch;

async function loadChatNewSuggestions() {
  var container = document.getElementById('chatNewSearchResults');
  if (!container) return;

  container.innerHTML = '<div class="text-center py-4 text-xs text-zinc-500 font-mono-tag">Loading campus peers...</div>';

  var data = await apiRequest('/api/search?type=people&q=');
  if (data && data.success && Array.isArray(data.people)) {
    renderChatNewUserList(data.people, container, 'CAMPUS CONNECTIONS');
  } else {
    container.innerHTML = '<div class="text-center py-6 text-xs text-zinc-500 font-mono-tag">Type a name above to find campus peers.</div>';
  }
}
window.loadChatNewSuggestions = loadChatNewSuggestions;

async function searchPeopleForChat(query) {
  var container = document.getElementById('chatNewSearchResults');
  if (!container) return;

  container.innerHTML = '<div class="text-center py-4 text-xs text-zinc-500 font-mono-tag animate-pulse">SEARCHING PEERS...</div>';

  var data = await apiRequest('/api/search?type=people&q=' + encodeURIComponent(query));
  if (data && data.success && Array.isArray(data.people)) {
    if (data.people.length === 0) {
      container.innerHTML = '<div class="text-center py-6 text-xs text-zinc-500 font-mono-tag">No members found matching "' + escapeHtml(query) + '"</div>';
    } else {
      renderChatNewUserList(data.people, container, 'SEARCH RESULTS (' + data.people.length + ')');
    }
  }
}

function renderChatNewUserList(users, container, title) {
  container.innerHTML = '';

  var header = document.createElement('span');
  header.className = 'text-[9px] text-zinc-500 font-mono-tag tracking-widest uppercase px-1 font-bold block mb-2';
  header.textContent = title;
  container.appendChild(header);

  var currentUser = state.currentUser || JSON.parse(localStorage.getItem('kandid_user') || 'null');

  users.forEach(function(u) {
    // Skip self
    if (currentUser && currentUser.id === u.id) return;

    var item = document.createElement('div');
    item.className = 'bg-zinc-950 border border-zinc-800/80 rounded-2xl p-3 flex items-center justify-between shadow-md cursor-pointer hover:bg-zinc-900/50 transition-all';

    var avatarMarkup = buildAvatarMarkup({ url: u.avatar_url, letter: u.avatar_letter, name: u.name });
    var name = escapeHtml(u.name || 'Kindid Member');
    var handle = escapeHtml(u.handle || 'user');
    var campus = escapeHtml(u.campus || 'North City University');

    item.innerHTML =
      '<div class="flex items-center gap-3">' +
        '<div class="w-11 h-11 rounded-full bg-zinc-900 overflow-hidden border border-zinc-800 flex-shrink-0 flex items-center justify-center">' +
          avatarMarkup +
        '</div>' +
        '<div>' +
          '<h3 class="text-xs font-bold text-white">' + name + '</h3>' +
          '<p class="text-[10px] text-zinc-500 font-mono-tag">@' + handle + ' · ' + campus + '</p>' +
        '</div>' +
      '</div>' +
      '<button class="chat-start-btn px-3 py-1.5 bg-zinc-900 hover:bg-amber-500 hover:text-black border border-zinc-800 text-zinc-300 font-mono-tag text-[10px] font-bold rounded-xl transition cursor-pointer active:scale-95 flex items-center gap-1 flex-shrink-0">' +
        '<span>💬</span> <span>CHAT</span>' +
      '</button>';

    var chatBtn = item.querySelector('.chat-start-btn');
    if (chatBtn) {
      chatBtn.addEventListener('click', function(e) {
        e.stopPropagation();
        openChatThread(u.id, name, '@' + handle, avatarSrc);
      });
    }

    item.addEventListener('click', function() {
      openUserProfile(u.id, u);
    });

    container.appendChild(item);
  });
}

// =====================================================================
// SAFETY: BLOCK & REPORT ACTIONS
// =====================================================================
async function submitReportUser() {
  var targetId = state.activeChatUser || 'u_maya';
  var res = await apiRequest('/api/user/report', {
    method: 'POST',
    body: JSON.stringify({
      targetId: targetId,
      reason: 'Inappropriate content / Community guidelines',
      details: 'Reported via mobile in-app flow'
    })
  });

  if (res && res.success) {
    if (window.KandidObservability && typeof window.KandidObservability.captureEvent === 'function') {
      window.KandidObservability.captureEvent('report_submitted', {
        target_type: 'user',
        reason_category: 'guidelines'
      });
    }
    showToast('Report submitted. Thank you for keeping Kindid safe 🛡️');
  }
  switchScreenView('report-confirm');
}
window.submitReportUser = submitReportUser;

async function submitBlockUser() {
  var targetId = state.activeChatUser || 'u_alex';
  var res = await apiRequest('/api/user/block', {
    method: 'POST',
    body: JSON.stringify({
      targetId: targetId
    })
  });

  if (res && res.success) {
    if (window.KandidObservability && typeof window.KandidObservability.captureEvent === 'function') {
      window.KandidObservability.captureEvent('block_action', {
        action: 'block'
      });
    }
    showToast('User blocked successfully');
    await loadChatConversations();
  }
  switchScreenView('block-confirm');
}
window.submitBlockUser = submitBlockUser;

// =====================================================================
// BLOCK LIST: PERSISTED BLOCKED PEOPLE (MANAGE BLOCKED PEOPLE SCREEN)
// =====================================================================
async function loadBlockList() {
  var container = document.getElementById('blockListContainer');
  if (!container) return;

  container.innerHTML = '<div class="text-center py-12 text-xs text-zinc-500 font-mono-tag animate-pulse">Loading blocked people...</div>';

  var res = await apiRequest('/api/user/blocked');
  var blocked = (res && res.success && Array.isArray(res.blocked)) ? res.blocked : [];

  if (!res || !res.success) {
    container.innerHTML = '<div class="text-center py-12 text-xs text-zinc-500 font-mono-tag">Could not load your block list. Please try again.</div>';
    return;
  }

  if (blocked.length === 0) {
    container.innerHTML = '<div class="text-center py-12 text-xs text-zinc-500 font-mono-tag">You haven\u2019t blocked anyone. Blocked people will appear here.</div>';
    return;
  }

  container.innerHTML = '';
  blocked.forEach(function(u) {
    var row = document.createElement('div');
    row.className = 'flex items-center justify-between p-3.5 rounded-2xl bg-zinc-950 border border-zinc-800/80';
    var avatarLetter = (u.name || u.handle || 'U').charAt(0).toUpperCase();
    var avatarHtml = u.avatar_url
      ? '<img src="' + escapeHtml(u.avatar_url) + '" class="w-10 h-10 rounded-full object-cover" alt="">'
      : '<div class="w-10 h-10 rounded-full bg-zinc-800 flex items-center justify-center text-amber-400 font-bold text-xs">' + escapeHtml(avatarLetter) + '</div>';
    row.innerHTML =
      '<div class="flex items-center gap-3 min-w-0">' +
        avatarHtml +
        '<div class="min-w-0">' +
          '<p class="text-xs font-bold text-white truncate">' + escapeHtml(u.name || u.handle || 'User') + '</p>' +
          '<p class="text-[10px] text-zinc-500 font-mono-tag truncate">@' + escapeHtml(u.handle || '') + '</p>' +
        '</div>' +
      '</div>' +
      '<button class="px-3.5 py-1.5 bg-zinc-900 hover:bg-zinc-800 border border-zinc-700 text-amber-400 font-bold text-[10px] rounded-full tracking-wider uppercase cursor-pointer flex-shrink-0" onclick="unblockUser(\'' + jsAttr(u.id) + '\')">UNBLOCK</button>';
    container.appendChild(row);
  });
}
window.loadBlockList = loadBlockList;

async function unblockUser(userId) {
  if (!userId) return;
  var res = await apiRequest('/api/community/unblock', {
    method: 'POST',
    body: JSON.stringify({ target_id: userId })
  });
  if (res && res.success) {
    showToast('User unblocked');
    loadBlockList();
  } else {
    showToast('Could not unblock: ' + (res && res.error ? res.error : 'Network error'));
  }
}
window.unblockUser = unblockUser;


// =====================================================================
// MEMORIES / PERSONAL ARCHIVE LOADER (10/10 REFINED JOURNAL ENGINE)
// =====================================================================
var activeMemoriesMonth = 'ALL';
var memoriesSearchQuery = '';

async function loadMemoriesScreen() {
  var container = document.getElementById('memoriesListContainer');
  if (!container) return;

  container.innerHTML = '<div class="text-center py-12 text-xs text-zinc-500 font-mono-tag animate-pulse">Loading memories...</div>';

  var data = await apiRequest('/api/me/memories');
  var moments = (data && (data.memories || data.moments)) || [];
  state.myMemories = moments;

  // Update contextual dimensions: MOMENTS · PLACES · COMMUNITIES (No Streak, No Gamification)
  var momentsVal = document.getElementById('memoriesMomentsVal');
  var placesVal = document.getElementById('memoriesPlacesVal');
  var communitiesVal = document.getElementById('memoriesCommunitiesVal');

  var placesSet = new Set();
  var commsSet = new Set();
  moments.forEach(function(m) {
    var loc = m.campus || m.locationCity || m.location_city;
    if (loc && loc.trim()) placesSet.add(loc.trim().toUpperCase());
    var cid = m.primary_community_id || m.community_id;
    if (cid) commsSet.add(cid);
  });

  if (momentsVal) momentsVal.textContent = (data && data.momentsCount !== undefined) ? data.momentsCount : moments.length;
  if (placesVal) placesVal.textContent = (data && data.placesCount !== undefined) ? data.placesCount : placesSet.size;
  if (communitiesVal) communitiesVal.textContent = (data && data.communitiesCount !== undefined) ? data.communitiesCount : commsSet.size;

  // Build dynamic timeline tabs
  updateMemoriesMonthTabs(moments);

  // Render feed
  renderMemoriesFeed();
}
window.loadMemoriesScreen = loadMemoriesScreen;

function updateMemoriesMonthTabs(moments) {
  var tabsContainer = document.getElementById('memoriesMonthFilterTabs');
  if (!tabsContainer) return;

  var monthsMap = {};
  moments.forEach(function(m) {
    var d = m.created_at || m.createdAt;
    if (d && d.length >= 7) {
      monthsMap[d.substring(0, 7)] = true;
    }
  });

  var keys = Object.keys(monthsMap).sort().reverse();
  if (keys.length === 0) {
    keys = ['2026-09', '2026-08'];
  }

  var monthNames = {
    '01': 'JAN', '02': 'FEB', '03': 'MAR', '04': 'APR',
    '05': 'MAY', '06': 'JUN', '07': 'JUL', '08': 'AUG',
    '09': 'SEP', '10': 'OCT', '11': 'NOV', '12': 'DEC'
  };

  var html = '<button type="button" class="px-2.5 py-1 ' + (activeMemoriesMonth === 'ALL' ? 'bg-amber-500 text-black font-bold' : 'bg-zinc-900/80 text-zinc-400 hover:text-white border border-zinc-800') + ' rounded-lg flex-shrink-0 cursor-pointer mem-filter-btn" data-month="ALL" onclick="filterMemoriesByMonth(\'ALL\')">ALL MEMORIES</button>';

  keys.forEach(function(k) {
    var parts = k.split('-');
    var label = (monthNames[parts[1]] || parts[1]) + ' ' + parts[0];
    var isActive = (activeMemoriesMonth === k);
    html += '<button type="button" class="px-2.5 py-1 ' + (isActive ? 'bg-amber-500 text-black font-bold' : 'bg-zinc-900/80 text-zinc-400 hover:text-white border border-zinc-800') + ' rounded-lg flex-shrink-0 cursor-pointer mem-filter-btn" data-month="' + k + '" onclick="filterMemoriesByMonth(\'' + k + '\')">' + label + '</button>';
  });

  tabsContainer.innerHTML = html;
}
window.updateMemoriesMonthTabs = updateMemoriesMonthTabs;

function filterMemoriesByMonth(monthYear) {
  activeMemoriesMonth = monthYear;
  document.querySelectorAll('.mem-filter-btn').forEach(function(btn) {
    if (btn.dataset.month === monthYear) {
      btn.className = 'px-2.5 py-1 bg-amber-500 text-black rounded-lg font-bold flex-shrink-0 cursor-pointer mem-filter-btn';
    } else {
      btn.className = 'px-2.5 py-1 bg-zinc-900/80 text-zinc-400 hover:text-white rounded-lg border border-zinc-800 flex-shrink-0 cursor-pointer mem-filter-btn';
    }
  });
  renderMemoriesFeed();
}
window.filterMemoriesByMonth = filterMemoriesByMonth;

function handleMemoriesSearch(val) {
  memoriesSearchQuery = (val || '').trim();
  renderMemoriesFeed();
}
window.handleMemoriesSearch = handleMemoriesSearch;

function renderMemoriesFeed() {
  var container = document.getElementById('memoriesListContainer');
  if (!container) return;

  var moments = state.myMemories || [];

  // Filter by Month
  if (activeMemoriesMonth !== 'ALL') {
    moments = moments.filter(function(m) {
      var d = m.created_at || m.createdAt || '';
      return d.startsWith(activeMemoriesMonth);
    });
  }

  // Filter by Search Query
  if (memoriesSearchQuery) {
    var q = memoriesSearchQuery.toLowerCase();
    moments = moments.filter(function(m) {
      var cap = (m.caption || '').toLowerCase();
      var loc = (m.locationCity || m.campus || m.location_city || '').toLowerCase();
      var time = (m.timeAgo || '').toLowerCase();
      return cap.includes(q) || loc.includes(q) || time.includes(q);
    });
  }

  container.innerHTML = '';

  if (moments.length === 0) {
    container.innerHTML =
      '<div class="bg-zinc-950/60 border border-zinc-800/60 rounded-2xl p-10 text-center space-y-4 my-6">' +
        '<div class="w-10 h-10 rounded-full bg-zinc-900 border border-zinc-800 flex items-center justify-center text-zinc-400 mx-auto text-sm">' +
          '<svg class="w-4 h-4 text-zinc-500" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.5" d="M12 6v6m0 0v6m0-6h6m-6 0H6"></path></svg>' +
        '</div>' +
        '<div class="space-y-1">' +
          '<h3 class="text-xs font-bold text-white tracking-[0.15em] uppercase font-mono-tag">NOTHING HERE YET</h3>' +
          '<p class="text-xs text-zinc-400 leading-relaxed max-w-[240px] mx-auto font-normal">Moments from this part of your life will appear here.</p>' +
        '</div>' +
        '<div class="pt-2">' +
          '<button type="button" class="text-[11px] font-mono-tag text-amber-500 hover:text-amber-400 transition font-medium tracking-wider cursor-pointer" onclick="openCameraStudio()">' +
            'OPEN CAMERA →' +
          '</button>' +
        '</div>' +
      '</div>';
    return;
  }

  moments.forEach(function(m) {
    var card = document.createElement('article');
    card.className = 'bg-zinc-950/80 border border-zinc-800/80 rounded-2xl p-3.5 flex flex-col gap-3 shadow-xl transition';

    var mainImg = m.mainImg || m.main_img || m.mediaUrl || '';
    var pipImg = m.pipImg || m.pip_img || '';
    var location = escapeHtml(m.locationCity || m.campus || m.location_city || 'CAMPUS');
    var caption = escapeHtml(m.caption || '');
    var timeStr = m.timeAgo || (typeof formatTimeAgo === 'function' ? formatTimeAgo(m.created_at || '') : 'RECENT');
    var perspectivesCount = m.perspective_count || (m.cluster_id ? 3 : 1);

    var cardHtml =
      '<div class="moment-thumb-trigger w-full aspect-[4/5] bg-black rounded-xl relative overflow-hidden border border-zinc-800 shadow-inner cursor-pointer">' +
        '<img src="' + escapeHtml(mainImg) + '" class="w-full h-full object-cover" alt="Memory moment" loading="lazy">';

    if (pipImg) {
      cardHtml +=
        '<div class="absolute top-3 left-3 w-20 h-28 rounded-lg overflow-hidden border-2 border-white/20 shadow-2xl bg-black">' +
          '<img src="' + escapeHtml(pipImg) + '" class="w-full h-full object-cover" alt="Front perspective" loading="lazy">' +
        '</div>';
    }

    if (perspectivesCount > 1) {
      cardHtml +=
        '<div class="absolute bottom-3 right-3 px-2.5 py-1 bg-black/75 backdrop-blur-md rounded-md border border-zinc-700/60 flex items-center gap-1.5 text-[9px] text-zinc-300 font-mono-tag">' +
          '<span class="w-1.5 h-1.5 rounded-full bg-amber-400"></span>' +
          '<span>' + perspectivesCount + ' PERSPECTIVES</span>' +
        '</div>';
    }

    cardHtml +=
      '</div>' +
      '<div class="space-y-1 px-0.5">' +
        '<div class="flex justify-between items-center text-[10px] text-zinc-400 font-mono-tag">' +
          '<span class="font-bold text-white tracking-wide">' + location.toUpperCase() + '</span>' +
          '<span class="text-zinc-500">' + timeStr + '</span>' +
        '</div>';

    if (caption) {
      cardHtml += '<p class="text-xs text-zinc-300 font-normal leading-relaxed">"' + caption + '"</p>';
    }

    cardHtml += '</div>';

    card.innerHTML = cardHtml;
    var thumbTrigger = card.querySelector('.moment-thumb-trigger');
    if (thumbTrigger) {
      thumbTrigger.addEventListener('click', function() {
        openMomentDetail(m);
      });
    }
    container.appendChild(card);
  });
}
window.renderMemoriesFeed = renderMemoriesFeed;
window.renderMemoriesFeedGrouped = renderMemoriesFeed;

// =====================================================================
// SETTINGS & DATA EXPORT MODULE (INTERACTIVE & PERSISTENT)
// =====================================================================
var defaultSettings = {
  moment_reminders: true,
  messages: true,
  community_activity: true,
  sound: true,
  haptics: true,
  data_saver: false,
  camera_access: true,
  ambient_audio: true,
  high_quality_media: false,
  reduced_motion: false,
  chat_retention: true
};

function getSettingValue(key) {
  var stored = localStorage.getItem('kandid_setting_' + key);
  if (stored !== null) return stored === 'true';
  return defaultSettings[key] !== undefined ? defaultSettings[key] : true;
}

function updateSettingSwitchUI(key) {
  var isEnabled = getSettingValue(key);
  var track = document.getElementById('toggleTrack_' + key);
  var thumb = document.getElementById('toggleThumb_' + key);
  if (track && thumb) {
    if (isEnabled) {
      track.className = 'w-10 h-6 bg-amber-500 rounded-full relative cursor-pointer p-0.5 transition-colors shadow-sm';
      thumb.className = 'w-5 h-5 bg-black rounded-full transition-transform transform translate-x-4 shadow';
    } else {
      track.className = 'w-10 h-6 bg-zinc-800 rounded-full relative cursor-pointer p-0.5 transition-colors';
      thumb.className = 'w-5 h-5 bg-zinc-500 rounded-full transition-transform transform translate-x-0 shadow';
    }
  }
}

function toggleSetting(key) {
  var cur = getSettingValue(key);
  var next = !cur;
  localStorage.setItem('kandid_setting_' + key, next.toString());
  updateSettingSwitchUI(key);
  if (key === 'chat_retention') {
    var subtextEl = document.getElementById('settingsChatRetentionSubtext');
    if (subtextEl) {
      subtextEl.textContent = next ? '30-day recovery window for deleted messages' : '0-day recovery (messages permanently deleted immediately)';
    }
    showToast(next ? 'Deleted messages retention: 30 DAYS (ON)' : 'Deleted messages retention: 0 DAYS (OFF)');
    return;
  }
  var label = key.replace(/_/g, ' ').toUpperCase();
  showToast(label + ': ' + (next ? 'ENABLED ✓' : 'DISABLED ✕'));
}
window.toggleSetting = toggleSetting;

function openAboutKandidModal() {
  if (typeof openLegalModal === 'function') {
    openLegalModal('about');
  } else {
    showToast('Kindid 2.0 — Authentic Social without Vanity');
  }
}
window.openAboutKandidModal = openAboutKandidModal;

function openCommunityGuidelinesModal() {
  if (typeof openLegalModal === 'function') {
    openLegalModal('guidelines');
  } else {
    showToast('Kindid Community Guidelines: Keep it real, respect privacy.');
  }
}
window.openCommunityGuidelinesModal = openCommunityGuidelinesModal;

function openHiddenContentModal() {
  showToast('No hidden content. Your feed is clean ✨');
}
window.openHiddenContentModal = openHiddenContentModal;

// ===================================================================
// PHASE 18: PROFESSIONAL IDENTITY, COMMUNITY ROLES & CREATOR DASHBOARD
// ===================================================================

function renderSettingsCreatorSection(user) {
  var u = user || state.currentUser;
  var isCreator = false;
  if (u) {
    if (u.is_creator === 1 || u.is_creator === true || u.is_creator === '1') {
      isCreator = true;
    } else if (['admin', 'founder', 'creator'].includes(u.role)) {
      isCreator = true;
    }
  }

  var becomeRow = document.getElementById('settingsBecomeCreatorRow');
  var dashRow = document.getElementById('settingsCreatorDashboardRow');
  var createRow = document.getElementById('settingsCreateCommunityRow');

  if (isCreator) {
    if (becomeRow) becomeRow.style.display = 'none';
    if (dashRow) dashRow.style.display = 'flex';
    if (createRow) createRow.style.display = 'flex';
  } else {
    if (becomeRow) becomeRow.style.display = 'flex';
    if (dashRow) dashRow.style.display = 'none';
    if (createRow) createRow.style.display = 'none';
  }
}
window.renderSettingsCreatorSection = renderSettingsCreatorSection;

function openCreatorOnboardingModal() {
  var modal = document.getElementById('creatorOnboardingModal');
  if (modal) modal.style.display = 'flex';
}
window.openCreatorOnboardingModal = openCreatorOnboardingModal;

function closeCreatorOnboardingModal() {
  var modal = document.getElementById('creatorOnboardingModal');
  if (modal) modal.style.display = 'none';
}
window.closeCreatorOnboardingModal = closeCreatorOnboardingModal;

async function submitCreatorActivation() {
  var btn = document.getElementById('btnActivateCreator');
  var origText = btn ? btn.innerHTML : '';
  if (btn) {
    btn.disabled = true;
    btn.innerHTML = '<span>ACTIVATING...</span>';
  }

  try {
    var res = await apiRequest('/api/creator/activate', {
      method: 'POST',
      body: JSON.stringify({})
    });

    if (res && (res.success || res.status === 'already_active' || res.status === 'activated')) {
      if (state.currentUser) {
        state.currentUser.is_creator = 1;
        state.currentUser.creator_activated_at = res.creator_activated_at || new Date().toISOString();
      }
      try {
        var stored = localStorage.getItem('kandid_user');
        if (stored) {
          var parsed = JSON.parse(stored);
          parsed.is_creator = 1;
          localStorage.setItem('kandid_user', JSON.stringify(parsed));
        }
      } catch (e) {}

      closeCreatorOnboardingModal();
      renderSettingsCreatorSection(state.currentUser);
      if (typeof playTactileFeedback === 'function') playTactileFeedback('xp');
      showToast("You're now a Community Creator! ✦");

      setTimeout(function() {
        openCreatorDashboardModal();
      }, 300);
    } else {
      showToast(res && res.error ? res.error : 'Failed to activate creator profile');
    }
  } catch (err) {
    console.error('Creator activation error:', err);
    showToast('Network error activating creator profile');
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.innerHTML = origText;
    }
  }
}
window.submitCreatorActivation = submitCreatorActivation;

async function openCreatorDashboardModal() {
  var modal = document.getElementById('creatorDashboardModal');
  if (modal) modal.style.display = 'flex';

  var spacesCountEl = document.getElementById('creatorDashSpacesCount');
  var membersCountEl = document.getElementById('creatorDashDropsCount');       // repurposed: TOTAL MEMBERS
  var momentsCountEl = document.getElementById('creatorDashAttendeesCount');   // repurposed: MOMENTS SHARED
  var pulseCountEl   = document.getElementById('creatorDashCheckinsCount');    // repurposed: LIVE PULSE
  var commsListEl    = document.getElementById('creatorDashCommunitiesList');

  try {
    var res = await apiRequest('/api/creator/dashboard');
    if (!res || !res.success) {
      if (res && res.error === 'CREATOR_REQUIRED') {
        closeCreatorDashboardModal();
        openCreatorOnboardingModal();
        showToast('Please activate Community Creator profile first.');
        return;
      }
      showToast(res && res.error ? res.error : 'Could not load Creator Dashboard');
      return;
    }

    var ov = res.overview || {};

    if (spacesCountEl) spacesCountEl.textContent = ov.spaces_managed || 0;
    if (membersCountEl) membersCountEl.textContent = ov.total_members || 0;
    if (momentsCountEl) momentsCountEl.textContent = ov.total_moments || 0;
    if (pulseCountEl)   pulseCountEl.textContent   = ov.live_pulse_count || 0;

    // Communities / Spaces
    if (commsListEl) {
      var spaces = res.spaces || [];
      if (spaces.length > 0) {
        commsListEl.innerHTML = spaces.map(function(s) {
          var role = (s.role || s.user_role || 'CREATOR').toUpperCase();
          var roleBadgeClass = role === 'OWNER' ? 'text-amber-400 bg-amber-500/10 border-amber-500/30' : 'text-cyan-400 bg-cyan-500/10 border-cyan-500/30';
          return '<div class="p-3 rounded-2xl bg-zinc-950 border border-white/[.06] flex items-center justify-between text-xs">' +
            '<div class="flex items-center gap-2.5 min-w-0">' +
              '<span class="text-base flex-shrink-0">' + (s.icon || '📍') + '</span>' +
              '<div class="min-w-0">' +
                '<span class="text-white font-bold block truncate">' + escapeHtml(s.name) + '</span>' +
                '<span class="text-[9px] font-mono-tag text-zinc-500 block truncate">' + (s.members_count || 1) + ' members · ' + escapeHtml(s.city || 'Campus') + '</span>' +
              '</div>' +
            '</div>' +
            '<div class="flex items-center gap-2 flex-shrink-0">' +
              '<span class="text-[9px] font-mono-tag font-bold px-2 py-0.5 rounded border ' + roleBadgeClass + '">' + escapeHtml(role) + '</span>' +
              '<button onclick="closeCreatorDashboardModal(); openCampusPage(\'' + jsAttr(s.name) + '\')" class="text-[10px] font-mono-tag font-bold text-amber-400 hover:text-amber-300 p-1">OPEN ›</button>' +
            '</div>' +
          '</div>';
        }).join('');
      } else {
        commsListEl.innerHTML = '<div class="p-3 text-center text-xs text-zinc-500 font-mono-tag rounded-xl bg-zinc-950/60 border border-white/[.04]">No spaces created yet. Tap + New Space to begin.</div>';
      }
    }
  } catch (err) {
    console.error('Creator dashboard fetch error:', err);
    showToast('Failed to load creator dashboard data');
  }
}
window.openCreatorDashboardModal = openCreatorDashboardModal;

function closeCreatorDashboardModal() {
  var modal = document.getElementById('creatorDashboardModal');
  if (modal) modal.style.display = 'none';
}
window.closeCreatorDashboardModal = closeCreatorDashboardModal;

async function loadSettingsScreen() {
  var data = await apiRequest('/api/me');
  if (data && data.user) {
    var u = data.user;
    if (state.currentUser) {
      state.currentUser.is_creator = u.is_creator;
      state.currentUser.creator_activated_at = u.creator_activated_at;
      if (u.profile_visibility) state.currentUser.profile_visibility = u.profile_visibility;
      if (u.connections_from) state.currentUser.connections_from = u.connections_from;
    }
    var privLabel = document.getElementById('settingsProfilePrivacyLabel');
    if (privLabel) {
      var isPriv = (u.profile_visibility === 'private');
      privLabel.textContent = isPriv ? 'PRIVATE' : 'PUBLIC';
    }
    var userEl = document.getElementById('settingsUsername');
    if (userEl) userEl.textContent = '@' + (u.handle || u.username || 'user');

    // Populate email
    var emailEl = document.getElementById('settingsEmail');
    var emailVerEl = document.getElementById('settingsEmailVerified');
    if (emailEl) {
      var email = u.email || (state.currentUser && state.currentUser.email) || '';
      emailEl.textContent = email ? email : '—';
    }
    if (emailVerEl) {
      var isVerified = u.email_verified || (state.currentUser && state.currentUser.email_verified);
      if (isVerified) {
        emailVerEl.textContent = 'VERIFIED ✓';
        emailVerEl.className = 'text-[9px] text-emerald-400 font-mono-tag font-bold';
      } else {
        emailVerEl.textContent = 'UNVERIFIED';
        emailVerEl.className = 'text-[9px] text-zinc-500 font-mono-tag font-bold';
      }
    }
  }

  // Sync all toggle switches
  var settingKeys = ['moment_reminders', 'messages', 'community_activity', 'sound', 'haptics', 'camera_access', 'ambient_audio', 'high_quality_media', 'reduced_motion', 'chat_retention'];
  settingKeys.forEach(function(k) {
    updateSettingSwitchUI(k);
  });
  var retentionVal = getSettingValue('chat_retention');
  var subtextEl = document.getElementById('settingsChatRetentionSubtext');
  if (subtextEl) {
    subtextEl.textContent = retentionVal ? '30-day recovery window for deleted messages' : '0-day recovery (messages permanently deleted immediately)';
  }
}
window.loadSettingsScreen = loadSettingsScreen;

async function downloadUserData() {
  showToast('Preparing your JSON archive...');
  var res = await apiRequest('/api/settings/export-data');
  if (res && res.success) {
    var blob = new Blob([JSON.stringify(res.export, null, 2)], { type: 'application/json' });
    var url = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = url;
    a.download = 'kandid_archive_' + (state.currentUser ? state.currentUser.handle : 'user') + '.json';
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    showToast('Archive downloaded successfully 💾');
  }
}
window.downloadUserData = downloadUserData;

function logoutUser() {
  if (typeof handleNewUserFeedExit === 'function') {
    handleNewUserFeedExit();
  }
  if (typeof closeChatPhotoViewer === 'function') {
    closeChatPhotoViewer();
  }
  if (typeof ChatPhotoCache !== 'undefined') {
    ChatPhotoCache.incrementEpoch();
    ChatPhotoCache.clearAll(true);
  }
  var historyContainer = document.getElementById('chatMessageHistoryV2');
  if (historyContainer) {
    var imgs = historyContainer.querySelectorAll('img');
    imgs.forEach(function(img) {
      img.removeAttribute('src');
      img.removeAttribute('data-blob-url');
      img.removeAttribute('data-media-url');
    });
    historyContainer.innerHTML = '';
  }
  localStorage.removeItem('kindid_jwt_token');
  localStorage.removeItem('kandid_jwt_token');
  localStorage.removeItem('kandid_token');
  localStorage.removeItem('kandid_onboarded');
  localStorage.removeItem('kandid_user');
  localStorage.removeItem('kandid_active_uid');
  if (typeof _clearAllChatConversationCaches === 'function') {
    _clearAllChatConversationCaches();
  } else {
    localStorage.removeItem('kandid_cached_chat_conversations');
  }
  clearChatCachesForUser();
  if (typeof _resetCommunityRoomForLogout === 'function') {
    _resetCommunityRoomForLogout();
  }
  state.chatPendingSends = {};
  state.chatLastReadReceipt = null;
  state.chatReadInFlight = null;
  state.token = null;
  state.currentUser = null;
  state._activeFeedSessionOwnerKey = 'anon';
  if (typeof _resetFeedSessionState === 'function') {
    _resetFeedSessionState();
  } else if (typeof _clearFeedLocalCaches === 'function') {
    _clearFeedLocalCaches();
  }
  var feedStreamEl = typeof document !== 'undefined' && document ? document.getElementById('feedStreamContainer') : null;
  if (feedStreamEl) feedStreamEl.innerHTML = '';
  var nearbyStreamEl = typeof document !== 'undefined' && document ? document.getElementById('nearbyMomentsContainer') : null;
  if (nearbyStreamEl) nearbyStreamEl.innerHTML = '';
  if (typeof _resetPublishGeoState === 'function') {
    _resetPublishGeoState();
  } else {
    state.currentGeoCoords = null;
  }
  state._nearbyPagination = null;
  if (typeof _nearbyGeoFixCache !== 'undefined' && _nearbyGeoFixCache) {
    _nearbyGeoFixCache = { lat: null, lon: null, accuracy: 0, at: 0 };
  }
  if (typeof window !== 'undefined' && window._kandidNav && typeof window._kandidNav.resetForLogout === 'function') {
    window._kandidNav.resetForLogout();
  }
  showToast('Logged out successfully. Redirecting...');
  setTimeout(function() {
    window.location.reload();
  }, 600);
}
window.logoutUser = logoutUser;

// =====================================================================
// SHARED MOMENT CHAT REPLY
// =====================================================================
async function sendSharedMomentReply() {
  var input = document.getElementById('chatComposerSharedInput');
  if (!input) return;
  var text = input.value.trim();
  if (!text || !state.activeChatUser) return;
  input.value = '';

  var res = await apiRequest('/api/chat/send', {
    method: 'POST',
    body: JSON.stringify({
      receiverId: state.activeChatUser,
      content: '💬 Replied to Moment: "' + text + '"'
    })
  });

  if (res && res.success) {
    if (typeof _syncSentChatMessageToInbox === 'function' && res.message) {
      _syncSentChatMessageToInbox(state.activeChatUser, res.message, state.activeChatPartner);
    }
    switchScreenView('chat-conversation');
    await loadChatMessages(state.activeChatUser);
  }
}
window.sendSharedMomentReply = sendSharedMomentReply;


// =====================================================================
// NOTIFICATIONS & CONNECTION REQUESTS MODULE
// =====================================================================
window.openNotificationsDrawer = function() {
  switchScreenView('notifications');
};

var liveNotifTimer = null;

function showLiveNotificationBanner(notif) {
  var banner = document.getElementById('liveNotificationBanner');
  var titleEl = document.getElementById('liveNotifTitle');
  var bodyEl = document.getElementById('liveNotifBody');
  var actionBtn = document.getElementById('liveNotifActionBtn');

  if (!banner || !notif) return;
  state.currentLiveNotif = notif;

  playTactileFeedback('notif');

  if (titleEl) titleEl.textContent = notif.title || 'New Notification';
  if (bodyEl) bodyEl.textContent = notif.body || notif.time_ago || 'Tap to view';
  if (actionBtn) {
    actionBtn.textContent = (notif.type === 'connection_request') ? 'ACCEPT' : 'VIEW';
  }

  banner.style.display = 'flex';

  if (liveNotifTimer) clearTimeout(liveNotifTimer);
  liveNotifTimer = setTimeout(function() {
    dismissLiveNotification();
  }, 7000);
}
window.showLiveNotificationBanner = showLiveNotificationBanner;

function dismissLiveNotification() {
  var banner = document.getElementById('liveNotificationBanner');
  if (banner) banner.style.display = 'none';
  if (liveNotifTimer) clearTimeout(liveNotifTimer);
}
window.dismissLiveNotification = dismissLiveNotification;

function handleLiveNotificationClick() {
  var notif = state.currentLiveNotif;
  dismissLiveNotification();
  if (!notif) {
    switchScreenView('notifications');
    return;
  }
  if (notif.type === 'connection_request' || notif.type === 'connection_accepted') {
    if (notif.sender_id || notif.target_id) {
      openUserProfile(notif.sender_id || notif.target_id);
    } else {
      switchScreenView('notifications');
    }
  } else if (notif.action_screen) {
    switchScreenView(notif.action_screen);
  } else {
    switchScreenView('notifications');
  }
}
window.handleLiveNotificationClick = handleLiveNotificationClick;

// Accept and decline taps are guarded per signed-in account and per requester,
// not per button. The 3s notification poll re-renders this list, so a card that
// starts a POST can be replaced while the POST is still pending. The guards and
// the newest card for each request live here, outside the DOM, so a replacement
// card cannot POST the same request again and a pending request on one account
// cannot disable the same requester's card on another account.
var _acceptInFlightUserIds = {};
var _acceptRequestCards = {};
var _declineInFlightUserIds = {};

function _acceptAccountId() {
  try {
    return String((typeof getActiveUserId === 'function' && getActiveUserId()) || '');
  } catch (e) {
    return '';
  }
}

function _acceptKeyFor(accountId, requesterId) {
  return String(accountId || '') + '|' + String(requesterId);
}

// Drop card references that belong to an account that is no longer signed in.
// The in-flight guards stay: they belong to the account that started the POST
// and still protect it if the user switches back before that POST settles.
function _clearAcceptCardsForOtherAccounts() {
  var prefix = _acceptAccountId() + '|';
  Object.keys(_acceptRequestCards).forEach(function(k) {
    if (k.indexOf(prefix) !== 0) delete _acceptRequestCards[k];
  });
}

function _pruneAcceptCardsForAccount(accountId, keepKeys) {
  var prefix = String(accountId || '') + '|';
  Object.keys(_acceptRequestCards).forEach(function(k) {
    if (k.indexOf(prefix) === 0 && (!keepKeys || !keepKeys[k])) delete _acceptRequestCards[k];
  });
}

function _restoreRequestCard(reqKey, fallbackItem) {
  var liveCard = _acceptRequestCards[reqKey];
  if (!liveCard || !liveCard.isConnected) {
    liveCard = (fallbackItem && fallbackItem.isConnected) ? fallbackItem : null;
  }
  if (!liveCard) return;
  liveCard.style.opacity = '';
  var acceptBtn = liveCard.querySelector('.accept-btn');
  if (acceptBtn) {
    acceptBtn.disabled = false;
    delete acceptBtn.dataset.inFlight;
    acceptBtn.style.opacity = '';
  }
  var declineBtn = liveCard.querySelector('.decline-btn');
  if (declineBtn && !_declineInFlightUserIds[reqKey]) {
    declineBtn.disabled = false;
    if (declineBtn.dataset) delete declineBtn.dataset.inFlight;
    declineBtn.style.opacity = '';
  }
}

async function loadConnectionRequests() {
  var accountId = _acceptAccountId();
  var renderedKeys = {};
  var sec = document.getElementById('notificationsRequestsSection');
  var container = document.getElementById('notificationsRequestsContainer');
  var header = document.getElementById('notificationsRequestsHeader');
  var youBadge = document.getElementById('youRequestsBadge');

  var reqCtx = _beginScopedAsyncRequest({
    bucket: 'scoped',
    channel: 'connectionRequests'
  });

  var res = await apiRequest('/api/friend/requests');
  if (!_isScopedAsyncRequestCurrent(reqCtx)) return;

  if (res && res.success && Array.isArray(res.requests)) {
    var reqs = res.requests;

    // Update YOU page Requests Badge & People Section
    if (typeof updatePendingRequestsUI === 'function') {
      updatePendingRequestsUI(reqs.length, reqs);
    }

    if (!sec || !container) return;

    var reqEmpty = document.getElementById('notificationsRequestsEmpty');
    if (reqs.length === 0) {
      sec.style.display = (state.notifActiveFilter === 'requests') ? 'block' : 'none';
      if (header) header.textContent = '0 waiting';
      if (reqEmpty) reqEmpty.style.display = (state.notifActiveFilter === 'requests') ? 'block' : 'none';
      container.innerHTML = '';
      _pruneAcceptCardsForAccount(accountId, null);
      return;
    }

    if (reqEmpty) reqEmpty.style.display = 'none';
    sec.style.display = (state.notifActiveFilter && state.notifActiveFilter !== 'all' && state.notifActiveFilter !== 'requests') ? 'none' : 'block';
    if (header) header.textContent = 'CONNECTION REQUESTS (' + reqs.length + ')';
    container.innerHTML = '';

    reqs.forEach(function(r) {
      var item = document.createElement('div');
      item.className = 'bg-zinc-950 border border-amber-500/40 rounded-2xl p-3.5 flex items-center justify-between gap-3 shadow-xl transition-all';

      var avatarMarkup = buildAvatarMarkup({ url: r.avatar_url, letter: r.avatar_letter, name: r.name });
      var name = escapeHtml((r.name || 'Kindid Member').toUpperCase());
      var handle = escapeHtml((r.handle || 'user').toUpperCase());
      var timeAgo = escapeHtml(r.time_ago || 'Recently');

      item.innerHTML =
        '<div class="flex items-center gap-3 min-w-0 flex-1 cursor-pointer" onclick="openUserProfile(\'' + r.id + '\')">' +
          '<div class="w-11 h-11 rounded-2xl bg-zinc-900 overflow-hidden border border-zinc-700 flex-shrink-0 flex items-center justify-center">' +
            avatarMarkup +
          '</div>' +
          '<div class="space-y-0.5 min-w-0">' +
            '<h4 class="text-xs font-extrabold text-white uppercase font-mono-tag truncate">' + name + '</h4>' +
            '<p class="text-[10px] text-amber-400 font-mono-tag truncate">@' + handle + '</p>' +
            '<span class="text-[8px] text-zinc-500 font-mono-tag block">' + timeAgo + '</span>' +
          '</div>' +
        '</div>' +
        '<div class="flex items-center gap-1.5 flex-shrink-0">' +
          '<button class="accept-btn px-3 py-1.5 bg-amber-500 hover:bg-amber-400 text-black font-extrabold text-[10px] font-mono-tag rounded-xl shadow-md uppercase active:scale-95 cursor-pointer">ACCEPT</button>' +
          '<button class="decline-btn px-2.5 py-1.5 bg-zinc-900 hover:bg-zinc-800 border border-zinc-700 text-zinc-400 hover:text-white font-extrabold text-[10px] font-mono-tag rounded-xl shadow-sm uppercase active:scale-95 cursor-pointer">✕</button>' +
        '</div>';

      var reqKey = _acceptKeyFor(accountId, r.id);
      _acceptRequestCards[reqKey] = item;
      renderedKeys[reqKey] = true;
      if (_acceptInFlightUserIds[reqKey] || _declineInFlightUserIds[reqKey]) {
        // This request is still pending: keep the new buttons disabled so a
        // repaint cannot start a second POST.
        if (_acceptInFlightUserIds[reqKey]) {
          var pendingBtn = item.querySelector('.accept-btn');
          pendingBtn.disabled = true;
          pendingBtn.dataset.inFlight = '1';
          pendingBtn.style.opacity = '0.6';
        }
        if (_declineInFlightUserIds[reqKey]) item.querySelector('.decline-btn').disabled = true;
        item.style.opacity = '0.5';
      }

      item.querySelector('.accept-btn').addEventListener('click', async function(e) {
        e.stopPropagation();
        var btn = (e && (e.currentTarget || e.target)) || item.querySelector('.accept-btn');
        if (!btn) return;
        if (!btn.dataset) btn.dataset = {};
        // A card painted for a different account must not act under this one.
        if (reqKey.indexOf(_acceptAccountId() + '|') !== 0) return;
        // One POST per account and requester, across card replacements and
        // account switches. The check and the set happen before any await.
        if (_acceptInFlightUserIds[reqKey] || _declineInFlightUserIds[reqKey] || btn.disabled) return;
        var declineBtn = item.querySelector('.decline-btn');
        _acceptInFlightUserIds[reqKey] = true;
        btn.dataset.inFlight = '1';
        btn.disabled = true;
        btn.style.opacity = '0.6';
        if (declineBtn) declineBtn.disabled = true;
        item.style.opacity = '0.5';
        try {
          playTactileFeedback('success');
          showToast('Accepting request from @' + handle + '...');
          var acceptRes = await apiRequest('/api/friend/accept', { method: 'POST', body: { target_user_id: r.id } });
          delete _acceptInFlightUserIds[reqKey];
          // A response for a previous account must not touch this screen.
          if (_acceptAccountId() !== accountId) return;
          if (acceptRes && acceptRes.success) {
            // A refresh may have replaced this card while the POST was in
            // flight; touch it only while it is still the live one.
            if (item.isConnected) item.remove();
            showToast('Connected with @' + handle);
            // Reconcile the list only while the notifications screen is still
            // the live context (the user may have left or logged out).
            if (state.activeScreen === 'notifications') {
              await loadConnectionRequests();
            }
          } else {
            // The card may have been re-rendered while the POST was pending, so
            // restore the newest card for this request instead of the old one.
            _restoreRequestCard(reqKey, item);
            showToast((acceptRes && acceptRes.error) ? acceptRes.error : 'Could not accept request. Please try again.');
          }
        } catch (err) {
          // An unexpected failure must not leave the request disabled.
          _restoreRequestCard(reqKey, item);
          showToast('Could not accept request. Please try again.');
          if (typeof console !== 'undefined' && console.error) console.error('[accept] request failed', err);
        } finally {
          // Every exit path releases the guard, including the throw path.
          delete _acceptInFlightUserIds[reqKey];
        }
      });

      item.querySelector('.decline-btn').addEventListener('click', async function(e) {
        e.stopPropagation();
        var btn = (e && (e.currentTarget || e.target)) || item.querySelector('.decline-btn');
        if (!btn) return;
        if (!btn.dataset) btn.dataset = {};
        // A card painted for a different account must not act under this one.
        if (reqKey.indexOf(_acceptAccountId() + '|') !== 0) return;
        // A request cannot be accepted and declined at the same time.
        if (_acceptInFlightUserIds[reqKey] || _declineInFlightUserIds[reqKey] || btn.disabled) return;
        var acceptBtn = item.querySelector('.accept-btn');
        _declineInFlightUserIds[reqKey] = true;
        btn.dataset.inFlight = '1';
        btn.disabled = true;
        btn.style.opacity = '0.6';
        if (acceptBtn) acceptBtn.disabled = true;
        item.style.opacity = '0.5';
        try {
          // No load-generation guard here: a list refresh that started after
          // this card was painted must not swallow the tap.
          var declineRes = await apiRequest('/api/friend/reject', { method: 'POST', body: { target_user_id: r.id } });
          delete _declineInFlightUserIds[reqKey];
          // A response for a previous account must not touch this screen.
          if (_acceptAccountId() !== accountId) return;
          if (declineRes && declineRes.success) {
            // A refresh may have replaced this card while the POST was in
            // flight; touch it only while it is still the live one.
            if (item.isConnected) item.remove();
            showToast('Request declined.');
            if (state.activeScreen === 'notifications') {
              await loadConnectionRequests();
            }
          } else if (declineRes && (declineRes.code === 'NOT_PENDING' || declineRes.code === 'NO_REQUEST')) {
            // The server no longer has this request, so the card is stale.
            showToast(declineRes.error || 'This request is no longer available.');
            if (state.activeScreen === 'notifications') {
              await loadConnectionRequests();
            } else {
              _restoreRequestCard(reqKey, item);
            }
          } else {
            // The request is still pending: keep the card and say why.
            _restoreRequestCard(reqKey, item);
            showToast((declineRes && declineRes.error) ? declineRes.error : 'Could not decline request. Please try again.');
          }
        } catch (err) {
          _restoreRequestCard(reqKey, item);
          showToast('Could not decline request. Please try again.');
          if (typeof console !== 'undefined' && console.error) console.error('[decline] request failed', err);
        } finally {
          delete _declineInFlightUserIds[reqKey];
          _restoreRequestCard(reqKey, item);
        }
      });

      container.appendChild(item);
    });
    // Forget cards for requests that are no longer in this account's list.
    _pruneAcceptCardsForAccount(accountId, renderedKeys);
  }
}
window.loadConnectionRequests = loadConnectionRequests;

function updatePendingRequestsUI(count, reqs) {
  var c = typeof count === 'number' ? count : (Array.isArray(reqs) ? reqs.length : 0);
  state.pendingRequestsCount = c;

  // 1. Bottom Dock "YOU" Tab Badge
  var dockBadge = document.getElementById('youUnreadBadge');
  if (dockBadge) {
    if (c > 0) {
      dockBadge.textContent = c > 99 ? '99+' : c;
      dockBadge.classList.remove('hidden');
      dockBadge.style.display = 'flex';
    } else {
      dockBadge.classList.add('hidden');
      dockBadge.style.display = 'none';
    }
  }

  // 2. "YOUR WORLD" -> PEOPLE Card Badges
  var peopleBadge = document.getElementById('youPeopleBadge');
  if (peopleBadge) {
    if (c > 0) {
      peopleBadge.textContent = c === 1 ? '1 NEW' : c + ' REQUESTS';
      peopleBadge.style.display = 'inline-flex';
    } else {
      peopleBadge.style.display = 'none';
    }
  }

  var peopleDot = document.getElementById('youPeopleDot');
  if (peopleDot) {
    peopleDot.style.display = c > 0 ? 'block' : 'none';
  }

  var peopleDesc = document.getElementById('youWorldPeopleDesc');
  if (peopleDesc) {
    var cu = (typeof state !== 'undefined' && state) ? state.currentUser : null;
    var connRaw = (cu && cu.connections_count != null) ? Number(cu.connections_count) : 0;
    var connNum = (isFinite(connRaw) && connRaw > 0) ? Math.floor(connRaw) : 0;
    if (c > 0) {
      peopleDesc.textContent = connNum > 0
        ? (connNum + (connNum === 1 ? ' connection' : ' connections') + ' · ' + c + ' pending')
        : (c === 1 ? '1 pending connection request' : c + ' pending connection requests');
      peopleDesc.classList.add('text-amber-400');
      peopleDesc.classList.remove('text-gray-400');
    } else {
      peopleDesc.textContent = connNum > 0
        ? (connNum + (connNum === 1 ? ' connection' : ' connections'))
        : 'People who matter.';
      peopleDesc.classList.remove('text-amber-400');
      peopleDesc.classList.add('text-gray-400');
    }
  }

  // 3. Inline requests list on YOU screen (if reqs provided)
  var inlineBox = document.getElementById('youInlinePendingRequests');
  var inlineList = document.getElementById('youInlinePendingRequestsList');
  if (inlineBox && inlineList) {
    if (Array.isArray(reqs) && reqs.length > 0) {
      inlineBox.style.display = 'block';
      inlineList.innerHTML = '';
      reqs.slice(0, 3).forEach(function(r) {
        var row = document.createElement('div');
        row.className = 'flex items-center justify-between gap-2.5 p-2 rounded-xl bg-black/40 border border-zinc-800/80';
        var avSrc = (r.avatar_url && !r.avatar_url.includes('api.dicebear.com')) ? r.avatar_url : '';
        var name = escapeHtml((r.name || 'Kindid Member').toUpperCase());
        var handle = escapeHtml((r.handle || 'user').toUpperCase());
        row.innerHTML =
          '<div class="flex items-center gap-2.5 min-w-0 flex-1 cursor-pointer" onclick="openUserProfile(\'' + r.id + '\')">' +
            '<div class="w-8 h-8 rounded-full bg-zinc-800 border border-zinc-700 overflow-hidden flex-shrink-0 flex items-center justify-center text-xs text-amber-500 font-bold">' +
              (avSrc ? '<img src="' + escapeHtml(avSrc) + '" class="w-full h-full object-cover">' : escapeHtml((r.name || 'U').charAt(0).toUpperCase())) +
            '</div>' +
            '<div class="min-w-0 leading-tight">' +
              '<div class="text-[11px] font-bold text-white uppercase truncate font-mono-tag">' + name + '</div>' +
              '<div class="text-[9px] text-amber-400 truncate font-mono-tag">@' + handle + '</div>' +
            '</div>' +
          '</div>' +
          '<div class="flex items-center gap-1 shrink-0">' +
            '<button class="px-2.5 py-1 bg-amber-500 hover:bg-amber-400 text-black text-[9px] font-black font-mono-tag rounded-lg cursor-pointer uppercase inline-accept">ACCEPT</button>' +
            '<button class="px-2 py-1 bg-zinc-800 hover:bg-zinc-700 text-zinc-400 text-[9px] font-black font-mono-tag rounded-lg cursor-pointer inline-decline">✕</button>' +
          '</div>';

        row.querySelector('.inline-accept').addEventListener('click', async function(e) {
          e.stopPropagation();
          row.style.opacity = '0.5';
          if (typeof playTactileFeedback === 'function') playTactileFeedback('success');
          showToast('Accepting request...');
          var res = await apiRequest('/api/friend/accept', { method: 'POST', body: { target_user_id: r.id } });
          if (res && res.success) {
            showToast('Connected with @' + handle);
            row.remove();
            if (typeof loadYouScreen === 'function') loadYouScreen();
          }
        });

        row.querySelector('.inline-decline').addEventListener('click', async function(e) {
          e.stopPropagation();
          var btn = (e && (e.currentTarget || e.target)) || row.querySelector('.inline-decline');
          if (!btn || btn.disabled || row.dataset.inFlight) return;
          row.dataset.inFlight = '1';
          btn.disabled = true;
          row.style.opacity = '0.5';
          try {
            var res = await apiRequest('/api/friend/reject', { method: 'POST', body: { target_user_id: r.id } });
            if (res && res.success) {
              if (row.isConnected) row.remove();
              showToast('Request declined.');
              if (typeof loadYouScreen === 'function') loadYouScreen();
            } else if (res && (res.code === 'NOT_PENDING' || res.code === 'NO_REQUEST')) {
              showToast(res.error || 'This request is no longer available.');
              if (typeof loadYouScreen === 'function') loadYouScreen();
            } else {
              showToast((res && res.error) ? res.error : 'Could not decline request. Please try again.');
            }
          } catch (err) {
            showToast('Could not decline request. Please try again.');
          } finally {
            delete row.dataset.inFlight;
            btn.disabled = false;
            row.style.opacity = '';
          }
        });

        inlineList.appendChild(row);
      });
    } else {
      inlineBox.style.display = 'none';
      inlineList.innerHTML = '';
    }
  }
}
window.updatePendingRequestsUI = updatePendingRequestsUI;

function handleYouPeopleCardClick() {
  if (state.pendingRequestsCount && state.pendingRequestsCount > 0) {
    switchScreenView('notifications');
  } else {
    switchScreenView('chat-home');
    if (typeof startNewChatFromConnections === 'function') {
      startNewChatFromConnections();
    }
  }
}
window.handleYouPeopleCardClick = handleYouPeopleCardClick;

async function loadNotifications() {
  await loadConnectionRequests();

  var container = document.getElementById('notificationsListContainer');
  var notifDot = document.getElementById('notifDot');

  var data = await apiRequest('/api/notifications');
  if (data && Array.isArray(data.notifications)) {
    var notifs = data.notifications;
    var unreadCount = data.unreadCount || notifs.filter(function(n) { return n.is_read === 0; }).length;

                  var notifBtn = document.getElementById('notifBtn');
                  var chatNotifBtn = document.getElementById('chatNotifBtn');

                  if (unreadCount > 0) {
                      var sessionKey = 'kandid_notif_seen_' + unreadCount;
                      var isAlreadySeen = sessionStorage.getItem(sessionKey);
                      var btnState = 'has-notifications';

                      if (isAlreadySeen) {
                          btnState = 'passive-notifications';
                      } else {
                          if (!window._notifPulseTimer) {
                              window._notifPulseTimer = setTimeout(function() {
                                  sessionStorage.setItem(sessionKey, 'true');
                                  var n1 = document.getElementById('notifBtn');
                                  if (n1) { n1.classList.remove('has-notifications'); n1.classList.add('passive-notifications'); }
                                  var n2 = document.getElementById('chatNotifBtn');
                                  if (n2) { n2.classList.remove('has-notifications'); n2.classList.add('passive-notifications'); }
                              }, 15000);
                          }
                      }

                      if (notifBtn) {
                          notifBtn.classList.remove('no-notifications', 'has-notifications', 'passive-notifications');
                          notifBtn.classList.add(btnState);
                      }
                      if (chatNotifBtn) {
                          chatNotifBtn.classList.remove('no-notifications', 'has-notifications', 'passive-notifications');
                          chatNotifBtn.classList.add(btnState);
                      }
                  } else {
                      if (window._notifPulseTimer) { clearTimeout(window._notifPulseTimer); window._notifPulseTimer = null; }
                      if (notifBtn) {
                          notifBtn.classList.remove('has-notifications', 'passive-notifications');
                          notifBtn.classList.add('no-notifications');
                      }
                      if (chatNotifBtn) {
                          chatNotifBtn.classList.remove('has-notifications', 'passive-notifications');
                          chatNotifBtn.classList.add('no-notifications');
                      }
                  }

    if (!container) return;
    container.innerHTML = '';

    if (notifs.length === 0) {
      container.innerHTML =
        '<div class="bg-zinc-950 border border-zinc-800/80 rounded-2xl p-8 text-center space-y-2">' +
          '<div class="w-10 h-10 rounded-full bg-zinc-900 border border-zinc-800 flex items-center justify-center text-amber-500 mx-auto text-sm font-mono-tag">🔔</div>' +
          '<h3 class="text-xs font-bold text-white uppercase font-mono-tag">YOU\'RE ALL CAUGHT UP</h3>' +
          '<p class="text-[11px] text-zinc-400">No new alerts right now. Authentic moments will appear here.</p>' +
        '</div>';
      return;
    }

    // Sort newest-first when timestamps exist, then partition into TODAY vs EARLIER
    // using parsed UTC timestamps and strict word-boundary token matching (never naive .includes('h ago')).
    function parseNotifTimestamp(raw) {
      if (typeof raw !== 'string') return NaN;
      var s = raw.trim();
      if (!s) return NaN;
      if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}/.test(s) && s.indexOf('T') === -1) {
        s = s.replace(' ', 'T');
      }
      if (/^\d{4}-\d{2}-\d{2}T/.test(s) && !/[zZ]|[+\-]\d{2}:?\d{2}$/.test(s)) {
        s += 'Z';
      }
      var ms = Date.parse(s);
      return Number.isFinite(ms) ? ms : NaN;
    }

    function isTodayNotification(n, nowMs) {
      var ts = parseNotifTimestamp(n && (n.created_at || n.createdAt));
      if (Number.isFinite(ts)) {
        var ageMs = nowMs - ts;
        if (ageMs < 0) return true;
        var dt = new Date(ts);
        var now = new Date(nowMs);
        var sameLocalDay =
          dt.getFullYear() === now.getFullYear() &&
          dt.getMonth() === now.getMonth() &&
          dt.getDate() === now.getDate();
        return sameLocalDay || ageMs < 24 * 3600 * 1000;
      }
      var tAgo = String((n && (n.time_ago || n.timeAgo)) || '').toLowerCase().trim();
      if (/^(just now|today|recent)$/.test(tAgo)) return true;
      return /\b\d+\s*(?:min|mins|minute|minutes|hr|hrs|hour|hours|m|h)\s+ago\b/.test(tAgo) ||
        /^\d+\s*(?:m|h)$/.test(tAgo);
    }

    var nowMs = Date.now();
    var orderedNotifs = notifs.slice().sort(function(a, b) {
      var ta = parseNotifTimestamp(a && (a.created_at || a.createdAt));
      var tb = parseNotifTimestamp(b && (b.created_at || b.createdAt));
      if (Number.isFinite(ta) && Number.isFinite(tb)) return tb - ta;
      if (Number.isFinite(ta)) return -1;
      if (Number.isFinite(tb)) return 1;
      return 0;
    });

    var todayNotifs = [];
    var earlierNotifs = [];

    orderedNotifs.forEach(function(n) {
      if (isTodayNotification(n, nowMs)) {
        todayNotifs.push(n);
      } else {
        earlierNotifs.push(n);
      }
    });

    function renderNotifItem(n) {
      var item = document.createElement('div');
      var isUnread = (n.is_read === 0);
      var borderHighlight = isUnread ? 'border-l-2 border-l-amber-500' : '';

      item.className = 'bg-zinc-950 border border-zinc-800/80 ' + borderHighlight + ' rounded-2xl p-3.5 flex items-center justify-between gap-3 shadow-lg transition-colors cursor-pointer hover:bg-zinc-900/50 active:scale-[0.99]';

      var avatarSrc = (n.avatar_url && !n.avatar_url.includes('api.dicebear.com')) ? n.avatar_url : '';
      var notifAvatarMarkup = buildAvatarMarkup({ url: avatarSrc, letter: n.avatar_letter, name: n.actor_name });
      var title = escapeHtml(n.title || n.message || 'New activity on Kindid');
      var timeAgo = escapeHtml(n.time_ago || n.timeAgo || 'Recent');

      item.innerHTML =
        '<div class="flex items-center gap-3 min-w-0">' +
          '<div class="w-10 h-10 rounded-xl bg-zinc-900 overflow-hidden border border-zinc-800 flex-shrink-0 flex items-center justify-center">' +
            notifAvatarMarkup +
          '</div>' +
          '<div class="space-y-0.5 min-w-0">' +
            '<p class="text-xs text-white font-medium leading-snug line-clamp-2">' + title + '</p>' +
            '<span class="text-[10px] text-zinc-400 font-mono-tag uppercase">' + timeAgo + '</span>' +
          '</div>' +
        '</div>' +
        (isUnread ? '<span class="w-2 h-2 rounded-full bg-amber-500 flex-shrink-0 animate-pulse"></span>' : '');

      item.addEventListener('click', function() {
        var nType = (n.type || '').toLowerCase();
        if (nType === 'connection_request' || nType === 'connection_accepted') {
          if (n.sender_id || n.target_id) {
            openUserProfile(n.sender_id || n.target_id);
          } else {
            switchScreenView('notifications');
          }
        } else if (nType.includes('message') || nType.includes('chat')) {
          if (n.sender_id) {
            openChatThread(n.sender_id, n.actor_name || 'Friend', n.actor_handle || 'user', avatarSrc, true);
          } else {
            switchScreenView('chat-home');
          }
        } else if (nType.includes('reaction') || nType.includes('moment')) {
          if (n.moment_id || n.target_id) {
            if (typeof openMomentDetailModal === 'function') {
              openMomentDetailModal(n.moment_id || n.target_id);
            } else {
              switchScreenView('feed');
            }
          } else {
            switchScreenView('feed');
          }
        } else if (nType.includes('community') || nType.includes('campus')) {
          openCampusPage(n.community_name || n.target_id || 'North City University');
        } else if (nType.includes('memory')) {
          openCollectiveMemoryPage(n.memory_id || '');
        } else if (n.action_screen) {
          switchScreenView(n.action_screen);
        } else {
          switchScreenView('feed');
        }
      });

      return item;
    }

    // Render TODAY Section
    if (todayNotifs.length > 0) {
      var todayHeader = document.createElement('div');
      todayHeader.className = 'px-1 pt-1 pb-0.5';
      todayHeader.innerHTML = '<span class="text-[10px] text-amber-500 font-mono-tag font-bold tracking-widest uppercase">TODAY</span>';
      container.appendChild(todayHeader);

      todayNotifs.forEach(function(n) {
        container.appendChild(renderNotifItem(n));
      });
    }

    // Render EARLIER Section
    if (earlierNotifs.length > 0) {
      var earlierHeader = document.createElement('div');
      earlierHeader.className = 'px-1 pt-3 pb-0.5';
      earlierHeader.innerHTML = '<span class="text-[10px] text-zinc-400 font-mono-tag font-bold tracking-widest uppercase">EARLIER</span>';
      container.appendChild(earlierHeader);

      earlierNotifs.forEach(function(n) {
        container.appendChild(renderNotifItem(n));
      });
    }
  } else if (container) {
    container.innerHTML =
      '<div class="bg-zinc-950 border border-zinc-800/80 rounded-2xl p-6 text-center space-y-2.5">' +
        '<h3 class="text-xs font-bold text-white uppercase font-mono-tag">Could not load alerts</h3>' +
        '<p class="text-[11px] text-zinc-400">Check your connection and try again.</p>' +
        '<button type="button" onclick="loadNotifications()" class="px-4 py-1.5 rounded-full bg-zinc-900 hover:bg-zinc-800 border border-zinc-700 text-[10px] font-bold text-zinc-200 uppercase font-mono-tag cursor-pointer">Retry</button>' +
      '</div>';
  }
}
window.loadNotifications = loadNotifications;

async function markAllNotificationsRead() {
  await apiRequest('/api/notifications/mark-read', { method: 'POST' });
  if (window._notifPulseTimer) { clearTimeout(window._notifPulseTimer); window._notifPulseTimer = null; }
  var notifBtn = document.getElementById('notifBtn');
  if (notifBtn) {
    notifBtn.classList.remove('has-notifications', 'passive-notifications');
    notifBtn.classList.add('no-notifications');
  }
  var chatNotifBtn = document.getElementById('chatNotifBtn');
  if (chatNotifBtn) {
    chatNotifBtn.classList.remove('has-notifications', 'passive-notifications');
    chatNotifBtn.classList.add('no-notifications');
  }
  showToast('All notifications marked as read ✓');
  await loadNotifications();
}
window.markAllNotificationsRead = markAllNotificationsRead;


// =====================================================================
// CHAT V2 MESSAGING ENGINE (PRODUCTION REAL-TIME SYSTEM)
// =====================================================================
// REAL-TIME CHAT & MESSAGING ENGINE (V2.1 PRODUCTION)
// =====================================================================
state.activeChatUser = null;
state.chatSyncInterval = null;
state.chatPendingSends = state.chatPendingSends || {};
state.chatReadInFlight = null;
state.chatLastReadReceipt = null;
state.chatLoadToken = 0;
state.chatInboxLoadToken = 0;
state.chatOlderError = false;
state.chatOlderAttempts = 0;
state.chatOlderRetryAt = 0;
state.chatOlderRetryTimer = null;

// Phase 1 chat lifecycle bookkeeping (client-only, no API change).
// One flag per Chat resource stops overlapping polls for the same data;
// the cadence helper lets the badge slow down when Chat is off-screen.
var _chatPollState = {
  unreadInFlight: false,
  unreadLastAt: 0,
  inboxInFlight: false,
  threadInFlight: false,
  foregroundAt: 0
};

function _chatScreenName() {
  return String(state.activeScreen || '');
}

function _chatOnChatScreen() {
  return _chatScreenName().indexOf('chat-') === 0;
}

// 2.5s badge sync while Chat is on screen, 10s elsewhere. Returns false
// while a badge request is still in flight so ticks never stack up.
function _chatBadgePollDue() {
  if (_chatPollState.unreadInFlight) return false;
  var intervalMs = _chatOnChatScreen() ? 2500 : 10000;
  return (Date.now() - (_chatPollState.unreadLastAt || 0)) >= intervalMs;
}

var CHAT_CACHE_PREFIX = 'kandid_chat_cache_v1_';
var CHAT_CACHE_LIMIT = 50;
var CHAT_CACHE_VERSION = 2;

function chatCacheKeyFor(myUid, partnerId) {
  return CHAT_CACHE_PREFIX + encodeURIComponent(String(myUid || '').toLowerCase()) + '_' + encodeURIComponent(String(partnerId || '').toLowerCase());
}

function chatCacheStorageKey(partnerId) {
  return chatCacheKeyFor(getActiveUserId(), partnerId);
}

// Deduplicated list of message ids this user has deleted for themselves.
// Order is insertion order; ids are always compared as strings.
function _chatNormalizeHiddenIds(list) {
  if (!Array.isArray(list)) return [];
  var out = [];
  var seen = {};
  list.forEach(function(id) {
    var key = String(id || '');
    if (!key || seen[key]) return;
    seen[key] = true;
    out.push(key);
  });
  return out;
}

// The hidden ledger of a cached conversation (v2 only; a v1 entry has none).
function readChatCacheHidden(partnerId) {
  try {
    var raw = localStorage.getItem(chatCacheStorageKey(partnerId));
    if (!raw) return [];
    var parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== 'object') return [];
    if (parsed.v !== CHAT_CACHE_VERSION) return [];
    return _chatNormalizeHiddenIds(parsed.hidden);
  } catch(e) {
    return [];
  }
}

function readChatCache(partnerId) {
  try {
    var raw = localStorage.getItem(chatCacheStorageKey(partnerId));
    if (!raw) return [];
    var parsed = JSON.parse(raw);
    if (!parsed || (parsed.v !== 1 && parsed.v !== CHAT_CACHE_VERSION) || !Array.isArray(parsed.messages)) return [];
    // A delete-for-me must survive a close/reopen: the cached page is filtered
    // through the ledger written alongside it.
    var hidden = {};
    (parsed.v === CHAT_CACHE_VERSION ? _chatNormalizeHiddenIds(parsed.hidden) : []).forEach(function(id) {
      hidden[id] = true;
    });
    return parsed.messages.filter(function(m) {
      return m && typeof m === 'object' && m.id && !hidden[String(m.id)];
    }).slice(-CHAT_CACHE_LIMIT);
  } catch(e) {
    return [];
  }
}

function writeChatCache(partnerId, messages, hiddenIds) {
  try {
    var key = chatCacheStorageKey(partnerId);
    var hidden = _chatNormalizeHiddenIds(
      hiddenIds !== undefined ? hiddenIds : (state.chatHiddenIds || [])
    );
    if (!Array.isArray(messages) || !messages.length) {
      // Keep the ledger even for an empty thread: a message deleted for me must
      // not be resurrected by a stale cache when the conversation reopens.
      if (!hidden.length) {
        localStorage.removeItem(key);
        return;
      }
      localStorage.setItem(key, JSON.stringify({
        v: CHAT_CACHE_VERSION,
        saved_at: new Date().toISOString(),
        hidden: hidden,
        messages: []
      }));
      return;
    }
    var hiddenSet = {};
    hidden.forEach(function(id) { hiddenSet[id] = true; });
    localStorage.setItem(key, JSON.stringify({
      v: CHAT_CACHE_VERSION,
      saved_at: new Date().toISOString(),
      hidden: hidden,
      messages: messages.filter(function(m) {
        return !(m && m.id && hiddenSet[String(m.id)]);
      }).slice(-CHAT_CACHE_LIMIT)
    }));
  } catch(e) {}
}

function clearChatCachesForUser() {
  try {
    var keys = [];
    for (var i = 0; i < localStorage.length; i++) {
      var k = localStorage.key(i);
      if (k && k.indexOf(CHAT_CACHE_PREFIX) === 0) keys.push(k);
    }
    keys.forEach(function(k) { localStorage.removeItem(k); });
  } catch(e) {}
}

function normalizeChatTimestamp(createdAtStr) {
  if (!createdAtStr) return '';
  if (typeof normalizeMomentTimestampZone === 'function') {
    return normalizeMomentTimestampZone(createdAtStr);
  }
  var v = String(createdAtStr).trim();
  if (!v) return '';
  if (/^\d{4}-\d{2}-\d{2}$/.test(v)) return v + 'T00:00:00Z';
  if (/^\d{4}-\d{2}-\d{2} /.test(v)) v = v.replace(' ', 'T');
  v = v.replace(/([T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?)([+-]\d{2})$/, '$1$2:00')
       .replace(/([T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?)([+-]\d{2})(\d{2})$/, '$1$2:$3');
  if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/.test(v)) v += 'Z';
  return v;
}

function getChatDateGroupLabel(createdAtStr) {
  var dateStr = 'TODAY';
  if (createdAtStr) {
    var d = new Date(createdAtStr);
    if (!isNaN(d.getTime())) {
      var now = new Date();
      if (d.toDateString() === now.toDateString()) {
        dateStr = 'TODAY';
      } else {
        dateStr = d.toLocaleDateString('en-US', { month: 'short', day: 'numeric' }).toUpperCase();
      }
    }
  }
  return dateStr;
}

function chatMessageVisualSignature(m) {
  if (!m) return '';
  var reactions = (m.reactions || []).map(function(r) {
    return String(r.emoji || '') + ':' + String(r.user_id || '');
  }).join(',');
  var reply = m.reply_to ? String(m.reply_to.content || '') : '';
  return [
    String(m.id || ''),
    String(m.created_at || ''),
    m.read_at ? '1' : '0',
    String(m.content || ''),
    String(m.message_type || ''),
    String(m.media_url || ''),
    String(m.moment_id || ''),
    String(m.reply_to_id || ''),
    reply,
    reactions
  ].join('|');
}

// Everything a bubble actually shows. `read_at` is deliberately absent: a
// receipt-only poll is not a content change and must stay on the in-place
// patch path, while a tombstone, media, reply-target or reaction change must
// force a repaint. The old [id, reactions.length] pair missed all of those.
function _chatContentFingerprint(m) {
  if (!m) return '';
  var reactions = (m.reactions || []).map(function(r) {
    return String(r.emoji || '') + ':' + String(r.user_id || '');
  }).join(',');
  var reply = m.reply_to
    ? String(m.reply_to.id || '') + ':' + String(m.reply_to.content || '') + ':' + String(m.reply_to.sender_handle || '')
    : '';
  var moment = m.moment ? String(m.moment.id || '') + ':' + String(m.moment.image_url || '') : '';
  return [
    String(m.id || ''),
    String(m.message_type || ''),
    String(m.content || ''),
    String(m.media_url || ''),
    String(m.moment_id || ''),
    moment,
    String(m.reply_to_id || ''),
    reply,
    m.is_deleted_for_everyone ? '1' : '',
    reactions
  ].join('|');
}

// Receipt-neutral content signature used as the repaint gate.
function chatMessagesSignature(messages) {
  return JSON.stringify((messages || []).map(function(m) {
    return _chatContentFingerprint(m);
  }));
}

// Receipt-only signature, compared separately so seen-state can be patched
// in place without touching order, scroll position or bubble content.
function chatReceiptSignature(messages) {
  return JSON.stringify((messages || []).map(function(m) {
    return [String(m.id || ''), m.read_at ? '1' : '0'].join('_');
  }));
}

// Returns the number of cached messages that fell out before a shared suffix
// matches the start of the fresh page, or -1 when the two pages are not a
// safe append-only overlap.
function chatCacheOverlapLength(cached, fresh) {
  if (!Array.isArray(cached) || !Array.isArray(fresh) || !cached.length || !fresh.length) return -1;
  for (var start = 0; start < cached.length; start++) {
    var count = cached.length - start;
    if (count > fresh.length) continue;
    var ok = true;
    for (var j = 0; j < count; j++) {
      if (String(cached[start + j].id || '') !== String(fresh[j].id || '') ||
          chatMessageVisualSignature(cached[start + j]) !== chatMessageVisualSignature(fresh[j])) {
        ok = false;
        break;
      }
    }
    if (ok) return start;
  }
  return -1;
}

function scrollChatToBottom(container) {
  if (container) container.scrollTop = container.scrollHeight;
}

function restorePendingChatBubbles(container) {
  if (!container || !state.chatPendingSends) return;
  Object.keys(state.chatPendingSends).forEach(function(randomId) {
    var pending = state.chatPendingSends[randomId];
    if (!pending || String(pending.receiverId) !== String(state.activeChatUser)) return;
    if (container.querySelector('[data-random-id="' + randomId + '"]')) return;
    if (pending.bubble) container.appendChild(pending.bubble);
  });
}

function pruneEmptyChatDateDividers(container) {
  if (!container) return;
  var children = Array.prototype.slice.call(container.children);
  children.forEach(function(child) {
    if (child.dataset && child.dataset.msgId) return;
    if (!child.className || String(child.className).indexOf('text-center my-2.5') === -1) return;
    var cursor = child.nextElementSibling;
    var hasMessage = false;
    while (cursor) {
      if (cursor.dataset && cursor.dataset.msgId) { hasMessage = true; break; }
      if (cursor.className && String(cursor.className).indexOf('text-center my-2.5') !== -1) break;
      cursor = cursor.nextElementSibling;
    }
    if (!hasMessage) child.remove();
  });
}

// Same overlap contract as chatCacheOverlapLength, but a receipt timestamp is
// not part of message identity for append reconciliation.
function _chatReceiptNeutralSignature(m) {
  if (!m) return '';
  var copy = Object.assign({}, m);
  copy.read_at = null;
  return chatMessageVisualSignature(copy);
}

function _chatAppendOverlapLength(cached, fresh) {
  if (!Array.isArray(cached) || !Array.isArray(fresh) || !cached.length || !fresh.length) return -1;
  for (var start = 0; start < cached.length; start++) {
    var count = cached.length - start;
    if (count > fresh.length) continue;
    var ok = true;
    for (var j = 0; j < count; j++) {
      if (String(cached[start + j].id || '') !== String(fresh[j].id || '') ||
          _chatReceiptNeutralSignature(cached[start + j]) !== _chatReceiptNeutralSignature(fresh[j])) {
        ok = false;
        break;
      }
    }
    if (ok) return start;
  }
  return -1;
}

// A live insert slides the server's newest-N window forward, so the oldest
// message(s) of the previous window drop out of it. With older pages already
// loaded, those messages are newer than everything in chatOlderMessages and
// older than the new window, so without this they fall into the gap between
// the two stores and vanish from the thread. Returns that contiguous prefix of
// the previous window (chronological) so it can be kept as older history.
function _chatSeamOrphans(priorLoaded, fresh, hiddenIds) {
  if (!Array.isArray(priorLoaded) || !priorLoaded.length) return [];
  if (!Array.isArray(fresh) || !fresh.length) return [];
  var i;
  var freshIds = {};
  for (i = 0; i < fresh.length; i++) {
    if (fresh[i] && fresh[i].id) freshIds[String(fresh[i].id)] = true;
  }
  // Ids deleted for me are never carried, whatever the overlap says.
  var hidden = {};
  var ledger = Array.isArray(hiddenIds) ? hiddenIds
    : (typeof state !== 'undefined' && Array.isArray(state.chatHiddenIds) ? state.chatHiddenIds : []);
  ledger.forEach(function(id) { hidden[String(id)] = true; });
  // Never carry anything newer than the fresh page's oldest message: such a
  // row is not a slid-window orphan, it is a different window entirely.
  var freshOldestAt = '';
  for (i = 0; i < fresh.length; i++) {
    if (fresh[i] && fresh[i].created_at) { freshOldestAt = String(fresh[i].created_at); break; }
  }
  // The window only slides forward, so the dropped messages are the prefix of
  // the previous window that ends where the new window begins.
  var cut = -1;
  for (i = 0; i < priorLoaded.length; i++) {
    var probe = priorLoaded[i];
    if (probe && probe.id && freshIds[String(probe.id)]) { cut = i; break; }
  }
  // No overlap at all: not a slid window, so never guess across threads.
  if (cut <= 0) return [];
  var out = [];
  for (i = 0; i < cut; i++) {
    var orphan = priorLoaded[i];
    if (!orphan || !orphan.id) continue;
    var key = String(orphan.id);
    if (freshIds[key] || hidden[key]) continue;
    if (freshOldestAt && orphan.created_at && String(orphan.created_at) > freshOldestAt) continue;
    out.push(orphan);
  }
  return out;
}

function appendFreshChatMessages(container, cached, fresh) {
  if (!container || !Array.isArray(cached) || !cached.length || !Array.isArray(fresh) || !fresh.length) return false;
  var dropped = _chatAppendOverlapLength(cached, fresh);
  if (dropped < 0) return false;

  cached.slice(0, dropped).forEach(function(m) {
    var node = container.querySelector('[data-msg-id="' + String(m.id).replace(/"/g, '\\"') + '"]');
    if (node) node.remove();
  });
  pruneEmptyChatDateDividers(container);

  var overlapCount = cached.length - dropped;
  var added = fresh.slice(overlapCount).filter(function(m) {
    return !container.querySelector('[data-msg-id="' + String(m.id).replace(/"/g, '\\"') + '"]');
  });
  if (added.length) {
    var lastKept = cached[cached.length - 1];
    var lastLabel = getChatDateGroupLabel(normalizeChatTimestamp(lastKept && lastKept.created_at));
    renderChatMessages(container, added, { append: true, lastDateGroup: lastLabel });
  }
  return true;
}

function isUserOnline(lastActive) {
  if (!lastActive) return false;
  try {
    var d = new Date(lastActive);
    var now = new Date();
    return (now.getTime() - d.getTime()) < 120000; // Active within last 2 minutes
  } catch(e) {
    return false;
  }
}
window.isUserOnline = isUserOnline;

// Local cache of fetched conversations and connections, isolated per account.
var cachedChatConversations = [];
var CHAT_CONVO_CACHE_PREFIX = 'kandid_cached_chat_conversations_v2_';
var _cachedChatConversationsOwnerKey = null;
var cachedChatConnections = [];
var chatHomeCurrentState = 'populated'; // 'populated', 'empty', 'newmsg'

function _getChatConvoCacheOwnerKey() {
  var uid = (typeof getActiveUserId === 'function') ? getActiveUserId() : '';
  if (!uid && typeof state !== 'undefined' && state && state.currentUser && state.currentUser.id) {
    uid = state.currentUser.id;
  }
  if (!uid && typeof localStorage !== 'undefined' && localStorage) {
    try {
      var saved = localStorage.getItem('kandid_user');
      if (saved) {
        var parsedUser = JSON.parse(saved);
        if (parsedUser && parsedUser.id) uid = parsedUser.id;
      }
      if (!uid) uid = localStorage.getItem('kandid_active_uid') || '';
    } catch (e) {}
  }
  return uid ? String(uid).toLowerCase() : '';
}

function _chatConvoCacheStorageKey(ownerKey) {
  var k = ownerKey !== undefined ? ownerKey : _getChatConvoCacheOwnerKey();
  return k ? (CHAT_CONVO_CACHE_PREFIX + encodeURIComponent(k)) : '';
}

function _syncChatInboxCacheOwner(opts) {
  opts = opts || {};
  var ownerKey = _getChatConvoCacheOwnerKey();
  if (!opts.force && _cachedChatConversationsOwnerKey === ownerKey) {
    return false;
  }
  _cachedChatConversationsOwnerKey = ownerKey;
  cachedChatConversations = [];
  if (opts.clearActiveThread) cachedChatConnections = [];
  if (typeof _stopChatTimestampTicker === 'function') _stopChatTimestampTicker();
  if (typeof state !== 'undefined' && state) {
    state.chatInboxLoadToken = (state.chatInboxLoadToken || 0) + 1;
    state._chatInboxResyncQueued = false;
    state._lastChatUnreadBadgeCount = undefined;
    if (opts.clearActiveThread) {
      state.activeChatUser = null;
      state.activeChatPartner = null;
      state.chatLoadedMessages = [];
      state.chatOlderMessages = [];
    }
  }
  if (typeof document !== 'undefined' && document) {
    var listEl = document.getElementById('chatConversationsList');
    if (listEl) {
      listEl.innerHTML = '';
      listEl._chatRows = {};
      listEl._chatOrderKey = null;
    }
  }
  if (!opts.skipRead && ownerKey && typeof localStorage !== 'undefined' && localStorage) {
    try {
      var stored = localStorage.getItem(_chatConvoCacheStorageKey(ownerKey));
      var parsed = stored ? JSON.parse(stored) : [];
      cachedChatConversations = Array.isArray(parsed) ? parsed : [];
    } catch (e) {
      cachedChatConversations = [];
    }
  }
  return true;
}

function _clearAllChatConversationCaches() {
  _cachedChatConversationsOwnerKey = '';
  cachedChatConversations = [];
  cachedChatConnections = [];
  if (typeof _stopChatTimestampTicker === 'function') _stopChatTimestampTicker();
  try {
    if (typeof localStorage !== 'undefined' && localStorage) {
      localStorage.removeItem('kandid_cached_chat_conversations');
      var keys = [];
      for (var i = 0; i < localStorage.length; i++) {
        var k = localStorage.key(i);
        if (k && k.indexOf(CHAT_CONVO_CACHE_PREFIX) === 0) keys.push(k);
      }
      keys.forEach(function(k) { localStorage.removeItem(k); });
    }
  } catch (e) {}
  if (typeof document !== 'undefined' && document) {
    var listEl = document.getElementById('chatConversationsList');
    if (listEl) {
      listEl.innerHTML = '';
      listEl._chatRows = {};
      listEl._chatOrderKey = null;
    }
  }
}

_syncChatInboxCacheOwner({ clearActiveThread: false });

function getChatSkeletonHTML() {
  return '<div class="space-y-4 py-2 px-1 animate-pulse">' +
    '<div class="flex items-center justify-between py-2 border-b border-neutral-800/40">' +
      '<div class="flex items-center space-x-3.5 flex-1 min-w-0">' +
        '<div class="w-11 h-11 rounded-full bg-neutral-800/80 shrink-0"></div>' +
        '<div class="space-y-2 flex-1 pr-4 min-w-0">' +
          '<div class="h-3 bg-neutral-800/80 rounded w-28"></div>' +
          '<div class="h-2.5 bg-neutral-800/50 rounded w-40"></div>' +
        '</div>' +
      '</div>' +
      '<div class="h-2.5 bg-neutral-800/50 rounded w-8 shrink-0"></div>' +
    '</div>' +
    '<div class="flex items-center justify-between py-2 border-b border-neutral-800/40">' +
      '<div class="flex items-center space-x-3.5 flex-1 min-w-0">' +
        '<div class="w-11 h-11 rounded-full bg-neutral-800/80 shrink-0"></div>' +
        '<div class="space-y-2 flex-1 pr-4 min-w-0">' +
          '<div class="h-3 bg-neutral-800/80 rounded w-20"></div>' +
          '<div class="h-2.5 bg-neutral-800/50 rounded w-36"></div>' +
        '</div>' +
      '</div>' +
      '<div class="h-2.5 bg-neutral-800/50 rounded w-10 shrink-0"></div>' +
    '</div>' +
    '<div class="flex items-center justify-between py-2">' +
      '<div class="flex items-center space-x-3.5 flex-1 min-w-0">' +
        '<div class="w-11 h-11 rounded-full bg-neutral-800/80 shrink-0"></div>' +
        '<div class="space-y-2 flex-1 pr-4 min-w-0">' +
          '<div class="h-3 bg-neutral-800/80 rounded w-32"></div>' +
          '<div class="h-2.5 bg-neutral-800/50 rounded w-48"></div>' +
        '</div>' +
      '</div>' +
      '<div class="h-2.5 bg-neutral-800/50 rounded w-6 shrink-0"></div>' +
    '</div>' +
  '</div>';
}

function formatChatTime(isoString) {
  if (!isoString) return '';
  var d = null;
  if (isoString instanceof Date) {
    d = isNaN(isoString.getTime()) ? null : isoString;
  } else if (typeof parseMomentTimestamp === 'function') {
    d = parseMomentTimestamp(isoString);
  } else {
    var s = String(isoString).trim();
    if (!s) return '';
    if (/^\d{4}-\d{2}-\d{2}$/.test(s)) s += 'T00:00:00Z';
    else if (/^\d{4}-\d{2}-\d{2} /.test(s)) s = s.replace(' ', 'T');
    s = s.replace(/([T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?)([+-]\d{2})$/, '$1$2:00')
         .replace(/([T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?)([+-]\d{2})(\d{2})$/, '$1$2:$3');
    if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?$/.test(s)) s += 'Z';
    var parsed = new Date(s);
    d = isNaN(parsed.getTime()) ? null : parsed;
  }
  if (!d) return '';

  var now = new Date();
  var diffSec = Math.floor((now.getTime() - d.getTime()) / 1000);
  if (diffSec < 60) return 'now';
  var diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) return diffMin + 'm';
  var diffHr = Math.floor(diffMin / 60);
  if (diffHr < 24) return diffHr + 'h';

  var nowCalUtc = Date.UTC(now.getFullYear(), now.getMonth(), now.getDate());
  var msgCalUtc = Date.UTC(d.getFullYear(), d.getMonth(), d.getDate());
  var calDays = Math.round((nowCalUtc - msgCalUtc) / 86400000);
  if (calDays <= 0) return Math.min(diffHr, 23) + 'h';
  if (calDays === 1) return 'Yesterday';

  var MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  var md = MONTHS[d.getMonth()] + ' ' + d.getDate();
  if (d.getFullYear() === now.getFullYear()) return md;
  return md + ', ' + d.getFullYear();
}

function setChatHomeState(targetState) {
  var populated = document.getElementById('state-populated');
  var empty = document.getElementById('state-empty');
  var newmsg = document.getElementById('state-newmsg');

  if (populated) populated.classList.add('hidden');
  if (empty) empty.classList.add('hidden');
  if (newmsg) newmsg.classList.add('hidden');

  chatHomeCurrentState = targetState;

  if (targetState === 'populated' && populated) {
    populated.classList.remove('hidden');
  } else if (targetState === 'empty' && empty) {
    empty.classList.remove('hidden');
  } else if (targetState === 'newmsg' && newmsg) {
    newmsg.classList.remove('hidden');
  }
}
window.setChatHomeState = setChatHomeState;

async function checkChatUnreadBadge() {
  if (!state.currentUser) return;
  // Never let a slow tick stack a second badge request on top of this one.
  if (_chatPollState.unreadInFlight) return;
  _chatPollState.unreadInFlight = true;
  _chatPollState.unreadLastAt = Date.now();
  try {
    var data = await apiRequest('/api/chat/unread-count');
    var badge = document.getElementById('chatUnreadBadge');
    var count = (data && data.success) ? (data.count || 0) : 0;
    var prevUnreadCount = state._lastChatUnreadBadgeCount;
    state._lastChatUnreadBadgeCount = count;
    if (prevUnreadCount !== undefined && count !== prevUnreadCount && String(state.activeScreen || '').toLowerCase() === 'chat-home' && typeof loadChatConversations === 'function') {
      loadChatConversations(true);
    }
    if (badge) {
      if (count > 0) {
        badge.textContent = count > 99 ? '99+' : count;
        badge.classList.remove('hidden');
        badge.style.display = 'flex';
      } else {
        badge.classList.add('hidden');
        badge.style.display = 'none';
      }
    }
    // Also update chat header notification dot if unread notifications exist
    var notifData = await apiRequest('/api/notifications?unread=1');
    var unreadCnt = 0;
    if (notifData) {
      unreadCnt = notifData.unread_count || notifData.unreadCount || 0;
      if (typeof notifData.pendingRequestsCount === 'number' && typeof updatePendingRequestsUI === 'function') {
        updatePendingRequestsUI(notifData.pendingRequestsCount);
      }
    }
                  var notifBtn = document.getElementById('notifBtn');
                  var chatNotifBtn = document.getElementById('chatNotifBtn');

                  if (unreadCnt > 0) {
                      var sessionKey = 'kandid_notif_seen_' + unreadCnt;
                      var isAlreadySeen = sessionStorage.getItem(sessionKey);
                      var btnState = 'has-notifications';

                      if (isAlreadySeen) {
                          btnState = 'passive-notifications';
                      } else {
                          if (!window._notifPulseTimer) {
                              window._notifPulseTimer = setTimeout(function() {
                                  sessionStorage.setItem(sessionKey, 'true');
                                  var n1 = document.getElementById('notifBtn');
                                  if (n1) { n1.classList.remove('has-notifications'); n1.classList.add('passive-notifications'); }
                                  var n2 = document.getElementById('chatNotifBtn');
                                  if (n2) { n2.classList.remove('has-notifications'); n2.classList.add('passive-notifications'); }
                              }, 15000);
                          }
                      }

                      if (notifBtn) {
                          notifBtn.classList.remove('no-notifications', 'has-notifications', 'passive-notifications');
                          notifBtn.classList.add(btnState);
                      }
                      if (chatNotifBtn) {
                          chatNotifBtn.classList.remove('no-notifications', 'has-notifications', 'passive-notifications');
                          chatNotifBtn.classList.add(btnState);
                      }
                  } else {
                      if (window._notifPulseTimer) { clearTimeout(window._notifPulseTimer); window._notifPulseTimer = null; }
                      if (notifBtn) {
                          notifBtn.classList.remove('has-notifications', 'passive-notifications');
                          notifBtn.classList.add('no-notifications');
                      }
                      if (chatNotifBtn) {
                          chatNotifBtn.classList.remove('has-notifications', 'passive-notifications');
                          chatNotifBtn.classList.add('no-notifications');
                      }
                  }
  } catch(e){} finally {
    _chatPollState.unreadInFlight = false;
  }
}
window.checkChatUnreadBadge = checkChatUnreadBadge;

async function loadChatConversations(isSilent = false) {
  var listContainer = document.getElementById('chatConversationsList');
  if (!listContainer) return;
  // One inbox request at a time: a poll tick must never stack on top of an
  // in-progress fetch or the post-send refresh.
  if (_chatPollState.inboxInFlight) return;
  var loadToken = (state.chatInboxLoadToken || 0) + 1;
  state.chatInboxLoadToken = loadToken;

  var searchInput = document.getElementById('chatSearchInput');
  var query = searchInput ? searchInput.value.trim().toLowerCase() : '';

  if (typeof _syncChatInboxCacheOwner === 'function') {
    _syncChatInboxCacheOwner();
  }

  // 1. Cache-First: Render immediately from localStorage if available (0ms delay)
  if (cachedChatConversations && cachedChatConversations.length > 0) {
    if (typeof _dedupeAndSortChatConversations === 'function') {
      cachedChatConversations = _dedupeAndSortChatConversations(cachedChatConversations);
    }
    if (chatHomeCurrentState !== 'newmsg') {
      setChatHomeState('populated');
      renderChatConversations(cachedChatConversations, query);
    }
  } else if (!isSilent) {
    // 2. Skeleton Shimmer fallback if no cache available
    listContainer.innerHTML = getChatSkeletonHTML();
    // The skeleton replaces the DOM, so the reconciliation map must not keep
    // claiming rows that are no longer attached.
    listContainer._chatRows = {};
    listContainer._chatOrderKey = null;
  }

  // 3. Sync fresh data from API
  // (the guard is taken here, after the synchronous cache paint, so a paint
  // exception can never strand the flag and silently stop inbox polling)
  _chatPollState.inboxInFlight = true;
  var data = null;
  try {
    data = await apiRequest('/api/chat/conversations');
  } catch (e) {
    data = null;
  } finally {
    _chatPollState.inboxInFlight = false;
    if (state._chatInboxResyncQueued) {
      state._chatInboxResyncQueued = false;
      Promise.resolve().then(function() { loadChatConversations(true); });
    }
  }
  // A newer inbox load already owns the list; drop this stale response.
  if (state.chatInboxLoadToken !== loadToken) return;
  if (data && data.success && Array.isArray(data.conversations)) {
    var convos = (typeof _dedupeAndSortChatConversations === 'function')
      ? _dedupeAndSortChatConversations(data.conversations)
      : data.conversations;
    cachedChatConversations = convos;
    try {
      if (typeof _chatConvoCacheStorageKey === 'function') {
        var cacheKey = _chatConvoCacheStorageKey();
        if (cacheKey) localStorage.setItem(cacheKey, JSON.stringify(convos));
        localStorage.removeItem('kandid_cached_chat_conversations');
      } else {
        localStorage.setItem('kandid_cached_chat_conversations', JSON.stringify(convos));
      }
    } catch(e) {}

    if (chatHomeCurrentState !== 'newmsg') {
      if (convos.length === 0 && !query) {
        setChatHomeState('empty');
      } else {
        setChatHomeState('populated');
        renderChatConversations(convos, query);
      }
    }
  }
}
window.loadChatConversations = loadChatConversations;

function _parseChatConvoInstantMs(ts) {
  if (!ts) return 0;
  var d = (typeof parseMomentTimestamp === 'function') ? parseMomentTimestamp(ts) : new Date(ts);
  if (!d || isNaN(d.getTime())) return 0;
  return d.getTime();
}

function _dedupeAndSortChatConversations(convos) {
  if (!Array.isArray(convos)) return [];
  var byPartner = {};
  var order = [];
  convos.forEach(function(c) {
    if (!c) return;
    var pid = (c.participant && c.participant.id) || c.id;
    if (!pid) return;
    var key = String(pid);
    var ts = _parseChatConvoInstantMs((c.last_message && c.last_message.created_at) || c.lastTimestamp || '');
    if (!Object.prototype.hasOwnProperty.call(byPartner, key)) {
      byPartner[key] = { item: c, ts: ts };
      order.push(key);
    } else if (ts >= byPartner[key].ts) {
      byPartner[key] = { item: c, ts: ts };
    }
  });
  var out = order.map(function(k, idx) {
    return { item: byPartner[k].item, ts: byPartner[k].ts, idx: idx };
  });
  out.sort(function(a, b) {
    if (b.ts !== a.ts) return b.ts - a.ts;
    return a.idx - b.idx;
  });
  return out.map(function(entry) { return entry.item; });
}

function _formatChatConvoPreview(msg, existingPreview) {
  if (!msg) return existingPreview || '';
  if (msg.is_deleted_for_everyone === 1 || msg.content === 'This message was deleted') {
    return 'This message was deleted';
  }
  var mType = msg.message_type || msg.type || (msg.moment_id ? 'moment' : 'text');
  if (mType === 'moment' || msg.moment_id) {
    if (existingPreview && existingPreview.indexOf('Shared a Moment · ') === 0 && msg.content === 'Shared a Moment') {
      return existingPreview;
    }
    return 'Shared a Moment · Community';
  }
  if (mType === 'photo') return 'Sent a photo';
  if (mType === 'reaction') return msg.content || msg.preview || 'Reacted to your Moment';
  return (msg.preview !== undefined) ? msg.preview : (msg.content || '');
}

function _upsertChatConversationPreview(partnerId, msg, opts) {
  opts = opts || {};
  if (!partnerId || !msg || !msg.created_at) return false;
  if (typeof _syncChatInboxCacheOwner === 'function') {
    _syncChatInboxCacheOwner();
  }
  var normPid = String(partnerId);
  var msgMs = _parseChatConvoInstantMs(msg.created_at);
  if (!msgMs) return false;

  var list = Array.isArray(cachedChatConversations) ? cachedChatConversations : [];
  var existing = null;
  var others = [];
  for (var i = 0; i < list.length; i++) {
    var c = list[i];
    if (!c) continue;
    var pid = (c.participant && c.participant.id) || c.id;
    if (String(pid) === normPid) {
      if (!existing) existing = c;
    } else {
      others.push(c);
    }
  }

  var existingLast = (existing && existing.last_message) || {};
  var existingMs = existing ? _parseChatConvoInstantMs(existingLast.created_at || existing.lastTimestamp || '') : 0;
  if (existing && existingMs > msgMs && !opts.force) {
    return false;
  }
  var sameMsg = existing && existingLast.id && msg.id && String(existingLast.id) === String(msg.id);
  var pInfo = opts.partnerInfo || ((typeof state !== 'undefined' && state && state.activeChatPartner && String(state.activeChatPartner.id) === normPid) ? state.activeChatPartner : null) || {};
  var exP = (existing && existing.participant) || {};
  var previewText = _formatChatConvoPreview(msg, sameMsg ? (existingLast.preview || existing.lastMessage) : '');
  var mType = msg.message_type || msg.type || (msg.moment_id ? 'moment' : 'text');
  var senderId = msg.sender_id || (typeof getActiveUserId === 'function' ? getActiveUserId() : '');

  if (sameMsg && (existingLast.preview || existing.lastMessage || '') === previewText && (existingLast.created_at || existing.lastTimestamp || '') === msg.created_at) {
    return false;
  }

  var nextUnread = opts.resetUnread
    ? 0
    : ((existing && (existing.unread_count !== undefined ? existing.unread_count : existing.unreadCount)) || 0);
  var rawHandle = (exP.handle || (existing && existing.handle) || pInfo.handle || 'user').replace(/^@/, '');
  var participantObj = {
    id: exP.id || (existing && existing.id) || normPid,
    name: exP.name || (existing && existing.name) || pInfo.name || 'Kindid Member',
    handle: rawHandle,
    avatar_url: exP.avatar_url || (existing && existing.avatar_url) || pInfo.avatarUrl || pInfo.avatar_url || '',
    campus: exP.campus || (existing && existing.campus) || pInfo.campus || '',
    is_online: (exP.is_online !== undefined) ? exP.is_online : ((existing && existing.is_online !== undefined) ? existing.is_online : !!pInfo.isOnline)
  };
  var updated = {
    id: participantObj.id,
    name: participantObj.name,
    handle: participantObj.handle,
    avatar_url: participantObj.avatar_url,
    campus: participantObj.campus,
    is_online: participantObj.is_online,
    participant: participantObj,
    last_message: {
      id: msg.id || existingLast.id || '',
      type: mType,
      preview: previewText,
      created_at: msg.created_at,
      sender_id: senderId,
      read_at: msg.read_at !== undefined ? msg.read_at : null
    },
    lastMessage: previewText,
    lastTimestamp: msg.created_at,
    lastSenderId: senderId,
    unread_count: nextUnread,
    unreadCount: nextUnread,
    unread: nextUnread > 0
  };

  cachedChatConversations = _dedupeAndSortChatConversations([updated].concat(others));
  try {
    if (typeof localStorage !== 'undefined') {
      if (typeof _chatConvoCacheStorageKey === 'function') {
        var cacheKey = _chatConvoCacheStorageKey();
        if (cacheKey) localStorage.setItem(cacheKey, JSON.stringify(cachedChatConversations));
        localStorage.removeItem('kandid_cached_chat_conversations');
      } else {
        localStorage.setItem('kandid_cached_chat_conversations', JSON.stringify(cachedChatConversations));
      }
    }
  } catch (e) {}

  if (opts.bumpInboxToken === true || !existing || msgMs > existingMs) {
    if (opts.bumpInboxToken !== false && typeof state !== 'undefined' && state) {
      state.chatInboxLoadToken = (state.chatInboxLoadToken || 0) + 1;
    }
  }

  var listContainer = (typeof document !== 'undefined') ? document.getElementById('chatConversationsList') : null;
  var notComposingNew = (typeof chatHomeCurrentState === 'undefined' || chatHomeCurrentState !== 'newmsg');
  if (listContainer && notComposingNew && typeof renderChatConversations === 'function') {
    var searchInp = document.getElementById('chatSearchInput');
    var query = searchInp ? searchInp.value.trim().toLowerCase() : '';
    if (typeof setChatHomeState === 'function') setChatHomeState('populated');
    renderChatConversations(cachedChatConversations, query);
  }

  if (opts.refreshServer && typeof loadChatConversations === 'function') {
    if (typeof _chatPollState !== 'undefined' && _chatPollState && _chatPollState.inboxInFlight && typeof state !== 'undefined' && state) {
      state._chatInboxResyncQueued = true;
    } else {
      loadChatConversations(true);
    }
  }
  return true;
}

function _syncSentChatMessageToInbox(partnerId, msg, partnerInfo) {
  if (!partnerId || !msg || !msg.created_at) return false;
  return _upsertChatConversationPreview(partnerId, msg, {
    partnerInfo: partnerInfo,
    resetUnread: true,
    refreshServer: true,
    bumpInboxToken: true
  });
}

function _syncChatThreadToInbox(partnerId, messages, partnerInfo) {
  if (!partnerId || !Array.isArray(messages) || messages.length === 0) return false;
  var latestMsg = messages[messages.length - 1];
  if (!latestMsg || !latestMsg.created_at) return false;
  return _upsertChatConversationPreview(partnerId, latestMsg, {
    partnerInfo: partnerInfo,
    resetUnread: false,
    refreshServer: false
  });
}

var _chatTimestampTimer = null;
var _CHAT_TIMESTAMP_TICK_MS = 10000;
var _chatTimestampLifecycleBound = false;

function _stopChatTimestampTicker() {
  if (_chatTimestampTimer !== null) {
    clearInterval(_chatTimestampTimer);
    _chatTimestampTimer = null;
  }
}

function updateChatConversationTimestamps() {
  if (typeof document === 'undefined' || document.hidden) return;
  if (typeof state !== 'undefined' && state && state.activeScreen && state.activeScreen !== 'chat-home') {
    _stopChatTimestampTicker();
    return;
  }
  var listContainer = document.getElementById('chatConversationsList');
  if (!listContainer || typeof listContainer.querySelectorAll !== 'function') {
    _stopChatTimestampTicker();
    return;
  }
  var nodes = listContainer.querySelectorAll('[data-chat-convo-time][data-created-at]');
  if (!nodes || nodes.length === 0) {
    _stopChatTimestampTicker();
    return;
  }
  for (var i = 0; i < nodes.length; i++) {
    var el = nodes[i];
    var raw = el.getAttribute('data-created-at');
    if (!raw) continue;
    var nextLabel = formatChatTime(raw);
    if (el.textContent !== nextLabel) {
      el.textContent = nextLabel;
      var row = (typeof el.closest === 'function') ? el.closest('article') : null;
      if (row && row._chatViewForClick) {
        var v = row._chatViewForClick;
        v.timeFormatted = nextLabel;
        row._chatSig = [
          v.partnerId, v.name, v.campus, v.initialLetter, v.avatarSrc,
          String(v.isOnline), v.lastMsgText, String(v.isMoment),
          v.timeFormatted, String(v.hasUnread)
        ].join('|');
      }
    }
  }
}

function _ensureChatTimestampTicker() {
  if (typeof document === 'undefined') return;
  if (!_chatTimestampLifecycleBound && typeof document.addEventListener === 'function') {
    _chatTimestampLifecycleBound = true;
    document.addEventListener('visibilitychange', function() {
      if (document.hidden) {
        _stopChatTimestampTicker();
      } else {
        updateChatConversationTimestamps();
        var listContainer = document.getElementById('chatConversationsList');
        if (listContainer && typeof listContainer.querySelectorAll === 'function' &&
            listContainer.querySelectorAll('[data-chat-convo-time][data-created-at]').length > 0 &&
            !(typeof state !== 'undefined' && state && state.activeScreen && state.activeScreen !== 'chat-home')) {
          _ensureChatTimestampTicker();
        }
      }
    });
    if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
      window.addEventListener('pagehide', _stopChatTimestampTicker);
    }
  }
  if (document.hidden) return;
  if (_chatTimestampTimer === null) {
    _chatTimestampTimer = setInterval(updateChatConversationTimestamps, _CHAT_TIMESTAMP_TICK_MS);
  }
}

function _chatConversationView(c) {
  var p = (c && c.participant) || {};
  var partnerId = p.id || c.id;
  var rawName = p.name || c.name || 'Kindid Member';
  var rawHandle = (p.handle || c.handle || 'user').replace('@', '');
  var rawCampus = p.campus || c.campus || '';
  var isOnline = (p.is_online !== undefined) ? p.is_online : (c.is_online || false);
  var avatarSrc = p.avatar_url || c.avatar_url || '';
  if (avatarSrc.includes('unsplash.com') || avatarSrc.includes('api.dicebear.com')) {
    avatarSrc = '';
  }
  var lastMsgObj = c.last_message || {};
  var lastMsgText = lastMsgObj.preview || c.lastMessage || 'Tap to chat';
  var isMoment = lastMsgObj.type === 'moment' || lastMsgObj.moment_id || lastMsgText.includes('Shared a Moment');
  var lastCreatedAt = lastMsgObj.created_at || c.lastTimestamp || '';
  var timeFormatted = formatChatTime(lastCreatedAt);
  var unreadCnt = (c.unread_count !== undefined) ? c.unread_count : (c.unreadCount || 0);
  var hasUnread = (c.unread === true) || (unreadCnt > 0);

  var view = {
    partnerId: partnerId,
    rawName: rawName,
    rawHandle: rawHandle,
    rawCampus: rawCampus,
    isOnline: isOnline,
    avatarSrc: avatarSrc,
    name: escapeHtml(rawName),
    campus: escapeHtml(rawCampus),
    initialLetter: escapeHtml((rawName || rawHandle || 'U').charAt(0).toUpperCase()),
    lastMsgText: escapeHtml(lastMsgText),
    isMoment: isMoment,
    createdAt: lastCreatedAt,
    timeFormatted: timeFormatted,
    hasUnread: hasUnread
  };
  // Everything that can change what a row looks like. Unchanged rows are not
  // touched at all, so avatars are never re-created by a poll.
  view.sig = [
    view.partnerId, view.name, view.campus, view.initialLetter, view.avatarSrc,
    String(view.isOnline), view.lastMsgText, String(view.isMoment),
    view.timeFormatted, String(view.hasUnread)
  ].join('|');
  return view;
}

function _chatConversationRowHTML(v) {
  var avatarHtml = v.avatarSrc
    ? '<img src="' + escapeHtml(v.avatarSrc) + '" alt="' + escapeHtml(v.name) + '" class="w-full h-full object-cover" loading="lazy" decoding="async" onerror="this.style.display=\'none\';var fb=this.nextElementSibling;if(fb)fb.style.display=\'flex\';">' +
      '<div style="display:none;" class="w-full h-full items-center justify-center bg-neutral-900 text-amber-500 font-bold text-sm font-mono-tag">' + v.initialLetter + '</div>'
    : '<div class="w-full h-full flex items-center justify-center bg-neutral-900 text-amber-500 font-bold text-sm font-mono-tag">' + v.initialLetter + '</div>';

  var messagePreviewHtml = '';
  if (v.isMoment) {
    messagePreviewHtml =
      '<div class="text-[11px] text-gray-300 truncate mt-0.5 flex items-center space-x-1.5">' +
        '<span class="inline-block w-3.5 h-3.5 rounded overflow-hidden flex-shrink-0 border border-neutral-700 bg-neutral-800 text-[9px] flex items-center justify-center">📸</span>' +
        '<span class="truncate">' + v.lastMsgText + '</span>' +
      '</div>';
  } else {
    messagePreviewHtml =
      '<p class="text-[11px] ' + (v.hasUnread ? 'text-gray-200 font-medium' : 'text-gray-400') + ' truncate mt-0.5">' + v.lastMsgText + '</p>';
  }

  return '<div class="flex items-center space-x-3.5 min-w-0 flex-1">' +
      '<div class="relative w-11 h-11 rounded-full flex-shrink-0">' +
        '<div class="w-full h-full rounded-full overflow-hidden border border-neutral-800 bg-neutral-800">' +
          avatarHtml +
        '</div>' +
        (v.isOnline ? '<div class="absolute bottom-0 right-0 w-2.5 h-2.5 bg-amber-500 border-2 border-[#0b0b0c] rounded-full z-10"></div>' : '') +
      '</div>' +
      '<div class="min-w-0 flex-1 pr-2">' +
      '<h4 class="text-xs font-bold text-white truncate">' + v.name + '</h4>' +
        messagePreviewHtml +
        (v.campus ? '<p class="text-[10px] text-gray-500 truncate mt-0.5 font-mono-meta">' + v.campus + '</p>' : '') +
      '</div>' +
    '</div>' +
    '<div class="flex flex-col items-end flex-shrink-0 pl-2">' +
      '<span class="text-[10px] font-mono-meta ' + (v.hasUnread ? 'text-amber-400 font-bold' : 'text-gray-500') + '"' + (v.createdAt ? ' data-chat-convo-time="1" data-created-at="' + escapeHtml(String(v.createdAt)) + '"' : '') + '>' + v.timeFormatted + '</span>' +
      (v.hasUnread ? '<span class="w-1.5 h-1.5 bg-amber-500 rounded-full mt-1.5" aria-label="Unread message"></span>' : '') +
    '</div>';
}

function renderChatConversations(convos, filterQuery = '') {
  var listContainer = document.getElementById('chatConversationsList');
  if (!listContainer) return;

  var filtered = convos;
  if (filterQuery) {
    filtered = convos.filter(function(c) {
      var name = ((c.participant && c.participant.name) || c.name || '').toLowerCase();
      var handle = ((c.participant && c.participant.handle) || c.handle || '').toLowerCase();
      var campus = ((c.participant && c.participant.campus) || c.campus || '').toLowerCase();
      var lastMsg = ((c.last_message && c.last_message.preview) || c.lastMessage || '').toLowerCase();
      return name.includes(filterQuery) || handle.includes(filterQuery) || campus.includes(filterQuery) || lastMsg.includes(filterQuery);
    });
  }

  if (!Array.isArray(convos)) convos = [];

  if (filtered.length === 0) {
    if (filterQuery) {
      listContainer.innerHTML = '<div class="text-center py-10 text-xs text-gray-500 font-mono-meta">No conversations found matching "' + escapeHtml(filterQuery) + '"</div>';
    } else {
      setChatHomeState('empty');
      listContainer.innerHTML = '';
    }
    listContainer._chatRows = {};
    listContainer._chatOrderKey = null;
    if (typeof _stopChatTimestampTicker === 'function') _stopChatTimestampTicker();
    return;
  }

  var rows = listContainer._chatRows;
  if (!rows) rows = listContainer._chatRows = {};
  if (Object.keys(rows).length === 0) listContainer.innerHTML = '';

  // Drop rows the server no longer returns (a real removal, not a filter hit).
  var present = {};
  convos.forEach(function(c) {
    var id = (c.participant && c.participant.id) || c.id;
    if (id) present[String(id)] = true;
  });
  Object.keys(rows).forEach(function(id) {
    if (!present[id]) {
      var stale = rows[id];
      if (stale && stale.parentNode) stale.parentNode.removeChild(stale);
      delete rows[id];
    }
  });

  var order = [];
  var inOrder = {};
  filtered.forEach(function(c) {
    var view = _chatConversationView(c);
    var key = String(view.partnerId);
    if (inOrder[key]) return;
    order.push(key);
    inOrder[key] = true;

    var article = rows[key];
    if (!article) {
      article = document.createElement('article');
      article.className = 'py-3.5 flex items-center justify-between group cursor-pointer hover:bg-neutral-900/30 px-2 -mx-2 rounded-xl transition';
      article.setAttribute('data-user-id', view.partnerId);
      article._chatViewForClick = view;
      article._chatSig = null;
      // Bound exactly once. It reads the latest view so a reconciled row can
      // never navigate with a stale name/avatar.
      article.addEventListener('click', function() {
        var v = article._chatViewForClick || view;
        openChatThread(v.partnerId, v.rawName, '@' + v.rawHandle, v.avatarSrc, v.isOnline, v.rawCampus);
      });
      rows[key] = article;
    }
    if (article._chatSig !== view.sig) {
      article.innerHTML = _chatConversationRowHTML(view);
      article._chatSig = view.sig;
    }
    article._chatViewForClick = view;
  });

  // Rows filtered out stay cached in the map but leave the DOM.
  Object.keys(rows).forEach(function(id) {
    if (!inOrder[id]) {
      var hidden = rows[id];
      if (hidden && hidden.parentNode) hidden.parentNode.removeChild(hidden);
    }
  });

  var orderKey = order.join('|');
  if (listContainer._chatOrderKey !== orderKey) {
    listContainer._chatOrderKey = orderKey;
    for (var i = 0; i < order.length; i++) {
      listContainer.appendChild(rows[order[i]]);
    }
  }
  if (typeof _ensureChatTimestampTicker === 'function') _ensureChatTimestampTicker();
}

async function startNewChatFromConnections() {
  setChatHomeState('newmsg');
  await loadChatConnections();
}
window.startNewChatFromConnections = startNewChatFromConnections;

function exitChatNewMsgState() {
  var searchInput = document.getElementById('chatSearchInput');
  if (searchInput) searchInput.value = '';
  var clearBtn = document.getElementById('chatSearchClearBtn');
  if (clearBtn) clearBtn.classList.add('hidden');

  if (typeof _syncChatInboxCacheOwner === 'function') _syncChatInboxCacheOwner();
  if (cachedChatConversations.length > 0) {
    setChatHomeState('populated');
    renderChatConversations(cachedChatConversations);
  } else {
    setChatHomeState('empty');
  }
}
window.exitChatNewMsgState = exitChatNewMsgState;

async function loadChatConnections() {
  var container = document.getElementById('chatConnectionsList');
  if (!container) return;

  container.innerHTML = '<div class="text-center py-6 text-xs text-gray-500 font-mono-meta animate-pulse">Loading connections...</div>';

  var data = await apiRequest('/api/chat/connections');
  if (data && data.success && Array.isArray(data.connections)) {
    cachedChatConnections = data.connections;
    renderChatConnections(cachedChatConnections);
  } else {
    container.innerHTML = '<div class="text-center py-6 text-xs text-gray-500 font-mono-meta">Could not load connections.</div>';
  }
}
window.loadChatConnections = loadChatConnections;

function renderChatConnections(connections, filterQuery = '') {
  var container = document.getElementById('chatConnectionsList');
  if (!container) return;

  var filtered = connections;
  if (filterQuery) {
    filtered = connections.filter(function(c) {
      var name = (c.name || '').toLowerCase();
      var handle = (c.handle || '').toLowerCase();
      var campus = (c.campus || '').toLowerCase();
      return name.includes(filterQuery) || handle.includes(filterQuery) || campus.includes(filterQuery);
    });
  }

  container.innerHTML = '';

  if (filtered.length === 0) {
    if (filterQuery) {
      container.innerHTML = '<div class="text-center py-8 text-xs text-gray-500 font-mono-meta">No connections matching "' + escapeHtml(filterQuery) + '"</div>';
    } else {
      container.innerHTML =
        '<div class="py-8 text-center space-y-2">' +
          '<p class="text-xs text-gray-400 font-mono-meta">NO CONNECTIONS YET</p>' +
          '<p class="text-[11px] text-gray-500">Connect with people in Search to start conversations.</p>' +
          '<button onclick="switchScreenView(\'search\')" class="mt-2 px-3.5 py-1.5 bg-neutral-900 border border-neutral-800 text-amber-500 hover:text-white rounded-lg text-xs font-mono-meta cursor-pointer">FIND PEOPLE IN SEARCH →</button>' +
        '</div>';
    }
    return;
  }

  filtered.forEach(function(c) {
    var rawName = c.name || 'Kindid Member';
    var rawHandle = (c.handle || 'user').replace('@', '');
    var rawCampus = c.campus || 'Connected';
    var isOnline = !!c.is_online;

    var name = escapeHtml(rawName);
    var handle = escapeHtml(rawHandle);
    var campus = escapeHtml(rawCampus);

    var avatarSrc = c.avatar_url || '';
    if (avatarSrc.includes('unsplash.com') || avatarSrc.includes('api.dicebear.com')) {
      avatarSrc = '';
    }

    var initialLetter = escapeHtml((rawName || rawHandle || 'U').charAt(0).toUpperCase());
    var avatarHtml = avatarSrc
      ? '<img src="' + escapeHtml(avatarSrc) + '" alt="" class="w-full h-full object-cover" onerror="this.style.display=\'none\';">'
      : '<div class="w-full h-full flex items-center justify-center bg-neutral-900 text-amber-500 font-bold text-sm font-mono-tag">' + initialLetter + '</div>';

    var row = document.createElement('div');
    row.className = 'flex items-center justify-between p-2 -mx-2 rounded-xl hover:bg-neutral-900/60 cursor-pointer transition';
    row.setAttribute('data-user-id', c.id);

    row.innerHTML =
      '<div class="flex items-center space-x-3 min-w-0 flex-1">' +
        '<div class="relative w-10 h-10 rounded-full flex-shrink-0">' +
          '<div class="w-full h-full rounded-full overflow-hidden border border-neutral-800 bg-neutral-800">' +
            avatarHtml +
          '</div>' +
          (isOnline ? '<div class="absolute bottom-0 right-0 w-2.5 h-2.5 bg-amber-500 border-2 border-[#0b0b0c] rounded-full z-10"></div>' : '') +
        '</div>' +
        '<div class="min-w-0 flex-1 pr-2">' +
          '<h5 class="text-xs font-bold text-white truncate">' + name + '</h5>' +
          '<p class="text-[10px] text-gray-400 font-mono-meta truncate">' + campus + '</p>' +
        '</div>' +
      '</div>' +
      '<button type="button" class="px-2.5 py-1 bg-neutral-900 hover:bg-amber-500 hover:text-black border border-neutral-800 text-gray-300 text-[10px] font-mono-meta font-bold rounded-lg transition cursor-pointer flex-shrink-0">CHAT</button>';

    row.addEventListener('click', function() {
      openChatThread(c.id, rawName, '@' + rawHandle, avatarSrc, isOnline, rawCampus);
    });

    container.appendChild(row);
  });
}

function handleChatSearchInput(e) {
  var val = e.target.value;
  var clearBtn = document.getElementById('chatSearchClearBtn');
  if (clearBtn) {
    if (val) {
      clearBtn.classList.remove('hidden');
    } else {
      clearBtn.classList.add('hidden');
    }
  }

  var query = val.trim().toLowerCase();

  if (chatHomeCurrentState === 'newmsg') {
    renderChatConnections(cachedChatConnections, query);
  } else {
    if (typeof _syncChatInboxCacheOwner === 'function') _syncChatInboxCacheOwner();
    // If user has conversations, filter them
    if (cachedChatConversations.length > 0) {
      renderChatConversations(cachedChatConversations, query);
    } else if (query) {
      // If 0 conversations but user is typing to search someone, switch to State C and search connections
      setChatHomeState('newmsg');
      if (cachedChatConnections.length === 0) {
        loadChatConnections().then(function() {
          renderChatConnections(cachedChatConnections, query);
        });
      } else {
        renderChatConnections(cachedChatConnections, query);
      }
    }
  }
}
window.handleChatSearchInput = handleChatSearchInput;

function clearChatSearch() {
  var searchInput = document.getElementById('chatSearchInput');
  if (searchInput) {
    searchInput.value = '';
    searchInput.focus();
  }
  var clearBtn = document.getElementById('chatSearchClearBtn');
  if (clearBtn) clearBtn.classList.add('hidden');

  if (chatHomeCurrentState === 'newmsg') {
    renderChatConnections(cachedChatConnections, '');
  } else {
    if (typeof _syncChatInboxCacheOwner === 'function') _syncChatInboxCacheOwner();
    if (cachedChatConversations.length > 0) {
      setChatHomeState('populated');
      renderChatConversations(cachedChatConversations, '');
    } else {
      setChatHomeState('empty');
    }
  }
}
window.clearChatSearch = clearChatSearch;

function openChatThread(userId, name, handle, avatarUrl, isOnline, campus) {
  if (window.KandidObservability && typeof window.KandidObservability.captureEvent === 'function') {
    window.KandidObservability.captureEvent('chat_opened', {
      conversation_type: 'direct'
    });
  }
  state.activeChatUser = userId;
  state.activeChatPartner = {
    id: userId,
    name: name || 'Kindid Member',
    handle: handle ? (handle.startsWith('@') ? handle : '@' + handle) : '@member',
    avatarUrl: avatarUrl || '',
    isOnline: !!isOnline,
    campus: campus || ''
  };

  if (typeof closeChatPhotoViewer === 'function') {
    closeChatPhotoViewer();
  }

  // Synchronously wipe chat container DOM to prevent old friend messages from lingering
  var historyContainer = document.getElementById('chatMessageHistoryV2');
  if (historyContainer) {
    var oldImgs = historyContainer.querySelectorAll('img.chat-attachment-img[data-media-url]');
    oldImgs.forEach(function(img) {
      var rawUrl = img.dataset.mediaUrl;
      if (rawUrl && typeof ChatPhotoCache !== 'undefined') ChatPhotoCache.releaseConsumer(rawUrl);
      img.removeAttribute('src');
      img.removeAttribute('data-blob-url');
    });
    delete historyContainer.dataset.msgSig;
    // loadChatMessages() paints the local cache (or the loading state) in the
    // same synchronous turn, so do not flash a spinner for cached threads.
    historyContainer.innerHTML = '';
  }
  if (typeof ChatPhotoCache !== 'undefined') {
    ChatPhotoCache.clearAll(false);
  }

  clearChatReplyTo();
  closeChatAttachmentMenu();
  closeChatActionMenu();
  closeChatReactionSheet();
  closeChatMomentPicker();

  var headerAvatar = document.getElementById('headerChatAvatar');
  var headerName = document.getElementById('headerChatName');
  var headerHandle = document.getElementById('headerChatHandle');
  var headerCampus = document.getElementById('headerChatCampus');

  if (headerAvatar) {
    var parentDiv = headerAvatar.parentNode;
    var rawN = state.activeChatPartner.name || state.activeChatPartner.handle || 'U';
    var initialLetter = escapeHtml(rawN.charAt(0).toUpperCase());

    var existingFb = parentDiv.querySelector('.avatar-fb-text');
    if (existingFb) parentDiv.removeChild(existingFb);

    if (avatarUrl && avatarUrl.trim() && !avatarUrl.includes('api.dicebear.com')) {
      headerAvatar.onerror = function() {
        this.style.display = 'none'; this.removeAttribute('src');
        if (!parentDiv.querySelector('.avatar-fb-text')) {
          var fb = document.createElement('div');
          fb.className = 'avatar-fb-text absolute inset-0 w-full h-full flex items-center justify-center bg-neutral-900 text-amber-500 font-bold text-[13px] font-mono-tag';
          fb.textContent = initialLetter;
          parentDiv.appendChild(fb);
        }
      };
      headerAvatar.onload = function() { this.style.display = 'block'; };
      headerAvatar.src = avatarUrl;
    } else {
      headerAvatar.style.display = 'none';
      headerAvatar.removeAttribute('src');
      var fb = document.createElement('div');
      fb.className = 'avatar-fb-text absolute inset-0 w-full h-full flex items-center justify-center bg-neutral-900 text-amber-500 font-bold text-[13px] font-mono-tag';
      fb.textContent = initialLetter;
      parentDiv.appendChild(fb);
    }
  }
  if (headerName) {
    headerName.textContent = state.activeChatPartner.name;
  }
  if (headerCampus) {
    if (campus) {
      headerCampus.textContent = campus;
      headerCampus.classList.remove('hidden');
    } else {
      headerCampus.classList.add('hidden');
    }
  }
  if (headerHandle) {
    headerHandle.textContent = state.activeChatPartner.handle;
  }

  switchScreenView('chat-conversation');
  loadChatMessages(userId);
  checkChatUnreadBadge();
}
window.openChatThread = openChatThread;

function viewChatPartnerProfile() {
  if (state.activeChatUser) {
    openUserProfile(state.activeChatUser);
  }
}
window.viewChatPartnerProfile = viewChatPartnerProfile;

function openChatActionMenu() {
  var modal = document.getElementById('chatActionSheetModal');
  if (!modal) return;
  var targetUid = state.activeChatUser || state.activePeerUserId;
  var partner = state.activeChatPartner;
  if (!partner && state.activePeerUser) {
    partner = {
      id: state.activePeerUser.id,
      name: state.activePeerUser.name || 'User',
      handle: state.activePeerUser.handle ? (state.activePeerUser.handle.startsWith('@') ? state.activePeerUser.handle : '@' + state.activePeerUser.handle) : '@user',
      avatarUrl: state.activePeerUser.avatar_url || ''
    };
  }
  partner = partner || { name: 'Kindid Member', handle: '@member', avatarUrl: '' };

  var av = document.getElementById('chatActionAvatar');
  var nm = document.getElementById('chatActionName');
  var hd = document.getElementById('chatActionHandle');
  if (av) {
    if (partner.avatarUrl && partner.avatarUrl.trim() && !partner.avatarUrl.includes('api.dicebear.com')) {
      av.onerror = function() { this.style.display = 'none'; this.removeAttribute('src'); };
      av.onload = function() { this.style.display = 'block'; };
      av.src = partner.avatarUrl;
    } else {
      av.style.display = 'none';
      av.removeAttribute('src');
    }
  }
  if (nm) nm.textContent = partner.name;
  if (hd) hd.textContent = partner.handle;

  var mutedList = JSON.parse(localStorage.getItem('kandid_muted_convs') || '[]');
  var isMuted = targetUid && mutedList.includes(targetUid);
  var muteBtnText = document.getElementById('chatMuteBtnText');
  if (muteBtnText) {
    muteBtnText.textContent = isMuted ? 'Unmute Notifications' : 'Mute Notifications';
  }

  modal.classList.remove('hidden');
  modal.style.display = 'flex';
}
window.openChatActionMenu = openChatActionMenu;

function closeChatActionMenu() {
  var modal = document.getElementById('chatActionSheetModal');
  if (modal) {
    modal.classList.add('hidden');
    modal.style.display = 'none';
  }
}
window.closeChatActionMenu = closeChatActionMenu;

function toggleChatMute(targetId) {
  var uid = targetId || state.activeChatUser || state.activePeerUserId || (state.activeChatPartner && state.activeChatPartner.id) || (state.activePeerUser && state.activePeerUser.id);
  if (!uid) {
    showToast('No user selected');
    return;
  }
  var mutedList = JSON.parse(localStorage.getItem('kandid_muted_convs') || '[]');
  var idx = mutedList.indexOf(uid);
  if (idx > -1) {
    mutedList.splice(idx, 1);
    showToast('Notifications unmuted');
  } else {
    mutedList.push(uid);
    showToast('Notifications muted 🔕');
  }
  localStorage.setItem('kandid_muted_convs', JSON.stringify(mutedList));
  var isMuted = mutedList.includes(uid);
  var chatMuteText = document.getElementById('chatMuteBtnText');
  if (chatMuteText) chatMuteText.textContent = isMuted ? 'Unmute Notifications' : 'Mute Notifications';
  var profileMuteText = document.getElementById('profileMuteBtnText');
  if (profileMuteText) profileMuteText.textContent = isMuted ? 'Unmute Notifications' : 'Mute Notifications';
}
window.toggleChatMute = toggleChatMute;

function openChatPrivacyScreen() {
  if (state.activeChatPartner) {
    var handle = state.activeChatPartner.handle || '@user';
    var blockTitle = document.getElementById('chatPrivacyBlockPromptTitle');
    if (blockTitle) {
      blockTitle.textContent = 'Block ' + (handle.startsWith('@') ? handle : ('@' + handle)) + '?';
    }
  }
  switchScreenView('chat-privacy');
}
window.openChatPrivacyScreen = openChatPrivacyScreen;

function closeChatPrivacyScreen() {
  switchScreenView('chat-conversation');
}
window.closeChatPrivacyScreen = closeChatPrivacyScreen;

function openChatPrivacyModal(type) {
  var container = document.getElementById('chatPrivacyModalContainer');
  var sheetBlock = document.getElementById('chatPrivacySheetBlock');
  var sheetReport = document.getElementById('chatPrivacySheetReport');
  var sheetSignout = document.getElementById('chatPrivacySheetSignout');
  if (!container) return;

  if (sheetBlock) { sheetBlock.classList.add('hidden'); sheetBlock.style.display = 'none'; }
  if (sheetReport) { sheetReport.classList.add('hidden'); sheetReport.style.display = 'none'; }
  if (sheetSignout) { sheetSignout.classList.add('hidden'); sheetSignout.style.display = 'none'; }

  var partner = state.activeChatPartner || state.activePeerUser;
  var handle = partner ? (partner.handle || partner.username || '@user') : '@user';
  if (!handle.startsWith('@')) handle = '@' + handle;

  if (type === 'block') {
    var blockTitle = document.getElementById('chatPrivacyBlockPromptTitle');
    if (blockTitle) {
      blockTitle.textContent = 'Block ' + handle + '?';
    }
    if (sheetBlock) {
      sheetBlock.classList.remove('hidden');
      sheetBlock.style.display = 'block';
    }
  } else if (type === 'report') {
    if (sheetReport) {
      sheetReport.classList.remove('hidden');
      sheetReport.style.display = 'block';
    }
  } else if (type === 'signout') {
    if (sheetSignout) {
      sheetSignout.classList.remove('hidden');
      sheetSignout.style.display = 'block';
    }
  }

  container.classList.remove('hidden');
  container.style.display = 'flex';
}
window.openChatPrivacyModal = openChatPrivacyModal;

function closeChatPrivacyModal() {
  var container = document.getElementById('chatPrivacyModalContainer');
  var sheetBlock = document.getElementById('chatPrivacySheetBlock');
  var sheetReport = document.getElementById('chatPrivacySheetReport');
  var sheetSignout = document.getElementById('chatPrivacySheetSignout');
  if (container) {
    container.classList.add('hidden');
    container.style.display = 'none';
  }
  if (sheetBlock) { sheetBlock.classList.add('hidden'); sheetBlock.style.display = 'none'; }
  if (sheetReport) { sheetReport.classList.add('hidden'); sheetReport.style.display = 'none'; }
  if (sheetSignout) { sheetSignout.classList.add('hidden'); sheetSignout.style.display = 'none'; }
  var bBtn = document.getElementById('chatPrivacyConfirmBlockBtn');
  if (bBtn) { bBtn.disabled = false; bBtn.textContent = 'BLOCK'; }
  var rBtn = document.getElementById('chatPrivacyConfirmReportBtn');
  if (rBtn) { rBtn.disabled = false; rBtn.textContent = 'SUBMIT REPORT'; }
}
window.closeChatPrivacyModal = closeChatPrivacyModal;

async function executeChatPrivacyBlock() {
  var targetUserId = state.activeChatUser || state.activePeerUserId || (state.activeChatPartner && state.activeChatPartner.id) || (state.activePeerUser && state.activePeerUser.id);
  if (!targetUserId) {
    showToast('No user selected to block');
    closeChatPrivacyModal();
    return;
  }
  var btn = document.getElementById('chatPrivacyConfirmBlockBtn');
  if (btn) { btn.disabled = true; btn.textContent = 'BLOCKING...'; }
  try {
    var res = await apiRequest('/api/chat/block', {
      method: 'POST',
      body: JSON.stringify({ targetUserId: targetUserId })
    });
    if (res && res.success) {
      if (window.KandidObservability && typeof window.KandidObservability.captureEvent === 'function') {
        window.KandidObservability.captureEvent('block_action', { action: 'block' });
      }
      closeChatPrivacyModal();
      showToast('User blocked');
      if (state.activeScreen === 'peer-profile') {
        handlePeerProfileBack();
      } else {
        switchScreenView('chat-home');
        loadChatConversations();
      }
    } else {
      showToast(res ? (res.error || 'Failed to block user') : 'Failed to block user');
    }
  } catch (err) {
    showToast('Failed to block user. Please try again.');
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = 'BLOCK'; }
  }
}
window.executeChatPrivacyBlock = executeChatPrivacyBlock;

async function executeChatPrivacyReport() {
  var targetUserId = state.activeChatUser || state.activePeerUserId || (state.activeChatPartner && state.activeChatPartner.id) || (state.activePeerUser && state.activePeerUser.id);
  if (!targetUserId) {
    showToast('No user selected to report');
    closeChatPrivacyModal();
    return;
  }
  var btn = document.getElementById('chatPrivacyConfirmReportBtn');
  var selectedRadio = document.querySelector('input[name="chat-report-reason"]:checked');
  var reason = selectedRadio ? selectedRadio.value : 'Harassment';
  if (btn) { btn.disabled = true; btn.textContent = 'SUBMITTING...'; }
  try {
    var res = await apiRequest('/api/chat/report', {
      method: 'POST',
      body: JSON.stringify({
        reportedUserId: targetUserId,
        reason: reason,
        details: 'Reported via Safety & Privacy action sheet'
      })
    });
    if (res && res.success) {
      if (window.KandidObservability && typeof window.KandidObservability.captureEvent === 'function') {
        window.KandidObservability.captureEvent('report_submitted', {
          target_type: 'user',
          reason_category: String(reason || 'harassment').toLowerCase()
        });
      }
      closeChatPrivacyModal();
      showToast('Report submitted. Safety team will review.');
    } else {
      showToast(res ? (res.error || 'Failed to submit report') : 'Failed to submit report');
    }
  } catch (err) {
    showToast('Failed to submit report. Please try again.');
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = 'SUBMIT REPORT'; }
  }
}
window.executeChatPrivacyReport = executeChatPrivacyReport;

async function executeChatPrivacySignout() {
  var btn = document.getElementById('chatPrivacyConfirmSignoutBtn');
  if (btn) { btn.disabled = true; btn.textContent = 'SIGNING OUT...'; }
  try {
    await apiRequest('/api/auth/logout', { method: 'POST' });
  } catch (e) {}
  closeChatPrivacyModal();
  logoutUser();
}
window.executeChatPrivacySignout = executeChatPrivacySignout;

function promptChatReport() {
  openChatPrivacyModal('report');
}
window.promptChatReport = promptChatReport;

function promptChatBlock() {
  openChatPrivacyModal('block');
}
window.promptChatBlock = promptChatBlock;

// Reply banner management
function setChatReplyTo(msgId, authorName, textSnippet) {
  state.activeChatReplyTo = {
    id: msgId,
    authorName: authorName || 'Kindid Member',
    content: textSnippet || 'Quoted message'
  };
  var banner = document.getElementById('chatReplyBanner');
  var authorEl = document.getElementById('chatReplyAuthor');
  var snippetEl = document.getElementById('chatReplySnippet');
  if (authorEl) authorEl.textContent = 'Replying to ' + state.activeChatReplyTo.authorName;
  if (snippetEl) snippetEl.textContent = state.activeChatReplyTo.content;
  if (banner) {
    banner.classList.remove('hidden');
    banner.classList.add('flex');
  }
  var input = document.getElementById('chatComposerInput');
  if (input) input.focus();
}
window.setChatReplyTo = setChatReplyTo;

function clearChatReplyTo() {
  state.activeChatReplyTo = null;
  var banner = document.getElementById('chatReplyBanner');
  if (banner) {
    banner.classList.add('hidden');
    banner.classList.remove('flex');
  }
}
window.clearChatReplyTo = clearChatReplyTo;

function handleChatReplyClick(msgId) {
  var targetMsg = (state.chatLoadedMessages || []).find(function(m) { return m.id === msgId; });
  if (!targetMsg) return;
  var myUid = String(getActiveUserId() || '').toLowerCase();
  var isMe = String(targetMsg.sender_id || '').toLowerCase() === myUid;
  var name = isMe ? 'You' : (state.activeChatPartner ? state.activeChatPartner.name : 'Kindid Member');
  var snippet = targetMsg.content || (targetMsg.message_type === 'photo' ? 'Photo' : 'Moment');
  setChatReplyTo(targetMsg.id, name, snippet);
}
window.handleChatReplyClick = handleChatReplyClick;

// Reactions sheet management
function openChatReactionSheet(msgId) {
  state.targetReactionMsgId = msgId;
  var modal = document.getElementById('chatReactionSheetModal');
  if (modal) {
    modal.classList.remove('hidden');
    modal.classList.add('flex');
  }
}
window.openChatReactionSheet = openChatReactionSheet;

function closeChatReactionSheet() {
  state.targetReactionMsgId = null;
  var modal = document.getElementById('chatReactionSheetModal');
  if (modal) {
    modal.classList.add('hidden');
    modal.classList.remove('flex');
  }
}
window.closeChatReactionSheet = closeChatReactionSheet;

async function submitMessageReaction(emoji) {
  if (!state.targetReactionMsgId) return;
  var msgId = state.targetReactionMsgId;
  closeChatReactionSheet();
  await toggleChatReaction(msgId, emoji);
}
window.submitMessageReaction = submitMessageReaction;

function replyToTargetReactionMessage() {
  if (!state.targetReactionMsgId || !state.chatLoadedMessages) {
    closeChatReactionSheet();
    return;
  }
  var msgId = state.targetReactionMsgId;
  var targetMsg = state.chatLoadedMessages.find(function(m){ return m.id === msgId; });
  closeChatReactionSheet();
  if (targetMsg) {
    var myUid = getActiveUserId();
    var isMe = targetMsg.sender_id === myUid;
    var name = isMe ? 'You' : (state.activeChatPartner ? state.activeChatPartner.name : 'Kindid Member');
    var snippet = targetMsg.content || (targetMsg.message_type === 'photo' ? 'Photo' : 'Moment');
    setChatReplyTo(targetMsg.id, name, snippet);
  }
}
window.replyToTargetReactionMessage = replyToTargetReactionMessage;

async function toggleChatReaction(msgId, emoji) {
  try {
    var res = await apiRequest('/api/chat/reactions', {
      method: 'POST',
      body: JSON.stringify({
        message_id: msgId,
        emoji: emoji
      })
    });
    if (res && res.success) {
      await loadChatMessages(state.activeChatUser, true);
    }
  } catch (err) {
    console.error('Reaction error:', err);
  }
}
window.toggleChatReaction = toggleChatReaction;

// Attachment drawer management
function toggleChatAttachmentMenu() {
  var menu = document.getElementById('chatAttachmentMenu');
  if (menu) {
    menu.classList.toggle('hidden');
  }
}
window.toggleChatAttachmentMenu = toggleChatAttachmentMenu;

function closeChatAttachmentMenu() {
  var menu = document.getElementById('chatAttachmentMenu');
  if (menu) {
    menu.classList.add('hidden');
  }
}
window.closeChatAttachmentMenu = closeChatAttachmentMenu;

function triggerChatPhotoUpload() {
  closeChatAttachmentMenu();
  var fileInp = document.getElementById('chatPhotoFileInput');
  if (fileInp) fileInp.click();
}
window.triggerChatPhotoUpload = triggerChatPhotoUpload;

async function handleChatPhotoSelected(event) {
  var file = event.target.files && event.target.files[0];
  if (!file) return;
  event.target.value = '';

  if (!state.activeChatUser) {
    showToast('Select a conversation first');
    return;
  }

  if (file.size > 10 * 1024 * 1024) {
    showToast('Photo must be smaller than 10MB');
    return;
  }

  showToast('Uploading attachment...');
  var reader = new FileReader();
  reader.onload = async function(e) {
    var base64Data = e.target.result;
    try {
      var uploadRes = await apiRequest('/api/chat/attachments', {
        method: 'POST',
        _timeout: 20000,
        body: JSON.stringify({
          partner_id: state.activeChatUser,
          data: base64Data,
          mime_type: file.type || 'image/jpeg'
        })
      });

      if (!uploadRes || !uploadRes.success || !uploadRes.attachment) {
        showToast(uploadRes ? uploadRes.error : 'Attachment upload failed');
        return;
      }

      var replyId = state.activeChatReplyTo ? state.activeChatReplyTo.id : null;
      clearChatReplyTo();

      var sendRes = await apiRequest('/api/chat/send', {
        method: 'POST',
        body: JSON.stringify({
          receiverId: state.activeChatUser,
          message_type: 'photo',
          media_url: uploadRes.attachment.url,
          content: 'Sent a photo',
          reply_to_id: replyId
        })
      });

      if (sendRes && sendRes.success) {
        if (typeof _syncSentChatMessageToInbox === 'function' && sendRes.message) {
          _syncSentChatMessageToInbox(state.activeChatUser, sendRes.message, state.activeChatPartner);
        }
        showToast('Photo sent 🔒');
        await loadChatMessages(state.activeChatUser, false);
      } else {
        showToast('Failed to send photo');
      }
    } catch (err) {
      console.error('Chat photo upload error:', err);
      showToast('Error uploading photo');
    }
  };
  reader.readAsDataURL(file);
}
window.handleChatPhotoSelected = handleChatPhotoSelected;

// Moment picker modal management
async function openChatMomentPicker() {
  var modal = document.getElementById('chatMomentPickerModal');
  var grid = document.getElementById('chatMomentPickerGrid');
  if (!modal || !grid) return;

  grid.innerHTML = '<div class="col-span-3 text-center py-8 text-zinc-500 font-mono-tag text-xs">Loading moments...</div>';
  modal.classList.remove('hidden');
  modal.classList.add('flex');

  try {
    var res = await apiRequest('/api/feed?circle=all');
    var moments = (res && res.moments) ? res.moments : [];
    if (!moments.length) {
      grid.innerHTML = '<div class="col-span-3 text-center py-8 text-zinc-500 font-mono-tag text-xs">No moments found to share</div>';
      return;
    }
    grid.innerHTML = '';
    moments.slice(0, 15).forEach(function(m) {
      var item = document.createElement('div');
      item.className = 'aspect-[3/4] bg-zinc-900 rounded-xl overflow-hidden border border-zinc-800 relative cursor-pointer group hover:border-amber-500 transition-all';
      item.onclick = function() {
        shareMomentToActiveChat(m.id);
      };
      var imgUrl = m.image_url || m.main_img || '';
      item.innerHTML =
        '<img src="' + escapeHtml(imgUrl) + '" class="w-full h-full object-cover group-hover:scale-105 transition-transform">' +
        '<div class="absolute inset-0 bg-gradient-to-t from-black/80 via-transparent to-black/20 p-1.5 flex flex-col justify-between">' +
          '<span class="text-[8px] font-mono-tag text-amber-400 font-bold uppercase truncate">' + escapeHtml(m.campus || 'CAMPUS') + '</span>' +
          '<span class="text-[8px] text-zinc-200 line-clamp-1 font-sans">' + escapeHtml(m.caption || '') + '</span>' +
        '</div>';
      grid.appendChild(item);
    });
  } catch (err) {
    grid.innerHTML = '<div class="col-span-3 text-center py-8 text-red-400 font-mono-tag text-xs">Failed to load moments</div>';
  }
}
window.openChatMomentPicker = openChatMomentPicker;

function closeChatMomentPicker() {
  var modal = document.getElementById('chatMomentPickerModal');
  if (modal) {
    modal.classList.add('hidden');
    modal.classList.remove('flex');
  }
}
window.closeChatMomentPicker = closeChatMomentPicker;

async function shareMomentToActiveChat(momentId) {
  if (!state.activeChatUser || !momentId) return;
  closeChatMomentPicker();
  showToast('Sharing moment...');
  try {
    var replyId = state.activeChatReplyTo ? state.activeChatReplyTo.id : null;
    clearChatReplyTo();
    var res = await apiRequest('/api/chat/send', {
      method: 'POST',
      body: JSON.stringify({
        receiverId: state.activeChatUser,
        message_type: 'moment',
        moment_id: momentId,
        content: 'Shared a Moment',
        reply_to_id: replyId
      })
    });
    if (res && res.success) {
      if (typeof _syncSentChatMessageToInbox === 'function' && res.message) {
        _syncSentChatMessageToInbox(state.activeChatUser, res.message, state.activeChatPartner);
      }
      showToast('Moment shared to conversation ✨');
      await loadChatMessages(state.activeChatUser, false);
    } else {
      showToast(res ? res.error : 'Failed to share moment');
    }
  } catch (err) {
    console.error('Share moment error:', err);
    showToast('Failed to share moment');
  }
}
window.shareMomentToActiveChat = shareMomentToActiveChat;

async function loadChatMessages(userId, isSilent = false) {
  var container = document.getElementById('chatMessageHistoryV2');
  if (!container) return;
  // Only the poll is gated. An explicit load (open / send / read) must always
  // run and supersedes any in-flight poll through chatLoadToken.
  if (isSilent) {
    if (_chatPollState.threadInFlight) return;
    _chatPollState.threadInFlight = true;
  }

  var loadToken = (state.chatLoadToken || 0) + 1;
  state.chatLoadToken = loadToken;

  // Local limits. Declared here so this function stays self-contained.
  var CHAT_FULL_SYNC_MS = 15000;   // a full page this often keeps receipts fresh
  var CHAT_SYNC_MAX_PAGES = 8;     // bounded work per poll; the cursor resumes
  var CHAT_LOADED_MAX = 400;       // overflow moves into history, never dropped

  // ── local helpers ────────────────────────────────────────────────────
  function chatSortKeyOf(m) {
    return String((m && m.created_at) || '') + '\u0000' + String((m && m.id) || '');
  }
  function sortChatMessages(list) {
    return (list || []).slice().sort(function(a, b) {
      var ka = chatSortKeyOf(a);
      var kb = chatSortKeyOf(b);
      return ka < kb ? -1 : (ka > kb ? 1 : 0);
    });
  }
  function indexById(list) {
    var map = {};
    (list || []).forEach(function(m) {
      if (m && m.id) map[String(m.id)] = m;
    });
    return map;
  }
  function valuesOf(map) {
    return Object.keys(map).map(function(k) { return map[k]; });
  }
  function newestOf(list) {
    var newest = null;
    (list || []).forEach(function(m) {
      if (!m || !m.id) return;
      if (!newest || chatSortKeyOf(m) > chatSortKeyOf(newest)) newest = m;
    });
    return newest;
  }
  function hiddenLedger() {
    if (!Array.isArray(state.chatHiddenIds)) state.chatHiddenIds = [];
    return state.chatHiddenIds;
  }
  function isHiddenId(id) {
    return hiddenLedger().indexOf(String(id)) !== -1;
  }
  function rememberHidden(id) {
    var key = String(id || '');
    if (!key) return;
    var ledger = hiddenLedger();
    if (ledger.indexOf(key) === -1) ledger.push(key);
  }
  function forgetHidden(id) {
    var key = String(id || '');
    var ledger = hiddenLedger();
    var at = ledger.indexOf(key);
    if (at !== -1) ledger.splice(at, 1);
  }
  function messageNode(id) {
    if (!container || typeof container.querySelector !== 'function') return null;
    return container.querySelector('[data-msg-id="' + String(id).replace(/"/g, '\\"') + '"]');
  }
  function removeMessageNode(id) {
    var node = messageNode(id);
    if (node && typeof node.remove === 'function') node.remove();
  }
  // Deletions the server reported for ids we asked about. Both stores and the
  // DOM lose the message; the id enters the cache ledger so a later hydration
  // cannot bring it back.
  function applyDeletedIds(deleted) {
    if (!Array.isArray(deleted) || !deleted.length) return 0;
    var drop = {};
    deleted.forEach(function(id) {
      var key = String(id || '');
      if (!key) return;
      drop[key] = true;
      rememberHidden(key);
      removeMessageNode(key);
    });
    var beforeLoaded = (state.chatLoadedMessages || []).length;
    var beforeOlder = (state.chatOlderMessages || []).length;
    state.chatLoadedMessages = (state.chatLoadedMessages || []).filter(function(m) {
      return !(m && m.id && drop[String(m.id)]);
    });
    state.chatOlderMessages = (state.chatOlderMessages || []).filter(function(m) {
      return !(m && m.id && drop[String(m.id)]);
    });
    return (beforeLoaded - state.chatLoadedMessages.length) +
           (beforeOlder - state.chatOlderMessages.length);
  }
  // Delete-for-everyone rewrites. The stores take the server's representation
  // and only the affected bubbles are re-rendered in place.
  function applyTombstones(list) {
    if (!Array.isArray(list) || !list.length) return 0;
    var patches = {};
    list.forEach(function(m) {
      if (m && m.id) patches[String(m.id)] = m;
    });
    var applied = 0;
    function patchStore(store) {
      return (store || []).map(function(m) {
        if (!m || !m.id) return m;
        var update = patches[String(m.id)];
        if (!update) return m;
        applied++;
        return update;
      });
    }
    var loaded = patchStore(state.chatLoadedMessages);
    var older = patchStore(state.chatOlderMessages);
    if (!applied) return 0;
    state.chatLoadedMessages = loaded;
    state.chatOlderMessages = older;
    list.forEach(function(m) {
      if (!m || !m.id) return;
      var old = messageNode(m.id);
      if (!old || typeof renderChatMessages !== 'function') return;
      if (typeof document.createElement !== 'function') { tombPatchFailed = true; return; }
      var scratch = document.createElement('div');
      renderChatMessages(scratch, [m], { append: true, lastDateGroup: null });
      var fresh = scratch.querySelector && scratch.querySelector('[data-msg-id="' + String(m.id).replace(/"/g, '\\"') + '"]');
      if (fresh && old.parentNode && typeof old.replaceWith === 'function') old.replaceWith(fresh);
      else tombPatchFailed = true;
    });
    return applied;
  }
  // One place decides the scroll target, so the delta and full paths cannot
  // disagree and neither yanks a reader who is up in older history.
  function applyChatScrollTarget() {
    if (wasNearBottom) {
      container.scrollTop = container.scrollHeight;
    } else {
      container.scrollTop = prevScrollTop;
    }
  }
  // Ids sent for reconciliation: newest first from both stores, capped at the
  // server contract, with a rotating window so a long thread is covered over
  // successive polls instead of only its newest slice.
  function knownIdsForPoll() {
    var ids = [];
    var seen = {};
    function push(m) {
      if (!m || !m.id) return;
      var key = String(m.id);
      if (seen[key] || isHiddenId(key)) return;
      seen[key] = true;
      ids.push(key);
    }
    sortChatMessages(state.chatLoadedMessages || []).reverse().forEach(push);
    sortChatMessages(state.chatOlderMessages || []).reverse().forEach(push);
    if (ids.length <= 100) return ids;
    var offset = (state.chatKnownRotation || 0) % ids.length;
    state.chatKnownRotation = offset + 100;
    var windowIds = [];
    for (var i = 0; i < 100; i++) windowIds.push(ids[(offset + i) % ids.length]);
    return windowIds;
  }

  var tombPatchFailed = false;

  // Reset the older-history cache when opening a different conversation, or
  // when the thread container was cleared before a re-open.
  var needsCacheHydration = !isSilent && (!container.children.length || container.innerText.includes('LOADING'));
  var isNewConversation = (state.chatOlderForUser !== userId) || needsCacheHydration;
  var cachedMessages = [];
  if (isNewConversation) {
    state.chatOlderForUser = userId;
    state.chatOlderMessages = [];
    state.chatHasMore = true;
    state.chatOldestId = null;
    state.chatOlderLoading = false;
    state.chatLastReadReceipt = null;
    state.chatOlderError = false;
    state.chatOlderAttempts = 0;
    state.chatOlderRetryAt = 0;
    // A new conversation renegotiates the sync capability and starts without a
    // committed cursor. The ledger comes from this conversation's own cache.
    state.chatSyncProtocol = 0;
    state.chatNewestId = null;
    state.chatNewestCreatedAt = '';
    state.chatKnownRotation = 0;
    state.chatLastFullSyncAt = 0;
    if (typeof readChatCacheHidden === 'function') {
      state.chatHiddenIds = readChatCacheHidden(userId);
    } else {
      state.chatHiddenIds = Array.isArray(state.chatHiddenIds) ? state.chatHiddenIds.slice() : [];
    }
    if (state.chatOlderRetryTimer) {
      clearTimeout(state.chatOlderRetryTimer);
      state.chatOlderRetryTimer = null;
    }
    delete container.dataset.msgSig;
    delete container.dataset.receiptSig;

    cachedMessages = readChatCache(userId);
    state.chatLoadedMessages = cachedMessages.length ? cachedMessages : [];
    state.chatMyId = String(getActiveUserId() || '').toLowerCase();
    state.chatPartnerId = String(userId || '').toLowerCase();

    if (!isSilent) {
      if (cachedMessages.length) {
        // Local-first: paint the last known conversation synchronously, then
        // reconcile with the server page without showing a loading spinner.
        state.chatOldestId = cachedMessages[0].id;
        state.chatHasMore = false;
        container.innerHTML = '';
        renderChatMessages(container, cachedMessages);
        container.dataset.msgSig = chatMessagesSignature(cachedMessages);
        container.dataset.receiptSig = chatReceiptSignature(cachedMessages);
        scrollChatToBottom(container);
      } else {
        container.innerHTML = '<div class="text-center py-8 text-[10px] text-zinc-500 font-mono-tag tracking-wider animate-pulse flex items-center justify-center gap-2"><span>🔒 PRIVATE CONVERSATION</span><span>•</span><span>LOADING...</span></div>';
      }
    }
  } else if (!isSilent && (!container.children.length || container.innerText.includes('LOADING'))) {
      container.innerHTML = '<div class="text-center py-8 text-[10px] text-zinc-500 font-mono-tag tracking-wider animate-pulse flex items-center justify-center gap-2"><span>🔒 PRIVATE CONVERSATION</span><span>•</span><span>LOADING...</span></div>';
  }

  var priorMessages = state.chatLoadedMessages || [];

  // A delta poll needs a negotiated capability, a committed cursor that is
  // still in this conversation, and a recent full page so read receipts on
  // older messages keep flowing.
  var deltaCursor = null;
  var fullRefreshDue = (Date.now() - (state.chatLastFullSyncAt || 0)) >= CHAT_FULL_SYNC_MS;
  if (isSilent && !isNewConversation && !fullRefreshDue &&
      (state.chatSyncProtocol || 0) >= 1 && state.chatNewestId) {
    var cursorKnown = (state.chatLoadedMessages || []).some(function(m) {
      return m && String(m.id) === String(state.chatNewestId);
    });
    if (cursorKnown) {
      deltaCursor = { id: String(state.chatNewestId), created_at: String(state.chatNewestCreatedAt || '') };
    }
  }

  var myUid = getActiveUserId();
  var requestSuffix = '';
  if (deltaCursor) {
    var knownIds = knownIdsForPoll();
    requestSuffix = '&after_id=' + encodeURIComponent(deltaCursor.id);
    if (deltaCursor.created_at) {
      requestSuffix += '&boundary=' + encodeURIComponent(deltaCursor.created_at);
    }
    if (knownIds.length) {
      requestSuffix += '&known_ids=' + encodeURIComponent(knownIds.join(','));
    }
  }

  var data = null;
  var collected = [];
  var collectedIds = {};
  var sawSync = false;
  var deletedFromServer = [];
  var tombstonesFromServer = [];
  var pages = 0;
  try {
    while (true) {
      var pageData = null;
      try {
        pageData = await apiRequest('/api/chat/messages?chat_id=' + encodeURIComponent(userId) + '&user_id=' + encodeURIComponent(myUid) + '&limit=50' + requestSuffix);
      } catch (e) {
        pageData = null;
      }
      pages++;
      if (!pageData || pageData.success !== true || !Array.isArray(pageData.messages)) {
        if (!data) data = pageData;
        break;
      }
      if (!data) data = pageData;
      if (pageData.sync && pageData.sync.protocol >= 1) sawSync = true;
      if (pages === 1) {
        if (Array.isArray(pageData.deleted_ids)) deletedFromServer = pageData.deleted_ids;
        if (Array.isArray(pageData.tombstones)) tombstonesFromServer = pageData.tombstones;
      }
      pageData.messages.forEach(function(m) {
        if (!m || !m.id) return;
        var key = String(m.id);
        if (collectedIds[key]) return;
        collectedIds[key] = true;
        collected.push(m);
      });
      if (!deltaCursor || pageData.has_more !== true) break;
      if (pages >= CHAT_SYNC_MAX_PAGES) {
        // Bounded work per poll. The committed cursor is the newest message we
        // actually hold, so the next tick resumes exactly here: no message is
        // discarded, only deferred.
        console.warn('[Chat] sync page limit reached; resuming from the committed cursor next poll');
        break;
      }
      var pageTail = newestOf(collected);
      if (!pageTail) break;
      // Follow-up pages use the strict keyset (no boundary re-scan) so paging
      // always advances.
      requestSuffix = '&after_id=' + encodeURIComponent(pageTail.id);
    }
  } finally {
    if (isSilent) _chatPollState.threadInFlight = false;
  }

  // Guard against race conditions when switching conversations or when a newer
  // load (for example the 2.5s silent refresh) has already superseded this one.
  // The cursor is only committed below, after this check.
  if (state.activeChatUser !== userId || state.chatLoadToken !== loadToken) {
    return;
  }

  // A rejected cursor (purged row, foreign conversation) must never stall the
  // poll: drop it and redo this load as a full page. A plain network failure
  // keeps the committed cursor, because nothing is known to be wrong with it.
  if (deltaCursor && data && data.success !== true) {
    if (String(data.error || '') === 'sync_cursor_invalid') {
      state.chatSyncProtocol = 0;
      state.chatNewestId = null;
      state.chatNewestCreatedAt = '';
      return loadChatMessages(userId, isSilent);
    }
    return;
  }

  if (data && data.success && Array.isArray(data.messages)) {
    if (state.currentUser && state.currentUser.id) {
      localStorage.setItem('kandid_active_uid', state.currentUser.id);
    }

    // A delta response that does not advertise sync means the server rolled
    // back: refuse the partial page and redo this load on the legacy path.
    if (deltaCursor && !sawSync) {
      state.chatSyncProtocol = 0;
      state.chatNewestId = null;
      state.chatNewestCreatedAt = '';
      return loadChatMessages(userId, isSilent);
    }
    state.chatSyncProtocol = sawSync ? 1 : 0;

    var priorNewest = newestOf(priorMessages);
    // Only jump to the bottom on open or when already near the bottom; never yank
    // a user who is reading older messages back down.
    var wasNearBottom = isNewConversation || ((container.scrollHeight - container.scrollTop - container.clientHeight) < 80);
    var prevScrollTop = container.scrollTop;

    // Reconcile deletions before merging so a stale page can never re-add an id
    // the server has just told us this user cannot see.
    var removedCount = applyDeletedIds(deletedFromServer);
    var tombstoneCount = tombstonesFromServer.length ? applyTombstones(tombstonesFromServer) : 0;

    state.chatMyId = String(data.resolved_user_id || myUid || '').toLowerCase();
    state.chatPartnerId = String(data.resolved_chat_id || userId || '').toLowerCase();

    if (deltaCursor) {
      // ── Forward delta: merge into the stores, never replace them. ─────
      var loadedById = indexById(state.chatLoadedMessages);
      var olderById = indexById(state.chatOlderMessages);
      var added = [];
      sortChatMessages(collected).forEach(function(m) {
        if (!m || !m.id) return;
        var key = String(m.id);
        // The server only returns rows this user can see, so an id we thought
        // was hidden has been restored: the ledger yields to the server.
        forgetHidden(key);
        if (olderById[key]) { olderById[key] = m; return; }
        if (loadedById[key]) { loadedById[key] = m; return; }
        loadedById[key] = m;
        added.push(m);
      });
      state.chatLoadedMessages = sortChatMessages(valuesOf(loadedById));
      state.chatOlderMessages = sortChatMessages(valuesOf(olderById));

      // Bound the live window: the overflow is older than everything retained,
      // so it becomes history instead of being dropped on the floor.
      if (state.chatLoadedMessages.length > CHAT_LOADED_MAX) {
        var overflow = state.chatLoadedMessages.slice(0, state.chatLoadedMessages.length - CHAT_LOADED_MAX);
        state.chatLoadedMessages = state.chatLoadedMessages.slice(-CHAT_LOADED_MAX);
        state.chatOlderMessages = sortChatMessages(overflow.concat(state.chatOlderMessages));
      }

      var tailMessage = newestOf(state.chatLoadedMessages);
      if (tailMessage) {
        state.chatNewestId = tailMessage.id;
        state.chatNewestCreatedAt = tailMessage.created_at || '';
      }
      var oldestStore = state.chatOlderMessages.length ? state.chatOlderMessages : state.chatLoadedMessages;
      state.chatOldestId = oldestStore.length ? oldestStore[0].id : state.chatOldestId;

      if (added.length) {
        var lastLabel = priorNewest
          ? getChatDateGroupLabel(normalizeChatTimestamp(priorNewest.created_at))
          : null;
        renderChatMessages(container, sortChatMessages(added), { append: true, lastDateGroup: lastLabel });
      }

      var deltaSig = chatMessagesSignature(state.chatLoadedMessages);
      var deltaReceiptSig = chatReceiptSignature(state.chatLoadedMessages);
      var structural = removedCount > 0 || tombstoneCount > 0 || tombPatchFailed;

      if (!added.length && !structural && container.dataset.msgSig === deltaSig) {
        // Receipt-only change: patch seen state in place, never repaint.
        if (container.dataset.receiptSig !== deltaReceiptSig) {
          updateChatReceiptStates(container, state.chatLoadedMessages);
          container.dataset.receiptSig = deltaReceiptSig;
        }
        restorePendingChatBubbles(container);
        markActiveChatRead(userId, state.chatLoadedMessages);
        return;
      }
      container.dataset.msgSig = deltaSig;
      container.dataset.receiptSig = deltaReceiptSig;
      if ((removedCount > 0 || tombstoneCount > 0) && typeof pruneEmptyChatDateDividers === 'function') {
        pruneEmptyChatDateDividers(container);
      }
      if (tombPatchFailed && !added.length) {
        renderChatMessages(container, state.chatOlderMessages.concat(state.chatLoadedMessages));
      }
      restorePendingChatBubbles(container);

      applyChatScrollTarget();

      if (typeof _syncChatThreadToInbox === 'function') {
        _syncChatThreadToInbox(userId, state.chatLoadedMessages, state.activeChatPartner);
      }

      writeChatCache(userId, state.chatLoadedMessages, state.chatHiddenIds);
      markActiveChatRead(userId, state.chatLoadedMessages);
      return;
    }

    // ── Full page (also the periodic receipt refresh). ─────────────────
    state.chatLastFullSyncAt = Date.now();

    // On a sync-capable server the accumulated thread is authoritative. The
    // full page refreshes receipts and catches anything missed, but it must
    // never shrink the thread back to the server's newest-N window.
    if (sawSync && !isNewConversation && priorMessages.length && data.messages.length) {
      var fpLoaded = indexById(state.chatLoadedMessages);
      var fpOlder = indexById(state.chatOlderMessages);
      var fpAdded = [];
      data.messages.forEach(function(m) {
        if (!m || !m.id) return;
        var key = String(m.id);
        forgetHidden(key);
        if (fpOlder[key]) { fpOlder[key] = m; return; }
        if (fpLoaded[key]) { fpLoaded[key] = m; return; }
        fpLoaded[key] = m;
        fpAdded.push(m);
      });
      state.chatLoadedMessages = sortChatMessages(valuesOf(fpLoaded));
      state.chatOlderMessages = sortChatMessages(valuesOf(fpOlder));
      if (state.chatLoadedMessages.length > CHAT_LOADED_MAX) {
        var fpOverflow = state.chatLoadedMessages.slice(0, state.chatLoadedMessages.length - CHAT_LOADED_MAX);
        state.chatLoadedMessages = state.chatLoadedMessages.slice(-CHAT_LOADED_MAX);
        state.chatOlderMessages = sortChatMessages(fpOverflow.concat(state.chatOlderMessages));
      }
      var fpTail = newestOf(state.chatLoadedMessages);
      if (fpTail) {
        state.chatNewestId = fpTail.id;
        state.chatNewestCreatedAt = fpTail.created_at || '';
      }
      var fpOldestStore = state.chatOlderMessages.length ? state.chatOlderMessages : state.chatLoadedMessages;
      if (fpOldestStore.length) state.chatOldestId = fpOldestStore[0].id;

      if (fpAdded.length) {
        var fpLabel = priorNewest
          ? getChatDateGroupLabel(normalizeChatTimestamp(priorNewest.created_at))
          : null;
        renderChatMessages(container, sortChatMessages(fpAdded), { append: true, lastDateGroup: fpLabel });
      }
      // Receipts for the page arrive with the page: patch them in place.
      updateChatReceiptStates(container, data.messages);
      container.dataset.msgSig = chatMessagesSignature(state.chatLoadedMessages);
      container.dataset.receiptSig = chatReceiptSignature(state.chatLoadedMessages);
      restorePendingChatBubbles(container);
      applyChatScrollTarget();
      if (typeof _syncChatThreadToInbox === 'function') {
        _syncChatThreadToInbox(userId, state.chatLoadedMessages, state.activeChatPartner);
      }
      writeChatCache(userId, state.chatLoadedMessages, state.chatHiddenIds);
      markActiveChatRead(userId, state.chatLoadedMessages);
      return;
    }

    // Legacy server (no sync protocol): the page is the window, as before.
    state.chatLoadedMessages = data.messages;

    var msgSignature = chatMessagesSignature(data.messages);
    var receiptSignature = chatReceiptSignature(data.messages);
    if (isSilent && container.dataset.msgSig === msgSignature) {
        // Receipt-only change: patch seen state in place, never repaint.
        if (container.dataset.receiptSig !== receiptSignature) {
          updateChatReceiptStates(container, data.messages);
          container.dataset.receiptSig = receiptSignature;
        }
        restorePendingChatBubbles(container);
        markActiveChatRead(userId, data.messages);
        return;
    }
    container.dataset.msgSig = msgSignature;
    container.dataset.receiptSig = receiptSignature;

    var fullPageNewest = newestOf(data.messages);
    state.chatNewestId = fullPageNewest ? fullPageNewest.id : null;
    state.chatNewestCreatedAt = fullPageNewest ? (fullPageNewest.created_at || '') : '';

    if (data.messages.length === 0 && !state.chatOlderMessages.length) {
      container.innerHTML =
        '<div class="text-center py-10 space-y-1 my-auto">' +
          '<span class="text-2xl block">👋</span>' +
          '<p class="text-xs text-white font-bold font-mono-tag uppercase">START OF THE CONVERSATION</p>' +
          '<p class="text-[10px] text-zinc-500 font-mono-tag">Messages are private & encrypted in transit.</p>' +
        '</div>';
      state.chatHasMore = false;
      writeChatCache(userId, []);
      markActiveChatRead(userId, data.messages);
      return;
    }

    // Once older pages are loaded they own the has_more flag; only the initial page sets it.
    if (!state.chatOlderMessages.length) {
      state.chatHasMore = (data.has_more === true);
    }

    // Keep any message that slid off the back of the window instead of dropping
    // it. They are newer than the existing older history, so they append to it;
    // this keeps chatOldestId (and therefore the pagination cursor) at the real
    // oldest loaded message. Only used when the server has no sync protocol.
    if (!isNewConversation && state.chatOlderMessages.length && priorMessages.length) {
      var seamOrphans = _chatSeamOrphans(priorMessages, data.messages);
      if (seamOrphans.length) {
        var seamKnown = {};
        state.chatOlderMessages.forEach(function(m) {
          if (m && m.id) seamKnown[String(m.id)] = true;
        });
        seamOrphans = seamOrphans.filter(function(m) {
          return m && m.id && !seamKnown[String(m.id)];
        });
        if (seamOrphans.length) state.chatOlderMessages = state.chatOlderMessages.concat(seamOrphans);
      }
    }

    // One id, one bubble: overlapping live/history responses can repeat ids.
    var seamSeen = {};
    var seamMerged = [];
    state.chatOlderMessages.concat(data.messages).forEach(function(m) {
      if (!m || !m.id) return;
      var key = String(m.id);
      if (seamSeen[key]) return;
      seamSeen[key] = true;
      seamMerged.push(m);
    });

    var allMessages = seamMerged;
    state.chatOldestId = allMessages.length ? allMessages[0].id : null;

    var appended = false;
    if (priorMessages.length && container.children.length && !state.chatOlderMessages.length) {
      appended = appendFreshChatMessages(container, priorMessages, data.messages);
    }
    if (!appended) {
      renderChatMessages(container, allMessages);
    }
    restorePendingChatBubbles(container);

    applyChatScrollTarget();

    if (typeof _syncChatThreadToInbox === 'function') {
      _syncChatThreadToInbox(userId, data.messages, state.activeChatPartner);
    }

    writeChatCache(userId, data.messages);
    markActiveChatRead(userId, data.messages);
  }
}
window.loadChatMessages = loadChatMessages;

// Read receipts are sent only while this exact thread is open, focused and
// visible. The server no longer marks messages read as a side effect of GET.
async function markActiveChatRead(partnerId, messages) {
  if (!partnerId) return;
  if (state.activeScreen !== 'chat-conversation') return;
  if (String(state.activeChatUser) !== String(partnerId)) return;
  if (document.hidden) return;
  if (typeof document.hasFocus === 'function' && !document.hasFocus()) return;

  var myId = String(state.chatMyId || getActiveUserId() || '').toLowerCase();
  var maxIncoming = null;
  (messages || []).forEach(function(m) {
    if (String(m.sender_id || '').toLowerCase() === myId) return;
    if (m.read_at) return;
    maxIncoming = m;
  });
  if (!maxIncoming) return;

  var key = String(partnerId) + '|' + String(maxIncoming.id);
  if (state.chatLastReadReceipt === key || state.chatReadInFlight === key) return;
  state.chatReadInFlight = key;
  try {
    var res = await apiRequest('/api/chat/read', {
      method: 'POST',
      body: JSON.stringify({ partner_id: partnerId, max_message_id: maxIncoming.id })
    });
    if (!res || !res.success) return;
    if (String(state.activeChatUser) !== String(partnerId)) return;

    var readAt = res.read_at || new Date().toISOString();
    var changed = false;
    var loaded = state.chatLoadedMessages || [];
    var cutoffIndex = -1;
    for (var ri = 0; ri < loaded.length; ri++) {
      if (String(loaded[ri].id) === String(maxIncoming.id)) { cutoffIndex = ri; break; }
    }
    if (cutoffIndex >= 0) {
      for (var rj = 0; rj <= cutoffIndex; rj++) {
        var rm = loaded[rj];
        if (String(rm.sender_id || '').toLowerCase() !== myId && !rm.read_at) {
          rm.read_at = readAt;
          changed = true;
        }
      }
    }
    if (changed) {
      writeChatCache(partnerId, state.chatLoadedMessages || []);
      var container = document.getElementById('chatMessageHistoryV2');
      if (container) container.dataset.msgSig = chatMessagesSignature(state.chatLoadedMessages || []);
    }
    state.chatLastReadReceipt = key;
    if (typeof checkChatUnreadBadge === 'function') checkChatUnreadBadge();
  } catch(e) {
    console.warn('[Chat] read receipt failed', e);
  } finally {
    if (state.chatReadInFlight === key) state.chatReadInFlight = null;
  }
}

function maybeMarkActiveChatRead() {
  if (document.hidden || state.activeScreen !== 'chat-conversation' || !state.activeChatUser) return;
  if (typeof document.hasFocus === 'function' && !document.hasFocus()) return;
  markActiveChatRead(state.activeChatUser, state.chatLoadedMessages || []);
}

document.addEventListener('visibilitychange', function() {
  if (!document.hidden) maybeMarkActiveChatRead();
});
window.addEventListener('focus', maybeMarkActiveChatRead);

// Renders a chronological (oldest -> newest) list of chat messages into the container.
function renderChatMessages(container, messages) {
    var myId = state.chatMyId;
    var activePartnerId = state.chatPartnerId;
    var options = arguments[2] || {};
    var appendMode = !!options.append;

    if (!appendMode) {
      // Detach and release outgoing attachment images
      var outgoingImgs = container.querySelectorAll('img.chat-attachment-img[data-media-url]');
      outgoingImgs.forEach(function(img) {
        var rawUrl = img.dataset.mediaUrl;
        if (rawUrl && typeof ChatPhotoCache !== 'undefined') {
          ChatPhotoCache.releaseConsumer(rawUrl);
        }
        img.removeAttribute('src');
        img.removeAttribute('data-blob-url');
      });

      container.innerHTML = '';
    }
    var lastDateGroup = appendMode ? (options.lastDateGroup || null) : null;
    messages.forEach(function(m) {
      var senderId = String(m.sender_id || '').toLowerCase();
      var isMe = (senderId === myId) || (senderId !== activePartnerId);

      var createdAtStr = normalizeChatTimestamp(m.created_at || '');
      var dateStr = getChatDateGroupLabel(createdAtStr);

      if (dateStr !== lastDateGroup) {
        lastDateGroup = dateStr;
        var dateDivider = document.createElement('div');
        dateDivider.className = 'text-center my-2.5';
        dateDivider.innerHTML = '<span class="text-[8px] font-mono-tag text-zinc-500 bg-zinc-900/80 border border-zinc-800 px-2.5 py-0.5 rounded-full uppercase tracking-wider">' + dateStr + '</span>';
        container.appendChild(dateDivider);
      }

      var bubbleWrap = document.createElement('div');
      bubbleWrap.className = isMe ? 'flex flex-col items-end space-y-1 group' : 'flex flex-col items-start space-y-1 group';
      bubbleWrap.dataset.msgId = m.id;

      var bubbleStyle = isMe
        ? 'bg-amber-500 text-black font-medium'
        : 'bg-zinc-900 text-zinc-100 border border-zinc-800';

      var timeOnly = '';
      if (createdAtStr) {
        var t = new Date(createdAtStr);
        if (!isNaN(t.getTime())) {
          timeOnly = t.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
        }
      }

      var statusIcon = '';
      if (isMe) {
        if (m.read_at) {
          statusIcon = '<span data-chat-receipt="1" data-chat-read="1" class="text-[9px] text-amber-950 font-bold ml-1 font-mono-tag" title="Seen">✓✓</span>';
        } else {
          statusIcon = '<span data-chat-receipt="1" data-chat-read="0" class="text-[9px] text-black/60 font-bold ml-1 font-mono-tag" title="Delivered">✓</span>';
        }
      }

      var isTombstone = (m.message_type === 'deleted' || m.content === 'Message deleted' || m.is_deleted_for_everyone === 1);

      if (isTombstone) {
        bubbleWrap.innerHTML =
          '<div class="flex items-end gap-1.5 ' + (isMe ? 'flex-row-reverse' : 'flex-row') + ' max-w-[85%]">' +
            '<div class="rounded-2xl px-3.5 py-2 text-xs bg-zinc-900/60 text-zinc-500 border border-zinc-800/80 shadow-sm space-y-0.5 max-w-full">' +
              '<p class="italic text-[11px] text-zinc-500 font-mono-tag">Message deleted</p>' +
              '<div class="flex items-center justify-end gap-1 opacity-60 pt-0.5">' +
                '<span class="text-[8px] font-mono-tag">' + timeOnly + '</span>' +
              '</div>' +
            '</div>' +
          '</div>';
        container.appendChild(bubbleWrap);
        return;
      }

      bubbleWrap.oncontextmenu = function(e) {
        e.preventDefault();
        openChatMessageActionMenu(m.id);
      };

      // Quoted Reply Block
      var replyHtml = '';
      if (m.reply_to) {
        var replyBg = isMe ? 'bg-black/15 border-amber-600' : 'bg-zinc-950 border-amber-500';
        replyHtml =
          '<div class="rounded-xl ' + replyBg + ' px-2.5 py-1 mb-1.5 border-l-2 text-[10px] space-y-0.5 max-w-full overflow-hidden">' +
            '<span class="font-bold ' + (isMe ? 'text-black font-mono-tag' : 'text-amber-400 font-mono-tag') + ' block truncate">@' + escapeHtml(m.reply_to.sender_handle || 'user') + '</span>' +
            '<span class="truncate block ' + (isMe ? 'text-black/80' : 'text-zinc-300') + '">' + escapeHtml(m.reply_to.content || '') + '</span>' +
          '</div>';
      }

      // Photo Attachment Block
      var photoHtml = '';
      if (m.message_type === 'photo' || (m.media_url && !m.moment)) {
        var rawUrl = (m.media_url || '').trim();
        if (isPrivateChatAttachmentUrl(rawUrl)) {
          var cachedBlobUrl = ChatPhotoCache.get(rawUrl);
          var initialSrc = cachedBlobUrl ? ('src="' + escapeHtml(cachedBlobUrl) + '" data-blob-url="' + escapeHtml(cachedBlobUrl) + '"') : '';
          var initialBg = cachedBlobUrl ? '' : 'bg-zinc-800/80 min-h-[120px] flex items-center justify-center';
          photoHtml =
            '<div class="rounded-xl overflow-hidden border ' + (isMe ? 'border-amber-600/30' : 'border-zinc-800') + ' my-1 max-w-[240px] relative ' + initialBg + '">' +
              '<img ' + initialSrc + ' class="w-full h-auto max-h-60 object-cover rounded-lg cursor-pointer chat-attachment-img ' + (cachedBlobUrl ? '' : 'hidden') + '" alt="Photo attachment" data-media-url="' + escapeHtml(rawUrl) + '" onclick="openChatPhotoViewer(this.dataset.mediaUrl, this)">' +
              '<div class="chat-photo-loading text-[10px] text-zinc-500 font-mono-tag ' + (cachedBlobUrl ? 'hidden' : 'flex items-center gap-1.5 p-4') + '">' +
                '<span class="w-3.5 h-3.5 border-2 border-amber-500/30 border-t-amber-500 rounded-full animate-spin"></span>' +
                '<span>Loading photo...</span>' +
              '</div>' +
            '</div>';
        } else if (isPermittedChatHttpsUrl(rawUrl)) {
          photoHtml =
            '<div class="rounded-xl overflow-hidden border ' + (isMe ? 'border-amber-600/30' : 'border-zinc-800') + ' my-1 max-w-[240px]">' +
              '<img src="' + escapeHtml(rawUrl) + '" class="w-full h-auto max-h-60 object-cover rounded-lg cursor-pointer" loading="lazy" alt="Chat photo" data-media-url="' + escapeHtml(rawUrl) + '" onclick="openChatPhotoViewer(this.dataset.mediaUrl, this)">' +
            '</div>';
        } else {
          photoHtml =
            '<div class="rounded-xl overflow-hidden border border-zinc-800 bg-zinc-900/50 my-1 p-3 max-w-[240px] text-zinc-500 font-mono-tag text-[10px] flex items-center gap-2 select-none">' +
              '<span>⚠️</span><span>Photo unavailable</span>' +
            '</div>';
        }
      }

      // Moment Card Block
      var momentHtml = '';
      if (m.message_type === 'moment' && m.moment) {
        momentHtml =
          '<div class="rounded-xl overflow-hidden border border-zinc-700 bg-black/40 my-1 max-w-[240px] cursor-pointer shadow-md" onclick="switchScreenView(\'feed\')">' +
            '<img src="' + escapeHtml(m.moment.image_url) + '" class="w-full aspect-[4/3] object-cover">' +
            '<div class="p-2 space-y-0.5 bg-zinc-950/90 border-t border-zinc-800">' +
              '<span class="text-[8px] text-amber-400 font-mono-tag font-bold uppercase tracking-wider block">SHARED A MOMENT · ' + escapeHtml(m.moment.campus || 'CAMPUS') + '</span>' +
              (m.moment.caption ? ('<p class="text-[11px] text-zinc-200 truncate font-sans">"' + escapeHtml(m.moment.caption) + '"</p>') : '') +
            '</div>' +
          '</div>';
      }

      // Text body
      var textHtml = '';
      var hasCustomText = m.content && m.content !== 'Shared a Moment' && m.content !== 'Sent a photo';
      if (hasCustomText || (!photoHtml && !momentHtml)) {
        textHtml = '<p class="leading-relaxed break-words">' + escapeHtml(m.content || '') + '</p>';
      }

      // Action buttons row (visible on hover / active)
      var senderLabel = isMe ? 'You' : (state.activeChatPartner ? state.activeChatPartner.name : 'Kindid Member');
      var quoteText = m.content || (m.message_type === 'photo' ? 'Photo' : 'Moment');

      bubbleWrap.innerHTML =
        '<div class="flex items-end gap-1.5 ' + (isMe ? 'flex-row-reverse' : 'flex-row') + ' max-w-[85%]">' +
          '<div class="rounded-2xl px-3.5 py-2 text-xs ' + bubbleStyle + ' shadow-sm space-y-0.5 max-w-full">' +
            replyHtml +
            photoHtml +
            momentHtml +
            textHtml +
            '<div class="flex items-center justify-end gap-1 opacity-80 pt-0.5">' +
              '<span class="text-[8px] font-mono-tag">' + timeOnly + '</span>' +
              statusIcon +
            '</div>' +
          '</div>' +
          '<div class="chat-msg-actions transition-opacity flex items-center gap-1 shrink-0 pb-1">' +
            '<button onclick="handleChatReplyClick(\'' + m.id + '\')" class="w-6 h-6 rounded-full bg-zinc-800/80 hover:bg-zinc-700 text-zinc-300 flex items-center justify-center text-[10px] cursor-pointer" title="Reply">↩</button>' +
            '<button onclick="openChatReactionSheet(\'' + m.id + '\')" class="w-6 h-6 rounded-full bg-zinc-800/80 hover:bg-zinc-700 text-zinc-300 flex items-center justify-center text-[10px] cursor-pointer" title="React">☺</button>' +
            '<button onclick="openChatMessageActionMenu(\'' + m.id + '\')" class="w-6 h-6 rounded-full bg-zinc-800/80 hover:bg-zinc-700 text-zinc-300 flex items-center justify-center text-[10px] cursor-pointer" title="Options">⋮</button>' +
          '</div>' +
        '</div>';

      // Render reaction pills if any
      if (m.reactions && m.reactions.length) {
        var rxMap = {};
        m.reactions.forEach(function(r) {
          if (!rxMap[r.emoji]) rxMap[r.emoji] = { count: 0, me: false };
          rxMap[r.emoji].count++;
          if (String(r.user_id).toLowerCase() === myId) rxMap[r.emoji].me = true;
        });

        var rxContainer = document.createElement('div');
        rxContainer.className = 'flex flex-wrap gap-1 px-1 ' + (isMe ? 'justify-end' : 'justify-start');
        Object.keys(rxMap).forEach(function(em) {
          var item = rxMap[em];
          var pillBtn = document.createElement('button');
          var cls = item.me ? 'bg-amber-500/20 text-amber-300 border-amber-500/40 font-bold' : 'bg-zinc-850 text-zinc-300 border-zinc-800';
          pillBtn.className = 'text-[10px] px-2 py-0.5 rounded-full border ' + cls + ' font-mono-tag flex items-center gap-1 active:scale-95 transition-all cursor-pointer';
          pillBtn.innerHTML = escapeHtml(em) + ' <span class="text-[9px]">' + item.count + '</span>';
          pillBtn.onclick = function() {
            toggleChatReaction(m.id, em);
          };
          rxContainer.appendChild(pillBtn);
        });
        bubbleWrap.appendChild(rxContainer);
      }

      container.appendChild(bubbleWrap);
    });

    if (typeof hydrateChatPhotos === 'function') {
      hydrateChatPhotos(container);
    }
}
window.renderChatMessages = renderChatMessages;

// Patches seen-state on existing bubbles only. No re-render, no reorder, no
// scroll change and no attachment re-hydration for a receipt-only update.
function updateChatReceiptStates(container, messages) {
  if (!container || !Array.isArray(messages)) return false;
  var myId = String(state.chatMyId || '').toLowerCase();
  var partnerId = String(state.chatPartnerId || '').toLowerCase();
  var changed = false;
  messages.forEach(function(m) {
    if (!m || !m.id) return;
    // Same "is this my bubble" test renderChatMessages uses, so a patched
    // bubble can never disagree with a painted one.
    var senderId = String(m.sender_id || '').toLowerCase();
    if (!(senderId === myId || senderId !== partnerId)) return;
    var wrap = container.querySelector('[data-msg-id="' + String(m.id).replace(/"/g, '\\"') + '"]');
    if (!wrap) return;
    var el = wrap.querySelector('[data-chat-receipt="1"]');
    if (!el) return;
    var want = m.read_at ? '1' : '0';
    if (el.dataset.chatRead === want) return;
    el.dataset.chatRead = want;
    if (want === '1') {
      el.textContent = '✓✓';
      el.title = 'Seen';
      el.className = 'text-[9px] text-amber-950 font-bold ml-1 font-mono-tag';
    } else {
      el.textContent = '✓';
      el.title = 'Delivered';
      el.className = 'text-[9px] text-black/60 font-bold ml-1 font-mono-tag';
    }
    changed = true;
  });
  return changed;
}
window.updateChatReceiptStates = updateChatReceiptStates;

// ---------------------------------------------------------------------
// Chat history pagination: load older messages when the user reaches the top
// ---------------------------------------------------------------------
function _chatScheduleOlderRetry(userId) {
  if (state.chatOlderRetryTimer) clearTimeout(state.chatOlderRetryTimer);
  state.chatOlderRetryTimer = setTimeout(function() {
    state.chatOlderRetryTimer = null;
    if (state.activeScreen !== 'chat-conversation') return;
    if (!state.activeChatUser || String(state.activeChatUser) !== String(userId)) return;
    var container = document.getElementById('chatMessageHistoryV2');
    if (!container) return;
    if (container.scrollTop > 40) return;
    loadOlderChatMessages();
  }, 2000);
}

async function loadOlderChatMessages() {
  if (state.chatOlderLoading || !state.chatHasMore) return;
  if (state.activeScreen !== 'chat-conversation' || !state.activeChatUser) return;
  // Recoverable-failure backoff. Pagination availability is never sacrificed.
  if (state.chatOlderError && Date.now() < (state.chatOlderRetryAt || 0)) return;
  var container = document.getElementById('chatMessageHistoryV2');
  if (!container) return;
  var oldestId = state.chatOldestId;
  if (!oldestId) return;

  var requestUser = state.activeChatUser;
  state.chatOlderLoading = true;
  try {
    var myUid = getActiveUserId();
    var data = null;
    try {
      data = await apiRequest('/api/chat/messages?chat_id=' + encodeURIComponent(state.activeChatUser) + '&user_id=' + encodeURIComponent(myUid) + '&limit=50&before_id=' + encodeURIComponent(oldestId));
    } catch (err) {
      data = null;
    }
    // The conversation may have changed while this page was in flight.
    if (state.activeScreen !== 'chat-conversation' || String(state.activeChatUser) !== String(requestUser)) {
      return;
    }
    if (data && data.success && Array.isArray(data.messages)) {
      // A retry must never mount a message that is already on screen.
      var knownIds = {};
      (state.chatOlderMessages || []).forEach(function(m) {
        if (m && m.id) knownIds[String(m.id)] = true;
      });
      (state.chatLoadedMessages || []).forEach(function(m) {
        if (m && m.id) knownIds[String(m.id)] = true;
      });
      // Stable-id dedupe: drop ids already shown and ids repeated in this page.
      var pageSeen = {};
      data.messages = data.messages.filter(function(m) {
        if (!m || !m.id) return false;
        var key = String(m.id);
        if (knownIds[key] || pageSeen[key]) return false;
        pageSeen[key] = true;
        return true;
      });

      // A page the server returned is authoritative: an id the local hidden
      // ledger still carried is visible again, so release it rather than hiding
      // a message the user can legitimately see.
      var ledger = Array.isArray(state.chatHiddenIds) ? state.chatHiddenIds : [];
      data.messages.forEach(function(m) {
        if (!m || !m.id) return;
        var at = ledger.indexOf(String(m.id));
        if (at !== -1) ledger.splice(at, 1);
      });

      if (!data.messages.length) {
        // A successful empty page is genuine exhaustion.
        state.chatHasMore = (data.has_more === true);
        state.chatOlderError = false;
        state.chatOlderAttempts = 0;
        return;
      }

      var oldScrollHeight = container.scrollHeight;
      var oldScrollTop = container.scrollTop;

      state.chatOlderMessages = data.messages.concat(state.chatOlderMessages);
      state.chatHasMore = (data.has_more === true);
      state.chatOlderError = false;
      state.chatOlderAttempts = 0;
      var allMessages = state.chatOlderMessages.concat(state.chatLoadedMessages || []);
      state.chatOldestId = allMessages.length ? allMessages[0].id : null;

      renderChatMessages(container, allMessages);

      // Keep the user's viewport anchored on the same message after the prepend.
      container.scrollTop = oldScrollTop + (container.scrollHeight - oldScrollHeight);
    } else {
      // Transient failure: chatHasMore and chatOldestId stay exactly as they
      // were, so the next attempt asks for the same page and can still retry.
      state.chatOlderError = true;
      state.chatOlderAttempts = (state.chatOlderAttempts || 0) + 1;
      state.chatOlderRetryAt = Date.now() + Math.min(8000, 2000 * state.chatOlderAttempts);
      if (state.chatOlderAttempts <= 3) {
        _chatScheduleOlderRetry(requestUser);
      }
    }
  } catch (err) {
    console.error('Load older messages error:', err);
    state.chatOlderError = true;
  } finally {
    state.chatOlderLoading = false;
  }
}

window.loadOlderChatMessages = loadOlderChatMessages;

// Bind a single guarded scroll listener that loads older messages at the top.
(function initChatHistoryScroll() {
  var container = document.getElementById('chatMessageHistoryV2');
  if (!container || container.dataset.olderBound === '1') return;
  container.dataset.olderBound = '1';
  container.addEventListener('scroll', function() {
    if (container.scrollTop <= 40) {
      loadOlderChatMessages();
    }
  }, { passive: true });
})();

// =====================================================================
// CHAT MESSAGE DELETION & RECOVERY MODULE
// =====================================================================
var activeTargetMessageId = null;

function openChatMessageActionMenu(msgId) {
  var targetMsg = (state.chatLoadedMessages || []).find(function(m) { return m.id === msgId; });
  if (!targetMsg) return;
  var isDeleted = (targetMsg.message_type === 'deleted' || targetMsg.content === 'Message deleted' || targetMsg.is_deleted_for_everyone === 1);
  if (isDeleted) return;

  activeTargetMessageId = msgId;
  var myUid = String(getActiveUserId() || '').toLowerCase();
  var senderId = String(targetMsg.sender_id || '').toLowerCase();
  var isMe = (senderId === myUid);

  var modal = document.getElementById('chatMessageActionSheetModal');
  var snippetEl = document.getElementById('chatMessageSnippetPreview');
  var btnForEveryone = document.getElementById('btnDeleteForEveryone');

  if (snippetEl) {
    snippetEl.textContent = targetMsg.content || (targetMsg.message_type === 'photo' ? 'Photo' : (targetMsg.message_type === 'moment' ? 'Moment' : 'Message'));
  }

  if (btnForEveryone) {
    if (isMe) {
      btnForEveryone.style.display = 'flex';
    } else {
      btnForEveryone.style.display = 'none';
    }
  }

  if (modal) {
    modal.classList.remove('hidden');
    modal.classList.add('flex');
  }
}
window.openChatMessageActionMenu = openChatMessageActionMenu;

function closeChatMessageActionMenu() {
  activeTargetMessageId = null;
  var modal = document.getElementById('chatMessageActionSheetModal');
  if (modal) {
    modal.classList.add('hidden');
    modal.classList.remove('flex');
  }
}
window.closeChatMessageActionMenu = closeChatMessageActionMenu;

async function executeDeleteMessageForMe() {
  if (!activeTargetMessageId) return;
  var msgId = activeTargetMessageId;
  closeChatMessageActionMenu();

  try {
    var res = await apiRequest('/api/chat/messages/delete', {
      method: 'POST',
      body: JSON.stringify({
        message_ids: [msgId],
        type: 'for_me'
      })
    });

    if (res && res.success) {
      var removedId = String(msgId);
      // Delete-for-me must leave BOTH stores: a copy kept as older history would
      // come straight back on the next prepend.
      state.chatLoadedMessages = (state.chatLoadedMessages || []).filter(function(m) { return String(m.id) !== removedId; });
      state.chatOlderMessages = (state.chatOlderMessages || []).filter(function(m) { return String(m.id) !== removedId; });
      if (!Array.isArray(state.chatHiddenIds)) state.chatHiddenIds = [];
      if (state.chatHiddenIds.indexOf(removedId) === -1) state.chatHiddenIds.push(removedId);
      // The pagination cursor may have been the message that just left.
      var remainingOlder = state.chatOlderMessages || [];
      var remainingLoaded = state.chatLoadedMessages || [];
      if (remainingOlder.length) state.chatOldestId = remainingOlder[0].id;
      else if (remainingLoaded.length) state.chatOldestId = remainingLoaded[0].id;
      else state.chatOldestId = null;

      var el = document.querySelector('[data-msg-id="' + msgId + '"]');
      if (el) el.remove();
      var threadContainer = document.getElementById('chatMessageHistoryV2');
      if (threadContainer) {
        pruneEmptyChatDateDividers(threadContainer);
        threadContainer.dataset.msgSig = chatMessagesSignature(remainingOlder.concat(remainingLoaded));
        threadContainer.dataset.receiptSig = chatReceiptSignature(remainingOlder.concat(remainingLoaded));
      }
      // Persist the reconciled page with its ledger so reopening cannot restore
      // the message from cache.
      writeChatCache(state.activeChatUser || state.chatOlderForUser, remainingLoaded, state.chatHiddenIds);
      showToast('Message deleted for me');
      if (typeof loadChatConversations === 'function') loadChatConversations(true);
    } else {
      showToast(res && res.error ? res.error : 'Failed to delete message');
    }
  } catch (err) {
    console.error('Delete for me error:', err);
    showToast('Could not delete message');
  }
}
window.executeDeleteMessageForMe = executeDeleteMessageForMe;

async function executeDeleteMessageForEveryone() {
  if (!activeTargetMessageId) return;
  var msgId = activeTargetMessageId;
  closeChatMessageActionMenu();

  if (!confirm('Delete this message for everyone? It will be removed for all participants.')) {
    return;
  }

  try {
    var res = await apiRequest('/api/chat/messages/delete', {
      method: 'POST',
      body: JSON.stringify({
        message_ids: [msgId],
        type: 'for_everyone'
      })
    });

    if (res && res.success) {
      // Rewrite the tombstone in both stores; the follow-up load reconciles with
      // the server's masked representation.
      var tombstone = {
        message_type: 'deleted',
        content: 'Message deleted',
        media_url: null,
        moment: null,
        reply_to: null,
        is_deleted_for_everyone: 1
      };
      function patchTombstone(store) {
        return (store || []).map(function(m) {
          if (!m || String(m.id) !== String(msgId)) return m;
          return Object.assign({}, m, tombstone);
        });
      }
      state.chatLoadedMessages = patchTombstone(state.chatLoadedMessages);
      state.chatOlderMessages = patchTombstone(state.chatOlderMessages);
      showToast('Message deleted for everyone');
      if (state.activeChatUser && typeof loadChatMessages === 'function') {
        await loadChatMessages(state.activeChatUser, false);
      }
    } else {
      showToast(res && res.error ? res.error : 'Failed to delete for everyone');
    }
  } catch (err) {
    console.error('Delete for everyone error:', err);
    showToast('Could not delete for everyone');
  }
}
window.executeDeleteMessageForEveryone = executeDeleteMessageForEveryone;

async function loadRecentlyDeletedScreen() {
  var container = document.getElementById('recentlyDeletedContainer');
  if (!container) return;
  container.innerHTML = '<div class="text-center py-12 text-xs text-zinc-500 font-mono-tag animate-pulse">Loading deleted messages...</div>';

  try {
    var data = await apiRequest('/api/chat/trash');
    if (data && data.success && Array.isArray(data.trash)) {
      if (data.trash.length === 0) {
        container.innerHTML =
          '<div class="text-center py-16 space-y-2">' +
            '<span class="text-3xl block opacity-40">🗑️</span>' +
            '<p class="text-xs font-bold text-white font-mono-tag uppercase">No Recently Deleted Messages</p>' +
            '<p class="text-[10px] text-zinc-500 font-mono-tag max-w-[220px] mx-auto">Messages deleted for me will remain here for up to 30 days before permanent deletion.</p>' +
          '</div>';
        return;
      }

      container.innerHTML = '';
      data.trash.forEach(function(item) {
        var itemEl = document.createElement('div');
        itemEl.className = 'bg-zinc-950 border border-zinc-800/80 rounded-2xl p-4 space-y-2.5 shadow-sm';
        itemEl.dataset.trashId = item.id;

        var createdAtStr = item.created_at || '';
        var timeAgo = (typeof format_time_ago === 'function') ? format_time_ago(createdAtStr) : createdAtStr;
        var expiryInfo = item.expires_at ? ('Expires ' + item.expires_at.split(' ')[0]) : 'Retained for 30 days';
        var previewText = item.content || (item.message_type === 'photo' ? 'Photo message' : (item.message_type === 'moment' ? 'Shared moment' : 'Message'));

        itemEl.innerHTML =
          '<div class="flex items-start justify-between gap-2 border-b border-zinc-900 pb-2">' +
            '<div>' +
              '<span class="text-[9px] text-amber-400 font-mono-tag font-bold uppercase tracking-wider block">DELETED MESSAGE</span>' +
              '<span class="text-[10px] text-zinc-500 font-mono-tag">' + escapeHtml(expiryInfo) + '</span>' +
            '</div>' +
            '<span class="text-[9px] text-zinc-600 font-mono-tag">' + escapeHtml(timeAgo) + '</span>' +
          '</div>' +
          '<p class="text-xs text-zinc-200 break-words font-sans line-clamp-2">' + escapeHtml(previewText) + '</p>' +
          '<div class="flex items-center justify-end gap-2 pt-1">' +
            '<button onclick="restoreTrashMessage(\'' + item.id + '\')" class="px-3 py-1.5 rounded-xl bg-amber-500/10 hover:bg-amber-500/20 text-amber-400 border border-amber-500/30 text-[10px] font-bold font-mono-tag cursor-pointer active:scale-95 transition">RESTORE</button>' +
            '<button onclick="confirmPermanentDeleteMessage(\'' + item.id + '\')" class="px-3 py-1.5 rounded-xl bg-red-500/10 hover:bg-red-500/20 text-red-400 border border-red-500/30 text-[10px] font-bold font-mono-tag cursor-pointer active:scale-95 transition">DELETE PERMANENTLY</button>' +
          '</div>';
        container.appendChild(itemEl);
      });
    } else {
      container.innerHTML = '<div class="text-center py-12 text-xs text-zinc-500 font-mono-tag">Failed to load deleted messages.</div>';
    }
  } catch (err) {
    console.error('Load trash error:', err);
    container.innerHTML = '<div class="text-center py-12 text-xs text-red-400 font-mono-tag">Error loading recently deleted messages.</div>';
  }
}
window.loadRecentlyDeletedScreen = loadRecentlyDeletedScreen;

async function restoreTrashMessage(msgId) {
  try {
    var res = await apiRequest('/api/chat/messages/restore', {
      method: 'POST',
      body: JSON.stringify({ message_ids: [msgId] })
    });

    if (res && res.success) {
      showToast('Message restored ✓');
      var el = document.querySelector('[data-trash-id="' + msgId + '"]');
      if (el) el.remove();
      var container = document.getElementById('recentlyDeletedContainer');
      if (container && !container.children.length) {
        loadRecentlyDeletedScreen();
      }
      if (state.activeChatUser && typeof loadChatMessages === 'function') {
        await loadChatMessages(state.activeChatUser, true);
      }
      if (typeof loadChatConversations === 'function') loadChatConversations(true);
    } else {
      showToast(res && res.error ? res.error : 'Could not restore message');
    }
  } catch (err) {
    console.error('Restore error:', err);
    showToast('Failed to restore message');
  }
}
window.restoreTrashMessage = restoreTrashMessage;

async function confirmPermanentDeleteMessage(msgId) {
  if (!confirm('⚠️ Permanently delete this message?\n\nThis action cannot be undone.')) {
    return;
  }

  try {
    var res = await apiRequest('/api/chat/messages/permanent-delete', {
      method: 'POST',
      body: JSON.stringify({ message_ids: [msgId] })
    });

    if (res && res.success) {
      showToast('Message permanently deleted');
      var el = document.querySelector('[data-trash-id="' + msgId + '"]');
      if (el) el.remove();
      var container = document.getElementById('recentlyDeletedContainer');
      if (container && !container.children.length) {
        loadRecentlyDeletedScreen();
      }
    } else {
      showToast(res && res.error ? res.error : 'Could not delete message');
    }
  } catch (err) {
    console.error('Permanent delete error:', err);
    showToast('Failed to permanently delete message');
  }
}
window.confirmPermanentDeleteMessage = confirmPermanentDeleteMessage;

function openCameraForActiveChat() {
  if (state.activeChatUser) {
    state.activeChatMomentReceiver = state.activeChatUser;
    showToast('Snap a moment for this chat 📸');
  }
  openCameraStudio();
}
window.openCameraForActiveChat = openCameraForActiveChat;

var _chatRandomSequence = 0;

function createChatRandomId() {
  _chatRandomSequence = (_chatRandomSequence + 1) % 1000000;
  return 'msg_rand_' + Date.now() + '_' + _chatRandomSequence.toString(36) + '-' + Math.random().toString(36).slice(2, 10);
}

function buildChatSendPayload(randomId, receiverId, text, replyId) {
  var myUid = getActiveUserId();
  return {
    senderId: myUid,
    sender_id: myUid,
    receiverId: receiverId,
    receiver_id: receiverId,
    content: text,
    reply_to_id: replyId,
    message_type: 'text',
    random_id: randomId
  };
}

function setChatBubbleStatus(bubble, status) {
  if (!bubble) return;
  var el = bubble.querySelector('[data-chat-status]');
  if (!el) return;
  if (status === 'sending') {
    el.dataset.chatStatus = 'clock';
    el.textContent = '⏱';
    el.title = 'Sending';
    el.className = 'text-[10px] text-black/60 font-bold ml-1 font-mono-tag';
    el.onclick = null;
  } else if (status === 'sent') {
    el.dataset.chatStatus = 'sent';
    el.textContent = '✓';
    el.title = 'Sent';
    el.className = 'text-[9px] text-black/60 font-bold ml-1 font-mono-tag';
    el.onclick = null;
  } else if (status === 'failed') {
    el.dataset.chatStatus = 'failed';
    el.textContent = '!';
    el.title = 'Failed. Tap to retry.';
    el.className = 'text-[10px] text-red-700 font-bold ml-1 font-mono-tag cursor-pointer';
    el.onclick = function(e) {
      if (e) e.stopPropagation();
      retryChatSend(bubble.dataset.randomId);
    };
  }
}

function createOptimisticChatBubble(text, randomId) {
  var bubble = document.createElement('div');
  bubble.className = 'flex flex-col items-end space-y-1 transform translate-y-4 opacity-0 transition-all duration-300 ease-out';
  bubble.dataset.msgId = 'temp_' + randomId;
  bubble.dataset.randomId = randomId;
  var timeNow = new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  bubble.innerHTML =
    '<div class="max-w-[78%] rounded-2xl px-3.5 py-2 text-xs bg-amber-500 text-black font-medium shadow-sm space-y-0.5">' +
      '<p class="leading-relaxed">' + escapeHtml(text) + '</p>' +
      '<div class="flex items-center justify-end gap-1 opacity-80 pt-0.5">' +
        '<span class="text-[8px] font-mono-tag">' + timeNow + '</span>' +
        '<span data-chat-status="clock" class="text-[10px] text-black/60 font-bold ml-1 font-mono-tag" title="Sending">⏱</span>' +
      '</div>' +
    '</div>';
  return bubble;
}

async function deliverChatMessage(pending) {
  if (!pending) return;
  pending.status = 'sending';
  setChatBubbleStatus(pending.bubble, 'sending');

  var res = null;
  try {
    res = await apiRequest('/api/chat/send', {
      method: 'POST',
      body: JSON.stringify(buildChatSendPayload(pending.randomId, pending.receiverId, pending.text, pending.replyId))
    });
  } catch (err) {
    console.error('Chat send error:', err);
    res = null;
  }

  if (res && res.success) {
    if (window.KandidObservability && typeof window.KandidObservability.captureEvent === 'function') {
      window.KandidObservability.captureEvent('message_send_success', {
        has_attachment: false,
        deduplicated: Boolean(res.deduplicated)
      });
    }

    var canonical = res.message || null;
    if (pending.bubble && canonical && canonical.id) {
      pending.bubble.dataset.msgId = canonical.id;
      setChatBubbleStatus(pending.bubble, 'sent');
    } else if (pending.bubble) {
      setChatBubbleStatus(pending.bubble, 'sent');
    }

    var sameConversation = String(state.activeChatUser) === String(pending.receiverId);
    if (sameConversation && canonical && canonical.id) {
      if (!Array.isArray(canonical.reactions)) canonical.reactions = [];
      if (typeof canonical.reply_to === 'undefined') canonical.reply_to = null;
      if (typeof canonical.moment === 'undefined') canonical.moment = null;
      var list = (state.chatLoadedMessages || []).slice();
      var exists = list.some(function(m) { return String(m.id) === String(canonical.id); });
      if (!exists) list.push(canonical);
      state.chatLoadedMessages = list;
      writeChatCache(pending.receiverId, list);
    }

    delete state.chatPendingSends[pending.randomId];
    pending.status = 'sent';

    if (typeof _syncSentChatMessageToInbox === 'function' && res.message) {
      _syncSentChatMessageToInbox(pending.receiverId, res.message, state.activeChatPartner);
    }

    if (sameConversation) {
      loadChatMessages(pending.receiverId, true);
    }
    checkChatUnreadBadge();
  } else {
    pending.status = 'failed';
    state.chatPendingSends[pending.randomId] = pending;
    setChatBubbleStatus(pending.bubble, 'failed');
    if (window.KandidObservability && typeof window.KandidObservability.captureEvent === 'function') {
      window.KandidObservability.captureEvent('message_send_failed', {
        error_category: (res && res.error) ? 'api_error' : 'network_or_exception'
      });
    }
    showToast(res && res.error ? res.error : 'Failed to send message. Tap the red ! to retry.');
  }
}

async function sendChatMessageV2() {
  var input = document.getElementById('chatComposerInput');
  if (!input) return;
  var text = input.value.trim();
  if (!text) return;
  if (!state.activeChatUser) {
    showToast('Please select a user to message.');
    return;
  }

  var receiverId = state.activeChatUser;
  var replyId = state.activeChatReplyTo ? state.activeChatReplyTo.id : null;
  clearChatReplyTo();
  input.value = '';

  var randomId = createChatRandomId();
  var container = document.getElementById('chatMessageHistoryV2');
  var tempBubble = null;
  if (container) {
    if (container.innerText.includes('START OF THE CONVERSATION') || container.innerText.includes('PRIVATE CONVERSATION')) {
      container.innerHTML = '';
    }

    tempBubble = createOptimisticChatBubble(text, randomId);
    container.appendChild(tempBubble);

    // Trigger animation
    setTimeout(function() {
      if (tempBubble) {
        tempBubble.classList.remove('translate-y-4', 'opacity-0');
        tempBubble.classList.add('translate-y-0', 'opacity-100');
        container.scrollTop = container.scrollHeight;
      }
    }, 10);

    if (typeof playTactileFeedback === 'function') {
      playTactileFeedback('shutter');
    }
  }

  var pending = {
    randomId: randomId,
    receiverId: receiverId,
    text: text,
    replyId: replyId,
    bubble: tempBubble,
    status: 'sending'
  };
  state.chatPendingSends[randomId] = pending;
  await deliverChatMessage(pending);
}

function retryChatSend(randomId) {
  var pending = state.chatPendingSends ? state.chatPendingSends[randomId] : null;
  if (!pending || pending.status === 'sending') return;
  if (String(state.activeChatUser) !== String(pending.receiverId)) {
    showToast('Return to this conversation to retry.');
    return;
  }
  var container = document.getElementById('chatMessageHistoryV2');
  if (container && !container.querySelector('[data-random-id="' + randomId + '"]') && pending.bubble) {
    container.appendChild(pending.bubble);
  }
  deliverChatMessage(pending);
}
window.retryChatSend = retryChatSend;
window.sendChatMessageV2 = sendChatMessageV2;

// Background Real-Time Poller for Chat & Notifications
if (window.chatSyncGlobalInterval) clearInterval(window.chatSyncGlobalInterval);
window.chatSyncGlobalInterval = setInterval(function() {
  // D3-3: skip network polling while the tab/document is hidden
  if (document.hidden) return;
  // Badge/notification sync is throttled while Chat is off-screen; the open
  // thread or inbox keeps its 2.5s cadence. Each resource also refuses to
  // overlap with itself, so a slow request cannot stack ticks.
  if (_chatBadgePollDue()) checkChatUnreadBadge();
  if (state.activeScreen === 'chat-conversation' && state.activeChatUser) {
    loadChatMessages(state.activeChatUser, true);
  } else if (state.activeScreen === 'chat-home') {
    loadChatConversations(true);
  } else if (state.activeScreen === 'community-room' && typeof _pollCommunityRoomTick === 'function') {
    _pollCommunityRoomTick();
  }
}, 2500);

// Background Heartbeat Ping (keeps active status live every 45s)
if (window.chatHeartbeatInterval) clearInterval(window.chatHeartbeatInterval);
window.chatHeartbeatInterval = setInterval(function() {
  // D3-3: skip network polling while the tab/document is hidden
  if (document.hidden) return;
  if (state.currentUser && state.token) {
    apiRequest('/api/auth/ping').catch(function(){});
  }
}, 45000);

// Foreground resync: returning to the tab must not wait for the next tick.
// visibilitychange and focus fire together, so the pair is coalesced.
function _chatForegroundRefresh() {
  var now = Date.now();
  if (now - (_chatPollState.foregroundAt || 0) < 1000) return;
  _chatPollState.foregroundAt = now;
  if (!state.currentUser) return;
  checkChatUnreadBadge();
  if (state.activeScreen === 'chat-conversation' && state.activeChatUser) {
    loadChatMessages(state.activeChatUser, true);
  } else if (_chatScreenName() === 'chat-home') {
    if (typeof updateChatConversationTimestamps === 'function') updateChatConversationTimestamps();
    loadChatConversations(true);
  } else if (state.activeScreen === 'community-room' && typeof _pollCommunityRoomTick === 'function') {
    _pollCommunityRoomTick();
  }
}
document.addEventListener('visibilitychange', function() {
  if (document.hidden) return;
  _chatForegroundRefresh();
});
window.addEventListener('focus', _chatForegroundRefresh);

// =====================================================================
// EDIT PROFILE & USER UPDATE SYSTEM
// =====================================================================
var pendingEditAvatarData = '';
var pendingEditCoverData = '';

function openEditProfileModal() {
  var modal = document.getElementById('editProfileModal');
  var nameInp = document.getElementById('modalEditName');
  var userInp = document.getElementById('modalEditUsername');
  var bioInp = document.getElementById('modalEditBio');
  var campusInp = document.getElementById('modalEditCampus');
  var cityInp = document.getElementById('modalEditCity');
  var vibeInp = document.getElementById('modalEditVibe');
  var previewImg = document.getElementById('modalEditAvatarPreview');
  var initsEl = document.getElementById('modalEditAvatarInitials');

  pendingEditAvatarData = '';
  pendingEditCoverData = '';

  if (state.currentUser) {
    if (nameInp) nameInp.value = state.currentUser.name || '';
    if (userInp) userInp.value = (state.currentUser.handle || state.currentUser.username || '').replace('@', '');
    if (bioInp) bioInp.value = cleanProfileText(state.currentUser.bio);
    bioRefreshCounter('modalEditBio');
    bioValidateForSave('modalEditBio', bioInp ? bioInp.value : '');
    var campusNameStr = cleanProfileText(state.currentUser.campus || state.currentUser.community || '');
    if (campusInp) {
      if (campusNameStr === 'Independent Creator / City') {
        campusInp.value = '';
        campusInp.placeholder = 'e.g. Freelancer or Google Tech Park';
      } else {
        campusInp.value = campusNameStr;
        campusInp.placeholder = '';
      }
    }
    if (cityInp) cityInp.value = cleanProfileText(state.currentUser.location_city || state.currentUser.city);
    if (vibeInp) vibeInp.value = cleanProfileText(state.currentUser.vibe);

    if (initsEl) {
      initsEl.style.display = 'none';
      initsEl.textContent = '';
    }

    var curAvatar = (state.currentUser.avatar_url || state.currentUser.avatar || '').trim();
    if (curAvatar && !curAvatar.includes('api.dicebear.com')) {
      if (previewImg) {
        previewImg.onerror = function() { this.style.display = 'none'; this.removeAttribute('src'); };
        previewImg.onload = function() { this.style.display = 'block'; };
        previewImg.src = curAvatar;
      }
    } else {
      if (previewImg) {
        previewImg.style.display = 'none';
        previewImg.removeAttribute('src');
      }
    }

    var curCover = (state.currentUser.cover_url || state.currentUser.cover || '').trim();
    var coverPreview = document.getElementById('modalEditCoverPreview');
    var coverPlaceholder = document.getElementById('modalEditCoverPlaceholder');
    if (coverPlaceholder) {
      coverPlaceholder.style.display = 'none';
      coverPlaceholder.textContent = '';
    }

    if (curCover && !curCover.includes('unsplash.com')) {
      if (coverPreview) {
        coverPreview.onerror = function() { this.style.display = 'none'; this.removeAttribute('src'); };
        coverPreview.onload = function() { this.style.display = 'block'; };
        coverPreview.src = curCover;
      }
    } else {
      if (coverPreview) {
        coverPreview.style.display = 'none';
        coverPreview.removeAttribute('src');
      }
    }
  }

  if (modal) modal.style.display = 'flex';
}
window.openEditProfileModal = openEditProfileModal;

function handleModalAvatarUpload(event) {
  var file = event.target.files && event.target.files[0];
  if (!file) return;
  compressImageFile(file, 800, 800, 0.88, function(compressedData) {
    pendingEditAvatarData = compressedData;
    var previewImg = document.getElementById('modalEditAvatarPreview');
    var initsEl = document.getElementById('modalEditAvatarInitials');
    if (previewImg) {
      previewImg.src = compressedData;
      previewImg.style.display = 'block';
    }
    if (initsEl) initsEl.style.display = 'none';
    showToast('Photo selected! Click Save Changes 📸');
  });
}
window.handleModalAvatarUpload = handleModalAvatarUpload;

function handleModalCoverUpload(event) {
  var file = event.target.files && event.target.files[0];
  if (!file) return;
  compressImageFile(file, 1400, 800, 0.85, function(compressedData) {
    pendingEditCoverData = compressedData;
    var coverPreview = document.getElementById('modalEditCoverPreview');
    var coverPlaceholder = document.getElementById('modalEditCoverPlaceholder');
    if (coverPreview) {
      coverPreview.src = compressedData;
      coverPreview.style.display = 'block';
    }
    if (coverPlaceholder) coverPlaceholder.style.display = 'none';
    showToast('Cover photo selected! Click Save Changes 📸');
  });
}
window.handleModalCoverUpload = handleModalCoverUpload;

function closeEditProfileModal() {
  var modal = document.getElementById('editProfileModal');
  if (modal) modal.style.display = 'none';
  pendingEditAvatarData = '';
  pendingEditCoverData = '';
  var aInp = document.getElementById('modalEditAvatarInput');
  if (aInp) aInp.value = '';
  var cInp = document.getElementById('modalEditCoverInput');
  if (cInp) cInp.value = '';
}
window.closeEditProfileModal = closeEditProfileModal;

async function saveUserProfileChanges() {
  var nameInp = document.getElementById('modalEditName');
  var userInp = document.getElementById('modalEditUsername');
  var bioInp = document.getElementById('modalEditBio');
  var campusInp = document.getElementById('modalEditCampus');
  var cityInp = document.getElementById('modalEditCity');
  var vibeInp = document.getElementById('modalEditVibe');

  var newName = nameInp ? nameInp.value.trim() : '';
  var newHandle = userInp ? userInp.value.trim().replace('@', '') : '';
  var newBio = bioInp ? bioInp.value.trim() : '';
  var newCampus = campusInp ? campusInp.value.trim() : '';
  var newCity = cityInp ? cityInp.value.trim() : '';
  var newVibe = vibeInp ? vibeInp.value.trim() : '';

  if (!newName) {
    showToast('Name cannot be empty');
    return;
  }

  if (!bioValidateForSave('modalEditBio', newBio)) {
    showToast('Bio must be ' + BIO_MAX_CHARS + ' characters or fewer');
    return;
  }

  showToast('Saving profile updates...');
  var payload = {
    name: newName,
    handle: newHandle,
    bio: newBio,
    campus: newCampus,
    location_city: newCity,
    vibe: newVibe
  };
  if (pendingEditAvatarData) {
    payload.avatar_url = pendingEditAvatarData;
  }
  if (pendingEditCoverData) {
    payload.cover_url = pendingEditCoverData;
  }

  var res = await apiRequest('/api/user/update', {
    method: 'POST',
    body: JSON.stringify(payload)
  });

  if (res && res.success) {
    if (state.currentUser) {
      state.currentUser.name = newName;
      if (newHandle) state.currentUser.handle = newHandle;
      state.currentUser.bio = newBio;
      state.currentUser.campus = newCampus;
      state.currentUser.location_city = newCity;
      state.currentUser.vibe = newVibe;
      if (res.user && res.user.avatar_url) {
        state.currentUser.avatar_url = res.user.avatar_url;
      } else if (pendingEditAvatarData) {
        state.currentUser.avatar_url = pendingEditAvatarData;
      }
      if (res.user && res.user.cover_url) {
        state.currentUser.cover_url = res.user.cover_url;
      } else if (pendingEditCoverData) {
        state.currentUser.cover_url = pendingEditCoverData;
      }
      localStorage.setItem('kandid_user', JSON.stringify(state.currentUser));
    }
    showToast('Profile updated successfully! ✨');
    closeEditProfileModal();
    await loadYouScreen();
    await loadSettingsScreen();
  } else {
    showToast('Could not save changes: ' + (res ? res.error : 'Network error'));
  }
}
window.saveUserProfileChanges = saveUserProfileChanges;

// =====================================================================
// PRIVACY CONTROLS MODAL HANDLERS
// =====================================================================
function openPrivacyModal() {
  var modal = document.getElementById('privacyModal');
  if (modal) {
    modal.style.display = 'flex';
    // Pre-select current values
    var u = state.currentUser || {};
    var currProf = (u.profile_visibility || 'public').toLowerCase();
    var profRadio = document.querySelector('input[name="privacyProfile"][value="' + currProf + '"]');
    if (profRadio) profRadio.checked = true;

    var currConn = (u.connections_from || 'everyone').toLowerCase();
    var connRadio = document.querySelector('input[name="privacyConnections"][value="' + currConn + '"]');
    if (connRadio) connRadio.checked = true;
  }
}
window.openPrivacyModal = openPrivacyModal;

function closePrivacyModal() {
  var modal = document.getElementById('privacyModal');
  if (modal) modal.style.display = 'none';
}
window.closePrivacyModal = closePrivacyModal;

async function savePrivacySettings() {
  var pVis = document.querySelector('input[name="privacyProfile"]:checked');
  var mVis = document.querySelector('input[name="privacyMoments"]:checked');
  var msgVis = document.querySelector('input[name="privacyMessages"]:checked');
  var connVis = document.querySelector('input[name="privacyConnections"]:checked');

  var profileVisibility = pVis ? pVis.value.toLowerCase() : 'public';
  var connectionsFrom = connVis ? connVis.value.toLowerCase() : 'everyone';

  var payload = {
    profile_visibility: profileVisibility,
    moments_visibility: mVis ? mVis.value : 'everyone',
    approximate_location: true,
    messages_from: msgVis ? msgVis.value : 'everyone',
    connections_from: connectionsFrom
  };

  showToast('Saving privacy preferences...');

  var res = await apiRequest('/api/user/privacy', {
    method: 'POST',
    body: JSON.stringify(payload)
  });

  if (state.currentUser) {
    state.currentUser.profile_visibility = profileVisibility;
    state.currentUser.connections_from = connectionsFrom;
    localStorage.setItem('kandid_user', JSON.stringify(state.currentUser));
  }

  var labelEl = document.getElementById('settingsProfilePrivacyLabel');
  if (labelEl) {
    labelEl.textContent = (profileVisibility === 'private') ? 'PRIVATE' : 'PUBLIC';
  }

  if (res && res.success) {
    showToast(profileVisibility === 'private' ? 'Profile is now PRIVATE 🔒' : 'Profile is now PUBLIC 🌐');
    closePrivacyModal();
  } else {
    showToast(res && res.error ? res.error : 'Privacy settings saved.');
    closePrivacyModal();
  }
}
window.savePrivacySettings = savePrivacySettings;

// =====================================================================
// NEARBY SCREEN ENGINE (REAL PROXIMITY MOMENTS, COMMUNITIES & DROPS)
// =====================================================================
// The viewer's fix lives in memory only (never localStorage, never a log,
// never a cache key) and expires quickly so a stale position is not reused.
var _nearbyGeoFixCache = { lat: null, lon: null, accuracy: 0, at: 0 };
var _NEARBY_FIX_TTL_MS = 5 * 60 * 1000;

function _nearbyGeoSupported() {
  return typeof navigator !== 'undefined' && !!navigator && !!navigator.geolocation;
}

function _acquireNearbyFix() {
  var now = Date.now();
  if (_nearbyGeoFixCache.lat !== null && (now - _nearbyGeoFixCache.at) < _NEARBY_FIX_TTL_MS) {
    return Promise.resolve({
      lat: _nearbyGeoFixCache.lat,
      lon: _nearbyGeoFixCache.lon,
      accuracy: _nearbyGeoFixCache.accuracy,
      cached: true
    });
  }
  if (!_nearbyGeoSupported()) return Promise.resolve({ error: 'unsupported' });
  return new Promise(function(resolve) {
    navigator.geolocation.getCurrentPosition(function(pos) {
      var fix = {
        lat: pos.coords.latitude,
        lon: pos.coords.longitude,
        accuracy: typeof pos.coords.accuracy === 'number' ? pos.coords.accuracy : 0
      };
      _nearbyGeoFixCache = { lat: fix.lat, lon: fix.lon, accuracy: fix.accuracy, at: Date.now() };
      resolve(fix);
    }, function(err) {
      var code = err && typeof err.code === 'number' ? err.code : 2;
      resolve({ error: code === 1 ? 'denied' : (code === 3 ? 'timeout' : 'unavailable') });
    }, { enableHighAccuracy: false, timeout: 8000, maximumAge: 300000 });
  });
}

function _showNearbyLocationState(reason) {
  var locState = document.getElementById('nearbyLocationState');
  var emptyState = document.getElementById('nearbyEmptyState');
  var banner = document.getElementById('nearbyProximityBanner');
  var container = document.getElementById('nearbyMomentsContainer');
  if (emptyState) { emptyState.classList.add('hidden'); emptyState.style.display = 'none'; }
  if (banner) banner.style.display = 'none';
  if (container) container.style.display = 'none';
  if (!locState) return;
  var copy = {
    denied: 'Location access is blocked. Allow location for this site to see moments around you.',
    timeout: 'Finding your location took too long. Try again to load Nearby.',
    unavailable: 'Your location is unavailable right now, so Nearby cannot show measured proximity.',
    unsupported: 'This browser does not support location, so Nearby cannot show measured proximity.'
  }[reason] || 'Enable location to discover moments and activity around your community.';
  var p = locState.querySelector('p');
  if (p) p.textContent = copy;
  locState.classList.remove('hidden');
  locState.style.display = 'flex';
}

async function loadNearbyScreen() {
  var container = document.getElementById('nearbyMomentsContainer');
  var emptyState = document.getElementById('nearbyEmptyState');
  var locState = document.getElementById('nearbyLocationState');
  var banner = document.getElementById('nearbyProximityBanner');

  if (locState) locState.style.display = 'none';
  if (banner) banner.style.display = 'flex';

  try {
    if (localStorage.getItem('kandid_feed_cache_nearby')) {
      localStorage.removeItem('kandid_feed_cache_nearby');
    }
  } catch (e) {}

  var reqCtx = (typeof _beginFeedAsyncRequest === 'function')
    ? _beginFeedAsyncRequest('nearby', 'nearby')
    : null;
  if (reqCtx && reqCtx.ownerChanged && container) {
    container.innerHTML = '';
    if (container.dataset) {
      delete container.dataset.nearbyLoading;
      delete container.dataset.nearbyError;
    }
  }

  var hasRenderedNearbyCards = Boolean(
    container &&
    container.children &&
    container.children.length > 0 &&
    !(container.dataset && (container.dataset.nearbyLoading || container.dataset.nearbyError))
  );
  if (emptyState && !hasRenderedNearbyCards) {
    emptyState.classList.add('hidden');
    emptyState.style.display = 'none';
  }
  if (container && !hasRenderedNearbyCards) {
    container.style.display = 'block';
    container.innerHTML = _feedCardSkeletonHtml(2);
    if (container.dataset) {
      container.dataset.nearbyLoading = '1';
      delete container.dataset.nearbyError;
    }
  }

  // Location first: Nearby is geographic, so a circle label alone is never
  // treated as proximity. Denial, timeout and unavailability are distinct.
  var fix = await _acquireNearbyFix();
  if (reqCtx && typeof _isFeedRequestCurrent === 'function' && !_isFeedRequestCurrent(reqCtx)) {
    return;
  }
  if (fix && fix.error) {
    if (container && container.dataset) {
      delete container.dataset.nearbyLoading;
      container.dataset.nearbyError = 'location';
    }
    if (container) container.innerHTML = '';
    _showNearbyLocationState(fix.error);
    return;
  }

  var data = null;
  try {
    // The fix travels in the JSON body, never the URL: query strings end up in
    // access logs, proxies and diagnostics, and a coordinate there is a leak.
    data = await apiRequest(
      '/api/nearby/feed',
      {
        method: 'POST',
        body: {
          lat: fix.lat,
          lon: fix.lon,
          accuracy: typeof fix.accuracy === 'number' ? fix.accuracy : 0
        }
      }
    );
  } catch (e) {
    data = { success: false, error: e && e.message ? e.message : 'Network error', _network: true };
  }
  if (reqCtx && typeof _isFeedRequestCurrent === 'function' && !_isFeedRequestCurrent(reqCtx)) {
    return;
  }
  if (data && data.success && data.location_required) {
    if (container && container.dataset) {
      delete container.dataset.nearbyLoading;
      container.dataset.nearbyError = 'location';
    }
    if (container) container.innerHTML = '';
    _showNearbyLocationState('unavailable');
    return;
  }
  if (data && data.success && Array.isArray(data.feed)) {
    var nearbyClusterCtx = data.clusters || data.clusters_by_id || data.clustersById || null;
    var cleanNearby = _filterNonCommunityFeedPosts(data.feed, nearbyClusterCtx);
    if (container && container.dataset) {
      delete container.dataset.nearbyLoading;
      delete container.dataset.nearbyError;
    }
    var nextCursor = String(data.next_cursor || '');
    var hasMore = Boolean(data.has_more && nextCursor && data.feed.length > 0);
    state._nearbyPagination = {
      cursor: nextCursor,
      hasMore: hasMore,
      isLoading: false,
      fix: { lat: fix.lat, lon: fix.lon, accuracy: typeof fix.accuracy === 'number' ? fix.accuracy : 0 },
      reqGen: (reqCtx && typeof reqCtx.requestGen === 'number') ? reqCtx.requestGen : 0
    };
    if (cleanNearby.length === 0) {
      if (emptyState) {
        emptyState.classList.remove('hidden');
        emptyState.style.display = 'flex';
      }
      if (container) {
        container.innerHTML = '';
        container.style.display = 'none';
      }
    } else {
      if (emptyState) {
        emptyState.classList.add('hidden');
        emptyState.style.display = 'none';
      }
      if (container) {
        container.style.display = 'block';
        container.innerHTML = '';

        // 1. Happening Nearby Header & Moments Cards
        var momentsBox = document.createElement('div');
        momentsBox.id = 'nearbyMomentsList';
        momentsBox.className = 'space-y-4';
        renderFeedCards(cleanNearby, momentsBox, { append: false, circle: 'nearby', clusters: nearbyClusterCtx });
        container.appendChild(momentsBox);
        if (hasMore) {
          var moreBtn = document.createElement('button');
          moreBtn.id = 'nearbyLoadMoreBtn';
          moreBtn.type = 'button';
          moreBtn.className = 'w-full mt-4 py-3 bg-zinc-900 hover:bg-zinc-800 border border-zinc-800 text-zinc-200 text-xs font-mono-tag uppercase tracking-wider rounded-2xl cursor-pointer transition';
          moreBtn.textContent = 'Load More Nearby';
          moreBtn.onclick = function() { loadMoreNearbyMoments(); };
          container.appendChild(moreBtn);
        }
      }
    }
  } else if (container && !hasRenderedNearbyCards) {
    if (container.dataset) {
      delete container.dataset.nearbyLoading;
      container.dataset.nearbyError = '1';
    }
    container.style.display = 'block';
    container.innerHTML = _feedErrorStateHtml(data, 'loadNearbyScreen()', "Couldn't load Nearby Moments.");
  }
}

async function loadMoreNearbyMoments() {
  var pg = state._nearbyPagination;
  if (!pg || pg.isLoading || !pg.hasMore || !pg.cursor || !pg.fix) return;
  var container = document.getElementById('nearbyMomentsContainer');
  var momentsBox = document.getElementById('nearbyMomentsList') || container;
  var moreBtn = document.getElementById('nearbyLoadMoreBtn');
  pg.isLoading = true;
  if (moreBtn) {
    moreBtn.disabled = true;
    moreBtn.textContent = 'Loading more...';
  }
  var data = null;
  try {
    data = await apiRequest(
      '/api/nearby/feed',
      {
        method: 'POST',
        body: {
          lat: pg.fix.lat,
          lon: pg.fix.lon,
          accuracy: pg.fix.accuracy,
          cursor: pg.cursor
        }
      }
    );
  } catch (e) {
    data = { success: false, error: e && e.message ? e.message : 'Network error', _network: true };
  } finally {
    if (state._nearbyPagination === pg) pg.isLoading = false;
  }
  if (state._nearbyPagination !== pg) return;
  if (data && data.success && Array.isArray(data.feed)) {
    var clusterCtx = data.clusters || data.clusters_by_id || data.clustersById || null;
    var cleanMore = _filterNonCommunityFeedPosts(data.feed, clusterCtx);
    if (cleanMore.length > 0 && momentsBox) {
      renderFeedCards(cleanMore, momentsBox, { append: true, circle: 'nearby', clusters: clusterCtx });
    }
    pg.cursor = String(data.next_cursor || '');
    pg.hasMore = Boolean(data.has_more && pg.cursor && data.feed.length > 0);
    if (moreBtn) {
      moreBtn.disabled = false;
      if (pg.hasMore) {
        moreBtn.textContent = 'Load More Nearby';
      } else {
        moreBtn.style.display = 'none';
      }
    }
  } else if (moreBtn) {
    moreBtn.disabled = false;
    moreBtn.textContent = 'Retry Load More';
  }
}
window.loadMoreNearbyMoments = loadMoreNearbyMoments;
window.loadNearbyScreen = loadNearbyScreen;

// =====================================================================
// FEATURE 1: DEDICATED CONNECTED FRIENDS ENGINE
// =====================================================================
async function loadConnectedFriends() {
  var container = document.getElementById('connectedFriendsList');
  if (!container) return;
  container.innerHTML = '<div class="text-center py-6 text-xs text-zinc-500 font-mono-tag">Loading connected friends...</div>';

  var data = await apiRequest('/api/friends');
  if (data && data.success && Array.isArray(data.friends)) {
    var friends = data.friends;
    if (friends.length === 0) {
      container.innerHTML =
        '<div class="bg-zinc-950 border border-zinc-800/80 rounded-2xl p-6 text-center space-y-2">' +
          '<div class="text-2xl">👥</div>' +
          '<h3 class="text-xs font-bold text-white font-mono-tag uppercase">NO CONNECTED FRIENDS YET</h3>' +
          '<p class="text-[11px] text-zinc-400 font-sans">Connect with people across your campus and spaces to start conversations.</p>' +
          '<button class="mt-2 px-4 py-2 bg-amber-500 hover:bg-amber-400 text-black font-extrabold text-[10px] rounded-xl font-mono-tag cursor-pointer active:scale-95 transition-all shadow-md" onclick="switchScreenView(\'search\')">DISCOVER PEOPLE IN COMMUNITY →</button>' +
        '</div>';
      return;
    }

    container.innerHTML = '';
    friends.forEach(function(f) {
      var item = document.createElement('div');
      item.className = 'bg-zinc-950 border border-zinc-800/80 rounded-2xl p-3 flex items-center justify-between gap-3 shadow-md hover:border-zinc-700 transition';

      var avatarSrc = (f.avatar_url && !f.avatar_url.includes('api.dicebear.com')) ? f.avatar_url : '';
      var name = escapeHtml(f.name || 'Kindid Member');
      var handle = escapeHtml(f.handle || 'user');
      var campus = escapeHtml(f.campus || 'North City University');

      var isOnline = (typeof isUserOnline === 'function') ? isUserOnline(f.last_active) : false;
      var statusDot = isOnline ? '<span class="w-2 h-2 rounded-full bg-emerald-500 shadow-[0_0_8px_rgba(16,185,129,0.8)]" title="Online now"></span>' : '<span class="w-2 h-2 rounded-full bg-zinc-600" title="Offline"></span>';

      item.innerHTML =
        '<div class="flex items-center gap-3 cursor-pointer" onclick="openUserProfile(\'' + f.id + '\')">' +
          '<div class="relative w-10 h-10 rounded-xl bg-zinc-900 border border-zinc-800 overflow-hidden flex-shrink-0 flex items-center justify-center">' +
            (avatarSrc ? '<img src="' + escapeHtml(avatarSrc) + '" class="w-full h-full object-cover" onerror="this.style.display=\047none\047">' : '') +
          '</div>' +
          '<div class="space-y-0.5">' +
            '<div class="flex items-center gap-1.5">' +
              '<h4 class="text-xs font-bold text-white leading-tight">' + name + '</h4>' +
              statusDot +
            '</div>' +
            '<p class="text-[10px] text-amber-400 font-mono-tag">@' + handle + '</p>' +
            '<span class="text-[9px] text-zinc-500 font-mono-tag uppercase">' + campus + '</span>' +
          '</div>' +
        '</div>' +
        '<button class="px-3 py-1.5 bg-zinc-900 hover:bg-amber-500 hover:text-black border border-zinc-800 text-zinc-300 font-mono-tag text-[10px] font-bold rounded-xl transition cursor-pointer active:scale-95 flex items-center gap-1 flex-shrink-0" onclick="openChatWithUser(\'' + f.id + '\', \'' + jsAttr(name) + '\', \'' + jsAttr(handle) + '\', \'' + jsAttr(avatarSrc) + '\')">' +
          '<span>💬</span> <span>MESSAGE</span>' +
        '</button>';

      container.appendChild(item);
    });
  }
}
window.loadConnectedFriends = loadConnectedFriends;

function openChatWithUser(userId, name, handle, avatarUrl, isOnline) {
  openChatThread(userId, name, handle, avatarUrl, isOnline);
}
window.openChatWithUser = openChatWithUser;

function switchChatSubTab(tab) {
  if (tab === 'friends') {
    startNewChatFromConnections();
  } else {
    exitChatNewMsgState();
  }
}
window.switchChatSubTab = switchChatSubTab;

async function connectWithUser(userId, btnEl) {
  if (!userId) return;
  if (btnEl) {
    btnEl.disabled = true;
    btnEl.textContent = 'CONNECTING...';
  }
  var res = await apiRequest('/api/friends/connect', {
    method: 'POST',
    body: JSON.stringify({ friendId: userId })
  });

  if (res && res.success) {
    var isNowConnected = (res.status === 'connected');
    showToast(isNowConnected ? 'Connection established' : 'Connection request sent ✉️');
    if (btnEl) {
      if (isNowConnected) {
        btnEl.className = 'px-3 py-1.5 bg-neutral-900 border border-neutral-700 text-gray-300 rounded-full text-[10px] font-bold flex-shrink-0';
        btnEl.textContent = 'CONNECTED';
        btnEl.disabled = true;
      } else {
        btnEl.className = 'px-3 py-1.5 bg-neutral-900 border border-neutral-800 text-amber-400 rounded-full text-[10px] font-bold flex-shrink-0';
        btnEl.textContent = 'REQUESTED';
        btnEl.disabled = true;
      }
    }
  } else {
    showToast('Could not connect: ' + (res ? res.error : 'Network error'));
    if (btnEl) {
      btnEl.disabled = false;
      btnEl.className = 'px-3.5 py-1.5 bg-amber-500 hover:bg-amber-400 text-black rounded-full text-[10px] font-bold transition flex-shrink-0 cursor-pointer';
      btnEl.textContent = 'CONNECT';
    }
  }
}
window.connectWithUser = connectWithUser;

// =====================================================================
// FEATURE 2: SELFIE KINDMOJI REACTION CAPTURE ENGINE
// =====================================================================
var realmojiMediaStream = null;

async function openRealmojiCapture(postId) {
  state.activeReactPostId = postId;
  var modal = document.getElementById('realmojiCaptureModal');
  var video = document.getElementById('realmojiVideo');
  if (!modal || !video) return;

  modal.style.display = 'flex';
  try {
    if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia) {
      realmojiMediaStream = await navigator.mediaDevices.getUserMedia({
        video: { facingMode: 'user', width: { ideal: 400 }, height: { ideal: 400 } },
        audio: false
      });
      video.srcObject = realmojiMediaStream;
      video.play().catch(function(e){ console.warn(e); });
    }
  } catch(e) {
    console.warn('Selfie reaction camera error:', e);
    showToast('Front camera permission needed for a selfie reaction');
  }
}
window.openRealmojiCapture = openRealmojiCapture;

function closeRealmojiCapture() {
  var modal = document.getElementById('realmojiCaptureModal');
  if (modal) modal.style.display = 'none';
  if (realmojiMediaStream) {
    realmojiMediaStream.getTracks().forEach(function(t) { t.stop(); });
    realmojiMediaStream = null;
  }
}
window.closeRealmojiCapture = closeRealmojiCapture;

async function snapAndSendRealmoji() {
  var video = document.getElementById('realmojiVideo');
  var canvas = document.getElementById('realmojiCanvas');
  if (!video || !canvas) return;

  canvas.width = 200;
  canvas.height = 200;
  var ctx = canvas.getContext('2d');
  ctx.drawImage(video, 0, 0, 200, 200);
  var dataUrl = canvas.toDataURL('image/jpeg', 0.8);

  showToast('Sending your selfie reaction... 🤳');
  closeRealmojiCapture();

  var res = await apiRequest('/api/react', {
    method: 'POST',
    body: JSON.stringify({
      postId: state.activeReactPostId,
      emoji: '🤳',
      customPhoto: dataUrl
    })
  });

  if (res && res.success) {
    showToast('Selfie reaction posted! +15 XP');
    if (typeof loadFeedMoments === 'function') loadFeedMoments(state.activeCircle || 'foryou');
  } else {
    showToast('Reaction failed: ' + (res ? res.error : 'Network error'));
  }
}
window.snapAndSendRealmoji = snapAndSendRealmoji;

// =====================================================================
// FEATURE 3: SPONTANEOUS DAILY ALERT ENGINE ("⚠️ TIME TO KINDID")
// =====================================================================
var dailyPrompts = [
  'POV: Your current view',
  "Vibe check: What's the scene right now?",
  'The fuel keeping you alive today',
  'Show us your world right now',
  'Who are you with right now?'
];

var dailyAlertSeconds = 420;
var dailyAlertInterval = null;

function isTodayMomentCaptured() {
  var todayStr = new Date().toISOString().split('T')[0];
  var lastCap = localStorage.getItem('kandid_last_captured_date');
  if (lastCap === todayStr) return true;
  if (state.hasCapturedToday) return true;
  return false;
}
window.isTodayMomentCaptured = isTodayMomentCaptured;

function markDailyAlertCompleted() {
  var todayStr = new Date().toISOString().split('T')[0];
  localStorage.setItem('kandid_last_captured_date', todayStr);
  state.hasCapturedToday = true;

  if (dailyAlertInterval) {
    clearInterval(dailyAlertInterval);
    dailyAlertInterval = null;
  }

  var banner = document.getElementById('dailyKandidAlertBanner');
  if (banner) {
    banner.style.display = 'none';
  }
}
window.markDailyAlertCompleted = markDailyAlertCompleted;

function initDailyKandidAlert() {
  var banner = document.getElementById('dailyKandidAlertBanner');
  var countdownEl = document.getElementById('dailyAlertCountdown');
  var promptDescEl = banner ? banner.querySelector('p') : null;
  if (!banner || !countdownEl) return;

  if (isTodayMomentCaptured()) {
    banner.style.display = 'none';
    if (dailyAlertInterval) {
      clearInterval(dailyAlertInterval);
      dailyAlertInterval = null;
    }
    return;
  }

  var currentPrompt = dailyPrompts[Math.floor(Math.random() * dailyPrompts.length)];
  if (promptDescEl) {
    promptDescEl.textContent = 'Mission: ' + currentPrompt;
  }
  state.activeDailyPrompt = currentPrompt;

  banner.style.display = 'flex';
  if (!dailyAlertSeconds || dailyAlertSeconds <= 0) {
    dailyAlertSeconds = 420;
  }

  if (dailyAlertInterval) clearInterval(dailyAlertInterval);
  dailyAlertInterval = setInterval(function() {
    if (isTodayMomentCaptured()) {
      clearInterval(dailyAlertInterval);
      dailyAlertInterval = null;
      banner.style.display = 'none';
      return;
    }
    dailyAlertSeconds--;
    if (dailyAlertSeconds <= 0) {
      clearInterval(dailyAlertInterval);
      dailyAlertInterval = null;
      countdownEl.textContent = '00:00';
      banner.style.display = 'none';
    } else {
      var mins = Math.floor(dailyAlertSeconds / 60);
      var secs = dailyAlertSeconds % 60;
      countdownEl.textContent = (mins < 10 ? '0' : '') + mins + ':' + (secs < 10 ? '0' : '') + secs;
    }
  }, 1000);
}
window.initDailyKandidAlert = initDailyKandidAlert;

function dismissDailyAlert() {
  var banner = document.getElementById('dailyKandidAlertBanner');
  if (banner) banner.style.display = 'none';
  if (dailyAlertInterval) {
    clearInterval(dailyAlertInterval);
    dailyAlertInterval = null;
  }
}
window.dismissDailyAlert = dismissDailyAlert;

// =====================================================================
// FEATURE 4: 1-TAP CAMPUS INVITE ENGINE (+100 XP)
// =====================================================================
function shareCampusInvite() {
  var handle = state.currentUser ? state.currentUser.handle : 'member';
  var inviteUrl = 'https://kindid.in/invite/@' + handle.replace('@', '');
  var text = 'Join me on Kindid — real dual-camera moments and 3-second ambient audio: ' + inviteUrl;

  if (navigator.share) {
    navigator.share({
      title: 'Join me on Kindid',
      text: text,
      url: inviteUrl
    }).then(function() {
      showToast('Invite shared · +100 XP');
    }).catch(function() {
      copyInviteToClipboard(inviteUrl);
    });
  } else {
    copyInviteToClipboard(inviteUrl);
  }
}
window.shareCampusInvite = shareCampusInvite;

function copyInviteToClipboard(text) {
  navigator.clipboard.writeText(text).then(function() {
    showToast('Invite link copied · +100 XP');
  }).catch(function() {
    showToast('Invite link: ' + text);
  });
}
window.copyInviteToClipboard = copyInviteToClipboard;

// =====================================================================
// =====================================================================
// FEATURE 5: MEMORIES ARCHIVE (UNIFIED WITH JOURNAL ENGINE)
// =====================================================================
// Functions filterMemoriesByMonth and renderMemoriesFeed are implemented above in Section 5.

// Start Daily Kindid Alert after 5 minutes of app usage
setTimeout(function() {
  initDailyKandidAlert();
}, 5 * 60 * 1000); // 5 Minutes (300,000 ms)

// =============================================================================
// AUTHENTIC VIRAL GRAPH & MOMENT CLUSTERS FRONTEND MODULE
// =============================================================================
state.activeClusterContext = null;
state.currentViewingCluster = null;
state.activeClusterMomentId = null;

async function openMomentClusterModal(clusterId, momentId) {
  var modal = document.getElementById('momentClusterModal');
  if (!modal) return;

  state.currentViewingCluster = null;
  state.activeClusterMomentId = momentId || null;

  var titleEl = document.getElementById('momentClusterTitle');
  var contextTextEl = document.getElementById('momentClusterContextText');
  var countEl = document.getElementById('momentClusterPerspectivesCount');
  var headerPerspEl = document.getElementById('momentClusterPerspectivesHeader');
  var attTextEl = document.getElementById('momentClusterAttendanceText');
  var iWasThereBtn = document.getElementById('momentClusterIWasThereBtn');
  var primaryEl = document.getElementById('momentClusterPrimaryShowcase');
  var listEl = document.getElementById('momentClusterPerspectivesList');
  var connArea = document.getElementById('momentClusterConnectionArea');
  var connPrompt = document.getElementById('momentClusterConnectionPrompt');
  var connBtn = document.getElementById('momentClusterConnectBtn');
  var addBtn = document.getElementById('momentClusterAddPerspectiveBtn');
  var noticeEl = document.getElementById('momentClusterAttendanceNotice');

  if (listEl) listEl.innerHTML = '<div class="p-4 text-center text-xs text-zinc-500 font-mono-tag">Loading perspectives...</div>';
  modal.style.display = 'flex';

  var clusterCtx = _beginScopedAsyncRequest({
    bucket: 'scoped',
    channel: 'clusterModal',
    requireVisibleModalId: 'momentClusterModal'
  });

  var clusterData = null;
  if (clusterId) {
    var res = await apiRequest('/api/cluster/' + encodeURIComponent(clusterId));
    if (!_isScopedAsyncRequestCurrent(clusterCtx)) return;
    if (res && res.success && res.cluster) {
      clusterData = res.cluster;
    }
  }

  if (!clusterData && momentId) {
    var eligRes = await apiRequest('/api/moment/' + encodeURIComponent(momentId) + '/eligibility');
    if (!_isScopedAsyncRequestCurrent(clusterCtx)) return;
    if (eligRes && eligRes.success && eligRes.cluster_id) {
      var res2 = await apiRequest('/api/cluster/' + encodeURIComponent(eligRes.cluster_id));
      if (!_isScopedAsyncRequestCurrent(clusterCtx)) return;
      if (res2 && res2.success && res2.cluster) {
        clusterData = res2.cluster;
      }
    }
  }

  if (!_isScopedAsyncRequestCurrent(clusterCtx)) return;

  if (clusterData && typeof _recordKnownClusterMetadata === 'function') {
    _recordKnownClusterMetadata(clusterData);
  }

  state.currentViewingCluster = clusterData;

  if (!clusterData) {
    if (listEl) listEl.innerHTML = '<div class="py-6 text-center text-xs text-zinc-500 font-mono-tag">No perspectives yet</div>';
    if (countEl) countEl.textContent = '0 perspectives';
    if (headerPerspEl) headerPerspEl.textContent = 'PERSPECTIVES · 0';
    if (attTextEl) attTextEl.textContent = '0 people were there';
    if (iWasThereBtn) {
      iWasThereBtn.textContent = 'I Was There';
      iWasThereBtn.className = 'px-3 py-1.5 rounded-xl bg-zinc-900 hover:bg-zinc-800 border border-zinc-700/60 text-zinc-300 hover:text-white text-[10px] font-mono-tag font-semibold transition cursor-pointer shrink-0';
      iWasThereBtn.removeAttribute('disabled');
      iWasThereBtn.onclick = function(e) {
        if (e) e.stopPropagation();
        handleClusterModalIWasThere();
      };
    }
    if (addBtn) {
      addBtn.style.display = 'flex';
      addBtn.className = 'w-full py-3 bg-amber-500/10 hover:bg-amber-500/20 border border-amber-500/40 text-amber-400 active:scale-[0.99] font-bold text-xs font-mono-tag rounded-2xl transition flex items-center justify-center gap-2 cursor-pointer shadow-sm';
      addBtn.onclick = function() {
        handleAddPerspectiveClick();
      };
    }
    if (noticeEl) noticeEl.style.display = 'none';
    return;
  }

  var attCount = clusterData.attendance_count || (clusterData.participants ? clusterData.participants.length : 0);
  var isAttended = Boolean(clusterData.is_attended || (clusterData.participants && state.currentUser && clusterData.participants.some(function(p) { return p.id === state.currentUser.id; })));

  if (titleEl) titleEl.textContent = 'One Real Moment — ' + ((clusterData.perspectives_count || 0) + 1) + ' Perspectives';
  if (contextTextEl) contextTextEl.textContent = clusterData.originating_context || 'Shared Context';
  if (countEl) countEl.textContent = (clusterData.perspectives_count || 0) + ' perspective' + ((clusterData.perspectives_count === 1) ? '' : 's');
  if (headerPerspEl) headerPerspEl.textContent = 'PERSPECTIVES · ' + (clusterData.perspectives_count || 0);
  if (attTextEl) attTextEl.textContent = attCount + (attCount === 1 ? ' person was there' : ' people were there');

  if (iWasThereBtn) {
    if (isAttended) {
      iWasThereBtn.innerHTML = '<span class="text-zinc-400 font-bold">✓</span> <span>I Was There</span>';
      iWasThereBtn.className = 'px-3 py-1.5 rounded-xl bg-zinc-900/60 border border-zinc-800 text-zinc-400 font-medium text-[10px] font-mono-tag flex items-center gap-1.5 shrink-0 cursor-default select-none';
      iWasThereBtn.setAttribute('disabled', 'true');
      iWasThereBtn.onclick = null;
    } else {
      iWasThereBtn.textContent = 'I Was There';
      iWasThereBtn.className = 'px-3 py-1.5 rounded-xl bg-zinc-900 hover:bg-zinc-800 border border-zinc-700/60 text-zinc-300 hover:text-white text-[10px] font-mono-tag font-semibold transition cursor-pointer shrink-0';
      iWasThereBtn.removeAttribute('disabled');
      iWasThereBtn.onclick = function(e) {
        if (e) e.stopPropagation();
        handleClusterModalIWasThere();
      };
    }
  }

  if (addBtn) {
    addBtn.style.display = 'flex';
    addBtn.className = 'w-full py-3 bg-amber-500/10 hover:bg-amber-500/20 border border-amber-500/40 text-amber-400 active:scale-[0.99] font-bold text-xs font-mono-tag rounded-2xl transition flex items-center justify-center gap-2 cursor-pointer shadow-sm';
  }
  if (noticeEl) noticeEl.style.display = 'none';

  if (primaryEl && clusterData.primary_moment) {
    var pm = clusterData.primary_moment;
    primaryEl.innerHTML =
      '<div class="p-3.5 rounded-2xl bg-zinc-900/60 border border-zinc-800 space-y-2">' +
        '<div class="flex items-center justify-between text-[10px] font-mono-tag">' +
          '<span class="text-amber-400 font-bold uppercase tracking-wider text-[9px]">PRIMARY MOMENT</span>' +
          '<span class="text-zinc-500">@' + escapeHtml(pm.author_handle || 'creator') + '</span>' +
        '</div>' +
        '<div class="aspect-[16/10] bg-black rounded-xl overflow-hidden relative">' +
          '<img src="' + escapeHtml(pm.main_img || '') + '" class="w-full h-full object-cover" alt="" onerror="this.style.opacity=\'0\';">' +
        '</div>' +
        (String(pm.caption || '').trim() ? '<p class="text-xs text-zinc-200 font-normal leading-relaxed">"' + escapeHtml(pm.caption) + '"</p>' : '') +
      '</div>';
  }

  if (listEl) {
    if (clusterData.perspectives && clusterData.perspectives.length > 0) {
      listEl.innerHTML = '';
      clusterData.perspectives.forEach(function(persp) {
        var isOwner = Boolean(state.currentUser && persp.user_id && state.currentUser.id === persp.user_id);
        var rightActionHtml = isOwner
          ? '<div class="flex items-center gap-1.5">' +
              '<span class="text-zinc-500 text-[9px]">' + escapeHtml(persp.location_city || 'Campus') + '</span>' +
              '<button onclick="event.stopPropagation(); handleDeletePerspectiveMoment(\'' + jsAttr(persp.id) + '\')" class="px-2 py-0.5 rounded-lg bg-red-950/40 hover:bg-red-900/60 border border-red-500/40 text-red-400 hover:text-red-300 font-mono-tag text-[9px] font-bold transition cursor-pointer flex items-center gap-1 active:scale-95" title="Delete perspective"><span>🗑️</span></button>' +
            '</div>'
          : '<span class="text-zinc-500">' + escapeHtml(persp.location_city || 'Campus') + '</span>';

        var perspImgSrc = persp.main_img || persp.pip_img || '';
        var perspImgHtml = perspImgSrc
          ? '<div class="aspect-[16/10] bg-black rounded-xl overflow-hidden relative">' +
              '<img src="' + escapeHtml(perspImgSrc) + '" class="w-full h-full object-cover" alt="" onerror="this.style.opacity=\'0\';">' +
            '</div>'
          : '';

        var card = document.createElement('div');
        card.className = 'p-3 rounded-2xl bg-zinc-900/50 border border-zinc-800/80 space-y-2';
        card.innerHTML =
          '<div class="flex items-center justify-between text-[10px] font-mono-tag">' +
            '<div class="flex items-center gap-1.5">' +
              '<div class="w-5 h-5 rounded-full bg-zinc-800 flex items-center justify-center font-bold text-amber-400 text-[9px]">' + escapeHtml(persp.avatar_letter || 'K') + '</div>' +
              '<span class="text-zinc-300 font-bold">@' + escapeHtml(persp.author_handle || 'user') + '</span>' +
            '</div>' +
            rightActionHtml +
          '</div>' +
          perspImgHtml +
          '<p class="text-xs text-zinc-300 font-normal leading-relaxed">"' + escapeHtml(persp.caption || 'Perspective.') + '"</p>';
        listEl.appendChild(card);
      });
    } else {
      listEl.innerHTML = '<div class="py-6 text-center text-xs text-zinc-500 font-mono-tag">No perspectives yet</div>';
    }
  }

  if (connArea && clusterData.connection_suggestion && clusterData.connection_suggestion.suggested) {
    connArea.style.display = 'block';
    if (connPrompt) connPrompt.textContent = clusterData.connection_suggestion.message;
    if (connBtn) {
      connBtn.onclick = function() {
        connectWithClusterMember(clusterData.connection_suggestion.target_user_id, clusterData.connection_suggestion.target_handle);
      };
    }
  } else if (connArea) {
    connArea.style.display = 'none';
  }

  if (addBtn) {
    addBtn.onclick = function() {
      openPerspectiveCapture(clusterData.id, clusterData.community_id, clusterData.originating_context);
    };
  }
}
window.openMomentClusterModal = openMomentClusterModal;

function closeMomentClusterModal() {
  _nextScopedChannelGen('scoped', 'clusterModal');
  var modal = document.getElementById('momentClusterModal');
  if (modal) modal.style.display = 'none';
  state.currentViewingCluster = null;
  state.activeClusterMomentId = null;
  state.activeClusterContext = null;
  state.activeClusterCommunityId = null;
  state.activeClusterContextName = null;
}
window.closeMomentClusterModal = closeMomentClusterModal;

async function handleClusterModalIWasThere() {
  var c = state.currentViewingCluster;
  var momentId = (c && c.primary_moment && c.primary_moment.id)
    ? c.primary_moment.id
    : (c && (c.originator_moment_id || c.moment_id))
      ? (c.originator_moment_id || c.moment_id)
      : (state.activeClusterMomentId || '');
  if (!momentId) {
    showToast('Moment reference not found.');
    return;
  }
  var iWasThereBtn = document.getElementById('momentClusterIWasThereBtn');
  if (iWasThereBtn && (iWasThereBtn.disabled || (iWasThereBtn.textContent && iWasThereBtn.textContent.indexOf('✓') !== -1))) {
    showToast('I Was There is already recorded for you.');
    return;
  }
  if (iWasThereBtn) iWasThereBtn.style.opacity = '0.5';
  try {
    var res = await apiRequest('/api/moment/' + encodeURIComponent(momentId) + '/i-was-there', {
      method: 'POST',
      body: JSON.stringify({ moment_id: momentId })
    });
    if (iWasThereBtn) iWasThereBtn.style.opacity = '1';
    if (res && res.success) {
      showToast(res.message || 'Participation recorded! ✦');
      if (c) {
        c.is_attended = true;
        c.attendance_count = res.attendance_count || ((c.attendance_count || 0) + (res.already_participated ? 0 : 1));
      }
      _syncAttendedMomentCache(momentId, res.cluster_id || (c && c.id) || '');
      _getIWasThereBtns(momentId).forEach(function(btn) {
        _applyIWasThereBtnAttended(btn, momentId, res.cluster_id || (c && c.id) || '');
      });
      if (iWasThereBtn) {
        iWasThereBtn.innerHTML = '<span class="text-zinc-400 font-bold">✓</span> <span>I Was There</span>';
        iWasThereBtn.className = 'px-3 py-1.5 rounded-xl bg-zinc-900/60 border border-zinc-800 text-zinc-400 font-medium text-[10px] font-mono-tag flex items-center gap-1.5 shrink-0 cursor-default select-none';
        iWasThereBtn.setAttribute('disabled', 'true');
        iWasThereBtn.onclick = null;
      }
      var attTextEl = document.getElementById('momentClusterAttendanceText');
      var finalCount = res.attendance_count || (c ? c.attendance_count : 1);
      if (attTextEl) attTextEl.textContent = finalCount + (finalCount === 1 ? ' person was there' : ' people were there');

      var addBtn = document.getElementById('momentClusterAddPerspectiveBtn');
      var noticeEl = document.getElementById('momentClusterAttendanceNotice');
      if (addBtn) addBtn.style.display = 'flex';
      if (noticeEl) noticeEl.style.display = 'none';
    } else {
      var err = 'Participation not authorized.';
      if (res && (res.code === 'COMMUNITY_MEMBERSHIP_REQUIRED' || res.code === 'COMMUNITY_RESTRICTED')) {
        err = 'This private event is only accessible to community members.';
      } else if (res && (res.error || res.message)) {
        err = res.error || res.message;
      }
      showToast(err);
    }
  } catch(e) {
    if (iWasThereBtn) iWasThereBtn.style.opacity = '1';
    showToast('Failed to record participation.');
  }
}
window.handleClusterModalIWasThere = handleClusterModalIWasThere;

function _getIWasThereBtns(momentId) {
  var targetId = String(momentId || '');
  var matches = [];
  if (!targetId || typeof document === 'undefined' || !document || !document.querySelectorAll) {
    return matches;
  }
  document.querySelectorAll('.i-was-there-btn').forEach(function(btn) {
    if (btn && btn.dataset && btn.dataset.momentId === targetId) {
      matches.push(btn);
    }
  });
  return matches;
}

function _applyIWasThereBtnAttended(btn, momentId, clusterId) {
  if (!btn) return;
  var variant = (btn.dataset && btn.dataset.variant) || 'stream';
  if (variant === 'sequence') {
    btn.innerHTML = '<span class="font-bold">✓</span> <span>WAS THERE</span>';
    btn.className = 'i-was-there-btn inline-flex items-center justify-center gap-0.5 px-2 py-0.5 text-[7.5px] rounded-full bg-amber-500/10 hover:bg-amber-500/20 border border-amber-500/30 text-amber-400 hover:text-amber-300 font-mono-tag font-semibold tracking-wider uppercase cursor-pointer active:scale-95 transition select-none whitespace-nowrap';
  } else {
    btn.innerHTML = '<span class="font-bold">✓</span> <span>was there</span>';
    btn.className = 'i-was-there-btn inline-flex items-center justify-center gap-1 h-6 px-2.5 rounded-full bg-amber-500/10 hover:bg-amber-500/20 border border-amber-500/30 text-amber-400 hover:text-amber-300 text-[10px] font-semibold tracking-tight cursor-pointer active:scale-95 transition select-none whitespace-nowrap shadow-sm';
  }
  if (btn.dataset) {
    btn.dataset.attended = '1';
    if (clusterId) btn.dataset.clusterId = clusterId;
    delete btn.dataset.pending;
  }
  btn.removeAttribute('disabled');
  btn.disabled = false;
  btn.setAttribute('aria-pressed', 'true');
  btn.setAttribute('title', variant === 'sequence' ? 'You marked: WAS THERE' : 'You marked: was there');
  btn.onclick = function(e) {
    if (e) e.stopPropagation();
    handleIWasThereClick(momentId);
  };
}

function _restoreIWasThereBtns(originalStates) {
  originalStates.forEach(function(s) {
    s.el.innerHTML = s.html;
    s.el.className = s.className;
    if (s.el.dataset) {
      delete s.el.dataset.pending;
      if (s.attendedAttr) s.el.dataset.attended = s.attendedAttr;
      else delete s.el.dataset.attended;
    }
    if (s.disabledAttr !== null) {
      s.el.setAttribute('disabled', s.disabledAttr);
      s.el.disabled = true;
    } else {
      s.el.removeAttribute('disabled');
      s.el.disabled = false;
    }
    if (s.ariaPressed !== null) s.el.setAttribute('aria-pressed', s.ariaPressed);
    else s.el.removeAttribute('aria-pressed');
    if (s.onclickAttr !== null) s.el.setAttribute('onclick', s.onclickAttr);
    if (typeof s.onclick === 'function') s.el.onclick = s.onclick;
  });
}

function _syncAttendedMomentCache(momentId, clusterId) {
  if (!momentId) return;
  if (!state.attendedMoments) state.attendedMoments = new Set();
  state.attendedMoments.add(momentId);
  if (state.momentCache && state.momentCache[momentId]) {
    state.momentCache[momentId].is_attended = true;
    if (clusterId) state.momentCache[momentId].cluster_id = clusterId;
  }
  if (Array.isArray(state.campusLastLoadedMoments)) {
    state.campusLastLoadedMoments.forEach(function(item) {
      if (item && item.id === momentId) {
        item.is_attended = true;
        if (clusterId) item.cluster_id = clusterId;
      }
    });
  }
}

async function handleIWasThereClick(momentId, openCaptureAfter) {
  if (!momentId) {
    showToast('Moment reference not found.');
    return;
  }
  var btns = _getIWasThereBtns(momentId);
  if (!openCaptureAfter) {
    if (btns.some(function(b) { return b.dataset && b.dataset.pending === '1'; })) {
      return;
    }
    var alreadyMarked = btns.some(function(b) { return b.dataset && b.dataset.attended === '1'; });
    if (alreadyMarked) {
      var knownClusterId = '';
      for (var i = 0; i < btns.length; i++) {
        if (btns[i].dataset && btns[i].dataset.clusterId) {
          knownClusterId = btns[i].dataset.clusterId;
          break;
        }
      }
      if (!knownClusterId && state.momentCache && state.momentCache[momentId] && state.momentCache[momentId].cluster_id) {
        knownClusterId = state.momentCache[momentId].cluster_id;
      }
      showToast('You marked "was there" ✓');
      openMomentClusterModal(knownClusterId, momentId);
      return;
    }
  }

  var originalStates = [];
  btns.forEach(function(btn) {
    originalStates.push({
      el: btn,
      html: btn.innerHTML,
      className: btn.className,
      onclick: btn.onclick,
      onclickAttr: btn.getAttribute ? btn.getAttribute('onclick') : null,
      disabledAttr: btn.getAttribute ? btn.getAttribute('disabled') : null,
      ariaPressed: btn.getAttribute ? btn.getAttribute('aria-pressed') : null,
      attendedAttr: (btn.dataset && btn.dataset.attended) || ''
    });
    if (btn.dataset) btn.dataset.pending = '1';
    var variant = (btn.dataset && btn.dataset.variant) || 'stream';
    if (variant === 'sequence') {
      btn.innerHTML = '<span class="font-bold">✓</span> <span>WAS THERE</span>';
    } else {
      btn.innerHTML = '<span class="font-bold">✓</span> <span>was there</span>';
      btn.className = 'i-was-there-btn inline-flex items-center justify-center gap-1 h-6 px-2.5 rounded-full bg-amber-500/10 border border-amber-500/30 text-amber-400 text-[10px] font-semibold tracking-tight cursor-default select-none whitespace-nowrap shadow-sm';
    }
    btn.setAttribute('disabled', 'true');
    btn.disabled = true;
    btn.onclick = null;
  });

  try {
    var res = await apiRequest('/api/moment/' + encodeURIComponent(momentId) + '/i-was-there', {
      method: 'POST',
      body: JSON.stringify({ moment_id: momentId })
    });
    if (res && res.success) {
      showToast(res.message || 'Participation recorded! ✦');
      _syncAttendedMomentCache(momentId, res.cluster_id || '');
      btns.forEach(function(btn) {
        _applyIWasThereBtnAttended(btn, momentId, res.cluster_id || '');
      });

      if (openCaptureAfter) {
        closeMomentClusterModal();
        var commId = (res.context && res.context.community_id) || (res.cluster && res.cluster.community_id) || '';
        var loc = (res.context && res.context.location) || (res.cluster && res.cluster.originating_context) || '';
        openPerspectiveCapture(res.cluster_id, commId, loc);
      } else {
        openMomentClusterModal(res.cluster_id, momentId);
      }
    } else {
      _restoreIWasThereBtns(originalStates);

      if (res && (res._status === 401 || res.code === 'UNAUTHORIZED')) {
        showToast('Please log in to mark "was there".');
        if (typeof switchScreenView === 'function') switchScreenView('login');
      } else if (res && (res.code === 'COMMUNITY_MEMBERSHIP_REQUIRED' || res.code === 'COMMUNITY_RESTRICTED')) {
        showToast('This private event is only accessible to community members.');
      } else {
        var err = 'Participation not authorized.';
        if (res && res.code === 'OWN_MOMENT') {
          err = 'You cannot assert participation in your own moment.';
        } else if (res && res.code === 'BLOCKED_USER') {
          err = 'Unable to participate in this moment.';
        } else if (res && res.code === 'CLUSTER_COOLDOWN') {
          err = 'Please wait a moment before participating again.';
        } else if (res && (res.error || res.message)) {
          err = res.error || res.message;
        }
        showToast(err);
      }
    }
  } catch(e) {
    console.error('Error in handleIWasThereClick:', e);
    _restoreIWasThereBtns(originalStates);
    showToast('Failed to record participation.');
  }
}
window.handleIWasThereClick = handleIWasThereClick;

function handleAddPerspectiveClick() {
  var c = state.currentViewingCluster;
  if (c && c.id) {
    openPerspectiveCapture(c.id, c.community_id, c.originating_context);
  } else if (state.activeClusterMomentId) {
    handleIWasThereClick(state.activeClusterMomentId, true);
  } else {
    showToast('Moment context unavailable. Cannot add perspective.');
  }
}
window.handleAddPerspectiveClick = handleAddPerspectiveClick;

function openPerspectiveCapture(clusterId, communityId, location) {
  closeMomentClusterModal();
  if (window.KandidObservability && typeof window.KandidObservability.captureEvent === 'function') {
    window.KandidObservability.captureEvent('perspective_started', {
      cluster_id: String(clusterId || '')
    });
  }
  state.cameraContext = {
    mode: 'PERSPECTIVE',
    clusterId: clusterId,
    clusterName: location || 'Shared Event',
    communityId: communityId || null,
    source: 'event'
  };
  state.activeClusterContext = clusterId;
  state.activeClusterCommunityId = communityId || '';
  state.activeClusterContextName = location || 'Shared Event';
  state.reviewCameraContext = null;
  openCameraStudio('event', communityId);
  showToast('Optics ready. Capture your perspective for this cluster.');
}
window.openPerspectiveCapture = openPerspectiveCapture;

async function connectWithClusterMember(targetUserId, targetHandle) {
  try {
    var res = await apiRequest('/api/chat/send', {
      method: 'POST',
      body: JSON.stringify({
        recipientId: targetUserId,
        content: 'Hey @' + targetHandle + '! We shared a moment together on Kindid.'
      })
    });
    if (res && res.success) {
      if (typeof _syncSentChatMessageToInbox === 'function' && res.message) {
        _syncSentChatMessageToInbox((res.message && res.message.receiver_id) || targetUserId, res.message);
      }
      showToast('Connected with @' + targetHandle + '! Check Direct Messages.');
      var connArea = document.getElementById('momentClusterConnectionArea');
      if (connArea) connArea.style.display = 'none';
    } else {
      showToast('Connection request sent to @' + targetHandle);
    }
  } catch(e) {
    showToast('Connection sent.');
  }
}
window.connectWithClusterMember = connectWithClusterMember;

async function handleDeletePerspectiveMoment(postId) {
  if (!postId) return;
  if (!confirm('Are you sure you want to permanently delete your perspective?')) {
    return;
  }
  var mutEpoch = typeof _getFeedSessionEpoch === 'function' ? _getFeedSessionEpoch() : 0;
  var mutToken = typeof _getActiveAuthTokenValue === 'function' ? _getActiveAuthTokenValue() : '';
  showToast('Deleting perspective... 🗑️');
  try {
    var res = await apiRequest('/api/moments/delete', {
      method: 'POST',
      body: JSON.stringify({ postId: postId })
    });
    if (
      (typeof _getFeedSessionEpoch === 'function' && _getFeedSessionEpoch() !== mutEpoch) ||
      (typeof _getActiveAuthTokenValue === 'function' && _getActiveAuthTokenValue() !== mutToken)
    ) {
      return;
    }
    if (res && res.success) {
      showToast('Perspective deleted successfully.');
      var c = state.currentViewingCluster;
      var clusterId = (c && c.id) ? c.id : null;
      var momentId = (c && c.primary_moment) ? c.primary_moment.id : (state.activeClusterMomentId || '');
      if (clusterId) {
        openMomentClusterModal(clusterId, momentId);
      }
      if (typeof loadFeedMoments === 'function') loadFeedMoments('foryou');
      if (typeof loadCampusScreen === 'function') loadCampusScreen();
      if (typeof loadYouScreen === 'function') loadYouScreen();
    } else {
      showToast('Failed to delete: ' + (res ? (res.error || res.message) : 'Network error'));
    }
  } catch(e) {
    showToast('Failed to delete perspective.');
  }
}
window.handleDeletePerspectiveMoment = handleDeletePerspectiveMoment;


// =====================================================================
// FEED PULL-TO-REFRESH IMPLEMENTATION
// =====================================================================
(function initPullToRefresh() {
  var pStartY = 0;
  var isPulling = false;
  var viewport = document.getElementById('mainViewport');
  if (!viewport) return;

  viewport.addEventListener('touchstart', function(e) {
    if (viewport.scrollTop <= 0) {
      pStartY = e.touches[0].clientY;
      isPulling = true;
    }
  }, { passive: true });

  viewport.addEventListener('touchmove', function(e) {
    if (!isPulling) return;
  }, { passive: true });

  viewport.addEventListener('touchend', function(e) {
    if (!isPulling) return;
    isPulling = false;
    var pullDist = e.changedTouches[0].clientY - pStartY;
    // Trigger refresh if pulled down by > 130px
    if (pullDist > 130 && state.activeScreen === 'feed') {
      if (typeof playTactileFeedback === 'function') {
        playTactileFeedback('shutter');
      }
      if (typeof loadFeedMoments === 'function') {
        loadFeedMoments();
      }
    }
  });
})();

window.filterNotificationsView = function(type, button) {
  state.notifActiveFilter = type || 'all';
  var buttons = document.querySelectorAll('.filter-btn');
  buttons.forEach(function(btn) {
    btn.className = "flex-none bg-zinc-950 text-zinc-400 border border-zinc-800 rounded-full px-4 py-1.5 text-[10.5px] font-bold hover:border-zinc-600 transition-all active:scale-95 filter-btn";
  });

  if (button) {
    button.className = "flex-none bg-white text-black border border-white rounded-full px-4 py-1.5 text-[10.5px] font-bold shadow-md transition-all active:scale-95 filter-btn";
  }

  var reqContainer = document.getElementById('notificationsRequestsContainer');
  var hasPendingReqs = Boolean(reqContainer && reqContainer.children && reqContainer.children.length > 0);
  var reqEmpty = document.getElementById('notificationsRequestsEmpty');

  var sections = document.querySelectorAll('.notif-section');
  sections.forEach(function(section) {
    var secType = section.getAttribute('data-section');
    if (secType === 'requests') {
      if (state.notifActiveFilter === 'all') {
        section.style.display = hasPendingReqs ? 'block' : 'none';
        if (reqEmpty) reqEmpty.style.display = 'none';
      } else if (state.notifActiveFilter === 'requests') {
        section.style.display = 'block';
        if (reqEmpty) reqEmpty.style.display = hasPendingReqs ? 'none' : 'block';
      } else {
        section.style.display = 'none';
      }
      return;
    }
    if (state.notifActiveFilter === 'all' || secType === state.notifActiveFilter) {
      section.style.display = 'block';
    } else {
      section.style.display = 'none';
    }
  });
};

window.requestContactsSync = function() {
  showToast("Contact syncing is currently in early access preview.");
};

// =====================================================================
// CHAT PHOTO BFCACHE & LIFECYCLE LISTENERS
// =====================================================================
if (typeof window !== 'undefined' && !window._chatPhotoLifecycleBound) {
  window._chatPhotoLifecycleBound = true;

  window.addEventListener('pagehide', function(e) {
    if (e && e.persisted) {
      // Document entering BFCache: retain object URLs for back/forward restoration
      return;
    }
    // Non-persisted pagehide: abort pending work and release/revoke eligible private Blob URLs
    if (typeof ChatPhotoCache !== 'undefined') {
      ChatPhotoCache.clearAll(true);
    }
  });

  window.addEventListener('pageshow', function(e) {
    if (typeof ChatPhotoCache !== 'undefined') {
      ChatPhotoCache.checkUserOwnership();
    }
    if (e && e.persisted) {
      // BFCache restore: reconcile DOM sources and close viewer if pointing to missing/revoked URL
      var viewer = document.getElementById('chatPhotoViewer');
      var viewerImg = document.getElementById('chatPhotoViewerImg');
      if (viewer && !viewer.classList.contains('hidden')) {
        var pinned = ChatPhotoCache.getStats().pinnedUrl;
        if (!pinned || !viewerImg || !viewerImg.src) {
          closeChatPhotoViewer();
        }
      }
      var historyContainer = document.getElementById('chatMessageHistoryV2');
      if (historyContainer && state.activeScreen === 'chat-conversation' && typeof hydrateChatPhotos === 'function') {
        hydrateChatPhotos(historyContainer);
      }
    }
  });
}

// =====================================================================
// COMMUNITY ROOM (ANALOG FIELD-JOURNAL CONTROLLER)
// =====================================================================
(function initKandidCommunityRoom() {
  var ROOM_QUEUE_PREFIX = 'kandid_room_queue_v1:';
  var ROOM_MAX_IMAGE_BYTES = 10 * 1024 * 1024;
  var _roomBindingsInitialized = false;
  var _roomToastTimer = null;

  var _roomState = {
    ownerUserId: '',
    communityId: '',
    communityParam: '',
    community: null,
    entries: [],
    members: [],
    pendingQueue: [],
    activeEntryId: null,
    replyingTo: null,
    attachedPhoto: null, // { dataUrl, fileName, mimeType }
    isClosed: false,
    isLoading: false,
    pollInFlight: false,
    flushInFlight: false,
    requestGen: 0,
    lastRenderSignature: '',
    pinnedLightboxUrl: ''
  };

  function _getOwnerUid() {
    if (typeof getActiveUserId === 'function') return String(getActiveUserId() || '').trim();
    if (typeof state !== 'undefined' && state && state.currentUser && state.currentUser.id) {
      return String(state.currentUser.id).trim();
    }
    return '';
  }

  function _queueStorageKey(uid, cid) {
    if (!uid || !cid) return '';
    return ROOM_QUEUE_PREFIX + uid + ':' + cid;
  }

  function _loadQueueFromStorage(uid, cid) {
    var key = _queueStorageKey(uid, cid);
    if (!key || typeof localStorage === 'undefined') return [];
    try {
      var raw = localStorage.getItem(key);
      if (!raw) return [];
      var parsed = JSON.parse(raw);
      return Array.isArray(parsed) ? parsed.filter(function(q) {
        return q && q.localId && q.randomId && (q.text || q.pendingDataUrl);
      }) : [];
    } catch (e) {
      return [];
    }
  }

  function _saveQueueToStorage() {
    var uid = _roomState.ownerUserId;
    var cid = _roomState.communityId;
    var key = _queueStorageKey(uid, cid);
    if (!key || typeof localStorage === 'undefined') return;
    try {
      var items = _roomState.pendingQueue || [];
      if (!items.length) {
        localStorage.removeItem(key);
      } else {
        localStorage.setItem(key, JSON.stringify(items));
      }
    } catch (e) {
      // If quota exceeded with an image payload, store text metadata fallback safely
      try {
        var compact = (_roomState.pendingQueue || []).filter(function(q) { return !q.pendingDataUrl; });
        if (compact.length) localStorage.setItem(key, JSON.stringify(compact));
      } catch (_e2) {}
    }
  }

  function _clearAllRoomQueueStorage() {
    if (typeof localStorage === 'undefined') return;
    try {
      var toRemove = [];
      for (var i = 0; i < localStorage.length; i++) {
        var k = localStorage.key(i);
        if (k && k.indexOf(ROOM_QUEUE_PREFIX) === 0) toRemove.push(k);
      }
      toRemove.forEach(function(k) { localStorage.removeItem(k); });
    } catch (e) {}
  }

  function _showRoomToast(text) {
    var el = document.getElementById('communityRoomToast');
    if (!el) {
      if (typeof showToast === 'function') showToast(text);
      return;
    }
    el.textContent = String(text || '');
    el.classList.add('show');
    if (_roomToastTimer) clearTimeout(_roomToastTimer);
    _roomToastTimer = setTimeout(function() {
      el.classList.remove('show');
      _roomToastTimer = null;
    }, 2000);
  }

  function _parseUtcDate(raw) {
    if (!raw) return null;
    if (raw instanceof Date) return isNaN(raw.getTime()) ? null : raw;
    var s = String(raw).trim();
    if (!s) return null;
    if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}/.test(s) && s.indexOf('T') === -1) {
      s = s.replace(' ', 'T');
    }
    if (!/(?:Z|[+-]\d{2}:?\d{2})$/i.test(s)) {
      s += 'Z';
    }
    var dt = new Date(s);
    if (isNaN(dt.getTime())) return null;
    return dt;
  }

  function _format24h(dt) {
    if (!dt) return '--:--';
    return String(dt.getHours()).padStart(2, '0') + ':' + String(dt.getMinutes()).padStart(2, '0');
  }

  function _formatChapterLabel(dt) {
    if (!dt) return 'NOTES';
    var h = dt.getHours();
    var period = h < 12 ? 'MORNING' : (h < 17 ? 'AFTERNOON' : (h < 21 ? 'EVENING' : 'NIGHT'));
    var now = new Date();
    var todayMid = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
    var itemMid = new Date(dt.getFullYear(), dt.getMonth(), dt.getDate()).getTime();
    var diffDays = Math.round((todayMid - itemMid) / 86400000);
    if (diffDays <= 0) return 'TODAY · ' + period;
    if (diffDays === 1) return 'YESTERDAY · ' + period;
    var months = ['JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN', 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC'];
    var datePart = months[dt.getMonth()] + ' ' + dt.getDate();
    if (dt.getFullYear() !== now.getFullYear()) datePart += ', ' + dt.getFullYear();
    return datePart + ' · ' + period;
  }

  function _copyTextToClipboard(text) {
    var val = String(text || '');
    if (typeof navigator !== 'undefined' && navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(val).then(function() {
        _showRoomToast('COPIED TO CLIPBOARD');
      }).catch(function() {
        _legacyCopy(val);
      });
      return;
    }
    _legacyCopy(val);
  }

  function _legacyCopy(val) {
    if (typeof document === 'undefined') return;
    try {
      var ta = document.createElement('textarea');
      ta.value = val;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      document.body.removeChild(ta);
      _showRoomToast('COPIED TO CLIPBOARD');
    } catch (e) {}
  }

  function _makeRandomId() {
    var rand = '';
    if (typeof crypto !== 'undefined' && crypto.getRandomValues) {
      var buf = new Uint8Array(12);
      crypto.getRandomValues(buf);
      for (var i = 0; i < buf.length; i++) rand += ('0' + buf[i].toString(16)).slice(-2);
    } else {
      rand = Math.random().toString(16).slice(2) + Date.now().toString(16);
    }
    return 'rm_' + Date.now().toString(36) + '_' + rand.slice(0, 16);
  }

  function _computeRenderSignature(comm, serverEntries, queueEntries) {
    var head = comm ? [comm.id, comm.members_count, comm.is_closed ? 1 : 0, comm.can_moderate ? 1 : 0, comm.notification_mode].join(':') : '';
    var ePart = (serverEntries || []).map(function(e) {
      return [e.id, e.deleted ? 1 : 0, e.blocked ? 1 : 0, e.blocked_hidden ? 1 : 0, e.media_url ? 1 : 0, (e.text || '').length, _roomState.activeEntryId === e.id ? 1 : 0].join(':');
    }).join('|');
    var qPart = (queueEntries || []).map(function(q) {
      return [q.localId, _roomState.activeEntryId === q.localId ? 1 : 0].join(':');
    }).join('|');
    return head + '||' + ePart + '||' + qPart;
  }

  function _setOfflineBannerVisible(visible) {
    var banner = document.getElementById('roomOfflineBanner');
    if (banner) banner.classList.toggle('visible', Boolean(visible));
  }

  function _syncOfflineState() {
    var isOffline = (typeof navigator !== 'undefined' && navigator.onLine === false) || (_roomState.pendingQueue && _roomState.pendingQueue.length > 0);
    _setOfflineBannerVisible(isOffline);
  }

  function _updateDoorwayFromCommunity(c) {
    var btn = document.getElementById('campusRoomDoorway');
    var memEl = document.getElementById('campusRoomDoorwayMembers');
    var snipEl = document.getElementById('campusRoomDoorwaySnippet');
    if (!btn) return;
    if (!c) {
      btn.style.display = 'none';
      return;
    }
    var summary = c.room_summary || null;
    var canEnter = summary ? Boolean(summary.can_enter) : Boolean(c.is_joined);
    var count = (summary && typeof summary.members_count === 'number') ? summary.members_count : (c.members_count || 0);
    var closed = Boolean((summary && summary.is_closed) || c.is_closed);

    if (memEl) {
      memEl.textContent = '· ' + count + (count === 1 ? ' member' : ' members') + (closed ? ' · CLOSED' : (!canEnter ? ' · MEMBERS ONLY' : ''));
    }
    if (snipEl) {
      if (!canEnter) {
        snipEl.textContent = 'Join ' + (c.name || 'this community') + ' to open the Community Room';
      } else if (summary && summary.last_entry) {
        var le = summary.last_entry;
        var aName = String(le.author_name || 'Member').trim();
        var sText = String(le.snippet || (le.has_photo ? 'Shared a 35mm plate.' : 'Shared a note')).trim();
        snipEl.textContent = aName + ': ' + sText;
      } else if (closed) {
        snipEl.textContent = 'Read-only field-journal archive';
      } else {
        snipEl.textContent = 'Quiet space — open to leave the first note';
      }
    }
    btn.dataset.canEnter = canEnter ? '1' : '0';
    btn.onclick = function() {
      if (!canEnter) {
        var joinBtn = document.getElementById('campusPageJoinBtn');
        if (joinBtn && typeof joinBtn.scrollIntoView === 'function') {
          joinBtn.scrollIntoView({ behavior: 'smooth', block: 'center' });
        }
        _showRoomToast('JOIN ' + String(c.name || 'COMMUNITY').toUpperCase() + ' TO ENTER ROOM');
        return;
      }
      if (typeof window.openCommunityRoom === 'function') {
        window.openCommunityRoom();
      }
    };
    btn.style.display = 'flex';
  }
  window.updateCampusRoomDoorway = _updateDoorwayFromCommunity;

  function _updateRoomHeaderAndColophon() {
    var c = _roomState.community;
    if (!c) return;
    var hTitle = document.getElementById('roomHeaderTitle');
    var hMeta = document.getElementById('roomHeaderMeta');
    if (hTitle) hTitle.textContent = c.name || 'Community Room';
    if (hMeta) {
      var mCount = typeof c.members_count === 'number' ? c.members_count : (_roomState.members ? _roomState.members.length : 0);
      hMeta.textContent = (c.is_closed ? 'ROOM · CLOSED · ' : 'ROOM · ') + mCount + (mCount === 1 ? ' MEMBER' : ' MEMBERS');
    }

    var composerEl = document.getElementById('communityRoomComposer');
    if (composerEl) {
      composerEl.classList.toggle('is-closed', Boolean(c.is_closed));
    }
    var emptyDesc = document.getElementById('roomEmptyDesc');
    var emptyCta = document.getElementById('roomEmptyCtaBtn');
    if (emptyDesc) {
      emptyDesc.textContent = c.is_closed
        ? 'This room is archived and read-only.'
        : 'This room is quiet. Leave the first real note for ' + (c.name || 'your community') + '.';
    }
    if (emptyCta) emptyCta.style.display = c.is_closed ? 'none' : '';

    var compInput = document.getElementById('roomComposerInput');
    if (compInput) {
      compInput.placeholder = 'Add a note...';
    }

    // Colophon Info Panel
    var mono = document.getElementById('roomInfoMonogram');
    var infoName = document.getElementById('roomInfoName');
    var infoSub = document.getElementById('roomInfoSub');
    var infoDesc = document.getElementById('roomInfoDesc');
    var memLabel = document.getElementById('roomMembersLabel');
    if (mono) mono.textContent = c.initials || 'KD';
    if (infoName) infoName.textContent = c.name || 'Local Community';
    if (infoSub) {
      var locStr = (c.location || '').trim();
      var creatorStr = c.creator_handle ? 'Created by @' + String(c.creator_handle).replace(/^@/, '') : '';
      infoSub.textContent = [locStr, creatorStr].filter(Boolean).join(' · ') || 'Shared community space';
    }
    if (infoDesc) infoDesc.textContent = c.description || 'A calm room for genuine conversation without engagement pressure.';
    if (memLabel) {
      var totalM = typeof c.members_count === 'number' ? c.members_count : (_roomState.members ? _roomState.members.length : 0);
      memLabel.textContent = 'Members · ' + totalM;
    }

    var mode = c.notification_mode || 'quiet';
    document.querySelectorAll('#roomNotifOptions .notif-opt').forEach(function(btn) {
      btn.classList.toggle('active', btn.dataset.roomMode === mode);
    });

    var rulesList = document.getElementById('roomRulesList');
    if (rulesList && Array.isArray(c.guidelines)) {
      rulesList.innerHTML = c.guidelines.map(function(rule, idx) {
        var num = String(idx + 1).padStart(2, '0');
        return '<li><span class="idx">' + escapeHtml(num) + '</span><span>' + escapeHtml(rule) + '</span></li>';
      }).join('');
    }
  }

  function _setStageMode(mode) {
    // mode: 'loading' | 'empty' | 'timeline' | 'error'
    var scrollEl = document.getElementById('roomJournalScroll');
    var emptyEl = document.getElementById('roomEmptyPanel');
    var loadEl = document.getElementById('roomLoadingPanel');
    var errEl = document.getElementById('roomErrorPanel');
    if (scrollEl) scrollEl.style.display = mode === 'timeline' ? 'block' : 'none';
    if (emptyEl) emptyEl.classList.toggle('visible', mode === 'empty');
    if (loadEl) loadEl.classList.toggle('visible', mode === 'loading');
    if (errEl) errEl.classList.toggle('visible', mode === 'error');
  }

  function _syncJumpLatestBtn() {
    var scrollEl = document.getElementById('roomJournalScroll');
    var jumpBtn = document.getElementById('roomJumpLatestBtn');
    if (!scrollEl || !jumpBtn) return;
    var dist = scrollEl.scrollHeight - scrollEl.scrollTop - scrollEl.clientHeight;
    jumpBtn.classList.toggle('visible', dist > 120);
  }

  function _roomHydratePhotos() {
    if (typeof ChatPhotoCache === 'undefined') return;
    var container = document.getElementById('roomJournalColumn');
    if (!container) return;
    var imgs = container.querySelectorAll('img[data-room-media-url]');
    imgs.forEach(function(img) {
      var url = img.dataset.roomMediaUrl;
      if (!url || !isPrivateRoomAttachmentUrl(url)) return;
      var cached = ChatPhotoCache.get(url);
      var frame = img.parentElement;
      var loadingEl = frame ? frame.querySelector('.contact-plate-loading') : null;
      var errEl = frame ? frame.querySelector('.contact-plate-error') : null;
      if (cached) {
        if (img.src !== cached) img.src = cached;
        img.dataset.blobUrl = cached;
        img.style.display = 'block';
        if (loadingEl) loadingEl.style.display = 'none';
        if (errEl) errEl.style.display = 'none';
        return;
      }
      if (img.dataset.fetching === url) return;
      img.dataset.fetching = url;
      ChatPhotoCache.loadAttachment(url).then(function(blobUrl) {
        if (!img.isConnected || img.dataset.roomMediaUrl !== url) return;
        img.src = blobUrl;
        img.dataset.blobUrl = blobUrl;
        img.style.display = 'block';
        if (loadingEl) loadingEl.style.display = 'none';
        if (errEl) errEl.style.display = 'none';
      }).catch(function() {
        if (!img.isConnected) return;
        img.style.display = 'none';
        if (loadingEl) loadingEl.style.display = 'none';
        if (errEl) errEl.style.display = 'block';
      }).finally(function() {
        if (img.dataset.fetching === url) delete img.dataset.fetching;
      });
    });
  }
  window._roomHydratePhotos = _roomHydratePhotos;

  function _renderRoomTimeline(forceRender) {
    var col = document.getElementById('roomJournalColumn');
    if (!col) return;

    var combined = (_roomState.entries || []).slice();
    var seenRandoms = {};
    combined.forEach(function(e) { if (e && e.random_id) seenRandoms[e.random_id] = true; });
    (_roomState.pendingQueue || []).forEach(function(q) {
      if (q && q.communityId === _roomState.communityId && !seenRandoms[q.randomId]) {
        combined.push({
          id: q.localId,
          localId: q.localId,
          random_id: q.randomId,
          author_id: _roomState.ownerUserId || 'self',
          author_name: 'YOU',
          author_handle: (_roomState.currentHandle || '@you'),
          author_initials: (_roomState.currentInitials || 'YO'),
          text: q.text || '',
          media_url: '',
          pendingDataUrl: q.pendingDataUrl || '',
          media_caption: q.caption || '',
          reply_to: q.replyTo || null,
          created_at: q.createdAt,
          is_self: true,
          deleted: false,
          blocked: false,
          can_delete: false,
          pending: true
        });
      }
    });

    if (!combined.length) {
      col.innerHTML = '';
      _roomState.lastRenderSignature = '';
      _setStageMode('empty');
      return;
    }

    var sig = _computeRenderSignature(_roomState.community, _roomState.entries, _roomState.pendingQueue);
    if (!forceRender && sig === _roomState.lastRenderSignature && col.children.length > 0) {
      _setStageMode('timeline');
      return;
    }
    _roomState.lastRenderSignature = sig;
    _setStageMode('timeline');

    var scrollEl = document.getElementById('roomJournalScroll');
    var wasNearBottom = scrollEl ? ((scrollEl.scrollHeight - scrollEl.scrollTop - scrollEl.clientHeight) < 80) : true;
    var prevScrollTop = scrollEl ? scrollEl.scrollTop : 0;

    col.innerHTML = '';
    var lastChapter = null;
    var lastAuthorId = null;
    var lastTimestampMs = 0;
    var plateCounter = 0;
    var isClosed = Boolean(_roomState.community && _roomState.community.is_closed);

    combined.forEach(function(entry) {
      var dt = _parseUtcDate(entry.created_at);
      var chapter = _formatChapterLabel(dt);
      var timeLabel = _format24h(dt);
      var tsMs = dt ? dt.getTime() : 0;

      if (chapter !== lastChapter) {
        var divider = document.createElement('div');
        divider.className = 'chapter-rule';
        divider.innerHTML = '<span>' + escapeHtml(chapter) + '</span>';
        col.appendChild(divider);
        lastChapter = chapter;
        lastAuthorId = null;
        lastTimestampMs = 0;
      }

      var isBlocked = !entry.is_self && Boolean(entry.blocked || entry.blocked_hidden);
      var canGroupTime = (tsMs && lastTimestampMs) ? ((tsMs - lastTimestampMs) <= 15 * 60 * 1000) : true;
      var isGrouped = !isBlocked && !entry.deleted && !entry.reply_to && lastAuthorId === entry.author_id && canGroupTime;

      var el = document.createElement('article');
      el.className = 'entry'
        + (entry.is_self ? ' is-self' : '')
        + (isGrouped ? ' is-grouped' : '')
        + (_roomState.activeEntryId === entry.id ? ' actions-open' : '');
      el.dataset.entryId = entry.id;

      if (isBlocked) {
        if (entry.blocked_hidden) {
          el.innerHTML = '<div class="entry-muted-line"><span>HIDDEN ENTRY</span></div>';
        } else {
          el.innerHTML =
            '<div class="entry-muted-line">' +
              '<span>BLOCKED MEMBER (' + escapeHtml(String(entry.author_name || 'MEMBER').toUpperCase()) + ')</span>' +
              '<button type="button" class="cr-unblock-inline">UNBLOCK</button>' +
            '</div>';
          var unbBtn = el.querySelector('.cr-unblock-inline');
          if (unbBtn) {
            unbBtn.addEventListener('click', function(e) {
              e.stopPropagation();
              _setMemberBlocked(entry.author_id, entry.author_name, false);
            });
          }
        }
        col.appendChild(el);
        lastAuthorId = null;
        lastTimestampMs = 0;
        return;
      }

      if (entry.deleted) {
        el.innerHTML = '<div class="entry-muted-line"><span>ENTRY REMOVED · ' + escapeHtml(timeLabel) + '</span></div>';
        col.appendChild(el);
        lastAuthorId = null;
        lastTimestampMs = 0;
        return;
      }

      var headHtml = isGrouped
        ? ''
        : '<div class="entry-head">' +
            '<span class="monogram" aria-hidden="true">' + escapeHtml(entry.author_initials || 'KD') + '</span>' +
            '<span class="entry-author">' + escapeHtml(entry.is_self ? 'YOU' : (entry.author_name || 'Member')) + '</span>' +
            '<span class="entry-handle">' + escapeHtml(entry.author_handle || '@member') + '</span>' +
            '<span class="entry-time">' + escapeHtml(timeLabel) + '</span>' +
          '</div>';

      var quoteHtml = entry.reply_to
        ? '<button class="entry-quote" type="button" data-jump-id="' + escapeHtml(entry.reply_to.id) + '">' +
            '<span class="entry-quote-meta">RE: ' + escapeHtml(entry.reply_to.author_name || 'Member') + '</span>' +
            '<span class="entry-quote-text">' + escapeHtml(entry.reply_to.snippet || '') + '</span>' +
          '</button>'
        : '';

      var proseHtml = entry.text
        ? '<div class="entry-prose-row">' +
            '<p class="entry-prose">' + escapeHtml(entry.text) + '</p>' +
            (isGrouped ? '<span class="entry-grouped-time">' + escapeHtml(timeLabel) + '</span>' : '') +
          '</div>'
        : '';

      var hasSafeRemotePhoto = isSafeCommunityRoomPhotoUrl(entry.media_url);
      var isValidPendingDataPhoto = Boolean(entry.pending && entry.pendingDataUrl && /^data:image\/(?:jpeg|png|gif|webp);base64,/i.test(entry.pendingDataUrl));
      var plateHtml = '';
      var frameCode = '';
      if (hasSafeRemotePhoto || isValidPendingDataPhoto) {
        plateCounter += 1;
        frameCode = '35MM · ' + String(plateCounter).padStart(2, '0') + 'A';
        var imgTag = hasSafeRemotePhoto
          ? '<img data-room-media-url="' + escapeHtml(entry.media_url) + '" alt="' + escapeHtml(entry.media_caption || 'Shared photo') + '" style="display:none;" />'
            + '<span class="contact-plate-loading">DEVELOPING PLATE...</span>'
            + '<span class="contact-plate-error" style="display:none;">PLATE UNAVAILABLE</span>'
          : '<img src="' + escapeHtml(entry.pendingDataUrl) + '" alt="Queued photo" />';
        plateHtml =
          '<figure class="contact-plate">' +
            '<div class="contact-plate-frame">' + imgTag + '</div>' +
            '<div class="contact-plate-strip">' +
              '<span>' + escapeHtml(frameCode) + '</span>' +
              '<span>TAP TO INSPECT</span>' +
            '</div>' +
            (entry.media_caption ? '<figcaption class="contact-plate-cap">' + escapeHtml(entry.media_caption) + '</figcaption>' : '') +
          '</figure>';
      }

      var pendingHtml = entry.pending
        ? '<div class="entry-pending">' +
            '<span>PENDING · OFFLINE QUEUE</span>' +
            '<button type="button" class="cr-retry-entry-btn">RETRY</button>' +
          '</div>'
        : '';

      var actionsList = [];
      if (!entry.pending) {
        if (!isClosed) actionsList.push({ act: 'reply', label: 'REPLY', danger: false });
        if (entry.text || entry.media_caption) actionsList.push({ act: 'copy', label: 'COPY', danger: false });
        if (!entry.is_self) {
          actionsList.push({ act: 'report', label: 'REPORT', danger: false });
          actionsList.push({ act: 'block', label: 'BLOCK', danger: true });
        }
        if (entry.can_delete && !isClosed) {
          actionsList.push({ act: 'delete', label: 'DELETE', danger: true });
        }
      }
      var instHtml = actionsList.length
        ? '<div class="instrument-bar" role="toolbar">' +
            actionsList.map(function(item) {
              return '<button class="inst-btn' + (item.danger ? ' danger' : '') + '" data-act="' + item.act + '" type="button">' + item.label + '</button>';
            }).join('') +
          '</div>'
        : '';

      el.innerHTML = headHtml + '<div class="entry-body">' + quoteHtml + proseHtml + plateHtml + pendingHtml + instHtml + '</div>';

      el.addEventListener('click', function(e) {
        if (e.target.closest('.contact-plate') || e.target.closest('.instrument-bar') || e.target.closest('.entry-quote') || e.target.closest('.cr-retry-entry-btn')) return;
        if (!actionsList.length) return;
        _roomState.activeEntryId = (_roomState.activeEntryId === entry.id) ? null : entry.id;
        _renderRoomTimeline(true);
      });

      var quoteBtn = el.querySelector('.entry-quote');
      if (quoteBtn) {
        quoteBtn.addEventListener('click', function(e) {
          e.stopPropagation();
          var targetId = quoteBtn.dataset.jumpId;
          var targetEl = null;
          col.querySelectorAll('[data-entry-id]').forEach(function(node) {
            if (node.dataset.entryId === targetId) targetEl = node;
          });
          if (targetEl) {
            if (typeof targetEl.scrollIntoView === 'function') {
              targetEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
            }
            targetEl.classList.remove('flash-highlight');
            void targetEl.offsetWidth;
            targetEl.classList.add('flash-highlight');
          }
        });
      }

      var plateEl = el.querySelector('.contact-plate');
      if (plateEl) {
        plateEl.addEventListener('click', function(e) {
          e.stopPropagation();
          _openRoomLightbox(entry, frameCode || '35MM', timeLabel);
        });
      }

      var retryEntryBtn = el.querySelector('.cr-retry-entry-btn');
      if (retryEntryBtn) {
        retryEntryBtn.addEventListener('click', function(e) {
          e.stopPropagation();
          _flushPendingRoomQueue(entry.localId);
        });
      }

      el.querySelectorAll('.inst-btn').forEach(function(btn) {
        btn.addEventListener('click', function(e) {
          e.stopPropagation();
          _handleEntryAction(entry, btn.dataset.act);
        });
      });

      col.appendChild(el);
      lastAuthorId = entry.author_id;
      lastTimestampMs = tsMs;
    });

    if (scrollEl) {
      if (wasNearBottom) {
        scrollEl.scrollTop = scrollEl.scrollHeight;
      } else {
        scrollEl.scrollTop = prevScrollTop;
      }
      _syncJumpLatestBtn();
    }

    _roomHydratePhotos();
  }

  function _renderRoomMembers() {
    var listEl = document.getElementById('roomMemberList');
    if (!listEl) return;
    listEl.innerHTML = '';
    (_roomState.members || []).forEach(function(m) {
      var row = document.createElement('div');
      row.className = 'member-row';
      var roleBadge = '';
      if (m.role === 'owner' || m.role === 'creator') {
        roleBadge = '<span class="member-role-badge">OWNER</span>';
      } else if (m.role === 'moderator' || m.role === 'admin') {
        roleBadge = '<span class="member-role-badge">MOD</span>';
      }
      row.innerHTML =
        '<div class="member-left">' +
          '<span class="monogram">' + escapeHtml(m.initials || 'KD') + '</span>' +
          '<div>' +
            '<div class="member-name">' + escapeHtml(m.is_self ? (m.name + ' (You)') : m.name) + roleBadge + '</div>' +
            '<div class="member-handle">' + escapeHtml(m.handle || '@member') + '</div>' +
          '</div>' +
        '</div>' +
        (m.is_self
          ? ''
          : '<button class="member-btn' + (m.is_blocked ? ' is-blocked' : '') + '" type="button">' + (m.is_blocked ? 'UNBLOCK' : 'BLOCK') + '</button>');
      var actionBtn = row.querySelector('button');
      if (actionBtn) {
        actionBtn.addEventListener('click', function() {
          if (m.is_blocked) {
            _setMemberBlocked(m.id, m.name, false);
          } else {
            _openRoomBlockModal(m.id, m.name);
          }
        });
      }
      listEl.appendChild(row);
    });
  }

  function _openRoomLightbox(entry, frameCode, timeLabel) {
    var lb = document.getElementById('communityRoomLightbox');
    var img = document.getElementById('roomLightboxImg');
    var meta = document.getElementById('roomLightboxMeta');
    if (!lb || !img || !meta) return;

    var authorLabel = entry.is_self ? 'YOU' : (entry.author_name || 'Member');
    meta.textContent = frameCode + ' · ' + authorLabel + ' · ' + timeLabel + (entry.media_caption ? ' — ' + entry.media_caption : '');
    img.src = '';

    if (entry.pending && entry.pendingDataUrl) {
      img.src = entry.pendingDataUrl;
    } else if (isPrivateRoomAttachmentUrl(entry.media_url) && typeof ChatPhotoCache !== 'undefined') {
      _roomState.pinnedLightboxUrl = entry.media_url;
      ChatPhotoCache.pin(entry.media_url);
      ChatPhotoCache.loadAttachment(entry.media_url).then(function(blobUrl) {
        if (lb.classList.contains('open') && _roomState.pinnedLightboxUrl === entry.media_url) {
          img.src = blobUrl;
        }
      }).catch(function() {
        _showRoomToast('PHOTO UNAVAILABLE');
      });
    }
    lb.classList.add('open');
    lb.style.display = 'flex';
  }

  window.closeCommunityRoomLightbox = function() {
    var lb = document.getElementById('communityRoomLightbox');
    var img = document.getElementById('roomLightboxImg');
    if (lb) {
      lb.classList.remove('open');
      lb.style.display = 'none';
    }
    if (img) img.removeAttribute('src');
    if (_roomState.pinnedLightboxUrl && typeof ChatPhotoCache !== 'undefined') {
      ChatPhotoCache.unpin(_roomState.pinnedLightboxUrl);
      _roomState.pinnedLightboxUrl = '';
    }
  };

  window.closeCommunityRoomModal = function() {
    var backdrop = document.getElementById('communityRoomModal');
    if (backdrop) {
      backdrop.classList.remove('open');
      backdrop.style.display = 'none';
    }
  };

  function _showRoomModalHtml(innerHtml, bindFn) {
    var backdrop = document.getElementById('communityRoomModal');
    var card = document.getElementById('roomModalCard');
    if (!backdrop || !card) return;
    card.innerHTML = innerHtml;
    if (typeof bindFn === 'function') bindFn(card);
    backdrop.classList.add('open');
    backdrop.style.display = 'flex';
  }

  function _openRoomDeleteModal(entry) {
    var commName = (_roomState.community && _roomState.community.name) || 'this community';
    _showRoomModalHtml(
      '<div class="modal-title">Delete this note?</div>' +
      '<p class="modal-desc">This removes this note from ' + escapeHtml(commName) + ' for everyone.</p>' +
      '<div class="modal-actions">' +
        '<button class="modal-btn cancel" type="button" id="crModalCancel">Cancel</button>' +
        '<button class="modal-btn confirm-danger" type="button" id="crModalConfirm">Delete</button>' +
      '</div>',
      function(card) {
        card.querySelector('#crModalCancel').onclick = closeCommunityRoomModal;
        card.querySelector('#crModalConfirm').onclick = async function() {
          var btn = card.querySelector('#crModalConfirm');
          if (btn) btn.disabled = true;
          var res = await apiRequest('/api/community/room/messages/delete', {
            method: 'POST',
            body: JSON.stringify({
              community_id: _roomState.communityId,
              message_id: entry.id
            })
          });
          if (res && res.success) {
            closeCommunityRoomModal();
            await _loadCommunityRoomMessages(true);
            _showRoomToast('NOTE DELETED');
          } else {
            if (btn) btn.disabled = false;
            _showRoomToast((res && res.error) ? res.error.toUpperCase() : 'FAILED TO DELETE');
          }
        };
      }
    );
  }

  function _openRoomReportModal(entry) {
    var selectedReason = 'Spam';
    var reasons = ['Spam', 'Harassment', 'Off-topic', 'Unsafe content'];
    _showRoomModalHtml(
      '<div class="modal-title">Report note</div>' +
      '<p class="modal-desc">Select a reason. Moderators will review quietly.</p>' +
      '<div class="report-reasons">' +
        reasons.map(function(r, i) {
          return '<button class="reason-btn' + (i === 0 ? ' selected' : '') + '" data-reason="' + escapeHtml(r) + '" type="button">' + escapeHtml(r) + '</button>';
        }).join('') +
      '</div>' +
      '<div class="modal-actions">' +
        '<button class="modal-btn cancel" type="button" id="crModalCancel">Cancel</button>' +
        '<button class="modal-btn confirm-amber" type="button" id="crModalConfirm">Submit</button>' +
      '</div>',
      function(card) {
        card.querySelectorAll('.reason-btn').forEach(function(b) {
          b.onclick = function() {
            selectedReason = b.dataset.reason;
            card.querySelectorAll('.reason-btn').forEach(function(x) {
              x.classList.toggle('selected', x === b);
            });
          };
        });
        card.querySelector('#crModalCancel').onclick = closeCommunityRoomModal;
        card.querySelector('#crModalConfirm').onclick = async function() {
          var btn = card.querySelector('#crModalConfirm');
          if (btn) btn.disabled = true;
          var res = await apiRequest('/api/community/report', {
            method: 'POST',
            body: JSON.stringify({
              community_id: _roomState.communityId,
              target_type: 'room_message',
              target_id: entry.id,
              reason: selectedReason
            })
          });
          if (res && res.success) {
            closeCommunityRoomModal();
            _showRoomToast(res.duplicate ? 'ALREADY REPORTED' : 'REPORT SUBMITTED');
          } else {
            if (btn) btn.disabled = false;
            _showRoomToast((res && res.error) ? res.error.toUpperCase() : 'REPORT FAILED');
          }
        };
      }
    );
  }

  function _openRoomBlockModal(userId, name) {
    _showRoomModalHtml(
      '<div class="modal-title">Block ' + escapeHtml(name || 'Member') + '?</div>' +
      '<p class="modal-desc">Their notes will be hidden in this room. You can unblock them anytime in Room Info.</p>' +
      '<div class="modal-actions">' +
        '<button class="modal-btn cancel" type="button" id="crModalCancel">Cancel</button>' +
        '<button class="modal-btn confirm-danger" type="button" id="crModalConfirm">Block</button>' +
      '</div>',
      function(card) {
        card.querySelector('#crModalCancel').onclick = closeCommunityRoomModal;
        card.querySelector('#crModalConfirm').onclick = async function() {
          var btn = card.querySelector('#crModalConfirm');
          if (btn) btn.disabled = true;
          await _setMemberBlocked(userId, name, true);
          closeCommunityRoomModal();
        };
      }
    );
  }

  async function _setMemberBlocked(targetId, targetName, shouldBlock) {
    if (!targetId) return;
    var endpoint = shouldBlock ? '/api/community/block' : '/api/community/unblock';
    var res = await apiRequest(endpoint, {
      method: 'POST',
      body: JSON.stringify({ target_id: targetId })
    });
    if (res && res.success) {
      (_roomState.members || []).forEach(function(m) {
        if (m.id === targetId) m.is_blocked = shouldBlock;
      });
      (_roomState.entries || []).forEach(function(e) {
        if (e.author_id === targetId && !e.is_self) e.blocked = shouldBlock;
      });
      _renderRoomMembers();
      _renderRoomTimeline(true);
      await _loadCommunityRoomMessages(true);
      _showRoomToast((shouldBlock ? 'BLOCKED ' : 'UNBLOCKED ') + String(targetName || 'MEMBER').toUpperCase());
    } else {
      _showRoomToast((res && res.error) ? res.error.toUpperCase() : 'ACTION FAILED');
    }
  }

  function _handleEntryAction(entry, action) {
    _roomState.activeEntryId = null;
    _renderRoomTimeline(true);
    if (action === 'reply') {
      if (_roomState.community && _roomState.community.is_closed) return;
      _roomState.replyingTo = {
        id: entry.id,
        author_name: entry.is_self ? 'YOU' : (entry.author_name || 'Member'),
        snippet: entry.text || entry.media_caption || (entry.media_url ? 'Photo plate' : 'Note')
      };
      var nameEl = document.getElementById('roomReplyPreviewName');
      var textEl = document.getElementById('roomReplyPreviewText');
      var strip = document.getElementById('roomReplyStrip');
      var input = document.getElementById('roomComposerInput');
      if (nameEl) nameEl.textContent = 'REPLYING TO ' + String(_roomState.replyingTo.author_name).toUpperCase();
      if (textEl) textEl.textContent = _roomState.replyingTo.snippet;
      if (strip) strip.classList.add('visible');
      if (input) input.focus();
    } else if (action === 'copy') {
      _copyTextToClipboard(entry.text || entry.media_caption || '');
    } else if (action === 'delete') {
      _openRoomDeleteModal(entry);
    } else if (action === 'report') {
      _openRoomReportModal(entry);
    } else if (action === 'block') {
      _openRoomBlockModal(entry.author_id, entry.author_name);
    }
  }

  window.clearCommunityRoomReply = function() {
    _roomState.replyingTo = null;
    var strip = document.getElementById('roomReplyStrip');
    if (strip) strip.classList.remove('visible');
  };

  window.clearCommunityRoomAttachedImg = function() {
    _roomState.attachedPhoto = null;
    var strip = document.getElementById('roomImgStrip');
    var thumb = document.getElementById('roomImgPreviewThumb');
    if (strip) strip.classList.remove('visible');
    if (thumb) thumb.removeAttribute('src');
    _syncPostBtn();
  };

  window.toggleCommunityRoomAttachTray = function() {
    if (_roomState.community && _roomState.community.is_closed) return;
    var tray = document.getElementById('roomAttachTray');
    var btn = document.getElementById('roomAttachBtn');
    if (!tray || !btn) return;
    var open = tray.classList.toggle('visible');
    btn.classList.toggle('active', open);
  };

  window.triggerCommunityRoomPhotoPicker = function(useCamera) {
    if (_roomState.community && _roomState.community.is_closed) return;
    var inputEl = document.getElementById(useCamera ? 'roomCameraFileInput' : 'roomFileInput');
    if (inputEl) inputEl.click();
  };

  function _handleRoomFilePicked(e) {
    var input = e.target;
    var file = input && input.files && input.files[0];
    if (input) input.value = '';
    if (!file) return;
    if (file.size > ROOM_MAX_IMAGE_BYTES) {
      _showRoomToast('PHOTO MUST BE UNDER 10MB');
      return;
    }
    var reader = new FileReader();
    reader.onload = function(ev) {
      var dataUrl = ev && ev.target ? ev.target.result : '';
      if (!dataUrl || typeof dataUrl !== 'string') {
        _showRoomToast('FAILED TO READ PHOTO');
        return;
      }
      _roomState.attachedPhoto = {
        dataUrl: dataUrl,
        fileName: file.name || 'plate.jpg',
        mimeType: file.type || 'image/jpeg'
      };
      var thumb = document.getElementById('roomImgPreviewThumb');
      var label = document.getElementById('roomImgPreviewLabel');
      var strip = document.getElementById('roomImgStrip');
      var tray = document.getElementById('roomAttachTray');
      var btn = document.getElementById('roomAttachBtn');
      if (thumb) thumb.src = dataUrl;
      if (label) label.textContent = String(file.name || '35MM FRAME READY').toUpperCase();
      if (strip) strip.classList.add('visible');
      if (tray) tray.classList.remove('visible');
      if (btn) btn.classList.remove('active');
      _syncPostBtn();
    };
    reader.readAsDataURL(file);
  }

  function _syncPostBtn() {
    var input = document.getElementById('roomComposerInput');
    var btn = document.getElementById('roomPostBtn');
    if (!btn) return;
    var hasText = input ? input.value.trim().length > 0 : false;
    var ready = Boolean(hasText || _roomState.attachedPhoto);
    btn.classList.toggle('ready', ready);
  }

  async function _sendPayloadToServer(qItem) {
    var commId = qItem.communityId || _roomState.communityId;
    var mediaUrl = qItem.uploadedMediaUrl || '';
    if (qItem.pendingDataUrl && !mediaUrl) {
      var upRes = await apiRequest('/api/community/room/attachments', {
        method: 'POST',
        _timeout: 25000,
        body: JSON.stringify({
          community_id: commId,
          data: qItem.pendingDataUrl,
          mime_type: qItem.mimeType || 'image/jpeg'
        })
      });
      if (!upRes || !upRes.success || !upRes.attachment || !upRes.attachment.url) {
        return { ok: false, network: Boolean(upRes && (upRes._network || upRes._timeout)), error: (upRes && upRes.error) || 'Upload failed' };
      }
      mediaUrl = upRes.attachment.url;
      qItem.uploadedMediaUrl = mediaUrl;
    }

    var sendRes = await apiRequest('/api/community/room/messages', {
      method: 'POST',
      _timeout: 15000,
      body: JSON.stringify({
        community_id: commId,
        content: qItem.text || '',
        media_url: mediaUrl,
        reply_to_id: qItem.replyTo ? qItem.replyTo.id : '',
        random_id: qItem.randomId
      })
    });
    if (sendRes && sendRes.success && sendRes.entry) {
      return { ok: true, entry: sendRes.entry };
    }
    return {
      ok: false,
      network: Boolean(sendRes && (sendRes._network || sendRes._timeout)),
      error: (sendRes && sendRes.error) || 'Failed to post note'
    };
  }

  async function _postEntry() {
    if (_roomState.community && _roomState.community.is_closed) {
      _showRoomToast('ROOM IS CLOSED (READ-ONLY)');
      return;
    }
    var input = document.getElementById('roomComposerInput');
    var text = input ? input.value.trim() : '';
    var photo = _roomState.attachedPhoto;
    if (!text && !photo) return;
    if (!_roomState.communityId) {
      _showRoomToast('OPEN A COMMUNITY ROOM FIRST');
      return;
    }

    var qItem = {
      localId: 'loc_' + Date.now() + '_' + Math.random().toString(16).slice(2, 8),
      randomId: _makeRandomId(),
      communityId: _roomState.communityId,
      text: text,
      replyTo: _roomState.replyingTo ? Object.assign({}, _roomState.replyingTo) : null,
      pendingDataUrl: photo ? photo.dataUrl : '',
      mimeType: photo ? photo.mimeType : '',
      caption: '',
      createdAt: new Date().toISOString()
    };

    if (input) {
      input.value = '';
      input.style.height = 'auto';
    }
    clearCommunityRoomReply();
    clearCommunityRoomAttachedImg();
    _syncPostBtn();

    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
      _roomState.pendingQueue.push(qItem);
      _saveQueueToStorage();
      _syncOfflineState();
      _renderRoomTimeline(true);
      scrollCommunityRoomToLatest();
      _showRoomToast('QUEUED FOR RECONNECT');
      return;
    }

    _roomState.pendingQueue.push(qItem);
    _renderRoomTimeline(true);
    scrollCommunityRoomToLatest();

    var outcome = await _sendPayloadToServer(qItem);
    if (outcome.ok) {
      _roomState.pendingQueue = _roomState.pendingQueue.filter(function(it) { return it.localId !== qItem.localId; });
      _saveQueueToStorage();
      _syncOfflineState();
      if (_roomState.entries && !_roomState.entries.some(function(e) { return e.id === outcome.entry.id; })) {
        _roomState.entries.push(outcome.entry);
      }
      _renderRoomTimeline(true);
      scrollCommunityRoomToLatest();
      _syncHubDoorwayLatest(outcome.entry);
    } else if (outcome.network) {
      _saveQueueToStorage();
      _syncOfflineState();
      _renderRoomTimeline(true);
      _showRoomToast('QUEUED FOR RECONNECT');
    } else {
      _roomState.pendingQueue = _roomState.pendingQueue.filter(function(it) { return it.localId !== qItem.localId; });
      _saveQueueToStorage();
      _syncOfflineState();
      _renderRoomTimeline(true);
      _showRoomToast(String(outcome.error || 'FAILED TO POST').toUpperCase());
    }
  }

  async function _flushPendingRoomQueue(onlyLocalId) {
    if (_roomState.flushInFlight || !_roomState.pendingQueue.length) return;
    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
      _showRoomToast('STILL OFFLINE');
      return;
    }
    _roomState.flushInFlight = true;
    var sentAny = false;
    try {
      var targets = onlyLocalId
        ? _roomState.pendingQueue.filter(function(q) { return q.localId === onlyLocalId; })
        : _roomState.pendingQueue.slice();

      for (var i = 0; i < targets.length; i++) {
        var q = targets[i];
        var res = await _sendPayloadToServer(q);
        if (res.ok) {
          sentAny = true;
          _roomState.pendingQueue = _roomState.pendingQueue.filter(function(it) { return it.localId !== q.localId; });
          if (_roomState.entries && !_roomState.entries.some(function(e) { return e.id === res.entry.id; })) {
            _roomState.entries.push(res.entry);
          }
        } else if (res.network) {
          _saveQueueToStorage();
          _syncOfflineState();
          _renderRoomTimeline(true);
          return;
        } else {
          // Permanent validation/auth rejection: drop invalid queued item
          _roomState.pendingQueue = _roomState.pendingQueue.filter(function(it) { return it.localId !== q.localId; });
          _showRoomToast(String(res.error || 'FAILED TO SEND').toUpperCase());
        }
      }
      _saveQueueToStorage();
      _syncOfflineState();
      _renderRoomTimeline(true);
      if (sentAny) {
        _showRoomToast(onlyLocalId ? 'ENTRY SENT' : 'RECONNECTED · QUEUE SENT');
        await _loadCommunityRoomMessages(true);
      }
    } finally {
      _roomState.flushInFlight = false;
    }
  }
  window.retryCommunityRoomQueue = function() { return _flushPendingRoomQueue(null); };

  function _syncHubDoorwayLatest(entry) {
    if (!entry || typeof state === 'undefined' || !state || !state.activeCommunityData) return;
    if (String(state.activeCommunityData.id || '') !== String(_roomState.communityId || '')) return;
    var rawSnip = String(entry.text || entry.media_caption || (entry.media_url ? 'Shared a 35mm plate.' : '')).trim();
    var aFirst = entry.is_self ? 'You' : String(entry.author_name || 'Member').split(/\s+/)[0];
    state.activeCommunityData.room_summary = {
      can_enter: true,
      is_closed: Boolean(_roomState.community && _roomState.community.is_closed),
      members_count: _roomState.community ? _roomState.community.members_count : state.activeCommunityData.members_count,
      last_entry: rawSnip ? {
        id: entry.id,
        author_name: aFirst,
        snippet: rawSnip,
        created_at: entry.created_at,
        has_photo: Boolean(entry.media_url)
      } : null
    };
    _updateDoorwayFromCommunity(state.activeCommunityData);
  }

  async function _loadCommunityRoomMessages(silent) {
    if (!_roomState.communityParam && !_roomState.communityId) return;
    if (silent && _roomState.pollInFlight) return;
    var target = _roomState.communityId || _roomState.communityParam;
    var reqGen = _roomState.requestGen;
    _roomState.pollInFlight = true;
    try {
      var res = await apiRequest('/api/community/room/messages?community_id=' + encodeURIComponent(target) + '&limit=80&include_meta=1');
      if (reqGen !== _roomState.requestGen) return;

      if (res && res.success) {
        _roomState.community = res.community || _roomState.community;
        if (_roomState.community && _roomState.community.id) {
          _roomState.communityId = _roomState.community.id;
        }
        _roomState.entries = Array.isArray(res.entries) ? res.entries : [];
        if (Array.isArray(res.members)) _roomState.members = res.members;
        if (typeof state !== 'undefined' && state && state.currentUser) {
          _roomState.currentHandle = state.currentUser.handle ? ('@' + String(state.currentUser.handle).replace(/^@/, '')) : '@you';
          var uName = String(state.currentUser.name || state.currentUser.handle || 'YO').trim();
          _roomState.currentInitials = (uName.split(/\s+/).length >= 2
            ? uName.split(/\s+/)[0][0] + uName.split(/\s+/)[1][0]
            : uName.slice(0, 2)).toUpperCase();
        }
        _updateRoomHeaderAndColophon();
        _renderRoomMembers();
        _syncOfflineState();
        _renderRoomTimeline(!silent);

        // Update Hub doorway summary from latest server entry
        if (typeof state !== 'undefined' && state && state.activeCommunityData && _roomState.community &&
            String(state.activeCommunityData.id || '') === String(_roomState.community.id || '')) {
          var latestNonDel = null;
          for (var i = _roomState.entries.length - 1; i >= 0; i--) {
            var eItem = _roomState.entries[i];
            if (!eItem.deleted && !eItem.blocked && !eItem.blocked_hidden) {
              latestNonDel = eItem;
              break;
            }
          }
          if (latestNonDel) {
            _syncHubDoorwayLatest(latestNonDel);
          } else {
            state.activeCommunityData.room_summary = {
              can_enter: true,
              is_closed: Boolean(_roomState.community.is_closed),
              members_count: _roomState.community.members_count,
              last_entry: null
            };
            _updateDoorwayFromCommunity(state.activeCommunityData);
          }
        }
        return;
      }

      if (res && (res._network || res._timeout)) {
        _setOfflineBannerVisible(true);
        if (!_roomState.entries.length && !silent) {
          var errTitle = document.getElementById('roomErrorTitle');
          var errDesc = document.getElementById('roomErrorDesc');
          if (errTitle) errTitle.textContent = 'Connection unavailable';
          if (errDesc) errDesc.textContent = 'Check your internet connection and tap Retry.';
          _setStageMode('error');
        }
      } else if (!silent) {
        var eTitle = document.getElementById('roomErrorTitle');
        var eDesc = document.getElementById('roomErrorDesc');
        if (eTitle) eTitle.textContent = (res && res._status === 403) ? 'Members only' : 'Room unavailable';
        if (eDesc) eDesc.textContent = (res && res.error) ? res.error : 'Unable to open this Community Room.';
        _setStageMode('error');
      }
    } finally {
      _roomState.pollInFlight = false;
    }
  }

  function _bindRoomDomHandlers() {
    if (_roomBindingsInitialized || typeof document === 'undefined') return;
    _roomBindingsInitialized = true;

    var scrollEl = document.getElementById('roomJournalScroll');
    if (scrollEl) {
      scrollEl.addEventListener('scroll', _syncJumpLatestBtn);
    }

    var inputEl = document.getElementById('roomComposerInput');
    if (inputEl) {
      inputEl.addEventListener('input', function() {
        inputEl.style.height = 'auto';
        inputEl.style.height = Math.min(inputEl.scrollHeight, 120) + 'px';
        _syncPostBtn();
      });
      inputEl.addEventListener('keydown', function(e) {
        if (e.key === 'Enter' && !e.shiftKey) {
          e.preventDefault();
          _postEntry();
        }
      });
    }

    var postBtn = document.getElementById('roomPostBtn');
    if (postBtn) postBtn.addEventListener('click', _postEntry);

    var f1 = document.getElementById('roomFileInput');
    var f2 = document.getElementById('roomCameraFileInput');
    if (f1) f1.addEventListener('change', _handleRoomFilePicked);
    if (f2) f2.addEventListener('change', _handleRoomFilePicked);

    document.querySelectorAll('#roomNotifOptions .notif-opt').forEach(function(btn) {
      btn.addEventListener('click', async function() {
        var mode = btn.dataset.roomMode;
        if (!mode || !_roomState.communityId) return;
        document.querySelectorAll('#roomNotifOptions .notif-opt').forEach(function(b) {
          b.classList.toggle('active', b === btn);
        });
        var res = await apiRequest('/api/community/room/preferences', {
          method: 'POST',
          body: JSON.stringify({
            community_id: _roomState.communityId,
            notification_mode: mode
          })
        });
        if (res && res.success) {
          if (_roomState.community) _roomState.community.notification_mode = res.notification_mode;
          _showRoomToast('NOTIFICATIONS: ' + String(btn.textContent || mode).toUpperCase());
        } else {
          _updateRoomHeaderAndColophon();
          _showRoomToast((res && res.error) ? res.error.toUpperCase() : 'PREFERENCE UPDATE FAILED');
        }
      });
    });

    if (typeof window !== 'undefined') {
      window.addEventListener('online', function() {
        if (_roomState.pendingQueue && _roomState.pendingQueue.length) {
          _flushPendingRoomQueue(null);
        } else {
          _syncOfflineState();
        }
      });
      window.addEventListener('offline', function() {
        _syncOfflineState();
      });
    }
  }

  window.openCommunityRoom = async function(commTarget) {
    _bindRoomDomHandlers();
    var uid = _getOwnerUid();
    var resolvedParam = String(
      commTarget
      || (typeof state !== 'undefined' && state && (state.activeCommunityId || state.activeCommunity))
      || _roomState.communityId
      || _roomState.communityParam
      || ''
    ).trim();

    if (!resolvedParam) {
      if (typeof showToast === 'function') showToast('Select a community first');
      return;
    }

    var isSameCommunity = Boolean(
      uid === _roomState.ownerUserId &&
      ((_roomState.communityId && resolvedParam === _roomState.communityId) ||
       (_roomState.communityParam && resolvedParam.toLowerCase() === _roomState.communityParam.toLowerCase())) &&
      _roomState.community
    );

    _roomState.requestGen += 1;
    _roomState.ownerUserId = uid;
    _roomState.communityParam = resolvedParam;
    if (!isSameCommunity) {
      _roomState.communityId = '';
      _roomState.community = null;
      _roomState.entries = [];
      _roomState.members = [];
      _roomState.activeEntryId = null;
      _roomState.lastRenderSignature = '';
      clearCommunityRoomReply();
      clearCommunityRoomAttachedImg();
      if (typeof state !== 'undefined' && state && state.activeCommunityData) {
        var acd = state.activeCommunityData;
        var hTitle = document.getElementById('roomHeaderTitle');
        var hMeta = document.getElementById('roomHeaderMeta');
        if (hTitle) hTitle.textContent = acd.name || resolvedParam;
        if (hMeta) {
          var cnt = acd.members_count || 0;
          hMeta.textContent = 'ROOM · ' + cnt + (cnt === 1 ? ' MEMBER' : ' MEMBERS');
        }
        _roomState.communityId = String(acd.id || '');
      }
      _roomState.pendingQueue = _loadQueueFromStorage(uid, _roomState.communityId);
      _setStageMode('loading');
    } else {
      _roomState.pendingQueue = _loadQueueFromStorage(uid, _roomState.communityId);
      _renderRoomTimeline(true);
    }

    if (typeof switchScreenView === 'function') {
      switchScreenView('community-room');
    }
    await _loadCommunityRoomMessages(false);
    if (_roomState.pendingQueue && _roomState.pendingQueue.length) {
      _flushPendingRoomQueue(null);
    }
  };

  window.reloadCommunityRoom = function() {
    _setStageMode('loading');
    _loadCommunityRoomMessages(false);
  };

  window.closeCommunityRoom = function() {
    closeCommunityRoomLightbox();
    closeCommunityRoomModal();
    _roomState.activeEntryId = null;
    if (typeof state !== 'undefined' && state && state.activeCommunityData) {
      _updateDoorwayFromCommunity(state.activeCommunityData);
    }
    if (typeof switchScreenView === 'function') {
      switchScreenView('campus-page');
    }
  };

  window.openCommunityRoomInfo = function() {
    _bindRoomDomHandlers();
    _updateRoomHeaderAndColophon();
    _renderRoomMembers();
    if (typeof switchScreenView === 'function') {
      switchScreenView('community-room-info');
    }
  };

  window.closeCommunityRoomInfo = function() {
    if (typeof switchScreenView === 'function') {
      switchScreenView('community-room');
    }
  };

  window.scrollCommunityRoomToLatest = function() {
    var scrollEl = document.getElementById('roomJournalScroll');
    if (scrollEl) scrollEl.scrollTop = scrollEl.scrollHeight;
  };

  window.focusCommunityRoomComposer = function() {
    var input = document.getElementById('roomComposerInput');
    if (input) input.focus();
  };

  window._pollCommunityRoomTick = function() {
    if (_roomState.communityId && !_roomState.isLoading) {
      _loadCommunityRoomMessages(true);
    }
  };

  window._resetCommunityRoomForLogout = function() {
    _roomState.requestGen += 1;
    _roomState.ownerUserId = '';
    _roomState.communityId = '';
    _roomState.communityParam = '';
    _roomState.community = null;
    _roomState.entries = [];
    _roomState.members = [];
    _roomState.pendingQueue = [];
    _roomState.activeEntryId = null;
    _roomState.lastRenderSignature = '';
    _clearAllRoomQueueStorage();
    clearCommunityRoomReply();
    clearCommunityRoomAttachedImg();
    closeCommunityRoomLightbox();
    closeCommunityRoomModal();
    var col = document.getElementById('roomJournalColumn');
    if (col) col.innerHTML = '';
    var mList = document.getElementById('roomMemberList');
    if (mList) mList.innerHTML = '';
    var doorway = document.getElementById('campusRoomDoorway');
    if (doorway) doorway.style.display = 'none';
  };

  if (typeof document !== 'undefined') {
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', _bindRoomDomHandlers);
    } else {
      _bindRoomDomHandlers();
    }
  }
})();

// =====================================================================
// IN-APP BROWSER BACK BUTTON & HISTORY COORDINATOR (FB/IG WEB STYLE)
// =====================================================================
(function initKandidBrowserHistoryNav() {
  if (typeof window === 'undefined' || typeof document === 'undefined' || !window.history || typeof window.history.pushState !== 'function') {
    return;
  }

  var SUB_SCREENS = {
    'notifications': true,
    'memories': true,
    'progress': true,
    'settings': true,
    'block-list': true,
    'recently-deleted': true,
    'peer-profile': true,
    'campus-page': true,
    'community-room': true,
    'community-room-info': true,
    'memories-directory': true,
    'collective-memory': true,
    'live-pulse': true,
    'chat-new': true,
    'chat-conversation': true,
    'chat-shared': true,
    'chat-request': true,
    'chat-settings': true,
    'chat-privacy': true,
    'report': true,
    'block': true,
    'report-confirm': true,
    'block-confirm': true
  };

  function safeCall(fnName, arg) {
    var fn = window[fnName];
    if (typeof fn === 'function') {
      fn(arg);
    }
  }

  // Ordered highest visual z-index / topmost layer first.
  var OVERLAY_REGISTRY = [
    { id: 'communityRoomModal', close: function() { safeCall('closeCommunityRoomModal'); } },
    { id: 'communityRoomLightbox', close: function() { safeCall('closeCommunityRoomLightbox'); } },
    { id: 'chatPhotoViewer', close: function() { safeCall('closeChatPhotoViewer'); } },
    { id: 'storyShareModal', close: function() { safeCall('closeStoryShareModal'); } },
    { id: 'resetPasswordModal', close: function() { safeCall('closeResetPasswordModal'); } },
    { id: 'googleAuthModal', close: function() { safeCall('closeGoogleAuthModal'); } },
    { id: 'publishCollectiveMemoryModal', close: function() { safeCall('closePublishCollectiveMemoryModal'); } },
    { id: 'campusRequestModal', close: function() { safeCall('closeCampusRequestModal'); } },
    { id: 'founderWelcomeModal', close: function() { safeCall('dismissFounderModal'); } },
    { id: 'communityReportModal', close: function() { safeCall('closeCommunityReportModal'); } },
    { id: 'communityModerationModal', close: function() { safeCall('closeCommunityModerationModal'); } },
    { id: 'creatorOnboardingModal', close: function() { safeCall('closeCreatorOnboardingModal'); } },
    { id: 'creatorDashboardModal', close: function() { safeCall('closeCreatorDashboardModal'); } },
    { id: 'reviewCommunityPickerModal', close: function() { safeCall('closeReviewCommunityPicker'); } },
    { id: 'createCommunityModal', close: function() { safeCall('closeCreateCommunityModal'); } },
    { id: 'creatorOperationsModal', close: function() { safeCall('closeCreatorOperationsModal'); } },
    { id: 'profileActionsOverlay', close: function() { safeCall('closeProfileActionsMenu'); } },
    { id: 'campusOptionsMenuModal', close: function() { safeCall('closeCampusOptions'); } },
    { id: 'livePulseModal', close: function() { safeCall('closeLivePulse'); } },
    { id: 'switcherModal', close: function() { safeCall('closeCommunitySwitcher'); } },
    { id: 'momentModal', close: function() { safeCall('closeMomentMenu'); } },
    { id: 'reactionModal', close: function() { safeCall('closeReactions'); } },
    { id: 'chatActionSheetModal', close: function() { safeCall('closeChatActionMenu'); } },
    { id: 'chatPrivacyModalContainer', close: function() { safeCall('closeChatPrivacyModal'); } },
    { id: 'legal-modal', close: function() { safeCall('closeLegalModal'); } },
    { id: 'place-modal', close: function() { safeCall('closePlaceModal'); } },
    { id: 'momentDetailModal', close: function() { safeCall('closeMomentDetail'); } },
    { id: 'momentClusterModal', close: function() { safeCall('closeMomentClusterModal'); } },
    { id: 'youSettingsModal', close: function() { safeCall('closeYouSettings'); } },
    { id: 'cameraStudioModal', close: function() { safeCall('closeCameraStudio'); } },
    { id: 'momentSuccessModal', close: function() { safeCall('closeMomentSuccess', false); } },
    { id: 'chatReactionSheetModal', close: function() { safeCall('closeChatReactionSheet'); } },
    { id: 'chatMessageActionSheetModal', close: function() { safeCall('closeChatMessageActionMenu'); } },
    { id: 'chatMomentPickerModal', close: function() { safeCall('closeChatMomentPicker'); } },
    { id: 'realmojiCaptureModal', close: function() { safeCall('closeRealmojiCapture'); } },
    { id: 'editProfileModal', close: function() { safeCall('closeEditProfileModal'); } },
    { id: 'privacyModal', close: function() { safeCall('closePrivacyModal'); } },
    { id: 'changePasswordModal', close: function() { safeCall('closeChangePasswordModal'); } },
    { id: 'search-activity-sheet', parentScreen: 'search', close: function() { safeCall('closeSearchActivitySheet'); } },
    { id: 'chatAttachmentMenu', parentScreen: 'chat-conversation', close: function() { safeCall('closeChatAttachmentMenu'); } },
    { id: 'reviewContentStream', parentScreen: 'feed', close: function() { safeCall('closeMomentReview'); } },
    { id: 'state-newmsg', parentScreen: 'chat-home', close: function() { safeCall('exitChatNewMsgState'); } }
  ];

  var _logicalStack = [];
  var _historyDepth = 0;
  var _programmaticPopPending = 0;
  var _isHandlingPopstate = false;
  var _hasUserNavigated = false;
  var _initialized = false;
  var _lastOverlayOpenMap = {};
  var _lastOnboardingVisible = false;
  var _syncDownScheduled = false;
  var _observer = null;

  function _normalizeCircle(c) {
    var val = String(c || 'foryou').trim().toLowerCase();
    if (val === 'community') return 'campus';
    return val || 'foryou';
  }

  function _getActiveScreen() {
    if (typeof state !== 'undefined' && state && state.activeScreen) {
      return state.activeScreen;
    }
    var activeEl = document.querySelector('.app-screen.active');
    if (activeEl && activeEl.id && activeEl.id.indexOf('screen-') === 0) {
      return activeEl.id.slice(7);
    }
    return 'feed';
  }

  function _getActiveCircle() {
    if (typeof state !== 'undefined' && state && state.activeCircle) {
      return _normalizeCircle(state.activeCircle);
    }
    return 'foryou';
  }

  function _isOnboardingVisible() {
    var ob = document.getElementById('onboardingFlow');
    if (!ob) return false;
    if (ob.classList && ob.classList.contains('hidden')) return false;
    if (ob.style && ob.style.display === 'none') return false;
    if (!ob.style || !ob.style.display) {
      if (typeof window.getComputedStyle === 'function') {
        return window.getComputedStyle(ob).display !== 'none';
      }
      return false;
    }
    return true;
  }

  function _getActiveOnboardingScreenId() {
    var active = document.querySelector('.kandid-screen.active');
    if (active && active.id && active.id.indexOf('screen-') === 0) {
      return active.id.slice(7);
    }
    return 'entry';
  }

  function _isOverlayVisible(entry) {
    if (entry.parentScreen && _getActiveScreen() !== entry.parentScreen) {
      return false;
    }
    var el = document.getElementById(entry.id);
    if (!el) return false;
    if (el.classList && el.classList.contains('hidden')) return false;
    if (entry.id === 'cameraStudioModal' && el.classList && el.classList.contains('translate-y-full')) {
      return false;
    }
    if (el.style && el.style.display === 'none') return false;
    if ((!el.style || !el.style.display) && typeof window.getComputedStyle === 'function') {
      return window.getComputedStyle(el).display !== 'none';
    }
    return true;
  }

  function _captureOverlayStates() {
    var map = {};
    for (var i = 0; i < OVERLAY_REGISTRY.length; i++) {
      var entry = OVERLAY_REGISTRY[i];
      map[entry.id] = _isOverlayVisible(entry);
    }
    _lastOverlayOpenMap = map;
    return map;
  }

  function _makeTabEntry(screenName, circleName) {
    var screen = String(screenName || _getActiveScreen() || 'feed');
    var circle = _normalizeCircle(circleName || _getActiveCircle());
    var entry = {
      kind: 'tab',
      screen: screen,
      circle: circle
    };
    if (typeof state !== 'undefined' && state) {
      if (screen === 'peer-profile' && state.activePeerUserId) {
        entry.peerUserId = String(state.activePeerUserId);
      } else if (screen === 'campus-page' || screen === 'community-room' || screen === 'community-room-info') {
        entry.communityId = state.activeCommunityId ? String(state.activeCommunityId) : '';
        entry.communityName = state.activeCommunity ? String(state.activeCommunity) : '';
      } else if (screen === 'chat-conversation' && state.activeChatUser) {
        entry.chatUserId = String(state.activeChatUser);
        if (state.activeChatPartner) {
          entry.chatPartner = {
            id: state.activeChatPartner.id || entry.chatUserId,
            name: state.activeChatPartner.name || 'Kindid Member',
            handle: state.activeChatPartner.handle || '@member',
            avatarUrl: state.activeChatPartner.avatarUrl || '',
            isOnline: !!state.activeChatPartner.isOnline,
            campus: state.activeChatPartner.campus || ''
          };
        }
      } else if (screen === 'collective-memory' && state.activeCollectiveMemoryId) {
        entry.memoryId = String(state.activeCollectiveMemoryId);
      }
    }
    return entry;
  }

  function _makeRootEntry() {
    if (_isOnboardingVisible()) {
      return {
        kind: 'onboarding',
        screenId: _getActiveOnboardingScreenId()
      };
    }
    return _makeTabEntry('feed', 'foryou');
  }

  function _sameTabEntry(a, b) {
    if (!a || !b || a.kind !== 'tab' || b.kind !== 'tab') return false;
    if (a.screen !== b.screen) return false;
    if (a.screen === 'feed' && _normalizeCircle(a.circle) !== _normalizeCircle(b.circle)) return false;
    if (a.screen === 'peer-profile' && (a.peerUserId || '') !== (b.peerUserId || '')) return false;
    if (a.screen === 'campus-page' && ((a.communityId || '') !== (b.communityId || '') || (a.communityName || '') !== (b.communityName || ''))) return false;
    if ((a.screen === 'community-room' || a.screen === 'community-room-info') && ((a.communityId || '') !== (b.communityId || '') || (a.communityName || '') !== (b.communityName || ''))) return false;
    if (a.screen === 'chat-conversation' && (a.chatUserId || '') !== (b.chatUserId || '')) return false;
    return true;
  }

  function _buildBrowserState(entry, depth) {
    var payload = Object.assign({}, entry || _makeRootEntry());
    payload.__kandidNav = true;
    payload.__kandidDepth = depth;
    return payload;
  }

  function _replaceBrowserState(entry, depth) {
    try {
      var url = window.location ? window.location.href : '/';
      window.history.replaceState(_buildBrowserState(entry, depth), document.title || '', url);
    } catch (e) {}
  }

  function _pushBrowserState(entry, depth) {
    try {
      var url = window.location ? window.location.href : '/';
      window.history.pushState(_buildBrowserState(entry, depth), document.title || '', url);
      _historyDepth = depth;
    } catch (e) {}
  }

  function _topEntry() {
    return _logicalStack.length ? _logicalStack[_logicalStack.length - 1] : null;
  }

  function _scheduleDownSync() {
    if (_syncDownScheduled) return;
    _syncDownScheduled = true;
    var flush = function() {
      _syncDownScheduled = false;
      if (_isHandlingPopstate) return;
      var desiredDepth = Math.max(0, _logicalStack.length - 1);
      if (desiredDepth < _historyDepth) {
        var delta = desiredDepth - _historyDepth;
        _programmaticPopPending += 1;
        try {
          window.history.go(delta);
        } catch (e) {
          _programmaticPopPending = Math.max(0, _programmaticPopPending - 1);
        }
      } else if (desiredDepth === _historyDepth && _logicalStack.length > 0) {
        _replaceBrowserState(_topEntry(), desiredDepth);
      }
    };
    if (typeof queueMicrotask === 'function') {
      queueMicrotask(flush);
    } else {
      Promise.resolve().then(flush);
    }
  }

  function _commitForwardOrReplace(newEntry) {
    var desiredDepth = Math.max(0, _logicalStack.length - 1);
    if (desiredDepth > _historyDepth) {
      _pushBrowserState(newEntry, desiredDepth);
    } else {
      _replaceBrowserState(newEntry, _historyDepth);
    }
  }

  function _ensureInitialized() {
    if (_initialized) return;
    _initialized = true;
    var root = _makeRootEntry();
    _logicalStack = [root];
    _historyDepth = 0;
    _lastOnboardingVisible = _isOnboardingVisible();
    _captureOverlayStates();
    _replaceBrowserState(root, 0);
  }

  function _reconcileOverlaysNow() {
    if (_isHandlingPopstate) return;
    _ensureInitialized();

    // Detect onboarding -> main app transition (e.g. login / signup completion)
    // or main app -> onboarding transition (e.g. expired session / sign-in open)
    var nowOnboarding = _isOnboardingVisible();
    if (_lastOnboardingVisible && !nowOnboarding) {
      _lastOnboardingVisible = false;
      _resetStackToAuthenticatedRoot();
      return;
    }
    if (!_lastOnboardingVisible && nowOnboarding) {
      _lastOnboardingVisible = true;
      var obRoot = { kind: 'onboarding', screenId: _getActiveOnboardingScreenId() };
      _logicalStack = [obRoot];
      _hasUserNavigated = false;
      _captureOverlayStates();
      if (_historyDepth > 0) {
        _programmaticPopPending += 1;
        try {
          window.history.go(-_historyDepth);
        } catch (e) {
          _programmaticPopPending = Math.max(0, _programmaticPopPending - 1);
          _historyDepth = 0;
          _replaceBrowserState(obRoot, 0);
        }
      } else {
        _replaceBrowserState(obRoot, 0);
      }
      return;
    }
    _lastOnboardingVisible = nowOnboarding;

    var prevMap = _lastOverlayOpenMap;
    var currMap = _captureOverlayStates();

    // Process closes first so replacement modals (closeX(); openY()) replace cleanly.
    var i;
    for (i = 0; i < OVERLAY_REGISTRY.length; i++) {
      var closeEntry = OVERLAY_REGISTRY[i];
      if (prevMap[closeEntry.id] && !currMap[closeEntry.id]) {
        for (var idx = _logicalStack.length - 1; idx > 0; idx--) {
          if (_logicalStack[idx].kind === 'overlay' && _logicalStack[idx].overlayId === closeEntry.id) {
            _logicalStack.splice(idx, 1);
            break;
          }
        }
      }
    }

    var pushedAny = false;
    for (i = OVERLAY_REGISTRY.length - 1; i >= 0; i--) {
      var openEntry = OVERLAY_REGISTRY[i];
      if (!prevMap[openEntry.id] && currMap[openEntry.id]) {
        var alreadyInStack = false;
        for (var j = _logicalStack.length - 1; j >= 0; j--) {
          if (_logicalStack[j].kind === 'overlay' && _logicalStack[j].overlayId === openEntry.id) {
            alreadyInStack = true;
            break;
          }
        }
        if (!alreadyInStack) {
          _hasUserNavigated = true;
          _logicalStack.push({
            kind: 'overlay',
            overlayId: openEntry.id
          });
          _commitForwardOrReplace(_topEntry());
          pushedAny = true;
        }
      }
    }

    if (!pushedAny) {
      var desiredDepth = Math.max(0, _logicalStack.length - 1);
      if (desiredDepth < _historyDepth) {
        _scheduleDownSync();
      } else if (desiredDepth === _historyDepth && _logicalStack.length > 0) {
        _replaceBrowserState(_topEntry(), desiredDepth);
      }
    }
  }

  function _resetStackToAuthenticatedRoot() {
    var root = _makeTabEntry(_getActiveScreen(), _getActiveCircle());
    if (root.screen !== 'feed') {
      root = _makeTabEntry('feed', 'foryou');
    }
    _logicalStack = [root];
    _hasUserNavigated = false;
    _captureOverlayStates();
    if (_historyDepth > 0) {
      _programmaticPopPending += 1;
      try {
        window.history.go(-_historyDepth);
      } catch (e) {
        _programmaticPopPending = Math.max(0, _programmaticPopPending - 1);
        _historyDepth = 0;
        _replaceBrowserState(root, 0);
      }
    } else {
      _replaceBrowserState(root, 0);
    }
  }

  function _findOverlayConfig(overlayId) {
    for (var i = 0; i < OVERLAY_REGISTRY.length; i++) {
      if (OVERLAY_REGISTRY[i].id === overlayId) return OVERLAY_REGISTRY[i];
    }
    return null;
  }

  function _restoreTabContext(entry) {
    if (!entry) return;
    var targetScreen = entry.screen || 'feed';
    var targetCircle = _normalizeCircle(entry.circle || 'foryou');
    var curScreen = _getActiveScreen();
    var curCircle = _getActiveCircle();

    if (targetScreen === 'peer-profile' && entry.peerUserId) {
      if (curScreen !== 'peer-profile' || (typeof state !== 'undefined' && state && state.activePeerUserId !== entry.peerUserId)) {
        if (typeof window.openUserProfile === 'function') {
          window.openUserProfile(entry.peerUserId);
          return;
        }
      }
    } else if (targetScreen === 'campus-page' && (entry.communityId || entry.communityName)) {
      var curCommId = (typeof state !== 'undefined' && state && state.activeCommunityId) ? String(state.activeCommunityId) : '';
      var curCommName = (typeof state !== 'undefined' && state && state.activeCommunity) ? String(state.activeCommunity) : '';
      if (curScreen !== 'campus-page' || (entry.communityId && curCommId !== entry.communityId) || (!entry.communityId && curCommName !== entry.communityName)) {
        if (typeof window.openCampusPage === 'function') {
          window.openCampusPage(entry.communityId || entry.communityName);
          return;
        }
      }
    } else if (targetScreen === 'community-room') {
      if (curScreen !== 'community-room') {
        if (typeof window.openCommunityRoom === 'function') {
          window.openCommunityRoom(entry.communityId || entry.communityName);
          return;
        }
      }
    } else if (targetScreen === 'community-room-info') {
      if (curScreen !== 'community-room-info') {
        if (typeof window.openCommunityRoomInfo === 'function') {
          window.openCommunityRoomInfo();
          return;
        }
      }
    } else if (targetScreen === 'chat-conversation' && entry.chatUserId) {
      var curChatId = (typeof state !== 'undefined' && state && state.activeChatUser) ? String(state.activeChatUser) : '';
      if (curScreen !== 'chat-conversation' || curChatId !== entry.chatUserId) {
        var p = entry.chatPartner || { id: entry.chatUserId };
        if (typeof window.openChatThread === 'function') {
          window.openChatThread(p.id, p.name, p.handle, p.avatarUrl, p.isOnline, p.campus);
          return;
        }
      }
    } else if (targetScreen === 'collective-memory' && entry.memoryId) {
      if (curScreen !== 'collective-memory' && typeof window.openCollectiveMemoryPage === 'function') {
        window.openCollectiveMemoryPage(entry.memoryId);
        return;
      }
    }

    if (targetScreen === 'feed') {
      if (curScreen !== 'feed' && typeof window.switchScreenView === 'function') {
        window.switchScreenView('feed');
      }
      if (curCircle !== targetCircle && typeof window.selectSubTab === 'function') {
        window.selectSubTab(targetCircle);
      } else if (curScreen !== 'feed' && typeof window.selectSubTab === 'function') {
        // Ensure visible sub-stream matches feed circle without pushing
        window.selectSubTab(targetCircle);
      }
    } else if (curScreen !== targetScreen && typeof window.switchScreenView === 'function') {
      window.switchScreenView(targetScreen);
    }
  }

  function _handleTabOrScreenTransition(screenName, prevScreen, circleName) {
    if (_isHandlingPopstate) return;
    _ensureInitialized();

    // Flush synchronous overlay changes first (e.g. closeMomentDetail() before openUserProfile())
    _reconcileOverlaysNow();

    if (_isOnboardingVisible()) {
      return;
    }

    if (_lastOnboardingVisible && !_isOnboardingVisible()) {
      _lastOnboardingVisible = false;
      _resetStackToAuthenticatedRoot();
      return;
    }

    var nextEntry = _makeTabEntry(screenName, circleName);
    var top = _topEntry();

    // Remove any remaining overlay markers when navigating away to a new screen
    var topTab = null;
    for (var i = _logicalStack.length - 1; i >= 0; i--) {
      if (_logicalStack[i].kind === 'tab') {
        topTab = _logicalStack[i];
        break;
      }
    }

    // Initial boot settling on Feed root should stay anchored at depth 0
    if (!_hasUserNavigated && nextEntry.screen === 'feed' && nextEntry.circle === 'foryou' && _logicalStack.length === 1) {
      _logicalStack[0] = nextEntry;
      _replaceBrowserState(nextEntry, _historyDepth);
      return;
    }

    if (_sameTabEntry(topTab, nextEntry) && top && top.kind === 'tab') {
      _replaceBrowserState(nextEntry, _historyDepth);
      return;
    }

    // If leaving a sub-screen (e.g. notifications/peer-profile/settings/chat-conversation)
    // and returning via UI Back button to the exact entry directly below it in stack,
    // unwind the stack instead of pushing a circular duplicate.
    var cleanStackBeforeOverlays = _logicalStack.filter(function(item) { return item.kind !== 'overlay'; });
    if (
      prevScreen &&
      SUB_SCREENS[prevScreen] &&
      cleanStackBeforeOverlays.length >= 2 &&
      _sameTabEntry(cleanStackBeforeOverlays[cleanStackBeforeOverlays.length - 2], nextEntry)
    ) {
      // Pop sub-screen (and any overlay markers above it)
      while (_logicalStack.length > 1) {
        var popped = _logicalStack[_logicalStack.length - 1];
        if (popped.kind === 'tab' && popped.screen === prevScreen) {
          _logicalStack.pop();
          break;
        }
        _logicalStack.pop();
      }
      var targetDepth = Math.max(0, _logicalStack.length - 1);
      if (targetDepth < _historyDepth) {
        _scheduleDownSync();
      } else {
        _replaceBrowserState(_topEntry(), _historyDepth);
      }
      return;
    }

    // Standard forward navigation (Option A): push step onto history stack
    _hasUserNavigated = true;
    _logicalStack.push(nextEntry);
    _commitForwardOrReplace(nextEntry);
  }

  function handlePopstate(event) {
    if (_programmaticPopPending > 0) {
      _programmaticPopPending -= 1;
      var syncedDepth = (event && event.state && typeof event.state.__kandidDepth === 'number')
        ? Math.max(0, event.state.__kandidDepth)
        : Math.max(0, Math.min(_historyDepth, _logicalStack.length - 1));
      _historyDepth = syncedDepth;
      if (_logicalStack.length > 0) {
        _replaceBrowserState(_topEntry(), _historyDepth);
      }
      return;
    }

    _ensureInitialized();
    _isHandlingPopstate = true;
    try {
      var evState = (event && event.state && event.state.__kandidNav) ? event.state : null;
      var targetDepth = (evState && typeof evState.__kandidDepth === 'number')
        ? Math.max(0, evState.__kandidDepth)
        : 0;
      _historyDepth = targetDepth;

      // Pop and close all logical overlays/screens above targetDepth
      var closedOverlayIds = {};
      while (_logicalStack.length - 1 > targetDepth) {
        var popped = _logicalStack.pop();
        if (popped && popped.kind === 'overlay') {
          closedOverlayIds[popped.overlayId] = true;
          var cfg = _findOverlayConfig(popped.overlayId);
          if (cfg && _isOverlayVisible(cfg)) {
            cfg.close();
          }
        }
      }

      // Defensive fallback: if DOM has any visible overlay not allowed by target state
      var targetEntry = _topEntry() || evState || _makeRootEntry();
      var allowedOverlayId = (targetEntry && targetEntry.kind === 'overlay') ? targetEntry.overlayId : null;
      for (var i = 0; i < OVERLAY_REGISTRY.length; i++) {
        var item = OVERLAY_REGISTRY[i];
        if (item.id === allowedOverlayId) continue;
        // Keep lower-stacked overlays if still present below targetDepth
        var stillInStack = false;
        for (var k = 0; k < _logicalStack.length; k++) {
          if (_logicalStack[k].kind === 'overlay' && _logicalStack[k].overlayId === item.id) {
            stillInStack = true;
            break;
          }
        }
        if (!stillInStack && !closedOverlayIds[item.id] && _isOverlayVisible(item)) {
          item.close();
        }
      }

      if (targetEntry.kind === 'onboarding') {
        if (_isOnboardingVisible() && typeof window.switchScreen === 'function') {
          window.switchScreen(targetEntry.screenId || 'entry');
        } else {
          var fallbackRoot = _makeTabEntry('feed', 'foryou');
          _logicalStack = [fallbackRoot];
          _replaceBrowserState(fallbackRoot, 0);
        }
      } else {
        // Restore underlying tab if target is a tab (or find nearest tab below overlay)
        var tabToRestore = (targetEntry.kind === 'tab') ? targetEntry : null;
        if (!tabToRestore) {
          for (var j = _logicalStack.length - 1; j >= 0; j--) {
            if (_logicalStack[j].kind === 'tab') {
              tabToRestore = _logicalStack[j];
              break;
            }
          }
        }
        if (tabToRestore) {
          _restoreTabContext(tabToRestore);
        }
      }
    } finally {
      _isHandlingPopstate = false;
      _captureOverlayStates();
    }
  }

  function startObserver() {
    if (_observer || typeof MutationObserver === 'undefined') return;
    _observer = new MutationObserver(function() {
      _reconcileOverlaysNow();
    });
    var observed = 0;
    for (var i = 0; i < OVERLAY_REGISTRY.length; i++) {
      var el = document.getElementById(OVERLAY_REGISTRY[i].id);
      if (el) {
        _observer.observe(el, { attributes: true, attributeFilter: ['style', 'class'] });
        observed++;
      }
    }
    var ob = document.getElementById('onboardingFlow');
    if (ob) {
      _observer.observe(ob, { attributes: true, attributeFilter: ['style', 'class'] });
    }
    return observed;
  }

  window.addEventListener('popstate', handlePopstate);

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function() {
      _ensureInitialized();
      startObserver();
    });
  } else {
    _ensureInitialized();
    startObserver();
  }

  window._kandidNav = {
    onScreenSwitch: function(screenName, prevScreen) {
      _handleTabOrScreenTransition(screenName, prevScreen, _getActiveCircle());
    },
    onCircleSwitch: function(circleName, prevCircle) {
      _handleTabOrScreenTransition(_getActiveScreen(), _getActiveScreen(), circleName);
    },
    onOnboardingSwitch: function(screenId) {
      if (_isHandlingPopstate) return;
      _ensureInitialized();
      if (!_isOnboardingVisible()) return;
      _lastOnboardingVisible = true;
      var top = _topEntry();
      var next = { kind: 'onboarding', screenId: String(screenId || 'entry') };
      if (top && top.kind === 'onboarding' && top.screenId === next.screenId) {
        return;
      }
      if (!_hasUserNavigated && next.screenId === 'entry' && _logicalStack.length <= 1) {
        _logicalStack = [next];
        _replaceBrowserState(next, _historyDepth);
        return;
      }
      _hasUserNavigated = true;
      _logicalStack.push(next);
      _commitForwardOrReplace(next);
    },
    resetForLogout: function() {
      _logicalStack = [{ kind: 'onboarding', screenId: 'entry' }];
      _historyDepth = 0;
      _hasUserNavigated = false;
      _replaceBrowserState(_logicalStack[0], 0);
    },
    reconcileOverlaysNow: _reconcileOverlaysNow,
    getStateSnapshot: function() {
      return {
        stack: _logicalStack.slice(),
        historyDepth: _historyDepth,
        programmaticPopPending: _programmaticPopPending,
        hasUserNavigated: _hasUserNavigated
      };
    }
  };
})();
