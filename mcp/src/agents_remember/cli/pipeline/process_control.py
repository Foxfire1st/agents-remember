"""Process paths, verified PID-triple liveness/signaling, and detached worker spawn.

Owns Linux ``/proc`` identity checks, pidfd-verified signaling, 35-second SIGTERM graceful stop,
Curator seat environment isolation, low-level daemon pipe handshake, and unified worker spawn
for initial, opened-held, and repair executions.
"""

from __future__ import annotations

import contextlib
import json
import os
import select
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from fastapi import HTTPException

from agents_remember.application.agent_binding import AgentBinding
from agents_remember.application.curation_pipeline.lease import RETIRE_SIGTERM_GRACE_SECONDS
from agents_remember.application.role_launch_context import RoleLaunchContext
from agents_remember.canvas.explainer_binding import EXPLAINER_BINDING_ENV
from agents_remember.cli.pipeline.seat_store import (
    GUIDED_PIPELINE_EXECUTION_KIND,
    PipelineExecutionError,
    PipelineSeatStore,
    apply_observed_pipeline_choices,
    now_iso,
    same_live_pipeline_execution,
)
from agents_remember.cli.role_activity import publish_receipt_role_agent
from agents_remember.cli.role_report_preparation import REPORTS_DIRECTORY
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.task_document_ref import TaskDocumentRef

RELEASE_BYTE = b"G"
_PROC_BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
_POLL_INTERVAL_SECONDS = 0.05
_SPAWN_HANDSHAKE_TIMEOUT_SECONDS = 15.0

ProcessLiveness = Literal["alive", "dead", "unknown"]
SignalOutcome = Literal["signaled", "dead", "unknown"]
SpawnMode = Literal["initial", "opened_held", "repair"]


@dataclass(frozen=True, slots=True)
class PipelineSpawnOptions:
    """Typed spawn options for ``spawn_pipeline_worker``."""

    mode: SpawnMode
    repair_verdict_path: Path | None = None
    timeout_seconds: float = _SPAWN_HANDSHAKE_TIMEOUT_SECONDS
    python_executable: str | None = None
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class PipelineSpawnResult:
    """Outcome of spawning and publishing a detached guided curation worker."""

    ok: bool
    process_identity: dict[str, Any] | None = None
    error: str = ""
    receipt: dict[str, Any] | None = None


def pipeline_canonical_report_path(context: RoleLaunchContext, request_id: uuid.UUID) -> Path:
    """Canonical ``notes/reports/role-launch/<doc_id>-curator-<request_id>.md`` summary path."""
    if context.effective_task is None:
        raise PipelineExecutionError("guided curation pipeline seats require a leaf task selection")
    root = context.effective_task.path.parent / "notes" / "reports" / REPORTS_DIRECTORY
    return (root / f"{context.effective_task.document.id}-{context.role}-{request_id}.md").resolve()


def pipeline_scratch_dir(worktree_group: Path, request_id: uuid.UUID, round_num: int = 1) -> Path:
    """Bulky per-round artifact folder under the leaf enclosure scratch root."""
    return (
        worktree_group.resolve()
        / "scratch"
        / "curator-pipeline"
        / str(request_id)
        / f"round-{round_num}"
    )


def pipeline_runner_stderr_path(worktree_group: Path, request_id: uuid.UUID) -> Path:
    """Per-execution stderr crash log under the leaf enclosure scratch root."""
    return (
        worktree_group.resolve()
        / "scratch"
        / "curator-pipeline"
        / str(request_id)
        / "runner.stderr.log"
    )


def current_build_identity() -> dict[str, str]:
    """One-build identity (package root + version) checked across parent/child spawn handshake."""
    import agents_remember  # noqa: PLC0415

    return {
        "packageRoot": Path(agents_remember.__file__).resolve().parent.as_posix(),
        "version": str(getattr(agents_remember, "__version__", "unknown")),
    }


