"""Pure zero-I/O Stage 2B dependent removal policy and canonical synthesis (0 re)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from .. import draft as _d

__all__ = [
    "DependentAction",
    "DependentActionDecision",
    "DependentActionObs",
    "DependentRemovalBounds",
    "DocumentState",
    "RequiredDisposition",
    "canonical_dependent_removal",
    "check_forbidden_record_removes",
    "decide_dependent_action",
    "deferral_record_allows_lift",
    "dependent_action_error_message",
    "draft_touches_dependent_or_remove",
    "has_spoofed_remove",
    "is_canonical_dependent_removal",
    "item_action_obs",
    "item_document_state",
    "merge_obligation_deferrals",
    "normalize_dependent_subject",
    "validate_blocking_deferral_reply",
    "validate_outgoing_draft_dependent_removals",
]

_CANONICAL_REMOVAL_KEYS: Final[frozenset[str]] = frozenset(
    {"id", "key", "kind", "remove", "fields"}
)


class DocumentState(StrEnum):
    """Closed five-state classification of a dependent record's tracked document."""

    LIVE = "live"
    EDITED = "edited"
    RENAMED = "renamed"
    DELETED = "deleted"
    UNKNOWN = "unknown"


class DependentAction(StrEnum):
    """Closed four-action Stage 2B vocabulary for dependent documents."""

    CONFIRM = "confirm"
    SKIP_DEFERRED_UNEDITED = "skip_deferred_unedited"
    RETIRE = "retire"
    REDEFER = "redefer"


class RequiredDisposition(StrEnum):
    """Closed required history_row disposition class returned by the policy table."""

    NONE = "none"
    CHANGED = "changed"
    CHANGED_OR_NO_IMPACT = "changed_or_no_impact"
    RETIRED = "retired"
    DEFERRED_OR_RE_DEFERRED = "deferred_or_re_deferred"


@dataclass(frozen=True, slots=True)
class DependentActionObs:
    """Pure finite input tuple (5 x 2 x 2 x 4 = 80 states) for ``decide_dependent_action``."""

    document_state: DocumentState
    deferred: bool
    stale: bool
    action: DependentAction


@dataclass(frozen=True, slots=True)
class DependentActionDecision:
    """Total policy verdict binding validation, removal emission, and confirmation rules."""

    valid: bool
    emit_remove: bool
    inject_confirmed: bool
    require_record_null: bool
    require_record_present: bool
    required_disposition: RequiredDisposition
    reason_code: str = ""


@dataclass(frozen=True, slots=True)
class DependentRemovalBounds:
    """Authorized deleted ``DPD-*`` IDs and already-removed candidate IDs for Stage 3 repair."""

    authorized: frozenset[str] = frozenset()
    already_removed: frozenset[str] = frozenset()


def _deny(reason_code: str) -> DependentActionDecision:
    return DependentActionDecision(
        False, False, False, False, False, RequiredDisposition.NONE, reason_code
    )


def _decide_non_deleted(obs: DependentActionObs) -> DependentActionDecision:
    st, act = obs.document_state, obs.action
    if act is DependentAction.RETIRE:
        return _deny("retire_requires_deleted_document")
    if act is DependentAction.SKIP_DEFERRED_UNEDITED:
        return (
            DependentActionDecision(True, False, False, True, False, RequiredDisposition.NONE)
            if st is DocumentState.LIVE and obs.deferred
            else _deny("invalid_skip_deferred")
        )
    if act is DependentAction.REDEFER:
        if st is DocumentState.LIVE:
            return DependentActionDecision(
                True, False, False, False, False, RequiredDisposition.DEFERRED_OR_RE_DEFERRED
            )
        code = (
            "redefer_forbidden_on_edited_document"
            if st in (DocumentState.EDITED, DocumentState.RENAMED)
            else "redefer_forbidden_on_unknown_document"
        )
        return _deny(code)
    needs_rec = st is not DocumentState.LIVE or (obs.stale and not obs.deferred)
    req = RequiredDisposition.CHANGED if needs_rec else RequiredDisposition.CHANGED_OR_NO_IMPACT
    return DependentActionDecision(True, False, True, False, needs_rec, req)


def decide_dependent_action(obs: DependentActionObs) -> DependentActionDecision:
    """Total finite decision table over ``(document_state, deferred, stale, action)`` (L118-R2)."""
    if obs.document_state is DocumentState.DELETED:
        if obs.action is DependentAction.RETIRE:
            return DependentActionDecision(
                True, True, False, True, False, RequiredDisposition.RETIRED
            )
        return _deny("deleted_document_requires_retire")
    return _decide_non_deleted(obs)


