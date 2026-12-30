"""Named-ref-only closeout facts for an atomic master series."""

from __future__ import annotations

import functools
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks import completion_blockers
from agents_remember.tasks.document_refs import (
    ResolvedTaskDocument,
    TaskDocumentRefError,
    TaskDocumentTopology,
)
from agents_remember.worktrees.integration.integration_branch_authority import (
    branch_worktree_owners,
)
from agents_remember.worktrees.modules.git import (
    branch_commit,
    is_ancestor,
    require_ancestor,
    require_git,
    worktree_dirty,
)
from agents_remember.worktrees.publication_admission import (
    # Re-exported on purpose: this module's published seam keeps the rule reachable here.
    publication_merge_is_admitted as publication_merge_is_admitted,  # noqa: PLC0414
)
from agents_remember.worktrees.queue.closeout_queue import CloseoutQueueError
from agents_remember.worktrees.queue.closeout_recovery import MemoryCloseoutOutcome
from agents_remember.worktrees.scheduling_mode import effective_execution_nature
from agents_remember.worktrees.series_chain import (
    ExpansionTips,
    GenerationKey,
    LandedLeafGeneration,
    expand_landed_leaf_generations,
    leaf_landed_strict,
)
from agents_remember.worktrees.series_chain import (
    atomic_leaf_code_matches as _atomic_leaf_code_matches,
)
from agents_remember.worktrees.series_chain import (
    atomic_leaf_memory_matches as _atomic_leaf_memory_matches,
)
from agents_remember.worktrees.series_chain import (
    leaf_landed as _leaf_landed,
)
from agents_remember.worktrees.series_chain import (
    memory_repository as _memory_repository,
)
from agents_remember.worktrees.series_leaf_contracts import exact_atomic_leaf_contracts
from agents_remember.worktrees.series_merge_admission import (
    _ChainItem,
    _CutoffPartition,
    _item_contract,
    _item_label,
    _leaf_points,
    _merge_admission,
    _MergeAdmission,
    _partition_cutoff_prefix,
    _require_admitted_step,
    _SpineStep,
    _sync_entry_pairs,
    _verified_checkpoint_base_cutoff,
)
from agents_remember.worktrees.worktree_contract import (
    ContractError,
    WorktreeContract,
    load_contract,
    original_base_pair,
)


def require_closeout_publication_authority(contract: WorktreeContract) -> None:
    """Prove the atomic-completion facts a closeout publication owes, before anything is committed.

    ONE evaluation, read by BOTH surfaces: the dry run calls it from
    :func:`~agents_remember.worktrees.modules.closeout.closeout_preview_payload` and the apply from
    :func:`publish_closeout_under_authority`, so a preview cannot answer ``would-closeout`` for a
    series the apply will refuse. That gate used to exist only behind the apply, which is why a
    partial master's preview promised a closeout that then refused on every completion blocker --
    the misleading plan that started this repair.

    A leaf owes nothing here: :func:`publish_closeout_under_authority` returns straight to its
    publication for a leaf, and this keeps exactly that shape, so no leaf closeout preview changes.

    Closeout does not move a protected integration ref, so it must not acquire the landing-only
    integration authority lock.
    """

    if contract.kind == "leaf":
        return
    if contract.kind != "series":
        raise RuntimeError("atomic series closeout authority requires a series contract")
    topology = TaskDocumentTopology(contract.coordination_root)
    master_ref = topology.canonical_ref(contract.repo_name, contract.task_root / "task.json")
    _require_atomic_master_complete(topology, master_ref)
    _require_every_atomic_leaf_landed(contract)


def publish_closeout_under_authority[T](
    contract: WorktreeContract, publication: Callable[[], T]
) -> T:
    """Re-prove atomic completion before closeout publication.

    The same evaluation the dry run reads, so the preview and the apply cannot disagree about
    whether this contract may be closed out at all.
    """

    require_closeout_publication_authority(contract)
    return publication()


def publish_series_integration_under_authority[T](
    contract: WorktreeContract,
    publication: Callable[[], T],
) -> T:
    """Hold the atomic blocker and exact task/ref authority through its one landing."""

    if contract.kind != "series":
        raise RuntimeError("atomic series integration authority requires a series contract")
    topology = TaskDocumentTopology(contract.coordination_root)
    master_ref = topology.canonical_ref(contract.repo_name, contract.task_root / "task.json")
    _require_atomic_master_complete(topology, master_ref)
    current = load_contract(contract.contract_path)
    if current != contract:
        raise RuntimeError(_contract_changed_detail(contract, "re-run the integration preview"))
    _require_atomic_master_complete(topology, master_ref)
    _require_every_atomic_leaf_landed(current)
    return publication()


@dataclass(frozen=True)
class SeriesCheckpointRefs:
    """One live capture of the exact refs an unfinished master's checkpoint would land.

    The checkpoint owns its candidate: nothing here is read from the contract's closeout cells,
    because a master landed before completion may never have been closed out at all.
    """

    code_commit: str
    memory_content_commit: str = ""


