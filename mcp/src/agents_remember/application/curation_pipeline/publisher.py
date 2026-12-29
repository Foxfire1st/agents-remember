"""Failure-safe CAS promotion and deterministic post-promote finalizer (0 LLM calls).

Promotes a frozen validated :class:`TreeDelta` from its pinned Git ``candidate_tree`` under
full-commit SIGTERM deferral, verifies every target path against Git ``pre_tree`` before
mutating it (and verifies the final live tree against ``candidate_tree``), refreshes live
derived route indexes and briefs deterministically, runs live MQC and live coherence, and
rolls back only this transaction's applied paths from Git ``pre_tree`` on any failure without
ever clobbering concurrent external edits.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import hashlib
import json
import os
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agents_remember.application.file_briefs.folder import WriteReport as BriefWriteReport
from agents_remember.kernel.coordination_context.models import StorageSettings
from agents_remember.kernel.git_command import run_git
from agents_remember.kernel.route_index import build_route_indexes
from agents_remember.memory_quality.curator_checklist import (
    ATTESTATION_FILE_NAME,
    report_path_for,
)
from agents_remember.models.curation_pipeline import CoherencePublicationOutcome, WriteManifest
from agents_remember.models.knowledge_files.documents import ONBOARDING_ROOT
from agents_remember.worktrees.git_worktree_manager import contract_context

from .config import HarnessAbort, StopReason
from .lease import defer_sigterm_during_commit

if TYPE_CHECKING:
    from .worktree_tx import MemoryTransaction, TreeDelta

_GIT_CAT_TIMEOUT_SECONDS = 30.0
AT_FDCWD = -100
_RENAME_NOREPLACE = 1
_RENAME_EXCHANGE = 2


@dataclass(frozen=True, slots=True)
class _TreeEntry:
    """Mode and Git blob SHA for one path in a Git tree (zero file bytes held in RAM)."""

    mode: int
    blob_sha: str


_ACTIVE_PRE_CHECK: ContextVar[tuple[Path, str, _TreeEntry | None] | None] = ContextVar(
    "_ar_active_pre_check", default=None
)


@dataclass(frozen=True, slots=True)
class PublicationResult:
    """Outcome of CAS promotion plus the single deterministic post-promote finalization pass."""

    delta: TreeDelta
    live_memory_tree: str
    briefs_manifest: WriteManifest = field(default_factory=WriteManifest)
    briefs_problem: str | None = None
    briefs_refreshed: bool = False
    route_indexes_refreshed: tuple[str, ...] = ()
    live_mqc: dict[str, Any] = field(default_factory=dict)
    coherence_outcome: CoherencePublicationOutcome | None = None
    coherence_payload: dict[str, Any] = field(default_factory=dict)
    questions_published: tuple[str, ...] = ()
    questions_external_written: tuple[str, ...] = ()

    @property
    def briefs_status(self) -> str:
        if self.briefs_problem:
            has_writes = bool(self.briefs_manifest.written or self.briefs_manifest.removed)
            return "partial" if has_writes else "deferred"
        return "refreshed" if self.briefs_refreshed else "skipped"

    def to_summary(self) -> dict[str, Any]:
        return {
            "promotedDelta": self.delta.to_write_manifest().to_dict(),
            "liveMemoryTree": self.live_memory_tree,
            "briefsManifest": self.briefs_manifest.to_dict(),
            "briefsProblem": self.briefs_problem,
            "briefsStatus": self.briefs_status,
            "routeIndexesRefreshed": list(self.route_indexes_refreshed),
            "coherenceOutcome": (
                None if self.coherence_outcome is None else self.coherence_outcome.value
            ),
            "questionsPublished": list(self.questions_published),
            "externalWritten": list(self.questions_external_written),
        }


@dataclass(slots=True)
class _PromotionState:
    """Tracks only paths and derived caches mutated by this promotion for exact rollback."""

    delta: TreeDelta
    pre_manifest: dict[str, _TreeEntry] = field(default_factory=dict)
    cand_manifest: dict[str, _TreeEntry] = field(default_factory=dict)
    applied_written: list[str] = field(default_factory=list)
    applied_removed: list[str] = field(default_factory=list)
    route_indexes_refreshed: bool = False
    briefs_refreshed: bool = False


def _tx_module() -> Any:
    from . import worktree_tx  # noqa: PLC0415

    return worktree_tx


def _git_blob_sha(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data).hexdigest()


def _read_tree_manifest(repo: Path, tree_sha: str) -> dict[str, _TreeEntry]:
    proc = run_git(repo, ["ls-tree", "-r", "-z", tree_sha])
    if proc.returncode != 0:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT, f"git ls-tree failed: {proc.stderr.strip()}"
        )
    entries: dict[str, _TreeEntry] = {}
    for record in proc.stdout.split("\0"):
        if "\t" in record:
            meta, rel = record.split("\t", 1)
            parts = meta.split(" ")
            if len(parts) == 3 and parts[1] == "blob":
                entries[rel] = _TreeEntry(0o755 if parts[0] == "100755" else 0o644, parts[2])
    return entries


def _read_git_blob(repo: Path, blob_sha: str) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "blob", blob_sha],
        capture_output=True,
        check=False,
        timeout=_GIT_CAT_TIMEOUT_SECONDS,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace")
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT, f"git cat-file failed ({blob_sha}): {err}"
        )
    return proc.stdout


def _renameat2(src: Path, dst: Path, flags: int) -> None:
    """Invoke Linux ``renameat2(2)`` atomically; raise ``OSError(ENOSYS)`` if unavailable."""
    libc = ctypes.CDLL(None, use_errno=True)
    fn = getattr(libc, "renameat2", None)
    if fn is None:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS), str(src), None, str(dst))
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    ctypes.set_errno(0)
    rc = fn(AT_FDCWD, os.fsencode(src), AT_FDCWD, os.fsencode(dst), flags)
    if rc != 0:
        err = ctypes.get_errno() or errno.EIO
        raise OSError(err, os.strerror(err), str(src), None, str(dst))


def _matches_tree_entry(path: Path, entry: _TreeEntry) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        return _git_blob_sha(path.read_bytes()) == entry.blob_sha
    except OSError:
        return False


def _install_new_checked(tmp: Path, dst: Path, rel: str) -> None:
    _verify_live_matches_pre(dst, rel, None)
    try:
        os.link(tmp, dst)
    except FileExistsError as err:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT, f"concurrent external creation on {rel!r}"
        ) from err
    except OSError:
        try:
            _renameat2(tmp, dst, _RENAME_NOREPLACE)
        except FileExistsError as err:
            raise HarnessAbort(
                StopReason.CHECKPOINT_DRIFT, f"concurrent external creation on {rel!r}"
            ) from err
        except OSError as err:
            raise HarnessAbort(
                StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"atomic renameat2(RENAME_NOREPLACE) unsupported for {rel!r}: {err}",
            ) from err
    else:
        tmp.unlink(missing_ok=True)


def _exchange_existing_checked(tmp: Path, dst: Path, rel: str, pre_entry: _TreeEntry) -> None:
    _verify_live_matches_pre(dst, rel, pre_entry)
    try:
        _renameat2(tmp, dst, _RENAME_EXCHANGE)
    except FileNotFoundError as err:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT, f"concurrent external deletion on {rel!r}"
        ) from err
    except OSError as err:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"atomic renameat2(RENAME_EXCHANGE) unsupported for {rel!r}: {err}",
        ) from err
    if _matches_tree_entry(tmp, pre_entry):
        tmp.unlink(missing_ok=True)
        return
    try:
        _renameat2(tmp, dst, _RENAME_EXCHANGE)
    except FileNotFoundError:
        with contextlib.suppress(OSError):
            _renameat2(tmp, dst, _RENAME_NOREPLACE)
    tmp.unlink(missing_ok=True)
    raise HarnessAbort(StopReason.CHECKPOINT_DRIFT, f"concurrent external edit on {rel!r}")


def _delete_existing_checked(dst: Path, rel: str, pre_entry: _TreeEntry | None) -> None:
    if pre_entry is None:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT, f"missing pre_tree entry for {rel!r}"
        )
    _verify_live_matches_pre(dst, rel, pre_entry)
    tmp_del = dst.with_name(f".{dst.name}.{os.getpid()}.tx-del")
    tmp_del.unlink(missing_ok=True)
    try:
        _renameat2(dst, tmp_del, _RENAME_NOREPLACE)
    except FileNotFoundError as err:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT, f"concurrent external deletion on {rel!r}"
        ) from err
    except OSError as err:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"atomic renameat2(RENAME_NOREPLACE) unsupported for delete {rel!r}: {err}",
        ) from err
    if _matches_tree_entry(tmp_del, pre_entry):
        tmp_del.unlink(missing_ok=True)
        return
    try:
        _renameat2(tmp_del, dst, _RENAME_NOREPLACE)
    except FileExistsError:
        with contextlib.suppress(OSError):
            tmp_del.unlink(missing_ok=True)
    raise HarnessAbort(StopReason.CHECKPOINT_DRIFT, f"concurrent external edit on {rel!r}")


def write_atomic_bytes(dst: Path, data: bytes, mode: int = 0o644) -> None:
    """Atomically write ``data`` to ``dst`` via fsync + guarded create/exchange."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.tx-tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        active = _ACTIVE_PRE_CHECK.get()
        if active is not None and active[0] == dst:
            if active[2] is None:
                _install_new_checked(tmp, dst, active[1])
            else:
                _exchange_existing_checked(tmp, dst, active[1], active[2])
            return
        os.replace(tmp, dst)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _prune_empty_parents(start: Path, root: Path) -> None:
    parent = start
    while parent != root and parent.is_dir():
        try:
            parent.rmdir()
        except OSError:
            return
        parent = parent.parent


