"""HTTP endpoints for entity profiles (plan §4.2).

All routes mounted under ``/api/entities/*``. Bearer auth — read scope for
GETs, write scope for POST/DELETE. Business logic lives in
``mailpi.entities``; this module is JSON shape + status codes only.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from .. import auth
from .. import entities as entities_mod

router = APIRouter()


# ---------------------------------------------------------------------------
# Pydantic bodies
# ---------------------------------------------------------------------------


class UpsertBody(BaseModel):
    name: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    fields: dict = Field(default_factory=dict)
    aliases: list[str] | None = None
    source_message_id: str | None = None
    source_account: str | None = None
    role: str | None = None


class LinkBody(BaseModel):
    account: str = Field(min_length=1)
    message_id: str = Field(min_length=1)
    role: str | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ensure_kind(kind: str) -> None:
    if kind not in entities_mod.VALID_KINDS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"kind must be one of {list(entities_mod.VALID_KINDS)!r}, got {kind!r}"
            ),
        )


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.get("/entities")
def list_entities_route(
    kind: str | None = Query(None),
    q: str | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    _token: dict = Depends(auth.bearer_required("read")),
) -> dict:
    if kind is not None:
        _ensure_kind(kind)
    # Fetch one extra row to compute has_more without a COUNT(*) pass.
    rows = entities_mod.list_entities(
        kind=kind, query=q, limit=limit + 1, offset=offset
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    return {
        "count": len(rows),
        "limit": limit,
        "offset": offset,
        "has_more": has_more,
        "entities": rows,
    }


@router.get("/entities/in-message")
def entities_in_message_route(
    account: str = Query(..., min_length=1),
    message_id: str = Query(..., min_length=1),
    _token: dict = Depends(auth.bearer_required("read")),
) -> dict:
    rows = entities_mod.get_entities_in_message(account, message_id)
    return {
        "account": account,
        "message_id": message_id,
        "count": len(rows),
        "entities": rows,
    }


@router.get("/entities/{name:path}")
def get_entity_route(
    name: str,
    _token: dict = Depends(auth.bearer_required("read")),
) -> dict:
    row = entities_mod.get_entity(name)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown entity: {name!r}"
        )
    return row


@router.post("/entities")
def upsert_entity_route(
    body: UpsertBody,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    _ensure_kind(body.kind)
    try:
        row = entities_mod.upsert_entity(
            name=body.name,
            kind=body.kind,
            fields=body.fields or {},
            aliases=body.aliases or None,
            source_message_id=body.source_message_id,
            source_account=body.source_account,
            role=body.role,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    return row


@router.delete("/entities/{name:path}")
def delete_entity_route(
    name: str,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    result = entities_mod.delete_entity(name)
    if not result.get("deleted"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown entity: {name!r}"
        )
    return {"name": name, "deleted": True}


@router.post("/entities/{name:path}/link")
def link_entity_route(
    name: str,
    body: LinkBody,
    _token: dict = Depends(auth.bearer_required("write")),
) -> dict:
    result = entities_mod.link_entity_to_message(
        name=name,
        account=body.account,
        message_id=body.message_id,
        role=body.role,
    )
    if not result.get("linked"):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown entity: {name!r}"
        )
    return result
