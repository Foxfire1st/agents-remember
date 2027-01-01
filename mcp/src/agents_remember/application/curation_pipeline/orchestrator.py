"""Clean 4-stage guided curation orchestrator with always-flush provenance and profile pinning."""

from __future__ import annotations

import contextlib
import json
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from agents_remember.application.curation_pipeline.backends.factory import build_backend
from agents_remember.application.curation_pipeline.backends.protocol import CurationModelBackend
from agents_remember.application.curation_pipeline.backends.token_gate import (
    sanitize_profile_fingerprint,
)
from agents_remember.kernel.agentic_settings import load_agentic_settings
from agents_remember.kernel.atomic_write import atomic_write_bytes

from . import config as _cfg
from . import draft as _d
from . import post_mqc_checkpoint as _ckpt
from .ar_bridge import InProcessARBridge
from .batching import BatchModelClient
from .draft import write_strict_handoff
from .lease import TerminationRequested, defer_sigterm_during_commit, shield_sigterm
from .prompts import build_system_contract, contract_sha256
from .stage0.prep import Stage0State, run_stage0
from .stage1.cards import Stage1Inputs, Stage1Result, run_stage1
from .stage2.dtos import LocalHandleAllocator
from .stage2.knowledge import Stage2Inputs, Stage2Result, run_stage2
from .stage3.publish import Stage3Inputs, Stage3Result, run_stage3
from .worktree_tx import MemoryTransaction, PublicationResult, Publisher, enter_scratch_transaction

_REAL_BRIDGE = InProcessARBridge
_R1 = ("ok", "evidence_flushed", "inner_seats_archived", "state", "stop_reason", "run_id")
_R2 = ("leaf_id", "out_dir", "llm_calls_path", "provenance_path", "handoff_path")
_RUN_ATTRS = (*_R1, *_R2, "phases", "counts", "detail")
_RUN_DOC_FIELDS = tuple(
    (a, (p := a.split("_"))[0] + "".join(w.title() for w in p[1:])) for a in _RUN_ATTRS
)
_PROV_DROP = frozenset({"outDir", "llmCallsPath", "provenancePath"}) | frozenset(
    {"handoffPath", "checkpointPath", "handoffDelivered"}
)


def _manifest_dict(val: Any) -> _d.Row:
    return (
        dict(val.to_dict())
        if hasattr(val, "to_dict")
        else (dict(val) if isinstance(val, Mapping) else {})
    )


@dataclass
class CurationRunResult:
    ok: bool
    state: str
    stop_reason: str
    run_id: str
    leaf_id: str = ""
    out_dir: str = ""
    llm_calls_path: str = ""
    provenance_path: str = ""
    handoff_path: str = ""
    checkpoint_path: str = ""
    phases: _d.Row = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    detail: str = ""
    computation_ok: bool | None = None
    evidence_flushed: bool = True
    inner_seats_archived: bool = True
    handoff_delivered: bool | None = None
    briefs_manifest: _d.Row = field(default_factory=dict)
    briefs_problem: str | None = None

    def to_document(self) -> _d.Row:
        comp = self.ok if self.computation_ok is None else self.computation_ok
        doc: _d.Row = {"schema": "ar-curation-run/v1", "computationOk": comp}
        doc.update({jk: getattr(self, a) for a, jk in _RUN_DOC_FIELDS})
        doc["briefsManifest"] = _manifest_dict(self.briefs_manifest)
        if self.briefs_problem is not None:
            doc["briefsProblem"] = self.briefs_problem
        if isinstance(pub := self.phases.get("publication"), Mapping):
            doc["publication"] = dict(pub)
        if self.checkpoint_path:
            doc["checkpointPath"] = self.checkpoint_path
        if self.handoff_delivered is not None:
            doc["handoffDelivered"] = self.handoff_delivered
        return doc