def _verify_live_matches_pre(dst: Path, rel: str, pre_entry: _TreeEntry | None) -> None:
    if pre_entry is None:
        if dst.exists() or dst.is_symlink():
            raise HarnessAbort(
                StopReason.CHECKPOINT_DRIFT, f"concurrent external creation on {rel!r}"
            )
    elif not _matches_tree_entry(dst, pre_entry):
        raise HarnessAbort(StopReason.CHECKPOINT_DRIFT, f"concurrent external edit on {rel!r}")


def _copy_pinned_candidate_blob(
    tx: MemoryTransaction, rel: str, cand_entry: _TreeEntry, dst: Path
) -> None:
    wt = _tx_module()
    scratch_src = tx.active_memory_root / rel
    if scratch_src.is_file() and _git_blob_sha(scratch_src.read_bytes()) == cand_entry.blob_sha:
        wt._atomic_copy_file(scratch_src, dst)
        return
    blob_bytes = _read_git_blob(tx.live_memory_root, cand_entry.blob_sha)
    with tempfile.TemporaryDirectory(prefix="ar-cand-blob-") as tmp_dir:
        tmp_src = Path(tmp_dir) / Path(rel).name
        write_atomic_bytes(tmp_src, blob_bytes, cand_entry.mode)
        wt._atomic_copy_file(tmp_src, dst)


