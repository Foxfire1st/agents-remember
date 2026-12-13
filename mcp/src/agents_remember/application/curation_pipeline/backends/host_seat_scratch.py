"""The single reusable per-user folder curated seats run in, and per-seat prompt handoff files.

All curated seats share one fixed owner-checked folder under the user's state directory
(``<XDG_STATE_HOME>/agents-remember/ar-curation-pipeline`` or
``~/.local/state/agents-remember/ar-curation-pipeline``), outside every code and memory worktree.
Reusing one stable folder avoids per-seat workspace sprawl in the host. Prompts longer than the
host's message bound are written to uniquely named, exclusively created ``0o600`` files owned by
the creating seat and unlinked when that seat retires; a startup sweep clears orphaned prompt files
older than 24 hours left behind by crashed processes.
"""

from __future__ import annotations

import logging
import os
import stat
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Final

from agents_remember.errors import CurationBackendError

_LOGGER = logging.getLogger(__name__)
SCRATCH_FOLDER_NAME: Final[str] = "ar-curation-pipeline"
STALE_PROMPT_MAX_AGE_SECONDS: Final[float] = 24 * 60 * 60
_PROMPT_PREFIX: Final[str] = "prompt-"
_PROMPT_SUFFIX: Final[str] = ".txt"


def ensure_scratch_root(
    *,
    parent: Path | None = None,
    forbidden_roots: Iterable[Path] = (),
    now: Callable[[], float] | None = None,
) -> Path:
    """Ensure the single owner-checked seat folder exists outside every forbidden root.

    Confinement and POSIX ownership/mode checks run before any ``mkdir`` and again afterward:
    symlinks, non-directories, foreign owners, and group/world-accessible modes are refused without
    altering existing permissions.
    """
    base = Path(parent) if parent is not None else _default_scratch_parent()
    resolved_base = base.resolve()
    forbidden = tuple(Path(item).resolve() for item in forbidden_roots)
    candidate = resolved_base / SCRATCH_FOLDER_NAME
    _check_not_forbidden(resolved_base, forbidden)
    _check_not_forbidden(candidate, forbidden)

    existing = _lstat_if_present(candidate)
    if existing is not None:
        _verify_owned_private_dir(candidate, existing)
    else:
        resolved_base.mkdir(parents=True, exist_ok=True)
        try:
            os.mkdir(candidate, 0o700)
        except FileExistsError:
            pass
        except OSError as error:
            raise CurationBackendError(
                f"the curated seat's scratch folder {candidate} could not be created: {error}"
            ) from error

    verified = _lstat_required(candidate)
    _verify_owned_private_dir(candidate, verified)
    resolved_target = candidate.resolve()
    _check_not_forbidden(resolved_target, forbidden)
    _sweep_stale_prompt_files(resolved_target, now=now)
    return resolved_target


def write_prompt_file(scratch: Path, seat_token: str, call_id: str, prompt: str) -> Path:
    """Exclusively create one ``0o600`` prompt file for ``seat_token`` and ``call_id``."""
    safe_token = _safe_segment(seat_token, fallback="seat", max_len=40)
    safe_call = _safe_segment(call_id, fallback="call", max_len=80)
    path = scratch / f"{_PROMPT_PREFIX}{safe_token}-{safe_call}{_PROMPT_SUFFIX}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as error:
        raise CurationBackendError(
            f"the curated seat's prompt file {path} could not be created exclusively: {error}"
        ) from error
    try:
        handle = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise
    with handle:
        handle.write(prompt)
    return path


def remove_prompt_files(paths: Iterable[Path]) -> None:
    """Unlink only the tracked prompt files created by one retiring seat."""
    for path in paths:
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        except OSError as error:
            _LOGGER.warning("failed to remove seat prompt file %s: %s", path, error)


def _default_scratch_parent() -> Path:
    raw = os.environ.get("XDG_STATE_HOME", "").strip()
    if raw:
        state_home = Path(raw).expanduser()
        if not state_home.is_absolute():
            raise CurationBackendError(f"XDG_STATE_HOME must be an absolute path: {state_home}")
    else:
        state_home = Path.home() / ".local" / "state"
    return state_home / "agents-remember"


def _lstat_if_present(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise CurationBackendError(
            f"the curated seat's scratch folder {path} could not be inspected: {error}"
        ) from error


def _lstat_required(path: Path) -> os.stat_result:
    try:
        return os.lstat(path)
    except OSError as error:
        raise CurationBackendError(
            f"the curated seat's scratch folder {path} could not be verified: {error}"
        ) from error


def _verify_owned_private_dir(path: Path, st: os.stat_result) -> None:
    if stat.S_ISLNK(st.st_mode):
        raise CurationBackendError(
            f"the curated seat's scratch folder {path} is a symlink; refusing to reuse it"
        )
    if not stat.S_ISDIR(st.st_mode):
        raise CurationBackendError(
            f"the curated seat's scratch folder {path} is not a directory; refusing to reuse it"
        )
    uid = os.getuid()
    if st.st_uid != uid:
        raise CurationBackendError(
            f"the curated seat's scratch folder {path} is owned by uid {st.st_uid}, "
            f"expected uid {uid}; refusing to reuse it"
        )
    mode = stat.S_IMODE(st.st_mode)
    if (mode & 0o077) != 0:
        raise CurationBackendError(
            f"the curated seat's scratch folder {path} has loose permissions {oct(mode)}; "
            f"refusing to reuse or chmod it (requires 0o700)"
        )


def _check_not_forbidden(path: Path, forbidden_roots: tuple[Path, ...]) -> None:
    for root in forbidden_roots:
        if _within(path, root):
            raise CurationBackendError(
                f"the curated seat's scratch folder {path} is inside {root}; a seat runs "
                f"outside every code and memory worktree"
            )


def _sweep_stale_prompt_files(
    scratch: Path,
    *,
    max_age_seconds: float = STALE_PROMPT_MAX_AGE_SECONDS,
    now: Callable[[], float] | None = None,
) -> None:
    current = time.time() if now is None else now()
    for entry in scratch.iterdir():
        if not (entry.name.startswith(_PROMPT_PREFIX) and entry.name.endswith(_PROMPT_SUFFIX)):
            continue
        try:
            st = os.lstat(entry)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if (current - st.st_mtime) <= max_age_seconds:
            continue
        try:
            entry.unlink()
        except FileNotFoundError:
            continue
        except OSError as error:
            _LOGGER.warning("failed to sweep stale seat prompt file %s: %s", entry, error)


def _safe_segment(value: str, *, fallback: str, max_len: int) -> str:
    """Keep only letters, digits, ``-`` and ``_`` for one filename segment."""
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in value)
    return safe[:max_len] or fallback


def _within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents
