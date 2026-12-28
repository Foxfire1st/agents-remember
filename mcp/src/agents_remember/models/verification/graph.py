"""Rank-2 formal dependency graph protocol and impact report models.

Defines the minimal :class:`FormalGraphView` read interface shared by the tree-backed and
SQLite-backed adapters, together with the frozen impact-analysis value objects produced by the
single shared dependency-impact engine.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict

from agents_remember.models.knowledge_files.formal import (
    FormalException,
    FormalRunEvidence,
    FormalSourceFile,
)

FormalImpactTrigger = Literal[
    "code_or_anchor_changed",
    "guarantee_revised",
    "assumption_changed",
    "formal_source_changed",
    "upstream_claim_changed",
    "toolchain_changed",
]

FormalClaimStatus = Literal[
    "verified",
    "exception",
    "stale",
    "failed",
    "incomplete",
    "pending_reviewer_replay",
]

FORMAL_IMPACT_TRIGGERS: tuple[FormalImpactTrigger, ...] = (
    "code_or_anchor_changed",
    "guarantee_revised",
    "assumption_changed",
    "formal_source_changed",
    "upstream_claim_changed",
    "toolchain_changed",
)


@dataclass(frozen=True)
class FormalGraphProblem:
    """One unreadable or corrupted formal-graph input observed by a view."""

    input: str
    detail: str


@dataclass(frozen=True)
class FormalPackageNode:
    """Normalized proof-package snapshot exposed uniformly by both graph views."""

    id: str
    path: str
    revision: int
    status: str
    title: str
    engine: str
    toolchain_resolution_id: str
    entrypoint: str
    source_files: tuple[FormalSourceFile, ...]
    latest_run: FormalRunEvidence | None


@dataclass(frozen=True)
class FormalClaimNode:
    """Normalized formal-claim snapshot exposed uniformly by both graph views."""

    id: str
    path: str
    revision: int
    status: str
    title: str
    package_id: str
    declaration_name: str
    declaration_digest: str
    target_id: str
    target_revision: int
    assumptions: tuple[str, ...]
    code_scope: tuple[str, ...]
    depends_on_claims: tuple[str, ...]
    exception: FormalException | None
    clause_summary: str = ""
    uncovered_clauses: tuple[str, ...] = ()


@dataclass(frozen=True)
class FormalGuaranteeNode:
    """Normalized invariant or family target covered by a formal claim."""

    id: str
    kind: Literal["invariant", "family"]
    revision: int
    status: str
    content_digest: str
    requirement_refs: tuple[str, ...]
    anchor_paths: tuple[str, ...]
    members: tuple[str, ...] = ()


@dataclass(frozen=True)
class FormalAssumptionNode:
    """Normalized assumption record referenced by a formal claim."""

    id: str
    revision: int
    status: str
    content_digest: str
    current_stance: str | None
    linked_code_paths: tuple[str, ...]
    linked_record_ids: tuple[str, ...]
    proposition: str = ""
    current_reason: str | None = None


@runtime_checkable
class FormalGraphView(Protocol):
    """Minimal read-only formal dependency graph interface implemented by Tree and SQLite views."""

    def problems(self) -> tuple[FormalGraphProblem, ...]: ...

    def all_claims(self) -> tuple[FormalClaimNode, ...]: ...

    def claim(self, claim_id: str) -> FormalClaimNode | None: ...

    def package(self, package_id: str) -> FormalPackageNode | None: ...

    def guarantee(self, target_id: str) -> FormalGuaranteeNode | None: ...

    def assumption(self, assumption_id: str) -> FormalAssumptionNode | None: ...

    def record_revision_digest(self, record_id: str) -> tuple[int, str, str] | None: ...

    def claims_for_code_paths(self, paths: Collection[str]) -> tuple[str, ...]: ...

    def claims_for_targets(self, target_ids: Collection[str]) -> tuple[str, ...]: ...

    def claims_for_assumptions(self, assumption_ids: Collection[str]) -> tuple[str, ...]: ...

    def downstream_claims(self, claim_ids: Collection[str]) -> tuple[str, ...]: ...

    def formal_source_sha256(self, path: str) -> str | None: ...


class FormalTriggerHit(BaseModel):
    """One exact staleness/impact trigger hit on a formal claim."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    trigger: FormalImpactTrigger
    subject: str
    detail: str
    upstreamPath: tuple[str, ...] = ()


