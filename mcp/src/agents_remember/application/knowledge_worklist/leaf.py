"""A leaf's worklist: its four sides, its run, and the persisted ``knowledge-worklist/v1`` file.

**Sides (MIK-R07 rule 0).**

* **B** -- the contract's recorded code base commit.
* **K_B** -- the tree of the contract's recorded memory base commit, an ancestor of the judged
  memory commit or the live memory worktree's HEAD. When K_B is unconverted and K_C is converted,
  K_B is its conversion at its own readable ``Code-Commit`` trailer or at B.
* **C** -- the code worktree captured as a tree, uncommitted changes included, through the shipped
  private-index capture.
* **K_C** -- the memory worktree captured the same way (the index's directory capture).

The worklist records the pairing it used. A side that cannot be established makes the run
``incomplete`` and names the missing input.

**Applicability.** The worklist exists where K_B or K_C holds the layout marker (MIK-R09 rule 6). A
leaf whose two memory sides are both unconverted gets no worklist and keeps its existing gate.
A marker probe Git cannot answer (a failed
or timed-out call, a line or tree it cannot read) is never taken for unconverted memory: the
worklist is ``incomplete``, naming ``layout marker`` (L09 review R1, finding 9).

**Persistence (rule 7).** The document is written to ``knowledge-worklist.json`` in the leaf's
enclosure directory under the task root -- the leaf's durable task-artifact location, beside its
series contract -- and never into the memory repository. Each run replaces it, so the file is the
latest worklist; :func:`read_leaf_worklist` is what ``knowledge_integrity_check`` returns.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Final

from agents_remember.application.knowledge_worklist.base_cache import (
    converted_base_files,
    default_base_cache_directory,
)
from agents_remember.application.knowledge_worklist.code import CodeReadError, CodeTrees
from agents_remember.application.knowledge_worklist.compute import (
    Incomplete,
    WorklistInputs,
    compute_worklist,
    git_failure,
    incomplete_worklist,
)
from agents_remember.application.knowledge_worklist.consolidation import Listing, listing_from
from agents_remember.application.knowledge_worklist.knowledge import (
    KnowledgeSide,
    KnowledgeSideUnreadable,
)
from agents_remember.application.knowledge_worklist.leaf_completion import (
    LeafWorklistRecompute,
    leaf_onboarding_trace_sides,
    recompute_leaf_worklist,
    worklist_over,
)
from agents_remember.application.knowledge_worklist.leaf_inputs import (
    CapturedBase,
    ExplicitSides,
)
from agents_remember.application.knowledge_worklist.onboarding_trace import (
    TraceSideRequest,
)
from agents_remember.application.knowledge_worklist.planned_effects import (
    Declaration,
    declarations_from,
)
from agents_remember.application.knowledge_worklist.recorded_base import (
    RecordedMemoryBaseError,
    recorded_memory_base,
)
from agents_remember.application.knowledge_worklist.unexplained import (
    CoverageUnreadable,
    RouteCoverage,
    route_coverage,
)
from agents_remember.kernel.atomic_write import atomic_write_text
from agents_remember.kernel.git_command import (
    GIT_METADATA_TIMEOUT_SECONDS,
    GitRunnerOptions,
    read_git_blobs_bytes,
    read_git_tree_bytes,
    run_git,
)
from agents_remember.kernel.recorded_reads import observed_text
from agents_remember.memory.conversion.base import pinned_version
from agents_remember.memory.knowledge_index import (
    MemoryTreeError,
    MemoryTreeSnapshot,
    directory_snapshot,
    git_tree_snapshot,
)
from agents_remember.memory_quality.knowledge_validator.trees import (
    KnowledgeTree,
    knowledge_tree_from_git,
)
from agents_remember.models.knowledge_files.documents import KNOWLEDGE_ROOT, LAYOUT_MARKER_PATH
from agents_remember.tasks.leaf_decisions import LeafDocumentUnresolved, strict_leaf_doc
from agents_remember.worktrees.integration.sync_debt.stale_entries import (
    stale_entry_paths_for_leaf,
)
from agents_remember.worktrees.knowledge_validation import LayoutProbeError, has_layout_marker
from agents_remember.worktrees.modules.git import worktree_candidate_tree
from agents_remember.worktrees.services import CandidateTrees
from agents_remember.worktrees.worktree_contract import WorktreeContract

__all__ = [
    "WORKLIST_FILE_NAME",
    "CandidateTrees",
    "CapturedBase",
    "ExplicitSides",
    "LeafWorklistRecompute",
    "leaf_consolidation_list",
    "leaf_expected_effects",
    "leaf_gate_applies",
    "leaf_maintenance_scope",
    "leaf_onboarding_trace_sides",
    "leaf_worklist",
    "persist_worklist",
    "read_leaf_worklist",
    "recompute_leaf_worklist",
    "worklist_for_sides",
    "worklist_path",
]

WORKLIST_FILE_NAME: Final = "knowledge-worklist.json"

_captured_candidate_side: ContextVar[list[KnowledgeSide] | None] = ContextVar(
    "leaf_worklist_captured_candidate_side", default=None
)


@contextmanager
def capture_candidate_side() -> Iterator[list[KnowledgeSide]]:
    """Strictly per-call scope capturing the parsed ``K_C`` side produced by ``leaf_worklist``."""

    holder: list[KnowledgeSide] = []
    token = _captured_candidate_side.set(holder)
    try:
        yield holder
    finally:
        _captured_candidate_side.reset(token)


class _Unreadable(Exception):
    def __init__(self, name: str, detail: str) -> None:
        super().__init__(detail)
        self.missing = Incomplete(name, detail)


def worklist_path(contract: WorktreeContract) -> Path | None:
    """Where a leaf's latest worklist lives: beside its series contract, in its enclosure."""

    if contract.kind != "leaf":
        return None
    return contract.contract_path.parent / WORKLIST_FILE_NAME


