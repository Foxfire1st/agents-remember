"""Stage 3 MQC gate, zero-regex structured finding extraction, and transactional repair (0 re)."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final

from agents_remember.application.knowledge_gate.gate import ITEM_OPEN
from agents_remember.application.knowledge_worklist.registry import ITEM_KINDS
from agents_remember.application.memory_quality import answer as _mq_ans

from .. import config as _cfg
from .. import draft as _d
from ..prompts import build_stage3_repair_prompt
from ..stage2 import closure as _cl
from ..stage2 import dependent_evidence as _de
from ..stage2 import dependent_removal as _dr
from ..stage2 import dtos as _dtos
from . import rejudge as _rej
from . import rejudge_context as _rctx

_MQC_OUT: Final[int] = 250


@dataclass(frozen=True, slots=True)
class _MqcPatchCommit:
    patch: Mapping[str, Any]
    origin: _d.CallOrigin
    findings: Sequence[Any]
    round_num: int
    patch_scope: _d.PatchScope | None = None
    batch_tag: str = ""


def _dedup_key(it: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
    s = _d.sval
    doc = s(it, "document") or s(it, "path") or s(it, "subject")
    iid = s(it, "itemId") or s(it, "item") or s(it, "target_id") or s(it, "id")
    msg = s(it, "reason") or s(it, "message") or s(it, "id")
    return (s(it, "check"), doc, s(it, "code"), iid, msg)


def _proj(e: Any) -> _d.Row:
    out: _d.Row = _mq_ans.project_quality_finding(e)
    if isinstance(e, Mapping) and (raw := _d.sval(e, "item")):
        out.setdefault("item", raw)
    return out


def _gate_open_ids(findings: Sequence[Mapping[str, Any]], mqc: Mapping[str, Any]) -> set[str]:
    src = (*(mqc.get("validationProblems") or ()), *findings)
    return {
        v
        for it in src
        if isinstance(it, Mapping)
        for k in ("item", "itemId", "target_id")
        if (v := _d.sval(it, k))
    }


def _is_advisory(it: Mapping[str, Any]) -> bool:
    return (s := ITEM_KINDS.get(_d.sval(it, "kind"))) is not None and s.advisory


def _is_open_non_adv(it: Mapping[str, Any]) -> bool:
    if _is_advisory(it):
        return False
    v = (_d.sval(it, "verdict") or _d.sval(it, "state")).lower()
    return v not in ("satisfied", "closed", "pass") and (
        v in ("open", "undecided") or not it.get("satisfiedBy")
    )


def extract_open_worklist_items(
    mqc: Mapping[str, Any], *, primary_findings: Sequence[Mapping[str, Any]] | None = None
) -> list[_d.Row]:
    gate = _d.as_map(mqc.get("knowledgeGate") or mqc.get("knowledgeGateSummary"))
    if _d.sval(gate, "state").lower() == "pass":
        return []
    if not gate and "repairFindings" in mqc and not mqc.get("repairFindings"):
        return []
    if "openItemCount" in gate and not int(gate.get("openItemCount") or 0):
        return []
    wl = _d.as_map(mqc.get("knowledgeWorklist"))
    wp = wl.get("path") or gate.get("worklistPath")
    if isinstance(wl.get("items"), list):
        raw = _d.as_maps(wl["items"])
    elif isinstance(wp, str) and wp.strip():
        raw = _d.as_maps(_d.read_json_dict(Path(wp)).get("items"))
    else:
        return []
    gids = _gate_open_ids(primary_findings or (), mqc)
    matched = [it for it in raw if _d.sval(it, "id") in gids and not _is_advisory(it)]
    if not (matched and int(gate.get("openItemCount") or 0) <= len(matched)):
        seen = {k for it in matched if (k := _d.sval(it, "id"))}
        matched.extend(
            it
            for it in raw
            if (not (i := _d.sval(it, "id")) or i not in seen) and _is_open_non_adv(it)
        )
    ks = ("kind", "id", "subject", "facts")
    return [
        {"check": "knowledge-worklist", "code": ITEM_OPEN, **{k: it.get(k) for k in ks}}
        for it in matched
    ]


def extract_structured_mqc_findings(mqc: Mapping[str, Any]) -> list[_d.Row]:
    raw = [_proj(e) for e in _d.as_maps(mqc.get("repairFindings"))]
    raw += [
        _mq_ans.project_missing_onboarding(r) for r in _d.as_maps(mqc.get("missingOnboardingRows"))
    ]
    raw += [_mq_ans.project_stale_route_index(p) for p in (mqc.get("staleRouteIndexes") or ())]
    if not raw and isinstance(checks := mqc.get("checks"), Mapping):
        raw = [
            _proj({"check": str(k), **f})
            for k, v in checks.items()
            if isinstance(v, Mapping)
            for f in _d.as_maps(v.get("findings"))
        ]
    if not raw:
        raw = [_proj(e) for e in (mqc.get("blocking") or mqc.get("problems") or ())]
    findings = list({_dedup_key(it): it for it in raw}.values())
    if not (open_it := extract_open_worklist_items(mqc, primary_findings=findings)):
        return findings
    gids, by_id = (
        _gate_open_ids(findings, mqc),
        {k: it for it in open_it if (k := _d.sval(it, "id"))},
    )
    exp: list[_d.Row] = []
    for it in findings:
        iid = _d.sval(it, "itemId") or _d.sval(it, "item") or _d.sval(it, "target_id")
        if iid in by_id:
            exp.append({**it, **{k: by_id[iid].get(k) for k in ("kind", "subject", "facts")}})
        elif _d.sval(it, "reason").endswith("..."):
            exp.append({**it, "openWorklistItems": open_it})
        else:
            exp.append(it)
    seen: set[tuple[str, str, str, str, str]] = {_dedup_key(i) for i in exp}
    for oi in open_it:
        iid = _d.sval(oi, "id")
        if (not iid or iid not in gids) and (dk := _dedup_key(oi)) not in seen:
            seen.add(dk)
            exp.append(oi)
    return exp


def _run_prewrite_alignments(ctx: _rej.Stage3Inputs, target: _d.HandoffDraft) -> None:
    prov = ctx.provenance
    target.records = [
        _cl.sanitize_record_for_store(
            _cl.normalize_record_for_handoff(r, index_hint=i), ctx.cfg.memory_root
        )
        for i, r in enumerate(target.records)
    ]
    target.history = [_cl.normalize_history_row_for_handoff(h) for h in target.history]
    for rec in target.records:
        if (
            _d.sval(rec, "kind") == "family"
            and isinstance(f := rec.get("fields"), dict)
            and isinstance(ms := f.get("members"), list)
        ):
            ded = list(dict.fromkeys(str(m) for m in ms if str(m).strip()))
            if len(ded) < len(ms):
                prov.deterministic_alignments.append(
                    {"kind": "dedupe_family_members", "family": _d.sval(rec, "id")}
                )
            f["members"] = ded
    known = ctx.draft.entries if target is not ctx.draft else ()
    _cl.sync_attached_invariant_covers(
        target, prov, allow_disposition_flip=True, known_entries=known
    )
    _cl.sync_family_member_routes(
        target, memory_root=ctx.cfg.memory_root, provenance=prov, allow_disposition_flip=True
    )


def _validate_patch_pre(
    patch: Mapping[str, Any],
    draft: _d.HandoffDraft | None = None,
    *,
    owned_by_subject: Mapping[str, frozenset[str]] | None = None,
    dep_bounds: _dr.DependentRemovalBounds | None = None,
) -> list[str]:
    return _dtos.validate_patch_pre(
        patch,
        draft,
        normalize_history=_cl.normalize_history_row_for_handoff,
        owned_by_subject=owned_by_subject,
        dep_bounds=dep_bounds,
    )


def _check_mqc(ctx: _rej.Stage3Inputs) -> _d.Row:
    mqc = ctx.bridge.memory_quality_check()
    ctx.result.mqc = mqc
    f = extract_structured_mqc_findings(mqc)
    ok = bool(mqc.get("ok") and not mqc.get("blocking") and not f)
    ev = {"gate": "memory_quality_check", "ok": ok, "findings": len(f)}
    _cfg.emit_pipeline_event(getattr(ctx.cfg, "event_sink", None), "gate_checked", **ev)
    return mqc


def _mqc_blocking(mqc: Mapping[str, Any]) -> bool:
    return (
        not mqc.get("ok") or bool(mqc.get("blocking")) or bool(extract_structured_mqc_findings(mqc))
    )


def _is_unmatched_inv_problem(p: Mapping[str, Any], r_ids: set[str]) -> bool:
    if _d.sval(p, "code") == "R27.2-new-record":
        return True
    tid = _d.sval(p, "target_id")
    if not tid.startswith("knowledge/invariants/INV-"):
        return False
    stem = tid.rsplit("/", 1)[-1].removesuffix(".json")
    return "-".join(stem.split("-", 2)[:2]) not in r_ids


def _select_affected(draft: _d.HandoffDraft, problems: Sequence[Any]) -> _d.Row:
    dk, sv = _d.deterministic_record_key, _d.sval
    pos: dict[str, set[int]] = {"entries": set(), "records": set(), "history": set()}
    lens = {
        "entries": len(draft.entries),
        "records": len(draft.records),
        "history": len(draft.history),
    }
    e_ids = {sv(e, "id") for e in draft.entries if sv(e, "id")}
    r_ids = {k for i, r in enumerate(draft.records) for k in (sv(r, "id"), dk(r, i)) if k}
    h_ids = {sv(h, "subject") for h in draft.history if sv(h, "subject")}
    all_ids, inc_new = e_ids | r_ids | h_ids, False
    targets: set[str] = set()
    for p in _d.as_maps(problems):
        pt = {tv for tk in ("target_id", "subject", "item", "itemId") if (tv := sv(p, tk))}
        targets.update(pt)
        if _is_unmatched_inv_problem(p, r_ids):
            inc_new = True
        if pt & all_ids:
            continue
        sec, idx = sv(p, "where_section"), p.get("where_index")
        if sec in pos and (z := _cl.resolve_one_based_index(idx, lens[sec])) is not None:
            pos[sec].add(z)
        elif idx is None and (w := sv(p, "where")):
            for nm, idxs in pos.items():
                if (
                    w.startswith(f"{nm}[")
                    and (inn := w[len(nm) + 1 :].partition("]")[0]).isdigit()
                    and (z := _cl.resolve_one_based_index(int(inn), lens[nm])) is not None
                ):
                    idxs.add(z)
    es = [
        e
        for i, e in enumerate(draft.entries)
        if i in pos["entries"] or sv(e, "id") in targets or (inc_new and not sv(e, "invariant_id"))
    ]
    rs = [
        r
        for i, r in enumerate(draft.records)
        if i in pos["records"] or sv(r, "id") in targets or dk(r, i) in targets
    ]
    hs = [
        h for i, h in enumerate(draft.history) if i in pos["history"] or sv(h, "subject") in targets
    ]
    return {"entries": es, "records": rs, "history": hs}


def _typed_record_ids(findings: Sequence[Any]) -> set[str]:
    pfxs = tuple(f"{p}-" for p in _d.RECORD_SUBDIR_BY_PREFIX)
    id_keys = ("target_id", "subject", "item", "itemId", "id", "invariant", "invariantId")
    id_keys += ("family", "familyId", "record", "recordId")
    out: set[str] = set()
    for f in _d.as_maps(findings):
        srcs = (f, _d.as_map(f.get("facts")))
        for src in srcs:
            for k in id_keys:
                if (v := _d.sval(src, k)).startswith(pfxs):
                    out.add(v.partition("#")[0])
            for pk in ("document", "path"):
                parts = _d.sval(src, pk).split("/")
                if len(parts) == 3 and parts[0] == "knowledge" and parts[2].endswith(".json"):
                    stem = parts[2].removesuffix(".json")
                    if stem.startswith(pfxs):
                        out.add(stem)
    return out


def _select_affected_committed(
    memory_root: Path, draft: _d.HandoffDraft, findings: Sequence[Any]
) -> _d.Row:
    sel = _select_affected(draft, findings)
    docs = [
        d
        for r in sorted(_typed_record_ids(findings))
        if (d := _d.load_stored_record(memory_root, r))
    ]
    return {"entries": [], "records": docs, "history": sel["history"]}


def _bind_patch_payload(
    ctx: _rej.Stage3Inputs, patch: Mapping[str, Any], rn: int, batch_tag: str = ""
) -> _d.Row:
    raw_e = _d.as_maps(patch.get("upsert_entries"))
    raw_r = _d.as_maps(patch.get("upsert_records"))
    raw_h = _d.as_maps(patch.get("upsert_history"))
    if not (raw_e or raw_r):
        return dict(patch)
    scope = f"patch:r{rn}:{batch_tag}" if batch_tag else f"patch:r{rn}"
    be, br, bh, _ = ctx.handle_allocator.bind_item_handles(scope, raw_e, raw_r, raw_h)
    return {**dict(patch), "upsert_entries": be, "upsert_records": br, "upsert_history": bh}


def _build_incremental_draft(
    draft: _d.HandoffDraft,
    memory_root: Path,
    touched: tuple[set[str], set[str], set[str]],
) -> _d.HandoffDraft:
    te, tr, th = touched
    out_e = [copy.deepcopy(e) for e in draft.entries if _d.sval(e, "id") in te]
    out_r = [
        _cl.sanitize_record_for_store(r, memory_root)
        for i, r in enumerate(draft.records)
        if _d.deterministic_record_key(r, i) in tr
    ]
    out_h = [copy.deepcopy(h) for h in draft.history if _d.sval(h, "subject") in th]
    return _d.HandoffDraft(out_e, out_r, out_h)


def _sync_inc_back(draft: _d.HandoffDraft, inc: _d.HandoffDraft) -> None:
    for e in inc.entries:
        draft.upsert_entry(e)
    for r in inc.records:
        draft.upsert_record(r)
    for h in inc.history:
        draft.upsert_history(h)


def _check_inc_scope(inc: _d.HandoffDraft, scope: _d.PatchScope | None) -> list[str]:
    if scope is None:
        return []
    errs = [
        f"alignment mutated out-of-scope record: {rk!r}"
        for i, r in enumerate(inc.records)
        if (rk := _d.deterministic_record_key(r, i)) not in scope.allowed_record_ids
    ]
    errs.extend(
        f"alignment mutated out-of-scope history: {hs!r}"
        for h in inc.history
        if (hs := _d.sval(h, "subject")) and hs not in scope.allowed_history_subjects
    )
    return errs


def _apply_staged_commit(
    ctx: _rej.Stage3Inputs, st: _rej.Stage3Inputs, sp: _d.ProvenanceLedger
) -> None:
    ctx.draft.replace_from(st.draft)
    ctx.allocator = st.allocator
    ctx.stage2.invariant_outcomes.update(st.stage2.invariant_outcomes)
    p = ctx.provenance
    p.items[:], p.disposition_flips[:] = sp.items, sp.disposition_flips
    p.deterministic_alignments[:] = sp.deterministic_alignments
    p.baseline_dispositions.update(sp.baseline_dispositions)
    p.snapshot_baseline_dispositions(st.draft.to_strict_dict())


def _stage_and_commit_mqc_patch(ctx: _rej.Stage3Inputs, req: _MqcPatchCommit) -> list[Any]:
    sp = copy.deepcopy(ctx.provenance)
    st = replace(
        ctx,
        stage2=copy.deepcopy(ctx.stage2),
        draft=copy.deepcopy(ctx.draft),
        provenance=sp,
        allocator=copy.deepcopy(ctx.handle_allocator),
    )
    pre_len = len(sp.deterministic_alignments)
    try:
        bp = _bind_patch_payload(st, req.patch, req.round_num, req.batch_tag)
    except ValueError as err:
        return [f"patch handle binding failed: {err}"]
    res = (
        _d.apply_scoped_repair_patch(st.draft, bp, sp, req.origin, req.patch_scope)
        if req.patch_scope is not None
        else _d.apply_repair_patch(st.draft, bp, sp, req.origin)
    )
    if not res.applied:
        return list(res.schema_errors)
    re_h, re_r, re_e = _rej._execute_rejudgments(st, res.requested_rejudgments, req.round_num)
    ue, ur, uh = (
        _d.as_maps(bp.get("upsert_entries")),
        _d.as_maps(bp.get("upsert_records")),
        _d.as_maps(bp.get("upsert_history")),
    )
    te = {k for e in [*ue, *re_e] if (k := _d.sval(e, "id"))}
    tr = {_d.deterministic_record_key(r, i) for i, r in enumerate([*ur, *re_r])}
    th = {k for h in [*uh, *re_h] if (k := _d.sval(h, "subject"))}
    inc = _build_incremental_draft(st.draft, st.cfg.memory_root, (te, tr, th))
    _run_prewrite_alignments(st, inc)
    if scope_errs := _check_inc_scope(inc, req.patch_scope):
        return scope_errs
    _sync_inc_back(st.draft, inc)
    if inc.entries or inc.records or inc.history:
        hp = st.cfg.out_dir / f"handoff-mqc-r{req.round_num}.json"
        ok, probs = _rej.commit_draft_with_align(
            st, inc, hp, refresh_routes=True, allow_moved_align=False
        )
        if not ok:
            ctx.provenance.deterministic_alignments.extend(sp.deterministic_alignments[pre_len:])
            return probs
    _apply_staged_commit(ctx, st, sp)
    return []


def _commit_scoped_rejudgments(
    ctx: _rej.Stage3Inputs,
    rejudge_map: Mapping[str, str],
    rn: int,
    *,
    reasons: Mapping[str, str] | None = None,
) -> None:
    rmap = dict(reasons or {})
    reqs = [
        {"subject": inv, "trigger": fid, "reason": rmap.get(inv, "")}
        for inv, fid in sorted(rejudge_map.items())
    ]
    sp = copy.deepcopy(ctx.provenance)
    st = replace(
        ctx,
        stage2=copy.deepcopy(ctx.stage2),
        draft=copy.deepcopy(ctx.draft),
        provenance=sp,
        allocator=copy.deepcopy(ctx.handle_allocator),
    )
    re_h, re_r, re_e = _rej._execute_rejudgments(st, reqs, rn)
    if not (re_h or re_r or re_e):
        return
    te = {k for e in re_e if (k := _d.sval(e, "id"))}
    tr = {_d.deterministic_record_key(r, i) for i, r in enumerate(re_r)}
    th = {k for h in re_h if (k := _d.sval(h, "subject"))}
    inc = _build_incremental_draft(st.draft, st.cfg.memory_root, (te, tr, th))
    _run_prewrite_alignments(st, inc)
    _sync_inc_back(st.draft, inc)
    hp = st.cfg.out_dir / f"handoff-rejudge-r{rn}.json"
    ok, probs = _rej.commit_draft_with_align(
        st, inc, hp, refresh_routes=True, allow_moved_align=False
    )
    if not ok:
        _cfg.abort(
            _cfg.StopReason.GATE_FAILED,
            f"stage3_rejudge: write_handoff refused rejudgment commit: {probs}",
        )
    _apply_staged_commit(ctx, st, sp)


def _call_and_commit_patch(
    ctx: _rej.Stage3Inputs,
    meta: tuple[str, str, str, int],
    payload: _d.Row,
    patch_scope: _d.PatchScope | None = None,
    *,
    seen_shas: set[str] | None = None,
) -> tuple[list[str], list[Any], bool]:
    lbl, phase, slbl, rn = meta
    pr = build_stage3_repair_prompt(
        stage_label=lbl, round_num=rn, payload=payload, strip_roots=ctx.strip_roots
    )
    pr_sha = hashlib.sha256(pr.encode("utf-8")).hexdigest()
    if seen_shas is not None:
        if pr_sha in seen_shas:
            return [], [], True
        seen_shas.add(pr_sha)
    call = ctx.client.call_json(
        phase=phase, slice_label=slbl, user_prompt=pr, use_shared_prefix=False
    )
    patch = _d.as_map(call.parsed_json)
    owned = _rctx.collect_stage3_owned_map(ctx, patch)
    bounds = _de.stage3_dep_removal_bounds(ctx)
    if pre := _validate_patch_pre(patch, ctx.draft, owned_by_subject=owned, dep_bounds=bounds):
        return pre, [], False
    orig = _d.CallOrigin(call.call_id, call.phase, call.prompt_sha256, call.reasoning_text)
    btag = slbl.rsplit("_a", 1)[0]
    req = _MqcPatchCommit(patch, orig, payload["problems"], rn, patch_scope, btag)
    return [], _stage_and_commit_mqc_patch(ctx, req), False


def _run_scoped_patch_loop(
    ctx: _rej.Stage3Inputs,
    payload: _d.Row,
    *,
    stage_label: str,
    round_num: int,
    patch_scope: _d.PatchScope | None = None,
) -> None:
    last_errs, prior_pre, prior_ref = list[Any](), list[str](), list[Any]()
    seen_shas, seen_sigs = set[str](), set[str]()
    last_was_pre = False
    for att in (1, 2):
        ph = (
            "stage3_review_repair_knowledge" if att == 1 else "stage3_review_repair_knowledge_reask"
        )
        meta = (stage_label, ph, f"r{round_num}_k_a{att}", round_num)
        pre, cerrs, dup = _call_and_commit_patch(
            ctx, meta, payload, patch_scope, seen_shas=seen_shas
        )
        if dup:
            break
        if pre:
            last_errs, last_was_pre = list(pre), True
            sig = json.dumps(pre, sort_keys=True, default=str)
            if sig in seen_sigs:
                break
            seen_sigs.add(sig)
            prior_pre = [*prior_pre, *pre][-8:]
            payload["previous_patch_errors"] = prior_pre
        elif cerrs:
            last_errs, last_was_pre = list(cerrs), False
            sig = json.dumps(cerrs, sort_keys=True, default=str)
            if sig in seen_sigs:
                break
            seen_sigs.add(sig)
            prior_ref = [*prior_ref, *cerrs][-8:]
            payload["previous_write_refusals"] = prior_ref
        else:
            return
    detail = "; ".join(str(x) for x in last_errs)[:600]
    reason = _cfg.StopReason.LLM_SCHEMA_INVALID if last_was_pre else _cfg.StopReason.GATE_FAILED
    _cfg.abort(reason, f"stage3_review_repair_knowledge: patch failed: {detail}")


def build_repair_patch_scope(
    ctx: _rej.Stage3Inputs, bounds: tuple[frozenset[str], frozenset[str], frozenset[str]]
) -> _d.PatchScope:
    allowed_recs, allowed_hist, allowed_rejudge = bounds
    ok_e = frozenset(
        i
        for e in ctx.draft.entries
        if (i := _d.sval(e, "id")) and _d.sval(e, "invariant_id") in allowed_recs
    )
    non_inv_removals = frozenset(s for s in allowed_hist if not s.startswith("INV-"))
    return _d.PatchScope(allowed_recs, allowed_hist, allowed_rejudge, ok_e, non_inv_removals)


def _compact_scoped_diffs(
    ctx: _rej.Stage3Inputs, recs: Sequence[Any], targets: Sequence[str] = ()
) -> dict[str, str]:
    return _rej.compact_scoped_diffs(ctx, _d.as_maps(recs), targets)


def run_scoped_directive_patch(
    ctx: _rej.Stage3Inputs,
    directives: Sequence[Any],
    bounds: tuple[frozenset[str], frozenset[str], frozenset[str]],
    rn: int,
    *,
    row_id_to_subject: Mapping[str, str] | None = None,
) -> None:
    allowed_recs, allowed_hist = bounds[0], bounds[1]
    kdirs = [d for d in directives if d.action in ("update_record", "update_history")] or list(
        directives
    )
    all_tgts = sorted(allowed_recs | allowed_hist)
    tgts = [{"target_id": t} for t in all_tgts]
    dirs_j = [d.model_dump(mode="json") for d in kdirs]
    probs = [
        {"code": d.action, "target_id": d.target, "message": d.reason or d.action} for d in kdirs
    ]
    aff = _select_affected_committed(ctx.cfg.memory_root, ctx.draft, tgts)
    row_map = {
        rid: subj
        for r in _d.as_maps(aff.get("history"))
        if (rid := _d.sval(r, "id")) and (subj := _d.sval(r, "subject"))
    }
    for rid, subj in (row_id_to_subject or {}).items():
        if rid and subj:
            row_map[rid] = subj
    sh_ctx: _d.Row = {"leaf_id": ctx.stage0.leaf_id, "directives": dirs_j}
    if row_map:
        sh_ctx["row_id_to_subject"] = row_map
    if diffs := _compact_scoped_diffs(ctx, _d.as_maps(aff.get("records")), all_tgts):
        sh_ctx["file_diffs"] = diffs
    pay: _d.Row = {"context": sh_ctx, "problems": probs, "affected": aff}
    scope = build_repair_patch_scope(ctx, bounds)
    _run_scoped_patch_loop(
        ctx, pay, stage_label="SCOPED DIRECTIVE REPAIR", round_num=rn, patch_scope=scope
    )


def _run_one_mqc_batch(
    ctx: _rej.Stage3Inputs,
    batch: list[_d.Row],
    run_meta: tuple[str, int, list[Any], _d.PatchScope | None],
) -> None:
    label, rn, prior, patch_scope = run_meta
    aff = _select_affected_committed(ctx.cfg.memory_root, ctx.draft, batch)
    pay: _d.Row = {"context": {"leaf_id": ctx.stage0.leaf_id}, "problems": batch, "affected": aff}
    seen_shas, seen_sigs = set[str](), set[str]()
    for att in (1, 2):
        if prior:
            pay["previous_write_refusals"] = list(prior[-8:])
        ph = "stage3_mqc_repair" if att == 1 else "stage3_mqc_repair_reask"
        slbl = f"r{rn}_{label}" if att == 1 else f"r{rn}_{label}_a{att}"
        pre, cerrs, dup = _call_and_commit_patch(
            ctx, ("MQC REPAIR", ph, slbl, rn), pay, patch_scope, seen_shas=seen_shas
        )
        errs = pre or cerrs
        if dup or not errs:
            return
        prior.extend(errs)
        sig = json.dumps(errs, sort_keys=True, default=str)
        if sig in seen_sigs:
            return
        seen_sigs.add(sig)


def _run_mqc_gate(ctx: _rej.Stage3Inputs, *, patch_scope: _d.PatchScope | None = None) -> None:
    if not _mqc_blocking(mqc := _check_mqc(ctx)):
        return
    prior: list[Any] = []
    ctx.result.mqc_repair_rounds = 1
    if f := extract_structured_mqc_findings(mqc):
        empty = {"context": {"leaf_id": ctx.stage0.leaf_id}, "problems": [], "affected": {}}
        shell = build_stage3_repair_prompt(
            stage_label="MQC REPAIR", round_num=1, payload=empty, strip_roots=ctx.strip_roots
        )
        cfg_t = (shell, _MQC_OUT, "stage3_mqc_repair", "b")
        _rej.run_packed_batches(
            ctx.client,
            f,
            cfg_t,
            lambda sub, lbl: _run_one_mqc_batch(ctx, sub, (lbl, 1, prior, patch_scope)),
        )
    if not _mqc_blocking(mqc := _check_mqc(ctx)):
        return
    tail = json.dumps(extract_structured_mqc_findings(mqc))[:500]
    _cfg.abort(
        _cfg.StopReason.GATE_FAILED,
        f"stage3_mqc: memory_quality_check blocking findings remain: {tail}",
    )
