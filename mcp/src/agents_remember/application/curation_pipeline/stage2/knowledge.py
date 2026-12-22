"""Stage 2A: typed invariant, same-file, and unexplained-hunk triage (0 regexes, 0 writes)."""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from agents_remember.models.knowledge.effect import ADMITTED_EFFECT_LABELS
from agents_remember.models.knowledge_files import unexplained as _unexp

from .. import batching as _batch
from .. import draft as _d
from .. import prompts as _pr
from ..config import PipelineConfig, merge_strip_roots
from ..stage0.prep import Stage0State, is_test_file
from . import candidate_briefs as _cb
from . import closure as _cl
from . import dtos as _dtos
from .relations import run_stage2b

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


def normalize_invariant_effect(row: _d.Row, disp: str) -> None:
    if disp == "deleted":
        row["effect"] = "retire"
    elif disp != "changed":
        row.pop("effect", None)


def quote_corpus(brief: Mapping[str, Any] | None, base: Mapping[str, Any] | None) -> str:
    parts: list[str] = []
    for src in (_d.as_map(brief), _d.as_map(base)):
        parts.extend(v for k in ("title", "statement", "applicability") if (v := _d.sval(src, k)))
        for lk in ("conditions", "exclusions"):
            parts.extend(v for x in (src.get(lk) or ()) if (v := str(x).strip()))
        for p in _d.as_maps(src.get("proofs")):
            parts.extend(v for pk in ("test", "facet") if (v := _d.sval(p, pk)))
    return "\n".join(parts)


def _norm_keep(entry: _d.Row, subj: str, prov: _d.ProvenanceLedger | None = None) -> _d.Row:
    out = copy.deepcopy(entry)
    if "statement" not in out and "keep" not in out and out.get("invariant_id"):
        out["keep"] = ["statement"]
        if prov is not None:
            al = {"kind": "inject_keep_statement", "subject": subj, "entry": out.get("id")}
            prov.deterministic_alignments.append(al)
    return out


def _grounded(dq: str, rq: str, diffs: Mapping[str, str], corpus: str) -> bool:
    dq, rq = dq.strip(), rq.strip()
    if len(dq) < 6 or len(rq) < 6:
        return False
    in_d = any(_batch.validate_quote_grounding(dq, t, is_diff=True) for t in diffs.values() if t)
    return in_d and _batch.validate_quote_grounding(rq, corpus, is_diff=False)


def prepare_invariant_payload(
    inv_id: str, ans: Mapping[str, Any], pctx: InvariantPrepContext
) -> tuple[str, list[_d.Row], list[_d.Row], _d.Row, bool]:
    disp = _d.sval(ans, "disposition", pctx.default_disp)
    entries = [_norm_keep(e, inv_id, pctx.provenance) for e in _d.as_maps(ans.get("entries"))]
    records = _d.as_maps(ans.get("records"))
    hrow = dict(_d.as_map(ans.get("history_row")) or {"subject": inv_id, "disposition": disp})
    down = False
    dq, rq = _d.sval(ans, "diff_quote"), _d.sval(ans, "record_quote")
    if disp in ("changed", "extended") and not _grounded(dq, rq, pctx.diffs, pctx.corpus):
        disp = "moved" if pctx.has_owned else "no_impact"
        entries, records, down = [], [], True
    hrow.update(subject=inv_id, disposition=disp)
    normalize_invariant_effect(hrow, disp)
    if disp in ("moved", "no_impact") and isinstance(covs := hrow.get("covers"), list):
        hrow["covers"] = [c for c in covs if not (isinstance(c, Mapping) and "handoff" in c)]
    return disp, entries, records, hrow, down


def _check_map_lists(bag: _dtos.ProblemBag, ans: Mapping[str, Any], names: Sequence[str]) -> None:
    for name in names:
        raw = ans.get(name)
        if raw is not None and (
            not isinstance(raw, list) or any(not isinstance(x, Mapping) for x in raw)
        ):
            sec = (
                "records" if name == "records" else ("entries" if name == "entries" else "history")
            )
            bag.add(f"invalid_{name}_shape", f"{name} must be a list of objects", name, sec=sec)


