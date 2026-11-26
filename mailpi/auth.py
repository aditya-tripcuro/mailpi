import hashlib
import os
import secrets
import threading
import time as _time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

import bcrypt
from fastapi import Depends, HTTPException, Request, status
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from . import config, db

_serializer: URLSafeTimedSerializer | None = None

# --- Per-token rate limiting (Phase 4+ roadmap, Phase 3) -------------------
# In-process sliding-window limiter keyed by token hash. mailpi-web is a
# single uvicorn process so in-process state suffices; FastAPI runs sync
# dependencies in a threadpool, hence the lock. Set MAILPI_RATE_LIMIT_PER_MIN
# to 0 to disable.
_RL_PER_MIN = int(os.environ.get("MAILPI_RATE_LIMIT_PER_MIN", "120"))
_RL_WINDOW = 60.0
_rl_lock = threading.Lock()
_rl_hits: dict[str, deque] = defaultdict(deque)


def _enforce_rate_limit(token_hash: str) -> None:
    """Raise 429 if this token has exceeded MAILPI_RATE_LIMIT_PER_MIN over the
    trailing 60s window."""
    if _RL_PER_MIN <= 0:
        return
    now = _time.monotonic()
    cutoff = now - _RL_WINDOW
    with _rl_lock:
        dq = _rl_hits[token_hash]
        while dq and dq[0] < cutoff:
            dq.popleft()
        if len(dq) >= _RL_PER_MIN:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="rate limit exceeded",
                headers={"Retry-After": "60"},
            )
        dq.append(now)


# --- Login brute-force limiting (per client IP) ------------------------------
# In-memory sliding window of failed login timestamps, keyed by client IP.
# MAILPI_LOGIN_FAIL_LIMIT failures inside MAILPI_LOGIN_LOCKOUT_MIN minutes lock
# further attempts until the window drains. Set the limit to 0 to disable.
LOGIN_FAIL_LIMIT = int(os.environ.get("MAILPI_LOGIN_FAIL_LIMIT", "5"))
LOGIN_LOCKOUT_MIN = float(os.environ.get("MAILPI_LOGIN_LOCKOUT_MIN", "15"))
_login_lock = threading.Lock()
_login_fails: dict[str, deque] = defaultdict(deque)


def login_locked_out(client_ip: str) -> bool:
    """True while ``client_ip`` is locked out after too many failed logins."""
    if LOGIN_FAIL_LIMIT <= 0:
        return False
    now = _time.monotonic()
    cutoff = now - LOGIN_LOCKOUT_MIN * 60.0
    with _login_lock:
        dq = _login_fails[client_ip]
        while dq and dq[0] < cutoff:
            dq.popleft()
        return len(dq) >= LOGIN_FAIL_LIMIT


def record_login_failure(client_ip: str) -> None:
    if LOGIN_FAIL_LIMIT <= 0:
        return
    with _login_lock:
        _login_fails[client_ip].append(_time.monotonic())


def clear_login_failures(client_ip: str) -> None:
    with _login_lock:
        _login_fails.pop(client_ip, None)


def _load_secret_key() -> bytes:
    env_key = os.environ.get("MAILPI_SECRET_KEY")
    if env_key:
        return env_key.encode()
    config.ensure_data_dir()
    path = config.SECRET_KEY_PATH
    if path.exists():
        return path.read_bytes()
    key = secrets.token_bytes(32)
    path.write_bytes(key)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return key


def get_serializer() -> URLSafeTimedSerializer:
    global _serializer
    if _serializer is None:
        _serializer = URLSafeTimedSerializer(_load_secret_key(), salt="mailpi-session")
    return _serializer


def sign_session(username: str) -> str:
    return get_serializer().dumps({"u": username})


