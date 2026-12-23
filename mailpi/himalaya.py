import asyncio
import copy
import email
import json
import os
import re
import time
from email.message import EmailMessage
from email.policy import default as _default_policy
from email.utils import formataddr


class HimalayaError(Exception):
    def __init__(self, stderr: str, returncode: int):
        super().__init__(stderr)
        self.stderr = stderr
        self.returncode = returncode


# ---------------------------------------------------------------------------
# Concurrency + timeout guard for the himalaya subprocess.
#
# Every himalaya IMAP call opens a connection to Gmail. Gmail rate-limits
# simultaneous IMAP connections/requests per account and, once tripped, replies
# with a `[THROTTLED]` marker and stalls — himalaya then blocks indefinitely.
# Without the cap below, background fan-out (classify/summarise across all
# accounts) plus cache stampedes spawned unbounded concurrent himalaya
# processes, tripping the throttle; and without a timeout those stalled
# processes never died, so they piled up (observed: 20+ stuck for minutes) and
# the app could not recover on its own. The semaphore keeps concurrency well
# under Gmail's per-account limit; the timeout ensures a stalled call fails
# fast and frees its slot instead of wedging forever.
# ---------------------------------------------------------------------------
_MAX_CONCURRENCY = max(1, int(os.environ.get("MAILPI_HIMALAYA_CONCURRENCY", "4")))
_RUN_TIMEOUT = float(os.environ.get("MAILPI_HIMALAYA_TIMEOUT", "45"))
_run_sem = asyncio.Semaphore(_MAX_CONCURRENCY)


async def _run(*argv: str, stdin: bytes | None = None) -> bytes:
    async with _run_sem:
        return await _run_unguarded(*argv, stdin=stdin)


async def _run_unguarded(*argv: str, stdin: bytes | None = None) -> bytes:
    proc = await asyncio.create_subprocess_exec(
        "himalaya",
        *argv,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(
            proc.communicate(input=stdin), timeout=_RUN_TIMEOUT
        )
    except (asyncio.TimeoutError, TimeoutError):
        # Kill the stalled process so it can't accumulate as a zombie holding
        # an IMAP connection open (which would deepen Gmail's throttle).
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        try:
            await proc.wait()
        except ProcessLookupError:
            pass
        raise HimalayaError(
            f"himalaya timed out after {_RUN_TIMEOUT:g}s: himalaya {' '.join(argv)}",
            124,
        )
    err_text = err.decode("utf-8", errors="replace")
    # himalaya 1.x exits 0 even on fatal errors — notably an unparseable
    # `envelope list` search query: it writes a line starting with "Error:"
    # to stderr and produces no stdout. Trusting the exit code alone lets that
    # empty output reach json.loads() as a misleading "Expecting value" crash.
    # Treat a himalaya "Error:" line as failure regardless of return code.
    # (Benign WARN lines are timestamp-prefixed, so they never match.)
    himalaya_errored = any(
        line.lstrip().startswith("Error:") for line in err_text.splitlines()
    )
    if proc.returncode != 0 or himalaya_errored:
        raise HimalayaError(err_text, proc.returncode or 1)
    return out


def _json(data: bytes):
    return json.loads(data.decode("utf-8"))


# ---------------------------------------------------------------------------
# Envelope-list cache (Phase 4+ roadmap, Phase 4).
#
# `himalaya envelope list` is an IMAP round-trip — measured at 2-3s on the Pi
# while every local endpoint answers in <50ms. We cache results briefly.
#
# This does NOT hide freshness: new mail only lands via mbsync (every 2 min,
# whose sync-hook clears the cache), and every himalaya mutation here
# (flag/move/expunge) clears the whole cache. The TTL is only a backstop for
# the case where neither has happened. Set MAILPI_ENVCACHE_TTL=0 to disable.
# ---------------------------------------------------------------------------

_ENVCACHE_TTL = float(os.environ.get("MAILPI_ENVCACHE_TTL", "60"))
_envcache: dict[tuple, tuple[float, list]] = {}


def _invalidate_envelope_cache() -> None:
    """Drop every cached envelope list. Called after any himalaya mutation
    and (via the sync-hook) on every mbsync completion."""
    _envcache.clear()


def _build_rfc822(
    from_addr: str,
    to: list[str] | str,
    subject: str,
    body: str,
    in_reply_to: str | None = None,
    display_name: str = "",
) -> bytes:
    msg = EmailMessage()
    msg["From"] = formataddr((display_name, from_addr)) if display_name else from_addr
    msg["To"] = ", ".join(to) if isinstance(to, list) else to
    msg["Subject"] = subject
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)
    return msg.as_string().encode("utf-8")