def capture_series_checkpoint_refs(contract: WorktreeContract) -> SeriesCheckpointRefs:
    """Capture the exact live code and memory refs an unfinished master will land."""

    if contract.kind != "series":
        raise RuntimeError("atomic series checkpoint capture requires a series contract")
    code_commit = _series_branch_tip(contract.code_repo_path, contract.code_work_branch)
    if not code_commit:
        raise CloseoutQueueError(
            "atomic-series-checkpoint-no-code-ref",
            _unresolved_series_branch_detail(contract, "code", "worktree_checkpoint_landing"),
        )
    if contract.memory_mode != "external":
        return SeriesCheckpointRefs(code_commit=code_commit)
    memory = series_memory_closeout(contract, code_commit)
    return SeriesCheckpointRefs(
        code_commit=code_commit,
        memory_content_commit=memory.memory_commit,
    )


def _contract_changed_detail(contract: WorktreeContract, action: str) -> str:
    return (
        f"master {contract.task_id!r}: its contract {contract.contract_path} changed after the "
        f"landing was prepared, so nothing was landed; {action} against the current contract"
    )


def _series_branch_tip(repository: Path, branch: str) -> str:
    """The commit a series work branch names, or ``""`` when the branch does not resolve.

    Git reports an unresolved ref in its own words, which name neither the master nor the contract
    cell that holds the branch; every caller refuses in the product's words instead.
    """

    try:
        return branch_commit(repository, branch)
    except RuntimeError:
        return ""


def _unresolved_series_branch_detail(series: WorktreeContract, side: str, retry: str) -> str:
    """Name the master, the branch that does not resolve, the cell that names it, and the repair."""

    repository, branch = (
        (series.code_repo_path, series.code_work_branch)
        if side == "code"
        else (series.memory_repo_path, series.memory_work_branch)
    )
    return (
        f"master {series.task_id!r}: its series {side} branch {branch!r} does not resolve to a "
        f"commit in {repository}, so the master's {side} line cannot be read. The branch is named "
        f"by the {side}.work_branch cell of {series.contract_path}; restore that branch at the "
        f"master's last {side} commit, or correct the cell if it misnames the branch, then retry "
        f"{retry}"
    )


def require_series_checkpoint_authority(contract: WorktreeContract) -> None:
    """Refuse a checkpoint whose master is already a finished unit.

    One definition, two callers, and both are needed: the checkpoint's preflight evaluates it so
    the dry-run preview and the apply refuse identically and for the same named reason, and
    publication re-evaluates it so a master that completes *between* preflight and the ref move
    is refused there too. A checkpoint may never downgrade a finished integration to a weaker
    claim.
    """

    if contract.kind != "series":
        raise RuntimeError("atomic series checkpoint authority requires a series contract")
    topology = TaskDocumentTopology(contract.coordination_root)
    master_ref = topology.canonical_ref(contract.repo_name, contract.task_root / "task.json")
    if topology.resolve(master_ref).document.status == "Completed":
        raise CloseoutQueueError(
            "atomic-series-checkpoint-master-complete",
            f"master {master_ref.key} is already Completed; land it with worktree_integrate, whose "
            "route records a completed integration, rather than with the checkpoint route",
        )


def publish_series_checkpoint_under_authority[T](
    contract: WorktreeContract,
    publication: Callable[[], T],
    expected: SeriesCheckpointRefs,
) -> T:
    """Hold the exact task/ref authority through one non-final master exit.

    :func:`publish_series_integration_under_authority` proves the atomic master is a **finished
    unit**: its task document is ``Completed`` and every canonical leaf has its own landed
    enclosure. A master landed before completion has neither, so before this route existed a partial master had
    no way to land its accumulated line at all.

    This route keeps every authority that protects *other* owners' refs -- the series contract
    binding, the atomic landing authority, the source-lineage proof, the replay/ff source-state gate
    and the master-handover gate all still run in the caller -- and drops only the two assumptions
    that the master is finished. It retires nothing: no cleanup runs, and the recorded state is
    ``checkpointed`` rather than ``completed``.

    ``expected`` is **required, never defaulted**, and it is the refs the checkpoint captured at
    preflight. Revalidating that candidate is the entire reason this route exists, so a default
    would be a fail-open hole in exactly the repair it was written for: an omitted argument would
    silently admit whatever the live refs happened to be, i.e. a pair the preview never showed.
    Revalidation re-reads the live refs immediately before
    the irreversible ref move, so a candidate that moved in between refuses instead of landing.
    """

    require_series_checkpoint_authority(contract)
    current = load_contract(contract.contract_path)
    if current != contract:
        raise RuntimeError(_contract_changed_detail(contract, "re-run worktree_checkpoint_landing"))
    _require_checkpoint_candidate_unchanged(current, expected)
    return publication()


def _require_checkpoint_candidate_unchanged(
    contract: WorktreeContract, expected: SeriesCheckpointRefs
) -> None:
    """Re-prove the captured candidate against the live refs at the protected boundary."""

    live = capture_series_checkpoint_refs(contract)
    if live != expected:
        raise CloseoutQueueError(
            "atomic-series-checkpoint-candidate-moved",
            f"master {contract.task_id!r}: the atomic series candidate refs moved after this "
            "checkpoint captured them: captured "
            f"code={expected.code_commit} memory={expected.memory_content_commit}, live "
            f"code={live.code_commit} memory={live.memory_content_commit}. Re-run "
            "worktree_checkpoint_landing so the new refs are captured before they land",
        )


def _require_every_atomic_leaf_landed(series: WorktreeContract) -> None:
    _exact_atomic_landing_chain(series)


def _exact_atomic_landing_chain(series: WorktreeContract) -> list[WorktreeContract]:
    return _require_exact_atomic_landing_chain(series, exact_atomic_leaf_contracts(series))


