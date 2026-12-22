"""Stage 3 publication pipeline: prewrite closure, dry-run, commit, MQC, and coherence (0 regexes)."""

from __future__ import annotations

import copy
from collections.abc import Sequence
from typing import Any

from .. import config as _cfg
from ..draft import CallOrigin, apply_repair_patch_guarded, as_map, write_strict_handoff
from ..prompts import build_stage3_repair_prompt
from ..stage2 import closure as _cl
from . import mqc as _mqc
from . import rejudge as _rej
from .coherence import _run_coherence

Stage3Inputs = _rej.Stage3Inputs
Stage3Result = _rej.Stage3Result


def _try_align(ctx: Stage3Inputs, problems: Sequence[Any]) -> bool:
    aligned = _cl.align_unreanchored_moved_rows(ctx.draft, problems, ctx.provenance)
    _rej._sync_aligned_moved_outcomes(ctx, aligned)
    return bool(aligned)


def _run_writer_repair_round(ctx: Stage3Inputs, problems: Sequence[Any], rn: int) -> list[str]:
    aff = _mqc._select_affected(ctx.draft, problems)
    pay: dict[str, Any] = {
        "context": {"leaf_id": ctx.stage0.leaf_id},
        "problems": list(problems),
        "affected": aff,
    }
    call, patch, pre = None, {}, ["missing repair patch"]
    for att in (1, 2):
        phase = "stage3_writer_repair" if att == 1 else "stage3_writer_repair_reask"
        pr = build_stage3_repair_prompt(
            stage_label="WRITER REFUSAL REPAIR",
            round_num=rn,
            payload=pay,
            strip_roots=ctx.strip_roots,
        )
        call = ctx.client.call_json(
            phase=phase, slice_label=f"r{rn}_a{att}", user_prompt=pr, use_shared_prefix=False
        )
        patch = dict(as_map(call.parsed_json))
        pre = _mqc._validate_patch_pre(patch, ctx.draft)
        if not pre:
            break
        pay["previous_patch_errors"] = pre
    if pre or call is None:
        return pre
    try:
        bound = _mqc._bind_patch_payload(ctx, patch, rn)
    except ValueError as err:
        return [f"patch handle binding failed: {err}"]
    orig = CallOrigin(call.call_id, call.phase, call.prompt_sha256, call.reasoning_text)
    snap, psnap = copy.deepcopy(ctx.draft), copy.deepcopy(ctx.provenance)
    res = apply_repair_patch_guarded(ctx.draft, bound, ctx.provenance, orig)
    if not res.applied:
        ctx.draft.replace_from(snap)
        ctx.provenance = psnap
        return [f"unauthorized disposition flips: {res.unauthorized_flips}"]
    _rej._execute_rejudgments(ctx, res.requested_rejudgments, rn)
    if flips := _mqc._run_prewrite_alignments(ctx, ctx.draft, enforce_flip_ban=True):
        ctx.draft.replace_from(snap)
        ctx.provenance = psnap
        return [f"post-alignment disposition flips: {flips}"]
    ctx.provenance.snapshot_baseline_dispositions(ctx.draft.to_strict_dict())
    return []


def _commit_with_bounded_repair(ctx: Stage3Inputs) -> None:
    hp = ctx.cfg.out_dir / "handoff.json"
    ctx.provenance.snapshot_baseline_dispositions(ctx.draft.to_strict_dict())
    for rn in range(ctx.cfg.max_repair_rounds + 1):
        ok, probs = _rej.commit_draft_with_align(ctx, ctx.draft, hp)
        if ok:
            return
        if rn < ctx.cfg.max_repair_rounds:
            ctx.result.writer_repair_rounds = rn + 1
            if patch_errs := _run_writer_repair_round(ctx, probs, rn + 1):
                msg = f"writer repair patch refused: {'; '.join(patch_errs)}"
                _cfg.abort(_cfg.StopReason.REPAIR_EXHAUSTED, msg)
    msg = f"handoff commit failed after {ctx.cfg.max_repair_rounds} rounds: {ctx.result.commit}"
    _cfg.abort(_cfg.StopReason.REPAIR_EXHAUSTED, msg)


def _run_pre_coherence_kic(ctx: Stage3Inputs) -> None:
    kic = ctx.bridge.knowledge_integrity_check()
    ctx.result.kic = kic
    refusals = int(kic.get("refusalCount") or 0)
    ok = bool(kic.get("ok")) and refusals == 0
    _cfg.emit_pipeline_event(
        getattr(ctx.cfg, "event_sink", None),
        "gate_checked",
        gate="knowledge_integrity_check",
        ok=ok,
        refusals=refusals,
        reports=int(kic.get("reportCount") or 0),
    )
    if not ok:
        _cfg.abort(
            _cfg.StopReason.MQC_REPAIR_EXHAUSTED,
            f"pre-coherence KIC failed (refusals={refusals}): {kic}",
        )


def run_stage3(ctx: Stage3Inputs) -> Stage3Result:
    _mqc._run_prewrite_alignments(ctx, ctx.draft, enforce_flip_ban=False)
    hp = ctx.cfg.out_dir / "handoff.json"
    write_strict_handoff(hp, ctx.draft, ctx.provenance, ctx.logged_ids)
    dry = ctx.bridge.write_handoff(hp, commit=False)
    ctx.result.dry_run = dry
    if not (dry.get("ok") and dry.get("state") in ("planned", "written")):
        _cl.cleanup_superseded_same_file_hunks(
            ctx.draft, dry, ctx.stage2.same_file_entry_ids, ctx.provenance
        )
        _try_align(ctx, _rej._extract_reply_problems(dry))
    _commit_with_bounded_repair(ctx)
    _rej._refresh_route_index(ctx)
    _mqc._run_mqc_gate(ctx)
    _run_pre_coherence_kic(ctx)
    _run_coherence(ctx)
    ctx.result.allocator_state = ctx.handle_allocator.to_state()
    return ctx.result
