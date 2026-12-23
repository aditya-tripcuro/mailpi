"""Indexing + extraction + dedup + end-to-end search tests."""
from email.message import EmailMessage

import pytest

from mailpi import search


def _write_eml(dir_path, name, msg: EmailMessage) -> "object":
    dir_path.mkdir(parents=True, exist_ok=True)
    p = dir_path / name
    p.write_bytes(msg.as_bytes())
    return p


def _mk(subject="Hi", frm="Amazon <a@amazon.com>", to="me@x.com",
        body="hello world", msgid="<m1@x>", date="Sat, 02 May 2026 10:00:00 +0000",
        html=None, cc=None):
    m = EmailMessage()
    m["Subject"] = subject
    m["From"] = frm
    m["To"] = to
    if cc:
        m["Cc"] = cc
    if msgid:
        m["Message-ID"] = msgid
    m["Date"] = date
    m.set_content(body)
    if html:
        m.add_alternative(html, subtype="html")
    return m


def test_extract_fields_basic():
    fields = search.extract_index_fields(_mk(subject="Your invoice", body="payment receipt"))
    assert fields["subject"] == "Your invoice"
    assert "amazon" in fields["from_text"].lower()
    assert "payment receipt" in fields["body"]
    assert fields["date_ts"] and fields["date_ts"] > 0
    assert fields["rfc822_id"] == "<m1@x>"


def test_implausible_future_date_is_rejected():
    # A spam/malformed Date far in the future must not set date_ts (it would
    # otherwise pollute date sort/filter and the freshness signal).
    fields = search.extract_index_fields(
        _mk(date="Wed, 23 Sep 2611 15:52:10 +0000")
    )
    assert fields["date_ts"] is None
    assert fields["date_iso"] is None


def test_normal_date_still_parsed():
    fields = search.extract_index_fields(_mk(date="Sat, 02 May 2026 10:00:00 +0000"))
    assert fields["date_ts"] and fields["date_ts"] > 0


def test_extract_includes_cc_in_to_text():
    fields = search.extract_index_fields(_mk(to="a@x.com", cc="boss@x.com"))
    assert "a@x.com" in fields["to_text"]
    assert "boss@x.com" in fields["to_text"]


def test_html_only_body_is_stripped_to_text(tmp_path):
    m = EmailMessage()
    m["Subject"] = "HTML mail"
    m["From"] = "x@y.com"
    m["Message-ID"] = "<h1@x>"
    m["Date"] = "Sat, 02 May 2026 10:00:00 +0000"
    # HTML-only: no plain part
    m.set_content("<p>Big <b>refund</b> &amp; discount</p>", subtype="html")
    fields = search.extract_index_fields(m)
    assert "refund" in fields["body"]
    assert "<b>" not in fields["body"]  # tags stripped
    assert "&amp;" not in fields["body"]  # entities unescaped


def test_body_is_capped(monkeypatch):
    monkeypatch.setattr(search.config, "SEARCH_BODY_MAX_CHARS", 50)
    fields = search.extract_index_fields(_mk(body="x" * 1000))
    assert len(fields["body"]) <= 50


def test_index_and_search_roundtrip(fresh_db, tmp_path):
    p = _write_eml(tmp_path / "INBOX" / "cur", "1690000000.abc:2,S",
                   _mk(subject="Your invoice", body="Please pay the flight booking now"))
    conn = fresh_db.connect()
    assert search.index_message(conn, "Work", "INBOX", "1690000000.abc", p)
    conn.close()

    res = search.search_messages("flight booking")
    assert res["total"] == 1
    hit = res["hits"][0]
    assert hit["account"] == "Work"
    assert hit["subject"] == "Your invoice"
    assert "<mark>" in hit["snippet"]


def test_dedup_same_message_id_across_folders(fresh_db, tmp_path):
    """Same Gmail message in a label folder AND [Gmail]/All Mail → one row."""
    msg = _mk(subject="Shared", body="unique-token-xyz", msgid="<dup@x>")
    p1 = _write_eml(tmp_path / "INBOX" / "cur", "111.a:2,S", msg)
    p2 = _write_eml(tmp_path / "[Gmail].All Mail" / "cur", "222.b:2,S", msg)
    conn = fresh_db.connect()
    search.index_message(conn, "Work", "INBOX", "111.a", p1)
    search.index_message(conn, "Work", "[Gmail].All Mail", "222.b", p2)
    conn.close()

    res = search.search_messages("unique-token-xyz")
    assert res["total"] == 1  # collapsed by Message-ID


