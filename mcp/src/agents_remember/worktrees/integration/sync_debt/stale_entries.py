"""Atomic sidecar for sync-time RLZ-*/PRF-* debt and leaf propagation (L92-R4)."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any

from agents_remember.worktrees.modules.git import is_ancestor
from agents_remember.worktrees.services import (
    SyncStaleEntriesResult,
    SyncStaleEntryRequest,
    WorktreeServicesUnboundError,
    worktree_services,
)
from agents_remember.worktrees.sync_transaction_state import SyncOperationRecord
from agents_remember.worktrees.worktree_contract import WorktreeContract

SYNC_STALE_ENTRIES_SCHEMA = "ar-sync-stale-entries/v1"
SYNC_STALE_ENTRIES_FILENAME = "sync-stale-entries.json"


def sync_stale_entries_path(contract: WorktreeContract) -> Path:
    """Canonical path beside ``series-contract.md`` in the enclosure directory."""

    return contract.contract_path.parent / SYNC_STALE_ENTRIES_FILENAME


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


def _atomic_write_json_no_symlink(path: Path, payload: dict[str, Any]) -> Path:
    if path.is_symlink() or path.parent.is_symlink():
        raise OSError(f"refusing symlink at sync stale entries sidecar: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if path.is_symlink():
            raise OSError(f"refusing symlink at sync stale entries sidecar: {path}")
        os.replace(tmp_path, path)
        _fsync_directory(path.parent)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    return path


def read_sync_stale_entries(contract_path: Path) -> dict[str, Any] | None:
    """Read and validate the sync stale entries sidecar beside ``contract_path``."""

    sidecar = contract_path.parent / SYNC_STALE_ENTRIES_FILENAME
    if sidecar.is_symlink() or not sidecar.is_file():
        return None
    try:
        raw = json.loads(sidecar.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("schema") != SYNC_STALE_ENTRIES_SCHEMA:
        return None
    return raw


def matching_sync_stale_entries(
    contract_path: Path,
    *,
    code_head: str,
    memory_head: str,
) -> dict[str, Any] | None:
    """Return the persisted sync stale entries record only when it matches the synced pair."""

    raw = read_sync_stale_entries(contract_path)
    if raw is None:
        return None
    if raw.get("codeHead") != code_head or raw.get("memoryHead") != memory_head:
        return None
    return raw


def _build_sidecar_payload(
    *,
    code_head: str,
    memory_head: str,
    result: SyncStaleEntriesResult,
) -> dict[str, Any]:
    entries = [item.to_dict() for item in result.entries]
    paths = sorted({item.path for item in result.entries})
    return {
        "schema": SYNC_STALE_ENTRIES_SCHEMA,
        "codeHead": code_head,
        "memoryHead": memory_head,
        "evaluated": result.evaluated,
        "unreadableReason": result.unreadable_reason,
        "entries": entries,
        "staleEntryPaths": paths,
    }


def _prior_stale_paths(contract: WorktreeContract) -> tuple[str, ...]:
    existing = read_sync_stale_entries(contract.contract_path)
    if existing is None:
        return ()
    raw_paths = existing.get("staleEntryPaths")
    if not isinstance(raw_paths, list):
        return ()
    return tuple(p for p in raw_paths if isinstance(p, str) and p)


def evaluate_and_persist_sync_stale_entries(
    contract: WorktreeContract,
    record: SyncOperationRecord,
) -> dict[str, Any] | None:
    """Evaluate RLZ-*/PRF-* debt on a finalized sync and persist atomically to the sidecar.

    Preserves any existing sidecar across subsequent ``already-current`` or ``skip`` syncs,
    and re-checks previously recorded stale paths so unresolved debt is never lost by a
    later sync touching different files.
    """

    if record.memory is None or record.memory.plan == "skip":
        return None
    if record.code.plan == "already-current" and record.memory.plan == "already-current":
        return read_sync_stale_entries(contract.contract_path)
    code_head = record.code.resultHead
    memory_head = record.memory.resultHead
    if not code_head or not memory_head:
        return None
    try:
        gate = worktree_services().knowledge_gate
    except WorktreeServicesUnboundError:
        return None
    if gate is None:
        return None
    code_bases = tuple(
        commit
        for commit in (record.code.preSyncHead, record.code.sourceCommit)
        if commit and commit != code_head
    )
    memory_bases = tuple(
        commit
        for commit in (record.memory.preSyncHead, record.memory.sourceCommit)
        if commit and commit != memory_head
    )
    extra_paths = _prior_stale_paths(contract)
    result = gate.sync_stale_entries(
        SyncStaleEntryRequest(
            memory_repository=Path(record.memory.repository),
            memory_commit=memory_head,
            memory_bases=memory_bases,
            code_repository=Path(record.code.repository),
            code_commit=code_head,
            code_bases=code_bases,
            extra_paths=extra_paths,
        )
    )
    payload = _build_sidecar_payload(code_head=code_head, memory_head=memory_head, result=result)
    _atomic_write_json_no_symlink(sync_stale_entries_path(contract), payload)
    return payload


def _safe_is_ancestor(repository: Path, ancestor: str, descendant: str) -> bool:
    if not ancestor or not descendant:
        return False
    if ancestor == descendant:
        return True
    try:
        return is_ancestor(repository, ancestor, descendant)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return False


def _sidecar_paths_if_bound(
    contract: WorktreeContract,
    sidecar_contract_path: Path,
    *,
    code_targets: tuple[str, ...],
    memory_targets: tuple[str, ...],
) -> set[str]:
    raw = read_sync_stale_entries(sidecar_contract_path)
    if raw is None or raw.get("evaluated") is not True:
        return set()
    code_head = raw.get("codeHead")
    memory_head = raw.get("memoryHead")
    if not isinstance(code_head, str) or not isinstance(memory_head, str):
        return set()
    if contract.memory_repo_path is None:
        return set()
    code_ok = any(
        _safe_is_ancestor(contract.code_repo_path, code_head, target) for target in code_targets
    )
    memory_ok = any(
        _safe_is_ancestor(contract.memory_repo_path, memory_head, target)
        for target in memory_targets
    )
    if not (code_ok and memory_ok):
        return set()
    raw_paths = raw.get("staleEntryPaths")
    if not isinstance(raw_paths, list):
        return set()
    return {p for p in raw_paths if isinstance(p, str) and p}


def stale_entry_paths_for_leaf(
    contract: WorktreeContract,
    *,
    code_base: str,
    memory_base: str,
    code_head: str | None = None,
    memory_head: str | None = None,
) -> tuple[str, ...]:
    """Union unresolved ``staleEntryPaths`` from the leaf sidecar and parent master sidecar.

    Parent master sidecar must be an ancestor of the leaf's recorded ``(code_base, memory_base)``;
    the leaf's own sidecar may be bound to either the recorded base or the leaf's current synced
    head pair.
    """

    if contract.kind != "leaf" or contract.memory_repo_path is None:
        return ()
    paths: set[str] = set()
    leaf_code_targets = tuple(t for t in (code_base, code_head) if t)
    leaf_memory_targets = tuple(t for t in (memory_base, memory_head) if t)
    paths.update(
        _sidecar_paths_if_bound(
            contract,
            contract.contract_path,
            code_targets=leaf_code_targets,
            memory_targets=leaf_memory_targets,
        )
    )
    if contract.parent_contract_path is not None:
        paths.update(
            _sidecar_paths_if_bound(
                contract,
                contract.parent_contract_path,
                code_targets=(code_base,),
                memory_targets=(memory_base,),
            )
        )
    return tuple(sorted(paths))
