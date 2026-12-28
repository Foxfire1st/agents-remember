"""Shared E2E scenario runner for offline stub and real installed Bend2 verification suites."""

from __future__ import annotations

import json
from pathlib import Path

from agents_remember.application.knowledge_gate import (
    evaluate_leaf_gate,
    evaluate_pre_review_leaf_gate,
)
from agents_remember.application.knowledge_gate.formal import (
    FORMAL_CLAIM_FAILED,
    FORMAL_CLAIM_STALE,
    FORMAL_EXCEPTION_STALE,
    FORMAL_EXCEPTION_UNAUTHORIZED,
    FORMAL_REPLAY_MISSING,
)
from agents_remember.application.knowledge_gate.landing import landing_verdict
from agents_remember.application.knowledge_worklist.code import CodeTrees
from agents_remember.application.knowledge_writer.assumption_materialization import (
    MaterializationOptions,
    materialize_leaf_assumptions,
)
from agents_remember.application.review_tree_knowledge import read_review_trees
from agents_remember.application.task_docs.task_doc_tools import (
    TaskDocEdit,
    TaskDocTarget,
    task_doc_tool,
)
from agents_remember.models.knowledge_files import canonical_text, record_path
from agents_remember.models.knowledge_files.assumptions import compute_assertion_digest
from agents_remember.models.knowledge_files.formal import formal_bytes_sha256
from agents_remember.serving.review_trees import ReviewTreesQuery
from agents_remember.tasks import read_task_doc, write_task_doc
from agents_remember.tasks.document import Decision
from agents_remember.worktrees.knowledge_gate import close_owner_history
from agents_remember.worktrees.modules.git import worktree_candidate_tree
from agents_remember.worktrees.route_review import require_current_route_review
from agents_remember.worktrees.services import LandingGateRequest
from fv3_r06_e2e_fixture import (
    CODE_BAL,
    CODE_EXC,
    CODE_LAT,
    REPO_ID,
    TASK_NAME,
    FormalArtifactSpec,
    FormalRunnerHandle,
    build_fixture,
    commit_files,
    ensure_history_open,
    git,
    make_offline_runner,
    read_mcp_record,
    record_replay_and_close_history,
    run_and_write_formal_package,
    sidecar_doc,
)

__all__ = [
    "FormalRunnerHandle",
    "assert_blocking_gate_and_developer_exception",
    "assert_premise_change_reopens_while_bend_passes",
    "assert_shared_guarantee_evidence_parity",
    "assert_workflow_a_in_development",
    "assert_workflow_b_later_proof_after_disposal",
    "make_offline_runner",
]


