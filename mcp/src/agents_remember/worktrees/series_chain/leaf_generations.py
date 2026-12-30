"""Fail-closed archive-chain reconstruction of verified landed leaf generations.

Reconstructs prior completed leaf landing generations from the existing SHA-256-chained
``LifecycleEnclosureLocator -> TerminalEnclosureArchive`` predecessor graph without adding
mutable contract fields. Raw archive text is dropped immediately after extracting the parsed
``WorktreeContract`` and optional per-side ``(B, H)`` integration authority ranges.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from agents_remember.models.lifecycles.enclosure import (
    LifecycleEnclosureLocator,
    TerminalEnclosureArchive,
    TerminalEnclosurePredecessor,
)
from agents_remember.worktrees.integration.lifecycle.lifecycle_operation_binding import (
    confined_contract_path,
    locator_id,
    verify_live_locator_binding,
)
from agents_remember.worktrees.integration.lifecycle.lifecycle_operation_location import (
    inspect_lifecycle_operation_locator,
)
from agents_remember.worktrees.integration.lifecycle.lifecycle_operation_location_errors import (
    LifecycleOperationLocationError,
)
from agents_remember.worktrees.modules.git import (
    is_ancestor,
    repository_identity,
    require_ancestor,
    require_readable_commit,
)
from agents_remember.worktrees.queue.closeout_queue import CloseoutQueueError
from agents_remember.worktrees.series_chain.archive_verification import (
    AuthorityRange,
    ExpansionTips,
    GenerationKey,
    LeafWalkContext,
    extract_archive_authority_ranges,
    has_missing_locator_successor_markers,
    load_and_verify_predecessor_hop,
    load_verified_terminal_authority,
)
from agents_remember.worktrees.series_chain.policy import (
    ExpansionRefusalReason,
    HopDisposition,
    HopObservation,
    LiveLeafObservation,
    LocatorObservationKind,
    classify_archived_hop,
    decide_live_leaf_entry,
)
from agents_remember.worktrees.task_resolver import leaf_enclosure_path
from agents_remember.worktrees.worktree_contract import ContractError, WorktreeContract


@dataclass(frozen=True)
class LandedLeafGeneration:
    """One verified landed generation of a canonical atomic leaf (no raw archive text held)."""

    key: GenerationKey
    leaf_id: str
    contract: WorktreeContract
    is_live: bool
    publication_request_id: str = ""
    code_authority_range: AuthorityRange | None = None
    memory_authority_range: AuthorityRange | None = None
    authority_from_archive: bool = False

    @property
    def display_id(self) -> str:
        return self.key.display()

    def authority_range(self, side: str) -> AuthorityRange | None:
        if side == "code":
            return self.code_authority_range
        if side == "memory":
            return self.memory_authority_range
        return None


@dataclass(frozen=True)
class _GitHopCheck:
    commits_readable: bool
    code_on_tip: bool
    memory_on_tip: bool
    base_to_integrated_valid: bool
    detail: str = ""


def memory_repository(series: WorktreeContract) -> Path:
    """The external memory repository the contract names; its absence is a contract-cell error."""

    if series.memory_repo_path is None:
        raise RuntimeError(
            f"master {series.task_id!r} uses external memory but its contract "
            f"{series.contract_path} has no memory repo_path; set memory.repo_path there and retry"
        )
    return series.memory_repo_path


def same_repository(left: Path, right: Path) -> bool:
    """Whether two checkout/worktree paths address the same Git common object store."""

    left_identity = repository_identity(left)
    right_identity = repository_identity(right)
    return left_identity is not None and left_identity == right_identity


def atomic_leaf_code_metadata_matches(series: WorktreeContract, leaf: WorktreeContract) -> bool:
    """Check metadata-level code landing identity before running Git ancestry queries."""

    code_commit = leaf.integrated_code_commit
    parent_path = leaf.parent_contract_path.resolve() if leaf.parent_contract_path else None
    found = (
        leaf.repo_name,
        leaf.coordination_root.resolve(),
        leaf.task_root.resolve(),
        leaf.contract_path.resolve(),
        parent_path,
        leaf.memory_mode,
        leaf.integration_status,
        leaf.code_source_branch,
        code_commit,
    )
    expected = (
        series.repo_name,
        series.coordination_root.resolve(),
        series.task_root.resolve(),
        leaf_enclosure_path(series.task_root, leaf.leaf_id).resolve(),
        series.contract_path.resolve(),
        series.memory_mode,
        "completed",
        series.code_work_branch,
        leaf.code_commit,
    )
    return (
        bool(code_commit)
        and bool(leaf.code_base_commit)
        and found == expected
        and same_repository(leaf.code_repo_path, series.code_repo_path)
    )


def atomic_leaf_memory_metadata_matches(series: WorktreeContract, leaf: WorktreeContract) -> bool:
    """Check metadata-level external-memory landing identity before running Git ancestry."""

    memory_commit = leaf.integrated_memory_content_commit
    if leaf.memory_repo_path is None or series.memory_repo_path is None:
        return False
    return (
        bool(memory_commit)
        and bool(leaf.memory_base_commit)
        and leaf.memory_mode == "external"
        and leaf.memory_source_branch == series.memory_work_branch
        and memory_commit == leaf.memory_content_commit
        and same_repository(leaf.memory_repo_path, series.memory_repo_path)
    )


def atomic_leaf_code_matches(series: WorktreeContract, leaf: WorktreeContract) -> bool:
    """Whether a leaf's code leg matches the master series and descends from its recorded base."""

    return atomic_leaf_code_metadata_matches(series, leaf) and is_ancestor(
        series.code_repo_path, leaf.code_base_commit, leaf.integrated_code_commit
    )


