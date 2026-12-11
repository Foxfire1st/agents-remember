"""Phase 4: reconcile, guard, write the handoff, and repair the writer's refusals.

The write is the gate. Before it, deterministic alignment extends family routes, covers attached
entries, and strips unsupported admission criteria; a changed invariant row with no revision
record is sent back for a targeted decision. Then the strict handoff is written and submitted
through the canonical leaf writer. Refusals are aligned deterministically where provable and
repaired under the disposition-flip ban, executing real fresh rejudgments whenever a repair
requests or triggers a blocked disposition change.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agents_remember.models.knowledge.effect import ADMITTED_EFFECT_LABELS

from ..assembler import (
    HandoffDraft,
    PatchCall,
    RepairPatchResult,
    apply_repair_patch_guarded,
    detect_cross_phase_conflicts,
    sanitize_new_record_admission_criteria,
    sync_attached_invariant_covers,
    sync_family_assigned_examined,
    sync_family_member_routes,
    write_strict_handoff,
)
from ..config import HarnessAbort, StopReason
from ..model_calls import CallRecord, ModelCallSpec
from ..phases.context import PhaseRun
from ..phases.phase1_cards import Phase1Result
from ..phases.phase2_knowledge import (
    InvariantInputs,
    Phase2Result,
    required_cover_entry_ids,
    run_phase2b_single_invariant,
)
from ..phases.phase2_support import CallOrigin, EmittedBatch, register_emitted
from ..phases.phase4_alignments import (
    align_kb_revision_kept_rows,
    align_unreanchored_moved_rows,
    cleanup_superseded_same_file_hunks,
)
from ..prompt_requests import RepairPromptRequest
from ..prompts import (
    build_phase4_conflict_reconcile_prompt,
    build_phase4_missing_record_guard_prompt,
    build_repair_prompt,
)
from ..provenance import DispositionFlipRecord, ProvenanceItem, extract_dispositions

_REVISION_DISPOSITIONS = frozenset({"changed"})
_VALID_EFFECTS = frozenset(ADMITTED_EFFECT_LABELS)


@dataclass
class Phase4Result:
    """The writer's final answer and the repairs that produced it."""

    write_report: dict[str, Any] = field(default_factory=dict)
    repair_rounds: int = 0
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    guard_reclassifications: int = 0
    requested_rejudgments: list[dict[str, str]] = field(default_factory=list)
    forced_kb_revision_keeps: list[dict[str, Any]] = field(default_factory=list)
    handoff_path: Path | None = None


@dataclass
class _RepairFeedback:
    previous_refusal_key: str | None = None
    schema_errors: list[str] = field(default_factory=list)
    blocked_flips: list[tuple[str, str, str]] = field(default_factory=list)
    draft_changed: bool = True


def run_phase4(
    run: PhaseRun,
    phase1: Phase1Result,
    phase2: Any,
    phase3: Any,
) -> Phase4Result:
    """Align, guard, write and repair until the writer answers or the rounds end."""

    del phase3
    result = Phase4Result()
    _reconcile_conflicts(run, phase1, phase2, result)
    _guard_missing_revision_records(run, phase2, result)
    _run_pre_write_alignments(run, phase1, phase2)
    handoff_path = run.cfg.out_dir / "handoff.json"
    result.handoff_path = handoff_path
    _write_handoff(run, handoff_path)
    _maybe_dryrun_cleanup(run, phase2, handoff_path)
    return _commit_and_repair_loop(run, phase2, handoff_path, result)


def _run_pre_write_alignments(run: PhaseRun, phase1: Phase1Result, phase2: Any) -> None:
    sync_family_member_routes(
        run.draft,
        memory_root=run.cfg.memory_root,
        code_root=run.cfg.code_root,
        provenance=run.provenance,
    )
    sync_attached_invariant_covers(run.draft, run.provenance)
    sync_family_assigned_examined(run.draft, run.provenance)
    bundle = phase1.post_phase1_bundle or run.p0.post_fix_bundle
    base_invs = set((bundle.get("invariantCatalog") or {}).keys())
    sanitize_new_record_admission_criteria(
        run.draft, base_invariant_ids=base_invs, provenance=run.provenance
    )
    del phase2


def _write_handoff(run: PhaseRun, handoff_path: Path) -> None:
    write_strict_handoff(
        handoff_path, run.draft, run.provenance, {call.call_id for call in run.llm.calls}
    )


def _maybe_dryrun_cleanup(run: PhaseRun, phase2: Any, handoff_path: Path) -> None:
    sf_entries = getattr(phase2, "same_file_emitted_entry_ids", None) or {}
    if not sf_entries:
        return
    dry_reply = run.bridge.knowledge_write(
        contract_path=str(run.cfg.contract_path),
        handoff_path=str(handoff_path),
        authorization_ref=run.cfg.authorization_ref,
        commit=False,
    )
    if cleanup_superseded_same_file_hunks(run.draft, dry_reply, sf_entries, run.provenance):
        _write_handoff(run, handoff_path)


