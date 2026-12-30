"""Readiness and refusal policy for pull-request-landed standalone masters.

A standalone master (a series contract with no commanding sprint) can land on its
target branch through a pull request recorded by ``worktree_record_landing``. That
route records ``integration_strategy="pr"``, ``integration_status="completed"``,
and the landed commits while leaving ``closeout_status`` at ``not-started`` and
``code_commit`` empty.

Keeping the eligibility predicate, finalize/cleanup readiness blockers, and
abandoned-contract guard in one module ensures ``finalize``, ``worktree_cleanup``,
and ``worktree_record_landing`` enforce the same contract boundary.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from agents_remember.kernel.git_command import (
    GIT_METADATA_TIMEOUT_SECONDS,
    GitRunnerOptions,
    run_git,
)
from agents_remember.tasks.leaf_doc import find_leaf_doc
from agents_remember.tasks.store import read_task_doc
from agents_remember.worktrees.modules.git import is_ancestor, local_branch_ref
from agents_remember.worktrees.modules.guidance import carryover_done
from agents_remember.worktrees.worktree_contract import WorktreeContract

# The route label recorded in the contract's ``integration.strategy`` cell when
# the landing arrived via a merged pull request rather than local ref movement.
PR_STRATEGY = "pr"

# Refusal code returned by ``worktree_record_landing`` when either the contract's
# cleanup state or its own task document reads abandoned.
CONTRACT_ABANDONED_CODE = "contract-abandoned"

_STRICT_HEX_OID_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")


@dataclass(frozen=True)
class CanonicalCommit:
    """Validated hex commit OID and whether the object exists in the local repository."""

    oid: str
    exists_locally: bool


def _hex_ref_collision(repo: Path, raw: str, lowered: str) -> str | None:
    """Return a colliding Git ref name when a hex string matches a branch, tag, or remote ref."""

    names = (raw,) if raw == lowered else (raw, lowered)
    patterns: list[str] = []
    for name in names:
        patterns.extend(
            (
                f"refs/heads/{name}",
                f"refs/tags/{name}",
                f"refs/remotes/{name}",
                f"refs/remotes/*/{name}",
                f"refs/{name}",
            )
        )
    res = run_git(
        repo,
        ["for-each-ref", "--format=%(refname)", *patterns],
        GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
    )
    if res.returncode == 0:
        for line in res.stdout.splitlines():
            if line.strip():
                return line.strip()
    return None


def _verify_commit_object(
    repo: Path, candidate: str, *, raw: str, field_name: str
) -> CanonicalCommit | str:
    obj_type = run_git(
        repo,
        ["cat-file", "-t", candidate],
        GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
    )
    kind = obj_type.stdout.strip()
    if obj_type.returncode != 0 or kind != "commit":
        return (
            f"record_landing refused: {field_name} {raw!r} resolves to a "
            f"{kind or 'non-commit'} object, not a commit"
        )
    verified = run_git(
        repo,
        ["rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"],
        GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
    )
    if verified.returncode != 0 or verified.stdout.strip().lower() != candidate:
        return f"record_landing refused: {field_name} {raw!r} could not be verified as a commit"
    return CanonicalCommit(candidate, True)


def _resolve_local_commit_oid(
    repo: Path, raw: str, lowered: str, *, field_name: str
) -> CanonicalCommit | str:
    collision = _hex_ref_collision(repo, raw, lowered)
    if collision is not None:
        return (
            f"record_landing refused: {field_name} {raw!r} is ambiguous with Git ref "
            f"{collision!r}; supply the full unambiguous commit OID"
        )
    disambig = run_git(
        repo,
        ["rev-parse", f"--disambiguate={lowered}"],
        GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
    )
    if disambig.returncode != 0:
        return f"record_landing refused: {field_name} {raw!r} is not a valid commit OID in {repo}"
    matches = [line.strip().lower() for line in disambig.stdout.splitlines() if line.strip()]
    if len(matches) > 1:
        return (
            f"record_landing refused: {field_name} {raw!r} is an ambiguous commit OID prefix "
            f"({len(matches)} matching objects); supply a longer commit OID"
        )
    if not matches:
        return CanonicalCommit(lowered, False)
    return _verify_commit_object(repo, matches[0], raw=raw, field_name=field_name)


def canonicalize_commit_oid(
    repo: Path | None,
    raw: str,
    *,
    field_name: str,
) -> CanonicalCommit | str:
    """Enforce strict hex OID syntax and resolve unambiguous commit OIDs to full lowercase hex."""

    if not raw:
        return CanonicalCommit("", False)
    if not _STRICT_HEX_OID_RE.fullmatch(raw):
        return (
            f"record_landing refused: {field_name} {raw!r} must be a hexadecimal commit OID "
            "(7-64 hex characters), not a branch, tag, option, or revision expression"
        )
    lowered = raw.lower()
    if repo is None or not repo.exists():
        return CanonicalCommit(lowered, False)
    return _resolve_local_commit_oid(repo, raw, lowered, field_name=field_name)


def is_pr_landed_standalone_candidate(contract: WorktreeContract) -> bool:
    """Whether a contract matches the contract-side shape of a PR-landed series.

    Callers still verify ``sprint_ref is None`` through integration branch
    authority so a sprint-commanded master keeps the closed-out route.
    """
    return (
        contract.kind == "series"
        and contract.integration_strategy == PR_STRATEGY
        and contract.integration_status == "completed"
        and contract.closeout_status != "completed"
    )


def pr_landed_standalone_blockers(
    contract: WorktreeContract,
    *,
    master_status: str,
) -> list[str]:
    """Readiness blockers for a PR-landed standalone master before finalize or cleanup."""
    blockers: list[str] = []
    if master_status == "abandoned" or contract.cleanup == "abandoned":
        blockers.append("master-abandoned")
    if not contract.integrated_code_commit:
        blockers.append("landed-commit-missing")
    elif not contract.code_source_branch or not is_ancestor(
        contract.code_repo_path,
        contract.integrated_code_commit,
        local_branch_ref(contract.code_source_branch),
    ):
        blockers.append("not-landed-on-target-branch")
    if (
        contract.memory_mode == "external"
        and not _external_memory_landed(contract)
        and "landed-commit-missing" not in blockers
    ):
        blockers.append("landed-commit-missing")
    carried, _carried_at = carryover_done(contract)
    if not carried:
        blockers.append("memory-carryover-incomplete")
    return blockers


def _external_memory_landed(contract: WorktreeContract) -> bool:
    """Whether an external-memory contract's landed memory commit is reachable on its source branch."""
    memory_commit = contract.integrated_memory_content_commit
    if not memory_commit or contract.memory_repo_path is None or not contract.memory_source_branch:
        return False
    return is_ancestor(
        contract.memory_repo_path,
        memory_commit,
        local_branch_ref(contract.memory_source_branch),
    )


