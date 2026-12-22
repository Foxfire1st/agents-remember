"""Read-only package source-closure staging and bounded process-group subprocess execution."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pydantic import ValidationError

from agents_remember.errors import VerificationError
from agents_remember.models.knowledge_files.formal import formal_bytes_sha256
from agents_remember.models.knowledge_files.records import ProofPackageRecord
from agents_remember.models.knowledge_files.shapes import require_repository_path
from agents_remember.models.verification import formal_source_closure_sha256

_KILL_GRACE_SECONDS: Final = 0.5


@dataclass(frozen=True)
class StagedPackageSpec:
    """Validated in-memory package source closure ready for read-only staging."""

    entrypoint: str
    files: tuple[tuple[str, bytes], ...]
    source_closure_sha256: str
    package_id: str | None = None


@dataclass(frozen=True)
class SubprocessOutcome:
    """Bounded subprocess execution result with explicit timeout and launch-error flags."""

    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool = False
    launch_error: str | None = None


def allowlisted_subprocess_env(isolated_home: Path, tmp_dir: Path) -> dict[str, str]:
    """Minimal allowlisted environment preventing ambient secret leakage or Bend telemetry."""

    return {
        "PATH": "/usr/bin:/bin",
        "HOME": isolated_home.as_posix(),
        "TMPDIR": tmp_dir.as_posix(),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "BEND_NO_TELEMETRY": "1",
        "LEAN_STACK_SIZE_KB": "4194304",
    }


def _terminate_process_group(pgid: int) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            return
        except PermissionError:
            return
        if sig == signal.SIGTERM:
            try:
                os.waitpid(-pgid, os.WNOHANG)
            except ChildProcessError:
                return


def run_bounded_subprocess(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout_seconds: float,
) -> SubprocessOutcome:
    """Execute one subprocess in its own process group with bounded timeout and ``os.killpg`` teardown."""

    if timeout_seconds <= 0:
        raise VerificationError(
            "invalid_timeout", f"timeout must be positive, got {timeout_seconds}"
        )
    try:
        proc = subprocess.Popen(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=dict(env),
            start_new_session=True,
        )
    except OSError as error:
        return SubprocessOutcome(exit_code=None, stdout="", stderr="", launch_error=str(error))

    try:
        out_bytes, err_bytes = proc.communicate(timeout=timeout_seconds)
        return SubprocessOutcome(
            exit_code=proc.returncode,
            stdout=out_bytes.decode("utf-8", errors="replace"),
            stderr=err_bytes.decode("utf-8", errors="replace"),
        )
    except subprocess.TimeoutExpired:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            out_bytes, err_bytes = proc.communicate(timeout=_KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            _terminate_process_group(proc.pid)
            out_bytes, err_bytes = proc.communicate()
        # Ensure any remaining process-group descendant (even one ignoring SIGTERM) is terminated.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        return SubprocessOutcome(
            exit_code=proc.returncode,
            stdout=out_bytes.decode("utf-8", errors="replace"),
            stderr=err_bytes.decode("utf-8", errors="replace"),
            timed_out=True,
        )
    finally:
        if proc.poll() is None:
            _terminate_process_group(proc.pid)
            proc.communicate()


def _infer_memory_root(package_path: Path, explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit.expanduser().resolve()
    resolved = package_path.resolve()
    if resolved.parent.name == "proof-packages" and resolved.parent.parent.name == "knowledge":
        return resolved.parent.parent.parent
    raise VerificationError(
        "invalid_package",
        f"cannot infer memory root from proof package path {package_path}; pass --memory-root",
    )


def _read_regular_confined(root: Path, relpath: str) -> bytes:
    clean_rel = require_repository_path(relpath)
    resolved_root = root.resolve()
    current = resolved_root
    for part in Path(clean_rel).parts:
        current = current / part
        if current.is_symlink():
            raise VerificationError(
                "invalid_package", f"source file {clean_rel!r} traverses symlink"
            )
    resolved = current.resolve()
    if not resolved.is_relative_to(resolved_root):
        raise VerificationError(
            "invalid_package", f"source file {clean_rel!r} escapes {resolved_root}"
        )
    if not resolved.is_file():
        raise VerificationError(
            "invalid_package", f"source file {clean_rel!r} is missing under {resolved_root}"
        )
    return resolved.read_bytes()


def _load_ppk_spec(package_path: Path, memory_root: Path | None) -> StagedPackageSpec:
    try:
        record = ProofPackageRecord.model_validate(
            json.loads(package_path.read_text(encoding="utf-8"))
        )
    except (OSError, json.JSONDecodeError, ValidationError) as error:
        raise VerificationError(
            "invalid_package", f"invalid proof package {package_path}: {error}"
        ) from error
    mem_root = _infer_memory_root(package_path, memory_root)
    source_paths = {item.path for item in record.sourceFiles}
    if record.entrypoint not in source_paths:
        raise VerificationError(
            "invalid_package",
            f"proof package {record.id} entrypoint {record.entrypoint!r} is absent from sourceFiles",
        )
    files: list[tuple[str, bytes]] = []
    digest_pairs: list[tuple[str, str]] = []
    for item in sorted(record.sourceFiles, key=lambda entry: entry.path):
        raw = _read_regular_confined(mem_root, item.path)
        actual = formal_bytes_sha256(raw)
        if actual != item.sha256:
            raise VerificationError(
                "invalid_package",
                f"proof package {record.id} source {item.path!r} SHA-256 mismatch: "
                f"recorded {item.sha256}, actual {actual}",
            )
        files.append((item.path, raw))
        digest_pairs.append((item.path, actual))
    return StagedPackageSpec(
        entrypoint=record.entrypoint,
        files=tuple(files),
        source_closure_sha256=formal_source_closure_sha256(record.entrypoint, digest_pairs),
        package_id=record.id,
    )


def _select_directory_entrypoint(
    rel_paths: Sequence[str], package_dir: Path, entrypoint: str | None
) -> str:
    if entrypoint is not None:
        chosen = require_repository_path(entrypoint)
        if chosen not in rel_paths:
            raise VerificationError(
                "invalid_package", f"entrypoint {chosen!r} not found in {package_dir}"
            )
        return chosen
    if "PROOF.bend" in rel_paths:
        return "PROOF.bend"
    bend_files = [rel for rel in rel_paths if rel.endswith(".bend")]
    if len(bend_files) != 1:
        raise VerificationError(
            "invalid_package",
            f"package directory {package_dir} has {len(bend_files)} .bend files; pass --entrypoint",
        )
    return bend_files[0]


def _load_directory_spec(package_dir: Path, entrypoint: str | None) -> StagedPackageSpec:
    resolved_dir = package_dir.resolve()
    files: list[tuple[str, bytes]] = []
    digest_pairs: list[tuple[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(resolved_dir, followlinks=False):
        current = Path(dirpath)
        for dirname in sorted(dirnames):
            if (current / dirname).is_symlink():
                raise VerificationError(
                    "invalid_package", f"disallowed symlink directory in {package_dir}"
                )
        for filename in sorted(filenames):
            candidate = current / filename
            if candidate.is_symlink() or not candidate.is_file():
                raise VerificationError(
                    "invalid_package", f"disallowed non-regular file {candidate}"
                )
            rel = require_repository_path(candidate.relative_to(resolved_dir).as_posix())
            raw = candidate.read_bytes()
            files.append((rel, raw))
            digest_pairs.append((rel, formal_bytes_sha256(raw)))
    if not files:
        raise VerificationError(
            "invalid_package", f"package directory {package_dir} contains no files"
        )
    files.sort(key=lambda item: item[0])
    chosen = _select_directory_entrypoint([rel for rel, _raw in files], package_dir, entrypoint)
    return StagedPackageSpec(
        entrypoint=chosen,
        files=tuple(files),
        source_closure_sha256=formal_source_closure_sha256(chosen, digest_pairs),
    )


def load_package_spec(
    package_path: Path,
    *,
    memory_root: Path | None = None,
    entrypoint: str | None = None,
) -> StagedPackageSpec:
    """Resolve a ``PPK-*.json``, single ``.bend`` file, or directory into a verified source closure."""

    candidate = package_path.expanduser()
    if candidate.is_symlink() or not candidate.exists():
        raise VerificationError(
            "invalid_package", f"package path does not exist or is symlink: {package_path}"
        )
    if candidate.is_dir():
        return _load_directory_spec(candidate, entrypoint)
    if candidate.suffix == ".json":
        return _load_ppk_spec(candidate, memory_root)
    if not candidate.is_file():
        raise VerificationError(
            "invalid_package", f"package path is not a regular file: {package_path}"
        )
    raw = candidate.read_bytes()
    rel = require_repository_path(candidate.name)
    digest = formal_bytes_sha256(raw)
    return StagedPackageSpec(
        entrypoint=rel,
        files=((rel, raw),),
        source_closure_sha256=formal_source_closure_sha256(rel, ((rel, digest),)),
    )


def build_inline_package_spec(filename: str, source_text: str) -> StagedPackageSpec:
    """Construct a single-file package closure in memory (used for bootstrap smoke proofs)."""

    rel = require_repository_path(filename)
    raw = source_text.encode("utf-8")
    digest = formal_bytes_sha256(raw)
    return StagedPackageSpec(
        entrypoint=rel,
        files=((rel, raw),),
        source_closure_sha256=formal_source_closure_sha256(rel, ((rel, digest),)),
    )


def _restore_writable_tree(root: Path) -> None:
    if not root.exists():
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current = Path(dirpath)
        with suppress(OSError):
            os.chmod(current, 0o700)
        for dirname in dirnames:
            with suppress(OSError):
                os.chmod(current / dirname, 0o700)
        for filename in filenames:
            with suppress(OSError):
                os.chmod(current / filename, 0o600)


@contextmanager
def isolated_readonly_stage(spec: StagedPackageSpec) -> Iterator[tuple[Path, Path, Path]]:
    """Stage ``spec.files`` read-only (``0o444`` files / ``0o555`` dirs) and guarantee cleanup."""

    stage_root = Path(tempfile.mkdtemp(prefix="ar-verify-"))
    src_root = stage_root / "src"
    out_dir = stage_root / "out"
    home_dir = stage_root / "home"
    try:
        src_root.mkdir(mode=0o700)
        out_dir.mkdir(mode=0o700)
        home_dir.mkdir(mode=0o700)
        created_dirs: set[Path] = {src_root}
        for relpath, raw in spec.files:
            dest = (src_root / relpath).resolve()
            if not dest.is_relative_to(src_root.resolve()):
                raise VerificationError(
                    "invalid_package", f"staged path escapes sandbox: {relpath!r}"
                )
            parent = dest.parent
            while parent != src_root and parent not in created_dirs:
                created_dirs.add(parent)
                parent = parent.parent
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
            os.chmod(dest, 0o444)
        for directory in sorted(created_dirs, key=lambda p: len(p.parts), reverse=True):
            os.chmod(directory, 0o555)
        yield src_root / spec.entrypoint, out_dir, home_dir
    finally:
        _restore_writable_tree(src_root)
        shutil.rmtree(stage_root, ignore_errors=True)


__all__ = [
    "StagedPackageSpec",
    "SubprocessOutcome",
    "allowlisted_subprocess_env",
    "build_inline_package_spec",
    "isolated_readonly_stage",
    "load_package_spec",
    "run_bounded_subprocess",
]
