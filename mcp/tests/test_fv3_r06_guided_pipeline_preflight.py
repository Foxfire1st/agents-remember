"""Focused tests for deterministic read-only formal-verification preflight refusal."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from _user_settings_guard import user_settings_path_for_write
from agents_remember.application.curation_pipeline.formal_preflight import (
    FORMAL_VERIFICATION_REQUIRED,
    evaluate_formal_preflight,
)
from agents_remember.application.role_launch_context import RoleLaunchContext
from agents_remember.application.task_docs.task_doc_route_review import (
    candidate_identity_for_review,
)
from agents_remember.cli.curate import run as run_curate_command
from agents_remember.cli.paseo_launch import StartingAgent
from agents_remember.cli.pipeline.curate_execution import execute_pipeline_receipt
from agents_remember.cli.pipeline.delivery_handoff import compose_failure_notice
from agents_remember.cli.pipeline.intake import (
    determine_direct_start_intake,
    handle_pipeline_role_message,
    open_held_pipeline_seat,
    preflight_held_pipeline_intake,
)
from agents_remember.cli.pipeline.repair import REPAIR_VERDICT_SCHEMA
from agents_remember.cli.pipeline.seat_store import (
    GUIDED_PIPELINE_EXECUTION_KIND,
    PipelineSeatStore,
)
from agents_remember.cli.role_held_messages import _DrainBatch
from agents_remember.cli.role_launch_receipts import _receipt_path
from agents_remember.cli.role_message_delivery import _Refused
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, RepositoryScope
from agents_remember.memory_quality.verification.manifest import load_toolchain_manifest
from agents_remember.models.curation_pipeline.contracts import RepairDirective
from agents_remember.models.knowledge_files import canonical_text, record_path
from agents_remember.models.knowledge_files.formal import (
    formal_bytes_sha256,
    formal_declaration_digest,
)
from agents_remember.models.role_agents import RoleMessageCall
from agents_remember.models.role_launcher import RoleSelection
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.models.verification.manifest import formal_source_closure_sha256
from agents_remember.tasks import TaskDocument, read_task_doc, write_task_doc
from agents_remember.tasks.document_refs import ResolvedTaskDocument
from agents_remember.tasks.route_review import (
    ReviewFinding,
    ReviewRound,
    ReviewState,
)
from agents_remember.worktrees.modules.git import worktree_candidate_tree
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract
from fastapi import HTTPException

_REPO = "demo"
_TASK = "261222_fv6_preflight"
_LEAF = "261222-FV6-L1"
_MANIFEST = load_toolchain_manifest()
_RES_ID = _MANIFEST.resolutionId
_SRC_BEND = "knowledge/formal-sources/balance/spec.bend"
_BEND_V1 = b"import Base\n\nlaw smoke_add_zero:\n  {0n == 0n : Nat}\n"
_BEND_SHA_V1 = formal_bytes_sha256(_BEND_V1)
_CLOSURE_V1 = formal_source_closure_sha256(_SRC_BEND, [(_SRC_BEND, _BEND_SHA_V1)])
_EMIT_V1 = formal_bytes_sha256(b"emitted-bendtt-preflight")
_KERNEL_V1 = formal_bytes_sha256(b"bendtt-kernel-preflight")
_DECL_HASH = formal_declaration_digest("smoke__add__zero", "{0n == 0n : Nat}")
_INV_ID = "INV-AAAAAA"
_PPK_ID = "PPK-BBBBBB"
_FCL_ID = "FCL-CCCCCC"
_CODE_CORE = "pkg/core.py"
_CODE_OTHER = "pkg/other.py"


def _git(root: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        env={"PATH": "/usr/bin:/bin:/usr/local/bin", "HOME": str(root), "GIT_CONFIG_NOSYSTEM": "1"},
    )
    if res.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {res.stderr.strip()}")
    return res.stdout.strip()


def _commit_files(root: Path, files: Mapping[str, str | bytes | None], message: str) -> str:
    for rel, content in files.items():
        target = root / rel
        if content is None:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                target.write_bytes(content)
            else:
                target.write_text(content, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "--allow-empty", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _tree_sha(root: Path, tmp_path: Path, tag: str) -> str:
    return worktree_candidate_tree(root, tmp_path / f"idx-{tag}")


def _inv_record() -> dict[str, Any]:
    return {
        "schema": "ar-invariant/v1",
        "id": _INV_ID,
        "revision": 1,
        "origin": {"task": _TASK, "leaf": _LEAF},
        "statement": "Transfer preserves non-negative balances.",
        "applicability": "Transfers.",
        "conditions": [],
        "exclusions": [],
        "supersedes": [],
        "admission": {
            "criteria": ["prevents_costly_mistake"],
            "justification": "Prevents negative balances.",
        },
    }


def _ppk_record(
    *, outcome: str = "passed", neg_ok: bool = True, sha: str = _BEND_SHA_V1
) -> dict[str, Any]:
    closure = formal_source_closure_sha256(_SRC_BEND, [(_SRC_BEND, sha)])
    return {
        "schema": "ar-proof-package/v1",
        "id": _PPK_ID,
        "revision": 1,
        "title": "Balance proof package",
        "origin": {"task": _TASK, "leaf": _LEAF},
        "engine": "bend2",
        "toolchainResolutionId": _RES_ID,
        "entrypoint": _SRC_BEND,
        "sourceFiles": [{"path": _SRC_BEND, "sha256": sha}],
        "latestRun": {
            "outcome": outcome,
            "executedAt": "2026-12-28T08:00:00Z",
            "resolutionId": _RES_ID,
            "sourceClosureSha256": closure,
            "emittedBendttSha256": _EMIT_V1,
            "kernelBinarySha256": _KERNEL_V1,
            "negativeControlPassed": neg_ok,
            "runnerRole": "curator",
            "checkedDeclarations": [
                {
                    "name": "smoke_add_zero",
                    "emittedName": "smoke__add__zero",
                    "declarationDigest": _DECL_HASH,
                }
            ],
        },
    }


def _fcl_record(*, status: str | None = None) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema": "ar-formal-claim/v1",
        "id": _FCL_ID,
        "revision": 1,
        "title": "Balance claim",
        "origin": {"task": _TASK, "leaf": _LEAF},
        "packageId": _PPK_ID,
        "declarationName": "smoke_add_zero",
        "declarationDigest": _DECL_HASH,
        "covers": {
            "targetId": _INV_ID,
            "targetRevision": 1,
            "clauseSummary": "Transfer preserves non-negative balances.",
            "uncoveredClauses": [],
        },
        "assumptions": [],
        "codeScope": [_CODE_CORE],
        "dependsOnClaims": [],
    }
    if status is not None:
        doc["status"] = status
    return doc


@dataclass(frozen=True)
class _PreflightEnv:
    root: Path
    coord: Path
    config: McpRuntimeConfig
    contract: WorktreeContract
    code_wt: Path
    mem_wt: Path
    task_json: Path
    master_ref: TaskDocumentRef
    leaf_ref: TaskDocumentRef


def _build_env(
    tmp_path: Path,
    *,
    base_formal: bool = False,
    proof_required: tuple[str, ...] = (),
) -> _PreflightEnv:
    coord = tmp_path / "coord"
    code_repo = tmp_path / _REPO
    mem_repo = coord / "memory-repos" / f"ar-{_REPO}"
    task_root = coord / "tasks" / _REPO / _TASK
    enclosure = task_root / "enclosures" / _LEAF.lower()
    worktree_group = coord / "worktrees" / _REPO / "leaf-1"
    code_wt = worktree_group / "code"
    mem_wt = worktree_group / "memory"
    for d in (
        coord,
        code_repo,
        mem_repo,
        enclosure,
        worktree_group,
        coord / "temp",
        coord / "logs",
    ):
        d.mkdir(parents=True, exist_ok=True)
    for repo_dir in (code_repo, mem_repo):
        _git(repo_dir, "init", "-q", "-b", "main")
        _git(repo_dir, "config", "user.email", "test@example.invalid")
        _git(repo_dir, "config", "user.name", "preflight test")
    code_base = _commit_files(
        code_repo,
        {_CODE_CORE: "def f(x):\n    return x\n", _CODE_OTHER: "def g(x):\n    return x\n"},
        "base code",
    )
    _git(code_repo, "update-ref", "refs/remotes/origin/main", code_base)
    _git(code_repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    _git(code_repo, "worktree", "add", "-q", "-b", "ar/leaf-1", code_wt.as_posix(), "main")
    mem_files: dict[str, str | bytes | None] = {
        "knowledge/layout.json": canonical_text(
            {"schema": "ar-memory-layout/v2", "conversion": "v2"}
        ),
        record_path("invariant", _INV_ID, "balance-holds"): canonical_text(_inv_record()),
    }
    if base_formal:
        mem_files[_SRC_BEND] = _BEND_V1
        mem_files[record_path("proof_package", _PPK_ID, "balance-pkg")] = canonical_text(
            _ppk_record()
        )
        mem_files[record_path("formal_claim", _FCL_ID, "balance-claim")] = canonical_text(
            _fcl_record()
        )
    mem_base = _commit_files(mem_repo, mem_files, "base memory")
    _git(mem_repo, "update-ref", "refs/remotes/origin/main", mem_base)
    _git(mem_repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    _git(mem_repo, "worktree", "add", "-q", "-b", "ar/leaf-1", mem_wt.as_posix(), "main")
    contract_path = enclosure / "series-contract.md"
    contract_path.write_text(
        "\n".join(
            [
                "---",
                "schema: ar-series-contract/v1",
                "schemaVersion: 1.0",
                "kind: leaf",
                f"task_id: {_TASK.upper()}",
                f"task_name: {_TASK}",
                f"repo_name: {_REPO}",
                "workflow_kind: light-task",
                "memory_mode: external",
                "coordination:",
                f"  root: {coord.as_posix()}",
                f"  task_root: {task_root.as_posix()}",
                f"  series_contract_path: {contract_path.as_posix()}",
                f"  task_artifact: {(task_root / 'task.md').as_posix()}",
                f"  worktree_group: {worktree_group.as_posix()}",
                f"  leaf_id: {_LEAF}",
                "code:",
                f"  repo_path: {code_repo.as_posix()}",
                "  source_branch: main",
                "  work_branch: ar/leaf-1",
                f"  base_commit: {code_base}",
                f"  worktree: {code_wt.as_posix()}",
                "memory:",
                "  mode: external",
                f"  repo_path: {mem_repo.as_posix()}",
                "  source_branch: main",
                "  work_branch: ar/leaf-1",
                f"  base_commit: {mem_base}",
                f"  worktree: {mem_wt.as_posix()}",
                f"  ledger: {(mem_wt / 'memory.md').as_posix()}",
                "---",
                "",
            ]
        ),
        encoding="utf-8",
    )
    write_task_doc(
        task_root,
        TaskDocument(
            kind="master",
            id="261222-FV6",
            slug="task",
            title="FV6 Preflight Master",
            repo=_REPO,
            createdAt="2026-12-28T08:00:00Z",
            status="inProgress",
            objective="Test formal preflight.",
            nonGoals="None.",
            requirements=["R1"],
            design="Design.",
            acceptance="Acceptance.",
        ),
    )
    leaf_json = task_root / "01_leaf.json"
    write_task_doc(
        task_root,
        TaskDocument(
            kind="subTask",
            id=_LEAF,
            slug="01_leaf",
            title="FV6 Leaf",
            repo=_REPO,
            createdAt="2026-12-28T08:00:00Z",
            master="task.md",
            status="inProgress",
            objective="Test leaf.",
            nonGoals="None.",
            requirements=["R1"],
            design="Design.",
            acceptance="Acceptance.",
            proofRequiredTargets=proof_required,
        ),
    )
    settings_path = tmp_path / "ar-settings.json"
    settings_payload = {
        "coordinationRoot": coord.as_posix(),
        "workspaceRoot": tmp_path.as_posix(),
        "transcriptRoot": (coord / "logs").as_posix(),
        "repositories": {_REPO: {"path": code_repo.as_posix(), "memoryRoot": mem_repo.as_posix()}},
    }
    settings_path.write_text(json.dumps(settings_payload), encoding="utf-8")
    agentic_path = user_settings_path_for_write()
    agentic_path.parent.mkdir(parents=True, exist_ok=True)
    agentic_path.write_text(
        json.dumps(
            {
                "orchestration": {
                    "curatorPipeline": {
                        "profiles": {
                            "local-qwen": {
                                "kind": "openai_compatible",
                                "baseUrl": "http://127.0.0.1:8080/v1",
                                "model": "qwen3-coder",
                                "maxContext": 32768,
                            }
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    config = McpRuntimeConfig(
        config_path=settings_path,
        coordination_root=coord,
        workspace_root=tmp_path,
        transcript_root=coord / "logs",
        repositories={_REPO: RepositoryScope(repo_id=_REPO, path=code_repo, memory_root=mem_repo)},
    )
    return _PreflightEnv(
        root=tmp_path,
        coord=coord,
        config=config,
        contract=load_contract(contract_path),
        code_wt=code_wt,
        mem_wt=mem_wt,
        task_json=leaf_json,
        master_ref=TaskDocumentRef(repository=_REPO, path=f"{_TASK}/task.json"),
        leaf_ref=TaskDocumentRef(repository=_REPO, path=f"{_TASK}/01_leaf.json"),
    )


def _write_receipt(
    env: _PreflightEnv,
    *,
    status: str,
    intake_mode: str | None = "reviewer-checked",
    repair_verdict_path: Path | None = None,
    memory_tree: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    selection = RoleSelection(
        role="curator", masterDocumentRef=env.master_ref, taskDocumentRef=env.leaf_ref
    )
    rpath = _receipt_path(env.config, selection)
    req_id = str(uuid.uuid4())
    agent_id = str(uuid.uuid4())
    report_path = env.coord / "tasks" / _REPO / _TASK / "notes" / "reports" / "curator.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    receipt: dict[str, Any] = {
        "schema": "ar-role-execution/v1",
        "requestId": req_id,
        "agentId": agent_id,
        "role": "curator",
        "operation": "curation",
        "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
        "status": status,
        "heldSeat": status == "held",
        "heldStoreGeneration": 1,
        "repairRound": 1,
        "pipelineProfile": "local-qwen",
        "selection": selection.model_dump(mode="json", by_alias=True),
        "workspace": {"contractPath": env.contract.contract_path.as_posix()},
        "report": {"path": report_path.as_posix(), "canonicalPath": report_path.as_posix()},
        "pipelineLaunchSpec": {
            "coordinationRoot": env.coord.as_posix(),
            "worktreeGroup": env.contract.worktree_group.as_posix(),
            "repoId": _REPO,
            "contractPath": env.contract.contract_path.as_posix(),
            "configPath": env.config.config_path.as_posix(),
            "profileName": "local-qwen",
            "profileKind": "openai_compatible",
            "profileTarget": "http://127.0.0.1:8080/v1",
            "profileModel": "qwen3-coder",
            "leafId": _LEAF,
            "scratchRoot": (env.contract.worktree_group / "scratch").as_posix(),
        },
        "updatedAt": "2026-12-28T08:05:00Z",
    }
    if intake_mode is not None:
        receipt["intakeMode"] = intake_mode
    if memory_tree is not None:
        receipt["pipelineOutcome"] = {
            "status": "completed",
            "stopReason": "completed",
            "codeTree": _tree_sha(env.code_wt, env.root, "code"),
            "memoryTree": memory_tree,
        }
    if repair_verdict_path is not None:
        raw_v = json.loads(repair_verdict_path.read_text(encoding="utf-8"))
        if isinstance(raw_v, dict):
            raw_v.setdefault("receiptRequestId", req_id)
            raw_v.setdefault("receiptAgentId", agent_id)
            repair_verdict_path.write_text(json.dumps(raw_v), encoding="utf-8")
        receipt["repairRound"] = 2
        receipt["repairVerdictPath"] = repair_verdict_path.as_posix()
        receipt["repairVerdictSha256"] = hashlib.sha256(
            repair_verdict_path.read_bytes()
        ).hexdigest()
    assert PipelineSeatStore.create_new(rpath, receipt)
    return rpath, receipt


def test_trigger1_proof_required_targets_refuses_all_entry_points_read_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env = _build_env(tmp_path, proof_required=(_INV_ID,))
    before_mem = _tree_sha(env.mem_wt, tmp_path, "before-t1")

    res = evaluate_formal_preflight(env.contract)
    assert res.refuse is True
    assert [t.code for t in res.triggers] == ["proof_required_targets"]
    assert res.triggers[0].targets == (_INV_ID,)
    assert "step_up" in res.next_action

    # Direct start (even standalone Dashboard without Reviewer) refuses before receipt creation.
    doc = read_task_doc(env.task_json)
    master_doc = read_task_doc(env.coord / "tasks" / _REPO / _TASK / "task.json")
    resolved_leaf = ResolvedTaskDocument(env.leaf_ref, env.task_json, doc)
    ctx = RoleLaunchContext(
        role="curator",
        sprint=None,
        master=ResolvedTaskDocument(
            env.master_ref, env.coord / "tasks" / _REPO / _TASK / "task.json", master_doc
        ),
        task=resolved_leaf,
        effective_task=resolved_leaf,
    )
    with pytest.raises(HTTPException) as exc_info:
        determine_direct_start_intake(env.config, ctx, env.contract, started_by=None)
    assert exc_info.value.status_code == 409
    assert FORMAL_VERIFICATION_REQUIRED in str(exc_info.value.detail)

    # Direct CLI `agents-remember curate` refuses exit 2 before touching backend or memory.
    ns = argparse.Namespace(
        check=False,
        contract=env.contract.contract_path,
        out=tmp_path / "cli-out",
        config=env.config.config_path,
        profile="local-qwen",
    )
    with patch(
        "agents_remember.cli.curate.build_backend",
        side_effect=AssertionError("must not call backend"),
    ):
        rc = run_curate_command(ns)
    assert rc == 2
    assert FORMAL_VERIFICATION_REQUIRED in capsys.readouterr().out

    # Detached execute_pipeline_receipt settles failed via PipelineSeatStore + delivery_intents
    # without calling build_backend or mutating candidate memory.
    rpath, _receipt = _write_receipt(env, status="running", intake_mode="standalone-dashboard")
    with (
        patch(
            "agents_remember.cli.pipeline.curate_execution.build_backend",
            side_effect=AssertionError("must not call backend"),
        ),
        patch(
            "agents_remember.cli.pipeline.curate_outcome.drain_pipeline_delivery_intents"
        ) as drain_mock,
    ):
        exec_rc = execute_pipeline_receipt(rpath)
    assert exec_rc == 1
    settled = PipelineSeatStore.read_locked(rpath)
    assert settled is not None
    assert settled["status"] == "failed"
    assert settled["stopReason"] == FORMAL_VERIFICATION_REQUIRED
    assert settled["pipelineOutcome"]["lastStage"] == "preflight"
    assert drain_mock.called
    assert _tree_sha(env.mem_wt, tmp_path, "after-t1") == before_mem


def test_trigger2_tree_formal_graph_view_covers_added_touched_removed_stale_and_clean(
    tmp_path: Path,
) -> None:
    # Negative control: untouched verified FCL/PPK with unrelated code edit does NOT refuse.
    clean_env = _build_env(tmp_path / "clean", base_formal=True)
    (clean_env.code_wt / _CODE_OTHER).write_text("def g(x):\n    return x + 1\n", encoding="utf-8")
    clean_res = evaluate_formal_preflight(clean_env.contract)
    assert clean_res.refuse is False

    # Touched active FCL via codeScope edit -> refuses.
    (clean_env.code_wt / _CODE_CORE).write_text("def f(x):\n    return x + 2\n", encoding="utf-8")
    touched_res = evaluate_formal_preflight(clean_env.contract)
    assert touched_res.refuse is True
    assert _FCL_ID in touched_res.triggers[0].targets

    # Added standalone active PPK (zero FCL records) -> refuses.
    add_env = _build_env(tmp_path / "added", base_formal=False)
    (add_env.mem_wt / _SRC_BEND).parent.mkdir(parents=True, exist_ok=True)
    (add_env.mem_wt / _SRC_BEND).write_bytes(_BEND_V1)
    ppk_path = add_env.mem_wt / record_path("proof_package", _PPK_ID, "balance-pkg")
    ppk_path.parent.mkdir(parents=True, exist_ok=True)
    ppk_path.write_text(canonical_text(_ppk_record()), encoding="utf-8")
    added_res = evaluate_formal_preflight(add_env.contract)
    assert added_res.refuse is True
    assert _PPK_ID in added_res.triggers[0].targets

    # Removed active FCL -> refuses.
    rem_env = _build_env(tmp_path / "removed", base_formal=True)
    (rem_env.mem_wt / record_path("formal_claim", _FCL_ID, "balance-claim")).unlink()
    rem_res = evaluate_formal_preflight(rem_env.contract)
    assert rem_res.refuse is True
    assert _FCL_ID in rem_res.triggers[0].targets

    # Stale active PPK (negativeControlPassed=False in base & candidate) -> refuses.
    stale_env = _build_env(tmp_path / "stale", base_formal=False)
    _commit_files(
        stale_env.mem_wt,
        {
            _SRC_BEND: _BEND_V1,
            record_path("proof_package", _PPK_ID, "balance-pkg"): canonical_text(
                _ppk_record(neg_ok=False)
            ),
        },
        "stale ppk",
    )
    stale_res = evaluate_formal_preflight(stale_env.contract)
    assert stale_res.refuse is True
    assert _PPK_ID in stale_res.triggers[0].targets


def test_trigger3_memory_block_formal_directive_and_held_wake_route_via_delivery_intents(
    tmp_path: Path,
) -> None:
    env = _build_env(tmp_path, base_formal=False)
    before_mem = _tree_sha(env.mem_wt, tmp_path, "before-t3")
    verdict_md = env.coord / "tasks" / _REPO / _TASK / "notes" / "reports" / "mem-r1.md"
    verdict_md.parent.mkdir(parents=True, exist_ok=True)
    verdict_md.write_text("# Memory Review BLOCK\n", encoding="utf-8")

    # Record canonical memory BLOCK with a PPK-* RepairDirective on task_doc.
    doc = read_task_doc(env.task_json)
    mem_state = ReviewState(
        round=1,
        remainingFindingIds=["MF-1"],
        recordedRounds=[
            ReviewRound(
                round=1,
                kind="memory",
                verdict="block",
                verdictRef="notes/reports/mem-r1.md",
                memoryTree=before_mem,
                findingsRemain=True,
            ),
        ],
        baselineFindings=[
            ReviewFinding(
                findingId="MF-1",
                description="Refresh proof package latestRun digest.",
                directives=[RepairDirective(action="update_record", target=_PPK_ID)],
            ),
        ],
    )
    write_task_doc(env.task_json.parent, doc.model_copy(update={"memoryReviewState": mem_state}))

    # Create a completed Curator receipt + live Reviewer receipt + dummy checkpoint.
    rpath, receipt = _write_receipt(env, status="completed", memory_tree=before_mem)
    ckpt = env.contract.worktree_group / "scratch" / "post_mqc_checkpoint.json"
    ckpt.parent.mkdir(parents=True, exist_ok=True)
    ckpt.write_text("{}", encoding="utf-8")
    receipt["pipelineOutcome"]["checkpointPath"] = ckpt.as_posix()
    PipelineSeatStore.transition(
        rpath, None, lambda cur: {**cur, "pipelineOutcome": receipt["pipelineOutcome"]}
    )
    latest_rec = PipelineSeatStore.read_locked(rpath)
    assert latest_rec is not None

    rev_sel = RoleSelection(
        role="reviewer", masterDocumentRef=env.master_ref, taskDocumentRef=env.leaf_ref
    )
    rev_id = str(uuid.uuid4())
    rev_path = _receipt_path(env.config, rev_sel)
    rev_path.parent.mkdir(parents=True, exist_ok=True)
    rev_path.write_text(
        json.dumps(
            {
                "schema": "ar-role-execution/v1",
                "requestId": str(uuid.uuid4()),
                "agentId": rev_id,
                "role": "reviewer",
                "status": "completed",
                "selection": rev_sel.model_dump(mode="json", by_alias=True),
                "execution": {"kind": "paseo-agent", "agentId": rev_id},
            }
        ),
        encoding="utf-8",
    )

    sender = StartingAgent(agent_id=rev_id, role="reviewer", subject=_LEAF)
    call = RoleMessageCall(agent_id=latest_rec["agentId"], text="BLOCK MF-1")
    with (
        patch(
            "agents_remember.cli.pipeline.repair.reconfirm_observer_for_repair_round",
            side_effect=AssertionError("must refuse before observer"),
        ),
        patch(
            "agents_remember.cli.pipeline.delivery_intents.drain_pipeline_delivery_intents"
        ) as drain_mock,
        pytest.raises(_Refused) as refused,
    ):
        handle_pipeline_role_message(env.config, call, sender, rpath, latest_rec)
    assert FORMAL_VERIFICATION_REQUIRED in refused.value.detail
    assert _PPK_ID in refused.value.detail
    assert drain_mock.called
    settled = PipelineSeatStore.read_locked(rpath)
    assert settled is not None
    assert settled["status"] == "failed"
    assert settled["stopReason"] == FORMAL_VERIFICATION_REQUIRED
    deliveries = settled.get("pipelineDeliveries") or []
    assert any(
        d.get("recipientRole") == "manager" and d.get("purpose") == "terminal_failure"
        for d in deliveries
    )
    assert _tree_sha(env.mem_wt, tmp_path, "after-t3") == before_mem

    # Non-formal directive does NOT trigger formal preflight.
    non_formal = evaluate_formal_preflight(
        env.contract, repair_directives=({"action": "update_record", "target": _INV_ID},)
    )
    assert non_formal.refuse is False

    # Failure notice composer formats full-capability Curator step-up guidance for Manager & Reviewer.
    mgr_compact, mgr_body = compose_failure_notice(
        env.config,
        settled,
        deliveries[0],
        {"role": "manager", "agentId": str(uuid.uuid4())},
    )
    assert "step_up=" in mgr_body and FORMAL_VERIFICATION_REQUIRED in mgr_compact
    rev_compact, _rev_body = compose_failure_notice(
        env.config,
        settled,
        {**deliveries[0], "recipientRole": "reviewer"},
        {"role": "reviewer", "agentId": rev_id},
    )
    assert "full-capability Curator" in rev_compact


def _write_detached_formal_verdict(tmp_path: Path, env: _PreflightEnv) -> Path:
    vjson = tmp_path / "detached-repair" / "repair_verdict.json"
    vjson.write_text(
        json.dumps(
            {
                "schema": REPAIR_VERDICT_SCHEMA,
                "reviewRound": 1,
                "repairRound": 2,
                "checkpointPath": (tmp_path / "detached-repair" / "ckpt.json").as_posix(),
                "expectedMemoryTree": _tree_sha(env.mem_wt, tmp_path, "det-mem"),
                "expectedCodeTree": _tree_sha(env.code_wt, tmp_path, "det-code"),
                "leafId": _LEAF,
                "contractPath": env.contract.contract_path.as_posix(),
                "remainingFindingIds": ["MF-2"],
                "sealedFindings": [
                    {
                        "findingId": "MF-2",
                        "directives": [{"action": "update_record", "target": _FCL_ID}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return vjson


def test_held_wake_and_detached_repair_verdict_refuse_before_mutation(tmp_path: Path) -> None:
    env = _build_env(tmp_path, proof_required=(_INV_ID,))
    before_mem = _tree_sha(env.mem_wt, tmp_path, "before-held")

    # Set up passing code review so held wake passes code-PASS auth and hits formal preflight.
    code_verdict = env.coord / "tasks" / _REPO / _TASK / "notes" / "reports" / "code-pass.md"
    code_verdict.parent.mkdir(parents=True, exist_ok=True)
    code_verdict.write_text("# Code Review PASS\n", encoding="utf-8")
    cand_id = candidate_identity_for_review(env.config, env.contract, _REPO, {})
    doc = read_task_doc(env.task_json)
    write_task_doc(
        env.task_json.parent,
        doc.model_copy(
            update={
                "reviewState": ReviewState(
                    round=1,
                    candidateIdentity=cand_id,
                    recordedRounds=[
                        ReviewRound(
                            round=1,
                            kind="code",
                            verdict="pass",
                            verdictRef="notes/reports/code-pass.md",
                            findingsRemain=False,
                            producerChecksConfirmed=True,
                        ),
                    ],
                )
            }
        ),
    )
    rev_sel = RoleSelection(
        role="reviewer", masterDocumentRef=env.master_ref, taskDocumentRef=env.leaf_ref
    )
    rev_id = str(uuid.uuid4())
    rev_path = _receipt_path(env.config, rev_sel)
    rev_path.parent.mkdir(parents=True, exist_ok=True)
    rev_path.write_text(
        json.dumps(
            {
                "schema": "ar-role-execution/v1",
                "requestId": str(uuid.uuid4()),
                "agentId": rev_id,
                "role": "reviewer",
                "status": "completed",
                "selection": rev_sel.model_dump(mode="json", by_alias=True),
                "execution": {"kind": "paseo-agent", "agentId": rev_id},
            }
        ),
        encoding="utf-8",
    )
    rpath, held_rec = _write_receipt(env, status="held", intake_mode=None)
    sender = StartingAgent(agent_id=rev_id, role="reviewer", subject=_LEAF)
    with patch(
        "agents_remember.cli.pipeline.delivery_intents.drain_pipeline_delivery_intents"
    ) as drain_mock:
        refusal = preflight_held_pipeline_intake(
            env.config, sender, held_rec, "Code PASS verdict: notes/reports/code-pass.md"
        )
    assert refusal is not None
    assert refusal["ok"] is False
    assert FORMAL_VERIFICATION_REQUIRED in refusal["detail"]
    assert drain_mock.called
    settled = PipelineSeatStore.read_locked(rpath)
    assert settled is not None and settled["status"] == "failed"

    # Detached repair execution with FCL-* directive in repair_verdict.json also refuses cleanly.
    env2 = _build_env(tmp_path / "detached-repair", base_formal=False)
    vjson = _write_detached_formal_verdict(tmp_path, env2)
    rpath2, _ = _write_receipt(
        env2, status="running", intake_mode="standalone-dashboard", repair_verdict_path=vjson
    )
    with (
        patch(
            "agents_remember.cli.pipeline.curate_execution.build_backend",
            side_effect=AssertionError("must not call backend"),
        ),
        patch("agents_remember.cli.pipeline.curate_outcome.drain_pipeline_delivery_intents"),
    ):
        rc2 = execute_pipeline_receipt(rpath2, repair_verdict_path=vjson)
    assert rc2 == 1
    settled2 = PipelineSeatStore.read_locked(rpath2)
    assert settled2 is not None and settled2["stopReason"] == FORMAL_VERIFICATION_REQUIRED
    assert _FCL_ID in settled2["detail"]
    assert _tree_sha(env.mem_wt, tmp_path, "after-held") == before_mem


def test_open_held_pipeline_seat_refuses_formal_before_spawn(tmp_path: Path) -> None:
    env = _build_env(tmp_path, proof_required=(_INV_ID,))
    before_mem = _tree_sha(env.mem_wt, tmp_path, "before-open-held")

    code_verdict = env.coord / "tasks" / _REPO / _TASK / "notes" / "reports" / "code-pass.md"
    code_verdict.parent.mkdir(parents=True, exist_ok=True)
    code_verdict.write_text("# Code Review PASS\n", encoding="utf-8")
    cand_id = candidate_identity_for_review(env.config, env.contract, _REPO, {})
    doc = read_task_doc(env.task_json)
    write_task_doc(
        env.task_json.parent,
        doc.model_copy(
            update={
                "reviewState": ReviewState(
                    round=1,
                    candidateIdentity=cand_id,
                    recordedRounds=[
                        ReviewRound(
                            round=1,
                            kind="code",
                            verdict="pass",
                            verdictRef="notes/reports/code-pass.md",
                            findingsRemain=False,
                            producerChecksConfirmed=True,
                        ),
                    ],
                )
            }
        ),
    )
    rev_sel = RoleSelection(
        role="reviewer", masterDocumentRef=env.master_ref, taskDocumentRef=env.leaf_ref
    )
    rev_id = str(uuid.uuid4())
    rev_path = _receipt_path(env.config, rev_sel)
    rev_path.parent.mkdir(parents=True, exist_ok=True)
    rev_path.write_text(
        json.dumps(
            {
                "schema": "ar-role-execution/v1",
                "requestId": str(uuid.uuid4()),
                "agentId": rev_id,
                "role": "reviewer",
                "status": "completed",
                "selection": rev_sel.model_dump(mode="json", by_alias=True),
                "execution": {"kind": "paseo-agent", "agentId": rev_id},
            }
        ),
        encoding="utf-8",
    )
    rpath, held_rec = _write_receipt(env, status="held", intake_mode=None)
    msg_row = {
        "id": "m-open-1",
        "senderAgentId": rev_id,
        "senderRole": "reviewer",
        "text": "Code PASS verdict: notes/reports/code-pass.md",
    }

    class _FakeTx:
        def __init__(self, rec: dict[str, Any]) -> None:
            self.receipt = rec

        def __enter__(self) -> _FakeTx:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

    batch = _DrainBatch(
        env.config,
        rpath,
        held_rec,
        env.contract.worktree_group.as_posix(),
        held_rec["agentId"],
        [msg_row],
        "claim-formal",
    )
    with (
        patch("agents_remember.cli.role_held_messages._confirmed", return_value=[msg_row]),
        patch(
            "agents_remember.cli.role_held_store.open_held_store",
            side_effect=lambda _r: _FakeTx(held_rec),
        ),
        patch("agents_remember.cli.role_held_store._release_claim") as release_mock,
        patch(
            "agents_remember.cli.pipeline.intake.spawn_pipeline_worker",
            side_effect=AssertionError("must not spawn worker"),
        ),
        patch(
            "agents_remember.cli.pipeline.delivery_intents.drain_pipeline_delivery_intents"
        ) as drain_mock,
    ):
        outcome = open_held_pipeline_seat(batch)
    assert outcome["outcome"] == "cannot-open"
    assert FORMAL_VERIFICATION_REQUIRED in outcome["detail"]
    assert release_mock.called and drain_mock.called
    settled = PipelineSeatStore.read_locked(rpath)
    assert settled is not None
    assert settled["status"] == "failed"
    assert settled["stopReason"] == FORMAL_VERIFICATION_REQUIRED
    assert _tree_sha(env.mem_wt, tmp_path, "after-open-held") == before_mem
