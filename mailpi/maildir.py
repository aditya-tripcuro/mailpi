"""Direct Maildir scanning — no himalaya subprocess.

Used by the webhook emitter to detect freshly-arrived INBOX mail. mbsync
delivers *unseen* messages into ``<account>/INBOX/new/``; the unique part of
the Maildir filename (everything before the ``:2,<flags>`` info section) is a
stable, globally-unique key that survives the new/->cur/ move and any flag
change — so it makes a sound dedupe key for ``webhook_deliveries``.

This is the same maildir layout ``bin/mailpi-prune`` walks; the dedupe-by-key
approach deliberately avoids himalaya's envelope ``id``, which is not stable
for the maildir backend.
"""
import email
from email.message import Message
from email.policy import default as _default_policy
from pathlib import Path

MAILDIR_ROOT = Path.home() / "Mail"


def message_key(filename: str) -> str:
    """Stable dedupe key from a Maildir filename — the unique part before the
    ``:2,<flags>`` info section (Maildir spec: that left part is unique)."""
    return filename.split(":", 1)[0]


def iter_inbox_new(account: str):
    """Yield ``(message_key, path)`` for each file in ``<account>/INBOX/new/``.

    ``new/`` is exactly the freshly-arrived-unread queue, so scanning it after
    a sync yields precisely the mail that just landed. Non-files and the
    mbsync ``tmp/`` staging dir are not touched.
    """
    new_dir = MAILDIR_ROOT / account / "INBOX" / "new"
    if not new_dir.is_dir():
        return
    for f in sorted(new_dir.iterdir()):
        if f.is_file():
            yield message_key(f.name), f


def parse_message(path: Path) -> Message:
    """Parse an RFC822 file with the modern email policy (same policy
    himalaya._parse_message uses, so body extraction behaves identically)."""
    with path.open("rb") as fh:
        return email.message_from_binary_file(fh, policy=_default_policy)


# ---------------------------------------------------------------------------
# Full-store iteration for the search index. Unlike iter_inbox_new (webhook
# emitter, INBOX/new only), these walk every folder and both cur/ + new/.
# ---------------------------------------------------------------------------


def iter_folders(account: str):
    """Yield ``(disk_folder, folder_dir)`` for every Maildir folder under an
    account — any immediate subdir that contains a ``cur/`` directory.

    Uses ``iterdir``/``scandir`` (not glob) because folder names contain literal
    ``[Gmail]`` bracket metachars. Non-folder files (e.g. a stray CSV export)
    are skipped."""
    root = MAILDIR_ROOT / account
    if not root.is_dir():
        return
    for entry in sorted(root.iterdir()):
        if entry.is_dir() and (entry / "cur").is_dir():
            yield entry.name, entry


def iter_messages(folder_dir: Path, subdirs=("cur", "new"), since_mtime: float = 0.0):
    """Yield ``(maildir_key, path, mtime)`` for message files in a folder.

    ``since_mtime`` skips files whose mtime is not newer than the watermark, so
    incremental scans only touch freshly-delivered/moved mail."""
    for sub in subdirs:
        d = folder_dir / sub
        if not d.is_dir():
            continue
        for f in d.iterdir():
            try:
                if not f.is_file():
                    continue
                mt = f.stat().st_mtime
            except OSError:
                continue
            if mt <= since_mtime:
                continue
            yield message_key(f.name), f, mt


def disk_to_himalaya_folder(disk_folder: str) -> str:
    """Best-effort map an on-disk Maildir++ folder name to himalaya's slash
    form for display/filtering (``[Gmail].All Mail`` -> ``[Gmail]/All Mail``).

    mbsync uses ``.`` as the hierarchy separator, so we translate dots to
    slashes. ``disk_folder`` remains authoritative for reopening a message on
    disk; this derived name is only for the UI and ``folder:`` filters."""
    if disk_folder in ("INBOX", ""):
        return disk_folder
    return disk_folder.replace(".", "/")
