"""Pure, zero-IO decision core for multi-generation leaf chain proof and cutoff partitioning.

Every policy decision here is total over typed finite observations with no filesystem,
Git, or Pydantic I/O, so production chain reconstruction and formal verification proofs
share one single source of truth.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum


class LocatorObservationKind(StrEnum):
    """Exact locator state observed at the canonical control-plane address."""

    MISSING = "missing"
    UNREADABLE = "unreadable"
    RESERVED = "reserved"
    MANIFEST_PROVEN = "manifest-proven"
    ADDRESSABLE = "addressable"
    TERMINAL_ARCHIVED = "terminal-archived"


class AuthoritySource(StrEnum):
    """Where pull-request publication authority may be read for a generation."""

    LIVE_OR_ARCHIVE = "live-or-archive"
    ARCHIVE_ONLY = "archive-only"


class ExpansionRefusalReason(StrEnum):
    """Typed fail-closed refusal reasons for leaf-generation expansion."""

    LIVE_NOT_LANDED = "live-not-landed"
    LOCATOR_MISSING_ON_REOPEN = "locator-missing-on-reopen"
    LOCATOR_MISSING_WITH_SUCCESSOR_MARKER = "locator-missing-with-successor-marker"
    LOCATOR_UNREADABLE = "locator-unreadable"
    LOCATOR_IDENTITY_MISMATCH = "locator-identity-mismatch"
    INCOMPLETE_PUBLICATION = "incomplete-publication"
    TERMINAL_AUTHORITY_INVALID = "terminal-authority-invalid"
    HOP_CYCLE = "hop-cycle"
    HOP_TAMPERED = "hop-tampered"
    CLEANUP_CONTRACT_MALFORMED = "cleanup-contract-malformed"
    COMMIT_UNREADABLE = "commit-unreadable"
    SPLIT_BRAIN_ANCESTRY = "split-brain-ancestry"


class HopDisposition(StrEnum):
    """Classification of one archived terminal enclosure hop."""

    ADMIT = "admit"
    EXCLUDE_ABANDONED = "exclude-abandoned"
    EXCLUDE_UNLANDED = "exclude-unlanded"
    EXCLUDE_OFF_TIP = "exclude-off-tip"
    REFUSE = "refuse"


@dataclass(frozen=True)
class HopObservation:
    """Pure facts observed for one archived terminal enclosure hop."""

    cycle_detected: bool
    crypto_and_identity_valid: bool
    is_worktree_cleanup: bool
    integration_completed: bool
    metadata_binding_valid: bool
    commits_readable: bool
    code_on_tip: bool
    memory_on_tip: bool
    base_to_integrated_valid: bool


@dataclass(frozen=True)
class LiveLeafObservation:
    """Pure facts observed for one canonical leaf's live contract and locator."""

    require_all: bool
    live_landed: bool
    live_is_reopened: bool
    locator_kind: LocatorObservationKind
    has_successor_markers: bool
    live_locator_identity_valid: bool
    terminal_authority_valid: bool
    state_a_hop: HopObservation | None = None


@dataclass(frozen=True)
class HopDecision:
    """Decision for one archived terminal hop."""

    disposition: HopDisposition
    refusal: ExpansionRefusalReason | None = None


@dataclass(frozen=True)
class LiveEntryDecision:
    """Decision for a canonical leaf's live state and whether predecessor walk proceeds."""

    refusal: ExpansionRefusalReason | None
    admit_live: bool
    admit_state_a: bool
    walk_predecessors: bool
    live_authority_source: AuthoritySource


@dataclass(frozen=True)
class ChainExpansionDecision:
    """Whole-leaf expansion decision over live state plus ordered predecessor hops."""

    refusal: ExpansionRefusalReason | None
    admit_live: bool
    admit_state_a: bool
    admitted_hop_indices: tuple[int, ...]
    live_authority_source: AuthoritySource
    archived_authority_source: AuthoritySource


@dataclass(frozen=True)
class CutoffPrefixIndices:
    """Validated contiguous prefix split indices under a verified cutoff B."""

    historical_indices: tuple[int, ...]
    pending_indices: tuple[int, ...]


def select_authority_source(*, is_live: bool) -> AuthoritySource:
    """Route non-live generations strictly to their own verified archive, never live state."""

    return AuthoritySource.LIVE_OR_ARCHIVE if is_live else AuthoritySource.ARCHIVE_ONLY


