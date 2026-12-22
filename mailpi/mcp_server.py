"""mailpi MCP server (stdio).

Exposes the same operations as the HTTP API as MCP tools so that Claude Code,
Claude Desktop, Codex CLI, Gemini CLI, Cursor, Windsurf, etc. can drive mail
over an SSH stdio transport. Tool bodies are intentionally thin — all real
work lives in mailpi.accounts / mailpi.himalaya / mailpi.api.mail.
"""

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("mailpi")


@mcp.tool()
async def list_accounts() -> list[dict]:
    """List configured mail accounts (no secrets)."""
    from mailpi import accounts

    return accounts.list_accounts()


@mcp.tool()
async def list_envelopes(
    account: str,
    folder: str = "INBOX",
    page: int = 1,
    size: int = 50,
    query: str | None = None,
) -> list[dict]:
    """List recent envelopes in an account+folder, newest first.

    `query` filters by himalaya's grammar: space-separated conditions joined by
    `and`/`or`/`not` — `from <pat>`, `to <pat>`, `subject <pat>`, `body <pat>`,
    `flag <flag>`, `date <yyyy-mm-dd>`, `before <yyyy-mm-dd>`, `after
    <yyyy-mm-dd>`. Examples: `from amazon`, `after 2026-05-16`,
    `after 2026-05-16 and before 2026-05-18`.

    himalaya dates are day-granular and there is NO relative-time filter — for
    any time-window question use `search_messages` instead (it supports
    `since:30m`/`since:1h` and reports `filters_applied`). Caution: an
    untranslatable `query` (e.g. `since:"1h"`) currently degrades to an
    UNFILTERED newest-N listing, so its `date` fields are NOT evidence that a
    window was applied — never conclude "no new mail" from this tool.
    """
    from mailpi import himalaya

    return await himalaya.list_envelopes(account, folder, page, size, query)


@mcp.tool()
async def search_messages(
    query: str,
    account: str | None = None,
    folder: str | None = None,
    after: str | None = None,
    before: str | None = None,
    limit: int = 25,
    offset: int = 0,
) -> dict:
    """Full-text search across ALL locally-indexed mail (every account+folder).
    This is the PRIMARY tool for "what arrived recently" questions — it spans
    accounts, matches inside bodies, and supports sub-day windows.

    Query grammar: bare words match subject/body/from/to; `from:x` `to:x`
    `subject:x` `body:x` scope to a field; `account:NAME` `folder:INBOX`
    `after:X` `before:X` filter — X is `YYYY-MM-DD` OR a relative span like
    `30m` `2h` `1d` (so `since:1h` == the last hour, arrival-based); `"quoted
    phrase"` and a trailing `*` (prefix) are supported. The `account`/`folder`/
    `after`/`before` arguments override any inline filter of the same name.
    Windows compare ARRIVAL time (mbsync delivery), falling back to the RFC
    Date: header for old rows.

    Returns `{query, total, limit, offset, filters_applied, hits:[...]}`.
    ALWAYS check `filters_applied` — it reports the effective epoch window
    actually used, so you can verify the cutoff instead of assuming it.
    Each hit carries `mid` (durable id — survives index rebuilds) and `uid`
    (IMAP UID for flag/move). Open a hit with `read_message_by_mid(hit.mid)`;
    `uid` + `account` + `folder` work directly with `flag_message`/`move_message`.
    If freshness matters, check `index_status` first: an unindexed message
    cannot be found by any search tool.
    """
    import asyncio

    from mailpi import search

    return await asyncio.to_thread(
        search.search_messages,
        query,
        account=account,
        folder=folder,
        after=after,
        before=before,
        limit=limit,
        offset=offset,
    )


@mcp.tool()
async def read_message_by_mid(mid: str) -> dict:
    """Read a single message by its durable id (`mid` from a search hit).
    Reliable across index rebuilds and folder moves — prefer this over
    `read_message` for anything you found via `search_messages`. Returns
    headers + body."""
    import asyncio

    from mailpi import search

    message = await asyncio.to_thread(search.read_by_mid, mid)
    if message is None:
        return {"error": "not_found",
                "message": f"no on-disk copy resolves for mid {mid!r}"}
    return message


@mcp.tool()
async def read_message(
    account: str,
    message_id: str,
    folder: str = "INBOX",
) -> dict:
    """Read a single message by id from an account+folder. Returns headers + body.
    For messages found via `search_messages`, prefer `read_message_by_mid` —
    ids here are IMAP UIDs, only valid for the folder you listed."""
    from mailpi import himalaya

    return await himalaya.read_message(account, message_id, folder)


@mcp.tool()
async def send_message(
    account: str,
    to: list[str] | str,
    subject: str,
    body: str,
    in_reply_to: str | None = None,
) -> dict:
    """Send an email from an account. Pass `in_reply_to` (Message-ID) to thread a reply."""
    from mailpi.api import mail

    return await mail.do_send(account, to, subject, body, in_reply_to)


@mcp.tool()
async def save_draft(
    account: str,
    to: list[str] | str,
    subject: str,
    body: str,
    in_reply_to: str | None = None,
) -> dict:
    """Save an email as a draft in the account's Drafts folder without sending."""
    from mailpi.api import mail

    return await mail.do_save_draft(account, to, subject, body, in_reply_to)


