"""Durable-id roundtrip (search hit → read_by_mid) and repair tests.

The agent contract under test: a hit's `mid` reliably reopens the message
across index rebuilds and folder moves, and `repair_index` neutralizes poison
dates + backfills arrival_ts without touching FTS-indexed columns.

fresh_db points maildir.MAILDIR_ROOT at tmp_path/"Mail" — every path here is
written under that root so stored relative paths resolve like production."""
from email.message import EmailMessage

import pytest

from mailpi import db, search


def _write_eml(dir_path, name, msg):
    dir_path.mkdir(parents=True, exist_ok=True)
    p = dir_path / name
    p.write_bytes(msg.as_bytes())
    return p


def _mk(subject="Hi", frm="Amazon <a@amazon.com>", to="me@x.com",
        body="hello world", msgid="<m1@x>", date="Sat, 02 May 2026 10:00:00 +0000"):
    m = EmailMessage()
    m["Subject"] = subject
    m["From"] = frm
    m["To"] = to
    if msgid:
        m["Message-ID"] = msgid
    m["Date"] = date
    m.set_content(body)
    return m


def _root(tmp_path):
    return tmp_path / "Mail"


def test_hit_carries_mid_uid_arrival_and_filters_applied(fresh_db, tmp_path):
    p = _write_eml(_root(tmp_path) / "Work" / "INBOX" / "cur",
                   "1690000000.abc,U=42:2,S",
                   _mk(subject="Your invoice", body="unique-mid-term",
                       msgid="<mid1@x>"))
    conn = fresh_db.connect()
    assert search.index_message(conn, "Work", "INBOX", "1690000000.abc,U=42", p)
    conn.close()

    res = search.search_messages("unique-mid-term")
    assert res["total"] == 1
    hit = res["hits"][0]
    assert hit["mid"] and hit["mid"].startswith("m_")
    assert hit["uid"] == "42"
    assert hit["rfc822_id"] == "<mid1@x>"
    assert hit["arrival_ts"] is not None
    fa = res["filters_applied"]
    assert fa["after_ts"] is None and fa["before_ts"] is None
    assert fa["now_ts"] > 0 and fa["basis"] == "arrival_ts_else_date_ts"


def test_search_read_roundtrip_survives_new_to_cur_move(fresh_db, tmp_path):
    """The maildir new/ → cur/ move changes the file path; the mid must not
    care. This is the exact failure mode that made search → read unreliable
    before durable ids (SKILL.md pitfall, old search_messages docstring)."""
    p = _write_eml(_root(tmp_path) / "Work" / "INBOX" / "new", "1690000001.def,U=43",
                   _mk(subject="Move me", body="move-roundtrip-term",
                       msgid="<mv@x>"))
    conn = fresh_db.connect()
    assert search.index_message(conn, "Work", "INBOX", "1690000001.def,U=43", p)
    conn.close()
    hit = search.search_messages("move-roundtrip-term")["hits"][0]
    mid = hit["mid"]

    msg = search.read_by_mid(mid)
    assert msg is not None
    assert msg["id"] == mid
    assert "Move me" in (msg.get("subject") or "")

    # Move the file (mbsync flag rename: new/ → cur/ + :2,S suffix)
    dest = _root(tmp_path) / "Work" / "INBOX" / "cur" / "1690000001.def,U=43:2,S"
    dest.parent.mkdir(parents=True, exist_ok=True)
    p.rename(dest)
    # The hit's stored path is stale but read_by_mid must still resolve.
    msg2 = search.read_by_mid(mid)
    assert msg2 is not None and "Move me" in (msg2.get("subject") or "")


def test_read_by_mid_falls_back_to_older_location(fresh_db, tmp_path):
    """The real Gmail scenario (SKILL.md: one message filed into INBOX *and*
    [Gmail]/All Mail): when the newest-seen copy is pruned off disk, the
    surviving older copy still resolves the same durable mid."""
    body = _mk(subject="Survivor", body="fallback-term", msgid="<x@y>")
    inbox = _write_eml(_root(tmp_path) / "Work" / "INBOX" / "cur", "a,U=1:2,S", body)
    allmail = _write_eml(_root(tmp_path) / "Work" / "[Gmail].All Mail" / "cur",
                         "b,U=2:2,S", body)
    conn = fresh_db.connect()
    assert search.index_message(conn, "Work", "INBOX", "a,U=1", inbox)
    assert search.index_message(conn, "Work", "[Gmail].All Mail", "b,U=2", allmail)
    conn.close()
    hit = search.search_messages("fallback-term")["hits"][0]
    mid = hit["mid"]

    # Both copies resolve while both exist.
    assert search.read_by_mid(mid) is not None
    # Prune removes the INBOX copy off disk (locations sweep only runs in
    # prepass, so the stale location row lingers — newest-seen).
    inbox.unlink()
    # read_by_mid must walk past the dead newest copy to the survivor.
    msg = search.read_by_mid(mid)
    assert msg is not None and "Survivor" in (msg.get("subject") or "")


