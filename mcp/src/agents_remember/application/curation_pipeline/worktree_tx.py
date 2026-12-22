"""Isolated candidate memory transaction, Git tree helpers, and scratch context manager.

Captures live ``memory_root`` (including uncommitted edits and untracked files) into an
exact Git tree ``<pre_tree>`` via a temporary ``GIT_INDEX_FILE``, materializes a detached
scratch worktree from ``<pre_tree>`` under a short common-dir lock (with startup dead-PID
pruning and guaranteed ``finally:`` teardown), validates exact bytes and confinement in
isolation, and promotes frozen Git tree deltas through :class:`Publisher`.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import uuid
from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

from agents_remember.application.file_briefs.triggers import (
    after_memory_files_written,
    index_before_write,
)
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.kernel.git_command import run_git
from agents_remember.memory_quality.converted_cards import card_sidecar_path
from agents_remember.models.curation_pipeline import WriteManifest
from agents_remember.models.knowledge_files.documents import owner_history_attempt
from agents_remember.worktrees.modules.git import (
    repository_identity,
    require_git,
    worktree_candidate_tree,
)
from agents_remember.worktrees.worktree_contract import WorktreeContract

from .config import HarnessAbort, PipelineConfig, StopReason
from .lease import (
    TerminationRequested,
    acquire_curation_writer_lease,
    defer_sigterm_during_commit,
    sigterm_received,
)
from .publisher import (
    PublicationResult,
    Publisher,
    _PromotionState,
    apply_delta_checked,
    rollback_live_promotion,
    write_atomic_bytes,
)
from .stage1.renderer import card_to_trace_subject

if TYPE_CHECKING:
    from agents_remember.application.knowledge_writer.reconsideration import OpenQuestions

    from .ar_bridge import InProcessARBridge
    from .batching import BatchModelClient
    from .repair.scoped_repair import ScopedWorkPlan

_SCRATCH_PREFIX = "tx-"
_COMMON_DIR_LOCK_RESOURCE = "curation transaction worktree"
_GIT_CAT_TIMEOUT_SECONDS = 30.0


@dataclass(frozen=True, slots=True)
class TransactionConfig:
    """Parameters binding one isolated candidate transaction to a live memory worktree."""

    live_memory_root: Path
    code_root: Path
    coordination_root: Path
    contract: WorktreeContract | None = None
    scratch_parent: Path | None = None
    lease_already_held: bool = False


@dataclass(frozen=True, slots=True)
class TreeDelta:
    """Exact Git tree diff between ``pre_tree`` and ``candidate_tree``."""

    pre_tree: str
    candidate_tree: str
    written: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return self.pre_tree == self.candidate_tree

    @property
    def changed_paths(self) -> tuple[str, ...]:
        return tuple(sorted((*self.written, *self.removed)))

    def to_write_manifest(self) -> WriteManifest:
        return WriteManifest(written=self.written, removed=self.removed)


@dataclass(frozen=True, slots=True)
class ScratchCoherenceBinding:
    """Exact code/memory trees, candidates digest, and cited evidence hashes from scratch."""

    prepared_binding_digest: str
    code_tree: str
    scratch_memory_tree: str
    candidates_digest: str
    evidence_digests: tuple[tuple[str, str], ...] = ()


@dataclass(slots=True)
class AuthorizedEffects:
    """Actual authorized writer effects recorded during a Round-1 curation transaction."""

    paths: set[str] = field(default_factory=set)
    history_subjects: set[str] = field(default_factory=set)
    invariant_ids: set[str] = field(default_factory=set)


def _common_dir_lock_path(coordination_root: Path, live_memory_root: Path) -> Path:
    common_dir = repository_identity(live_memory_root) or live_memory_root.resolve()
    digest = hashlib.sha256(common_dir.as_posix().encode("utf-8")).hexdigest()[:16]
    return coordination_root.resolve() / "locks" / f"curation-tx-common-{digest}.lock"


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _parse_scratch_pid(name: str) -> int | None:
    if not name.startswith(_SCRATCH_PREFIX):
        return None
    parts = name.split("-")
    return int(parts[1]) if len(parts) >= 3 and parts[1].isdigit() else None


def prune_dead_pid_scratches(
    scratch_parent: Path,
    *,
    live_memory_root: Path | None = None,
    coordination_root: Path | None = None,
) -> int:
    """Remove leftover ``tx-<pid>-*`` scratch trees whose owning PID is no longer alive."""
    if not scratch_parent.is_dir():
        return 0
    pruned = 0
    for entry in sorted(scratch_parent.iterdir()):
        if not entry.is_dir():
            continue
        pid = _parse_scratch_pid(entry.name)
        if pid is None or _pid_is_alive(pid):
            continue
        shutil.rmtree(entry, ignore_errors=True)
        pruned += 1
    if pruned and live_memory_root is not None and coordination_root is not None:
        lock_path = _common_dir_lock_path(coordination_root, live_memory_root)
        with exclusive_file_lock(lock_path, _COMMON_DIR_LOCK_RESOURCE):
            run_git(live_memory_root, ["worktree", "prune"])
    return pruned


def capture_memory_tree(memory_root: Path) -> str:
    """Capture ``memory_root`` (dirty + untracked) into a Git tree SHA without touching index."""
    if not memory_root.is_dir() or not (memory_root / ".git").exists():
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"cannot open MemoryTransaction for non-Git memory root {memory_root}",
        )
    try:
        with TemporaryDirectory(prefix="ar-tx-index-") as tmp:
            return worktree_candidate_tree(memory_root, Path(tmp) / "index")
    except Exception as error:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"failed to capture Git tree for {memory_root}: {error}",
        ) from error


def diff_tree_delta(repo: Path, pre_tree: str, candidate_tree: str) -> TreeDelta:
    """Compute exact file-level added/modified/deleted delta between two Git trees."""
    if pre_tree == candidate_tree:
        return TreeDelta(pre_tree=pre_tree, candidate_tree=candidate_tree)
    proc = run_git(repo, ["diff-tree", "-r", "-z", "--no-renames", pre_tree, candidate_tree])
    if proc.returncode != 0:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"git diff-tree failed between {pre_tree} and {candidate_tree}: {proc.stderr.strip()}",
        )
    tokens = proc.stdout.split("\0")
    written: list[str] = []
    removed: list[str] = []
    for idx in range(0, len(tokens) - 1, 2):
        header, rel = tokens[idx], tokens[idx + 1]
        if not header or not rel:
            continue
        (removed if header.rsplit(" ", 1)[-1][:1] == "D" else written).append(rel)
    return TreeDelta(
        pre_tree=pre_tree,
        candidate_tree=candidate_tree,
        written=tuple(sorted(set(written))),
        removed=tuple(sorted(set(removed))),
    )


def _read_tree_blob(repo: Path, tree_sha: str, rel_path: str) -> bytes | None:
    proc = subprocess.run(
        ["git", "-C", str(repo), "cat-file", "-p", f"{tree_sha}:{rel_path}"],
        capture_output=True,
        check=False,
        timeout=_GIT_CAT_TIMEOUT_SECONDS,
    )
    return proc.stdout if proc.returncode == 0 else None


def _load_json_dict(raw: bytes | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        loaded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _group_json_rows(
    doc: Mapping[str, Any], sections: tuple[str, ...], id_key: str
) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for section in sections:
        raw = doc.get(section)
        if not isinstance(raw, list):
            continue
        for row in raw:
            if isinstance(row, Mapping) and (ident := str(row.get(id_key) or "").strip()):
                grouped.setdefault(ident, []).append(json.dumps(row, sort_keys=True))
    return {k: sorted(v) for k, v in grouped.items()}


def _is_confined_inv_only_sidecar_edit(
    pre_doc: Mapping[str, Any], post_doc: Mapping[str, Any], allowed_record_ids: frozenset[str]
) -> bool:
    if not pre_doc or not post_doc:
        return False
    if {k: v for k, v in pre_doc.items() if k not in ("realizes", "proves")} != {
        k: v for k, v in post_doc.items() if k not in ("realizes", "proves")
    }:
        return False
    changed_any = False
    for section in ("realizes", "proves"):
        pre_map = _group_json_rows(pre_doc, (section,), "invariant")
        post_map = _group_json_rows(post_doc, (section,), "invariant")
        for inv_id in set(pre_map) | set(post_map):
            if pre_map.get(inv_id) != post_map.get(inv_id):
                if inv_id not in allowed_record_ids:
                    return False
                changed_any = True
    return changed_any


@dataclass(frozen=True, slots=True)
class _SharedJsonBounds:
    allowed_history: set[str]
    allowed_invariants: frozenset[str]
    leaf_id: str
    note_sidecars: Mapping[str, tuple[frozenset[str], bool]] = field(default_factory=dict)


def _strip_note(val: Any) -> Any:
    return {k: v for k, v in val.items() if k != "note"} if isinstance(val, Mapping) else val


def check_sidecar_note_confinement(
    rel: str,
    pre_doc: Mapping[str, Any],
    post_doc: Mapping[str, Any],
    allowed_refs: frozenset[str],
    *,
    allow_broad_edit: bool,
) -> list[str]:
    raw_pre, raw_post = pre_doc.get("references"), post_doc.get("references")
    pre_r: Mapping[str, Any] = raw_pre if isinstance(raw_pre, Mapping) else {}
    post_r: Mapping[str, Any] = raw_post if isinstance(raw_post, Mapping) else {}
    if allow_broad_edit:
        bad: list[str] = []
        for k, pv in sorted(pre_r.items()):
            if k not in post_r:
                bad.append(f"{rel}::references[{k}].removed")
            elif k not in allowed_refs and pv != post_r[k]:
                bad.append(f"{rel}::references[{k}]")
            elif k in allowed_refs and _strip_note(pv) != _strip_note(post_r[k]):
                bad.append(f"{rel}::references[{k}].non-note")
        return bad
    skip = {"references", "realizes", "proves"}
    bad = (
        [f"{rel}::sidecar-metadata"]
        if {k: v for k, v in pre_doc.items() if k not in skip}
        != {k: v for k, v in post_doc.items() if k not in skip}
        else []
    )
    for k in sorted(set(pre_r) | set(post_r)):
        pv, qv = pre_r.get(k), post_r.get(k)
        if k not in allowed_refs and pv != qv:
            bad.append(f"{rel}::references[{k}]")
        elif k in allowed_refs and _strip_note(pv) != _strip_note(qv):
            bad.append(f"{rel}::references[{k}].non-note")
    return bad


def _check_shared_json_rows(
    scratch_memory: Path, delta: TreeDelta, bounds: _SharedJsonBounds
) -> tuple[list[str], set[str]]:
    violations: list[str] = []
    exempt_inv_sidecars: set[str] = set()
    for rel in delta.changed_paths:
        is_hist = (bounds.leaf_id and owner_history_attempt(rel, bounds.leaf_id) is not None) or (
            rel.startswith("knowledge/history/") and rel.endswith(".json")
        )
        is_sidecar = rel.startswith("onboarding/") and rel.endswith(".json")
        if not is_hist and not is_sidecar:
            continue
        pre_doc = _load_json_dict(_read_tree_blob(scratch_memory, delta.pre_tree, rel))
        cand_path = scratch_memory / rel
        post_doc = _load_json_dict(cand_path.read_bytes() if cand_path.is_file() else None)
        if is_hist:
            pre_r = _group_json_rows(pre_doc, ("rows", "history"), "subject")
            post_r = _group_json_rows(post_doc, ("rows", "history"), "subject")
            violations.extend(
                f"{rel}::subject:{subj}"
                for subj in sorted(set(pre_r) | set(post_r))
                if pre_r.get(subj) != post_r.get(subj) and subj not in bounds.allowed_history
            )
            continue
        for section in ("realizes", "proves"):
            pre_m = _group_json_rows(pre_doc, (section,), "invariant")
            post_m = _group_json_rows(post_doc, (section,), "invariant")
            violations.extend(
                f"{rel}::{section}:{inv_id}"
                for inv_id in sorted(set(pre_m) | set(post_m))
                if pre_m.get(inv_id) != post_m.get(inv_id)
                and inv_id not in bounds.allowed_invariants
            )
        if rel in bounds.note_sidecars:
            allowed_refs, allow_broad = bounds.note_sidecars[rel]
            violations.extend(
                check_sidecar_note_confinement(
                    rel, pre_doc, post_doc, allowed_refs, allow_broad_edit=allow_broad
                )
            )
        if _is_confined_inv_only_sidecar_edit(pre_doc, post_doc, bounds.allowed_invariants):
            exempt_inv_sidecars.add(rel)
    return violations, exempt_inv_sidecars


def _atomic_copy_file(src: Path, dst: Path) -> None:
    write_atomic_bytes(dst, src.read_bytes(), (src.stat().st_mode & 0o777) or 0o644)


class MemoryTransaction:
    """Isolated scratch worktree transaction with lease ownership, validation, and CAS promote."""

    def __init__(self, config: TransactionConfig) -> None:
        self._cfg = config
        self.live_memory_root = config.live_memory_root.resolve()
        self.code_root = config.code_root.resolve()
        self.coordination_root = config.coordination_root.resolve()
        self.live_contract: WorktreeContract | None = config.contract
        self.pre_tree: str = ""
        self.scratch_root: Path | None = None
        self.scratch_memory_root: Path | None = None
        self.scratch_contract: WorktreeContract | None = None
        self.staged_coherence_publish: dict[str, Any] | None = None
        self.staged_coherence_binding: ScratchCoherenceBinding | None = None
        self.staged_open_questions: dict[str, str] = {}
        self.open_questions_port: OpenQuestions | None = None
        self.authorized_effects = AuthorizedEffects()
        self.last_publication: PublicationResult | None = None
        self._owned_lease: Any = None
        self._promoted = False
        self._frozen_delta: TreeDelta | None = None

    def __enter__(self) -> MemoryTransaction:
        self._acquire_lease_if_needed()
        try:
            parent = (
                self._cfg.scratch_parent.resolve()
                if self._cfg.scratch_parent is not None
                else self.coordination_root / "temp" / "curation-tx"
            )
            prune_dead_pid_scratches(
                parent,
                live_memory_root=self.live_memory_root,
                coordination_root=self.coordination_root,
            )
            self.pre_tree = capture_memory_tree(self.live_memory_root)
            self._materialize_scratch(parent)
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        self.close()

    @property
    def active_memory_root(self) -> Path:
        if self.scratch_memory_root is None:
            raise RuntimeError("MemoryTransaction has not been entered")
        return self.scratch_memory_root

    @property
    def promoted(self) -> bool:
        return self._promoted

    def mark_promoted(self, value: bool) -> None:
        self._promoted = value

    def candidate_delta(self) -> TreeDelta:
        """Compute exact file-level delta of the isolated scratch tree against ``pre_tree``."""
        scratch = self.active_memory_root
        return diff_tree_delta(scratch, self.pre_tree, capture_memory_tree(scratch))

    def freeze_validated_delta(self) -> TreeDelta:
        """Pin the validated candidate Git tree once so promotion never recaptures mutable scratch."""
        if self._frozen_delta is None:
            self._frozen_delta = self.candidate_delta()
        return self._frozen_delta

    def bind_scratch_contract(self, live_contract: WorktreeContract) -> WorktreeContract:
        """Return a contract whose memory/group/enclosure roots stay strictly inside scratch."""
        self.live_contract = live_contract
        if self.scratch_contract is not None:
            return self.scratch_contract
        if self.scratch_root is None or self.scratch_memory_root is None:
            raise RuntimeError("MemoryTransaction has not been entered")
        scratch_group = self.scratch_root / "group"
        (scratch_group / "reports").mkdir(parents=True, exist_ok=True)
        scratch_enclosure = self.scratch_root / "enclosure"
        scratch_enclosure.mkdir(parents=True, exist_ok=True)
        self.scratch_contract = replace(
            live_contract,
            memory_worktree=self.scratch_memory_root,
            worktree_group=scratch_group,
            contract_path=scratch_enclosure / live_contract.contract_path.name,
        )
        return self.scratch_contract

    def record_authorized_effects(
        self,
        *,
        paths: Iterable[str] = (),
        history_subjects: Iterable[str] = (),
        invariant_ids: Iterable[str] = (),
    ) -> None:
        """Record actual authorized Round-1 writer paths, history subjects, and invariant IDs."""
        self.authorized_effects.paths.update(c for p in paths if (c := p.strip().lstrip("/")))
        self.authorized_effects.history_subjects.update(
            c for s in history_subjects if (c := s.strip())
        )
        self.authorized_effects.invariant_ids.update(c for i in invariant_ids if (c := i.strip()))

    def validate_authorized_effects(self, *, leaf_id: str = "") -> list[str]:
        delta = self.candidate_delta()
        if delta.is_empty:
            return []
        file_bad = [rel for rel in delta.changed_paths if rel not in self.authorized_effects.paths]
        b = _SharedJsonBounds(
            self.authorized_effects.history_subjects,
            frozenset(self.authorized_effects.invariant_ids),
            leaf_id,
        )
        json_bad, _ = _check_shared_json_rows(self.active_memory_root, delta, b)
        return [*file_bad, *json_bad]

    def validate_confinement(self, scope: ScopedWorkPlan, *, leaf_id: str = "") -> list[str]:
        """Validate file-level Git diff AND sub-file shared-JSON confinement on scratch bytes."""
        from .repair.scoped_repair import check_changed_paths_confinement  # noqa: PLC0415

        delta = self.candidate_delta()
        allowed_history = set(scope.allowed_record_ids) | set(scope.allowed_cards)
        allowed_history.update(card_to_trace_subject(c) for c in scope.allowed_cards)
        note_sidecars = {
            card_sidecar_path(c): (frozenset(str(n) for n in nums), c in scope.allowed_cards)
            for c, nums in scope.revise_notes.items()
        }
        bounds = _SharedJsonBounds(
            allowed_history, scope.allowed_record_ids, leaf_id, note_sidecars
        )
        json_bad, exempt = _check_shared_json_rows(self.active_memory_root, delta, bounds)
        file_bad = [
            rel
            for rel in check_changed_paths_confinement(delta.changed_paths, scope, leaf_id=leaf_id)
            if rel not in exempt
        ]
        return [*file_bad, *json_bad]

    def promote_delta(self) -> TreeDelta:
        """Promote the frozen delta under CAS and SIGTERM deferral with rollback on failure."""
        if sigterm_received():
            raise TerminationRequested("SIGTERM already received before promotion started.")
        if self._promoted:
            raise RuntimeError("MemoryTransaction was already promoted")
        delta = self.freeze_validated_delta()
        state = _PromotionState(delta=delta)
        with defer_sigterm_during_commit():
            try:
                apply_delta_checked(self, state)
                self._promoted = True
            except BaseException:
                rollback_live_promotion(self, state)
                self._promoted = False
                raise
        return delta

    def close(self) -> None:
        """Remove scratch worktree under short common-dir lock and release owned writer lease."""
        scratch_root, scratch_mem = self.scratch_root, self.scratch_memory_root
        self.scratch_root = self.scratch_memory_root = None
        try:
            if scratch_mem is not None and scratch_mem.exists():
                lock_path = _common_dir_lock_path(self.coordination_root, self.live_memory_root)
                with exclusive_file_lock(lock_path, _COMMON_DIR_LOCK_RESOURCE):
                    run_git(
                        self.live_memory_root, ["worktree", "remove", "--force", str(scratch_mem)]
                    )
                    shutil.rmtree(scratch_root or scratch_mem, ignore_errors=True)
                    run_git(self.live_memory_root, ["worktree", "prune"])
            elif scratch_root is not None and scratch_root.exists():
                shutil.rmtree(scratch_root, ignore_errors=True)
        finally:
            if self._owned_lease is not None:
                lease, self._owned_lease = self._owned_lease, None
                lease.close()

    def _acquire_lease_if_needed(self) -> None:
        if self._cfg.lease_already_held:
            return
        lease = acquire_curation_writer_lease(self.coordination_root, self.live_memory_root)
        if lease is None:
            raise HarnessAbort(
                StopReason.BACKEND_ERROR,
                f"leaf memory writer lease for {self.live_memory_root} is busy",
            )
        self._owned_lease = lease

    def _materialize_scratch(self, scratch_parent: Path) -> None:
        scratch_root = scratch_parent / f"{_SCRATCH_PREFIX}{os.getpid()}-{uuid.uuid4().hex[:8]}"
        if scratch_root.is_relative_to(self.live_memory_root) or scratch_root.is_relative_to(
            self.code_root
        ):
            raise HarnessAbort(
                StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"transaction scratch root {scratch_root} must stay outside code and memory roots",
            )
        scratch_root.mkdir(parents=True, exist_ok=False)
        self.scratch_root = scratch_root
        scratch_mem = scratch_root / "memory"
        lock_path = _common_dir_lock_path(self.coordination_root, self.live_memory_root)
        with exclusive_file_lock(lock_path, _COMMON_DIR_LOCK_RESOURCE):
            require_git(
                self.live_memory_root,
                ["worktree", "add", "--detach", "--no-checkout", str(scratch_mem), "HEAD"],
            )
        self.scratch_memory_root = scratch_mem
        require_git(scratch_mem, ["read-tree", "--reset", "-u", self.pre_tree])
        if self._cfg.contract is not None:
            self.bind_scratch_contract(self._cfg.contract)


@contextmanager
def enter_scratch_transaction(
    cfg: PipelineConfig,
    bridge: InProcessARBridge,
    client: BatchModelClient,
    *,
    expected_pre_tree: str = "",
) -> Generator[tuple[MemoryTransaction, PipelineConfig, InProcessARBridge]]:
    """Enforce Git root + leaf admission, open scratch transaction, and manage strip_roots/stats."""
    from .ar_bridge import InProcessARBridge as BridgeCls  # noqa: PLC0415

    if not cfg.memory_root.is_dir() or not (cfg.memory_root / ".git").exists():
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"cannot open MemoryTransaction for non-Git memory root {cfg.memory_root}",
        )
    bridge.require_leaf_writer_admission("curation_transaction")
    coord = cfg.ar.coordination_root or bridge.runtime.coordination_root
    tx_cfg = TransactionConfig(
        cfg.memory_root,
        cfg.code_root,
        coord,
        contract=bridge.contract,
        lease_already_held=cfg.writer_lease_held,
    )
    with MemoryTransaction(tx_cfg) as tx:
        if expected_pre_tree and tx.pre_tree != expected_pre_tree:
            raise HarnessAbort(
                StopReason.CHECKPOINT_DRIFT,
                f"live memory tree drifted before lock (expected={expected_pre_tree}, observed={tx.pre_tree})",
            )
        scratch_cfg = replace(cfg, memory_root=tx.active_memory_root)
        scratch_bridge = BridgeCls(scratch_cfg, transaction=tx, admission_verified=True)
        orig_roots = client.strip_roots
        extra = [str(tx.active_memory_root)] + ([str(tx.scratch_root)] if tx.scratch_root else [])
        client.strip_roots = tuple(dict.fromkeys((*orig_roots, *extra)))
        bridge.bind_active_transaction(tx)
        try:
            yield tx, scratch_cfg, scratch_bridge
        finally:
            bridge.bind_active_transaction(None)
            client.strip_roots = orig_roots
            bridge.stats.merge(scratch_bridge.stats)


__all__ = [
    "AuthorizedEffects",
    "MemoryTransaction",
    "PublicationResult",
    "Publisher",
    "ScratchCoherenceBinding",
    "TransactionConfig",
    "TreeDelta",
    "after_memory_files_written",
    "capture_memory_tree",
    "diff_tree_delta",
    "enter_scratch_transaction",
    "index_before_write",
    "prune_dead_pid_scratches",
]
