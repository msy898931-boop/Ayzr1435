/* MarketDesk service worker.
 *
 * The rule that shapes this file: a cached PRICE is worse than no price. So the
 * numbers are never served from the cache -- only the page shell and the icons
 * are. Offline the app opens and says so, instead of showing a stale 3,795 as
 * if it were live.
 */
const SHELL = 'desk-shell-v1';
/* Only the icons and the manifest: both are identical for a logged-in and a
 * logged-out caller. Pre-caching /map would cache the 302-to-/login instead,
 * and the installed app would then open on the login page forever. */
const ASSETS = [
  '/icons/icon-192.png',
  '/icons/icon-512.png',
  '/icons/apple-touch-icon.png',
  '/manifest.webmanifest'
];

self.addEventListener('install', (e) => {
  e.waitUntil(
    caches.open(SHELL)
      .then((c) => c.addAll(ASSETS).catch(() => {}))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((k) => k !== SHELL).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (e) => {
  const req = e.request;
  if (req.method !== 'GET') return;

  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // Never cache the gate, and never cache a number.
  if (url.pathname === '/login' || url.pathname === '/gate' ||
      url.pathname === '/health' || url.pathname === '/map.json' ||
      url.pathname === '/chart.json' || url.pathname === '/price') {
    return;
  }

  // A page load: try the network, fall back to the shell so the icon opens.
  if (req.mode === 'navigate') {
    e.respondWith(fetch(req).catch(() => new Response(
      '<!doctype html><meta charset="utf-8">' +
      '<meta name="viewport" content="width=device-width,initial-scale=1">' +
      '<body style="background:#0b0f14;color:#e6edf3;font:16px system-ui;' +
      'padding:40px;text-align:center;direction:rtl">' +
      '<h1>ما في اتصال</h1>' +
      '<p>افتح التطبيق لما يرجع النت.</p>' +
      '<p style="color:#8b949e;font-size:13px">الأسعار ما بتنعرض من الذاكرة ' +
      '— رقم قديم أخطر من ما في رقم.</p>',
      {headers: {'Content-Type': 'text/html; charset=utf-8'}})));
    return;
  }

  // Icons and the manifest: cache first, they never change mid-session.
  if (url.pathname.startsWith('/icons/') ||
      url.pathname === '/manifest.webmanifest') {
    e.respondWith(
      caches.match(req).then((hit) => hit || fetch(req).then((res) => {
        const copy = res.clone();
        caches.open(SHELL).then((c) => c.put(req, copy)).catch(() => {});
        return res;
      }).catch(() => hit))
    );
  }
});
