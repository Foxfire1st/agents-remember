"""Stage 3: deterministic dry-run alignment, handoff commit, structured MQC repair, and coherence."""

from __future__ import annotations

import copy
from typing import Any

from .alignments import (
    align_kb_revision_kept_rows,
    align_unreanchored_moved_rows,
    cleanup_superseded_same_file_hunks,
)
from .assembler import (
    CallOrigin,
    apply_repair_patch_guarded,
    write_strict_handoff,
)
from .config import HarnessAbort, StopReason
from .prompts import build_stage3_repair_prompt
from .stage3_coherence import (
    _CoherenceEnv,
    _judge_one_coherence_batch,
    _run_coherence,
    _tuple_key,
    _validate_coherence_evidence_ref,
)
from .stage3_mqc import (
    _check_patch_because_errors,
    _check_patch_history_rows,
    _check_patch_record_keys,
    _dedupe_family_members,
    _pack_mqc_finding_batches,
    _run_mqc_gate,
    _run_prewrite_alignments,
    _select_affected,
    _select_affected_committed,
    _stage_and_commit_mqc_patch,
)
from .stage3_rejudge import (
    Stage3Inputs,
    Stage3Result,
    _execute_rejudgments,
    _extract_reply_problems,
    _refresh_route_index,
    _Stage3Context,
    _sync_aligned_moved_outcomes,
)


def run_stage3(inputs: Stage3Inputs) -> Stage3Result:
    result = Stage3Result(handoff_path=inputs.cfg.out_dir / "handoff.json")
    ctx = _Stage3Context(
        inputs.cfg,
        inputs.stage0,
        inputs.stage1,
        inputs.stage2,
        inputs.bridge,
        inputs.client,
        inputs.draft,
        inputs.provenance,
        result,
    )
    _run_prewrite_alignments(ctx, inputs.draft)
    _dry_run_cleanup(ctx)
    _commit_with_bounded_repair(ctx)
    _refresh_route_index(ctx)
    _run_mqc_gate(ctx)
    _run_coherence(ctx)
    return result


def _dry_run_cleanup(ctx: _Stage3Context) -> None:
    write_strict_handoff(ctx.result.handoff_path, ctx.draft, ctx.provenance, ctx.logged_ids)
    dry = ctx.bridge.write_handoff(ctx.result.handoff_path, commit=False)
    if dry.get("ok"):
        return
    problems = _extract_reply_problems(dry)
    cleanup_superseded_same_file_hunks(
        ctx.draft, dry, ctx.stage2.same_file_entry_ids, ctx.provenance
    )
    aligned = align_unreanchored_moved_rows(ctx.draft, problems, ctx.provenance)
    _sync_aligned_moved_outcomes(ctx, aligned)
    align_kb_revision_kept_rows(
        ctx.draft, problems, ctx.provenance, stored_base_by_id=ctx.stage2.stored_base_by_id
    )


def _try_deterministic_writer_alignment(ctx: _Stage3Context, problems: list[Any]) -> bool:
    """Apply bounded zero-LLM deterministic alignments; return True iff draft changed."""
    superseded = cleanup_superseded_same_file_hunks(
        ctx.draft, {"problems": problems}, ctx.stage2.same_file_entry_ids, ctx.provenance
    )
    aligned_moved = align_unreanchored_moved_rows(ctx.draft, problems, ctx.provenance)
    if aligned_moved:
        _sync_aligned_moved_outcomes(ctx, aligned_moved)
    aligned_kb = align_kb_revision_kept_rows(
        ctx.draft, problems, ctx.provenance, stored_base_by_id=ctx.stage2.stored_base_by_id
    )
    return bool(superseded or aligned_moved or aligned_kb)


def _submit_handoff_commit(ctx: _Stage3Context) -> dict[str, Any]:
    write_strict_handoff(ctx.result.handoff_path, ctx.draft, ctx.provenance, ctx.logged_ids)
    reply = ctx.bridge.write_handoff(ctx.result.handoff_path, commit=True)
    ctx.result.write_report = reply
    return reply


