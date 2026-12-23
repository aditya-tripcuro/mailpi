import logging
import secrets as _stdlib_secrets
import sys
import time
import urllib.parse
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request

logging.basicConfig(
    level=logging.INFO,
    stream=sys.stderr,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import __version__, accounts as accounts_mod, auth, branding, config, db
from .api.accounts import router as api_accounts_router
from .api.classify import router as api_classify_router
from .api.entities import router as api_entities_router
from .api.mail import router as api_mail_router
from .ui.routes import router as ui_router

STATIC_DIR = Path(__file__).parent / "static"

log = logging.getLogger("mailpi.main")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    config.ensure_data_dir()
    db.migrate()
    with db.get_conn() as conn:
        token = auth.seed_if_needed(conn)
        if token:
            # Written to a 0600 file, NOT stdout — stdout lands in journald,
            # which is world-readable on some setups. Single-use + 24h expiry.
            path = auth.write_bootstrap_token(token)
            print(f"BOOTSTRAP_TOKEN_FILE={path}", flush=True)
        else:
            # Consume stale bootstrap artifacts: expired token rows, and any
            # leftover file whose row is gone.
            row = conn.execute(
                "SELECT token_hash, expires_at FROM api_tokens WHERE label='bootstrap'"
            ).fetchone()
            if row and row["expires_at"] and row["expires_at"] <= auth.now_iso():
                auth.purge_bootstrap_token(conn, row["token_hash"])
            elif row is None:
                try:
                    auth.bootstrap_token_path().unlink()
                except OSError:
                    pass
    # Generate the sync-hook shared secret if missing. The mbsync.service
    # ExecStartPre/ExecStopPost helper reads this off disk to call the
    # /ui/internal/sync-hook endpoint.
    import os
    import secrets as stdlib_secrets
    hook_path = Path.home() / ".config" / "mailpi" / "sync-hook.token"
    if not hook_path.exists():
        hook_path.parent.mkdir(parents=True, exist_ok=True)
        hook_path.write_text(stdlib_secrets.token_hex(32))
        try:
            os.chmod(hook_path, 0o600)
        except OSError:
            pass
    # Secrets-at-rest migration (upgrade 4): re-encrypt legacy plaintext
    # password files and regen mbsync/himalaya configs so PassCmd uses the
    # decrypting helper. Idempotent.
    try:
        from . import accounts as _accounts

        _accounts.migrate_secrets_and_configs()
    except Exception:
        log.exception("secrets/config migration at startup failed")
    # Trim the body cache if it grew past the configured limits while the
    # service was offline (e.g. config tightened, or unbounded prior version).
    try:
        dropped = db.cache_evict_to_limit()
        if dropped:
            print(f"cache evicted {dropped} rows at startup", flush=True)
    except Exception:
        pass
    # Bound the api_audit log: row cap AND age cap (daily in the maintenance
    # job; this catches growth from a long offline period).
    try:
        db.prune_api_audit()
    except Exception:
        pass
    # Re-attempt webhook deliveries left pending from before a restart.
    # Startup does pending-retry only — never an INBOX scan.
    try:
        import asyncio as _asyncio

        from . import webhooks as _webhooks

        _asyncio.create_task(_webhooks.retry_pending())
    except Exception:
        pass
    yield


class ForceRotationMiddleware(BaseHTTPMiddleware):
    EXEMPT_PREFIXES = ("/static/", "/api/")
    EXEMPT_PATHS = {
        "/ui/login",
        "/ui/logout",
        "/ui/setup",
        "/ui/force_password_change",
        "/healthz",
        "/docs",
        "/redoc",
        "/openapi.json",
        "/manifest.webmanifest",
        "/sw.js",
    }

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if any(path.startswith(p) for p in self.EXEMPT_PREFIXES) or path in self.EXEMPT_PATHS:
            return await call_next(request)

        try:
            with db.get_conn() as conn:
                has_user = db.get_setting(conn, "ui_username")
                must_change = db.get_setting(conn, "ui_password_must_change") == "1"
        except Exception:
            has_user, must_change = True, False

        # First-run: no user configured yet — everything else waits for setup.
        if not has_user:
            return RedirectResponse(url="/ui/setup", status_code=303)

        if must_change and auth.current_user(request):
            return RedirectResponse(url="/ui/force_password_change", status_code=303)
        return await call_next(request)


class DocsAuthMiddleware(BaseHTTPMiddleware):
    """The auto-generated API docs enumerate every endpoint — session-gate
    them instead of leaving FastAPI's default public exposure."""

    PATHS = {"/docs", "/redoc", "/openapi.json"}

    async def dispatch(self, request: Request, call_next):
        if request.url.path in self.PATHS and not auth.current_user(request):
            return Response("authentication required", status_code=401)
        return await call_next(request)


class ApiAuditMiddleware(BaseHTTPMiddleware):
    """One api_audit row per /api/ request — method, path, status, source IP,
    and the bearer-token label that bearer_required stashed on request.state.
    Implemented as middleware because bearer_required, a pre-handler
    dependency, never sees the response status. /api/health is exempt so
    uptime pollers don't flood the audit log."""

    EXEMPT = {"/api/health"}

    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/api/") and request.url.path not in self.EXEMPT:
            try:
                db.record_api_audit(
                    token_label=getattr(request.state, "api_token_label", None),
                    method=request.method,
                    path=request.url.path,
                    status=response.status_code,
                    at=auth.now_iso(),
                    source_ip=auth.client_ip(request),
                )
            except Exception:
                pass
        return response


class CsrfMiddleware:
    """Double-submit CSRF protection for cookie-authenticated /ui/ POSTs.

    The token rides either the ``X-Mailpi-CSRF`` header (HTMX — set globally
    via hx-headers on <body>) or a ``csrf_token`` form field (native forms —
    static/csrf.js stamps every form). Both are compared against the
    ``mailpi_csrf`` cookie with a constant-time compare.

    /api/* is bearer-authenticated and /ui/internal/* uses a shared file
    token, so neither is cookie-CSRF-able and both are exempt. Raw ASGI (not
    BaseHTTPMiddleware) so the request body can be buffered, inspected, and
    replayed without breaking downstream form parsing."""

    COOKIE = config.CSRF_COOKIE
    FIELD = "csrf_token"
    HEADER = "x-mailpi-csrf"
    EXEMPT_PREFIXES = ("/static/", "/api/", "/ui/internal/")
    EXEMPT_PATHS = {"/healthz", "/docs", "/redoc", "/openapi.json"}

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers", [])
        }
        cookie_token = _parse_cookie(headers.get("cookie", ""), self.COOKIE)
        state = scope.setdefault("state", {})
        state["csrf_token"] = cookie_token

        send_wrapped = send
        if not cookie_token:
            # First visit: mint the cookie and add it to this response. The
            # token is also exposed via scope state so templates rendered on
            # this same request can embed it (no chicken-and-egg).
            cookie_token = _stdlib_secrets.token_hex(32)
            state["csrf_token"] = cookie_token
            send_wrapped = _CookieAddingSend(
                send, f"{self.COOKIE}={cookie_token}; Path=/; SameSite=Lax"
            )

        if scope["method"] == "POST" and not self._exempt(scope.get("path", "")):
            ok = False
            submitted = headers.get(self.HEADER, "")
            if submitted and cookie_token:
                ok = _stdlib_secrets.compare_digest(submitted, cookie_token)
            elif cookie_token and "application/x-www-form-urlencoded" in headers.get(
                "content-type", ""
            ):
                # No header — fall back to the csrf_token form field. Buffer
                # the urlencoded body, inspect it, then replay it for the app.
                body = await _drain_body(receive)
                field = urllib.parse.parse_qs(
                    body.decode("utf-8", "replace"), keep_blank_values=True
                ).get(self.FIELD, [""])[0]
                ok = bool(field) and _stdlib_secrets.compare_digest(field, cookie_token)

                # A receive() callable that serves the buffered body (an async
                # generator is NOT a valid ASGI receive — it must be awaited).
                messages: list[Message] = [
                    {"type": "http.request", "body": body, "more_body": False},
                    {"type": "http.disconnect"},
                ]
                idx = 0

                async def _replay() -> Message:
                    nonlocal idx
                    msg = messages[min(idx, len(messages) - 1)]
                    idx += 1
                    return msg

                receive = _replay
            if not ok:
                resp = b"CSRF token missing or invalid. Reload the page and try again."
                await send_wrapped(
                    {
                        "type": "http.response.start",
                        "status": 403,
                        "headers": [
                            (b"content-type", b"text/plain; charset=utf-8"),
                            (b"content-length", str(len(resp)).encode()),
                        ],
                    }
                )
                await send_wrapped({"type": "http.response.body", "body": resp})
                return

        await self.app(scope, receive, send_wrapped)

    def _exempt(self, path: str) -> bool:
        return (
            any(path.startswith(p) for p in self.EXEMPT_PREFIXES)
            or path in self.EXEMPT_PATHS
        )


