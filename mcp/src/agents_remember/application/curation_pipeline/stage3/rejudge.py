"""Stage 3 shared context, packed batch helper, scoped rejudgment, and withdrawal (0 regexes)."""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from agents_remember.application.curation_pipeline.backends.token_gate import count_tokens
from agents_remember.memory_quality.converted_cards import is_overview
from agents_remember.memory_quality.knowledge_validator.family_routes import route_covers

from .. import batching as _b
from .. import config as _cfg
from .. import draft as _d
from ..ar_bridge import InProcessARBridge
from ..prompts import StagePromptContext, build_stage2a_knowledge_prompt, compact_json
from ..stage0.prep import Stage0State
from ..stage1.cards import Stage1Result
from ..stage2 import closure as _cl
from ..stage2 import knowledge as _s2k
from ..stage2.dtos import LocalHandleAllocator, owned_handoff_handles_for_subject

_MAX_REJUDGMENTS: Final[int] = 8


@dataclass
class Stage3Result:
    dry_run: _d.Row = field(default_factory=dict)
    commit: _d.Row = field(default_factory=dict)
    mqc: _d.Row = field(default_factory=dict)
    kic: _d.Row = field(default_factory=dict)
    coherence_prepare: _d.Row = field(default_factory=dict)
    coherence_publish: _d.Row = field(default_factory=dict)
    coherence_validate: _d.Row = field(default_factory=dict)
    writer_repair_rounds: int = 0
    mqc_repair_rounds: int = 0
    coherence_candidates: int = 0
    coherence_judgments: int = 0
    allocator_state: _d.Row = field(default_factory=dict)


@dataclass
class Stage3Inputs:
    cfg: _cfg.PipelineConfig
    stage0: Stage0State
    stage1: Stage1Result
    stage2: _s2k.Stage2Result
    bridge: InProcessARBridge
    client: _b.BatchModelClient
    draft: _d.HandoffDraft
    provenance: _d.ProvenanceLedger
    result: Stage3Result = field(default_factory=Stage3Result)
    prior_logged_call_ids: frozenset[str] = frozenset()
    allocator: LocalHandleAllocator | None = None

    def __post_init__(self) -> None:
        if self.allocator is None:
            self.allocator = LocalHandleAllocator.from_draft(self.draft, run_tag="s3")

    @property
    def handle_allocator(self) -> LocalHandleAllocator:
        if self.allocator is None:
            self.allocator = LocalHandleAllocator.from_draft(self.draft, run_tag="s3")
        return self.allocator

    @property
    def strip_roots(self) -> tuple[str, ...]:
        return _cfg.merge_strip_roots(self.client, self.cfg)

    @property
    def logged_ids(self) -> set[str]:
        return set(self.prior_logged_call_ids) | {c.call_id for c in self.client.calls if c.ok}


def run_packed_batches(
    client: _b.BatchModelClient,
    items: list[_d.Row],
    cfg: tuple[str, int, str, str],
    run_batch: Callable[[list[_d.Row], str], None],
    after_batch: Callable[[], None] | None = None,
) -> None:
    shell, out_tok, phase, pfx = cfg
    overhead = (
        count_tokens(str(getattr(client, "system_prompt", "") or "")) + count_tokens(shell) + 256
    )
    cap = max(1, client.max_items_per_batch)
    spec = _b.DualBoundSpec(
        client.prompt_budget, overhead, client.default_max_tokens, out_tok, cap, phase
    )
    tel = getattr(client, "telemetry", None) or _b.BatchRunTelemetry()
    batches = _b.pack_batches(items, render_item=compact_json, spec=spec)
    for idx, batch in enumerate(batches, 1):
        lbl = f"{pfx}{idx}_of_{len(batches)}"
        _b.run_halving_batches(batch, run_batch, telemetry=tel, label_prefix=lbl)
        if after_batch is not None:
            after_batch()


