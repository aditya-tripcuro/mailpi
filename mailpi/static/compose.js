/* mailpi compose modal — plan §2.5.4
 * - Up to 3 stacked modals, draggable header, autosave 8s debounce + on blur.
 * - Bearer compose-token fetched lazily from /ui/compose/token (cookie auth).
 * - Address autocomplete from localStorage cache.
 */
(function () {
  if (window.mailpiCompose) return; // idempotent guard

  var MAX_MODALS = 3;
  var AUTOSAVE_MS = 8000;
  var TOKEN_KEY = "mailpi-compose-token";
  var ADDR_CACHE_KEY = "mailpi-prior-addresses";
  var DRAFT_OFFSET = 24; // bottom-right offset between stacked modals
  var ATTACH_HARD_BYTES = 25 * 1024 * 1024;  // 25 MB hard cap.
  var ATTACH_WARN_BYTES = 20 * 1024 * 1024;  // soft warn threshold.

  function uuid() {
    if (window.crypto && window.crypto.randomUUID) return window.crypto.randomUUID();
    return "d-" + Math.random().toString(36).slice(2) + "-" + Date.now().toString(36);
  }

  function $(sel, root) { return (root || document).querySelector(sel); }
  function $$(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }

  // ---- Address cache --------------------------------------------------------
  function loadAddrCache() {
    try { return JSON.parse(localStorage.getItem(ADDR_CACHE_KEY) || "[]"); }
    catch (e) { return []; }
  }
  function saveAddrCache(arr) {
    try { localStorage.setItem(ADDR_CACHE_KEY, JSON.stringify(arr.slice(0, 500))); }
    catch (e) {}
  }
  function addToAddrCache(addr) {
    if (!addr || addr.indexOf("@") < 0) return;
    var cur = loadAddrCache();
    var lower = addr.toLowerCase();
    if (cur.some(function (a) { return a.toLowerCase() === lower; })) return;
    cur.unshift(addr);
    saveAddrCache(cur);
  }

  // Listen for HX-MailPi-Recent-Addrs response header on any HTMX swap.
  document.addEventListener("htmx:afterRequest", function (ev) {
    var xhr = ev.detail && ev.detail.xhr;
    if (!xhr) return;
    var hdr = xhr.getResponseHeader && xhr.getResponseHeader("HX-MailPi-Recent-Addrs");
    if (!hdr) return;
    hdr.split(",").forEach(function (a) { addToAddrCache(a.trim()); });
  });

  // ---- Token management -----------------------------------------------------
  function getToken() {
    try { return sessionStorage.getItem(TOKEN_KEY) || ""; }
    catch (e) { return ""; }
  }
  function setToken(t) {
    try { sessionStorage.setItem(TOKEN_KEY, t); } catch (e) {}
  }
  function clearToken() { try { sessionStorage.removeItem(TOKEN_KEY); } catch (e) {} }

  async function ensureToken() {
    var existing = getToken();
    if (existing) return existing;
    var resp = await fetch("/ui/compose/token", { credentials: "same-origin" });
    if (!resp.ok) throw new Error("token-fetch-failed:" + resp.status);
    var t = (await resp.text()).trim();
    if (!t) throw new Error("empty-token");
    setToken(t);
    return t;
  }

  async function authedFetch(url, opts) {
    opts = opts || {};
    opts.credentials = "same-origin";
    var headers = opts.headers || {};
    var token = await ensureToken();
    headers["Authorization"] = "Bearer " + token;
    if (opts.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
    opts.headers = headers;
    var resp = await fetch(url, opts);
    if (resp.status === 401) {
      clearToken();
      token = await ensureToken();
      headers["Authorization"] = "Bearer " + token;
      resp = await fetch(url, opts);
    }
    return resp;
  }

  // ---- From-options cache ---------------------------------------------------
  var _fromOptionsCache = null;
  async function loadFromOptions() {
    if (_fromOptionsCache) return _fromOptionsCache;
    var resp = await fetch("/ui/compose/from-options", { credentials: "same-origin" });
    if (!resp.ok) return [];
    var data = await resp.json();
    _fromOptionsCache = data.accounts || [];
    return _fromOptionsCache;
  }

  // ---- Subject helper -------------------------------------------------------
  var REPLY_RE = /^\s*(?:re|fwd?|aw|sv)\s*[:\[\]\s]*/i;
  function cleanSubject(s) {
    s = String(s || "").trim();
    while (true) {
      var n = s.replace(REPLY_RE, "");
      if (n === s) break;
      s = n.trim();
    }
    return s;
  }

  // ---- Toast ----------------------------------------------------------------
  function toast(msg) {
    var t = document.getElementById("compose-toast");
    if (!t) return;
    t.textContent = msg;
    t.hidden = false;
    setTimeout(function () { t.hidden = true; }, 2500);
  }

  // ---- Chip-input -----------------------------------------------------------
  function chipInputSetup(wrap) {
    var input = wrap.querySelector(".compose-chip-text");
    var chips = wrap.querySelector(".compose-chips");
    if (!input || !chips) return;
    function commit() {
      var raw = input.value;
      if (!raw) return;
      raw.split(",").forEach(function (s) {
        var v = s.trim();
        if (v) addChip(wrap, v);
      });
      input.value = "";
    }
    input.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" || ev.key === ",") {
        ev.preventDefault();
        commit();
      } else if (ev.key === "Backspace" && !input.value) {
        var last = chips.querySelector(".compose-chip:last-child");
        if (last) last.remove();
        triggerInputChange(wrap);
      }
    });
    input.addEventListener("blur", commit);
  }

  function addChip(wrap, value) {
    var chips = wrap.querySelector(".compose-chips");
    if (!chips) return;
    var span = document.createElement("span");
    span.className = "compose-chip";
    span.dataset.value = value;
    span.textContent = value;
    var x = document.createElement("button");
    x.type = "button";
    x.className = "compose-chip-x";
    x.textContent = "×";
    x.addEventListener("click", function () {
      span.remove();
      triggerInputChange(wrap);
    });
    span.appendChild(x);
    chips.appendChild(span);
    addToAddrCache(value);
    triggerInputChange(wrap);
  }

  function getChipValues(wrap) {
    return $$(".compose-chip", wrap).map(function (c) { return c.dataset.value; });
  }

  function triggerInputChange(wrap) {
    var ev = new CustomEvent("compose-dirty", { bubbles: true });
    wrap.dispatchEvent(ev);
  }

  // ---- Drag -----------------------------------------------------------------
  function attachDrag(modal) {
    var handle = modal.querySelector(".compose-header");
    if (!handle) return;
    var sx = 0, sy = 0, startBottom = 0, startRight = 0, dragging = false;
    handle.addEventListener("mousedown", function (ev) {
      if (ev.target.closest(".compose-btn")) return; // ignore button clicks
      dragging = true;
      sx = ev.clientX; sy = ev.clientY;
      var rect = modal.getBoundingClientRect();
      startBottom = window.innerHeight - rect.bottom;
      startRight = window.innerWidth - rect.right;
      modal.classList.add("dragging");
      ev.preventDefault();
    });
    document.addEventListener("mousemove", function (ev) {
      if (!dragging) return;
      var dx = ev.clientX - sx;
      var dy = ev.clientY - sy;
      modal.style.bottom = Math.max(0, startBottom - dy) + "px";
      modal.style.right = Math.max(0, startRight - dx) + "px";
    });
    document.addEventListener("mouseup", function () {
      if (!dragging) return;
      dragging = false;
      modal.classList.remove("dragging");
    });
  }

  // ---- Modal state ----------------------------------------------------------
  var openModals = []; // ordered list

  function debounce(fn, ms) {
    var t = null;
    function debounced() {
      var args = arguments;
      if (t) clearTimeout(t);
      t = setTimeout(function () { t = null; fn.apply(null, args); }, ms);
    }
    debounced.flush = function () {
      if (t) { clearTimeout(t); t = null; fn(); }
    };
    return debounced;
  }

  function collectState(modal) {
    return {
      account: modal.querySelector(".compose-from").value || "",
      to: getChipValues(modal.querySelector('.compose-chip-input[data-field="to"]')),
      cc: getChipValues(modal.querySelector('.compose-chip-input[data-field="cc"]')),
      bcc: getChipValues(modal.querySelector('.compose-chip-input[data-field="bcc"]')),
      subject: modal.querySelector(".compose-subject").value || "",
      body: modal.querySelector(".compose-textarea").value || "",
      in_reply_to: modal.dataset.inReplyTo || null,
      references: modal.dataset.refs || null,
    };
  }

  async function autosave(modal) {
    var draftId = modal.dataset.draftId;
    if (!draftId) return;
    var state = collectState(modal);
    if (!state.account) return; // can't save without account
    try {
      var resp = await authedFetch("/api/drafts/" + encodeURIComponent(draftId), {
        method: "PUT",
        body: JSON.stringify(state),
      });
      var status = modal.querySelector(".compose-status");
      if (resp.ok) {
        if (status) status.textContent = "Saved";
      } else if (status) {
        status.textContent = "Save failed (" + resp.status + ")";
      }
    } catch (e) {
      var st = modal.querySelector(".compose-status");
      if (st) st.textContent = "Offline";
    }
  }

  function positionModal(modal, idx) {
    modal.style.right = (DRAFT_OFFSET + idx * 32) + "px";
    modal.style.bottom = "0px";
  }

  function closeModal(modal, opts) {
    opts = opts || {};
    var idx = openModals.indexOf(modal);
    if (idx >= 0) openModals.splice(idx, 1);
    if (modal._autosave && modal._autosave.flush) modal._autosave.flush();
    if (opts.discard && modal.dataset.draftId) {
      authedFetch("/api/drafts/" + encodeURIComponent(modal.dataset.draftId), { method: "DELETE" })
        .catch(function () {});
    }
    modal.remove();
    openModals.forEach(positionModal);
  }

  async function populateFrom(modal, account) {
    var sel = modal.querySelector(".compose-from");
    sel.innerHTML = "";
    var opts = await loadFromOptions();
    if (opts.length === 0) {
      var o = document.createElement("option");
      o.value = ""; o.textContent = "(no accounts)";
      sel.appendChild(o);
      return;
    }
    opts.forEach(function (opt) {
      var o = document.createElement("option");
      o.value = opt.name;
      var pretty = opt.display_name || opt.name;
      var label = opt.email ? (pretty + " <" + opt.email + ">") : pretty;
      if (opt.is_alias) label += " (alias)";
      o.textContent = label;
      if (account && opt.name === account) o.selected = true;
      sel.appendChild(o);
    });
  }

  // ---- Attachments ----------------------------------------------------------
  function formatBytes(n) {
    if (!n) return "0.0 MB";
    var mb = n / (1024 * 1024);
    return mb.toFixed(1) + " MB";
  }

  function updateAttachTotal(modal) {
    var total = (modal._attachments || []).reduce(function (s, a) {
      return s + (a.size || 0);
    }, 0);
    var label = modal.querySelector(".compose-attach-total");
    if (label) {
      label.textContent = formatBytes(total) + " / 25 MB";
    }
    var meta = modal.querySelector(".compose-attach-meta");
    if (meta) {
      meta.classList.remove("warn", "over");
      if (total > ATTACH_HARD_BYTES) meta.classList.add("over");
      else if (total > ATTACH_WARN_BYTES) meta.classList.add("warn");
    }
    var sendBtn = modal.querySelector(".compose-send");
    if (sendBtn) sendBtn.disabled = total > ATTACH_HARD_BYTES;
  }

  function renderChip(modal, att) {
    var list = modal.querySelector(".compose-chips-list");
    if (!list) return null;
    var chip = document.createElement("span");
    chip.className = "compose-attach-chip";
    chip.dataset.id = att.id || "";
    var name = document.createElement("span");
    name.className = "compose-attach-name";
    name.textContent = att.filename || "attachment";
    name.title = att.filename || "";
    var size = document.createElement("span");
    size.className = "compose-attach-size";
    size.textContent = formatBytes(att.size || 0);
    chip.appendChild(name);
    chip.appendChild(size);
    if (att._uploading) {
      var bar = document.createElement("span");
      bar.className = "compose-attach-progress";
      var fill = document.createElement("span");
      fill.className = "compose-attach-progress-fill";
      bar.appendChild(fill);
      chip.appendChild(bar);
      chip._fill = fill;
    } else {
      var x = document.createElement("button");
      x.type = "button";
      x.className = "compose-attach-x";
      x.textContent = "×";
      x.title = "Remove";
      x.addEventListener("click", function () { removeAttachment(modal, att.id); });
      chip.appendChild(x);
    }
    list.appendChild(chip);
    return chip;
  }

  function reRenderChips(modal) {
    var list = modal.querySelector(".compose-chips-list");
    if (!list) return;
    list.innerHTML = "";
    (modal._attachments || []).forEach(function (a) { renderChip(modal, a); });
  }

  async function refreshAttachments(modal) {
    var draftId = modal.dataset.draftId;
    if (!draftId) return;
    try {
      var resp = await authedFetch("/api/drafts/" + encodeURIComponent(draftId) + "/attachments");
      if (!resp.ok) return;
      var data = await resp.json();
      modal._attachments = (data.attachments || []).map(function (a) {
        return {
          id: a.id, filename: a.filename, size: a.size,
          content_type: a.content_type,
        };
      });
      reRenderChips(modal);
      updateAttachTotal(modal);
    } catch (e) {}
  }

  async function uploadOne(modal, file) {
    var draftId = modal.dataset.draftId;
    if (!draftId || !file) return;
    var current = (modal._attachments || []).reduce(function (s, a) {
      return s + (a.size || 0);
    }, 0);
    if (current + file.size > ATTACH_HARD_BYTES) {
      toast("Attachment exceeds 25 MB limit");
      return;
    }
    var pending = {
      id: "pending-" + Math.random().toString(36).slice(2),
      filename: file.name || "attachment",
      size: file.size,
      _uploading: true,
    };
    (modal._attachments = modal._attachments || []).push(pending);
    reRenderChips(modal);
    updateAttachTotal(modal);
    var chip = modal.querySelector('.compose-attach-chip[data-id="' + pending.id + '"]');
    var token;
    try { token = await ensureToken(); } catch (e) {
      removeFromState(modal, pending.id);
      reRenderChips(modal);
      updateAttachTotal(modal);
      toast("Upload failed (auth)");
      return;
    }
    var fd = new FormData();
    fd.append("files", file, file.name || "attachment");
    await new Promise(function (resolve) {
      var xhr = new XMLHttpRequest();
      xhr.open("POST", "/api/drafts/" + encodeURIComponent(draftId) + "/attachments");
      xhr.setRequestHeader("Authorization", "Bearer " + token);
      if (xhr.upload) {
        xhr.upload.addEventListener("progress", function (ev) {
          if (!ev.lengthComputable) return;
          if (chip && chip._fill) {
            var pct = (ev.loaded / ev.total) * 100;
            chip._fill.style.width = Math.min(100, pct).toFixed(1) + "%";
          }
        });
      }
      xhr.onload = function () {
        try {
          if (xhr.status >= 200 && xhr.status < 300) {
            var data = JSON.parse(xhr.responseText || "{}");
            var saved = (data.attachments || [])[0];
            if (saved) {
              // Replace the pending entry with the canonical row.
              var i = (modal._attachments || []).findIndex(function (a) { return a.id === pending.id; });
              if (i >= 0) {
                modal._attachments[i] = {
                  id: saved.id,
                  filename: saved.filename,
                  size: saved.size,
                  content_type: saved.content_type,
                };
              }
              reRenderChips(modal);
              updateAttachTotal(modal);
              if (saved.warn_size) toast("Large attachment (>20 MB)");
            }
          } else {
            removeFromState(modal, pending.id);
            reRenderChips(modal);
            updateAttachTotal(modal);
            var detail = "";
            try { detail = (JSON.parse(xhr.responseText || "{}").detail) || ""; } catch (e) {}
            toast("Upload failed: " + (detail || xhr.status));
          }
        } finally {
          resolve();
        }
      };
      xhr.onerror = function () {
        removeFromState(modal, pending.id);
        reRenderChips(modal);
        updateAttachTotal(modal);
        toast("Upload failed (network)");
        resolve();
      };
      xhr.send(fd);
    });
  }

  function removeFromState(modal, attachId) {
    if (!modal._attachments) return;
    modal._attachments = modal._attachments.filter(function (a) { return a.id !== attachId; });
  }

  async function removeAttachment(modal, attachId) {
    var draftId = modal.dataset.draftId;
    if (!draftId || !attachId) return;
    try {
      var resp = await authedFetch(
        "/api/drafts/" + encodeURIComponent(draftId) + "/attachments/" + encodeURIComponent(attachId),
        { method: "DELETE" }
      );
      if (resp.ok || resp.status === 204 || resp.status === 404) {
        removeFromState(modal, attachId);
        reRenderChips(modal);
        updateAttachTotal(modal);
      } else {
        toast("Remove failed (" + resp.status + ")");
      }
    } catch (e) {
      toast("Remove failed");
    }
  }

  function wireAttachments(modal) {
    var drop = modal.querySelector(".compose-drop");
    var input = modal.querySelector(".compose-file-input");
    var browse = modal.querySelector(".compose-browse");
    if (!drop || !input) return;
    modal._attachments = modal._attachments || [];

    function pick(files) {
      if (!files || !files.length) return;
      Array.prototype.forEach.call(files, function (f) { uploadOne(modal, f); });
    }

    if (browse) {
      browse.addEventListener("click", function (ev) {
        ev.preventDefault();
        input.click();
      });
    }
    drop.addEventListener("click", function (ev) {
      if (ev.target.closest(".compose-browse")) return;
      input.click();
    });
    drop.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        input.click();
      }
    });
    input.addEventListener("change", function () {
      pick(input.files);
      input.value = "";
    });
    drop.addEventListener("dragover", function (ev) {
      ev.preventDefault();
      drop.classList.add("dragover");
    });
    drop.addEventListener("dragleave", function () {
      drop.classList.remove("dragover");
    });
    drop.addEventListener("drop", function (ev) {
      ev.preventDefault();
      drop.classList.remove("dragover");
      pick(ev.dataTransfer && ev.dataTransfer.files);
    });
    // Block the browser's default open-file behavior on stray drops over the
    // whole modal (without this, missing the drop zone navigates away).
    modal.addEventListener("dragover", function (ev) { ev.preventDefault(); });
    modal.addEventListener("drop", function (ev) { ev.preventDefault(); });
    updateAttachTotal(modal);
  }

  async function open(opts) {
    opts = opts || {};
    if (openModals.length >= MAX_MODALS) {
      toast("Maximum " + MAX_MODALS + " compose windows open");
      return;
    }
    var stack = document.getElementById("compose-stack");
    var tmpl = document.getElementById("compose-modal-template");
    if (!stack || !tmpl) {
      console.warn("compose: stack/template missing");
      return;
    }
    var node = tmpl.content.firstElementChild.cloneNode(true);
    stack.appendChild(node);
    var draftId = opts.draft_id || uuid();
    node.dataset.draftId = draftId;
    if (opts.in_reply_to) node.dataset.inReplyTo = opts.in_reply_to;
    if (opts.references) node.dataset.refs = opts.references;

    // Wire chip inputs.
    $$(".compose-chip-input", node).forEach(chipInputSetup);

    // Pre-populate.
    await populateFrom(node, opts.account);
    (opts.to || []).forEach(function (a) {
      addChip(node.querySelector('.compose-chip-input[data-field="to"]'), a);
    });
    (opts.cc || []).forEach(function (a) {
      addChip(node.querySelector('.compose-chip-input[data-field="cc"]'), a);
    });
    (opts.bcc || []).forEach(function (a) {
      addChip(node.querySelector('.compose-chip-input[data-field="bcc"]'), a);
    });
    if ((opts.cc || []).length) node.querySelector(".compose-cc-row").hidden = false;
    if ((opts.bcc || []).length) node.querySelector(".compose-bcc-row").hidden = false;
    node.querySelector(".compose-subject").value = opts.subject || "";
    node.querySelector(".compose-textarea").value = opts.body || "";

    // Autosave.
    var saver = debounce(function () { autosave(node); }, AUTOSAVE_MS);
    node._autosave = saver;
    node.addEventListener("input", saver);
    node.addEventListener("compose-dirty", saver);
    node.addEventListener("blur", function () { saver.flush(); }, true);

    // Header buttons.
    node.querySelector(".compose-close").addEventListener("click", function () {
      saver.flush();
      closeModal(node);
    });
    node.querySelector(".compose-discard").addEventListener("click", function () {
      if (!confirm("Discard this draft?")) return;
      closeModal(node, { discard: true });
    });
    node.querySelector(".compose-min").addEventListener("click", function () {
      node.classList.toggle("minimized");
    });
    node.querySelector(".compose-max").addEventListener("click", function () {
      node.classList.toggle("maximized");
    });
    node.querySelector(".compose-cc-toggle").addEventListener("click", function () {
      var cc = node.querySelector(".compose-cc-row");
      var bcc = node.querySelector(".compose-bcc-row");
      var on = cc.hidden;
      cc.hidden = !on; bcc.hidden = !on;
    });
    node.querySelector(".compose-send").addEventListener("click", async function () {
      saver.flush();
      var btn = node.querySelector(".compose-send");
      btn.disabled = true;
      var status = node.querySelector(".compose-status");
      var errBox = node.querySelector(".compose-error");
      errBox.hidden = true; errBox.textContent = "";
      try {
        // Ensure latest state is persisted, then send.
        await autosave(node);
        var resp = await authedFetch("/api/drafts/" + encodeURIComponent(draftId) + "/send", {
          method: "POST",
        });
        if (resp.ok) {
          toast("Sent");
          closeModal(node);
        } else {
          var detail;
          try { detail = (await resp.json()).detail || resp.statusText; }
          catch (e) { detail = resp.statusText; }
          errBox.textContent = "Send failed: " + JSON.stringify(detail);
          errBox.hidden = false;
          if (status) status.textContent = "";
        }
      } catch (e) {
        errBox.textContent = "Send failed: " + e.message;
        errBox.hidden = false;
      } finally {
        btn.disabled = false;
      }
    });

    attachDrag(node);
    wireAttachments(node);
    // If we're resuming an existing draft, hydrate any staged attachments.
    if (opts.draft_id) {
      refreshAttachments(node);
    }
    openModals.push(node);
    positionModal(node, openModals.length - 1);
    // Focus subject if reply, else To.
    setTimeout(function () {
      var target = (opts.to && opts.to.length)
        ? node.querySelector(".compose-textarea")
        : node.querySelector('.compose-chip-input[data-field="to"] .compose-chip-text');
      if (target && target.focus) target.focus();
    }, 30);
    return node;
  }

  async function openFromDraft(draftId) {
    try {
      var resp = await authedFetch("/api/drafts/" + encodeURIComponent(draftId));
      if (!resp.ok) { toast("Could not load draft"); return; }
      var d = await resp.json();
      return open({
        draft_id: d.id,
        account: d.account,
        to: d.to || [],
        cc: d.cc || [],
        bcc: d.bcc || [],
        subject: d.subject || "",
        body: d.body || "",
        in_reply_to: d.in_reply_to,
        references: d.references,
      });
    } catch (e) {
      toast("Could not load draft");
    }
  }

  function quoteBody(env) {
    var date = env.date || "";
    var from = env.from || "";
    var body = env.body || "";
    var quoted = body.split(/\r?\n/).map(function (l) { return "> " + l; }).join("\n");
    return "\n\nOn " + date + ", " + from + " wrote:\n" + quoted;
  }

  function reply(env) {
    return open({
      account: env.account,
      to: [env.from_addr || env.from].filter(Boolean),
      subject: "Re: " + cleanSubject(env.subject || ""),
      in_reply_to: env.message_id || env.id,
      references: env.references || env.message_id || env.id,
      body: quoteBody(env),
    });
  }

  function replyAll(env) {
    var self = (env.self_email || "").toLowerCase();
    var recips = [].concat(env.to || []).concat(env.cc || []);
    recips = recips
      .map(function (a) { return String(a || "").trim(); })
      .filter(function (a) { return a && a.toLowerCase() !== self; });
    var to = [env.from_addr || env.from].filter(Boolean);
    var cc = recips.filter(function (a) {
      return a.toLowerCase() !== (to[0] || "").toLowerCase();
    });
    return open({
      account: env.account,
      to: to,
      cc: cc,
      subject: "Re: " + cleanSubject(env.subject || ""),
      in_reply_to: env.message_id || env.id,
      references: env.references || env.message_id || env.id,
      body: quoteBody(env),
    });
  }

  function forward(env) {
    var subject = env.subject || "";
    var fwdHeader =
      "---------- Forwarded message ----------\n" +
      "From: " + (env.from || "") + "\n" +
      "Date: " + (env.date || "") + "\n" +
      "Subject: " + subject + "\n" +
      "To: " + (Array.isArray(env.to) ? env.to.join(", ") : (env.to || "")) + "\n\n" +
      (env.body || "");
    return open({
      account: env.account,
      to: [],
      subject: "Fwd: " + cleanSubject(subject),
      body: fwdHeader,
    });
  }

  // Public API.
  window.mailpiCompose = {
    open: open,
    openFromDraft: openFromDraft,
    reply: reply,
    replyAll: replyAll,
    forward: forward,
    cleanSubject: cleanSubject,
  };

  // Wire the topbar Compose button if it exists on this page.
  document.addEventListener("DOMContentLoaded", function () {
    var btns = document.querySelectorAll(".topbar-compose, [data-compose-trigger]");
    btns.forEach(function (b) {
      b.addEventListener("click", function (ev) {
        ev.preventDefault();
        open({});
      });
    });
  });
})();
