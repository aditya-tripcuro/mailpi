# Mailpi — self-hosted mail workstation, by Tripcuro

A self-hosted, multi-account email workstation for a Raspberry Pi. It mirrors
your IMAP accounts into local Maildirs with `mbsync`, serves a fast
server-rendered web UI, exposes a bearer-auth JSON API and an MCP server for
LLM agents, keeps a local SQLite FTS5 full-text index, classifies/summarizes
mail with an LLM, auto-builds contact profiles, and emits HMAC-signed
webhooks on new mail.

Mailpi is built and maintained by [Tripcuro](https://tripcuro.com). Apache-2.0 licensed.

```
IMAP (Gmail/Workspace)                    Raspberry Pi
        │                                  ┌──────────────────────────────────────────┐
        ▼ every 2 min                      │ mbsync → ~/Mail/<account>/…  (Maildirs)  │
   ┌─────────┐                             │            │                             │
   │ tailscale│──HTTPS──▶  uvicorn ────────┤ FastAPI:  /ui  (HTMX web UI, cookie)     │
   │  serve  │   (loopback)  :9999  ◀──────┤           /api (bearer JSON for agents)  │
   └─────────┘                             │           /ui/internal (sync-hook)       │
                                           │ SQLite app.db: FTS5 index, cache, CRM    │
   mbsync hooks ──POST loopback──▶─────────┤ MCP stdio server (Claude Code, Codex…)   │
                                           │ bin/* CLIs   webhooks (HMAC, retry)      │
                                           └──────────────────────────────────────────┘
```

Key properties:

- **Maildir-first reads** — for Gmail accounts, envelopes/bodies are served
  straight off the local mirror (no IMAP round-trips), which keeps the Pi
  viable against Gmail's throttling.
- **Local write path** — send/flag/move/trash go live over IMAP/SMTP via the
  `himalaya` CLI (bounded concurrency, 45 s timeouts).
- **Local-only deletes** — the age-based prune never propagates deletions
  upstream; Gmail keeps everything.

## Install in one command

```bash
curl -fsSL https://raw.githubusercontent.com/tripcuro/mailpi/main/scripts/install.sh | bash
```

If stdin/tty is non-interactive (CI, cron, `ssh host cmd`), add `--yes` so the
installer can auto-accept installing `uv`: `... | bash -s -- --yes`.

Prefer to read it first (recommended):

```bash
curl -fsSLO https://raw.githubusercontent.com/tripcuro/mailpi/main/scripts/install.sh
less install.sh      # read it
bash install.sh
```

The installer **never uses `sudo`** and never touches your data or secrets.
Until signed releases land (tracked as a follow-up), the trust anchor is
honest, not cryptographic: GitHub's TLS for the download, plus the fact that
the script is short and readable — which is exactly why the two-step form
above exists. (The URL points at `main` and is only live once this repo is
public.)

**What it does:**

- Checks your environment: refuses to run as root, requires Linux and a
  user systemd session.
- Checks dependencies: `git`, `curl`, and `mbsync` are required (exits with
  the exact `sudo apt install ...` line if missing); `himalaya` is optional
  (warns if absent — sync/read still work, send/flag need it); offers to
  install `uv` via its official installer if it's missing.
- Clones the repo to `~/mailpi` (or reuses an existing checkout there).
- Runs `uv sync` to provision the venv.
- Installs and enables the 5 systemd user units (`mailpi-web`, `mbsync.timer`,
  `mailpi-prune.timer`, `mailpi-maintenance.timer`, `mailpi-index.timer`) plus
  lingering, so it survives logout and starts at boot.
- Waits for the web service to become healthy, prints your setup URL and the
  bootstrap-token path, then runs `mailpi-doctor` as an acceptance check.

**Flags:**

| Flag | What |
|---|---|
| `--dry-run` | Print every action, write nothing |
| `--yes` | Non-interactive (auto-accepts installing `uv`); the exact `uv` installer command and its source URL are still printed first either way |
| `--repo URL` | Clone source (default `https://github.com/tripcuro/mailpi`) |
| `--branch NAME` | Clone branch (default `main`) |
| `--no-doctor` | Skip the final `mailpi-doctor` acceptance run |

Exit codes: `0` success · `1` install/doctor failure · `2` missing dependency ·
`3` unsupported environment · `4` conflict/refusal.

**What it never does:** no `sudo`; never overwrites your mail data, secrets,
or `~/.config/isyncrc`; any systemd unit it would replace is backed up first.

Already cloned? Run `bash scripts/install.sh` from the checkout.

## Layout

```
mailpi/
├── mailpi/            the Python package (FastAPI app, db, himalaya wrapper,
│                      search, classify, llm, entities, webhooks, crypto,
│                      maintenance, mcp_server)
│   ├── api/           bearer-auth JSON routers (/api/*)
│   ├── ui/            cookie-session HTML routes + Jinja templates + static
├── bin/               executables: mailpi-{search,index,token,prune,
│                      maintenance,storage,doctor,pass,sync-hook}
├── systemd/           user units: mailpi-web, mbsync (+timer),
│                      mailpi-prune (+timer), mailpi-maintenance (+timer)
├── tests/             pytest suite
└── pyproject.toml
```

Runtime data: `~/.local/share/mailpi/` (app.db, secret.key), `~/.config/mailpi/`
(secrets/, sync-hook.token), `~/.config/isyncrc` + `~/.config/himalaya/config.toml`
(generated, rewritten atomically on account changes), `~/Mail/` (the mirror).

## Manual install

```bash
# deps + venv
uv sync

# units (user systemd; enables lingering so it runs at boot)
mkdir -p ~/.config/systemd/user
cp systemd/*.service systemd/*.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now mailpi-web.service mbsync.timer \
    mailpi-prune.timer mailpi-maintenance.timer mailpi-index.timer
loginctl enable-linger $USER

# first run
systemctl --user start mailpi-web.service
# open https://<pi>.<tailnet>.ts.net → you are redirected to /ui/setup to
# create the sign-in (there are NO default credentials)
```

## TLS: Tailscale Serve

The web app binds **loopback only**; TLS comes from Tailscale so the
session cookie's `Secure` flag is always honored:

```bash
tailscale serve --bg --https=443 http://127.0.0.1:9999
```

Everything else follows: `bin/mailpi-sync-hook` posts to
`http://127.0.0.1:<port>` (loopback, no TLS needed), the API base URL is your
tailnet HTTPS URL, and `tailscale funnel` can expose it publicly if you want
(the auth layers are designed for it).

**Install to your phone:** open the tailnet HTTPS URL in Chrome (Android) or
Safari (iOS), then "Add to Home Screen". The iOS installed app uses a
separate cookie store from Safari, so you'll need one fresh login inside it.

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `MAILPI_DATA_DIR` | `~/.local/share/mailpi` | DB + key home |
| `MAILPI_SECRET_KEY` | — (file) | Session/token master key (else `secret.key`) |
| `MAILPI_WEB_PORT` | `9999` | uvicorn port (keep in sync with sync-hook) |
| `MAILPI_WEB_HOST` | `127.0.0.1` | uvicorn bind (unit default: loopback) |
| `MAILPI_WEB_URL` | loopback URL | sync-hook target override (split hosts) |
| `MAILPI_RATE_LIMIT_PER_MIN` | `120` | Per-API-token request cap (0 = off) |
| `MAILPI_LOGIN_FAIL_LIMIT` | `5` | Failed UI logins per window before lockout (0 = off) |
| `MAILPI_LOGIN_LOCKOUT_MIN` | `15` | Lockout window minutes |
| `MAILPI_SEARCH_ENABLED` | `1` | Master switch for the FTS index |
| `MAILPI_SEARCH_BODY_MAX_CHARS` | `100000` | Indexed body cap (bounds DB growth) |
| `MAILPI_SEARCH_INDEX_MAX_PER_RUN` | `2000` | Incremental worker ceiling |
| `MAILPI_CACHE_MAX_ROWS` / `_BYTES` | `500` / 200 MiB | Rendered-body cache bounds |
| `MAILPI_HIMALAYA_CONCURRENCY` | `4` | Max concurrent himalaya subprocesses |
| `MAILPI_HIMALAYA_TIMEOUT` | `45` | Per-himalaya-call timeout (s) |
| `MAILPI_MBSYNC_TIMEOUT` | — | mbsync invocation timeout |
| `MAILPI_ONBOARD_TIMEOUT` | `1800` | First-sync ceiling for a new account |
| `MAILPI_PRUNE_DAYS` | `730` | Maildir retention (bank statements exempt) |
| `MAILPI_PRESERVE_STATEMENTS` | `1` | The statement carve-out |
| `MAILPI_WEBHOOK_DELIVERED_DAYS` | `14` | Delivered webhook row retention |
| `MAILPI_WEBHOOK_FAILED_DAYS` | `90` | Failed webhook row retention |
| `MAILPI_API_AUDIT_KEEP` / `_DAYS` | `10000` / `30` | api_audit bounds |
| `MAILPI_LLM_SPEND_DAYS` | `90` | Daily LLM spend key retention |
| `MAILPI_MENTION_KEEP` / `_AGE_DAYS` | `200` / `730` | entity_mentions bounds |
| `MAILPI_ATTACH_STALE_DAYS` | `30` | Compose staging reaper age |
| `MAILPI_VACUUM_FRAG_MIN` | `0.10` | Monthly auto-VACUUM fragmentation gate |
| `MAILPI_ENVCACHE_TTL` | — | himalaya envelope cache TTL |
| `MAILPI_INDEX_READS` / `INTEL_*` | — | Index/intel worker tuning |

## CLI reference

| Command | What |
|---|---|
| `mailpi-search "query"` | FTS search (grammar below). `--json` for agents |
| `mailpi-index` | (Re)build / `--reconcile` the FTS index. `--stats`, `--json` |
| `mailpi-token mint <label> [--scope write] [--expires-days N]` | Mint API tokens (SHA-256 at rest, one-time plaintext) |
| `mailpi-prune [--dry-run] [--json]` | Age-based Maildir prune |
| `mailpi-maintenance [--dry-run] [--vacuum] [--json]` | Retention trims + orphan sweep + VACUUM gate |
| `mailpi-storage [--refresh] [--json]` | Where the bytes live (per-account, per-table) |
| `mailpi-doctor [--deep] [--json]` | Deployment health checks (exit 1 on failure) |
| `mailpi-pass <account> <imap\|smtp>` | Print a stored password (used by mbsync PassCmd) |
| `mailpi-deploy [ref] [--dry-run] [--status] [--rollback]` | Promote a published commit to the running instance (backup, restart, health check, auto-rollback) |

### Developing alongside a running instance

Keep the service on its own git worktree so edits never reach it until you
deploy. Run the service from `~/mailpi-live` (a worktree on a `live` branch:
`git worktree add -b live ~/mailpi-live origin/main`) and develop in the main
checkout. To ship: commit, push to `main`, then run `bin/mailpi-deploy`. It
only deploys commits already on `origin/main`. It backs up `app.db`, moves
`live`, runs `uv sync`, restarts `mailpi-web`, waits for `/healthz`, runs
`mailpi-doctor`, and puts the previous commit back if any of that fails.
`--status` shows what is pending; `--rollback` undoes the last deploy.

## API quickstart

```bash
# mint a token (or use the bootstrap token file written on first boot;
# it is single-use and expires in 24h — mint a real agent key with it)
bin/mailpi-token mint my-agent --scope write
export MAILPI_TOKEN='...'

BASE=https://<pi>.<tailnet>.ts.net
curl -s -H "Authorization: Bearer $MAILPI_TOKEN" "$BASE/api/health"
curl -s -H "Authorization: Bearer $MAILPI_TOKEN" \
  "$BASE/api/envelopes?account=personal&folder=INBOX&size=25"
curl -s -H "Authorization: Bearer $MAILPI_TOKEN" \
  "$BASE/api/search?q=invoice%20from:amazon&limit=10"
curl -s -X POST -H "Authorization: Bearer $MAILPI_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"account":"personal","to":["x@y.z"],"subject":"Hi","body":"Hello"}' \
  "$BASE/api/messages"
```

Principal endpoints (bearer auth; read scope unless noted):

| Endpoint | Purpose |
|---|---|
| `GET /api/health` | version/uptime (no auth needed); + storage/sync detail with session |
| `GET /api/envelopes` | folder listing (`page`,`size`,`q`,`threaded`) |
| `GET /api/search` | FTS across accounts (`q`,`account:`,`folder:`,`after:`,`before:`,`limit`,`offset`) |
| `GET /api/messages/{id}` | full message by folder id (`account`+`folder` query params) |
| `GET /api/messages/by-mid/{mid}` | full message by durable id (`mid` on every search hit) |
| `GET /api/index-status` | search-index freshness: watermark lag, last index run, sync-hook errors |
| `POST /api/messages` | send (`account`,`to`,`subject`,`body`) |
| `POST /api/drafts` + `/send` | server-side drafts + attachments |
| `POST /api/messages/bulk/{trash,flag,move,archive,spam}` | bulk actions |
| `POST /api/folders/{folder}/empty` | fully drains a trash folder |
| `GET/POST/DELETE /api/accounts` | account CRUD |
| `GET/POST/DELETE /api/entities` | contact profiles |
| `GET/POST /api/categories`, `/api/classification-rules` | classifier config |

Errors: `{"error": {"code": "not_found", "message": "..."}, "detail": ...}` —
`error` is the agent-facing envelope; `detail` is the legacy key the UI parses.

### Search grammar (shared by API, UI, MCP, CLI)

```
bare words            full-text across subject/body/from/to
from:x to:x           match the From / To+Cc fields
subject:x body:x      scope to Subject / body
account:NAME          restrict to one account
folder:INBOX          restrict to one folder
after:YYYY-MM-DD      on/after date        (alias: since:)
before:YYYY-MM-DD     strictly before date (alias: until:)
"quoted phrase"       phrase match         trailing * = prefix match
```

Date/window values also accept relative spans — `30m` `2h` `1d` `7d`
(`since:1h` = the last hour). Windows compare **arrival time** (mbsync
delivery mtime) first, falling back to the RFC `Date:` header for rows
indexed before `arrival_ts` existed; every response carries
`filters_applied` with the effective epoch bounds actually used, so callers
can verify the window instead of assuming it. Invalid filter values return
`422 unsupported_query` — they are never silently dropped. Search hits carry
`mid` (durable id → `/api/messages/by-mid/{mid}`) and `uid` (for
flag/move). Check `/api/index-status` before trusting a windowed search: an
unindexed message is invisible to every search path.

## Connect your agent in 5 minutes

1. **Mint a token** (read scope covers triage/search):
   ```bash
   bin/mailpi-token mint my-agent --scope read
   ```
   Or use the single-use, 24h bootstrap token written on first boot at
   `~/.local/share/mailpi/bootstrap-token`.

2. **Connect:**
   ```bash
   # Same host as the Pi (recommended — no token in client configs):
   echo '<token>' > ~/.config/mailpi/agent.token && chmod 600 ~/.config/mailpi/agent.token
   claude mcp add mailpi -- /path/to/mailpi/.venv/bin/python -m mailpi.mcp_server

   # From another machine over SSH: env vars set locally do NOT cross the SSH
   # boundary — use the token FILE on the Pi (above), not -e MAILPI_MCP_TOKEN.
   claude mcp add mailpi -- ssh <pi> /path/to/mailpi/.venv/bin/python -m mailpi.mcp_server
   ```

3. **Verify (trusted search workflow):**
   1. `index_status` — freshness gate (unindexed mail is invisible to search).
   2. `search_messages(query="since:1h")` — verify `filters_applied`, use
      `mid`/`uid` from hits.
   3. `read_message_by_mid(mid)` — rebuild-proof, survives folder moves.
   4. `flag_message`/`move_message` with the hit's `uid` + `account` + `folder`.

4. **Smoke test:**
   ```bash
   curl -s -H "Authorization: Bearer $MAILPI_TOKEN" "$BASE/api/health"
   ```

Full token-security details, scopes, and the complete tool list are in the
`## MCP server` section below.

## MCP server (Claude Code, Codex, Cursor, …)

```bash
bin/mailpi-token mint claude-code-read --scope read     # plaintext shown once

# Same host as the Pi (recommended — no token in client configs):
echo '<token>' > ~/.config/mailpi/agent.token && chmod 600 ~/.config/mailpi/agent.token
claude mcp add mailpi -- /path/to/mailpi/.venv/bin/python -m mailpi.mcp_server

# From another machine over SSH: env vars set locally do NOT cross the SSH
# boundary — use the token FILE on the Pi (above), not -e MAILPI_MCP_TOKEN.
claude mcp add mailpi -- ssh <pi> /path/to/mailpi/.venv/bin/python -m mailpi.mcp_server
```

Every tool call requires a bearer token validated against the same
`api_tokens` table as `/api/*` — `read` scope covers triage/search, `write`
is needed for send/draft/flag/move/entity edits (a `write` token also grants
reads). Same-host clients can skip the env var by writing the token
plaintext to `~/.config/mailpi/agent.token` (chmod 600). Revocation and
expiry take effect immediately, and every call lands in `api_audit`
(`method="MCP"`, one row per tool call). Full walkthrough for remote
clients: `connect-mcp-prompt.md`.

Agent search workflow (all surfaces):

1. `index_status` — freshness gate (unindexed mail is invisible to search).
2. `search_messages(query="since:1h")` — verify `filters_applied`, use
   `mid`/`uid` from hits.
3. `read_message_by_mid(mid)` — rebuild-proof, survives folder moves.
4. `flag_message`/`move_message` with the hit's `uid` + `account` + `folder`.
`list_envelopes` is folder browsing only — it rejects queries.

Tools: `list_accounts`, `list_envelopes`, `search_messages`,
`read_message`, `read_message_by_mid`, `send_message`, `save_draft`,
`flag_message`, `move_message`, the entity suite
(`get/search/upsert/link/delete_entity`, `get_entities_in_message`), plus
`health`, `storage_report`, and `index_status`.

## Security model

- **No default credentials.** First run redirects to `/ui/setup`. The old
  seeded user/password is gone; existing installs keep whatever was set.
- **UI**: signed cookie (HttpOnly, Secure, SameSite=Lax, 30 d) + bcrypt.
  Login is rate-limited per IP (5 fails / 15 min). All UI POSTs are
  CSRF-protected (double-submit token: `X-Mailpi-CSRF` header for HTMX,
  hidden `csrf_token` field for forms — stamped by `static/csrf.js`).
- **API**: bearer tokens, SHA-256 at rest, read/write scopes, per-token rate
  limit, optional expiry. `/docs` and `/openapi.json` are session-gated.
  The bootstrap token (if any) is written to `~/.local/share/mailpi/bootstrap-token`
  (0600), single-use, 24 h expiry — never printed to logs.
- **Secrets at rest**: mail passwords, the LLM API key, and webhook signing/
  encryption secrets are Fernet-encrypted with a key derived from
  `secret.key` via HKDF. This protects against leaked backups, copied secret
  dirs, and stolen SD images — **not** against an attacker with root or code
  execution on the Pi (the key lives there too).
- **Webhook egress**: SSRF gate (resolves every A/AAAA, blocks link-local and
  metadata ranges), HMAC-SHA256 signatures, optional per-subscriber payload
  encryption, bounded retries.
- **Rendered mail**: strict bleach allowlist sanitizer, script/style
  pre-strip, remote-image policy with per-sender trust/block lists.
- **Network**: bind loopback by default; TLS via `tailscale serve`; the
  sync-hook authenticates with a shared 0600 token file over loopback.
- **Audit**: one `api_audit` row per `/api/` request with token label, status
  and source IP (30 d / 10k retention).

## Storage & maintenance

Growth is bounded by design:

| Data | Policy |
|---|---|
| `~/Mail` | 730-day prune (daily 00:01), bank credit-card statements exempt |
| `messages` + FTS | orphan sweep in nightly maintenance (rows for pruned mail) |
| `webhook_deliveries` | delivered 14 d / failed 90 d (dedupe-safe) |
| `api_audit` | 10k rows / 30 days |
| `llm_spend_*` | folded into monthly totals, 90 d |
| `entity_mentions` | newest 200 per entity, 730 d |
| compose staging | reaped when the draft is gone (or 30 d stale) |
| `app.db` | WAL truncated nightly; **VACUUM monthly when fragmentation > 10%** (disk-space and busy checks apply); "Vacuum now" on the dashboard |

Check any time: `bin/mailpi-storage` (human) / `--json` (agents), or the
dashboard's Storage card (per-table breakdown, trend, buttons).

## Troubleshooting

- **Login loops back to the form** — you're on plain HTTP while the cookie is
  `Secure`. Use the `tailscale serve` HTTPS URL.
- **mbsync auth failures after an upgrade** — `bin/mailpi-doctor` reports
  undecryptable secrets (was `secret.key` replaced?) or stale isyncrc
  (restart `mailpi-web` once to regenerate configs).
- **Inbox shows a rate-limit banner** — Gmail throttling; it recovers by
  itself. The UI reads from the local mirror, so nothing is lost.
- **Search returns nothing** — `bin/mailpi-index --stats`; if empty run
  `bin/mailpi-index` (backfill). FTS5 must be in your sqlite build.
- **API returns 401 after a restart** — tokens live in the DB; check
  `bin/mailpi-token list` and mint a new one.