def _resolve_from(account: str) -> tuple[str, str]:
    """Return (email, display_name) for ``account`` from the local DB.

    Authoritative — bypasses the himalaya account-list round-trip used in v1.
    Display name comes straight from the accounts row, so per-alias custom
    "send as" names (e.g. 'Jane from Example Co') appear in the From header.
    """
    from . import accounts as accounts_mod

    row = accounts_mod.get_account(account)
    if row is None:
        raise HimalayaError(f"account not found: {account}", 1)
    addr = row.get("email") or ""
    if not addr:
        raise HimalayaError(f"account {account} has no email", 1)
    return addr, row.get("display_name") or ""


async def _resolve_email(account: str) -> str:
    # Retained for callers that only want the address; delegates to _resolve_from.
    addr, _ = _resolve_from(account)
    return addr


async def list_accounts() -> list[dict]:
    out = await _run("account", "list", "-o", "json")
    data = _json(out)
    if isinstance(data, dict) and "accounts" in data:
        return data["accounts"]
    return data


async def list_folders(account: str) -> list[dict]:
    # Local-index fast path: enumerate folders from the on-disk mbsync mirror
    # instead of a live IMAP `folder list`. Falls through if none on disk.
    from . import indexmail
    if indexmail.is_index_backed(account):
        # Maildir scans are blocking disk I/O (seconds on SD for a big
        # folder) — keep them off the event loop.
        idx_folders = await asyncio.to_thread(indexmail.list_folders, account)
        if idx_folders is not None:
            return idx_folders
    out = await _run("folder", "list", "-a", account, "-o", "json")
    data = _json(out)
    if isinstance(data, dict) and "folders" in data:
        return data["folders"]
    return data


# ---------------------------------------------------------------------------
# Query translation (shared by the UI, HTTP API, and MCP server).
#
# himalaya's `envelope list` filter grammar is space-separated conditions
# (`from <pat>`, `subject <pat>`, `before|after|date <yyyy-mm-dd>`, ...) joined
# by `and`/`or`/`not`. Callers — LLM agents especially — tend to send IMAP- or
# Gmail-style colon syntax (`from:foo`) or relative windows (`since:"1h"`),
# which himalaya cannot parse and rejects. `translate_query` maps the
# recognizable shortcuts to himalaya syntax and returns `TRANSLATE_DROP` for
# anything it cannot express. Callers fail loud on a drop: `list_envelopes`
# raises UnsupportedQueryError (the UI renders its dropped-query notice
# instead of silently searching an unfiltered inbox).
# ---------------------------------------------------------------------------

TRANSLATE_DROP = object()  # sentinel: query was non-empty but untranslatable


class UnsupportedQueryError(Exception):
    """An envelope query himalaya's filter grammar cannot express (relative
    windows, colon syntax, unknown fields). Raised INSTEAD of silently
    degrading to an unfiltered newest-N listing — the 2026-10-22 incident
    where `query:"1h"` returned mail back to March while reading as a filtered
    result is exactly what this prevents."""

_Q_DATE_RE = re.compile(r"^(before|after)\s*:\s*(\d{4}-\d{2}-\d{2})$", re.IGNORECASE)
_Q_FIELD_RE = re.compile(r"^(from|to|subject|body|flag)\s*:\s*(\S.*)$", re.IGNORECASE)
# Any `word:` prefix — himalaya's own filter syntax is space-separated, so a
# colon token is agent shorthand; if it wasn't one of the shortcuts above it
# is untranslatable (e.g. `since:1h`).
_COLON_TOKEN_RE = re.compile(r"^\w+:")
_COLON_SPLIT_RE = re.compile(r"^(\w+):(.+)$")
# Colon-form tokens that are ordinary PROSE, not grammar mistakes: reply
# prefixes (Re:/Fwd:), clock times (14:30, anchored), URLs (https://...).
# Shared with search.parse_query's unknown-filter gate so both grammars
# draw the line in the same place.
_PROSE_TOKEN_RE = re.compile(
    r"^(?:(?:re|fwd|fw|aw|sv):.*"          # reply prefixes (Re: Fwd: ...)
    r"|\d{1,2}:\d{2}(?::\d{2})?[.,;!?)]*\Z"  # clock times (14:30, "14:30.")
    r"|[a-z][a-z0-9+.-]*://.*"             # URLs (https://...)
    r")",
    re.IGNORECASE,
)
# Known agent filter names (superset of himalaya's own) — a `name:value`
# token with one of these prefixes is grammar shorthand, never prose.
_META_FIELD_NAMES = {"account", "folder", "after", "before", "since", "until"}
# A window-shaped VALUE (relative spans incl. compounds like 1h30m, or a
# calendar date) after an unknown field: — an agent mistake aimed at this
# grammar's window syntax; rejected loudly while ordinary prose with colons
# ("Re:", "14:30") stays a literal search term. Shared with search.parse_query.
_WINDOW_VALUE_RE = re.compile(r"^(?:\d+(?:\.\d+)?(?:ms|s|m|h|d|w)|\d{4}-\d{2}-\d{2})$")


