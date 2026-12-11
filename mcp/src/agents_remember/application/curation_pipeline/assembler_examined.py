"""Normalise and align family ``examined`` member rows and attached invariant covers."""

from __future__ import annotations

from typing import Any

from .assembler_family_util import _guard_retained
from .handoff import HandoffDraft
from .provenance import ProvenanceLedger


def _extract_examined_ids(raw: list[Any]) -> list[str]:
    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw:
        member = (
            str(item.get("id") or item.get("invariant_id") or item.get("subject") or "").strip()
            if isinstance(item, dict)
            else str(item or "").strip()
        )
        if member and member not in seen:
            seen.add(member)
            normalized.append(member)
    return normalized


def _normalize_family_examined(
    draft: HandoffDraft,
    alignments: list[dict[str, Any]],
    provenance: ProvenanceLedger | None,
) -> None:
    for row in draft.history:
        if not isinstance(row, dict):
            continue
        subject = str(row.get("subject") or "").strip()
        raw = row.get("examined")
        if (
            not subject.startswith("FAM-")
            or not isinstance(raw, list)
            or not any(isinstance(item, dict) for item in raw)
        ):
            continue
        normalized = _extract_examined_ids(raw)
        if not normalized:
            continue
        row["examined"] = normalized
        event = {
            "kind": "family_examined_dict_normalize",
            "family_id": subject,
            "examined_count": len(normalized),
            "reason": "Normalized stored-style {id, revision} dicts in family history.examined[] to bare ids.",
        }
        alignments.append(event)
        if provenance is not None:
            provenance.deterministic_alignments.append(event)


def _sync_assigned_examined(
    draft: HandoffDraft,
    alignments: list[dict[str, Any]],
    provenance: ProvenanceLedger | None,
) -> None:
    history_by_subject = {
        str(row.get("subject") or ""): row
        for row in draft.history
        if isinstance(row, dict) and row.get("subject")
    }
    for record in draft.records:
        assigned = _assigned_family_members(record)
        if assigned is None:
            continue
        family_id, members, handoff_members = assigned
        row = history_by_subject.get(family_id)
        if row is None:
            continue
        disposition = str(row.get("disposition") or "")
        if disposition not in ("assigned", "changed", "rerouted"):
            continue
        added = _merge_examined(row, members, handoff_members)
        if added is None:
            continue
        _record_examined_alignment(alignments, provenance, family_id, disposition, added)


def _assigned_family_members(record: Any) -> tuple[str, list[str], list[str]] | None:
    if not isinstance(record, dict) or record.get("kind") != "family":
        return None
    family_id = str(record.get("id") or "").strip()
    fields = record.get("fields")
    if not family_id or not isinstance(fields, dict) or not isinstance(fields.get("members"), list):
        return None
    members = [str(member) for member in fields["members"] if isinstance(member, str)]
    handoff_members = [member for member in members if member.startswith("handoff:")]
    return (family_id, members, handoff_members) if handoff_members else None


def _merge_examined(
    row: dict[str, Any], members: list[str], handoff_members: list[str]
) -> list[str] | None:
    existing = row.get("examined")
    examined = [str(item) for item in existing] if isinstance(existing, list) else list(members)
    added = [token for token in handoff_members if token not in examined]
    if not added and isinstance(existing, list):
        return None
    row["examined"] = examined + added
    return added


def _record_examined_alignment(
    alignments: list[dict[str, Any]],
    provenance: ProvenanceLedger | None,
    family_id: str,
    disposition: str,
    added: list[str],
) -> None:
    event = {
        "kind": "family_assigned_examined_sync",
        "family_id": family_id,
        "disposition": disposition,
        "added_to_examined": added,
        "reason": "Synced handoff member alias(es) into family history.examined.",
    }
    alignments.append(event)
    if provenance is not None:
        provenance.deterministic_alignments.append(event)


def _attached_entry_key(entry: Any, retained: set[tuple[str, str]]) -> tuple[str, str] | None:
    if not isinstance(entry, dict):
        return None
    invariant_id = str(entry.get("invariant_id") or "").strip()
    entry_id = str(entry.get("id") or "").strip()
    if not (invariant_id.startswith("INV-") and entry_id):
        return None
    if (invariant_id, entry_id) in retained:
        return None
    return invariant_id, entry_id


def _sync_one_attached_cover(
    row: dict[str, Any], invariant_id: str, entry_id: str
) -> dict[str, Any] | None:
    covers = list(row.get("covers") or ()) if isinstance(row.get("covers"), list) else []
    covered = any(
        isinstance(cover, dict) and str(cover.get("handoff") or "").strip() == entry_id
        for cover in covers
    )
    old = str(row.get("disposition") or "").strip()
    promote = old.lower() in ("moved", "no_impact")
    if covered and not promote:
        return None
    added_cover = None
    if not covered:
        added_cover = {"handoff": entry_id}
        covers.append(added_cover)
        row["covers"] = covers
    if promote:
        row["disposition"] = "extended"
        row.pop("effect", None)
    return {
        "kind": "attached_invariant_covers_sync",
        "subject": invariant_id,
        "entry_id": entry_id,
        "before_disposition": old,
        "after_disposition": str(row.get("disposition") or ""),
        "added_cover": added_cover,
        "reason": "Ensured covers[] references the attached handoff entry and promoted moved/no_impact to extended.",
    }


def sync_attached_invariant_covers(
    draft: HandoffDraft, provenance: ProvenanceLedger | None = None
) -> list[dict[str, Any]]:
    """Cover every attached clause entry in an existing invariant row's ``covers``."""

    alignments: list[dict[str, Any]] = []
    retained = _guard_retained(provenance)
    history = {
        str(row.get("subject") or "").strip(): row
        for row in draft.history
        if isinstance(row, dict) and str(row.get("subject") or "").strip().startswith("INV-")
    }
    for entry in draft.entries:
        pair = _attached_entry_key(entry, retained)
        if pair is None or pair[0] not in history:
            continue
        event = _sync_one_attached_cover(history[pair[0]], pair[0], pair[1])
        if event is None:
            continue
        alignments.append(event)
        if provenance is not None:
            provenance.deterministic_alignments.append(event)
    return alignments


def sync_family_assigned_examined(
    draft: HandoffDraft, provenance: ProvenanceLedger | None = None
) -> list[dict[str, Any]]:
    """Normalize family ``examined`` member rows and cover every handoff member added."""

    alignments: list[dict[str, Any]] = []
    _normalize_family_examined(draft, alignments, provenance)
    _sync_assigned_examined(draft, alignments, provenance)
    return alignments