def persist_worklist(path: Path, document: dict[str, Any]) -> None:
    text = json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    try:
        if path.read_text(encoding="utf-8", newline="") == text:
            return
    except (OSError, UnicodeError):
        pass
    atomic_write_text(path, text)


def read_leaf_worklist(contract_path: Path) -> dict[str, Any] | None:
    """The latest persisted worklist beside the contract at ``contract_path``, or ``None``."""

    path = contract_path.parent / WORKLIST_FILE_NAME
    try:
        loaded = json.loads(observed_text(path))
    except FileNotFoundError:
        return None
    return loaded if isinstance(loaded, dict) else None


def leaf_maintenance_scope(contract: WorktreeContract) -> bool:
    """Whether the leaf's task document sets ``knowledgeMaintenanceScope: true``.

    The document is read through the strict lookup (:func:`strict_leaf_doc`), like the declared
    effects: a document that exists but cannot be read raises :class:`LeafDocumentUnresolved`, which
    the run reports as ``incomplete`` -- never as the default scope (MIK-R09, fail closed).
    """

    found = strict_leaf_doc(contract.task_root, contract.leaf_id or contract.task_name)
    return bool(found is not None and found[1].knowledgeMaintenanceScope)


def leaf_expected_effects(contract: WorktreeContract) -> tuple[Declaration, ...] | None:
    """The leaf task document's ``expectedKnowledgeEffects`` (MIK-R11), or ``None`` if none.

    The document is found through the strict lookup (:func:`strict_leaf_doc`): a document that
    exists but cannot be read, or two claiming the leaf, raise :class:`LeafDocumentUnresolved`,
    which the run reports as ``incomplete`` -- never as an absent declaration (fail closed).
    """

    found = strict_leaf_doc(contract.task_root, contract.leaf_id or contract.task_name)
    return None if found is None else declarations_from(found[1].expectedKnowledgeEffects)


def leaf_consolidation_list(contract: WorktreeContract) -> Listing | None:
    """The leaf task document's ``consolidationList``, read like its declared effects (fail
    closed: an unreadable document raises :class:`LeafDocumentUnresolved`)."""

    found = strict_leaf_doc(contract.task_root, contract.leaf_id or contract.task_name)
    return None if found is None else listing_from(found[1].consolidationList)


def _git(repository: Path, *args: str) -> str | None:
    result = run_git(repository, list(args), GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS))
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


def _tree(repository: Path, revision: str, name: str) -> str:
    tree = _git(repository, "rev-parse", "--verify", "--quiet", f"{revision}^{{tree}}")
    if tree is None:
        raise _Unreadable(name, f"{revision!r} names no tree in {repository}")
    return tree


def _commit(repository: Path, revision: str, name: str) -> str:
    commit = _git(repository, "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}")
    if commit is None:
        raise _Unreadable(name, f"{revision!r} names no commit in {repository}")
    return commit


def _captured_code(worktree: Path) -> str:
    try:
        with TemporaryDirectory(prefix="ar-knowledge-worklist-") as scratch:
            return worktree_candidate_tree(worktree, Path(scratch) / "index")
    except (RuntimeError, OSError) as error:
        raise _Unreadable(
            "C", f"the code worktree {worktree} cannot be captured: {error}"
        ) from error


