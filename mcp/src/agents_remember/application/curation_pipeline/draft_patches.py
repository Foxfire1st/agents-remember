"""Repair patch scope authorization, handle conflict checks, and transactional application (0 re)."""

from __future__ import annotations

import copy
import importlib
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .draft import (
        CallOrigin,
        HandoffDraft,
        PatchScope,
        ProvenanceLedger,
        RepairPatchResult,
    )


def _draft_mod() -> Any:
    return importlib.import_module(".draft", __package__)


def _new_entry_id_authorized(eid: str, scope: PatchScope) -> bool:
    if not eid:
        return False
    if scope.allowed_entry_ids is not None:
        return eid in scope.allowed_entry_ids
    return f"handoff:{eid}" in scope.allowed_history_subjects


def _check_patch_scope(patch: Mapping[str, Any], scope: PatchScope) -> list[str]:
    _d = _draft_mod()
    as_maps, sval = _d.as_maps, _d.sval
    errs: list[str] = []
    ok_entries = scope.allowed_entry_ids or frozenset()
    for key, allowed in (
        ("remove_entry_ids", ok_entries),
        ("remove_record_keys", scope.allowed_record_ids),
        ("remove_history_subjects", scope.allowed_history_subjects),
    ):
        errs.extend(
            f"unauthorized {key}: {val!r}"
            for val in (patch.get(key) or ())
            if isinstance(val, str) and val.strip() not in allowed
        )
    for row in as_maps(patch.get("upsert_entries")):
        if raw_inv := sval(row, "invariant_id") or sval(row, "invariant"):
            val = raw_inv.removeprefix("handoff:")
            if val not in scope.allowed_record_ids and raw_inv not in scope.allowed_record_ids:
                errs.append(f"unauthorized upsert_entries: {val!r}")
        else:
            eid = sval(row, "id")
            if not _new_entry_id_authorized(eid, scope):
                errs.append(f"unauthorized upsert_entries: {eid!r}")
    for key, flds, allowed in (
        ("upsert_records", ("id", "key"), scope.allowed_record_ids),
        ("upsert_history", ("subject",), scope.allowed_history_subjects),
        ("request_fresh_rejudgment_subjects", ("subject",), scope.allowed_rejudgment_subjects),
    ):
        for row in as_maps(patch.get(key)):
            val = next((v for f in flds if (v := sval(row, f))), "")
            if not val or val not in allowed:
                errs.append(f"unauthorized {key}: {val!r}")
    return errs


def _stage_patch(draft: HandoffDraft, patch: Mapping[str, Any]) -> HandoffDraft:
    as_maps = _draft_mod().as_maps
    staged = copy.deepcopy(draft)
    rm_ops = (
        ("remove_entry_ids", staged.remove_entry),
        ("remove_record_keys", staged.remove_record),
        ("remove_history_subjects", staged.remove_history),
    )
    for key, fn in rm_ops:
        for val in patch.get(key) or ():
            if isinstance(val, str):
                fn(val)
    for e in as_maps(patch.get("upsert_entries")):
        staged.upsert_entry(e)
    for r in as_maps(patch.get("upsert_records")):
        staged.upsert_record(r)
    for h in as_maps(patch.get("upsert_history")):
        staged.upsert_history(h, allow_disposition_change=True)
    return staged


def _draft_owner_conflicts(draft: HandoffDraft, patch: Mapping[str, Any]) -> list[str]:
    _d = _draft_mod()
    as_maps, sval = _d.as_maps, _d.sval
    ex_e = {
        k: (sval(e, "invariant_id") or sval(e, "invariant"), sval(e, "title"))
        for e in draft.entries
        if (k := sval(e, "id"))
    }
    ex_r = {
        k: (sval(r, "kind"), sval(r, "id"))
        for r in draft.records
        if (k := sval(r, "key") or sval(r, "id"))
    }
    errs: list[str] = []
    for e in as_maps(patch.get("upsert_entries")):
        if not (eid := sval(e, "id")):
            continue
        inv = sval(e, "invariant_id") or sval(e, "invariant")
        if eid in ex_e and ex_e[eid][0] != inv:
            errs.append(
                f"entry handle conflict on {eid!r}: owned by {ex_e[eid][0] or ex_e[eid][1]!r}"
            )
        elif eid in ex_r:
            errs.append(f"entry handle conflict on {eid!r}: collides with record key")
    for r in as_maps(patch.get("upsert_records")):
        if sval(r, "id") or not (rk := sval(r, "key")):
            continue
        if rk in ex_r and ex_r[rk] != (sval(r, "kind"), ""):
            errs.append(f"record handle conflict on {rk!r}: owned by {ex_r[rk][0]!r}")
        elif rk in ex_e:
            errs.append(f"record handle conflict on {rk!r}: collides with entry id")
    return errs


