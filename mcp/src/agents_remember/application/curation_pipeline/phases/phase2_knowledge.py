"""Phase 2: judge every worklist item the bundle raises and emit the handoff rows.

The phase walks the bundle in dependency order: 2a settles unexplained hunks, 2b re-reads the
invariants the diff touches (falling back to bounded map-reduce on oversized slices), the
same-file screen re-checks live invariants in changed files under verbatim quote grounding, 2d
answers generic worklist items, 2c reconciles families and routes (including any family surfaced
by 2b/2d), and 2e closes only residual uncovered hunks or unassigned new invariants.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agents_remember.models.knowledge.effect import ADMITTED_EFFECT_LABELS

from ..model_calls import CallRecord, ModelCallSpec
from ..phases.context import PhaseRun
from ..phases.phase2_families import (
    reached_families,
    route_condition_items,
    run_phase2c,
    run_phase2d,
    run_phase2e,
)
from ..phases.phase2_map_reduce import MapReduceInputs, run_phase2b_map_reduce
from ..phases.phase2_support import (
    CallOrigin,
    EmittedBatch,
    build_invariant_quote_corpus,
    load_same_file_live_invariants,
    load_stored_record,
    partition_hunks_with_local_dedup,
    register_emitted,
    sanitize_keep_entry,
    sanitize_keep_record,
    validate_quote_grounding,
)
from ..prompt_requests import (
    Phase2aUnexplainedPromptRequest,
    Phase2bInvariantPromptRequest,
    Phase2bSameFilePromptRequest,
)
from ..prompts import (
    build_phase2a_unexplained_prompt,
    build_phase2b_invariant_prompt,
    build_phase2b_same_file_prompt,
)
from ..provenance import ProvenanceItem

_VALID_EFFECTS = frozenset(ADMITTED_EFFECT_LABELS)


@dataclass
class Phase2Result:
    """Every invariant, family and generic worklist decision this phase made."""

    invariant_outcomes: dict[str, dict[str, Any]] = field(default_factory=dict)
    invariant_realization_files: dict[str, set[str]] = field(default_factory=dict)
    invariant_original_inputs: dict[str, dict[str, Any]] = field(default_factory=dict)
    stored_base_by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    record_path_by_id: dict[str, str] = field(default_factory=dict)
    new_invariants_from_2a: list[dict[str, Any]] = field(default_factory=list)
    explained_hunk_subjects: set[str] = field(default_factory=set)
    quote_grounding_downgrades: list[dict[str, Any]] = field(default_factory=list)
    same_file_screening_decisions: list[dict[str, Any]] = field(default_factory=list)
    same_file_invariants_flagged: set[str] = field(default_factory=set)
    same_file_emitted_entry_ids: dict[str, list[str]] = field(default_factory=dict)
    family_outcomes: dict[str, dict[str, Any]] = field(default_factory=dict)
    reached_families: set[str] = field(default_factory=set)
    generic_outcomes: dict[str, dict[str, Any]] = field(default_factory=dict)
    residual_closed: bool = False


@dataclass(frozen=True, slots=True)
class BundleCatalogs:
    """The bundle's three catalogs, read once."""

    invariants: dict[str, dict[str, Any]]
    families: dict[str, dict[str, Any]]
    obligations: dict[str, Any]

    @classmethod
    def from_bundle(cls, bundle: dict[str, Any]) -> BundleCatalogs:
        return cls(
            invariants=dict(bundle.get("invariantCatalog") or {}),
            families=dict(bundle.get("familyCatalog") or {}),
            obligations=dict(bundle.get("obligations") or {}),
        )

    @property
    def invariant_briefs(self) -> list[dict[str, Any]]:
        return [
            {
                "id": iid,
                "title": rec.get("title"),
                "statement": rec.get("statement"),
                "status": rec.get("status"),
            }
            for iid, rec in sorted(self.invariants.items())
            if rec.get("status") != "retired"
        ]


@dataclass(frozen=True, slots=True)
class InvariantInputs:
    """One touched/stale invariant's bounded judgment inputs."""

    item: dict[str, Any]
    record: dict[str, Any]
    base: dict[str, Any] | None
    entries: list[dict[str, Any]]
    extra_diffs: dict[str, str]
    covers: list[str]


