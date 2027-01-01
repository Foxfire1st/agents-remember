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
from ..apply import abort_on_card_failures
from ..ar_bridge import leaf_document_ref
from ..stage1.cards import Stage1Inputs, run_scoped_card_directives
from ..stage1.renderer import card_to_trace_subject
from ..stage2.dtos import LocalHandleAllocator
from ..stage3 import coherence as _coh
from ..stage3 import mqc as _mqc
from ..stage3 import rejudge as _rej
from ..worktree_tx import MemoryTransaction, enter_scratch_transaction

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
    leaf_id: str = ""
    contract_path: str = ""
    receipt_request_id: str = ""
    receipt_agent_id: str = ""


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


def parse_repair_verdict_bytes(raw: bytes, *, source: Path | str = "<bytes>") -> RepairVerdictSpec:
    try:
        loaded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        _cfg.abort(_SR.SCHEMA_OR_REGISTRY_DRIFT, f"invalid verdict JSON ({source}): {err}")
    if not isinstance(loaded, dict) or loaded.get("schema") != _VERDICT_SCHEMA:
        _cfg.abort(_SR.SCHEMA_OR_REGISTRY_DRIFT, f"invalid verdict schema: {source}")
    doc, sv = loaded, _d.sval
    rem = tuple(s for x in (doc.get("remainingFindingIds") or ()) if (s := str(x).strip()))
    raw_f = [f for f in _d.as_maps(doc.get("sealedFindings")) if sv(f, "findingId")]
    if not rem or not raw_f:
        _cfg.abort(_SR.SCHEMA_OR_REGISTRY_DRIFT, "verdict lacks findings")
    pdir = _ckpt.parse_repair_directives
    sf = tuple(
        SealedFindingSpec(sv(f, "findingId"), sv(f, "description"), pdir(f.get("directives")))
        for f in raw_f
    )
    aids = tuple(str(x) for x in (doc.get("allSealedFindingIds") or ()))
    c_p, v_p = Path(str(doc["checkpointPath"])), Path(sv(doc, "verdictFilePath"))
    sha, txt = sv(doc, "verdictFileSha256"), str(doc.get("verdictFileText") or "")
    rv, rp = doc.get("reviewRound"), doc.get("repairRound")
    if type(rv) is not int or rv < 1 or type(rp) is not int or rp < 2:
        _cfg.abort(
            _SR.SCHEMA_OR_REGISTRY_DRIFT,
            f"invalid repair verdict rounds (reviewRound={rv!r}, repairRound={rp!r})",
        )
    mt, ct, vr = str(doc["expectedMemoryTree"]), sv(doc, "expectedCodeTree"), sv(doc, "verdictRef")
    lid, cpath = sv(doc, "leafId"), sv(doc, "contractPath")
    if not lid or not cpath:
        _cfg.abort(_SR.SCHEMA_OR_REGISTRY_DRIFT, f"verdict lacks leafId or contractPath: {source}")
    r_req, r_ag = sv(doc, "receiptRequestId"), sv(doc, "receiptAgentId")
    if bool(r_req) != bool(r_ag):
        _cfg.abort(_SR.SCHEMA_OR_REGISTRY_DRIFT, f"verdict has partial receipt identity: {source}")
    return RepairVerdictSpec(
        rv, rp, mt, ct, c_p, vr, v_p, rem, sf, aids, sha, txt, lid, cpath, r_req, r_ag
    )


def load_verified_repair_verdict(verdict_path: Path, expected_sha: str = "") -> RepairVerdictSpec:
    """Read verdict bytes once, verify SHA-256 when supplied, and parse ``RepairVerdictSpec``."""
    try:
        raw_verdict = verdict_path.read_bytes()
    except OSError as err:
        _cfg.abort(_SR.SCHEMA_OR_REGISTRY_DRIFT, f"unreadable verdict file ({verdict_path}): {err}")
    if expected_sha and hashlib.sha256(raw_verdict).hexdigest() != expected_sha:
        _cfg.abort(_SR.CHECKPOINT_DRIFT, "verdict SHA-256 mismatch")
    return parse_repair_verdict_bytes(raw_verdict, source=verdict_path)


