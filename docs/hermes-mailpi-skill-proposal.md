# Hermes mailpi-skill — proposed access-tier rewrite (PREPARED, NOT APPLIED)

This is the replacement text for the access-policy sections of
`~/.hermes/skills/email/mailpi-skill/SKILL.md`. It is **not applied** —
the owner copies it in after the live verification checklist at the bottom
passes. Everything else in SKILL.md (sender map, classification tables,
learning-loop rules) stays untouched.

Background: every "Maildir-first" rule in the current skill was codified from
a real incident (dates below). Each root cause now has a server-side fix in
mailpi `main` (commits 47f3e0c + 2a3f802):

| Old pitfall (SKILL.md) | Root cause | Fix to verify |
|---|---|---|
| "MCP `list_envelopes` unreliable — use Tier 3 Maildir primary" (2026-10-22) | `query:"1h"` silently degraded to unfiltered newest-N | Dropped/untranslatable envelope queries now fail loud; MCP `list_envelopes` rejects all queries and points at `search_messages` |
| "`since:\"1h\"` instability / year-2611 poison `date_ts`" | no sub-day window; single-sided `>=` filter | `since:30m/2h/1d` arrival windows; implicit `<= now+300` upper bound; repair pass NULLs poison rows |
| "Tier-4 SQLite cache months stale" (2026-10-19) | sync-hook POST failures invisible → indexer never fired | Hook failures now persist to `DATA_DIR/sync-hook-last-error`; `index_status` surfaces them; 5-min `mailpi-index.timer` backstop makes freshness independent of the hook |
| "search hit → read unreliable, maildir ids unstable" | hits carried no durable id | Hits carry `mid` (+ `uid` for flag/move); `read_message_by_mid` walks every recorded copy |
| "MCP cannot prove the window was applied" | response echoed the query, not the resolved bounds | Every search response carries `filters_applied` (effective epoch bounds + clock reading) |
| "filename-epoch is the trustworthy arrival clock" | index only stored the RFC `Date:` | `arrival_ts` = mbsync delivery mtime; `since:` windows compare it first |
| "partial MCP outage: envelope backend hung" | filtered envelope listing fell back to live IMAP | MCP `list_envelopes` no longer accepts queries at all — the IMAP-hang path is unreachable from agents |

## Proposed replacement for the "Cron fallback" section

```markdown
## Access tiers (v3 — server-trust era)

Tier 1 — **MCP (primary)**: every tool call needs a bearer token; this
skill's token lives in Hermes' `mcp_servers.mailpi` env as `MAILPI_MCP_TOKEN`
(label `hermes-read`, read scope — triage never mutates).

Retrieval workflow (in order):

1. `index_status` FIRST. Proceed only if, for the accounts in scope:
   `sync_hook_last_error` is null (or older than 10 min), the last
   `last_index_run` has no `error`, and `inbox_unindexed_estimate` is small
   relative to the window being reported. If freshness fails: report the
   staleness explicitly and fall through to Tier 3 — never claim a verified
   empty window from a stale index.
2. `search_messages(query="since:1h")` (or `from:x since:12h` etc.). Check
   `filters_applied`: `after_ts` must sit near now, and with no explicit
   `before:` the upper bound is `before_ts == now_ts + 300` (300s sender-
   clock slack), i.e. `before_ts - after_ts == window + 300`. The result is
   arrival-based (mbsync delivery time), which replaces the filename-epoch
   proxy.
3. `read_message_by_mid(hit.mid)` for bodies; `uid` + `account` + `folder`
   for any flag/move. Never round-trip through `list_envelopes` for ids.
4. `list_envelopes` is BROWSE-ONLY (it errors on any query by design). Do
   not use it for windows, senders, or text.

Tier 2 — **HTTP API** (bearer `Authorization` header, token `hermes-http-read`):
`GET /api/search?q=since:1h` → same contract, JSON; `GET /api/messages/by-mid/{mid}`;
`GET /api/index-status`. Use when MCP transport is unavailable.

Tier 3 — **Maildir scan** (last resort only, and label it as such): legitimate
when (a) `index_status` reports the index stale AND the sync-hook error is
current, or (b) the question needs data the index doesn't model (raw header
archaeology, `Received:` chain inspection). A Tier-3 result must never be
presented as filtered MCP output, and the run log must say why Tier 1/2 was
bypassed. Keep the existing epoch-proxy discipline for these scans.
Tier 4 — direct SQLite: remove entirely; it has no access control, no
freshness signal, and everything it did is now `index_status` + Tier 2.
```

## Proposed Hermes config (stdio, same host)

`~/.hermes/config.yaml` → `mcp_servers.mailpi`:

```yaml
mcp_servers:
  mailpi:
    command: ~/mailpi/.venv/bin/python
    args: ["-m", "mailpi.mcp_server"]
    env:
      MAILPI_MCP_TOKEN: "<hermes-read token plaintext>"
    enabled: true
```

(Keep the existing entry's working parts; the changes are the env var and —
if the checkout path matters — pointing at `~/mailpi`, since that is where
installs land.)

Token provisioning on the Pi, before applying this skill update:

```bash
bin/mailpi-token mint hermes-read --scope read        # triage (this skill)
bin/mailpi-token mint hermes-write --scope write      # only if a job must send/flag/move
bin/mailpi-token mint claude-code-read --scope read   # Claude Code on the Pi
bin/mailpi-token mint zcode-read --scope read         # ZCode registration
```

## Live verification checklist (run BEFORE applying)

1. `bin/mailpi-doctor` green; `mailpi-index.timer` active
   (`systemctl --user list-timers mailpi-index.timer`).
2. `bin/mailpi-index --repair` ran once cleanly (check
   `dates_repaired`/`arrival_backfilled`/no errors) — backfills `arrival_ts`
   and builds the window index.
3. After one mbsync cycle: `index_status` shows `sync_hook_last_error: null`,
   `last_index_run.error: null`, `inbox_unindexed_estimate` ≈ 0.
4. `search_messages(since:1h)` returns mail that verifiably arrived in the
   window (spot-check one hit's file mtime ≈ its `arrival_ts`).
5. `read_message_by_mid` on a hit from a folder-moved message resolves.
6. MCP without a token → clear setup error; with `hermes-read` → works;
   write tool with read token → refused (403-class).
7. One full hourly-triage dry run against Tier 1 only — counts match a
   parallel Tier-3 epoch scan for the same window before switching the skill.
