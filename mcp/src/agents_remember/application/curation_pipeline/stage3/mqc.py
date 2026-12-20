"""Stage 3 MQC gate, patch validation, transactional incremental commit, and R80.7/cover guards."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from agents_remember.application.curation_pipeline.backends.token_gate import count_tokens
from agents_remember.application.knowledge_writer.handoff import read_handoff_shapes
from agents_remember.memory_quality.knowledge_validator.rules_overviews import is_overview
from agents_remember.models.knowledge_files.documents import KNOWLEDGE_ROOT, RECORD_DIRECTORIES
from agents_remember.models.knowledge_files.history import (
    RECORD_ROW_PREFIXES,
    UnexplainedChangeRow,
)
from agents_remember.models.knowledge_files.ids import RECORD_PREFIXES

from ..alignments import (
    align_kb_revision_kept_rows,
    align_unreanchored_moved_rows,
    normalize_history_row_for_handoff,
    normalize_record_for_handoff,
    sanitize_new_record_admission_criteria,
    sanitize_record_for_store,
    sync_attached_invariant_covers,
    sync_family_member_routes,
    validate_history_because,
)
from ..ar_bridge import extract_structured_mqc_findings
from ..assembler import (
    HANDOFF_RECORD_KEYS,
    HANDOFF_ROW_KEYS,
    CallOrigin,
    DispositionFlipRecord,
    HandoffDraft,
    ProvenanceLedger,
    apply_repair_patch_guarded,
    detect_unauthorized_disposition_flips,
    write_strict_handoff,
)
from ..batching import BatchRunTelemetry, DualBoundSpec, pack_batches, run_halving_batches
from ..card_editor import relocate_overview_r80_7_citations, resolve_confined_card_path
from ..config import HarnessAbort, StopReason, emit_pipeline_event
from ..prompts import build_stage3_repair_prompt, refusal_with_got
from ..stage1.cards import citation_fix_clean
from .rejudge import (
    _execute_rejudgments,
    _extract_reply_problems,
    _refresh_route_index,
    _Stage3Context,
    _sync_aligned_moved_outcomes,
)

_INV_ID_RE = re.compile(r"\b(INV-[A-Z0-9]+)\b")
_ADDED_ENTRY_RE = re.compile(r"\badded\s+(ENT-[A-Z0-9-]+)\b")
_MD_PATH_RE = re.compile(r"((?:onboarding/)?[A-Za-z0-9_./-]+\.md)")
_RECORD_DISALLOWED_ROW_KEYS = HANDOFF_ROW_KEYS - HANDOFF_RECORD_KEYS
_PREFIX_TO_SUBDIR: dict[str, str] = {
    prefix: RECORD_DIRECTORIES[kind] for kind, prefix in RECORD_PREFIXES.items()
}
_RECORD_ID_RE = re.compile(rf"\b(?:{'|'.join(sorted(_PREFIX_TO_SUBDIR))})-[A-Z0-9]+\b")
_UNEXPLAINED_DISPOSITIONS = frozenset(UnexplainedChangeRow.dispositions)
_BECAUSE_ALLOWED_PREFIXES = ("INV-", *(f"{p}-" for p in RECORD_ROW_PREFIXES))
_MQC_OUTPUT_TOKENS_PER_FINDING = 250
_INDEXED_REF_RE = re.compile(r"\b(entries|records|history)\[(\d+)\]")


def _dedupe_family_members(rec: dict[str, Any], provenance: ProvenanceLedger) -> dict[str, Any]:
    fields = rec.get("fields")
    if not isinstance(fields, dict) or not isinstance(fields.get("members"), list):
        return rec
    raw = [str(m).strip() for m in fields["members"] if str(m).strip()]
    deduped = list(dict.fromkeys(raw))
    if len(deduped) != len(fields["members"]):
        fields["members"] = deduped
        provenance.deterministic_alignments.append(
            {
                "kind": "dedupe_family_members",
                "record": str(rec.get("id") or rec.get("key") or ""),
            }
        )
    return rec


def _run_prewrite_alignments(
    ctx: _Stage3Context,
    target: HandoffDraft,
    problems: list[Any] | None = None,
    *,
    enforce_flip_ban: bool = False,
) -> list[tuple[str, str, str]]:
    before = target.to_strict_dict() if enforce_flip_ban else {}
    target.records = [
        _dedupe_family_members(
            normalize_record_for_handoff(
                sanitize_record_for_store(
                    r,
                    ctx.cfg.memory_root,
                    fallback_base=ctx.stage2.stored_base_by_id.get(str(r.get("id") or "")),
                ),
                ctx.provenance,
                index_hint=idx,
            ),
            ctx.provenance,
        )
        for idx, r in enumerate(target.records)
    ]
    target.history = [normalize_history_row_for_handoff(h, ctx.provenance) for h in target.history]
    sync_attached_invariant_covers(
        target, ctx.provenance, allow_disposition_flip=not enforce_flip_ban
    )
    sync_family_member_routes(
        target,
        memory_root=ctx.cfg.memory_root,
        code_root=ctx.cfg.code_root,
        provenance=ctx.provenance,
        allow_disposition_flip=not enforce_flip_ban,
    )
    sanitize_new_record_admission_criteria(target, provenance=ctx.provenance)
    align_kb_revision_kept_rows(
        target, problems or [], ctx.provenance, stored_base_by_id=ctx.stage2.stored_base_by_id
    )
    if not enforce_flip_ban:
        return []
    return detect_unauthorized_disposition_flips(
        before,
        target.to_strict_dict(),
        baseline_dispositions=ctx.provenance.baseline_dispositions,
    )


def _run_mqc_gate(ctx: _Stage3Context) -> None:
    mqc = _check_mqc(ctx)
    if _quality_eligible(mqc):
        return
    if _try_r80_7_relocation(ctx, mqc) and _quality_eligible(_check_mqc(ctx)):
        return
    if _try_added_covers_guard(ctx, ctx.result.mqc) and _quality_eligible(_check_mqc(ctx)):
        return
    prior_refusals: list[Any] = []
    for round_num in range(1, ctx.cfg.max_repair_rounds + 1):
        ctx.result.mqc_repair_rounds = round_num
        prior_refusals = _run_one_mqc_repair_round(ctx, ctx.result.mqc, round_num, prior_refusals)
        if _quality_eligible(_check_mqc(ctx)):
            return
    raise HarnessAbort(
        StopReason.MQC_REPAIR_EXHAUSTED,
        f"memory_quality_check still blocking after {ctx.cfg.max_repair_rounds} rounds",
    )


def _check_mqc(ctx: _Stage3Context) -> dict[str, Any]:
    mqc = ctx.bridge.memory_quality_check()
    ctx.result.mqc = mqc
    emit_pipeline_event(
        getattr(ctx.cfg, "event_sink", None),
        "gate_checked",
        gate="memory_quality_check",
        ok=_quality_eligible(mqc),
        blockingCount=int(mqc.get("blockingCount") or 0),
        status=str(mqc.get("qualityChecklistStatus") or ""),
    )
    return mqc


def _undefined_handoff_handles(value: Any, defined: set[str]) -> list[str]:
    found: list[str] = []
    if isinstance(value, str):
        if value.startswith("handoff:") and value not in defined:
            found.append(value)
    elif isinstance(value, Mapping):
        for v in value.values():
            found.extend(_undefined_handoff_handles(v, defined))
    elif isinstance(value, list):
        for item in value:
            found.extend(_undefined_handoff_handles(item, defined))
    return list(dict.fromkeys(found))


def _check_patch_record_keys(patch: Mapping[str, Any]) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    defined_handles = {
        f"handoff:{eid}"
        for entry in (patch.get("upsert_entries") or ())
        if isinstance(entry, Mapping) and (eid := str(entry.get("id") or "").strip())
    }
    for idx, rec in enumerate(patch.get("upsert_records") or (), start=1):
        if not isinstance(rec, Mapping):
            continue
        rid = str(rec.get("id") or rec.get("key") or f"upsert_records[{idx}]")
        bad = sorted(k for k in rec if k in _RECORD_DISALLOWED_ROW_KEYS)
        if bad:
            errors.append(
                {
                    "where": f"upsert_records[{idx}]",
                    "subject": rid,
                    "message": (
                        f"upsert_records[{idx}] ({rid}) carries history-only key(s) {bad}; "
                        "move them to upsert_history (do not emit upsert_records for "
                        "touched_record)"
                    ),
                }
            )
        bad_handles = _undefined_handoff_handles(rec, defined_handles)
        if bad_handles:
            errors.append(
                {
                    "where": f"upsert_records[{idx}]",
                    "subject": rid,
                    "message": (
                        f"upsert_records[{idx}] ({rid}) references undefined pre-commit "
                        f"handle(s) {bad_handles}; use minted record IDs from committed memory "
                        "on disk and close reached_family findings via upsert_history only"
                    ),
                }
            )
    errors.extend(_check_patch_history_rows(patch))
    return errors


def _check_patch_because_errors(patch: Mapping[str, Any]) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = []
    for idx, row in enumerate(patch.get("upsert_history") or (), start=1):
        if not isinstance(row, Mapping) or row.get("because") is None:
            continue
        subj = str(row.get("subject") or "").strip()
        if subj.startswith(_BECAUSE_ALLOWED_PREFIXES):
            if err := validate_history_because(row, subj):
                errors.append({"where": f"upsert_history[{idx}]", "subject": subj, "message": err})
        elif row.get("because"):
            errors.append(
                {
                    "where": f"upsert_history[{idx}]",
                    "subject": subj,
                    "message": refusal_with_got(
                        f"upsert_history[{idx}] ({subj}) carries no 'because' "
                        "(put prose explanations in 'reason')",
                        field="because",
                        value=row.get("because"),
                    ),
                }
            )
    return errors


def _check_patch_history_rows(patch: Mapping[str, Any]) -> list[dict[str, Any]]:
    errors: list[dict[str, Any]] = _check_patch_because_errors(patch)
    raw_history = [r for r in (patch.get("upsert_history") or ()) if isinstance(r, Mapping)]
    for idx, row in enumerate(raw_history, start=1):
        subj = str(row.get("subject") or "").strip()
        disp = str(row.get("disposition") or "").strip().lower()
        if subj.startswith(("hunk:", "file:")) and disp not in _UNEXPLAINED_DISPOSITIONS:
            errors.append(
                {
                    "where": f"upsert_history[{idx}]",
                    "subject": subj,
                    "message": (
                        f"upsert_history[{idx}] ({subj}) has invalid unexplained-change "
                        f"disposition {disp!r}; allowed: {list(UnexplainedChangeRow.dispositions)}"
                    ),
                }
            )
    shape_doc = {
        "entries": [dict(e) for e in (patch.get("upsert_entries") or ()) if isinstance(e, Mapping)],
        "history": [dict(r) for r in raw_history],
    }
    if shape_doc["entries"] or shape_doc["history"]:
        _, problems = read_handoff_shapes(shape_doc)
        for prob in problems:
            errors.append(
                {
                    **prob.to_validation_problem().model_dump(mode="json", exclude_none=True),
                    "where": prob.where,
                }
            )
    return errors


def _commit_mqc_incremental(
    ctx: _Stage3Context, inc: HandoffDraft, round_num: int, *, call_id: str = ""
) -> list[Any]:
    tag = f"r{round_num}_{call_id}" if call_id else f"r{round_num}"
    inc_path = ctx.cfg.out_dir / f"handoff_mqc_{tag}.json"
    write_strict_handoff(inc_path, inc, ctx.provenance, ctx.logged_ids)
    reply = ctx.bridge.write_handoff(inc_path, commit=True)
    if reply.get("ok") and reply.get("state") == "written":
        _refresh_route_index(ctx)
        return []
    probs = _extract_reply_problems(reply)
    aligned_moved = align_unreanchored_moved_rows(inc, probs, ctx.provenance)
    if aligned_moved:
        _sync_aligned_moved_outcomes(ctx, aligned_moved)
    aligned = aligned_moved or align_kb_revision_kept_rows(
        inc, probs, ctx.provenance, stored_base_by_id=ctx.stage2.stored_base_by_id
    )
    if aligned:
        write_strict_handoff(inc_path, inc, ctx.provenance, ctx.logged_ids)
        reply = ctx.bridge.write_handoff(inc_path, commit=True)
        if reply.get("ok") and reply.get("state") == "written":
            _refresh_route_index(ctx)
            return []
        probs = _extract_reply_problems(reply)
    ctx.provenance.deterministic_alignments.append(
        {"kind": "mqc_incremental_write_refused", "round": round_num, "problems": probs[:5]}
    )
    return probs


def _promote_staged_mqc_state(ctx: _Stage3Context, staged: _Stage3Context) -> None:
    ctx.draft.entries[:] = staged.draft.entries
    ctx.draft.records[:] = staged.draft.records
    ctx.draft.history[:] = staged.draft.history
    ctx.provenance.items[:] = staged.provenance.items
    ctx.provenance.disposition_flips[:] = staged.provenance.disposition_flips
    ctx.provenance.baseline_dispositions.clear()
    ctx.provenance.baseline_dispositions.update(staged.provenance.baseline_dispositions)
    ctx.provenance.snapshot_baseline_dispositions(ctx.draft.to_strict_dict())
    ctx.stage2.invariant_outcomes.clear()
    ctx.stage2.invariant_outcomes.update(staged.stage2.invariant_outcomes)


def _stage_and_commit_mqc_patch(
    ctx: _Stage3Context,
    patch: Mapping[str, Any],
    origin: CallOrigin,
    findings: list[Any],
    round_num: int,
) -> list[Any]:
    """Copy-and-promote transactional MQC patch: promote ONLY when incremental commit succeeds."""
    orig_align_len = len(ctx.provenance.deterministic_alignments)
    staged_draft = copy.deepcopy(ctx.draft)
    staged_prov = ProvenanceLedger(
        items=list(ctx.provenance.items),
        disposition_flips=list(ctx.provenance.disposition_flips),
        deterministic_alignments=list(ctx.provenance.deterministic_alignments),
        baseline_dispositions=dict(ctx.provenance.baseline_dispositions),
    )
    staged_outcomes = copy.deepcopy(ctx.stage2.invariant_outcomes)
    staged_ctx = replace(
        ctx,
        draft=staged_draft,
        provenance=staged_prov,
        stage2=replace(ctx.stage2, invariant_outcomes=staged_outcomes),
    )
    applied = apply_repair_patch_guarded(staged_draft, patch, staged_prov, origin)
    rejudged_rows, rejudged_recs, rejudged_entries = _execute_rejudgments(
        staged_ctx, applied.requested_rejudgments, round_num
    )
    inc = _incremental_draft(patch) if applied.applied else HandoffDraft()
    for entry in rejudged_entries:
        inc.upsert_entry(entry)
    for row in rejudged_rows:
        inc.upsert_history(row, allow_disposition_change=True)
    for rec in rejudged_recs:
        inc.upsert_record(rec)
    if not (inc.entries or inc.records or inc.history):
        if applied.unauthorized_flips:
            flips = [
                {
                    "where": "upsert_history",
                    "subject": subj,
                    "message": (
                        f"unauthorized disposition flip {subj}: {old!r} -> {new!r}; "
                        "list subject under request_fresh_rejudgment_subjects instead"
                    ),
                }
                for subj, old, new in applied.unauthorized_flips
            ]
            ctx.provenance.deterministic_alignments.append(
                {"kind": "mqc_patch_unauthorized_flips", "round": round_num, "problems": flips}
            )
            return flips
        if applied.schema_errors:
            return [{"where": "patch", "message": e} for e in applied.schema_errors]
        return []
    post_flips = _run_prewrite_alignments(staged_ctx, inc, findings, enforce_flip_ban=True)
    if post_flips:
        flips = [
            {"where": "patch", "message": f"unauthorized disposition flip {s}: {o}->{n}"}
            for s, o, n in post_flips
        ]
        ctx.provenance.deterministic_alignments.append(
            {"kind": "mqc_patch_unauthorized_flips", "round": round_num, "problems": flips}
        )
        return flips
    probs = _commit_mqc_incremental(staged_ctx, inc, round_num, call_id=origin.call_id)
    ctx.provenance.deterministic_alignments.extend(
        staged_prov.deterministic_alignments[orig_align_len:]
    )
    if probs:
        return probs
    _promote_staged_mqc_state(ctx, staged_ctx)
    return []


def _pack_mqc_finding_batches(
    ctx: _Stage3Context,
    findings: list[dict[str, Any]],
    round_num: int,
    context: Mapping[str, Any],
) -> list[list[dict[str, Any]]]:
    """Pack MQC findings via batching.py's dual-bound packer so large sets never overflow."""
    if not findings:
        return []
    if not hasattr(ctx.client, "prompt_budget"):
        return [findings]
    prompt_budget = ctx.client.prompt_budget
    sys_tok = count_tokens(str(getattr(ctx.client, "system_prompt", "") or ""))
    overhead = sys_tok + count_tokens(
        build_stage3_repair_prompt(
            stage_label="MQC INCREMENTAL REPAIR",
            round_num=round_num,
            payload={"problems": [], "affected": {}, "context": context},
            strip_roots=ctx.strip_roots,
        )
    )
    max_items = max(1, int(getattr(ctx.client, "max_items_per_batch", len(findings))))
    spec = DualBoundSpec(
        prompt_budget=prompt_budget,
        overhead_tokens=overhead,
        max_output_tokens=ctx.client.default_max_tokens,
        est_output_per_item=_MQC_OUTPUT_TOKENS_PER_FINDING,
        max_items_per_batch=max_items,
        label=f"stage3_mqc_repair:round_{round_num}",
    )
    return pack_batches(
        findings,
        render_item=lambda f: json.dumps(
            {
                "problem": f,
                "affected": _select_affected_committed(ctx.cfg.memory_root, ctx.draft, [f]),
            },
            ensure_ascii=False,
        ),
        spec=spec,
    )


