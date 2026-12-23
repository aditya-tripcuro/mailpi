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

from . import config, db, himalaya, maildir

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
# rebuilds it as UNIQUE(account, msg_key) — a full-table rebuild that needs
# its own maintenance window on the live 1.3 GB DB (see plan T5). Until then
# the same message in a second account must NOT take over the row: the WHERE
# clause keeps `account` fixed (T3 — previously every index pass flipped the
# row to whichever account was scanned last). The second account's copy is
# still recorded in message_ids/message_locations, and window 1 materializes
# its own row. AGENT CONTRACT until T5 ships: FTS search is per-account
# deduped GLOBALLY, so the same Message-ID arriving in two accounts surfaces
# in one account's search only — cross-account triage must not conclude "no
# copy in account B" from a missing hit; message_locations holds the truth.
_UPSERT_SQL = """
INSERT INTO messages(msg_key, rfc822_id, account, folder, disk_folder, maildir_key,
  path, from_text, to_text, subject, body, date_iso, date_ts, size_bytes, indexed_at,
  mid, content_hash, arrival_ts)
VALUES(:msg_key,:rfc822_id,:account,:folder,:disk_folder,:maildir_key,
  :path,:from_text,:to_text,:subject,:body,:date_iso,:date_ts,:size_bytes,:indexed_at,
  :mid,:content_hash,:arrival_ts)
ON CONFLICT(msg_key) DO UPDATE SET
  rfc822_id=excluded.rfc822_id, folder=excluded.folder,
  disk_folder=excluded.disk_folder, maildir_key=excluded.maildir_key,
  path=excluded.path, from_text=excluded.from_text, to_text=excluded.to_text,
  subject=excluded.subject, body=excluded.body, date_iso=excluded.date_iso,
  date_ts=excluded.date_ts, size_bytes=excluded.size_bytes, indexed_at=excluded.indexed_at,
  mid=excluded.mid, content_hash=excluded.content_hash,
  arrival_ts=COALESCE(excluded.arrival_ts, messages.arrival_ts)
WHERE messages.account = excluded.account
"""


