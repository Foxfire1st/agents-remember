"""The contract reset that reopening a leaf and reopening a series share.

``worktrees/reopen.py`` (the ``task_reopen`` entry and the leaf half) and
``worktrees/reopen_series.py`` (the series half) both reset a contract to its restartable
tombstone, report the same facts about it, clear the same frozen landing record and refuse a
transition the same way. Those four definitions are here so that the two halves do not import each
other. Their text was moved from ``reopen.py`` unchanged when that module was split to stay under
the file-size rail.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import replace
from pathlib import Path

from agents_remember.kernel.primitives.observer_paths import LANDING_FINAL_BASENAME

from .modules.git import require_ancestor, require_readable_commit
from .worktree_contract import (
    ContractCells,
    WorktreeContract,
    amend_contract,
)

_FULL_OID_RE = re.compile(r"^[0-9a-f]{40,64}$")


class _ReopenTransitionRefusal(RuntimeError):
    """The locked reopen authority no longer matches its reviewed terminal leaf."""


def _contract_reopen_facts(contract: WorktreeContract) -> dict[str, object]:
    """Pure contract facts for reopen responses.

    This deliberately does not call ``status_payload``: that interactive projection reads
    landing state, Git freshness, and descendant source lineage. A cleaned leaf has
    no branches left for those probes to inspect, and the only actionable fact at this boundary
    is its stable task identity plus the explicit recovery call.
    """
    return {
        "task_id": contract.task_id,
        "task_name": contract.task_name,
        "code_repository_name": contract.repo_name,
        "workflow_kind": contract.workflow_kind,
        "memory_mode": contract.memory_mode,
        "kind": contract.kind,
        "leaf_id": contract.leaf_id,
        "enclosure_path": contract.contract_path.as_posix(),
        "contract_path": contract.contract_path.as_posix(),
        "parent_contract_path": (
            contract.parent_contract_path.as_posix() if contract.parent_contract_path else ""
        ),
        "worktree_group": contract.worktree_group.as_posix(),
        "human_review_status": contract.human_review_status,
        "approved_for_commit": contract.approved_for_commit,
        "closeout_status": contract.closeout_status,
        "integration_status": contract.integration_status,
        "cleanup": contract.cleanup,
        "lifecycle_id": contract.lifecycle_id,
    }


def _reopened_contract(contract: WorktreeContract) -> WorktreeContract:
    """The contract with every review/closeout/integration cell reset (task reopen)."""

    return amend_contract(
        replace(
            contract,
            approved_for_commit=False,
            commit_approval_note="",
            code_commit="",
            memory_content_commit="",
            integration_strategy="",
            integrated_code_commit="",
            integrated_memory_content_commit="",
            lifecycle_id="",
            memory_state="",
        ),
        # The vocabulary cells go through the typed record, which is what puts them in front
        # of Pyrefly: `dataclasses.replace` is `**changes: Any` in typeshed, so the `reopened`
        # marker below crossed the boundary unchecked for as long as it was spelled as a
        # `replace` keyword -- and it was one of the six values the packet then rejected.
        ContractCells(
            human_review_status="pending-review",
            closeout_status="not-started",
            integration_status="not-started",
            cleanup="reopened",
            stale_entries=(),
        ),
    )


def _series_recut_reopened_contract(
    contract: WorktreeContract,
    *,
    code_recut_tip: str | None = None,
    memory_recut_tip: str | None = None,
) -> WorktreeContract:
    """Reset a series contract and record admitted base advancement for re-cut legs only.

    Only a leg whose retired branch was re-cut onto an advanced source tip advances its base and
    appends a deterministic sync-log step (never reconstructed or retained legs). An unchanged leg
    keeps its base as ``*HeadTo`` so merge admission stays non-legacy without admitting extra
    commits above its base.
    """

    reset = _reopened_contract(contract)
    new_code_base = code_recut_tip if code_recut_tip is not None else contract.code_base_commit
    new_memory_base = (
        memory_recut_tip
        if (memory_recut_tip is not None and contract.memory_mode == "external")
        else contract.memory_base_commit
    )
    code_changed = new_code_base != contract.code_base_commit
    memory_changed = (
        contract.memory_mode == "external" and new_memory_base != contract.memory_base_commit
    )
    if not (code_changed or memory_changed):
        return reset
    entry = {
        "codeBaseFrom": contract.code_base_commit,
        "codeBaseTo": new_code_base,
        "memoryBaseFrom": contract.memory_base_commit,
        "memoryBaseTo": new_memory_base,
        "code": "reopen-recut" if code_changed else "unchanged",
        "memory": (
            "no-external-memory"
            if contract.memory_mode != "external"
            else ("reopen-recut" if memory_changed else "unchanged")
        ),
        "codeHeadTo": new_code_base,
        "memoryHeadTo": new_memory_base if contract.memory_mode == "external" else "",
    }
    return replace(
        reset,
        code_base_commit=new_code_base,
        memory_base_commit=new_memory_base,
        sync_log=(*contract.sync_log, entry),
    )


def _verify_recut_leg_ancestry(
    repo: Path | None,
    archived_oid: str,
    new_base_oid: str,
    *,
    label: str,
) -> bool:
    if repo is None or not archived_oid:
        return False
    require_readable_commit(
        repo,
        f"{new_base_oid}^{{commit}}",
        what=f"reopened series {label} base",
    )
    return require_ancestor(
        repo,
        archived_oid,
        new_base_oid,
        what=f"archived series {label} landing against reopened base",
    )


def _recut_reset_changes(
    completed_contract: WorktreeContract,
    current_contract: WorktreeContract,
    base_reset: WorktreeContract,
) -> tuple[bool, bool] | None:
    if completed_contract.kind != "series" or completed_contract.cleanup != "completed":
        return None
    if (
        len(current_contract.sync_log) != len(base_reset.sync_log) + 1
        or current_contract.sync_log[:-1] != base_reset.sync_log
    ):
        return None
    code_changed = current_contract.code_base_commit != base_reset.code_base_commit
    memory_changed = current_contract.memory_base_commit != base_reset.memory_base_commit
    valid_shape = (
        (code_changed or memory_changed)
        and (not memory_changed or base_reset.memory_mode == "external")
        and (not code_changed or bool(_FULL_OID_RE.fullmatch(current_contract.code_base_commit)))
        and (
            not memory_changed or bool(_FULL_OID_RE.fullmatch(current_contract.memory_base_commit))
        )
    )
    if not valid_shape:
        return None
    expected = _series_recut_reopened_contract(
        completed_contract,
        code_recut_tip=current_contract.code_base_commit if code_changed else None,
        memory_recut_tip=current_contract.memory_base_commit if memory_changed else None,
    )
    return (code_changed, memory_changed) if current_contract == expected else None


def _is_sanctioned_reopen_reset(
    completed_contract: WorktreeContract,
    current_contract: WorktreeContract,
) -> bool:
    """Verify that ``current_contract`` is the exact sanctioned reopen reset of ``completed_contract``.

    Leaves (and non-advancing series reopens) match ``_reopened_contract(completed_contract)`` with
    zero Git I/O. For series reopens whose re-cut legs advanced the recorded base pair, verify
    structural identity against :func:`_series_recut_reopened_contract` and immutable commit-DAG
    ancestry from the archived landing commit to the advanced base commit without reading live refs.
    """

    base_reset = _reopened_contract(completed_contract)
    if current_contract == base_reset:
        return True
    changes = _recut_reset_changes(completed_contract, current_contract, base_reset)
    if changes is None:
        return False
    code_changed, memory_changed = changes
    try:
        code_ok = not code_changed or _verify_recut_leg_ancestry(
            completed_contract.code_repo_path,
            completed_contract.code_commit or completed_contract.integrated_code_commit,
            current_contract.code_base_commit,
            label="code",
        )
        memory_ok = not memory_changed or _verify_recut_leg_ancestry(
            completed_contract.memory_repo_path,
            completed_contract.memory_content_commit
            or completed_contract.integrated_memory_content_commit,
            current_contract.memory_base_commit,
            label="memory",
        )
    except (RuntimeError, subprocess.SubprocessError, OSError):
        return False
    return code_ok and memory_ok


def _clear_frozen_landing(contract: WorktreeContract, *, dry_run: bool) -> str:
    """Delete the frozen landing-final.json so the reopened arc starts clean.

    The landing freeze persists a finished leaf's landing facts beside its
    contract and pulls it out of the landing sweep permanently. A reopen makes those facts a
    lie: the leaf re-enters the sweep, but until this file is gone its second finish cannot
    re-freeze (a stale-but-loadable file would keep the leaf out of the sweep and serve the
    first-finish facts forever). Removing it here is what lets the re-finished leaf freeze with
    fresh facts.
    """
    final_path = contract.contract_path.parent / LANDING_FINAL_BASENAME
    if not final_path.exists():
        return "absent"
    if dry_run:
        return "would-delete"
    final_path.unlink()
    return "deleted"
