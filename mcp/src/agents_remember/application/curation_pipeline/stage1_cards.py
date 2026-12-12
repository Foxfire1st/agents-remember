"""Stage 1: whole-card onboarding review with output-bounded large-card heading ranges."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from agents_remember.application.curation_pipeline.backends.token_gate import count_tokens

from .batching import (
    OUTPUT_TOKENS_CARD,
    BatchExecutionConfig,
    CallRecord,
    chunk_stale_refs,
    execute_batched_items,
    needs_heading_range_batching,
    pack_heading_ranges,
)
from .card_editor import (
    HeadingSection,
    index_heading_sections,
    requires_targeted_edits,
    resolve_confined_card_path,
)
from .config import HarnessAbort, StopReason
from .prompts import build_stage1_cards_prompt
from .stage0_prep import validate_bundle_worklist_kinds
from .stage1_card_repair import (
    Stage1Inputs,
    Stage1Result,
    _anchor_ref_num,
    _augment_new_unresolved,
    _card_fix_excerpt,
    _card_payload,
    _card_source_diffs,
    _CardWork,
    _commit_card_outcome,
    _dry_run_authoring_clean,
    _emit_onboarding_traces,
    _failing_pass2_cards,
    _find_item,
    _judgment_ref_nums,
    _load_sidecar_refs,
    _log_bracketed_withdrawn,
    _pass2_fix_and_repair,
    _read_card_pair_bytes,
    _ref_sort_key,
    _relocate_edited_overviews,
    _sidecar_unresolved_targets,
    _Stage1Context,
    _stale_judgment_ref_nums,
    citation_fix_clean,
    collect_stage1_targets,
    validate_card_decision,
)


def run_stage1(inputs: Stage1Inputs) -> Stage1Result:
    result = Stage1Result(post_stage1_bundle=inputs.stage0.bundle)
    trace_by_card, ref_by_card = collect_stage1_targets(inputs.stage0.bundle)
    targets = sorted(set(trace_by_card) | set(ref_by_card))
    if not targets:
        return result
    ctx = _Stage1Context(
        inputs.cfg,
        inputs.stage0,
        inputs.bridge,
        inputs.client,
        inputs.draft,
        inputs.provenance,
        result,
        {},
    )
    works = {
        r: _fit_card_diffs(ctx, _prepare_card(ctx, r, trace_by_card.get(r), ref_by_card.get(r)))
        for r in targets
    }
    pre_card_bytes = {r: _read_card_pair_bytes(ctx.cfg.memory_root, r) for r in targets}
    pre_unresolved = {r: _sidecar_unresolved_targets(ctx.cfg.memory_root, r) for r in targets}
    small = [
        works[r] for r in targets if not _is_large_card(works[r], ctx.client.default_max_tokens)
    ]
    large = [works[r] for r in targets if _is_large_card(works[r], ctx.client.default_max_tokens)]
    _process_small_cards(ctx, small)
    for work in large:
        ctx.card_calls[work.card_rel] = _process_large_card(ctx, work)
    if result.edited_cards:
        result.pass2_citation_fix = _pass2_fix_and_repair(ctx, works, pre_unresolved)
        _relocate_edited_overviews(ctx.cfg.memory_root, result.edited_cards)
        ctx.bridge.route_index_refresh(dry_run=False)
        refreshed = ctx.bridge.build_bundle()
        validate_bundle_worklist_kinds(refreshed)
        result.post_stage1_bundle = refreshed
    _emit_onboarding_traces(ctx, pre_card_bytes, trace_by_card=trace_by_card)
    return result


def _resolve_complete_anchors(
    ctx: _Stage1Context, card_rel: str, ref: dict[str, Any] | None
) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
    anchors = list((ref or {}).get("judgmentAnchors") or ())
    judgment_refs = tuple(
        str(r).strip() for r in ((ref or {}).get("judgmentRefs") or ()) if str(r).strip()
    )
    truncated = int((ref or {}).get("judgmentAnchorsTruncated") or 0)
    if truncated <= 0:
        return anchors, judgment_refs
    expected_total = len(anchors) + truncated
    sidecar_path = str((ref or {}).get("sidecar") or "").strip()
    if sidecar_path and hasattr(ctx.bridge, "untruncated_judgment_anchors"):
        full = ctx.bridge.untruncated_judgment_anchors(sidecar_path)
        if len(full) >= expected_total:
            ctx.provenance.deterministic_alignments.append(
                {
                    "kind": "untruncated_judgment_anchors_fetched",
                    "card": card_rel,
                    "truncated": truncated,
                    "fetched": len(full),
                }
            )
            full_refs = tuple(
                sorted(
                    {
                        *judgment_refs,
                        *(r for a in full if (r := _anchor_ref_num(a))),
                    },
                    key=_ref_sort_key,
                )
            )
            return full, full_refs
    if not judgment_refs:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"{card_rel}: judgmentAnchorsTruncated={truncated} with neither full census nor judgmentRefs",
        )
    ctx.provenance.deterministic_alignments.append(
        {
            "kind": "judgment_refs_union_fallback",
            "card": card_rel,
            "truncated": truncated,
            "refs": len(judgment_refs),
        }
    )
    return anchors, judgment_refs


def _prepare_card(
    ctx: _Stage1Context,
    card_rel: str,
    trace: dict[str, Any] | None,
    ref: dict[str, Any] | None,
) -> _CardWork:
    target = resolve_confined_card_path(ctx.cfg.memory_root, card_rel)
    existing = target.read_text(encoding="utf-8") if target.is_file() else None
    anchors, judgment_refs = _resolve_complete_anchors(ctx, card_rel, ref)
    all_ref_nums = sorted(
        {
            *judgment_refs,
            *(r for a in anchors if isinstance(a, Mapping) and (r := _anchor_ref_num(a))),
        },
        key=_ref_sort_key,
    )
    sidecar = _load_sidecar_refs(ctx.cfg.memory_root, card_rel, all_ref_nums)
    work = _CardWork(
        card_rel,
        existing,
        _card_source_diffs(card_rel, trace, ref, ctx.stage0),
        anchors,
        sidecar,
        judgment_refs,
    )
    if judgment_refs:
        current_refs = {
            r
            for a in anchors
            if isinstance(a, Mapping)
            and str(a.get("state") or "").strip().lower() == "current"
            and (r := _anchor_ref_num(a))
        }
        expected_stale = set(judgment_refs) - current_refs
        actual_stale = _stale_judgment_ref_nums(work)
        if not expected_stale.issubset(actual_stale):
            raise HarnessAbort(
                StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"{card_rel}: incomplete stale ref coverage ({len(actual_stale)} < {len(expected_stale)})",
            )
    return work


def _summarize_oversized_diff(path: str, diff_text: str) -> str:
    """Compact structural summary when a single file's diff alone exceeds prompt_budget."""
    lines = diff_text.splitlines()
    hunk_headers = [ln for ln in lines if ln.startswith("@@")]
    added = sum(1 for ln in lines if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in lines if ln.startswith("-") and not ln.startswith("---"))
    sample_changes = [
        ln[:120]
        for ln in lines
        if ln.startswith(("+", "-")) and not ln.startswith(("+++", "---")) and ln[1:].strip()
    ][:20]
    header_sample = hunk_headers[:20]
    parts = [
        f"[OVERSIZED DIFF SUMMARY for {path}: {len(lines)} diff lines, "
        f"{len(hunk_headers)} hunks, +{added}/-{removed} changed lines]",
        "Sample hunk headers:",
        *header_sample,
        "Sample changed lines:",
        *sample_changes,
    ]
    return "\n".join(parts)


