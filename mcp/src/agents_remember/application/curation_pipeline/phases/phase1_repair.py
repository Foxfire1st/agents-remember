"""Phase 1 citation-fix repair, overview R80.7 relocation, and bounded post-Phase-1 anchor repair."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agents_remember.memory_quality.knowledge_validator.rules_overviews import is_overview

from ..card_editor import (
    check_overview_citations_at_end,
    extract_citation_markers,
    relocate_overview_r80_7_citations,
    resolve_confined_card_path,
)
from ..config import HarnessAbort, StopReason
from ..phases.context import PhaseRun
from ..phases.phase0_prep import load_bundle_json, validate_all_worklist_kinds_mapped

_CARD_PATH_KEYS = ("card", "document", "markdown", "path", "sidecar", "file", "source")


@dataclass(frozen=True, slots=True)
class CardReviewCall:
    """Inputs for invoking the Phase 1 card reviewer during repair rounds."""

    card_rel: str
    existing: str | None
    source_diffs: dict[str, str]
    anchors: list[dict[str, Any]]
    sidecar: dict[str, Any]
    attempt: int = 0
    retry_error: str | None = None
    extra_focus: tuple[tuple[str, ...], tuple[int, ...]] = ((), ())


@dataclass
class AnchorRepairContext:
    """Mutable state carried across Pass-2 and post-Phase-1 anchor repair."""

    trace_by_card: dict[str, dict[str, Any]]
    ref_by_card: dict[str, dict[str, Any]]
    card_call_meta: dict[str, tuple[str, str, str, dict[str, Any]]]
    initial_unresolved: dict[str, set[tuple[str, str]]]
    review_fn: Callable[[PhaseRun, CardReviewCall], tuple[Any, dict[str, Any]]]
    validate_fn: Callable[
        [Path, str, str | None, dict[str, Any]], tuple[bool, bool, str | None, str | None]
    ]
    source_diffs_fn: Callable[
        [str, dict[str, Any] | None, dict[str, Any] | None, dict[str, str]], dict[str, str]
    ]
    load_sidecar_fn: Callable[[Path, str, list[str]], dict[str, Any]]


@dataclass
class _PostRoundTrackers:
    last_edit_error: dict[str, str] = field(default_factory=dict)
    edit_error_count: dict[str, int] = field(default_factory=dict)
    stall_count: dict[str, int] = field(default_factory=dict)
    stall_feedback: dict[str, str] = field(default_factory=dict)


@dataclass
class _PostRoundState:
    trackers: _PostRoundTrackers
    rem_j: dict[str, dict[str, Any]]
    unbacked: dict[str, list[str]]
    new_unres: dict[str, list[tuple[str, str]]]
    post_round: int
    max_rounds: int


@dataclass
class _Pass2State:
    reply: dict[str, Any]
    retry_idx: int
    last_edit_err: dict[str, str]


def citation_fix_clean(reply: dict[str, Any]) -> bool:
    """Return True when ``citation_fix`` succeeded with zero refusals and zero stale/unresolved."""

    refused = _extract_refusals(reply)
    unresolved = reply.get("unresolved") or reply.get("unresolvedTargets") or []
    stale = reply.get("stale") or []
    return bool(reply.get("ok")) and not refused and not unresolved and not stale


def _extract_refusals(reply: dict[str, Any]) -> list[Any]:
    refused = list(reply.get("refused") or ())
    authoring = reply.get("authoring")
    if isinstance(authoring, dict):
        refused.extend(authoring.get("refused") or ())
    return refused


def failed_cards_from_reply(reply: dict[str, Any], candidates: list[str]) -> list[str]:
    """Extract failing onboarding-relative card paths named in a citation_fix reply."""

    candidate_set = set(candidates)
    found: list[str] = []
    entries = _extract_refusals(reply) + list(
        reply.get("unresolved") or reply.get("unresolvedTargets") or ()
    )
    for entry in entries:
        card = _extract_card_path(entry, candidate_set)
        if card and card not in found:
            found.append(card)
    return found


def _extract_card_path(entry: Any, candidates: set[str]) -> str | None:
    if isinstance(entry, str):
        return _normalize_card(entry, candidates)
    if not isinstance(entry, dict):
        return None
    for key in _CARD_PATH_KEYS:
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            card = _normalize_card(val, candidates)
            if card is not None:
                return card
    return None


def _normalize_card(raw: str, candidates: set[str]) -> str | None:
    cleaned = raw.strip().lstrip("./").removeprefix("onboarding/")
    if cleaned.endswith(".json"):
        cleaned = cleaned.removesuffix(".json") + ".md"
    if cleaned in candidates:
        return cleaned
    if not cleaned.endswith(".md") and f"{cleaned}.md" in candidates:
        return f"{cleaned}.md"
    return None


def pass2_citation_fix_and_repair(run: PhaseRun, result: Any, ctx: AnchorRepairContext) -> int:
    """Run Pass-2 citation_fix on edited cards, with bounded LLM repair on named failures."""

    edited = sorted(set(result.edited_cards))
    reply = run.bridge.citation_fix(
        repo_id=run.cfg.ar.repo_id,
        contract_path=str(run.cfg.contract_path),
        documents=edited,
        dry_run=False,
    )
    repaired = int(reply.get("rewrittenCount") or 0)
    if citation_fix_clean(reply):
        return repaired
    last_edit_err: dict[str, str] = {}
    for retry_idx in range(run.cfg.max_card_anchor_retries):
        bad_cards = failed_cards_from_reply(reply, edited)
        if not bad_cards:
            raise HarnessAbort(
                StopReason.ANCHOR_RETRY_EXHAUSTED,
                f"the citation fix refused without naming a card: {json.dumps(reply)[:500]}",
            )
        p2_state = _Pass2State(reply=reply, retry_idx=retry_idx, last_edit_err=last_edit_err)
        for card_rel in bad_cards:
            _repair_one_pass2_card(run, ctx, card_rel, p2_state)
        reply = run.bridge.citation_fix(
            repo_id=run.cfg.ar.repo_id,
            contract_path=str(run.cfg.contract_path),
            documents=sorted(set(bad_cards)),
            dry_run=False,
        )
        repaired += int(reply.get("rewrittenCount") or 0)
        if citation_fix_clean(reply):
            return repaired
    raise HarnessAbort(
        StopReason.ANCHOR_RETRY_EXHAUSTED,
        "the citation fix remained refused after its retry rounds: " + json.dumps(reply)[:500],
    )


def _repair_one_pass2_card(
    run: PhaseRun,
    ctx: AnchorRepairContext,
    card_rel: str,
    p2_state: _Pass2State,
) -> None:
    target = resolve_confined_card_path(run.cfg.memory_root, card_rel)
    existing = target.read_text(encoding="utf-8") if target.is_file() else ""
    ref_entry = ctx.ref_by_card.get(card_rel)
    diffs = ctx.source_diffs_fn(
        card_rel, ctx.trace_by_card.get(card_rel), ref_entry, run.p0.file_diffs
    )
    sidecar = ctx.load_sidecar_fn(
        run.cfg.memory_root,
        card_rel,
        [str(ref) for ref in ((ref_entry or {}).get("judgmentRefs") or ())],
    )
    for local_try in range(2):
        msg = _pass2_retry_message(
            p2_state.reply, p2_state.retry_idx, local_try, p2_state.last_edit_err.get(card_rel)
        )
        call, parsed = ctx.review_fn(
            run,
            CardReviewCall(
                card_rel=card_rel,
                existing=existing,
                source_diffs=diffs,
                anchors=list((ref_entry or {}).get("judgmentAnchors") or ()),
                sidecar=sidecar,
                attempt=90 + p2_state.retry_idx * 2 + local_try,
                retry_error=msg,
            ),
        )
        ok, changed, updated, err = ctx.validate_fn(run.cfg.memory_root, card_rel, existing, parsed)
        if ok:
            if changed and updated is not None:
                target.write_text(updated, encoding="utf-8")
            p2_state.last_edit_err.pop(card_rel, None)
            ctx.card_call_meta[card_rel] = (
                call.call_id,
                call.prompt_sha256,
                call.reasoning_text,
                parsed,
            )
            return
        p2_state.last_edit_err[card_rel] = str(err or "card edit validation failed")
    if p2_state.retry_idx + 1 >= run.cfg.max_card_anchor_retries:
        raise HarnessAbort(
            StopReason.ANCHOR_RETRY_EXHAUSTED,
            f"Pass-2 citation_fix retry edit failed for {card_rel}: {p2_state.last_edit_err[card_rel]}",
        )


def _pass2_retry_message(
    reply: dict[str, Any], retry_idx: int, local_try: int, previous_error: str | None
) -> str:
    msg = (
        f"Pass-2 citation_fix refusal (retry {retry_idx + 1}, local attempt {local_try + 1}/2):\n"
        f"{json.dumps(reply, ensure_ascii=False)[:1500]}"
    )
    if previous_error:
        msg += (
            f"\nPREVIOUS CARD EDIT REJECTED LOCALLY: {previous_error}\n"
            "Copy every 'find' string verbatim from the card text."
        )
    return msg


def relocate_edited_overviews(run: PhaseRun, result: Any) -> bool:
    """Deterministically relocate R80.7 citations on edited overviews and re-run citation_fix."""

    relocated_cards: list[str] = []
    originals: dict[str, str] = {}
    for card_rel in sorted(set(result.edited_cards)):
        if not is_overview(f"onboarding/{card_rel}"):
            continue
        target = resolve_confined_card_path(run.cfg.memory_root, card_rel)
        if not target.is_file():
            continue
        original = target.read_text(encoding="utf-8")
        if not check_overview_citations_at_end(original):
            continue
        updated, moved = relocate_overview_r80_7_citations(original)
        if moved > 0:
            originals[card_rel] = original
            target.write_text(updated, encoding="utf-8")
            relocated_cards.append(card_rel)
            result.anchor_repair_trace.append(
                {"card": card_rel, "strategy": "r80_7_relocation", "lines": moved}
            )
            run.provenance.deterministic_alignments.append(
                {
                    "kind": "phase1_post_anchor_r80_7_citation_relocate",
                    "card": card_rel,
                    "relocated_lines": moved,
                }
            )
    if not relocated_cards:
        return False
    cf_reply = run.bridge.citation_fix(
        repo_id=run.cfg.ar.repo_id,
        contract_path=str(run.cfg.contract_path),
        documents=relocated_cards,
        dry_run=False,
    )
    if not cf_reply.get("ok"):
        for card_rel, orig_text in originals.items():
            resolve_confined_card_path(run.cfg.memory_root, card_rel).write_text(
                orig_text, encoding="utf-8"
            )
        return False
    result.pass2_repairs_count += int(cf_reply.get("rewrittenCount") or 0)
    return True


def snapshot_unresolved_targets(memory_root: Path, card_rel: str) -> set[tuple[str, str]]:
    """Snapshot existing ``(ref_num, target_text)`` unresolved targets in a card's sidecar."""

    sc_path = resolve_confined_card_path(memory_root, card_rel).with_suffix(".json")
    if not sc_path.is_file():
        return set()
    try:
        doc = json.loads(sc_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    refs = doc.get("references") if isinstance(doc, dict) else {}
    if not isinstance(refs, dict):
        return set()
    found: set[tuple[str, str]] = set()
    for rnum, rval in refs.items():
        if not isinstance(rval, dict):
            continue
        for tgt in rval.get("targets") or ():
            if isinstance(tgt, dict) and tgt.get("kind") == "unresolved":
                found.add((str(rnum), str(tgt.get("text") or "")))
    return found


def find_new_unresolved_targets(
    memory_root: Path,
    card_rels: list[str],
    initial_unresolved: dict[str, set[tuple[str, str]]],
) -> dict[str, list[tuple[str, str]]]:
    """Detect newly introduced unresolved target entries on edited cards."""

    out: dict[str, list[tuple[str, str]]] = {}
    for card_rel in sorted(set(card_rels)):
        cur = snapshot_unresolved_targets(memory_root, card_rel)
        prev_texts = {text for _, text in (initial_unresolved.get(card_rel) or set())}
        added = sorted((ref, text) for ref, text in cur if text not in prev_texts)
        if added:
            out[card_rel] = added
    return out


def find_unbacked_markers(memory_root: Path, card_rels: list[str]) -> dict[str, list[str]]:
    """Detect ``[n]`` citation markers in markdown missing from the card's sidecar references."""

    missing: dict[str, list[str]] = {}
    for card_rel in sorted(set(card_rels)):
        md_path = resolve_confined_card_path(memory_root, card_rel)
        if not md_path.is_file():
            continue
        md_markers = extract_citation_markers(md_path.read_text(encoding="utf-8"))
        if not md_markers:
            continue
        sc_refs = _read_sidecar_ref_keys(md_path.with_suffix(".json"))
        unbacked = sorted(md_markers - sc_refs, key=int)
        if unbacked:
            missing[card_rel] = unbacked
    return missing


def _read_sidecar_ref_keys(sc_path: Path) -> set[str]:
    if not sc_path.is_file():
        return set()
    try:
        doc = json.loads(sc_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return set()
    refs = doc.get("references") if isinstance(doc, dict) else {}
    return {str(key) for key in refs} if isinstance(refs, dict) else set()


def remaining_judgment_cards(bundle: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Map card path to sidecar entry for every card still carrying judgment anchors."""

    ref_anchors = (bundle.get("obligations") or {}).get("referenceAnchors") or {}
    return {
        str(sidecar["document"]): sidecar
        for sidecar in ref_anchors.get("bySidecar") or ()
        if isinstance(sidecar, dict)
        and isinstance(sidecar.get("document"), str)
        and int(sidecar.get("judgmentCount") or 0) > 0
    }


def run_post_phase1_anchor_repair(
    run: PhaseRun, result: Any, post_bundle: dict[str, Any], ctx: AnchorRepairContext
) -> dict[str, Any]:
    """Iteratively repair remaining judgment anchors, unbacked markers, and new unresolved targets."""

    trackers = _PostRoundTrackers()
    max_rounds = max(run.cfg.max_card_anchor_retries, run.cfg.max_monotonic_anchor_rounds)
    rem_j, unbacked, new_unres = _scan_anchor_deficits(run, result, post_bundle, ctx)
    needing = sorted(set(rem_j) | set(unbacked) | set(new_unres))
    post_round = 0
    while needing and post_round < max_rounds:
        post_round += 1
        r_state = _PostRoundState(
            trackers=trackers,
            rem_j=rem_j,
            unbacked=unbacked,
            new_unres=new_unres,
            post_round=post_round,
            max_rounds=max_rounds,
        )
        before_map, trace_map = _run_one_post_round(run, result, ctx, needing, r_state)
        cf_reply = run.bridge.citation_fix(
            repo_id=run.cfg.ar.repo_id,
            contract_path=str(run.cfg.contract_path),
            documents=needing,
            dry_run=False,
        )
        result.pass2_repairs_count += int(cf_reply.get("rewrittenCount") or 0)
        post_bundle = _reload_bundle(run)
        rem_j, unbacked, new_unres = _scan_anchor_deficits(run, result, post_bundle, ctx)
        needing = sorted(set(rem_j) | set(unbacked) | set(new_unres))
        _enforce_monotonic_progress(
            before_map,
            trace_map,
            (rem_j, unbacked, new_unres),
            trackers,
            (cf_reply, post_round, max_rounds),
        )
    if needing:
        raise HarnessAbort(
            StopReason.ANCHOR_RETRY_EXHAUSTED,
            f"Phase 1 cards still have unbacked_markers={unbacked} or "
            f"remaining_judgment_cards={sorted(rem_j)} after {post_round} round(s) (cap={max_rounds}).",
        )
    return post_bundle


def _scan_anchor_deficits(
    run: PhaseRun, result: Any, bundle: dict[str, Any], ctx: AnchorRepairContext
) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]], dict[str, list[tuple[str, str]]]]:
    return (
        remaining_judgment_cards(bundle),
        find_unbacked_markers(run.cfg.memory_root, result.edited_cards),
        find_new_unresolved_targets(
            run.cfg.memory_root, result.edited_cards, ctx.initial_unresolved
        ),
    )


def _reload_bundle(run: PhaseRun) -> dict[str, Any]:
    bundle = load_bundle_json(
        run.bridge.knowledge_read(
            view="curation_bundle",
            contractPath=str(run.cfg.contract_path),
            memoryRoot=str(run.cfg.memory_root),
        )
    )
    validate_all_worklist_kinds_mapped(bundle)
    return bundle


def _run_one_post_round(
    run: PhaseRun,
    result: Any,
    ctx: AnchorRepairContext,
    needing: list[str],
    r_state: _PostRoundState,
) -> tuple[dict[str, tuple[int, int, bool]], dict[str, dict[str, Any]]]:
    before_map: dict[str, tuple[int, int, bool]] = {}
    trace_map: dict[str, dict[str, Any]] = {}
    for card_rel in needing:
        entry = _repair_one_post_card(run, result, ctx, card_rel, r_state)
        before_map[card_rel] = entry[0]
        trace_map[card_rel] = entry[1]
    return before_map, trace_map


def _repair_one_post_card(
    run: PhaseRun,
    result: Any,
    ctx: AnchorRepairContext,
    card_rel: str,
    r_state: _PostRoundState,
) -> tuple[tuple[int, int, bool], dict[str, Any]]:
    rem_sc = r_state.rem_j.get(card_rel)
    unb = r_state.unbacked.get(card_rel) or []
    unres = r_state.new_unres.get(card_rel) or []
    target = resolve_confined_card_path(run.cfg.memory_root, card_rel)
    existing = target.read_text(encoding="utf-8") if target.is_file() else ""
    j_before = int((rem_sc or {}).get("judgmentCount") or 0)
    u_before = len(unb) + len(unres)
    extra_refs = tuple(sorted(set(unb) | {ref for ref, _ in unres}))
    sidecar_refs = sorted(
        {str(ref) for ref in ((rem_sc or {}).get("judgmentRefs") or ())} | set(extra_refs)
    )
    retry_msg = _post_phase1_retry_message(
        rem_sc,
        unb,
        unres,
        r_state.trackers.last_edit_error.get(card_rel),
        r_state.trackers.stall_feedback.get(card_rel),
    )
    diffs = ctx.source_diffs_fn(
        card_rel,
        ctx.trace_by_card.get(card_rel),
        rem_sc or ctx.ref_by_card.get(card_rel),
        run.p0.file_diffs,
    )
    call, parsed = ctx.review_fn(
        run,
        CardReviewCall(
            card_rel=card_rel,
            existing=existing,
            source_diffs=diffs,
            anchors=list((rem_sc or {}).get("judgmentAnchors") or ()),
            sidecar=ctx.load_sidecar_fn(run.cfg.memory_root, card_rel, sidecar_refs),
            attempt=100 + r_state.post_round,
            retry_error=retry_msg,
            extra_focus=(extra_refs, ()),
        ),
    )
    ok, changed, updated, err = ctx.validate_fn(run.cfg.memory_root, card_rel, existing, parsed)
    if not ok:
        return _handle_post_edit_failure(
            result,
            r_state.trackers,
            card_rel,
            (j_before, u_before, existing),
            (parsed, err, r_state.post_round, r_state.max_rounds),
        )
    r_state.trackers.last_edit_error.pop(card_rel, None)
    if changed and updated is not None:
        _check_content_retention(card_rel, existing, updated, parsed)
        target.write_text(updated, encoding="utf-8")
        if card_rel not in result.edited_cards:
            result.edited_cards.append(card_rel)
    after_text = updated if (changed and updated is not None) else existing
    ctx.card_call_meta[card_rel] = (call.call_id, call.prompt_sha256, call.reasoning_text, parsed)
    trace_row = _build_post_success_trace(
        run,
        result,
        card_rel,
        (r_state.post_round, j_before, u_before),
        (after_text, changed, parsed),
    )
    return (j_before, u_before, True), trace_row


def _handle_post_edit_failure(
    result: Any,
    trackers: _PostRoundTrackers,
    card_rel: str,
    before_state: tuple[int, int, str],
    failure_info: tuple[dict[str, Any], str | None, int, int],
) -> tuple[tuple[int, int, bool], dict[str, Any]]:
    j_before, u_before, existing = before_state
    parsed, err, post_round, max_rounds = failure_info
    trackers.last_edit_error[card_rel] = str(err or "card edit validation failed")
    trackers.edit_error_count[card_rel] = trackers.edit_error_count.get(card_rel, 0) + 1
    trace_row = {
        "round": post_round,
        "card_rel": card_rel,
        "judgment_count": j_before,
        "unbacked": u_before,
        "markers": len(extract_citation_markers(existing)),
        "edit_ok": False,
        "error": trackers.last_edit_error[card_rel],
    }
    if parsed.get("dropped_chunk_errors"):
        result.dropped_chunk_errors.extend(parsed["dropped_chunk_errors"])
    result.anchor_repair_trace.append(trace_row)
    if trackers.edit_error_count[card_rel] > 1 or post_round >= max_rounds:
        raise HarnessAbort(
            StopReason.ANCHOR_RETRY_EXHAUSTED,
            f"Post-Phase-1 card repair failed for {card_rel}: {err}",
        )
    return (j_before, u_before, False), trace_row


def _build_post_success_trace(
    run: PhaseRun,
    result: Any,
    card_rel: str,
    counts: tuple[int, int, int],
    edit_info: tuple[str, bool, dict[str, Any]],
) -> dict[str, Any]:
    post_round, j_before, u_before = counts
    after_text, changed, parsed = edit_info
    trace_row: dict[str, Any] = {
        "round": post_round,
        "card_rel": card_rel,
        "judgment_count": j_before,
        "unbacked": u_before,
        "markers": len(extract_citation_markers(after_text)),
        "edit_ok": True,
        "changed": changed,
    }
    if parsed.get("dropped_chunk_errors"):
        result.dropped_chunk_errors.extend(parsed["dropped_chunk_errors"])
    wrapped = int(parsed.get("normalized_headerless_3col_blocks") or 0)
    if wrapped > 0:
        trace_row["normalized_headerless_3col_blocks"] = wrapped
        run.provenance.deterministic_alignments.append(
            {
                "kind": "phase1_headerless_3col_citation_table_wrap",
                "card": card_rel,
                "wrapped_blocks": wrapped,
            }
        )
    result.anchor_repair_trace.append(trace_row)
    return trace_row


def _check_content_retention(
    card_rel: str, before_text: str, after_text: str, parsed: dict[str, Any]
) -> None:
    before_bytes = len(before_text.encode("utf-8"))
    if before_bytes < 1024:
        return
    withdrawn = {str(ref).strip("[]") for ref in (parsed.get("withdrawn_refs") or ())}
    after_bytes = len(after_text.encode("utf-8"))
    if after_bytes < int(before_bytes * 0.5) and not withdrawn:
        raise HarnessAbort(
            StopReason.ANCHOR_RETRY_EXHAUSTED,
            f"Post-Phase-1 repair shrank {card_rel} from {before_bytes}B to {after_bytes}B "
            "without withdrawn_refs.",
        )


def _enforce_monotonic_progress(
    before_map: dict[str, tuple[int, int, bool]],
    trace_map: dict[str, dict[str, Any]],
    after_deficits: tuple[
        dict[str, dict[str, Any]], dict[str, list[str]], dict[str, list[tuple[str, str]]]
    ],
    trackers: _PostRoundTrackers,
    round_state: tuple[dict[str, Any], int, int],
) -> None:
    rem_j, unbacked, new_unres = after_deficits
    cf_reply, post_round, max_rounds = round_state
    for card_rel, (j_before, u_before, edit_ok) in before_map.items():
        j_after = int((rem_j.get(card_rel) or {}).get("judgmentCount") or 0)
        u_after = len(unbacked.get(card_rel) or ()) + len(new_unres.get(card_rel) or ())
        if card_rel in trace_map:
            trace_map[card_rel]["judgment_count"] = j_after
            trace_map[card_rel]["unbacked"] = u_after
        if not edit_ok or (j_after == 0 and u_after == 0):
            continue
        improved = (
            (j_after + u_after) < (j_before + u_before)
            and j_after <= j_before
            and u_after <= u_before
        )
        if improved:
            trackers.stall_feedback.pop(card_rel, None)
            continue
        trackers.stall_count[card_rel] = trackers.stall_count.get(card_rel, 0) + 1
        if trackers.stall_count[card_rel] == 1 and post_round < max_rounds:
            _record_stall_retry(
                card_rel, (j_before, u_before, j_after, u_after), cf_reply, trace_map, trackers
            )
            continue
        raise HarnessAbort(
            StopReason.ANCHOR_RETRY_EXHAUSTED,
            f"Post-Phase-1 anchor repair stalled on {card_rel} at round {post_round}: "
            f"({j_before}, {u_before}) -> ({j_after}, {u_after}).",
        )


def _record_stall_retry(
    card_rel: str,
    counts: tuple[int, int, int, int],
    cf_reply: dict[str, Any],
    trace_map: dict[str, dict[str, Any]],
    trackers: _PostRoundTrackers,
) -> None:
    j_before, u_before, j_after, u_after = counts
    msg = (
        f"Previous post-repair round stalled on {card_rel}: "
        f"(judgmentCount={j_before}, unbacked={u_before}) -> ({j_after}, {u_after}). "
        f"citation_fix feedback: {json.dumps(cf_reply, ensure_ascii=False)[:800]}"
    )
    if card_rel in trace_map and trace_map[card_rel].get("changed") is False:
        msg = (
            f"Previous post-repair returned no_change on {card_rel}; emit targeted hunks or "
            "withdrawn_refs on this retry. " + msg
        )
    trackers.stall_feedback[card_rel] = msg
    if card_rel in trace_map:
        trace_map[card_rel]["stall_retry_granted"] = True


def _post_phase1_retry_message(
    rem_sc: dict[str, Any] | None,
    unbacked: list[str],
    new_unresolved: list[tuple[str, str]],
    last_edit_error: str | None,
    stall_feedback: str | None,
) -> str:
    parts: list[str] = []
    if rem_sc:
        parts.append(
            f"Remaining R198.1 judgmentCount={rem_sc.get('judgmentCount')} "
            f"refs={rem_sc.get('judgmentRefs')}."
        )
    if unbacked:
        parts.append(f"Unbacked citation markers missing from sidecar: {unbacked}.")
    if new_unresolved:
        parts.append(f"Newly introduced unresolved citation targets: {new_unresolved}.")
    if stall_feedback:
        parts.append(stall_feedback)
    if last_edit_error:
        parts.append(f"Previous local card edit error: {last_edit_error}")
    return "\n".join(parts)


__all__ = [
    "AnchorRepairContext",
    "CardReviewCall",
    "citation_fix_clean",
    "failed_cards_from_reply",
    "find_new_unresolved_targets",
    "find_unbacked_markers",
    "pass2_citation_fix_and_repair",
    "relocate_edited_overviews",
    "remaining_judgment_cards",
    "run_post_phase1_anchor_repair",
    "snapshot_unresolved_targets",
]
