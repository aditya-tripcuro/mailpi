import json as _json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
  name           TEXT PRIMARY KEY,
  email          TEXT NOT NULL,
  display_name   TEXT NOT NULL,
  imap_host      TEXT,
  imap_port      INTEGER,
  smtp_host      TEXT NOT NULL,
  smtp_port      INTEGER NOT NULL,
  alias_of       TEXT REFERENCES accounts(name) ON DELETE CASCADE,
  is_default     INTEGER NOT NULL DEFAULT 0,
  status         TEXT NOT NULL DEFAULT 'pending',
  last_synced_at TEXT,
  created_at     TEXT NOT NULL,
  updated_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_tokens (
  token_hash    TEXT PRIMARY KEY,
  label         TEXT NOT NULL,
  scope         TEXT NOT NULL,
  created_at    TEXT NOT NULL,
  last_used_at  TEXT,
  expires_at    TEXT,
  note          TEXT
);
CREATE TABLE IF NOT EXISTS trusted_senders (
  sender_addr   TEXT PRIMARY KEY,
  trusted_since TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS blocked_image_senders (
  sender_addr   TEXT PRIMARY KEY,
  blocked_since TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS drafts (
  id            TEXT PRIMARY KEY,
  account       TEXT NOT NULL,
  to_addrs      TEXT NOT NULL DEFAULT '',
  cc_addrs      TEXT NOT NULL DEFAULT '',
  bcc_addrs     TEXT NOT NULL DEFAULT '',
  subject       TEXT NOT NULL DEFAULT '',
  body          TEXT NOT NULL DEFAULT '',
  in_reply_to   TEXT,
  refs          TEXT,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL,
  status        TEXT NOT NULL DEFAULT 'draft'
);
CREATE INDEX IF NOT EXISTS idx_drafts_status_updated ON drafts(status, updated_at DESC);
CREATE TABLE IF NOT EXISTS draft_attachments (
  id            TEXT PRIMARY KEY,
  draft_id      TEXT NOT NULL REFERENCES drafts(id) ON DELETE CASCADE,
  filename      TEXT NOT NULL,
  content_type  TEXT NOT NULL,
  size          INTEGER NOT NULL,
  stored_path   TEXT NOT NULL,
  created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_draft_attachments_draft ON draft_attachments(draft_id);
CREATE TABLE IF NOT EXISTS entities (
  id              INTEGER PRIMARY KEY,
  canonical_name  TEXT NOT NULL UNIQUE,
  kind            TEXT NOT NULL,
  data_json       TEXT NOT NULL DEFAULT '{}',
  free_notes      TEXT NOT NULL DEFAULT '',
  confidence      REAL NOT NULL DEFAULT 1.0,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS entity_aliases (
  entity_id  INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  alias      TEXT NOT NULL UNIQUE,
  PRIMARY KEY (entity_id, alias)
);
CREATE TABLE IF NOT EXISTS entity_mentions (
  entity_id   INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  account     TEXT NOT NULL,
  message_id  TEXT NOT NULL,
  role        TEXT,
  added_at    TEXT NOT NULL,
  UNIQUE(entity_id, account, message_id)
);
CREATE INDEX IF NOT EXISTS idx_entity_aliases_entity ON entity_aliases(entity_id);
CREATE INDEX IF NOT EXISTS idx_entity_mentions_entity ON entity_mentions(entity_id);
CREATE INDEX IF NOT EXISTS idx_entity_mentions_message ON entity_mentions(account, message_id);
CREATE TABLE IF NOT EXISTS message_body_cache (
  cache_key      TEXT PRIMARY KEY,    -- "<account>:<folder>:<message_id>:<allow_images>:<view>"
  account        TEXT NOT NULL,
  message_id     TEXT NOT NULL,
  srcdoc         BLOB NOT NULL,
  blocked_count  INTEGER NOT NULL,
  attachments_json TEXT NOT NULL,
  from_addr      TEXT,
  fetched_at     INTEGER NOT NULL,
  last_used_at   INTEGER NOT NULL,
  size_bytes     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mbc_last_used ON message_body_cache(last_used_at);
CREATE INDEX IF NOT EXISTS idx_mbc_account_msg ON message_body_cache(account, message_id);
CREATE TABLE IF NOT EXISTS categories (
  name        TEXT PRIMARY KEY,
  display     TEXT NOT NULL,
  color       TEXT NOT NULL DEFAULT '#888',
  sort_order  INTEGER NOT NULL DEFAULT 100,
  created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS classification_rules (
  id              INTEGER PRIMARY KEY,
  priority        INTEGER NOT NULL DEFAULT 100,
  sender_pattern  TEXT,
  subject_pattern TEXT,
  category        TEXT NOT NULL REFERENCES categories(name) ON DELETE CASCADE,
  enabled         INTEGER NOT NULL DEFAULT 1,
  created_at      TEXT NOT NULL,
  updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rules_priority ON classification_rules(priority, id);
CREATE TABLE IF NOT EXISTS message_classifications (
  account       TEXT NOT NULL,
  message_id    TEXT NOT NULL,
  category      TEXT NOT NULL REFERENCES categories(name) ON DELETE CASCADE,
  source        TEXT NOT NULL,
  confidence    REAL NOT NULL DEFAULT 1.0,
  classified_at TEXT NOT NULL,
  PRIMARY KEY (account, message_id)
);
CREATE INDEX IF NOT EXISTS idx_mc_category ON message_classifications(category);
CREATE INDEX IF NOT EXISTS idx_mc_account ON message_classifications(account);
CREATE TABLE IF NOT EXISTS prune_runs (
  id            INTEGER PRIMARY KEY,
  started_at    TEXT NOT NULL,
  finished_at   TEXT NOT NULL,
  files_removed INTEGER NOT NULL,
  bytes_removed INTEGER NOT NULL,
  dry_run       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_prune_runs_finished ON prune_runs(finished_at DESC);
CREATE TABLE IF NOT EXISTS webhook_subscribers (
  id           INTEGER PRIMARY KEY,
  url          TEXT NOT NULL,
  secret       TEXT NOT NULL,        -- HMAC signing secret
  enc_key      TEXT,                 -- Fernet key (Phase 6a); NULL = plaintext
  label        TEXT NOT NULL DEFAULT '',
  events       TEXT NOT NULL DEFAULT 'mail.received',
  active       INTEGER NOT NULL DEFAULT 1,
  created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS webhook_deliveries (
  id            INTEGER PRIMARY KEY,
  subscriber_id INTEGER NOT NULL REFERENCES webhook_subscribers(id) ON DELETE CASCADE,
  account       TEXT NOT NULL,
  message_key   TEXT NOT NULL,       -- Maildir unique filename (dedupe key)
  payload_json  TEXT NOT NULL DEFAULT '',
  status        TEXT NOT NULL DEFAULT 'pending',  -- pending|delivered|failed|seeded
  attempts      INTEGER NOT NULL DEFAULT 0,
  last_error    TEXT,
  created_at    TEXT NOT NULL,
  delivered_at  TEXT,
  UNIQUE(subscriber_id, account, message_key)
);
CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_status ON webhook_deliveries(status);
CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_account ON webhook_deliveries(account);
CREATE TABLE IF NOT EXISTS api_audit (
  id           INTEGER PRIMARY KEY,
  token_label  TEXT,
  method       TEXT NOT NULL,
  path         TEXT NOT NULL,
  status       INTEGER NOT NULL,
  at           TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sender_classifications (
  sender_addr   TEXT PRIMARY KEY,
  kind          TEXT NOT NULL,        -- person|company|vendor|newsletter|automated
  confidence    REAL NOT NULL DEFAULT 1.0,
  source        TEXT NOT NULL,        -- llm|manual
  classified_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS message_summaries (
  account     TEXT NOT NULL,
  message_id  TEXT NOT NULL,
  summary     TEXT NOT NULL,
  model       TEXT NOT NULL DEFAULT '',
  created_at  TEXT NOT NULL,
  PRIMARY KEY (account, message_id)
);
"""

# ---------------------------------------------------------------------------
# Local full-text search index (plan: "easy search & data retrieval").
#
# `messages` is a normalized content table (one row per indexed message
# location on disk); `messages_fts` is an EXTERNAL-CONTENT FTS5 index over its
# free-text columns, kept in sync by triggers. External-content stores the body
# text only once (on `messages`) while still supporting bm25() ranking and
# snippet() highlighting — contentless FTS5 cannot produce snippets, so it was
# rejected. Kept in its own executescript block (guarded — FTS5 may be absent
# on a stripped sqlite build) so a boot without FTS5 degrades instead of
# crashing.
# ---------------------------------------------------------------------------

SEARCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
  id             INTEGER PRIMARY KEY,          -- FTS external-content rowid
  msg_key        TEXT NOT NULL UNIQUE,         -- dedup key: normalized Message-ID, else mk:<maildir_key>
  rfc822_id      TEXT,                         -- raw Message-ID header (may be NULL)
  account        TEXT NOT NULL,
  folder         TEXT NOT NULL,                -- himalaya-style, slash-separated (display/filter)
  disk_folder    TEXT NOT NULL,               -- on-disk Maildir++ dir name (authoritative for reopen)
  maildir_key    TEXT NOT NULL,               -- maildir.message_key() (unique filename part)
  path           TEXT NOT NULL,               -- absolute .eml path at index time
  from_text      TEXT NOT NULL DEFAULT '',
  to_text        TEXT NOT NULL DEFAULT '',
  subject        TEXT NOT NULL DEFAULT '',
  body           TEXT NOT NULL DEFAULT '',     -- decoded plain text, capped
  date_iso       TEXT,                         -- Date header, ISO-normalized
  date_ts        INTEGER,                      -- epoch seconds, for range filter/sort
  size_bytes     INTEGER NOT NULL DEFAULT 0,
  indexed_at     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_account_folder ON messages(account, folder);
CREATE INDEX IF NOT EXISTS idx_messages_date_ts ON messages(date_ts);
CREATE INDEX IF NOT EXISTS idx_messages_rfc822 ON messages(rfc822_id);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
  subject,
  body,
  from_text,
  to_text,
  content='messages',
  content_rowid='id',
  tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
  INSERT INTO messages_fts(rowid, subject, body, from_text, to_text)
  VALUES (new.id, new.subject, new.body, new.from_text, new.to_text);
END;
CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, subject, body, from_text, to_text)
  VALUES ('delete', old.id, old.subject, old.body, old.from_text, old.to_text);
END;
CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE OF subject, body, from_text, to_text ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, subject, body, from_text, to_text)
  VALUES ('delete', old.id, old.subject, old.body, old.from_text, old.to_text);
  INSERT INTO messages_fts(rowid, subject, body, from_text, to_text)
  VALUES (new.id, new.subject, new.body, new.from_text, new.to_text);
END;
"""


_DEFAULT_CATEGORIES = [
    ("sales",        "Sales",        "#d97706", 10),
    ("travel",       "Travel",       "#0284c7", 20),
    ("billing",      "Billing",      "#dc2626", 30),
    ("personal",     "Personal",     "#16a34a", 40),
    ("newsletter",   "Newsletter",   "#7c3aed", 50),
    ("notification", "Notification", "#0891b2", 60),
    ("other",        "Other",        "#6b7280", 99),
]


def _seed_categories(conn: sqlite3.Connection) -> None:
    row = conn.execute("SELECT COUNT(*) FROM categories").fetchone()
    if row and row[0] > 0:
        return
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )
    for name, display, color, sort in _DEFAULT_CATEGORIES:
        conn.execute(
            "INSERT INTO categories(name, display, color, sort_order, created_at) "
            "VALUES(?,?,?,?,?)",
            (name, display, color, sort, now),
        )


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = str(db_path) if db_path is not None else str(config.DB_PATH)
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    if path != ":memory:":
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    # Wait (rather than immediately erroring) when another connection holds the
    # write lock — matters now that the search backfill/index worker writes
    # concurrently with the live web service against the same WAL database.
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _accounts_has_alias_of(conn: sqlite3.Connection) -> bool:
    rows = conn.execute("PRAGMA table_info(accounts)").fetchall()
    if not rows:
        return False
    cols = {r[1] for r in rows}
    return "alias_of" in cols


def _migrate_accounts_if_needed(conn: sqlite3.Connection) -> None:
    rows = conn.execute("PRAGMA table_info(accounts)").fetchall()
    if not rows:
        return
    cols = {r[1] for r in rows}
    if "alias_of" in cols and "status" in cols and "last_synced_at" in cols:
        return
    count = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
    if count != 0:
        raise RuntimeError(
            f"refusing to migrate accounts table: found {count} rows; expected 0 "
            "(see plan §2.2 — destructive migration is only safe on empty table)"
        )
    conn.execute("BEGIN")
    try:
        conn.execute("DROP TABLE accounts")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def _migrate_api_tokens_expires_at(conn: sqlite3.Connection) -> None:
    """Add ``expires_at`` to ``api_tokens`` if missing (for short-lived
    compose-session tokens — plan §2.5.4)."""
    rows = conn.execute("PRAGMA table_info(api_tokens)").fetchall()
    if not rows:
        return
    cols = {r[1] for r in rows}
    if "expires_at" not in cols:
        conn.execute("ALTER TABLE api_tokens ADD COLUMN expires_at TEXT")


def _migrate_api_tokens_note(conn: sqlite3.Connection) -> None:
    """Add ``note`` to ``api_tokens`` if missing — free-text provenance for
    per-agent keys (Phase 4+ roadmap, Phase 1)."""
    rows = conn.execute("PRAGMA table_info(api_tokens)").fetchall()
    if not rows:
        return
    cols = {r[1] for r in rows}
    if "note" not in cols:
        conn.execute("ALTER TABLE api_tokens ADD COLUMN note TEXT")


def _migrate_entity_mentions_envelope_columns(conn: sqlite3.Connection) -> None:
    """Add folder/subject/date_iso to entity_mentions for the auto-profile
    feature (post-Phase-3 plan §1). Additive ALTER on existing rows leaves
    them with NULL — they'll back-fill the next time the same message is
    re-scanned by the post-mbsync worker."""
    rows = conn.execute("PRAGMA table_info(entity_mentions)").fetchall()
    if not rows:
        return
    cols = {r[1] for r in rows}
    for col, ddl in (
        ("folder", "ALTER TABLE entity_mentions ADD COLUMN folder TEXT"),
        ("subject", "ALTER TABLE entity_mentions ADD COLUMN subject TEXT"),
        ("date_iso", "ALTER TABLE entity_mentions ADD COLUMN date_iso TEXT"),
    ):
        if col not in cols:
            conn.execute(ddl)


def _migrate_api_audit_source_ip(conn: sqlite3.Connection) -> None:
    """Add ``source_ip`` to api_audit so the request trail includes who called."""
    rows = conn.execute("PRAGMA table_info(api_audit)").fetchall()
    if not rows:
        return
    cols = {r[1] for r in rows}
    if "source_ip" not in cols:
        conn.execute("ALTER TABLE api_audit ADD COLUMN source_ip TEXT")


def _migrate_search_schema(conn: sqlite3.Connection) -> bool:
    """Create the FTS5 search index tables/triggers idempotently.

    Guarded because a stripped sqlite build may lack the fts5 module — in that
    case we log and leave search disabled rather than crashing boot. Returns
    True if the FTS index is available."""
    try:
        conn.executescript(SEARCH_SCHEMA)
        return True
    except sqlite3.OperationalError as exc:
        if "fts5" in str(exc).lower() or "no such module" in str(exc).lower():
            import logging

            logging.getLogger("mailpi.db").error(
                "FTS5 unavailable — local mail search disabled: %s", exc
            )
            # Still create the plain `messages` content table so writers don't
            # explode; the FTS virtual table + triggers are simply absent.
            try:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS messages ("
                    " id INTEGER PRIMARY KEY, msg_key TEXT NOT NULL UNIQUE,"
                    " rfc822_id TEXT, account TEXT NOT NULL, folder TEXT NOT NULL,"
                    " disk_folder TEXT NOT NULL, maildir_key TEXT NOT NULL,"
                    " path TEXT NOT NULL, from_text TEXT NOT NULL DEFAULT '',"
                    " to_text TEXT NOT NULL DEFAULT '', subject TEXT NOT NULL DEFAULT '',"
                    " body TEXT NOT NULL DEFAULT '', date_iso TEXT, date_ts INTEGER,"
                    " size_bytes INTEGER NOT NULL DEFAULT 0, indexed_at INTEGER NOT NULL)"
                )
            except sqlite3.OperationalError:
                pass
            return False
        raise


IDENTITY_SCHEMA = """
-- Durable message identity, separate from the rebuildable `messages` search
-- rows: a rebuild (backfill rebuild=True) deletes `messages` but never these,
-- so a message keeps its public `mid` forever. One identity per
-- (account, msg_key): the same Message-ID in two accounts is two identities.
CREATE TABLE IF NOT EXISTS message_ids (
  mid           TEXT PRIMARY KEY,               -- opaque random public id, "m_..."
  account       TEXT NOT NULL,
  msg_key       TEXT NOT NULL,
  content_hash  TEXT,                           -- maildir.content_hash of first copy seen
  created_at    INTEGER NOT NULL,
  UNIQUE(account, msg_key)
);
-- Every on-disk copy of a message (Gmail files one message under INBOX, All
-- Mail, Important...). Keyed by the stable Maildir location; `path` is
-- relative to the Maildir root and refreshed on flag renames.
CREATE TABLE IF NOT EXISTS message_locations (
  account       TEXT NOT NULL,
  disk_folder   TEXT NOT NULL,
  maildir_key   TEXT NOT NULL,
  mid           TEXT NOT NULL REFERENCES message_ids(mid) ON DELETE CASCADE,
  folder        TEXT NOT NULL,
  path          TEXT NOT NULL,
  content_hash  TEXT,
  seen_at       INTEGER NOT NULL,              -- epoch milliseconds
  PRIMARY KEY (account, disk_folder, maildir_key)
);
CREATE INDEX IF NOT EXISTS idx_msgloc_mid ON message_locations(mid);
CREATE INDEX IF NOT EXISTS idx_msgloc_folder ON message_locations(account, folder, mid);
"""


def _migrate_identity(conn: sqlite3.Connection) -> None:
    """Additive: identity/location tables plus `mid`/`content_hash` columns on
    `messages` (eng-review T2). Safe to run repeatedly."""
    conn.executescript(IDENTITY_SCHEMA)
    # The FTS update trigger must fire only for the columns FTS indexes, so
    # stamping mid/content_hash or rewriting path never re-indexes bodies.
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='messages_au'"
    ).fetchone()
    if row is not None and "UPDATE OF" not in (row[0] or "").upper():
        conn.executescript(
            "DROP TRIGGER messages_au;"
            "CREATE TRIGGER messages_au AFTER UPDATE OF subject, body, from_text, to_text"
            " ON messages BEGIN"
            " INSERT INTO messages_fts(messages_fts, rowid, subject, body, from_text, to_text)"
            " VALUES ('delete', old.id, old.subject, old.body, old.from_text, old.to_text);"
            " INSERT INTO messages_fts(rowid, subject, body, from_text, to_text)"
            " VALUES (new.id, new.subject, new.body, new.from_text, new.to_text);"
            " END;"
        )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
    if not cols:
        return
    if "mid" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN mid TEXT")
    if "content_hash" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN content_hash TEXT")
    # NOTE: idx_messages_mid is deliberately NOT built here — on an existing
    # install migrate() runs inside the uvicorn lifespan under the deploy
    # health timeout, and CREATE INDEX over a populated 1.3 GB table can
    # exceed it (fresh installs get it from `bin/mailpi-index --repair` in
    # the same post-deploy step). By-mid lookups scan until then; the
    # rollout requires --repair before agent usage ramps up.


def _migrate_arrival(conn: sqlite3.Connection) -> None:
    """Additive: `messages.arrival_ts` — the .eml file's mtime at index time.

    mbsync names every maildir file with its local delivery/download epoch and
    preserves mtime, so this is the *arrival* clock agents actually want for
    "what landed in the last hour" windows (an RFC Date: header is the sender's
    clock). Window filters fall back to `date_ts` where arrival is NULL (rows
    indexed before this column existed) until `search.repair_index` backfills.

    The companion index is deliberately NOT created here: migrate() runs inside
    the uvicorn lifespan under mailpi-deploy's 60s health timeout, and building
    an index over a 1.3 GB table on SD card can exceed that. It is created
    offline by `bin/mailpi-index --repair` / `search.repair_index`."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
    if cols and "arrival_ts" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN arrival_ts INTEGER")


def search_index_available() -> bool:
    """True iff the messages_fts virtual table exists (FTS5 present)."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages_fts'"
        ).fetchone()
    return row is not None


def migrate(db_path: Path | str | None = None) -> None:
    if db_path != ":memory:" and db_path is None:
        config.ensure_data_dir()
    conn = connect(db_path)
    try:
        _migrate_accounts_if_needed(conn)
        conn.executescript(SCHEMA)
        _migrate_api_tokens_expires_at(conn)
        _migrate_api_tokens_note(conn)
        _migrate_entity_mentions_envelope_columns(conn)
        _migrate_api_audit_source_ip(conn)
        _migrate_search_schema(conn)
        _migrate_identity(conn)
        _migrate_arrival(conn)
        _seed_categories(conn)
    finally:
        conn.close()


@contextmanager
def get_conn() -> Iterator[sqlite3.Connection]:
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


def get_setting(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def delete_setting(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM settings WHERE key=?", (key,))


def get_setting_global(key: str) -> str | None:
    """Connection-less settings read (opens its own conn). Used by the index
    worker's per-folder watermark, which runs outside a request scope."""
    with get_conn() as conn:
        return get_setting(conn, key)


def set_setting_global(key: str, value: str) -> None:
    with get_conn() as conn:
        set_setting(conn, key, value)


# ---------------------------------------------------------------------------
# trusted_senders — per-sender "always show remote images" allowlist.
# Plan §2.5.3: clicking "Always trust <addr>" inserts a row; the message
# preview pipeline checks is_trusted() before sanitizing.
# ---------------------------------------------------------------------------


def is_trusted(addr: str) -> bool:
    addr = (addr or "").strip().lower()
    if not addr:
        return False
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM trusted_senders WHERE sender_addr=?", (addr,)
        ).fetchone()
    return row is not None


def trust_sender(addr: str) -> None:
    addr = (addr or "").strip().lower()
    if not addr:
        return
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO trusted_senders(sender_addr, trusted_since) VALUES(?,?) "
            "ON CONFLICT(sender_addr) DO NOTHING",
            (addr, now),
        )


def untrust_sender(addr: str) -> None:
    addr = (addr or "").strip().lower()
    if not addr:
        return
    with get_conn() as conn:
        conn.execute("DELETE FROM trusted_senders WHERE sender_addr=?", (addr,))


# ---------------------------------------------------------------------------
# blocked_image_senders — opposite of trusted_senders. With the post-Phase-4
# image-policy flip, remote images are shown by default; this table holds the
# "always hide images from this sender" overrides.
# ---------------------------------------------------------------------------


def is_image_blocked(addr: str) -> bool:
    addr = (addr or "").strip().lower()
    if not addr:
        return False
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM blocked_image_senders WHERE sender_addr=?", (addr,)
        ).fetchone()
    return row is not None


def block_sender_images(addr: str) -> None:
    addr = (addr or "").strip().lower()
    if not addr:
        return
    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO blocked_image_senders(sender_addr, blocked_since) VALUES(?,?) "
            "ON CONFLICT(sender_addr) DO NOTHING",
            (addr, now),
        )


def unblock_sender_images(addr: str) -> None:
    addr = (addr or "").strip().lower()
    if not addr:
        return
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM blocked_image_senders WHERE sender_addr=?", (addr,)
        )


def list_blocked_image_senders() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT sender_addr, blocked_since FROM blocked_image_senders "
            "ORDER BY blocked_since DESC"
        ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# message_body_cache — rendered srcdoc cache for /ui/message/{id}/preview.
# The expensive work is: subprocess→himalaya→IMAP fetch→RFC822 parse→bleach.
# We cache the final srcdoc (post-sanitize, image-policy applied) keyed on
# (account, folder, message_id, allow_images, view). Invalidated by mutators
# (flag/move/trash/spam/bulk*). Bounded LRU eviction via cache_evict_to_limit.
# ---------------------------------------------------------------------------


import time as _time


def _now_unix() -> int:
    return int(_time.time())


def cache_key(account: str, folder: str, message_id: str, allow_images: bool, view: str) -> str:
    ai = "1" if allow_images else "0"
    v = (view or "rendered").lower()
    return f"{account}:{folder}:{message_id}:{ai}:{v}"


def cache_get(key: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT srcdoc, blocked_count, attachments_json, from_addr, fetched_at, size_bytes "
            "FROM message_body_cache WHERE cache_key=?",
            (key,),
        ).fetchone()
        if row is None:
            return None
        # Bump last_used_at on read (LRU). One UPDATE per hit is cheap.
        conn.execute(
            "UPDATE message_body_cache SET last_used_at=? WHERE cache_key=?",
            (_now_unix(), key),
        )
    return {
        "srcdoc": row["srcdoc"],
        "blocked_count": row["blocked_count"],
        "attachments_json": row["attachments_json"],
        "from_addr": row["from_addr"],
        "fetched_at": row["fetched_at"],
        "size_bytes": row["size_bytes"],
    }


def cache_put(
    key: str,
    *,
    account: str,
    message_id: str,
    srcdoc: bytes,
    blocked_count: int,
    attachments_json: str,
    from_addr: str | None,
) -> None:
    now = _now_unix()
    size = len(srcdoc) + len(attachments_json.encode("utf-8"))
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO message_body_cache "
            "(cache_key, account, message_id, srcdoc, blocked_count, attachments_json, "
            " from_addr, fetched_at, last_used_at, size_bytes) "
            "VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(cache_key) DO UPDATE SET "
            "  srcdoc=excluded.srcdoc, "
            "  blocked_count=excluded.blocked_count, "
            "  attachments_json=excluded.attachments_json, "
            "  from_addr=excluded.from_addr, "
            "  fetched_at=excluded.fetched_at, "
            "  last_used_at=excluded.last_used_at, "
            "  size_bytes=excluded.size_bytes",
            (
                key, account, message_id, srcdoc, blocked_count, attachments_json,
                from_addr, now, now, size,
            ),
        )
    cache_evict_to_limit()


def cache_invalidate(account: str, message_id: str) -> int:
    """Drop every cache entry for one message (across allow_images/view)."""
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM message_body_cache WHERE account=? AND message_id=?",
            (account, message_id),
        )
        return cur.rowcount or 0


def cache_evict_to_limit() -> int:
    """Trim the cache to within config caps. Returns count dropped."""
    from . import config as _config

    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(size_bytes),0) AS sz FROM message_body_cache"
        ).fetchone()
        n = int(row["n"] or 0)
        sz = int(row["sz"] or 0)
        if n <= _config.CACHE_MAX_ROWS and sz <= _config.CACHE_MAX_BYTES:
            return 0
        batch = int(_config.CACHE_EVICT_BATCH)
        # Delete the oldest-by-last_used_at; if still over, repeat.
        dropped_total = 0
        for _ in range(20):  # bounded retries; each iteration drops `batch`
            cur = conn.execute(
                "DELETE FROM message_body_cache WHERE cache_key IN "
                "(SELECT cache_key FROM message_body_cache ORDER BY last_used_at ASC LIMIT ?)",
                (batch,),
            )
            dropped_total += cur.rowcount or 0
            row = conn.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(size_bytes),0) AS sz FROM message_body_cache"
            ).fetchone()
            n2 = int(row["n"] or 0)
            sz2 = int(row["sz"] or 0)
            if n2 <= _config.CACHE_MAX_ROWS and sz2 <= _config.CACHE_MAX_BYTES:
                break
    return dropped_total


