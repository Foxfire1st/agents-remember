from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

from agents_remember.errors import CuratorCoherenceError
from agents_remember.kernel.git_command import run_git
from agents_remember.kernel.git_freshness import ahead_behind
from agents_remember.models.worktree import (
    NextOperation,
    NextTool,
    WorktreePhase,
)
from agents_remember.worktrees.integration.closeout.curator_coherence import (
    current_curator_coherence_predecessor,
)
from agents_remember.worktrees.integration.integration_branch_repository import (
    BranchAuthorityUnavailable,
    memory_repository_default_branch,
    repository_default_branch,
)
from agents_remember.worktrees.integration.landing_debt.landing_policy import (
    CarryoverCommitSource,
    CheckpointGuidanceObservation,
    GuidanceCheckpointRoute,
    closeout_state_from_str,
    evaluate_checkpoint_guidance,
    integration_state_from_str,
    select_carryover_commit_source,
)
from agents_remember.worktrees.modules.git import branch_commit, is_ancestor, worktree_dirty
from agents_remember.worktrees.modules.landing import PULL_REQUEST_STRATEGY, landing_refs
from agents_remember.worktrees.source_lineage import source_lineage_for_contract
from agents_remember.worktrees.task_document_copies import stale_copy_line
from agents_remember.worktrees.worktree_contract import (
    CleanupStatus,
    CloseoutStatus,
    HumanReviewStatus,
    IntegrationStatus,
    ReadableMemoryMode,
    WorkflowKind,
    WorktreeContract,
)

# The *other* users of the same nextOperation/nextTool shape: the closeout preview's commit
# gate and the four blocked-start / blocked-sync recovery payloads. Every one of them is a
# `WorktreeCommandResult` rendered as a `FlexibleToolResponse` -- none reaches
# `WorktreeSummary`, whose only producer is `lifecycle_guidance` via
# `application.worktree_status`. They get their own builder and their own vocabulary rather
# than widening the phase machine's, because a wider `NextOperation` would put "requires
# developer approval" and "blocked on a stale base" back into the set the context packet's
# `nextOperation` claims to be.
RecoveryOperation = Literal[
    "request_commit_approval",
    "choose_memory_recovery",
    "choose_stale_base_recovery",
    "choose_memory_sync_recovery",
    "sync_source_lineage",
    "reopen_completed_task",
    "apply_task_reopen",
    "start_reopened_task",
    "apply_worktree_start",
]
RecoveryTool = Literal[
    "worktree_start",
    "worktree_sync",
    "worktree_closeout_apply",
    "task_reopen",
]


class NextGuidance(TypedDict):
    """The move out of a phase: which operation, and the tool call that performs it.

    ``nextTool`` is deliberately absent -- not blank -- when the operation needs no call
    (``done``). The wire model declares it optional for exactly that reason, so the packet
    projection reads it with ``.get`` and lets ``exclude_none`` drop it.
    """

    nextOperation: NextOperation
    nextTool: NotRequired[NextTool]
    nextArgs: NotRequired[dict[str, object]]
    nextRequiredArgs: NotRequired[list[str]]


class LifecycleGuidance(TypedDict):
    """Everything :func:`lifecycle_guidance` returns: the phase, plus the move out of it."""

    phase: WorktreePhase
    summary: str
    nextOperation: NextOperation
    nextTool: NotRequired[NextTool]
    nextArgs: NotRequired[dict[str, object]]
    nextRequiredArgs: NotRequired[list[str]]
    # Only the cleanup-pending phase carries it (05m; the dashboard renders it).
    carryoverDoneAt: NotRequired[str]


