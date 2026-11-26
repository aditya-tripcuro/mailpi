"""Maildir-backed reads for the Gmail accounts.

Serves envelope lists and message bodies straight from the local mbsync mirror
on disk instead of a live ``himalaya envelope list`` IMAP round-trip. This
removes the Gmail-throttle dependency from the hot read path — a bulk fan-out of
live ``envelope list`` calls per account (every mbsync, ~2 min) is what tripped
Gmail's ``[THROTTLED]`` and wedged the app. Reads here never touch Gmail; only
mbsync does.

Why not the SQLite ``messages`` index? That index dedups by Message-ID across
the whole store (correct for full-text *search*), but Gmail files every message
into INBOX *and* ``[Gmail]/All Mail`` *and* ``[Gmail]/Important`` — so a
per-folder listing off the index is missing whichever copies lost the dedup
(observed on a real install: an INBOX with 847 messages on disk, 0 in the index). The maildir
folder is the authoritative per-folder source. himalaya's own maildir backend
is avoided because it parses *every* file per call (~13 s/page on the Pi); we
scan filenames only, order by IMAP UID, and parse just the requested page.

Scope: **reads** for any account whose mail lives in a Gmail maildir — the real
Gmail-IMAP accounts and their ``type=maildir`` send-as aliases (mapped to the
parent's maildir via ``alias_of``). Writes — flag / move / expunge — stay on the
live IMAP path in ``mailpi.himalaya`` (an alias mutates via its parent, see
``write_account``); sending/drafts keep the alias identity.

Identity invariant: the envelope ``id`` is the message's IMAP **UID**, which
mbsync/isync encodes in every maildir filename as ``,U=<uid>``. That is exactly
the id the himalaya-IMAP backend used, so ``read_message`` / ``flag_message`` /
``get_attachment`` and every URL/template are unchanged. Set
``MAILPI_INDEX_READS=0`` to disable and fall back to live IMAP everywhere.
"""
import os
import re
from email.parser import BytesParser
from email.policy import default as _default_policy
from email.utils import parseaddr
from pathlib import Path

from . import maildir

_ENABLED = os.environ.get("MAILPI_INDEX_READS", "1").strip().lower() not in (
    "0", "false", "no", "off",
)

# mbsync/isync writes the IMAP UID into the maildir filename as ",U=<uid>", and
# maildir.message_key() keeps everything before the ":2,<flags>" info section,
# so maildir_key ends with ",U=<uid>". Anchor the match to the end of the key.
_UID_RE = re.compile(r",U=(\d+)$")

# Maildir info-flag letters -> lowercase names matching himalaya's flag vocab.
# mailpi.ui.routes._flag_set lowercases; _envelope_view checks "seen"/"flagged".
_FLAG_LETTERS = {
    "S": "seen",
    "F": "flagged",
    "R": "answered",
    "D": "draft",
    "T": "deleted",
    "P": "passed",
}


def uid_from_maildir_key(key: str | None) -> str | None:
    if not key:
        return None
    m = _UID_RE.search(key)
    return m.group(1) if m else None


# ---------------------------------------------------------------------------
# Account resolution: a type=maildir alias (e.g. work-alias) is a send-as
# identity on its parent's Gmail mailbox and points root-dir at the parent's
# maildir, so its mail lives under the parent account on disk.
# ---------------------------------------------------------------------------


def _effective_account(account: str) -> tuple[str, dict | None]:
    """Resolve ``account`` to the account whose maildir actually holds its mail,
    and return ``(name, row)``. For an alias that's the parent; ``row`` is the
    resolved account's row so callers can check ``imap_host``."""
    from . import accounts as accounts_mod

    row = accounts_mod.get_account(account)
    if row is None:
        return account, None
    parent = row.get("alias_of")
    if parent:
        return parent, accounts_mod.get_account(parent)
    return account, row


def _index_account(account: str) -> str:
    """Just the effective account name (alias → parent), for on-disk lookups."""
    return _effective_account(account)[0]


def is_index_backed(account: str) -> bool:
    """True iff ``account``'s mail should be read from the local maildir mirror:
    it (or, for an alias, its parent) is a Gmail account with a maildir on
    disk."""
    if not _ENABLED:
        return False
    eff, row = _effective_account(account)
    if not row:
        return False
    if (row.get("imap_host") or "").strip().lower() != "imap.gmail.com":
        return False
    return (maildir.MAILDIR_ROOT / eff).is_dir()


def write_account(account: str) -> str:
    """Account name to use for a live-IMAP mutation (flag/move/expunge). For an
    index-backed alias that's the parent Gmail-IMAP account, so the UID-based
    flag/move resolves against the real mailbox; otherwise the account itself.
    (Sending/drafts must NOT use this — they send from the alias identity.)"""
    if not _ENABLED:
        return account
    eff, row = _effective_account(account)
    if eff != account and row and (row.get("imap_host") or "").strip().lower() == "imap.gmail.com":
        return eff
    return account


# ---------------------------------------------------------------------------
# Folder <-> disk mapping and folder scanning.
# ---------------------------------------------------------------------------


def _disk_folder(folder: str) -> str:
    """himalaya-style folder name ("[Gmail]/All Mail") -> on-disk Maildir++ dir
    ("[Gmail].All Mail"). Inverse of maildir.disk_to_himalaya_folder."""
    if not folder or folder == "INBOX":
        return "INBOX"
    return folder.replace("/", ".")