async def _drain_body(receive: Receive) -> bytes:
    """Read the full request body from an ASGI receive channel."""
    chunks: list[bytes] = []
    while True:
        message = await receive()
        chunks.append(message.get("body", b""))
        if not message.get("more_body"):
            break
    return b"".join(chunks)


class _CookieAddingSend:
    """send() wrapper that appends one Set-Cookie header on response start."""

    def __init__(self, send: Send, cookie: str):
        self._send = send
        self._cookie = cookie.encode("latin-1")

    async def __call__(self, message: Message) -> None:
        if message["type"] == "http.response.start":
            message.setdefault("headers", [])
            message["headers"] = list(message["headers"]) + [
                (b"set-cookie", self._cookie)
            ]
        await self._send(message)


def _parse_cookie(header: str, name: str) -> str:
    for part in header.split(";"):
        k, _, v = part.strip().partition("=")
        if k == name:
            return v
    return ""


app = FastAPI(
    title="Mailpi",
    version=__version__,
    description=(
        "mailpi HTTP API — bearer-auth JSON mail operations for agents over "
        "the tailnet. Mint per-agent keys with bin/mailpi-token or /ui/settings."
    ),
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

# --- Agent-friendly error envelope (upgrade 9) ------------------------------
# /api/* errors come back as {"error": {"code", "message"}, "detail": "..."} —
# the structured envelope for agents, plus the legacy top-level `detail` key
# the web UI's compose.js already parses. UI paths keep plain `detail`.

_STATUS_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    413: "payload_too_large",
    422: "invalid_request",
    429: "rate_limited",
    500: "internal_error",
    502: "upstream_error",
    503: "unavailable",
}


