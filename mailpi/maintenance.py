"""Storage maintenance (upgrade 5): bounded retention for every unbounded
table, orphan sweeps, WAL checkpointing, and a gated monthly VACUUM.

All deletes are batched so the live web service never blocks on a long write
lock, and every trim is safe to run at any time:

- webhook_deliveries: terminal rows (delivered/failed) older than their
  retention are removed only when the message is no longer in INBOX/new —
  the fanout's dedupe reads these rows, so removing them carelessly would
  re-deliver old mail.
- api_audit: row cap (10k) AND age cap (30d) via db.prune_api_audit.
- llm_spend_* settings keys: folded into monthly totals, daily keys >90d dropped.
- entity_mentions: newest 200 per entity kept, mentions older than 730d dropped.
- prune_runs: older than 90d dropped.
- compose attachment staging: dirs whose draft is gone are removed now; dirs
  of live drafts are left alone for 30 days (an abandoned-but-real draft must
  still be sendable).
- messages/FTS: rows whose on-disk .eml is gone are swept via
  db.index_delete_missing (the FTS triggers clean the index automatically).
"""
import json
import logging
import os
import shutil
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import config, db, maildir

log = logging.getLogger("mailpi.maintenance")

WEBHOOK_DELIVERED_DAYS = int(os.environ.get("MAILPI_WEBHOOK_DELIVERED_DAYS", "14"))
WEBHOOK_FAILED_DAYS = int(os.environ.get("MAILPI_WEBHOOK_FAILED_DAYS", "90"))
API_AUDIT_KEEP = int(os.environ.get("MAILPI_API_AUDIT_KEEP", "10000"))
API_AUDIT_DAYS = int(os.environ.get("MAILPI_API_AUDIT_DAYS", "30"))
LLM_SPEND_DAYS = int(os.environ.get("MAILPI_LLM_SPEND_DAYS", "90"))
MENTION_KEEP_PER_ENTITY = int(os.environ.get("MAILPI_MENTION_KEEP", "200"))
MENTION_AGE_DAYS = int(os.environ.get("MAILPI_MENTION_AGE_DAYS", "730"))
PRUNE_RUNS_DAYS = int(os.environ.get("MAILPI_PRUNE_RUNS_DAYS", "90"))
ATTACH_STALE_DAYS = int(os.environ.get("MAILPI_ATTACH_STALE_DAYS", "30"))
VACUUM_FRAGMENT_MIN = float(os.environ.get("MAILPI_VACUUM_FRAG_MIN", "0.10"))
_BATCH = 5000


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def trim_webhook_deliveries() -> int:
    """Remove terminal (delivered/failed) delivery rows past retention whose
    message has left INBOX/new — keeping fanout dedupe intact."""
    now = datetime.now(timezone.utc)
    cutoffs = {
        "delivered": (now - timedelta(days=WEBHOOK_DELIVERED_DAYS)).isoformat(timespec="seconds"),
        "failed": (now - timedelta(days=WEBHOOK_FAILED_DAYS)).isoformat(timespec="seconds"),
    }
    removed = 0
    with db.get_conn() as conn:
        accounts = [r["account"] for r in conn.execute(
            "SELECT DISTINCT account FROM webhook_deliveries").fetchall()]
        for account in accounts:
            try:
                current_keys = {mkey for mkey, _p in maildir.iter_inbox_new(account)}
            except Exception as exc:
                log.warning("webhook trim: skipping %s (maildir unreadable: %s)", account, exc)
                continue
            for status_name, cutoff in cutoffs.items():
                while True:
                    rows = conn.execute(
                        "SELECT id, message_key FROM webhook_deliveries "
                        "WHERE account=? AND status=? AND created_at < ? "
                        "ORDER BY id LIMIT ?",
                        (account, status_name, cutoff, _BATCH),
                    ).fetchall()
                    if not rows:
                        break
                    # Only drop rows whose message has left INBOX/new (the
                    # fanout's dedupe still consults these rows otherwise).
                    doomed = [r["id"] for r in rows if r["message_key"] not in current_keys]
                    if not doomed:
                        break
                    cur = conn.execute(
                        f"DELETE FROM webhook_deliveries WHERE id IN ({','.join('?' * len(doomed))})",
                        doomed,
                    )
                    removed += cur.rowcount or 0
                    if len(doomed) < _BATCH:
                        break
    if removed:
        log.info("webhook_deliveries: removed %d stale rows", removed)
    return removed


