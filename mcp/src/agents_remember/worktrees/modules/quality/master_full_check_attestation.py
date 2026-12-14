"""Attestation storage, artifact retention, and read-only verification for master full-check (L92-R3)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from agents_remember.kernel.canonical_json import canonical_json_bytes
from agents_remember.worktrees.modules.quality.gate import (
    REPORT_DIRECTORY_NAME,
    TEST_RESULTS_REPORT_NAME,
)
from agents_remember.worktrees.modules.quality.published_manifest import (
    REPORT_SET_MANIFEST,
    load_published_quality_manifest,
)
from agents_remember.worktrees.modules.quality.report_publication_paths import (
    published_report_path_from_manifest,
)
from agents_remember.worktrees.outside_scratch import record_for, recorded_root
from agents_remember.worktrees.worktree_contract import WorktreeContract

MASTER_FULL_CHECK_ATTESTATION_SCHEMA = "ar-master-full-check-attestation/v1"
MASTER_FULL_CHECK_DIR = "master-full-check"
ATTESTATION_FILENAME = "attestation.json"
EVIDENCE_SUBDIR = "evidence"

ReleaseIntent = Literal["final", "checkpoint"]
AttestationMode = Literal["full", "mik-r09-only"]


@dataclass(frozen=True)
class MasterPairIdentity:
    """Exact paired code/memory commits, trees, bases, and release intent (L92-R2/R3)."""

    repository: str
    release_intent: ReleaseIntent
    code_commit: str
    code_tree: str
    memory_content_commit: str
    memory_tree: str
    code_base: str
    memory_base: str
    diff_base: str

    def summary_tuple(self) -> str:
        return (
            f"releaseIntent={self.release_intent}, "
            f"codeCommit={self.code_commit[:12]}, codeTree={self.code_tree[:12]}, "
            f"memoryContentCommit={self.memory_content_commit[:12] or '(none)'}, "
            f"memoryTree={self.memory_tree[:12] or '(none)'}, "
            f"codeBase={self.code_base[:12]}, memoryBase={self.memory_base[:12] or '(none)'}"
        )


@dataclass(frozen=True)
class AttestationCheckResult:
    """Result of pure read-only attestation verification (L92-R2/R3)."""

    valid: bool
    reason: str
    attestation_path: Path | None = None
    record: dict[str, Any] | None = None


def outside_scratch_base(contract: WorktreeContract) -> Path:
    """Return the enclosure's outside-scratch root path without creating directories."""

    recorded = recorded_root(contract)
    if recorded is not None:
        return recorded.root
    return record_for(contract).root


def attestation_key(identity: MasterPairIdentity) -> str:
    """Deterministic key bound to exact repo, release intent, commits, trees, and bases."""

    material = {
        "repository": identity.repository,
        "releaseIntent": identity.release_intent,
        "codeCommit": identity.code_commit,
        "codeTree": identity.code_tree,
        "memoryContentCommit": identity.memory_content_commit,
        "memoryTree": identity.memory_tree,
        "codeBase": identity.code_base,
        "memoryBase": identity.memory_base,
        "diffBase": identity.diff_base,
    }
    digest = hashlib.sha256(canonical_json_bytes(material)).hexdigest()
    return f"{identity.release_intent}-{digest[:20]}"


def attestation_dir(contract: WorktreeContract, identity: MasterPairIdentity) -> Path:
    return outside_scratch_base(contract) / MASTER_FULL_CHECK_DIR / attestation_key(identity)


def attestation_path(contract: WorktreeContract, identity: MasterPairIdentity) -> Path:
    return attestation_dir(contract, identity) / ATTESTATION_FILENAME


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_directory(directory: Path) -> None:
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


def require_no_symlink_below(path: Path, *, root: Path) -> None:
    """Refuse symlinks at ``root`` or any descendant component up to ``path``."""

    if root.is_symlink():
        raise OSError(f"refusing symlink at attestation root: {root}")
    try:
        rel = path.relative_to(root)
    except ValueError as error:
        raise OSError(f"attestation path {path} escapes root {root}") from error
    current = root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise OSError(f"refusing symlink in attestation path: {current}")


