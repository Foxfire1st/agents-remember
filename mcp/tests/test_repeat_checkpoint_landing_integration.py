"""Real-Git integration and tamper regressions for repeat-checkpoint landing, debt clearing, and abandon guards (A1-A5)."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, cast
from unittest.mock import patch

import pytest
from agents_remember.application.knowledge_worklist.code import CodeTrees
from agents_remember.application.worktree_services import build_default_worktree_services
from agents_remember.kernel.coordination_context.contract_sidecars import (
    PARTIAL_LANDINGS_FILENAME,
    PARTIAL_LANDINGS_SCHEMA,
    POST_LANDING_DEBT_FILENAME,
    POST_LANDING_DEBT_SCHEMA,
    SYNC_STALE_ENTRIES_FILENAME,
    SYNC_STALE_ENTRIES_SCHEMA,
    canonical_sidecar_path,
    legacy_sidecar_path,
)
from agents_remember.models.knowledge_files.canonical import canonical_text
from agents_remember.tasks import SubTaskRef, TaskDocument, read_task_doc, write_task_doc
from agents_remember.worktrees import reopen_series as reopen_series_mod
from agents_remember.worktrees import services as wt_services
from agents_remember.worktrees.integration.integration_ref_transaction import IntegratedCommits
from agents_remember.worktrees.integration.landing_debt.landing_policy import (
    CheckpointTransitionAction,
)
from agents_remember.worktrees.integration.landing_debt.sidecar import (
    _sidecar_matches_contract_landing,
    debt_sidecar_path,
    is_partial_landing_acknowledged,
    partial_landings_path,
    post_landing_debt_for_retirement,
    record_partial_landing,
)
from agents_remember.worktrees.integration.landing_debt.unrecorded import (
    UNRECORDED_LANDING_CODE,
    can_record_final_master,
    evaluate_record_landing_transition,
    is_master_final_completed,
    unrecorded_landing_refusal,
)
from agents_remember.worktrees.integration.standalone_pr_landing import (
    CONTRACT_ABANDONED_CODE,
    canonicalize_commit_oid,
)
from agents_remember.worktrees.knowledge_gate import master_document_base
from agents_remember.worktrees.modules.abandon import abandon_result
from agents_remember.worktrees.modules.args import WorktreeArgs
from agents_remember.worktrees.modules.guidance import carryover_done, lifecycle_guidance
from agents_remember.worktrees.modules.integrate import _integrated_result
from agents_remember.worktrees.modules.record_landing import (
    _judged_master_code,
    record_landing_result,
)
from agents_remember.worktrees.reopen_series import reopen_series
from agents_remember.worktrees.worktree_contract import (
    ContractCells,
    WorktreeContract,
    amend_contract,
    contract_publication_text,
    leaf_enclosure_path,
    load_contract,
    write_contract,
)
from lifecycle_enclosure_test_support import (
    publish_test_enclosure,
    terminalize_test_enclosure,
)
from test_checkpoint_landing import _fixture as _series_fixture
from test_checkpoint_landing import _set_master
from test_knowledge_closeout_gate import ADMITTED, commit, invariant, sidecar
from test_master_retirement import World
from test_record_landing import _commit_on, _fixture, _synced

pytestmark = pytest.mark.integration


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


def _set_leaves(
    contract: WorktreeContract,
    rows: list[tuple[str, Literal["Completed", "planning", "inProgress", "abandoned"]]],
    *,
    master_status: Literal["inProgress", "Completed", "abandoned"] = "inProgress",
) -> None:
    doc = read_task_doc(contract.task_root / "task.json")
    updated_rows = [
        SubTaskRef(number=lid, name=f"Leaf {lid}", file=f"{lid.lower()}.json", status=st)
        for lid, st in rows
    ]
    write_task_doc(
        contract.task_root,
        doc.model_copy(update={"status": master_status, "subTasks": updated_rows}),
    )
    for lid, st in rows:
        write_task_doc(
            contract.task_root,
            TaskDocument.model_validate(
                {
                    "id": lid,
                    "slug": lid.lower(),
                    "title": f"Leaf {lid}",
                    "kind": "subTask",
                    "status": st,
                    "repo": contract.repo_name,
                    "createdAt": "2026-08-15T00:00:00+00:00",
                    "objective": f"Objective {lid}.",
                    "requirements": [f"Requirement {lid}."],
                }
            ),
        )


def _write_landed_leaf(
    series: WorktreeContract,
    *,
    leaf_id: str,
    code_pair: tuple[str, str],
    mem_pair: tuple[str, str],
) -> WorktreeContract:
    assert series.memory_repo_path is not None
    enc = replace(
        series,
        kind="leaf",
        leaf_id=leaf_id,
        contract_path=leaf_enclosure_path(series.task_root, leaf_id),
        parent_contract_path=series.contract_path,
        code_source_branch=series.code_work_branch,
        code_work_branch=f"ar/{leaf_id.lower()}",
        code_base_commit=code_pair[0],
        code_commit=code_pair[1],
        memory_source_branch=series.memory_work_branch,
        memory_work_branch=f"ar/{leaf_id.lower()}",
        memory_base_commit=mem_pair[0],
        memory_content_commit=mem_pair[1],
        memory_worktree=series.memory_repo_path,
        ledger_path=series.memory_repo_path / "memory.md",
        closeout_status="completed",
        integration_status="completed",
        cleanup="completed",
        integrated_code_commit=code_pair[1],
        integrated_memory_content_commit=mem_pair[1],
        sync_log=(),
    )
    write_contract(enc.contract_path, enc)
    return enc


def _commit_code_files(repo: Path, branch: str, files: dict[str, str], msg: str) -> str:
    _git(repo, "switch", branch)
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", branch)


def _publish_branch_to_super(contract: WorktreeContract, *, code: str, mem: str) -> None:
    assert contract.memory_repo_path is not None
    _git(contract.code_repo_path, "branch", "-f", "super", code)
    _git(contract.code_repo_path, "update-ref", "refs/remotes/origin/super", code)
    _git(contract.memory_repo_path, "branch", "-f", "super", mem)
    _git(contract.memory_repo_path, "update-ref", "refs/remotes/origin/super", mem)


def _file_anchor_at(code_repo: Path, path: str, commit_sha: str) -> dict[str, Any]:
    tree = _git(code_repo, "rev-parse", f"{commit_sha}^{{tree}}")
    blob = _git(code_repo, "rev-parse", f"{commit_sha}:{path}")
    locator: dict[str, Any] = {"kind": "file"}
    resolved = CodeTrees.open(code_repo, tree, tree).resolve(path, locator, blob, blob)
    assert resolved is not None, f"file anchor did not resolve for {path} at {commit_sha}"
    return {"locator": locator, "blob": blob, "content": resolved.content}


def _stale_entries_dict(payload: dict[str, object]) -> dict[str, Any]:
    raw = payload["staleEntries"]
    assert isinstance(raw, dict)
    return cast(dict[str, Any], raw)


def _anchor_files(
    code_repo: Path,
    *,
    code_commit: str,
    keep_path: str,
    stale_path: str,
    stale_commit: str,
) -> dict[str, str]:
    inv1_id, inv2_id = "INV-AAAAAA", "INV-BBBBBB"
    inv1_path = "knowledge/invariants/INV-AAAAAA-keep.json"
    inv2_path = "knowledge/invariants/INV-BBBBBB-stale.json"
    files = {
        inv1_path: invariant(inv1_id, "Keep anchor current at C2.", revision=1, admission=ADMITTED),
        inv2_path: invariant(
            inv2_id, "Track stale anchor across checkpoints.", revision=1, admission=ADMITTED
        ),
        f"onboarding/{keep_path}.md": "# keep\n",
        f"onboarding/{stale_path}.md": "# stale\n",
        f"onboarding/{keep_path}.json": sidecar(
            keep_path,
            [
                {
                    "id": "RLZ-000001",
                    "invariant": inv1_id,
                    "role": "enforcement",
                    "rationale": "Enforced directly in keep.py.",
                    "anchor": _file_anchor_at(code_repo, keep_path, code_commit),
                }
            ],
        ),
        f"onboarding/{stale_path}.json": sidecar(
            stale_path,
            [
                {
                    "id": "RLZ-000002",
                    "invariant": inv2_id,
                    "role": "enforcement",
                    "rationale": "Enforced directly in stale.py.",
                    "anchor": _file_anchor_at(code_repo, stale_path, stale_commit),
                }
            ],
        ),
    }
    return files


def _row_anchor(code_repo: Path, path: str, commit_sha: str) -> dict[str, Any]:
    return {**_file_anchor_at(code_repo, path, commit_sha), "path": path}


def _closed_history(leaf_id: str, rows: list[dict[str, object]]) -> dict[str, str]:
    numbered = [
        {"id": f"ROW-{idx:06d}", "items": [], **row} for idx, row in enumerate(rows, start=1)
    ]
    return {
        f"knowledge/history/{leaf_id}.json": canonical_text(
            {
                "schema": "ar-history/v1",
                "leaf": leaf_id,
                "closed": True,
                "rows": numbered,
            }
        )
    }


def _record_and_verify_checkpoint2_stale_debt(
    stored1: WorktreeContract, *, c1: str, m1: str
) -> tuple[WorktreeContract, str, str]:
    code_repo = stored1.code_repo_path
    mem_repo = stored1.memory_repo_path
    assert mem_repo is not None
    _set_leaves(
        stored1,
        [("L1", "Completed"), ("L2", "Completed"), ("L3", "planning"), ("L4", "planning")],
    )
    c2 = _commit_code_files(
        code_repo,
        "ar/master",
        {"src/keep.py": "def keep() -> int:\n    return 2\n", "src/stale.py": "VAL = 2\n"},
        "L2 edits both files",
    )
    _git(mem_repo, "switch", "ar/master")
    m2_files = {
        **_anchor_files(
            code_repo,
            code_commit=c2,
            keep_path="src/keep.py",
            stale_path="src/stale.py",
            stale_commit=c1,
        ),
        **_closed_history(
            "L2",
            [
                {
                    "subject": "INV-AAAAAA",
                    "disposition": "moved",
                    "revision": 1,
                    "covers": [
                        {
                            "id": "RLZ-000001",
                            "before": _row_anchor(code_repo, "src/keep.py", c1),
                            "after": _row_anchor(code_repo, "src/keep.py", c2),
                        }
                    ],
                    "reason": "Re-anchored to C2.",
                }
            ],
        ),
    }
    m2 = commit(mem_repo, m2_files, trailer=c2)
    _publish_branch_to_super(stored1, code=c2, mem=m2)
    _write_landed_leaf(stored1, leaf_id="L2", code_pair=(c1, c2), mem_pair=(m1, m2))

    cp2_dry = record_landing_result(
        WorktreeArgs(
            contract_path=stored1.contract_path,
            dry_run=True,
            landed_code_commit=c2,
            landed_memory_content_commit=m2,
            checkpoint=True,
        )
    )
    assert cp2_dry.returncode == 0 and cp2_dry.payload["state"] == "would-record", cp2_dry.payload
    assert _stale_entries_dict(cp2_dry.payload)["count"] == 1
    assert _stale_entries_dict(cp2_dry.payload)["record"] == ["src/stale.py#RLZ-000002"]

    cp2 = record_landing_result(
        WorktreeArgs(
            contract_path=stored1.contract_path,
            approved=True,
            landed_code_commit=c2,
            landed_memory_content_commit=m2,
            checkpoint=True,
        )
    )
    assert cp2.returncode == 0 and cp2.payload["state"] == "checkpointed", cp2.payload
    assert _stale_entries_dict(cp2.payload)["count"] == 1
    stored2 = load_contract(stored1.contract_path)
    assert stored2.stale_entries == ("src/stale.py#RLZ-000002",)

    # Plant a crash-staged final post-landing-debt.json matching (C2, M2) and prove same-pair
    # checkpoint retry surfaces contract staleEntries WITHOUT exposing final staleDocuments!
    crash_debt = debt_sidecar_path(stored2)
    crash_debt.parent.mkdir(parents=True, exist_ok=True)
    crash_debt.write_text(
        json.dumps(
            {
                "schema": POST_LANDING_DEBT_SCHEMA,
                "codeCommit": c2,
                "memoryContentCommit": m2,
                "staleDocumentsAnswer": {"count": 99, "documents": ["docs/fake.md"]},
            }
        ),
        encoding="utf-8",
    )
    cp2_retry = record_landing_result(
        WorktreeArgs(
            contract_path=stored2.contract_path,
            approved=True,
            landed_code_commit=c2,
            landed_memory_content_commit=m2,
            checkpoint=True,
        )
    )
    assert cp2_retry.returncode == 0 and cp2_retry.payload["state"] == "already-recorded"
    assert _stale_entries_dict(cp2_retry.payload)["record"] == ["src/stale.py#RLZ-000002"]
    assert "staleDocuments" not in cp2_retry.payload
    return stored2, c2, m2


def _verify_clean_checkpoint3_one_leg_and_final_promotion(
    stored2: WorktreeContract, *, c1: str, c2: str, m2: str
) -> None:
    code_repo = stored2.code_repo_path
    mem_repo = stored2.memory_repo_path
    assert mem_repo is not None
    _set_leaves(
        stored2,
        [("L1", "Completed"), ("L2", "Completed"), ("L3", "Completed"), ("L4", "planning")],
    )
    c3 = _commit_code_files(code_repo, "ar/master", {"src/stale.py": "VAL = 3\n"}, "L3 code")
    _git(mem_repo, "switch", "ar/master")
    m3_files = {
        **_anchor_files(
            code_repo,
            code_commit=c3,
            keep_path="src/keep.py",
            stale_path="src/stale.py",
            stale_commit=c3,
        ),
        **_closed_history(
            "L3",
            [
                {
                    "subject": "INV-BBBBBB",
                    "disposition": "moved",
                    "revision": 1,
                    "covers": [
                        {
                            "id": "RLZ-000002",
                            "before": _row_anchor(code_repo, "src/stale.py", c1),
                            "after": _row_anchor(code_repo, "src/stale.py", c3),
                        }
                    ],
                    "reason": "Re-anchored to C3.",
                }
            ],
        ),
    }
    m3 = commit(mem_repo, m3_files, trailer=c3)
    _publish_branch_to_super(stored2, code=c3, mem=m3)
    _write_landed_leaf(stored2, leaf_id="L3", code_pair=(c2, c3), mem_pair=(m2, m3))

    cp3 = record_landing_result(
        WorktreeArgs(
            contract_path=stored2.contract_path,
            approved=True,
            landed_code_commit=c3,
            landed_memory_content_commit=m3,
            checkpoint=True,
        )
    )
    assert cp3.returncode == 0 and cp3.payload["state"] == "checkpointed", cp3.payload
    assert "staleEntries" not in cp3.payload
    stored3 = load_contract(stored2.contract_path)
    assert stored3.stale_entries == ()

    # One-leg-unchanged checkpoint (C3, M4): code stays at C3 while memory advances M3 -> M4.
    _set_leaves(
        stored3,
        [("L1", "Completed"), ("L2", "Completed"), ("L3", "Completed"), ("L4", "Completed")],
    )
    _git(mem_repo, "switch", "ar/master")
    m4 = commit(mem_repo, _closed_history("L4", []), trailer=c3)
    _publish_branch_to_super(stored3, code=c3, mem=m4)
    _write_landed_leaf(stored3, leaf_id="L4", code_pair=(c3, c3), mem_pair=(m3, m4))
    cp4 = record_landing_result(
        WorktreeArgs(
            contract_path=stored3.contract_path,
            approved=True,
            landed_code_commit=c3,
            landed_memory_content_commit=m4,
            checkpoint=True,
        )
    )
    assert cp4.returncode == 0 and cp4.payload["state"] == "checkpointed", cp4.payload
    stored4 = load_contract(stored3.contract_path)

    # A2: Final closeout advances past (C3, M4) while keeping integration_status="checkpointed".
    c5 = _commit_code_files(code_repo, "ar/master", {"src/final.txt": "done\n"}, "Final closeout")
    _git(mem_repo, "switch", "ar/master")
    m5 = commit(mem_repo, {}, trailer=c5)
    closed_after_cp = amend_contract(
        replace(stored4, code_commit=c5, memory_content_commit=m5),
        ContractCells(closeout_status="completed"),
    )
    write_contract(stored4.contract_path, closed_after_cp)
    assert closed_after_cp.integration_status == "checkpointed"

    guidance = lifecycle_guidance(closed_after_cp)
    assert guidance["phase"] == "integration-pending"
    assert guidance.get("nextTool") == "worktree_integrate"
    assert carryover_done(closed_after_cp) == (False, "")

    _publish_branch_to_super(closed_after_cp, code=c5, mem=m5)
    assert carryover_done(closed_after_cp)[0] is True
    _write_landed_leaf(closed_after_cp, leaf_id="L5", code_pair=(c3, c5), mem_pair=(m4, m5))
    _set_leaves(
        closed_after_cp,
        [(f"L{i}", "Completed") for i in range(1, 6)],
    )
    final_res = record_landing_result(
        WorktreeArgs(
            contract_path=closed_after_cp.contract_path,
            approved=True,
            landed_code_commit=c5,
            landed_memory_content_commit=m5,
            checkpoint=False,
        )
    )
    assert final_res.returncode == 0 and final_res.payload["state"] == "recorded", final_res.payload
    stored_final = load_contract(closed_after_cp.contract_path)
    assert stored_final.integration_status == "completed"
    assert stored_final.stale_entries == ()
    assert post_landing_debt_for_retirement(stored_final) == (None, None)

    bad_sync = replace(stored_final, sync_log=({"codeBaseTo": "f" * 40, "memoryBaseTo": m5},))
    with pytest.raises(RuntimeError, match="f" * 40):
        master_document_base(bad_sync, code_commit=c5, memory_commit=m5)


def _record_initial_checkpoint_l1(
    tmp_path: Path,
    leaves: list[tuple[str, Literal["Completed", "planning", "inProgress", "abandoned"]]],
) -> tuple[WorktreeContract, str, str, str]:
    contract = _fixture(tmp_path, leaf_status="planning")
    code_repo = contract.code_repo_path
    mem_repo = contract.memory_repo_path
    assert mem_repo is not None
    _git(mem_repo, "config", "user.email", "t@example.invalid")
    _git(mem_repo, "config", "user.name", "T")
    c0, m0 = contract.code_base_commit, contract.memory_base_commit
    _set_leaves(contract, leaves)
    c1 = _commit_code_files(
        code_repo,
        "ar/master",
        {"src/keep.py": "def keep() -> int:\n    return 1\n", "src/stale.py": "VAL = 1\n"},
        "L1 initial code",
    )
    _git(mem_repo, "switch", "ar/master")
    m1_files = {
        **_anchor_files(
            code_repo,
            code_commit=c1,
            keep_path="src/keep.py",
            stale_path="src/stale.py",
            stale_commit=c1,
        ),
        **_closed_history(
            "L1",
            [
                {
                    "subject": "INV-AAAAAA",
                    "disposition": "changed",
                    "revision": 1,
                    "effect": "introduce",
                    "covers": [
                        {
                            "id": "RLZ-000001",
                            "before": "absent",
                            "after": _row_anchor(code_repo, "src/keep.py", c1),
                        }
                    ],
                    "reason": "Created.",
                },
                {
                    "subject": "INV-BBBBBB",
                    "disposition": "changed",
                    "revision": 1,
                    "effect": "introduce",
                    "covers": [
                        {
                            "id": "RLZ-000002",
                            "before": "absent",
                            "after": _row_anchor(code_repo, "src/stale.py", c1),
                        }
                    ],
                    "reason": "Created.",
                },
            ],
        ),
    }
    m1 = commit(mem_repo, m1_files, trailer=c1)
    _publish_branch_to_super(contract, code=c1, mem=m1)
    _write_landed_leaf(contract, leaf_id="L1", code_pair=(c0, c1), mem_pair=(m0, m1))
    cp1 = record_landing_result(
        WorktreeArgs(
            contract_path=contract.contract_path,
            approved=True,
            landed_code_commit=c1,
            landed_memory_content_commit=m1,
            checkpoint=True,
        )
    )
    assert cp1.returncode == 0 and cp1.payload["state"] == "checkpointed", cp1.payload
    return load_contract(contract.contract_path), c0, c1, m1


def test_repeat_checkpoint_judges_new_tree_clears_debt_and_promotes_final(tmp_path: Path) -> None:
    """End-to-end real-Git repeat checkpoint (A1, A2, A4): C1->sync->C2(stale)->C3(clean)->one-leg->final."""

    contract, _c0, c1, m1 = _record_initial_checkpoint_l1(
        tmp_path,
        [("L1", "Completed"), ("L2", "planning"), ("L3", "planning"), ("L4", "planning")],
    )
    stored1 = _synced(tmp_path, contract)
    assert stored1.integration_status == "checkpointed"
    assert stored1.integrated_code_commit == c1

    stored2, c2, m2 = _record_and_verify_checkpoint2_stale_debt(stored1, c1=c1, m1=m1)
    _verify_clean_checkpoint3_one_leg_and_final_promotion(stored2, c1=c1, c2=c2, m2=m2)


def test_oid_canonicalization_and_refusal_matrix(tmp_path: Path) -> None:
    """A3a: short/uppercase hex canonicalizes to 40-hex; mutable/ambiguous/non-commit refs refuse."""

    contract = _fixture(tmp_path)
    code_repo = contract.code_repo_path
    mem_repo = contract.memory_repo_path
    assert mem_repo is not None
    landed = _commit_on(code_repo, "super", "oid.txt")
    contract = _synced(tmp_path, contract)
    landed_mem = _git(mem_repo, "rev-parse", "super")

    # Reject mutable refs, tags, revision expressions, options, and short <7 inputs on both legs.
    for bad in ("main", "HEAD", "HEAD~1", "v1.0", "-n", "refs/heads/super", "deadbe"):
        res_code = record_landing_result(
            WorktreeArgs(
                contract_path=contract.contract_path,
                dry_run=True,
                landed_code_commit=bad,
                landed_memory_content_commit=landed_mem,
            )
        )
        assert res_code.returncode == 2 and res_code.payload["code"] == "invalid-commit-oid", bad
        res_mem = record_landing_result(
            WorktreeArgs(
                contract_path=contract.contract_path,
                dry_run=True,
                landed_code_commit=landed,
                landed_memory_content_commit=bad,
            )
        )
        assert res_mem.returncode == 2 and res_mem.payload["code"] == "invalid-commit-oid", bad

    # Reject hex-named branch and hex-named tag collisions.
    _git(code_repo, "branch", "deadbeef1234", landed)
    _git(code_repo, "tag", "cafe12345678", landed)
    for hex_ref in ("deadbeef1234", "cafe12345678"):
        res = record_landing_result(
            WorktreeArgs(
                contract_path=contract.contract_path,
                dry_run=True,
                landed_code_commit=hex_ref,
                landed_memory_content_commit=landed_mem,
            )
        )
        assert res.returncode == 2 and res.payload["code"] == "invalid-commit-oid", hex_ref
        assert "ambiguous with Git ref" in str(res.payload["error"])

    # Reject non-commit objects: real tree OID, blob OID, and annotated tag OID.
    tree_oid = _git(code_repo, "rev-parse", f"{landed}^{{tree}}")
    blob_oid = _git(code_repo, "rev-parse", f"{landed}:oid.txt")
    _git(code_repo, "tag", "-a", "annot-v1", "-m", "annotated tag", landed)
    annot_tag_oid = _git(code_repo, "rev-parse", "refs/tags/annot-v1")
    for non_commit in (tree_oid, blob_oid, annot_tag_oid):
        res = record_landing_result(
            WorktreeArgs(
                contract_path=contract.contract_path,
                dry_run=True,
                landed_code_commit=non_commit,
                landed_memory_content_commit=landed_mem,
            )
        )
        assert res.returncode == 2 and res.payload["code"] == "invalid-commit-oid", non_commit
        assert "not a commit" in str(res.payload["error"])

    # Reject ambiguous short prefix.
    real_run_git = subprocess.CompletedProcess(
        ["git"], 0, stdout=f"{landed}\n{'1' * 40}\n", stderr=""
    )
    with patch(
        "agents_remember.worktrees.integration.standalone_pr_landing.run_git",
        side_effect=[subprocess.CompletedProcess(["git"], 0, stdout="", stderr=""), real_run_git],
    ):
        ambig = canonicalize_commit_oid(code_repo, landed[:8], field_name="landed_code_commit")
    assert isinstance(ambig, str) and "ambiguous commit OID prefix" in ambig

    # Short 8-char and uppercase hex canonicalize to full lowercase 40-hex everywhere.
    dry = record_landing_result(
        WorktreeArgs(
            contract_path=contract.contract_path,
            dry_run=True,
            landed_code_commit=landed[:8].upper(),
            landed_memory_content_commit=landed_mem[:10].upper(),
        )
    )
    assert dry.returncode == 0 and dry.payload["landedCodeCommit"] == landed, dry.payload

    applied = record_landing_result(
        WorktreeArgs(
            contract_path=contract.contract_path,
            approved=True,
            landed_code_commit=landed[:8].upper(),
            landed_memory_content_commit=landed_mem[:10].upper(),
        )
    )
    assert applied.returncode == 0 and applied.payload["state"] == "recorded", applied.payload
    assert applied.payload["landedCodeCommit"] == landed
    stored = load_contract(contract.contract_path)
    assert stored.integrated_code_commit == landed
    assert stored.integrated_memory_content_commit == landed_mem

    # Abandoned-first refusal order preserved (INV-BZXP67) even with mutable ref input.
    abandoned = amend_contract(stored, ContractCells(cleanup="abandoned"))
    write_contract(contract.contract_path, abandoned)
    ab_res = record_landing_result(
        WorktreeArgs(
            contract_path=contract.contract_path,
            dry_run=True,
            landed_code_commit="main",
            landed_memory_content_commit="HEAD",
        )
    )
    assert ab_res.returncode == 2 and ab_res.payload["code"] == CONTRACT_ABANDONED_CODE


def test_checkpoint_monotonicity_and_partial_landing_tip_containment(tmp_path: Path) -> None:
    """A3b & A3c: rewind/divergence refused without sidecar wipe; unlanded future tips never acknowledged."""

    contract = _fixture(tmp_path, leaf_status="planning")
    code_repo = contract.code_repo_path
    mem_repo = contract.memory_repo_path
    assert mem_repo is not None
    _git(mem_repo, "config", "user.email", "t@example.invalid")
    _git(mem_repo, "config", "user.name", "T")
    c0, m0 = contract.code_base_commit, contract.memory_base_commit
    _set_leaves(contract, [("L1", "Completed"), ("L2", "Completed"), ("L3", "planning")])

    c1 = _commit_code_files(code_repo, "ar/master", {"a.txt": "1\n"}, "C1")
    _git(mem_repo, "switch", "ar/master")
    m1 = commit(mem_repo, {}, trailer=c1)
    _write_landed_leaf(contract, leaf_id="L1", code_pair=(c0, c1), mem_pair=(m0, m1))

    c2 = _commit_code_files(code_repo, "ar/master", {"b.txt": "2\n"}, "C2")
    _git(mem_repo, "switch", "ar/master")
    m2 = commit(mem_repo, {}, trailer=c2)
    _write_landed_leaf(contract, leaf_id="L2", code_pair=(c1, c2), mem_pair=(m1, m2))
    _publish_branch_to_super(contract, code=c2, mem=m2)

    # Advance live work branch ar/master to unlanded future commit C_future / M_future BEFORE recording C2/M2!
    c_future = _commit_code_files(code_repo, "ar/master", {"future.txt": "3\n"}, "C_future")
    _git(mem_repo, "switch", "ar/master")
    m_future = commit(mem_repo, {}, trailer=c_future)

    ack = record_landing_result(
        WorktreeArgs(
            contract_path=contract.contract_path,
            approved=True,
            landed_code_commit=c2,
            landed_memory_content_commit=m2,
            checkpoint=True,
        )
    )
    assert ack.returncode == 0 and ack.payload["state"] == "checkpointed", ack.payload
    pl_path = partial_landings_path(contract)
    pl_bytes_before = pl_path.read_bytes()
    pl_data = json.loads(pl_bytes_before.decode("utf-8"))
    # A3c write: codeTip/memoryTip stamped as C2/M2, NEVER unlanded C_future/M_future!
    assert pl_data["acknowledgements"][-1]["codeTip"] == c2
    assert pl_data["acknowledgements"][-1]["memoryTip"] == m2
    assert not is_partial_landing_acknowledged(contract, code_tip=c_future, memory_tip=m_future)

    # A3b rewind on code (C2 -> C1) and memory (M2 -> M1) refused; partial-landings.json untouched!
    for rewound_c, rewound_m in ((c1, m2), (c2, m1)):
        rew = record_landing_result(
            WorktreeArgs(
                contract_path=contract.contract_path,
                approved=True,
                landed_code_commit=rewound_c,
                landed_memory_content_commit=rewound_m,
                checkpoint=True,
            )
        )
        assert rew.returncode == 2 and rew.payload["code"] == "checkpoint-not-monotonic", (
            rew.payload
        )
        assert pl_path.read_bytes() == pl_bytes_before

    # A3b divergent commit on main (not descending from C2) refused.
    c_div = _commit_code_files(code_repo, "main", {"div.txt": "div\n"}, "divergent")
    div_res = record_landing_result(
        WorktreeArgs(
            contract_path=contract.contract_path,
            approved=True,
            landed_code_commit=c_div,
            landed_memory_content_commit=m2,
            checkpoint=True,
        )
    )
    assert div_res.returncode == 2 and div_res.payload["code"] == "checkpoint-not-monotonic"
    assert pl_path.read_bytes() == pl_bytes_before

    # A3c read tamper: poison partial-landings.json with unlanded C_future/M_future tip under C2/M2!
    record_partial_landing(
        contract, code_commit=c2, memory_commit=m2, code_tip=c_future, memory_tip=m_future
    )
    assert not is_partial_landing_acknowledged(
        load_contract(contract.contract_path), code_tip=c_future, memory_tip=m_future
    )
    # Publish C_future/M_future upstream so unrecorded_landing_refusal checks acknowledgement -> MUST refuse!
    _publish_branch_to_super(contract, code=c_future, mem=m_future)
    refused = unrecorded_landing_refusal(
        load_contract(contract.contract_path), operation="worktree_start"
    )
    assert refused is not None and refused.payload["code"] == UNRECORDED_LANDING_CODE


def test_a3d_a3e_open_master_refusals_and_preserved_admissions(tmp_path: Path) -> None:
    """A3d & A3e: open/contradictory masters refuse checkpoint=False; empty/all-abandoned/completed pass."""

    contract = _fixture(tmp_path, leaf_status="planning")
    code_repo = contract.code_repo_path
    mem_repo = contract.memory_repo_path
    assert mem_repo is not None
    landed = _commit_on(code_repo, "super", "a3d.txt")
    contract = _synced(tmp_path, contract)
    landed_mem = _git(mem_repo, "rev-parse", "super")

    # 1) A3d from not-started with open planning leaf -> refused master-not-completed.
    r_open = record_landing_result(
        WorktreeArgs(
            contract_path=contract.contract_path,
            dry_run=True,
            landed_code_commit=landed,
            landed_memory_content_commit=landed_mem,
            checkpoint=False,
        )
    )
    assert r_open.returncode == 2 and r_open.payload["code"] == "master-not-completed"

    # 2) A3d contradictory Completed master with open inProgress leaf -> refused master-not-completed.
    _set_leaves(contract, [("L1", "inProgress")], master_status="Completed")
    assert not is_master_final_completed(contract)
    r_contra = record_landing_result(
        WorktreeArgs(
            contract_path=contract.contract_path,
            dry_run=True,
            landed_code_commit=landed,
            landed_memory_content_commit=landed_mem,
            checkpoint=False,
        )
    )
    assert r_contra.returncode == 2 and r_contra.payload["code"] == "master-not-completed"

    # 3) A3e from checkpointed with open leaf + non-empty commit -> refused master-not-completed (NEVER already-recorded!).
    cp_contract = amend_contract(
        replace(
            contract,
            integrated_code_commit=contract.code_base_commit,
            integrated_memory_content_commit=contract.memory_base_commit,
        ),
        ContractCells(integration_status="checkpointed"),
    )
    write_contract(contract.contract_path, cp_contract)
    r_a3e = record_landing_result(
        WorktreeArgs(
            contract_path=contract.contract_path,
            approved=True,
            landed_code_commit=landed,
            landed_memory_content_commit=landed_mem,
            checkpoint=False,
        )
    )
    assert r_a3e.returncode == 2 and r_a3e.payload["code"] == "master-not-completed"
    assert load_contract(contract.contract_path).integration_status == "checkpointed"

    # Empty-commit read-only query on checkpointed remains idempotent already-recorded.
    r_query = record_landing_result(
        WorktreeArgs(
            contract_path=contract.contract_path,
            approved=True,
            landed_code_commit="",
            landed_memory_content_commit="",
            checkpoint=False,
        )
    )
    assert r_query.returncode == 0 and r_query.payload["state"] == "already-recorded"

    # Restore not-started and prove preserved valid admissions: empty, all-abandoned, standalone PR-landed.
    write_contract(contract.contract_path, contract)
    _set_leaves(contract, [], master_status="inProgress")
    assert can_record_final_master(contract) is True
    assert (
        evaluate_record_landing_transition(
            contract,
            checkpoint=False,
            code_resolved=(landed, True),
            memory_resolved=(landed_mem, True),
        )
        is CheckpointTransitionAction.PROCEED
    )
    empty_res = record_landing_result(
        WorktreeArgs(
            contract_path=contract.contract_path,
            dry_run=True,
            landed_code_commit=landed,
            landed_memory_content_commit=landed_mem,
            checkpoint=False,
        )
    )
    # A3d admits empty masters (does not refuse with master-not-completed; converted downstream
    # closeout queue owns empty-atomic-master document-staleness checks independently).
    assert empty_res.payload.get("code") != "master-not-completed", empty_res.payload

    admitted_cases: tuple[
        tuple[
            str,
            list[tuple[str, Literal["Completed", "planning", "inProgress", "abandoned"]]],
            Literal["inProgress", "Completed", "abandoned"],
        ],
        ...,
    ] = (
        ("all-abandoned", [("L1", "abandoned")], "inProgress"),
        ("standalone-pr", [("L1", "Completed")], "inProgress"),
    )
    for label, rows, m_status in admitted_cases:
        _set_leaves(contract, rows, master_status=m_status)
        admitted = record_landing_result(
            WorktreeArgs(
                contract_path=contract.contract_path,
                dry_run=True,
                landed_code_commit=landed,
                landed_memory_content_commit=landed_mem,
                checkpoint=False,
            )
        )
        assert admitted.returncode == 0 and admitted.payload["state"] == "would-record", (
            label,
            admitted.payload,
        )


def _seed_reopen_sidecars(
    series: WorktreeContract,
    *,
    debt_raw: dict[str, object],
    code_base: str,
    memory_base: str,
) -> tuple[dict[Path, bytes], Path, Path, Path, Path, Path]:
    partial_raw = {
        "schema": PARTIAL_LANDINGS_SCHEMA,
        "acknowledgements": [
            {
                "codeCommit": code_base,
                "memoryContentCommit": memory_base,
                "codeTip": code_base,
                "memoryTip": memory_base,
            }
        ],
    }
    sync_debt_raw = {"schema": SYNC_STALE_ENTRIES_SCHEMA, "entries": []}
    debt_canon = canonical_sidecar_path(series.contract_path, POST_LANDING_DEBT_FILENAME)
    debt_legacy = legacy_sidecar_path(series.contract_path, POST_LANDING_DEBT_FILENAME)
    partial_canon = canonical_sidecar_path(series.contract_path, PARTIAL_LANDINGS_FILENAME)
    partial_legacy = legacy_sidecar_path(series.contract_path, PARTIAL_LANDINGS_FILENAME)
    sync_canon = canonical_sidecar_path(series.contract_path, SYNC_STALE_ENTRIES_FILENAME)
    debt_canon.parent.mkdir(parents=True, exist_ok=True)
    debt_canon.write_text(json.dumps(debt_raw, indent=2) + "\n", encoding="utf-8")
    debt_legacy.write_text(json.dumps(debt_raw, indent=2) + "\n", encoding="utf-8")
    partial_canon.write_text(json.dumps(partial_raw, indent=2) + "\n", encoding="utf-8")
    partial_legacy.write_text(json.dumps(partial_raw, indent=2) + "\n", encoding="utf-8")
    sync_canon.write_text(json.dumps(sync_debt_raw, indent=2) + "\n", encoding="utf-8")
    orig_bytes = {
        p: p.read_bytes()
        for p in (debt_canon, debt_legacy, partial_canon, partial_legacy, sync_canon)
    }
    return orig_bytes, debt_canon, debt_legacy, partial_canon, partial_legacy, sync_canon


def test_a4_debt_clearing_sidecar_identity_and_reopen_archival_rollback(tmp_path: Path) -> None:
    """A4: _sidecar_matches_contract_landing, local integrate clear, and task_reopen sidecar archival+rollback."""

    world = World(tmp_path / "world")
    series = world.series("master-a")
    debt_raw: dict[str, object] = {
        "schema": POST_LANDING_DEBT_SCHEMA,
        "codeCommit": world.base,
        "memoryContentCommit": world.memory_base,
        "staleEntries": ["src/a.py#RLZ-1"],
        "staleEntryCount": 1,
    }
    unlanded = amend_contract(
        replace(series, integrated_code_commit="", integrated_memory_content_commit=""),
        ContractCells(integration_status="not-started", stale_entries=("src/a.py#RLZ-1",)),
    )
    assert not _sidecar_matches_contract_landing(unlanded, debt_raw)
    debt_canon = canonical_sidecar_path(series.contract_path, POST_LANDING_DEBT_FILENAME)
    debt_legacy = legacy_sidecar_path(series.contract_path, POST_LANDING_DEBT_FILENAME)
    debt_canon.parent.mkdir(parents=True, exist_ok=True)
    debt_canon.write_text(json.dumps(debt_raw), encoding="utf-8")
    debt_legacy.write_text(json.dumps(debt_raw), encoding="utf-8")
    assert post_landing_debt_for_retirement(unlanded) == (None, None)

    int_res = _integrated_result(
        series,
        WorktreeArgs(contract_path=series.contract_path, strategy="ff-only", approved=True),
        IntegratedCommits(code=world.base, memory_content=world.memory_base),
        handover_warning=None,
    )
    assert int_res.returncode == 0 and int_res.payload["state"] == "integrated"
    assert not debt_canon.exists() and not debt_legacy.exists()

    _git(world.code, "branch", "-D", "ar/master-a")
    _git(world.memory, "branch", "-D", "ar/master-a")
    completed = amend_contract(
        load_contract(series.contract_path),
        ContractCells(cleanup="completed", stale_entries=("src/old.py#RLZ-9",)),
    )
    write_contract(series.contract_path, completed)
    terminalize_test_enclosure(
        publish_test_enclosure(
            completed, contract_publication_text(completed.contract_path, completed)
        ),
        cleanup=True,
    )
    orig_bytes, debt_canon, debt_legacy, partial_canon, partial_legacy, sync_canon = (
        _seed_reopen_sidecars(
            series, debt_raw=debt_raw, code_base=world.base, memory_base=world.memory_base
        )
    )

    dry_reopen = reopen_series(completed, dry_run=True)
    assert dry_reopen.returncode == 0 and dry_reopen.payload["state"] == "would-reopen", (
        dry_reopen.payload
    )
    for p, expected in orig_bytes.items():
        assert p.read_bytes() == expected

    with patch.object(reopen_series_mod, "write_task_docs", side_effect=OSError("disk full")):
        failed = reopen_series(completed, dry_run=False)
    assert failed.returncode == 2 and failed.payload["state"] == "blocked"
    for p, expected in orig_bytes.items():
        assert p.exists() and p.read_bytes() == expected
    reopen_archive_root = series.task_root / "notes" / "reopen-sidecars"
    assert not any(reopen_archive_root.rglob("*.json")) if reopen_archive_root.exists() else True

    reopened_res = reopen_series(completed, dry_run=False)
    assert reopened_res.returncode == 0 and reopened_res.payload["state"] == "reopened", (
        reopened_res.payload
    )
    reopened_contract = load_contract(series.contract_path)
    assert reopened_contract.stale_entries == ()
    assert not debt_canon.exists() and not debt_legacy.exists()
    assert not partial_canon.exists() and not partial_legacy.exists()
    assert sync_canon.exists() and sync_canon.read_bytes() == orig_bytes[sync_canon]
    archived_files = sorted(p.name for p in reopen_archive_root.rglob("*.json"))
    for name in (
        "canonical-post-landing-debt.json",
        "legacy-post-landing-debt.json",
        "canonical-partial-landings.json",
        "legacy-partial-landings.json",
    ):
        assert name in archived_files
    assert post_landing_debt_for_retirement(reopened_contract) == (None, None)


def test_a5_abandon_guard_unconditional_on_landed_series_and_leaf(tmp_path: Path) -> None:
    """A5: worktree_abandon refuses unconditionally (force=False|True, any status) before any mutation."""

    # 1) Series master: (Completed + completed), (Completed + checkpointed), (inProgress + checkpointed).
    for idx, (doc_status, int_status) in enumerate(
        (
            ("Completed", "completed"),
            ("Completed", "checkpointed"),
            ("inProgress", "checkpointed"),
        )
    ):
        case_dir = tmp_path / f"series_{idx}"
        case_dir.mkdir()
        contract = _series_fixture(case_dir)
        _set_master(contract, status=doc_status, row_status="Completed")
        landed = amend_contract(
            contract,
            ContractCells(integration_status=int_status),  # type: ignore[arg-type]
        )
        write_contract(contract.contract_path, landed)
        task_json = contract.task_root / "task.json"
        contract_before = contract.contract_path.read_bytes()
        doc_before = task_json.read_bytes()
        code_refs_before = _git(contract.code_repo_path, "show-ref")
        assert contract.memory_repo_path is not None
        mem_refs_before = _git(contract.memory_repo_path, "show-ref")

        for force in (False, True):
            res = abandon_result(
                WorktreeArgs(
                    contract_path=contract.contract_path,
                    approved=True,
                    force=force,
                    dry_run=False,
                )
            )
            assert res.returncode == 2, (doc_status, int_status, force, res.payload)
            assert res.payload["code"] == "abandon-landed-master"
            assert "worktree_cleanup" in str(res.payload["error"])
            assert contract.contract_path.read_bytes() == contract_before
            assert task_json.read_bytes() == doc_before
            assert _git(contract.code_repo_path, "show-ref") == code_refs_before
            assert _git(contract.memory_repo_path, "show-ref") == mem_refs_before

    # 2) Leaf contract with integration_status == "completed".
    leaf_dir = tmp_path / "leaf_case"
    leaf_dir.mkdir()
    series = _series_fixture(leaf_dir)
    assert series.memory_repo_path is not None
    _git(series.code_repo_path, "branch", "ar/leaf-done")
    _git(series.memory_repo_path, "branch", "ar/leaf-done")
    leaf = _write_landed_leaf(
        series,
        leaf_id="leaf-done",
        code_pair=(series.code_base_commit, series.code_base_commit),
        mem_pair=(series.memory_base_commit, series.memory_base_commit),
    )
    leaf = amend_contract(leaf, ContractCells(cleanup="pending"))
    write_contract(leaf.contract_path, leaf)
    leaf_before = leaf.contract_path.read_bytes()
    code_refs_before = _git(series.code_repo_path, "show-ref")
    mem_refs_before = _git(series.memory_repo_path, "show-ref")

    for force in (False, True):
        res = abandon_result(
            WorktreeArgs(
                contract_path=leaf.contract_path,
                approved=True,
                force=force,
                dry_run=False,
            )
        )
        assert res.returncode == 2, (force, res.payload)
        assert res.payload["code"] == "abandon-landed-leaf"
        assert "worktree_cleanup" in str(res.payload["error"])
        assert leaf.contract_path.read_bytes() == leaf_before
        assert _git(series.code_repo_path, "show-ref") == code_refs_before
        assert _git(series.memory_repo_path, "show-ref") == mem_refs_before


def test_blocked_contract_retaining_checkpoint_judges_incoming_not_stale_closeout(
    tmp_path: Path,
) -> None:
    """A blocked series retaining prior checkpoint commits judges incoming code on stale closeout."""

    stored, c0, c1, m1 = _record_initial_checkpoint_l1(
        tmp_path, [("L1", "Completed"), ("L2", "planning")]
    )
    code_repo = stored.code_repo_path

    # Persist blocked status while retaining integrated_*=(C1, M1) and stale closeout=(C1, M1).
    blocked = amend_contract(
        replace(stored, code_commit=c1, memory_content_commit=m1),
        ContractCells(closeout_status="completed", integration_status="blocked"),
    )
    write_contract(blocked.contract_path, blocked)

    # Advance code to C2 editing src/keep.py while memory stays unchanged at M1, then finalize.
    _set_leaves(blocked, [("L1", "Completed"), ("L2", "Completed")], master_status="Completed")
    c2 = _commit_code_files(
        code_repo, "ar/master", {"src/keep.py": "def keep() -> int:\n    return 2\n"}, "L2 code"
    )
    _publish_branch_to_super(blocked, code=c2, mem=m1)
    _write_landed_leaf(blocked, leaf_id="L2", code_pair=(c1, c2), mem_pair=(m1, m1))

    # Stale equal closeout (C1 == integrated C1) and older closeout (C0 < C1) both judge incoming C2.
    assert _judged_master_code(blocked, c2, memory_commit=m1, checkpoint=False) == c2
    older_blocked = replace(blocked, code_commit=c0)
    assert _judged_master_code(older_blocked, c2, memory_commit=m1, checkpoint=False) == c2

    # End-to-end final record_landing judges C2 (detecting stale RLZ-000001), never stale C1.
    final_dry = record_landing_result(
        WorktreeArgs(
            contract_path=blocked.contract_path,
            dry_run=True,
            landed_code_commit=c2,
            landed_memory_content_commit=m1,
            checkpoint=False,
        )
    )
    assert final_dry.returncode == 0 and final_dry.payload["state"] == "would-record", (
        final_dry.payload
    )
    assert _stale_entries_dict(final_dry.payload)["record"] == ["src/keep.py#RLZ-000001"]

    # A fresh closeout strictly past C1 at C2 with matching memory is still eligible when landed is C3.
    c3 = _commit_code_files(
        code_repo, "ar/master", {"src/keep.py": "def keep() -> int:\n    return 3\n"}, "L3 code"
    )
    fresh_blocked = replace(blocked, code_commit=c2, memory_content_commit=m1)
    assert _judged_master_code(fresh_blocked, c3, memory_commit=m1, checkpoint=False) == c2
