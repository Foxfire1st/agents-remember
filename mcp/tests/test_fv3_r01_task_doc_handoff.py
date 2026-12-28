"""Acceptance tests for typed TaskDocument/ReviewRound assumption handoff, MCP guards, intake, and Stage 2."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import anyio
import pytest
from agents_remember.application.curation_pipeline.prompts import build_stage3_repair_prompt
from agents_remember.application.curation_pipeline.stage2 import dtos as stage2_dtos
from agents_remember.application.knowledge_gate.memo import memo_key
from agents_remember.application.knowledge_worklist.leaf import CandidateTrees
from agents_remember.application.task_docs.task_doc_route_review import _route_payload
from agents_remember.application.task_docs.task_doc_tools import (
    TaskDocEdit,
    TaskDocError,
    TaskDocTarget,
    task_doc_tool,
)
from agents_remember.cli.pipeline.intake import (
    validate_canonical_code_pass_state,
    verify_code_pass_evidence,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, RepositoryScope
from agents_remember.mcp.registration.tasks import register_task_tools
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.models.knowledge_files.assumptions import (
    ProducerAssumptionEntry,
    assumption_account_state,
    compute_assertion_digest,
)
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks import TaskDocument, read_task_doc, write_task_doc
from agents_remember.tasks.document_field_effects import (
    TASK_DOCUMENT_FIELD_EFFECTS,
    TaskDocumentFieldEffect,
    TaskDocumentMutationClass,
    classify_task_document_mutation,
    validate_task_document_field_effects,
)
from agents_remember.tasks.route_review import ReviewRound
from agents_remember.worktrees.review_history import ReviewHistoryError, record_task_review
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract
from mcp.server.mcpserver import MCPServer

from mcp import Client


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return proc.stdout.strip()


def _init_git(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")


def _build_handoff_leaf(
    tmp_path: Path,
) -> tuple[McpRuntimeConfig, WorktreeContract, Path, Path, Path]:
    coord, code = tmp_path / "coord", tmp_path / "code"
    mem = coord / "memory-repos" / "ar-agents-remember"
    _init_git(code)
    _init_git(mem)
    (code / "pkg").mkdir(parents=True)
    (code / "pkg" / "guard.py").write_text(
        "def check(x: int) -> bool:\n    return x > 0\n", "utf-8"
    )
    _git(code, "add", "-A")
    _git(code, "commit", "-q", "-m", "code base")
    code_base = _git(code, "rev-parse", "HEAD")

    (mem / "knowledge").mkdir(parents=True)
    (mem / "onboarding").mkdir(parents=True)
    (mem / "knowledge" / "layout.json").write_text(
        canonical_text({"schema": "ar-memory-layout/v2", "conversion": "1"}), "utf-8"
    )
    (mem / "onboarding" / "overview.md").write_text("# Overview\n\nRepo overview.\n", "utf-8")
    _git(mem, "add", "-A")
    _git(mem, "commit", "-q", "-m", f"mem base\n\nCode-Commit: {code_base}")
    mem_base = _git(mem, "rev-parse", "HEAD")

    settings_path = tmp_path / "settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "coordinationRoot": str(coord),
                "workspaceRoot": str(tmp_path),
                "transcriptRoot": str(tmp_path / "transcripts"),
                "repositories": {"agents-remember": {"path": str(code), "memoryRoot": str(mem)}},
            }
        ),
        encoding="utf-8",
    )
    config = McpRuntimeConfig(
        config_path=settings_path,
        coordination_root=coord,
        workspace_root=tmp_path,
        transcript_root=tmp_path / "transcripts",
        repositories={
            "agents-remember": RepositoryScope(
                repo_id="agents-remember", path=code, memory_root=mem
            )
        },
    )
    task_root = coord / "tasks" / "agents-remember" / "261222_fv3"
    write_task_doc(
        task_root,
        TaskDocument.model_validate(
            {
                "id": "261222-FV3",
                "slug": "task",
                "title": "FV3 Series",
                "kind": "master",
                "repo": "agents-remember",
                "type": "Master (Code)",
                "createdAt": "2026-12-22T15:00",
                "sections": [{"kind": "subTasks", "heading": "Sub-tasks"}],
            }
        ),
    )
    task_doc_tool(
        config,
        TaskDocTarget(repo_id="agents-remember", task_name="261222_fv3"),
        operation="create",
        edit=TaskDocEdit(
            fields={
                "id": "261222-FV3-L1",
                "slug": "01_assumptions",
                "title": "Attributable Assumptions",
                "kind": "subTask",
                "repo": "agents-remember",
                "type": "Code",
                "createdAt": "2026-12-22T15:00",
            }
        ),
    )
    leaf_json = task_root / "01_assumptions.json"
    encl = task_root / "enclosures" / "261222-fv3-l1"
    encl.mkdir(parents=True)
    contract_path = encl / "series-contract.md"
    contract_path.write_text(
        "---\nschema: ar-series-contract/v1\nschemaVersion: 1.0\nkind: leaf\n"
        "task_id: 261222-FV3\ntask_name: 261222_fv3\nrepo_name: agents-remember\n"
        "workflow_kind: light-task\nmemory_mode: external\ncoordination:\n"
        f"  root: {coord}\n  task_root: {task_root}\n  series_contract_path: {contract_path}\n"
        f"  task_artifact: {task_root / 'task.md'}\n  worktree_group: {tmp_path}\n"
        "  leaf_id: 261222-FV3-L1\ncode:\n"
        f"  repo_path: {code}\n  source_branch: main\n  work_branch: main\n"
        f"  base_commit: {code_base}\n  worktree: {code}\nlifecycle:\n  id: fv3-lifecycle\n"
        f"memory:\n  mode: external\n  repo_path: {mem}\n  source_branch: main\n"
        f"  work_branch: main\n  base_commit: {mem_base}\n  worktree: {mem}\n"
        f"  ledger: {mem / 'memory.md'}\nhuman_review:\n  status: pending-review\n"
        "  approved_for_commit: no\ncloseout:\n  status: not-started\n---\n",
        encoding="utf-8",
    )
    return config, load_contract(contract_path), leaf_json, code, mem


def _exercise_mcp_review_assumptions(
    config: McpRuntimeConfig, verdict_rel: str, d1: str
) -> tuple[Any, Any, Any]:
    server: MCPServer[Any] = MCPServer("test")
    register_task_tools(server, config)

    async def exercise_mcp() -> tuple[Any, Any, Any]:
        async with Client(server) as client:
            base = {
                "repo_id": "agents-remember",
                "task_name": "261222_fv3",
                "slug": "01_assumptions",
            }
            await client.call_tool("task_doc", {**base, "operation": "begin_review"})
            bad_ref = await client.call_tool(
                "task_doc",
                {
                    **base,
                    "operation": "record_review",
                    "review": {
                        "reviewKind": "code",
                        "verdict": "pass",
                        "verdictRef": verdict_rel,
                        "producerChecksConfirmed": True,
                        "assumptions": {
                            "entries": [
                                {
                                    "key": "r1",
                                    "proposition": "Checked",
                                    "basis": "Saw secret",
                                    "ref": {"path": ".ssh/id_rsa"},
                                }
                            ]
                        },
                    },
                },
            )
            bad_mem = await client.call_tool(
                "task_doc",
                {
                    **base,
                    "operation": "record_review",
                    "review": {
                        "reviewKind": "memory",
                        "verdict": "pass",
                        "verdictRef": verdict_rel,
                        "assumptions": {"entries": []},
                    },
                },
            )
            good = await client.call_tool(
                "task_doc",
                {
                    **base,
                    "operation": "record_review",
                    "review": {
                        "reviewKind": "code",
                        "verdict": "pass",
                        "verdictRef": verdict_rel,
                        "producerChecksConfirmed": True,
                        "assumptions": {
                            "entries": [
                                {
                                    "key": "r1",
                                    "assessedKey": "a1",
                                    "assessedDigest": d1,
                                    "proposition": "Guard always runs on integer inputs.",
                                    "basis": "Checked in pkg/guard.py.",
                                    "targets": ["pkg/guard.py"],
                                    "stance": "accepted",
                                    "reason": "Verified call sites.",
                                    "ref": {"path": verdict_rel},
                                }
                            ]
                        },
                    },
                },
            )
            return bad_ref, bad_mem, good

    return anyio.run(exercise_mcp)


def test_task_doc_field_effects_gate_memo_and_route_digest_isolation(tmp_path: Path) -> None:
    validate_task_document_field_effects()
    assert TASK_DOCUMENT_FIELD_EFFECTS[TaskDocument]["workerAssumptions"] == frozenset(
        {TaskDocumentFieldEffect.EVIDENCE}
    )
    assert TASK_DOCUMENT_FIELD_EFFECTS[ReviewRound]["assumptions"] == frozenset(
        {TaskDocumentFieldEffect.EVIDENCE}
    )

    config, contract, leaf_json, code, mem = _build_handoff_leaf(tmp_path)
    target = TaskDocTarget(repo_id="agents-remember", task_name="261222_fv3", slug="01_assumptions")
    doc_absent = read_task_doc(leaf_json)
    assert assumption_account_state(doc_absent.workerAssumptions) == "absent"

    cand = CandidateTrees(
        code=_git(code, "rev-parse", "HEAD^{tree}"),
        memory=_git(mem, "rev-parse", "HEAD^{tree}"),
        memory_commit=_git(mem, "rev-parse", "HEAD"),
    )
    memo_before = memo_key(contract, cand, cand.memory_commit, cand.memory_commit)
    assert memo_before is not None

    assert task_doc_tool(
        config,
        target,
        operation="set_field",
        edit=TaskDocEdit(fields={"workerAssumptions": {"entries": []}}),
    )["ok"]
    doc_none = read_task_doc(leaf_json)
    assert assumption_account_state(doc_none.workerAssumptions) == "none-declared"
    delta = classify_task_document_mutation(doc_absent, doc_none)
    assert delta.classes == frozenset({TaskDocumentMutationClass.ACCEPTANCE_EVIDENCE})
    assert delta.invalidates_projection is False
    memo_after = memo_key(contract, cand, cand.memory_commit, cand.memory_commit)
    assert memo_after is not None and memo_after.task_document != memo_before.task_document

    raw_without = ReviewRound(
        round=1, kind="code", findingsRemain=False, verdict="pass"
    ).model_dump(mode="json")
    assert "assumptions" not in raw_without
    route_with = _route_payload(
        {
            "verdict": "pass",
            "verdictRef": "notes/reports/r1.md",
            "routes": [{"route": "pkg", "verdict": "pass", "evidenceRef": "notes/reports/r1.md"}],
            "producerChecksConfirmed": True,
            "assumptions": {"entries": []},
        }
    )
    assert "assumptions" not in route_with
    with pytest.raises(ReviewHistoryError, match="assumptions is code-only"):
        record_task_review(
            doc_absent,
            {"reviewKind": "memory", "verdict": "pass", "assumptions": {"entries": []}},
        )


def test_mcp_task_doc_write_time_guard_and_canonical_intake(tmp_path: Path) -> None:
    config, contract, leaf_json, _code, _mem = _build_handoff_leaf(tmp_path)
    target = TaskDocTarget(repo_id="agents-remember", task_name="261222_fv3", slug="01_assumptions")

    with pytest.raises(TaskDocError):
        task_doc_tool(
            config,
            target,
            operation="set_field",
            edit=TaskDocEdit(
                fields={
                    "workerAssumptions": {
                        "entries": [
                            {
                                "key": "bad",
                                "proposition": "Bad path.",
                                "basis": "None.",
                                "ref": {"path": "/var/tmp/scratch.md"},
                            }
                        ]
                    }
                }
            ),
        )

    w_entry = {
        "key": "a1",
        "proposition": "Guard always runs on integer inputs.",
        "basis": "Checked in pkg/guard.py.",
        "targets": ["pkg/guard.py"],
        "ref": {"path": "notes/reports/worker.md"},
    }
    assert task_doc_tool(
        config,
        target,
        operation="set_field",
        edit=TaskDocEdit(fields={"workerAssumptions": {"entries": [w_entry]}}),
    )["ok"]
    d1 = ProducerAssumptionEntry.model_validate(w_entry).assertion_digest()

    verdict_rel = "notes/reports/code-review-r1.md"
    (leaf_json.parent / verdict_rel).parent.mkdir(parents=True, exist_ok=True)
    (leaf_json.parent / verdict_rel).write_text("# PASS\n", encoding="utf-8")

    bad_ref, bad_mem, good = _exercise_mcp_review_assumptions(config, verdict_rel, d1)
    assert bad_ref.is_error is True
    assert bad_mem.is_error is True or '"ok": false' in str(bad_mem.content).lower()
    assert good.is_error is False

    doc_after = read_task_doc(leaf_json)
    assert doc_after.reviewState is not None
    assert doc_after.reviewState.recordedRounds[-1].assumptions is not None
    assert validate_canonical_code_pass_state(
        doc_after.reviewState, doc_after.routeReview, worker_assumptions=doc_after.workerAssumptions
    ) == (1, verdict_rel)

    task_ref = TaskDocumentRef(repository="agents-remember", path="261222_fv3/01_assumptions.json")
    ev = verify_code_pass_evidence(config, task_ref, contract)
    assert (ev.worker_assumptions_state, ev.reviewer_assumptions_state) == ("present", "present")
    assert ev.to_dict()["workerAssumptionsCount"] == 1
    assert ev.to_dict()["reviewerAssumptionsCount"] == 1


def test_stage2_allows_assumption_record_kind_in_dtos_and_repair_prompts() -> None:
    assert "assumption" in stage2_dtos.STAGE2_ALLOWED_RECORD_KINDS
    d1 = compute_assertion_digest("Normalized keys only.", "Enforced by loader.")
    good_patch = {
        "upsert_records": [
            {
                "key": "asm-new",
                "kind": "assumption",
                "slug": "normalized-keys",
                "fields": {
                    "proposition": "Normalized keys only.",
                    "basis": "Enforced by loader.",
                    "links": [],
                    "attributions": [
                        {
                            "role": "curator",
                            "task": "261222-FV3-L1",
                            "summary": "Linked in Stage 2.",
                            "assertionDigest": d1,
                        }
                    ],
                },
            }
        ]
    }
    assert stage2_dtos.validate_patch_pre(good_patch) == []
    prompt = build_stage3_repair_prompt(
        stage_label="REPAIR", round_num=1, payload={"problems": ["check ASM-A1B2C3"]}
    )
    assert "ASM-id" in prompt and "assumption" in prompt
