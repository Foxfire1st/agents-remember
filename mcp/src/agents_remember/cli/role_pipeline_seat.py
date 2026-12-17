"""Guided curation pipeline seat lifecycle, process identity, spawn gate, and archival.

Keeps pipeline-specific seat logic out of ``role_launch_routes``, ``role_launch_liveness``,
``role_launch_archive``, and ``role_retire`` so each stays cohesive and within size limits.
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
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from agents_remember.application.agent_binding import AgentBinding
from agents_remember.application.curation_pipeline.backends.preflight import (
    SUPPORTED_HOST_SEAT_HARNESS,
    non_claude_host_seat_reason,
    pinned_paseo_version,
)
from agents_remember.application.curation_pipeline.lease import (
    RETIRE_SIGTERM_GRACE_SECONDS,
)
from agents_remember.application.role_launch_context import RoleLaunchContext
from agents_remember.canvas.explainer_binding import EXPLAINER_BINDING_ENV
from agents_remember.cli.role_report_preparation import REPORTS_DIRECTORY
from agents_remember.errors import HostCallFailure
from agents_remember.kernel._agentic_settings_core import CURATOR_PIPELINE_HARNESS
from agents_remember.kernel.agentic_settings import AgenticSettings, CuratorProfileSettings
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.host.port import host_port
from agents_remember.models.task_document_ref import TaskDocumentRef

GUIDED_PIPELINE_EXECUTION_KIND = "guided-curation-pipeline"
RELEASE_BYTE = b"G"
_PROC_BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
_POLL_INTERVAL_SECONDS = 0.05
_SPAWN_HANDSHAKE_TIMEOUT_SECONDS = 15.0
_STRANDED_STARTING_SECONDS = 60.0

ProcessLiveness = Literal["alive", "dead", "unknown"]
SignalOutcome = Literal["signaled", "dead", "unknown"]


def is_guided_pipeline_receipt(receipt: Mapping[str, Any] | None) -> bool:
    """Whether ``receipt`` belongs to a native guided-curation-pipeline Curator seat."""
    if not isinstance(receipt, Mapping):
        return False
    if receipt.get("executionKind") == GUIDED_PIPELINE_EXECUTION_KIND:
        return True
    execution = receipt.get("execution")
    return (
        isinstance(execution, Mapping) and execution.get("kind") == GUIDED_PIPELINE_EXECUTION_KIND
    )


def pipeline_canonical_report_path(context: RoleLaunchContext, request_id: uuid.UUID) -> Path:
    """Canonical ``notes/reports/role-launch/<doc_id>-curator-<request_id>.md`` summary path."""
    if context.effective_task is None:
        raise ValueError("guided curation pipeline seats require a leaf task selection")
    root = context.effective_task.path.parent / "notes" / "reports" / REPORTS_DIRECTORY
    name = f"{context.effective_task.document.id}-{context.role}-{request_id}.md"
    return (root / name).resolve()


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

    pkg_root = Path(agents_remember.__file__).resolve().parent.as_posix()
    version = str(getattr(agents_remember, "__version__", "unknown"))
    return {"packageRoot": pkg_root, "version": version}


def read_boot_id() -> str | None:
    """Read Linux kernel boot_id; return ``None`` if unreadable."""
    try:
        text = _PROC_BOOT_ID_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text or None


def read_process_stat(pid: int) -> tuple[str, int] | Literal["unreadable"] | None:
    """Return ``(state, start_ticks)`` from ``/proc/<pid>/stat``, ``None`` if gone, or ``'unreadable'``."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError:
        return "unreadable"
    close_idx = raw.rfind(")")
    if close_idx < 0:
        return "unreadable"
    fields = raw[close_idx + 2 :].split()
    if len(fields) < 20:
        return "unreadable"
    state = fields[0]
    try:
        start_ticks = int(fields[19])
    except ValueError:
        return "unreadable"
    return state, start_ticks