class WorktreeStatusFacts(TypedDict):
    """The local, contract-derived half of a worktree status payload.

    Snake_case because it is the tool-response shape; the camelCase packet projection in
    :mod:`agents_remember.application.worktree_status` maps it onto ``WorktreeSummary``.
    """

    task_id: str
    task_name: str
    code_repository_name: str
    workflow_kind: WorkflowKind
    memory_mode: ReadableMemoryMode
    kind: str
    leaf_id: str
    enclosure_path: str
    contract_path: str
    parent_contract_path: str
    worktree_group: str
    code_worktree: str
    code_worktree_exists: bool
    code_worktree_dirty: bool
    memory_worktree: str
    memory_worktree_exists: bool
    memory_worktree_dirty: bool
    ledger_path: str
    human_review_status: HumanReviewStatus
    approved_for_commit: bool
    closeout_status: CloseoutStatus
    integration_status: IntegrationStatus
    cleanup: CleanupStatus
    lifecycle_id: str
    # Present only when the contract file carried a cell outside its vocabulary, which the
    # reader substituted for (`worktree_contract._vocabulary_cell`). Absent is the normal
    # shape -- 213 of 213 contracts on disk -- so the key is the exception report, not a flag.
    unknown_contract_cells: NotRequired[list[str]]
    freshness: NotRequired[dict[str, object]]
    source_lineage: NotRequired[dict[str, object]]
    landing: NotRequired[list[dict[str, object]]]
    # MIK-R111 rule 3: one line naming task-document copies that differ from
    # their sources. Present only when something differs; absent is clean.
    task_document_copies: NotRequired[str]


class WorktreeStatusPayload(WorktreeStatusFacts, LifecycleGuidance):
    """A full ``worktree_status`` payload: the contract facts plus the guidance."""


def next_guidance(
    operation: NextOperation,
    *,
    tool: NextTool | None = None,
    args: dict[str, object] | None = None,
    required_args: list[str] | None = None,
) -> NextGuidance:
    payload: NextGuidance = {"nextOperation": operation}
    if tool:
        payload["nextTool"] = tool
    if args is not None:
        payload["nextArgs"] = args
    if required_args:
        payload["nextRequiredArgs"] = required_args
    return payload


def recovery_guidance(
    operation: RecoveryOperation,
    *,
    tool: RecoveryTool,
    args: dict[str, object],
    required_args: list[str] | None = None,
) -> dict[str, object]:
    """The same next-move keys for a payload that is a *gate or a block*, not a phase.

    Emits exactly what :func:`next_guidance` does, in the same key order, so nothing on the
    wire changes; the split is in the type, and that is the point. These callers hand their
    result to a `FlexibleToolResponse`, so widening `next_guidance` to fit them would have
    silently widened `WorktreeSummary.nextOperation` too -- and the context packet would go
    back to claiming values its own state machine can never produce. ``tool`` and ``args``
    are required here because a block that cannot say how to recover is not worth emitting.
    """
    payload: dict[str, object] = {
        "nextOperation": operation,
        "nextTool": tool,
        "nextArgs": args,
    }
    if required_args:
        payload["nextRequiredArgs"] = required_args
    return payload


def contract_next_args(contract: WorktreeContract, **extra: object) -> dict[str, object]:
    return {
        "enclosure_path": contract.contract_path.as_posix(),
        "contract_path": contract.contract_path.as_posix(),
        **extra,
    }


def contract_payload(contract: WorktreeContract) -> dict[str, object]:
    data = asdict(contract)
    for key, value in list(data.items()):
        if isinstance(value, Path):
            data[key] = value.as_posix()
        elif value is None:
            data[key] = ""
    return data


def _checkpoint_closeout_advances_past_integrated(contract: WorktreeContract) -> bool:
    """Whether a completed closeout's pair advances past the last checkpointed landing pair."""
    if (
        contract.integration_status != "checkpointed"
        or contract.closeout_status != "completed"
        or not contract.code_commit
    ):
        return False
    int_code = contract.integrated_code_commit
    if not int_code:
        return True
    mem_commit = contract.memory_content_commit
    int_mem = contract.integrated_memory_content_commit
    external = contract.memory_mode == "external" and contract.memory_repo_path is not None
    pair_changed = contract.code_commit != int_code or (
        external and bool(mem_commit) and mem_commit != int_mem
    )
    if not pair_changed:
        return False
    code_ok = not contract.code_repo_path.exists() or is_ancestor(
        contract.code_repo_path, int_code, contract.code_commit
    )
    mem_ok = (
        not external
        or contract.memory_repo_path is None
        or not contract.memory_repo_path.exists()
        or not int_mem
        or not mem_commit
        or is_ancestor(contract.memory_repo_path, int_mem, mem_commit)
    )
    return code_ok and mem_ok


