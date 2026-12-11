"""Step 3C bounded map-reduce fallback for oversized Phase 2b invariant slices."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from ..config import (
    VERBATIM_SYNTH_FLOOR,
    HarnessAbort,
    StopReason,
    compute_phase2b_verbatim_synth_cap,
)
from ..model_calls import CallRecord, ModelCallSpec
from ..phases.context import PhaseRun
from ..phases.phase2_support import (
    deduplicate_hunk_diff_blocks,
    extract_proof_hunk_critical_lines,
    partition_hunks_with_local_dedup,
    proof_hunk_has_changed_expected_value,
    scope_verified_tests_for_invariant,
    split_hunks_realization_vs_proof,
    validate_hunk_map_coverage,
)
from ..prompt_requests import (
    Phase2bHunkMapPromptRequest,
    Phase2bProofMapPromptRequest,
    Phase2bSynthesisPromptRequest,
)
from ..prompts import (
    build_phase2b_hunk_map_prompt,
    build_phase2b_proof_hunk_map_prompt,
    build_phase2b_sidecar_map_prompt,
    build_phase2b_synthesis_prompt,
)
from ..provenance import ProvenanceItem


@dataclass(frozen=True, slots=True)
class MapReduceInputs:
    """Inputs for running map-reduce synthesis on one oversized Phase 2b invariant."""

    item: dict[str, Any]
    record: dict[str, Any]
    entries: list[dict[str, Any]]
    extra_diffs: dict[str, str]
    covers: list[str]
    escalation_trigger: str | None = None


@dataclass
class _MapState:
    inv_id: str
    anchors: list[dict[str, Any]]
    anchors_meta: list[dict[str, Any]]
    sys_tokens: int
    parent_call_ids: list[str] = field(default_factory=list)
    mapped_summaries: list[dict[str, Any]] = field(default_factory=list)
    unclear_hunks: list[dict[str, Any]] = field(default_factory=list)


def run_phase2b_map_reduce(
    run: PhaseRun, inputs: MapReduceInputs
) -> tuple[CallRecord, tuple[str, ...]]:
    """Run bounded map-reduce on an oversized Phase 2b invariant slice and return the synthesis call."""

    inv_id = str(inputs.item.get("invariantId") or "")
    compact_cap = max(VERBATIM_SYNTH_FLOOR, run.cfg.llm.slice_token_cap)
    verbatim_cap = compute_phase2b_verbatim_synth_cap(
        compact_cap=compact_cap,
        server_max_context=run.cfg.llm.server_max_context,
        max_tokens=run.cfg.llm.max_tokens,
    )
    anchors = [a for a in (inputs.item.get("anchors") or ()) if isinstance(a, dict)]
    state = _MapState(
        inv_id=inv_id,
        anchors=anchors,
        anchors_meta=_slim_anchors_meta(anchors),
        sys_tokens=run.llm.token_gate.count_text(run.p0.static_system_prompt).tokens,
    )
    real_hunks, proof_hunks, non_anchor_hunks = split_hunks_realization_vs_proof(
        inputs.item, inputs.entries, inputs.extra_diffs
    )
    if non_anchor_hunks:
        _map_non_anchor_hunks(run, inputs, state, non_anchor_hunks)
    verbatim = list(real_hunks) + list(proof_hunks) + list(state.unclear_hunks)
    synth_entries = list(inputs.entries)
    synth_tests = run.p0.verified_test_nodeids
    synth_prompt, synth_tokens = _build_and_measure_synth(
        run, inputs, state, (verbatim, synth_entries, synth_tests)
    )
    if synth_tokens > compact_cap and synth_entries:
        synth_entries = _maybe_map_sidecars(run, inputs, state, synth_entries)
        synth_prompt, synth_tokens = _build_and_measure_synth(
            run, inputs, state, (verbatim, synth_entries, synth_tests)
        )
    if synth_tokens > compact_cap:
        synth_tests = scope_verified_tests_for_invariant(
            run.p0.verified_test_nodeids, anchors, verbatim, inputs.entries, state.mapped_summaries
        )
        synth_prompt, synth_tokens = _build_and_measure_synth(
            run, inputs, state, (verbatim, synth_entries, synth_tests)
        )
    if synth_tokens > compact_cap and proof_hunks:
        verbatim = _map_proof_hunks(run, inputs, state, real_hunks, proof_hunks)
        synth_prompt, synth_tokens = _build_and_measure_synth(
            run, inputs, state, (verbatim, synth_entries, synth_tests)
        )
    if synth_tokens > verbatim_cap:
        raise HarnessAbort(
            StopReason.SLICE_OVERFLOW,
            f"Verbatim hunks for {inv_id!r} require {synth_tokens} tokens, exceeding cap {verbatim_cap}.",
        )
    call = run.llm.call_json(
        ModelCallSpec(
            phase="phase2b_invariants_synthesis",
            slice_label=f"{inv_id}#synthesis",
            system_prompt=run.p0.static_system_prompt,
            user_prompt=synth_prompt,
            cap_override=verbatim_cap,
        )
    )
    return call, tuple(state.parent_call_ids)


def _slim_anchors_meta(anchors: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "entryId": a.get("entryId"),
            "entryKind": a.get("entryKind"),
            "entryClass": a.get("entryClass"),
            "path": a.get("path"),
            "baseSpan": a.get("baseSpan"),
            "candidateSpan": a.get("candidateSpan"),
        }
        for a in anchors
    ]


def _map_non_anchor_hunks(
    run: PhaseRun,
    inputs: MapReduceInputs,
    state: _MapState,
    non_anchor_hunks: list[dict[str, Any]],
) -> None:
    map_tests = scope_verified_tests_for_invariant(
        run.p0.verified_test_nodeids, state.anchors, non_anchor_hunks, inputs.entries, []
    )
    overhead = _map_overhead(run, state, inputs.record, map_tests)
    chunks = partition_hunks_with_local_dedup(
        non_anchor_hunks,
        token_gate=run.llm.token_gate,
        base_overhead_tokens=overhead,
        slice_label=f"phase2b_map:{state.inv_id}",
    )
    results: list[dict[str, Any] | None] = []
    for idx, chunk in enumerate(chunks):
        prompt = build_phase2b_hunk_map_prompt(
            Phase2bHunkMapPromptRequest(
                invariant_id=state.inv_id,
                chunk_index=idx,
                total_chunks=len(chunks),
                invariant_record=inputs.record,
                anchors_meta=state.anchors_meta,
                hunks=chunk,
                verified_tests=map_tests,
            )
        )
        mcall = run.llm.call_json(
            ModelCallSpec(
                phase="phase2b_invariants_map",
                slice_label=f"{state.inv_id}#hunk_chunk{idx}",
                system_prompt=run.p0.static_system_prompt,
                user_prompt=prompt,
            )
        )
        _record_map_call(run, state, "phase2b_map", f"{state.inv_id}#hunk_chunk{idx}", mcall)
        results.append(mcall.parsed_json)
    summaries, unclear = validate_hunk_map_coverage(
        non_anchor_hunks, results, invariant_id=state.inv_id
    )
    state.mapped_summaries.extend(summaries)
    state.unclear_hunks.extend(unclear)


def _maybe_map_sidecars(
    run: PhaseRun,
    inputs: MapReduceInputs,
    state: _MapState,
    entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    raw_tokens = run.llm.token_gate.count_text(json.dumps(entries, separators=(",", ":"))).tokens
    if raw_tokens <= 1_000:
        return entries
    overhead = (
        state.sys_tokens
        + run.llm.token_gate.count_text(json.dumps(inputs.record, separators=(",", ":"))).tokens
        + 800
    )
    chunks = run.llm.token_gate.partition_items(
        entries,
        render_item=lambda item: json.dumps(item, separators=(",", ":")),
        base_overhead_tokens=overhead,
        slice_label=f"phase2b_sidecar_map:{state.inv_id}",
    )
    expected_ids = {str(e.get("id") or "") for e in entries if e.get("id")}
    mapped: dict[str, dict[str, Any]] = {}
    for idx, chunk in enumerate(chunks):
        prompt = build_phase2b_sidecar_map_prompt(
            invariant_id=state.inv_id,
            chunk_index=idx,
            total_chunks=len(chunks),
            invariant_record=inputs.record,
            sidecar_entries=chunk,
        )
        scall = run.llm.call_json(
            ModelCallSpec(
                phase="phase2b_sidecar_map",
                slice_label=f"{state.inv_id}#sidecar_chunk{idx}",
                system_prompt=run.p0.static_system_prompt,
                user_prompt=prompt,
            )
        )
        _record_map_call(
            run, state, "phase2b_sidecar_map", f"{state.inv_id}#sidecar_chunk{idx}", scall
        )
        _collect_sidecar_summaries(scall.parsed_json, state.inv_id, idx, mapped)
    missing = sorted(expected_ids - set(mapped))
    if missing:
        raise HarnessAbort(
            StopReason.LLM_SCHEMA_INVALID,
            f"Phase 2b sidecar map for {state.inv_id}: missing sidecar summary for {missing[:10]}.",
        )
    return [mapped[eid] for eid in sorted(mapped)]


def _collect_sidecar_summaries(
    parsed: dict[str, Any], inv_id: str, idx: int, out: dict[str, dict[str, Any]]
) -> None:
    raw_list = parsed.get("sidecar_summaries")
    if not isinstance(raw_list, list):
        raise HarnessAbort(
            StopReason.LLM_SCHEMA_INVALID,
            f"Phase 2b sidecar map for {inv_id}: chunk {idx} returned malformed sidecar_summaries.",
        )
    for row in raw_list:
        if isinstance(row, dict) and row.get("entry_id"):
            out[str(row["entry_id"])] = row


def _map_proof_hunks(
    run: PhaseRun,
    inputs: MapReduceInputs,
    state: _MapState,
    real_hunks: list[dict[str, Any]],
    proof_hunks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    enriched = [{**h, "critical_lines": extract_proof_hunk_critical_lines(h)} for h in proof_hunks]
    crit_by_id = {str(h["hunk_id"]): list(h["critical_lines"]) for h in enriched}
    map_tests = scope_verified_tests_for_invariant(
        run.p0.verified_test_nodeids, state.anchors, proof_hunks, inputs.entries, []
    )
    chunks = partition_hunks_with_local_dedup(
        enriched,
        token_gate=run.llm.token_gate,
        base_overhead_tokens=_map_overhead(run, state, inputs.record, map_tests),
        slice_label=f"phase2b_proof_map:{state.inv_id}",
    )
    results: list[dict[str, Any] | None] = []
    for idx, chunk in enumerate(chunks):
        prompt = build_phase2b_proof_hunk_map_prompt(
            Phase2bProofMapPromptRequest(
                invariant_id=state.inv_id,
                chunk_index=idx,
                total_chunks=len(chunks),
                invariant_record=inputs.record,
                anchors_meta=state.anchors_meta,
                proof_hunks_with_critical=chunk,
                verified_tests=map_tests,
            )
        )
        pcall = run.llm.call_json(
            ModelCallSpec(
                phase="phase2b_proof_map",
                slice_label=f"{state.inv_id}#proof_chunk{idx}",
                system_prompt=run.p0.static_system_prompt,
                user_prompt=prompt,
            )
        )
        _record_map_call(run, state, "phase2b_proof_map", f"{state.inv_id}#proof_chunk{idx}", pcall)
        results.append(pcall.parsed_json)
    summaries, unclear = validate_hunk_map_coverage(proof_hunks, results, invariant_id=state.inv_id)
    unclear = _escalate_changed_proof_assertions(summaries, unclear, proof_hunks, crit_by_id)
    state.mapped_summaries.extend(summaries)
    return list(real_hunks) + list(state.unclear_hunks) + unclear


def _escalate_changed_proof_assertions(
    summaries: list[dict[str, Any]],
    unclear: list[dict[str, Any]],
    proof_hunks: list[dict[str, Any]],
    crit_by_id: dict[str, list[str]],
) -> list[dict[str, Any]]:
    unclear_ids = {str(u["hunk_id"]) for u in unclear}
    proof_by_id = {str(h["hunk_id"]): h for h in proof_hunks}
    promoted = list(unclear)
    for summary in summaries:
        hid = str(summary["hunk_id"])
        crit = crit_by_id.get(hid, [])
        summary["critical_lines"] = crit
        if proof_hunk_has_changed_expected_value(crit):
            summary["behaviour_change"] = "unclear"
            if hid not in unclear_ids:
                unclear_ids.add(hid)
                promoted.append(proof_by_id[hid])
    return promoted


def _map_overhead(
    run: PhaseRun,
    state: _MapState,
    record: dict[str, Any],
    tests: dict[str, list[str]],
) -> int:
    payload = (
        json.dumps(record, separators=(",", ":"))
        + json.dumps(state.anchors_meta, separators=(",", ":"))
        + json.dumps(tests, separators=(",", ":"))
    )
    return state.sys_tokens + run.llm.token_gate.count_text(payload).tokens + 1_200


def _record_map_call(
    run: PhaseRun, state: _MapState, kind: str, key: str, call: CallRecord
) -> None:
    state.parent_call_ids.append(call.call_id)
    run.provenance.record(
        ProvenanceItem(
            item_kind=kind,
            item_key=key,
            source_call_id=call.call_id,
            phase=kind,
            prompt_sha256=call.prompt_sha256,
            model_reasoning=call.reasoning_text,
        )
    )


def _build_and_measure_synth(
    run: PhaseRun,
    inputs: MapReduceInputs,
    state: _MapState,
    payload: tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[str]]],
) -> tuple[str, int]:
    verbatim, entries, tests = payload
    item_meta = {
        "worklistItemId": inputs.item.get("worklistItemId"),
        "worklistItemKind": inputs.item.get("worklistItemKind"),
        "invariantId": state.inv_id,
        "anchors": state.anchors,
    }
    prompt = build_phase2b_synthesis_prompt(
        Phase2bSynthesisPromptRequest(
            item_meta=item_meta,
            invariant_record=inputs.record,
            verbatim_hunks=deduplicate_hunk_diff_blocks(verbatim),
            mapped_hunk_summaries=state.mapped_summaries,
            realization_entries=entries,
            verified_tests=tests,
            task_doc_ref=run.p0.task_doc_rel_str,
            required_cover_entry_ids=inputs.covers,
            escalation_trigger=inputs.escalation_trigger,
        )
    )
    tokens = run.llm.token_gate.count_messages(
        [
            {"role": "system", "content": run.p0.static_system_prompt},
            {"role": "user", "content": prompt},
        ]
    )
    return prompt, tokens


__all__ = ["MapReduceInputs", "run_phase2b_map_reduce"]
