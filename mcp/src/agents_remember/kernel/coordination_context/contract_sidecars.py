"""Canonical ``<contract_dir>/.ar-sidecars/<filename>`` storage for contract-owned JSON sidecars.

Lives in ``kernel.coordination_context`` so both ``tasks`` (rank 9) and ``worktrees`` (rank 10)
share one source of truth for the reserved ``(basename, schema)`` pairs and ``os.lstat``-verified
genuine-absence fallback without introducing any ``tasks -> worktrees`` import edge.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import tempfile
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from pathlib import Path
from types import MappingProxyType
from typing import Any

from agents_remember.errors import ContractSidecarError

CONTRACT_SIDECARS_DIR = ".ar-sidecars"

SYNC_STALE_ENTRIES_FILENAME = "sync-stale-entries.json"
SYNC_STALE_ENTRIES_SCHEMA = "ar-sync-stale-entries/v1"

POST_LANDING_DEBT_FILENAME = "post-landing-debt.json"
POST_LANDING_DEBT_SCHEMA = "ar-post-landing-debt/v1"

PARTIAL_LANDINGS_FILENAME = "partial-landings.json"
PARTIAL_LANDINGS_SCHEMA = "ar-partial-landings/v1"

PRE_PR_ATTESTATION_FILENAME = "pre-pr-attestation.json"
PRE_PR_ATTESTATION_SCHEMA = "ar-pre-pr-attestation/v1"

RESERVED_CONTRACT_SIDECARS: Mapping[str, str] = MappingProxyType(
    {
        SYNC_STALE_ENTRIES_FILENAME: SYNC_STALE_ENTRIES_SCHEMA,
        POST_LANDING_DEBT_FILENAME: POST_LANDING_DEBT_SCHEMA,
        PARTIAL_LANDINGS_FILENAME: PARTIAL_LANDINGS_SCHEMA,
        PRE_PR_ATTESTATION_FILENAME: PRE_PR_ATTESTATION_SCHEMA,
    }
)

IdentityCheck = Callable[[dict[str, Any]], bool]


def sidecar_dir_for_contract(contract_path: Path) -> Path:
    """Canonical hidden sidecar directory beside ``series-contract.md``."""

    return contract_path.parent / CONTRACT_SIDECARS_DIR


def canonical_sidecar_path(contract_path: Path, filename: str) -> Path:
    """Canonical ``<contract_dir>/.ar-sidecars/<filename>`` path."""

    return sidecar_dir_for_contract(contract_path) / filename


def legacy_sidecar_path(contract_path: Path, filename: str) -> Path:
    """Pre-relocation ``<contract_dir>/<filename>`` path beside ``series-contract.md``."""

    return contract_path.parent / filename


def fsync_directory(directory: Path) -> None:
    """Flush directory metadata durably when supported by the filesystem."""

    try:
        dir_fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _lstat_or_absent(path: Path, *, label: str) -> os.stat_result | None:
    """Return ``os.lstat(path)`` or ``None`` strictly on genuine ``ENOENT``."""

    try:
        return os.lstat(path)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None
        raise ContractSidecarError(f"cannot inspect {label} {path}: {exc}") from exc


def _require_dir_or_absent(directory: Path, *, label: str) -> bool:
    """Return ``True`` if ``directory`` is a real non-symlink dir, ``False`` on genuine ``ENOENT``."""

    st = _lstat_or_absent(directory, label=label)
    if st is None:
        return False
    if stat.S_ISLNK(st.st_mode):
        raise ContractSidecarError(f"refusing symlink {label}: {directory}")
    if not stat.S_ISDIR(st.st_mode):
        raise ContractSidecarError(f"refusing non-directory {label}: {directory}")
    return True


def read_regular_file_bytes(path: Path, *, label: str = "contract sidecar") -> bytes:
    """Read a regular non-symlink file without following symlinks."""

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ContractSidecarError(f"cannot open {label} {path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ContractSidecarError(f"refusing non-regular {label}: {path}")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            return handle.read()
    except ContractSidecarError:
        raise
    except OSError as exc:
        raise ContractSidecarError(f"cannot read {label} {path}: {exc}") from exc
    finally:
        if fd >= 0:
            os.close(fd)


def _parse_sidecar_json(
    path: Path, raw_bytes: bytes, expected_schema: str, *, label: str
) -> dict[str, Any]:
    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ContractSidecarError(f"malformed JSON in {label} {path}: {exc}") from exc
    if not isinstance(raw, dict) or raw.get("schema") != expected_schema:
        raise ContractSidecarError(
            f"unexpected schema in {label} {path}: expected {expected_schema!r}"
        )
    return raw


def read_single_sidecar_with_bytes(
    path: Path,
    expected_schema: str,
    *,
    label: str = "contract sidecar",
) -> tuple[Path, bytes, dict[str, Any]] | None:
    """Read one exact sidecar path, returning ``None`` ONLY on genuine ``ENOENT``."""

    if not _require_dir_or_absent(path.parent, label=f"{label} parent"):
        return None
    entry_st = _lstat_or_absent(path, label=label)
    if entry_st is None:
        return None
    if stat.S_ISLNK(entry_st.st_mode):
        raise ContractSidecarError(f"refusing symlink {label}: {path}")
    if not stat.S_ISREG(entry_st.st_mode):
        raise ContractSidecarError(f"refusing non-regular {label}: {path}")
    raw_bytes = read_regular_file_bytes(path, label=label)
    raw = _parse_sidecar_json(path, raw_bytes, expected_schema, label=label)
    return path, raw_bytes, raw


def read_contract_sidecar_with_bytes(
    contract_path: Path,
    filename: str,
    expected_schema: str,
    *,
    extra_legacy_paths: Sequence[Path] = (),
) -> tuple[Path, bytes, dict[str, Any]] | None:
    """Read canonical ``.ar-sidecars/<filename>``, falling back to legacy ONLY on genuine ``ENOENT``."""

    canonical = canonical_sidecar_path(contract_path, filename)
    legacy = legacy_sidecar_path(contract_path, filename)
    if _require_dir_or_absent(contract_path.parent, label=f"legacy {filename} parent"):
        canonical_result = read_single_sidecar_with_bytes(
            canonical, expected_schema, label=f"canonical {filename}"
        )
        if canonical_result is not None:
            return canonical_result
        legacy_result = read_single_sidecar_with_bytes(
            legacy, expected_schema, label=f"legacy {filename}"
        )
        if legacy_result is not None:
            return legacy_result
    seen = {canonical, legacy}
    for extra in extra_legacy_paths:
        if extra in seen:
            continue
        seen.add(extra)
        extra_result = read_single_sidecar_with_bytes(
            extra, expected_schema, label=f"legacy {filename}"
        )
        if extra_result is not None:
            return extra_result
    return None


def read_contract_sidecar(
    contract_path: Path,
    filename: str,
    expected_schema: str,
    *,
    extra_legacy_paths: Sequence[Path] = (),
) -> dict[str, Any] | None:
    """Read and validate a contract sidecar dict with ENOENT-only legacy fallback."""

    found = read_contract_sidecar_with_bytes(
        contract_path,
        filename,
        expected_schema,
        extra_legacy_paths=extra_legacy_paths,
    )
    return None if found is None else found[2]


def _ensure_sidecar_parent_dir(parent: Path, *, label: str) -> None:
    """Ensure ``parent`` is a real non-symlink directory, creating ``.ar-sidecars`` if absent."""

    if parent.name == CONTRACT_SIDECARS_DIR and not _require_dir_or_absent(
        parent.parent, label=f"{label} contract directory"
    ):
        parent.parent.mkdir(parents=True, exist_ok=True)
    if _require_dir_or_absent(parent, label=f"{label} parent"):
        return
    try:
        os.mkdir(parent)
    except FileExistsError:
        _require_dir_or_absent(parent, label=f"{label} parent")
    except OSError as exc:
        raise ContractSidecarError(f"cannot create {label} parent {parent}: {exc}") from exc
    else:
        fsync_directory(parent.parent)


def _refuse_non_regular_target(path: Path, *, label: str) -> None:
    st = _lstat_or_absent(path, label=label)
    if st is None:
        return
    if stat.S_ISLNK(st.st_mode):
        raise ContractSidecarError(f"refusing symlink {label}: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise ContractSidecarError(f"refusing non-regular {label}: {path}")


def atomic_write_sidecar_json(
    path: Path, payload: dict[str, Any], *, label: str = "contract sidecar"
) -> Path:
    """Atomically write + fsync canonical JSON, refusing symlinks on parent and target."""

    _ensure_sidecar_parent_dir(path.parent, label=label)
    _refuse_non_regular_target(path, label=label)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        _refuse_non_regular_target(path, label=label)
        os.replace(tmp_path, path)
        fsync_directory(path.parent)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return path


def _verify_removable_sidecar(
    path: Path,
    expected_schema: str,
    *,
    identity_check: IdentityCheck | None,
    label: str,
) -> bool:
    """Return ``True`` if ``path`` exists and is a verified removable regular sidecar."""

    if not _require_dir_or_absent(path.parent, label=f"{label} parent"):
        return False
    st = _lstat_or_absent(path, label=label)
    if st is None:
        return False
    if stat.S_ISLNK(st.st_mode):
        raise ContractSidecarError(f"refusing to unlink symlink {label}: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise ContractSidecarError(f"refusing to unlink non-regular {label}: {path}")
    raw_bytes = read_regular_file_bytes(path, label=label)
    raw = _parse_sidecar_json(path, raw_bytes, expected_schema, label=label)
    if identity_check is not None and not identity_check(raw):
        raise ContractSidecarError(
            f"refusing to unlink {label} {path}: sidecar identity does not match this contract"
        )
    return True


def _unlink_verified_sidecar(
    path: Path,
    expected_schema: str,
    *,
    identity_check: IdentityCheck | None,
    label: str,
) -> None:
    if not _verify_removable_sidecar(
        path, expected_schema, identity_check=identity_check, label=label
    ):
        return
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ContractSidecarError(f"failed to unlink {label} {path}: {exc}") from exc
    fsync_directory(path.parent)


def write_contract_sidecar(
    contract_path: Path,
    filename: str,
    expected_schema: str,
    payload: dict[str, Any],
    *,
    identity_check: IdentityCheck | None = None,
) -> Path:
    """Atomically write ``.ar-sidecars/<filename>`` then migrate/unlink verified legacy copy.

    If legacy cleanup fails, the canonical write is preserved and a truthful retry-guidance
    :class:`ContractSidecarError` is raised.
    """

    canonical = canonical_sidecar_path(contract_path, filename)
    atomic_write_sidecar_json(canonical, payload, label=f"canonical {filename}")
    legacy = legacy_sidecar_path(contract_path, filename)
    try:
        _unlink_verified_sidecar(
            legacy,
            expected_schema,
            identity_check=identity_check,
            label=f"legacy {filename}",
        )
    except ContractSidecarError as exc:
        raise ContractSidecarError(
            f"canonical sidecar {canonical} was written durably and preserved, but legacy "
            f"sidecar cleanup for {legacy} failed ({exc}); remove or repair {legacy} and retry"
        ) from exc
    return canonical


def clear_contract_sidecar(
    contract_path: Path,
    filename: str,
    expected_schema: str,
    *,
    extra_legacy_paths: Sequence[Path] = (),
    identity_check: IdentityCheck | None = None,
) -> None:
    """Remove legacy copies BEFORE removing canonical ``.ar-sidecars/<filename>``.

    Legacy-first ordering prevents a crash mid-clear from resurrecting old legacy debt when
    readers fall back on genuine canonical ``ENOENT``.
    """

    canonical = canonical_sidecar_path(contract_path, filename)
    legacy = legacy_sidecar_path(contract_path, filename)
    ordered_legacy: list[Path] = []
    seen = {canonical}
    for candidate in (legacy, *extra_legacy_paths):
        if candidate not in seen:
            seen.add(candidate)
            ordered_legacy.append(candidate)
    for target in ordered_legacy:
        _unlink_verified_sidecar(
            target,
            expected_schema,
            identity_check=identity_check,
            label=f"legacy {filename}",
        )
    _unlink_verified_sidecar(
        canonical,
        expected_schema,
        identity_check=identity_check,
        label=f"canonical {filename}",
    )


def _confined_regular_sidecar_bytes(
    path: Path,
    *,
    root: Path,
    preloaded_bytes: bytes | None,
) -> bytes | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    if not path.resolve(strict=False).is_relative_to(root.resolve(strict=False)):
        return None
    if preloaded_bytes is not None:
        return preloaded_bytes
    try:
        return read_regular_file_bytes(path, label=f"legacy {path.name}")
    except (ContractSidecarError, OSError):
        return None


def is_reserved_legacy_sidecar(
    path: Path,
    *,
    root: Path,
    preloaded_bytes: bytes | None = None,
) -> bool:
    """Return ``True`` iff ``path`` is a confined regular non-symlink reserved sidecar."""

    expected_schema = RESERVED_CONTRACT_SIDECARS.get(path.name)
    if expected_schema is None:
        return False
    raw_bytes = _confined_regular_sidecar_bytes(path, root=root, preloaded_bytes=preloaded_bytes)
    if raw_bytes is None:
        return False
    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False
    return isinstance(raw, dict) and raw.get("schema") == expected_schema


__all__ = [
    "CONTRACT_SIDECARS_DIR",
    "PARTIAL_LANDINGS_FILENAME",
    "PARTIAL_LANDINGS_SCHEMA",
    "POST_LANDING_DEBT_FILENAME",
    "POST_LANDING_DEBT_SCHEMA",
    "PRE_PR_ATTESTATION_FILENAME",
    "PRE_PR_ATTESTATION_SCHEMA",
    "RESERVED_CONTRACT_SIDECARS",
    "SYNC_STALE_ENTRIES_FILENAME",
    "SYNC_STALE_ENTRIES_SCHEMA",
    "atomic_write_sidecar_json",
    "canonical_sidecar_path",
    "clear_contract_sidecar",
    "fsync_directory",
    "is_reserved_legacy_sidecar",
    "legacy_sidecar_path",
    "read_contract_sidecar",
    "read_contract_sidecar_with_bytes",
    "read_regular_file_bytes",
    "read_single_sidecar_with_bytes",
    "sidecar_dir_for_contract",
    "write_contract_sidecar",
]