def trim_api_audit() -> int:
    return db.prune_api_audit(keep=API_AUDIT_KEEP, max_age_days=API_AUDIT_DAYS)


def trim_llm_spend_keys() -> int:
    """Fold daily llm_spend_YYYY-MM-DD keys older than LLM_SPEND_DAYS into
    monthly totals (llm_spend_month_YYYY-MM), then drop the daily keys."""
    cutoff = date.today() - timedelta(days=LLM_SPEND_DAYS)
    removed = 0
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT key, value FROM settings WHERE key LIKE 'llm_spend_20%'"
        ).fetchall()
        monthly: dict[str, float] = {}
        doomed: list[str] = []
        for r in rows:
            day_str = r["key"][len("llm_spend_"):]
            try:
                day = date.fromisoformat(day_str)
            except ValueError:
                continue  # not a daily key (e.g. a monthly total) — leave it
            if day >= cutoff:
                continue
            try:
                monthly[day.strftime("%Y-%m")] = monthly.get(day.strftime("%Y-%m"), 0.0) + float(r["value"] or 0)
            except ValueError:
                pass
            doomed.append(r["key"])
        for month, total in monthly.items():
            mkey = f"llm_spend_month_{month}"
            row = conn.execute(
                "SELECT value FROM settings WHERE key=?", (mkey,)
            ).fetchone()
            cur_total = float(row["value"] or 0) if row else 0.0
            db.set_setting(conn, mkey, f"{cur_total + total:.6f}")
        for key in doomed:
            db.delete_setting(conn, key)
        removed = len(doomed)
    if removed:
        log.info("llm_spend: archived %d daily keys", removed)
    return removed


def trim_entity_mentions() -> int:
    """Cap mentions per entity and drop ancient ones. The table is keyed by
    (entity_id, account, message_id) — no surrogate id — so the cap keeps the
    newest MENTION_KEEP_PER_ENTITY by (added_at, message_id)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=MENTION_AGE_DAYS)).isoformat(
        timespec="seconds"
    )
    removed = 0
    with db.get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM entity_mentions WHERE added_at < ?", (cutoff,)
        )
        removed += cur.rowcount or 0
        cur = conn.execute(
            "DELETE FROM entity_mentions WHERE (entity_id, account, message_id) IN ("
            "  SELECT entity_id, account, message_id FROM ("
            "    SELECT entity_id, account, message_id,"
            "      ROW_NUMBER() OVER ("
            "        PARTITION BY entity_id"
            "        ORDER BY added_at DESC, message_id DESC) AS rn"
            "    FROM entity_mentions"
            "  ) WHERE rn > :cap"
            ")",
            {"cap": MENTION_KEEP_PER_ENTITY},
        )
        removed += cur.rowcount or 0
    if removed:
        log.info("entity_mentions: removed %d rows", removed)
    return removed


def trim_prune_runs() -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=PRUNE_RUNS_DAYS)).isoformat(
        timespec="seconds"
    )
    with db.get_conn() as conn:
        cur = conn.execute("DELETE FROM prune_runs WHERE finished_at < ?", (cutoff,))
        return cur.rowcount or 0


def reap_compose_attachments() -> int:
    """Remove compose-attachment staging dirs whose draft no longer exists.
    Dirs of live drafts are left for ATTACH_STALE_DAYS (an abandoned draft
    must still be sendable)."""
    import shutil as _shutil

    root = config.ensure_compose_attach_dir()
    cutoff_ts = time.time() - ATTACH_STALE_DAYS * 86400
    removed = 0
    if not root.exists():
        return 0
    with db.get_conn() as conn:
        for child in root.iterdir():
            if not child.is_dir():
                continue
            row = conn.execute(
                "SELECT status FROM drafts WHERE id=?", (child.name,)
            ).fetchone()
            if row is None:
                _shutil.rmtree(child, ignore_errors=True)
                conn.execute(
                    "DELETE FROM draft_attachments WHERE draft_id=?", (child.name,)
                )
                removed += 1
            elif row["status"] != "draft":
                # Sent/abandoned terminal draft: staging files are useless.
                _shutil.rmtree(child, ignore_errors=True)
                conn.execute(
                    "DELETE FROM draft_attachments WHERE draft_id=?", (child.name,)
                )
                removed += 1
            else:
                try:
                    stale = child.stat().st_mtime < cutoff_ts
                except OSError:
                    continue
                if stale:
                    _shutil.rmtree(child, ignore_errors=True)
                    conn.execute(
                        "DELETE FROM draft_attachments WHERE draft_id=?", (child.name,)
                    )
                    removed += 1
    if removed:
        log.info("compose attachments: reaped %d staging dirs", removed)
    return removed


def sweep_orphan_index() -> int:
    """Delete messages/FTS rows whose .eml file no longer exists (mail that
    the daily prune removed from disk)."""
    removed = db.index_delete_missing()
    if removed:
        log.info("messages: swept %d orphans (file gone)", removed)
    return removed


def db_fragmentation() -> float:
    """Free-page fraction of the main DB (0.0 = compact)."""
    with db.get_conn() as conn:
        page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
    if not page_count:
        return 0.0
    return freelist / page_count


def checkpoint_wal() -> bool:
    """Truncate the WAL file after trims. Best-effort."""
    try:
        with db.get_conn() as conn:
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return True
    except Exception as exc:
        log.warning("wal_checkpoint failed: %s", exc)
        return False


def vacuum_now(force: bool = False) -> dict:
    """VACUUM when justified. Automatic path: once per calendar month, only
    when fragmentation exceeds VACUUM_FRAGMENT_MIN, with a disk-space precheck
    (VACUUM needs roughly the DB size free) and a lock probe so we never fight
    the live web app. ``force=True`` (dashboard button / CLI) skips the month
    and fragmentation gates but still checks disk space."""
    db_size = config.DB_PATH.stat().st_size if config.DB_PATH.exists() else 0
    frag = db_fragmentation()
    month = date.today().strftime("%Y-%m")
    result = {"db_bytes": db_size, "fragmentation": round(frag, 4), "vacuumed": False, "reason": ""}

    with db.get_conn() as conn:
        last = db.get_setting(conn, "last_vacuum_month")
        if not force:
            if last == month:
                result["reason"] = "already ran this month"
                return result
            if frag < VACUUM_FRAGMENT_MIN:
                result["reason"] = f"fragmentation {frag:.1%} below {VACUUM_FRAGMENT_MIN:.0%}"
                return result
        free = shutil.disk_usage(str(config.DB_PATH.parent)).free
        if free < db_size * 1.1:
            result["reason"] = f"insufficient disk free ({free} < {int(db_size * 1.1)})"
            return result
        # SQLite builds VACUUM's temp copy next to SQLITE_TMPDIR — which
        # defaults to /tmp, a small tmpfs on the Pi ("database or disk is
        # full" despite GiB free). Point it at the data dir's real filesystem.
        os.environ["SQLITE_TMPDIR"] = str(config.DB_PATH.parent)
        # Lock probe: take a short exclusive transaction to avoid starting a
        # multi-minute VACUUM while the web app is mid-write.
        conn.execute("PRAGMA busy_timeout=2000")
        try:
            conn.execute("BEGIN EXCLUSIVE")
            conn.execute("COMMIT")
        except Exception:
            result["reason"] = "database busy (web app writing); try later"
            return result
        started = time.monotonic()
        conn.execute("PRAGMA busy_timeout=600000")
        # VACUUM builds a temp copy in SQLite's temp dir — which resolves to
        # /var/tmp here, a small overlay (630 MB free) → "database or disk is
        # full" mid-VACUUM despite 53 GiB on /. The explicit pragma (highest
        # priority, deprecated but supported) pins it next to the DB.
        conn.execute(f"PRAGMA temp_store = 1")  # FILE
        _tmpdir = str(config.DB_PATH.parent).replace("'", "''")
        conn.execute(f"PRAGMA temp_store_directory = '{_tmpdir}'")
        conn.execute("VACUUM")
        db.set_setting(conn, "last_vacuum_month", month)
        # Fold the ~DB-sized copy-back WAL back into the main file.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    result["vacuumed"] = True
    result["elapsed_s"] = round(time.monotonic() - started, 1)
    result["fragmentation"] = round(db_fragmentation(), 4)
    log.info(
        "VACUUM completed in %.1fs (was %.1f%% fragmented)",
        result["elapsed_s"], frag * 100,
    )
    return result


def db_storage_info() -> dict:
    """DB-only slice of storage_report (no Maildir walking) — for the
    dashboard card and any caller that just needs size/fragmentation/tables."""
    db_bytes = config.DB_PATH.stat().st_size if config.DB_PATH.exists() else 0
    wal_path = config.DB_PATH.with_name(config.DB_PATH.name + "-wal")
    wal_bytes = wal_path.stat().st_size if wal_path.exists() else 0
    frag = db_fragmentation()
    with db.get_conn() as conn:
        try:
            # dbstat.pgsize is already bytes-per-page-summed — no page_size math.
            by_table = {
                r["name"]: int(r["bytes"])
                for r in conn.execute(
                    "SELECT name, SUM(pgsize) AS bytes FROM dbstat "
                    "GROUP BY name ORDER BY bytes DESC LIMIT 12"
                ).fetchall()
            }
        except Exception:
            by_table = {}
    return {
        "bytes": db_bytes,
        "wal_bytes": wal_bytes,
        "fragmentation": round(frag, 4),
        "vacuum_reclaimable_bytes": int(db_bytes * frag),
        "tables": by_table,
    }


def storage_report(fresh_du: bool = False) -> dict:
    """Where all the bytes live — powers bin/mailpi-storage, /api/health and
    the dashboard card. With fresh_du=True, recomputes per-account Maildir
    sizes (slow on 233k files); otherwise reuses the dashboard's cached du."""

    def _du_account(name: str) -> dict:
        if not fresh_du:
            with db.get_conn() as conn:
                raw = db.get_setting(conn, f"dashboard_storage_{name}")
            if raw:
                try:
                    return json.loads(raw)
                except Exception:
                    pass
            return {"bytes": 0, "files": 0}
        import subprocess

        path = config.MAIL_ROOT / name
        if not path.exists():
            return {"bytes": 0, "files": 0}
        try:
            out = subprocess.run(
                ["du", "-sb", str(path)], capture_output=True, text=True, timeout=600
            ).stdout.split()
            return {"bytes": int(out[0]) if out else 0}
        except Exception:
            return {"bytes": 0, "files": 0}

    accounts = []
    with db.get_conn() as conn:
        names = [
            r["name"]
            for r in conn.execute(
                "SELECT name FROM accounts WHERE alias_of IS NULL ORDER BY name"
            ).fetchall()
        ]
    for n in names:
        info = _du_account(n)
        accounts.append({"name": n, "bytes": int(info.get("bytes") or 0),
                         "files": int(info.get("files") or 0)})

    db_info = db_storage_info()
    cache_stats = db.cache_stats()

    import shutil as _shutil

    mail_root = config.MAIL_ROOT
    usage = _shutil.disk_usage(str(mail_root if mail_root.exists() else Path.home()))
    try:
        from . import llm_provider as _llm

        spend_today = round(_llm.daily_spend_usd(), 4)
    except Exception:
        spend_today = None

    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT status, COUNT(*) AS n FROM webhook_deliveries GROUP BY status"
        ).fetchall()
    webhook_queue = {r["status"]: int(r["n"]) for r in row}

    return {
        "generated_at": _now_iso(),
        "accounts": accounts,
        "mail_total_bytes": sum(a["bytes"] for a in accounts),
        "db": db_info,
        "message_body_cache": cache_stats,
        "disk": {"total_bytes": usage.total, "free_bytes": usage.free},
        "llm_spend_today_usd": spend_today,
        "webhook_queue": webhook_queue,
    }


def _resilient(fn, name: str) -> object:
    """Run one trim with retries — the live web app holds the write lock in
    bursts (index worker, post-sync fanout), and a transient 'database is
    locked' must not abort the whole maintenance pass. Returns the step's
    result, or an {'error': ...} dict after the retries are exhausted."""
    import sqlite3
    import time as _time

    delays = (0.0, 10.0, 25.0)  # ~35s of tolerance per step
    last_exc: Exception | None = None
    for attempt, delay in enumerate(delays):
        if delay:
            _time.sleep(delay)
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            last_exc = exc
            log.warning("%s: attempt %d failed: %s", name, attempt + 1, exc)
        except Exception:
            log.exception("%s: unexpected error", name)
            return {"error": "unexpected error (see logs)"}
    return {"error": f"database busy after {len(delays)} attempts: {last_exc}"}


def run_all(vacuum: bool = False) -> dict:
    """One maintenance pass. Returns a summary dict (JSON-able). Steps that
    couldn't complete (busy DB) report an error entry instead of raising —
    the nightly timer retries everything tomorrow."""
    summary: dict = {"started_at": _now_iso(), "webhook_deliveries_removed": 0,
                     "api_audit_removed": 0, "llm_spend_keys_archived": 0,
                     "entity_mentions_removed": 0, "prune_runs_removed": 0,
                     "compose_attach_dirs_reaped": 0, "index_orphans_swept": 0,
                     "wal_checkpointed": False, "vacuum": None}
    summary["webhook_deliveries_removed"] = _resilient(trim_webhook_deliveries, "webhook_deliveries")
    summary["api_audit_removed"] = _resilient(trim_api_audit, "api_audit")
    summary["llm_spend_keys_archived"] = _resilient(trim_llm_spend_keys, "llm_spend")
    summary["entity_mentions_removed"] = _resilient(trim_entity_mentions, "entity_mentions")
    summary["prune_runs_removed"] = _resilient(trim_prune_runs, "prune_runs")
    summary["compose_attach_dirs_reaped"] = _resilient(reap_compose_attachments, "compose_attachments")
    summary["index_orphans_swept"] = _resilient(sweep_orphan_index, "orphan_sweep")
    summary["wal_checkpointed"] = _resilient(checkpoint_wal, "wal_checkpoint")
    if vacuum:
        summary["vacuum"] = _resilient(lambda: vacuum_now(force=True), "vacuum")
    else:
        summary["vacuum"] = _resilient(lambda: vacuum_now(force=False), "vacuum")
    summary["finished_at"] = _now_iso()
    return summary


# ---------------------------------------------------------------------------
# Index freshness (agent trust surface). The sync hook only *schedules* the
# incremental indexer after a successful sync, so "is the index current?"
# needs its own observable answer: per-account watermark/newest-file lag, the
# last incremental-run record (success OR error — a crashed worker used to be
# invisible), and any sync-hook delivery failures. Expensive scans (INBOX
# directory mtimes) are cached briefly so an agent polling every minute costs
# one scandir per account per TTL, not per call.
# ---------------------------------------------------------------------------

INDEX_STATUS_CACHE_KEY = "index_status_cache"
INDEX_STATUS_CACHE_TTL_S = 60


def _sync_hook_last_error() -> dict | None:
    """Contents of DATA_DIR/sync-hook-last-error, written by bin/mailpi-sync-hook
    on a failed/undeliverable hook POST and cleared on the next success."""
    p = config.DATA_DIR / "sync-hook-last-error"
    try:
        raw = p.read_text()
    except OSError:
        return None
    try:
        rec = json.loads(raw)
    except ValueError:
        return {"error": raw[:500]}
    if not isinstance(rec, dict):
        return {"error": str(rec)[:500]}
    # Nested per-event format: entries persist until their own resolving
    # event succeeds (successful stop -> "stop" resolved; successful start ->
    # "start"; successful classify POST -> "classify-new").
    return rec


