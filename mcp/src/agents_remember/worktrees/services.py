"""Service ports the worktree lifecycle needs from packages above it.

Worktrees ranks below memory_quality and code_quality, so the
lifecycle modules never import them. The composition layer binds one
``WorktreeServices`` bundle (memory-quality gate,
citation-cache guard, knowledge validator,
knowledge crossing, knowledge worklist, the mandatory invariant gate, review-artifact cleanup) before
invoking worktree operations.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from agents_remember.certification.models import RailDefinition
from agents_remember.kernel.worktree_service_binding import (  # MIK-R204 @ v1 rule 3: one definition, re-exported
    WorktreeServicesUnboundError,
    bind_worktree_services,
    reset_worktree_services,
    worktree_services,
)
from agents_remember.models.task_document import CanonicalTaskObservation
from agents_remember.worktrees.worktree_contract import WorktreeContract

if TYPE_CHECKING:
    from agents_remember.worktrees.knowledge_validation import PairedCode


class TerminalCommit(Protocol):
    """The native terminal result that closes a rollbackable publication."""

    @property
    def committed(self) -> bool: ...

    def publish(self) -> None: ...


class TerminalGuard(Protocol):
    """The citation-cache terminal fence surface worktrees consume."""

    def preview(self) -> dict[str, object]: ...
    def complete(
        self,
        *,
        outcome: Literal["completed", "abandoned"],
        publish: Callable[[], None],
        rollback_publish: Callable[[], None],
        commit: TerminalCommit | None = None,
    ) -> Any: ...


class CitationGuardPort(Protocol):
    def guard(
        self,
        contract: WorktreeContract,
        *,
        requested_contract_path: Path,
        completed_contract_with_remains: bool = False,
    ) -> AbstractContextManager[TerminalGuard]: ...


class CertificationMemoryRailsPort(Protocol):
    """Bound provider of the R11 Gate-5 memory-domain rail population.

    The worktree layer may not import memory_quality; the composition layer
    (application/MCP/CLI) binds an adapter that derives the memory rails from
    the memory checker registries.  profile_id is the admitted selection
    identity the R11 registry profile freezes.
    """

    def memory_rails(self, profile_id: str) -> Sequence[RailDefinition]: ...


class MemoryQualityPort(Protocol):
    def observe_contract_task(self, contract: WorktreeContract) -> CanonicalTaskObservation: ...
    def check_groups(self) -> tuple[tuple[str, ...], tuple[str, ...]]: ...
    def drift_context(
        self,
        code_repository_root: Path,
        context: Any,
        detail_limit: int,
        *,
        unstamped_code_commit: str | None = None,
    ) -> Any: ...
    def run_check(
        self,
        onboarding_root: Path,
        *,
        checks: tuple[str, ...] | None,
        drift_context: Any,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class LeafPublication:
    """The memory trees of a commit that publishes a leaf (its closeout, direct landing, or the
    recorded landing of a leaf).

    ``candidate_tree`` is the exact tree, ``bases`` its comparison bases (the parent line's tip, so
    every record the leaf made is judged new). ``frozen`` are the commit(s) the candidate sits on
    when they are not bases: a history file closed there was closed by an earlier closeout of the
    same leaf that was not integrated, and stays frozen (L37 ruling of 2026-10-01T17:17:07, B).
    """

    candidate_tree: str
    bases: tuple[str, ...]
    frozen: tuple[str, ...] = ()


class KnowledgeValidationPort(Protocol):
    """The mandatory knowledge validator (MIK-R22), as a memory commit route calls it.

    The worktree layer may not import memory_quality; the composition layer binds
    ``memory_quality.knowledge_validator.commit_route.GitKnowledgeValidation``. It returns the
    refusal naming every violation, or ``None`` when the candidate tree may be committed.
    """

    def refusal(
        self,
        *,
        memory_repository: Path,
        candidate_tree: str,
        bases: Sequence[str],
        code_repository: Path,
        code_commit: str,
    ) -> str | None: ...

    def leaf_refusal(
        self,
        *,
        memory_repository: Path,
        publication: LeafPublication,
        code_repository: Path,
        code_commit: str,
    ) -> str | None:
        """The same, for a commit that publishes a leaf: the leaf's own history file is checked
        whatever its ``closed`` flag (MIK-R09), unless it is closed in a base or in the commit the
        candidate sits on."""
        ...


@dataclass(frozen=True)
class CrossingPlanView:
    """A crossing sync's knowledge half as the sync applies it (MIK-R24 rule 8).

    ``files`` maps modeled ``knowledge/`` and ``onboarding/`` paths to bytes
    (``None`` = delete). Git owns paths omitted from the plan.
    ``conflicts`` are ``(path, item, reason)`` triples for the curator, and
    ``conflict_versions`` the converted (base, own, incoming) bytes of each conflicted path.
    """

    files: dict[str, bytes | None]
    conflicts: tuple[tuple[str, str, str], ...]
    conflict_versions: dict[str, tuple[bytes | None, bytes | None, bytes | None]]
    report: dict[str, Any]


class CrossingStepFailed(RuntimeError):
    """A crossing step failed before the line was touched; the message names the step."""


@dataclass(frozen=True)
class CrossingRequest:
    """One crossing sync's three memory commits, its paired code commit, and who performs it."""

    memory_repository: Path
    sides: tuple[str, str, str]
    """(merge base, own side, incoming side) commits."""
    code_repository: Path
    code_commit: str
    owner_kind: Literal["leaf", "master"]
    owner_id: str


