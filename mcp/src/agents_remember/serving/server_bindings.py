"""Live MCP server binding and process-ancestry records (L51-R1).

Each MCP server writes a small per-PID record under
``<coordination-root>/runtime/server-bindings/<pid>.json`` at startup and
removes it on exit.  Keeping these records separate from
``runtime/servers/<pid>.json`` preserves older server-inventory readers and
single-file glob assertions on ``runtime/servers/``.
"""

from __future__ import annotations

import atexit
import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from agents_remember.kernel.atomic_write import atomic_write_text
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig

logger = logging.getLogger(__name__)

BINDING_ANCESTOR_LIMIT = 8
PROC_ROOT = Path("/proc")
CAPABILITY_PROTECTED_SKIP_REASON = "capability-protected"
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_STAT_PPID_INDEX = 1
_STAT_STARTTIME_INDEX = 19
_MCP_SERVER_CMDLINE_MARKERS: tuple[bytes, ...] = (
    b"agents_remember.mcp",
    b"agents_remember/mcp/seat/forwarder.py",
    b"agents_remember/mcp/seat/serve.py",
)


class ProcessAncestor(BaseModel):
    """One ancestor PID and its Linux ``/proc/<pid>/stat`` start time when readable."""

    model_config = ConfigDict(extra="forbid")

    pid: int
    processStart: str | None = None


class BoundIdentityPayload(BaseModel):
    """The agent-binding identity fields recorded for a bound MCP server."""

    model_config = ConfigDict(extra="forbid")

    agentId: str
    requestId: str
    role: str
    sprintDocumentRef: dict[str, str] | None = None
    masterDocumentRef: dict[str, str] | None = None
    taskDocumentRef: dict[str, str] | None = None


class ServerBindingRecord(BaseModel):
    """Per-PID runtime record describing a live MCP server's binding and ancestry."""

    model_config = ConfigDict(extra="forbid")

    pid: int
    processStart: str | None
    startedAt: str
    configPath: str
    parentPid: int
    parentProcessStart: str | None
    ancestors: list[ProcessAncestor]
    bindingState: Literal["bound", "unbound", "unreadable"]
    binding: BoundIdentityPayload | None = None
    unreadableReason: str | None = None
    detached: bool = False


class _BindingWarnings:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reported = False

    def report(self, error: OSError) -> None:
        with self._lock:
            if self._reported:
                return
            self._reported = True
        logger.warning("The server binding record could not be written: %s", error)


_WARNINGS = _BindingWarnings()


def bindings_directory(config: McpRuntimeConfig) -> Path:
    """Return the runtime directory holding per-PID server binding records."""
    return config.coordination_root / "runtime" / "server-bindings"


def proc_available() -> bool:
    """Return whether ``PROC_ROOT`` is readable as a procfs directory."""
    return PROC_ROOT.is_dir()