def dependent_action_error_message(dep_id: str, obs: DependentActionObs, code: str) -> str:
    """Operator-legible Stage 2B refusal message for a denied dependent action."""
    st = obs.document_state.value
    msgs = {
        "deleted_document_requires_retire": (
            f"{dep_id} has document_deleted=true (document_state='deleted'); ONLY action='retire' "
            "with record=null and history_row(disposition='retired', effect='retire') is valid"
        ),
        "retire_requires_deleted_document": (
            f"retire is forbidden for {dep_id} because document_state={st!r} is not 'deleted'; "
            "use confirm (or redefer/skip_deferred_unedited if live & unedited)"
        ),
        "redefer_forbidden_on_edited_document": (
            f"redefer is forbidden for {dep_id} because document_state={st!r} (changed_document "
            "requires action='confirm' with a non-null 'record' and history_row "
            "disposition='changed'+effect)"
        ),
        "redefer_forbidden_on_unknown_document": (
            f"redefer is forbidden for {dep_id} because document_state='unknown'; use confirm"
        ),
    }
    return msgs.get(code, "skip_deferred_unedited forbidden")


def normalize_dependent_subject(raw: str) -> str:
    """Strip an optional ``handoff:`` alias prefix so ``DPD-*`` checks cannot be bypassed."""
    cleaned = raw.strip()
    return cleaned.removeprefix("handoff:") if cleaned.startswith("handoff:") else cleaned


def has_spoofed_remove(rec: Mapping[str, Any]) -> bool:
    """Return True if a model-supplied record carries a 'remove' key at top level or in fields."""
    f = rec.get("fields")
    return "remove" in rec or (isinstance(f, Mapping) and "remove" in f)


def check_forbidden_record_removes(bag: Any, records: Any) -> None:
    """Record a ``spoofed_dependent_remove`` problem for any record carrying a ``remove`` key."""
    for i, rec in enumerate(records):
        if isinstance(rec, Mapping) and has_spoofed_remove(rec):
            bag.add(
                "spoofed_dependent_remove", f"records[{i}] forbids 'remove'", idx=i, sec="records"
            )


def canonical_dependent_removal(dependent_id: str) -> _d.Row:
    """Deterministic canonical removal record for a verified deleted ``DPD-*`` (no confirmed)."""
    return {
        "id": dependent_id,
        "key": dependent_id,
        "kind": "dependent",
        "remove": True,
        "fields": {},
    }


def is_canonical_dependent_removal(rec: Mapping[str, Any], dependent_id: str) -> bool:
    """Return True iff ``rec`` matches the exact canonical removal shape for ``dependent_id``."""
    fields = rec.get("fields")
    return (
        set(rec) <= _CANONICAL_REMOVAL_KEYS
        and _d.sval(rec, "id") == dependent_id
        and _d.sval(rec, "key") == dependent_id
        and _d.sval(rec, "kind") == "dependent"
        and rec.get("remove") is True
        and isinstance(fields, Mapping)
        and len(fields) == 0
    )


def _deferral_ids_from_entry(entry: Mapping[str, Any]) -> list[str]:
    ids = [s for x in (entry.get("deferralIds") or ()) if (s := str(x).strip())]
    if not ids and (single := _d.sval(entry, "deferralId")):
        ids.append(single)
    return list(dict.fromkeys(ids))