@dataclass(frozen=True, slots=True)
class OutputPaths:
    directory: Path

    @property
    def llm_calls(self) -> Path:
        return self.directory / "llm_calls.jsonl"

    @property
    def provenance(self) -> Path:
        return self.directory / "run_provenance.json"

    @property
    def handoff(self) -> Path:
        return self.directory / "handoff.json"

    @classmethod
    def from_dir(cls, d: Path) -> OutputPaths:
        d.mkdir(parents=True, exist_ok=True)
        return cls(d)


@dataclass
class _StageExecEnv:
    cfg: _cfg.PipelineConfig
    bridge: InProcessARBridge
    backend: CurationModelBackend
    client: BatchModelClient
    draft: _d.HandoffDraft
    provenance: _d.ProvenanceLedger
    system_prompt: str
    phases: _d.Row
    result: CurationRunResult
    prior_logged_call_ids: frozenset[str] = frozenset()


def _timed_env(env: _StageExecEnv, name: str, action: Any) -> Any:
    sink, rid, t0 = getattr(env.cfg, "event_sink", None), env.result.run_id, time.perf_counter()
    _cfg.emit_pipeline_event(sink, "stage_started", stage=name, runId=rid)
    try:
        val = action()
    except BaseException as exc:
        el = round(time.perf_counter() - t0, 3)
        ev = {"stage": name, "runId": rid, "ok": False, "seconds": el, "detail": str(exc)}
        _cfg.emit_pipeline_event(sink, "stage_completed", **ev)
        raise
    el = round(time.perf_counter() - t0, 3)
    env.phases[name] = {"seconds": el}
    _cfg.emit_pipeline_event(sink, "stage_completed", stage=name, runId=rid, ok=True, seconds=el)
    return val


def _run_stages_body(
    env: _StageExecEnv,
) -> tuple[Stage0State, Stage1Result, Stage2Result, Stage3Result]:
    bud = env.backend.prompt_budget()
    cfg, br, cl, dr, pr = env.cfg, env.bridge, env.client, env.draft, env.provenance
    alloc = LocalHandleAllocator(run_tag="s2")
    s0 = _timed_env(
        env,
        "stage0_prep",
        lambda: run_stage0(cfg, br, system_prompt=env.system_prompt, prompt_budget=bud),
    )
    env.result.leaf_id, cl.shared_prefix = s0.leaf_id, s0.shared_prefix
    s1_in = Stage1Inputs(cfg, s0, br, cl, dr, pr)
    try:
        s1 = _timed_env(env, "stage1_cards", lambda: run_stage1(s1_in))
    except BaseException:
        if (
            s1_in.result.card_failures
            or s1_in.result.edited_cards
            or s1_in.result.created_cards
            or s1_in.result.deleted_cards
        ):
            env.phases["stage1_cards"] = {
                "editedCards": list(s1_in.result.edited_cards),
                "createdCards": list(s1_in.result.created_cards),
                "deletedCards": list(s1_in.result.deleted_cards),
                "failedCards": dict(s1_in.result.card_failures),
            }
        raise
    s2 = _timed_env(
        env,
        "stage2_knowledge",
        lambda: run_stage2(Stage2Inputs(cfg, s0, s1.post_stage1_bundle, cl, dr, pr, alloc)),
    )
    s3 = _timed_env(
        env,
        "stage3_publish",
        lambda: run_stage3(Stage3Inputs(cfg, s0, s1, s2, br, cl, dr, pr, allocator=alloc)),
    )
    return s0, s1, s2, s3


def _apply_publication_summary(env: _StageExecEnv, pub: PublicationResult | None) -> None:
    if pub is not None:
        env.result.briefs_manifest = pub.briefs_manifest.to_dict()
        env.result.briefs_problem = pub.briefs_problem
        env.phases["publication"] = pub.to_summary()