def _refresh_route_index(ctx: Stage3Inputs) -> _d.Row:
    sr = _cfg.StopReason.SCHEMA_OR_REGISTRY_DRIFT
    try:
        rep = ctx.bridge.route_index_refresh(dry_run=False)
    except Exception as exc:
        _cfg.abort(sr, f"route_index_refresh raised {exc}")
    if not isinstance(rep, Mapping) or not rep.get("ok"):
        _cfg.abort(sr, f"route_index_refresh refused: {rep}")
    return dict(rep)


def _parse_legacy_where(raw: str) -> tuple[str, str, str]:
    sec, idx, tgt = "", "", ""
    if "[" in raw and "]" in raw:
        head, _, tail = raw.partition("[")
        num, _, rest = tail.partition("]")
        if head in ("entries", "records", "history") and num.isdigit():
            sec, idx = head, num
            if "(" in rest and ")" in rest:
                tgt = rest.partition("(")[2].partition(")")[0].strip()
    return sec, idx, tgt


def _prob_dedup_keys(it: Any) -> list[tuple[str, str, str, str]]:
    if not isinstance(it, Mapping):
        return [("", "", "", str(it).strip())]
    s, msg = _d.sval, _d.sval(it, "message")
    sec, idx, tgt = (
        s(it, "where_section"),
        "" if it.get("where_index") is None else str(it.get("where_index")),
        s(it, "target_id"),
    )
    if not sec and (w := s(it, "where")):
        p_sec, p_idx, p_tgt = _parse_legacy_where(w)
        sec, idx, tgt = p_sec or w, idx or p_idx, tgt or p_tgt
    keys = [(sec, idx, tgt, msg)]
    code = s(it, "code") or s(it, "rule")
    path_t = tgt or s(it, "path")
    if code and path_t:
        keys.append(("rule", code, path_t, msg))
    return keys


def _extract_reply_problems(reply: Mapping[str, Any]) -> list[Any]:
    ro_keys = {
        (_d.sval(v, "rule"), _d.sval(v, "path"))
        for v in _d.as_maps(reply.get("violations"))
        if v.get("reportOnly")
    }
    out: list[Any] = []
    seen: set[tuple[str, str, str, str]] = set()
    for vp in _d.as_maps(reply.get("validationProblems")):
        if (_d.sval(vp, "code"), _d.sval(vp, "target_id")) in ro_keys:
            continue
        ks = _prob_dedup_keys(vp)
        if not any(k in seen for k in ks):
            seen.update(ks)
            out.append(vp)
    for it in (*(reply.get("problems") or ()), *(reply.get("violations") or ())):
        if it is None or (isinstance(it, Mapping) and it.get("reportOnly")):
            continue
        ks = _prob_dedup_keys(it)
        if not any(k in seen for k in ks):
            seen.update(ks)
            out.append(it)
    return out


def _sync_aligned_moved_outcomes(ctx: Stage3Inputs, aligned: Sequence[str]) -> None:
    outs = ctx.stage2.invariant_outcomes
    for subj in aligned:
        if subj in outs:
            outs[subj] = {**outs[subj], "disposition": "no_impact"}


def commit_draft_with_align(
    ctx: Stage3Inputs,
    draft: _d.HandoffDraft,
    hp: Any,
    *,
    refresh_routes: bool = False,
    allow_moved_align: bool = True,
) -> tuple[bool, list[Any]]:
    for att in (1, 2):
        _d.write_strict_handoff(hp, draft, ctx.provenance, ctx.logged_ids)
        rep = ctx.bridge.write_handoff(hp, commit=True)
        ctx.result.commit = rep
        if rep.get("ok") and rep.get("state") == "written":
            if refresh_routes:
                _refresh_route_index(ctx)
            return True, []
        probs = _extract_reply_problems(rep)
        if att == 2 or not allow_moved_align:
            return False, probs
        if not (al := _cl.align_unreanchored_moved_rows(draft, probs, ctx.provenance)):
            return False, probs
        _sync_aligned_moved_outcomes(ctx, al)
    return False, []


