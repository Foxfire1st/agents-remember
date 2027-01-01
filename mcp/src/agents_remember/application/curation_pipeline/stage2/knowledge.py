"""Stage 2A: typed invariant, same-file, and unexplained-hunk triage (0 regexes, 0 writes)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from agents_remember.models.knowledge.effect import ADMITTED_EFFECT_LABELS
from agents_remember.models.knowledge_files import unexplained as _unexp

from .. import batching as _batch
from .. import bundle_gate as _bg
from .. import config as _cfg
from .. import draft as _d
from .. import prompts as _pr
from ..config import PipelineConfig, merge_strip_roots
from ..stage0.prep import Stage0State
from . import candidate_briefs as _cb
from . import closure as _cl
from . import dependent_removal as _dr
from . import dtos as _dtos
from .candidate_briefs import load_same_file_live_invariants
from .relations import run_stage2b
from .unexplained import (
    _allowed_unexplained_decisions,
    _attach_entries_grounded,
    _check_map_lists,
    _collect_unexplained_items,
    _grounded,
    _norm_keep,
    _validate_unexplained,
    quote_corpus,
)

VALID_INVARIANT_DISPOSITIONS = frozenset(_pr.LEAF_INVARIANT_DISPOSITIONS)
_EFFECT_SET = frozenset(ADMITTED_EFFECT_LABELS)
_S2_TOK = {
    "invariants": _batch.OUTPUT_TOKENS_INVARIANT,
    "same_file": _batch.OUTPUT_TOKENS_TRIAGE,
    "unexplained": _batch.OUTPUT_TOKENS_TRIAGE,
    "families": _batch.OUTPUT_TOKENS_FAMILY,
    "dependents": _batch.OUTPUT_TOKENS_DEPENDENT,
    "generic": _batch.OUTPUT_TOKENS_GENERIC,
}


@dataclass
class Stage2Result:
    invariant_outcomes: dict[str, _d.Row] = field(default_factory=dict)
    stored_base_by_id: dict[str, _d.Row] = field(default_factory=dict)
    same_file_entry_ids: set[str] = field(default_factory=set)
    same_file_flagged: set[str] = field(default_factory=set)
    family_outcomes: dict[str, _d.Row] = field(default_factory=dict)
    dependent_outcomes: dict[str, _d.Row] = field(default_factory=dict)
    generic_outcomes: dict[str, _d.Row] = field(default_factory=dict)
    quote_downgrades: list[_d.Row] = field(default_factory=list)
    linked_paths_by_inv: dict[str, list[str]] = field(default_factory=dict)
    owned_entry_ids_by_inv: dict[str, list[str]] = field(default_factory=dict)
    required_cover_ids_by_inv: dict[str, list[str]] = field(default_factory=dict)
    deleted_dependent_docs_by_id: dict[str, str] = field(default_factory=dict)
    max_brief_chars_observed: int = 0
    max_single_brief_chars_observed: int = 0

    def to_summary(self) -> _d.Row:
        return {
            "invariants": len(self.invariant_outcomes),
            "families": len(self.family_outcomes),
            "maxBriefCharsObserved": self.max_brief_chars_observed,
            "maxSingleBriefCharsObserved": self.max_single_brief_chars_observed,
        }


@dataclass(frozen=True, slots=True)
class Stage2Inputs:
    cfg: PipelineConfig
    stage0: Stage0State
    bundle: Mapping[str, Any]
    client: _batch.BatchModelClient
    draft: _d.HandoffDraft
    provenance: _d.ProvenanceLedger
    allocator: _dtos.LocalHandleAllocator | None = None


@dataclass(frozen=True, slots=True)
class InvariantPrepContext:
    default_disp: str
    diffs: Mapping[str, str]
    corpus: str
    has_owned: bool
    provenance: _d.ProvenanceLedger
    required_cover_ids: Sequence[str] = ()
    entry_set_change_ids: frozenset[str] = frozenset()
    reanchored_cover_ids: frozenset[str] | None = None
    memory_root: Path | None = None
    code_root: Path | None = None


def normalize_invariant_effect(row: _d.Row, disp: str) -> None:
    if disp == "deleted":
        row["effect"] = "retire"
    elif disp != "changed":
        row.pop("effect", None)


def _required_cover_id_list(required_cover_ids: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in required_cover_ids:
        if isinstance(raw, str) and (cid := raw.strip()) and cid not in seen:
            seen.add(cid)
            out.append(cid)
    return out


DowngradeGuard = _cb.DowngradeGuard
_classify_fact_cover_changes = _cb.classify_fact_cover_changes
_sidecar_entry_present = _cb.sidecar_entry_present
downgrade_incompatibility_reason = _cb.downgrade_incompatibility_reason
_clean_downgraded_covers = _cb.clean_downgraded_covers


def prepare_invariant_payload(
    inv_id: str, ans: Mapping[str, Any], pctx: InvariantPrepContext
) -> tuple[str, list[_d.Row], list[_d.Row], _d.Row, bool]:
    disp = _d.sval(ans, "disposition", pctx.default_disp)
    entries = [_norm_keep(e, inv_id, pctx.provenance) for e in _d.as_maps(ans.get("entries"))]
    records = _d.as_maps(ans.get("records"))
    hrow = dict(_d.as_map(ans.get("history_row")) or {"subject": inv_id, "disposition": disp})
    down = False
    req_ids = _required_cover_id_list(pctx.required_cover_ids)
    dq, rq = _d.sval(ans, "diff_quote"), _d.sval(ans, "record_quote")
    if disp in ("changed", "extended") and not _grounded(dq, rq, pctx.diffs, pctx.corpus):
        guard = DowngradeGuard(
            pctx.entry_set_change_ids, pctx.reanchored_cover_ids, pctx.memory_root, pctx.code_root
        )
        if incompat := downgrade_incompatibility_reason(ans, req_ids, guard):
            _cfg.abort(_cfg.StopReason.GATE_FAILED, f"stage2_knowledge: {inv_id}: {incompat}")
        disp = "moved" if req_ids else "no_impact"
        entries, records, down = [], [], True
    hrow.update(subject=inv_id, disposition=disp)
    normalize_invariant_effect(hrow, disp)
    if disp in ("moved", "no_impact") and (
        isinstance(hrow.get("covers"), list) or (down and req_ids)
    ):
        hrow["covers"] = _clean_downgraded_covers(
            hrow.get("covers"), required_ids=req_ids if down else (), disp=disp
        )
    return disp, entries, records, hrow, down


def _check_quotes_or_downgrade(
    bag: _dtos.ProblemBag,
    ans: Mapping[str, Any],
    evidence: tuple[str, Mapping[str, str], Sequence[str]],
    *,
    check_quotes: bool,
    downgrade_guard: DowngradeGuard | None,
) -> None:
    corpus, diffs, req_cov = evidence
    disp = _d.sval(ans, "disposition")
    dq, rq = _d.sval(ans, "diff_quote"), _d.sval(ans, "record_quote")
    if disp not in ("changed", "extended") or _grounded(dq, rq, diffs, corpus):
        return
    if check_quotes:
        bag.add("ungrounded_quotes", f"{disp!r} needs verbatim quotes", "diff_quote")
        return
    if incompat := downgrade_incompatibility_reason(
        ans, _required_cover_id_list(req_cov), downgrade_guard
    ):
        bag.add("incompatible_quote_downgrade", incompat, "disposition")


def validate_invariant_reply(
    ans: Mapping[str, Any],
    evidence: (
        tuple[str, Mapping[str, str], Sequence[str]]
        | tuple[str, Mapping[str, str], Sequence[str], DowngradeGuard]
    ),
    *,
    check_quotes: bool,
    owned_entry_ids: frozenset[str] = frozenset(),
    existing_handoff_handles: frozenset[str] = frozenset(),
) -> str | None:
    corpus, diffs, req_cov = evidence[0], evidence[1], evidence[2]
    downgrade_guard = evidence[3] if len(evidence) == 4 else None
    subj, disp = _d.sval(ans, "id"), _d.sval(ans, "disposition")
    bag = _dtos.ProblemBag(subj, "history")
    if disp not in VALID_INVARIANT_DISPOSITIONS:
        bag.add("invalid_disposition", f"bad disposition {disp!r}", "disposition")
    _check_map_lists(bag, ans, ("entries", "records"))
    entries, records = _d.as_maps(ans.get("entries")), _d.as_maps(ans.get("records"))
    hrow = ans.get("history_row") if isinstance(ans.get("history_row"), Mapping) else None
    _check_quotes_or_downgrade(
        bag,
        ans,
        (corpus, diffs, req_cov),
        check_quotes=check_quotes,
        downgrade_guard=downgrade_guard,
    )
    if hrow is None:
        bag.add("missing_history_row", "history_row required")
    else:
        rdisp = _d.sval(hrow, "disposition", disp)
        if rdisp == "changed" and _d.sval(hrow, "effect") not in _EFFECT_SET:
            bag.add("missing_effect", "changed requires effect", "effect")
        bag.extend(_dtos.validate_because_problems(hrow, subject=subj))
        if (covs := hrow.get("covers")) is not None:
            ho = _dtos.owned_handoff_handles_for_subject(subj, entries, require_sidecar=True)
            ho |= existing_handoff_handles
            kw = {"owned_entry_ids": owned_entry_ids, "owned_handoff_handles": ho}
            bag.extend(_dtos.validate_covers_ownership(covs, subject=subj, **kw, disposition=rdisp))
    for i, e in enumerate(entries):
        bag.extend(
            _dtos.validate_entry_problems(
                e, subject=subj, new_rule=not e.get("invariant_id"), index=i
            )
        )
    _dr.check_forbidden_record_removes(bag, records)
    for i, r in enumerate(records):
        if "title" in (f := _d.as_map(r.get("fields"))) and (
            tp := _dtos.validate_title_problem(
                f, new_rule=False, section="records", index=i, target_id=subj
            )
        ):
            bag.items.append(tp)
    ex = _cl.has_retained_handoff_entry(existing_handoff_handles, ans, bag=bag)
    _cl.check_non_changed_invariant_edits(
        bag, disp, (entries, records), corpus=corpus, has_existing_entry=ex
    )
    _cl.check_required_covers(bag, hrow, req_cov)
    if hrow is not None and not bag.items:
        norm = _cl.normalize_history_row_for_handoff(
            {**dict(hrow), "subject": subj, "disposition": disp}
        )
        normalize_invariant_effect(norm, disp)
        bag.extend(_dtos.validate_handoff_payload_problems(entries, records, [norm]))
    return bag.format()


def _emit2a(
    inp: Stage2Inputs,
    alloc: _dtos.LocalHandleAllocator,
    scope: str,
    batch: _d.EmittedBatch,
    call: _batch.CallRecord,
) -> tuple[list[_d.Row], list[_d.Row], list[_d.Row]]:
    be, br, bh, _ = alloc.bind_item_handles(scope, batch.entries, batch.records, batch.history_rows)
    mem = inp.cfg.memory_root
    san_r = [_cl.sanitize_record_for_store(r, mem, default_kind="invariant") for r in br]
    san_h = [_cl.normalize_history_row_for_handoff(h) for h in bh]
    orig = _d.CallOrigin(call.call_id, call.phase, call.prompt_sha256, call.reasoning_text)
    nb = _d.EmittedBatch(be, san_r, san_h, batch.allow_disposition_change)
    return _d.register_emitted(
        inp.draft, inp.provenance, nb, orig, merge_same_pass=scope.startswith("sf:")
    )


def exec_stage2_batch(
    inp: Stage2Inputs,
    kind: str,
    items: list[_d.Row],
    pctx: _pr.StagePromptContext,
    validators: tuple[Callable[[Mapping[str, Any], Mapping[str, Any]], str | None], ...],
) -> list[tuple[_d.Row, _d.Row, _batch.CallRecord]]:
    if not items:
        return []
    is_2b = kind in ("families", "dependents", "generic")
    ph = f"stage2b_{kind}" if is_2b else f"stage2a_{kind}"
    bfn = _pr.build_stage2b_prompt if is_2b else _pr.build_stage2a_knowledge_prompt
    reask = validators[1] if len(validators) > 1 else None
    sh, tok = bool(inp.stage0.shared_prefix), _S2_TOK[kind]
    pctx_sh = (
        replace(pctx, verified_tests={}) if sh and inp.stage0.shared_has_verified_tests else pctx
    )
    bcfg = _batch.BatchExecutionConfig(
        ph,
        lambda b: bfn(kind, _cl.strip_stage2_internal(b, restore_diffs=False), pctx_sh),
        tok,
        validators[0],
        sh,
        build_prompt_without_shared=lambda b: bfn(
            kind, _cl.strip_stage2_internal(b, restore_diffs=True), pctx
        ),
        accept_reask_validator=reask,
        brief_chars=_cb.brief_chars_for_prompt(kind, pctx_sh),
    )
    return list(_batch.execute_batched_items(inp.client, items, bcfg))


def _invariant_source_rows(
    bundle: Mapping[str, Any],
) -> list[tuple[str, Any, list[_d.Row], Mapping[str, Any], list[_d.Row]]]:
    rows: list[tuple[str, Any, list[_d.Row], Mapping[str, Any], list[_d.Row]]] = []
    for li in _d.as_maps(bundle.get("linkedItems")):
        if not li.get("satisfiedBy"):
            k = li.get("worklistItemKind") or "touched_invariant"
            es, hs = _d.as_maps(li.get("anchors")), _d.as_maps(li.get("hunks"))
            rows.append((_d.sval(li, "invariantId"), k, es, li, hs))
    for wl in _d.as_maps(_d.as_map(bundle.get("obligations")).get("worklistItems")):
        if wl.get("kind") in ("touched_invariant", "stale_invariant") and not wl.get("satisfiedBy"):
            f = _d.as_map(wl.get("facts"))
            es = _d.as_maps(f.get("entries") or f.get("covers"))
            rows.append((_d.sval(wl, "subject"), wl.get("kind"), es, f, []))
    return rows


def _collect_invariant_rows(
    inp: Stage2Inputs, res: Stage2Result
) -> tuple[dict[str, _d.Row], dict[str, frozenset[str]]]:
    s0 = inp.stage0
    cat = {
        k: c
        for c in _d.catalog_items(inp.bundle.get("invariantCatalog"))
        if (k := _d.sval(c, "id"))
    }
    raw_by_id, owned_by_inv = dict[str, _d.Row](), dict[str, frozenset[str]]()
    merged_rows = _cb.merge_invariant_source_rows(
        _invariant_source_rows(inp.bundle), _cl.required_cover_ids
    )
    for m in merged_rows:
        iid, owned, ps = m.iid, m.owned, m.paths
        owned_by_inv[iid] = owned
        if ps:
            res.linked_paths_by_inv[iid] = sorted(ps)
        diffs = _bg.resolve_invariant_hunk_diffs(iid, m.hunks, ps, s0.file_diffs, bundle=inp.bundle)
        sh = {
            p: ("(see LEAF SHARED CONTEXT)" if p in s0.shared_diff_files else t)
            for p, t in diffs.items()
        }
        base_doc, brief_doc = res.stored_base_by_id.get(iid) or {}, cat.get(iid) or {}
        cfacts = _cl.compact_invariant_facts(
            m.facts, s0.shared_diff_files, full_diff_paths=frozenset(diffs), bundle=inp.bundle
        )
        rec: _d.Row = {"id": iid, "kind": m.kind, "brief": {} if base_doc else brief_doc}
        rec |= {"base": base_doc, "facts": cfacts, "_raw_brief": brief_doc}
        res.owned_entry_ids_by_inv[iid] = sorted(owned)
        if m.required_cover_ids:
            res.required_cover_ids_by_inv[iid] = m.required_cover_ids
        set_chg, reanch = _classify_fact_cover_changes(m.facts)
        rec |= {
            "owned_entry_ids": sorted(owned),
            "required_cover_ids": m.required_cover_ids,
            "_entry_set_change_ids": set_chg,
            "_reanchored_cover_ids": reanch,
        }
        raw_by_id[iid] = rec | {"diffs": sh, "_raw_diffs": diffs}
    return raw_by_id, owned_by_inv


def _run_invariants(
    inp: Stage2Inputs,
    res: Stage2Result,
    pctx: _pr.StagePromptContext,
    alloc: _dtos.LocalHandleAllocator,
) -> None:
    prov = inp.provenance
    raw_by_id, owned_by_inv = _collect_invariant_rows(inp, res)
    items = list(raw_by_id.values())

    def _val(it: Mapping[str, Any], ans: Mapping[str, Any], cq: bool) -> str | None:
        r = raw_by_id[str(it["id"])]
        guard = DowngradeGuard(
            r["_entry_set_change_ids"],
            r["_reanchored_cover_ids"],
            inp.cfg.memory_root,
            inp.cfg.code_root,
        )
        ev = (
            quote_corpus(r["_raw_brief"], r["base"]),
            r["_raw_diffs"],
            r["required_cover_ids"],
            guard,
        )
        return validate_invariant_reply(
            ans, ev, check_quotes=cq, owned_entry_ids=owned_by_inv[str(it["id"])]
        )

    vals = (lambda it, a: _val(it, a, True), lambda it, a: _val(it, a, False))
    for item, ans, call in exec_stage2_batch(inp, "invariants", items, pctx, vals):
        iid, r = str(item["id"]), raw_by_id[str(item["id"])]
        orig_d, corp = (
            _d.sval(ans, "disposition", "moved"),
            quote_corpus(r["_raw_brief"], r["base"]),
        )
        prep = InvariantPrepContext(
            "moved",
            r["_raw_diffs"],
            corp,
            bool(r["owned_entry_ids"]),
            prov,
            r["required_cover_ids"],
            entry_set_change_ids=r["_entry_set_change_ids"],
            reanchored_cover_ids=r["_reanchored_cover_ids"],
            memory_root=inp.cfg.memory_root,
            code_root=inp.cfg.code_root,
        )
        disp, ents, recs, hrow, down = prepare_invariant_payload(iid, ans, prep)
        if down:
            res.quote_downgrades.append({"subject": iid, "from": orig_d, "to": disp})
            inp.client.telemetry.quote_downgrades += 1
        _emit2a(inp, alloc, f"inv:{iid}", _d.EmittedBatch(ents, recs, [hrow]), call)
        res.invariant_outcomes[iid] = {"disposition": disp, "call_id": call.call_id}


def _run_same_file(
    inp: Stage2Inputs,
    res: Stage2Result,
    pctx: _pr.StagePromptContext,
    alloc: _dtos.LocalHandleAllocator,
    same_by_file: Mapping[str, list[_d.Row]],
) -> None:
    s0 = inp.stage0
    args = (same_by_file, s0.file_diffs, s0.shared_diff_files)
    sf, owned_map = _cl.build_same_file_items(
        *args, res.invariant_outcomes, res.linked_paths_by_inv
    )

    for key, ids in owned_map.items():
        if ids and "::" in key:
            iid = key.partition("::")[2]
            res.owned_entry_ids_by_inv[iid] = sorted(
                set(res.owned_entry_ids_by_inv.get(iid, ())) | set(ids)
            )

    def _val(it: Mapping[str, Any], ans: Mapping[str, Any], cq: bool) -> str | None:
        verdict = _d.sval(ans, "verdict", "not_affected")
        if verdict == "not_affected":
            return None
        if verdict not in ("changed", "extended"):
            return f"[invalid_verdict] verdict must be not_affected, changed, or extended (got {verdict!r})"
        base = res.stored_base_by_id.get(str(it["invariant_id"]))
        raw_d = str(it.get("_raw_diff") or it.get("diff") or "")
        ev = (quote_corpus(it["brief"], base), {str(it["path"]): raw_d}, [])
        pay = {**dict(ans), "id": it["invariant_id"], "disposition": verdict}
        iid = str(it["invariant_id"])
        unioned = frozenset(res.owned_entry_ids_by_inv.get(iid, ())) | owned_map.get(
            str(it["id"]), frozenset()
        )
        return validate_invariant_reply(pay, ev, check_quotes=cq, owned_entry_ids=unioned)

    vals = (lambda it, a: _val(it, a, True), lambda it, a: _val(it, a, False))
    for item, ans, call in exec_stage2_batch(inp, "same_file", sf, pctx, vals):
        if (verdict := _d.sval(ans, "verdict", "not_affected")) not in ("changed", "extended"):
            continue
        iid, raw_d = str(item["invariant_id"]), str(item.get("_raw_diff") or item.get("diff") or "")
        corp = quote_corpus(item["brief"], res.stored_base_by_id.get(iid))
        dq, rq = _d.sval(ans, "diff_quote"), _d.sval(ans, "record_quote")
        if not _grounded(dq, rq, {str(item["path"]): raw_d}, corp):
            inp.client.telemetry.quote_downgrades += 1
            res.quote_downgrades.append({"subject": iid, "from": verdict, "to": "not_affected"})
            al = {"kind": "downgrade_same_file_ungrounded", "subject": iid}
            inp.provenance.deterministic_alignments.append(al)
            continue
        res.same_file_flagged.add(iid)
        ents = [_norm_keep(e, iid, inp.provenance) for e in _d.as_maps(ans.get("entries"))]
        hrow = {**dict(_d.as_map(ans.get("history_row"))), "subject": iid, "disposition": verdict}
        normalize_invariant_effect(hrow, verdict)
        recs = _d.as_maps(ans.get("records"))
        be, _, _ = _emit2a(
            inp, alloc, f"sf:{item['id']}", _d.EmittedBatch(ents, recs, [hrow]), call
        )
        res.same_file_entry_ids.update(k for e in be if (k := _d.sval(e, "id")))
        prev_d = _d.sval(res.invariant_outcomes.get(iid) or {}, "disposition")
        if not prev_d or _d.verdict_strength(verdict) > _d.verdict_strength(prev_d):
            res.invariant_outcomes[iid] = {"disposition": verdict, "call_id": call.call_id}


def _run_unexplained(
    inp: Stage2Inputs,
    res: Stage2Result,
    pctx: _pr.StagePromptContext,
    alloc: _dtos.LocalHandleAllocator,
) -> None:
    s0, prov = inp.stage0, inp.provenance
    if not (raw_items := _collect_unexplained_items(inp)):
        return
    group_map = {str(it["id"]): list(it["_group_row_subjects"]) for it in raw_items}
    items = [{k: v for k, v in it.items() if k != "_group_row_subjects"} for it in raw_items]
    cat = _d.catalog_items(inp.bundle.get("invariantCatalog"))
    flagged = sorted(set(res.invariant_outcomes) | res.same_file_flagged)
    briefs = _cb.build_invariant_candidate_briefs(
        cat, res.stored_base_by_id, touched_files=s0.changed_files, flagged_ids=flagged
    )
    _cb.record_brief_telemetry(res, briefs, kind="invariants", event_sink=inp.cfg.event_sink)
    known = frozenset(k for c in cat if (k := _d.sval(c, "id"))) | frozenset(res.stored_base_by_id)
    uctx = replace(pctx, invariant_briefs=briefs)
    by_id = {k: b for b in briefs if (k := _d.sval(b, "id"))}
    vals = (lambda it, a: _validate_unexplained(it, a, known),)
    for item, ans, call in exec_stage2_batch(inp, "unexplained", items, uctx, vals):
        subj, dec = str(item["id"]), _d.sval(ans, "decision", "no_invariant")
        if dec not in _allowed_unexplained_decisions(item):
            dec = _unexp.NO_INVARIANT
        if dec == "attach":
            ents = [_norm_keep(e, subj, prov) for e in _d.as_maps(ans.get("entries"))]
            if _attach_entries_grounded(ents, item, ans, by_id, res.stored_base_by_id):
                raw_h = _d.as_maps(ans.get("history_rows"))
                hrows = [h for h in raw_h if _d.sval(h, "subject") != subj]
                if len(hrows) < len(raw_h):
                    prov.deterministic_alignments.append(
                        {"kind": "drop_stray_attach_hunk_row", "subject": subj}
                    )
                _emit2a(inp, alloc, f"unexp:{subj}", _d.EmittedBatch(ents, [], hrows), call)
                continue
            inp.client.telemetry.unexplained_attach_downgrades += 1
            inp.client.telemetry.quote_downgrades += 1
            res.quote_downgrades.append({"subject": subj, "from": "attach", "to": "no_invariant"})
            prov.deterministic_alignments.append(
                {"kind": "downgrade_ungrounded_attach", "subject": subj}
            )
        elif dec == "author":
            _emit2a(
                inp, alloc, f"unexp:{subj}", _d.EmittedBatch(_d.as_maps(ans.get("entries"))), call
            )
            continue
        rsn = _d.sval(ans, "reason", "local change")
        rows = [
            {"subject": rsubj, "disposition": "no_invariant", "reason": rsn}
            for rsubj in group_map.get(subj, [subj])
        ]
        _emit2a(inp, alloc, f"unexp:{subj}", _d.EmittedBatch(history_rows=rows), call)


def run_stage2(inputs: Stage2Inputs) -> Stage2Result:
    res, s0 = Stage2Result(), inputs.stage0
    same_by_file, res.stored_base_by_id = load_same_file_live_invariants(
        inputs.cfg.memory_root, s0.changed_files
    )
    roots = merge_strip_roots(inputs.client, inputs.cfg)
    pctx = _pr.StagePromptContext(s0.leaf_id, s0.task_doc_rel_str, roots, s0.verified_test_nodeids)
    alloc = inputs.allocator or _dtos.LocalHandleAllocator.from_draft(inputs.draft, run_tag="s2a")
    _run_invariants(inputs, res, pctx, alloc)
    _run_same_file(inputs, res, pctx, alloc, same_by_file)
    _run_unexplained(inputs, res, pctx, alloc)
    run_stage2b(inputs, res, pctx, exec_stage2_batch, alloc)
    return res
