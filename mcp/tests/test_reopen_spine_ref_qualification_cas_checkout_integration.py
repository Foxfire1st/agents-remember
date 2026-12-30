"""Real-Git integration regressions for reopen spine & rollback, ref qualification & OID-bound delete, retained-code checkout refresh, and fail-closed Git probes."""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from agents_remember.application.worktree_services import build_default_worktree_services
from agents_remember.models.knowledge_files.canonical import canonical_text
from agents_remember.models.lifecycles.enclosure import TerminalWorktreeCleanupArguments
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks import SubTaskRef, TaskDocument, read_task_doc, write_task_doc
from agents_remember.worktrees import reopen_series as reopen_series_mod
from agents_remember.worktrees.integration import (
    integration_ref_transaction as ref_tx_mod,
)
from agents_remember.worktrees.integration.closeout.integration_reopen import (
    completed_integration_reopen,
)
from agents_remember.worktrees.integration.integration_branch_authority import (
    IntegrationBranchAuthorityError,
    _publication_scope,
    _require_atomic_surface_available,
    integration_targets,
)
from agents_remember.worktrees.integration.integration_branch_repository import (
    memory_repository_default_branch,
    repository_default_branch,
)
from agents_remember.worktrees.integration.integration_branch_types import (
    IntegrationSurface,
    _BranchScope,
)
from agents_remember.worktrees.integration.integration_ref_transaction import (
    IntegratedCommits,
    IntegrationRefRace,
    IntegrationSources,
    merge_integrated_commits,
    prepare_integration_ref_move,
)
from agents_remember.worktrees.integration.landing_debt.unrecorded import (
    UNRECORDED_LANDING_CODE,
    contained_work_tip,
    evaluate_record_landing_transition,
    unrecorded_landing_refusal,
)
from agents_remember.worktrees.integration.lifecycle.lifecycle_enclosure_terminal import (
    terminal_cleanup_contract_authority,
)
from agents_remember.worktrees.integration.lifecycle.lifecycle_operation_location import (
    LifecycleOperationLocationError,
    inspect_lifecycle_operation_locator,
    publish_new_lifecycle_operation_location,
)
from agents_remember.worktrees.integration.standalone_pr_landing import (
    PR_STRATEGY,
    pr_landed_standalone_blockers,
)
from agents_remember.worktrees.integration.terminal_enclosure_archive import (
    terminal_archive_required_result,
)
from agents_remember.worktrees.modules import (
    terminal_branch_retirement as retirement_mod,
)
from agents_remember.worktrees.modules.abandon import _landed_work_fact
from agents_remember.worktrees.modules.args import WorktreeArgs
from agents_remember.worktrees.modules.finalize import FinalizeArgs, finalize_result
from agents_remember.worktrees.modules.git import (
    branch_commit,
    delete_local_branch_at_oid,
    ensure_worktree,
    has_changes,
    repository_identity,
    require_clean,
    worktree_dirty,
)
from agents_remember.worktrees.modules.guidance import carryover_done, lifecycle_guidance
from agents_remember.worktrees.modules.quality.master_full_check import dirty_series_worktrees
from agents_remember.worktrees.modules.record_landing import record_landing_result
from agents_remember.worktrees.modules.terminal_branch_retirement import (
    _TERMINAL_MUTATION_CAPABILITY,
    _TerminalMutationAuthority,
    delete_branch_if_merged_into,
)
from agents_remember.worktrees.reopen_series import reopen_series
from agents_remember.worktrees.series_closeout import landed_chain_refusal
from agents_remember.worktrees.services import bind_worktree_services, reset_worktree_services
from agents_remember.worktrees.sync_transaction_authority import (
    complete_side_from_refs,
    side_record,
)
from agents_remember.worktrees.sync_transaction_git import (
    SyncGitProofError,
    create_pinned_ref,
    git_status,
)
from agents_remember.worktrees.sync_transaction_state import (
    SyncSideRecord,
    sync_side_base_ref,
    sync_side_refs,
)
from agents_remember.worktrees.worktree_contract import (
    ContractCells,
    ContractTask,
    LeafIdentity,
    RepoBranchPlan,
    WorktreeContract,
    amend_contract,
    contract_publication_text,
    default_contract,
    default_series_contract,
    load_contract,
    write_contract,
)

pytestmark = pytest.mark.integration
REPO = "agents-remember"


@pytest.fixture(autouse=True)
def _bind_services() -> Iterator[None]:
    bind_worktree_services(build_default_worktree_services())
    try:
        yield
    finally:
        reset_worktree_services()


def _branch_authority(repo: Path, branch: str, source_branch: str) -> _TerminalMutationAuthority:
    identity = repository_identity(repo)
    assert identity is not None
    return _TerminalMutationAuthority(
        operation="worktree_cleanup",
        worktrees=frozenset(),
        memory_worktree=None,
        branches=frozenset({(identity, branch, source_branch)}),
        remote_branches=frozenset(),
        _capability=_TERMINAL_MUTATION_CAPABILITY,
    )


def _leaf_doc(leaf_id: str, slug: str, status: str = "Completed") -> TaskDocument:
    return TaskDocument.model_validate(
        {
            "id": leaf_id,
            "slug": slug,
            "title": f"Leaf {leaf_id}",
            "kind": "subTask",
            "status": status,
            "repo": REPO,
            "createdAt": "2026-12-30T00:00:00+00:00",
            "master": "task.md",
            "objective": f"Deliver leaf {leaf_id}.",
            "requirements": [f"Deliver leaf {leaf_id}."],
        }
    )


def _master_doc(
    name: str,
    status: str,
    subtasks: list[SubTaskRef],
    *,
    integration_branch: str | None = None,
    orchestrates: list[str] | None = None,
) -> TaskDocument:
    data: dict[str, object] = {
        "id": name.upper(),
        "slug": name,
        "title": f"Master {name}",
        "kind": "master",
        "status": status,
        "repo": REPO,
        "createdAt": "2026-12-30T00:00:00+00:00",
        "subTasks": [item.model_dump(mode="json") for item in subtasks],
    }
    if integration_branch is not None:
        data["integrationBranch"] = integration_branch
        data["orchestrates"] = orchestrates or []
    else:
        data["executionNature"] = "atomic"
    return TaskDocument.model_validate(data)