def index_message(conn, account: str, disk_folder: str, maildir_key: str, path: Path,
                  mtime: float | None = None) -> bool:
    """Parse one .eml and upsert its indexed row. Returns True on success.

    ``mtime`` is the file's delivery/download time (iter_messages already
    stat()s every file — pass it through rather than stat()ing twice); it is
    stored as ``arrival_ts``, the arrival clock window filters prefer over the
    RFC Date: header. Triggers propagate the change to messages_fts
    automatically. Robust to a single malformed/oversized message (logs +
    returns False). A file that cannot be READ (vanished mid-scan, EIO,
    perms) raises OSError — callers stop the folder and retry it on a later
    pass rather than advancing the watermark past a message that never
    entered the index."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        log.warning("index_message: unreadable %s: %s", path, exc)
        raise
    try:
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
        if mtime is None:
            try:
                mtime = path.stat().st_mtime
            except OSError:
                mtime = None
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
            "arrival_ts": int(mtime) if mtime else None,
        }
        conn.execute(_UPSERT_SQL, params)
        return True
    except sqlite3.Error:
        # Any DB error — transient lock contention, constraint failure,
        # whatever — must reach the caller: the folder stops and retries,
        # so the watermark never advances past a message that did not land
        # in the index (a permanent-looking error retried per pass is
        # cheaper than mail silently missing from search forever).
        raise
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
        return {"indexed": 0, "folders": 0, "skipped": True,
                "reason": "search index unavailable (FTS5 missing)"}

    batch = max(1, int(config.SEARCH_INDEX_BATCH))
    indexed = 0
    folders = 0
    deferred = 0  # folder-level deferrals (unreadable/busy) this run
    excluded = 0  # malformed/oversized messages permanently skipped
    stop = False
    for account in account_names:
        if stop:
            break
        # One scan unit per SUBDIRECTORY: cur/ and new/ have independent
        # write patterns, so each carries its own watermark and clock-step
        # guard. A shared watermark would let a fresh mtime in one dir hide
        # a backward clock step that stranded mail in the other.
        for disk_folder, folder_dir in maildir.iter_folders(account):
            folders += 1
            for sub in ("cur", "new"):
                scan_dir = folder_dir / sub
                wm_key = _watermark_key(account, disk_folder) + ":" + sub
                tie_wm_key = wm_key + ":tie"
                stored_wm = 0.0
                stored_tie = None
                if since_watermark:
                    try:
                        stored_wm = float(db.get_setting_global(wm_key) or 0.0)
                    except (TypeError, ValueError):
                        stored_wm = 0.0
                    stored_tie = db.get_setting_global(tie_wm_key) or None
                    if stored_wm == 0.0:
                        # First run since the per-subdir split: seed from the
                        # legacy combined watermark so no mail is re-walked.
                        try:
                            legacy = float(db.get_setting_global(
                                _watermark_key(account, disk_folder)) or 0.0)
                        except (TypeError, ValueError):
                            legacy = 0.0
                        if legacy > 0:
                            stored_wm = legacy
                # Clock-step guard: compare THIS subdir's own mtime against
                # its own watermark. If it sits below the watermark, the wall
                # clock jumped backwards after the last pass (RTC-less Pi +
                # NTP step) and mail written during the step has mtimes the
                # watermark filter would strand forever, silently breaking
                # arrival windows. Rescan this subdir from zero (upserts are
                # idempotent, this is rare).
                since = 0.0
                if since_watermark and stored_wm > 0:
                    try:
                        newest_sub = scan_dir.stat().st_mtime
                    except OSError:
                        newest_sub = None
                    if newest_sub is not None and newest_sub < stored_wm - 1.0:
                        # Known edge case (SAFE, accepted): if a file written
                        # under the OLD clock survives with an mtime above the
                        # post-step dir mtime, the rescan restores the watermark
                        # from that file (> dir mtime), so every later pass
                        # re-trips this guard and re-rescans until the dir mtime
                        # catches up or that file moves. Rescans are idempotent
                        # (no mail lost, just repeated work); a precise fix needs
                        # a persisted per-subdir dir-mtime watermark — deferred
                        # as its own change to keep this model stable.
                        log.warning(
                            "index: %s/%s/%s clock stepped backward (dir mtime"
                            " below watermark) — full subdir rescan",
                            account, disk_folder, sub,
                        )
                        # A rescan revisits everything from zero: the stale
                        # tie cursor (keys already processed at the OLD
                        # watermark) must not suppress files at/inside the
                        # old group.
                        stored_tie = None
                    else:
                        # -1µs band so files at EXACTLY the watermark mtime
                        # (a same-mtime tie group cut by a previous capped
                        # run) are re-listed; the tie cursor below skips the
                        # already-done ones.
                        since = max(0.0, stored_wm - 1e-6)
                try:
                    entries = list(maildir.iter_dir_messages(
                        scan_dir, since_mtime=since,
                        strict_mtime=since_watermark,
                    ))
                except OSError as exc:
                    # A file stat() failed mid-listing (vanished/EIO): this
                    # unit must not advance its watermark past mail it never
                    # saw. Defer it; the rest of the run continues.
                    log.warning(
                        "index: %s/%s/%s unreadable during scan, deferring: %s",
                        account, disk_folder, sub, exc,
                    )
                    deferred += 1
                    continue
                if since_watermark:
                    # Process oldest-first so a capped (max_files) run can advance
                    # the watermark to exactly what it processed. Streaming in raw
                    # iterdir() order and advancing to the max mtime *seen* used to
                    # skip every unprocessed older-mtime file forever whenever the
                    # cap stopped the scan mid-folder (a big sync batch): observed
                    # as tens of thousands of mails missing from the index. The
                    # key tiebreak makes same-mtime groups deterministic, so the
                    # tie cursor can resume inside one across passes.
                    entries.sort(key=lambda e: (e[2], e[0]))
                last_processed = None  # (maildir_key, mtime) of the last successful entry
                pending = 0
                batch_start = 0  # first entry of the current (uncommitted) batch
                conn = db.connect()
                try:
                    conn.execute("BEGIN")
                    for i, (maildir_key, path, mtime) in enumerate(entries):
                        if since_watermark and stored_tie and mtime == stored_wm \
                                and maildir_key <= stored_tie:
                            # Candidate for "already processed in a previous
                            # capped pass that stopped inside this same-mtime
                            # group". VERIFY, don't trust: a file delivered LATER
                            # with the same mtime and a sorting-before key would
                            # otherwise be skipped forever. Proof of processing is
                            # an FTS-indexed `messages` row for THIS copy's
                            # IDENTITY, resolved via the per-folder location's mid
                            # — NOT a folder-scoped `messages` lookup (`messages`
                            # is deduplicated by msg_key, so a Gmail copy filed in
                            # two folders has ONE row pointing at ONE folder; a
                            # folder-scoped probe would miss the other copy and
                            # re-index it every pass, starving later folders) and
                            # NOT the `message_locations` row alone (prepass
                            # writes locations for not-yet-indexed mail). A
                            # prepass-located-but-unindexed file's mid has no
                            # messages row → not skipped (indexed). An excluded
                            # file never ran _UPSERT_SQL, so it has no messages
                            # row (with or without a location) → join returns
                            # None → re-listed and re-excluded at this boundary
                            # each pass — bounded noise, never lost mail. Uses
                            # the location PK + idx_messages_mid.
                            seen = conn.execute(
                                "SELECT 1 FROM message_locations l"
                                " JOIN messages m ON m.mid = l.mid"
                                " AND m.account = l.account"
                                " WHERE l.account=? AND l.disk_folder=?"
                                " AND l.maildir_key=?",
                                (account, disk_folder, maildir_key),
                            ).fetchone()
                            if seen:
                                continue

                        try:
                            # SAVEPOINT: index_message writes identity/location
                            # BEFORE the messages row, so a mid-write failure
                            # must not leave partial writes committed for an
                            # entry whose resume point is before it. Rollback to
                            # the savepoint undoes exactly this entry; the
                            # enclosing batch transaction is untouched.
                            conn.execute("SAVEPOINT per_msg")
                            ok = index_message(conn, account, disk_folder, maildir_key, path, mtime=mtime)
                            conn.execute("RELEASE per_msg")
                        except (sqlite3.Error, OSError) as exc:
                            # DB busy, a constraint violation, or an unreadable
                            # file: keep what's committed, stop this folder, and
                            # leave the rest above the watermark for the next
                            # run (a permanent-looking error retried per pass is
                            # cheaper than mail silently missing forever).
                            log.warning(
                                "index: %s/%s failed at %s, deferring %d file(s): %s",
                                account, disk_folder, path.name, len(entries) - i, exc,
                            )
                            deferred += 1
                            try:
                                conn.execute("ROLLBACK TO per_msg")
                                conn.execute("RELEASE per_msg")
                                conn.execute("COMMIT")
                            except sqlite3.Error:
                                try:
                                    conn.execute("ROLLBACK")
                                except Exception:
                                    pass
                                indexed -= pending
                                # Rollback: only batches committed BEFORE the open
                                # one survived — walk the resume point back to the
                                # last committed boundary.
                                last_processed = (
                                    (entries[batch_start - 1][0], entries[batch_start - 1][2])
                                    if batch_start > 0 else None
                                )
                            pending = 0
                            break
                        if not ok:
                            # Malformed/oversized message: permanent — logged
                            # inside index_message, the folder continues. The
                            # savepoint already released with the identity/
                            # location partials; the message is COUNTED as
                            # excluded and reported via index_status so its
                            # absence from search is never silent.
                            excluded += 1
                        if ok:
                            indexed += 1
                            pending += 1
                            if progress is not None:
                                progress(indexed, path)
                        # Advance the resume cursor for BOTH indexed and
                        # permanently-excluded entries. This suppresses repeated
                        # re-parsing ONLY once a strictly-newer file advances
                        # stored_wm past the excluded one: while it remains the
                        # newest file at mtime == stored_wm, the -1µs re-list band
                        # still re-reads and re-excludes it each pass (bounded to
                        # that one corrupt file — never lost mail). Only `ok`
                        # entries grow `pending` (batch sizing / rollback
                        # accounting); an exclusion's partials flush at the next
                        # batch or the final COMMIT, which precedes the watermark
                        # advance below.
                        last_processed = (maildir_key, mtime)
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
                # and never past a file this run did not process. Files at EXACTLY
                # the watermark mtime (a same-mtime burst group, possibly larger
                # than the per-run cap) are re-listed via the 1µs band below the
                # watermark, and a tie cursor records how far processing got —
                # so such a group is neither re-processed forever (starvation)
                # nor lost when a run stops inside it. Watermarks are monotonic
                # (never rewind) except after a detected clock-step rescan, where
                # everything was reprocessed from zero anyway.
                if since_watermark and last_processed is not None:
                    last_key, last_mt = last_processed
                    new_wm = last_mt
                    advanced = new_wm > stored_wm
                    rescanned = since == 0.0 and stored_wm > 0.0
                    if advanced or rescanned:
                        db.set_setting_global(wm_key, repr(float(new_wm)))
                    # The tie cursor only ever moves FORWARD within its mtime: a
                    # file re-listed from the 1µs band below the watermark must
                    # not regress the cursor and reopen finished work.
                    if advanced or rescanned or (new_wm == stored_wm
                            and (stored_tie is None or last_key > stored_tie)):
                        db.set_setting_global(tie_wm_key, last_key)
            if stop:
                break
    return {"indexed": indexed, "folders": folders, "skipped": False,
            "deferred": deferred, "excluded": excluded}


INDEX_RUN_KEY = "index_last_run"  # settings key: JSON record of the latest incremental pass
_REBUILD_BATCH = 5000  # rows per DELETE while --rebuild wipes the index


def _record_run(result: dict, started: float, error: str | None = None) -> None:
    """Persist how the last incremental pass went. The sync hook only
    *schedules* indexing via a fire-and-forget task, so without this a worker
    crash is invisible — index_status (and the agent freshness gate) reads it."""
    import json as _json

    try:
        rec = {
            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "duration_s": round(time.time() - started, 2),
            "indexed": int(result.get("indexed", 0)),
            "folders": int(result.get("folders", 0)),
            "skipped": bool(result.get("skipped")),
            "reason": result.get("reason"),
            "error": error,
        }
        db.set_setting_global(INDEX_RUN_KEY, _json.dumps(rec))
    except Exception:  # noqa: BLE001 — bookkeeping must never break indexing
        log.warning("index: could not record run stats", exc_info=True)


def run_index_pass(*, record: bool = True) -> dict:
    """One bounded incremental pass over all real accounts (watermark-gated,
    capped at SEARCH_INDEX_MAX_PER_RUN). Used by the post-sync worker in the
    web app and by `bin/mailpi-index --run-once` (the timer backstop).

    Takes the cross-process index lock (``config.INDEX_LOCK_PATH`` — the
    systemd timer's ExecStart deliberately has NO flock wrapper; this
    function is the sole lock owner) so timer runs, the web worker, and
    bin --repair exclude each other instead of colliding on SQLite's busy
    timeout; returns skipped when the lock is held."""
    import fcntl

    started = time.time()
    if not config.SEARCH_ENABLED:
        result: dict = {"indexed": 0, "folders": 0, "skipped": True}
        if record:
            _record_run(result, started, error="search disabled")
        return result

    lock_fh = None
    try:
        try:
            config.INDEX_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
            # Append mode: never truncate a lock file other processes hold.
            lock_fh = open(config.INDEX_LOCK_PATH, "a")  # noqa: SIM115 — process lifetime
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Lock genuinely held by another index pass. Leave the recorded
            # last-run untouched: a contention skip must not hide a prior
            # worker crash (index_status reads that record).
            lock_fh.close()
            lock_fh = None
            log.info("index pass: lock held (%s) — skipping", config.INDEX_LOCK_PATH)
            return {"indexed": 0, "folders": 0, "skipped": True,
                    "reason": "index lock held by another process"}
        except OSError as exc:
            # Permission/parent-dir problems are config errors, not contention.
            log.warning("index pass: cannot open lock %s: %s", config.INDEX_LOCK_PATH, exc)
            result = {"indexed": 0, "folders": 0, "skipped": True,
                      "reason": f"index lock unavailable: {exc}"}
            if record:
                _record_run(result, started, error=f"lock unavailable: {exc}")
            return result
        from . import accounts as accounts_mod

        try:
            names = accounts_mod.list_real_account_names()
            result = _index_folders(
                names,
                since_watermark=True,
                max_files=config.SEARCH_INDEX_MAX_PER_RUN,
            )
        except Exception as exc:
            if record:
                _record_run({"indexed": 0}, started, error=str(exc))
            raise
        if record:
            error = None
            parts = []
            if result.get("deferred"):
                parts.append(f"{result['deferred']} folder unit(s) deferred — "
                             "unreadable or busy mail was NOT indexed; some "
                             "recent mail may be missing from search results")
            if result.get("excluded"):
                parts.append(f"{result['excluded']} malformed message(s) "
                             "permanently excluded from the index")
            if parts:
                error = "; ".join(parts)
                result["reason"] = error
            elif result.get("skipped") and result.get("reason"):
                # e.g. FTS5 missing — a skipped run recorded WITHOUT an error
                # would read as healthy in index_status.
                error = result["reason"]
            _record_run(result, started, error=error)
        if result.get("indexed"):
            log.info("index pass: %d messages indexed", result["indexed"])
        return result
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
            finally:
                lock_fh.close()


def run_index_worker() -> dict:
    """Bounded incremental index pass for all real accounts. Safe to call from
    a background thread on every successful mbsync. No-op if disabled or if a
    previous run (in this process OR the timer's process — see
    run_index_pass's flock) is still in flight."""
    global _worker_running
    if not config.SEARCH_ENABLED:
        return {"indexed": 0, "skipped": True}
    if _worker_running:
        log.info("index worker already running — skipping this trigger")
        return {"indexed": 0, "skipped": True}
    _worker_running = True
    try:
        return run_index_pass()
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
    import fcntl

    db.migrate()
    # Serialize against incremental passes: a manual backfill IS indexing,
    # so holding the lock (timer + web worker skip cleanly while it runs) is
    # correct, not an inconvenience.
    lock_fh = None
    try:
        config.INDEX_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        lock_fh = open(config.INDEX_LOCK_PATH, "a")  # noqa: SIM115 — call duration
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_fh.close()
            raise RuntimeError(
                "index lock held by another pass — run the backfill when the "
                "mailpi-index.timer / web worker is idle (it skips cleanly)")
    except OSError as exc:
        if lock_fh is not None:
            lock_fh.close()
        raise RuntimeError(f"cannot open index lock {config.INDEX_LOCK_PATH}: {exc}")
    try:
        return _backfill_locked(account, rebuild=rebuild, reconcile=reconcile,
                                progress=progress)
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
            finally:
                lock_fh.close()


def _backfill_locked(account, *, rebuild, reconcile, progress) -> dict:
    from . import accounts as accounts_mod

    names = [account] if account else accounts_mod.list_real_account_names()
    if rebuild:
        # Batched deletes (AGENTS.md rule): one unbounded DELETE over the
        # whole index would hold the write lock for minutes on the live DB.
        while True:
            with db.get_conn() as conn:
                if account:
                    cur = conn.execute(
                        "DELETE FROM messages WHERE id IN (SELECT id FROM"
                        " messages WHERE account=? LIMIT ?)",
                        (account, _REBUILD_BATCH),
                    )
                else:
                    cur = conn.execute(
                        "DELETE FROM messages WHERE id IN (SELECT id FROM"
                        " messages LIMIT ?)", (_REBUILD_BATCH,))
                if not cur.rowcount:
                    break
                log.info("index: rebuild deleted %d rows so far", cur.rowcount)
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
        # Sticky error flag: ANY unreadable entry/busy folder during the walk
        # suppresses this account's stale-location sweep. Resetting per folder
        # (a busy folder followed by a succeeding one) would sweep locations
        # for mail that was never verified on disk — breaking read_by_mid.
        walk_error = False
        # Only folders FULLY walked this run are swept: iter_folders omits a
        # folder whose cur/ is missing, so an account-wide sweep would delete
        # locations for mail still in that folder (breaking read_by_mid). The
        # sweep is scoped to this set.
        walked_folders: set[str] = set()
        for disk_folder, folder_dir in maildir.iter_folders(acct):
            conn = db.connect()
            try:
                conn.execute("BEGIN")
                pending = 0
                for maildir_key, path, _mtime in maildir.iter_messages(
                        folder_dir, strict_mtime=True):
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
                            # A still-present file we cannot read/parse: its
                            # location row must NOT be swept (the end-of-account
                            # sweep below deletes rows not refreshed this run,
                            # which would break read_by_mid for a file that is
                            # physically still on disk). Defer the sweep by
                            # marking the account's walk incomplete.
                            log.warning("prepass: unreadable %s: %s", path, exc)
                            st["errors"] += 1
                            walk_error = True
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
                # Reached only on a complete, error-free walk of this folder:
                # its stale locations are now eligible for the scoped sweep.
                walked_folders.add(disk_folder)
            except (sqlite3.OperationalError, OSError) as exc:
                if conn.in_transaction:
                    # A ROLLBACK that itself fails (disk full / I/O error) must
                    # not mask the original exception — swallow it and let the
                    # root cause propagate (matches _index_folders).
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                walk_error = True
                if not isinstance(exc, OSError) and not _is_transient_db_error(exc):
                    # A non-transient DB failure (disk full, corruption, schema
                    # mismatch) is not something a later pass recovers from —
                    # fail loud instead of silently finishing a partial prepass
                    # that looks successful. walk_error already suppresses the
                    # sweep; the raise propagates to the CLI's non-zero exit.
                    raise
                # Unreadable entry/dir (strict iteration raises) or a transient
                # busy DB: keep what committed, but this account is not fully
                # walked — its stale locations are not swept this run. Resume
                # next run.
                log.warning("prepass: %s/%s deferred, will resume next run: %s",
                            acct, disk_folder, exc)
                continue
            finally:
                conn.close()
        if not walk_error and walked_folders:
            # Sweep only after a VERIFIED complete walk (a missing Maildir
            # root yields no folders — sweeping then would break read_by_mid
            # for every recorded copy in the account), and ONLY within the
            # folders actually walked: a folder iter_folders omitted (missing
            # cur/) is never swept, so its locations survive. Batched by rowid
            # per the AGENTS.md delete rule: one unbounded DELETE over 10^5
            # location rows would hold the write lock for minutes.
            placeholders = ",".join("?" * len(walked_folders))
            folder_params = tuple(walked_folders)
            while True:
                with db.get_conn() as conn:
                    cur = conn.execute(
                        "DELETE FROM message_locations WHERE rowid IN ("
                        "SELECT rowid FROM message_locations WHERE account=?"
                        f" AND disk_folder IN ({placeholders})"
                        " AND seen_at < ? LIMIT ?)",
                        (acct, *folder_params, started, batch),
                    )
                    swept = cur.rowcount or 0
                    st["locations_swept"] += swept
                if not swept:
                    break
    # Legacy absolute paths → relative (path is not an FTS column, so this
    # does not re-index anything). Batched by id range.
    root = str(maildir.MAILDIR_ROOT).rstrip("/") + "/"
    with db.get_conn() as conn:
        top = conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
    for lo in range(0, top + 1, 2000):
        # Heal rows whose identity postdates their last re-index: a messages
        # row with mid=NULL but a known location takes that location's mid
        # (rows the refresh branch above skipped because their content hash
        # was already recorded). Batched, non-FTS columns only.
        with db.get_conn() as conn:
            cur = conn.execute(
                "UPDATE messages SET mid = (SELECT l.mid FROM message_locations l"
                " WHERE l.account = messages.account"
                " AND l.disk_folder = messages.disk_folder"
                " AND l.maildir_key = messages.maildir_key)"
                " WHERE id >= ? AND id < ? AND mid IS NULL"
                " AND EXISTS (SELECT 1 FROM message_locations l2 WHERE"
                " l2.account = messages.account AND l2.disk_folder = messages.disk_folder"
                " AND l2.maildir_key = messages.maildir_key)",
                (lo, lo + 2000),
            )
            st["mids_backfilled"] = st.get("mids_backfilled", 0) + (cur.rowcount or 0)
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

# `field:` with an empty value (trailing colon before whitespace/EOL) is a
# distinct alternative so it can be rejected loudly instead of slipping
# through as literal text.
_TOKEN_RE = re.compile(r'(\w+):"([^"]*)"|(\w+):(?=\s|$)|(\w+):(\S+)|"([^"]*)"|(\S+)')
# Colon-form tokens that are ordinary prose live in himalaya._PROSE_TOKEN_RE
# (shared — both grammars must draw the prose/grammar line identically).


class QueryFilterError(ValueError):
    """A structured filter value (date/window) is invalid.

    Raised instead of silently dropping the token: an agent must be able to
    trust that a search response honored every filter it sent — the observed
    failure mode (2026-10-22) was an invalid/untranslatable filter silently
    returning unfiltered newest-N, which read as "no new mail"."""


_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
# 30m / 2h / 1d / 7d / 1h30m / 90s — at least one nonzero component.
_RELATIVE_RE = re.compile(r"^(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")


def _resolve_window_value(value: str, *, now: int, end: bool = False) -> int | None:
    """Resolve one window bound to epoch seconds against a single captured
    ``now`` (so every bound in one query shares the same clock reading).

    Two forms:
      * ``YYYY-MM-DD`` — start of day UTC; an exclusive ``before:/until:``
        bound (``end=True``) extends to end-of-day.
      * a relative span — ``30m`` ``2h`` ``1d`` ``1h30m`` ``90s`` — resolved
        to ``now - span``. ``end`` is deliberately ignored here: ``before:1h``
        means ``now - 1h``, not ``now - 1h + 1 day``.

    Returns the epoch bound, or raises QueryFilterError for anything
    unparseable — including empty values (a supplied-but-empty window is a
    caller error, never a silent no-filter)."""
    v = (value or "").strip().lower()
    if not v:
        raise QueryFilterError(
            "empty date/window value (use YYYY-MM-DD or a span like 30m/2h/1d)"
        )
    m = _DATE_RE.match(v)
    if m:
        import datetime as _dt

        try:
            d = _dt.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                             tzinfo=_dt.timezone.utc)
        except ValueError:
            raise QueryFilterError(f"invalid date: {value!r}") from None
        ts = int(d.timestamp())
        if end:
            ts += 86400
        return ts
    m = _RELATIVE_RE.match(v)
    if m:
        days, hours, mins, secs = (int(g or 0) for g in m.groups())
        delta = days * 86400 + hours * 3600 + mins * 60 + secs
        if delta <= 0:
            raise QueryFilterError(f"invalid relative window: {value!r}")
        return now - delta
    raise QueryFilterError(
        f"unsupported date/window value: {value!r} (use YYYY-MM-DD or a span like 30m/2h/1d)"
    )