def _commit_and_repair_loop(
    run: PhaseRun, phase2: Any, handoff_path: Path, result: Phase4Result
) -> Phase4Result:
    feedback = _RepairFeedback()
    reply: dict[str, Any] = {}
    for round_number in range(1, run.cfg.max_repair_rounds_p4 + 1):
        if feedback.draft_changed or not reply:
            reply = _submit_commit(run, handoff_path)
            if reply.get("ok"):
                result.write_report = reply
                return result
        problems = _writer_problems(reply)
        if _apply_deterministic_refusal_alignments(run, phase2, problems, result):
            _write_handoff(run, handoff_path)
            reply = _submit_commit(run, handoff_path)
            if reply.get("ok"):
                result.write_report = reply
                return result
            problems = _writer_problems(reply)
        result.repair_rounds = round_number
        result.write_report = reply
        _run_one_repair_round(
            run, phase2, handoff_path, (round_number, reply, problems), (result, feedback)
        )
    if feedback.draft_changed:
        final = _submit_commit(run, handoff_path)
        if final.get("ok"):
            result.write_report = final
            return result
        reply = final
    raise HarnessAbort(
        StopReason.REPAIR_EXHAUSTED_P4,
        f"the writer refused after the final repair round: {json.dumps(reply)[:600]}",
    )


def _submit_commit(run: PhaseRun, handoff_path: Path) -> dict[str, Any]:
    return run.bridge.knowledge_write(
        contract_path=str(run.cfg.contract_path),
        handoff_path=str(handoff_path),
        authorization_ref=run.cfg.authorization_ref,
        commit=True,
    )


def _apply_deterministic_refusal_alignments(
    run: PhaseRun, phase2: Any, problems: list[Any], result: Phase4Result
) -> bool:
    bases = getattr(phase2, "stored_base_by_id", None) or {}
    aligned_kb = align_kb_revision_kept_rows(
        run.draft,
        problems,
        run.provenance,
        stored_base_by_id=bases,
        forced_log=result.forced_kb_revision_keeps,
    )
    aligned_moved = align_unreanchored_moved_rows(run.draft, problems, run.provenance)
    return bool(aligned_kb or aligned_moved)


def _run_one_repair_round(
    run: PhaseRun,
    phase2: Any,
    handoff_path: Path,
    round_data: tuple[int, dict[str, Any], list[Any]],
    state: tuple[Phase4Result, _RepairFeedback],
) -> None:
    round_number, reply, problems = round_data
    result, feedback = state
    refusal_key = json.dumps(problems, sort_keys=True, ensure_ascii=False)
    applied = _repair_call(run, problems, round_number, reply, feedback)
    result.requested_rejudgments.extend(applied.requested_rejudgments)
    rejudged = run_fresh_rejudgments(run, phase2, applied.requested_rejudgments)
    mutated = applied.applied or rejudged > 0
    feedback.draft_changed = mutated
    if not mutated:
        feedback.schema_errors = list(applied.schema_errors)
        feedback.blocked_flips = list(applied.unauthorized_flips)
        if refusal_key == feedback.previous_refusal_key:
            raise HarnessAbort(
                StopReason.REPAIR_EXHAUSTED_P4,
                "the writer repeated the same refusal with no accepted repair patch or rejudgment",
            )
        feedback.previous_refusal_key = refusal_key
        return
    feedback.previous_refusal_key = None
    feedback.schema_errors = []
    feedback.blocked_flips = []
    _write_handoff(run, handoff_path)


def run_fresh_rejudgments(run: PhaseRun, phase2: Any, requested: list[dict[str, str]]) -> int:
    """Re-run Phase 2b single-invariant judgments for requested subjects and record authorized flips."""

    if not requested or not isinstance(phase2, Phase2Result):
        return 0
    rejudged = 0
    for req in requested:
        subject = str(req.get("subject") or "").strip()
        trigger = str(req.get("trigger") or "repair_requested_rejudgment")
        orig = phase2.invariant_original_inputs.get(subject)
        if not subject or not isinstance(orig, dict):
            continue
        before_disp = extract_dispositions(run.draft.to_strict_dict()).get(subject, "")
        inputs = InvariantInputs(
            item=orig["item"],
            record=orig["record"],
            base=orig.get("base"),
            entries=list(orig.get("realization_entries") or ()),
            extra_diffs=_extra_diffs_for_rejudgment(run.p0, orig["item"]),
            covers=required_cover_entry_ids(orig["item"]),
        )
        outcome = run_phase2b_single_invariant(run, inputs, phase2, escalation_trigger=trigger)
        phase2.invariant_outcomes[subject] = outcome
        after_disp = str(outcome.get("disposition") or "")
        if before_disp and after_disp and before_disp != after_disp:
            last_call = run.llm.calls[-1] if run.llm.calls else None
            run.provenance.record_flip(
                DispositionFlipRecord(
                    phase="phase4_rejudgment",
                    subject=subject,
                    before_disposition=before_disp,
                    after_disposition=after_disp,
                    trigger=trigger,
                    fresh_call_id=last_call.call_id if last_call else "rejudgment",
                    fresh_prompt_sha256=last_call.prompt_sha256 if last_call else "",
                )
            )
        rejudged += 1
    return rejudged


