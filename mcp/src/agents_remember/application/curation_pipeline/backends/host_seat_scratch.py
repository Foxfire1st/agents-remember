"""The empty per-run folder a curated seat runs in, and the file a long prompt travels in.

A seat's working folder is created empty under the system temporary directory, never inside a
code or memory worktree: a harness that runs ``ls`` there sees nothing of the repository. The
folder is removed when the backend closes, so a run leaves nothing behind. A prompt longer than
the host's message bound is written to one file in that folder, and the seat is told to read it.
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Iterable
from pathlib import Path

from agents_remember.errors import CurationBackendError

SCRATCH_PREFIX = "ar-curation-pipeline-"
_PROMPT_NAME = "prompt-{call_id}.txt"


def create_scratch_root(
    *, parent: Path | None = None, forbidden_roots: Iterable[Path] = ()
) -> Path:
    """Create one empty folder outside every forbidden root and return its resolved path.

    The confinement is checked before anything is written: a parent inside a code or memory
    worktree is refused as it stands, and both sides of the comparison are resolved.
    """
    base = Path(parent) if parent is not None else Path(tempfile.gettempdir())
    resolved = base.resolve()
    for forbidden in forbidden_roots:
        root = Path(forbidden).resolve()
        if _within(resolved, root):
            raise CurationBackendError(
                f"the curated seat's scratch folder {resolved} is inside {root}; a seat runs in "
                f"an empty folder outside every code and memory worktree"
            )
    resolved.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=SCRATCH_PREFIX, dir=resolved))


def write_prompt_file(scratch: Path, call_id: str, prompt: str) -> Path:
    """Write the whole prompt to one file in the scratch folder; return its path."""
    path = scratch / _PROMPT_NAME.format(call_id=_safe_call_id(call_id))
    path.write_text(prompt, encoding="utf-8")
    return path


def remove_scratch(scratch: Path) -> None:
    """Remove the folder and everything a run wrote in it; a missing folder is already clean."""
    shutil.rmtree(scratch, ignore_errors=True)


def _safe_call_id(call_id: str) -> str:
    """A call id made safe for one file name: anything but letters, digits, ``-`` and ``_``."""
    safe = "".join(
        character if character.isalnum() or character in "-_" else "-" for character in call_id
    )
    return safe[:80] or "call"


def _within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents
