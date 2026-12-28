"""Acceptance tests for deterministic ASM-* materialization across zero-worklist and multi-item leaves."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.batching import BatchModelClient
from agents_remember.application.curation_pipeline.config import PipelineARSettings, PipelineConfig
from agents_remember.application.curation_pipeline.prompts import build_system_contract
from agents_remember.application.curation_pipeline.stage0.prep import run_stage0
from agents_remember.application.curation_pipeline.worktree_tx import enter_scratch_transaction
from agents_remember.application.knowledge_writer.assumption_materialization import (
    MaterializationOptions,
    materialize_leaf_assumptions,
)
from agents_remember.application.knowledge_writer.code_anchors import CodeSnapshot
from agents_remember.application.task_docs.task_doc_tools import (
    TaskDocEdit,
    TaskDocTarget,
    task_doc_tool,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, RepositoryScope
from agents_remember.memory_quality.knowledge_validator import (
    CodeDirectory,
    knowledge_tree_from_directory,
    validate_tree,
)
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.models.knowledge_files.assumptions import (
    ProducerAssumptionEntry,
    compute_assertion_digest,
    current_assessment_for,
)
from agents_remember.models.knowledge_files.documents import file_sidecar_path, record_path
from agents_remember.models.knowledge_files.records import AssumptionRecord
from agents_remember.tasks import TaskDocument, write_task_doc
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract
from curation_pipeline_test_support import _ScriptedBackend

TARGET = TaskDocTarget(repo_id="agents-remember", task_name="261222_fv3", slug="01_assumptions")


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


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(canonical_text(payload), encoding="utf-8")


def _seed_base_records(
    code: Path, mem: Path, *, with_base_assumption: bool, with_invariant: bool
) -> None:
    snap = CodeSnapshot.capture(code)
    if with_base_assumption:
        d0 = compute_assertion_digest(
            "Base assumption holds.", "Verified in base.", ("pkg/guard.py",)
        )
        file_anchor = snap.resolve("pkg/guard.py", {"kind": "file"}).to_document()
        _write_json(
            mem / record_path("assumption", "ASM-BASE01", "base-assumption"),
            {
                "schema": "ar-assumption/v1",
                "id": "ASM-BASE01",
                "revision": 1,
                "origin": {"task": "261221-PRE", "leaf": "261221-PRE-L1"},
                "links": [
                    {"relation": "underlies", "target": {"path": "pkg/guard.py", **file_anchor}}
                ],
                "proposition": "Base assumption holds.",
                "basis": "Verified in base.",
                "attributions": [
                    {
                        "role": "worker",
                        "task": "261221-PRE-L1",
                        "summary": "Initial base assumption.",
                        "assertionDigest": d0,
                    }
                ],
            },
        )
    if with_invariant:
        fn_anchor = snap.resolve("pkg/guard.py", {"kind": "symbol", "name": "check"}).to_document()
        _write_json(
            mem / record_path("invariant", "INV-A1B2C3", "guard-positive"),
            {
                "schema": "ar-invariant/v1",
                "id": "INV-A1B2C3",
                "revision": 1,
                "status": "accepted",
                "statement": "Guard accepts strictly positive integers only.",
                "applicability": "All guard checks.",
                "conditions": [],
                "exclusions": [],
                "supersedes": [],
                "admission": "legacy-unassessed",
                "origin": {"task": "261221-PRE", "leaf": "261221-PRE-L1"},
            },
        )
        _write_json(
            mem / record_path("family", "FAM-A1B2C3", "guard-family"),
            {
                "schema": "ar-family/v1",
                "id": "FAM-A1B2C3",
                "revision": 1,
                "status": "accepted",
                "title": "Guard",
                "guarantee": "Guard validates integer bounds.",
                "members": ["INV-A1B2C3"],
                "routes": ["pkg"],
                "admission": "legacy-unassessed",
                "origin": {"task": "261221-PRE", "leaf": "261221-PRE-L1"},
            },
        )
        sidecar = mem / file_sidecar_path("pkg/guard.py")
        sidecar.parent.mkdir(parents=True, exist_ok=True)
        (mem / "onboarding" / "pkg" / "guard.py.md").write_text("# pkg/guard.py\n", "utf-8")
        _write_json(
            sidecar,
            {
                "schema": "ar-onboarding-file/v1",
                "path": "pkg/guard.py",
                "references": {},
                "realizes": [
                    {
                        "id": "RLZ-A1B2C3",
                        "invariant": "INV-A1B2C3",
                        "anchor": fn_anchor,
                        "role": "primary-authority",
                        "rationale": "Enforces positive check.",
                    }
                ],
            },
        )


def _build_leaf(
    tmp_path: Path, *, with_base_assumption: bool = False, with_invariant: bool = False
) -> tuple[McpRuntimeConfig, WorktreeContract, Path, Path]:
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
    _write_json(
        mem / "knowledge" / "layout.json", {"schema": "ar-memory-layout/v2", "conversion": "1"}
    )
    (mem / "onboarding" / "overview.md").write_text("# Overview\n\nRepo overview.\n", "utf-8")
    _seed_base_records(
        code, mem, with_base_assumption=with_base_assumption, with_invariant=with_invariant
    )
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
    return config, load_contract(contract_path), code, mem


def _pipeline_cfg(
    config: McpRuntimeConfig, contract: WorktreeContract, code: Path, mem: Path, out_dir: Path
) -> PipelineConfig:
    return PipelineConfig(
        contract_path=contract.contract_path,
        code_root=code,
        memory_root=mem,
        out_dir=out_dir,
        config_path=config.config_path,
        ar=PipelineARSettings(
            repo_id="agents-remember", coordination_root=config.coordination_root
        ),
        authorization_ref="261222-FV3-L1",
    )


def _record_multi_round_assumptions(
    config: McpRuntimeConfig,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], str, str]:
    w_a1_v1 = {
        "key": "a1",
        "proposition": "Guard rejects zero inputs.",
        "basis": "Checked pkg/guard.py check().",
        "targets": ["pkg/guard.py"],
        "ref": {"path": "notes/reports/worker-r1.md"},
    }
    w_a2 = {
        "key": "a2",
        "proposition": "Legacy fallback stays unused.",
        "basis": "No caller invokes fallback.",
    }
    w_a3 = {
        "key": "a3",
        "proposition": "Temporary flag stays false.",
        "basis": "Defaulted off.",
    }
    d1 = ProducerAssumptionEntry.model_validate(w_a1_v1).assertion_digest()
    d2 = ProducerAssumptionEntry.model_validate(w_a2).assertion_digest()
    d3 = ProducerAssumptionEntry.model_validate(w_a3).assertion_digest()
    task_doc_tool(
        config,
        TARGET,
        operation="set_field",
        edit=TaskDocEdit(fields={"workerAssumptions": {"entries": [w_a1_v1, w_a2, w_a3]}}),
    )
    task_doc_tool(config, TARGET, operation="begin_review")
    task_doc_tool(
        config,
        TARGET,
        operation="record_review",
        edit=TaskDocEdit(
            review={
                "reviewKind": "code",
                "verdict": "block",
                "verdictRef": "notes/reports/r1.md",
                "findings": [{"findingId": "F1", "description": "Clarify zero guard"}],
                "assumptions": {
                    "entries": [
                        {
                            "key": "rev-a1-r1",
                            "assessedKey": "a1",
                            "assessedDigest": d1,
                            "proposition": w_a1_v1["proposition"],
                            "basis": w_a1_v1["basis"],
                            "stance": "disputed",
                            "reason": "Need explicit non-int check.",
                        },
                        {
                            "key": "rev-a2",
                            "assessedKey": "a2",
                            "assessedDigest": d2,
                            "proposition": w_a2["proposition"],
                            "basis": w_a2["basis"],
                            "stance": "superseded",
                            "reason": "Replaced by explicit guard.",
                        },
                        {
                            "key": "rev-a3",
                            "assessedKey": "a3",
                            "assessedDigest": d3,
                            "proposition": w_a3["proposition"],
                            "basis": w_a3["basis"],
                            "stance": "withdrawn",
                            "reason": "Flag removed before freeze.",
                        },
                        {
                            "key": "rev-base",
                            "assessedKey": "ASM-BASE01",
                            "proposition": "Base assumption holds.",
                            "basis": "Verified in base.",
                            "stance": "accepted",
                            "reason": "Still valid on this leaf.",
                        },
                    ]
                },
            }
        ),
    )
    w_a1_v2 = {
        "key": "a1",
        "proposition": "Guard rejects zero and negative integer inputs.",
        "basis": "Checked pkg/guard.py check() with int annotation.",
        "targets": ["pkg/guard.py"],
        "ref": {"path": "notes/reports/worker-r2.md"},
    }
    d1_v2 = ProducerAssumptionEntry.model_validate(w_a1_v2).assertion_digest()
    assert d1_v2 != d1
    return w_a1_v2, w_a2, w_a3, d1, d1_v2


def test_deterministic_materialization_lifecycle_and_zero_worklist_stage0(tmp_path: Path) -> None:
    config, contract, code, mem = _build_leaf(tmp_path, with_base_assumption=True)

    # 1. Explicit absent vs none-declared gap visibility.
    absent_res = materialize_leaf_assumptions(
        contract, config=config, options=MaterializationOptions(refresh_briefs=False)
    )
    assert absent_res.ok and not absent_res.wrote
    assert (absent_res.worker_gap, absent_res.reviewer_gap) == ("absent", "absent")

    task_doc_tool(
        config,
        TARGET,
        operation="set_field",
        edit=TaskDocEdit(fields={"workerAssumptions": {"entries": []}}),
    )
    none_res = materialize_leaf_assumptions(
        contract, config=config, options=MaterializationOptions(refresh_briefs=False)
    )
    assert none_res.ok and not none_res.wrote
    assert (none_res.worker_gap, none_res.reviewer_gap) == ("none-declared", "absent")

    # 2. Round 1 dispute/supersede/withdraw/base-accept -> materialize -> revise -> Round 2 accept.
    w_a1_v2, w_a2, w_a3, d1, d1_v2 = _record_multi_round_assumptions(config)
    mat1 = materialize_leaf_assumptions(
        contract, config=config, options=MaterializationOptions(refresh_briefs=False)
    )
    assert mat1.ok and mat1.wrote and (mat1.worker_gap, mat1.reviewer_gap) == ("present", "present")

    task_doc_tool(
        config,
        TARGET,
        operation="set_field",
        edit=TaskDocEdit(fields={"workerAssumptions": {"entries": [w_a1_v2, w_a2, w_a3]}}),
    )
    task_doc_tool(config, TARGET, operation="begin_review")
    task_doc_tool(
        config,
        TARGET,
        operation="record_review",
        edit=TaskDocEdit(
            review={
                "reviewKind": "code",
                "verdict": "pass",
                "verdictRef": "notes/reports/r2.md",
                "remainingFindingIds": [],
                "producerChecksConfirmed": True,
                "assumptions": {
                    "entries": [
                        {
                            "key": "rev-a1-r2",
                            "assessedKey": "a1",
                            "assessedDigest": d1_v2,
                            "proposition": w_a1_v2["proposition"],
                            "basis": w_a1_v2["basis"],
                            "stance": "accepted",
                            "reason": "Verified int guard in round 2.",
                        }
                    ]
                },
            }
        ),
    )

    # 3. Stage 0 materializes deterministically inside MemoryTransaction with zero invariant items.
    cfg = _pipeline_cfg(config, contract, code, mem, tmp_path / "stage0-out")
    bridge = InProcessARBridge(cfg, refresh_briefs=False, admission_verified=True)
    client = BatchModelClient(_ScriptedBackend([]), build_system_contract())
    with enter_scratch_transaction(cfg, bridge, client) as (tx, scfg, sbr):
        s0 = run_stage0(scfg, sbr, system_prompt=build_system_contract(), prompt_budget=16_000)
        assert s0.assumption_materialization["ok"] is True
        assert s0.assumption_materialization["workerGap"] == "present"
        assert s0.assumption_materialization["reviewerGap"] == "present"
        assert tx.validate_authorized_effects(leaf_id="261222-FV3-L1") == []

        val = validate_tree(
            knowledge_tree_from_directory(tx.active_memory_root),
            code=CodeDirectory(label="code", root=code),
        )
        assert val.refusals == (), val.refusals

        asm_docs = [
            json.loads(p.read_text("utf-8"))
            for p in sorted(
                (tx.active_memory_root / "knowledge" / "assumptions").glob("ASM-*.json")
            )
        ]
        by_prop = {d["proposition"]: d for d in asm_docs}
        a1_doc = by_prop[w_a1_v2["proposition"]]
        assert [a["assertionDigest"] for a in a1_doc["attributions"]] == [d1, d1_v2]
        assert [
            (a["round"], a["stance"], a["assessedAssertionDigest"]) for a in a1_doc["assessments"]
        ] == [(1, "disputed", d1), (2, "accepted", d1_v2)]
        assert by_prop[w_a2["proposition"]]["assessments"][0]["stance"] == "superseded"
        assert by_prop[w_a3["proposition"]]["assessments"][0]["stance"] == "withdrawn"
        d0 = compute_assertion_digest(
            "Base assumption holds.", "Verified in base.", ("pkg/guard.py",)
        )
        base_doc = by_prop["Base assumption holds."]
        assert base_doc["assessments"][0]["stance"] == "accepted"
        assert base_doc["assessments"][0]["assessedAssertionDigest"] == d0
        assert len(base_doc["attributions"]) == 1

    # 4. Curator reconstruction for an absent role carries role="curator" without fabricating worker.
    cur_res = materialize_leaf_assumptions(
        contract,
        config=config,
        task_document=TaskDocument.model_validate(
            {
                "id": "261222-FV3-L1",
                "slug": "01_assumptions",
                "title": "Curator Gap Test",
                "kind": "subTask",
                "repo": "agents-remember",
                "type": "Code",
                "createdAt": "2026-12-22T15:00",
            }
        ),
        options=MaterializationOptions(
            commit=False,
            refresh_briefs=False,
            curator_entries=(
                ProducerAssumptionEntry(
                    key="cur-reconstructed",
                    proposition="Curator reconstructed implicit assumption.",
                    basis="Observed from diff when role account was absent.",
                ),
            ),
        ),
    )
    assert cur_res.ok and (cur_res.worker_gap, cur_res.reviewer_gap) == ("absent", "absent")
    assert [
        a["role"] for a in cur_res.handoff_document["records"][0]["fields"]["attributions"]
    ] == ["curator"]


def test_assessment_without_digest_never_inherits_revised_worker_or_mismatches_stored_base(
    tmp_path: Path,
) -> None:
    config, contract, code, mem = _build_leaf(tmp_path, with_base_assumption=True)
    d0 = compute_assertion_digest("Base assumption holds.", "Verified in base.", ("pkg/guard.py",))
    w_v1 = {
        "key": "a1",
        "proposition": "Guard rejects zero inputs.",
        "basis": "Checked pkg/guard.py check().",
        "targets": ["pkg/guard.py"],
    }
    w_v2 = {
        "key": "a1",
        "proposition": "Guard rejects zero and negative integer inputs.",
        "basis": "Checked pkg/guard.py check() after refactor.",
        "targets": ["pkg/guard.py"],
    }
    d1 = ProducerAssumptionEntry.model_validate(w_v1).assertion_digest()
    d2 = ProducerAssumptionEntry.model_validate(w_v2).assertion_digest()
    assert d1 != d2

    # Round 1: Reviewer accepts a1 v1 AND stored ASM-BASE01 while omitting assessedDigest.
    task_doc_tool(
        config,
        TARGET,
        operation="set_field",
        edit=TaskDocEdit(fields={"workerAssumptions": {"entries": [w_v1]}}),
    )
    task_doc_tool(config, TARGET, operation="begin_review")
    task_doc_tool(
        config,
        TARGET,
        operation="record_review",
        edit=TaskDocEdit(
            review={
                "reviewKind": "code",
                "verdict": "block",
                "verdictRef": "notes/reports/r1.md",
                "findings": [{"findingId": "F1", "description": "Tighten guard"}],
                "assumptions": {
                    "entries": [
                        {
                            "key": "rev-a1-nodigest",
                            "assessedKey": "a1",
                            "proposition": w_v1["proposition"],
                            "basis": w_v1["basis"],
                            "targets": ["pkg/guard.py"],
                            "stance": "accepted",
                            "reason": "Checked v1 in round 1.",
                        },
                        {
                            "key": "rev-base-nodigest",
                            "assessedKey": "ASM-BASE01",
                            "proposition": "Base assumption holds.",
                            "basis": "Verified in base.",
                            "stance": "accepted",
                            "reason": "Base still valid.",
                        },
                    ]
                },
            }
        ),
    )
    # Worker revises a1 to v2 BEFORE materialization runs.
    task_doc_tool(
        config,
        TARGET,
        operation="set_field",
        edit=TaskDocEdit(fields={"workerAssumptions": {"entries": [w_v2]}}),
    )
    curator_entries = (
        ProducerAssumptionEntry.model_validate(
            {
                "key": "cur-base-nodigest",
                "assessedKey": "ASM-BASE01",
                "proposition": "Base assumption holds.",
                "basis": "Verified in base.",
                "stance": "accepted",
                "reason": "Curator confirmed base record.",
            }
        ),
        ProducerAssumptionEntry.model_validate(
            {
                "key": "cur-a1-nodigest",
                "assessedKey": "a1",
                "proposition": w_v1["proposition"],
                "basis": w_v1["basis"],
                "targets": ["pkg/guard.py"],
                "stance": "disputed",
                "reason": "Curator noted v1 scope gap.",
            }
        ),
    )
    res = materialize_leaf_assumptions(
        contract,
        config=config,
        options=MaterializationOptions(refresh_briefs=False, curator_entries=curator_entries),
    )
    assert res.ok and res.wrote, res.problems

    val = validate_tree(
        knowledge_tree_from_directory(mem),
        code=CodeDirectory(label="code", root=code),
    )
    assert val.refusals == (), val.refusals

    records = [
        AssumptionRecord.model_validate(json.loads(p.read_text("utf-8")))
        for p in sorted((mem / "knowledge" / "assumptions").glob("ASM-*.json"))
    ]
    by_prop = {rec.proposition: rec for rec in records}

    # Scenario A: revised a1 (d2) MUST NOT inherit round-1 acceptance (bound to d1).
    a1_rec = by_prop[w_v2["proposition"]]
    assert [a.assessedAssertionDigest for a in a1_rec.assessments] == [d1, d1]
    assert current_assessment_for(a1_rec.assessments, d2) is None
    assert current_assessment_for(a1_rec.assessments, d1) is not None

    # Scenario B: stored ASM-BASE01 assessments without assessedDigest/targets bind to stored d0.
    base_rec = by_prop["Base assumption holds."]
    assert len(base_rec.attributions) == 1
    assert base_rec.attributions[0].assertionDigest == d0
    assert [a.assessedAssertionDigest for a in base_rec.assessments] == [d0, d0]
    matched_base = current_assessment_for(base_rec.assessments, d0)
    assert matched_base is not None and matched_base.stance == "accepted"


def test_deterministic_materialization_succeeds_on_multi_item_invariant_worklist_leaf(
    tmp_path: Path,
) -> None:
    config, contract, code, mem = _build_leaf(tmp_path, with_invariant=True)
    # Edit guarded source so the leaf carries real invariant, family, and onboarding worklist items.
    (code / "pkg" / "guard.py").write_text(
        "def check(x: int) -> bool:\n    return isinstance(x, int) and x > 0\n", "utf-8"
    )
    w_entry = {
        "key": "multi-a1",
        "proposition": "Callers pass integer inputs to check().",
        "basis": "Enforced via isinstance check in pkg/guard.py.",
        "targets": ["pkg/guard.py", "INV-A1B2C3"],
    }
    d1 = ProducerAssumptionEntry.model_validate(w_entry).assertion_digest()
    task_doc_tool(
        config,
        TARGET,
        operation="set_field",
        edit=TaskDocEdit(fields={"workerAssumptions": {"entries": [w_entry]}}),
    )
    task_doc_tool(config, TARGET, operation="begin_review")
    task_doc_tool(
        config,
        TARGET,
        operation="record_review",
        edit=TaskDocEdit(
            review={
                "reviewKind": "code",
                "verdict": "pass",
                "verdictRef": "notes/reports/r1.md",
                "producerChecksConfirmed": True,
                "assumptions": {
                    "entries": [
                        {
                            "key": "rev-multi-a1",
                            "assessedKey": "multi-a1",
                            "assessedDigest": d1,
                            "proposition": w_entry["proposition"],
                            "basis": w_entry["basis"],
                            "targets": w_entry["targets"],
                            "stance": "accepted",
                            "reason": "Verified on multi-item leaf.",
                        }
                    ]
                },
            }
        ),
    )

    cfg = _pipeline_cfg(config, contract, code, mem, tmp_path / "stage0-multi")
    bridge = InProcessARBridge(cfg, refresh_briefs=False, admission_verified=True)
    client = BatchModelClient(_ScriptedBackend([]), build_system_contract())
    with enter_scratch_transaction(cfg, bridge, client) as (tx, scfg, sbr):
        s0 = run_stage0(scfg, sbr, system_prompt=build_system_contract(), prompt_budget=16_000)
        assert any(
            item["worklistItemKind"] == "touched_invariant" and item["invariantId"] == "INV-A1B2C3"
            for item in s0.bundle["linkedItems"]
        )
        assert len(s0.bundle["obligations"]["worklistItems"]) >= 2
        assert s0.assumption_materialization["ok"] is True
        assert s0.assumption_materialization["wrote"] is True
        assert tx.validate_authorized_effects(leaf_id="261222-FV3-L1") == []

        val = validate_tree(
            knowledge_tree_from_directory(tx.active_memory_root),
            bases=(knowledge_tree_from_directory(mem),),
            code=CodeDirectory(label="code", root=code),
        )
        assert val.refusals == (), val.refusals

        asm_files = sorted((tx.active_memory_root / "knowledge" / "assumptions").glob("ASM-*.json"))
        assert len(asm_files) == 1
        rec = AssumptionRecord.model_validate(json.loads(asm_files[0].read_text("utf-8")))
        assert rec.proposition == w_entry["proposition"]
        assert rec.attributions[0].assertionDigest == d1
        matched = current_assessment_for(rec.assessments, d1)
        assert matched is not None and matched.stance == "accepted"