def _memory_snapshot(repository: Path, where: str | Path, name: str) -> MemoryTreeSnapshot:
    try:
        if isinstance(where, Path):
            return directory_snapshot(where)
        return git_tree_snapshot(repository, where)
    except (MemoryTreeError, OSError, ValueError) as error:
        raise _Unreadable(name, f"the memory tree {where} cannot be read: {error}") from error


@dataclass(frozen=True)
class _Resolved:
    code: CodeTrees
    base: KnowledgeSide
    candidate: KnowledgeSide
    pairing: dict[str, Any]
    coverage: RouteCoverage
    converted_base: bool = False


_CENSUS_PREFIX: Final = f"{KNOWLEDGE_ROOT}/census/"


def _git_coverage(repository: Path, tree: str) -> RouteCoverage:
    """MIK-R10's route coverage over K_B's Git tree: its onboarding routes and its censuses."""

    paths: dict[str, str] = {}
    for row in read_git_tree_bytes(repository, tree).split(b"\0"):
        if not row:
            continue
        meta, _, raw_path = row.partition(b"\t")
        _mode, kind, object_id = meta.decode("ascii").split(" ")
        if kind == "blob":
            paths[raw_path.decode("utf-8", "surrogateescape")] = object_id
    census = {path: blob for path, blob in paths.items() if path.startswith(_CENSUS_PREFIX)}
    contents = read_git_blobs_bytes(repository, census.values())
    return route_coverage(paths, {path: contents[blob] for path, blob in census.items()})


def _files_coverage(files: dict[str, bytes]) -> RouteCoverage:
    census = {path: data for path, data in files.items() if path.startswith(_CENSUS_PREFIX)}
    return route_coverage(files, census)


def _sides(
    sides: ExplicitSides, memory_base_commit: str, candidate_snapshot: MemoryTreeSnapshot
) -> _Resolved | None:
    base_commit = _commit(sides.code_repository, sides.base, "B")
    base_tree = _tree(sides.code_repository, base_commit, "B")
    if sides.code_candidate is not None:
        candidate_tree = _tree(sides.code_repository, sides.code_candidate, "C")
    elif sides.code_worktree is not None:
        candidate_tree = _captured_code(sides.code_worktree)
    else:
        raise _Unreadable("C", "no code candidate was named")
    base_snapshot = _memory_snapshot(sides.memory_repository, memory_base_commit, "K_B")
    candidate_tree_files = KnowledgeTree(label="K_C", files=candidate_snapshot.files)
    base_files = KnowledgeTree(label="K_B", files=base_snapshot.files)
    if not base_files.converted and not candidate_tree_files.converted:
        return None
    converted_base = not base_files.converted
    try:
        if converted_base:
            if sides.held_base_tree is None:
                base, coverage = _converted_base_side(
                    sides, memory_base_commit, base_commit, candidate_tree_files, base_snapshot.key
                )
            else:
                label = f"converted:{base_snapshot.key}"
                held = knowledge_tree_from_git(
                    sides.memory_repository, sides.held_base_tree, label=label
                )
                base = KnowledgeSide.from_tree("K_B", label, held)
                coverage = _files_coverage(dict(held.files))
        else:
            base = KnowledgeSide.from_snapshot("K_B", base_snapshot)
            coverage = _git_coverage(sides.memory_repository, base_snapshot.key)
        candidate = KnowledgeSide.from_snapshot("K_C", candidate_snapshot)
    except KnowledgeSideUnreadable as error:
        raise _Unreadable(error.label, str(error)) from error
    except CoverageUnreadable as error:
        raise _Unreadable("K_B", str(error)) from error
    except (ValueError, OSError) as error:
        raise _Unreadable("K_B", f"the converted base cannot be produced: {error}") from error
    pairing = {
        "codeRepository": str(sides.code_repository),
        "base": {"commit": base_commit, "tree": base_tree},
        "candidate": {"tree": candidate_tree},
        "memoryRepository": str(sides.memory_repository),
        "memoryBase": {
            "commit": memory_base_commit,
            "tree": base_snapshot.key,
            "convertedBase": converted_base,
            "conversion": pinned_version(candidate_tree_files) if converted_base else None,
        },
        "memoryCandidate": {
            "tree": candidate_snapshot.key,
            "location": candidate_snapshot.location,
        },
    }
    code = CodeTrees.open(sides.code_repository, base_tree, candidate_tree)
    holder = _captured_candidate_side.get()
    if holder is not None:
        holder.append(candidate)
    return _Resolved(code, base, candidate, pairing, coverage, converted_base=converted_base)