def read_process_identity(pid: int) -> dict[str, Any] | None:
    """Build a verified ``(pid, startTicks, bootId, buildIdentity)`` identity dict for ``pid``."""
    stat_info = read_process_stat(pid)
    boot_id = read_boot_id()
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
    pid = identity.get("pid")
    start_ticks = identity.get("startTicks")
    recorded_boot = identity.get("bootId")
    valid = (
        not isinstance(pid, bool)
        and isinstance(pid, int)
        and pid > 0
        and not isinstance(start_ticks, bool)
        and isinstance(start_ticks, int)
        and isinstance(recorded_boot, str)
        and bool(recorded_boot)
    )
    return (pid, start_ticks, recorded_boot) if valid else None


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


def signal_verified_process(identity: Mapping[str, Any] | None, sig: int) -> SignalOutcome:
    """Signal ``pid`` only after verifying the full ``(pid, startTicks, bootId)`` triple."""
    status = check_process_liveness(identity)
    if status != "alive":
        return status
    assert isinstance(identity, Mapping)
    pid = int(identity["pid"])
    recorded_ticks = int(identity["startTicks"])
    recorded_boot = str(identity["bootId"])
    pidfd_open = getattr(os, "pidfd_open", None)
    pidfd_send = getattr(signal, "pidfd_send_signal", None)
    if callable(pidfd_open) and callable(pidfd_send):
        return _signal_via_pidfd(pid, recorded_ticks, recorded_boot, sig)
    if check_process_liveness(identity) != "alive":
        return "dead"
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        return "dead"
    except PermissionError:
        return "unknown"
    return "signaled"


def _signal_via_pidfd(pid: int, recorded_ticks: int, recorded_boot: str, sig: int) -> SignalOutcome:
    try:
        fd = os.pidfd_open(pid, 0)
    except ProcessLookupError:
        return "dead"
    except OSError:
        return "unknown"
    try:
        outcome = check_process_liveness(
            {"pid": pid, "startTicks": recorded_ticks, "bootId": recorded_boot}
        )
        if outcome != "alive":
            return outcome
        signal.pidfd_send_signal(fd, sig)
        return "signaled"
    except ProcessLookupError:
        return "dead"
    except PermissionError:
        return "unknown"
    finally:
        os.close(fd)


