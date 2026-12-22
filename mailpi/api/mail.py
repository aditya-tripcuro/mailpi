import asyncio
import logging
import os
import re
import uuid as _uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, Field

from .. import accounts as accounts_mod
from .. import auth, config, db, himalaya
from .. import search as search_mod

# Durable message ids minted by search._new_mid: "m_" + base32 (lowercase,
# no 0/1/8/9).
_MID_RE = re.compile(r"m_[a-z2-7]+")

router = APIRouter()
log = logging.getLogger("mailpi.api.mail")

_MIN_PAGE = 1
_MIN_SIZE = 1
_MAX_SIZE = 200

_VALID_FLAGS = {"seen", "flagged", "answered", "draft", "deleted"}


def _ensure_account(name: str) -> None:
    if accounts_mod.get_account(name) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"unknown account: {name!r}",
        )


def _himalaya_502(exc: himalaya.HimalayaError) -> HTTPException:
    # Full stderr stays in the server log; clients get a sanitized, path-free
    # last line (himalaya puts the actionable message there) so errors remain
    # readable in the UI without leaking local paths or account layout.
    raw = (exc.stderr or "").strip()
    if raw:
        safe = raw.replace(str(Path.home()), "~")
        log.warning("himalaya failed: %s", safe[:500])
        tail = safe.splitlines()[-1][:300] if safe else ""
        if tail:
            return HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail={"error": "himalaya", "detail": tail},
            )
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail={"error": "himalaya", "detail": "upstream mail operation failed"},
    )


def _normalize_to(to) -> list[str]:
    if isinstance(to, str):
        items = [to]
    elif isinstance(to, list):
        items = [str(x) for x in to]
    else:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="'to' must be a string or list of strings",
        )
    items = [s.strip() for s in items if isinstance(s, str) and s.strip()]
    if not items:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="'to' must contain at least one recipient",
        )
    return items


class SendBody(BaseModel):
    account: str = Field(min_length=1)
    to: str | list[str]
    subject: str = ""
    body: str = ""
    in_reply_to: str | None = None


class FlagBody(BaseModel):
    account: str = Field(min_length=1)
    flag: str
    value: bool
    folder: str = "INBOX"


class MoveBody(BaseModel):
    account: str = Field(min_length=1)
    folder: str = Field(min_length=1)
    folder_from: str = "INBOX"


def _public_thread(thread: dict) -> dict:
    """Strip internal-only keys (prefixed with _) from a thread dict."""
    return {k: v for k, v in thread.items() if not k.startswith("_")}


@router.get("/envelopes")
async def list_envelopes(
    account: str = Query(..., min_length=1),
    folder: str = Query("INBOX", min_length=1),
    page: int = Query(1),
    size: int = Query(50),
    q: str | None = Query(None),
    threaded: bool = Query(False),
    _token: dict = Depends(auth.bearer_required("read")),
) -> dict:
    if page < _MIN_PAGE:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"page must be >= {_MIN_PAGE}",
        )
    if size < _MIN_SIZE or size > _MAX_SIZE:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"size must be between {_MIN_SIZE} and {_MAX_SIZE}",
        )
    _ensure_account(account)
    try:
        envelopes = await himalaya.list_envelopes(
            account=account,
            folder=folder,
            page=page,
            size=size,
            query=q,
            with_thrid=threaded,
        )
    except himalaya.UnsupportedQueryError as exc:
        # Fail loud with a dedicated envelope code — an untranslatable filter
        # must never silently return an unfiltered newest-N listing.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": "unsupported_query", "detail": str(exc)},
        ) from exc
    except himalaya.HimalayaError as exc:
        raise _himalaya_502(exc) from exc

    payload = envelopes if isinstance(envelopes, list) else []

    if threaded:
        # Plan §2.5.2: only Gmail-like accounts thread; others fall through to
        # flat shape but with `threaded: true` to make the surface honest.
        account_row = accounts_mod.get_account(account)
        if himalaya.is_gmail_account(account_row):
            threads = [
                _public_thread(t) for t in himalaya.group_by_thread(payload)
            ]
            return {
                "account": account,
                "folder": folder,
                "page": page,
                "size": size,
                "threaded": True,
                "thread_count": len(threads),
                "threads": threads,
            }
        # Non-Gmail account: degrade gracefully to a flat list per plan.
        return {
            "account": account,
            "folder": folder,
            "page": page,
            "size": size,
            "threaded": False,
            "threading_skipped_reason": "non-gmail-account",
            "count": len(payload),
            "envelopes": payload,
        }

    return {
        "account": account,
        "folder": folder,
        "page": page,
        "size": size,
        "count": len(payload),
        # Heuristic (a full IMAP total is too costly): a full page implies
        # another probably exists. Combine with `page` to walk the list.
        "has_more": len(payload) >= size,
        "envelopes": payload,
    }


