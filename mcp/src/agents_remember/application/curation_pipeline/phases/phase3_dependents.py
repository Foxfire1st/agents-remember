"""Phase 3: confirm the dependents whose watched document this leaf changed.

A dependent stands on another document. When that document changed, the dependent must be
confirmed in the same leaf, its ``stands_on`` links updated through canonical ``stands_on_patch``
target descriptors, and every confirmation paired with a changed history row. A dependent that is
due but whose watched document was not edited is left alone, while a blocking changed-document
dependent or malformed confirm response fails closed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import HarnessAbort, StopReason
from ..model_calls import CallRecord, ModelCallSpec
from ..phases.context import PhaseRun
from ..phases.phase2_support import CallOrigin, EmittedBatch, register_emitted
from ..prompt_requests import Phase3DependentPromptRequest
from ..prompts import build_phase3_dependent_prompt

_WRITER_OWNED_FIELDS = frozenset({"blob", "content", "revision", "state", "position", "reason"})
_RECORD_PREFIXES = ("INV-", "FAM-", "DEP-", "WKN-", "DEC-", "DES-", "ARC-")


@dataclass
class Phase3Result:
    """Every dependent this phase confirmed or intentionally left deferred."""

    confirmed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    outcomes: dict[str, dict[str, Any]] = field(default_factory=dict)


def run_phase3(run: PhaseRun, bundle: dict[str, Any]) -> Phase3Result:
    """Confirm each changed document's dependents through the canonical writer vocabulary."""

    result = Phase3Result()
    for target in collect_dependent_targets(bundle):
        dependent_id = str(target.get("recordId") or "")
        document = str(target.get("document") or "")
        edited = document in run.p0.file_diffs
        prompt = build_phase3_dependent_prompt(
            Phase3DependentPromptRequest(
                leaf_id=run.p0.leaf_id,
                dependent_id=dependent_id,
                document_path=document,
                document_edited_in_leaf=edited,
                dependent_meta=target,
                stands_on_targets_chunk=list(target.get("standsOnTargets") or ()),
                unresolvable_links=list(target.get("unresolvableLinks") or ()),
                blocking_deferrals=list(target.get("blockingDeferrals") or ()),
                document_diff_or_excerpt=_document_content_or_diff(
                    run.p0, run.cfg.code_root, document
                ),
                touched_link_diffs=_touched_link_diffs(target, run.p0.file_diffs),
                shared_diff_files=run.p0.leaf_shared_diff_files,
            )
        )
        call = run.llm.call_json(
            ModelCallSpec(
                phase="phase3_dependents",
                slice_label=dependent_id,
                system_prompt=run.p0.static_system_prompt,
                user_prompt=prompt,
            )
        )
        _apply_dependent_call(call, target, edited, run, result)
    return result


def collect_dependent_targets(bundle: dict[str, Any]) -> list[dict[str, Any]]:
    """The blocking changed-document items, touched stale dependents, and standalone deferrals."""

    obligations = bundle.get("obligations") or {}
    by_id: dict[str, dict[str, Any]] = {}
    _collect_changed_document_items(obligations, by_id)
    _collect_touched_stale_dependents(obligations, by_id)
    _attach_deferrals(obligations, by_id)
    return [by_id[key] for key in sorted(by_id)]


def _empty_target(
    dependent_id: str,
    document: str,
    record_path: Any,
    *,
    blocking_changed: bool,
    deferred: bool = False,
) -> dict[str, Any]:
    return {
        "recordId": dependent_id,
        "document": document,
        "revision": None,
        "recordPath": record_path,
        "blockingChangedDocument": blocking_changed,
        "deferred": deferred,
        "deferralIds": [],
        "blockingDeferrals": [],
        "touchedMovedLinks": [],
        "unresolvableLinks": [],
        "standsOnTargets": [],
    }


