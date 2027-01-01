"""Post-promote live gates, own-write quality-pair CAS rollback, and open-question flush safety.

Extracted from ``publisher.py`` and ``scratch_routes.py`` (0 regexes) so publication atomicity,
own-write-only quality report CAS restoration, and live task ``openQuestions`` flush/compensation
each live in one cohesive module well below the 650 LOC architectural rail.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agents_remember.application.file_briefs.folder import WriteReport as BriefWriteReport
from agents_remember.application.knowledge_writer.open_questions import OwnedOpenQuestionWrite
from agents_remember.application.knowledge_writer.reconsideration import OpenQuestions
from agents_remember.errors import CuratorCoherenceError
from agents_remember.kernel.coordination_context.models import StorageSettings
from agents_remember.kernel.route_index import build_route_indexes
from agents_remember.memory_quality.curator_checklist import (
    ATTESTATION_FILE_NAME,
    REPORT_FILE_NAME,
    ChecklistWriteReceipt,
    quality_pair_lock,
    record_checklist_writes,
    report_path_for,
)
from agents_remember.models.curation_pipeline import CoherencePublicationOutcome, WriteManifest
from agents_remember.models.knowledge_files.documents import ONBOARDING_ROOT
from agents_remember.worktrees.git_worktree_manager import contract_context
from agents_remember.worktrees.integration.closeout import curator_coherence_paths
from agents_remember.worktrees.worktree_contract import WorktreeContract

from .config import HarnessAbort, StopReason
from .lease import shield_sigterm
from .publication_fs import (
    _delete_existing_checked,
    _git_blob_sha,
    _restore_bytes_checked,
    _TreeEntry,
)

if TYPE_CHECKING:
    from .publisher import _PromotionState
    from .worktree_tx import MemoryTransaction, ScratchCoherenceBinding, TreeDelta


@dataclass(frozen=True, slots=True)
class _FileSnapshot:
    path: Path
    data: bytes | None
    mode: int


@dataclass(frozen=True, slots=True)
class OwnedQualityWrite:
    """Proven quality report or attestation file written by this run's live MQC pass."""

    path: Path
    prior_bytes: bytes | None
    prior_mode: int
    owned_entry: _TreeEntry


@dataclass(frozen=True, slots=True)
class OpenQuestionFlushResult:
    """Typed outcome of flushing staged ``openQuestions`` into the live task document."""

    keys: tuple[str, ...] = ()
    external_written: tuple[str, ...] = ()
    owned_changes: tuple[OwnedOpenQuestionWrite, ...] = ()
    tracks_ownership: bool = False
    written_digests: Mapping[str, tuple[str | None, str]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class FlushedOpenQuestions:
    """Recorded live task ``openQuestions`` flush attached to promotion state for rollback."""

    keys: tuple[str, ...]
    external_written: tuple[str, ...]
    owned_changes: tuple[OwnedOpenQuestionWrite, ...]
    tracks_ownership: bool = False


@dataclass(frozen=True, slots=True)
class PartialExternalEffects:
    """Durable receipt preserved if post-flush ``openQuestions`` compensation cannot complete."""

    questions_published: tuple[str, ...]
    external_written: tuple[str, ...]
    compensation_error: str

    def to_summary(self) -> dict[str, Any]:
        return {
            "questionsPublished": list(self.questions_published),
            "externalWritten": list(self.external_written),
            "compensationError": self.compensation_error,
        }


@dataclass
class StagingOpenQuestions:
    """Scratch-safe ``OpenQuestions`` port: dry-run validates live ``task_doc`` and buffers."""

    live_port: OpenQuestions
    staged: dict[str, str]
    staged_only: bool = True
    written_paths: tuple[str, ...] = ()

    def check(self, key: str, question: str) -> str | None:
        return self.live_port.check(key, question)

    def append(self, key: str, question: str) -> str | None:
        if err := self.live_port.check(key, question):
            return err
        self.staged[key] = question
        return None

    def append_many(self, raised: list[tuple[str, str]]) -> str | None:
        for key, question in raised:
            if err := self.live_port.check(key, question):
                return err
        for key, question in raised:
            self.staged[key] = question
        return None


def _tx_module() -> Any:
    from . import worktree_tx  # noqa: PLC0415

    return worktree_tx


def _read_regular_snapshot(path: Path) -> _FileSnapshot:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except FileNotFoundError:
        return _FileSnapshot(path, None, 0o644)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"quality artifact is not a regular file: {path}")
        handle = os.fdopen(fd, "rb")
        fd = -1
        with handle:
            data = handle.read()
        mode = 0o755 if (st.st_mode & 0o100) else 0o644
        return _FileSnapshot(path, data, mode)
    finally:
        if fd >= 0:
            os.close(fd)


