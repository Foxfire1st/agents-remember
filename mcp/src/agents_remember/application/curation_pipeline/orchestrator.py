"""Clean 4-stage guided curation orchestrator with always-flush provenance and profile pinning.

Orders Stage 0 (deterministic prep) -> Stage 1 (onboarding cards) -> Stage 2 (batched knowledge
triage) -> Stage 3 (assembly, commit, MQC, coherence), and guarantees in ``finally:`` that the
backend is closed and ``llm_calls.jsonl`` plus ``run_provenance.json`` (including the backend's
pinned, hashed ``profileFingerprint``) are written exclusively under ``cfg.out_dir``.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from agents_remember.application.curation_pipeline.backends.factory import build_backend
from agents_remember.application.curation_pipeline.backends.protocol import CurationModelBackend
from agents_remember.kernel.agentic_settings import load_agentic_settings

from .ar_bridge import InProcessARBridge
from .assembler import HandoffDraft, ProvenanceLedger, write_strict_handoff
from .batching import BatchModelClient
from .config import (
    MODEL_STOP_WORDS,
    HarnessAbort,
    PipelineConfig,
    PipelineEventSink,
    StopReason,
    emit_pipeline_event,
)
from .lease import TerminationRequested
from .post_mqc_checkpoint import (
    CheckpointBuildInputs,
    build_post_mqc_checkpoint,
    capture_live_tree,
    write_post_mqc_checkpoint,
)
from .prompts import build_system_contract, contract_sha256
from .stage0.prep import run_stage0
from .stage1.cards import Stage1Inputs, run_stage1
from .stage2.knowledge import Stage2Inputs, run_stage2
from .stage3.publish import Stage3Inputs, run_stage3
from .worktree_tx import PublicationResult, Publisher, enter_scratch_transaction

_REAL_IN_PROCESS_BRIDGE = InProcessARBridge


def _manifest_dict(value: Any) -> dict[str, Any]:
    if hasattr(value, "to_dict"):
        return dict(value.to_dict())
    return dict(value) if isinstance(value, Mapping) else {}


@dataclass
class CurationRunResult:
    """One run's receipt: whether it closed, what stopped it, and where its artifacts live."""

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
    phases: dict[str, Any] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    detail: str = ""
    computation_ok: bool | None = None
    evidence_flushed: bool = True
    inner_seats_archived: bool = True
    handoff_delivered: bool | None = None
    briefs_manifest: dict[str, Any] = field(default_factory=dict)
    briefs_problem: str | None = None

    def to_document(self) -> dict[str, Any]:
        computation = self.ok if self.computation_ok is None else self.computation_ok
        doc: dict[str, Any] = {
            "schema": "ar-curation-run/v1",
            "ok": self.ok,
            "computationOk": computation,
            "evidenceFlushed": self.evidence_flushed,
            "innerSeatsArchived": self.inner_seats_archived,
            "state": self.state,
            "stopReason": self.stop_reason,
            "runId": self.run_id,
            "leafId": self.leaf_id,
            "outDir": self.out_dir,
            "llmCallsPath": self.llm_calls_path,
            "provenancePath": self.provenance_path,
            "handoffPath": self.handoff_path,
            "phases": self.phases,
            "counts": self.counts,
            "detail": self.detail,
            "briefsManifest": _manifest_dict(self.briefs_manifest),
        }
        if self.briefs_problem is not None:
            doc["briefsProblem"] = self.briefs_problem
        if isinstance(self.phases.get("publication"), Mapping):
            doc["publication"] = dict(self.phases["publication"])
        if self.checkpoint_path:
            doc["checkpointPath"] = self.checkpoint_path
        if self.handoff_delivered is not None:
            doc["handoffDelivered"] = self.handoff_delivered
        return doc


@dataclass(frozen=True, slots=True)
class OutputPaths:
    """The three durable run outputs, all strictly beneath ``cfg.out_dir``."""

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

    def ensure(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True, slots=True)
class _StageExecEnv:
    cfg: PipelineConfig
    bridge: InProcessARBridge
    backend: CurationModelBackend
    client: BatchModelClient
    draft: HandoffDraft
    provenance: ProvenanceLedger
    system_prompt: str
    phases: dict[str, Any]
    result: CurationRunResult


def _timed_env(env: _StageExecEnv, name: str, action: Any) -> Any:
    return _timed(
        env.phases,
        name,
        action,
        sink=getattr(env.cfg, "event_sink", None),
        run_id=env.result.run_id,
    )


