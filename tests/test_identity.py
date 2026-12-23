"""Durable identity, message locations, relative paths, the online pre-pass
(eng-review T2) and the cross-account account-flip fix (T3)."""
import pytest

from mailpi import db, maildir, search
from tests.test_search_index import _mk, _write_eml


def _row(sql, *args):
    with db.get_conn() as conn:
        return conn.execute(sql, args).fetchone()


def _rows(sql, *args):
    with db.get_conn() as conn:
        return conn.execute(sql, args).fetchall()


def _index(account, disk_folder, key, path):
    conn = db.connect()
    try:
        assert search.index_message(conn, account, disk_folder, key, path)
    finally:
        conn.close()


@pytest.fixture()
def root(fresh_db):
    return maildir.MAILDIR_ROOT


def test_same_message_in_two_accounts_never_flips_account(root):
    """T3: the second account's copy must not take over the row, on any pass."""
    m = _mk(subject="Shared", body="cross-acct-token", msgid="<x@y>")
    pa = _write_eml(root / "Work" / "INBOX" / "cur", "1.a:2,S", m)
    pb = _write_eml(root / "Acme" / "INBOX" / "cur", "2.b:2,S", m)
    _index("Work", "INBOX", "1.a", pa)
    _index("Acme", "INBOX", "2.b", pb)
    _index("Work", "INBOX", "1.a", pa)
    _index("Acme", "INBOX", "2.b", pb)
    rows = _rows("SELECT account FROM messages WHERE msg_key='x@y'")
    assert [r["account"] for r in rows] == ["Work"]
    # Both copies are still recorded, each with its own identity.
    ids = _rows("SELECT account FROM message_ids WHERE msg_key='x@y' ORDER BY account")
    assert [r["account"] for r in ids] == ["Acme", "Work"]
    locs = _rows("SELECT account FROM message_locations ORDER BY account")
    assert [r["account"] for r in locs] == ["Acme", "Work"]


def test_reindex_same_location_keeps_mid(root):
    """R4 contract (:241): same location re-indexed updates in place, same mid."""
    p = _write_eml(root / "Work" / "INBOX" / "cur", "1.a:2,S", _mk(subject="v1", msgid="<r@x>"))
    _index("Work", "INBOX", "1.a", p)
    mid1 = _row("SELECT mid FROM messages")["mid"]
    p.write_bytes(_mk(subject="v2", msgid="<r@x>").as_bytes())
    _index("Work", "INBOX", "1.a", p)
    rows = _rows("SELECT mid, subject FROM messages")
    assert len(rows) == 1 and rows[0]["subject"] == "v2" and rows[0]["mid"] == mid1
    assert mid1.startswith("m_") and len(mid1) > 20


def test_mid_survives_rebuild(root, monkeypatch):
    """message_ids is never deleted by a rebuild, so mids are stable."""
    p = _write_eml(root / "Work" / "INBOX" / "cur", "1.a:2,S", _mk(msgid="<keep@x>"))
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["Work"])
    search.backfill()
    before = _row("SELECT mid FROM messages")["mid"]
    search.backfill(rebuild=True)
    after = _row("SELECT mid FROM messages")["mid"]
    assert before == after
    assert p.exists()


def test_folder_copies_share_identity_and_both_locations_recorded(root):
    m = _mk(body="gmail-copy", msgid="<g@x>")
    p1 = _write_eml(root / "Work" / "INBOX" / "cur", "1.a:2,S", m)
    p2 = _write_eml(root / "Work" / "[Gmail].All Mail" / "cur", "2.b:2,S", m)
    _index("Work", "INBOX", "1.a", p1)
    _index("Work", "[Gmail].All Mail", "2.b", p2)
    assert _row("SELECT COUNT(*) AS n FROM messages")["n"] == 1
    locs = _rows("SELECT mid, folder FROM message_locations ORDER BY folder")
    assert len(locs) == 2 and locs[0]["mid"] == locs[1]["mid"]


def test_content_hash_ignores_flag_headers():
    base = _mk(msgid="<h@x>").as_bytes()
    flagged = b"Status: RO\r\nX-Keywords: $Seen\r\nX-TUID: abc\r\n" + base.replace(b"\n", b"\r\n")
    assert maildir.content_hash(base) == maildir.content_hash(flagged)
    other = _mk(msgid="<h@x>", body="different").as_bytes()
    assert maildir.content_hash(base) != maildir.content_hash(other)


