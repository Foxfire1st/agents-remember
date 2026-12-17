"""Target-confined scoped Reviewer MF-* finding repair engine inside the pipeline.

Loads the durable cross-process ``post_mqc_checkpoint.json`` and canonical
``repair_verdict.json``, verifies BOTH live code and live memory trees before any
edit, derives allowed targets strictly from sealed finding descriptions and
verdict references, executes target-confined edits across all three finding
classes (cards/overviews, knowledge/history/OM-6 DPD-* deferrals, route index),
routes Reviewer-directed verdict changes on named ``INV-*`` subjects through
fresh finding-tagged rejudgments (never blind flips or unnamed bypasses), fails
closed on zero net progress (``repair_no_progress``) or off-target edits
(``repair_target_violation``), and renews full MQC (``ready-for-closeout``),
full fresh coherence, ``knowledge_integrity_check`` (0/0), and a fresh checkpoint.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import time
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from agents_remember.application.curation_pipeline.backends.factory import build_backend
from agents_remember.application.curation_pipeline.backends.protocol import CurationModelBackend
from agents_remember.kernel.agentic_settings import load_agentic_settings
from agents_remember.memory_quality.knowledge_validator.rules_overviews import is_overview
from agents_remember.models.knowledge_files.documents import RECORD_DIRECTORIES

from .ar_bridge import InProcessARBridge, extract_structured_mqc_findings
from .assembler import (
    CallOrigin,
    DispositionFlipRecord,
    HandoffDraft,
    ProvenanceLedger,
    write_strict_handoff,
)
from .batching import BatchModelClient
from .card_editor import (
    relocate_overview_r80_7_citations,
    requires_targeted_edits,
    resolve_confined_card_path,
)
from .config import MODEL_STOP_WORDS, HarnessAbort, PipelineConfig, StopReason, emit_pipeline_event
from .lease import TerminationRequested
from .orchestrator import CurationRunResult, OutputPaths, _finalize_repair_run, _FinalizeState
from .post_mqc_checkpoint import (
    CheckpointBuildInputs,
    PostMqcCheckpoint,
    build_post_mqc_checkpoint,
    capture_live_tree,
    load_post_mqc_checkpoint,
    restore_stage_objects,
    verify_checkpoint_live_trees,
    write_post_mqc_checkpoint,
)
from .prompts import (
    build_system_contract,
    compact_json,
    sanitize_prompt_text,
    sanitize_prompt_value,
)
from .stage1_card_repair import (
    _read_card_pair_bytes,
    _sidecar_unresolved_targets,
    citation_fix_clean,
    validate_card_decision,
)
from .stage3_coherence import _run_coherence
from .stage3_mqc import (
    _check_mqc,
    _check_patch_record_keys,
    _commit_mqc_incremental,
    _incremental_draft,
    _load_committed_records,
    _promote_staged_mqc_state,
    _quality_eligible,
    _run_prewrite_alignments,
)
from .stage3_rejudge import (
    Stage3Result,
    _execute_rejudgments,
    _refresh_route_index,
    _Stage3Context,
)
from .stage3_repair_scope import (
    RepairTargetScope,
    RepairVerdictSpec,
    capture_memory_bytes_snapshot,
    check_merged_work_confinement,
    check_patch_target_confinement,
    derive_repair_target_scope,
    load_repair_verdict_spec,
    restore_memory_bytes_snapshot,
    verify_memory_diff_confinement,
)


@dataclass(frozen=True, slots=True)
class _RepairEnv:
    cfg: PipelineConfig
    verdict: RepairVerdictSpec
    checkpoint: PostMqcCheckpoint
    scope: RepairTargetScope
    ctx: _Stage3Context
    pre_snapshot: Mapping[str, bytes]
    pre_bytes: Mapping[str, bytes]
    pre_kic_reports: Counter[tuple[str, str, str, str]]
    pre_memory_tree: str
    phases: dict[str, Any]
    result: CurationRunResult


def _build_scoped_card_repair_prompt(env: _RepairEnv, *, prior_refusal: str | None = None) -> str:
    cards: list[dict[str, Any]] = []
    for card_rel in sorted(env.scope.allowed_cards):
        target = resolve_confined_card_path(env.cfg.memory_root, card_rel)
        existing = target.read_text(encoding="utf-8") if target.is_file() else None
        src_rel = card_rel.removeprefix("onboarding/").removesuffix(".md")
        cards.append(
            {
                "id": card_rel,
                "card_rel": card_rel,
                "must_use_targeted_hunks": requires_targeted_edits(existing),
                "existing_markdown": existing,
                "source_diff": env.ctx.stage0.file_diffs.get(src_rel, ""),
            }
        )
    payload = sanitize_prompt_value(
        {
            "repair_round": env.verdict.repair_round,
            "sealed_findings": [
                {"findingId": f.finding_id, "description": f.description}
                for f in env.verdict.sealed_findings
            ],
            "verdict_excerpts": list(env.scope.verdict_excerpts),
            "allowed_cards": sorted(env.scope.allowed_cards),
            "cards": cards,
        },
        strip_roots=env.ctx.strip_roots,
    )
    refusal_line = (
        f"\nPREVIOUS CARD REPAIR REFUSED: {prior_refusal}\nFix and return valid JSON.\n"
        if prior_refusal
        else ""
    )
    return (
        f"=== STAGE 3 REVIEWER REPAIR: CARDS (ROUND {env.verdict.repair_round}) ===\n"
        "You may edit ONLY cards listed in `allowed_cards`. Off-target edits are refused.\n"
        'Return ONE JSON object: {"items": [{"id": "<card_rel>", "action": "keep"|"edit", '
        '"full_markdown": "<for <=40KB cards>", "targeted_hunks": [{"find": "...", "replace": "..."}], '
        '"withdrawn_refs": [], "reasoning": "..."}]}\n'
        f"{refusal_line}"
        f"--- INPUTS ---\n{compact_json(payload)}\n"
    )


def _restore_card_pair(
    memory_root: Path, card_rel: str, saved: tuple[bytes | None, bytes | None]
) -> None:
    md_path = resolve_confined_card_path(memory_root, card_rel)
    sidecar_path = md_path.with_suffix(".json")
    md_bytes, sidecar_bytes = saved
    if md_bytes is None:
        md_path.unlink(missing_ok=True)
    else:
        md_path.write_bytes(md_bytes)
    if sidecar_bytes is None:
        sidecar_path.unlink(missing_ok=True)
    else:
        sidecar_path.write_bytes(sidecar_bytes)


def _apply_one_scoped_card_edit(env: _RepairEnv, decision: Mapping[str, Any]) -> str | None:
    card_rel = str(decision.get("id") or "").strip()
    if not card_rel:
        return None
    if card_rel not in env.scope.allowed_cards:
        raise HarnessAbort(
            StopReason.REPAIR_TARGET_VIOLATION,
            f"card repair targeted off-scope card {card_rel!r} "
            f"(allowed: {sorted(env.scope.allowed_cards)})",
        )
    target = resolve_confined_card_path(env.cfg.memory_root, card_rel)
    existing = target.read_text(encoding="utf-8") if target.is_file() else None
    outcome = validate_card_decision(existing, decision, code_root=env.cfg.code_root)
    if not outcome.ok:
        raise HarnessAbort(
            StopReason.REPAIR_EXHAUSTED,
            f"scoped card repair invalid for {card_rel}: {outcome.error}",
        )
    if not outcome.changed or outcome.updated_text is None:
        return None
    saved = _read_card_pair_bytes(env.cfg.memory_root, card_rel)
    before_unresolved = _sidecar_unresolved_targets(env.cfg.memory_root, card_rel)
    text = outcome.updated_text
    if is_overview(card_rel):
        text, _ = relocate_overview_r80_7_citations(text)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    doc_rel = card_rel.removeprefix("onboarding/")
    fix_reply = env.ctx.bridge.citation_fix(documents=[doc_rel], dry_run=False)
    after_unresolved = _sidecar_unresolved_targets(env.cfg.memory_root, card_rel)
    new_unresolved = after_unresolved - before_unresolved
    if not citation_fix_clean(fix_reply) or new_unresolved:
        _restore_card_pair(env.cfg.memory_root, card_rel, saved)
        raise HarnessAbort(
            StopReason.REPAIR_EXHAUSTED,
            f"scoped card repair for {card_rel} failed citation_fix or increased unresolved "
            f"targets ({sorted(new_unresolved)})",
        )
    if card_rel not in env.ctx.stage1.edited_cards:
        env.ctx.stage1.edited_cards.append(card_rel)
    return card_rel


def _apply_scoped_card_items(env: _RepairEnv, items: Any) -> list[str]:
    if not isinstance(items, list):
        return []
    edited: list[str] = []
    for decision in items:
        if isinstance(decision, Mapping) and (
            changed := _apply_one_scoped_card_edit(env, decision)
        ):
            edited.append(changed)
    return edited


def _run_scoped_card_repairs(env: _RepairEnv) -> list[str]:
    if not env.scope.needs_card_repair or not env.scope.allowed_cards:
        return []
    prompt = _build_scoped_card_repair_prompt(env)
    call = env.ctx.client.call_json(
        phase="stage3_review_repair_cards",
        slice_label=f"round_{env.verdict.repair_round}",
        user_prompt=prompt,
        use_shared_prefix=False,
    )
    try:
        return _apply_scoped_card_items(env, call.parsed_json.get("items"))
    except HarnessAbort as err:
        if err.stop_reason != StopReason.REPAIR_EXHAUSTED:
            raise
        env.ctx.client.telemetry.item_reasks += 1
        reask = env.ctx.client.call_json(
            phase="stage3_review_repair_cards_reask",
            slice_label=f"round_{env.verdict.repair_round}_reask",
            user_prompt=_build_scoped_card_repair_prompt(env, prior_refusal=err.detail),
            use_shared_prefix=False,
        )
        return _apply_scoped_card_items(env, reask.parsed_json.get("items"))


def _build_scoped_knowledge_repair_prompt(
    env: _RepairEnv,
    *,
    extra_problems: list[Any] | None = None,
    prior_refusal: str | None = None,
) -> str:
    target_blob = " ".join(sorted(env.scope.allowed_record_ids))
    affected_records = _load_committed_records(env.cfg.memory_root, target_blob)
    affected_history = [
        h
        for h in env.ctx.draft.history
        if str(h.get("subject") or "").strip() in env.scope.allowed_record_ids
    ]
    payload: dict[str, Any] = {
        "repair_round": env.verdict.repair_round,
        "sealed_findings": [
            {"findingId": f.finding_id, "description": f.description}
            for f in env.verdict.sealed_findings
        ],
        "verdict_excerpts": list(env.scope.verdict_excerpts),
        "allowed_record_ids": sorted(env.scope.allowed_record_ids),
        "allowed_rejudgment_subjects": dict(env.scope.allowed_rejudgment_subjects),
        "affected": {"records": affected_records, "history": affected_history},
        "context": {
            "leaf_id": env.ctx.stage0.leaf_id,
            "verified_tests": env.ctx.stage0.verified_test_nodeids,
        },
    }
    if extra_problems:
        payload["mqc_problems"] = extra_problems
    clean = sanitize_prompt_value(payload, strip_roots=env.ctx.strip_roots)
    clean_refusal = (
        sanitize_prompt_text(prior_refusal, strip_roots=env.ctx.strip_roots)
        if prior_refusal
        else ""
    )
    refusal_line = (
        f"\nPREVIOUS PATCH REFUSED: {clean_refusal}\nFix and return valid JSON.\n"
        if clean_refusal
        else ""
    )
    return (
        f"=== STAGE 3 REVIEWER REPAIR: KNOWLEDGE & HISTORY (ROUND {env.verdict.repair_round}) ===\n"
        "You may touch ONLY record IDs and subjects in `allowed_record_ids`.\n"
        "Only modify or rejudge a record if the Reviewer finding explicitly reports a defect in "
        "that knowledge record. If a record ID (e.g. INV-*) is only cited as cross-reference or "
        "comparison for an onboarding-card defect, return {} and leave knowledge untouched.\n"
        "Return ONE JSON repair patch object with optional list keys:\n"
        '{"upsert_entries": [...], "upsert_records": [...], "upsert_history": [...], '
        '"remove_entry_ids": [...], "remove_record_keys": [...], '
        '"remove_history_subjects": [...], '
        '"request_fresh_rejudgment_subjects": [{"subject": "INV-...", "trigger": "..."}]}\n'
        "For Reviewer-directed verdict changes on a named subject in `allowed_rejudgment_subjects`, "
        "request a fresh rejudgment under `request_fresh_rejudgment_subjects` (NEVER blindly flip "
        "a disposition and NEVER request rejudgment of an unnamed subject).\n"
        "For OM-6 DPD-* deferrals/confirmations, update the DPD-* record via `upsert_records` "
        "(when confirming) and/or emit its RecordRow via `upsert_history`.\n"
        "Never place 'onboarding:...' or history subjects in `upsert_records` (use "
        "`upsert_history` for history rows; onboarding cards are edited in card repair).\n"
        f"{refusal_line}"
        f"--- INPUTS ---\n{compact_json(clean)}\n"
    )


def _tag_finding_rejudgments(
    requests: list[dict[str, str]],
    scope: RepairTargetScope,
) -> list[dict[str, str]]:
    tagged: list[dict[str, str]] = []
    for req in requests:
        subj = str(req.get("subject") or "").strip()
        finding_id = scope.allowed_rejudgment_subjects.get(subj)
        if not finding_id:
            raise HarnessAbort(
                StopReason.REPAIR_TARGET_VIOLATION,
                f"rejudgment requested for unnamed subject {subj!r} "
                f"(allowed: {sorted(scope.allowed_rejudgment_subjects)})",
            )
        raw_trigger = str(req.get("trigger") or "reviewer_directed").strip()
        tagged_trigger = (
            raw_trigger
            if raw_trigger.startswith(f"reviewer_finding:{finding_id}:")
            else f"reviewer_finding:{finding_id}:{raw_trigger}"
        )
        tagged.append({"subject": subj, "trigger": tagged_trigger})
    return tagged


def _authorize_named_non_invariant_updates(
    patch: Mapping[str, Any],
    scope: RepairTargetScope,
    staged_prov: ProvenanceLedger,
    origin: CallOrigin,
) -> None:
    """Permit Reviewer-directed disposition transitions on explicitly named non-INV records (e.g. OM-6 DPD-*)."""
    for row in patch.get("upsert_history") or ():
        if not isinstance(row, Mapping):
            continue
        subj = str(row.get("subject") or "").strip()
        new_disp = str(row.get("disposition") or "").strip().lower()
        if not subj or subj.startswith("INV-") or not new_disp:
            continue
        finding_id = scope.allowed_record_findings.get(subj)
        if not finding_id:
            continue
        old_disp = staged_prov.baseline_dispositions.get(subj, "")
        if old_disp and old_disp != new_disp:
            staged_prov.record_flip(
                DispositionFlipRecord(
                    "stage3_review_repair_knowledge",
                    subj,
                    old_disp,
                    new_disp,
                    f"reviewer_finding:{finding_id}:record_repair",
                    origin.call_id,
                    origin.prompt_sha256,
                )
            )


def _clone_staged_context(ctx: _Stage3Context) -> _Stage3Context:
    staged_prov = ProvenanceLedger(
        items=list(ctx.provenance.items),
        disposition_flips=list(ctx.provenance.disposition_flips),
        deterministic_alignments=list(ctx.provenance.deterministic_alignments),
        baseline_dispositions=dict(ctx.provenance.baseline_dispositions),
        started_at=ctx.provenance.started_at,
    )
    return replace(
        ctx,
        draft=copy.deepcopy(ctx.draft),
        provenance=staged_prov,
        stage2=replace(ctx.stage2, invariant_outcomes=copy.deepcopy(ctx.stage2.invariant_outcomes)),
    )


def _merge_rejudged_into_incremental(
    inc: HandoffDraft,
    rejudged: tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]],
) -> None:
    rejudged_rows, rejudged_recs, rejudged_entries = rejudged
    for entry in rejudged_entries:
        inc.upsert_entry(entry)
    for row in rejudged_rows:
        inc.upsert_history(row, allow_disposition_change=True)
    for rec in rejudged_recs:
        inc.upsert_record(rec)


def _commit_staged_incremental(
    env: _RepairEnv,
    staged_ctx: _Stage3Context,
    inc: HandoffDraft,
    origin: CallOrigin,
    problems: list[Any],
) -> list[Any]:
    ctx = env.ctx
    orig_align_len = len(ctx.provenance.deterministic_alignments)
    post_flips = _run_prewrite_alignments(staged_ctx, inc, problems, enforce_flip_ban=True)
    if post_flips:
        raise HarnessAbort(
            StopReason.REPAIR_TARGET_VIOLATION,
            f"scoped repair post-alignment flips blocked: {post_flips}",
        )
    merged_violations = check_merged_work_confinement(
        inc.entries, inc.records, inc.history, env.scope
    )
    if merged_violations:
        raise HarnessAbort(
            StopReason.REPAIR_TARGET_VIOLATION,
            "scoped repair merged work violated target confinement before commit: "
            + "; ".join(merged_violations),
        )
    probs = _commit_mqc_incremental(
        staged_ctx, inc, env.verdict.repair_round, call_id=origin.call_id
    )
    ctx.provenance.deterministic_alignments.extend(
        staged_ctx.provenance.deterministic_alignments[orig_align_len:]
    )
    if probs:
        return probs
    _promote_staged_mqc_state(ctx, staged_ctx)
    return []


def _apply_and_commit_scoped_patch(
    env: _RepairEnv,
    patch: Mapping[str, Any],
    origin: CallOrigin,
    problems: list[Any],
) -> list[Any]:
    from .assembler import apply_repair_patch_guarded  # noqa: PLC0415

    staged_ctx = _clone_staged_context(env.ctx)
    _authorize_named_non_invariant_updates(patch, env.scope, staged_ctx.provenance, origin)
    applied = apply_repair_patch_guarded(staged_ctx.draft, patch, staged_ctx.provenance, origin)
    unnamed = [
        (s, o, n)
        for s, o, n in applied.unauthorized_flips
        if s not in env.scope.allowed_rejudgment_subjects
    ]
    if unnamed:
        raise HarnessAbort(
            StopReason.REPAIR_TARGET_VIOLATION,
            f"scoped repair attempted unauthorized disposition flip on unnamed subject(s): {unnamed}",
        )
    tagged = _tag_finding_rejudgments(applied.requested_rejudgments, env.scope)
    rejudged = _execute_rejudgments(staged_ctx, tagged, env.verdict.repair_round)
    inc = _incremental_draft(patch) if applied.applied else HandoffDraft()
    _merge_rejudged_into_incremental(inc, rejudged)
    if not (inc.entries or inc.records or inc.history):
        return [{"where": "patch", "message": e} for e in applied.schema_errors]
    return _commit_staged_incremental(env, staged_ctx, inc, origin, problems)


_SHAPE_WHERE_RE = re.compile(r"^(?:upsert_)?(entries|history)\[(\d+)\](.*)$")
_GOT_SUFFIX_RE = re.compile(r"\s*\(got\s+[A-Za-z0-9_]+=.*\)$")

_FIELD_SHAPE_GUIDANCE: tuple[tuple[str, str, str], ...] = (
    (
        "'target' is a list",
        "target",
        "'target' must be a JSON array, even for a single target. "
        'Example: "target": [{"path": "relative/file.py", "locator": {"kind": "file"}}]. '
        "Preserve the authorized path and locator.",
    ),
    (
        "'evidence' is text or a list of text",
        "evidence",
        "'evidence' must be a JSON string or a JSON array of strings.",
    ),
    (
        "'ref' is an object",
        "ref",
        "'ref' must be a JSON object naming one row, invariant, or record reference.",
    ),
    (
        "'because' is a list",
        "because",
        "'because' must be a JSON array of decision IDs or requirement objects "
        '(for example ["DEC-..."]), never a bare string.',
    ),
    (
        "'considered' is a list",
        "considered",
        "'considered' must be a JSON array of non-blank family ID strings.",
    ),
    (
        "'proofs' is a list",
        "proofs",
        '\'proofs\' must be a JSON array of proof objects ({"test": ..., "facet": ...}).',
    ),
    (
        "'repoint' is a list",
        "repoint",
        '\'repoint\' must be a JSON array of repoint objects ({"link": ..., "path": ..., "locator": ...}).',
    ),
    (
        "'deferralIds' is a non-empty list",
        "deferralIds",
        "'deferralIds' must be a non-empty JSON array of deferral ID strings (\"DFR-...\").",
    ),
    (
        "replace_evidence is a boolean",
        "replace_evidence",
        "'replace_evidence' must be a JSON boolean (true or false).",
    ),
)


_JSON_TYPE_KINDS: tuple[tuple[type | tuple[type, ...], str], ...] = (
    (bool, "boolean"),
    ((int, float), "number"),
    (str, "string"),
    (Mapping, "object"),
    (list, "array"),
)


def _json_value_kind(value: Any) -> str | None:
    if value is None:
        return "null"
    for typ, label in _JSON_TYPE_KINDS:
        if isinstance(value, typ):
            return label
    return None


def _lookup_submitted_item(
    patch: Mapping[str, Any] | None,
    raw_where: str,
) -> tuple[str, Mapping[str, Any] | None]:
    match = _SHAPE_WHERE_RE.match(raw_where)
    if not match:
        return raw_where, None
    section, index_text, suffix = match.group(1), match.group(2), match.group(3)
    display_where = f"upsert_{section}[{index_text}]{suffix}"
    if not isinstance(patch, Mapping):
        return display_where, None
    items = [item for item in (patch.get(f"upsert_{section}") or ()) if isinstance(item, Mapping)]
    idx = int(index_text) - 1
    item = items[idx] if 0 <= idx < len(items) else None
    if item is not None and "(" not in display_where:
        ident = str(item.get("id") or item.get("subject") or "").strip()
        if ident:
            display_where = f"upsert_{section}[{index_text}] ({ident}){suffix}"
    return display_where, item


def _format_one_scoped_record_error(
    error: Mapping[str, Any],
    patch: Mapping[str, Any] | None,
) -> str:
    raw_where = str(error.get("where") or "").strip()
    message = str(error.get("message") or "").strip()
    display_where, item = _lookup_submitted_item(patch, raw_where)
    subject = str(error.get("subject") or "").strip()
    if display_where and subject and "(" not in display_where:
        display_where = f"{display_where} ({subject})"
    for prefix, field, guidance in _FIELD_SHAPE_GUIDANCE:
        if message.startswith(prefix):
            observed = _json_value_kind(item[field]) if item is not None and field in item else None
            if observed is None:
                obs_clause = ""
            elif observed == "null":
                obs_clause = " Received null."
            else:
                article = "an" if observed in {"object", "array"} else "a"
                obs_clause = f" Received {article} {observed}."
            body = f"{guidance}{obs_clause}"
            return f"{display_where}: {body}" if display_where else body
    cleaned = _GOT_SUFFIX_RE.sub("", message).replace(" | ", " or ").strip()
    if display_where and not cleaned.startswith(display_where):
        return f"{display_where}: {cleaned}" if cleaned else display_where
    return cleaned


def _format_scoped_record_errors(
    errors: Sequence[Mapping[str, Any]],
    patch: Mapping[str, Any] | None,
    *,
    strip_roots: Sequence[str] = (),
) -> str:
    parts = [
        rendered for err in errors if (rendered := _format_one_scoped_record_error(err, patch))
    ]
    return sanitize_prompt_text("; ".join(parts), strip_roots=strip_roots)


def _check_scoped_record_errors(patch: Mapping[str, Any]) -> list[dict[str, str]]:
    errors = _check_patch_record_keys(patch)
    bad_kinds = [
        (idx, kind)
        for idx, rec in enumerate(patch.get("upsert_records") or ())
        if isinstance(rec, Mapping)
        and (kind := str(rec.get("kind") or "").strip())
        and kind not in RECORD_DIRECTORIES
    ]
    errors.extend(
        {
            "where": f"upsert_records[{idx}]",
            "message": f"invalid record kind {kind!r}; allowed kinds are {sorted(RECORD_DIRECTORIES)}",
        }
        for idx, kind in bad_kinds
    )
    return errors


def _call_confined_scoped_patch(
    env: _RepairEnv,
    *,
    phase: str,
    slice_label: str,
    extra_problems: list[Any] | None = None,
    prior_refusal: str | None = None,
) -> Any:
    call = env.ctx.client.call_json(
        phase=phase,
        slice_label=slice_label,
        user_prompt=_build_scoped_knowledge_repair_prompt(
            env, extra_problems=extra_problems, prior_refusal=prior_refusal
        ),
        use_shared_prefix=False,
    )
    confinement_errs = check_patch_target_confinement(
        call.parsed_json, env.scope, draft_entries=env.ctx.draft.entries
    )
    if confinement_errs:
        raise HarnessAbort(
            StopReason.REPAIR_TARGET_VIOLATION,
            "scoped repair patch violated target confinement: " + "; ".join(confinement_errs),
        )
    return call


def _run_scoped_knowledge_patch(
    env: _RepairEnv,
    *,
    slice_label: str,
    extra_problems: list[Any] | None = None,
) -> list[Any]:
    call = _call_confined_scoped_patch(
        env,
        phase="stage3_review_repair_knowledge",
        slice_label=slice_label,
        extra_problems=extra_problems,
    )
    key_errors = _check_scoped_record_errors(call.parsed_json)
    if key_errors:
        env.ctx.client.telemetry.item_reasks += 1
        err_msg = _format_scoped_record_errors(
            key_errors, call.parsed_json, strip_roots=env.ctx.strip_roots
        )
        call = _call_confined_scoped_patch(
            env,
            phase="stage3_review_repair_knowledge_reask",
            slice_label=f"{slice_label}_reask",
            extra_problems=extra_problems,
            prior_refusal=err_msg,
        )
        key_errors = _check_scoped_record_errors(call.parsed_json)
        if key_errors:
            final_err = _format_scoped_record_errors(
                key_errors, call.parsed_json, strip_roots=env.ctx.strip_roots
            )
            raise HarnessAbort(
                StopReason.REPAIR_EXHAUSTED,
                f"scoped repair patch schema invalid after reask: {final_err}",
            )
    origin = CallOrigin(
        call.call_id, "stage3_review_repair_knowledge", call.prompt_sha256, call.reasoning_text
    )
    return _apply_and_commit_scoped_patch(env, call.parsed_json, origin, extra_problems or [])


def _ensure_post_repair_mqc(env: _RepairEnv) -> None:
    ctx = env.ctx
    mqc = _check_mqc(ctx)
    for mqc_round in range(1, max(1, ctx.cfg.max_repair_rounds) + 1):
        if _quality_eligible(mqc):
            return
        findings = extract_structured_mqc_findings(mqc)
        if not findings:
            break
        _run_scoped_knowledge_patch(
            env,
            slice_label=f"r{env.verdict.repair_round}_mqc_{mqc_round}",
            extra_problems=findings,
        )
        mqc = _check_mqc(ctx)
    if not _quality_eligible(mqc):
        raise HarnessAbort(
            StopReason.MQC_REPAIR_EXHAUSTED,
            f"post-repair memory_quality_check not ready-for-closeout: "
            f"blocking={mqc.get('blockingCount')}, status={mqc.get('qualityChecklistStatus')}",
        )


def _kic_report_identities(integrity: Mapping[str, Any]) -> Counter[tuple[str, str, str, str]]:
    counts: Counter[tuple[str, str, str, str]] = Counter()
    for item in integrity.get("violations") or ():
        if not isinstance(item, Mapping):
            continue
        counts[
            (
                str(item.get("rule") or item.get("code") or ""),
                str(item.get("path") or item.get("where") or ""),
                str(item.get("field") or ""),
                str(item.get("message") or ""),
            )
        ] += 1
    return counts


def _assert_post_repair_integrity(env: _RepairEnv) -> None:
    integrity = env.ctx.bridge.knowledge_integrity_check()
    refusals = int(integrity.get("refusalCount") or 0)
    reports = int(integrity.get("reportCount") or 0)
    post_counts = _kic_report_identities(integrity)
    new_report_count = sum((post_counts - env.pre_kic_reports).values())
    env.phases["knowledge_integrity_check"] = {
        "ok": integrity.get("ok"),
        "refusalCount": refusals,
        "reportCount": reports,
        "newReportCount": new_report_count,
    }
    passed = bool(integrity.get("ok") and refusals == 0 and new_report_count == 0)
    emit_pipeline_event(
        getattr(env.cfg, "event_sink", None),
        "gate_checked",
        gate="knowledge_integrity_check",
        ok=passed,
        refusalCount=refusals,
        reportCount=reports,
        newReportCount=new_report_count,
    )
    if not passed:
        raise HarnessAbort(
            StopReason.MQC_REPAIR_EXHAUSTED,
            f"post-repair knowledge_integrity_check failed "
            f"(refusals={refusals}, reports={reports}, new_reports={new_report_count})",
        )


def _renew_mqc_coherence_and_integrity(env: _RepairEnv) -> None:
    _emit_repair(env, "stage_started", stage="repair_renewal")
    _ensure_post_repair_mqc(env)
    _run_coherence(env.ctx, attempt_round=env.verdict.repair_round)
    _assert_post_repair_integrity(env)
    _emit_repair(env, "stage_completed", stage="repair_renewal", ok=True)


def _emit_repair(env: _RepairEnv, kind: str, **fields: Any) -> None:
    emit_pipeline_event(
        getattr(env.cfg, "event_sink", None), kind, runId=env.result.run_id, **fields
    )


def _execute_scoped_repair(env: _RepairEnv) -> None:
    _emit_repair(
        env,
        "round_started",
        round=env.verdict.repair_round,
        findings=list(env.verdict.remaining_finding_ids),
    )
    _emit_repair(env, "stage_started", stage="repair_edits")
    edited_cards = _run_scoped_card_repairs(env)
    knowledge_problems: list[Any] = []
    if env.scope.needs_knowledge_repair and env.scope.allowed_record_ids:
        knowledge_problems = _run_scoped_knowledge_patch(
            env, slice_label=f"round_{env.verdict.repair_round}"
        )
        if knowledge_problems:
            raise HarnessAbort(
                StopReason.REPAIR_EXHAUSTED,
                f"scoped knowledge repair commit refused: {knowledge_problems[:3]}",
            )
    if env.scope.needs_route_index or edited_cards:
        _refresh_route_index(env.ctx)

    off_target = verify_memory_diff_confinement(
        env.cfg.memory_root, env.pre_snapshot, env.scope, leaf_id=env.checkpoint.leaf_id
    )
    if off_target:
        raise HarnessAbort(
            StopReason.REPAIR_TARGET_VIOLATION,
            f"scoped repair modified off-target memory files: {off_target}",
        )

    post_repair_tree = capture_live_tree(env.cfg.memory_root)
    if post_repair_tree == env.pre_memory_tree:
        raise HarnessAbort(
            StopReason.REPAIR_NO_PROGRESS,
            "scoped Reviewer MF-* repair produced zero net change on the memory tree; "
            "refusing to re-submit an unchanged candidate",
        )

    _emit_repair(env, "stage_completed", stage="repair_edits", ok=True)
    _renew_mqc_coherence_and_integrity(env)

    post_renew_off_target = verify_memory_diff_confinement(
        env.cfg.memory_root, env.pre_snapshot, env.scope, leaf_id=env.checkpoint.leaf_id
    )
    if post_renew_off_target:
        raise HarnessAbort(
            StopReason.REPAIR_TARGET_VIOLATION,
            f"post-repair renewal modified off-target memory files: {post_renew_off_target}",
        )

    final_code_tree = capture_live_tree(env.cfg.code_root)
    final_memory_tree = capture_live_tree(env.cfg.memory_root)
    if final_memory_tree == env.pre_memory_tree:
        raise HarnessAbort(
            StopReason.REPAIR_NO_PROGRESS,
            "post-repair memory tree matches pre-repair candidate tree (zero net progress)",
        )

    write_strict_handoff(
        env.ctx.result.handoff_path, env.ctx.draft, env.ctx.provenance, env.ctx.logged_ids
    )
    next_ckpt = build_post_mqc_checkpoint(
        CheckpointBuildInputs(
            round_num=env.verdict.repair_round,
            run_id=env.result.run_id,
            contract_path=env.cfg.contract_path,
            code_root=env.cfg.code_root,
            memory_root=env.cfg.memory_root,
            stage0=env.ctx.stage0,
            stage1=env.ctx.stage1,
            stage2=env.ctx.stage2,
            draft=env.ctx.draft,
            provenance=env.ctx.provenance,
            logged_call_ids=sorted(env.ctx.logged_ids),
            stage_summaries={
                "repairRound": env.verdict.repair_round,
                "findingsAddressed": list(env.verdict.remaining_finding_ids),
                "editedCards": edited_cards,
            },
            code_tree_id=final_code_tree,
            memory_tree_id=final_memory_tree,
        )
    )
    env.result.checkpoint_path = write_post_mqc_checkpoint(env.cfg.out_dir, next_ckpt).as_posix()
    env.result.ok = True
    env.result.state = "completed"
    env.result.stop_reason = MODEL_STOP_WORDS[StopReason.CLOSED]
    env.result.detail = (
        f"Scoped Reviewer repair round {env.verdict.repair_round} closed for "
        f"{', '.join(env.verdict.remaining_finding_ids)}."
    )
    env.result.counts = {
        "repairRound": env.verdict.repair_round,
        "findingsAddressed": len(env.verdict.remaining_finding_ids),
        "editedCards": len(edited_cards),
        "coherenceJudgments": env.ctx.result.coherence_judgments,
        "llmCalls": len(env.ctx.client.calls),
        "itemReasks": env.ctx.client.telemetry.item_reasks,
    }


@dataclass(slots=True)
class _RepairRunInit:
    cfg: PipelineConfig
    repair_verdict_path: Path
    bridge: InProcessARBridge
    client: BatchModelClient
    out: OutputPaths
    phases: dict[str, Any]
    result: CurationRunResult
    expected_verdict_sha256: str = ""


def _verify_verdict_digest(path: Path, expected_sha256: str) -> None:
    if not expected_sha256:
        return
    try:
        actual = hashlib.sha256(path.resolve().read_bytes()).hexdigest()
    except OSError as error:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            f"unreadable immutable repair verdict {path}: {error}",
        ) from error
    if actual != expected_sha256:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            f"repair verdict digest mismatch (expected={expected_sha256}, actual={actual})",
        )


def _load_canonical_mem_review_state(
    cfg: PipelineConfig, checkpoint: PostMqcCheckpoint
) -> Mapping[str, Any]:
    coord = cfg.ar.coordination_root
    if coord is None or not checkpoint.task_doc_rel:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            "cannot verify canonical memoryReviewState: missing coordination root or task_doc_rel",
        )
    task_json = coord / "tasks" / cfg.ar.repo_id / checkpoint.task_doc_rel
    try:
        doc = json.loads(task_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            f"cannot read canonical task document {task_json}: {error}",
        ) from error
    mem_state = doc.get("memoryReviewState") if isinstance(doc, Mapping) else None
    if not isinstance(mem_state, Mapping):
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            "canonical memoryReviewState is missing from task document",
        )
    return mem_state


def _verify_canonical_review_alignment(
    cfg: PipelineConfig, checkpoint: PostMqcCheckpoint, verdict: RepairVerdictSpec
) -> None:
    mem_state = _load_canonical_mem_review_state(cfg, checkpoint)
    rounds = mem_state.get("recordedRounds") or []
    latest = rounds[-1] if rounds and isinstance(rounds[-1], Mapping) else None
    if latest is None:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            "canonical memoryReviewState lacks a recorded round for repair",
        )
    actual = (
        str(latest.get("verdict") or "").strip().lower(),
        int(latest.get("round") or 0),
        str(latest.get("memoryTree") or ""),
        str(latest.get("verdictRef") or "").strip(),
        sorted(str(fid).strip() for fid in (mem_state.get("remainingFindingIds") or ())),
    )
    expected = (
        "block",
        verdict.review_round,
        verdict.expected_memory_tree,
        verdict.verdict_ref.strip(),
        sorted(verdict.remaining_finding_ids),
    )
    if actual != expected:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            f"repair verdict drifted from canonical memoryReviewState (actual={actual}, expected={expected})",
        )


def _prepare_repair_env(
    init: _RepairRunInit,
) -> tuple[_RepairEnv, HandoffDraft, ProvenanceLedger, set[str]]:
    cfg = init.cfg
    _verify_verdict_digest(init.repair_verdict_path, init.expected_verdict_sha256)
    verdict = load_repair_verdict_spec(init.repair_verdict_path)
    init.client.call_id_prefix = f"r{verdict.repair_round}-"
    checkpoint = load_post_mqc_checkpoint(verdict.checkpoint_path)
    init.result.leaf_id = checkpoint.leaf_id
    _live_code, live_mem = verify_checkpoint_live_trees(
        checkpoint,
        code_root=cfg.code_root,
        memory_root=cfg.memory_root,
        expected_memory_tree=verdict.expected_memory_tree,
        expected_code_tree=verdict.expected_code_tree,
    )
    _verify_canonical_review_alignment(cfg, checkpoint, verdict)
    stage0, stage1, stage2, draft, provenance, prior_call_ids = restore_stage_objects(checkpoint)
    scope = derive_repair_target_scope(cfg.memory_root, verdict)
    pre_bytes = capture_memory_bytes_snapshot(cfg.memory_root)
    pre_snapshot = {rel: hashlib.sha256(raw).digest() for rel, raw in pre_bytes.items()}
    pre_kic_reports = _kic_report_identities(init.bridge.knowledge_integrity_check())
    ctx = _Stage3Context(
        cfg=cfg,
        stage0=stage0,
        stage1=stage1,
        stage2=stage2,
        bridge=init.bridge,
        client=init.client,
        draft=draft,
        provenance=provenance,
        result=Stage3Result(handoff_path=init.out.handoff),
        prior_logged_call_ids=frozenset(prior_call_ids),
    )
    env = _RepairEnv(
        cfg=cfg,
        verdict=verdict,
        checkpoint=checkpoint,
        scope=scope,
        ctx=ctx,
        pre_snapshot=pre_snapshot,
        pre_bytes=pre_bytes,
        pre_kic_reports=pre_kic_reports,
        pre_memory_tree=live_mem,
        phases=init.phases,
        result=init.result,
    )
    return env, draft, provenance, prior_call_ids


def run_scoped_review_repair(
    cfg: PipelineConfig,
    *,
    repair_verdict_path: Path,
    expected_verdict_sha256: str = "",
    backend: CurationModelBackend | None = None,
    fail_fast: bool = False,
) -> CurationRunResult:
    """Execute one target-confined scoped Reviewer MF-* repair round from a post-MQC checkpoint."""
    run_id = (
        f"curate-repair-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{uuid.uuid4().hex[:8]}"
    )
    out = OutputPaths(cfg.out_dir)
    out.ensure()
    bridge = InProcessARBridge(cfg)
    model_backend = backend or build_backend(
        load_agentic_settings(bridge.runtime.coordination_root, bridge.runtime.workspace_root),
        bridge.runtime,
    )
    client = BatchModelClient(
        backend=model_backend,
        system_prompt=build_system_contract(),
        strip_roots=(str(cfg.code_root), str(cfg.memory_root), str(cfg.out_dir)),
        event_sink=getattr(cfg, "event_sink", None),
    )
    phases: dict[str, Any] = {}
    draft, provenance, prior_call_ids = HandoffDraft(), ProvenanceLedger(), set[str]()
    env: _RepairEnv | None = None
    result = CurationRunResult(
        ok=False,
        state="running",
        stop_reason="",
        run_id=run_id,
        out_dir=cfg.out_dir.as_posix(),
        llm_calls_path=out.llm_calls.as_posix(),
        provenance_path=out.provenance.as_posix(),
        handoff_path=out.handoff.as_posix(),
    )
    try:
        env, draft, provenance, prior_call_ids = _prepare_repair_env(
            _RepairRunInit(
                cfg=cfg,
                repair_verdict_path=repair_verdict_path,
                bridge=bridge,
                client=client,
                out=out,
                phases=phases,
                result=result,
                expected_verdict_sha256=expected_verdict_sha256,
            )
        )
        _execute_scoped_repair(env)
    except HarnessAbort as abort:
        if env is not None:
            restore_memory_bytes_snapshot(cfg.memory_root, env.pre_bytes)
        result.state = "stopped"
        result.stop_reason = MODEL_STOP_WORDS.get(abort.stop_reason, abort.stop_reason.value)
        result.detail = abort.detail
        phases["stop"] = {"reason": abort.stop_reason.value, "detail": abort.detail}
        if fail_fast:
            raise
    except TerminationRequested as exc:
        if env is not None:
            restore_memory_bytes_snapshot(cfg.memory_root, env.pre_bytes)
        result.ok = False
        result.state = "stopped"
        result.stop_reason = "terminated"
        result.detail = str(exc)
        phases["stop"] = {"reason": "TerminationRequested", "detail": str(exc)}
        exc.run_result = result
        raise
    except Exception as exc:
        if env is not None:
            restore_memory_bytes_snapshot(cfg.memory_root, env.pre_bytes)
        result.state = "error"
        result.stop_reason = MODEL_STOP_WORDS[StopReason.BACKEND_ERROR]
        result.detail = f"{type(exc).__name__}: {exc}"
        phases["stop"] = {"reason": type(exc).__name__, "detail": str(exc)}
        raise
    finally:
        result.phases = phases
        _finalize_repair_run(
            _FinalizeState(
                cfg=cfg,
                bridge=bridge,
                backend=model_backend,
                client=client,
                draft=draft,
                provenance=provenance,
                result=result,
                prior_logged_call_ids=frozenset(prior_call_ids),
            ),
            out,
        )
    return result


__all__ = ["run_scoped_review_repair"]