def test_missing_message_id_falls_back_to_maildir_key(fresh_db, tmp_path):
    m1 = _mk(subject="A", body="alpha-token", msgid=None)
    m2 = _mk(subject="B", body="alpha-token", msgid=None)
    p1 = _write_eml(tmp_path / "INBOX" / "cur", "k1.a:2,S", m1)
    p2 = _write_eml(tmp_path / "INBOX" / "cur", "k2.b:2,S", m2)
    conn = fresh_db.connect()
    search.index_message(conn, "Work", "INBOX", "k1.a", p1)
    search.index_message(conn, "Work", "INBOX", "k2.b", p2)
    conn.close()
    # No Message-ID → keyed by distinct maildir keys → two separate rows.
    res = search.search_messages("alpha-token")
    assert res["total"] == 2


def test_account_filter_applied(fresh_db, tmp_path):
    p = _write_eml(tmp_path / "INBOX" / "cur", "1.a:2,S", _mk(body="scoped-term", msgid="<s@x>"))
    conn = fresh_db.connect()
    search.index_message(conn, "Work", "INBOX", "1.a", p)
    conn.close()
    assert search.search_messages("scoped-term", account="Work")["total"] == 1
    assert search.search_messages("scoped-term", account="Acme")["total"] == 0


def test_date_filter_applied(fresh_db, tmp_path):
    """Window bounds compare arrival_ts first and fall back to date_ts for
    legacy rows (indexed before arrival_ts existed)."""
    old = _mk(body="datefilter-term", msgid="<o@x>", date="Wed, 01 Jan 2025 10:00:00 +0000")
    p = _write_eml(tmp_path / "INBOX" / "cur", "1.a:2,S", old)
    conn = fresh_db.connect()
    search.index_message(conn, "Work", "INBOX", "1.a", p)
    conn.close()
    # Freshly indexed → arrival_ts = file mtime = now → inside a 2026 window.
    assert search.search_messages("datefilter-term", after="2026-01-01")["total"] == 1
    # Simulate a legacy row (pre-arrival_ts index): bounds fall back to date_ts
    # (2025 Date header) → excluded from a 2026 window, included in 2025.
    conn = fresh_db.connect()
    conn.execute("UPDATE messages SET arrival_ts = NULL")
    conn.commit()
    conn.close()
    assert search.search_messages("datefilter-term", after="2026-01-01")["total"] == 0
    assert search.search_messages("datefilter-term", before="2026-01-01")["total"] == 1


def test_arrival_window_uses_file_mtime_not_date_header(fresh_db, tmp_path):
    """The mbsync boundary case (SKILL.md 2026-10-18): a message whose RFC
    Date: is outside the window but which *arrived* inside it must be found
    by an arrival-based window — and the reverse must be excluded."""
    import os

    now = int(search.time.time())
    # Date header says 2024; file mtime is now → arrived now.
    m_old_date = _mk(body="boundary-term", msgid="<b1@x>",
                     date="Wed, 01 Jan 2024 10:00:00 +0000")
    p = _write_eml(tmp_path / "INBOX" / "cur", "1.a:2,S", m_old_date)
    os.utime(p, (now, now))
    # Date header says now; file mtime backdated to 2024 (imported old mail).
    m_new_date = _mk(body="boundary-term", msgid="<b2@x>",
                     date=search.time.strftime("%a, %d %b %Y %H:%M:%S +0000",
                                               search.time.gmtime(now)))
    p2 = _write_eml(tmp_path / "INBOX" / "cur", "2.a:2,S", m_new_date)
    os.utime(p2, (1_700_000_000, 1_700_000_000))

    conn = fresh_db.connect()
    assert search.index_message(conn, "Work", "INBOX", "1.a", p)
    assert search.index_message(conn, "Work", "INBOX", "2.a", p2)
    rows = {r["rfc822_id"]: r["arrival_ts"] for r in conn.execute(
        "SELECT rfc822_id, arrival_ts FROM messages").fetchall()}
    conn.close()
    assert rows["<b1@x>"] and abs(rows["<b1@x>"] - now) < 5
    assert rows["<b2@x>"] == 1_700_000_000

    res = search.search_messages("boundary-term since:1h")
    assert res["filters_applied"]["basis"] == "arrival_ts_else_date_ts"
    assert res["total"] == 1  # only b1 arrived inside the window
    mids = {h["rfc822_id"] for h in res["hits"]}
    assert mids == {"<b1@x>"}


def test_filter_only_query_lists_newest_first(fresh_db, tmp_path):
    for i, d in enumerate(["Wed, 01 Jan 2025 10:00:00 +0000",
                           "Fri, 02 May 2026 10:00:00 +0000"]):
        m = _mk(subject=f"msg{i}", body=f"b{i}", msgid=f"<n{i}@x>", date=d)
        p = _write_eml(tmp_path / "INBOX" / "cur", f"{i}.a:2,S", m)
        conn = fresh_db.connect()
        search.index_message(conn, "Work", "INBOX", f"{i}.a", p)
        conn.close()
    # Query has only a filter, no free text → meta listing, newest first.
    res = search.search_messages("account:Work")
    assert res["total"] == 2
    assert res["hits"][0]["subject"] == "msg1"  # the 2026 message


def test_incremental_watermark_skips_unchanged(fresh_db, tmp_path, monkeypatch):
    """The incremental driver only re-reads files newer than the folder
    watermark, so a second pass over unchanged mail indexes nothing new."""
    import os

    root = tmp_path / "Mail"
    monkeypatch.setattr(search.maildir, "MAILDIR_ROOT", root)
    inbox_cur = root / "Acct" / "INBOX" / "cur"
    p1 = _write_eml(inbox_cur, "1.a:2,S", _mk(subject="one", body="term-one", msgid="<i1@x>"))
    os.utime(p1, (1_700_000_000, 1_700_000_000))

    r1 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r1["indexed"] == 1

    # Second pass: nothing newer than the watermark → no work.
    r2 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r2["indexed"] == 0

    # A newly-delivered message (newer mtime) IS picked up.
    p2 = _write_eml(inbox_cur, "2.b:2,S", _mk(subject="two", body="term-two", msgid="<i2@x>"))
    os.utime(p2, (1_800_000_000, 1_800_000_000))
    r3 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r3["indexed"] == 1
    assert search.search_messages("term-two")["total"] == 1


def test_capped_run_does_not_skip_unprocessed_files(fresh_db, tmp_path, monkeypatch):
    """A max_files-capped incremental run that stops mid-folder must not
    advance the watermark past files it never processed — follow-up runs have
    to pick up the remainder (regression: the watermark used to jump to the
    max mtime seen in arbitrary iterdir() order, permanently skipping every
    older-mtime file left in the batch)."""
    import os

    root = tmp_path / "Mail"
    monkeypatch.setattr(search.maildir, "MAILDIR_ROOT", root)
    inbox_cur = root / "Acct" / "INBOX" / "cur"
    n = 7
    for i in range(n):
        p = _write_eml(inbox_cur, f"{i}.a:2,S",
                       _mk(subject=f"m{i}", body=f"capterm-{i}", msgid=f"<cap{i}@x>"))
        os.utime(p, (1_700_000_000 + i, 1_700_000_000 + i))

    # Three capped runs of 3: every message must end up indexed exactly once.
    total = 0
    for _ in range(3):
        total += search._index_folders(
            ["Acct"], since_watermark=True, max_files=3)["indexed"]
    assert total == n
    for i in range(n):
        assert search.search_messages(f"capterm-{i}")["total"] == 1, f"m{i} missing"

    # And the watermark is fully caught up: a further run does nothing.
    r = search._index_folders(["Acct"], since_watermark=True, max_files=3)
    assert r["indexed"] == 0