def _converted_base_side(
    sides: ExplicitSides,
    memory_base_commit: str,
    base_commit: str,
    candidate: KnowledgeTree,
    base_key: str,
) -> tuple[KnowledgeSide, RouteCoverage]:
    """K_B as its conversion (MIK-R24 rule 7), read from the converted-base cache when present.

    The cached conversion also holds the onboarding Markdown, so the same files give MIK-R10's route
    coverage (a conversion writes no census: every route of a converted base is ``pending``).

    :func:`converted_base_files` chooses the code commit (K_B's own ``Code-Commit`` trailer when the
    code store holds it, B otherwise) and keys the cache on (K_B commit, version, that commit).
    """

    version = pinned_version(candidate)
    if version is None:
        raise ValueError("the candidate is not converted, so there is no version to pin")
    files = converted_base_files(
        sides.memory_repository,
        memory_base_commit,
        code=(sides.code_repository, base_commit),
        version=version,
        cache_directory=sides.cache_directory,
    )
    label = f"converted:{base_key}"
    side = KnowledgeSide.from_tree("K_B", label, KnowledgeTree(label=label, files=files))
    return side, _files_coverage(dict(files))


def _worklist_for_sides_resolved(
    sides: ExplicitSides,
) -> tuple[dict[str, Any] | None, _Resolved | None]:
    """Compute the base worklist and also return the resolved sides for same-call trace reuse."""

    try:
        candidate = _memory_snapshot(sides.memory_repository, sides.memory_candidate, "K_C")
        resolved = _sides(
            sides, _commit(sides.memory_repository, sides.memory_base, "K_B"), candidate
        )
    except _Unreadable as error:
        return incomplete_worklist(error.missing, owner=sides.owner, pairing=None), None
    except CodeReadError as error:
        return incomplete_worklist(
            Incomplete("C", str(error)), owner=sides.owner, pairing=None
        ), None
    except subprocess.SubprocessError as error:
        return incomplete_worklist(git_failure(error), owner=sides.owner, pairing=None), None
    if resolved is None:
        return None, None
    document = compute_worklist(
        WorklistInputs(
            code=resolved.code,
            base=resolved.base,
            candidate=resolved.candidate,
            pairing=resolved.pairing,
            maintenance_scope=sides.maintenance_scope,
            owner=sides.owner,
            expected_effects=sides.expected_effects,
            coverage=resolved.coverage,
            coordination_root=sides.coordination_root,
            consolidation=sides.consolidation,
            extra_stale_paths=sides.extra_stale_paths,
        )
    )
    return document, resolved


def worklist_for_sides(sides: ExplicitSides) -> dict[str, Any] | None:
    """The worklist over explicitly named sides; ``None`` when both memory sides are unconverted."""

    document, _ = _worklist_for_sides_resolved(sides)
    return document


def _leaf_converted(
    contract: WorktreeContract,
    memory_repository: Path,
    candidate: CandidateTrees | None,
    base: CapturedBase | None = None,
) -> bool:
    """The cheap applicability probe: K_C or K_B holds the converted marker."""

    assert contract.memory_worktree is not None
    if candidate is not None:
        in_candidate = _holds_marker(memory_repository, candidate.memory)
    else:
        in_candidate = (contract.memory_worktree / LAYOUT_MARKER_PATH).is_file()
    if in_candidate:
        return True
    if base is not None:
        return _holds_marker(memory_repository, base.read_tree)
    if not contract.memory_base_commit:
        raise RecordedMemoryBaseError("the leaf contract has no recorded memory.base_commit")
    try:
        return _holds_marker(memory_repository, contract.memory_base_commit)
    except LayoutProbeError as error:
        raise RecordedMemoryBaseError(str(error)) from error


def leaf_gate_applies(contract: WorktreeContract, candidate: CandidateTrees) -> bool:
    """Whether a leaf's worklist applies to this exact candidate (the cheap marker probe only)."""

    if contract.kind != "leaf" or contract.memory_worktree is None:
        return False
    memory_repository = contract.memory_repo_path or contract.memory_worktree
    return _leaf_converted(contract, memory_repository, candidate)


