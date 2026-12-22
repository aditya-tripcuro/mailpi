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


class TokenRejected(Exception):
    """A presented bearer token failed validation for the requested scope.

    ``code`` is one of: ``missing`` (no token presented), ``invalid``,
    ``expired``, ``insufficient_scope``. The message never echoes the
    presented secret. ``label`` is set ONLY for ``insufficient_scope`` — the
    token itself authenticated fine, so audit rows can attribute the
    attempted write to it; rejected/untrusted tokens stay unattributed."""

    def __init__(self, reason: str, code: str = "invalid", label: str | None = None):
        self.reason = reason
        self.code = code
        self.label = label
        super().__init__(reason)


_LAST_USED_MIN_INTERVAL_S = 60


def validate_secret(token: str, scope: str = "read") -> dict:
    """Validate a presented token secret for an MCP stdio caller.

    Same SHA-256-lookup / expiry-purge / scope semantics as the HTTP
    ``auth.bearer_required`` path, but deliberately a separate implementation
    rather than an extraction, so the live HTTP surface keeps its exact
    behavior (rate limiting, bootstrap-token consumption, label-before-
    ratelimit audit ordering) untouched:

    * no rate limiting — the caller is a local spawn trusted by position;
    * bootstrap tokens are NEVER accepted here (bootstrap is the HTTP
      onboarding flow, single-use by design);
    * ``last_used_at`` is bumped at most once a minute per token — cron agents
      poll frequently and the 10k-row audit/usage budget shouldn't churn on
      bookkeeping;
    * the bookkeeping write is best-effort (a busy DB must not fail a valid
      read).

    Validates on EVERY call, so revocation or expiry takes effect inside a
    long-lived stdio session without restarting the client.

    Returns the token view dict. Raises TokenRejected otherwise.
    """
    import sqlite3 as _sq

    if scope not in VALID_SCOPES:
        raise ValueError(f"invalid scope: {scope!r}")
    if not token:
        raise TokenRejected("no token presented", "missing")
    digest = hash_token(token)
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT token_hash, label, scope, created_at, last_used_at, expires_at, note"
            " FROM api_tokens WHERE token_hash=?",
            (digest,),
        ).fetchone()
        if row is None or row["label"] == "bootstrap":
            raise TokenRejected("invalid token", "invalid")
        expires_at = row["expires_at"]
        if expires_at is not None and expires_at <= _now_iso():
            try:
                conn.execute("DELETE FROM api_tokens WHERE token_hash=?", (digest,))
            except sqlite3.OperationalError:
                pass  # purge is opportunistic; the 401 stands regardless
            raise TokenRejected("token expired", "expired")
        if scope == "write" and row["scope"] != "write":
            raise TokenRejected(
                "token scope insufficient: write required (mint a write-scoped "
                "token, or use a read-only flow)", "insufficient_scope",
                label=row["label"],
            )
        try:
            cutoff = (
                datetime.now(timezone.utc) - timedelta(seconds=_LAST_USED_MIN_INTERVAL_S)
            ).isoformat(timespec="seconds")
            if not row["last_used_at"] or row["last_used_at"] < cutoff:
                conn.execute(
                    "UPDATE api_tokens SET last_used_at=? WHERE token_hash=?",
                    (_now_iso(), digest),
                )
        except _sq.OperationalError:
            pass  # best-effort bookkeeping under lock contention
        return _token_view(row)