def _blockers(payload: dict[str, object]) -> list[str]:
    raw = payload.get("blockers")
    assert isinstance(raw, list)
    return [str(item) for item in raw]


def _dict_list(payload: dict[str, object], key: str) -> list[dict[str, object]]:
    raw = payload.get(key)
    assert isinstance(raw, list)
    return [item for item in raw if isinstance(item, dict)]


def _ref_exists(repo: Path, branch: str) -> bool:
    return (
        subprocess.run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            cwd=repo,
            check=False,
        ).returncode
        == 0
    )


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-c", "user.email=ar@example.invalid", "-c", "user.name=AR", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _commit(repo: Path, rel_path: str, content: str, message: str) -> str:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", rel_path)
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _write_landed(
    contract: WorktreeContract,
    code_oid: str,
    mem_oid: str,
    *,
    strategy: str = PR_STRATEGY,
    closed: bool = False,
) -> WorktreeContract:
    updated = amend_contract(
        replace(
            contract,
            code_commit=code_oid if closed else "",
            memory_content_commit=mem_oid if closed else "",
            integration_strategy=strategy,
            integrated_code_commit=code_oid,
            integrated_memory_content_commit=mem_oid,
        ),
        ContractCells(
            closeout_status="completed" if closed else None,
            integration_status="completed",
        ),
    )
    write_contract(contract.contract_path, updated)
    return updated


class _RealGitWorld:
    """Self-contained real-Git code + converted external-memory coordination fixture."""

    def __init__(self, root: Path) -> None:
        self.root, self.coord = root, root / "coord"
        self.tasks = self.coord / "tasks" / REPO
        self.tasks.mkdir(parents=True, exist_ok=True)
        self.code = root / REPO
        self.code.mkdir(parents=True)
        _git(self.code, "init", "-b", "main")
        self.code_base = _commit(self.code, "base.txt", "base\n", "base")
        _git(self.code, "update-ref", "refs/remotes/origin/main", self.code_base)
        _git(self.code, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")

        self.memory = self.coord / "memory-repos" / f"ar-{REPO}"
        self.memory.mkdir(parents=True)
        _git(self.memory, "init", "-b", "main")
        (self.memory / "memory.md").write_text("# memory\n", encoding="utf-8")
        (self.memory / "knowledge").mkdir(parents=True, exist_ok=True)
        (self.memory / "knowledge" / "layout.json").write_text(
            canonical_text({"schema": "ar-memory-layout/v2", "conversion": "1"}), encoding="utf-8"
        )
        _git(self.memory, "add", "-A")
        _git(self.memory, "commit", "-m", f"base\n\nCode-Commit: {self.code_base}")
        self.memory_base = _git(self.memory, "rev-parse", "main")
        _git(self.memory, "update-ref", "refs/remotes/origin/main", self.memory_base)
        _git(self.memory, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        (root / "settings.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "coordinationRoot": self.coord.as_posix(),
                    "workspaceRoot": root.as_posix(),
                    "retirement": {"autoLandOnIntegration": False},
                    "repositories": {REPO: {}},
                }
            ),
            encoding="utf-8",
        )

    def attach_sprint(self, master_name: str, *, sprint_branch: str = "super") -> None:
        for repo in (self.code, self.memory):
            if not _ref_exists(repo, sprint_branch):
                _git(repo, "branch", sprint_branch, "main")
        sprint_root = self.tasks / "sprint"
        sprint_root.mkdir(parents=True, exist_ok=True)
        sub = SubTaskRef(
            number="0",
            name=f"Master {master_name}",
            file="",
            status="inProgress",
            masterRef=TaskDocumentRef(repository=REPO, path=f"{master_name}/task.json"),
        )
        write_task_doc(
            sprint_root,
            _master_doc(
                "sprint",
                "inProgress",
                [sub],
                integration_branch=sprint_branch,
                orchestrates=[master_name],
            ),
        )

    def make_master(
        self,
        name: str,
        *,
        status: str = "inProgress",
        source_branch: str = "main",
    ) -> WorktreeContract:
        work_branch = f"ar/{name}"
        _git(self.code, "branch", work_branch, source_branch)
        _git(self.memory, "branch", work_branch, source_branch)
        task_root = self.tasks / name
        task_root.mkdir(parents=True, exist_ok=True)
        write_task_doc(task_root, _leaf_doc("L1", "1_leaf", "Completed"))
        sub = SubTaskRef(number="L1", name="Leaf L1", file="1_leaf.json", status="Completed")
        write_task_doc(task_root, _master_doc(name, status, [sub]))
        contract = default_series_contract(
            ContractTask(name, REPO, self.coord, "light-task", "external"),
            code=RepoBranchPlan(
                self.code, source_branch, work_branch, _git(self.code, "rev-parse", source_branch)
            ),
            memory=RepoBranchPlan(
                self.memory,
                source_branch,
                work_branch,
                _git(self.memory, "rev-parse", source_branch),
            ),
            task_root=task_root,
        )
        write_contract(contract.contract_path, contract)
        publish_new_lifecycle_operation_location(
            contract, contract_text=contract_publication_text(contract.contract_path, contract)
        )
        return load_contract(contract.contract_path)

    def make_leaf(
        self,
        master: WorktreeContract,
        *,
        leaf_id: str,
        slug: str,
        code_base: str,
        memory_base: str,
    ) -> WorktreeContract:
        work_branch = f"ar/{slug}"
        contract = default_contract(
            ContractTask(
                master.task_name,
                REPO,
                self.coord,
                "light-task",
                "external",
                parent_task_name=master.task_name,
                parent_contract_path=master.contract_path,
            ),
            code=RepoBranchPlan(self.code, master.code_work_branch, work_branch, code_base),
            memory=RepoBranchPlan(self.memory, master.memory_work_branch, work_branch, memory_base),
            leaf=LeafIdentity(worktree_name=slug, leaf_id=leaf_id),
        )
        write_contract(contract.contract_path, contract)
        publish_new_lifecycle_operation_location(
            contract, contract_text=contract_publication_text(contract.contract_path, contract)
        )
        return load_contract(contract.contract_path)

    def write_completed_leaf(
        self,
        master: WorktreeContract,
        *,
        leaf_id: str,
        slug: str,
        bases: tuple[str, str],
        commits: tuple[str, str],
    ) -> WorktreeContract:
        code_base, memory_base = bases
        code_commit, memory_commit = commits
        leaf = self.make_leaf(
            master, leaf_id=leaf_id, slug=slug, code_base=code_base, memory_base=memory_base
        )
        completed = amend_contract(
            replace(
                leaf,
                code_commit=code_commit,
                memory_content_commit=memory_commit,
                integrated_code_commit=code_commit,
                integrated_memory_content_commit=memory_commit,
            ),
            ContractCells(
                human_review_status="approved",
                closeout_status="completed",
                integration_status="completed",
                cleanup="completed",
            ),
        )
        write_contract(leaf.contract_path, completed)
        return completed

    def commit_pair(
        self,
        code_branch: str,
        mem_branch: str,
        slug: str,
        *,
        merge_into: str | None = None,
    ) -> tuple[str, str]:
        _git(self.code, "switch", code_branch)
        c_oid = _commit(self.code, f"{slug}.txt", f"{slug}\n", f"Code {slug}")
        _git(self.code, "switch", merge_into or "main")
        if merge_into is not None:
            _git(self.code, "merge", "--ff-only", code_branch)
            _git(self.code, "switch", "main")
        _git(self.memory, "switch", mem_branch)
        m_oid = _commit(
            self.memory, f"knowledge/{slug}.txt", f"{slug}\n", f"Mem {slug}\n\nCode-Commit: {c_oid}"
        )
        _git(self.memory, "switch", merge_into or "main")
        if merge_into is not None:
            _git(self.memory, "merge", "--ff-only", mem_branch)
            _git(self.memory, "switch", "main")
        return c_oid, m_oid

    def archive_cleanup_series(
        self,
        contract: WorktreeContract,
        *,
        code_commit: str,
        memory_commit: str,
        delete_work_branches: bool = True,
    ) -> WorktreeContract:
        landed = amend_contract(
            _write_landed(contract, code_commit, memory_commit, strategy="", closed=True),
            ContractCells(human_review_status="approved", cleanup="pending"),
        )
        write_contract(contract.contract_path, landed)
        archived = terminal_archive_required_result(
            landed,
            operation="worktree_cleanup",
            arguments=TerminalWorktreeCleanupArguments(),
            dry_run=False,
        )
        assert archived.returncode == 0, archived.payload
        shutil.rmtree(contract.worktree_group, ignore_errors=True)
        write_contract(
            contract.contract_path, amend_contract(landed, ContractCells(cleanup="completed"))
        )
        if delete_work_branches:
            _git(self.code, "branch", "-D", contract.code_work_branch)
            _git(self.memory, "branch", "-D", contract.memory_work_branch)
        write_task_doc(
            contract.task_root,
            read_task_doc(contract.task_root / "task.json").model_copy(
                update={"status": "Completed"}
            ),
        )
        return load_contract(contract.contract_path)