def _run_one_mqc_repair_batch(
    ctx: _Stage3Context,
    batch: list[dict[str, Any]],
    round_num: int,
    slice_label: str,
    context: Mapping[str, Any],
) -> list[Any]:
    prompt = build_stage3_repair_prompt(
        stage_label="MQC INCREMENTAL REPAIR",
        round_num=round_num,
        payload={
            "problems": batch,
            "affected": _select_affected_committed(ctx.cfg.memory_root, ctx.draft, batch),
            "context": context,
        },
        strip_roots=ctx.strip_roots,
    )
    call = ctx.client.call_json(
        phase="stage3_mqc_repair",
        slice_label=slice_label,
        user_prompt=prompt,
        use_shared_prefix=False,
    )
    key_errors = _check_patch_record_keys(call.parsed_json)
    if key_errors:
        ctx.provenance.deterministic_alignments.append(
            {"kind": "mqc_patch_record_keys_refused", "round": round_num, "problems": key_errors}
        )
        return key_errors
    origin = CallOrigin(call.call_id, "stage3_mqc_repair", call.prompt_sha256, call.reasoning_text)
    try:
        return _stage_and_commit_mqc_patch(ctx, call.parsed_json, origin, batch, round_num)
    except HarnessAbort as err:
        if err.stop_reason is StopReason.SLICE_OVERFLOW and getattr(err, "overflow_kind", None):
            raise HarnessAbort(err.stop_reason, err.detail) from err
        raise


