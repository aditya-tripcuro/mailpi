import asyncio
import imaplib
import json
import logging
import os
import re
import smtplib
import socket
from datetime import datetime, timezone
from pathlib import Path

from . import config, db, mbsync, secrets

log = logging.getLogger(__name__)

MAILDIR_ROOT = config.MAIL_ROOT

# Account names become filesystem path segments (Maildir under ~/Mail, secret
# files under ~/.config/mailpi/secrets/) and are passed to subprocesses. Keep
# them to a strict path-safe charset so a hostile name can neither traverse
# (../) nor smuggle metacharacters into downstream commands.
_ACCOUNT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def validate_account_name(name: str) -> str:
    """Raise ValueError unless ``name`` is a safe filesystem path segment.

    Enforced on every account/alias create; also re-checked defensively where
    names meet the filesystem (secrets._path)."""
    if not isinstance(name, str) or not _ACCOUNT_NAME_RE.match(name):
        raise ValueError(
            "account name must match [A-Za-z0-9][A-Za-z0-9._-]{0,63} "
            "(no slashes, no leading dot)"
        )
    if ".." in name:
        raise ValueError("account name must not contain '..'")
    return name

_PROBE_TIMEOUT = 8.0

# Onboarding: how long the one-time initial `mbsync <account>` may run before we
# give up (the 2-min mbsync.timer is the safety net that finishes any remainder).
# The initial fetch of a large Gmail account is inherently long; mbsync's own
# per-op `Timeout` (see mbsync.render_mbsyncrc) bounds each IMAP request so this
# ceiling is only reached if there's a genuinely huge backlog.
_ONBOARD_TIMEOUT = float(os.environ.get("MAILPI_ONBOARD_TIMEOUT", "1800"))
# How long onboarding waits for the shared mbsync lock before concluding the
# mbsync.timer already holds it (i.e. is syncing this account for us).
_MBSYNC_LOCK_WAIT = int(float(os.environ.get("MAILPI_MBSYNC_LOCK_WAIT", "120")))
# flock's exit status when it can't acquire the lock within the wait window —
# distinguishes "timer is busy syncing" from a real mbsync failure.
_LOCK_BUSY_RC = 66


def _ensure_maildir(name: str) -> None:
    base = MAILDIR_ROOT / name
    for folder in ("INBOX", "Sent", "Drafts"):
        for sub in ("cur", "new", "tmp"):
            (base / folder / sub).mkdir(parents=True, exist_ok=True)


def migrate_secrets_and_configs() -> None:
    """Idempotent startup migration for secrets-at-rest encryption (upgrade 4).

    Re-encrypts any legacy plaintext password files (secrets.retrieve does the
    transparent migration) and regenerates isyncrc + himalaya config.toml so
    PassCmd/AuthCmd point at bin/mailpi-pass instead of `cat`."""
    with db.get_conn() as conn:
        rows = conn.execute("SELECT name FROM accounts").fetchall()
        accts = _fetch_all(conn)
    for r in rows:
        for kind in ("imap", "smtp"):
            try:
                secrets.retrieve("himalaya", r["name"], kind)
            except ValueError as exc:
                log.error("secret for %s/%s: %s", r["name"], kind, exc)
    if accts:
        _write_configs(accts)
        log.info("secrets/config migration checked (%d account(s))", len(accts))


def _imap_login_probe(host: str, port: int, user: str, password: str) -> None:
    try:
        imap = imaplib.IMAP4_SSL(host=host, port=port, timeout=_PROBE_TIMEOUT)
    except (socket.gaierror, OSError) as e:
        raise AccountValidationError(f"IMAP connect failed: {e}") from e
    try:
        imap.login(user, password)
    except imaplib.IMAP4.error as e:
        raise AccountValidationError(f"IMAP login failed: {e}") from e
    finally:
        try:
            imap.logout()
        except Exception:
            pass


def _smtp_login_probe(host: str, port: int, user: str, password: str) -> None:
    try:
        if port == 465:
            smtp = smtplib.SMTP_SSL(host, port, timeout=_PROBE_TIMEOUT)
        else:
            smtp = smtplib.SMTP(host, port, timeout=_PROBE_TIMEOUT)
    except (socket.gaierror, OSError) as e:
        raise AccountValidationError(f"SMTP connect failed: {e}") from e
    try:
        smtp.ehlo()
        if port != 465 and smtp.has_extn("starttls"):
            smtp.starttls()
            smtp.ehlo()
        try:
            smtp.login(user, password)
        except smtplib.SMTPAuthenticationError as e:
            raise AccountValidationError(f"SMTP auth failed: {e.smtp_code} {e.smtp_error.decode('utf-8', 'replace')}") from e
        except smtplib.SMTPException as e:
            raise AccountValidationError(f"SMTP login failed: {e}") from e
    finally:
        try:
            smtp.quit()
        except Exception:
            pass


