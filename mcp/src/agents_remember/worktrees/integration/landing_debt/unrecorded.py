"""Final-vs-standing master unrecorded-landing enforcement policy (L93-R4)."""

from __future__ import annotations

import subprocess
from pathlib import Path

from agents_remember.kernel.git_command import (
    GIT_METADATA_TIMEOUT_SECONDS,
    GitRunnerOptions,
    run_git,
)
from agents_remember.tasks import read_task_doc
from agents_remember.worktrees.integration.landing_debt.sidecar import (
    is_partial_landing_acknowledged,
)
from agents_remember.worktrees.modules.git import branch_commit, is_ancestor
from agents_remember.worktrees.modules.models import WorktreeCommandResult
from agents_remember.worktrees.modules.state_refusals import RefusalNext, state_refusal_result
from agents_remember.worktrees.sync_transaction_state import (
    SyncJournalReadError,
    SyncOperationRecord,
    SyncOperationStore,
)
from agents_remember.worktrees.worktree_contract import (
    ContractError,
    WorktreeContract,
    load_contract,
)

UNRECORDED_LANDING_CODE = "landing-unrecorded"
_ACTIVE_SYNC_PHASES = frozenset(
    {
        "running-code",
        "code-resolution-required",
        "running-memory",
        "memory-resolution-required",
        "finalizing",
        "cancelling",
    }
)


def _resolve_series(contract: WorktreeContract) -> WorktreeContract | None:
    if contract.kind == "series":
        return contract
    if contract.parent_contract_path is None or not contract.parent_contract_path.is_file():
        return None
    try:
        loaded = load_contract(contract.parent_contract_path)
    except (ContractError, OSError, ValueError):
        return None
    return loaded if loaded.kind == "series" else None


def _has_active_sync(contract: WorktreeContract) -> bool:
    try:
        record = SyncOperationStore(contract.worktree_group).read()
    except (SyncJournalReadError, OSError, ValueError):
        return True
    return isinstance(record, SyncOperationRecord) and record.phase in _ACTIVE_SYNC_PHASES


def _upstream_ref(repository: Path, source_branch: str) -> str | None:
    """Resolve ``origin/<default>`` (via ``origin/HEAD``, else ``origin/<source_branch>``)."""

    sym = run_git(
        repository,
        ["symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"],
        GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
    )
    candidates: list[str] = []
    if sym.returncode == 0 and sym.stdout.strip().startswith("refs/remotes/origin/"):
        candidates.append(sym.stdout.strip())
    if source_branch:
        candidates.append(f"refs/remotes/origin/{source_branch}")
    for ref in candidates:
        check = run_git(
            repository,
            ["rev-parse", "--verify", "--quiet", ref],
            GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
        )
        if check.returncode == 0 and check.stdout.strip():
            return ref
    return None


def _branch_tip(repository: Path, branch: str) -> str | None:
    if not branch:
        return None
    try:
        return branch_commit(repository, branch)
    except (RuntimeError, subprocess.SubprocessError, OSError):
        return None


def _sync_log_refs(entry: dict[str, str]) -> tuple[str, str]:
    if entry.get("syncSource") == "repository-default":
        return (
            entry.get("codeSourceCommit", ""),
            entry.get("memorySourceCommit", "") or entry.get("memoryBaseTo", ""),
        )
    return entry.get("codeBaseTo", ""), entry.get("memoryBaseTo", "")


def _entry_covers_pair(
    series: WorktreeContract,
    entry: dict[str, str],
    *,
    code_tip: str,
    memory_tip: str,
) -> bool:
    c_ref, m_ref = _sync_log_refs(entry)
    if not c_ref or not is_ancestor(series.code_repo_path, code_tip, c_ref):
        return False
    if series.memory_mode == "external" and series.memory_repo_path is not None:
        return bool(m_ref) and is_ancestor(series.memory_repo_path, memory_tip, m_ref)
    return True


def _covered_by_sync_log(
    series: WorktreeContract,
    *,
    code_tip: str,
    memory_tip: str,
) -> bool:
    """Whether a recorded sync already absorbed ``(code_tip, memory_tip)`` from the official line."""

    return any(
        _entry_covers_pair(series, entry, code_tip=code_tip, memory_tip=memory_tip)
        for entry in reversed(series.sync_log)
    )


def is_master_final_completed(series: WorktreeContract) -> bool:
    """Whether all canonical non-abandoned leaves in the master's ``task.json`` are Completed."""

    task_json = series.task_root / "task.json"
    if not task_json.is_file():
        return False
    try:
        doc = read_task_doc(task_json)
    except (OSError, ValueError):
        return False
    if doc.status == "Completed":
        return True
    active = [row for row in doc.subTasks if row.status != "abandoned"]
    return bool(active) and all(row.status == "Completed" for row in active)