def atomic_leaf_memory_matches(series: WorktreeContract, leaf: WorktreeContract) -> bool:
    """Whether a leaf's external-memory leg matches the master series and descends from base."""

    if not atomic_leaf_memory_metadata_matches(series, leaf):
        return False
    assert series.memory_repo_path is not None
    return is_ancestor(
        series.memory_repo_path,
        leaf.memory_base_commit,
        leaf.integrated_memory_content_commit,
    )


def leaf_landed(series: WorktreeContract, leaf: WorktreeContract) -> bool:
    """Whether a leaf enclosure records a consistent landed pair bound to this master."""

    if not atomic_leaf_code_matches(series, leaf):
        return False
    return series.memory_mode != "external" or atomic_leaf_memory_matches(series, leaf)


def _metadata_binding_matches(series: WorktreeContract, leaf: WorktreeContract) -> bool:
    if not atomic_leaf_code_metadata_matches(series, leaf):
        return False
    return series.memory_mode != "external" or atomic_leaf_memory_metadata_matches(series, leaf)


def _require_oid_readable(repo: Path, oid: str, *, label: str, side: str) -> None:
    require_readable_commit(repo, f"{oid}^{{commit}}", what=f"leaf {label} {side} commit")


def _require_hop_commits_readable(
    series: WorktreeContract,
    contract: WorktreeContract,
    *,
    label: str,
) -> None:
    _require_oid_readable(
        series.code_repo_path, contract.code_base_commit, label=label, side="code base"
    )
    _require_oid_readable(
        series.code_repo_path,
        contract.integrated_code_commit,
        label=label,
        side="integrated code",
    )
    if series.memory_mode != "external":
        return
    mem_repo = memory_repository(series)
    _require_oid_readable(mem_repo, contract.memory_base_commit, label=label, side="memory base")
    _require_oid_readable(
        mem_repo,
        contract.integrated_memory_content_commit,
        label=label,
        side="integrated memory",
    )


def _check_hop_base_to_integrated(
    series: WorktreeContract,
    contract: WorktreeContract,
    *,
    label: str,
) -> bool:
    code_ok = require_ancestor(
        series.code_repo_path,
        contract.code_base_commit,
        contract.integrated_code_commit,
        what=f"leaf {label} code base {contract.code_base_commit}",
    )
    if not code_ok or series.memory_mode != "external":
        return code_ok
    return require_ancestor(
        memory_repository(series),
        contract.memory_base_commit,
        contract.integrated_memory_content_commit,
        what=f"leaf {label} memory base {contract.memory_base_commit}",
    )


