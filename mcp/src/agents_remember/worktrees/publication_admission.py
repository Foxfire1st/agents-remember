"""Rule 13 and rule 14 landing-publication policy, apart from the chain proof.

MIK-R202@v2 adds a second way for the master line to move: a leaf lands by AR integration and is
then published as a pull request whose merge brings the integrated commit onto the master line. The
closeout proof has to admit that merge without admitting a contributor's merge, a squash, or a merge
that carries content of its own.

This module holds that policy as a predicate over facts the caller has already read, plus the one
reader that turns a merge commit into those facts. It sits beside the chain proof rather than
inside it so the proof keeps its size while the rule stays legible on its own: the proof's merge
admission (``series_merge_admission``) imports these names, and ``series_closeout`` keeps its public
seam.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import ValidationError

from agents_remember.kernel.coordination_context.models import (
    LANDING_WORKFLOW_LOCAL,
    LANDING_WORKFLOW_PULL_REQUEST,
)
from agents_remember.kernel.coordination_context.settings import (
    parse_landing_settings,
    parse_landing_settings_text,
)
from agents_remember.models.lifecycles.operation import LifecycleOperationRecord
from agents_remember.worktrees.integration.lifecycle.lifecycle_enclosure_terminal import (
    terminal_cleanup_contract_authority,
)
from agents_remember.worktrees.integration.lifecycle.lifecycle_operation_location import (
    inspect_lifecycle_operation_locator,
    located_lifecycle_operation_store,
)
from agents_remember.worktrees.integration.lifecycle.lifecycle_operation_location_errors import (
    LifecycleOperationLocationError,
)
from agents_remember.worktrees.modules.git import branch_commit, commit_text_or_none, require_git
from agents_remember.worktrees.queue.closeout_queue import CloseoutQueueError
from agents_remember.worktrees.series_chain import (
    AuthoritySource,
    LandedLeafGeneration,
    select_authority_source,
)

if TYPE_CHECKING:
    from agents_remember.worktrees.worktree_contract import WorktreeContract

__all__ = [
    "LANDING_WORKFLOW_LOCAL",
    "LANDING_WORKFLOW_PULL_REQUEST",
    "CorruptArchiveAuthorityError",
    "PublicationMergeUnreadable",
    "_archived_authority_range",
    "landing_workflow",
    "leaf_authority_range",
    "publication_merge_admitted",
    "publication_merge_is_admitted",
    "publication_ranges",
]


class PublicationMergeUnreadable(RuntimeError):
    """A merge that cannot be read is refused as an input, never admitted or condemned."""


class CorruptArchiveAuthorityError(RuntimeError):
    """An archived generation reached publication admission without verified archive authority."""


_SETTINGS_PATH = "system/settings.json"


def landing_workflow(contract: WorktreeContract) -> str:
    """The landing workflow this series lands under (MIK-R202@v2 rule 13).

    The one value governs the repository's code and memory pair, so it is read once from the pair's
    memory settings. A series whose memory side is unknown, absent or still on markdown settings
    lands locally: a missing key means ``local``, and this proof must never invent a workflow.

    A series contract has no memory worktree of its own; its memory line is the memory work branch,
    so the settings are read from that branch's tip as a Git object, with no checkout.
    """

    worktree = contract.memory_worktree
    if worktree is not None:
        return parse_landing_settings(Path(worktree) / _SETTINGS_PATH).workflow
    return _branch_landing_workflow(contract)


def _branch_landing_workflow(contract: WorktreeContract) -> str:
    """The setting at the memory work branch tip; a branch or file that is not there means local.

    An unresolved branch is left to the chain proof, which refuses it in its own words; an invalid
    file is refused at the parse exactly as the worktree read refuses it.
    """

    repository = contract.memory_repo_path
    branch = contract.memory_work_branch
    if repository is None or not branch:
        return LANDING_WORKFLOW_LOCAL
    try:
        tip = branch_commit(Path(repository), branch)
    except RuntimeError:
        return LANDING_WORKFLOW_LOCAL
    text = commit_text_or_none(Path(repository), tip, _SETTINGS_PATH)
    if text is None:
        return LANDING_WORKFLOW_LOCAL
    return parse_landing_settings_text(text, f"{_SETTINGS_PATH} at {branch} ({tip})").workflow


def publication_merge_is_admitted(
    *,
    workflow: str,
    parents: tuple[str, ...],
    merge_tree: str,
    second_parent_tree: str,
    authority_ranges: tuple[tuple[str, str, str], ...],
) -> bool:
    """Whether one merge is the publication of a leaf's landing (MIK-R202@v2 rule 14).

    The merge is admitted when the repository lands by pull request, it has exactly two parents,
    those parents are the recorded position B and the integrated landing commit H of a leaf this
    proof already admits on this side, and its tree equals H's tree. Anything else -- a contributor's
    merge, a squash, a merge with content of its own, a merge of the wrong pair -- is not admitted,
    so it falls through to the refusal this proof has always made.
    """

    if workflow != LANDING_WORKFLOW_PULL_REQUEST:
        return False
    if len(parents) != 2:
        return False
    first, second = parents
    if second_parent_tree != merge_tree:
        return False
    return any(
        base == first and integrated == second for _leaf_id, base, integrated in authority_ranges
    )


def publication_merge_admitted(
    repository: Path,
    merge: str,
    *,
    workflow: str,
    authority_ranges: tuple[tuple[str, str, str], ...],
) -> bool:
    """Read one merge's parents and tree, then judge it by the publication rule above."""

    if workflow != LANDING_WORKFLOW_PULL_REQUEST:
        return False
    try:
        listed = require_git(repository, ["rev-list", "--parents", "-n", "1", merge]).split()
    except RuntimeError as error:
        raise PublicationMergeUnreadable(
            f"cannot read the parents of merge {merge} ({error})"
        ) from error
    parents = tuple(listed[1:])
    if len(parents) != 2:
        return False
    try:
        merge_tree = require_git(repository, ["rev-parse", f"{merge}^{{tree}}"])
        second_tree = require_git(repository, ["rev-parse", f"{parents[1]}^{{tree}}"])
    except RuntimeError as error:
        raise PublicationMergeUnreadable(
            f"cannot read the tree of merge {merge} ({error})"
        ) from error
    return publication_merge_is_admitted(
        workflow=workflow,
        parents=parents,
        merge_tree=merge_tree,
        second_parent_tree=second_tree,
        authority_ranges=authority_ranges,
    )