def _collect_changed_document_items(
    obligations: dict[str, Any], by_id: dict[str, dict[str, Any]]
) -> None:
    for item in obligations.get("worklistItems") or ():
        if item.get("kind") != "changed_document" or item.get("satisfiedBy"):
            continue
        dependent_id = str(item.get("subject") or "")
        if not dependent_id:
            continue
        facts = item.get("facts") or {}
        target = _empty_target(
            dependent_id,
            str(facts.get("document") or facts.get("recordedDocument") or ""),
            item.get("recordPath"),
            blocking_changed=True,
        )
        target["revision"] = facts.get("revision")
        target["standsOnTargets"] = list(item.get("standsOnTargets") or ())
        by_id[dependent_id] = target


def _collect_touched_stale_dependents(
    obligations: dict[str, Any], by_id: dict[str, dict[str, Any]]
) -> None:
    for entry in obligations.get("touchedStaleDependents") or ():
        dependent_id = str(entry.get("recordId") or "")
        if not dependent_id:
            continue
        target = by_id.setdefault(
            dependent_id,
            _empty_target(
                dependent_id,
                str(entry.get("document") or ""),
                entry.get("recordPath"),
                blocking_changed=bool(entry.get("inChangedDocumentWorklist")),
                deferred=bool(entry.get("deferred")),
            ),
        )
        _merge_stale_dependent_entry(target, entry)


def _merge_stale_dependent_entry(target: dict[str, Any], entry: dict[str, Any]) -> None:
    target["deferred"] = bool(entry.get("deferred")) or target["deferred"]
    if entry.get("revision") is not None and target.get("revision") is None:
        target["revision"] = entry.get("revision")
    for field_name in ("deferralIds", "touchedMovedLinks", "unresolvableLinks"):
        if entry.get(field_name):
            target[field_name] = list(entry[field_name])
    if entry.get("standsOnTargets") and not target["standsOnTargets"]:
        target["standsOnTargets"] = list(entry["standsOnTargets"])


def _attach_deferrals(obligations: dict[str, Any], by_id: dict[str, dict[str, Any]]) -> None:
    by_dependent: dict[str, list[dict[str, Any]]] = {}
    for deferral in (obligations.get("deferrals") or {}).get("blocking") or ():
        dependent_id = str(deferral.get("recordId") or "")
        if not dependent_id:
            continue
        by_dependent.setdefault(dependent_id, []).append(deferral)
        by_id.setdefault(
            dependent_id,
            _empty_target(
                dependent_id,
                str(deferral.get("document") or ""),
                deferral.get("recordPath"),
                blocking_changed=False,
                deferred=True,
            ),
        )
    for dependent_id, target in by_id.items():
        blocking = by_dependent.get(dependent_id) or []
        target["blockingDeferrals"] = blocking
        if blocking:
            target["deferred"] = True
            _append_deferral_ids(target["deferralIds"], blocking)


def _append_deferral_ids(target_ids: list[str], blocking: list[dict[str, Any]]) -> None:
    for deferral in blocking:
        for deferral_id in deferral.get("deferralIds") or ():
            token = str(deferral_id)
            if token and token not in target_ids:
                target_ids.append(token)
        single = str(deferral.get("id") or "")
        if single and single not in target_ids:
            target_ids.append(single)


def _document_content_or_diff(p0: Any, code_root: Path, document: str) -> str:
    if document in p0.file_diffs:
        return p0.file_diffs[document]
    path = code_root / document
    if path.is_file():
        return path.read_text(encoding="utf-8", errors="replace")
    return f"<document {document} absent at tip C>"


def _touched_link_diffs(target: dict[str, Any], file_diffs: dict[str, str]) -> dict[str, str]:
    diffs: dict[str, str] = {}
    for moved in target.get("touchedMovedLinks") or ():
        if isinstance(moved, dict):
            path = str(moved.get("path") or "")
            if path and path in file_diffs:
                diffs[path] = file_diffs[path]
    return diffs


