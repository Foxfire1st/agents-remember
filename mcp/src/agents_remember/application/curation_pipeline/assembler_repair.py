"""Repair patches, admission-criteria sanitisation and their provenance.

Split out of the assembler so neither module crosses the structural line limit. The
assembler re-exports every public name here for its existing callers.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from .handoff import HandoffDraft
from .provenance import ProvenanceItem, ProvenanceLedger, detect_unauthorized_disposition_flips

_LIST_PATCH_SECTIONS = (
    "upsert_entries",
    "upsert_records",
    "upsert_history",
    "remove_entry_ids",
    "remove_record_keys",
    "remove_history_subjects",
    "request_fresh_rejudgment_subjects",
)


@dataclass(frozen=True)
class RepairPatchResult:
    """Outcome of a repair patch applied under the disposition-flip ban."""

    applied: bool
    unauthorized_flips: list[tuple[str, str, str]]
    requested_rejudgments: list[dict[str, str]]
    schema_errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class PatchCall:
    """The model call that produced one repair patch."""

    call_id: str
    phase: str
    prompt_sha256: str
    reasoning: str


def _as_list_section(patch: dict[str, Any], name: str) -> list[Any]:
    value = patch.get(name)
    return list(value) if isinstance(value, (list, tuple)) else []


def validate_repair_patch_keys(patch: dict[str, Any]) -> list[str]:
    """Every patch section must be a list (or null) and every upsert row must carry a primary key."""

    if not isinstance(patch, dict):
        return ["repair patch must be a JSON object"]
    errors: list[str] = []
    for section in _LIST_PATCH_SECTIONS:
        value = patch.get(section)
        if value is not None and not isinstance(value, (list, tuple)):
            errors.append(f"{section} must be a list when present, got {type(value).__name__}")
    errors.extend(_validate_entry_keys(_as_list_section(patch, "upsert_entries")))
    errors.extend(_validate_record_keys(_as_list_section(patch, "upsert_records")))
    errors.extend(_validate_history_keys(_as_list_section(patch, "upsert_history")))
    return errors


def _validate_entry_keys(rows: list[Any]) -> list[str]:
    errors: list[str] = []
    for index, entry in enumerate(rows):
        if not isinstance(entry, dict) or not str(entry.get("id") or "").strip():
            inv = entry.get("invariant_id") if isinstance(entry, dict) else None
            errors.append(
                f"upsert_entries[{index}] missing required non-empty 'id' (invariant_id={inv!r})"
            )
    return errors


def _validate_record_keys(rows: list[Any]) -> list[str]:
    errors: list[str] = []
    for index, record in enumerate(rows):
        if (
            not isinstance(record, dict)
            or not str(record.get("key") or record.get("id") or "").strip()
        ):
            errors.append(f"upsert_records[{index}] missing required non-empty 'key' or 'id'")
    return errors


def _validate_history_keys(rows: list[Any]) -> list[str]:
    errors: list[str] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or not str(row.get("subject") or "").strip():
            errors.append(f"upsert_history[{index}] missing required non-empty 'subject'")
    return errors


def apply_repair_patch_guarded(
    draft: HandoffDraft, patch: dict[str, Any], provenance: ProvenanceLedger, call: PatchCall
) -> RepairPatchResult:
    """Apply a repair patch only when every key is present and no disposition flips."""

    errors = validate_repair_patch_keys(patch)
    if errors:
        return RepairPatchResult(
            applied=False, unauthorized_flips=[], requested_rejudgments=[], schema_errors=errors
        )
    before = draft.to_strict_dict()
    provenance.snapshot_baseline_dispositions(before)
    candidate = _patched_candidate(draft, patch)
    flips = detect_unauthorized_disposition_flips(
        before,
        candidate.to_strict_dict(),
        baseline_dispositions=provenance.baseline_dispositions,
    )
    rejudgments = _fresh_rejudgments(patch)
    if flips:
        return RepairPatchResult(
            applied=False,
            unauthorized_flips=flips,
            requested_rejudgments=_with_flip_triggers(rejudgments, flips),
        )
    draft.entries = candidate.entries
    draft.records = candidate.records
    draft.history = candidate.history
    _record_patch_provenance(patch, provenance, call)
    return RepairPatchResult(applied=True, unauthorized_flips=[], requested_rejudgments=rejudgments)


def _patched_candidate(draft: HandoffDraft, patch: dict[str, Any]) -> HandoffDraft:
    candidate = HandoffDraft(
        entries=copy.deepcopy(draft.entries),
        records=copy.deepcopy(draft.records),
        history=copy.deepcopy(draft.history),
    )
    for entry_id in _as_list_section(patch, "remove_entry_ids"):
        candidate.remove_entry(str(entry_id))
    for entry in _as_list_section(patch, "upsert_entries"):
        if isinstance(entry, dict):
            candidate.upsert_entry(entry)
    for key in _as_list_section(patch, "remove_record_keys"):
        candidate.remove_record(str(key))
    for record in _as_list_section(patch, "upsert_records"):
        if isinstance(record, dict):
            candidate.upsert_record(record)
    for subject in _as_list_section(patch, "remove_history_subjects"):
        candidate.remove_history(str(subject))
    for row in _as_list_section(patch, "upsert_history"):
        if isinstance(row, dict):
            candidate.upsert_history(row)
    return candidate


def _fresh_rejudgments(patch: dict[str, Any]) -> list[dict[str, str]]:
    return [
        {
            "subject": str(item.get("subject") or "").strip(),
            "trigger": str(item.get("trigger") or "repair_requested_rejudgment"),
        }
        for item in _as_list_section(patch, "request_fresh_rejudgment_subjects")
        if isinstance(item, dict) and str(item.get("subject") or "").strip()
    ]


def _with_flip_triggers(
    rejudgments: list[dict[str, str]], flips: list[tuple[str, str, str]]
) -> list[dict[str, str]]:
    result = list(rejudgments)
    for subject, old, new in flips:
        if not any(row["subject"] == subject for row in result):
            result.append({"subject": subject, "trigger": f"blocked_repair_flip:{old}->{new}"})
    return result


def _record_patch_provenance(
    patch: dict[str, Any], provenance: ProvenanceLedger, call: PatchCall
) -> None:
    for row in _as_list_section(patch, "upsert_entries"):
        if isinstance(row, dict) and str(row.get("id") or "").strip():
            _record_one_patch_item(provenance, "entry", str(row["id"]).strip(), call)
    for record in _as_list_section(patch, "upsert_records"):
        key = (
            str(record.get("key") or record.get("id") or "").strip()
            if isinstance(record, dict)
            else ""
        )
        if key:
            _record_one_patch_item(provenance, "record", key, call)
    for row in _as_list_section(patch, "upsert_history"):
        if isinstance(row, dict) and str(row.get("subject") or "").strip():
            _record_one_patch_item(provenance, "history", str(row["subject"]).strip(), call)


def _record_one_patch_item(
    provenance: ProvenanceLedger, item_kind: str, item_key: str, call: PatchCall
) -> None:
    provenance.record(
        ProvenanceItem(
            item_kind=item_kind,
            item_key=item_key,
            source_call_id=call.call_id,
            phase=call.phase,
            prompt_sha256=call.prompt_sha256,
            model_reasoning=call.reasoning,
        )
    )


def sanitize_new_record_admission_criteria(
    draft: HandoffDraft,
    *,
    base_invariant_ids: set[str] | None = None,
    provenance: ProvenanceLedger | None = None,
) -> int:
    """Strip unsupported checkable admission criteria from newly authored invariants."""

    realizes, proved = _criterion_index(draft)
    fixed = 0
    for entry in draft.entries:
        fixed += _sanitize_new_clause_entry(entry, realizes, proved, provenance)
    for record in draft.records:
        fixed += _sanitize_new_record(record, realizes, proved, base_invariant_ids, provenance)
    return fixed


def _sanitize_new_clause_entry(
    entry: Any,
    realizes: dict[str, set[str]],
    proved: set[str],
    provenance: ProvenanceLedger | None,
) -> int:
    if not isinstance(entry, dict) or entry.get("invariant_id"):
        return 0
    kind = str(entry.get("kind") or "clause").strip().lower()
    if kind != "clause":
        return 0
    admission = entry.get("admission")
    entry_id = str(entry.get("id") or "").strip()
    if not entry_id or not isinstance(admission, dict):
        return 0
    keys = (entry_id, f"handoff:{entry_id}")
    files = set().union(*(realizes.get(k, set()) for k in keys))
    has_proof = any(k in proved for k in keys)
    return _apply_criteria_sanitization(admission, entry_id, files, has_proof, provenance)


def _sanitize_new_record(
    record: Any,
    realizes: dict[str, set[str]],
    proved: set[str],
    base_invariant_ids: set[str] | None,
    provenance: ProvenanceLedger | None,
) -> int:
    if (
        not isinstance(record, dict)
        or str(record.get("kind") or "invariant").lower() != "invariant"
    ):
        return 0
    record_id = str(record.get("id") or "").strip()
    record_key = str(record.get("key") or record_id).strip()
    action = str(record.get("action") or "").strip().lower()
    is_new = (
        not record_id
        or action == "create"
        or (base_invariant_ids is not None and record_id not in base_invariant_ids)
    )
    if not is_new:
        return 0
    admission = _record_admission_dict(record)
    if admission is None:
        return 0
    lookup_keys = _record_lookup_keys(record, record_id, record_key)
    files = set().union(*(realizes.get(k, set()) for k in lookup_keys))
    has_proof = any(k in proved for k in lookup_keys)
    return _apply_criteria_sanitization(
        admission, record_id or record_key or "<new-invariant>", files, has_proof, provenance
    )


def _record_admission_dict(record: dict[str, Any]) -> dict[str, Any] | None:
    for container in (record.get("fields"), record.get("content"), record):
        if isinstance(container, dict) and isinstance(container.get("admission"), dict):
            return container["admission"]
    return None


def _record_lookup_keys(record: dict[str, Any], record_id: str, record_key: str) -> set[str]:
    keys = {k for k in (record_id, record_key, f"handoff:{record_key}") if k and k != "handoff:"}
    entry_ref = str(record.get("entry") or "").strip()
    if entry_ref:
        keys.update({entry_ref, f"handoff:{entry_ref}"})
    return keys


def _apply_criteria_sanitization(
    admission: dict[str, Any],
    label: str,
    files: set[str],
    has_proof: bool,
    provenance: ProvenanceLedger | None,
) -> int:
    if not isinstance(admission.get("criteria"), list):
        return 0
    original = [str(c).strip() for c in admission["criteria"] if str(c).strip()]
    kept, removed = _filter_criteria(original, len(files), has_proof)
    if not removed:
        return 0
    if not kept:
        kept = _fallback_criterion(len(files), has_proof)
    admission["criteria"] = kept
    if provenance is not None:
        provenance.deterministic_alignments.append(
            {
                "kind": "pre_write_admission_criteria_sanitized",
                "invariant_id": label,
                "removed_criteria": removed,
                "before_criteria": original,
                "after_criteria": kept,
                "realizes_files_count": len(files),
                "has_proves": has_proof,
            }
        )
    return 1


def _filter_criteria(
    original: list[str], file_count: int, has_proof: bool
) -> tuple[list[str], list[str]]:
    kept: list[str] = []
    removed: list[str] = []
    for criterion in original:
        unsupported = (criterion == "spans_locations" and file_count < 2) or (
            criterion == "guarded_by_test" and not has_proof
        )
        if unsupported:
            removed.append(criterion)
        elif criterion not in kept:
            kept.append(criterion)
    return kept, removed


def _criterion_index(draft: HandoffDraft) -> tuple[dict[str, set[str]], set[str]]:
    realizes: dict[str, set[str]] = {}
    proved: set[str] = set()
    for entry in draft.entries:
        if not isinstance(entry, dict):
            continue
        _index_one_entry(entry, realizes, proved)
    return realizes, proved


def _index_one_entry(
    entry: dict[str, Any], realizes: dict[str, set[str]], proved: set[str]
) -> None:
    keys = _entry_index_keys(entry)
    if not keys:
        return
    kind = str(entry.get("kind") or "clause").strip().lower()
    if kind in ("proves", "proof"):
        proved.update(keys)
        return
    if entry.get("proofs"):
        proved.update(keys)
    paths = _entry_realization_paths(entry)
    for key in keys:
        realizes.setdefault(key, set()).update(paths)


def _entry_index_keys(entry: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    for field_name in ("invariant_id", "invariant", "id"):
        val = str(entry.get(field_name) or "").strip()
        if val:
            keys.add(val)
            if field_name == "id":
                keys.add(f"handoff:{val}")
    return keys


def _entry_realization_paths(entry: dict[str, Any]) -> set[str]:
    paths: set[str] = set()
    targets = entry.get("target")
    if isinstance(targets, list):
        for target in targets:
            if isinstance(target, dict) and str(target.get("path") or "").strip():
                paths.add(str(target["path"]).strip())
    for key in ("file", "path", "source"):
        val = str(entry.get(key) or "").strip()
        if val:
            paths.add(val)
    anchor = entry.get("anchor")
    if isinstance(anchor, dict) and str(anchor.get("path") or "").strip():
        paths.add(str(anchor["path"]).strip())
    return paths


def _fallback_criterion(file_count: int, has_proof: bool) -> list[str]:
    if has_proof:
        return ["guarded_by_test"]
    if file_count >= 2:
        return ["spans_locations"]
    return ["prevents_costly_mistake"]
