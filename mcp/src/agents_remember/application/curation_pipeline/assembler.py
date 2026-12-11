"""Assemble the strict handoff, align it deterministically, and repair it under a flip ban.

The draft is a mutable working handoff. Before the writer sees it, the assembler proves every
row has a logged model call behind it, syncs family route coverage through the repository's
own ``family_routes`` rule, and refuses a repair patch that silently changes a disposition.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .assembler_examined import (
    sync_attached_invariant_covers,
    sync_family_assigned_examined,
)
from .assembler_families import sync_family_member_routes
from .assembler_repair import (
    PatchCall,
    RepairPatchResult,
    apply_repair_patch_guarded,
    sanitize_new_record_admission_criteria,
    validate_repair_patch_keys,
)
from .config import STRICT_HANDOFF_KEYS, HarnessAbort, StopReason
from .handoff import HandoffDraft
from .provenance import ProvenanceLedger

_CALL_PREFIX_RE = re.compile(r"^(call-\d+)")
_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_-]+")
_BARE_ID_LIST_KEYS = frozenset({"members", "examined", "considered"})


@dataclass(frozen=True, slots=True)
class NamespaceCallRequest:
    """Typed inputs for namespacing one model call's handoff entry IDs."""

    entries: list[dict[str, Any]]
    records: list[dict[str, Any]]
    history_rows: list[dict[str, Any]]
    call_id: str
    existing_entry_ids: Iterable[str] = field(default_factory=tuple)
    namespace_prefix: str | None = None


def _short_call_prefix(call_id: str) -> str:
    match = _CALL_PREFIX_RE.match(call_id.strip())
    if match:
        return match.group(1)
    cleaned = _SAFE_ID_RE.sub("_", call_id.strip()).strip("_")
    return cleaned[:24] or "call"


def _compile_ref_patterns(id_map: dict[str, str]) -> list[tuple[re.Pattern[str], str]]:
    return [
        (
            re.compile(
                r"(?<![A-Za-z0-9_-])((?:membership:)?handoff:)"
                + re.escape(old_id)
                + r"(?![A-Za-z0-9_-])"
            ),
            id_map[old_id],
        )
        for old_id in sorted(id_map, key=len, reverse=True)
    ]


def _rewrite_str_ref(
    text: str,
    id_map: dict[str, str],
    patterns: list[tuple[re.Pattern[str], str]],
    parent_key: str | None,
) -> str:
    if (parent_key == "handoff" or parent_key in _BARE_ID_LIST_KEYS) and text in id_map:
        return id_map[text]
    updated = text
    for pattern, replacement in patterns:
        updated = pattern.sub(rf"\g<1>{replacement}", updated)
    return updated


def _rewrite_entry_refs_in_obj(
    obj: Any,
    id_map: dict[str, str],
    patterns: list[tuple[re.Pattern[str], str]],
    *,
    parent_key: str | None = None,
) -> Any:
    """Rewrite intra-call ``handoff:<old>`` references after entry ids are namespaced."""

    if not id_map:
        return obj
    if isinstance(obj, str):
        return _rewrite_str_ref(obj, id_map, patterns, parent_key)
    if isinstance(obj, list):
        return [
            _rewrite_entry_refs_in_obj(item, id_map, patterns, parent_key=parent_key)
            for item in obj
        ]
    if isinstance(obj, dict):
        return {
            key: _rewrite_entry_refs_in_obj(value, id_map, patterns, parent_key=str(key))
            for key, value in obj.items()
        }
    return obj


def _assign_unique_id(original: str, prefix: str, used: set[str]) -> str:
    candidate = (
        original
        if original.startswith(f"{prefix}-") and original not in used
        else f"{prefix}-{original}"
    )
    if candidate in used:
        suffix = 2
        while f"{candidate}-{suffix}" in used:
            suffix += 1
        candidate = f"{candidate}-{suffix}"
    used.add(candidate)
    return candidate