def _resolve_live_series_tips(series: WorktreeContract) -> ExpansionTips:
    """Resolve the live series code and external-memory branch tips once for chain verification."""

    code_tip = _series_branch_tip(series.code_repo_path, series.code_work_branch)
    if not code_tip:
        raise CloseoutQueueError(
            "atomic-series-ref-unresolved",
            _unresolved_series_branch_detail(series, "code", "closeout"),
        )
    if series.memory_mode != "external":
        return ExpansionTips(code_tip=code_tip)
    memory_tip = _series_branch_tip(_memory_repository(series), series.memory_work_branch)
    if not memory_tip:
        raise CloseoutQueueError(
            "atomic-series-ref-unresolved",
            _unresolved_series_branch_detail(series, "memory", "closeout"),
        )
    return ExpansionTips(code_tip=code_tip, memory_tip=memory_tip)


def landed_chain_refusal(
    series: WorktreeContract,
    *,
    code_tip: str,
    memory_tip: str,
    require_all: bool,
    checkpoint: bool = False,
) -> str | None:
    """Prove the landed leaf generations form one exact chain up to the given tips.

    The checkpoint landing and the recorded landing of a master prove the chain over the verified
    landed leaf generations (live plus on-tip archived predecessors): leaves that have not landed
    are left out, and a line without any landed leaf may hold only its base and reconciled parent
    positions. The final landing requires every non-abandoned canonical leaf's live contract landed
    (``require_all``) before any predecessor expansion. The recorded landing proves the chain up to
    the landed commits, not up to the branch tips, which may be gone.

    When ``checkpoint=True`` (explicitly threaded by checkpoint callers, never inferred from
    ``require_all=False``), a paired upstream-verified contract base cutoff ``B`` skips re-proving
    historical steps strictly inside the covered prefix while still proving the full incoming
    interval above ``B`` separately on each side (L97-R1, L97-R2, L97-R3). ``checkpoint=False``
    always runs the full historical chain proof unchanged.

    ``None`` when the chain proves; otherwise the refusal naming the foreign commits, the
    unlanded leaves, or the unreadable input. Nothing is moved. A Git read that fails or times out
    blocks the landing as an unreadable input, named.
    """

    try:
        _require_readable_tip(series.code_repo_path, code_tip, "code")
        if series.memory_mode == "external":
            _require_readable_tip(_memory_repository(series), memory_tip, "memory")
        contracts = exact_atomic_leaf_contracts(series, require_all=require_all)
    except (
        CloseoutQueueError,
        ContractError,
        TaskDocumentRefError,
        RuntimeError,
        subprocess.SubprocessError,
        OSError,
    ) as error:
        return str(error)
    try:
        if require_all:
            unlanded = sorted(
                leaf_id
                for leaf_id, leaf in contracts.items()
                if not leaf_landed_strict(series, leaf)
            )
            if unlanded:
                return (
                    f"master {series.task_id!r}: leaves {unlanded!r} have not landed on the "
                    "master's line; land each enclosure with worktree_integrate before the final "
                    "landing, then retry"
                )
        generations = expand_landed_leaf_generations(
            series,
            contracts,
            tips=ExpansionTips(code_tip=code_tip, memory_tip=memory_tip),
            require_all=require_all,
        )
        _prove_landed_chain(
            series,
            generations,
            code_tip=code_tip,
            memory_tip=memory_tip,
            checkpoint=checkpoint,
        )
    except (
        CloseoutQueueError,
        ContractError,
        TaskDocumentRefError,
        RuntimeError,
        subprocess.SubprocessError,
        OSError,
    ) as error:
        return str(error)
    return None


def _prove_landed_chain(
    series: WorktreeContract,
    landed: Mapping[GenerationKey, LandedLeafGeneration],
    *,
    code_tip: str,
    memory_tip: str,
    checkpoint: bool,
) -> None:
    """Prove the landed-leaf chain, applying verified base cutoff B only when ``checkpoint=True``."""

    ordered, _empty = _order_nonempty_and_prove_empties(series, landed, verify_landed=False)
    cutoff = (
        _verified_checkpoint_base_cutoff(series, code_tip=code_tip, memory_tip=memory_tip)
        if checkpoint
        else None
    )
    partition = _partition_cutoff_prefix(series, ordered, cutoff) if cutoff is not None else None
    if partition is None:
        _require_chain_origin(series, ordered)
        _require_landing_spine_side(series, ordered, side="code", tip=code_tip)
        if series.memory_mode == "external":
            _require_landing_spine_side(series, ordered, side="memory", tip=memory_tip)
        return
    _require_cutoff_spine_side(series, partition, side="code", tip=code_tip)
    if series.memory_mode == "external":
        _require_cutoff_spine_side(series, partition, side="memory", tip=memory_tip)


def _require_readable_tip(repository: Path, tip: str, side: str) -> None:
    """Refuse a landing tip Git cannot read as an unreadable input, named."""

    try:
        require_git(repository, ["rev-parse", "--verify", tip])
    except (RuntimeError, subprocess.SubprocessError) as error:
        raise RuntimeError(
            f"the landing chain proof (MIK-R52 rule 4) cannot read the master's {side} tip "
            f"{tip} ({type(error).__name__}: {error}); the landing is blocked until the trees "
            "can be read"
        ) from error


