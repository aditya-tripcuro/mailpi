"""Local full-text mail search — the shared core behind all four surfaces.

The MCP tool, HTTP `/api/search`, the web UI search box, and `bin/mailpi-search`
all delegate to `search_messages()` here. Indexing (`index_message`,
`run_index_worker`, `backfill`) reads the Maildir directly with the stdlib
`email` module (no himalaya subprocess) and writes rows to `messages`; the FTS5
triggers in `mailpi.db` keep `messages_fts` in sync.

Design notes live in the plan; the load-bearing decisions:
- dedup key = normalized RFC822 Message-ID (falls back to ``mk:<maildir_key>``),
  so a Gmail message that appears in both its label folder and [Gmail]/All Mail
  collapses to one indexed row;
- search hits are reopened by reading the stored ``.eml`` path (himalaya's
  maildir envelope id is not stable), see ``read_hit``.
"""
from __future__ import annotations

import html as _html
import logging
import re
import sqlite3
import time
from email.message import Message
from email.utils import parsedate_to_datetime
from pathlib import Path

import bleach

from . import config, db, maildir

log = logging.getLogger("mailpi.search")

# Module-level guard so a slow index run never overlaps the next sync trigger.
_worker_running = False


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


def _plain_text_body(msg: Message) -> str:
    """Best plain-text rendering of a message body, HTML stripped if needed.

    Prefers a text/plain part (cheap); falls back to the HTML part run through
    bleach (tags stripped) + entity unescape. Attachments are never touched —
    ``get_body`` only returns body parts."""
    part = msg.get_body(preferencelist=("plain",))
    if part is not None:
        try:
            content = part.get_content()
            if isinstance(content, str) and content.strip():
                return content
        except (KeyError, LookupError, ValueError):
            pass
    part = msg.get_body(preferencelist=("html",))
    if part is not None:
        try:
            html_str = part.get_content()
            if isinstance(html_str, str) and html_str:
                text = bleach.clean(html_str, tags=[], attributes={}, strip=True)
                return _html.unescape(text)
        except (KeyError, LookupError, ValueError):
            pass
    return ""


def _norm_ws(s: str) -> str:
    return re.sub(r"[ \t\r\f\v]*\n[ \t\r\f\v]*", "\n", re.sub(r"[ \t]+", " ", s)).strip()


def extract_index_fields(msg: Message) -> dict:
    """Pull the indexable fields out of a parsed message. Never raises for
    ordinary malformed mail — callers still get a (possibly sparse) dict."""
    def _h(name: str) -> str:
        try:
            v = msg[name]
        except (KeyError, ValueError):
            v = None
        return str(v) if v else ""

    subject = _h("Subject")
    from_text = _h("From")
    to_text = _h("To")
    cc = _h("Cc")
    if cc:
        to_text = f"{to_text} {cc}".strip()

    date_iso = None
    date_ts = None
    raw_date = _h("Date")
    if raw_date:
        try:
            dt = parsedate_to_datetime(raw_date)
            if dt is not None:
                ts = int(dt.timestamp())
                # Reject implausible dates so a spam/malformed header (e.g. a
                # Date in year 2611) can't pollute date sorting/filters or the
                # "newest indexed" freshness signal. Keep only 1970-01-01 ..
                # now+2 days.
                if 0 < ts < int(time.time()) + 172800:
                    date_ts = ts
                    date_iso = dt.isoformat()
        except (TypeError, ValueError, OverflowError):
            pass

    try:
        body = _plain_text_body(msg)
    except Exception as exc:  # noqa: BLE001 — one bad message must not abort a batch
        log.debug("body extraction failed: %s", exc)
        body = ""
    body = _norm_ws(body)[: config.SEARCH_BODY_MAX_CHARS]

    rfc822_id = _h("Message-ID").strip() or None
    return {
        "subject": subject,
        "from_text": from_text,
        "to_text": to_text,
        "body": body,
        "date_iso": date_iso,
        "date_ts": date_ts,
        "rfc822_id": rfc822_id,
    }


