"""Stage 1: typed ``CardDecision`` batching, deterministic rendering, and transactional apply."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agents_remember.application.curation_pipeline.backends.token_gate import count_tokens
from agents_remember.application.knowledge_worklist.unexplained import answering_trace_subjects
from agents_remember.memory_quality.converted_cards import card_sidecar_path, is_overview
from agents_remember.models.curation_pipeline.calls import response_schema_for_model
from agents_remember.worktrees.modules.onboarding_trace import counted_change

from .. import batching as _batch
from .. import config as _cfg
from .. import draft as _d
from ..apply import apply_card_plan, read_card_pair_bytes, shared_card_authoring_scope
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

    def to_item(self, shared: frozenset[str] = frozenset()) -> _d.Row:
        sd = {
            p: ("(see LEAF SHARED CONTEXT)" if p in shared else t)
            for p, t in sorted(self.source_diffs.items())
        }
        it: _d.Row = {
            "id": self.card_rel,
            "card": self.card_rel,
            "exists": self.existing is not None,
        }
        it |= {"is_overview": is_overview(self.card_rel), "existing_markdown": self.existing or ""}
        it |= {
            "source_diffs": sd,
            "judgment_anchors": self.anchors,
            "sidecar_references": self.sidecar,
        }
        if self.allowed_note_refs is not None:
            it["required_note_revisions"] = list(self.allowed_note_refs)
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
        s.removeprefix("onboarding:").lstrip("/")
        for s in answering_trace_subjects(it for it in wl if not it.get("satisfiedBy"))
        if s.startswith("onboarding:")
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
            crel, {"kind": "onboarding_trace", "subject": f"onboarding:{src}", "facts": facts}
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
    return {k: refs[k] for k in nums if k in refs} if nums else dict(refs)


def _card_source_diffs(
    crel: str, tr: Mapping[str, Any] | None, ref: Mapping[str, Any] | None, s0: Stage0State
) -> dict[str, str]:
    cands: set[str] = set() if is_overview(crel) else {_r.card_to_source_path(crel)}
    facts = _d.as_map(_d.as_map(tr).get("facts"))
    if src := _d.sval(facts, "sourcePath"):
        cands.add(src)
    for item in facts.get("sources") or ():
        if isinstance(item, str) and item.strip():
            cands.add(item.strip())
    cands.update(
        p for a in _d.as_maps(_d.as_map(ref).get("judgmentAnchors")) if (p := _d.sval(a, "path"))
    )
    return {p: s0.file_diffs[p] for p in sorted(cands) if p in s0.file_diffs}


def _fit_card_diffs(ctx: Stage1Inputs, work: _CardWork) -> _CardWork:
    bud = ctx.client.prompt_budget
    stok = count_tokens(str(getattr(ctx.client, "system_prompt", "") or ""))
    diffs = dict(work.source_diffs)
    while diffs:
        pr = build_stage1_cards_prompt(
            [replace(work, source_diffs=diffs).to_item()], strip_roots=ctx.strip_roots
        )
        if stok + count_tokens(pr) + 256 <= bud:
            break
        big = max(diffs, key=lambda p: len(diffs[p]))
        lns = diffs[big].splitlines()
        add = sum(1 for x in lns if x.startswith("+") and not x.startswith("+++ "))
        rem = sum(1 for x in lns if x.startswith("-") and not x.startswith("--- "))
        hdr = "\n".join([x for x in lns if x.startswith(("+++ ", "--- ", "@@ "))][:20])
        summ = f"[oversized diff summarized for {big}: +{add}/-{rem} lines]\n{hdr}"
        if summ == diffs[big]:
            break
        diffs[big] = summ
        al = {"kind": "oversized_card_diff_summarized", "card": work.card_rel, "path": big}
        ctx.provenance.deterministic_alignments.append(al)
    return replace(work, source_diffs=diffs)


def _check_target_identity(work: _CardWork, raw: Mapping[str, Any]) -> str | None:
    raw_id = _d.sval(raw, "id")
    raw_card = _d.sval(raw, "card")
    if not raw_id and not raw_card:
        return f"card decision missing target card/id for {work.card_rel!r}"
    if raw_id and _r.as_onboarding_rel(raw_id) != work.card_rel:
        return f"id mismatch: expected {work.card_rel!r}, got {raw_id!r}"
    if raw_card and _r.as_onboarding_rel(raw_card) != work.card_rel:
        return f"card mismatch: expected {work.card_rel!r}, got {raw_card!r}"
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
    note_only = work.note_only or (nrefs is not None and work.allowed_actions == ("update",))
    stale = set(nrefs) if nrefs is not None else {int(r) for r in work.judgment_refs if r.isdigit()}
    allowed_headings, allowed_chunk_refs = chunk_bounds
    scope = _r.CardPlanScope(
        frozenset(stale),
        frozenset(nrefs) if nrefs is not None else None,
        note_only,
        allowed_headings,
        allowed_chunk_refs,
        code_root,
        memory_root,
    )
    try:
        plan = _r.plan_card_decision(work.existing, dec, scope=scope)
    except ValueError as err:
        return None, None, str(err)
    return dec, plan, None


def _apply_and_record(
    ctx: Stage1Inputs,
    dec: _r.CardDecision,
    plan: _r.CardApplyPlan,
    call: _batch.CallRecord | None,
) -> str | None:
    author, c = ctx.stage0.leaf_id or "curation-pipeline", ctx.cfg
    app = apply_card_plan(
        c.memory_root, c.code_root, plan, author=author, tx=ctx.bridge.transaction
    )
    if not app.ok:
        return app.error or "card apply failed"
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
    return None


def _build_single_prompt(
    ctx: Stage1Inputs,
    work: _CardWork,
    hrange: Any,
    crefs: Any,
    last_err: str | None,
) -> tuple[str, bool]:
    kw: _d.Row = {"heading_range": hrange, "chunk_refs": crefs, "retry_error": last_err}
    use_sh = bool(ctx.stage0.shared_prefix) and not hrange
    if use_sh:
        pr = build_stage1_cards_prompt(
            [work.to_item(ctx.stage0.shared_diff_files)], **kw, strip_roots=ctx.strip_roots
        )
        stok = count_tokens(str(getattr(ctx.client, "system_prompt", "") or ""))
        ptok = count_tokens(ctx.stage0.shared_prefix)
        if stok + ptok + count_tokens(pr) + 256 <= ctx.client.prompt_budget:
            return pr, True
    return build_stage1_cards_prompt([work.to_item()], **kw, strip_roots=ctx.strip_roots), False


def _execute_work(
    ctx: Stage1Inputs,
    work: _CardWork,
    *,
    phase: str = "stage1_cards",
    scope: tuple[Any, Any] = (None, None),
    retry_err: str | None = None,
) -> tuple[_r.CardDecision, _r.CardApplyPlan]:
    hrange, crefs = scope
    allowed_h = frozenset(sec.heading for sec in hrange) if hrange else None
    allowed_r = frozenset(int(r) for r in crefs if str(r).isdigit()) if crefs else None
    schema = response_schema_for_model(_r.Stage1BatchResponse)
    last_err, attempts = retry_err, max(1, ctx.cfg.max_card_repair_rounds + 1)
    for att in range(1, attempts + 1):
        if att > 1:
            ctx.client.telemetry.item_reasks += 1
        pr, use_sh = _build_single_prompt(ctx, work, hrange, crefs, last_err)
        ph = phase if att == 1 else f"{phase}_reask"
        ckw: _d.Row = {"phase": ph, "slice_label": f"{work.card_rel}_a{att}", "user_prompt": pr}
        call = ctx.client.call_json(**ckw, use_shared_prefix=use_sh, response_schema=schema)
        raw_items = _d.as_maps(_d.as_map(call.parsed_json).get("items"))
        if len(raw_items) != 1:
            last_err = (
                f"expected exactly 1 CardDecision item for {work.card_rel!r}, got {len(raw_items)}"
            )
            continue
        dec, plan, err = _parse_and_plan(
            work,
            raw_items[0],
            ctx.cfg.code_root,
            chunk_bounds=(allowed_h, allowed_r),
            memory_root=ctx.cfg.memory_root,
        )
        if err or dec is None or plan is None:
            last_err = err or "missing CardDecision item"
            continue
        if (aerr := _apply_and_record(ctx, dec, plan, call)) is None:
            return dec, plan
        last_err = aerr
    msg = f"{work.card_rel} failed after {attempts} attempts: {last_err}"
    _cfg.abort(_cfg.StopReason.ANCHOR_RETRY_EXHAUSTED, msg)


def _process_small_cards(ctx: Stage1Inputs, works: Sequence[_CardWork]) -> None:
    if not works:
        return
    by_id, code, mem = {w.card_rel: w for w in works}, ctx.cfg.code_root, ctx.cfg.memory_root
    sr = ctx.strip_roots
    items = [w.to_item(ctx.stage0.shared_diff_files) for w in works]

    def _no_sh(b: Sequence[_d.Row]) -> str:
        return build_stage1_cards_prompt(
            [by_id[str(it["id"])].to_item() for it in b], strip_roots=sr
        )

    def _val(it: Mapping[str, Any], ans: Mapping[str, Any]) -> str | None:
        return _parse_and_plan(by_id[str(it["id"])], ans, code, memory_root=mem)[2]

    sch, sh = response_schema_for_model(_r.Stage1BatchResponse), bool(ctx.stage0.shared_prefix)
    bcfg = _batch.BatchExecutionConfig(
        "stage1_cards",
        lambda b: build_stage1_cards_prompt(b, strip_roots=sr),
        _batch.OUTPUT_TOKENS_CARD,
        _val,
        sh,
    )
    bcfg = replace(bcfg, build_prompt_without_shared=_no_sh, response_schema=sch)
    for item, ans, call in _batch.execute_batched_items(ctx.client, items, bcfg):
        w = by_id[str(item["id"])]
        dec, plan, _ = _parse_and_plan(w, ans, code, memory_root=mem)
        assert dec is not None and plan is not None
        if err := _apply_and_record(ctx, dec, plan, call):
            _execute_work(ctx, w, retry_err=err)


def _finalize_chunked_judgment(
    ctx: Stage1Inputs, card_rel: str, decs: Sequence[tuple[_r.CardDecision, _r.CardApplyPlan]]
) -> None:
    if not decs:
        return
    if any(p.action == "delete" for _, p in decs):
        return
    if any(p.changed or d.action in ("update", "create") for d, p in decs):
        sums = [d.summary for d, _ in decs if d.summary.strip()]
        ctx.result.card_judgments[card_rel] = {
            **decs[-1][0].model_dump(mode="json"),
            "action": "update",
            "behavior_changed": any(d.behavior_changed for d, _ in decs),
            "summary": "; ".join(dict.fromkeys(sums)) if sums else f"Updated {card_rel}",
        }


def _process_large_card(ctx: Stage1Inputs, work: _CardWork) -> None:
    mem, mtok = ctx.cfg.memory_root, ctx.client.default_max_tokens
    cp = _r.resolve_confined_card_path(mem, work.card_rel)
    cap = _batch.max_stale_refs_per_chunk(mtok)
    secs = _r.index_heading_sections(work.existing or "")
    need_ref_chunks = bool(work.judgment_refs) and (
        not secs
        or len(work.judgment_refs) > cap
        or any(sum(1 for n in sec.marker_numbers if n in work.judgment_refs) > cap for sec in secs)
    )
    decs: list[tuple[_r.CardDecision, _r.CardApplyPlan]] = []
    if need_ref_chunks:
        for ch in _batch.chunk_stale_refs(work.judgment_refs, max_output_tokens=mtok):
            if not cp.is_file():
                break
            sc = _load_sidecar_refs(mem, work.card_rel, ch)
            sub = replace(
                work, existing=cp.read_text(encoding="utf-8"), judgment_refs=tuple(ch), sidecar=sc
            )
            dec, plan = _execute_work(ctx, sub, scope=(None, ch))
            decs.append((dec, plan))
            if plan.action == "delete":
                return
        _finalize_chunked_judgment(ctx, work.card_rel, decs)
        return
    if not secs:
        _execute_work(ctx, work)
        return
    for grp in _batch.pack_heading_ranges(secs, max_output_tokens=mtok):
        if not cp.is_file():
            break
        br = tuple(n for sec in grp for n in sec.marker_numbers if n in work.judgment_refs)
        sc = _load_sidecar_refs(mem, work.card_rel, br)
        sub = replace(work, existing=cp.read_text(encoding="utf-8"), judgment_refs=br, sidecar=sc)
        dec, plan = _execute_work(ctx, sub, scope=(grp, None))
        decs.append((dec, plan))
        if plan.action == "delete":
            return
    _finalize_chunked_judgment(ctx, work.card_rel, decs)


def _git_show(mem: Path, rel: str) -> bytes | None:
    p = _d.git_run(mem, "show", f"HEAD:{rel}", timeout=15)
    return p.stdout if p.returncode == 0 else None


def _is_counted(
    mem: Path,
    crel: str,
    pre_b: Mapping[str, tuple[bytes | None, bytes | None]],
    facts: Mapping[str, Any],
) -> bool:
    if "countedChange" in facts:
        return bool(facts["countedChange"])
    sc = card_sidecar_path(crel)
    bm, bs = (_git_show(mem, crel), _git_show(mem, sc)) if (mem / ".git").exists() else (None, None)
    if bm is None and bs is None:
        bm, bs = pre_b.get(crel, (None, None))
    cm, cs = read_card_pair_bytes(mem, crel)
    return counted_change({crel: bm, sc: bs}, {crel: cm, sc: cs}, crel, sc)


def _emit_onboarding_traces(
    ctx: Stage1Inputs,
    pre_b: Mapping[str, tuple[bytes | None, bytes | None]],
    traces: Mapping[str, Mapping[str, Any]],
) -> None:
    obs = _d.as_map(ctx.result.post_stage1_bundle.get("obligations"))
    wl_ot = [
        it for it in _d.as_maps(obs.get("worklistItems")) if it.get("kind") == "onboarding_trace"
    ]
    post_t = {_d.sval(it, "subject"): it for it in wl_ot}
    for crel in sorted(set(traces) | set(ctx.result.card_judgments)):
        if (call := ctx.card_calls.get(crel)) is None:
            continue
        subj = _d.sval(_d.as_map(traces.get(crel)), "subject") or _r.card_to_trace_subject(crel)
        judg = ctx.result.card_judgments.get(crel) or {}
        act = _d.sval(judg, "action", "unchanged")
        disp = "updated" if act in ("update", "create", "delete") else "no_impact"
        facts = _d.as_map(_d.as_map(post_t.get(subj)).get("facts"))
        if disp == "updated" and not _is_counted(ctx.cfg.memory_root, crel, pre_b, facts):
            disp = "no_impact"
            al = {"kind": "uncounted_card_edit_to_no_impact", "subject": subj}
            ctx.provenance.deterministic_alignments.append(al)
        rsn = _d.sval(judg, "summary", f"{act} {crel}")
        row = {"subject": subj, "disposition": disp, "reason": rsn}
        hist_calls = ctx.card_call_history.get(crel) or [call]
        parents = tuple(
            dict.fromkeys(c.call_id for c in hist_calls[:-1] if c.call_id != call.call_id)
        )
        orig = _d.CallOrigin(
            call.call_id, call.phase, call.prompt_sha256, call.reasoning_text, parents
        )
        _d.register_emitted(ctx.draft, ctx.provenance, _d.EmittedBatch(history_rows=[row]), orig)


def _pass2_bad_cards(reply: Mapping[str, Any], fallback_cards: Sequence[str]) -> list[str]:
    out: set[str] = set()
    for key in ("refused", "unresolved", "unresolvedTargets", "unreadableSidecars", "stale"):
        for item in reply.get(key) or ():
            raw = (
                item
                if isinstance(item, str)
                else _d.sval(_d.as_map(item), "document")
                or _d.sval(_d.as_map(item), "card")
                or _d.sval(_d.as_map(item), "path")
            )
            if raw:
                rel = _r.as_onboarding_rel(raw)
                if rel.endswith(".json"):
                    rel = f"{rel[:-5]}.md"
                if rel.endswith(".md"):
                    out.add(rel)
    return sorted(out) if out else list(fallback_cards)


def _needs_chunked(w: _CardWork, mtok: int) -> bool:
    return _r.requires_targeted_edits(w.existing) or _batch.needs_heading_range_batching(
        len(w.judgment_refs), max_output_tokens=mtok
    )


def _verify_pass2_citations(
    ctx: Stage1Inputs,
    mut_cards: Sequence[str],
    traces: Mapping[str, Mapping[str, Any]],
    refs: Mapping[str, Mapping[str, Any]],
) -> None:
    docs = [c.removeprefix("onboarding/") for c in mut_cards]
    rep = ctx.bridge.citation_fix(documents=docs, dry_run=False)
    ctx.result.pass2_citation_fix = rep
    if citation_fix_clean(rep):
        return
    mem, mtok = ctx.cfg.memory_root, ctx.client.default_max_tokens
    rounds = max(0, ctx.cfg.max_card_repair_rounds)
    for _ in range(rounds):
        bad_cards = _pass2_bad_cards(rep, mut_cards)
        for c in bad_cards:
            p = _r.resolve_confined_card_path(mem, c)
            ex_t = p.read_text(encoding="utf-8") if p.is_file() else None
            ancs, jrefs = _resolve_anchors(ctx, c, refs.get(c))
            diffs = _card_source_diffs(c, traces.get(c), refs.get(c), ctx.stage0)
            sc = _load_sidecar_refs(mem, c, jrefs)
            w = _fit_card_diffs(ctx, _CardWork(c, ex_t, diffs, ancs, sc, jrefs))
            if _needs_chunked(w, mtok):
                _process_large_card(ctx, w)
            else:
                _execute_work(
                    ctx,
                    w,
                    phase="stage1_pass2_repair",
                    retry_err=f"Pass-2 citation_fix failed: {rep}",
                )
        rep = ctx.bridge.citation_fix(documents=docs, dry_run=False)
        ctx.result.pass2_citation_fix = rep
        if citation_fix_clean(rep):
            return
    _cfg.abort(_cfg.StopReason.ANCHOR_RETRY_EXHAUSTED, f"Pass-2 citation_fix unclean: {rep}")


def run_scoped_card_directives(
    ctx: Stage1Inputs,
    *,
    edit_cards: Sequence[str] = (),
    delete_cards: Sequence[str] = (),
    revise_notes: Mapping[str, Sequence[int]] | None = None,
    directive_reasons: Mapping[str, Sequence[str]] | None = None,
) -> Stage1Result:
    nmap, mem, code = dict(revise_notes or {}), ctx.cfg.memory_root, ctx.cfg.code_root
    rmap = dict(directive_reasons or {})
    with shared_card_authoring_scope(code):
        for c in sorted(set(delete_cards)):
            ex = read_card_pair_bytes(mem, c)[0]
            dec = _r.CardDecision(card=c, action="delete", summary=f"Delete {c}")
            ex_s = ex.decode("utf-8") if ex is not None else None
            plan = _r.plan_card_decision(ex_s, dec, code_root=code)
            if err := _apply_and_record(ctx, dec, plan, None):
                _cfg.abort(_cfg.StopReason.REPAIR_EXHAUSTED, err)
        for c in sorted((set(edit_cards) | set(nmap)) - set(delete_cards)):
            p = _r.resolve_confined_card_path(mem, c)
            ex_t = p.read_text(encoding="utf-8") if p.is_file() else None
            no = c in nmap and c not in edit_cards
            nrefs = tuple(sorted(set(nmap.get(c, ())))) if c in nmap else None
            sc = _load_sidecar_refs(mem, c, [str(n) for n in nrefs] if no and nrefs else [])
            diffs = _card_source_diffs(c, None, None, ctx.stage0)
            jrefs = tuple(str(n) for n in (nrefs or ()))
            acts = ("update",) if no else ("update", "create")
            reasons = tuple(r for r in rmap.get(c, ()) if r.strip())
            w = _CardWork(c, ex_t, diffs, [], sc, jrefs, nrefs, acts, no, reasons)
            _execute_work(ctx, _fit_card_diffs(ctx, w), phase="stage1_scoped_repair")
    return ctx.result


def run_stage1(ctx: Stage1Inputs) -> Stage1Result:
    mem, traces, refs = ctx.cfg.memory_root, *collect_stage1_targets(ctx.stage0.bundle)
    all_cards = sorted(set(traces) | set(refs))
    pre_b = {c: read_card_pair_bytes(mem, c) for c in all_cards}
    small, large = [], []
    for c in all_cards:
        p = _r.resolve_confined_card_path(mem, c)
        ex_t = p.read_text(encoding="utf-8") if p.is_file() else None
        ancs, jrefs = _resolve_anchors(ctx, c, refs.get(c))
        diffs = _card_source_diffs(c, traces.get(c), refs.get(c), ctx.stage0)
        sc = _load_sidecar_refs(mem, c, jrefs)
        w = _fit_card_diffs(ctx, _CardWork(c, ex_t, diffs, ancs, sc, jrefs))
        mtok = ctx.client.default_max_tokens
        (large if _needs_chunked(w, mtok) else small).append(w)
    with shared_card_authoring_scope(ctx.cfg.code_root):
        _process_small_cards(ctx, small)
        for w in large:
            _process_large_card(ctx, w)
        if mut := sorted(set(ctx.result.edited_cards) | set(ctx.result.created_cards)):
            _verify_pass2_citations(ctx, mut, traces, refs)
    ctx.result.post_stage1_bundle = ctx.bridge.build_bundle()
    validate_bundle_worklist_kinds(ctx.result.post_stage1_bundle)
    _emit_onboarding_traces(ctx, pre_b, traces)
    return ctx.result