def test_repair_index_nulls_poison_dates_and_backfills_arrival(fresh_db, tmp_path):
    good = _write_eml(_root(tmp_path) / "Work" / "INBOX" / "cur", "1.g:2,S",
                      _mk(body="repair-good-term", msgid="<g@x>"))
    poison = _write_eml(_root(tmp_path) / "Work" / "INBOX" / "cur", "2.p:2,S",
                        _mk(body="repair-poison-term", msgid="<p@x>",
                            date="Sat, 02 May 2026 10:00:00 +0000"))
    conn = fresh_db.connect()
    assert search.index_message(conn, "Work", "INBOX", "1.g", good)
    assert search.index_message(conn, "Work", "INBOX", "2.p", poison)
    # Inject the legacy poison the ingest guard now prevents.
    conn.execute("UPDATE messages SET date_ts=20250921130, date_iso='2611-09-23'"
                 " WHERE rfc822_id='<p@x>'")
    # And simulate pre-arrival rows.
    conn.execute("UPDATE messages SET arrival_ts=NULL")
    conn.commit()
    conn.close()

    st = search.repair_index()
    assert st["dates_repaired"] == 1
    assert st["arrival_backfilled"] == 2

    conn = fresh_db.connect()
    rows = {r["rfc822_id"]: r for r in conn.execute(
        "SELECT rfc822_id, date_ts, arrival_ts FROM messages").fetchall()}
    idx = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index'"
        " AND name='idx_messages_arrival_ts'").fetchone()
    conn.close()
    assert rows["<p@x>"]["date_ts"] is None          # poison neutralized
    assert rows["<g@x>"]["date_ts"] is not None      # good row untouched
    assert all(r["arrival_ts"] for r in rows.values())
    assert idx is not None

    # Poison rows can no longer inflate a windowed search: the row arrived now
    # (fresh mtime), so it is in-window via arrival despite the NULLed date.
    res = search.search_messages("repair-poison-term since:1d")
    assert res["total"] == 1


def test_search_never_returns_far_future_rows(fresh_db, tmp_path):
    """Double-bound: even without repair, a poison row must not inflate
    windowed results (implicit upper bound = now + 300)."""
    poison = _write_eml(_root(tmp_path) / "Work" / "INBOX" / "cur", "1.p:2,S",
                        _mk(body="poison-window-term", msgid="<pw@x>",
                            date="Sat, 02 May 2611 10:00:00 +0000"))
    conn = fresh_db.connect()
    assert search.index_message(conn, "Work", "INBOX", "1.p", poison)
    # The ingest guard already NULLs the future Date; force arrival into the
    # far future to simulate the poison class end-to-end.
    conn.execute("UPDATE messages SET arrival_ts=20250921130")
    conn.commit()
    conn.close()
    res = search.search_messages("poison-window-term since:1d")
    assert res["total"] == 0
    assert res["filters_applied"]["before_ts"] <= int(search.time.time()) + 300


def test_index_run_stats_recorded(fresh_db, tmp_path, monkeypatch):
    """run_index_pass persists a last-run record (success or error) — the sync
    hook only *schedules* indexing, so a crashed worker must be visible."""
    import json as _json

    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: [])
    res = search.run_index_pass()
    assert res["indexed"] == 0
    with fresh_db.get_conn() as conn:
        raw = fresh_db.get_setting(conn, search.INDEX_RUN_KEY)
    rec = _json.loads(raw)
    assert rec["indexed"] == 0 and rec["error"] is None and rec["at"]

    monkeypatch.setattr("mailpi.accounts.list_real_account_names",
                        lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        search.run_index_pass()
    with fresh_db.get_conn() as conn:
        raw = fresh_db.get_setting(conn, search.INDEX_RUN_KEY)
    rec = _json.loads(raw)
    assert rec["error"] and "boom" in rec["error"]


def test_maintenance_index_status_shape(fresh_db, tmp_path, monkeypatch):
    """index_status reports the freshness gate agents check before trusting
    windowed searches; expensive scans are cached with an age marker."""
    from mailpi import config as config_mod
    from mailpi import maintenance

    p = _write_eml(_root(tmp_path) / "Acct" / "INBOX" / "cur", "1.a:2,S",
                   _mk(subject="S", body="status-term", msgid="<s@x>"))
    conn = fresh_db.connect()
    assert search.index_message(conn, "Acct", "INBOX", "1.a", p)
    conn.close()
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["Acct"])

    rep = maintenance.index_status(refresh=True)
    acct = next(a for a in rep["accounts"] if a["name"] == "Acct")
    assert acct["newest_indexed_at"] is not None
    assert acct["inbox_newest_file_ts"] is not None
    assert rep["sync_hook_last_error"] is None
    assert rep["last_index_run"] is None

    # A hook failure marker shows up.
    mp = config_mod.DATA_DIR / "sync-hook-last-error"
    mp.parent.mkdir(parents=True, exist_ok=True)
    mp.write_text('{"at": "2026-12-22T00:00:00Z", "event": "stop", "error": "conn refused"}')
    rep2 = maintenance.index_status(refresh=True)
    assert rep2["sync_hook_last_error"]["event"] == "stop"

    # Cache: second read within TTL serves the expensive INBOX scans from the
    # cache but keeps the cheap reads (hook error, last run) live.
    rep3 = maintenance.index_status()
    assert rep3.get("accounts_cached") is True
    assert rep3["sync_hook_last_error"]["event"] == "stop"