def _run_one_mqc_repair_round(
    ctx: _Stage3Context,
    mqc: Mapping[str, Any],
    round_num: int,
    prior_refusals: list[Any],
) -> list[Any]:
    findings = extract_structured_mqc_findings(mqc)
    if not findings:
        return []
    context: dict[str, Any] = {
        "leaf_id": ctx.stage0.leaf_id,
        "verified_tests": ctx.stage0.verified_test_nodeids,
    }
    if prior_refusals:
        context["previous_write_refusals"] = list(prior_refusals)
    batches = _pack_mqc_finding_batches(ctx, findings, round_num, context)
    telemetry = getattr(ctx.client, "telemetry", None) or BatchRunTelemetry()
    refusals: list[Any] = []
    for idx, batch in enumerate(batches, start=1):
        label = f"round_{round_num}" if len(batches) == 1 else f"round_{round_num}_b{idx}"
        slice_refusals = run_halving_batches(
            batch,
            lambda sub, sub_label: _run_one_mqc_repair_batch(
                ctx, sub, round_num, sub_label, context
            ),
            telemetry=telemetry,
            label_prefix=label,
        )
        for batch_refusals in slice_refusals:
            refusals.extend(batch_refusals)
    return refusals


def _quality_eligible(mqc: Mapping[str, Any]) -> bool:
    if int(mqc.get("blockingCount") or 0) != 0:
        return False
    gate = mqc.get("knowledgeGateSummary") or mqc.get("knowledgeGate")
    if isinstance(gate, Mapping) and (
        gate.get("state") != "pass"
        or int(gate.get("openItemCount") or 0) != 0
        or int(gate.get("violationCount") or 0) != 0
    ):
        return False
    return (
        str(mqc.get("qualityChecklistStatus") or "") == "ready-for-closeout"
        or mqc.get("ok") is True
    )