class AccountValidationError(Exception):
    pass


_ACCOUNT_COLS = (
    "name",
    "email",
    "display_name",
    "imap_host",
    "imap_port",
    "smtp_host",
    "smtp_port",
    "alias_of",
    "is_default",
    "status",
    "last_synced_at",
    "created_at",
    "updated_at",
)

_UPDATABLE = {
    "email",
    "display_name",
    "imap_host",
    "imap_port",
    "smtp_host",
    "smtp_port",
    "is_default",
}

_HIMALAYA_TIMEOUT = 30.0
_ALIAS_SEND_TIMEOUT = 30.0


def _row_to_dict(row) -> dict:
    d = {k: row[k] for k in _ACCOUNT_COLS}
    d["is_default"] = bool(d["is_default"])
    return d


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fetch_all(conn) -> list[dict]:
    # Sort: parents first, then their aliases nested under them by created_at.
    rows = conn.execute(
        f"SELECT {', '.join(_ACCOUNT_COLS)} FROM accounts ORDER BY name"
    ).fetchall()
    return [_row_to_dict(r) for r in rows]


def _fetch_one(conn, name: str) -> dict | None:
    row = conn.execute(
        f"SELECT {', '.join(_ACCOUNT_COLS)} FROM accounts WHERE name=?", (name,)
    ).fetchone()
    return _row_to_dict(row) if row else None


def _write_configs(accounts: list[dict]) -> None:
    mbsync.write_atomic(mbsync.MBSYNCRC_PATH, mbsync.render_mbsyncrc(accounts))
    mbsync.write_atomic(
        mbsync.HIMALAYA_CONFIG_PATH, mbsync.render_himalaya_config(accounts)
    )


def regenerate_configs() -> None:
    with db.get_conn() as conn:
        accounts = _fetch_all(conn)
    _write_configs(accounts)


def list_accounts() -> list[dict]:
    with db.get_conn() as conn:
        return _fetch_all(conn)


def get_account(name: str) -> dict | None:
    with db.get_conn() as conn:
        return _fetch_one(conn, name)


def _normalize_default(conn, name: str, is_default: bool) -> bool:
    # If only one real (non-alias) account exists, force is_default=True.
    count = conn.execute(
        "SELECT COUNT(*) FROM accounts WHERE alias_of IS NULL"
    ).fetchone()[0]
    if count == 1:
        conn.execute(
            "UPDATE accounts SET is_default=1 WHERE name=? AND alias_of IS NULL",
            (name,),
        )
        return True
    if is_default:
        conn.execute(
            "UPDATE accounts SET is_default=0 WHERE name!=? AND alias_of IS NULL",
            (name,),
        )
    else:
        any_default = conn.execute(
            "SELECT COUNT(*) FROM accounts WHERE is_default=1 AND alias_of IS NULL"
        ).fetchone()[0]
        if any_default == 0:
            conn.execute(
                "UPDATE accounts SET is_default=1 WHERE name=? AND alias_of IS NULL",
                (name,),
            )
            return True
    return is_default


