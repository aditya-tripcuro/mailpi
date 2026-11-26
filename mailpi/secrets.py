import os
import re
from pathlib import Path

from . import crypto

SECRETS_DIR = Path.home() / ".config" / "mailpi" / "secrets"

# Defense-in-depth: the account name becomes a filename segment here. Creation
# is gated by accounts.validate_account_name, but a hand-edited DB or legacy
# row must not be able to traverse out of the secrets dir.
_SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _path(account: str, kind: str) -> Path:
    if not _SAFE_NAME.fullmatch(account or "") or ".." in account:
        raise ValueError(f"unsafe account name: {account!r}")
    return SECRETS_DIR / f"{account}.{kind}.pass"


def store(service: str, account: str, kind: str, password: str) -> None:
    """Store a password encrypted at rest (upgrade 4). The file holds only
    ``enc:v1:...`` ciphertext — never the plaintext."""
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(SECRETS_DIR, 0o700)
    p = _path(account, kind)
    blob = crypto.encrypt_str(password)
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, blob.encode("utf-8"))
    finally:
        os.close(fd)


def retrieve(service: str, account: str, kind: str) -> str | None:
    """Read a password, decrypting on the fly. Legacy plaintext files are
    re-encrypted in place on first read (transparent migration)."""
    p = _path(account, kind)
    if not p.exists():
        return None
    raw = p.read_text(encoding="utf-8").rstrip("\n")
    if not raw:
        return None
    if crypto.is_encrypted(raw):
        return crypto.decrypt_stored(raw)
    # Legacy plaintext: encrypt it now so the file never stays plaintext.
    try:
        store(service, account, kind, raw)
    except OSError as exc:  # best-effort; don't break auth over a perms hiccup
        import logging

        logging.getLogger(__name__).warning(
            "could not re-encrypt %s: %s", p, exc
        )
    return raw


def delete(service: str, account: str, kind: str) -> None:
    try:
        p = _path(account, kind)
    except ValueError:
        return  # nothing safely addressable to delete
    try:
        p.unlink()
    except FileNotFoundError:
        pass


def passcmd(account: str, kind: str) -> str:
    """Command mbsync/himalaya run to obtain the password. The file is
    encrypted, so `cat` no longer works — a helper decrypts instead."""
    helper = Path(__file__).resolve().parent.parent / "bin" / "mailpi-pass"
    return f"{helper} {account} {kind}"