def _promote_tx(
    env: _StageExecEnv,
    tx: MemoryTransaction,
    *,
    after_finalize: Callable[[PublicationResult], None] | None = None,
    timed: bool = False,
) -> PublicationResult:
    mqc_fn, coh_fn = env.bridge.memory_quality_check, env.bridge.publish_coherence_live

    def _go() -> PublicationResult:
        return Publisher().promote_and_finalize(
            tx, run_live_mqc=mqc_fn, publish_live_coherence=coh_fn, after_finalize=after_finalize
        )

    try:
        pub: PublicationResult = _timed_env(env, "publish_transaction", _go) if timed else _go()
    except TerminationRequested:
        _apply_publication_summary(env, tx.last_publication)
        raise
    _apply_publication_summary(env, pub)
    return pub


def _snapshot_artifacts(paths: Sequence[Path]) -> dict[Path, bytes | None]:
    return {p: (p.read_bytes() if p.is_file() else None) for p in paths}


def _restore_artifacts(prior: Mapping[Path, bytes | None]) -> list[str]:
    errors: list[str] = []
    with shield_sigterm(raise_on_exit=False):
        for path, data in prior.items():
            try:
                if data is None:
                    path.unlink(missing_ok=True)
                else:
                    atomic_write_bytes(path, data)
            except OSError as exc:
                errors.append(f"artifact_restore({path.name}): {type(exc).__name__}: {exc}")
    return errors


def _record_promotion_failure_unwind(
    env: _StageExecEnv,
    tx: MemoryTransaction,
    prior_art: Mapping[Path, bytes | None],
    *,
    prior_state: tuple[_d.HandoffDraft, _d.ProvenanceLedger] | None = None,
) -> None:
    with shield_sigterm(raise_on_exit=False):
        if tx.partial_external_effects is not None:
            env.phases["publication_partial_effects"] = tx.partial_external_effects.to_summary()
        rb_errs = list(getattr(tx, "rollback_errors", ()) or ())
        if tx.last_publication is None:
            env.result.checkpoint_path = ""
            if prior_state is not None:
                env.draft, env.provenance = prior_state
            rb_errs.extend(_restore_artifacts(prior_art))
        if rb_errs:
            env.phases["rollback_errors"] = rb_errs


def promote_repair_transaction(
    env: _StageExecEnv,
    out: OutputPaths,
    tx: MemoryTransaction,
    sctx: Stage3Inputs,
    rn: int,
) -> None:
    od = env.cfg.out_dir
    arts = (out.handoff, od / _ckpt.CHECKPOINT_FILENAME, od / _ckpt.CHECKPOINT_REFS_FILENAME)
    prior_art = _snapshot_artifacts(arts)
    prior_draft, prior_prov = env.draft, env.provenance
    stgs = (sctx.stage0, sctx.stage1, sctx.stage2)
    ast = sctx.handle_allocator.to_state()
    logged = sorted(sctx.logged_ids)
    delta = tx.freeze_validated_delta()
    preview_meta = _ckpt.EnvCheckpointMeta(
        rn,
        logged,
        {"repair": {"round": rn}},
        delta.candidate_tree,
        ast,
        env.cfg.receipt_request_id,
        env.cfg.receipt_agent_id,
    )
    _ckpt.verify_stageable_env_checkpoint(
        replace(env, draft=sctx.draft, provenance=sctx.provenance),
        stgs,
        preview_meta,
        require_git_trees=True,
    )

    def _after(pub: PublicationResult) -> None:
        with shield_sigterm():
            env.draft, env.provenance = sctx.draft, sctx.provenance
            meta = _ckpt.EnvCheckpointMeta(
                rn,
                logged,
                {"repair": {"round": rn}},
                pub.live_memory_tree,
                ast,
                env.cfg.receipt_request_id,
                env.cfg.receipt_agent_id,
            )
            env.result.checkpoint_path = _ckpt.write_env_checkpoint(
                env, stgs, meta, require_git_trees=True
            )
            write_strict_handoff(out.handoff, sctx.draft, sctx.provenance, sctx.logged_ids)

    with defer_sigterm_during_commit():
        try:
            _promote_tx(env, tx, after_finalize=_after)
        except BaseException:
            _record_promotion_failure_unwind(
                env, tx, prior_art, prior_state=(prior_draft, prior_prov)
            )
            raise
        env.result.ok, env.result.state = True, "completed"
        env.result.stop_reason = _cfg.MODEL_STOP_WORDS[_cfg.StopReason.CLOSED]
        t = env.client.telemetry
        env.result.counts = {
            "repairRound": rn,
            "itemReasks": t.item_reasks,
            "llmCalls": len(env.client.calls),
        }