def _quality_pair_paths(tx: MemoryTransaction) -> tuple[Path, ...]:
    if tx.live_contract is None:
        return ()
    report = report_path_for(tx.live_contract.worktree_group.resolve())
    return (report, report.with_name(ATTESTATION_FILE_NAME))


def capture_quality_pair_state(tx: MemoryTransaction) -> tuple[_FileSnapshot, ...]:
    """Snapshot the live quality report and attestation strictly (failing closed on I/O errors)."""
    return tuple(_read_regular_snapshot(p) for p in _quality_pair_paths(tx))


def owned_quality_writes_from_receipts(
    receipts: Sequence[ChecklistWriteReceipt],
) -> list[OwnedQualityWrite]:
    """Convert locked checklist write receipts into CAS-guarded rollback entries."""
    by_path: dict[Path, OwnedQualityWrite] = {}
    order: list[Path] = []
    for rec in receipts:
        resolved = rec.path.resolve()
        entry = _TreeEntry(rec.written_mode, _git_blob_sha(rec.written_bytes))
        if resolved in by_path:
            prev = by_path[resolved]
            by_path[resolved] = OwnedQualityWrite(
                resolved, prev.prior_bytes, prev.prior_mode, entry
            )
        else:
            order.append(resolved)
            by_path[resolved] = OwnedQualityWrite(resolved, rec.prior_bytes, rec.prior_mode, entry)
    return [by_path[p] for p in order]


def _restore_one_quality_write(own: OwnedQualityWrite) -> None:
    rel = own.path.name
    if own.prior_bytes is None:
        try:
            _delete_existing_checked(own.path, rel, own.owned_entry)
        except HarnessAbort as err:
            if err.stop_reason is not StopReason.CHECKPOINT_DRIFT:
                raise
    else:
        _restore_bytes_checked(own.path, rel, own.owned_entry, own.prior_bytes, own.prior_mode)


def restore_owned_quality_pair_cas(writes: Sequence[OwnedQualityWrite]) -> list[str]:
    """Restore ONLY proven own quality-pair writes via locked atomic CAS, preserving peers."""
    if not writes:
        return []
    errors: list[str] = []
    grouped: dict[Path, list[OwnedQualityWrite]] = {}
    for own in writes:
        lock_target = own.path.with_name(REPORT_FILE_NAME).resolve()
        grouped.setdefault(lock_target, []).append(own)
    for lock_target, batch in grouped.items():
        try:
            with quality_pair_lock(lock_target):
                for own in reversed(batch):
                    try:
                        _restore_one_quality_write(own)
                    except Exception as exc:
                        errors.append(f"{own.path.name}: {type(exc).__name__}: {exc}")
        except Exception as exc:
            errors.append(f"lock({lock_target.name}): {type(exc).__name__}: {exc}")
    return errors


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


def build_live_route_indexes(tx: MemoryTransaction, *, dry_run: bool = False) -> Any:
    repo_name, storage = _route_index_params(tx)
    return build_route_indexes(
        code_root=tx.code_root,
        onboarding_root=tx.live_memory_root / ONBOARDING_ROOT,
        repository=repo_name,
        storage=storage,
        dry_run=dry_run,
    )


def refresh_live_route_indexes(tx: MemoryTransaction, state: _PromotionState) -> tuple[str, ...]:
    if not (tx.live_memory_root / ONBOARDING_ROOT).is_dir() or not tx.code_root.is_dir():
        return ()
    touches_onboarding = any(
        rel.startswith(f"{ONBOARDING_ROOT}/") for rel in state.delta.changed_paths
    )
    if not touches_onboarding:
        preview = build_live_route_indexes(tx, dry_run=True)
        if not preview.stale_indexes and not preview.written_indexes:
            return ()
    state.route_indexes_refreshed = True
    res = build_live_route_indexes(tx, dry_run=False)
    return tuple(f"{ONBOARDING_ROOT}/{p}" for p in res.written_indexes)


