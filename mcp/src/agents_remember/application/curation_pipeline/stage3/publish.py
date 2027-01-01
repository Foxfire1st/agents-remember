"""Stage 3 publication pipeline: prewrite closure, dry-run, commit, MQC, and coherence (0 regexes)."""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Mapping, Sequence
from typing import Any

from .. import config as _cfg
from .. import draft as _d
from ..draft import CallOrigin, apply_repair_patch, as_map, write_strict_handoff
from ..prompts import build_stage3_repair_prompt
from ..stage2 import closure as _cl
from ..stage2 import dependent_evidence as _de
from ..stage2 import family_history as _fh
from . import mqc as _mqc
from . import rejudge as _rej
from . import rejudge_context as _rctx
from .coherence import _run_coherence

Stage3Inputs = _rej.Stage3Inputs
Stage3Result = _rej.Stage3Result


def _try_align(ctx: Stage3Inputs, problems: Sequence[Any]) -> bool:
    aligned = _cl.align_unreanchored_moved_rows(ctx.draft, problems, ctx.provenance)
    _rej._sync_aligned_moved_outcomes(ctx, aligned)
    return bool(aligned)


def _bundle_family_facts(
    bundle: Mapping[str, Any],
) -> tuple[dict[str, _d.Row], dict[str, list[str]], dict[str, list[str]], frozenset[str]]:
    fam_cat = {
        fid: f
        for f in _d.catalog_items(bundle.get("familyCatalog"))
        if (fid := _d.sval(f, "id")).startswith("FAM-")
    }
    wl_members: dict[str, list[str]] = {}
    wl_base: dict[str, list[str]] = {}
    for w in _d.as_maps(_d.as_map(bundle.get("obligations")).get("worklistItems")):
        if w.get("kind") == "reached_family" and (fid := _d.sval(w, "subject")).startswith("FAM-"):
            if ms := _fh.stored_family_member_ids(w):
                wl_members[fid] = list(dict.fromkeys([*wl_members.get(fid, ()), *ms]))
            has_b, b_ids = _fh.base_family_member_ids(w)
            if has_b:
                wl_base[fid] = list(dict.fromkeys([*wl_base.get(fid, ()), *b_ids]))
    return fam_cat, wl_members, wl_base, _fh.bundle_guarantee_changed_families(bundle)


def _affected_family_ids(ctx: Stage3Inputs, aff: _d.Row, problems: Sequence[Any]) -> set[str]:
    msgs = [_d.sval(p, "message") for p in _d.as_maps(problems)]
    sel_h = {_d.sval(h, "subject") for h in _d.as_maps(aff.get("history"))}
    sel_r = {
        k
        for i, r in enumerate(_d.as_maps(aff.get("records")))
        for k in (_d.sval(r, "id"), _d.deterministic_record_key(r, i))
        if k
    }
    for h in ctx.draft.history:
        if (s := _d.sval(h, "subject")) and s not in sel_h and any(s in m for m in msgs):
            aff["history"].append(h)
            sel_h.add(s)
    for i, r in enumerate(ctx.draft.records):
        rid = _d.sval(r, "id") or _d.deterministic_record_key(r, i)
        if rid and rid not in sel_r and any(rid in m for m in msgs):
            aff["records"].append(r)
            sel_r.add(rid)
    fam_ids = {s for s in (*sel_h, *sel_r) if s.startswith("FAM-")}
    fam_ids.update(
        v
        for p in _d.as_maps(problems)
        for k in ("target_id", "subject", "item", "itemId")
        if (v := _d.sval(p, k)).startswith("FAM-")
    )
    return fam_ids