def _extra_diffs_for_rejudgment(p0: Any, item: dict[str, Any]) -> dict[str, str]:
    hunk_paths = {str(h.get("path") or "") for h in item.get("hunks") or ()}
    anchor_paths = {str(a.get("path") or "") for a in item.get("anchors") or ()}
    return {p: p0.file_diffs[p] for p in sorted(anchor_paths - hunk_paths) if p in p0.file_diffs}


def _reconcile_conflicts(
    run: PhaseRun, phase1: Phase1Result, phase2: Any, result: Phase4Result
) -> None:
    conflicts = detect_cross_phase_conflicts(
        card_judgments=phase1.card_judgments,
        invariant_realization_files=getattr(phase2, "invariant_realization_files", {}) or {},
        draft=run.draft,
    )
    result.conflicts = conflicts
    for conflict in conflicts:
        call = run.llm.call_json(
            ModelCallSpec(
                phase="phase4_reconcile",
                slice_label=str(conflict.get("subject") or "conflict"),
                system_prompt=run.p0.static_system_prompt,
                user_prompt=build_phase4_conflict_reconcile_prompt(
                    conflict=conflict, original_inputs=_conflict_inputs(phase2, conflict)
                ),
            )
        )
        parsed = call.parsed_json
        if parsed.get("resolution") != "update_phase2":
            continue
        register_emitted(
            run.draft,
            run.provenance,
            EmittedBatch(
                entries=[row for row in parsed.get("entries") or () if isinstance(row, dict)],
                records=[row for row in parsed.get("records") or () if isinstance(row, dict)],
                history_rows=[
                    row for row in parsed.get("history_rows") or () if isinstance(row, dict)
                ],
            ),
            CallOrigin(
                call_id=call.call_id,
                phase="phase4_reconcile",
                prompt_sha256=call.prompt_sha256,
                reasoning=call.reasoning_text,
            ),
        )


def _conflict_inputs(phase2: Any, conflict: dict[str, Any]) -> dict[str, Any]:
    subject = str(conflict.get("subject") or "")
    inputs = getattr(phase2, "invariant_original_inputs", {}) or {}
    return dict(inputs.get(subject) or {"subject": subject})


def _guard_missing_revision_records(run: PhaseRun, phase2: Any, result: Phase4Result) -> None:
    original_inputs = getattr(phase2, "invariant_original_inputs", {}) or {}
    for guard in find_invariants_missing_revision_records(run.draft, original_inputs):
        subject = str(guard["subject"])
        call = run.llm.call_json(
            ModelCallSpec(
                phase="phase4_missing_record_guard",
                slice_label=subject,
                system_prompt=run.p0.static_system_prompt,
                user_prompt=build_phase4_missing_record_guard_prompt(
                    subject=subject,
                    history_row=guard["history_row"],
                    original_inputs=guard.get("original_inputs") or {},
                    added_entries=guard.get("added_entries"),
                ),
            )
        )
        _apply_guard_choice(call, subject, guard, run, result)


def _apply_guard_choice(
    call: CallRecord, subject: str, guard: dict[str, Any], run: PhaseRun, result: Phase4Result
) -> None:
    parsed = call.parsed_json
    choice = str(parsed.get("choice") or "")
    if choice == "author_revision":
        _apply_guard_author_revision(call, subject, parsed, run)
        return
    if choice not in ("reclassify_disposition", "keep_extended"):
        return
    history = dict(parsed.get("history_row") or {})
    history["subject"] = subject
    if choice == "keep_extended":
        history["disposition"] = "extended"
        history.pop("effect", None)
        history["covers"] = _handoff_covers(guard.get("added_entries"))
    else:
        if history.get("disposition") == "changed":
            history["disposition"] = "no_impact"
        history.setdefault("disposition", "moved")
        history.pop("effect", None)
    run.draft.upsert_history(history)
    run.provenance.record(
        ProvenanceItem(
            item_kind="history",
            item_key=subject,
            source_call_id=call.call_id,
            phase="phase4_missing_record_guard",
            prompt_sha256=call.prompt_sha256,
            model_reasoning=call.reasoning_text,
        )
    )
    result.guard_reclassifications += 1


