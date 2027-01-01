"""Stage 3 MQC gate, zero-regex structured finding extraction, and transactional repair (0 re)."""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final

from .. import config as _cfg
from .. import draft as _d
from ..prompts import build_stage3_repair_prompt, compact_json, sanitize_prompt_value
from ..stage2 import closure as _cl
from ..stage2 import dependent_evidence as _de
from ..stage2 import dependent_removal as _dr
from ..stage2 import dtos as _dtos
from . import rejudge as _rej
from . import rejudge_context as _rctx
from .mqc_findings import (
    CommittedSidecarIndex,
    _dedup_key,
    build_mqc_repair_payload,
    entry_id_from_where,
    extract_open_worklist_items,
    extract_structured_mqc_findings,
    load_affected_sidecar_entries,
    record_id_from_knowledge_path,
    refusal_overhead_tokens,
    render_stage3_repair_prompt_fitted,
    typed_record_ids,
)

_MQC_OUT: Final[int] = 250
__all_mqc_reexports = (_dedup_key, extract_open_worklist_items, extract_structured_mqc_findings)


@dataclass(frozen=True, slots=True)
class _MqcPatchCommit:
    patch: Mapping[str, Any]
    origin: _d.CallOrigin
    findings: Sequence[Any]
    round_num: int
    patch_scope: _d.PatchScope | None = None
    batch_tag: str = ""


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
    known_h = ctx.draft.history if target is not ctx.draft else ()
    _cl.sync_attached_invariant_covers(
        target, prov, allow_disposition_flip=True, known_entries=known
    )
    _cl.sync_family_member_routes(
        target,
        memory_root=ctx.cfg.memory_root,
        provenance=prov,
        allow_disposition_flip=True,
        known_history=known_h,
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
    rid = record_id_from_knowledge_path(tid)
    return bool(rid and rid.startswith("INV-") and rid not in r_ids)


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
        w = sv(p, "where")
        if w and (eid := entry_id_from_where(w, allow_handoff=True)):
            targets.add(eid)
        if pt & all_ids:
            continue
        sec, idx = sv(p, "where_section"), p.get("where_index")
        if sec in pos and (z := _cl.resolve_one_based_index(idx, lens[sec])) is not None:
            pos[sec].add(z)
        elif idx is None and w:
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


def _select_affected_committed(
    memory_root: Path,
    draft: _d.HandoffDraft,
    findings: Sequence[Any],
    *,
    sidecar_index: CommittedSidecarIndex | None = None,
    candidate_paths: Sequence[str] = (),
) -> _d.Row:
    sel = _select_affected(draft, findings)
    docs = [
        d
        for r in sorted(typed_record_ids(findings))
        if (d := _d.load_stored_record(memory_root, r))
    ]
    entries = load_affected_sidecar_entries(
        memory_root,
        findings,
        sel["history"],
        candidate_paths=candidate_paths,
        sidecar_index=sidecar_index,
    )
    return {"entries": entries, "records": docs, "history": sel["history"]}


def _bind_patch_payload(
    ctx: _rej.Stage3Inputs, patch: Mapping[str, Any], rn: int, batch_tag: str = ""
) -> _d.Row:
    raw_e = _d.as_maps(patch.get("upsert_entries"))
    raw_r = _d.as_maps(patch.get("upsert_records"))
    raw_h = _d.as_maps(patch.get("upsert_history"))
    if not (raw_e or raw_r):
        return dict(patch)
    scope = f"patch:r{rn}:{batch_tag}" if batch_tag else f"patch:r{rn}"
    be, br, bh, _ = ctx.handle_allocator.bind_item_handles(
        scope, raw_e, raw_r, raw_h, allow_new_entry_title_update=True
    )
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
    ctx.stage2.deleted_dependent_docs_by_id.update(st.stage2.deleted_dependent_docs_by_id)
    p = ctx.provenance
    p.items[:], p.disposition_flips[:] = sp.items, sp.disposition_flips
    p.deterministic_alignments[:] = sp.deterministic_alignments
    p.baseline_dispositions.update(sp.baseline_dispositions)
    p.snapshot_baseline_dispositions(st.draft.to_strict_dict())


def _bind_scoped_patch(
    st: _rej.Stage3Inputs, req: _MqcPatchCommit
) -> tuple[_d.Row | None, list[str]]:
    raw_new_ids: list[tuple[int, str]] = []
    if req.patch_scope is not None:
        raw_new_ids = [
            (idx, _d.sval(row, "id"))
            for idx, row in enumerate(_d.as_maps(req.patch.get("upsert_entries")))
            if not (_d.sval(row, "invariant_id") or _d.sval(row, "invariant"))
        ]
        if pre_errs := [
            f"unauthorized upsert_entries: {eid!r}"
            for _, eid in raw_new_ids
            if not _d._new_entry_id_authorized(eid, req.patch_scope)
        ]:
            return None, pre_errs
    try:
        bp = _bind_patch_payload(st, req.patch, req.round_num, req.batch_tag)
    except ValueError as err:
        return None, [f"patch handle binding failed: {err}"]
    if req.patch_scope is not None and raw_new_ids:
        bound_e = _d.as_maps(bp.get("upsert_entries"))
        if id_errs := [
            f"unauthorized upsert_entries: handle {raw_id!r} rebound to {bid!r}"
            for idx, raw_id in raw_new_ids
            if idx >= len(bound_e) or (bid := _d.sval(bound_e[idx], "id")) != raw_id
        ]:
            return None, id_errs
    return bp, []


def _stage_and_commit_mqc_patch(ctx: _rej.Stage3Inputs, req: _MqcPatchCommit) -> list[Any]:
    ctx.get_sidecar_index()
    sp = copy.deepcopy(ctx.provenance)
    st = replace(
        ctx,
        stage2=copy.deepcopy(ctx.stage2),
        draft=copy.deepcopy(ctx.draft),
        provenance=sp,
        allocator=copy.deepcopy(ctx.handle_allocator),
    )
    pre_len = len(sp.deterministic_alignments)
    bp, bind_errs = _bind_scoped_patch(st, req)
    if bind_errs or bp is None:
        return bind_errs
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
    ctx.get_sidecar_index()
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
    pr = render_stage3_repair_prompt_fitted(ctx.client, ctx.strip_roots, (lbl, rn, phase), payload)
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


def _entry_allowed_in_repair_scope(
    entry: Mapping[str, Any], allowed_recs: frozenset[str], allowed_hist: frozenset[str]
) -> bool:
    eid = _d.sval(entry, "id")
    if not eid:
        return False
    inv = _d.sval(entry, "invariant_id") or _d.sval(entry, "invariant")
    if not inv:
        return f"handoff:{eid}" in allowed_hist
    if inv.startswith("INV-"):
        return inv in allowed_recs
    if inv.startswith("handoff:"):
        return inv in allowed_hist
    return False


def build_repair_patch_scope(
    ctx: _rej.Stage3Inputs, bounds: tuple[frozenset[str], frozenset[str], frozenset[str]]
) -> _d.PatchScope:
    allowed_recs, allowed_hist, allowed_rejudge = bounds
    ok_e = frozenset(
        eid
        for e in ctx.draft.entries
        if (eid := _d.sval(e, "id"))
        and _entry_allowed_in_repair_scope(e, allowed_recs, allowed_hist)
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
    aff = _select_affected_committed(
        ctx.cfg.memory_root,
        ctx.draft,
        tgts,
        sidecar_index=ctx.get_sidecar_index(),
        candidate_paths=ctx.stage0.changed_files,
    )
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
    run_meta: tuple[str, int, list[Any], _d.PatchScope | None, CommittedSidecarIndex | None],
) -> None:
    label, rn, prior, patch_scope, sc_idx = run_meta
    aff = _select_affected_committed(
        ctx.cfg.memory_root,
        ctx.draft,
        batch,
        sidecar_index=sc_idx,
        candidate_paths=ctx.stage0.changed_files,
    )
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


def _run_mqc_gate(
    ctx: _rej.Stage3Inputs, *, patch_scope: _d.PatchScope | None = None, round_num: int = 1
) -> None:
    if not _mqc_blocking(mqc := _check_mqc(ctx)):
        return
    prior: list[Any] = []
    ctx.result.mqc_repair_rounds = 1
    if f := extract_structured_mqc_findings(mqc):
        lid, sr = ctx.stage0.leaf_id, ctx.strip_roots
        shell = build_stage3_repair_prompt(
            stage_label="MQC REPAIR",
            round_num=round_num,
            payload=build_mqc_repair_payload(lid, (), {}),
            strip_roots=sr,
        )
        sc_idx = ctx.get_sidecar_index()

        def _aff(sub: Sequence[Any]) -> _d.Row:
            return _select_affected_committed(
                ctx.cfg.memory_root,
                ctx.draft,
                sub,
                sidecar_index=sc_idx,
                candidate_paths=ctx.stage0.changed_files,
            )

        spec = _rej.PackedBatchSpec(
            shell,
            _MQC_OUT,
            "stage3_mqc_repair",
            "b",
            render_item=lambda it: compact_json(
                sanitize_prompt_value({"problem": it, "affected": _aff([it])}, strip_roots=sr)
            ),
            render_batch=lambda sub: build_stage3_repair_prompt(
                stage_label="MQC REPAIR",
                round_num=round_num,
                payload=build_mqc_repair_payload(lid, sub, _aff(sub), prior),
                strip_roots=sr,
            ),
            extra_overhead=lambda: refusal_overhead_tokens(prior, sr),
        )
        _rej.run_packed_batches(
            ctx.client,
            f,
            spec,
            lambda sub, lbl: _run_one_mqc_batch(
                ctx, sub, (lbl, round_num, prior, patch_scope, sc_idx)
            ),
        )
    if not _mqc_blocking(mqc := _check_mqc(ctx)):
        return
    tail = json.dumps(extract_structured_mqc_findings(mqc))[:500]
    _cfg.abort(
        _cfg.StopReason.GATE_FAILED,
        f"stage3_mqc: memory_quality_check blocking findings remain: {tail}",
    )