def read_boot_id() -> str | None:
    """Read Linux kernel boot_id; return ``None`` if unreadable."""
    try:
        return _PROC_BOOT_ID_PATH.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def read_process_stat(pid: int) -> tuple[str, int] | Literal["unreadable"] | None:
    """Return ``(state, start_ticks)`` from ``/proc/<pid>/stat``, ``None`` if gone, or ``'unreadable'``."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError:
        return "unreadable"
    close_idx = raw.rfind(")")
    fields = raw[close_idx + 2 :].split() if close_idx >= 0 else []
    if len(fields) < 20:
        return "unreadable"
    try:
        return fields[0], int(fields[19])
    except ValueError:
        return "unreadable"


def read_process_identity(pid: int) -> dict[str, Any] | None:
    """Build a verified ``(pid, startTicks, bootId, buildIdentity)`` identity dict for ``pid``."""
    stat_info, boot_id = read_process_stat(pid), read_boot_id()
    if not isinstance(stat_info, tuple) or boot_id is None:
        return None
    return {
        "pid": pid,
        "startTicks": stat_info[1],
        "bootId": boot_id,
        "buildIdentity": current_build_identity(),
    }


def _parse_identity_triple(identity: Mapping[str, Any] | None) -> tuple[int, int, str] | None:
    if not isinstance(identity, Mapping):
        return None
    pid, ticks, boot = identity.get("pid"), identity.get("startTicks"), identity.get("bootId")
    if type(pid) is int and pid > 0 and type(ticks) is int and isinstance(boot, str) and boot:
        return pid, ticks, boot
    return None


def check_process_liveness(identity: Mapping[str, Any] | None) -> ProcessLiveness:
    """Verify full ``(pid, startTicks, bootId)`` triple; unreadable ``/proc`` stays ``unknown``."""
    triple = _parse_identity_triple(identity)
    current_boot = read_boot_id() if triple is not None else None
    if triple is None or current_boot is None:
        return "unknown"
    pid, start_ticks, recorded_boot = triple
    if current_boot != recorded_boot:
        return "dead"
    stat_info = read_process_stat(pid)
    if stat_info == "unreadable":
        return "unknown"
    if stat_info is None or stat_info[1] != start_ticks or stat_info[0] == "Z":
        return "dead"
    return "alive"


def _signal_via_pidfd(pid: int, ticks: int, boot: str, sig: int) -> SignalOutcome:
    try:
        fd = os.pidfd_open(pid, 0)
    except ProcessLookupError:
        return "dead"
    except OSError:
        return "unknown"
    try:
        live = check_process_liveness({"pid": pid, "startTicks": ticks, "bootId": boot})
        if live != "alive":
            return live
        signal.pidfd_send_signal(fd, sig)
        return "signaled"
    except ProcessLookupError:
        return "dead"
    except PermissionError:
        return "unknown"
    finally:
        os.close(fd)


def signal_verified_process(identity: Mapping[str, Any] | None, sig: int) -> SignalOutcome:
    """Signal ``pid`` only after verifying the full ``(pid, startTicks, bootId)`` triple."""
    status = check_process_liveness(identity)
    if status != "alive":
        return status
    assert isinstance(identity, Mapping)
    pid, ticks, boot = int(identity["pid"]), int(identity["startTicks"]), str(identity["bootId"])
    if callable(getattr(os, "pidfd_open", None)) and callable(
        getattr(signal, "pidfd_send_signal", None)
    ):
        return _signal_via_pidfd(pid, ticks, boot, sig)
    if check_process_liveness(identity) != "alive":
        return "dead"
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        return "dead"
    except PermissionError:
        return "unknown"
    return "signaled"


def _wait_for_process_exit(
    identity: Mapping[str, Any] | None,
    deadline: float,
    *,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> Literal["exited", "alive", "unknown"]:
    while clock() < deadline:
        live = check_process_liveness(identity)
        if live != "alive":
            return "exited" if live == "dead" else "unknown"
        sleep(min(_POLL_INTERVAL_SECONDS, max(0.0, deadline - clock())))
    final = check_process_liveness(identity)
    return "exited" if final == "dead" else final


def stop_pipeline_process(
    identity: Mapping[str, Any] | None,
    *,
    grace_seconds: float = RETIRE_SIGTERM_GRACE_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> Literal["exited", "unknown"]:
    """Send SIGTERM with grace ``grace_seconds`` (returning immediately on exit), then SIGKILL."""
    term = signal_verified_process(identity, signal.SIGTERM)
    if term != "signaled":
        return "exited" if term == "dead" else "unknown"
    waited = _wait_for_process_exit(
        identity, clock() + max(0.0, grace_seconds), sleep=sleep, clock=clock
    )
    if waited != "alive":
        return waited
    kill = signal_verified_process(identity, signal.SIGKILL)
    if kill != "signaled":
        return "exited" if kill == "dead" else "unknown"
    after = _wait_for_process_exit(identity, clock() + 5.0, sleep=sleep, clock=clock)
    return "exited" if after == "exited" else "unknown"


def pipeline_process_liveness(receipt: Mapping[str, Any]) -> ProcessLiveness:
    """Check actual process identity whenever ``pipelineProcess`` is present."""
    proc = receipt.get("pipelineProcess")
    if isinstance(proc, Mapping):
        return check_process_liveness(proc)
    return "unknown" if str(receipt.get("status") or "") in {"starting", "running"} else "dead"


def _optional_task_ref(value: object) -> TaskDocumentRef | None:
    if isinstance(value, TaskDocumentRef):
        return value
    return TaskDocumentRef.model_validate(dict(value)) if isinstance(value, Mapping) else None


def pipeline_receipt_agent_binding(receipt: Mapping[str, Any]) -> AgentBinding:
    """Build the Curator ``AgentBinding`` carried by a guided-pipeline launch receipt."""
    sel = receipt.get("selection")
    sel_dict = dict(sel) if isinstance(sel, Mapping) else {}
    report = receipt.get("report")
    report_path = (
        str(report.get("canonicalPath") or report.get("path") or "")
        if isinstance(report, Mapping)
        else ""
    )
    return AgentBinding(
        agent_id=str(receipt.get("agentId") or ""),
        role="curator",
        request_id=str(receipt.get("requestId") or ""),
        report_path=report_path,
        sprint_ref=_optional_task_ref(sel_dict.get("sprintDocumentRef")),
        master_ref=_optional_task_ref(sel_dict.get("masterDocumentRef")),
        task_ref=_optional_task_ref(sel_dict.get("taskDocumentRef")),
    )


def pipeline_receipt_environment(
    receipt: Mapping[str, Any], *, base_env: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Build an isolated environment bound strictly to ``receipt``'s Curator seat."""
    env = dict(os.environ if base_env is None else base_env)
    env.pop(EXPLAINER_BINDING_ENV, None)
    env.update(pipeline_receipt_agent_binding(receipt).environment())
    return env


