"""The mandatory gate at the leaf and series integration routes.

MIK-R09 rule 4 (a master or checkpoint landing waits for valid, current knowledge) and MIK-R52
rule 3 (a leaf's integration judges its closeout pair once more). Preview and apply prove the
same gate before any ref moves; a refusal carries state ``knowledge-gate-refused`` and names
every finding. The cutover lock stays: unconverted memory is refused by it, never by the gate.
"""

from __future__ import annotations

import subprocess

from agents_remember.worktrees.disabled_memory import opt_out_refusal_result
from agents_remember.worktrees.integration.integration_ref_transaction import (
    IntegratedCommits,
    IntegrationSources,
)
from agents_remember.worktrees.integration.landing_debt.format import (
    bound_unstructured_refusal,
    rule_totals_dict,
)
from agents_remember.worktrees.integration.master_review_gate import blocked_integration_payload
from agents_remember.worktrees.knowledge_gate import (
    GateProbeError,
    LandingGateOutcome,
    converted_memory,
    landing_gate_verdict,
    leaf_cutover_refusal,
    master_document_base,
)
from agents_remember.worktrees.modules.args import WorktreeArgs
from agents_remember.worktrees.modules.closeout_external import leaf_pair_refusal
from agents_remember.worktrees.modules.models import WorktreeCommandResult
from agents_remember.worktrees.series_closeout import landed_chain_refusal
from agents_remember.worktrees.services import LandingGateRequest
from agents_remember.worktrees.worktree_contract import WorktreeContract

__all__ = ["integration_gate_block", "integration_gate_check"]


def _integration_gate_refusal_result(
    contract: WorktreeContract,
    refusal: str,
    outcome: LandingGateOutcome | None,
    *,
    verdict_is_blocker: bool,
    inherited_open: tuple[str, ...],
) -> WorktreeCommandResult:
    bounded_detail, was_bounded = (
        (refusal, False) if verdict_is_blocker else bound_unstructured_refusal(refusal)
    )
    summary_line = bounded_detail.splitlines()[0] if bounded_detail.splitlines() else bounded_detail
    # Keep summary single-line and nextStep compact so MCP wire projection does not duplicate
    # refusal text across summary, detail, and next.summary and overflow SHAPED_TOOL_BOUNDS (L93-R3).
    extra: dict[str, object] = {
        "code": "knowledge-gate-refused",
        "summary": summary_line,
        "nextStep": {"summary": "Resolve the knowledge-gate findings and retry."},
        "detail": bounded_detail,
    }
    if was_bounded:
        extra["fullDetail"] = refusal
    if verdict_is_blocker and outcome is not None and outcome.verdict is not None:
        extra["findings"] = [finding.to_dict() for finding in outcome.verdict.findings]
        extra["ruleTotals"] = rule_totals_dict(
            outcome.verdict.findings, outcome.verdict.stale_documents
        )
    if inherited_open:
        extra["inheritedOpenHistory"] = list(inherited_open)
    # A refusal alters neither the contract nor any file (MIK-R52 F02): the payload projects
    # the blocked decision in memory without persisting it, and the pair judgment above never
    # writes the recomputed worklist.
    return WorktreeCommandResult(
        2,
        blocked_integration_payload(
            contract,
            "knowledge-gate-refused",
            refusal,
            persist=False,
            developer_decision_required=False,
            **extra,
        ),
    )


def integration_gate_check(
    contract: WorktreeContract,
    args: WorktreeArgs,  # noqa: ARG001 - route args kept for interface stability; a refusal writes nothing in preview or apply (F02)
    commits: IntegratedCommits,
    sources: IntegrationSources,
    *,
    operation: str,
) -> tuple[WorktreeCommandResult | None, tuple[str, ...]]:
    """Evaluate the mandatory integration gate and return ``(block_result, inherited_open_history)``."""

    if contract.memory_mode != "external" or contract.memory_repo_path is None:
        if contract.memory_mode != "external":
            return opt_out_refusal_result(contract, operation), ()
        return None, ()
    outcome: LandingGateOutcome | None = None
    inherited_open: tuple[str, ...] = ()
    verdict_is_blocker = False
    if contract.kind != "series":
        refusal = _leaf_landing_lock(contract, commits, sources)
    else:
        master_end = operation != "worktree_checkpoint_landing"
        outcome = landing_gate_verdict(
            LandingGateRequest(
                memory_repository=contract.memory_repo_path,
                memory_commit=commits.memory_content,
                memory_bases=(sources.current_memory_source,),
                code_repository=contract.code_repo_path,
                code_commit=commits.code,
                code_base=sources.current_code_source,
                series_contract=contract.contract_path.as_posix(),
                # Only the landing that finishes the master refuses document debt (MIK-R124
                # rule 8); a checkpoint lands and leaves the master open, so it reports.
                master_end=master_end,
                document_base=(
                    master_document_base(
                        contract,
                        code_commit=commits.code,
                        memory_commit=commits.memory_content,
                    )
                    if master_end
                    else None
                ),
            )
        )
        if outcome.verdict is not None:
            inherited_open = outcome.verdict.inherited_open_history
        refusal = outcome.combined_refusal(commits.memory_content)
        verdict_is_blocker = (
            outcome.hard_refusal is None
            and outcome.verdict is not None
            and bool(outcome.verdict.findings)
        )
        if refusal is None:
            # MIK-R52 rule 4: the master's line holds only judged leaf publications and what
            # came from its parent line. The final landing proves the full chain; a checkpoint
            # proves it over the leaves that have landed. Unconverted lines keep the prior
            # behavior (MIK-R46).
            refusal = _series_chain_refusal(
                contract,
                commits,
                require_all=operation != "worktree_checkpoint_landing",
                checkpoint=(operation == "worktree_checkpoint_landing"),
            )
    if refusal is None:
        return None, inherited_open
    return (
        _integration_gate_refusal_result(
            contract,
            refusal,
            outcome,
            verdict_is_blocker=verdict_is_blocker,
            inherited_open=inherited_open,
        ),
        inherited_open,
    )