def _try_r80_7_relocation(ctx: _Stage3Context, mqc: Mapping[str, Any]) -> bool:
    text = json.dumps(extract_structured_mqc_findings(mqc), ensure_ascii=False)
    relocated: list[str] = []
    for card_rel in dict.fromkeys(p for p in _MD_PATH_RE.findall(text) if is_overview(p)):
        try:
            target = resolve_confined_card_path(ctx.cfg.memory_root, card_rel)
        except ValueError:
            continue
        if target.is_file():
            orig = target.read_text(encoding="utf-8")
            updated, moved = relocate_overview_r80_7_citations(orig)
            if moved > 0 and updated != orig:
                target.write_text(updated, encoding="utf-8")
                relocated.append(card_rel)
    if relocated:
        docs = [p.strip().lstrip("/").removeprefix("onboarding/") for p in relocated]
        reply = ctx.bridge.citation_fix(documents=docs, dry_run=False)
        if not citation_fix_clean(reply):
            ctx.provenance.deterministic_alignments.append(
                {"kind": "r80_7_citation_fix_refused", "documents": docs, "reply": reply}
            )
            return False
        _refresh_route_index(ctx)
    return bool(relocated)


def _try_added_covers_guard(ctx: _Stage3Context, mqc: Mapping[str, Any]) -> bool:
    findings = extract_structured_mqc_findings(mqc)
    open_items = [
        p
        for p in findings
        if isinstance(p, dict) and "knowledge-item-open" in json.dumps(p).lower()
    ]
    if len(open_items) != 1:
        return False
    blob = json.dumps(findings, ensure_ascii=False)
    inv_matches = _INV_ID_RE.findall(
        json.dumps(open_items[0], ensure_ascii=False)
    ) or _INV_ID_RE.findall(blob)
    added_ids = sorted(set(_ADDED_ENTRY_RE.findall(blob)))
    row = next(
        (
            r
            for r in ctx.draft.history
            if inv_matches and str(r.get("subject") or "").strip() == inv_matches[0]
        ),
        None,
    )
    if row is None or not added_ids:
        return False
    return _commit_added_covers(ctx, row, inv_matches[0], added_ids)