class KnowledgeCrossingPort(Protocol):
    """Rule 8 steps 1-4 over three memory commits; bound by the composition layer."""

    def plan(self, request: CrossingRequest) -> CrossingPlanView: ...


class KnowledgeWorklistPort(Protocol):
    """MIK-R08 rule 8: recompute and persist a leaf's worklist; bound by the composition layer.

    Returns the worklist's compact summary, or ``None`` where no worklist applies (both memory
    sides unconverted, or not a leaf). It never raises: an unanticipated failure is persisted as
    the ``incomplete`` worklist naming the run.
    """

    def recompute(self, contract: WorktreeContract) -> dict[str, Any] | None: ...


@dataclass(frozen=True)
class LandingGateRequest:
    """One landing the mandatory gate checks (MIK-R09 rules 3 and 4).

    ``memory_commit`` is the landed (or landing) memory commit, validated against ``memory_bases``:
    the parent line's memory tip for a master or checkpoint landing, the commit's own parents for a
    recorded landing. ``code_base`` is the parent line's code tip, whose merge base with
    ``code_commit`` starts the master's net code diff (``None``: no staleness check). A leaf's
    recorded landing names ``leaf_owner``, whose history file must be closed in ``memory_commit``.
    ``frozen`` are the commits whose closed history files an earlier closeout of that leaf closed
    (:class:`LeafPublication`): the caller names them only for the memory commit the leaf's
    contract records as its completed closeout, and a commit made by any other hand freezes
    nothing (L37 review R5-1). A master-level landing names ``series_contract`` (the series
    contract's path): every history file the landed commit newly closes must then be closed,
    owned by the master, and byte-identical to its owner's recorded publication (MIK-R52 rule 5).
    """

    memory_repository: Path
    memory_commit: str
    memory_bases: tuple[str, ...]
    code_repository: Path
    code_commit: str
    code_base: str | None = None
    leaf_owner: str | None = None
    frozen: tuple[str, ...] = ()
    series_contract: str | None = None
    master_end: bool = False
    """This landing finishes the master (MIK-R124 rule 8), rather than a checkpoint.

    A checkpoint lands the master's accumulated line and leaves the master open: it reports the
    documents the series made stale and refuses nothing for them. Only the landing that finishes
    the master refuses, and only it examines every document rather than the ones a change can move.
    """
    document_base: tuple[str, str] | None = None
    """Original code/memory pair for cumulative document debt, independent of validator bases."""


@dataclass(frozen=True)
class DirectGateSource:
    """The exact open history source selected before a direct landing closes it."""

    memory_repository: Path
    memory_head: str
    memory_tree: str
    code_commit: str
    owner: str
    history_path: str
    history_bytes: bytes


@dataclass(frozen=True)
class DirectGateVerdict:
    """The gate's verdict over a direct landing: whether it applies, whose leaf, and any refusal."""

    applies: bool
    owner: str | None
    refusal: str | None
    source: DirectGateSource | None = None


@dataclass(frozen=True)
class CandidateTrees:
    """Exact code and memory trees, with the memory commit when judging a committed pair."""

    code: str
    memory: str
    memory_commit: str | None = None