def _require_exact_atomic_landing_chain(
    series: WorktreeContract,
    contracts: dict[str, WorktreeContract],
) -> list[WorktreeContract]:
    """Prove every canonical leaf landed on the series ref, in one order, over one spine.

    Live contracts must all satisfy landedness first before any archived predecessor expansion.
    Tips are resolved once and threaded through archive expansion and both spine walks.
    """

    for leaf in contracts.values():
        _require_atomic_leaf_landed(series, leaf)
    tips = _resolve_live_series_tips(series)
    generations = expand_landed_leaf_generations(
        series,
        contracts,
        tips=tips,
        require_all=True,
    )
    ordered, _empty = _order_nonempty_and_prove_empties(series, generations, verify_landed=False)
    _require_chain_origin(series, ordered)
    _require_landing_spine_side(series, ordered, side="code", tip=tips.code_tip)
    if series.memory_mode == "external":
        _require_landing_spine_side(series, ordered, side="memory", tip=tips.memory_tip)
    return [_item_contract(item) for item in ordered]


def _empty_landing_pair(series: WorktreeContract, leaf: WorktreeContract) -> tuple[str, str] | None:
    """The leaf's pair when its landing is empty, else ``None`` (MIK-R61 rule 1).

    A landing is empty when the enclosure records a completed integration whose pair
    equals the pair the leaf started from or was last synced to. A leaf with no
    recorded integration is not empty: it belongs to the ordering, which refuses
    unlanded leaves as before.
    """

    if not leaf.integrated_code_commit:
        return None
    if leaf.integrated_code_commit != leaf.code_base_commit:
        return None
    if series.memory_mode == "external":
        if not leaf.integrated_memory_content_commit:
            return None
        if leaf.integrated_memory_content_commit != leaf.memory_base_commit:
            return None
        return (leaf.integrated_code_commit, leaf.integrated_memory_content_commit)
    return (leaf.integrated_code_commit, "")


def _partition_empty_landings[K, V: _ChainItem](
    series: WorktreeContract, contracts: Mapping[K, V]
) -> tuple[dict[K, V], dict[K, V]]:
    """Split landed enclosures or generations into empty landings and ordered landings."""

    empty: dict[K, V] = {}
    full: dict[K, V] = {}
    for key, item in contracts.items():
        if _empty_landing_pair(series, _item_contract(item)) is None:
            full[key] = item
        else:
            empty[key] = item
    return empty, full


def empty_landing_leaf_ids(series: WorktreeContract) -> list[str]:
    """The live landed leaves whose landing is empty, in leaf-id order (MIK-R61 rule 1)."""

    try:
        contracts = exact_atomic_leaf_contracts(series, require_all=False)
    except (CloseoutQueueError, ContractError, TaskDocumentRefError, RuntimeError):
        return []
    empty, _full = _partition_empty_landings(
        series, {leaf_id: leaf for leaf_id, leaf in contracts.items() if _leaf_landed(series, leaf)}
    )
    return sorted(empty)


def _chain_joint_positions(
    series: WorktreeContract, ordered: Sequence[_ChainItem]
) -> set[tuple[str, str]]:
    """The joint pairs an empty landing may stand on (MIK-R61 rule 1).

    The chain's origin, every reconciled source position the chain's own syncs recorded
    (the series contract's and every ordered leaf generation's, as the spine proof reads them, with
    a repository-default sync's source pair), and every ordered generation's landing pair.
    """

    external = series.memory_mode == "external"

    def pair(code: str, memory: str) -> tuple[str, str]:
        return (code, memory if external else "")

    positions = {pair(series.code_base_commit, series.memory_base_commit)}
    if series.sync_log:
        origin_code, origin_memory = _series_pre_sync_base(series)
        positions.add(pair(origin_code, origin_memory))
    ordered_contracts = [_item_contract(item) for item in ordered]
    for contract in (series, *ordered_contracts):
        for entry in contract.sync_log:
            for code, memory in _sync_entry_pairs(entry):
                positions.add(pair(code, memory))
    for leaf in ordered_contracts:
        positions.add(pair(leaf.integrated_code_commit, leaf.integrated_memory_content_commit))
    return {position for position in positions if position[0]}


def _key_display(key: object) -> str:
    return key.display() if isinstance(key, GenerationKey) else str(key)


def _require_empty_landings_on_chain[K, V: _ChainItem](
    series: WorktreeContract,
    ordered: Sequence[_ChainItem],
    empty: Mapping[K, V],
) -> None:
    """Prove every empty landing stands on the chain (MIK-R61 rule 1)."""

    positions = _chain_joint_positions(series, ordered)
    for key, item in empty.items():
        pair = _empty_landing_pair(series, _item_contract(item))
        assert pair is not None
        if pair not in positions:
            code, memory = pair
            label = _key_display(key)
            detail = (
                f"master {series.task_id!r}: leaf {label!r} lands nothing at code "
                f"{code} / memory {memory or 'not-applicable'}, which is not the chain's "
                "origin, a reconciled source position, or the landing pair of an ordered "
                "leaf. Land the leaf's work with worktree_integrate, or correct its "
                "recorded integration in its series-contract.md, then retry closeout"
            )
            raise CloseoutQueueError("atomic-series-leaf-chain-invalid", detail)


