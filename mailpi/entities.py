"""Entity business-logic layer (plan §4.2).

Sits one layer above ``mailpi.db``'s thin CRUD: deep-merge upsert, conflict
logging into ``free_notes``, alias auto-add, message mention linking, and
JSON parsing on read paths. The MCP tools and HTTP endpoints both delegate
here.

Design notes:

- ``upsert_entity`` is the heart of the module; the merge itself is a pure
  function ``merge_data`` so it can be unit-tested in isolation.
- ``data_json`` grows monotonically. Old keys are preserved unless explicitly
  edited via ``free_notes`` or external tooling — agents shouldn't have to
  worry about clobbering prior knowledge.
- ``free_notes`` is append-only from this module's POV. The UI lets the user
  edit it manually; we never truncate.
- Confidence is a soft signal. Each conflict logged this call drops it by 0.1
  (floor 0.1) so frequently-conflicting profiles surface as low-confidence
  in the UI.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from . import db

VALID_KINDS = ("person", "org", "other")
LIST_CAP = 50  # Per-key max list length after dedup-union (plan §4.2 note).
CONFIDENCE_FLOOR = 0.1
CONFIDENCE_DROP = 0.1


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _format_source(account: str | None, message_id: str | None) -> str:
    if account and message_id:
        return f"{account}:{message_id}"
    if account:
        return str(account)
    if message_id:
        return str(message_id)
    return "-"


def _parse_data(data_json: str) -> dict:
    """Defensive JSON parse: anything bogus collapses to {}."""
    if not data_json:
        return {}
    try:
        v = json.loads(data_json)
    except (TypeError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def _entity_with_parsed_data(row: dict | None) -> dict | None:
    if row is None:
        return None
    out = dict(row)
    out["data"] = _parse_data(row.get("data_json", "{}"))
    return out


# ---------------------------------------------------------------------------
# Pure deep-merge
# ---------------------------------------------------------------------------


def merge_data(
    existing: dict, new: dict, source: str | None = None
) -> tuple[dict, list[str]]:
    """Deep-merge ``new`` into ``existing``. Returns ``(merged, conflict_log_lines)``.

    Rules per plan §4.2:
      - Dict + dict -> recurse.
      - List + list -> union, dedup preserving order, cap at LIST_CAP.
      - Existing scalar != new scalar -> log a conflict line, take the new
        value (most recent wins).
      - Existing missing -> set new value.
      - New value is ``None`` -> skip (don't blast existing data with null).
      - Type mismatch (dict vs list, list vs scalar, etc.) -> log a conflict
        and take the new value.

    ``source`` is opaque text appended into each conflict line for audit
    trail. ``None`` becomes "-".
    """
    if not isinstance(existing, dict):
        existing = {}
    if not isinstance(new, dict):
        new = {}

    ts = _now_iso()
    src = source if source is not None else "-"
    merged: dict = dict(existing)
    conflicts: list[str] = []

    def _log(field_path: str, was: Any, now: Any) -> None:
        conflicts.append(
            f"[{ts} source={src} field={field_path}] was: {was!r}, now: {now!r}"
        )

    def _dedup_union(a: list, b: list, cap: int = LIST_CAP) -> list:
        # Preserve order, drop duplicates (using JSON string for non-hashable).
        seen: set[str] = set()
        out: list = []
        for item in list(a) + list(b):
            try:
                key = json.dumps(item, sort_keys=True, default=str)
            except (TypeError, ValueError):
                key = repr(item)
            if key in seen:
                continue
            seen.add(key)
            out.append(item)
            if len(out) >= cap:
                break
        return out

    def _walk(dst: dict, src_d: dict, path: str) -> None:
        for key, new_v in src_d.items():
            full_path = f"{path}.{key}" if path else key
            if new_v is None:
                # Don't overwrite known data with null.
                continue
            if key not in dst:
                dst[key] = new_v
                continue
            old_v = dst[key]
            # Both dicts -> recurse.
            if isinstance(old_v, dict) and isinstance(new_v, dict):
                _walk(old_v, new_v, full_path)
                continue
            # Both lists -> union.
            if isinstance(old_v, list) and isinstance(new_v, list):
                dst[key] = _dedup_union(old_v, new_v)
                continue
            # Scalars or type mismatches.
            if old_v == new_v:
                continue
            _log(full_path, old_v, new_v)
            dst[key] = new_v

    _walk(merged, new, "")
    return merged, conflicts


# ---------------------------------------------------------------------------
# Public API — used by HTTP routes and MCP tools.
# ---------------------------------------------------------------------------


def get_entity(name: str) -> dict | None:
    """Resolve by canonical_name OR alias. Returns dict with parsed ``data``
    (in addition to raw ``data_json``) or ``None`` if not found."""
    if not name:
        return None
    with db.get_conn() as conn:
        row = db.get_entity_by_name(conn, str(name))
    return _entity_with_parsed_data(row)


def search_entities(query: str, limit: int = 10) -> list[dict]:
    if not query:
        return []
    with db.get_conn() as conn:
        rows = db.search_entities(conn, str(query), int(limit))
    return [_entity_with_parsed_data(r) for r in rows]


def list_entities(
    kind: str | None = None,
    *,
    query: str | None = None,
    limit: int = 200,
    offset: int = 0,
) -> list[dict]:
    """List, optionally filtered by ``kind`` and/or substring ``query``.

    If ``query`` is supplied, ``offset`` is ignored (search has its own
    ordering); ``kind`` filtering is applied client-side after search.
    """
    with db.get_conn() as conn:
        if query:
            rows = db.search_entities(conn, str(query), int(limit))
            if kind:
                rows = [r for r in rows if r.get("kind") == kind]
        else:
            rows = db.list_entities(
                conn, kind=kind, limit=int(limit), offset=int(offset)
            )
    return [_entity_with_parsed_data(r) for r in rows]


def upsert_entity(
    name: str,
    kind: str,
    fields: dict | None = None,
    *,
    aliases: list[str] | None = None,
    source_message_id: str | None = None,
    source_account: str | None = None,
    role: str | None = None,
) -> dict:
    """Resolve by name, deep-merge ``fields`` into existing data_json, log
    scalar conflicts into ``free_notes``, auto-add aliases, optionally link
    a source mention, and lower confidence by 0.1 per conflict.

    See module docstring + plan §4.2 for the contract.

    Raises ``ValueError`` for an invalid ``kind``.
    """
    if not name or not str(name).strip():
        raise ValueError("upsert_entity: name required")
    if kind not in VALID_KINDS:
        raise ValueError(
            f"upsert_entity: kind must be one of {VALID_KINDS!r}, got {kind!r}"
        )
    fields = fields if isinstance(fields, dict) else {}
    aliases = list(aliases or [])
    source = _format_source(source_account, source_message_id)

    with db.get_conn() as conn:
        existing = db.get_entity_by_name(conn, str(name))
        conflict_lines: list[str] = []
        confidence_to_set: float | None = None

        if existing is None:
            # Brand-new entity: insert with empty defaults, then merge fields.
            entity_id = db.insert_entity(conn, str(name), str(kind))
            existing = db.get_entity_by_id(conn, entity_id)
            existing_data = {}
            existing_kind = str(kind)
            existing_notes = ""
            existing_confidence = 1.0
        else:
            entity_id = int(existing["id"])
            existing_data = _parse_data(existing.get("data_json", "{}"))
            existing_kind = existing.get("kind") or "other"
            existing_notes = existing.get("free_notes") or ""
            existing_confidence = float(existing.get("confidence", 1.0))

        # 2. Kind handling: log conflict if differs; upgrade if existing was 'other'.
        new_kind = existing_kind
        if existing is not None and existing_kind != kind:
            conflict_lines.append(
                f"[{_now_iso()} source={source} field=kind] "
                f"was: {existing_kind!r}, now: {kind!r}"
            )
            if existing_kind == "other":
                new_kind = str(kind)

        # 3. Deep-merge data.
        merged, merge_conflicts = merge_data(existing_data, fields, source)
        conflict_lines.extend(merge_conflicts)

        # 6. Confidence drop per conflict.
        if conflict_lines:
            new_confidence = max(
                CONFIDENCE_FLOOR,
                existing_confidence - CONFIDENCE_DROP * len(conflict_lines),
            )
            confidence_to_set = new_confidence
        else:
            confidence_to_set = existing_confidence

        # Compose new free_notes by appending conflict lines (newline-separated).
        new_notes = existing_notes
        if conflict_lines:
            sep = "\n" if new_notes and not new_notes.endswith("\n") else ""
            new_notes = (new_notes or "") + sep + "\n".join(conflict_lines)

        # 7. Persist update.
        db.update_entity(
            conn,
            entity_id,
            kind=new_kind if new_kind != existing_kind else None,
            data_json=json.dumps(merged, ensure_ascii=False, sort_keys=True),
            free_notes=new_notes if new_notes != existing_notes else None,
            confidence=(
                confidence_to_set
                if confidence_to_set != existing_confidence
                else None
            ),
        )

        # 4. Aliases: auto-add the original ``name`` if it didn't match the
        # canonical exactly (i.e. caller used an alias to find the row), plus
        # every entry in ``aliases``.
        canonical = str(existing["canonical_name"])
        if str(name) != canonical:
            db.add_entity_alias(conn, entity_id, str(name))
        for alias in aliases:
            if not alias:
                continue
            alias_str = str(alias).strip()
            if not alias_str or alias_str == canonical:
                continue
            db.add_entity_alias(conn, entity_id, alias_str)

        # 5. Mention link.
        if source_message_id and source_account:
            db.add_entity_mention(
                conn,
                entity_id,
                str(source_account),
                str(source_message_id),
                role=role,
            )

        # 8. Refresh and return.
        refreshed = db.get_entity_by_id(conn, entity_id)
    return _entity_with_parsed_data(refreshed)


def delete_entity(name: str) -> dict:
    """Resolve by name, then ``db.delete_entity`` (cascades to aliases +
    mentions per FK). Returns ``{"deleted": bool}``."""
    if not name:
        return {"deleted": False}
    with db.get_conn() as conn:
        row = db.get_entity_by_name(conn, str(name))
        if row is None:
            return {"deleted": False}
        db.delete_entity(conn, int(row["id"]))
    return {"deleted": True}


def link_entity_to_message(
    name: str, account: str, message_id: str, role: str | None = None
) -> dict:
    """Resolve entity by name; add a mention row. Returns
    ``{"linked": bool, "entity_id": int}``. ``linked=False`` only if the
    entity doesn't exist (the underlying INSERT OR IGNORE never raises)."""
    if not name or not account or not message_id:
        return {"linked": False, "entity_id": 0}
    with db.get_conn() as conn:
        row = db.get_entity_by_name(conn, str(name))
        if row is None:
            return {"linked": False, "entity_id": 0}
        eid = int(row["id"])
        db.add_entity_mention(conn, eid, str(account), str(message_id), role=role)
    return {"linked": True, "entity_id": eid}


def get_entities_in_message(account: str, message_id: str) -> list[dict]:
    """Reverse lookup: which entities are linked to this message?"""
    if not account or not message_id:
        return []
    with db.get_conn() as conn:
        rows = db.list_entities_for_message(conn, str(account), str(message_id))
    return [_entity_with_parsed_data(r) for r in rows]