def _dir_stats(dir_path, account: str, *, newer_than: float = 0.0,
               tie: tuple[float, str] | None = None, conn=None) -> dict:
    """One scandir over ONE INBOX subdir: newest file mtime and how many
    files are candidates for "not yet indexed" — newer than that subdir's
    watermark, or AT the watermark but not yet proven processed (inside the
    tie group, done means the key's location resolves to an FTS-indexed
    `messages` row; past the cursor means the unprocessed tail of a capped
    group — always PENDING).
    Verification runs AFTER the scandir (no DB connection held during the
    directory walk on SD card)."""
    newest = 0.0
    recent = 0
    scan_errors: list[str] = []
    tie_band_unverified = False
    tie_mt, tie_key = tie if tie else (None, None)
    if not dir_path.is_dir():
        # A missing expected dir (unavailable/unmounted Maildir) must never
        # read as "nothing pending" — surface it like an error.
        return {"newest_mtime": None, "dir_mtime": None, "newer_than": 0,
                "scan_errors": [f"{dir_path}: missing directory"],
                "tie_band_unverified": False}
    try:
        with os.scandir(dir_path) as it:
            entries = list(it)
    except OSError as exc:
        # An unreadable INBOX must never read as "clean / zero pending":
        # surface it so the freshness gate cannot pass blind.
        return {"newest_mtime": None, "dir_mtime": None, "newer_than": 0,
                "scan_errors": [f"{dir_path}: {exc}"],
                "tie_band_unverified": False}
    try:
        # The DIRECTORY's own mtime (not the newest file's) is what the indexer
        # compares against its watermark to detect a backward clock step
        # (search._index_folders). index_status must compare the same quantity,
        # or deleting/archiving the newest INBOX file (which lowers newest_file
        # but not dir mtime) raises a spurious "clock stepped backward" error.
        dir_mtime = dir_path.stat().st_mtime
    except OSError as exc:
        # Can't read the dir mtime right after a successful scandir: don't
        # silently skip the backward-clock-step check — record it.
        dir_mtime = None
        scan_errors.append(f"{dir_path}: {exc}")
    for e in entries:
        try:
            if not e.is_file():
                continue
            mt = e.stat().st_mtime
        except OSError as exc:
            # One file vanishing mid-scan (concurrent new/ -> cur/ rename,
            # prune) must not abort the rest of the directory — but it IS
            # recorded: an unreadable file must not read as "counted".
            scan_errors.append(f"{dir_path.name}: {e.name}: {exc}")
            continue
        if mt > newest:
            newest = mt
        if mt > newer_than:
            recent += 1
        elif tie_mt is not None and mt == tie_mt:
            # Inside the watermark's same-mtime group the watermark alone
            # proves nothing: keys at/before the tie cursor are done only
            # if the indexer actually INDEXED them (a late arrival with an
            # unindexed key is PENDING); keys past the cursor are the
            # unprocessed tail of a capped group — always PENDING. Proof is an
            # FTS-indexed `messages` row for the file's IDENTITY, resolved via
            # the per-folder location's mid (NOT a folder-scoped `messages`
            # lookup: `messages` is deduped by msg_key, so a Gmail copy in two
            # folders has ONE row pointing at ONE folder — a folder-scoped probe
            # would false-PEND the other copy; matches search._index_folders).
            if maildir.message_key(e.name) > tie_key:
                recent += 1
            elif conn is None:
                tie_band_unverified = True
                recent += 1  # cannot verify — count, never false-clean
            else:
                seen = conn.execute(
                    "SELECT 1 FROM message_locations l"
                    " JOIN messages m ON m.mid = l.mid AND m.account = l.account"
                    " WHERE l.account=? AND l.disk_folder=? AND l.maildir_key=?",
                    (account, "INBOX", maildir.message_key(e.name)),
                ).fetchone()
                if seen is None:
                    recent += 1
    return {"newest_mtime": int(newest) if newest else None,
            "dir_mtime": dir_mtime, "newer_than": recent,
            "scan_errors": scan_errors, "tie_band_unverified": tie_band_unverified}