def _fts_quote(term: str) -> str:
    """Quote a bare term for FTS5, honoring a trailing ``*`` prefix search."""
    prefix = ""
    t = term
    if t.endswith("*") and len(t) > 1:
        t = t[:-1]
        prefix = "*"
    t = t.replace('"', '""')
    return f'"{t}"{prefix}'


def parse_query(raw: str, *, now: int | None = None) -> tuple[str, dict]:
    """Split a raw query into an FTS5 MATCH expression + structured filters.

    Grammar (mirrors himalaya.translate_query's colon style so agents get a
    familiar surface): ``from:`` ``to:`` ``subject:`` ``body:`` → FTS column
    scope; ``account:`` ``folder:`` ``after:``/``since:`` ``before:``/``until:``
    → SQL filters (``YYYY-MM-DD`` or a relative span like ``30m``/``2h``/``1d``);
    everything else → free-text MATCH across all columns.

    Invalid filter values raise QueryFilterError — filters never silently
    vanish. Relative bounds resolve against one ``now`` for the whole query."""
    if now is None:
        now = int(time.time())
    now = int(now)
    filters: dict = {"account": None, "folder": None, "after_ts": None, "before_ts": None}
    fts_parts: list[str] = []
    for m in _TOKEN_RE.finditer(raw or ""):
        fld_q, val_q, fld_empty, fld, val, phrase, bare = m.groups()
        if fld_q is not None:
            field, value = fld_q.lower(), val_q
            is_quoted = True  # value came from quotes — never an operator
        elif fld_empty is not None:
            empty_name = fld_empty.lower()
            if empty_name in _META_FIELDS or empty_name in _FTS_FIELDS:
                # `since:` / `account:` with nothing after the colon: a
                # supplied filter with no value — fail loud, never treat as
                # literal text.
                raise QueryFilterError(f"filter {empty_name!r}: has an empty value")
            if not himalaya._PROSE_TOKEN_RE.match(fld_empty + ":"):
                # "received:" is a filter mistake ("what field is that?") —
                # fail loud like its valued form; only known prose prefixes
                # (Re:/Fwd:/...) stay literal.
                raise QueryFilterError(
                    f"unsupported filter {empty_name!r}: — known filters: "
                    "from: to: subject: body: account: folder: after: "
                    "before: since: until:"
                )
            # Prose like "Re:" / "Fwd:" — an ordinary search term.
            fts_parts.append(_fts_quote(fld_empty + ":"))
            continue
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
            if field in ("account", "folder"):
                if not value:
                    raise QueryFilterError(f"filter {field}: has an empty value")
                filters[field] = value
            elif field in ("after", "since"):
                filters["after_ts"] = _resolve_window_value(value, now=now)
            elif field in ("before", "until"):
                filters["before_ts"] = _resolve_window_value(value, now=now, end=True)
            continue
        if field in _FTS_FIELDS:
            if not value:
                raise QueryFilterError(f"filter {field}: has an empty value")
            col = _FTS_FIELDS[field]
            # phrase values may contain spaces → keep as one quoted phrase
            fts_parts.append(f"{col}:{_fts_quote(value)}")
            continue
        if field is not None:
            # Unknown colon-form. Window-shaped values ("received:1h") or
            # any other value on an unknown filter-like field
            # ("received:invoice") are agent mistakes aimed at this grammar
            # — fail loud rather than silently search an unfiltered or
            # literal result. Genuine prose keeps working via a narrow
            # whitelist: reply prefixes (Re:/Fwd:), clock times (14:30),
            # URLs (https://…), and quoted strings.
            if not is_quoted and himalaya.is_window_value(value) \
                    and not himalaya._PROSE_TOKEN_RE.match(f"{field}:{value}"):
                raise QueryFilterError(
                    f"unsupported time filter {field + ':' + value!r} — use "
                    "since:/after:/before:/until: (e.g. since:1h)"
                )
            if not is_quoted and not himalaya._PROSE_TOKEN_RE.match(f"{field}:{value}"):
                # A QUOTED value ("note:\"hello world\"") is an explicit
                # literal request — always searched as written.
                raise QueryFilterError(
                    f"unsupported filter {field + ':' + value!r} — known "
                    "filters: from: to: subject: body: account: folder: "
                    "after: before: since: until: (quote the term to search "
                    "it literally)"
                )
            fts_parts.append(_fts_quote(f"{field}:{value}"))
            continue
        # bare / quoted free text
        if " " in value:
            fts_parts.append('"' + value.replace('"', '""') + '"')
        elif value:
            fts_parts.append(_fts_quote(value))
    match = " ".join(p for p in fts_parts if p)
    return match, filters


