"""Record a landing the remote already performed -- the pull-request route.

:mod:`agents_remember.worktrees.modules.integrate` lands code by moving refs locally and then
records what it moved. When the code landed through a pull request AR moved nothing: ``gh pr merge``
did. Until this route existed, the contract's ``integration`` cell stayed ``not-started`` for every
PR landing -- and that is not cosmetic, because the cell is what ``worktree_cleanup`` requires
before it retires a branch and what the series abandon guard reads before it lets a master's
integration branch go. A PR-merged master therefore looked exactly like a master whose work had
never left it.

The caller supplies the landed commits; this module records them. Nothing is inferred after the
fact, because inferring means asking GitHub, and a guard that authorizes deletion must not depend
on the network being reachable.

On converted memory the record route commits no memory but still checks the landed memory commit
(MIK-R09 rule 3): the validator passes against the parent line the task last synced from, and a
leaf's history file is ``closed`` in it. A leaf's landed pair is judged by MIK-R52 rule 1 before
anything is recorded, in the dry run too: the validator as a leaf publication with the contract's
memory base commit as base, then the gate with the worklist recomputed over the two commits'
trees. A memory commit made before the repository was converted
carries no layout marker and is exempt; a converted memory line whose landing names no memory
commit is refused.

**Probe first (L09 review R1, finding 7).** The marker probe reads the memory line and the task's
memory base before anything reads the landed memory commit. On an unconverted line the landed
commit is only probed for the marker, and one Git cannot read is exempt as it was before this
master: the route records exactly as it did. On a converted line an unreadable commit refuses.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.worktrees.cutover_lock import (
    FIRST_CONVERSION_COMMAND,
    LegacyFormatCase,
    LegacyFormatRefusal,
    is_legacy_format_refusal,
)
from agents_remember.worktrees.disabled_memory import (
    is_disabled_contract,
    opt_out_detail_for_contract,
    opt_out_refusal_result,
)
from agents_remember.worktrees.integration.landing_debt.format import (
    bound_unstructured_refusal,
    rule_totals_dict,
)
from agents_remember.worktrees.integration.landing_debt.sidecar import (
    DEFAULT_REPAIR_ROUTE,
    DebtCaptureSpec,
    build_debt_record,
    clear_post_landing_debt,
    matching_post_landing_debt,
    record_partial_landing,
    stage_post_landing_debt,
    verify_pre_pr_attestation,
)
from agents_remember.worktrees.integration.landing_debt.unrecorded import (
    is_master_final_completed,
)
from agents_remember.worktrees.integration.standalone_pr_landing import (
    CONTRACT_ABANDONED_CODE,
    PR_STRATEGY,
    abandoned_contract_reason,
)
from agents_remember.worktrees.knowledge_gate import (
    GateProbeError,
    closed_out_memory,
    converted_memory,
    landing_document_answer,
    landing_gate_verdict,
    landing_history_refusal,
    leaf_cutover_refusal,
    master_document_base,
)
from agents_remember.worktrees.landing_briefs import refresh_recorded_landing_memory_briefs
from agents_remember.worktrees.modules.args import WorktreeArgs
from agents_remember.worktrees.modules.closeout_external import leaf_pair_refusal
from agents_remember.worktrees.modules.git import (
    branch_commit,
    branch_exists,
    is_ancestor,
    local_branch_ref,
    require_ancestor,
    require_git,
)
from agents_remember.worktrees.modules.landing_record import (
    LandedIntegration,
    record_landed_integration,
)
from agents_remember.worktrees.modules.models import WorktreeCommandResult
from agents_remember.worktrees.modules.state_refusals import (
    RefusalNext,
    state_refusal_result,
)
from agents_remember.worktrees.series_closeout import landed_chain_refusal
from agents_remember.worktrees.services import (
    LandingGateRequest,
    LandingGateVerdict,
)
from agents_remember.worktrees.worktree_contract import (
    WorktreeContract,
    load_contract,
)


@dataclass(frozen=True)
class _RecordedGateEvaluation:
    """Typed gate result for ``record_landing`` keeping hard vetoes separate from debt."""

    refusal: str | None = None
    verdict: LandingGateVerdict | None = None
    debt_only: bool = False
    verdict_is_blocker: bool = False


@dataclass(frozen=True)
class _RecordPreconditions:
    """Evaluated preconditions before any write on ``record_landing``."""

    refusal: WorktreeCommandResult | None = None
    targets: tuple[str, ...] = ()
    verdict: LandingGateVerdict | None = None
    debt_only: bool = False
    debt_record: dict[str, Any] | None = None


def _memory_landing_targets(contract: WorktreeContract) -> tuple[str, ...]:
    """The external-memory branches a landed memory commit may legitimately reach."""

    repo = contract.memory_repo_path
    if contract.memory_mode != "external" or repo is None:
        return ()
    targets = [contract.memory_source_branch]
    if branch_exists(repo, "main") and "main" not in targets:
        targets.append("main")
    return tuple(target for target in targets if target and branch_exists(repo, target))


def _landing_targets(contract: WorktreeContract) -> tuple[str, ...]:
    """The branches the recorded commit may legitimately have landed on.

    Both shapes occur. A master integrates into its recorded source branch (the super branch); a
    task whose branch was merged straight to the protected default bypasses super entirely, which
    is what happened to ``ar/260831_lifecycle-owned-completion-relay``. Checking only the recorded
    source branch would refuse to record exactly the landing that motivated this operation.
    """

    targets = [contract.code_source_branch]
    if branch_exists(contract.code_repo_path, "main") and "main" not in targets:
        targets.append("main")
    return tuple(
        target for target in targets if target and branch_exists(contract.code_repo_path, target)
    )


def _line_converted(contract: WorktreeContract, repository: Path) -> bool | str:
    """Whether the memory line or the task's memory base holds the marker, or why Git cannot say."""

    official = contract.memory_source_branch
    try:
        sides = (local_branch_ref(official) if official else "", contract.memory_base_commit)
        return converted_memory(repository, *sides)
    except RuntimeError as error:  # an unreadable probe, or an invalid official branch cell
        return str(error)