def _run_stages_body(env: _StageExecEnv) -> tuple[Any, Any, Any, Any]:
    s0 = _timed_env(
        env,
        "stage0_prep",
        lambda: run_stage0(
            env.cfg,
            env.bridge,
            system_prompt=env.system_prompt,
            prompt_budget=env.backend.prompt_budget(),
        ),
    )
    env.result.leaf_id = s0.leaf_id
    env.client.shared_prefix = s0.shared_prefix
    s1 = _timed_env(
        env,
        "stage1_cards",
        lambda: run_stage1(
            Stage1Inputs(env.cfg, s0, env.bridge, env.client, env.draft, env.provenance)
        ),
    )
    s2 = _timed_env(
        env,
        "stage2_knowledge",
        lambda: run_stage2(
            Stage2Inputs(env.cfg, s0, s1.post_stage1_bundle, env.client, env.draft, env.provenance)
        ),
    )
    s3 = _timed_env(
        env,
        "stage3_publish",
        lambda: run_stage3(
            Stage3Inputs(env.cfg, s0, s1, s2, env.bridge, env.client, env.draft, env.provenance)
        ),
    )
    return s0, s1, s2, s3


def _apply_publication_summary(env: _StageExecEnv, pub: PublicationResult | None) -> None:
    if pub is None:
        return
    env.result.briefs_manifest = pub.briefs_manifest.to_dict()
    env.result.briefs_problem = pub.briefs_problem
    env.phases["publication"] = pub.to_summary()


def _record_round1_outcomes(
    env: _StageExecEnv,
    s1: Any,
    s2: Any,
    s3: Any,
    pub: PublicationResult | None,
) -> None:
    _apply_publication_summary(env, pub)
    env.result.ok = True
    env.result.state = "completed"
    env.result.stop_reason = MODEL_STOP_WORDS[StopReason.CLOSED]
    env.result.counts = {
        "editedCards": len(s1.edited_cards),
        "invariantDecisions": len(s2.invariant_outcomes),
        "writerRepairRounds": s3.writer_repair_rounds,
        "mqcRepairRounds": s3.mqc_repair_rounds,
        "coherenceJudgments": s3.coherence_judgments,
        "llmCalls": len(env.client.calls),
        "itemReasks": env.client.telemetry.item_reasks,
        "sliceOverflows": env.client.telemetry.slice_overflows,
        "batchHalvings": env.client.telemetry.batch_halvings,
        "reasoningExhaustions": env.client.telemetry.reasoning_exhaustions,
        "quoteDowngrades": env.client.telemetry.quote_downgrades,
    }
    env.phases["stage1_cards"].update(
        {"editedCards": len(s1.edited_cards), "createdCards": len(s1.created_cards)}
    )
    env.phases["stage2_knowledge"].update(
        {"invariants": len(s2.invariant_outcomes), "families": len(s2.family_outcomes)}
    )
    env.phases["stage3_publish"].update(
        {
            "writerRepairRounds": s3.writer_repair_rounds,
            "mqcRepairRounds": s3.mqc_repair_rounds,
            "coherenceCandidates": s3.coherence_candidates,
            "coherenceJudgments": s3.coherence_judgments,
        }
    )


def _write_round1_checkpoint(
    env: _StageExecEnv, s0: Any, s1: Any, s2: Any, promoted_memory_tree: str | None
) -> None:
    code_tree = (
        capture_live_tree(env.cfg.code_root)
        if (env.cfg.code_root / ".git").exists()
        else "unreadable"
    )
    memory_tree = promoted_memory_tree or (
        capture_live_tree(env.cfg.memory_root)
        if (env.cfg.memory_root / ".git").exists()
        else "unreadable"
    )
    logged_ids = [c.call_id for c in env.client.calls if getattr(c, "ok", True)]
    ckpt = build_post_mqc_checkpoint(
        CheckpointBuildInputs(
            round_num=1,
            run_id=env.result.run_id,
            contract_path=env.cfg.contract_path,
            code_root=env.cfg.code_root,
            memory_root=env.cfg.memory_root,
            stage0=s0,
            stage1=s1,
            stage2=s2,
            draft=env.draft,
            provenance=env.provenance,
            logged_call_ids=logged_ids,
            stage_summaries={
                "stage1": dict(env.phases.get("stage1_cards") or {}),
                "stage2": dict(env.phases.get("stage2_knowledge") or {}),
                "stage3": dict(env.phases.get("stage3_publish") or {}),
            },
            code_tree_id=code_tree,
            memory_tree_id=memory_tree,
        )
    )
    env.result.checkpoint_path = write_post_mqc_checkpoint(env.cfg.out_dir, ckpt).as_posix()