def is_window_value(value: str) -> bool:
    """True if ``value`` looks like a window spec this grammar would have
    understood (relative span or YYYY-MM-DD, case-insensitive so `since:1H`
    is caught too). Used by both the envelope query drop check and
    search.parse_query's unknown-filter rejection.

    Deliberately a SUPERSET of ``search._RELATIVE_RE`` (it also matches ``w``,
    ``ms`` and fractional spans like ``1.5h``): both paths fail loud on these,
    only the error wording differs, and a broader detector rejects more agent
    window-mistakes as window-shaped rather than letting them fall through to a
    literal full-text term."""
    v = (value or "").strip().lower()
    if _WINDOW_VALUE_RE.match(v):
        return True
    m = _RELATIVE_WINDOW_RE.match(v)
    return bool(m and any(int(g or 0) for g in m.groups()))


_RELATIVE_WINDOW_RE = re.compile(r"^(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")
_HIM_KEYWORDS = {"and", "or", "not", "from", "to", "subject", "body", "flag",
                 "before", "after", "date"}
_HIM_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._@+\-]+$")


def translate_query(q: str | None) -> str | None | object:
    """Translate user/agent query shortcuts to himalaya's filter syntax.

    Shortcuts:
      ``before:YYYY-MM-DD`` / ``after:YYYY-MM-DD`` → ``before|after YYYY-MM-DD``
      ``from:foo`` / ``to:foo`` / ``subject:foo`` / ``body:foo`` / ``flag:Seen``
        → the same with a space instead of the colon.

    Bare single-token text becomes a broad OR across subject, body, from and
    to. An already-valid himalaya expression passes through unchanged.

    Returns ``TRANSLATE_DROP`` for a non-empty query that cannot be expressed
    in himalaya's grammar (e.g. a relative window like ``since:"1h"`` — himalaya
    has no relative-time filter). Callers decide what a drop means.
    """
    if not q:
        return None
    s = q.strip()
    if not s:
        return None
    m = _Q_DATE_RE.match(s)
    if m:
        import datetime as _dt

        y, mo, dd = (int(x) for x in m.group(2).split("-"))
        try:
            _dt.date(y, mo, dd)
        except ValueError:
            return TRANSLATE_DROP  # calendar-invalid → 422, not a live-IMAP 502
        return f"{m.group(1).lower()} {m.group(2)}"
    m = _Q_FIELD_RE.match(s)
    if m:
        field = m.group(1).lower()
        val = m.group(2).strip()
        if _HIM_SAFE_TOKEN_RE.match(val):
            return f"{field} {val}"
        return TRANSLATE_DROP
    tokens = s.split()
    # Mixed queries ("from amazon since:1h", "foo since:1h"): a colon-form
    # token that is a KNOWN filter or carries a window-shaped value is
    # untranslatable shorthand, and dropping just that token silently narrows
    # what the caller asked for — drop the WHOLE query. Unknown prose
    # prefixes ("Re:", "14:30", URLs) are ordinary text, not our grammar:
    # ignore them and let the bare-text fallback below work as it always did.
    for t in tokens:
        m2 = _COLON_SPLIT_RE.match(t)
        if m2 is None:
            # `word:` with nothing after the colon, mixed into a query
            # ("invoice received:"): a supplied filter with no value. Known
            # filter names always DROP; unknown prefixes DROP too unless
            # they're prose (Re:/Fwd:/...) — mirroring search.parse_query.
            if _COLON_TOKEN_RE.match(t):
                name = t.lower().rstrip(":")
                if name in _HIM_KEYWORDS or name in _META_FIELD_NAMES:
                    return TRANSLATE_DROP
                if not _PROSE_TOKEN_RE.match(name + ":"):
                    return TRANSLATE_DROP
            continue
        fname, fval = m2.group(1).lower(), m2.group(2)
        if not _PROSE_TOKEN_RE.match(t):
            # prose first (a "Re:1h" is a term, not a window mistake —
            # matching search.parse_query's ordering)
            if (fname in _HIM_KEYWORDS or fname in _META_FIELD_NAMES
                    or is_window_value(fval)):
                return TRANSLATE_DROP
            # Unknown word:value that isn't prose ("foo:bar") would narrow
            # the fallback to just the other tokens — same line as
            # search.parse_query: drop rather than silently narrow.
            return TRANSLATE_DROP
    # Already a himalaya expression? Pass through if every token is safe.
    if all(t.lower() in _HIM_KEYWORDS or _HIM_SAFE_TOKEN_RE.match(t) for t in tokens):
        if any(t.lower() in _HIM_KEYWORDS for t in tokens):
            return s
    # Bare-text fallback: broad OR across subject, body, from, to using the
    # first safe token (himalaya doesn't accept quoted multi-word patterns).
    first_safe = next(
        (t for t in tokens if _HIM_SAFE_TOKEN_RE.match(t) and t.lower() not in _HIM_KEYWORDS),
        None,
    )
    if first_safe is None:
        return TRANSLATE_DROP
    return f"subject {first_safe} or body {first_safe} or from {first_safe} or to {first_safe}"