def apply_delta_checked(tx: MemoryTransaction, state: _PromotionState) -> None:
    """Apply frozen delta with initial CAS, per-path pre_tree CAS, and post-copy tree check."""
    wt = _tx_module()
    delta, live_mem = state.delta, tx.live_memory_root
    observed_live = wt.capture_memory_tree(live_mem)
    if observed_live != tx.pre_tree:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            f"CAS refusal: live memory changed (expected={tx.pre_tree}, observed={observed_live}); "
            "zero live writes applied",
        )
    if delta.is_empty:
        return
    state.pre_manifest = _read_tree_manifest(live_mem, tx.pre_tree)
    state.cand_manifest = _read_tree_manifest(live_mem, delta.candidate_tree)
    for rel in delta.removed:
        dst = live_mem / rel
        _delete_existing_checked(dst, rel, state.pre_manifest.get(rel))
        state.applied_removed.append(rel)
        _prune_empty_parents(dst.parent, live_mem)
    for rel in delta.written:
        dst = live_mem / rel
        pre_entry = state.pre_manifest.get(rel)
        token = _ACTIVE_PRE_CHECK.set((dst, rel, pre_entry))
        try:
            _verify_live_matches_pre(dst, rel, pre_entry)
            if (cand_entry := state.cand_manifest.get(rel)) is None:
                raise HarnessAbort(StopReason.SCHEMA_OR_REGISTRY_DRIFT, f"missing blob for {rel!r}")
            _copy_pinned_candidate_blob(tx, rel, cand_entry, dst)
        finally:
            _ACTIVE_PRE_CHECK.reset(token)
        state.applied_written.append(rel)
    if (observed_after := wt.capture_memory_tree(live_mem)) != delta.candidate_tree:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            f"concurrent edit after copy (expected={delta.candidate_tree}, observed={observed_after})",
        )