def integration_gate_block(
    contract: WorktreeContract,
    args: WorktreeArgs,
    commits: IntegratedCommits,
    sources: IntegrationSources,
    *,
    operation: str,
) -> WorktreeCommandResult | None:
    """MIK-R09 rule 4: a master or checkpoint landing waits for valid, current knowledge."""

    blocked, _inherited = integration_gate_check(
        contract, args, commits, sources, operation=operation
    )
    return blocked


def _series_chain_refusal(
    contract: WorktreeContract,
    commits: IntegratedCommits,
    *,
    require_all: bool,
    checkpoint: bool = False,
) -> str | None:
    """The landing chain proof for a series integration route (MIK-R52 rule 4).

    Converted lines prove the chain over the landed leaves up to the landing pair; unconverted
    lines keep the prior behavior (MIK-R46), and a line the marker probe cannot read refuses.
    """

    assert contract.memory_repo_path is not None
    try:
        converted = converted_memory(
            contract.memory_repo_path, commits.memory_content, contract.memory_base_commit
        )
    except GateProbeError as error:
        return str(error)
    if not converted:
        return None
    return landed_chain_refusal(
        contract,
        code_tip=commits.code,
        memory_tip=commits.memory_content,
        require_all=require_all,
        checkpoint=checkpoint,
    )


def _leaf_landing_lock(
    contract: WorktreeContract, commits: IntegratedCommits, sources: IntegrationSources
) -> str | None:
    """The leaf's landing lock: the cutover lock (MIK-R09 rule 6) and the pair judgment (MIK-R52).

    A leaf's memory commit was gated at its closeout, but the landing judges the closeout cell's
    pair once more: a contract edited by hand, or a closeout made by an older build, lands
    unjudged otherwise (MIK-R52 rule 3, settled G1). Converted memory that holds no converted side
    is still refused only by the cutover lock, when neither the landed commit nor the line it
    lands on holds the layout marker and the repository holds converted memory elsewhere.
    """

    if not commits.memory_content:
        return None  # no memory lands
    assert contract.memory_repo_path is not None
    try:
        if converted_memory(
            contract.memory_repo_path, commits.memory_content, sources.current_memory_source
        ):
            return _closeout_pair_refusal(contract, commits, sources)
    except GateProbeError as error:
        return str(error)
    return leaf_cutover_refusal(contract, "the leaf's integration")


def _closeout_pair_refusal(
    contract: WorktreeContract, commits: IntegratedCommits, sources: IntegrationSources
) -> str | None:
    """Judge the closeout cell's pair exactly as the closeout judged its candidate (MIK-R52 rule 3).

    The validator runs as a leaf publication and the gate recomputes the worklist over the two
    commits' trees, with the parent line's memory tip as base. ``None`` when the pair passes; the
    refusal naming every finding when it does not. A base or side Git cannot read refuses as an
    unreadable input.
    """

    base = sources.current_memory_source
    if not base:
        return (
            "the leaf's integration refused: the parent memory line's tip is unknown, so the "
            "closeout pair cannot be judged (MIK-R52 rule 3); sync the leaf so the contract "
            "names its source line, then retry the integration"
        )
    try:
        return leaf_pair_refusal(
            contract,
            code_commit=commits.code,
            memory_commit=commits.memory_content,
            bases=(base,),
            persist_worklist=False,
        )
    except (RuntimeError, subprocess.SubprocessError) as error:
        return str(error)