def _msg_key(rfc822_id: str | None, maildir_key: str, chash: str | None = None) -> str:
    """Stable dedup key: normalized Message-ID, else the content hash
    (``ch:<sha256>``, independent of mbsync filenames). The legacy
    ``mk:<maildir_key>`` form is only produced when no hash is available."""
    if rfc822_id:
        norm = rfc822_id.strip().strip("<>").strip().lower()
        if norm:
            return norm
    if chash:
        return f"ch:{chash}"
    return f"mk:{maildir_key}"


# ---------------------------------------------------------------------------
# Durable identity + locations (eng-review T2). `message_ids` survives index
# rebuilds; `message_locations` records every on-disk copy.
# ---------------------------------------------------------------------------


def _new_mid() -> str:
    import base64
    import secrets as _s

    return "m_" + base64.b32encode(_s.token_bytes(16)).decode().rstrip("=").lower()


def _ensure_identity(conn, account: str, msg_key: str, chash: str | None) -> tuple[str, str | None]:
    """Return (mid, stored content_hash) for (account, msg_key), creating it."""
    row = conn.execute(
        "SELECT mid, content_hash FROM message_ids WHERE account=? AND msg_key=?",
        (account, msg_key),
    ).fetchone()
    if row is not None:
        if row[1] is None and chash:
            conn.execute("UPDATE message_ids SET content_hash=? WHERE mid=?", (chash, row[0]))
            return row[0], chash
        return row[0], row[1]
    mid = _new_mid()
    conn.execute(
        "INSERT INTO message_ids(mid, account, msg_key, content_hash, created_at)"
        " VALUES (?,?,?,?,?)",
        (mid, account, msg_key, chash, int(time.time())),
    )
    return mid, chash


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _upsert_location(conn, account, disk_folder, maildir_key, mid, rel, chash) -> None:
    conn.execute(
        "INSERT INTO message_locations(account, disk_folder, maildir_key, mid, folder,"
        " path, content_hash, seen_at) VALUES (?,?,?,?,?,?,?,?)"
        " ON CONFLICT(account, disk_folder, maildir_key) DO UPDATE SET"
        " mid=excluded.mid, folder=excluded.folder, path=excluded.path,"
        " content_hash=COALESCE(excluded.content_hash, message_locations.content_hash),"
        " seen_at=excluded.seen_at",
        (account, disk_folder, maildir_key, mid,
         maildir.disk_to_himalaya_folder(disk_folder), rel, chash, _now_ms()),
    )


def _convert_legacy_key(conn, account, disk_folder, maildir_key, new_key) -> tuple[str, str]:
    """A message with no Message-ID indexed under the legacy ``mk:`` key at this
    exact location is re-keyed in place to its ``ch:`` key (eng-review R12),
    keeping its row id (FTS rowid) and identity. Returns (key_to_use, status):
    status is "none" (no legacy row), "converted", or "collision" (another row
    already owns the ch: key; the legacy key is kept and reported)."""
    row = conn.execute(
        "SELECT id, msg_key FROM messages WHERE account=? AND disk_folder=?"
        " AND maildir_key=? AND msg_key LIKE 'mk:%'",
        (account, disk_folder, maildir_key),
    ).fetchone()
    if row is None:
        return new_key, "none"
    old_key = row[1]
    clash = conn.execute("SELECT 1 FROM messages WHERE msg_key=?", (new_key,)).fetchone()
    if clash is not None:
        log.warning("legacy key %s collides with %s; kept for owner review", old_key, new_key)
        return old_key, "collision"
    conn.execute("UPDATE messages SET msg_key=? WHERE id=?", (new_key, row[0]))
    conn.execute(
        "UPDATE OR IGNORE message_ids SET msg_key=? WHERE account=? AND msg_key=?",
        (new_key, account, old_key),
    )
    return new_key, "converted"


# ---------------------------------------------------------------------------
# Indexing (write side) — caller controls the transaction/batching.
# ---------------------------------------------------------------------------