def _route_index_params(tx: MemoryTransaction) -> tuple[str, StorageSettings]:
    if tx.live_contract is not None:
        ctx = contract_context(tx.live_contract)
        return ctx.code_repository_name, ctx.storage
    root_index = tx.live_memory_root / ONBOARDING_ROOT / "overview.index.json"
    repo_name = ""
    if root_index.is_file():
        with contextlib.suppress(OSError, json.JSONDecodeError):
            loaded = json.loads(root_index.read_text(encoding="utf-8"))
            if isinstance(loaded, Mapping):
                repo_name = str(loaded.get("repository") or "").strip()
    return repo_name or tx.code_root.name, StorageSettings()


def _build_live_route_indexes(tx: MemoryTransaction, *, dry_run: bool = False) -> Any:
    repo_name, storage = _route_index_params(tx)
    return build_route_indexes(
        code_root=tx.code_root,
        onboarding_root=tx.live_memory_root / ONBOARDING_ROOT,
        repository=repo_name,
        storage=storage,
        dry_run=dry_run,
    )


def _refresh_live_route_indexes(tx: MemoryTransaction, state: _PromotionState) -> tuple[str, ...]:
    if not (tx.live_memory_root / ONBOARDING_ROOT).is_dir() or not tx.code_root.is_dir():
        return ()
    touches_onboarding = any(
        rel.startswith(f"{ONBOARDING_ROOT}/") for rel in state.delta.changed_paths
    )
    if not touches_onboarding:
        preview = _build_live_route_indexes(tx, dry_run=True)
        if not preview.stale_indexes and not preview.written_indexes:
            return ()
    res = _build_live_route_indexes(tx, dry_run=False)
    state.route_indexes_refreshed = True
    return tuple(f"{ONBOARDING_ROOT}/{p}" for p in res.written_indexes)


def _restore_bytes_checked(
    dst: Path, rel: str, expected: _TreeEntry | None, data: bytes, mode: int
) -> None:
    token = _ACTIVE_PRE_CHECK.set((dst, rel, expected))
    try:
        write_atomic_bytes(dst, data, mode)
    except HarnessAbort as err:
        if err.stop_reason is not StopReason.CHECKPOINT_DRIFT:
            raise
    finally:
        _ACTIVE_PRE_CHECK.reset(token)


def _restore_applied_paths(tx: MemoryTransaction, state: _PromotionState) -> None:
    live_mem = tx.live_memory_root
    for rel in reversed(state.applied_written):
        dst, cand = live_mem / rel, state.cand_manifest.get(rel)
        if cand is None or not _matches_tree_entry(dst, cand):
            continue
        if (pre := state.pre_manifest.get(rel)) is None:
            try:
                _delete_existing_checked(dst, rel, cand)
            except HarnessAbort as err:
                if err.stop_reason is not StopReason.CHECKPOINT_DRIFT:
                    raise
                continue
            _prune_empty_parents(dst.parent, live_mem)
        else:
            _restore_bytes_checked(dst, rel, cand, _read_git_blob(live_mem, pre.blob_sha), pre.mode)
    for rel in reversed(state.applied_removed):
        dst, pre = live_mem / rel, state.pre_manifest.get(rel)
        if pre is not None and not dst.exists() and not dst.is_symlink():
            _restore_bytes_checked(dst, rel, None, _read_git_blob(live_mem, pre.blob_sha), pre.mode)


