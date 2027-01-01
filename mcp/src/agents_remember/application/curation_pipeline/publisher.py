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
import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agents_remember.models.curation_pipeline import CoherencePublicationOutcome, WriteManifest

from .config import HarnessAbort, StopReason
from .lease import defer_sigterm_during_commit, shield_sigterm
from .publication_fs import (
    _ACTIVE_PRE_CHECK,
    _RENAME_EXCHANGE,
    _RENAME_NOREPLACE,
    AT_FDCWD,
    _ActivePreCheck,
    _delete_existing_checked,
    _exchange_existing_checked,
    _git_blob_sha,
    _install_new_checked,
    _matches_tree_entry,
    _prune_empty_parents,
    _read_git_blob,
    _read_regular_file_bytes,
    _read_tree_manifest,
    _renameat2,
    _restore_bytes_checked,
    _TreeEntry,
    _verify_live_matches_pre,
    write_atomic_bytes,
)
from .publication_gates import (
    FlushedOpenQuestions,
    OwnedQualityWrite,
    PartialExternalEffects,
    build_live_route_indexes,
    compensate_flushed_open_questions,
    mqc_passed,
    refresh_live_briefs,
    refresh_live_route_indexes,
    restore_owned_quality_pair_cas,
    run_live_gates,
    verify_pre_promote_coherence_binding,
)

if TYPE_CHECKING:
    from .worktree_tx import MemoryTransaction, TreeDelta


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
            "promotedModified": list(self.delta.modified),
            "promotedCreated": list(self.delta.created),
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
    """Tracks only paths, quality writes, and flushed questions mutated by this promotion."""

    delta: TreeDelta
    pre_manifest: dict[str, _TreeEntry] = field(default_factory=dict)
    cand_manifest: dict[str, _TreeEntry] = field(default_factory=dict)
    applied_written: list[str] = field(default_factory=list)
    applied_removed: list[str] = field(default_factory=list)
    applied_entries: dict[str, _TreeEntry] = field(default_factory=dict)
    quality_pair_writes: list[OwnedQualityWrite] = field(default_factory=list)
    flushed_questions: FlushedOpenQuestions | None = None
    route_indexes_refreshed: bool = False
    briefs_refreshed: bool = False


def _tx_module() -> Any:
    from . import worktree_tx  # noqa: PLC0415

    return worktree_tx


def _read_verified_candidate_bytes(
    tx: MemoryTransaction, rel: str, cand_entry: _TreeEntry
) -> bytes:
    """Read verified candidate bytes once (no scratch double-read), falling back to Git blob."""
    scratch_src = tx.active_memory_root / rel
    loaded = _read_regular_file_bytes(scratch_src)
    if loaded is not None:
        raw, _ = loaded
        if _git_blob_sha(raw) == cand_entry.blob_sha:
            return raw
    blob_bytes = _read_git_blob(tx.live_memory_root, cand_entry.blob_sha)
    if _git_blob_sha(blob_bytes) != cand_entry.blob_sha:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"pinned Git blob hash mismatch for {rel!r}",
        )
    return blob_bytes