def atomic_write_attestation(
    contract: WorktreeContract,
    identity: MasterPairIdentity,
    payload: dict[str, Any],
) -> Path:
    """Atomically write ``attestation.json`` under ``outside_scratch.root``, refusing symlinks."""

    root = outside_scratch_base(contract)
    target = attestation_path(contract, identity)
    require_no_symlink_below(target, root=root)
    target.parent.mkdir(parents=True, exist_ok=True)
    require_no_symlink_below(target, root=root)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=target.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if target.is_symlink():
            raise OSError(f"refusing symlink at attestation file: {target}")
        os.replace(tmp_path, target)
        _fsync_directory(target.parent)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return target


def retain_certifying_artifacts(
    isolated_worktree_group: Path,
    destination_dir: Path,
    *,
    scratch_root: Path,
) -> tuple[Path, str, Path | None]:
    """Copy verified certifying manifest and report artifacts before temp clone cleanup (L92-R3)."""

    reports_dir = isolated_worktree_group / REPORT_DIRECTORY_NAME
    manifest_src = reports_dir / REPORT_SET_MANIFEST
    if not manifest_src.is_file() or manifest_src.is_symlink():
        raise RuntimeError(f"certifying quality manifest is missing: {manifest_src}")
    manifest = load_published_quality_manifest(reports_dir)
    result_src = published_report_path_from_manifest(
        reports_dir, manifest, manifest.result_decoder.artifactPath
    )
    if not result_src.is_file() or result_src.is_symlink():
        raise RuntimeError(f"published certifying result artifact is missing: {result_src}")

    evidence_dir = destination_dir / EVIDENCE_SUBDIR
    require_no_symlink_below(evidence_dir, root=scratch_root)
    evidence_dir.mkdir(parents=True, exist_ok=True)

    retained_manifest = evidence_dir / REPORT_SET_MANIFEST
    require_no_symlink_below(retained_manifest, root=scratch_root)
    shutil.copy2(manifest_src, retained_manifest)

    retained_result = evidence_dir / manifest.result_decoder.artifactPath
    require_no_symlink_below(retained_result, root=scratch_root)
    retained_result.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(result_src, retained_result)

    retained_report: Path | None = None
    report_src = reports_dir / TEST_RESULTS_REPORT_NAME
    if report_src.is_file() and not report_src.is_symlink():
        retained_report = evidence_dir / TEST_RESULTS_REPORT_NAME
        require_no_symlink_below(retained_report, root=scratch_root)
        shutil.copy2(report_src, retained_report)

    return retained_manifest, _sha256_file(retained_manifest), retained_report


def _verify_identity_fields(record: dict[str, Any], identity: MasterPairIdentity) -> str | None:
    expected = (
        ("repository", identity.repository),
        ("releaseIntent", identity.release_intent),
        ("codeCommit", identity.code_commit),
        ("codeTree", identity.code_tree),
        ("memoryContentCommit", identity.memory_content_commit),
        ("memoryTree", identity.memory_tree),
        ("codeBase", identity.code_base),
        ("memoryBase", identity.memory_base),
        ("diffBase", identity.diff_base),
    )
    for field_name, want in expected:
        got = record.get(field_name)
        if got != want:
            return f"attestation {field_name} mismatch (expected {want!r}, got {got!r})"
    return None


def _verify_retained_manifest(
    record: dict[str, Any],
    *,
    att_dir: Path,
    scratch_root: Path,
) -> str | None:
    raw_path = record.get("retainedManifestPath")
    expected_sha = record.get("retainedManifestSha256")
    if not isinstance(raw_path, str) or not raw_path or not isinstance(expected_sha, str):
        return "attestation is missing retained certifying manifest path or digest"
    manifest_path = Path(raw_path)
    try:
        require_no_symlink_below(manifest_path, root=scratch_root)
        manifest_path.relative_to(att_dir)
    except (OSError, ValueError) as error:
        return f"retained certifying manifest path is invalid: {error}"
    if not manifest_path.is_file():
        return f"retained certifying manifest is missing at {manifest_path}"
    actual_sha = _sha256_file(manifest_path)
    if actual_sha != expected_sha:
        return (
            f"retained certifying manifest digest mismatch "
            f"(expected {expected_sha[:12]}, got {actual_sha[:12]})"
        )
    return None