def _classify_completed_cleanup_hop(obs: HopObservation) -> HopDecision:
    """Judge a verified completed worktree_cleanup hop against strict Git observations."""

    if not obs.metadata_binding_valid:
        return HopDecision(
            HopDisposition.REFUSE,
            ExpansionRefusalReason.CLEANUP_CONTRACT_MALFORMED,
        )
    if not obs.commits_readable:
        return HopDecision(
            HopDisposition.REFUSE,
            ExpansionRefusalReason.COMMIT_UNREADABLE,
        )
    if obs.code_on_tip != obs.memory_on_tip:
        return HopDecision(
            HopDisposition.REFUSE,
            ExpansionRefusalReason.SPLIT_BRAIN_ANCESTRY,
        )
    if not obs.code_on_tip:
        return HopDecision(HopDisposition.EXCLUDE_OFF_TIP)
    if not obs.base_to_integrated_valid:
        return HopDecision(
            HopDisposition.REFUSE,
            ExpansionRefusalReason.CLEANUP_CONTRACT_MALFORMED,
        )
    return HopDecision(HopDisposition.ADMIT)


def classify_archived_hop(obs: HopObservation) -> HopDecision:
    """Classify one archived hop, evaluating cycle and tamper before any clean-hop skip."""

    if obs.cycle_detected:
        return HopDecision(HopDisposition.REFUSE, ExpansionRefusalReason.HOP_CYCLE)
    if not obs.crypto_and_identity_valid:
        return HopDecision(HopDisposition.REFUSE, ExpansionRefusalReason.HOP_TAMPERED)
    if not obs.is_worktree_cleanup:
        return HopDecision(HopDisposition.EXCLUDE_ABANDONED)
    if not obs.integration_completed:
        return HopDecision(HopDisposition.EXCLUDE_UNLANDED)
    return _classify_completed_cleanup_hop(obs)


def _refused_live_entry(reason: ExpansionRefusalReason) -> LiveEntryDecision:
    return LiveEntryDecision(
        refusal=reason,
        admit_live=False,
        admit_state_a=False,
        walk_predecessors=False,
        live_authority_source=select_authority_source(is_live=True),
    )


def _decide_missing_locator(obs: LiveLeafObservation) -> LiveEntryDecision:
    if obs.live_is_reopened:
        return _refused_live_entry(ExpansionRefusalReason.LOCATOR_MISSING_ON_REOPEN)
    if obs.has_successor_markers:
        return _refused_live_entry(ExpansionRefusalReason.LOCATOR_MISSING_WITH_SUCCESSOR_MARKER)
    return LiveEntryDecision(
        refusal=None,
        admit_live=obs.live_landed,
        admit_state_a=False,
        walk_predecessors=False,
        live_authority_source=select_authority_source(is_live=True),
    )


def _decide_terminal_locator(obs: LiveLeafObservation) -> LiveEntryDecision:
    if not obs.terminal_authority_valid:
        return _refused_live_entry(ExpansionRefusalReason.TERMINAL_AUTHORITY_INVALID)
    if not obs.live_is_reopened:
        return LiveEntryDecision(
            refusal=None,
            admit_live=obs.live_landed,
            admit_state_a=False,
            walk_predecessors=True,
            live_authority_source=select_authority_source(is_live=True),
        )
    if obs.state_a_hop is None:
        return _refused_live_entry(ExpansionRefusalReason.TERMINAL_AUTHORITY_INVALID)
    hop_decision = classify_archived_hop(obs.state_a_hop)
    if hop_decision.disposition is HopDisposition.REFUSE:
        assert hop_decision.refusal is not None
        return _refused_live_entry(hop_decision.refusal)
    return LiveEntryDecision(
        refusal=None,
        admit_live=False,
        admit_state_a=hop_decision.disposition is HopDisposition.ADMIT,
        walk_predecessors=True,
        live_authority_source=select_authority_source(is_live=True),
    )


_STATIC_LOCATOR_REFUSALS: dict[LocatorObservationKind, ExpansionRefusalReason] = {
    LocatorObservationKind.UNREADABLE: ExpansionRefusalReason.LOCATOR_UNREADABLE,
    LocatorObservationKind.RESERVED: ExpansionRefusalReason.INCOMPLETE_PUBLICATION,
    LocatorObservationKind.MANIFEST_PROVEN: ExpansionRefusalReason.INCOMPLETE_PUBLICATION,
}


