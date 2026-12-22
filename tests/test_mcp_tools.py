"""MCP server tool surface: registration, schemas, and the durable-id /
freshness tool round-trips. Token auth has its own module (test_mcp_auth.py);
these tests present a valid read token so they exercise the tool bodies."""
import asyncio
from pathlib import Path

import pytest

from email.message import EmailMessage

from mailpi import mcp_server, tokens

EXPECTED_TOOLS = {
    "list_accounts", "list_envelopes", "search_messages", "read_message",
    "read_message_by_mid", "send_message", "save_draft", "flag_message",
    "move_message", "get_entity", "search_entities", "upsert_entity",
    "link_entity_to_message", "get_entities_in_message", "delete_entity",
    "health", "storage_report", "index_status",
}


@pytest.fixture(autouse=True)
def _present_read_token(fresh_db, monkeypatch, tmp_path):
    from mailpi import config

    monkeypatch.delenv("MAILPI_MCP_TOKEN", raising=False)
    monkeypatch.setattr(config, "MCP_AGENT_TOKEN_PATH", tmp_path / "cfg" / "agent.token")
    monkeypatch.setenv("MAILPI_MCP_TOKEN",
                       tokens.mint(label="tools-test", scope="read")["plaintext"])
    yield


def test_all_tools_registered_with_valid_schemas():
    """FastMCP registration must survive tool changes: every expected tool is
    present and its JSON schema is a well-formed object (a broken decorator or
    signature would surface here, not in production)."""
    tools = asyncio.run(mcp_server.mcp.list_tools())
    names = {t.name for t in tools}
    missing = EXPECTED_TOOLS - names
    assert not missing, f"tools missing from MCP registration: {missing}"
    for t in tools:
        if t.name in EXPECTED_TOOLS:
            assert isinstance(t.inputSchema, dict)
            assert t.inputSchema.get("type") == "object"


def _write_eml(dir_path, name, msg):
    dir_path.mkdir(parents=True, exist_ok=True)
    p = dir_path / name
    p.write_bytes(msg.as_bytes())
    return p


async def test_search_and_read_by_mid_tool_roundtrip(fresh_db, tmp_path):
    m = EmailMessage()
    m["Subject"] = "Invoice"
    m["From"] = "a@b.com"
    m["To"] = "me@x.com"
    m["Message-ID"] = "<mcp1@x>"
    m["Date"] = "Sat, 02 May 2026 10:00:00 +0000"
    m.set_content("mcp-roundtrip-body")
    p = _write_eml(tmp_path / "Mail" / "Work" / "INBOX" / "cur",
                   "1.a,U=7:2,S", m)
    conn = fresh_db.connect()
    from mailpi import search
    assert search.index_message(conn, "Work", "INBOX", "1.a,U=7", p)
    conn.close()

    res = await mcp_server.search_messages("mcp-roundtrip-body")
    assert res["total"] == 1
    hit = res["hits"][0]
    assert hit["mid"] and hit["uid"] == "7"

    msg = await mcp_server.read_message_by_mid(hit["mid"])
    assert "Invoice" in (msg.get("subject") or "")
    assert msg["id"] == hit["mid"]

    with pytest.raises(ValueError, match="no on-disk copy resolves"):
        await mcp_server.read_message_by_mid("m_zzzzzzzzzzzzzzzzzzzzzzzzzz")


def test_index_status_tool(fresh_db):
    out = mcp_server.index_status()
    assert "accounts" in out
    assert "last_index_run" in out
    assert "sync_hook_last_error" in out


def test_timer_command_acquires_lock_and_indexes(fresh_db, tmp_path, monkeypatch):
    """Regression (review round 2, the live-verified double-flock bug): the
    timer's ExecStart must be able to actually index. The unit file must NOT
    wrap --run-once in flock(1) (run_index_pass owns the lock), and the real
    subprocess must acquire it and index mail end-to-end."""
    import json as _json
    import os
    import subprocess
    import sys

    from email.message import EmailMessage
    from mailpi import config, search

    # 1. The unit must not double-lock (flock(1) wrapper + run_index_pass's
    #    own flock = the timer skips 100% of runs forever).
    unit = Path(__file__).resolve().parent.parent / "systemd" / "mailpi-index.service"
    exec_line = next(
        line for line in unit.read_text().splitlines()
        if line.startswith("ExecStart=")
    )
    assert "flock" not in exec_line, (
        "mailpi-index.service must not flock — run_index_pass owns the lock; "
        "an outer flock(1) double-locks and skips every timer run")
    assert "--run-once" in exec_line

    # 2. End-to-end: real subprocess, isolated HOME/data, one message on disk.
    home = tmp_path / "timerhome"
    data = home / ".local" / "share" / "mailpi"
    (tmp_path / "Mail" / "TimerAcct" / "INBOX" / "new").mkdir(parents=True,
                                                              exist_ok=True)
    mail = tmp_path / "Mail" / "TimerAcct" / "INBOX" / "cur"
    mail.mkdir(parents=True, exist_ok=True)
    m = EmailMessage()
    m["Subject"] = "Timer mail"
    m["From"] = "t@t.com"
    m["To"] = "me@x.com"
    m["Message-ID"] = "<timer1@x>"
    m["Date"] = "Sat, 02 May 2026 10:00:00 +0000"
    m.set_content("timer-e2e-body")
    (mail / "1.t:2,S").write_bytes(m.as_bytes())

    env = {k: v for k, v in os.environ.items()
           if k not in ("MAILPI_DATA_DIR", "MAILPI_MAIL_ROOT", "MAILPI_INDEX_LOCK")}
    env.update({
        "HOME": str(home),
        "MAILPI_DATA_DIR": str(data),
        "MAILPI_MAIL_ROOT": str(tmp_path / "Mail"),
        "MAILPI_INDEX_LOCK": str(data / "index.lock"),
    })
    bin_ = Path(__file__).resolve().parent.parent / "bin" / "mailpi-index"
    # Seed an account row (a fresh install has none until onboarding; the
    # incremental pass walks real accounts only). --stats migrates the DB.
    subprocess.run([sys.executable, str(bin_), "--stats", "--json"],
                   env=env, capture_output=True, text=True, timeout=120)
    import sqlite3 as _sq

    con = _sq.connect(data / "app.db")
    con.execute(
        "INSERT INTO accounts(name, email, display_name, smtp_host, smtp_port,"
        " created_at, updated_at) VALUES ('TimerAcct','t@t.com','Timer','smtp.t',587,"
        " '2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')")
    con.commit()
    con.close()
    r = subprocess.run(
        [sys.executable, str(bin_), "--run-once", "--json"],
        env=env, capture_output=True, text=True, timeout=120,
    )
    assert r.returncode == 0, r.stderr
    out = _json.loads(r.stdout.strip().splitlines()[-1])
    assert out["indexed"] == 1, out

    # The pass recorded its run stats in the isolated DB.
    import sqlite3 as _sq

    con = _sq.connect(f"file:{data / 'app.db'}?mode=ro", uri=True)
    rec = _json.loads(con.execute(
        "SELECT value FROM settings WHERE key='index_last_run'").fetchone()[0])
    con.close()
    assert rec["indexed"] == 1 and rec["error"] is None