def cache_stats() -> dict:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(size_bytes),0) AS sz FROM message_body_cache"
        ).fetchone()
    return {"rows": int(row["n"] or 0), "bytes": int(row["sz"] or 0)}


# ---------------------------------------------------------------------------
# drafts — server-stored compose autosave (plan §2.5.4).
#
# Schema column ``refs`` stores what the API/UI calls ``references`` (the
# IMAP References header). SQLite reserves the bare word ``references`` for
# its FK clause, so we rename internally and translate at the boundary.
#
# to_addrs/cc_addrs/bcc_addrs are JSON-encoded arrays of strings.
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


def _encode_addrs(value) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        cleaned = [str(v).strip() for v in value if isinstance(v, (str, int, float))]
        cleaned = [v for v in cleaned if v]
        return _json.dumps(cleaned)
    if isinstance(value, str):
        s = value.strip()
        return _json.dumps([s]) if s else ""
    return ""


def _decode_addrs(value) -> list[str]:
    if not value:
        return []
    try:
        data = _json.loads(value)
    except (ValueError, TypeError):
        # Tolerate legacy comma-separated / freeform values.
        return [s.strip() for s in str(value).split(",") if s.strip()]
    if isinstance(data, list):
        return [str(v) for v in data if isinstance(v, (str, int, float)) and str(v)]
    if isinstance(data, str):
        return [data] if data else []
    return []