@mcp.tool()
async def flag_message(
    account: str,
    message_id: str,
    flag: str,
    value: bool,
    folder: str = "INBOX",
) -> dict:
    """Add or remove a flag on a message. Valid flags: seen, flagged, answered, draft, deleted."""
    from mailpi.api import mail

    return await mail.do_flag(account, message_id, flag, value, folder)


@mcp.tool()
async def move_message(
    account: str,
    message_id: str,
    folder: str,
    folder_from: str = "INBOX",
) -> dict:
    """Move a message between folders within the same account."""
    from mailpi.api import mail

    return await mail.do_move(account, message_id, folder, folder_from)


# ---------------------------------------------------------------------------
# Entity tools (plan §4.2). Thin delegations to mailpi.entities so the same
# logic runs from MCP, HTTP, and the UI.
# ---------------------------------------------------------------------------


@mcp.tool()
def get_entity(name: str) -> dict | None:
    """Look up an entity profile (person, org, other) by canonical name or any alias."""
    from mailpi import entities

    return entities.get_entity(name)


@mcp.tool()
def search_entities(query: str, limit: int = 10) -> list[dict]:
    """Substring-search entities across canonical name, aliases, and free notes."""
    from mailpi import entities

    return entities.search_entities(query, limit)


@mcp.tool()
def upsert_entity(
    name: str,
    kind: str,
    fields: dict,
    aliases: list[str] | None = None,
    source_message_id: str | None = None,
    source_account: str | None = None,
    role: str | None = None,
) -> dict:
    """Create or merge-update an entity profile; deep-merges fields, logs scalar conflicts in free_notes, and auto-links to the source message if account+id given. kind in {person,org,other}."""
    from mailpi import entities

    return entities.upsert_entity(
        name=name,
        kind=kind,
        fields=fields or {},
        aliases=aliases,
        source_message_id=source_message_id,
        source_account=source_account,
        role=role,
    )


@mcp.tool()
def link_entity_to_message(
    name: str, account: str, message_id: str, role: str | None = None
) -> dict:
    """Add a mention row connecting an existing entity to a specific (account, message_id). Role is free-form (e.g. 'from','to','mentioned')."""
    from mailpi import entities

    return entities.link_entity_to_message(name, account, message_id, role)


@mcp.tool()
def get_entities_in_message(account: str, message_id: str) -> list[dict]:
    """Reverse lookup: list every entity profile linked to a given message."""
    from mailpi import entities

    return entities.get_entities_in_message(account, message_id)


@mcp.tool()
def delete_entity(name: str) -> dict:
    """Delete an entity profile (cascades to its aliases and mentions). Resolves by canonical name or alias."""
    from mailpi import entities

    return entities.delete_entity(name)


# ---------------------------------------------------------------------------
# Ops tools (upgrade 9): health + storage so an agent can check the box it
# runs on without shell access.
# ---------------------------------------------------------------------------


@mcp.tool()
def health() -> dict:
    """Workstation health: version, uptime, per-account sync status, DB size
    and fragmentation, disk free, webhook queue depth, LLM spend today."""
    import time as _time

    from mailpi import __version__, accounts, maintenance

    out: dict = {"ok": True, "version": __version__}
    try:
        report = maintenance.storage_report()
        out.update(
            {
                "mail_total_bytes": report["mail_total_bytes"],
                "db_bytes": report["db"]["bytes"],
                "db_fragmentation": report["db"]["fragmentation"],
                "disk_free_bytes": report["disk"]["free_bytes"],
                "webhook_queue": report["webhook_queue"],
                "llm_spend_today_usd": report["llm_spend_today_usd"],
                "sync": [
                    {
                        "name": a["name"],
                        "status": a.get("status"),
                        "last_synced_at": a.get("last_synced_at"),
                    }
                    for a in accounts.list_accounts()
                ],
            }
        )
    except Exception as exc:
        out["ok"] = False
        out["error"] = str(exc)
    return out


@mcp.tool()
def storage_report(fresh_du: bool = False) -> dict:
    """Detailed storage breakdown: per-account Maildir sizes, largest SQLite
    tables, WAL size, how much a VACUUM would reclaim. fresh_du=True
    recomputes Maildir sizes (slow, minutes on a big Maildir)."""
    from mailpi import maintenance

    return maintenance.storage_report(fresh_du=fresh_du)


@mcp.tool()
def index_status(refresh: bool = False) -> dict:
    """Search-index freshness — check this BEFORE trusting windowed searches
    ("last hour" etc.). An unindexed message is invisible to every search tool.

    Returns per-account `inbox_unindexed_estimate` (files newer than the index
    watermark — an estimate, not an exact count), `newest_indexed_at` vs
    `inbox_newest_file_ts`, the `last_index_run` record (a crashed run is
    recorded as an error, not silently dropped), and `sync_hook_last_error`
    (delivery failures of the post-sync trigger). Cached ~60s unless
    refresh=True."""
    from mailpi import maintenance

    return maintenance.index_status(refresh=refresh)


if __name__ == "__main__":
    mcp.run()
