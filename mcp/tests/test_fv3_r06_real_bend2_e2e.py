"""Real installed Bend2 v2.0.41 + Lean v4.34.0 bendtt end-to-end acceptance suite.

Skips cleanly on non-linux-x64 hosts or when offline network bootstrap is unavailable; never
silently skips on integrity, compilation, or smoke-check regressions.
"""

from __future__ import annotations

import os
import pwd
from pathlib import Path

import pytest
from agents_remember.application.verification import (
    VerificationBootstrapRequest,
    verification_bootstrap,
    verification_manifest,
    verification_readiness,
)
from agents_remember.memory_quality.verification import current_platform_id
from agents_remember.models.verification import SUPPORTED_VERIFICATION_PLATFORM
from fv3_r06_e2e_support import (
    FormalRunnerHandle,
    assert_blocking_gate_and_developer_exception,
    assert_premise_change_reopens_while_bend_passes,
    assert_shared_guarantee_evidence_parity,
    assert_workflow_a_in_development,
    assert_workflow_b_later_proof_after_disposal,
)


def _host_readonly_cache_root() -> Path | None:
    try:
        real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except KeyError:
        return None
    candidate = real_home / ".cache" / "agents-remember" / "verification"
    return candidate if candidate.is_dir() else None


@pytest.fixture(scope="module")
def real_bend2_runner(tmp_path_factory: pytest.TempPathFactory) -> FormalRunnerHandle:
    platform_id = current_platform_id()
    if platform_id != SUPPORTED_VERIFICATION_PLATFORM:
        pytest.skip(
            f"real Bend2 E2E requires {SUPPORTED_VERIFICATION_PLATFORM}; host is {platform_id}"
        )

    manifest = verification_manifest()
    cache_root: Path | None = None
    host_cache = _host_readonly_cache_root()
    if host_cache is not None and verification_readiness(cache_root=host_cache).ready:
        cache_root = host_cache

    if cache_root is None:
        cache_root = tmp_path_factory.mktemp("real-bend2-verification-cache")
        report = verification_bootstrap(VerificationBootstrapRequest(cache_root=cache_root))
        if not report.ok:
            if "failed to download" in report.detail.lower():
                pytest.skip(f"real Bend2 toolchain unavailable offline: {report.detail}")
            pytest.fail(f"real Bend2 bootstrap failed ({report.status}): {report.detail}")

    readiness = verification_readiness(cache_root=cache_root)
    assert readiness.ready is True, readiness.detail
    assert readiness.resolutionId == manifest.resolutionId
    return FormalRunnerHandle(
        cache_root=cache_root,
        manifest=None,
        positive_source=manifest.smoke.positiveSource,
        negative_source=manifest.smoke.falseControlSource,
        declaration_name=manifest.smoke.expectedSmokeDeclarations[0],
        resolution_id=manifest.resolutionId,
    )


def test_real_bend2_workflow_a_in_development_proof(
    tmp_path: Path, real_bend2_runner: FormalRunnerHandle
) -> None:
    assert_workflow_a_in_development(tmp_path, real_bend2_runner)


def test_real_bend2_workflow_b_later_proof_after_workspace_disposal(
    tmp_path: Path, real_bend2_runner: FormalRunnerHandle
) -> None:
    assert_workflow_b_later_proof_after_disposal(tmp_path, real_bend2_runner)


def test_real_bend2_premise_change_reopens_claim_while_bend_still_checks(
    tmp_path: Path, real_bend2_runner: FormalRunnerHandle
) -> None:
    assert_premise_change_reopens_while_bend_passes(tmp_path, real_bend2_runner)


def test_real_bend2_blocking_gate_and_developer_authorized_formal_exception(
    tmp_path: Path, real_bend2_runner: FormalRunnerHandle
) -> None:
    assert_blocking_gate_and_developer_exception(tmp_path, real_bend2_runner)


def test_real_bend2_shared_guarantee_evidence_parity_across_reader_and_review(
    tmp_path: Path, real_bend2_runner: FormalRunnerHandle
) -> None:
    assert_shared_guarantee_evidence_parity(tmp_path, real_bend2_runner)