# `msg_key` is still globally UNIQUE until downtime window 1 (eng-review T5)
# rebuilds it as UNIQUE(account, msg_key). Until then the same message in a
# second account must NOT take over the row: the WHERE clause keeps `account`
# fixed (T3 — previously every index pass flipped the row to whichever account
# was scanned last). The second account's copy is still recorded in
# message_ids/message_locations, and window 1 materializes its own row.
_UPSERT_SQL = """
INSERT INTO messages(msg_key, rfc822_id, account, folder, disk_folder, maildir_key,
  path, from_text, to_text, subject, body, date_iso, date_ts, size_bytes, indexed_at,
  mid, content_hash)
VALUES(:msg_key,:rfc822_id,:account,:folder,:disk_folder,:maildir_key,
  :path,:from_text,:to_text,:subject,:body,:date_iso,:date_ts,:size_bytes,:indexed_at,
  :mid,:content_hash)
ON CONFLICT(msg_key) DO UPDATE SET
  rfc822_id=excluded.rfc822_id, folder=excluded.folder,
  disk_folder=excluded.disk_folder, maildir_key=excluded.maildir_key,
  path=excluded.path, from_text=excluded.from_text, to_text=excluded.to_text,
  subject=excluded.subject, body=excluded.body, date_iso=excluded.date_iso,
  date_ts=excluded.date_ts, size_bytes=excluded.size_bytes, indexed_at=excluded.indexed_at,
  mid=excluded.mid, content_hash=excluded.content_hash
WHERE messages.account = excluded.account
"""


def index_message(conn, account: str, disk_folder: str, maildir_key: str, path: Path) -> bool:
    """Parse one .eml and upsert its indexed row. Returns True on success.

    Triggers propagate the change to messages_fts automatically. Robust to a
    single malformed/oversized message (logs + returns False)."""
    try:
        raw = path.read_bytes()
        msg = maildir.parse_bytes(raw)
        fields = extract_index_fields(msg)
        size = len(raw)
        chash = maildir.content_hash(raw)
        rel = maildir.rel_path(path)
        key = _msg_key(fields["rfc822_id"], maildir_key, chash)
        if key.startswith("ch:"):
            key, _ = _convert_legacy_key(conn, account, disk_folder, maildir_key, key)
        mid, _ = _ensure_identity(conn, account, key, chash)
        _upsert_location(conn, account, disk_folder, maildir_key, mid, rel, chash)
        params = {
            "msg_key": key,
            "rfc822_id": fields["rfc822_id"],
            "account": account,
            "folder": maildir.disk_to_himalaya_folder(disk_folder),
            "disk_folder": disk_folder,
            "maildir_key": maildir_key,
            "path": rel,
            "from_text": fields["from_text"],
            "to_text": fields["to_text"],
            "subject": fields["subject"],
            "body": fields["body"],
            "date_iso": fields["date_iso"],
            "date_ts": fields["date_ts"],
            "size_bytes": size,
            "indexed_at": int(time.time()),
            "mid": mid,
            "content_hash": chash,
        }
        conn.execute(_UPSERT_SQL, params)
        return True
    except sqlite3.OperationalError as exc:
        # Lock contention is transient, not a property of this message: let
        # the caller stop here so the watermark doesn't skip past the file.
        if _is_transient_db_error(exc):
            raise
        log.warning("index_message failed for %s: %s", path, exc)
        return False
    except Exception as exc:  # noqa: BLE001
        log.warning("index_message failed for %s: %s", path, exc)
        return False


def _is_transient_db_error(exc: BaseException) -> bool:
    """SQLITE_BUSY / SQLITE_LOCKED — another writer held the lock past
    busy_timeout. Retrying later succeeds; skipping the message would not."""
    msg = str(exc).lower()
    return isinstance(exc, sqlite3.OperationalError) and (
        "locked" in msg or "busy" in msg
    )


def _watermark_key(account: str, disk_folder: str) -> str:
    return f"search_scan_ts:{account}:{disk_folder}"