STALE_AT_LANDING_CODE = "knowledge-stale-at-landing"
UNVERIFIABLE_AT_LANDING_CODE = "knowledge-unverifiable-at-landing"
DEPENDENTS_STALE_CODE = "knowledge-dependents-stale-at-master-end"
POST_LANDING_DEBT_CODES: frozenset[str] = frozenset({STALE_AT_LANDING_CODE, DEPENDENTS_STALE_CODE})


@dataclass(frozen=True)
class LandingGateFinding:
    """One structured finding emitted by the landing knowledge gate (L93-R3)."""

    code: str
    path: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "path": self.path, "message": self.message}


@dataclass(frozen=True)
class StaleEntryDebt:
    """One stale realization or proof entry carried as post-landing debt (L93-R3/R4)."""

    path: str
    entry_id: str
    invariant_id: str
    message: str

    @property
    def key(self) -> str:
        return f"{self.path}#{self.entry_id}"

    @property
    def line(self) -> str:
        return f"- {self.path}: [{STALE_AT_LANDING_CODE}] {self.message}"


@dataclass(frozen=True)
class StaleDocumentsDebt:
    """Structured dependent-document staleness summary carried out of DocumentStaleness (L93-R3)."""

    count: int
    documents: tuple[str, ...]
    refused_since_base: tuple[str, ...] = ()
    refused_by_own_leaf: tuple[tuple[str, tuple[str, ...]], ...] = ()
    already_stale: tuple[str, ...] = ()
    repaired_on_parent: tuple[str, ...] = ()
    uncomputable: str | None = None
    unverifiable: tuple[str, ...] = ()
    answer: dict[str, Any] | None = None


@dataclass(frozen=True)
class LandingGateVerdict:
    """Typed landing knowledge-gate verdict separating findings, debt, and diagnostics (L93-R3)."""

    findings: tuple[LandingGateFinding, ...] = ()
    stale_entries: tuple[StaleEntryDebt, ...] = ()
    stale_documents: StaleDocumentsDebt | None = None
    inherited_open_history: tuple[str, ...] = ()

    @property
    def has_non_debt_findings(self) -> bool:
        return any(finding.code not in POST_LANDING_DEBT_CODES for finding in self.findings)

    @property
    def is_debt_only(self) -> bool:
        if not self.findings or self.has_non_debt_findings:
            return False
        return self.stale_documents is None or (
            self.stale_documents.uncomputable is None and not self.stale_documents.unverifiable
        )