def _decide_addressable_locator(obs: LiveLeafObservation) -> LiveEntryDecision:
    if obs.live_is_reopened or not obs.live_locator_identity_valid:
        return _refused_live_entry(ExpansionRefusalReason.LOCATOR_IDENTITY_MISMATCH)
    return LiveEntryDecision(
        refusal=None,
        admit_live=obs.live_landed,
        admit_state_a=False,
        walk_predecessors=True,
        live_authority_source=select_authority_source(is_live=True),
    )


def decide_live_leaf_entry(obs: LiveLeafObservation) -> LiveEntryDecision:
    """Apply the strict require_all live gate and State A/B/C/missing locator rules."""

    if obs.require_all and not obs.live_landed:
        return _refused_live_entry(ExpansionRefusalReason.LIVE_NOT_LANDED)
    static_refusal = _STATIC_LOCATOR_REFUSALS.get(obs.locator_kind)
    if static_refusal is not None:
        return _refused_live_entry(static_refusal)
    if obs.locator_kind is LocatorObservationKind.MISSING:
        return _decide_missing_locator(obs)
    if obs.locator_kind is LocatorObservationKind.ADDRESSABLE:
        return _decide_addressable_locator(obs)
    return _decide_terminal_locator(obs)


def evaluate_leaf_expansion(
    live: LiveLeafObservation,
    hops: Sequence[HopObservation],
) -> ChainExpansionDecision:
    """Evaluate a complete finite leaf-generation chain atomically with no partial prefix."""

    live_source = select_authority_source(is_live=True)
    archived_source = select_authority_source(is_live=False)
    entry = decide_live_leaf_entry(live)
    if entry.refusal is not None:
        return ChainExpansionDecision(
            refusal=entry.refusal,
            admit_live=False,
            admit_state_a=False,
            admitted_hop_indices=(),
            live_authority_source=live_source,
            archived_authority_source=archived_source,
        )
    if not entry.walk_predecessors:
        return ChainExpansionDecision(
            refusal=None,
            admit_live=entry.admit_live,
            admit_state_a=entry.admit_state_a,
            admitted_hop_indices=(),
            live_authority_source=live_source,
            archived_authority_source=archived_source,
        )
    admitted: list[int] = []
    for index, hop in enumerate(hops):
        decision = classify_archived_hop(hop)
        if decision.disposition is HopDisposition.REFUSE:
            return ChainExpansionDecision(
                refusal=decision.refusal,
                admit_live=False,
                admit_state_a=False,
                admitted_hop_indices=(),
                live_authority_source=live_source,
                archived_authority_source=archived_source,
            )
        if decision.disposition is HopDisposition.ADMIT:
            admitted.append(index)
    return ChainExpansionDecision(
        refusal=None,
        admit_live=entry.admit_live,
        admit_state_a=entry.admit_state_a,
        admitted_hop_indices=tuple(admitted),
        live_authority_source=live_source,
        archived_authority_source=archived_source,
    )


def partition_cutoff_prefix_indices(
    covered_flags: Sequence[bool],
) -> CutoffPrefixIndices | None:
    """Partition an ordered nonempty sequence into contiguous covered prefix and pending suffix.

    Returns ``None`` if any covered entry follows a pending entry, signaling the caller to
    fail closed to the full historical chain proof.
    """

    historical: list[int] = []
    pending: list[int] = []
    seen_pending = False
    for index, covered in enumerate(covered_flags):
        if covered:
            if seen_pending:
                return None
            historical.append(index)
        else:
            seen_pending = True
            pending.append(index)
    return CutoffPrefixIndices(
        historical_indices=tuple(historical),
        pending_indices=tuple(pending),
    )


def admitted_generation_items[T](
    series_items: Sequence[T],
    generation_items: Sequence[tuple[bool, Sequence[T]]],
) -> tuple[T, ...]:
    """Project admission items solely from the series and admitted generations (non-widening)."""

    collected = list(series_items)
    for admitted, items in generation_items:
        if admitted:
            collected.extend(items)
    return tuple(collected)
