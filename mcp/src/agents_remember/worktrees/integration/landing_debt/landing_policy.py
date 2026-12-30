"""Pure, zero-IO policy core for repeat-checkpoint landing, debt clearing, guidance, and abandon guards.

Every decision here is total over finite typed observations with no Git, filesystem, Pydantic,
or application-layer imports, so production callers and formal verification proofs share one
single source of truth.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class ContractKind(StrEnum):
    """Lifecycle contract kind relevant to landing and abandon guards."""

    SERIES = "series"
    LEAF = "leaf"
    OTHER = "other"


class IntegrationState(StrEnum):
    """Recorded integration status cell on a worktree contract."""

    NOT_STARTED = "not-started"
    CHECKPOINTED = "checkpointed"
    COMPLETED = "completed"
    BLOCKED = "blocked"


class CloseoutState(StrEnum):
    """Recorded closeout status cell on a worktree contract."""

    NOT_STARTED = "not-started"
    COMPLETED = "completed"


class JudgedCodeSource(StrEnum):
    """Which code commit a recorded master landing judges staleness against."""

    INCOMING_LANDED = "incoming-landed"
    CLOSEOUT_RECORDED = "closeout-recorded"
    INTEGRATED_RECORDED = "integrated-recorded"


class CheckpointTransitionAction(StrEnum):
    """Outcome of the early transition guard for ``worktree_record_landing``."""

    PROCEED = "proceed"
    ALREADY_RECORDED_COMPLETED = "already-recorded-completed"
    ALREADY_RECORDED_CHECKPOINTED = "already-recorded-checkpointed"
    REFUSE_NOT_A_SERIES = "refuse-not-a-series"
    REFUSE_MASTER_NOT_COMPLETED = "refuse-master-not-completed"
    REFUSE_NON_MONOTONIC = "refuse-non-monotonic"


class TipContainmentSource(StrEnum):
    """Which commit is stamped as the acknowledged tip in ``partial-landings.json``."""

    WORK_BRANCH_TIP = "work-branch-tip"
    LANDED_COMMIT = "landed-commit"


class AbandonGuardAction(StrEnum):
    """Outcome of the unconditional landed-work abandon guard."""

    ALLOW = "allow"
    REFUSE_SERIES_LANDED = "refuse-series-landed"
    REFUSE_LEAF_LANDED = "refuse-leaf-landed"


class GuidanceCheckpointRoute(StrEnum):
    """Lifecycle guidance routing when a contract carries ``integration_status='checkpointed'``."""

    KEEP_WORKING = "keep-working"
    INTEGRATION_PENDING = "integration-pending"


class CarryoverCommitSource(StrEnum):
    """Which commit pair ``carryover_done`` checks against integration targets."""

    CLOSEOUT_PAIR = "closeout-pair"
    INTEGRATED_OR_CLOSEOUT = "integrated-or-closeout"


class StaleEntriesAction(StrEnum):
    """How a recorded landing updates ``contract.stale_entries``."""

    CLEAR = "clear"
    RECORD = "record"


@dataclass(frozen=True)
class JudgedMasterCodeObservation:
    """Observed contract and Git-ancestry facts for selecting judged master code."""

    checkpoint: bool
    integration_status: IntegrationState
    closeout_status: CloseoutState
    has_closeout_code_commit: bool
    closeout_code_is_ancestor_of_landed: bool
    closeout_code_strictly_past_integrated: bool
    is_external_memory: bool
    closeout_memory_matches_incoming: bool
    has_integrated_code_commit: bool
    integrated_code_is_ancestor_of_landed: bool


@dataclass(frozen=True)
class CheckpointRecordObservation:
    """Observed contract, completion, and per-leg monotonicity facts for ``record_landing``."""

    kind: ContractKind
    integration_status: IntegrationState
    checkpoint: bool
    has_landed_code_commit: bool
    has_landed_memory_commit: bool
    is_external_memory: bool
    same_pair: bool
    is_master_final_completed: bool
    has_prior_integrated_code: bool
    has_prior_integrated_memory: bool
    prior_code_is_ancestor_of_landed: bool
    prior_memory_is_ancestor_of_landed: bool


@dataclass(frozen=True)
class PartialLandingRowObservation:
    """Observed match and tip-containment facts for one ``partial-landings.json`` row."""

    code_tip_matches_row_tip: bool
    memory_tip_matches_row_tip: bool
    code_tip_matches_row_commit: bool
    memory_tip_matches_row_commit: bool
    is_external_memory: bool
    row_code_tip_contained_in_commit: bool
    row_memory_tip_contained_in_commit: bool


@dataclass(frozen=True)
class AbandonGuardObservation:
    """Observed contract kind and integration state for the unconditional abandon guard."""

    kind: ContractKind
    integration_status: IntegrationState
    force: bool = False
    task_status_is_completed: bool = False


@dataclass(frozen=True)
class CheckpointGuidanceObservation:
    """Observed closeout-vs-checkpoint advancement facts for guidance and carryover."""

    integration_status: IntegrationState
    closeout_status: CloseoutState
    has_closeout_code_commit: bool
    closeout_advances_past_integrated: bool


@dataclass(frozen=True)
class DebtSidecarMatchObservation:
    """Observed landing identity facts for matching ``post-landing-debt.json`` to a contract."""

    integration_status: IntegrationState
    has_integrated_code_commit: bool
    code_commit_matches: bool
    memory_commit_matches: bool


def contract_kind_from_str(value: str) -> ContractKind:
    """Map a raw contract kind string into the closed :class:`ContractKind` vocabulary."""

    if value == ContractKind.SERIES:
        return ContractKind.SERIES
    if value == ContractKind.LEAF:
        return ContractKind.LEAF
    return ContractKind.OTHER


def integration_state_from_str(value: str) -> IntegrationState:
    """Map a raw contract ``integration_status`` string into :class:`IntegrationState`."""

    if value == IntegrationState.CHECKPOINTED:
        return IntegrationState.CHECKPOINTED
    if value == IntegrationState.COMPLETED:
        return IntegrationState.COMPLETED
    if value == IntegrationState.BLOCKED:
        return IntegrationState.BLOCKED
    return IntegrationState.NOT_STARTED


def closeout_state_from_str(value: str) -> CloseoutState:
    """Map a raw contract ``closeout_status`` string into :class:`CloseoutState`."""

    if value == CloseoutState.COMPLETED:
        return CloseoutState.COMPLETED
    return CloseoutState.NOT_STARTED


def select_judged_master_code(obs: JudgedMasterCodeObservation) -> JudgedCodeSource:
    """Select which code commit a recorded master landing judges staleness against.

    Checkpoints always judge the canonical incoming landed code commit directly. Final recordings
    never substitute an earlier checkpoint's ``integrated_code_commit`` and prefer
    ``contract.code_commit`` only for a completed, current, pair-matched closeout that descends
    from any prior checkpoint and is an ancestor of the incoming landed code commit.
    """

    if obs.checkpoint:
        return JudgedCodeSource.INCOMING_LANDED
    closeout_current = (
        not obs.has_integrated_code_commit or obs.closeout_code_strictly_past_integrated
    )
    if (
        obs.closeout_status is CloseoutState.COMPLETED
        and obs.has_closeout_code_commit
        and obs.closeout_code_is_ancestor_of_landed
        and closeout_current
        and (not obs.is_external_memory or obs.closeout_memory_matches_incoming)
    ):
        return JudgedCodeSource.CLOSEOUT_RECORDED
    if (
        obs.integration_status is IntegrationState.COMPLETED
        and not obs.has_closeout_code_commit
        and obs.has_integrated_code_commit
        and obs.integrated_code_is_ancestor_of_landed
    ):
        return JudgedCodeSource.INTEGRATED_RECORDED
    return JudgedCodeSource.INCOMING_LANDED


def master_can_record_final(*, task_doc_readable: bool, has_open_subtasks: bool) -> bool:
    """Whether a series master has a readable task document and zero open non-abandoned leaves."""

    return task_doc_readable and not has_open_subtasks


def _is_monotonic_advance(obs: CheckpointRecordObservation) -> bool:
    if obs.has_prior_integrated_code and not obs.prior_code_is_ancestor_of_landed:
        return False
    return not (
        obs.is_external_memory
        and obs.has_prior_integrated_memory
        and obs.has_landed_memory_commit
        and not obs.prior_memory_is_ancestor_of_landed
    )


def _evaluate_checkpoint_repeat(
    obs: CheckpointRecordObservation,
) -> CheckpointTransitionAction:
    if obs.has_landed_code_commit and obs.same_pair:
        return CheckpointTransitionAction.ALREADY_RECORDED_CHECKPOINTED
    if obs.has_landed_code_commit and not _is_monotonic_advance(obs):
        return CheckpointTransitionAction.REFUSE_NON_MONOTONIC
    return CheckpointTransitionAction.PROCEED


def _evaluate_checkpoint_promotion(
    obs: CheckpointRecordObservation,
) -> CheckpointTransitionAction:
    if not obs.has_landed_code_commit:
        return CheckpointTransitionAction.ALREADY_RECORDED_CHECKPOINTED
    if obs.kind is ContractKind.SERIES and not obs.is_master_final_completed:
        return CheckpointTransitionAction.REFUSE_MASTER_NOT_COMPLETED
    if not _is_monotonic_advance(obs):
        return CheckpointTransitionAction.REFUSE_NON_MONOTONIC
    return CheckpointTransitionAction.PROCEED


def _evaluate_checkpointed_transition(
    obs: CheckpointRecordObservation,
) -> CheckpointTransitionAction:
    if obs.checkpoint:
        return _evaluate_checkpoint_repeat(obs)
    return _evaluate_checkpoint_promotion(obs)


def evaluate_checkpoint_record_transition(
    obs: CheckpointRecordObservation,
) -> CheckpointTransitionAction:
    """Decide whether ``worktree_record_landing`` proceeds, replays idempotently, or refuses."""

    if obs.integration_status is IntegrationState.COMPLETED:
        return CheckpointTransitionAction.ALREADY_RECORDED_COMPLETED
    if obs.checkpoint and obs.kind is not ContractKind.SERIES:
        return CheckpointTransitionAction.REFUSE_NOT_A_SERIES
    if obs.integration_status is IntegrationState.CHECKPOINTED:
        return _evaluate_checkpointed_transition(obs)
    if (
        not obs.checkpoint
        and obs.kind is ContractKind.SERIES
        and obs.has_landed_code_commit
        and not obs.is_master_final_completed
    ):
        return CheckpointTransitionAction.REFUSE_MASTER_NOT_COMPLETED
    return CheckpointTransitionAction.PROCEED


def select_partial_landing_tip(*, work_tip_is_ancestor_of_landed: bool) -> TipContainmentSource:
    """Stamp the live work-branch tip only when it is contained in the landed commit."""

    if work_tip_is_ancestor_of_landed:
        return TipContainmentSource.WORK_BRANCH_TIP
    return TipContainmentSource.LANDED_COMMIT


def partial_landing_row_acknowledges_tips(obs: PartialLandingRowObservation) -> bool:
    """Whether one stored ``partial-landings.json`` row validly acknowledges ``(code_tip, memory_tip)``.

    A row's recorded ``codeTip`` / ``memoryTip`` may acknowledge live tips only when each tip is
    contained in the row's landed commit, preventing unlanded future tips from bypassing refusal.
    """

    if obs.code_tip_matches_row_commit and (
        not obs.is_external_memory or obs.memory_tip_matches_row_commit
    ):
        return True
    if not (obs.code_tip_matches_row_tip and obs.row_code_tip_contained_in_commit):
        return False
    return not obs.is_external_memory or (
        obs.memory_tip_matches_row_tip and obs.row_memory_tip_contained_in_commit
    )


def evaluate_abandon_guard(obs: AbandonGuardObservation) -> AbandonGuardAction:
    """Unconditionally refuse ``worktree_abandon`` on landed series or completed leaves.

    Neither ``force=True`` nor ``task.json.status == 'Completed'`` weakens this guard.
    """

    if obs.kind is ContractKind.SERIES and obs.integration_status in (
        IntegrationState.COMPLETED,
        IntegrationState.CHECKPOINTED,
    ):
        return AbandonGuardAction.REFUSE_SERIES_LANDED
    if obs.kind is ContractKind.LEAF and obs.integration_status is IntegrationState.COMPLETED:
        return AbandonGuardAction.REFUSE_LEAF_LANDED
    return AbandonGuardAction.ALLOW


def abandon_guard_action_for(kind: str, integration_status: str) -> AbandonGuardAction:
    """Convenience adapter from raw contract strings to :func:`evaluate_abandon_guard`."""

    return evaluate_abandon_guard(
        AbandonGuardObservation(
            kind=contract_kind_from_str(kind),
            integration_status=integration_state_from_str(integration_status),
        )
    )


def evaluate_checkpoint_guidance(
    obs: CheckpointGuidanceObservation,
) -> GuidanceCheckpointRoute:
    """Route a completed post-checkpoint closeout to ``integration-pending``; keep others working."""

    if (
        obs.integration_status is IntegrationState.CHECKPOINTED
        and obs.closeout_status is CloseoutState.COMPLETED
        and obs.has_closeout_code_commit
        and obs.closeout_advances_past_integrated
    ):
        return GuidanceCheckpointRoute.INTEGRATION_PENDING
    return GuidanceCheckpointRoute.KEEP_WORKING


def select_carryover_commit_source(
    obs: CheckpointGuidanceObservation,
) -> CarryoverCommitSource:
    """Check current closeout commits when a completed closeout advances past a checkpoint."""

    if evaluate_checkpoint_guidance(obs) is GuidanceCheckpointRoute.INTEGRATION_PENDING:
        return CarryoverCommitSource.CLOSEOUT_PAIR
    return CarryoverCommitSource.INTEGRATED_OR_CLOSEOUT


def evaluate_stale_entries_action(*, has_stale_entries: bool) -> StaleEntriesAction:
    """Clean landings (checkpoint or final) always clear ``stale_entries``; non-empty records them."""

    if has_stale_entries:
        return StaleEntriesAction.RECORD
    return StaleEntriesAction.CLEAR


def sidecar_matches_contract_landing(obs: DebtSidecarMatchObservation) -> bool:
    """Match a ``post-landing-debt.json`` sidecar only against a completed contract with a commit."""

    if not obs.has_integrated_code_commit:
        return False
    if obs.integration_status is not IntegrationState.COMPLETED:
        return False
    return obs.code_commit_matches and obs.memory_commit_matches


def retirement_allows_contract_stale_entries_fallback(
    *,
    integration_status: IntegrationState,
    has_integrated_code_commit: bool,
    has_contract_stale_entries: bool,
) -> bool:
    """Allow the ``contract.stale_entries`` retirement fallback only on a completed landed contract."""

    return (
        integration_status is IntegrationState.COMPLETED
        and has_integrated_code_commit
        and has_contract_stale_entries
    )
