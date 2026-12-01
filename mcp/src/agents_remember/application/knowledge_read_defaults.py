"""The defaults one ``knowledge_read`` request earns before any view runs.

Two decisions belong to the request rather than to any view, so the mounted
tool and every direct Python caller share them here:

1. **The memory root is a selection a caller may name three ways.** The root
   directory itself wins unchanged when supplied; otherwise a leaf contract's
   ``memory_worktree`` or a configured ``repo_id``'s memory root names it. The
   payload resolves it once, before the refusal checks and the checkout epoch,
   so no view ever reaches ``Path(None)`` and a read with no selection refuses
   as the caller's own ``invalid-input`` instead of reading whatever tree the
   process happens to stand in. A workspace inside a leaf enclosure refuses a
   bare ``repo_id``: the official configured tree is not the leaf's uncommitted
   memory, and silently reading it would answer from the wrong bytes.
2. **``compact`` defaults per view.** ``impact`` and ``dependent`` are scanning
   views, so they answer compact when the caller passes no explicit value;
   every other view keeps the full shape. An explicit ``compact`` always wins,
   which is what lets a caller ask for full moved-link or family rows.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from importlib import import_module
from pathlib import Path
from typing import Any, Final

from agents_remember.kernel.primitives.runtime_config import RepositoryScope

#: The views that answer compact when the caller names no explicit value.
COMPACT_BY_DEFAULT: Final = frozenset({"impact", "dependent"})

_ENCLOSURE_MANIFEST_PARTS: Final = (".lifecycle", "enclosure-manifest.json")


def effective_compact(view: str, compact: bool | None) -> bool:
    """Whether one view answers in its compact shape.

    An explicit value is the caller's decision; an omitted one is the view's:
    compact for the scanning views, full for everything else.
    """

    if compact is not None:
        return compact
    return view in COMPACT_BY_DEFAULT


def named(value: str | None) -> str | None:
    """One supplied string, or ``None`` when it is omitted or blank."""
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def resolve_memory_root(
    request: Any,
    *,
    workspace_root: str | None = None,
    repositories: Mapping[str, RepositoryScope] | None = None,
) -> tuple[Any, tuple[str, str] | None]:
    """The request naming its resolved memory root, or the refusal that stops it.

    Precedence when the request names no root: ``contractPath`` (a leaf's own
    memory worktree), then ``repo_id`` (a configured memory root, refused
    inside a leaf enclosure), then the caller's ``invalid-input`` refusal.
    A supplied ``memoryRoot`` always wins unchanged.
    """

    if named(request.memory_root) is not None:
        return request, None
    contract_path = named(request.contract_path)
    if contract_path is not None:
        return _from_contract(request, contract_path)
    repo_id = named(request.repo_id)
    if repo_id is not None:
        return _from_repository(
            request,
            repo_id,
            workspace_root=workspace_root,
            repositories=repositories,
        )
    return request, (
        "invalid-input",
        "knowledge_read names no memory selection: pass `memoryRoot`, or `contractPath` for a "
        "leaf, or `repo_id` for a configured repository",
    )


def names_worktree_relative_locations(
    memory_root: str,
    repositories: Mapping[str, RepositoryScope] | None,
) -> bool:
    """Whether one read names worktree-relative locations (MIK-R109 rule 2).

    A caller reading its own memory worktree joins the answered absolute
    ``memoryRoot`` with relative row files, so large answers stay within
    their bound on any root length. A caller with no memory worktree names
    the server's configured memory checkout itself and keeps absolute
    files with the commit beside the answer.
    """

    try:
        root = Path(memory_root).resolve()
    except OSError:
        return False
    if not repositories:
        # No configured checkout to compare against: keep the absolute
        # no-worktree form rather than guessing a worktree.
        return False
    try:
        configured = set()
        for scope in repositories.values():
            configured_root = scope.memory_root
            if configured_root is None:
                continue
            configured.add(Path(configured_root).resolve())
    except OSError:
        return True
    return root not in configured


def _from_contract(request: Any, contract_path: str) -> tuple[Any, tuple[str, str] | None]:
    """Resolve the memory root a leaf contract names, or refuse naming the path and cause."""

    try:
        contract = import_module("agents_remember.worktrees.worktree_contract").load_contract(
            Path(contract_path)
        )
    except (ValueError, OSError) as error:
        return request, (
            "selected_input_unavailable",
            f"contractPath {contract_path} cannot be loaded as a worktree contract: {error}; "
            "pass `memoryRoot` explicitly or correct the contract path",
        )
    memory_worktree = getattr(contract, "memory_worktree", None)
    if memory_worktree is None:
        return request, (
            "selected_input_unavailable",
            f"contractPath {contract_path} names no memory_worktree; pass `memoryRoot` "
            "explicitly or correct the contract",
        )
    return replace(request, memory_root=str(memory_worktree)), None


def _from_repository(
    request: Any,
    repo_id: str,
    *,
    workspace_root: str | None,
    repositories: Mapping[str, RepositoryScope] | None,
) -> tuple[Any, tuple[str, str] | None]:
    """Resolve the memory root a configured repository id names, or refuse naming the id."""

    if _inside_leaf_enclosure(workspace_root):
        return request, (
            "selected_input_unavailable",
            f"repo_id {repo_id!r} resolves the configured official memory tree, but this "
            "workspace sits in a leaf enclosure; a leaf seat must pass `contractPath` or "
            "`memoryRoot` explicitly so the leaf's own uncommitted memory is read",
        )
    scope = None if repositories is None else repositories.get(repo_id)
    root = None if scope is None else scope.memory_root
    if root is None:
        return request, (
            "selected_input_unavailable",
            f"repo_id {repo_id!r} is not a configured repository with a memory root; pass "
            "`memoryRoot` or `contractPath`",
        )
    return replace(request, memory_root=str(root)), None


def _inside_leaf_enclosure(workspace_root: str | None) -> bool:
    """Whether ``workspace_root`` sits in a leaf enclosure (its own directory or its parent)."""

    if named(workspace_root) is None:
        return False
    try:
        root = Path(str(workspace_root)).resolve()
    except OSError:
        return False
    for candidate in (root, root.parent):
        if candidate.joinpath(*_ENCLOSURE_MANIFEST_PARTS).is_file():
            return True
    return False


__all__ = [
    "COMPACT_BY_DEFAULT",
    "effective_compact",
    "named",
    "names_worktree_relative_locations",
    "resolve_memory_root",
]