def _draft_row_to_dict(row) -> dict:
    return {
        "id": row["id"],
        "account": row["account"],
        "to": _decode_addrs(row["to_addrs"]),
        "cc": _decode_addrs(row["cc_addrs"]),
        "bcc": _decode_addrs(row["bcc_addrs"]),
        "subject": row["subject"] or "",
        "body": row["body"] or "",
        "in_reply_to": row["in_reply_to"],
        "references": row["refs"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "status": row["status"],
    }


def upsert_draft(d: dict) -> None:
    """Insert-or-update a draft by id. ``d`` accepts:
        id (required), account (required),
        to/cc/bcc (list[str] or str), subject, body,
        in_reply_to, references, status.
    Timestamps are managed: created_at preserved on update, updated_at advanced.
    """
    if not isinstance(d, dict):
        raise TypeError("upsert_draft: dict required")
    draft_id = str(d.get("id") or "").strip()
    account = str(d.get("account") or "").strip()
    if not draft_id:
        raise ValueError("upsert_draft: 'id' required")
    if not account:
        raise ValueError("upsert_draft: 'account' required")

    now = _now_iso()
    payload = {
        "id": draft_id,
        "account": account,
        "to_addrs": _encode_addrs(d.get("to")),
        "cc_addrs": _encode_addrs(d.get("cc")),
        "bcc_addrs": _encode_addrs(d.get("bcc")),
        "subject": str(d.get("subject") or ""),
        "body": str(d.get("body") or ""),
        "in_reply_to": d.get("in_reply_to") or None,
        "refs": d.get("references") or None,
        "status": str(d.get("status") or "draft"),
        "updated_at": now,
    }
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT created_at FROM drafts WHERE id=?", (draft_id,)
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO drafts(id, account, to_addrs, cc_addrs, bcc_addrs, "
                "subject, body, in_reply_to, refs, created_at, updated_at, status) "
                "VALUES(:id,:account,:to_addrs,:cc_addrs,:bcc_addrs,:subject,:body,"
                ":in_reply_to,:refs,:created_at,:updated_at,:status)",
                {**payload, "created_at": now},
            )
        else:
            conn.execute(
                "UPDATE drafts SET account=:account, to_addrs=:to_addrs, "
                "cc_addrs=:cc_addrs, bcc_addrs=:bcc_addrs, subject=:subject, "
                "body=:body, in_reply_to=:in_reply_to, refs=:refs, "
                "updated_at=:updated_at, status=:status WHERE id=:id",
                payload,
            )


def get_draft(draft_id: str) -> dict | None:
    if not draft_id:
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, account, to_addrs, cc_addrs, bcc_addrs, subject, body, "
            "in_reply_to, refs, created_at, updated_at, status "
            "FROM drafts WHERE id=?",
            (str(draft_id),),
        ).fetchone()
    return _draft_row_to_dict(row) if row else None