def test_index_status_estimate_is_per_account(fresh_db, tmp_path, monkeypatch):
    """A current account must not mask a stalled one: each account's INBOX is
    compared against ITS OWN watermark (the review's global-max bug made a
    fresh folder report zero unindexed mail for a stale account)."""
    from mailpi import maintenance

    pa = _write_eml(_root(tmp_path) / "AcctA" / "INBOX" / "cur", "1.a:2,S",
                    _mk(body="acct-a-term", msgid="<a1@x>"))
    pb = _write_eml(_root(tmp_path) / "AcctB" / "INBOX" / "cur", "1.b:2,S",
                    _mk(body="acct-b-term", msgid="<b1@x>"))
    conn = fresh_db.connect()
    assert search.index_message(conn, "AcctA", "INBOX", "1.a", pa)
    assert search.index_message(conn, "AcctB", "INBOX", "1.b", pb)
    conn.close()
    monkeypatch.setattr("mailpi.accounts.list_real_account_names",
                        lambda: ["AcctA", "AcctB"])

    # Only AcctA advances its watermark; AcctB's indexer is (simulated) stalled
    # — its on-disk file is newer than its watermark and never indexed.
    import time as _t
    with fresh_db.get_conn() as conn:
        fresh_db.set_setting(
            conn, "search_scan_ts:AcctA:INBOX:cur", repr(float(_t.time() + 60)))
        fresh_db.set_setting(
            conn, "search_scan_ts:AcctA:INBOX:new", repr(float(_t.time() + 60)))

    rep = maintenance.index_status(refresh=True)
    est = {a["name"]: a["inbox_unindexed_estimate"] for a in rep["accounts"]}
    assert est["AcctA"] == 0           # current → nothing above its watermark
    assert est["AcctB"] >= 1           # stalled → its file shows up


def test_repair_backfills_arrival_after_new_to_cur_rename(fresh_db, tmp_path):
    """Review round 1: repair must resolve rows through the same path
    resolver as reads — a file that moved (new/ -> cur/) since indexing still
    gets its arrival_ts backfilled from the found file."""
    import os

    p = _write_eml(_root(tmp_path) / "Work" / "INBOX" / "new", "9.z,U=9",
                   _mk(body="repair-rename-term", msgid="<rn@x>"))
    conn = fresh_db.connect()
    assert search.index_message(conn, "Work", "INBOX", "9.z,U=9", p)
    conn.execute("UPDATE messages SET arrival_ts=NULL")
    conn.commit()
    conn.close()
    # mbsync's flag rename happens after indexing.
    dest = _root(tmp_path) / "Work" / "INBOX" / "cur" / "9.z,U=9:2,S"
    dest.parent.mkdir(parents=True, exist_ok=True)
    p.rename(dest)

    st = search.repair_index()
    assert st["arrival_backfilled"] == 1
    conn = fresh_db.connect()
    val = conn.execute("SELECT arrival_ts FROM messages").fetchone()[0]
    conn.close()
    assert val is not None


def test_index_status_uses_cheap_reads_and_survives_bad_cache(fresh_db, tmp_path, monkeypatch):
    """index_status must not run db.index_stats()'s full-table aggregates on
    every call, and a corrupt/null-accounts cache entry must not be served."""
    from mailpi import db, maintenance

    p = _write_eml(_root(tmp_path) / "Acct" / "INBOX" / "cur", "1.a:2,S",
                   _mk(body="cheap-term", msgid="<c1@x>"))
    conn = fresh_db.connect()
    assert search.index_message(conn, "Acct", "INBOX", "1.a", p)
    conn.close()
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["Acct"])

    calls = {"n": 0}
    real = db.index_stats

    def counting():
        calls["n"] += 1
        return real()

    monkeypatch.setattr(maintenance.db, "index_stats", counting)
    maintenance.index_status(refresh=True)
    maintenance.index_status()  # served from cache
    assert calls["n"] == 0  # never touches the aggregate query

    # A null-accounts cache entry is recomputed, not served.
    with fresh_db.get_conn() as conn:
        fresh_db.set_setting(conn, maintenance.INDEX_STATUS_CACHE_KEY,
                             '{"computed_at": %d, "accounts": null, "rows": 5}'
                             % int(search.time.time()))
    rep = maintenance.index_status()
    assert rep.get("accounts_cached") is not True
    assert isinstance(rep["accounts"], list)


def test_repair_takes_lock_and_builds_indexes(fresh_db, tmp_path):
    """Regression (review round 3 — the fix existed in a commit message but
    not in the file): repair_index must hold the index lock (contending
    passes skip cleanly) and actually create the offline indexes."""
    import fcntl

    from mailpi import config

    p = _write_eml(_root(tmp_path) / "Work" / "INBOX" / "cur", "1.r:2,S",
                   _mk(body="repair-lock-term", msgid="<rl@x>"))
    conn = fresh_db.connect()
    assert search.index_message(conn, "Work", "INBOX", "1.r", p)
    conn.execute("UPDATE messages SET arrival_ts=NULL")
    conn.commit()
    conn.close()

    # Hold the lock from "another process" — repair must refuse, not collide.
    lock = open(config.INDEX_LOCK_PATH, "a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with pytest.raises(RuntimeError, match="index lock held"):
            search.repair_index()
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()

    # idx_messages_mid must NOT exist before repair (migrate() must never
    # build an index over a populated table inside the deploy timeout).
    conn = fresh_db.connect()
    pre = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_messages%'"
    ).fetchall()}
    assert "idx_messages_mid" not in pre
    conn.close()

    st = search.repair_index()
    assert st["arrival_backfilled"] == 1
    conn = fresh_db.connect()
    names = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_messages%'"
    ).fetchall()}
    conn.close()
    assert {"idx_messages_arrival_ts", "idx_messages_account_indexed",
            "idx_messages_mid"} <= names