def _execute_stages(env: _StageExecEnv) -> None:
    pub: PublicationResult | None = None
    if isinstance(env.bridge, _REAL_IN_PROCESS_BRIDGE) and env.bridge.transaction is None:
        with enter_scratch_transaction(env.cfg, env.bridge, env.client) as (
            tx,
            scratch_cfg,
            scratch_bridge,
        ):
            scratch_env = replace(env, cfg=scratch_cfg, bridge=scratch_bridge)
            s0, s1, s2, s3 = _run_stages_body(scratch_env)
            tx.record_authorized_effects(
                paths=(*s0.r80_7_relocated_cards, *s1.edited_cards, *s1.created_cards)
            )
            off_target = tx.validate_authorized_effects(leaf_id=s0.leaf_id)
            if off_target:
                raise HarnessAbort(
                    StopReason.REPAIR_TARGET_VIOLATION,
                    f"Round 1 delta outside authorized writer effects: {off_target}",
                )
            try:
                pub = _timed_env(
                    env,
                    "publish_transaction",
                    lambda: Publisher().promote_and_finalize(
                        tx,
                        run_live_mqc=env.bridge.memory_quality_check,
                        publish_live_coherence=env.bridge.publish_coherence_live,
                    ),
                )
            except TerminationRequested:
                _apply_publication_summary(env, tx.last_publication)
                raise
    else:
        s0, s1, s2, s3 = _run_stages_body(env)
    _record_round1_outcomes(env, s1, s2, s3, pub)
    _write_round1_checkpoint(env, s0, s1, s2, None if pub is None else pub.live_memory_tree)


def run_curation_pipeline(
    cfg: PipelineConfig,
    *,
    backend: CurationModelBackend | None = None,
    fail_fast: bool = False,
) -> CurationRunResult:
    """Execute Stages 0-3 end-to-end; always closes backend and flushes run provenance."""
    run_id = f"curate-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{uuid.uuid4().hex[:8]}"
    out = OutputPaths(cfg.out_dir)
    out.ensure()
    if out.handoff.exists():
        out.handoff.unlink()
    bridge = InProcessARBridge(cfg)
    model_backend = backend or build_backend(
        load_agentic_settings(bridge.runtime.coordination_root, bridge.runtime.workspace_root),
        bridge.runtime,
    )
    system_prompt = build_system_contract()
    client = BatchModelClient(
        backend=model_backend,
        system_prompt=system_prompt,
        strip_roots=(str(cfg.code_root), str(cfg.memory_root), str(cfg.out_dir)),
        event_sink=getattr(cfg, "event_sink", None),
    )
    draft = HandoffDraft()
    provenance = ProvenanceLedger()
    phases: dict[str, Any] = {}
    result = CurationRunResult(
        ok=False,
        state="running",
        stop_reason="",
        run_id=run_id,
        out_dir=cfg.out_dir.as_posix(),
        llm_calls_path=out.llm_calls.as_posix(),
        provenance_path=out.provenance.as_posix(),
        handoff_path=out.handoff.as_posix(),
    )
    env = _StageExecEnv(
        cfg, bridge, model_backend, client, draft, provenance, system_prompt, phases, result
    )
    emit_pipeline_event(getattr(cfg, "event_sink", None), "run_started", runId=run_id, round=1)
    try:
        _execute_stages(env)
    except HarnessAbort as abort:
        result.state = "stopped"
        result.stop_reason = MODEL_STOP_WORDS.get(abort.stop_reason, abort.stop_reason.value)
        result.detail = abort.detail
        phases["stop"] = {"reason": abort.stop_reason.value, "detail": abort.detail}
        if fail_fast:
            raise
    except TerminationRequested as exc:
        result.ok = False
        result.state = "stopped"
        result.stop_reason = "terminated"
        result.detail = str(exc)
        phases["stop"] = {"reason": "TerminationRequested", "detail": str(exc)}
        exc.run_result = result
        raise
    except Exception as exc:
        result.state = "error"
        result.stop_reason = MODEL_STOP_WORDS[StopReason.BACKEND_ERROR]
        result.detail = f"{type(exc).__name__}: {exc}"
        phases["stop"] = {"reason": type(exc).__name__, "detail": str(exc)}
        raise
    finally:
        result.phases = phases
        _finalize_run(env, out)
    return result


def _reconcile_finalize_status(result: CurationRunResult, owed_seats: tuple[str, ...]) -> None:
    if not result.computation_ok or (result.evidence_flushed and result.inner_seats_archived):
        return
    result.ok = False
    result.state = "error"
    if not result.evidence_flushed:
        result.stop_reason = "evidence_flush_failed"
        result.detail = str(result.phases.get("flushError") or "Failed to flush curation evidence.")
    else:
        result.stop_reason = "inner_seat_archive_owed"
        result.detail = str(
            result.phases.get("closeError")
            or f"Inner seats remain owed archival: {', '.join(owed_seats)}"
        )


@dataclass(frozen=True, slots=True)
class _FinalizeState:
    cfg: PipelineConfig
    bridge: InProcessARBridge
    backend: CurationModelBackend
    client: BatchModelClient
    draft: HandoffDraft
    provenance: ProvenanceLedger
    result: CurationRunResult
    prior_logged_call_ids: frozenset[str] = frozenset()


def _finalize_repair_run(state: _FinalizeState, out: OutputPaths) -> None:
    """Shared finalizer for scoped review-repair runs (supports cross-process call provenance)."""
    state.result.computation_ok = state.result.ok
    try:
        profile_fp = state.backend.profile_fingerprint()
    except Exception as exc:
        profile_fp = {"error": f"{type(exc).__name__}: {exc}"}
    close_ok = True
    try:
        state.client.close()
    except Exception as exc:
        close_ok = False
        state.result.phases["closeError"] = f"{type(exc).__name__}: {exc}"
    owed_seats = tuple(getattr(state.backend, "owed_seat_ids", ()))
    state.result.inner_seats_archived = close_ok and not owed_seats
    bundle = _FlushBundle(
        cfg=state.cfg,
        out=out,
        client=state.client,
        draft=state.draft,
        provenance=state.provenance,
        bridge_stats=state.bridge.stats.summary(),
        profile_fingerprint=profile_fp,
        result=state.result,
        prior_logged_call_ids=state.prior_logged_call_ids,
    )
    flush_ok = True
    try:
        handoff_err = _flush_outputs(bundle, owed_seats)
        if handoff_err is not None:
            flush_ok = False
    except Exception as exc:
        flush_ok = False
        state.result.phases["flushError"] = f"{type(exc).__name__}: {exc}"
    state.result.evidence_flushed = flush_ok
    _reconcile_finalize_status(state.result, owed_seats)
    emit_pipeline_event(
        getattr(state.cfg, "event_sink", None),
        "round_finished",
        runId=state.result.run_id,
        ok=state.result.ok,
        state=state.result.state,
        stopReason=state.result.stop_reason,
        counts=dict(state.result.counts),
        detail=state.result.detail,
    )


def _finalize_run(env: _StageExecEnv, out: OutputPaths) -> None:
    """Isolate profile fingerprinting, client close, and provenance flush so each always runs."""
    _finalize_repair_run(
        _FinalizeState(
            cfg=env.cfg,
            bridge=env.bridge,
            backend=env.backend,
            client=env.client,
            draft=env.draft,
            provenance=env.provenance,
            result=env.result,
        ),
        out,
    )


def _timed(
    phases: dict[str, Any],
    name: str,
    action: Any,
    *,
    sink: PipelineEventSink | None = None,
    run_id: str = "",
) -> Any:
    emit_pipeline_event(sink, "stage_started", stage=name, runId=run_id)
    started = time.perf_counter()
    try:
        value = action()
    except BaseException as exc:
        elapsed = round(time.perf_counter() - started, 3)
        emit_pipeline_event(
            sink,
            "stage_completed",
            stage=name,
            runId=run_id,
            ok=False,
            seconds=elapsed,
            detail=str(exc),
        )
        raise
    elapsed = round(time.perf_counter() - started, 3)
    phases[name] = {"seconds": elapsed}
    emit_pipeline_event(sink, "stage_completed", stage=name, runId=run_id, ok=True, seconds=elapsed)
    return value


@dataclass(frozen=True, slots=True)
class _FlushBundle:
    cfg: PipelineConfig
    out: OutputPaths
    client: BatchModelClient
    draft: HandoffDraft
    provenance: ProvenanceLedger
    bridge_stats: dict[str, Any]
    profile_fingerprint: dict[str, Any]
    result: CurationRunResult
    prior_logged_call_ids: frozenset[str] = frozenset()