def index_status(*, refresh: bool = False) -> dict:
    """Search-index freshness report for agents (MCP `index_status` tool and
    GET /api/index-status). Counts and estimates are labeled as such: an
    exact unindexed count would require walking every folder, which this
    deliberately does not do on a busy store."""
    import json as _json

    now = int(time.time())
    cached_accounts = None
    cached_at = None
    cached_rows = None
    cached_rows_without_mid = None
    if not refresh:
        try:
            with db.get_conn() as conn:
                raw = db.get_setting(conn, INDEX_STATUS_CACHE_KEY)
            if raw:
                cached = _json.loads(raw)
                age = now - int(cached.get("computed_at", 0))
                if 0 <= age < INDEX_STATUS_CACHE_TTL_S:
                    # [] is a valid account list (empty install) — only None
                    # / corrupt shapes fall through to a recompute.
                    if isinstance(cached.get("accounts"), list):
                        cached_accounts = cached["accounts"]
                        cached_at = cached.get("computed_at")
                    r = cached.get("rows")
                    if isinstance(r, int) and not isinstance(r, bool):
                        cached_rows = r
                    rwm = cached.get("rows_without_mid")
                    if isinstance(rwm, int) and not isinstance(rwm, bool):
                        cached_rows_without_mid = rwm
        except (ValueError, TypeError, KeyError):
            pass

    from . import accounts as accounts_mod
    from . import search as search_mod

    run_raw = None
    try:
        with db.get_conn() as conn:
            run_raw = db.get_setting(conn, search_mod.INDEX_RUN_KEY)
    except (ValueError, TypeError):
        pass
    try:
        last_run = _json.loads(run_raw) if run_raw else None
    except ValueError:
        last_run = None

    if cached_accounts is not None:
        # Cheap reads stay live (a brand-new hook failure or worker crash must
        # be visible immediately); only the expensive per-account INBOX
        # directory scans are served from the cache.
        per_account = cached_accounts
    else:
        per_account = []
        for name in accounts_mod.list_real_account_names():
            # Per-SUBDIR watermarks: a global max across accounts/folders
            # would let one current folder mask another account's stalled
            # INBOX (estimate silently 0); cur/ and new/ advance
            # independently (round-13 per-subdir indexer — one watermark
            # per subdir, no legacy global key is read).
            recent = 0
            newest_file = 0.0
            scan_errors: list[str] = []
            with db.get_conn() as conn:
                for sub in ("cur", "new"):
                    wm_raw = db.get_setting(
                        conn, f"search_scan_ts:{name}:INBOX:{sub}")
                    try:
                        sub_wm = float(wm_raw or 0.0)
                    except (TypeError, ValueError):
                        sub_wm = 0.0
                    tie_raw = db.get_setting(
                        conn, f"search_scan_ts:{name}:INBOX:{sub}:tie")
                    tie = ((sub_wm, tie_raw)
                           if tie_raw and sub_wm > 0 else None)
                    stats = _dir_stats(
                        maildir.MAILDIR_ROOT / name / "INBOX" / sub,
                        name, newer_than=sub_wm, tie=tie, conn=conn)
                    recent += stats["newer_than"]
                    scan_errors.extend(stats["scan_errors"])
                    # Backward clock step, not yet rescanned: files written
                    # during the step sit BELOW the watermark — the estimate
                    # would read clean, so surface the condition explicitly
                    # until the next index pass's full subdir rescan fixes it.
                    if sub_wm > 0 and stats["dir_mtime"] is not None \
                            and stats["dir_mtime"] < sub_wm - 1.0:
                        scan_errors.append(
                            f"INBOX/{sub}: dir mtime below watermark (clock"
                            " stepped backward — rescan pending)")
                    if stats["newest_mtime"]:
                        newest_file = max(newest_file, stats["newest_mtime"])
                newest_indexed = conn.execute(
                    "SELECT MAX(indexed_at) FROM messages WHERE account=?", (name,)
                ).fetchone()[0]
            acct = accounts_mod.get_account(name) or {}
            per_account.append({
                "name": name,
                "status": acct.get("status"),
                "last_synced_at": acct.get("last_synced_at"),
                # estimate: INBOX files with mtime above their subdir's
                # watermark (not an exact unindexed count — flag moves and
                # re-saves bump mtimes too); tie-band members are
                # index-verified (location→messages by mid) when present
                "inbox_unindexed_estimate": recent,
                "inbox_newest_file_ts": int(newest_file) if newest_file else None,
                # non-empty when the INBOX could not be scanned: the estimate
                # is then UNKNOWN, never "clean"
                "inbox_scan_errors": scan_errors,
                "newest_indexed_at": newest_indexed,
            })

    if cached_accounts is not None and cached_rows is not None:
        index_rows = cached_rows
        rows_without_mid = cached_rows_without_mid
        if rows_without_mid is None:
            # legacy cache entry predating the key — one cheap COUNT
            with db.get_conn() as conn:
                rows_without_mid = int(conn.execute(
                    "SELECT COUNT(*) FROM messages WHERE mid IS NULL"
                ).fetchone()[0])
            # refresh the entry so the gap doesn't recur on every poll —
            # keep cached_at (NOT now) so stale accounts aren't granted a
            # fresh TTL
            try:
                with db.get_conn() as conn:
                    db.set_setting(conn, INDEX_STATUS_CACHE_KEY, _json.dumps({
                        "computed_at": cached_at, "accounts": per_account,
                        "rows": index_rows, "rows_without_mid": rows_without_mid,
                    }))
            except Exception:  # noqa: BLE001
                pass
    else:
        # Cheap COUNTs only — db.index_stats() would SUM(LENGTH(body)) and
        # GROUP BY across the whole index on every call.
        with db.get_conn() as conn:
            index_rows = int(conn.execute(
                "SELECT COUNT(*) FROM messages").fetchone()[0])
            rows_without_mid = int(conn.execute(
                "SELECT COUNT(*) FROM messages WHERE mid IS NULL").fetchone()[0])

    # rows_without_mid: identity-backfill completeness — rows with mid=NULL
    # predate the offline prepass and their hits cannot complete the by-mid
    # roundtrip until `bin/mailpi-index --prepass` runs (rollout docs).
    report = {
        "computed_at": now,
        "index_rows": index_rows,
        "rows_without_mid": rows_without_mid,
        "last_index_run": last_run,
        "sync_hook_last_error": _sync_hook_last_error(),
        "accounts": per_account,
    }
    if cached_at is not None:
        report["accounts_cached"] = True
        report["accounts_cached_at"] = cached_at
    else:
        try:
            with db.get_conn() as conn:
                db.set_setting(conn, INDEX_STATUS_CACHE_KEY, _json.dumps({
                    "computed_at": now, "accounts": per_account, "rows": index_rows,
                    "rows_without_mid": rows_without_mid,
                }))
        except Exception:  # noqa: BLE001 — cache is best-effort
            pass
    return report
