"""Packaged toolchain manifest loading, cache resolution, and read-only receipt verification."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import sys
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Final

from pydantic import ValidationError

from agents_remember.errors import VerificationError
from agents_remember.models.verification import (
    SUPPORTED_VERIFICATION_PLATFORM,
    VERIFICATION_CACHE_ENV,
    InstallReceipt,
    ReadinessReport,
    ToolchainManifest,
)

RECEIPT_FILENAME: Final = "install-receipt.json"
TOOLCHAIN_DIRNAME: Final = "toolchain"
_MANIFEST_PARTS: Final = ("package_data", "verification", "toolchain_manifest.json")
_HASH_CHUNK_BYTES: Final = 65_536


@dataclass(frozen=True)
class VerifiedToolchainPaths:
    """Verified on-disk toolchain locations bound by ``install-receipt.json``."""

    cache_root: Path
    receipt: InstallReceipt
    bend_bin: Path
    bendtt_bin: Path
    base_bend: Path
    bendtt_lean: Path
    effs_dir: Path


def current_platform_id() -> str:
    """Return normalized host platform identifier (``linux-x64`` on supported x86_64 Linux)."""

    machine = platform.machine().strip().lower()
    if sys.platform == "linux" and machine in {"x86_64", "amd64"}:
        return SUPPORTED_VERIFICATION_PLATFORM
    return f"{sys.platform}-{machine or 'unknown'}"


def resolve_verification_cache_root(override: Path | None = None) -> Path:
    """Resolve the single formal-verification cache root without creating directories."""

    if override is not None:
        return override.expanduser().resolve()
    configured = os.environ.get(VERIFICATION_CACHE_ENV, "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
    cache_home = Path(xdg_cache).expanduser() if xdg_cache else Path.home() / ".cache"
    return (cache_home / "agents-remember" / "verification").resolve()


def load_toolchain_manifest() -> ToolchainManifest:
    """Load and validate the packaged offline toolchain manifest via ``importlib.resources``."""

    try:
        resource = resources.files("agents_remember").joinpath(*_MANIFEST_PARTS)
        raw_text = resource.read_text(encoding="utf-8")
        raw = json.loads(raw_text)
        return ToolchainManifest.model_validate(raw)
    except (OSError, json.JSONDecodeError, ValidationError, TypeError) as error:
        raise VerificationError(
            "manifest_error",
            f"cannot load packaged verification toolchain manifest: {error}",
        ) from error


def toolchain_manifest_digest(manifest: ToolchainManifest | None = None) -> str:
    """Return canonical ``sha256:<hex>`` digest of the packaged verification toolchain manifest."""

    active = load_toolchain_manifest() if manifest is None else manifest
    payload = json.dumps(
        active.model_dump(mode="json", by_alias=True),
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(payload).hexdigest()}"


def file_sha256(path: Path) -> str:
    """Return ``sha256:<hex>`` of a regular file via streaming reads."""

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK_BYTES):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def directory_tree_sha256(root: Path) -> str:
    """Return deterministic ``sha256:<hex>`` over every regular file under ``root``."""

    if root.is_symlink() or not root.is_dir():
        raise VerificationError("tampered", f"expected regular directory at {root}")
    entries: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        for dirname in sorted(dirnames):
            candidate = current / dirname
            if candidate.is_symlink():
                raise VerificationError("tampered", f"disallowed symlink directory {candidate}")
        for filename in sorted(filenames):
            candidate = current / filename
            if candidate.is_symlink() or not candidate.is_file():
                raise VerificationError("tampered", f"disallowed non-regular entry {candidate}")
            entries.append(candidate)
    entries.sort(key=lambda path: path.relative_to(root).as_posix())
    tree_digest = hashlib.sha256()
    for entry in entries:
        rel = entry.relative_to(root).as_posix()
        file_hex = file_sha256(entry).removeprefix("sha256:")
        tree_digest.update(f"{rel}\0{file_hex}\n".encode())
    return f"sha256:{tree_digest.hexdigest()}"


def _confine_cache_entry(cache_root: Path, relpath: str) -> Path:
    resolved_root = cache_root.resolve()
    candidate = resolved_root
    for part in Path(relpath).parts:
        candidate = candidate / part
        if candidate.is_symlink():
            raise VerificationError("tampered", f"cached path {relpath!r} traverses a symlink")
    resolved = candidate.resolve()
    if not resolved.is_relative_to(resolved_root):
        raise VerificationError("tampered", f"cached path {relpath!r} escapes {resolved_root}")
    return resolved


def _verify_file_artifact(
    cache_root: Path,
    relpath: str,
    *,
    label: str,
    expected_hashes: tuple[str, ...],
    executable: bool = False,
) -> Path:
    path = _confine_cache_entry(cache_root, relpath)
    if not path.is_file():
        raise VerificationError("tampered", f"{label} missing at {path}")
    if executable and not os.access(path, os.X_OK):
        raise VerificationError("tampered", f"{label} is not executable at {path}")
    actual = file_sha256(path)
    for expected in expected_hashes:
        if actual != expected:
            raise VerificationError(
                "tampered",
                f"{label} SHA-256 mismatch at {path}: expected {expected}, observed {actual}",
            )
    return path


def _verify_receipt_and_artifacts(
    cache_root: Path,
    receipt_path: Path,
    manifest: ToolchainManifest,
) -> VerifiedToolchainPaths:
    if receipt_path.is_symlink() or not receipt_path.is_file():
        raise VerificationError(
            "tampered", f"install receipt is not a regular file: {receipt_path}"
        )
    try:
        receipt = InstallReceipt.model_validate(
            json.loads(receipt_path.read_text(encoding="utf-8"))
        )
    except (OSError, json.JSONDecodeError, ValidationError) as error:
        raise VerificationError(
            "tampered", f"invalid install receipt {receipt_path}: {error}"
        ) from error

    if receipt.resolutionId != manifest.resolutionId:
        raise VerificationError(
            "tampered",
            f"install receipt resolutionId {receipt.resolutionId!r} does not match "
            f"manifest {manifest.resolutionId!r}",
        )
    if receipt.platform != manifest.platform or receipt.engine != manifest.engine:
        raise VerificationError(
            "tampered",
            f"install receipt platform/engine ({receipt.platform}/{receipt.engine}) "
            f"disagrees with manifest ({manifest.platform}/{manifest.engine})",
        )
    if (
        not receipt.smokePassed
        or not receipt.falseControlRejected
        or receipt.smokeEmittedSha256 != manifest.smoke.expectedSmokeEmittedSha256
    ):
        raise VerificationError(
            "tampered",
            "install receipt smoke-verification attestation disagrees with packaged manifest",
        )

    bend_bin = _verify_file_artifact(
        cache_root,
        receipt.bendBinaryPath,
        label="bend binary",
        expected_hashes=(manifest.bend.binarySha256, receipt.bendBinarySha256),
        executable=True,
    )
    base_bend = _verify_file_artifact(
        cache_root,
        receipt.baseBendPath,
        label="base.bend",
        expected_hashes=(manifest.bend.baseBendSha256, receipt.baseBendSha256),
    )
    bendtt_lean = _verify_file_artifact(
        cache_root,
        receipt.bendttLeanPath,
        label="bendtt.lean",
        expected_hashes=(manifest.bend.bendttLeanSha256, receipt.bendttLeanSha256),
    )
    effs_dir = _confine_cache_entry(cache_root, receipt.effsPath)
    effs_actual = directory_tree_sha256(effs_dir)
    if effs_actual != manifest.bend.effsTreeSha256 or effs_actual != receipt.effsTreeSha256:
        raise VerificationError(
            "tampered",
            f"effs tree SHA-256 mismatch at {effs_dir}: expected {manifest.bend.effsTreeSha256}, "
            f"observed {effs_actual}",
        )
    bendtt_bin = _verify_file_artifact(
        cache_root,
        receipt.kernelBinaryPath,
        label="bendtt kernel binary",
        expected_hashes=(receipt.kernelBinarySha256,),
        executable=True,
    )
    return VerifiedToolchainPaths(
        cache_root=cache_root,
        receipt=receipt,
        bend_bin=bend_bin,
        bendtt_bin=bendtt_bin,
        base_bend=base_bend,
        bendtt_lean=bendtt_lean,
        effs_dir=effs_dir,
    )


def verify_installed_toolchain(
    *,
    cache_root: Path | None = None,
    manifest: ToolchainManifest | None = None,
    platform_id: str | None = None,
) -> tuple[ReadinessReport, VerifiedToolchainPaths | None]:
    """Verify cache readiness read-only against the packaged manifest and ``install-receipt.json``."""

    active_platform = current_platform_id() if platform_id is None else platform_id
    resolved_cache = resolve_verification_cache_root(cache_root)
    receipt_path = resolved_cache / RECEIPT_FILENAME
    try:
        active_manifest = load_toolchain_manifest() if manifest is None else manifest
    except VerificationError as error:
        return (
            ReadinessReport(
                ready=False,
                status="manifest_error",
                platform=active_platform,
                supportedPlatform=SUPPORTED_VERIFICATION_PLATFORM,
                resolutionId="unknown",
                cacheRoot=resolved_cache.as_posix(),
                receiptPath=receipt_path.as_posix(),
                detail=error.detail,
                remedy="Reinstall the agents-remember package with its verification manifest.",
            ),
            None,
        )

    if active_platform != active_manifest.platform:
        return (
            ReadinessReport(
                ready=False,
                status="unsupported_platform",
                engine=active_manifest.engine,
                platform=active_platform,
                supportedPlatform=active_manifest.platform,
                resolutionId=active_manifest.resolutionId,
                cacheRoot=resolved_cache.as_posix(),
                receiptPath=receipt_path.as_posix(),
                detail=(
                    f"pinned Bend2 verification requires {active_manifest.platform}; "
                    f"host platform is {active_platform}"
                ),
                remedy=(
                    f"Run verification checks on {active_manifest.platform}; "
                    "stored formal evidence remains readable offline on this host."
                ),
            ),
            None,
        )

    if not receipt_path.exists() and not receipt_path.is_symlink():
        return (
            ReadinessReport(
                ready=False,
                status="not_bootstrapped",
                engine=active_manifest.engine,
                platform=active_platform,
                supportedPlatform=active_manifest.platform,
                resolutionId=active_manifest.resolutionId,
                cacheRoot=resolved_cache.as_posix(),
                receiptPath=receipt_path.as_posix(),
                detail=f"verification toolchain is not bootstrapped at {resolved_cache}",
                remedy="Run: agents-remember verification bootstrap",
            ),
            None,
        )

    try:
        verified = _verify_receipt_and_artifacts(resolved_cache, receipt_path, active_manifest)
    except VerificationError as error:
        return (
            ReadinessReport(
                ready=False,
                status="tampered",
                engine=active_manifest.engine,
                platform=active_platform,
                supportedPlatform=active_manifest.platform,
                resolutionId=active_manifest.resolutionId,
                cacheRoot=resolved_cache.as_posix(),
                receiptPath=receipt_path.as_posix(),
                detail=error.detail,
                remedy="Re-run: agents-remember verification bootstrap --force",
            ),
            None,
        )

    return (
        ReadinessReport(
            ready=True,
            status="ready",
            engine=active_manifest.engine,
            platform=active_platform,
            supportedPlatform=active_manifest.platform,
            resolutionId=active_manifest.resolutionId,
            cacheRoot=resolved_cache.as_posix(),
            receiptPath=receipt_path.as_posix(),
            detail=f"verified pinned {active_manifest.resolutionId} toolchain at {resolved_cache}",
            kernelBinarySha256=verified.receipt.kernelBinarySha256,
        ),
        verified,
    )


def check_readiness(
    *,
    cache_root: Path | None = None,
    manifest: ToolchainManifest | None = None,
    platform_id: str | None = None,
) -> ReadinessReport:
    """Return read-only verification toolchain readiness (never downloads or writes)."""

    report, _verified = verify_installed_toolchain(
        cache_root=cache_root,
        manifest=manifest,
        platform_id=platform_id,
    )
    return report


__all__ = [
    "RECEIPT_FILENAME",
    "TOOLCHAIN_DIRNAME",
    "VerifiedToolchainPaths",
    "check_readiness",
    "current_platform_id",
    "directory_tree_sha256",
    "file_sha256",
    "load_toolchain_manifest",
    "resolve_verification_cache_root",
    "toolchain_manifest_digest",
    "verify_installed_toolchain",
]