def _commit_converted(repository: Path, memory_commit: str) -> bool | str:
    """On an unconverted line: whether the landed commit holds the marker.

    A probe Git cannot answer is returned as its named error text, never read as
    unconverted: conversion does not repair an unreadable object (MIK-R46).
    """

    try:
        return converted_memory(repository, memory_commit)
    except (GateProbeError, RuntimeError) as error:
        return str(error)


def _unnamed_memory_commit_refusal(converted: bool) -> str | None:
    """A converted memory line's landing must name its memory commit for the gate to check."""

    if not converted:
        return None
    return (
        "record_landing refused: the memory line is converted, so the landing names its landed "
        "memory commit (landed_memory_content_commit) for the mandatory invariant gate "
        "(MIK-R09) to check"
    )


def _gate_mode_refusal(
    contract: WorktreeContract,
    repository: Path,
    memory_commit: str,
) -> str | None:
    line = _line_converted(contract, repository)
    if isinstance(line, str):
        return line
    if not line:
        refused = _unconverted_line_landing_refusal(contract, repository, memory_commit)
        if refused is not None:
            return refused
    if not memory_commit:
        return _unnamed_memory_commit_refusal(line)
    return None


def _evaluate_knowledge_gate(
    contract: WorktreeContract,
    code_commit: str,
    memory_commit: str,
    *,
    checkpoint: bool = False,
) -> _RecordedGateEvaluation:
    """MIK-R09 rule 3 & L93-R3/R4 typed gate evaluation over the landed pair."""

    repository = contract.memory_repo_path
    if contract.memory_mode != "external":
        return _RecordedGateEvaluation(
            refusal=opt_out_detail_for_contract(contract, "worktree_record_landing")
        )
    if repository is None:
        return _RecordedGateEvaluation()
    mode_refusal = _gate_mode_refusal(contract, repository, memory_commit)
    if mode_refusal is not None:
        return _RecordedGateEvaluation(refusal=mode_refusal)
    if contract.kind == "leaf":
        return _RecordedGateEvaluation(
            refusal=_leaf_pair_recorded_refusal(contract, code_commit, memory_commit)
        )
    return _master_recorded_evaluation(contract, code_commit, memory_commit, checkpoint=checkpoint)


def _knowledge_gate_refusal(
    contract: WorktreeContract, code_commit: str, memory_commit: str
) -> str | None:
    """MIK-R09 rule 3 over the landed memory commit; ``None`` for unconverted memory."""

    evaluation = _evaluate_knowledge_gate(contract, code_commit, memory_commit)
    return evaluation.refusal


