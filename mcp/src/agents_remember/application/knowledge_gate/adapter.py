"""The composition-bound :class:`KnowledgeGatePort` of the worktree layer (MIK-R09)."""

from __future__ import annotations

from dataclasses import dataclass

from agents_remember.application.knowledge_gate.direct import direct_source, direct_verdict
from agents_remember.application.knowledge_gate.gate import (
    evaluate_leaf_gate,
    evaluate_pre_review_leaf_gate,
)
from agents_remember.application.knowledge_gate.landing import landing_refusal, landing_verdict
from agents_remember.application.knowledge_gate.sync_stale import evaluate_sync_stale_entries
from agents_remember.worktrees.services import (
    CandidateTrees,
    DirectGateSource,
    DirectGateVerdict,
    LandingGateRequest,
    LandingGateVerdict,
    SyncStaleEntriesResult,
    SyncStaleEntryRequest,
)
from agents_remember.worktrees.worktree_contract import WorktreeContract

__all__ = ["KnowledgeGate"]


@dataclass(frozen=True)
class KnowledgeGate:
    """Every route's gate: recompute over the exact trees, decide each item, validate."""

    def leaf_refusal(
        self,
        contract: WorktreeContract,
        candidate: CandidateTrees,
        *,
        parent_memory_tip: str | None,
        persist_worklist: bool = True,
    ) -> str | None:
        result = evaluate_leaf_gate(
            contract,
            candidate,
            parent_memory_tip=parent_memory_tip,
            persist_worklist=persist_worklist,
        )
        return None if result is None else result.refusal()

    def pre_review_leaf_refusal(
        self,
        contract: WorktreeContract,
        candidate: CandidateTrees,
        *,
        persist_worklist: bool = True,
    ) -> str | None:
        result = evaluate_pre_review_leaf_gate(
            contract,
            candidate,
            persist_worklist=persist_worklist,
        )
        return None if result is None else result.refusal()

    def direct_verdict(
        self,
        contract: WorktreeContract,
        *,
        code_commit: str,
        memory_tree: str,
        source: DirectGateSource | None = None,
        leaf_id: str | None = None,
    ) -> DirectGateVerdict:
        return direct_verdict(
            contract,
            code_commit=code_commit,
            memory_tree=memory_tree,
            source=source,
            leaf_id=leaf_id,
        )

    def direct_source(
        self,
        contract: WorktreeContract,
        *,
        code_commit: str,
        memory_tree: str,
        leaf_id: str | None = None,
    ) -> DirectGateVerdict:
        return direct_source(
            contract, code_commit=code_commit, memory_tree=memory_tree, leaf_id=leaf_id
        )

    def landing_refusal(self, request: LandingGateRequest) -> str | None:
        return landing_refusal(request)

    def landing_verdict(self, request: LandingGateRequest) -> LandingGateVerdict:
        return landing_verdict(request)

    def sync_stale_entries(self, request: SyncStaleEntryRequest) -> SyncStaleEntriesResult:
        return evaluate_sync_stale_entries(request)