def test_paths_stored_relative_and_survive_moving_the_mail_root(root, monkeypatch, tmp_path):
    p = _write_eml(root / "Work" / "INBOX" / "cur", "1.a:2,S", _mk(body="movable", msgid="<mv@x>"))
    _index("Work", "INBOX", "1.a", p)
    stored = _row("SELECT path FROM messages")["path"]
    assert stored == "Work/INBOX/cur/1.a:2,S"
    new_root = tmp_path / "Volume" / "Mail"
    new_root.parent.mkdir(parents=True)
    root.rename(new_root)
    monkeypatch.setattr(maildir, "MAILDIR_ROOT", new_root)
    hit = search.search_messages("movable")["hits"][0]
    assert search.read_hit(path=hit["path"]) is not None
    assert db.index_delete_missing() == 0


def test_prepass_records_locations_converts_legacy_key_and_relativizes(root, monkeypatch):
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["Work", "Acme"])
    shared = _mk(body="shared", msgid="<s@x>")
    pa = _write_eml(root / "Work" / "INBOX" / "cur", "1.a:2,S", shared)
    _write_eml(root / "Acme" / "INBOX" / "cur", "2.b:2,S", shared)
    nomid = _write_eml(root / "Work" / "INBOX" / "cur", "3.c:2,S", _mk(body="no id", msgid=None))
    # Real Maildir folders always have new/ beside cur/; prepass (strict walk)
    # defers a folder missing an expected subdir.
    (root / "Work" / "INBOX" / "new").mkdir(parents=True, exist_ok=True)
    (root / "Acme" / "INBOX" / "new").mkdir(parents=True, exist_ok=True)
    # Simulate rows written by the old indexer: absolute path, no mid, mk: key.
    with db.get_conn() as conn:
        for key, path, mk in (("s@x", pa, "1.a"), ("mk:3.c", nomid, "3.c")):
            conn.execute(
                "INSERT INTO messages(msg_key, account, folder, disk_folder, maildir_key,"
                " path, subject, body, indexed_at) VALUES (?,?,?,?,?,?,?,?,0)",
                (key, "Work", "INBOX", "INBOX", mk, str(path), "s", "b"),
            )
    res = search.prepass()
    assert res["files"] == 3 and res["errors"] == 0
    assert res["mk_converted"] == 1 and res["mk_collisions"] == []
    assert res["paths_relativized"] == 2
    assert res["rows_without_mid"] == 0
    # Acme's copy has an identity but no row yet: window 1 materializes it.
    assert res["identities_without_row"] == 1
    assert _row("SELECT COUNT(*) AS n FROM messages WHERE msg_key LIKE 'mk:%'")["n"] == 0
    # Idempotent re-run: nothing re-hashed, nothing swept.
    again = search.prepass()
    assert again["hashed"] == 0 and again["refreshed"] == 3 and again["locations_swept"] == 0


def test_prepass_sweeps_locations_whose_file_is_gone(root, monkeypatch):
    monkeypatch.setattr("mailpi.accounts.list_real_account_names", lambda: ["Work"])
    p = _write_eml(root / "Work" / "INBOX" / "cur", "1.a:2,S", _mk(msgid="<gone@x>"))
    (root / "Work" / "INBOX" / "new").mkdir(parents=True, exist_ok=True)
    search.prepass()
    p.unlink()
    res = search.prepass()
    assert res["locations_swept"] == 1
    assert _row("SELECT COUNT(*) AS n FROM message_locations")["n"] == 0
    # The identity itself is durable even when its last copy disappears.
    assert _row("SELECT COUNT(*) AS n FROM message_ids")["n"] == 1


def test_mid_and_path_updates_do_not_touch_fts(root):
    """The FTS update trigger fires only for indexed text columns."""
    p = _write_eml(root / "Work" / "INBOX" / "cur", "1.a:2,S", _mk(body="ftsword", msgid="<f@x>"))
    _index("Work", "INBOX", "1.a", p)
    with db.get_conn() as conn:
        trig = conn.execute(
            "SELECT sql FROM sqlite_master WHERE name='messages_au'").fetchone()[0]
        conn.execute("UPDATE messages SET mid='m_x', path='elsewhere'")
        conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check')")
    assert "UPDATE OF" in trig.upper()
    assert search.search_messages("ftsword")["total"] == 1
