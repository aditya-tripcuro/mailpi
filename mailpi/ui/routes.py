import asyncio
import html as _html
import json
import logging
import re
import secrets as _secrets
import shutil
import subprocess
from datetime import datetime, timezone
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from .. import accounts as accounts_mod
from .. import __version__, branding
from .. import auth, config, db, himalaya, intelligence, maildir
from .. import search as search_mod
from .. import sanitize as sanitize_mod
from .. import tokens, webhooks
from .. import entities as entities_mod

router = APIRouter()
log = logging.getLogger("mailpi.ui.routes")
TEMPLATES_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def _csrf_token(request) -> str:
    """Per-request CSRF token for hx-headers / hidden inputs. Set by
    main.CsrfMiddleware on scope state; falls back to the cookie."""
    try:
        tok = getattr(request.state, "csrf_token", "") or ""
    except Exception:
        tok = ""
    return tok or request.cookies.get(config.CSRF_COOKIE, "")


templates.env.globals["csrf_token"] = _csrf_token
templates.env.globals["brand"] = branding
templates.env.globals["mailpi_version"] = __version__


def _himalaya_detail(exc: Exception) -> str:
    """Sanitized one-line detail for himalaya failures shown in UI error
    responses/banners — full stderr stays in the server log."""
    raw = str(exc or "").strip()
    if not raw:
        return "upstream mail operation failed"
    safe = raw.replace(str(Path.home()), "~")
    log.warning("himalaya failed: %s", safe[:500])
    return (safe.splitlines()[-1] or safe)[:300]


def _friendly_mail_error(exc: Exception) -> str:
    """Human-friendly inbox banner text for common himalaya failures."""
    text = str(exc or "")
    upper = text.upper()
    if "THROTTLED" in upper:
        return ("Gmail is rate-limiting this account (too many requests in a "
                "short time). It recovers on its own — try again in a minute.")
    if "TIMEOUT" in upper or "TIMED OUT" in upper:
        return "The mail server timed out. Try again in a moment."
    if "AUTHENTICATIONFAILED" in upper or "INVALID CREDENTIALS" in upper:
        return ("Mail server rejected the login for this account — "
                "check its saved password on the Accounts page.")
    return ("Couldn't load this folder from the mail server. "
            "It usually recovers on the next sync.")


class _HimalayaHTTPError(HTTPException):
    pass


def _set_session_cookie(resp: RedirectResponse, username: str) -> None:
    token = auth.sign_session(username)
    resp.set_cookie(
        key=config.SESSION_COOKIE,
        value=token,
        max_age=config.SESSION_MAX_AGE,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
    )


def _require_session(request: Request) -> str | RedirectResponse:
    user = auth.current_user(request)
    if not user:
        return RedirectResponse(url="/ui/login", status_code=303)
    return user


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request, error: str | None = None):
    return templates.TemplateResponse(
        request, "login.html", {"error": error}
    )


@router.post("/login")
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
):
    ip = auth.client_ip(request)
    if auth.login_locked_out(ip):
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "Too many failed attempts. Try again in a few minutes."},
            status_code=429,
        )

    with db.get_conn() as conn:
        stored_user = db.get_setting(conn, "ui_username")
        stored_hash = db.get_setting(conn, "ui_password_hash")
        must_change = db.get_setting(conn, "ui_password_must_change") == "1"

    if not stored_user or not stored_hash or username != stored_user or not auth.verify_password(password, stored_hash):
        auth.record_login_failure(ip)
        try:
            db.record_api_audit(
                token_label="ui:login-failed",
                method="POST",
                path="/ui/login",
                status=401,
                at=auth.now_iso(),
                source_ip=ip,
            )
        except Exception:
            pass
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "Invalid username or password."},
            status_code=401,
        )

    auth.clear_login_failures(ip)
    target = "/ui/force_password_change" if must_change else "/ui/inbox"
    resp = RedirectResponse(url=target, status_code=303)
    _set_session_cookie(resp, stored_user)
    return resp


# ---------------------------------------------------------------------------
# /ui/setup — first-run credential creation. Replaces an old hardcoded seed
# login: the app now ships with NO credentials until the operator completes
# this one-time form.
# ---------------------------------------------------------------------------


def _setup_pending() -> bool:
    with db.get_conn() as conn:
        return not db.get_setting(conn, "ui_username")


@router.get("/setup", response_class=HTMLResponse)
def setup_form(request: Request, error: str | None = None):
    if not _setup_pending():
        return RedirectResponse(url="/ui/login", status_code=303)
    return templates.TemplateResponse(request, "setup.html", {"error": error})


@router.post("/setup")
async def setup_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    confirm_password: str = Form(...),
):
    if not _setup_pending():
        return RedirectResponse(url="/ui/login", status_code=303)

    username = username.strip()
    err: str | None = None
    if not username or len(username) > 64 or any(c.isspace() for c in username):
        err = "Username must be 1-64 characters with no spaces."
    elif len(password) < 8:
        err = "Password must be at least 8 characters."
    elif password != confirm_password:
        err = "Passwords do not match."

    if err:
        return templates.TemplateResponse(
            request, "setup.html", {"error": err}, status_code=400
        )

    with db.get_conn() as conn:
        db.set_setting(conn, "ui_username", username)
        db.set_setting(conn, "ui_password_hash", auth.hash_password(password))
    log.info("first-run setup completed for user %r", username)
    return RedirectResponse(url="/ui/login", status_code=303)


@router.get("/force_password_change", response_class=HTMLResponse)
def force_pw_form(request: Request, error: str | None = None):
    user = auth.current_user(request)
    if not user:
        return RedirectResponse(url="/ui/login", status_code=303)
    return templates.TemplateResponse(
        request,
        "force_password_change.html",
        {"error": error, "username": user},
    )


@router.post("/force_password_change")
def force_pw_submit(
    request: Request,
    new_password: str = Form(...),
    confirm_password: str = Form(...),
):
    user = auth.current_user(request)
    if not user:
        return RedirectResponse(url="/ui/login", status_code=303)

    err: str | None = None
    if len(new_password) < 8:
        err = "Password must be at least 8 characters."
    elif new_password != confirm_password:
        err = "Passwords do not match."

    if err:
        return templates.TemplateResponse(
            request,
            "force_password_change.html",
            {"error": err, "username": user},
            status_code=400,
        )

    with db.get_conn() as conn:
        db.set_setting(conn, "ui_password_hash", auth.hash_password(new_password))
        db.delete_setting(conn, "ui_password_must_change")

    return RedirectResponse(url="/ui/inbox", status_code=303)


@router.post("/logout")
def logout():
    resp = RedirectResponse(url="/ui/login", status_code=303)
    resp.delete_cookie(config.SESSION_COOKIE, path="/")
    return resp


# ---------------------------------------------------------------------------
# /ui/accounts — server-rendered account management with HTMX row swaps.
# ---------------------------------------------------------------------------


def _empty_account(alias: bool = False) -> dict:
    return {
        "name": "",
        "email": "",
        "display_name": "",
        "imap_host": "",
        "imap_port": 993,
        "smtp_host": "",
        "smtp_port": 465,
        "alias_of": None,
        "is_default": False,
        "status": "pending",
        "last_synced_at": None,
        "_alias_mode": bool(alias),
    }


def _real_accounts() -> list[dict]:
    return [a for a in accounts_mod.list_accounts() if not a.get("alias_of")]


def _sort_for_display(accounts: list[dict]) -> list[dict]:
    by_name = {a["name"]: a for a in accounts}
    parents = sorted(
        [a for a in accounts if not a.get("alias_of")], key=lambda a: a["name"]
    )
    aliases_by_parent: dict[str, list[dict]] = {}
    orphans: list[dict] = []
    for a in accounts:
        parent = a.get("alias_of")
        if not parent:
            continue
        if parent in by_name:
            aliases_by_parent.setdefault(parent, []).append(a)
        else:
            orphans.append(a)
    out: list[dict] = []
    for p in parents:
        out.append(p)
        for child in sorted(
            aliases_by_parent.get(p["name"], []), key=lambda a: a["name"]
        ):
            out.append(child)
    out.extend(sorted(orphans, key=lambda a: a["name"]))
    return out


def _form_to_kwargs(
    name: str,
    email: str,
    display_name: str,
    imap_host: str,
    imap_port: str,
    smtp_host: str,
    smtp_port: str,
    is_default: str | None,
    password: str | None,
    alias_of: str | None = None,
) -> tuple[dict, dict]:
    """Return (account_view, kwargs_for_add) — kwargs may include password."""
    try:
        imap_port_i = int(imap_port) if imap_port else 0
    except (TypeError, ValueError):
        imap_port_i = 0
    try:
        smtp_port_i = int(smtp_port) if smtp_port else 0
    except (TypeError, ValueError):
        smtp_port_i = 0
    is_default_b = bool(is_default)
    alias_parent = (alias_of or "").strip() or None

    view = {
        "name": (name or "").strip(),
        "email": (email or "").strip(),
        "display_name": (display_name or "").strip(),
        "imap_host": (imap_host or "").strip(),
        "imap_port": imap_port_i,
        "smtp_host": (smtp_host or "").strip(),
        "smtp_port": smtp_port_i,
        "alias_of": alias_parent,
        "is_default": is_default_b,
        "status": "pending",
        "last_synced_at": None,
        "_alias_mode": alias_parent is not None,
    }
    kwargs = {
        "name": view["name"],
        "email": view["email"],
        "display_name": view["display_name"],
        "imap_host": view["imap_host"],
        "imap_port": view["imap_port"],
        "smtp_host": view["smtp_host"],
        "smtp_port": view["smtp_port"],
        "is_default": view["is_default"],
    }
    if password is not None:
        kwargs["password"] = password
    return view, kwargs