def build_scoped_rejudgment_diffs(
    inv_id: str,
    stage0: Stage0State,
    bundle: Mapping[str, Any],
    stored_base: Mapping[str, Any] | None = None,
    *,
    linked_paths: Sequence[str] = (),
) -> dict[str, str]:
    rel = {p.strip().lstrip("/") for p in linked_paths if p and p.strip()}
    for li in _d.as_maps(bundle.get("linkedItems")):
        if _d.sval(li, "invariantId") == inv_id:
            rel.update(p for e in _d.as_maps(li.get("anchors")) if (p := _d.sval(e, "path")))
            rel.update(p for h in _d.as_maps(li.get("hunks")) if (p := _d.sval(h, "path")))
    for wl in _d.as_maps(_d.as_map(bundle.get("obligations")).get("worklistItems")):
        if _d.sval(wl, "subject") == inv_id:
            facts = _d.as_map(wl.get("facts"))
            ents = _d.as_maps(facts.get("entries") or facts.get("covers"))
            rel.update(p for e in ents if (p := _d.sval(e, "path")))
    base = _d.as_map(stored_base)
    for k in ("realizedIn", "proofs"):
        for it in base.get(k) or ():
            if isinstance(it, str) and "::" in it:
                rel.add(it.partition("::")[0].strip())
            elif isinstance(it, Mapping) and (p := _d.sval(it, "path")):
                rel.add(p)
    scoped = {p: stage0.file_diffs[p] for p in sorted(rel) if p in stage0.file_diffs}
    return scoped or dict(stage0.file_diffs)


def _norm_rel(raw: str) -> str:
    return raw.strip().lstrip("/")


def _add_test_path(exact: set[str], raw: str) -> None:
    if "::" in raw and (p := _norm_rel(raw.partition("::")[0])):
        exact.add(p)


def _add_link_target(
    exact: set[str],
    raw_t: Any,
    routes: list[str] | None,
    linked_ids: list[str] | None,
) -> None:
    if isinstance(raw_t, Mapping):
        if p := _norm_rel(_d.sval(raw_t, "path")):
            exact.add(p)
        if p := _norm_rel(_d.sval(_d.as_map(raw_t.get("anchor")), "path")):
            exact.add(p)
    elif isinstance(raw_t, str):
        if routes is not None and raw_t.startswith("route:"):
            if rt := raw_t.removeprefix("route:").strip():
                routes.append(rt)
        elif linked_ids is not None and raw_t.startswith("INV-"):
            linked_ids.append(raw_t.strip())


def _add_link_paths(
    exact: set[str],
    links: Sequence[Mapping[str, Any]],
    routes: list[str] | None = None,
    linked_ids: list[str] | None = None,
) -> None:
    for lk in links:
        if p := _norm_rel(_d.sval(lk, "path")):
            exact.add(p)
        if p := _norm_rel(_d.sval(_d.as_map(lk.get("anchor")), "path")):
            exact.add(p)
        _add_link_target(exact, lk.get("target"), routes, linked_ids)


def _add_record_proof_and_route_paths(
    exact: set[str], routes: list[str], src: Mapping[str, Any]
) -> list[str]:
    for key in ("realizedIn", "proofs"):
        for it in src.get(key) or ():
            if isinstance(it, str):
                _add_test_path(exact, it)
            elif isinstance(it, Mapping):
                _add_link_paths(exact, [it], routes)
                if t := _d.sval(it, "test"):
                    _add_test_path(exact, t)
    routes.extend(
        cleaned
        for rt in (src.get("routes") or ())
        if isinstance(rt, str) and (cleaned := rt.strip())
    )
    return [
        mid
        for m in (src.get("members") or ())
        if (mid := _d.sval(m, "id") if isinstance(m, Mapping) else str(m).strip()).startswith(
            "INV-"
        )
    ]


