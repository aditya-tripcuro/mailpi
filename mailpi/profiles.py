"""Auto profile extraction from inbound + outbound mail.

Senders always become profiles (kind='person'). Recipients (To/Cc) only
when the message's From: is one of YOUR configured account addresses — i.e.
people you actively wrote to, not bulk-list participants you happen to be
on. Each linkage gets stashed in entity_mentions with folder + subject +
date_iso so the entity detail page can render envelope rows without
re-fetching from IMAP.

The classify-new background worker (mailpi/ui/routes.py:_classify_new_worker)
drives this on every successful mbsync cycle.
"""
from __future__ import annotations

import logging
from email.utils import getaddresses, parseaddr

from . import entities as entities_mod

log = logging.getLogger("mailpi.profiles")


# ---------------------------------------------------------------------------
# Envelope address parsing — himalaya envelope JSON shapes
# ---------------------------------------------------------------------------


def _coerce_addr_field(value) -> list[tuple[str, str]]:
    """Normalize a himalaya envelope `from`/`to`/`cc` field into
    [(email_lower, display_name), ...]. Tolerates dict, list-of-dict, str,
    list-of-str, and the occasional None.
    """
    if not value:
        return []
    if isinstance(value, str):
        name, addr = parseaddr(value)
        addr = (addr or "").strip().lower()
        return [(addr, (name or "").strip())] if addr else []
    if isinstance(value, dict):
        addr = (value.get("addr") or value.get("address") or value.get("email") or "").strip().lower()
        name = (value.get("name") or "").strip()
        return [(addr, name)] if addr else []
    if isinstance(value, list):
        out: list[tuple[str, str]] = []
        for item in value:
            out.extend(_coerce_addr_field(item))
        return out
    return []


def _envelope_date_iso(env: dict) -> str | None:
    """Best-effort ISO date from envelope. himalaya returns several shapes."""
    for key in ("date", "internal_date", "date_iso"):
        v = env.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
        if isinstance(v, dict):
            # himalaya 1.x sometimes returns {"value": "...", "tz": "..."}.
            inner = v.get("value") or v.get("iso") or v.get("date")
            if isinstance(inner, str) and inner.strip():
                return inner.strip()
    return None


def _envelope_subject(env: dict) -> str:
    return str(env.get("subject") or "").strip()


def _envelope_id(env: dict) -> str:
    return str(env.get("id") or env.get("message_id") or "").strip()


# ---------------------------------------------------------------------------
# Public API — called by the post-mbsync worker
# ---------------------------------------------------------------------------


def _upsert_person(
    *,
    email: str,
    display_name: str,
    account: str,
    message_id: str,
    role: str,
    folder: str,
    subject: str,
    date_iso: str | None,
) -> None:
    """Upsert one person entity + mention. Idempotent."""
    if not email or not message_id:
        return
    fields: dict = {"emails": [email]}
    aliases: list[str] = []
    if display_name and display_name.lower() != email:
        fields["names"] = [display_name]
        aliases.append(display_name)
    try:
        entities_mod.upsert_entity(
            name=email,
            kind="person",
            fields=fields,
            aliases=aliases or None,
            source_account=account,
            source_message_id=message_id,
            role=role,
        )
        # The upsert path adds a bare mention; backfill the envelope metadata
        # (subject/date/folder) via a second pass directly. add_entity_mention
        # is INSERT OR UPDATE so this is idempotent.
        from . import db
        with db.get_conn() as conn:
            row = db.get_entity_by_name(conn, email)
            if row is None:
                return
            db.add_entity_mention(
                conn,
                int(row["id"]),
                account,
                message_id,
                role=role,
                folder=folder,
                subject=subject,
                date_iso=date_iso,
            )
    except Exception as exc:
        log.warning("profile upsert failed for %s/%s: %s", account, message_id, exc)


def upsert_from_envelope(envelope: dict, account: str, *, folder: str = "INBOX") -> None:
    """Senders-only path. Pulls envelope['from'] and creates/updates one
    person profile. Adds a 'from' mention with envelope metadata."""
    msg_id = _envelope_id(envelope)
    if not msg_id:
        return
    senders = _coerce_addr_field(envelope.get("from") or envelope.get("from_addr"))
    if not senders:
        return
    subject = _envelope_subject(envelope)
    date_iso = _envelope_date_iso(envelope)
    for email, name in senders:
        _upsert_person(
            email=email,
            display_name=name,
            account=account,
            message_id=msg_id,
            role="from",
            folder=folder,
            subject=subject,
            date_iso=date_iso,
        )


def upsert_outbound(
    envelope: dict,
    account: str,
    my_emails: set[str],
    *,
    folder: str,
) -> None:
    """Outbound-recipient path. Walks To: and Cc:; only acts when the
    envelope's From: is one of `my_emails` (defensive — we're scanning
    Sent, so this should already hold). Skips recipients that are themselves
    in `my_emails` (don't profile yourself)."""
    msg_id = _envelope_id(envelope)
    if not msg_id:
        return
    senders = _coerce_addr_field(envelope.get("from"))
    sender_addrs = {s[0] for s in senders}
    if not (sender_addrs & my_emails):
        return  # Not actually outbound by us; bail.
    subject = _envelope_subject(envelope)
    date_iso = _envelope_date_iso(envelope)
    for role_key, role in (("to", "to"), ("cc", "cc")):
        recips = _coerce_addr_field(envelope.get(role_key))
        for email, name in recips:
            if not email or email in my_emails:
                continue
            _upsert_person(
                email=email,
                display_name=name,
                account=account,
                message_id=msg_id,
                role=role,
                folder=folder,
                subject=subject,
                date_iso=date_iso,
            )


def my_emails() -> set[str]:
    """Set of lowercased addresses across all real accounts + aliases."""
    from . import accounts as accounts_mod

    out: set[str] = set()
    for a in accounts_mod.list_accounts():
        addr = (a.get("email") or "").strip().lower()
        if addr:
            out.add(addr)
    return out