async def _himalaya_account_listed(name: str) -> tuple[bool, str]:
    proc = await asyncio.create_subprocess_exec(
        "himalaya",
        "account",
        "list",
        "-o",
        "json",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(
            proc.communicate(), timeout=_HIMALAYA_TIMEOUT
        )
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except ProcessLookupError:
            pass
        return False, f"himalaya account list timed out after {_HIMALAYA_TIMEOUT}s"
    if proc.returncode:
        return False, err.decode("utf-8", errors="replace")
    try:
        data = json.loads(out.decode("utf-8"))
    except json.JSONDecodeError as e:
        return False, f"himalaya returned non-JSON: {e}"
    items = data.get("accounts", data) if isinstance(data, dict) else data
    if not isinstance(items, list):
        return False, "himalaya returned unexpected shape"
    for entry in items:
        if isinstance(entry, dict):
            n = entry.get("name") or entry.get("account")
        else:
            n = entry
        if n == name:
            return True, ""
    return False, f"himalaya did not list account {name!r}"


async def _validate(name: str) -> None:
    acct = get_account(name)
    if acct is None:
        raise AccountValidationError(f"account {name!r} vanished mid-validation")
    password = secrets.retrieve("himalaya", name, "imap")
    if password is None:
        raise AccountValidationError("IMAP password missing from store")
    smtp_password = secrets.retrieve("himalaya", name, "smtp") or password
    await asyncio.to_thread(
        _imap_login_probe,
        acct["imap_host"], int(acct["imap_port"]),
        acct["email"], password,
    )
    await asyncio.to_thread(
        _smtp_login_probe,
        acct["smtp_host"], int(acct["smtp_port"]),
        acct["email"], smtp_password,
    )
    _ensure_maildir(name)
    ok, msg = await _himalaya_account_listed(name)
    if not ok:
        raise AccountValidationError(f"himalaya validation failed: {msg.strip()}")


def _delete_secrets(name: str) -> None:
    secrets.delete("himalaya", name, "imap")
    secrets.delete("himalaya", name, "smtp")


# TODO(sync watcher): wire mark_synced / mark_error from the mbsync.timer hook
# once we have a per-account sync log parser. For now the helpers exist so the
# UI / API surface knows the schema and the watcher can flip status without
# touching this module.
def mark_synced(name: str, when: str | None = None) -> None:
    ts = when or _now()
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE accounts SET status='ok', last_synced_at=?, updated_at=? WHERE name=?",
            (ts, _now(), name),
        )


def mark_error(name: str, msg: str) -> None:
    detail = (msg or "").strip().splitlines()[0] if msg else ""
    status = f"error:{detail}" if detail else "error"
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE accounts SET status=?, updated_at=? WHERE name=?",
            (status, _now(), name),
        )


def mark_syncing(name: str) -> None:
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE accounts SET status='syncing', updated_at=? WHERE name=?",
            (_now(), name),
        )


def list_real_account_names() -> list[str]:
    """Non-alias accounts only — mbsync syncs IMAP-backed accounts, not aliases."""
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT name FROM accounts WHERE alias_of IS NULL"
        ).fetchall()
    return [r["name"] for r in rows]