def _master_chain_or_conversion_refusal(
    contract: WorktreeContract,
    *,
    code_commit: str,
    memory_commit: str,
    fallback_refusal: str | None,
    checkpoint: bool = False,
) -> str | None:
    repository = contract.memory_repo_path
    assert repository is not None
    try:
        converted = converted_memory(repository, memory_commit, contract.memory_base_commit)
    except GateProbeError as error:
        return str(error)
    if not converted:
        return fallback_refusal
    return landed_chain_refusal(
        contract,
        code_tip=code_commit,
        memory_tip=memory_commit,
        require_all=False,
        checkpoint=checkpoint,
    )


def _master_recorded_evaluation(
    contract: WorktreeContract,
    code_commit: str,
    memory_commit: str,
    *,
    checkpoint: bool = False,
) -> _RecordedGateEvaluation:
    """Judge a master's recorded landing with typed validator/gate/chain separation (L93-R3/R4)."""

    repository = contract.memory_repo_path
    assert repository is not None
    request = _landing_request(
        contract, repository, code_commit, memory_commit, master_end=not checkpoint
    )
    if isinstance(request, str):
        return _RecordedGateEvaluation(refusal=request)
    outcome = landing_gate_verdict(request)
    verdict = outcome.verdict
    if outcome.hard_refusal is not None or (
        verdict is not None and verdict.findings and not verdict.is_debt_only
    ):
        return _RecordedGateEvaluation(
            refusal=outcome.combined_refusal(memory_commit),
            verdict=verdict,
            verdict_is_blocker=outcome.hard_refusal is None
            and verdict is not None
            and bool(verdict.findings),
        )
    # Post-landing debt may be recorded only after the independent landing-chain proof passes.
    post_refusal = _master_chain_or_conversion_refusal(
        contract,
        code_commit=code_commit,
        memory_commit=memory_commit,
        fallback_refusal=outcome.combined_refusal(memory_commit),
        checkpoint=checkpoint,
    )
    if post_refusal is not None:
        return _RecordedGateEvaluation(
            refusal=post_refusal,
            verdict=verdict,
            verdict_is_blocker=False,
        )
    debt_only = verdict is not None and verdict.is_debt_only
    return _RecordedGateEvaluation(refusal=None, verdict=verdict, debt_only=debt_only)


def _judged_master_code(contract: WorktreeContract, code_commit: str) -> str:
    """The code commit a recorded master landing judges staleness at (MIK-R52 rule 4).

    The contract's recorded code commit when the landed commit contains it, otherwise the landed
    commit itself. A recorded commit Git cannot read refuses by name (MIK-R52 F01).
    """

    recorded = contract.integrated_code_commit or contract.code_commit
    if recorded and (
        code_commit == recorded
        or require_ancestor(
            contract.code_repo_path,
            recorded,
            code_commit,
            what=f"the recorded code commit {recorded}",
        )
    ):
        return recorded
    return code_commit


def _leaf_pair_recorded_refusal(
    contract: WorktreeContract, code_commit: str, memory_commit: str
) -> str | None:
    """Judge a leaf's landed pair by MIK-R52 rule 1, then keep the closed check (rule 2).

    The memory commit is the landed one and the base is the contract's memory base commit: a leaf
    contract with no recorded memory base is refused by name, and the fallback to the landed
    commit's parents is gone. The code commit is the contract's recorded closeout code commit when
    the landed code commit is that commit or descends from it, else the landed code commit. The
    check that the leaf's latest history file is closed stays, through
    :func:`landing_history_refusal`.
    """

    repository = contract.memory_repo_path
    assert repository is not None
    base = contract.memory_base_commit
    if not base:
        return (
            "record_landing refused: the leaf contract records no memory base commit, so the "
            "landed pair cannot be judged (MIK-R52 rule 2); close the leaf out through the "
            "tools, which record the base the landed pair is judged against"
        )
    try:
        code = _judged_recorded_code(contract, code_commit)
        refusal = leaf_pair_refusal(
            contract,
            code_commit=code,
            memory_commit=memory_commit,
            bases=(base,),
            persist_worklist=False,
        )
    except (RuntimeError, subprocess.SubprocessError) as error:
        return str(error)
    if refusal is not None:
        return refusal
    return landing_history_refusal(
        LandingGateRequest(
            memory_repository=repository,
            memory_commit=memory_commit,
            memory_bases=(base,),
            code_repository=contract.code_repo_path,
            code_commit=code,
            leaf_owner=contract.leaf_id or contract.task_name,
        )
    )


