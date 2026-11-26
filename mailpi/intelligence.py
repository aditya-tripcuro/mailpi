"""Local-LLM intelligence — sender classification + message summaries.
Phase 4+ roadmap, Phase 5.

These run on a *dedicated* background worker (run_intelligence_worker),
separate from the classification worker, with a hard per-run cap and a small
concurrency limit — a slow Pi-hosted model must never stall the sync-hook or
pile up overlapping runs. Everything no-ops when no LLM provider is
configured.
"""
import asyncio
import logging
import os

from . import accounts as accounts_mod
from . import db, himalaya, llm_provider

log = logging.getLogger("mailpi.intelligence")

# Conservative defaults — a local model on the Pi is slow.
_CONCURRENCY = max(1, int(os.environ.get("MAILPI_INTEL_CONCURRENCY", "2")))
_MAX_SUMMARIES = int(os.environ.get("MAILPI_INTEL_MAX_SUMMARIES", "5"))
_MAX_SENDERS = int(os.environ.get("MAILPI_INTEL_MAX_SENDERS", "25"))
_SCAN_SIZE = int(os.environ.get("MAILPI_INTEL_SCAN_SIZE", "100"))

_SENDER_KINDS = db.SENDER_KINDS
_worker_running = False


# ---------------------------------------------------------------------------
# Envelope helpers
# ---------------------------------------------------------------------------


def _env_from(env: dict) -> tuple[str, str]:
    """Return (addr_lower, display_name) from an envelope's `from` field."""
    f = env.get("from") or env.get("from_addr") or {}
    if isinstance(f, list) and f:
        f = f[0]
    if isinstance(f, dict):
        addr = (f.get("addr") or f.get("address") or f.get("email") or "").strip().lower()
        return addr, str(f.get("name") or "")
    if isinstance(f, str):
        return f.strip().lower(), ""
    return "", ""


def _match_kind(reply: str) -> str | None:
    low = (reply or "").strip().lower()
    for k in _SENDER_KINDS:
        if k in low:
            return k
    return None


# ---------------------------------------------------------------------------
# Sender classification
# ---------------------------------------------------------------------------


async def classify_sender(
    addr: str, display_name: str = "", subject_sample: str = ""
) -> dict | None:
    """Classify one sender address into a db.SENDER_KINDS value. Cached — a
    second call for the same address returns the stored row. Returns None when
    no provider is configured / the budget is spent / the reply is unusable."""
    addr = (addr or "").strip().lower()
    if not addr:
        return None
    existing = db.get_sender_classification(addr)
    if existing is not None:
        return existing
    provider = llm_provider.get_provider()
    if provider is None or not llm_provider.under_budget():
        return None
    prompt = (
        f"Sender address: {addr}\n"
        f"Display name: {display_name}\n"
        f"Example subject: {subject_sample}\n\n"
        "Classify this email sender into exactly one of: "
        + ", ".join(_SENDER_KINDS) + "."
    )
    try:
        reply = await provider.complete(
            system=(
                "You classify email senders. Reply with ONLY one word from the "
                "allowed list — no punctuation, no explanation."
            ),
            prompt=prompt,
            max_tokens=12,
        )
    except Exception as exc:
        log.warning("classify_sender failed for %s: %s", addr, exc)
        return None
    kind = _match_kind(reply)
    if kind is None:
        log.warning("classify_sender: unusable reply %r for %s", reply, addr)
        return None
    llm_provider.note_spend(provider.last_estimated_cost_usd)
    db.upsert_sender_classification(
        sender_addr=addr, kind=kind, confidence=1.0, source="llm"
    )
    return db.get_sender_classification(addr)


# ---------------------------------------------------------------------------
# Message summaries
# ---------------------------------------------------------------------------


async def summarize_message(
    account: str, message_id: str, subject: str, body: str
) -> dict | None:
    """Summarise one message in 1-2 sentences. Cached per (account, id)."""
    existing = db.get_message_summary(account, message_id)
    if existing is not None:
        return existing
    body = (body or "").strip()
    if not body:
        return None
    provider = llm_provider.get_provider()
    if provider is None or not llm_provider.under_budget():
        return None
    try:
        reply = await provider.complete(
            system="Summarise this email in 1-2 plain sentences. No preamble.",
            prompt=f"Subject: {subject}\n\n{body[:4000]}",
            max_tokens=160,
        )
    except Exception as exc:
        log.warning("summarize_message failed for %s/%s: %s", account, message_id, exc)
        return None
    summary = (reply or "").strip()
    if not summary:
        return None
    llm_provider.note_spend(provider.last_estimated_cost_usd)
    db.upsert_message_summary(
        account=account, message_id=message_id, summary=summary,
        model=getattr(provider, "model", ""),
    )
    return db.get_message_summary(account, message_id)


# ---------------------------------------------------------------------------
# Background worker — triggered fire-and-forget from the sync-hook
# ---------------------------------------------------------------------------


async def _summarise_one(account: str, env: dict, sem: asyncio.Semaphore) -> None:
    mid = str(env.get("id") or env.get("message_id") or "").strip()
    if not mid:
        return
    async with sem:
        try:
            msg = await himalaya.read_message(account, mid)
            await summarize_message(
                account, mid, msg.get("subject") or "", msg.get("text_body") or ""
            )
        except Exception as exc:
            log.warning("summarise worker failed for %s/%s: %s", account, mid, exc)


async def run_intelligence_worker() -> None:
    """Classify unseen senders + summarise recent un-summarised INBOX mail.

    Hard-bounded: at most _MAX_SUMMARIES summaries and _MAX_SENDERS sender
    classifications per run, concurrency _CONCURRENCY. A module flag prevents
    overlapping runs if the LLM is slower than the sync interval. No-ops
    entirely when no provider is configured."""
    global _worker_running
    if _worker_running:
        log.info("intelligence worker already running — skipping this trigger")
        return
    if llm_provider.get_provider() is None:
        return
    _worker_running = True
    try:
        summarised = 0
        classified = 0
        sem = asyncio.Semaphore(_CONCURRENCY)
        for account in accounts_mod.list_real_account_names():
            try:
                envs = await himalaya.list_envelopes(
                    account, "INBOX", page=1, size=_SCAN_SIZE
                )
            except Exception as exc:
                log.warning("intelligence: list_envelopes failed for %s: %s", account, exc)
                continue

            # Sender classification — one LLM call per unseen unique sender.
            seen: set[str] = set()
            for env in envs:
                if classified >= _MAX_SENDERS:
                    break
                addr, name = _env_from(env)
                if not addr or addr in seen:
                    continue
                seen.add(addr)
                if db.get_sender_classification(addr) is not None:
                    continue
                if not llm_provider.under_budget():
                    break
                if await classify_sender(addr, name, str(env.get("subject") or "")):
                    classified += 1

            # Summaries — bounded; each needs a (slow) read_message.
            todo = []
            for env in envs:
                if summarised + len(todo) >= _MAX_SUMMARIES:
                    break
                mid = str(env.get("id") or env.get("message_id") or "").strip()
                if mid and db.get_message_summary(account, mid) is None:
                    todo.append(env)
            if todo:
                await asyncio.gather(*(_summarise_one(account, e, sem) for e in todo))
                summarised += len(todo)
            if summarised >= _MAX_SUMMARIES and classified >= _MAX_SENDERS:
                break
        if summarised or classified:
            log.info(
                "intelligence worker: %d summaries, %d senders classified",
                summarised, classified,
            )
    finally:
        _worker_running = False
