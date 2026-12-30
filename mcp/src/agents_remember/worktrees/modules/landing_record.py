"""The single writer of a contract's terminal integration cell.

Both landing routes converge here. The local route (:mod:`...modules.integrate`) moves the code and
memory refs itself and then records what it moved. The PR route has no local ref movement at all --
``gh pr merge`` already moved them on the remote -- so its entry point records the commit it was
given, after proving it really is reachable from a landing target.

Keeping the cell and its commit triple behind one function is not tidiness. That cell is what
``worktree_cleanup`` requires before it will retire a branch, and what the series abandon guard
refuses to retire past, so two writers would mean two definitions of "landed" -- and the one that
was never called is the one that matters when someone later decides a half-finished master's work
was discarded.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from agents_remember.worktrees.attention_terminal_notices import (
    begin_landed_notice,
    confirm_notice,
    discard_notice,
)
from agents_remember.worktrees.integration.landing_debt.landing_policy import (
    StaleEntriesAction,
    evaluate_stale_entries_action,
)
from agents_remember.worktrees.worktree_contract import (
    ContractCells,
    WorktreeContract,
    amend_contract,
    write_contract,
)


@dataclass(frozen=True)
class LandedIntegration:
    """The facts one landing records: the route that performed it and the commits it moved."""

    strategy: str
    code_commit: str
    memory_content_commit: str = ""


def record_landed_integration(
    contract: WorktreeContract,
    *,
    landed: LandedIntegration,
    checkpoint: bool = False,
    stale_entries: tuple[str, ...] = (),
) -> WorktreeContract:
    """Publish that this contract's code landed, and return the updated contract.

    ``checkpoint`` selects *how much* landed, and it is the only difference between an unfinished master
    and a finished one. A checkpoint records ``checkpointed`` and deliberately leaves ``cleanup``
    alone, because nothing is being reclaimed; the final landing records ``completed`` and marks
    cleanup pending. Keeping both behind this one function is what stops the two routes drifting
    into two different meanings of "landed".
    """

    effective_stale = (
        tuple(stale_entries)
        if evaluate_stale_entries_action(has_stale_entries=bool(stale_entries))
        is StaleEntriesAction.RECORD
        else ()
    )
    cells = (
        ContractCells(integration_status="checkpointed", stale_entries=effective_stale)
        if checkpoint
        else ContractCells(
            integration_status="completed", cleanup="pending", stale_entries=effective_stale
        )
    )
    updated = amend_contract(
        replace(
            contract,
            integration_strategy=landed.strategy,
            integrated_code_commit=landed.code_commit,
            integrated_memory_content_commit=landed.memory_content_commit,
        ),
        cells,
    )
    # MIK-R200 rule 5: only the FINAL landing is a notice, captured at this native publication
    # boundary. The intent is taken before the write and confirmed after it, so a crash between
    # the two leaves a row the projection pass can settle against the contract it reads anyway.
    occurrence = (
        None
        if checkpoint
        else begin_landed_notice(updated, code_commit=landed.code_commit, strategy=landed.strategy)
    )
    try:
        write_contract(contract.contract_path, updated)
    except BaseException:
        if occurrence is not None:
            discard_notice(updated, occurrence)
        raise
    if occurrence is not None:
        confirm_notice(updated, occurrence)
    return updated