def _info_flags(filename: str, in_new: bool) -> list[str]:
    # new/ holds freshly-delivered, unseen mail and carries no ":2,<flags>".
    if in_new:
        return []
    parts = filename.split(":2,", 1)
    if len(parts) != 2:
        return []
    return [_FLAG_LETTERS[c] for c in parts[1] if c in _FLAG_LETTERS]


def _scan_folder(account: str, disk_folder: str) -> list[dict]:
    """One entry per message file in ``<account>/<disk_folder>`` (cur/ + new/):
    ``{uid, sort, flags, path}``. Names only — no file reads."""
    folder_dir = maildir.MAILDIR_ROOT / account / disk_folder
    items: list[dict] = []
    for sub in ("cur", "new"):
        d = folder_dir / sub
        if not d.is_dir():
            continue
        in_new = sub == "new"
        try:
            with os.scandir(d) as it:
                for entry in it:
                    name = entry.name
                    uid = uid_from_maildir_key(maildir.message_key(name))
                    items.append({
                        "uid": uid,
                        # IMAP UID ascends with arrival, so UID desc == newest
                        # first. Files without a UID (rare: local drafts) sort
                        # to the bottom.
                        "sort": int(uid) if (uid and uid.isdigit()) else -1,
                        "flags": _info_flags(name, in_new),
                        "path": entry.path,
                    })
        except OSError:
            continue
    return items


def _find_by_uid(account: str, disk_folder: str, uid: str) -> Path | None:
    folder_dir = maildir.MAILDIR_ROOT / account / disk_folder
    target = str(uid)
    for sub in ("cur", "new"):
        d = folder_dir / sub
        if not d.is_dir():
            continue
        try:
            with os.scandir(d) as it:
                for entry in it:
                    if uid_from_maildir_key(maildir.message_key(entry.name)) == target:
                        return Path(entry.path)
        except OSError:
            continue
    return None


def _split_addr(text: str | None) -> dict:
    name, addr = parseaddr(text or "")
    if not name and not addr:
        return {"name": "", "addr": (text or "").strip()}
    return {"name": name, "addr": addr}


def _parse_headers(path: str) -> dict:
    """Read just the RFC822 headers we need for an envelope row (stops at the
    blank line before the body, so it doesn't slurp large messages)."""
    try:
        with open(path, "rb") as fh:
            msg = BytesParser(policy=_default_policy).parse(fh, headersonly=True)
    except OSError:
        return {}
    return {
        "from": str(msg["From"] or ""),
        "to": str(msg["To"] or ""),
        "subject": str(msg["Subject"] or ""),
        "date": str(msg["Date"] or ""),
    }


# ---------------------------------------------------------------------------
# Public read API — same shapes mailpi.himalaya returns.
# ---------------------------------------------------------------------------


def list_folders(account: str) -> list[dict] | None:
    """Folder list from the on-disk mbsync mirror, in the ``[{"name": ...}]``
    shape ``himalaya.list_folders`` returns. ``None`` if no maildir on disk."""
    account = _index_account(account)
    names = [
        maildir.disk_to_himalaya_folder(disk_folder)
        for disk_folder, _dir in maildir.iter_folders(account)
    ]
    if not names:
        return None
    return [{"name": n} for n in names]


def list_envelopes(
    account: str,
    folder: str = "INBOX",
    page: int = 1,
    size: int = 50,
    query: str | None = None,
) -> list[dict] | None:
    """Envelope page for ``account``/``folder`` from the maildir folder, newest
    (highest IMAP UID) first, in the dict shape ``himalaya.list_envelopes``
    returns.

    Returns ``None`` to signal "fall back to live IMAP": a non-empty ``query``
    (search is served by live IMAP / the FTS search feature, not folder scan) or
    a folder that isn't on disk."""
    account = _index_account(account)
    if query:
        return None
    try:
        size_i = max(1, int(size))
        page_i = max(1, int(page))
    except (TypeError, ValueError):
        size_i, page_i = 50, 1
    disk_folder = _disk_folder(folder)
    if not (maildir.MAILDIR_ROOT / account / disk_folder).is_dir():
        return None
    items = _scan_folder(account, disk_folder)
    items.sort(key=lambda x: x["sort"], reverse=True)
    offset = (page_i - 1) * size_i
    envelopes: list[dict] = []
    for it in items[offset:offset + size_i]:
        hdr = _parse_headers(it["path"])
        frm = _split_addr(hdr.get("from"))
        envelopes.append({
            "id": it["uid"] or "",
            "from": frm,
            "from_name": frm["name"],
            "from_addr": frm["addr"],
            "to": hdr.get("to") or "",
            "subject": hdr.get("subject") or "",
            "date": hdr.get("date") or "",
            "flags": it["flags"],
            "snippet": "",
        })
    return envelopes


def resolve_eml_path(account: str, folder: str, uid: str) -> Path | None:
    """Absolute on-disk .eml path for (account, folder, IMAP uid), or None."""
    account = _index_account(account)
    return _find_by_uid(account, _disk_folder(folder), uid)


def read_message(account: str, message_id: str, folder: str = "INBOX") -> dict | None:
    """Parse a message body from disk. ``message_id`` is the IMAP UID. Returns
    ``None`` if the message can't be located (caller falls back to IMAP)."""
    from . import himalaya

    path = resolve_eml_path(account, folder, message_id)
    if path is None:
        return None
    try:
        raw = path.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None
    return himalaya._parse_message(raw, message_id)