def _fit_card_diffs(ctx: _Stage1Context, work: _CardWork) -> _CardWork:
    if not work.source_diffs or not hasattr(ctx.client, "prompt_budget"):
        return work
    budget = ctx.client.prompt_budget
    sys_toks = count_tokens(str(getattr(ctx.client, "system_prompt", "") or ""))
    cur = work
    prompt_toks = sys_toks + count_tokens(
        build_stage1_cards_prompt(
            [_card_payload(cur, use_shared=False, shared_files=frozenset())],
            strip_roots=ctx.strip_roots,
        )
    )
    if prompt_toks <= budget:
        return work
    diffs = dict(work.source_diffs)
    for fp, text in sorted(diffs.items(), key=lambda kv: len(kv[1]), reverse=True):
        summary = _summarize_oversized_diff(fp, text)
        diffs[fp] = summary
        ctx.provenance.deterministic_alignments.append(
            {
                "kind": "oversized_card_diff_summarized",
                "card": work.card_rel,
                "path": fp,
                "orig_chars": len(text),
                "summary_chars": len(summary),
            }
        )
        cur = _CardWork(
            work.card_rel,
            work.existing,
            diffs,
            work.anchors,
            work.sidecar,
            work.judgment_refs,
        )
        prompt_toks = sys_toks + count_tokens(
            build_stage1_cards_prompt(
                [_card_payload(cur, use_shared=False, shared_files=frozenset())],
                strip_roots=ctx.strip_roots,
            )
        )
        if prompt_toks <= budget:
            break
    return cur


