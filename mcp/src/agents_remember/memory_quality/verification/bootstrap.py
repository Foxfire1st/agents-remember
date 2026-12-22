"""Explicit ``flock``-locked bootstrap for the pinned Bend2 + Lean ``bendtt`` toolchain."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import tarfile
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal

from agents_remember.errors import VerificationError
from agents_remember.memory_quality.verification.manifest import (
    RECEIPT_FILENAME,
    TOOLCHAIN_DIRNAME,
    current_platform_id,
    directory_tree_sha256,
    file_sha256,
    load_toolchain_manifest,
    resolve_verification_cache_root,
    verify_installed_toolchain,
)
from agents_remember.memory_quality.verification.runner import (
    BinaryCheckConfig,
    execute_binaries_check,
)
from agents_remember.memory_quality.verification.staging import (
    allowlisted_subprocess_env,
    build_inline_package_spec,
    run_bounded_subprocess,
)
from agents_remember.models.verification import (
    BootstrapReport,
    InstallReceipt,
    ToolchainManifest,
)

BOOTSTRAP_LOCK_FILENAME: Final = ".bootstrap.lock"
DEFAULT_BOOTSTRAP_TIMEOUT_SECONDS: Final = 300.0
_DOWNLOAD_TIMEOUT_SECONDS: Final = 180.0
_DOWNLOAD_CHUNK_BYTES: Final = 65_536

ArchiveDownloader = Callable[[str, Path], None]


@dataclass(frozen=True)
class BootstrapOptions:
    """Typed options for explicit ``bootstrap_toolchain`` execution."""

    cache_root: Path | None = None
    force: bool = False
    timeout_seconds: float = DEFAULT_BOOTSTRAP_TIMEOUT_SECONDS
    manifest: ToolchainManifest | None = None
    platform_id: str | None = None
    downloader: ArchiveDownloader | None = None


def default_archive_downloader(url: str, destination: Path) -> None:
    """Download a pinned HTTPS toolchain archive to ``destination`` with streaming writes."""

    if not url.startswith("https://"):
        raise VerificationError("download_refused", f"refusing non-HTTPS toolchain URL {url!r}")
    request = urllib.request.Request(
        url, headers={"User-Agent": "agents-remember-verification-bootstrap/1"}
    )
    try:
        with (
            urllib.request.urlopen(request, timeout=_DOWNLOAD_TIMEOUT_SECONDS) as response,
            destination.open("wb") as handle,
        ):
            while chunk := response.read(_DOWNLOAD_CHUNK_BYTES):
                handle.write(chunk)
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise VerificationError("download_failed", f"failed to download {url}: {error}") from error


@contextmanager
def _bootstrap_lock(cache_root: Path) -> Iterator[None]:
    cache_root.mkdir(parents=True, exist_ok=True)
    lock_path = cache_root / BOOTSTRAP_LOCK_FILENAME
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _safe_extract_tar(
    archive_path: Path,
    mode: Literal["r:gz", "r:zst"],
    destination: Path,
    *,
    allow_relative_symlinks: bool,
) -> None:
    resolved_dest = destination.resolve()
    try:
        with tarfile.open(archive_path, mode) as archive:
            for member in archive.getmembers():
                member_path = Path(member.name)
                if member_path.is_absolute() or ".." in member_path.parts:
                    raise VerificationError(
                        "unsafe_archive",
                        f"archive {archive_path.name} contains unsafe member path {member.name!r}",
                    )
                if member.isdev() or member.isfifo() or member.islnk():
                    raise VerificationError(
                        "unsafe_archive",
                        f"archive {archive_path.name} contains disallowed entry {member.name!r}",
                    )
                if member.issym():
                    if not allow_relative_symlinks:
                        raise VerificationError(
                            "unsafe_archive",
                            f"archive {archive_path.name} contains disallowed symlink {member.name!r}",
                        )
                    link_target = Path(member.linkname)
                    if link_target.is_absolute():
                        raise VerificationError(
                            "unsafe_archive",
                            f"archive {archive_path.name} contains absolute symlink {member.name!r}",
                        )
                    target_resolved = (resolved_dest / member_path.parent / link_target).resolve()
                    if not target_resolved.is_relative_to(resolved_dest):
                        raise VerificationError(
                            "unsafe_archive",
                            f"archive {archive_path.name} symlink escapes target: {member.name!r}",
                        )
            archive.extractall(resolved_dest, filter="data")
    except (tarfile.TarError, OSError) as error:
        raise VerificationError(
            "archive_extract_failed", f"cannot extract {archive_path.name}: {error}"
        ) from error


def _require_sha256(path: Path, expected: str, *, label: str) -> str:
    if path.is_symlink() or not path.is_file():
        raise VerificationError("artifact_missing", f"expected {label} at {path}")
    actual = file_sha256(path)
    if actual != expected:
        raise VerificationError(
            "digest_mismatch",
            f"{label} SHA-256 mismatch: expected {expected}, observed {actual}",
        )
    return actual


def _compile_bendtt_kernel(
    lean_root: Path,
    bendtt_lean: Path,
    manifest: ToolchainManifest,
    build_dir: Path,
    *,
    timeout_seconds: float,
) -> Path:
    lean_bin = lean_root / manifest.lean.leanRelativePath
    leanc_bin = lean_root / manifest.lean.leancRelativePath
    for label, binary in (("lean", lean_bin), ("leanc", leanc_bin)):
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise VerificationError(
                "lean_missing", f"extracted {label} executable missing at {binary}"
            )

    env = allowlisted_subprocess_env(build_dir / "home", build_dir / "tmp")
    (build_dir / "home").mkdir(parents=True, exist_ok=True)
    (build_dir / "tmp").mkdir(parents=True, exist_ok=True)
    version_res = run_bounded_subprocess(
        (str(lean_bin), "--version"),
        cwd=build_dir,
        env=env,
        timeout_seconds=min(30.0, timeout_seconds),
    )
    if version_res.exit_code != 0 or manifest.lean.version not in version_res.stdout:
        raise VerificationError(
            "lean_version_mismatch",
            f"expected Lean {manifest.lean.version}; got exit={version_res.exit_code} "
            f"stdout={version_res.stdout.strip()[:160]!r}",
        )

    src_copy = build_dir / "bendtt.lean"
    shutil.copy2(bendtt_lean, src_copy)
    c_gen = run_bounded_subprocess(
        (str(lean_bin), "-c", "bendtt.c", "bendtt.lean"),
        cwd=build_dir,
        env=env,
        timeout_seconds=timeout_seconds,
    )
    if c_gen.timed_out or c_gen.exit_code != 0:
        raise VerificationError(
            "kernel_compile_failed",
            f"lean -c failed (exit={c_gen.exit_code}, timed_out={c_gen.timed_out}): "
            f"{(c_gen.stderr or c_gen.stdout).strip()[:300]}",
        )
    compiled = build_dir / "bendtt"
    link_res = run_bounded_subprocess(
        (str(leanc_bin), "-O3", "-DNDEBUG", "bendtt.c", "-o", "bendtt"),
        cwd=build_dir,
        env=env,
        timeout_seconds=timeout_seconds,
    )
    if link_res.timed_out or link_res.exit_code != 0 or not compiled.is_file():
        raise VerificationError(
            "kernel_compile_failed",
            f"leanc failed (exit={link_res.exit_code}, timed_out={link_res.timed_out}): "
            f"{(link_res.stderr or link_res.stdout).strip()[:300]}",
        )
    os.chmod(compiled, 0o755)
    return compiled


def _verify_smoke_suite(
    check_config: BinaryCheckConfig,
    manifest: ToolchainManifest,
) -> str:
    positive = build_inline_package_spec("smoke.bend", manifest.smoke.positiveSource)
    negative = build_inline_package_spec("false_control.bend", manifest.smoke.falseControlSource)
    result = execute_binaries_check(positive, check_config, negative_control=negative)
    if not result.ok or result.evidence is None:
        raise VerificationError(
            "smoke_failed", f"bootstrap smoke verification failed: {result.detail}"
        )
    if result.emittedBendttSha256 != manifest.smoke.expectedSmokeEmittedSha256:
        raise VerificationError(
            "smoke_emitted_mismatch",
            f"smoke emitted .bendtt SHA-256 mismatch: expected "
            f"{manifest.smoke.expectedSmokeEmittedSha256}, observed {result.emittedBendttSha256}",
        )
    checked_names = {decl.name for decl in result.evidence.checkedDeclarations}
    missing = [
        name for name in manifest.smoke.expectedSmokeDeclarations if name not in checked_names
    ]
    if missing:
        raise VerificationError(
            "smoke_declaration_missing",
            f"smoke check omitted expected declaration(s): {missing}",
        )
    if result.negativeControl is None or not result.negativeControl.passed:
        raise VerificationError(
            "smoke_negative_control_failed",
            "bootstrap false-control smoke proof was not rejected cleanly",
        )
    return result.emittedBendttSha256


def _publish_staged_toolchain(
    cache_root: Path,
    staged_toolchain: Path,
    receipt: InstallReceipt,
) -> None:
    target_toolchain = cache_root / TOOLCHAIN_DIRNAME
    backup_dir: Path | None = None
    staging_parent = cache_root / ".staging"
    receipt_path = cache_root / RECEIPT_FILENAME
    tmp_receipt = cache_root / f".{RECEIPT_FILENAME}.{os.getpid()}.tmp"
    try:
        if target_toolchain.exists():
            backup_dir = Path(tempfile.mkdtemp(prefix="toolchain-old-", dir=staging_parent))
            backup_dir.rmdir()
            os.replace(target_toolchain, backup_dir)
        os.replace(staged_toolchain, target_toolchain)
        tmp_receipt.write_text(
            json.dumps(receipt.to_payload(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_receipt, receipt_path)
    except Exception:
        if tmp_receipt.exists():
            tmp_receipt.unlink(missing_ok=True)
        if backup_dir is not None and backup_dir.exists() and not target_toolchain.exists():
            os.replace(backup_dir, target_toolchain)
        raise
    else:
        if backup_dir is not None and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)


def _stage_verified_bend_payload(
    work_dir: Path,
    manifest: ToolchainManifest,
    fetch: ArchiveDownloader,
) -> tuple[Path, Path, Path, tuple[str, str, str, str]]:
    bend_archive = work_dir / "bend.tar.gz"
    fetch(manifest.bend.url, bend_archive)
    _require_sha256(bend_archive, manifest.bend.archiveSha256, label="Bend2 archive")

    staged_toolchain = work_dir / TOOLCHAIN_DIRNAME
    staged_toolchain.mkdir(parents=True)
    _safe_extract_tar(bend_archive, "r:gz", staged_toolchain, allow_relative_symlinks=False)

    bend_bin = staged_toolchain / manifest.bend.binaryRelativePath
    base_bend = staged_toolchain / manifest.bend.baseBendRelativePath
    bendtt_lean = staged_toolchain / manifest.bend.bendttLeanRelativePath
    effs_dir = staged_toolchain / manifest.bend.effsRelativePath

    bend_sha = _require_sha256(bend_bin, manifest.bend.binarySha256, label="bend binary")
    os.chmod(bend_bin, 0o755)
    base_sha = _require_sha256(base_bend, manifest.bend.baseBendSha256, label="base.bend")
    lean_src_sha = _require_sha256(bendtt_lean, manifest.bend.bendttLeanSha256, label="bendtt.lean")
    effs_sha = directory_tree_sha256(effs_dir)
    if effs_sha != manifest.bend.effsTreeSha256:
        raise VerificationError(
            "digest_mismatch",
            f"effs tree SHA-256 mismatch: expected {manifest.bend.effsTreeSha256}, "
            f"observed {effs_sha}",
        )
    return staged_toolchain, bend_bin, bendtt_lean, (bend_sha, base_sha, lean_src_sha, effs_sha)


def _stage_and_build_receipt(
    work_dir: Path,
    manifest: ToolchainManifest,
    active_platform: str,
    fetch: ArchiveDownloader,
    timeout_seconds: float,
) -> tuple[Path, InstallReceipt]:
    staged_toolchain, bend_bin, bendtt_lean, bend_digests = _stage_verified_bend_payload(
        work_dir, manifest, fetch
    )
    bend_sha, base_sha, lean_src_sha, effs_sha = bend_digests

    lean_archive = work_dir / "lean.tar.zst"
    fetch(manifest.lean.url, lean_archive)
    _require_sha256(lean_archive, manifest.lean.archiveSha256, label="Lean archive")

    lean_extract = work_dir / "lean-sdk"
    lean_extract.mkdir(parents=True)
    _safe_extract_tar(lean_archive, "r:zst", lean_extract, allow_relative_symlinks=True)

    build_dir = work_dir / "kernel-build"
    build_dir.mkdir(parents=True)
    compiled_kernel = _compile_bendtt_kernel(
        lean_extract, bendtt_lean, manifest, build_dir, timeout_seconds=timeout_seconds
    )
    staged_kernel = staged_toolchain / "bin" / "bendtt"
    staged_kernel.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(compiled_kernel, staged_kernel)
    os.chmod(staged_kernel, 0o755)
    kernel_sha = file_sha256(staged_kernel)

    smoke_emitted_sha = _verify_smoke_suite(
        BinaryCheckConfig(
            bend_bin=bend_bin,
            bendtt_bin=staged_kernel,
            resolution_id=manifest.resolutionId,
            kernel_binary_sha256=kernel_sha,
            platform_id=active_platform,
            runner_role="ci",
            timeout_seconds=min(60.0, timeout_seconds),
        ),
        manifest,
    )
    receipt = InstallReceipt(
        resolutionId=manifest.resolutionId,
        engine=manifest.engine,
        platform=manifest.platform,
        bootstrappedAt=datetime.now(UTC).isoformat(),
        bendBinaryPath=f"{TOOLCHAIN_DIRNAME}/{manifest.bend.binaryRelativePath}",
        bendBinarySha256=bend_sha,
        baseBendPath=f"{TOOLCHAIN_DIRNAME}/{manifest.bend.baseBendRelativePath}",
        baseBendSha256=base_sha,
        bendttLeanPath=f"{TOOLCHAIN_DIRNAME}/{manifest.bend.bendttLeanRelativePath}",
        bendttLeanSha256=lean_src_sha,
        effsPath=f"{TOOLCHAIN_DIRNAME}/{manifest.bend.effsRelativePath}",
        effsTreeSha256=effs_sha,
        kernelBinaryPath=f"{TOOLCHAIN_DIRNAME}/bin/bendtt",
        kernelBinarySha256=kernel_sha,
        smokeEmittedSha256=smoke_emitted_sha,
        smokePassed=True,
        falseControlRejected=True,
    )
    return staged_toolchain, receipt


def bootstrap_toolchain(options: BootstrapOptions | None = None) -> BootstrapReport:
    """Explicit ``flock``-locked bootstrap verifying upstream pins, compiling ``bendtt``, and writing ``install-receipt.json``."""

    opts = BootstrapOptions() if options is None else options
    active_platform = current_platform_id() if opts.platform_id is None else opts.platform_id
    resolved_cache = resolve_verification_cache_root(opts.cache_root)
    receipt_path = resolved_cache / RECEIPT_FILENAME
    active_manifest = load_toolchain_manifest() if opts.manifest is None else opts.manifest

    if active_platform != active_manifest.platform:
        return BootstrapReport(
            ok=False,
            status="unsupported_platform",
            engine=active_manifest.engine,
            platform=active_platform,
            resolutionId=active_manifest.resolutionId,
            cacheRoot=resolved_cache.as_posix(),
            receiptPath=receipt_path.as_posix(),
            detail=(
                f"pinned Bend2 bootstrap requires {active_manifest.platform}; "
                f"host platform is {active_platform}"
            ),
            remedy=(
                f"Run bootstrap on {active_manifest.platform}; "
                "stored formal evidence remains readable offline on this host."
            ),
        )

    fetch = default_archive_downloader if opts.downloader is None else opts.downloader
    with _bootstrap_lock(resolved_cache):
        if not opts.force:
            readiness, verified = verify_installed_toolchain(
                cache_root=resolved_cache,
                manifest=active_manifest,
                platform_id=active_platform,
            )
            if readiness.ready and verified is not None:
                return BootstrapReport(
                    ok=True,
                    status="already_ready",
                    engine=active_manifest.engine,
                    platform=active_platform,
                    resolutionId=active_manifest.resolutionId,
                    cacheRoot=resolved_cache.as_posix(),
                    receiptPath=receipt_path.as_posix(),
                    detail=f"pinned {active_manifest.resolutionId} toolchain is already verified",
                    kernelBinarySha256=verified.receipt.kernelBinarySha256,
                    smokeEmittedSha256=verified.receipt.smokeEmittedSha256,
                )

        staging_parent = resolved_cache / ".staging"
        staging_parent.mkdir(parents=True, exist_ok=True)
        work_dir = Path(tempfile.mkdtemp(prefix="bootstrap-", dir=staging_parent))
        try:
            staged_toolchain, receipt = _stage_and_build_receipt(
                work_dir, active_manifest, active_platform, fetch, opts.timeout_seconds
            )
            _publish_staged_toolchain(resolved_cache, staged_toolchain, receipt)
            return BootstrapReport(
                ok=True,
                status="bootstrapped",
                engine=active_manifest.engine,
                platform=active_platform,
                resolutionId=active_manifest.resolutionId,
                cacheRoot=resolved_cache.as_posix(),
                receiptPath=receipt_path.as_posix(),
                detail=f"bootstrapped and verified {active_manifest.resolutionId} at {resolved_cache}",
                kernelBinarySha256=receipt.kernelBinarySha256,
                smokeEmittedSha256=receipt.smokeEmittedSha256,
            )
        except VerificationError as error:
            return BootstrapReport(
                ok=False,
                status="failed",
                engine=active_manifest.engine,
                platform=active_platform,
                resolutionId=active_manifest.resolutionId,
                cacheRoot=resolved_cache.as_posix(),
                receiptPath=receipt_path.as_posix(),
                detail=error.detail,
                remedy=error.remedy or "Check network/toolchain prerequisites and retry bootstrap.",
            )
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)


__all__ = [
    "BOOTSTRAP_LOCK_FILENAME",
    "DEFAULT_BOOTSTRAP_TIMEOUT_SECONDS",
    "ArchiveDownloader",
    "BootstrapOptions",
    "bootstrap_toolchain",
    "default_archive_downloader",
]
