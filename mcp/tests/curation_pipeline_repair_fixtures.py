"""Shared temp-world and checkpoint fixtures for review-repair & scoped-repair tests."""

from __future__ import annotations

import hashlib
import json
import subprocess
import uuid
from collections.abc import Generator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal, Self
from unittest.mock import patch

from _user_settings_guard import user_settings_path_for_write
from agents_remember.application.curation_pipeline import lease as curation_lease
from agents_remember.application.curation_pipeline import worktree_tx as wt_mod
from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.config import (
    HarnessAbort,
    PipelineARSettings,
    PipelineConfig,
)
from agents_remember.application.curation_pipeline.draft import (
    HandoffDraft,
    ProvenanceItem,
    ProvenanceLedger,
)
from agents_remember.application.curation_pipeline.post_mqc_checkpoint import (
    CheckpointBuildInputs,
    build_post_mqc_checkpoint,
    capture_live_tree,
    write_post_mqc_checkpoint,
)
from agents_remember.application.curation_pipeline.stage0.prep import Stage0State
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage2.knowledge import Stage2Result
from agents_remember.application.file_briefs.folder import WriteReport as BriefWriteReport
from agents_remember.application.memory_quality import controller as mq_controller
from agents_remember.cli.pipeline.process_control import pipeline_scratch_dir
from agents_remember.cli.pipeline.seat_store import GUIDED_PIPELINE_EXECUTION_KIND
from agents_remember.cli.role_launch_receipts import _receipt_path
from agents_remember.kernel.agentic_settings import (
    CuratorProfileSettings,
)
from agents_remember.kernel.coordination_context.models import StorageSettings
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, RepositoryScope
from agents_remember.models.curation_pipeline import LLMCallRequest, LLMCallResult, RepairDirective
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.models.knowledge_files.documents import file_sidecar_path
from agents_remember.models.role_launcher import RoleSelection
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks.document import TaskDocument
from agents_remember.tasks.route_review import ReviewFinding, ReviewRound, ReviewState
from agents_remember.tasks.store import write_task_doc
from agents_remember.worktrees.worktree_contract import (
    ContractTask,
    LeafIdentity,
    RepoBranchPlan,
    WorktreeContract,
    default_contract,
    write_contract,
)


def init_git_repo(path: Path, filename: str = "README.md", content: str = "init\n") -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    target = path / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", filename], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=path, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()


class ScriptedBackend:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.calls: list[LLMCallRequest] = []
        self.closed = False

    def prompt_budget(self, reserve_output_tokens: int | None = None) -> int:
        del reserve_output_tokens
        return 64_000

    @property
    def default_max_tokens(self) -> int:
        return 4_096

    @property
    def max_items_per_batch(self) -> int:
        return 8

    def profile_fingerprint(self) -> dict[str, Any]:
        return {"kind": "scripted", "model": "test-model"}

    def complete_json(self, request: LLMCallRequest) -> LLMCallResult:
        self.calls.append(request)
        payload = self._responses.pop(0) if self._responses else {}
        return LLMCallResult(
            ok=True,
            raw_text=json.dumps(payload),
            parsed_json=payload,
            json_valid=True,
            prompt_tokens=100,
            completion_tokens=50,
        )

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        del exc_type, exc, traceback
        self.close()