def refresh_live_briefs(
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


def verify_pre_promote_coherence_binding(
    tx: MemoryTransaction, delta: TreeDelta, *, require_semantic: bool = True
) -> None:
    if tx.staged_coherence_binding is None:
        return
    if (
        require_semantic
        and tx.live_contract is not None
        and tx.staged_coherence_publish is not None
    ):
        b = tx.staged_coherence_binding
        if (
            b.task_intent_digest is None
            or b.task_topology_fingerprint is None
            or b.predecessor_authority_digest is None
        ):
            raise HarnessAbort(
                StopReason.CHECKPOINT_DRIFT,
                "coherence binding lacks verified semantic prepare identity before promotion",
            )
    from .coherence_binding import validate_scratch_coherence_binding  # noqa: PLC0415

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


def refresh_evidence_digests_for_written(
    contract: WorktreeContract | None,
    binding: ScratchCoherenceBinding,
    external_written: Sequence[str],
    *,
    written_digests: Mapping[str, tuple[str | None, str]] | None = None,
) -> ScratchCoherenceBinding:
    """Update cited ``evidence_digests`` strictly from task-lock-captured pre/post digests."""
    if contract is None or not external_written or not binding.evidence_digests:
        return binding
    written_resolved = {Path(p).resolve(strict=False) for p in external_written}
    digest_map = {
        Path(k).resolve(strict=False).as_posix(): v for k, v in (written_digests or {}).items()
    }
    refreshed: list[tuple[str, str]] = []
    changed = False
    for ref, sha in binding.evidence_digests:
        try:
            resolved = curator_coherence_paths.resolve_curator_evidence_ref(contract, ref).resolve(
                strict=False
            )
        except (CuratorCoherenceError, OSError):
            refreshed.append((ref, sha))
            continue
        if resolved in written_resolved:
            captured = digest_map.get(resolved.as_posix())
            if captured is None:
                raise HarnessAbort(
                    StopReason.CHECKPOINT_DRIFT,
                    f"missing task-lock post-write digest for cited evidence ({ref})",
                )
            pre_sha, post_sha = captured
            if pre_sha != sha:
                raise HarnessAbort(
                    StopReason.CHECKPOINT_DRIFT,
                    f"cited evidence drifted or lacked preimage before openQuestions flush ({ref})",
                )
            refreshed.append((ref, post_sha))
            changed = True
        else:
            refreshed.append((ref, sha))
    return replace(binding, evidence_digests=tuple(refreshed)) if changed else binding


def publish_staged_open_questions(
    staged: Mapping[str, str],
    *,
    live_port: OpenQuestions | None = None,
) -> OpenQuestionFlushResult:
    """Flush buffered scratch ``openQuestions`` into the live task document via ``task_doc``."""
    if not staged:
        return OpenQuestionFlushResult()
    if live_port is None:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            "cannot publish staged openQuestions: no live task_doc port bound",
        )
    if refusal := live_port.append_many(list(staged.items())):
        raise HarnessAbort(
            StopReason.GATE_FAILED,
            f"publish_transaction: post-promote openQuestions flush refused: {refusal}",
        )
    tracks = bool(getattr(live_port, "tracks_ownership", False))
    ext = tuple(dict.fromkeys(str(p) for p in getattr(live_port, "written_paths", ()) if p))
    owned = tuple(getattr(live_port, "last_owned_changes", ()) or ()) if tracks else ()
    raw_dig = getattr(live_port, "last_written_digests", None) if tracks else None
    digests = dict(raw_dig) if isinstance(raw_dig, Mapping) else {}
    return OpenQuestionFlushResult(
        keys=tuple(staged),
        external_written=ext,
        owned_changes=owned,
        tracks_ownership=tracks,
        written_digests=digests,
    )


def _snapshot_flushed_from_port(
    staged: Mapping[str, str], live_port: OpenQuestions | None
) -> FlushedOpenQuestions | None:
    if live_port is None:
        return None
    tracks = bool(getattr(live_port, "tracks_ownership", False))
    ext = tuple(dict.fromkeys(str(p) for p in getattr(live_port, "written_paths", ()) if p))
    owned = tuple(getattr(live_port, "last_owned_changes", ()) or ()) if tracks else ()
    if not ext and not owned:
        return None
    return FlushedOpenQuestions(
        keys=tuple(staged),
        external_written=ext,
        owned_changes=owned,
        tracks_ownership=tracks,
    )