def _checkpoint_guidance_observation(
    contract: WorktreeContract,
) -> CheckpointGuidanceObservation:
    return CheckpointGuidanceObservation(
        integration_status=integration_state_from_str(contract.integration_status),
        closeout_status=closeout_state_from_str(contract.closeout_status),
        has_closeout_code_commit=bool(contract.code_commit),
        closeout_advances_past_integrated=_checkpoint_closeout_advances_past_integrated(contract),
    )


def matched_landing_target_branch(
    repo: Path,
    commit: str,
    *,
    source_branch: str,
    allow_default_fallback: bool,
    is_memory: bool,
) -> str | None:
    """Return the qualified local target branch containing ``commit``, or ``None``.

    Checks ``source_branch`` first; when ``allow_default_fallback`` is set (for recorded PR
    landings that bypassed a sprint integration branch straight onto the repository default),
    also checks the repository's local default branch. Each candidate resolves through
    :func:`branch_commit` (``refs/heads/<name>``) so colliding tags cannot match.
    """

    if not commit:
        return None
    candidates: list[str] = [source_branch] if source_branch else []
    if allow_default_fallback:
        try:
            default_branch = (
                memory_repository_default_branch(repo)
                if is_memory
                else repository_default_branch(repo)
            )
        except BranchAuthorityUnavailable:
            default_branch = "main"
        except RuntimeError:
            default_branch = ""
        if default_branch and default_branch not in candidates:
            candidates.append(default_branch)
    for target in candidates:
        try:
            tip = branch_commit(repo, target)
        except RuntimeError:
            continue
        if is_ancestor(repo, commit, tip):
            return target
    return None


def carryover_done(contract: WorktreeContract) -> tuple[bool, str]:
    """Prove the accepted code and memory commits reached their named integration refs."""
    if contract.memory_mode != "external":
        return (True, "")
    if contract.memory_repo_path is None:
        return (False, "")
    source = select_carryover_commit_source(_checkpoint_guidance_observation(contract))
    if source is CarryoverCommitSource.CLOSEOUT_PAIR:
        landed = contract.code_commit
        expected_memory = contract.memory_content_commit
    else:
        landed = contract.integrated_code_commit or contract.code_commit
        expected_memory = (
            contract.integrated_memory_content_commit or contract.memory_content_commit
        )
    if not landed or not expected_memory:
        return (False, "")
    allow_pr_default = (
        source is CarryoverCommitSource.INTEGRATED_OR_CLOSEOUT
        and contract.integration_strategy == PULL_REQUEST_STRATEGY
    )
    code_target = matched_landing_target_branch(
        contract.code_repo_path,
        landed,
        source_branch=contract.code_source_branch,
        allow_default_fallback=allow_pr_default,
        is_memory=False,
    )
    memory_target = matched_landing_target_branch(
        contract.memory_repo_path,
        expected_memory,
        source_branch=contract.memory_source_branch,
        allow_default_fallback=allow_pr_default,
        is_memory=True,
    )
    if code_target is None or memory_target is None:
        return (False, "")
    dated = run_git(contract.memory_repo_path, ["show", "-s", "--format=%cI", expected_memory])
    return (True, dated.stdout.strip() if dated.returncode == 0 else "")


def lifecycle_guidance(contract: WorktreeContract) -> LifecycleGuidance:
    """Where the task stands in the worktree lifecycle, and the next move out of it.

    Read back to front: a reclaimed worktree is done, an integrated one is waiting on
    carryover/cleanup, and everything else is still working toward closeout.
    """
    return (
        _reclaimed_phase(contract)
        or _post_integration_phase(contract)
        or _pre_integration_phase(contract)
    )