def _load_pass_attestation(
    target: Path, *, root: Path, identity: MasterPairIdentity
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        require_no_symlink_below(target, root=root)
    except OSError as error:
        return None, str(error)
    if not target.is_file():
        return None, f"no attestation found at {target.as_posix()} for ({identity.summary_tuple()})"
    try:
        record = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return None, f"attestation unreadable: {error}"
    if (
        not isinstance(record, dict)
        or record.get("schema") != MASTER_FULL_CHECK_ATTESTATION_SCHEMA
        or record.get("verdict") != "pass"
    ):
        return None, "attestation schema or verdict is invalid"
    return record, None


def _verify_full_profile(
    record: dict[str, Any],
    *,
    expected_profile_digest: str | None,
    expected_selection_id: str | None,
) -> str | None:
    if record.get("mode") != "full":
        return f"masterFullCheck is enabled so mode='full' is required (got mode={record.get('mode')!r})"
    if expected_profile_digest and record.get("profileDigest") != expected_profile_digest:
        return "attestation profileDigest does not match the current certification profile"
    if expected_selection_id and record.get("profileSelectionId") != expected_selection_id:
        return "attestation profileSelectionId does not match the current certification profile"
    return None


def _verify_attestation_mode(
    record: dict[str, Any],
    *,
    require_full: bool,
    profile_expectation: tuple[str | None, str | None],
    manifest_roots: tuple[Path, Path],
) -> str | None:
    att_dir, scratch_root = manifest_roots
    mode = record.get("mode")
    if require_full:
        expected_digest, expected_selection = profile_expectation
        err = _verify_full_profile(
            record,
            expected_profile_digest=expected_digest,
            expected_selection_id=expected_selection,
        )
        return err or _verify_retained_manifest(record, att_dir=att_dir, scratch_root=scratch_root)
    if mode not in {"mik-r09-only", "full"}:
        return f"unsupported attestation mode {mode!r}"
    return (
        _verify_retained_manifest(record, att_dir=att_dir, scratch_root=scratch_root)
        if mode == "full"
        else None
    )


def verify_master_attestation(
    contract: WorktreeContract,
    identity: MasterPairIdentity,
    *,
    require_full: bool,
    expected_profile_digest: str | None = None,
    expected_selection_id: str | None = None,
) -> AttestationCheckResult:
    """Pure read-only verification of an existing master full-check attestation (L92-R2/R3)."""

    root = outside_scratch_base(contract)
    att_dir = attestation_dir(contract, identity)
    target = att_dir / ATTESTATION_FILENAME
    record, load_error = _load_pass_attestation(target, root=root, identity=identity)
    if load_error is not None or record is None:
        return AttestationCheckResult(False, load_error or "attestation invalid", target)
    mismatch = _verify_identity_fields(record, identity)
    if mismatch is not None:
        return AttestationCheckResult(False, mismatch, target, record)
    mode_error = _verify_attestation_mode(
        record,
        require_full=require_full,
        profile_expectation=(expected_profile_digest, expected_selection_id),
        manifest_roots=(att_dir, root),
    )
    if mode_error is not None:
        return AttestationCheckResult(False, mode_error, target, record)
    return AttestationCheckResult(True, "attestation verified", target, record)


def _is_verified_outside_scratch_entry(raw: object, *, att_dir: Path, scratch_root: Path) -> bool:
    if (
        not isinstance(raw, dict)
        or raw.get("schema") != MASTER_FULL_CHECK_ATTESTATION_SCHEMA
        or raw.get("verdict") != "pass"
    ):
        return False
    mode = raw.get("mode")
    if mode == "full":
        return _verify_retained_manifest(raw, att_dir=att_dir, scratch_root=scratch_root) is None
    return mode == "mik-r09-only"


def iter_outside_scratch_attestations(contract: WorktreeContract) -> list[dict[str, Any]]:
    """Read-only scan of valid pass attestations under this contract's outside-scratch root."""

    root = outside_scratch_base(contract)
    base_dir = root / MASTER_FULL_CHECK_DIR
    try:
        require_no_symlink_below(base_dir, root=root)
    except OSError:
        return []
    if not base_dir.is_dir():
        return []
    found: list[dict[str, Any]] = []
    for child in sorted(base_dir.iterdir()):
        if child.is_symlink() or not child.is_dir():
            continue
        att_file = child / ATTESTATION_FILENAME
        if att_file.is_symlink() or not att_file.is_file():
            continue
        try:
            raw = json.loads(att_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if _is_verified_outside_scratch_entry(raw, att_dir=child, scratch_root=root):
            found.append(raw)
    return found
