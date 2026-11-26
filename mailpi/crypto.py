"""Secrets-at-rest encryption (upgrade 4).

Mail passwords, the LLM API key and webhook signing/encryption secrets are
encrypted with a Fernet key derived from the existing master ``secret.key``
via HKDF, so a leaked backup, copied secrets directory, or stolen SD image
does not expose credentials in plaintext.

Threat model (documented honestly): the derived key lives next to the data,
so this is NOT protection against an attacker with arbitrary code execution
or root on the device — it protects against offline copying of files
(backups, disk images, accidental ``~/.config`` uploads).

Deliberately depends only on ``cryptography`` + ``config`` — NOT on
``auth``/fastapi — so the bin/mailpi-pass helper can decrypt from a bare
interpreter (mbsync's PassCmd runs outside the venv until re-exec).
"""
import base64
import logging
import os

import secrets as _secrets_lib
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from . import config

log = logging.getLogger(__name__)

# Stored values carrying this prefix are ciphertext; anything else is legacy
# plaintext handled by the transparent-migration paths.
PREFIX = "enc:v1:"
_HKDF_INFO = b"mailpi-secrets-v1"

_fernet: Fernet | None = None


def _load_master_key() -> bytes:
    """Master key bytes: MAILPI_SECRET_KEY env, else secret.key on disk.
    Same rules as auth's session-key loader — kept independent of it so this
    module stays importable without fastapi."""
    env_key = os.environ.get("MAILPI_SECRET_KEY")
    if env_key:
        return env_key.encode()
    config.ensure_data_dir()
    path = config.SECRET_KEY_PATH
    if path.exists():
        return path.read_bytes()
    key = _secrets_lib.token_bytes(32)
    path.write_bytes(key)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return key


def _get_fernet() -> Fernet:
    global _fernet
    if _fernet is None:
        derived = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=None,
            info=_HKDF_INFO,
        ).derive(_load_master_key())
        _fernet = Fernet(base64.urlsafe_b64encode(derived))
    return _fernet


def is_encrypted(value: str | None) -> bool:
    return bool(value) and value.startswith(PREFIX)


def encrypt_str(plaintext: str) -> str:
    """Encrypt a secret for storage, prefixed for transparent migration."""
    token = _get_fernet().encrypt(plaintext.encode("utf-8"))
    return PREFIX + token.decode("ascii")


def decrypt_stored(value: str | None) -> str:
    """Decrypt a stored secret. Legacy plaintext passes through unchanged so
    callers can migrate lazily; malformed ciphertext raises (failing loud beats
    silently sending a wrong password to an IMAP server)."""
    if value is None:
        return ""
    if not is_encrypted(value):
        return value
    try:
        return _get_fernet().decrypt(value[len(PREFIX):].encode("ascii")).decode(
            "utf-8"
        )
    except InvalidToken:
        raise ValueError(
            "stored secret cannot be decrypted with this device key "
            "(was secret.key replaced?)"
        ) from None