def _apply_patch_core(
    draft: HandoffDraft,
    patch: Mapping[str, Any],
    provenance: ProvenanceLedger,
    origin: CallOrigin,
    removals: tuple[frozenset[str], frozenset[str], frozenset[str]],
) -> RepairPatchResult:
    _d = _draft_mod()
    rm_keys, rm_entries, rm_hist = removals
    rm_errs = [
        f"unauthorized {k}: {v!r}"
        for k, ok in (
            ("remove_record_keys", rm_keys),
            ("remove_entry_ids", rm_entries),
            ("remove_history_subjects", rm_hist),
        )
        for v in (patch.get(k) or ())
        if isinstance(v, str) and v.strip() not in ok
    ]
    if errs := [*rm_errs, *_draft_owner_conflicts(draft, patch)]:
        return _d.RepairPatchResult(False, schema_errors=errs)
    before, staged = draft.to_strict_dict(), _stage_patch(draft, patch)
    rejudges = [
        r
        for r in _d.as_maps(patch.get("request_fresh_rejudgment_subjects"))
        if _d.sval(r, "subject")
    ]
    base_d = {**_d.extract_dispositions(before), **dict(provenance.baseline_dispositions)}
    cand_d = _d.extract_dispositions(staged.to_strict_dict())
    for subj in sorted(set(base_d) | set(cand_d)):
        old_d, new_d = base_d.get(subj), cand_d.get(subj)
        if old_d and new_d != old_d:
            rec = _d.DispositionFlipRecord(
                origin.phase,
                subj,
                old_d,
                new_d or "<removed>",
                "repair_patch",
                origin.call_id,
                origin.prompt_sha256,
            )
            provenance.record_flip(rec)
        if new_d is None:
            provenance.baseline_dispositions.pop(subj, None)
        else:
            provenance.baseline_dispositions[subj] = new_d
    draft.replace_from(staged)
    for kind, key_name in (
        ("entry", "remove_entry_ids"),
        ("record", "remove_record_keys"),
        ("history", "remove_history_subjects"),
    ):
        for val in patch.get(key_name) or ():
            if isinstance(val, str) and (cleaned := val.strip()):
                provenance.remove(kind, cleaned)
    es, rs, hs = (
        patch.get("upsert_entries"),
        patch.get("upsert_records"),
        patch.get("upsert_history"),
    )
    _d._record_origins(provenance, es, rs, hs, origin)
    return _d.RepairPatchResult(True, requested_rejudgments=rejudges)


def apply_scoped_repair_patch(
    draft: HandoffDraft,
    patch: Mapping[str, Any],
    provenance: ProvenanceLedger,
    origin: CallOrigin,
    scope: PatchScope,
) -> RepairPatchResult:
    if serrs := _check_patch_scope(patch, scope):
        return _draft_mod().RepairPatchResult(False, schema_errors=serrs)
    rm_k = scope.allowed_record_ids if scope.allow_removals else frozenset()
    rm_e = (scope.allowed_entry_ids or frozenset()) if scope.allow_removals else frozenset()
    rm_h = (
        scope.allowed_remove_history_subjects & scope.allowed_history_subjects
        if scope.allowed_remove_history_subjects is not None
        else (
            scope.allowed_history_subjects
            if scope.allow_removals
            else frozenset(s for s in scope.allowed_history_subjects if not s.startswith("INV-"))
        )
    )
    return _apply_patch_core(draft, patch, provenance, origin, (rm_k, rm_e, rm_h))


def apply_repair_patch(
    draft: HandoffDraft,
    patch: Mapping[str, Any],
    provenance: ProvenanceLedger,
    origin: CallOrigin,
    *,
    allowed_remove_history_subjects: frozenset[str] = frozenset(),
) -> RepairPatchResult:
    return _apply_patch_core(
        draft,
        patch,
        provenance,
        origin,
        (frozenset(), frozenset(), allowed_remove_history_subjects),
    )