def _read_stat_fields(pid: int) -> list[str] | None:
    try:
        raw = (PROC_ROOT / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    # The comm field may contain spaces or parentheses; fields after the final ')'
    # start at process state (index 0), with ppid at index 1 and starttime at index 19.
    parts = raw.rsplit(")", 1)
    if len(parts) != 2:
        return None
    return parts[1].split()


def process_start(pid: int) -> str | None:
    """Read ``starttime`` from ``PROC_ROOT/<pid>/stat``, or ``None`` if unavailable."""
    fields = _read_stat_fields(pid)
    if fields is None or len(fields) <= _STAT_STARTTIME_INDEX:
        return None
    return fields[_STAT_STARTTIME_INDEX]


def _parent_pid(pid: int) -> int | None:
    fields = _read_stat_fields(pid)
    if fields is None or len(fields) <= _STAT_PPID_INDEX:
        return None
    try:
        return int(fields[_STAT_PPID_INDEX])
    except ValueError:
        return None


def process_ancestors(pid: int, *, limit: int = BINDING_ANCESTOR_LIMIT) -> list[ProcessAncestor]:
    """Walk upward from ``pid``'s parent through procfs, capped at ``limit`` entries."""
    if limit <= 0:
        return []
    has_proc = proc_available()
    current = _parent_pid(pid) if has_proc else None
    if current is None and pid == os.getpid():
        current = os.getppid()
    ancestors: list[ProcessAncestor] = []
    seen: set[int] = {pid}
    while current is not None and current > 1 and current not in seen and len(ancestors) < limit:
        seen.add(current)
        ancestors.append(ProcessAncestor(pid=current, processStart=process_start(current)))
        current = _parent_pid(current) if has_proc else None
    return ancestors


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def register_server_binding(
    config: McpRuntimeConfig,
    *,
    binding_state: Literal["bound", "unbound", "unreadable"],
    binding: BoundIdentityPayload | None = None,
    unreadable_reason: str | None = None,
    detached: bool = False,
) -> Callable[[], None]:
    """Write this server's binding record and return an idempotent exit cleanup callback."""
    pid = os.getpid()
    parent_pid = os.getppid()
    record = ServerBindingRecord(
        pid=pid,
        processStart=process_start(pid),
        startedAt=_now_iso(),
        configPath=str(config.config_path),
        parentPid=parent_pid,
        parentProcessStart=process_start(parent_pid),
        ancestors=process_ancestors(pid),
        bindingState=binding_state,
        binding=binding,
        unreadableReason=unreadable_reason,
        detached=detached,
    )
    path = bindings_directory(config) / f"{record.pid}.json"
    # Keep plain (non-detached) JSON byte-compatible with readers that predate the field.
    exclude = None if record.detached else {"detached"}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, record.model_dump_json(indent=2, exclude=exclude) + "\n")
    except OSError as error:
        _WARNINGS.report(error)

    def cleanup() -> None:
        atexit.unregister(cleanup)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("The server binding record could not be removed: %s", path)

    atexit.register(cleanup)
    return cleanup


