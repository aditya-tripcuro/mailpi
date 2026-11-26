"""Webhook emitter — pushes a readable JSON event to registered subscriber
URLs whenever new INBOX mail arrives. Phase 4+ roadmap, Phase 2.

Design:
  * Detection is a direct Maildir scan (mailpi.maildir) — no himalaya
    subprocess. Dedupe key = the Maildir unique filename.
  * webhook_deliveries is a durable outbox: a row per (subscriber, message)
    with a UNIQUE constraint, so INSERT OR IGNORE makes enqueue idempotent.
  * A new subscriber is *seeded* — every message currently in INBOX/new is
    recorded status='seeded', so adding a subscriber never blasts the
    existing inbox; only mail arriving afterwards is delivered.
  * Delivery is fire-and-forget HTTP POST, HMAC-signed. A failed POST leaves
    the row 'pending' for the next retry; the retry worker runs after every
    sync and once on mailpi-web startup.

Subscriber CRUD is intentionally cookie-session-gated (UI only) — registering
an arbitrary callback URL is an SSRF vector, so it is not exposed to bearer
API tokens. validate_subscriber_url is the SSRF gate.
"""
import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import socket
from datetime import datetime, timezone
from urllib.parse import urlparse

import httpx

from . import accounts as accounts_mod
from . import crypto
from . import db, maildir

log = logging.getLogger("mailpi.webhooks")

SCHEMA_VERSION = "mailpi.webhook.v1"
EVENT_MAIL_RECEIVED = "mail.received"
MAX_ATTEMPTS = 12          # ~ retried across many sync cycles before giving up
_BODY_LIMIT = 20000        # cap body_text in the payload
_TAILNET = ipaddress.ip_network("100.64.0.0/10")  # Tailscale CGNAT range


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# SSRF gate
# ---------------------------------------------------------------------------


def validate_subscriber_url(url: str) -> None:
    """Raise ValueError if ``url`` is unsafe as a webhook callback target.

    Policy: https to anywhere; plain http only to loopback / private / the
    Tailscale tailnet. Link-local (incl. the 169.254.169.254 cloud-metadata
    address), multicast and unspecified addresses are always rejected. The
    host is resolved and every resulting IP is checked.
    """
    url = (url or "").strip()
    p = urlparse(url)
    if p.scheme not in ("http", "https"):
        raise ValueError("url must start with http:// or https://")
    host = p.hostname
    if not host:
        raise ValueError("url has no host")
    try:
        infos = socket.getaddrinfo(host, p.port or 0, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise ValueError(f"cannot resolve host {host!r}: {exc}")
    ips = {info[4][0] for info in infos}
    if not ips:
        raise ValueError(f"host {host!r} resolved to no addresses")
    for ip_s in ips:
        ip = ipaddress.ip_address(ip_s)
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise ValueError(f"url resolves to a forbidden address: {ip}")
        if p.scheme == "http":
            ok = ip.is_loopback or ip.is_private or (ip in _TAILNET)
            if not ok:
                raise ValueError(
                    "plain http is allowed only to loopback / private / "
                    "tailnet hosts — use https for public URLs"
                )


# ---------------------------------------------------------------------------
# Subscriber CRUD
# ---------------------------------------------------------------------------


def _sub_view(row) -> dict:
    return {
        "id": row["id"],
        "url": row["url"],
        "label": row["label"],
        "events": row["events"],
        "active": bool(row["active"]),
        "created_at": row["created_at"],
        "has_enc_key": bool(row["enc_key"]),
    }


def list_subscribers() -> list[dict]:
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT id, url, label, events, active, created_at, enc_key "
            "FROM webhook_subscribers ORDER BY created_at DESC"
        ).fetchall()
        return [_sub_view(r) for r in rows]