def _order_nonempty_and_prove_empties[K, V: _ChainItem](
    series: WorktreeContract,
    contracts: Mapping[K, V],
    *,
    verify_landed: bool = True,
) -> tuple[list[V], dict[K, V]]:
    """Order the non-empty landings and prove each empty one stands on the chain."""

    empty, full = _partition_empty_landings(series, contracts)
    ordered = _ordered_atomic_landing_chain(series, full, verify_landed=verify_landed)
    _require_empty_landings_on_chain(series, ordered, empty)
    return ordered, empty


def _ordered_chain_comparator[K, V: _ChainItem](
    series: WorktreeContract,
) -> tuple[
    Callable[[tuple[K, V], tuple[K, V]], bool],
    Callable[[tuple[K, V], tuple[K, V]], int],
]:
    """Return memoized strict-precedence predicate and Timsort comparator for generation pairs."""

    cache: dict[tuple[K, K], bool] = {}

    def precedes(left: tuple[K, V], right: tuple[K, V]) -> bool:
        pair = (left[0], right[0])
        cached = cache.get(pair)
        if cached is None:
            cached = _leaf_landing_precedes(
                series, _item_contract(left[1]), _item_contract(right[1])
            )
            cache[pair] = cached
        return cached

    def compare(left: tuple[K, V], right: tuple[K, V]) -> int:
        if left[0] == right[0]:
            return 0
        if precedes(left, right):
            return -1
        return 1 if precedes(right, left) else 0

    return precedes, compare


def _ordered_atomic_landing_chain[K, V: _ChainItem](
    series: WorktreeContract,
    contracts: Mapping[K, V],
    *,
    verify_landed: bool = True,
) -> list[V]:
    """The landed generations, oldest landing first, keyed by exact generation identity."""

    entries: list[tuple[K, V]] = list(contracts.items())
    if verify_landed:
        for _key, item in entries:
            _require_atomic_leaf_landed(series, _item_contract(item))
    if len(entries) <= 1:
        return [item for _key, item in entries]
    precedes, compare = _ordered_chain_comparator(series)
    ordered_entries = sorted(entries, key=functools.cmp_to_key(compare))
    if any(
        not precedes(ordered_entries[index], ordered_entries[index + 1])
        for index in range(len(ordered_entries) - 1)
    ):
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            _unordered_leaves_detail(series, contracts),
        )
    return [item for _key, item in ordered_entries]


def _unordered_leaves_detail[K, V: _ChainItem](
    series: WorktreeContract, remaining: Mapping[K, V]
) -> str:
    """Name the leaf generations whose landings cannot be ordered, and what clears it."""

    items = list(remaining.items())
    unordered = [
        f"{_key_display(first_key)!r} and {_key_display(second_key)!r}"
        for index, (first_key, first) in enumerate(items)
        for second_key, second in items[index + 1 :]
        if not _leaf_landing_precedes(series, _item_contract(first), _item_contract(second))
        and not _leaf_landing_precedes(series, _item_contract(second), _item_contract(first))
    ]
    named = (
        "; ".join(unordered)
        if unordered
        else f"leaves {sorted(_key_display(key) for key in remaining)!r}"
    )
    return (
        f"master {series.task_id!r}: the landings of {named} are not ordered on the master's "
        "code-and-memory line (one pair recorded by two enclosures, or landings on different "
        "lines), so the leaves do not form one exact landing chain. Give each of those enclosures "
        "its own landing pair in the integrated_code_commit and integrated_memory_content_commit "
        "cells of its series-contract.md, then retry closeout"
    )


def _leaf_landing_precedes(
    series: WorktreeContract,
    earlier: WorktreeContract,
    later: WorktreeContract,
) -> bool:
    """Whether one leaf's landing is on the way to another's, on both sides of the pair.

    The order is over the *pair*, not over the code commit alone: a leaf whose code leg is
    ``not-applicable`` lands a memory commit and records the code position it stood on, so two
    leaves may share one code commit and remain two distinct landings -- each memory commit makes
    the pair unique. Two enclosures that record the same pair and are both not empty are one
    landing recorded twice (architect D47 corrected third bullet): they stay unordered here --
    this ordering sees only non-empty landings, the empties partitioned out -- and the chain
    refuses them.
    """

    same_code = earlier.integrated_code_commit == later.integrated_code_commit
    same_memory = earlier.integrated_memory_content_commit == later.integrated_memory_content_commit
    if same_code and (series.memory_mode != "external" or same_memory):
        return False
    if not same_code and not is_ancestor(
        series.code_repo_path,
        earlier.integrated_code_commit,
        later.integrated_code_commit,
    ):
        return False
    if series.memory_mode != "external":
        return True
    memory_repo = _memory_repository(series)
    if same_memory:
        return True
    return is_ancestor(
        memory_repo,
        earlier.integrated_memory_content_commit,
        later.integrated_memory_content_commit,
    )