def assert_workflow_a_in_development(tmp_path: Path, runner: FormalRunnerHandle) -> None:
    """Scenario 1: Workflow A (Worker assumptions -> Reviewer -> ASM -> Bend2 -> Replay -> Land)."""
    fix = build_fixture(tmp_path)
    leaf = fix.open_leaf("261222-FV6-L1", "01_workflow_a", proof_required=("INV-FV0601",))

    # Worker edits code and declares workerAssumptions on task_doc.
    (leaf.code_wt / CODE_BAL).write_text(
        "def transfer(x: int) -> int:\n    return x + 0\n", encoding="utf-8"
    )
    prop = "Transfer input x is a natural number."
    basis = "Enforced by caller validation in pkg/balance.py."
    d1 = compute_assertion_digest(prop, basis, (CODE_BAL,))
    target = TaskDocTarget(repo_id=REPO_ID, task_name=TASK_NAME, slug=leaf.slug)
    task_doc_tool(
        fix.config,
        target,
        operation="set_field",
        edit=TaskDocEdit(
            fields={
                "workerAssumptions": {
                    "entries": [
                        {
                            "key": "a1",
                            "proposition": prop,
                            "basis": basis,
                            "targets": [CODE_BAL],
                        }
                    ]
                }
            }
        ),
    )

    # Reviewer records code PASS with assumption endorsement.
    code_verdict = fix.task_root / "notes" / "reports" / "l1-code-pass.md"
    code_verdict.parent.mkdir(parents=True, exist_ok=True)
    code_verdict.write_text("# Code Review PASS\n", encoding="utf-8")
    task_doc_tool(fix.config, target, operation="begin_review")
    task_doc_tool(
        fix.config,
        target,
        operation="record_review",
        edit=TaskDocEdit(
            review={
                "reviewKind": "code",
                "verdict": "pass",
                "verdictRef": "notes/reports/l1-code-pass.md",
                "producerChecksConfirmed": True,
                "assumptions": {
                    "entries": [
                        {
                            "key": "r1",
                            "assessedKey": "a1",
                            "assessedDigest": d1,
                            "proposition": prop,
                            "basis": basis,
                            "targets": [CODE_BAL],
                            "stance": "accepted",
                            "reason": "Checked transfer input path.",
                            "ref": {"path": "notes/reports/l1-code-pass.md"},
                        }
                    ]
                },
            }
        ),
    )

    # Curator materializes ASM-* deterministically via knowledge_write.
    mat = materialize_leaf_assumptions(
        leaf.contract,
        config=fix.config,
        options=MaterializationOptions(commit=True, refresh_briefs=False),
    )
    assert mat.ok is True and mat.state == "written", mat
    asm_files = sorted((leaf.mem_wt / "knowledge" / "assumptions").glob("ASM-*.json"))
    asm_id = next(
        json.loads(p.read_text(encoding="utf-8"))["id"]
        for p in asm_files
        if json.loads(p.read_text(encoding="utf-8"))["proposition"] == prop
    )

    # Refresh realization anchor for edited pkg/balance.py and add history rows for code edit.
    old_sidecar = json.loads((leaf.mem_wt / f"onboarding/{CODE_BAL}.json").read_text("utf-8"))
    before_anchor = {"path": CODE_BAL, **old_sidecar["realizes"][0]["anchor"]}
    cand_code_tree = worktree_candidate_tree(leaf.code_wt, tmp_path / "l1-code-snap.idx")
    code_blob = git(leaf.code_wt, "hash-object", "-w", str(leaf.code_wt / CODE_BAL))
    resolved = CodeTrees.open(leaf.code_wt, cand_code_tree, cand_code_tree).resolve(
        CODE_BAL, {"kind": "symbol", "name": "transfer"}, code_blob, code_blob
    )
    assert resolved is not None
    new_anchor = {
        "locator": {"kind": "symbol", "name": "transfer"},
        "blob": code_blob,
        "content": resolved.content,
    }
    (leaf.mem_wt / f"onboarding/{CODE_BAL}.json").write_text(
        canonical_text(sidecar_doc(CODE_BAL, "RLZ-FV0601", "INV-FV0601", new_anchor)),
        encoding="utf-8",
    )
    hist_path = leaf.mem_wt / "knowledge" / "history" / f"{leaf.leaf_id}.json"
    hist_doc = json.loads(hist_path.read_text(encoding="utf-8"))
    hist_doc["rows"].extend(
        [
            {
                "id": "ROW-FV0601",
                "subject": "INV-FV0601",
                "disposition": "no_impact",
                "reason": "Identity return preserves transfer conservation.",
                "items": [formal_bytes_sha256(b"wl-inv-1")],
                "revision": 1,
                "covers": [
                    {
                        "id": "RLZ-FV0601",
                        "before": before_anchor,
                        "after": {"path": CODE_BAL, **new_anchor},
                    }
                ],
            },
            {
                "id": "ROW-FV0602",
                "subject": f"onboarding:{CODE_BAL}",
                "disposition": "no_impact",
                "reason": "Transfer purpose unchanged.",
                "items": [formal_bytes_sha256(b"wl-card-1")],
                "sources": [{"path": CODE_BAL, "blob": code_blob}],
            },
            {
                "id": "ROW-FV0603",
                "subject": "onboarding:overview",
                "disposition": "no_impact",
                "reason": "Overview unchanged.",
                "items": [formal_bytes_sha256(b"wl-ov-1")],
                "sources": [{"path": CODE_BAL, "blob": code_blob}],
            },
        ]
    )
    hist_path.write_text(canonical_text(hist_doc), encoding="utf-8")

    # Curator writes Bend2 source, runs verification check, authors PPK-* + FCL-*.
    ppk_path, cur_run = run_and_write_formal_package(
        leaf,
        runner,
        FormalArtifactSpec(
            ppk_id="PPK-FV0601",
            fcl_id="FCL-FV0601",
            inv_id="INV-FV0601",
            asm_ids=(asm_id,),
            code_scope=(CODE_BAL,),
            source_rel="knowledge/formal-sources/balance/spec.bend",
            slug="balance-proof",
            source_text=runner.positive_source,
        ),
    )
    candidate = leaf.capture(tmp_path / "idx-l1")

    # Pre-review MQC gate passes with pending_reviewer_replay; closeout blocks until replay.
    pre = evaluate_pre_review_leaf_gate(leaf.contract, candidate, persist_worklist=False)
    assert pre is not None and pre.ok is True, pre.refusal() if pre else "none"
    assert pre.formal_summary is not None
    assert pre.formal_summary["status"] == "pending_reviewer_replay"
    no_replay = evaluate_leaf_gate(leaf.contract, candidate, persist_worklist=False)
    assert no_replay is not None and not no_replay.ok
    assert any(f.code == FORMAL_REPLAY_MISSING for f in no_replay.findings)

    # Reviewer replays package independently, matches digests, records memory PASS, and lands!
    nc_rev = leaf.wt_group / "nc-rev-l1.bend"
    nc_rev.write_text(runner.negative_source, encoding="utf-8")
    rev_run = runner.check(
        ppk_path, memory_root=leaf.mem_wt, negative_control_path=nc_rev, runner_role="ci"
    )
    assert rev_run.ok and rev_run.evidence is not None and cur_run.evidence is not None
    assert rev_run.evidence.sourceClosureSha256 == cur_run.evidence.sourceClosureSha256
    assert rev_run.evidence.emittedBendttSha256 == cur_run.evidence.emittedBendttSha256

    record_replay_and_close_history(fix, leaf, "PPK-FV0601", rev_run, candidate)
    fix.land_leaf_and_dispose(leaf, code_changed=True)

    rec = read_mcp_record(fix, "INV-FV0601")
    assert rec["state"] == "view"
    assert rec["formalEvidence"]["status"] == "verified"