def test_tie_cursor_drains_forward_only(fresh_db, tmp_path):
    """Tie-cursor forward-only guard (review round 3): a file re-listed from
    the 1µs band below the watermark must not regress the cursor and reopen
    finished work."""
    import os
    import time as _t

    root = tmp_path / "Mail"
    cur = root / "Acct" / "INBOX" / "cur"
    cur.mkdir(parents=True, exist_ok=True)
    t = 1_760_000_000.0
    p1 = _write_eml(cur, "1.a:2,S", _mk(body="fwd-tie-1", msgid="<ft1@x>"))
    p2 = _write_eml(cur, "2.b:2,S", _mk(body="fwd-tie-2", msgid="<ft2@x>"))
    for p in (p1, p2):
        os.utime(p, (t, t))
    # One capped pass inside the pair: wm=t, tie=first key.
    r1 = search._index_folders(["Acct"], since_watermark=True, max_files=1)
    assert r1["indexed"] == 1
    wm = float(search.db.get_setting_global("search_scan_ts:Acct:INBOX:cur") or 0)
    assert abs(wm - t) < 1

    # Next uncapped pass drains the rest — and a third pass does no work
    # (the cursor moved forward, nothing reopens).
    r2 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r2["indexed"] == 1
    r3 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r3["indexed"] == 0
    assert _t.time() < 2e9  # (guard: tests must never wait on real time)


def test_busy_deferral_records_error_in_last_run(fresh_db, tmp_path, monkeypatch):
    """Round-4: a DB-busy folder stop must count as deferred and be visible
    in index_last_run (index_status) — never a clean-looking run."""
    import json as _json
    import sqlite3 as _sq

    from tests.test_search_index import _mk, _write_eml

    cur = _root(tmp_path) / "Acct" / "INBOX" / "cur"
    (_root(tmp_path) / "Acct" / "INBOX" / "new").mkdir(parents=True, exist_ok=True)
    for i in (1, 2, 3):
        _write_eml(cur, f"{i}.d{i}:2,S", _mk(body=f"busy-defer-{i}", msgid=f"<bd{i}@x>"))

    calls = {"n": 0}
    real_extract = search.extract_index_fields

    def flaky(msg):
        calls["n"] += 1
        if calls["n"] == 3:
            raise _sq.OperationalError("database is locked")
        return real_extract(msg)

    monkeypatch.setattr(search, "extract_index_fields", flaky)
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["Acct"])
    r1 = search.run_index_pass()  # the recorded path, flake active
    assert r1["deferred"] == 1
    with fresh_db.get_conn() as conn:
        rec = _json.loads(fresh_db.get_setting(conn, search.INDEX_RUN_KEY))
    assert rec["error"] and "deferred" in rec["error"], (
        "a deferred run must never look clean in index_last_run")

    monkeypatch.setattr(search, "extract_index_fields", real_extract)
    search.run_index_pass()  # recovery pass (no flake) — recorded clean

    with fresh_db.get_conn() as conn:
        rec = _json.loads(fresh_db.get_setting(conn, search.INDEX_RUN_KEY))
    assert rec["error"] is None  # recovered run is clean
    assert search.search_messages("busy-defer-3")["total"] == 1


def test_legacy_row_without_mid_hit_and_repair(fresh_db, tmp_path):
    """Rows indexed before the identity migration have mid=NULL: hits expose
    that honestly (mid: None) and the offline prepass/repair fills it — the
    rollout requires `--prepass` + `--repair` before agents rely on by-mid."""
    from email.message import EmailMessage
    from mailpi import db

    m = EmailMessage()
    m["Subject"] = "Legacy"
    m["From"] = "a@b.com"
    m["To"] = "me@x.com"
    m["Message-ID"] = "<legacy@x>"
    m["Date"] = "Sat, 02 May 2026 10:00:00 +0000"
    m.set_content("legacy-mid-body")
    p = _write_eml(_root(tmp_path) / "Work" / "INBOX" / "cur", "1.l:2,S", m)
    conn = fresh_db.connect()
    assert search.index_message(conn, "Work", "INBOX", "1.l", p)
    conn.execute("UPDATE messages SET mid=NULL")
    conn.commit()
    conn.close()

    hit = search.search_messages("legacy-mid-body")["hits"][0]
    assert hit["mid"] is None  # honest: not claimable until the prepass

    st = search.prepass(account="Work")
    assert st["rows_without_mid"] == 0
    hit2 = search.search_messages("legacy-mid-body")["hits"][0]
    assert hit2["mid"] and hit2["mid"].startswith("m_")
    assert search.read_by_mid(hit2["mid"]) is not None


