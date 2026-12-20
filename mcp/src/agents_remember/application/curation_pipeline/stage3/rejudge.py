"""Stage 3 context types, route-index refresh, and fresh invariant rejudgment."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..alignments import sanitize_record_for_store
from ..ar_bridge import InProcessARBridge
from ..assembler import (
    CallOrigin,
    DispositionFlipRecord,
    EmittedBatch,
    HandoffDraft,
    ProvenanceLedger,
    register_emitted,
)
from ..batching import BatchModelClient, validate_quote_grounding
from ..config import HarnessAbort, PipelineConfig, StopReason, merge_strip_roots
from ..prompts import StagePromptContext, build_stage2a_knowledge_prompt
from ..stage0.prep import Stage0State
from ..stage1.cards import Stage1Result
from ..stage2.knowledge import (
    VALID_INVARIANT_DISPOSITIONS,
    Stage2Result,
    normalize_invariant_effect,
    normalize_unchanged_entry_keep,
    quote_corpus,
    raw_entries,
    validate_invariant_reply,
    validate_stage2a_entries,
)


@dataclass
class Stage3Result:
    handoff_path: Path
    write_report: dict[str, Any] = field(default_factory=dict)
    writer_repair_rounds: int = 0
    mqc: dict[str, Any] = field(default_factory=dict)
    mqc_repair_rounds: int = 0
    coherence_prepare: dict[str, Any] = field(default_factory=dict)
    coherence_publish: dict[str, Any] = field(default_factory=dict)
    coherence_validate: dict[str, Any] = field(default_factory=dict)
    coherence_candidates: int = 0
    coherence_judgments: int = 0


@dataclass(frozen=True, slots=True)
class _Stage3Context:
    cfg: PipelineConfig
    stage0: Stage0State
    stage1: Stage1Result
    stage2: Stage2Result
    bridge: InProcessARBridge
    client: BatchModelClient
    draft: HandoffDraft
    provenance: ProvenanceLedger
    result: Stage3Result
    prior_logged_call_ids: frozenset[str] = frozenset()

    @property
    def strip_roots(self) -> tuple[str, ...]:
        return merge_strip_roots(self.client, self.cfg)

    @property
    def logged_ids(self) -> set[str]:
        return set(self.prior_logged_call_ids) | {
            c.call_id for c in self.client.calls if getattr(c, "ok", True)
        }


@dataclass(frozen=True, slots=True)
class Stage3Inputs:
    cfg: PipelineConfig
    stage0: Stage0State
    stage1: Stage1Result
    stage2: Stage2Result
    bridge: InProcessARBridge
    client: BatchModelClient
    draft: HandoffDraft
    provenance: ProvenanceLedger


def _refresh_route_index(ctx: _Stage3Context) -> None:
    try:
        reply = ctx.bridge.route_index_refresh()
    except Exception as error:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"route_index_refresh failed: {error}",
        ) from error
    if isinstance(reply, Mapping) and (
        reply.get("ok") is False or str(reply.get("status") or "").lower() == "refused"
    ):
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"route_index_refresh refused: {reply}",
        )


def _problem_dedup_key(item: Any) -> str:
    if isinstance(item, Mapping):
        return json.dumps(dict(item), sort_keys=True, ensure_ascii=False, default=str)
    return f"raw:{item!r}"


def _problem_matches_validation(prob: Mapping[str, Any], vp: Mapping[str, Any]) -> bool:
    msg = str(prob.get("message") or "").strip()
    if not msg or msg != str(vp.get("message") or "").strip():
        return False
    where = str(prob.get("where") or "").strip()
    vp_where = str(vp.get("where") or "").strip()
    if vp_where and where and vp_where != where:
        return False
    sec, idx = str(vp.get("where_section") or ""), vp.get("where_index")
    if (
        sec in {"entries", "records", "history"}
        and isinstance(idx, int)
        and where.startswith(f"{sec}[")
        and not where.startswith(f"{sec}[{idx}]")
    ):
        return False
    tid = str(vp.get("target_id") or "").strip()
    return not (tid and "(" in where and ")" in where and tid not in where)


def _violation_matches_validation(viol: Mapping[str, Any], vp: Mapping[str, Any]) -> bool:
    msg = str(viol.get("message") or "").strip()
    if not msg or msg != str(vp.get("message") or "").strip():
        return False
    return (
        str(viol.get("rule") or viol.get("code") or "") == str(vp.get("code") or "")
        and str(viol.get("path") or viol.get("target_id") or "") == str(vp.get("target_id") or "")
        and str(viol.get("field") or viol.get("where_field") or "")
        == str(vp.get("where_field") or "")
    )


def _extract_reply_problems(reply: Mapping[str, Any]) -> list[Any]:
    """Collect typed ``validationProblems`` alongside ``problems`` and ``violations``."""
    collected: list[Any] = []
    seen: set[str] = set()
    typed_vps: list[dict[str, Any]] = []
    for raw in reply.get("validationProblems") or ():
        item: Any = (
            {k: v for k, v in raw.items() if v is not None} if isinstance(raw, Mapping) else raw
        )
        key = _problem_dedup_key(item)
        if key not in seen:
            seen.add(key)
            collected.append(item)
            if isinstance(item, dict):
                typed_vps.append(item)
    _append_unmatched_problems(reply.get("problems") or (), typed_vps, seen, collected)
    for raw in reply.get("violations") or ():
        if isinstance(raw, Mapping) and any(
            _violation_matches_validation(raw, vp) for vp in typed_vps
        ):
            continue
        key = _problem_dedup_key(raw)
        if key not in seen:
            seen.add(key)
            collected.append(dict(raw) if isinstance(raw, Mapping) else raw)
    return collected


def _append_unmatched_problems(
    raw_problems: Any,
    typed_vps: list[dict[str, Any]],
    seen: set[str],
    collected: list[Any],
) -> None:
    matched_vp_ids: set[int] = set()
    for raw in raw_problems:
        key = _problem_dedup_key(raw)
        if key in seen:
            continue
        if isinstance(raw, Mapping):
            matched = next(
                (
                    i
                    for i, vp in enumerate(typed_vps)
                    if i not in matched_vp_ids and _problem_matches_validation(raw, vp)
                ),
                None,
            )
            if matched is not None:
                matched_vp_ids.add(matched)
                seen.add(key)
                if raw.get("where") and "where" not in typed_vps[matched]:
                    typed_vps[matched]["where"] = raw["where"]
                continue
        seen.add(key)
        collected.append(dict(raw) if isinstance(raw, Mapping) else raw)


def _sync_aligned_moved_outcomes(ctx: _Stage3Context, aligned: list[str]) -> None:
    by_subj = {
        str(r.get("subject") or "").strip(): r
        for r in ctx.draft.history
        if str(r.get("subject") or "").strip()
    }
    for subj in aligned:
        reason = str(by_subj.get(subj, {}).get("reason") or "Aligned moved -> no_impact.")
        ctx.stage2.invariant_outcomes[subj] = {"disposition": "no_impact", "reason": reason}


_MAX_REJUDGMENTS_PER_ROUND = 8


def _known_rejudgment_subjects(ctx: _Stage3Context) -> set[str]:
    known: set[str] = {
        s
        for s in (
            *ctx.stage2.invariant_outcomes,
            *ctx.stage2.stored_base_by_id,
            *(str(r.get("subject") or "").strip() for r in ctx.draft.history),
        )
        if s.startswith("INV-")
    }
    raw_cat = ctx.stage1.post_stage1_bundle.get("invariantCatalog")
    if isinstance(raw_cat, Mapping):
        known.update(str(k).strip() for k in raw_cat if str(k).strip().startswith("INV-"))
    return known


def _execute_rejudgments(
    ctx: _Stage3Context, requests: list[dict[str, str]], round_num: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Run bounded fresh single-invariant Stage-2A rejudgment for known repair-requested subjects."""
    rejudged_rows: list[dict[str, Any]] = []
    rejudged_records: list[dict[str, Any]] = []
    rejudged_entries: list[dict[str, Any]] = []
    known = _known_rejudgment_subjects(ctx)
    seen: set[str] = set()
    prompt_ctx = StagePromptContext(
        leaf_id=ctx.stage0.leaf_id,
        task_doc_ref=ctx.stage0.task_doc_rel_str,
        strip_roots=ctx.strip_roots,
        verified_tests=ctx.stage0.verified_test_nodeids,
    )
    for req in requests:
        if len(seen) >= _MAX_REJUDGMENTS_PER_ROUND:
            break
        subj = str(req.get("subject") or "").strip()
        if not subj.startswith("INV-") or subj in seen or (known and subj not in known):
            continue
        seen.add(subj)
        res = _rejudge_one_invariant(
            ctx, subj, str(req.get("trigger") or "repair"), round_num, prompt_ctx
        )
        if res is not None:
            row, recs, ents = res
            rejudged_rows.append(row)
            rejudged_records.extend(recs)
            rejudged_entries.extend(ents)
    return rejudged_rows, rejudged_records, rejudged_entries


