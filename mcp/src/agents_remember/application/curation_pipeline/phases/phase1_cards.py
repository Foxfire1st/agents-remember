"""Phase 1: review and update the onboarding cards the changed code reaches.

Each target card is read at the candidate memory worktree, edited only through exact hunks or a
small full write, and then handed to the canonical citation fixer. Large cards are reviewed in
bounded chunks against a cumulative running copy of the full card, with a single local chunk retry,
headerless 3-column citation table wrapping on retry failure, and whole-card post-merge validation.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agents_remember.memory_quality.knowledge_validator.rules_overviews import is_overview

from ..card_editor import (
    CardEditOutcome,
    TargetedEditHunk,
    apply_full_card_write,
    apply_targeted_hunks,
    requires_targeted_edits,
    resolve_confined_card_path,
    wrap_newly_headerless_3col_citation_rows,
)
from ..card_slicer import build_focused_large_card_view
from ..config import HarnessAbort, StopReason
from ..model_calls import CallRecord, ModelCallSpec
from ..phases.context import PhaseRun
from ..phases.phase0_prep import load_bundle_json, validate_all_worklist_kinds_mapped
from ..phases.phase1_repair import (
    AnchorRepairContext,
    CardReviewCall,
    pass2_citation_fix_and_repair,
    relocate_edited_overviews,
    run_post_phase1_anchor_repair,
    snapshot_unresolved_targets,
)
from ..prompt_requests import Phase1CardPromptRequest
from ..prompts import build_phase1_card_prompt
from ..provenance import ProvenanceItem


@dataclass
class Phase1Result:
    """Every card decision and edit this phase made."""

    card_judgments: dict[str, dict[str, Any]] = field(default_factory=dict)
    edited_cards: list[str] = field(default_factory=list)
    created_cards: list[str] = field(default_factory=list)
    pass2_repairs_count: int = 0
    anchor_repair_trace: list[dict[str, Any]] = field(default_factory=list)
    dropped_chunk_errors: list[dict[str, Any]] = field(default_factory=list)
    post_phase1_bundle: dict[str, Any] | None = None
    pass1_citation_fix: dict[str, Any] = field(default_factory=dict)


@dataclass
class _ChunkMergeState:
    """Running state across chunks of one oversized card."""

    running_text: str
    merged_hunks: list[dict[str, Any]] = field(default_factory=list)
    merged_withdrawn: list[str] = field(default_factory=list)
    dropped_errors: list[dict[str, Any]] = field(default_factory=list)
    last_failed_hunks: list[dict[str, Any]] = field(default_factory=list)
    last_failed_withdrawn: list[str] = field(default_factory=list)
    summaries: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    behavior_changed: bool = False
    wrapped_blocks: int = 0
    last_call: CallRecord | None = None


def run_phase1(run: PhaseRun) -> Phase1Result:
    """Execute the card review, Pass-2 citation fix, anchor repair, and route-index refresh."""

    result = Phase1Result(pass1_citation_fix=run.p0.pass1_citation_fix)
    trace_by_card, ref_by_card = collect_phase1_targets(run.p0.post_fix_bundle)
    card_call_meta: dict[str, tuple[str, str, str, dict[str, Any]]] = {}
    initial_unresolved: dict[str, set[tuple[str, str]]] = {}
    for card_rel in sorted(set(trace_by_card) | set(ref_by_card)):
        initial_unresolved[card_rel] = snapshot_unresolved_targets(run.cfg.memory_root, card_rel)
        work = _prepare_card(run, card_rel, trace_by_card.get(card_rel), ref_by_card.get(card_rel))
        call, parsed = _review_card_with_retries(run, work)
        _apply_card_decision(run, result, work, (call, parsed))
        card_call_meta[card_rel] = (call.call_id, call.prompt_sha256, call.reasoning_text, parsed)
    ctx = AnchorRepairContext(
        trace_by_card=trace_by_card,
        ref_by_card=ref_by_card,
        card_call_meta=card_call_meta,
        initial_unresolved=initial_unresolved,
        review_fn=_review_card,
        validate_fn=validate_card_decision,
        source_diffs_fn=card_source_diffs,
        load_sidecar_fn=_load_sidecar_refs,
    )
    if result.edited_cards:
        result.pass2_repairs_count += pass2_citation_fix_and_repair(run, result, ctx)
        relocate_edited_overviews(run, result)
    post_bundle = _refresh_bundle(run)
    post_bundle = run_post_phase1_anchor_repair(run, result, post_bundle, ctx)
    if result.edited_cards and relocate_edited_overviews(run, result):
        post_bundle = _refresh_bundle(run)
    result.post_phase1_bundle = post_bundle
    _emit_onboarding_trace_history(run, result, post_bundle, card_call_meta)
    return result


def _prepare_card(
    run: PhaseRun,
    card_rel: str,
    trace: dict[str, Any] | None,
    reference: dict[str, Any] | None,
) -> CardReviewCall:
    target = resolve_confined_card_path(run.cfg.memory_root, card_rel)
    existing = target.read_text(encoding="utf-8") if target.is_file() else None
    return CardReviewCall(
        card_rel=card_rel,
        existing=existing,
        source_diffs=card_source_diffs(card_rel, trace, reference, run.p0.file_diffs),
        anchors=list((reference or {}).get("judgmentAnchors") or ()),
        sidecar=_load_sidecar_refs(
            run.cfg.memory_root,
            card_rel,
            [str(ref) for ref in ((reference or {}).get("judgmentRefs") or ())],
        ),
    )


def _review_card_with_retries(
    run: PhaseRun, work: CardReviewCall
) -> tuple[CallRecord, dict[str, Any]]:
    retry_error: str | None = None
    max_tries = run.cfg.max_card_anchor_retries + 1
    for attempt in range(max_tries):
        call, parsed = _review_card(
            run,
            CardReviewCall(
                card_rel=work.card_rel,
                existing=work.existing,
                source_diffs=work.source_diffs,
                anchors=work.anchors,
                sidecar=work.sidecar,
                attempt=attempt,
                retry_error=retry_error,
            ),
        )
        ok, changed, _updated, edit_error = validate_card_decision(
            run.cfg.memory_root, work.card_rel, work.existing, parsed
        )
        if ok:
            retry_error = _semantic_no_change_error(work, changed, attempt)
            if retry_error is None:
                return call, parsed
        else:
            retry_error = f"Attempt {attempt + 1} failed: {edit_error}"
        if attempt + 1 >= max_tries:
            raise HarnessAbort(
                StopReason.ANCHOR_RETRY_EXHAUSTED,
                f"the card edit for {work.card_rel} failed after retry: {retry_error}",
            )
    raise HarnessAbort(StopReason.ANCHOR_RETRY_EXHAUSTED, f"card review failed for {work.card_rel}")


def _semantic_no_change_error(work: CardReviewCall, changed: bool, attempt: int) -> str | None:
    if changed:
        return None
    if work.anchors:
        return (
            f"Attempt {attempt + 1} failed: Card {work.card_rel} has {len(work.anchors)} blocking "
            "stale reference anchor(s) that must be refreshed or withdrawn."
        )
    if work.existing is None:
        return (
            f"Attempt {attempt + 1} failed: Card {work.card_rel} does not exist yet and requires "
            "action='create' with edit_mode='full_markdown'."
        )
    return None


def _apply_card_decision(
    run: PhaseRun,
    result: Phase1Result,
    work: CardReviewCall,
    decision: tuple[CallRecord, dict[str, Any]],
) -> None:
    call, parsed = decision
    ok, changed, updated, edit_error = validate_card_decision(
        run.cfg.memory_root, work.card_rel, work.existing, parsed
    )
    if not ok:
        raise HarnessAbort(
            StopReason.ANCHOR_RETRY_EXHAUSTED,
            f"the card edit for {work.card_rel} was refused by the local validator: {edit_error}",
        )
    if changed and updated is not None:
        target = resolve_confined_card_path(run.cfg.memory_root, work.card_rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(updated, encoding="utf-8")
        result.edited_cards.append(work.card_rel)
        if work.existing is None:
            result.created_cards.append(work.card_rel)
        run.provenance.record(
            ProvenanceItem(
                item_kind="card_edit",
                item_key=work.card_rel,
                source_call_id=call.call_id,
                phase="phase1_cards",
                prompt_sha256=call.prompt_sha256,
                model_reasoning=call.reasoning_text,
            )
        )
    wrapped = int(parsed.get("normalized_headerless_3col_blocks") or 0)
    if wrapped > 0:
        run.provenance.deterministic_alignments.append(
            {
                "kind": "phase1_headerless_3col_citation_table_wrap",
                "card": work.card_rel,
                "wrapped_blocks": wrapped,
            }
        )
    result.card_judgments[work.card_rel.removesuffix(".md")] = {
        "card_rel": work.card_rel,
        "action": parsed.get("action"),
        "behavior_changed": bool(parsed.get("behavior_changed", False)),
        "summary": str(parsed.get("summary") or ""),
        "reason": str(parsed.get("reason") or parsed.get("summary") or ""),
        "changed": changed,
    }
    for dropped in parsed.get("dropped_chunk_errors") or ():
        if isinstance(dropped, dict):
            result.dropped_chunk_errors.append({"card": work.card_rel, **dropped})


def _refresh_bundle(run: PhaseRun) -> dict[str, Any]:
    refresh = run.bridge.route_index_refresh(
        repo_id=run.cfg.ar.repo_id, contract_path=str(run.cfg.contract_path), dry_run=False
    )
    if not refresh.get("ok"):
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"route index refresh was refused: {refresh}",
        )
    reply = run.bridge.knowledge_read(
        view="curation_bundle",
        contractPath=str(run.cfg.contract_path),
        memoryRoot=str(run.cfg.memory_root),
    )
    bundle = load_bundle_json(reply)
    validate_all_worklist_kinds_mapped(bundle)
    return bundle if bundle else run.p0.post_fix_bundle


def _emit_onboarding_trace_history(
    run: PhaseRun,
    result: Phase1Result,
    post_bundle: dict[str, Any],
    card_call_meta: dict[str, tuple[str, str, str, dict[str, Any]]],
) -> None:
    obligations = post_bundle.get("obligations") or {}
    for item in obligations.get("worklistItems") or ():
        if item.get("kind") != "onboarding_trace":
            continue
        subject = str(item.get("subject") or "")
        facts = item.get("facts") or {}
        md_rel = str(facts.get("markdown") or "").removeprefix("onboarding/")
        if not md_rel:
            md_rel = f"{subject.removeprefix('onboarding:')}.md"
        meta = card_call_meta.get(md_rel) or _confirm_unreviewed_trace_card(run, md_rel, item)
        call_id, prompt_sha, reasoning, parsed = meta
        counted = bool(facts.get("countedChange"))
        disposition = "updated" if counted else "no_impact"
        reason = str(
            parsed.get("reason")
            or parsed.get("summary")
            or ("Updated onboarding card." if counted else "Reviewed card; no change needed.")
        )
        run.draft.upsert_history({"subject": subject, "disposition": disposition, "reason": reason})
        run.provenance.record(
            ProvenanceItem(
                item_kind="history",
                item_key=subject,
                source_call_id=call_id,
                phase="phase1_cards",
                prompt_sha256=prompt_sha,
                model_reasoning=reasoning,
            )
        )
    _emit_created_card_history(run, result, card_call_meta)


def _confirm_unreviewed_trace_card(
    run: PhaseRun, md_rel: str, item: dict[str, Any]
) -> tuple[str, str, str, dict[str, Any]]:
    target = resolve_confined_card_path(run.cfg.memory_root, md_rel)
    existing = target.read_text(encoding="utf-8") if target.is_file() else None
    prompt = build_phase1_card_prompt(
        Phase1CardPromptRequest(
            card_rel_path=md_rel,
            is_new_card=existing is None,
            use_targeted_hunks=requires_targeted_edits(existing),
            existing_markdown=existing,
            source_diffs=card_source_diffs(md_rel, item, None, run.p0.file_diffs),
            shared_diff_files=run.p0.leaf_shared_diff_files,
        )
    )
    call = run.llm.call_json(
        ModelCallSpec(
            phase="phase1_cards",
            slice_label=f"{md_rel}:trace_confirm",
            system_prompt=run.p0.static_system_prompt,
            user_prompt=prompt,
        )
    )
    return call.call_id, call.prompt_sha256, call.reasoning_text, call.parsed_json


def _emit_created_card_history(
    run: PhaseRun,
    result: Phase1Result,
    card_call_meta: dict[str, tuple[str, str, str, dict[str, Any]]],
) -> None:
    emitted = {str(row.get("subject") or "") for row in run.draft.history}
    for card_rel in result.created_cards:
        subject = f"onboarding:{card_rel.removesuffix('.md')}"
        if subject in emitted or card_rel not in card_call_meta:
            continue
        call_id, prompt_sha, reasoning, parsed = card_call_meta[card_rel]
        reason = str(parsed.get("reason") or parsed.get("summary") or f"Created card {card_rel}.")
        run.draft.upsert_history({"subject": subject, "disposition": "updated", "reason": reason})
        run.provenance.record(
            ProvenanceItem(
                item_kind="history",
                item_key=subject,
                source_call_id=call_id,
                phase="phase1_cards",
                prompt_sha256=prompt_sha,
                model_reasoning=reasoning,
            )
        )
        emitted.add(subject)


def collect_phase1_targets(
    bundle: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """The card targets the bundle raises, keyed by onboarding-relative card path."""

    obligations = bundle.get("obligations") or {}
    trace_by_card = _collect_trace_cards(obligations.get("worklistItems") or ())
    _add_uncovered_cards(trace_by_card, bundle, obligations)
    ref_by_card = {
        str(sidecar["document"]): sidecar
        for sidecar in (obligations.get("referenceAnchors") or {}).get("bySidecar") or ()
        if isinstance(sidecar, dict)
        and isinstance(sidecar.get("document"), str)
        and int(sidecar.get("judgmentCount") or 0) > 0
    }
    return trace_by_card, ref_by_card


def _collect_trace_cards(worklist_items: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    trace_by_card: dict[str, dict[str, Any]] = {}
    for item in worklist_items:
        if item.get("kind") != "onboarding_trace":
            continue
        facts = item.get("facts") or {}
        markdown = str(facts.get("markdown") or "").removeprefix("onboarding/")
        if not markdown:
            subject = str(item.get("subject") or "").removeprefix("onboarding:")
            markdown = f"{subject}.md"
        trace_by_card[markdown] = item
    return trace_by_card


def _add_uncovered_cards(
    trace_by_card: dict[str, dict[str, Any]],
    bundle: dict[str, Any],
    obligations: dict[str, Any],
) -> None:
    items = list(bundle.get("unexplainedHunks") or ()) + list(
        obligations.get("worklistItems") or ()
    )
    for item in items:
        if not _is_uncovered_target(item):
            continue
        source = _uncovered_source_path(item)
        if not source:
            continue
        markdown = f"{source}.md"
        trace_by_card.setdefault(
            markdown,
            {
                "kind": "onboarding_trace",
                "subject": f"onboarding:{source}",
                "facts": {"markdown": f"onboarding/{markdown}", "sources": [source]},
            },
        )


def _is_uncovered_target(item: dict[str, Any]) -> bool:
    kind = str(item.get("kind") or item.get("worklistItemKind") or "")
    if kind not in ("unexplained_hunk", "unexplained_file"):
        return False
    facts = item.get("facts") if isinstance(item.get("facts"), dict) else {}
    coverage = str(item.get("coverageState") or facts.get("coverageState") or "")
    admits = item.get("admits") if item.get("admits") is not None else facts.get("admits")
    return coverage == "uncovered" or (isinstance(admits, list) and admits == ["onboarding_trace"])


def _uncovered_source_path(item: dict[str, Any]) -> str:
    facts = item.get("facts") if isinstance(item.get("facts"), dict) else {}
    for source in (item.get("path"), facts.get("path"), (facts.get("row") or "")):
        if isinstance(source, str) and source:
            return source.removeprefix("file:").split("@")[0]
    subject = str(item.get("subject") or "").removeprefix("onboarding:")
    return subject.split("@")[0]


def card_source_diffs(
    card_rel: str,
    trace_item: dict[str, Any] | None,
    reference: dict[str, Any] | None,
    file_diffs: dict[str, str],
) -> dict[str, str]:
    """The diffs relevant to one card: its traced sources, anchors and mirrored path."""

    sources: set[str] = set()
    if trace_item is not None:
        sources.update(str(src) for src in (trace_item.get("facts") or {}).get("sources") or ())
    if reference is not None:
        sources.update(
            str(anchor["path"])
            for anchor in reference.get("judgmentAnchors") or ()
            if anchor.get("path")
        )
    if card_rel.endswith(".md") and not is_overview(f"onboarding/{card_rel}"):
        sources.add(card_rel.removesuffix(".md"))
    return {source: file_diffs[source] for source in sorted(sources) if source in file_diffs}


def _load_sidecar_refs(memory_root: Path, card_rel: str, numbers: list[str]) -> dict[str, Any]:
    sidecar = memory_root / "onboarding" / f"{card_rel.removesuffix('.md')}.json"
    if not sidecar.is_file() or not numbers:
        return {}
    try:
        document = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    references = document.get("references") if isinstance(document, dict) else {}
    if not isinstance(references, dict):
        return {}
    return {number: references[number] for number in numbers if number in references}


def _review_card(run: PhaseRun, work: CardReviewCall) -> tuple[CallRecord, dict[str, Any]]:
    """Review one card, chunked when its focused view exceeds the chunk token target."""

    focused = _focused_card_view(work)
    markdown = focused if focused is not None else work.existing
    prompt = build_phase1_card_prompt(
        Phase1CardPromptRequest(
            card_rel_path=work.card_rel,
            is_new_card=work.existing is None,
            use_targeted_hunks=requires_targeted_edits(work.existing),
            existing_markdown=markdown,
            source_diffs=work.source_diffs,
            judgment_anchors=work.anchors,
            sidecar_references=work.sidecar,
            retry_error=work.retry_error,
            shared_diff_files=run.p0.leaf_shared_diff_files,
        )
    )
    if run.llm.token_gate.count_text(prompt).tokens <= run.cfg.llm.chunk_token_target:
        call = run.llm.call_json(
            ModelCallSpec(
                phase="phase1_cards",
                slice_label=f"{work.card_rel}#try{work.attempt}" if work.attempt else work.card_rel,
                system_prompt=run.p0.static_system_prompt,
                user_prompt=prompt,
            )
        )
        return call, call.parsed_json
    return _review_card_chunks(run, work, markdown or "")


def _focused_card_view(work: CardReviewCall) -> str | None:
    if work.existing is None:
        return None
    ref_nums = {
        str(anchor.get("field") or "").split(".")[-1]
        for anchor in work.anchors
        if anchor.get("field")
    }
    return build_focused_large_card_view(
        existing_text=work.existing,
        judgment_ref_nums=ref_nums,
        source_paths=set(work.source_diffs),
        extra_focus=work.extra_focus,
        retain_evidence_h2s=is_overview(f"onboarding/{work.card_rel}"),
    )


def _review_card_chunks(
    run: PhaseRun, work: CardReviewCall, markdown: str
) -> tuple[CallRecord, dict[str, Any]]:
    chunks = _split_card_chunks(markdown, run.cfg.llm.chunk_token_target)
    target_indices = _active_chunk_indices(chunks, work)
    state = _ChunkMergeState(running_text=work.existing or markdown)
    for index, chunk in enumerate(chunks):
        if index not in target_indices:
            continue
        _process_one_chunk(run, work, (index, len(chunks), chunk), state)
    if state.merged_hunks and work.existing is not None:
        whole = apply_targeted_hunks(
            work.existing,
            _hunks({"hunks": state.merged_hunks}),
            allowed_withdrawn_markers=set(state.merged_withdrawn),
        )
        if not whole.ok:
            state.dropped_errors.append(
                {
                    "card": work.card_rel,
                    "chunk": 0,
                    "total_chunks": len(chunks),
                    "error": f"Whole-card post-merge validation failed: {whole.error}",
                }
            )
    if state.last_call is None:
        raise HarnessAbort(
            StopReason.ANCHOR_RETRY_EXHAUSTED,
            f"chunked review for {work.card_rel} produced no model response",
        )
    return state.last_call, _finalize_chunk_result(state)


def _active_chunk_indices(chunks: list[str], work: CardReviewCall) -> set[int]:
    if not (100 <= work.attempt < 120):
        return set(range(len(chunks)))
    target_refs = {
        str(anchor.get("field") or "").split(".")[-1]
        for anchor in work.anchors
        if anchor.get("field")
    } | set(work.extra_focus[0])
    if not target_refs:
        return set(range(len(chunks)))
    matched = {
        idx for idx, text in enumerate(chunks) if any(f"[{ref}]" in text for ref in target_refs)
    }
    return matched if matched else set(range(len(chunks)))


def _process_one_chunk(
    run: PhaseRun,
    work: CardReviewCall,
    chunk_meta: tuple[int, int, str],
    state: _ChunkMergeState,
) -> None:
    index, total, _chunk = chunk_meta
    call = _call_chunk(run, work, chunk_meta, work.retry_error, suffix="")
    if call is None:
        state.dropped_errors.append(
            {"card": work.card_rel, "chunk": index, "total_chunks": total, "error": "chunk failed"}
        )
        return
    state.last_call = call
    parsed = call.parsed_json
    _record_chunk_notes(state, parsed)
    if str(parsed.get("action") or "no_change") == "no_change" or not parsed.get("hunks"):
        return
    _validate_and_merge_chunk(run, work, chunk_meta, parsed, state)


def _validate_and_merge_chunk(
    run: PhaseRun,
    work: CardReviewCall,
    chunk_meta: tuple[int, int, str],
    parsed: dict[str, Any],
    state: _ChunkMergeState,
) -> None:
    index, total, _chunk = chunk_meta
    withdrawn = {str(ref).strip("[]") for ref in (parsed.get("withdrawn_refs") or ())}
    hunks = [h for h in (parsed.get("hunks") or ()) if isinstance(h, dict)]
    outcome = apply_targeted_hunks(
        state.running_text, _hunks({"hunks": hunks}), allowed_withdrawn_markers=withdrawn
    )
    if not outcome.ok:
        retry_call = _retry_failed_chunk(run, work, chunk_meta, outcome.error or "")
        if retry_call is not None:
            state.last_call = retry_call
            parsed = retry_call.parsed_json
            withdrawn = {str(ref).strip("[]") for ref in (parsed.get("withdrawn_refs") or ())}
            hunks = [h for h in (parsed.get("hunks") or ()) if isinstance(h, dict)]
            outcome = apply_targeted_hunks(
                state.running_text, _hunks({"hunks": hunks}), allowed_withdrawn_markers=withdrawn
            )
    if not outcome.ok and "pipe-delimited citation row(s)" in (outcome.error or "").lower():
        hunks, outcome, wrapped = _try_wrap_headerless_chunk_hunks(
            state.running_text, hunks, withdrawn
        )
        state.wrapped_blocks += wrapped
    if outcome.ok and outcome.updated_text is not None:
        state.running_text = outcome.updated_text
        state.merged_hunks.extend(hunks)
        state.merged_withdrawn.extend(sorted(withdrawn))
        return
    state.dropped_errors.append(
        {
            "card": work.card_rel,
            "chunk": index,
            "total_chunks": total,
            "error": str(outcome.error or "card edit validation failed"),
        }
    )
    state.last_failed_hunks = hunks
    state.last_failed_withdrawn = sorted(withdrawn)


def _retry_failed_chunk(
    run: PhaseRun, work: CardReviewCall, chunk_meta: tuple[int, int, str], err: str
) -> CallRecord | None:
    retry_msg = f"Local card edit validation failed: {err}"
    if "pipe-delimited citation row(s)" in err.lower():
        retry_msg += (
            "\nPipe-delimited citation rows require a Markdown table header + separator row "
            "(e.g. `| Claim | Anchor |` / `|---|---|`) or plain bullet lines instead."
        )
    if work.retry_error:
        retry_msg = f"{work.retry_error}\n{retry_msg}"
    return _call_chunk(run, work, chunk_meta, retry_msg, suffix=":edit_retry1")


def _try_wrap_headerless_chunk_hunks(
    running_text: str, hunks: list[dict[str, Any]], withdrawn: set[str]
) -> tuple[list[dict[str, Any]], CardEditOutcome, int]:
    wrapped_dicts: list[dict[str, Any]] = []
    wrapped_count = 0
    for hunk in hunks:
        find_text = str(hunk.get("find") or "")
        replace_text = str(hunk.get("replace") or "")
        norm_rep, blocks = wrap_newly_headerless_3col_citation_rows(find_text, replace_text)
        wrapped_count += blocks
        updated = dict(hunk)
        updated["replace"] = norm_rep
        wrapped_dicts.append(updated)
    if wrapped_count <= 0:
        return (
            hunks,
            CardEditOutcome(ok=False, changed=False, error="headerless wrap inapplicable"),
            0,
        )
    outcome = apply_targeted_hunks(
        running_text, _hunks({"hunks": wrapped_dicts}), allowed_withdrawn_markers=withdrawn
    )
    if outcome.ok:
        return wrapped_dicts, outcome, wrapped_count
    return hunks, outcome, 0


def _call_chunk(
    run: PhaseRun,
    work: CardReviewCall,
    chunk_meta: tuple[int, int, str],
    retry_error: str | None,
    suffix: str,
) -> CallRecord | None:
    index, total, chunk = chunk_meta
    prompt = build_phase1_card_prompt(
        Phase1CardPromptRequest(
            card_rel_path=work.card_rel,
            is_new_card=work.existing is None,
            use_targeted_hunks=True,
            existing_markdown=chunk,
            source_diffs=work.source_diffs,
            judgment_anchors=work.anchors,
            sidecar_references=work.sidecar,
            retry_error=retry_error,
            chunk_info=f"chunk {index + 1}/{total}",
            shared_diff_files=run.p0.leaf_shared_diff_files,
        )
    )
    try:
        return run.llm.call_json(
            ModelCallSpec(
                phase="phase1_cards",
                slice_label=f"{work.card_rel}#chunk{index}{suffix}",
                system_prompt=run.p0.static_system_prompt,
                user_prompt=prompt,
            )
        )
    except HarnessAbort:
        return None


def _record_chunk_notes(state: _ChunkMergeState, parsed: dict[str, Any]) -> None:
    if parsed.get("behavior_changed"):
        state.behavior_changed = True
    if parsed.get("summary"):
        state.summaries.append(str(parsed["summary"]))
    if parsed.get("reason"):
        state.reasons.append(str(parsed["reason"]))


def _finalize_chunk_result(state: _ChunkMergeState) -> dict[str, Any]:
    effective_hunks = state.merged_hunks if state.merged_hunks else state.last_failed_hunks
    effective_withdrawn = (
        sorted(set(state.merged_withdrawn))
        if state.merged_hunks
        else sorted(set(state.last_failed_withdrawn))
    )
    result: dict[str, Any] = {
        "action": "update" if effective_hunks else "no_change",
        "behavior_changed": state.behavior_changed,
        "summary": " ".join(state.summaries) if state.summaries else "Reviewed card across chunks.",
        "reason": " ".join(state.reasons) if state.reasons else "Reviewed card across chunks.",
        "edit_mode": "targeted_hunks" if effective_hunks else "none",
        "hunks": effective_hunks,
        "withdrawn_refs": effective_withdrawn,
    }
    if state.dropped_errors:
        result["dropped_chunk_errors"] = state.dropped_errors
    if state.wrapped_blocks > 0:
        result["normalized_headerless_3col_blocks"] = state.wrapped_blocks
    return result


def _split_card_chunks(markdown: str, target_tokens: int) -> list[str]:
    lines = markdown.splitlines(keepends=True)
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in lines:
        line_tokens = max(1, len(line) // 4)
        if current and size + line_tokens > target_tokens:
            chunks.append("".join(current))
            current = []
            size = 0
        current.append(line)
        size += line_tokens
    if current:
        chunks.append("".join(current))
    return chunks or [markdown]


def validate_card_decision(
    memory_root: Path, card_rel: str, existing_text: str | None, parsed: dict[str, Any]
) -> tuple[bool, bool, str | None, str | None]:
    """Validate one card decision in memory; returns ``(ok, changed, updated, error)``."""

    action = str(parsed.get("action") or "no_change")
    if action == "no_change":
        return True, False, None, None
    resolve_confined_card_path(memory_root, card_rel)
    withdrawn = {str(value).strip("[]") for value in parsed.get("withdrawn_refs") or ()}
    edit_mode = str(parsed.get("edit_mode") or "none")
    if existing_text is not None and requires_targeted_edits(existing_text):
        return _outcome(
            apply_targeted_hunks(existing_text, _hunks(parsed), allowed_withdrawn_markers=withdrawn)
        )
    if edit_mode == "targeted_hunks" and existing_text is not None and parsed.get("hunks"):
        return _outcome(
            apply_targeted_hunks(existing_text, _hunks(parsed), allowed_withdrawn_markers=withdrawn)
        )
    new_markdown = parsed.get("updated_markdown")
    if not isinstance(new_markdown, str) or not new_markdown.strip():
        return (
            False,
            False,
            None,
            "an edit was requested but no valid hunks or updated markdown were returned",
        )
    return _outcome(
        apply_full_card_write(existing_text, new_markdown, allowed_withdrawn_markers=withdrawn)
    )


def _hunks(parsed: dict[str, Any]) -> list[TargetedEditHunk]:
    return [
        TargetedEditHunk(find=str(hunk.get("find") or ""), replace=str(hunk.get("replace") or ""))
        for hunk in parsed.get("hunks") or ()
        if isinstance(hunk, dict)
    ]


def _outcome(outcome: CardEditOutcome) -> tuple[bool, bool, str | None, str | None]:
    if not outcome.ok or outcome.updated_text is None:
        return False, False, None, outcome.error or "card edit validation failed"
    if not outcome.changed:
        return True, False, None, None
    return True, True, outcome.updated_text, None


__all__ = [
    "Phase1Result",
    "card_source_diffs",
    "collect_phase1_targets",
    "run_phase1",
    "validate_card_decision",
]
