"""External AR-state-root POSIX flock paired with an in-process mutex for settings writes.

User settings directories may be closed (mode ``0o555``), so the write lock lives outside
the configuration folder under ``<AR_STATE_HOME>/locks/`` and is acquired before any
``lstat`` or ``etag`` read and held through directory permission restoration.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import stat
import threading
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from agents_remember.application.settings.errors import SettingsServiceError

_IN_PROCESS_LOCKS: dict[Path, threading.Lock] = {}
_LOCK_REGISTRY_GUARD = threading.Lock()


def ar_state_home() -> Path:
    """Resolve ``<AR_STATE_HOME>`` honoring ``XDG_STATE_HOME`` (must be absolute)."""
    configured = os.environ.get("XDG_STATE_HOME", "").strip()
    if configured:
        state_base = Path(configured)
        if not state_base.is_absolute():
            raise SettingsServiceError(
                500,
                "invalid-state-home",
                f"XDG_STATE_HOME must be an absolute directory path: {configured!r}",
            )
    else:
        state_base = Path.home() / ".local" / "state"
    return state_base / "agents-remember"


def settings_lock_path(target_path: Path) -> Path:
    """Return ``<AR_STATE_HOME>/locks/settings-<sha256(resolved_path)[:16]>.lock``."""
    resolved = Path(os.path.realpath(target_path))
    digest = hashlib.sha256(resolved.as_posix().encode("utf-8")).hexdigest()[:16]
    return ar_state_home() / "locks" / f"settings-{digest}.lock"


def _thread_lock_for(lock_path: Path) -> threading.Lock:
    with _LOCK_REGISTRY_GUARD:
        lock = _IN_PROCESS_LOCKS.get(lock_path)
        if lock is None:
            lock = threading.Lock()
            _IN_PROCESS_LOCKS[lock_path] = lock
        return lock


def _open_lock_fd(lock_path: Path) -> int:
    lock_dir = lock_path.parent
    try:
        lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(lock_path, flags, 0o600)
    except OSError as error:
        raise SettingsServiceError(
            500,
            "settings-lock-unavailable",
            f"cannot open settings write lock {lock_path}: {error}",
        ) from error
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SettingsServiceError(
                500,
                "settings-lock-invalid",
                f"settings write lock {lock_path} is not a regular file",
            )
        if st.st_uid != os.geteuid():
            raise SettingsServiceError(
                403,
                "settings-lock-not-owned",
                f"settings write lock {lock_path} is not owned by the current user",
            )
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def settings_write_lock(target_path: Path) -> Generator[Path]:
    """Serialize writes to ``target_path`` via in-process mutex then external POSIX ``flock``."""
    lock_path = settings_lock_path(target_path)
    mutex = _thread_lock_for(lock_path)
    mutex.acquire()
    fd: int | None = None
    try:
        fd = _open_lock_fd(lock_path)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield lock_path
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        if fd is not None:
            os.close(fd)
        mutex.release()
