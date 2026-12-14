"""Sync-time RLZ-*/PRF-* entry currentness evaluation over finalized sync pairs (L92-R4)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from agents_remember.application.knowledge_currentness.observe import (
    CodeTree,
    open_code_tree,
)
from agents_remember.application.knowledge_gate.predicates import GateContext, GitReadFailed
from agents_remember.application.knowledge_worklist.knowledge import (
    KnowledgeSide,
    KnowledgeSideUnreadable,
)
from agents_remember.kernel.git_command import (
    GIT_METADATA_TIMEOUT_SECONDS,
    GitRunnerOptions,
    run_git_bytes,
)
from agents_remember.memory.knowledge_index import MemoryTreeError, git_tree_snapshot
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH, ONBOARDING_ROOT
from agents_remember.worktrees.services import (
    SyncStaleEntriesResult,
    SyncStaleEntryItem,
    SyncStaleEntryRequest,
)

__all__ = ["evaluate_sync_stale_entries"]


def _git_text(repository: Path, *args: str) -> str | None:
    result = run_git_bytes(
        repository, list(args), GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS)
    )
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", errors="surrogateescape")


def _diff_paths(repository: Path, base: str, head: str) -> set[str] | None:
    if not base or base == head:
        return set()
    raw = _git_text(
        repository, "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", base, head, "--"
    )
    if raw is None:
        return None
    return {item for item in raw.split("\0") if item}


def _sidecar_source_path(memory_path: str) -> str | None:
    """Map ``onboarding/<source_path>.json`` (excluding route overviews) back to ``source_path``."""

    prefix = f"{ONBOARDING_ROOT}/"
    if not memory_path.startswith(prefix) or not memory_path.endswith(".json"):
        return None
    rel = memory_path[len(prefix) : -len(".json")]
    if not rel or rel == "overview" or rel.endswith("/overview"):
        return None
    return rel


def _candidate_paths(request: SyncStaleEntryRequest) -> tuple[list[str] | None, str | None]:
    paths: set[str] = {p for p in request.extra_paths if p}
    for base in request.code_bases:
        changed = _diff_paths(request.code_repository, base, request.code_commit)
        if changed is None:
            return None, f"code diff from {base} to {request.code_commit} could not be listed"
        paths.update(changed)
    for base in request.memory_bases:
        changed = _diff_paths(request.memory_repository, base, request.memory_commit)
        if changed is None:
            return None, f"memory diff from {base} to {request.memory_commit} could not be listed"
        for mem_path in changed:
            source_path = _sidecar_source_path(mem_path)
            if source_path is not None:
                paths.add(source_path)
    return sorted(paths), None


def _unreadable(reason: str) -> SyncStaleEntriesResult:
    return SyncStaleEntriesResult(evaluated=False, unreadable_reason=reason)


def _open_sync_sides(
    request: SyncStaleEntryRequest, snapshot: object
) -> tuple[KnowledgeSide, object] | SyncStaleEntriesResult:
    code_tree = _git_text(
        request.code_repository,
        "rev-parse",
        "--verify",
        "--quiet",
        f"{request.code_commit}^{{tree}}",
    )
    if code_tree is None or not code_tree.strip():
        return _unreadable(f"code tree at {request.code_commit} cannot be resolved")
    try:
        side = KnowledgeSide.from_snapshot("K_C", snapshot)  # type: ignore[arg-type]
    except (KnowledgeSideUnreadable, ValueError) as error:
        return _unreadable(f"knowledge side unreadable ({type(error).__name__}: {error})")
    opened = open_code_tree(CodeTree(request.code_repository, code_tree.strip()))
    if opened.problem is not None:
        return _unreadable(f"code tree unreadable ({opened.problem})")
    return side, opened


def _collect_stale_items(
    paths: list[str], side: KnowledgeSide, opened: object
) -> SyncStaleEntriesResult:
    context = GateContext(owner=None, history=None, candidate=side, code=opened)  # type: ignore[arg-type]
    items: list[SyncStaleEntryItem] = []
    try:
        for path in paths:
            for entry_id in side.entries_by_path.get(path, ()):
                observed = context.entry_state(entry_id)
                if observed is None or observed.state == "current":
                    continue
                items.append(
                    SyncStaleEntryItem(
                        entry_id=entry_id,
                        invariant=observed.invariant,
                        path=path,
                        state=observed.state,
                        reason=observed.reason or "",
                    )
                )
    except (GitReadFailed, subprocess.SubprocessError) as error:
        return _unreadable(f"git read failed during sync entry observation ({error})")
    return SyncStaleEntriesResult(evaluated=True, entries=tuple(items))


def evaluate_sync_stale_entries(request: SyncStaleEntryRequest) -> SyncStaleEntriesResult:
    """Evaluate RLZ-*/PRF-* currentness on paths touched by code or memory sidecars during sync.

    Returns ``evaluated=False`` with ``unreadable_reason`` when trees, diffs, or knowledge files
    cannot be read, distinguishing an unreadable evaluation from genuine zero debt.
    """

    try:
        snapshot = git_tree_snapshot(request.memory_repository, request.memory_commit)
    except (MemoryTreeError, OSError, ValueError, subprocess.SubprocessError) as error:
        return _unreadable(f"memory snapshot unreadable ({type(error).__name__}: {error})")
    if LAYOUT_MARKER_PATH not in snapshot.files:
        return SyncStaleEntriesResult(evaluated=True, entries=())
    paths, path_error = _candidate_paths(request)
    if path_error is not None or paths is None:
        return _unreadable(path_error or "sync diff paths unreadable")
    if not paths:
        return SyncStaleEntriesResult(evaluated=True, entries=())
    sides = _open_sync_sides(request, snapshot)
    if isinstance(sides, SyncStaleEntriesResult):
        return sides
    side, opened = sides
    return _collect_stale_items(paths, side, opened)