# ---------------------------------------------------------------------------
# Incremental worker (sync path) + backfill (CLI). Both are synchronous /
# blocking — the sync hook runs run_index_worker via asyncio.to_thread.
# ---------------------------------------------------------------------------


def _index_folders(
    account_names,
    *,
    since_watermark: bool,
    max_files: int | None,
    progress=None,
) -> dict:
    """Shared driver for the incremental worker and the full backfill.

    ``since_watermark`` True → only files newer than the per-folder watermark
    (incremental). ``max_files`` caps total files this run (None = unbounded).
    ``progress`` is an optional callable(indexed_total, path) for CLIs."""
    if not db.search_index_available():
        log.error("search index unavailable (FTS5 missing) — skipping index run")
        return {"indexed": 0, "folders": 0, "skipped": True}

    batch = max(1, int(config.SEARCH_INDEX_BATCH))
    indexed = 0
    folders = 0
    stop = False
    for account in account_names:
        if stop:
            break
        for disk_folder, folder_dir in maildir.iter_folders(account):
            folders += 1
            wm_key = _watermark_key(account, disk_folder)
            since = 0.0
            if since_watermark:
                try:
                    since = float(db.get_setting_global(wm_key) or 0.0)
                except (TypeError, ValueError):
                    since = 0.0
            entries = list(maildir.iter_messages(folder_dir, since_mtime=since))
            if since_watermark:
                # Process oldest-first so a capped (max_files) run can advance
                # the watermark to exactly what it processed. Streaming in raw
                # iterdir() order and advancing to the max mtime *seen* used to
                # skip every unprocessed older-mtime file forever whenever the
                # cap stopped the scan mid-folder (a big sync batch): observed
                # as tens of thousands of mails missing from the index.
                entries.sort(key=lambda e: e[2])
            cut = None  # index of the first unprocessed entry, if capped
            pending = 0
            batch_start = 0  # first entry of the current (uncommitted) batch
            conn = db.connect()
            try:
                conn.execute("BEGIN")
                for i, (maildir_key, path, mtime) in enumerate(entries):
                    try:
                        ok = index_message(conn, account, disk_folder, maildir_key, path)
                    except sqlite3.OperationalError as exc:
                        # DB busy (e.g. a post-sync burst of other writers).
                        # Keep what's committed, stop this folder, and leave
                        # the rest above the watermark for the next run.
                        log.warning(
                            "index: %s/%s busy at %s, deferring %d file(s): %s",
                            account, disk_folder, path.name, len(entries) - i, exc,
                        )
                        cut = i
                        try:
                            conn.execute("COMMIT")
                        except sqlite3.OperationalError:
                            try:
                                conn.execute("ROLLBACK")
                            except Exception:
                                pass
                            indexed -= pending
                            cut = batch_start
                        pending = 0
                        break
                    if ok:
                        indexed += 1
                        pending += 1
                        if progress is not None:
                            progress(indexed, path)
                    if pending >= batch:
                        conn.execute("COMMIT")
                        # Truncate the WAL every batch during a FULL BACKFILL so
                        # it can't balloon inside one huge folder ([Gmail]/All
                        # Mail) — an unbounded -wal was OOM-killing the backfill.
                        # We deliberately DON'T do this in the incremental
                        # (since_watermark) path: TRUNCATE needs an exclusive
                        # lock and was starving the post-sync hook's own writes
                        # ("database is locked" 500s). Incremental runs touch few
                        # files, so SQLite's non-blocking PASSIVE auto-checkpoint
                        # is plenty.
                        if not since_watermark:
                            try:
                                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                            except Exception:
                                pass
                        conn.execute("BEGIN")
                        pending = 0
                        batch_start = i + 1
                    if max_files is not None and indexed >= max_files:
                        stop = True
                        cut = i + 1
                        break
                if conn.in_transaction:
                    conn.execute("COMMIT")
                if not since_watermark:
                    try:
                        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    except Exception:
                        pass
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                conn.close()
            # Advance the watermark only after the folder's writes committed,
            # and never past a file this run did not process. On a capped stop
            # the boundary must exclude mtime ties: files at entries[cut:] with
            # the same mtime as the last processed file have to stay above the
            # watermark (iter_messages skips mt <= watermark), so back off to
            # the largest processed mtime strictly below the next unprocessed
            # one.
            if since_watermark and entries:
                if cut is None or cut >= len(entries):
                    new_wm = entries[-1][2]
                else:
                    next_mt = entries[cut][2]
                    new_wm = since
                    for j in range(cut - 1, -1, -1):
                        if entries[j][2] < next_mt:
                            new_wm = entries[j][2]
                            break
                if new_wm > since:
                    db.set_setting_global(wm_key, repr(float(new_wm)))
            if stop:
                break
    return {"indexed": indexed, "folders": folders, "skipped": False}


def run_index_worker() -> dict:
    """Bounded incremental index pass for all real accounts. Safe to call from
    a background thread on every successful mbsync. No-op if disabled or if a
    previous run is still in flight."""
    global _worker_running
    if not config.SEARCH_ENABLED:
        return {"indexed": 0, "skipped": True}
    if _worker_running:
        log.info("index worker already running — skipping this trigger")
        return {"indexed": 0, "skipped": True}
    _worker_running = True
    try:
        from . import accounts as accounts_mod

        names = accounts_mod.list_real_account_names()
        result = _index_folders(
            names,
            since_watermark=True,
            max_files=config.SEARCH_INDEX_MAX_PER_RUN,
        )
        if result.get("indexed"):
            log.info("index worker: %d messages indexed", result["indexed"])
        return result
    finally:
        _worker_running = False


def backfill(
    account: str | None = None,
    *,
    rebuild: bool = False,
    reconcile: bool = False,
    progress=None,
) -> dict:
    """Full (or single-account) index build for the backfill CLI.

    ``rebuild`` drops every indexed row first (fresh rebuild). ``reconcile``
    afterwards deletes rows whose .eml no longer exists on disk. Idempotent:
    a re-run without ``rebuild`` re-upserts by msg_key (cheap)."""
    db.migrate()
    from . import accounts as accounts_mod

    names = [account] if account else accounts_mod.list_real_account_names()
    if rebuild:
        with db.get_conn() as conn:
            if account:
                conn.execute("DELETE FROM messages WHERE account=?", (account,))
            else:
                conn.execute("DELETE FROM messages")
    result = _index_folders(
        names, since_watermark=False, max_files=None, progress=progress
    )
    if reconcile:
        result["reconciled_removed"] = db.index_delete_missing()
    result["stats"] = db.index_stats()
    return result


def prepass(account: str | None = None, *, progress=None) -> dict:
    """Online identity/location pre-pass (eng-review T2: R5, R10, R12).

    Walks every Maildir file of every real account (no watermark) while the web
    app keeps running, in batched transactions, and:
      * records every on-disk copy in ``message_locations`` (including the
        second-account copies the global ``msg_key`` dedup dropped);
      * gives each (account, msg_key) a durable ``mid`` in ``message_ids`` and
        stamps it plus ``content_hash`` on the matching ``messages`` row;
      * re-keys legacy ``mk:`` rows to ``ch:`` keys, reporting collisions;
      * rewrites legacy absolute ``messages.path`` values as relative.
    It never inserts or deletes ``messages`` rows and never touches the FTS
    text columns. Idempotent and resumable: a location already hashed is only
    refreshed (path, seen_at), so a re-run after an interruption is cheap.
    """
    from email.parser import BytesHeaderParser
    from email.policy import default as _policy

    db.migrate()
    from . import accounts as accounts_mod

    names = [account] if account else accounts_mod.list_real_account_names()
    batch = max(1, int(config.SEARCH_INDEX_BATCH))
    started = _now_ms()
    hdr_parser = BytesHeaderParser(policy=_policy)
    st = {
        "files": 0, "hashed": 0, "refreshed": 0, "identities_new": 0,
        "hash_mismatch": 0, "mk_converted": 0, "mk_collisions": [],
        "locations_swept": 0, "paths_relativized": 0, "errors": 0,
    }
    for acct in names:
        walked_all = True
        for disk_folder, folder_dir in maildir.iter_folders(acct):
            conn = db.connect()
            try:
                conn.execute("BEGIN")
                pending = 0
                for maildir_key, path, _mtime in maildir.iter_messages(folder_dir):
                    st["files"] += 1
                    rel = maildir.rel_path(path)
                    have = conn.execute(
                        "SELECT content_hash FROM message_locations WHERE account=?"
                        " AND disk_folder=? AND maildir_key=?",
                        (acct, disk_folder, maildir_key),
                    ).fetchone()
                    if have is not None and have[0]:
                        conn.execute(
                            "UPDATE message_locations SET path=?, seen_at=? WHERE account=?"
                            " AND disk_folder=? AND maildir_key=?",
                            (rel, _now_ms(), acct, disk_folder, maildir_key),
                        )
                        st["refreshed"] += 1
                    else:
                        try:
                            raw = path.read_bytes()
                            hdr = hdr_parser.parsebytes(raw)
                            rid = str(hdr["Message-ID"]) if hdr["Message-ID"] else None
                        except Exception as exc:  # noqa: BLE001
                            log.warning("prepass: unreadable %s: %s", path, exc)
                            st["errors"] += 1
                            continue
                        chash = maildir.content_hash(raw)
                        key = _msg_key(rid, maildir_key, chash)
                        if key.startswith("ch:"):
                            key, status = _convert_legacy_key(conn, acct, disk_folder, maildir_key, key)
                            if status == "converted":
                                st["mk_converted"] += 1
                            elif status == "collision":
                                st["mk_collisions"].append(f"{acct}/{disk_folder}/{maildir_key}")
                        existed = conn.execute(
                            "SELECT 1 FROM message_ids WHERE account=? AND msg_key=?", (acct, key)
                        ).fetchone()
                        mid, stored_hash = _ensure_identity(conn, acct, key, chash)
                        if existed is None:
                            st["identities_new"] += 1
                        elif stored_hash and stored_hash != chash:
                            # Same (account, Message-ID), different content: the
                            # separate-row rule waits for the R4 golden diff.
                            st["hash_mismatch"] += 1
                        _upsert_location(conn, acct, disk_folder, maildir_key, mid, rel, chash)
                        conn.execute(
                            "UPDATE messages SET mid=?, content_hash=COALESCE(content_hash, ?)"
                            " WHERE account=? AND msg_key=? AND (mid IS NULL OR mid<>?)",
                            (mid, chash, acct, key, mid),
                        )
                        st["hashed"] += 1
                    pending += 1
                    if progress is not None:
                        progress(st["files"], path)
                    if pending >= batch:
                        conn.execute("COMMIT")
                        conn.execute("BEGIN")
                        pending = 0
                conn.execute("COMMIT")
            except sqlite3.OperationalError as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                if not _is_transient_db_error(exc):
                    raise
                # Busy: keep what committed; this account is not fully walked,
                # so its stale locations are not swept this run.
                log.warning("prepass: %s/%s busy, will resume next run: %s", acct, disk_folder, exc)
                walked_all = False
            finally:
                conn.close()
        if walked_all:
            with db.get_conn() as conn:
                cur = conn.execute(
                    "DELETE FROM message_locations WHERE account=? AND seen_at < ?",
                    (acct, started),
                )
                st["locations_swept"] += cur.rowcount or 0
    # Legacy absolute paths → relative (path is not an FTS column, so this
    # does not re-index anything). Batched by id range.
    root = str(maildir.MAILDIR_ROOT).rstrip("/") + "/"
    with db.get_conn() as conn:
        top = conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
    for lo in range(0, top + 1, 2000):
        with db.get_conn() as conn:
            cur = conn.execute(
                "UPDATE messages SET path = substr(path, ?) WHERE id >= ? AND id < ?"
                " AND substr(path, 1, ?) = ?",
                (len(root) + 1, lo, lo + 2000, len(root), root),
            )
            st["paths_relativized"] += cur.rowcount or 0
    with db.get_conn() as conn:
        st["identities_total"] = conn.execute("SELECT COUNT(*) FROM message_ids").fetchone()[0]
        st["locations_total"] = conn.execute("SELECT COUNT(*) FROM message_locations").fetchone()[0]
        st["rows_without_mid"] = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE mid IS NULL").fetchone()[0]
        st["identities_without_row"] = conn.execute(
            "SELECT COUNT(*) FROM message_ids i LEFT JOIN messages m"
            " ON m.account=i.account AND m.msg_key=i.msg_key WHERE m.id IS NULL"
        ).fetchone()[0]
    return st


# ---------------------------------------------------------------------------
# Query grammar + core search (read side)
# ---------------------------------------------------------------------------

# field: prefixes that map to an FTS column-scoped match
_FTS_FIELDS = {"from": "from_text", "to": "to_text", "subject": "subject", "body": "body"}
# field: prefixes pulled out as structured SQL filters
_META_FIELDS = {"account", "folder", "after", "before", "since", "until"}

_TOKEN_RE = re.compile(r'(\w+):"([^"]*)"|(\w+):(\S+)|"([^"]*)"|(\S+)')


def _fts_quote(term: str) -> str:
    """Quote a bare term for FTS5, honoring a trailing ``*`` prefix search."""
    prefix = ""
    t = term
    if t.endswith("*") and len(t) > 1:
        t = t[:-1]
        prefix = "*"
    t = t.replace('"', '""')
    return f'"{t}"{prefix}'


def _date_to_ts(value: str, *, end: bool = False) -> int | None:
    """YYYY-MM-DD → epoch seconds (start-of-day, or +1 day for exclusive end)."""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", value.strip())
    if not m:
        return None
    import datetime as _dt

    try:
        d = _dt.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                         tzinfo=_dt.timezone.utc)
    except ValueError:
        return None
    if end:
        d = d + _dt.timedelta(days=1)
    return int(d.timestamp())


def parse_query(raw: str) -> tuple[str, dict]:
    """Split a raw query into an FTS5 MATCH expression + structured filters.

    Grammar (mirrors himalaya.translate_query's colon style so agents get a
    familiar surface): ``from:`` ``to:`` ``subject:`` ``body:`` → FTS column
    scope; ``account:`` ``folder:`` ``after:``/``since:`` ``before:``/``until:``
    → SQL filters; everything else → free-text MATCH across all columns."""
    filters: dict = {"account": None, "folder": None, "after_ts": None, "before_ts": None}
    fts_parts: list[str] = []
    for m in _TOKEN_RE.finditer(raw or ""):
        fld_q, val_q, fld, val, phrase, bare = m.groups()
        if fld_q is not None:
            field, value = fld_q.lower(), val_q
        elif fld is not None:
            field, value = fld.lower(), val
            is_quoted = False
        else:
            field, value = None, (phrase if phrase is not None else bare)
            is_quoted = phrase is not None
        if not (value := (value or "").strip()) and field is None:
            continue
        # Pass FTS5 boolean operators through as operators (only when typed as
        # bare, uppercase AND/OR/NOT — a quoted "or" stays a literal term).
        if field is None and not is_quoted and value in ("AND", "OR", "NOT"):
            fts_parts.append(value)
            continue
        if field in _META_FIELDS:
            if field == "account":
                filters["account"] = value
            elif field == "folder":
                filters["folder"] = value
            elif field in ("after", "since"):
                filters["after_ts"] = _date_to_ts(value)
            elif field in ("before", "until"):
                filters["before_ts"] = _date_to_ts(value, end=True)
            continue
        if field in _FTS_FIELDS:
            col = _FTS_FIELDS[field]
            # phrase values may contain spaces → keep as one quoted phrase
            fts_parts.append(f"{col}:{_fts_quote(value)}")
            continue
        # bare / quoted free text
        if " " in value:
            fts_parts.append('"' + value.replace('"', '""') + '"')
        elif value:
            fts_parts.append(_fts_quote(value))
    match = " ".join(p for p in fts_parts if p)
    return match, filters


