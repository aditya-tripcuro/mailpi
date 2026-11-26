"""Hybrid message classification: rules first, LLM fallback. Plan §2."""
import asyncio
import logging
from datetime import datetime, timezone

from . import db, llm_provider

log = logging.getLogger("mailpi.classify")

FALLBACK_CATEGORY = "other"


def _envelope_sender(env: dict) -> str:
    f = env.get("from") or env.get("from_addr") or {}
    if isinstance(f, dict):
        return (f.get("addr") or f.get("address") or f.get("email") or "").lower()
    if isinstance(f, str):
        return f.lower()
    if isinstance(f, list) and f:
        return _envelope_sender({"from": f[0]})
    return ""


def _envelope_subject(env: dict) -> str:
    return str(env.get("subject") or "").strip()


def _like(text: str, pattern: str) -> bool:
    """Case-insensitive SQL LIKE — % = any, _ = single. ASCII-only fold."""
    if not pattern:
        return False
    text = (text or "").lower()
    pat = pattern.lower()
    # Translate SQL LIKE to a python state machine: simpler to use fnmatch
    # with '%'→'*', '_'→'?'. Escape glob's own [].
    import fnmatch
    glob_pat = pat.replace("[", "[[]").replace("%", "*").replace("_", "?")
    return fnmatch.fnmatchcase(text, glob_pat)


def apply_rules(envelope: dict) -> str | None:
    """First matching enabled rule wins. Returns category slug or None."""
    rules = db.list_rules(enabled_only=True)
    if not rules:
        return None
    sender = _envelope_sender(envelope)
    subject = _envelope_subject(envelope)
    for r in rules:
        sp = r.get("sender_pattern")
        jp = r.get("subject_pattern")
        if sp and not _like(sender, sp):
            continue
        if jp and not _like(subject, jp):
            continue
        if not sp and not jp:
            continue
        return r["category"]
    return None


async def classify_message(
    account: str,
    envelope: dict,
    *,
    force: bool = False,
    body_excerpt: str | None = None,
) -> dict | None:
    """Classify one message; persist + return the row.

    Order: existing → rule → LLM → fallback. Returns the persisted dict, or
    None if there was no message_id to key on.
    """
    msg_id = str(envelope.get("id") or envelope.get("message_id") or "").strip()
    if not msg_id:
        return None

    if not force:
        existing = db.get_classification(account, msg_id)
        if existing is not None:
            return existing

    cat = apply_rules(envelope)
    if cat:
        db.upsert_classification(
            account=account, message_id=msg_id,
            category=cat, source="rule", confidence=1.0,
        )
        return db.get_classification(account, msg_id)

    provider = llm_provider.get_provider()
    if provider is not None and llm_provider.under_budget():
        categories = [c["name"] for c in db.list_categories()] or [FALLBACK_CATEGORY]
        sender = _envelope_sender(envelope)
        subject = _envelope_subject(envelope)
        excerpt = (body_excerpt or "")[:2000]
        try:
            cat, conf = await provider.classify(
                sender=sender, subject=subject,
                body_excerpt=excerpt, categories=categories,
            )
            if cat not in categories:
                cat = FALLBACK_CATEGORY
                conf = 0.0
            db.upsert_classification(
                account=account, message_id=msg_id,
                category=cat, source="llm", confidence=float(conf),
            )
            llm_provider.note_spend(provider.last_estimated_cost_usd)
            return db.get_classification(account, msg_id)
        except Exception as exc:
            log.warning("llm classify failed for %s/%s: %s", account, msg_id, exc)

    db.upsert_classification(
        account=account, message_id=msg_id,
        category=FALLBACK_CATEGORY, source="rule" if cat else "llm",
        confidence=0.0,
    )
    return db.get_classification(account, msg_id)


async def classify_envelopes(account: str, envelopes: list[dict], *, concurrency: int = 4) -> int:
    """Classify a batch concurrently. Returns count of new rows written."""
    sem = asyncio.Semaphore(max(1, int(concurrency)))
    written = 0

    async def one(env: dict):
        nonlocal written
        async with sem:
            try:
                r = await classify_message(account, env)
                if r is not None:
                    written += 1
            except Exception as exc:
                log.warning("classify error: %s", exc)

    await asyncio.gather(*(one(e) for e in envelopes))
    return written