async def list_envelopes(
    account: str,
    folder: str = "INBOX",
    page: int = 1,
    size: int = 50,
    query: str | None = None,
    with_thrid: bool = False,  # noqa: ARG001 — accepted for forward-compat; see note below
) -> list[dict]:
    """List envelopes via `himalaya envelope list -o json`.

    The ``with_thrid`` flag is accepted but currently a no-op: himalaya 1.x's
    envelope JSON does not surface ``X-GM-THRID`` (and mbsync does not preserve
    it on disk either), so the flag is plumbed through for forward-compat with
    a future per-id IMAP fetch. The grouping path falls back to a subject +
    participant heuristic — see ``group_by_thread``.
    """
    key = (account, folder, int(page), int(size), query or "", bool(with_thrid))
    # Fail loud BEFORE the cache or either backend sees the query: an
    # untranslatable filter must never degrade to an unfiltered listing (the
    # UI short-circuits earlier via its own drop check; the API maps this to
    # a 422 envelope; the MCP tool surfaces it as a tool error).
    translated = translate_query(query)
    if translated is TRANSLATE_DROP:
        raise UnsupportedQueryError(
            f"envelope listing cannot express query {query!r}: himalaya's "
            "grammar is day-granular with no relative-time filter. Use "
            "search_messages instead — it full-text-searches every "
            "account/folder and supports arrival windows like since:30m / "
            "since:1h plus from:/to:/subject:/body: scopes."
        )
    if _ENVCACHE_TTL > 0:
        hit = _envcache.get(key)
        if hit is not None and (time.monotonic() - hit[0]) < _ENVCACHE_TTL:
            return copy.deepcopy(hit[1])
    # Local-index fast path (Gmail accounts): serve envelopes from the mbsync
    # mirror via SQLite instead of a live IMAP round-trip. Returns None when it
    # can't (any non-empty query — the mirror scan reads filenames only) —
    # then fall through to live IMAP below.
    from . import indexmail
    if indexmail.is_index_backed(account):
        # scandir of e.g. a 50k-file INBOX/new + sort: ~2s per call on the
        # Pi. Run it in a thread so post-sync workers can't freeze the app.
        idx_envs = await asyncio.to_thread(
            indexmail.list_envelopes,
            account, folder, page, size,
            translated if isinstance(translated, str) else None,
        )
        if idx_envs is not None:
            if _ENVCACHE_TTL > 0:
                _envcache[key] = (time.monotonic(), copy.deepcopy(idx_envs))
            return idx_envs
    argv = [
        "envelope",
        "list",
        "-a",
        account,
        "-f",
        folder,
        "-p",
        str(page),
        "-s",
        str(size),
        "-o",
        "json",
    ]
    if query and isinstance(translated, str) and translated:
        # himalaya 1.x envelope list takes the query as variadic positional
        # tokens, not via -q. Split on whitespace so multi-word queries
        # ("before 2024-01-01") become two separate argv entries.
        # (translated was resolved at the top; a drop already raised there.)
        argv += translated.split()
    out = await _run(*argv)
    data = _json(out)
    result = (
        data["envelopes"]
        if (isinstance(data, dict) and "envelopes" in data)
        else data
    )
    if _ENVCACHE_TTL > 0 and isinstance(result, list):
        _envcache[key] = (time.monotonic(), copy.deepcopy(result))
    return result


# ---------------------------------------------------------------------------
# Thread grouping (subject + participant heuristic).
#
# X-GM-THRID extraction: investigated three paths on himalaya 1.x:
#
#   1. ``envelope list -o json`` — does NOT include x_gm_thrid or any thread
#      identifier. Confirmed by inspecting actual output on the Pi.
#   2. ``message read -H X-GM-THRID -o json`` — only renders headers that are
#      present in the local maildir. mbsync (Trixie 1.5.1, default config)
#      strips Gmail-specific X-GM-THRID/X-GM-MSGID before writing maildir
#      files. Confirmed by ``grep X-GM`` on real maildir messages.
#   3. ``message thread <id>`` — exists but takes a single envelope id and
#      returns the rendered thread; would require an N-fetch to even know
#      which envelopes to group.
#
# Per plan §2.5.2 ("Don't go to notmuch — that's Phase 4 territory"), we fall
# back to the documented degraded heuristic: subject (after stripping reply
# prefixes) + the union of participants. Threads grouped this way are flagged
# with ``thrid_kind = "subject"`` so the UI can surface a "subject-grouped"
# badge.
# ---------------------------------------------------------------------------


_REPLY_RE = __import__("re").compile(r"^\s*(?:re|fwd?|aw|sv)\s*[:\[\]\s]*", __import__("re").IGNORECASE)


