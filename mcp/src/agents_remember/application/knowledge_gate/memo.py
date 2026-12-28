"""A bounded in-process memo of the gate's verdicts over exact trees (MIK-R09; L09 ruling, gap 4).

One contract-scoped memory-quality run evaluates the gate up to three times over the same candidate
(the count, then twice through the closeout validator), and closeout admission evaluates it again.
Each evaluation recomputes the worklist from its four sides, so a repeated one over identical
inputs reproduces the identical verdict. The memo keeps that verdict, keyed by everything the
evaluation reads:

* the exact captured code tree C and memory tree K_C (content-addressed Git tree IDs);
* the contract's identity: its path and the SHA-256 of its bytes, which carry the base pair;
* the recorded memory base and the memory commit that must contain it;
* the parent line's memory tip, the validator's comparison base;
* the SHA-256 of the leaf's task document (its maintenance scope and declared effects);
* the build that produced the verdict (``measuring_build_stamp``).

A changed input is a different key, so a stale verdict is never served; the gate still recomputes
for every new candidate (the always-recompute rule, carried from L11).

**Inputs outside the trees.** A reconsideration link (MIK-R14) reads the approval state of its
requirement endpoint from the owning task's ``requirements/manifest.json`` and hands the owner the
linked packet to resolve; the onboarding gate falls back to the coordination settings when the memory
worktree has none. None of these is in any tree. The evaluation records every such file it read,
with the SHA-256 of the bytes read or ``absent`` (:func:`agents_remember.kernel.recorded_reads.
recorded_reads`), and the verdict is kept with that read set. Before a kept verdict is reused, each
recorded file is hashed again: any difference -- a newly approved version, a manifest that appeared
or vanished, edited settings -- is a miss, and the gate recomputes. A file read twice with different
identities during one evaluation makes the verdict unkeepable.
Actual locator/root selections are checked first, before following a byte locator whose target
may have changed since the computation.

**Bounds.** The memo keeps up to :data:`CAPACITY` verdicts and :data:`MEMO_BYTES` bytes of
keys, verdicts and their read witnesses. It evicts the least recently used entry first. A kept
verdict is reused at any age while every read behind it re-observes identical.

**What is never kept.** A verdict that carries an unreadable input or a run that failed (any
``incomplete`` finding, an unreadable validator input, or a worklist that is not ``complete``) is
never memoised: the next evaluation reads again. A refused verdict over complete inputs is a
deterministic answer and is kept like a pass.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

from agents_remember.application.knowledge_worklist.leaf import CandidateTrees
from agents_remember.application.runtime.startup import measuring_build_stamp
from agents_remember.errors import VerificationError
from agents_remember.kernel.recorded_reads import (
    ABSENT,
    changed_observations,
    has_failed_observation,
    record_read,
    replay_reads,
)
from agents_remember.memory.knowledge.read_anchor_memo import BoundedMemo
from agents_remember.memory_quality.verification.manifest import toolchain_manifest_digest
from agents_remember.tasks.leaf_decisions import LeafDocumentUnresolved, strict_leaf_doc
from agents_remember.worktrees.worktree_contract import WorktreeContract

if TYPE_CHECKING:
    from agents_remember.application.knowledge_gate.gate import GateResult

__all__ = ["CAPACITY", "GATE_MEMO", "GateMemoKey", "memo_key", "remember"]

CAPACITY: Final = 16
MEMO_BYTES: Final = 8 * 1024 * 1024


@dataclass(frozen=True)
class GateMemoKey:
    """Everything one gate evaluation reads, as exact identities."""

    code_tree: str
    memory_tree: str
    contract: str
    parent_memory_tip: str | None
    leaf_memory_head: str | None
    task_document: str
    build: str
    memory_base_commit: str
    memory_candidate_commit: str | None
    require_reviewer_replay: bool = True
    manifest_digest: str = ""


@dataclass(frozen=True)
class _Kept:
    """One kept verdict and the requirement files it read, as read."""

    result: GateResult
    reads: tuple[tuple[str, str], ...]

    def still_read_the_same(self) -> bool:
        return not changed_observations(dict(self.reads))


GATE_MEMO: Final = BoundedMemo[GateMemoKey, _Kept].by_retained_bytes(
    MEMO_BYTES, max_entries=CAPACITY
)
"""The kept verdicts."""


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _read_bytes(path: Path) -> bytes:
    try:
        data = path.read_bytes()
    except OSError as error:
        record_read(
            path,
            ABSENT
            if isinstance(error, FileNotFoundError)
            else f"unreadable ({type(error).__name__})",
        )
        raise
    record_read(path, _digest(data))
    return data


def memo_key(
    contract: WorktreeContract,
    candidate: CandidateTrees,
    parent_memory_tip: str | None,
    leaf_memory_head: str | None = None,
    *,
    require_reviewer_replay: bool = True,
) -> GateMemoKey | None:
    """The key of one evaluation, or ``None`` when an input cannot be identified (no memo then).

    The validator reads the parent tip and the leaf's HEAD. The worklist establishes ancestry
    against the judged pair's memory commit or that same HEAD when it computes a fresh verdict.
    """

    try:
        contract_bytes = _read_bytes(contract.contract_path)
        found = strict_leaf_doc(contract.task_root, contract.leaf_id or contract.task_name)
        document = b"" if found is None else _read_bytes(found[0])
        build = json.dumps(measuring_build_stamp(), sort_keys=True, separators=(",", ":"))
        manifest_digest = toolchain_manifest_digest()
    except (OSError, LeafDocumentUnresolved, VerificationError, RuntimeError, ValueError):
        return None
    return GateMemoKey(
        code_tree=candidate.code,
        memory_tree=candidate.memory,
        contract=f"{contract.contract_path.as_posix()}@{_digest(contract_bytes)}",
        parent_memory_tip=parent_memory_tip,
        leaf_memory_head=leaf_memory_head,
        task_document=_digest(document),
        build=build,
        memory_base_commit=contract.memory_base_commit,
        memory_candidate_commit=candidate.memory_commit or leaf_memory_head,
        require_reviewer_replay=require_reviewer_replay,
        manifest_digest=manifest_digest,
    )


def remembered(key: GateMemoKey) -> GateResult | None:
    """The verdict kept for ``key`` while every file it read re-observes identical."""

    held = GATE_MEMO.get(key)
    if held is None:
        return None
    kept = held[0]
    if not kept.still_read_the_same():
        return None  # an approval-state file changed since: recompute
    replay_reads(dict(kept.reads))
    return kept.result


def remember(key: GateMemoKey, result: GateResult, reads: dict[str, str]) -> None:
    """Keep a verdict over complete inputs (:attr:`GateResult.memoisable`) with its read set."""

    if result.memoisable and not has_failed_observation(reads):
        GATE_MEMO.put(key, _Kept(result, tuple(sorted(reads.items()))))
