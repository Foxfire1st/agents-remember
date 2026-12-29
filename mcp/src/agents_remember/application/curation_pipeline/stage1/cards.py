"""Stage 1: typed ``CardDecision`` batching, deterministic rendering, and transactional apply."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agents_remember.application.curation_pipeline.backends.token_gate import count_tokens
from agents_remember.application.knowledge_worklist.unexplained import answering_trace_subjects
from agents_remember.memory_quality.converted_cards import card_sidecar_path, is_overview
from agents_remember.models.curation_pipeline.calls import response_schema_for_model
from agents_remember.worktrees.modules import onboarding_trace as _ot

from .. import batching as _batch
from .. import config as _cfg
from .. import draft as _d
from ..apply import (
    abort_on_card_failures,
    apply_card_plan,
    collect_card_source_diffs,
    is_counted_card_change,
    read_card_pair_bytes,
    shared_card_authoring_scope,
    summarize_oversized_diff,
)
from ..ar_bridge import InProcessARBridge
from ..prompts import build_stage1_cards_prompt
from ..stage0.prep import Stage0State, validate_bundle_worklist_kinds
from . import renderer as _r


@dataclass
class Stage1Result:
    card_judgments: dict[str, _d.Row] = field(default_factory=dict)
    edited_cards: list[str] = field(default_factory=list)
    created_cards: list[str] = field(default_factory=list)
    deleted_cards: list[str] = field(default_factory=list)
    card_failures: dict[str, str] = field(default_factory=dict)
    card_failure_kinds: dict[str, str] = field(default_factory=dict)
    post_stage1_bundle: _d.Row = field(default_factory=dict)
    pass2_citation_fix: _d.Row = field(default_factory=dict)


@dataclass
class Stage1Inputs:
    cfg: _cfg.PipelineConfig
    stage0: Stage0State
    bridge: InProcessARBridge
    client: _batch.BatchModelClient
    draft: _d.HandoffDraft
    provenance: _d.ProvenanceLedger
    result: Stage1Result = field(default_factory=Stage1Result)
    card_calls: dict[str, _batch.CallRecord] = field(default_factory=dict)
    card_call_history: dict[str, list[_batch.CallRecord]] = field(default_factory=dict)

    @property
    def strip_roots(self) -> tuple[str, ...]:
        return _cfg.merge_strip_roots(self.client, self.cfg)


@dataclass
class _CardWork:
    card_rel: str
    existing: str | None
    source_diffs: dict[str, str]
    anchors: list[_d.Row]
    sidecar: _d.Row
    judgment_refs: tuple[str, ...] = ()
    allowed_note_refs: tuple[int, ...] | None = None
    allowed_actions: tuple[str, ...] | None = None
    note_only: bool = False
    repair_reasons: tuple[str, ...] = ()
    required_note_refs: tuple[int, ...] = ()

    def to_item(self, shared: frozenset[str] = frozenset()) -> _d.Row:
        sd = {
            p: ("(see LEAF SHARED CONTEXT)" if p in shared else t)
            for p, t in sorted(self.source_diffs.items())
        }
        it: _d.Row = {
            "id": self.card_rel,
            "card": self.card_rel,
            "exists": self.existing is not None,
            "is_overview": is_overview(self.card_rel),
            "existing_markdown": self.existing or "",
            "source_diffs": sd,
            "judgment_anchors": self.anchors,
            "sidecar_references": self.sidecar,
        }
        if self.judgment_refs and not self.note_only:
            it["required_stale_refs"] = [int(r) for r in self.judgment_refs if r.isdigit()]
        if note_reqs := (self.required_note_refs or (self.allowed_note_refs or ())):
            it["required_note_revisions"] = list(note_reqs)
        if self.allowed_actions is not None:
            it["allowed_actions"] = list(self.allowed_actions)
        if self.repair_reasons:
            it["repair_reasons"] = list(self.repair_reasons)
        return it


def citation_fix_clean(reply: Mapping[str, Any]) -> bool:
    bad = ("refused", "unresolved", "unresolvedTargets", "unreadableSidecars", "stale")
    return bool(reply.get("ok")) and not any(bool(reply.get(k)) for k in bad)


def _trace_card_rel(item: Mapping[str, Any]) -> str:
    facts = _d.as_map(item.get("facts"))
    if raw := _d.sval(facts, "markdown") or _d.sval(facts, "cardPath"):
        return _r.as_onboarding_rel(raw)
    return _r.trace_subject_to_card_rel(_d.sval(item, "subject"))


def _uncovered_trace_sources(wl: Sequence[_d.Row], unexp: Sequence[_d.Row]) -> list[str]:
    out = {
        s.removeprefix(_ot.SUBJECT_PREFIX).lstrip("/")
        for s in answering_trace_subjects(it for it in wl if not it.get("satisfiedBy"))
        if s.startswith(_ot.SUBJECT_PREFIX)
    }
    for h in unexp:
        if (
            h.get("coverageState") == "uncovered"
            and not h.get("satisfiedBy")
            and "onboarding_trace" in (h.get("admits") or ())
        ):
            out.add(_d.sval(h, "path").lstrip("/"))
    return sorted(s for s in out if s)


def collect_stage1_targets(
    bundle: Mapping[str, Any],
) -> tuple[dict[str, _d.Row], dict[str, _d.Row]]:
    obs = _d.as_map(bundle.get("obligations"))
    wl, traces = _d.as_maps(obs.get("worklistItems")), dict[str, _d.Row]()
    for it in wl:
        if it.get("kind") != "onboarding_trace":
            continue
        facts = _d.as_map(it.get("facts"))
        if it.get("satisfiedBy") and not facts.get("sidecarUnreadable"):
            continue
        if crel := _trace_card_rel(it):
            traces[crel] = it
    unexp = _d.as_maps(bundle.get("unexplainedHunks") or obs.get("unexplainedHunks"))
    for src in _uncovered_trace_sources(wl, unexp):
        crel, _ = _r.source_to_card_paths(src)
        facts = {"markdown": crel, "cardPath": crel, "sources": [src], "sourcePath": src}
        traces.setdefault(
            crel, {"kind": "onboarding_trace", "subject": _ot.card_subject(src), "facts": facts}
        )
    by_sc = _d.as_maps(_d.as_map(obs.get("referenceAnchors")).get("bySidecar"))
    refs = {
        c: e
        for e in by_sc
        if (int(e.get("judgmentCount") or 0) > 0 or bool(e.get("judgmentAnchors")))
        and (c := _r.as_onboarding_rel(_d.sval(e, "document")))
    }
    return traces, refs


def _ref_key(ref: str) -> tuple[int, int, str]:
    return (0, int(ref), ref) if ref.isdigit() else (1, 0, ref)


def _anchor_num(a: Mapping[str, Any]) -> str:
    raw = _d.sval(a, "field") or _d.sval(a, "reference")
    if raw.startswith("references.") and len(ps := raw.split(".")) >= 2:
        return ps[1].strip()
    if raw.startswith("references[") and raw.endswith("]"):
        raw = raw[11:-1].strip()
    return raw.strip("[]")


def _resolve_anchors(
    ctx: Stage1Inputs, crel: str, ref: Mapping[str, Any] | None
) -> tuple[list[_d.Row], tuple[str, ...]]:
    if not ref:
        return [], ()
    ancs = _d.as_maps(ref.get("judgmentAnchors"))
    if int(ref.get("judgmentAnchorsTruncated") or 0) > 0:
        sc = _d.sval(ref, "sidecar") or card_sidecar_path(crel)
        if fetched := ctx.bridge.untruncated_judgment_anchors(sc):
            ancs = [dict(a) for a in fetched]
            al = {"kind": "untruncated_judgment_anchors_fetched", "card": crel, "count": len(ancs)}
            ctx.provenance.deterministic_alignments.append(al)
        elif rr := [str(r) for r in (ref.get("judgmentRefs") or ()) if str(r).strip()]:
            al = {"kind": "judgment_refs_union_fallback", "card": crel, "count": len(rr)}
            ctx.provenance.deterministic_alignments.append(al)
            return ancs, tuple(sorted(set(rr), key=_ref_key))
        else:
            _cfg.abort(
                _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT, f"{crel} truncated anchors without census"
            )
    return ancs, tuple(sorted({n for a in ancs if (n := _anchor_num(a))}, key=_ref_key))


def _load_sidecar_refs(mem: Path, crel: str, nums: Sequence[str]) -> _d.Row:
    refs = _d.as_map(_d.read_json_dict(mem / card_sidecar_path(crel)).get("references"))
    if nums:
        return {k: refs[k] for k in nums if k in refs}
    return dict(refs) if len(refs) <= _batch.MAX_STALE_REFS_PER_CHUNK else {}


def _card_source_diffs(
    crel: str, tr: Mapping[str, Any] | None, ref: Mapping[str, Any] | None, s0: Stage0State
) -> dict[str, str]:
    is_ov = is_overview(crel)
    return collect_card_source_diffs(
        tr, ref, s0.file_diffs, is_ov=is_ov, src_path="" if is_ov else _r.card_to_source_path(crel)
    )


def _fit_card_diffs(ctx: Stage1Inputs, work: _CardWork) -> _CardWork:
    bud, diffs = ctx.client.prompt_budget, dict(work.source_diffs)
    stok = count_tokens(str(getattr(ctx.client, "system_prompt", "") or ""))
    while diffs:
        pr = build_stage1_cards_prompt(
            [replace(work, source_diffs=diffs).to_item()], strip_roots=ctx.strip_roots
        )
        if stok + count_tokens(pr) + 256 <= bud:
            break
        big = max(diffs, key=lambda p: len(diffs[p]))
        if (summ := summarize_oversized_diff(big, diffs[big])) == diffs[big]:
            break
        diffs[big] = summ
        ctx.provenance.deterministic_alignments.append(
            {"kind": "oversized_card_diff_summarized", "card": work.card_rel, "path": big}
        )
    return replace(work, source_diffs=diffs)


def _check_target_identity(work: _CardWork, raw: Mapping[str, Any]) -> str | None:
    raw_id, raw_card = _d.sval(raw, "id"), _d.sval(raw, "card")
    if not raw_id and not raw_card:
        return f"card decision missing target card/id for {work.card_rel!r}"
    for lbl, val in (("id", raw_id), ("card", raw_card)):
        if val and _r.as_onboarding_rel(val) != work.card_rel:
            return f"{lbl} mismatch: expected {work.card_rel!r}, got {val!r}"
    return None


def _parse_and_plan(
    work: _CardWork,
    raw: Mapping[str, Any],
    code_root: Path,
    *,
    chunk_bounds: tuple[frozenset[str] | None, frozenset[int] | None] = (None, None),
    memory_root: Path | None = None,
) -> tuple[_r.CardDecision | None, _r.CardApplyPlan | None, str | None]:
    if id_err := _check_target_identity(work, raw):
        return None, None, id_err
    pay = {k: v for k, v in raw.items() if k != "id"}
    pay.setdefault("card", work.card_rel)
    try:
        dec = _r.CardDecision.model_validate(pay)
    except ValidationError as exc:
        return None, None, f"CardDecision schema invalid: {exc.errors()[0]['msg']}"
    if dec.card != work.card_rel:
        return None, None, f"card mismatch: expected {work.card_rel!r}, got {dec.card!r}"
    if work.allowed_actions is not None and dec.action not in work.allowed_actions:
        return None, None, f"action {dec.action!r} not in {list(work.allowed_actions)}"
    nrefs = work.allowed_note_refs
    req_notes = frozenset(work.required_note_refs or (nrefs or ()))
    stale = frozenset(int(r) for r in work.judgment_refs if r.isdigit())
    an = frozenset(nrefs) if nrefs is not None else None
    scope = _r.CardPlanScope(
        stale, an, work.note_only, *chunk_bounds, code_root, memory_root, req_notes
    )
    try:
        return dec, _r.plan_card_decision(work.existing, dec, scope=scope), None
    except ValueError as err:
        return None, None, str(err)


def _apply_and_record(
    ctx: Stage1Inputs, dec: _r.CardDecision, plan: _r.CardApplyPlan, call: _batch.CallRecord | None
) -> tuple[str | None, str]:
    author, c = ctx.stage0.leaf_id or "curation-pipeline", ctx.cfg
    app = apply_card_plan(
        c.memory_root, c.code_root, plan, author=author, tx=ctx.bridge.transaction
    )
    if not app.ok:
        return app.error or "card apply failed", app.error_kind or "mcp_refusal"
    if call is not None:
        ctx.card_calls[plan.card_rel] = call
        ctx.card_call_history.setdefault(plan.card_rel, []).append(call)
    prev = ctx.result.card_judgments.get(plan.card_rel) or {}
    if plan.action == "unchanged" and _d.sval(prev, "action") in ("create", "update", "delete"):
        s = "; ".join(
            dict.fromkeys(x for x in (_d.sval(prev, "summary"), dec.summary.strip()) if x)
        )
        ctx.result.card_judgments[plan.card_rel] = {**prev, "summary": s or prev.get("summary", "")}
    else:
        ctx.result.card_judgments[plan.card_rel] = dec.model_dump(mode="json")
    bkt = (
        ctx.result.created_cards
        if plan.action == "create"
        else ctx.result.deleted_cards
        if plan.action == "delete"
        else (ctx.result.edited_cards if plan.changed else None)
    )
    if bkt is not None and plan.card_rel not in bkt:
        bkt.append(plan.card_rel)
    return None, ""


def _build_single_prompt(
    ctx: Stage1Inputs, work: _CardWork, hrange: Any, crefs: Any, last_err: str | None
) -> tuple[str, bool]:
    kw: _d.Row = {"heading_range": hrange, "chunk_refs": crefs, "retry_error": last_err}
    if bool(ctx.stage0.shared_prefix) and not hrange:
        pr = build_stage1_cards_prompt(
            [work.to_item(ctx.stage0.shared_diff_files)], **kw, strip_roots=ctx.strip_roots
        )
        stok = count_tokens(str(getattr(ctx.client, "system_prompt", "") or ""))
        if (
            stok + count_tokens(ctx.stage0.shared_prefix) + count_tokens(pr) + 256
            <= ctx.client.prompt_budget
        ):
            return pr, True
    return build_stage1_cards_prompt([work.to_item()], **kw, strip_roots=ctx.strip_roots), False


def _eval_single_call(
    ctx: Stage1Inputs,
    work: _CardWork,
    call: _batch.CallRecord,
    cb: tuple[frozenset[str] | None, frozenset[int] | None],
) -> tuple[tuple[_r.CardDecision, _r.CardApplyPlan] | None, str, str]:
    raw_items = _d.as_maps(_d.as_map(call.parsed_json).get("items"))
    if len(raw_items) != 1:
        return (
            None,
            f"expected 1 CardDecision item for {work.card_rel!r}, got {len(raw_items)}",
            "schema",
        )
    dec, plan, perr = _parse_and_plan(
        work, raw_items[0], ctx.cfg.code_root, chunk_bounds=cb, memory_root=ctx.cfg.memory_root
    )
    if perr or dec is None or plan is None:
        return None, perr or "missing CardDecision item", "schema"
    aerr, akind = _apply_and_record(ctx, dec, plan, call)
    return ((dec, plan), "", "") if aerr is None else (None, aerr, akind or "mcp_refusal")


def _execute_work(
    ctx: Stage1Inputs,
    work: _CardWork,
    *,
    phase: str = "stage1_cards",
    scope: tuple[Any, Any] = (None, None),
    retry_err: str | None = None,
) -> tuple[_r.CardDecision, _r.CardApplyPlan] | None:
    hrange, crefs = scope
    cb = (
        frozenset(sec.heading for sec in hrange) if hrange else None,
        frozenset(int(r) for r in crefs if str(r).isdigit()) if crefs else None,
    )
    schema = response_schema_for_model(_r.Stage1BatchResponse)
    seen_shas, seen_errs = set[str](), ({retry_err} if retry_err else set[str]())
    last_err, last_kind = retry_err or "", "schema"
    for att in range(1, (2 if retry_err else 3)):
        if att > 1 or retry_err:
            ctx.client.telemetry.item_reasks += 1
        pr, use_sh = _build_single_prompt(ctx, work, hrange, crefs, last_err or None)
        pr_sha = hashlib.sha256(pr.encode("utf-8")).hexdigest()
        if pr_sha in seen_shas:
            break
        seen_shas.add(pr_sha)
        ph = phase if att == 1 and not retry_err else f"{phase}_reask"
        ckw: _d.Row = {"phase": ph, "slice_label": f"{work.card_rel}_a{att}", "user_prompt": pr}
        try:
            call = ctx.client.call_json(**ckw, use_shared_prefix=use_sh, response_schema=schema)
        except _cfg.HarnessAbort as ab:
            if ab.stop_reason is not _cfg.StopReason.LLM_SCHEMA_INVALID:
                raise
            err, kind = ab.detail, "schema"
        else:
            applied, err, kind = _eval_single_call(ctx, work, call, cb)
            if applied is not None:
                return applied
        last_err, last_kind = err, kind
        if kind == "io" or err in seen_errs:
            break
        seen_errs.add(err)
    ctx.result.card_failures[work.card_rel] = last_err or "card update failed"
    ctx.result.card_failure_kinds[work.card_rel] = last_kind
    return None


def _process_small_cards(ctx: Stage1Inputs, works: Sequence[_CardWork]) -> None:
    if not works:
        return
    by_id, code, mem = {w.card_rel: w for w in works}, ctx.cfg.code_root, ctx.cfg.memory_root
    sr, items = ctx.strip_roots, [w.to_item(ctx.stage0.shared_diff_files) for w in works]
    sch, sh = response_schema_for_model(_r.Stage1BatchResponse), bool(ctx.stage0.shared_prefix)
    bcfg = _batch.BatchExecutionConfig(
        "stage1_cards",
        lambda b: build_stage1_cards_prompt(b, strip_roots=sr),
        _batch.OUTPUT_TOKENS_CARD,
        lambda it, ans: _parse_and_plan(by_id[str(it["id"])], ans, code, memory_root=mem)[2],
        sh,
        build_prompt_without_shared=lambda b: build_stage1_cards_prompt(
            [by_id[str(it["id"])].to_item() for it in b], strip_roots=sr
        ),
        response_schema=sch,
        id_keys=("id", "card"),
    )
    for item, ans, call in _batch.execute_batched_items(ctx.client, items, bcfg):
        w = by_id[str(item["id"])]
        dec, plan, _ = _parse_and_plan(w, ans, code, memory_root=mem)
        assert dec is not None and plan is not None
        aerr, akind = _apply_and_record(ctx, dec, plan, call)
        if not aerr:
            continue
        if akind == "io":
            ctx.result.card_failures[w.card_rel] = aerr
            ctx.result.card_failure_kinds[w.card_rel] = akind
        else:
            _execute_work(ctx, w, retry_err=aerr)


def _finalize_chunked_judgment(
    ctx: Stage1Inputs, card_rel: str, decs: Sequence[tuple[_r.CardDecision, _r.CardApplyPlan]]
) -> None:
    if not decs or any(p.action == "delete" for _, p in decs):
        return
    if any(p.changed or d.action in ("update", "create") for d, p in decs):
        sums = [d.summary for d, _ in decs if d.summary.strip()]
        ctx.result.card_judgments[card_rel] = {
            **decs[-1][0].model_dump(mode="json"),
            "action": "update",
            "behavior_changed": any(d.behavior_changed for d, _ in decs),
            "summary": "; ".join(dict.fromkeys(sums)) if sums else f"Updated {card_rel}",
        }


def _chunk_work(mem: Path, cp: Path, work: _CardWork, refs: Sequence[str]) -> _CardWork:
    rs = set(refs)
    ancs = [a for a in work.anchors if _anchor_num(a) in rs] if rs else []
    sc = _load_sidecar_refs(mem, work.card_rel, refs) if rs else {}
    return replace(
        work,
        existing=cp.read_text(encoding="utf-8"),
        anchors=ancs,
        judgment_refs=tuple(refs),
        sidecar=sc,
    )


def _run_large_chunks(
    ctx: Stage1Inputs,
    work: _CardWork,
    cp: Path,
    chunks: Sequence[tuple[Sequence[str], tuple[Any, Any]]],
) -> None:
    decs: list[tuple[_r.CardDecision, _r.CardApplyPlan]] = []
    for refs, scope in chunks:
        if not cp.is_file():
            break
        res = _execute_work(ctx, _chunk_work(ctx.cfg.memory_root, cp, work, refs), scope=scope)
        if res is None:
            return
        decs.append(res)
        if res[1].action == "delete":
            return
    _finalize_chunked_judgment(ctx, work.card_rel, decs)


def _process_large_card(ctx: Stage1Inputs, work: _CardWork) -> None:
    mem, mtok = ctx.cfg.memory_root, ctx.client.default_max_tokens
    cp = _r.resolve_confined_card_path(mem, work.card_rel)
    cap, secs = (
        _batch.max_stale_refs_per_chunk(mtok),
        _r.index_heading_sections(work.existing or ""),
    )
    need_ref_chunks = bool(work.judgment_refs) and (
        not secs
        or len(work.judgment_refs) > cap
        or any(sum(1 for n in sec.marker_numbers if n in work.judgment_refs) > cap for sec in secs)
    )
    if need_ref_chunks:
        chs = [
            (ch, (None, ch))
            for ch in _batch.chunk_stale_refs(work.judgment_refs, max_output_tokens=mtok)
        ]
        _run_large_chunks(ctx, work, cp, chs)
    elif not secs:
        _execute_work(ctx, work)
    else:
        grps = [
            (
                tuple(n for sec in grp for n in sec.marker_numbers if n in work.judgment_refs),
                (grp, None),
            )
            for grp in _batch.pack_heading_ranges(secs, max_output_tokens=mtok)
        ]
        _run_large_chunks(ctx, work, cp, grps)


def _emit_onboarding_traces(
    ctx: Stage1Inputs,
    pre_b: dict[str, tuple[bytes | None, bytes | None]],
    traces: Mapping[str, Mapping[str, Any]],
) -> None:
    obs = _d.as_map(ctx.result.post_stage1_bundle.get("obligations"))
    post_t = {
        _d.sval(it, "subject"): it
        for it in _d.as_maps(obs.get("worklistItems"))
        if it.get("kind") == "onboarding_trace"
    }
    for crel in sorted(set(traces) | set(ctx.result.card_judgments)):
        if (call := ctx.card_calls.get(crel)) is None:
            continue
        subj = _d.sval(_d.as_map(traces.get(crel)), "subject") or _r.card_to_trace_subject(crel)
        if is_overview(crel) and crel not in traces and subj not in post_t:
            continue
        judg = ctx.result.card_judgments.get(crel) or {}
        act = _d.sval(judg, "action", "unchanged")
        disp = "updated" if act in ("update", "create", "delete") else "no_impact"
        facts = _d.as_map(_d.as_map(post_t.get(subj)).get("facts"))
        if disp == "updated" and not is_counted_card_change(
            ctx.cfg.memory_root, crel, pre_b, facts
        ):
            disp = "no_impact"
            al = {"kind": "uncounted_card_edit_to_no_impact", "subject": subj}
            ctx.provenance.deterministic_alignments.append(al)
        rsn = _d.sval(judg, "summary", f"{act} {crel}")
        row = {"subject": subj, "disposition": disp, "reason": rsn}
        hc = ctx.card_call_history.get(crel) or [call]
        par = tuple(dict.fromkeys(c.call_id for c in hc[:-1] if c.call_id != call.call_id))
        orig = _d.CallOrigin(call.call_id, call.phase, call.prompt_sha256, call.reasoning_text, par)
        _d.register_emitted(ctx.draft, ctx.provenance, _d.EmittedBatch(history_rows=[row]), orig)


def _pass2_bad_cards(reply: Mapping[str, Any], fallback_cards: Sequence[str]) -> list[str]:
    out: set[str] = set()
    for key in ("refused", "unresolved", "unresolvedTargets", "unreadableSidecars", "stale"):
        for it in reply.get(key) or ():
            m = _d.as_map(it)
            raw = (
                it
                if isinstance(it, str)
                else (_d.sval(m, "document") or _d.sval(m, "card") or _d.sval(m, "path"))
            )
            rel = _r.as_onboarding_rel(raw) if raw else ""
            if (rel := f"{rel[:-5]}.md" if rel.endswith(".json") else rel).endswith(".md"):
                out.add(rel)
    return sorted(out) if out else list(fallback_cards)


def _needs_chunked(w: _CardWork, mtok: int) -> bool:
    return _r.requires_targeted_edits(w.existing) or _batch.needs_heading_range_batching(
        len(w.judgment_refs), max_output_tokens=mtok
    )


def _build_card_work(
    ctx: Stage1Inputs, c: str, tr: Mapping[str, Any] | None, ref: Mapping[str, Any] | None
) -> _CardWork:
    mem = ctx.cfg.memory_root
    p = _r.resolve_confined_card_path(mem, c)
    ex_t = p.read_text(encoding="utf-8") if p.is_file() else None
    ancs, jrefs = _resolve_anchors(ctx, c, ref)
    diffs, sc = _card_source_diffs(c, tr, ref, ctx.stage0), _load_sidecar_refs(mem, c, jrefs)
    return _fit_card_diffs(ctx, _CardWork(c, ex_t, diffs, ancs, sc, jrefs))


def _verify_pass2_citations(ctx: Stage1Inputs, mut_cards: Sequence[str]) -> None:
    rep = ctx.bridge.citation_fix(
        documents=[c.removeprefix("onboarding/") for c in mut_cards], dry_run=False
    )
    ctx.result.pass2_citation_fix = rep
    if not citation_fix_clean(rep):
        bad = _pass2_bad_cards(rep, mut_cards)
        _cfg.abort(
            _cfg.StopReason.GATE_FAILED,
            f"stage1_cards: citation_fix reported unclean cards {bad}: {rep}",
        )


def _apply_scoped_deletes(ctx: Stage1Inputs, delete_cards: Sequence[str]) -> None:
    mem, code = ctx.cfg.memory_root, ctx.cfg.code_root
    for c in sorted(set(delete_cards)):
        ex = read_card_pair_bytes(mem, c)[0]
        dec = _r.CardDecision(card=c, action="delete", summary=f"Delete {c}")
        try:
            plan = _r.plan_card_decision(ex.decode("utf-8") if ex else None, dec, code_root=code)
        except ValueError as err:
            ctx.result.card_failures[c], ctx.result.card_failure_kinds[c] = str(err), "plan"
            continue
        aerr, akind = _apply_and_record(ctx, dec, plan, None)
        if aerr is not None:
            ctx.result.card_failures[c], ctx.result.card_failure_kinds[c] = (
                aerr,
                akind or "mcp_refusal",
            )


def run_scoped_card_directives(
    ctx: Stage1Inputs,
    *,
    edit_cards: Sequence[str] = (),
    delete_cards: Sequence[str] = (),
    revise_notes: Mapping[str, Sequence[int]] | None = None,
    directive_reasons: Mapping[str, Sequence[str]] | None = None,
) -> Stage1Result:
    nmap, rmap, mem = dict(revise_notes or {}), dict(directive_reasons or {}), ctx.cfg.memory_root
    with shared_card_authoring_scope(ctx.cfg.code_root):
        _apply_scoped_deletes(ctx, delete_cards)
        for c in sorted((set(edit_cards) | set(nmap)) - set(delete_cards)):
            p = _r.resolve_confined_card_path(mem, c)
            ex_t = p.read_text(encoding="utf-8") if p.is_file() else None
            no = c in nmap and c not in edit_cards
            nrefs = tuple(sorted(set(nmap.get(c, ())))) if c in nmap else ()
            sc = _load_sidecar_refs(mem, c, [str(n) for n in nrefs] if nrefs else [])
            diffs = _card_source_diffs(c, None, None, ctx.stage0)
            acts = ("update", "unchanged") if no else ("update", "create", "unchanged")
            rsns = tuple(r for r in rmap.get(c, ()) if r.strip())
            w = _CardWork(c, ex_t, diffs, [], sc, (), nrefs if no else None, acts, no, rsns, nrefs)
            _execute_work(ctx, _fit_card_diffs(ctx, w), phase="stage1_scoped_repair")
    return ctx.result


def run_stage1(ctx: Stage1Inputs) -> Stage1Result:
    mem, traces, refs = ctx.cfg.memory_root, *collect_stage1_targets(ctx.stage0.bundle)
    all_cards = sorted(set(traces) | set(refs))
    pre_b = {c: read_card_pair_bytes(mem, c) for c in all_cards}
    small, large, mtok = [], [], ctx.client.default_max_tokens
    for c in all_cards:
        w = _build_card_work(ctx, c, traces.get(c), refs.get(c))
        (large if _needs_chunked(w, mtok) else small).append(w)
    with shared_card_authoring_scope(ctx.cfg.code_root):
        for w in large:
            _process_large_card(ctx, w)
        _process_small_cards(ctx, small)
        if ctx.result.card_failures:
            abort_on_card_failures("stage1_cards", ctx.result)
        if mut := sorted(set(ctx.result.edited_cards) | set(ctx.result.created_cards)):
            _verify_pass2_citations(ctx, mut)
    ctx.result.post_stage1_bundle = ctx.bridge.build_bundle()
    validate_bundle_worklist_kinds(ctx.result.post_stage1_bundle)
    _emit_onboarding_traces(ctx, pre_b, traces)
    return ctx.result