def _populate_round1_stage_phases(
    env: _StageExecEnv, s1: Stage1Result, s2: Stage2Result, s3: Stage3Result
) -> dict[str, _d.Row]:
    env.phases.setdefault("stage1_cards", {}).update(
        editedCards=list(s1.edited_cards),
        createdCards=list(s1.created_cards),
        deletedCards=list(s1.deleted_cards),
    )
    env.phases.setdefault("stage2_knowledge", {}).update(
        invariants=len(s2.invariant_outcomes), families=len(s2.family_outcomes)
    )
    s3p = {"writerRepairRounds": s3.writer_repair_rounds, "mqcRepairRounds": s3.mqc_repair_rounds}
    s3p |= {
        "coherenceCandidates": s3.coherence_candidates,
        "coherenceJudgments": s3.coherence_judgments,
    }
    env.phases.setdefault("stage3_publish", {}).update(s3p)
    keys = (
        ("stage1", "stage1_cards"),
        ("stage2", "stage2_knowledge"),
        ("stage3", "stage3_publish"),
    )
    return {k: dict(env.phases.get(pk) or {}) for k, pk in keys}


def _record_round1_outcomes(
    env: _StageExecEnv,
    s1: Stage1Result,
    s2: Stage2Result,
    s3: Stage3Result,
    pub: PublicationResult | None,
) -> None:
    _apply_publication_summary(env, pub)
    env.result.ok, env.result.state = True, "completed"
    env.result.stop_reason = _cfg.MODEL_STOP_WORDS[_cfg.StopReason.CLOSED]
    t = env.client.telemetry
    cts = {"editedCards": len(s1.edited_cards), "invariantDecisions": len(s2.invariant_outcomes)}
    cts |= {"writerRepairRounds": s3.writer_repair_rounds, "mqcRepairRounds": s3.mqc_repair_rounds}
    cts |= {"coherenceJudgments": s3.coherence_judgments, "llmCalls": len(env.client.calls)}
    cts |= {"itemReasks": t.item_reasks, "sliceOverflows": t.slice_overflows}
    cts |= {"batchHalvings": t.batch_halvings, "reasoningExhaustions": t.reasoning_exhaustions}
    cts["quoteDowngrades"] = t.quote_downgrades
    env.result.counts = cts
    _populate_round1_stage_phases(env, s1, s2, s3)


