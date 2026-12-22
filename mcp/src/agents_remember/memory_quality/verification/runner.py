"""Isolated read-only 2-subprocess Bend2 + BendTT runner with targeted negative-control checks."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from agents_remember.errors import VerificationError
from agents_remember.memory_quality.verification.headers import scan_emitted_headers
from agents_remember.memory_quality.verification.manifest import (
    current_platform_id,
    verify_installed_toolchain,
)
from agents_remember.memory_quality.verification.staging import (
    StagedPackageSpec,
    SubprocessOutcome,
    allowlisted_subprocess_env,
    isolated_readonly_stage,
    load_package_spec,
    run_bounded_subprocess,
)
from agents_remember.models.knowledge_files.formal import (
    CheckedDeclaration,
    FormalRunEvidence,
    FormalRunnerRole,
    formal_bytes_sha256,
)
from agents_remember.models.verification import (
    DEFAULT_VERIFICATION_TIMEOUT_SECONDS,
    CheckStatus,
    NegativeControlOutcome,
    NegativeControlStage,
    ToolchainManifest,
    VerificationCheckResult,
)

_ALL_PROOFS_CHECK: Final = "ALL PROOFS CHECK"
_SOME_PROOFS_FAIL: Final = "SOME PROOFS FAIL"
_EMIT_WARNING_NEEDLES: Final = (
    "todo found",
    "todos found",
    "bendtt: out of scope",
    "safe_emit",
)
_INFRA_REJECTION_NEEDLES: Final = (
    "no such file",
    "enoent",
    "eacces",
    "eisdir",
    "permission denied",
    "cannot open",
    "cannot read",
    "todo found",
    "todos found",
    "bendtt: out of scope",
    "safe_emit",
    "unknown option",
    "usage:",
    "bend runs on bun",
    "bendtt infrastructure",
    "uncaught exception",
)
_PROOF_REJECTION_INDICATORS: Final = (
    "- expected",
    "- observed",
    "location:",
    "mismatch",
    "type",
    "proof",
    "affine",
    "termination",
    "does not descend",
    "unbound",
    "unknown def",
    "cannot",
    "in ",
)


@dataclass(frozen=True)
class BinaryCheckConfig:
    """Typed parameters for running verified ``bend`` + ``bendtt`` binaries on a staged closure."""

    bend_bin: Path
    bendtt_bin: Path
    resolution_id: str
    kernel_binary_sha256: str
    platform_id: str
    runner_role: FormalRunnerRole = "curator"
    timeout_seconds: float = DEFAULT_VERIFICATION_TIMEOUT_SECONDS


@dataclass(frozen=True)
class CheckExecutionRequest:
    """Typed request for running a verified local formal check."""

    package_path: Path
    memory_root: Path | None = None
    entrypoint: str | None = None
    negative_control_path: Path | None = None
    runner_role: FormalRunnerRole = "curator"
    timeout_seconds: float = DEFAULT_VERIFICATION_TIMEOUT_SECONDS
    cache_root: Path | None = None
    manifest: ToolchainManifest | None = None
    platform_id: str | None = None


@dataclass(frozen=True)
class _FailureDetail:
    """Bundled failure details for constructing a fail-closed check result."""

    status: CheckStatus
    detail: str
    emitted_sha: str | None = None
    diagnostics: tuple[str, ...] = ()
    evidence: FormalRunEvidence | None = None
    negative_control: NegativeControlOutcome | None = None


@dataclass(frozen=True)
class _EmittedArtifact:
    """Verified BendTT output produced by subprocess 1 before kernel checking."""

    path: Path
    sha256: str
    declarations: tuple[CheckedDeclaration, ...]


def _detect_bend_emit_warning(stderr: str) -> str | None:
    for raw_line in stderr.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        lowered = raw_line.lower()
        if any(needle in lowered for needle in _EMIT_WARNING_NEEDLES):
            return raw_line.strip()
    return None


def _has_exact_stdout_line(stdout: str, target: str) -> bool:
    normalized = stdout.replace("\r\n", "\n").replace("\r", "\n")
    return any(line.strip() == target for line in normalized.split("\n"))


def _nc_fail(
    status: str,
    detail: str,
    stage: NegativeControlStage,
    exit_code: int | None = None,
) -> NegativeControlOutcome:
    return NegativeControlOutcome(
        executed=True,
        passed=False,
        status=status,
        detail=detail,
        stage=stage,
        exitCode=exit_code,
    )


def _classify_negative_control_bend(outcome: SubprocessOutcome) -> NegativeControlOutcome:
    if outcome.launch_error is not None:
        return _nc_fail(
            "negative_control_launch_error",
            f"bend launch error on negative control: {outcome.launch_error}",
            "bend",
        )
    if outcome.timed_out:
        return _nc_fail(
            "negative_control_timeout",
            "negative control timed out in bend (timeout is not proof rejection)",
            "bend",
            outcome.exit_code,
        )
    combined = f"{outcome.stdout}\n{outcome.stderr}"
    lowered = combined.lower()
    if outcome.exit_code != 1:
        return _nc_fail(
            "negative_control_unexpected_exit",
            f"negative control exited with non-proof status {outcome.exit_code}",
            "bend",
            outcome.exit_code,
        )
    if any(needle in lowered for needle in _INFRA_REJECTION_NEEDLES):
        return _nc_fail(
            "negative_control_infra_or_incomplete",
            f"negative control failed due to I/O, usage, or incomplete code: {combined.strip()[:240]}",
            "bend",
            outcome.exit_code,
        )
    if _SOME_PROOFS_FAIL in combined and any(
        marker in lowered for marker in _PROOF_REJECTION_INDICATORS
    ):
        return NegativeControlOutcome(
            executed=True,
            passed=True,
            status="rejected_by_bend",
            detail="negative control rejected with targeted Bend2 proof/typecheck diagnostics",
            stage="bend",
            exitCode=outcome.exit_code,
        )
    return _nc_fail(
        "negative_control_unclassified_failure",
        f"negative control exit 1 lacked targeted proof rejection diagnostics: {combined.strip()[:240]}",
        "bend",
        outcome.exit_code,
    )


def _classify_negative_control_bendtt(outcome: SubprocessOutcome) -> NegativeControlOutcome:
    if outcome.launch_error is not None:
        return _nc_fail(
            "negative_control_launch_error",
            f"bendtt launch error on negative control: {outcome.launch_error}",
            "bendtt",
        )
    if outcome.timed_out:
        return _nc_fail(
            "negative_control_timeout",
            "negative control timed out in bendtt (timeout is not proof rejection)",
            "bendtt",
            outcome.exit_code,
        )
    if outcome.exit_code == 0 or _has_exact_stdout_line(outcome.stdout, _ALL_PROOFS_CHECK):
        return _nc_fail(
            "negative_control_accepted",
            "negative control was unexpectedly accepted by bendtt",
            "bendtt",
            outcome.exit_code,
        )
    combined = f"{outcome.stdout}\n{outcome.stderr}"
    lowered = combined.lower()
    if (
        outcome.exit_code == 1
        and outcome.stdout.lstrip().startswith(_SOME_PROOFS_FAIL)
        and not any(needle in lowered for needle in _INFRA_REJECTION_NEEDLES)
    ):
        return NegativeControlOutcome(
            executed=True,
            passed=True,
            status="rejected_by_bendtt",
            detail="negative control rejected by bendtt kernel with SOME PROOFS FAIL diagnostics",
            stage="bendtt",
            exitCode=outcome.exit_code,
        )
    return _nc_fail(
        "negative_control_unclassified_failure",
        f"negative control bendtt failure lacked targeted kernel rejection: {combined.strip()[:240]}",
        "bendtt",
        outcome.exit_code,
    )


def _run_negative_control(
    spec: StagedPackageSpec,
    *,
    bend_bin: Path,
    bendtt_bin: Path,
    timeout_seconds: float,
) -> NegativeControlOutcome:
    with isolated_readonly_stage(spec) as (staged_entry, out_dir, home_dir):
        env = allowlisted_subprocess_env(home_dir, out_dir)
        out_bendtt = out_dir / "negative_control.bendtt"
        bend_res = run_bounded_subprocess(
            (str(bend_bin), str(staged_entry), "-o", str(out_bendtt)),
            cwd=out_dir,
            env=env,
            timeout_seconds=timeout_seconds,
        )
        if bend_res.launch_error is not None or bend_res.timed_out or bend_res.exit_code != 0:
            return _classify_negative_control_bend(bend_res)
        warning = _detect_bend_emit_warning(bend_res.stderr)
        if warning is not None:
            return _nc_fail(
                "negative_control_incomplete_or_oos",
                f"negative control emitted TODO/out-of-scope warning instead of proof rejection: {warning}",
                "bend",
                bend_res.exit_code,
            )
        if not out_bendtt.is_file() or out_bendtt.stat().st_size == 0:
            return _nc_fail(
                "negative_control_empty_emit",
                "negative control emitted empty BendTT output without proof rejection",
                "bend",
                bend_res.exit_code,
            )
        kernel_res = run_bounded_subprocess(
            (str(bendtt_bin), str(out_bendtt)),
            cwd=out_dir,
            env=env,
            timeout_seconds=timeout_seconds,
        )
        return _classify_negative_control_bendtt(kernel_res)


def _fail_result(
    spec: StagedPackageSpec,
    config: BinaryCheckConfig,
    failure: _FailureDetail,
) -> VerificationCheckResult:
    return VerificationCheckResult(
        ok=False,
        status=failure.status,
        platform=config.platform_id,
        resolutionId=config.resolution_id,
        detail=failure.detail,
        packageId=spec.package_id,
        entrypoint=spec.entrypoint,
        sourceClosureSha256=spec.source_closure_sha256,
        emittedBendttSha256=failure.emitted_sha,
        kernelBinarySha256=config.kernel_binary_sha256,
        evidence=failure.evidence,
        negativeControl=failure.negative_control,
        diagnostics=failure.diagnostics,
    )


def _check_bend_outcome(
    bend_res: SubprocessOutcome, timeout_seconds: float
) -> _FailureDetail | None:
    if bend_res.launch_error is not None:
        return _FailureDetail("error", f"failed to execute bend binary: {bend_res.launch_error}")
    if bend_res.timed_out:
        return _FailureDetail("timeout", f"bend timed out after {timeout_seconds}s")
    if bend_res.exit_code != 0:
        diag = (bend_res.stderr or bend_res.stdout).strip()[:500]
        return _FailureDetail(
            "failed",
            f"bend exited with status {bend_res.exit_code}",
            diagnostics=(diag,) if diag else (),
        )
    warning = _detect_bend_emit_warning(bend_res.stderr)
    if warning is not None:
        return _FailureDetail(
            "failed",
            f"bend emitted disallowed TODO/safe_emit omission warning: {warning}",
            diagnostics=(bend_res.stderr.strip()[:500],),
        )
    return None


def _run_bend_emit_step(
    spec: StagedPackageSpec,
    config: BinaryCheckConfig,
    staged_entry: Path,
    out_dir: Path,
    env: Mapping[str, str],
) -> _EmittedArtifact | VerificationCheckResult:
    out_bendtt = out_dir / "emitted.bendtt"
    bend_res = run_bounded_subprocess(
        (str(config.bend_bin), str(staged_entry), "-o", str(out_bendtt)),
        cwd=out_dir,
        env=env,
        timeout_seconds=config.timeout_seconds,
    )
    failure = _check_bend_outcome(bend_res, config.timeout_seconds)
    if failure is not None:
        return _fail_result(spec, config, failure)
    if not out_bendtt.is_file():
        return _fail_result(
            spec,
            config,
            _FailureDetail("failed", "bend exited 0 without creating emitted .bendtt file"),
        )
    emitted_bytes = out_bendtt.read_bytes()
    emitted_sha = formal_bytes_sha256(emitted_bytes)
    try:
        checked_declarations = scan_emitted_headers(emitted_bytes.decode("utf-8"))
    except (UnicodeDecodeError, VerificationError) as error:
        return _fail_result(
            spec,
            config,
            _FailureDetail(
                "failed",
                f"emitted .bendtt header scan failed: {error}",
                emitted_sha=emitted_sha,
            ),
        )
    return _EmittedArtifact(out_bendtt, emitted_sha, checked_declarations)


def _run_bendtt_kernel_step(
    spec: StagedPackageSpec,
    config: BinaryCheckConfig,
    emitted: _EmittedArtifact,
    out_dir: Path,
    env: Mapping[str, str],
) -> VerificationCheckResult | None:
    kernel_res = run_bounded_subprocess(
        (str(config.bendtt_bin), str(emitted.path)),
        cwd=out_dir,
        env=env,
        timeout_seconds=config.timeout_seconds,
    )
    if kernel_res.launch_error is not None:
        return _fail_result(
            spec,
            config,
            _FailureDetail(
                "error",
                f"failed to execute bendtt kernel binary: {kernel_res.launch_error}",
                emitted_sha=emitted.sha256,
            ),
        )
    if kernel_res.timed_out:
        return _fail_result(
            spec,
            config,
            _FailureDetail(
                "timeout",
                f"bendtt kernel timed out after {config.timeout_seconds}s",
                emitted_sha=emitted.sha256,
            ),
        )
    kernel_passed = (
        kernel_res.exit_code == 0
        and _has_exact_stdout_line(kernel_res.stdout, _ALL_PROOFS_CHECK)
        and _SOME_PROOFS_FAIL not in kernel_res.stdout
    )
    if kernel_passed:
        return None
    diag = (kernel_res.stdout or kernel_res.stderr).strip()[:500]
    evidence = FormalRunEvidence(
        outcome="failed",
        executedAt=datetime.now(UTC).isoformat(),
        resolutionId=config.resolution_id,
        sourceClosureSha256=spec.source_closure_sha256,
        emittedBendttSha256=emitted.sha256,
        kernelBinarySha256=config.kernel_binary_sha256,
        negativeControlPassed=False,
        runnerRole=config.runner_role,
        checkedDeclarations=emitted.declarations,
    )
    return _fail_result(
        spec,
        config,
        _FailureDetail(
            "failed",
            f"bendtt kernel did not confirm {_ALL_PROOFS_CHECK!r} (exit {kernel_res.exit_code})",
            emitted_sha=emitted.sha256,
            diagnostics=(diag,) if diag else (),
            evidence=evidence,
        ),
    )


def execute_binaries_check(
    spec: StagedPackageSpec,
    config: BinaryCheckConfig,
    *,
    negative_control: StagedPackageSpec | None = None,
) -> VerificationCheckResult:
    """Run the 2-subprocess Bend2 + BendTT check in an isolated read-only staging sandbox."""

    with isolated_readonly_stage(spec) as (staged_entry, out_dir, home_dir):
        env = allowlisted_subprocess_env(home_dir, out_dir)
        emitted = _run_bend_emit_step(spec, config, staged_entry, out_dir, env)
        if isinstance(emitted, VerificationCheckResult):
            return emitted
        kernel_failure = _run_bendtt_kernel_step(spec, config, emitted, out_dir, env)
        if kernel_failure is not None:
            return kernel_failure

    nc_outcome: NegativeControlOutcome | None = None
    if negative_control is not None:
        nc_outcome = _run_negative_control(
            negative_control,
            bend_bin=config.bend_bin,
            bendtt_bin=config.bendtt_bin,
            timeout_seconds=config.timeout_seconds,
        )

    passed_all = nc_outcome is None or nc_outcome.passed
    evidence = FormalRunEvidence(
        outcome="passed" if passed_all else "failed",
        executedAt=datetime.now(UTC).isoformat(),
        resolutionId=config.resolution_id,
        sourceClosureSha256=spec.source_closure_sha256,
        emittedBendttSha256=emitted.sha256,
        kernelBinarySha256=config.kernel_binary_sha256,
        negativeControlPassed=bool(nc_outcome is not None and nc_outcome.passed),
        runnerRole=config.runner_role,
        checkedDeclarations=emitted.declarations,
    )
    if nc_outcome is not None and not nc_outcome.passed:
        return _fail_result(
            spec,
            config,
            _FailureDetail(
                "failed",
                f"negative control failed: {nc_outcome.detail}",
                emitted_sha=emitted.sha256,
                evidence=evidence,
                negative_control=nc_outcome,
            ),
        )
    return VerificationCheckResult(
        ok=True,
        status="passed",
        platform=config.platform_id,
        resolutionId=config.resolution_id,
        detail=(
            f"ALL PROOFS CHECK ({len(emitted.declarations)} declarations"
            + (", negative control rejected" if nc_outcome is not None else "")
            + ")"
        ),
        packageId=spec.package_id,
        entrypoint=spec.entrypoint,
        sourceClosureSha256=spec.source_closure_sha256,
        emittedBendttSha256=emitted.sha256,
        kernelBinarySha256=config.kernel_binary_sha256,
        evidence=evidence,
        negativeControl=nc_outcome,
    )


def run_verification_check(request: CheckExecutionRequest) -> VerificationCheckResult:
    """Run a read-only formal check against the verified local toolchain (never downloads)."""

    readiness, verified = verify_installed_toolchain(
        cache_root=request.cache_root,
        manifest=request.manifest,
        platform_id=request.platform_id,
    )
    if not readiness.ready or verified is None:
        status: CheckStatus = (
            "unsupported_platform" if readiness.status == "unsupported_platform" else "not_ready"
        )
        return VerificationCheckResult(
            ok=False,
            status=status,
            engine=readiness.engine,
            platform=readiness.platform,
            resolutionId=readiness.resolutionId,
            detail=readiness.detail,
            remedy=readiness.remedy,
        )

    try:
        spec = load_package_spec(
            request.package_path,
            memory_root=request.memory_root,
            entrypoint=request.entrypoint,
        )
        nc_spec = (
            None
            if request.negative_control_path is None
            else load_package_spec(
                request.negative_control_path,
                memory_root=request.memory_root,
            )
        )
    except VerificationError as error:
        return VerificationCheckResult(
            ok=False,
            status="invalid_package",
            engine=readiness.engine,
            platform=readiness.platform,
            resolutionId=readiness.resolutionId,
            detail=error.detail,
        )

    active_platform = current_platform_id() if request.platform_id is None else request.platform_id
    return execute_binaries_check(
        spec,
        BinaryCheckConfig(
            bend_bin=verified.bend_bin,
            bendtt_bin=verified.bendtt_bin,
            resolution_id=readiness.resolutionId,
            kernel_binary_sha256=verified.receipt.kernelBinarySha256,
            platform_id=active_platform,
            runner_role=request.runner_role,
            timeout_seconds=request.timeout_seconds,
        ),
        negative_control=nc_spec,
    )


__all__ = [
    "BinaryCheckConfig",
    "CheckExecutionRequest",
    "execute_binaries_check",
    "run_verification_check",
]
