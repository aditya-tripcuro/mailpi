"""Shared pytest fixtures. Each test gets an isolated on-disk SQLite DB by
pointing config.DB_PATH at a temp dir (patched in place — no module reloads, so
mailpi.search's bound `db`/`config` references stay valid)."""
from pathlib import Path

import pytest


@pytest.fixture()
def fresh_db(tmp_path, monkeypatch):
    """Point mailpi at a throwaway migrated DB. Returns the db module.

    Also isolates everything derived from the data dir or the filesystem that
    tests must never touch for real: the master secret key, the Maildir root,
    the secrets dir, and the compose-attachment staging dir."""
    from mailpi import config as config_mod
    from mailpi import db as db_mod
    from mailpi import maildir as maildir_mod
    from mailpi import secrets as secrets_mod

    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(config_mod, "DATA_DIR", data_dir)
    monkeypatch.setattr(config_mod, "DB_PATH", data_dir / "app.db")
    monkeypatch.setattr(config_mod, "SECRET_KEY_PATH", data_dir / "secret.key")
    monkeypatch.setattr(maildir_mod, "MAILDIR_ROOT", tmp_path / "Mail")
    monkeypatch.setattr(secrets_mod, "SECRETS_DIR", tmp_path / "secrets")
    monkeypatch.setattr(config_mod, "COMPOSE_ATTACH_DIR", tmp_path / "att")
    monkeypatch.setattr(config_mod, "INDEX_LOCK_PATH", data_dir / "index.lock")
    db_mod.migrate()
    return db_mod