def merge_obligation_deferrals(obs: Mapping[str, Any], by_id: dict[str, _d.Row]) -> None:
    """Join blocking due deferrals into Stage 2B candidates; keep warning-only rows non-blocking."""
    defs = _d.as_map(obs.get("deferrals"))
    for entry in _d.as_maps(defs.get("blocking")):
        did = _d.sval(entry, "recordId")
        if not did:
            continue
        b_ids = _deferral_ids_from_entry(entry)
        cur = dict(by_id.get(did, {}))
        if not cur.get("document") and (doc_p := _d.sval(entry, "document")):
            cur["document"] = doc_p
        cur["deferred"], cur["hasBlockingDeferral"] = True, True
        cur["deferralIds"] = list(dict.fromkeys([*(cur.get("deferralIds") or ()), *b_ids]))
        cur["blockingDeferralIds"] = list(
            dict.fromkeys([*(cur.get("blockingDeferralIds") or ()), *b_ids])
        )
        b_list = list(cur.get("blockingDeferrals") or ())
        b_list.append(
            {
                "code": _d.sval(entry, "code"),
                "deferralIds": b_ids,
                "owner": _d.sval(entry, "owner"),
                "condition": dict(_d.as_map(entry.get("condition"))),
                "passage": _d.sval(entry, "passage"),
                "reason": _d.sval(entry, "reason"),
                "message": _d.sval(entry, "message"),
            }
        )
        cur["blockingDeferrals"] = b_list
        by_id[did] = cur
    for entry in _d.as_maps(defs.get("warnings")):
        if (did := _d.sval(entry, "recordId")) in by_id:
            w_ids = _deferral_ids_from_entry(entry)
            cur = dict(by_id[did])
            cur["warningDeferralIds"] = list(
                dict.fromkeys([*(cur.get("warningDeferralIds") or ()), *w_ids])
            )
            by_id[did] = cur


_REDEFER_FORBIDDEN_FIELDS: Final[tuple[str, ...]] = (
    "confirmed",
    "document",
    "stands_on",
    "stands_on_patch",
    "resolveDeferrals",
)


def _deferral_op_target_ids(raw: Any) -> list[str]:
    items = [raw] if isinstance(raw, Mapping) else (raw if isinstance(raw, list) else [])
    return [tid for one in items if isinstance(one, Mapping) and (tid := _d.sval(one, "targetId"))]


def deferral_record_allows_lift(rec: Mapping[str, Any] | None) -> bool:
    """Return True when a dependent deferral-only record carries a ``lift`` operation."""
    return rec is not None and _d.as_map(rec.get("fields")).get("lift") is not None


def validate_blocking_deferral_reply(
    bag: Any,
    item: Mapping[str, Any],
    act: DependentAction,
    rec: Mapping[str, Any] | None,
) -> None:
    """Enforce deferral-only ``redefer`` hygiene and blocking due-deferral target coverage."""
    dep_id = _d.sval(item, "id")
    if act is DependentAction.REDEFER and rec is not None:
        rec_fields = _d.as_map(rec.get("fields"))
        if bad_keys := [k for k in _REDEFER_FORBIDDEN_FIELDS if k in rec_fields]:
            bag.add(
                "redefer_forbids_confirmation_fields",
                f"{dep_id} action='redefer' forbids confirmation fields {bad_keys}; "
                "emit deferral-only fields (defer/redefer/lift)",
                sec="records",
            )
    if not item.get("has_blocking_deferral"):
        return
    b_ids = list(item.get("blocking_deferral_ids") or item.get("deferral_ids") or ())
    if act is DependentAction.SKIP_DEFERRED_UNEDITED:
        bag.add(
            "blocking_deferral_forbids_skip",
            f"{dep_id} has blocking due deferral(s) {b_ids}; skip_deferred_unedited is forbidden "
            "— use action='redefer' with fields.redefer or fields.lift",
        )
    elif act is DependentAction.CONFIRM and item_document_state(item) is DocumentState.LIVE:
        bag.add(
            "blocking_deferral_requires_redefer_or_lift",
            f"{dep_id} has blocking due deferral(s) {b_ids} on an unedited live document; "
            "use action='redefer' with fields.redefer (disposition='re_deferred') or "
            "fields.lift (disposition='deferral_lifted')",
        )
    elif act is DependentAction.REDEFER:
        f = _d.as_map(rec.get("fields")) if rec is not None else {}
        if not any(f.get(k) is not None for k in ("redefer", "lift")):
            bag.add(
                "blocking_deferral_requires_op",
                f"{dep_id} blocking due deferral(s) {b_ids} require record.fields.redefer or "
                "record.fields.lift",
                sec="records",
            )
            return
        targeted = set(_deferral_op_target_ids(f.get("redefer"))) | set(
            _deferral_op_target_ids(f.get("lift"))
        )
        req_blocking = list(item.get("blocking_deferral_ids") or ())
        if req_blocking and (missing := sorted(set(req_blocking) - targeted)):
            bag.add(
                "blocking_deferral_target_mismatch",
                f"{dep_id} blocking due deferral(s) {missing} must be targeted by "
                f"record.fields.redefer or record.fields.lift (targeted={sorted(targeted)})",
                sec="records",
            )