def _init_leaf_repos(repo_root: Path, mem_repo_root: Path) -> tuple[str, str]:
    code_base = init_git_repo(repo_root, "src/app.py", "def run():\n    return 1\n")
    init_git_repo(
        mem_repo_root,
        "knowledge/layout.json",
        json.dumps({"conversion": "1", "schema": "ar-memory-layout/v2"}, indent=2, sort_keys=True)
        + "\n",
    )
    (mem_repo_root / "INDEX.md").write_text("# Index\n", encoding="utf-8")
    subprocess.run(["git", "add", "INDEX.md"], cwd=mem_repo_root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add index"], cwd=mem_repo_root, check=True)
    mem_base = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=mem_repo_root, text=True
    ).strip()
    for repo_dir in (repo_root, mem_repo_root):
        subprocess.run(
            ["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=repo_dir, check=True
        )
        subprocess.run(
            ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
            cwd=repo_dir,
            check=True,
        )
        subprocess.run(
            ["git", "config", "agents-remember.defaultBranch", "main"], cwd=repo_dir, check=True
        )
    return code_base, mem_base


def _write_leaf_runtime_config(
    root: Path, coord: Path, repo_root: Path, mem_repo_root: Path, max_rounds: int
) -> McpRuntimeConfig:
    settings_file = user_settings_path_for_write()
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    settings_file.write_text(
        json.dumps({"orchestration": {"loops": {"defaults": {"maxRounds": max_rounds}}}}),
        encoding="utf-8",
    )
    cfg_path = root / "ar-config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "workspaceRoot": root.as_posix(),
                "coordinationRoot": coord.as_posix(),
                "transcriptRoot": (root / "transcripts").as_posix(),
                "repositories": {
                    "demo-repo": {
                        "path": repo_root.as_posix(),
                        "memoryRoot": mem_repo_root.as_posix(),
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return McpRuntimeConfig(
        config_path=cfg_path,
        workspace_root=root,
        coordination_root=coord,
        transcript_root=root / "transcripts",
        repositories={
            "demo-repo": RepositoryScope(
                repo_id="demo-repo", path=repo_root, memory_root=mem_repo_root
            )
        },
    )


def _seed_leaf_task_docs(coord: Path) -> Path:
    task_dir = coord / "tasks" / "demo-repo" / "261210_demo"
    task_dir.mkdir(parents=True, exist_ok=True)
    write_task_doc(
        task_dir,
        TaskDocument(
            id="261210-DM",
            kind="master",
            repo="demo-repo",
            slug="master",
            title="Demo Master",
            createdAt="2026-12-12T00:00:00Z",
        ),
    )
    write_task_doc(
        task_dir,
        TaskDocument(
            id="261210-DM-L1",
            kind="subTask",
            repo="demo-repo",
            slug="01_leaf",
            title="Demo Leaf",
            master="261210-DM",
            createdAt="2026-12-12T00:00:00Z",
        ),
    )
    return task_dir


def _materialize_leaf_worktrees(
    coord: Path, repo_root: Path, mem_repo_root: Path, code_base: str, mem_base: str
) -> WorktreeContract:
    ctask = ContractTask(
        coordination_root=coord,
        repo_name="demo-repo",
        name="261210_demo",
        workflow_kind="light-task",
        memory_mode="external",
    )
    leaf_id = LeafIdentity(worktree_name="01_leaf", leaf_id="261210-DM-L1", lifecycle_id="lc-1")
    code_plan = RepoBranchPlan(
        repo_path=repo_root, source_branch="main", work_branch="ar/01_leaf", base_commit=code_base
    )
    contract = default_contract(
        ctask,
        leaf=leaf_id,
        code=code_plan,
        memory=RepoBranchPlan(
            repo_path=mem_repo_root,
            source_branch="main",
            work_branch="ar/memory-01_leaf",
            base_commit=mem_base,
        ),
    )
    contract.code_worktree.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "worktree", "add", "-q", "-b", "ar/01_leaf", str(contract.code_worktree), "main"],
        cwd=repo_root,
        check=True,
    )
    (contract.code_worktree / "src" / "app.py").write_text(
        "def run():\n    return 2\n", encoding="utf-8"
    )
    assert contract.memory_worktree is not None
    subprocess.run(
        [
            "git",
            "worktree",
            "add",
            "-q",
            "-b",
            "ar/memory-01_leaf",
            str(contract.memory_worktree),
            "main",
        ],
        cwd=mem_repo_root,
        check=True,
    )
    (contract.memory_worktree / "onboarding" / "src").mkdir(parents=True, exist_ok=True)
    (contract.memory_worktree / "onboarding" / "src" / "app.py.md").write_text(
        "# app.py\n\n## Purpose\n\nRuns app.\n", encoding="utf-8"
    )
    (contract.memory_worktree / "onboarding" / "src" / "other.py.md").write_text(
        "# other.py\n\n## Purpose\n\nUntouched.\n", encoding="utf-8"
    )
    contract.contract_path.parent.mkdir(parents=True, exist_ok=True)
    write_contract(contract.contract_path, contract)
    return contract


def build_leaf_world(
    root: Path, *, max_rounds: int = 2
) -> tuple[McpRuntimeConfig, TaskDocumentRef, WorktreeContract, Path]:
    coord = root / "coordination"
    coord.mkdir(parents=True, exist_ok=True)
    repo_root = root / "demo-repo"
    mem_repo_root = coord / "memory-repos" / "ar-demo-repo"
    code_base, mem_base = _init_leaf_repos(repo_root, mem_repo_root)
    config = _write_leaf_runtime_config(root, coord, repo_root, mem_repo_root, max_rounds)
    task_dir = _seed_leaf_task_docs(coord)
    contract = _materialize_leaf_worktrees(coord, repo_root, mem_repo_root, code_base, mem_base)
    ref = TaskDocumentRef(repository="demo-repo", path="261210_demo/01_leaf.json")
    return config, ref, contract, task_dir


def sample_checkpoint(contract: WorktreeContract, out_dir: Path) -> tuple[Path, str, str]:
    assert contract.memory_worktree is not None
    code_tree = capture_live_tree(contract.code_worktree)
    mem_tree = capture_live_tree(contract.memory_worktree)
    stage0 = Stage0State(
        leaf_id="261210-DM-L1",
        task_doc_rel_str="261210_demo/01_leaf.json",
        base_commit=contract.code_base_commit or "",
        bundle={
            "invariantCatalog": {"INV-AAA111": {"id": "INV-AAA111", "statement": "run returns 2"}}
        },
        pass1_citation_fix={},
        file_diffs={"src/app.py": "@@ -1,2 +1,2 @@\n-    return 1\n+    return 2\n"},
        changed_files=["src/app.py"],
        verified_test_nodeids={"tests/test_app.py": ["tests/test_app.py::test_run"]},
    )
    stage1 = Stage1Result(
        edited_cards=["onboarding/src/app.py.md"],
        post_stage1_bundle={
            "invariantCatalog": {
                "INV-AAA111": {"id": "INV-AAA111", "statement": "run returns 2"},
                "INV-BBB222": {"id": "INV-BBB222", "statement": "other rule"},
            }
        },
    )
    stage2 = Stage2Result(
        invariant_outcomes={
            "INV-AAA111": {"disposition": "moved", "reason": "shifted lines"},
            "INV-BBB222": {"disposition": "no_impact", "reason": "untouched"},
        },
        stored_base_by_id={
            "INV-AAA111": {
                "id": "INV-AAA111",
                "statement": "run returns 2",
                "scope": {"applicability": "app", "conditions": [], "exclusions": []},
            },
            "INV-BBB222": {"id": "INV-BBB222", "statement": "other rule"},
        },
        same_file_entry_ids={"ENT-1"},
    )
    draft = HandoffDraft(
        entries=[
            {"id": "ENT-AAA", "invariant_id": "INV-AAA111", "text": "allowed entry"},
            {"id": "ENT-BBB", "invariant_id": "INV-BBB222", "text": "off-scope entry"},
        ],
        records=[],
        history=[
            {"subject": "INV-AAA111", "disposition": "moved", "reason": "shifted lines"},
            {"subject": "INV-BBB222", "disposition": "no_impact", "reason": "untouched"},
            {"subject": "DPD-222BBB", "disposition": "no_impact", "reason": "initial"},
        ],
    )
    prov = ProvenanceLedger(
        items=[
            ProvenanceItem("entry", "ENT-AAA", "call-001", "stage2a_invariants", "sha-1"),
            ProvenanceItem("entry", "ENT-BBB", "call-001", "stage2a_invariants", "sha-1"),
            ProvenanceItem("history", "INV-AAA111", "call-001", "stage2a_invariants", "sha-1"),
            ProvenanceItem("history", "INV-BBB222", "call-001", "stage2a_invariants", "sha-1"),
            ProvenanceItem("history", "DPD-222BBB", "call-002", "stage2b_dependents", "sha-2"),
        ],
        baseline_dispositions={
            "INV-AAA111": "moved",
            "INV-BBB222": "no_impact",
            "DPD-222BBB": "no_impact",
        },
    )
    ckpt = build_post_mqc_checkpoint(
        CheckpointBuildInputs(
            round_num=1,
            run_id="curate-r1",
            contract_path=contract.contract_path,
            code_root=contract.code_worktree,
            memory_root=contract.memory_worktree,
            stage0=stage0,
            stage1=stage1,
            stage2=stage2,
            draft=draft,
            provenance=prov,
            logged_call_ids=["call-001", "call-002"],
            code_tree_id=code_tree,
            memory_tree_id=mem_tree,
        )
    )
    return write_post_mqc_checkpoint(out_dir, ckpt), code_tree, mem_tree


def make_review_state(
    mem_tree: str,
    *,
    rounds: int = 1,
    actionable: bool = True,
    limit: int = 3,
    final_verdict: Literal["block", "pass", "pass-with-notes"] = "block",
) -> ReviewState:
    open_now = actionable and final_verdict == "block"
    recorded = [
        ReviewRound(
            round=idx,
            kind="memory",
            findingsRemain=open_now if idx == rounds else True,
            verdictRef="role-reports/reviewer/mem-r1-block.md",
            memoryTree=mem_tree,
            verdict=final_verdict if idx == rounds else "block",
        )
        for idx in range(1, rounds + 1)
    ]
    findings = (
        [
            ReviewFinding(
                findingId="MF-1",
                description="Fix onboarding/src/app.py.md",
                directives=[
                    RepairDirective(
                        action="edit_card",
                        target="onboarding/src/app.py.md",
                        reason="Fix onboarding/src/app.py.md prose.",
                    )
                ],
            )
        ]
        if actionable
        else []
    )
    return ReviewState(
        round=rounds,
        pending=False,
        limit=limit,
        candidateTree=mem_tree,
        baselineFindings=findings,
        remainingFindingIds=["MF-1"] if open_now else [],
        recordedRounds=recorded,
    )


def write_mem_state(task_dir: Path, state: ReviewState) -> None:
    doc = TaskDocument.model_validate(
        json.loads((task_dir / "01_leaf.json").read_text(encoding="utf-8"))
    )
    write_task_doc(task_dir, doc.model_copy(update={"memoryReviewState": state}))


def setup_block_auth_world(root: Path) -> tuple[Any, ...]:
    config, task_ref, contract, task_dir = build_leaf_world(root, max_rounds=3)
    req_id = uuid.uuid4()
    ckpt_path, code_tree, mem_tree = sample_checkpoint(
        contract, pipeline_scratch_dir(contract.worktree_group, req_id, 1)
    )
    sel = {
        "role": "curator",
        "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
        "taskDocumentRef": task_ref.model_dump(mode="json"),
    }
    rev_path = _receipt_path(config, RoleSelection.model_validate({**sel, "role": "reviewer"}))
    rev_path.parent.mkdir(parents=True, exist_ok=True)
    rev_path.write_text(
        json.dumps(
            {
                "schema": "ar-role-execution/v1",
                "requestId": str(uuid.uuid4()),
                "role": "reviewer",
                "selection": {**sel, "role": "reviewer"},
                "agentId": "rev-1",
                "status": "running",
            }
        ),
        encoding="utf-8",
    )
    report_path = root / "coordination" / "notes" / "reports" / "role-launch" / "cur-1.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("# Guided Curation Summary\n", encoding="utf-8")
    cur_path = _receipt_path(config, RoleSelection.model_validate(sel))
    cur_receipt = {
        "schema": "ar-role-execution/v1",
        "requestId": str(req_id),
        "role": "curator",
        "agentId": "cur-1",
        "selection": sel,
        "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
        "pipelineProfile": "LocalQwen",
        "pipelineLaunchSpec": {
            "profileName": "LocalQwen",
            "profileModel": "qwen3-32b",
            "contractPath": contract.contract_path.as_posix(),
            "worktreeGroup": contract.worktree_group.as_posix(),
        },
        "report": {"path": report_path.as_posix(), "canonicalPath": report_path.as_posix()},
        "status": "completed",
        "repairRound": 1,
        "heldStoreGeneration": 0,
        "pipelineOutcome": {
            "codeTree": code_tree,
            "memoryTree": mem_tree,
            "checkpointPath": ckpt_path.as_posix(),
        },
    }
    cur_path.write_text(json.dumps(cur_receipt), encoding="utf-8")
    verdict_file = contract.worktree_group / "role-reports" / "reviewer" / "mem-r1-block.md"
    verdict_file.parent.mkdir(parents=True, exist_ok=True)
    verdict_file.write_text(
        "# Memory Review — Round 1\n\n**Verdict:** BLOCK\n- MF-1: fix onboarding/src/app.py.md\n",
        encoding="utf-8",
    )
    return config, task_dir, cur_path, cur_receipt, mem_tree, verdict_file, report_path


def build_paseo_impact_fixture(root: Path) -> tuple[Path, dict[str, RepositoryScope]]:
    """Build an isolated memory fixture anchoring INV-ZKEF8F + FAM-QDEPNF to pin & exclusion files."""
    code_dir, mem_dir = root / "repo", root / "memory"
    pin_rel = "mcp/src/agents_remember/package_data/paseo_host/contract.json"
    excl_rel = "mcp/src/agents_remember/application/agent_binding.py"
    init_git_repo(code_dir, pin_rel, '{"package":"@getpaseo/cli","version":"0.17.4"}\n')
    (code_dir / excl_rel).parent.mkdir(parents=True, exist_ok=True)
    (code_dir / excl_rel).write_text(
        "def launch_server_exclusion():\n    return None\n", encoding="utf-8"
    )
    subprocess.run(["git", "add", excl_rel], cwd=code_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "add binding"], cwd=code_dir, check=True)
    init_git_repo(
        mem_dir, "knowledge/layout.json", '{"conversion":"1","schema":"ar-memory-layout/v2"}\n'
    )
    fam_path = mem_dir / "knowledge/families/FAM-QDEPNF-per-launch-tool-policy.json"
    inv_path = mem_dir / "knowledge/invariants/INV-ZKEF8F-paseo-0174-revisit.json"
    fam_path.parent.mkdir(parents=True, exist_ok=True)
    inv_path.parent.mkdir(parents=True, exist_ok=True)
    fam_path.write_text(
        canonical_text(
            {
                "schema": "ar-family/v1",
                "id": "FAM-QDEPNF",
                "revision": 2,
                "status": "accepted",
                "title": "Truthful per-launch product-tool policy",
                "guarantee": "Claude-only exclusion on Paseo 0.17.4; revisit on pin or exclusion change.",
                "members": ["INV-ZKEF8F"],
                "routes": [
                    "mcp/src/agents_remember/application",
                    "mcp/src/agents_remember/package_data/paseo_host",
                ],
                "admission": "legacy-unassessed",
                "origin": {"task": "261210-DM", "leaf": "261210-DM-L1"},
            }
        ),
        encoding="utf-8",
    )
    inv_path.write_text(
        canonical_text(
            {
                "schema": "ar-invariant/v1",
                "id": "INV-ZKEF8F",
                "revision": 2,
                "status": "accepted",
                "statement": "host_seat curation is Claude-only on pinned @getpaseo/cli 0.17.4; re-check Codex/ACP/Pi when Paseo pin or exclusion changes.",
                "applicability": "Paseo 0.17.4 host_seat exclusion",
                "conditions": ["Pinned to @getpaseo/cli 0.17.4"],
                "exclusions": [],
                "supersedes": [],
                "admission": "legacy-unassessed",
                "origin": {"task": "261210-DM", "leaf": "261210-DM-L1"},
            }
        ),
        encoding="utf-8",
    )
    for idx, (rel, locator) in enumerate(
        [
            (pin_rel, {"kind": "line_range", "start": 1, "end": 1}),
            (excl_rel, {"kind": "symbol", "name": "launch_server_exclusion"}),
        ],
        start=1,
    ):
        raw_bytes = (code_dir / rel).read_bytes()
        blob = subprocess.check_output(["git", "hash-object", rel], cwd=code_dir, text=True).strip()
        sc_path = mem_dir / file_sidecar_path(rel)
        sc_path.parent.mkdir(parents=True, exist_ok=True)
        sc_path.write_text(
            canonical_text(
                {
                    "schema": "ar-onboarding-file/v1",
                    "path": rel,
                    "references": {},
                    "realizes": [
                        {
                            "id": f"RLZ-PAS00{idx}",
                            "invariant": "INV-ZKEF8F",
                            "role": "primary-authority",
                            "rationale": "Anchors Paseo 0.17.4 revisit trigger.",
                            "anchor": {
                                "blob": blob,
                                "content": f"sha256:{hashlib.sha256(raw_bytes).hexdigest()}",
                                "locator": locator,
                            },
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
    repos = {
        "agents-remember": RepositoryScope(
            repo_id="agents-remember", path=code_dir, memory_root=mem_dir
        )
    }
    return mem_dir, repos


def _build_repair_verdict_payload(
    ckpt_path: Path,
    trees: tuple[str, str],
    verdict_md: Path,
    verdict_text: str,
    dirs: tuple[list[RepairDirective], list[RepairDirective]],
) -> str:
    code_tree, mem_tree = trees
    mf1_dirs, mf2_dirs = dirs
    ckpt_doc = json.loads(ckpt_path.read_text(encoding="utf-8"))
    verdict_md_sha = hashlib.sha256(verdict_text.encode("utf-8")).hexdigest()
    return json.dumps(
        {
            "schema": "ar-curation-repair-verdict/v1",
            "leafId": str(ckpt_doc.get("leafId") or ""),
            "contractPath": str(ckpt_doc.get("contractPath") or ""),
            "receiptRequestId": str(ckpt_doc.get("receiptRequestId") or ""),
            "receiptAgentId": str(ckpt_doc.get("receiptAgentId") or ""),
            "reviewRound": 1,
            "repairRound": 2,
            "expectedMemoryTree": mem_tree,
            "expectedCodeTree": code_tree,
            "checkpointPath": ckpt_path.as_posix(),
            "verdictRef": "block-v.md",
            "verdictFilePath": verdict_md.as_posix(),
            "verdictFileSha256": verdict_md_sha,
            "verdictFileText": verdict_text,
            "remainingFindingIds": ["MF-1", "MF-2"],
            "allSealedFindingIds": ["MF-1", "MF-2", "MF-10"],
            "sealedFindings": [
                {
                    "findingId": "MF-1",
                    "description": "Fix onboarding/src/app.py.md prose.",
                    "directives": [d.model_dump(mode="json") for d in mf1_dirs],
                },
                {
                    "findingId": "MF-2",
                    "description": "Re-evaluate INV-AAA111 and defer DPD-222BBB (OM-6).",
                    "directives": [d.model_dump(mode="json") for d in mf2_dirs],
                },
            ],
        }
    )


def write_repair_verdict_fixture(
    root: Path, ckpt_path: Path, code_tree: str, mem_tree: str, task_dir: Path
) -> tuple[Path, str]:
    verdict_md = root / "block-v.md"
    verdict_text = (
        "# Memory Review — Round 1\n\n**Verdict:** BLOCK\n"
        "- MF-1: Fix onboarding/src/app.py.md prose.\n"
        "- MF-2: Re-evaluate INV-AAA111 and defer DPD-222BBB (OM-6).\n"
        "- MF-10: Closed check on INV-BBB222 and onboarding/src/other.py.md (must stay excluded).\n"
    )
    verdict_md.write_text(verdict_text, encoding="utf-8")
    base_state = make_review_state(mem_tree, rounds=1, actionable=True)
    updated_rounds = [base_state.recordedRounds[0].model_copy(update={"verdictRef": "block-v.md"})]
    mf1_dirs = [
        RepairDirective(
            action="edit_card",
            target="onboarding/src/app.py.md",
            reason="Fix onboarding/src/app.py.md prose.",
        )
    ]
    mf2_dirs = [
        RepairDirective(
            action="rejudge_invariant", target="INV-AAA111", reason="Re-evaluate INV-AAA111."
        ),
        RepairDirective(
            action="update_record", target="DPD-222BBB", reason="Defer DPD-222BBB (OM-6)."
        ),
    ]
    write_mem_state(
        task_dir,
        base_state.model_copy(
            update={
                "recordedRounds": updated_rounds,
                "remainingFindingIds": ["MF-1", "MF-2"],
                "baselineFindings": [
                    ReviewFinding(
                        findingId="MF-1",
                        description="Fix onboarding/src/app.py.md prose.",
                        directives=mf1_dirs,
                    ),
                    ReviewFinding(
                        findingId="MF-2",
                        description="Re-evaluate INV-AAA111 and defer DPD-222BBB (OM-6).",
                        directives=mf2_dirs,
                    ),
                ],
            }
        ),
    )
    verdict_json = root / "round-2" / "repair_verdict.json"
    verdict_json.parent.mkdir(parents=True, exist_ok=True)
    payload = _build_repair_verdict_payload(
        ckpt_path, (code_tree, mem_tree), verdict_md, verdict_text, (mf1_dirs, mf2_dirs)
    )
    verdict_json.write_text(payload, encoding="utf-8")
    return verdict_json, hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_full_repair_backend(*, include_bad_first_card: bool = False) -> ScriptedBackend:
    items: list[dict[str, Any]] = []
    if include_bad_first_card:
        items.append(
            {
                "items": [
                    {
                        "card": "onboarding/src/app.py.md",
                        "action": "delete",
                        "summary": "invalid delete when edit_card requested",
                    }
                ]
            }
        )
    items.extend(
        [
            {
                "items": [
                    {
                        "card": "onboarding/src/app.py.md",
                        "action": "update",
                        "summary": "Update Purpose for return 2.",
                        "section_edits": [
                            {
                                "heading": "## Purpose",
                                "operation": "replace",
                                "body": "Runs app returning 2.",
                            }
                        ],
                    }
                ]
            },
            {
                "items": [
                    {
                        "id": "INV-AAA111",
                        "disposition": "changed",
                        "effect": "clarify",
                        "diff_quote": "return 2",
                        "record_quote": "run returns 2",
                        "reasoning": "Return value changed from 1 to 2.",
                        "entries": [],
                        "records": [],
                        "history_row": {
                            "subject": "INV-AAA111",
                            "disposition": "changed",
                            "effect": "clarify",
                            "reason": "Rejudged per MF-2.",
                        },
                    }
                ]
            },
            {
                "upsert_records": [
                    {
                        "key": "DPD-222BBB",
                        "kind": "dependent",
                        "id": "DPD-222BBB",
                        "fields": {"title": "Untouched doc deferral"},
                    }
                ],
                "upsert_history": [
                    {
                        "subject": "DPD-222BBB",
                        "disposition": "deferred",
                        "reason": "OM-6 deferral recorded for untouched doc.",
                    }
                ],
            },
        ]
    )
    return ScriptedBackend(items)


def _bind_repair_receipt_ids(verdict_json: Path, verdict_sha: str) -> tuple[str, str, str]:
    vdoc = json.loads(verdict_json.read_text(encoding="utf-8"))
    req_id = str(vdoc.get("receiptRequestId") or "").strip() or str(uuid.uuid4())
    agent_id = str(vdoc.get("receiptAgentId") or "").strip() or str(uuid.uuid4())
    if vdoc.get("receiptRequestId") != req_id or vdoc.get("receiptAgentId") != agent_id:
        vdoc["receiptRequestId"], vdoc["receiptAgentId"] = req_id, agent_id
        raw = json.dumps(vdoc)
        verdict_json.write_text(raw, encoding="utf-8")
        verdict_sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        ckpt_p = Path(str(vdoc.get("checkpointPath") or ""))
        if ckpt_p.is_file():
            cdoc = json.loads(ckpt_p.read_text(encoding="utf-8"))
            cdoc["receiptRequestId"], cdoc["receiptAgentId"] = req_id, agent_id
            ckpt_p.write_text(json.dumps(cdoc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return req_id, agent_id, verdict_sha


def make_repair_receipt_fixture(
    root: Path,
    world: tuple[McpRuntimeConfig, TaskDocumentRef, WorktreeContract],
    verdict: tuple[Path, str],
    mem_tree: str,
) -> tuple[Path, Path, dict[str, Any], Any]:
    config, task_ref, contract = world
    verdict_json, verdict_sha = verdict
    req_id, agent_id, verdict_sha = _bind_repair_receipt_ids(verdict_json, verdict_sha)
    rec_path = root / "coordination/role-executions/rep.json"
    rec_path.parent.mkdir(parents=True, exist_ok=True)
    report_path = root / "notes/reports/role-launch/cumul.md"
    base_rec: dict[str, Any] = {
        "schema": "ar-role-execution/v1",
        "requestId": req_id,
        "role": "curator",
        "agentId": agent_id,
        "selection": {
            "role": "curator",
            "masterDocumentRef": {"repository": "demo-repo", "path": "261210_demo/task.json"},
            "taskDocumentRef": task_ref.model_dump(mode="json"),
        },
        "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
        "pipelineProfile": "LocalQwen",
        "pipelineLaunchSpec": {
            "profileName": "LocalQwen",
            "profileKind": "openai_compatible",
            "profileTarget": "http://127.0.0.1:8080/v1",
            "profileModel": "qwen3-32b",
            "configPath": config.config_path.as_posix(),
            "contractPath": contract.contract_path.as_posix(),
            "worktreeGroup": contract.worktree_group.as_posix(),
            "coordinationRoot": config.coordination_root.as_posix(),
            "repoId": "demo-repo",
            "leafId": "261210-DM-L1",
        },
        "status": "running",
        "repairRound": 2,
        "repairVerdictPath": verdict_json.as_posix(),
        "repairVerdictSha256": verdict_sha,
        "heldStoreGeneration": 0,
        "report": {"path": report_path.as_posix(), "canonicalPath": report_path.as_posix()},
        "pipelineOutcome": {
            "status": "completed",
            "stopReason": "completed",
            "memoryTree": mem_tree,
        },
    }
    settings_stub = SimpleNamespace(
        curator_pipeline=SimpleNamespace(
            profiles={
                "LocalQwen": CuratorProfileSettings(
                    kind="openai_compatible",
                    base_url="http://127.0.0.1:8080/v1",
                    model="qwen3-32b",
                    max_context=32768,
                    max_tokens=4096,
                )
            }
        )
    )
    return rec_path, report_path, base_rec, settings_stub


@dataclass(frozen=True, slots=True)
class TxWorld:
    root: Path
    contract: WorktreeContract
    cfg: PipelineConfig
    coord: Path
    scratch_parent: Path
    tx_cfg: wt_mod.TransactionConfig

    @property
    def live_mem(self) -> Path:
        assert self.contract.memory_worktree is not None
        return self.contract.memory_worktree

    def sb(self, tx: wt_mod.MemoryTransaction) -> InProcessARBridge:
        cfg = replace(self.cfg, memory_root=tx.active_memory_root)
        return InProcessARBridge(cfg, transaction=tx)


def write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def write_json(path: Path, obj: Any) -> Path:
    return write_text(path, json.dumps(obj) + "\n")


def git_cmd(repo: Path, *args: str) -> str:
    env = {"PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(repo), "GIT_CONFIG_NOSYSTEM": "1"}
    proc = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=False, env=env
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed in {repo}: {proc.stderr}")
    return proc.stdout.strip()


def init_git_files(repo: Path, files: Mapping[str, str]) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    for cmd in (
        ("init", "-q", "-b", "main"),
        ("config", "user.name", "fx"),
        ("config", "user.email", "f@x.invalid"),
    ):
        git_cmd(repo, *cmd)
    for rel, content in files.items():
        write_text(repo / rel, content)
    git_cmd(repo, "add", "-A")
    git_cmd(repo, "commit", "-qm", "base")


def wt_paths(repo: Path) -> list[str]:
    lns = git_cmd(repo, "worktree", "list", "--porcelain").splitlines()
    return [ln[9:].strip() for ln in lns if ln.startswith("worktree ")]


def dir_map(root: Path) -> dict[str, bytes]:
    if not root.is_dir():
        return {}
    items = ((p.relative_to(root).as_posix(), p) for p in sorted(root.rglob("*")) if p.is_file())
    return {r: p.read_bytes() for r, p in items if r != ".git" and not r.startswith(".git/")}


def live_surface(c: WorktreeContract) -> dict[str, Any]:
    assert c.memory_worktree is not None
    m, wg, tr = c.memory_worktree, c.worktree_group, c.task_root
    return {
        "t": wt_mod.capture_memory_tree(m),
        "f": dir_map(m),
        "b": dir_map(m / "briefs"),
        "r": dir_map(wg / "reports"),
        "nr": dir_map(tr / "notes/reports"),
    }


def make_briefs_hook(calls: list[tuple[str, ...]], prob: str | None = None) -> Any:
    def _fn(_m: Path, _c: Path, _cr: Path, paths: Any, before: Any = None) -> BriefWriteReport:
        del before
        calls.append(tuple(sorted(paths)))
        return BriefWriteReport(
            1, 0, 0, 1, 0.01, written_paths=("briefs/src/app.py.md",), problem=prob
        )

    return _fn


def make_leaf_cfg(
    c: WorktreeContract, cp: Path, coord: Path, out: Path, **kw: Any
) -> PipelineConfig:
    assert c.memory_worktree is not None
    return PipelineConfig(
        c.contract_path,
        c.code_worktree,
        c.memory_worktree,
        out,
        cp,
        PipelineARSettings("demo-repo", coord),
        **kw,
    )


def build_tx_world(root: Path) -> TxWorld:
    config, _ref, ct, td = build_leaf_world(root)
    assert ct.memory_worktree is not None and ct.memory_repo_path is not None
    coord, mr, mw = config.coordination_root, ct.memory_repo_path, ct.memory_worktree
    write_text(td / "task.md", "# Task\n")
    app_sc = dict(schema="ar-onboarding-file/v1", path="src/app.py", references={}, realizes=[])
    seeds = {
        ".gitignore": "briefs/\nonboarding/**/overview.index.json\n",
        "onboarding/overview.md": "# Root\n",
        "onboarding/src/app.py.md": "# app.py\n\n## Role\n\nRuns app.\n",
        "onboarding/src/app.py.json": canonical_text(app_sc),
        "onboarding/src/other.py.md": "# other.py\n\n## Role\n\nUntouched.\n",
    }
    for rel, text in seeds.items():
        write_text(mr / rel, text)
    git_cmd(mr, "add", "-A")
    git_cmd(mr, "commit", "-qm", f"seed base\n\nCode-Commit: {ct.code_base_commit}")
    base = git_cmd(mr, "rev-parse", "HEAD")
    git_cmd(mr, "update-ref", "refs/remotes/origin/main", base)
    git_cmd(mw, "reset", "--hard", "-q", base)
    git_cmd(mw, "clean", "-fd", "-q")
    ct = replace(ct, memory_base_commit=base)
    write_contract(ct.contract_path, ct)
    write_text(
        ct.code_worktree / "src/app.py",
        "def run():\n    return 2\n\n\ndef extra():\n    return 'ok'\n",
    )
    (ct.worktree_group / "reports").mkdir(parents=True, exist_ok=True)
    (td / "notes/reports").mkdir(parents=True, exist_ok=True)
    cfg = make_leaf_cfg(ct, config.config_path, coord, root / "out")
    sp = root / "tx-scratches"
    tcfg = wt_mod.TransactionConfig(mw, ct.code_worktree, coord, contract=ct, scratch_parent=sp)
    return TxWorld(root, ct, cfg, coord, sp, tcfg)


class SingleBatchBackend(ScriptedBackend):
    def __init__(self, responses: list[dict[str, Any]], on_call: Any = None) -> None:
        super().__init__(responses)
        self._on_call = on_call

    @property
    def max_items_per_batch(self) -> int:
        return 1

    def complete_json(self, request: Any) -> Any:
        if self._on_call is not None:
            self._on_call(len(self.calls))
        return super().complete_json(request)


_BRIDGE_ALIASES = {
    "cite": "citation_fix",
    "wh": "write_handoff",
    "mqc": "memory_quality_check",
    "coh": "curator_coherence",
    "kic": "knowledge_integrity_check",
}


def kic_ok(rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    v = list(rows or ())
    return dict(ok=True, state="reported", refusalCount=0, reportCount=len(v), violations=v)


def coh_seq(cand: Path, dig: str = "dig-1") -> list[dict[str, Any]]:
    prep = {
        "ok": True,
        "state": "prepared",
        "preparedBindingDigest": dig,
        "candidatesPath": cand.as_posix(),
        "candidateCount": 0,
    }
    return [
        prep,
        {"ok": True, "state": "published"},
        {"ok": True, "state": "valid", "closeoutReady": True},
    ]


@contextmanager
def patch_bridge(**routes: Any) -> Generator[None]:
    ri = routes.pop("route_index", True)
    with ExitStack() as st:
        if ri:
            st.enter_context(
                patch.object(InProcessARBridge, "route_index_refresh", return_value={"ok": True})
            )
        for k, val in routes.items():
            if val is None:
                continue
            kw: dict[str, Any] = (
                {"new": val}
                if callable(val)
                else ({"side_effect": val} if isinstance(val, list) else {"return_value": val})
            )
            st.enter_context(patch.object(InProcessARBridge, _BRIDGE_ALIASES.get(k, k), **kw))
        yield


def entities_doc(ev: str) -> str:
    return (
        "# Entities\n\n## Entity Inventory\n\n| Entity | Summary |\n| --- | --- |\n| E1 | Demo |\n\n"
        "## Entity Fingerprints\n\n| Entity | Algorithm | Fingerprint | Evidence Paths |\n"
        f"| --- | --- | --- | --- |\n| `E1` | `git-blob-set-v1` | `sha256:aaa` | `{ev}` |\n"
    )


def make_r1_fake_stages_body(leaf_id: str, app_md: str) -> Any:
    def _fbody(senv: Any) -> tuple[Any, Any, Any, Any]:
        write_text(senv.cfg.memory_root / app_md, "# r1 edit\n")
        for k in ("stage1_cards", "stage2_knowledge", "stage3_publish"):
            senv.phases[k] = {}
        ns = SimpleNamespace
        s0 = ns(
            leaf_id=leaf_id,
            r80_7_relocated_cards=[],
            task_doc_rel_str="t.json",
            base_commit="abc",
            bundle={},
            pass1_citation_fix={},
            file_diffs={},
            changed_files=[],
            verified_test_nodeids={},
        )
        s1 = ns(edited_cards=[app_md], created_cards=[], deleted_cards=[], post_stage1_bundle={})
        s2 = ns(
            invariant_outcomes={},
            family_outcomes={},
            stored_base_by_id={},
            same_file_entry_ids=set(),
        )
        s3 = ns(
            writer_repair_rounds=0,
            mqc_repair_rounds=0,
            coherence_candidates=0,
            coherence_judgments=0,
        )
        return s0, s1, s2, s3

    return _fbody


def make_route_index_world(root: Path) -> tuple[Path, Path, wt_mod.TransactionConfig, Any]:
    code, mem = root / "code", root / "memory"
    init_git_files(code, {"README.md": "# test\n"})
    init_git_files(
        mem,
        {
            "onboarding/overview.md": "# Root\n",
            ".gitignore": "onboarding/**/overview.index.json\n",
        },
    )
    ss = StorageSettings()

    def _ri(m: Path, fn: Any = mq_controller.build_route_indexes) -> Any:
        return fn(
            code_root=code, onboarding_root=m / "onboarding", repository="fixture", storage=ss
        )

    return code, mem, wt_mod.TransactionConfig(mem, code, root / "coord"), _ri


def _make_probe_copy_hook(mem: Path, sc: str, orig: Any) -> Any:
    def _cp(dst: Path, data: bytes, mode: int = 0o644) -> None:
        if dst.name == "001.md" and sc == "second_write":
            raise OSError("disk full")
        if dst.name == "000.md":
            if sc == "sigterm":
                curation_lease._SIGTERM_STATE.handle(15, None)
            elif sc == "external":
                write_text(mem / "001.md", "external")
            elif sc == "same_file":
                write_text(dst, "external")
        orig(dst, data, mode)

    return _cp


def run_tx_probe(
    root: Path, mem: Path, n: int, sc: str
) -> tuple[str, int, str, str, list[str], int, int]:
    for i in range(n):
        write_text(mem / f"{i:03}.md", "base")
    calls: list[str] = []

    def _fin() -> dict[str, Any]:
        calls.append("mqc")
        return {"ok": False, "blockingCount": 1} if sc == "mqc" else {"ok": True}

    copy_hook = _make_probe_copy_hook(mem, sc, wt_mod._write_candidate_bytes)
    out, cfg = "completed", wt_mod.TransactionConfig(mem, root / "code", root / "coord")
    try:
        with (
            wt_mod.MemoryTransaction(cfg) as tx,
            curation_lease.sigterm_guard(),
            patch.object(wt_mod, "_write_candidate_bytes", copy_hook),
        ):
            for i in range(n):
                write_text(tx.active_memory_root / f"{i:03}.md", "candidate")
            wt_mod.Publisher().promote_and_finalize(tx, refresh_briefs=False, run_live_mqc=_fin)
    except (OSError, HarnessAbort, curation_lease.TerminationRequested) as err:
        out = type(err).__name__
    prom = sum(p.read_text(encoding="utf-8") == "candidate" for p in mem.glob("*.md"))
    left = len(list((root / "coord/temp/curation-tx").iterdir()))
    tmps = len(list(mem.glob("*.tx-tmp")))
    return (
        out,
        prom,
        (mem / "000.md").read_text(encoding="utf-8"),
        (mem / "001.md").read_text(encoding="utf-8"),
        calls,
        left,
        tmps,
    )
