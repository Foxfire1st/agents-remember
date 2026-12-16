"""Internal detached execution entrypoint for native guided-curation-pipeline Curator seats.

Invoked strictly via ``python -m agents_remember.cli _curate-execution --receipt <path>`` so
``cli/__main__.py`` binds ``host_port`` and this module binds ``worktree_services`` before
executing Stage 0-3. When ``--daemonize`` is passed, double-forks into a PID-1-reparented
grandchild (zero zombies), publishes ``(pid, startTicks, bootId, buildIdentity)`` on ``--id-fd``,
waits for the positive release byte ``b'G'`` on ``--go-fd`` before touching any worktree, and
redirects ``stderr`` to ``<scratch>/curator-pipeline/<requestId>/runner.stderr.log``.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from agents_remember.application.agent_binding import read_agent_binding
from agents_remember.application.curation_pipeline.backends.factory import build_backend
from agents_remember.application.curation_pipeline.config import (
    PipelineARSettings,
    PipelineConfig,
)
from agents_remember.application.curation_pipeline.lease import (
    TerminationRequested,
    acquire_curation_writer_lease,
    curation_lease_path,
    defer_sigterm_during_commit,
    sigterm_guard,
)
from agents_remember.application.curation_pipeline.orchestrator import (
    CurationRunResult,
    run_curation_pipeline,
)
from agents_remember.application.curation_pipeline.stage3_review_repair import (
    run_scoped_review_repair,
)
from agents_remember.application.task_docs.task_doc_route_review import (
    candidate_identity_for_review,
)
from agents_remember.application.worktree_services import build_default_worktree_services
from agents_remember.canvas.explainer_binding import EXPLAINER_BINDING_ENV
from agents_remember.cli.paseo_role_recipients import is_minted_agent_id
from agents_remember.cli.role_pipeline_intake import (
    INTAKE_REVIEWER_CHECKED,
    deliver_candidate_to_reviewer,
)
from agents_remember.cli.role_pipeline_seat import (
    RELEASE_BYTE,
    check_process_liveness,
    is_guided_pipeline_receipt,
    pipeline_inner_seat_ids,
    pipeline_profile_observed_effort,
    pipeline_receipt_agent_binding,
    pipeline_runner_stderr_path,
    pipeline_scratch_dir,
    read_process_identity,
    record_pipeline_inner_seat_event,
)
from agents_remember.kernel.agentic_settings import load_agentic_settings
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.kernel.primitives.checkout_coordination import (
    declare_lifecycle_operation_process,
    declared_execution_mode,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, load_config
from agents_remember.models.task_doc import TaskDocumentRef
from agents_remember.tasks.document_refs import TaskDocumentTopology
from agents_remember.worktrees.modules.git import worktree_candidate_tree
from agents_remember.worktrees.role_reports import collect_execution_reports
from agents_remember.worktrees.services import bind_worktree_services
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract

COMMAND = "_curate-execution"


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=COMMAND, add_help=False)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--repair-verdict", type=Path, default=None)
    parser.add_argument("--daemonize", action="store_true")
    parser.add_argument("--id-fd", type=int, default=None)
    parser.add_argument("--go-fd", type=int, default=None)
    return parser.parse_args(argv)


def _stderr_log_for_receipt(receipt_path: Path) -> Path | None:
    try:
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    recorded = receipt.get("runnerStderrLog")
    if isinstance(recorded, str) and recorded.strip():
        return Path(recorded)
    spec = receipt.get("pipelineLaunchSpec")
    if isinstance(spec, Mapping) and isinstance(spec.get("worktreeGroup"), str):
        try:
            return pipeline_runner_stderr_path(
                Path(spec["worktreeGroup"]), uuid.UUID(str(receipt["requestId"]))
            )
        except (KeyError, ValueError):
            return None
    return None


def _daemonize_and_await_release(id_fd: int, go_fd: int, stderr_log: Path | None = None) -> bool:
    """Double-fork to PID 1, publish identity+build on ``id_fd``, require ``RELEASE_BYTE``."""
    first_pid = os.fork()
    if first_pid > 0:
        os.close(id_fd)
        os.close(go_fd)
        os._exit(0)
    os.setsid()
    second_pid = os.fork()
    if second_pid > 0:
        os.close(id_fd)
        os.close(go_fd)
        os._exit(0)
    identity = read_process_identity(os.getpid())
    if identity is None:
        os.close(id_fd)
        os.close(go_fd)
        os._exit(1)
    payload = (json.dumps(identity, sort_keys=True) + "\n").encode("utf-8")
    os.write(id_fd, payload)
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


def _capture_tree(root: Path | None) -> str:
    if root is None or not root.is_dir():
        return "unreadable"
    try:
        with TemporaryDirectory(prefix="ar-curate-tree-") as tmp:
            return worktree_candidate_tree(root, Path(tmp) / "index")
    except Exception:
        return "unreadable"


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, text.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _append_report_sections(
    lines: list[str],
    receipt: Mapping[str, Any],
    outcome: Mapping[str, Any],
) -> None:
    if (receipt.get("intakeMode") or "unknown") == "standalone-dashboard":
        lines.extend(
            [
                "",
                "## Intake Disclosure",
                "",
                "Standalone Dashboard launch on a leaf with no Reviewer seat. Code review PASS "
                "evidence was not Reviewer-checked before this curation run.",
            ]
        )
    intake_ev = receipt.get("intakeEvidence")
    if isinstance(intake_ev, Mapping) and intake_ev.get("verdictRef"):
        lines.extend(
            [
                "",
                "## Checked Reviewer Intake",
                "",
                f"- Code round: `{intake_ev.get('round')}`",
                f"- Verdict ref: `{intake_ev.get('verdictRef')}`",
                f"- Verified candidateIdentity: `{intake_ev.get('candidateIdentity')}`",
            ]
        )
    pending = outcome.get("pendingDelivery")
    if isinstance(pending, Mapping):
        lines.extend(
            [
                "",
                "## Pending Delivery",
                "",
                f"- State: `{pending.get('state')}`",
                f"- Recipient role: `{pending.get('recipientRole')}`",
                f"- Reason: {pending.get('reason')}",
            ]
        )
        if pending.get("heldMessageId"):
            lines.append(f"- Held message ID: `{pending['heldMessageId']}`")
        if pending.get("reportingManagerAgentId"):
            lines.append(
                f"- Live Manager reporting recipient: `{pending['reportingManagerAgentId']}`"
            )
    detail = str(outcome.get("detail") or "").strip()
    if detail:
        lines.extend(["", "## Detail", "", detail])
    prior_rounds = receipt.get("roundHistory")
    if isinstance(prior_rounds, list) and prior_rounds:
        lines.extend(["", "## Prior Rounds", ""])
        for entry in prior_rounds:
            if isinstance(entry, Mapping):
                lines.append(
                    f"- Round `{entry.get('round')}`: status=`{entry.get('status')}` "
                    f"stopReason=`{entry.get('stopReason')}` memoryTree=`{entry.get('memoryTree')}` "
                    f"scratch=`{entry.get('roundDir')}`"
                )


def _render_cumulative_report(
    receipt: Mapping[str, Any],
    outcome: Mapping[str, Any],
    round_dir: Path,
) -> str:
    spec = receipt.get("pipelineLaunchSpec") or {}
    leaf_id = spec.get("leafId") or "unknown"
    intake_mode = receipt.get("intakeMode") or "unknown"
    profile = receipt.get("pipelineProfile") or spec.get("profileName") or "unknown"
    round_num = int(receipt.get("repairRound") or 1)
    stderr_log = (
        receipt.get("runnerStderrLog") or (round_dir.parent / "runner.stderr.log").as_posix()
    )
    lines = [
        f"# Guided Curation Summary — {leaf_id}",
        "",
        f"- **Request ID:** `{receipt.get('requestId')}`",
        f"- **Agent ID:** `{receipt.get('agentId')}`",
        f"- **Profile:** `{profile}`",
        f"- **Intake Mode:** `{intake_mode}`",
        f"- **Round:** `{round_num}`",
        f"- **Status:** `{outcome.get('status')}`",
        f"- **Stop Reason:** `{outcome.get('stopReason')}`",
        f"- **Code Tree:** `{outcome.get('codeTree')}`",
        f"- **Memory Tree:** `{outcome.get('memoryTree')}`",
        "",
        "## Status Dimensions",
        "",
        f"- `computationOk`: `{outcome.get('computationOk')}`",
        f"- `evidenceFlushed`: `{outcome.get('evidenceFlushed')}`",
        f"- `innerSeatsArchived`: `{outcome.get('innerSeatsArchived')}`",
        f"- `handoffDelivered`: `{outcome.get('handoffDelivered')}`",
    ]
    _append_report_sections(lines, receipt, outcome)
    ckpt_path = outcome.get("checkpointPath")
    lines.extend(
        [
            "",
            "## Round Artifacts",
            "",
            f"- Scratch round directory: `{round_dir.as_posix()}`",
            f"- Runner stderr log: `{stderr_log}`",
            f"- Provenance: `{(round_dir / 'run_provenance.json').as_posix()}`",
            f"- Call log: `{(round_dir / 'llm_calls.jsonl').as_posix()}`",
            f"- Handoff JSON: `{(round_dir / 'handoff.json').as_posix()}`",
            *(
                [f"- Post-MQC checkpoint: `{ckpt_path}`"]
                if isinstance(ckpt_path, str) and ckpt_path
                else []
            ),
            "",
        ]
    )
    return "\n".join(lines)


def _same_live_execution_seat(current: dict[str, Any], expected: Mapping[str, Any]) -> bool:
    from agents_remember.cli.role_launch_receipts import _leaf_is_closing  # noqa: PLC0415

    return (
        current.get("requestId") == expected.get("requestId")
        and current.get("agentId") == expected.get("agentId")
        and current.get("heldStoreGeneration") == expected.get("heldStoreGeneration")
        and not _leaf_is_closing(current)
        and not isinstance(current.get("retiredBy"), dict)
    )


def _commit_terminal_receipt(
    receipt_path: Path,
    expected_receipt: Mapping[str, Any],
    outcome: dict[str, Any],
    report_path: Path,
) -> dict[str, Any] | None:
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    with exclusive_file_lock(receipt_path, "role execution receipt"):
        if not receipt_path.is_file():
            return None
        current = json.loads(receipt_path.read_text(encoding="utf-8"))
        if not _same_live_execution_seat(current, expected_receipt):
            return None
        now = _now_iso()
        current["status"] = outcome["status"]
        current["stopReason"] = outcome["stopReason"]
        current["detail"] = outcome["detail"]
        prev_outcome = current.get("pipelineOutcome")
        prev_round = int(current.get("repairRound") or 1)
        if isinstance(prev_outcome, Mapping) and prev_outcome.get("memoryTree") and prev_round > 1:
            history = list(current.get("roundHistory") or ())
            if not any(
                isinstance(h, Mapping) and h.get("memoryTree") == prev_outcome.get("memoryTree")
                for h in history
            ):
                history.append(
                    {
                        "round": prev_round - 1,
                        "status": prev_outcome.get("status"),
                        "stopReason": prev_outcome.get("stopReason"),
                        "memoryTree": prev_outcome.get("memoryTree"),
                        "roundDir": prev_outcome.get("roundDir") or "",
                    }
                )
                current["roundHistory"] = history
        current["pipelineOutcome"] = dict(outcome)
        current["updatedAt"] = now
        current["terminalObservedAt"] = now
        current["result"] = {
            "summary": (
                f"Guided curation {outcome['status']} ({outcome['stopReason']}); "
                f"memoryTree={outcome.get('memoryTree')}"
            )
        }
        if outcome.get("pendingDelivery") is not None:
            current["pendingDelivery"] = outcome["pendingDelivery"]
        else:
            current.pop("pendingDelivery", None)
        current["report"] = {
            "path": report_path.as_posix(),
            "canonicalPath": report_path.as_posix(),
        }
        try:
            current["reportCollection"] = collect_execution_reports(current)
        except Exception as error:
            current["reportCollection"] = {
                "state": "failed",
                "detail": str(error),
                "sourcesPreserved": True,
            }
        _write_receipt(receipt_path, current)
        return current


def _update_delivery_on_receipt(
    receipt_path: Path,
    expected_receipt: Mapping[str, Any],
    delivery: Mapping[str, Any],
) -> dict[str, Any] | None:
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    with exclusive_file_lock(receipt_path, "role execution receipt"):
        if not receipt_path.is_file():
            return None
        current = json.loads(receipt_path.read_text(encoding="utf-8"))
        if not _same_live_execution_seat(current, expected_receipt):
            return None
        outcome = dict(current.get("pipelineOutcome") or {})
        outcome["handoffDelivered"] = bool(delivery.get("handoffDelivered"))
        outcome["deliveryState"] = delivery.get("deliveryState")
        outcome["pendingDelivery"] = delivery.get("pendingDelivery")
        if delivery.get("heldMessageId") is not None:
            outcome["heldMessageId"] = delivery["heldMessageId"]
        current["pipelineOutcome"] = outcome
        if delivery.get("pendingDelivery") is not None:
            current["pendingDelivery"] = delivery["pendingDelivery"]
        else:
            current.pop("pendingDelivery", None)
        current["updatedAt"] = _now_iso()
        _write_receipt(receipt_path, current)
        return current


def _verify_contract_authority(
    receipt_path: Path,
    spec: Mapping[str, Any],
    runtime: McpRuntimeConfig,
    contract: WorktreeContract,
) -> None:
    expected_coord = Path(spec["coordinationRoot"]).resolve()
    runtime_coord = runtime.coordination_root.resolve()
    contract_coord = contract.coordination_root.resolve()
    if runtime_coord != expected_coord or contract_coord != expected_coord:
        raise ValueError(
            "Execution coordination root mismatch "
            f"(spec={expected_coord}, runtime={runtime_coord}, contract={contract_coord})."
        )
    if not receipt_path.resolve().is_relative_to(expected_coord):
        raise ValueError(
            f"Receipt {receipt_path.resolve()} lies outside coordination root {expected_coord}."
        )
    if contract.worktree_group.resolve() != Path(spec["worktreeGroup"]).resolve():
        raise ValueError("Reloaded series contract worktreeGroup drifted from launch spec.")
    if contract.repo_name != spec["repoId"] or str(contract.leaf_id or "") != str(spec["leafId"]):
        raise ValueError("Reloaded series contract repoId/leafId drifted from launch spec.")


def _code_lane_is_closed(state: Any, recorded_id: str) -> bool:
    if state is None or state.pending or state.remainingFindingIds:
        return False
    if state.candidateIdentity != recorded_id or not state.recordedRounds:
        return False
    latest = state.recordedRounds[-1]
    return latest.kind == "code" and latest.findingsRemain is False


def _verify_checked_code_lane(
    receipt: Mapping[str, Any],
    runtime: McpRuntimeConfig,
    contract: WorktreeContract,
) -> None:
    intake_ev = receipt.get("intakeEvidence")
    recorded_id = intake_ev.get("candidateIdentity") if isinstance(intake_ev, Mapping) else None
    live_id = candidate_identity_for_review(
        runtime, contract, contract.repo_name, {"reviewKind": "code"}
    )
    if not recorded_id or not live_id or live_id != recorded_id:
        raise ValueError(
            "Candidate code identity drifted before Stage 0 "
            f"(checked={recorded_id!r}, live={live_id!r})."
        )
    selection = receipt.get("selection")
    raw_ref = selection.get("taskDocumentRef") if isinstance(selection, Mapping) else None
    if not isinstance(raw_ref, Mapping):
        return
    resolved = TaskDocumentTopology(Path(runtime.coordination_root)).resolve(
        TaskDocumentRef.model_validate(raw_ref)
    )
    if not _code_lane_is_closed(resolved.document.reviewState, str(recorded_id)):
        raise ValueError("Code review lane was reopened or invalidated before Stage 0.")


def _verify_profile_identity(profile_name: str, profile: Any, spec: Mapping[str, Any]) -> None:
    if profile is None or profile.kind != spec.get("profileKind"):
        raise ValueError(
            f"Profile {profile_name!r} drifted from launch spec kind {spec.get('profileKind')!r}."
        )
    expected_target = spec.get("profileTarget")
    actual_target = profile.base_url if profile.kind == "openai_compatible" else profile.harness
    if expected_target is not None and actual_target != expected_target:
        raise ValueError(
            f"Profile {profile_name!r} endpoint/harness drifted "
            f"(expected={expected_target!r}, actual={actual_target!r})."
        )
    if "profileModel" in spec and profile.model != spec.get("profileModel"):
        raise ValueError(
            f"Profile {profile_name!r} model drifted "
            f"(expected={spec.get('profileModel')!r}, actual={profile.model!r})."
        )
    actual_effort = pipeline_profile_observed_effort(profile)
    if "profileEffort" in spec:
        expected_effort = spec.get("profileEffort")
        if not isinstance(expected_effort, str) or actual_effort != expected_effort:
            raise ValueError(
                f"Profile {profile_name!r} effort drifted "
                f"(expected={expected_effort!r}, actual={actual_effort!r})."
            )
    elif "profileModel" in spec and actual_effort is not None:
        raise ValueError(
            f"Profile {profile_name!r} effort drifted (expected=None, actual={actual_effort!r})."
        )


def _verify_execution_authority(
    receipt_path: Path,
    receipt: Mapping[str, Any],
    runtime: McpRuntimeConfig,
    contract: WorktreeContract,
) -> None:
    _verify_contract_authority(receipt_path, receipt["pipelineLaunchSpec"], runtime, contract)
    if receipt.get("intakeMode") == INTAKE_REVIEWER_CHECKED:
        _verify_checked_code_lane(receipt, runtime, contract)


def _record_baseline_memory_tree(
    receipt_path: Path,
    receipt: dict[str, Any],
    memory_root: Path,
) -> None:
    if isinstance(receipt.get("baselineMemoryTree"), str) and receipt["baselineMemoryTree"]:
        return
    baseline = _capture_tree(memory_root)
    if baseline == "unreadable":
        return
    from agents_remember.cli.role_launch_receipts import _write_receipt  # noqa: PLC0415

    with exclusive_file_lock(receipt_path, "role execution receipt"):
        if not receipt_path.is_file():
            return
        current = json.loads(receipt_path.read_text(encoding="utf-8"))
        if _same_live_execution_seat(current, receipt) and not current.get("baselineMemoryTree"):
            current["baselineMemoryTree"] = baseline
            current["updatedAt"] = _now_iso()
            _write_receipt(receipt_path, current)
            receipt["baselineMemoryTree"] = baseline


@dataclass(frozen=True, slots=True)
class _BoundPipelineRequest:
    receipt_path: Path
    receipt: Mapping[str, Any]
    runtime: McpRuntimeConfig
    contract: WorktreeContract
    round_dir: Path
    repair_verdict_path: Path | None = None


def _run_bound_pipeline(req: _BoundPipelineRequest) -> tuple[CurationRunResult, str, str]:
    receipt_path, receipt, runtime, contract, round_dir = (
        req.receipt_path,
        req.receipt,
        req.runtime,
        req.contract,
        req.round_dir,
    )
    repair_verdict_path = req.repair_verdict_path
    spec = receipt["pipelineLaunchSpec"]
    profile_name = str(spec["profileName"])
    memory_root = contract.memory_worktree
    if memory_root is None:
        raise ValueError("Leaf series contract records no memory worktree.")
    _verify_execution_authority(receipt_path, receipt, runtime, contract)
    settings = load_agentic_settings(runtime.coordination_root, contract.code_worktree)
    profile = settings.curator_pipeline.profiles.get(profile_name)
    _verify_profile_identity(profile_name, profile, spec)
    backend = build_backend(
        settings,
        runtime,
        profile_name,
        on_seat_change=lambda event, seat_id: record_pipeline_inner_seat_event(
            receipt_path, event, seat_id
        ),
        verify_exclusion=True,
    )
    cfg = PipelineConfig(
        contract_path=Path(spec["contractPath"]).resolve(),
        code_root=contract.code_worktree.resolve(),
        memory_root=memory_root.resolve(),
        out_dir=round_dir.resolve(),
        config_path=runtime.config_path,
        ar=PipelineARSettings(
            repo_id=contract.repo_name,
            coordination_root=runtime.coordination_root,
        ),
    )
    try:
        if repair_verdict_path is not None:
            recorded_verdict = receipt.get("repairVerdictPath")
            if (
                isinstance(recorded_verdict, str)
                and recorded_verdict.strip()
                and Path(recorded_verdict).resolve() != repair_verdict_path.resolve()
            ):
                raise ValueError(
                    f"repair verdict path {repair_verdict_path} does not match receipt's "
                    f"immutable repairVerdictPath {recorded_verdict}"
                )
            result = run_scoped_review_repair(
                cfg,
                repair_verdict_path=repair_verdict_path,
                expected_verdict_sha256=str(receipt.get("repairVerdictSha256") or ""),
                backend=backend,
            )
        else:
            result = run_curation_pipeline(cfg, backend=backend)
        return result, _capture_tree(contract.code_worktree), _capture_tree(memory_root)
    except TerminationRequested as term:
        finalized = term.run_result if isinstance(term.run_result, CurationRunResult) else None
        if finalized is not None:
            return finalized, _capture_tree(contract.code_worktree), _capture_tree(memory_root)
        inner_left = pipeline_inner_seat_ids(json.loads(receipt_path.read_text(encoding="utf-8")))
        return (
            CurationRunResult(
                ok=False,
                state="stopped",
                stop_reason="terminated",
                run_id=str(receipt.get("requestId") or ""),
                leaf_id=str(spec.get("leafId") or ""),
                out_dir=round_dir.as_posix(),
                detail=str(term),
                computation_ok=False,
                evidence_flushed=False,
                inner_seats_archived=not inner_left,
            ),
            _capture_tree(contract.code_worktree),
            _capture_tree(memory_root),
        )


def _record_terminal_failure(
    receipt_path: Path,
    receipt: Mapping[str, Any],
    report_path: Path,
    round_dir: Path,
    outcome: dict[str, Any],
) -> int:
    stderr_log = receipt.get("runnerStderrLog")
    if isinstance(stderr_log, str) and stderr_log and stderr_log not in str(outcome.get("detail")):
        outcome = {**outcome, "detail": f"{outcome['detail']} (stderr log: {stderr_log})"}
    _atomic_write_text(report_path, _render_cumulative_report(receipt, outcome, round_dir))
    committed = _commit_terminal_receipt(receipt_path, receipt, outcome, report_path)
    if committed is not None:
        _atomic_write_text(report_path, _render_cumulative_report(committed, outcome, round_dir))
    return 1


def _build_completed_outcome(
    receipt_path: Path,
    result: CurationRunResult,
    code_tree: str,
    memory_tree: str,
) -> tuple[dict[str, Any], bool]:
    latest_inner = pipeline_inner_seat_ids(json.loads(receipt_path.read_text(encoding="utf-8")))
    inner_archived = bool(result.inner_seats_archived) and not latest_inner
    computation_ok = bool(result.ok if result.computation_ok is None else result.computation_ok)
    evidence_flushed = bool(result.evidence_flushed)
    trees_valid = code_tree != "unreadable" and memory_tree != "unreadable"
    overall_ok = computation_ok and evidence_flushed and inner_archived and trees_valid
    stop_reason = (
        "unreadable_candidate_tree"
        if not trees_valid
        else (result.stop_reason or ("completed" if overall_ok else "failed"))
    )
    detail = (
        f"Candidate tree capture failed (codeTree={code_tree}, memoryTree={memory_tree})."
        if not trees_valid
        else (
            result.detail
            or ("Guided curation completed." if overall_ok else "Guided curation failed.")
        )
    )
    outcome = {
        "status": "completed" if overall_ok else "failed",
        "stopReason": stop_reason,
        "detail": detail,
        "computationOk": computation_ok,
        "evidenceFlushed": evidence_flushed,
        "innerSeatsArchived": inner_archived,
        "handoffDelivered": False,
        "codeTree": code_tree,
        "memoryTree": memory_tree,
        "checkpointPath": result.checkpoint_path,
        "roundDir": result.out_dir,
        "pendingDelivery": None,
        "counts": dict(result.counts),
    }
    return outcome, overall_ok


@dataclass(frozen=True, slots=True)
class _CommitTarget:
    receipt_path: Path
    receipt: Mapping[str, Any]
    runtime: McpRuntimeConfig
    report_path: Path
    round_dir: Path


def _commit_and_deliver(
    target: _CommitTarget,
    outcome: dict[str, Any],
    *,
    overall_ok: bool,
) -> int:
    _atomic_write_text(
        target.report_path,
        _render_cumulative_report(target.receipt, outcome, target.round_dir),
    )
    committed: dict[str, Any] | None = None
    with (
        contextlib.suppress(TerminationRequested),
        defer_sigterm_during_commit(allow_already_received=True),
    ):
        committed = _commit_terminal_receipt(
            target.receipt_path, target.receipt, outcome, target.report_path
        )
    if committed is None:
        return 1
    _atomic_write_text(
        target.report_path,
        _render_cumulative_report(committed, outcome, target.round_dir),
    )
    if overall_ok:
        with contextlib.suppress(TerminationRequested):
            delivery = deliver_candidate_to_reviewer(
                target.runtime,
                committed,
                code_tree=str(outcome["codeTree"]),
                memory_tree=str(outcome["memoryTree"]),
                report_path=target.report_path.as_posix(),
            )
            outcome["handoffDelivered"] = bool(delivery["handoffDelivered"])
            outcome["deliveryState"] = delivery["deliveryState"]
            outcome["pendingDelivery"] = delivery["pendingDelivery"]
            if delivery.get("heldMessageId") is not None:
                outcome["heldMessageId"] = delivery["heldMessageId"]
            _atomic_write_text(
                target.report_path,
                _render_cumulative_report(committed, outcome, target.round_dir),
            )
            with defer_sigterm_during_commit(allow_already_received=True):
                _update_delivery_on_receipt(target.receipt_path, target.receipt, delivery)
    return 0 if overall_ok else 1


def _failure_outcome(
    stop_reason: str,
    detail: str,
    code_root: Path,
    memory_root: Path,
    *,
    inner_archived: bool = True,
) -> dict[str, Any]:
    return {
        "status": "failed",
        "stopReason": stop_reason,
        "detail": detail,
        "computationOk": False,
        "evidenceFlushed": True,
        "innerSeatsArchived": inner_archived,
        "handoffDelivered": False,
        "codeTree": _capture_tree(code_root),
        "memoryTree": _capture_tree(memory_root),
        "pendingDelivery": None,
    }


@contextlib.contextmanager
def _bound_curator_environment(receipt: Mapping[str, Any]) -> Iterator[None]:
    """Bind Curator ``AgentBinding`` env vars and strip ``AR_EXPLAINER_BINDING`` with save/restore."""
    target_env = pipeline_receipt_agent_binding(receipt).environment()
    managed_keys = (*target_env.keys(), EXPLAINER_BINDING_ENV)
    saved = {key: os.environ.get(key) for key in managed_keys}
    os.environ.update(target_env)
    os.environ.pop(EXPLAINER_BINDING_ENV, None)
    try:
        yield
    finally:
        for key, previous in saved.items():
            if previous is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = previous


def _validate_runtime_receipt_binding(
    receipt: Mapping[str, Any],
    *,
    repair_verdict_path: Path | None,
    daemonized: bool,
) -> None:
    if daemonized:
        proc = receipt.get("pipelineProcess")
        if (
            not isinstance(proc, Mapping)
            or proc.get("pid") != os.getpid()
            or check_process_liveness(proc) != "alive"
        ):
            raise ValueError("Detached child PID does not match published pipelineProcess.")
    if repair_verdict_path is not None:
        recorded = receipt.get("repairVerdictPath")
        if (
            not isinstance(recorded, str)
            or not recorded.strip()
            or Path(recorded).resolve() != repair_verdict_path.resolve()
        ):
            raise ValueError("Repair verdict path does not match receipt repairVerdictPath.")


def _validate_authorized_receipt_identity(
    receipt: dict[str, Any],
    *,
    repair_verdict_path: Path | None,
    daemonized: bool,
) -> None:
    """Validate receipt and child Curator identity for direct, held, and repair before writes."""
    from agents_remember.cli.role_launch_receipts import _leaf_is_closing  # noqa: PLC0415

    agent_id = receipt.get("agentId")
    if (
        not is_guided_pipeline_receipt(receipt)
        or receipt.get("role") != "curator"
        or not isinstance(agent_id, str)
        or not is_minted_agent_id(agent_id)
    ):
        raise ValueError("Receipt does not authorize a guided-pipeline Curator execution.")
    if _leaf_is_closing(receipt) or isinstance(receipt.get("retiredBy"), dict):
        raise ValueError("Guided-pipeline Curator receipt is closing or already retired.")
    if str(receipt.get("status") or "") not in {"starting", "running"}:
        raise ValueError(
            f"Guided-pipeline Curator receipt status {receipt.get('status')!r} is not runnable."
        )
    verified = read_agent_binding(pipeline_receipt_agent_binding(receipt).environment())
    if verified is None or verified.role != "curator":
        raise ValueError("Guided-pipeline Curator receipt failed AgentBinding validation.")
    _validate_runtime_receipt_binding(
        receipt, repair_verdict_path=repair_verdict_path, daemonized=daemonized
    )


def _has_authority_mismatch(
    runtime: McpRuntimeConfig,
    contract: WorktreeContract,
    spec: Mapping[str, Any],
    receipt_path: Path,
) -> bool:
    coord_root = runtime.coordination_root.resolve()
    return (
        coord_root != Path(spec["coordinationRoot"]).resolve()
        or contract.coordination_root.resolve() != coord_root
        or not receipt_path.resolve().is_relative_to(contract.coordination_root.resolve())
    )


def execute_pipeline_receipt(
    receipt_path: Path,
    *,
    repair_verdict_path: Path | None = None,
    daemonized: bool = False,
) -> int:
    """Bind worktree services, acquire shared writer lease, execute curation/repair, and deliver."""
    if declared_execution_mode() is None:
        declare_lifecycle_operation_process()
    bind_worktree_services(build_default_worktree_services())
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    try:
        _validate_authorized_receipt_identity(
            receipt, repair_verdict_path=repair_verdict_path, daemonized=daemonized
        )
    except ValueError:
        return 1
    spec = receipt["pipelineLaunchSpec"]
    runtime = load_config(Path(spec["configPath"]))
    contract = load_contract(Path(spec["contractPath"]))
    memory_root = contract.memory_worktree
    if memory_root is None:
        raise ValueError("Leaf series contract records no memory worktree.")
    report_path = Path(receipt["report"]["canonicalPath"]).resolve()
    round_num = int(receipt.get("repairRound") or 1)
    round_dir = pipeline_scratch_dir(contract.worktree_group, _receipt_uuid(receipt), round_num)
    round_dir.mkdir(parents=True, exist_ok=True)
    if _has_authority_mismatch(runtime, contract, spec, receipt_path):
        return _record_terminal_failure(
            receipt_path,
            receipt,
            report_path,
            round_dir,
            _failure_outcome(
                "authority_mismatch",
                "Execution coordination root or receipt path failed authority check.",
                contract.code_worktree,
                memory_root,
            ),
        )
    lease = acquire_curation_writer_lease(contract.coordination_root, memory_root)
    if lease is None:
        lease_file = curation_lease_path(contract.coordination_root, memory_root)
        return _record_terminal_failure(
            receipt_path,
            receipt,
            report_path,
            round_dir,
            _failure_outcome(
                "memory_writer_busy",
                f"Another guided curation writer holds the lease ({lease_file}).",
                contract.code_worktree,
                memory_root,
            ),
        )
    with _bound_curator_environment(receipt):
        _record_baseline_memory_tree(receipt_path, receipt, memory_root)
        with sigterm_guard():
            try:
                result, code_tree, memory_tree = _run_bound_pipeline(
                    _BoundPipelineRequest(
                        receipt_path=receipt_path,
                        receipt=receipt,
                        runtime=runtime,
                        contract=contract,
                        round_dir=round_dir,
                        repair_verdict_path=repair_verdict_path,
                    )
                )
            except Exception as error:
                inner_left = pipeline_inner_seat_ids(
                    json.loads(receipt_path.read_text(encoding="utf-8"))
                )
                return _record_terminal_failure(
                    receipt_path,
                    receipt,
                    report_path,
                    round_dir,
                    _failure_outcome(
                        "backend_error",
                        f"{type(error).__name__}: {error}",
                        contract.code_worktree,
                        memory_root,
                        inner_archived=not inner_left,
                    ),
                )
            finally:
                lease.close()
            outcome, overall_ok = _build_completed_outcome(
                receipt_path, result, code_tree, memory_tree
            )
            return _commit_and_deliver(
                _CommitTarget(receipt_path, receipt, runtime, report_path, round_dir),
                outcome,
                overall_ok=overall_ok,
            )


def _receipt_uuid(receipt: Mapping[str, Any]) -> uuid.UUID:
    return uuid.UUID(str(receipt["requestId"]))


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def main(argv: list[str] | None = None) -> int:
    """Entrypoint invoked by ``cli/__main__.py`` for ``_curate-execution``."""
    args = _parse_args(sys.argv[1:] if argv is None else list(argv))
    resolved_receipt = args.receipt.resolve()
    if args.daemonize:
        if args.id_fd is None or args.go_fd is None:
            raise ValueError("--daemonize requires --id-fd and --go-fd")
        _daemonize_and_await_release(
            args.id_fd, args.go_fd, _stderr_log_for_receipt(resolved_receipt)
        )
    repair_verdict = args.repair_verdict.resolve() if args.repair_verdict is not None else None
    return execute_pipeline_receipt(
        resolved_receipt,
        repair_verdict_path=repair_verdict,
        daemonized=bool(args.daemonize),
    )


__all__ = ["COMMAND", "execute_pipeline_receipt", "main"]