def _pair_from_authority(authority: object, side: str, leaf_id: str) -> tuple[str, str, str] | None:
    """One side's (leaf id, B, H) out of an accepted integration authority, or nothing."""

    if authority is None:
        return None
    if side == "code":
        base, head = authority.codeSourceCommit, authority.codeCandidateCommit  # type: ignore[attr-defined]
    elif side == "memory":
        base, head = authority.memorySourceCommit, authority.memoryContentCommit  # type: ignore[attr-defined]
    else:
        return None
    if not leaf_id or not base or not head or base == head:
        return None
    return (leaf_id, base, head)


def _generation_authority_range(
    generation: LandedLeafGeneration, side: str
) -> tuple[str, str, str] | None:
    """Resolve one generation's authority strictly honoring ArchiveOnly isolation for non-live."""

    source = select_authority_source(is_live=generation.is_live)
    if source is AuthoritySource.ARCHIVE_ONLY:
        if not generation.authority_from_archive:
            raise CorruptArchiveAuthorityError(
                f"archived generation {generation.display_id!r} lacks verified archive authority"
            )
        return generation.authority_range(side)
    if generation.authority_from_archive:
        return generation.authority_range(side)
    return _live_contract_authority_range(generation.contract, side)


def _live_contract_authority_range(leaf: object, side: str) -> tuple[str, str, str] | None:
    leaf_id = str(getattr(leaf, "leaf_id", "") or "")
    if not leaf_id:
        return None
    try:
        record = located_lifecycle_operation_store(leaf, "integrate").read()  # type: ignore[arg-type]
    except Exception:
        record = None
    found = _pair_from_authority(
        None if record is None else record.integrationAuthority, side, leaf_id
    )
    if found is not None:
        return found
    return _archived_authority_range(leaf, side, leaf_id)