def _published_coherence_authority(contract: WorktreeContract) -> str:
    """The digest of this leaf's published curator-coherence authority, or ``""``.

    Never raises, and answers ``""`` for every contract the coherence route does not apply to (a
    series contract, a leaf without external memory, a leaf with no memory worktree) and for a leaf
    that has not published yet. This identifies historical evidence without validating it against
    the live candidate after the closeout's own writes.
    """

    if (
        contract.kind != "leaf"
        or contract.memory_mode != "external"
        or contract.memory_worktree is None
    ):
        return ""
    try:
        return current_curator_coherence_predecessor(contract)
    except (CuratorCoherenceError, OSError):
        return ""


def _reclaimed_phase(contract: WorktreeContract) -> LifecycleGuidance | None:
    """Terminal phases: the worktrees are gone, by cleanup or by abandonment."""
    if contract.cleanup == "completed":
        return {
            "phase": "cleanup-completed",
            "summary": "Worktree task lifecycle is complete and cleanup has already run.",
            **next_guidance("done"),
        }
    if contract.cleanup == "abandoned":
        return {
            "phase": "abandoned",
            "summary": "Worktree abandoned — worktrees reclaimed; no further action.",
            **next_guidance("done"),
        }
    return None


def _post_integration_phase(contract: WorktreeContract) -> LifecycleGuidance | None:
    """Integration has been attempted: it blocked, or it landed and carryover/cleanup follow."""
    if contract.integration_status == "blocked":
        return {
            "phase": "integration-blocked",
            "summary": "Integration is blocked; review the conflict or non-fast-forward state with the developer before retrying.",
            **next_guidance(
                "developer_decision",
                tool="worktree_integrate",
                args=contract_next_args(contract, strategy="replay", dry_run=True),
            ),
        }
    if contract.integration_status == "completed":
        carried, carryover_done_at = carryover_done(contract)
        if not carried:
            return {
                "phase": "carryover-pending",
                "summary": (
                    "Integration completed without the exact landed memory mapping; create an "
                    "open recovery leaf, plan the parked-memory carryover there, then close and "
                    "integrate that leaf before cleanup."
                ),
                **next_guidance(
                    "request_carryover_decision",
                    tool="memory_carryover_plan",
                    args={
                        "repo_id": contract.repo_name,
                        "source_memory": contract.memory_worktree.as_posix()
                        if contract.memory_worktree
                        else "",
                        "official_code_ref": contract.code_source_branch,
                        "source_code_ref": contract.code_work_branch,
                        "old_base": contract.code_base_commit,
                    },
                    required_args=["contract_path"],
                ),
            }
        return {
            "phase": "cleanup-pending",
            "summary": (
                "The landing is complete; the remaining move is finalizing the task edge, "
                "which reclaims the code and memory worktrees and reconciles the leaf document "
                "and its master row."
            ),
            # surfaced onto EngineProcessNode.carryoverDoneAt for the dashboard (05m; 5k renders)
            "carryoverDoneAt": carryover_done_at,
            **next_guidance(
                "finalize",
                tool="lifecycle_finalize_task",
                args=contract_next_args(contract),
                required_args=["contract_path"],
            ),
        }
    if contract.integration_status == "checkpointed":
        if (
            evaluate_checkpoint_guidance(_checkpoint_guidance_observation(contract))
            is GuidanceCheckpointRoute.INTEGRATION_PENDING
        ):
            # A new final closeout completed past the checkpointed commits while deliberately
            # keeping integration_status="checkpointed" for source-head and abandon authority;
            # fall through to pre-integration guidance so the caller integrates the final pair.
            return None
        # A checkpoint lands the series without closing it, so cleanup is deliberately NOT
        # pending and the series is still working. Deliberately the existing ``worktree-started``
        # phase rather than a new member: ``WorktreePhase`` is a closed literal mirrored by the
        # dashboard's phase order map and landing-phase set, so a new member is a cross-codebase
        # change and the position it would describe is this one. The summary carries the
        # checkpoint truth. Without this branch the phase falls through to the pre-integration
        # ``integration-pending``, which points at ``worktree_integrate`` -- a tool that refuses
        # while the series is open.
        #
        # This is a LANDING, not a pause, and the two are separate operations on purpose. A
        # checkpoint moves the series' accumulated line into its source branch and leaves the master
        # open; the work therefore continues, which is what ``continue_work`` says. Pausing is its
        # own, separate matter: it stops the master's work and returns control while publishing
        # nothing, keeping the branch, worktrees and enclosure private. Folding the pause into this
        # landing is the hidden side effect the split exists to prevent, so this branch must not be
        # re-read as the pause's next move.
        return {
            "phase": "worktree-started",
            "summary": (
                "Integration is checkpointed: the series has landed into its source branch but "
                "remains open, and cleanup is deliberately not pending. Continue the remaining "
                "work; the series integrates again when it completes."
            ),
            **next_guidance(
                "continue_work",
                tool="worktree_status",
                # Same requirement, same reason as the pre-integration phase's step: a
                # `worktree_status` recommendation has to carry `repo_id` or it cannot be followed.
                args=contract_next_args(contract, repo_id=contract.repo_name),
            ),
        }
    return None