def validate_invariant_reply(
    ans: Mapping[str, Any],
    evidence: tuple[str, Mapping[str, str], Sequence[str]],
    *,
    check_quotes: bool,
    owned_entry_ids: frozenset[str] = frozenset(),
    existing_handoff_handles: frozenset[str] = frozenset(),
) -> str | None:
    corpus, diffs, req_cov = evidence
    subj, disp = _d.sval(ans, "id"), _d.sval(ans, "disposition")
    bag = _dtos.ProblemBag(subj, "history")
    if disp not in VALID_INVARIANT_DISPOSITIONS:
        bag.add("invalid_disposition", f"bad disposition {disp!r}", "disposition")
    _check_map_lists(bag, ans, ("entries", "records"))
    entries, records = _d.as_maps(ans.get("entries")), _d.as_maps(ans.get("records"))
    hrow = ans.get("history_row") if isinstance(ans.get("history_row"), Mapping) else None
    dq, rq = _d.sval(ans, "diff_quote"), _d.sval(ans, "record_quote")
    if check_quotes and disp in ("changed", "extended") and not _grounded(dq, rq, diffs, corpus):
        bag.add("ungrounded_quotes", f"{disp!r} needs verbatim quotes", "diff_quote")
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
    for i, r in enumerate(records):
        f = _d.as_map(r.get("fields"))
        if "title" in f and (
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


def _check_unexp_entry(
    bag: _dtos.ProblemBag, dec: str, e: _d.Row, i: int, known: frozenset[str]
) -> None:
    inv_id = _d.sval(e, "invariant_id")
    if dec == "attach":
        if not inv_id or (known and inv_id not in known):
            bag.add("unknown_attach_invariant", "unknown attach invariant_id", "invariant_id", i)
        ne = _norm_keep(e, bag.target)
        bag.extend(_dtos.validate_entry_problems(ne, subject=bag.target, new_rule=False, index=i))
        return
    if inv_id:
        bag.add("author_forbids_invariant_id", "author omits invariant_id", "invariant_id", i)
    if not isinstance(e.get("admission"), Mapping):
        bag.add("missing_admission", "author requires admission", "admission", i)
    bag.extend(_dtos.validate_entry_problems(e, subject=bag.target, new_rule=True, index=i))


def _validate_unexplained(
    item: Mapping[str, Any], ans: Mapping[str, Any], known: frozenset[str]
) -> str | None:
    subj, dec = _d.sval(item, "id"), _d.sval(ans, "decision")
    bag = _dtos.ProblemBag(subj, "entries")
    if dec not in ("no_invariant", "attach", "author"):
        bag.add("invalid_decision", f"bad decision {dec!r}", sec="history")
        return bag.format()
    _check_map_lists(bag, ans, ("entries", "records", "history_rows"))
    entries, records, hrows = (
        _d.as_maps(ans.get("entries")),
        _d.as_maps(ans.get("records")),
        _d.as_maps(ans.get("history_rows")),
    )
    if dec == "no_invariant":
        if entries or records:
            bag.add("stray_payload_on_no_invariant", "no_invariant forbids entries/records")
        elif not bag.items:
            row = {
                "subject": subj,
                "disposition": "no_invariant",
                "reason": _d.sval(ans, "reason", "local change"),
            }
            bag.extend(_dtos.validate_handoff_payload_problems([], [], [row]))
        return bag.format()
    if dec == "author" and (
        not entries or records or any(_d.sval(h, "subject") == subj for h in hrows)
    ):
        bag.add("invalid_author_shape", "author requires entries[] only")
    if dec == "attach" and not entries:
        bag.add("missing_attach_entry", "attach requires an entry")
    for i, e in enumerate(entries):
        _check_unexp_entry(bag, dec, e, i, known)
    if not bag.items:
        norm_e = [_norm_keep(e, subj) if dec == "attach" else e for e in entries]
        norm_h = [
            _cl.normalize_history_row_for_handoff(h) for h in hrows if _d.sval(h, "subject") != subj
        ]
        bag.extend(_dtos.validate_handoff_payload_problems(norm_e, records, norm_h))
    return bag.format()


def _is_retired(doc: Mapping[str, Any]) -> bool:
    return _d.sval(doc, "state").lower() == "retired" or _d.sval(doc, "status").lower() == "retired"


def load_same_file_live_invariants(
    memory_root: Path, changed_paths: Sequence[str]
) -> tuple[dict[str, list[_d.Row]], dict[str, _d.Row]]:
    inv_dir, by_id = memory_root / "knowledge" / "invariants", dict[str, _d.Row]()
    for p in sorted(inv_dir.glob("INV-*.json")) if inv_dir.is_dir() else ():
        doc = _d.read_json_dict(p)
        if not _is_retired(doc) and (iid := _d.sval(doc, "id")):
            by_id[iid] = doc
    per_file: dict[str, list[_d.Row]] = {}
    keys = ("id", "title", "statement", "conditions", "exclusions")
    for src in sorted(set(changed_paths)):
        if is_test_file(src):
            continue
        locs: dict[str, list[Any]] = {}
        entry_ids: dict[str, list[str]] = {}
        sc = _d.read_json_dict(memory_root / "onboarding" / f"{src}.json")
        for rel in _d.as_maps(sc.get("realizes")):
            if (iid := _d.sval(rel, "invariant")) in by_id:
                loc = _d.as_map(rel.get("anchor")).get("locator") or rel.get("locator")
                locs.setdefault(iid, []).append(loc)
                if rid := _d.sval(rel, "id"):
                    entry_ids.setdefault(iid, []).append(rid)
        if locs:
            per_file[src] = [
                {
                    **{k: by_id[i].get(k, "") for k in keys},
                    "realized_locators_in_file": locs[i],
                    "owned_entry_ids": sorted(set(entry_ids.get(i, ()))),
                }
                for i in sorted(locs)
            ]
    return per_file, by_id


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
    for iid, kind, ents, facts, hunks in _invariant_source_rows(inp.bundle):
        if not iid or iid in raw_by_id:
            continue
        owned = frozenset(k for e in ents if (k := _d.sval(e, "id") or _d.sval(e, "entryId")))
        owned_by_inv[iid] = owned
        ps = {p for e in ents if (p := _d.sval(e, "path"))} | {
            p for h in hunks if (p := _d.sval(h, "path"))
        }
        if ps:
            res.linked_paths_by_inv[iid] = sorted(ps)
        diffs = {p: s0.file_diffs[p] for p in sorted(ps) if p in s0.file_diffs}
        for h in hunks:
            if (p := _d.sval(h, "path")) and p not in diffs and (dt := _d.sval(h, "diffText")):
                diffs[p] = dt
        sh = {
            p: ("(see LEAF SHARED CONTEXT)" if p in s0.shared_diff_files else t)
            for p, t in diffs.items()
        }
        base_doc, brief_doc = res.stored_base_by_id.get(iid) or {}, cat.get(iid) or {}
        cfacts = _cl.compact_invariant_facts(facts, s0.shared_diff_files)
        rec: _d.Row = {"id": iid, "kind": kind, "brief": {} if base_doc else brief_doc}
        rec |= {"base": base_doc, "facts": cfacts, "_raw_brief": brief_doc}
        req_c = _cl.required_cover_ids(kind, ents)
        rec |= {"owned_entry_ids": sorted(owned), "required_cover_ids": req_c}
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
        ev = (quote_corpus(r["_raw_brief"], r["base"]), r["_raw_diffs"], r["required_cover_ids"])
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
            "moved", r["_raw_diffs"], corp, bool(r["owned_entry_ids"]), prov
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
        return validate_invariant_reply(
            pay, ev, check_quotes=cq, owned_entry_ids=owned_map.get(str(it["id"]), frozenset())
        )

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
        res.invariant_outcomes[iid] = {"disposition": verdict, "call_id": call.call_id}


def _canonical_unexp_row_subject(raw: Mapping[str, Any]) -> str:
    if rs := _d.sval(raw, "rowSubject") or _d.sval(_d.as_map(raw.get("facts")), "row"):
        return rs
    if computed := _unexp.row_subject(raw):
        return computed
    subj = _d.sval(raw, "subject")
    if subj and _unexp.parse_hunk_subject(subj) is not None:
        return f"hunk:{_unexp.hunk_item_id(subj)}"
    return subj


def _admits_no_invariant(raw: Mapping[str, Any]) -> bool:
    if raw.get("satisfiedBy"):
        return False
    cov = _d.sval(raw, "coverageState") or _d.sval(
        _d.as_map(_d.as_map(raw.get("facts")).get("coverage")), "state"
    )
    if cov == "uncovered":
        return False
    admits = raw.get("admits") or _d.as_map(raw.get("facts")).get("admits") or ()
    return not admits or _unexp.NO_INVARIANT in admits


def _collect_unexplained_items(inp: Stage2Inputs) -> list[_d.Row]:
    s0, items = inp.stage0, list[_d.Row]()
    by_gid: dict[str, _d.Row] = {}
    seen_rows: set[str] = set()
    raw_src: list[tuple[Mapping[str, Any], Any, str, str, str]] = []
    for u in _d.as_maps(inp.bundle.get("unexplainedHunks")):
        if _admits_no_invariant(u) and (rsubj := _canonical_unexp_row_subject(u)):
            k = u.get("worklistItemKind") or "unexplained_hunk"
            gid = _d.sval(u, "identicalGroupId", rsubj)
            raw_src.append((u, k, _d.sval(u, "path"), gid, _d.sval(u, "diffText")))
    for wl in _d.as_maps(_d.as_map(inp.bundle.get("obligations")).get("worklistItems")):
        if wl.get("kind") in ("unexplained_hunk", "unexplained_file") and _admits_no_invariant(wl):
            f = _d.as_map(wl.get("facts"))
            if rsubj := _canonical_unexp_row_subject(wl):
                gid = _d.sval(f, "identicalGroupId", rsubj)
                raw_src.append((wl, wl.get("kind"), _d.sval(f, "path"), gid, ""))
    for rec, kind, path, gid, diff_txt in raw_src:
        rsubj = _canonical_unexp_row_subject(rec)
        if not rsubj or rsubj in seen_rows:
            continue
        seen_rows.add(rsubj)
        if gid in by_gid:
            by_gid[gid].setdefault("_group_row_subjects", []).append(rsubj)
            continue
        facts = dict(_d.as_map(rec.get("facts")) or rec)
        raw_d = diff_txt or s0.file_diffs.get(path, "")
        sh_d = (
            "(see LEAF SHARED CONTEXT)" if not diff_txt and path in s0.shared_diff_files else raw_d
        )
        it: _d.Row = {"id": rsubj, "kind": kind, "path": path, "facts": facts, "diff": sh_d}
        it |= {"_raw_diff": raw_d, "_group_row_subjects": [rsubj]}
        by_gid[gid] = it
        items.append(it)
    return items


def _attach_entries_grounded(
    ents: Sequence[_d.Row],
    item: Mapping[str, Any],
    ans: Mapping[str, Any],
    by_id: Mapping[str, Mapping[str, Any]],
    stored_base: Mapping[str, Mapping[str, Any]],
) -> bool:
    if not ents:
        return False
    dq, rq = _d.sval(ans, "diff_quote"), _d.sval(ans, "record_quote")
    hunk_path = _d.sval(item, "path")
    hunk_diff = {hunk_path or "hunk": str(item.get("_raw_diff") or item.get("diff") or "")}
    seen_invs: set[str] = set()
    for e in ents:
        tinv = _d.sval(e, "invariant_id")
        if not tinv:
            return False
        if hunk_path and (tgts := _d.as_maps(e.get("target"))):
            want = hunk_path.lstrip("/")
            if any(_d.sval(t, "path").lstrip("/") != want for t in tgts):
                return False
        if tinv not in seen_invs:
            seen_invs.add(tinv)
            corp = quote_corpus(by_id.get(tinv), stored_base.get(tinv))
            e_dq = _d.sval(e, "diff_quote") or dq
            e_rq = _d.sval(e, "record_quote") or rq
            if not _grounded(e_dq, e_rq, hunk_diff, corp):
                return False
    return True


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