def _hit_view(row: dict) -> dict:
    return {
        "account": row.get("account"),
        "folder": row.get("folder"),
        "disk_folder": row.get("disk_folder"),
        "maildir_key": row.get("maildir_key"),
        "rfc822_id": row.get("rfc822_id"),
        "path": row.get("path"),
        "from": row.get("from_text") or "",
        "to": row.get("to_text") or "",
        "subject": row.get("subject") or "",
        "date": row.get("date_iso") or "",
        "date_ts": row.get("date_ts"),
        "snippet": row.get("snippet") or "",
        "rank": row.get("rank"),
    }


def search_messages(
    query: str,
    *,
    account: str | None = None,
    folder: str | None = None,
    after: str | None = None,
    before: str | None = None,
    limit: int = 25,
    offset: int = 0,
) -> dict:
    """Full-text search across the whole local index. Returns
    ``{query, total, limit, offset, hits: [...]}``.

    ``account``/``folder``/``after``/``before`` kwargs override any inline
    filters of the same name in the query string."""
    match, filters = parse_query(query or "")
    if account:
        filters["account"] = account
    if folder:
        filters["folder"] = folder
    if after:
        filters["after_ts"] = _date_to_ts(after)
    if before:
        filters["before_ts"] = _date_to_ts(before, end=True)

    if not db.search_index_available():
        return {"query": query, "total": 0, "limit": limit, "offset": offset,
                "hits": [], "error": "search index unavailable (FTS5 missing)"}

    if match:
        total, rows = db.search_messages_raw(
            match, account=filters["account"], folder=filters["folder"],
            after_ts=filters["after_ts"], before_ts=filters["before_ts"],
            limit=limit, offset=offset,
        )
    else:
        # No free-text term — structured-filter listing (newest first).
        total, rows = db.list_messages_meta(
            account=filters["account"], folder=filters["folder"],
            after_ts=filters["after_ts"], before_ts=filters["before_ts"],
            limit=limit, offset=offset,
        )
    return {
        "query": query,
        "total": total,
        "limit": limit,
        "offset": offset,
        "hits": [_hit_view(r) for r in rows],
    }


# ---------------------------------------------------------------------------
# Reopen a hit from disk (himalaya's maildir id is not stable, so we never
# round-trip through it). Returns the same dict shape as himalaya.read_message.
# ---------------------------------------------------------------------------


def _resolve_path(path: str | None, account: str | None, disk_folder: str | None,
                  maildir_key: str | None) -> Path | None:
    root = maildir.MAILDIR_ROOT.resolve()
    # Prefer the stored path if it still exists and is under the maildir root.
    if path:
        p = maildir.abs_path(path)
        try:
            rp = p.resolve()
            if rp.is_file() and str(rp).startswith(str(root)):
                return rp
        except OSError:
            pass
    # Fall back: re-resolve from folder + key (survives a new/->cur/ move).
    if account and disk_folder and maildir_key:
        folder_dir = maildir.MAILDIR_ROOT / account / disk_folder
        for sub in ("cur", "new"):
            d = folder_dir / sub
            if not d.is_dir():
                continue
            for f in d.iterdir():
                try:
                    if f.is_file() and maildir.message_key(f.name) == maildir_key:
                        rp = f.resolve()
                        if str(rp).startswith(str(root)):
                            return rp
                except OSError:
                    continue
    return None


def read_hit(
    *,
    path: str | None = None,
    account: str | None = None,
    disk_folder: str | None = None,
    maildir_key: str | None = None,
    rfc822_id: str | None = None,
) -> dict | None:
    """Render a search hit by reading its .eml directly from disk. Guards
    against path traversal (must resolve under MAILDIR_ROOT). Returns None if
    the file can no longer be found."""
    from . import himalaya

    resolved = _resolve_path(path, account, disk_folder, maildir_key)
    if resolved is None:
        return None
    try:
        raw = resolved.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return None
    return himalaya._parse_message(raw, rfc822_id or str(resolved))