def leaf_landed_strict(series: WorktreeContract, leaf: WorktreeContract) -> bool:
    """Strict landed check: fails closed on missing/GC'd commit OIDs for completed leaves."""

    if not _metadata_binding_matches(series, leaf):
        return False
    label = leaf.leaf_id or leaf.contract_path.name
    try:
        _require_hop_commits_readable(series, leaf, label=label)
        return _check_hop_base_to_integrated(series, leaf, label=label)
    except RuntimeError as error:
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"master {series.task_id!r}: completed leaf generation {label!r} references an "
            f"unreadable or missing commit object ({error}); restore the commit history before "
            "retrying",
        ) from error


def _check_completed_hop_git(
    series: WorktreeContract,
    contract: WorktreeContract,
    *,
    tips: ExpansionTips,
    label: str,
) -> _GitHopCheck:
    """Run strict Git readability, tip-ancestry, and base->integrated checks on a cleanup hop."""

    try:
        _require_hop_commits_readable(series, contract, label=label)
        code_on_tip = require_ancestor(
            series.code_repo_path,
            contract.integrated_code_commit,
            tips.code_tip,
            what=f"leaf {label} code commit {contract.integrated_code_commit} on tip {tips.code_tip}",
        )
        if series.memory_mode == "external":
            mem_on_tip = require_ancestor(
                memory_repository(series),
                contract.integrated_memory_content_commit,
                tips.memory_tip,
                what=(
                    f"leaf {label} memory commit {contract.integrated_memory_content_commit} "
                    f"on tip {tips.memory_tip}"
                ),
            )
        else:
            mem_on_tip = code_on_tip
        base_ok = (
            _check_hop_base_to_integrated(series, contract, label=label)
            if code_on_tip and mem_on_tip
            else True
        )
    except RuntimeError as error:
        return _GitHopCheck(
            commits_readable=False,
            code_on_tip=False,
            memory_on_tip=False,
            base_to_integrated_valid=False,
            detail=str(error),
        )
    return _GitHopCheck(
        commits_readable=True,
        code_on_tip=code_on_tip,
        memory_on_tip=mem_on_tip,
        base_to_integrated_valid=base_ok,
    )


def _build_verified_hop_observation(
    ctx: LeafWalkContext,
    archive: TerminalEnclosureArchive,
    archived_contract: WorktreeContract,
    *,
    label: str,
) -> tuple[HopObservation, str]:
    is_cleanup = archive.cleanupOperation == "worktree_cleanup"
    completed = archived_contract.integration_status == "completed"
    if not (is_cleanup and completed):
        return (
            HopObservation(
                cycle_detected=False,
                crypto_and_identity_valid=True,
                is_worktree_cleanup=is_cleanup,
                integration_completed=completed,
                metadata_binding_valid=True,
                commits_readable=True,
                code_on_tip=False,
                memory_on_tip=False,
                base_to_integrated_valid=True,
            ),
            "",
        )
    if not _metadata_binding_matches(ctx.series, archived_contract):
        return (
            HopObservation(
                cycle_detected=False,
                crypto_and_identity_valid=True,
                is_worktree_cleanup=True,
                integration_completed=True,
                metadata_binding_valid=False,
                commits_readable=True,
                code_on_tip=False,
                memory_on_tip=False,
                base_to_integrated_valid=False,
            ),
            (
                f"archived generation {label!r} records completed worktree_cleanup but its "
                "contract metadata contradicts this master series binding or commit cells"
            ),
        )
    git_check = _check_completed_hop_git(ctx.series, archived_contract, tips=ctx.tips, label=label)
    return (
        HopObservation(
            cycle_detected=False,
            crypto_and_identity_valid=True,
            is_worktree_cleanup=True,
            integration_completed=True,
            metadata_binding_valid=True,
            commits_readable=git_check.commits_readable,
            code_on_tip=git_check.code_on_tip,
            memory_on_tip=git_check.memory_on_tip,
            base_to_integrated_valid=git_check.base_to_integrated_valid,
        ),
        git_check.detail,
    )