def run_phase2(
    run: PhaseRun, bundle: dict[str, Any], result_out: Phase2Result | None = None
) -> Phase2Result:
    """Execute Phase 2a -> 2b -> 2b-bis -> 2d -> 2c -> 2e over the post-Phase-1 bundle."""

    result = result_out or Phase2Result()
    catalogs = BundleCatalogs.from_bundle(bundle)
    briefs, result.stored_base_by_id, result.record_path_by_id, _ = load_same_file_live_invariants(
        run.cfg.memory_root, list(run.p0.file_diffs)
    )
    _phase2a(run, bundle, catalogs, result)
    _phase2b(run, bundle, catalogs, result)
    _phase2b_same_file(run, briefs, result)
    run_phase2d(run, bundle, result)
    run_phase2c(run, bundle, catalogs, result)
    run_phase2e(run, bundle, catalogs, result)
    return result


def _phase2a(
    run: PhaseRun, bundle: dict[str, Any], catalogs: BundleCatalogs, result: Phase2Result
) -> None:
    for path, items in sorted(_unexplained_by_file(bundle).items()):
        covered = [item for item in items if item.get("coverageState") == "covered"]
        if not covered:
            continue
        chunks = partition_hunks_with_local_dedup(
            covered,
            token_gate=run.llm.token_gate,
            base_overhead_tokens=4_000,
            slice_label=f"phase2a:{path}",
        )
        for index, chunk in enumerate(chunks):
            prompt = build_phase2a_unexplained_prompt(
                Phase2aUnexplainedPromptRequest(
                    path=path,
                    items=chunk,
                    candidate_invariants=catalogs.invariant_briefs,
                    verified_tests=run.p0.verified_test_nodeids,
                    task_doc_ref=run.p0.task_doc_rel_str,
                    shared_has_verified_tests=run.p0.leaf_shared_has_verified_tests,
                )
            )
            call = run.llm.call_json(
                ModelCallSpec(
                    phase="phase2a_unexplained",
                    slice_label=f"{path}#chunk{index}",
                    system_prompt=run.p0.static_system_prompt,
                    user_prompt=prompt,
                )
            )
            _apply_phase2a_call(call, run, result)


def _apply_phase2a_call(call: CallRecord, run: PhaseRun, result: Phase2Result) -> None:
    parsed = call.parsed_json
    history_rows = _phase2a_no_invariant_rows(parsed, result)
    entries, _records, _rows, _map = register_emitted(
        run.draft,
        run.provenance,
        EmittedBatch(
            entries=[one for one in parsed.get("entries") or () if isinstance(one, dict)],
            records=[one for one in parsed.get("records") or () if isinstance(one, dict)],
            history_rows=history_rows,
        ),
        CallOrigin(
            call_id=call.call_id,
            phase="phase2a_unexplained",
            prompt_sha256=call.prompt_sha256,
            reasoning=call.reasoning_text,
        ),
    )
    for entry in entries:
        if not entry.get("invariant_id") and str(entry.get("kind") or "clause") == "clause":
            result.new_invariants_from_2a.append(
                {
                    "entry_id": entry.get("id"),
                    "title": entry.get("title"),
                    "statement": entry.get("statement"),
                    "target": entry.get("target"),
                }
            )