def _judged_recorded_code(contract: WorktreeContract, code_commit: str) -> str:
    """The code commit rule 1 judges for a recorded leaf landing (MIK-R52 rule 2).

    The contract's recorded closeout code commit when the landed code commit is that commit or
    descends from it -- the landed squash or fast-forward still carries the judged trees --
    otherwise the landed code commit itself. A recorded commit Git cannot read refuses by name:
    a failed ancestry read never silently falls through to the landed commit (MIK-R52 F01).
    """

    recorded = contract.code_commit
    if recorded and (
        code_commit == recorded
        or require_ancestor(
            contract.code_repo_path,
            recorded,
            code_commit,
            what=f"the leaf's recorded closeout code commit {recorded}",
        )
    ):
        return recorded
    return code_commit


def _unconverted_line_landing_refusal(
    contract: WorktreeContract, repository: Path, memory_commit: str
) -> str | None:
    """Refuse a landing on an unconverted memory line (MIK-R46 rule 1).

    A missing landed commit, or one that holds no converted marker, is refused
    with the central message before anything is read: recording a landing
    writes landing state onto the line, and an ordinary operation on
    unconverted memory refuses first. A landed commit Git cannot probe is
    named by its probe error instead: conversion does not repair an
    unreadable object. A present converted candidate is NOT made legacy by
    the line's prior tip (sealed L46-R1-B04: converted candidates still reach
    validation): ``None`` routes it to the caller's judged landing. The
    landed commit is only probed for the marker, never read (L09 review R1,
    finding 7).
    """

    if not memory_commit:
        return leaf_cutover_refusal(contract, "record_landing")
    commit_state = _commit_converted(repository, memory_commit)
    if isinstance(commit_state, str):
        return commit_state
    if commit_state:
        return None
    return leaf_cutover_refusal(contract, "record_landing")


def _legacy_format_next_step(
    *,
    contract_path: str,
    memory_root: str,
    code_repo: str,
    case: LegacyFormatCase | None,
) -> RefusalNext | None:
    """The conversion step for one probe case value, or ``None``.

    Architect rulings L111-THE-NEXT-STEP and L111-THE-CASE-IS-A-VALUE: the step follows
    the case the probe made once where it ran — read from the value, never from the
    sentence or any text. Converted lines convert through worktree_sync with
    merge-memory; no converted memory takes the filled first conversion as a
    summary-only step (MIK-R111 rule 7: the next step where there is one; no tool is
    invented for a CLI conversion); an unanswerable probe carries no step.
    """

    if case is not None and case.kind == "converted-lines":
        return RefusalNext(
            tool="worktree_sync",
            args={"contract_path": contract_path, "memory_sync_choice": "merge-memory"},
            summary=(
                "Convert the memory line with worktree_sync merge-memory, "
                "then record the landing again."
            ),
        )
    if case is not None and case.kind == "no-converted-memory":
        argv = tuple(
            memory_root
            if word == "MEMORY_ROOT"
            else code_repo
            if word == "CODE_REPOSITORY"
            else word
            for word in FIRST_CONVERSION_COMMAND.split()
        )
        return RefusalNext(
            argv=argv,
            summary=(
                "Convert this never-converted memory first with the shown "
                "conversion command, then record the landing again."
            ),
        )
    return None