def test_c1_recut_spine_closure_later_drift_and_deterministic_tombstone(tmp_path: Path) -> None:
    """C1.2 & C1.3: re-cut advances base+sync_log so A1->A2 stays admitted under later A4 drift."""
    world = _RealGitWorld(tmp_path)
    master = world.make_master("series-spine")
    a0, m0 = master.code_base_commit, master.memory_base_commit

    # Attempt 1: Leaf 1 lands (A0 -> A1, M0 -> M1) on ar/series-spine, then series lands on main.
    a1, m1 = world.commit_pair(
        master.code_work_branch, master.memory_work_branch, "leaf1", merge_into="main"
    )
    world.write_completed_leaf(
        master, leaf_id="L1", slug="1_leaf", bases=(a0, m0), commits=(a1, m1)
    )
    cleaned_master = world.archive_cleanup_series(master, code_commit=a1, memory_commit=m1)

    # Another master advances main A1 -> A2, M1 -> M2 before reopen.
    a2, m2 = world.commit_pair("main", "main", "other-master")

    # Capture terminal locator BEFORE reopen replaces it, to test deterministic reopen-reset check.
    pre_locator = inspect_lifecycle_operation_locator(
        world.coord, cleaned_master.contract_path
    ).locator
    assert pre_locator is not None

    plan = reopen_series_mod._series_reopen_plan(cleaned_master)
    assert not isinstance(plan, reopen_series_mod.WorktreeCommandResult), plan.payload
    assert (plan.tombstone.code_base_commit, plan.tombstone.memory_base_commit) == (a2, m2)
    assert plan.tombstone.sync_log == (
        {
            "codeBaseFrom": a0,
            "codeBaseTo": a2,
            "memoryBaseFrom": m0,
            "memoryBaseTo": m2,
            "code": "reopen-recut",
            "memory": "reopen-recut",
            "codeHeadTo": a2,
            "memoryHeadTo": m2,
        },
    )

    # C1.3 deterministic tombstone verification accepts sanctioned re-cut tombstone.
    auth = terminal_cleanup_contract_authority(world.coord, plan.tombstone, pre_locator)
    assert auth.state == "reopen-reset"

    # C1.3 tamper detection: non-descendant OID or bogus 40-hex OID is still refused.
    tampered_bogus = replace(
        plan.tombstone,
        code_base_commit="f" * 40,
        sync_log=({**plan.tombstone.sync_log[0], "codeBaseTo": "f" * 40, "codeHeadTo": "f" * 40},),
    )
    with pytest.raises(LifecycleOperationLocationError) as exc_info:
        terminal_cleanup_contract_authority(world.coord, tampered_bogus, pre_locator)
    assert exc_info.value.status == "terminal-archive-contract-mismatch"

    # Execute real reopen_series (re-cuts ar/series-spine at A2, M2).
    reopened = reopen_series(cleaned_master, dry_run=False)
    assert reopened.returncode == 0, reopened.payload
    assert reopened.payload["state"] == "reopened"
    reloaded = load_contract(cleaned_master.contract_path)
    assert (reloaded.code_base_commit, reloaded.memory_base_commit, len(reloaded.sync_log)) == (
        a2,
        m2,
        1,
    )
    assert branch_commit(world.code, master.code_work_branch) == a2
    assert branch_commit(world.memory, master.memory_work_branch) == m2

    # Advance main AGAIN after reopen: A2 -> A4, M2 -> M4, then add Leaf 2 (A2 -> A3, M2 -> M3).
    world.commit_pair("main", "main", "later-drift")
    a3, m3 = world.commit_pair(master.code_work_branch, master.memory_work_branch, "leaf2")

    write_task_doc(master.task_root, _leaf_doc("L2", "2_leaf"))
    master_doc = read_task_doc(master.task_root / "task.json")
    write_task_doc(
        master.task_root,
        master_doc.model_copy(
            update={
                "subTasks": [
                    *master_doc.subTasks,
                    SubTaskRef(number="L2", name="Leaf L2", file="2_leaf.json", status="Completed"),
                ]
            }
        ),
    )
    world.write_completed_leaf(
        reloaded, leaf_id="L2", slug="2_leaf", bases=(a2, m2), commits=(a3, m3)
    )

    # Chain proof MUST pass: A1 -> A2 is permanently admitted despite source moving to A4.
    refusal = landed_chain_refusal(reloaded, code_tip=a3, memory_tip=m3, require_all=True)
    assert refusal is None, refusal

    # Negative check: reconstructed leg (recorded landing not on source tip) must NOT invent sync_log.
    world_rec = _RealGitWorld(tmp_path / "rec")
    m_rec = world_rec.make_master("series-reconstructed")
    rc1, rm1 = world_rec.commit_pair(m_rec.code_work_branch, m_rec.memory_work_branch, "rec")
    cleaned_rec = world_rec.archive_cleanup_series(m_rec, code_commit=rc1, memory_commit=rm1)
    rec_plan = reopen_series_mod._series_reopen_plan(cleaned_rec)
    assert not isinstance(rec_plan, reopen_series_mod.WorktreeCommandResult)
    assert [r.action for r in rec_plan.recuts] == ["reconstructed", "reconstructed"]
    assert rec_plan.tombstone.sync_log == ()
    assert rec_plan.tombstone.code_base_commit == cleaned_rec.code_base_commit