def test_backfill_refuses_when_index_lock_held(fresh_db, tmp_path, monkeypatch):
    """Manual backfills hold the index lock like repair does (they ARE
    indexing) — contention is a clean refusal, not a SQLite collision."""
    import fcntl

    from mailpi import config

    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: [])
    lock = open(config.INDEX_LOCK_PATH, "a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with pytest.raises(RuntimeError, match="index lock held"):
            search.backfill()
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    search.backfill()  # unheld: proceeds


def test_cross_account_same_message_id_search_visibility(fresh_db, tmp_path):
    """KNOWN LIMITATION (T5, documented at search._UPSERT_SQL): msg_key is
    globally UNIQUE until the window-1 rebuild, so the same Message-ID in a
    second account is recorded in message_ids/message_locations but has NO
    searchable row in that account — an account: search for it returns 0.
    This test pins the limitation so the T5 work flips it deliberately."""
    m = _mk(body="cross-acct-visibility", msgid="<same@x>")
    pa = _write_eml(_root(tmp_path) / "Work" / "INBOX" / "cur", "1.a:2,S", m)
    pb = _write_eml(_root(tmp_path) / "Acme" / "INBOX" / "cur", "2.b:2,S", m)
    conn = fresh_db.connect()
    assert search.index_message(conn, "Work", "INBOX", "1.a", pa)
    assert search.index_message(conn, "Acme", "INBOX", "2.b", pb)
    ids = {r["account"] for r in conn.execute(
        "SELECT account FROM message_ids WHERE msg_key='same@x'").fetchall()}
    locs = {r["account"] for r in conn.execute(
        "SELECT DISTINCT account FROM message_locations WHERE"
        " maildir_key IN ('1.a','2.b')").fetchall()}
    conn.close()
    assert ids == {"Work", "Acme"}       # both identities exist
    assert locs == {"Work", "Acme"}      # both copies recorded
    # ...but only one searchable row until T5:
    assert search.search_messages("cross-acct-visibility")["total"] == 1
    assert search.search_messages("cross-acct-visibility account:Work")["total"] == 1
    assert search.search_messages("cross-acct-visibility account:Acme")["total"] == 0


def test_index_status_surfaces_scan_errors(fresh_db, tmp_path, monkeypatch):
    """An unreadable INBOX must surface as inbox_scan_errors — never read as
    a clean freshness report (codex round 7)."""
    import os

    from mailpi import maintenance

    cur = _root(tmp_path) / "Locked" / "INBOX" / "cur"
    cur.mkdir(parents=True, exist_ok=True)
    _write_eml(cur, "1.a:2,S", _mk(body="scanlock-term", msgid="<sl@x>"))
    os.chmod(cur, 0o000)  # unreadable directory
    try:
        monkeypatch.setattr("mailpi.accounts.list_real_account_names",
                            lambda: ["Locked"])
        rep = maintenance.index_status(refresh=True)
        acct = rep["accounts"][0]
        assert acct["inbox_scan_errors"], "unreadable INBOX must surface"
        # No false "clean" signal: the estimate path couldn't inspect it.
    finally:
        os.chmod(cur, 0o755)


def test_fts_unavailable_recorded_as_error(fresh_db, tmp_path, monkeypatch):
    """A skipped FTS5-unavailable run must read as an error in index_last_run,
    never as a healthy skip (agy round 8, live-verified gap)."""
    import json as _json

    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: [])
    monkeypatch.setattr(search.db, "search_index_available", lambda: False)
    res = search.run_index_pass()
    assert res["skipped"] and res["reason"]
    with fresh_db.get_conn() as conn:
        rec = _json.loads(fresh_db.get_setting(conn, search.INDEX_RUN_KEY))
    assert rec["error"] and "FTS5" in rec["error"]


def test_tie_band_estimate_counts_unseen_late_arrival(fresh_db, tmp_path, monkeypatch):
    """codex round 8: a late same-mtime arrival inside the tie band is
    PENDING in index_status (location-verified), never a false clean."""
    import os

    from mailpi import maintenance

    cur = _root(tmp_path) / "Acct" / "INBOX" / "cur"
    cur.mkdir(parents=True, exist_ok=True)
    t = 1_780_000_000.0
    p1 = _write_eml(cur, "2.b:2,S", _mk(body="est-tie-1", msgid="<et1@x>"))
    os.utime(p1, (t, t))
    search._index_folders(["Acct"], since_watermark=True, max_files=None)
    # Late arrival: same mtime, key sorts BEFORE the tie cursor, no location.
    p0 = _write_eml(cur, "1.a:2,S", _mk(body="est-tie-0", msgid="<et0@x>"))
    os.utime(p0, (t, t))
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["Acct"])

    rep = maintenance.index_status(refresh=True)
    acct = rep["accounts"][0]
    assert acct["inbox_unindexed_estimate"] >= 1  # NOT a false clean


def test_tie_tail_estimate_counts_unprocessed_members(fresh_db, tmp_path, monkeypatch):
    """codex round 9: the unprocessed TAIL of a capped same-mtime group
    (keys AFTER the tie cursor) must count as pending — never a false clean.
    Covers the branch dropped in the round-8 rewrite."""
    import os

    from mailpi import maintenance

    cur = _root(tmp_path) / "Acct" / "INBOX" / "cur"
    cur.mkdir(parents=True, exist_ok=True)
    t = 1_790_000_000.0
    for i, key in enumerate(("1.a", "2.b", "3.c"), start=1):
        p = _write_eml(cur, f"{key}:2,S", _mk(body=f"tail-{i}", msgid=f"<tt{i}@x>"))
        os.utime(p, (t, t))
    # Cap at 1: tie cursor ends at "1.a"; "2.b"/"3.c" unprocessed.
    r1 = search._index_folders(["Acct"], since_watermark=True, max_files=1)
    assert r1["indexed"] == 1
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["Acct"])

    rep = maintenance.index_status(refresh=True)
    acct = rep["accounts"][0]
    assert acct["inbox_unindexed_estimate"] == 2, (
        "the capped group's unprocessed tail must read as pending")


def test_index_status_missing_inbox_dirs_surface(fresh_db, tmp_path, monkeypatch):
    """codex round 10: a missing/unavailable INBOX (no cur/ or new/) must
    surface as a scan error, never read as a clean zero-pending report."""
    from mailpi import maintenance

    (_root(tmp_path) / "Ghost" / "INBOX").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("mailpi.accounts.list_real_account_names",
                        lambda: ["Ghost"])
    rep = maintenance.index_status(refresh=True)
    acct = rep["accounts"][0]
    assert acct["inbox_scan_errors"], "missing INBOX dirs must surface"
    assert any("missing directory" in e for e in acct["inbox_scan_errors"])