def _build_stored_family_info(
    ctx: Stage3Inputs,
    fid: str,
    cat_doc: Mapping[str, Any],
    wl_members: Sequence[str] = (),
    wl_base_members: Sequence[str] | None = None,
) -> _d.Row | None:
    stored = _d.load_stored_record(ctx.cfg.memory_root, fid) or {}
    s_members = _fh.stored_family_member_ids({"members": stored.get("members") or ()}) or (
        _fh.stored_family_member_ids({"members": cat_doc.get("members") or ()})
    )
    has_cat_base, cat_base = _fh.base_family_member_ids(cat_doc)
    has_base = has_cat_base or wl_base_members is not None
    base_members = cat_base if has_cat_base else list(wl_base_members or ())
    has_repl, d_members = _fh.proposed_family_member_replacement(fid, ctx.draft.records)
    if has_repl:
        effective_base = base_members if has_base else s_members
        req_members = list(dict.fromkeys([*effective_base, *d_members]))
    else:
        req_members = list(dict.fromkeys([*s_members, *base_members, *wl_members]))
    rev = (
        stored.get("revision")
        if _fh._is_int(stored.get("revision"))
        else (cat_doc.get("revision") if _fh._is_int(cat_doc.get("revision")) else None)
    )
    if not (s_members or req_members or rev is not None):
        return None
    info: _d.Row = {
        "id": fid,
        "revision": rev,
        "members": s_members,
        "required_members": req_members,
    }
    if has_base:
        info["base_members"] = base_members
    if g := _d.sval(stored, "guarantee") or _d.sval(cat_doc, "guarantee"):
        info["guarantee"] = g
    if rts := stored.get("routes") or cat_doc.get("routes"):
        info["routes"] = list(rts)
    return info


def _select_writer_repair_context(
    ctx: Stage3Inputs, problems: Sequence[Any]
) -> tuple[_d.Row, dict[str, _d.Row], dict[str, _d.Row]]:
    aff = _mqc._select_affected(ctx.draft, problems)
    fam_ids = _affected_family_ids(ctx, aff, problems)
    if not fam_ids:
        return aff, {}, {}
    bundle = ctx.stage1.post_stage1_bundle or ctx.stage0.bundle
    fam_cat, wl_members, wl_base, gchanged = _bundle_family_facts(bundle)
    prior_all = _fh.load_prior_leaf_changed_families(
        ctx.cfg.memory_root, ctx.stage0.leaf_id, guarantee_changed_fids=gchanged
    )
    stored_fams: dict[str, _d.Row] = {}
    prior_for_fams: dict[str, _d.Row] = {}
    for fid in sorted(fam_ids):
        if info := _build_stored_family_info(
            ctx, fid, fam_cat.get(fid) or {}, wl_members.get(fid, ()), wl_base.get(fid)
        ):
            stored_fams[fid] = info
        if fid in prior_all:
            prior_for_fams[fid] = prior_all[fid]
    return aff, stored_fams, prior_for_fams


def _prior_member_revisions_current(
    ctx: Stage3Inputs,
    prior: Mapping[str, Any],
    expected: set[str],
    mutated_invs: set[str],
) -> bool:
    if expected & mutated_invs:
        return False
    ex_revs = _d.as_map(prior.get("_examined_revisions"))
    for mid in expected:
        mrev = ex_revs.get(mid)
        if not _fh._is_int(mrev):
            return False
        stored_inv = _d.load_stored_record(ctx.cfg.memory_root, mid)
        if (
            stored_inv is None
            or not _fh._is_int(cur_rev := stored_inv.get("revision"))
            or cur_rev != mrev
        ):
            return False
    return True


def _try_carry_forward_family_row(
    ctx: Stage3Inputs,
    row: dict[str, Any],
    fam_ctx: tuple[Mapping[str, _d.Row], Mapping[str, _d.Row], set[str], set[str]],
) -> None:
    stored_fams, prior_fams, mutated_fams, mutated_invs = fam_ctx
    subj = _d.sval(row, "subject")
    if (
        not subj.startswith("FAM-")
        or _d.sval(row, "disposition") != "changed"
        or row.get("examined")
        or subj in mutated_fams
    ):
        return
    prior = prior_fams.get(subj)
    stored = _d.load_stored_record(ctx.cfg.memory_root, subj) if prior is not None else None
    if prior is None or stored is None or not _fh._is_int(stored_rev := stored.get("revision")):
        return
    peff = _d.sval(prior, "effect")
    prev = prior.get("revision")
    if not peff or not _fh._is_int(prev) or prev != stored_rev or _d.sval(row, "effect") != peff:
        return
    expected = set(stored_fams.get(subj, {}).get("required_members") or ()) | set(
        _fh.stored_family_member_ids(stored)
    )
    prior_ex = list(
        dict.fromkeys(str(x).strip() for x in (prior.get("examined") or ()) if str(x).strip())
    )
    if not expected or set(prior_ex) != expected:
        return
    if not _prior_member_revisions_current(ctx, prior, expected, mutated_invs):
        return
    row["examined"] = prior_ex
    ctx.provenance.deterministic_alignments.append(
        {
            "kind": "carry_forward_family_examined",
            "subject": subj,
            "revision": stored_rev,
            "members": prior_ex,
        }
    )


