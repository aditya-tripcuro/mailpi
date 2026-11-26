// Rolling envelope prefetch.
//
// Strategy: after the inbox renders, requestIdleCallback (or setTimeout
// fallback) fires off background fetch() calls to /ui/message/<id>/preview
// for the first 10 visible rows. As the user scrolls and more rows enter the
// viewport, prefetch the NEXT 10 ahead of where they are now. Each id is
// fetched at most once per page lifetime (a Set tracks done IDs).
//
// The server sets Cache-Control: private, max-age=120 on previews, so the
// browser HTTP cache holds them. The server also caches the rendered srcdoc
// (mailpi/db.message_body_cache), so a cache miss in the browser still hits
// a warm cache server-side. Click → instant.

(function () {
  "use strict";

  if (typeof window === "undefined") return;

  // Only on the inbox page (where envelope-list is rendered).
  function envelopeList() {
    return document.getElementById("envelope-list");
  }

  function paneCtx() {
    var p = document.querySelector(".pane-mid");
    if (!p) return null;
    return {
      account: p.getAttribute("data-account") || "",
      folder: p.getAttribute("data-folder") || "INBOX",
    };
  }

  var SEEN_KEY = "mailpi-prefetched";  // sessionStorage key — best effort
  var seen = new Set();

  function loadSeen() {
    try {
      var raw = sessionStorage.getItem(SEEN_KEY);
      if (raw) JSON.parse(raw).forEach(function (k) { seen.add(k); });
    } catch (e) { /* ignore */ }
  }

  function persistSeen() {
    try {
      // Cap the stored set so it doesn't grow unbounded across many inboxes.
      var arr = Array.from(seen).slice(-1000);
      sessionStorage.setItem(SEEN_KEY, JSON.stringify(arr));
    } catch (e) { /* ignore */ }
  }

  function rowsToPrefetch(limit, startAfterIndex) {
    var list = envelopeList();
    if (!list) return [];
    var rows = list.querySelectorAll(".env-row[data-message-id]");
    var out = [];
    for (var i = startAfterIndex; i < rows.length && out.length < limit; i++) {
      var id = rows[i].getAttribute("data-message-id");
      if (id && !seen.has(id)) out.push(id);
    }
    return out;
  }

  function prefetchOne(id, ctx) {
    if (seen.has(id)) return;
    seen.add(id);
    var url = "/ui/message/" + encodeURIComponent(id) + "/preview"
      + "?account=" + encodeURIComponent(ctx.account)
      + "&folder=" + encodeURIComponent(ctx.folder);
    fetch(url, {
      credentials: "same-origin",
      // Hint to the browser that this is non-essential.
      priority: "low",
    }).catch(function () {
      // Network errors are non-fatal; the actual click will retry.
    });
  }

  function schedule(cb) {
    if (typeof window.requestIdleCallback === "function") {
      window.requestIdleCallback(cb, { timeout: 500 });
    } else {
      setTimeout(cb, 50);
    }
  }

  function prefetchTopN(n) {
    var ctx = paneCtx();
    if (!ctx || !ctx.account) return;
    var ids = rowsToPrefetch(n, 0);
    ids.forEach(function (id) {
      schedule(function () { prefetchOne(id, ctx); });
    });
  }

  // IntersectionObserver: when a row scrolls into view, prefetch the next 10
  // rows after it (skipping any already-seen). Throttled by the Set.
  var io = null;
  function ensureObserver() {
    if (io || typeof IntersectionObserver !== "function") return;
    var ctx = paneCtx();
    if (!ctx || !ctx.account) return;
    io = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (!entry.isIntersecting) return;
        var row = entry.target;
        var list = envelopeList();
        if (!list) return;
        var rows = Array.from(list.querySelectorAll(".env-row[data-message-id]"));
        var idx = rows.indexOf(row);
        if (idx < 0) return;
        var ids = rowsToPrefetch(10, idx + 1);
        ids.forEach(function (id) { schedule(function () { prefetchOne(id, ctx); }); });
      });
    }, { rootMargin: "200px 0px 200px 0px", threshold: 0.1 });
    observeAll();
  }

  function observeAll() {
    if (!io) return;
    var list = envelopeList();
    if (!list) return;
    list.querySelectorAll(".env-row[data-message-id]").forEach(function (r) {
      io.observe(r);
    });
  }

  function reset() {
    if (io) { try { io.disconnect(); } catch (e) {} io = null; }
  }

  function init() {
    if (!envelopeList()) return;
    loadSeen();
    prefetchTopN(10);
    ensureObserver();
    // After every HTMX swap (load-older, pagination), re-observe new rows.
    document.body.addEventListener("htmx:afterSwap", function (ev) {
      if (!ev.target) return;
      // Only react when envelope-list changed.
      if (ev.target.id === "envelope-list" || ev.target.closest && ev.target.closest("#envelope-list")) {
        if (!io) ensureObserver();
        observeAll();
      }
    });
    window.addEventListener("pagehide", persistSeen);
    window.addEventListener("beforeunload", persistSeen);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