def parse_session(token: str) -> Optional[str]:
    try:
        data = get_serializer().loads(token, max_age=config.SESSION_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    if isinstance(data, dict):
        u = data.get("u")
        if isinstance(u, str):
            return u
    return None


def verify_password(password: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(password.encode("utf-8"), hashed.encode("utf-8"))
    except (ValueError, TypeError):
        return False


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def current_user(request: Request) -> Optional[str]:
    cookie = request.cookies.get(config.SESSION_COOKIE)
    if not cookie:
        return None
    return parse_session(cookie)


def require_user(request: Request) -> str:
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=status.HTTP_303_SEE_OTHER, headers={"Location": "/ui/login"})
    return user


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def client_ip(request) -> str:
    """Best-effort client IP for rate limiting and audit.

    With the loopback bind (Tailscale Serve fronting TLS), the real peer
    arrives in X-Forwarded-For — trust that header only when the direct peer
    is loopback so a tailnet client can't spoof it."""
    try:
        peer = request.client.host if request.client else ""
    except Exception:
        peer = ""
    if peer in ("127.0.0.1", "::1"):
        xff = request.headers.get("x-forwarded-for")
        if xff:
            return xff.split(",")[0].strip()[:64]
    return peer[:64]


def bearer_required(scope: str = "read") -> Callable:
    if scope not in ("read", "write"):
        raise ValueError(f"invalid scope: {scope!r}")

    def dep(request: Request) -> dict:
        header = request.headers.get("authorization") or request.headers.get("Authorization")
        if not header or not header.lower().startswith("bearer "):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="missing bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        token = header.split(None, 1)[1].strip()
        if not token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="empty bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        digest = hash_token(token)
        with db.get_conn() as conn:
            row = conn.execute(
                "SELECT token_hash, label, scope, created_at, last_used_at, expires_at "
                "FROM api_tokens WHERE token_hash=?",
                (digest,),
            ).fetchone()
            if row is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="invalid token",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            # Reject (and opportunistically purge) an expired token. expires_at
            # is stored as an ISO-8601 UTC string in the same format as
            # now_iso(), so a lexicographic compare is a valid chronological
            # compare. NULL expires_at == never expires.
            expires_at = row["expires_at"]
            if expires_at is not None and expires_at <= now_iso():
                conn.execute(
                    "DELETE FROM api_tokens WHERE token_hash=?", (digest,)
                )
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="token expired",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            # Stash the token identity for the audit middleware (which logs
            # after the handler, when the response status is known), then
            # apply the per-token rate limit.
            request.state.api_token_label = row["label"]
            _enforce_rate_limit(digest)
            row_scope = row["scope"]
            if scope == "write" and row_scope != "write":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="token scope insufficient: write required",
                )
            conn.execute(
                "UPDATE api_tokens SET last_used_at=? WHERE token_hash=?",
                (now_iso(), digest),
            )
            # The bootstrap token is single-use: consuming it deletes the row
            # and its on-disk copy so a journald/file leak can't persist.
            if row["label"] == "bootstrap":
                purge_bootstrap_token(conn, digest)
            return {
                "token_hash": row["token_hash"],
                "label": row["label"],
                "scope": row_scope,
                "created_at": row["created_at"],
                "last_used_at": row["last_used_at"],
                "expires_at": expires_at,
            }

    return dep


def seed_if_needed(conn) -> Optional[str]:
    """Legacy credential seeding — REMOVED (was a hardcoded default user and
    password). First-run setup now happens via /ui/setup. This function only
    creates the bootstrap API token, written to a 0600 file instead of stdout
    (journald), with a 24h expiry. Returns the plaintext token if newly minted."""
    row = conn.execute("SELECT 1 FROM api_tokens WHERE label=?", ("bootstrap",)).fetchone()
    if row:
        return None
    plaintext = secrets.token_urlsafe(32)
    expires = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO api_tokens(token_hash,label,scope,created_at,last_used_at,expires_at) "
        "VALUES(?,?,?,?,NULL,?)",
        (hash_token(plaintext), "bootstrap", "write", now_iso(), expires),
    )
    return plaintext


def bootstrap_token_path() -> Path:
    return config.DATA_DIR / "bootstrap-token"


def write_bootstrap_token(plaintext: str) -> Path:
    """Persist the bootstrap token to a 0600 file (never stdout/journald)."""
    path = bootstrap_token_path()
    config.ensure_data_dir()
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, plaintext.encode("utf-8"))
    finally:
        os.close(fd)
    return path


def purge_bootstrap_token(conn, token_hash: str) -> None:
    """One-time-use: consume the bootstrap token row and its file."""
    conn.execute("DELETE FROM api_tokens WHERE token_hash=?", (token_hash,))
    try:
        bootstrap_token_path().unlink()
    except OSError:
        pass