def test_capped_run_mtime_ties_at_boundary_not_lost(fresh_db, tmp_path, monkeypatch):
    """If the cap cuts between two files sharing one mtime, the unprocessed
    twin must stay above the watermark and be indexed by the next run."""
    import os

    root = tmp_path / "Mail"
    monkeypatch.setattr(search.maildir, "MAILDIR_ROOT", root)
    inbox_cur = root / "Acct" / "INBOX" / "cur"
    for i in range(4):
        p = _write_eml(inbox_cur, f"{i}.a:2,S",
                       _mk(subject=f"t{i}", body=f"tieterm-{i}", msgid=f"<tie{i}@x>"))
        # files 1 and 2 share an mtime; a cap of 2 cuts between them
        mt = 1_700_000_000 + min(i, 2)
        os.utime(p, (mt, mt))

    total = 0
    for _ in range(4):
        total += search._index_folders(
            ["Acct"], since_watermark=True, max_files=2)["indexed"]
    assert total >= 4  # ties may be re-upserted, but nothing may be lost
    for i in range(4):
        assert search.search_messages(f"tieterm-{i}")["total"] == 1, f"t{i} missing"


def test_reindex_same_key_updates_not_duplicates(fresh_db, tmp_path):
    p = _write_eml(tmp_path / "INBOX" / "cur", "1.a:2,S",
                   _mk(subject="v1", body="body-token", msgid="<r@x>"))
    conn = fresh_db.connect()
    search.index_message(conn, "Work", "INBOX", "1.a", p)
    # rewrite with new subject, same Message-ID, reindex
    p.write_bytes(_mk(subject="v2", body="body-token", msgid="<r@x>").as_bytes())
    search.index_message(conn, "Work", "INBOX", "1.a", p)
    conn.close()
    res = search.search_messages("body-token")
    assert res["total"] == 1
    assert res["hits"][0]["subject"] == "v2"


def test_db_busy_mid_folder_defers_instead_of_skipping(fresh_db, tmp_path, monkeypatch):
    """A transient 'database is locked' while indexing must not advance the
    watermark past the failed file (regression: after a post-sync write burst,
    locked messages were logged, skipped, and never indexed)."""
    import os
    import sqlite3

    root = tmp_path / "Mail"
    monkeypatch.setattr(search.maildir, "MAILDIR_ROOT", root)
    inbox_cur = root / "Acct" / "INBOX" / "cur"
    for i in range(5):
        p = _write_eml(inbox_cur, f"{i}.a:2,S",
                       _mk(subject=f"b{i}", body=f"busyterm-{i}", msgid=f"<busy{i}@x>"))
        os.utime(p, (1_700_000_000 + i, 1_700_000_000 + i))

    real_extract = search.extract_index_fields
    calls = {"n": 0}

    def flaky_extract(msg):
        calls["n"] += 1
        if calls["n"] == 3:  # third file hits a locked DB
            raise sqlite3.OperationalError("database is locked")
        return real_extract(msg)

    monkeypatch.setattr(search, "extract_index_fields", flaky_extract)
    r1 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r1["indexed"] == 2

    monkeypatch.setattr(search, "extract_index_fields", real_extract)
    r2 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r2["indexed"] == 3
    for i in range(5):
        assert search.search_messages(f"busyterm-{i}")["total"] == 1, f"b{i} missing"


def test_malformed_message_still_skipped_not_retried_forever(fresh_db, tmp_path, monkeypatch):
    """Non-transient per-message failures keep the old skip semantics."""
    import os

    root = tmp_path / "Mail"
    monkeypatch.setattr(search.maildir, "MAILDIR_ROOT", root)
    inbox_cur = root / "Acct" / "INBOX" / "cur"
    for i in range(3):
        p = _write_eml(inbox_cur, f"{i}.a:2,S",
                       _mk(subject=f"s{i}", body=f"skipterm-{i}", msgid=f"<skip{i}@x>"))
        os.utime(p, (1_700_000_000 + i, 1_700_000_000 + i))

    real_extract = search.extract_index_fields

    def bad_second(msg):
        if "skipterm-1" in msg.get_body().get_content():
            raise ValueError("malformed")
        return real_extract(msg)

    monkeypatch.setattr(search, "extract_index_fields", bad_second)
    assert search._index_folders(["Acct"], since_watermark=True, max_files=None)["indexed"] == 2
    assert search._index_folders(["Acct"], since_watermark=True, max_files=None)["indexed"] == 0