def _add_record_structured_paths(
    exact: set[str], routes: list[str], rec: Mapping[str, Any]
) -> list[str]:
    members: list[str] = []
    for src in (rec, _d.as_map(rec.get("fields"))):
        if doc_p := _norm_rel(_d.sval(src, "document")):
            exact.add(doc_p)
        if anc_p := _norm_rel(_d.sval(_d.as_map(src.get("anchor")), "path")):
            exact.add(anc_p)
        _add_link_paths(exact, _d.as_maps(src.get("target")), routes)
        _add_link_paths(exact, _d.as_maps(src.get("stands_on")), routes)
        _add_link_paths(exact, _d.as_maps(src.get("links")), routes, members)
        patch = _d.as_map(src.get("stands_on_patch"))
        _add_link_paths(
            exact, [*_d.as_maps(patch.get("add")), *_d.as_maps(patch.get("remove"))], routes
        )
        for upd in _d.as_maps(patch.get("update")):
            _add_link_paths(exact, [_d.as_map(upd.get("old")), _d.as_map(upd.get("new"))], routes)
        members.extend(_add_record_proof_and_route_paths(exact, routes, src))
    return members


def _add_onboarding_subject_path(exact: set[str], routes: list[str], tid: str) -> None:
    if tid.startswith("onboarding:"):
        tail = _norm_rel(tid.removeprefix("onboarding:"))
        if tail == "overview":
            routes.append(".")
        elif tail.endswith("/overview"):
            routes.append(tail.removesuffix("/overview"))
        elif tail:
            exact.add(tail)
        return
    rel = _norm_rel(tid.removeprefix("onboarding/"))
    if is_overview(tid):
        routes.append(rel.rsplit("/", 1)[0] if "/" in rel else ".")
    elif rel.endswith(".md"):
        exact.add(rel[:-3])
    elif rel.endswith(".json"):
        exact.add(rel[:-5])


def _add_target_subject_paths(exact: set[str], routes: list[str], tid: str) -> None:
    if tid.startswith(("onboarding:", "onboarding/")):
        _add_onboarding_subject_path(exact, routes, tid)
        return
    raw = ""
    if tid.startswith("file:"):
        raw = tid.removeprefix("file:").split("@", 1)[0]
    elif tid.startswith("hunk:") and "@" in tid and not tid.startswith("hunk:sha256:"):
        raw = tid.removeprefix("hunk:").split("@", 1)[0]
    if p := _norm_rel(raw):
        exact.add(p)


def _add_bundle_linked_paths(exact: set[str], bundle: Mapping[str, Any], rec_ids: set[str]) -> None:
    for li in _d.as_maps(bundle.get("linkedItems")):
        if _d.sval(li, "invariantId") in rec_ids:
            _add_link_paths(exact, [*_d.as_maps(li.get("anchors")), *_d.as_maps(li.get("hunks"))])
    for wl in _d.as_maps(_d.as_map(bundle.get("obligations")).get("worklistItems")):
        if _d.sval(wl, "subject") not in rec_ids:
            continue
        facts = _d.as_map(wl.get("facts"))
        _add_link_paths(exact, _d.as_maps(facts.get("entries") or facts.get("covers")))
        exact.update(p for k in ("path", "sourcePath") if (p := _norm_rel(_d.sval(facts, k))))
        exact.update(
            p for s in (facts.get("sources") or ()) if isinstance(s, str) and (p := _norm_rel(s))
        )