def _landing_request(
    contract: WorktreeContract,
    repository: Path,
    code_commit: str,
    memory_commit: str,
    *,
    master_end: bool | None = None,
) -> LandingGateRequest | str:
    """The gate's request over the landed memory commit, or why that commit cannot be read."""

    try:
        parents = require_git(repository, ["rev-list", "--parents", "-n", "1", memory_commit])
    except (RuntimeError, subprocess.SubprocessError) as error:
        return f"record_landing refused: the landed memory commit cannot be read: {error}"
    landed, *made_on = parents.split()
    bases = (contract.memory_base_commit,) if contract.memory_base_commit else tuple(made_on[:1])
    recorded = landed in closed_out_memory(contract)
    try:
        code = _judged_master_code(contract, code_commit)
    except (RuntimeError, subprocess.SubprocessError) as error:
        return f"record_landing refused: the landed code commit cannot be read: {error}"
    is_series = contract.kind == "series"
    effective_master_end = is_series if master_end is None else (is_series and master_end)
    return LandingGateRequest(
        memory_repository=repository,
        memory_commit=memory_commit,
        memory_bases=bases,
        code_repository=contract.code_repo_path,
        code_commit=code,
        code_base=contract.code_base_commit or None,
        leaf_owner=(contract.leaf_id or contract.task_name) if contract.kind == "leaf" else None,
        frozen=tuple(made_on) if recorded else (),
        series_contract=contract.contract_path.as_posix(),
        master_end=effective_master_end,
        document_base=(
            master_document_base(contract, code_commit=code, memory_commit=memory_commit)
            if effective_master_end
            else None
        ),
    )


def _identity_payload(contract: WorktreeContract) -> dict[str, str]:
    return {
        "taskId": contract.task_id,
        "taskName": contract.task_name,
        "lifecycleId": contract.lifecycle_id,
        "contractPath": contract.contract_path.as_posix(),
    }


def _gate_refusal_result(
    contract: WorktreeContract,
    evaluation: _RecordedGateEvaluation,
) -> WorktreeCommandResult:
    """Build the refusal response preserving full structured findings and rule totals (L93-R3)."""

    assert evaluation.refusal is not None
    gate_refusal = evaluation.refusal
    bounded_detail, was_bounded = (
        (gate_refusal, False)
        if evaluation.verdict_is_blocker
        else bound_unstructured_refusal(gate_refusal)
    )
    lines = bounded_detail.splitlines()
    if is_legacy_format_refusal(gate_refusal):
        code = "legacy-format"
        case = gate_refusal.case if isinstance(gate_refusal, LegacyFormatRefusal) else None
        memory_root = contract.memory_worktree or contract.memory_repo_path
        next_step = _legacy_format_next_step(
            contract_path=contract.contract_path.as_posix(),
            memory_root=memory_root.as_posix() if memory_root is not None else "",
            code_repo=contract.code_repo_path.as_posix(),
            case=case,
        )
    else:
        code = "knowledge-gate-refused"
        next_step = None
    refusal = state_refusal_result(
        contract,
        state="refused",
        code=code,
        error=lines[0] if lines else bounded_detail,
        next=next_step,
    )
    payload: dict[str, object] = {**refusal.payload, "detail": bounded_detail}
    if was_bounded:
        payload["fullDetail"] = gate_refusal
    verdict = evaluation.verdict
    if evaluation.verdict_is_blocker and verdict is not None and verdict.findings:
        payload["findings"] = [finding.to_dict() for finding in verdict.findings]
        payload["ruleTotals"] = rule_totals_dict(verdict.findings, verdict.stale_documents)
    if verdict is not None and verdict.inherited_open_history:
        payload["inheritedOpenHistory"] = list(verdict.inherited_open_history)
    return WorktreeCommandResult(refusal.returncode, payload)


def _reachability_refusal(
    contract: WorktreeContract, commit: str, memory_commit: str
) -> tuple[WorktreeCommandResult | None, tuple[str, ...]]:
    """Verify both code target reachability and external-memory target reachability (L93-R4)."""

    if not commit:
        return (
            state_refusal_result(
                contract,
                state="refused",
                code="commit-missing",
                error=(
                    "record_landing requires landed_code_commit: the commit the pull request "
                    "landed on the protected branch"
                ),
            ),
            (),
        )
    targets = _landing_targets(contract)
    if not targets:
        return (
            state_refusal_result(
                contract,
                state="refused",
                code="landing-target-missing",
                error=(
                    "record_landing refused: neither the recorded source branch "
                    f"{contract.code_source_branch!r} nor a local default branch exists, so the "
                    "landing cannot be verified"
                ),
            ),
            (),
        )
    if not any(is_ancestor(contract.code_repo_path, commit, target) for target in targets):
        return (
            state_refusal_result(
                contract,
                state="refused",
                code="commit-not-on-landing-target",
                error=(
                    f"record_landing refused: {commit} is not reachable from any landing target "
                    f"({', '.join(targets)}). Pull the protected branch locally after the merge, "
                    "then record the commit it landed."
                ),
            ),
            (),
        )
    if (
        contract.memory_mode == "external"
        and contract.memory_repo_path is not None
        and memory_commit
    ):
        mem_targets = _memory_landing_targets(contract)
        if not mem_targets:
            return (
                state_refusal_result(
                    contract,
                    state="refused",
                    code="landing-target-missing",
                    error=(
                        "record_landing refused: neither the recorded memory source branch "
                        f"{contract.memory_source_branch!r} nor a local default branch exists "
                        "in the external memory repository, so the memory landing cannot be verified"
                    ),
                ),
                (),
            )
        if not any(
            is_ancestor(contract.memory_repo_path, memory_commit, target) for target in mem_targets
        ):
            return (
                state_refusal_result(
                    contract,
                    state="refused",
                    code="commit-not-on-landing-target",
                    error=(
                        f"record_landing refused: memory commit {memory_commit} is not reachable "
                        f"from any memory landing target ({', '.join(mem_targets)}). Pull the "
                        "memory target branch locally after the merge, then record the commit it landed."
                    ),
                ),
                (),
            )
    return None, targets


