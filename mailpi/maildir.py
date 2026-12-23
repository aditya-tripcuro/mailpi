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
import hashlib
import re
from email.message import Message
from email.policy import default as _default_policy
from pathlib import Path

from . import config

MAILDIR_ROOT = config.MAIL_ROOT


def rel_path(path: Path | str) -> str:
    """Store form of a message path: relative to MAILDIR_ROOT when it lives
    under it (the normal case), else the absolute path unchanged."""
    p = Path(path)
    try:
        return str(p.relative_to(MAILDIR_ROOT))
    except ValueError:
        try:
            return str(p.resolve().relative_to(MAILDIR_ROOT.resolve()))
        except (ValueError, OSError):
            return str(p)


def abs_path(stored: str | None) -> Path | None:
    """Inverse of rel_path: a stored path (relative or legacy absolute) → Path."""
    if not stored:
        return None
    p = Path(stored)
    return p if p.is_absolute() else MAILDIR_ROOT / p


# Headers that differ between copies of the same message (mbsync/MUA flag and
# bookkeeping headers) and must not change its identity.
_VOLATILE_HEADERS = {
    "status", "x-status", "x-keywords", "x-tuid", "x-uid", "x-gmail-labels",
    "x-mozilla-status", "x-mozilla-status2", "x-mozilla-keys",
}
_HDR_NAME_RE = re.compile(rb"^([!-9;-~]+):")


def content_hash(raw: bytes) -> str:
    """sha256 of the whole message with line endings normalized and volatile
    flag/bookkeeping headers removed, so folder copies hash identically."""
    data = raw.replace(b"\r\n", b"\n")
    sep = data.find(b"\n\n")
    head, body = (data, b"") if sep < 0 else (data[:sep], data[sep:])
    kept = []
    skipping = False
    for line in head.split(b"\n"):
        if line[:1] in (b" ", b"\t"):
            if not skipping:
                kept.append(line)
            continue
        m = _HDR_NAME_RE.match(line)
        skipping = bool(m) and m.group(1).decode("ascii", "replace").lower() in _VOLATILE_HEADERS
        if not skipping:
            kept.append(line)
    return hashlib.sha256(b"\n".join(kept) + body).hexdigest()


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


def parse_bytes(raw: bytes) -> Message:
    """parse_message for bytes already read (so callers can also hash them)."""
    return email.message_from_bytes(raw, policy=_default_policy)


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


def iter_messages(folder_dir: Path, subdirs=("cur", "new"), since_mtime: float = 0.0,
                  strict_mtime: bool = False):
    """Yield ``(maildir_key, path, mtime)`` for message files in a folder.

    ``since_mtime`` skips files whose mtime is not newer than the watermark, so
    incremental scans only touch freshly-delivered/moved mail. With
    ``strict_mtime=True`` a file whose stat() fails raises OSError instead of
    being skipped — the watermark caller must stop the folder rather than
    silently advance past mail it never saw."""
    for sub in subdirs:
        d = folder_dir / sub
        if not d.is_dir():
            # Under strict_mtime a missing expected subdir must not read as an
            # empty scan (matching iter_dir_messages): the watermark caller
            # defers the folder instead of silently advancing past mail it
            # never saw.
            if strict_mtime:
                raise OSError(f"missing scan directory: {d}")
            continue
        try:
            entries = list(d.iterdir())
        except OSError:
            if strict_mtime:
                raise
            continue
        for f in entries:
            try:
                if not f.is_file():
                    continue
                mt = f.stat().st_mtime
            except OSError:
                if strict_mtime:
                    raise
                continue
            if mt <= since_mtime:
                continue
            yield message_key(f.name), f, mt


def iter_dir_messages(dir_path: Path, since_mtime: float = 0.0,
                      strict_mtime: bool = False):
    """Yield ``(maildir_key, path, mtime)`` for message files in ONE directory
    (no cur/new split — the caller owns which dir it walks). stat() failures
    raise OSError when ``strict_mtime`` (see iter_messages)."""
    if not dir_path.is_dir():
        # A missing expected dir must not read as an empty scan: under
        # strict_mtime the caller defers the unit instead of silently
        # reporting success without scanning it.
        if strict_mtime:
            raise OSError(f"missing scan directory: {dir_path}")
        return
    try:
        iterator = list(dir_path.iterdir())
    except OSError:
        if strict_mtime:
            raise
        return
    for f in iterator:
        try:
            if not f.is_file():
                continue
            mt = f.stat().st_mtime
        except OSError:
            if strict_mtime:
                raise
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
