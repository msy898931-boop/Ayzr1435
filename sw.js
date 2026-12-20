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
      url.pathname === '/chart.json' || url.pathname === '/price' ||
      url.pathname === '/book.json' || url.pathname === '/ads.json' ||
      url.pathname === '/notify.json') {
    return;
  }
  // A page load: try the network, fall back to a shell so the icon opens.
  if (req.mode === 'navigate') {
    e.respondWith(fetch(req).catch(() => new Response(
      '<!doctype html><meta charset="utf-8">' +
      '<meta name="viewport" content="width=device-width,initial-scale=1">' +
      '<meta name="theme-color" content="#0b0f14">' +
      '<title>AYZR — ما في اتصال</title>' +
      '<body style="margin:0;background:#0b0f14;color:#e6edf3;' +
      'font:16px system-ui;padding:56px 28px;text-align:center;direction:rtl">' +
      '<div style="font-size:30px;font-weight:800;letter-spacing:1px;' +
      'color:#e3b341;margin-bottom:22px">AYZR</div>' +
      '<h1 style="font-size:20px;margin:0 0 12px">ما في اتصال</h1>' +
      '<p style="margin:0 0 8px">افتح التطبيق لما يرجع النت.</p>' +
      '<p style="color:#8b949e;font-size:13px;margin:0">الأسعار ما بتنعرض ' +
      'من الذاكرة — رقم قديم أخطر من ما في رقم.</p>' +
      '</body>',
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

/* ---------- trade notifications ----------
 * The server sends an EMPTY push: a doorbell, not a message. Nothing is
 * encrypted and nothing is trusted from it -- the worker wakes, asks the desk
 * what happened (`/notify.json`, with the gate cookie it already has), and only
 * then shows a notification. So a spoofed push can at most make the phone ask
 * a question; it can never put words on the owner's screen.
 */
self.addEventListener('push', (e) => {
  e.waitUntil((async () => {
    let d = {};
    try {
      const r = await fetch('/notify.json', {credentials: 'include', cache: 'no-store'});
      if (r.ok) d = await r.json();
    } catch (_) { /* offline: fall through to the generic line */ }
    await self.registration.showNotification(d.title || 'AYZR', {
      body: d.body || 'في تحديث عالتطبيق.',
      icon: '/icons/icon-192.png',
      badge: '/icons/icon-192.png',
      dir: 'rtl',
      lang: 'ar',
      tag: 'ayzr-trade',
      renotify: true,
      data: {url: d.url || '/app?tab=sig'}
    });
  })());
});

self.addEventListener('notificationclick', (e) => {
  e.notification.close();
  const want = (e.notification.data && e.notification.data.url) || '/app?tab=sig';
  e.waitUntil((async () => {
    const all = await self.clients.matchAll({type: 'window', includeUncontrolled: true});
    for (const c of all) {
      if (c.url.includes('/app') && 'focus' in c) return c.focus();
    }
    if (self.clients.openWindow) return self.clients.openWindow(want);
  })());
});
