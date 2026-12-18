"""End-to-end integration proofs for L93-R1..L93-R4 over real Git repositories.

Covers crossing-closed routes (fast-forward refusal, merge close, parked .sync/memory KIC exemption,
no-base KIC Day-0 refusal), base-unchanged foreign open history & inheritedOpenHistory, 31+1+1
rule-grouped refusal with durable log, hard-refuse matrix, crash-safe post-landing-debt sidecar
staging on both sides of landing_record publication, pre-PR head attestation verification,
final-vs-standing master unrecorded-landing enforcement, and retire_master postLandingDebt carryover.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from agents_remember.application.knowledge_gate.landing import _master_history_ownership_check
from agents_remember.application.task_docs.task_doc_tools import (
    TaskDocCall,
    TaskDocEdit,
    TaskDocTarget,
    task_doc_tool,
)
from agents_remember.application.tool_answer_log import tool_call_context
from agents_remember.application.worktree_services import build_default_worktree_services
from agents_remember.application.worktree_tools import LandedCommits
from agents_remember.kernel.primitives.runtime_config import load_config
from agents_remember.mcp.tools.knowledge import (
    IntegrityCheckRequest,
    knowledge_integrity_check_payload,
)
from agents_remember.mcp.tools.task_doc import task_doc_payload
from agents_remember.mcp.tools.worktree import worktree_record_landing_payload
from agents_remember.models.knowledge_files.canonical import canonical_text
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH
from agents_remember.models.task_retirement import MasterRetirementProof
from agents_remember.tasks import SubTaskRef, TaskDocument, read_task_doc, write_task_doc
from agents_remember.worktrees import services as wt_services
from agents_remember.worktrees.integration.landing_debt.sidecar import (
    POST_LANDING_DEBT_FILENAME,
    PRE_PR_ATTESTATION_FILENAME,
    PRE_PR_ATTESTATION_SCHEMA,
    debt_sidecar_path,
    verify_pre_pr_attestation,
)
from agents_remember.worktrees.integration.landing_debt.unrecorded import (
    UNRECORDED_LANDING_CODE,
    unrecorded_landing_refusal,
)
from agents_remember.worktrees.knowledge_gate import LandingGateOutcome
from agents_remember.worktrees.knowledge_validation import PairedCode
from agents_remember.worktrees.modules import landing_record as landing_record_mod
from agents_remember.worktrees.modules import record_landing as record_landing_mod
from agents_remember.worktrees.modules.args import WorktreeArgs
from agents_remember.worktrees.modules.record_landing import record_landing_result
from agents_remember.worktrees.sync_transaction_git import (
    SyncFastForwardValidationError,
    validate_memory_fast_forward,
)
from agents_remember.worktrees.sync_transaction_state import (
    SyncOperationRecord,
    SyncOperationStore,
    SyncSideRecord,
)
from agents_remember.worktrees.worktree_contract import (
    WorktreeContract,
    leaf_enclosure_path,
    load_contract,
    write_contract,
)
from test_history_ownership import OwnershipMaster
from test_knowledge_closeout_gate import ADMITTED, anchor_at, commit, invariant, sidecar
from test_master_end_document_staleness import SRC_A, _Harness
from test_master_retirement import World
from test_record_landing import _commit_on, _fixture, _synced
from test_standalone_master_retirement import REASON, lone

pytestmark = pytest.mark.integration

_REAL_OPEN_CROSSING_PATH = "knowledge/history/261130-FEA-crossing-1.json"


@pytest.fixture(autouse=True)
def _bind_services() -> Iterator[None]:
    wt_services.bind_worktree_services(build_default_worktree_services())
    yield
    wt_services.reset_worktree_services()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=t@example.invalid", "-c", "user.name=T", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _crossing_json(crossing_id: str, *, closed: bool) -> str:
    return canonical_text(
        {"schema": "ar-history/v1", "crossing": crossing_id, "closed": closed, "rows": []}
    )


def _settings_for(contract: WorktreeContract) -> Path:
    settings = contract.code_repo_path.parent / "settings.json"
    if not settings.is_file():
        repo_cfg: dict[str, object] = {
            "codeRepoPath": contract.code_repo_path.as_posix(),
            "memoryMode": contract.memory_mode,
        }
        if contract.memory_repo_path is not None:
            repo_cfg["memoryRepoPath"] = contract.memory_repo_path.as_posix()
        settings.write_text(
            json.dumps(
                {
                    "version": 1,
                    "coordinationRoot": contract.coordination_root.as_posix(),
                    "workspaceRoot": contract.code_repo_path.parent.as_posix(),
                    "retirement": {"autoLandOnIntegration": False},
                    "repositories": {contract.repo_name: repo_cfg},
                }
            ),
            encoding="utf-8",
        )
    return settings


def _publish_upstream(
    contract: WorktreeContract, *, code: bool = True, memory: bool = True
) -> None:
    if code:
        head = _git(contract.code_repo_path, "rev-parse", contract.code_work_branch)
        _git(
            contract.code_repo_path,
            "update-ref",
            f"refs/remotes/origin/{contract.code_source_branch}",
            head,
        )
    if memory and contract.memory_repo_path is not None:
        mhead = _git(contract.memory_repo_path, "rev-parse", contract.memory_work_branch)
        _git(
            contract.memory_repo_path,
            "update-ref",
            f"refs/remotes/origin/{contract.memory_source_branch}",
            mhead,
        )


def _set_master_leaf_statuses(contract: WorktreeContract, statuses: list[tuple[str, str]]) -> None:
    doc = read_task_doc(contract.task_root / "task.json")
    updated_rows = [
        SubTaskRef(
            number=leaf_id,
            name=f"Leaf {leaf_id}",
            file=f"{leaf_id.lower()}.json",
            status=status,  # type: ignore[arg-type]
        )
        for leaf_id, status in statuses
    ]
    write_task_doc(contract.task_root, doc.model_copy(update={"subTasks": updated_rows}))
    for leaf_id, status in statuses:
        leaf_doc_status = "Completed" if status == "Completed" else "inProgress"
        write_task_doc(
            contract.task_root,
            TaskDocument.model_validate(
                {
                    "id": leaf_id,
                    "slug": leaf_id.lower(),
                    "title": f"Leaf {leaf_id}",
                    "kind": "subTask",
                    "status": leaf_doc_status,
                    "repo": contract.repo_name,
                    "createdAt": "2026-08-15T00:00:00+00:00",
                    "objective": f"Objective for {leaf_id}.",
                    "requirements": [f"Requirement for {leaf_id}."],
                }
            ),
        )


def _write_parked_sync_journal(
    contract: WorktreeContract,
    *,
    parked: Path,
    code_head: str,
    base_head: str,
    incoming_head: str,
) -> None:
    memory = contract.memory_repo_path
    assert memory is not None
    SyncOperationStore(contract.worktree_group).write(
        SyncOperationRecord(
            generation=1,
            contractPath=contract.contract_path.as_posix(),
            contractKind="series",
            taskId=contract.task_id,
            codeBaseFrom=code_head,
            memoryBaseFrom=base_head,
            phase="memory-resolution-required",
            createdAt="2026-12-13T00:00:00+00:00",
            updatedAt="2026-12-13T00:00:00+00:00",
            code=SyncSideRecord(
                side="code",
                repository=contract.code_repo_path.as_posix(),
                worktree=contract.code_repo_path.as_posix(),
                workBranch=contract.code_work_branch,
                sourceBranch=contract.code_source_branch,
                preSyncHead=code_head,
                sourceCommit=code_head,
                backupRef="refs/agents-remember/sync/code/pre",
                sourceBackupRef="refs/agents-remember/sync/code/src",
                baseBackupRef="refs/agents-remember/sync/code/base",
                plan="already-current",
            ),
            memory=SyncSideRecord(
                side="memory",
                repository=memory.as_posix(),
                worktree=parked.as_posix(),
                workBranch=contract.memory_work_branch,
                sourceBranch=contract.memory_source_branch,
                preSyncHead=base_head,
                sourceCommit=incoming_head,
                backupRef="refs/agents-remember/sync/mem/pre",
                sourceBackupRef="refs/agents-remember/sync/mem/src",
                baseBackupRef="refs/agents-remember/sync/mem/base",
                plan="merge",
                crossingHistoryOwner="261130-FEA-crossing-1",
            ),
        )
    )


def test_r1_routes_fast_forward_parked_sync_and_no_base_kic(tmp_path: Path) -> None:
    contract = _fixture(tmp_path)
    memory = contract.memory_repo_path
    assert memory is not None
    base_head = _git(memory, "rev-parse", "super")
    code_head = _git(contract.code_repo_path, "rev-parse", "super")

    # Add an incoming open crossing on a branch to test fast-forward refusal.
    _git(memory, "switch", "-c", "incoming-open", base_head)
    target = memory / _REAL_OPEN_CROSSING_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(_crossing_json("261130-FEA-crossing-1", closed=False), encoding="utf-8")
    _git(memory, "add", "-A")
    _git(memory, "commit", "-q", "-m", "incoming unclosed crossing")
    incoming_head = _git(memory, "rev-parse", "HEAD")

    # 1) Fast-forward sync refuses incoming open crossing (bases[1] never exempts).
    side = SyncSideRecord(
        side="memory",
        repository=memory.as_posix(),
        worktree=memory.as_posix(),
        workBranch="ar/master",
        sourceBranch="super",
        preSyncHead=base_head,
        sourceCommit=incoming_head,
        backupRef="refs/agents-remember/sync/test/pre",
        sourceBackupRef="refs/agents-remember/sync/test/src",
        baseBackupRef="refs/agents-remember/sync/test/base",
        plan="fast-forward",
    )
    with pytest.raises(SyncFastForwardValidationError, match="R93-crossing-closed"):
        validate_memory_fast_forward(
            side,
            paired_code=PairedCode(repository=contract.code_repo_path, commit=code_head),
        )

    # 2) No-base KIC audit refuses an unclosed crossing fixture on Day 0 (L93-R1).
    config = load_config(_settings_for(contract))
    with tool_call_context("knowledge_integrity_check", {}, config=config):
        kic_nobase = knowledge_integrity_check_payload(
            IntegrityCheckRequest(
                memoryRoot=memory.as_posix(),
                codeRoot=contract.code_repo_path.as_posix(),
                baseCommits=(),
            )
        )
    saved_nobase = json.loads(Path(kic_nobase["log"]).read_text(encoding="utf-8"))
    rules = [v["rule"] for v in saved_nobase["validation"]["violations"] if not v["reportOnly"]]
    assert "R93-crossing-closed" in rules

    # 3) Parked .sync/memory KIC exempts ONLY the single active journal-owned crossing file.
    parked = contract.worktree_group / ".sync" / "memory"
    parked.mkdir(parents=True, exist_ok=True)
    (parked / "knowledge" / "history").mkdir(parents=True, exist_ok=True)
    (parked / LAYOUT_MARKER_PATH).write_text(
        canonical_text({"schema": "ar-memory-layout/v2", "conversion": "1"}), encoding="utf-8"
    )
    (parked / _REAL_OPEN_CROSSING_PATH).write_text(
        _crossing_json("261130-FEA-crossing-1", closed=False), encoding="utf-8"
    )
    other_path = "knowledge/history/261213-UNRELATED-crossing-1.json"
    (parked / other_path).write_text(
        _crossing_json("261213-UNRELATED-crossing-1", closed=False), encoding="utf-8"
    )
    _write_parked_sync_journal(
        contract,
        parked=parked,
        code_head=code_head,
        base_head=base_head,
        incoming_head=incoming_head,
    )
    with tool_call_context("knowledge_integrity_check", {}, config=config):
        kic_parked = knowledge_integrity_check_payload(
            IntegrityCheckRequest(
                memoryRoot=parked.as_posix(),
                codeRoot=contract.code_repo_path.as_posix(),
                baseCommits=(),
            )
        )
    saved_parked = json.loads(Path(kic_parked["log"]).read_text(encoding="utf-8"))
    crossing_refusals = [
        v["path"]
        for v in saved_parked["validation"]["violations"]
        if v["rule"] == "R93-crossing-closed" and not v["reportOnly"]
    ]
    assert crossing_refusals == [other_path]


def test_r2_base_unchanged_foreign_open_history_excluded_and_surfaced(tmp_path: Path) -> None:
    master = OwnershipMaster(tmp_path / "r2")
    # Put an untouched foreign closed:false crossing file in BOTH base and landed.
    _git(master.memory, "switch", "-c", "base-with-open", master.memory_base)
    foreign = master.memory / _REAL_OPEN_CROSSING_PATH
    foreign.parent.mkdir(parents=True, exist_ok=True)
    foreign.write_text(_crossing_json("261130-FEA-crossing-1", closed=False), encoding="utf-8")
    _git(master.memory, "add", "-A")
    _git(master.memory, "commit", "-q", "-m", "base carries open crossing")
    base_with_open = _git(master.memory, "rev-parse", "HEAD")

    (master.memory / "knowledge" / "history" / "L1.json").write_text(
        canonical_text({"schema": "ar-history/v1", "leaf": "L1", "closed": True, "rows": []}),
        encoding="utf-8",
    )
    _git(master.memory, "add", "-A")
    _git(master.memory, "commit", "-q", "-m", "land L1 without touching foreign open file")
    landed_with_open = _git(master.memory, "rev-parse", "HEAD")

    leaf_path = leaf_enclosure_path(master.series.task_root, "L1")
    write_contract(
        leaf_path, replace(load_contract(leaf_path), memory_content_commit=landed_with_open)
    )

    req = wt_services.LandingGateRequest(
        memory_repository=master.memory,
        memory_commit=landed_with_open,
        memory_bases=(base_with_open,),
        code_repository=master.code,
        code_commit=master.code_base,
        code_base=master.code_base,
        series_contract=master.series.contract_path.as_posix(),
    )
    findings, inherited = _master_history_ownership_check(req)
    assert findings == []
    assert inherited == (_REAL_OPEN_CROSSING_PATH,)

    # KIC also surfaces inheritedOpenHistory when bases=[base_with_open].
    (master.memory / LAYOUT_MARKER_PATH).write_text(
        canonical_text({"schema": "ar-memory-layout/v2", "conversion": "1"}), encoding="utf-8"
    )
    settings = tmp_path / "settings.json"
    settings.write_text(
        json.dumps(
            {
                "version": 1,
                "coordinationRoot": (tmp_path / "r2" / "coord").as_posix(),
                "workspaceRoot": tmp_path.as_posix(),
                "repositories": {"agents-remember": {}},
            }
        ),
        encoding="utf-8",
    )
    cfg = load_config(settings)
    with tool_call_context("knowledge_integrity_check", {}, config=cfg):
        kic = knowledge_integrity_check_payload(
            IntegrityCheckRequest(
                memoryRoot=master.memory.as_posix(),
                codeRoot=master.code.as_posix(),
                baseCommits=(base_with_open,),
            )
        )
    assert kic.get("inheritedOpenHistory") == [_REAL_OPEN_CROSSING_PATH]

    # Closing the foreign file without ownership MUST STILL BE REFUSED and NEVER in inheritedOpenHistory.
    foreign.write_text(_crossing_json("261130-FEA-crossing-1", closed=True), encoding="utf-8")
    _git(master.memory, "add", "-A")
    _git(master.memory, "commit", "-q", "-m", "close foreign crossing without owner")
    closed_foreign = _git(master.memory, "rev-parse", "HEAD")
    req_closed = replace(req, memory_commit=closed_foreign)
    findings_closed, inherited_closed = _master_history_ownership_check(req_closed)
    assert findings_closed and any(_REAL_OPEN_CROSSING_PATH in f.path for f in findings_closed)
    assert inherited_closed == ()


def _build_mixed_debt_master(
    tmp_path: Path,
) -> tuple[_Harness, str, str, str, str, str, str]:
    h = _Harness.create(tmp_path / "harness", src_branch="super")
    code_base = h.contract.code_base_commit
    _git(h.code, "update-ref", "refs/remotes/origin/super", code_base)
    _git(h.code, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/super")
    _git(h.memory, "update-ref", "refs/remotes/origin/super", h.contract.memory_base_commit)
    _git(h.memory, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/super")

    anchor = anchor_at(h.code, SRC_A, {"kind": "file"}, (h.code / SRC_A).read_bytes())
    _git(h.memory, "switch", "super")
    _git(h.memory, "config", "user.email", "t@example.invalid")
    _git(h.memory, "config", "user.name", "T")
    mb_with_inv = commit(
        h.memory,
        {
            "knowledge/invariants/INV-AAAAAA-tool.json": invariant(
                "INV-AAAAAA", "Tool behavior is preserved.", admission=ADMITTED
            ),
            f"onboarding/{SRC_A}.md": "# Tool\n",
            f"onboarding/{SRC_A}.json": sidecar(
                SRC_A,
                [
                    {
                        "id": "RLZ-A00001",
                        "invariant": "INV-AAAAAA",
                        "anchor": anchor,
                        "role": "primary-authority",
                        "rationale": "Defines tool.",
                    }
                ],
            ),
        },
        trailer=code_base,
    )
    _git(h.memory, "branch", "-f", "ar/master", mb_with_inv)
    h.contract = replace(h.contract, memory_base_commit=mb_with_inv)
    write_contract(h.contract.contract_path, h.contract)
    l1_c, l1_m = h.land_leaf("L1", {SRC_A: "v2-changed\n"}, "L1 edits tool")
    _set_master_leaf_statuses(h.contract, [("L1", "Completed")])
    merged_c, merged_m = h.merge_pair("super", "ar/master", "PR merge master")
    return h, code_base, mb_with_inv, l1_c, l1_m, merged_c, merged_m


def test_r4_post_merge_mixed_debt_and_pre_pr_attestation(tmp_path: Path) -> None:
    h, code_base, mb_with_inv, l1_c, l1_m, merged_c, merged_m = _build_mixed_debt_master(tmp_path)

    # 1) Pre-merge worktree_integrate MUST STILL HARD-REFUSE!
    blocked = h.gate_block(l1_c, l1_m, "worktree_integrate")
    assert blocked is not None and blocked.payload["state"] == "knowledge-gate-refused"

    # 2) Unreachable memory commit MUST HARD-REFUSE!
    _git(h.memory, "switch", "-c", "unmerged-mem", mb_with_inv)
    unmerged_m = commit(h.memory, {}, trailer=merged_c)
    bad_mem = record_landing_result(
        WorktreeArgs(
            contract_path=h.contract.contract_path,
            approved=True,
            landed_code_commit=merged_c,
            landed_memory_content_commit=unmerged_m,
        )
    )
    assert bad_mem.payload["state"] == "refused"
    assert bad_mem.payload["code"] == "commit-not-on-landing-target"

    # 3) Pre-PR attestation: first-parent/base head -> bypassed; merged PR parent -> passed.
    attest_path = h.contract.contract_path.parent / PRE_PR_ATTESTATION_FILENAME
    attest_path.write_text(
        json.dumps(
            {
                "schema": PRE_PR_ATTESTATION_SCHEMA,
                "verdict": "pass",
                "codeHead": code_base,
                "memoryHead": mb_with_inv,
            }
        ),
        encoding="utf-8",
    )
    assert (
        verify_pre_pr_attestation(h.contract, code_commit=merged_c, memory_commit=merged_m)
        == "bypassed"
    )
    attest_path.write_text(
        json.dumps(
            {
                "schema": PRE_PR_ATTESTATION_SCHEMA,
                "verdict": "pass",
                "codeHead": l1_c,
                "memoryHead": l1_m,
            }
        ),
        encoding="utf-8",
    )
    assert (
        verify_pre_pr_attestation(h.contract, code_commit=merged_c, memory_commit=merged_m)
        == "passed"
    )


def test_r4_post_merge_crash_recovery_on_both_sides_of_landing_record(tmp_path: Path) -> None:
    h, _code_base, _mb, _l1_c, _l1_m, merged_c, merged_m = _build_mixed_debt_master(tmp_path)
    sidecar_path = debt_sidecar_path(h.contract)
    legacy_path = h.contract.contract_path.parent / POST_LANDING_DEBT_FILENAME

    # Preview returns BOTH staleEntries and staleDocuments, writing nothing.
    preview = record_landing_result(
        WorktreeArgs(
            contract_path=h.contract.contract_path,
            dry_run=True,
            landed_code_commit=merged_c,
            landed_memory_content_commit=merged_m,
        )
    )
    assert preview.returncode == 0 and preview.payload["state"] == "would-record"
    assert preview.payload["staleEntries"]["count"] == 1  # type: ignore[index]
    assert preview.payload["staleEntries"]["prePrGate"] == "bypassed"  # type: ignore[index]
    assert preview.payload["staleDocuments"]["count"] == 1  # type: ignore[index]
    assert not sidecar_path.exists()

    # Crash BEFORE write_contract (landing_record.py:82): sidecar is already staged & fsynced!
    with (
        patch.object(landing_record_mod, "write_contract", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        record_landing_result(
            WorktreeArgs(
                contract_path=h.contract.contract_path,
                approved=True,
                landed_code_commit=merged_c,
                landed_memory_content_commit=merged_m,
            )
        )
    assert sidecar_path.is_file()
    assert not legacy_path.exists()
    assert load_contract(h.contract.contract_path).integration_status == "not-started"

    # Crash AFTER write_contract BEFORE confirm_notice (landing_record.py:88):
    with (
        patch.object(landing_record_mod, "confirm_notice", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        record_landing_result(
            WorktreeArgs(
                contract_path=h.contract.contract_path,
                approved=True,
                landed_code_commit=merged_c,
                landed_memory_content_commit=merged_m,
            )
        )
    assert load_contract(h.contract.contract_path).integration_status == "completed"
    assert load_contract(h.contract.contract_path).stale_entries == (f"{SRC_A}#RLZ-A00001",)

    # Retry after crash returns already-recorded reconciling identical staleEntries & staleDocuments!
    retry = record_landing_result(
        WorktreeArgs(
            contract_path=h.contract.contract_path,
            approved=True,
            landed_code_commit=merged_c,
            landed_memory_content_commit=merged_m,
        )
    )
    assert retry.returncode == 0 and retry.payload["state"] == "already-recorded"
    assert retry.payload["staleEntries"]["count"] == 1  # type: ignore[index]
    assert retry.payload["staleDocuments"]["count"] == 1  # type: ignore[index]
    assert retry.payload["staleEntries"]["prePrGate"] == "bypassed"  # type: ignore[index]


def _sample_debt_payload(world: World) -> dict[str, object]:
    return {
        "schema": "ar-post-landing-debt/v1",
        "codeCommit": world.base,
        "memoryContentCommit": world.memory_base,
        "codeBase": world.base,
        "memoryBase": world.memory_base,
        "prePrGate": "bypassed",
        "repairRoute": "Open a knowledge-maintenance leaf under 261112-BUG.",
        "staleEntries": ["src/tool.py#RLZ-A00001"],
        "staleEntryCount": 1,
        "staleDocuments": ["docs/guide.md"],
        "staleDocumentCount": 1,
        "refusedSinceBase": ["docs/guide.md"],
        "refusedByOwnLeaf": {"docs/leaf.md": ["L1"]},
    }


def test_r4_retire_master_carries_post_landing_debt_standalone_and_sprint(tmp_path: Path) -> None:
    world = World(tmp_path / "retire")
    lone_contract, lone_ref = lone(world, "shipped-debt")
    debt_payload = _sample_debt_payload(world)
    (lone_contract.contract_path.parent / POST_LANDING_DEBT_FILENAME).write_text(
        json.dumps(debt_payload, indent=2) + "\n", encoding="utf-8"
    )
    target = TaskDocTarget(repo_id="agents-remember", task_name="shipped-debt")
    fields = {"masterRef": lone_ref.model_dump(), "reason": REASON}

    with tool_call_context(
        "task_doc", {"operation": "retire_master", "dry_run": True}, config=world.cfg
    ):
        preview = task_doc_payload(
            world.cfg,
            target,
            operation="retire_master",
            edit=TaskDocEdit(fields=fields),
            call=TaskDocCall(dry_run=True),
        )
    assert preview["postLandingDebt"]["staleEntryCount"] == 1
    assert preview["postLandingDebt"]["staleDocumentCount"] == 1
    assert preview["postLandingDebt"]["prePrGate"] == "bypassed"

    with tool_call_context(
        "task_doc", {"operation": "retire_master", "dry_run": False}, config=world.cfg
    ):
        applied = task_doc_payload(
            world.cfg,
            target,
            operation="retire_master",
            edit=TaskDocEdit(fields=fields),
            call=TaskDocCall(dry_run=False),
        )
    assert applied["ok"] and applied["postLandingDebt"]["staleEntries"] == [
        "src/tool.py#RLZ-A00001"
    ]
    assert "Carried post-landing knowledge debt" in str(applied["detail"])

    archive_proof = MasterRetirementProof.model_validate_json(
        (world.tasks / "0_archive/shipped-debt/notes/reports/master-retirement.json").read_bytes()
    )
    assert archive_proof.postLandingDebt is not None
    assert archive_proof.postLandingDebt.refusedByOwnLeaf == {"docs/leaf.md": ["L1"]}

    # Post-archival retry preserves postLandingDebt.
    with tool_call_context(
        "task_doc", {"operation": "retire_master", "dry_run": False}, config=world.cfg
    ):
        retried = task_doc_payload(
            world.cfg,
            target,
            operation="retire_master",
            edit=TaskDocEdit(fields=fields),
            call=TaskDocCall(dry_run=False),
        )
    assert retried["ok"] and retried["postLandingDebt"]["staleDocumentCount"] == 1

    # 2) Sprint-commanded master with staged post-landing-debt.json
    sprint_series = world.series("master-a")
    (sprint_series.contract_path.parent / POST_LANDING_DEBT_FILENAME).write_text(
        json.dumps(debt_payload, indent=2) + "\n", encoding="utf-8"
    )
    sprint_result = world.retire()
    assert sprint_result["ok"]
    assert sprint_result["postLandingDebt"]["staleEntryCount"] == 1
    row = world.sprint().subTasks[0]
    assert row.retirement is not None and row.retirement.postLandingDebt is not None
    assert row.retirement.postLandingDebt.staleDocuments == ["docs/guide.md"]

    # 3) Debt-free standalone master keeps postLandingDebt omitted (byte-identical master-retirement/v1).
    _, clean_ref = lone(world, "shipped-clean")
    clean_target = TaskDocTarget(repo_id="agents-remember", task_name="shipped-clean")
    task_doc_tool(
        world.cfg,
        clean_target,
        operation="retire_master",
        edit=TaskDocEdit(fields={"masterRef": clean_ref.model_dump(), "reason": REASON}),
        call=TaskDocCall(dry_run=False),
    )
    raw_clean = json.loads(
        (world.tasks / "0_archive/shipped-clean/notes/reports/master-retirement.json").read_text(
            encoding="utf-8"
        )
    )
    assert "postLandingDebt" not in raw_clean


def test_r3_non_silent_rule_grouped_refusal_and_log_round_trip(tmp_path: Path) -> None:
    """31 stale + 1 history-ownership + 1 dependents-stale stays valid JSON with full log (L93-R3)."""

    contract = _synced(tmp_path, _fixture(tmp_path))
    memory = contract.memory_repo_path
    assert memory is not None
    code_head = _git(contract.code_repo_path, "rev-parse", "super")
    mem_head = _git(memory, "rev-parse", "super")

    findings = (
        *(
            wt_services.LandingGateFinding(
                wt_services.STALE_AT_LANDING_CODE,
                f"src/mod_{i:02d}.py",
                f"entry RLZ-{i:04d} of INV-1 is stale: anchor mismatch " + ("x" * 180),
            )
            for i in range(31)
        ),
        wt_services.LandingGateFinding(
            "knowledge-history-ownership-missing",
            "knowledge/history/foreign.json",
            "foreign history file closed without an owning leaf",
        ),
        wt_services.LandingGateFinding(
            wt_services.DEPENDENTS_STALE_CODE,
            "docs/guide.md",
            "dependent document is stale at master end",
        ),
    )
    verdict = wt_services.LandingGateVerdict(
        findings=findings,
        stale_documents=wt_services.StaleDocumentsDebt(
            count=2, documents=("docs/guide.md", "docs/ops.md")
        ),
    )
    config = load_config(tmp_path / "settings.json")
    with (
        patch.object(
            record_landing_mod,
            "landing_gate_verdict",
            return_value=LandingGateOutcome(verdict=verdict),
        ),
        tool_call_context("worktree_record_landing", {}, config=config),
    ):
        answer = worktree_record_landing_payload(
            config,
            contract_path=contract.contract_path.as_posix(),
            landed=LandedCommits(code=code_head, memory_content=mem_head),
            dry_run=True,
        )

    assert answer["state"] == "refused"
    assert answer["code"] == "knowledge-gate-refused"
    totals = answer["ruleTotals"]
    assert totals["totalFindings"] == 33
    assert totals["byCode"]["knowledge-history-ownership-missing"] == 1
    assert totals["byCode"][wt_services.DEPENDENTS_STALE_CODE] == 1
    assert totals["byCode"][wt_services.STALE_AT_LANDING_CODE] == 31
    assert totals["staleDocumentCount"] == 2
    detail = str(answer["detail"])
    assert "knowledge-history-ownership-missing" in detail
    assert wt_services.DEPENDENTS_STALE_CODE in detail
    assert detail.index("knowledge-history-ownership-missing") < detail.index(
        wt_services.STALE_AT_LANDING_CODE
    )
    saved = json.loads(Path(answer["log"]).read_text(encoding="utf-8"))
    assert len(saved["findings"]) == 33


def test_r4_final_master_unrecorded_landing_policy(tmp_path: Path) -> None:
    contract = _fixture(tmp_path)
    memory = contract.memory_repo_path
    assert memory is not None
    _git(memory, "config", "user.email", "t@example.invalid")
    _git(memory, "config", "user.name", "T")

    # 1) Imported source sync position (work == base): allowed!
    assert unrecorded_landing_refusal(contract, operation="worktree_sync") is None
    assert unrecorded_landing_refusal(contract, operation="worktree_start") is None

    # Make commits on ar/master (both code & memory strictly ahead of base).
    c1 = _commit_on(contract.code_repo_path, contract.code_work_branch, "l93.txt")
    _git(memory, "switch", contract.memory_work_branch)
    commit(memory, {}, trailer=c1)

    # 2) One PR leg landed (code-only on origin/super, memory NOT yet on origin/super): allowed!
    _publish_upstream(contract, code=True, memory=False)
    _set_master_leaf_statuses(contract, [("L93", "Completed")])
    assert unrecorded_landing_refusal(contract, operation="worktree_sync") is None
    assert unrecorded_landing_refusal(contract, operation="worktree_start") is None

    # 3) Final Completed Master: BOTH legs on origin/super, integration_status != completed -> REFUSE!
    _publish_upstream(contract, code=True, memory=True)
    for op in ("worktree_sync", "worktree_start", "worktree_integrate"):
        refused = unrecorded_landing_refusal(contract, operation=op)
        assert refused is not None, op
        assert refused.payload["code"] == UNRECORDED_LANDING_CODE
        next_step = refused.payload["nextStep"]
        assert isinstance(next_step, dict)
        assert next_step["nextTool"] == "worktree_record_landing"

    # In-flight worktree_sync resume/cancel MUST BE PRESERVED!
    assert (
        unrecorded_landing_refusal(
            contract, operation="worktree_sync", resolution_action="continue"
        )
        is None
    )
    assert (
        unrecorded_landing_refusal(contract, operation="worktree_sync", resolution_action="cancel")
        is None
    )

    # Leaf integrating into that completed master is ALSO refused with landing-unrecorded!
    leaf_contract = replace(
        contract,
        kind="leaf",
        leaf_id="L99",
        contract_path=leaf_enclosure_path(contract.task_root, "L99"),
        parent_contract_path=contract.contract_path,
    )
    leaf_refused = unrecorded_landing_refusal(leaf_contract, operation="worktree_integrate")
    assert leaf_refused is not None and leaf_refused.payload["code"] == UNRECORDED_LANDING_CODE


def test_r4_standing_master_partial_releases_and_checkpoint_ack(tmp_path: Path) -> None:
    contract = _fixture(tmp_path)
    memory = contract.memory_repo_path
    assert memory is not None
    _git(memory, "config", "user.email", "t@example.invalid")
    _git(memory, "config", "user.name", "T")
    contract = _synced(tmp_path, contract)
    _set_master_leaf_statuses(
        contract, [("L93", "Completed"), ("L92", "planning"), ("L28", "planning")]
    )

    # First partial increment published on origin/super.
    c1 = _commit_on(contract.code_repo_path, contract.code_work_branch, "l93.txt")
    _git(memory, "switch", contract.memory_work_branch)
    m1 = commit(memory, {}, trailer=c1)
    _git(contract.code_repo_path, "branch", "-f", "super", c1)
    _git(memory, "branch", "-f", "super", m1)
    _publish_upstream(contract, code=True, memory=True)

    # Standing master allows worktree_sync, refuses worktree_start until synced or acknowledged.
    assert unrecorded_landing_refusal(contract, operation="worktree_sync") is None
    start_blocked = unrecorded_landing_refusal(contract, operation="worktree_start")
    assert start_blocked is not None and start_blocked.payload["code"] == UNRECORDED_LANDING_CODE

    l93_enc = replace(
        contract,
        kind="leaf",
        leaf_id="L93",
        contract_path=leaf_enclosure_path(contract.task_root, "L93"),
        parent_contract_path=contract.contract_path,
        code_source_branch=contract.code_work_branch,
        code_work_branch="ar/l93",
        memory_source_branch=contract.memory_work_branch,
        memory_work_branch="ar/l93",
        memory_worktree=memory,
        ledger_path=memory / "memory.md",
        closeout_status="completed",
        code_commit=c1,
        memory_content_commit=m1,
        integration_status="completed",
        integrated_code_commit=c1,
        integrated_memory_content_commit=m1,
    )
    write_contract(l93_enc.contract_path, l93_enc)

    ack1 = record_landing_result(
        WorktreeArgs(
            contract_path=contract.contract_path,
            approved=True,
            landed_code_commit=c1,
            landed_memory_content_commit=m1,
            checkpoint=True,
        )
    )
    assert ack1.returncode == 0 and ack1.payload["state"] == "checkpointed", ack1.payload
    stored1 = load_contract(contract.contract_path)
    assert stored1.integration_status == "checkpointed"
    assert unrecorded_landing_refusal(stored1, operation="worktree_start") is None

    # Second partial release on the same standing master — no checkpointed dead-end.
    c2 = _commit_on(contract.code_repo_path, contract.code_work_branch, "l92.txt")
    _git(memory, "switch", contract.memory_work_branch)
    m2 = commit(memory, {}, trailer=c2)
    _git(contract.code_repo_path, "branch", "-f", "super", c2)
    _git(memory, "branch", "-f", "super", m2)
    _publish_upstream(stored1, code=True, memory=True)
    l92_enc = replace(
        l93_enc,
        leaf_id="L92",
        contract_path=leaf_enclosure_path(contract.task_root, "L92"),
        code_work_branch="ar/l92",
        memory_work_branch="ar/l92",
        code_base_commit=c1,
        memory_base_commit=m1,
        code_commit=c2,
        memory_content_commit=m2,
        integrated_code_commit=c2,
        integrated_memory_content_commit=m2,
    )
    write_contract(l92_enc.contract_path, l92_enc)
    _set_master_leaf_statuses(
        stored1, [("L93", "Completed"), ("L92", "Completed"), ("L28", "planning")]
    )
    assert unrecorded_landing_refusal(stored1, operation="worktree_start") is not None

    ack2 = record_landing_result(
        WorktreeArgs(
            contract_path=stored1.contract_path,
            approved=True,
            landed_code_commit=c2,
            landed_memory_content_commit=m2,
            checkpoint=True,
        )
    )
    assert ack2.returncode == 0 and ack2.payload["state"] == "checkpointed", ack2.payload
    stored2 = load_contract(stored1.contract_path)
    assert stored2.integrated_code_commit == c2
    assert unrecorded_landing_refusal(stored2, operation="worktree_start") is None


def test_r4_leaf_record_landing_still_hard_refuses_stale_entries(tmp_path: Path) -> None:
    contract = _fixture(tmp_path)
    memory = contract.memory_repo_path
    assert memory is not None
    code_base = contract.code_base_commit
    anchor = anchor_at(
        contract.code_repo_path,
        "base.txt",
        {"kind": "file"},
        (contract.code_repo_path / "base.txt").read_bytes(),
    )
    _git(memory, "switch", "super")
    _git(memory, "config", "user.email", "t@example.invalid")
    _git(memory, "config", "user.name", "T")
    mb = commit(
        memory,
        {
            "knowledge/invariants/INV-AAAAAA-base.json": invariant(
                "INV-AAAAAA", "Base value is preserved.", admission=ADMITTED
            ),
            "onboarding/base.txt.md": "# Base\n",
            "onboarding/base.txt.json": sidecar(
                "base.txt",
                [
                    {
                        "id": "RLZ-A00001",
                        "invariant": "INV-AAAAAA",
                        "anchor": anchor,
                        "role": "primary-authority",
                        "rationale": "Defines base.",
                    }
                ],
            ),
        },
        trailer=code_base,
    )
    landed_code = _commit_on(contract.code_repo_path, "super", "base.txt")
    _git(memory, "switch", "super")
    landed_mem = commit(
        memory,
        {
            "knowledge/history/L1.json": canonical_text(
                {"schema": "ar-history/v1", "leaf": "L1", "closed": True, "rows": []}
            )
        },
        trailer=landed_code,
    )
    leaf = replace(
        contract,
        kind="leaf",
        leaf_id="L1",
        contract_path=leaf_enclosure_path(contract.task_root, "L1"),
        parent_contract_path=contract.contract_path,
        memory_base_commit=mb,
        memory_worktree=memory,
        ledger_path=memory / "memory.md",
        code_commit=landed_code,
        memory_content_commit=landed_mem,
        closeout_status="completed",
    )
    write_contract(leaf.contract_path, leaf)
    res = record_landing_result(
        WorktreeArgs(
            contract_path=leaf.contract_path,
            approved=True,
            landed_code_commit=landed_code,
            landed_memory_content_commit=landed_mem,
        )
    )
    assert res.returncode != 0 and res.payload["state"] == "refused"
    assert res.payload["code"] == "knowledge-gate-refused"
    assert "staleEntries" not in res.payload