@router.get("/search")
async def search(
    q: str = Query(..., min_length=1),
    account: str | None = Query(None),
    folder: str | None = Query(None),
    after: str | None = Query(None),
    before: str | None = Query(None),
    limit: int = Query(25),
    offset: int = Query(0),
    _token: dict = Depends(auth.bearer_required("read")),
) -> dict:
    """Full-text search over the local FTS5 index (all accounts + folders).

    Unlike `/envelopes` (single-folder, day-granular IMAP filter), this matches
    inside message bodies and spans accounts. Query grammar mirrors the MCP
    `search_messages` tool: bare words + `from:`/`to:`/`subject:`/`body:` field
    scopes and `account:`/`folder:`/`after:`/`before:` filters. `after:`/`before:`
    accept `YYYY-MM-DD` or relative spans (`30m`/`2h`/`1d`); the response's
    `filters_applied` reports the effective epoch window actually used, and
    each hit carries `mid` (durable id → `/messages/by-mid/{mid}`) and `uid`.
    """
    if limit < _MIN_SIZE or limit > _MAX_SIZE:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"limit must be between {_MIN_SIZE} and {_MAX_SIZE}",
        )
    if offset < 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="offset must be >= 0",
        )
    try:
        return await asyncio.to_thread(
            search_mod.search_messages,
            q,
            account=account,
            folder=folder,
            after=after,
            before=before,
            limit=limit,
            offset=offset,
        )
    except search_mod.QueryFilterError as exc:
        # Fail loud with the envelope code surfaced via detail (see main.py's
        # 422 mapping) — an invalid filter never silently unfilters.
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"error": "unsupported_query", "detail": str(exc)},
        ) from exc


@router.get("/messages/by-mid/{mid}")
async def read_message_by_mid(
    mid: str,
    _token: dict = Depends(auth.bearer_required("read")),
) -> dict:
    """Read a message by its durable public id (`mid` on every search hit).

    The reliable search→read round-trip: the mid survives index rebuilds and
    resolves across every on-disk copy (folder moves, prunes). Registered
    BEFORE `/messages/{message_id}` so the literal `by-mid` prefix is never
    swallowed by the `{message_id}` path param (FastAPI matches in declaration
    order)."""
    if not _MID_RE.fullmatch(mid or ""):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown mid: {mid!r}"
        )
    message = await asyncio.to_thread(search_mod.read_by_mid, mid)
    if message is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no on-disk copy resolves for mid: {mid!r}",
        )
    return message


@router.get("/messages-in-thread")
async def messages_in_thread(
    account: str = Query(..., min_length=1),
    thrid: str = Query(..., min_length=1),
    folder: str = Query("INBOX", min_length=1),
    size: int = Query(200),
    _token: dict = Depends(auth.bearer_required("read")),
) -> dict:
    """Return the full envelope list for a thread, sorted oldest -> newest."""
    if size < _MIN_SIZE or size > _MAX_SIZE:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"size must be between {_MIN_SIZE} and {_MAX_SIZE}",
        )
    _ensure_account(account)
    try:
        envelopes = await himalaya.list_envelopes(
            account=account, folder=folder, page=1, size=size, with_thrid=True
        )
    except himalaya.HimalayaError as exc:
        raise _himalaya_502(exc) from exc

    payload = envelopes if isinstance(envelopes, list) else []
    threads = himalaya.group_by_thread(payload)
    match = next((t for t in threads if t.get("thrid") == thrid), None)
    if match is None:
        return {
            "account": account,
            "folder": folder,
            "thrid": thrid,
            "count": 0,
            "envelopes": [],
        }
    # Sort oldest -> newest for thread-view rendering.
    envs = list(match.get("_envelopes", []))
    envs.sort(key=lambda e: str(e.get("date") or e.get("internal_date") or ""))
    return {
        "account": account,
        "folder": folder,
        "thrid": thrid,
        "subject": match.get("subject"),
        "count": len(envs),
        "envelopes": envs,
    }


@router.get("/threads/{thrid}")
async def get_thread(
    thrid: str,
    account: str = Query(..., min_length=1),
    folder: str = Query("INBOX", min_length=1),
    size: int = Query(200),
    _token: dict = Depends(auth.bearer_required("read")),
) -> dict:
    """Return a single thread (metadata + envelopes oldest -> newest)."""
    if size < _MIN_SIZE or size > _MAX_SIZE:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"size must be between {_MIN_SIZE} and {_MAX_SIZE}",
        )
    _ensure_account(account)
    try:
        envelopes = await himalaya.list_envelopes(
            account=account, folder=folder, page=1, size=size, with_thrid=True
        )
    except himalaya.HimalayaError as exc:
        raise _himalaya_502(exc) from exc

    payload = envelopes if isinstance(envelopes, list) else []
    threads = himalaya.group_by_thread(payload)
    match = next((t for t in threads if t.get("thrid") == thrid), None)
    if match is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown thrid: {thrid!r}"
        )
    envs = list(match.get("_envelopes", []))
    envs.sort(key=lambda e: str(e.get("date") or e.get("internal_date") or ""))
    public = _public_thread(match)
    public["envelopes"] = envs
    public["account"] = account
    public["folder"] = folder
    return public