def _pre_integration_phase(contract: WorktreeContract) -> LifecycleGuidance:
    """Still working: closeout is pending, approved, or already done and awaiting integration.

    slice 09: a dirty worktree is NOT a commit-approval gate. `commit-approval-pending` is owned by the
    closeout preview (the real gate moment, set in closeout.py) and — once the slice-6 gate plane is
    adopted — by a raised `closeout-approval` gate; it is never inferred from
    `git status`. A dirty tree falls through to the honest lifecycle-position phase below.
    """
    if contract.closeout_status == "completed":
        authority_digest = _published_coherence_authority(contract)
        summary = "Closeout completed; integrate the task branches back into their source branches."
        if authority_digest:
            summary += (
                f" The published curator-coherence authority ({authority_digest[:12]}...) records "
                "the pre-closeout candidate; it does not validate the live tree after closeout's "
                "history and fingerprint writes."
            )
        return {
            "phase": "integration-pending",
            "summary": summary,
            **next_guidance(
                "request_integration_decision",
                tool="worktree_integrate",
                args=contract_next_args(contract, strategy="ff-only", dry_run=True),
            ),
        }
    if contract.approved_for_commit:
        return {
            "phase": "closeout-pending",
            "summary": (
                "Closeout approval is recorded, but closeout has not completed. Exact "
                "commit-message requirements are resolved from the current candidate by "
                "closeout preview or apply."
            ),
            **next_guidance(
                "closeout",
                tool="worktree_closeout_apply",
                args=contract_next_args(contract),
                required_args=["intent_note"],
            ),
        }
    return {
        "phase": "worktree-started",
        "summary": (
            "Worktrees are ready; continue the wrapped workflow and satisfy the applicable "
            "closeout prerequisites before the next lifecycle transition."
        ),
        **next_guidance(
            "continue_work",
            tool="worktree_status",
            # `repo_id` travels with the recommendation because `worktree_status` cannot be called
            # without it: its registered argument model names it as required
            # (`1 validation error for worktree_statusArguments: repo_id Field required`), so a
            # seat that followed this hint verbatim could not reach the operation the hint names.
            # The contract already knows the repository, so the guidance supplies it rather than
            # leaving the second step of the workflow unreachable (260918-TSIP-L8).
            args=contract_next_args(contract, repo_id=contract.repo_name),
        ),
    }