def _apply_dependent_call(
    call: CallRecord,
    target: dict[str, Any],
    edited: bool,
    run: PhaseRun,
    result: Phase3Result,
) -> None:
    dependent_id = str(target.get("recordId") or "")
    document = str(target.get("document") or "")
    parsed = call.parsed_json
    action = str(parsed.get("action") or "confirm").strip()
    if (
        target.get("deferred")
        and not edited
        and not target.get("blockingChangedDocument")
        and action == "confirm"
    ):
        action = "skip_deferred_unedited"
    result.outcomes[dependent_id] = {"action": action, "reasoning": parsed.get("reasoning")}
    if action == "skip_deferred_unedited":
        if target.get("blockingChangedDocument"):
            raise HarnessAbort(
                StopReason.LLM_SCHEMA_INVALID,
                f"Phase 3 refused skip_deferred_unedited for blocking changed_document dependent {dependent_id}.",
            )
        result.skipped.append(dependent_id)
        return
    record = parsed.get("record") if isinstance(parsed.get("record"), dict) else {}
    history = parsed.get("history_row") if isinstance(parsed.get("history_row"), dict) else {}
    if not record or not history:
        raise HarnessAbort(
            StopReason.LLM_SCHEMA_INVALID,
            f"Phase 3 dependent {dependent_id} returned action={action!r} without both record and history_row.",
        )
    record = sanitize_dependent_record(
        record,
        dependent_id,
        document,
        unresolvable_links=list(target.get("unresolvableLinks") or ()),
    )
    _finalize_confirm_fields(record, history, target, (action, edited, run.p0.leaf_id))
    register_emitted(
        run.draft,
        run.provenance,
        EmittedBatch(records=[record], history_rows=[history]),
        CallOrigin(
            call_id=call.call_id,
            phase="phase3_dependents",
            prompt_sha256=call.prompt_sha256,
            reasoning=call.reasoning_text,
        ),
    )
    if action == "confirm":
        result.confirmed.append(dependent_id)


def _finalize_confirm_fields(
    record: dict[str, Any],
    history: dict[str, Any],
    target: dict[str, Any],
    confirm_ctx: tuple[str, bool, str],
) -> None:
    action, edited, leaf_id = confirm_ctx
    dependent_id = str(target.get("recordId") or "")
    if action != "confirm":
        return
    history["subject"] = dependent_id
    history.setdefault("disposition", "changed")
    fields = record.setdefault("fields", {})
    if isinstance(fields, dict):
        confirmed = fields.setdefault("confirmed", {})
        if isinstance(confirmed, dict):
            confirmed["task"] = leaf_id
            confirmed.setdefault("role", "curator")
            confirmed.setdefault("statement", "Confirmed against the changed watched document.")
        record.pop("confirmed", None)
        if (
            edited
            and target.get("deferralIds")
            and not fields.get("resolveDeferrals")
            and not fields.get("redefer")
        ):
            fields["resolveDeferrals"] = list(target["deferralIds"])


def sanitize_dependent_record(
    record: dict[str, Any],
    dependent_id: str,
    document: str,
    *,
    unresolvable_links: list[Any] | None = None,
) -> dict[str, Any]:
    """Strip writer-owned fields, pin identity, and inject canonical stands_on_patch removals."""

    cleaned = dict(record)
    cleaned["kind"] = "dependent"
    cleaned["id"] = dependent_id
    cleaned["key"] = str(cleaned.get("key") or f"dep-{dependent_id.lower()}")
    fields = dict(cleaned.get("fields") or {})
    for name in _WRITER_OWNED_FIELDS:
        fields.pop(name, None)
    fields["document"] = document
    patch = fields.get("stands_on_patch")
    if isinstance(patch, dict):
        fields["stands_on_patch"] = _strip_writer_owned_patch(patch)
    raw_inline = fields.pop("unresolvable_links", ())
    combined_unresolvable = list(unresolvable_links or ()) + (
        list(raw_inline) if isinstance(raw_inline, (list, tuple)) else []
    )
    _inject_unresolvable_removals(fields, combined_unresolvable)
    cleaned["fields"] = fields
    for name in _WRITER_OWNED_FIELDS:
        cleaned.pop(name, None)
    return cleaned


def _strip_owned_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            name: _strip_owned_value(item)
            for name, item in value.items()
            if name not in _WRITER_OWNED_FIELDS
        }
    if isinstance(value, list):
        return [_strip_owned_value(item) for item in value]
    return value