def _require_chain_origin(
    series: WorktreeContract,
    ordered: Sequence[_ChainItem],
) -> None:
    """Prove the chain starts where the master's own line starts, on both sides of the pair.

    With no reconciliation the oldest leaf still has to start at the recorded base exactly, which is
    the rule the chain walk used to enforce for every step. Once a sync has advanced that base, the
    oldest leaf's base and the position the first sync advanced from must lie on one line -- either
    direction, because a leaf may have landed before or after the sync -- and every other leaf has
    to start at or after the chain's own origin.
    """

    if not ordered:
        return
    root_item = ordered[0]
    root = _item_contract(root_item)
    root_label = _item_label(root_item)
    if series.sync_log:
        origin_code, origin_memory = _series_pre_sync_base(series)
        _require_same_line(
            series.code_repo_path,
            root.code_base_commit,
            origin_code,
            _Leg(side="code", leaf_id=root_label),
        )
        if series.memory_mode == "external":
            _require_same_line(
                _memory_repository(series),
                root.memory_base_commit,
                origin_memory,
                _Leg(side="memory", leaf_id=root_label),
            )
    elif root.code_base_commit != series.code_base_commit or (
        series.memory_mode == "external" and root.memory_base_commit != series.memory_base_commit
    ):
        _require_chain_origin_on_line(
            series.code_repo_path,
            root.code_base_commit,
            series.code_base_commit,
            _Leg(side="code", leaf_id=root_label),
        )
        if series.memory_mode == "external":
            _require_chain_origin_on_line(
                _memory_repository(series),
                root.memory_base_commit,
                series.memory_base_commit,
                _Leg(side="memory", leaf_id=root_label),
            )
    for item in ordered:
        _require_leaf_starts_on_the_chain(
            series,
            root,
            _item_contract(item),
            root_label=root_label,
            leaf_label=_item_label(item),
        )


def _require_chain_origin_on_line(
    repository: Path,
    left: str,
    right: str,
    leg: _Leg,
) -> None:
    """Refuse a chain origin that is not on the master's line at its recorded base."""

    if not left or not right:
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"master is missing the {leg.side} base of its oldest landed leaf {leg.leaf_id!r} "
            f"(leaf {left or 'unrecorded'} / master {right or 'unrecorded'}), so the chain origin "
            "cannot be proved. Land the leaf with worktree_integrate, then retry closeout",
        )
    if is_ancestor(repository, left, right) or is_ancestor(repository, right, left):
        return
    raise CloseoutQueueError(
        "atomic-series-leaf-chain-invalid",
        f"master: the oldest landed leaf {leg.leaf_id!r} starts at {leg.side} {left}, which "
        f"is not on the master's own line at its recorded base {right}. The chain origin is "
        "the master's line, so the leaf's base has to be that commit or a descendant of it; land "
        "the leaf on the master's line with worktree_integrate, or run worktree_sync on the "
        "master, then retry closeout",
    )


def _series_pre_sync_base(series: WorktreeContract) -> tuple[str, str]:
    """The pair the first recorded sync advanced from: the master's line before it reconciled."""

    return original_base_pair(series)


@dataclass(frozen=True)
class _Leg:
    """One side of the pair, and the oldest landed leaf whose base is being proved on it."""

    side: str
    leaf_id: str


def _require_same_line(repository: Path, left: str, right: str, leg: _Leg) -> None:
    """Refuse two positions that are not on one line, in either direction."""

    if (
        bool(left)
        and bool(right)
        and (is_ancestor(repository, left, right) or is_ancestor(repository, right, left))
    ):
        return
    raise CloseoutQueueError(
        "atomic-series-leaf-chain-invalid",
        f"atomic leaf {leg.leaf_id!r} {leg.side} base {left} is not on the master's own line at "
        f"{right}, the position its first sync advanced from. Correct that leaf's recorded base "
        "in its series-contract.md, or run worktree_sync on the master, then retry closeout",
    )


def _require_leaf_starts_on_the_chain(
    series: WorktreeContract,
    root: WorktreeContract,
    leaf: WorktreeContract,
    *,
    root_label: str = "",
    leaf_label: str = "",
) -> None:
    """Refuse a leaf generation whose recorded base is off the master's own line."""

    root_name = root_label or root.leaf_id
    leaf_name = leaf_label or leaf.leaf_id
    if not is_ancestor(series.code_repo_path, root.code_base_commit, leaf.code_base_commit):
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"atomic leaf {leaf_name!r} does not start on the series code line: its recorded "
            f"base {leaf.code_base_commit} is not descended from the chain origin "
            f"{root.code_base_commit} (leaf {root_name!r}). Correct code_base_commit in that "
            "leaf's series-contract.md, or sync the leaf onto the master line, then retry closeout",
        )
    if series.memory_mode != "external":
        return
    if not is_ancestor(
        _memory_repository(series), root.memory_base_commit, leaf.memory_base_commit
    ):
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"atomic leaf {leaf_name!r} does not start on the series memory line: its recorded "
            f"base {leaf.memory_base_commit} is not descended from the chain origin "
            f"{root.memory_base_commit} (leaf {root_name!r}). Correct memory_base_commit in "
            "that leaf's series-contract.md, or sync the leaf onto the master line, then retry "
            "closeout",
        )