def load_repair_verdict_spec(path: Path) -> RepairVerdictSpec:
    return load_verified_repair_verdict(path)


def _resolve_row_ids(mem: Path, row_ids: set[str]) -> dict[str, tuple[str, str]]:
    if not row_ids:
        return {}
    found: dict[str, tuple[str, str]] = {}
    hdir = mem / "knowledge" / "history"
    for p in sorted(hdir.glob("*.json")) if hdir.is_dir() else ():
        if "converted-reviews" in p.name:
            continue
        rel, doc = p.relative_to(mem).as_posix(), _d.read_json_dict(p)
        raw_rows = doc.get("rows") if "rows" in doc else doc.get("history")
        if raw_rows is not None and not isinstance(raw_rows, list):
            _cfg.abort(_SR.REPAIR_TARGET_VIOLATION, f"Malformed history rows list in {rel}.")
        for row in raw_rows or ():
            if not isinstance(row, Mapping) or not isinstance(raw_id := row.get("id"), str):
                continue
            if (rid := raw_id.strip()) not in row_ids:
                continue
            raw_subj = row.get("subject")
            if not isinstance(raw_subj, str):
                _cfg.abort(_SR.REPAIR_TARGET_VIOLATION, f"Malformed subject for {rid} in {rel}.")
            pair = (rel, raw_subj.strip())
            if rid in found and found[rid] != pair:
                _cfg.abort(
                    _SR.REPAIR_TARGET_VIOLATION,
                    f"Conflicting duplicate ROW-* id {rid}: {found[rid]} vs {pair}.",
                )
            found[rid] = pair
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
    if unresolved := sorted(rid for rid, (rel, subj) in hrows.items() if not rel or not subj):
        _cfg.abort(
            _SR.REPAIR_TARGET_VIOLATION,
            f"Unresolved ROW-* update_history directive target(s): {unresolved}; "
            "each ROW-* target must resolve to an existing history row with a non-empty subject "
            "under knowledge/history/*.json.",
        )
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


def _require_resolved_history_rows(plan: ScopedWorkPlan) -> dict[str, str]:
    if bad_rows := sorted(rid for rid, (_, subj) in plan.update_history_rows.items() if not subj):
        _cfg.abort(
            _SR.REPAIR_TARGET_VIOLATION,
            f"Unresolved ROW-* update_history target(s) in repair plan: {bad_rows}.",
        )
    return {rid: subj for rid, (_, subj) in plan.update_history_rows.items()}


def _apply_directives_in_tx(
    sctx: _rej.Stage3Inputs,
    plan: ScopedWorkPlan,
    rn: int,
    *,
    env: _orch._StageExecEnv | None = None,
) -> None:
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
        if env is not None:
            env.phases["stage1_scoped_repair"] = {
                "editedCards": list(s1_r.edited_cards),
                "createdCards": list(s1_r.created_cards),
                "deletedCards": list(s1_r.deleted_cards),
                "failedCards": dict(s1_r.card_failures),
            }
        if s1_r.card_failures:
            abort_on_card_failures("stage1_scoped_repair", s1_r)
    if plan.rejudge_invariants:
        _mqc._commit_scoped_rejudgments(sctx, plan.rejudge_invariants, rn, reasons=r_rsn)
    if plan.update_records or plan.update_history_subjects or plan.update_history_rows:
        rmap = _require_resolved_history_rows(plan)
        _mqc.run_scoped_directive_patch(
            sctx, plan.directives, plan.patch_bounds(), rn, row_id_to_subject=rmap
        )
    if plan.refresh_route_indexes or plan.allowed_cards:
        _rej._refresh_route_index(sctx)


def _verify_tx_confinement(
    tx: MemoryTransaction, plan: ScopedWorkPlan, leaf_id: str, label: str
) -> None:
    if bad := tx.validate_confinement(plan, leaf_id=leaf_id):
        _cfg.abort(_SR.REPAIR_TARGET_VIOLATION, f"{label}: {bad}")


