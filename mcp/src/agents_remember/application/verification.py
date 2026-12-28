"""Rank-21 application entry points for formal verification readiness, manifest, bootstrap, and check."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.memory_quality.verification import (
    DEFAULT_BOOTSTRAP_TIMEOUT_SECONDS,
    BootstrapOptions,
    CheckExecutionRequest,
    bootstrap_toolchain,
    check_readiness,
    load_toolchain_manifest,
    run_verification_check,
)
from agents_remember.models.knowledge_files.formal import FormalRunnerRole
from agents_remember.models.verification import (
    DEFAULT_VERIFICATION_TIMEOUT_SECONDS,
    BootstrapReport,
    ReadinessReport,
    ToolchainManifest,
    VerificationCheckResult,
)


@dataclass(frozen=True)
class VerificationBootstrapRequest:
    """Typed request for explicit ``agents-remember verification bootstrap``."""

    cache_root: Path | None = None
    force: bool = False
    timeout_seconds: float = DEFAULT_BOOTSTRAP_TIMEOUT_SECONDS


@dataclass(frozen=True)
class VerificationCheckRequest:
    """Typed request for ``agents-remember verification check``."""

    package_path: Path
    memory_root: Path | None = None
    entrypoint: str | None = None
    negative_control_path: Path | None = None
    runner_role: FormalRunnerRole = "curator"
    timeout_seconds: float = DEFAULT_VERIFICATION_TIMEOUT_SECONDS
    cache_root: Path | None = None


def verification_manifest() -> ToolchainManifest:
    """Return the validated offline packaged verification toolchain manifest."""

    return load_toolchain_manifest()


def verification_readiness(*, cache_root: Path | None = None) -> ReadinessReport:
    """Inspect local verification toolchain readiness read-only (never downloads)."""

    return check_readiness(cache_root=cache_root)


def verification_bootstrap(request: VerificationBootstrapRequest) -> BootstrapReport:
    """Execute explicit ``flock``-locked verification toolchain bootstrap."""

    return bootstrap_toolchain(
        BootstrapOptions(
            cache_root=request.cache_root,
            force=request.force,
            timeout_seconds=request.timeout_seconds,
        )
    )


def verification_check(request: VerificationCheckRequest) -> VerificationCheckResult:
    """Run an isolated read-only Bend2 + BendTT check against the verified local cache."""

    return run_verification_check(
        CheckExecutionRequest(
            package_path=request.package_path,
            memory_root=request.memory_root,
            entrypoint=request.entrypoint,
            negative_control_path=request.negative_control_path,
            runner_role=request.runner_role,
            timeout_seconds=request.timeout_seconds,
            cache_root=request.cache_root,
        )
    )


def verification_manifest_payload() -> dict[str, Any]:
    """Serialize the packaged offline verification manifest as a JSON-ready dict."""

    return dict(verification_manifest().to_payload())


__all__ = [
    "VerificationBootstrapRequest",
    "VerificationCheckRequest",
    "verification_bootstrap",
    "verification_check",
    "verification_manifest",
    "verification_manifest_payload",
    "verification_readiness",
]