def _commit_added_covers(
    ctx: _Stage3Context, row: dict[str, Any], subject: str, added_ids: list[str]
) -> bool:
    covers = list(row.get("covers") or ()) if isinstance(row.get("covers"), list) else []
    existing = {str(c.get("id") or "") for c in covers if isinstance(c, dict)}
    new_covers = [{"id": cid} for cid in added_ids if cid not in existing]
    if not new_covers:
        return False
    candidate_row = copy.deepcopy(row)
    old_disp = str(candidate_row.get("disposition") or "").strip().lower()
    candidate_row["covers"] = covers + new_covers
    if old_disp in ("moved", "no_impact"):
        candidate_row["disposition"] = "extended"
        candidate_row.pop("effect", None)
    inc_path = ctx.cfg.out_dir / "handoff_added_covers_guard.json"
    write_strict_handoff(
        inc_path, HandoffDraft(history=[candidate_row]), ctx.provenance, ctx.logged_ids
    )
    reply = ctx.bridge.write_handoff(inc_path, commit=True)
    if reply.get("ok") and reply.get("state") == "written":
        row.clear()
        row.update(candidate_row)
        new_disp = str(candidate_row.get("disposition") or "").strip().lower()
        if old_disp and new_disp and old_disp != new_disp:
            ctx.provenance.record_flip(
                DispositionFlipRecord(
                    "stage3_mqc_added_covers_guard",
                    subject,
                    old_disp,
                    new_disp,
                    "mqc_added_covers_guard",
                    "deterministic",
                    "",
                )
            )
            if subject in ctx.stage2.invariant_outcomes:
                ctx.stage2.invariant_outcomes[subject]["disposition"] = new_disp
        ctx.provenance.deterministic_alignments.append(
            {"kind": "mqc_added_covers_guard", "subject": subject, "added_covers": added_ids}
        )
        _refresh_route_index(ctx)
        return True
    return False