@pytest.mark.parametrize("scenario", ["re-cut", "reconstructed"])
def test_c1_recut_and_reconstructed_oid_bound_rollback(tmp_path: Path, scenario: str) -> None:
    """C1.1: rollback deletes exact created OID for re-cut & reconstructed, never a moved ref."""
    world = _RealGitWorld(tmp_path / scenario)
    master = world.make_master(f"series-{scenario}")
    c1, m1 = world.commit_pair(
        master.code_work_branch,
        master.memory_work_branch,
        "c1",
        merge_into="main" if scenario == "re-cut" else None,
    )
    if scenario == "re-cut":
        world.commit_pair("main", "main", "c2")
    cleaned = world.archive_cleanup_series(master, code_commit=c1, memory_commit=m1)
    original_contract_bytes = cleaned.contract_path.read_bytes()

    # 1. Clean rollback deletes created branches cleanly when OID matches.
    with patch.object(reopen_series_mod, "write_task_docs", side_effect=OSError("disk full")):
        failed = reopen_series(cleaned, dry_run=False)
    assert failed.returncode == 2
    assert cleaned.contract_path.read_bytes() == original_contract_bytes
    assert not _ref_exists(world.code, cleaned.code_work_branch)
    assert not _ref_exists(world.memory, cleaned.memory_work_branch)

    # 2. Concurrent writer advances the newly created code branch before rollback runs.
    moved_oid_holder: list[str] = []

    def _race_then_fail(_root: Path, _docs: list[TaskDocument]) -> None:
        _git(world.code, "switch", cleaned.code_work_branch)
        moved_oid_holder.append(
            _commit(world.code, "concurrent.txt", "other writer\n", "Concurrent writer")
        )
        _git(world.code, "switch", "main")
        raise OSError("write_task_docs failed after concurrent move")

    with patch.object(reopen_series_mod, "write_task_docs", side_effect=_race_then_fail):
        raced = reopen_series(cleaned, dry_run=False)
    assert raced.returncode == 2
    assert len(moved_oid_holder) == 1
    assert branch_commit(world.code, cleaned.code_work_branch) == moved_oid_holder[0]
    assert not _ref_exists(world.memory, cleaned.memory_work_branch)
    assert cleaned.contract_path.read_bytes() == original_contract_bytes
    summary = str(raced.payload["summary"])
    assert "moved" in summary or "preserved" in summary


def test_c2_colliding_tags_cannot_spoof_retirement_landing_worktree_or_abandon(
    tmp_path: Path,
) -> None:
    """C2.1: colliding tags named after work_branch or source/main cannot spoof Git checks."""
    world = _RealGitWorld(tmp_path)
    master = world.make_master("tag-collision")

    # Create unmerged commit on ar/tag-collision (NOT on main).
    _git(world.code, "switch", master.code_work_branch)
    unmerged_code = _commit(world.code, "unmerged.txt", "unmerged\n", "Unmerged code")
    _git(world.code, "switch", "main")

    # Attack 1: tag named after work_branch pointing at main (merged!) -> must NOT delete unmerged branch.
    _git(world.code, "tag", master.code_work_branch, world.code_base)
    auth = _branch_authority(world.code, master.code_work_branch, "main")
    ret_tag_work = delete_branch_if_merged_into(
        world.code, master.code_work_branch, "main", dry_run=False, authority=auth
    )
    assert (ret_tag_work["deleted"], ret_tag_work["reason"]) == (False, "not-merged-into-source")
    assert branch_commit(world.code, master.code_work_branch) == unmerged_code
    _git(world.code, "tag", "-d", master.code_work_branch)

    # Attack 2: tag named "main" pointing at unmerged_code -> must NOT spoof any target-branch check.
    _git(world.code, "tag", "main", unmerged_code)
    ret_tag_main = delete_branch_if_merged_into(
        world.code, master.code_work_branch, "main", dry_run=False, authority=auth
    )
    assert (ret_tag_main["deleted"], ret_tag_main["reason"]) == (False, "not-merged-into-source")

    rec_res = record_landing_result(
        WorktreeArgs(
            contract_path=master.contract_path,
            landed_code_commit=unmerged_code,
            landed_memory_content_commit=world.memory_base,
            dry_run=True,
        )
    )
    assert (rec_res.returncode, rec_res.payload["code"]) == (2, "commit-not-on-landing-target")

    # standalone_pr_landing, integration_reopen, finalize, and abandon._landed_work_fact stay unspoofed.
    spoof_contract = _write_landed(master, unmerged_code, world.memory_base, closed=False)
    spoof_contract = replace(
        spoof_contract, code_commit=unmerged_code, memory_content_commit=world.memory_base
    )
    write_contract(master.contract_path, spoof_contract)
    assert "not-landed-on-target-branch" in pr_landed_standalone_blockers(
        spoof_contract, master_status="inProgress"
    )
    assert (
        completed_integration_reopen(
            replace(spoof_contract, code_commit=world.code_base),
            code_commit=unmerged_code,
            memory_content_commit=world.memory_base,
        )["reopened"]
        is True
    )
    fin_spoof = finalize_result(FinalizeArgs(contract_path=master.contract_path, dry_run=True))
    assert "not-landed-on-target-branch" in _blockers(fin_spoof.payload)
    assert _landed_work_fact(WorktreeArgs(contract_path=master.contract_path)) is None

    # Attack 3: ensure_worktree with colliding tag named after source_branch branches from refs/heads/<source>.
    _git(world.code, "tag", "-d", "main")
    _git(world.code, "checkout", "-b", "diverted-tag-target", world.code_base)
    diverged = _commit(world.code, "diverted.txt", "tag target\n", "Diverged commit")
    _git(world.code, "switch", "main")
    _git(world.code, "tag", master.code_work_branch, diverged)
    _git(world.code, "branch", "-D", "diverted-tag-target")
    leaf = world.make_leaf(
        master,
        leaf_id="L2",
        slug="2_tag_leaf",
        code_base=unmerged_code,
        memory_base=world.memory_base,
    )
    assert ensure_worktree(leaf, side="code", dry_run=False) == "created"
    assert branch_commit(world.code, leaf.code_work_branch) == unmerged_code
    assert branch_commit(world.code, leaf.code_work_branch) != diverged