def _require_landing_spine_side(
    series: WorktreeContract,
    ordered: Sequence[_ChainItem],
    *,
    side: str,
    tip: str | None = None,
) -> None:
    """Prove one series ref is exactly the leaf landings, joined by the reconciled source line.

    Each leaf's landing must be an ancestor of the ref, each step from one landing to the next must
    add nothing but an official position one of these contracts synced with, and the same holds for
    the step from the last landing to the ref. A ref that simply *is* the last landing -- every
    master that reconciled before its final leaf landed -- needs no step at all. Every merge on the
    line is admitted by a recorded sync head, a landed leaf's own history or the parent line
    (MIK-R52 rule 4).

    ``tip`` overrides the live branch tip: a recorded landing proves the chain up to the landed
    commits, not up to the branch tips, which may be gone. ``None`` proves up to the live ref.
    """

    landings, bases, recorded_base, repository, branch = _spine_facts(series, ordered, side=side)
    admission = _merge_admission(series, ordered, side=side)
    task_id = series.task_id
    if tip is None:
        tip = _series_branch_tip(repository, branch)
    if not tip:
        raise CloseoutQueueError(
            "atomic-series-ref-unresolved",
            _unresolved_series_branch_detail(series, side, "closeout"),
        )
    if not ordered:
        origin = (
            _series_pre_sync_base(series)[0 if side == "code" else 1]
            if series.sync_log
            else recorded_base
        )
        _require_admitted_step(
            repository,
            origin,
            tip,
            _SpineStep(side, "the series ref", task_id),
            admission,
        )
        return
    previous = landings[0]
    for index, item in enumerate(ordered):
        label = _item_label(item)
        if not is_ancestor(repository, landings[index], tip):
            raise CloseoutQueueError(
                "atomic-series-leaf-not-landed",
                f"atomic leaf {label!r} has not landed on the exact series {side} ref; "
                f"land its enclosure on the master's {side} line with worktree_integrate, or "
                "correct its recorded integration in its series-contract.md, then retry closeout",
            )
        if index:
            _require_admitted_step(
                repository,
                previous,
                bases[index],
                _SpineStep(side, f"atomic leaf {label!r}", task_id),
                admission,
            )
        previous = landings[index]
    if tip != landings[-1]:
        if not recorded_base or not is_ancestor(repository, recorded_base, tip):
            raise CloseoutQueueError(
                "atomic-series-leaf-chain-invalid",
                f"master {series.task_id!r}: the series {side} ref {branch} does not descend from "
                f"the recorded base {recorded_base}; restore the ref or correct the master's "
                f"recorded {side} base in its series-contract.md, then retry closeout",
            )
        _require_admitted_step(
            repository,
            landings[-1],
            tip,
            _SpineStep(side, "the series ref", task_id),
            admission,
        )


def _require_cutoff_entry_boundary(
    series: WorktreeContract,
    partition: _CutoffPartition,
    *,
    base: str,
    side: str,
    admission: _MergeAdmission,
) -> None:
    """Prove entry into ``pending[0]`` on one side: explicit step 0 from B or straddling proof."""

    first_pending = partition.pending[0]
    first_label = _item_label(first_pending)
    repository = series.code_repo_path if side == "code" else _memory_repository(series)
    recorded_base = series.code_base_commit if side == "code" else series.memory_base_commit
    cutoff_base = partition.cutoff.for_side(side)
    step = _SpineStep(side, f"atomic leaf {first_label!r}", series.task_id)
    if require_ancestor(
        repository,
        cutoff_base,
        base,
        what=f"cutoff {side} base {cutoff_base} against leaf {first_label!r} base {base}",
    ):
        # L97-R3: explicitly prove step 0 from verified cutoff B into pending[0].base.
        _require_admitted_step(repository, cutoff_base, base, step, admission)
        return
    if partition.historical:
        last_landings, _last_bases = _leaf_points([partition.historical[-1]], side=side)
        _require_admitted_step(repository, last_landings[0], base, step, admission)
        return
    leg = _Leg(side=side, leaf_id=first_label)
    if series.sync_log:
        origin = _series_pre_sync_base(series)[0 if side == "code" else 1]
        _require_same_line(repository, base, origin, leg)
    elif base != recorded_base:
        _require_chain_origin_on_line(repository, base, recorded_base, leg)


def _require_cutoff_spine_side(
    series: WorktreeContract,
    partition: _CutoffPartition,
    *,
    side: str,
    tip: str,
) -> None:
    """Prove one side of a checkpoint spine from the upstream-verified cutoff B to tip (L97-R3)."""

    pending = list(partition.pending)
    landings, bases, _recorded_base, repository, _branch = _spine_facts(series, pending, side=side)
    cutoff_base = partition.cutoff.for_side(side)
    admission = _merge_admission(series, partition.all_ordered, side=side, cutoff_base=cutoff_base)
    task_id = series.task_id
    if not pending:
        _require_admitted_step(
            repository,
            cutoff_base,
            tip,
            _SpineStep(side, "the series ref", task_id),
            admission,
        )
        return
    for index, item in enumerate(pending):
        label = _item_label(item)
        if not is_ancestor(repository, landings[index], tip):
            raise CloseoutQueueError(
                "atomic-series-leaf-not-landed",
                f"atomic leaf {label!r} has not landed on the exact series {side} ref; "
                f"land its enclosure on the master's {side} line with worktree_integrate, or "
                "correct its recorded integration in its series-contract.md, then retry closeout",
            )
    _require_cutoff_entry_boundary(
        series,
        partition,
        base=bases[0],
        side=side,
        admission=admission,
    )
    for index in range(1, len(pending)):
        _require_admitted_step(
            repository,
            landings[index - 1],
            bases[index],
            _SpineStep(side, f"atomic leaf {_item_label(pending[index])!r}", task_id),
            admission,
        )
    if tip != landings[-1]:
        _require_admitted_step(
            repository,
            landings[-1],
            tip,
            _SpineStep(side, "the series ref", task_id),
            admission,
        )


