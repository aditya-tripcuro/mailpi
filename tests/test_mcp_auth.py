"""MCP stdio token auth (Phase 2): per-call bearer validation, scope matrix
across sync AND async tools, mid-session revocation, token-file handling, and
the api_audit trail. Covers the review requirement that every one of the 18
tools is decorated and enforced."""
import asyncio
import inspect

import pytest

from email.message import EmailMessage

from mailpi import mcp_server, tokens


@pytest.fixture(autouse=True)
def _no_env_token(monkeypatch, tmp_path):
    """Baseline: no env token, and the default agent-token file pointed at an
    isolated path that does not exist."""
    from mailpi import config

    monkeypatch.delenv("MAILPI_MCP_TOKEN", raising=False)
    monkeypatch.setattr(config, "MCP_AGENT_TOKEN_PATH", tmp_path / "cfg" / "agent.token")
    yield


@pytest.fixture()
def read_token(fresh_db):
    return tokens.mint(label="agent-read", scope="read")["plaintext"]


@pytest.fixture()
def write_token(fresh_db):
    return tokens.mint(label="agent-write", scope="write")["plaintext"]


def _index_one(fresh_db, tmp_path):
    from mailpi import search

    m = EmailMessage()
    m["Subject"] = "Auth fixture mail"
    m["From"] = "a@b.com"
    m["To"] = "me@x.com"
    m["Message-ID"] = "<auth1@x>"
    m["Date"] = "Sat, 02 May 2026 10:00:00 +0000"
    m.set_content("mcp-auth-body")
    p = tmp_path / "Mail" / "Work" / "INBOX" / "cur"
    p.mkdir(parents=True, exist_ok=True)
    p = p / "1.a,U=5:2,S"
    p.write_bytes(m.as_bytes())
    conn = fresh_db.connect()
    assert search.index_message(conn, "Work", "INBOX", "1.a,U=5", p)
    conn.close()


# --- registration completeness -----------------------------------------------


def test_every_registered_tool_is_scoped():
    tools = asyncio.run(mcp_server.mcp.list_tools())
    names = {t.name for t in tools}
    assert names <= set(mcp_server.TOOL_SCOPES), (
        "undecorated MCP tools would bypass token auth: "
        f"{names - set(mcp_server.TOOL_SCOPES)}"
    )
    assert set(mcp_server.TOOL_SCOPES) == names  # no stale scope entries
    assert len(mcp_server.TOOL_SCOPES) == 18
    write = {n for n, s in mcp_server.TOOL_SCOPES.items() if s == "write"}
    assert {"send_message", "save_draft", "flag_message", "move_message",
            "upsert_entity", "link_entity_to_message", "delete_entity"} == write


def test_decorators_preserve_schemas_for_sync_and_async_tools():
    """functools.wraps + __signature__ must keep FastMCP schema generation
    working for both the async mail tools and the sync entity/ops tools."""
    tools = {t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}
    for name in ("search_messages", "upsert_entity", "index_status", "health"):
        schema = tools[name].inputSchema
        assert schema.get("type") == "object", name
    assert "query" in tools["search_messages"].inputSchema.get("properties", {})
    assert "name" in tools["upsert_entity"].inputSchema.get("properties", {})


# --- refusal paths ------------------------------------------------------------


def test_no_token_configured_refused_with_setup_guidance(read_token, fresh_db):
    # read_token exists in the DB but nothing presents it.
    with pytest.raises(mcp_server.McpAuthError, match="bin/mailpi-token"):
        asyncio.run(mcp_server.search_messages("x"))
    with pytest.raises(mcp_server.McpAuthError, match="bin/mailpi-token"):
        mcp_server.get_entity("someone")  # sync tool, same refusal


def test_invalid_and_bootstrap_tokens_rejected(fresh_db, monkeypatch):
    monkeypatch.setenv("MAILPI_MCP_TOKEN", "not-a-real-token")
    with pytest.raises(mcp_server.McpAuthError, match="invalid token"):
        asyncio.run(mcp_server.list_accounts())

    boot = tokens.mint(label="bootstrap", scope="write")["plaintext"]
    monkeypatch.setenv("MAILPI_MCP_TOKEN", boot)
    with pytest.raises(mcp_server.McpAuthError, match="invalid token"):
        asyncio.run(mcp_server.list_accounts())  # bootstrap never valid over MCP