def test_c2_oid_bound_branch_delete_refuses_concurrent_move_and_checked_out(
    tmp_path: Path,
) -> None:
    """C2.2: concurrent tip move between proof and delete refuses deletion; checked-out branch stays safe."""
    world = _RealGitWorld(tmp_path)
    _git(world.code, "branch", "ar/feature", "main")
    proven_oid = branch_commit(world.code, "ar/feature")

    # 1. Checked-out branch guard in delete_local_branch_at_oid.
    linked = tmp_path / "linked-feature"
    _git(world.code, "worktree", "add", linked.as_posix(), "ar/feature")
    checked_out_res = delete_local_branch_at_oid(world.code, "ar/feature", proven_oid)
    assert checked_out_res.deleted is False
    assert checked_out_res.checked_out_at == linked.resolve()
    assert branch_commit(world.code, "ar/feature") == proven_oid
    _git(world.code, "worktree", "remove", "--force", linked.as_posix())

    # 2. Concurrent commit lands on ar/feature AFTER is_ancestor proof succeeds, BEFORE delete executes.
    original_delete = retirement_mod.delete_local_branch_at_oid
    raced_oid: list[str] = []

    def _advance_before_delete(
        repo: Path, branch: str, expected_oid: str, *, reason: str | None = None
    ):
        _git(world.code, "switch", branch)
        new_tip = _commit(
            world.code, "late-commit.txt", "unmerged late\n", "Late concurrent commit"
        )
        raced_oid.append(new_tip)
        _git(world.code, "switch", "main")
        return original_delete(repo, branch, expected_oid, reason=reason)

    with patch.object(
        retirement_mod, "delete_local_branch_at_oid", side_effect=_advance_before_delete
    ):
        outcome = delete_branch_if_merged_into(
            world.code,
            "ar/feature",
            "main",
            dry_run=False,
            authority=_branch_authority(world.code, "ar/feature", "main"),
        )
    assert outcome["deleted"] is False
    assert "moved" in str(outcome["reason"])
    assert len(raced_oid) == 1
    assert branch_commit(world.code, "ar/feature") == raced_oid[0]


def _prepare_c3_scenario(tmp_path: Path):
    world = _RealGitWorld(tmp_path)
    master = world.make_master("c3-master")
    owned_code_wt = tmp_path / "owned-code-checkout"
    _git(world.code, "worktree", "add", owned_code_wt.as_posix(), master.code_work_branch)

    leaf = world.make_leaf(
        master,
        leaf_id="L1",
        slug="1_leaf",
        code_base=master.code_base_commit,
        memory_base=master.memory_base_commit,
    )
    _git(world.code, "branch", leaf.code_work_branch, master.code_work_branch)
    _git(world.code, "worktree", "add", leaf.code_worktree.as_posix(), leaf.code_work_branch)
    landed_code = _commit(leaf.code_worktree, "feature.txt", "c3 feature\n", "Land feature")

    assert leaf.memory_worktree is not None
    _git(world.memory, "branch", leaf.memory_work_branch, master.memory_work_branch)
    _git(world.memory, "worktree", "add", leaf.memory_worktree.as_posix(), leaf.memory_work_branch)
    landed_memory = _commit(
        leaf.memory_worktree,
        "knowledge/feature.txt",
        "c3 mem\n",
        f"Land mem\n\nCode-Commit: {landed_code}",
    )
    closed_leaf = amend_contract(
        replace(leaf, code_commit=landed_code, memory_content_commit=landed_memory),
        ContractCells(human_review_status="approved", closeout_status="completed"),
    )
    write_contract(leaf.contract_path, closed_leaf)

    _git(world.memory, "branch", "mem-race", master.memory_work_branch)
    race_wt = tmp_path / "mem-race-wt"
    _git(world.memory, "worktree", "add", race_wt.as_posix(), "mem-race")
    raced_memory = _commit(race_wt, "knowledge/race.txt", "raced\n", "Raced memory")
    _git(world.memory, "worktree", "remove", "--force", race_wt.as_posix())

    targets = {t.side: t for t in integration_targets(closed_leaf)}
    code_before = branch_commit(world.code, targets["code"].branch)
    mem_before = branch_commit(world.memory, targets["memory"].branch)
    commits = IntegratedCommits(code=landed_code, memory_content=landed_memory)
    snapshot = prepare_integration_ref_move(
        closed_leaf,
        commits,
        WorktreeArgs(operation_key="a" * 64),
        IntegrationSources(
            current_code_source=code_before,
            current_memory_source=mem_before,
            code_replay_required=False,
            memory_replay_required=False,
        ),
    )
    return world, owned_code_wt, closed_leaf, targets, commits, snapshot, raced_memory