def assert_workflow_b_later_proof_after_disposal(
    tmp_path: Path, runner: FormalRunnerHandle
) -> None:
    """Scenario 2: Workflow B proves saved memory after original workspace disposal with zero code diff."""
    fix = build_fixture(tmp_path)
    # Create & immediately dispose an earlier code leaf so original workspace does not exist.
    orig = fix.open_leaf("261222-FV6-L1", "01_orig_code")
    ensure_history_open(orig)
    close_owner_history(orig.mem_wt, orig.leaf_id)
    fix.land_leaf_and_dispose(orig, code_changed=False)
    assert not orig.code_wt.exists() and not orig.wt_group.exists()

    # Open a new memory-only formal-proof leaf on saved memory with zero code changes.
    later = fix.open_leaf("261222-FV6-L2", "02_workflow_b", proof_required=("INV-FV0602",))
    route_check = require_current_route_review(later.contract)
    assert route_check == {"required": False, "status": "not-required-no-code-change"}

    ensure_history_open(later)
    ppk_path, _ = run_and_write_formal_package(
        later,
        runner,
        FormalArtifactSpec(
            ppk_id="PPK-FV0602",
            fcl_id="FCL-FV0602",
            inv_id="INV-FV0602",
            asm_ids=("ASM-FV0602",),
            code_scope=(CODE_LAT,),
            source_rel="knowledge/formal-sources/later/spec.bend",
            slug="later-proof",
            source_text=runner.positive_source,
        ),
    )
    nc_rev = later.wt_group / "nc-rev-l2.bend"
    nc_rev.write_text(runner.negative_source, encoding="utf-8")
    rev_run = runner.check(
        ppk_path, memory_root=later.mem_wt, negative_control_path=nc_rev, runner_role="ci"
    )
    cand = later.capture(tmp_path / "idx-l2")
    record_replay_and_close_history(fix, later, "PPK-FV0602", rev_run, cand)
    fix.land_leaf_and_dispose(later, code_changed=False)

    rec = read_mcp_record(fix, "INV-FV0602")
    assert rec["state"] == "view"
    assert rec["formalEvidence"]["status"] == "verified"