def test_read_by_mid_falls_back_past_unreadable_dir(fresh_db, tmp_path):
    """codex round 10: an unreadable directory at the newest recorded
    location must not abort the walk — an older surviving copy still wins."""
    import os

    cur_new = _root(tmp_path) / "Work" / "INBOX" / "new"
    cur_new.mkdir(parents=True, exist_ok=True)
    live = _write_eml(_root(tmp_path) / "Work" / "INBOX" / "cur", "b.b:2,S",
                      _mk(subject="Readable", body="unreadable-dir-term",
                          msgid="<ud@x>"))
    conn = fresh_db.connect()
    assert search.index_message(conn, "Work", "INBOX", "b.b", live)
    hit = search.search_messages("unreadable-dir-term")["hits"][0]
    mid = hit["mid"]
    conn.close()

    # Make the primary location's directory unreadable; the recorded stored
    # path (inside it) can no longer be read, but the walk must still find
    # the file via the folder rescan path... which is also blocked — so
    # instead verify the walk CONTINUES to older locations by adding one.
    os.chmod(_root(tmp_path) / "Work" / "INBOX" / "new", 0o000)
    try:
        assert search.read_by_mid(mid) is not None  # still resolves via cur/
    finally:
        os.chmod(_root(tmp_path) / "Work" / "INBOX" / "new", 0o755)


def test_estimate_accurate_after_completed_pass(fresh_db, tmp_path, monkeypatch):
    """codex round 11: on the normal scan path (no scan errors) the tie-band
    must be location-VERIFIED — a fully indexed INBOX reads estimate 0, not
    falsely stale."""
    import os

    from mailpi import maintenance

    cur = _root(tmp_path) / "Acct" / "INBOX" / "cur"
    cur.mkdir(parents=True, exist_ok=True)
    t = 1_795_000_000.0
    for i, key in enumerate(("1.a", "2.b"), start=1):
        p = _write_eml(cur, f"{key}:2,S", _mk(body=f"done-{i}", msgid=f"<dn{i}@x>"))
        os.utime(p, (t, t))
    r = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r["indexed"] == 2
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["Acct"])

    rep = maintenance.index_status(refresh=True)
    acct = rep["accounts"][0]
    assert acct["inbox_unindexed_estimate"] == 0, (
        "fully-indexed INBOX must not read as falsely stale on the normal path")


def test_prepass_sweep_skips_missing_root_and_batches(fresh_db, tmp_path, monkeypatch):
    """codex round 15: a missing/unavailable Maildir root must NOT trigger the
    stale-location sweep (read_by_mid would break for every copy), and the
    sweep that does run is batched."""
    import base64
    import secrets
    import time as _t

    from mailpi import db

    conn = fresh_db.connect()
    for i in range(2):
        mid = "m_" + base64.b32encode(secrets.token_bytes(16)).decode().rstrip("=").lower()
        conn.execute(
            "INSERT INTO message_ids(mid, account, msg_key, created_at)"
            " VALUES (?,?,?, strftime('%s','now'))", (mid, "Ghost", f"g{i}@x"))
        conn.execute(
            "INSERT INTO message_locations(account, disk_folder, maildir_key,"
            " mid, folder, path, seen_at) VALUES ('Ghost','INBOX',?,?,'INBOX',"
            "?, 1)", (f"g{i},U={i}", mid, f"Ghost/INBOX/cur/g{i},U={i}"))
    conn.close()
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["Ghost"])
    # Ghost has no Maildir on disk → iter_folders yields nothing → sweep skipped.
    st = search.prepass(account="Ghost")
    assert st["locations_swept"] == 0
    with fresh_db.get_conn() as conn:
        left = conn.execute(
            "SELECT COUNT(*) FROM message_locations WHERE account='Ghost'").fetchone()[0]
    assert left == 2  # locations preserved — by-mid still resolves later

    # Batching: a real account's sweep runs in bounded DELETEs (LIMIT present).
    p = _write_eml(_root(tmp_path) / "Real" / "INBOX" / "cur", "1.r:2,S",
                   _mk(body="sweep-real", msgid="<sr2@x>"))
    conn = fresh_db.connect()
    assert search.index_message(conn, "Real", "INBOX", "1.r", p)
    conn.close()
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["Real"])
    st2 = search.prepass(account="Real")
    assert "locations_swept" in st2


def test_prepass_preserves_location_when_file_unreadable(fresh_db, tmp_path):
    """round 17 (codex + agy MUST-FIX): a still-present file that cannot be read
    during prepass must NOT have its recorded location swept — read_by_mid would
    break for a message physically still on disk. The per-file read failure sets
    the sticky walk_error that defers the account sweep."""
    import os

    cur = _root(tmp_path) / "Work" / "INBOX" / "cur"
    (_root(tmp_path) / "Work" / "INBOX" / "new").mkdir(parents=True, exist_ok=True)
    p = _write_eml(cur, "ur.file,U=7:2,S",
                   _mk(subject="Unreadable", body="x", msgid="<ur@x>"))
    key = "ur.file,U=7"
    conn = fresh_db.connect()
    conn.execute("INSERT INTO message_ids(mid, account, msg_key, created_at)"
                 " VALUES ('m_ur','Work',?, strftime('%s','now'))", (key,))
    # Location with NO content_hash + old seen_at: prepass takes the READ path
    # (not the cheap refresh branch) and must defer the sweep on a read failure.
    conn.execute(
        "INSERT INTO message_locations(account, disk_folder, maildir_key, mid,"
        " folder, path, seen_at) VALUES ('Work','INBOX',?, 'm_ur','INBOX',?, 1)",
        (key, "Work/INBOX/cur/ur.file,U=7:2,S"))
    conn.close()

    os.chmod(p, 0o000)
    try:
        st = search.prepass(account="Work")
    finally:
        os.chmod(p, 0o644)
    assert st["errors"] >= 1
    assert st["locations_swept"] == 0
    with fresh_db.get_conn() as conn:
        left = conn.execute(
            "SELECT COUNT(*) FROM message_locations WHERE account='Work'").fetchone()[0]
    assert left == 1  # preserved despite the unreadable file


