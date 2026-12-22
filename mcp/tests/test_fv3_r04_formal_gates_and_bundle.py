"""End-to-end tests for phase-aware formal gates, proofRequiredTargets, FormalException, memo, and bundle."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import apsw
import pytest
from agents_remember.application.curation_pipeline import config as curation_config
from agents_remember.application.curation_pipeline.stage0.prep import verify_registry_kinds
from agents_remember.application.knowledge_curation_bundle.view import (
    BundleRequest,
    build_for_request,
)
from agents_remember.application.knowledge_gate import (
    evaluate_leaf_gate,
    evaluate_pre_review_leaf_gate,
    memo,
)
from agents_remember.application.knowledge_gate.direct import direct_verdict
from agents_remember.application.knowledge_gate.formal import (
    FORMAL_CLAIM_FAILED,
    FORMAL_CLAIM_STALE,
    FORMAL_EXCEPTION_STALE,
    FORMAL_EXCEPTION_UNAUTHORIZED,
    FORMAL_PROOF_TARGET_MISSING,
    FORMAL_REPLAY_MISMATCH,
    FORMAL_REPLAY_MISSING,
    PENDING_REVIEWER_REPLAY,
)
from agents_remember.application.knowledge_gate.landing import landing_verdict
from agents_remember.application.knowledge_impact import ImpactQuery, impact_view
from agents_remember.application.knowledge_reader.records_batch import records_view
from agents_remember.application.knowledge_reader.selection import open_selection
from agents_remember.application.knowledge_reader.truth import record_view
from agents_remember.application.knowledge_worklist.code import CodeTrees
from agents_remember.application.knowledge_worklist.leaf import CandidateTrees
from agents_remember.application.task_docs.task_doc_phrases import _MUTABLE_FIELDS
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, RepositoryScope
from agents_remember.memory_quality.verification.manifest import load_toolchain_manifest
from agents_remember.models.knowledge_files import canonical_text, record_path
from agents_remember.models.knowledge_files.formal import (
    FormalReplayAttestation,
    FormalReplayRun,
    formal_bytes_sha256,
    formal_declaration_digest,
)
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.models.verification.manifest import formal_source_closure_sha256
from agents_remember.tasks import TaskDocument, read_task_doc, write_task_doc
from agents_remember.tasks.document_field_effects import (
    TASK_DOCUMENT_FIELD_EFFECTS,
    TaskDocumentFieldEffect,
    TaskDocumentMutationClass,
    classify_task_document_mutation,
    validate_task_document_field_effects,
)
from agents_remember.tasks.document_refs import ResolvedTaskDocument
from agents_remember.tasks.render import render_markdown
from agents_remember.tasks.route_review import ReviewRound, ReviewState
from agents_remember.tasks.task_intent import task_intent_identity
from agents_remember.worktrees.knowledge_gate import close_owner_history
from agents_remember.worktrees.modules.git import worktree_candidate_tree
from agents_remember.worktrees.review_fact_source import leaf_review_fact
from agents_remember.worktrees.services import POST_LANDING_DEBT_CODES, LandingGateRequest
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract

_REPO = "demo"
_TASK = "261222_fv4"
_LEAF = "261222-FV4-L1"
_ORIGIN: dict[str, Any] = {"task": "261222-FV4", "leaf": _LEAF}
_MANIFEST = load_toolchain_manifest()
_RES_ID = _MANIFEST.resolutionId
_SRC_BEND = "knowledge/formal-sources/balance/spec.bend"
_BEND_V1 = b"def thm_balance : Nat -> Nat = lambda x. x\n"
_BEND_SHA_V1 = formal_bytes_sha256(_BEND_V1)
_CLOSURE_V1 = formal_source_closure_sha256(_SRC_BEND, [(_SRC_BEND, _BEND_SHA_V1)])
_EMIT_V1 = formal_bytes_sha256(b"emitted-bendtt-v1")
_KERNEL_V1 = formal_bytes_sha256(b"bendtt-kernel-v1")
_DECL_BAL = formal_declaration_digest("balance/thm_balance", "Nat -> Nat")
_CODE_CORE = "pkg/core.py"
_CODE_V1 = "def transfer(amount):\n    return amount\n"
_CODE_V2 = "def transfer(amount):\n    return amount + 1\n"


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        env={
            "PATH": "/usr/bin:/bin:/usr/local/bin",
            "HOME": str(root),
            "GIT_CONFIG_NOSYSTEM": "1",
        },
    )
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _init_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "fixture@example.invalid")
    _git(root, "config", "user.name", "fv4 fixture")


def _commit_files(
    root: Path,
    files: Mapping[str, str | bytes | None],
    message: str,
    *,
    code_commit: str | None = None,
) -> str:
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
    full_msg = message if code_commit is None else f"{message}\n\nCode-Commit: {code_commit}"
    _git(root, "commit", "-q", "--allow-empty", "-m", full_msg)
    return _git(root, "rev-parse", "HEAD")


def _anchor_for_code(code_repo: Path) -> dict[str, Any]:
    blob = _git(code_repo, "rev-parse", f"HEAD:{_CODE_CORE}")
    tree = _git(code_repo, "rev-parse", "HEAD^{tree}")
    locator = {"kind": "symbol", "name": "transfer"}
    resolved = CodeTrees.open(code_repo, tree, tree).resolve(_CODE_CORE, locator, blob, blob)
    assert resolved is not None
    return {"locator": locator, "blob": blob, "content": resolved.content}


def _base_memory_files(code_repo: Path) -> dict[str, str | bytes]:
    anchor = _anchor_for_code(code_repo)
    return {
        "knowledge/layout.json": canonical_text(
            {"schema": "ar-memory-layout/v2", "conversion": "v2"}
        ),
        "onboarding/overview.md": "# Overview\n\n## What This Repo Is\n\nDemo formal verification fixture.\n",
        "onboarding/overview.json": canonical_text(
            {"schema": "ar-onboarding-route/v1", "path": ".", "references": {}}
        ),
        f"onboarding/{_CODE_CORE}.md": f"# {_CODE_CORE}\n\n## Purpose\n\nCore transfer routine.\n",
        f"onboarding/{_CODE_CORE}.json": canonical_text(
            {
                "schema": "ar-onboarding-file/v1",
                "path": _CODE_CORE,
                "references": {},
                "realizes": [
                    {
                        "id": "RLZ-FV0401",
                        "invariant": "INV-FV0401",
                        "anchor": anchor,
                        "role": "primary-authority",
                        "rationale": "Implements transfer conservation.",
                    }
                ],
            }
        ),
        record_path("invariant", "INV-FV0401", "balance"): canonical_text(
            {
                "schema": "ar-invariant/v1",
                "id": "INV-FV0401",
                "revision": 1,
                "origin": _ORIGIN,
                "statement": "Transfers conserve total balance.",
                "applicability": "All transfers.",
                "conditions": [],
                "exclusions": [],
                "supersedes": [],
                "admission": {
                    "criteria": ["prevents_costly_mistake"],
                    "justification": "Prevents balance corruption.",
                },
            }
        ),
        record_path("assumption", "ASM-FV0401", "nonneg"): canonical_text(
            {
                "schema": "ar-assumption/v1",
                "id": "ASM-FV0401",
                "revision": 1,
                "origin": _ORIGIN,
                "links": [],
                "proposition": "Transfer amounts are non-negative.",
                "basis": "Checked at input boundary.",
            }
        ),
    }


@dataclass(frozen=True)
class _FormalFixtureOpts:
    pkg_rev: int = 1
    outcome: str = "passed"
    negative_control: bool = True
    exception: dict[str, Any] | None = None
    include_claim: bool = True
    claim_status: str | None = None
    resolution_id: str = _RES_ID


def _formal_package_and_claim_files(
    opts: _FormalFixtureOpts | None = None,
) -> dict[str, str | bytes]:
    cfg = _FormalFixtureOpts() if opts is None else opts
    files: dict[str, str | bytes] = {
        _SRC_BEND: _BEND_V1,
        record_path("proof_package", "PPK-FV0401", "balance"): canonical_text(
            {
                "schema": "ar-proof-package/v1",
                "id": "PPK-FV0401",
                "revision": cfg.pkg_rev,
                "origin": _ORIGIN,
                "title": "Balance Proof Package",
                "engine": "bend2",
                "toolchainResolutionId": cfg.resolution_id,
                "entrypoint": _SRC_BEND,
                "sourceFiles": [{"path": _SRC_BEND, "sha256": _BEND_SHA_V1}],
                "latestRun": {
                    "outcome": cfg.outcome,
                    "executedAt": "2026-12-22T12:00:00+00:00",
                    "resolutionId": cfg.resolution_id,
                    "sourceClosureSha256": _CLOSURE_V1,
                    "emittedBendttSha256": _EMIT_V1,
                    "kernelBinarySha256": _KERNEL_V1,
                    "negativeControlPassed": cfg.negative_control,
                    "runnerRole": "curator",
                    "checkedDeclarations": [
                        {
                            "name": "thm_balance",
                            "emittedName": "balance/thm_balance",
                            "declarationDigest": _DECL_BAL,
                        }
                    ],
                },
            }
        ),
    }
    if cfg.include_claim:
        claim_doc: dict[str, Any] = {
            "schema": "ar-formal-claim/v1",
            "id": "FCL-FV0401",
            "revision": 1,
            "origin": _ORIGIN,
            "title": "Balance conservation claim",
            "packageId": "PPK-FV0401",
            "declarationName": "thm_balance",
            "declarationDigest": _DECL_BAL,
            "covers": {
                "targetId": "INV-FV0401",
                "targetRevision": 1,
                "clauseSummary": "Proves transfer balance conservation.",
            },
            "assumptions": ["ASM-FV0401"],
            "codeScope": [_CODE_CORE],
            "dependsOnClaims": [],
        }
        if cfg.claim_status is not None:
            claim_doc["status"] = cfg.claim_status
        if cfg.exception is not None:
            claim_doc["exception"] = cfg.exception
        files[record_path("formal_claim", "FCL-FV0401", "balance")] = canonical_text(claim_doc)
    return files


def _history_file(
    leaf_id: str, *, closed: bool = False, rows: list[dict[str, Any]] | None = None
) -> str:
    return canonical_text(
        {
            "schema": "ar-history/v1",
            "leaf": leaf_id,
            "closed": closed,
            "rows": rows or [],
        }
    )


def _replay_attestation(
    *,
    correspondence: bool = True,
    confirmed: bool = True,
    overrides: dict[str, Any] | None = None,
) -> FormalReplayAttestation:
    run_data: dict[str, Any] = {
        "packageId": "PPK-FV0401",
        "packageRevision": 1,
        "sourceClosureSha256": _CLOSURE_V1,
        "emittedBendttSha256": _EMIT_V1,
        "resolutionId": _RES_ID,
        "outcome": "passed",
        "negativeControlPassed": True,
        "correspondenceReviewed": correspondence,
        **(overrides or {}),
    }
    return FormalReplayAttestation(
        confirmed=confirmed,
        runs=(FormalReplayRun.model_validate(run_data),),
    )


@dataclass
class _LeafWorld:
    root: Path
    coord: Path
    code_repo: Path
    mem_repo: Path
    code_wt: Path
    mem_wt: Path
    task_root: Path
    leaf_json: Path
    contract: WorktreeContract
    code_base: str
    mem_base: str

    def capture(self) -> CandidateTrees:
        scratch = self.root / "scratch-index"
        scratch.mkdir(exist_ok=True)
        c_tree = worktree_candidate_tree(self.code_wt, scratch / "code.idx")
        m_tree = worktree_candidate_tree(self.mem_wt, scratch / "mem.idx")
        return CandidateTrees(code=c_tree, memory=m_tree)

    def write_leaf_doc(self, doc: TaskDocument) -> None:
        write_task_doc(self.task_root, doc)

    def load_leaf_doc(self) -> TaskDocument:
        return read_task_doc(self.leaf_json)

    def write_memory_files(self, files: Mapping[str, str | bytes | None]) -> None:
        for rel, content in files.items():
            target = self.mem_wt / rel
            if content is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                if isinstance(content, bytes):
                    target.write_bytes(content)
                else:
                    target.write_text(content, encoding="utf-8")


def _make_leaf_world(
    tmp_path: Path,
    *,
    proof_required_targets: tuple[str, ...] = (),
    include_base_formal: bool = False,
) -> _LeafWorld:
    coord = tmp_path / "coord"
    code_repo = tmp_path / "code"
    mem_repo = coord / "memory-repos" / f"ar-{_REPO}"
    _init_repo(code_repo)
    _init_repo(mem_repo)

    code_base = _commit_files(code_repo, {_CODE_CORE: _CODE_V1}, "base code")
    base_mem = _base_memory_files(code_repo)
    if include_base_formal:
        base_mem.update(_formal_package_and_claim_files())
    mem_base = _commit_files(mem_repo, base_mem, "base memory", code_commit=code_base)

    wt_group = coord / "worktrees" / _REPO / "fv4-l1-ar"
    code_wt = wt_group / "code"
    mem_wt = wt_group / "memory"
    wt_group.mkdir(parents=True, exist_ok=True)
    _git(code_repo, "worktree", "add", "-q", "-b", "leaf", str(code_wt), code_base)
    _git(mem_repo, "worktree", "add", "-q", "-b", "leaf", str(mem_wt), mem_base)

    task_root = coord / "tasks" / _REPO / _TASK
    task_root.mkdir(parents=True, exist_ok=True)
    leaf_doc = TaskDocument(
        id=_LEAF,
        slug="01_leaf",
        title="Formal Leaf",
        kind="subTask",
        repo=_REPO,
        createdAt="2026-12-22T00:00:00Z",
        objective="Verify formal proof gating.",
        requirements=["Enforce formal proof obligations."],
        proofRequiredTargets=proof_required_targets,
    )
    leaf_json, _ = write_task_doc(task_root, leaf_doc)

    contract_path = task_root / "enclosures" / "fv4-l1" / "series-contract.md"
    contract_path.parent.mkdir(parents=True, exist_ok=True)
    contract_path.write_text(
        "---\nschema: ar-series-contract/v1\nschemaVersion: 1.0\nkind: leaf\n"
        f"task_id: {_TASK}\ntask_name: {_TASK}\nrepo_name: {_REPO}\n"
        "workflow_kind: light-task\nmemory_mode: external\n\ncoordination:\n"
        f"  root: {coord}\n  task_root: {task_root}\n"
        f"  task_artifact: {task_root / 'task.md'}\n  worktree_group: {wt_group}\n"
        f"  leaf_id: {_LEAF}\n  parent_task_name: {_TASK}\n\ncode:\n"
        f"  repo_path: {code_repo}\n  source_branch: main\n  work_branch: leaf\n"
        f"  base_commit: {code_base}\n  worktree: {code_wt}\n\nmemory:\n"
        f"  mode: external\n  repo_path: {mem_repo}\n  source_branch: main\n"
        f"  work_branch: leaf\n  base_commit: {mem_base}\n"
        f"  worktree: {mem_wt}\n  ledger: {mem_wt / 'memory.md'}\n---\n",
        encoding="utf-8",
    )
    loaded = load_contract(contract_path)
    return _LeafWorld(
        root=tmp_path,
        coord=coord,
        code_repo=code_repo,
        mem_repo=mem_repo,
        code_wt=code_wt,
        mem_wt=mem_wt,
        task_root=task_root,
        leaf_json=leaf_json,
        contract=loaded,
        code_base=code_base,
        mem_base=mem_base,
    )


@pytest.fixture(autouse=True)
def _clear_gate_memo() -> None:
    memo.GATE_MEMO.clear()


def test_proof_required_targets_schema_normative_intent_and_set_field(tmp_path: Path) -> None:
    validate_task_document_field_effects()
    assert TASK_DOCUMENT_FIELD_EFFECTS[TaskDocument]["proofRequiredTargets"] == frozenset(
        {TaskDocumentFieldEffect.NORMATIVE_INTENT}
    )
    assert "proofRequiredTargets" in _MUTABLE_FIELDS

    base_doc = TaskDocument(
        id=_LEAF,
        slug="01_leaf",
        title="Formal Leaf",
        kind="subTask",
        repo=_REPO,
        createdAt="2026-12-22T00:00:00Z",
        objective="Check intent.",
        requirements=["Check proof targets."],
    )
    # Empty proofRequiredTargets is omitted from JSON and Markdown so legacy docs stay byte-identical.
    dumped = json.loads(base_doc.model_dump_json(by_alias=True, exclude_none=True))
    assert "proofRequiredTargets" not in dumped
    assert "Proof-required targets" not in render_markdown(base_doc)

    with_targets = base_doc.model_copy(
        update={"proofRequiredTargets": ("INV-FV0401", "FAM-FV0401")}
    )
    dumped_with = json.loads(with_targets.model_dump_json(by_alias=True, exclude_none=True))
    assert dumped_with["proofRequiredTargets"] == ["INV-FV0401", "FAM-FV0401"]
    assert "**Proof-required targets:** `INV-FV0401`, `FAM-FV0401`" in render_markdown(with_targets)

    # Classified as NORMATIVE_INTENT: mutating proofRequiredTargets invalidates task_intent digest.
    mutation = classify_task_document_mutation(base_doc, with_targets)
    assert TaskDocumentMutationClass.INTENT in mutation.classes
    assert mutation.invalidates_projection is True

    ref = TaskDocumentRef(repository=_REPO, path=f"{_TASK}/01_leaf.json")
    id_empty = task_intent_identity(
        tmp_path, ResolvedTaskDocument(ref=ref, path=tmp_path / "a.json", document=base_doc)
    )
    id_set = task_intent_identity(
        tmp_path, ResolvedTaskDocument(ref=ref, path=tmp_path / "a.json", document=with_targets)
    )
    assert id_empty.digest != id_set.digest

    # Duplicate target IDs are rejected.
    with pytest.raises(ValueError, match="proofRequiredTargets"):
        TaskDocument.model_validate(
            {**dumped, "proofRequiredTargets": ["INV-FV0401", "INV-FV0401"]}
        )


def test_phase_aware_mqc_vs_closeout_and_direct_landing(tmp_path: Path) -> None:
    world = _make_leaf_world(tmp_path, proof_required_targets=("INV-FV0401",))
    world.write_memory_files(
        {
            **_formal_package_and_claim_files(),
            f"knowledge/history/{_LEAF}.json": _history_file(_LEAF),
        }
    )
    candidate = world.capture()

    # 1. Pre-review MQC gate: passes cleanly and reports non-blocking pending_reviewer_replay.
    pre = evaluate_pre_review_leaf_gate(world.contract, candidate, persist_worklist=False)
    assert pre is not None
    assert pre.ok is True
    assert pre.formal_summary is not None
    assert pre.formal_summary["status"] == "pending_reviewer_replay"
    assert pre.formal_summary["pendingReplayPackages"] == ["PPK-FV0401"]
    assert any(r.code == PENDING_REVIEWER_REPLAY for r in pre.reports)

    # 2. Strict closeout gate WITHOUT Reviewer formalReplay: BLOCKS with formal-replay-missing.
    strict_missing = evaluate_leaf_gate(world.contract, candidate, persist_worklist=False)
    assert strict_missing is not None
    assert strict_missing.ok is False
    assert any(f.code == FORMAL_REPLAY_MISSING for f in strict_missing.findings)

    # 3. Direct landing WITHOUT Reviewer formalReplay: ALSO BLOCKS with formal-replay-missing.
    mem_direct = tmp_path / "direct-mem"
    _init_repo(mem_direct)
    _commit_files(
        mem_direct, _base_memory_files(world.code_repo), "base", code_commit=world.code_base
    )
    for rel, content in {
        **_formal_package_and_claim_files(),
        f"knowledge/history/{_LEAF}.json": _history_file(_LEAF),
    }.items():
        target = mem_direct / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
    direct_tree = worktree_candidate_tree(mem_direct, tmp_path / "direct.idx")
    direct_contract = replace(world.contract, memory_repo_path=mem_direct)
    dv_missing = direct_verdict(
        direct_contract,
        code_commit=world.code_base,
        memory_tree=direct_tree,
        leaf_id=_LEAF,
    )
    assert dv_missing.refusal is not None
    assert FORMAL_REPLAY_MISSING in dv_missing.refusal

    # 4. Mismatched Reviewer formalReplay (correspondenceReviewed=False): BLOCKS with formal-replay-mismatch.
    doc = world.load_leaf_doc()
    bad_round = ReviewRound(
        round=1,
        kind="memory",
        findingsRemain=False,
        verdictRef="reports/r1.md",
        memoryTree=candidate.memory,
        verdict="pass",
        formalReplay=_replay_attestation(correspondence=False),
    )
    world.write_leaf_doc(
        doc.model_copy(
            update={"memoryReviewState": ReviewState(round=1, recordedRounds=[bad_round])}
        )
    )
    strict_mismatch = evaluate_leaf_gate(world.contract, candidate, persist_worklist=False)
    assert strict_mismatch is not None
    assert strict_mismatch.ok is False
    assert any(f.code == FORMAL_REPLAY_MISMATCH for f in strict_mismatch.findings)

    # 5. Valid confirmed Reviewer formalReplay matching exact candidate: PASSES closeout & direct!
    good_round = ReviewRound(
        round=1,
        kind="memory",
        findingsRemain=False,
        verdictRef="reports/r1.md",
        memoryTree=candidate.memory,
        verdict="pass",
        formalReplay=_replay_attestation(),
    )
    world.write_leaf_doc(
        doc.model_copy(
            update={"memoryReviewState": ReviewState(round=1, recordedRounds=[good_round])}
        )
    )
    strict_ok = evaluate_leaf_gate(world.contract, candidate, persist_worklist=False)
    assert strict_ok is not None
    assert strict_ok.ok is True, strict_ok.refusal()
    assert strict_ok.formal_summary is not None
    assert strict_ok.formal_summary["status"] == "verified"

    # 6. Failed PPK-.latestRun blocks EVEN in pre-review MQC!
    world.write_memory_files(_formal_package_and_claim_files(_FormalFixtureOpts(outcome="failed")))
    cand_failed = world.capture()
    pre_failed = evaluate_pre_review_leaf_gate(world.contract, cand_failed, persist_worklist=False)
    assert pre_failed is not None
    assert pre_failed.ok is False
    assert any(f.code == FORMAL_CLAIM_FAILED for f in pre_failed.findings)


def test_proof_required_targets_blocks_deleted_or_omitted_claim_until_developer_decision(
    tmp_path: Path,
) -> None:
    world = _make_leaf_world(tmp_path, proof_required_targets=("INV-FV0401",))
    world.write_memory_files({f"knowledge/history/{_LEAF}.json": _history_file(_LEAF)})
    candidate = world.capture()

    # Zero FCL-* covering INV-FV0401 blocks BOTH pre-review MQC and closeout.
    for result in (
        evaluate_pre_review_leaf_gate(world.contract, candidate, persist_worklist=False),
        evaluate_leaf_gate(world.contract, candidate, persist_worklist=False),
    ):
        assert result is not None and not result.ok
        assert any(f.code == FORMAL_PROOF_TARGET_MISSING for f in result.findings)

    # Non-developer DEC-* record does NOT satisfy exemption.
    world.write_memory_files(
        {
            record_path("decision", "DEC-FV0401", "curator-waive"): canonical_text(
                {
                    "schema": "ar-decision/v1",
                    "id": "DEC-FV0401",
                    "revision": 1,
                    "status": "active",
                    "origin": _ORIGIN,
                    "context": f"Curator waives INV-FV0401 for {_LEAF} without formal proof.",
                    "alternatives": [
                        {
                            "option": "Skip formal proof for INV-FV0401",
                            "status": "chosen",
                            "reason": "Exempt INV-FV0401 in this scope.",
                        },
                        {
                            "option": "Prove INV-FV0401",
                            "status": "rejected",
                            "reason": "Deferred.",
                            "reconsider_when": "Next leaf.",
                        },
                    ],
                    "consequences": ["INV-FV0401 remains unproved."],
                    "decider": "curator",
                    "supersedes": [],
                    "links": [{"relation": "constrains", "target": "INV-FV0401"}],
                    "admission": {
                        "criteria": ["real_alternatives", "constrains_future_work"],
                        "justification": "Test non-developer decider rejection.",
                    },
                }
            )
        }
    )
    cand_curator_dec = world.capture()
    blocked_non_dev = evaluate_leaf_gate(world.contract, cand_curator_dec, persist_worklist=False)
    assert blocked_non_dev is not None and not blocked_non_dev.ok
    assert any(f.code == FORMAL_PROOF_TARGET_MISSING for f in blocked_non_dev.findings)

    # Explicit Developer DEC-* record naming exact target and candidate scope UNBLOCKS!
    world.write_memory_files(
        {
            record_path("decision", "DEC-FV0401", "curator-waive"): canonical_text(
                {
                    "schema": "ar-decision/v1",
                    "id": "DEC-FV0401",
                    "revision": 2,
                    "status": "active",
                    "origin": _ORIGIN,
                    "context": f"Developer explicitly exempts INV-FV0401 for {_LEAF} without formal proof.",
                    "alternatives": [
                        {
                            "option": f"Exempt INV-FV0401 in {_LEAF}",
                            "status": "chosen",
                            "reason": "Developer approved exemption without formal claim.",
                        },
                        {
                            "option": "Prove INV-FV0401 now",
                            "status": "rejected",
                            "reason": "Deferred to follow-up.",
                            "reconsider_when": "Next leaf.",
                        },
                    ],
                    "consequences": [f"INV-FV0401 exempted for {_LEAF}."],
                    "decider": "developer",
                    "supersedes": [],
                    "links": [{"relation": "constrains", "target": "INV-FV0401"}],
                    "admission": {
                        "criteria": ["real_alternatives", "constrains_future_work"],
                        "justification": "Developer-approved formal proof exemption.",
                    },
                }
            ),
            f"knowledge/history/{_LEAF}.json": _history_file(_LEAF),
        }
    )
    cand_dev_dec = world.capture()
    unblocked = evaluate_leaf_gate(world.contract, cand_dev_dec, persist_worklist=False)
    assert unblocked is not None
    assert not any(f.code == FORMAL_PROOF_TARGET_MISSING for f in unblocked.findings)


def test_formal_exception_non_self_authorization_master_landing_and_reader_status(
    tmp_path: Path,
) -> None:
    world = _make_leaf_world(tmp_path)
    code_blob_v1 = _git(world.code_wt, "rev-parse", f"HEAD:{_CODE_CORE}")
    exc = {
        "authorizer": "developer",
        "task": _LEAF,
        "reason": "Developer granted temporary exception for FCL-FV0401.",
        "boundTargetRevision": 1,
        "boundCodeScopeBlobs": {_CODE_CORE: code_blob_v1},
        "boundAssumptionRevisions": {"ASM-FV0401": 1},
        "recordedAt": "2026-12-22T15:00:00+00:00",
    }
    world.write_memory_files(
        {
            **_formal_package_and_claim_files(_FormalFixtureOpts(outcome="failed", exception=exc)),
            f"knowledge/history/{_LEAF}.json": _history_file(_LEAF),
        }
    )
    candidate = world.capture()

    # 1. Self-authored FormalException WITHOUT TaskDocument Developer approval BLOCKS!
    unauth = evaluate_leaf_gate(world.contract, candidate, persist_worklist=False)
    assert unauth is not None and not unauth.ok
    assert any(f.code == FORMAL_EXCEPTION_UNAUTHORIZED for f in unauth.findings)

    # 2. Recording explicit Developer approval on TaskDocument UNBLOCKS with status "exception" (NEVER "verified").
    doc = world.load_leaf_doc()
    from agents_remember.tasks.document import Decision  # noqa: PLC0415

    world.write_leaf_doc(
        doc.model_copy(
            update={
                "decisions": [
                    Decision(
                        at="2026-12-22",
                        decision="Developer approves FormalException for FCL-FV0401 (INV-FV0401).",
                        rationale="Temporary exception approved by developer while model is repaired.",
                    )
                ]
            }
        )
    )
    authorized = evaluate_leaf_gate(world.contract, candidate, persist_worklist=False)
    assert authorized is not None
    assert authorized.ok is True, authorized.refusal()
    assert authorized.formal_summary is not None
    assert authorized.formal_summary["status"] == "exception"

    # 3. Commit pair to memory & code repos to test master landing (with ZERO leaf workspace/task doc!).
    mem_exc_commit = _commit_files(
        world.mem_wt,
        {
            **_formal_package_and_claim_files(_FormalFixtureOpts(outcome="failed", exception=exc)),
            f"knowledge/history/{_LEAF}.json": _history_file(_LEAF, closed=True),
        },
        "land exception",
        code_commit=world.code_base,
    )
    landing_ok = landing_verdict(
        LandingGateRequest(
            memory_repository=world.mem_repo,
            memory_commit=mem_exc_commit,
            memory_bases=(world.mem_base,),
            code_repository=world.code_repo,
            code_commit=world.code_base,
            code_base=world.code_base,
        )
    )
    assert landing_ok.findings == ()

    # 4. knowledge_read (SqliteFormalGraphView) reads FCL-.exception directly from Git memory -> "exception", NEVER "verified"!
    config = McpRuntimeConfig(
        config_path=tmp_path / "settings.json",
        coordination_root=world.coord,
        workspace_root=tmp_path,
        transcript_root=tmp_path / "transcripts",
        repositories={
            _REPO: RepositoryScope(repo_id=_REPO, path=world.code_repo, memory_root=world.mem_repo)
        },
    )
    opened_exc = open_selection(config, _REPO, mem_exc_commit)
    assert not hasattr(opened_exc, "to_document") or hasattr(opened_exc, "index")
    with opened_exc as sel:  # type: ignore[union-attr]
        batch = records_view(sel, ["FCL-FV0401"])
        assert batch["records"][0]["formalStatus"] == "exception"
        truth = record_view(sel, "FCL-FV0401")
        assert truth is not None and truth["formalStatus"]["status"] == "exception"
        imp = impact_view(sel, ImpactQuery(files=(_CODE_CORE,)))
        assert imp["formalClaims"][0]["status"] == "exception"

    # 5. Later edit to codeScope file flips FormalException back to "stale" at BOTH master landing and knowledge_read!
    code_v2_commit = _commit_files(world.code_wt, {_CODE_CORE: _CODE_V2}, "edit codeScope")
    mem_v2_commit = _commit_files(world.mem_wt, {}, "pair v2 code", code_commit=code_v2_commit)
    landing_drifted = landing_verdict(
        LandingGateRequest(
            memory_repository=world.mem_repo,
            memory_commit=mem_v2_commit,
            memory_bases=(world.mem_base,),
            code_repository=world.code_repo,
            code_commit=code_v2_commit,
            code_base=world.code_base,
        )
    )
    assert any(f.code == FORMAL_EXCEPTION_STALE for f in landing_drifted.findings)
    assert landing_drifted.has_non_debt_findings is True
    assert landing_drifted.is_debt_only is False

    opened_drift = open_selection(config, _REPO, mem_v2_commit)
    with opened_drift as sel:  # type: ignore[union-attr]
        batch_drift = records_view(sel, ["FCL-FV0401"])
        assert batch_drift["records"][0]["formalStatus"] == "stale"


def test_master_landing_enforces_formal_replay_from_review_fact_and_never_stages_debt(
    tmp_path: Path,
) -> None:
    world = _make_leaf_world(tmp_path)
    world.write_memory_files(
        {
            **_formal_package_and_claim_files(),
            f"knowledge/history/{_LEAF}.json": _history_file(_LEAF),
        }
    )
    candidate = world.capture()

    # Master landing WITHOUT Reviewer formalReplay in closed history -> BLOCKS and NEVER stages debt!
    mem_no_replay = _commit_files(
        world.mem_wt,
        {f"knowledge/history/{_LEAF}.json": _history_file(_LEAF, closed=True)},
        "no replay",
        code_commit=world.code_base,
    )
    verdict_missing = landing_verdict(
        LandingGateRequest(
            memory_repository=world.mem_repo,
            memory_commit=mem_no_replay,
            memory_bases=(world.mem_base,),
            code_repository=world.code_repo,
            code_commit=world.code_base,
            code_base=world.code_base,
        )
    )
    assert any(f.code == FORMAL_REPLAY_MISSING for f in verdict_missing.findings)
    assert verdict_missing.has_non_debt_findings is True
    assert verdict_missing.is_debt_only is False
    for code in (
        FORMAL_CLAIM_STALE,
        FORMAL_CLAIM_FAILED,
        FORMAL_REPLAY_MISSING,
        FORMAL_REPLAY_MISMATCH,
        FORMAL_PROOF_TARGET_MISSING,
        FORMAL_EXCEPTION_UNAUTHORIZED,
        FORMAL_EXCEPTION_STALE,
    ):
        assert code not in POST_LANDING_DEBT_CODES

    # Stamp ReviewFact (with formalReplay) via review_fact_source & close_owner_history, then land!
    _git(world.mem_wt, "reset", "--hard", world.mem_base)
    world.write_memory_files(
        {
            **_formal_package_and_claim_files(),
            f"knowledge/history/{_LEAF}.json": _history_file(_LEAF),
        }
    )
    candidate = world.capture()
    doc = world.load_leaf_doc()
    good_round = ReviewRound(
        round=1,
        kind="memory",
        findingsRemain=False,
        verdictRef="reports/r1.md",
        memoryTree=candidate.memory,
        verdict="pass",
        formalReplay=_replay_attestation(),
    )
    world.write_leaf_doc(
        doc.model_copy(
            update={"memoryReviewState": ReviewState(round=1, recordedRounds=[good_round])}
        )
    )
    review_fact = leaf_review_fact(world.contract)
    assert review_fact is not None
    assert review_fact.formal_replay is not None and review_fact.formal_replay.confirmed is True
    close_owner_history(world.mem_wt, _LEAF, review_fact)
    mem_with_replay = _commit_files(
        world.mem_wt, {}, "closed with formalReplay", code_commit=world.code_base
    )

    # Master landing verifies Reviewer replay purely from paired Git memory (zero leaf workspace needed!).
    verdict_ok = landing_verdict(
        LandingGateRequest(
            memory_repository=world.mem_repo,
            memory_commit=mem_with_replay,
            memory_bases=(world.mem_base,),
            code_repository=world.code_repo,
            code_commit=world.code_base,
            code_base=world.code_base,
        )
    )
    assert verdict_ok.findings == ()


def test_warm_gate_memoization_invalidation_on_phase_manifest_replay_and_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = _make_leaf_world(tmp_path)
    world.write_memory_files(
        {
            **_formal_package_and_claim_files(),
            f"knowledge/history/{_LEAF}.json": _history_file(_LEAF),
        }
    )
    candidate = world.capture()

    # 1. Pre-review pass is memoized under require_reviewer_replay=False; strict closeout MUST NOT reuse it!
    pre = evaluate_pre_review_leaf_gate(world.contract, candidate, persist_worklist=False)
    assert pre is not None and pre.ok is True
    assert len(memo.GATE_MEMO) == 1

    strict = evaluate_leaf_gate(world.contract, candidate, persist_worklist=False)
    assert strict is not None and strict.ok is False
    assert any(f.code == FORMAL_REPLAY_MISSING for f in strict.findings)
    assert len(memo.GATE_MEMO) == 2

    # 2. Recording formalReplay on TaskDocument invalidates the memo key automatically.
    doc = world.load_leaf_doc()
    good_round = ReviewRound(
        round=1,
        kind="memory",
        findingsRemain=False,
        verdictRef="reports/r1.md",
        memoryTree=candidate.memory,
        verdict="pass",
        formalReplay=_replay_attestation(),
    )
    world.write_leaf_doc(
        doc.model_copy(
            update={"memoryReviewState": ReviewState(round=1, recordedRounds=[good_round])}
        )
    )
    strict_after_replay = evaluate_leaf_gate(world.contract, candidate, persist_worklist=False)
    assert strict_after_replay is not None and strict_after_replay.ok is True

    # 3. Changing packaged toolchain manifest invalidates the warm memo and blocks stale package!
    alt_manifest = _MANIFEST.model_copy(
        update={"resolutionId": "bend2-v9.9.9-lean-v9.9.9-linux-x64"}
    )
    monkeypatch.setattr(
        "agents_remember.memory_quality.verification.manifest.load_toolchain_manifest",
        lambda: alt_manifest,
    )
    monkeypatch.setattr(
        "agents_remember.application.verification_impact.engine.load_toolchain_manifest",
        lambda: alt_manifest,
    )
    strict_after_manifest = evaluate_leaf_gate(world.contract, candidate, persist_worklist=False)
    assert strict_after_manifest is not None and strict_after_manifest.ok is False
    assert any(f.code == FORMAL_CLAIM_STALE for f in strict_after_manifest.findings)

    # 4. Adding proofRequiredTargets on TaskDocument invalidates memo key cleanly.
    monkeypatch.undo()
    world.write_leaf_doc(
        world.load_leaf_doc().model_copy(update={"proofRequiredTargets": ("INV-FV9999",)})
    )
    strict_after_target = evaluate_leaf_gate(world.contract, candidate, persist_worklist=False)
    assert strict_after_target is not None and strict_after_target.ok is False
    assert any(f.code == FORMAL_PROOF_TARGET_MISSING for f in strict_after_target.findings)


def test_curation_bundle_includes_zero_sqlite_formal_impact_and_keeps_worklist_kinds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Worklist registry & stage0 verification stay completely untouched (zero new worklist kind).
    verify_registry_kinds()
    assert "formal_claim" not in curation_config.SUPPORTED_ITEM_KINDS

    world = _make_leaf_world(tmp_path, include_base_formal=True)
    # Edit codeScope file in working tree so formal claim becomes stale in the bundle.
    (world.code_wt / _CODE_CORE).write_text(_CODE_V2, encoding="utf-8")

    # Prohibit any SQLite connection while building curation bundle (INV-4JD2MT).
    def _no_sqlite(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("curation_bundle must never open SQLite")

    monkeypatch.setattr(apsw, "Connection", _no_sqlite)

    built, _meta = build_for_request(BundleRequest(contract_path=world.contract.contract_path))
    assert built.document["state"] == "complete"
    formal = built.document.get("formalImpact")
    assert isinstance(formal, dict)
    assert formal["state"] == "complete"
    assert formal["affectedClaimIds"] == ["FCL-FV0401"]
    assert formal["claims"][0]["status"] == "stale"
    assert formal["claims"][0]["triggers"][0]["trigger"] == "code_or_anchor_changed"
    assert "## Formal impact" in built.markdown
    assert "`FCL-FV0401` [stale]" in built.markdown