def _record_preconditions(
    contract: WorktreeContract,
    commit: str,
    memory_commit: str,
    *,
    checkpoint: bool = False,
) -> _RecordPreconditions:
    """Verify commit reachability, gate verdict, chain proof, and typed debt capture (L93-R3/R4)."""

    reach_refusal, targets = _reachability_refusal(contract, commit, memory_commit)
    if reach_refusal is not None:
        return _RecordPreconditions(refusal=reach_refusal)
    evaluation = _evaluate_knowledge_gate(contract, commit, memory_commit, checkpoint=checkpoint)
    if evaluation.refusal is not None:
        return _RecordPreconditions(refusal=_gate_refusal_result(contract, evaluation))
    debt_record: dict[str, Any] | None = None
    verdict = evaluation.verdict
    if (
        not checkpoint
        and evaluation.debt_only
        and verdict is not None
        and contract.kind == "series"
    ):
        pre_pr_gate = verify_pre_pr_attestation(
            contract, code_commit=commit, memory_commit=memory_commit
        )
        debt_record = build_debt_record(
            DebtCaptureSpec(
                code_commit=commit,
                memory_commit=memory_commit,
                code_base=contract.code_base_commit,
                memory_base=contract.memory_base_commit,
                stale_entries=verdict.stale_entries,
                stale_documents=verdict.stale_documents,
                pre_pr_gate=pre_pr_gate,
                repair_route=DEFAULT_REPAIR_ROUTE,
                inherited_open_history=verdict.inherited_open_history,
            )
        )
    return _RecordPreconditions(
        targets=targets,
        verdict=verdict,
        debt_only=evaluation.debt_only,
        debt_record=debt_record,
    )


def _debt_payload_fields(
    debt_record: dict[str, Any] | None,
    verdict: LandingGateVerdict | None,
) -> dict[str, object]:
    """Extract consistent ``staleEntries``, ``staleDocuments``, and ``inheritedOpenHistory`` fields."""

    fields: dict[str, object] = {}
    if debt_record is not None:
        if isinstance(debt_record.get("staleEntriesAnswer"), dict):
            fields["staleEntries"] = debt_record["staleEntriesAnswer"]
        if isinstance(debt_record.get("staleDocumentsAnswer"), dict):
            fields["staleDocuments"] = debt_record["staleDocumentsAnswer"]
        inherited = debt_record.get("inheritedOpenHistory")
        if isinstance(inherited, list) and inherited:
            fields["inheritedOpenHistory"] = list(inherited)
        return fields
    if verdict is not None:
        if verdict.stale_documents is not None and verdict.stale_documents.answer is not None:
            fields["staleDocuments"] = verdict.stale_documents.answer
        if verdict.inherited_open_history:
            fields["inheritedOpenHistory"] = list(verdict.inherited_open_history)
    return fields