def test_new_file_in_new_dir_does_not_rewind_watermark(fresh_db, tmp_path):
    """Regression (review round 1): Maildir deliveries write into INBOX/cur
    and INBOX/new — the INBOX dir ITSELF never changes mtime. The clock-step
    guard must compare the SUBDIR mtimes, not the parent's, or every
    incremental pass full-rescans and can rewind the watermark backwards
    (starving new arrivals)."""
    import os
    import time as _t

    root = tmp_path / "Mail"
    inbox_new = root / "Acct" / "INBOX" / "new"
    (root / "Acct" / "INBOX" / "cur").mkdir(parents=True, exist_ok=True)
    p1 = _write_eml(inbox_new, "1.a,U=1", _mk(body="rewind-term-1", msgid="<r1@x>"))
    now = _t.time()
    os.utime(p1, (now, now))
    r1 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r1["indexed"] == 1
    wm_after_r1 = float(search.db.get_setting_global(
        "search_scan_ts:Acct:INBOX:new") or 0)

    # Second delivery into new/ — INBOX's own mtime is untouched by this.
    r2 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    # Nothing new → no work, and the stored watermark must never go backwards.
    assert r2["indexed"] == 0
    wm_after_r2 = float(search.db.get_setting_global(
        "search_scan_ts:Acct:INBOX:new") or 0)
    assert wm_after_r2 >= wm_after_r1 > 0

    # A genuinely newer file is still picked up on the next pass.
    p2 = _write_eml(inbox_new, "2.b,U=2", _mk(body="rewind-term-2", msgid="<r2@x>"))
    os.utime(p2, (now + 30, now + 30))
    r3 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r3["indexed"] == 1


def test_capped_same_mtime_group_drains_across_passes(fresh_db, tmp_path):
    """A same-mtime burst group larger than the per-run cap must drain over
    successive runs — neither re-processing its head forever (starvation) nor
    losing members (the old back-off bug class)."""
    import os
    import time as _t

    root = tmp_path / "Mail"
    cur = root / "Acct" / "INBOX" / "cur"
    t = 1_750_000_000.0
    paths = []
    for i in range(1, 5):
        p = _write_eml(cur, f"{i}.f{i}:2,S",
                       _mk(body=f"tie-group-{i}", msgid=f"<tie{i}@x>"))
        os.utime(p, (t, t))
        paths.append(p)

    seen: set[str] = set()
    passes = 0
    while passes < 6:
        passes += 1
        r = search._index_folders(["Acct"], since_watermark=True, max_files=2)
        if r["indexed"] == 0:
            break
        conn = fresh_db.connect()
        keys = {row[0] for row in conn.execute(
            "SELECT rfc822_id FROM messages WHERE body LIKE 'tie-group-%'"
        ).fetchall()}
        conn.close()
        seen |= keys
        # Each pass must make forward progress: at most the 2 previously-done
        # frontier files get re-listed, but new ones keep appearing.
    assert seen == {"<tie1@x>", "<tie2@x>", "<tie3@x>", "<tie4@x>"}, seen
    # And once drained, further passes do no work.
    r_final = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r_final["indexed"] == 0


def test_clock_step_rescan_clears_tie_cursor(fresh_db, tmp_path):
    """Regression (review round 2): a clock-step full rescan must clear the
    stale tie cursor, or files at the old watermark's mtime are suppressed
    by keys already 'processed' at that mtime."""
    import os
    import time as _t

    root = tmp_path / "Mail"
    cur = root / "Acct" / "INBOX" / "cur"
    (cur).mkdir(parents=True, exist_ok=True)
    p = _write_eml(cur, "1.a:2,S", _mk(body="step-rescan-term", msgid="<sr@x>"))
    now = _t.time()
    os.utime(p, (now, now))
    assert search._index_folders(["Acct"], since_watermark=True, max_files=None)["indexed"] == 1
    wm_key = "search_scan_ts:Acct:INBOX:cur"

    # Simulate the clock having been AHEAD of the files: wm above subdir
    # mtimes triggers the guard on the next pass.
    with fresh_db.get_conn() as conn:
        fresh_db.set_setting(conn, wm_key, repr(float(now + 3600)))
    os.utime(cur, (now, now))

    r = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    # The rescan re-attempts the file even though its key was already in the
    # tie cursor at the (bogus) watermark.
    assert r["indexed"] == 1
    # And the watermark came back down to the file's real mtime.
    wm = float(search.db.get_setting_global(wm_key) or 0)
    assert abs(wm - now) < 5


