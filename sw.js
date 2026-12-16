// Kandid Service Worker (v5.9.0)
const CACHE_NAME = 'kandid-v5.9.0';

self.addEventListener('install', event => {
  self.skipWaiting();
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys().then(keys => {
      return Promise.all(keys.map(key => caches.delete(key)));
    }).then(() => self.clients.claim())
  );
});

function _swReadHeader(headers, targetName) {
  if (!headers) return '';
  if (typeof headers.get === 'function') {
    return String(headers.get(targetName) || '');
  }
  var keys = Object.keys(headers);
  var lower = targetName.toLowerCase();
  for (var i = 0; i < keys.length; i++) {
    if (String(keys[i]).toLowerCase() === lower) {
      return String(headers[keys[i]] || '');
    }
  }
  return '';
}

function _swHasNoStore(response) {
  var cc = _swReadHeader(response && response.headers, 'cache-control');
  return /(?:^|[,\s])no-store(?:$|[,\s=])/i.test(cc);
}

function _swNormalizePathname(pathname) {
  var decoded = pathname || '/';
  try {
    decoded = decodeURIComponent(decoded);
  } catch (e) {}
  var stripped = decoded.replace(/;[^/]*/g, '').replace(/\/+/g, '/');
  var parts = stripped.split('/');
  var stack = [];
  for (var i = 0; i < parts.length; i++) {
    var seg = parts[i];
    if (!seg || seg === '.') continue;
    if (seg === '..') {
      if (stack.length > 0) stack.pop();
      continue;
    }
    stack.push(seg);
  }
  var normalized = '/' + stack.join('/');
  if (stripped.length > 1 && stripped.endsWith('/') && !normalized.endsWith('/')) {
    normalized += '/';
  }
  return normalized.toLowerCase();
}

function _swPutInCache(event, response) {
  if (!response || response.status !== 200 || response.type !== 'basic' || response.redirected) return;
  if (_swHasNoStore(response)) return;
  if (_swReadHeader(event.request && event.request.headers, 'authorization')) return;
  const clone = response.clone();
  caches.open(CACHE_NAME)
    .then(cache => cache.put(event.request, clone))
    .catch(() => {});
}

// Navigation / fallback handler (declared before cache-first asset paths so HTML stays network-first)
function _swRespondNetworkFirst(event, cacheWrite) {
  const hasAuthHeader = Boolean(_swReadHeader(event.request && event.request.headers, 'authorization'));
  event.respondWith(
    fetch(event.request)
      .then(response => {
        if (cacheWrite && !hasAuthHeader) {
          _swPutInCache(event, response);
        }
        return response;
      })
      .catch(err => {
        if (hasAuthHeader) throw err;
        return caches.match(event.request);
      })
  );
}

self.addEventListener('fetch', event => {
  if (event.request.method !== 'GET') return;
  const url = new URL(event.request.url);
  if (url.origin === self.location.origin &&
      (url.pathname === '/api' || url.pathname.startsWith('/api/') ||
       url.pathname === '/health')) {
    return;
  }

  const isSameOrigin = url.origin === self.location.origin;
  const normPath = isSameOrigin ? _swNormalizePathname(url.pathname) : '';
  if (isSameOrigin &&
      (normPath === '/api' || normPath.startsWith('/api/') ||
       normPath === '/health' || normPath === '/healthz' || normPath.startsWith('/health/') ||
       normPath === '/admin' || normPath.startsWith('/admin/') ||
       normPath === '/admin.html' || normPath === '/admin.js' ||
       normPath === '/auth' || normPath.startsWith('/auth/') ||
       normPath === '/media' || normPath.startsWith('/media/') ||
       normPath.indexOf('chat_attachments') !== -1)) {
    return;
  }

  const isNavigation = event.request.mode === 'navigate' ||
    normPath === '/' ||
    normPath === '/index.html' ||
    /\.html$/i.test(normPath) ||
    normPath === '/invite' ||
    normPath.startsWith('/invite/') ||
    normPath === '/i' ||
    normPath.startsWith('/i/');

  // Keep HTML documents and /sw.js network-first so new deployments take effect immediately
  if (isSameOrigin && (isNavigation || normPath === '/sw.js')) {
    _swRespondNetworkFirst(event, normPath !== '/sw.js');
    return;
  }

  const isUploadPath = normPath === '/uploads' || normPath.startsWith('/uploads/');
  const isStaticAsset = isSameOrigin && !isUploadPath &&
    /\.(?:js|mjs|css|svg|png|jpe?g|webp|gif|woff2?|ttf|ico|json)$/i.test(normPath);
  const isCanonicalVersionedQuery = /^\?v=[0-9a-f]{12}$/.test(url.search || '');

  // Cache-First ONLY for canonical 12-hex content-addressed static assets (never /uploads/)
  if (isStaticAsset && isCanonicalVersionedQuery) {
    event.respondWith(
      caches.match(event.request).then(cached => {
        if (cached) return cached;
        return fetch(event.request).then(response => {
          _swPutInCache(event, response);
          return response;
        });
      })
    );
    return;
  }

  // Unversioned same-origin static assets (without invalid/non-canonical query strings): Stale-While-Revalidate
  if (isStaticAsset && !url.search) {
    event.respondWith(
      caches.match(event.request).then(cached => {
        const networkPromise = fetch(event.request).then(response => {
          _swPutInCache(event, response);
          return response;
        });
        if (cached) {
          const revalidate = networkPromise.catch(() => {});
          if (typeof event.waitUntil === 'function') {
            event.waitUntil(revalidate);
          }
          return cached;
        }
        return networkPromise.catch(() => caches.match(event.request));
      })
    );
    return;
  }

  // Default fallback (including /uploads/ and query-variant asset URLs): Network-First with offline fallback
  _swRespondNetworkFirst(event, true);
});
