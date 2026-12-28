"""Formal proof-package, formal-claim, and replay-attestation models.

Rank-2 ``models`` module shared across knowledge records, review rounds,
knowledge validation, writing, and SQLite indexing without importing higher layers.
"""

from __future__ import annotations

import hashlib
from typing import Annotated, Any, Final, Literal

from pydantic import (
    AfterValidator,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StrictBool,
    StrictInt,
    model_serializer,
    model_validator,
)

from agents_remember.models.knowledge.base import PATH_MAX_LENGTH, KnowledgeModel
from agents_remember.models.knowledge_files.assumptions import DurableRef
from agents_remember.models.knowledge_files.ids import (
    AssumptionId,
    FormalClaimId,
    ProofPackageId,
)
from agents_remember.models.knowledge_files.shapes import (
    ContentHash,
    FamilyId,
    FileModel,
    GitBlobId,
    InvariantId,
    Label,
    RepositoryPath,
    Text,
    require_repository_path,
    require_unique,
)

FORMAL_SOURCES_PREFIX: Final = "knowledge/formal-sources/"

FormalEngine = Literal["bend2"]
FormalRunOutcome = Literal["passed", "failed"]
FormalRunnerRole = Literal["curator", "worker", "ci"]
FormalExceptionAuthorizer = Literal["developer"]
PositiveRevision = Annotated[StrictInt, Field(ge=1)]


def is_formal_source_path(path: str) -> bool:
    """Return True when ``path`` sits strictly beneath ``knowledge/formal-sources/``."""

    return path.startswith(FORMAL_SOURCES_PREFIX) and len(path) > len(FORMAL_SOURCES_PREFIX)


def validate_formal_source_path(value: str) -> str:
    """Require a plain relative POSIX path strictly inside ``knowledge/formal-sources/``."""

    checked = require_repository_path(value)
    if not is_formal_source_path(checked):
        raise ValueError(
            f"formal source path must sit strictly under {FORMAL_SOURCES_PREFIX!r}, not {value!r}"
        )
    return checked


def formal_bytes_sha256(data: bytes) -> str:
    """Return the canonical ``sha256:<hex>`` digest for raw formal source bytes."""

    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def formal_declaration_digest(emitted_name: str, signature_type: str) -> str:
    """Deterministic digest binding a checked declaration's emitted name and type signature."""

    material = f"{emitted_name} : {signature_type.strip()}".encode()
    return formal_bytes_sha256(material)


FormalSourcePath = Annotated[
    str,
    Field(min_length=1, max_length=PATH_MAX_LENGTH),
    AfterValidator(validate_formal_source_path),
]


class FormalSourceFile(FileModel):
    """One opaque proof source file bound by exact repository-relative path and byte SHA-256."""

    path: FormalSourcePath
    sha256: ContentHash


class CheckedDeclaration(FileModel):
    """One type-checked declaration attested in a proof package's latest run."""

    name: Label
    emittedName: Label
    declarationDigest: ContentHash


class FormalRunEvidence(FileModel):
    """Recorded formal checker run on a proof package.

    Uses ``outcome`` rather than ``status`` so recorded run results never collide
    with record lifecycle state words.
    """

    outcome: FormalRunOutcome
    executedAt: Label
    resolutionId: Label
    sourceClosureSha256: ContentHash
    emittedBendttSha256: ContentHash
    kernelBinarySha256: ContentHash
    negativeControlPassed: StrictBool
    runnerRole: FormalRunnerRole
    checkedDeclarations: tuple[CheckedDeclaration, ...] = ()

    @model_validator(mode="after")
    def _require_distinct_declarations(self) -> FormalRunEvidence:
        require_unique(
            tuple(item.name for item in self.checkedDeclarations),
            what="checkedDeclarations names",
        )
        require_unique(
            tuple(item.emittedName for item in self.checkedDeclarations),
            what="checkedDeclarations emittedNames",
        )
        return self


class GuaranteeRef(FileModel):
    """The invariant or family guarantee a formal claim covers, including uncovered clauses."""

    targetId: InvariantId | FamilyId
    targetRevision: PositiveRevision
    clauseSummary: Text
    uncoveredClauses: tuple[Text, ...] = ()


class FormalException(FileModel):
    """Explicit developer-authorized exception bound to exact target, code, and assumption versions."""

    authorizer: FormalExceptionAuthorizer
    task: Label
    reason: Text
    boundTargetRevision: PositiveRevision
    boundCodeScopeBlobs: dict[RepositoryPath, GitBlobId]
    boundAssumptionRevisions: dict[AssumptionId, PositiveRevision]
    recordedAt: Label


class FormalReplayRun(KnowledgeModel):
    """One read-only Reviewer formal replay observation recorded on a memory review round."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    packageId: ProofPackageId
    packageRevision: PositiveRevision
    sourceClosureSha256: ContentHash
    emittedBendttSha256: ContentHash
    resolutionId: Label
    outcome: FormalRunOutcome
    negativeControlPassed: StrictBool
    correspondenceReviewed: StrictBool
    evidenceRef: DurableRef | None = None

    @model_serializer(mode="wrap")
    def _omit_none_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return {key: val for key, val in handler(self).items() if val is not None}


class FormalReplayAttestation(KnowledgeModel):
    """Read-only Reviewer replay attestation persisted on memory ``ReviewRound``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    confirmed: StrictBool
    runs: tuple[FormalReplayRun, ...] = ()


__all__ = [
    "FORMAL_SOURCES_PREFIX",
    "AssumptionId",
    "CheckedDeclaration",
    "FormalClaimId",
    "FormalEngine",
    "FormalException",
    "FormalExceptionAuthorizer",
    "FormalReplayAttestation",
    "FormalReplayRun",
    "FormalRunEvidence",
    "FormalRunOutcome",
    "FormalRunnerRole",
    "FormalSourceFile",
    "FormalSourcePath",
    "GuaranteeRef",
    "PositiveRevision",
    "ProofPackageId",
    "formal_bytes_sha256",
    "formal_declaration_digest",
    "is_formal_source_path",
    "validate_formal_source_path",
]