def _resolve_rejudgment_disposition(
    ctx: _Stage3Context, inv_id: str, ans: Mapping[str, Any], base: Mapping[str, Any]
) -> tuple[str, str]:
    old_disp = ctx.provenance.baseline_dispositions.get(inv_id) or str(
        ctx.stage2.invariant_outcomes.get(inv_id, {}).get("disposition") or ""
    )
    fallback = old_disp if old_disp in VALID_INVARIANT_DISPOSITIONS else "no_impact"
    raw_disp = str(ans.get("disposition") or fallback).strip().lower()
    new_disp = raw_disp if raw_disp in VALID_INVARIANT_DISPOSITIONS else fallback
    if new_disp in ("changed", "extended"):
        rec_corpus = quote_corpus(base, base)
        if not (
            validate_quote_grounding(
                str(ans.get("diff_quote") or ""), ctx.stage0.file_diffs, is_diff=True
            )
            and validate_quote_grounding(
                str(ans.get("record_quote") or ans.get("invariant_quote") or ""),
                rec_corpus,
                is_diff=False,
            )
        ):
            new_disp = "moved" if old_disp == "moved" else "no_impact"
    return old_disp, new_disp


def _attached_handoff_covers(draft: HandoffDraft, inv_id: str) -> list[dict[str, Any]]:
    covers: list[dict[str, Any]] = []
    for entry in draft.entries:
        eid = str(entry.get("id") or "").strip()
        if eid and str(entry.get("invariant_id") or "").strip() == inv_id:
            covers.append({"handoff": eid})
    return covers