def _execute_stages(env: _StageExecEnv) -> None:
    pub: PublicationResult | None = None
    if isinstance(env.bridge, _REAL_BRIDGE) and env.bridge.transaction is None:
        with enter_scratch_transaction(env.cfg, env.bridge, env.client) as (tx, scfg, sbr):
            s0, s1, s2, s3 = _run_stages_body(replace(env, cfg=scfg, bridge=sbr))
            paths = (
                *s0.r80_7_relocated_cards,
                *s1.edited_cards,
                *s1.created_cards,
                *s1.deleted_cards,
            )
            tx.record_authorized_effects(paths=paths)
            if off := tx.validate_authorized_effects(leaf_id=s0.leaf_id):
                _cfg.abort(_cfg.StopReason.REPAIR_TARGET_VIOLATION, f"Round 1 off-target: {off}")
            sums = _populate_round1_stage_phases(env, s1, s2, s3)
            ids = [c.call_id for c in env.client.calls if getattr(c, "ok", True)]
            ast = getattr(s3, "allocator_state", {})
            delta = tx.freeze_validated_delta()
            preview_meta = _ckpt.EnvCheckpointMeta(
                1,
                ids,
                sums,
                delta.candidate_tree,
                ast,
                env.cfg.receipt_request_id,
                env.cfg.receipt_agent_id,
            )
            _ckpt.verify_stageable_env_checkpoint(
                env, (s0, s1, s2), preview_meta, require_git_trees=True
            )
            od = env.cfg.out_dir
            prior_art = _snapshot_artifacts(
                (od / _ckpt.CHECKPOINT_FILENAME, od / _ckpt.CHECKPOINT_REFS_FILENAME)
            )

            def _after_r1(staged_pub: PublicationResult) -> None:
                with shield_sigterm():
                    meta = _ckpt.EnvCheckpointMeta(
                        1,
                        ids,
                        sums,
                        staged_pub.live_memory_tree,
                        ast,
                        env.cfg.receipt_request_id,
                        env.cfg.receipt_agent_id,
                    )
                    env.result.checkpoint_path = _ckpt.write_env_checkpoint(
                        env, (s0, s1, s2), meta, require_git_trees=True
                    )

            with defer_sigterm_during_commit():
                try:
                    pub = _promote_tx(env, tx, after_finalize=_after_r1, timed=True)
                except BaseException:
                    _record_promotion_failure_unwind(env, tx, prior_art)
                    raise
                _record_round1_outcomes(env, s1, s2, s3, pub)
        return
    s0, s1, s2, s3 = _run_stages_body(env)
    sums = _populate_round1_stage_phases(env, s1, s2, s3)
    _record_round1_outcomes(env, s1, s2, s3, pub)
    ids = [c.call_id for c in env.client.calls if getattr(c, "ok", True)]
    ast = getattr(s3, "allocator_state", {})
    meta = _ckpt.EnvCheckpointMeta(
        1, ids, sums, None, ast, env.cfg.receipt_request_id, env.cfg.receipt_agent_id
    )
    env.result.checkpoint_path = _ckpt.write_env_checkpoint(env, (s0, s1, s2), meta)


def _run_managed_curation(
    cfg: _cfg.PipelineConfig,
    *,
    run_prefix: str,
    backend: CurationModelBackend | None,
    fail_fast: bool,
    body: Callable[[_StageExecEnv, OutputPaths], None],
) -> CurationRunResult:
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    rid = f"{run_prefix}-{ts}-{uuid.uuid4().hex[:8]}"
    out, bridge = OutputPaths.from_dir(cfg.out_dir), InProcessARBridge(cfg)
    if backend is None:
        rt = bridge.runtime
        mb = build_backend(load_agentic_settings(rt.coordination_root, rt.workspace_root), rt)
    else:
        mb = backend
    sp = build_system_contract()
    roots = (str(cfg.code_root), str(cfg.memory_root), str(cfg.out_dir))
    client = BatchModelClient(
        mb, sp, strip_roots=roots, event_sink=getattr(cfg, "event_sink", None)
    )
    od, lcp, pp, hp = (
        cfg.out_dir.as_posix(),
        out.llm_calls.as_posix(),
        out.provenance.as_posix(),
        out.handoff.as_posix(),
    )
    res = CurationRunResult(False, "running", "", rid, "", od, lcp, pp, hp)
    env = _StageExecEnv(
        cfg, bridge, mb, client, _d.HandoffDraft(), _d.ProvenanceLedger(), sp, {}, res
    )
    try:
        body(env, out)
    except _cfg.HarnessAbort as ab:
        res.ok, res.state, res.detail = False, "stopped", ab.detail
        res.stop_reason = _cfg.MODEL_STOP_WORDS.get(ab.stop_reason, ab.stop_reason.value)
        env.phases["stop"] = {"reason": ab.stop_reason.value, "detail": ab.detail}
        if fail_fast:
            raise
    except TerminationRequested as exc:
        res.ok, res.state, res.stop_reason, res.detail = False, "stopped", "terminated", str(exc)
        env.phases["stop"] = {"reason": "TerminationRequested", "detail": str(exc)}
        exc.run_result = res
        raise
    except Exception as exc:
        res.ok, res.state = False, "error"
        res.stop_reason = _cfg.MODEL_STOP_WORDS[_cfg.StopReason.BACKEND_ERROR]
        detail_parts = [f"{type(exc).__name__}: {exc}"]
        if isinstance(pe := env.phases.get("publication_partial_effects"), Mapping):
            detail_parts.append(
                f"uncompensated_open_questions={json.dumps(dict(pe), sort_keys=True)}"
            )
        if isinstance(rb := env.phases.get("rollback_errors"), list) and rb:
            detail_parts.append(f"rollback_errors={json.dumps(rb)}")
        res.detail = "; ".join(detail_parts)
        env.phases["stop"] = {"reason": type(exc).__name__, "detail": res.detail}
        with contextlib.suppress(AttributeError, TypeError):
            exc.run_result = res  # type: ignore[attr-defined]
        raise
    finally:
        res.phases = env.phases
        _finalize_run(env, out)
    return res