def rollback_live_promotion(tx: MemoryTransaction, state: _PromotionState) -> None:
    """Restore only this transaction's applied paths and derived caches from Git ``pre_tree``."""
    wt = _tx_module()
    post_briefs = (
        wt.index_before_write(tx.live_memory_root, tx.coordination_root)
        if state.briefs_refreshed
        else None
    )
    if state.applied_written or state.applied_removed:
        _restore_applied_paths(tx, state)
    if state.route_indexes_refreshed:
        with contextlib.suppress(Exception):
            _build_live_route_indexes(tx)
    if state.briefs_refreshed and state.delta.changed_paths:
        with contextlib.suppress(Exception):
            wt.after_memory_files_written(
                tx.live_memory_root,
                tx.code_root,
                tx.coordination_root,
                state.delta.changed_paths,
                before=post_briefs,
            )


def _verify_pre_promote_coherence_binding(tx: MemoryTransaction, delta: TreeDelta) -> None:
    if tx.staged_coherence_binding is None:
        return
    from .scratch_routes import validate_scratch_coherence_binding  # noqa: PLC0415

    if drift := validate_scratch_coherence_binding(
        tx.live_contract or tx.scratch_contract,
        tx.staged_coherence_binding,
        code_root=tx.code_root,
        check_memory_tree=delta.candidate_tree,
        check_memory_evidence=False,
    ):
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT, f"coherence drift before promotion: {'; '.join(drift)}"
        )


def _refresh_live_briefs(
    tx: MemoryTransaction, state: _PromotionState, *, refresh_briefs: bool, pre_briefs: Any
) -> tuple[WriteManifest, str | None, bool]:
    if not refresh_briefs or not state.delta.changed_paths:
        return WriteManifest(), None, False
    wt = _tx_module()
    state.briefs_refreshed = True
    res = wt.after_memory_files_written(
        tx.live_memory_root,
        tx.code_root,
        tx.coordination_root,
        state.delta.changed_paths,
        before=pre_briefs,
    )
    if isinstance(res, BriefWriteReport):
        return res.write_manifest, res.problem, True
    return WriteManifest(), (res if isinstance(res, str) else None), True


def _run_live_gates(
    tx: MemoryTransaction,
    *,
    run_live_mqc: Callable[[], dict[str, Any]] | None,
    publish_live_coherence: (
        Callable[[dict[str, Any]], tuple[CoherencePublicationOutcome, dict[str, Any]]] | None
    ),
) -> tuple[
    dict[str, Any],
    tuple[str, ...],
    tuple[str, ...],
    CoherencePublicationOutcome | None,
    dict[str, Any],
]:
    live_mqc = run_live_mqc() if run_live_mqc is not None else {}
    if live_mqc and not _mqc_passed(live_mqc):
        raise HarnessAbort(
            StopReason.GATE_FAILED,
            f"publish_transaction: post-promote live MQC failed: blocking={live_mqc.get('blockingCount')}, "
            f"status={live_mqc.get('qualityChecklistStatus')}",
        )
    from .scratch_routes import flush_staged_questions_for_coherence  # noqa: PLC0415

    q_keys, q_ext = flush_staged_questions_for_coherence(tx)
    coh_outcome: CoherencePublicationOutcome | None = None
    coh_payload: dict[str, Any] = {}
    if tx.staged_coherence_publish is not None and publish_live_coherence is not None:
        coh_outcome, coh_payload = publish_live_coherence(tx.staged_coherence_publish)
        if coh_outcome not in (
            CoherencePublicationOutcome.PUBLISHED,
            CoherencePublicationOutcome.ALREADY_CURRENT,
        ):
            raise HarnessAbort(
                StopReason.GATE_FAILED,
                f"publish_transaction: post-promote coherence failed ({coh_outcome}): {json.dumps(coh_payload)[:400]}",
            )
    return live_mqc, q_keys, q_ext, coh_outcome, coh_payload


def _quality_pair_paths(tx: MemoryTransaction) -> tuple[Path, ...]:
    if tx.live_contract is None:
        return ()
    report = report_path_for(tx.live_contract.worktree_group.resolve())
    return (report, report.with_name(ATTESTATION_FILE_NAME))


