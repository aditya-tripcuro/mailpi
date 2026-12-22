# AGENTS.md

Notes for coding agents (and humans) working in this repo.

## What this is

A Raspberry Pi self-hosted email workstation. Read `README.md` for the
architecture; `pyproject.toml` for dependencies. Python 3.13, FastAPI +
Jinja2 + HTMX, SQLite (WAL) with FTS5, `himalaya`/`mbsync` subprocesses for
IMAP/SMTP.

## Commands

```bash
uv sync                 # install deps into .venv
uv run pytest           # run the test suite (asyncio_mode=auto)
uv run python -c "import mailpi.main"   # fast import smoke test
bin/mailpi-doctor       # deployment health checks (exit 1 on failure)
```

The running service uses the `~/mailpi-live` worktree (branch `live`), not
this checkout. Never edit there: ship by pushing to `main` and running
`bin/mailpi-deploy` (`--dry-run` / `--status` first). Never push `live` or
merge it into `main`: on an existing install it may still carry pre-publication
history.

Tests run against a temp DB via the fixture in `tests/conftest.py` — never
against the live `~/.local/share/mailpi/app.db`. Set `MAILPI_DATA_DIR` (and,
for filesystem-touching tests, `HOME`) to a tmpdir before importing `mailpi.*`
if you need isolation beyond the fixture.

## Conventions

- **Paths**: everything derives from `mailpi.config` (`MAILPI_DATA_DIR` env
  override). Never hardcode a home directory path in the package.
- **DB access**: `with db.get_conn() as conn:` — connections set WAL, FK on,
  `busy_timeout=5000`. Write long-running or bulk jobs as batched deletes
  (see `mailpi/maintenance.py`) so the live web app never blocks.
- **Migrations**: additive `_migrate_*` helpers in `db.py`, called from
  `db.migrate()`; check `PRAGMA table_info` first. Never destructive without
  a row-count guard.
- **Secrets**: never log them, never print them. Anything at rest goes
  through `mailpi.crypto` (`enc:v1:` prefix, HKDF from `secret.key`).
  `mailpi.secrets` handles the file layer + transparent migration.
- **Account names** are filesystem path segments — validate with
  `accounts.validate_account_name` before they touch the disk.
- **Subprocesses**: arg-list `create_subprocess_exec` only. No
  `create_subprocess_shell` with interpolated strings, ever.
- **HTML**: user/IMAP-supplied strings are escaped (`html.escape`) before
  string-built markup; prefer Jinja autoescape contexts.
- **Search grammar** lives once in `mailpi/himalaya.py` +
  `mailpi/search.py`; UI/API/MCP/CLI all share it — don't fork it.
- **UI**: server-rendered Jinja + HTMX partials in
  `mailpi/ui/templates/`. New POST forms get CSRF automatically via
  `static/csrf.js`; HTMX gets it via `hx-headers` on `<body>`.
- **Errors**: `/api/*` returns the `{"error": {code, message}, "detail"}`
  envelope (see `main.py` handlers); himalaya stderr is sanitized by
  `_himalaya_detail` (UI) / `_himalaya_502` (API) before reaching clients.

## Testing checklist for changes

- `uv run pytest` green.
- `uv run python -c "import mailpi.main"` — catches import-time breaks.
- If you touched secrets/crypto/maintenance/webhooks, run the relevant
  round-trip against a temp `MAILPI_DATA_DIR` (see `tests/`).
- If you touched systemd units: `bin/mailpi-doctor` flags repo-vs-installed
  drift; re-copy units + `systemctl --user daemon-reload`.

## Gotchas

- The live service is single-process uvicorn; in-process rate limiting and
  caches assume that.
- Gmail read path is Maildir-backed (`mailpi/indexmail.py`); the `himalaya`
  CLI path is the fallback. Envelope ids (IMAP UIDs) are folder-scoped and
  can change on folder moves — search hits carry a durable `mid` instead:
  reopen with `search.read_by_mid` / `GET /api/messages/by-mid/{mid}` /
  MCP `read_message_by_mid`. Every MCP tool call also requires a bearer
  token (`MAILPI_MCP_TOKEN` env or `~/.config/mailpi/agent.token`, 0600)
  validated against `api_tokens` — mint via `bin/mailpi-token`.
- Window filters (`since:`/`after:`/`before:`) compare `messages.arrival_ts`
  (mbsync delivery mtime) first, falling back to `date_ts`; invalid filter
  values raise, never silently drop. Keep the `arrival_ts` index built
  OFFLINE (`bin/mailpi-index --repair`) — never in `db.migrate()` (60s
  deploy health timeout).
- FTS5 is external-content: deleting `messages` rows auto-cleans the index
  via triggers; never edit `messages_fts` directly.
- `PRAGMA integrity_check` and `VACUUM` take minutes on the live 1.3 GB DB
  over SD-card I/O — don't put them in startup paths.
- VACUUM's temp file must be pinned next to the DB (`PRAGMA
  temp_store_directory`) — the default resolves to `/var/tmp`, a small
  overlay here, and fails with "database or disk is full" mid-VACUUM.
- CLI bins run under bare `python3` from systemd/mbsync: probe a venv-only
  dependency (`fastapi`/`cryptography`) BEFORE importing `mailpi.*` and
  re-exec into `.venv/bin/python` — the package imports fine on system
  python and only fails deep inside at runtime otherwise.
