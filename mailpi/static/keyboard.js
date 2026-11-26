/* mailpi keyboard shortcuts — plan §2.5.7
 * Gmail-compatible single-key + g-prefix shortcuts. Defensive: missing
 * endpoints / missing window.mailpiCompose log a warning but don't break
 * j/k navigation. Skips when typing in inputs / contentEditable / open
 * compose modal.
 */
(function () {
  if (window.mailpiKeyboard) return;
  var G_TIMEOUT_MS = 1500;
  var pendingG = false;
  var gTimer = null;

  function activeAccount() {
    var b = document.body && document.body.getAttribute("data-active-account");
    if (b) return b;
    var link = document.querySelector(".tree-account.selected .tree-account-link, .tree-account-link");
    if (link) {
      var m = (link.getAttribute("href") || "").match(/account=([^&]+)/);
      if (m) return decodeURIComponent(m[1]);
    }
    return "";
  }

  function isTypingTarget(t) {
    if (!t) return false;
    var tag = (t.tagName || "").toUpperCase();
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
    if (t.isContentEditable) return true;
    return false;
  }

  function composeOpen() {
    return !!document.querySelector(".compose-modal:not(.minimized)");
  }

  function selectedRow() {
    return document.querySelector(".env-row.selected, .env-row.is-selected");
  }

  function rowMessageId(row) {
    return row && row.getAttribute("data-message-id");
  }

  function selectRow(row) {
    if (!row) return;
    document.querySelectorAll(".env-row.selected").forEach(function (r) { r.classList.remove("selected"); });
    row.classList.add("selected");
    if (row.scrollIntoView) row.scrollIntoView({ block: "nearest" });
  }

  function navigateRow(dir) {
    var rows = Array.prototype.slice.call(document.querySelectorAll(".env-row"));
    if (!rows.length) return;
    var cur = selectedRow();
    var idx = cur ? rows.indexOf(cur) : -1;
    var next = dir > 0 ? Math.min(rows.length - 1, idx + 1) : Math.max(0, idx - 1);
    if (idx < 0 && dir > 0) next = 0;
    selectRow(rows[next]);
  }

  function openSelected() {
    var row = selectedRow(); if (!row) return;
    try { row.click(); } catch (e) {}
  }

  async function authedPost(url, payload) {
    try {
      var headers = { "Content-Type": "application/json" };
      var token = sessionStorage.getItem("mailpi-compose-token");
      if (!token) {
        var tr = await fetch("/ui/compose/token", { credentials: "same-origin" });
        if (tr.ok) { token = (await tr.text()).trim(); sessionStorage.setItem("mailpi-compose-token", token); }
      }
      if (token) headers["Authorization"] = "Bearer " + token;
      var resp = await fetch(url, { method: "POST", credentials: "same-origin", headers: headers, body: JSON.stringify(payload) });
      return resp.ok;
    } catch (e) { console.warn("mailpi-kbd post failed", url, e); return false; }
  }

  async function doMove(id, target) {
    return authedPost("/api/messages/" + encodeURIComponent(id) + "/move", { account: activeAccount(), folder: target });
  }
  async function doTrash(id) {
    var ok = await authedPost("/api/messages/" + encodeURIComponent(id) + "/trash", { account: activeAccount() });
    if (!ok) ok = await doMove(id, "[Gmail]/Trash");
    return ok;
  }
  async function doSpam(id) {
    var ok = await authedPost("/api/messages/" + encodeURIComponent(id) + "/spam", { account: activeAccount() });
    if (!ok) ok = await doMove(id, "[Gmail]/Spam");
    return ok;
  }
  async function doArchive(id) { return doMove(id, "[Gmail]/All Mail"); }
  async function doStarToggle(row, id) {
    var cur = row.getAttribute("data-starred") === "1" || row.classList.contains("starred");
    var ok = await authedPost("/api/messages/" + encodeURIComponent(id) + "/flag",
      { account: activeAccount(), flag: "flagged", value: !cur });
    if (ok) {
      row.setAttribute("data-starred", cur ? "0" : "1");
      var star = row.querySelector(".env-star");
      if (star) { star.classList.toggle("starred", !cur); star.textContent = cur ? "☆" : "★"; }
    }
  }

  function getMessagePayload() {
    var actions = document.querySelector(".msg-actions[data-message-payload]");
    if (!actions) return null;
    try { return JSON.parse(actions.getAttribute("data-message-payload")); } catch (e) { return null; }
  }

  function gotoFolder(folderName) {
    var acct = activeAccount();
    var qs = "folder=" + encodeURIComponent(folderName);
    if (acct) qs = "account=" + encodeURIComponent(acct) + "&" + qs;
    window.location.href = "/ui/inbox?" + qs;
  }

  function findFolderByHint(hint) {
    var lower = hint.toLowerCase();
    var links = document.querySelectorAll(".tree-folder a");
    for (var i = 0; i < links.length; i++) {
      var t = (links[i].textContent || "").trim().toLowerCase();
      if (t === lower || t.indexOf(lower) >= 0) return links[i].textContent.trim();
    }
    return null;
  }

  function showHelp() {
    var dlg = document.getElementById("kbd-help");
    if (dlg && typeof dlg.showModal === "function") { try { dlg.showModal(); } catch (e) { dlg.setAttribute("open", ""); } }
    else if (dlg) dlg.setAttribute("open", "");
  }

  document.addEventListener("keydown", function (ev) {
    if (ev.metaKey || ev.ctrlKey || ev.altKey) return;
    if (isTypingTarget(ev.target) || composeOpen()) return;
    var k = ev.key;
    // g-prefix
    if (pendingG) {
      pendingG = false; if (gTimer) { clearTimeout(gTimer); gTimer = null; }
      if (k === "i") { ev.preventDefault(); gotoFolder("INBOX"); return; }
      if (k === "d") { ev.preventDefault(); gotoFolder(findFolderByHint("Drafts") || "Drafts"); return; }
      if (k === "s") { ev.preventDefault(); gotoFolder(findFolderByHint("Sent") || "Sent"); return; }
      return;
    }
    if (k === "g") { pendingG = true; gTimer = setTimeout(function () { pendingG = false; }, G_TIMEOUT_MS); ev.preventDefault(); return; }
    if (k === "?") { ev.preventDefault(); showHelp(); return; }
    if (k === "/") { ev.preventDefault(); var s = document.querySelector(".topbar-search input, .search input"); if (s) s.focus(); return; }
    if (k === "j") { ev.preventDefault(); navigateRow(+1); return; }
    if (k === "k") { ev.preventDefault(); navigateRow(-1); return; }
    if (k === "o" || k === "Enter") { ev.preventDefault(); openSelected(); return; }
    if (k === "c") { ev.preventDefault(); if (window.mailpiCompose && window.mailpiCompose.open) window.mailpiCompose.open({}); else { var b = document.querySelector("[data-compose-trigger]"); if (b) b.click(); } return; }
    var row = selectedRow(); var id = rowMessageId(row);
    if (k === "e" && id) { ev.preventDefault(); doArchive(id); return; }
    if (k === "#" && id) { ev.preventDefault(); doTrash(id); return; }
    if (k === "!" && id) { ev.preventDefault(); doSpam(id); return; }
    if (k === "s" && row && id) { ev.preventDefault(); doStarToggle(row, id); return; }
    if (k === "r" || k === "a" || k === "f") {
      var p = getMessagePayload(); if (!p) return;
      if (!window.mailpiCompose) { console.warn("mailpi-kbd: window.mailpiCompose missing"); return; }
      ev.preventDefault();
      if (k === "r") window.mailpiCompose.reply(p);
      else if (k === "a") window.mailpiCompose.replyAll(p);
      else if (k === "f") window.mailpiCompose.forward(p);
      return;
    }
  });

  // Close help on backdrop click.
  document.addEventListener("click", function (ev) {
    var dlg = document.getElementById("kbd-help");
    if (dlg && dlg.open && ev.target === dlg) { try { dlg.close(); } catch (e) { dlg.removeAttribute("open"); } }
  });

  window.mailpiKeyboard = { showHelp: showHelp };
})();