def test_unreadable_file_stops_folder_and_retries(fresh_db, tmp_path):
    """Regression (review round 2): a transient read failure must not advance
    the watermark past a message that never entered the index — the folder
    stops there and retries it on the next pass."""
    import os

    root = tmp_path / "Mail"
    cur = root / "Acct" / "INBOX" / "cur"
    p1 = _write_eml(cur, "1.a:2,S", _mk(body="unreadable-1", msgid="<u1@x>"))
    p2 = _write_eml(cur, "2.b:2,S", _mk(body="unreadable-2", msgid="<u2@x>"))
    p3 = _write_eml(cur, "3.c:2,S", _mk(body="unreadable-3", msgid="<u3@x>"))

    os.chmod(p2, 0o000)  # unreadable to the test user
    try:
        r1 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
        assert r1["indexed"] == 1  # file 1 only; stopped at the unreadable one
        wm_key = "search_scan_ts:Acct:INBOX:cur"
        wm = float(search.db.get_setting_global(wm_key) or 0)
        mtime2 = os.stat(p2).st_mtime
        assert wm < mtime2  # watermark did NOT move past the failed file
    finally:
        os.chmod(p2, 0o644)

    r2 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r2["indexed"] == 2  # files 2 and 3 recovered
    res = search.search_messages("unreadable-2")
    assert res["total"] == 1  # the recovered message is searchable


def test_scan_stat_failure_defers_folder_without_watermark_advance(fresh_db, tmp_path, monkeypatch):
    """iter_messages(strict_mtime=True) mid-scan OSError: the folder defers
    (deferred counter) and the watermark never moves past unseen mail."""
    import os

    from mailpi import maildir

    root = tmp_path / "Mail"
    cur = root / "Acct" / "INBOX" / "cur"
    cur.mkdir(parents=True, exist_ok=True)
    for i in (1, 2, 3):
        _write_eml(cur, f"{i}.s{i}:2,S", _mk(body=f"scanfail-{i}", msgid=f"<sf{i}@x>"))

    real = maildir.iter_dir_messages

    def flaky_iter(dir_path, since_mtime=0.0, strict_mtime=False):
        yielded = 0
        for item in real(dir_path, since_mtime, strict_mtime):
            yield item
            yielded += 1
            if yielded == 1 and strict_mtime:
                raise OSError("stat failed mid-scan")

    monkeypatch.setattr(search.maildir, "iter_dir_messages", flaky_iter)
    r1 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r1["deferred"] >= 1
    wm = float(search.db.get_setting_global("search_scan_ts:Acct:INBOX:cur") or 0)
    assert wm == 0.0  # watermark never advanced past unseen mail

    monkeypatch.setattr(search.maildir, "iter_dir_messages", real)
    r2 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r2["indexed"] == 3
    assert search.search_messages("scanfail-3")["total"] == 1


def test_late_arrival_same_mtime_never_skipped(fresh_db, tmp_path):
    """Regression (codex round 7): a file delivered AFTER a capped pass, with
    the same mtime as the watermark and a key sorting before the tie cursor,
    must be indexed — the cursor skip verifies message_locations first."""
    import os

    cur = tmp_path / "Mail" / "Acct" / "INBOX" / "cur"
    t = 1_770_000_000.0
    # First pass: one file, watermark t, tie cursor = its key "2.b".
    p1 = _write_eml(cur, "2.b:2,S", _mk(body="late-arrive-1", msgid="<la1@x>"))
    os.utime(p1, (t, t))
    r1 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r1["indexed"] == 1
    assert abs(float(search.db.get_setting_global(
        "search_scan_ts:Acct:INBOX:cur") or 0) - t) < 1

    # LATER delivery with the SAME mtime and a key BEFORE the tie cursor:
    # blind key-compare would skip this file forever.
    p0 = _write_eml(cur, "1.a:2,S", _mk(body="late-arrive-0", msgid="<la0@x>"))
    os.utime(p0, (t, t))
    r2 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r2["indexed"] == 1  # the unseen late arrival was indexed
    assert search.search_messages("late-arrive-0")["total"] == 1
    # And already-processed frontier members still don't re-index.
    r3 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r3["indexed"] == 0


