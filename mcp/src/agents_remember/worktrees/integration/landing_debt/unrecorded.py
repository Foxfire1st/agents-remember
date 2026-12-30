"""Final-vs-standing master unrecorded-landing enforcement policy (L93-R4)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agents_remember.kernel.git_command import (
    GIT_METADATA_TIMEOUT_SECONDS,
    GitRunnerOptions,
    run_git,
)
from agents_remember.tasks import read_task_doc
from agents_remember.worktrees.integration.landing_debt.landing_policy import (
    CheckpointRecordObservation,
    CheckpointTransitionAction,
    TipContainmentSource,
    contract_kind_from_str,
    evaluate_checkpoint_record_transition,
    integration_state_from_str,
    master_can_record_final,
    select_partial_landing_tip,
)
from agents_remember.worktrees.integration.landing_debt.sidecar import (
    is_partial_landing_acknowledged,
)
from agents_remember.worktrees.modules.git import local_branch_ref, require_ancestor
from agents_remember.worktrees.modules.git_text import _transport_safe_git_diagnostic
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


def _resolve_optional_commit_ref(repository: Path, ref: str, *, what: str) -> str | None:
    """Resolve ``ref`` to its commit OID, returning ``None`` only when genuinely absent."""

    check = run_git(
        repository,
        ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"],
        GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
    )
    if check.returncode == 0 and check.stdout.strip():
        return check.stdout.strip()
    if check.returncode == 1 and not check.stderr.strip():
        present = run_git(
            repository,
            ["show-ref", "--verify", "--quiet", "--", ref],
            GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
        )
        if present.returncode == 1 and not present.stderr.strip():
            return None
        if present.returncode == 0:
            raise RuntimeError(f"{what} ({ref}) exists but does not resolve to a readable commit")
        detail = _transport_safe_git_diagnostic(present.stderr.strip())
        raise RuntimeError(
            f"{what} ({ref}) cannot be checked (git show-ref rc {present.returncode}"
            + (f": {detail}" if detail else "")
            + ")"
        )
    detail = _transport_safe_git_diagnostic(check.stderr.strip())
    raise RuntimeError(
        f"{what} ({ref}) cannot be read (git rev-parse rc {check.returncode}"
        + (f": {detail}" if detail else "")
        + ")"
    )


def _upstream_ref_candidates(repository: Path, source_branch: str) -> tuple[str, ...]:
    """Return ordered deduplicated remote-tracking refs covering source and repository default."""

    sym = run_git(
        repository,
        ["symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"],
        GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
    )
    if sym.returncode not in (0, 1) or sym.stderr.strip():
        detail = _transport_safe_git_diagnostic(sym.stderr.strip())
        raise RuntimeError(
            f"remote default-branch authority (refs/remotes/origin/HEAD) is unreadable in "
            f"{repository}" + (f": {detail}" if detail else "")
        )
    candidates: list[str] = []
    normalized = source_branch.strip().removeprefix("refs/heads/")
    if normalized:
        candidates.append(f"refs/remotes/origin/{normalized}")
    if sym.returncode == 0:
        default_ref = sym.stdout.strip()
        if (
            default_ref.startswith("refs/remotes/origin/")
            and len(default_ref) > len("refs/remotes/origin/")
            and default_ref not in candidates
        ):
            candidates.append(default_ref)
    return tuple(candidates)


def _matching_upstream_ref(repository: Path, tip: str, source_branch: str) -> str | None:
    """Return the first existing remote ref among source and default that contains ``tip``."""

    for ref in _upstream_ref_candidates(repository, source_branch):
        resolved = _resolve_optional_commit_ref(repository, ref, what=f"remote landing ref {ref!r}")
        if resolved is None:
            continue
        if require_ancestor(
            repository,
            tip,
            resolved,
            what=f"work branch tip ({tip}) against {ref}",
        ):
            return ref
    return None


def _branch_tip(repository: Path, branch: str) -> str | None:
    if not branch:
        return None
    return _resolve_optional_commit_ref(
        repository,
        local_branch_ref(branch),
        what=f"local branch {branch!r}",
    )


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
    if not c_ref or not require_ancestor(
        series.code_repo_path,
        code_tip,
        c_ref,
        what=f"code work tip ({code_tip}) against recorded sync position ({c_ref})",
    ):
        return False
    if series.memory_mode == "external" and series.memory_repo_path is not None:
        return bool(m_ref) and require_ancestor(
            series.memory_repo_path,
            memory_tip,
            m_ref,
            what=f"memory work tip ({memory_tip}) against recorded sync position ({m_ref})",
        )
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
    """Whether all canonical non-abandoned leaves in the master's ``task.json`` are Completed.

    A contradictory ``Completed`` master that still lists open (``planning``/``inProgress``)
    non-abandoned leaves returns ``False``.
    """

    task_json = series.task_root / "task.json"
    if not task_json.is_file():
        return False
    try:
        doc = read_task_doc(task_json)
    except (OSError, ValueError):
        return False
    if any(row.status not in {"Completed", "abandoned"} for row in doc.subTasks):
        return False
    if doc.status == "Completed":
        return True
    active = [row for row in doc.subTasks if row.status != "abandoned"]
    return bool(active) and all(row.status == "Completed" for row in active)


def can_record_final_master(series: WorktreeContract) -> bool:
    """Whether a series master has a readable task document and no open non-abandoned leaves.

    Preserves valid empty, all-abandoned, and standalone PR-landed masters where every leaf is
    ``Completed`` or ``abandoned``, while refusing open or contradictory masters.
    """

    task_json = series.task_root / "task.json"
    if not task_json.is_file():
        return master_can_record_final(task_doc_readable=False, has_open_subtasks=False)
    try:
        doc = read_task_doc(task_json)
    except (OSError, ValueError):
        return master_can_record_final(task_doc_readable=False, has_open_subtasks=False)
    has_open = any(row.status not in {"Completed", "abandoned"} for row in doc.subTasks)
    return master_can_record_final(task_doc_readable=True, has_open_subtasks=has_open)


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
    code_upstream = _matching_upstream_ref(
        series.code_repo_path, code_tip, series.code_source_branch
    )
    if code_upstream is None:
        return None
    memory_upstream = ""
    if external:
        assert series.memory_repo_path is not None
        memory_upstream = (
            _matching_upstream_ref(series.memory_repo_path, memory_tip, series.memory_source_branch)
            or ""
        )
        if not memory_upstream:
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


def contained_work_tip(repo: Path, branch: str, landed_commit: str) -> str:
    """Return the live work-branch tip ONLY when contained in ``landed_commit``."""

    raw_tip = _branch_tip(repo, branch)
    if raw_tip is None:
        return landed_commit
    source = select_partial_landing_tip(
        work_tip_is_ancestor_of_landed=require_ancestor(
            repo,
            raw_tip,
            landed_commit,
            what=f"work branch {branch!r} tip ({raw_tip}) against landed commit ({landed_commit})",
        )
    )
    return raw_tip if source is TipContainmentSource.WORK_BRANCH_TIP else landed_commit


def contained_series_work_tips(
    contract: WorktreeContract, commit: str, memory_commit: str
) -> tuple[str, str]:
    """Return contained ``(code_tip, memory_tip)`` values for ``partial-landings.json``."""

    code_tip = contained_work_tip(contract.code_repo_path, contract.code_work_branch, commit)
    memory_tip = memory_commit
    if contract.memory_mode == "external" and contract.memory_repo_path is not None:
        memory_tip = contained_work_tip(
            contract.memory_repo_path, contract.memory_work_branch, memory_commit
        )
    return code_tip, memory_tip


def evaluate_record_landing_transition(
    contract: WorktreeContract,
    *,
    checkpoint: bool,
    code_resolved: tuple[str, bool],
    memory_resolved: tuple[str, bool],
) -> CheckpointTransitionAction:
    """Evaluate contract state, completion, and per-leg monotonicity for ``record_landing``."""

    code_oid, code_exists_locally = code_resolved
    memory_oid, memory_exists_locally = memory_resolved
    external = contract.memory_mode == "external"
    same_pair = (
        bool(code_oid)
        and code_oid == contract.integrated_code_commit
        and (not external or memory_oid == contract.integrated_memory_content_commit)
    )
    prior_code_ok = (
        True
        if not code_exists_locally or not contract.integrated_code_commit
        else require_ancestor(
            contract.code_repo_path,
            contract.integrated_code_commit,
            code_oid,
            what=(
                f"prior recorded code commit ({contract.integrated_code_commit}) "
                f"against incoming commit ({code_oid})"
            ),
        )
    )
    prior_mem_ok = (
        True
        if (
            not external
            or not memory_exists_locally
            or not contract.integrated_memory_content_commit
            or contract.memory_repo_path is None
        )
        else require_ancestor(
            contract.memory_repo_path,
            contract.integrated_memory_content_commit,
            memory_oid,
            what=(
                f"prior recorded memory commit ({contract.integrated_memory_content_commit}) "
                f"against incoming commit ({memory_oid})"
            ),
        )
    )
    return evaluate_checkpoint_record_transition(
        CheckpointRecordObservation(
            kind=contract_kind_from_str(contract.kind),
            integration_status=integration_state_from_str(contract.integration_status),
            checkpoint=checkpoint,
            has_landed_code_commit=bool(code_oid),
            has_landed_memory_commit=bool(memory_oid),
            is_external_memory=external,
            same_pair=same_pair,
            is_master_final_completed=(
                can_record_final_master(contract) if contract.kind == "series" else True
            ),
            has_prior_integrated_code=bool(contract.integrated_code_commit),
            has_prior_integrated_memory=bool(contract.integrated_memory_content_commit),
            prior_code_is_ancestor_of_landed=prior_code_ok,
            prior_memory_is_ancestor_of_landed=prior_mem_ok,
        )
    )


def record_landing_transition_refusal(
    contract: WorktreeContract,
    action: CheckpointTransitionAction,
    *,
    code_oid: str,
    memory_oid: str,
) -> WorktreeCommandResult:
    """Format a refusal result for a blocked :class:`CheckpointTransitionAction`."""

    if action is CheckpointTransitionAction.REFUSE_NOT_A_SERIES:
        return state_refusal_result(
            contract,
            state="refused",
            code="contract-not-a-series",
            error="checkpoint=True partial-landing acknowledgement applies only to series contracts",
        )
    if action is CheckpointTransitionAction.REFUSE_MASTER_NOT_COMPLETED:
        next_args: dict[str, Any] = {
            "contract_path": contract.contract_path.as_posix(),
            "landed_code_commit": code_oid,
            "checkpoint": True,
            "dry_run": True,
        }
        if memory_oid:
            next_args["landed_memory_content_commit"] = memory_oid
        return state_refusal_result(
            contract,
            state="refused",
            code="master-not-completed",
            error=(
                "record_landing refused: series master still has open non-abandoned leaves (or "
                "lacks a readable master task document), so a final landing (checkpoint=False) "
                "cannot be recorded; pass checkpoint=True to acknowledge a partial release on a "
                "standing master, or complete/abandon the remaining leaves first."
            ),
            next=RefusalNext(
                tool="worktree_record_landing",
                args=next_args,
                summary=(
                    "Record a standing-master checkpoint with checkpoint=True instead of a final "
                    "landing while leaves remain open."
                ),
            ),
        )
    return state_refusal_result(
        contract,
        state="refused",
        code="checkpoint-not-monotonic",
        error=(
            "record_landing refused: incoming landed commits do not monotonically advance from "
            f"prior checkpoint (prior code {contract.integrated_code_commit[:12]}, incoming "
            f"{code_oid[:12]}; prior memory {contract.integrated_memory_content_commit[:12]}, "
            f"incoming {memory_oid[:12]}); rewinds and divergent commits cannot overwrite a "
            "newer checkpoint."
        ),
    )
