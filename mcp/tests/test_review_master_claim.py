"""The master a review open declares to the index cache: its repository, name, document and state.

A review open states which master's working set its indexes belong to, qualified by repository so
two same-named masters never merge, and whether that master's own task document has reached a
terminal decision. An unreadable or unparsable document is not proof of retirement, so the claim
stays active; a terminal master's files are the ones a budget pass reclaims first, and a pass
re-derives the state from the document so a master that completes after its files were cached is
reclaimed first too.
"""

from __future__ import annotations

import json
from pathlib import Path

from agents_remember.application.review_master_claim import master_claim
from agents_remember.memory.knowledge_index import MasterClaim
from agents_remember.memory.knowledge_index.attribution import current
from agents_remember.worktrees.worktree_contract import WorktreeContract

MASTER = "261128_sample_master"
REPOSITORY = "agents-remember"


def _contract(root: Path) -> WorktreeContract:
    return WorktreeContract(
        task_id="261128-LRL",
        task_name=MASTER,
        repo_name=REPOSITORY,
        workflow_kind="light-task",
        memory_mode="external",
        coordination_root=root,
        task_root=root / "tasks" / REPOSITORY / MASTER,
        contract_path=root / "enclosures" / "leaf" / "series-contract.md",
        task_artifact=root / "tasks" / REPOSITORY / MASTER / "task.md",
        worktree_group=root / "worktrees" / REPOSITORY / "leaf",
        code_repo_path=root / "repo",
        code_source_branch="main",
        code_work_branch="ar/leaf",
        code_base_commit="a" * 40,
        code_worktree=root / "worktrees" / REPOSITORY / "leaf" / "code",
        kind="leaf",
    )


def _write_master(contract: WorktreeContract, status: str) -> None:
    contract.task_root.mkdir(parents=True, exist_ok=True)
    (contract.task_root / "task.json").write_text(
        json.dumps(
            {
                "schema": "ar-task-document/v1",
                "id": "261128-LRL",
                "slug": MASTER,
                "title": "Sample master",
                "kind": "master",
                "status": status,
                "repo": REPOSITORY,
                "createdAt": "2026-11-28T16:00:00+01:00",
            }
        ),
        encoding="utf-8",
    )


def _claimed(contract: WorktreeContract, *, active: bool) -> MasterClaim:
    return MasterClaim(
        name=MASTER,
        repository=REPOSITORY,
        document=(contract.task_root / "task.json").as_posix(),
        active=active,
    )


def test_the_claim_names_the_repository_the_task_root_and_an_active_master(tmp_path: Path) -> None:
    contract = _contract(tmp_path)
    _write_master(contract, "inProgress")
    claim = master_claim(contract)
    assert claim == _claimed(contract, active=True)
    assert claim.identity == f"{REPOSITORY}/{MASTER}"


def test_a_completed_master_is_declared_terminal(tmp_path: Path) -> None:
    contract = _contract(tmp_path)
    _write_master(contract, "Completed")
    assert master_claim(contract) == _claimed(contract, active=False)


def test_an_unreadable_or_absent_document_is_never_read_as_retired(tmp_path: Path) -> None:
    contract = _contract(tmp_path)
    # Absent: the claim still names the master, and stays active because nothing proved terminal.
    assert master_claim(contract) == _claimed(contract, active=True)
    _write_master(contract, "Completed")
    (contract.task_root / "task.json").write_text("{", encoding="utf-8")
    assert master_claim(contract) == _claimed(contract, active=True)


def test_current_re_derives_a_master_that_completed_since_the_claim_was_recorded(
    tmp_path: Path,
) -> None:
    contract = _contract(tmp_path)
    _write_master(contract, "inProgress")
    recorded = master_claim(contract)
    assert recorded.active
    # The master completes after its indexes were cached: a pass must not trust the recorded bit.
    _write_master(contract, "Completed")
    assert current(recorded) == _claimed(contract, active=False)
    # A document that can no longer be read keeps the master active, never retired by a hint.
    (contract.task_root / "task.json").unlink()
    assert current(recorded) == _claimed(contract, active=True)


def test_a_claim_without_a_document_keeps_its_recorded_state(tmp_path: Path) -> None:
    claim = MasterClaim(name=MASTER, repository=REPOSITORY, active=False)
    assert current(claim) == claim
