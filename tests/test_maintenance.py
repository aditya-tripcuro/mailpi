"""Storage maintenance (upgrade 5): retention trims, orphan sweep, reaper,
VACUUM gating."""
from pathlib import Path

from mailpi import config, db, maintenance


NOW = "2026-11-04T10:00:00+00:00"
OLD = "2026-01-01T10:00:00+00:00"


def _seed_webhook(fresh_db, tmp_path):
    with fresh_db.get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO webhook_subscribers(url, secret, label, events, active, created_at)"
            " VALUES('https://x/h','s','t','mail.received',1,?)",
            (NOW,),
        )
        sid = cur.lastrowid
        conn.execute(
            "INSERT INTO webhook_deliveries(subscriber_id, account, message_key,"
            " payload_json, status, created_at) VALUES(?,?,?,'','delivered',?)",
            (sid, "a", "gone.msg", OLD),
        )
        conn.execute(
            "INSERT INTO webhook_deliveries(subscriber_id, account, message_key,"
            " payload_json, status, created_at) VALUES(?,?,?,'','delivered',?)",
            (sid, "a", "here.msg", OLD),
        )
        conn.execute(
            "INSERT INTO webhook_deliveries(subscriber_id, account, message_key,"
            " payload_json, status, created_at) VALUES(?,?,?,'','pending',?)",
            (sid, "a", "pending.msg", OLD),
        )
    from mailpi import maildir as maildir_mod

    new_dir = maildir_mod.MAILDIR_ROOT / "a" / "INBOX" / "new"
    new_dir.mkdir(parents=True, exist_ok=True)
    (new_dir / "here.msg").write_text("x")
    (new_dir / "pending.msg").write_text("x")
    return sid


def test_webhook_trim_is_dedupe_safe(fresh_db, tmp_path):
    _seed_webhook(fresh_db, tmp_path)
    removed = maintenance.trim_webhook_deliveries()
    assert removed == 1
    with fresh_db.get_conn() as conn:
        keys = {r["message_key"]: r["status"]
                for r in conn.execute("SELECT message_key, status FROM webhook_deliveries")}
    # 'here.msg' delivered row MUST survive (fanout dedupe reads it); pending survives.
    assert keys == {"here.msg": "delivered", "pending.msg": "pending"}


def test_api_audit_trim(fresh_db):
    for _ in range(5):
        db.record_api_audit(token_label="t", method="GET", path="/api/x",
                            status=200, at=OLD, source_ip="1.2.3.4")
    assert maintenance.trim_api_audit() == 5


def test_llm_spend_archival(fresh_db):
    with fresh_db.get_conn() as conn:
        db.set_setting(conn, "llm_spend_2026-01-15", "0.5")
        db.set_setting(conn, "llm_spend_2026-11-04", "0.1")
    assert maintenance.trim_llm_spend_keys() == 1
    with fresh_db.get_conn() as conn:
        m = conn.execute(
            "SELECT value FROM settings WHERE key='llm_spend_month_2026-01'"
        ).fetchone()
        assert m and float(m["value"]) == 0.5
        assert db.get_setting(conn, "llm_spend_2026-11-04") == "0.1"


def test_entity_mention_cap(fresh_db):
    with fresh_db.get_conn() as conn:
        conn.execute(
            "INSERT INTO entities(canonical_name, kind, data_json, free_notes,"
            " confidence, created_at, updated_at)"
            " VALUES('E','person','{}','',1.0,?,?)", (NOW, NOW))
        eid = conn.execute("SELECT id FROM entities").fetchone()["id"]
        for i in range(205):
            conn.execute(
                "INSERT INTO entity_mentions(entity_id, account, message_id, role, added_at)"
                " VALUES(?,?,?,?,?)", (eid, "a", f"m{i}", None, NOW))
    removed = maintenance.trim_entity_mentions()
    assert removed == 5
    with fresh_db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM entity_mentions").fetchone()[0] == 200


def test_compose_attach_reaper(fresh_db, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "COMPOSE_ATTACH_DIR", tmp_path / "att")
    with fresh_db.get_conn() as conn:
        conn.execute(
            "INSERT INTO drafts(id, account, created_at, updated_at, status)"
            " VALUES('live1','a',?,?,'draft')", (NOW, NOW))
    cfg = config.ensure_compose_attach_dir()
    orphan = Path(cfg) / "no-such-draft"
    orphan.mkdir()
    (orphan / "f.bin").write_text("x")
    live = Path(cfg) / "live1"
    live.mkdir()
    (live / "f.bin").write_text("x")
    removed = maintenance.reap_compose_attachments()
    assert not orphan.exists() and live.exists()
    assert removed == 1


def test_vacuum_gate_skips_when_compact(fresh_db):
    r = maintenance.vacuum_now(force=False)
    assert not r["vacuumed"]
    assert "fragmentation" in r["reason"] or "month" in r["reason"]


def test_vacuum_force_runs(fresh_db):
    r = maintenance.vacuum_now(force=True)
    assert r["vacuumed"]


def test_orphan_index_sweep(fresh_db):
    with fresh_db.get_conn() as conn:
        conn.execute(
            "INSERT INTO messages(msg_key, account, folder, disk_folder, maildir_key,"
            " path, subject, body, indexed_at)"
            " VALUES('k1','a','INBOX','INBOX','g1','/nonexistent/gone.eml','s','b',0)")
        conn.execute(
            "INSERT INTO messages(msg_key, account, folder, disk_folder, maildir_key,"
            " path, subject, body, indexed_at)"
            " VALUES('k2','a','INBOX','INBOX','g2','/nonexistent/gone2.eml','s','b',0)")
    n = maintenance.sweep_orphan_index()
    assert n == 2
    with fresh_db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def test_db_storage_info_shape(fresh_db):
    info = maintenance.db_storage_info()
    assert {"bytes", "wal_bytes", "fragmentation", "vacuum_reclaimable_bytes",
            "tables"} <= set(info)
    assert isinstance(info["tables"], dict)