def _alive(record: ServerBindingRecord) -> bool:
    if record.pid <= 0:
        return False
    try:
        os.kill(record.pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    actual_start = process_start(record.pid)
    return (
        record.processStart is None or actual_start is None or record.processStart == actual_start
    )


def _read_binding_record(path: Path) -> ServerBindingRecord | None:
    try:
        record = ServerBindingRecord.model_validate_json(path.read_bytes())
    except (OSError, ValidationError):
        return None
    if not _alive(record):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("A dead server binding record could not be removed: %s", path)
        return None
    return record


def live_server_bindings(config: McpRuntimeConfig) -> list[ServerBindingRecord]:
    """Return all live server binding records, reclaiming dead or recycled-PID files."""
    try:
        paths = sorted(bindings_directory(config).glob("*.json"))
    except OSError as error:
        logger.warning("The runtime server binding records could not be read: %s", error)
        return []
    records: list[ServerBindingRecord] = []
    for path in paths:
        record = _read_binding_record(path)
        if record is not None:
            records.append(record)
    return records


def _has_matching_harness_env(entry: Path, target_env: bytes) -> bool:
    try:
        raw_env = (entry / "environ").read_bytes()
    except OSError:
        return False
    return target_env in raw_env.split(b"\x00")


def _is_mcp_server_process(entry: Path) -> bool | None:
    try:
        raw_cmdline = (entry / "cmdline").read_bytes()
    except OSError:
        return None
    return any(marker in raw_cmdline for marker in _MCP_SERVER_CMDLINE_MARKERS)


def harness_root_pids(agent_id: str) -> list[ProcessAncestor] | None:
    """Return root harness process IDs carrying ``PASEO_AGENT_ID=<agent_id>``, or ``None`` without procfs."""
    if not proc_available():
        return None
    if not agent_id:
        return []
    try:
        entries = list(PROC_ROOT.iterdir())
    except OSError:
        return None
    target_env = f"PASEO_AGENT_ID={agent_id}".encode()
    matching: dict[int, int | None] = {}
    for entry in entries:
        if not entry.name.isdigit():
            continue
        if not _has_matching_harness_env(entry, target_env):
            continue
        is_mcp = _is_mcp_server_process(entry)
        if is_mcp is None or is_mcp:
            continue
        pid = int(entry.name)
        matching[pid] = _parent_pid(pid)
    roots = sorted(pid for pid, ppid in matching.items() if ppid not in matching)
    return [ProcessAncestor(pid=pid, processStart=process_start(pid)) for pid in roots]


@dataclass(frozen=True, slots=True)
class AncestorBindingCheck:
    """Result of inspecting a binding record's recorded ancestors for foreign seats."""

    foreign_ancestors: tuple[tuple[int, str], ...] = ()
    unreadable_reason: str | None = None
    skipped_ancestors: tuple[tuple[int, str], ...] = ()


@dataclass(frozen=True, slots=True)
class _AncestorInspection:
    foreign_hit: tuple[int, str] | None = None
    unreadable_reason: str | None = None
    skipped: tuple[int, str] | None = None


def _recorded_lineage(record: ServerBindingRecord) -> list[ProcessAncestor]:
    lineage: list[ProcessAncestor] = []
    seen: dict[int, int] = {}
    candidates: list[ProcessAncestor] = []
    if record.parentPid > 0:
        candidates.append(
            ProcessAncestor(pid=record.parentPid, processStart=record.parentProcessStart)
        )
    candidates.extend(record.ancestors)
    for ancestor in candidates:
        if ancestor.pid <= 0:
            continue
        existing_idx = seen.get(ancestor.pid)
        if existing_idx is None:
            seen[ancestor.pid] = len(lineage)
            lineage.append(ancestor)
        elif lineage[existing_idx].processStart is None and ancestor.processStart is not None:
            lineage[existing_idx] = ancestor
    return lineage


def _process_uid(pid: int) -> int | None:
    try:
        return (PROC_ROOT / str(pid)).stat().st_uid
    except OSError:
        return None


def _paseo_agent_id_from_env(raw_env: bytes) -> str | None:
    prefix = b"PASEO_AGENT_ID="
    for entry in raw_env.split(b"\x00"):
        if entry.startswith(prefix):
            value = entry[len(prefix) :].decode("utf-8", errors="replace")
            return value or None
    return None


def _parse_status_cap_hex(raw: str, field_name: str) -> int | None:
    prefix = f"{field_name}:"
    parsed: int | None = None
    for line in raw.splitlines():
        if not line.startswith(prefix):
            continue
        if parsed is not None:
            return None
        value = line[len(prefix) :].strip()
        if not value or not all(ch in _HEX_DIGITS for ch in value):
            return None
        parsed = int(value, 16)
    return parsed


def _process_permitted_caps(pid: int) -> int | None:
    try:
        raw = (PROC_ROOT / str(pid) / "status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return _parse_status_cap_hex(raw, "CapPrm")


def _reader_effective_caps() -> int | None:
    try:
        raw = (PROC_ROOT / "self" / "status").read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return 0
    except OSError:
        return None
    return _parse_status_cap_hex(raw, "CapEff")


def _unreadable_ancestor_env_reason(pid: int, error: OSError) -> str:
    return f"Could not read /proc/{pid}/environ for same-UID ancestor PID {pid} ({error})."


def _recycled_parent_reason(pid: int, recorded: str, live: str | None) -> str:
    return (
        f"Parent PID {pid} was recycled "
        f"(recorded processStart={recorded}, live={live}); "
        "parent identity cannot be verified."
    )


def _classify_eacces_ancestor(
    ancestor: ProcessAncestor,
    *,
    live_start: str,
    direct_parent_pid: int,
    error: PermissionError,
) -> _AncestorInspection:
    target_cap_prm = _process_permitted_caps(ancestor.pid)
    # Re-check starttime after reading status so a PID recycled mid-check cannot spoof capabilities.
    rechecked_start = process_start(ancestor.pid)
    if rechecked_start != live_start:
        if ancestor.pid == direct_parent_pid:
            recorded = ancestor.processStart or live_start
            return _AncestorInspection(
                unreadable_reason=_recycled_parent_reason(ancestor.pid, recorded, rechecked_start)
            )
        return _AncestorInspection(
            unreadable_reason=(
                f"Same-UID ancestor PID {ancestor.pid} changed processStart during capability "
                f"check (before={live_start}, after={rechecked_start}); "
                "ancestor identity cannot be verified."
            )
        )
    if target_cap_prm is None:
        return _AncestorInspection(
            unreadable_reason=_unreadable_ancestor_env_reason(ancestor.pid, error)
        )
    reader_cap_eff = _reader_effective_caps()
    if reader_cap_eff is None or (target_cap_prm & ~reader_cap_eff) == 0:
        return _AncestorInspection(
            unreadable_reason=_unreadable_ancestor_env_reason(ancestor.pid, error)
        )
    return _AncestorInspection(skipped=(ancestor.pid, CAPABILITY_PROTECTED_SKIP_REASON))


def _read_ancestor_env_outcome(
    ancestor: ProcessAncestor,
    *,
    live_start: str,
    direct_parent_pid: int,
    agent_id: str,
) -> _AncestorInspection:
    try:
        raw_env = (PROC_ROOT / str(ancestor.pid) / "environ").read_bytes()
    except PermissionError as error:
        return _classify_eacces_ancestor(
            ancestor,
            live_start=live_start,
            direct_parent_pid=direct_parent_pid,
            error=error,
        )
    except OSError as error:
        return _AncestorInspection(
            unreadable_reason=_unreadable_ancestor_env_reason(ancestor.pid, error)
        )
    paseo_id = _paseo_agent_id_from_env(raw_env)
    hit = (ancestor.pid, paseo_id) if paseo_id is not None and paseo_id != agent_id else None
    return _AncestorInspection(foreign_hit=hit)


def _inspect_recorded_ancestor(
    ancestor: ProcessAncestor,
    *,
    direct_parent_pid: int,
    agent_id: str,
) -> _AncestorInspection:
    # Read live starttime before environ so a recycled PID is never misread as a foreign seat.
    live_start = process_start(ancestor.pid)
    if live_start is None:
        return _AncestorInspection()
    if ancestor.processStart is not None and live_start != ancestor.processStart:
        reason = (
            _recycled_parent_reason(ancestor.pid, ancestor.processStart, live_start)
            if ancestor.pid == direct_parent_pid
            else None
        )
        return _AncestorInspection(unreadable_reason=reason)
    uid = _process_uid(ancestor.pid)
    if uid is None or uid != os.getuid():
        return _AncestorInspection()
    return _read_ancestor_env_outcome(
        ancestor, live_start=live_start, direct_parent_pid=direct_parent_pid, agent_id=agent_id
    )


def check_record_ancestors_for_foreign_seat(
    record: ServerBindingRecord,
    agent_id: str,
) -> AncestorBindingCheck:
    """Inspect ``record``'s recorded ancestors for a foreign ``PASEO_AGENT_ID`` (L80-R2)."""
    foreign: list[tuple[int, str]] = []
    skipped: list[tuple[int, str]] = []
    unreadable_reason: str | None = None
    for ancestor in _recorded_lineage(record):
        outcome = _inspect_recorded_ancestor(
            ancestor, direct_parent_pid=record.parentPid, agent_id=agent_id
        )
        if outcome.foreign_hit is not None:
            foreign.append(outcome.foreign_hit)
        elif outcome.skipped is not None:
            skipped.append(outcome.skipped)
        elif outcome.unreadable_reason is not None and unreadable_reason is None:
            unreadable_reason = outcome.unreadable_reason
    return AncestorBindingCheck(
        foreign_ancestors=tuple(foreign),
        unreadable_reason=unreadable_reason,
        skipped_ancestors=tuple(skipped),
    )
