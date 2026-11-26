"""Auth hardening (upgrade 2): session roundtrip, token scope/expiry,
login lockout, and the single-use bootstrap token."""
import sqlite3

import pytest

from mailpi import auth, config, db


def test_session_roundtrip(fresh_db):
    token = auth.sign_session("op")
    assert auth.parse_session(token) == "op"
    assert auth.parse_session(token + "tampered") is None


def test_seed_does_not_create_credentials(fresh_db):
    """The old hardcoded seed login is gone — setup is mandatory."""
    with fresh_db.get_conn() as conn:
        auth.seed_if_needed(conn)
        assert db.get_setting(conn, "ui_username") is None
        assert db.get_setting(conn, "ui_password_hash") is None
        # ...but a bootstrap token row is minted
        row = conn.execute(
            "SELECT label, scope, expires_at FROM api_tokens WHERE label='bootstrap'"
        ).fetchone()
    assert row is not None and row["scope"] == "write" and row["expires_at"]


def test_bootstrap_token_written_to_file_and_single_use(fresh_db, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    with fresh_db.get_conn() as conn:
        plaintext = auth.seed_if_needed(conn)
    assert plaintext
    path = auth.write_bootstrap_token(plaintext)
    assert path.read_text() == plaintext
    assert (path.stat().st_mode & 0o777) == 0o600

    # First use succeeds (write scope covers read)…
    class _Req:
        headers = {"authorization": f"Bearer {plaintext}"}
        client = None
        state = type("S", (), {})()

    info = auth.bearer_required("read")(_Req())
    assert info["label"] == "bootstrap"

    # …and consuming it deletes the row and the file: single use.
    with fresh_db.get_conn() as conn:
        assert conn.execute(
            "SELECT 1 FROM api_tokens WHERE label='bootstrap'"
        ).fetchone() is None
    assert not path.exists()

    # A second presentation of the same plaintext is now unauthorized.
    from fastapi import HTTPException

    with pytest.raises(HTTPException):
        auth.bearer_required("read")(_Req())


def test_expired_token_rejected_and_purged(fresh_db):
    from fastapi import HTTPException

    digest = auth.hash_token("gone")
    with fresh_db.get_conn() as conn:
        conn.execute(
            "INSERT INTO api_tokens(token_hash,label,scope,created_at,last_used_at,expires_at)"
            " VALUES(?,?,?,?,NULL,'2000-01-01T00:00:00')",
            (digest, "old", "read", auth.now_iso()),
        )
    req = type("R", (), {"headers": {"authorization": "Bearer gone"},
                         "client": None, "state": type("S", (), {})()})()
    with pytest.raises(HTTPException) as exc:
        auth.bearer_required("read")(req)
    assert exc.value.status_code == 401
    with fresh_db.get_conn() as conn:
        assert conn.execute(
            "SELECT 1 FROM api_tokens WHERE token_hash=?", (digest,)
        ).fetchone() is None


def test_login_lockout(fresh_db, monkeypatch):
    monkeypatch.setattr(auth, "LOGIN_FAIL_LIMIT", 3)
    monkeypatch.setattr(auth, "LOGIN_LOCKOUT_MIN", 15)
    ip = "10.0.0.9"
    assert not auth.login_locked_out(ip)
    for _ in range(3):
        auth.record_login_failure(ip)
    assert auth.login_locked_out(ip)
    auth.clear_login_failures(ip)
    assert not auth.login_locked_out(ip)


def test_client_ip_prefers_xff_from_loopback(fresh_db):
    class _Req:
        headers = {"x-forwarded-for": "100.64.1.2, 10.0.0.1"}
        client = type("C", (), {"host": "127.0.0.1"})()

    assert auth.client_ip(_Req()) == "100.64.1.2"

    class _Direct:
        headers = {"x-forwarded-for": "evil"}
        client = type("C", (), {"host": "100.64.1.2"})()

    assert auth.client_ip(_Direct()) == "100.64.1.2"