def _verify_verdict_and_checkpoint_identity(
    env: _orch._StageExecEnv,
    v: RepairVerdictSpec,
    ckpt: _ckpt.PostMqcCheckpoint,
) -> None:
    c, live_c = env.cfg, env.bridge.contract
    exp_leaf, exp_contract = live_c.leaf_id.strip(), c.contract_path.resolve().as_posix()
    if not v.leaf_id or v.leaf_id != exp_leaf:
        _cfg.abort(_SR.CHECKPOINT_DRIFT, f"verdict leaf_id mismatch ({v.leaf_id!r})")
    if not v.contract_path or Path(v.contract_path).resolve().as_posix() != exp_contract:
        _cfg.abort(_SR.CHECKPOINT_DRIFT, f"verdict contract_path mismatch ({v.contract_path!r})")
    exp_round = c.expected_repair_round
    if exp_round is not None:
        if type(exp_round) is not int or exp_round < 2:
            _cfg.abort(_SR.CHECKPOINT_DRIFT, f"invalid expected repair round ({exp_round!r})")
        if v.repair_round != exp_round:
            _cfg.abort(
                _SR.CHECKPOINT_DRIFT,
                f"verdict repair_round mismatch (expected={exp_round}, observed={v.repair_round})",
            )
    v_req, v_ag = v.receipt_request_id.strip(), v.receipt_agent_id.strip()
    c_req, c_ag = c.receipt_request_id.strip(), c.receipt_agent_id.strip()
    if bool(v_req) != bool(v_ag) or bool(c_req) != bool(c_ag):
        _cfg.abort(_SR.CHECKPOINT_DRIFT, "partial receipt identity on repair run or verdict")
    if c_req and (v_req != c_req or v_ag != c_ag):
        _cfg.abort(_SR.CHECKPOINT_DRIFT, "verdict receipt identity mismatch")
    prior_round = (exp_round or v.repair_round) - 1
    expect = _ckpt.CheckpointIdentityExpectation(
        leaf_id=exp_leaf,
        contract_path=c.contract_path,
        expected_prior_round=prior_round,
        task_doc_rel=leaf_document_ref(live_c) or "",
        receipt_request_id=c_req or v_req,
        receipt_agent_id=c_ag or v_ag,
    )
    _ckpt.verify_checkpoint_identity(ckpt, expect)


def _execute_repair_body(
    env: _orch._StageExecEnv,
    out: _orch.OutputPaths,
    verdict_path: Path,
    expected_sha: str,
) -> None:
    bound = env.cfg.verified_repair_verdict
    v = (
        bound
        if isinstance(bound, RepairVerdictSpec)
        else load_verified_repair_verdict(verdict_path, expected_sha)
    )
    c, rn = env.cfg, v.repair_round
    env.client.call_id_prefix = f"r{rn}-"
    env.phases["review_context"] = {"reviewRound": v.review_round, "repairRound": rn}
    ckpt = _ckpt.load_post_mqc_checkpoint(v.checkpoint_path)
    _verify_verdict_and_checkpoint_identity(env, v, ckpt)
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
    env.client.shared_prefix = s0.shared_prefix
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
        _apply_directives_in_tx(sctx, plan, rn, env=env)
        _verify_tx_confinement(tx, plan, s0.leaf_id, "off-target")
        _mqc._run_mqc_gate(
            sctx,
            patch_scope=_mqc.build_repair_patch_scope(sctx, plan.patch_bounds()),
            round_num=rn,
        )
        _coh._run_coherence(sctx, attempt_round=rn)
        post_kic = sbr.knowledge_integrity_check()
        new_kic = sum((_kic_reports(post_kic) - pre_kic).values())
        env.phases["knowledge_integrity_check"] = {
            "ok": bool(post_kic.get("ok")),
            "newReportCount": new_kic,
        }
        if not post_kic.get("ok") or new_kic:
            _cfg.abort(
                _SR.GATE_FAILED,
                f"stage3_kic: knowledge_integrity_check regression (new_reports={new_kic}): {post_kic}",
            )
        _verify_tx_confinement(tx, plan, s0.leaf_id, "post-renewal")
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
