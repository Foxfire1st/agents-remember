"""Real Git and real terminal-archive test harness for multi-generation leaf chain tests."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from agents_remember.kernel.memory_init import LAYOUT_MARKER_TEXT
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH
from agents_remember.models.lifecycles.enclosure import (
    LifecycleEnclosureLocator,
    TerminalWorktreeAbandonArguments,
    TerminalWorktreeCleanupArguments,
)
from agents_remember.models.lifecycles.operation import (
    IntegrateOperationInput,
    IntegrationOperationAuthority,
    LifecycleOperationRecord,
)
from agents_remember.tasks import SubTaskRef, TaskDocument, write_task_doc
from agents_remember.worktrees.integration.lifecycle.lifecycle_operation_location import (
    inspect_lifecycle_operation_locator,
    lifecycle_operation_locator_path,
    publish_new_lifecycle_operation_location,
    reserve_new_lifecycle_operation_location,
    resume_new_lifecycle_operation_location,
)
from agents_remember.worktrees.integration.terminal_enclosure_archive import (
    terminal_archive_required_result,
)
from agents_remember.worktrees.reopen_reset import _reopened_contract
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
from lifecycle_enclosure_test_support import discard_owned_roots

TS = "2026-12-29T00:00:00+00:00"


def _init_repo(repo: Path, branch: str = "main") -> str:
    repo.mkdir(parents=True, exist_ok=True)
    run_git(repo, "init", "-q", "-b", branch)
    run_git(repo, "config", "user.email", "test@example.invalid")
    run_git(repo, "config", "user.name", "Test")
    (repo / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    run_git(repo, "add", "README.md")
    run_git(repo, "commit", "-q", "-m", "Initial commit")
    commit = run_git(repo, "rev-parse", "HEAD")
    run_git(repo, "update-ref", f"refs/remotes/origin/{branch}", commit)
    return commit


def run_git(repo: Path, *args: str) -> str:
    cmd = ["git", "-c", "user.email=test@example.invalid", "-c", "user.name=Test", *args]
    return subprocess.run(cmd, cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def commit_files(repo: Path, files: dict[str, str], msg: str, *, allow_empty: bool = False) -> str:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    run_git(repo, "add", "-A")
    extra = ["--allow-empty"] if allow_empty else []
    run_git(repo, "commit", "-q", *extra, "-m", msg)
    return run_git(repo, "rev-parse", "HEAD")


def build_integrate_record(
    contract: WorktreeContract,
    *,
    code_source: str,
    code_candidate: str,
    memory_source: str = "",
    memory_candidate: str = "",
) -> LifecycleOperationRecord:
    """Build a valid integrate-operation.json record carrying exact IntegrationOperationAuthority."""

    return LifecycleOperationRecord(
        taskId=contract.task_id,
        taskName=contract.task_name,
        contractPath=contract.contract_path.resolve(strict=False).as_posix(),
        operationKind="integrate",
        candidateState="1" * 64,
        fingerprint="2" * 64,
        operationKey="3" * 64,
        integrationAuthority=IntegrationOperationAuthority(
            targetKind="atomic-integration",
            codeRepository=contract.code_repo_path.resolve(strict=False).as_posix(),
            codeSourceBranch=contract.code_source_branch,
            codeSourceRef=f"refs/heads/{contract.code_source_branch}",
            codeSourceCommit=code_source,
            codeCandidateCommit=code_candidate,
            memoryRepository=(
                contract.memory_repo_path.resolve(strict=False).as_posix()
                if contract.memory_repo_path is not None
                else ""
            ),
            memorySourceBranch=contract.memory_source_branch,
            memorySourceRef=(
                f"refs/heads/{contract.memory_source_branch}"
                if contract.memory_source_branch
                else ""
            ),
            memorySourceCommit=memory_source,
            memoryContentCommit=memory_candidate,
        ),
        input=IntegrateOperationInput(
            configPath=(contract.coordination_root / "config.json").as_posix(),
            contractPath=contract.contract_path.resolve(strict=False).as_posix(),
        ),
        status="completed",
        phase="completed",
        queuedAt=TS,
        reportPath=(contract.worktree_group / ".lifecycle" / "integrate-report.md").as_posix(),
    )


@dataclass
class GenerationSpec:
    """Commit facts recorded for one generation of a leaf."""

    code_base: str
    code_landed: str
    memory_base: str = ""
    memory_landed: str = ""
    sync_log: tuple[dict[str, str], ...] = ()
    integrate_authority: tuple[str, str, str, str] | None = None
    corrupt_integrate_json: str | None = None
    landed: bool = True


class ReopenSeriesWorld:
    """Real Git + real SHA-256 terminal-archive world for multi-generation leaf chain tests."""

    def __init__(
        self,
        root: Path,
        *,
        workflow: Literal["local", "pull-request"] = "local",
        memory_mode: Literal["external", "internal"] = "external",
        with_origin: bool = False,
    ) -> None:
        self.root = root
        self.coord = root / "coordination"
        self.repo_name = "repo"
        self.task_name = "261229_demo-reopen"
        self.task_root = self.coord / "tasks" / self.repo_name / self.task_name
        self.task_root.mkdir(parents=True, exist_ok=True)
        self.code = root / "code"
        self.memory = root / "memory"
        self.memory_mode = memory_mode
        self.subtasks: list[SubTaskRef] = []
        self._gen_counter: dict[str, int] = {}

        self.code_base = _init_repo(self.code, "main")
        run_git(self.code, "config", "agents-remember.defaultBranch", "main")
        run_git(self.code, "branch", "ar/master", self.code_base)

        mem_plan: RepoBranchPlan | None = None
        self.memory_base = ""
        if memory_mode == "external":
            _init_repo(self.memory, "main")
            run_git(self.memory, "config", "agents-remember.defaultBranch", "main")
            self.memory_base = commit_files(
                self.memory,
                {
                    "system/settings.json": json.dumps(
                        {"version": 2, "landing": {"workflow": workflow}}
                    ),
                    LAYOUT_MARKER_PATH: LAYOUT_MARKER_TEXT,
                    "memory.md": "# ledger\n",
                },
                "init memory layout and workflow",
            )
            run_git(self.memory, "branch", "ar/master", self.memory_base)
            mem_plan = RepoBranchPlan(
                repo_path=self.memory,
                source_branch="main",
                work_branch="ar/master",
                base_commit=self.memory_base,
            )

        if with_origin:
            self._attach_origin(self.code, "code-origin.git")
            if memory_mode == "external":
                self._attach_origin(self.memory, "mem-origin.git")

        task = ContractTask(
            name=self.task_name,
            repo_name=self.repo_name,
            coordination_root=self.coord,
            workflow_kind="light-task",
            memory_mode=memory_mode,
        )
        self.series = default_series_contract(
            task,
            code=RepoBranchPlan(
                repo_path=self.code,
                source_branch="main",
                work_branch="ar/master",
                base_commit=self.code_base,
            ),
            memory=mem_plan,
            task_root=self.task_root,
        )
        write_contract(self.series.contract_path, self.series)
        publish_new_lifecycle_operation_location(
            load_contract(self.series.contract_path),
            contract_text=self.series.contract_path.read_text(encoding="utf-8"),
        )
        self._write_master_doc()

    def cleanup(self) -> None:
        discard_owned_roots(self.coord)

    def _attach_origin(self, repo: Path, bare_name: str) -> None:
        bare = self.root / bare_name
        run_git(self.root, "init", "--bare", bare.as_posix())
        run_git(repo, "remote", "add", "origin", bare.as_posix())
        run_git(repo, "push", "-q", "-u", "origin", "main")

    def push_origin_main(self) -> None:
        run_git(self.code, "push", "-q", "origin", "main")
        if self.memory_mode == "external":
            run_git(self.memory, "push", "-q", "origin", "main")

    def update_series(self, **changes: object) -> WorktreeContract:
        self.series = replace(self.series, **changes)  # type: ignore[arg-type]
        write_contract(self.series.contract_path, self.series)
        return self.series

    def _write_master_doc(self) -> None:
        doc = TaskDocument.model_validate(
            {
                "id": "261229-DEMO",
                "slug": "task",
                "title": "Demo reopen series",
                "kind": "master",
                "status": "inProgress",
                "repo": self.repo_name,
                "createdAt": TS,
                "executionNature": "atomic",
                "subTasks": [r.model_dump(mode="json") for r in self.subtasks],
            }
        )
        write_task_doc(self.task_root, doc)

    def register_leaf(
        self,
        leaf_id: str,
        *,
        status: Literal["Completed", "inProgress", "abandoned"] = "Completed",
    ) -> None:
        slug = leaf_id.lower()
        file_cell = "" if status == "abandoned" else f"{slug}.json"
        row = SubTaskRef(number=leaf_id, name=f"Leaf {leaf_id}", file=file_cell, status=status)
        self.subtasks = [*(r for r in self.subtasks if r.number != leaf_id), row]
        self._write_master_doc()
        if status != "abandoned":
            leaf_doc = TaskDocument.model_validate(
                {
                    "id": leaf_id,
                    "slug": slug,
                    "title": leaf_id,
                    "kind": "subTask",
                    "status": status,
                    "repo": self.repo_name,
                    "createdAt": TS,
                    "master": "task.md",
                }
            )
            write_task_doc(self.task_root, leaf_doc)

    def tips(self, branch: str = "ar/master") -> tuple[str, str]:
        code_tip = run_git(self.code, "rev-parse", branch)
        mem_tip = (
            run_git(self.memory, "rev-parse", branch) if self.memory_mode == "external" else ""
        )
        return code_tip, mem_tip

    def commit_on_master(
        self,
        code_files: dict[str, str] | None,
        mem_files: dict[str, str] | None,
        msg: str,
        *,
        branch: str = "ar/master",
    ) -> tuple[str, str]:
        if code_files is not None:
            run_git(self.code, "checkout", "-q", branch)
            code_head = commit_files(self.code, code_files, msg)
        else:
            code_head = run_git(self.code, "rev-parse", branch)
        mem_head = ""
        if self.memory_mode == "external":
            if mem_files is not None:
                run_git(self.memory, "checkout", "-q", branch)
                mem_head = commit_files(self.memory, mem_files, msg)
            else:
                mem_head = run_git(self.memory, "rev-parse", branch)
        return code_head, mem_head

    def _next_lifecycle_id(self, leaf_id: str) -> str:
        count = self._gen_counter.get(leaf_id, 0) + 1
        self._gen_counter[leaf_id] = count
        return f"LC-{leaf_id}-G{count}"

    def _build_leaf_contract(
        self, leaf_id: str, spec: GenerationSpec, *, lifecycle_id: str
    ) -> WorktreeContract:
        slug = leaf_id.lower()
        task = ContractTask(
            name=self.task_name,
            repo_name=self.repo_name,
            coordination_root=self.coord,
            workflow_kind="light-task",
            memory_mode=self.memory_mode,
            parent_task_name=self.task_name,
            parent_contract_path=self.series.contract_path,
        )
        mem_plan = (
            RepoBranchPlan(
                repo_path=self.memory,
                source_branch="ar/master",
                work_branch=f"ar/{slug}",
                base_commit=spec.memory_base,
            )
            if self.memory_mode == "external"
            else None
        )
        contract = default_contract(
            task,
            leaf=LeafIdentity(worktree_name=slug, leaf_id=leaf_id, lifecycle_id=lifecycle_id),
            code=RepoBranchPlan(
                repo_path=self.code,
                source_branch="ar/master",
                work_branch=f"ar/{slug}",
                base_commit=spec.code_base,
            ),
            memory=mem_plan,
        )
        if spec.landed:
            contract = replace(
                contract,
                human_review_status="approved",
                approved_for_commit=True,
                closeout_status="completed",
                code_commit=spec.code_landed,
                memory_content_commit=spec.memory_landed,
                integration_status="completed",
                integrated_code_commit=spec.code_landed,
                integrated_memory_content_commit=spec.memory_landed,
                sync_log=spec.sync_log,
                cleanup="pending",
            )
        else:
            contract = replace(contract, sync_log=spec.sync_log, cleanup="pending")
        return contract

    def publish_live_generation(
        self,
        leaf_id: str,
        spec: GenerationSpec,
        *,
        successor_from: WorktreeContract | None = None,
    ) -> WorktreeContract:
        """Publish a fresh or successor addressable enclosure generation for ``leaf_id``."""

        contract = self._build_leaf_contract(
            leaf_id, spec, lifecycle_id=self._next_lifecycle_id(leaf_id)
        )
        initial = replace(
            contract,
            human_review_status="pending-review",
            approved_for_commit=False,
            closeout_status="not-started",
            code_commit="",
            memory_content_commit="",
            integration_status="not-started",
            integrated_code_commit="",
            integrated_memory_content_commit="",
            sync_log=(),
            cleanup="pending",
        )
        initial_text = contract_publication_text(initial.contract_path, initial)
        if successor_from is None:
            publish_new_lifecycle_operation_location(initial, contract_text=initial_text)
        else:
            reserve_new_lifecycle_operation_location(
                initial,
                contract_text=initial_text,
                predecessor_contract=successor_from,
            )
            resume_new_lifecycle_operation_location(initial, contract_text=initial_text)
        write_contract(contract.contract_path, contract)
        self._write_integrate_journal(contract, spec)
        return load_contract(contract.contract_path)

    def _write_integrate_journal(self, contract: WorktreeContract, spec: GenerationSpec) -> None:
        journal = contract.worktree_group / ".lifecycle" / "integrate-operation.json"
        journal.parent.mkdir(parents=True, exist_ok=True)
        if spec.corrupt_integrate_json is not None:
            journal.write_text(spec.corrupt_integrate_json, encoding="utf-8")
            return
        if spec.integrate_authority is None:
            return
        c_src, c_cand, m_src, m_cand = spec.integrate_authority
        record = build_integrate_record(
            contract,
            code_source=c_src,
            code_candidate=c_cand,
            memory_source=m_src,
            memory_candidate=m_cand,
        )
        journal.write_text(record.model_dump_json(indent=2) + "\n", encoding="utf-8")

    def archive_generation(
        self,
        contract: WorktreeContract,
        *,
        operation: Literal["worktree_cleanup", "worktree_abandon"] = "worktree_cleanup",
        reopen_after: bool = False,
    ) -> tuple[WorktreeContract, LifecycleEnclosureLocator]:
        """Archive an addressable generation via production seam, remove worktree group."""

        if operation == "worktree_cleanup":
            res = terminal_archive_required_result(
                contract,
                operation="worktree_cleanup",
                arguments=TerminalWorktreeCleanupArguments(),
                dry_run=False,
            )
            target_cleanup = "completed"
        else:
            res = terminal_archive_required_result(
                contract,
                operation="worktree_abandon",
                arguments=TerminalWorktreeAbandonArguments(force=False),
                dry_run=False,
            )
            target_cleanup = "abandoned"
        assert res.returncode == 0, res.payload
        completed = amend_contract(contract, ContractCells(cleanup=target_cleanup))
        final_contract = _reopened_contract(completed) if reopen_after else completed
        write_contract(contract.contract_path, final_contract)
        if contract.worktree_group.exists():
            shutil.rmtree(contract.worktree_group)
        obs = inspect_lifecycle_operation_locator(self.coord, contract.contract_path)
        assert obs.state == "terminal-archived" and obs.locator is not None
        return load_contract(contract.contract_path), obs.locator

    def locator_path(self, leaf_id: str) -> Path:
        return lifecycle_operation_locator_path(
            self.coord,
            self.task_root / "enclosures" / leaf_id.lower() / "series-contract.md",
        )