def base_freshness(contract: WorktreeContract) -> dict[str, object] | None:
    """Fetch-free mid-task base drift check (issue #54).

    Compares the recorded base commits against the current local source branch
    tips — no network, safe for the worktree_status polling loop. Local source
    branches move mid-task when a parallel cycle lands (PR merge ff's code main,
    carryover advances memory main), which is exactly the signal that the
    worktree should pull the official line in via worktree_sync. Remote-only
    movement is covered by the fetching checkpoints (context_packet
    include_freshness and the worktree_start preflight) and by worktree_sync's
    own fetch.
    """
    sides: dict[str, dict[str, object]] = {}
    targets: list[tuple[str, Path, str, str]] = [
        ("code", contract.code_repo_path, contract.code_base_commit, contract.code_source_branch)
    ]
    if (
        contract.memory_mode == "external"
        and contract.memory_repo_path is not None
        and contract.memory_base_commit
        and contract.memory_source_branch
    ):
        targets.append(
            (
                "memory",
                contract.memory_repo_path,
                contract.memory_base_commit,
                contract.memory_source_branch,
            )
        )
    for side, repo, base, branch in targets:
        if not repo.exists():
            continue
        counts = ahead_behind(repo, base, branch)
        if counts is None:
            continue
        _, behind = counts
        sides[side] = {"baseCommit": base, "sourceBranch": branch, "baseBehindSource": behind}
    if not sides:
        return None
    behind_any = any(side["baseBehindSource"] for side in sides.values())
    payload: dict[str, object] = {
        "state": "behind-official" if behind_any else "current",
        **sides,
    }
    if behind_any:
        payload["syncHint"] = {
            "tool": "worktree_sync",
            "args": contract_next_args(contract, dry_run=True),
        }
    return payload


def _status_payload_with_landing(
    contract: WorktreeContract, landing: list[dict[str, object]] | None
) -> WorktreeStatusPayload:
    guidance = lifecycle_guidance(contract)
    facts: WorktreeStatusFacts = {
        "task_id": contract.task_id,
        "task_name": contract.task_name,
        "code_repository_name": contract.repo_name,
        "workflow_kind": contract.workflow_kind,
        "memory_mode": contract.memory_mode,
        "kind": contract.kind,
        "leaf_id": contract.leaf_id,
        "enclosure_path": contract.contract_path.as_posix(),
        "contract_path": contract.contract_path.as_posix(),
        "parent_contract_path": contract.parent_contract_path.as_posix()
        if contract.parent_contract_path
        else "",
        "worktree_group": contract.worktree_group.as_posix(),
        "code_worktree": contract.code_worktree.as_posix(),
        "code_worktree_exists": contract.code_worktree.exists(),
        "code_worktree_dirty": worktree_dirty(contract.code_worktree),
        "memory_worktree": contract.memory_worktree.as_posix() if contract.memory_worktree else "",
        "memory_worktree_exists": contract.memory_worktree.exists()
        if contract.memory_worktree
        else False,
        "memory_worktree_dirty": worktree_dirty(contract.memory_worktree),
        "ledger_path": contract.ledger_path.as_posix() if contract.ledger_path else "",
        "human_review_status": contract.human_review_status,
        "approved_for_commit": contract.approved_for_commit,
        "closeout_status": contract.closeout_status,
        "integration_status": contract.integration_status,
        "cleanup": contract.cleanup,
        "lifecycle_id": contract.lifecycle_id,
    }
    if contract.unknown_cells:
        # The one place a degraded read becomes visible to whoever called a worktree tool:
        # the phase below was computed from the substituted values, and this says so.
        facts["unknown_contract_cells"] = list(contract.unknown_cells)
    copies_line = stale_copy_line(contract.coordination_root, contract.worktree_group)
    if copies_line is not None:
        facts["task_document_copies"] = copies_line
    freshness = base_freshness(contract)
    if freshness is not None:
        facts["freshness"] = freshness
    source_lineage = source_lineage_for_contract(contract)
    if source_lineage is not None:
        facts["source_lineage"] = source_lineage.model_dump(by_alias=True)
    if landing is not None:
        facts["landing"] = landing
    # Merged rather than `.update`d so the checker sees the result as one payload: the
    # guidance keys keep coming last, exactly as they did, and the phase / next-move
    # Literals are now type-checked against the wire vocabulary at this seam.
    return {**facts, **guidance}


def projected_status_payload(
    contract: WorktreeContract, *, landing: list[dict[str, object]] | None
) -> WorktreeStatusPayload:
    """Build status from local facts plus an already-observed landing snapshot."""
    return _status_payload_with_landing(contract, landing)


def status_payload(contract: WorktreeContract) -> WorktreeStatusPayload:
    """Build an interactive status response, including a fresh remote landing observation."""
    return _status_payload_with_landing(contract, landing_refs(contract))