def test_c3_memory_cas_race_refreshes_code_checkout_and_preserves_unrelated_edit(
    tmp_path: Path,
) -> None:
    """C3: code checkout refreshes immediately after code CAS while preserving unrelated edits."""
    world, owned_code_wt, closed_leaf, targets, commits, snapshot, raced_memory = (
        _prepare_c3_scenario(tmp_path)
    )
    orig_cas = ref_tx_mod._compare_and_swap_ref

    def _race_memory(
        repo: Path, branch: str, expected: str, target: str, *, authority: object | None = None
    ) -> bool:
        if repo == world.memory and branch == targets["memory"].branch:
            _git(world.memory, "update-ref", f"refs/heads/{branch}", raced_memory, expected)
        return orig_cas(repo, branch, expected, target, authority=authority)

    with (
        patch.object(ref_tx_mod, "_compare_and_swap_ref", side_effect=_race_memory),
        pytest.raises(IntegrationRefRace) as exc1,
    ):
        merge_integrated_commits(closed_leaf, commits, snapshot)

    race1 = exc1.value
    assert (race1.observed, race1.code_ref_landed) == ({}, True)
    assert race1.recovery is not None
    rec1 = race1.recovery.recovery_payload()
    assert (
        rec1["codeRefLanded"],
        rec1["codeCheckoutRefreshed"],
        rec1["failureKind"],
        rec1["landedCodeCommit"],
    ) == (True, True, "ref-moved", commits.code)
    payload1 = race1.command_payload(
        operation="worktree_integrate", contract_path=closed_leaf.contract_path
    )
    assert (payload1["state"], payload1["codeRefLanded"], payload1["codeCheckoutRefreshed"]) == (
        "integration-ref-race",
        True,
        True,
    )
    assert branch_commit(world.code, targets["code"].branch) == commits.code
    assert (owned_code_wt / "feature.txt").read_text(encoding="utf-8") == "c3 feature\n"
    assert _git(owned_code_wt, "status", "--porcelain", "--untracked-files=all") == ""
    assert branch_commit(world.memory, targets["memory"].branch) == raced_memory

    # Case 2: unrelated edit in owned_code_wt right after code CAS is preserved untouched.
    _git(owned_code_wt, "reset", "--hard", snapshot.code_before)
    _git(
        world.memory, "update-ref", f"refs/heads/{targets['memory'].branch}", snapshot.memory_before
    )

    def _edit_code_then_race_memory(
        repo: Path, branch: str, expected: str, target: str, *, authority: object | None = None
    ) -> bool:
        if repo == world.code and branch == targets["code"].branch:
            ok = orig_cas(repo, branch, expected, target, authority=authority)
            (owned_code_wt / "base.txt").write_text("unrelated human edit\n", encoding="utf-8")
            return ok
        if repo == world.memory and branch == targets["memory"].branch:
            _git(world.memory, "update-ref", f"refs/heads/{branch}", raced_memory, expected)
        return orig_cas(repo, branch, expected, target, authority=authority)

    with (
        patch.object(ref_tx_mod, "_compare_and_swap_ref", side_effect=_edit_code_then_race_memory),
        pytest.raises(IntegrationRefRace) as exc2,
    ):
        merge_integrated_commits(closed_leaf, commits, snapshot)

    race2 = exc2.value
    assert race2.code_ref_landed is True and race2.recovery is not None
    assert race2.recovery.code_checkout_refreshed is False
    assert race2.recovery.code_checkout_refresh_error is not None
    assert (owned_code_wt / "base.txt").read_text(encoding="utf-8") == "unrelated human edit\n"


def test_c3_hook_refusal_surfaces_git_refusal_without_claiming_moved(tmp_path: Path) -> None:
    """C3 + INV-0T84PZ: hook refusal preserves Git stderr and never claims the branch moved."""
    world, owned_code_wt, closed_leaf, _targets, commits, snapshot, _raced = _prepare_c3_scenario(
        tmp_path
    )
    hook_path = world.memory / ".git" / "hooks" / "reference-transaction"
    hook_path.write_text(
        '#!/bin/sh\nif [ "$1" = "prepared" ]; then\n'
        '  echo "policy hook denied memory ref" >&2\n  exit 1\nfi\nexit 0\n',
        encoding="utf-8",
    )
    hook_path.chmod(hook_path.stat().st_mode | stat.S_IXUSR)
    try:
        with pytest.raises(IntegrationRefRace) as exc3:
            merge_integrated_commits(closed_leaf, commits, snapshot)
    finally:
        hook_path.unlink(missing_ok=True)

    race3 = exc3.value
    assert race3.code_ref_landed is True and race3.recovery is not None
    assert race3.recovery.failure_kind == "git-refusal"
    assert "policy hook denied memory ref" in (race3.recovery.git_error or "")
    assert "moved" not in str(race3).lower()
    payload3 = race3.command_payload(
        operation="worktree_integrate", contract_path=closed_leaf.contract_path
    )
    assert (payload3["state"], payload3["codeRefLanded"]) == (
        "integration-ref-update-refused",
        True,
    )
    assert "policy hook denied memory ref" in str(payload3["summary"])
    assert "moved" not in str(payload3["summary"]).lower()
    assert _git(owned_code_wt, "status", "--porcelain", "--untracked-files=all") == ""


