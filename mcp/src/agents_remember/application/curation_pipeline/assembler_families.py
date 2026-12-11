"""Family route coverage and examined-member alignment for the strict handoff.

Split out of the assembler so each module stays under the structural line limit.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.memory_quality.knowledge_validator.family_routes import route_covers

from .assembler_family_util import _guard_retained, _read_family, _trigger_provenance
from .handoff import HandoffDraft
from .provenance import ProvenanceItem, ProvenanceLedger


@dataclass(frozen=True, slots=True)
class _FamilySyncContext:
    draft: HandoffDraft
    records: dict[str, dict[str, Any]]
    history: dict[str, dict[str, Any]]
    member_paths: dict[str, list[tuple[str, str]]]
    code_root: Path | None
    provenance: ProvenanceLedger | None


@dataclass(frozen=True, slots=True)
class _FamilyState:
    document: dict[str, Any]
    family_id: str
    record: dict[str, Any] | None
    row: dict[str, Any] | None
    members: list[str]
    routes: list[str]


@dataclass(frozen=True, slots=True)
class _RouteSyncPlan:
    state: _FamilyState
    merged: list[str]
    valid: list[tuple[str, str, str]]
    note: str
    source_call: str
    source_prompt: str
    parents: list[str]


def _normalize_repo_rel_path(path: str) -> str:
    normalized = path.strip().replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized.lstrip("/")


def _without_descendant_routes(routes: set[str]) -> list[str]:
    return sorted(
        route
        for route in routes
        if not any(route_covers(other, route) for other in routes if other != route)
    )


def _extract_entry_target_paths(entry: dict[str, Any]) -> list[str]:
    targets = entry.get("target")
    if not isinstance(targets, list):
        return []
    return [
        _normalize_repo_rel_path(str(target.get("path") or ""))
        for target in targets
        if isinstance(target, dict) and str(target.get("path") or "").strip()
    ]


def _member_entry_paths(
    draft: HandoffDraft, provenance: ProvenanceLedger | None = None
) -> dict[str, list[tuple[str, str]]]:
    paths: dict[str, list[tuple[str, str]]] = {}
    retained = _guard_retained(provenance)
    for entry in draft.entries:
        if not isinstance(entry, dict) or str(entry.get("kind") or "").strip().lower() == "proof":
            continue
        entry_id = str(entry.get("id") or "").strip()
        invariant_id = str(entry.get("invariant_id") or "").strip()
        if not entry_id or (invariant_id and (invariant_id, entry_id) in retained):
            continue
        entry_paths = _extract_entry_target_paths(entry)
        if not entry_paths:
            continue
        key = invariant_id if invariant_id.startswith("INV-") else f"handoff:{entry_id}"
        paths.setdefault(key, []).extend((path, entry_id) for path in entry_paths)
    return paths


def _clean_members(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    return [str(member).strip() for member in raw if isinstance(member, str)]


def _clean_routes(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    return [
        "." if str(route).strip() == "." else _normalize_repo_rel_path(str(route))
        for route in raw
        if isinstance(route, str)
    ]


def _family_effective_fields(
    document: dict[str, Any], record: dict[str, Any] | None
) -> tuple[list[str], list[str], Any]:
    if record is None:
        return (
            _clean_members(document.get("members")),
            _clean_routes(document.get("routes")),
            document.get("admission"),
        )
    fields = record.get("fields") if isinstance(record.get("fields"), dict) else {}
    keep = {str(key) for key in (record.get("keep") or ()) if isinstance(key, str)}

    def effective(name: str) -> Any:
        return fields[name] if (name in fields and name not in keep) else document.get(name)

    return (
        _clean_members(effective("members")),
        _clean_routes(effective("routes")),
        effective("admission"),
    )


def _route_targets(
    members: list[str],
    routes: list[str],
    member_paths: dict[str, list[tuple[str, str]]],
    code_root: Path | None,
) -> tuple[set[str], list[tuple[str, str, str]]]:
    needed: set[str] = set()
    valid: list[tuple[str, str, str]] = []
    for member in members:
        for path, entry_id in member_paths.get(member, ()):
            if any(route_covers(route, path) for route in routes):
                continue
            directory = posixpath.dirname(path) or "."
            if code_root is not None and directory != "." and not (code_root / directory).is_dir():
                continue
            needed.add(directory)
            valid.append((path, entry_id, member))
    return needed, valid


def sync_family_member_routes(
    draft: HandoffDraft,
    *,
    memory_root: Path | None,
    code_root: Path | None = None,
    provenance: ProvenanceLedger | None = None,
) -> list[dict[str, Any]]:
    """Extend stored family routes when attached member realizations fall outside them."""

    if memory_root is None:
        return []
    families_dir = memory_root / "knowledge" / "families"
    member_paths = _member_entry_paths(draft, provenance)
    if not families_dir.is_dir() or not member_paths:
        return []
    ctx = _FamilySyncContext(
        draft=draft,
        records={
            str(record.get("id") or "").strip(): record
            for record in draft.records
            if isinstance(record, dict) and record.get("kind") == "family"
        },
        history={
            str(row.get("subject") or "").strip(): row
            for row in draft.history
            if isinstance(row, dict) and str(row.get("subject") or "").strip().startswith("FAM-")
        },
        member_paths=member_paths,
        code_root=code_root,
        provenance=provenance,
    )
    alignments: list[dict[str, Any]] = []
    for family_file in sorted(families_dir.glob("FAM-*.json")):
        event = _sync_one_family(ctx, family_file)
        if event is not None:
            alignments.append(event)
    return alignments


def _sync_one_family(ctx: _FamilySyncContext, family_file: Path) -> dict[str, Any] | None:
    state = _family_sync_state(_read_family(family_file), ctx.history, ctx.records)
    if state is None:
        return None
    needed, valid = _route_targets(state.members, state.routes, ctx.member_paths, ctx.code_root)
    if not needed:
        return None
    merged = _without_descendant_routes(set(state.routes) | needed)
    if merged == sorted(state.routes):
        return None
    return _apply_route_sync(ctx, state, merged, valid)


def _family_sync_state(
    document: dict[str, Any] | None,
    history: dict[str, dict[str, Any]],
    records: dict[str, dict[str, Any]],
) -> _FamilyState | None:
    if document is None:
        return None
    family_id = str(document.get("id") or "").strip()
    if not family_id.startswith("FAM-") or str(document.get("status") or "").lower() == "retired":
        return None
    row = history.get(family_id)
    if row is not None and str(row.get("disposition") or "").lower() == "retired":
        return None
    record = records.get(family_id)
    if _record_is_retired_or_removed(record):
        return None
    members, routes, admission = _family_effective_fields(document, record)
    if not routes and admission == "legacy-unassessed":
        return None
    return _FamilyState(document, family_id, record, row, members, routes)


def _record_is_retired_or_removed(record: dict[str, Any] | None) -> bool:
    if record is None:
        return False
    fields = record.get("fields") if isinstance(record.get("fields"), dict) else {}
    return record.get("remove") is True or str(fields.get("status") or "").lower() == "retired"


def _apply_route_sync(
    ctx: _FamilySyncContext,
    state: _FamilyState,
    merged: list[str],
    valid: list[tuple[str, str, str]],
) -> dict[str, Any] | None:
    source_call, source_prompt, parents = _trigger_provenance(
        ctx.provenance, state.family_id, valid
    )
    if ctx.provenance is not None and not source_call:
        return None
    added = sorted(set(merged) - set(state.routes))
    uncovered = sorted({path for path, _, _ in valid})
    note = (
        f" Deterministic pre-write route sync added route(s) {added} to cover attached member "
        f"realization(s) at {uncovered}."
    )
    plan = _RouteSyncPlan(state, merged, valid, note, source_call, source_prompt, parents)
    record_key = _prepare_route_record(ctx, plan)
    old_disposition = str(state.row.get("disposition") or "") if state.row is not None else None
    updated_row = _prepare_route_row(ctx, plan)
    event = {
        "kind": "family_member_routes_sync",
        "family_id": state.family_id,
        "record_key": record_key,
        "before_routes": state.routes,
        "after_routes": merged,
        "added_routes": added,
        "before_disposition": old_disposition,
        "after_disposition": str(updated_row.get("disposition") or ""),
        "uncovered_paths": uncovered,
        "trigger_entries": sorted({entry for _, entry, _ in valid}),
        "trigger_members": sorted({member for _, _, member in valid}),
        "reason": note.strip(),
    }
    if ctx.provenance is not None:
        ctx.provenance.deterministic_alignments.append(event)
    return event


def _prepare_route_record(ctx: _FamilySyncContext, plan: _RouteSyncPlan) -> str:
    state = plan.state
    if state.record is None:
        kept_fields = [
            name
            for name in ("title", "guarantee", "members", "admission")
            if state.document.get(name) is not None
        ]
        record_key = f"{state.family_id.lower()}-routes"
        record: dict[str, Any] = {
            "key": record_key,
            "kind": "family",
            "id": state.family_id,
            "fields": {"routes": plan.merged},
        }
        if kept_fields:
            record["keep"] = kept_fields
        ctx.draft.upsert_record(record)
        _record_family_provenance(ctx.provenance, "record", record_key, plan)
        return record_key
    fields = state.record.setdefault("fields", {})
    if isinstance(fields, dict):
        fields["routes"] = plan.merged
    if isinstance(state.record.get("keep"), list):
        kept = [key for key in state.record["keep"] if key != "routes"]
        if kept:
            state.record["keep"] = kept
        else:
            state.record.pop("keep", None)
    return str(state.record.get("key") or state.record.get("id") or state.family_id)


def _prepare_route_row(ctx: _FamilySyncContext, plan: _RouteSyncPlan) -> dict[str, Any]:
    state = plan.state
    if state.row is None:
        row: dict[str, Any] = {
            "subject": state.family_id,
            "disposition": "rerouted",
            "examined": list(state.members),
            "reason": plan.note.strip(),
        }
        ctx.draft.upsert_history(row)
        _record_family_provenance(ctx.provenance, "history", state.family_id, plan)
        return row
    row = state.row
    if str(row.get("disposition") or "").lower() in ("no_impact", "stands"):
        row["disposition"] = "rerouted"
        row.pop("effect", None)
    if not isinstance(row.get("examined"), list) or not row["examined"]:
        row["examined"] = list(state.members)
    if plan.note.strip() not in str(row.get("reason") or ""):
        row["reason"] = (str(row.get("reason") or "").strip() + plan.note).strip()
    return row


def _record_family_provenance(
    provenance: ProvenanceLedger | None,
    item_kind: str,
    item_key: str,
    plan: _RouteSyncPlan,
) -> None:
    if provenance is None:
        return
    covered = sorted({path for path, _, _ in plan.valid})
    provenance.record(
        ProvenanceItem(
            item_kind=item_kind,
            item_key=item_key,
            source_call_id=plan.source_call,
            phase="phase4_family_route_sync",
            prompt_sha256=plan.source_prompt,
            model_reasoning=f"Deterministic route extension for {plan.state.family_id} covering {covered}.",
            parent_call_ids=tuple(plan.parents),
        )
    )