def _rejudgment_cover_sources(
    ctx: _Stage3Context, inv_id: str, row_covers: Any, *, allow_handoff: bool
) -> list[dict[str, Any]]:
    existing_row = next(
        (h for h in ctx.draft.history if str(h.get("subject") or "").strip() == inv_id), None
    )
    existing_covers = existing_row.get("covers") if isinstance(existing_row, Mapping) else None
    raw: list[Any] = []
    if isinstance(existing_covers, list):
        raw.extend(existing_covers)
    if isinstance(row_covers, list):
        raw.extend(row_covers)
    if allow_handoff:
        raw.extend(_attached_handoff_covers(ctx.draft, inv_id))
    return [c for c in raw if isinstance(c, dict)]


def _rejudgment_covers(
    ctx: _Stage3Context, inv_id: str, row_covers: Any, *, allow_handoff: bool = True
) -> list[dict[str, Any]]:
    """Preserve existing, model-supplied, and attached handoff covers on rejudged rows."""
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for cov in _rejudgment_cover_sources(ctx, inv_id, row_covers, allow_handoff=allow_handoff):
        ref = str(cov.get("handoff") or "").strip()
        if not allow_handoff and ref:
            ctx.provenance.deterministic_alignments.append(
                {"kind": "strip_dangling_handoff_cover", "subject": inv_id, "handoff": ref}
            )
            continue
        key = json.dumps(cov, sort_keys=True, ensure_ascii=False)
        if key not in seen:
            seen.add(key)
            merged.append(dict(cov))
    return merged


def _prepare_rejudgment_records(
    ctx: _Stage3Context,
    new_disp: str,
    ans: Mapping[str, Any],
    base: dict[str, Any],
) -> list[dict[str, Any]]:
    if new_disp != "changed":
        return []
    return [
        sanitize_record_for_store(
            rec, ctx.cfg.memory_root, fallback_base=base, default_kind="invariant"
        )
        for rec in (ans.get("records") or ())
        if isinstance(rec, dict)
    ]


def _prepare_rejudgment_entries(
    ctx: _Stage3Context,
    inv_id: str,
    new_disp: str,
    ans: Mapping[str, Any],
) -> list[dict[str, Any]] | None:
    if new_disp not in ("changed", "extended"):
        return []
    entries = raw_entries(ans.get("entries"))
    for entry in entries:
        entry.setdefault("invariant_id", inv_id)
    if new_disp == "extended":
        entries = [normalize_unchanged_entry_keep(e, inv_id, ctx.provenance) for e in entries]
    if err := validate_stage2a_entries(entries, inv_id):
        ctx.provenance.deterministic_alignments.append(
            {"kind": "rejudgment_entry_validation_failed", "subject": inv_id, "error": err}
        )
        return None
    return entries


def _extract_rejudgment_answer(parsed: Mapping[str, Any], inv_id: str) -> dict[str, Any] | None:
    items = parsed.get("items")
    return next(
        (x for x in (items or ()) if isinstance(x, dict) and str(x.get("id") or "") == inv_id),
        None,
    )