@router.get("/messages/{message_id}")
async def read_message(
    message_id: str,
    account: str = Query(..., min_length=1),
    folder: str = Query("INBOX", min_length=1),
    _token: dict = Depends(auth.bearer_required("read")),
) -> dict:
    log.info("read_message: account=%s id=%s folder=%s", account, message_id, folder)
    _ensure_account(account)
    try:
        message = await himalaya.read_message(
            account=account, message_id=message_id, folder=folder
        )
    except himalaya.HimalayaError as exc:
        log.warning("read_message himalaya error: %s", exc.stderr)
        raise _himalaya_502(exc) from exc
    except Exception as e:
        log.exception("read_message handler failed: account=%s id=%s", account, message_id)
        raise HTTPException(status_code=500, detail=str(e))
    if isinstance(message, dict):
        log.info(
            "read_message returned keys=%s text_body_len=%d html_body_len=%d",
            list(message.keys()),
            len(message.get("text_body", "") or ""),
            len(message.get("html_body", "") or ""),
        )
        # Phase 5: attach local-LLM intelligence when it has been computed.
        from email.utils import parseaddr as _parseaddr

        _summ = db.get_message_summary(account, message_id)
        message["summary"] = _summ["summary"] if _summ else None
        _addr = _parseaddr(message.get("from") or "")[1].strip().lower()
        _sc = db.get_sender_classification(_addr) if _addr else None
        message["sender_kind"] = _sc["kind"] if _sc else None
    else:
        log.warning("read_message returned non-dict: type=%s", type(message).__name__)
    return message


# ---------------------------------------------------------------------------
# Attachment download endpoint (plan §2.5.5 read side).
# Bearer read scope. Browser-side <img>/<embed> previews use the cookie-authed
# /ui/message/{id}/attachments/{cid} mirror; this endpoint is for programmatic
# / scripted use.
# ---------------------------------------------------------------------------


_INLINE_PREVIEW_PREFIXES = ("image/", "text/")
_INLINE_PREVIEW_EXACT = {"application/pdf"}


def _is_previewable(content_type: str) -> bool:
    ct = (content_type or "").lower().split(";", 1)[0].strip()
    if ct in _INLINE_PREVIEW_EXACT:
        return True
    return any(ct.startswith(p) for p in _INLINE_PREVIEW_PREFIXES)


@router.get("/messages/{message_id}/attachments/{cid}")
async def get_attachment_route(
    message_id: str,
    cid: str,
    account: str = Query(..., min_length=1),
    folder: str = Query("INBOX", min_length=1),
    disposition: str | None = Query(None),
    _token: dict = Depends(auth.bearer_required("read")),
) -> Response:
    _ensure_account(account)
    try:
        ctype, payload, filename = await himalaya.get_attachment(
            account=account, message_id=message_id, cid=cid, folder=folder,
        )
    except himalaya.HimalayaError as exc:
        raise _himalaya_502(exc) from exc
    except KeyError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"attachment not found: {cid!r}",
        ) from exc
    # Default: inline for previewable types, attachment for the rest.
    requested = (disposition or "").strip().lower() or None
    if requested in ("inline", "attachment"):
        disp = requested
    else:
        disp = "inline" if _is_previewable(ctype) else "attachment"
    safe_name = (filename or "attachment").replace('"', "")
    return Response(
        content=payload,
        media_type=ctype or "application/octet-stream",
        headers={"Content-Disposition": f'{disp}; filename="{safe_name}"'},
    )


# --- Stable core helpers (importable for MCP reuse) ----------------------------


async def do_send(
    account: str,
    to,
    subject: str,
    body: str,
    in_reply_to: str | None = None,
) -> dict:
    _ensure_account(account)
    recipients = _normalize_to(to)
    try:
        sent_id = await himalaya.send_message(
            account=account,
            to=recipients,
            subject=subject,
            body=body,
            in_reply_to=in_reply_to,
        )
    except himalaya.HimalayaError as exc:
        raise _himalaya_502(exc) from exc
    return {"sent_id": sent_id}


async def do_save_draft(
    account: str,
    to,
    subject: str,
    body: str,
    in_reply_to: str | None = None,
) -> dict:
    _ensure_account(account)
    recipients = _normalize_to(to)
    try:
        draft_id = await himalaya.save_draft(
            account=account,
            to=recipients,
            subject=subject,
            body=body,
            in_reply_to=in_reply_to,
        )
    except himalaya.HimalayaError as exc:
        raise _himalaya_502(exc) from exc
    return {"draft_id": draft_id}


async def do_flag(
    account: str,
    message_id: str,
    flag: str,
    value: bool,
    folder: str = "INBOX",
) -> dict:
    if flag not in _VALID_FLAGS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"flag must be one of {sorted(_VALID_FLAGS)}",
        )
    _ensure_account(account)
    try:
        await himalaya.flag_message(
            account=account,
            message_id=message_id,
            flag=flag,
            value=bool(value),
            folder=folder,
        )
    except himalaya.HimalayaError as exc:
        raise _himalaya_502(exc) from exc
    db.cache_invalidate(account, message_id)
    return {"id": message_id, "flag": flag, "value": bool(value)}