def leaf_authority_range(leaf: object, side: str) -> tuple[str, str, str] | None:
    """One leaf's own accepted B/H for one side, from its immutable integration authority.

    L194-V2-001: the expected pair must come from the authority the integration recorded, not from
    the contract's editable base cell. The live journal is opened through the canonical locator,
    which cross-checks the contract against the locator and manifest before reading.

    For an archived non-live ``LandedLeafGeneration`` (``not leaf.is_live``), authority is read
    exclusively from that generation's own verified archive (``ArchiveOnly``) and never touches
    the live operation store or live locator. Missing ``integrate-operation.json`` yields ``None``,
    preserving the independent exact-shape pull-request merge rule.

    A live leaf whose enclosure has already been archived has no live journal left to read, so the
    same authority is taken from its terminal archive. A live store refusal falls through to the
    archive and an absent archive leaves ``None``; corrupt archive linkage raises before the
    ``publication_ranges`` catch-all.
    """

    if isinstance(leaf, LandedLeafGeneration):
        return _generation_authority_range(leaf, side)
    return _live_contract_authority_range(leaf, side)


def _archived_authority_range(leaf: object, side: str, leaf_id: str) -> tuple[str, str, str] | None:
    """The same authority, read from the terminal archive, only when the archive proves it."""

    coordination_root = getattr(leaf, "coordination_root", None)
    contract_path = getattr(leaf, "contract_path", None)
    if coordination_root is None or contract_path is None:
        return None
    observation = inspect_lifecycle_operation_locator(coordination_root, contract_path)
    if observation.state == "unreadable":
        raise CorruptArchiveAuthorityError(
            f"leaf {leaf_id!r} terminal locator is unreadable: "
            f"{observation.detail or observation.status}"
        )
    if observation.state != "terminal-archived" or observation.locator is None:
        return None
    try:
        authority = terminal_cleanup_contract_authority(
            coordination_root,
            leaf,  # type: ignore[arg-type]
            observation.locator,
        )
        matches = [
            entry
            for entry in authority.archive.canonicalEntries
            if entry.relativePath.rsplit("/", 1)[-1] == "integrate-operation.json"
        ]
        if len(matches) > 1:
            raise CorruptArchiveAuthorityError(
                f"leaf {leaf_id!r} terminal archive contains multiple integrate-operation.json "
                "entries"
            )
        if not matches:
            return None
        record = LifecycleOperationRecord.model_validate_json(matches[0].content)
    except (LifecycleOperationLocationError, ValidationError, ValueError) as error:
        raise CorruptArchiveAuthorityError(
            f"leaf {leaf_id!r} terminal archive authority is corrupt "
            f"({type(error).__name__}: {error})"
        ) from error
    return _pair_from_authority(record.integrationAuthority, side, leaf_id)


def publication_ranges(leaves, side: str) -> tuple[tuple[str, str, str], ...]:
    """The authority pairs of the leaves this proof already admits, for one side.

    Corrupt archive linkage refuses directly before the catch-all; an absent live authority still
    contributes nothing so a merge only it could explain falls through to refusal.
    """

    ranges: list[tuple[str, str, str]] = []
    for leaf in leaves:
        try:
            found = leaf_authority_range(leaf, side)
        except (CloseoutQueueError, CorruptArchiveAuthorityError):
            raise
        except Exception:
            continue
        if found is not None:
            ranges.append(found)
    return tuple(ranges)
