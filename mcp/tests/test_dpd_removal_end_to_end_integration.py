"""End-to-end integration proofs for DPD-* document removal across the full leaf/master lifecycle.

Exercises real Git repositories and worktrees through:
1. First DPD-* removal + layout.json update -> unrelated follow-up knowledge_write ->
   revising the retired DPD-* row preserving ROW-* ID & positive revision;
2. Live negative controls (non-retired row on removed DPD, fabricated DPD, false owner,
   non-DPD ghost, modified frozen historical leaf bytes);
3. Real memory_quality_check, curator_coherence, leaf closeout, leaf integrate, base-free
   knowledge_integrity_check, SQLite knowledge_index rebuild & knowledge_read;
4. Master multi-leaf landing (L1 confirms DPD-2, L2 removes DPD-2) through
   worktree_integrate(dry_run=true) and master_full_check landing gate;
5. Subsequent leaf created after DPD-* is already absent from master.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from agents_remember.application import worktree_tools
from agents_remember.application.knowledge_writer.memory_state import Owner
from agents_remember.application.knowledge_writer.writer import WriteRequest, write_knowledge
from agents_remember.application.task_docs.task_doc_tools import (
    TaskDocEdit,
    TaskDocTarget,
    task_doc_tool,
)
from agents_remember.application.tool_answer_log import tool_call_context
from agents_remember.application.worktree_services import build_default_worktree_services
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.mcp.tools import curator_coherence_payload
from agents_remember.mcp.tools.knowledge import (
    IntegrityCheckRequest,
    ReadToolRequest,
    knowledge_integrity_check_payload,
    knowledge_read_payload,
)
from agents_remember.mcp.tools.memory import memory_quality_check_payload
from agents_remember.memory_quality.knowledge_validator import (
    KnowledgeTree,
    knowledge_tree_from_directory,
    validate_tree,
)
from agents_remember.memory_quality.knowledge_validator.trees import (
    code_tree_from_working_directory,
)
from agents_remember.models.declared_caller import DeclaredCaller
from agents_remember.models.knowledge_files.canonical import canonical_text
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH
from agents_remember.models.lifecycles.curator_coherence import (
    CuratorCoherenceJudgment,
    CuratorCoherenceRequest,
    CuratorSourceCandidate,
)
from agents_remember.models.memory import MemoryQualitySyncRequest
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks import SubTaskRef, TaskEnclosureRef, read_task_doc, write_task_doc
from agents_remember.worktrees import services as wt_services
from agents_remember.worktrees.integration import integration_ref_transaction as irt
from agents_remember.worktrees.integration.lifecycle.lifecycle_operation_location import (
    publish_new_lifecycle_operation_location,
)
from agents_remember.worktrees.knowledge_gate import landing_gate_verdict, master_document_base
from agents_remember.worktrees.modules import args as wt_args
from agents_remember.worktrees.modules import integration_gate
from agents_remember.worktrees.modules.quality.master_full_check import resolve_release_intent
from agents_remember.worktrees.role_reports import ROLE_REPORT_DIRECTORY
from agents_remember.worktrees.services import LandingGateRequest
from agents_remember.worktrees.worktree_contract import (
    ContractTask,
    LeafIdentity,
    RepoBranchPlan,
    WorktreeContract,
    contract_publication_text,
    default_contract,
    load_contract,
    write_contract,
)
from closeout_input_test_support import ensure_fixture_waiting_door
from curator_coherence_test_support import prepared_publish_inputs, read_prepared_candidate_set
from test_knowledge_closeout_gate import commit
from test_master_landing_retirement_r93_integration import _git
from test_memory_verdict_ref import _memory_tree
from transaction_only_worktree_delivery_test_support import (
    _apply,
    _converted_closeout_fixture,
)

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _bind_services() -> Iterator[None]:
    wt_services.bind_worktree_services(build_default_worktree_services())
    yield
    wt_services.reset_worktree_services()


def _write_handoff(
    memory_root: Path,
    code_root: Path,
    owner: Owner,
    payload: dict[str, Any],
    *,
    commit_write: bool = True,
):
    return write_knowledge(
        WriteRequest(
            memory_root=memory_root,
            code_root=code_root,
            owner=owner,
            handoff_path="handoff.json",
            document={
                "records": payload.get("records", []),
                "entries": [],
                "history": payload.get("history", []),
            },
            commit=commit_write,
            worklist={"schema": "ar-worklist/v1", "items": []},
        )
    )


def _record_memory_pass(config: McpRuntimeConfig, contract: WorktreeContract, rel: str) -> None:
    assert contract.memory_worktree is not None and contract.leaf_id is not None
    verdict_file = contract.worktree_group / ROLE_REPORT_DIRECTORY / rel
    verdict_file.parent.mkdir(parents=True, exist_ok=True)
    verdict_file.write_text("# Memory Review Verdict: PASS\n", encoding="utf-8")
    target = TaskDocTarget(
        repo_id=contract.repo_name,
        contract_path=contract.contract_path.as_posix(),
        slug=contract.leaf_id.lower(),
    )
    begun = task_doc_tool(
        config,
        target,
        operation="begin_review",
        edit=TaskDocEdit(review={"reviewKind": "memory"}),
    )
    assert begun["ok"] is True, begun
    recorded = task_doc_tool(
        config,
        target,
        operation="record_review",
        edit=TaskDocEdit(
            review={
                "reviewKind": "memory",
                "verdict": "pass",
                "candidateTree": _memory_tree(contract.memory_worktree),
                "findings": [],
                "verdictRef": verdict_file.as_posix(),
            }
        ),
    )
    assert recorded["ok"] is True, recorded


def _seed_doc_and_historical_leaves(
    series: WorktreeContract,
    *,
    doc_rel: str,
    code_rel: str,
    historical_leaves: tuple[str, ...],
) -> str:
    """Commit a tracked doc + DPD-* + closed historical leaf histories onto source branch."""

    assert series.memory_repo_path is not None
    _git(series.code_repo_path, "switch", "-q", series.code_source_branch)
    commit(
        series.code_repo_path,
        {code_rel: "VALUE = 42\n", doc_rel: f"# Doc for {code_rel}\n"},
        f"seed {doc_rel}",
    )
    _git(series.memory_repo_path, "switch", "-q", series.memory_source_branch)
    seed_owner = Owner("261112-BUG", "leaf", "261112-BUG-L00")
    res = _write_handoff(
        series.memory_repo_path,
        series.code_repo_path,
        seed_owner,
        {
            "records": [
                {
                    "key": "d-seed",
                    "kind": "dependent",
                    "slug": doc_rel.replace("/", "-").replace(".", "-"),
                    "fields": {
                        "document": doc_rel,
                        "stands_on": [{"kind": "file", "path": code_rel}],
                        "confirmed": {
                            "task": "261112-BUG-L00",
                            "role": "curator",
                            "statement": "Document describes the tracked source file.",
                        },
                    },
                }
            ]
        },
    )
    assert res.state == "written", (res.problems, res.violations)
    dpd_id = res.records[0].id
    _git(series.memory_repo_path, "add", "-A")
    _git(series.memory_repo_path, "commit", "-q", "-m", f"seed {dpd_id}")
    for idx, leaf in enumerate(historical_leaves):
        row_res = _write_handoff(
            series.memory_repo_path,
            series.code_repo_path,
            Owner("261112-BUG", "leaf", leaf),
            {
                "history": [
                    {
                        "subject": dpd_id,
                        "disposition": "changed" if idx == 0 else "no_impact",
                        **({"effect": "clarify"} if idx == 0 else {}),
                        "reason": f"Historical leaf {leaf} reviewed {doc_rel}.",
                    }
                ]
            },
        )
        assert row_res.state == "written", (row_res.problems, row_res.violations)
        hpath = series.memory_repo_path / f"knowledge/history/{leaf}.json"
        hdoc = json.loads(hpath.read_text(encoding="utf-8"))
        hdoc["closed"] = True
        hpath.write_text(canonical_text(hdoc), encoding="utf-8")
    _git(series.memory_repo_path, "add", "-A")
    _git(series.memory_repo_path, "commit", "-q", "-m", f"seed {dpd_id} and historical leaves")
    return dpd_id


def _create_follow_up_leaf(
    series: WorktreeContract,
    template_leaf: WorktreeContract,
    *,
    leaf_id: str,
    slug: str,
    root: Path,
) -> WorktreeContract:
    """Branch a fresh leaf worktree pair from the current series work branch heads."""

    assert series.memory_repo_path is not None
    code_base = _git(series.code_repo_path, "rev-parse", series.code_work_branch)
    mem_base = _git(series.memory_repo_path, "rev-parse", series.memory_work_branch)
    code_branch = f"ar/{slug}"
    mem_branch = f"ar/{slug}"
    _git(series.code_repo_path, "branch", code_branch, code_base)
    _git(series.memory_repo_path, "branch", mem_branch, mem_base)

    leaf = default_contract(
        ContractTask(
            series.task_name,
            series.repo_name,
            series.coordination_root,
            series.workflow_kind,
            "external",
            parent_task_name=series.task_name,
            parent_contract_path=series.contract_path,
        ),
        leaf=LeafIdentity(slug, leaf_id=leaf_id),
        code=RepoBranchPlan(series.code_repo_path, series.code_work_branch, code_branch, code_base),
        memory=RepoBranchPlan(
            series.memory_repo_path, series.memory_work_branch, mem_branch, mem_base
        ),
    )
    assert leaf.memory_worktree is not None
    leaf.code_worktree.parent.mkdir(parents=True, exist_ok=True)
    leaf.memory_worktree.parent.mkdir(parents=True, exist_ok=True)
    _git(series.code_repo_path, "worktree", "add", leaf.code_worktree.as_posix(), code_branch)
    _git(series.memory_repo_path, "worktree", "add", leaf.memory_worktree.as_posix(), mem_branch)
    (leaf.memory_worktree / "onboarding").mkdir(exist_ok=True)

    master_doc = read_task_doc(series.task_root / "task.json")
    updated_subtasks = [
        *master_doc.subTasks,
        SubTaskRef(number=leaf_id, name=slug, file=f"{slug}.md", status="inProgress"),
    ]
    write_task_doc(
        series.task_root,
        master_doc.model_copy(update={"subTasks": updated_subtasks}),
    )
    enclosure = leaf.contract_path
    enclosure.parent.mkdir(parents=True, exist_ok=True)
    leaf_doc = read_task_doc(series.task_root / f"{template_leaf.leaf_id.lower()}.json")
    write_task_doc(
        series.task_root,
        leaf_doc.model_copy(
            update={
                "id": leaf_id,
                "slug": slug,
                "title": f"Follow-up leaf {leaf_id}",
                "status": "inProgress",
                "reviewState": None,
                "memoryReviewState": None,
                "enclosures": [
                    TaskEnclosureRef(leafId=leaf_id, enclosurePath=enclosure.as_posix())
                ],
            }
        ),
    )
    write_contract(enclosure, leaf)
    publish_new_lifecycle_operation_location(
        leaf,
        contract_text=contract_publication_text(enclosure, leaf),
    )
    ensure_fixture_waiting_door(leaf, force_synthetic=True)
    del root
    return load_contract(enclosure)


def _assert_live_negatives(contract: WorktreeContract, owner: Owner, dpd_id: str) -> None:
    """Assert non-retired, fabricated, false-owner, non-DPD ghost, and tampered-frozen refusals."""

    assert contract.memory_worktree is not None
    for row_owner, row in (
        (
            owner,
            {"subject": dpd_id, "disposition": "changed", "effect": "clarify", "reason": "bad"},
        ),
        (
            owner,
            {
                "subject": "DPD-FAKE99",
                "disposition": "retired",
                "effect": "retire",
                "reason": "bad",
            },
        ),
        (
            Owner(contract.task_id, "leaf", "261112-FALSE-L9"),
            {"subject": dpd_id, "disposition": "retired", "effect": "retire", "reason": "bad"},
        ),
        (
            owner,
            {
                "subject": "WKN-GHAST1",
                "disposition": "retired",
                "effect": "retire",
                "reason": "bad",
            },
        ),
    ):
        res = _write_handoff(
            contract.memory_worktree,
            contract.code_worktree,
            row_owner,
            {"history": [row]},
            commit_write=False,
        )
        assert res.state == "refused", (row_owner, row, res)

    cand_snap = dict(knowledge_tree_from_directory(contract.memory_worktree).files)
    tampered = dict(cand_snap)
    tampered["knowledge/history/261112-BUG-L38.json"] = tampered[
        "knowledge/history/261112-BUG-L38.json"
    ].replace(b"reviewed", b"tampered")
    tampered_report = validate_tree(
        KnowledgeTree(label="tampered", files=tampered),
        bases=(KnowledgeTree(label="base", files=dict(cand_snap)),),
        code=code_tree_from_working_directory(contract.code_worktree),
        leaf_publication=True,
    )
    assert any(v.rule == "R22.7-history-frozen" for v in tampered_report.violations)


def _run_mqc_and_coherence(config: McpRuntimeConfig, contract: WorktreeContract) -> None:
    """Run real MQC -> curator_coherence(prepare/publish/validate) -> MQC readiness check."""

    assert contract.memory_worktree is not None and contract.leaf_id is not None
    (contract.memory_worktree / "memory.md").unlink(missing_ok=True)
    with tool_call_context("memory_quality_check", {}, config=config):
        prime = memory_quality_check_payload(
            config,
            MemoryQualitySyncRequest(
                mode="sync",
                repo_id=contract.repo_name,
                contract_path=contract.contract_path.as_posix(),
            ),
        )
    assert prime.get("blockingCount") == 0, (
        prime,
        Path(prime["log"]).read_text(encoding="utf-8") if prime.get("log") else None,
    )
    with tool_call_context("curator_coherence", {}, config=config):
        prepared = curator_coherence_payload(
            config,
            CuratorCoherenceRequest(
                action="prepare",
                contract_path=contract.contract_path.as_posix(),
            ),
        )
    assert prepared["ok"] is True, prepared
    candidates = read_prepared_candidate_set(prepared)["candidates"]
    evidence = contract.task_root / "notes" / "reports" / f"{contract.leaf_id}-evidence.md"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text("# Leaf curator evidence\n", encoding="utf-8")
    judgments = [
        CuratorCoherenceJudgment(
            **CuratorSourceCandidate.model_validate(c).model_dump(mode="json"),
            disposition="reconciled",
            rationale="Reconciled candidate in end-to-end DPD removal integration proof.",
            evidenceRef=f"task:{evidence.relative_to(contract.task_root).as_posix()}",
        )
        for c in candidates
    ]
    caller_ref = TaskDocumentRef(
        repository=contract.repo_name,
        path=f"{contract.task_root.name}/{contract.leaf_id.lower()}.json",
    )
    with tool_call_context("curator_coherence", {}, config=config):
        coh_pub = curator_coherence_payload(
            config,
            CuratorCoherenceRequest(
                action="publish",
                contract_path=contract.contract_path.as_posix(),
                semantic_requirement_revision="BUG-R115@v1",
                delivery_attempt="A001",
                judgments=judgments,
                **prepared_publish_inputs(prepared),
                caller=DeclaredCaller(role="curator", task_document_ref=caller_ref),
            ),
        )
    assert coh_pub["ok"] is True, coh_pub
    with tool_call_context("curator_coherence", {}, config=config):
        coh_ver = curator_coherence_payload(
            config,
            CuratorCoherenceRequest(
                action="validate",
                contract_path=contract.contract_path.as_posix(),
            ),
        )
    assert coh_ver["ok"] is True, coh_ver
    assert coh_ver["state"] == "valid", coh_ver
    with tool_call_context("memory_quality_check", {}, config=config):
        mqc = memory_quality_check_payload(
            config,
            MemoryQualitySyncRequest(
                mode="sync",
                repo_id=contract.repo_name,
                contract_path=contract.contract_path.as_posix(),
            ),
        )
    assert mqc["ok"] is True, (
        mqc,
        Path(mqc["log"]).read_text(encoding="utf-8") if mqc.get("log") else None,
    )


def _assert_mqc_coherence_closeout_kic(
    config: McpRuntimeConfig,
    contract: WorktreeContract,
    series: WorktreeContract,
    dpd_id: str,
    root: Path,
) -> WorktreeContract:
    """Run MQC, curator_coherence, leaf closeout, integrate, base-free KIC, and SQLite read."""

    _run_mqc_and_coherence(config, contract)
    _record_memory_pass(config, contract, "reviewer/dpd-l1/memory-verdict.md")
    closed = _apply(config, contract)
    assert closed["ok"] is True, closed
    integrated = worktree_tools.worktree_integrate_tool(
        config,
        contract_path=contract.contract_path.as_posix(),
        strategy="ff-only",
        dry_run=False,
    )
    assert integrated["ok"] is True, integrated

    updated_series = load_contract(series.contract_path)
    assert updated_series.memory_repo_path is not None
    series_code_view = root / "series-code-view"
    series_mem_view = root / "series-mem-view"
    _git(
        updated_series.code_repo_path,
        "worktree",
        "add",
        "--detach",
        series_code_view.as_posix(),
        updated_series.code_work_branch,
    )
    _git(
        updated_series.memory_repo_path,
        "worktree",
        "add",
        "--detach",
        series_mem_view.as_posix(),
        updated_series.memory_work_branch,
    )
    with tool_call_context("knowledge_integrity_check", {}, config=config):
        kic = knowledge_integrity_check_payload(
            IntegrityCheckRequest(
                memoryRoot=series_mem_view.as_posix(),
                codeRoot=series_code_view.as_posix(),
            )
        )
    assert kic["ok"] is True, kic
    assert kic.get("state") == "reported", kic
    assert kic["validation"]["ok"] is True, kic
    assert kic["validation"]["refusalCount"] == 0, kic

    with tool_call_context("knowledge_read", {}, config=config):
        rec_view = knowledge_read_payload(
            ReadToolRequest(
                view="records",
                memory_root=series_mem_view.as_posix(),
                repository_root=series_code_view.as_posix(),
                record_ids=(dpd_id,),
            ),
            workspace_root=config.workspace_root.as_posix(),
            coordination_root=config.coordination_root.as_posix(),
            repositories=config.repositories,
        )
    assert rec_view["indexComplete"] is True, rec_view
    assert rec_view["payload"]["counts"]["missing"] == 1, rec_view
    with tool_call_context("knowledge_read", {}, config=config):
        dep_view = knowledge_read_payload(
            ReadToolRequest(
                view="dependent",
                memory_root=series_mem_view.as_posix(),
                repository_root=series_code_view.as_posix(),
            ),
            workspace_root=config.workspace_root.as_posix(),
            coordination_root=config.coordination_root.as_posix(),
            repositories=config.repositories,
        )
    assert dep_view["ok"] is True, dep_view
    assert dep_view["memoryTree"]["indexState"] == "complete", dep_view
    assert all(row["id"] != dpd_id for row in dep_view["rows"]), dep_view
    return updated_series


def _assert_subsequent_leaf_after_removal(
    config: McpRuntimeConfig,
    series: WorktreeContract,
    template_leaf: WorktreeContract,
    dpd_id: str,
    root: Path,
) -> None:
    """Verify a subsequent leaf after DPD-* is absent passes cleanly and refuses new DPD rows."""

    leaf2 = _create_follow_up_leaf(series, template_leaf, leaf_id="L2", slug="l2", root=root)
    assert leaf2.memory_worktree is not None
    (leaf2.code_worktree / "base.txt").unlink()
    owner2 = Owner(leaf2.task_id, "leaf", "L2")
    for row in (
        {"subject": dpd_id, "disposition": "changed", "effect": "clarify", "reason": "bad"},
        {"subject": dpd_id, "disposition": "retired", "effect": "retire", "reason": "bad"},
    ):
        assert (
            _write_handoff(
                leaf2.memory_worktree,
                leaf2.code_worktree,
                owner2,
                {"history": [row]},
                commit_write=False,
            ).state
            == "refused"
        )
    w_l2 = _write_handoff(
        leaf2.memory_worktree,
        leaf2.code_worktree,
        owner2,
        {
            "history": [
                {
                    "subject": "file:base.txt@absent",
                    "disposition": "no_invariant",
                    "reason": "Removed placeholder text file carries no code invariant.",
                },
                {
                    "subject": "onboarding:base.txt",
                    "disposition": "no_impact",
                    "reason": "Removed placeholder text file needs no onboarding card.",
                },
            ]
        },
    )
    assert w_l2.state == "written", (w_l2.problems, w_l2.violations)
    _run_mqc_and_coherence(config, leaf2)
    _record_memory_pass(config, leaf2, "reviewer/dpd-l2/memory-verdict.md")
    closed2 = _apply(config, leaf2)
    assert closed2["ok"] is True, closed2
    integrated2 = worktree_tools.worktree_integrate_tool(
        config,
        contract_path=leaf2.contract_path.as_posix(),
        strategy="ff-only",
        dry_run=False,
    )
    assert integrated2["ok"] is True, integrated2


def test_dpd_removal_multiwrite_mqc_coherence_closeout_kic_and_subsequent_leaf(
    tmp_path: Path,
) -> None:
    """Full lifecycle: remove DPD -> follow-up write -> revise row -> MQC/coherence -> closeout -> KIC -> next leaf."""

    contract, config = _converted_closeout_fixture(tmp_path)
    series = load_contract(contract.task_root / "series-contract.md")
    assert series.memory_repo_path is not None and contract.memory_worktree is not None

    (contract.code_worktree / "feature.py").unlink(missing_ok=True)
    (contract.memory_worktree / "feature.md").unlink(missing_ok=True)

    dpd_id = _seed_doc_and_historical_leaves(
        series,
        doc_rel="docs/removed.md",
        code_rel="src/module_a.py",
        historical_leaves=("261112-BUG-L38", "261112-BUG-L92"),
    )
    for target_contract in (series, contract):
        assert worktree_tools.worktree_sync_tool(
            config,
            contract_path=target_contract.contract_path.as_posix(),
            memory_sync_choice="merge-memory",
            dry_run=False,
        )["ok"]
    contract = load_contract(contract.contract_path)
    assert contract.memory_worktree is not None

    (contract.code_worktree / "docs/removed.md").unlink()
    owner = Owner(contract.task_id, "leaf", contract.leaf_id or "L1")

    w1 = _write_handoff(
        contract.memory_worktree,
        contract.code_worktree,
        owner,
        {
            "records": [
                {"key": "rem-dpd", "kind": "dependent", "id": dpd_id, "remove": True, "fields": {}}
            ],
            "history": [
                {
                    "subject": dpd_id,
                    "disposition": "retired",
                    "effect": "retire",
                    "reason": "Deleted docs/removed.md so its dependent record leaves the tree.",
                }
            ],
        },
    )
    assert w1.state == "written", (w1.problems, w1.violations)
    assert not list((contract.memory_worktree / "knowledge/dependents").glob(f"{dpd_id}-*.json"))
    layout = json.loads((contract.memory_worktree / LAYOUT_MARKER_PATH).read_text(encoding="utf-8"))
    assert dpd_id not in json.dumps(layout)
    leaf_hist_file = contract.memory_worktree / f"knowledge/history/{owner.id}.json"
    row_after_w1 = next(
        r
        for r in json.loads(leaf_hist_file.read_text(encoding="utf-8"))["rows"]
        if r["subject"] == dpd_id
    )
    orig_row_id, orig_revision = row_after_w1["id"], row_after_w1["revision"]
    assert isinstance(orig_revision, int) and orig_revision >= 1

    w2 = _write_handoff(
        contract.memory_worktree,
        contract.code_worktree,
        owner,
        {
            "history": [
                {
                    "subject": "file:docs/removed.md@absent",
                    "disposition": "no_invariant",
                    "reason": "Removed documentation file holds no code invariant.",
                }
            ]
        },
    )
    assert w2.state == "written", (w2.problems, w2.violations)

    item_tok = f"sha256:{'1' * 64}"
    w3 = _write_handoff(
        contract.memory_worktree,
        contract.code_worktree,
        owner,
        {
            "history": [
                {
                    "subject": dpd_id,
                    "disposition": "retired",
                    "effect": "retire",
                    "reason": "Revised: docs/removed.md deleted; dependent cleanly retired.",
                    "items": [item_tok],
                }
            ]
        },
    )
    assert w3.state == "written", (w3.problems, w3.violations)
    row_after_w3 = next(
        r
        for r in json.loads(leaf_hist_file.read_text(encoding="utf-8"))["rows"]
        if r["subject"] == dpd_id
    )
    assert row_after_w3["id"] == orig_row_id
    assert row_after_w3["revision"] == orig_revision
    assert row_after_w3["items"] == [item_tok]

    _assert_live_negatives(contract, owner, dpd_id)
    updated_series = _assert_mqc_coherence_closeout_kic(config, contract, series, dpd_id, tmp_path)
    _assert_subsequent_leaf_after_removal(config, updated_series, contract, dpd_id, tmp_path)


def _assert_master_final_landing_gates(
    config: McpRuntimeConfig,
    series: WorktreeContract,
) -> None:
    """Assert master dry-run integrate, integration gate, and master_end landing gate pass."""

    assert series.memory_repo_path is not None
    code_head = _git(series.code_repo_path, "rev-parse", series.code_work_branch)
    mem_head = _git(series.memory_repo_path, "rev-parse", series.memory_work_branch)
    code_base = _git(series.code_repo_path, "rev-parse", series.code_source_branch)
    mem_base = _git(series.memory_repo_path, "rev-parse", series.memory_source_branch)

    write_contract(
        series.contract_path,
        replace(
            series,
            closeout_status="completed",
            code_commit=code_head,
            memory_content_commit=mem_head,
            human_review_status="approved",
            approved_for_commit=True,
        ),
    )
    series = load_contract(series.contract_path)
    assert series.memory_repo_path is not None
    assert resolve_release_intent(series) == "final"

    master_dry = worktree_tools.worktree_integrate_tool(
        config,
        contract_path=series.contract_path.as_posix(),
        strategy="ff-only",
        dry_run=True,
    )
    assert master_dry["ok"] is True, (
        master_dry.get("state"),
        master_dry.get("status"),
        master_dry.get("summary"),
        master_dry.get("blockers"),
        master_dry,
    )
    gate_block = integration_gate.integration_gate_block(
        series,
        wt_args.WorktreeArgs(),
        irt.IntegratedCommits(code_head, mem_head),
        irt.IntegrationSources(code_base, mem_base, False, False),
        operation="integrate",
    )
    assert gate_block is None, gate_block

    doc_base = master_document_base(series, code_commit=code_head, memory_commit=mem_head)
    outcome = landing_gate_verdict(
        LandingGateRequest(
            memory_repository=series.memory_repo_path,
            memory_commit=mem_head,
            memory_bases=(mem_base,),
            code_repository=series.code_repo_path,
            code_commit=code_head,
            code_base=code_base,
            series_contract=series.contract_path.as_posix(),
            master_end=True,
            document_base=doc_base,
        )
    )
    assert outcome.hard_refusal is None, outcome
    assert outcome.verdict is not None
    assert outcome.verdict.findings == ()
    assert outcome.verdict.stale_documents is None or outcome.verdict.stale_documents.count == 0


def test_master_multi_leaf_confirm_then_remove_integrate_dry_run_and_full_check(
    tmp_path: Path,
) -> None:
    """Master with L1 confirming DPD-2 and L2 removing DPD-2 passes integrate(dry_run) and landing gate."""

    contract, config = _converted_closeout_fixture(tmp_path)
    series = load_contract(contract.task_root / "series-contract.md")
    assert series.memory_repo_path is not None and contract.memory_worktree is not None

    (contract.code_worktree / "feature.py").unlink(missing_ok=True)
    (contract.memory_worktree / "feature.md").unlink(missing_ok=True)

    dpd_id = _seed_doc_and_historical_leaves(
        series,
        doc_rel="docs/multi.md",
        code_rel="src/module_b.py",
        historical_leaves=("261112-BUG-L10",),
    )
    for target_contract in (series, contract):
        assert worktree_tools.worktree_sync_tool(
            config,
            contract_path=target_contract.contract_path.as_posix(),
            memory_sync_choice="merge-memory",
            dry_run=False,
        )["ok"]
    contract = load_contract(contract.contract_path)
    assert contract.memory_worktree is not None

    (contract.code_worktree / "docs/multi.md").write_text(
        "# Doc for src/module_b.py (updated)\n", encoding="utf-8"
    )
    owner1 = Owner(contract.task_id, "leaf", contract.leaf_id or "L1")
    w_confirm = _write_handoff(
        contract.memory_worktree,
        contract.code_worktree,
        owner1,
        {
            "records": [
                {
                    "key": "d-conf",
                    "kind": "dependent",
                    "id": dpd_id,
                    "fields": {
                        "document": "docs/multi.md",
                        "stands_on": [{"kind": "file", "path": "src/module_b.py"}],
                        "confirmed": {
                            "task": owner1.id,
                            "role": "curator",
                            "statement": "Updated multi doc matches module_b.",
                        },
                    },
                }
            ],
            "history": [
                {
                    "subject": dpd_id,
                    "disposition": "changed",
                    "effect": "clarify",
                    "reason": "Confirmed updated docs/multi.md in Leaf 1.",
                }
            ],
        },
    )
    assert w_confirm.state == "written", (w_confirm.problems, w_confirm.violations)
    _record_memory_pass(config, contract, "reviewer/multi-l1/memory-verdict.md")
    assert _apply(config, contract)["ok"] is True
    assert (
        worktree_tools.worktree_integrate_tool(
            config,
            contract_path=contract.contract_path.as_posix(),
            strategy="ff-only",
            dry_run=False,
        )["ok"]
        is True
    )

    series = load_contract(series.contract_path)
    leaf2 = _create_follow_up_leaf(series, contract, leaf_id="L2", slug="l2", root=tmp_path)
    assert leaf2.memory_worktree is not None
    (leaf2.code_worktree / "docs/multi.md").unlink()
    owner2 = Owner(leaf2.task_id, "leaf", "L2")
    w_rem = _write_handoff(
        leaf2.memory_worktree,
        leaf2.code_worktree,
        owner2,
        {
            "records": [
                {"key": "rem-2", "kind": "dependent", "id": dpd_id, "remove": True, "fields": {}}
            ],
            "history": [
                {
                    "subject": dpd_id,
                    "disposition": "retired",
                    "effect": "retire",
                    "reason": "Deleted docs/multi.md in Leaf 2.",
                }
            ],
        },
    )
    assert w_rem.state == "written", (w_rem.problems, w_rem.violations)
    _record_memory_pass(config, leaf2, "reviewer/multi-l2/memory-verdict.md")
    closed_m2 = _apply(config, leaf2)
    assert closed_m2["ok"] is True, closed_m2
    integrated_m2 = worktree_tools.worktree_integrate_tool(
        config,
        contract_path=leaf2.contract_path.as_posix(),
        strategy="ff-only",
        dry_run=False,
    )
    assert integrated_m2["ok"] is True, integrated_m2

    master_doc = read_task_doc(series.task_root / "task.json")
    write_task_doc(
        series.task_root,
        master_doc.model_copy(
            update={
                "subTasks": [
                    row.model_copy(update={"status": "Completed"}) for row in master_doc.subTasks
                ]
            }
        ),
    )
    _assert_master_final_landing_gates(config, load_contract(series.contract_path))