@dataclass(frozen=True)
class SyncStaleEntryRequest:
    """Inputs for evaluating RLZ-*/PRF-* entry currentness on a finalized sync pair (L92-R4)."""

    memory_repository: Path
    memory_commit: str
    memory_bases: tuple[str, ...]
    code_repository: Path
    code_commit: str
    code_bases: tuple[str, ...] = ()
    extra_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class SyncStaleEntryItem:
    """One sync-staled or unverifiable RLZ-*/PRF-* entry (L92-R4)."""

    entry_id: str
    invariant: str
    path: str
    state: Literal["stale", "unverifiable"]
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {
            "entryId": self.entry_id,
            "invariant": self.invariant,
            "path": self.path,
            "state": self.state,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SyncStaleEntriesResult:
    """Typed sync-time RLZ-*/PRF-* evaluation distinguishing unreadable from zero debt (L92-R4)."""

    evaluated: bool
    entries: tuple[SyncStaleEntryItem, ...] = ()
    unreadable_reason: str | None = None


class KnowledgeGatePort(Protocol):
    """MIK-R09: the mandatory invariant gate at every route that commits or lands memory.

    Bound by the composition layer. Each method recomputes what it needs from the exact trees it is
    given (nothing persisted is trusted) and returns the refusal naming every finding, or ``None``.
    """

    def leaf_refusal(
        self,
        contract: WorktreeContract,
        candidate: CandidateTrees,
        *,
        parent_memory_tip: str | None,
        persist_worklist: bool = True,
    ) -> str | None: ...

    def direct_verdict(
        self,
        contract: WorktreeContract,
        *,
        code_commit: str,
        memory_tree: str,
        source: DirectGateSource | None = None,
        leaf_id: str | None = None,
    ) -> DirectGateVerdict: ...

    def direct_source(
        self,
        contract: WorktreeContract,
        *,
        code_commit: str,
        memory_tree: str,
        leaf_id: str | None = None,
    ) -> DirectGateVerdict: ...

    def landing_refusal(self, request: LandingGateRequest) -> str | None: ...

    def landing_verdict(self, request: LandingGateRequest) -> LandingGateVerdict: ...

    def sync_stale_entries(self, request: SyncStaleEntryRequest) -> SyncStaleEntriesResult: ...


@dataclass(frozen=True)
class ReviewArtifactCleanupRequest:
    """One archived task whose review artifacts are deleted (MIK-R25 rule 5, D17).

    ``task_root`` is the task's root as it is now (the archive location once it is archived);
    ``task_name`` is its directory name, the fallback task id. The repositories are the ones its
    series contract names; ``None`` is a repository the task does not have.
    """

    task_root: Path
    task_name: str
    code_repository: Path | None
    memory_repository: Path | None
    dry_run: bool
    #: The task's explainer folder (MIK-R186 rule 2), when the caller's task owns environments.
    #: ``None`` -- a leaf finalize, or a caller that was not told -- touches no explainer file:
    #: leaf finalize, abandon and cleanup never retire (rule 8).
    explainer_root: Path | None = None


class ReviewArtifactCleanupPort(Protocol):
    """MIK-R25 rule 5: delete an archived task's review refs and dataset copies; bound by composition.

    Returns the cleanup report the finalizer carries as ``taskArchive.reviewArtifacts``. It never
    raises for one artifact it could not delete: that artifact is listed under ``failures``.
    """

    def cleanup(self, request: ReviewArtifactCleanupRequest) -> dict[str, Any]: ...


@dataclass(frozen=True)
class WorktreeServices:
    memory_quality: MemoryQualityPort
    citation_guard: CitationGuardPort
    certification_memory_rails: CertificationMemoryRailsPort | None = None
    knowledge_validation: KnowledgeValidationPort | None = None
    knowledge_crossing: KnowledgeCrossingPort | None = None
    knowledge_worklist: KnowledgeWorklistPort | None = None
    review_artifact_cleanup: ReviewArtifactCleanupPort | None = None
    knowledge_gate: KnowledgeGatePort | None = None
    leaf_agent_archive: LeafAgentArchivePort | None = None
    file_briefs: Callable[[Path, PairedCode, Path], str | None] | None = None


def refresh_written_memory_briefs(
    memory_root: Path, paired_code: PairedCode, coordination_root: Path
) -> str | None:
    """Refresh derived output after publication and return any advisory failure."""

    try:
        refresh = worktree_services().file_briefs
    except WorktreeServicesUnboundError:
        return None
    return None if refresh is None else refresh(memory_root, paired_code, coordination_root)


class LeafAgentArchivePort(Protocol):
    """Census or archive recorded seats in the terminal contract's workspace."""

    def archive(
        self,
        contract: WorktreeContract,
        *,
        dry_run: bool = False,
        check_census: Callable[[], None] | None = None,
    ) -> dict[str, object]: ...


__all__ = [
    "DEPENDENTS_STALE_CODE",
    "POST_LANDING_DEBT_CODES",
    "STALE_AT_LANDING_CODE",
    "UNVERIFIABLE_AT_LANDING_CODE",
    "CertificationMemoryRailsPort",
    "CitationGuardPort",
    "CrossingPlanView",
    "CrossingRequest",
    "CrossingStepFailed",
    "DirectGateSource",
    "DirectGateVerdict",
    "KnowledgeCrossingPort",
    "KnowledgeGatePort",
    "KnowledgeValidationPort",
    "KnowledgeWorklistPort",
    "LandingGateFinding",
    "LandingGateRequest",
    "LandingGateVerdict",
    "MemoryQualityPort",
    "ReviewArtifactCleanupPort",
    "ReviewArtifactCleanupRequest",
    "StaleDocumentsDebt",
    "StaleEntryDebt",
    "SyncStaleEntriesResult",
    "SyncStaleEntryItem",
    "SyncStaleEntryRequest",
    "TerminalCommit",
    "TerminalGuard",
    "WorktreeServices",
    "WorktreeServicesUnboundError",
    "bind_worktree_services",
    "reset_worktree_services",
    "worktree_services",
]
