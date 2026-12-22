import os
from pathlib import Path

DATA_DIR = Path(os.environ.get("MAILPI_DATA_DIR", Path.home() / ".local" / "share" / "mailpi"))
# Root of the Maildir mirror (one subdir per account). Stored message paths are
# relative to this, so the mirror can move (encrypted volume, Docker bind mount)
# without rewriting the index.
MAIL_ROOT = Path(os.environ.get("MAILPI_MAIL_ROOT", Path.home() / "Mail"))
DB_PATH = DATA_DIR / "app.db"
SECRET_KEY_PATH = DATA_DIR / "secret.key"
# Overridable so two instances on one hostname (e.g. a staging copy on another
# port) don't overwrite each other's login cookie; cookies ignore the port.
SESSION_COOKIE = os.environ.get("MAILPI_SESSION_COOKIE", "mailpi_session")
# Double-submit CSRF cookie (readable by JS so forms can stamp it).
CSRF_COOKIE = "mailpi_csrf"
SESSION_MAX_AGE = 60 * 60 * 24 * 30

# Agent/automation bearer token for the stdio MCP server (mailpi.mcp_server).
# The file only DELIVERS the secret to spawned clients; every call is
# validated against the api_tokens table (mint with `bin/mailpi-token`), so a
# token can be one-per-agent and revoked independently. Keep the file 0600 —
# the server refuses a group/world-readable one.
MCP_AGENT_TOKEN_PATH = Path(
    os.environ.get("MAILPI_MCP_TOKEN_FILE")
    or Path.home() / ".config" / "mailpi" / "agent.token"
)

# Cross-process mutual exclusion for incremental index passes (web worker,
# mailpi-index.timer's bin call, and bin --repair all flock this file;
# search.run_index_pass is the sole lock owner — the systemd unit deliberately
# has no flock(1) wrapper, which would double-lock).
INDEX_LOCK_PATH = Path(
    os.environ.get("MAILPI_INDEX_LOCK")
    or Path.home() / ".config" / "mailpi" / "mailpi-index.lock"
)

# Plan §2.5.5 (write side): staging dir for compose-modal attachments before
# send. One subdirectory per draft id; files named ``<attachment_id>__<name>``
# so the original filename round-trips even when stripped from URLs.
COMPOSE_ATTACH_DIR = Path(
    os.environ.get(
        "MAILPI_COMPOSE_ATTACH_DIR",
        Path.home() / ".cache" / "mailpi" / "compose-attachments",
    )
)


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(DATA_DIR, 0o700)
    except OSError:
        pass


# --- Phase D server-side rendered-body cache --------------------------------
# Bounded SQLite table (message_body_cache). Limits enforced by
# db.cache_evict_to_limit() — called after every cache_put().
CACHE_MAX_ROWS = int(os.environ.get("MAILPI_CACHE_MAX_ROWS", "500"))
CACHE_MAX_BYTES = int(os.environ.get("MAILPI_CACHE_MAX_BYTES", str(200 * 1024 * 1024)))
CACHE_EVICT_BATCH = int(os.environ.get("MAILPI_CACHE_EVICT_BATCH", "100"))
# How long a cached preview is served via Cache-Control header to the browser.
CACHE_BROWSER_MAX_AGE = int(os.environ.get("MAILPI_CACHE_BROWSER_MAX_AGE", "120"))


# --- Local full-text search index (messages / messages_fts) -----------------
# A SQLite FTS5 index over the Maildir, populated incrementally at sync time
# and by bin/mailpi-index. All knobs are env-overridable per the MAILPI_*
# convention above.
SEARCH_ENABLED = os.environ.get("MAILPI_SEARCH_ENABLED", "1") not in ("0", "", "false", "no")
# Cap per-message indexed plain-text body (chars) to bound index size on the
# Pi's SD card. Most mail is far smaller; this only clips giant newsletters.
SEARCH_BODY_MAX_CHARS = int(os.environ.get("MAILPI_SEARCH_BODY_MAX_CHARS", str(100_000)))
# Hard ceiling on files indexed per incremental worker run so a burst never
# stalls the box; the remainder is caught next cycle or by the backfill CLI.
SEARCH_INDEX_MAX_PER_RUN = int(os.environ.get("MAILPI_SEARCH_INDEX_MAX_PER_RUN", "2000"))
# How many messages to group into one write transaction while indexing.
SEARCH_INDEX_BATCH = int(os.environ.get("MAILPI_SEARCH_INDEX_BATCH", "500"))


def ensure_compose_attach_dir() -> Path:
    """Idempotently create the per-host compose attachment staging root with
    700 perms. Returns the resolved path."""
    COMPOSE_ATTACH_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(COMPOSE_ATTACH_DIR, 0o700)
    except OSError:
        pass
    return COMPOSE_ATTACH_DIR