def _commit_with_bounded_repair(ctx: _Stage3Context) -> None:
    for round_num in range(0, ctx.cfg.max_repair_rounds + 1):
        reply = _submit_handoff_commit(ctx)
        if reply.get("ok") and reply.get("state") == "written":
            return
        problems = _extract_reply_problems(reply)
        if _try_deterministic_writer_alignment(ctx, problems):
            reply = _submit_handoff_commit(ctx)
            if reply.get("ok") and reply.get("state") == "written":
                return
            problems = _extract_reply_problems(reply)
        if round_num >= ctx.cfg.max_repair_rounds:
            break
        ctx.result.writer_repair_rounds = round_num + 1
        _run_one_writer_repair_round(ctx, problems, round_num + 1)
    raise HarnessAbort(
        StopReason.REPAIR_EXHAUSTED,
        f"leaf_write_report refused after {ctx.cfg.max_repair_rounds} repair rounds",
    )


def _run_one_writer_repair_round(ctx: _Stage3Context, problems: list[Any], round_num: int) -> None:
    prompt = build_stage3_repair_prompt(
        stage_label="WRITER REFUSAL REPAIR",
        round_num=round_num,
        payload={
            "problems": problems,
            "affected": _select_affected(ctx.draft, problems),
            "context": {
                "leaf_id": ctx.stage0.leaf_id,
                "verified_tests": ctx.stage0.verified_test_nodeids,
            },
        },
        strip_roots=ctx.strip_roots,
    )
    call = ctx.client.call_json(
        phase="stage3_writer_repair",
        slice_label=f"round_{round_num}",
        user_prompt=prompt,
        use_shared_prefix=False,
    )
    because_errs = _check_patch_because_errors(call.parsed_json)
    if because_errs:
        ctx.client.telemetry.item_reasks += 1
        msg = "; ".join(str(e.get("message") or "") for e in because_errs)
        call = ctx.client.call_json(
            phase="stage3_writer_repair_reask",
            slice_label=f"round_{round_num}_reask",
            user_prompt=f"{prompt}\n\nPREVIOUS REPAIR PATCH INVALID: {msg}\nFix and return JSON.",
            use_shared_prefix=False,
        )
    applied = apply_repair_patch_guarded(
        ctx.draft,
        call.parsed_json,
        ctx.provenance,
        CallOrigin(call.call_id, "stage3_writer_repair", call.prompt_sha256, call.reasoning_text),
    )
    rejudged_rows, _rejudged_recs, _rejudged_entries = _execute_rejudgments(
        ctx, applied.requested_rejudgments, round_num
    )
    if not applied.applied and not rejudged_rows:
        raise HarnessAbort(
            StopReason.REPAIR_EXHAUSTED,
            f"writer repair round {round_num} refused (flips={applied.unauthorized_flips})",
        )
    snapshot = copy.deepcopy(ctx.draft)
    post_flips = _run_prewrite_alignments(ctx, ctx.draft, problems, enforce_flip_ban=True)
    if post_flips:
        ctx.draft.entries, ctx.draft.records, ctx.draft.history = (
            snapshot.entries,
            snapshot.records,
            snapshot.history,
        )
        raise HarnessAbort(
            StopReason.REPAIR_EXHAUSTED,
            f"writer repair round {round_num} post-alignment flips blocked: {post_flips}",
        )


__all__ = [
    "Stage3Inputs",
    "Stage3Result",
    "_CoherenceEnv",
    "_Stage3Context",
    "_check_patch_because_errors",
    "_check_patch_history_rows",
    "_check_patch_record_keys",
    "_dedupe_family_members",
    "_judge_one_coherence_batch",
    "_pack_mqc_finding_batches",
    "_select_affected",
    "_select_affected_committed",
    "_stage_and_commit_mqc_patch",
    "_sync_aligned_moved_outcomes",
    "_tuple_key",
    "_validate_coherence_evidence_ref",
    "run_stage3",
]