def get_subscriber(sub_id: int) -> dict | None:
    """Full row incl. the signing secret + enc_key (decrypted) — internal use
    only."""
    with db.get_conn() as conn:
        row = conn.execute(
            "SELECT id, url, secret, enc_key, label, events, active, created_at "
            "FROM webhook_subscribers WHERE id=?",
            (int(sub_id),),
        ).fetchone()
        if not row:
            return None
        out = dict(row)
        out["secret"] = crypto.decrypt_stored(out["secret"])
        out["enc_key"] = crypto.decrypt_stored(out["enc_key"]) if out["enc_key"] else None
        return out


def _active_subscribers_full() -> list[dict]:
    """Full rows (incl. decrypted secret + enc_key) for every active
    subscriber — internal; used by the fanout to encrypt per subscriber."""
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT id, url, secret, enc_key FROM webhook_subscribers WHERE active=1"
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["secret"] = crypto.decrypt_stored(d["secret"])
        d["enc_key"] = crypto.decrypt_stored(d["enc_key"]) if d["enc_key"] else None
        out.append(d)
    return out


def add_subscriber(
    url: str,
    label: str = "",
    events: str = EVENT_MAIL_RECEIVED,
    *,
    encrypt: bool = False,
) -> dict:
    """Validate the URL, create a subscriber, and seed it against the current
    inbox so it never receives pre-existing mail. With ``encrypt=True`` a
    per-subscriber Fernet key is generated (Phase 6a). Returns the view dict —
    the HMAC secret (and the enc_key, if any) are included once so the caller
    can show them."""
    url = (url or "").strip()
    validate_subscriber_url(url)
    secret = secrets.token_urlsafe(32)
    enc_key: str | None = None
    if encrypt:
        from cryptography.fernet import Fernet

        enc_key = Fernet.generate_key().decode("ascii")
    # HMAC secret + per-subscriber Fernet key are stored encrypted at rest
    # (upgrade 4); decrypt_stored in the readers keeps delivery logic unchanged.
    with db.get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO webhook_subscribers"
            "(url, secret, enc_key, label, events, active, created_at) "
            "VALUES(?,?,?,?,?,1,?)",
            (url, crypto.encrypt_str(secret),
             crypto.encrypt_str(enc_key) if enc_key else None,
             (label or "").strip(),
             (events or EVENT_MAIL_RECEIVED).strip(), _now_iso()),
        )
        sub_id = int(cur.lastrowid)
    seeded = _seed_subscriber(sub_id)
    log.info("webhook subscriber %d added (%s, encrypt=%s); seeded %d messages",
             sub_id, url, bool(enc_key), seeded)
    return {"id": sub_id, "url": url, "label": label, "secret": secret,
            "enc_key": enc_key, "events": events, "seeded": seeded}


def delete_subscriber(sub_id: int) -> bool:
    """Delete a subscriber; its webhook_deliveries cascade (FK ON DELETE)."""
    with db.get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM webhook_subscribers WHERE id=?", (int(sub_id),)
        )
        return (cur.rowcount or 0) > 0


def set_active(sub_id: int, active: bool) -> bool:
    with db.get_conn() as conn:
        cur = conn.execute(
            "UPDATE webhook_subscribers SET active=? WHERE id=?",
            (1 if active else 0, int(sub_id)),
        )
        return (cur.rowcount or 0) > 0


def delivery_stats() -> dict:
    """Counts per status across all subscribers — for the settings UI."""
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM webhook_deliveries GROUP BY status"
        ).fetchall()
        return {r["status"]: int(r["n"]) for r in rows}


def _seed_subscriber(sub_id: int) -> int:
    """Record every message currently in INBOX/new as 'seeded' for this
    subscriber, so the fanout's INSERT OR IGNORE skips them. Returns the count."""
    now = _now_iso()
    n = 0
    with db.get_conn() as conn:
        for account in accounts_mod.list_real_account_names():
            for mkey, _path in maildir.iter_inbox_new(account):
                cur = conn.execute(
                    "INSERT OR IGNORE INTO webhook_deliveries"
                    "(subscriber_id, account, message_key, payload_json, status, "
                    " created_at) VALUES(?,?,?,'','seeded',?)",
                    (sub_id, account, mkey, now),
                )
                n += cur.rowcount or 0
    return n