def _normalize_subject(subj: str) -> str:
    if not subj:
        return ""
    out = str(subj).strip()
    # Strip Re:/Fwd:/Fw:/Aw:/Sv: prefixes repeatedly.
    while True:
        new = _REPLY_RE.sub("", out, count=1)
        if new == out:
            break
        out = new.strip()
    return out.casefold()


def _envelope_addr(value) -> str:
    """Pull a stable, lowercased addr-or-name token from a from/to field."""
    if not value:
        return ""
    if isinstance(value, str):
        return value.strip().lower()
    if isinstance(value, dict):
        addr = value.get("addr") or value.get("address") or value.get("email")
        if isinstance(addr, str) and addr:
            return addr.strip().lower()
        name = value.get("name")
        if isinstance(name, str) and name:
            return name.strip().lower()
        return ""
    if isinstance(value, list) and value:
        return _envelope_addr(value[0])
    return ""


def _envelope_participants(env: dict) -> list[str]:
    seen: list[str] = []
    for key in ("from", "from_addr", "from_email"):
        val = env.get(key)
        a = _envelope_addr(val)
        if a and a not in seen:
            seen.append(a)
    for key in ("to", "to_addr"):
        val = env.get(key)
        if isinstance(val, list):
            for item in val:
                a = _envelope_addr(item)
                if a and a not in seen:
                    seen.append(a)
        else:
            a = _envelope_addr(val)
            if a and a not in seen:
                seen.append(a)
    return seen


def _envelope_date_key(env: dict) -> str:
    d = env.get("date") or env.get("internal_date") or ""
    return str(d)


def is_gmail_account(account_row: dict | None) -> bool:
    """Return True iff the account's IMAP host is Gmail/Workspace.

    Plan §2.5.2: 'Gmail-like' iff imap_host == imap.gmail.com OR ends in
    googlemail.com. Skip threading for non-Gmail accounts.
    """
    if not account_row:
        return False
    host = (account_row.get("imap_host") or "").strip().lower()
    if not host:
        return False
    return host == "imap.gmail.com" or host.endswith("googlemail.com")


def group_by_thread(envelopes: list[dict]) -> list[dict]:
    """Pure grouping fn — ``ThreadDict`` per the API shape in plan §2.5.2.

    Groups by (normalized_subject, frozenset(participants)). Single-message
    threads are returned with count=1. Output is sorted by latest date desc.
    """
    if not envelopes:
        return []
    buckets: dict[tuple[str, frozenset], dict] = {}
    order: list[tuple[str, frozenset]] = []
    for env in envelopes:
        if not isinstance(env, dict):
            continue
        subj_norm = _normalize_subject(env.get("subject") or "")
        participants = _envelope_participants(env)
        key: tuple[str, frozenset] = (subj_norm, frozenset(participants))
        if not subj_norm and not participants:
            # Truly unidentifiable — give it a unique key by id so it stays
            # singleton.
            key = (f"__solo__:{env.get('id') or id(env)}", frozenset())
        bucket = buckets.get(key)
        if bucket is None:
            bucket = {
                "thrid": None,  # heuristic — no real GM thrid available
                "thrid_kind": "subject",
                "_key": key,
                "envelopes": [],
                "participants_ordered": [],
            }
            buckets[key] = bucket
            order.append(key)
        bucket["envelopes"].append(env)

    threads: list[dict] = []
    for key in order:
        bucket = buckets[key]
        envs = sorted(
            bucket["envelopes"], key=_envelope_date_key, reverse=True
        )  # newest first
        latest = envs[0]
        # Stable thrid: hash of (normalized_subject + participant set).
        import hashlib as _hashlib

        thrid_seed = (key[0] + "|" + ",".join(sorted(key[1]))).encode("utf-8")
        thrid = _hashlib.sha1(thrid_seed).hexdigest()[:16]
        # Participants ordered by latest first (newest message's sender, then
        # older senders not yet seen).
        ordered: list[str] = []
        for env in envs:
            for p in _envelope_participants(env):
                if p and p not in ordered:
                    ordered.append(p)
        # Unread = anything without seen flag.
        unread = 0
        envelope_ids: list[str] = []
        for env in envs:
            flags = env.get("flags") or []
            if isinstance(flags, dict):
                flags = list(flags.keys())
            if isinstance(flags, str):
                flags = [flags]
            flag_lower = {str(f).lower() for f in flags or []}
            if "seen" not in flag_lower:
                unread += 1
            mid = env.get("id") or env.get("internal_id") or env.get("uid")
            if mid is not None:
                envelope_ids.append(str(mid))
        threads.append(
            {
                "thrid": thrid,
                "thrid_kind": bucket["thrid_kind"],
                "count": len(envs),
                "subject": latest.get("subject") or "",
                "participants": ordered,
                "snippet": latest.get("snippet") or "",
                "date": latest.get("date") or latest.get("internal_date") or "",
                "unread_count": unread,
                "envelope_ids": envelope_ids,
                # Internal: kept so callers (e.g. /api/messages-in-thread) can
                # return the underlying envelope dicts without re-fetching.
                "_envelopes": envs,
            }
        )

    threads.sort(key=lambda t: t.get("date") or "", reverse=True)
    return threads