def test_c4a_unreadable_git_repo_and_objects_fail_closed(tmp_path: Path) -> None:
    """C4a: corrupt/unreadable Git repos or objects fail closed instead of returning False/absent."""
    corrupt_repo = tmp_path / "not-a-git-repo"
    corrupt_repo.mkdir()
    with pytest.raises(RuntimeError, match="unreadable"):
        repository_default_branch(corrupt_repo)
    with pytest.raises(RuntimeError, match="unreadable"):
        memory_repository_default_branch(corrupt_repo)

    world = _RealGitWorld(tmp_path / "world")
    scope = _BranchScope(world.coord, REPO, world.tasks, ())
    surface = IntegrationSurface(
        side="code",
        kind="atomic-integration",
        repository=corrupt_repo,
        branch="ar/corrupt",
        owner="T1",
    )
    with pytest.raises(RuntimeError):
        _require_atomic_surface_available(scope, surface)
    with pytest.raises(IntegrationBranchAuthorityError):
        _publication_scope(world.coord, REPO, world.code, corrupt_repo)

    master = world.make_master("c4a-unrec")
    with pytest.raises(RuntimeError):
        unrecorded_landing_refusal(
            replace(master, code_repo_path=corrupt_repo), operation="worktree_start"
        )
    with pytest.raises(RuntimeError):
        contained_work_tip(corrupt_repo, "ar/c4a-unrec", world.code_base)
    with pytest.raises(RuntimeError):
        evaluate_record_landing_transition(
            replace(master, integrated_code_commit="deadbeef" * 5),
            checkpoint=True,
            code_resolved=(world.code_base, True),
            memory_resolved=(world.memory_base, True),
        )

    with pytest.raises(SyncGitProofError):
        side_record(master, "code", "deadbeef" * 5)
    for ref_name in (
        *sync_side_refs(master.contract_path, "code"),
        sync_side_base_ref(master.contract_path, "code"),
    ):
        create_pinned_ref(world.code, ref_name, world.code_base)
    with pytest.raises(SyncGitProofError):
        complete_side_from_refs(replace(master, code_repo_path=corrupt_repo), "code")

    # 4. reopen_series.py fails closed on corrupt repo & unreadable recorded landing.
    cleaned = world.archive_cleanup_series(
        master, code_commit=world.code_base, memory_commit=world.memory_base
    )
    bad_reopen_repo = reopen_series(replace(cleaned, code_repo_path=corrupt_repo), dry_run=True)
    assert bad_reopen_repo.returncode == 2
    assert any("cannot be read" in b for b in _blockers(bad_reopen_repo.payload))
    bad_reopen_oid = reopen_series(
        replace(cleaned, code_commit="deadbeef" * 5, integrated_code_commit="deadbeef" * 5),
        dry_run=True,
    )
    assert bad_reopen_oid.returncode == 2
    assert any("cannot be read" in b for b in _blockers(bad_reopen_oid.payload))


def test_c4b_show_untracked_files_no_still_detects_untracked_and_preserves_memory_exclusion(
    tmp_path: Path,
) -> None:
    """C4b: status.showUntrackedFiles=no cannot hide untracked files while keeping memory.md excluded."""
    world = _RealGitWorld(tmp_path)
    master = world.make_master("c4b-untracked")
    code_wt = tmp_path / "c4b-code-wt"
    mem_wt = tmp_path / "c4b-mem-wt"
    _git(world.code, "worktree", "add", code_wt.as_posix(), master.code_work_branch)
    _git(world.memory, "worktree", "add", mem_wt.as_posix(), master.memory_work_branch)

    _git(world.code, "config", "status.showUntrackedFiles", "no")
    _git(world.memory, "config", "status.showUntrackedFiles", "no")

    # Confirm plain git status --porcelain would have been fooled.
    assert _git(code_wt, "status", "--porcelain") == ""

    # Untracked file in code worktree MUST be detected across git.py, _read.py, master_full_check.py.
    (code_wt / "nested").mkdir()
    (code_wt / "nested" / "new_file.py").write_text("x = 1\n", encoding="utf-8")
    assert has_changes(code_wt) is True
    assert worktree_dirty(code_wt) is True
    with pytest.raises(RuntimeError, match=r"new_file\.py"):
        require_clean(code_wt, "code")

    code_side = SyncSideRecord(
        side="code",
        repository=world.code.as_posix(),
        worktree=code_wt.as_posix(),
        sourceBranch="main",
        workBranch=master.code_work_branch,
        sourceCommit=world.code_base,
        preSyncHead=world.code_base,
        baseCommit=world.code_base,
        backupRef="refs/agents-remember/sync/b",
        sourceBackupRef="refs/agents-remember/sync/s",
        baseBackupRef="refs/agents-remember/sync/base",
        plan="already-current",
    )
    assert "nested/new_file.py" in git_status(code_side)
    assert any(entry.startswith("code:") for entry in dirty_series_worktrees(master))

    # Memory cache exclusion: modifying/creating memory.md alone stays clean, while another untracked file is caught.
    (mem_wt / "memory.md").write_text("# dirty cache\n", encoding="utf-8")
    assert has_changes(mem_wt, exclude_paths=("memory.md",)) is False
    mem_side = code_side.model_copy(
        update={
            "side": "memory",
            "repository": world.memory.as_posix(),
            "worktree": mem_wt.as_posix(),
            "workBranch": master.memory_work_branch,
        }
    )
    assert git_status(mem_side) == ""
    assert not any(entry.startswith("memory:") for entry in dirty_series_worktrees(master))

    (mem_wt / "knowledge" / "untracked.json").write_text("{}\n", encoding="utf-8")
    assert has_changes(mem_wt, exclude_paths=("memory.md",)) is True
    assert "knowledge/untracked.json" in git_status(mem_side)
    assert any(entry.startswith("memory:") for entry in dirty_series_worktrees(master))


def test_c4c_unrecorded_checks_both_origin_source_and_origin_default(tmp_path: Path) -> None:
    """C4c: catches sprint-super landings on origin/super without masking direct-to-origin/main PRs."""
    world = _RealGitWorld(tmp_path)
    world.attach_sprint("sprint-super", sprint_branch="super")
    master = world.make_master("sprint-super", status="Completed", source_branch="super")

    c1, m1 = world.commit_pair(master.code_work_branch, master.memory_work_branch, "s1")

    # Case 1: Landed on origin/super ONLY (origin/main stays at base) -> MUST refuse landing-unrecorded!
    _git(world.code, "update-ref", "refs/remotes/origin/super", c1)
    _git(world.memory, "update-ref", "refs/remotes/origin/super", m1)
    refused_super = unrecorded_landing_refusal(master, operation="worktree_start")
    assert refused_super is not None
    assert refused_super.payload["code"] == UNRECORDED_LANDING_CODE
    assert "refs/remotes/origin/super" in str(refused_super.payload["summary"])

    # Case 2: origin/super stays at base (or absent), landed directly on origin/main -> MUST still refuse!
    _git(world.code, "update-ref", "-d", "refs/remotes/origin/super")
    _git(world.memory, "update-ref", "-d", "refs/remotes/origin/super")
    _git(world.code, "update-ref", "refs/remotes/origin/main", c1)
    _git(world.memory, "update-ref", "refs/remotes/origin/main", m1)
    refused_main = unrecorded_landing_refusal(master, operation="worktree_start")
    assert refused_main is not None
    assert refused_main.payload["code"] == UNRECORDED_LANDING_CODE
    assert "refs/remotes/origin/main" in str(refused_main.payload["summary"])