def _hop_refusal_error(
    series: WorktreeContract,
    label: str,
    reason: ExpansionRefusalReason,
    detail: str,
) -> CloseoutQueueError:
    if reason is ExpansionRefusalReason.SPLIT_BRAIN_ANCESTRY:
        msg = (
            f"master {series.task_id!r}: archived generation {label!r} has split-brain tip "
            "ancestry (only one of its code or external-memory commits lies on the judged tip); "
            "repair the branch alignment before retrying"
        )
    elif reason is ExpansionRefusalReason.COMMIT_UNREADABLE:
        msg = (
            f"master {series.task_id!r}: archived generation {label!r} references an unreadable "
            f"or missing commit object ({detail}); restore the commit history before retrying"
        )
    elif reason is ExpansionRefusalReason.HOP_CYCLE:
        msg = (
            f"master {series.task_id!r}: archived generation {label!r} forms a predecessor cycle "
            f"({detail}); repair the terminal archive chain before retrying"
        )
    elif detail:
        msg = f"master {series.task_id!r}: archived generation {label!r} failed verification ({detail})"
    else:
        msg = (
            f"master {series.task_id!r}: archived generation {label!r} failed verification "
            f"({reason.value})"
        )
    return CloseoutQueueError("atomic-series-leaf-chain-invalid", msg)


def _failed_hop_observation(*, cycle: bool) -> HopObservation:
    return HopObservation(
        cycle_detected=cycle,
        crypto_and_identity_valid=False,
        is_worktree_cleanup=False,
        integration_completed=False,
        metadata_binding_valid=False,
        commits_readable=False,
        code_on_tip=False,
        memory_on_tip=False,
        base_to_integrated_valid=False,
    )


def _process_predecessor_hop(
    ctx: LeafWalkContext,
    link: TerminalEnclosurePredecessor,
    seen_pub_ids: set[str],
) -> tuple[LandedLeafGeneration | None, TerminalEnclosurePredecessor | None]:
    pub_id = link.publicationRequestId
    key = GenerationKey(leaf_id=ctx.leaf.leaf_id, generation_id=pub_id)
    label = key.display()
    if pub_id in seen_pub_ids:
        decision = classify_archived_hop(_failed_hop_observation(cycle=True))
        assert decision.refusal is not None
        raise _hop_refusal_error(
            ctx.series, label, decision.refusal, f"duplicate publicationRequestId {pub_id}"
        )
    seen_pub_ids.add(pub_id)
    try:
        archive, archived_contract = load_and_verify_predecessor_hop(ctx, link)
    except (
        LifecycleOperationLocationError,
        ValidationError,
        ContractError,
        OSError,
        UnicodeError,
        ValueError,
    ) as error:
        decision = classify_archived_hop(_failed_hop_observation(cycle=False))
        assert decision.refusal is not None
        raise _hop_refusal_error(
            ctx.series, label, decision.refusal, f"{type(error).__name__}: {error}"
        ) from error
    obs, detail = _build_verified_hop_observation(ctx, archive, archived_contract, label=label)
    decision = classify_archived_hop(obs)
    if decision.disposition is HopDisposition.REFUSE:
        assert decision.refusal is not None
        raise _hop_refusal_error(ctx.series, label, decision.refusal, detail)
    next_link = archive.manifest.predecessorTerminal
    if decision.disposition is not HopDisposition.ADMIT:
        return None, next_link
    code_auth, mem_auth = extract_archive_authority_ranges(ctx.series, archive, key)
    return (
        LandedLeafGeneration(
            key=key,
            leaf_id=ctx.leaf.leaf_id,
            contract=archived_contract,
            is_live=False,
            publication_request_id=pub_id,
            code_authority_range=code_auth,
            memory_authority_range=mem_auth,
            authority_from_archive=True,
        ),
        next_link,
    )


