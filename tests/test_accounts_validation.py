"""Account-name validation (upgrade 1) — path-traversal and shell-metachar
defense at the creation gate and the secrets-file layer."""
import pytest

from mailpi.accounts import validate_account_name
from mailpi import secrets as secrets_mod


@pytest.mark.parametrize("name", [
    "Work", "jane-consulting", "jane1990", "acme-travel", "a.b_c-d",
])
def test_valid_names(name):
    assert validate_account_name(name) == name


@pytest.mark.parametrize("name", [
    "../etc", "a/b", "a'b$(rm -rf ~)", "a`id`", ".hidden", "", "x" * 65,
    "a..b", "a;b", "a b", None, 123,
])
def test_invalid_names(name):
    with pytest.raises(ValueError):
        validate_account_name(name)


def test_secrets_path_rejects_unsafe_names(tmp_path, monkeypatch):
    monkeypatch.setattr(secrets_mod, "SECRETS_DIR", tmp_path)
    for bad in ("../x", "a/b", "a..b", ".x"):
        with pytest.raises(ValueError):
            secrets_mod._path(bad, "imap")
    assert secrets_mod._path("ok-name", "imap") == tmp_path / "ok-name.imap.pass"


def test_secrets_delete_is_safe_for_bad_names(tmp_path, monkeypatch):
    monkeypatch.setattr(secrets_mod, "SECRETS_DIR", tmp_path)
    # A legacy hostile name must not raise (or delete outside the dir).
    secrets_mod.delete("himalaya", "../../etc/passwd", "imap")
    secrets_mod.delete("himalaya", "fine-name", "imap")  # missing file → no-op