# ---------------------------------------------------------------------------
# Event payload
# ---------------------------------------------------------------------------


def _body_text(msg) -> str:
    """Best-effort readable body — prefer text/plain, fall back to a crude
    HTML strip."""
    try:
        plain = msg.get_body(preferencelist=("plain",))
        if plain is not None:
            return str(plain.get_content())
        html = msg.get_body(preferencelist=("html",))
        if html is not None:
            import re
            return re.sub(r"<[^>]+>", " ", str(html.get_content()))
    except Exception:  # malformed MIME — degrade rather than crash the fanout
        pass
    return ""


def build_event(account: str, msg) -> dict:
    """Readable mailpi.webhook.v1 event from a parsed email.message.Message."""
    text = _body_text(msg).strip()
    return {
        "event": EVENT_MAIL_RECEIVED,
        "schema": SCHEMA_VERSION,
        "account": account,
        "message_id": str(msg.get("Message-ID") or "").strip(),
        "from": str(msg.get("From") or ""),
        "to": str(msg.get("To") or ""),
        "subject": str(msg.get("Subject") or ""),
        "date": str(msg.get("Date") or ""),
        "snippet": text[:200],
        "body_text": text[:_BODY_LIMIT],
    }


# ---------------------------------------------------------------------------
# Fanout — enqueue deliveries for new mail
# ---------------------------------------------------------------------------


async def fanout_new_mail() -> int:
    """Scan every account's INBOX/new and enqueue a pending delivery for each
    (subscriber, new message) pair. Idempotent — the UNIQUE constraint plus
    INSERT OR IGNORE means re-scanning the same message is a no-op. Returns
    the number of new deliveries enqueued, then drains the retry queue."""
    active = _active_subscribers_full()
    if not active:
        return 0
    subs_by_id = {s["id"]: s for s in active}
    active_ids = list(subs_by_id)
    enqueued = 0
    now = _now_iso()
    for account in accounts_mod.list_real_account_names():
        # One query per account, not one per message: load every recorded
        # (message_key -> {subscriber_ids}) up front so the per-message check
        # is an in-memory set lookup. INBOX/new can hold tens of thousands of
        # files; a query each would be tens of thousands of round-trips.
        covered: dict[str, set[int]] = {}
        with db.get_conn() as conn:
            for r in conn.execute(
                "SELECT message_key, subscriber_id FROM webhook_deliveries "
                "WHERE account=?",
                (account,),
            ):
                covered.setdefault(r["message_key"], set()).add(r["subscriber_id"])
        for mkey, path in maildir.iter_inbox_new(account):
            needed = [sid for sid in active_ids if sid not in covered.get(mkey, ())]
            if not needed:
                continue  # already enqueued/seeded for every subscriber
            try:
                msg = maildir.parse_message(path)
                payload = json.dumps(build_event(account, msg))
            except Exception as exc:
                log.warning("fanout: parse failed for %s/%s: %s", account, mkey, exc)
                continue
            with db.get_conn() as conn:
                for sid in needed:
                    # Encrypt per subscriber — payload_json is stored encrypted
                    # at rest for subscribers that opted in (Phase 6a).
                    stored = _encrypt_for(subs_by_id[sid], payload)
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO webhook_deliveries"
                        "(subscriber_id, account, message_key, payload_json, "
                        " status, created_at) VALUES(?,?,?,?,'pending',?)",
                        (sid, account, mkey, stored, now),
                    )
                    enqueued += cur.rowcount or 0
    if enqueued:
        log.info("fanout enqueued %d webhook deliveries", enqueued)
    await retry_pending()
    return enqueued


# ---------------------------------------------------------------------------
# Delivery + retry
# ---------------------------------------------------------------------------


