"""Stage 2A: dual-bound triage of touched invariants, same-file candidates, and unexplained hunks."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .alignments import sanitize_record_for_store
from .assembler import (
    CallOrigin,
    EmittedBatch,
    HandoffDraft,
    ProvenanceLedger,
    register_emitted,
    verdict_strength,
)
from .batching import (
    OUTPUT_TOKENS_GENERIC,
    OUTPUT_TOKENS_INVARIANT,
    BatchExecutionConfig,
    BatchModelClient,
    execute_batched_items,
    validate_quote_grounding,
)
from .config import PipelineConfig
from .prompts import StagePromptContext, build_stage2a_knowledge_prompt
from .stage0_prep import Stage0State
from .stage2_knowledge_validation import (
    _VALID_INV_DISPOSITIONS,
    _normalize_unchanged_entry_keep,
    _raw_entries,
    _sanitized_records,
    _strip_moved_handoff_covers,
    _validate_author_entry,
    _validate_entry_shape,
    _validate_entry_targets,
    _validate_invariant_reply,
    _validate_same_file_reply,
    _validate_stage2a_entries,
    _validate_unexplained_reply,
    normalize_invariant_effect,
    quote_corpus,
)
from .stage2_relations import Stage2BInputs, run_stage2b


@dataclass
class Stage2Result:
    invariant_outcomes: dict[str, dict[str, Any]] = field(default_factory=dict)
    stored_base_by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    same_file_entry_ids: set[str] = field(default_factory=set)
    same_file_flagged: set[str] = field(default_factory=set)
    family_outcomes: dict[str, dict[str, Any]] = field(default_factory=dict)
    dependent_outcomes: dict[str, dict[str, Any]] = field(default_factory=dict)
    generic_outcomes: dict[str, dict[str, Any]] = field(default_factory=dict)
    quote_downgrades: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _Stage2AContext:
    cfg: PipelineConfig
    stage0: Stage0State
    bundle: Mapping[str, Any]
    client: BatchModelClient
    draft: HandoffDraft
    provenance: ProvenanceLedger
    result: Stage2Result

    @property
    def use_shared(self) -> bool:
        return bool(self.stage0.shared_prefix)

    @property
    def strip_roots(self) -> tuple[str, ...]:
        return (str(self.cfg.code_root), str(self.cfg.memory_root), str(self.cfg.out_dir))


@dataclass(frozen=True, slots=True)
class Stage2Inputs:
    cfg: PipelineConfig
    stage0: Stage0State
    bundle: Mapping[str, Any]
    client: BatchModelClient
    draft: HandoffDraft
    provenance: ProvenanceLedger


def run_stage2(inputs: Stage2Inputs) -> Stage2Result:
    """Execute Stage 2A (invariants, same-file, hunks) then Stage 2B (families, dependents)."""
    result = Stage2Result()
    briefs, result.stored_base_by_id = load_same_file_live_invariants(
        inputs.cfg.memory_root, list(inputs.stage0.file_diffs)
    )
    ctx = _Stage2AContext(
        inputs.cfg,
        inputs.stage0,
        inputs.bundle,
        inputs.client,
        inputs.draft,
        inputs.provenance,
        result,
    )
    _run_invariants(ctx)
    _run_same_file(ctx, briefs)
    _run_unexplained(ctx)
    run_stage2b(
        Stage2BInputs(
            cfg=inputs.cfg,
            stage0=inputs.stage0,
            bundle=inputs.bundle,
            client=inputs.client,
            draft=inputs.draft,
            provenance=inputs.provenance,
            invariant_outcomes=result.invariant_outcomes,
            same_file_flagged=result.same_file_flagged,
            family_outcomes=result.family_outcomes,
            dependent_outcomes=result.dependent_outcomes,
            generic_outcomes=result.generic_outcomes,
        )
    )
    return result


def _run_invariants(ctx: _Stage2AContext) -> None:
    raw_cat = ctx.bundle.get("invariantCatalog")
    inv_cat: Mapping[str, Any] = raw_cat if isinstance(raw_cat, Mapping) else {}
    raw_items = _collect_invariant_items(ctx.bundle)
    if not raw_items:
        return
    batch_items, corpora = _build_invariant_batch(ctx, raw_items, inv_cat)
    prompt_ctx = StagePromptContext(
        leaf_id=ctx.stage0.leaf_id,
        task_doc_ref=ctx.stage0.task_doc_rel_str,
        strip_roots=ctx.strip_roots,
        verified_tests=ctx.stage0.verified_test_nodeids,
    )
    resolved = execute_batched_items(
        ctx.client,
        batch_items,
        BatchExecutionConfig(
            phase="stage2a_invariants",
            build_prompt=lambda b: build_stage2a_knowledge_prompt("invariants", b, prompt_ctx),
            est_output_per_item=OUTPUT_TOKENS_INVARIANT,
            validate_item=lambda it, ans: _validate_invariant_reply(
                ans, corpora[str(it["id"])], check_quotes=True
            ),
            accept_reask_validator=lambda it, ans: _validate_invariant_reply(
                ans, corpora[str(it["id"])], check_quotes=False
            ),
            use_shared_prefix=ctx.use_shared,
        ),
    )
    for item, ans, call in resolved:
        inv_id = str(item["id"])
        _apply_invariant_decision(ctx, inv_id, ans, call, corpora[inv_id])


def _build_invariant_batch(
    ctx: _Stage2AContext, raw_items: list[dict[str, Any]], inv_cat: Mapping[str, Any]
) -> tuple[list[dict[str, Any]], dict[str, tuple[str, dict[str, str], list[str]]]]:
    batch_items: list[dict[str, Any]] = []
    corpora: dict[str, tuple[str, dict[str, str], list[str]]] = {}
    for item in raw_items:
        inv_id = str(item.get("invariantId") or item.get("subject") or "")
        cat_entry = inv_cat.get(inv_id) if isinstance(inv_cat.get(inv_id), Mapping) else None
        base = (
            ctx.result.stored_base_by_id.get(inv_id)
            or _load_record(ctx.cfg.memory_root, item)
            or (_load_record(ctx.cfg.memory_root, cat_entry) if cat_entry else None)
        )
        if base is not None:
            ctx.result.stored_base_by_id[inv_id] = base
        brief = {**(base or {}), **(dict(cat_entry) if cat_entry else {})} or {"id": inv_id}
        rel_diffs = _diffs_for_invariant(item, ctx.stage0.file_diffs)
        covers = _required_cover_ids(item)
        corpora[inv_id] = (quote_corpus(brief, base), rel_diffs, covers)
        diffs_view = {
            p: (
                f"<see LEAF SHARED CONTEXT diff for {p}>"
                if ctx.use_shared and p in ctx.stage0.shared_diff_files
                else d
            )
            for p, d in sorted(rel_diffs.items())
        }
        batch_items.append(
            {
                "id": inv_id,
                "item": item,
                "record": brief,
                "required_covers": covers,
                "diffs": diffs_view,
            }
        )
    return batch_items, corpora


def _apply_invariant_decision(
    ctx: _Stage2AContext,
    inv_id: str,
    ans: Mapping[str, Any],
    call: Any,
    evidence: tuple[str, dict[str, str], list[str]],
) -> None:
    _, _, covers = evidence
    disp = _verified_disposition(ctx, inv_id, ans, evidence)
    base = ctx.result.stored_base_by_id.get(inv_id)
    entries = _raw_entries(ans.get("entries")) if disp in ("changed", "extended") else []
    if disp == "extended":
        entries = [_normalize_unchanged_entry_keep(e, inv_id, ctx.provenance) for e in entries]
    records = _sanitized_records(ans.get("records"), base) if disp == "changed" else []
    row = _build_history_row(inv_id, disp, ans, covers, provenance=ctx.provenance)
    register_emitted(
        ctx.draft,
        ctx.provenance,
        EmittedBatch(entries=entries, records=records, history_rows=[row]),
        CallOrigin(
            call.call_id, "stage2a_invariants", call.prompt_sha256, str(ans.get("reasoning") or "")
        ),
        merge_same_pass=True,
    )
    ctx.result.invariant_outcomes[inv_id] = {"disposition": disp, "reason": row["reason"]}


def _verified_disposition(
    ctx: _Stage2AContext,
    inv_id: str,
    ans: Mapping[str, Any],
    evidence: tuple[str, dict[str, str], list[str]],
) -> str:
    rec_corpus, diff_map, covers = evidence
    disp = str(ans.get("disposition") or ("moved" if covers else "no_impact")).strip().lower()
    if disp not in ("changed", "extended"):
        return disp
    diff_q = str(ans.get("diff_quote") or "")
    rec_q = str(ans.get("record_quote") or ans.get("invariant_quote") or "")
    if validate_quote_grounding(diff_q, diff_map, is_diff=True) and validate_quote_grounding(
        rec_q, rec_corpus, is_diff=False
    ):
        return disp
    fallback = "moved" if covers else "no_impact"
    ctx.result.quote_downgrades.append(
        {"subject": inv_id, "requested": disp, "downgraded_to": fallback}
    )
    ctx.client.telemetry.quote_downgrades += 1
    return fallback


def _build_history_row(
    inv_id: str,
    disp: str,
    ans: Mapping[str, Any],
    covers: list[str],
    *,
    provenance: ProvenanceLedger | None = None,
) -> dict[str, Any]:
    raw_h = ans.get("history_row")
    raw_row: dict[str, Any] = dict(raw_h) if isinstance(raw_h, dict) else {}
    row: dict[str, Any] = {**raw_row, "subject": inv_id, "disposition": disp}
    if disp == "moved":
        _strip_moved_handoff_covers(row, inv_id, provenance)
    if disp == "changed" and not row.get("effect") and ans.get("effect"):
        row["effect"] = str(ans["effect"]).strip()
    row.setdefault("reason", str(ans.get("reasoning") or f"Invariant {disp}."))
    if covers and disp in ("moved", "changed", "extended"):
        existing = {
            str(c.get("id") or "") for c in (row.get("covers") or ()) if isinstance(c, dict)
        }
        row["covers"] = [
            *list(row.get("covers") or ()),
            *[{"id": c} for c in covers if c not in existing],
        ]
    normalize_invariant_effect(row, disp)
    return row


def _run_same_file(
    ctx: _Stage2AContext, briefs_by_path: Mapping[str, list[dict[str, Any]]]
) -> None:
    items = _build_same_file_batch(ctx, briefs_by_path)
    if not items:
        return
    prompt_ctx = StagePromptContext(
        leaf_id=ctx.stage0.leaf_id,
        task_doc_ref=ctx.stage0.task_doc_rel_str,
        strip_roots=ctx.strip_roots,
        verified_tests=ctx.stage0.verified_test_nodeids,
    )
    resolved = execute_batched_items(
        ctx.client,
        items,
        BatchExecutionConfig(
            phase="stage2a_same_file",
            build_prompt=lambda b: build_stage2a_knowledge_prompt("same_file", b, prompt_ctx),
            est_output_per_item=OUTPUT_TOKENS_INVARIANT,
            validate_item=lambda it, ans: _validate_same_file_reply(
                ctx, it, ans, check_quotes=True
            ),
            accept_reask_validator=lambda it, ans: _validate_same_file_reply(
                ctx, it, ans, check_quotes=False
            ),
            use_shared_prefix=ctx.use_shared,
        ),
    )
    for item, ans, call in resolved:
        _apply_same_file_decision(ctx, item, ans, call)


def _build_same_file_batch(
    ctx: _Stage2AContext, briefs_by_path: Mapping[str, list[dict[str, Any]]]
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for path, briefs in sorted(briefs_by_path.items()):
        diff = ctx.stage0.file_diffs.get(path)
        if not diff:
            continue
        view = (
            f"<see LEAF SHARED CONTEXT diff for {path}>"
            if ctx.use_shared and path in ctx.stage0.shared_diff_files
            else diff
        )
        for brief in briefs:
            inv_id = str(brief.get("id") or "")
            if inv_id and inv_id not in ctx.result.invariant_outcomes:
                items.append(
                    {"id": f"{path}::{inv_id}", "path": path, "invariant": brief, "file_diff": view}
                )
    return items


def _build_same_file_row(inv_id: str, verdict: str, ans: Mapping[str, Any]) -> dict[str, Any]:
    raw_h = ans.get("history_row")
    raw_row: dict[str, Any] = dict(raw_h) if isinstance(raw_h, dict) else {}
    row: dict[str, Any] = {**raw_row, "subject": inv_id, "disposition": verdict}
    if verdict == "changed" and not row.get("effect") and ans.get("effect"):
        row["effect"] = str(ans["effect"]).strip()
    row.setdefault("reason", str(ans.get("reasoning") or f"Same-file {verdict}."))
    normalize_invariant_effect(row, verdict)
    return row


def _apply_same_file_decision(
    ctx: _Stage2AContext, item: Mapping[str, Any], ans: Mapping[str, Any], call: Any
) -> None:
    verdict = str(ans.get("verdict") or "not_affected").strip().lower()
    if verdict not in ("changed", "extended"):
        return
    path, brief = str(item["path"]), item["invariant"]
    inv_id = str(brief["id"])
    base = ctx.result.stored_base_by_id.get(inv_id)
    diff_q = str(ans.get("diff_quote") or "")
    rec_q = str(ans.get("record_quote") or ans.get("invariant_quote") or "")
    if not (
        validate_quote_grounding(diff_q, ctx.stage0.file_diffs.get(path, ""), is_diff=True)
        and validate_quote_grounding(rec_q, quote_corpus(brief, base), is_diff=False)
    ):
        ctx.result.quote_downgrades.append(
            {"subject": inv_id, "requested": verdict, "downgraded_to": "not_affected"}
        )
        ctx.client.telemetry.quote_downgrades += 1
        return
    entries = _raw_entries(ans.get("entries"))
    if verdict == "extended":
        entries = [_normalize_unchanged_entry_keep(e, inv_id, ctx.provenance) for e in entries]
    records = _sanitized_records(ans.get("records"), base) if verdict == "changed" else []
    row = _build_same_file_row(inv_id, verdict, ans)
    ns_e, _, _, _ = register_emitted(
        ctx.draft,
        ctx.provenance,
        EmittedBatch(entries=entries, records=records, history_rows=[row]),
        CallOrigin(
            call.call_id, "stage2a_same_file", call.prompt_sha256, str(ans.get("reasoning") or "")
        ),
        merge_same_pass=True,
    )
    ctx.result.same_file_flagged.add(inv_id)
    ctx.result.same_file_entry_ids.update(str(e.get("id") or "") for e in ns_e if e.get("id"))
    prev = str((ctx.result.invariant_outcomes.get(inv_id) or {}).get("disposition") or "")
    if verdict_strength(verdict) >= verdict_strength(prev):
        ctx.result.invariant_outcomes[inv_id] = {"disposition": verdict, "source": "same_file"}


def _run_unexplained(ctx: _Stage2AContext) -> None:
    covered = _collect_covered_unexplained(ctx.bundle)
    if not covered:
        return
    raw_cat = ctx.bundle.get("invariantCatalog")
    inv_cat: Mapping[str, Any] = raw_cat if isinstance(raw_cat, Mapping) else {}
    briefs = _unexplained_candidate_briefs(inv_cat, ctx.result.stored_base_by_id)
    prompt_ctx = StagePromptContext(
        leaf_id=ctx.stage0.leaf_id,
        task_doc_ref=ctx.stage0.task_doc_rel_str,
        strip_roots=ctx.strip_roots,
        verified_tests=ctx.stage0.verified_test_nodeids,
        invariant_briefs=briefs,
    )
    resolved = execute_batched_items(
        ctx.client,
        covered,
        BatchExecutionConfig(
            phase="stage2a_unexplained",
            build_prompt=lambda b: build_stage2a_knowledge_prompt(
                "unexplained_hunks", b, prompt_ctx
            ),
            est_output_per_item=OUTPUT_TOKENS_GENERIC,
            validate_item=lambda it, ans: _validate_unexplained_reply(
                it, ans, known_inv_ids=frozenset(inv_cat.keys())
            ),
            use_shared_prefix=ctx.use_shared,
        ),
    )
    for item, ans, call in resolved:
        _apply_unexplained_decision(ctx, item, ans, call, inv_cat=inv_cat)


def _unexplained_candidate_briefs(
    inv_cat: Mapping[str, Any], stored_base_by_id: Mapping[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    briefs: list[dict[str, Any]] = []
    for inv_id, raw in sorted(inv_cat.items()):
        if not isinstance(raw, Mapping) or raw.get("status") == "retired":
            continue
        base = stored_base_by_id.get(inv_id) or {}
        briefs.append(
            {
                "id": inv_id,
                "title": raw.get("title") or base.get("title"),
                "statement": raw.get("statement") or base.get("statement"),
            }
        )
    return briefs


def _hunk_diff_map(item: Mapping[str, Any], file_diffs: Mapping[str, str]) -> dict[str, str]:
    raw_hunk = item.get("hunk")
    hunk: Mapping[str, Any] = raw_hunk if isinstance(raw_hunk, Mapping) else {}
    path = str(hunk.get("path") or item.get("id") or "hunk").strip()
    diff_text = str(hunk.get("diffText") or "")
    if diff_text.strip() and not diff_text.lstrip().startswith("(same unified diff block"):
        return {path: diff_text}
    if path in file_diffs:
        return {path: file_diffs[path]}
    return {}


def _collect_proof_strings(src: Mapping[str, Any] | None) -> list[str]:
    if not isinstance(src, Mapping):
        return []
    proofs: list[Any] = list(src.get("proofs") or ())
    for entry in src.get("entries") or ():
        if isinstance(entry, Mapping):
            proofs.extend(entry.get("proofs") or ())
    return [
        str(proof[k])
        for proof in proofs
        if isinstance(proof, Mapping)
        for k in ("test", "facet")
        if isinstance(proof.get(k), str) and str(proof[k]).strip()
    ]


def _unexplained_record_corpus(
    inv_id: str,
    inv_cat: Mapping[str, Any],
    stored_base_by_id: Mapping[str, dict[str, Any]],
) -> str:
    raw_cat = inv_cat.get(inv_id)
    cat_entry = raw_cat if isinstance(raw_cat, Mapping) else None
    base = stored_base_by_id.get(inv_id)
    parts = [
        quote_corpus(cat_entry, base),
        *_collect_proof_strings(cat_entry),
        *_collect_proof_strings(base),
    ]
    return "\n".join(p for p in parts if p.strip())


def _attach_quotes_grounded(
    item: Mapping[str, Any],
    ans: Mapping[str, Any],
    entries: list[dict[str, Any]],
    inv_cat: Mapping[str, Any],
    ctx: _Stage2AContext,
) -> bool:
    diff_q = str(ans.get("diff_quote") or "")
    rec_q = str(ans.get("record_quote") or ans.get("invariant_quote") or "")
    hunk_diffs = _hunk_diff_map(item, ctx.stage0.file_diffs)
    if not validate_quote_grounding(diff_q, hunk_diffs, is_diff=True):
        return False
    target_ids = list(
        dict.fromkeys(
            str(e.get("invariant_id") or "").strip()
            for e in entries
            if str(e.get("invariant_id") or "").strip()
        )
    )
    if not target_ids:
        return False
    return all(
        validate_quote_grounding(
            rec_q,
            _unexplained_record_corpus(inv_id, inv_cat, ctx.result.stored_base_by_id),
            is_diff=False,
        )
        for inv_id in target_ids
    )


def _collect_covered_unexplained(bundle: Mapping[str, Any]) -> list[dict[str, Any]]:
    covered: list[dict[str, Any]] = []
    seen_groups: set[str] = set()
    for item in bundle.get("unexplainedHunks") or ():
        if (
            not isinstance(item, dict)
            or item.get("satisfiedBy")
            or item.get("coverageState") != "covered"
        ):
            continue
        gid = str(item.get("identicalGroupId") or "")
        if gid and gid in seen_groups:
            continue
        if gid:
            seen_groups.add(gid)
        subj = str(
            item.get("rowSubject") or item.get("hunkSubject") or item.get("subject") or ""
        ).strip()
        if subj:
            covered.append({"id": subj, "hunk": item})
    return covered


def _unexplained_history_rows(
    ctx: _Stage2AContext,
    subj: str,
    decision: str,
    ans: Mapping[str, Any],
    *,
    has_attach: bool,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for raw in ans.get("history_rows") or ():
        if not isinstance(raw, dict) or str(raw.get("subject") or subj).strip() != subj:
            continue
        rdisp = str(raw.get("disposition") or "").strip().lower()
        if subj.startswith(("hunk:", "file:")) and rdisp != "no_invariant" and has_attach:
            ctx.provenance.deterministic_alignments.append(
                {
                    "kind": "drop_stray_attach_hunk_row",
                    "subject": subj,
                    "dropped_disposition": rdisp,
                }
            )
            continue
        rows.append({**raw, "subject": subj})
    if decision == "no_invariant" and not rows:
        rows.append(
            {
                "subject": subj,
                "disposition": "no_invariant",
                "reason": str(ans.get("reason") or "Routine change with no durable invariant."),
            }
        )
    return rows


def _apply_unexplained_decision(
    ctx: _Stage2AContext,
    item: Mapping[str, Any],
    ans: Mapping[str, Any],
    call: Any,
    *,
    inv_cat: Mapping[str, Any],
) -> None:
    subj = str(item["id"])
    decision = str(ans.get("decision") or "no_invariant").strip().lower()
    entries = _raw_entries(ans.get("entries"))
    records_raw = ans.get("records") or ()
    rows_ans: Mapping[str, Any] = ans
    if decision == "attach" and not _attach_quotes_grounded(item, ans, entries, inv_cat, ctx):
        target_ids = list(
            dict.fromkeys(
                str(e.get("invariant_id") or "").strip()
                for e in entries
                if str(e.get("invariant_id") or "").strip()
            )
        )
        ctx.result.quote_downgrades.append(
            {
                "subject": subj,
                "phase": "stage2a_unexplained",
                "requested": "attach",
                "downgraded_to": "no_invariant",
                "target_invariants": target_ids,
            }
        )
        ctx.client.telemetry.quote_downgrades += 1
        ctx.client.telemetry.unexplained_attach_downgrades += 1
        ctx.provenance.deterministic_alignments.append(
            {
                "kind": "unexplained_attach_downgrade",
                "subject": subj,
                "target_invariants": target_ids,
            }
        )
        decision = "no_invariant"
        entries = []
        records_raw = ()
        rows_ans = {"reason": ans.get("reason")}
    if decision == "no_invariant":
        entries = []
        records_raw = ()
    if decision == "attach":
        entries = [_normalize_unchanged_entry_keep(e, subj, ctx.provenance) for e in entries]
    has_attach = decision == "attach" and any(
        str(e.get("invariant_id") or "").strip() for e in entries
    )
    rows = _unexplained_history_rows(ctx, subj, decision, rows_ans, has_attach=has_attach)
    register_emitted(
        ctx.draft,
        ctx.provenance,
        EmittedBatch(
            entries=entries,
            records=[
                sanitize_record_for_store(
                    r,
                    ctx.cfg.memory_root,
                    fallback_base=ctx.result.stored_base_by_id.get(str(r.get("id") or "")),
                )
                for r in records_raw
                if isinstance(r, dict)
            ],
            history_rows=rows,
        ),
        CallOrigin(
            call.call_id, "stage2a_unexplained", call.prompt_sha256, str(ans.get("reason") or "")
        ),
    )


def load_same_file_live_invariants(
    memory_root: Path, changed_paths: list[str]
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
    base_by_id = _load_live_invariants(memory_root)
    by_path: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(set(changed_paths)):
        if not _is_non_test_source_file(path):
            continue
        sidecar = _read_json(memory_root / "onboarding" / f"{path}.json")
        briefs = _sidecar_briefs(sidecar, base_by_id) if sidecar else []
        if briefs:
            by_path[path] = briefs
    return by_path, base_by_id


def _load_live_invariants(memory_root: Path) -> dict[str, dict[str, Any]]:
    inv_dir = memory_root / "knowledge" / "invariants"
    if not inv_dir.is_dir():
        return {}
    found: dict[str, dict[str, Any]] = {}
    for inv_file in sorted(inv_dir.glob("INV-*.json")):
        rec = _read_json(inv_file)
        if rec and str(rec.get("id") or "") and str(rec.get("status") or "").lower() != "retired":
            found[str(rec["id"])] = rec
    return found


def _sidecar_briefs(
    sidecar: Mapping[str, Any], base_by_id: Mapping[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in sidecar.get("realizes") or ():
        if isinstance(item, dict) and (iid := str(item.get("invariant") or "")) in base_by_id:
            grouped.setdefault(iid, []).append(item)
    return [
        {
            "id": iid,
            "title": base_by_id[iid].get("title"),
            "statement": base_by_id[iid].get("statement"),
            "conditions": base_by_id[iid].get("conditions") or [],
            "exclusions": base_by_id[iid].get("exclusions") or [],
            "realized_locators_in_file": [
                {
                    "entry_id": r.get("id"),
                    "role": r.get("role"),
                    "locator": r["anchor"].get("locator")
                    if isinstance(r.get("anchor"), dict)
                    else r.get("locator"),
                }
                for r in entries
            ],
        }
        for iid, entries in grouped.items()
    ]


def _is_non_test_source_file(path: str) -> bool:
    norm = path.strip().replace("\\", "/").lstrip("/")
    if not norm or norm.lower().endswith((".md", ".json")):
        return False
    parts = [p for p in norm.lower().split("/") if p]
    if any(p in ("tests", "docs", "test_support") for p in parts):
        return False
    base = parts[-1]
    return not (
        base.startswith("test_")
        or base.endswith(("_test.py", "_test.ts", ".test.ts", ".test.js", ".spec.ts", ".spec.js"))
    )


def _collect_invariant_items(bundle: Mapping[str, Any]) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for it in bundle.get("linkedItems") or ():
        if (
            isinstance(it, dict)
            and it.get("invariantId")
            and it.get("worklistItemKind") in ("touched_invariant", "stale_invariant")
            and not it.get("satisfiedBy")
        ):
            by_id[str(it["invariantId"])] = it
    raw_obs = bundle.get("obligations")
    obligations: Mapping[str, Any] = raw_obs if isinstance(raw_obs, Mapping) else {}
    for it in obligations.get("worklistItems") or ():
        if (
            isinstance(it, dict)
            and it.get("kind") in ("touched_invariant", "stale_invariant")
            and not it.get("satisfiedBy")
        ):
            subj = str(it.get("subject") or "")
            if subj and subj not in by_id:
                by_id[subj] = it
    return [by_id[k] for k in sorted(by_id)]


def _diffs_for_invariant(item: Mapping[str, Any], file_diffs: Mapping[str, str]) -> dict[str, str]:
    paths: set[str] = set()
    for anchor in item.get("anchors") or ():
        if isinstance(anchor, Mapping) and anchor.get("path"):
            paths.add(str(anchor["path"]).strip())
    for hunk in item.get("hunks") or ():
        if isinstance(hunk, Mapping) and hunk.get("path"):
            paths.add(str(hunk["path"]).strip())
    matched = {fp: file_diffs[fp] for fp in sorted(paths) if fp in file_diffs}
    if matched:
        return matched
    text = json.dumps(item, ensure_ascii=False)
    return {fp: diff for fp, diff in file_diffs.items() if fp in text}


def _required_cover_ids(item: Mapping[str, Any]) -> list[str]:
    ids: list[str] = []
    for anchor in item.get("anchors") or ():
        if isinstance(anchor, Mapping) and (eid := str(anchor.get("entryId") or "").strip()):
            ids.append(eid)
    raw_facts = item.get("facts")
    facts: Mapping[str, Any] = raw_facts if isinstance(raw_facts, Mapping) else {}
    for entry in facts.get("entries") or ():
        if isinstance(entry, Mapping):
            eid = str(entry.get("entryId") or entry.get("id") or "").strip()
            if eid:
                ids.append(eid)
    return list(dict.fromkeys(ids))


def _load_record(memory_root: Path, item: Mapping[str, Any]) -> dict[str, Any] | None:
    raw_facts = item.get("facts")
    facts: Mapping[str, Any] = raw_facts if isinstance(raw_facts, Mapping) else {}
    rel = str(item.get("recordPath") or facts.get("recordPath") or "").strip()
    return _read_json(memory_root / rel) if rel else None


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return doc if isinstance(doc, dict) else None


VALID_INVARIANT_DISPOSITIONS = _VALID_INV_DISPOSITIONS
validate_invariant_reply = _validate_invariant_reply
validate_stage2a_entries = _validate_stage2a_entries
normalize_unchanged_entry_keep = _normalize_unchanged_entry_keep
raw_entries = _raw_entries

__all__ = [
    "VALID_INVARIANT_DISPOSITIONS",
    "Stage2Inputs",
    "Stage2Result",
    "_normalize_unchanged_entry_keep",
    "_validate_author_entry",
    "_validate_entry_shape",
    "_validate_entry_targets",
    "_validate_invariant_reply",
    "_validate_same_file_reply",
    "_validate_unexplained_reply",
    "load_same_file_live_invariants",
    "normalize_invariant_effect",
    "normalize_unchanged_entry_keep",
    "quote_corpus",
    "raw_entries",
    "run_stage2",
    "validate_invariant_reply",
    "validate_stage2a_entries",
]
