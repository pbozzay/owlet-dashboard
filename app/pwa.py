from __future__ import annotations

MANIFEST = {
    "name": "Owlet Dashboard",
    "short_name": "Owlet",
    "id": "/",
    "description": "Private Owlet Dream Sock / Smart Sock history dashboard.",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "background_color": "#f5f7fb",
    "theme_color": "#122033",
    "orientation": "portrait-primary",
    "categories": ["health", "utilities"],
    "icons": [
        {
            "src": "/icon-32.png",
            "sizes": "32x32",
            "type": "image/png",
            "purpose": "any",
        },
        {
            "src": "/icon-192.png",
            "sizes": "192x192",
            "type": "image/png",
            "purpose": "any maskable",
        },
        {
            "src": "/icon-512.png",
            "sizes": "512x512",
            "type": "image/png",
            "purpose": "any maskable",
        },
    ],
}

SERVICE_WORKER_JS = """
const CACHE_NAME = 'owlet-dashboard-v5';
// Only truly immutable assets are safe to serve cache-first. Styles and
// scripts change with every release, so they go network-first below —
// otherwise one stale theme.css leaves the app half-styled until the
// cache happens to rotate.
const IMMUTABLE = [
  '/favicon.ico',
  '/icon-32.png',
  '/icon-180.png',
  '/icon-192.png',
  '/icon-512.png',
  '/logo.svg'
];

self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      // Installing before sign-in must not cache the login redirect under /.
      .then(cache => cache.addAll(IMMUTABLE.concat(['/manifest.webmanifest'])))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(key => key !== CACHE_NAME).map(key => caches.delete(key))))
      .then(() => self.clients.claim())
  );
});

function refreshCache(request, cacheKey) {
  return fetch(request).then(response => {
    // Redirected responses are auth bounces (e.g. / -> /login); caching the
    // login page under an app path would poison every later visit.
    if (response.ok && !response.redirected) {
      const copy = response.clone();
      caches.open(CACHE_NAME).then(cache => cache.put(cacheKey || request, copy));
    }
    return response;
  });
}

function networkFirst(request, cacheKey) {
  return refreshCache(request, cacheKey)
    .catch(() => caches.match(cacheKey || request).then(cached => cached || Response.error()));
}

self.addEventListener('fetch', event => {
  const request = event.request;
  if (request.method !== 'GET') return;

  const url = new URL(request.url);
  if (url.origin !== location.origin) return;
  if (url.pathname.includes('/api/')) return;
  if (url.pathname.startsWith('/share/')) return;
  if (['/login', '/signup', '/onboarding'].includes(url.pathname)) return;
  if (url.pathname === '/desktop/mini') return; // same-session view, never an offline copy

  // Navigations are network-first: always serve the freshest shell when
  // online (so a new release shows up immediately, not one reload later),
  // falling back to the cache only when offline. The shells are tiny and the
  // sidecar is on localhost, so the round trip is imperceptible; serving a
  // stale shell after an update is not worth the few milliseconds saved.
  if (request.mode === 'navigate') {
    event.respondWith(networkFirst(request, url.pathname));
    return;
  }

  if (IMMUTABLE.includes(url.pathname)) {
    event.respondWith(
      caches.match(request).then(cached => cached || fetch(request).then(response => {
        const copy = response.clone();
        caches.open(CACHE_NAME).then(cache => cache.put(request, copy));
        return response;
      }))
    );
    return;
  }

  // theme.css, insights.js, manifest — fresh when online, cached offline
  event.respondWith(networkFirst(request));
});

// Web Push (opt-in, see app/push.py). The server only ever sends fixed generic
// text; details stay behind the login. iOS requires every push to show a
// notification, so there is always a fallback body.
self.addEventListener('push', event => {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch (error) { data = {}; }
  event.waitUntil(self.registration.showNotification(String(data.title || 'Owlet Dashboard'), {
    body: String(data.body || 'Open the dashboard to check your device.'),
    tag: String(data.tag || 'owlet-push'),
    icon: '/icon-192.png',
    badge: '/icon-192.png'
  }));
});

// Always land on the app itself — never a URL taken from the push payload.
self.addEventListener('notificationclick', event => {
  event.notification.close();
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then(async list => {
      const dashboardRoutes = new Set(['/', '/night', '/rhythms', '/data']);
      for (const client of list) {
        const url = new URL(client.url);
        if (url.origin !== self.location.origin || !dashboardRoutes.has(url.pathname) ||
            typeof client.focus !== 'function') continue;
        try { return await client.focus(); } catch (_) { /* tab closed while focusing */ }
      }
      return self.clients.openWindow('/');
    })
  );
});
""".strip()
