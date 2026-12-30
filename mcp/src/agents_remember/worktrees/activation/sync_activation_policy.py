"""Pure, zero-IO policy core for atomic-series sync cancellation, adopted-merge admission, and lag summaries.

Every decision here is total over finite typed observations with no Git, filesystem, Pydantic,
or application-layer imports, so production callers and formal verification proofs share one
single source of truth.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class ActivationState(StrEnum):
    """Observed per-contract atomic-series activation state."""

    VACANT = "vacant"
    RECONCILING = "reconciling"
    ACTIVE = "active"
    UNREADABLE = "unreadable"


class CancelSyncResultState(StrEnum):
    """Closed vocabulary of sync outcomes relevant to series cancel release."""

    SYNC_CANCELLED = "sync-cancelled"
    SYNC_CANCELLED_NO_AUTHORITY = "sync-cancelled-no-authority"
    SYNC_RESOLUTION_NOT_ACTIVE = "sync-resolution-not-active"
    SYNC_ALREADY_COMPLETED = "sync-already-completed"
    OTHER = "other"


class SeriesCancelReleaseAction(StrEnum):
    """Whether cancelling a series sync may transition ``reconciling -> vacant``."""

    RELEASE_TO_VACANT = "release-to-vacant"
    KEEP_STATE = "keep-state"


class SyncSideKind(StrEnum):
    """Managed sync repository leg."""

    CODE = "code"
    MEMORY = "memory"


class SyncPlanKind(StrEnum):
    """Admitted per-side sync plan."""

    ALREADY_CURRENT = "already-current"
    FAST_FORWARD = "fast-forward"
    MERGE = "merge"
    SKIP = "skip"


class AdoptedMergeAdmission(StrEnum):
    """Outcome of validating an already-committed sync merge before adopting it."""

    ADMIT_COMPLETED = "admit-completed"
    REFUSE_PARENT_MISMATCH = "refuse-parent-mismatch"
    REFUSE_MEMORY_TRACKED_LEDGER = "refuse-memory-tracked-ledger"
    REFUSE_MEMORY_CONFLICT_MARKERS = "refuse-memory-conflict-markers"
    REFUSE_MEMORY_VALIDATION = "refuse-memory-validation"
    REFUSE_CODE_COMMIT_CHECK = "refuse-code-commit-check"


class IncompleteSeriesLag(StrEnum):
    """Which contract base leg(s) lag the current official source pair."""

    NONE = "none"
    CODE_ONLY = "code-only"
    MEMORY_ONLY = "memory-only"
    BOTH = "both"


@dataclass(frozen=True)
class SeriesCancelReleaseObservation:
    """Observed activation, ownership, sync result, and safety facts for series cancel release."""

    activation_state: ActivationState
    exact_selected_owner: bool
    sync_result_state: CancelSyncResultState
    has_active_transaction: bool
    has_active_pins: bool
    has_orphaned_work: bool
    has_unresolved_conflict: bool


@dataclass(frozen=True)
class AdoptedMergeObservation:
    """Observed commit-provenance and validation facts for adopting an existing sync commit."""

    side: SyncSideKind
    plan: SyncPlanKind
    parents_match_admitted: bool
    memory_validator_passed: bool
    memory_has_tracked_ledger: bool
    memory_has_conflict_markers: bool
    code_commit_check_verified: bool
    hooks_runnable: bool


@dataclass(frozen=True)
class IncompleteSeriesObservation:
    """Observed contract-base lag facts for formatting an incomplete series summary."""

    code_base_lags: bool
    external_memory: bool
    memory_base_lags: bool
    sync_source_repository_default: bool = False


_RELEASABLE_CANCEL_STATES: frozenset[CancelSyncResultState] = frozenset(
    {
        CancelSyncResultState.SYNC_CANCELLED,
        CancelSyncResultState.SYNC_CANCELLED_NO_AUTHORITY,
        CancelSyncResultState.SYNC_RESOLUTION_NOT_ACTIVE,
        CancelSyncResultState.SYNC_ALREADY_COMPLETED,
    }
)


def activation_state_from_str(value: str) -> ActivationState:
    """Map a raw activation state string into :class:`ActivationState` (fail-closed)."""

    if value == ActivationState.VACANT:
        return ActivationState.VACANT
    if value == ActivationState.RECONCILING:
        return ActivationState.RECONCILING
    if value == ActivationState.ACTIVE:
        return ActivationState.ACTIVE
    return ActivationState.UNREADABLE


def cancel_sync_result_state_from_str(value: str) -> CancelSyncResultState:
    """Map a raw sync response state string into :class:`CancelSyncResultState`."""

    if value == CancelSyncResultState.SYNC_CANCELLED:
        return CancelSyncResultState.SYNC_CANCELLED
    if value == CancelSyncResultState.SYNC_CANCELLED_NO_AUTHORITY:
        return CancelSyncResultState.SYNC_CANCELLED_NO_AUTHORITY
    if value == CancelSyncResultState.SYNC_RESOLUTION_NOT_ACTIVE:
        return CancelSyncResultState.SYNC_RESOLUTION_NOT_ACTIVE
    if value == CancelSyncResultState.SYNC_ALREADY_COMPLETED:
        return CancelSyncResultState.SYNC_ALREADY_COMPLETED
    return CancelSyncResultState.OTHER


def sync_side_kind_from_str(value: str) -> SyncSideKind:
    """Map a raw sync side name into :class:`SyncSideKind`."""

    if value == SyncSideKind.MEMORY:
        return SyncSideKind.MEMORY
    return SyncSideKind.CODE


def sync_plan_kind_from_str(value: str) -> SyncPlanKind:
    """Map a raw sync plan name into :class:`SyncPlanKind`."""

    if value == SyncPlanKind.ALREADY_CURRENT:
        return SyncPlanKind.ALREADY_CURRENT
    if value == SyncPlanKind.FAST_FORWARD:
        return SyncPlanKind.FAST_FORWARD
    if value == SyncPlanKind.SKIP:
        return SyncPlanKind.SKIP
    return SyncPlanKind.MERGE


def evaluate_series_cancel_release(
    obs: SeriesCancelReleaseObservation,
) -> SeriesCancelReleaseAction:
    """Decide whether a series cancel may release ``reconciling -> vacant``.

    Releases ONLY when the addressed contract is currently ``reconciling``, the caller matches the
    exact selected owner, the sync outcome is one of the four settled cancel/absent/prior-completed
    states, and zero active transaction, pinned authority refs, orphaned work, or unresolved
    conflicts remain.
    """

    if obs.activation_state is not ActivationState.RECONCILING:
        return SeriesCancelReleaseAction.KEEP_STATE
    if not obs.exact_selected_owner:
        return SeriesCancelReleaseAction.KEEP_STATE
    if obs.sync_result_state not in _RELEASABLE_CANCEL_STATES:
        return SeriesCancelReleaseAction.KEEP_STATE
    if (
        obs.has_active_transaction
        or obs.has_active_pins
        or obs.has_orphaned_work
        or obs.has_unresolved_conflict
    ):
        return SeriesCancelReleaseAction.KEEP_STATE
    return SeriesCancelReleaseAction.RELEASE_TO_VACANT


def _evaluate_adopted_memory_merge(obs: AdoptedMergeObservation) -> AdoptedMergeAdmission:
    if obs.memory_has_tracked_ledger:
        return AdoptedMergeAdmission.REFUSE_MEMORY_TRACKED_LEDGER
    if obs.memory_has_conflict_markers:
        return AdoptedMergeAdmission.REFUSE_MEMORY_CONFLICT_MARKERS
    if not obs.memory_validator_passed:
        return AdoptedMergeAdmission.REFUSE_MEMORY_VALIDATION
    return AdoptedMergeAdmission.ADMIT_COMPLETED


def evaluate_adopted_merge_admission(
    obs: AdoptedMergeObservation,
) -> AdoptedMergeAdmission:
    """Decide whether an already-committed sync head may be adopted as ``completed``.

    For ``memory`` merges, refuses adoption whenever parents mismatch, ``memory.md`` is tracked in
    the committed tree, conflict markers or open crossing history remain, or the knowledge
    validator fails. For ``memory`` fast-forwards, refuses whenever the validator fails. For
    ``code`` merges, refuses whenever repository pre-commit hooks are runnable and the committed
    tree lacks verified commit-check provenance.
    """

    if not obs.parents_match_admitted:
        return AdoptedMergeAdmission.REFUSE_PARENT_MISMATCH
    if obs.side is SyncSideKind.MEMORY and obs.plan is SyncPlanKind.MERGE:
        return _evaluate_adopted_memory_merge(obs)
    if (
        obs.side is SyncSideKind.MEMORY
        and obs.plan is SyncPlanKind.FAST_FORWARD
        and not obs.memory_validator_passed
    ):
        return AdoptedMergeAdmission.REFUSE_MEMORY_VALIDATION
    if (
        obs.side is SyncSideKind.CODE
        and obs.plan is SyncPlanKind.MERGE
        and obs.hooks_runnable
        and not obs.code_commit_check_verified
    ):
        return AdoptedMergeAdmission.REFUSE_CODE_COMMIT_CHECK
    return AdoptedMergeAdmission.ADMIT_COMPLETED


def can_clear_validation_refusal(obs: AdoptedMergeObservation) -> bool:
    """Whether adopting this committed memory result is permitted to clear ``validationRefusal``."""

    return (
        obs.side is SyncSideKind.MEMORY
        and evaluate_adopted_merge_admission(obs) is AdoptedMergeAdmission.ADMIT_COMPLETED
    )


def classify_incomplete_series_lag(obs: IncompleteSeriesObservation) -> IncompleteSeriesLag:
    """Classify which recorded contract base leg(s) still lag the current official source pair."""

    memory_lags = obs.external_memory and obs.memory_base_lags
    if obs.code_base_lags and memory_lags:
        return IncompleteSeriesLag.BOTH
    if obs.code_base_lags:
        return IncompleteSeriesLag.CODE_ONLY
    if memory_lags:
        return IncompleteSeriesLag.MEMORY_ONLY
    return IncompleteSeriesLag.NONE


def format_incomplete_series_summary(obs: IncompleteSeriesObservation) -> str:
    """Format an operator-legible summary naming the exact lagging contract base leg(s).

    Preserves two-pass ``sync_source="repository-default"`` semantics (which leave the contract's
    recorded base pair unchanged) and directs the caller to run the returned ``nextArgs`` without
    ``sync_source``.
    """

    lag = classify_incomplete_series_lag(obs)
    if lag is IncompleteSeriesLag.NONE:
        return "The contract's recorded base pair already matches the current official source pair."
    if lag is IncompleteSeriesLag.BOTH:
        legs = "code and external-memory bases"
        follow_up = "the returned nextArgs worktree_sync call without sync_source (including memory_sync_choice='merge-memory')"
    elif lag is IncompleteSeriesLag.CODE_ONLY:
        legs = "code base"
        follow_up = "the returned nextArgs worktree_sync call without sync_source"
    else:
        legs = "external-memory base"
        follow_up = "the returned nextArgs worktree_sync call without sync_source (including memory_sync_choice='merge-memory')"
    default_note = (
        " A sync_source='repository-default' pass leaves the contract's recorded base pair unchanged by design."
        if obs.sync_source_repository_default
        else ""
    )
    return (
        f"The sync pass completed without bringing the exact {legs} current.{default_note} "
        f"The atomic master remains selected and reconciling; run {follow_up} to align the "
        f"contract's {legs} before implementation exposure."
    )