def _sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _encrypt_for(subscriber: dict, plaintext_json: str) -> str:
    """The payload to store and send for one subscriber: Fernet ciphertext
    (URL-safe base64 ASCII) when the subscriber opted into encryption, else
    the plaintext JSON unchanged. Phase 6a.

    Encrypt-then-MAC: the HMAC signature is computed over whatever this
    returns, so a subscriber verifies the signature first, then decrypts."""
    enc_key = subscriber.get("enc_key")
    if not enc_key:
        return plaintext_json
    from cryptography.fernet import Fernet

    return (
        Fernet(enc_key.encode("utf-8"))
        .encrypt(plaintext_json.encode("utf-8"))
        .decode("ascii")
    )


def _mark_delivered(delivery_id: int) -> None:
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE webhook_deliveries SET status='delivered', delivered_at=?, "
            "last_error=NULL WHERE id=?",
            (_now_iso(), int(delivery_id)),
        )


def _mark_attempt_failed(delivery_id: int, attempts: int, error: str) -> None:
    new_attempts = attempts + 1
    status = "failed" if new_attempts >= MAX_ATTEMPTS else "pending"
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE webhook_deliveries SET status=?, attempts=?, last_error=? WHERE id=?",
            (status, new_attempts, error[:300], int(delivery_id)),
        )


async def retry_pending(limit: int = 200) -> int:
    """POST every pending delivery to its subscriber. Returns the count
    delivered. Failures bump attempts and stay pending until MAX_ATTEMPTS."""
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT d.id, d.subscriber_id, d.payload_json, d.attempts, "
            "       s.url, s.secret, s.enc_key, s.active "
            "FROM webhook_deliveries d "
            "JOIN webhook_subscribers s ON s.id = d.subscriber_id "
            "WHERE d.status='pending' AND s.active=1 "
            "ORDER BY d.id ASC LIMIT ?",
            (int(limit),),
        ).fetchall()
        pending = [dict(r) for r in rows]
    if not pending:
        return 0
    delivered = 0
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
        for d in pending:
            # payload_json is already the final on-the-wire body — plaintext
            # JSON, or Fernet ciphertext for an encrypted subscriber.
            body = d["payload_json"].encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "User-Agent": "mailpi-webhook/1",
                "X-Mailpi-Event": EVENT_MAIL_RECEIVED,
                "X-Mailpi-Delivery": str(d["id"]),
                "X-Mailpi-Signature": _sign(d["secret"], body),
            }
            try:
                resp = await client.post(d["url"], content=body, headers=headers)
                if 200 <= resp.status_code < 300:
                    _mark_delivered(d["id"])
                    delivered += 1
                else:
                    _mark_attempt_failed(d["id"], d["attempts"], f"HTTP {resp.status_code}")
            except Exception as exc:
                _mark_attempt_failed(d["id"], d["attempts"], f"{type(exc).__name__}: {exc}")
    if delivered:
        log.info("retry_pending delivered %d webhook events", delivered)
    return delivered


async def send_test_event(sub_id: int) -> tuple[int | None, str]:
    """POST a synthetic event to one subscriber so it can verify wiring +
    HMAC. Not recorded in webhook_deliveries. Returns (status_code, detail)."""
    sub = get_subscriber(sub_id)
    if sub is None:
        return None, "subscriber not found"
    payload = json.dumps({
        "event": "test",
        "schema": SCHEMA_VERSION,
        "account": "(test)",
        "message_id": "<test@mailpi>",
        "from": "mailpi <noreply@mailpi>",
        "to": "",
        "subject": "mailpi webhook test event",
        "date": _now_iso(),
        "snippet": "If you can read this, the webhook is wired correctly.",
        "body_text": "If you can read this, the webhook is wired correctly.",
    })
    body = _encrypt_for(sub, payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "mailpi-webhook/1",
        "X-Mailpi-Event": "test",
        "X-Mailpi-Signature": _sign(sub["secret"], body),
    }
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
            resp = await client.post(sub["url"], content=body, headers=headers)
        return resp.status_code, ("ok" if 200 <= resp.status_code < 300
                                  else f"HTTP {resp.status_code}")
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"
