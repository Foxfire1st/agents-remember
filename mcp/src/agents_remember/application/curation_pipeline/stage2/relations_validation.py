"""Stage 2B validation helpers for families, membership, dependents, and generic worklist items."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from agents_remember.application.knowledge_writer.handoff import read_locator
from agents_remember.application.knowledge_writer.stands_on_patch import (
    PatchTarget,
    parse_patch_target,
)
from agents_remember.models.knowledge.effect import ADMITTED_EFFECT_LABELS
from agents_remember.models.knowledge_files.history import (
    DEFERRAL_RECORD_DISPOSITIONS,
    MEMBERSHIP_DISPOSITIONS,
    PLANNED_DISPOSITIONS,
    RECONSIDER_DISPOSITIONS,
    RECORD_DISPOSITIONS,
    RECORD_ROW_PREFIXES,
    PlannedRef,
)

from ..alignments import HANDOFF_RECORD_KEYS, HANDOFF_ROW_KEYS, validate_history_because
from ..prompts import (
    LEAF_FAMILY_DISPOSITIONS,
    STANDS_ON_LINK_SHAPES_NOTE,
    compact_json,
    refusal_with_got,
)

_VALID_FAMILY_ROW_DISPS = frozenset(LEAF_FAMILY_DISPOSITIONS)
_VALID_MEMBERSHIP_DISPS = frozenset(MEMBERSHIP_DISPOSITIONS)
_VALID_RECONSIDER_DISPS = frozenset(RECONSIDER_DISPOSITIONS)
_VALID_RECORD_DISPOSITIONS = frozenset(RECORD_DISPOSITIONS)
_DEFERRAL_RECORD_DISPOSITIONS = frozenset(DEFERRAL_RECORD_DISPOSITIONS)
_VALID_PLANNED_DISPOSITIONS = frozenset(PLANNED_DISPOSITIONS)
_RECORD_ROW_ID_PREFIXES = tuple(f"{p}-" for p in RECORD_ROW_PREFIXES)
_VALID_FAMILY_EFFECTS = frozenset(ADMITTED_EFFECT_LABELS)
_VALID_DEP_ACTIONS = frozenset({"confirm", "skip_deferred_unedited", "retire", "redefer"})
_VALID_PLANNED_REF_KEYS = frozenset(PlannedRef.model_fields)
_MEMBERSHIP_FORBIDDEN_KEYS = ("covers", "examined", "effect", "because", "ref", "deferralIds")
_RECORD_DISALLOWED_ROW_KEYS = HANDOFF_ROW_KEYS - HANDOFF_RECORD_KEYS


def _is_membership_item_id(tid: str) -> bool:
    return tid.startswith(("handoff:", "INV-"))


def _canonical_family_subject(item_id: str, disp: str) -> str:
    tid = item_id.strip()
    if disp == "no_family":
        if tid.startswith("membership:handoff:"):
            return tid.removeprefix("membership:")
        if tid.startswith("INV-"):
            return f"membership:{tid}"
    return tid


def _has_family_member_assignment(records: Any, tid: str) -> bool:
    return any(
        isinstance(r, Mapping)
        and str(r.get("kind") or "").lower() == "family"
        and isinstance(r.get("fields"), Mapping)
        and tid in (r["fields"].get("members") or ())
        for r in (records or ())
    )


def _validate_assigned_membership(tid: str, ans: Mapping[str, Any]) -> str | None:
    if ans.get("history_row") is not None:
        return (
            f"assigned entry {tid!r} must emit NO membership history_row (set "
            "history_row: null; only add tid to target FAM-*.fields.members in records[])"
        )
    if not _has_family_member_assignment(ans.get("records"), tid):
        return (
            f"assigned entry {tid!r} requires a family record in records[] adding {tid!r} "
            "to fields.members"
        )
    if any(
        isinstance(r, Mapping)
        and str(r.get("kind") or "").lower() == "family"
        and isinstance(r.get("fields"), Mapping)
        and bool(str(r["fields"].get("guarantee") or "").strip())
        for r in (ans.get("records") or ())
    ):
        return (
            f"assigned entry {tid!r} must only append {tid!r} to FAM-*.fields.members; "
            "put any fields.guarantee rewrite on the FAM-* item itself with "
            "disposition='changed' (MIK-R06 rule 3)"
        )
    return None


def _validate_membership_reply(tid: str, disp: str, ans: Mapping[str, Any]) -> str | None:
    if disp == "assigned":
        return _validate_assigned_membership(tid, ans)
    if disp not in _VALID_MEMBERSHIP_DISPS:
        return (
            f"new entry membership {tid!r} requires 'assigned' or one of "
            f"{list(MEMBERSHIP_DISPOSITIONS)}, got {disp!r}"
        )
    raw_row = ans.get("history_row")
    if not isinstance(raw_row, Mapping):
        return f"membership {tid!r} disposition={disp!r} requires object history_row"
    bad = [k for k in _MEMBERSHIP_FORBIDDEN_KEYS if raw_row.get(k)]
    if bad:
        return (
            f"membership row {tid!r} carries forbidden key(s) {bad}; emit only subject, "
            "disposition, considered, reason"
        )
    return _validate_family_history_row(tid, disp, raw_row)


def _extract_inv_member_ids(raw_members: Any) -> list[str]:
    ids: list[str] = []
    if not isinstance(raw_members, (list, tuple)):
        return ids
    for entry in raw_members:
        mid = str(entry.get("id") if isinstance(entry, Mapping) else entry or "").strip()
        if mid.startswith("INV-") and mid not in ids:
            ids.append(mid)
    return ids


def _stored_family_member_ids(fam_meta: Any) -> list[str]:
    if not isinstance(fam_meta, Mapping):
        return []
    ids = _extract_inv_member_ids(fam_meta.get("members"))
    facts = fam_meta.get("facts")
    if isinstance(facts, Mapping):
        for mid in _extract_inv_member_ids(facts.get("members")):
            if mid not in ids:
                ids.append(mid)
    return ids


def _validate_family_examined(
    tid: str, raw_row: Mapping[str, Any], required_members: Sequence[str]
) -> str | None:
    examined = raw_row.get("examined")
    if required_members and (not isinstance(examined, list) or not examined):
        return (
            f"family {tid!r} history_row requires 'examined' listing all stored INV-* members "
            f"{list(required_members)}"
        )
    if any(not str(m).strip().startswith("INV-") for m in (examined or ())):
        return (
            f"family {tid!r} history_row.examined must list stored INV-* IDs ONLY (never handoff:*)"
        )
    if required_members:
        seen = {str(m).strip() for m in (examined or ())}
        missing = [m for m in required_members if m not in seen]
        if missing:
            return (
                f"family {tid!r} history_row.examined omits stored member(s) {missing}; "
                f"include every stored INV-* member ({list(required_members)})"
            )
    return None


def _validate_family_history_row(
    tid: str, disp: str, raw_row: Any, *, required_members: Sequence[str] = ()
) -> str | None:
    if not isinstance(raw_row, Mapping):
        return f"family reply for {tid!r} has non-object history_row"
    row_disp = str(raw_row.get("disposition") or disp).strip().lower()
    if row_disp != disp:
        return f"family history_row disposition {row_disp!r} disagrees with {disp!r}"
    if not _is_membership_item_id(tid) and (
        err := _validate_family_examined(tid, raw_row, required_members)
    ):
        return err
    expected_subj = _canonical_family_subject(tid, row_disp)
    row_subj = str(raw_row.get("subject") or "").strip()
    allowed_subjs = {expected_subj, tid}
    if _is_membership_item_id(tid):
        allowed_subjs.add(f"membership:{tid}")
    if row_subj and row_subj not in allowed_subjs:
        return (
            f"family history_row subject {row_subj!r} does not match item subject {expected_subj!r}"
        )
    if raw_row.get("because"):
        return refusal_with_got(
            f"family history_row for {tid!r} carries no 'because' (put prose in 'reason')",
            field="because",
            value=raw_row.get("because"),
        )
    return None


def _family_effect(ans: Mapping[str, Any], raw_row: Any) -> str:
    if isinstance(raw_row, Mapping) and str(raw_row.get("effect") or "").strip():
        return str(raw_row["effect"]).strip()
    return str(ans.get("effect") or "").strip()


def _family_record_changes_guarantee(records: Any, tid: str) -> bool:
    return any(
        isinstance(r, Mapping)
        and str(r.get("id") or "").strip() == tid
        and isinstance(r.get("fields"), Mapping)
        and bool(str(r["fields"].get("guarantee") or "").strip())
        for r in (records or ())
    )


def _validate_family_reply(item: Mapping[str, Any], ans: Mapping[str, Any]) -> str | None:
    tid = str(item.get("id") or "").strip()
    if not tid:
        return "family item has blank id/subject"
    disp = str(ans.get("disposition") or "").strip().lower()
    if _is_membership_item_id(tid):
        return _validate_membership_reply(tid, disp, ans)
    if disp not in _VALID_FAMILY_ROW_DISPS:
        return f"invalid family disposition {disp!r}; expected one of {sorted(_VALID_FAMILY_ROW_DISPS)}"
    if disp == "assigned" and _family_record_changes_guarantee(ans.get("records"), tid):
        return (
            f"family {tid!r} updates fields.guarantee in records[], so disposition must be "
            f"'changed' with an admitted 'effect' in {sorted(_VALID_FAMILY_EFFECTS)} "
            "(MIK-R06 rule 3), not 'assigned'"
        )
    raw_row = ans.get("history_row")
    if not isinstance(raw_row, Mapping):
        return f"family {tid!r} requires a non-null object history_row"
    errors: list[str] = []
    if disp == "changed" and _family_effect(ans, raw_row) not in _VALID_FAMILY_EFFECTS:
        errors.append(
            f"family {tid!r} disposition='changed' requires valid effect in "
            f"{sorted(_VALID_FAMILY_EFFECTS)}"
        )
    required_members = _stored_family_member_ids(item.get("family"))
    if err := _validate_family_history_row(tid, disp, raw_row, required_members=required_members):
        errors.append(err)
    return "; ".join(errors) if errors else None


def _can_skip_deferred_unedited(target: Mapping[str, Any], edited: bool) -> bool:
    """Single source of truth for whether a dependent may skip without record/history_row."""
    return bool(target.get("deferred")) and not edited and not target.get("blockingChangedDocument")


def _validate_dependent_action_disposition(
    action: str, disp: str, dep_id: str, *, has_record_edit: bool
) -> str | None:
    if action == "confirm" and has_record_edit and disp != "changed":
        return (
            f"dependent {dep_id!r} action='confirm' emits a record update (bumping revision), "
            f"so history_row.disposition must be 'changed' with an admitted 'effect' in "
            f"{list(ADMITTED_EFFECT_LABELS)} (got disposition={disp!r}; MIK-R53 rule 8)"
        )
    if action == "retire" and disp != "retired":
        return (
            f"dependent {dep_id!r} action='retire' requires disposition='retired' and "
            f"effect='retire' (got disposition={disp!r})"
        )
    if action == "redefer" and disp not in _DEFERRAL_RECORD_DISPOSITIONS:
        return (
            f"dependent {dep_id!r} action='redefer' requires a deferral disposition in "
            f"{list(DEFERRAL_RECORD_DISPOSITIONS)} without 'effect' (got disposition={disp!r})"
        )
    return None


def _validate_record_row_effect(
    hist: Mapping[str, Any], action: str, dep_id: str, *, has_record_edit: bool = True
) -> str | None:
    disp = (
        str(hist.get("disposition") or ("changed" if action == "confirm" else "")).strip().lower()
    )
    if disp not in _VALID_RECORD_DISPOSITIONS:
        return f"dependent {dep_id!r} invalid disposition {disp!r}; expected {list(RECORD_DISPOSITIONS)}"
    if action_err := _validate_dependent_action_disposition(
        action, disp, dep_id, has_record_edit=has_record_edit
    ):
        return action_err
    raw_eff = hist.get("effect")
    eff = str(raw_eff or "").strip().lower()
    if disp == "changed" and eff not in _VALID_FAMILY_EFFECTS:
        return (
            f"dependent {dep_id!r} with disposition='changed' requires 'effect' in "
            f"{list(ADMITTED_EFFECT_LABELS)}"
        )
    if disp == "retired" and eff != "retire":
        return f"dependent {dep_id!r} with disposition='retired' requires effect='retire'"
    if (disp == "no_impact" or disp in _DEFERRAL_RECORD_DISPOSITIONS) and raw_eff is not None:
        return f"dependent {dep_id!r} with disposition={disp!r} must omit 'effect'"
    return None


def _target_path_hint(target: PatchTarget) -> str:
    desc = target.descriptor
    if desc.get("kind") == "file":
        return str(desc.get("path") or "")
    if desc.get("kind") == "anchor" and isinstance(desc.get("anchor"), Mapping):
        return str(desc["anchor"].get("path") or "")
    return str(desc.get("id") or "")


def _parse_existing_index(
    descriptors: Any,
) -> tuple[dict[tuple[Any, ...], PatchTarget], dict[str, list[dict[str, Any]]]]:
    by_key: dict[tuple[Any, ...], PatchTarget] = {}
    by_path: dict[str, list[dict[str, Any]]] = {}
    for raw in descriptors or ():
        parsed, err = parse_patch_target(raw, read_locator)
        if err is None and parsed is not None:
            by_key[parsed.exact_key] = parsed
            by_path.setdefault(_target_path_hint(parsed), []).append(parsed.descriptor)
    return by_key, by_path


def _format_patch_target_error(dep_id: str, slot: str, err: str | None, raw: Any) -> str:
    return (
        f"dependent {dep_id!r} {slot} invalid: {err} "
        f"(got={compact_json(raw)}) — {STANDS_ON_LINK_SHAPES_NOTE.strip()}"
    )


def _validate_patch_removals(
    raw_items: Any,
    existing: Mapping[tuple[Any, ...], PatchTarget],
    by_path: Mapping[str, list[dict[str, Any]]],
    dep_id: str,
) -> tuple[set[tuple[Any, ...]], list[str]]:
    removed: set[tuple[Any, ...]] = set()
    errors: list[str] = []
    for idx, raw in enumerate(raw_items or (), start=1):
        parsed, err = parse_patch_target(raw, read_locator)
        if err is not None or parsed is None:
            errors.append(
                _format_patch_target_error(dep_id, f"stands_on_patch.remove[{idx}]", err, raw)
            )
            continue
        if parsed.exact_key not in existing:
            same = by_path.get(_target_path_hint(parsed), [])
            hint = f"; stored link(s) on same path: {same}" if same else ""
            errors.append(
                f"dependent {dep_id!r} stands_on_patch.remove[{idx}] ({parsed.label}) matches "
                f"no entry in existing_stands_on{hint}"
            )
            continue
        removed.add(parsed.exact_key)
    return removed, errors


def _validate_patch_updates(
    raw_items: Any,
    existing: Mapping[tuple[Any, ...], PatchTarget],
    dep_id: str,
) -> tuple[set[tuple[Any, ...]], list[str]]:
    updated_old: set[tuple[Any, ...]] = set()
    errors: list[str] = []
    for idx, entry in enumerate(raw_items or (), start=1):
        if not isinstance(entry, Mapping):
            errors.append(f"dependent {dep_id!r} stands_on_patch.update[{idx}] must be object")
            continue
        old_raw, new_raw = entry.get("old"), entry.get("new")
        old_t, old_err = parse_patch_target(old_raw, read_locator)
        if old_err is not None or old_t is None:
            errors.append(
                _format_patch_target_error(
                    dep_id, f"stands_on_patch.update[{idx}].old", old_err, old_raw
                )
            )
        elif old_t.exact_key not in existing:
            errors.append(
                f"dependent {dep_id!r} update[{idx}].old ({old_t.label}) not in existing_stands_on"
            )
        else:
            updated_old.add(old_t.exact_key)
        new_t, new_err = parse_patch_target(new_raw, read_locator)
        if new_err is not None or new_t is None:
            errors.append(
                _format_patch_target_error(
                    dep_id, f"stands_on_patch.update[{idx}].new", new_err, new_raw
                )
            )
    return updated_old, errors


def _validate_stands_on_patch(
    rec: Mapping[str, Any], existing_descriptors: Any, dep_id: str
) -> str | None:
    fields = rec.get("fields")
    if not isinstance(fields, Mapping) or not isinstance(fields.get("stands_on_patch"), Mapping):
        return None
    patch = fields["stands_on_patch"]
    existing, by_path = _parse_existing_index(existing_descriptors or ())
    removed, rem_errs = _validate_patch_removals(patch.get("remove"), existing, by_path, dep_id)
    updated_old, upd_errs = _validate_patch_updates(patch.get("update"), existing, dep_id)
    errors = [*rem_errs, *upd_errs]
    kept = set(existing) - removed - updated_old
    for idx, raw in enumerate(patch.get("add") or (), start=1):
        parsed, err = parse_patch_target(raw, read_locator)
        if err is not None or parsed is None:
            errors.append(
                _format_patch_target_error(dep_id, f"stands_on_patch.add[{idx}]", err, raw)
            )
        elif parsed.exact_key in kept:
            errors.append(
                f"dependent {dep_id!r} stands_on_patch.add[{idx}] ({parsed.label}) already "
                "exists in existing_stands_on; omit it from add"
            )
    return "; ".join(errors) if errors else None


def _validate_dependent_reply(
    by_id: Mapping[str, dict[str, Any]], item: Mapping[str, Any], ans: Mapping[str, Any]
) -> str | None:
    action = str(ans.get("action") or "").strip()
    if action not in _VALID_DEP_ACTIONS:
        return f"invalid dependent action {action!r}; expected one of {sorted(_VALID_DEP_ACTIONS)}"
    target = by_id[str(item["id"])]
    can_skip = _can_skip_deferred_unedited(target, bool(item.get("document_edited")))
    if action == "skip_deferred_unedited":
        return None if can_skip else f"dependent {item['id']!r} cannot use skip_deferred_unedited"
    if can_skip and action == "confirm":
        return None
    if not isinstance(ans.get("record"), dict) or not isinstance(ans.get("history_row"), dict):
        return f"dependent {item['id']!r} action {action!r} requires record and history_row"
    errors: list[str] = []
    if err := _validate_record_row_effect(
        ans["history_row"], action, str(item["id"]), has_record_edit=True
    ):
        errors.append(err)
    if err := _validate_stands_on_patch(
        ans["record"], item.get("existing_stands_on"), str(item["id"])
    ):
        errors.append(err)
    if err := validate_history_because(ans["history_row"], str(item["id"])):
        errors.append(err)
    return "; ".join(errors) if errors else None


def _check_record_disallowed_keys(records: Any) -> str | None:
    for rec in records or ():
        if isinstance(rec, Mapping):
            bad = sorted(k for k in rec if k in _RECORD_DISALLOWED_ROW_KEYS)
            if bad:
                return f"record carries history-only key(s) {bad}; move them to history_rows"
    return None


def _canonical_generic_subject(subj: str, allowed_subj: str) -> tuple[str | None, bool]:
    """Return ``(canonical_subject, was_prefixed_variant)`` or ``(None, False)`` if unrelated."""
    if not allowed_subj:
        return subj, False
    if not subj or subj == allowed_subj:
        return allowed_subj, False
    if subj.endswith(f":{allowed_subj}"):
        return allowed_subj, True
    return None, False


def _validate_generic_record_row(row: Mapping[str, Any], subj: str) -> str | None:
    disp = str(row.get("disposition") or "").strip().lower()
    if disp not in _VALID_RECORD_DISPOSITIONS:
        return f"record row {subj!r} invalid disposition {disp!r}; expected {list(RECORD_DISPOSITIONS)}"
    raw_eff = row.get("effect")
    eff = str(raw_eff or "").strip().lower()
    if disp in _DEFERRAL_RECORD_DISPOSITIONS and not subj.startswith("DPD-"):
        return f"record row {subj!r} disposition {disp!r} applies only to DPD-* records"
    if disp == "changed" and eff not in _VALID_FAMILY_EFFECTS:
        return f"record row {subj!r} disposition='changed' requires 'effect' in {list(ADMITTED_EFFECT_LABELS)}"
    if disp == "retired" and eff != "retire":
        return f"record row {subj!r} disposition='retired' requires effect='retire'"
    if (disp == "no_impact" or disp in _DEFERRAL_RECORD_DISPOSITIONS) and raw_eff is not None:
        return f"record row {subj!r} disposition={disp!r} must omit 'effect'"
    return validate_history_because(row, subj)


def _validate_reconsider_row(row: Mapping[str, Any], canon: str) -> str | None:
    disp = str(row.get("disposition") or "").strip().lower()
    errors: list[str] = []
    if disp not in _VALID_RECONSIDER_DISPS:
        errors.append(
            f"reconsider:* row {canon!r} requires disposition in "
            f"{list(RECONSIDER_DISPOSITIONS)}, got {disp!r}"
        )
    if row.get("ref") is not None:
        errors.append(f"reconsider:* row {canon!r} must omit 'ref' (reconsider rows carry no ref)")
    if row.get("covers"):
        errors.append(f"reconsider:* row {canon!r} must omit 'covers'")
    return "; ".join(errors) if errors else None


def _validate_planned_row(row: Mapping[str, Any], canon: str) -> str | None:
    disp = str(row.get("disposition") or "").strip().lower()
    errors: list[str] = []
    if disp not in _VALID_PLANNED_DISPOSITIONS:
        errors.append(
            f"planned:* row {canon!r} requires disposition in "
            f"{list(PLANNED_DISPOSITIONS)}, got {disp!r}"
        )
    raw_ref = row.get("ref")
    if raw_ref is not None and not isinstance(raw_ref, Mapping):
        errors.append(
            f"row {canon!r} 'ref' must be a single-key JSON object with one of "
            f"{sorted(_VALID_PLANNED_REF_KEYS)} (e.g. {{'invariant': 'INV-...'}}), never a bare string"
        )
    return "; ".join(errors) if errors else None


def _validate_generic_row(row: Mapping[str, Any], allowed_subj: str) -> str | None:
    subj = str(row.get("subject") or "").strip()
    canon, _ = _canonical_generic_subject(subj, allowed_subj)
    if canon is None:
        return (
            f"generic reply for {allowed_subj!r} emitted unrelated history_row.subject {subj!r}; "
            f"MUST set subject={allowed_subj!r} verbatim (copied from item.subject with NO prefix)"
        )
    if canon.startswith("reconsider:"):
        return _validate_reconsider_row(row, canon)
    if canon.startswith("planned:"):
        return _validate_planned_row(row, canon)
    if canon.startswith(_RECORD_ROW_ID_PREFIXES):
        return _validate_generic_record_row(row, canon)
    raw_ref = row.get("ref")
    if raw_ref is not None and not isinstance(raw_ref, Mapping):
        return (
            f"row {canon!r} 'ref' must be a single-key JSON object with one of "
            f"{sorted(_VALID_PLANNED_REF_KEYS)} (e.g. {{'invariant': 'INV-...'}}), never a bare string"
        )
    return None


def _validate_generic_reply(item: Mapping[str, Any], ans: Mapping[str, Any]) -> str | None:
    raw_val = item.get("item")
    raw_item: Mapping[str, Any] = raw_val if isinstance(raw_val, Mapping) else {}
    allowed_subj = str(raw_item.get("subject") or "").strip()
    rows = [r for r in (ans.get("history_rows") or ()) if isinstance(r, dict)]
    if allowed_subj.startswith("reconsider:") and not rows:
        return (
            f"reconsider:* item {allowed_subj!r} requires a non-empty history_rows entry with "
            f"disposition in {list(RECONSIDER_DISPOSITIONS)}"
        )
    errors = [err for row in rows if (err := _validate_generic_row(row, allowed_subj))]
    if err := _check_record_disallowed_keys(ans.get("records")):
        errors.append(err)
    return "; ".join(errors) if errors else None