def assert_premise_change_reopens_while_bend_passes(
    tmp_path: Path, runner: FormalRunnerHandle
) -> None:
    """Scenario 3: Disputing ASM-* reopens FCL-* to stale even while .bend still passes Bend2."""
    fix = build_fixture(tmp_path)
    leaf1 = fix.open_leaf("261222-FV6-L2", "02_base_proof", proof_required=("INV-FV0602",))
    ensure_history_open(leaf1)
    ppk_path, _ = run_and_write_formal_package(
        leaf1,
        runner,
        FormalArtifactSpec(
            ppk_id="PPK-FV0602",
            fcl_id="FCL-FV0602",
            inv_id="INV-FV0602",
            asm_ids=("ASM-FV0602",),
            code_scope=(CODE_LAT,),
            source_rel="knowledge/formal-sources/later/spec.bend",
            slug="later-proof",
            source_text=runner.positive_source,
        ),
    )
    nc1 = leaf1.wt_group / "nc1.bend"
    nc1.write_text(runner.negative_source, encoding="utf-8")
    rev1 = runner.check(
        ppk_path, memory_root=leaf1.mem_wt, negative_control_path=nc1, runner_role="ci"
    )
    record_replay_and_close_history(fix, leaf1, "PPK-FV0602", rev1, leaf1.capture(tmp_path / "i1"))
    fix.land_leaf_and_dispose(leaf1, code_changed=False)

    # Later leaf disputes ASM-FV0602 without touching .bend.
    leaf2 = fix.open_leaf("261222-FV6-L3", "03_dispute_asm")
    asm_path = leaf2.mem_wt / record_path("assumption", "ASM-FV0602", "saved-premise")
    asm_doc = json.loads(asm_path.read_text(encoding="utf-8"))
    asm_doc["revision"] = 2
    d_asm = compute_assertion_digest(asm_doc["proposition"], asm_doc["basis"], ())
    asm_doc["assessments"] = [
        {
            "role": "reviewer",
            "task": leaf2.leaf_id,
            "stance": "disputed",
            "reason": "Caller accepts negative adjustments during reversal.",
            "assessedAssertionDigest": d_asm,
        }
    ]
    asm_path.write_text(canonical_text(asm_doc), encoding="utf-8")
    ensure_history_open(
        leaf2,
        rows=[
            {
                "id": "ROW-FV0604",
                "subject": "ASM-FV0602",
                "disposition": "changed",
                "effect": "weaken",
                "reason": "Reviewer disputed non-negativity premise.",
                "items": [formal_bytes_sha256(b"wl-asm-1")],
                "revision": 2,
            }
        ],
    )

    # .bend STILL passes Bend2 + BendTT!
    still_ok = runner.check(
        leaf2.mem_wt / record_path("proof_package", "PPK-FV0602", "later-proof"),
        memory_root=leaf2.mem_wt,
        negative_control_path=None,
        runner_role="ci",
    )
    assert still_ok.ok is True

    # Yet gate and knowledge_read reopen FCL-FV0602 to stale!
    cand2 = leaf2.capture(tmp_path / "i2")
    gate = evaluate_leaf_gate(leaf2.contract, cand2, persist_worklist=False)
    assert gate is not None and not gate.ok
    assert any(f.code == FORMAL_CLAIM_STALE for f in gate.findings), gate.refusal()
    rec = read_mcp_record(fix, "INV-FV0602", memory_root=leaf2.mem_wt)
    assert rec["formalEvidence"]["status"] == "stale"
    assert "ASM-FV0602" in rec["formalEvidence"]["disputedAssumptionIds"]


