"""mailpi MCP server (stdio).

Exposes the same operations as the HTTP API as MCP tools so that Claude Code,
Claude Desktop, Codex CLI, Gemini CLI, Cursor, Windsurf, etc. can drive mail
over an SSH stdio transport. Tool bodies are intentionally thin — all real
work lives in mailpi.accounts / mailpi.himalaya / mailpi.api.mail.

AUTH: every tool requires a bearer token validated against the same
``api_tokens`` table the HTTP API uses (mint: ``bin/mailpi-token mint <label>
<read|write>``). The secret is read per call from ``MAILPI_MCP_TOKEN`` env
(useful for same-host clients) or ``config.MCP_AGENT_TOKEN_PATH`` (default
``~/.config/mailpi/agent.token``, chmod 600 — a group/world-readable file is
refused). Note for SSH transports: an env var set on the LOCAL client does
not cross the SSH boundary — remote clients use the token file on the Pi. Revocation/expiry takes
effect mid-session (no per-call caching). Scopes: read tools need ``read``,
mailbox/entity mutations need ``write``. Every call that reaches a tool body —
success, tool error, or rejected token — lands in ``api_audit`` (method
``MCP``), the same trail the HTTP surface writes. (Calls rejected earlier,
by the client's own schema validation, never reach this process's tools and
are only visible client-side.) Diagnostics go to stderr ONLY: stdout is the JSON-RPC
channel.
"""

import functools
import inspect
import os
import sys
from datetime import datetime, timezone

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("mailpi")

# Tool → required token scope. Write tools mutate the mailbox (send/draft/
# flag/move) or the entity store; everything else is read-only.
TOOL_SCOPES: dict[str, str] = {}


class McpAuthError(RuntimeError):
    """Raised inside a tool when the caller's token is missing or rejected.
    FastMCP surfaces the message to the agent as a tool error."""


def _diag(msg: str) -> None:
    """Stderr-only diagnostics — never stdout (JSON-RPC channel)."""
    print(f"[mailpi-mcp] {msg}", file=sys.stderr)


def _presented_token() -> str | None:
    """The caller's token secret: env first, then the 0600 agent token file.
    Read per call so a rotated file takes effect without restarting clients.
    The file is opened O_NOFOLLOW and the mode checked on the open fd — a
    symlink to a loose-perms file (or a mid-read perms race) is refused, not
    followed. Never returns the secret to logs or error messages."""
    from mailpi import config

    secret = (os.environ.get("MAILPI_MCP_TOKEN") or "").strip()
    if secret:
        return secret
    p = config.MCP_AGENT_TOKEN_PATH
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)  # a FIFO at the path must not hang us
    try:
        fd = os.open(p, os.O_RDONLY | nofollow | nonblock)
    except OSError as exc:
        import errno as _errno

        if exc.errno == _errno.ELOOP:
            _diag(f"agent token file {p} is a symlink — refusing")
        elif exc.errno != _errno.ENOENT:
            _diag(f"agent token file {p} unreadable ({exc}) — treating as absent")
        return None
    try:
        import stat as _stat

        st = os.fstat(fd)
        if not _stat.S_ISREG(st.st_mode):
            _diag(f"agent token file {p} is not a regular file — refusing")
            return None
        if st.st_mode & 0o077:
            _diag(
                f"agent token file {p} is group/world-readable "
                f"({oct(st.st_mode & 0o777)}) — refusing it; chmod 600"
            )
            return None
        data = os.read(fd, 4096).decode("utf-8", errors="replace").strip()
        return data or None
    except (OSError, UnicodeDecodeError) as exc:
        # A read or decode failure is an ABSENT token: authentication then
        # fails with the normal audited 401 path, never an unhandled crash.
        _diag(f"agent token file {p} unreadable: {exc}")
        return None
    finally:
        os.close(fd)