def _already_recorded_result(
    contract: WorktreeContract,
    payload: dict[str, str],
    *,
    checkpointed: bool,
) -> WorktreeCommandResult:
    """Reconcile an already-recorded landing with any staged post-landing debt sidecar."""

    stored_debt = matching_post_landing_debt(
        contract,
        code_commit=contract.integrated_code_commit,
        memory_commit=contract.integrated_memory_content_commit,
    )
    debt_fields = _debt_payload_fields(stored_debt, None)
    return WorktreeCommandResult(
        0,
        {
            **payload,
            "state": "already-recorded",
            "integrationStrategy": contract.integration_strategy,
            "landedCodeCommit": contract.integrated_code_commit,
            **debt_fields,
            "summary": (
                "This contract already records a checkpointed integration "
                f"(strategy {contract.integration_strategy!r}). The series is still open and "
                "cleanup is deliberately not pending, so the pull-request route has nothing "
                "to record; pass checkpoint=True to acknowledge a newer partial landing on a "
                "standing master, or complete the series through worktree_integrate."
                if checkpointed
                else "This contract already records a completed integration "
                f"(strategy {contract.integration_strategy!r}); nothing to record."
            ),
        },
    )


def _series_work_tips(
    contract: WorktreeContract, commit: str, memory_commit: str
) -> tuple[str, str]:
    try:
        code_tip = branch_commit(contract.code_repo_path, contract.code_work_branch)
    except RuntimeError:
        code_tip = commit
    memory_tip = memory_commit
    if contract.memory_mode == "external" and contract.memory_repo_path is not None:
        try:
            memory_tip = branch_commit(contract.memory_repo_path, contract.memory_work_branch)
        except RuntimeError:
            memory_tip = memory_commit
    return code_tip, memory_tip


def _early_record_state(
    contract: WorktreeContract,
    args: WorktreeArgs,
    payload: dict[str, str],
    *,
    commit: str,
    memory_commit: str,
) -> WorktreeCommandResult | None:
    if is_disabled_contract(contract):
        return opt_out_refusal_result(contract, "worktree_record_landing")
    abandoned_reason = abandoned_contract_reason(contract)
    if abandoned_reason is not None:
        return state_refusal_result(
            contract,
            state="refused",
            code=CONTRACT_ABANDONED_CODE,
            error=abandoned_reason,
        )
    if contract.integration_status == "completed":
        return _already_recorded_result(contract, payload, checkpointed=False)
    if contract.integration_status == "checkpointed" and _checkpointed_is_already_recorded(
        contract, args, commit=commit, memory_commit=memory_commit
    ):
        return _already_recorded_result(contract, payload, checkpointed=True)
    if args.checkpoint and contract.kind != "series":
        return state_refusal_result(
            contract,
            state="refused",
            code="contract-not-a-series",
            error="checkpoint=True partial-landing acknowledgement applies only to series contracts",
        )
    return None


def _checkpointed_is_already_recorded(
    contract: WorktreeContract,
    args: WorktreeArgs,
    *,
    commit: str,
    memory_commit: str,
) -> bool:
    same_pair = (
        bool(commit)
        and commit == contract.integrated_code_commit
        and memory_commit == contract.integrated_memory_content_commit
    )
    if args.checkpoint:
        return same_pair
    return not (contract.kind == "series" and is_master_final_completed(contract) and bool(commit))


def _publish_recorded_landing(
    contract: WorktreeContract,
    args: WorktreeArgs,
    preconditions: _RecordPreconditions,
    *,
    commit: str,
    memory_commit: str,
) -> WorktreeCommandResult:
    debt_fields = _debt_payload_fields(preconditions.debt_record, preconditions.verdict)
    stale_keys: tuple[str, ...] = ()
    if preconditions.debt_record is not None and preconditions.verdict is not None:
        stale_keys = tuple(entry.key for entry in preconditions.verdict.stale_entries)
        # Stage and fsync post-landing-debt.json BEFORE publishing integration_status="completed"
        # so an interruption on either side of landing_record.py reconciles cleanly (L93-R4).
        stage_post_landing_debt(
            contract,
            DebtCaptureSpec(
                code_commit=commit,
                memory_commit=memory_commit,
                code_base=contract.code_base_commit,
                memory_base=contract.memory_base_commit,
                stale_entries=preconditions.verdict.stale_entries,
                stale_documents=preconditions.verdict.stale_documents,
                pre_pr_gate=preconditions.debt_record["prePrGate"],
                repair_route=preconditions.debt_record["repairRoute"],
                inherited_open_history=preconditions.verdict.inherited_open_history,
            ),
        )
    elif not args.checkpoint:
        # Remove any stale sidecar from an earlier crash or partial checkpoint before publishing
        # a clean final landing (L93-R4).
        clear_post_landing_debt(contract)
    elif preconditions.verdict is not None and preconditions.verdict.stale_entries:
        stale_keys = tuple(entry.key for entry in preconditions.verdict.stale_entries)
    if args.checkpoint:
        # Stage partial-landings.json BEFORE publishing integration_status="checkpointed" so a
        # crash between contract publication and ack recording never splits merge-commit state.
        code_tip, memory_tip = _series_work_tips(contract, commit, memory_commit)
        record_partial_landing(
            contract,
            code_commit=commit,
            memory_commit=memory_commit,
            code_tip=code_tip,
            memory_tip=memory_tip,
        )
    updated = record_landed_integration(
        contract,
        landed=LandedIntegration(
            strategy=PR_STRATEGY,
            code_commit=commit,
            memory_content_commit=memory_commit,
        ),
        checkpoint=args.checkpoint,
        stale_entries=stale_keys,
    )
    return _recorded_success_result(
        contract,
        updated,
        args,
        preconditions=preconditions,
        debt_fields=debt_fields,
    )


