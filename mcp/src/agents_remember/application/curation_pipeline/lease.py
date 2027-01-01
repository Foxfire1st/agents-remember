"""Unified memory-writer lease path and SIGTERM commit deferral for guided curation.

Both ``agents-remember curate`` and the detached ``_curate-execution`` worker resolve the exact
same lease pathname for a given resolved ``memory_root`` outside ``<memory_root>``, and acquire
it through non-nesting :func:`try_file_lease`. During ``leaf_write_report(commit=True)``, an
installed SIGTERM guard defers termination up to :data:`COMMIT_DEFER_SECONDS` so a retiring seat
does not corrupt an in-flight transactional commit.
"""

from __future__ import annotations

import hashlib
import signal
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agents_remember.kernel.file_lock import FileLease, try_file_lease

COMMIT_DEFER_SECONDS = 30.0
RETIRE_SIGTERM_GRACE_SECONDS = COMMIT_DEFER_SECONDS + 5.0
LEASE_RESOURCE_NAME = "guided curation memory writer"


class TerminationRequested(BaseException):
    """Raised when SIGTERM requests orderly shutdown outside or right after a commit."""

    def __init__(self, message: str, *, run_result: Any = None) -> None:
        super().__init__(message)
        self.run_result = run_result


def curation_lease_path(coordination_root: Path, memory_root: Path) -> Path:
    """Resolve the single writer lease pathname for ``memory_root``, strictly outside it."""
    resolved_coord = coordination_root.resolve()
    resolved_memory = memory_root.resolve()
    digest = hashlib.sha256(resolved_memory.as_posix().encode("utf-8")).hexdigest()[:16]
    lease_path = (resolved_coord / "locks" / f"curation-{digest}.lease").resolve()
    if lease_path.is_relative_to(resolved_memory):
        raise ValueError(
            f"guided curation lease path {lease_path} must stay outside memory root {resolved_memory}"
        )
    return lease_path


def acquire_curation_writer_lease(coordination_root: Path, memory_root: Path) -> FileLease | None:
    """Acquire the non-nesting writer lease for ``memory_root`` or return ``None`` if busy."""
    return try_file_lease(curation_lease_path(coordination_root, memory_root), LEASE_RESOURCE_NAME)


class _SigtermState:
    """Main-thread lock-free SIGTERM deferral and critical-section shield state."""

    def __init__(self) -> None:
        self.installed = False
        self._guard_depth = 0
        self._commit_depth = 0
        self._critical_depth = 0
        self.commit_started_at: float | None = None
        self.sigterm_received = False
        self.sigterm_received_at: float | None = None
        self._previous_handler: Any = None

    @property
    def in_commit(self) -> bool:
        return self._commit_depth > 0

    @in_commit.setter
    def in_commit(self, value: bool) -> None:
        self._commit_depth = max(self._commit_depth, 1) if value else 0

    @property
    def in_critical(self) -> bool:
        return self._critical_depth > 0

    def _defer_expired(self, now: float) -> bool:
        started = self.commit_started_at
        return started is not None and (now - started) >= COMMIT_DEFER_SECONDS

    def _sigterm_due_outside_critical(self) -> bool:
        if self._commit_depth == 0:
            return True
        return self._defer_expired(time.monotonic())

    def handle(self, _signum: int, _frame: Any) -> None:
        now = time.monotonic()
        self.sigterm_received = True
        if self.sigterm_received_at is None:
            self.sigterm_received_at = now
        if self._critical_depth > 0:
            return
        if self._commit_depth > 0 and not self._defer_expired(now):
            return
        raise TerminationRequested("SIGTERM received; stopping guided curation run cleanly.")

    def install(self) -> None:
        if self._guard_depth > 0:
            self._guard_depth += 1
            return
        self._guard_depth = 1
        self.sigterm_received = False
        self.sigterm_received_at = None
        self._commit_depth = 0
        self._critical_depth = 0
        self.commit_started_at = None
        self._previous_handler = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, self.handle)
        self.installed = True

    def uninstall(self) -> None:
        if self._guard_depth <= 0:
            return
        self._guard_depth -= 1
        if self._guard_depth > 0:
            return
        previous = self._previous_handler
        self._previous_handler = None
        self.installed = False
        self.sigterm_received = False
        self.sigterm_received_at = None
        self._commit_depth = 0
        self._critical_depth = 0
        self.commit_started_at = None
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


_SIGTERM_STATE = _SigtermState()


@contextmanager
def sigterm_guard() -> Generator[None]:
    """Install the SIGTERM handler for one detached curation run and restore it on exit."""
    _SIGTERM_STATE.install()
    try:
        yield
    finally:
        _SIGTERM_STATE.uninstall()


@contextmanager
def defer_sigterm_during_commit(*, allow_already_received: bool = False) -> Generator[None]:
    """Defer SIGTERM while a transactional commit runs, raising right after outermost exit."""
    if not _SIGTERM_STATE.installed:
        yield
        return
    outermost = _SIGTERM_STATE._commit_depth == 0
    if outermost and _SIGTERM_STATE.sigterm_received and not allow_already_received:
        raise TerminationRequested("SIGTERM already received before commit started.")
    if outermost:
        _SIGTERM_STATE.commit_started_at = time.monotonic()
    _SIGTERM_STATE._commit_depth += 1
    primary_exc: BaseException | None = None
    try:
        yield
    except BaseException as exc:
        primary_exc = exc
        raise
    finally:
        _SIGTERM_STATE._commit_depth = max(0, _SIGTERM_STATE._commit_depth - 1)
        if _SIGTERM_STATE._commit_depth == 0:
            _SIGTERM_STATE.commit_started_at = None
            if (
                primary_exc is None
                and _SIGTERM_STATE._critical_depth == 0
                and _SIGTERM_STATE.sigterm_received
            ):
                raise TerminationRequested("SIGTERM deferred during commit; exiting after commit.")


@contextmanager
def shield_sigterm(*, raise_on_exit: bool = True) -> Generator[None]:
    """Shield a short atomic rename/bookkeeping or rollback window from interrupting SIGTERM."""
    if not _SIGTERM_STATE.installed:
        yield
        return
    _SIGTERM_STATE._critical_depth += 1
    primary_exc: BaseException | None = None
    try:
        yield
    except BaseException as exc:
        primary_exc = exc
        raise
    finally:
        _SIGTERM_STATE._critical_depth = max(0, _SIGTERM_STATE._critical_depth - 1)
        if (
            raise_on_exit
            and primary_exc is None
            and _SIGTERM_STATE._critical_depth == 0
            and _SIGTERM_STATE.sigterm_received
            and _SIGTERM_STATE._sigterm_due_outside_critical()
        ):
            raise TerminationRequested("SIGTERM deferred during critical section; exiting cleanly.")


def sigterm_received() -> bool:
    """Whether SIGTERM has been received under the active guard."""
    return _SIGTERM_STATE.installed and _SIGTERM_STATE.sigterm_received


__all__ = [
    "COMMIT_DEFER_SECONDS",
    "LEASE_RESOURCE_NAME",
    "RETIRE_SIGTERM_GRACE_SECONDS",
    "TerminationRequested",
    "acquire_curation_writer_lease",
    "curation_lease_path",
    "defer_sigterm_during_commit",
    "shield_sigterm",
    "sigterm_guard",
    "sigterm_received",
]