def _write_handoff_if_needed(bundle: _FlushBundle) -> str | None:
    out, draft, provenance, client = bundle.out, bundle.draft, bundle.provenance, bundle.client
    if out.handoff.exists() or not (draft.entries or draft.records or draft.history):
        return None
    logged = set(bundle.prior_logged_call_ids) | {
        c.call_id for c in client.calls if getattr(c, "ok", True)
    }
    try:
        write_strict_handoff(out.handoff, draft, provenance, logged)
    except HarnessAbort as abort:
        return abort.detail
    return None


def _build_provenance_document(bundle: _FlushBundle, handoff_err: str | None) -> dict[str, Any]:
    cfg, client, provenance, result = bundle.cfg, bundle.client, bundle.provenance, bundle.result
    telemetry: dict[str, Any] = {
        "itemReasks": client.telemetry.item_reasks,
        "sliceOverflows": client.telemetry.slice_overflows,
        "batchHalvings": getattr(client.telemetry, "batch_halvings", 0),
        "reasoningExhaustions": getattr(client.telemetry, "reasoning_exhaustions", 0),
        "quoteDowngrades": client.telemetry.quote_downgrades,
        "unexplainedAttachDowngrades": client.telemetry.unexplained_attach_downgrades,
    }
    session_fn = getattr(client.backend, "session_telemetry", None)
    if callable(session_fn):
        raw_session = session_fn()
        if isinstance(raw_session, dict):
            telemetry["hostSeat"] = dict(raw_session)
            for key in ("retainedTokens", "peakRetainedTokens", "billedTokens", "seatRotations"):
                if key in raw_session:
                    telemetry[key] = raw_session[key]
    doc: dict[str, Any] = {
        "schema": "ar-curation-provenance/v1",
        "runId": result.run_id,
        "leafId": result.leaf_id,
        "ok": result.ok,
        "computationOk": result.ok if result.computation_ok is None else result.computation_ok,
        "evidenceFlushed": result.evidence_flushed,
        "innerSeatsArchived": result.inner_seats_archived,
        "state": result.state,
        "stopReason": result.stop_reason,
        "detail": result.detail,
        "startedAt": provenance.started_at,
        "finishedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "contractSha256": contract_sha256(),
        "profileFingerprint": bundle.profile_fingerprint,
        "callCount": len(client.calls),
        "itemCount": len(provenance.items),
        "telemetry": telemetry,
        "phases": result.phases,
        "counts": result.counts,
        "calls": [call.to_document() for call in client.calls],
        "items": [item.to_document() for item in provenance.items],
        "deterministicAlignments": provenance.deterministic_alignments,
        "dispositionFlips": provenance.disposition_flips,
        "contractPath": cfg.contract_path.as_posix(),
        "codeRoot": cfg.code_root.as_posix(),
        "memoryRoot": cfg.memory_root.as_posix(),
        "bridgeStats": bundle.bridge_stats,
        "briefsManifest": _manifest_dict(result.briefs_manifest),
    }
    if result.briefs_problem is not None:
        doc["briefsProblem"] = result.briefs_problem
    if isinstance(result.phases.get("publication"), Mapping):
        doc["publication"] = dict(result.phases["publication"])
    if handoff_err is not None:
        doc["handoffWriteError"] = handoff_err
    return doc


def _flush_outputs(bundle: _FlushBundle, owed_seats: tuple[str, ...] = ()) -> str | None:
    handoff_err = _write_handoff_if_needed(bundle)
    bundle.result.handoff_path = (
        bundle.out.handoff.as_posix() if bundle.out.handoff.is_file() else ""
    )
    if handoff_err is not None:
        bundle.result.phases["flushError"] = handoff_err
        bundle.result.evidence_flushed = False
    else:
        bundle.result.evidence_flushed = True
    _reconcile_finalize_status(bundle.result, owed_seats)
    with bundle.out.llm_calls.open("w", encoding="utf-8") as stream:
        for call in bundle.client.calls:
            stream.write(json.dumps(call.to_document(), ensure_ascii=False) + "\n")
    doc = _build_provenance_document(bundle, handoff_err)
    bundle.out.provenance.write_text(
        json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return handoff_err


__all__ = ["CurationRunResult", "OutputPaths", "run_curation_pipeline"]