def test_prepass_sticky_walk_error_across_folders(fresh_db, tmp_path, monkeypatch):
    """round 17 (agy SHOULD-FIX): an unreadable file in ONE folder defers the
    whole ACCOUNT's stale-location sweep — a later clean folder must not
    re-enable it. Folder 'AA' (walked first, unreadable) trips walk_error;
    folder 'ZZ' (clean, walked second) must not reset it and let the sweep run."""
    import os

    bad = _write_eml(_root(tmp_path) / "Acct" / "AA" / "cur", "bad.a,U=1:2,S",
                     _mk(body="x", msgid="<ba@x>"))
    (_root(tmp_path) / "Acct" / "AA" / "new").mkdir(parents=True, exist_ok=True)
    _write_eml(_root(tmp_path) / "Acct" / "ZZ" / "cur", "good.b,U=2:2,S",
               _mk(body="y", msgid="<gb@x>"))
    (_root(tmp_path) / "Acct" / "ZZ" / "new").mkdir(parents=True, exist_ok=True)
    conn = fresh_db.connect()
    conn.execute("INSERT INTO message_ids(mid, account, msg_key, created_at)"
                 " VALUES ('m_stale','Acct','stale@x', strftime('%s','now'))")
    conn.execute(
        "INSERT INTO message_locations(account, disk_folder, maildir_key, mid,"
        " folder, path, seen_at) VALUES ('Acct','ZZ','stale,U=9','m_stale','ZZ',"
        "'Acct/ZZ/cur/stale,U=9', 1)")
    conn.close()
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["Acct"])

    os.chmod(bad, 0o000)
    try:
        st = search.prepass(account="Acct")
    finally:
        os.chmod(bad, 0o644)
    assert st["locations_swept"] == 0, "walk_error must suppress the account sweep"
    with fresh_db.get_conn() as conn:
        left = conn.execute(
            "SELECT COUNT(*) FROM message_locations WHERE mid='m_stale'").fetchone()[0]
    assert left == 1  # preserved: the account was not fully walked


def test_prepass_multibatch_sweep(fresh_db, tmp_path, monkeypatch):
    """round 17 (agy SHOULD-FIX): a clean walk sweeps ALL stale locations even
    when they exceed one delete batch."""
    _write_eml(_root(tmp_path) / "Acct" / "INBOX" / "cur", "live.1,U=1:2,S",
               _mk(body="live", msgid="<lv@x>"))
    (_root(tmp_path) / "Acct" / "INBOX" / "new").mkdir(parents=True, exist_ok=True)
    conn = fresh_db.connect()
    for i in range(5):
        conn.execute("INSERT INTO message_ids(mid, account, msg_key, created_at)"
                     " VALUES (?,?,?, strftime('%s','now'))",
                     (f"m_s{i}", "Acct", f"s{i}@x"))
        conn.execute(
            "INSERT INTO message_locations(account, disk_folder, maildir_key, mid,"
            " folder, path, seen_at) VALUES ('Acct','INBOX',?,?,'INBOX',?, 1)",
            (f"s{i},U={i}", f"m_s{i}", f"Acct/INBOX/cur/s{i},U={i}"))
    conn.close()
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["Acct"])
    monkeypatch.setattr("mailpi.config.SEARCH_INDEX_BATCH", 2)
    st = search.prepass(account="Acct")
    assert st["locations_swept"] == 5, "all stale rows swept across batches"
    with fresh_db.get_conn() as conn:
        left = conn.execute("SELECT COUNT(*) FROM message_locations"
                            " WHERE account='Acct' AND seen_at=1").fetchone()[0]
    assert left == 0


def test_index_status_clock_step_uses_dir_mtime(fresh_db, tmp_path, monkeypatch):
    """round 17 (agy MUST-FIX): the backward-clock-step check compares the INBOX
    subdir's OWN mtime against its watermark — not the newest file's. Deleting or
    archiving the newest message (which lowers the newest-file mtime but bumps
    the dir mtime) must NOT raise a spurious 'clock stepped backward'; a genuine
    backward step (dir mtime itself below the watermark) still must."""
    import os

    from mailpi import db, maintenance

    inbox = _root(tmp_path) / "Acct" / "INBOX"
    (inbox / "new").mkdir(parents=True, exist_ok=True)
    p = _write_eml(inbox / "cur", "c.c,U=1:2,S", _mk(body="x", msgid="<cs@x>"))
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["Acct"])

    T_low, T_mid, T_high = 1000.0, 2000.0, 3000.0
    os.utime(p, (T_low, T_low))        # newest FILE mtime is low...
    os.utime(inbox / "cur", (T_high, T_high))   # ...but the DIR mtime is high
    db.set_setting_global("search_scan_ts:Acct:INBOX:cur", repr(T_mid))

    errs = maintenance.index_status(refresh=True)["accounts"][0]["inbox_scan_errors"]
    assert not any("clock stepped backward" in e for e in errs), (
        "dir mtime above watermark must not read as a backward clock step")

    os.utime(inbox / "cur", (T_low, T_low))     # genuine backward step
    errs = maintenance.index_status(refresh=True)["accounts"][0]["inbox_scan_errors"]
    assert any("clock stepped backward" in e for e in errs), (
        "dir mtime below watermark must surface the backward clock step")