def flush_staged_questions_for_coherence(
    tx: Any, *, state: _PromotionState | None = None
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Flush buffered scratch ``openQuestions`` under SIGTERM shield and bind locked digests."""
    if not tx.staged_open_questions:
        return (), ()
    with shield_sigterm():
        try:
            flush = publish_staged_open_questions(
                tx.staged_open_questions, live_port=tx.open_questions_port
            )
        except BaseException:
            if state is not None and (
                committed := _snapshot_flushed_from_port(
                    tx.staged_open_questions, tx.open_questions_port
                )
            ):
                state.flushed_questions = committed
            raise
        if state is not None:
            state.flushed_questions = FlushedOpenQuestions(
                keys=flush.keys,
                external_written=flush.external_written,
                owned_changes=flush.owned_changes,
                tracks_ownership=flush.tracks_ownership,
            )
    if tx.staged_coherence_binding is not None and flush.external_written:
        tx.staged_coherence_binding = refresh_evidence_digests_for_written(
            tx.live_contract or tx.scratch_contract,
            tx.staged_coherence_binding,
            flush.external_written,
            written_digests=flush.written_digests,
        )
    return flush.keys, flush.external_written


def _record_partial_effect(
    tx: MemoryTransaction, flushed: FlushedOpenQuestions, error: str
) -> PartialExternalEffects:
    receipt = PartialExternalEffects(flushed.keys, flushed.external_written, error)
    tx.partial_external_effects = receipt
    return receipt


def compensate_flushed_open_questions(
    tx: MemoryTransaction, state: _PromotionState
) -> PartialExternalEffects | None:
    """Compensate strictly owned ``openQuestions`` edits via ``task_doc``; else return receipt."""
    flushed = state.flushed_questions
    if flushed is None:
        return None
    if not flushed.owned_changes:
        if flushed.tracks_ownership or (not flushed.keys and not flushed.external_written):
            return None
        return _record_partial_effect(
            tx, flushed, "openQuestions port does not certify owned changes; compensation unproven"
        )
    port = tx.open_questions_port
    revert = getattr(port, "revert_owned", None) if port is not None else None
    if not callable(revert):
        return _record_partial_effect(
            tx, flushed, "openQuestions port does not support owned-change compensation"
        )
    try:
        err = revert(flushed.owned_changes)
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
    return None if err is None else _record_partial_effect(tx, flushed, str(err))


def mqc_passed(mqc: Mapping[str, Any]) -> bool:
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


def run_live_gates(
    tx: MemoryTransaction,
    state: _PromotionState,
    *,
    live_memory_tree: str,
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
    del live_memory_tree
    live_mqc: dict[str, Any] = {}
    if run_live_mqc is not None:
        with record_checklist_writes(shield=shield_sigterm) as receipts:
            try:
                live_mqc = run_live_mqc()
            finally:
                with shield_sigterm(raise_on_exit=False):
                    state.quality_pair_writes = owned_quality_writes_from_receipts(receipts)
    if live_mqc and not mqc_passed(live_mqc):
        raise HarnessAbort(
            StopReason.GATE_FAILED,
            f"publish_transaction: post-promote live MQC failed: blocking={live_mqc.get('blockingCount')}, "
            f"status={live_mqc.get('qualityChecklistStatus')}",
        )
    q_keys, q_ext = flush_staged_questions_for_coherence(tx, state=state)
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


__all__ = [
    "FlushedOpenQuestions",
    "OpenQuestionFlushResult",
    "OwnedQualityWrite",
    "PartialExternalEffects",
    "StagingOpenQuestions",
    "build_live_route_indexes",
    "capture_quality_pair_state",
    "compensate_flushed_open_questions",
    "flush_staged_questions_for_coherence",
    "mqc_passed",
    "owned_quality_writes_from_receipts",
    "publish_staged_open_questions",
    "refresh_evidence_digests_for_written",
    "refresh_live_briefs",
    "refresh_live_route_indexes",
    "restore_owned_quality_pair_cas",
    "run_live_gates",
    "verify_pre_promote_coherence_binding",
]
