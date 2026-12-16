"""Shared temp-world and checkpoint fixtures for review-repair & scoped-repair tests."""

from __future__ import annotations

import hashlib
import json
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

from agents_remember.application.curation_pipeline.assembler import (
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
from agents_remember.application.curation_pipeline.stage0_prep import Stage0State
from agents_remember.application.curation_pipeline.stage1_card_repair import Stage1Result
from agents_remember.application.curation_pipeline.stage2_knowledge import Stage2Result
from agents_remember.cli.role_launch_receipts import _receipt_path
from agents_remember.cli.role_pipeline_seat import (
    GUIDED_PIPELINE_EXECUTION_KIND,
    pipeline_scratch_dir,
)
from agents_remember.kernel.agentic_settings import (
    CuratorProfileSettings,
    user_agentic_settings_path,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, RepositoryScope
from agents_remember.models.curation_pipeline import LLMCallRequest, LLMCallResult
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

    def __enter__(self) -> ScriptedBackend:
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        del exc_type, exc, traceback
        self.close()


def build_leaf_world(
    root: Path, *, max_rounds: int = 2
) -> tuple[McpRuntimeConfig, TaskDocumentRef, WorktreeContract, Path]:
    repo_root, mem_repo_root = root / "demo-repo", root / "memory-main"
    code_base = init_git_repo(repo_root, "src/app.py", "def run():\n    return 1\n")
    mem_base = init_git_repo(mem_repo_root, "INDEX.md", "# Index\n")
    coord = root / "coordination"
    coord.mkdir(parents=True, exist_ok=True)
    settings_file = user_agentic_settings_path()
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
    config = McpRuntimeConfig(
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
    init_git_repo(contract.code_worktree, "src/app.py", "def run():\n    return 2\n")
    assert contract.memory_worktree is not None
    mem_wt_base = init_git_repo(
        contract.memory_worktree,
        "knowledge/layout.json",
        json.dumps({"conversion": "1", "schema": "ar-memory-layout/v2"}, indent=2, sort_keys=True)
        + "\n",
    )
    (contract.memory_worktree / "INDEX.md").write_text("# Index\n", encoding="utf-8")
    (contract.memory_worktree / "onboarding" / "src").mkdir(parents=True, exist_ok=True)
    (contract.memory_worktree / "onboarding" / "src" / "app.py.md").write_text(
        "# app.py\n\n## Purpose\n\nRuns app.\n", encoding="utf-8"
    )
    (contract.memory_worktree / "onboarding" / "src" / "other.py.md").write_text(
        "# other.py\n\n## Purpose\n\nUntouched.\n", encoding="utf-8"
    )
    contract = default_contract(
        ctask,
        leaf=leaf_id,
        code=code_plan,
        memory=RepoBranchPlan(
            repo_path=mem_repo_root,
            source_branch="main",
            work_branch="ar/memory-01_leaf",
            base_commit=mem_wt_base,
        ),
    )
    contract.contract_path.parent.mkdir(parents=True, exist_ok=True)
    write_contract(contract.contract_path, contract)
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
            {"subject": "DPD-DOC111", "disposition": "no_impact", "reason": "initial"},
        ],
    )
    prov = ProvenanceLedger(
        items=[
            ProvenanceItem("entry", "ENT-AAA", "call-001", "stage2a_invariants", "sha-1"),
            ProvenanceItem("entry", "ENT-BBB", "call-001", "stage2a_invariants", "sha-1"),
            ProvenanceItem("history", "INV-AAA111", "call-001", "stage2a_invariants", "sha-1"),
            ProvenanceItem("history", "INV-BBB222", "call-001", "stage2a_invariants", "sha-1"),
            ProvenanceItem("history", "DPD-DOC111", "call-002", "stage2b_dependents", "sha-2"),
        ],
        baseline_dispositions={
            "INV-AAA111": "moved",
            "INV-BBB222": "no_impact",
            "DPD-DOC111": "no_impact",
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
        [ReviewFinding(findingId="MF-1", description="Fix onboarding/src/app.py.md")]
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


def write_repair_verdict_fixture(
    root: Path, ckpt_path: Path, code_tree: str, mem_tree: str, task_dir: Path
) -> tuple[Path, str]:
    verdict_md = root / "block-v.md"
    verdict_text = (
        "# Memory Review — Round 1\n\n**Verdict:** BLOCK\n"
        "- MF-1: Fix onboarding/src/app.py.md prose.\n"
        "- MF-2: Re-evaluate INV-AAA111 and defer DPD-DOC111 (OM-6).\n"
        "- MF-10: Closed check on INV-BBB222 and onboarding/src/other.py.md (must stay excluded).\n"
    )
    verdict_md.write_text(verdict_text, encoding="utf-8")
    verdict_md_sha = hashlib.sha256(verdict_text.encode("utf-8")).hexdigest()
    base_state = make_review_state(mem_tree, rounds=1, actionable=True)
    updated_rounds = [base_state.recordedRounds[0].model_copy(update={"verdictRef": "block-v.md"})]
    write_mem_state(
        task_dir,
        base_state.model_copy(
            update={
                "recordedRounds": updated_rounds,
                "remainingFindingIds": ["MF-1", "MF-2"],
                "baselineFindings": [
                    ReviewFinding(
                        findingId="MF-1", description="Fix onboarding/src/app.py.md prose."
                    ),
                    ReviewFinding(
                        findingId="MF-2",
                        description="Re-evaluate INV-AAA111 and defer DPD-DOC111 (OM-6).",
                    ),
                ],
            }
        ),
    )
    verdict_json = root / "round-2" / "repair_verdict.json"
    verdict_json.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {
            "schema": "ar-curation-repair-verdict/v1",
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
                {"findingId": "MF-1", "description": "Fix onboarding/src/app.py.md prose."},
                {
                    "findingId": "MF-2",
                    "description": "Re-evaluate INV-AAA111 and defer DPD-DOC111 (OM-6).",
                },
            ],
        }
    )
    verdict_json.write_text(payload, encoding="utf-8")
    return verdict_json, hashlib.sha256(payload.encode("utf-8")).hexdigest()


def build_full_repair_backend(*, include_bad_first_card: bool = False) -> ScriptedBackend:
    items: list[dict[str, Any]] = []
    if include_bad_first_card:
        items.append(
            {"items": [{"id": "onboarding/src/app.py.md", "action": "edit", "full_markdown": ""}]}
        )
    items.extend(
        [
            {
                "items": [
                    {
                        "id": "onboarding/src/app.py.md",
                        "action": "edit",
                        "full_markdown": "# app.py\n\n## Purpose\n\nRuns app returning 2.\n",
                    }
                ]
            },
            {
                "upsert_history": [
                    {
                        "subject": "DPD-DOC111",
                        "disposition": "deferred",
                        "reason": "OM-6 deferral recorded for untouched doc.",
                    }
                ],
                "request_fresh_rejudgment_subjects": [
                    {"subject": "INV-AAA111", "trigger": "reviewer_directed_changed"}
                ],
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
        ]
    )
    return ScriptedBackend(items)


def make_repair_receipt_fixture(
    root: Path,
    world: tuple[McpRuntimeConfig, TaskDocumentRef, WorktreeContract],
    verdict: tuple[Path, str],
    mem_tree: str,
) -> tuple[Path, Path, dict[str, Any], Any]:
    config, task_ref, contract = world
    verdict_json, verdict_sha = verdict
    rec_path = root / "coordination/role-executions/rep.json"
    rec_path.parent.mkdir(parents=True, exist_ok=True)
    report_path = root / "notes/reports/role-launch/cumul.md"
    base_rec: dict[str, Any] = {
        "schema": "ar-role-execution/v1",
        "requestId": str(uuid.uuid4()),
        "role": "curator",
        "agentId": str(uuid.uuid4()),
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
