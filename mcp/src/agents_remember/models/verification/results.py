"""Pure rank-2 formal verification readiness, bootstrap, and check result models."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import ConfigDict, StrictBool

from agents_remember.models.knowledge.base import KnowledgeModel
from agents_remember.models.knowledge_files.formal import FormalEngine, FormalRunEvidence
from agents_remember.models.knowledge_files.shapes import ContentHash

ReadinessStatus = Literal[
    "ready",
    "not_bootstrapped",
    "tampered",
    "unsupported_platform",
    "manifest_error",
]
BootstrapStatus = Literal[
    "bootstrapped",
    "already_ready",
    "unsupported_platform",
    "failed",
]
CheckStatus = Literal[
    "passed",
    "failed",
    "not_ready",
    "unsupported_platform",
    "invalid_package",
    "timeout",
    "error",
]
NegativeControlStage = Literal["none", "staging", "bend", "bendtt"]


class NegativeControlOutcome(KnowledgeModel):
    """Result of executing an optional false-control proof package."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    executed: StrictBool
    passed: StrictBool
    status: str
    detail: str
    stage: NegativeControlStage = "none"
    exitCode: int | None = None

    def to_payload(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)


class ReadinessReport(KnowledgeModel):
    """Read-only readiness inspection of the local formal verification toolchain cache."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ready: StrictBool
    status: ReadinessStatus
    engine: FormalEngine = "bend2"
    platform: str
    supportedPlatform: str
    resolutionId: str
    cacheRoot: str
    receiptPath: str
    detail: str
    remedy: str | None = None
    kernelBinarySha256: ContentHash | None = None

    def to_payload(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)

    def to_compact_summary(self) -> dict[str, Any]:
        """Single compact field surfaced by ``runtime_install`` within its 600-token bound."""

        return {
            "ready": self.ready,
            "status": self.status,
            "resolutionId": self.resolutionId,
        }


class BootstrapReport(KnowledgeModel):
    """Outcome of explicit ``agents-remember verification bootstrap``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: StrictBool
    status: BootstrapStatus
    engine: FormalEngine = "bend2"
    platform: str
    resolutionId: str
    cacheRoot: str
    receiptPath: str
    detail: str
    remedy: str | None = None
    kernelBinarySha256: ContentHash | None = None
    smokeEmittedSha256: ContentHash | None = None

    def to_payload(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)


class VerificationCheckResult(KnowledgeModel):
    """Result of running the isolated 2-subprocess Bend2 + BendTT checker on one package."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ok: StrictBool
    status: CheckStatus
    engine: FormalEngine = "bend2"
    platform: str
    resolutionId: str
    detail: str
    remedy: str | None = None
    packageId: str | None = None
    entrypoint: str | None = None
    sourceClosureSha256: ContentHash | None = None
    emittedBendttSha256: ContentHash | None = None
    kernelBinarySha256: ContentHash | None = None
    evidence: FormalRunEvidence | None = None
    negativeControl: NegativeControlOutcome | None = None
    diagnostics: tuple[str, ...] = ()

    def to_payload(self) -> dict[str, Any]:
        return self.model_dump(mode="json", exclude_none=True)


__all__ = [
    "BootstrapReport",
    "BootstrapStatus",
    "CheckStatus",
    "NegativeControlOutcome",
    "NegativeControlStage",
    "ReadinessReport",
    "ReadinessStatus",
    "VerificationCheckResult",
]