def assert_blocking_gate_and_developer_exception(
    tmp_path: Path, runner: FormalRunnerHandle
) -> None:
    """Scenario 4: Failed proof blocks gate; Developer-authorized FormalException unblocks as 'exception'."""
    fix = build_fixture(tmp_path)
    leaf = fix.open_leaf("261222-FV6-L4", "04_exception", proof_required=("INV-FV0603",))
    ensure_history_open(leaf)

    # Run real/stub Bend2 on the false theorem -> fails and blocks gate.
    run_and_write_formal_package(
        leaf,
        runner,
        FormalArtifactSpec(
            ppk_id="PPK-FV0603",
            fcl_id="FCL-FV0603",
            inv_id="INV-FV0603",
            asm_ids=(),
            code_scope=(CODE_EXC,),
            source_rel="knowledge/formal-sources/exc/spec.bend",
            slug="exc-proof",
            source_text=runner.negative_source,
        ),
        expect_pass=False,
    )
    blocked = evaluate_leaf_gate(
        leaf.contract, leaf.capture(tmp_path / "i4a"), persist_worklist=False
    )
    assert blocked is not None and not blocked.ok
    assert any(f.code == FORMAL_CLAIM_FAILED for f in blocked.findings)

    # Self-authored FormalException WITHOUT TaskDocument Developer decision is REFUSED.
    code_blob = git(leaf.code_wt, "rev-parse", f"HEAD:{CODE_EXC}")
    exc = {
        "authorizer": "developer",
        "task": leaf.leaf_id,
        "reason": "Temporary exception while proof obligation is refactored.",
        "boundTargetRevision": 1,
        "boundCodeScopeBlobs": {CODE_EXC: code_blob},
        "boundAssumptionRevisions": {},
        "recordedAt": "2026-12-28T09:10:00+00:00",
    }
    fcl_path = leaf.mem_wt / record_path("formal_claim", "FCL-FV0603", "exc-proof")
    fcl_doc = json.loads(fcl_path.read_text(encoding="utf-8"))
    fcl_doc["exception"] = exc
    fcl_path.write_text(canonical_text(fcl_doc), encoding="utf-8")

    unauth = evaluate_leaf_gate(
        leaf.contract, leaf.capture(tmp_path / "i4b"), persist_worklist=False
    )
    assert unauth is not None and not unauth.ok
    assert any(f.code == FORMAL_EXCEPTION_UNAUTHORIZED for f in unauth.findings)

    # Developer authorizes the scoped exception on TaskDocument -> unblocks with status 'exception'.
    doc = read_task_doc(leaf.leaf_json)
    write_task_doc(
        fix.task_root,
        doc.model_copy(
            update={
                "decisions": [
                    Decision(
                        at="2026-12-28",
                        decision="Developer approves FormalException for FCL-FV0603 (INV-FV0603).",
                        rationale="Scoped temporary exception approved by developer.",
                    )
                ]
            }
        ),
    )
    ok_gate = evaluate_leaf_gate(
        leaf.contract, leaf.capture(tmp_path / "i4c"), persist_worklist=False
    )
    assert ok_gate is not None and ok_gate.ok is True, ok_gate.refusal() if ok_gate else "none"
    assert ok_gate.formal_summary is not None and ok_gate.formal_summary["status"] == "exception"

    close_owner_history(leaf.mem_wt, leaf.leaf_id)
    fix.land_leaf_and_dispose(leaf, code_changed=False)

    rec = read_mcp_record(fix, "INV-FV0603")
    assert rec["formalEvidence"]["status"] == "exception"
    assert rec["formalEvidence"]["status"] != "verified"

    # Mutating exception-bound code invalidates the exception at landing.
    leaf_drift = fix.open_leaf("261222-FV6-L5", "05_exc_drift")
    code_v2 = commit_files(
        leaf_drift.code_wt,
        {CODE_EXC: "def guard_exc(x: int) -> int:\n    return x + 1\n"},
        "edit excepted code",
    )
    mem_v2 = commit_files(leaf_drift.mem_wt, {}, "pair v2", code_commit=code_v2)
    drift_verdict = landing_verdict(
        LandingGateRequest(
            memory_repository=fix.mem_repo,
            memory_commit=mem_v2,
            memory_bases=(leaf_drift.mem_base,),
            code_repository=fix.code_repo,
            code_commit=code_v2,
            code_base=leaf_drift.code_base,
        )
    )
    assert any(f.code == FORMAL_EXCEPTION_STALE for f in drift_verdict.findings)