def list_drafts(account: str | None = None, limit: int = 50) -> list[dict]:
    try:
        limit_i = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        limit_i = 50
    with get_conn() as conn:
        if account:
            rows = conn.execute(
                "SELECT id, account, to_addrs, cc_addrs, bcc_addrs, subject, body, "
                "in_reply_to, refs, created_at, updated_at, status "
                "FROM drafts WHERE account=? AND status='draft' "
                "ORDER BY updated_at DESC LIMIT ?",
                (account, limit_i),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, account, to_addrs, cc_addrs, bcc_addrs, subject, body, "
                "in_reply_to, refs, created_at, updated_at, status "
                "FROM drafts WHERE status='draft' "
                "ORDER BY updated_at DESC LIMIT ?",
                (limit_i,),
            ).fetchall()
    return [_draft_row_to_dict(r) for r in rows]


def delete_draft(draft_id: str) -> bool:
    """Hard-delete (per plan §2.5.4 'pick hard-delete for simplicity').
    Returns True iff a row was removed."""
    if not draft_id:
        return False
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM drafts WHERE id=?", (str(draft_id),))
        return (cur.rowcount or 0) > 0


def mark_draft_sent(draft_id: str) -> None:
    if not draft_id:
        return
    with get_conn() as conn:
        conn.execute(
            "UPDATE drafts SET status='sent', updated_at=? WHERE id=?",
            (_now_iso(), str(draft_id)),
        )