def _resolve_terminal_live_entry(
    ctx: LeafWalkContext,
    locator: LifecycleEnclosureLocator,
    *,
    require_all: bool,
    live_landed: bool,
) -> tuple[list[LandedLeafGeneration], TerminalEnclosurePredecessor | None]:
    """Handle State A (reopen-reset) and State C (terminal-archived live) entry points."""

    reopened = ctx.leaf.cleanup == "reopened"
    authority = load_verified_terminal_authority(ctx, locator, reopened=reopened)
    state_a_key = GenerationKey(
        leaf_id=ctx.leaf.leaf_id, generation_id=locator.publicationRequestId
    )
    state_a_obs: HopObservation | None = None
    state_a_detail = ""
    if reopened:
        state_a_obs, state_a_detail = _build_verified_hop_observation(
            ctx, authority.archive, authority.archived_contract, label=state_a_key.display()
        )
    entry = decide_live_leaf_entry(
        LiveLeafObservation(
            require_all=require_all,
            live_landed=live_landed,
            live_is_reopened=reopened,
            locator_kind=LocatorObservationKind.TERMINAL_ARCHIVED,
            has_successor_markers=False,
            live_locator_identity_valid=True,
            terminal_authority_valid=True,
            state_a_hop=state_a_obs,
        )
    )
    if entry.refusal is not None:
        raise _hop_refusal_error(ctx.series, state_a_key.display(), entry.refusal, state_a_detail)
    next_link = (
        authority.archive.manifest.predecessorTerminal if reopened else locator.predecessorTerminal
    )
    emitted: list[LandedLeafGeneration] = []
    if entry.admit_state_a:
        code_auth, mem_auth = extract_archive_authority_ranges(
            ctx.series, authority.archive, state_a_key
        )
        emitted.append(
            LandedLeafGeneration(
                key=state_a_key,
                leaf_id=ctx.leaf.leaf_id,
                contract=authority.archived_contract,
                is_live=False,
                publication_request_id=locator.publicationRequestId,
                code_authority_range=code_auth,
                memory_authority_range=mem_auth,
                authority_from_archive=True,
            )
        )
    elif entry.admit_live:
        live_key = GenerationKey(leaf_id=ctx.leaf.leaf_id, generation_id="live")
        code_auth, mem_auth = extract_archive_authority_ranges(
            ctx.series, authority.archive, live_key
        )
        emitted.append(
            LandedLeafGeneration(
                key=live_key,
                leaf_id=ctx.leaf.leaf_id,
                contract=ctx.leaf,
                is_live=True,
                publication_request_id=locator.publicationRequestId,
                code_authority_range=code_auth,
                memory_authority_range=mem_auth,
                authority_from_archive=True,
            )
        )
    return emitted, next_link


def _resolve_addressable_live_entry(
    ctx: LeafWalkContext,
    locator: LifecycleEnclosureLocator,
    *,
    require_all: bool,
    live_landed: bool,
) -> tuple[list[LandedLeafGeneration], TerminalEnclosurePredecessor | None]:
    identity_ok = True
    identity_error = ""
    try:
        verify_live_locator_binding(ctx.coordination_root, ctx.leaf, locator)
    except LifecycleOperationLocationError as error:
        identity_ok = False
        identity_error = str(error)
    entry = decide_live_leaf_entry(
        LiveLeafObservation(
            require_all=require_all,
            live_landed=live_landed,
            live_is_reopened=ctx.leaf.cleanup == "reopened",
            locator_kind=LocatorObservationKind.ADDRESSABLE,
            has_successor_markers=False,
            live_locator_identity_valid=identity_ok,
            terminal_authority_valid=False,
        )
    )
    if entry.refusal is not None:
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"master {ctx.series.task_id!r}: leaf {ctx.leaf.leaf_id!r} live locator identity "
            f"verification failed ({identity_error or entry.refusal.value})",
        )
    emitted: list[LandedLeafGeneration] = []
    if entry.admit_live:
        emitted.append(
            LandedLeafGeneration(
                key=GenerationKey(leaf_id=ctx.leaf.leaf_id, generation_id="live"),
                leaf_id=ctx.leaf.leaf_id,
                contract=ctx.leaf,
                is_live=True,
                publication_request_id=locator.publicationRequestId,
            )
        )
    return emitted, locator.predecessorTerminal


def _resolve_missing_locator_entry(
    series: WorktreeContract,
    leaf: WorktreeContract,
    *,
    require_all: bool,
    live_is_landed: bool,
) -> list[LandedLeafGeneration]:
    entry = decide_live_leaf_entry(
        LiveLeafObservation(
            require_all=require_all,
            live_landed=live_is_landed,
            live_is_reopened=leaf.cleanup == "reopened",
            locator_kind=LocatorObservationKind.MISSING,
            has_successor_markers=has_missing_locator_successor_markers(leaf),
            live_locator_identity_valid=False,
            terminal_authority_valid=False,
        )
    )
    if entry.refusal is not None:
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"master {series.task_id!r}: leaf {leaf.leaf_id!r} is missing its canonical "
            f"enclosure locator ({entry.refusal.value}); restore locator authority before retry",
        )
    if not entry.admit_live:
        return []
    return [
        LandedLeafGeneration(
            key=GenerationKey(leaf_id=leaf.leaf_id, generation_id="live"),
            leaf_id=leaf.leaf_id,
            contract=leaf,
            is_live=True,
        )
    ]