def _add_draft_and_sidecar_paths(exact: set[str], ctx: Stage3Inputs, rec_ids: set[str]) -> None:
    for e in ctx.draft.entries:
        if _d.sval(e, "invariant_id") in rec_ids or _d.sval(e, "id") in rec_ids:
            _add_link_paths(exact, _d.as_maps(e.get("target")))
            for prf in _d.as_maps(e.get("proofs")):
                if t := _d.sval(prf, "test"):
                    _add_test_path(exact, t)
    inv_ids = {r for r in rec_ids if r.startswith("INV-")}
    if not (inv_ids and ctx.cfg.memory_root.is_dir()):
        return
    for raw_p in ctx.stage0.file_diffs:
        np = _norm_rel(raw_p)
        sc = ctx.cfg.memory_root / "onboarding" / f"{np}.json"
        if sc.is_file() and any(
            _d.sval(rel, "invariant") in inv_ids
            for rel in _d.as_maps(_d.read_json_dict(sc).get("realizes"))
        ):
            exact.add(np)


def collect_structured_scoped_linkage(
    ctx: Stage3Inputs,
    records: Sequence[Mapping[str, Any]],
    target_ids: Sequence[str] = (),
) -> tuple[set[str], list[str]]:
    """Collect exact code paths and route prefixes strictly from typed linkage fields."""
    exact, routes = set[str](), list[str]()
    rec_ids = {t for t in target_ids if t}
    for rec in records:
        if rid := _d.sval(rec, "id"):
            rec_ids.add(rid)
        rec_ids.update(_add_record_structured_paths(exact, routes, rec))
    for tid in target_ids:
        _add_target_subject_paths(exact, routes, tid)
    for rid in rec_ids:
        exact.update(_norm_rel(p) for p in ctx.stage2.linked_paths_by_inv.get(rid, ()) if p.strip())
    _add_bundle_linked_paths(exact, ctx.stage1.post_stage1_bundle or ctx.stage0.bundle, rec_ids)
    _add_draft_and_sidecar_paths(exact, ctx, rec_ids)
    return exact, list(dict.fromkeys(routes))


def compact_scoped_diffs(
    ctx: Stage3Inputs,
    records: Sequence[Mapping[str, Any]],
    target_ids: Sequence[str] = (),
    *,
    budget: int = 8_000,
    per_file_cap: int = 2_500,
) -> dict[str, str]:
    """Select changed-file diffs by explicit structured linkage (exact path > route > fallback)."""
    file_diffs = ctx.stage0.file_diffs
    if not file_diffs:
        return {}
    exact, routes = collect_structured_scoped_linkage(ctx, records, target_ids)
    specific_routes = tuple(r for r in routes if r != ".")
    has_root = "." in routes

    def _rank(path: str) -> tuple[int, str]:
        np = _norm_rel(path)
        if np in exact:
            return (0, path)
        if any(route_covers(r, np) for r in specific_routes):
            return (1, path)
        if has_root:
            return (2, path)
        return (3, path)

    out, rem = dict[str, str](), budget
    for path, diff in sorted(file_diffs.items(), key=lambda kv: _rank(kv[0])):
        if not diff or rem <= 0:
            continue
        piece = diff[: min(per_file_cap, rem)]
        out[path] = piece
        rem -= len(piece)
    return out


def apply_non_destructive_withdrawal(
    draft: _d.HandoffDraft, subject: str, withdrawn_entry_id: str, prov: _d.ProvenanceLedger
) -> bool:
    if not (tgt := withdrawn_entry_id.strip()):
        return False
    for row in draft.history:
        if _d.sval(row, "subject") != subject:
            continue
        chg, upd = False, []
        for cov in row.get("covers") or ():
            if cov == tgt or (isinstance(cov, Mapping) and _d.sval(cov, "id") == tgt):
                upd.append({"id": tgt, "remove": True})
                chg = True
            elif isinstance(cov, Mapping) and _d.sval(cov, "handoff") == tgt:
                draft.remove_entry(tgt)
                chg = True
            else:
                upd.append(cov)
        if chg:
            row["covers"] = upd
            al = {"kind": "non_destructive_withdrawal", "subject": subject, "entry": tgt}
            prov.deterministic_alignments.append(al)
            return True
    return False


def _cover_key(cov: Any) -> tuple[str, str]:
    if isinstance(cov, str):
        return ("id", cov.strip())
    if isinstance(cov, Mapping):
        if cid := _d.sval(cov, "id"):
            return ("id", cid)
        if hid := _d.sval(cov, "handoff"):
            return ("handoff", hid)
    return ("", "")