def _is_large_card(work: _CardWork, max_output_tokens: int) -> bool:
    if requires_targeted_edits(work.existing):
        return True
    dirty = _judgment_ref_nums(work)
    return needs_heading_range_batching(len(dirty) or len(work.anchors), max_output_tokens)


def _process_small_cards(ctx: _Stage1Context, works: Sequence[_CardWork]) -> None:
    if not works:
        return
    use_shared = bool(ctx.stage0.shared_prefix)
    by_id = {w.card_rel: w for w in works}
    items = [
        _card_payload(w, use_shared=use_shared, shared_files=ctx.stage0.shared_diff_files)
        for w in works
    ]
    items_no_shared = [_card_payload(w, use_shared=False, shared_files=frozenset()) for w in works]
    no_shared_by_id = {str(it["id"]): it for it in items_no_shared}
    roots = ctx.strip_roots

    def _validate(item: dict[str, Any], ans: dict[str, Any]) -> str | None:
        work = by_id[str(item["id"])]
        out = validate_card_decision(
            work.existing,
            ans,
            required_stale_refs=_stale_judgment_ref_nums(work),
            code_root=ctx.cfg.code_root,
        )
        return None if out.ok else out.error

    resolved = execute_batched_items(
        ctx.client,
        items,
        BatchExecutionConfig(
            phase="stage1_cards",
            build_prompt=lambda b: build_stage1_cards_prompt(b, strip_roots=roots),
            build_prompt_without_shared=lambda b: build_stage1_cards_prompt(
                [no_shared_by_id[str(it["id"])] for it in b], strip_roots=roots
            ),
            est_output_per_item=OUTPUT_TOKENS_CARD,
            validate_item=_validate,
            use_shared_prefix=use_shared,
        ),
    )
    for item, ans, call in resolved:
        work = by_id[str(item["id"])]
        _log_bracketed_withdrawn(work.card_rel, ans, ctx.provenance)
        _commit_card_outcome(
            ctx.cfg.memory_root,
            work,
            ans,
            validate_card_decision(
                work.existing,
                ans,
                required_stale_refs=_stale_judgment_ref_nums(work),
                code_root=ctx.cfg.code_root,
            ),
            ctx.result,
        )
        ctx.card_calls[work.card_rel] = call


def _refresh_heading_range(
    running: str, original_range: list[HeadingSection]
) -> list[HeadingSection]:
    current = index_heading_sections(running)
    by_heading = {s.heading: s for s in current}
    refreshed = [by_heading[s.heading] for s in original_range if s.heading in by_heading]
    return refreshed or original_range


def _scope_work_for_chunk(work: _CardWork, running: str, chunk_refs: Sequence[str]) -> _CardWork:
    if not chunk_refs:
        return _CardWork(
            work.card_rel,
            running,
            work.source_diffs,
            work.anchors,
            work.sidecar,
            work.judgment_refs,
        )
    chunk_set = set(chunk_refs)
    return _CardWork(
        work.card_rel,
        running,
        work.source_diffs,
        [a for a in work.anchors if isinstance(a, Mapping) and _anchor_ref_num(a) in chunk_set],
        {k: v for k, v in work.sidecar.items() if str(k) in chunk_set},
        tuple(chunk_refs),
    )


@dataclass(frozen=True, slots=True)
class _LargeCardBatch:
    heading_range: list[HeadingSection]
    label: str
    chunk_refs: Sequence[str] | None = None


def _process_large_card(ctx: _Stage1Context, work: _CardWork) -> CallRecord:
    assert work.existing is not None
    sections = index_heading_sections(work.existing)
    dirty_refs = _judgment_ref_nums(work)
    dirty_sections = [
        s for s in sections if not dirty_refs or (set(s.marker_numbers) & dirty_refs)
    ] or sections
    batches = pack_heading_ranges(dirty_sections, max_output_tokens=ctx.client.default_max_tokens)
    all_stale = _stale_judgment_ref_nums(work)
    running, last_call, behavior_changed, summaries, total_chunks = (
        work.existing,
        None,
        False,
        [],
        0,
    )
    for idx, heading_range in enumerate(batches, start=1):
        range_stale = all_stale & {m for s in heading_range for m in s.marker_numbers}
        chunks = chunk_stale_refs(
            sorted(range_stale, key=_ref_sort_key),
            max_output_tokens=ctx.client.default_max_tokens,
        ) or [[]]
        total_chunks += len(chunks)
        for c_idx, chunk_refs in enumerate(chunks, start=1):
            live_range = _refresh_heading_range(running, heading_range)
            label = (
                f"{work.card_rel}#range{idx}_c{c_idx}"
                if len(chunks) > 1
                else f"{work.card_rel}#range{idx}"
            )
            running, call, ans = _apply_large_card_range(
                ctx,
                _scope_work_for_chunk(work, running, chunk_refs),
                running,
                _LargeCardBatch(live_range, label, chunk_refs or None),
            )
            last_call = call
            behavior_changed = behavior_changed or bool(ans.get("behavior_changed"))
            if ans.get("summary"):
                summaries.append(str(ans["summary"]))
    assert last_call is not None
    changed = running != work.existing
    if changed:
        resolve_confined_card_path(ctx.cfg.memory_root, work.card_rel).write_text(
            running, encoding="utf-8"
        )
        if work.card_rel not in ctx.result.edited_cards:
            ctx.result.edited_cards.append(work.card_rel)
    ctx.result.card_judgments[work.card_rel] = {
        "action": "update" if changed else "keep",
        "behavior_changed": behavior_changed,
        "summary": "; ".join(summaries),
        "range_batches": len(batches),
        "ref_chunks": total_chunks,
    }
    return last_call