# ---------------------------------------------------------------------------
# draft_attachments — files staged in ~/.cache/mailpi/compose-attachments/
# while the user composes (plan §2.5.5 write side). Stored bytes live on disk
# (mode 600); the DB only tracks the metadata + the absolute path.
# ---------------------------------------------------------------------------


def _attachment_row_to_dict(row, *, include_path: bool = False) -> dict:
    out = {
        "id": row["id"],
        "draft_id": row["draft_id"],
        "filename": row["filename"],
        "content_type": row["content_type"],
        "size": int(row["size"]),
        "created_at": row["created_at"],
    }
    if include_path:
        out["stored_path"] = row["stored_path"]
    return out


def add_draft_attachment(
    *,
    attach_id: str,
    draft_id: str,
    filename: str,
    content_type: str,
    size: int,
    stored_path: str,
) -> dict:
    if not attach_id or not draft_id:
        raise ValueError("add_draft_attachment: id + draft_id required")
    now = _now_iso()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO draft_attachments(id, draft_id, filename, content_type, "
            "size, stored_path, created_at) VALUES(?,?,?,?,?,?,?)",
            (
                str(attach_id),
                str(draft_id),
                str(filename),
                str(content_type),
                int(size),
                str(stored_path),
                now,
            ),
        )
    return {
        "id": attach_id,
        "draft_id": draft_id,
        "filename": filename,
        "content_type": content_type,
        "size": int(size),
        "created_at": now,
    }


def list_draft_attachments(draft_id: str, *, include_path: bool = False) -> list[dict]:
    if not draft_id:
        return []
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, draft_id, filename, content_type, size, stored_path, "
            "created_at FROM draft_attachments WHERE draft_id=? ORDER BY created_at ASC",
            (str(draft_id),),
        ).fetchall()
    return [_attachment_row_to_dict(r, include_path=include_path) for r in rows]


def get_draft_attachment(attach_id: str) -> dict | None:
    if not attach_id:
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, draft_id, filename, content_type, size, stored_path, "
            "created_at FROM draft_attachments WHERE id=?",
            (str(attach_id),),
        ).fetchone()
    return _attachment_row_to_dict(row, include_path=True) if row else None


def delete_draft_attachment(attach_id: str) -> str | None:
    """Delete one attachment row. Returns the stored_path (so the caller can
    unlink it from disk) or None if no row matched."""
    if not attach_id:
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT stored_path FROM draft_attachments WHERE id=?",
            (str(attach_id),),
        ).fetchone()
        if row is None:
            return None
        path = row["stored_path"]
        conn.execute("DELETE FROM draft_attachments WHERE id=?", (str(attach_id),))
        return path


def delete_all_draft_attachments(draft_id: str) -> list[str]:
    """Delete every attachment row for a draft. Returns the list of stored_paths
    so the caller can unlink them from disk."""
    if not draft_id:
        return []
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT stored_path FROM draft_attachments WHERE draft_id=?",
            (str(draft_id),),
        ).fetchall()
        paths = [r["stored_path"] for r in rows]
        conn.execute("DELETE FROM draft_attachments WHERE draft_id=?", (str(draft_id),))
    return paths


def total_draft_attachments_size(draft_id: str) -> int:
    if not draft_id:
        return 0
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(size), 0) AS total FROM draft_attachments "
            "WHERE draft_id=?",
            (str(draft_id),),
        ).fetchone()
    return int(row["total"] or 0) if row else 0


# ---------------------------------------------------------------------------
# entities / entity_aliases / entity_mentions — plan §4.1.
#
# Thin CRUD only. Merging, conflict resolution, JSON parsing, and any business
# logic live one layer up (next sub-agent's MCP tools). Each helper takes
# ``conn`` so the caller controls transactions.
#
# Known limitation: ``search_entities`` uses SQLite's built-in LOWER(), which
# is ASCII-only. Non-ASCII names won't fold case correctly in v1.
# ---------------------------------------------------------------------------


def _entity_row_to_dict(
    row: sqlite3.Row,
    aliases: list[str],
    mention_count: int,
) -> dict:
    return {
        "id": int(row["id"]),
        "canonical_name": row["canonical_name"],
        "kind": row["kind"],
        "data_json": row["data_json"],
        "free_notes": row["free_notes"],
        "confidence": float(row["confidence"]),
        "aliases": list(aliases),
        "mention_count": int(mention_count),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _aliases_for(conn: sqlite3.Connection, entity_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT alias FROM entity_aliases WHERE entity_id=? ORDER BY alias ASC",
        (int(entity_id),),
    ).fetchall()
    return [r["alias"] for r in rows]


def _mention_count_for(conn: sqlite3.Connection, entity_id: int) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM entity_mentions WHERE entity_id=?",
        (int(entity_id),),
    ).fetchone()
    return int(row["c"] or 0) if row else 0


def insert_entity(
    conn: sqlite3.Connection,
    canonical_name: str,
    kind: str,
    data_json: str = "{}",
    free_notes: str = "",
    confidence: float = 1.0,
) -> int:
    now = _now_iso()
    cur = conn.execute(
        "INSERT INTO entities(canonical_name, kind, data_json, free_notes, "
        "confidence, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
        (
            str(canonical_name),
            str(kind),
            str(data_json),
            str(free_notes),
            float(confidence),
            now,
            now,
        ),
    )
    return int(cur.lastrowid)


def get_entity_by_id(conn: sqlite3.Connection, entity_id: int) -> dict | None:
    row = conn.execute(
        "SELECT id, canonical_name, kind, data_json, free_notes, confidence, "
        "created_at, updated_at FROM entities WHERE id=?",
        (int(entity_id),),
    ).fetchone()
    if row is None:
        return None
    return _entity_row_to_dict(
        row,
        _aliases_for(conn, int(row["id"])),
        _mention_count_for(conn, int(row["id"])),
    )


def get_entity_by_name(conn: sqlite3.Connection, name: str) -> dict | None:
    if not name:
        return None
    row = conn.execute(
        "SELECT id, canonical_name, kind, data_json, free_notes, confidence, "
        "created_at, updated_at FROM entities WHERE canonical_name=?",
        (str(name),),
    ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT id, canonical_name, kind, data_json, free_notes, confidence, "
            "created_at, updated_at FROM entities WHERE id IN "
            "(SELECT entity_id FROM entity_aliases WHERE alias=?)",
            (str(name),),
        ).fetchone()
    if row is None:
        return None
    return _entity_row_to_dict(
        row,
        _aliases_for(conn, int(row["id"])),
        _mention_count_for(conn, int(row["id"])),
    )


