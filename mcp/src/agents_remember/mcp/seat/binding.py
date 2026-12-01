"""Stdlib-only server-binding record mirror for the seat forwarder (L51-R1/L51-R2).

The seat server runs detached from the harness, while each thread's forwarder runs under the
harness process. After joining a greeted seat server, the forwarder writes its own per-PID record
under ``<bindingsDir>/<forwarder_pid>.json`` using the seat server's authoritative binding summary
from the greeting plus this forwarder's own ``/proc`` process ancestry.

Standard library only and no ``threading`` import: the forwarder loads this file by its path and
forks its build reader.
"""

from __future__ import annotations

import atexit
import contextlib
import json
import os
import time
from typing import Any

PROC_ROOT = "/proc"
BINDING_ANCESTOR_LIMIT = 8
_STAT_PPID_INDEX = 1
_STAT_STARTTIME_INDEX = 19
_VALID_STATES = frozenset({"bound", "unbound", "unreadable"})


def _read_stat_fields(pid: int) -> list[str] | None:
    try:
        with open(
            os.path.join(PROC_ROOT, str(pid), "stat"), encoding="utf-8", errors="replace"
        ) as f:
            raw = f.read()
    except OSError:
        return None
    parts = raw.rsplit(")", 1)
    if len(parts) != 2:
        return None
    return parts[1].split()


def _process_start(pid: int) -> str | None:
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


def _process_ancestors(pid: int) -> list[dict[str, Any]]:
    has_proc = os.path.isdir(PROC_ROOT)
    current = _parent_pid(pid) if has_proc else None
    if current is None and pid == os.getpid():
        current = os.getppid()
    ancestors: list[dict[str, Any]] = []
    seen = {pid}
    while (
        current is not None
        and current > 1
        and current not in seen
        and len(ancestors) < BINDING_ANCESTOR_LIMIT
    ):
        seen.add(current)
        ancestors.append({"pid": current, "processStart": _process_start(current)})
        current = _parent_pid(current) if has_proc else None
    return ancestors


def _now_iso() -> str:
    now = time.time()
    whole = int(now)
    micros = int((now - whole) * 1_000_000)
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(whole)) + f".{micros:06d}Z"


def _atomic_write(path: str, text: str) -> None:
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    tmp = os.path.join(folder, f".{os.getpid()}.{time.monotonic_ns()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _valid_info(info: object) -> dict[str, Any] | None:
    if not isinstance(info, dict):
        return None
    bindings_dir = info.get("bindingsDir")
    config_path = info.get("configPath")
    state = info.get("bindingState")
    if (
        not isinstance(bindings_dir, str)
        or not bindings_dir
        or not isinstance(config_path, str)
        or not config_path
        or state not in _VALID_STATES
    ):
        return None
    return info


def build_record(info: dict[str, Any]) -> dict[str, Any]:
    """Assemble a ``ServerBindingRecord``-shaped dict for this forwarder process."""
    pid = os.getpid()
    parent_pid = os.getppid()
    return {
        "pid": pid,
        "processStart": _process_start(pid),
        "startedAt": _now_iso(),
        "configPath": info["configPath"],
        "parentPid": parent_pid,
        "parentProcessStart": _process_start(parent_pid),
        "ancestors": _process_ancestors(pid),
        "bindingState": info["bindingState"],
        "binding": info.get("binding"),
        "unreadableReason": info.get("unreadableReason"),
    }


class BindingRegistration:
    """Lifecycle owner for one forwarder's ``runtime/server-bindings/<pid>.json`` record."""

    def __init__(self) -> None:
        self._path: str | None = None
        self._atexit_registered = False

    def refresh(self, info: object) -> str | None:
        """Write or refresh the forwarder's binding file from a greeted server's summary."""
        valid = _valid_info(info)
        if valid is None:
            return self._path
        target = os.path.join(valid["bindingsDir"], f"{os.getpid()}.json")
        if self._path is not None and self._path != target:
            with contextlib.suppress(OSError):
                os.unlink(self._path)
            self._path = None
        payload = json.dumps(build_record(valid), indent=2) + "\n"
        try:
            _atomic_write(target, payload)
        except OSError:
            return self._path
        self._path = target
        if not self._atexit_registered:
            atexit.register(self.cleanup)
            self._atexit_registered = True
        return target

    def cleanup(self) -> None:
        """Idempotently remove the forwarder's binding file."""
        if self._atexit_registered:
            atexit.unregister(self.cleanup)
            self._atexit_registered = False
        if self._path is not None:
            path, self._path = self._path, None
            with contextlib.suppress(OSError):
                os.unlink(path)