def _incremental_draft(patch: Mapping[str, Any]) -> HandoffDraft:
    inc = HandoffDraft()
    for sec, keys, upserter in (
        ("upsert_entries", ("id",), inc.upsert_entry),
        ("upsert_records", ("key", "id"), inc.upsert_record),
        ("upsert_history", ("subject",), lambda r: inc.upsert_history(r, merge_same_pass=True)),
    ):
        for row in patch.get(sec) or ():
            if isinstance(row, dict) and any(str(row.get(k) or "").strip() for k in keys):
                upserter(row)
    return inc


def _indexed_problem_positions(text: str) -> dict[str, set[int]]:
    indexed: dict[str, set[int]] = {"entries": set(), "records": set(), "history": set()}
    for sec, num_str in _INDEXED_REF_RE.findall(text):
        idx = int(num_str)
        if idx >= 1:
            indexed[sec].add(idx)
    return indexed


def _row_matches_text(row: Mapping[str, Any], text: str, keys: tuple[str, ...]) -> bool:
    return any((val := str(row.get(k) or "")) and val in text for k in keys)


def _load_committed_records(memory_root: Path, text: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for rid in dict.fromkeys(_RECORD_ID_RE.findall(text)):
        subdir = _PREFIX_TO_SUBDIR.get(rid.split("-", 1)[0])
        if not subdir:
            continue
        rec_dir = memory_root / KNOWLEDGE_ROOT / subdir
        if not rec_dir.is_dir():
            continue
        for path in sorted(rec_dir.glob(f"{rid}*.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(raw, dict) and str(raw.get("id") or "") == rid:
                records.append(raw)
                break
    return records


def _select_affected_committed(
    memory_root: Path, draft: HandoffDraft, findings: list[Any]
) -> dict[str, Any]:
    text = json.dumps(findings, ensure_ascii=False)
    indexed = _indexed_problem_positions(text)
    return {
        "entries": [],
        "records": _load_committed_records(memory_root, text),
        "history": [
            h
            for i, h in enumerate(draft.history, 1)
            if i in indexed["history"] or _row_matches_text(h, text, ("subject",))
        ],
    }


def _select_affected(draft: HandoffDraft, problems: list[Any]) -> dict[str, Any]:
    text = json.dumps(problems, ensure_ascii=False)
    indexed = _indexed_problem_positions(text)
    return {
        "entries": [
            e
            for i, e in enumerate(draft.entries, 1)
            if i in indexed["entries"] or _row_matches_text(e, text, ("id", "invariant_id"))
        ],
        "records": [
            r
            for i, r in enumerate(draft.records, 1)
            if i in indexed["records"] or _row_matches_text(r, text, ("id", "key"))
        ],
        "history": [
            h
            for i, h in enumerate(draft.history, 1)
            if i in indexed["history"] or _row_matches_text(h, text, ("subject",))
        ],
    }
