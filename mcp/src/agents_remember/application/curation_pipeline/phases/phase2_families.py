"""Phase 2c (families & membership), 2d (generic worklist items), and 2e (residual closure)."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from agents_remember.models.knowledge.effect import ADMITTED_EFFECT_LABELS

from ..model_calls import CallRecord, ModelCallSpec
from ..phases.context import PhaseRun
from ..phases.phase2_support import CallOrigin, EmittedBatch, load_stored_record, register_emitted
from ..prompt_requests import Phase2eResidualPromptRequest
from ..prompts import (
    build_phase2c_family_prompt,
    build_phase2c_membership_prompt,
    build_phase2d_generic_prompt,
    build_phase2e_residual_closure_prompt,
)

_VALID_EFFECTS = frozenset(ADMITTED_EFFECT_LABELS)
_PHASE2_OWNED_KINDS = frozenset(
    {
        "onboarding_trace",
        "unexplained_hunk",
        "unexplained_file",
        "touched_invariant",
        "stale_invariant",
        "reached_family",
        "family_route_condition",
        "route_condition",
        "unassigned_invariant",
    }
)


def run_phase2c(run: PhaseRun, bundle: dict[str, Any], catalogs: Any, result: Any) -> None:
    """Reconcile every reached family and assign new Phase 2a invariants."""

    families = reached_families(bundle, result)
    result.reached_families = families
    route_conditions = route_condition_items(bundle)
    for family_id in sorted(families):
        record = dict(catalogs.families.get(family_id) or {"id": family_id})
        members = [str(member) for member in record.get("members") or ()]
        prompt = build_phase2c_family_prompt(
            family_id=family_id,
            family_record=record,
            member_outcomes=[
                {"invariant_id": member, **(result.invariant_outcomes.get(member) or {})}
                for member in members
            ],
            route_condition_items=route_conditions,
            new_invariants_from_2a=result.new_invariants_from_2a,
        )
        call = run.llm.call_json(
            ModelCallSpec(
                phase="phase2c_families",
                slice_label=family_id,
                system_prompt=run.p0.static_system_prompt,
                user_prompt=prompt,
            )
        )
        _merge_family(call, family_id, members, run, result)
    _run_phase2c_membership(run, bundle, catalogs, result)


def reached_families(bundle: dict[str, Any], result: Any) -> set[str]:
    """Collect every family reached by linked items, worklist items, spillover invariants, or 2d."""

    reached: set[str] = set()
    for item in bundle.get("linkedItems") or ():
        if item.get("satisfiedBy"):
            continue
        if item.get("familyId"):
            reached.add(str(item["familyId"]))
        for anchor in item.get("anchors") or ():
            if anchor.get("familyId"):
                reached.add(str(anchor["familyId"]))
    _add_worklist_and_spillover_families(bundle, result, reached)
    return reached


def _add_worklist_and_spillover_families(
    bundle: dict[str, Any], result: Any, reached: set[str]
) -> None:
    obligations = bundle.get("obligations") or {}
    for item in obligations.get("worklistItems") or ():
        if item.get("satisfiedBy"):
            continue
        kind = str(item.get("kind") or "")
        subject = str(item.get("subject") or "")
        if kind in (
            "reached_family",
            "family_route_condition",
            "route_condition",
        ) and subject.startswith("FAM-"):
            reached.add(subject)
    flagged = set(result.invariant_outcomes) | set(result.same_file_invariants_flagged)
    for fam_id, fam_rec in (bundle.get("familyCatalog") or {}).items():
        members = {str(m) for m in (fam_rec.get("members") or ())}
        if members & flagged:
            reached.add(str(fam_id))
    reached.update(fam for fam in result.generic_outcomes if fam.startswith("FAM-"))


def route_condition_items(bundle: dict[str, Any]) -> list[dict[str, Any]]:
    """Return unsatisfied route-condition worklist items from the bundle."""

    return [
        item
        for item in (bundle.get("obligations") or {}).get("worklistItems") or ()
        if item.get("kind") in ("route_condition", "family_route_condition")
        and not item.get("satisfiedBy")
    ]


def _merge_family(
    call: CallRecord, family_id: str, members: list[str], run: PhaseRun, result: Any
) -> None:
    parsed = call.parsed_json
    row = copy.deepcopy(parsed.get("history_row") or {})
    row["subject"] = family_id
    row["examined"] = sorted({str(value) for value in row.get("examined") or ()} | set(members))
    if row.get("disposition") == "changed" and row.get("effect") not in _VALID_EFFECTS:
        row["effect"] = "clarify"
    register_emitted(
        run.draft,
        run.provenance,
        EmittedBatch(
            records=[record for record in parsed.get("records") or () if isinstance(record, dict)],
            history_rows=[row],
        ),
        CallOrigin(
            call_id=call.call_id,
            phase="phase2c_families",
            prompt_sha256=call.prompt_sha256,
            reasoning=call.reasoning_text,
        ),
    )
    result.family_outcomes[family_id] = {"disposition": row.get("disposition"), "history_row": row}


def _run_phase2c_membership(
    run: PhaseRun, bundle: dict[str, Any], catalogs: Any, result: Any
) -> None:
    assigned = _assigned_invariant_ids(bundle, run.draft)
    for new_invariant in result.new_invariants_from_2a:
        invariant_id = str(new_invariant.get("entry_id") or "")
        if not invariant_id or invariant_id in assigned or f"handoff:{invariant_id}" in assigned:
            continue
        prompt = build_phase2c_membership_prompt(
            invariant_id=invariant_id,
            invariant_summary=new_invariant,
            existing_families=[
                {"id": fid, **rec} for fid, rec in sorted(catalogs.families.items())
            ],
        )
        call = run.llm.call_json(
            ModelCallSpec(
                phase="phase2c_membership",
                slice_label=invariant_id,
                system_prompt=run.p0.static_system_prompt,
                user_prompt=prompt,
            )
        )
        parsed = call.parsed_json
        row = copy.deepcopy(parsed.get("history_row") or {})
        row["subject"] = str(row.get("subject") or f"membership:handoff:{invariant_id}")
        register_emitted(
            run.draft,
            run.provenance,
            EmittedBatch(
                records=[
                    record for record in parsed.get("records") or () if isinstance(record, dict)
                ],
                history_rows=[row],
            ),
            CallOrigin(
                call_id=call.call_id,
                phase="phase2c_membership",
                prompt_sha256=call.prompt_sha256,
                reasoning=call.reasoning_text,
            ),
        )


def _assigned_invariant_ids(bundle: dict[str, Any], draft: Any) -> set[str]:
    assigned: set[str] = set()
    for family in (bundle.get("familyCatalog") or {}).values():
        assigned.update(str(member) for member in family.get("members") or ())
    for record in draft.records:
        if isinstance(record, dict) and record.get("kind") == "family":
            fields = record.get("fields") if isinstance(record.get("fields"), dict) else {}
            assigned.update(str(member) for member in fields.get("members") or ())
    return assigned


def run_phase2d(run: PhaseRun, bundle: dict[str, Any], result: Any) -> None:
    """Answer every generic worklist item not owned by 2a/2b/2c or Phase 1/3."""

    for item in (bundle.get("obligations") or {}).get("worklistItems") or ():
        kind = str(item.get("kind") or "")
        if kind in _PHASE2_OWNED_KINDS or item.get("satisfiedBy"):
            continue
        prompt = build_phase2d_generic_prompt(
            item=item,
            record_json=_stored_record_for_item(run.cfg.memory_root, item),
            relevant_diffs=run.p0.file_diffs,
            allow_developer_raise=kind == "reconsideration_candidate",
            shared_diff_files=run.p0.leaf_shared_diff_files,
        )
        call = run.llm.call_json(
            ModelCallSpec(
                phase="phase2d_worklist",
                slice_label=f"{kind}:{item.get('subject')}",
                system_prompt=run.p0.static_system_prompt,
                user_prompt=prompt,
            )
        )
        parsed = call.parsed_json
        register_emitted(
            run.draft,
            run.provenance,
            EmittedBatch(
                records=[
                    record for record in parsed.get("records") or () if isinstance(record, dict)
                ],
                history_rows=[
                    row for row in parsed.get("history_rows") or () if isinstance(row, dict)
                ],
            ),
            CallOrigin(
                call_id=call.call_id,
                phase="phase2d_worklist",
                prompt_sha256=call.prompt_sha256,
                reasoning=call.reasoning_text,
            ),
        )
        result.generic_outcomes[str(item.get("subject") or kind)] = {
            "kind": kind,
            "reasoning": parsed.get("reasoning"),
        }


def _stored_record_for_item(memory_root: Path, item: dict[str, Any]) -> dict[str, Any] | None:
    facts = item.get("facts") if isinstance(item.get("facts"), dict) else {}
    path = str(facts.get("recordPath") or "")
    return load_stored_record(memory_root, path) if path else None


def run_phase2e(run: PhaseRun, bundle: dict[str, Any], catalogs: Any, result: Any) -> None:
    """Close only residual uncovered hunks or unassigned new invariants in one shot."""

    uncovered = _residual_uncovered_hunks(bundle, run.draft, result)
    unassigned = _residual_unassigned_invariants(bundle, run.draft)
    if not uncovered and not unassigned:
        return
    prompt = build_phase2e_residual_closure_prompt(
        Phase2eResidualPromptRequest(
            uncovered_hunks=uncovered,
            unassigned_new_invariants=unassigned,
            existing_families=[
                {"id": fid, **rec} for fid, rec in sorted(catalogs.families.items())
            ],
            phase2b_outcomes=result.invariant_outcomes,
            authored_entries_summary=[
                {"id": entry.get("id"), "title": entry.get("title")} for entry in run.draft.entries
            ],
            verified_tests=run.p0.verified_test_nodeids,
            task_doc_ref=run.p0.task_doc_rel_str,
            shared_has_verified_tests=run.p0.leaf_shared_has_verified_tests,
        )
    )
    call = run.llm.call_json(
        ModelCallSpec(
            phase="phase2e_residual_closure",
            slice_label="residual",
            system_prompt=run.p0.static_system_prompt,
            user_prompt=prompt,
        )
    )
    parsed = call.parsed_json
    register_emitted(
        run.draft,
        run.provenance,
        EmittedBatch(
            entries=[entry for entry in parsed.get("entries") or () if isinstance(entry, dict)],
            records=[record for record in parsed.get("records") or () if isinstance(record, dict)],
            history_rows=[row for row in parsed.get("history") or () if isinstance(row, dict)],
        ),
        CallOrigin(
            call_id=call.call_id,
            phase="phase2e_residual_closure",
            prompt_sha256=call.prompt_sha256,
            reasoning=call.reasoning_text,
        ),
    )
    result.residual_closed = True


def _residual_uncovered_hunks(
    bundle: dict[str, Any], draft: Any, result: Any
) -> list[dict[str, Any]]:
    covered_subjects = {
        str(row.get("subject") or "").strip() for row in draft.history if isinstance(row, dict)
    } | set(result.explained_hunk_subjects)
    uncovered: list[dict[str, Any]] = []
    for item in bundle.get("unexplainedHunks") or ():
        if item.get("satisfiedBy") or item.get("coverageState") != "covered":
            continue
        subject = str(item.get("hunkSubject") or item.get("subject") or "").strip()
        if subject and subject in covered_subjects:
            continue
        uncovered.append(item)
    return uncovered


def _residual_unassigned_invariants(bundle: dict[str, Any], draft: Any) -> list[dict[str, Any]]:
    assigned = _assigned_invariant_ids(bundle, draft)
    history_subjects = {
        str(row.get("subject") or "").strip() for row in draft.history if isinstance(row, dict)
    }
    unassigned: list[dict[str, Any]] = []
    for entry in draft.entries:
        if (
            not isinstance(entry, dict)
            or entry.get("invariant_id")
            or entry.get("kind") != "clause"
        ):
            continue
        eid = str(entry.get("id") or "").strip()
        if not eid:
            continue
        tokens = {eid, f"handoff:{eid}", f"membership:{eid}", f"membership:handoff:{eid}"}
        if tokens & (assigned | history_subjects):
            continue
        unassigned.append(entry)
    return unassigned


__all__ = [
    "reached_families",
    "route_condition_items",
    "run_phase2c",
    "run_phase2d",
    "run_phase2e",
]