def test_write_error_defers_folder(fresh_db, tmp_path, monkeypatch):
    """Any sqlite3.Error from index_message (not just lock contention)
    defers the folder instead of advancing past unindexed mail."""
    import sqlite3 as _sq

    cur = tmp_path / "Mail" / "Acct" / "INBOX" / "cur"
    (tmp_path / "Mail" / "Acct" / "INBOX" / "new").mkdir(parents=True,
                                                         exist_ok=True)
    for i in (1, 2, 3):
        _write_eml(cur, f"{i}.w{i}:2,S", _mk(body=f"writeerr-{i}", msgid=f"<we{i}@x>"))

    real = search.index_message
    calls = {"n": 0}

    def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise _sq.IntegrityError("UNIQUE constraint failed")
        return real(*a, **kw)

    monkeypatch.setattr(search, "index_message", flaky)
    r1 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r1["deferred"] == 1  # whole pass deferred, not a silent skip
    assert r1["indexed"] == 1

    monkeypatch.setattr(search, "index_message", real)
    r2 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r2["indexed"] == 2
    assert search.search_messages("writeerr-2")["total"] == 1


def test_excluded_messages_reported_not_silent(fresh_db, tmp_path, monkeypatch):
    """codex round 14: a permanently-skipped (non-DB/non-OS error) message is
    counted as excluded and surfaced via the run record — its absence from
    search is never silent."""
    import json as _json

    from mailpi import maildir as maildir_mod

    cur = tmp_path / "Mail" / "Acct" / "INBOX" / "cur"
    cur.mkdir(parents=True, exist_ok=True)
    for i in (1, 2):
        p = _write_eml(cur, f"{i}.x{i}:2,S", _mk(body=f"excl-{i}", msgid=f"<ex{i}@x>"))

    def flaky(*a, **kw):
        # index_message's own generic handler turns non-DB/non-OS errors
        # (e.g. a body-extraction bug) into "skip this message" — simulate
        # the resulting False, not a propagating exception.
        return False

    monkeypatch.setattr(search, "index_message", flaky)
    r1 = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r1["excluded"] >= 1  # counted, not silent

    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["Acct"])
    search.run_index_pass()
    with fresh_db.get_conn() as conn:
        rec = _json.loads(fresh_db.get_setting(conn, search.INDEX_RUN_KEY))
    assert rec["reason"] and "excluded" in rec["reason"]


def test_missing_noninbox_subdir_defers_unit(fresh_db, tmp_path):
    """codex round 15: a missing expected scan unit raises under strict_mtime
    and the unit is DEFERRED (counted), never silently 'success without scan'."""
    root = tmp_path / "Mail"
    (root / "Acct" / "INBOX" / "cur").mkdir(parents=True, exist_ok=True)
    # new/ deliberately missing
    _write_eml(root / "Acct" / "INBOX" / "cur", "1.a:2,S",
               _mk(body="missing-new-term", msgid="<mn@x>"))
    r = search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert r["deferred"] >= 1  # the missing new/ unit deferred, not skipped


def test_tie_band_indexes_prepass_located_but_unindexed_file(fresh_db, tmp_path, monkeypatch):
    """round 18 (codex MUST-FIX): the tie-band 'already processed' check must be
    proven by an FTS-indexed `messages` row, NOT a `message_locations` row.
    prepass creates a location for a not-yet-indexed late arrival sharing the
    watermark mtime; the next incremental pass must STILL index it (a location
    is no proof of searchability)."""
    import os

    root = tmp_path / "Mail"
    monkeypatch.setattr(search.maildir, "MAILDIR_ROOT", root)
    inbox = root / "Acct" / "INBOX"
    (inbox / "new").mkdir(parents=True, exist_ok=True)
    T = 1_700_000_000
    for key in ("0.a", "1.a"):
        p = _write_eml(inbox / "cur", f"{key}:2,S",
                       _mk(body=f"early-{key}", msgid=f"<{key}@x>"))
        os.utime(p, (T, T))
    # First pass indexes both and parks the tie cursor at "1.a" (mtime T).
    search._index_folders(["Acct"], since_watermark=True, max_files=2)

    # A LATER arrival at the SAME mtime, key sorting BEFORE the cursor.
    late = _write_eml(inbox / "cur", "0.b:2,S",
                      _mk(body="latearrival-term", msgid="<0.b@x>"))
    os.utime(late, (T, T))
    # prepass records its identity + location but NOT a messages (FTS) row.
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["Acct"])
    search.prepass(account="Acct")
    assert search.search_messages("latearrival-term")["total"] == 0  # not yet indexed

    # The incremental pass must index it despite the prepass-created location.
    search._index_folders(["Acct"], since_watermark=True, max_files=None)
    assert search.search_messages("latearrival-term")["total"] == 1