def _phase2a_no_invariant_rows(
    parsed: dict[str, Any], result: Phase2Result
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for judgment in parsed.get("judgments") or ():
        if not isinstance(judgment, dict):
            continue
        subject = str(judgment.get("row_subject") or "").strip()
        if subject:
            result.explained_hunk_subjects.add(subject)
        if judgment.get("decision") == "no_invariant" and subject:
            rows.append(
                {
                    "subject": subject,
                    "disposition": "no_invariant",
                    "reason": str(
                        judgment.get("reason") or "Local change without a cross-cutting invariant."
                    ),
                }
            )
    return rows


def _unexplained_by_file(bundle: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    seen_groups: set[str] = set()
    for item in bundle.get("unexplainedHunks") or ():
        if item.get("satisfiedBy"):
            continue
        group = str(item.get("identicalGroupId") or "")
        if group:
            if group in seen_groups:
                continue
            seen_groups.add(group)
        grouped.setdefault(str(item.get("path") or "<unknown>"), []).append(item)
    return grouped


def _phase2b(
    run: PhaseRun, bundle: dict[str, Any], catalogs: BundleCatalogs, result: Phase2Result
) -> None:
    linked = sorted(
        (
            item
            for item in bundle.get("linkedItems") or ()
            if isinstance(item, dict) and not item.get("satisfiedBy")
        ),
        key=lambda item: str(item.get("invariantId") or ""),
    )
    for item in linked:
        invariant_id = str(item.get("invariantId") or "")
        inputs = _build_invariant_inputs(run, item, catalogs, result)
        result.invariant_outcomes[invariant_id] = run_phase2b_single_invariant(run, inputs, result)


def _build_invariant_inputs(
    run: PhaseRun, item: dict[str, Any], catalogs: BundleCatalogs, result: Phase2Result
) -> InvariantInputs:
    invariant_id = str(item.get("invariantId") or "")
    record = dict(catalogs.invariants.get(invariant_id) or {"id": invariant_id})
    base = result.stored_base_by_id.get(invariant_id) or load_stored_record(
        run.cfg.memory_root, record.get("recordPath")
    )
    entries = _sidecar_entries(run.cfg.memory_root, invariant_id, list(item.get("anchors") or []))
    result.invariant_realization_files[invariant_id] = {
        str(anchor.get("path")) for anchor in item.get("anchors") or () if anchor.get("path")
    }
    result.invariant_original_inputs[invariant_id] = {
        "item": item,
        "record": record,
        "base": base,
        "realization_entries": entries,
    }
    return InvariantInputs(
        item=item,
        record=record,
        base=base,
        entries=entries,
        extra_diffs=_extra_diffs(run.p0, item),
        covers=required_cover_entry_ids(item),
    )


def run_phase2b_single_invariant(
    run: PhaseRun,
    inputs: InvariantInputs,
    result: Phase2Result,
    *,
    escalation_trigger: str | None = None,
) -> dict[str, Any]:
    """Evaluate one touched/stale invariant (direct or map-reduce) and merge it into the draft."""

    invariant_id = str(inputs.item.get("invariantId") or "")
    winning_call, parsed, parent_calls = _call_phase2b(run, inputs, escalation_trigger)
    parsed = enforce_quote_grounding(parsed, invariant_id, inputs, run.p0, result)
    origin = CallOrigin(
        call_id=winning_call.call_id,
        phase=winning_call.phase,
        prompt_sha256=winning_call.prompt_sha256,
        reasoning=winning_call.reasoning_text,
        namespace_prefix=invariant_id,
        parent_call_ids=parent_calls,
    )
    return _merge_phase2b(run, parsed, invariant_id, inputs, origin)


def _extra_diffs(p0: Any, item: dict[str, Any]) -> dict[str, str]:
    hunk_paths = {str(hunk.get("path") or "") for hunk in item.get("hunks") or ()}
    paths = {str(anchor.get("path") or "") for anchor in item.get("anchors") or ()}
    return {
        path: p0.file_diffs[path] for path in sorted(paths - hunk_paths) if path in p0.file_diffs
    }


def _phase2b_prompt(run: PhaseRun, inputs: InvariantInputs, trigger: str | None = None) -> str:
    return build_phase2b_invariant_prompt(
        Phase2bInvariantPromptRequest(
            item=inputs.item,
            invariant_record=inputs.record,
            realization_entries=inputs.entries,
            verified_tests=run.p0.verified_test_nodeids,
            task_doc_ref=run.p0.task_doc_rel_str,
            full_file_diffs=inputs.extra_diffs,
            required_cover_entry_ids=inputs.covers,
            escalation_trigger=trigger,
            shared_diff_files=run.p0.leaf_shared_diff_files,
            shared_has_verified_tests=run.p0.leaf_shared_has_verified_tests,
        )
    )


def _call_phase2b(
    run: PhaseRun, inputs: InvariantInputs, trigger: str | None = None
) -> tuple[CallRecord, dict[str, Any], tuple[str, ...]]:
    prompt = _phase2b_prompt(run, inputs, trigger)
    est = run.llm.token_gate.count_messages(
        [
            {"role": "system", "content": run.p0.static_system_prompt},
            {"role": "user", "content": prompt},
        ]
    )
    parent_calls: tuple[str, ...] = ()
    if est > run.cfg.llm.slice_token_cap:
        call, parent_calls = run_phase2b_map_reduce(
            run,
            MapReduceInputs(
                item=inputs.item,
                record=inputs.record,
                entries=inputs.entries,
                extra_diffs=inputs.extra_diffs,
                covers=inputs.covers,
                escalation_trigger=trigger,
            ),
        )
    else:
        call = run.llm.call_json(
            ModelCallSpec(
                phase="phase2b_invariants",
                slice_label=str(inputs.item.get("invariantId") or ""),
                system_prompt=run.p0.static_system_prompt,
                user_prompt=prompt,
            )
        )
    parsed = copy.deepcopy(call.parsed_json)
    if inputs.covers and _disposition(parsed) == "no_impact":
        call = _retry_phase2b(
            run, inputs, "cover_retry", "The previous answer could not cover its touched anchors."
        )
        parsed = copy.deepcopy(call.parsed_json)
    if not isinstance(parsed.get("history_row"), dict):
        call = _retry_phase2b(
            run, inputs, "schema_retry", "The previous answer omitted the required history_row."
        )
        parsed = copy.deepcopy(call.parsed_json)
    return call, parsed, parent_calls


def _retry_phase2b(run: PhaseRun, inputs: InvariantInputs, label: str, trigger: str) -> CallRecord:
    prompt = _phase2b_prompt(run, inputs, trigger)
    est = run.llm.token_gate.count_messages(
        [
            {"role": "system", "content": run.p0.static_system_prompt},
            {"role": "user", "content": prompt},
        ]
    )
    if est > run.cfg.llm.slice_token_cap:
        call, _parents = run_phase2b_map_reduce(
            run,
            MapReduceInputs(
                item=inputs.item,
                record=inputs.record,
                entries=inputs.entries,
                extra_diffs=inputs.extra_diffs,
                covers=inputs.covers,
                escalation_trigger=trigger,
            ),
        )
        return call
    return run.llm.call_json(
        ModelCallSpec(
            phase="phase2b_invariants",
            slice_label=f"{inputs.item.get('invariantId')}:{label}",
            system_prompt=run.p0.static_system_prompt,
            user_prompt=prompt,
        )
    )


def _disposition(parsed: dict[str, Any]) -> str:
    row = parsed.get("history_row") if isinstance(parsed.get("history_row"), dict) else {}
    return str(parsed.get("disposition") or row.get("disposition") or "")


def _merge_phase2b(
    run: PhaseRun,
    parsed: dict[str, Any],
    invariant_id: str,
    inputs: InvariantInputs,
    origin: CallOrigin,
) -> dict[str, Any]:
    disposition = _disposition(parsed)
    sanitized_entries = [
        sanitize_keep_entry(entry, inputs.base)
        for entry in parsed.get("entries") or ()
        if isinstance(entry, dict)
    ]
    emitted_ids = [
        str(entry["id"]).strip()
        for entry in sanitized_entries
        if str(entry.get("id") or "").strip()
    ]
    history_row = _normalize_phase2b_history_row(
        parsed.get("history_row"), invariant_id, disposition, inputs.covers, emitted_ids
    )
    sanitized_records = [
        sanitize_keep_record(record, inputs.base)
        for record in parsed.get("records") or ()
        if isinstance(record, dict)
    ]
    _entries, _records, rows, _id_map = register_emitted(
        run.draft,
        run.provenance,
        EmittedBatch(
            entries=sanitized_entries, records=sanitized_records, history_rows=[history_row]
        ),
        origin,
    )
    final_row = rows[0] if rows else history_row
    return {
        "disposition": final_row["disposition"],
        "reason": final_row.get("reason"),
        "history_row": final_row,
    }


def _normalize_phase2b_history_row(
    raw_row: Any,
    invariant_id: str,
    disposition: str,
    required_stored: list[str],
    emitted_handoff_ids: list[str],
) -> dict[str, Any]:
    history_row = copy.deepcopy(raw_row) if isinstance(raw_row, dict) else {}
    history_row.setdefault("subject", invariant_id)
    history_row["disposition"] = history_row.get("disposition") or disposition
    if history_row["disposition"] == "changed":
        if str(history_row.get("effect") or "") not in _VALID_EFFECTS:
            history_row["effect"] = "clarify"
        history_row["covers"] = _merge_covers(
            history_row.get("covers"), required_stored, emitted_handoff_ids
        )
    elif history_row["disposition"] in ("moved", "extended"):
        history_row.pop("effect", None)
        history_row["covers"] = _merge_covers(
            history_row.get("covers"), required_stored, emitted_handoff_ids
        )
    return history_row


def _merge_covers(
    existing: Any, required_stored: list[str], emitted_handoff_ids: list[str] | tuple[str, ...] = ()
) -> list[dict[str, Any]]:
    covers = [cover for cover in existing or () if isinstance(cover, dict)]
    seen_stored = {str(cover["id"]) for cover in covers if cover.get("id")}
    seen_handoff = {str(cover["handoff"]) for cover in covers if cover.get("handoff")}
    for entry_id in required_stored:
        if entry_id and entry_id not in seen_stored:
            covers.append({"id": entry_id})
            seen_stored.add(entry_id)
    for handoff_id in emitted_handoff_ids:
        if handoff_id and handoff_id not in seen_handoff:
            covers.append({"handoff": handoff_id})
            seen_handoff.add(handoff_id)
    return covers


def enforce_quote_grounding(
    parsed: dict[str, Any],
    invariant_id: str,
    inputs: InvariantInputs,
    p0: Any,
    result: Phase2Result,
) -> dict[str, Any]:
    """Downgrade an ungrounded changed/extended judgment to moved or no_impact."""

    disposition = _disposition(parsed)
    if disposition not in ("changed", "extended"):
        return parsed
    inv_corpus = build_invariant_quote_corpus(inputs.record, inputs.base)
    diff_corpus = "\n".join(
        [str(hunk.get("diffText") or "") for hunk in inputs.item.get("hunks") or ()]
        + [
            p0.file_diffs.get(str(hunk.get("path") or ""), "")
            for hunk in inputs.item.get("hunks") or ()
        ]
    )
    invariant_ok = validate_quote_grounding(str(parsed.get("invariant_quote") or ""), inv_corpus)
    diff_ok = validate_quote_grounding(str(parsed.get("diff_quote") or ""), diff_corpus)
    if invariant_ok and diff_ok:
        return parsed
    return _downgrade_ungrounded(
        parsed, (invariant_id, disposition), inputs.covers, (invariant_ok, diff_ok), result
    )


def _downgrade_ungrounded(
    parsed: dict[str, Any],
    identity: tuple[str, str],
    covers: list[str],
    checks: tuple[bool, bool],
    result: Phase2Result,
) -> dict[str, Any]:
    invariant_id, orig_disposition = identity
    invariant_ok, diff_ok = checks
    fallback = "moved" if covers else "no_impact"
    downgraded = dict(parsed)
    downgraded.pop("entries", None)
    downgraded.pop("records", None)
    downgraded["disposition"] = fallback
    history_row: dict[str, Any] = {
        "subject": invariant_id,
        "disposition": fallback,
        "reason": "The changed/extended judgment did not carry both grounded quotes.",
    }
    if fallback == "moved":
        history_row["covers"] = [{"id": entry_id} for entry_id in covers]
    downgraded["history_row"] = history_row
    failed_kind = (
        "both"
        if not invariant_ok and not diff_ok
        else ("invariant_quote" if not invariant_ok else "diff_quote")
    )
    result.quote_grounding_downgrades.append(
        {
            "phase": "phase2b_invariants",
            "inv_id": invariant_id,
            "orig_disposition": orig_disposition,
            "failed_quote_kind": failed_kind,
            "final_disposition": fallback,
        }
    )
    return downgraded


def _phase2b_same_file(
    run: PhaseRun, briefs_by_path: dict[str, list[dict[str, Any]]], result: Phase2Result
) -> None:
    linked_ids = set(result.invariant_outcomes)
    for path, briefs in sorted(briefs_by_path.items()):
        candidates = [brief for brief in briefs if str(brief.get("id") or "") not in linked_ids]
        file_diff = run.p0.file_diffs.get(path)
        if not candidates or not file_diff:
            continue
        prompt = build_phase2b_same_file_prompt(
            Phase2bSameFilePromptRequest(
                path=path,
                file_diff=file_diff,
                candidate_invariants=candidates,
                verified_tests=run.p0.verified_test_nodeids,
                task_doc_ref=run.p0.task_doc_rel_str,
                file_diff_in_shared=path in run.p0.leaf_shared_diff_files,
                shared_has_verified_tests=run.p0.leaf_shared_has_verified_tests,
            )
        )
        call = run.llm.call_json(
            ModelCallSpec(
                phase="phase2b_same_file_check",
                slice_label=f"same_file:{path}",
                system_prompt=run.p0.static_system_prompt,
                user_prompt=prompt,
            )
        )
        _merge_same_file(call, path, candidates, run, result)


def _merge_same_file(
    call: CallRecord,
    path: str,
    candidates: list[dict[str, Any]],
    run: PhaseRun,
    result: Phase2Result,
) -> None:
    parsed = call.parsed_json
    brief_by_id = {str(brief.get("id") or ""): brief for brief in candidates if brief.get("id")}
    offered = set(brief_by_id)
    decisions = {
        str(d.get("invariant_id") or ""): d
        for d in parsed.get("decisions") or ()
        if isinstance(d, dict)
    }
    grouped = (
        _group_by(parsed.get("entries") or (), "invariant_id", offered),
        _group_by(parsed.get("records") or (), "id", offered),
        _group_by(parsed.get("history_rows") or (), "subject", offered),
    )
    batch = _screen_same_file_candidates(run, result, call, (path, brief_by_id, decisions), grouped)
    _register_same_file_batch(run, result, call, path, batch)


def _screen_same_file_candidates(
    run: PhaseRun,
    result: Phase2Result,
    call: CallRecord,
    context: tuple[str, dict[str, dict[str, Any]], dict[str, dict[str, Any]]],
    grouped: tuple[
        dict[str, list[dict[str, Any]]],
        dict[str, list[dict[str, Any]]],
        dict[str, list[dict[str, Any]]],
    ],
) -> EmittedBatch:
    path, brief_by_id, decisions = context
    batch = EmittedBatch()
    file_diff = run.p0.file_diffs.get(path, "")
    for invariant_id in sorted(brief_by_id):
        decision = decisions.get(invariant_id) or {}
        base = result.stored_base_by_id.get(invariant_id)
        verdict = _same_file_verdict(
            invariant_id, decision, (brief_by_id[invariant_id], base, file_diff), grouped, result
        )
        if verdict in ("changed", "extended"):
            _collect_same_file_emission(invariant_id, verdict, grouped, base, batch)
            result.same_file_invariants_flagged.add(invariant_id)
        _record_same_file_decision(run, result, call, (invariant_id, path, verdict, decision))
    return batch


def _register_same_file_batch(
    run: PhaseRun, result: Phase2Result, call: CallRecord, path: str, batch: EmittedBatch
) -> None:
    if not (batch.entries or batch.records or batch.history_rows):
        return
    emitted_entries, _recs, _rows, _map = register_emitted(
        run.draft,
        run.provenance,
        batch,
        CallOrigin(
            call_id=call.call_id,
            phase="phase2b_same_file_check",
            prompt_sha256=call.prompt_sha256,
            reasoning=call.reasoning_text,
            namespace_prefix=f"sf_{Path(path).stem}",
        ),
    )
    for entry in emitted_entries:
        iid = str(entry.get("invariant_id") or "")
        eid = str(entry.get("id") or "")
        if iid and eid:
            result.same_file_emitted_entry_ids.setdefault(iid, []).append(eid)


def _same_file_verdict(
    invariant_id: str,
    decision: dict[str, Any],
    corpora: tuple[dict[str, Any], dict[str, Any] | None, str],
    grouped: tuple[
        dict[str, list[dict[str, Any]]],
        dict[str, list[dict[str, Any]]],
        dict[str, list[dict[str, Any]]],
    ],
    result: Phase2Result,
) -> str:
    raw = str(decision.get("verdict") or "not_affected").lower()
    if raw not in ("changed", "extended"):
        return "not_affected"
    brief, base, file_diff = corpora
    entries_by, records_by, _rows_by = grouped
    inv_ok = validate_quote_grounding(
        str(decision.get("invariant_quote") or ""), build_invariant_quote_corpus(brief, base)
    )
    diff_ok = validate_quote_grounding(str(decision.get("diff_quote") or ""), file_diff)
    if not (inv_ok and diff_ok):
        failed = (
            "both"
            if not inv_ok and not diff_ok
            else ("invariant_quote" if not inv_ok else "diff_quote")
        )
        result.quote_grounding_downgrades.append(
            {
                "phase": "phase2b_same_file_check",
                "inv_id": invariant_id,
                "orig_disposition": raw,
                "failed_quote_kind": failed,
                "final_disposition": "not_affected",
            }
        )
        return "not_affected"
    if raw == "changed":
        if records_by.get(invariant_id):
            return "changed"
        return "extended" if entries_by.get(invariant_id) else "not_affected"
    return "extended" if entries_by.get(invariant_id) else "not_affected"


def _collect_same_file_emission(
    invariant_id: str,
    verdict: str,
    grouped: tuple[
        dict[str, list[dict[str, Any]]],
        dict[str, list[dict[str, Any]]],
        dict[str, list[dict[str, Any]]],
    ],
    base: dict[str, Any] | None,
    batch: EmittedBatch,
) -> None:
    entries_by, records_by, rows_by = grouped
    inv_entries = [sanitize_keep_entry(e, base) for e in entries_by.get(invariant_id) or ()]
    candidate_rows = rows_by.get(invariant_id) or []
    row = copy.deepcopy(candidate_rows[0]) if candidate_rows else {}
    row["subject"] = invariant_id
    row["disposition"] = verdict
    row["covers"] = _handoff_covers(inv_entries)
    if verdict == "changed":
        row["effect"] = row.get("effect") if row.get("effect") in _VALID_EFFECTS else "clarify"
        batch.records.extend(
            sanitize_keep_record(rec, base) for rec in records_by.get(invariant_id) or ()
        )
    else:
        row.pop("effect", None)
    batch.entries.extend(inv_entries)
    batch.history_rows.append(row)


def _record_same_file_decision(
    run: PhaseRun,
    result: Phase2Result,
    call: CallRecord,
    info: tuple[str, str, str, dict[str, Any]],
) -> None:
    invariant_id, path, verdict, decision = info
    result.same_file_screening_decisions.append(
        {"invariant_id": invariant_id, "path": path, "verdict": verdict}
    )
    run.provenance.record(
        ProvenanceItem(
            item_kind="same_file_screening",
            item_key=f"{invariant_id}@{path}",
            source_call_id=call.call_id,
            phase="phase2b_same_file_check",
            prompt_sha256=call.prompt_sha256,
            model_reasoning=json.dumps(decision, ensure_ascii=False),
        )
    )


def _group_by(rows: Any, key: str, offered: set[str]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if isinstance(row, dict):
            value = str(row.get(key) or "")
            if value in offered:
                grouped.setdefault(value, []).append(row)
    return grouped


def _handoff_covers(entries: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    return [{"handoff": str(entry["id"])} for entry in entries or () if entry.get("id")]


def required_cover_entry_ids(item: dict[str, Any]) -> list[str]:
    """The anchor entry ids a touched/stale judgment must cover."""

    covers: list[str] = []
    for anchor in item.get("anchors") or ():
        if not isinstance(anchor, dict):
            continue
        entry_id = str(anchor.get("entryId") or "")
        if (
            entry_id
            and str(anchor.get("entryClass") or "") != "unchanged"
            and entry_id not in covers
        ):
            covers.append(entry_id)
    return covers


def _sidecar_entries(
    memory_root: Path, invariant_id: str, anchors: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    paths = {str(anchor.get("path") or "") for anchor in anchors if anchor.get("path")}
    found: list[dict[str, Any]] = []
    onboarding = memory_root / "onboarding"
    if not onboarding.is_dir():
        return found
    for sidecar in sorted(onboarding.rglob("*.json")):
        _collect_matching_sidecar_entries(sidecar, paths, invariant_id, found)
    return found


def _collect_matching_sidecar_entries(
    sidecar: Path, paths: set[str], invariant_id: str, out: list[dict[str, Any]]
) -> None:
    try:
        document = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(document, dict) or str(document.get("path") or "") not in paths:
        return
    for section in ("realizes", "proves"):
        for entry in document.get(section) or ():
            if isinstance(entry, dict) and str(entry.get("invariant") or "") == invariant_id:
                out.append({"section": section, **entry})


def outcomes_summary(result: Phase2Result) -> dict[str, Any]:
    return {
        "invariants": len(result.invariant_outcomes),
        "same_file_checks": len(result.same_file_screening_decisions),
        "families": len(result.family_outcomes),
        "generic": len(result.generic_outcomes),
        "downgrades": len(result.quote_grounding_downgrades),
        "residual_closed": result.residual_closed,
    }


__all__ = [
    "BundleCatalogs",
    "InvariantInputs",
    "Phase2Result",
    "enforce_quote_grounding",
    "outcomes_summary",
    "reached_families",
    "required_cover_entry_ids",
    "route_condition_items",
    "run_phase2",
    "run_phase2b_single_invariant",
]