def _envelope_detail(detail) -> str:
    if isinstance(detail, dict):
        inner = detail.get("detail") or detail.get("error") or ""
        return str(inner) if not isinstance(inner, dict) else str(detail)
    return str(detail)


from fastapi.exceptions import RequestValidationError  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from starlette.exceptions import HTTPException as StarletteHTTPException  # noqa: E402


async def _maybe_envelope(request: Request, exc) -> JSONResponse:
    headers = getattr(exc, "headers", None) or {}
    if not request.url.path.startswith("/api/"):
        return JSONResponse({"detail": getattr(exc, "detail", "error")},
                            status_code=getattr(exc, "status_code", 500),
                            headers=headers)
    code = _STATUS_CODES.get(getattr(exc, "status_code", 500), "error")
    detail = getattr(exc, "detail", "error")
    if isinstance(detail, dict) and detail.get("error"):
        code = str(detail["error"])
    message = _envelope_detail(detail)
    return JSONResponse(
        {"error": {"code": code, "message": message}, "detail": detail},
        status_code=getattr(exc, "status_code", 500),
        headers=headers,
    )


@app.exception_handler(StarletteHTTPException)
async def _api_http_exception_handler(request: Request, exc):
    # Registered on the Starlette BASE class: unmatched-route 404s raise
    # starlette.HTTPException, handler-raised ones fastapi.HTTPException —
    # a fastapi.HTTPException key alone misses the former (MRO lookup).
    return await _maybe_envelope(request, exc)