# ---------------------------------------------------------------------------
# Attachment handling (plan §2.5.5).
#
# `_parse_message(raw_str, message_id)` is factored out of `read_message` so it
# can be unit-tested without spawning the himalaya subprocess. The resulting
# dict is identical to what `read_message` returned before — plus a new
# `attachments` list with one entry per non-body part (regular attachments and
# inline image parts referenced by cid: in HTML bodies).
# ---------------------------------------------------------------------------

# Map content_type -> default extension for synthesizing missing filenames.
_EXT_HINTS = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/svg+xml": "svg",
    "application/pdf": "pdf",
    "text/plain": "txt",
    "text/html": "html",
    "text/csv": "csv",
    "application/zip": "zip",
    "application/json": "json",
}


def _strip_cid_brackets(value: str) -> str:
    s = (value or "").strip()
    if s.startswith("<") and s.endswith(">"):
        s = s[1:-1]
    return s


def _part_bytes(part) -> bytes:
    """Return decoded payload bytes for a single MIME part, robust to type."""
    raw = part.get_payload(decode=True)
    if isinstance(raw, bytes):
        return raw
    # Fall back to the text content if decode=True returned None (rare for
    # text/* parts when policy=default — get_content gives a str).
    try:
        content = part.get_content()
    except (KeyError, LookupError):
        content = ""
    if isinstance(content, bytes):
        return content
    if isinstance(content, str):
        return content.encode("utf-8", errors="replace")
    return b""


def _is_attachment_part(part) -> bool:
    """Treat as attachment if explicitly an attachment OR an inline image.

    Inline images are surfaced too so HTML bodies that reference cid: URIs can
    resolve via the same /attachments/{cid} endpoint.
    """
    if part.is_multipart():
        return False
    cd = (part.get("Content-Disposition") or "").lower()
    if "attachment" in cd:
        return True
    if part.get_filename():
        return True
    ctype = (part.get_content_type() or "").lower()
    if "inline" in cd and ctype.startswith("image/"):
        return True
    # Inline images may omit Content-Disposition entirely but carry a Content-ID.
    if part.get("Content-ID") and ctype.startswith("image/"):
        return True
    return False


def _iter_attachment_parts(msg):
    """Yield (idx, part) for every part `_is_attachment_part` accepts.

    `idx` is a stable 0-based index across the depth-first walk so we can
    synthesize cids like ``att-3`` when no Content-ID is present, and the same
    index is reproducible across `read_message` and `get_attachment` calls
    (both walk the message identically).
    """
    idx = 0
    for part in msg.walk():
        if _is_attachment_part(part):
            yield idx, part
            idx += 1


def _attachment_meta(idx: int, part) -> dict:
    ctype = part.get_content_type() or "application/octet-stream"
    filename = part.get_filename()
    if not filename:
        ext = _EXT_HINTS.get(ctype.lower(), "bin")
        filename = f"attachment-{idx}.{ext}"
    cid_header = part.get("Content-ID")
    if cid_header:
        cid = _strip_cid_brackets(cid_header)
    else:
        cid = f"att-{idx}"
    payload = _part_bytes(part)
    return {
        "filename": filename,
        "content_type": ctype,
        "size": len(payload),
        "cid": cid,
    }


def _parse_message(raw_str: str, message_id: str) -> dict:
    """Parse an RFC822 string into the dict shape used by `read_message`.

    Pure / synchronous so tests can construct an EmailMessage, dump it via
    .as_string(), and round-trip through this helper without subprocess.
    """
    msg = email.message_from_string(raw_str, policy=_default_policy)
    text_part = msg.get_body(preferencelist=("plain",))
    html_part = msg.get_body(preferencelist=("html",))
    attachments = [_attachment_meta(idx, part) for idx, part in _iter_attachment_parts(msg)]
    return {
        "id": message_id,
        "from": str(msg["From"] or ""),
        "to": str(msg["To"] or ""),
        "cc": str(msg.get("Cc", "")),
        "subject": str(msg["Subject"] or ""),
        "date": str(msg["Date"] or ""),
        "text_body": text_part.get_content() if text_part else "",
        "html_body": html_part.get_content() if html_part else "",
        "headers": {k: str(v) for k, v in msg.items()},
        "attachments": attachments,
    }