def _require_regular_delta_modes(state: _PromotionState) -> None:
    for rel in state.delta.removed:
        pre = state.pre_manifest.get(rel)
        if pre is None or not pre.is_regular:
            mode = None if pre is None else pre.raw_mode
            raise HarnessAbort(
                StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"unsupported or missing pre_tree entry ({mode!r}) for delete {rel!r}",
            )
    for rel in state.delta.written:
        cand = state.cand_manifest.get(rel)
        if cand is None or not cand.is_regular:
            mode = None if cand is None else cand.raw_mode
            raise HarnessAbort(
                StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"unsupported or missing candidate entry ({mode!r}) for {rel!r}",
            )
        pre = state.pre_manifest.get(rel)
        if pre is not None and not pre.is_regular:
            raise HarnessAbort(
                StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"unsupported non-regular pre_tree mode {pre.raw_mode!r} for {rel!r}",
            )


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
    _require_regular_delta_modes(state)
    for rel in delta.removed:
        dst = live_mem / rel
        _delete_existing_checked(
            dst,
            rel,
            state.pre_manifest.get(rel),
            on_commit=lambda _rel=rel: state.applied_removed.append(_rel),
        )
        _prune_empty_parents(dst.parent, live_mem)
    for rel in delta.written:
        dst = live_mem / rel
        pre_entry = state.pre_manifest.get(rel)
        cand_entry = state.cand_manifest[rel]
        payload = _read_verified_candidate_bytes(tx, rel, cand_entry)

        def _on_commit(entry: _TreeEntry, _rel: str = rel) -> None:
            state.applied_entries[_rel] = entry
            state.applied_written.append(_rel)

        token = _ACTIVE_PRE_CHECK.set(_ActivePreCheck(dst, rel, pre_entry, _on_commit))
        try:
            _verify_live_matches_pre(dst, rel, pre_entry)
            wt._write_candidate_bytes(dst, payload, cand_entry.mode)
        except BaseException:
            if pre_entry is None and rel not in state.applied_entries:
                _prune_empty_parents(dst.parent, live_mem)
            raise
        finally:
            _ACTIVE_PRE_CHECK.reset(token)
    if (observed_after := wt.capture_memory_tree(live_mem)) != delta.candidate_tree:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            f"concurrent edit after copy (expected={delta.candidate_tree}, observed={observed_after})",
        )


def _restore_one_applied_written(live_mem: Path, rel: str, state: _PromotionState) -> None:
    dst = live_mem / rel
    owned = state.applied_entries.get(rel) or state.cand_manifest.get(rel)
    if owned is None or not _matches_tree_entry(dst, owned, raise_io_error=True):
        return
    if (pre := state.pre_manifest.get(rel)) is None:
        try:
            _delete_existing_checked(dst, rel, owned)
        except HarnessAbort as err:
            if err.stop_reason is not StopReason.CHECKPOINT_DRIFT:
                raise
            return
        _prune_empty_parents(dst.parent, live_mem)
    else:
        _restore_bytes_checked(dst, rel, owned, _read_git_blob(live_mem, pre.blob_sha), pre.mode)


def _restore_applied_paths(tx: MemoryTransaction, state: _PromotionState) -> list[str]:
    live_mem = tx.live_memory_root
    errors: list[str] = []
    for rel in reversed(state.applied_written):
        try:
            _restore_one_applied_written(live_mem, rel, state)
        except Exception as exc:
            errors.append(f"restore({rel}): {type(exc).__name__}: {exc}")
    for rel in reversed(state.applied_removed):
        dst, pre = live_mem / rel, state.pre_manifest.get(rel)
        if pre is None:
            continue
        try:
            try:
                os.lstat(dst)
                continue
            except FileNotFoundError:
                pass
            _restore_bytes_checked(dst, rel, None, _read_git_blob(live_mem, pre.blob_sha), pre.mode)
        except Exception as exc:
            errors.append(f"recreate({rel}): {type(exc).__name__}: {exc}")
    return errors


def rollback_live_promotion(tx: MemoryTransaction, state: _PromotionState) -> list[str]:
    """Restore only this transaction's applied paths and derived caches from Git ``pre_tree``."""
    errors: list[str] = []
    with shield_sigterm(raise_on_exit=False):
        wt = _tx_module()
        post_briefs = None
        if state.briefs_refreshed:
            with contextlib.suppress(Exception):
                post_briefs = wt.index_before_write(tx.live_memory_root, tx.coordination_root)
        if state.applied_written or state.applied_removed:
            errors.extend(_restore_applied_paths(tx, state))
        if state.route_indexes_refreshed:
            try:
                build_live_route_indexes(tx)
            except Exception as exc:
                errors.append(f"route_indexes_rollback: {type(exc).__name__}: {exc}")
        if state.briefs_refreshed and state.delta.changed_paths:
            try:
                wt.after_memory_files_written(
                    tx.live_memory_root,
                    tx.code_root,
                    tx.coordination_root,
                    state.delta.changed_paths,
                    before=post_briefs,
                )
            except Exception as exc:
                errors.append(f"briefs_rollback: {type(exc).__name__}: {exc}")
    return errors