def test_c4d_bypass_to_main_sprint_pr_finalize_and_carryover_parity(tmp_path: Path) -> None:
    """C4d: sprint master PR bypassing super straight onto main passes carryover & finalize truthfully."""
    world = _RealGitWorld(tmp_path)
    world.attach_sprint("sprint-bypass", sprint_branch="super")
    contract = world.make_master("sprint-bypass", status="Completed", source_branch="super")

    # Land the sprint master's closed work onto main ONLY (super stays at base).
    landed_code, landed_memory = world.commit_pair(
        contract.code_work_branch, contract.memory_work_branch, "bypass", merge_into="main"
    )

    recorded = _write_landed(contract, landed_code, landed_memory, closed=True)

    carried, carried_at = carryover_done(recorded)
    assert carried is True
    assert carried_at

    guidance = lifecycle_guidance(recorded)
    assert guidance["phase"] == "cleanup-pending"
    assert guidance["nextTool"] == "lifecycle_finalize_task"

    finalized = finalize_result(FinalizeArgs(contract_path=contract.contract_path, dry_run=False))
    assert finalized.returncode == 0, finalized.payload
    assert finalized.payload["state"] == "finalized"
    assert finalized.payload["landedCommit"] == landed_code
    assert finalized.payload["targetBranch"] == "main"
    assert read_task_doc(world.tasks / "sprint" / "task.json").subTasks[0].status == "Completed"

    # Negative controls:
    # 1. Unclosed sprint PR master still blocks with closeout-not-complete + code-commit-missing.
    world2 = _RealGitWorld(tmp_path / "neg")
    world2.attach_sprint("sprint-unclosed", sprint_branch="super")
    c2 = world2.make_master("sprint-unclosed", status="inProgress", source_branch="super")
    _write_landed(c2, world2.code_base, world2.memory_base, closed=False)
    unclosed = finalize_result(FinalizeArgs(contract_path=c2.contract_path, dry_run=True))
    assert unclosed.payload["state"] == "not-finalizable-yet"
    assert "closeout-not-complete" in _blockers(unclosed.payload)
    assert "code-commit-missing" in _blockers(unclosed.payload)

    # 2. Non-PR local integration whose commit is only on main (not super) stays refused.
    write_task_doc(
        c2.task_root,
        read_task_doc(c2.task_root / "task.json").model_copy(update={"status": "Completed"}),
    )
    main_only_code, main_only_mem = world2.commit_pair("main", "main", "local-only-main")
    local_only = _write_landed(c2, main_only_code, main_only_mem, strategy="ff-only", closed=True)
    assert carryover_done(local_only) == (False, "")
    local_res = finalize_result(FinalizeArgs(contract_path=c2.contract_path, dry_run=True))
    assert local_res.payload["state"] == "not-finalizable-yet"
    assert "not-landed-on-target-branch" in _blockers(local_res.payload)
    assert "memory-carryover-incomplete" in _blockers(local_res.payload)


def test_c4e_uncleaned_standalone_pr_master_reopens_and_propagates_preview_failure(
    tmp_path: Path,
) -> None:
    """C4e: uncleaned standalone PR-landed master reopens cleanly and propagates preview refusals."""
    world = _RealGitWorld(tmp_path)
    master = world.make_master("standalone-uncleaned", status="inProgress")

    c1, m1 = world.commit_pair(
        master.code_work_branch, master.memory_work_branch, "pr1", merge_into="main"
    )
    c2, m2 = world.commit_pair("main", "main", "after-pr1")

    # Standalone PR-landed master: cleanup="pending", closeout_status="not-started", strategy="pr".
    pr_master = _write_landed(master, c1, m1, closed=False)

    # 1. Preview failure propagation: abandoned master refuses cleanup preview & reopen dry-run.
    orig_doc = read_task_doc(master.task_root / "task.json")
    write_task_doc(master.task_root, orig_doc.model_copy(update={"status": "abandoned"}))
    refused_preview = reopen_series(pr_master, dry_run=True)
    assert refused_preview.returncode == 2
    assert refused_preview.payload["state"] != "would-reopen"

    # 2. Restore inProgress status: preview succeeds with re-cut at A2/M2, and apply collects & reopens.
    write_task_doc(master.task_root, orig_doc)
    preview = reopen_series(pr_master, dry_run=True)
    assert preview.returncode == 0, preview.payload
    assert preview.payload["state"] == "would-reopen"
    assert [ref["action"] for ref in _dict_list(preview.payload, "seriesRefs")] == [
        "re-cut",
        "re-cut",
    ]

    reopened = reopen_series(pr_master, dry_run=False)
    assert reopened.returncode == 0, reopened.payload
    assert reopened.payload["state"] == "reopened"
    reloaded = load_contract(master.contract_path)
    assert (reloaded.cleanup, reloaded.code_base_commit, reloaded.memory_base_commit) == (
        "pending",
        c2,
        m2,
    )
    assert len(reloaded.sync_log) == 1
    assert branch_commit(world.code, master.code_work_branch) == c2
    assert branch_commit(world.memory, master.memory_work_branch) == m2

    # 3. Negative control: sprint-commanded PR master without closeout stays refused.
    world_sprint = _RealGitWorld(tmp_path / "sprint-neg")
    world_sprint.attach_sprint("sprint-pr-unclosed", sprint_branch="super")
    sp = world_sprint.make_master("sprint-pr-unclosed", status="inProgress", source_branch="super")
    sp_recorded = _write_landed(sp, world_sprint.code_base, world_sprint.memory_base, closed=False)
    sp_res = reopen_series(sp_recorded, dry_run=True)
    assert sp_res.returncode == 2
    assert sp_res.payload["state"] == "blocked"