async def read_message(account: str, message_id: str, folder: str = "INBOX") -> dict:
    """Fetch a message and return the parsed dict.

    Uses ``himalaya message export -F`` (raw RFC822) instead of ``message read``,
    because ``read`` is "human-friendly" and discards the HTML alternative,
    returning only text. Export dumps the raw multipart so we can parse both
    text and HTML parts ourselves.
    """
    import os
    import tempfile

    # Local-index fast path: read the RFC822 straight off the mbsync mirror
    # (no IMAP). Falls through to `message export` if the file can't be found.
    from . import indexmail
    if indexmail.is_index_backed(account):
        res = await asyncio.to_thread(indexmail.read_message, account, message_id, folder)
        if res is not None:
            return res

    with tempfile.NamedTemporaryFile(
        prefix=f"mailpi-{account}-", suffix=".eml", delete=False
    ) as tmp:
        tmp_path = tmp.name
    try:
        await _run(
            "message", "export", "-F",
            "-a", account, "-f", folder,
            "-d", tmp_path,
            message_id,
        )
        with open(tmp_path, "rb") as f:
            raw_bytes = f.read()
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    raw_str = raw_bytes.decode("utf-8", errors="replace")
    return _parse_message(raw_str, message_id)


async def get_attachment(
    account: str,
    message_id: str,
    cid: str,
    folder: str = "INBOX",
) -> tuple[str, bytes, str]:
    """Fetch one attachment's bytes by cid (or ``att-<idx>`` synthesized token).

    Returns ``(content_type, raw_bytes, filename)``. Raises ``KeyError`` if the
    cid does not match any attachment part. We re-export the raw RFC822 each
    call (small per-message overhead — caching is a future optimization).
    """
    import os
    import tempfile

    # Local-index fast path: read the raw message off the mbsync mirror (no
    # IMAP). Falls through to `message export` if the file can't be found.
    raw_bytes: bytes | None = None
    from . import indexmail
    if indexmail.is_index_backed(account):
        disk_path = await asyncio.to_thread(
            indexmail.resolve_eml_path, account, folder, message_id
        )
        if disk_path is not None:
            try:
                raw_bytes = await asyncio.to_thread(disk_path.read_bytes)
            except OSError:
                raw_bytes = None

    if raw_bytes is None:
        with tempfile.NamedTemporaryFile(
            prefix=f"mailpi-att-{account}-", suffix=".eml", delete=False
        ) as tmp:
            tmp_path = tmp.name
        try:
            await _run(
                "message", "export", "-F",
                "-a", account, "-f", folder,
                "-d", tmp_path,
                message_id,
            )
            with open(tmp_path, "rb") as f:
                raw_bytes = f.read()
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    raw = raw_bytes.decode("utf-8", errors="replace")
    msg = email.message_from_string(raw, policy=_default_policy)
    target = (cid or "").strip()
    target_no_brackets = _strip_cid_brackets(target)
    for idx, part in _iter_attachment_parts(msg):
        cid_header = part.get("Content-ID")
        candidates: list[str] = []
        if cid_header:
            candidates.append(_strip_cid_brackets(cid_header))
            candidates.append(cid_header.strip())
        candidates.append(f"att-{idx}")
        if target in candidates or target_no_brackets in candidates:
            ctype = part.get_content_type() or "application/octet-stream"
            filename = part.get_filename() or f"attachment-{idx}"
            return ctype, _part_bytes(part), filename
    raise KeyError(f"attachment cid not found: {cid!r}")


async def send_message(
    account: str,
    to: list[str],
    subject: str,
    body: str,
    in_reply_to: str | None = None,
) -> str:
    from_addr, display_name = _resolve_from(account)
    payload = _build_rfc822(from_addr, to, subject, body, in_reply_to, display_name=display_name)
    out = await _run("message", "send", "-a", account, stdin=payload)
    return out.decode("utf-8", errors="replace").strip()


async def save_draft(
    account: str,
    to: list[str],
    subject: str,
    body: str,
    in_reply_to: str | None = None,
) -> str:
    from_addr, display_name = _resolve_from(account)
    payload = _build_rfc822(from_addr, to, subject, body, in_reply_to, display_name=display_name)
    out = await _run("template", "save", "-a", account, stdin=payload)
    return out.decode("utf-8", errors="replace").strip()


async def flag_message(
    account: str,
    message_id: str,
    flag: str,
    value: bool,
    folder: str = "INBOX",
) -> None:
    op = "add" if value else "remove"
    # For an index-backed alias, mutate via the parent Gmail-IMAP account so the
    # message_id (IMAP UID) resolves against the real mailbox.
    from . import indexmail
    account = indexmail.write_account(account)
    await _run("flag", op, "-a", account, "-f", folder, message_id, flag)
    _invalidate_envelope_cache()


async def move_message(
    account: str,
    message_id: str,
    folder_to: str,
    folder_from: str = "INBOX",
) -> None:
    from . import indexmail
    account = indexmail.write_account(account)
    await _run(
        "message", "move", "-a", account, "-f", folder_from, message_id, folder_to
    )
    _invalidate_envelope_cache()