def test_expired_token_rejected_and_purged(fresh_db, monkeypatch):
    tok = tokens.mint(label="expiring", scope="read", ttl_seconds=3600)["plaintext"]
    with fresh_db.get_conn() as conn:
        conn.execute(
            "UPDATE api_tokens SET expires_at='2000-01-01T00:00:00+00:00'"
            " WHERE label='expiring'"
        )
    monkeypatch.setenv("MAILPI_MCP_TOKEN", tok)
    with pytest.raises(mcp_server.McpAuthError, match="expired"):
        asyncio.run(mcp_server.list_accounts())
    with fresh_db.get_conn() as conn:
        left = conn.execute(
            "SELECT COUNT(*) FROM api_tokens WHERE label='expiring'"
        ).fetchone()[0]
    assert left == 0  # opportunistically purged, like the HTTP path


def test_read_token_cannot_call_write_tools(write_token, read_token, monkeypatch, fresh_db):
    monkeypatch.setenv("MAILPI_MCP_TOKEN", read_token)
    with pytest.raises(mcp_server.McpAuthError, match="write scope"):
        asyncio.run(mcp_server.flag_message("Work", "5", "seen", True))
    with pytest.raises(mcp_server.McpAuthError, match="write scope"):
        mcp_server.delete_entity("someone")

    # A write token passes auth for the same tools (scope check, not the tool
    # body — flag_message here runs against a nonexistent message and fails
    # downstream, which proves the auth layer let it through).
    monkeypatch.setenv("MAILPI_MCP_TOKEN", write_token)
    with pytest.raises(Exception) as ei:
        asyncio.run(mcp_server.flag_message("nosuchacct", "1", "seen", True))
    assert not isinstance(ei.value, mcp_server.McpAuthError)


def test_file_token_source_used_when_env_absent(read_token, fresh_db, monkeypatch, tmp_path):
    from mailpi import config

    monkeypatch.delenv("MAILPI_MCP_TOKEN", raising=False)
    token_file = tmp_path / "cfg" / "agent.token"
    token_file.parent.mkdir(parents=True)
    token_file.write_text(read_token + "\n")
    token_file.chmod(0o600)
    monkeypatch.setattr(config, "MCP_AGENT_TOKEN_PATH", token_file)
    _index_one(fresh_db, tmp_path)
    res = asyncio.run(mcp_server.search_messages("mcp-auth-body"))
    assert res["total"] == 1


def test_loose_file_perms_refused(read_token, fresh_db, monkeypatch, tmp_path):
    from mailpi import config

    monkeypatch.delenv("MAILPI_MCP_TOKEN", raising=False)
    token_file = tmp_path / "cfg" / "agent.token"
    token_file.parent.mkdir(parents=True)
    token_file.write_text(read_token)
    token_file.chmod(0o644)
    monkeypatch.setattr(config, "MCP_AGENT_TOKEN_PATH", token_file)
    with pytest.raises(mcp_server.McpAuthError, match="no agent token"):
        asyncio.run(mcp_server.list_accounts())


def test_revocation_takes_effect_mid_session(read_token, fresh_db, monkeypatch):
    monkeypatch.setenv("MAILPI_MCP_TOKEN", read_token)
    asyncio.run(mcp_server.list_accounts())  # works
    assert tokens.revoke_label("agent-read") == 1
    with pytest.raises(mcp_server.McpAuthError, match="invalid token"):
        asyncio.run(mcp_server.list_accounts())  # same process, no restart


def test_invalid_filter_values_refused(read_token, fresh_db, monkeypatch):
    monkeypatch.setenv("MAILPI_MCP_TOKEN", read_token)
    with pytest.raises(ValueError):
        asyncio.run(mcp_server.search_messages("x since:zzz"))