def test_dedup_cross_folder_copy_not_reindexed_or_pending(fresh_db, tmp_path, monkeypatch):
    """round 19 (codex + agy MUST-FIX): `messages` is deduped by msg_key, so a
    Gmail message in INBOX + [Gmail].All Mail has ONE row pointing at one
    folder. The tie-band 'already indexed?' proof resolves via each copy's OWN
    location mid — so neither copy is re-indexed every pass (no INBOX<->All Mail
    ping-pong / livelock) and index_status does not false-report it pending."""
    import os

    from mailpi import maintenance

    root = tmp_path / "Mail"
    monkeypatch.setattr(search.maildir, "MAILDIR_ROOT", root)
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["G"])
    T = 1_700_000_000
    for folder in ("INBOX", "[Gmail].All Mail"):
        d = root / "G" / folder / "cur"
        (root / "G" / folder / "new").mkdir(parents=True, exist_ok=True)
        p = _write_eml(d, "0.a:2,S", _mk(body="dedup-term", msgid="<dup@x>"))
        os.utime(p, (T, T))
    # Pass 1 indexes both copies (one deduped messages row, two locations,
    # per-folder tie cursors at "0.a").
    r1 = search._index_folders(["G"], since_watermark=True, max_files=None)
    assert r1["indexed"] == 2
    # Pass 2 must re-index NOTHING — each copy proves indexed via its own mid.
    r2 = search._index_folders(["G"], since_watermark=True, max_files=None)
    assert r2["indexed"] == 0, "deduped cross-folder copies must not re-index"
    # ...and index_status must not count the INBOX copy as pending.
    rep = maintenance.index_status(refresh=True)
    assert rep["accounts"][0]["inbox_unindexed_estimate"] == 0
    assert search.search_messages("dedup-term")["total"] == 1


def test_dedup_cross_folder_capped_burst_drains_no_livelock(fresh_db, tmp_path, monkeypatch):
    """round 20 (codex SHOULD-FIX): a same-mtime burst of the SAME messages in
    INBOX + [Gmail].All Mail, larger than max_files, must DRAIN across capped
    passes and converge (a later pass indexes 0) — not livelock re-indexing the
    deduped copies forever (the round-18 regression)."""
    import os

    root = tmp_path / "Mail"
    monkeypatch.setattr(search.maildir, "MAILDIR_ROOT", root)
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["G"])
    T = 1_700_000_000
    for folder in ("INBOX", "[Gmail].All Mail"):
        d = root / "G" / folder / "cur"
        (root / "G" / folder / "new").mkdir(parents=True, exist_ok=True)
        for i in range(4):
            p = _write_eml(d, f"{i}.a:2,S",
                           _mk(body=f"burst-{i}", msgid=f"<burst{i}@x>"))
            os.utime(p, (T, T))
    # Drain with a cap BELOW the per-folder burst size.
    from mailpi import maintenance

    converged = False
    for _ in range(20):
        r = search._index_folders(["G"], since_watermark=True, max_files=3)
        if r["indexed"] == 0:
            # A zero-indexed pass is only true convergence if nothing was
            # DEFERRED (else a deferred second-folder copy would masquerade as
            # drained).
            assert r["deferred"] == 0, "a deferred copy must not fake convergence"
            converged = True
            break
    assert converged, "capped same-mtime dedup burst must drain, not livelock"
    # Nothing left pending in the freshness signal agents actually read.
    assert maintenance.index_status(refresh=True)["accounts"][0][
        "inbox_unindexed_estimate"] == 0
    for i in range(4):
        assert search.search_messages(f"burst-{i}")["total"] == 1
