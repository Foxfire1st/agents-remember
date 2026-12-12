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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agents_remember.application.curation_pipeline.backends.factory import build_backend
from agents_remember.application.curation_pipeline.backends.protocol import CurationModelBackend
from agents_remember.kernel.agentic_settings import load_agentic_settings

from .ar_bridge import InProcessARBridge
from .assembler import HandoffDraft, ProvenanceLedger, write_strict_handoff
from .batching import BatchModelClient
from .config import MODEL_STOP_WORDS, HarnessAbort, PipelineConfig, StopReason
from .prompts import build_system_contract, contract_sha256
from .stage0_prep import run_stage0
from .stage1_cards import Stage1Inputs, run_stage1
from .stage2_knowledge import Stage2Inputs, run_stage2
from .stage3_publish import Stage3Inputs, run_stage3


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
    phases: dict[str, Any] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    detail: str = ""

    def to_document(self) -> dict[str, Any]:
        return {
            "schema": "ar-curation-run/v1",
            "ok": self.ok,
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
        }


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


def _execute_stages(env: _StageExecEnv) -> None:
    s0 = _timed(
        env.phases,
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
    s1 = _timed(
        env.phases,
        "stage1_cards",
        lambda: run_stage1(
            Stage1Inputs(env.cfg, s0, env.bridge, env.client, env.draft, env.provenance)
        ),
    )
    s2 = _timed(
        env.phases,
        "stage2_knowledge",
        lambda: run_stage2(
            Stage2Inputs(env.cfg, s0, s1.post_stage1_bundle, env.client, env.draft, env.provenance)
        ),
    )
    s3 = _timed(
        env.phases,
        "stage3_publish",
        lambda: run_stage3(
            Stage3Inputs(env.cfg, s0, s1, s2, env.bridge, env.client, env.draft, env.provenance)
        ),
    )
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
    try:
        _execute_stages(env)
    except HarnessAbort as abort:
        result.state = "stopped"
        result.stop_reason = MODEL_STOP_WORDS.get(abort.stop_reason, abort.stop_reason.value)
        result.detail = abort.detail
        phases["stop"] = {"reason": abort.stop_reason.value, "detail": abort.detail}
        if fail_fast:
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


def _finalize_run(env: _StageExecEnv, out: OutputPaths) -> None:
    """Isolate profile fingerprinting, client close, and provenance flush so each always runs."""
    try:
        profile_fp = env.backend.profile_fingerprint()
    except Exception as exc:
        profile_fp = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        env.client.close()
    except Exception as exc:
        env.result.phases["closeError"] = f"{type(exc).__name__}: {exc}"
    try:
        _flush_outputs(
            _FlushBundle(
                cfg=env.cfg,
                out=out,
                client=env.client,
                draft=env.draft,
                provenance=env.provenance,
                bridge_stats=env.bridge.stats.summary(),
                profile_fingerprint=profile_fp,
                result=env.result,
            )
        )
    except Exception as exc:
        env.result.phases["flushError"] = f"{type(exc).__name__}: {exc}"


def _timed(phases: dict[str, Any], name: str, action: Any) -> Any:
    started = time.perf_counter()
    value = action()
    phases[name] = {"seconds": round(time.perf_counter() - started, 3)}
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


def _write_handoff_if_needed(bundle: _FlushBundle) -> str | None:
    out, draft, provenance, client = bundle.out, bundle.draft, bundle.provenance, bundle.client
    if out.handoff.exists() or not (draft.entries or draft.records or draft.history):
        return None
    try:
        write_strict_handoff(out.handoff, draft, provenance, {c.call_id for c in client.calls})
    except HarnessAbort as abort:
        return abort.detail
    return None


def _build_provenance_document(bundle: _FlushBundle, handoff_err: str | None) -> dict[str, Any]:
    cfg, client, provenance, result = bundle.cfg, bundle.client, bundle.provenance, bundle.result
    telemetry: dict[str, Any] = {
        "itemReasks": client.telemetry.item_reasks,
        "sliceOverflows": client.telemetry.slice_overflows,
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
    }
    if handoff_err is not None:
        doc["handoffWriteError"] = handoff_err
    return doc


def _flush_outputs(bundle: _FlushBundle) -> None:
    handoff_err = _write_handoff_if_needed(bundle)
    bundle.result.handoff_path = (
        bundle.out.handoff.as_posix() if bundle.out.handoff.is_file() else ""
    )
    with bundle.out.llm_calls.open("w", encoding="utf-8") as stream:
        for call in bundle.client.calls:
            stream.write(json.dumps(call.to_document(), ensure_ascii=False) + "\n")
    doc = _build_provenance_document(bundle, handoff_err)
    bundle.out.provenance.write_text(
        json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


__all__ = ["CurationRunResult", "OutputPaths", "run_curation_pipeline"]