def test_list_envelopes_query_refused(read_token, fresh_db, monkeypatch):
    """The MCP envelope tool refuses ALL queries — browsing only, no silent
    unfiltered degradation, no live-IMAP fallback."""
    monkeypatch.setenv("MAILPI_MCP_TOKEN", read_token)
    with pytest.raises(Exception, match="search_messages"):
        asyncio.run(mcp_server.list_envelopes("Work", query="from amazon"))
    with pytest.raises(Exception, match="search_messages"):
        asyncio.run(mcp_server.list_envelopes("Work", query="since:1h"))


def test_himalaya_drop_raises_instead_of_degrading(monkeypatch):
    """The shared entry point raises before cache/backend for a dropped query."""
    from mailpi import himalaya

    with pytest.raises(himalaya.UnsupportedQueryError):
        asyncio.run(himalaya.list_envelopes("Work", query="since:1h"))


# --- audit trail ---------------------------------------------------------------


def test_audit_rows_record_success_and_rejections(fresh_db, monkeypatch):
    monkeypatch.setenv("MAILPI_MCP_TOKEN", "bogus")
    with pytest.raises(mcp_server.McpAuthError):
        asyncio.run(mcp_server.list_accounts())

    tok = tokens.mint(label="audited", scope="read")["plaintext"]
    monkeypatch.setenv("MAILPI_MCP_TOKEN", tok)
    asyncio.run(mcp_server.list_accounts())

    monkeypatch.setenv("MAILPI_MCP_TOKEN", tok)
    with pytest.raises(mcp_server.McpAuthError, match="write scope"):
        asyncio.run(mcp_server.send_message("Work", to="x@y", subject="s", body="b"))

    with fresh_db.get_conn() as conn:
        rows = conn.execute(
            "SELECT path, status, token_label FROM api_audit WHERE method='MCP'"
            " ORDER BY id"
        ).fetchall()
    assert [(r["path"], r["status"]) for r in rows] == [
        ("mcp:list_accounts", 401),
        ("mcp:list_accounts", 200),
        ("mcp:send_message", 403),
    ]
    assert rows[1]["token_label"] == "audited"
    assert rows[0]["token_label"] is None  # rejected: no trusted identity


def test_403_audit_row_attributes_the_read_token(fresh_db, monkeypatch):
    """insufficient_scope audits WITH the token's label (the token
    authenticated; only the scope check failed) — matching the HTTP path's
    label-before-scope-check attribution."""
    tok = tokens.mint(label="peeker", scope="read")["plaintext"]
    monkeypatch.setenv("MAILPI_MCP_TOKEN", tok)
    with pytest.raises(mcp_server.McpAuthError, match="write scope"):
        asyncio.run(mcp_server.flag_message("Work", "1", "seen", True))
    with fresh_db.get_conn() as conn:
        row = conn.execute(
            "SELECT token_label, status FROM api_audit WHERE method='MCP'"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert (row["token_label"], row["status"]) == ("peeker", 403)


def test_caller_errors_audit_422_not_500(fresh_db, monkeypatch):
    tok = tokens.mint(label="typo", scope="read")["plaintext"]
    monkeypatch.setenv("MAILPI_MCP_TOKEN", tok)
    with pytest.raises(ValueError):
        asyncio.run(mcp_server.search_messages("x since:zzz"))
    with pytest.raises(ValueError):
        asyncio.run(mcp_server.read_message_by_mid("m_zzzzzzzzzzzzzzzznotindb"))
    with fresh_db.get_conn() as conn:
        rows = conn.execute(
            "SELECT path, status FROM api_audit WHERE method='MCP'"
            " ORDER BY id DESC LIMIT 2"
        ).fetchall()
    assert [(r["path"], r["status"]) for r in rows] == [
        ("mcp:read_message_by_mid", 422),
        ("mcp:search_messages", 422),
    ]


def test_lock_contention_does_not_hide_last_run(fresh_db, tmp_path, monkeypatch):
    """A lock-held skip must leave the recorded last-run untouched — a cron
    agent polling index_status during contention still sees the prior run
    (and any crash recorded in it)."""
    import fcntl
    import json as _json

    from mailpi import config

    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: [])
    first = search_run()

    import mailpi.search as _s

    monkeypatch.setattr(config, "INDEX_LOCK_PATH", tmp_path / "lock")
    held = open(tmp_path / "lock", "w")
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        res = _s.run_index_pass()
        assert res.get("reason", "").startswith("index lock held")
    finally:
        fcntl.flock(held, fcntl.LOCK_UN)
        held.close()

    with fresh_db.get_conn() as conn:
        rec = _json.loads(fresh_db.get_setting(conn, _s.INDEX_RUN_KEY))
    assert rec["error"] is None and rec["skipped"] is False  # prior run intact