def _wait_for_process_exit(
    identity: Mapping[str, Any] | None,
    deadline: float,
    *,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> Literal["exited", "alive", "unknown"]:
    while clock() < deadline:
        live = check_process_liveness(identity)
        if live == "dead":
            return "exited"
        if live == "unknown":
            return "unknown"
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
    term_outcome = signal_verified_process(identity, signal.SIGTERM)
    if term_outcome != "signaled":
        return "exited" if term_outcome == "dead" else "unknown"
    waited = _wait_for_process_exit(
        identity, clock() + max(0.0, grace_seconds), sleep=sleep, clock=clock
    )
    if waited != "alive":
        return waited
    kill_outcome = signal_verified_process(identity, signal.SIGKILL)
    if kill_outcome != "signaled":
        return "exited" if kill_outcome == "dead" else "unknown"
    after_kill = _wait_for_process_exit(identity, clock() + 5.0, sleep=sleep, clock=clock)
    return "exited" if after_kill == "exited" else "unknown"


def _optional_task_ref(value: object) -> TaskDocumentRef | None:
    if isinstance(value, TaskDocumentRef):
        return value
    if isinstance(value, Mapping):
        return TaskDocumentRef.model_validate(dict(value))
    return None


def pipeline_receipt_agent_binding(receipt: Mapping[str, Any]) -> AgentBinding:
    """Build the Curator ``AgentBinding`` carried by a guided-pipeline launch receipt."""
    selection = receipt.get("selection")
    sel_dict = dict(selection) if isinstance(selection, Mapping) else {}
    report = receipt.get("report")
    report_path = ""
    if isinstance(report, Mapping):
        report_path = str(report.get("canonicalPath") or report.get("path") or "")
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
    """Build an isolated child/sender environment bound strictly to ``receipt``'s Curator seat.

    Copies ``os.environ`` (or ``base_env``) without mutating it, overwrites all seven ``AR_*``
    binding variables, clears ``CLEARED_SEAT_VARIABLES``, and removes ``AR_EXPLAINER_BINDING``.
    """
    env = dict(os.environ if base_env is None else base_env)
    env.pop(EXPLAINER_BINDING_ENV, None)
    env.update(pipeline_receipt_agent_binding(receipt).environment())
    return env


def pipeline_profile_observed_effort(profile: Any) -> str | None:
    """Extract explicitly configured non-blank reasoning/seat effort, else ``None``."""
    if profile is None:
        return None
    kind = getattr(profile, "kind", None)
    if kind == "host_seat":
        raw = getattr(profile, "effort", None)
    elif kind == "openai_compatible":
        extra = getattr(profile, "extra_body", None)
        raw = extra.get("reasoning_effort") if isinstance(extra, Mapping) else None
    else:
        return None
    if isinstance(raw, str):
        cleaned = raw.strip()
        return cleaned or None
    return None


def apply_observed_pipeline_choices(receipt: dict[str, Any]) -> None:
    """Stamp truthful ``choices.*.observedValue`` fields onto a running guided-pipeline receipt."""
    spec = receipt.get("pipelineLaunchSpec")
    spec_map = spec if isinstance(spec, Mapping) else {}
    raw_choices = receipt.get("choices")
    choices: dict[str, Any] = dict(raw_choices) if isinstance(raw_choices, Mapping) else {}

    raw_agent = choices.get("agent")
    agent_choice: dict[str, Any] = (
        dict(raw_agent)
        if isinstance(raw_agent, Mapping)
        else {"value": CURATOR_PIPELINE_HARNESS, "source": "our settings"}
    )
    agent_choice["observedValue"] = CURATOR_PIPELINE_HARNESS
    choices["agent"] = agent_choice

    raw_model_spec = spec_map.get("profileModel")
    resolved_model = (
        raw_model_spec.strip()
        if isinstance(raw_model_spec, str) and raw_model_spec.strip()
        else None
    )
    raw_model = choices.get("model")
    model_choice: dict[str, Any] = (
        dict(raw_model)
        if isinstance(raw_model, Mapping)
        else {"value": receipt.get("pipelineProfile"), "source": "our settings"}
    )
    if resolved_model is not None:
        model_choice["observedValue"] = resolved_model
    else:
        model_choice.pop("observedValue", None)
    choices["model"] = model_choice

    raw_effort_spec = spec_map.get("profileEffort")
    observed_effort = (
        raw_effort_spec.strip()
        if isinstance(raw_effort_spec, str) and raw_effort_spec.strip()
        else None
    )
    raw_effort = choices.get("effort")
    if observed_effort is not None:
        effort_choice: dict[str, Any] = (
            dict(raw_effort)
            if isinstance(raw_effort, Mapping)
            else {"value": None, "source": "not applicable"}
        )
        effort_choice["observedValue"] = observed_effort
        choices["effort"] = effort_choice
    elif isinstance(raw_effort, Mapping):
        effort_choice = dict(raw_effort)
        effort_choice.pop("observedValue", None)
        choices["effort"] = effort_choice

    receipt["choices"] = choices


def _read_spawn_receipt(receipt_path: Path) -> Mapping[str, Any]:
    try:
        raw = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, Mapping) else {}


def _read_pipe_line(fd: int, timeout_seconds: float) -> bytes:
    chunks: list[bytes] = []
    deadline = time.monotonic() + timeout_seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("timed out waiting for detached curation process identity")
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            raise TimeoutError("timed out waiting for detached curation process identity")
        part = os.read(fd, 4096)
        if not part:
            break
        chunks.append(part)
        if b"\n" in part:
            break
    return b"".join(chunks).strip()


