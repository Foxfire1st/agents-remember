"""Pure rank-2 formal verification toolchain manifest and install-receipt models."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Final, Literal

from pydantic import AfterValidator, ConfigDict, Field, StrictBool

from agents_remember.models.knowledge.base import KnowledgeModel
from agents_remember.models.knowledge_files.formal import (
    FormalEngine,
    formal_bytes_sha256,
)
from agents_remember.models.knowledge_files.shapes import (
    ContentHash,
    require_repository_path,
)

VERIFICATION_MANIFEST_SCHEMA: Final = "ar-verification-toolchain-manifest/v1"
VERIFICATION_RECEIPT_SCHEMA: Final = "ar-verification-install-receipt/v1"
VERIFICATION_CACHE_ENV: Final = "AR_VERIFICATION_CACHE"
SUPPORTED_VERIFICATION_PLATFORM: Final = "linux-x64"
DEFAULT_VERIFICATION_TIMEOUT_SECONDS: Final = 120.0


def _require_https_url(value: str) -> str:
    stripped = value.strip()
    if not stripped.startswith("https://") or len(stripped) <= len("https://"):
        raise ValueError(f"toolchain artifact URL must use https://, got {value!r}")
    return stripped


HttpsUrl = Annotated[str, Field(min_length=9, max_length=512), AfterValidator(_require_https_url)]
SafeRelativePath = Annotated[
    str, Field(min_length=1, max_length=256), AfterValidator(require_repository_path)
]
GitRevision40 = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
NonEmptyStr = Annotated[str, Field(min_length=1, max_length=256)]


def formal_source_closure_sha256(
    entrypoint: str,
    source_files: Sequence[tuple[str, str]],
) -> str:
    """Return canonical ``sha256:<hex>`` digest binding entrypoint and sorted (path, sha256) pairs."""

    ordered = sorted(source_files, key=lambda item: item[0])
    parts = [f"entrypoint\0{entrypoint}\n"]
    for relpath, digest in ordered:
        parts.append(f"{relpath}\0{digest}\n")
    return formal_bytes_sha256("".join(parts).encode("utf-8"))


class BendToolchainPin(KnowledgeModel):
    """Pinned Bend2 archive and verified payload digests (no hardcoded compiled kernel SHA)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: NonEmptyStr
    gitRevision: GitRevision40
    url: HttpsUrl
    archiveSha256: ContentHash
    binaryRelativePath: SafeRelativePath
    binarySha256: ContentHash
    baseBendRelativePath: SafeRelativePath
    baseBendSha256: ContentHash
    bendttLeanRelativePath: SafeRelativePath
    bendttLeanSha256: ContentHash
    effsRelativePath: SafeRelativePath
    effsTreeSha256: ContentHash


class LeanToolchainPin(KnowledgeModel):
    """Pinned Lean toolchain archive used to compile ``bendtt.lean`` locally during bootstrap."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: NonEmptyStr
    url: HttpsUrl
    archiveSha256: ContentHash
    leanRelativePath: SafeRelativePath
    leancRelativePath: SafeRelativePath


class SmokeVerificationPin(KnowledgeModel):
    """Deterministic positive and false-control smoke proofs verified during bootstrap."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    positiveSource: str = Field(min_length=1)
    expectedSmokeEmittedSha256: ContentHash
    expectedSmokeDeclarations: tuple[NonEmptyStr, ...] = Field(min_length=1)
    falseControlSource: str = Field(min_length=1)


class ToolchainManifest(KnowledgeModel):
    """Offline packaged manifest pinning Bend2 + Lean for ``linux-x64``."""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    schema_: Literal["ar-verification-toolchain-manifest/v1"] = Field(
        default=VERIFICATION_MANIFEST_SCHEMA, alias="schema"
    )
    engine: FormalEngine
    platform: Literal["linux-x64"]
    resolutionId: NonEmptyStr
    bend: BendToolchainPin
    lean: LeanToolchainPin
    smoke: SmokeVerificationPin

    def to_payload(self) -> dict[str, object]:
        return self.model_dump(mode="json", by_alias=True)


class InstallReceipt(KnowledgeModel):
    """Local receipt written by bootstrap binding the compiled ``bendtt`` binary SHA-256."""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    schema_: Literal["ar-verification-install-receipt/v1"] = Field(
        default=VERIFICATION_RECEIPT_SCHEMA, alias="schema"
    )
    resolutionId: NonEmptyStr
    engine: FormalEngine
    platform: NonEmptyStr
    bootstrappedAt: NonEmptyStr
    bendBinaryPath: SafeRelativePath
    bendBinarySha256: ContentHash
    baseBendPath: SafeRelativePath
    baseBendSha256: ContentHash
    bendttLeanPath: SafeRelativePath
    bendttLeanSha256: ContentHash
    effsPath: SafeRelativePath
    effsTreeSha256: ContentHash
    kernelBinaryPath: SafeRelativePath
    kernelBinarySha256: ContentHash
    smokeEmittedSha256: ContentHash
    smokePassed: StrictBool
    falseControlRejected: StrictBool

    def to_payload(self) -> dict[str, object]:
        return self.model_dump(mode="json", by_alias=True)


__all__ = [
    "DEFAULT_VERIFICATION_TIMEOUT_SECONDS",
    "SUPPORTED_VERIFICATION_PLATFORM",
    "VERIFICATION_CACHE_ENV",
    "VERIFICATION_MANIFEST_SCHEMA",
    "VERIFICATION_RECEIPT_SCHEMA",
    "BendToolchainPin",
    "InstallReceipt",
    "LeanToolchainPin",
    "SmokeVerificationPin",
    "ToolchainManifest",
    "formal_source_closure_sha256",
]
