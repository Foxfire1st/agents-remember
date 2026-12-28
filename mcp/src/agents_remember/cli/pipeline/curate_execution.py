"""Detached execution entrypoint for native guided-curation-pipeline Curator seats.

Invoked via ``python -m agents_remember.cli _curate-execution --receipt <path>``. Supports
double-fork daemonization with PID-triple / ``RELEASE_BYTE`` pipe handshake and routes all
receipt reads and mutations exclusively through ``PipelineSeatStore``.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import uuid
from collections.abc import Callable, Generator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.application.agent_binding import read_agent_binding
from agents_remember.application.curation_pipeline.backends.factory import build_backend
from agents_remember.application.curation_pipeline.config import PipelineARSettings, PipelineConfig
from agents_remember.application.curation_pipeline.formal_preflight import (
    FORMAL_VERIFICATION_REQUIRED,
)
from agents_remember.application.curation_pipeline.lease import (
    TerminationRequested,
    acquire_curation_writer_lease,
    curation_lease_path,
    sigterm_guard,
)
from agents_remember.application.curation_pipeline.orchestrator import (
    CurationRunResult,
    run_curation_pipeline,
)
from agents_remember.application.curation_pipeline.repair.scoped_repair import (
    run_scoped_review_repair,
)
from agents_remember.application.task_docs.task_doc_route_review import (
    candidate_identity_for_review,
)
from agents_remember.application.worktree_services import build_default_worktree_services
from agents_remember.canvas.explainer_binding import EXPLAINER_BINDING_ENV
from agents_remember.cli.paseo_role_recipients import is_minted_agent_id
from agents_remember.cli.pipeline.curate_outcome import (
    _build_completed_outcome,
    _capture_tree,
    _commit_and_deliver,
    _CommitTarget,
    _exception_failure_outcome,
    _failure_outcome,
    _read_receipt_safe,
    _record_terminal_failure,
)
from agents_remember.cli.pipeline.delivery_handoff import deliver_candidate_to_reviewer
from agents_remember.cli.pipeline.formal_routing import (
    check_formal_preflight_for_receipt,
    directives_from_repair_verdict,
)
from agents_remember.cli.pipeline.intake import (
    INTAKE_REVIEWER_CHECKED,
    validate_canonical_code_pass_state,
)
from agents_remember.cli.pipeline.observer_journal import journal_writer_for_receipt
from agents_remember.cli.pipeline.process_control import (
    RELEASE_BYTE,
    check_process_liveness,
    pipeline_receipt_agent_binding,
    pipeline_runner_stderr_path,
    pipeline_scratch_dir,
    read_process_identity,
)
from agents_remember.cli.pipeline.seat_store import (
    PipelineExecutionError,
    PipelineSeatStore,
    is_closing_receipt,
    is_guided_pipeline_receipt,
    now_iso,
    pipeline_inner_seat_ids,
    pipeline_profile_observed_effort,
    record_pipeline_inner_seat_event,
    same_live_pipeline_execution,
)
from agents_remember.kernel.agentic_settings import CuratorProfileSettings, load_agentic_settings
from agents_remember.kernel.file_lock import FileLease
from agents_remember.kernel.primitives.checkout_coordination import (
    declare_lifecycle_operation_process,
    declared_execution_mode,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, load_config
from agents_remember.models.task_doc import TaskDocumentRef
from agents_remember.tasks.document_refs import TaskDocumentTopology
from agents_remember.worktrees.services import bind_worktree_services
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract

COMMAND = "_curate-execution"


def _parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog=COMMAND, add_help=False)
    p.add_argument("--receipt", required=True, type=Path)
    p.add_argument("--repair-verdict", type=Path, default=None)
    p.add_argument("--daemonize", action="store_true")
    p.add_argument("--id-fd", type=int, default=None)
    p.add_argument("--go-fd", type=int, default=None)
    return p.parse_args(argv)


def _stderr_log_for_receipt(receipt_path: Path) -> Path | None:
    rec = _read_receipt_safe(receipt_path)
    if rec is None:
        return None
    if isinstance(rec.get("runnerStderrLog"), str) and rec["runnerStderrLog"].strip():
        return Path(rec["runnerStderrLog"])
    spec = rec.get("pipelineLaunchSpec")
    if isinstance(spec, Mapping) and isinstance(spec.get("worktreeGroup"), str):
        with contextlib.suppress(KeyError, ValueError):
            return pipeline_runner_stderr_path(
                Path(spec["worktreeGroup"]), uuid.UUID(str(rec["requestId"]))
            )
    return None


def _daemonize_and_await_release(id_fd: int, go_fd: int, stderr_log: Path | None = None) -> bool:
    """Double-fork to PID 1, publish identity+build on ``id_fd``, require ``RELEASE_BYTE``."""
    for step in (0, 1):
        if os.fork() > 0:
            os.close(id_fd)
            os.close(go_fd)
            os._exit(0)
        if step == 0:
            os.setsid()
    identity = read_process_identity(os.getpid())
    if identity is None:
        os.close(id_fd)
        os.close(go_fd)
        os._exit(1)
    os.write(id_fd, (json.dumps(identity, sort_keys=True) + "\n").encode("utf-8"))
    os.close(id_fd)
    try:
        token = os.read(go_fd, 1)
    finally:
        os.close(go_fd)
    if token != RELEASE_BYTE:
        os._exit(0)
    _redirect_stdio(stderr_log)
    return True


def _redirect_stdio(stderr_log: Path | None = None) -> None:
    devnull_fd = os.open(os.devnull, os.O_RDWR)
    err_fd: int | None = None
    try:
        os.dup2(devnull_fd, 0)
        os.dup2(devnull_fd, 1)
        if stderr_log is not None:
            with contextlib.suppress(OSError):
                stderr_log.parent.mkdir(parents=True, exist_ok=True)
                err_fd = os.open(stderr_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        os.dup2(err_fd if err_fd is not None else devnull_fd, 2)
    finally:
        if devnull_fd > 2:
            os.close(devnull_fd)
        if err_fd is not None and err_fd > 2:
            os.close(err_fd)


def _record_baseline_memory_tree(
    receipt_path: Path, receipt: dict[str, Any], memory_root: Path
) -> None:
    if isinstance(receipt.get("baselineMemoryTree"), str) and receipt["baselineMemoryTree"]:
        return
    baseline = _capture_tree(memory_root)
    if baseline == "unreadable":
        return

    def _reduce(cur: dict[str, Any]) -> dict[str, Any] | None:
        if not same_live_pipeline_execution(cur, receipt) or cur.get("baselineMemoryTree"):
            return None
        cur["baselineMemoryTree"] = baseline
        cur["updatedAt"] = now_iso()
        return cur

    if PipelineSeatStore.transition(receipt_path, None, _reduce, touch_updated_at=False).committed:
        receipt["baselineMemoryTree"] = baseline


def _has_authority_mismatch(
    runtime: McpRuntimeConfig,
    contract: WorktreeContract,
    spec: Mapping[str, Any],
    receipt_path: Path,
) -> bool:
    coord = runtime.coordination_root.resolve()
    return (
        coord != Path(spec["coordinationRoot"]).resolve()
        or contract.coordination_root.resolve() != coord
        or not receipt_path.resolve().is_relative_to(contract.coordination_root.resolve())
    )


def _verify_checked_code_lane(
    receipt: Mapping[str, Any], runtime: McpRuntimeConfig, contract: WorktreeContract
) -> None:
    ev = receipt.get("intakeEvidence")
    rec_id = ev.get("candidateIdentity") if isinstance(ev, Mapping) else None
    live_id = candidate_identity_for_review(
        runtime, contract, contract.repo_name, {"reviewKind": "code"}
    )
    if not rec_id or not live_id or live_id != rec_id:
        raise PipelineExecutionError(
            f"Candidate code identity drifted (checked={rec_id!r}, live={live_id!r})."
        )
    sel = receipt.get("selection")
    raw_ref = sel.get("taskDocumentRef") if isinstance(sel, Mapping) else None
    if not isinstance(raw_ref, Mapping):
        raise PipelineExecutionError("Checked code review lane requires selection.taskDocumentRef.")
    doc = (
        TaskDocumentTopology(Path(runtime.coordination_root))
        .resolve(TaskDocumentRef.model_validate(raw_ref))
        .document
    )
    validate_canonical_code_pass_state(
        doc.reviewState, doc.routeReview, worker_assumptions=doc.workerAssumptions
    )
    if doc.reviewState is None or doc.reviewState.candidateIdentity != str(rec_id):
        raise PipelineExecutionError(
            "Code review candidateIdentity drifted from checked intake evidence before Stage 0."
        )


def _verify_execution_authority(
    receipt_path: Path,
    receipt: Mapping[str, Any],
    runtime: McpRuntimeConfig,
    contract: WorktreeContract,
) -> None:
    spec = receipt["pipelineLaunchSpec"]
    if _has_authority_mismatch(runtime, contract, spec, receipt_path):
        raise PipelineExecutionError(
            "Execution coordination root or receipt path failed authority check."
        )
    if contract.worktree_group.resolve() != Path(spec["worktreeGroup"]).resolve():
        raise PipelineExecutionError(
            "Reloaded series contract worktreeGroup drifted from launch spec."
        )
    if contract.repo_name != spec["repoId"] or (contract.leaf_id or "") != str(spec["leafId"]):
        raise PipelineExecutionError(
            "Reloaded series contract repoId/leafId drifted from launch spec."
        )
    if receipt.get("intakeMode") == INTAKE_REVIEWER_CHECKED:
        _verify_checked_code_lane(receipt, runtime, contract)


def _verify_profile_identity(
    profile_name: str, profile: CuratorProfileSettings | None, spec: Mapping[str, Any]
) -> None:
    if profile is None or profile.kind != spec.get("profileKind"):
        raise PipelineExecutionError(f"Profile {profile_name!r} drifted from launch spec kind.")
    expected_target = spec.get("profileTarget")
    actual_target = profile.base_url if profile.kind == "openai_compatible" else profile.harness
    if expected_target is not None and actual_target != expected_target:
        raise PipelineExecutionError(f"Profile {profile_name!r} endpoint/harness drifted.")
    if "profileModel" in spec and profile.model != spec.get("profileModel"):
        raise PipelineExecutionError(f"Profile {profile_name!r} model drifted.")
    actual_effort = pipeline_profile_observed_effort(profile)
    if "profileEffort" in spec:
        exp_effort = spec.get("profileEffort")
        if not isinstance(exp_effort, str) or actual_effort != exp_effort:
            raise PipelineExecutionError(f"Profile {profile_name!r} effort drifted.")
    elif "profileModel" in spec and actual_effort is not None:
        raise PipelineExecutionError(f"Profile {profile_name!r} effort drifted (expected=None).")


def _validate_authorized_receipt_identity(
    receipt: dict[str, Any], *, repair_verdict_path: Path | None, daemonized: bool
) -> None:
    agent_id = receipt.get("agentId")
    if (
        not is_guided_pipeline_receipt(receipt)
        or receipt.get("role") != "curator"
        or not isinstance(agent_id, str)
        or not is_minted_agent_id(agent_id)
    ):
        raise PipelineExecutionError(
            "Receipt does not authorize a guided-pipeline Curator execution."
        )
    if is_closing_receipt(receipt) or isinstance(receipt.get("retiredBy"), dict):
        raise PipelineExecutionError(
            "Guided-pipeline Curator receipt is closing or already retired."
        )
    if str(receipt.get("status") or "") not in {"starting", "running"}:
        raise PipelineExecutionError(f"Receipt status {receipt.get('status')!r} is not runnable.")
    verified = read_agent_binding(pipeline_receipt_agent_binding(receipt).environment())
    if verified is None or verified.role != "curator":
        raise PipelineExecutionError(
            "Guided-pipeline Curator receipt failed AgentBinding validation."
        )
    if daemonized:
        proc = receipt.get("pipelineProcess")
        if (
            not isinstance(proc, Mapping)
            or proc.get("pid") != os.getpid()
            or check_process_liveness(proc) != "alive"
        ):
            raise PipelineExecutionError(
                "Detached child PID does not match published pipelineProcess."
            )
    if repair_verdict_path is not None:
        rec_v = receipt.get("repairVerdictPath")
        if (
            not isinstance(rec_v, str)
            or not rec_v.strip()
            or Path(rec_v).resolve() != repair_verdict_path.resolve()
        ):
            raise PipelineExecutionError(
                "Repair verdict path does not match receipt repairVerdictPath."
            )


@dataclass(frozen=True, slots=True)
class _LoadedExecutionInputs:
    runtime: McpRuntimeConfig
    contract: WorktreeContract
    memory_root: Path
    report_path: Path
    round_dir: Path


def _make_inner_seat_callback(
    receipt_path: Path, receipt: Mapping[str, Any]
) -> Callable[[str, str], None]:
    def _on_seat_change(event: str, seat_id: str) -> None:
        recorded = record_pipeline_inner_seat_event(
            receipt_path, event, seat_id, expected_receipt=receipt
        )
        if event in {"minted", "created"} and recorded is None:
            raise TerminationRequested(
                "Guided curation receipt closed, retired, or changed before inner seat launch."
            )

    return _on_seat_change


def _run_bound_pipeline(
    receipt_path: Path,
    receipt: Mapping[str, Any],
    loaded: _LoadedExecutionInputs,
    repair_verdict_path: Path | None = None,
) -> tuple[CurationRunResult, str, str]:
    spec = receipt["pipelineLaunchSpec"]
    profile_name = str(spec["profileName"])
    runtime, contract, mem_root = loaded.runtime, loaded.contract, loaded.memory_root
    _verify_execution_authority(receipt_path, receipt, runtime, contract)
    settings = load_agentic_settings(runtime.coordination_root, contract.code_worktree)
    _verify_profile_identity(
        profile_name, settings.curator_pipeline.profiles.get(profile_name), spec
    )
    preflight = check_formal_preflight_for_receipt(
        runtime,
        receipt,
        contract=contract,
        repair_directives=directives_from_repair_verdict(repair_verdict_path),
    )
    if preflight.refuse:
        return (
            CurationRunResult(
                ok=False,
                state="failed",
                stop_reason=FORMAL_VERIFICATION_REQUIRED,
                run_id=str(receipt.get("requestId") or ""),
                leaf_id=str(spec.get("leafId") or ""),
                out_dir=loaded.round_dir.as_posix(),
                phases={
                    "preflight": {"refused": True},
                    "stop": {"reason": FORMAL_VERIFICATION_REQUIRED},
                },
                detail=preflight.detail,
                computation_ok=False,
                evidence_flushed=True,
                inner_seats_archived=True,
            ),
            _capture_tree(contract.code_worktree),
            _capture_tree(mem_root),
        )
    writer = journal_writer_for_receipt(receipt)
    backend = build_backend(
        settings,
        runtime,
        profile_name,
        on_seat_change=_make_inner_seat_callback(receipt_path, receipt),
        verify_exclusion=True,
    )
    if writer is not None and callable(set_cb := getattr(backend, "set_event_callback", None)):
        set_cb(writer.emit)
    cfg = PipelineConfig(
        contract_path=Path(spec["contractPath"]).resolve(),
        code_root=contract.code_worktree.resolve(),
        memory_root=mem_root.resolve(),
        out_dir=loaded.round_dir.resolve(),
        config_path=runtime.config_path,
        ar=PipelineARSettings(
            repo_id=contract.repo_name, coordination_root=runtime.coordination_root
        ),
        event_sink=writer,
        writer_lease_held=True,
    )
    try:
        if repair_verdict_path is not None:
            result = run_scoped_review_repair(
                cfg,
                repair_verdict_path=repair_verdict_path,
                expected_verdict_sha256=str(receipt.get("repairVerdictSha256") or ""),
                backend=backend,
            )
        else:
            result = run_curation_pipeline(cfg, backend=backend)
        return result, _capture_tree(contract.code_worktree), _capture_tree(mem_root)
    except TerminationRequested as term:
        finalized = term.run_result if isinstance(term.run_result, CurationRunResult) else None
        if finalized is None:
            inner_left = pipeline_inner_seat_ids(_read_receipt_safe(receipt_path) or {})
            finalized = CurationRunResult(
                ok=False,
                state="stopped",
                stop_reason="terminated",
                run_id=str(receipt.get("requestId") or ""),
                leaf_id=str(spec.get("leafId") or ""),
                out_dir=loaded.round_dir.as_posix(),
                detail=str(term),
                computation_ok=False,
                evidence_flushed=False,
                inner_seats_archived=not inner_left,
            )
        return finalized, _capture_tree(contract.code_worktree), _capture_tree(mem_root)


@contextlib.contextmanager
def _bound_curator_environment(receipt: Mapping[str, Any]) -> Generator[None]:
    """Bind Curator ``AgentBinding`` env vars and strip ``AR_EXPLAINER_BINDING`` with save/restore."""
    target_env = pipeline_receipt_agent_binding(receipt).environment()
    saved = {k: os.environ.get(k) for k in (*target_env.keys(), EXPLAINER_BINDING_ENV)}
    os.environ.update(target_env)
    os.environ.pop(EXPLAINER_BINDING_ENV, None)
    try:
        yield
    finally:
        for key, prev in saved.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev


def _load_execution_inputs(receipt: Mapping[str, Any]) -> _LoadedExecutionInputs:
    spec = receipt["pipelineLaunchSpec"]
    report_path = Path(receipt["report"]["canonicalPath"]).resolve()
    runtime = load_config(Path(spec["configPath"]))
    contract = load_contract(Path(spec["contractPath"]))
    if contract.memory_worktree is None:
        raise PipelineExecutionError("Leaf series contract records no memory worktree.")
    round_dir = pipeline_scratch_dir(
        contract.worktree_group,
        uuid.UUID(str(receipt["requestId"])),
        int(receipt.get("repairRound") or 1),
    )
    round_dir.mkdir(parents=True, exist_ok=True)
    return _LoadedExecutionInputs(
        runtime, contract, contract.memory_worktree, report_path, round_dir
    )


def _fail_or_reraise(target: _CommitTarget, outcome: dict[str, Any], error: BaseException) -> int:
    _record_terminal_failure(target, outcome)
    if not isinstance(error, (Exception, TerminationRequested)):
        raise error
    return 1


def _acquire_and_run(
    receipt_path: Path,
    receipt: dict[str, Any],
    loaded: _LoadedExecutionInputs,
    repair_verdict_path: Path | None,
) -> int:
    if _has_authority_mismatch(
        loaded.runtime, loaded.contract, receipt["pipelineLaunchSpec"], receipt_path
    ):
        return _record_terminal_failure(
            _CommitTarget(receipt_path, receipt, None, loaded.report_path, loaded.round_dir),
            _failure_outcome(
                "authority_mismatch",
                "Execution coordination root or receipt path failed authority check.",
                loaded.contract.code_worktree,
                loaded.memory_root,
            ),
        )
    target = _CommitTarget(
        receipt_path, receipt, loaded.runtime, loaded.report_path, loaded.round_dir
    )
    try:
        lease = acquire_curation_writer_lease(loaded.contract.coordination_root, loaded.memory_root)
    except BaseException as err:
        return _fail_or_reraise(
            target,
            _exception_failure_outcome(
                err, receipt_path, loaded.contract.code_worktree, loaded.memory_root
            ),
            err,
        )
    if lease is None:
        lease_file = curation_lease_path(loaded.contract.coordination_root, loaded.memory_root)
        return _record_terminal_failure(
            target,
            _failure_outcome(
                "memory_writer_busy",
                f"Another guided curation writer holds the lease ({lease_file}).",
                loaded.contract.code_worktree,
                loaded.memory_root,
            ),
        )
    return _run_leased_pipeline(
        receipt_path, receipt, loaded, lease, repair_verdict_path=repair_verdict_path
    )


def execute_pipeline_receipt(
    receipt_path: Path, *, repair_verdict_path: Path | None = None, daemonized: bool = False
) -> int:
    """Bind worktree services, acquire shared writer lease, execute curation/repair, and deliver."""
    if declared_execution_mode() is None:
        declare_lifecycle_operation_process()
    bind_worktree_services(build_default_worktree_services())
    receipt = _read_receipt_safe(receipt_path)
    if receipt is None:
        return 1
    try:
        _validate_authorized_receipt_identity(
            receipt, repair_verdict_path=repair_verdict_path, daemonized=daemonized
        )
    except ValueError:
        return 1
    spec = receipt["pipelineLaunchSpec"]
    report_path = Path(receipt["report"]["canonicalPath"]).resolve()
    try:
        loaded = _load_execution_inputs(receipt)
    except BaseException as err:
        term = isinstance(err, TerminationRequested)
        return _fail_or_reraise(
            _CommitTarget(
                receipt_path,
                receipt,
                None,
                report_path,
                Path(spec.get("scratchRoot") or report_path.parent),
            ),
            _failure_outcome(
                "terminated" if term else "backend_error",
                f"{type(err).__name__}: {err}",
                None,
                None,
                evidenceFlushed=False,
                internalReason="terminated" if term else "startup_error",
                lastStage="startup",
            ),
            err,
        )
    return _acquire_and_run(receipt_path, receipt, loaded, repair_verdict_path)


def _run_leased_pipeline(
    receipt_path: Path,
    receipt: dict[str, Any],
    loaded: _LoadedExecutionInputs,
    lease: FileLease,
    *,
    repair_verdict_path: Path | None,
) -> int:
    failed_outcome: dict[str, Any] | None = None
    run_output: tuple[CurationRunResult, str, str] | None = None
    reraised: BaseException | None = None
    target = _CommitTarget(
        receipt_path, receipt, loaded.runtime, loaded.report_path, loaded.round_dir
    )
    with _bound_curator_environment(receipt), sigterm_guard():
        try:
            _record_baseline_memory_tree(receipt_path, receipt, loaded.memory_root)
            run_output = _run_bound_pipeline(receipt_path, receipt, loaded, repair_verdict_path)
        except BaseException as err:
            failed_outcome = _exception_failure_outcome(
                err, receipt_path, loaded.contract.code_worktree, loaded.memory_root
            )
            if not isinstance(err, (Exception, TerminationRequested)):
                reraised = err
        finally:
            lease.close()
        if failed_outcome is None and run_output is not None:
            try:
                outcome, overall_ok = _build_completed_outcome(receipt_path, *run_output)
                return _commit_and_deliver(
                    target,
                    outcome,
                    overall_ok=overall_ok,
                    candidate_sender=deliver_candidate_to_reviewer,
                )
            except BaseException as err:
                failed_outcome = _exception_failure_outcome(
                    err, receipt_path, loaded.contract.code_worktree, loaded.memory_root
                )
                if not isinstance(err, (Exception, TerminationRequested)):
                    reraised = err
        rc = _record_terminal_failure(
            target,
            failed_outcome
            or _failure_outcome(
                "backend_error",
                "Guided curation run exited without result.",
                loaded.contract.code_worktree,
                loaded.memory_root,
            ),
        )
        if reraised is not None:
            raise reraised
        return rc


def main(argv: list[str] | None = None) -> int:
    """Entrypoint invoked by ``cli/__main__.py`` for ``_curate-execution``."""
    args = _parse_args(sys.argv[1:] if argv is None else list(argv))
    resolved = args.receipt.resolve()
    if args.daemonize:
        if args.id_fd is None or args.go_fd is None:
            raise PipelineExecutionError("--daemonize requires --id-fd and --go-fd")
        _daemonize_and_await_release(args.id_fd, args.go_fd, _stderr_log_for_receipt(resolved))
    repair_v = args.repair_verdict.resolve() if args.repair_verdict is not None else None
    return execute_pipeline_receipt(
        resolved, repair_verdict_path=repair_v, daemonized=bool(args.daemonize)
    )


__all__ = ["COMMAND", "execute_pipeline_receipt", "main"]