def _recorded_success_result(
    contract: WorktreeContract,
    updated: WorktreeContract,
    args: WorktreeArgs,
    *,
    preconditions: _RecordPreconditions,
    debt_fields: dict[str, object],
) -> WorktreeCommandResult:
    commit = args.landed_code_commit.strip()
    memory_commit = args.landed_memory_content_commit.strip()
    empty_landing = commit == contract.code_base_commit and (
        contract.memory_mode != "external" or memory_commit == contract.memory_base_commit
    )
    recorded_payload: dict[str, object] = {
        **_identity_payload(updated),
        "state": "checkpointed" if args.checkpoint else "recorded",
        "integrationStrategy": updated.integration_strategy,
        "landedCodeCommit": commit,
        "landingTargets": list(preconditions.targets),
        **({"emptyLanding": True} if empty_landing else {}),
        **debt_fields,
        "summary": (
            f"Recorded partial integration of {commit} on {', '.join(preconditions.targets)} "
            "via the pull-request route; the standing master remains open."
            if args.checkpoint
            else f"Recorded integration of {commit} on {', '.join(preconditions.targets)} via the "
            "pull-request route. Cleanup and the series abandon guard now read this work as landed."
        ),
    }
    if "staleDocuments" not in recorded_payload:
        documents = landing_document_answer(
            updated,
            code_commit=commit,
            memory_commit=memory_commit,
            master_end=contract.kind == "series" and not args.checkpoint,
        )
        if documents is not None:
            recorded_payload["staleDocuments"] = documents
    briefs_problem = refresh_recorded_landing_memory_briefs(
        updated,
        code_commit=commit,
        memory_commit=memory_commit,
    )
    if briefs_problem is not None:
        recorded_payload["briefsProblem"] = briefs_problem
    return WorktreeCommandResult(0, recorded_payload)


def record_landing_result(args: WorktreeArgs) -> WorktreeCommandResult:
    if not args.approved and not args.dry_run:
        raise RuntimeError("recording a landing requires explicit developer approval")
    assert args.contract_path is not None
    contract = load_contract(args.contract_path)
    payload = _identity_payload(contract)
    commit = args.landed_code_commit.strip()
    memory_commit = args.landed_memory_content_commit.strip()
    early = _early_record_state(contract, args, payload, commit=commit, memory_commit=memory_commit)
    if early is not None:
        return early
    preconditions = _record_preconditions(
        contract, commit, memory_commit, checkpoint=args.checkpoint
    )
    if preconditions.refusal is not None:
        return preconditions.refusal
    if args.dry_run:
        debt_fields = _debt_payload_fields(preconditions.debt_record, preconditions.verdict)
        return WorktreeCommandResult(
            0,
            {
                **payload,
                "state": "would-record",
                "landedCodeCommit": commit,
                "landingTargets": list(preconditions.targets),
                **debt_fields,
                "summary": (
                    f"Would record partial landing {commit} on {', '.join(preconditions.targets)} "
                    "(standing master stays open)."
                    if args.checkpoint
                    else f"Would record {commit} as landed on {', '.join(preconditions.targets)}."
                ),
            },
        )
    return _publish_recorded_landing(
        contract, args, preconditions, commit=commit, memory_commit=memory_commit
    )