async def _run_mbsync_channel(name: str, timeout: float) -> bool:
    """Run a one-time ``mbsync <channel>`` for a single account, serialized
    against the mbsync.timer via the shared ``mbsync.MBSYNC_LOCK`` flock.

    Two mbsync processes fetching the same account at once double IMAP bandwidth
    and trip Gmail's ``[OVERQUOTA]`` limit, so we never run concurrently with the
    timer. If the timer holds the lock for longer than ``_MBSYNC_LOCK_WAIT``,
    flock exits ``_LOCK_BUSY_RC`` and we return ``False`` — the timer is already
    syncing this account, which is fine. Returns ``True`` if our mbsync ran.
    Raises on a genuine mbsync failure or overall timeout. mbsync reads
    ~/.config/isyncrc (default), where each account's channel is named after it.
    """
    proc = await asyncio.create_subprocess_exec(
        "flock", "-w", str(_MBSYNC_LOCK_WAIT), "-E", str(_LOCK_BUSY_RC),
        str(mbsync.MBSYNC_LOCK), "mbsync", name,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except ProcessLookupError:
            pass
        raise RuntimeError(f"mbsync {name} timed out after {timeout:g}s")
    if proc.returncode == _LOCK_BUSY_RC:
        return False  # timer holds the lock and is syncing this account for us
    if proc.returncode:
        detail = err.decode("utf-8", errors="replace").strip().splitlines()
        raise RuntimeError(
            (detail[-1] if detail else f"mbsync exited {proc.returncode}")[:200]
        )
    return True


async def onboard_account(name: str) -> None:
    """One-time onboarding for a freshly-added account: fetch its mail once via
    mbsync, then build its local search index. Best-effort and idempotent — on
    any failure the 2-min mbsync.timer + sync-hook complete the sync/index on
    their own, so this only *accelerates* first availability. Reads work off the
    Maildir as soon as the fetch lands (they don't wait on the index)."""
    from . import config

    log.info("onboarding %s: initial mbsync fetch starting", name)
    mark_syncing(name)
    try:
        ran = await _run_mbsync_channel(name, _ONBOARD_TIMEOUT)
        if not ran:
            log.info(
                "onboarding %s: mbsync.timer holds the sync lock and is fetching "
                "this account; skipped dedicated fetch", name,
            )
    except Exception as exc:
        # Non-fatal: the recurring timer will retry the fetch. Leave a breadcrumb.
        log.warning("onboarding %s: initial fetch failed: %s", name, exc)
        mark_error(name, f"onboarding fetch failed: {exc}")
        return
    if config.SEARCH_ENABLED:
        try:
            from . import search
            res = await asyncio.to_thread(search.backfill, account=name)
            log.info("onboarding %s: indexed %s messages", name, res.get("indexed"))
        except Exception as exc:
            # Sync succeeded; index is best-effort (the incremental worker catches
            # up next cycle). Don't flip to error — the inbox is already readable.
            log.warning("onboarding %s: initial index failed: %s", name, exc)
    mark_synced(name)
    log.info("onboarding %s: complete", name)


def _schedule_onboarding(name: str) -> None:
    """Fire onboarding as a background task if we're inside the event loop (the
    web app). Outside a loop (e.g. a CLI add) it's a no-op — the mbsync.timer
    picks the account up on its next tick."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _guarded() -> None:
        try:
            await onboard_account(name)
        except Exception:
            log.exception("onboarding task for %s crashed", name)

    loop.create_task(_guarded())


async def add_account(
    name: str,
    email: str,
    display_name: str,
    imap_host: str,
    imap_port: int,
    smtp_host: str,
    smtp_port: int,
    password: str,
    is_default: bool = False,
) -> dict:
    validate_account_name(name)
    now = _now()
    with db.get_conn() as conn:
        existing = conn.execute(
            "SELECT 1 FROM accounts WHERE name=?", (name,)
        ).fetchone()
        if existing:
            raise ValueError(f"account {name!r} already exists")

        conn.execute("BEGIN")
        try:
            conn.execute(
                "INSERT INTO accounts(name, email, display_name, imap_host, imap_port, "
                "smtp_host, smtp_port, alias_of, is_default, status, last_synced_at, "
                "created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,NULL,?,'pending',NULL,?,?)",
                (
                    name,
                    email,
                    display_name,
                    imap_host,
                    int(imap_port),
                    smtp_host,
                    int(smtp_port),
                    1 if is_default else 0,
                    now,
                    now,
                ),
            )
            _normalize_default(conn, name, is_default)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        accounts_after = _fetch_all(conn)

    secrets_stored = False
    configs_written = False
    try:
        secrets.store("himalaya", name, "imap", password)
        secrets.store("himalaya", name, "smtp", password)
        secrets_stored = True

        _write_configs(accounts_after)
        configs_written = True

        await _validate(name)
    except Exception as e:
        # Rollback in reverse: drop DB row, regen configs from remaining, drop secrets.
        with db.get_conn() as conn:
            conn.execute("DELETE FROM accounts WHERE name=?", (name,))
            remaining = _fetch_all(conn)
        if secrets_stored:
            _delete_secrets(name)
        if configs_written or secrets_stored:
            _write_configs(remaining)
        if isinstance(e, AccountValidationError):
            raise
        raise AccountValidationError(str(e)) from e

    # Probe ok — flip to 'syncing' and kick off a one-time onboarding fetch+index
    # now (accelerating first availability) instead of waiting for the next
    # mbsync.timer tick. The timer remains the safety net.
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE accounts SET status='syncing', updated_at=? WHERE name=?",
            (_now(), name),
        )
        row = _fetch_one(conn, name)
    _schedule_onboarding(name)
    return row  # type: ignore[return-value]


async def _himalaya_send_smoke(
    name: str, alias_email: str, to_addr: str, subject: str, body: str
) -> tuple[bool, str]:
    # Send a real email via himalaya. Used by add_alias to confirm the
    # Workspace "Send mail as" identity is configured upstream.
    from email.message import EmailMessage
    em = EmailMessage()
    em["From"] = alias_email
    em["To"] = to_addr
    em["Subject"] = subject
    em.set_content(body)
    payload = em.as_string().encode("utf-8")
    proc = await asyncio.create_subprocess_exec(
        "himalaya",
        "message",
        "send",
        "-a",
        name,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(
            proc.communicate(payload), timeout=_ALIAS_SEND_TIMEOUT
        )
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except ProcessLookupError:
            pass
        return False, f"himalaya send timed out after {_ALIAS_SEND_TIMEOUT}s"
    if proc.returncode:
        msg = err.decode("utf-8", errors="replace") or out.decode("utf-8", errors="replace")
        return False, msg.strip()
    return True, ""


async def add_alias(
    name: str,
    parent_name: str,
    alias_email: str,
    display_name: str,
    smtp_host: str | None = None,
    smtp_port: int | None = None,
    smtp_password: str | None = None,
) -> dict:
    validate_account_name(name)
    now = _now()
    with db.get_conn() as conn:
        if conn.execute("SELECT 1 FROM accounts WHERE name=?", (name,)).fetchone():
            raise ValueError(f"account {name!r} already exists")
        parent = _fetch_one(conn, parent_name)
        if parent is None:
            raise ValueError(f"parent account {parent_name!r} not found")
        if parent["alias_of"] is not None:
            raise ValueError(
                f"{parent_name!r} is itself an alias; nested aliases not allowed"
            )

        eff_smtp_host = (smtp_host or parent["smtp_host"]).strip() or parent["smtp_host"]
        eff_smtp_port = int(smtp_port if smtp_port else parent["smtp_port"])

        conn.execute("BEGIN")
        try:
            conn.execute(
                "INSERT INTO accounts(name, email, display_name, imap_host, imap_port, "
                "smtp_host, smtp_port, alias_of, is_default, status, last_synced_at, "
                "created_at, updated_at) "
                "VALUES(?,?,?,NULL,NULL,?,?,?,0,'pending',NULL,?,?)",
                (
                    name,
                    alias_email,
                    display_name,
                    eff_smtp_host,
                    eff_smtp_port,
                    parent_name,
                    now,
                    now,
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        accounts_after = _fetch_all(conn)

    smtp_secret_stored = False
    configs_written = False
    try:
        if smtp_password:
            secrets.store("himalaya", name, "smtp", smtp_password)
            smtp_secret_stored = True

        _write_configs(accounts_after)
        configs_written = True

        # SMTP login probe — authenticates as parent (Workspace pattern).
        smtp_user = parent["email"]
        smtp_pw = (
            secrets.retrieve("himalaya", name, "smtp")
            if smtp_secret_stored
            else secrets.retrieve("himalaya", parent_name, "smtp")
            or secrets.retrieve("himalaya", parent_name, "imap")
        )
        if smtp_pw is None:
            raise AccountValidationError(
                "SMTP password unavailable (parent secrets missing)"
            )
        await asyncio.to_thread(
            _smtp_login_probe,
            eff_smtp_host, eff_smtp_port, smtp_user, smtp_pw,
        )

        ok, msg = await _himalaya_account_listed(name)
        if not ok:
            raise AccountValidationError(f"himalaya validation failed: {msg.strip()}")

        # Alias backend points at parent's Maildir; ensure standard folders exist
        # before the send-as smoke (himalaya saves a copy to local Sent).
        _ensure_maildir(parent_name)

        ok, msg = await _himalaya_send_smoke(
            name=name,
            alias_email=alias_email,
            to_addr=parent["email"],
            subject="mailpi alias smoke",
            body=f"Validating send-as for {alias_email} via {parent_name}.",
        )
        if not ok:
            raise AccountValidationError(f"alias send-as smoke failed: {msg}")
    except Exception as e:
        with db.get_conn() as conn:
            conn.execute("DELETE FROM accounts WHERE name=?", (name,))
            remaining = _fetch_all(conn)
        if smtp_secret_stored:
            secrets.delete("himalaya", name, "smtp")
        if configs_written or smtp_secret_stored:
            _write_configs(remaining)
        if isinstance(e, AccountValidationError):
            raise
        raise AccountValidationError(str(e)) from e

    # Smoke send succeeded — alias has no inbox to wait on, mark ok.
    with db.get_conn() as conn:
        conn.execute(
            "UPDATE accounts SET status='ok', updated_at=? WHERE name=?",
            (_now(), name),
        )
        return _fetch_one(conn, name)  # type: ignore[return-value]


async def update_account(name: str, **fields) -> dict:
    bad = set(fields) - _UPDATABLE - {"password"}
    if bad:
        raise ValueError(f"unknown fields: {sorted(bad)}")

    new_password = fields.pop("password", None)

    with db.get_conn() as conn:
        prev = _fetch_one(conn, name)
        if prev is None:
            raise ValueError(f"account {name!r} not found")

        is_alias = prev["alias_of"] is not None

        # Aliases can't change IMAP fields (they have none) or be marked default.
        if is_alias:
            for k in ("imap_host", "imap_port", "is_default"):
                if k in fields and fields[k] not in (None, "", prev.get(k)):
                    fields.pop(k, None)

        updates = {k: fields[k] for k in fields if k in _UPDATABLE}
        if not updates and new_password is None:
            return prev

        prev_secrets = (
            secrets.retrieve("himalaya", name, "imap"),
            secrets.retrieve("himalaya", name, "smtp"),
        )
        prev_status = prev["status"]
        prev_last_synced = prev["last_synced_at"]

        conn.execute("BEGIN")
        try:
            if updates:
                set_sql = ", ".join(f"{k}=?" for k in updates)
                values = [updates[k] for k in updates]
                conn.execute(
                    f"UPDATE accounts SET {set_sql}, updated_at=? WHERE name=?",
                    [*values, _now(), name],
                )
            if not is_alias:
                is_default_now = bool(
                    conn.execute(
                        "SELECT is_default FROM accounts WHERE name=?", (name,)
                    ).fetchone()[0]
                )
                _normalize_default(conn, name, is_default_now)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        accounts_after = _fetch_all(conn)

    password_rotated = False
    configs_written = False
    try:
        if new_password is not None:
            if is_alias:
                # Alias password rotation only ever touches SMTP override.
                secrets.store("himalaya", name, "smtp", new_password)
            else:
                secrets.store("himalaya", name, "imap", new_password)
                secrets.store("himalaya", name, "smtp", new_password)
            password_rotated = True

        _write_configs(accounts_after)
        configs_written = True

        if not is_alias:
            await _validate(name)
        else:
            ok, msg = await _himalaya_account_listed(name)
            if not ok:
                raise AccountValidationError(
                    f"himalaya validation failed: {msg.strip()}"
                )
    except Exception as e:
        # Restore DB row to prev snapshot, restore secrets, regen configs.
        with db.get_conn() as conn:
            conn.execute("BEGIN")
            try:
                conn.execute(
                    "UPDATE accounts SET email=?, display_name=?, imap_host=?, "
                    "imap_port=?, smtp_host=?, smtp_port=?, is_default=?, "
                    "status=?, last_synced_at=?, updated_at=? WHERE name=?",
                    (
                        prev["email"],
                        prev["display_name"],
                        prev["imap_host"],
                        int(prev["imap_port"]) if prev["imap_port"] is not None else None,
                        prev["smtp_host"],
                        int(prev["smtp_port"]),
                        1 if prev["is_default"] else 0,
                        prev_status,
                        prev_last_synced,
                        prev["updated_at"],
                        name,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            restored = _fetch_all(conn)

        if password_rotated:
            imap_pw, smtp_pw = prev_secrets
            if imap_pw is not None:
                secrets.store("himalaya", name, "imap", imap_pw)
            elif not is_alias:
                secrets.delete("himalaya", name, "imap")
            if smtp_pw is not None:
                secrets.store("himalaya", name, "smtp", smtp_pw)
            elif is_alias:
                secrets.delete("himalaya", name, "smtp")

        if configs_written or password_rotated:
            _write_configs(restored)

        if isinstance(e, AccountValidationError):
            raise
        raise AccountValidationError(str(e)) from e

    with db.get_conn() as conn:
        return _fetch_one(conn, name)  # type: ignore[return-value]


async def delete_account(name: str) -> None:
    with db.get_conn() as conn:
        existing = _fetch_one(conn, name)
        if existing is None:
            raise ValueError(f"account {name!r} not found")
        # Capture cascading aliases before delete so we can scrub their secrets.
        alias_rows = conn.execute(
            "SELECT name FROM accounts WHERE alias_of=?", (name,)
        ).fetchall()
        cascading = [r["name"] for r in alias_rows]

    _delete_secrets(name)
    for alias_name in cascading:
        _delete_secrets(alias_name)

    with db.get_conn() as conn:
        conn.execute("BEGIN")
        try:
            # ON DELETE CASCADE removes child aliases automatically.
            conn.execute("DELETE FROM accounts WHERE name=?", (name,))
            any_default = conn.execute(
                "SELECT COUNT(*) FROM accounts WHERE is_default=1 AND alias_of IS NULL"
            ).fetchone()[0]
            if any_default == 0:
                conn.execute(
                    "UPDATE accounts SET is_default=1 "
                    "WHERE name=(SELECT name FROM accounts "
                    "  WHERE alias_of IS NULL ORDER BY created_at LIMIT 1)"
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        remaining = _fetch_all(conn)

    _write_configs(remaining)
