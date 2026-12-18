import os
import tempfile
from pathlib import Path

from mailpi import config, secrets

MBSYNCRC_PATH = Path.home() / ".config" / "isyncrc"
HIMALAYA_CONFIG_PATH = Path.home() / ".config" / "himalaya" / "config.toml"

# Shared advisory lock serializing ALL mbsync runs (the mbsync.timer's
# `mbsync -a` and onboarding's `mbsync <account>`). Two mbsync processes
# fetching the same account concurrently double IMAP bandwidth and trip Gmail's
# `[OVERQUOTA]` limit (and race on the per-mailbox lock). Both paths take this
# flock so only one mbsync ever runs. The systemd unit references the absolute
# path literally — keep them in sync.
MBSYNC_LOCK = Path.home() / ".config" / "mailpi" / "mbsync.lock"

# Per-request IMAP connect+data timeout for mbsync, in seconds (isync's
# `Timeout`; 0 = unlimited). Bounds every mbsync IMAP op so a stalled or
# throttled Gmail connection fails fast and retries next cycle instead of
# wedging the sync. mbsync's own default is 20; we set it explicitly so it's
# visible and tunable via MAILPI_MBSYNC_TIMEOUT.
MBSYNC_TIMEOUT = int(os.environ.get("MAILPI_MBSYNC_TIMEOUT", "20"))


def _toml_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _is_alias(a: dict) -> bool:
    return a.get("alias_of") is not None


def render_mbsyncrc(accounts: list[dict]) -> str:
    blocks = []
    for a in accounts:
        if _is_alias(a):
            continue
        name = a["name"]
        email = a["email"]
        imap_host = a["imap_host"]
        imap_port = int(a["imap_port"])
        block = (
            f"IMAPAccount {name}\n"
            f"Host {imap_host}\n"
            f"Port {imap_port}\n"
            f"User {email}\n"
            f'PassCmd "{secrets.passcmd(name, "imap")}"\n'
            f"TLSType IMAPS\n"
            f"AuthMechs LOGIN\n"
            f"Timeout {MBSYNC_TIMEOUT}\n"
            f"\n"
            f"IMAPStore {name}-remote\n"
            f"Account {name}\n"
            f"\n"
            f"MaildirStore {name}-local\n"
            f"Path {config.MAIL_ROOT}/{name}/\n"
            f"Inbox {config.MAIL_ROOT}/{name}/INBOX\n"
            f"SubFolders Verbatim\n"
            f"Flatten .\n"
            f"\n"
            f"Channel {name}\n"
            f"Far :{name}-remote:\n"
            f"Near :{name}-local:\n"
            f'Patterns * "![Gmail]/Spam" "![Gmail]/Trash" "![Gmail]/Bin" '
            f'"!Spam" "!Junk" "!Trash" "!Deleted Items"\n'
            f"Create Both\n"
            f"SyncState *\n"
            # Plan §1: omit Delete from Sync so local file deletions (by
            # mailpi-prune) never propagate upstream — Gmail stays the archive
            # of record. UI move/trash ops still work because they go through
            # himalaya/IMAP directly (not via local maildir delete + push).
            # mbsync 1.5+ renamed ReNew → Upgrade.
            f"Sync Pull New Upgrade Flags Push\n"
            f"Expunge None\n"
        )
        blocks.append(block)
    return "\n".join(blocks)


def _smtp_files_sent_copy(smtp_host: str) -> bool:
    """Gmail's SMTP files every message it relays in [Gmail]/Sent Mail."""
    host = (smtp_host or "").strip().lower()
    return host == "smtp.gmail.com" or host.endswith("googlemail.com")


def _send_copy_block(name: str, smtp_host: str) -> str:
    """Turn off himalaya's save-copy where the SMTP server already keeps one.

    Otherwise himalaya appends a second copy (no Message-ID) to a local "Sent"
    folder that mbsync pushes back up, so every sent mail shows up twice.
    Other providers keep himalaya's default so a sent copy is still saved."""
    if not _smtp_files_sent_copy(smtp_host):
        return ""
    return f"\n[accounts.{name}.message.send]\nsave-copy = false\n"