class FormalIncompleteDiagnostic(BaseModel):
    """One unreadable or missing formal-impact input that forces explicit ``incomplete`` state."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input: str
    detail: str
    claimId: str | None = None
    packageId: str | None = None


class FormalClaimImpact(BaseModel):
    """Impact and verification status for one formal claim across base and candidate snapshots."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    claimId: str
    packageId: str
    targetId: str
    targetRevision: int
    declarationName: str
    status: FormalClaimStatus
    triggers: tuple[FormalTriggerHit, ...] = ()
    hasException: bool = False
    exceptionValid: bool = False
    exceptionReason: str | None = None
    incompleteDiagnostics: tuple[FormalIncompleteDiagnostic, ...] = ()
    inBase: bool = False
    inCandidate: bool = False
    removedFromCandidate: bool = False
    needsReplay: bool = False


class FormalImpactReport(BaseModel):
    """Whole-population formal dependency impact report over a base/candidate pair."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    state: Literal["complete", "incomplete"]
    manifestResolutionId: str | None = None
    claims: tuple[FormalClaimImpact, ...] = ()
    affectedClaimIds: tuple[str, ...] = ()
    affectedPackageIds: tuple[str, ...] = ()
    incomplete: tuple[FormalIncompleteDiagnostic, ...] = ()

    @property
    def has_formal_surface(self) -> bool:
        return bool(self.claims or self.incomplete)

    def to_bundle_summary(self) -> dict[str, Any]:
        """Compact deterministic summary attached to ``ar-curation-bundle/v1``."""

        by_status: dict[str, int] = {}
        for claim in self.claims:
            by_status[claim.status] = by_status.get(claim.status, 0) + 1
        return {
            "state": self.state,
            "manifestResolutionId": self.manifestResolutionId,
            "totalClaims": len(self.claims),
            "affectedClaimCount": len(self.affectedClaimIds),
            "affectedPackageCount": len(self.affectedPackageIds),
            "statusCounts": dict(sorted(by_status.items())),
            "affectedClaimIds": list(self.affectedClaimIds),
            "affectedPackageIds": list(self.affectedPackageIds),
            "claims": [
                {
                    "claimId": claim.claimId,
                    "packageId": claim.packageId,
                    "targetId": claim.targetId,
                    "targetRevision": claim.targetRevision,
                    "declarationName": claim.declarationName,
                    "status": claim.status,
                    "triggers": [
                        {
                            "trigger": hit.trigger,
                            "subject": hit.subject,
                            "detail": hit.detail,
                            **(
                                {"upstreamPath": list(hit.upstreamPath)} if hit.upstreamPath else {}
                            ),
                        }
                        for hit in claim.triggers
                    ],
                    "hasException": claim.hasException,
                    "exceptionValid": claim.exceptionValid,
                    "needsReplay": claim.needsReplay,
                    **({"removedFromCandidate": True} if claim.removedFromCandidate else {}),
                }
                for claim in self.claims
            ],
            "incomplete": [
                {
                    "input": diag.input,
                    "detail": diag.detail,
                    **({"claimId": diag.claimId} if diag.claimId is not None else {}),
                    **({"packageId": diag.packageId} if diag.packageId is not None else {}),
                }
                for diag in self.incomplete
            ],
        }


__all__ = [
    "FORMAL_IMPACT_TRIGGERS",
    "FormalAssumptionNode",
    "FormalClaimImpact",
    "FormalClaimNode",
    "FormalClaimStatus",
    "FormalGraphProblem",
    "FormalGraphView",
    "FormalGuaranteeNode",
    "FormalImpactReport",
    "FormalImpactTrigger",
    "FormalIncompleteDiagnostic",
    "FormalPackageNode",
    "FormalTriggerHit",
]