def leaf_worklist(
    contract: WorktreeContract,
    *,
    persist: bool = True,
    candidate: CandidateTrees | None = None,
    base: CapturedBase | None = None,
) -> dict[str, Any] | None:
    """Compute (and persist) a leaf's worklist from its contract; ``None`` where it does not apply.

    It does not apply to a non-leaf contract, to a leaf without its own memory worktree, or to a leaf
    whose two memory sides are both unconverted. ``candidate`` names C and K_C as Git trees (the
    gate's exact candidate); without it both worktrees are captured.
    """

    if contract.kind != "leaf" or contract.memory_worktree is None:
        return None
    memory_repository = contract.memory_repo_path or contract.memory_worktree
    try:
        converted = _leaf_converted(contract, memory_repository, candidate, base)
        memory_base = (
            base.memory
            if base is not None
            else recorded_memory_base(
                contract, memory_commit=None if candidate is None else candidate.memory_commit
            )
        )
    except (LayoutProbeError, RecordedMemoryBaseError) as error:
        document: dict[str, Any] | None = incomplete_worklist(
            _missing(error), owner=contract.leaf_id or None, pairing=None
        )
    else:
        if not converted:
            return None  # cheap applicability probe before any capture: nothing is converted
        document = _leaf_document(contract, memory_repository, candidate, memory_base, base)
    path = worklist_path(contract)
    if persist and document is not None and path is not None:
        persist_worklist(path, document)
    return document


def _leaf_document(
    contract: WorktreeContract,
    memory_repository: Path,
    candidate: CandidateTrees | None,
    memory_base: str,
    base: CapturedBase | None = None,
) -> dict[str, Any] | None:
    """The worklist over the contract's sides, once the leaf is known to be converted."""

    owner = contract.leaf_id or None
    try:
        expected_effects = leaf_expected_effects(contract)
        maintenance_scope = leaf_maintenance_scope(contract)
        consolidation = leaf_consolidation_list(contract)
    except LeafDocumentUnresolved as error:
        return incomplete_worklist(
            Incomplete("leaf task document", str(error)), owner=owner, pairing=None
        )
    assert contract.memory_worktree is not None
    effective_code_base = contract.code_base_commit if base is None else base.code
    code_head = (
        _git(contract.code_worktree, "rev-parse", "--verify", "--quiet", "HEAD")
        if contract.code_worktree.exists()
        else None
    )
    memory_head = (
        candidate.memory_commit
        if candidate is not None
        else _git(contract.memory_worktree, "rev-parse", "--verify", "--quiet", "HEAD")
    )
    extra_stale_paths = stale_entry_paths_for_leaf(
        contract,
        code_base=effective_code_base,
        memory_base=memory_base,
        code_head=code_head,
        memory_head=memory_head,
    )
    return worklist_over(
        contract,
        ExplicitSides(
            code_repository=contract.code_repo_path,
            base=effective_code_base,
            memory_repository=memory_repository,
            memory_base=memory_base,
            memory_candidate=contract.memory_worktree if candidate is None else candidate.memory,
            code_candidate=None if candidate is None else candidate.code,
            code_worktree=contract.code_worktree,
            maintenance_scope=maintenance_scope,
            owner=owner,
            cache_directory=default_base_cache_directory(contract.coordination_root),
            expected_effects=expected_effects,
            coordination_root=contract.coordination_root,
            held_base_tree=None if base is None else base.read_tree,
            consolidation=consolidation,
            extra_stale_paths=extra_stale_paths,
        ),
    )


def _missing(error: BaseException) -> Incomplete:
    """The input an unreadable side names, or ``git`` for a Git call that failed or timed out."""

    if isinstance(error, RecordedMemoryBaseError):
        return Incomplete("K_B", str(error))
    if isinstance(error, LayoutProbeError):
        return Incomplete("layout marker", str(error))
    return git_failure(error)


def _trace_request(
    contract: WorktreeContract,
    memory_repository: Path,
    memory_base: str,
    memory_tree: Path | None = None,
) -> TraceSideRequest:
    candidate = memory_tree if memory_tree is not None else contract.memory_worktree
    assert candidate is not None
    return TraceSideRequest(
        owner=contract.leaf_id or contract.task_name,
        memory_repository=memory_repository,
        memory_base=memory_base,
        memory_candidate=Path(candidate),
        code_repository=contract.code_repo_path,
        code_base=contract.code_base_commit,
        cache_directory=default_base_cache_directory(contract.coordination_root),
    )


def _trace_gate_converted(memory_repository: Path, candidate: Path, memory_base: str) -> bool:
    """K_C's directory or the recorded K_B holds the marker."""

    if (candidate / LAYOUT_MARKER_PATH).is_file():
        return True
    return _holds_marker(memory_repository, memory_base)


def _holds_marker(memory_repository: Path, treeish: str) -> bool:
    """Whether ``treeish`` (a commit, tree or ref) holds the layout marker.

    Raises :class:`LayoutProbeError`, naming why, when Git cannot answer: a probe that fails is
    never taken for unconverted memory.
    """

    return has_layout_marker(memory_repository, treeish)
