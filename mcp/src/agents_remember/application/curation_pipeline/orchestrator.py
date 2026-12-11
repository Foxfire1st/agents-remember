"""Run one leaf's guided curation through Phases 0-5 and write only the caller's outputs.

The orchestrator is the one place the six phases are ordered. It builds the backend the user
named, runs the in-process bridge, and always leaves a receipt: ``llm_calls.jsonl``,
``run_provenance.json`` and (when a strict handoff is valid) ``handoff.json`` beneath the
caller-supplied output directory. A harness stop is reported with its end word and detail,
never swallowed, and unexpected exceptions still flush receipts before propagating.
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
from .assembler import HandoffDraft, write_strict_handoff
from .config import MODEL_STOP_WORDS, HarnessAbort, PipelineConfig, StopReason
from .model_calls import PipelineModelClient, PromptTokenGate
from .phases.context import PhaseRun
from .phases.phase0_prep import run_phase0
from .phases.phase1_cards import run_phase1
from .phases.phase2_knowledge import run_phase2
from .phases.phase3_dependents import run_phase3
from .phases.phase4_commit import run_phase4
from .phases.phase5_gates import run_phase5
from .prompts import compute_template_sha256, resolve_pinned_skill_root
from .provenance import ProvenanceLedger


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
    """The three output files, all beneath the caller's directory."""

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
class RunOutputs:
    """Everything one run writes into the caller's output directory."""

    cfg: PipelineConfig
    out: OutputPaths
    ledger: ProvenanceLedger
    phases: dict[str, Any]
    result: CurationRunResult
    template_sha: str
    draft: HandoffDraft
    bridge_stats: dict[str, Any]


def run_curation_pipeline(
    cfg: PipelineConfig,
    *,
    backend: CurationModelBackend | None = None,
    fail_fast: bool = False,
) -> CurationRunResult:
    """Execute one leaf end to end; never raises a harness stop, always flushes receipts."""

    run_id = f"curate-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{uuid.uuid4().hex[:8]}"
    out = OutputPaths(cfg.out_dir)
    out.ensure()
    if out.handoff.exists():
        out.handoff.unlink()
    ledger = ProvenanceLedger()
    bridge = InProcessARBridge(cfg)
    llm = _build_model_client(cfg, bridge, backend, ledger)
    result = _initial_result(cfg, out, run_id)
    phases: dict[str, Any] = {}
    draft = HandoffDraft()
    try:
        _execute_phases(cfg, bridge, llm, (draft, ledger, phases, result))
    except HarnessAbort as abort:
        _record_abort(result, phases, abort)
        if fail_fast:
            raise
    except Exception as exc:
        _record_unexpected_error(result, phases, exc)
        raise
    finally:
        result.phases = phases
        llm.close()
        _write_outputs(
            RunOutputs(
                cfg=cfg,
                out=out,
                ledger=ledger,
                phases=phases,
                result=result,
                template_sha=_template_sha(cfg),
                draft=draft,
                bridge_stats=bridge.stats.summary(),
            )
        )
    return result


def _build_model_client(
    cfg: PipelineConfig,
    bridge: InProcessARBridge,
    backend: CurationModelBackend | None,
    ledger: ProvenanceLedger,
) -> PipelineModelClient:
    model_backend = backend or build_backend(
        load_agentic_settings(
            bridge.runtime.coordination_root,
            bridge.runtime.workspace_root,
        ),
        bridge.runtime,
    )
    gate = PromptTokenGate(
        slice_token_cap=cfg.llm.slice_token_cap,
        chunk_token_target=cfg.llm.chunk_token_target,
    )
    return PipelineModelClient(
        backend=model_backend,
        token_gate=gate,
        ledger=ledger,
        default_max_tokens=cfg.llm.max_tokens,
    )


def _initial_result(cfg: PipelineConfig, out: OutputPaths, run_id: str) -> CurationRunResult:
    return CurationRunResult(
        ok=False,
        state="running",
        stop_reason="",
        run_id=run_id,
        out_dir=cfg.out_dir.as_posix(),
        llm_calls_path=out.llm_calls.as_posix(),
        provenance_path=out.provenance.as_posix(),
        handoff_path=out.handoff.as_posix(),
    )


def _execute_phases(
    cfg: PipelineConfig,
    bridge: InProcessARBridge,
    llm: PipelineModelClient,
    state: tuple[HandoffDraft, ProvenanceLedger, dict[str, Any], CurationRunResult],
) -> None:
    draft, ledger, phases, result = state
    p0 = _timed(phases, "phase0_prep", lambda: run_phase0(cfg, bridge, llm))
    result.leaf_id = p0.leaf_id
    llm.set_leaf_shared_prefix(p0.leaf_shared_prefix)
    run = PhaseRun(cfg=cfg, p0=p0, bridge=bridge, llm=llm, draft=draft, provenance=ledger)
    p1 = _timed(phases, "phase1_cards", lambda: run_phase1(run))
    bundle = p1.post_phase1_bundle or p0.post_fix_bundle
    p2 = _timed(phases, "phase2_knowledge", lambda: run_phase2(run, bundle))
    p3 = _timed(phases, "phase3_dependents", lambda: run_phase3(run, bundle))
    if cfg.skip_phase4_5:
        result.state = "stopped"
        result.stop_reason = MODEL_STOP_WORDS[StopReason.SKIPPED_PHASE4_5]
        result.detail = "the run stopped before the writer because skip_phase4_5 was set"
        return
    p4 = _timed(phases, "phase4_commit", lambda: run_phase4(run, p1, p2, p3))
    p5 = _timed(
        phases,
        "phase5_gates",
        lambda: run_phase5(run, p1, p2, handoff_path=p4.handoff_path),
    )
    result.ok = True
    result.state = "completed"
    result.stop_reason = MODEL_STOP_WORDS[StopReason.CLOSED]
    result.counts = _counts(p1, p2, p4, p5)
    _record_phase_metrics(phases, p1, p2, p4, p5)


