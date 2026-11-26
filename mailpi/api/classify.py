"""Classification API — categories, rules, manual reclassify. Plan §2."""
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field

from .. import auth, classify, db, himalaya

router = APIRouter()


# ---- Categories ---------------------------------------------------------


@router.get("/categories")
def list_categories(_t: dict = Depends(auth.bearer_required("read"))) -> list[dict]:
    return db.list_categories()


class CategoryBody(BaseModel):
    name: str = Field(min_length=1)
    display: str = ""
    color: str = "#888"
    sort_order: int = 100


@router.post("/categories", status_code=status.HTTP_201_CREATED)
def upsert_category(body: CategoryBody, _t: dict = Depends(auth.bearer_required("write"))) -> dict:
    return db.upsert_category(
        name=body.name,
        display=body.display or body.name,
        color=body.color,
        sort_order=body.sort_order,
    )


@router.delete("/categories/{name}")
def delete_category(name: str, _t: dict = Depends(auth.bearer_required("write"))) -> dict:
    ok = db.delete_category(name)
    if not ok:
        raise HTTPException(status_code=404, detail=f"category {name!r} not found")
    return {"deleted": name}


# ---- Rules --------------------------------------------------------------


@router.get("/classification-rules")
def list_rules(_t: dict = Depends(auth.bearer_required("read"))) -> list[dict]:
    return db.list_rules()


class RuleBody(BaseModel):
    priority: int = 100
    sender_pattern: str | None = None
    subject_pattern: str | None = None
    category: str
    enabled: bool = True


@router.post("/classification-rules", status_code=status.HTTP_201_CREATED)
def create_rule(body: RuleBody, _t: dict = Depends(auth.bearer_required("write"))) -> dict:
    try:
        rule_id = db.insert_rule(
            priority=body.priority,
            sender_pattern=body.sender_pattern,
            subject_pattern=body.subject_pattern,
            category=body.category,
            enabled=body.enabled,
        )
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    return {"id": rule_id}


class RulePatch(BaseModel):
    priority: int | None = None
    sender_pattern: str | None = None
    subject_pattern: str | None = None
    category: str | None = None
    enabled: bool | None = None


@router.put("/classification-rules/{rule_id}")
def update_rule(rule_id: int, body: RulePatch, _t: dict = Depends(auth.bearer_required("write"))) -> dict:
    ok = db.update_rule(
        rule_id,
        priority=body.priority,
        sender_pattern=body.sender_pattern,
        subject_pattern=body.subject_pattern,
        category=body.category,
        enabled=body.enabled,
    )
    if not ok:
        raise HTTPException(status_code=404, detail=f"rule {rule_id} not found")
    return {"updated": rule_id}


@router.delete("/classification-rules/{rule_id}")
def delete_rule(rule_id: int, _t: dict = Depends(auth.bearer_required("write"))) -> dict:
    ok = db.delete_rule(rule_id)
    if not ok:
        raise HTTPException(status_code=404, detail=f"rule {rule_id} not found")
    return {"deleted": rule_id}


# ---- Manual classify ----------------------------------------------------


@router.post("/messages/{message_id}/classify")
async def classify_one(
    message_id: str,
    account: str,
    folder: str = "INBOX",
    force: bool = False,
    _t: dict = Depends(auth.bearer_required("write")),
) -> dict:
    """Manually trigger classification for one message. ?force=1 re-runs."""
    # Need a minimal envelope shape — re-fetch via himalaya read for headers.
    try:
        envelope = await _envelope_for(account, folder, message_id)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"fetch failed: {e}") from e
    row = await classify.classify_message(account, envelope, force=force)
    return row or {"error": "no message_id"}


async def _envelope_for(account: str, folder: str, message_id: str) -> dict:
    """Synthesize an envelope dict (sender, subject, id) via himalaya.read_message.

    The old implementation piped `message read -o json` into
    email.message_from_string(json.loads(text)) — passing a dict where a
    string is required — so this endpoint 502'd on every call."""
    msg = await himalaya.read_message(account, message_id, folder)
    return {
        "id": message_id,
        "from": (msg.get("from") or ""),
        "subject": (msg.get("subject") or ""),
    }