def abandoned_contract_reason(contract: WorktreeContract) -> str | None:
    """Refusal sentence when recording a landing on an abandoned contract or task document.

    A missing or unreadable task document is not treated as abandoned here so the
    caller's existing checks handle it unchanged.
    """
    if contract.cleanup == "abandoned":
        return (
            "record_landing refused: this contract is abandoned (cleanup is 'abandoned'), "
            "so a pull-request landing cannot be recorded on it; reopen the task with "
            "task_reopen first if its work is taken again."
        )
    status = _contract_task_status(contract)
    if status == "abandoned":
        return (
            "record_landing refused: the task document reads 'abandoned', so a pull-request "
            "landing cannot be recorded on this contract; reopen or restore the task before "
            "recording a landing."
        )
    return None


def _read_task_status(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        return read_task_doc(path).status
    except (OSError, ValueError):
        return None


def _contract_task_status(contract: WorktreeContract) -> str | None:
    """Status of the contract's own task document, or ``None`` when absent or unreadable."""
    if contract.kind == "series":
        return _read_task_status(contract.task_root / "task.json")
    found = find_leaf_doc(contract.task_root, contract.leaf_id)
    if found is not None:
        return found[1].status
    if not contract.leaf_id:
        return _read_task_status(contract.task_artifact.with_suffix(".json"))
    return None