# ---------------------------------------------------------------------------
# Folder auto-detection (plan §2.5.6).
#
# `find_folder(account, kind)` walks the himalaya folder list and returns the
# first folder name matching the requested kind. Match patterns are
# case-insensitive and cover the Gmail/Workspace special folders ([Gmail]/...)
# plus common Outlook/iCloud/Fastmail naming conventions.
#
# Results are cached for 5 minutes per (account, kind) — list_folders is an
# IMAP round-trip, and folder names rarely change. Cache is in-process only;
# no persistence.
# ---------------------------------------------------------------------------
import time as _time  # noqa: E402

_FOLDER_PATTERNS: dict[str, tuple[str, ...]] = {
    "trash": (
        "[gmail]/trash",
        "[google mail]/trash",
        "[gmail]/bin",
        "[google mail]/bin",
        "trash",
        "bin",
        "inbox/trash",
        "inbox.trash",
        "deleted items",
        "deleted",
        "deleted messages",
    ),
    "spam": (
        "[gmail]/spam",
        "[google mail]/spam",
        "spam",
        "junk",
        "junk e-mail",
        "junk email",
        "bulk mail",
    ),
    "all_mail": (
        "[gmail]/all mail",
        "[google mail]/all mail",
        "all mail",
        "archive",
        "archives",
        "all",
    ),
    "sent": (
        "[gmail]/sent mail",
        "[google mail]/sent mail",
        "sent",
        "sent items",
        "sent messages",
        "inbox/sent",
        "inbox.sent",
    ),
    "drafts": (
        "[gmail]/drafts",
        "[google mail]/drafts",
        "drafts",
        "draft",
        "inbox/drafts",
        "inbox.drafts",
    ),
}

_FOLDER_CACHE_TTL = 300.0  # 5 minutes
_folder_cache: dict[tuple[str, str], tuple[float, str | None]] = {}


def _folder_name(entry) -> str | None:
    if isinstance(entry, dict):
        n = entry.get("name") or entry.get("path")
        return str(n) if n else None
    if isinstance(entry, str):
        return entry
    return None


async def find_folder(account: str, kind: str) -> str | None:
    """Return the canonical folder name for ``kind`` on ``account``, or None.

    ``kind`` ∈ {"trash","spam","all_mail","sent","drafts"}. Matches are
    case-insensitive against the patterns in ``_FOLDER_PATTERNS``. Result is
    cached for 5 minutes per (account, kind).
    """
    key = (account, kind)
    now = _time.monotonic()
    cached = _folder_cache.get(key)
    if cached and (now - cached[0]) < _FOLDER_CACHE_TTL:
        return cached[1]
    patterns = _FOLDER_PATTERNS.get(kind)
    if not patterns:
        _folder_cache[key] = (now, None)
        return None
    folders = await list_folders(account)
    names: list[str] = []
    for f in folders or []:
        n = _folder_name(f)
        if n:
            names.append(n)
    by_lower = {n.lower(): n for n in names}
    match: str | None = None
    for pat in patterns:
        if pat in by_lower:
            match = by_lower[pat]
            break
    _folder_cache[key] = (now, match)
    return match


def _clear_folder_cache() -> None:
    """Test helper — flush the find_folder cache."""
    _folder_cache.clear()


async def expunge_folder(account: str, folder: str) -> None:
    """Permanently delete every \\Deleted-flagged message in ``folder``.

    Wraps ``himalaya folder expunge -a <account> <folder>`` (himalaya 1.x;
    confirmed via ``folder expunge --help`` on the Pi).
    """
    from . import indexmail
    account = indexmail.write_account(account)
    await _run("folder", "expunge", "-a", account, folder)
    _invalidate_envelope_cache()


async def drain_trash(
    account: str, folder: str, *, page_size: int = 200, max_pages: int = 250
) -> int:
    """Fully empty a trash folder: flag every envelope \\Deleted, expunge,
    and repeat until the folder is drained.

    The old single-pass implementations flagged only the first 200 envelopes,
    so a large trash never actually emptied. Flags don't shrink the folder
    until expunge, so each pass pages through a stable list; a pass stops at
    the first short page. Returns the total flagged. ``max_pages`` bounds
    runaway against a pathological folder (250 pages x 200 = 50k/pass)."""
    total = 0
    passes = 0
    while passes < 4:
        passes += 1
        pages_used = 0
        for page in range(1, max_pages + 1):
            envelopes = await list_envelopes(
                account=account, folder=folder, page=page, size=page_size
            )
            payload = envelopes if isinstance(envelopes, list) else []
            if not payload:
                break
            pages_used += 1
            for env in payload:
                if not isinstance(env, dict):
                    continue
                mid = env.get("id") or env.get("internal_id") or env.get("uid")
                if mid is None:
                    continue
                try:
                    await flag_message(
                        account=account,
                        message_id=str(mid),
                        flag="deleted",
                        value=True,
                        folder=folder,
                    )
                    total += 1
                except HimalayaError:
                    continue  # best-effort; expunge drops whatever got flagged
            if len(payload) < page_size:
                break
        await expunge_folder(account=account, folder=folder)
        if pages_used < max_pages:
            break  # folder fit within one pass — fully drained
    return total