def _apply_large_card_range(
    ctx: _Stage1Context,
    work: _CardWork,
    running: str,
    batch: _LargeCardBatch,
) -> tuple[str, CallRecord, dict[str, Any]]:
    range_stale = (
        set(batch.chunk_refs)
        if batch.chunk_refs is not None
        else _stale_judgment_ref_nums(work)
        & {m for s in batch.heading_range for m in s.marker_numbers}
    )
    retry_err: str | None = None
    for attempt in range(ctx.cfg.max_card_repair_rounds + 1):
        use_shared = bool(ctx.stage0.shared_prefix)
        live_work = _CardWork(
            work.card_rel,
            running,
            work.source_diffs,
            work.anchors,
            work.sidecar,
            work.judgment_refs,
        )
        payload = _card_payload(
            live_work,
            use_shared=use_shared,
            shared_files=ctx.stage0.shared_diff_files,
            stale_ref_nums=sorted(range_stale, key=_ref_sort_key),
        )
        prompt = build_stage1_cards_prompt(
            [payload],
            heading_range=batch.heading_range,
            chunk_refs=batch.chunk_refs,
            retry_error=retry_err,
            strip_roots=ctx.strip_roots,
        )
        sys_tok = count_tokens(ctx.client.system_prompt)
        prefix_tok = count_tokens(ctx.client.shared_prefix) if use_shared else 0
        if use_shared and sys_tok + prefix_tok + count_tokens(prompt) > ctx.client.prompt_budget:
            use_shared = False
            fallback_payload = _card_payload(
                live_work,
                use_shared=False,
                shared_files=frozenset(),
                stale_ref_nums=sorted(range_stale, key=_ref_sort_key),
            )
            prompt = build_stage1_cards_prompt(
                [fallback_payload],
                heading_range=batch.heading_range,
                chunk_refs=batch.chunk_refs,
                retry_error=retry_err,
                strip_roots=ctx.strip_roots,
            )
        call = ctx.client.call_json(
            phase="stage1_large_card",
            slice_label=f"{batch.label}#try{attempt}",
            user_prompt=prompt,
            use_shared_prefix=use_shared,
        )
        ans = _find_item(call.parsed_json, work.card_rel)
        if ans is None:
            retry_err = f"reply omitted item id {work.card_rel!r}"
            continue
        out = validate_card_decision(
            running,
            ans,
            wrap_headerless_on_retry=attempt > 0,
            required_stale_refs=range_stale,
            code_root=ctx.cfg.code_root,
        )
        if out.ok:
            _log_bracketed_withdrawn(work.card_rel, ans, ctx.provenance)
            return (out.updated_text if out.changed and out.updated_text else running), call, ans
        retry_err = out.error
    raise HarnessAbort(
        StopReason.ANCHOR_RETRY_EXHAUSTED,
        f"stage1 large-card batch {batch.label} failed: {retry_err}",
    )


__all__ = [
    "Stage1Inputs",
    "Stage1Result",
    "_CardWork",
    "_Stage1Context",
    "_augment_new_unresolved",
    "_card_fix_excerpt",
    "_dry_run_authoring_clean",
    "_emit_onboarding_traces",
    "_failing_pass2_cards",
    "_load_sidecar_refs",
    "_log_bracketed_withdrawn",
    "_pass2_fix_and_repair",
    "_sidecar_unresolved_targets",
    "citation_fix_clean",
    "collect_stage1_targets",
    "run_stage1",
    "validate_card_decision",
]