def list_entities(
    conn: sqlite3.Connection,
    kind: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> list[dict]:
    try:
        limit_i = max(1, min(int(limit), 1000))
    except (TypeError, ValueError):
        limit_i = 200
    try:
        offset_i = max(0, int(offset))
    except (TypeError, ValueError):
        offset_i = 0
    if kind is None:
        rows = conn.execute(
            "SELECT id, canonical_name, kind, data_json, free_notes, confidence, "
            "created_at, updated_at FROM entities "
            "ORDER BY canonical_name ASC LIMIT ? OFFSET ?",
            (limit_i, offset_i),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, canonical_name, kind, data_json, free_notes, confidence, "
            "created_at, updated_at FROM entities WHERE kind=? "
            "ORDER BY canonical_name ASC LIMIT ? OFFSET ?",
            (str(kind), limit_i, offset_i),
        ).fetchall()
    return [
        _entity_row_to_dict(
            r,
            _aliases_for(conn, int(r["id"])),
            _mention_count_for(conn, int(r["id"])),
        )
        for r in rows
    ]


def search_entities(
    conn: sqlite3.Connection, query: str, limit: int = 10
) -> list[dict]:
    """LIKE-based search across canonical_name, alias, and free_notes.

    Uses SQLite LOWER() (ASCII-only) — non-ASCII case folding is a known v1
    limitation. Returns the union of matches, ordered by canonical_name.
    """
    if not query:
        return []
    try:
        limit_i = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        limit_i = 10
    pattern = "%" + str(query).lower() + "%"
    rows = conn.execute(
        "SELECT DISTINCT e.id, e.canonical_name, e.kind, e.data_json, "
        "e.free_notes, e.confidence, e.created_at, e.updated_at "
        "FROM entities e LEFT JOIN entity_aliases a ON a.entity_id = e.id "
        "WHERE LOWER(e.canonical_name) LIKE ? "
        "OR LOWER(a.alias) LIKE ? "
        "OR LOWER(e.free_notes) LIKE ? "
        "ORDER BY e.canonical_name ASC LIMIT ?",
        (pattern, pattern, pattern, limit_i),
    ).fetchall()
    return [
        _entity_row_to_dict(
            r,
            _aliases_for(conn, int(r["id"])),
            _mention_count_for(conn, int(r["id"])),
        )
        for r in rows
    ]


def update_entity(
    conn: sqlite3.Connection,
    entity_id: int,
    *,
    canonical_name: str | None = None,
    kind: str | None = None,
    data_json: str | None = None,
    free_notes: str | None = None,
    confidence: float | None = None,
) -> dict:
    """Patch only non-None fields. Returns the updated entity dict.

    Raises sqlite3.IntegrityError on canonical_name UNIQUE collision (caller's
    responsibility to handle merges)."""
    sets: list[str] = []
    params: list = []
    if canonical_name is not None:
        sets.append("canonical_name=?")
        params.append(str(canonical_name))
    if kind is not None:
        sets.append("kind=?")
        params.append(str(kind))
    if data_json is not None:
        sets.append("data_json=?")
        params.append(str(data_json))
    if free_notes is not None:
        sets.append("free_notes=?")
        params.append(str(free_notes))
    if confidence is not None:
        sets.append("confidence=?")
        params.append(float(confidence))
    if sets:
        sets.append("updated_at=?")
        params.append(_now_iso())
        params.append(int(entity_id))
        conn.execute(
            f"UPDATE entities SET {', '.join(sets)} WHERE id=?",
            tuple(params),
        )
    got = get_entity_by_id(conn, int(entity_id))
    if got is None:
        raise ValueError(f"update_entity: no entity with id={entity_id}")
    return got


def delete_entity(conn: sqlite3.Connection, entity_id: int) -> None:
    conn.execute("DELETE FROM entities WHERE id=?", (int(entity_id),))


def add_entity_alias(
    conn: sqlite3.Connection, entity_id: int, alias: str
) -> None:
    if not alias:
        return
    conn.execute(
        "INSERT OR IGNORE INTO entity_aliases(entity_id, alias) VALUES(?, ?)",
        (int(entity_id), str(alias)),
    )


def remove_entity_alias(
    conn: sqlite3.Connection, entity_id: int, alias: str
) -> None:
    if not alias:
        return
    conn.execute(
        "DELETE FROM entity_aliases WHERE entity_id=? AND alias=?",
        (int(entity_id), str(alias)),
    )


def list_entity_aliases(
    conn: sqlite3.Connection, entity_id: int
) -> list[str]:
    return _aliases_for(conn, int(entity_id))


def add_entity_mention(
    conn: sqlite3.Connection,
    entity_id: int,
    account: str,
    message_id: str,
    role: str | None = None,
    *,
    folder: str | None = None,
    subject: str | None = None,
    date_iso: str | None = None,
) -> None:
    """Insert (or backfill) a mention. If the row already exists, the envelope
    metadata is updated when the caller now knows it — useful when a profile
    extraction first saw the message via INBOX and now re-encounters it via
    Sent (different folder)."""
    conn.execute(
        "INSERT INTO entity_mentions(entity_id, account, message_id, role, "
        "added_at, folder, subject, date_iso) "
        "VALUES(?,?,?,?,?,?,?,?) "
        "ON CONFLICT(entity_id, account, message_id) DO UPDATE SET "
        "  folder=COALESCE(excluded.folder, entity_mentions.folder), "
        "  subject=COALESCE(excluded.subject, entity_mentions.subject), "
        "  date_iso=COALESCE(excluded.date_iso, entity_mentions.date_iso)",
        (
            int(entity_id),
            str(account),
            str(message_id),
            str(role) if role is not None else None,
            _now_iso(),
            folder,
            subject,
            date_iso,
        ),
    )


def list_entity_mentions(
    conn: sqlite3.Connection, entity_id: int, limit: int = 100
) -> list[dict]:
    try:
        limit_i = max(1, min(int(limit), 1000))
    except (TypeError, ValueError):
        limit_i = 100
    # Order by date_iso (the message's actual Date header) when present, so
    # the user sees the conversation chronologically rather than by ingest
    # time. Falls back to added_at.
    rows = conn.execute(
        "SELECT entity_id, account, message_id, role, added_at, "
        "folder, subject, date_iso "
        "FROM entity_mentions WHERE entity_id=? "
        "ORDER BY COALESCE(date_iso, added_at) DESC LIMIT ?",
        (int(entity_id), limit_i),
    ).fetchall()
    return [
        {
            "entity_id": int(r["entity_id"]),
            "account": r["account"],
            "message_id": r["message_id"],
            "role": r["role"],
            "added_at": r["added_at"],
            "folder": r["folder"],
            "subject": r["subject"],
            "date_iso": r["date_iso"],
        }
        for r in rows
    ]


def list_entities_for_message(
    conn: sqlite3.Connection, account: str, message_id: str
) -> list[dict]:
    rows = conn.execute(
        "SELECT e.id, e.canonical_name, e.kind, e.data_json, e.free_notes, "
        "e.confidence, e.created_at, e.updated_at "
        "FROM entities e "
        "JOIN entity_mentions m ON m.entity_id = e.id "
        "WHERE m.account=? AND m.message_id=? "
        "ORDER BY e.canonical_name ASC",
        (str(account), str(message_id)),
    ).fetchall()
    return [
        _entity_row_to_dict(
            r,
            _aliases_for(conn, int(r["id"])),
            _mention_count_for(conn, int(r["id"])),
        )
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Classification — categories, rules, per-message tags. Plan §2.
# ---------------------------------------------------------------------------


def list_categories() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT name, display, color, sort_order, created_at FROM categories "
            "ORDER BY sort_order ASC, name ASC"
        ).fetchall()
    return [dict(r) for r in rows]


def get_category(name: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT name, display, color, sort_order, created_at FROM categories "
            "WHERE name=?",
            (str(name),),
        ).fetchone()
    return dict(row) if row else None


def upsert_category(name: str, display: str, color: str = "#888", sort_order: int = 100) -> dict:
    name = str(name).strip()
    if not name:
        raise ValueError("category name required")
    now = _now_iso()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO categories(name, display, color, sort_order, created_at) "
            "VALUES(?,?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET "
            "  display=excluded.display, "
            "  color=excluded.color, "
            "  sort_order=excluded.sort_order",
            (name, str(display or name), str(color), int(sort_order), now),
        )
    return get_category(name)  # type: ignore[return-value]


def delete_category(name: str) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM categories WHERE name=?", (str(name),))
        return (cur.rowcount or 0) > 0


def list_rules(enabled_only: bool = False) -> list[dict]:
    with get_conn() as conn:
        if enabled_only:
            rows = conn.execute(
                "SELECT id, priority, sender_pattern, subject_pattern, category, "
                "enabled, created_at, updated_at FROM classification_rules "
                "WHERE enabled=1 ORDER BY priority ASC, id ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, priority, sender_pattern, subject_pattern, category, "
                "enabled, created_at, updated_at FROM classification_rules "
                "ORDER BY priority ASC, id ASC"
            ).fetchall()
    return [
        {
            "id": int(r["id"]),
            "priority": int(r["priority"]),
            "sender_pattern": r["sender_pattern"],
            "subject_pattern": r["subject_pattern"],
            "category": r["category"],
            "enabled": bool(r["enabled"]),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }
        for r in rows
    ]


