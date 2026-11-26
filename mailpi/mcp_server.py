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
    a sub-day window (e.g. "the last hour") omit `query`, take the recent
    envelopes, and filter them by their `date` field yourself. An unrecognized
    query (colon syntax, `since:"1h"`, etc.) is ignored rather than failing the
    call, so the listing still returns.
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

    Unlike `list_envelopes` (a day-granular, single-folder IMAP filter), this
    queries a local SQLite FTS5 index of message headers AND decoded bodies, so
    it finds words inside message text and spans accounts in one call.

    Query grammar: bare words match subject/body/from/to; `from:x` `to:x`
    `subject:x` `body:x` scope to a field; `account:NAME` `folder:INBOX`
    `after:YYYY-MM-DD` `before:YYYY-MM-DD` filter; `"quoted phrase"` and a
    trailing `*` (prefix) are supported. The `account`/`folder`/`after`/`before`
    arguments override any inline filter of the same name.

    Returns `{query, total, limit, offset, hits:[{account, folder, from,
    subject, date, snippet, path, ...}]}`. Open a hit's full body with
    `read_message` is NOT reliable here (maildir ids are unstable) — the hit
    carries `account`+`folder` you can pass to `list_envelopes`/`read_message`
    for a fresh id, or use the web UI's open link.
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
async def read_message(
    account: str,
    message_id: str,
    folder: str = "INBOX",
) -> dict:
    """Read a single message by id from an account+folder. Returns headers + body."""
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


if __name__ == "__main__":
    mcp.run()