def _strip_writer_owned_patch(patch: dict[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {"keep_unchanged": bool(patch.get("keep_unchanged", True))}
    for key in ("add", "remove", "update"):
        rows = patch.get(key)
        if not isinstance(rows, list):
            continue
        cleaned[key] = [_strip_owned_value(row) for row in rows if isinstance(row, dict)]
    return cleaned


def _canonical_remove_descriptor(raw: Any) -> dict[str, Any] | None:
    """Convert an unresolvable-link entry into a canonical AR stands_on_patch target descriptor."""

    if isinstance(raw, str):
        token = raw.strip()
        if not token:
            return None
        if token.startswith(_RECORD_PREFIXES):
            return {"kind": "record", "id": token}
        return {"kind": "file", "path": token}
    if not isinstance(raw, dict):
        return None
    source = raw["target"] if isinstance(raw.get("target"), dict) else raw
    stripped = _strip_owned_value(source)
    return _normalize_descriptor_dict(stripped)


def _normalize_descriptor_dict(stripped: dict[str, Any]) -> dict[str, Any] | None:
    kind = str(stripped.get("kind") or "").strip().lower()
    if kind == "record" and str(stripped.get("id") or "").strip():
        return {"kind": "record", "id": str(stripped["id"]).strip()}
    if kind == "anchor" and isinstance(stripped.get("anchor"), dict):
        out: dict[str, Any] = {"kind": "anchor", "anchor": dict(stripped["anchor"])}
        if stripped.get("heading"):
            out["heading"] = str(stripped["heading"])
        return out
    if kind == "file" and str(stripped.get("path") or "").strip():
        out = {"kind": "file", "path": str(stripped["path"]).strip()}
        if stripped.get("heading"):
            out["heading"] = str(stripped["heading"])
        return out
    return _infer_descriptor_without_kind(stripped)


def _infer_descriptor_without_kind(stripped: dict[str, Any]) -> dict[str, Any] | None:
    if isinstance(stripped.get("anchor"), dict):
        return {"kind": "anchor", "anchor": dict(stripped["anchor"])}
    if str(stripped.get("path") or "").strip():
        out: dict[str, Any] = {"kind": "file", "path": str(stripped["path"]).strip()}
        if stripped.get("heading"):
            out["heading"] = str(stripped["heading"])
        return out
    if str(stripped.get("id") or "").strip():
        return {"kind": "record", "id": str(stripped["id"]).strip()}
    return None


def _descriptor_identity(row: dict[str, Any]) -> tuple[Any, ...]:
    kind = str(row.get("kind") or "")
    if kind == "record":
        return ("record", str(row.get("id") or ""))
    if kind == "anchor":
        anc = row.get("anchor") if isinstance(row.get("anchor"), dict) else {}
        return (
            "anchor",
            str(anc.get("path") or ""),
            str(anc.get("locator") or ""),
            str(row.get("heading") or ""),
        )
    return ("file", str(row.get("path") or ""), str(row.get("heading") or ""))


def _inject_unresolvable_removals(fields: dict[str, Any], unresolvable: list[Any]) -> None:
    descriptors = [
        desc for item in unresolvable if (desc := _canonical_remove_descriptor(item)) is not None
    ]
    if not descriptors:
        return
    patch = fields.get("stands_on_patch")
    if not isinstance(patch, dict):
        patch = {"keep_unchanged": True, "remove": []}
        fields["stands_on_patch"] = patch
    raw_removals = patch.get("remove")
    removals = (
        [row for row in raw_removals if isinstance(row, dict)]
        if isinstance(raw_removals, (list, tuple))
        else []
    )
    seen = {_descriptor_identity(row) for row in removals}
    for desc in descriptors:
        ident = _descriptor_identity(desc)
        if ident not in seen:
            removals.append(desc)
            seen.add(ident)
    patch["remove"] = removals


__all__ = [
    "Phase3Result",
    "collect_dependent_targets",
    "run_phase3",
    "sanitize_dependent_record",
]