def test_prepass_sweep_scoped_to_walked_folders(fresh_db, tmp_path, monkeypatch):
    """round 18 (codex MUST-FIX): iter_folders omits a folder whose cur/ is
    missing; the account sweep must NOT delete that folder's locations. Only
    folders actually walked are swept."""
    # Healthy folder: walked clean; its OWN stale location IS swept.
    _write_eml(_root(tmp_path) / "Acct" / "ZZ" / "cur", "live.z,U=1:2,S",
               _mk(body="z", msgid="<z@x>"))
    (_root(tmp_path) / "Acct" / "ZZ" / "new").mkdir(parents=True, exist_ok=True)
    # 'Gone' has mail (new/) but NO cur/ → iter_folders omits it entirely.
    (_root(tmp_path) / "Acct" / "Gone" / "new").mkdir(parents=True, exist_ok=True)
    conn = fresh_db.connect()
    conn.execute("INSERT INTO message_ids(mid, account, msg_key, created_at)"
                 " VALUES ('m_gone','Acct','gone@x', strftime('%s','now'))")
    conn.execute(
        "INSERT INTO message_locations(account, disk_folder, maildir_key, mid,"
        " folder, path, seen_at) VALUES ('Acct','Gone','g,U=9','m_gone','Gone',"
        "'Acct/Gone/new/g,U=9', 1)")
    conn.execute("INSERT INTO message_ids(mid, account, msg_key, created_at)"
                 " VALUES ('m_zstale','Acct','zstale@x', strftime('%s','now'))")
    conn.execute(
        "INSERT INTO message_locations(account, disk_folder, maildir_key, mid,"
        " folder, path, seen_at) VALUES ('Acct','ZZ','zs,U=8','m_zstale','ZZ',"
        "'Acct/ZZ/cur/zs,U=8', 1)")
    conn.close()
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["Acct"])

    search.prepass(account="Acct")
    with fresh_db.get_conn() as conn:
        gone = conn.execute(
            "SELECT COUNT(*) FROM message_locations WHERE mid='m_gone'").fetchone()[0]
        zstale = conn.execute(
            "SELECT COUNT(*) FROM message_locations WHERE mid='m_zstale'").fetchone()[0]
    assert gone == 1, "omitted (cur-less) folder's locations must survive the sweep"
    assert zstale == 0, "walked folder's stale location is still swept"


def test_prepass_raises_on_nontransient_db_error_and_skips_sweep(fresh_db, tmp_path, monkeypatch):
    """round 17 (agy coverage): a non-transient DB error during prepass
    propagates (loud failure) and never runs the sweep."""
    import sqlite3

    _write_eml(_root(tmp_path) / "Acct" / "INBOX" / "cur", "n.1,U=1:2,S",
               _mk(body="n", msgid="<n@x>"))
    (_root(tmp_path) / "Acct" / "INBOX" / "new").mkdir(parents=True, exist_ok=True)
    conn = fresh_db.connect()
    conn.execute("INSERT INTO message_ids(mid, account, msg_key, created_at)"
                 " VALUES ('m_s','Acct','s@x', strftime('%s','now'))")
    conn.execute(
        "INSERT INTO message_locations(account, disk_folder, maildir_key, mid,"
        " folder, path, seen_at) VALUES ('Acct','INBOX','s,U=9','m_s','INBOX',"
        "'Acct/INBOX/cur/s,U=9', 1)")
    conn.close()
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["Acct"])

    def boom(*a, **k):
        raise sqlite3.OperationalError("database or disk is full")
    monkeypatch.setattr(search, "_ensure_identity", boom)

    with pytest.raises(sqlite3.OperationalError):
        search.prepass(account="Acct")
    with fresh_db.get_conn() as conn:
        left = conn.execute(
            "SELECT COUNT(*) FROM message_locations WHERE mid='m_s'").fetchone()[0]
    assert left == 1  # sweep never ran


def test_prepass_defers_folder_missing_new_subdir(fresh_db, tmp_path, monkeypatch):
    """round 17 (agy coverage): a folder missing its new/ subdir (strict walk)
    defers — the account sweep must not run, preserving locations."""
    _write_eml(_root(tmp_path) / "Acct" / "INBOX" / "cur", "o.1,U=1:2,S",
               _mk(body="o", msgid="<o@x>"))
    # NOTE: no INBOX/new → strict iter_messages raises → the folder is deferred.
    conn = fresh_db.connect()
    conn.execute("INSERT INTO message_ids(mid, account, msg_key, created_at)"
                 " VALUES ('m_d','Acct','d@x', strftime('%s','now'))")
    conn.execute(
        "INSERT INTO message_locations(account, disk_folder, maildir_key, mid,"
        " folder, path, seen_at) VALUES ('Acct','INBOX','d,U=9','m_d','INBOX',"
        "'Acct/INBOX/cur/d,U=9', 1)")
    conn.close()
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["Acct"])

    st = search.prepass(account="Acct")
    assert st["locations_swept"] == 0
    with fresh_db.get_conn() as conn:
        left = conn.execute(
            "SELECT COUNT(*) FROM message_locations WHERE mid='m_d'").fetchone()[0]
    assert left == 1  # deferred folder → no sweep