def namespace_call_entries(
    request: NamespaceCallRequest,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    """Namespace one call's entry ids and rewrite every reference to them."""

    if not request.entries:
        return (
            copy.deepcopy(request.entries),
            copy.deepcopy(request.records),
            copy.deepcopy(request.history_rows),
            {},
        )
    prefix = (
        _SAFE_ID_RE.sub("_", request.namespace_prefix.strip()).strip("_")[:32]
        if request.namespace_prefix and request.namespace_prefix.strip()
        else _short_call_prefix(request.call_id)
    )
    used = {str(value) for value in request.existing_entry_ids if value}
    id_map: dict[str, str] = {}
    namespaced: list[dict[str, Any]] = []
    for raw_entry in request.entries:
        entry = copy.deepcopy(raw_entry)
        original = str(entry.get("id") or "").strip()
        if original:
            candidate = _assign_unique_id(original, prefix, used)
            id_map.setdefault(original, candidate)
            entry["id"] = candidate
        namespaced.append(entry)
    patterns = _compile_ref_patterns(id_map)
    rewritten_entries = [
        {
            **{
                key: _rewrite_entry_refs_in_obj(value, id_map, patterns, parent_key=str(key))
                for key, value in entry.items()
                if key != "id"
            },
            **({"id": entry["id"]} if "id" in entry else {}),
        }
        for entry in namespaced
    ]
    return (
        rewritten_entries,
        _rewrite_entry_refs_in_obj(copy.deepcopy(request.records), id_map, patterns),
        _rewrite_entry_refs_in_obj(copy.deepcopy(request.history_rows), id_map, patterns),
        id_map,
    )


def detect_cross_phase_conflicts(
    *,
    card_judgments: dict[str, dict[str, Any]],
    invariant_realization_files: dict[str, set[str]],
    draft: HandoffDraft,
) -> list[dict[str, Any]]:
    """Detect conflicting duplicate subjects and card/invariant behavior disagreements."""

    history_by_subject: dict[str, list[dict[str, Any]]] = {}
    for row in draft.history:
        history_by_subject.setdefault(str(row.get("subject") or ""), []).append(row)
    conflicts = _duplicate_subject_conflicts(history_by_subject)
    conflicts.extend(
        _card_behavior_conflicts(card_judgments, invariant_realization_files, history_by_subject)
    )
    return conflicts


def _duplicate_subject_conflicts(
    history_by_subject: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    conflicts: list[dict[str, Any]] = []
    for subject, rows in sorted(history_by_subject.items()):
        if len(rows) <= 1:
            continue
        dispositions = [str(row.get("disposition") or "") for row in rows]
        if len(set(dispositions)) > 1:
            conflicts.append(
                {
                    "type": "duplicate_conflicting_subject",
                    "subject": subject,
                    "dispositions": dispositions,
                }
            )
    return conflicts


def _card_behavior_conflicts(
    card_judgments: dict[str, dict[str, Any]],
    invariant_realization_files: dict[str, set[str]],
    history_by_subject: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    conflicts: list[dict[str, Any]] = []
    changed_files = {
        path for path, info in card_judgments.items() if bool(info.get("behavior_changed"))
    }
    for invariant_id, files in sorted(invariant_realization_files.items()):
        overlap = sorted(files & changed_files)
        if not overlap:
            continue
        for row in history_by_subject.get(invariant_id) or []:
            if str(row.get("disposition") or "") != "no_impact":
                continue
            conflicts.append(
                {
                    "type": "card_behavior_changed_vs_invariant_no_impact",
                    "subject": invariant_id,
                    "files": overlap,
                    "card_summaries": {
                        path: card_judgments[path].get("summary", "") for path in overlap
                    },
                    "invariant_disposition": "no_impact",
                    "invariant_reason": row.get("reason", ""),
                }
            )
    return conflicts


def sanitize_and_validate_strict_handoff(
    draft: HandoffDraft, provenance: ProvenanceLedger, logged_call_ids: set[str]
) -> dict[str, Any]:
    """Verify provenance, strip stray metadata, and enforce the strict top-level keys."""

    handoff = draft.to_strict_dict()
    if set(handoff) != set(STRICT_HANDOFF_KEYS):
        raise HarnessAbort(
            StopReason.LLM_SCHEMA_INVALID,
            f"handoff top-level keys must be exactly {STRICT_HANDOFF_KEYS}, got {tuple(handoff)}",
        )
    for section in STRICT_HANDOFF_KEYS:
        for item in handoff[section]:
            if isinstance(item, dict):
                for meta_key in (
                    "source_call_id",
                    "prompt_sha256",
                    "model_reasoning",
                    "_provenance",
                ):
                    item.pop(meta_key, None)
    for row in handoff["history"]:
        if isinstance(row, dict) and isinstance(row.get("because"), str):
            row["because"] = [row["because"]] if row["because"].strip() else []
    provenance.verify_handoff_coverage(handoff, logged_call_ids)
    return handoff


def write_strict_handoff(
    path: Path, draft: HandoffDraft, provenance: ProvenanceLedger, logged_call_ids: set[str]
) -> dict[str, Any]:
    handoff = sanitize_and_validate_strict_handoff(draft, provenance, logged_call_ids)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(handoff, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return handoff


__all__ = [
    "HandoffDraft",
    "NamespaceCallRequest",
    "PatchCall",
    "RepairPatchResult",
    "apply_repair_patch_guarded",
    "detect_cross_phase_conflicts",
    "namespace_call_entries",
    "sanitize_and_validate_strict_handoff",
    "sanitize_new_record_admission_criteria",
    "sync_attached_invariant_covers",
    "sync_family_assigned_examined",
    "sync_family_member_routes",
    "validate_repair_patch_keys",
    "write_strict_handoff",
]
