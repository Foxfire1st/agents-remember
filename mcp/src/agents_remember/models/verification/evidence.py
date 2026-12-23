"""Rank-2 shared formal evidence wire models (``GuaranteeFormalEvidence``).

Computed once by the single server-side :class:`FormalEvidenceReader` over
:class:`SqliteFormalGraphView` and exposed identically by ``knowledge_read`` and Intent Reviewer.
Strictly separate from test checks (``PRF-*`` / ``without_proof``) and preserving all 6 explicit
statuses without collapsing ``exception`` into ``verified`` or unreadable/partial inputs into
``unverified`` or ``verified``.
"""

from __future__ import annotations

from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from agents_remember.models.knowledge_files.formal import FormalSourceFile
from agents_remember.models.verification.graph import (
    FormalImpactTrigger,
    FormalIncompleteDiagnostic,
    FormalTriggerHit,
)

FormalEvidenceStatus = Literal[
    "verified",
    "stale",
    "failed",
    "unverified",
    "exception",
    "incomplete",
]

FORMAL_EVIDENCE_STATUSES: Final[tuple[FormalEvidenceStatus, ...]] = (
    "verified",
    "stale",
    "failed",
    "unverified",
    "exception",
    "incomplete",
)

FormalScopeState = Literal["declared", "partial", "unknown", "none"]
FormalTargetKind = Literal["invariant", "family", "assumption", "formal_claim", "proof_package"]

DEFAULT_COMPACT_CAP: Final = 8


def _put_bounded(
    payload: dict[str, Any],
    key: str,
    items: tuple[Any, ...],
    limit: int,
    *,
    always: bool = False,
) -> None:
    if not items and not always:
        return
    payload[key] = list(items[:limit])
    if len(items) > limit:
        payload[f"{key}Truncated"] = True


class FormalAssumptionEvidence(BaseModel):
    """Linked assumption standing and dispute summary attached to formal evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    revision: int
    status: str
    proposition: str = ""
    stance: str | None = None
    disputed: bool = False
    reason: str | None = None

    def to_compact_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.id,
            "status": self.status,
            "disputed": self.disputed,
        }
        if self.stance is not None:
            payload["stance"] = self.stance
        return payload


class FormalExceptionEvidence(BaseModel):
    """Developer-authorized exception binding summary on one formal claim."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    claimId: str
    valid: bool
    authorizer: str
    task: str
    reason: str
    recordedAt: str
    boundTargetRevision: int
    invalidReason: str | None = None

    def to_compact_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "claimId": self.claimId,
            "valid": self.valid,
            "authorizer": self.authorizer,
            "task": self.task,
            "reason": self.reason,
        }
        if self.invalidReason is not None:
            payload["invalidReason"] = self.invalidReason
        return payload


class FormalCheckedDeclarationEvidence(BaseModel):
    """One type-checked declaration attested on a proof package's latest run."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    emittedName: str
    declarationDigest: str


class FormalRunSummary(BaseModel):
    """Latest recorded formal checker run on a proof package."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    outcome: str
    executedAt: str
    resolutionId: str
    sourceClosureSha256: str
    emittedBendttSha256: str
    kernelBinarySha256: str
    negativeControlPassed: bool
    runnerRole: str
    checkedDeclarations: tuple[FormalCheckedDeclarationEvidence, ...] = ()


class FormalPackageEvidence(BaseModel):
    """Proof package metadata and latest run evidence backing one or more formal claims."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    path: str
    revision: int
    status: str
    title: str
    engine: str
    toolchainResolutionId: str
    entrypoint: str
    sourceFiles: tuple[FormalSourceFile, ...] = ()
    latestRun: FormalRunSummary | None = None

    def to_full_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)


class FormalClaimEvidence(BaseModel):
    """Evaluated formal evidence for one formal claim (``FCL-*``)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    claimId: str
    path: str
    revision: int
    title: str
    packageId: str
    targetId: str
    targetRevision: int
    declarationName: str
    declarationDigest: str
    status: FormalEvidenceStatus
    clauseSummary: str = ""
    uncoveredClauses: tuple[str, ...] = ()
    codeScope: tuple[str, ...] = ()
    assumptions: tuple[str, ...] = ()
    upstreamClaimIds: tuple[str, ...] = ()
    downstreamClaimIds: tuple[str, ...] = ()
    triggers: tuple[FormalTriggerHit, ...] = ()
    reasons: tuple[str, ...] = ()
    hasException: bool = False
    exceptionValid: bool = False
    exception: FormalExceptionEvidence | None = None
    incompleteDiagnostics: tuple[FormalIncompleteDiagnostic, ...] = ()
    sourcePaths: tuple[str, ...] = ()
    package: FormalPackageEvidence | None = None

    def to_full_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)