def draft_touches_dependent_or_remove(draft: _d.HandoffDraft) -> bool:
    """Fast-path check: True iff ``draft`` contains any ``remove`` key, dependent, or retire row."""
    for rec in draft.records:
        if (
            has_spoofed_remove(rec)
            or _d.sval(rec, "kind") == "dependent"
            or normalize_dependent_subject(_d.sval(rec, "id") or _d.sval(rec, "key")).startswith(
                "DPD-"
            )
        ):
            return True
    return any(
        normalize_dependent_subject(_d.sval(row, "subject")).startswith("DPD-")
        or _d.sval(row, "effect") == "retire"
        for row in draft.history
    )


def _check_outgoing_record(i: int, rec: _d.Row, auth: frozenset[str]) -> tuple[str | None, str]:
    rid = normalize_dependent_subject(_d.sval(rec, "id") or _d.sval(rec, "key"))
    rk = _d.sval(rec, "kind")
    if has_spoofed_remove(rec):
        if rk != "dependent":
            return (
                f"[unauthorized_record_remove] records[{i}] forbids 'remove' on kind={rk!r}",
                "",
            )
        if rec.get("remove") is not True or rid not in auth:
            return (
                f"[spoofed_dependent_remove] records[{i}] cannot remove {rid!r}: "
                "document is not verified deleted",
                "",
            )
        if not is_canonical_dependent_removal(rec, rid):
            return (
                f"[invalid_dependent_remove_shape] records[{i}] requires canonical "
                f"id={rid!r}, key={rid!r}, remove=true, fields={{}}",
                "",
            )
        return None, rid
    if (rk == "dependent" or rid.startswith("DPD-")) and rid in auth:
        return (
            f"[deleted_dependent_requires_removal] records[{i}] cannot confirm/upsert "
            f"verified-deleted {rid!r}; remove it with remove=true and fields={{}}",
            "",
        )
    return None, ""


def validate_outgoing_draft_dependent_removals(
    draft: _d.HandoffDraft, bounds: DependentRemovalBounds
) -> list[str]:
    """Validate every outgoing draft record and history row against live dependent bounds."""
    errs: list[str] = []
    draft_removed: set[str] = set()
    for i, rec in enumerate(draft.records):
        err, rem_id = _check_outgoing_record(i, rec, bounds.authorized)
        if err:
            errs.append(err)
        elif rem_id:
            draft_removed.add(rem_id)
    eff_removed = bounds.already_removed | draft_removed
    for i, row in enumerate(draft.history):
        norm_s = normalize_dependent_subject(_d.sval(row, "subject"))
        disp, eff = _d.sval(row, "disposition"), _d.sval(row, "effect")
        if not norm_s.startswith("DPD-") or (disp != "retired" and eff != "retire"):
            continue
        if disp != "retired" or eff != "retire":
            errs.append(
                f"[mismatched_retired_dependent_row] history[{i}] ({norm_s}) requires "
                "disposition='retired' and effect='retire'"
            )
        elif norm_s not in bounds.authorized:
            errs.append(
                f"[mismatched_retired_dependent_row] history[{i}] ({norm_s}) document is "
                "not verified deleted"
            )
        elif norm_s not in eff_removed:
            errs.append(
                f"[mismatched_retired_dependent_row] history[{i}] ({norm_s}) lacks matching "
                "canonical removal record or prior removal"
            )
    return errs


def item_document_state(item: Mapping[str, Any]) -> DocumentState:
    """Extract the closed ``DocumentState`` from a Stage 2B dependent work item."""
    raw = item.get("document_state")
    if isinstance(raw, DocumentState):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            return DocumentState(raw.strip())
        except ValueError:
            return DocumentState.UNKNOWN
    if item.get("document_deleted") is True:
        state = DocumentState.DELETED
    elif item.get("document_renamed") is True:
        state = DocumentState.RENAMED
    elif item.get("document_edited") is True:
        state = DocumentState.EDITED
    elif "document_deleted" in item and item.get("document_deleted") is not False:
        state = DocumentState.UNKNOWN
    else:
        state = DocumentState.LIVE
    return state


def item_action_obs(item: Mapping[str, Any], action: DependentAction) -> DependentActionObs:
    """Project a Stage 2B dependent item and parsed action into ``DependentActionObs``."""
    stale = bool(item.get("stale")) or (
        _d.sval(_d.as_map(item.get("facts")), "stalenessState") == "stale"
    )
    return DependentActionObs(item_document_state(item), bool(item.get("deferred")), stale, action)