@app.exception_handler(RequestValidationError)
async def _api_validation_handler(request: Request, exc: RequestValidationError):
    if not request.url.path.startswith("/api/"):
        return JSONResponse({"detail": exc.errors()}, status_code=422)
    message = "; ".join(
        f"{'.'.join(str(loc) for loc in err.get('loc', []))}: {err.get('msg', '')}"
        for err in exc.errors()[:5]
    )
    return JSONResponse(
        {
            "error": {"code": "invalid_request", "message": message},
            "detail": exc.errors(),
        },
        status_code=422,
    )
app.add_middleware(ForceRotationMiddleware)
app.add_middleware(DocsAuthMiddleware)
app.add_middleware(ApiAuditMiddleware)
app.add_middleware(CsrfMiddleware)

STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

app.include_router(ui_router, prefix="/ui")
app.include_router(api_accounts_router, prefix="/api")
app.include_router(api_mail_router, prefix="/api")
app.include_router(api_entities_router, prefix="/api")
app.include_router(api_classify_router, prefix="/api")


@app.get("/")
def root(request: Request):
    user = auth.current_user(request)
    if not user:
        return RedirectResponse(url="/ui/login", status_code=303)
    return RedirectResponse(url="/ui/inbox", status_code=303)


@app.get("/manifest.webmanifest")
def manifest():
    data = {
        "name": branding.BRAND_FULL,
        "short_name": branding.PRODUCT_NAME,
        "description": branding.TAGLINE,
        "id": "/",
        "start_url": "/ui/inbox",
        "scope": "/",
        "display": "standalone",
        "background_color": branding.BACKGROUND_COLOR,
        "theme_color": branding.THEME_COLOR,
        "icons": [
            {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/static/icons/icon-maskable-192.png", "sizes": "192x192", "type": "image/png", "purpose": "maskable"},
            {"src": "/static/icons/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ],
    }
    return JSONResponse(data, media_type="application/manifest+json", headers={"Cache-Control": "no-cache"})


@app.get("/sw.js")
def service_worker():
    src = (STATIC_DIR / "sw.js").read_text(encoding="utf-8")
    src = src.replace("__MAILPI_VERSION__", __version__)
    return Response(src, media_type="text/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/healthz")
def healthz():
    return {"ok": True}


_STARTED_AT = time.time()


@app.get("/api/health")
def api_health(request: Request):
    """Minimal always (uptime checks need no auth); detailed when a session
    user is signed in. Agents get the same detail via `bin/mailpi-storage --json`."""
    import time as _time

    base = {
        "ok": True,
        "version": __version__,
        "uptime_s": int(_time.time() - _STARTED_AT),
    }
    if not auth.current_user(request):
        return base
    from . import maintenance as _maintenance

    try:
        report = _maintenance.storage_report()
    except Exception:
        log.exception("health: storage report failed")
        return base
    base.update(
        {
            "mail_total_bytes": report["mail_total_bytes"],
            "accounts": report["accounts"],
            "db": {
                "bytes": report["db"]["bytes"],
                "fragmentation": report["db"]["fragmentation"],
                "vacuum_reclaimable_bytes": report["db"]["vacuum_reclaimable_bytes"],
            },
            "disk_free_bytes": report["disk"]["free_bytes"],
            "webhook_queue": report["webhook_queue"],
            "llm_spend_today_usd": report["llm_spend_today_usd"],
            "sync": [
                {"name": a["name"], "status": a.get("status"),
                 "last_synced_at": a.get("last_synced_at")}
                for a in accounts_mod.list_accounts()
            ],
        }
    )
    return base


@app.get("/api/index-status")
def api_index_status(_token: dict = Depends(auth.bearer_required("read"))):
    """Search-index freshness for agents: per-account watermark lag, newest
    indexed_at vs newest INBOX file mtime, the last incremental-index run
    record (success or error — the sync hook only *schedules* indexing), and
    any recorded sync-hook delivery failure. The freshness gate agents check
    before trusting a windowed search result."""
    from . import maintenance as _maintenance

    return _maintenance.index_status()
