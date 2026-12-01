"""Per-call tool progress: named phases, measured durations, and a transport-free sender.

A tool call owns one :class:`CallProgress`. Application and worktree code announce phases
through this module; the MCP adapter binds a :data:`ProgressSender` for the call's lifetime
so the announcements can leave as MCP progress notifications. Outside a tool call every
function here is a no-op, and a sender failure never reaches the code that announced a
phase.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

# The adapter installs one schedule-only sender per call; it must be safe to call from the
# worker thread that runs a synchronous tool handler.
ProgressSender = Callable[[str], None]

_SENDER: ContextVar[ProgressSender | None] = ContextVar("tool_progress_sender", default=None)
_PROGRESS: ContextVar[CallProgress | None] = ContextVar("tool_progress_state", default=None)


@dataclass
class CallProgress:
    """The phases of one tool call: named scopes, the current transition, and their rows."""

    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _sequence: int = 0
    _open: list[tuple[int, str, float]] = field(default_factory=list, repr=False)
    _rows: list[tuple[int, dict[str, Any]]] = field(default_factory=list, repr=False)
    _sticky: tuple[int, str, float] | None = field(default=None, repr=False)

    def _next(self) -> int:
        self._sequence += 1
        return self._sequence

    def begin_scope(self, name: str) -> int:
        with self._lock:
            token = self._next()
            self._open.append((token, name, time.perf_counter()))
        return token

    def end_scope(self, token: int) -> tuple[str, int] | None:
        with self._lock:
            for index, (candidate, name, started) in enumerate(self._open):
                if candidate != token:
                    continue
                del self._open[index]
                elapsed_ms = max(0, int((time.perf_counter() - started) * 1000))
                self._rows.append((candidate, {"phase": name, "elapsedMs": elapsed_ms}))
                return name, elapsed_ms
        return None

    def transition(self, name: str) -> str | None:
        """Close the announced phase (if any) and announce ``name`` as the new one."""
        with self._lock:
            previous = self._close_sticky_locked()
            self._sticky = (self._next(), name, time.perf_counter())
        return previous

    def finish_transition(self) -> str | None:
        with self._lock:
            return self._close_sticky_locked()

    def _close_sticky_locked(self) -> str | None:
        current = self._sticky
        if current is None:
            return None
        self._sticky = None
        token, name, started = current
        elapsed_ms = max(0, int((time.perf_counter() - started) * 1000))
        self._rows.append((token, {"phase": name, "elapsedMs": elapsed_ms}))
        return name

    def current_phase(self) -> str | None:
        with self._lock:
            if self._sticky is not None:
                return self._sticky[1]
            if self._open:
                return self._open[-1][1]
        return None

    def timings(self) -> list[dict[str, Any]]:
        with self._lock:
            ordered = sorted(self._rows, key=lambda row: row[0])
        return [dict(row) for _sequence, row in ordered]


def activate_progress(progress: CallProgress) -> object:
    """Make ``progress`` the call's collector for this context and its workers."""
    return _PROGRESS.set(progress)


def reset_progress(token: object) -> None:
    _PROGRESS.reset(token)  # type: ignore[arg-type]


def current_progress() -> CallProgress | None:
    return _PROGRESS.get()


def bind_progress_sender(sender: ProgressSender) -> object:
    return _SENDER.set(sender)


def reset_progress_sender(token: object) -> None:
    _SENDER.reset(token)  # type: ignore[arg-type]


def report_tool_progress(message: str) -> None:
    """Announce one best-effort message; a missing or failing sender changes nothing."""
    sender = _SENDER.get()
    if sender is None:
        return
    try:
        sender(message)
    except Exception:
        return


def begin_phase(name: str) -> int | None:
    progress = _PROGRESS.get()
    if progress is None:
        return None
    token = progress.begin_scope(name)
    report_tool_progress(f"phase: {name}")
    return token


def end_phase(token: int | None) -> None:
    progress = _PROGRESS.get()
    if progress is None or token is None:
        return
    ended = progress.end_scope(token)
    if ended is not None:
        name, elapsed_ms = ended
        report_tool_progress(f"phase: {name} done ({elapsed_ms} ms)")


@contextmanager
def phase(name: str) -> Iterator[None]:
    token = begin_phase(name)
    try:
        yield
    finally:
        end_phase(token)


def transition_phase(name: str) -> None:
    """Announce the next phase of an existing operation callback stream."""
    progress = _PROGRESS.get()
    if progress is None:
        report_tool_progress(f"phase: {name}")
        return
    previous = progress.transition(name)
    if previous is not None:
        report_tool_progress(f"phase: {previous} done")
    report_tool_progress(f"phase: {name}")


def finish_phase() -> None:
    progress = _PROGRESS.get()
    if progress is None:
        return
    previous = progress.finish_transition()
    if previous is not None:
        report_tool_progress(f"phase: {previous} done")


def phase_timings_ms() -> list[dict[str, Any]]:
    progress = _PROGRESS.get()
    return [] if progress is None else progress.timings()


__all__ = [
    "CallProgress",
    "activate_progress",
    "begin_phase",
    "bind_progress_sender",
    "current_progress",
    "end_phase",
    "finish_phase",
    "phase",
    "phase_timings_ms",
    "report_tool_progress",
    "reset_progress",
    "reset_progress_sender",
    "transition_phase",
]