def assert_shared_guarantee_evidence_parity(tmp_path: Path, runner: FormalRunnerHandle) -> None:
    """Scenario 5: knowledge_read and Intent Reviewer emit identical GuaranteeFormalEvidence."""
    fix = build_fixture(tmp_path)
    leaf = fix.open_leaf("261222-FV6-L6", "06_parity")
    ensure_history_open(leaf)

    # 1) Verified INV-FV0601
    run_and_write_formal_package(
        leaf,
        runner,
        FormalArtifactSpec(
            ppk_id="PPK-FV0601",
            fcl_id="FCL-FV0601",
            inv_id="INV-FV0601",
            asm_ids=(),
            code_scope=(CODE_BAL,),
            source_rel="knowledge/formal-sources/balance/spec.bend",
            slug="balance-proof",
            source_text=runner.positive_source,
        ),
    )
    # 2) Stale INV-FV0602 (disputed ASM-FV0602)
    run_and_write_formal_package(
        leaf,
        runner,
        FormalArtifactSpec(
            ppk_id="PPK-FV0602",
            fcl_id="FCL-FV0602",
            inv_id="INV-FV0602",
            asm_ids=("ASM-FV0602",),
            code_scope=(CODE_LAT,),
            source_rel="knowledge/formal-sources/later/spec.bend",
            slug="later-proof",
            source_text=runner.positive_source,
        ),
    )
    asm_path = leaf.mem_wt / record_path("assumption", "ASM-FV0602", "saved-premise")
    asm_doc = json.loads(asm_path.read_text(encoding="utf-8"))
    asm_doc["assessments"] = [
        {
            "role": "reviewer",
            "task": leaf.leaf_id,
            "stance": "disputed",
            "reason": "Disputed in parity check.",
            "assessedAssertionDigest": compute_assertion_digest(
                asm_doc["proposition"], asm_doc["basis"], ()
            ),
        }
    ]
    asm_path.write_text(canonical_text(asm_doc), encoding="utf-8")

    # 3) Developer-authorized FormalException on INV-FV0603
    exc = {
        "authorizer": "developer",
        "task": leaf.leaf_id,
        "reason": "Scoped exception in parity check.",
        "boundTargetRevision": 1,
        "boundCodeScopeBlobs": {CODE_EXC: git(leaf.code_wt, "rev-parse", f"HEAD:{CODE_EXC}")},
        "boundAssumptionRevisions": {},
        "recordedAt": "2026-12-28T09:15:00+00:00",
    }
    run_and_write_formal_package(
        leaf,
        runner,
        FormalArtifactSpec(
            ppk_id="PPK-FV0603",
            fcl_id="FCL-FV0603",
            inv_id="INV-FV0603",
            asm_ids=(),
            code_scope=(CODE_EXC,),
            source_rel="knowledge/formal-sources/exc/spec.bend",
            slug="exc-proof",
            source_text=runner.negative_source,
            exception=exc,
        ),
        expect_pass=False,
    )

    review = read_review_trees(
        fix.config,
        ReviewTreesQuery(repository_id=REPO_ID, master=TASK_NAME, leaf_id=leaf.leaf_id),
    )
    assert review.state == "trees", review
    wire = review.model_dump(mode="json", by_alias=True, exclude_none=True)
    guarantees = wire["formal_evidence"]["after"]["guarantees"]

    expected = {"INV-FV0601": "verified", "INV-FV0602": "stale", "INV-FV0603": "exception"}
    for inv_id, exp_status in expected.items():
        reader_doc = read_mcp_record(fix, inv_id, memory_root=leaf.mem_wt)
        assert reader_doc["state"] == "view", reader_doc
        assert reader_doc["formalEvidence"] == guarantees[inv_id], inv_id
        assert guarantees[inv_id]["status"] == exp_status, inv_id
    assert guarantees["INV-FV0601"]["sourcePaths"] == ["knowledge/formal-sources/balance/spec.bend"]
    assert "ASM-FV0602" in guarantees["INV-FV0602"]["disputedAssumptionIds"]
    assert guarantees["INV-FV0603"]["exceptions"][0]["valid"] is True