def _read_spawn_receipt(receipt_path: Path) -> Mapping[str, Any]:
    try:
        raw = PipelineSeatStore.read_locked(receipt_path)
    except (OSError, ValueError, HTTPException):
        return {}
    return raw if isinstance(raw, Mapping) else {}


def _read_pipe_line(fd: int, timeout_seconds: float) -> bytes:
    chunks: list[bytes] = []
    deadline = time.monotonic() + timeout_seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
            raise TimeoutError("timed out waiting for detached curation process identity")
        part = os.read(fd, 4096)
        if not part:
            break
        chunks.append(part)
        if b"\n" in part:
            break
    return b"".join(chunks).strip()


def _register_published_generation(receipt_path: Path) -> None:
    """Register the published generation in the bounded recovery index before RELEASE_BYTE."""
    from agents_remember.cli.pipeline.recovery_index import (  # noqa: PLC0415
        register_pipeline_recovery_path,
    )

    latest = _read_spawn_receipt(receipt_path)
    spec = latest.get("pipelineLaunchSpec")
    coord_raw = spec.get("coordinationRoot") if isinstance(spec, Mapping) else None
    if isinstance(coord_raw, str) and coord_raw:
        register_pipeline_recovery_path(Path(coord_raw), receipt_path, latest)


def spawn_pipeline_execution(
    receipt_path: Path,
    *,
    publish_identity: Callable[[dict[str, Any]], None],
    repair_verdict_path: Path | None = None,
    timeout_seconds: float = _SPAWN_HANDSHAKE_TIMEOUT_SECONDS,
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Spawn detached ``_curate-execution``, publish its PID triple, then send release byte."""
    id_r, id_w = os.pipe()
    go_r, go_w = os.pipe()
    child_proc: subprocess.Popen[bytes] | None = None
    try:
        cmd = [
            python_executable or sys.executable,
            "-m",
            "agents_remember.cli",
            "_curate-execution",
            "--receipt",
            receipt_path.resolve().as_posix(),
            *(
                ["--repair-verdict", repair_verdict_path.resolve().as_posix()]
                if repair_verdict_path is not None
                else []
            ),
            "--daemonize",
            "--id-fd",
            str(id_w),
            "--go-fd",
            str(go_r),
        ]
        child_proc = subprocess.Popen(
            cmd,
            env=pipeline_receipt_environment(_read_spawn_receipt(receipt_path)),
            pass_fds=(id_w, go_r),
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        os.close(id_w)
        id_w = -1
        os.close(go_r)
        go_r = -1
        raw_identity = _read_pipe_line(id_r, timeout_seconds)
        os.close(id_r)
        id_r = -1
        child_proc.wait(timeout=timeout_seconds)
        if not raw_identity:
            raise PipelineExecutionError(
                "detached curation launcher exited without publishing process identity"
            )
        identity = json.loads(raw_identity.decode("utf-8"))
        if not isinstance(identity, dict) or check_process_liveness(identity) == "unknown":
            raise PipelineExecutionError(
                f"detached curation launcher published invalid identity: {identity!r}"
            )
        expected_build, child_build = current_build_identity(), identity.get("buildIdentity")
        if child_build != expected_build:
            raise PipelineExecutionError(
                "detached curation worker build identity mismatch "
                f"(parent={expected_build!r}, child={child_build!r}); refusing release byte"
            )
        publish_identity(identity)
        _register_published_generation(receipt_path)
        os.write(go_w, RELEASE_BYTE)
        return identity
    finally:
        for fd in (id_r, id_w, go_r, go_w):
            if fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(fd)
        if child_proc is not None and child_proc.poll() is None:
            try:
                child_proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                child_proc.kill()
                child_proc.wait()


def _running_transition_reducer(
    expected_receipt: Mapping[str, Any], identity: dict[str, Any], options: PipelineSpawnOptions
) -> Callable[[dict[str, Any]], dict[str, Any] | None]:
    def _reduce(latest: dict[str, Any]) -> dict[str, Any] | None:
        if options.mode == "opened_held":
            valid = (
                same_live_pipeline_execution(latest, expected_receipt, require_starting=False)
                and latest.get("pipelineProcess") is None
                and str(latest.get("status") or "") in {"held", "starting"}
            )
        else:
            valid = same_live_pipeline_execution(latest, expected_receipt, require_starting=True)
        if not valid:
            return None
        ts, updated = now_iso(), dict(latest)
        profile = str(updated.get("pipelineProfile") or "unknown")
        updated.update(pipelineProcess=identity, status="running", updatedAt=ts)
        if options.mode == "opened_held":
            updated["heldSeat"] = False
            if updated.get("hostAgentExists") is not True:
                updated["execution"] = {
                    "kind": GUIDED_PIPELINE_EXECUTION_KIND,
                    "agentId": str(updated.get("agentId") or expected_receipt.get("agentId") or ""),
                }
            updated["openedHeldAt"] = ts
            updated["detail"] = options.detail or f"Guided curation pipeline running ({profile})."
        elif options.mode == "repair":
            rnd = int(updated.get("repairRound") or expected_receipt.get("repairRound") or 1)
            updated["startedAt"] = ts
            updated["detail"] = (
                options.detail or f"Guided curation pipeline repairing round {rnd} ({profile})."
            )
        else:
            intake = str(updated.get("intakeMode") or "")
            updated["startedAt"] = ts
            updated["detail"] = (
                options.detail or f"Guided curation pipeline running ({profile}, {intake})."
            )
        apply_observed_pipeline_choices(updated)
        return updated

    return _reduce


def spawn_pipeline_worker(
    config: McpRuntimeConfig,
    receipt_path: Path,
    expected_receipt: Mapping[str, Any],
    options: PipelineSpawnOptions,
) -> PipelineSpawnResult:
    """Unified worker spawn across initial launch, opened-held intake, and repair rounds."""
    from agents_remember.cli.pipeline.delivery_intents import (  # noqa: PLC0415
        commit_and_notify_spawn_failure,
    )
    from agents_remember.cli.pipeline.recovery_index import (  # noqa: PLC0415
        register_pipeline_recovery_path,
    )

    spec = expected_receipt.get("pipelineLaunchSpec")
    coord_raw = spec.get("coordinationRoot") if isinstance(spec, Mapping) else None
    coord_root = (
        Path(coord_raw) if isinstance(coord_raw, str) and coord_raw else config.coordination_root
    )
    register_pipeline_recovery_path(coord_root, receipt_path, expected_receipt)
    committed: list[dict[str, Any]] = []

    def _publish_identity(identity: dict[str, Any]) -> None:
        reducer = _running_transition_reducer(expected_receipt, identity, options)
        res = PipelineSeatStore.transition(receipt_path, None, reducer, touch_updated_at=False)
        if not res.committed or res.receipt is None:
            raise PipelineExecutionError(
                "Leaf seat closed, retired, or changed before PID publication; aborting release."
            )
        committed.append(res.receipt)
        publish_receipt_role_agent(config, res.receipt)

    try:
        identity = spawn_pipeline_execution(
            receipt_path,
            publish_identity=_publish_identity,
            repair_verdict_path=options.repair_verdict_path,
            timeout_seconds=options.timeout_seconds,
            python_executable=options.python_executable,
        )
    except Exception as error:
        prefix = (
            "Failed to start detached repair worker"
            if options.mode == "repair"
            else "Failed to start detached guided curation worker"
        )
        failed = commit_and_notify_spawn_failure(
            config, receipt_path, expected_receipt, detail=f"{prefix}: {error}"
        )
        return PipelineSpawnResult(ok=False, error=str(error), receipt=failed)
    return PipelineSpawnResult(
        ok=True, process_identity=identity, receipt=committed[0] if committed else None
    )


__all__ = [
    "RELEASE_BYTE",
    "PipelineSpawnOptions",
    "PipelineSpawnResult",
    "ProcessLiveness",
    "SignalOutcome",
    "SpawnMode",
    "check_process_liveness",
    "current_build_identity",
    "pipeline_canonical_report_path",
    "pipeline_process_liveness",
    "pipeline_receipt_agent_binding",
    "pipeline_receipt_environment",
    "pipeline_runner_stderr_path",
    "pipeline_scratch_dir",
    "read_boot_id",
    "read_process_identity",
    "read_process_stat",
    "signal_verified_process",
    "spawn_pipeline_execution",
    "spawn_pipeline_worker",
    "stop_pipeline_process",
]