def _audit(label: str | None, tool: str, status: int) -> None:
    """One api_audit row per tool call — best-effort, matching the HTTP
    middleware's stance (a busy DB must not break the call it describes)."""
    from mailpi import db

    try:
        db.record_api_audit(
            token_label=label,
            method="MCP",
            path=f"mcp:{tool}",
            status=int(status),
            at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
    except Exception:  # noqa: BLE001
        pass


def _authenticate(scope: str, tool: str) -> dict:
    from mailpi import config, tokens

    secret = _presented_token()
    if not secret:
        _audit(None, tool, 401)
        raise McpAuthError(
            "no agent token available. Mint one on the Pi with "
            "`bin/mailpi-token mint <label> <read|write>`, then either set "
            "MAILPI_MCP_TOKEN in this MCP client's config (do NOT put it on "
            "an ssh command line — process lists leak it) or write the "
            f"plaintext to {config.MCP_AGENT_TOKEN_PATH} with chmod 600."
        )
    try:
        view = tokens.validate_secret(secret, scope)
    except tokens.TokenRejected as exc:
        if exc.code == "insufficient_scope":
            # The token authenticated fine — attribute the attempted write to
            # its label in the audit trail (matching what the HTTP path
            # stashes before its scope check).
            _audit(exc.label, tool, 403)
            raise McpAuthError(
                f"tool '{tool}' requires write scope and the presented token "
                "is read-only. Mint a write-scoped token for send/flag/move/"
                "entity edits — keep day-to-day triage clients read-only."
            ) from exc
        _audit(None, tool, 401)
        raise McpAuthError(f"{exc.reason} ({exc.code})") from exc
    return view


def _audit_status(exc: BaseException) -> int:
    """Map tool-body exceptions to honest audit statuses: caller-input errors
    are 422s, not server errors. (QueryFilterError subclasses ValueError;
    tools also raise plain ValueError for malformed input like a bad mid.)"""
    from mailpi.himalaya import UnsupportedQueryError
    from mailpi.search import QueryFilterError

    if isinstance(exc, (QueryFilterError, UnsupportedQueryError, ValueError)):
        return 422
    return 500


def _auth(scope: str):
    """Per-call token enforcement + audit for MCP tools.

    Preserves the wrapped function's exact signature (``__signature__``) so
    FastMCP's schema generation is unaffected, and supports both the async
    mail tools and the sync entity/ops tools."""

    def deco(fn):
        TOOL_SCOPES[fn.__name__] = scope
        sig = inspect.signature(fn)

        def _guard():
            return _authenticate(scope, fn.__name__)

        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def awrapper(*args, **kwargs):
                view = _guard()  # McpAuthError audited inside _authenticate
                try:
                    result = await fn(*args, **kwargs)
                except Exception as exc:
                    _audit(view["label"], fn.__name__, _audit_status(exc))
                    raise
                _audit(view["label"], fn.__name__, 200)
                return result

            awrapper.__signature__ = sig
            return awrapper

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            view = _guard()
            try:
                result = fn(*args, **kwargs)
            except Exception as exc:
                _audit(view["label"], fn.__name__, _audit_status(exc))
                raise
            _audit(view["label"], fn.__name__, 200)
            return result

        wrapper.__signature__ = sig
        return wrapper

    return deco


@mcp.tool()
@_auth("read")
async def list_accounts() -> list[dict]:
    """List configured mail accounts (no secrets)."""
    from mailpi import accounts

    return accounts.list_accounts()


@mcp.tool()
@_auth("read")
async def list_envelopes(
    account: str,
    folder: str = "INBOX",
    page: int = 1,
    size: int = 50,
    query: str | None = None,
) -> list[dict]:
    """Browse recent envelopes in one account+folder, newest first.

    BROWSING ONLY — do not filter with `query`. Any non-empty query raises an
    error telling you to use `search_messages` instead, for two reasons:
    himalaya's grammar is day-granular (no `since:1h`), and filtered envelope
    listing falls back to a live-IMAP round trip that hangs on Gmail accounts.
    For "what arrived recently" / sender / subject / full-text questions use
    `search_messages` (spans accounts, arrival-based windows, `filters_applied`
    verification, durable `mid` for follow-up reads). Untranslatable queries
    raise a clear error — they never silently return unfiltered newest-N.
    """
    if query and query.strip():
        from mailpi import himalaya

        raise himalaya.UnsupportedQueryError(
            f"list_envelopes does not accept queries ({query!r}): day-granular "
            "grammar only, and filtered listing falls back to a hang-prone "
            "live-IMAP round trip. Use search_messages — it supports since:30m/"
            "since:1h arrival windows, from:/to:/subject:/body: scopes, and "
            "returns durable mids for read_message_by_mid."
        )
    from mailpi import himalaya

    return await himalaya.list_envelopes(account, folder, page, size, query)


@mcp.tool()
@_auth("read")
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
@_auth("read")
async def read_message_by_mid(mid: str) -> dict:
    """Read a single message by its durable id (`mid` from a search hit).
    Reliable across index rebuilds and folder moves — prefer this over
    `read_message` for anything you found via `search_messages`. Returns
    headers + body. Raises a tool error for an unknown mid."""
    import asyncio
    import re as _re

    from mailpi import search

    if not _re.fullmatch(r"m_[a-z2-7]+", (mid or "").strip()):
        raise ValueError(f"malformed mid: {mid!r} — expected the m_… value from a search hit")
    message = await asyncio.to_thread(search.read_by_mid, mid.strip())
    if message is None:
        raise ValueError(
            f"no on-disk copy resolves for mid {mid!r} — was the message pruned?"
            " Re-run search_messages for a fresh hit."
        )
    return message


@mcp.tool()
@_auth("read")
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
@_auth("write")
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
@_auth("write")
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
@_auth("write")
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
@_auth("write")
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
@_auth("read")
def get_entity(name: str) -> dict | None:
    """Look up an entity profile (person, org, other) by canonical name or any alias."""
    from mailpi import entities

    return entities.get_entity(name)


@mcp.tool()
@_auth("read")
def search_entities(query: str, limit: int = 10) -> list[dict]:
    """Substring-search entities across canonical name, aliases, and free notes."""
    from mailpi import entities

    return entities.search_entities(query, limit)


@mcp.tool()
@_auth("write")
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
@_auth("write")
def link_entity_to_message(
    name: str, account: str, message_id: str, role: str | None = None
) -> dict:
    """Add a mention row connecting an existing entity to a specific (account, message_id). Role is free-form (e.g. 'from','to','mentioned')."""
    from mailpi import entities

    return entities.link_entity_to_message(name, account, message_id, role)


@mcp.tool()
@_auth("read")
def get_entities_in_message(account: str, message_id: str) -> list[dict]:
    """Reverse lookup: list every entity profile linked to a given message."""
    from mailpi import entities

    return entities.get_entities_in_message(account, message_id)


@mcp.tool()
@_auth("write")
def delete_entity(name: str) -> dict:
    """Delete an entity profile (cascades to its aliases and mentions). Resolves by canonical name or alias."""
    from mailpi import entities

    return entities.delete_entity(name)


# ---------------------------------------------------------------------------
# Ops tools (upgrade 9): health + storage so an agent can check the box it
# runs on without shell access.
# ---------------------------------------------------------------------------


@mcp.tool()
@_auth("read")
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
@_auth("read")
def storage_report(fresh_du: bool = False) -> dict:
    """Detailed storage breakdown: per-account Maildir sizes, largest SQLite
    tables, WAL size, how much a VACUUM would reclaim. fresh_du=True
    recomputes Maildir sizes (slow, minutes on a big Maildir)."""
    from mailpi import maintenance

    return maintenance.storage_report(fresh_du=fresh_du)


@mcp.tool()
@_auth("read")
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