def insert_rule(
    *,
    priority: int,
    sender_pattern: str | None,
    subject_pattern: str | None,
    category: str,
    enabled: bool = True,
) -> int:
    if not sender_pattern and not subject_pattern:
        raise ValueError("rule needs at least one pattern")
    if not category:
        raise ValueError("rule needs a category")
    now = _now_iso()
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO classification_rules(priority, sender_pattern, subject_pattern, "
            "category, enabled, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
            (
                int(priority),
                sender_pattern or None,
                subject_pattern or None,
                str(category),
                1 if enabled else 0,
                now,
                now,
            ),
        )
        return int(cur.lastrowid)


def update_rule(
    rule_id: int,
    *,
    priority: int | None = None,
    sender_pattern: str | None = None,
    subject_pattern: str | None = None,
    category: str | None = None,
    enabled: bool | None = None,
) -> bool:
    sets: list[str] = []
    params: list = []
    if priority is not None:
        sets.append("priority=?"); params.append(int(priority))
    if sender_pattern is not None:
        sets.append("sender_pattern=?"); params.append(sender_pattern or None)
    if subject_pattern is not None:
        sets.append("subject_pattern=?"); params.append(subject_pattern or None)
    if category is not None:
        sets.append("category=?"); params.append(str(category))
    if enabled is not None:
        sets.append("enabled=?"); params.append(1 if enabled else 0)
    if not sets:
        return False
    sets.append("updated_at=?"); params.append(_now_iso())
    params.append(int(rule_id))
    with get_conn() as conn:
        cur = conn.execute(
            f"UPDATE classification_rules SET {', '.join(sets)} WHERE id=?",
            tuple(params),
        )
        return (cur.rowcount or 0) > 0


def delete_rule(rule_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM classification_rules WHERE id=?", (int(rule_id),)
        )
        return (cur.rowcount or 0) > 0


def get_classification(account: str, message_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT account, message_id, category, source, confidence, classified_at "
            "FROM message_classifications WHERE account=? AND message_id=?",
            (str(account), str(message_id)),
        ).fetchone()
    return dict(row) if row else None


def upsert_classification(
    *,
    account: str,
    message_id: str,
    category: str,
    source: str,
    confidence: float = 1.0,
) -> None:
    if source not in ("rule", "llm", "manual"):
        raise ValueError(f"bad classification source: {source!r}")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO message_classifications(account, message_id, category, "
            "source, confidence, classified_at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(account, message_id) DO UPDATE SET "
            "  category=excluded.category, "
            "  source=excluded.source, "
            "  confidence=excluded.confidence, "
            "  classified_at=excluded.classified_at",
            (
                str(account),
                str(message_id),
                str(category),
                str(source),
                float(confidence),
                _now_iso(),
            ),
        )


def list_classifications_for_account(account: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT account, message_id, category, source, confidence, classified_at "
            "FROM message_classifications WHERE account=?",
            (str(account),),
        ).fetchall()
    return [dict(r) for r in rows]


def category_counts(account: str | None = None) -> dict[str, int]:
    """Counts per category. If account is given, scope to it."""
    with get_conn() as conn:
        if account:
            rows = conn.execute(
                "SELECT category, COUNT(*) AS n FROM message_classifications "
                "WHERE account=? GROUP BY category",
                (str(account),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT category, COUNT(*) AS n FROM message_classifications "
                "GROUP BY category"
            ).fetchall()
    return {r["category"]: int(r["n"]) for r in rows}


def messages_in_category(
    account: str, category: str, limit: int = 1000
) -> set[str]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT message_id FROM message_classifications "
            "WHERE account=? AND category=? LIMIT ?",
            (str(account), str(category), int(limit)),
        ).fetchall()
    return {r["message_id"] for r in rows}


# ---------------------------------------------------------------------------
# Prune history (dashboard tile + bin/mailpi-prune). Each row records one
# real (non-dry-run) prune cycle. Read-mostly.
# ---------------------------------------------------------------------------


def record_prune_run(
    *,
    started_at: str,
    finished_at: str,
    files_removed: int,
    bytes_removed: int,
    dry_run: bool = False,
) -> int:
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO prune_runs(started_at, finished_at, files_removed, "
            "bytes_removed, dry_run) VALUES(?,?,?,?,?)",
            (str(started_at), str(finished_at), int(files_removed),
             int(bytes_removed), 1 if dry_run else 0),
        )
        return int(cur.lastrowid)


def latest_prune_run() -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT id, started_at, finished_at, files_removed, bytes_removed, dry_run "
            "FROM prune_runs WHERE dry_run=0 "
            "ORDER BY finished_at DESC LIMIT 1"
        ).fetchone()
    if row is None:
        return None
    return {
        "id": int(row["id"]),
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "files_removed": int(row["files_removed"]),
        "bytes_removed": int(row["bytes_removed"]),
        "dry_run": bool(row["dry_run"]),
    }


def total_bytes_pruned() -> int:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(bytes_removed), 0) AS b FROM prune_runs WHERE dry_run=0"
        ).fetchone()
    return int(row["b"] or 0) if row else 0


# ---------------------------------------------------------------------------
# api_audit — one row per /api/ request (Phase 4+ roadmap, Phase 3). Written
# by main.ApiAuditMiddleware; bounded by prune_api_audit() at startup.
# ---------------------------------------------------------------------------


def record_api_audit(
    *,
    token_label: str | None,
    method: str,
    path: str,
    status: int,
    at: str,
    source_ip: str | None = None,
) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO api_audit(token_label, method, path, status, at, source_ip) "
            "VALUES(?,?,?,?,?,?)",
            (token_label, str(method), str(path), int(status), str(at), source_ip),
        )


def prune_api_audit(keep: int = 10000, max_age_days: int = 30) -> int:
    """Trim api_audit to the most recent ``keep`` rows AND drop rows older than
    ``max_age_days`` (the at column is ISO-8601, so lexicographic compare works).
    Called at startup and daily by the maintenance job. Returns rows deleted."""
    cutoff = (
        datetime.now(timezone.utc) - timedelta(days=max_age_days)
    ).isoformat(timespec="seconds")
    with get_conn() as conn:
        removed = 0
        cur = conn.execute(
            "DELETE FROM api_audit WHERE id <= (SELECT MAX(id) - ? FROM api_audit)",
            (int(keep),),
        )
        removed += cur.rowcount or 0
        cur = conn.execute("DELETE FROM api_audit WHERE at < ?", (cutoff,))
        removed += cur.rowcount or 0
        return removed


def recent_api_audit(limit: int = 100) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, token_label, method, path, status, at, source_ip "
            "FROM api_audit ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Local-LLM intelligence — sender classifications + message summaries.
# Phase 4+ roadmap, Phase 5.
# ---------------------------------------------------------------------------

SENDER_KINDS = ("person", "company", "vendor", "newsletter", "automated")


def get_sender_classification(sender_addr: str) -> dict | None:
    addr = (sender_addr or "").strip().lower()
    if not addr:
        return None
    with get_conn() as conn:
        row = conn.execute(
            "SELECT sender_addr, kind, confidence, source, classified_at "
            "FROM sender_classifications WHERE sender_addr=?",
            (addr,),
        ).fetchone()
    return dict(row) if row else None


def upsert_sender_classification(
    *, sender_addr: str, kind: str, confidence: float = 1.0, source: str = "llm"
) -> None:
    addr = (sender_addr or "").strip().lower()
    if not addr:
        return
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO sender_classifications"
            "(sender_addr, kind, confidence, source, classified_at) "
            "VALUES(?,?,?,?,?) "
            "ON CONFLICT(sender_addr) DO UPDATE SET "
            "  kind=excluded.kind, confidence=excluded.confidence, "
            "  source=excluded.source, classified_at=excluded.classified_at",
            (addr, str(kind), float(confidence), str(source), _now_iso()),
        )


