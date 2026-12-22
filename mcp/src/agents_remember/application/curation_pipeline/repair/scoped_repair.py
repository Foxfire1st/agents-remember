"""Typed scoped review repair driven strictly by canonical ``RepairDirective``s (<=450L, 0 re)."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from agents_remember.application.curation_pipeline.backends.protocol import CurationModelBackend
from agents_remember.memory_quality.converted_cards import card_sidecar_path
from agents_remember.models.curation_pipeline.contracts import RepairDirective
from agents_remember.models.knowledge_files import documents as _docs

from .. import config as _cfg
from .. import draft as _d
from .. import orchestrator as _orch
from .. import post_mqc_checkpoint as _ckpt
from ..stage1.cards import Stage1Inputs, run_scoped_card_directives
from ..stage1.renderer import card_to_trace_subject
from ..stage2.dtos import LocalHandleAllocator
from ..stage3 import coherence as _coh
from ..stage3 import mqc as _mqc
from ..stage3 import rejudge as _rej
from ..worktree_tx import (
    MemoryTransaction,
    TreeDelta,
    check_sidecar_note_confinement,
    enter_scratch_transaction,
)

_VERDICT_SCHEMA = "ar-curation-repair-verdict/v1"
_SR = _cfg.StopReason


@dataclass(frozen=True, slots=True)
class SealedFindingSpec:
    finding_id: str
    description: str
    directives: tuple[RepairDirective, ...] | None = None


@dataclass(frozen=True, slots=True)
class RepairVerdictSpec:
    review_round: int
    repair_round: int
    expected_memory_tree: str
    expected_code_tree: str
    checkpoint_path: Path
    verdict_ref: str
    verdict_file_path: Path
    remaining_finding_ids: tuple[str, ...]
    sealed_findings: tuple[SealedFindingSpec, ...]
    all_sealed_finding_ids: tuple[str, ...] = ()
    verdict_file_sha256: str = ""
    verdict_file_text: str = ""


@dataclass(frozen=True, slots=True)
class ScopedWorkPlan:
    """Pure directive-derived repair worklist and confinement closure (prose-invariant)."""

    directives: tuple[RepairDirective, ...]
    edit_cards: frozenset[str]
    delete_cards: frozenset[str]
    revise_notes: Mapping[str, tuple[int, ...]]
    update_records: frozenset[str]
    rejudge_invariants: Mapping[str, str]
    update_history_subjects: frozenset[str]
    update_history_rows: Mapping[str, tuple[str, str]]
    refresh_route_indexes: frozenset[str]
    allowed_cards: frozenset[str]
    allowed_record_ids: frozenset[str]
    allowed_history_subjects: frozenset[str]

    def patch_bounds(self) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
        return (
            self.allowed_record_ids,
            self.allowed_history_subjects,
            frozenset(self.rejudge_invariants),
        )


def _rows_of(doc: Mapping[str, Any]) -> list[_d.Row]:
    return _d.as_maps(doc.get("rows") or doc.get("history"))


def load_repair_verdict_spec(path: Path) -> RepairVerdictSpec:
    doc, sv = _d.read_json_dict(path), _d.sval
    if doc.get("schema") != _VERDICT_SCHEMA:
        _cfg.abort(_SR.SCHEMA_OR_REGISTRY_DRIFT, f"invalid verdict schema: {path}")
    rem = tuple(s for x in (doc.get("remainingFindingIds") or ()) if (s := str(x).strip()))
    raw = [f for f in _d.as_maps(doc.get("sealedFindings")) if sv(f, "findingId")]
    if not rem or not raw:
        _cfg.abort(_SR.SCHEMA_OR_REGISTRY_DRIFT, "verdict lacks findings")
    pdir = _ckpt.parse_repair_directives
    sf = tuple(
        SealedFindingSpec(sv(f, "findingId"), sv(f, "description"), pdir(f.get("directives")))
        for f in raw
    )
    aids = tuple(str(x) for x in (doc.get("allSealedFindingIds") or ()))
    c_p, v_p = Path(str(doc["checkpointPath"])), Path(sv(doc, "verdictFilePath"))
    sha, txt = sv(doc, "verdictFileSha256"), str(doc.get("verdictFileText") or "")
    rv, rp = int(doc["reviewRound"]), int(doc["repairRound"])
    mt, ct, vr = str(doc["expectedMemoryTree"]), sv(doc, "expectedCodeTree"), sv(doc, "verdictRef")
    return RepairVerdictSpec(rv, rp, mt, ct, c_p, vr, v_p, rem, sf, aids, sha, txt)


def _resolve_row_ids(mem: Path, row_ids: set[str]) -> dict[str, tuple[str, str]]:
    if not row_ids:
        return {}
    found: dict[str, tuple[str, str]] = {}
    hdir = mem / "knowledge" / "history"
    for p in sorted(hdir.glob("*.json")) if hdir.is_dir() else ():
        if "converted-reviews" in p.name:
            continue
        rel = p.relative_to(mem).as_posix()
        for row in _rows_of(_d.read_json_dict(p)):
            if (rid := _d.sval(row, "id")) in row_ids and rid not in found:
                found[rid] = (rel, _d.sval(row, "subject"))
        if len(found) == len(row_ids):
            break
    return {rid: found.get(rid, ("", "")) for rid in sorted(row_ids)}


def plan_scoped_repair(memory_root: Path, verdict: RepairVerdictSpec) -> ScopedWorkPlan:
    """Map canonical ``RepairDirective``s to a deterministic workplan; NEVER reads prose/verdict."""
    by_id = {f.finding_id: f for f in verdict.sealed_findings}
    miss = [i for i in verdict.remaining_finding_ids if not (by_id.get(i) and by_id[i].directives)]
    if miss:
        _cfg.abort(_SR.UNSTRUCTURED_REVIEW_DIRECTIVES, f"Findings {miss} lack RepairDirectives.")
    pairs = [(i, d) for i in verdict.remaining_finding_ids for d in (by_id[i].directives or ())]
    dirs = tuple(d for _, d in pairs)
    by_act: dict[str, set[str]] = {}
    notes: dict[str, set[int]] = {}
    for d in dirs:
        by_act.setdefault(d.action, set()).add(d.target)
        if d.action == "revise_note":
            notes.setdefault(d.target, set()).update(d.refNumbers)
    ed, dl = frozenset(by_act.get("edit_card", ())), frozenset(by_act.get("delete_card", ()))
    upd = frozenset(by_act.get("update_record", ()))
    ridx = frozenset(by_act.get("refresh_route_index", ()))
    rej = {d.target: f"reviewer_finding:{i}" for i, d in pairs if d.action == "rejudge_invariant"}
    ht = by_act.get("update_history", set())
    hrows = _resolve_row_ids(memory_root, {t for t in ht if t.startswith("ROW-")})
    non_row = [t for t in ht if not t.startswith("ROW-")]
    hsubjs = frozenset([*non_row, *(s for _, s in hrows.values() if s)])
    cards = ed | dl
    onb = {card_to_trace_subject(c) for c in cards}
    h_all = frozenset(upd | set(rej) | hsubjs | onb)
    r_all = frozenset(h_all | {card_to_trace_subject(c) for c in set(notes) - cards})
    nmap = {k: tuple(sorted(v)) for k, v in sorted(notes.items())}
    return ScopedWorkPlan(dirs, ed, dl, nmap, upd, rej, hsubjs, hrows, ridx, cards, r_all, h_all)


def _matches_record_path(rel: str, rec_id: str) -> bool:
    p = rel.split("/")
    if len(p) != 3 or p[0] != "knowledge" or not p[2].endswith(".json"):
        return False
    stem = p[2][:-5]
    return _d.RECORD_SUBDIR_BY_PREFIX.get(rec_id.partition("-")[0]) == p[1] and (
        stem == rec_id or stem.startswith(f"{rec_id}-")
    )


def check_changed_paths_confinement(
    changed_paths: Sequence[str], plan: ScopedWorkPlan, *, leaf_id: str = ""
) -> list[str]:
    nsc = {card_sidecar_path(c) for c in set(plan.revise_notes) - plan.allowed_cards}
    hfs = {hf for hf, _ in plan.update_history_rows.values() if hf}
    cfiles = {p for c in plan.allowed_cards for p in (c, card_sidecar_path(c))}
    ok_f = cfiles | nsc | hfs | {_docs.LAYOUT_MARKER_PATH, "INDEX.md"}
    want_h = bool(plan.allowed_history_subjects or plan.update_history_rows)
    recs, onb = plan.update_records | set(plan.rejudge_invariants), f"{_docs.ONBOARDING_ROOT}/"
    ridx = plan.refresh_route_indexes

    def _ok(rel: str) -> bool:
        if rel in ok_f or rel.endswith("/INDEX.md") or rel.startswith("briefs/"):
            return True
        if leaf_id and want_h and _docs.owner_history_attempt(rel, leaf_id) is not None:
            return True
        if rel.startswith(onb) and rel.endswith("/overview.index.json"):
            return "*" in ridx or bool(plan.allowed_cards) or rel in ridx
        return any(_matches_record_path(rel, r) for r in recs)

    return [r for raw in changed_paths if (r := raw.strip().lstrip("/")) and not _ok(r)]


def _norm_idx(raw: Any) -> str:
    c = str(raw or "").strip().lstrip("/")
    return c if not c or c.startswith("onboarding/") else f"onboarding/{c}"


def _check_route_index(tgt: str, ref: bool | Mapping[str, Any], chg: frozenset[str]) -> list[str]:
    idx_chg = {p for p in chg if p.endswith("overview.index.json") and p.startswith("onboarding/")}
    if not isinstance(ref, Mapping):
        if not ref:
            return [f"refresh_route_index:{tgt} did not run"]
        return [] if tgt == "*" or tgt in idx_chg else [f"refresh_route_index:{tgt} unchanged"]
    if not ref.get("ok"):
        return [f"refresh_route_index:{tgt} not ok"]
    stale = {n for p in (ref.get("staleIndexes") or ()) if (n := _norm_idx(p))}
    wm_w = _d.as_map(ref.get("writeManifest")).get("written") or ()
    raw_w = (*(ref.get("writtenIndexes") or ()), *wm_w)
    written = idx_chg | {n for p in raw_w if (n := _norm_idx(p))}
    rem_stale = stale - written
    covered = written | {n for p in (ref.get("indexes") or ()) if (n := _norm_idx(p))}
    if tgt == "*":
        st = sorted(rem_stale)
        return [] if not st and covered else [f"refresh_route_index:* stale={st}"]
    ok = tgt not in rem_stale and (tgt in written or (tgt in covered and tgt not in stale))
    return [] if ok else [f"refresh_route_index:{tgt} missing"]


def _subject_changed(cache: _ckpt.HistoryDiffCache, hchg: tuple[str, ...], subj: str) -> bool:
    return any(
        cache.history_index(hf)[2].get(subj) != cache.history_index(hf)[3].get(subj) for hf in hchg
    )


def _check_note_delta(
    cache: _ckpt.HistoryDiffCache, plan: ScopedWorkPlan, chg: frozenset[str], d: RepairDirective
) -> list[str]:
    t, sc, broad = d.target, card_sidecar_path(d.target), d.target in plan.allowed_cards
    errs = [f"revise_note:{t} modified .md"] if not broad and t in chg else []
    pre_d, post_d = cache.docs(sc)
    pr, po = _d.as_map(pre_d.get("references")), _d.as_map(post_d.get("references"))
    for n in d.refNumbers:
        k = str(n)
        if k not in po or _d.as_map(pr.get(k)).get("note") == _d.as_map(po.get(k)).get("note"):
            errs.append(f"revise_note:{t}[{n}] unchanged")
    ok_refs = frozenset(str(n) for n in plan.revise_notes.get(t, ()))
    return [
        *errs,
        *check_sidecar_note_confinement(sc, pre_d, post_d, ok_refs, allow_broad_edit=broad),
    ]


def _check_history_delta(
    cache: _ckpt.HistoryDiffCache,
    chg: frozenset[str],
    hchg: tuple[str, ...],
    plan: ScopedWorkPlan,
    tgt: str,
) -> list[str]:
    if not tgt.startswith("ROW-"):
        return [] if _subject_changed(cache, hchg, tgt) else [f"update_history:{tgt} no delta"]
    hf, _ = plan.update_history_rows.get(tgt, ("", ""))
    if not hf or hf not in chg:
        return [f"update_history:{tgt} no change in {hf or 'history'}"]
    pre_i, post_i, _, _ = cache.history_index(hf)
    return [] if pre_i.get(tgt) != post_i.get(tgt) else [f"update_history:{tgt} row unchanged"]


def _check_delta_one(
    mem: Path,
    cache: _ckpt.HistoryDiffCache,
    sets: tuple[frozenset[str], frozenset[str], frozenset[str], tuple[str, ...]],
    plan: ScopedWorkPlan,
    d: RepairDirective,
) -> list[str]:
    chg, wr, rm, hchg = sets
    t, act = d.target, d.action
    if act == "edit_card":
        return [] if t in wr or card_sidecar_path(t) in wr else [f"edit_card:{t} no write"]
    if act == "delete_card":
        return [] if t in rm and not (mem / t).exists() else [f"delete_card:{t} not removed"]
    if act == "revise_note":
        return _check_note_delta(cache, plan, chg, d)
    if act == "update_record":
        ok = any(_matches_record_path(p, t) for p in chg)
        return [] if ok else [f"{act}:{t} no record delta"]
    if act == "rejudge_invariant":
        ok = any(_matches_record_path(p, t) for p in chg) or _subject_changed(cache, hchg, t)
        return [] if ok else [f"{act}:{t} no delta"]
    return _check_history_delta(cache, chg, hchg, plan, t) if act == "update_history" else []


def verify_directive_deltas(
    scratch_memory: Path,
    delta: TreeDelta,
    plan: ScopedWorkPlan,
    *,
    pre_tree: str,
    route_index_refreshed: bool | Mapping[str, Any] = False,
) -> list[str]:
    chg = frozenset(delta.changed_paths)
    hchg = tuple(p for p in chg if p.startswith("knowledge/history/") and p.endswith(".json"))
    sets = (chg, frozenset(delta.written), frozenset(delta.removed), hchg)
    cache = _ckpt.HistoryDiffCache(
        lambda rel: (
            _d.git_cat_json(scratch_memory, pre_tree, rel),
            _d.read_json_dict(scratch_memory / rel),
        )
    )
    errs: list[str] = []
    for d in plan.directives:
        if d.action == "refresh_route_index":
            errs.extend(_check_route_index(d.target, route_index_refreshed, chg))
        else:
            errs.extend(_check_delta_one(scratch_memory, cache, sets, plan, d))
    return errs


def _kic_reports(kic: Mapping[str, Any]) -> Counter[str]:
    viols = _d.as_maps(kic.get("violations"))
    return Counter(json.dumps(v, sort_keys=True) for v in viols if v.get("severity") != "refusal")


def _hydrate_canonical_directives(
    cfg: _cfg.PipelineConfig, task_doc_rel: str, v: RepairVerdictSpec
) -> RepairVerdictSpec:
    by_c = {f.finding_id: f for f in v.sealed_findings}
    cached = {fid: f.directives for fid, f in by_c.items()}
    bind = _ckpt.CanonicalReviewBinding(
        task_doc_rel, v.review_round, v.expected_memory_tree, v.remaining_finding_ids, cached
    )
    verified = _ckpt.verify_canonical_review_directives(cfg, bind)
    if verified is None:
        return v
    canon_dirs, descs = verified
    sf = tuple(
        SealedFindingSpec(
            fid, by_c[fid].description if fid in by_c else descs.get(fid, ""), canon_dirs[fid]
        )
        for fid in v.remaining_finding_ids
    )
    return replace(v, sealed_findings=sf)


def _apply_directives_in_tx(
    sctx: _rej.Stage3Inputs, plan: ScopedWorkPlan, rn: int
) -> _d.Row | None:
    c_rsn: dict[str, list[str]] = {}
    r_rsn: dict[str, str] = {}
    for d in plan.directives:
        if d.reason and d.action in ("edit_card", "revise_note"):
            c_rsn.setdefault(d.target, []).append(d.reason)
        elif d.reason and d.action == "rejudge_invariant":
            r_rsn[d.target] = d.reason
    if plan.allowed_cards or plan.revise_notes:
        s1_in = Stage1Inputs(
            sctx.cfg, sctx.stage0, sctx.bridge, sctx.client, sctx.draft, sctx.provenance
        )
        s1_r = run_scoped_card_directives(
            s1_in,
            edit_cards=sorted(plan.edit_cards),
            delete_cards=sorted(plan.delete_cards),
            revise_notes=plan.revise_notes,
            directive_reasons=c_rsn,
        )
        ed = [*sctx.stage1.edited_cards, *s1_r.edited_cards, *s1_r.created_cards]
        sctx.stage1.edited_cards[:] = list(dict.fromkeys(ed))
    if plan.rejudge_invariants:
        _mqc._commit_scoped_rejudgments(sctx, plan.rejudge_invariants, rn, reasons=r_rsn)
    if plan.update_records or plan.update_history_subjects or plan.update_history_rows:
        rmap = {rid: subj for rid, (_, subj) in plan.update_history_rows.items() if subj}
        _mqc.run_scoped_directive_patch(
            sctx, plan.directives, plan.patch_bounds(), rn, row_id_to_subject=rmap
        )
    if plan.refresh_route_indexes or plan.allowed_cards:
        return _rej._refresh_route_index(sctx)
    return None


def _verify_tx_state(
    tx: MemoryTransaction, plan: ScopedWorkPlan, leaf_id: str, refresh: _d.Row | None, label: str
) -> None:
    if bad := tx.validate_confinement(plan, leaf_id=leaf_id):
        _cfg.abort(_SR.REPAIR_TARGET_VIOLATION, f"{label}: {bad}")
    delta = tx.candidate_delta()
    errs = verify_directive_deltas(
        tx.active_memory_root,
        delta,
        plan,
        pre_tree=tx.pre_tree,
        route_index_refreshed=refresh or False,
    )
    if delta.is_empty or errs:
        _cfg.abort(_SR.REPAIR_NO_PROGRESS, f"directive delta check failed ({label}): {errs}")


def _execute_repair_body(
    env: _orch._StageExecEnv, out: _orch.OutputPaths, verdict_path: Path, expected_sha: str
) -> None:
    if expected_sha and hashlib.sha256(verdict_path.read_bytes()).hexdigest() != expected_sha:
        _cfg.abort(_SR.CHECKPOINT_DRIFT, "verdict SHA-256 mismatch")
    v, c = load_repair_verdict_spec(verdict_path), env.cfg
    rn = v.repair_round
    env.client.call_id_prefix = f"r{rn}-"
    ckpt = _ckpt.load_post_mqc_checkpoint(v.checkpoint_path)
    _ckpt.verify_checkpoint_live_trees(
        ckpt,
        code_root=c.code_root,
        memory_root=c.memory_root,
        expected_memory_tree=v.expected_memory_tree,
        expected_code_tree=v.expected_code_tree,
    )
    v = _hydrate_canonical_directives(c, ckpt.task_doc_rel, v)
    plan = plan_scoped_repair(c.memory_root, v)
    s0, s1, s2, draft, prov, prior = _ckpt.restore_stage_objects(ckpt)
    env.provenance, env.prior_logged_call_ids = prov, frozenset(prior)
    env.result.leaf_id = s0.leaf_id
    alloc = LocalHandleAllocator.from_draft(draft, run_tag="s3", state=ckpt.allocator_state)
    pre_kic = _kic_reports(env.bridge.knowledge_integrity_check())
    tx_cm = enter_scratch_transaction(
        c, env.bridge, env.client, expected_pre_tree=v.expected_memory_tree
    )
    with tx_cm as (tx, scfg, sbr):
        sink = getattr(c, "event_sink", None)
        _cfg.emit_pipeline_event(sink, "round_started", runId=env.result.run_id, round=rn)
        sctx = _rej.Stage3Inputs(scfg, s0, s1, s2, sbr, env.client, draft, prov, allocator=alloc)
        sctx.prior_logged_call_ids = frozenset(prior)
        refresh = _apply_directives_in_tx(sctx, plan, rn)
        _verify_tx_state(tx, plan, s0.leaf_id, refresh, "off-target")
        _mqc._run_mqc_gate(
            sctx, patch_scope=_mqc.build_repair_patch_scope(sctx, plan.patch_bounds())
        )
        _coh._run_coherence(sctx, attempt_round=rn)
        post_kic = sbr.knowledge_integrity_check()
        new_kic = sum((_kic_reports(post_kic) - pre_kic).values())
        env.phases["knowledge_integrity_check"] = {
            "ok": bool(post_kic.get("ok")),
            "newReportCount": new_kic,
        }
        if not post_kic.get("ok") or new_kic:
            _cfg.abort(_SR.MQC_REPAIR_EXHAUSTED, f"KIC regression: {post_kic}")
        _verify_tx_state(tx, plan, s0.leaf_id, refresh, "post-renewal")
        _orch.promote_repair_transaction(env, out, tx, sctx, rn)


def run_scoped_review_repair(
    cfg: _cfg.PipelineConfig,
    *,
    repair_verdict_path: Path,
    expected_verdict_sha256: str = "",
    backend: CurationModelBackend | None = None,
    fail_fast: bool = False,
) -> _orch.CurationRunResult:
    def _go(env: _orch._StageExecEnv, out: _orch.OutputPaths) -> None:
        _execute_repair_body(env, out, repair_verdict_path, expected_verdict_sha256)

    return _orch._run_managed_curation(
        cfg, run_prefix="curate-repair", backend=backend, fail_fast=fail_fast, body=_go
    )