def run_curation_pipeline(
    cfg: _cfg.PipelineConfig,
    *,
    backend: CurationModelBackend | None = None,
    fail_fast: bool = False,
) -> CurationRunResult:
    def _body(env: _StageExecEnv, out: OutputPaths) -> None:
        out.handoff.unlink(missing_ok=True)
        _cfg.emit_pipeline_event(
            getattr(cfg, "event_sink", None), "run_started", runId=env.result.run_id, round=1
        )
        _execute_stages(env)

    return _run_managed_curation(
        cfg, run_prefix="curate", backend=backend, fail_fast=fail_fast, body=_body
    )


def _reconcile_finalize_status(result: CurationRunResult, owed_seats: tuple[str, ...]) -> None:
    if not result.computation_ok or (result.evidence_flushed and result.inner_seats_archived):
        return
    result.ok, result.state = False, "error"
    if not result.evidence_flushed:
        result.stop_reason = "evidence_flush_failed"
        result.detail = str(result.phases.get("flushError") or "Failed to flush curation evidence.")
    else:
        result.stop_reason = "inner_seat_archive_owed"
        fb = f"Inner seats owed archival: {', '.join(owed_seats)}"
        result.detail = str(result.phases.get("closeError") or fb)


def _build_provenance_doc(
    env: _StageExecEnv, profile_fp: _d.Row, handoff_err: str | None
) -> _d.Row:
    cl, prov, res, t = env.client, env.provenance, env.result, env.client.telemetry
    tel: _d.Row = {"itemReasks": t.item_reasks, "sliceOverflows": t.slice_overflows}
    tel |= {"batchHalvings": getattr(t, "batch_halvings", 0), "quoteDowngrades": t.quote_downgrades}
    tel["reasoningExhaustions"] = getattr(t, "reasoning_exhaustions", 0)
    tel["unexplainedAttachDowngrades"] = t.unexplained_attach_downgrades
    if callable(sfn := getattr(cl.backend, "session_telemetry", None)) and isinstance(
        rs := sfn(), dict
    ):
        tel["hostSeat"] = dict(rs)
        for k in ("retainedTokens", "peakRetainedTokens", "billedTokens", "seatRotations"):
            if k in rs:
                tel[k] = rs[k]
    doc = {k: v for k, v in res.to_document().items() if k not in _PROV_DROP}
    fin = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    doc |= {"schema": "ar-curation-provenance/v1", "startedAt": prov.started_at, "finishedAt": fin}
    doc |= {"contractSha256": contract_sha256(), "profileFingerprint": profile_fp, "telemetry": tel}
    doc |= {"callCount": len(cl.calls), "itemCount": len(prov.items)}
    doc["calls"] = [c.to_document() for c in cl.calls]
    doc["items"] = [i.to_document() for i in prov.items]
    doc["deterministicAlignments"] = prov.deterministic_alignments
    doc["dispositionFlips"] = prov.disposition_flips
    doc["contractPath"] = env.cfg.contract_path.as_posix()
    doc |= {"codeRoot": env.cfg.code_root.as_posix(), "memoryRoot": env.cfg.memory_root.as_posix()}
    doc["bridgeStats"] = env.bridge.stats.summary()
    if handoff_err is not None:
        doc["handoffWriteError"] = handoff_err
    return doc


