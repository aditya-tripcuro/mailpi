"""Secrets-at-rest encryption (upgrade 4): crypto roundtrip, file-layer
encryption + legacy migration, LLM key decrypt path, webhook secret storage."""
import pytest

from mailpi import crypto


def test_encrypt_roundtrip():
    enc = crypto.encrypt_str("hunter2")
    assert enc.startswith("enc:v1:")
    assert crypto.decrypt_stored(enc) == "hunter2"
    assert not crypto.decrypt_stored(enc) == enc


def test_legacy_plaintext_passes_through():
    assert crypto.decrypt_stored("legacy") == "legacy"
    assert crypto.decrypt_stored(None) == ""
    assert not crypto.is_encrypted("plain")
    assert crypto.is_encrypted("enc:v1:xyz")


def test_wrong_key_fails_loud(fresh_db, monkeypatch):
    enc = crypto.encrypt_str("s")
    import mailpi.crypto as c
    from mailpi import config as cfg

    # Point the master key at a different file and drop the cached Fernet —
    # decryption must fail loudly rather than return garbage.
    alt = cfg.DATA_DIR / "alt.key"
    alt.write_bytes(b"x" * 32)
    monkeypatch.setattr(c, "_fernet", None)
    monkeypatch.setattr(cfg, "SECRET_KEY_PATH", alt)
    with pytest.raises(ValueError):
        c.decrypt_stored(enc)


def test_secrets_file_encrypted_and_migrated(fresh_db, tmp_path, monkeypatch):
    from mailpi import config as cfg
    from mailpi import secrets as s

    monkeypatch.setattr(s, "SECRETS_DIR", tmp_path / "secrets")
    s.store("himalaya", "acct", "imap", "pw123")
    f = tmp_path / "secrets" / "acct.imap.pass"
    raw = f.read_text()
    assert raw.startswith("enc:v1:")
    assert "pw123" not in raw
    assert s.retrieve("himalaya", "acct", "imap") == "pw123"

    # Legacy plaintext migrates on read
    legacy = tmp_path / "secrets" / "old.imap.pass"
    legacy.write_text("oldpw\n")
    assert s.retrieve("himalaya", "old", "imap") == "oldpw"
    assert legacy.read_text().startswith("enc:v1:")


def test_passcmd_uses_helper(fresh_db):
    from mailpi import secrets as s

    cmd = s.passcmd("acct", "imap")
    assert "mailpi-pass" in cmd
    assert "cat" not in cmd.split("mailpi-pass")[0]


def test_llm_api_key_decrypt_setting(fresh_db):
    from mailpi import crypto
    from mailpi.llm_provider import _decrypt_setting

    with fresh_db.get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings(key,value) VALUES('llm_api_key',?)",
            (crypto.encrypt_str("sk-live"),),
        )
    assert _decrypt_setting("llm_api_key") == "sk-live"
    with fresh_db.get_conn() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings(key,value) VALUES('llm_api_key','plain-old')"
        )
    assert _decrypt_setting("llm_api_key") == "plain-old"


def test_webhook_subscriber_secrets_encrypted(fresh_db):
    from mailpi import webhooks

    sub = webhooks.add_subscriber("https://example.com/hook", label="t", encrypt=True)
    with fresh_db.get_conn() as conn:
        row = conn.execute(
            "SELECT secret, enc_key FROM webhook_subscribers WHERE id=?",
            (sub["id"],),
        ).fetchone()
    assert row["secret"].startswith("enc:v1:")
    assert row["enc_key"].startswith("enc:v1:")
    got = webhooks.get_subscriber(sub["id"])
    assert got["secret"] == sub["secret"]
    assert got["enc_key"] == sub["enc_key"]
