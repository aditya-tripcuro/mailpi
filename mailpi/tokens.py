"""Shared API-token logic — mint / list / revoke / expiry GC.

One implementation behind every surface that issues bearer tokens: the
``/ui/settings`` page, the ``bin/mailpi-token`` CLI, and (future) an
``/api/tokens`` endpoint. Tokens are persisted only as a SHA-256 hex digest;
the plaintext is returned exactly once, at mint time, and never stored.

Kept deliberately dependency-light — stdlib + ``mailpi.db`` only, NOT
``mailpi.auth`` — so ``bin/mailpi-token`` can run under the system Python
without pulling in FastAPI / bcrypt / itsdangerous.
"""
import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone

from . import db

TOKEN_PREFIX_LEN = 12
VALID_SCOPES = ("read", "write")

# 4-64 hex chars — a SHA-256 digest is 64; a UI/CLI prefix is shorter.
_PREFIX_RE = re.compile(r"[0-9a-f]{4,64}")


def _now_iso() -> str:
    """UTC, seconds precision — byte-identical format to ``auth.now_iso()``,
    so ``expires_at`` strings sort chronologically under a plain compare."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def hash_token(token: str) -> str:
    """SHA-256 hex digest. MUST stay identical to ``auth.hash_token`` — the
    same digest is what ``auth.bearer_required`` looks up on every request."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _token_view(row) -> dict:
    """Row → safe view dict (no secret material)."""
    return {
        "hash_prefix": row["token_hash"][:TOKEN_PREFIX_LEN],
        "label": row["label"],
        "scope": row["scope"],
        "created_at": row["created_at"],
        "last_used_at": row["last_used_at"],
        "expires_at": row["expires_at"],
        "note": row["note"],
    }


def mint(
    label: str,
    scope: str = "read",
    *,
    ttl_seconds: int | None = None,
    note: str | None = None,
) -> dict:
    """Create a token and persist its hash. Returns a view dict that ALSO
    carries the one-time ``plaintext`` — show it to the caller once, never
    store it.

    ``ttl_seconds`` > 0 sets an expiry; otherwise the token never expires.
    Raises ``ValueError`` on an empty label or an invalid scope.
    """
    label = (label or "").strip()
    scope = (scope or "read").strip().lower()
    if not label:
        raise ValueError("label required")
    if scope not in VALID_SCOPES:
        raise ValueError("scope must be 'read' or 'write'")

    plaintext = secrets.token_urlsafe(32)
    digest = hash_token(plaintext)
    created_at = _now_iso()
    expires_at: str | None = None
    if ttl_seconds is not None and int(ttl_seconds) > 0:
        expiry = datetime.now(timezone.utc) + timedelta(seconds=int(ttl_seconds))
        expires_at = expiry.isoformat(timespec="seconds")
    note = (note or "").strip() or None

    with db.get_conn() as conn:
        conn.execute(
            "INSERT INTO api_tokens"
            "(token_hash, label, scope, created_at, last_used_at, expires_at, note) "
            "VALUES(?,?,?,?,NULL,?,?)",
            (digest, label, scope, created_at, expires_at, note),
        )

    return {
        "plaintext": plaintext,
        "hash_prefix": digest[:TOKEN_PREFIX_LEN],
        "label": label,
        "scope": scope,
        "created_at": created_at,
        "last_used_at": None,
        "expires_at": expires_at,
        "note": note,
    }


def list_tokens() -> list[dict]:
    """All tokens, newest first. Never includes plaintext."""
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT token_hash, label, scope, created_at, last_used_at, "
            "expires_at, note FROM api_tokens ORDER BY created_at DESC"
        ).fetchall()
        return [_token_view(r) for r in rows]


def revoke(hash_prefix: str) -> int:
    """Delete every token whose hash starts with ``hash_prefix``. Returns the
    number deleted. Raises ``ValueError`` if the prefix is not 4-64 hex chars
    (defensive — the value flows in from a URL path / CLI arg)."""
    hp = (hash_prefix or "").strip().lower()
    if not _PREFIX_RE.fullmatch(hp):
        raise ValueError("invalid token prefix (expect 4-64 hex chars)")
    with db.get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM api_tokens WHERE token_hash LIKE ?", (hp + "%",)
        )
        return cur.rowcount or 0


def revoke_label(label: str) -> int:
    """Delete every token carrying this exact label (e.g. one agent's keys).
    Returns the number deleted."""
    label = (label or "").strip()
    if not label:
        raise ValueError("label required")
    with db.get_conn() as conn:
        cur = conn.execute("DELETE FROM api_tokens WHERE label=?", (label,))
        return cur.rowcount or 0


def gc_expired() -> int:
    """Delete every token whose expiry has passed. Returns the number deleted.
    ``bearer_required`` already purges an expired token when it is presented;
    this sweeps the ones that simply go stale unused."""
    with db.get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM api_tokens "
            "WHERE expires_at IS NOT NULL AND expires_at <= ?",
            (_now_iso(),),
        )
        return cur.rowcount or 0