async def do_move(
    account: str,
    message_id: str,
    folder_to: str,
    folder_from: str = "INBOX",
) -> dict:
    _ensure_account(account)
    try:
        await himalaya.move_message(
            account=account,
            message_id=message_id,
            folder_to=folder_to,
            folder_from=folder_from,
        )
    except himalaya.HimalayaError as exc:
        raise _himalaya_502(exc) from exc
    db.cache_invalidate(account, message_id)
    return {"id": message_id, "from": folder_from, "to": folder_to}


# --- Routes --------------------------------------------------------------------


@router.post("/messages")
async def send_message_route(
    body: SendBody,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    return await do_send(
        account=body.account,
        to=body.to,
        subject=body.subject,
        body=body.body,
        in_reply_to=body.in_reply_to,
    )


@router.post("/messages/{message_id}/draft")
async def save_draft_route(
    message_id: str,  # noqa: ARG001 — path param kept for shape parity; draft id comes from himalaya
    body: SendBody,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    return await do_save_draft(
        account=body.account,
        to=body.to,
        subject=body.subject,
        body=body.body,
        in_reply_to=body.in_reply_to,
    )


# NOTE: single-message /flag and /move routes are declared AFTER the bulk
# routes below so FastAPI's path matcher resolves /messages/bulk/{op} to the
# bulk handler instead of treating "bulk" as a {message_id} path parameter.
# The actual handler definitions live near the end of this file.


# ---------------------------------------------------------------------------
# === phase 2.5.6 trash / spam routing + empty-trash bulk action ===
#
# Provider folder layouts diverge: Gmail exposes "[Gmail]/Trash", Outlook
# uses "Deleted Items", iCloud "Trash". `himalaya.find_folder` resolves the
# right canonical name once per (account, kind) (cached 5 min). 422 if no
# matching folder exists for the account.
# ---------------------------------------------------------------------------


class TrashSpamBody(BaseModel):
    account: str = Field(min_length=1)
    folder: str = "INBOX"


class BulkTrashSpamBody(BaseModel):
    account: str = Field(min_length=1)
    folder: str = "INBOX"
    ids: list[str] = Field(default_factory=list)


def _no_kind_folder(kind: str, account: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail=f"no {kind} folder found in {account}",
    )


async def _resolve_kind_folder(account: str, kind: str) -> str:
    _ensure_account(account)
    try:
        target = await himalaya.find_folder(account, kind)
    except himalaya.HimalayaError as exc:
        raise _himalaya_502(exc) from exc
    if not target:
        raise _no_kind_folder(kind, account)
    return target


async def _route_to_kind(
    *, kind: str, account: str, message_id: str, folder_from: str
) -> dict:
    target = await _resolve_kind_folder(account, kind)
    return await do_move(
        account=account,
        message_id=message_id,
        folder_to=target,
        folder_from=folder_from,
    )


async def _bulk_route_to_kind(
    *, kind: str, account: str, folder_from: str, ids: list[str]
) -> dict:
    target = await _resolve_kind_folder(account, kind)
    moved = 0
    failed: list[dict] = []
    for raw in ids:
        mid = str(raw or "").strip()
        if not mid:
            continue
        try:
            await himalaya.move_message(
                account=account,
                message_id=mid,
                folder_to=target,
                folder_from=folder_from,
            )
            db.cache_invalidate(account, mid)
            moved += 1
        except himalaya.HimalayaError as exc:
            failed.append({"id": mid, "error": exc.stderr})
    return {"moved": moved, "failed": failed, "to": target}


# IMPORTANT: bulk routes are declared BEFORE the single-message variants so
# FastAPI's path matcher resolves /messages/bulk/trash to the bulk handler
# rather than treating "bulk" as a {message_id} path parameter.


class BulkFlagBody(BaseModel):
    account: str = Field(min_length=1)
    folder: str = "INBOX"
    flag: str
    value: bool
    ids: list[str] = Field(default_factory=list)


class BulkMoveBody(BaseModel):
    account: str = Field(min_length=1)
    folder_from: str = "INBOX"
    folder_to: str = Field(min_length=1)
    ids: list[str] = Field(default_factory=list)


class BulkArchiveBody(BaseModel):
    account: str = Field(min_length=1)
    folder: str = "INBOX"
    ids: list[str] = Field(default_factory=list)


@router.post("/messages/bulk/trash")
async def bulk_trash_route(
    body: BulkTrashSpamBody,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    return await _bulk_route_to_kind(
        kind="trash",
        account=body.account,
        folder_from=body.folder,
        ids=body.ids,
    )


@router.post("/messages/bulk/flag")
async def bulk_flag_route(
    body: BulkFlagBody,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    if body.flag not in _VALID_FLAGS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"flag must be one of {sorted(_VALID_FLAGS)}",
        )
    _ensure_account(body.account)
    changed = 0
    failed: list[dict] = []
    for raw in body.ids:
        mid = str(raw or "").strip()
        if not mid:
            continue
        try:
            await himalaya.flag_message(
                account=body.account,
                message_id=mid,
                flag=body.flag,
                value=bool(body.value),
                folder=body.folder,
            )
            db.cache_invalidate(body.account, mid)
            changed += 1
        except himalaya.HimalayaError as exc:
            failed.append({"id": mid, "error": exc.stderr})
    return {"changed": changed, "failed": failed, "flag": body.flag, "value": bool(body.value)}


@router.post("/messages/bulk/move")
async def bulk_move_route(
    body: BulkMoveBody,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    _ensure_account(body.account)
    moved = 0
    failed: list[dict] = []
    for raw in body.ids:
        mid = str(raw or "").strip()
        if not mid:
            continue
        try:
            await himalaya.move_message(
                account=body.account,
                message_id=mid,
                folder_to=body.folder_to,
                folder_from=body.folder_from,
            )
            db.cache_invalidate(body.account, mid)
            moved += 1
        except himalaya.HimalayaError as exc:
            failed.append({"id": mid, "error": exc.stderr})
    return {"moved": moved, "failed": failed, "to": body.folder_to}


@router.post("/messages/bulk/archive")
async def bulk_archive_route(
    body: BulkArchiveBody,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    """Archive on Gmail = move INBOX → [Gmail]/All Mail.

    On non-Gmail accounts, we degrade to "Mark seen" (no destructive op,
    matches the spirit of "remove from active view" without losing the
    message). The caller is told which mode ran via ``mode`` in the response.
    """
    _ensure_account(body.account)
    account_row = accounts_mod.get_account(body.account)
    if himalaya.is_gmail_account(account_row):
        try:
            all_mail = await himalaya.find_folder(body.account, "all_mail")
        except himalaya.HimalayaError as exc:
            raise _himalaya_502(exc) from exc
        if not all_mail:
            # Fall back to seen-flag mode if All Mail isn't discoverable.
            return await _bulk_archive_seen(body)
        moved = 0
        failed: list[dict] = []
        for raw in body.ids:
            mid = str(raw or "").strip()
            if not mid:
                continue
            try:
                await himalaya.move_message(
                    account=body.account,
                    message_id=mid,
                    folder_to=all_mail,
                    folder_from=body.folder,
                )
                db.cache_invalidate(body.account, mid)
                moved += 1
            except himalaya.HimalayaError as exc:
                failed.append({"id": mid, "error": exc.stderr})
        return {"mode": "gmail-allmail", "moved": moved, "failed": failed, "to": all_mail}
    return await _bulk_archive_seen(body)


async def _bulk_archive_seen(body: BulkArchiveBody) -> dict:
    changed = 0
    failed: list[dict] = []
    for raw in body.ids:
        mid = str(raw or "").strip()
        if not mid:
            continue
        try:
            await himalaya.flag_message(
                account=body.account,
                message_id=mid,
                flag="seen",
                value=True,
                folder=body.folder,
            )
            db.cache_invalidate(body.account, mid)
            changed += 1
        except himalaya.HimalayaError as exc:
            failed.append({"id": mid, "error": exc.stderr})
    return {"mode": "mark-seen", "changed": changed, "failed": failed}


@router.post("/messages/bulk/spam")
async def bulk_spam_route(
    body: BulkTrashSpamBody,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    return await _bulk_route_to_kind(
        kind="spam",
        account=body.account,
        folder_from=body.folder,
        ids=body.ids,
    )


@router.post("/messages/{message_id}/trash")
async def trash_message_route(
    message_id: str,
    body: TrashSpamBody,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    return await _route_to_kind(
        kind="trash",
        account=body.account,
        message_id=message_id,
        folder_from=body.folder,
    )


@router.post("/messages/{message_id}/spam")
async def spam_message_route(
    message_id: str,
    body: TrashSpamBody,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    return await _route_to_kind(
        kind="spam",
        account=body.account,
        message_id=message_id,
        folder_from=body.folder,
    )


@router.post("/messages/{message_id}/flag")
async def flag_message_route(
    message_id: str,
    body: FlagBody,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    return await do_flag(
        account=body.account,
        message_id=message_id,
        flag=body.flag,
        value=body.value,
        folder=body.folder,
    )


@router.post("/messages/{message_id}/move")
async def move_message_route(
    message_id: str,
    body: MoveBody,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    return await do_move(
        account=body.account,
        message_id=message_id,
        folder_to=body.folder,
        folder_from=body.folder_from,
    )


@router.post("/folders/{folder:path}/empty")
async def empty_trash_route(
    folder: str,
    account: str = Query(..., min_length=1),
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    """Empty the trash folder: flag every envelope deleted, then expunge.

    403 if the supplied folder does not match the account's resolved trash
    folder — empty is a destructive bulk operation we explicitly only allow
    against trash.
    """
    _ensure_account(account)
    try:
        trash = await himalaya.find_folder(account, "trash")
    except himalaya.HimalayaError as exc:
        raise _himalaya_502(exc) from exc
    if not trash:
        raise _no_kind_folder("trash", account)
    if folder != trash:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"empty only allowed on trash folder ({trash!r})",
        )
    try:
        # Drain fully (flags + expunge per pass) — a large trash now actually empties.
        flagged = await himalaya.drain_trash(account=account, folder=folder)
    except himalaya.HimalayaError as exc:
        raise _himalaya_502(exc) from exc
    return {"emptied": flagged, "folder": folder}


# ---------------------------------------------------------------------------
# /api/drafts/* — server-stored compose autosave (plan §2.5.4).
# Bearer write scope. Body field "references" is the IMAP References header.
# ---------------------------------------------------------------------------


class DraftBody(BaseModel):
    account: str = Field(min_length=1)
    to: list[str] | str = Field(default_factory=list)
    cc: list[str] | str = Field(default_factory=list)
    bcc: list[str] | str = Field(default_factory=list)
    subject: str = ""
    body: str = ""
    in_reply_to: str | None = None
    references: str | None = None


def _coerce_addr_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        s = value.strip()
        return [s] if s else []
    if isinstance(value, list):
        return [str(v).strip() for v in value if isinstance(v, (str, int, float)) and str(v).strip()]
    return []


@router.get("/drafts")
def list_drafts_route(
    account: str | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    rows = db.list_drafts(account=account, limit=limit)
    return {"count": len(rows), "drafts": rows}


@router.get("/drafts/{draft_id}")
def get_draft_route(
    draft_id: str,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    row = db.get_draft(draft_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="draft not found")
    return row


@router.put("/drafts/{draft_id}")
def upsert_draft_route(
    draft_id: str,
    body: DraftBody,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    _ensure_account(body.account)
    payload = {
        "id": draft_id,
        "account": body.account,
        "to": _coerce_addr_list(body.to),
        "cc": _coerce_addr_list(body.cc),
        "bcc": _coerce_addr_list(body.bcc),
        "subject": body.subject or "",
        "body": body.body or "",
        "in_reply_to": (body.in_reply_to or "").strip() or None,
        "references": (body.references or "").strip() or None,
    }
    db.upsert_draft(payload)
    saved = db.get_draft(draft_id)
    return saved or payload


@router.delete("/drafts/{draft_id}")
def delete_draft_route(
    draft_id: str,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    removed = db.delete_draft(draft_id)
    if not removed:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="draft not found")
    return {"id": draft_id, "deleted": True}


async def _send_draft(draft: dict) -> dict:
    """Build To/Cc/Bcc + subject/body from a stored draft and dispatch.

    Bcc handling: per plan §2.5.4, set Bcc as a separate header on the
    EmailMessage; SMTP servers route + strip it from the visible envelope.
    """
    account = draft["account"]
    to = list(draft.get("to") or [])
    cc = list(draft.get("cc") or [])
    bcc = list(draft.get("bcc") or [])
    if not (to or cc or bcc):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="draft has no recipients",
        )
    # Build the body string. We piggy-back on do_send for the common path
    # (To-only). For Cc/Bcc we go through himalaya.send_message directly
    # using a custom RFC822 payload that includes Cc/Bcc headers.
    if not cc and not bcc:
        return await do_send(
            account=account,
            to=to or [],
            subject=draft.get("subject") or "",
            body=draft.get("body") or "",
            in_reply_to=draft.get("in_reply_to"),
        )
    # Build a richer EmailMessage with Cc + Bcc headers.
    from email.message import EmailMessage

    _ensure_account(account)
    try:
        from_addr = await himalaya._resolve_email(account)
    except himalaya.HimalayaError as exc:
        raise _himalaya_502(exc) from exc
    msg = EmailMessage()
    msg["From"] = from_addr
    if to:
        msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    if bcc:
        msg["Bcc"] = ", ".join(bcc)
    msg["Subject"] = draft.get("subject") or ""
    if draft.get("in_reply_to"):
        msg["In-Reply-To"] = draft["in_reply_to"]
        refs = draft.get("references") or draft["in_reply_to"]
        msg["References"] = refs
    msg.set_content(draft.get("body") or "")
    payload = msg.as_string().encode("utf-8")
    try:
        out = await himalaya._run("message", "send", "-a", account, stdin=payload)
    except himalaya.HimalayaError as exc:
        raise _himalaya_502(exc) from exc
    sent_id = out.decode("utf-8", errors="replace").strip()
    return {"sent_id": sent_id}


@router.post("/drafts/{draft_id}/send")
async def send_draft_route(
    draft_id: str,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    draft = db.get_draft(draft_id)
    if draft is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="draft not found")
    if draft.get("status") == "sent":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="draft already sent",
        )
    # Plan §2.5.5 write side: if attachments are staged for this draft, build
    # a multipart EmailMessage and bypass himalaya.send_message (which uses
    # the text-only _build_rfc822). Otherwise fall through to the plain path.
    attachments = db.list_draft_attachments(draft_id, include_path=True)
    if attachments:
        result = await _send_draft_with_attachments(draft, attachments)
    else:
        result = await _send_draft(draft)
    db.mark_draft_sent(draft_id)
    # On success only, clean up staged attachments (rows + files on disk).
    if attachments:
        _cleanup_draft_attachments(draft_id)
    return {"id": draft_id, **result}


# ---------------------------------------------------------------------------
# === phase 2.5.5 attachments WRITE side ===
#
# Files are staged on the Pi under config.COMPOSE_ATTACH_DIR/<draft_id>/ as
# "<attach_id>__<original_name>" (mode 600, dir 700). They get cleaned up on
# explicit DELETE, on draft discard (via FK CASCADE / delete_all helper), and
# on successful send.
#
# IMPORTANT: send-time path duplicates the himalaya invocation.
# `mailpi.himalaya.send_message` builds an RFC822 string via `_build_rfc822`
# which uses `EmailMessage.set_content(body)` — text-only. To attach files we
# need to call `EmailMessage.add_attachment` ourselves AFTER set_content, so
# we can't reuse `send_message`. Per the plan's option (b), we duplicate the
# subprocess invocation here (`himalaya._run("message", "send", "-a", account,
# stdin=payload)`) rather than editing himalaya.py to expose a raw helper.
# Keep the two invocations in sync if either side is touched.
# ---------------------------------------------------------------------------


_MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024  # 25 MB hard cap (per-message total).
_WARN_ATTACHMENT_BYTES = 20 * 1024 * 1024  # Soft warn threshold (UI hint).
_UPLOAD_CHUNK = 1024 * 1024  # 1 MB read chunk.


def _safe_filename(raw: str) -> str:
    """Strip path separators + control chars from an uploaded filename so it's
    safe to interpolate into a disk path. Falls back to 'attachment' if empty."""
    if not raw:
        return "attachment"
    base = os.path.basename(str(raw))
    # Replace remaining separators (Windows clients) and NULs.
    cleaned = base.replace("\\", "_").replace("\x00", "")
    cleaned = cleaned.strip().lstrip(".") or "attachment"
    return cleaned[:255]


def _stage_dir_for(draft_id: str) -> Path:
    base = config.ensure_compose_attach_dir() / str(draft_id)
    base.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(base, 0o700)
    except OSError:
        pass
    return base


def _stored_path(draft_id: str, attach_id: str, filename: str) -> Path:
    return _stage_dir_for(draft_id) / f"{attach_id}__{filename}"


def _cleanup_draft_attachments(draft_id: str) -> None:
    """Delete every attachment file + DB row for a draft. Best-effort;
    filesystem errors are logged but never raised."""
    paths = db.delete_all_draft_attachments(draft_id)
    for p in paths:
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass
        except OSError as e:
            log.warning("compose-attachment unlink failed: %s (%s)", p, e)
    # Try to remove the now-empty per-draft staging dir.
    try:
        os.rmdir(config.COMPOSE_ATTACH_DIR / draft_id)
    except OSError:
        pass


async def _stream_to_disk(upload: UploadFile, dest: Path) -> int:
    """Stream the upload to disk in chunks, enforce the per-message cap, and
    return bytes written. Raises HTTPException(413) if the cap is exceeded."""
    written = 0
    # Open the file with mode 600 from the start (avoid the brief 644 window
    # that os.umask alone leaves behind).
    fd = os.open(str(dest), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            while True:
                chunk = await upload.read(_UPLOAD_CHUNK)
                if not chunk:
                    break
                written += len(chunk)
                if written > _MAX_ATTACHMENT_BYTES:
                    f.close()
                    try:
                        os.unlink(dest)
                    except OSError:
                        pass
                    raise HTTPException(
                        status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                        detail=(
                            f"attachment exceeds {_MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB limit"
                        ),
                    )
                f.write(chunk)
    except HTTPException:
        raise
    except Exception:
        try:
            os.unlink(dest)
        except OSError:
            pass
        raise
    return written


@router.post("/drafts/{draft_id}/attachments")
async def upload_draft_attachments(
    draft_id: str,
    files: list[UploadFile] = File(...),
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    """Stage one or more files against an existing draft. Multipart/form-data
    with one or more ``file=`` parts. Per-file and per-draft total caps are
    25 MB; >20 MB warning is surfaced as ``warn_size: true`` on each entry."""
    draft = db.get_draft(draft_id)
    if draft is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="draft not found"
        )

    if not files:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="no files supplied",
        )

    running_total = db.total_draft_attachments_size(draft_id)
    created: list[dict] = []
    written_paths: list[Path] = []  # for rollback on error
    try:
        for upload in files:
            attach_id = str(_uuid.uuid4())
            safe_name = _safe_filename(upload.filename or "attachment")
            content_type = (upload.content_type or "application/octet-stream").strip()
            dest = _stored_path(draft_id, attach_id, safe_name)
            size = await _stream_to_disk(upload, dest)
            written_paths.append(dest)

            # Total cap across all files for this draft.
            if running_total + size > _MAX_ATTACHMENT_BYTES:
                try:
                    os.unlink(dest)
                except OSError:
                    pass
                written_paths.pop()
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail=(
                        f"draft total exceeds {_MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB limit"
                    ),
                )

            row = db.add_draft_attachment(
                attach_id=attach_id,
                draft_id=draft_id,
                filename=safe_name,
                content_type=content_type,
                size=size,
                stored_path=str(dest),
            )
            running_total += size
            row["warn_size"] = size > _WARN_ATTACHMENT_BYTES
            created.append(row)
    except HTTPException:
        # Roll back files we already streamed but did not yet commit to DB
        # (DB rows are committed inline; only files written this request that
        # were not yet associated with a row need cleanup). Rows with paths in
        # `created` have already-persisted entries that we leave intact (caller
        # can DELETE them). Only roll back the in-flight file (already handled
        # above by the unlink), so nothing to do here.
        raise

    return {"draft_id": draft_id, "count": len(created), "attachments": created}


@router.get("/drafts/{draft_id}/attachments")
def list_draft_attachments_route(
    draft_id: str,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    draft = db.get_draft(draft_id)
    if draft is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="draft not found"
        )
    rows = db.list_draft_attachments(draft_id, include_path=False)
    return {"draft_id": draft_id, "count": len(rows), "attachments": rows}


@router.delete(
    "/drafts/{draft_id}/attachments/{attach_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_draft_attachment_route(
    draft_id: str,
    attach_id: str,
    _token: dict = Depends(auth.bearer_required("write")),
) -> Response:
    row = db.get_draft_attachment(attach_id)
    if row is None or row.get("draft_id") != draft_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="attachment not found"
        )
    stored_path = db.delete_draft_attachment(attach_id)
    if stored_path:
        try:
            os.unlink(stored_path)
        except FileNotFoundError:
            pass
        except OSError as e:
            log.warning("compose-attachment unlink failed: %s (%s)", stored_path, e)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _split_ct(content_type: str) -> tuple[str, str]:
    ct = (content_type or "application/octet-stream").split(";", 1)[0].strip()
    if "/" in ct:
        main, sub = ct.split("/", 1)
        return (main or "application", sub or "octet-stream")
    return ("application", "octet-stream")


def _build_message_with_attachments(
    *,
    from_addr: str,
    to: list[str],
    cc: list[str],
    bcc: list[str],
    subject: str,
    body: str,
    in_reply_to: str | None,
    references: str | None,
    attachments: list[dict],
):
    """Construct an EmailMessage with a text body + N file attachments. Caller
    is responsible for ``.as_string().encode()`` and feeding it to himalaya."""
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["From"] = from_addr
    if to:
        msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    if bcc:
        msg["Bcc"] = ", ".join(bcc)
    msg["Subject"] = subject or ""
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = references or in_reply_to
    msg.set_content(body or "")
    for att in attachments:
        path = att.get("stored_path")
        if not path:
            continue
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError as e:
            log.warning("compose-attachment read failed: %s (%s)", path, e)
            continue
        maintype, subtype = _split_ct(att.get("content_type") or "")
        msg.add_attachment(
            data,
            maintype=maintype,
            subtype=subtype,
            filename=att.get("filename") or "attachment",
        )
    return msg


async def _send_draft_with_attachments(
    draft: dict, attachments: list[dict]
) -> dict:
    """Multipart variant of `_send_draft` for drafts with staged attachments.

    See module docstring above: this duplicates the himalaya `_run("message",
    "send", ...)` invocation rather than editing himalaya.py.
    """
    account = draft["account"]
    to = list(draft.get("to") or [])
    cc = list(draft.get("cc") or [])
    bcc = list(draft.get("bcc") or [])
    if not (to or cc or bcc):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="draft has no recipients",
        )
    _ensure_account(account)
    try:
        from_addr = await himalaya._resolve_email(account)
    except himalaya.HimalayaError as exc:
        raise _himalaya_502(exc) from exc

    msg = _build_message_with_attachments(
        from_addr=from_addr,
        to=to,
        cc=cc,
        bcc=bcc,
        subject=draft.get("subject") or "",
        body=draft.get("body") or "",
        in_reply_to=draft.get("in_reply_to"),
        references=draft.get("references"),
        attachments=attachments,
    )
    payload = msg.as_string().encode("utf-8")
    try:
        out = await himalaya._run("message", "send", "-a", account, stdin=payload)
    except himalaya.HimalayaError as exc:
        # Send failed — DO NOT clean up attachments; user may want to retry.
        raise _himalaya_502(exc) from exc
    sent_id = out.decode("utf-8", errors="replace").strip()
    return {"sent_id": sent_id}