def spawn_pipeline_execution(
    receipt_path: Path,
    *,
    publish_identity: Callable[[dict[str, Any]], None],
    repair_verdict_path: Path | None = None,
    timeout_seconds: float = _SPAWN_HANDSHAKE_TIMEOUT_SECONDS,
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Spawn detached ``_curate-execution``, publish its PID triple, then send release byte ``G``."""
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
        child_env = pipeline_receipt_environment(_read_spawn_receipt(receipt_path))
        child_proc = subprocess.Popen(
            cmd,
            env=child_env,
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
            raise RuntimeError(
                "detached curation launcher exited without publishing process identity"
            )
        identity = json.loads(raw_identity.decode("utf-8"))
        if not isinstance(identity, dict) or check_process_liveness(identity) == "unknown":
            raise RuntimeError(
                f"detached curation launcher published invalid identity: {identity!r}"
            )
        expected_build = current_build_identity()
        child_build = identity.get("buildIdentity")
        if child_build != expected_build:
            raise RuntimeError(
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


def _register_published_generation(receipt_path: Path) -> None:
    """Register the published generation in the bounded recovery index before RELEASE_BYTE."""
    from agents_remember.cli.role_pipeline_notifications import (  # noqa: PLC0415
        register_pipeline_recovery_path,
    )

    try:
        latest = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(latest, Mapping):
        return
    coord_raw = (latest.get("pipelineLaunchSpec") or {}).get("coordinationRoot")
    if isinstance(coord_raw, str) and coord_raw:
        register_pipeline_recovery_path(Path(coord_raw), receipt_path, latest)


def pipeline_inner_seat_ids(receipt: Mapping[str, Any]) -> list[str]:
    """All inner Cloud seat IDs still tracked on ``receipt``."""
    raw = receipt.get("innerSeatIds")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, str) and item]


def pipeline_uncertain_seat_ids(receipt: Mapping[str, Any]) -> set[str]:
    """Inner seat IDs whose creation outcome was unresolved when the runner stopped."""
    raw = receipt.get("uncertainInnerSeatIds")
    if not isinstance(raw, list):
        return set()
    return {item for item in raw if isinstance(item, str) and item}


def _apply_inner_seat_event(
    seats: list[str], uncertain: list[str], event: str, inner_agent_id: str
) -> tuple[list[str], list[str]]:
    if event in {"minted", "lost", "uncertain"}:
        next_seats = seats if inner_agent_id in seats else [*seats, inner_agent_id]
        next_uncertain = uncertain if inner_agent_id in uncertain else [*uncertain, inner_agent_id]
        return next_seats, next_uncertain
    if event == "created":
        next_seats = seats if inner_agent_id in seats else [*seats, inner_agent_id]
        return next_seats, [s for s in uncertain if s != inner_agent_id]
    if event == "archived":
        return (
            [s for s in seats if s != inner_agent_id],
            [s for s in uncertain if s != inner_agent_id],
        )
    return seats, uncertain


def record_pipeline_inner_seat_event(receipt_path: Path, event: str, inner_agent_id: str) -> None:
    """Persist minted/lost/uncertain/archived inner Cloud seat IDs under short receipt lock."""
    with exclusive_file_lock(receipt_path, "role execution receipt"):
        raw = json.loads(receipt_path.read_text(encoding="utf-8"))
        seats = pipeline_inner_seat_ids(raw)
        uncertain = [s for s in raw.get("uncertainInnerSeatIds", []) if isinstance(s, str) and s]
        next_seats, next_uncertain = _apply_inner_seat_event(
            seats, uncertain, event, inner_agent_id
        )
        raw["innerSeatIds"] = next_seats
        raw["uncertainInnerSeatIds"] = next_uncertain
        raw["updatedAt"] = _now_iso()
        _atomic_write_json(receipt_path, raw)


@dataclass(frozen=True, slots=True)
class InnerSeatArchiveResult:
    """Outcome of settling all owed inner Cloud seats recorded on a pipeline receipt."""

    archived: tuple[str, ...]
    gone: tuple[str, ...]
    owed: tuple[dict[str, str], ...]
    host_calls: int


def settle_pipeline_inner_seats(
    config: McpRuntimeConfig,
    receipt_path: Path,
    *,
    host: Any = None,
) -> InnerSeatArchiveResult:
    """Archive every remaining inner Cloud seat on ``receipt_path``, keeping uncertain debt owed."""
    with exclusive_file_lock(receipt_path, "role execution receipt"):
        current = json.loads(receipt_path.read_text(encoding="utf-8"))
        seats = pipeline_inner_seat_ids(current)
        uncertain = pipeline_uncertain_seat_ids(current)
    if not seats:
        return InnerSeatArchiveResult((), (), (), 0)
    bound_host = host if host is not None else host_port()
    archived: list[str] = []
    gone: list[str] = []
    owed: list[dict[str, str]] = []
    cleared: set[str] = set()
    host_calls = 0
    for seat_id in seats:
        host_calls += 1
        is_uncertain = seat_id in uncertain
        try:
            reply = bound_host.archive_seat(config, seat_id)
        except HostCallFailure as error:
            owed.append({"agentId": seat_id, "reason": str(error)})
            continue
        if reply.archived is True:
            archived.append(seat_id)
            cleared.add(seat_id)
        elif reply.found is False and not is_uncertain:
            gone.append(seat_id)
            cleared.add(seat_id)
        elif reply.found is False and is_uncertain:
            owed.append(
                {
                    "agentId": seat_id,
                    "reason": (
                        "The inner host seat creation was unresolved; host absence does not "
                        "clear owed archival debt until creation settles."
                    ),
                }
            )
        else:
            owed.append({"agentId": seat_id, "reason": "The host did not confirm archival."})
    if cleared:
        with exclusive_file_lock(receipt_path, "role execution receipt"):
            latest = json.loads(receipt_path.read_text(encoding="utf-8"))
            latest["innerSeatIds"] = [
                sid for sid in pipeline_inner_seat_ids(latest) if sid not in cleared
            ]
            latest["uncertainInnerSeatIds"] = [
                sid for sid in pipeline_uncertain_seat_ids(latest) if sid not in cleared
            ]
            latest["updatedAt"] = _now_iso()
            _atomic_write_json(receipt_path, latest)
    return InnerSeatArchiveResult(tuple(archived), tuple(gone), tuple(owed), host_calls)


def build_curator_pipeline_agent_option(
    settings: AgenticSettings,
    *,
    paseo_available: bool = True,
) -> dict[str, Any] | None:
    """Build synthetic ``curator-pipeline`` catalog agent option for ``role == 'curator'``."""
    profiles = settings.curator_pipeline.profiles
    if not profiles:
        return None
    default_profile = settings.curator_pipeline.default_profile
    models: list[dict[str, Any]] = []
    for name in sorted(profiles):
        profile = profiles[name]
        models.append(
            _profile_model_option(
                name,
                profile,
                is_default=(name == default_profile),
                paseo_available=paseo_available,
            )
        )
    return {
        "id": CURATOR_PIPELINE_HARNESS,
        "label": "Guided pipeline",
        "modelsKnown": True,
        "modesKnown": True,
        "acceptsToolServers": False,
        "modes": [],
        "models": models,
    }


def _profile_model_option(
    name: str,
    profile: CuratorProfileSettings,
    *,
    is_default: bool,
    paseo_available: bool,
) -> dict[str, Any]:
    kind_tag = "local" if profile.kind == "openai_compatible" else f"host:{profile.harness}"
    available = True
    unavailable_reason: str | None = None
    if profile.kind == "host_seat":
        if profile.harness != SUPPORTED_HOST_SEAT_HARNESS:
            available = False
            unavailable_reason = non_claude_host_seat_reason(name, profile.harness or "")
        elif not paseo_available:
            available = False
            unavailable_reason = (
                f"Paseo runtime is unreachable (pinned {pinned_paseo_version()}); "
                f"host_seat profile {name!r} is unavailable until Paseo responds."
            )
    option: dict[str, Any] = {
        "id": name,
        "label": f"{name} ({kind_tag})",
        "efforts": [],
        "defaultEffort": None,
        "isDefault": is_default,
        "serviceTiers": [],
        "features": [],
        "available": available,
    }
    if unavailable_reason is not None:
        option["unavailableReason"] = unavailable_reason
    return option


def pipeline_model_options_payload(
    agent_id: str = "curator-pipeline", model_id: str = ""
) -> dict[str, Any]:
    """Exact ``launcher_model_options`` Mode-2 short-circuit shape for ``curator-pipeline``."""
    fresh = {"source": "fresh", "readAt": None}
    return {
        "agentId": agent_id,
        "modelId": model_id,
        "efforts": [],
        "defaultEffort": None,
        "serviceTiers": [],
        "serviceTierError": None,
        "features": [],
        "discovery": {"features": dict(fresh), "serviceTiers": dict(fresh)},
    }


def pipeline_process_liveness(receipt: Mapping[str, Any]) -> ProcessLiveness:
    """Check actual process identity whenever ``pipelineProcess`` is present (even post-commit)."""
    proc = receipt.get("pipelineProcess")
    if isinstance(proc, Mapping):
        return check_process_liveness(proc)
    if str(receipt.get("status") or "") in {"starting", "running"}:
        return "unknown"
    return "dead"


def is_stranded_starting_receipt(receipt: Mapping[str, Any]) -> bool:
    """Whether a ``starting`` receipt without ``pipelineProcess`` exceeded handshake timeout."""
    return _is_stranded_starting(receipt, now_utc=datetime.now(UTC))


def _is_stranded_starting(receipt: Mapping[str, Any], *, now_utc: datetime) -> bool:
    if receipt.get("status") != "starting" or isinstance(receipt.get("pipelineProcess"), Mapping):
        return False
    raw_ts = receipt.get("startingAt") or receipt.get("createdAt") or receipt.get("updatedAt")
    if not isinstance(raw_ts, str) or not raw_ts:
        return False
    try:
        parsed = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
    except ValueError:
        return False
    return (now_utc - parsed).total_seconds() >= _STRANDED_STARTING_SECONDS


def _recovery_note_for_receipt(current: Mapping[str, Any]) -> str:
    baseline = current.get("baselineMemoryTree")
    agent_id = current.get("agentId") or ""
    if not isinstance(baseline, str) or not baseline:
        return ""
    return (
        f" Baseline memory tree at start: {baseline[:12]}. "
        "Inspect or restore dirty memory edits via worktree_status before replacing "
        f"with replacesAgentId={agent_id}."
    )


def _same_process_triple(current: Mapping[str, Any], expected: Mapping[str, Any]) -> bool:
    cur_proc = current.get("pipelineProcess")
    exp_proc = expected.get("pipelineProcess")
    if not isinstance(cur_proc, Mapping) or not isinstance(exp_proc, Mapping):
        return False
    return (
        cur_proc.get("pid") == exp_proc.get("pid")
        and cur_proc.get("startTicks") == exp_proc.get("startTicks")
        and cur_proc.get("bootId") == exp_proc.get("bootId")
    )


def _receipt_matches_live_running(
    current: Mapping[str, Any],
    expected: Mapping[str, Any],
    *,
    expected_status: str = "running",
) -> bool:
    archive = current.get("leafArchive")
    closing = isinstance(archive, dict) and archive.get("closing") is True
    same_seat = (
        current.get("requestId") == expected.get("requestId")
        and current.get("agentId") == expected.get("agentId")
        and current.get("heldStoreGeneration") == expected.get("heldStoreGeneration")
        and int(current.get("repairRound") or 1) == int(expected.get("repairRound") or 1)
    )
    if not (
        same_seat
        and not isinstance(current.get("retiredBy"), dict)
        and not isinstance(current.get("retireIntent"), dict)
        and not closing
        and current.get("status") == expected_status
    ):
        return False
    if expected_status == "starting":
        return current.get("pipelineProcess") is None
    return _same_process_triple(current, expected)


def _settle_stranded_starting(path: Path, receipt: dict[str, Any]) -> dict[str, Any]:
    from agents_remember.cli.role_pipeline_notifications import (  # noqa: PLC0415
        FailureIntentSpec,
        attach_terminal_failure_intents,
    )

    now_dt = datetime.now(UTC)
    if not _is_stranded_starting(receipt, now_utc=now_dt):
        return receipt
    with exclusive_file_lock(path, "role execution receipt"):
        if not path.is_file():
            return receipt
        current = json.loads(path.read_text(encoding="utf-8"))
        if not _receipt_matches_live_running(
            current, receipt, expected_status="starting"
        ) or not _is_stranded_starting(current, now_utc=now_dt):
            return current
        now = _now_iso()
        detail = (
            "Parent died or abandoned launch before publishing detached process identity; "
            f"child aborted before Stage 0. Replace with replacesAgentId={current.get('agentId')}."
        )
        current["status"] = "failed"
        current["stopReason"] = "spawn_abandoned"
        current["detail"] = detail
        current["updatedAt"] = now
        current["terminalObservedAt"] = now
        current["pipelineOutcome"] = {
            "status": "failed",
            "stopReason": "spawn_abandoned",
            "detail": detail,
            "computationOk": False,
            "evidenceFlushed": False,
            "innerSeatsArchived": True,
            "handoffDelivered": False,
            "pendingDelivery": None,
        }
        attach_terminal_failure_intents(
            current,
            FailureIntentSpec(
                stop_reason="spawn_abandoned",
                internal_reason="spawn_abandoned",
                last_stage="spawn",
                detail=detail,
            ),
        )
        _atomic_write_json(path, current)
        return current


def reconcile_running_pipeline_receipt(path: Path, receipt: dict[str, Any]) -> dict[str, Any]:
    """Settle confirmed-dead ``running`` or stranded ``starting`` pipeline receipts under lock."""
    from agents_remember.cli.role_pipeline_notifications import (  # noqa: PLC0415
        FailureIntentSpec,
        attach_terminal_failure_intents,
    )

    status = receipt.get("status")
    if status == "starting":
        return _settle_stranded_starting(path, receipt)
    if status != "running":
        return receipt
    if check_process_liveness(receipt.get("pipelineProcess")) != "dead":
        return receipt
    with exclusive_file_lock(path, "role execution receipt"):
        if not path.is_file():
            return receipt
        current = json.loads(path.read_text(encoding="utf-8"))
        if (
            not _receipt_matches_live_running(current, receipt)
            or check_process_liveness(current.get("pipelineProcess")) != "dead"
        ):
            return current
        now = _now_iso()
        stderr_log = current.get("runnerStderrLog")
        log_note = (
            f" Inspect crash log: {stderr_log}"
            if isinstance(stderr_log, str) and stderr_log
            else ""
        )
        detail = (
            "The guided curation pipeline process exited before publishing its final outcome."
            + log_note
            + _recovery_note_for_receipt(current)
        )
        current["status"] = "failed"
        current["stopReason"] = "process_exited_unexpectedly"
        current["detail"] = detail
        current["updatedAt"] = now
        current["terminalObservedAt"] = now
        current["pipelineOutcome"] = {
            "status": "failed",
            "stopReason": "process_exited_unexpectedly",
            "detail": detail,
            "computationOk": False,
            "evidenceFlushed": False,
            "innerSeatsArchived": not pipeline_inner_seat_ids(current),
            "handoffDelivered": False,
            "pendingDelivery": None,
        }
        attach_terminal_failure_intents(
            current,
            FailureIntentSpec(
                stop_reason="process_exited_unexpectedly",
                internal_reason="process_exited_unexpectedly",
                last_stage="running",
                detail=detail,
            ),
        )
        _atomic_write_json(path, current)
        return current


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    encoded = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, encoded.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


__all__ = [
    "GUIDED_PIPELINE_EXECUTION_KIND",
    "RELEASE_BYTE",
    "InnerSeatArchiveResult",
    "apply_observed_pipeline_choices",
    "build_curator_pipeline_agent_option",
    "check_process_liveness",
    "current_build_identity",
    "is_guided_pipeline_receipt",
    "is_stranded_starting_receipt",
    "pipeline_canonical_report_path",
    "pipeline_inner_seat_ids",
    "pipeline_model_options_payload",
    "pipeline_process_liveness",
    "pipeline_profile_observed_effort",
    "pipeline_receipt_agent_binding",
    "pipeline_receipt_environment",
    "pipeline_runner_stderr_path",
    "pipeline_scratch_dir",
    "pipeline_uncertain_seat_ids",
    "read_boot_id",
    "read_process_identity",
    "reconcile_running_pipeline_receipt",
    "record_pipeline_inner_seat_event",
    "settle_pipeline_inner_seats",
    "signal_verified_process",
    "spawn_pipeline_execution",
    "stop_pipeline_process",
]