def _call_validated_rejudgment(
    ctx: _Stage3Context,
    item: dict[str, Any],
    evidence: tuple[str, dict[str, str], list[str]],
    round_num: int,
    *,
    prompt_ctx: StagePromptContext,
) -> tuple[Any, dict[str, Any]] | None:
    inv_id = str(item["id"])
    prompt = build_stage2a_knowledge_prompt("invariants", [item], prompt_ctx)
    call = ctx.client.call_json(
        phase="stage3_fresh_rejudgment",
        slice_label=f"{inv_id}_r{round_num}",
        user_prompt=prompt,
        use_shared_prefix=False,
    )
    ans = _extract_rejudgment_answer(call.parsed_json, inv_id)
    if ans is None:
        return None
    err = validate_invariant_reply(ans, evidence, check_quotes=True)
    if err is None:
        return call, ans
    ctx.client.telemetry.item_reasks += 1
    reask_prompt = (
        f"{prompt}\n\nPREVIOUS REPLY FOR {inv_id} FAILED VALIDATION: {err}\n"
        "Fix every reported issue and return the corrected JSON item."
    )
    call2 = ctx.client.call_json(
        phase="stage3_fresh_rejudgment_reask",
        slice_label=f"{inv_id}_r{round_num}_reask",
        user_prompt=reask_prompt,
        use_shared_prefix=False,
    )
    ans2 = _extract_rejudgment_answer(call2.parsed_json, inv_id)
    if ans2 is not None and validate_invariant_reply(ans2, evidence, check_quotes=False) is None:
        return call2, ans2
    return (call2, ans2) if ans2 is not None else (call, ans)


def _rejudge_one_invariant(
    ctx: _Stage3Context,
    inv_id: str,
    trigger: str,
    round_num: int,
    prompt_ctx: StagePromptContext,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]] | None:
    base = ctx.stage2.stored_base_by_id.get(inv_id) or {"id": inv_id}
    item = {"id": inv_id, "record": base, "trigger": trigger, "diffs": dict(ctx.stage0.file_diffs)}
    evidence = (quote_corpus(base, base), dict(ctx.stage0.file_diffs), [])
    got = _call_validated_rejudgment(ctx, item, evidence, round_num, prompt_ctx=prompt_ctx)
    if got is None:
        return None
    call, ans = got
    old_disp, new_disp = _resolve_rejudgment_disposition(ctx, inv_id, ans, base)
    entries = _prepare_rejudgment_entries(ctx, inv_id, new_disp, ans)
    if entries is None:
        return None
    raw_h = ans.get("history_row")
    row: dict[str, Any] = {
        **(dict(raw_h) if isinstance(raw_h, dict) else {}),
        "subject": inv_id,
        "disposition": new_disp,
    }
    if new_disp == "changed" and not row.get("effect") and ans.get("effect"):
        row["effect"] = str(ans["effect"]).strip()
    row.setdefault("reason", str(ans.get("reasoning") or f"Fresh rejudgment: {new_disp}."))
    if new_disp in ("changed", "extended", "moved"):
        carried = _rejudgment_covers(
            ctx, inv_id, row.get("covers"), allow_handoff=new_disp in ("changed", "extended")
        )
        if carried:
            row["covers"] = carried
        else:
            row.pop("covers", None)
    elif new_disp == "no_impact":
        row.pop("covers", None)
    normalize_invariant_effect(row, new_disp)
    recs = _prepare_rejudgment_records(ctx, new_disp, ans, base)
    ns_entries, norm_recs, norm_hist, _ = register_emitted(
        ctx.draft,
        ctx.provenance,
        EmittedBatch(
            entries=entries,
            records=recs,
            history_rows=[row],
            allow_disposition_change=True,
        ),
        CallOrigin(
            call.call_id, "stage3_fresh_rejudgment", call.prompt_sha256, call.reasoning_text
        ),
    )
    if old_disp and old_disp != new_disp:
        ctx.provenance.record_flip(
            DispositionFlipRecord(
                "stage3_fresh_rejudgment",
                inv_id,
                old_disp,
                new_disp,
                trigger,
                call.call_id,
                call.prompt_sha256,
            )
        )
    ctx.provenance.baseline_dispositions[inv_id] = new_disp
    final_row = norm_hist[0]
    ctx.stage2.invariant_outcomes[inv_id] = {"disposition": new_disp, "reason": final_row["reason"]}
    return final_row, norm_recs, ns_entries