def _run_isolated_rollback(
    tx: MemoryTransaction, state: _PromotionState, prior_binding: Any
) -> tuple[PartialExternalEffects | None, list[str]]:
    rollback_errors: list[str] = []
    partial: PartialExternalEffects | None = None
    with shield_sigterm(raise_on_exit=False):
        tx.staged_coherence_binding = prior_binding
        tx.last_publication = None
        try:
            try:
                rollback_errors.extend(rollback_live_promotion(tx, state))
            except Exception as rb_err:
                rollback_errors.append(f"live_rollback: {type(rb_err).__name__}: {rb_err}")
            try:
                rollback_errors.extend(restore_owned_quality_pair_cas(state.quality_pair_writes))
            except Exception as q_err:
                rollback_errors.append(f"quality_rollback: {type(q_err).__name__}: {q_err}")
            try:
                partial = compensate_flushed_open_questions(tx, state)
            except Exception as oq_err:
                rollback_errors.append(
                    f"open_questions_rollback: {type(oq_err).__name__}: {oq_err}"
                )
                if state.flushed_questions is not None:
                    partial = PartialExternalEffects(
                        state.flushed_questions.keys,
                        state.flushed_questions.external_written,
                        f"{type(oq_err).__name__}: {oq_err}",
                    )
                    tx.partial_external_effects = partial
        finally:
            tx.rollback_errors = tuple(rollback_errors)
            tx.mark_promoted(False)
    return partial, rollback_errors


def _annotate_rollback_failure(
    exc: BaseException,
    partial: PartialExternalEffects | None,
    rollback_errors: list[str],
) -> None:
    suffix_parts: list[str] = []
    if partial is not None:
        suffix_parts.append(
            f"uncompensated_open_questions={json.dumps(partial.to_summary(), sort_keys=True)}"
        )
    if rollback_errors:
        suffix_parts.append(f"rollback_errors={json.dumps(rollback_errors)}")
    if not suffix_parts:
        return
    joined = "; ".join(suffix_parts)
    if isinstance(exc, HarnessAbort):
        raise HarnessAbort(exc.stop_reason, f"{exc.detail}; {joined}") from exc
    with contextlib.suppress(AttributeError, TypeError):
        if partial is not None:
            exc.partial_external_effects = partial  # type: ignore[attr-defined]
        if rollback_errors:
            exc.rollback_errors = tuple(rollback_errors)  # type: ignore[attr-defined]
    exc.add_note(joined)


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
            verify_pre_promote_coherence_binding(
                tx, delta, require_semantic=publish_live_coherence is not None
            )
            pre_briefs = (
                wt.index_before_write(tx.live_memory_root, tx.coordination_root)
                if refresh_briefs
                else None
            )
            prior_binding = tx.staged_coherence_binding
            state = _PromotionState(delta=delta)
            try:
                apply_delta_checked(tx, state)
                tx.mark_promoted(True)
                route_refreshed = refresh_live_route_indexes(tx, state)
                briefs_manifest, briefs_problem, briefs_refreshed = refresh_live_briefs(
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
                live_mqc, q_keys, q_ext, coh_outcome, coh_payload = run_live_gates(
                    tx,
                    state,
                    live_memory_tree=live_tree,
                    run_live_mqc=run_live_mqc,
                    publish_live_coherence=publish_live_coherence,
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
            except BaseException as exc:
                partial, rollback_errors = _run_isolated_rollback(tx, state, prior_binding)
                _annotate_rollback_failure(exc, partial, rollback_errors)
                raise
        return result


_mqc_passed = mqc_passed


__all__ = [
    "AT_FDCWD",
    "_ACTIVE_PRE_CHECK",
    "_RENAME_EXCHANGE",
    "_RENAME_NOREPLACE",
    "PublicationResult",
    "Publisher",
    "_ActivePreCheck",
    "_PromotionState",
    "_TreeEntry",
    "_delete_existing_checked",
    "_exchange_existing_checked",
    "_git_blob_sha",
    "_install_new_checked",
    "_matches_tree_entry",
    "_read_regular_file_bytes",
    "_renameat2",
    "_restore_bytes_checked",
    "apply_delta_checked",
    "rollback_live_promotion",
    "write_atomic_bytes",
]