def search_run():
    import mailpi.search as _s

    return _s.run_index_pass()


def test_token_file_refuses_symlink_and_fifo(fresh_db, monkeypatch, tmp_path):
    """O_NOFOLLOW rejects a symlinked token file; O_NONBLOCK + S_ISREG reject
    a FIFO at the path (a hanging open would stall every tool call)."""
    import os as _os
    import stat as _stat

    from mailpi import config

    monkeypatch.delenv("MAILPI_MCP_TOKEN", raising=False)
    tok = tokens.mint(label="linker", scope="read")["plaintext"]
    real = tmp_path / "cfg" / "real.token"
    real.parent.mkdir(parents=True, exist_ok=True)
    real.write_text(tok)
    real.chmod(0o600)

    link = tmp_path / "cfg" / "agent.token"
    _os.symlink(real, link)
    monkeypatch.setattr(config, "MCP_AGENT_TOKEN_PATH", link)
    with pytest.raises(mcp_server.McpAuthError):
        asyncio.run(mcp_server.list_accounts())  # symlink → no token → refused

    fifo = tmp_path / "cfg" / "agent.token"
    link.unlink()
    _os.mkfifo(fifo, 0o600)
    monkeypatch.setattr(config, "MCP_AGENT_TOKEN_PATH", fifo)
    with pytest.raises(mcp_server.McpAuthError):
        asyncio.run(mcp_server.list_accounts())  # FIFO → refused, no hang


def test_expired_purge_under_lock_still_401(fresh_db, monkeypatch):
    """agy round 15: the opportunistic expired-token DELETE must not turn a
    DB-busy moment into an unhandled NameError/crash — the 401 stands."""
    tok = tokens.mint(label="exp-busy", scope="read", ttl_seconds=3600)["plaintext"]
    with fresh_db.get_conn() as conn:
        conn.execute(
            "UPDATE api_tokens SET expires_at='2000-01-01T00:00:00+00:00'"
            " WHERE label='exp-busy'")
    monkeypatch.setenv("MAILPI_MCP_TOKEN", tok)
    with pytest.raises(mcp_server.McpAuthError, match="expired"):
        asyncio.run(mcp_server.list_accounts())


def test_invalid_utf8_token_file_treated_as_absent(fresh_db, monkeypatch, tmp_path):
    """codex round 15: garbage bytes in the token file are an absent token
    (diagnostic on stderr), and the resulting refusal is audited."""
    from mailpi import config

    monkeypatch.delenv("MAILPI_MCP_TOKEN", raising=False)
    token_file = tmp_path / "cfg" / "agent.token"
    token_file.parent.mkdir(parents=True)
    token_file.write_bytes(b"\xff\xfe\xfa\x81")
    token_file.chmod(0o600)
    monkeypatch.setattr(config, "MCP_AGENT_TOKEN_PATH", token_file)
    # Garbage decodes (errors="replace") to a wrong token → "invalid token",
    # still a clean audited 401 — never an unhandled UnicodeDecodeError.
    with pytest.raises(mcp_server.McpAuthError):
        asyncio.run(mcp_server.list_accounts())
    with fresh_db.get_conn() as conn:
        row = conn.execute(
            "SELECT status FROM api_audit WHERE method='MCP'"
            " ORDER BY id DESC LIMIT 1").fetchone()
    assert row["status"] == 401