def list_sender_classifications(limit: int = 500) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT sender_addr, kind, confidence, source, classified_at "
            "FROM sender_classifications ORDER BY classified_at DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]


def get_message_summary(account: str, message_id: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT account, message_id, summary, model, created_at "
            "FROM message_summaries WHERE account=? AND message_id=?",
            (str(account), str(message_id)),
        ).fetchone()
    return dict(row) if row else None


def upsert_message_summary(
    *, account: str, message_id: str, summary: str, model: str = ""
) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO message_summaries"
            "(account, message_id, summary, model, created_at) "
            "VALUES(?,?,?,?,?) "
            "ON CONFLICT(account, message_id) DO UPDATE SET "
            "  summary=excluded.summary, model=excluded.model, "
            "  created_at=excluded.created_at",
            (str(account), str(message_id), str(summary), str(model), _now_iso()),
        )


# ---------------------------------------------------------------------------
# Full-text search index — read + stats helpers. Writes (index_upsert_message)
# live in mailpi/search.py where the worker controls batching/transactions.
# The MATCH string and structured filters are built by mailpi.search.parse_query.
# ---------------------------------------------------------------------------

# Columns returned to callers for each hit (snippet/rank appended by the query).
_SEARCH_COLS = (
    "m.account, m.folder, m.disk_folder, m.maildir_key, m.rfc822_id, m.path, "
    "m.mid, m.arrival_ts, m.from_text, m.to_text, m.subject, m.date_iso, m.date_ts"
)

# Window bounds compare the *arrival* clock first (messages.arrival_ts, the
# mbsync delivery/download mtime agents actually mean by "the last hour") and
# fall back to the RFC Date:-derived date_ts for rows indexed before arrival
# existed. Written as an OR over two indexed columns so SQLite can use a
# MULTI-INDEX OR over idx_messages_arrival_ts / idx_messages_date_ts instead
# of scanning once idx_messages_arrival_ts exists (built OFFLINE by
# bin/mailpi-index --repair — before that, windowed queries scan; the
# COALESCE-free OR form still lets the optimizer pick per-branch indexes,
# though ORDER BY on the effective timestamp temp-sorts the matched rows).
_AFTER_SQL = "(m.arrival_ts >= :after_ts OR (m.arrival_ts IS NULL AND m.date_ts >= :after_ts))"
_BEFORE_SQL = "(m.arrival_ts < :before_ts OR (m.arrival_ts IS NULL AND m.date_ts < :before_ts))"


def search_messages_raw(
    match: str,
    *,
    account: str | None = None,
    folder: str | None = None,
    after_ts: int | None = None,
    before_ts: int | None = None,
    limit: int = 25,
    offset: int = 0,
) -> tuple[int, list[dict]]:
    """Run one FTS5 MATCH + structured filters. Returns (total, rows).

    `match` is a valid FTS5 query string (already sanitized by the caller).
    Rows are bm25-ranked (best first) with a highlighted body snippet. `total`
    is the unpaginated count for the same filter."""
    try:
        limit_i = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        limit_i = 25
    try:
        offset_i = max(0, int(offset))
    except (TypeError, ValueError):
        offset_i = 0
    where = ["messages_fts MATCH :match"]
    params: dict = {"match": match}
    if account:
        where.append("m.account = :account")
        params["account"] = account
    if folder:
        where.append("m.folder = :folder")
        params["folder"] = folder
    if after_ts is not None:
        where.append(_AFTER_SQL)
        params["after_ts"] = int(after_ts)
    if before_ts is not None:
        where.append(_BEFORE_SQL)
        params["before_ts"] = int(before_ts)
    where_sql = " AND ".join(where)
    with get_conn() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) FROM messages_fts JOIN messages m ON m.id = messages_fts.rowid "
            f"WHERE {where_sql}",
            params,
        ).fetchone()[0]
        rows = conn.execute(
            f"SELECT {_SEARCH_COLS}, bm25(messages_fts) AS rank, "
            f"snippet(messages_fts, 1, '<mark>', '</mark>', '…', 12) AS snippet "
            f"FROM messages_fts JOIN messages m ON m.id = messages_fts.rowid "
            f"WHERE {where_sql} ORDER BY rank LIMIT :limit OFFSET :offset",
            {**params, "limit": limit_i, "offset": offset_i},
        ).fetchall()
    return int(total or 0), [dict(r) for r in rows]


def list_messages_meta(
    *,
    account: str | None = None,
    folder: str | None = None,
    after_ts: int | None = None,
    before_ts: int | None = None,
    limit: int = 25,
    offset: int = 0,
) -> tuple[int, list[dict]]:
    """Structured-filter listing with NO full-text term (newest first).

    Used when a query supplies only account:/folder:/after:/before: filters and
    no free text — FTS5 MATCH requires a term, so this path skips the index."""
    try:
        limit_i = max(1, min(int(limit), 200))
    except (TypeError, ValueError):
        limit_i = 25
    try:
        offset_i = max(0, int(offset))
    except (TypeError, ValueError):
        offset_i = 0
    where = ["1=1"]
    params: dict = {}
    if account:
        where.append("m.account = :account"); params["account"] = account
    if folder:
        where.append("m.folder = :folder"); params["folder"] = folder
    if after_ts is not None:
        where.append(_AFTER_SQL); params["after_ts"] = int(after_ts)
    if before_ts is not None:
        where.append(_BEFORE_SQL); params["before_ts"] = int(before_ts)
    where_sql = " AND ".join(where)
    # When a window is active, order by the same effective timestamp the
    # bounds compare (arrival first, Date fallback) so newest-*arrived* is
    # newest-first; without a window keep date_ts ordering so the plain index
    # still serves the sort.
    order = ("COALESCE(m.arrival_ts, m.date_ts) DESC"
             if (after_ts is not None or before_ts is not None)
             else "m.date_ts DESC")
    with get_conn() as conn:
        total = conn.execute(
            f"SELECT COUNT(*) FROM messages m WHERE {where_sql}", params
        ).fetchone()[0]
        rows = conn.execute(
            f"SELECT {_SEARCH_COLS}, 0.0 AS rank, '' AS snippet FROM messages m "
            f"WHERE {where_sql} ORDER BY {order} LIMIT :limit OFFSET :offset",
            {**params, "limit": limit_i, "offset": offset_i},
        ).fetchall()
    return int(total or 0), [dict(r) for r in rows]


def locations_for_mid(mid: str) -> list[dict]:
    """Every recorded on-disk copy of a durable message id, newest-seen first.

    ``read_by_mid`` walks these in order: if the newest copy was pruned or
    moved since the last scan, an older copy (e.g. [Gmail]/All Mail) still
    resolves."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT account, disk_folder, maildir_key, folder, path, seen_at"
            " FROM message_locations WHERE mid=? ORDER BY seen_at DESC",
            (mid,),
        ).fetchall()
    return [dict(r) for r in rows]


def index_stats() -> dict:
    """Row count + approximate stored body size for the search index."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(size_bytes),0) AS sz, "
            "COALESCE(SUM(LENGTH(body)),0) AS body_chars FROM messages"
        ).fetchone()
        accts = conn.execute(
            "SELECT account, COUNT(*) AS n FROM messages GROUP BY account ORDER BY n DESC"
        ).fetchall()
    return {
        "rows": int(row["n"] or 0),
        "raw_bytes": int(row["sz"] or 0),
        "body_chars": int(row["body_chars"] or 0),
        "by_account": {r["account"]: int(r["n"]) for r in accts},
    }


def index_delete_missing(existing_paths_by_key: dict[str, str] | None = None) -> int:
    """Reconcile: drop rows whose on-disk .eml no longer exists. Returns count.
    Checks each stored path with os.path.exists; bounded by table size."""
    import os as _os

    removed = 0
    with get_conn() as conn:
        from . import maildir as _maildir

        rows = conn.execute("SELECT id, path FROM messages").fetchall()
        gone = [
            r["id"] for r in rows
            if not _os.path.exists(str(_maildir.abs_path(r["path"])))
        ]
        for i in range(0, len(gone), 500):
            batch = gone[i : i + 500]
            conn.execute(
                f"DELETE FROM messages WHERE id IN ({','.join('?' * len(batch))})",
                batch,
            )
            removed += len(batch)
    return removed
