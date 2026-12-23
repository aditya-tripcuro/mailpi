// Mailpi service worker. Six routing rules, first match wins (see fetch
// handler below). Kept deliberately small and legible — this file is
// reviewed, not just tested.
const CACHE = "mailpi-static-__MAILPI_VERSION__";

// Precache: same-origin public assets only. Never includes /api/ or
// /ui/internal/ responses (those are never cached — see rule 3 below).
const PRECACHE_URLS = [
  "/static/app.css",
  "/static/htmx.min.js",
  "/static/csrf.js",
  "/static/compose.js",
  "/static/keyboard.js",
  "/static/prefetch.js",
  "/static/sw-register.js",
  "/static/offline.html",
  "/static/icons/icon-192.png",
  "/static/icons/icon-512.png",
  "/static/icons/apple-touch-icon.png",
  "/static/icons/favicon-32.png",
  "/static/icons/icon-maskable-192.png",
  "/static/icons/icon-maskable-512.png",
];

self.addEventListener("install", (event) => {
  self.skipWaiting();
  event.waitUntil(
    caches.open(CACHE).then(async (cache) => {
      // Tolerant precache: one missing/failed asset must not brick install,
      // so each url is added independently (NOT cache.addAll, which is
      // all-or-nothing).
      for (const url of PRECACHE_URLS) {
        try {
          const resp = await fetch(url);
          if (resp && resp.ok && resp.type === "basic" && !resp.redirected) {
            await cache.put(url, resp);
          }
        } catch (e) {
          /* ignore — best-effort precache */
        }
      }
    })
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((names) =>
        Promise.all(
          names
            .filter((name) => name.startsWith("mailpi-static-") && name !== CACHE)
            .map((name) => caches.delete(name))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  // Rule 1: non-GET requests (POST/CSRF/HTMX writes) — browser default,
  // never touched.
  if (event.request.method !== "GET") return;

  const url = new URL(event.request.url);

  // Rule 2: cross-origin requests untouched.
  if (url.origin !== self.location.origin) return;

  // Rule 3: /api/ and /ui/internal/ are NEVER intercepted, NEVER cached.
  if (url.pathname.startsWith("/api/") || url.pathname.startsWith("/ui/internal/")) return;

  // Rule 4: navigations are NEVER cached. Network-only with an offline
  // fallback; synthesize a plain-text 503 if the offline page itself isn't
  // in the cache yet (empty precache), so respondWith never sees undefined.
  // N3: also synthesize it if caches.match() itself REJECTS (e.g. a
  // corrupted cache), not only when it resolves to undefined.
  if (event.request.mode === "navigate") {
    event.respondWith(
      fetch(event.request).catch(() =>
        caches
          .match("/static/offline.html")
          .then((r) => r || new Response("offline", { status: 503, headers: { "content-type": "text/plain" } }))
          .catch(() => new Response("offline", { status: 503, headers: { "content-type": "text/plain" } }))
      )
    );
    return;
  }

  // Rule 5: /static/ assets — network-first with cache fallback.
  if (url.pathname.startsWith("/static/")) {
    event.respondWith(
      fetch(event.request)
        .then((resp) => {
          // B2: only cache good same-origin 200s — never 404/5xx/opaque/redirects.
          if (resp && resp.ok && resp.type === "basic" && !resp.redirected) {
            const copy = resp.clone();
            // R2-S1: the write must outlive the response being returned to
            // the page, so the worker isn't terminated mid-write; and a
            // rejection from caches.open() itself (not just the cache
            // write that follows it) must never become an unhandled
            // rejection.
            event.waitUntil(
              caches
                .open(CACHE)
                .then((c) => c.put(event.request, copy).catch(() => {}))
                .catch(() => {})
            );
          }
          return resp;
        })
        .catch(() => caches.match(event.request))
    );
    return;
  }

  // Rule 6: everything else (authed HTMX partials, message bodies,
  // /healthz, /docs) — pure passthrough, never cached.
});