def _merge_preserving_sibling_covers(
    existing_covers: Sequence[Any], incoming_covers: Sequence[Any]
) -> list[Any]:
    out = [copy.deepcopy(c) for c in incoming_covers]
    seen = {k for c in out if (k := _cover_key(c))[1]}
    for cov in existing_covers:
        if (k := _cover_key(cov))[1] and k not in seen:
            out.append(copy.deepcopy(cov))
            seen.add(k)
    return out


def _call_rejudge_validated(
    ctx: Stage3Inputs,
    inv_id: str,
    item: _d.Row,
    ev: tuple[str, Mapping[str, str], frozenset[str]],
    rn: int,
) -> tuple[_d.Row, _b.CallRecord]:
    corpus, diffs, owned = ev
    s0 = ctx.stage0
    pctx = StagePromptContext(
        s0.leaf_id, s0.task_doc_rel_str, ctx.strip_roots, s0.verified_test_nodeids
    )
    err: str | None = None
    seen_shas, seen_errs = set[str](), set[str]()
    for att in (1, 2):
        pr = build_stage2a_knowledge_prompt("invariants", [item], pctx)
        if err:
            pr += f"\nPREVIOUS ERRORS:\n{err}\n"
        pr_sha = hashlib.sha256(pr.encode("utf-8")).hexdigest()
        if pr_sha in seen_shas:
            break
        seen_shas.add(pr_sha)
        ph = "stage3_rejudgment" if att == 1 else "stage3_rejudgment_reask"
        call = ctx.client.call_json(
            phase=ph, slice_label=f"r{rn}_{inv_id}_a{att}", user_prompt=pr, use_shared_prefix=False
        )
        raw = _d.as_maps(_d.as_map(call.parsed_json).get("items"))
        matched = next((x for x in raw if _d.sval(x, "id") == inv_id), None)
        if matched is None:
            got = [_d.sval(x, "id") for x in raw]
            err = f"[id_mismatch] expected item id {inv_id!r}, got {got}"
        else:
            ex_ho = owned_handoff_handles_for_subject(inv_id, ctx.draft.entries)
            err = _s2k.validate_invariant_reply(
                matched,
                (corpus, diffs, []),
                check_quotes=True,
                owned_entry_ids=owned,
                existing_handoff_handles=ex_ho,
            )
            if err is None:
                return matched, call
        if err in seen_errs:
            break
        seen_errs.add(err)
    _cfg.abort(
        _cfg.StopReason.LLM_SCHEMA_INVALID, f"stage3_rejudgment: {inv_id} invalid reply: {err}"
    )


def _merge_rejudge_covers(
    ex: Mapping[str, Any], hrow: _d.Row, disp: str, wids: Sequence[str]
) -> None:
    if not (ex_cov := ex.get("covers")):
        return
    keep_ex = (
        ex_cov
        if disp not in ("moved", "no_impact") or wids
        else [c for c in ex_cov if not (isinstance(c, Mapping) and "handoff" in c)]
    )
    hrow["covers"] = _merge_preserving_sibling_covers(keep_ex, hrow.get("covers") or ())


