// Kandid Service Worker (v5.9.0)
const CACHE_NAME = 'kandid-v5.9.0';

function _safeNotificationUrl(rawUrl) {
  if (typeof rawUrl !== 'string') return '/';
  const trimmed = rawUrl.trim();
  if (!trimmed || !trimmed.startsWith('/') || trimmed.startsWith('//')) return '/';
  if (/[\\\x00-\x1f\x7f]/.test(trimmed)) return '/';
  try {
    const parsed = new URL(trimmed, self.location.origin);
    if (parsed.origin !== self.location.origin) return '/';
    return parsed.pathname + parsed.search + parsed.hash;
  } catch (e) {
    return '/';
  }
}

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

self.addEventListener('fetch', event => {
  if (event.request.method !== 'GET') return;
  const url = new URL(event.request.url);
  if (url.origin === self.location.origin &&
      (url.pathname === '/api' || url.pathname.startsWith('/api/') ||
       url.pathname === '/health')) {
    return;
  }
  event.respondWith(
    fetch(event.request)
      .then(response => {
        const cc = (response && response.headers && typeof response.headers.get === 'function')
          ? (response.headers.get('Cache-Control') || '').toLowerCase()
          : '';
        const noCache = cc.includes('no-store') || cc.includes('private');
        if (response && response.status === 200 && response.type === 'basic' && !noCache) {
          const clone = response.clone();
          caches.open(CACHE_NAME).then(cache => cache.put(event.request, clone));
        }
        return response;
      })
      .catch(() => caches.match(event.request))
  );
});

self.addEventListener('push', event => {
  let payload = {};
  if (event.data) {
    try {
      payload = event.data.json() || {};
    } catch (e) {
      payload = {};
    }
  }
  const title = (typeof payload.title === 'string' && payload.title.trim())
    ? payload.title.trim().slice(0, 80)
    : 'Kindid';
  const body = (typeof payload.body === 'string' && payload.body.trim())
    ? payload.body.trim().slice(0, 180)
    : 'You have a new update.';
  const tag = (typeof payload.tag === 'string' && payload.tag.trim())
    ? payload.tag.trim().slice(0, 64)
    : 'kindid-update';
  const safeUrl = _safeNotificationUrl(payload.url);

  event.waitUntil(
    self.registration.showNotification(title, {
      body: body,
      icon: '/icon-192.png',
      badge: '/icon-192.png',
      tag: tag,
      renotify: false,
      data: { url: safeUrl }
    })
  );
});

self.addEventListener('notificationclick', event => {
  event.notification.close();
  const rawUrl = event.notification && event.notification.data && event.notification.data.url;
  const safeUrl = _safeNotificationUrl(rawUrl);

  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(clientList => {
      for (let i = 0; i < clientList.length; i++) {
        const client = clientList[i];
        try {
          const clientUrl = new URL(client.url);
          if (clientUrl.origin === self.location.origin) {
            if (typeof client.navigate === 'function' && clientUrl.pathname + clientUrl.search + clientUrl.hash !== safeUrl) {
              return client.navigate(safeUrl).then(() => client.focus()).catch(() => client.focus());
            }
            return client.focus();
          }
        } catch (e) {}
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(safeUrl);
      }
    })
  );
});

self.addEventListener('pushsubscriptionchange', event => {
  // Never store bearer tokens in Service Worker storage; the authenticated app
  // re-validates and syncs its subscription on next open when granted.
});