def _apply_guard_author_revision(
    call: CallRecord, subject: str, parsed: dict[str, Any], run: PhaseRun
) -> None:
    history = dict(parsed.get("history_row") or {})
    history.setdefault("subject", subject)
    history["disposition"] = "changed"
    history["effect"] = (
        history.get("effect") if history.get("effect") in _VALID_EFFECTS else "clarify"
    )
    register_emitted(
        run.draft,
        run.provenance,
        EmittedBatch(
            records=[row for row in parsed.get("records") or () if isinstance(row, dict)],
            history_rows=[history],
        ),
        CallOrigin(
            call_id=call.call_id,
            phase="phase4_missing_record_guard",
            prompt_sha256=call.prompt_sha256,
            reasoning=call.reasoning_text,
        ),
    )


def find_invariants_missing_revision_records(
    draft: HandoffDraft, original_inputs: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """Changed invariant rows whose revision record is absent from the handoff."""

    record_ids = {
        str(record.get("id") or "").strip() for record in draft.records if isinstance(record, dict)
    }
    inputs = original_inputs or {}
    added_by_subject: dict[str, list[dict[str, Any]]] = {}
    for entry in draft.entries:
        if isinstance(entry, dict) and entry.get("invariant_id"):
            added_by_subject.setdefault(str(entry["invariant_id"]), []).append(entry)
    guards: list[dict[str, Any]] = []
    for row in draft.history:
        if not isinstance(row, dict):
            continue
        subject = str(row.get("subject") or "").strip()
        disposition = str(row.get("disposition") or "").strip()
        if not subject.startswith("INV-") or disposition not in _REVISION_DISPOSITIONS:
            continue
        if subject in record_ids:
            continue
        guards.append(
            {
                "subject": subject,
                "history_row": row,
                "original_inputs": inputs.get(subject) or {},
                "added_entries": added_by_subject.get(subject),
            }
        )
    return guards


def _writer_problems(reply: dict[str, Any]) -> list[Any]:
    problems: list[Any] = []
    for key in ("violations", "problems", "details", "blocking"):
        val = reply.get(key)
        if isinstance(val, list):
            problems.extend(val)
        elif isinstance(val, dict):
            problems.append(val)
    return problems


def _repair_call(
    run: PhaseRun,
    problems: list[Any],
    round_number: int,
    reply: dict[str, Any],
    feedback: _RepairFeedback,
) -> RepairPatchResult:
    items = select_affected_items(run.draft, problems)
    context: dict[str, Any] = {"writeReport": reply, "round": round_number}
    if feedback.schema_errors:
        context["previous_repair_patch_schema_errors"] = list(feedback.schema_errors)
    if feedback.blocked_flips:
        context["blocked_unauthorized_flips"] = [
            {"subject": s, "before": old, "after": new} for s, old, new in feedback.blocked_flips
        ]
    prompt = build_repair_prompt(
        RepairPromptRequest(
            phase_name="PHASE 4 — WRITER REFUSAL REPAIR",
            round_num=round_number,
            problems=problems,
            affected_entries=items["entries"],
            affected_records=items["records"],
            affected_history=items["history"],
            context_snippets=context,
        )
    )
    call = run.llm.call_json(
        ModelCallSpec(
            phase="phase4_repair",
            slice_label=f"round{round_number}",
            system_prompt=run.p0.static_system_prompt,
            user_prompt=prompt,
        )
    )
    return apply_repair_patch_guarded(
        run.draft,
        call.parsed_json,
        run.provenance,
        PatchCall(
            call_id=call.call_id,
            phase="phase4_repair",
            prompt_sha256=call.prompt_sha256,
            reasoning=call.reasoning_text,
        ),
    )


def select_affected_items(
    draft: HandoffDraft, problems: list[Any]
) -> dict[str, list[dict[str, Any]]]:
    """Choose the draft rows the refusal names, or all rows when it names none."""

    text = json.dumps(problems, ensure_ascii=False)
    entries = [row for row in draft.entries if not row.get("id") or str(row["id"]) in text]
    records = [row for row in draft.records if str(row.get("key") or row.get("id") or "") in text]
    history = [row for row in draft.history if str(row.get("subject") or "") in text]
    if entries or records or history:
        return {"entries": entries, "records": records, "history": history}
    return {
        "entries": list(draft.entries),
        "records": list(draft.records),
        "history": list(draft.history),
    }


def _handoff_covers(entries: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    return [{"handoff": str(entry["id"])} for entry in entries or () if entry.get("id")]


__all__ = [
    "Phase4Result",
    "align_kb_revision_kept_rows",
    "find_invariants_missing_revision_records",
    "run_fresh_rejudgments",
    "run_phase4",
    "select_affected_items",
]