@router.get("/accounts", response_class=HTMLResponse)
def accounts_index(request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    accounts = _sort_for_display(accounts_mod.list_accounts())
    return templates.TemplateResponse(
        request,
        "accounts.html",
        {"accounts": accounts, "user": user, "active_nav": "accounts"},
    )


@router.get("/accounts/new", response_class=HTMLResponse)
def accounts_new_form(request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    return templates.TemplateResponse(
        request,
        "_account_form.html",
        {
            "account": _empty_account(alias=False),
            "mode": "new",
            "error": None,
            "post_url": "/ui/accounts",
            "method": "post",
            "parents": _real_accounts(),
        },
    )


@router.get("/accounts/new-alias", response_class=HTMLResponse)
def accounts_new_alias_form(request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    return templates.TemplateResponse(
        request,
        "_account_form.html",
        {
            "account": _empty_account(alias=True),
            "mode": "new",
            "error": None,
            "post_url": "/ui/accounts",
            "method": "post",
            "parents": _real_accounts(),
        },
    )


@router.post("/accounts")
async def accounts_create(
    request: Request,
    name: str = Form(...),
    email: str = Form(...),
    display_name: str = Form(""),
    password: str = Form(""),
    imap_host: str = Form(""),
    imap_port: str = Form("993"),
    smtp_host: str = Form(""),
    smtp_port: str = Form("465"),
    is_default: str | None = Form(None),
    alias_of: str | None = Form(None),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    view, kwargs = _form_to_kwargs(
        name,
        email,
        display_name,
        imap_host,
        imap_port,
        smtp_host,
        smtp_port,
        is_default,
        password if password else None,
        alias_of=alias_of,
    )
    is_alias_submit = view["alias_of"] is not None
    try:
        if is_alias_submit:
            account = await accounts_mod.add_alias(
                name=view["name"],
                parent_name=view["alias_of"],
                alias_email=view["email"],
                display_name=view["display_name"],
                smtp_host=view["smtp_host"] or None,
                smtp_port=view["smtp_port"] or None,
                smtp_password=password or None,
            )
        else:
            if not view["imap_host"] or not view["imap_port"]:
                raise accounts_mod.AccountValidationError(
                    "IMAP host and port are required for real mailboxes"
                )
            if not password:
                raise accounts_mod.AccountValidationError("Password is required")
            account = await accounts_mod.add_account(**kwargs)
    except (accounts_mod.AccountValidationError, ValueError) as e:
        log.warning(
            "account create failed: name=%r email=%r alias=%s imap=%s:%s smtp=%s:%s pw_len=%d err=%s",
            view.get("name"), view.get("email"), is_alias_submit,
            view.get("imap_host"), view.get("imap_port"),
            view.get("smtp_host"), view.get("smtp_port"), len(password or ""), e,
        )
        return templates.TemplateResponse(
            request,
            "_account_form.html",
            {
                "account": view,
                "mode": "new",
                "error": str(e),
                "post_url": "/ui/accounts",
                "method": "post",
                "parents": _real_accounts(),
            },
            status_code=422,
        )

    resp = templates.TemplateResponse(
        request,
        "_account_row.html",
        {"account": account},
    )
    resp.headers["HX-Trigger"] = "account-saved"
    return resp


@router.get("/accounts/{name}/edit", response_class=HTMLResponse)
def accounts_edit_form(name: str, request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    account = accounts_mod.get_account(name)
    if account is None:
        raise HTTPException(status_code=404, detail="account not found")
    account = dict(account)
    account["_alias_mode"] = account.get("alias_of") is not None
    return templates.TemplateResponse(
        request,
        "_account_form.html",
        {
            "account": account,
            "mode": "edit",
            "error": None,
            "post_url": f"/ui/accounts/{name}",
            "method": "post",
            "parents": _real_accounts(),
        },
    )


@router.post("/accounts/{name}")
async def accounts_update(
    name: str,
    request: Request,
    email: str = Form(...),
    display_name: str = Form(""),
    password: str = Form(""),
    imap_host: str = Form(""),
    imap_port: str = Form("993"),
    smtp_host: str = Form(""),
    smtp_port: str = Form("465"),
    is_default: str | None = Form(None),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    existing = accounts_mod.get_account(name)
    if existing is None:
        raise HTTPException(status_code=404, detail="account not found")

    is_alias = existing.get("alias_of") is not None
    view, _ = _form_to_kwargs(
        name,
        email,
        display_name,
        imap_host,
        imap_port,
        smtp_host,
        smtp_port,
        is_default,
        None,
        alias_of=existing.get("alias_of"),
    )
    view["_alias_mode"] = is_alias

    update_fields: dict = {
        "email": view["email"],
        "display_name": view["display_name"],
        "smtp_host": view["smtp_host"] or existing["smtp_host"],
        "smtp_port": view["smtp_port"] or existing["smtp_port"],
    }
    if not is_alias:
        update_fields["imap_host"] = view["imap_host"]
        update_fields["imap_port"] = view["imap_port"]
        update_fields["is_default"] = view["is_default"]
    if password:
        update_fields["password"] = password

    try:
        account = await accounts_mod.update_account(name, **update_fields)
    except (accounts_mod.AccountValidationError, ValueError) as e:
        return templates.TemplateResponse(
            request,
            "_account_form.html",
            {
                "account": view,
                "mode": "edit",
                "error": str(e),
                "post_url": f"/ui/accounts/{name}",
                "method": "post",
                "parents": _real_accounts(),
            },
            status_code=422,
        )

    resp = templates.TemplateResponse(
        request,
        "_account_row.html",
        {"account": account},
    )
    resp.headers["HX-Trigger"] = "account-saved"
    return resp


@router.put("/accounts/{name}")
async def accounts_update_put(
    name: str,
    request: Request,
    email: str = Form(...),
    display_name: str = Form(""),
    password: str = Form(""),
    imap_host: str = Form(""),
    imap_port: str = Form("993"),
    smtp_host: str = Form(""),
    smtp_port: str = Form("465"),
    is_default: str | None = Form(None),
):
    return await accounts_update(
        name,
        request,
        email=email,
        display_name=display_name,
        password=password,
        imap_host=imap_host,
        imap_port=imap_port,
        smtp_host=smtp_host,
        smtp_port=smtp_port,
        is_default=is_default,
    )


@router.post("/accounts/{name}/delete")
async def accounts_delete(name: str, request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    if accounts_mod.get_account(name) is None:
        raise HTTPException(status_code=404, detail="account not found")
    await accounts_mod.delete_account(name)
    # Empty body + outerHTML swap → row removed.
    return Response(status_code=200, content="", media_type="text/html")


@router.post("/accounts/{name}/default")
async def accounts_set_default(name: str, request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    if accounts_mod.get_account(name) is None:
        raise HTTPException(status_code=404, detail="account not found")
    try:
        await accounts_mod.update_account(name, is_default=True)
    except (accounts_mod.AccountValidationError, ValueError) as e:
        raise HTTPException(status_code=422, detail=str(e))
    accounts = _sort_for_display(accounts_mod.list_accounts())
    return templates.TemplateResponse(
        request,
        "accounts.html",
        {"accounts": accounts, "user": user, "_inner_only": True},
    )


# ---------------------------------------------------------------------------
# /ui/inbox — three-pane unified inbox.
# ---------------------------------------------------------------------------

_PAGE_SIZE = 50

# Query translation is defined once in mailpi.himalaya so the UI, HTTP API,
# and MCP server share a single implementation. The UI keeps its own handling
# of an untranslatable query (render empty) — see the _TRANSLATE_DROP checks
# in the inbox/list routes below.
_translate_query = himalaya.translate_query
_TRANSLATE_DROP = himalaya.TRANSLATE_DROP
_IMG_HTTP_SRC = re.compile(r'(<img\b[^>]*?\s)src\s*=\s*"(https?://[^"]*)"', re.IGNORECASE)
_IMG_HTTP_SRC_SQ = re.compile(r"(<img\b[^>]*?\s)src\s*=\s*'(https?://[^']*)'", re.IGNORECASE)
_SCRIPT_BLOCK = re.compile(r"<script\b[^>]*>.*?</script\s*>", re.IGNORECASE | re.DOTALL)


# ---------------------------------------------------------------------------
# Attachment helpers (plan §2.5.5).
# ---------------------------------------------------------------------------


def _human_size(n: int | float) -> str:
    """Render a byte count as a short human-readable string."""
    try:
        size = float(n)
    except (TypeError, ValueError):
        return "?"
    if size < 1024:
        return f"{int(size)} B"
    units = ["KB", "MB", "GB", "TB"]
    for unit in units:
        size /= 1024.0
        if size < 1024:
            # 1 decimal for KB+, but trim trailing .0 for whole numbers.
            if abs(size - int(size)) < 0.05:
                return f"{int(size)} {unit}"
            return f"{size:.1f} {unit}"
    return f"{size:.1f} PB"


_ATTACH_ICONS = {
    "image": "\U0001F5BC",  # framed picture
    "pdf": "\U0001F4C4",   # page with curl
    "text": "\U0001F4C3",  # page
    "generic": "\U0001F4CE",  # paperclip
}


def _attachment_kind(content_type: str) -> str:
    ct = (content_type or "").lower().split(";", 1)[0].strip()
    if ct.startswith("image/"):
        return "image"
    if ct == "application/pdf":
        return "pdf"
    if ct.startswith("text/"):
        return "text"
    return "generic"


def _attachment_view(att: dict) -> dict:
    """Adapter: himalaya attachment dict -> template view-model."""
    cid = str(att.get("cid") or "")
    ctype = str(att.get("content_type") or "application/octet-stream")
    kind = _attachment_kind(ctype)
    return {
        "filename": str(att.get("filename") or "attachment"),
        "content_type": ctype,
        "size": int(att.get("size") or 0),
        "size_human": _human_size(att.get("size") or 0),
        "cid": cid,
        "kind": kind,
        "icon": _ATTACH_ICONS.get(kind, _ATTACH_ICONS["generic"]),
        "previewable": kind in ("image", "pdf", "text"),
    }


def _default_account() -> str | None:
    accounts = accounts_mod.list_accounts()
    if not accounts:
        return None
    for a in accounts:
        if a.get("is_default"):
            return a["name"]
    return accounts[0]["name"]


def _envelope_field(env: dict, *keys: str, default: str = "") -> str:
    for k in keys:
        v = env.get(k)
        if isinstance(v, str) and v:
            return v
        if isinstance(v, dict):
            for sub in ("name", "addr", "address", "email"):
                sv = v.get(sub)
                if isinstance(sv, str) and sv:
                    return sv
        if isinstance(v, list) and v:
            first = v[0]
            if isinstance(first, str):
                return first
            if isinstance(first, dict):
                for sub in ("name", "addr", "address", "email"):
                    sv = first.get(sub)
                    if isinstance(sv, str) and sv:
                        return sv
    return default


def _parse_date(value) -> datetime | None:
    if not value:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            pass
        try:
            return parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
    return None


def _relative_date(value) -> str:
    dt = _parse_date(value)
    if dt is None:
        return str(value or "")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    delta = now - dt
    secs = int(delta.total_seconds())
    if secs < 60:
        return "now"
    if secs < 3600:
        return f"{secs // 60}m ago"
    if secs < 86400:
        return f"{secs // 3600}h ago"
    if secs < 86400 * 7:
        return f"{secs // 86400}d ago"
    if dt.year == now.year:
        return dt.strftime("%b %d")
    return dt.strftime("%Y-%m-%d")


def _flag_set(env: dict) -> set[str]:
    flags = env.get("flags") or env.get("flag") or []
    if isinstance(flags, dict):
        flags = list(flags.keys())
    if isinstance(flags, str):
        flags = [flags]
    return {str(f).lower() for f in flags or []}


def _envelope_view(env: dict) -> dict:
    flags = _flag_set(env)
    return {
        "id": str(env.get("id") or env.get("internal_id") or env.get("uid") or ""),
        "from_name": _envelope_field(env, "from_name") or _envelope_field(env, "from"),
        "from_addr": _envelope_field(env, "from_addr", "from_email"),
        "subject": env.get("subject") or "",
        "date_rel": _relative_date(env.get("date") or env.get("internal_date")),
        "is_unread": ("seen" not in flags),
        "is_flagged": ("flagged" in flags or "starred" in flags),
    }


def _format_addr(value) -> str:
    if not value:
        return ""
    if isinstance(value, str):
        name, addr = parseaddr(value)
        if name and addr:
            return f"{name} <{addr}>"
        return addr or value
    if isinstance(value, dict):
        name = value.get("name") or ""
        addr = value.get("addr") or value.get("address") or value.get("email") or ""
        if name and addr:
            return f"{name} <{addr}>"
        return addr or name or ""
    if isinstance(value, list):
        return ", ".join(filter(None, (_format_addr(v) for v in value)))
    return str(value)


def _message_view(msg: dict) -> dict:
    headers = msg.get("headers") or {}
    if isinstance(headers, list):
        h = {}
        for entry in headers:
            if isinstance(entry, dict):
                k = entry.get("name") or entry.get("key")
                v = entry.get("value")
                if k and v:
                    h[k.lower()] = v
        headers = h
    elif isinstance(headers, dict):
        headers = {k.lower(): v for k, v in headers.items()}

    def hget(*keys):
        for k in keys:
            v = headers.get(k.lower()) if headers else None
            if v:
                return v
            v = msg.get(k)
            if v:
                return v
        return None

    return {
        "id": str(msg.get("id") or msg.get("uid") or ""),
        "subject": hget("subject") or msg.get("subject") or "",
        "from_display": _format_addr(hget("from") or msg.get("from")),
        "to_display": _format_addr(hget("to") or msg.get("to")),
        "cc_display": _format_addr(hget("cc") or msg.get("cc")),
        "date_display": str(hget("date") or msg.get("date") or ""),
    }


def _extract_body(msg: dict) -> tuple[str, bool]:
    html_b = msg.get("html_body")
    if isinstance(html_b, str) and html_b.strip():
        return html_b, True
    text_b = msg.get("text_body")
    if isinstance(text_b, str) and text_b:
        return text_b, False
    body = msg.get("body") or msg.get("content") or ""
    if isinstance(body, dict):
        h = body.get("html") or body.get("text/html")
        if isinstance(h, str) and h.strip():
            return h, True
        t = body.get("plain") or body.get("text") or body.get("text/plain") or ""
        if isinstance(t, str):
            return t, False
    if isinstance(body, str):
        if "<html" in body.lower() or "<body" in body.lower() or "<div" in body.lower():
            return body, True
        return body, False
    return "", False


def _block_remote_images(html_body: str) -> str:
    out = _SCRIPT_BLOCK.sub("", html_body)
    out = _IMG_HTTP_SRC.sub(r'\1src="" data-src="\2"', out)
    out = _IMG_HTTP_SRC_SQ.sub(r"\1src='' data-src='\2'", out)
    return out


_BODY_CSS = (
    "body{font-family:system-ui,-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;"
    "color:#202124;background:#fff;margin:12px;line-height:1.5;font-size:14px}"
    "a{color:#1a73e8}img{max-width:100%;height:auto}"
    "pre{white-space:pre-wrap;word-break:break-word}"
    "blockquote{border-left:3px solid #dadce0;padding-left:12px;color:#5f6368;margin:8px 0}"
    "table{border-collapse:collapse}"
)


def _wrap_doc(inner: str) -> str:
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<base target='_blank'>"
        f"<style>{_BODY_CSS}</style></head><body>" + inner + "</body></html>"
    )


def _build_srcdoc_sanitized(
    msg: dict, allow_remote_images: bool
) -> tuple[str, int, str, bool]:
    """Run the message body through bleach + remote-image policy.

    Returns (srcdoc, blocked_image_count, raw_html_for_view_raw, is_html).
    For text/plain bodies the srcdoc is a <pre>; blocked_image_count is 0;
    raw_html_for_view_raw is the escaped text wrapped in <pre>.
    """
    body, is_html = _extract_body(msg)
    if is_html:
        cleaned, n_blocked = sanitize_mod.sanitize_html(body, allow_remote_images)
        return _wrap_doc(cleaned), n_blocked, body, True
    inner = "<pre>" + _html.escape(body) + "</pre>"
    return _wrap_doc(inner), 0, body, False


def _build_srcdoc(msg: dict) -> str:
    """Backwards-compat: text-only fallback srcdoc (no image policy)."""
    doc, _, _, _ = _build_srcdoc_sanitized(msg, allow_remote_images=False)
    return doc


def _presets(reference: str) -> dict:
    return {
        "summarize": (
            f"Using the mailpi tools, read message {reference} and summarize "
            "the key asks and decisions in 5 bullets or fewer."
        ),
        "draft_reply": (
            f"Using the mailpi tools, read message {reference} and draft a "
            "concise reply. Match my usual tone. Do not send — return the draft for review."
        ),
        "action_items": (
            f"Using the mailpi tools, read message {reference} and extract "
            "action items as a checklist with owner + due date when stated."
        ),
        "custom": (
            f"Using the mailpi tools, read message {reference} and …"
        ),
    }


def _curl_example(request: Request, account: str, message_id: str) -> str:
    host = request.url.hostname or "127.0.0.1"
    port = request.url.port
    scheme = request.url.scheme or "https"
    base = f"{scheme}://{host}" + (f":{port}" if port else "")
    return (
        f'curl -H "Authorization: Bearer $MAILPI_TOKEN" '
        f'"{base}/api/messages/{message_id}?account={account}"'
    )


_STANDARD_FOLDERS = ["INBOX", "Starred", "Sent", "Drafts", "Trash", "Spam"]


async def _folders_for_account(account_name: str) -> list[dict]:
    """Best-effort list of folders for the left tree.

    Returns a sorted list with standard folders first (in the canonical order
    above) and any extra top-level folders after. Failures fall back to just
    INBOX so the UI always renders.
    """
    try:
        raw = await himalaya.list_folders(account_name)
    except himalaya.HimalayaError:
        return [{"name": "INBOX"}]
    names: list[str] = []
    for f in raw or []:
        if isinstance(f, dict):
            n = f.get("name") or f.get("path")
        else:
            n = str(f)
        if n and n not in names:
            names.append(n)
    if not names:
        names = ["INBOX"]
    by_lower = {n.lower(): n for n in names}
    ordered: list[str] = []
    for std in _STANDARD_FOLDERS:
        if std.lower() in by_lower:
            ordered.append(by_lower[std.lower()])
    extras = sorted([n for n in names if n not in ordered])
    return [{"name": n} for n in ordered + extras]


def _account_unreads(account_names: list[str]) -> dict[str, int]:
    """Per-account INBOX unread counts, computed off the local Maildir — no
    IMAP round-trips. Maildir semantics: everything in ``INBOX/new`` is
    unread; ``INBOX/cur`` entries are unread when their ``:2,`` info string
    lacks the ``S`` (seen) flag. Aliases share the parent Maildir, so they
    naturally report the parent's count when their own dir exists, 0 when
    it doesn't."""
    counts: dict[str, int] = {}
    mail_root = config.MAIL_ROOT
    for name in account_names:
        inbox = mail_root / name / "INBOX"
        n = 0
        try:
            new_dir = inbox / "new"
            if new_dir.is_dir():
                for p in new_dir.iterdir():
                    if p.is_file():
                        n += 1
            cur_dir = inbox / "cur"
            if cur_dir.is_dir():
                for p in cur_dir.iterdir():
                    if not p.is_file():
                        continue
                    name_str = p.name
                    if ":2," in name_str:
                        if "S" not in name_str.split(":2,", 1)[1]:
                            n += 1
                    else:
                        n += 1  # no info part yet — treated as unseen
        except OSError:
            continue
        counts[name] = n
    return counts


def _thread_row_view(thread: dict) -> dict:
    """Adapter: thread dict -> envelope-row variant used by _envelope_row.html."""
    participants = thread.get("participants") or []
    if len(participants) > 3:
        from_label = ", ".join(participants[:3]) + f", +{len(participants) - 3}"
    else:
        from_label = ", ".join(participants) or "(unknown)"
    date_rel = _relative_date(thread.get("date"))
    return {
        "is_thread": True,
        "thrid": thread.get("thrid") or "",
        "thrid_kind": thread.get("thrid_kind") or "subject",
        "count": int(thread.get("count") or 1),
        "id": (thread.get("envelope_ids") or [""])[-1],
        "envelope_ids": thread.get("envelope_ids") or [],
        "from_name": from_label,
        "from_addr": "",
        "subject": thread.get("subject") or "",
        "snippet": thread.get("snippet") or "",
        "date_rel": date_rel,
        "is_unread": bool(int(thread.get("unread_count") or 0) > 0),
        "is_flagged": False,
    }


def _envelope_row_view(env: dict) -> dict:
    base = _envelope_view(env)
    base["is_thread"] = False
    base["thrid"] = None
    base["count"] = 1
    return base


def _is_gmail_selected(selected: str | None) -> bool:
    if not selected:
        return False
    return himalaya.is_gmail_account(accounts_mod.get_account(selected))


@router.get("/inbox", response_class=HTMLResponse)
async def inbox_index(
    request: Request,
    account: str | None = Query(None),
    folder: str = Query("INBOX"),
    q: str | None = Query(None),
    threaded: bool = Query(False),
    category: str | None = Query(None),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    accounts = accounts_mod.list_accounts()
    selected = account or _default_account()
    envelopes_view: list[dict] = []
    has_more = False
    inbox_error: str | None = None
    translated_q = _translate_query(q)
    if translated_q is _TRANSLATE_DROP:
        # User typed a query that didn't translate cleanly — render empty
        # rather than silently falling back to the unfiltered inbox.
        translated_q = None
        unfiltered_skip = True
    else:
        unfiltered_skip = False
    search_dropped = bool(q) and unfiltered_skip
    if selected and accounts_mod.get_account(selected) and not unfiltered_skip:
        try:
            raw = await himalaya.list_envelopes(
                account=selected, folder=folder, page=1, size=_PAGE_SIZE, query=translated_q
            )
            if threaded and _is_gmail_selected(selected):
                threads = himalaya.group_by_thread(raw or [])
                rows: list[dict] = []
                for t in threads:
                    if int(t.get("count") or 1) > 1:
                        rows.append(_thread_row_view(t))
                    else:
                        envs = t.get("_envelopes") or []
                        if envs:
                            rows.append(_envelope_row_view(envs[0]))
                envelopes_view = rows
            else:
                envelopes_view = [
                    _envelope_row_view(e) for e in (raw or []) if isinstance(e, dict)
                ]
            if category:
                allowed_ids = db.messages_in_category(selected, category)
                envelopes_view = [
                    e for e in envelopes_view if str(e.get("id") or "") in allowed_ids
                ]
            has_more = len(envelopes_view) >= _PAGE_SIZE
        except himalaya.UnsupportedQueryError as e:
            # Defense in depth: the drop pre-check above should make this
            # unreachable, but a query must never degrade silently or 500.
            envelopes_view = []
            inbox_error = f"That search query can't be applied here: {e}"
        except himalaya.HimalayaError as e:
            envelopes_view = []
            inbox_error = _friendly_mail_error(e)
            log.warning("inbox load failed for %s/%s: %s", selected, folder,
                        _himalaya_detail(e))
    account_folders: dict[str, list[dict]] = {}
    trash_folder: str | None = None
    if selected and accounts_mod.get_account(selected):
        account_folders[selected] = await _folders_for_account(selected)
        try:
            trash_folder = await himalaya.find_folder(selected, "trash")
        except himalaya.HimalayaError:
            trash_folder = None
    is_trash_folder = bool(trash_folder) and folder == trash_folder
    return templates.TemplateResponse(
        request,
        "inbox.html",
        {
            "user": user,
            "active_nav": "inbox",
            "accounts": accounts,
            "selected_account": selected,
            "selected_folder": folder,
            "q": q or "",
            "search_dropped": search_dropped,
            "inbox_error": inbox_error,
            "envelopes": envelopes_view,
            "account": selected or "",
            "folder": folder,
            "page": 1,
            "next_page": 2,
            "has_more": has_more,
            "threaded": threaded,
            "threading_available": _is_gmail_selected(selected),
            "account_folders": account_folders,
            "account_unreads": _account_unreads([a["name"] for a in accounts]),
            "trash_folder": trash_folder or "",
            "is_trash_folder": is_trash_folder,
            "categories": db.list_categories(),
            "category_counts": db.category_counts(selected) if selected else {},
            "selected_category": category or "",
        },
    )


@router.get("/inbox/folders", response_class=HTMLResponse)
async def inbox_folders(
    request: Request,
    account: str = Query(...),
):
    """HTMX partial: folder list for one account, used to lazy-expand the tree."""
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    if accounts_mod.get_account(account) is None:
        raise HTTPException(status_code=404, detail="account not found")
    folders = await _folders_for_account(account)
    accounts = accounts_mod.list_accounts()
    return templates.TemplateResponse(
        request,
        "_account_tree.html",
        {
            "user": user,
            "accounts": accounts,
            "selected_account": account,
            "selected_folder": "INBOX",
            "account_folders": {account: folders},
            "account_unreads": _account_unreads([a["name"] for a in accounts]),
        },
    )


@router.post("/inbox/empty-trash", response_class=HTMLResponse)
async def inbox_empty_trash(
    request: Request,
    account: str = Query(...),
    folder: str = Query(...),
):
    """Cookie-session helper: empty the trash and re-render the envelope list.
    Calls find_folder + flag-deleted + expunge_folder (same logic as
    /api/folders/{folder}/empty)."""
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    if accounts_mod.get_account(account) is None:
        raise HTTPException(status_code=404, detail="account not found")
    try:
        trash = await himalaya.find_folder(account, "trash")
    except himalaya.HimalayaError as e:
        raise HTTPException(status_code=502, detail=_himalaya_detail(e))
    if not trash:
        raise HTTPException(
            status_code=422, detail=f"no trash folder found in {account}"
        )
    if folder != trash:
        raise HTTPException(
            status_code=403,
            detail=f"empty only allowed on trash folder ({trash!r})",
        )
    try:
        # Drain fully — a large trash now actually empties (upgrade 5).
        await himalaya.drain_trash(account=account, folder=folder)
    except himalaya.HimalayaError as e:
        raise HTTPException(status_code=502, detail=_himalaya_detail(e))
    # Re-render the envelope list partial.
    try:
        raw = await himalaya.list_envelopes(
            account=account, folder=folder, page=1, size=_PAGE_SIZE
        )
    except himalaya.HimalayaError:
        raw = []
    envelopes_view = [
        _envelope_row_view(e) for e in (raw or []) if isinstance(e, dict)
    ]
    has_more = len(envelopes_view) >= _PAGE_SIZE
    return templates.TemplateResponse(
        request,
        "_envelope_list.html",
        {
            "envelopes": envelopes_view,
            "account": account,
            "folder": folder,
            "page": 1,
            "next_page": 2,
            "has_more": has_more,
            "q": "",
            "threaded": False,
        },
    )


@router.get("/inbox/envelopes", response_class=HTMLResponse)
async def inbox_envelopes(
    request: Request,
    account: str = Query(...),
    folder: str = Query("INBOX"),
    page: int = Query(1, ge=1),
    q: str | None = Query(None),
    threaded: bool = Query(False),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    if accounts_mod.get_account(account) is None:
        raise HTTPException(status_code=404, detail="account not found")
    translated_q = _translate_query(q)
    if translated_q is _TRANSLATE_DROP:
        # Same short-circuit as inbox_index: don't silently fall back to the
        # unfiltered inbox when a query couldn't translate. The template now
        # explains WHY the list is empty (upgrade 8).
        return templates.TemplateResponse(
            request,
            "_envelope_list.html",
            {
                "envelopes": [],
                "account": account,
                "folder": folder,
                "page": page,
                "next_page": page + 1,
                "has_more": False,
                "q": q or "",
                "search_dropped": True,
                "threaded": threaded,
            },
        )
    try:
        raw = await himalaya.list_envelopes(
            account=account, folder=folder, page=page, size=_PAGE_SIZE, query=translated_q
        )
    except himalaya.UnsupportedQueryError as e:
        raise HTTPException(status_code=422, detail=f"unsupported query: {e}")
    except himalaya.HimalayaError as e:
        raise HTTPException(status_code=502, detail=_himalaya_detail(e))
    if threaded and _is_gmail_selected(account):
        threads = himalaya.group_by_thread(raw or [])
        rows: list[dict] = []
        for t in threads:
            if int(t.get("count") or 1) > 1:
                rows.append(_thread_row_view(t))
            else:
                envs = t.get("_envelopes") or []
                if envs:
                    rows.append(_envelope_row_view(envs[0]))
        envelopes_view = rows
    else:
        envelopes_view = [
            _envelope_row_view(e) for e in (raw or []) if isinstance(e, dict)
        ]
    has_more = len(envelopes_view) >= _PAGE_SIZE
    return templates.TemplateResponse(
        request,
        "_envelope_list.html",
        {
            "envelopes": envelopes_view,
            "account": account,
            "folder": folder,
            "page": page,
            "next_page": page + 1,
            "has_more": has_more,
            "q": q or "",
            "search_dropped": False,
            "threaded": threaded,
        },
    )


@router.get("/thread/{thrid}/preview", response_class=HTMLResponse)
async def thread_preview(
    thrid: str,
    request: Request,
    account: str = Query(...),
    folder: str = Query("INBOX"),
):
    """HTMX partial: render an expanded thread view in the right pane.

    Latest message rendered open (full body). Older messages rendered as a
    collapsed strip with a 'expand' affordance that hx-gets
    /ui/message/{id}/body and replaces the strip's body slot.
    """
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    if accounts_mod.get_account(account) is None:
        raise HTTPException(status_code=404, detail="account not found")
    try:
        raw = await himalaya.list_envelopes(
            account=account, folder=folder, page=1, size=200
        )
    except himalaya.HimalayaError as e:
        raise HTTPException(status_code=502, detail=_himalaya_detail(e))
    threads = himalaya.group_by_thread(raw or [])
    match = next((t for t in threads if t.get("thrid") == thrid), None)
    if match is None:
        raise HTTPException(status_code=404, detail="unknown thread")
    envs = list(match.get("_envelopes") or [])
    envs.sort(key=lambda e: str(e.get("date") or e.get("internal_date") or ""))
    if not envs:
        raise HTTPException(status_code=404, detail="empty thread")

    # Build header/snippet view for collapsed older items.
    items: list[dict] = []
    for env in envs:
        view = _envelope_view(env)
        view["from_display"] = _format_addr(env.get("from"))
        view["snippet"] = env.get("snippet") or ""
        items.append(view)
    latest_env = envs[-1]
    try:
        latest_raw = await himalaya.read_message(
            account=account,
            message_id=str(latest_env.get("id") or ""),
            folder=folder,
        )
    except himalaya.HimalayaError:
        latest_raw = {}
    latest_message = _message_view(latest_raw if isinstance(latest_raw, dict) else {})
    latest_message["id"] = latest_message["id"] or str(latest_env.get("id") or "")
    latest_body_html = _build_srcdoc(latest_raw if isinstance(latest_raw, dict) else {})

    older_items = items[:-1]
    return templates.TemplateResponse(
        request,
        "_thread_view.html",
        {
            "user": user,
            "thrid": thrid,
            "thrid_kind": match.get("thrid_kind"),
            "subject": match.get("subject") or "",
            "account": account,
            "folder": folder,
            "count": int(match.get("count") or 1),
            "older": older_items,
            "latest": {
                "envelope": items[-1],
                "message": latest_message,
                "body_html": latest_body_html,
            },
        },
    )


# ---------------------------------------------------------------------------
# /ui/message/{id}* — message read view + assistant rail.
# ---------------------------------------------------------------------------


def _from_addr_from_msg(raw: dict) -> str:
    """Pull the bare email address out of a himalaya message dict."""
    headers = raw.get("headers") if isinstance(raw, dict) else None
    if isinstance(headers, list):
        h = {}
        for entry in headers:
            if isinstance(entry, dict):
                k = entry.get("name") or entry.get("key")
                v = entry.get("value")
                if k and v:
                    h[k.lower()] = v
        headers = h
    elif isinstance(headers, dict):
        headers = {k.lower(): v for k, v in headers.items()}
    else:
        headers = {}
    candidate = headers.get("from") if headers else None
    if not candidate and isinstance(raw, dict):
        candidate = raw.get("from")
    if isinstance(candidate, dict):
        candidate = (
            candidate.get("addr") or candidate.get("address")
            or candidate.get("email") or ""
        )
    if isinstance(candidate, list) and candidate:
        first = candidate[0]
        if isinstance(first, dict):
            candidate = (
                first.get("addr") or first.get("address")
                or first.get("email") or ""
            )
        else:
            candidate = str(first)
    if not isinstance(candidate, str):
        candidate = ""
    _, addr = parseaddr(candidate)
    return (addr or "").strip().lower()


async def _render_message(
    request: Request,
    user: str,
    message_id: str,
    account: str,
    folder: str,
    standalone: bool,
    view: str = "rendered",
    hide_images: int = 0,
):
    log.info(
        "ui_render_message: account=%s id=%s folder=%s standalone=%s view=%s hide_images=%s",
        account, message_id, folder, standalone, view, hide_images,
    )
    if accounts_mod.get_account(account) is None:
        log.warning("ui_render_message: unknown account=%s", account)
        raise HTTPException(status_code=404, detail="account not found")

    view_mode = "raw" if (view or "").lower() == "raw" else "rendered"
    hide_images_once = bool(hide_images)

    # Try the rendered-body cache. Cache key encodes everything that varies
    # the srcdoc output: account, folder, id, allow_images, view. We don't
    # know `from_addr` (needed for is_image_blocked) without parsing the
    # message — but we DO have a cached `from_addr` per row. Two-step check:
    # (1) look up the entry for both allow_images keys; (2) pick the one
    # whose stored from_addr agrees with the requested mode.
    cached_used = None
    for allow_flag in (True, False):
        key = db.cache_key(account, folder, message_id, allow_flag, view_mode)
        hit = db.cache_get(key)
        if hit is None:
            continue
        from_addr_c = (hit.get("from_addr") or "").lower()
        sender_blocked_c = bool(from_addr_c) and db.is_image_blocked(from_addr_c)
        wants_allow_c = not (sender_blocked_c or hide_images_once)
        if wants_allow_c == allow_flag:
            cached_used = hit
            cached_used["_from_addr"] = from_addr_c
            cached_used["_allow"] = allow_flag
            cached_used["_sender_blocked"] = sender_blocked_c
            break

    if cached_used is not None:
        import json as _json_mod
        srcdoc = cached_used["srcdoc"]
        if isinstance(srcdoc, bytes):
            srcdoc = srcdoc.decode("utf-8", errors="replace")
        blocked_image_count = int(cached_used["blocked_count"])
        from_addr = cached_used["_from_addr"]
        is_sender_blocked = cached_used["_sender_blocked"]
        allow_remote_images = cached_used["_allow"]
        try:
            attachments_view = _json_mod.loads(cached_used["attachments_json"])
        except Exception:
            attachments_view = []
        # We still need a `message` view dict for the headers. Cheapest is
        # to refetch — but that defeats the cache. We instead synthesized
        # a stub from the cache row at write time (subject/from/to/date
        # serialized into attachments_json's sibling); for now, do a quick
        # re-fetch ONLY when there's no header in the cache. Header sizes
        # are tiny; cache stores them inline by extending attachments_json
        # to a top-level wrapper. See _cache_payload below.
        msg_headers = attachments_view.get("_headers") if isinstance(attachments_view, dict) else None
        atts = attachments_view.get("_attachments") if isinstance(attachments_view, dict) else attachments_view
        if not isinstance(atts, list):
            atts = []
        message = msg_headers or {"id": message_id, "subject": "", "from_display": "",
                                  "to_display": "", "cc_display": "", "date_display": ""}
        message["id"] = message.get("id") or message_id
        reference = f"mailpi:{account}:{message_id}"
        ctx = {
            "user": user,
            "active_nav": "inbox",
            "standalone": standalone,
            "message": message,
            "body_html": srcdoc,
            "srcdoc": srcdoc,
            "raw_body": "",
            "view_mode": view_mode,
            "blocked_image_count": blocked_image_count,
            "from_addr": from_addr,
            "is_sender_blocked": is_sender_blocked,
            "hide_images_once": hide_images_once,
            "allow_remote_images": allow_remote_images,
            "reference": reference,
            "default_prompt": _presets(reference)["summarize"],
            "presets": _presets(reference),
            "curl_example": _curl_example(request, account, message_id),
            "account": account,
            "folder": folder,
            "attachments": atts,
        }
        if standalone:
            partial = templates.get_template("message.html").render({**ctx, "request": request, "standalone": False})
            ctx["message_partial"] = partial
        resp = templates.TemplateResponse(request, "message.html", ctx)
        resp.headers["Cache-Control"] = f"private, max-age={config.CACHE_BROWSER_MAX_AGE}"
        resp.headers["X-Mailpi-Cache"] = "hit"
        return resp

    # Cache miss — full pipeline.
    try:
        raw = await himalaya.read_message(
            account=account, message_id=message_id, folder=folder
        )
    except himalaya.HimalayaError as e:
        log.warning("ui_render_message himalaya error: %s", e.stderr)
        raise HTTPException(status_code=502, detail=_himalaya_detail(e))
    except Exception as e:
        log.exception("ui_render_message wrapper failed: account=%s id=%s", account, message_id)
        raise HTTPException(status_code=500, detail=str(e))
    if isinstance(raw, dict):
        log.info(
            "ui_render_message wrapper keys=%s text_body_len=%d html_body_len=%d",
            list(raw.keys()),
            len(raw.get("text_body", "") or ""),
            len(raw.get("html_body", "") or ""),
        )
    else:
        log.warning("ui_render_message wrapper non-dict: type=%s", type(raw).__name__)
    raw_dict = raw if isinstance(raw, dict) else {}
    message = _message_view(raw_dict)
    message["id"] = message["id"] or message_id

    from_addr = _from_addr_from_msg(raw_dict)
    is_sender_blocked = bool(from_addr) and db.is_image_blocked(from_addr)
    allow_remote_images = not (is_sender_blocked or hide_images_once)

    body_str, is_html_body = _extract_body(raw_dict)

    if view_mode == "raw":
        srcdoc = _wrap_doc(sanitize_mod.view_raw(body_str))
        blocked_image_count = 0
    else:
        srcdoc, blocked_image_count, _, _ = _build_srcdoc_sanitized(
            raw_dict, allow_remote_images=allow_remote_images
        )
    log.info(
        "ui_render_message: srcdoc_len=%d blocked=%d sender_blocked=%s allow=%s",
        len(srcdoc), blocked_image_count, is_sender_blocked, allow_remote_images,
    )
    reference = f"mailpi:{account}:{message_id}"
    attachments_raw = raw_dict.get("attachments") or []
    attachments_view = [_attachment_view(a) for a in attachments_raw if isinstance(a, dict)]
    ctx = {
        "user": user,
        "active_nav": "inbox",
        "standalone": standalone,
        "message": message,
        "body_html": srcdoc,  # legacy key kept for any old templates
        "srcdoc": srcdoc,
        "raw_body": body_str,
        "view_mode": view_mode,
        "blocked_image_count": blocked_image_count,
        "from_addr": from_addr,
        "is_sender_blocked": is_sender_blocked,
        "hide_images_once": hide_images_once,
        "allow_remote_images": allow_remote_images,
        "reference": reference,
        "default_prompt": _presets(reference)["summarize"],
        "presets": _presets(reference),
        "curl_example": _curl_example(request, account, message_id),
        "account": account,
        "folder": folder,
        "attachments": attachments_view,
    }
    if standalone:
        partial = templates.get_template("message.html").render({**ctx, "request": request, "standalone": False})
        ctx["message_partial"] = partial

    # Populate the cache. We store the rendered srcdoc + attachments + a
    # small header stub so a subsequent hit can render without re-fetching.
    if view_mode != "raw":
        import json as _json_mod
        wrapper = {
            "_headers": {
                "id": message.get("id"),
                "subject": message.get("subject"),
                "from_display": message.get("from_display"),
                "to_display": message.get("to_display"),
                "cc_display": message.get("cc_display"),
                "date_display": message.get("date_display"),
            },
            "_attachments": attachments_view,
        }
        try:
            db.cache_put(
                db.cache_key(account, folder, message_id, allow_remote_images, view_mode),
                account=account,
                message_id=message_id,
                srcdoc=srcdoc.encode("utf-8") if isinstance(srcdoc, str) else srcdoc,
                blocked_count=int(blocked_image_count or 0),
                attachments_json=_json_mod.dumps(wrapper),
                from_addr=from_addr or None,
            )
        except Exception:
            log.exception("cache_put failed: account=%s id=%s", account, message_id)

    resp = templates.TemplateResponse(request, "message.html", ctx)
    resp.headers["Cache-Control"] = f"private, max-age={config.CACHE_BROWSER_MAX_AGE}"
    resp.headers["X-Mailpi-Cache"] = "miss"
    return resp


@router.get("/message/{message_id}", response_class=HTMLResponse)
async def message_page(
    message_id: str,
    request: Request,
    account: str = Query(...),
    folder: str = Query("INBOX"),
    view: str = Query("rendered"),
    hide_images: int = Query(0),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    return await _render_message(
        request, user, message_id, account, folder, standalone=True,
        view=view, hide_images=hide_images,
    )


@router.get("/message/{message_id}/preview", response_class=HTMLResponse)
async def message_preview(
    message_id: str,
    request: Request,
    account: str = Query(...),
    folder: str = Query("INBOX"),
    view: str = Query("rendered"),
    hide_images: int = Query(0),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    return await _render_message(
        request, user, message_id, account, folder, standalone=False,
        view=view, hide_images=hide_images,
    )


@router.get("/message/{message_id}/body", response_class=HTMLResponse)
async def message_body(
    message_id: str,
    request: Request,
    account: str = Query(...),
    folder: str = Query("INBOX"),
    view: str = Query("rendered"),
    hide_images: int = Query(0),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    if accounts_mod.get_account(account) is None:
        raise HTTPException(status_code=404, detail="account not found")
    try:
        raw = await himalaya.read_message(
            account=account, message_id=message_id, folder=folder
        )
    except himalaya.HimalayaError as e:
        raise HTTPException(status_code=502, detail=_himalaya_detail(e))
    raw_dict = raw if isinstance(raw, dict) else {}
    from_addr = _from_addr_from_msg(raw_dict)
    is_sender_blocked = bool(from_addr) and db.is_image_blocked(from_addr)
    allow = not (is_sender_blocked or bool(hide_images))
    if (view or "").lower() == "raw":
        body_str, _ = _extract_body(raw_dict)
        return HTMLResponse(_wrap_doc(sanitize_mod.view_raw(body_str)))
    srcdoc, _, _, _ = _build_srcdoc_sanitized(raw_dict, allow_remote_images=allow)
    return HTMLResponse(srcdoc)


# ---------------------------------------------------------------------------
# /ui/message/{id}/attachments/{cid} — cookie-authed attachment mirror.
#
# Browsers can't add Authorization: Bearer headers to <img>/<embed>/anchor
# loads, so we expose a parallel route that uses the session cookie and serves
# the same bytes as the bearer-authed /api/messages/.../attachments/... route.
# ---------------------------------------------------------------------------


@router.get("/message/{message_id}/attachments/{cid}")
async def ui_message_attachment(
    message_id: str,
    cid: str,
    request: Request,
    account: str = Query(..., min_length=1),
    folder: str = Query("INBOX"),
    disposition: str | None = Query(None),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    if accounts_mod.get_account(account) is None:
        raise HTTPException(status_code=404, detail="account not found")
    try:
        ctype, payload, filename = await himalaya.get_attachment(
            account=account, message_id=message_id, cid=cid, folder=folder,
        )
    except himalaya.HimalayaError as e:
        raise HTTPException(status_code=502, detail=_himalaya_detail(e))
    except KeyError:
        raise HTTPException(status_code=404, detail="attachment not found")
    requested = (disposition or "").strip().lower() or None
    if requested in ("inline", "attachment"):
        disp = requested
    else:
        ct_lower = (ctype or "").lower().split(";", 1)[0].strip()
        is_previewable = (
            ct_lower.startswith("image/")
            or ct_lower.startswith("text/")
            or ct_lower == "application/pdf"
        )
        disp = "inline" if is_previewable else "attachment"
    safe_name = (filename or "attachment").replace('"', "")
    return Response(
        content=payload,
        media_type=ctype or "application/octet-stream",
        headers={"Content-Disposition": f'{disp}; filename="{safe_name}"'},
    )


# ---------------------------------------------------------------------------
# /ui/senders/* — per-sender image-block toggle. Post-Phase-4 the default is
# "show images." The blocked_image_senders table is the opt-out list.
# Cookie-session protected. Mutating routes return 204 so HTMX can re-fetch.
# ---------------------------------------------------------------------------


@router.get("/senders", response_class=HTMLResponse)
def senders_index(request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    return templates.TemplateResponse(
        request,
        "blocked_senders.html",
        {
            "user": user,
            "active_nav": "settings",
            "blocked": db.list_blocked_image_senders(),
        },
    )


@router.post("/senders/block")
def senders_block(request: Request, addr: str = Form(...)):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    norm = (addr or "").strip().lower()
    if not norm or "@" not in norm:
        raise HTTPException(status_code=422, detail="invalid sender address")
    db.block_sender_images(norm)
    return Response(status_code=204)


@router.post("/senders/unblock")
def senders_unblock(request: Request, addr: str = Form(...)):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    norm = (addr or "").strip().lower()
    if not norm:
        raise HTTPException(status_code=422, detail="invalid sender address")
    db.unblock_sender_images(norm)
    return Response(status_code=204)


# Legacy routes — old bookmarks. Return 410 Gone so callers stop using them.
@router.post("/senders/trust")
def senders_trust_deprecated(request: Request):
    raise HTTPException(status_code=410, detail="deprecated; default is show-images")


@router.post("/senders/untrust")
def senders_untrust_deprecated(request: Request):
    raise HTTPException(status_code=410, detail="deprecated; default is show-images")


# ---------------------------------------------------------------------------
# /ui/search — global full-text search over the local FTS5 index. Distinct
# from the inbox topbar search (which is himalaya, single-folder, day-granular):
# this spans every account + folder and matches inside message bodies. Hits are
# opened by reading the .eml straight off disk (himalaya maildir ids aren't
# stable) — see search.read_hit / the /ui/search/open route below.
# ---------------------------------------------------------------------------


def _safe_snippet(snippet: str) -> str:
    """Make an FTS snippet safe to render with |safe.

    The snippet is raw email body text (attacker-controlled) with our
    ``<mark>``/``</mark>`` highlight delimiters inserted. Escape everything, then
    restore ONLY the two mark tags — so real body markup stays inert while the
    highlight renders. ``<mark>`` carries no attributes, so this is XSS-safe."""
    s = _html.escape(snippet or "")
    return s.replace("&lt;mark&gt;", "<mark>").replace("&lt;/mark&gt;", "</mark>")


def _search_hit_view(hit: dict) -> dict:
    """Shape a raw search hit for the results template + build its open URL."""
    from urllib.parse import urlencode

    open_qs = urlencode(
        {
            "account": hit.get("account") or "",
            "disk_folder": hit.get("disk_folder") or "",
            "maildir_key": hit.get("maildir_key") or "",
            "rfc822_id": hit.get("rfc822_id") or "",
        }
    )
    return {
        "account": hit.get("account") or "",
        "folder": hit.get("folder") or "",
        "from": _format_addr(hit.get("from")) or (hit.get("from") or ""),
        "subject": hit.get("subject") or "(no subject)",
        "date": _relative_date(hit.get("date")) if hit.get("date") else "",
        "date_full": hit.get("date") or "",
        "snippet": _safe_snippet(hit.get("snippet") or ""),
        "open_url": f"/ui/search/open?{open_qs}",
    }


def _run_search(q: str, account: str | None, page: int) -> dict:
    page = max(1, int(page or 1))
    per = 25
    try:
        res = search_mod.search_messages(
            q, account=account or None, limit=per, offset=(page - 1) * per
        )
        hits = [_search_hit_view(h) for h in res.get("hits", [])]
        total = int(res.get("total") or 0)
        error = res.get("error")
    except search_mod.QueryFilterError as exc:
        # An invalid date/window filter (after:not-a-date, since:xyz) now fails
        # loud instead of silently unfiltering — show it as a search error.
        hits, total, error = [], 0, str(exc)
    return {
        "q": q,
        "hits": hits,
        "total": total,
        "page": page,
        "has_more": page * per < total,
        "next_page": page + 1,
        "selected_account": account or "",
        "error": error,
    }


@router.get("/search", response_class=HTMLResponse)
def search_page(
    request: Request,
    q: str | None = Query(None),
    account: str | None = Query(None),
    page: int = Query(1, ge=1),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    ctx = {
        "user": user,
        "active_nav": "search",
        "accounts": _real_accounts(),
        "selected_account": account or "",
        "q": q or "",
        "results": _run_search(q, account, page) if q else None,
    }
    return templates.TemplateResponse(request, "search.html", ctx)


@router.get("/search/results", response_class=HTMLResponse)
def search_results(
    request: Request,
    q: str = Query(""),
    account: str | None = Query(None),
    page: int = Query(1, ge=1),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    results = _run_search(q, account, page) if q.strip() else {
        "q": q, "hits": [], "total": 0, "page": 1, "has_more": False,
        "next_page": 2, "selected_account": account or "", "error": None,
    }
    return templates.TemplateResponse(request, "_search_results.html", {"results": results})


@router.get("/search/open", response_class=HTMLResponse)
def search_open(
    request: Request,
    account: str = Query(""),
    disk_folder: str = Query(""),
    maildir_key: str = Query(""),
    rfc822_id: str | None = Query(None),
    path: str | None = Query(None),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    raw = search_mod.read_hit(
        path=path, account=account or None, disk_folder=disk_folder or None,
        maildir_key=maildir_key or None, rfc822_id=rfc822_id or None,
    )
    if raw is None:
        raise HTTPException(status_code=404, detail="message no longer on disk")
    message = _message_view(raw)
    from_addr = _from_addr_from_msg(raw)
    # Read-only render from disk: never honor remote images unprompted, and
    # reuse the same sanitizer the live message view uses.
    srcdoc, blocked_image_count, _, _ = _build_srcdoc_sanitized(
        raw, allow_remote_images=False
    )
    attachments = [_attachment_view(a) for a in (raw.get("attachments") or [])]
    return templates.TemplateResponse(
        request,
        "search_message.html",
        {
            "user": user,
            "active_nav": "search",
            "message": message,
            "account": account,
            "folder": maildir.disk_to_himalaya_folder(disk_folder) if disk_folder else "",
            "srcdoc": srcdoc,
            "blocked_image_count": blocked_image_count,
            "attachments": attachments,
            "from_addr": from_addr or "",
        },
    )


# ---------------------------------------------------------------------------
# /ui/internal/sync-hook — called by mbsync.service via the
# bin/mailpi-sync-hook script. Auth is a shared bearer token written to
# ~/.config/mailpi/sync-hook.token by mailpi.main lifespan.
# ---------------------------------------------------------------------------


def _expected_sync_token() -> str:
    p = Path.home() / ".config" / "mailpi" / "sync-hook.token"
    try:
        return p.read_text().strip()
    except OSError:
        return ""


@router.post("/internal/sync-hook")
async def sync_hook(request: Request):
    import secrets as stdlib_secrets

    auth_header = request.headers.get("authorization", "")
    presented = auth_header.removeprefix("Bearer ").strip()
    expected = _expected_sync_token()
    if not expected or not stdlib_secrets.compare_digest(presented, expected):
        raise HTTPException(status_code=401, detail="bad sync-hook token")
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    event = (payload or {}).get("event")
    names = accounts_mod.list_real_account_names()
    if event == "start":
        for n in names:
            accounts_mod.mark_syncing(n)
        return Response(status_code=204)
    if event == "stop":
        ok = bool(payload.get("ok"))
        if ok:
            for n in names:
                accounts_mod.mark_synced(n)
            # New mail just landed — drop cached envelope listings so the
            # next read reflects it.
            himalaya._invalidate_envelope_cache()
            # Fan webhook events out for any newly-arrived INBOX mail.
            # Fire-and-forget — the hook does not wait on delivery.
            asyncio.create_task(webhooks.fanout_new_mail())
            # Local-LLM intelligence (sender classification + summaries) on a
            # separate bounded worker so a slow model never stalls the hook.
            asyncio.create_task(intelligence.run_intelligence_worker())
            # Incremental full-text index of freshly-synced mail. Synchronous
            # stdlib/SQLite work → run in a thread so it never blocks the loop.
            if config.SEARCH_ENABLED:
                asyncio.create_task(asyncio.to_thread(search_mod.run_index_worker))
        else:
            err = str(payload.get("service_result") or "error")
            for n in names:
                accounts_mod.mark_error(n, err)
        return Response(status_code=204)
    raise HTTPException(status_code=422, detail="unknown event")


# ---------------------------------------------------------------------------
# /ui/internal/classify-new — second hook called by mailpi-sync-hook after
# a successful mbsync. Walks each real account's recent envelopes, classifies
# any not yet in message_classifications. Bounded by `classify_watermark_<acct>`
# in settings so we don't reprocess every cycle.
# ---------------------------------------------------------------------------


async def _classify_new_worker() -> None:
    """Run classification + profile extraction for all real accounts.
    Backgrounded by /internal/classify-new on every successful mbsync stop."""
    from .. import classify as classify_mod
    from .. import himalaya as himalaya_mod
    from .. import profiles as profiles_mod

    my_emails = profiles_mod.my_emails()

    for name in accounts_mod.list_real_account_names():
        # ---- INBOX: classify new envelopes + extract sender profiles ----
        try:
            envelopes = await himalaya_mod.list_envelopes(
                account=name, folder="INBOX", page=1, size=100
            )
        except Exception as exc:
            log.warning("classify-new: list_envelopes(INBOX) failed for %s: %s", name, exc)
            envelopes = []
        if envelopes:
            to_run: list[dict] = []
            for env in envelopes:
                mid = str(env.get("id") or env.get("message_id") or "").strip()
                if not mid:
                    continue
                # Profile extraction is idempotent — run every cycle so
                # back-fills happen when envelope metadata wasn't yet known.
                try:
                    profiles_mod.upsert_from_envelope(env, name, folder="INBOX")
                except Exception as exc:
                    log.warning("classify-new: profile (INBOX) failed for %s/%s: %s", name, mid, exc)
                if db.get_classification(name, mid) is None:
                    to_run.append(env)
            if to_run:
                try:
                    written = await classify_mod.classify_envelopes(name, to_run, concurrency=4)
                    log.info("classify-new: %s classified %d", name, written)
                except Exception as exc:
                    log.warning("classify-new: classify_envelopes failed for %s: %s", name, exc)

        # ---- Sent folder: extract outbound recipient profiles --------------
        try:
            sent_folder = await himalaya_mod.find_folder(name, "sent")
        except Exception as exc:
            log.warning("classify-new: find_folder(sent) failed for %s: %s", name, exc)
            sent_folder = None
        if sent_folder:
            try:
                sent_envs = await himalaya_mod.list_envelopes(
                    account=name, folder=sent_folder, page=1, size=100
                )
            except Exception as exc:
                log.warning("classify-new: list_envelopes(%s) failed for %s: %s", sent_folder, name, exc)
                sent_envs = []
            for env in sent_envs:
                try:
                    profiles_mod.upsert_outbound(env, name, my_emails, folder=sent_folder)
                except Exception as exc:
                    log.warning("classify-new: profile (Sent) failed for %s: %s", name, exc)


@router.post("/internal/classify-new")
async def classify_new(request: Request):
    import asyncio
    import secrets as stdlib_secrets

    auth_header = request.headers.get("authorization", "")
    presented = auth_header.removeprefix("Bearer ").strip()
    expected = _expected_sync_token()
    if not expected or not stdlib_secrets.compare_digest(presented, expected):
        raise HTTPException(status_code=401, detail="bad sync-hook token")

    # Fire-and-forget: the hook doesn't care about the result, and each
    # account's listEnvelopes + classify can take many seconds.
    asyncio.create_task(_classify_new_worker())
    return Response(status_code=202)


# ---------------------------------------------------------------------------
# /ui/accounts/{name}/sync-now — kick off the user-systemd mbsync.service.
# Cookie-session protected. mbsync -a syncs every account regardless of which
# one was clicked; the per-account button is for UX discoverability, not
# scope isolation.
# ---------------------------------------------------------------------------


@router.post("/accounts/{name}/sync-now")
async def accounts_sync_now(name: str, request: Request):
    import asyncio
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    if accounts_mod.get_account(name) is None:
        raise HTTPException(status_code=404, detail="account not found")
    # Mark this account as syncing immediately for visual feedback. The
    # ExecStartPre on mbsync.service will flag the rest a moment later.
    accounts_mod.mark_syncing(name)
    # mbsync runs as a user-systemd unit of the same user as this process
    # (lingering enabled), so point systemctl --user at that user's runtime dir.
    import os as _os
    env = {
        "XDG_RUNTIME_DIR": f"/run/user/{_os.getuid()}",
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": str(Path.home()),
    }
    proc = await asyncio.create_subprocess_exec(
        "systemctl", "--user", "start", "--no-block", "mbsync.service",
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        detail = err.decode("utf-8", errors="replace").strip() or out.decode("utf-8", errors="replace")
        log.warning("sync-now systemctl failed: rc=%s %s", proc.returncode, detail)
        # Don't 500 — the user-visible status will eventually correct itself.
        return Response(status_code=202)
    return Response(status_code=204)


# ---------------------------------------------------------------------------
# /ui/inbox/move-picker — small folder list rendered into a popover. Cookie-
# session protected. Returned as <option> list for a native datalist + select.
# ---------------------------------------------------------------------------


@router.get("/inbox/move-picker", response_class=HTMLResponse)
async def move_picker(
    request: Request,
    account: str = Query(...),
    exclude: str | None = Query(None),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    if accounts_mod.get_account(account) is None:
        raise HTTPException(status_code=404, detail="account not found")
    folders = await _folders_for_account(account)
    options = []
    for f in folders:
        name = f.get("name")
        if not name or name == exclude:
            continue
        options.append(name)
    # Render a tiny self-contained <select> + Move/Cancel buttons. Wraps the
    # interaction so the inline JS in inbox.html / message.html can read the
    # selected value via querySelector.
    html_parts = [
        '<div class="move-picker" data-account="', _html.escape(account, quote=True), '">',
        '<label class="muted small">Move to:</label> ',
        '<select class="move-picker-select">',
    ]
    # Folder names come from the IMAP server — treat as untrusted and escape
    # both the value attribute and the option text.
    for name in options:
        safe = _html.escape(name, quote=True)
        html_parts.append(f'<option value="{safe}">{safe}</option>')
    html_parts.append('</select>')
    html_parts.append(' <button type="button" class="btn-primary btn-small move-picker-go">Move</button>')
    html_parts.append(' <button type="button" class="btn-link move-picker-cancel">Cancel</button>')
    html_parts.append('</div>')
    return HTMLResponse("".join(html_parts))


# ---------------------------------------------------------------------------
# /ui/integrations — per-agent setup recipes (static-ish docs page).
# ---------------------------------------------------------------------------


@router.get("/integrations", response_class=HTMLResponse)
def integrations_index(request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    import getpass
    names = accounts_mod.list_real_account_names()
    ctx = {
        "user": user,
        "active_nav": "integrations",
        # Recipes are rendered from this install's real paths/host, never
        # hardcoded, so the page is correct on any machine.
        "project_dir": str(Path(__file__).resolve().parents[2]),
        "uv_path": shutil.which("uv") or str(Path.home() / ".local" / "bin" / "uv"),
        "base_url": str(request.base_url).rstrip("/"),
        "ssh_user": getpass.getuser(),
        "example_account": names[0] if names else "personal",
    }
    return templates.TemplateResponse(request, "integrations.html", ctx)


# ---------------------------------------------------------------------------
# /ui/settings — password change, API token CRUD, Tailscale Funnel toggle.
# ---------------------------------------------------------------------------


def _list_tokens() -> list[dict]:
    # Delegates to mailpi.tokens — the single token implementation shared by
    # this UI, the bin/mailpi-token CLI, and a future /api/tokens endpoint.
    return tokens.list_tokens()


def _funnel_status() -> str:
    """Best-effort: shell out to `tailscale funnel status`. Return 'on' / 'off' / 'unknown'."""
    if shutil.which("tailscale") is None:
        return "unknown"
    try:
        proc = subprocess.run(
            ["tailscale", "funnel", "status"],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (subprocess.TimeoutExpired, OSError):
        return "unknown"
    out = (proc.stdout or "") + (proc.stderr or "")
    low = out.lower()
    if "no funnel" in low or "funnel off" in low or "not configured" in low:
        return "off"
    if "8443" in out and ("https" in low or "funnel" in low):
        return "on"
    if proc.returncode != 0:
        return "unknown"
    return "off" if not out.strip() else "unknown"


@router.get("/settings", response_class=HTMLResponse)
def settings_index(
    request: Request,
    label: str | None = Query(None),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    from .. import llm_provider as _llm
    with db.get_conn() as conn:
        llm_cfg = {
            "provider": db.get_setting(conn, "llm_provider") or "disabled",
            "model": db.get_setting(conn, "llm_model") or "",
            "endpoint": db.get_setting(conn, "llm_endpoint") or "",
            "has_api_key": bool(db.get_setting(conn, "llm_api_key")),
            "budget": db.get_setting(conn, "llm_daily_budget_usd") or "1.00",
            "spend_today": f"{_llm.daily_spend_usd():.4f}",
        }
    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "user": user,
            "active_nav": "settings",
            "tokens": _list_tokens(),
            "webhooks": webhooks.list_subscribers(),
            "webhook_stats": webhooks.delivery_stats(),
            "funnel_status": _funnel_status(),
            "prefill_label": label or "",
            "password_error": None,
            "password_success": False,
            "token_error": None,
            "cache_stats": db.cache_stats(),
            "categories": db.list_categories(),
            "rules": db.list_rules(),
            "llm_cfg": llm_cfg,
            "llm_providers": _llm.list_provider_names(),
        },
    )


@router.post("/settings/password", response_class=HTMLResponse)
def settings_password_change(
    request: Request,
    old_password: str = Form(...),
    new_password: str = Form(...),
    confirm_password: str = Form(...),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user

    err: str | None = None
    success = False
    with db.get_conn() as conn:
        stored_hash = db.get_setting(conn, "ui_password_hash") or ""
        if not auth.verify_password(old_password, stored_hash):
            err = "Current password is incorrect."
        elif len(new_password) < 8:
            err = "New password must be at least 8 characters."
        elif new_password == old_password:
            err = "New password cannot match the current password."
        elif new_password != confirm_password:
            err = "Passwords do not match."
        else:
            db.set_setting(conn, "ui_password_hash", auth.hash_password(new_password))
            db.delete_setting(conn, "ui_password_must_change")
            success = True

    return templates.TemplateResponse(
        request,
        "settings.html",
        {
            "user": user,
            "active_nav": "settings",
            "tokens": _list_tokens(),
            "funnel_status": _funnel_status(),
            "prefill_label": "",
            "password_error": err,
            "password_success": success,
            "token_error": None,
        },
        status_code=200 if success else 400,
    )


@router.post("/settings/tokens", response_class=HTMLResponse)
def settings_tokens_create(
    request: Request,
    label: str = Form(...),
    scope: str = Form("read"),
    expires_days: str = Form(""),
    note: str = Form(""),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user

    # Optional expiry: a whole number of days. Blank / 0 == never expires.
    ttl_seconds: int | None = None
    ed = (expires_days or "").strip()
    if ed:
        try:
            days = int(ed)
        except ValueError:
            raise HTTPException(
                status_code=422, detail="expires_days must be a whole number"
            )
        if days < 0:
            raise HTTPException(
                status_code=422, detail="expires_days cannot be negative"
            )
        if days > 0:
            ttl_seconds = days * 86400

    try:
        minted = tokens.mint(label, scope, ttl_seconds=ttl_seconds, note=note)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    # The row template never sees the plaintext — only the issued-once
    # HX-Trigger payload does.
    token_view = {k: v for k, v in minted.items() if k != "plaintext"}
    resp = templates.TemplateResponse(
        request,
        "_token_row.html",
        {"token": token_view},
    )
    resp.headers["HX-Trigger"] = json.dumps(
        {"mailpi-token-issued": {
            "token": minted["plaintext"],
            "label": minted["label"],
            "scope": minted["scope"],
        }}
    )
    return resp


# ---------------------------------------------------------------------------
# /ui/compose/token — short-lived bearer for compose autosave (plan §2.5.4).
# Cookie-session protected. Returns a write-scope token labeled
# 'compose-session' with a 1h expiry. compose.js stores in sessionStorage.
# ---------------------------------------------------------------------------


_COMPOSE_TOKEN_TTL_SECONDS = 3600  # 1 hour


@router.get("/compose/token")
def compose_token(request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user

    # Sweep every stale token while we're here, then mint a fresh 1h one.
    tokens.gc_expired()
    minted = tokens.mint(
        "compose-session", "write", ttl_seconds=_COMPOSE_TOKEN_TTL_SECONDS
    )
    return Response(
        content=minted["plaintext"],
        media_type="text/plain",
        headers={"Cache-Control": "no-store"},
    )


# ---------------------------------------------------------------------------
# /ui/compose/* — compose modal helpers (plan §2.5.4).
# ---------------------------------------------------------------------------


@router.get("/compose/from-options")
def compose_from_options(request: Request):
    """Return JSON of From-identities (real accounts + aliases) for compose."""
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    options = []
    for a in accounts_mod.list_accounts():
        options.append({
            "name": a["name"],
            "email": a.get("email") or "",
            "display_name": a.get("display_name") or "",
            "is_alias": bool(a.get("alias_of")),
            "alias_of": a.get("alias_of"),
        })
    return Response(
        content=json.dumps({"accounts": options}),
        media_type="application/json",
    )


@router.get("/compose/drafts", response_class=HTMLResponse)
def compose_drafts_list(
    request: Request,
    account: str | None = Query(None),
):
    """Return JSON of server-stored drafts for the middle pane Drafts view."""
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    rows = db.list_drafts(account=account, limit=100)
    return Response(
        content=json.dumps({"count": len(rows), "drafts": rows}),
        media_type="application/json",
    )


@router.post("/settings/tokens/{hash_prefix}/revoke")
def settings_tokens_revoke(hash_prefix: str, request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user

    try:
        removed = tokens.revoke(hash_prefix)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if removed == 0:
        raise HTTPException(status_code=404, detail="token not found")

    # Empty body + outerHTML swap → row removed.
    return Response(status_code=200, content="", media_type="text/html")


# ---------------------------------------------------------------------------
# /ui/settings/webhooks — webhook subscriber CRUD. Cookie-session gated:
# registering an arbitrary callback URL is an SSRF vector, so this is never
# exposed to bearer API tokens. Phase 4+ roadmap, Phase 2.
# ---------------------------------------------------------------------------


@router.post("/settings/webhooks", response_class=HTMLResponse)
def settings_webhooks_create(
    request: Request,
    url: str = Form(...),
    label: str = Form(""),
    encrypt: str = Form(""),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    try:
        created = webhooks.add_subscriber(url, label, encrypt=bool(encrypt))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    row = next(
        (s for s in webhooks.list_subscribers() if s["id"] == created["id"]), None
    )
    resp = templates.TemplateResponse(request, "_webhook_row.html", {"sub": row})
    # Carry the signing secret (and the Fernet key, if any) to the client once.
    resp.headers["HX-Trigger"] = json.dumps(
        {"mailpi-webhook-created": {
            "secret": created["secret"],
            "url": created["url"],
            "seeded": created["seeded"],
            "enc_key": created.get("enc_key"),
        }}
    )
    return resp


@router.post("/settings/webhooks/{sub_id}/delete")
def settings_webhooks_delete(sub_id: int, request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    if not webhooks.delete_subscriber(sub_id):
        raise HTTPException(status_code=404, detail="subscriber not found")
    return Response(status_code=200, content="", media_type="text/html")


@router.post("/settings/webhooks/{sub_id}/test", response_class=HTMLResponse)
async def settings_webhooks_test(sub_id: int, request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    code, detail = await webhooks.send_test_event(sub_id)
    ok = bool(code) and 200 <= code < 300
    cls = "webhook-test-ok" if ok else "webhook-test-failed"
    return HTMLResponse(
        f'<span class="webhook-test-result {cls}">test: {_html.escape(detail)}</span>'
    )


# ---------------------------------------------------------------------------
# /ui/entities — server-rendered entity profile UI (plan §4.3).
# ---------------------------------------------------------------------------


_ENTITY_PAGE_LIMIT = 50


def _entity_row_view(row: dict) -> dict:
    """Adapter for _entity_row.html. Adds rel-date + parsed data passthrough."""
    out = dict(row)
    out["updated_rel"] = _relative_date(row.get("updated_at"))
    out["alias_count"] = len(row.get("aliases") or [])
    return out


def _entity_detail_view(row: dict) -> dict:
    """Build template context for entity_detail.html."""
    raw = dict(row)
    raw["updated_rel"] = _relative_date(row.get("updated_at"))
    raw["created_rel"] = _relative_date(row.get("created_at"))
    raw["confidence_pct"] = int(round(float(row.get("confidence") or 0.0) * 100))
    raw["confidence_low"] = float(row.get("confidence") or 0.0) < 0.7
    return raw


@router.get("/entities", response_class=HTMLResponse)
def entities_index(
    request: Request,
    q: str | None = Query(None),
    kind: str | None = Query(None),
    limit: int = Query(_ENTITY_PAGE_LIMIT, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    kind_filter = (kind or "").strip().lower() or None
    if kind_filter not in (None, "person", "org", "other"):
        kind_filter = None
    rows = entities_mod.list_entities(
        kind=kind_filter, query=(q or None), limit=limit, offset=offset
    )
    # Sort by updated_at desc for the list page.
    rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    items = [_entity_row_view(r) for r in rows]
    has_more = len(items) >= limit and not q
    # HTMX search request: return just the rows partial.
    if (q is not None) and request.headers.get("hx-request"):
        return templates.TemplateResponse(
            request,
            "_entity_row.html",
            {
                "items": items,
                "rendering_list": True,
                "q": q or "",
            },
        )
    return templates.TemplateResponse(
        request,
        "entities.html",
        {
            "user": user,
            "active_nav": "entities",
            "items": items,
            "q": q or "",
            "kind": kind_filter or "",
            "limit": limit,
            "offset": offset,
            "has_more": has_more,
            "next_offset": offset + limit,
            "form_error": None,
            "form_data": None,
        },
    )


@router.post("/entities/new", response_class=HTMLResponse)
def entities_create(
    request: Request,
    canonical_name: str = Form(...),
    kind: str = Form("person"),
    aliases: str = Form(""),
    free_notes: str = Form(""),
    data_json: str = Form("{}"),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    name = (canonical_name or "").strip()
    kind_v = (kind or "").strip().lower()
    aliases_list = [a.strip() for a in (aliases or "").split(",") if a.strip()]
    data_raw = (data_json or "").strip() or "{}"
    err: str | None = None
    parsed: dict = {}
    if not name:
        err = "canonical_name is required"
    elif kind_v not in entities_mod.VALID_KINDS:
        err = f"kind must be one of {list(entities_mod.VALID_KINDS)!r}"
    else:
        try:
            parsed_raw = json.loads(data_raw)
            if not isinstance(parsed_raw, dict):
                err = "data_json must be a JSON object (got " + type(parsed_raw).__name__ + ")"
            else:
                parsed = parsed_raw
        except (TypeError, ValueError) as e:
            err = f"invalid JSON: {e}"

    form_data = {
        "canonical_name": name,
        "kind": kind_v or "person",
        "aliases": aliases or "",
        "free_notes": free_notes or "",
        "data_json": data_raw,
    }
    if err:
        return templates.TemplateResponse(
            request,
            "entities.html",
            {
                "user": user,
                "active_nav": "entities",
                "items": [],
                "q": "",
                "kind": "",
                "limit": _ENTITY_PAGE_LIMIT,
                "offset": 0,
                "has_more": False,
                "next_offset": _ENTITY_PAGE_LIMIT,
                "form_error": err,
                "form_data": form_data,
                "form_open": True,
            },
            status_code=400,
        )

    try:
        row = entities_mod.upsert_entity(
            name=name, kind=kind_v, fields=parsed, aliases=aliases_list
        )
    except ValueError as e:
        return templates.TemplateResponse(
            request,
            "entities.html",
            {
                "user": user,
                "active_nav": "entities",
                "items": [],
                "q": "",
                "kind": "",
                "limit": _ENTITY_PAGE_LIMIT,
                "offset": 0,
                "has_more": False,
                "next_offset": _ENTITY_PAGE_LIMIT,
                "form_error": str(e),
                "form_data": form_data,
                "form_open": True,
            },
            status_code=400,
        )

    if free_notes:
        # Append the user-entered free notes (preserves the conflict log format).
        with db.get_conn() as conn:
            existing = db.get_entity_by_id(conn, int(row["id"]))
            current_notes = existing.get("free_notes") or ""
            sep = "\n" if current_notes and not current_notes.endswith("\n") else ""
            db.update_entity(
                conn,
                int(row["id"]),
                free_notes=current_notes + sep + free_notes,
            )
            row = db.get_entity_by_id(conn, int(row["id"]))
    return RedirectResponse(url=f"/ui/entities/{row['canonical_name']}", status_code=303)


@router.get("/entities/{name:path}", response_class=HTMLResponse)
def entity_detail(name: str, request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    row = entities_mod.get_entity(name)
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown entity: {name!r}")
    with db.get_conn() as conn:
        mentions = db.list_entity_mentions(conn, int(row["id"]), limit=200)
    view = _entity_detail_view(row)
    return templates.TemplateResponse(
        request,
        "entity_detail.html",
        {
            "user": user,
            "active_nav": "entities",
            "entity": view,
            "mentions": mentions,
            "note_error": None,
        },
    )


@router.post("/entities/{name:path}/notes", response_class=HTMLResponse)
def entity_notes_update(
    name: str,
    request: Request,
    free_notes: str = Form(""),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    row = entities_mod.get_entity(name)
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown entity: {name!r}")
    with db.get_conn() as conn:
        db.update_entity(conn, int(row["id"]), free_notes=free_notes or "")
    saved = datetime.now(timezone.utc).strftime("%H:%M")
    return HTMLResponse(
        f'<span class="entity-notes-saved" id="notes-saved">saved at {saved}</span>'
    )


@router.post("/entities/{name:path}/aliases", response_class=HTMLResponse)
def entity_alias_add(
    name: str,
    request: Request,
    alias: str = Form(...),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    row = entities_mod.get_entity(name)
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown entity: {name!r}")
    alias_v = (alias or "").strip()
    if not alias_v:
        raise HTTPException(status_code=422, detail="alias required")
    if alias_v == row["canonical_name"]:
        raise HTTPException(status_code=422, detail="alias cannot equal canonical name")
    with db.get_conn() as conn:
        db.add_entity_alias(conn, int(row["id"]), alias_v)
    # Return just an alias chip; HTMX hx-swap=beforeend on the chip list.
    safe_alias = _html.escape(alias_v)
    canonical = _html.escape(row["canonical_name"])
    return HTMLResponse(
        f'<span class="alias-chip" data-alias="{safe_alias}">'
        f'{safe_alias}'
        f'<button type="button" class="alias-chip-x" '
        f'hx-post="/ui/entities/{canonical}/aliases/{safe_alias}/delete" '
        f'hx-target="closest .alias-chip" hx-swap="outerHTML" '
        f'aria-label="Remove alias">&times;</button></span>'
    )


@router.post("/entities/{name:path}/aliases/{alias}/delete")
def entity_alias_delete(name: str, alias: str, request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    row = entities_mod.get_entity(name)
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown entity: {name!r}")
    with db.get_conn() as conn:
        db.remove_entity_alias(conn, int(row["id"]), alias)
    return Response(status_code=200, content="", media_type="text/html")


@router.post("/entities/{name:path}/delete")
def entity_delete(name: str, request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    res = entities_mod.delete_entity(name)
    if not res.get("deleted"):
        raise HTTPException(status_code=404, detail=f"unknown entity: {name!r}")
    return RedirectResponse(url="/ui/entities", status_code=303)


@router.post("/entities/{name:path}/fields", response_class=HTMLResponse)
def entity_fields_patch(
    name: str,
    request: Request,
    key: str = Form(...),
    value: str = Form(""),
):
    """Inline-edit a top-level scalar key in data_json.

    Best-effort: tries JSON parse first (so numbers/lists/null work), else
    stores the raw string."""
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    row = entities_mod.get_entity(name)
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown entity: {name!r}")
    try:
        parsed_value = json.loads(value) if value.strip() else ""
    except (TypeError, ValueError):
        parsed_value = value
    entities_mod.upsert_entity(
        name=row["canonical_name"],
        kind=row["kind"],
        fields={key: parsed_value},
    )
    # Return a rendered "view" span so HTMX can swap back.
    return HTMLResponse(
        f'<span class="entity-field-value" '
        f'hx-get="/ui/entities/{row["canonical_name"]}" '
        f'hx-trigger="click">{_html.escape(str(parsed_value))}</span>'
    )


@router.post("/entities/merge")
def entity_merge(
    request: Request,
    from_name: str = Form(..., alias="from"),
    into_name: str = Form(..., alias="into"),
):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    src = entities_mod.get_entity(from_name)
    dst = entities_mod.get_entity(into_name)
    if src is None or dst is None:
        raise HTTPException(status_code=404, detail="unknown entity")
    if src["id"] == dst["id"]:
        raise HTTPException(status_code=422, detail="cannot merge entity with itself")
    # Merge data_json + free_notes + aliases.
    src_data = src.get("data") or {}
    src_aliases = list(src.get("aliases") or []) + [src["canonical_name"]]
    src_notes = src.get("free_notes") or ""
    # Pull mentions for re-linking before we delete the source.
    with db.get_conn() as conn:
        ms = db.list_entity_mentions(conn, int(src["id"]), limit=10000)
    entities_mod.upsert_entity(
        name=dst["canonical_name"],
        kind=dst["kind"],
        fields=src_data,
        aliases=[a for a in src_aliases if a != dst["canonical_name"]],
    )
    if src_notes:
        with db.get_conn() as conn:
            cur = db.get_entity_by_name(conn, dst["canonical_name"])
            current = cur.get("free_notes") or ""
            sep = "\n" if current and not current.endswith("\n") else ""
            db.update_entity(
                conn,
                int(cur["id"]),
                free_notes=current + sep + f"[merged from {src['canonical_name']}]\n" + src_notes,
            )
    for m in ms:
        entities_mod.link_entity_to_message(
            dst["canonical_name"], m["account"], m["message_id"], role=m.get("role")
        )
    entities_mod.delete_entity(src["canonical_name"])
    return RedirectResponse(url=f"/ui/entities/{dst['canonical_name']}", status_code=303)


# ---------------------------------------------------------------------------
# /ui/settings/* — classifier admin (categories, rules, LLM provider).
# Plan §2. Cookie-session-protected; mutations redirect back to /ui/settings.
# ---------------------------------------------------------------------------


@router.post("/settings/categories")
async def settings_categories_create(request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    form = await request.form()
    name = (form.get("name") or "").strip()
    if not name:
        return RedirectResponse(url="/ui/settings", status_code=303)
    db.upsert_category(
        name=name,
        display=(form.get("display") or name).strip(),
        color=(form.get("color") or "#888").strip(),
        sort_order=int(form.get("sort_order") or 100),
    )
    return RedirectResponse(url="/ui/settings#categories", status_code=303)


@router.post("/settings/categories/{name}/delete")
def settings_categories_delete(name: str, request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    db.delete_category(name)
    return RedirectResponse(url="/ui/settings#categories", status_code=303)


@router.post("/settings/rules")
async def settings_rules_create(request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    form = await request.form()
    sp = (form.get("sender_pattern") or "").strip() or None
    jp = (form.get("subject_pattern") or "").strip() or None
    cat = (form.get("category") or "").strip()
    if not cat:
        return RedirectResponse(url="/ui/settings#rules", status_code=303)
    try:
        db.insert_rule(
            priority=int(form.get("priority") or 100),
            sender_pattern=sp,
            subject_pattern=jp,
            category=cat,
            enabled=(form.get("enabled") == "1") or (form.get("enabled") is None),
        )
    except ValueError:
        pass
    return RedirectResponse(url="/ui/settings#rules", status_code=303)


@router.post("/settings/rules/{rule_id}/delete")
def settings_rules_delete(rule_id: int, request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    db.delete_rule(rule_id)
    return RedirectResponse(url="/ui/settings#rules", status_code=303)


# ---------------------------------------------------------------------------
# /ui/dashboard — operational stats: storage / prune / sync / classifier /
# cache. Read-mostly; the single mutation is "refresh storage" which shells
# out to `du -sb` per account.
# ---------------------------------------------------------------------------


def _storage_cache_key(name: str) -> str:
    return f"dashboard_storage_{name}"


def _read_storage_cache(real_names: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    with db.get_conn() as conn:
        for n in real_names:
            raw = db.get_setting(conn, _storage_cache_key(n))
            if not raw:
                out[n] = {}
                continue
            try:
                out[n] = json.loads(raw)
            except Exception:
                out[n] = {}
    return out


@router.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    from .. import llm_provider as _llm

    accounts = accounts_mod.list_accounts()
    real_names = [a["name"] for a in accounts if not a.get("alias_of")]
    storage = _read_storage_cache(real_names)
    total_bytes = sum(int((storage.get(n) or {}).get("bytes") or 0) for n in real_names)
    last_prune = db.latest_prune_run()
    total_pruned = db.total_bytes_pruned()
    rules = db.list_rules()
    enabled_rules = [r for r in rules if r["enabled"]]
    from .. import maintenance as _maintenance

    db_info = _maintenance.db_storage_info()
    with db.get_conn() as conn:
        last_vacuum = db.get_setting(conn, "last_vacuum_month")
        llm_cfg = {
            "provider": db.get_setting(conn, "llm_provider") or "disabled",
            "model": db.get_setting(conn, "llm_model") or "",
            "budget": db.get_setting(conn, "llm_daily_budget_usd") or "1.00",
            "spend_today": f"{_llm.daily_spend_usd():.4f}",
        }
        trusted_n = conn.execute("SELECT COUNT(*) c FROM trusted_senders").fetchone()["c"]
        blocked_n = conn.execute("SELECT COUNT(*) c FROM blocked_image_senders").fetchone()["c"]
        entity_kinds = {
            r["kind"]: int(r["c"])
            for r in conn.execute(
                "SELECT kind, COUNT(*) AS c FROM entities GROUP BY kind"
            ).fetchall()
        }
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "user": user,
            "active_nav": "dashboard",
            "accounts": [a for a in accounts if not a.get("alias_of")],
            "storage": storage,
            "total_bytes": total_bytes,
            "db_info": db_info,
            "last_vacuum": last_vacuum,
            "last_prune": last_prune,
            "total_pruned": total_pruned,
            "category_counts": db.category_counts(None),
            "categories": db.list_categories(),
            "rules_total": len(rules),
            "rules_enabled": len(enabled_rules),
            "llm_cfg": llm_cfg,
            "cache_stats": db.cache_stats(),
            "trusted_senders_n": trusted_n,
            "blocked_image_senders_n": blocked_n,
            "entity_kinds": entity_kinds,
        },
    )


@router.post("/dashboard/refresh-storage")
async def dashboard_refresh_storage(request: Request):
    import asyncio

    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    real_names = accounts_mod.list_real_account_names()
    mail_root = config.MAIL_ROOT
    now = datetime.utcnow().replace(microsecond=0).isoformat() + "Z"

    async def _du(name: str) -> tuple[str, dict]:
        path = mail_root / name
        if not path.exists():
            return name, {"bytes": 0, "files": 0, "computed_at": now, "error": "missing"}
        # Two cheap subprocesses: du for bytes, find for count. Both honour
        # the Nice setting on the service.
        proc1 = await asyncio.create_subprocess_exec(
            "du", "-sb", str(path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out1, _ = await proc1.communicate()
        try:
            bytes_n = int(out1.split()[0])
        except Exception:
            bytes_n = 0
        # Arg-list exec (never shell) — the account name is user-supplied and
        # must never reach an interpreter that would expand it.
        proc2 = await asyncio.create_subprocess_exec(
            "find", str(path), "-type", "f",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out2, _ = await proc2.communicate()
        files_n = out2.count(b"\n")
        return name, {"bytes": bytes_n, "files": files_n, "computed_at": now}

    results = await asyncio.gather(*(_du(n) for n in real_names))
    with db.get_conn() as conn:
        for name, payload in results:
            db.set_setting(conn, _storage_cache_key(name), json.dumps(payload))
    return RedirectResponse(url="/ui/dashboard", status_code=303)


@router.post("/dashboard/vacuum")
async def dashboard_vacuum(request: Request):
    """Manual 'Vacuum now' — forced (skips the monthly/fragmentation gates),
    disk-space and busy checks still apply. Runs in a worker thread; the
    request returns when it finishes."""
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    import asyncio as _asyncio

    from .. import maintenance as _maintenance

    def _run() -> dict:
        return _maintenance.vacuum_now(force=True)

    try:
        result = await _asyncio.to_thread(_run)
    except Exception as exc:
        log.exception("dashboard vacuum failed")
        result = {"vacuumed": False, "reason": f"error: {exc}"}
    # Redirect with a flash-style query param the template can surface.
    sep = "&" if "?" in "/ui/dashboard" else "?"
    return RedirectResponse(
        url=f"/ui/dashboard{sep}vacuum={'ok' if result.get('vacuumed') else 'skipped'}",
        status_code=303,
    )


@router.post("/dashboard/prune")
async def dashboard_prune(request: Request):
    """'Prune mail now' — kicks the existing mailpi-prune systemd service
    (same code path as the daily timer) instead of reimplementing it here."""
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    import asyncio

    env = {
        "XDG_RUNTIME_DIR": "/run/user/1000",
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": str(Path.home()),
    }
    proc = await asyncio.create_subprocess_exec(
        "systemctl", "--user", "start", "--no-block", "mailpi-prune.service",
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    if proc.returncode != 0:
        detail = err.decode("utf-8", errors="replace").strip()
        log.warning("dashboard prune systemctl failed: rc=%s %s", proc.returncode, detail)
        return RedirectResponse(url="/ui/dashboard?prune=failed", status_code=303)
    return RedirectResponse(url="/ui/dashboard?prune=started", status_code=303)


@router.post("/settings/llm")
async def settings_llm_update(request: Request):
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    form = await request.form()
    with db.get_conn() as conn:
        provider = (form.get("provider") or "disabled").strip().lower()
        db.set_setting(conn, "llm_provider", provider)
        db.set_setting(conn, "llm_model", (form.get("model") or "").strip())
        db.set_setting(conn, "llm_endpoint", (form.get("endpoint") or "").strip())
        budget = (form.get("budget") or "1.00").strip()
        db.set_setting(conn, "llm_daily_budget_usd", budget)
        api_key = (form.get("api_key") or "").strip()
        # Only update key if a non-empty value was submitted (placeholder ••• keeps existing).
        # Stored encrypted at rest (upgrade 4).
        if api_key and api_key != "•" * len(api_key):
            db.set_setting(conn, "llm_api_key", crypto.encrypt_str(api_key))
        elif form.get("clear_api_key") == "1":
            db.delete_setting(conn, "llm_api_key")
    return RedirectResponse(url="/ui/settings#classifier", status_code=303)


@router.post("/settings/llm/test", response_class=HTMLResponse)
async def settings_llm_test(request: Request):
    """Probe the currently-saved LLM provider — backs the 'test connection'
    button. Save first, then test."""
    user = _require_session(request)
    if isinstance(user, RedirectResponse):
        return user
    from .. import llm_provider as _llm

    ok, detail = await _llm.test_provider()
    cls = "webhook-test-ok" if ok else "webhook-test-failed"
    return HTMLResponse(
        f'<span class="webhook-test-result {cls}">{_html.escape(detail)}</span>'
    )