_ENTRY_MEANING_KEYS = frozenset(
    {
        "statement",
        "scope",
        "scope_updates",
        "applicability",
        "conditions",
        "exclusions",
        "supersedes",
        "status",
    }
)


def _entry_changes_invariant_meaning(entry: Mapping[str, Any]) -> bool:
    if any(entry.get(k) is not None for k in _ENTRY_MEANING_KEYS):
        return True
    flds = _d.as_map(entry.get("fields"))
    return any(flds.get(k) is not None for k in _ENTRY_MEANING_KEYS)


def _carry_forward_restated_family_examined(
    ctx: Stage3Inputs,
    bound: _d.Row,
    stored_fams: Mapping[str, _d.Row],
    prior_fams: Mapping[str, _d.Row],
    requested_rejudgments: Sequence[Mapping[str, Any]] = (),
) -> None:
    raw_hist = bound.get("upsert_history")
    if not isinstance(raw_hist, list) or not prior_fams:
        return
    all_recs = (*ctx.draft.records, *_d.as_maps(bound.get("upsert_records")))
    mutated_fams = {rid for r in all_recs if (rid := _d.sval(r, "id")).startswith("FAM-")}
    mutated_invs = {rid for r in all_recs if (rid := _d.sval(r, "id")).startswith("INV-")}
    rm_entries = {
        x.strip() for x in (bound.get("remove_entry_ids") or ()) if isinstance(x, str) and x.strip()
    }
    up_entries = _d.as_maps(bound.get("upsert_entries"))
    over_entries = {k for e in up_entries if (k := _d.sval(e, "id"))}
    all_entries = (
        *(e for e in ctx.draft.entries if _d.sval(e, "id") not in (rm_entries | over_entries)),
        *up_entries,
    )
    mutated_invs.update(
        iid
        for e in all_entries
        if (iid := _d.sval(e, "invariant_id") or _d.sval(e, "invariant")).startswith("INV-")
        and _entry_changes_invariant_meaning(e)
    )
    all_rejudges = (
        *_d.as_maps(bound.get("request_fresh_rejudgment_subjects")),
        *_d.as_maps(requested_rejudgments),
    )
    mutated_invs.update(
        subj for r in all_rejudges if (subj := _d.sval(r, "subject")).startswith("INV-")
    )
    fam_ctx = (stored_fams, prior_fams, mutated_fams, mutated_invs)
    for row in raw_hist:
        if isinstance(row, dict):
            _try_carry_forward_family_row(ctx, row, fam_ctx)


def _run_writer_repair_round(ctx: Stage3Inputs, problems: Sequence[Any], rn: int) -> list[str]:
    aff, stored_fams, prior_fams = _select_writer_repair_context(ctx, problems)
    sh_ctx: dict[str, Any] = {"leaf_id": ctx.stage0.leaf_id}
    if stored_fams:
        sh_ctx["stored_families"] = stored_fams
    if prior_fams:
        sh_ctx["prior_leaf_changed_rows"] = {
            fid: _fh.public_prior_family_row(row) for fid, row in sorted(prior_fams.items())
        }
    pay: dict[str, Any] = {
        "context": sh_ctx,
        "problems": list(problems),
        "affected": aff,
    }
    call, patch, pre = None, {}, ["missing repair patch"]
    seen_shas: set[str] = set()
    seen_errs: set[tuple[str, ...]] = set()
    for att in (1, 2):
        phase = "stage3_writer_repair" if att == 1 else "stage3_writer_repair_reask"
        pr = build_stage3_repair_prompt(
            stage_label="WRITER REFUSAL REPAIR",
            round_num=rn,
            payload=pay,
            strip_roots=ctx.strip_roots,
        )
        pr_sha = hashlib.sha256(pr.encode("utf-8")).hexdigest()
        if pr_sha in seen_shas:
            break
        seen_shas.add(pr_sha)
        call = ctx.client.call_json(
            phase=phase, slice_label=f"r{rn}_a{att}", user_prompt=pr, use_shared_prefix=False
        )
        patch = dict(as_map(call.parsed_json))
        owned = _rctx.collect_stage3_owned_map(ctx, patch)
        bounds = _de.stage3_dep_removal_bounds(ctx)
        pre = _mqc._validate_patch_pre(patch, ctx.draft, owned_by_subject=owned, dep_bounds=bounds)
        if not pre:
            break
        err_key = tuple(pre)
        if err_key in seen_errs:
            break
        seen_errs.add(err_key)
        pay["previous_patch_errors"] = pre
    if pre or call is None:
        return pre
    try:
        bound = _mqc._bind_patch_payload(ctx, patch, rn)
    except ValueError as err:
        return [f"patch handle binding failed: {err}"]
    orig = CallOrigin(call.call_id, call.phase, call.prompt_sha256, call.reasoning_text)
    snap, psnap = copy.deepcopy(ctx.draft), copy.deepcopy(ctx.provenance)
    _carry_forward_restated_family_examined(ctx, bound, stored_fams, prior_fams)
    res = apply_repair_patch(ctx.draft, bound, ctx.provenance, orig)
    if not res.applied:
        ctx.draft.replace_from(snap)
        ctx.provenance = psnap
        return list(res.schema_errors)
    _rej._execute_rejudgments(ctx, res.requested_rejudgments, rn)
    _mqc._run_prewrite_alignments(ctx, ctx.draft)
    ctx.provenance.snapshot_baseline_dispositions(ctx.draft.to_strict_dict())
    return []


