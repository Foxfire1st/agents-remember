"""Stage 2B: typed family, membership, dependent, and generic record triage (0 regexes, 0 writes)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agents_remember.application.knowledge_worklist.route_conditions import family_of
from agents_remember.models.knowledge.effect import ADMITTED_EFFECT_LABELS
from agents_remember.models.knowledge_files import history as _hist

from .. import batching as _batch
from .. import config as _cfg
from .. import draft as _d
from .. import prompts as _pr
from . import closure as _cl
from . import dependent_evidence as _de
from . import dependent_removal as _dr
from . import dtos as _dtos
from . import family_history as _fh
from .candidate_briefs import build_family_candidate_briefs, record_brief_telemetry
from .family_history import load_prior_leaf_changed_families

if TYPE_CHECKING:
    from .knowledge import Stage2Inputs, Stage2Result

_FAMILY_DISPS = frozenset(_pr.LEAF_FAMILY_DISPOSITIONS)
_MEM_DISPS = frozenset(_hist.MEMBERSHIP_DISPOSITIONS)
_REC_DISPS = frozenset(_hist.RECORD_DISPOSITIONS)
_RECONSIDER_DISPS = frozenset(_hist.RECONSIDER_DISPOSITIONS)
_EFFECT_SET = frozenset(ADMITTED_EFFECT_LABELS)
_CONFIRM_EFFECT_SET = _EFFECT_SET - frozenset({"retire"})
_GENERIC_KINDS = frozenset(
    {"weakness_anchor", "touched_record", "reconsideration_candidate"}
) | frozenset({"link_target", "planned_untouched", "consolidation_target"})


def _is_retired(doc: Mapping[str, Any]) -> bool:
    return _d.sval(doc, "state").lower() == "retired" or _d.sval(doc, "status").lower() == "retired"


def _emit2b(
    inp: Stage2Inputs,
    scope: str,
    recs: list[_d.Row],
    hrows: list[_d.Row],
    call: _batch.CallRecord,
) -> None:
    alloc = inp.allocator or _dtos.LocalHandleAllocator.from_draft(inp.draft, run_tag="s2b")
    _, bound_r, bound_h, _ = alloc.bind_item_handles(scope, [], recs, hrows)
    orig = _d.CallOrigin(call.call_id, call.phase, call.prompt_sha256, call.reasoning_text)
    _d.register_emitted(inp.draft, inp.provenance, _d.EmittedBatch([], bound_r, bound_h), orig)


def _prep_recs_for_validation(
    recs: Sequence[_d.Row], *, default_id: str = "", default_kind: str = ""
) -> list[_d.Row]:
    out: list[_d.Row] = []
    for i, r in enumerate(recs):
        c = dict(r)
        rid = _d.sval(c, "id") or default_id
        if rid and not c.get("id"):
            c["id"] = rid
        if not c.get("key"):
            c["key"] = rid or f"rec-{i}"
        if default_kind and not c.get("kind"):
            c["kind"] = default_kind
        if isinstance(f := c.get("fields"), Mapping) and "stands_on_patch" in f:
            c["fields"] = {k: v for k, v in f.items() if k != "stands_on_patch"}
        out.append(c)
    return out


def _check_membership(
    bag: _dtos.ProblemBag, disp: str, hrow: Mapping[str, Any] | None, recs: list[_d.Row]
) -> str | None:
    if disp == "assigned":
        if hrow is not None or not recs:
            msg = "assigned needs FAM-* record + null row"
            bag.add("invalid_assigned_membership", msg, sec="records")
        else:
            prepped = _prep_recs_for_validation(recs, default_kind="family")
            bag.extend(_dtos.validate_handoff_payload_problems([], prepped, []))
    elif disp in _MEM_DISPS:
        if hrow is None or _d.sval(hrow, "disposition") != disp:
            bag.add("missing_membership_row", "requires matching membership history_row")
        else:
            if hrow.get("covers"):
                bag.add("membership_forbids_covers", "membership row forbids covers", "covers")
            norm = _cl.normalize_history_row_for_handoff({**dict(hrow), "subject": bag.target})
            prepped = _prep_recs_for_validation(recs, default_kind="family")
            bag.extend(_dtos.validate_handoff_payload_problems([], prepped, [norm]))
    else:
        bag.add("invalid_membership_disposition", f"expected assigned or {sorted(_MEM_DISPS)}")
    return bag.format()


_stored_family_member_ids = _fh.stored_family_member_ids


def _check_map_list(bag: _dtos.ProblemBag, ans: Mapping[str, Any], name: str) -> bool:
    raw = ans.get(name)
    if raw is not None and (
        not isinstance(raw, list) or any(not isinstance(x, Mapping) for x in raw)
    ):
        sec = "records" if name == "records" else "history"
        bag.add(f"invalid_{name}_shape", f"{name} must be a list of objects", name, sec=sec)
        return False
    return True


def _proposed_family_members(tid: str, recs: Sequence[_d.Row]) -> list[str]:
    out: list[str] = []
    for r in recs:
        if _d.sval(r, "id") == tid and _d.sval(r, "kind") in ("", "family"):
            out.extend(_fh.stored_family_member_ids(_d.as_map(r.get("fields"))))
    return out


def _check_family_row(
    bag: _dtos.ProblemBag,
    item: Mapping[str, Any],
    head: tuple[str, str],
    hrow: Mapping[str, Any],
    recs: Sequence[_d.Row],
) -> None:
    tid, disp = head
    if (hs := _d.sval(hrow, "subject")) and hs != tid:
        bag.add("family_subject_mismatch", f"row subject {hs!r} != {tid!r}", "subject")
    if (hd := _d.sval(hrow, "disposition")) and hd != disp:
        bag.add("family_disposition_mismatch", f"row disposition {hd!r} != {disp!r}")
    examined = {s for x in (hrow.get("examined") or ()) if (s := str(x).strip())}
    if any(x.startswith("handoff:") for x in examined):
        bag.add("handoff_in_examined", "examined[] forbids handoff:*", "examined")
    req = [
        *(
            item.get("required_members")
            or _fh.stored_family_member_ids(_d.as_map(item.get("family")))
        ),
        *_proposed_family_members(tid, recs),
    ]
    if missing := sorted(set(req) - examined):
        bag.add("incomplete_family_examined", f"examined[] missing {missing}", "examined")
    bag.extend(_dtos.validate_because_problems(hrow, subject=tid))


def _validate_family_reply(item: Mapping[str, Any], ans: Mapping[str, Any]) -> str | None:
    tid, disp = _d.sval(item, "id"), _d.sval(ans, "disposition")
    bag = _dtos.ProblemBag(tid, "history")
    if not _check_map_list(bag, ans, "records"):
        return bag.format()
    hrow = ans.get("history_row") if isinstance(ans.get("history_row"), Mapping) else None
    recs = _d.as_maps(ans.get("records"))
    _dr.check_forbidden_record_removes(bag, recs)
    if tid.startswith(("handoff:", "membership:")):
        return _check_membership(bag, disp, hrow, recs)
    if disp not in _FAMILY_DISPS:
        bag.add("invalid_family_disposition", f"bad disposition {disp!r}")
    prior = _d.as_map(item.get("prior_leaf_changed_row"))
    if (
        _d.sval(prior, "disposition") == "changed"
        and disp in _FAMILY_DISPS
        and disp not in ("changed", "retired")
    ):
        peff = _d.sval(prior, "effect") or "clarify"
        bag.add(
            "prior_changed_family_cannot_downgrade",
            f"{tid} has an unlanded governing changed row (effect={peff!r}); "
            f"cannot downgrade to {disp!r} — emit disposition='changed' with effect={peff!r} "
            "(with records:[] if unchanged, or an updated FAM-* record if changed again) or 'retired'",
        )
    if disp == "no_impact" and recs:
        bag.add(
            "no_impact_forbids_records",
            "no_impact leaves FAM-* unchanged; set records:[] (or use disposition='changed' + effect with a fields object)",
            sec="records",
        )
    if disp == "changed":
        _fh.check_changed_family_record(bag, item, tid, hrow, recs)
    if hrow is None:
        bag.add("missing_family_history_row", "FAM-* needs history_row")
    else:
        _check_family_row(bag, item, (tid, disp), hrow, recs)
    if not bag.items and hrow is not None:
        norm = _cl.normalize_history_row_for_handoff(
            {**dict(hrow), "subject": tid, "disposition": disp}
        )
        if disp != "changed":
            norm.pop("effect", None)
        prepped = _prep_recs_for_validation(recs, default_id=tid, default_kind="family")
        bag.extend(_dtos.validate_handoff_payload_problems([], prepped, [norm]))
    return bag.format()


def _check_dependent_row(
    bag: _dtos.ProblemBag,
    act: str,
    rec: Mapping[str, Any] | None,
    hrow: Mapping[str, Any] | None,
    req_disp: _dr.RequiredDisposition,
) -> None:
    dep_id = bag.target
    if hrow is None:
        bag.add(
            "missing_dependent_history",
            f"{act!r} requires a non-null singular 'history_row' JSON object "
            f"({{'subject':'{dep_id}','disposition':'changed'|'no_impact'|'retired'|'deferred'|'re_deferred',"
            "'effect':'<if changed|retired>','reason':'...'}}); NEVER null or plural 'history_rows'",
        )
        return
    if (raw_subj := _d.sval(hrow, "subject")) and raw_subj != dep_id:
        bag.add(
            "conflicting_dependent_subject",
            f"history_row.subject {raw_subj!r} conflicts with target {dep_id!r}",
            "subject",
        )
    disp, eff = _d.sval(hrow, "disposition"), _d.sval(hrow, "effect")
    if req_disp is _dr.RequiredDisposition.RETIRED:
        if disp != "retired" or eff != "retire":
            bag.add("dependent_retire_requires_retire", "retire needs retired+retire", "effect")
    elif req_disp is _dr.RequiredDisposition.DEFERRED_OR_RE_DEFERRED:
        if disp not in ("deferred", "re_deferred") or eff:
            bag.add("dependent_redefer_requires_deferred", "redefer forbids effect", "effect")
    elif req_disp is _dr.RequiredDisposition.CHANGED or rec is not None:
        if disp != "changed" or eff not in _CONFIRM_EFFECT_SET:
            bag.add(
                "dependent_confirm_requires_changed",
                "confirm+record needs changed + non-retire effect",
                "effect",
            )
    elif disp != "no_impact" or eff:
        bag.add(
            "mismatched_dependent_row",
            f"confirm without record requires disposition='no_impact' with no effect, got {disp!r}",
            "disposition",
        )
    bag.extend(_dtos.validate_because_problems(hrow, subject=dep_id))


def _check_dependent_record_input(
    bag: _dtos.ProblemBag,
    act_str: str,
    ans: Mapping[str, Any],
    decision: _dr.DependentActionDecision,
) -> Mapping[str, Any] | None:
    dep_id, raw_rec = bag.target, ans.get("record")
    if decision.emit_remove and "record" not in ans:
        bag.add(
            "retire_requires_explicit_null_record",
            "retire requires explicit record=null",
            sec="records",
        )
    if decision.require_record_null and raw_rec is not None:
        code = "retire_forbids_record" if decision.emit_remove else "skip_forbids_record"
        bag.add(code, f"{act_str!r} requires record=null", sec="records")
    if raw_rec is not None and not isinstance(raw_rec, Mapping):
        bag.add("invalid_dependent_record_shape", "record must be null or object", sec="records")
        return None
    rec = raw_rec if isinstance(raw_rec, Mapping) else None
    if not decision.emit_remove and rec is not None and _dr.has_spoofed_remove(rec):
        bag.add(
            "spoofed_dependent_remove",
            f"model-supplied 'remove' key on {dep_id} is forbidden",
            sec="records",
        )
    if decision.require_record_present and rec is None:
        bag.add(
            "stale_dependent_requires_record",
            f"confirm on stale/edited {dep_id} requires a non-null 'record' object "
            "({'id':...,'key':...,'kind':'dependent','fields':{'document':...,'confirmed':{'statement':'...'},"
            "'stands_on_patch':{'keep_unchanged':true}}}) AND history_row with disposition='changed'+effect",
            sec="records",
        )
    return rec


def _validate_dependent_reply(item: Mapping[str, Any], ans: Mapping[str, Any]) -> str | None:
    dep_id, act_str = _d.sval(item, "id"), _d.sval(ans, "action")
    bag = _dtos.ProblemBag(dep_id, "history")
    try:
        act = _dr.DependentAction(act_str)
    except ValueError:
        bag.add("invalid_dependent_action", f"bad action {act_str!r}")
        return bag.format()
    obs = _dr.item_action_obs(item, act)
    decision = _dr.decide_dependent_action(obs)
    if not decision.valid:
        bag.add(
            decision.reason_code,
            _dr.dependent_action_error_message(dep_id, obs, decision.reason_code),
        )
        return bag.format()
    raw_hrow = ans.get("history_row")
    rec = _check_dependent_record_input(bag, act_str, ans, decision)
    if act is _dr.DependentAction.SKIP_DEFERRED_UNEDITED:
        if raw_hrow is not None:
            bag.add("skip_forbids_history_row", "skip_deferred_unedited requires history_row=null")
        return bag.format()
    hrow = raw_hrow if isinstance(raw_hrow, Mapping) else None
    _check_dependent_row(bag, act_str, rec, hrow, decision.required_disposition)
    if rec is not None and not decision.require_record_null:
        bag.extend(
            _dtos.validate_stands_on_patch_problems(
                rec, _d.as_maps(item.get("existing_stands_on")), dep_id=dep_id
            )
        )
    if not bag.items and hrow is not None:
        norm_h = _cl.normalize_history_row_for_handoff({**dict(hrow), "subject": dep_id})
        recs_in = (
            [_dr.canonical_dependent_removal(dep_id)]
            if decision.emit_remove
            else (
                _prep_recs_for_validation([dict(rec)], default_id=dep_id, default_kind="dependent")
                if rec is not None
                else []
            )
        )
        bag.extend(_dtos.validate_handoff_payload_problems([], recs_in, [norm_h]))
    return bag.format()


def _norm_gen_subj(raw: str, allowed: str) -> str:
    s = raw.strip()
    return allowed if (s == f"weakness:{allowed}" and allowed.startswith("WKN-")) else s


def _check_generic_row(bag: _dtos.ProblemBag, r: _d.Row, i: int, allowed: str) -> None:
    subj, disp = _norm_gen_subj(_d.sval(r, "subject"), allowed), _d.sval(r, "disposition")
    if subj != allowed:
        bag.add("subject_mismatch", f"subject {subj!r} != {allowed!r}", idx=i)
    elif subj.startswith("reconsider:"):
        if disp not in _RECONSIDER_DISPS:
            bag.add("invalid_reconsider_disposition", f"bad disposition {disp!r}", idx=i)
    elif subj.partition("-")[0] in _hist.RECORD_ROW_PREFIXES:
        if disp not in _REC_DISPS or (disp == "deferred" and not subj.startswith("DPD-")):
            bag.add("invalid_record_disposition", f"bad disposition {disp!r}", idx=i)
        elif disp == "changed" and _d.sval(r, "effect") not in _EFFECT_SET:
            bag.add("missing_effect", "changed requires effect", "effect", i)
    bag.extend(_dtos.validate_because_problems(r, subject=subj, index=i))


def _validate_generic_reply(item: Mapping[str, Any], ans: Mapping[str, Any]) -> str | None:
    allowed = _d.sval(item, "subject") or _d.sval(item, "id")
    bag = _dtos.ProblemBag(allowed, "history")
    _check_map_list(bag, ans, "history_rows")
    _check_map_list(bag, ans, "records")
    hrows, recs = _d.as_maps(ans.get("history_rows")), _d.as_maps(ans.get("records"))
    if allowed.startswith("reconsider:") and not hrows:
        bag.add("missing_reconsider_row", "requires history row")
    _dr.check_forbidden_record_removes(bag, recs)
    for i, r in enumerate(hrows):
        _check_generic_row(bag, r, i, allowed)
        if allowed.startswith("DPD-") and (
            _d.sval(r, "disposition") == "retired" or _d.sval(r, "effect") == "retire"
        ):
            bag.add(
                "mismatched_retired_dependent_row",
                f"generic reply cannot emit retired row for {allowed}",
                "disposition",
                i,
            )
    if not bag.items:
        norm_h = [
            _cl.normalize_history_row_for_handoff(
                {**h, "subject": _norm_gen_subj(_d.sval(h, "subject"), allowed)}
            )
            for h in hrows
        ]
        bag.extend(
            _dtos.validate_handoff_payload_problems([], _prep_recs_for_validation(recs), norm_h)
        )
    return bag.format()


def _load_existing_stands_on(memory_root: Path, dep_id: str) -> list[_d.Row]:
    doc = _d.load_stored_record(memory_root, dep_id) or {}
    return [_cl._strip_link(it) for it in _d.as_maps(doc.get("stands_on"))]


def _disk_spillover_families(memory_root: Path, active: set[str]) -> list[_d.Row]:
    fdir = memory_root / "knowledge" / "families"
    if not active or not fdir.is_dir():
        return []
    out: list[_d.Row] = []
    for p in sorted(fdir.glob("FAM-*.json")):
        doc = _d.read_json_dict(p)
        if _d.sval(doc, "id") and (set(_stored_family_member_ids(doc)) & active):
            out.append(doc)
    return out


def _proposal_summary(entry: Mapping[str, Any]) -> _d.Row:
    return {
        "id": _d.sval(entry, "id"),
        "title": _d.sval(entry, "title"),
        "statement": _d.sval(entry, "statement"),
        "scope": dict(_d.as_map(entry.get("scope"))),
        "target_paths": sorted(
            {p for t in _d.as_maps(entry.get("target")) if (p := _d.sval(t, "path"))}
        ),
    }


def _merge_family_entry(
    by_id: dict[str, _d.Row],
    fid: str,
    kind: str,
    req_members: list[str],
    facts: Mapping[str, Any],
) -> None:
    if fid not in by_id:
        by_id[fid] = {
            "id": fid,
            "kind": kind,
            "required_members": list(dict.fromkeys(req_members)),
            "facts": dict(facts),
        }
        return
    ex = by_id[fid]
    ex["required_members"] = list(dict.fromkeys([*ex.get("required_members", ()), *req_members]))
    if kind == "family_route_condition":
        conds = list(ex.get("route_conditions") or ())
        conds.append(dict(facts))
        ex["route_conditions"] = conds
    else:
        ex["facts"] = {**dict(facts), **dict(_d.as_map(ex.get("facts")))}


def _collect_wl_families(
    wl: Sequence[_d.Row],
    cat_by_id: Mapping[str, _d.Row],
    fam_by_id: dict[str, _d.Row],
    unassigned: dict[str, _d.Row],
) -> None:
    for w in wl:
        if w.get("satisfiedBy"):
            continue
        k, s = _d.sval(w, "kind"), _d.sval(w, "subject")
        if not s:
            continue
        if k in ("reached_family", "family_route_condition"):
            fid = family_of(s) if "#" in s else s
            f = _d.as_map(w.get("facts"))
            req_m = list(
                dict.fromkeys(
                    [
                        *_stored_family_member_ids(w),
                        *_stored_family_member_ids(cat_by_id.get(fid) or {}),
                    ]
                )
            )
            _merge_family_entry(fam_by_id, fid, k, req_m, f)
            if k == "family_route_condition" and "route_conditions" not in fam_by_id[fid]:
                fam_by_id[fid]["route_conditions"] = [dict(f)]
        elif k == "unassigned_invariant" and s not in unassigned:
            unassigned[s] = {"id": s, "kind": k, "facts": dict(_d.as_map(w.get("facts")))}


def _active_family_briefs(inp: Stage2Inputs, res: Stage2Result) -> list[_d.Row]:
    fam_cat = [
        f
        for f in _d.catalog_items(inp.bundle.get("familyCatalog"))
        if f.get("id") and not _is_retired(f)
    ]
    active = set(res.invariant_outcomes) | res.same_file_flagged
    return build_family_candidate_briefs(fam_cat, active_inv_ids=sorted(active))


def _collect_family_items(
    inp: Stage2Inputs, res: Stage2Result, wl: Sequence[_d.Row]
) -> list[_d.Row]:
    all_cat = [f for f in _d.catalog_items(inp.bundle.get("familyCatalog")) if f.get("id")]
    fam_cat = [f for f in all_cat if not _is_retired(f)]
    active = set(res.invariant_outcomes) | res.same_file_flagged
    fam_by_id, unassigned = dict[str, _d.Row](), dict[str, _d.Row]()
    _collect_wl_families(wl, {_d.sval(f, "id"): f for f in all_cat}, fam_by_id, unassigned)
    for fam in (*fam_cat, *_disk_spillover_families(inp.cfg.memory_root, active)):
        if (fid := _d.sval(fam, "id")) and fid not in fam_by_id:
            _merge_family_entry(
                fam_by_id, fid, "reached_family", _stored_family_member_ids(fam), fam
            )
    gchanged = _fh.bundle_guarantee_changed_families(inp.bundle)
    prior_changed = load_prior_leaf_changed_families(
        inp.cfg.memory_root, inp.stage0.leaf_id, guarantee_changed_fids=gchanged
    )
    for fid, fam_item in fam_by_id.items():
        if fid not in prior_changed:
            continue
        fam_item["prior_leaf_changed_row"] = _fh.public_prior_family_row(prior_changed[fid])
        if stored := _d.load_stored_record(inp.cfg.memory_root, fid):
            fam_item["required_members"] = list(
                dict.fromkeys(
                    [*fam_item.get("required_members", ()), *_stored_family_member_ids(stored)]
                )
            )
            if isinstance(rev := stored.get("revision"), int):
                fam_item["stored_revision"] = rev
    for e in inp.draft.entries:
        if not e.get("invariant_id") and (eid := _d.sval(e, "id")):
            hid = f"handoff:{eid}"
            unassigned.setdefault(hid, {"id": hid, "kind": "unassigned_invariant"})
            unassigned[hid].setdefault("proposal", _proposal_summary(e))
    return [*fam_by_id.values(), *unassigned.values()]


def _run_families(
    inp: Stage2Inputs,
    res: Stage2Result,
    wl: Sequence[_d.Row],
    pctx: _pr.StagePromptContext,
    run_b: Callable[..., Any],
) -> None:
    items, briefs = _collect_family_items(inp, res, wl), _active_family_briefs(inp, res)
    record_brief_telemetry(
        res, briefs, kind="families", event_sink=getattr(inp.cfg, "event_sink", None)
    )
    mem, fctx = inp.cfg.memory_root, replace(pctx, family_briefs=briefs)
    for item, ans, call in run_b(inp, "families", items, fctx, (_validate_family_reply,)):
        tid, disp = str(item["id"]), _d.sval(ans, "disposition")
        recs = [
            _cl.sanitize_record_for_store(r, mem, default_kind="family")
            for r in _d.as_maps(ans.get("records"))
        ]
        hrows: list[_d.Row] = []
        if isinstance(hrow := ans.get("history_row"), Mapping):
            ch = _cl.normalize_history_row_for_handoff(
                {**dict(hrow), "subject": tid, "disposition": disp}
            )
            if tid.startswith("FAM-") and disp != "changed" and "effect" in ch:
                ch.pop("effect", None)
                al = {"kind": "strip_family_non_changed_effect", "subject": tid}
                inp.provenance.deterministic_alignments.append(al)
            hrows.append(ch)
        _emit2b(inp, f"fam:{tid}", recs, hrows, call)
        res.family_outcomes[tid] = {"disposition": disp, "call_id": call.call_id}


def _dep_ws(inp: Stage2Inputs) -> _de.DependentWorkspaceInputs:
    return _de.DependentWorkspaceInputs(
        inp.cfg.code_root,
        inp.cfg.memory_root,
        inp.stage0.base_commit,
        inp.stage0.file_diffs,
        inp.bundle,
        inp.stage0.changed_files,
        contract_path=inp.cfg.contract_path,
    )


def _collect_dependent_items(inp: Stage2Inputs, wl: Sequence[_d.Row]) -> list[_d.Row]:
    return _de.collect_dependent_candidates(_dep_ws(inp), wl, _load_existing_stands_on)


def _run_dependents(
    inp: Stage2Inputs,
    res: Stage2Result,
    wl: Sequence[_d.Row],
    pctx: _pr.StagePromptContext,
    run_b: Callable[..., Any],
) -> None:
    items, lid, ws = _collect_dependent_items(inp, wl), inp.stage0.leaf_id, _dep_ws(inp)
    for item, ans, call in run_b(inp, "dependents", items, pctx, (_validate_dependent_reply,)):
        did, act_str = str(item["id"]), _d.sval(ans, "action")
        act = _dr.DependentAction(act_str)
        decision = _dr.decide_dependent_action(_dr.item_action_obs(item, act))
        res.dependent_outcomes[did] = {"action": act_str, "call_id": call.call_id}
        if act is _dr.DependentAction.SKIP_DEFERRED_UNEDITED:
            continue
        recs: list[_d.Row] = []
        if decision.emit_remove:
            if not _de.verify_dependent_removal_authority(item, ws):
                _cfg.abort(
                    _cfg.StopReason.GATE_FAILED,
                    f"stage2_dependents: removal authority failed recheck for {did}",
                )
            recs = [_dr.canonical_dependent_removal(did)]
        elif isinstance(rec := ans.get("record"), Mapping):
            unres = item.get("unresolvable_links") or ()
            san = _cl.sanitize_dependent_record(
                dict(rec), did, str(item["document"]), leaf_id=lid, unresolvable_links=unres
            )
            if (
                act is _dr.DependentAction.CONFIRM
                and item.get("document_edited")
                and item.get("deferral_ids")
            ):
                san["fields"].setdefault("resolveDeferrals", list(item["deferral_ids"]))
            recs = [san]
        hrows: list[_d.Row] = []
        if isinstance(hrow := ans.get("history_row"), Mapping):
            hrows.append(_cl.normalize_history_row_for_handoff({**dict(hrow), "subject": did}))
        _emit2b(inp, f"dep:{did}", recs, hrows, call)


def _run_generic(
    inp: Stage2Inputs,
    res: Stage2Result,
    wl: Sequence[_d.Row],
    pctx: _pr.StagePromptContext,
    run_b: Callable[..., Any],
) -> None:
    items: list[_d.Row] = []
    for w in wl:
        if (
            _d.sval(w, "kind") in _GENERIC_KINDS
            and not w.get("satisfiedBy")
            and (iid := _d.sval(w, "subject") or _d.sval(w, "id"))
        ):
            it: _d.Row = {"id": iid, "subject": _d.sval(w, "subject"), "kind": w.get("kind")}
            it["facts"] = dict(_d.as_map(w.get("facts")))
            items.append(it)
    mem = inp.cfg.memory_root
    for item, ans, call in run_b(inp, "generic", items, pctx, (_validate_generic_reply,)):
        allowed = str(item["subject"])
        recs = [_cl.sanitize_record_for_store(r, mem) for r in _d.as_maps(ans.get("records"))]
        hrows: list[_d.Row] = []
        for h in _d.as_maps(ans.get("history_rows")):
            raw_s = _d.sval(h, "subject")
            ns = _norm_gen_subj(raw_s, allowed)
            if ns != raw_s:
                al = {
                    "kind": "generic_subject_prefix_normalized",
                    "raw_subject": raw_s,
                    "normalized_subject": ns,
                }
                inp.provenance.deterministic_alignments.append(al)
            hrows.append(_cl.normalize_history_row_for_handoff({**h, "subject": ns}))
        _emit2b(inp, f"gen:{allowed}", recs, hrows, call)
        res.generic_outcomes[allowed] = {"call_id": call.call_id}


def run_stage2b(
    inp: Stage2Inputs,
    res: Stage2Result,
    pctx: _pr.StagePromptContext,
    run_b: Callable[..., Any],
    alloc: _dtos.LocalHandleAllocator | None = None,
) -> None:
    wl = _d.as_maps(_d.as_map(inp.bundle.get("obligations")).get("worklistItems"))
    a = alloc or inp.allocator or _dtos.LocalHandleAllocator.from_draft(inp.draft, run_tag="s2b")
    scoped_inp = replace(inp, allocator=a)
    _run_families(scoped_inp, res, wl, pctx, run_b)
    _run_dependents(scoped_inp, res, wl, pctx, run_b)
    _run_generic(scoped_inp, res, wl, pctx, run_b)