def _spine_facts(
    series: WorktreeContract,
    ordered: Sequence[_ChainItem],
    *,
    side: str,
) -> tuple[list[str], list[str], str, Path, str]:
    """The landings, the leaf bases, the recorded base, the repository, and the ref name."""

    landings, bases = _leaf_points(ordered, side=side)
    if side == "code":
        return (
            landings,
            bases,
            series.code_base_commit,
            series.code_repo_path,
            series.code_work_branch,
        )
    return (
        landings,
        bases,
        series.memory_base_commit,
        _memory_repository(series),
        series.memory_work_branch,
    )


def _require_atomic_leaf_landed(
    series: WorktreeContract,
    leaf: WorktreeContract,
) -> None:
    if leaf_landed_strict(series, leaf):
        return
    if not _atomic_leaf_code_matches(series, leaf):
        raise CloseoutQueueError(
            "atomic-series-leaf-not-landed",
            f"atomic leaf {leaf.leaf_id!r} has not landed on the exact series code ref; land its "
            "enclosure with worktree_integrate or correct its recorded integration in its "
            "series-contract.md, then retry closeout",
        )
    if series.memory_mode != "external":
        return
    if not _atomic_leaf_memory_matches(series, leaf):
        raise CloseoutQueueError(
            "atomic-series-leaf-memory-not-landed",
            f"atomic leaf {leaf.leaf_id!r} has not landed its exact external-memory pair; land its "
            "enclosure with worktree_integrate or correct its recorded memory integration in its "
            "series-contract.md, then retry closeout",
        )


def _require_atomic_master_complete(
    topology: TaskDocumentTopology,
    master_ref: TaskDocumentRef,
) -> ResolvedTaskDocument:
    master = topology.resolve(master_ref)
    sprint_ref = topology.parent(master_ref)
    sprint = topology.resolve(sprint_ref) if sprint_ref is not None else None
    try:
        # L13-R5a: the effective nature — a nature-less legacy master executes
        # atomically under the default and closes out without migration.
        nature = effective_execution_nature(
            master.document, sprint.document if sprint is not None else None
        )
    except TaskDocumentRefError as exc:
        raise CloseoutQueueError(
            "atomic-series-closeout-task-invalid", f"{exc.status}: {exc}"
        ) from exc
    if nature != "atomic":
        raise CloseoutQueueError(
            "atomic-series-closeout-task-invalid",
            f"master {master_ref.key} has execution nature {nature!r}, but series closeout "
            "requires the canonical atomic master task; set that master's executionNature to "
            "atomic with task_doc, then retry closeout",
        )
    blockers = completion_blockers(master.document)
    # ``!= "Completed"`` is deliberate here and must stay: closeout proves a *completion* fact.
    # An ``abandoned`` master is terminal but not complete, and its retirement route is
    # ``worktree_abandon``, never this one -- so it is named rather than silently accepted.
    if master.document.status != "Completed" or blockers:
        if master.document.status == "abandoned":
            raise CloseoutQueueError(
                "atomic-series-closeout-master-abandoned",
                f"atomic master {master_ref.key} is abandoned, not completed; an abandoned master is reclaimed "
                "with worktree_abandon and is never closed out",
            )
        raise CloseoutQueueError(
            "atomic-series-closeout-master-incomplete",
            f"atomic master {master_ref.key} status={master.document.status!r} requires exact completion facts: {blockers!r}; finish the named rows and set its status Completed with task_doc before closeout",
        )
    return master


def refuse_series_workbench_commit(contract: WorktreeContract) -> None:
    """Refuse dirty checkouts that own the exact atomic integration refs."""

    if contract.kind == "leaf":
        return
    branches: list[tuple[Path, str, tuple[str, ...]]] = [
        (contract.code_repo_path, contract.code_work_branch, ())
    ]
    if contract.memory_mode == "external":
        branches.append((_memory_repository(contract), contract.memory_work_branch, ("memory.md",)))
    for repository, branch, exclude_paths in branches:
        for checkout in branch_worktree_owners(repository, branch):
            if worktree_dirty(checkout, exclude_paths=exclude_paths):
                raise RuntimeError(
                    f"master {contract.task_id!r}: closeout cannot create code or memory commits "
                    f"on its integration worktree {checkout} (branch {branch}), which has "
                    "uncommitted changes; deliver them through a closed leaf and its Owner's "
                    "publication, or discard them, then retry closeout"
                )


def series_memory_closeout(contract: WorktreeContract, code_commit: str) -> MemoryCloseoutOutcome:
    """Capture the actual memory output ref beside the exact series code candidate."""

    memory_repo = _memory_repository(contract)
    if _series_branch_tip(contract.code_repo_path, contract.code_work_branch) != code_commit:
        raise RuntimeError(
            f"master {contract.task_id!r}: its code branch {contract.code_work_branch} moved "
            "before the memory candidate was captured; retry closeout so both refs are captured "
            "together"
        )
    memory_commit = _series_branch_tip(memory_repo, contract.memory_work_branch)
    if not memory_commit:
        raise RuntimeError(
            _unresolved_series_branch_detail(
                contract, "memory", "the closeout or checkpoint landing"
            )
        )
    if not is_ancestor(memory_repo, contract.memory_base_commit, memory_commit):
        raise RuntimeError(
            f"master {contract.task_id!r}: its memory branch {contract.memory_work_branch} does "
            f"not descend from the recorded memory base {contract.memory_base_commit}; restore the "
            "branch or correct memory base_commit in its series-contract.md, then retry closeout"
        )
    return MemoryCloseoutOutcome(memory_commit=memory_commit)
