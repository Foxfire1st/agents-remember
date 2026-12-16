"""Integration proofs for L93-R1..L93-R4 route coverage and repair regressions over real Git repos."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from agents_remember.application import tool_response, worktree_tools
from agents_remember.application.knowledge_gate.landing import _master_history_ownership_check
from agents_remember.application.knowledge_writer import WriteReport
from agents_remember.application.landing_answer_shapes import project_landing_answer
from agents_remember.application.tool_answer_log import tool_call_context
from agents_remember.application.worktree_services import build_default_worktree_services
from agents_remember.application.worktree_tools import LandedCommits
from agents_remember.kernel.primitives.runtime_config import load_config
from agents_remember.mcp.tools.knowledge import (
    IntegrityCheckRequest,
    knowledge_integrity_check_payload,
)
from agents_remember.mcp.tools.worktree import worktree_record_landing_payload
from agents_remember.models.knowledge_files.canonical import canonical_text
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH, history_path
from agents_remember.tasks import TaskDocument, read_task_doc, write_task_doc
from agents_remember.worktrees import services as wt_services
from agents_remember.worktrees.integration.integration_ref_transaction import (
    IntegratedCommits,
    IntegrationSources,
)
from agents_remember.worktrees.integration.landing_debt.sidecar import (
    POST_LANDING_DEBT_FILENAME,
    PRE_PR_ATTESTATION_FILENAME,
    PRE_PR_ATTESTATION_SCHEMA,
    is_partial_landing_acknowledged,
    partial_landings_path,
    post_landing_debt_for_retirement,
    verify_pre_pr_attestation,
)
from agents_remember.worktrees.integration.landing_debt.unrecorded import (
    UNRECORDED_LANDING_CODE,
    unrecorded_landing_refusal,
)
from agents_remember.worktrees.integration.sync_debt.stale_entries import (
    SYNC_STALE_ENTRIES_FILENAME,
    sync_stale_entries_path,
)
from agents_remember.worktrees.knowledge_gate import LandingGateOutcome
from agents_remember.worktrees.knowledge_validation import PairedCode
from agents_remember.worktrees.modules import integration_gate as integration_gate_mod
from agents_remember.worktrees.modules import landing_record as landing_record_mod
from agents_remember.worktrees.modules import record_landing as record_landing_mod
from agents_remember.worktrees.modules.args import WorktreeArgs
from agents_remember.worktrees.modules.closeout_external import leaf_pair_refusal
from agents_remember.worktrees.modules.integrate import integrate_result
from agents_remember.worktrees.modules.integration_gate import integration_gate_check
from agents_remember.worktrees.modules.record_landing import record_landing_result
from agents_remember.worktrees.modules.sync import sync_result
from agents_remember.worktrees.role_reports import ROLE_REPORT_DIRECTORY
from agents_remember.worktrees.sync_transaction import _run_side
from agents_remember.worktrees.sync_transaction_git import (
    SyncKnowledgeValidationError,
    continue_side_merge,
)
from agents_remember.worktrees.worktree_contract import (
    leaf_enclosure_path,
    load_contract,
    write_contract,
)
from knowledge_writer_test_support import build_world, read_json, write
from test_history_ownership import OwnershipMaster
from test_knowledge_closeout_gate import commit
from test_master_landing_retirement_r93_integration import (
    _REAL_OPEN_CROSSING_PATH,
    _crossing_json,
    _git,
    _set_master_leaf_statuses,
    _settings_for,
)
from test_memory_verdict_ref import _record_memory_round
from test_record_landing import _commit_on, _fixture, _synced
from test_worktree_sync_crossing_history import (
    CONFLICT,
    _confirm_dependent,
    _diverge,
    _seed_dependent,
)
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


def _thirty_three_findings() -> tuple[wt_services.LandingGateFinding, ...]:
    return (
        *(
            wt_services.LandingGateFinding(
                wt_services.STALE_AT_LANDING_CODE,
                f"src/mod_{i:02d}.py",
                f"entry RLZ-{i:04d} of INV-1 is stale: anchor mismatch " + ("x" * 160),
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


def test_r3_integrate_checkpoint_refusal_delivery_and_large_validator_detail(
    tmp_path: Path,
) -> None:
    """worktree_integrate/checkpoint keep detail+summary inline; >8192 validator logs safely."""

    contract = _synced(tmp_path, _fixture(tmp_path))
    memory = contract.memory_repo_path
    assert memory is not None
    code_head = _git(contract.code_repo_path, "rev-parse", "super")
    mem_head = _git(memory, "rev-parse", "super")
    config = load_config(tmp_path / "settings.json")

    verdict = wt_services.LandingGateVerdict(
        findings=_thirty_three_findings(),
        stale_documents=wt_services.StaleDocumentsDebt(
            count=2, documents=("docs/guide.md", "docs/ops.md")
        ),
    )
    for op in ("worktree_integrate", "worktree_checkpoint_landing"):
        with (
            patch.object(
                integration_gate_mod,
                "landing_gate_verdict",
                return_value=LandingGateOutcome(verdict=verdict),
            ),
            tool_call_context(op, {}, config=config),
        ):
            blocked, _ = integration_gate_check(
                contract,
                WorktreeArgs(contract_path=contract.contract_path, dry_run=True),
                IntegratedCommits(code=code_head, memory_content=mem_head),
                IntegrationSources(
                    current_code_source=code_head,
                    current_memory_source=mem_head,
                    code_replay_required=False,
                    memory_replay_required=False,
                ),
                operation=op,
            )
            assert blocked is not None
            whole = {"ok": False, "operation": op, **blocked.payload}
            answer = tool_response.complete_tool_response(op, whole)
        assert answer["code"] == "knowledge-gate-refused", op
        assert "detail" in answer and "summary" in answer, (op, answer)
        assert "knowledge-history-ownership-missing" in str(answer["detail"])
        assert answer["ruleTotals"]["totalFindings"] == 33
        saved = json.loads(Path(answer["log"]).read_text(encoding="utf-8"))
        assert len(saved["findings"]) == 33

    # Validator hard_refusal > 8192 chars must NOT raise ValidationError before logging,
    # and must NOT emit split-brain stale-only ruleTotals.
    huge_hard = "validator refused:\n" + "\n".join(
        f"- onboarding/mod_{i:03d}.json: [R22.1-shape] invalid field {'z' * 140}" for i in range(90)
    )
    assert len(huge_hard) > 12000
    with (
        patch.object(
            record_landing_mod,
            "landing_gate_verdict",
            return_value=LandingGateOutcome(hard_refusal=huge_hard, verdict=verdict),
        ),
        tool_call_context("worktree_record_landing", {}, config=config),
    ):
        big_ans = worktree_record_landing_payload(
            config,
            contract_path=contract.contract_path.as_posix(),
            landed=LandedCommits(code=code_head, memory_content=mem_head),
            dry_run=True,
        )
    assert big_ans["state"] == "refused"
    assert "more line(s) (full refusal in log)" in str(big_ans["detail"])
    assert "ruleTotals" not in big_ans
    saved_big = json.loads(Path(big_ans["log"]).read_text(encoding="utf-8"))
    assert huge_hard in saved_big["fullDetail"]


def test_r4_sync_post_fetch_refuses_newly_fetched_unrecorded_completed_master(
    tmp_path: Path,
) -> None:
    """worktree_sync re-checks unrecorded_landing_refusal after fetch_source_upstreams (L93-R4)."""

    contract = _fixture(tmp_path)
    memory = contract.memory_repo_path
    assert memory is not None
    _git(memory, "config", "user.email", "t@example.invalid")
    _git(memory, "config", "user.name", "T")

    # Attach local bare remotes so fetch_source_upstreams updates stale local origin/super.
    bare_code = tmp_path / "origin-code.git"
    bare_mem = tmp_path / "origin-mem.git"
    subprocess.run(["git", "init", "--bare", "-q", bare_code.as_posix()], check=True)
    subprocess.run(["git", "init", "--bare", "-q", bare_mem.as_posix()], check=True)
    _git(contract.code_repo_path, "remote", "add", "origin", bare_code.as_posix())
    _git(memory, "remote", "add", "origin", bare_mem.as_posix())
    _git(contract.code_repo_path, "branch", "--set-upstream-to=origin/super", "super")
    _git(memory, "branch", "--set-upstream-to=origin/super", "super")

    # Advance ar/master with a completed leaf and push to bare origin/super WITHOUT updating local origin/super!
    c1 = _commit_on(contract.code_repo_path, contract.code_work_branch, "done.txt")
    _git(memory, "switch", contract.memory_work_branch)
    m1 = commit(memory, {}, trailer=c1)
    _git(contract.code_repo_path, "push", "-q", "origin", f"{c1}:refs/heads/super")
    _git(memory, "push", "-q", "origin", f"{m1}:refs/heads/super")
    # Reset local remote-tracking refs back to base to simulate a remote PR merge before local fetch.
    _git(
        contract.code_repo_path,
        "update-ref",
        "refs/remotes/origin/super",
        contract.code_base_commit,
    )
    _git(memory, "update-ref", "refs/remotes/origin/super", contract.memory_base_commit)
    _set_master_leaf_statuses(contract, [("L1", "Completed")])

    # Pre-fetch check sees stale origin/super -> None.
    assert unrecorded_landing_refusal(contract, operation="worktree_sync") is None

    # Live sync fetches origin/super, then post-fetch check refuses with landing-unrecorded!
    res = sync_result(
        WorktreeArgs(
            contract_path=contract.contract_path,
            memory_sync_choice="merge-memory",
            dry_run=False,
        )
    )
    assert res.returncode == 2
    assert res.payload["code"] == UNRECORDED_LANDING_CODE


def test_r4_clean_final_landing_clears_stale_sidecar_and_prevents_phantom_debt(
    tmp_path: Path,
) -> None:
    """Clean final landing clears orphaned post-landing-debt.json and contract.stale_entries."""

    contract = _synced(tmp_path, _fixture(tmp_path))
    memory = contract.memory_repo_path
    assert memory is not None
    _git(memory, "config", "user.email", "t@example.invalid")
    _git(memory, "config", "user.name", "T")

    # Seed orphaned sidecar from a previous commit pair + stale_entries on the contract.
    orphan_path = contract.contract_path.parent / POST_LANDING_DEBT_FILENAME
    orphan_path.write_text(
        json.dumps(
            {
                "schema": "ar-post-landing-debt/v1",
                "codeCommit": "a" * 40,
                "memoryContentCommit": "b" * 40,
                "codeBase": contract.code_base_commit,
                "memoryBase": contract.memory_base_commit,
                "prePrGate": "bypassed",
                "staleEntries": ["old.py#RLZ-1"],
                "staleEntryCount": 1,
                "staleDocuments": ["docs/old.md"],
                "staleDocumentCount": 1,
            }
        ),
        encoding="utf-8",
    )
    dirty_contract = replace(contract, stale_entries=("old.py#RLZ-1",))
    write_contract(dirty_contract.contract_path, dirty_contract)

    # Even before clean recording, mismatched integrated commit ignores orphan sidecar.
    mismatched = replace(dirty_contract, integrated_code_commit="c" * 40, stale_entries=())
    assert post_landing_debt_for_retirement(mismatched) == (None, None)

    # Now record a clean final landing on super.
    code_head = _git(contract.code_repo_path, "rev-parse", "super")
    mem_head = _git(memory, "rev-parse", "super")
    res = record_landing_result(
        WorktreeArgs(
            contract_path=dirty_contract.contract_path,
            approved=True,
            landed_code_commit=code_head,
            landed_memory_content_commit=mem_head,
        )
    )
    assert res.returncode == 0 and res.payload["state"] == "recorded", res.payload
    assert not orphan_path.exists()
    stored = load_contract(dirty_contract.contract_path)
    assert stored.stale_entries == ()
    assert post_landing_debt_for_retirement(stored) == (None, None)


def _setup_merge_pr_standing_master(tmp_path: Path) -> tuple[Path, str, str, str, str]:
    contract = _synced(tmp_path, _fixture(tmp_path))
    memory = contract.memory_repo_path
    assert memory is not None
    _git(memory, "config", "user.email", "t@example.invalid")
    _git(memory, "config", "user.name", "T")
    _set_master_leaf_statuses(contract, [("L1", "Completed"), ("L2", "planning")])

    c_work = _commit_on(contract.code_repo_path, contract.code_work_branch, "w1.txt")
    _git(memory, "switch", contract.memory_work_branch)
    m_work = commit(memory, {}, trailer=c_work)
    _git(contract.code_repo_path, "switch", "super")
    _git(
        contract.code_repo_path,
        "merge",
        "--no-ff",
        "-q",
        "-m",
        "merge PR",
        contract.code_work_branch,
    )
    m_code = _git(contract.code_repo_path, "rev-parse", "super")
    _git(memory, "switch", "super")
    _git(memory, "merge", "--no-ff", "-q", "-m", "merge mem PR", contract.memory_work_branch)
    m_mem = _git(memory, "rev-parse", "super")
    _git(contract.code_repo_path, "update-ref", "refs/remotes/origin/super", m_code)
    _git(memory, "update-ref", "refs/remotes/origin/super", m_mem)

    l1_enc = replace(
        contract,
        kind="leaf",
        leaf_id="L1",
        contract_path=leaf_enclosure_path(contract.task_root, "L1"),
        parent_contract_path=contract.contract_path,
        code_source_branch=contract.code_work_branch,
        code_work_branch="ar/l1",
        memory_source_branch=contract.memory_work_branch,
        memory_work_branch="ar/l1",
        memory_worktree=memory,
        ledger_path=memory / "memory.md",
        closeout_status="completed",
        code_commit=c_work,
        memory_content_commit=m_work,
        integration_status="completed",
        integrated_code_commit=c_work,
        integrated_memory_content_commit=m_work,
    )
    write_contract(l1_enc.contract_path, l1_enc)
    return contract.contract_path, c_work, m_work, m_code, m_mem


def test_r4_checkpoint_merge_crash_same_pair_promotion_and_symbolic_ref_rejection(
    tmp_path: Path,
) -> None:
    """Covers L93-R4 checkpoint pre-staging, same-pair terminal promotion, and symbolic-ref check."""

    contract_path, c_work, m_work, m_code, m_mem = _setup_merge_pr_standing_master(tmp_path)
    contract = load_contract(contract_path)

    # Symbolic ref ("super") in pre-pr-attestation.json MUST be rejected as bypassed!
    attest = contract.contract_path.parent / PRE_PR_ATTESTATION_FILENAME
    attest.write_text(
        json.dumps(
            {
                "schema": PRE_PR_ATTESTATION_SCHEMA,
                "verdict": "pass",
                "codeHead": "super",
                "memoryHead": "super",
            }
        ),
        encoding="utf-8",
    )
    assert (
        verify_pre_pr_attestation(contract, code_commit=m_code, memory_commit=m_mem) == "bypassed"
    )
    attest.unlink()

    # Crash inside write_contract during checkpoint=True: partial-landings.json is ALREADY staged!
    with (
        patch.object(landing_record_mod, "write_contract", side_effect=KeyboardInterrupt),
        pytest.raises(KeyboardInterrupt),
    ):
        record_landing_result(
            WorktreeArgs(
                contract_path=contract.contract_path,
                approved=True,
                landed_code_commit=m_code,
                landed_memory_content_commit=m_mem,
                checkpoint=True,
            )
        )
    assert partial_landings_path(contract).is_file()

    # Retry succeeds and marks checkpointed; even without sidecar, ancestor check recognizes M1!
    ack = record_landing_result(
        WorktreeArgs(
            contract_path=contract.contract_path,
            approved=True,
            landed_code_commit=m_code,
            landed_memory_content_commit=m_mem,
            checkpoint=True,
        )
    )
    assert ack.returncode == 0 and ack.payload["state"] == "checkpointed", ack.payload
    partial_landings_path(contract).unlink()
    stored_cp = load_contract(contract.contract_path)
    assert is_partial_landing_acknowledged(stored_cp, code_tip=c_work, memory_tip=m_work)

    # Abandon remaining leaf L2 -> master becomes final-completed on the SAME (m_code, m_mem) pair.
    # Promoting checkpointed -> completed on the same pair MUST succeed (no deadlock)!
    _set_master_leaf_statuses(stored_cp, [("L1", "Completed"), ("L2", "abandoned")])
    assert unrecorded_landing_refusal(stored_cp, operation="worktree_sync") is not None
    promoted = record_landing_result(
        WorktreeArgs(
            contract_path=stored_cp.contract_path,
            approved=True,
            landed_code_commit=m_code,
            landed_memory_content_commit=m_mem,
            checkpoint=False,
        )
    )
    assert promoted.returncode == 0 and promoted.payload["state"] == "recorded", promoted.payload
    assert load_contract(stored_cp.contract_path).integration_status == "completed"


def test_r1_parked_sync_knowledge_write_and_two_parent_merge_close(tmp_path: Path) -> None:
    """Real parked .sync/memory knowledge_write + worktree_sync 2-parent merge routes (L93-R1)."""

    world = build_world(tmp_path)
    dependent_id, _dependent_path = _seed_dependent(world)
    fixture = _diverge(world)
    record = _run_side(fixture.store, fixture.record, "memory")
    assert record.phase == "memory-resolution-required"
    assert record.memory is not None
    side = record.memory
    own_crossing = history_path(fixture.owner)
    assert read_json(fixture.memory, own_crossing)["closed"] is False

    # 1) Parked .sync/memory knowledge_write allows the single active journal-owned crossing open.
    write(fixture.memory, {CONFLICT: "Resolved line.\n"})
    _git(fixture.memory, "add", "--", CONFLICT)
    report_ok = _confirm_dependent(fixture, dependent_id)
    assert isinstance(report_ok, WriteReport)
    assert report_ok.state == "written", report_ok.render()

    # 2) Parked .sync/memory knowledge_write refuses an UNRELATED open crossing (writer_reports=True).
    unrelated_path = "knowledge/history/261214-UNRELATED-crossing-1.json"
    (fixture.memory / unrelated_path).write_text(
        _crossing_json("261214-UNRELATED-crossing-1", closed=False), encoding="utf-8"
    )
    report_refused = _confirm_dependent(fixture, dependent_id)
    assert isinstance(report_refused, WriteReport)
    assert any(
        v.rule == "R93-crossing-closed" and v.path == unrelated_path
        for v in report_refused.violations
    )

    # 3) Removing the unrelated open crossing lets continue_side_merge close fixture.owner and commit!
    (fixture.memory / unrelated_path).unlink()
    _git(fixture.memory, "add", "-A")
    paired = PairedCode(world.code, record.code.resultHead)
    committed = continue_side_merge(side, paired_code=paired)
    assert committed
    assert '"closed": true' in _git(fixture.memory, "show", f"{committed}:{own_crossing}")

    # Incoming bases[1] open crossing (already in incoming parent, not newly staged) MUST be refused by continue_side_merge!
    world2 = build_world(tmp_path / "incoming_open_merge")
    write(world2.memory, {CONFLICT: "common\n"})
    _git(world2.memory, "add", "-A")
    _git(world2.memory, "commit", "-q", "-m", "common")
    fixture2 = _diverge(world2)
    # Amend incoming parent (world2.memory HEAD) to include an unclosed foreign crossing file.
    foreign_in = world2.memory / unrelated_path
    foreign_in.parent.mkdir(parents=True, exist_ok=True)
    foreign_in.write_text(
        _crossing_json("261214-UNRELATED-crossing-1", closed=False), encoding="utf-8"
    )
    _git(world2.memory, "add", "-A")
    _git(world2.memory, "commit", "--amend", "--no-edit", "-q")
    inc_head = _git(world2.memory, "rev-parse", "HEAD")
    assert fixture2.record.memory is not None
    side2_in = fixture2.record.memory.model_copy(update={"sourceCommit": inc_head})
    rec2_in = fixture2.record.model_copy(update={"memory": side2_in})
    fixture2.store.write(rec2_in)
    rec2 = _run_side(fixture2.store, rec2_in, "memory")
    assert rec2.phase == "memory-resolution-required" and rec2.memory is not None
    write(fixture2.memory, {CONFLICT: "resolved\n"})
    _git(fixture2.memory, "add", "-A")
    with pytest.raises(SyncKnowledgeValidationError, match="R93-crossing-closed"):
        continue_side_merge(rec2.memory, paired_code=PairedCode(world2.code, rec2.code.resultHead))


def test_r1_fail_closed_kic_leaf_closeout_direct_and_checkpoint_routes(tmp_path: Path) -> None:
    """Real KIC fail-closed, leaf_pair_refusal, direct_verdict, and checkpoint landing R1 routes."""

    contract = _synced(tmp_path, _fixture(tmp_path))
    memory = contract.memory_repo_path
    assert memory is not None
    _git(memory, "config", "user.email", "t@example.invalid")
    _git(memory, "config", "user.name", "T")
    code_head = _git(contract.code_repo_path, "rev-parse", "super")
    mem_base = _git(memory, "rev-parse", "super")

    # Commit an unclosed crossing on ar/master (not in bases[0]).
    _git(memory, "switch", contract.memory_work_branch)
    open_file = memory / _REAL_OPEN_CROSSING_PATH
    open_file.parent.mkdir(parents=True, exist_ok=True)
    open_file.write_text(_crossing_json("261130-FEA-crossing-1", closed=False), encoding="utf-8")
    _git(memory, "add", "-A")
    _git(memory, "commit", "-q", "-m", f"open crossing\n\nCode-Commit: {code_head}")
    open_mem_head = _git(memory, "rev-parse", "HEAD")
    open_mem_tree = _git(memory, "rev-parse", f"{open_mem_head}^{{tree}}")

    # 1) Unregistered parked .sync/memory fails closed through real knowledge_integrity_check_payload!
    parked = contract.worktree_group / ".sync" / "memory"
    parked.mkdir(parents=True, exist_ok=True)
    (parked / "knowledge" / "history").mkdir(parents=True, exist_ok=True)
    (parked / LAYOUT_MARKER_PATH).write_text(
        canonical_text({"schema": "ar-memory-layout/v2", "conversion": "1"}), encoding="utf-8"
    )
    (parked / _REAL_OPEN_CROSSING_PATH).write_text(
        _crossing_json("261130-FEA-crossing-1", closed=False), encoding="utf-8"
    )
    cfg = load_config(_settings_for(contract))
    with tool_call_context("knowledge_integrity_check", {}, config=cfg):
        kic = knowledge_integrity_check_payload(
            IntegrityCheckRequest(
                memoryRoot=parked.as_posix(),
                codeRoot=contract.code_repo_path.as_posix(),
                baseCommits=(),
            )
        )
    saved_kic = json.loads(Path(kic["log"]).read_text(encoding="utf-8"))
    assert any(
        v["rule"] == "R93-crossing-closed" and not v["reportOnly"]
        for v in saved_kic["validation"]["violations"]
    )

    # 2) Leaf closeout route (leaf_pair_refusal) refuses open crossing!
    leaf = replace(
        contract,
        kind="leaf",
        leaf_id="L1",
        contract_path=leaf_enclosure_path(contract.task_root, "L1"),
        parent_contract_path=contract.contract_path,
        memory_worktree=memory,
        ledger_path=memory / "memory.md",
    )
    leaf_ref = leaf_pair_refusal(
        leaf,
        code_commit=code_head,
        memory_commit=open_mem_head,
        bases=(mem_base,),
        persist_worklist=False,
    )
    assert leaf_ref is not None and "R93-crossing-closed" in leaf_ref

    # 3) Direct landing route (KnowledgeValidationPort.leaf_refusal) refuses open crossing!
    validator_port = wt_services.worktree_services().knowledge_validation
    assert validator_port is not None
    direct_validator_ref = validator_port.leaf_refusal(
        memory_repository=memory,
        publication=wt_services.LeafPublication(candidate_tree=open_mem_tree, bases=(mem_base,)),
        code_repository=contract.code_repo_path,
        code_commit=code_head,
    )
    assert direct_validator_ref is not None and "R93-crossing-closed" in direct_validator_ref

    # 4) Checkpoint landing route (integration_gate_check operation=worktree_checkpoint_landing) refuses!
    blocked_cp, _ = integration_gate_check(
        contract,
        WorktreeArgs(contract_path=contract.contract_path, dry_run=True),
        IntegratedCommits(code=code_head, memory_content=open_mem_head),
        IntegrationSources(
            current_code_source=code_head,
            current_memory_source=mem_base,
            code_replay_required=False,
            memory_replay_required=False,
        ),
        operation="worktree_checkpoint_landing",
    )
    assert blocked_cp is not None
    assert "R93-crossing-closed" in str(blocked_cp.payload["detail"])


def _setup_sprint_series_with_inherited_open(tmp_path: Path) -> tuple[Path, str, str]:
    series_dir = tmp_path / "r2_series"
    series_dir.mkdir()
    series = _synced(series_dir, _fixture(series_dir))
    smem = series.memory_repo_path
    assert smem is not None
    _git(smem, "config", "user.email", "t@example.invalid")
    _git(smem, "config", "user.name", "T")
    scode_head = _git(series.code_repo_path, "rev-parse", "super")
    _git(smem, "switch", "super")
    s_foreign = smem / _REAL_OPEN_CROSSING_PATH
    s_foreign.parent.mkdir(parents=True, exist_ok=True)
    s_foreign.write_text(_crossing_json("261130-FEA-crossing-1", closed=False), encoding="utf-8")
    _git(smem, "add", "-A")
    _git(smem, "commit", "-q", "-m", f"inherited open crossing\n\nCode-Commit: {scode_head}")
    s_open = _git(smem, "rev-parse", "super")
    _git(smem, "update-ref", f"refs/heads/{series.memory_work_branch}", s_open)
    _git(smem, "update-ref", "refs/remotes/origin/super", s_open)
    _git(series.code_repo_path, "update-ref", "refs/remotes/origin/main", scode_head)
    _git(
        series.code_repo_path,
        "symbolic-ref",
        "refs/remotes/origin/HEAD",
        "refs/remotes/origin/main",
    )
    _git(smem, "update-ref", "refs/remotes/origin/main", s_open)
    _git(smem, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
    master_doc = read_task_doc(series.task_root / "task.json")
    write_task_doc(series.task_root, master_doc.model_copy(update={"executionNature": "atomic"}))
    write_task_doc(
        series.task_root.parent / "sprint",
        TaskDocument.model_validate(
            {
                "id": "SPRINT",
                "slug": "sprint",
                "title": "Sprint",
                "kind": "master",
                "status": "inProgress",
                "repo": series.repo_name,
                "createdAt": "2026-08-22T00:00:00+00:00",
                "orchestrates": ["master"],
                "integrationBranch": "super",
                "executionGraph": {
                    "nodes": [{"repository": series.repo_name, "path": "master/task.json"}],
                    "edges": [],
                },
            }
        ),
    )
    _git(series.code_repo_path, "update-ref", f"refs/heads/{series.code_work_branch}", scode_head)
    series = replace(
        series,
        memory_base_commit=s_open,
        closeout_status="completed",
        approved_for_commit=True,
        code_commit=scode_head,
        memory_content_commit=s_open,
    )
    write_contract(series.contract_path, series)
    return series.contract_path, scode_head, s_open


def test_r2_corrupt_history_excluded_and_inherited_open_surfaces_on_landings(
    tmp_path: Path,
) -> None:
    """Covers L93-R2 corrupt-JSON rejection and inheritedOpenHistory on integrate_result + projection."""

    master = OwnershipMaster(tmp_path / "r2_routes")
    _git(master.memory, "config", "user.email", "t@example.invalid")
    _git(master.memory, "config", "user.name", "T")

    _git(master.memory, "switch", "-c", "converted-open", master.memory_base)
    (master.memory / LAYOUT_MARKER_PATH).parent.mkdir(parents=True, exist_ok=True)
    (master.memory / LAYOUT_MARKER_PATH).write_text(
        canonical_text({"schema": "ar-memory-layout/v2", "conversion": "1"}), encoding="utf-8"
    )
    foreign = master.memory / _REAL_OPEN_CROSSING_PATH
    foreign.parent.mkdir(parents=True, exist_ok=True)
    foreign.write_text(_crossing_json("261130-FEA-crossing-1", closed=False), encoding="utf-8")
    _git(master.memory, "add", "-A")
    _git(master.memory, "commit", "-q", "-m", "converted base with inherited open crossing")
    incoming_open = _git(master.memory, "rev-parse", "HEAD")

    # Corrupt JSON in bases[0] is NEVER misclassified as inheritedOpenHistory.
    _git(master.memory, "switch", "-c", "corrupt-base", incoming_open)
    corrupt_path = "knowledge/history/corrupt-file.json"
    (master.memory / corrupt_path).write_text("{not valid json", encoding="utf-8")
    _git(master.memory, "add", "-A")
    _git(master.memory, "commit", "-q", "-m", "corrupt history file in base")
    corrupt_base = _git(master.memory, "rev-parse", "HEAD")
    req_corrupt = wt_services.LandingGateRequest(
        memory_repository=master.memory,
        memory_commit=corrupt_base,
        memory_bases=(corrupt_base,),
        code_repository=master.code,
        code_commit=master.code_base,
        code_base=master.code_base,
        series_contract=master.series.contract_path.as_posix(),
    )
    _findings_c, inherited_c = _master_history_ownership_check(req_corrupt)
    assert _REAL_OPEN_CROSSING_PATH in inherited_c
    assert corrupt_path not in inherited_c

    # inheritedOpenHistory surfaces through real integrate_result, record_landing_result,
    # AND project_landing_answer for both worktree_integrate and worktree_record_landing!
    series_path, scode_head, s_open = _setup_sprint_series_with_inherited_open(tmp_path)
    series = load_contract(series_path)

    int_res = integrate_result(
        WorktreeArgs(contract_path=series.contract_path, dry_run=True), series
    )
    assert int_res.payload.get("inheritedOpenHistory") == [_REAL_OPEN_CROSSING_PATH], int_res
    projected_int = project_landing_answer(
        "worktree_integrate", {"ok": int_res.returncode == 0, **int_res.payload}
    )
    assert projected_int is not None
    assert projected_int.get("inheritedOpenHistory") == [_REAL_OPEN_CROSSING_PATH]

    rec = record_landing_result(
        WorktreeArgs(
            contract_path=series.contract_path,
            dry_run=True,
            landed_code_commit=scode_head,
            landed_memory_content_commit=s_open,
        )
    )
    assert rec.payload.get("inheritedOpenHistory") == [_REAL_OPEN_CROSSING_PATH]
    projected_rec = project_landing_answer(
        "worktree_record_landing", {"ok": rec.returncode == 0, **rec.payload}
    )
    assert projected_rec is not None
    assert projected_rec.get("inheritedOpenHistory") == [_REAL_OPEN_CROSSING_PATH]


def test_r96_master_sync_leaf_closeout_review_bound_and_finalize_pass(tmp_path: Path) -> None:
    """End-to-end: master sync writes .ar-sidecars/sync-stale-entries.json -> leaf closeout binds
    the review block -> leaf integrate -> lifecycle_finalize_task PASS (L96-R1..L96-R5)."""

    contract, config = _converted_closeout_fixture(tmp_path)
    series_path = contract.task_root / "series-contract.md"
    series = load_contract(series_path)
    assert series.contract_path.parent == contract.task_root
    assert series.memory_repo_path is not None

    # Advance the series source branch on code + memory and run real worktree_sync on the master.
    _git(series.code_repo_path, "switch", "-q", series.code_source_branch)
    commit(series.code_repo_path, {"upstream_sync_note.txt": "master sync\n"}, "upstream code")
    _git(series.memory_repo_path, "switch", "-q", series.memory_source_branch)
    commit(
        series.memory_repo_path,
        {"docs/upstream_sync_note.md": "# upstream memory\n"},
        "upstream memory",
    )
    synced_master = worktree_tools.worktree_sync_tool(
        config,
        contract_path=series.contract_path.as_posix(),
        memory_sync_choice="merge-memory",
        dry_run=False,
    )
    assert synced_master["ok"], synced_master
    assert sync_stale_entries_path(series).is_file()
    assert not (contract.task_root / SYNC_STALE_ENTRIES_FILENAME).exists()

    # Sync leaf onto updated master so closeout source heads match, record memory PASS, close out.
    synced_leaf = worktree_tools.worktree_sync_tool(
        config,
        contract_path=contract.contract_path.as_posix(),
        memory_sync_choice="merge-memory",
        dry_run=False,
    )
    assert synced_leaf["ok"], synced_leaf
    contract = load_contract(contract.contract_path)

    rel = "reviewer/r96-e2e/memory-verdict.md"
    verdict_file = contract.worktree_group / ROLE_REPORT_DIRECTORY / rel
    verdict_file.parent.mkdir(parents=True, exist_ok=True)
    verdict_file.write_text("# Memory Review Verdict: PASS\n", encoding="utf-8")
    recorded = _record_memory_round(config, contract, verdict_ref=verdict_file.as_posix())
    assert recorded["ok"] is True, recorded

    closed = _apply(config, contract)
    assert closed["ok"], closed
    assert contract.memory_worktree is not None
    history = json.loads(
        _git(
            contract.memory_worktree,
            "show",
            f"HEAD:knowledge/history/{contract.leaf_id}.json",
        )
    )
    assert history["closed"] is True
    assert history["review"]["verdictRef"] == f"notes/reports/{rel}"

    integrated = worktree_tools.worktree_integrate_tool(
        config,
        contract_path=contract.contract_path.as_posix(),
        strategy="ff-only",
        dry_run=False,
    )
    assert integrated["ok"], integrated

    finalized = worktree_tools.lifecycle_finalize_task_tool(
        config,
        contract_path=contract.contract_path.as_posix(),
    )
    assert finalized["ok"], finalized
    assert sync_stale_entries_path(series).is_file()
    assert not (contract.task_root / SYNC_STALE_ENTRIES_FILENAME).exists()