def _record_abort(result: CurationRunResult, phases: dict[str, Any], abort: HarnessAbort) -> None:
    result.state = "stopped"
    result.stop_reason = MODEL_STOP_WORDS.get(abort.stop_reason, abort.stop_reason.value)
    result.detail = abort.detail
    phases.setdefault("stop", {})["reason"] = abort.stop_reason.value
    phases["stop"]["detail"] = abort.detail


def _record_unexpected_error(
    result: CurationRunResult, phases: dict[str, Any], exc: Exception
) -> None:
    result.state = "error"
    result.stop_reason = MODEL_STOP_WORDS[StopReason.BACKEND_ERROR]
    result.detail = f"{type(exc).__name__}: {exc}"
    phases.setdefault("stop", {})["reason"] = type(exc).__name__
    phases["stop"]["detail"] = str(exc)


def _timed(phases: dict[str, Any], name: str, action: Any) -> Any:
    started = time.perf_counter()
    value = action()
    elapsed = round(time.perf_counter() - started, 3)
    phases[name] = {**(phases.get(name) or {}), "seconds": elapsed}
    return value


def _record_phase_metrics(
    phases: dict[str, Any], phase1: Any, phase2: Any, phase4: Any, phase5: Any
) -> None:
    phases["phase1_cards"].update(
        {
            "editedCards": len(getattr(phase1, "edited_cards", []) or []),
            "createdCards": len(getattr(phase1, "created_cards", []) or []),
            "droppedChunks": len(getattr(phase1, "dropped_chunk_errors", []) or []),
        }
    )
    phases["phase2_knowledge"].update(
        {
            "invariants": len(getattr(phase2, "invariant_outcomes", {}) or {}),
            "families": len(getattr(phase2, "family_outcomes", {}) or {}),
            "downgrades": len(getattr(phase2, "quote_grounding_downgrades", []) or []),
        }
    )
    phases["phase4_commit"].update(
        {
            "repairRounds": getattr(phase4, "repair_rounds", 0),
            "conflicts": len(getattr(phase4, "conflicts", []) or []),
        }
    )
    phases["phase5_gates"].update(
        {
            "mqcRepairRounds": getattr(phase5, "mqc_repair_rounds", 0),
            "coherenceCandidates": getattr(phase5, "candidate_count", 0),
            "coherenceJudgments": getattr(phase5, "judgment_count", 0),
        }
    )


def _counts(phase1: Any, phase2: Any, phase4: Any, phase5: Any) -> dict[str, int]:
    report = getattr(phase4, "write_report", {}) or {}
    return {
        "editedCards": len(getattr(phase1, "edited_cards", []) or []),
        "invariantDecisions": len(getattr(phase2, "invariant_outcomes", {}) or {}),
        "repairRounds": int(getattr(phase4, "repair_rounds", 0) or 0),
        "coherenceJudgments": int(getattr(phase5, "judgment_count", 0) or 0),
        "writtenEntries": len(report.get("entries") or report.get("carried") or []),
    }


def _template_sha(cfg: PipelineConfig) -> str:
    root = resolve_pinned_skill_root(cfg.pinned_skill_root)
    docs = sorted(path for path in root.rglob("*.md") if path.is_file())
    return compute_template_sha256(docs)


def _write_outputs(bundle: RunOutputs) -> None:
    out = bundle.out
    result = bundle.result
    handoff_error = _maybe_write_handoff(bundle)
    result.handoff_path = out.handoff.as_posix() if out.handoff.is_file() else ""
    bundle.ledger.write_calls_jsonl(out.llm_calls)
    document = bundle.ledger.to_document()
    document.update(
        {
            "runId": result.run_id,
            "leafId": result.leaf_id,
            "ok": result.ok,
            "state": result.state,
            "stopReason": result.stop_reason,
            "detail": result.detail,
            "phases": bundle.phases,
            "counts": result.counts,
            "templateSha256": bundle.template_sha,
            "contractPath": bundle.cfg.contract_path.as_posix(),
            "codeRoot": bundle.cfg.code_root.as_posix(),
            "memoryRoot": bundle.cfg.memory_root.as_posix(),
            "toolStats": _tool_stats(bundle.phases, bundle.bridge_stats),
        }
    )
    if handoff_error is not None:
        document["handoffWriteError"] = handoff_error
    out.provenance.write_text(
        json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def _maybe_write_handoff(bundle: RunOutputs) -> str | None:
    if bundle.out.handoff.exists():
        return None
    logged = {str(getattr(call, "call_id", "")) for call in bundle.ledger.calls}
    try:
        write_strict_handoff(bundle.out.handoff, bundle.draft, bundle.ledger, logged)
        return None
    except HarnessAbort as abort:
        if bundle.result.ok:
            raise
        return abort.detail


def _tool_stats(phases: dict[str, Any], bridge_stats: dict[str, Any]) -> dict[str, Any]:
    return {
        "phases": {
            name: {"seconds": value.get("seconds")} for name, value in sorted(phases.items())
        },
        "bridge": bridge_stats,
    }


__all__ = [
    "CurationRunResult",
    "OutputPaths",
    "run_curation_pipeline",
]