def _mark_finalize_termination(
    res: CurationRunResult,
    term: TerminationRequested,
    *,
    phase_key: str,
    inner_archived: bool,
    evidence_flushed: bool = False,
) -> None:
    res.ok, res.state, res.stop_reason, res.detail = False, "stopped", "terminated", str(term)
    res.evidence_flushed, res.inner_seats_archived = evidence_flushed, inner_archived
    res.phases[phase_key] = str(term)
    res.phases["stop"] = {"reason": "TerminationRequested", "detail": str(term)}
    term.run_result = res


def _flush_handoff_if_needed(env: _StageExecEnv, out: OutputPaths) -> str | None:
    if out.handoff.exists() or not (env.draft.entries or env.draft.records or env.draft.history):
        return None
    logged = set(getattr(env, "prior_logged_call_ids", ())) | {
        c.call_id for c in env.client.calls if getattr(c, "ok", True)
    }
    try:
        write_strict_handoff(out.handoff, env.draft, env.provenance, logged)
    except (_cfg.HarnessAbort, ValueError, OSError) as err:
        return str(err)
    return None


def _write_run_evidence_files(
    env: _StageExecEnv, out: OutputPaths, fp: _d.Row, herr: str | None, owed: tuple[str, ...]
) -> None:
    res = env.result
    try:
        lines = "".join(
            json.dumps(c.to_document(), ensure_ascii=False) + "\n" for c in env.client.calls
        )
        out.llm_calls.write_text(lines, encoding="utf-8")
        pdoc = json.dumps(_build_provenance_doc(env, fp, herr), indent=2, ensure_ascii=False) + "\n"
        out.provenance.write_text(pdoc, encoding="utf-8")
    except Exception as exc:
        res.evidence_flushed, res.phases["flushError"] = False, str(exc)
        _reconcile_finalize_status(res, owed)


def _finalize_run(env: _StageExecEnv, out: OutputPaths) -> None:
    res, stage = env.result, "flushError"
    if res.computation_ok is None:
        res.computation_ok = res.ok
    res.evidence_flushed, res.inner_seats_archived = False, False
    try:
        try:
            fp = sanitize_profile_fingerprint(env.backend.profile_fingerprint())
        except Exception as exc:
            fp = {"error": f"{type(exc).__name__}: {exc}"}
        stage, close_ok = "closeError", True
        try:
            env.client.close()
        except Exception as exc:
            close_ok, res.phases["closeError"] = False, f"{type(exc).__name__}: {exc}"
        owed = tuple(getattr(env.backend, "owed_seat_ids", ()))
        res.inner_seats_archived, stage = close_ok and not owed, "flushError"
        herr = _flush_handoff_if_needed(env, out)
        res.handoff_path = out.handoff.as_posix() if out.handoff.is_file() else ""
        res.evidence_flushed = herr is None
        if herr is not None:
            res.phases["flushError"] = herr
        _reconcile_finalize_status(res, owed)
        _write_run_evidence_files(env, out, fp, herr, owed)
        stage = "sinkError"
        ev = {"runId": res.run_id, "ok": res.ok, "stopReason": res.stop_reason}
        _cfg.emit_pipeline_event(getattr(env.cfg, "event_sink", None), "round_finished", **ev)
    except TerminationRequested as term:
        _mark_finalize_termination(
            res,
            term,
            phase_key=stage,
            inner_archived=res.inner_seats_archived,
            evidence_flushed=res.evidence_flushed if stage == "sinkError" else False,
        )
        raise
