// CSRF double-submit helper: stamps every native POST form with the
// mailpi_csrf cookie value as a hidden csrf_token field. HTMX requests get
// the same token via hx-headers on <body> (rendered in base.html).
(function () {
  function csrfFromCookie() {
    var m = document.cookie.match(/(?:^|; )mailpi_csrf=([^;]+)/);
    return m ? decodeURIComponent(m[1]) : '';
  }
  function stamp(form) {
    if (!form || form.tagName !== 'FORM') return;
    if ((form.method || 'get').toUpperCase() !== 'POST') return;
    if (form.querySelector('input[name="csrf_token"]')) return;
    var token = csrfFromCookie();
    if (!token) return;
    var i = document.createElement('input');
    i.type = 'hidden';
    i.name = 'csrf_token';
    i.value = token;
    form.appendChild(i);
  }
  function stampAll() {
    var forms = document.querySelectorAll('form');
    for (var i = 0; i < forms.length; i++) stamp(forms[i]);
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', stampAll);
  } else {
    stampAll();
  }
  // Safety net at submit time (covers programmatic form.submit() which skips
  // bubbling submit listeners, since this runs in the capture phase).
  document.addEventListener('submit', function (e) {
    stamp(e.target);
  }, true);
  // Content swapped in by HTMX or anything else.
  if (window.MutationObserver) {
    new MutationObserver(stampAll).observe(document.documentElement, {
      childList: true,
      subtree: true,
    });
  }
})();