def _commit_with_bounded_repair(ctx: Stage3Inputs) -> None:
    hp = ctx.cfg.out_dir / "handoff.json"
    ctx.provenance.snapshot_baseline_dispositions(ctx.draft.to_strict_dict())
    ok, probs = _rej.commit_draft_with_align(ctx, ctx.draft, hp)
    if ok:
        return
    ctx.result.writer_repair_rounds = 1
    if patch_errs := _run_writer_repair_round(ctx, probs, 1):
        msg = f"stage3_publish: writer repair patch invalid: {'; '.join(patch_errs)}"
        _cfg.abort(_cfg.StopReason.LLM_SCHEMA_INVALID, msg)
    ok2, _ = _rej.commit_draft_with_align(ctx, ctx.draft, hp)
    if ok2:
        return
    _cfg.abort(
        _cfg.StopReason.GATE_FAILED,
        f"stage3_publish: write_handoff refused commit: {ctx.result.commit}",
    )


def _run_pre_coherence_kic(ctx: Stage3Inputs) -> None:
    kic = ctx.bridge.knowledge_integrity_check()
    ctx.result.kic = kic
    refusals = int(kic.get("refusalCount") or 0)
    ok = bool(kic.get("ok")) and refusals == 0
    _cfg.emit_pipeline_event(
        getattr(ctx.cfg, "event_sink", None),
        "gate_checked",
        gate="knowledge_integrity_check",
        ok=ok,
        refusals=refusals,
        reports=int(kic.get("reportCount") or 0),
    )
    if not ok:
        _cfg.abort(
            _cfg.StopReason.GATE_FAILED,
            f"stage3_kic: pre-coherence knowledge_integrity_check failed (refusals={refusals}): {kic}",
        )


def run_stage3(ctx: Stage3Inputs) -> Stage3Result:
    _mqc._run_prewrite_alignments(ctx, ctx.draft)
    _de.guard_outgoing_draft_dependent_removals(ctx, ctx.draft)
    hp = ctx.cfg.out_dir / "handoff.json"
    write_strict_handoff(hp, ctx.draft, ctx.provenance, ctx.logged_ids)
    dry = ctx.bridge.write_handoff(hp, commit=False)
    ctx.result.dry_run = dry
    if not (dry.get("ok") and dry.get("state") in ("planned", "written")):
        _cl.cleanup_superseded_same_file_hunks(
            ctx.draft, dry, ctx.stage2.same_file_entry_ids, ctx.provenance
        )
        _try_align(ctx, _rej._extract_reply_problems(dry))
    _commit_with_bounded_repair(ctx)
    _rej._refresh_route_index(ctx)
    _mqc._run_mqc_gate(ctx)
    _run_pre_coherence_kic(ctx)
    _run_coherence(ctx)
    ctx.result.allocator_state = ctx.handle_allocator.to_state()
    return ctx.result