def _rejudge_one_invariant(
    ctx: Stage3Inputs, inv_id: str, req_info: tuple[str, str], rn: int
) -> tuple[list[_d.Row], list[_d.Row], list[_d.Row], _d.CallOrigin]:
    trigger, reason = req_info
    s0, prov = ctx.stage0, ctx.provenance
    base = ctx.stage2.stored_base_by_id.get(inv_id) or {}
    diffs = build_scoped_rejudgment_diffs(
        inv_id,
        s0,
        ctx.stage1.post_stage1_bundle or s0.bundle,
        base,
        linked_paths=ctx.stage2.linked_paths_by_inv.get(inv_id, ()),
    )
    ex = next((copy.deepcopy(h) for h in ctx.draft.history if _d.sval(h, "subject") == inv_id), {})
    out_d = (ctx.stage2.invariant_outcomes.get(inv_id) or {}).get("disposition")
    before = str(prov.baseline_dispositions.get(inv_id) or ex.get("disposition") or out_d or "")
    owned = frozenset(
        str(c["id"] if isinstance(c, Mapping) else c).strip()
        for c in (ex.get("covers") or ())
        if (isinstance(c, Mapping) and c.get("id")) or isinstance(c, str)
    )
    item: _d.Row = {"id": inv_id, "kind": "rejudgment", "trigger": trigger, "base": base}
    item["existing_history_row"], item["diffs"] = ex, diffs
    if reason:
        item["repair_reason"] = reason
    corpus = _s2k.quote_corpus(None, base)
    ans, call = _call_rejudge_validated(ctx, inv_id, item, (corpus, diffs, owned), rn)
    prep = _s2k.InvariantPrepContext(before or "moved", diffs, corpus, bool(owned), prov)
    disp, ents, raw_r, hrow, _ = _s2k.prepare_invariant_payload(inv_id, ans, prep)
    recs = [
        _cl.sanitize_record_for_store(
            r, ctx.cfg.memory_root, fallback_base=base, default_kind="invariant"
        )
        for r in raw_r
    ]
    raw_w = ans.get("withdraw_entry_ids")
    wids = [
        w.strip()
        for w in (raw_w if isinstance(raw_w, list) else ())
        if isinstance(w, str) and w.strip()
    ]
    _merge_rejudge_covers(ex, hrow, disp, wids)
    nh = [_cl.normalize_history_row_for_handoff(hrow)]
    be, br, bh, _ = ctx.handle_allocator.bind_item_handles(
        f"rejudge:r{rn}:{inv_id}", ents, recs, nh
    )
    orig = _d.CallOrigin(call.call_id, call.phase, call.prompt_sha256, call.reasoning_text)
    em_e, em_r, em_h = _d.register_emitted(ctx.draft, prov, _d.EmittedBatch(be, br, bh, True), orig)
    for wid in wids:
        apply_non_destructive_withdrawal(ctx.draft, inv_id, wid, prov)
    if before and disp != before:
        rec = _d.DispositionFlipRecord(
            call.phase, inv_id, before, disp, trigger, call.call_id, call.prompt_sha256
        )
        prov.record_flip(rec)
    prov.baseline_dispositions[inv_id] = disp
    ctx.stage2.invariant_outcomes[inv_id] = {"disposition": disp, "call_id": call.call_id}
    return em_h, em_r, em_e, orig


def _execute_rejudgments(
    ctx: Stage3Inputs, requests: Sequence[Mapping[str, Any]], rn: int
) -> tuple[list[_d.Row], list[_d.Row], list[_d.Row]]:
    h_invs = {s for h in ctx.draft.history if (s := _d.sval(h, "subject")).startswith("INV-")}
    known = set(ctx.stage2.invariant_outcomes) | set(ctx.stage2.stored_base_by_id) | h_invs
    ordered: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for req in requests:
        subj = _d.sval(req, "subject")
        if not subj.startswith("INV-") or subj in seen or (known and subj not in known):
            continue
        seen.add(subj)
        ordered.append((subj, _d.sval(req, "trigger", "stage3_rejudgment"), _d.sval(req, "reason")))
    rows, recs, ents = list[_d.Row](), list[_d.Row](), list[_d.Row]()
    for start in range(0, len(ordered), _MAX_REJUDGMENTS):
        for subj, trig, reason in ordered[start : start + _MAX_REJUDGMENTS]:
            rh, rr, re_, _ = _rejudge_one_invariant(ctx, subj, (trig, reason), rn)
            rows.extend(rh)
            recs.extend(rr)
            ents.extend(re_)
    return rows, recs, ents