def _hit_view(row: dict) -> dict:
    from . import indexmail  # lazy — no import cycle (indexmail never imports search)

    return {
        "account": row.get("account"),
        "folder": row.get("folder"),
        "disk_folder": row.get("disk_folder"),
        "maildir_key": row.get("maildir_key"),
        # Durable public id (survives index rebuilds) — pass to
        # read_message_by_mid / GET /api/messages/by-mid/{mid}.
        "mid": row.get("mid"),
        # IMAP UID from the maildir filename, for flag/move on maildir-backed
        # accounts — so a search → mutate round-trip needs no re-listing.
        "uid": indexmail.uid_from_maildir_key(row.get("maildir_key")),
        "rfc822_id": row.get("rfc822_id"),
        "path": row.get("path"),
        "from": row.get("from_text") or "",
        "to": row.get("to_text") or "",
        "subject": row.get("subject") or "",
        "date": row.get("date_iso") or "",
        "date_ts": row.get("date_ts"),
        # Local delivery/download time (mbsync preserves mtime). Window
        # filters compare this first, falling back to date_ts.
        "arrival_ts": row.get("arrival_ts"),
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
    now: int | None = None,
) -> dict:
    """Full-text search across the whole local index. Returns
    ``{query, total, limit, offset, filters_applied, hits: [...]}``.

    ``account``/``folder``/``after``/``before`` kwargs override any inline
    filters of the same name in the query string. ``after``/``before`` accept
    ``YYYY-MM-DD`` or a relative span (``30m``/``2h``/``1d``); relative bounds
    resolve against a single ``now`` (pass ``now`` to pin it, e.g. in tests).

    ``filters_applied`` reports the effective epoch bounds actually used —
    including bounds the caller only implied — so a caller can verify the
    window was honored instead of assuming. When only a lower bound is given,
    an implicit upper bound of ``now + 300`` is applied (small slack for
    sender clock skew), completing the double-bounded window that keeps
    far-future poison rows out of results.

    Known limitation (T5, see _UPSERT_SQL): dedup is global, so the same
    Message-ID delivered into TWO accounts is searchable in only one of them
    until the per-account uniqueness rebuild lands."""
    if now is None:
        now = int(time.time())
    now = int(now)
    match, filters = parse_query(query or "", now=now)
    # `is not None` + explicit empty check: consistent with after/before — a
    # supplied-but-empty value is a caller error, never a silent unfilter.
    if account is not None:
        if not account.strip():
            raise QueryFilterError("account filter: has an empty value")
        filters["account"] = account.strip()
    if folder is not None:
        if not folder.strip():
            raise QueryFilterError("folder filter: has an empty value")
        filters["folder"] = folder.strip()
    # `is not None` (not truthiness): an explicitly supplied empty value is a
    # caller error and must fail loud, not silently unfilter.
    if after is not None:
        filters["after_ts"] = _resolve_window_value(after, now=now)
    if before is not None:
        filters["before_ts"] = _resolve_window_value(before, now=now, end=True)
    if filters["after_ts"] is not None and filters["before_ts"] is None:
        filters["before_ts"] = now + 300  # implicit upper bound: double-bound the window

    applied = {
        "account": filters["account"],
        "folder": filters["folder"],
        "after_ts": filters["after_ts"],
        "before_ts": filters["before_ts"],
        "now_ts": now,
        # Window bounds compare arrival (mbsync delivery mtime) first and fall
        # back to the RFC Date: timestamp for rows indexed before arrival_ts
        # existed — see db._AFTER_SQL.
        "basis": "arrival_ts_else_date_ts",
    }

    if not db.search_index_available():
        return {"query": query, "total": 0, "limit": limit, "offset": offset,
                "filters_applied": applied,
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
        "filters_applied": applied,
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
            if rp.is_file() and rp.is_relative_to(root):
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
            try:
                entries = list(d.iterdir())
            except OSError:
                # An unreadable dir here must not abort the whole lookup —
                # read_by_mid walks multiple recorded copies in order.
                continue
            for f in entries:
                try:
                    if f.is_file() and maildir.message_key(f.name) == maildir_key:
                        rp = f.resolve()
                        if rp.is_relative_to(root):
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


def read_by_mid(mid: str) -> dict | None:
    """Render a message by its durable public id (``message_ids.mid``, e.g.
    ``m_k4x…`` — the ``mid`` carried on every search hit).

    This is the reliable search→read round-trip: the mid survives index
    rebuilds, and every recorded on-disk copy is tried newest-seen first, so a
    moved/pruned copy doesn't blind us while another (e.g. [Gmail]/All Mail)
    survives. Returns the same dict shape as ``himalaya.read_message`` (id
    reported as the mid), or None if no copy resolves."""
    from . import himalaya

    for loc in db.locations_for_mid(mid):
        resolved = _resolve_path(loc["path"], loc["account"], loc["disk_folder"],
                                 loc["maildir_key"])
        if resolved is None:
            continue
        try:
            raw = resolved.read_bytes().decode("utf-8", errors="replace")
        except OSError:
            continue
        return himalaya._parse_message(raw, mid)
    return None


def repair_index(*, batch: int = 2000, progress=None) -> dict:
    """One-time index repairs, serialized against incremental passes via the
    same index lock they use. Batched id-range writes, never touches
    FTS-indexed columns (so no re-indexing), idempotent and resumable. Run
    via `bin/mailpi-index --repair`:

      * NULL out poison ``date_ts``/``date_iso`` rows (<= 0 or > now+2d — the
        same clamp extract_index_fields applies to new rows; the year-2611
        rows that broke agent window filters);
      * backfill ``arrival_ts`` from each row's .eml mtime where still NULL
        (resolved through the same path resolver as reads, so rows whose file
        moved since indexing — new/ -> cur/ — are still found);
      * build the window/indexed indexes OFFLINE — deliberately not in
        db.migrate() (60s deploy health timeout on a big DB):
          - idx_messages_arrival_ts: serves windowed queries (MULTI-INDEX OR
            partner of idx_messages_date_ts);
          - idx_messages_account_indexed: covers index_status's
            MAX(indexed_at) per account;
          - idx_messages_mid: read_by_mid + the tie-band "already indexed?"
            probe (message_locations PK → messages.mid).
        (Verified via EXPLAIN QUERY PLAN: the per-account window shape uses
        the account index prefix + temp-sort, so an (account, arrival_ts)
        composite is NOT built — the planner ignores it. If per-account
        windowed listings prove slow on the live store, run ANALYZE (or add
        idx_messages_account_arrival) and re-check EXPLAIN QUERY PLAN — on
        an empty/un-ANALYZEd DB the planner prefers the account index.)
        The CREATE INDEXes hold SQLite's write lock for their duration
        (concurrent WRITERS can hit busy_timeout; readers stay fine under
        WAL), so run this soon after deploying, off-peak.
    """
    import fcntl

    db.migrate()
    # Serialize against the incremental passes (timer + web worker take the
    # same lock): the CREATE INDEXes hold SQLite's write lock, and a
    # colliding index pass would just defer anyway.
    lock_fh = None
    try:
        config.INDEX_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        lock_fh = open(config.INDEX_LOCK_PATH, "a")  # noqa: SIM115 — call duration
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_fh.close()
            lock_fh = None
            raise RuntimeError(
                "index lock held by another pass — run --repair when the "
                "mailpi-index.timer / web worker is idle (it skips cleanly)")
    except OSError as exc:
        if lock_fh is not None:
            lock_fh.close()
        raise RuntimeError(f"cannot open index lock {config.INDEX_LOCK_PATH}: {exc}")
    try:
        st = _repair_locked(batch=batch, progress=progress)
    finally:
        if lock_fh is not None:
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
            finally:
                lock_fh.close()
    return st


def _repair_locked(*, batch: int, progress) -> dict:
    st = {"dates_repaired": 0, "arrival_backfilled": 0, "arrival_missing_file": 0,
          "rows_scanned": 0}
    future = int(time.time()) + 172800
    with db.get_conn() as conn:
        top = conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0]
    for lo in range(0, top + 1, batch):
        hi = lo + batch
        with db.get_conn() as conn:
            cur = conn.execute(
                "UPDATE messages SET date_ts=NULL, date_iso=NULL"
                " WHERE id >= ? AND id < ? AND date_ts IS NOT NULL"
                " AND (date_ts <= 0 OR date_ts > ?)",
                (lo, hi, future),
            )
            st["dates_repaired"] += cur.rowcount or 0
        # arrival backfill: resolve each unbackfilled row's .eml (stored path
        # first, then a folder rescan by key — survives new/->cur/ moves); a
        # missing file keeps NULL (window filters fall back to date_ts).
        with db.get_conn() as conn:
            rows = conn.execute(
                "SELECT id, account, disk_folder, maildir_key, path FROM messages"
                " WHERE arrival_ts IS NULL AND id >= ? AND id < ?",
                (lo, hi),
            ).fetchall()
        updates: list[tuple[int, int]] = []
        for r in rows:
            st["rows_scanned"] += 1
            if progress is not None and st["rows_scanned"] % 500 == 0:
                progress(st["rows_scanned"], maildir.abs_path(r["path"]))
            resolved = _resolve_path(r["path"], r["account"], r["disk_folder"],
                                     r["maildir_key"])
            if resolved is None:
                st["arrival_missing_file"] += 1
                continue
            try:
                updates.append((int(resolved.stat().st_mtime), r["id"]))
            except OSError:
                st["arrival_missing_file"] += 1
        if updates:
            with db.get_conn() as conn:
                conn.executemany("UPDATE messages SET arrival_ts=? WHERE id=?", updates)
                st["arrival_backfilled"] += len(updates)
    # Index builds sort large intermediate data: pin SQLite's temp files next
    # to the DB (the default /var/tmp is a small overlay here and fails with
    # "database or disk is full" mid-build — same hazard as VACUUM, see
    # maintenance.vacuum_now).
    with db.get_conn() as conn:
        conn.execute("PRAGMA temp_store = 1")  # FILE
        _tmpdir = str(config.DB_PATH.parent).replace("'", "''")
        conn.execute(f"PRAGMA temp_store_directory = '{_tmpdir}'")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_arrival_ts ON messages(arrival_ts)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_account_indexed"
            " ON messages(account, indexed_at)"
        )
        conn.execute(
            # Serves read_by_mid AND the tie-band "already indexed?" probe
            # (message_locations PK → messages.mid) in _index_folders and
            # maintenance._dir_stats.
            "CREATE INDEX IF NOT EXISTS idx_messages_mid ON messages(mid)"
        )
    return st