def _work_tips_ahead(series: WorktreeContract, *, external: bool) -> tuple[str, str] | None:
    code_tip = _branch_tip(series.code_repo_path, series.code_work_branch)
    if not code_tip or code_tip == series.code_base_commit:
        return None
    if not external:
        return code_tip, ""
    assert series.memory_repo_path is not None
    memory_tip = _branch_tip(series.memory_repo_path, series.memory_work_branch)
    if not memory_tip or memory_tip == series.memory_base_commit:
        return None
    return code_tip, memory_tip


def _upstream_pair_ahead(
    series: WorktreeContract,
) -> tuple[str, str, str, str] | None:
    """Return ``(code_tip, memory_tip, code_upstream, memory_upstream)`` when both legs landed."""

    external = series.memory_mode == "external" and series.memory_repo_path is not None
    tips = _work_tips_ahead(series, external=external)
    if tips is None:
        return None
    code_tip, memory_tip = tips
    code_upstream = _upstream_ref(series.code_repo_path, series.code_source_branch)
    if code_upstream is None or not is_ancestor(series.code_repo_path, code_tip, code_upstream):
        return None
    memory_upstream = ""
    if external:
        assert series.memory_repo_path is not None
        memory_upstream = _upstream_ref(series.memory_repo_path, series.memory_source_branch) or ""
        if not memory_upstream or not is_ancestor(
            series.memory_repo_path, memory_tip, memory_upstream
        ):
            return None
    if _covered_by_sync_log(series, code_tip=code_tip, memory_tip=memory_tip):
        return None
    return code_tip, memory_tip, code_upstream, memory_upstream


def _sync_resumed_or_active(
    contract: WorktreeContract, series: WorktreeContract, resolution_action: str | None
) -> bool:
    if resolution_action in {"continue", "cancel"}:
        return True
    return _has_active_sync(contract) or (
        series.contract_path != contract.contract_path and _has_active_sync(series)
    )


def _final_master_refusal(
    contract: WorktreeContract,
    series: WorktreeContract,
    *,
    operation: str,
    pair: tuple[str, str, str, str],
) -> WorktreeCommandResult:
    code_tip, memory_tip, code_upstream, memory_upstream = pair
    memory_note = (
        f" and memory {series.memory_work_branch!r} ({memory_tip[:12]}) is already an ancestor "
        f"of {memory_upstream}"
        if memory_tip
        else ""
    )
    return state_refusal_result(
        contract,
        state=UNRECORDED_LANDING_CODE,
        code=UNRECORDED_LANDING_CODE,
        error=(
            f"{operation} refused: completed master {series.task_id!r} already landed on "
            f"{code_upstream} (code {series.code_work_branch!r} at {code_tip[:12]}{memory_note}), "
            "but its landing is not recorded (integration_status is not 'completed'). Record the "
            "final landing with worktree_record_landing before syncing, starting, or integrating "
            "further work."
        ),
        next=RefusalNext(
            tool="worktree_record_landing",
            args={"contract_path": series.contract_path.as_posix(), "dry_run": True},
            summary=(
                "Record the completed master's merged landing with worktree_record_landing "
                "before proceeding."
            ),
        ),
    )


def _standing_master_refusal(
    contract: WorktreeContract,
    series: WorktreeContract,
    *,
    operation: str,
    pair: tuple[str, str, str, str],
) -> WorktreeCommandResult | None:
    code_tip, memory_tip, code_upstream, _memory_upstream = pair
    if operation == "worktree_sync" or is_partial_landing_acknowledged(
        series, code_tip=code_tip, memory_tip=memory_tip
    ):
        return None
    return state_refusal_result(
        contract,
        state=UNRECORDED_LANDING_CODE,
        code=UNRECORDED_LANDING_CODE,
        error=(
            f"{operation} refused: standing master {series.task_id!r} has a published partial "
            f"increment already on {code_upstream} ({code_tip[:12]}) that is neither synced nor "
            "acknowledged. Sync the standing master with worktree_sync to advance its base, or "
            "acknowledge the partial increment with worktree_record_landing(checkpoint=True) "
            "(without marking the ongoing master completed), then retry."
        ),
        next=RefusalNext(
            tool="worktree_sync",
            args={"contract_path": series.contract_path.as_posix(), "dry_run": True},
            summary=(
                "Sync the standing master onto its upstream line (or call "
                "worktree_record_landing with checkpoint=True) to acknowledge the partial release."
            ),
        ),
    )


def unrecorded_landing_refusal(
    contract: WorktreeContract,
    *,
    operation: str,
    resolution_action: str | None = None,
) -> WorktreeCommandResult | None:
    """Enforce final-vs-standing unrecorded-landing policy before mutating or starting work (L93-R4)."""

    series = _resolve_series(contract)
    if (
        series is None
        or series.integration_status == "completed"
        or series.cleanup in {"completed", "abandoned", "reopened"}
    ):
        return None
    if operation == "worktree_sync" and _sync_resumed_or_active(
        contract, series, resolution_action
    ):
        return None
    pair = _upstream_pair_ahead(series)
    if pair is None:
        return None
    if is_master_final_completed(series):
        return _final_master_refusal(contract, series, operation=operation, pair=pair)
    return _standing_master_refusal(contract, series, operation=operation, pair=pair)