def _capture_quality_pair(tx: MemoryTransaction) -> tuple[tuple[Path, bytes | None], ...]:
    return tuple(
        (path, path.read_bytes() if path.is_file() else None) for path in _quality_pair_paths(tx)
    )


def _restore_quality_pair(prior_pair: tuple[tuple[Path, bytes | None], ...]) -> None:
    for path, prior_bytes in prior_pair:
        with contextlib.suppress(OSError):
            if prior_bytes is None:
                path.unlink(missing_ok=True)
            else:
                write_atomic_bytes(path, prior_bytes, 0o644)


class Publisher:
    """Shared deterministic post-promote finalizer (0 LLM calls) for Round 1 and Round 2+."""

    def promote_and_finalize(
        self,
        tx: MemoryTransaction,
        *,
        run_live_mqc: Callable[[], dict[str, Any]] | None = None,
        publish_live_coherence: (
            Callable[[dict[str, Any]], tuple[CoherencePublicationOutcome, dict[str, Any]]] | None
        ) = None,
        refresh_briefs: bool = True,
        after_finalize: Callable[[PublicationResult], None] | None = None,
    ) -> PublicationResult:
        """Promote frozen delta under full SIGTERM deferral, with exact rollback on any failure."""
        if tx.promoted:
            raise RuntimeError("MemoryTransaction was already promoted")
        wt = _tx_module()
        with defer_sigterm_during_commit():
            delta = tx.freeze_validated_delta()
            _verify_pre_promote_coherence_binding(tx, delta)
            pre_briefs = (
                wt.index_before_write(tx.live_memory_root, tx.coordination_root)
                if refresh_briefs
                else None
            )
            prior_quality = _capture_quality_pair(tx)
            prior_binding = tx.staged_coherence_binding
            state = _PromotionState(delta=delta)
            try:
                apply_delta_checked(tx, state)
                tx.mark_promoted(True)
                route_refreshed = _refresh_live_route_indexes(tx, state)
                briefs_manifest, briefs_problem, briefs_refreshed = _refresh_live_briefs(
                    tx, state, refresh_briefs=refresh_briefs, pre_briefs=pre_briefs
                )
                live_tree = wt.capture_memory_tree(tx.live_memory_root)
                staged_result = PublicationResult(
                    delta=delta,
                    live_memory_tree=live_tree,
                    briefs_manifest=briefs_manifest,
                    briefs_problem=briefs_problem,
                    briefs_refreshed=briefs_refreshed,
                    route_indexes_refreshed=route_refreshed,
                )
                if after_finalize is not None:
                    after_finalize(staged_result)
                live_mqc, q_keys, q_ext, coh_outcome, coh_payload = _run_live_gates(
                    tx, run_live_mqc=run_live_mqc, publish_live_coherence=publish_live_coherence
                )
                result = replace(
                    staged_result,
                    live_mqc=live_mqc,
                    coherence_outcome=coh_outcome,
                    coherence_payload=coh_payload,
                    questions_published=q_keys,
                    questions_external_written=q_ext,
                )
                tx.last_publication = result
            except BaseException:
                tx.staged_coherence_binding = prior_binding
                rollback_live_promotion(tx, state)
                _restore_quality_pair(prior_quality)
                tx.mark_promoted(False)
                raise
        return result


def _mqc_passed(mqc: Mapping[str, Any]) -> bool:
    if not mqc:
        return True
    if int(mqc.get("blockingCount") or 0) != 0:
        return False
    gate = mqc.get("knowledgeGateSummary") or mqc.get("knowledgeGate")
    if isinstance(gate, Mapping) and (
        gate.get("state") != "pass"
        or int(gate.get("openItemCount") or 0) != 0
        or int(gate.get("violationCount") or 0) != 0
    ):
        return False
    status = str(mqc.get("qualityChecklistStatus") or "").strip().lower()
    return status == "ready-for-closeout" or (mqc.get("ok") is True and not status)


__all__ = [
    "PublicationResult",
    "Publisher",
    "_PromotionState",
    "apply_delta_checked",
    "rollback_live_promotion",
    "write_atomic_bytes",
]