def _render_real_block(a: dict) -> str:
    name = a["name"]
    email = _toml_escape(a["email"])
    display_name = _toml_escape(a["display_name"])
    imap_host = _toml_escape(a["imap_host"])
    imap_port = int(a["imap_port"])
    smtp_host = _toml_escape(a["smtp_host"])
    smtp_port = int(a["smtp_port"])
    is_default = "true" if a.get("is_default") else "false"
    auth_cmd = _toml_escape(secrets.passcmd(name, "imap"))
    smtp_auth_cmd = _toml_escape(secrets.passcmd(name, "smtp"))
    return (
        f"[accounts.{name}]\n"
        f"default = {is_default}\n"
        f'email = "{email}"\n'
        f'display-name = "{display_name}"\n'
        f'folder.aliases.inbox = "INBOX"\n'
        f"\n"
        f"[accounts.{name}.backend]\n"
        f'type = "imap"\n'
        f'host = "{imap_host}"\n'
        f"port = {imap_port}\n"
        f'encryption.type = "tls"\n'
        f'login = "{email}"\n'
        f'auth.type = "password"\n'
        f'auth.cmd = "{auth_cmd}"\n'
        f"\n"
        f"[accounts.{name}.message.send.backend]\n"
        f'type = "smtp"\n'
        f'host = "{smtp_host}"\n'
        f"port = {smtp_port}\n"
        f'encryption.type = "tls"\n'
        f'login = "{email}"\n'
        f'auth.type = "password"\n'
        f'auth.cmd = "{smtp_auth_cmd}"\n'
        + _send_copy_block(name, a["smtp_host"])
    )


def _render_alias_block(alias: dict, parent: dict, has_alias_smtp_override: bool) -> str:
    name = alias["name"]
    email = _toml_escape(alias["email"])
    display_name = _toml_escape(alias["display_name"])
    smtp_host = _toml_escape(alias["smtp_host"])
    smtp_port = int(alias["smtp_port"])
    parent_name = parent["name"]
    parent_email = _toml_escape(parent["email"])
    parent_maildir = _toml_escape(str(config.MAIL_ROOT / parent_name))
    # SMTP auth uses alias's secret if there's an override, else parent's.
    if has_alias_smtp_override:
        smtp_auth_cmd = _toml_escape(secrets.passcmd(name, "smtp"))
    else:
        smtp_auth_cmd = _toml_escape(secrets.passcmd(parent_name, "smtp"))
    return (
        f"[accounts.{name}]\n"
        f"default = false\n"
        f'email = "{email}"\n'
        f'display-name = "{display_name}"\n'
        f'folder.aliases.inbox = "INBOX"\n'
        f"\n"
        f"[accounts.{name}.backend]\n"
        f'type = "maildir"\n'
        f'root-dir = "{parent_maildir}"\n'
        f"\n"
        f"[accounts.{name}.message.send.backend]\n"
        f'type = "smtp"\n'
        f'host = "{smtp_host}"\n'
        f"port = {smtp_port}\n"
        f'encryption.type = "tls"\n'
        f'login = "{parent_email}"\n'
        f'auth.type = "password"\n'
        f'auth.cmd = "{smtp_auth_cmd}"\n'
        + _send_copy_block(name, alias["smtp_host"])
    )


def render_himalaya_config(accounts: list[dict]) -> str:
    by_name = {a["name"]: a for a in accounts}
    blocks: list[str] = []
    for a in accounts:
        if _is_alias(a):
            parent = by_name.get(a["alias_of"])
            if parent is None:
                # Skip orphaned alias rather than emit broken TOML.
                continue
            override = secrets.retrieve("himalaya", a["name"], "smtp") is not None
            blocks.append(_render_alias_block(a, parent, override))
        else:
            blocks.append(_render_real_block(a))
    return "\n".join(blocks)


def write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