class GuaranteeFormalEvidence(BaseModel):
    """Server-computed formal evidence truth for one guarantee or formal-evidence target.

    Serialized identically by ``knowledge_read`` and Intent Reviewer. Strictly separate from test
    checks (``PRF-*`` / ``without_proof``).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    targetId: str
    targetKind: FormalTargetKind
    status: FormalEvidenceStatus
    scopeState: FormalScopeState
    claimCount: int = Field(ge=0)
    statusCounts: dict[str, int] = Field(default_factory=dict)
    claimIds: tuple[str, ...] = ()
    packageIds: tuple[str, ...] = ()
    triggers: tuple[FormalImpactTrigger, ...] = ()
    reasons: tuple[str, ...] = ()
    uncoveredClauses: tuple[str, ...] = ()
    assumptions: tuple[FormalAssumptionEvidence, ...] = ()
    disputedAssumptionIds: tuple[str, ...] = ()
    upstreamClaimIds: tuple[str, ...] = ()
    downstreamClaimIds: tuple[str, ...] = ()
    exceptions: tuple[FormalExceptionEvidence, ...] = ()
    sourcePaths: tuple[str, ...] = ()
    packages: tuple[FormalPackageEvidence, ...] = ()
    claims: tuple[FormalClaimEvidence, ...] = ()
    incompleteDiagnostics: tuple[FormalIncompleteDiagnostic, ...] = ()

    def to_full_dict(self) -> dict[str, Any]:
        """Full deterministic wire projection matching ``ReviewTreesResult`` serialization."""

        return self.model_dump(mode="json", exclude_none=True)

    def to_compact_dict(
        self, *, claim_cap: int = DEFAULT_COMPACT_CAP, list_cap: int = DEFAULT_COMPACT_CAP
    ) -> dict[str, Any]:
        """Bounded summary for compact ``knowledge_read`` views (omits hashes and run blobs)."""

        payload: dict[str, Any] = {
            "targetId": self.targetId,
            "targetKind": self.targetKind,
            "status": self.status,
            "scopeState": self.scopeState,
            "claimCount": self.claimCount,
            "statusCounts": dict(self.statusCounts),
        }
        _put_bounded(payload, "claimIds", self.claimIds, claim_cap, always=True)
        _put_bounded(payload, "packageIds", self.packageIds, list_cap)
        if self.triggers:
            payload["triggers"] = list(self.triggers)
        _put_bounded(payload, "reasons", self.reasons, list_cap)
        _put_bounded(payload, "uncoveredClauses", self.uncoveredClauses, list_cap)
        _put_bounded(payload, "disputedAssumptionIds", self.disputedAssumptionIds, list_cap)
        _put_bounded(
            payload,
            "assumptions",
            tuple(item.to_compact_dict() for item in self.assumptions),
            list_cap,
        )
        _put_bounded(payload, "upstreamClaimIds", self.upstreamClaimIds, list_cap)
        _put_bounded(payload, "downstreamClaimIds", self.downstreamClaimIds, list_cap)
        _put_bounded(
            payload,
            "exceptions",
            tuple(item.to_compact_dict() for item in self.exceptions),
            list_cap,
        )
        _put_bounded(payload, "sourcePaths", self.sourcePaths, list_cap)
        _put_bounded(
            payload,
            "incompleteDiagnostics",
            tuple(
                diag.model_dump(mode="json", exclude_none=True)
                for diag in self.incompleteDiagnostics
            ),
            list_cap,
        )
        return payload


class ReviewSideFormalEvidence(BaseModel):
    """Formal evidence for one side (``before`` or ``after``) of an Intent Reviewer comparison."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    side: Literal["before", "after"]
    state: Literal["available", "unavailable"]
    detail: str | None = None
    guarantees: dict[str, GuaranteeFormalEvidence] = Field(default_factory=dict)
    selector_map: dict[str, str] = Field(default_factory=dict)
    has_formal_surface: bool = False


class ReviewFormalEvidence(BaseModel):
    """Before/after server-computed formal evidence attached to ``ReviewTreesResult``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    before: ReviewSideFormalEvidence
    after: ReviewSideFormalEvidence


__all__ = [
    "DEFAULT_COMPACT_CAP",
    "FORMAL_EVIDENCE_STATUSES",
    "FormalAssumptionEvidence",
    "FormalCheckedDeclarationEvidence",
    "FormalClaimEvidence",
    "FormalEvidenceStatus",
    "FormalExceptionEvidence",
    "FormalPackageEvidence",
    "FormalRunSummary",
    "FormalScopeState",
    "FormalTargetKind",
    "GuaranteeFormalEvidence",
    "ReviewFormalEvidence",
    "ReviewSideFormalEvidence",
]