def _expand_one_leaf(
    series: WorktreeContract,
    leaf: WorktreeContract,
    *,
    tips: ExpansionTips,
    require_all: bool,
) -> list[LandedLeafGeneration]:
    series_contract = series.contract_path.resolve(strict=False)
    leaf_contract = leaf.contract_path.resolve(strict=False)
    if leaf.kind != "leaf" or leaf_contract == series_contract:
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"master {series.task_id!r}: refusing to expand non-leaf contract {leaf.contract_path}",
        )
    live_is_landed = leaf_landed_strict(series, leaf)
    if require_all and not live_is_landed:
        raise CloseoutQueueError(
            "atomic-series-leaf-not-landed",
            f"master {series.task_id!r}: leaf {leaf.leaf_id!r} has not landed on the master's "
            "line; land its enclosure with worktree_integrate before the final landing, then retry",
        )
    coordination_root = series.coordination_root.resolve(strict=False)
    try:
        confined = confined_contract_path(coordination_root, leaf.contract_path)
    except LifecycleOperationLocationError as error:
        raise CloseoutQueueError(
            "atomic-series-leaf-contract-unreadable",
            f"master {series.task_id!r}: leaf {leaf.leaf_id!r} contract path is not confined "
            f"({error})",
        ) from error
    observation = inspect_lifecycle_operation_locator(coordination_root, confined)
    kind = LocatorObservationKind(observation.state)
    if kind is LocatorObservationKind.UNREADABLE:
        raise CloseoutQueueError(
            "atomic-series-leaf-contract-unreadable",
            f"master {series.task_id!r}: leaf {leaf.leaf_id!r} enclosure locator is unreadable "
            f"({observation.status or 'unreadable'}: {observation.detail or observation.path})",
        )
    if kind is LocatorObservationKind.MISSING:
        return _resolve_missing_locator_entry(
            series, leaf, require_all=require_all, live_is_landed=live_is_landed
        )
    if kind in {LocatorObservationKind.RESERVED, LocatorObservationKind.MANIFEST_PROVEN}:
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"master {series.task_id!r}: leaf {leaf.leaf_id!r} has incomplete enclosure "
            f"publication state {kind.value!r}; finish or abandon worktree_start before retry",
        )
    assert observation.locator is not None
    locator = observation.locator
    ctx = LeafWalkContext(
        series=series,
        leaf=leaf,
        coordination_root=coordination_root,
        confined_contract=confined,
        expected_locator_id=locator_id(confined),
        tips=tips,
    )
    if kind is LocatorObservationKind.ADDRESSABLE:
        generations, next_link = _resolve_addressable_live_entry(
            ctx, locator, require_all=require_all, live_landed=live_is_landed
        )
    else:
        generations, next_link = _resolve_terminal_live_entry(
            ctx, locator, require_all=require_all, live_landed=live_is_landed
        )
    seen_pub_ids = {locator.publicationRequestId}
    while next_link is not None:
        hop_gen, next_link = _process_predecessor_hop(ctx, next_link, seen_pub_ids)
        if hop_gen is not None:
            generations.append(hop_gen)
    return generations


def expand_landed_leaf_generations(
    series: WorktreeContract,
    contracts: Mapping[str, WorktreeContract],
    *,
    tips: ExpansionTips,
    require_all: bool,
) -> dict[GenerationKey, LandedLeafGeneration]:
    """Expand canonical leaves into all verified on-tip landed generations without a hop cap."""

    if series.kind != "series":
        raise RuntimeError("atomic series generation expansion requires a series contract")
    expanded: dict[GenerationKey, LandedLeafGeneration] = {}
    for leaf_id in sorted(contracts):
        leaf = contracts[leaf_id]
        for generation in _expand_one_leaf(series, leaf, tips=tips, require_all=require_all):
            expanded[generation.key] = generation
    return expanded
