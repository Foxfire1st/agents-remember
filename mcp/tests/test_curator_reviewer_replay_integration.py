"""End-to-end Curator <-> Reviewer multi-round replay integration tests.

Drives the real curation pipeline, canonical task_doc review transitions, CLI intake/repair
and failure handoff modules, real Git code/memory worktrees, and live MCP card_authoring,
memory_quality_check, curator_coherence, and knowledge_integrity_check gates.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Self
from unittest.mock import patch

import curation_pipeline_repair_fixtures as fx
import pytest
from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.config import PipelineConfig
from agents_remember.application.curation_pipeline.draft import (
    HandoffDraft,
    ProvenanceItem,
    ProvenanceLedger,
)
from agents_remember.application.curation_pipeline.orchestrator import CurationRunResult
from agents_remember.application.curation_pipeline.post_mqc_checkpoint import (
    CheckpointBuildInputs,
    build_post_mqc_checkpoint,
    capture_live_tree,
    write_post_mqc_checkpoint,
)
from agents_remember.application.curation_pipeline.repair.scoped_repair import (
    run_scoped_review_repair,
)
from agents_remember.application.curation_pipeline.stage0.prep import Stage0State
from agents_remember.application.curation_pipeline.stage1.cards import Stage1Result
from agents_remember.application.curation_pipeline.stage1.renderer import card_to_trace_subject
from agents_remember.application.curation_pipeline.stage2.knowledge import Stage2Result
from agents_remember.application.task_docs.task_doc_route_review import (
    candidate_identity_for_review,
)
from agents_remember.application.worktree_services import (
    bind_worktree_services,
    build_default_worktree_services,
)
from agents_remember.cli.paseo_launch import StartingAgent
from agents_remember.cli.pipeline.curate_outcome import (
    _build_completed_outcome,
    _commit_terminal_receipt,
)
from agents_remember.cli.pipeline.delivery_handoff import (
    compose_failure_notice,
    deliver_candidate_to_reviewer,
)
from agents_remember.cli.pipeline.intake import handle_pipeline_role_message
from agents_remember.cli.pipeline.process_control import PipelineSpawnResult, pipeline_scratch_dir
from agents_remember.cli.pipeline.seat_store import (
    GUIDED_PIPELINE_EXECUTION_KIND,
    PipelineSeatStore,
)
from agents_remember.cli.role_launch_receipts import _receipt_path
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.memory.conversion import card_authoring as card_auth
from agents_remember.models.curation_pipeline import (
    LLMCallRequest,
    LLMCallResult,
    RepairDirective,
    StructuredCitation,
)
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.models.role_agents import RoleMessageCall
from agents_remember.models.role_launcher import RoleSelection
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks.document import TaskDocument
from agents_remember.tasks.store import read_task_doc, write_task_doc
from agents_remember.worktrees.integration.lifecycle.lifecycle_operation_location import (
    publish_new_lifecycle_operation_location,
)
from agents_remember.worktrees.review_history import (
    ReviewHistoryError,
    begin_task_review,
    record_task_review,
)
from agents_remember.worktrees.services import reset_worktree_services
from agents_remember.worktrees.worktree_contract import WorktreeContract, write_contract

pytestmark = pytest.mark.integration

_OWNERS_SRC = "tests/test_reference_anchor_integration_owners.py"
_OWNERS_CARD = f"onboarding/{_OWNERS_SRC}.md"
_OWNERS_SIDECAR = f"onboarding/{_OWNERS_SRC}.json"
_TESTS_OVERVIEW = "onboarding/tests/overview.md"
_TESTS_OVERVIEW_SUBJ = card_to_trace_subject(_TESTS_OVERVIEW)
_NOTE_ONLY_SRC = "src/note_only.py"
_NOTE_ONLY_CARD = f"onboarding/{_NOTE_ONLY_SRC}.md"
_NOTE_ONLY_SIDECAR = f"onboarding/{_NOTE_ONLY_SRC}.json"
_APP_CARD = "onboarding/src/app.py.md"
_SHARED_PREFIX = (
    "SHARED_REPO_DIFF_PREFIX_V1\n--- tests/test_reference_anchor_integration_owners.py\n"
)
_BANNED_NOTICE_SUBSTRINGS = (
    "tries exhausted",
    "review-budget-exhausted",
    "No candidate produced — stop waiting.",
)


class _RoutingReplayBackend:
    """Deterministic model backend that routes replies by prompt content and records every call."""

    def __init__(self, handler: Callable[[LLMCallRequest, int], dict[str, Any]]) -> None:
        self._handler = handler
        self.calls: list[LLMCallRequest] = []
        self.prompt_digests: list[str] = []

    def prompt_budget(self, reserve_output_tokens: int | None = None) -> int:
        del reserve_output_tokens
        return 64_000

    @property
    def default_max_tokens(self) -> int:
        return 4_096

    @property
    def max_items_per_batch(self) -> int:
        return 1

    def profile_fingerprint(self) -> dict[str, Any]:
        return {"kind": "routing-replay", "model": "replay-test-model"}

    def complete_json(self, request: LLMCallRequest) -> LLMCallResult:
        index = len(self.calls)
        self.calls.append(request)
        raw_prompt = f"{request.system_prompt}\x00{request.shared_prefix}\x00{request.user_prompt}"
        self.prompt_digests.append(hashlib.sha256(raw_prompt.encode("utf-8")).hexdigest())
        payload = self._handler(request, index)
        return LLMCallResult(
            ok=True,
            raw_text=json.dumps(payload),
            parsed_json=payload,
            json_valid=True,
            prompt_tokens=120,
            completion_tokens=48,
        )

    def close(self) -> None:
        return None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        del exc_type, exc, traceback


@dataclass(frozen=True, slots=True)
class _SeatSeed:
    req_id: uuid.UUID
    code_tree: str
    mem_tree: str
    ckpt_path: Path
    root: Path


@dataclass(frozen=True, slots=True)
class _SeatBundle:
    cur_id: str
    rev_id: str
    mgr_id: str
    cur_path: Path
    rev_path: Path
    mgr_path: Path
    report_path: Path


@dataclass(frozen=True, slots=True)
class _ReviewRecordSpec:
    verdict: str
    candidate_tree: str
    verdict_rel: str
    findings: list[dict[str, Any]] | None = None
    remaining_ids: list[str] | None = None
    limit: int = 3


@dataclass(frozen=True, slots=True)
class _ReplayWorld:
    root: Path
    config: McpRuntimeConfig
    task_ref: TaskDocumentRef
    contract: WorktreeContract
    task_dir: Path
    cfg: PipelineConfig
    code_tree: str
    mem_tree: str
    ckpt_path: Path
    seats: _SeatBundle
    row_id: str
    pre_ref3: dict[str, Any]
    pre_ref27: dict[str, Any]
    pre_note_only_md: bytes
    pre_note_only_ref1: dict[str, Any]


@contextmanager
def _isolated_services(tmp_path: Path) -> Generator[None]:
    bind_worktree_services(build_default_worktree_services())
    try:
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": (tmp_path / "xdg").as_posix()}):
            yield
    finally:
        reset_worktree_services()


def _owners_source_text(*, include_extra: bool = False) -> str:
    lines = ['"""Reference anchor owner fixture module."""', ""]
    for idx in range(1, 29):
        lines.extend([f"def owner_fn_{idx}() -> int:", f"    return {idx}", ""])
    if include_extra:
        lines.extend(["def owner_extra() -> str:", '    return "v2"', ""])
    return "\n".join(lines)


def _set_initial_note(mem_repo: Path, card: str, sc_rel: str, ref: int, note: str) -> None:
    dig = hashlib.sha256((mem_repo / sc_rel).read_bytes()).hexdigest()
    card_auth.revise_reference_note(card_auth.NoteRevision(mem_repo, card, ref, note, dig, "seed"))


def _seed_owners_and_note_cards(mem_repo: Path, code_root: Path) -> None:
    fx.write_text(
        mem_repo / _OWNERS_CARD,
        "# test_reference_anchor_integration_owners.py\n\n"
        "## Purpose\n\nInitial owner test coverage summary.\n\n"
        "## Anchors\n\nOwner anchor list.\n",
    )
    owners_cits = [
        StructuredCitation(
            finding=f"Owner fn {idx} returns {idx}.",
            anchor=f"owner_fn_{idx}",
            source=f"{_OWNERS_SRC}:{3 + (idx - 1) * 3}-{4 + (idx - 1) * 3}",
            section="## Anchors",
        )
        for idx in range(1, 29)
    ]
    card_auth.author_structured_references(mem_repo, code_root, _OWNERS_CARD, owners_cits)
    _set_initial_note(mem_repo, _OWNERS_CARD, _OWNERS_SIDECAR, 3, "Old stale note on ref 3.")
    _set_initial_note(
        mem_repo, _OWNERS_CARD, _OWNERS_SIDECAR, 27, "Old stale note on high-numbered ref 27."
    )

    fx.write_text(
        mem_repo / _NOTE_ONLY_CARD,
        "# note_only.py\n\n## Purpose\n\nTracks note-only helper behavior.\n",
    )
    note_cits = [
        StructuredCitation(
            finding="Note helper returns 42.",
            anchor="note_helper",
            source=f"{_NOTE_ONLY_SRC}:1-2",
            section="## Purpose",
        )
    ]
    card_auth.author_structured_references(mem_repo, code_root, _NOTE_ONLY_CARD, note_cits)
    _set_initial_note(
        mem_repo, _NOTE_ONLY_CARD, _NOTE_ONLY_SIDECAR, 1, "Old note 1 before reviewer block."
    )


def _seed_topology_docs(contract: WorktreeContract, coord: Path) -> None:
    base = {
        "slug": "task",
        "kind": "master",
        "status": "inProgress",
        "repo": "demo-repo",
        "createdAt": "2026-12-12T00:00:00Z",
    }
    node = {"repository": "demo-repo", "path": "261210_demo/task.json"}
    sub = {
        "number": "261210-DM-L1",
        "name": "Demo Leaf",
        "file": "01_leaf.md",
        "status": "inProgress",
    }
    sprint = {
        **base,
        "id": "SPR-1",
        "title": "Sprint",
        "orchestrates": ["261210_demo"],
        "integrationBranch": "sprint/demo",
        "executionGraph": {"nodes": [node], "edges": []},
    }
    master = {
        **base,
        "id": "261210-DM",
        "title": "Demo Master",
        "executionNature": "organizational",
        "subTasks": [sub],
    }
    fx.write_text(contract.task_root / "task.md", "# Task\n")
    write_task_doc(coord / "tasks/demo-repo/sprint", TaskDocument.model_validate(sprint))
    write_task_doc(contract.task_root, TaskDocument.model_validate(master))
    publish_new_lifecycle_operation_location(
        contract, contract_text=contract.contract_path.read_text(encoding="utf-8")
    )


def _write_hosted_receipt(
    config: McpRuntimeConfig, role: str, selection: dict[str, Any], agent_id: str
) -> Path:
    path = _receipt_path(config, RoleSelection.model_validate(selection))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "schema": "ar-role-execution/v1",
                "requestId": str(uuid.uuid4()),
                "role": role,
                "selection": selection,
                "agentId": agent_id,
                "status": "running",
                "hostAgentExists": True,
                "heldStoreGeneration": 0,
                "execution": {"agentId": agent_id},
            }
        ),
        encoding="utf-8",
    )
    return path


def _seed_seat_receipts(
    config: McpRuntimeConfig,
    task_ref: TaskDocumentRef,
    contract: WorktreeContract,
    seed: _SeatSeed,
) -> _SeatBundle:
    master_ref = {"repository": "demo-repo", "path": "261210_demo/task.json"}
    base_sel = {
        "masterDocumentRef": master_ref,
        "taskDocumentRef": task_ref.model_dump(mode="json"),
    }
    cur_id, rev_id, mgr_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    mgr_path = _write_hosted_receipt(
        config, "manager", {"role": "manager", "masterDocumentRef": master_ref}, mgr_id
    )
    rev_path = _write_hosted_receipt(config, "reviewer", {"role": "reviewer", **base_sel}, rev_id)

    report_path = seed.root / "coordination" / "notes" / "reports" / "role-launch" / "cur-replay.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("# Guided Curation Summary\n", encoding="utf-8")

    cur_sel = {"role": "curator", **base_sel}
    cur_path = _receipt_path(config, RoleSelection.model_validate(cur_sel))
    cur_path.parent.mkdir(parents=True, exist_ok=True)
    cur_path.write_text(
        json.dumps(
            {
                "schema": "ar-role-execution/v1",
                "requestId": str(seed.req_id),
                "role": "curator",
                "agentId": cur_id,
                "selection": cur_sel,
                "executionKind": GUIDED_PIPELINE_EXECUTION_KIND,
                "pipelineProfile": "LocalReplay",
                "pipelineLaunchSpec": {
                    "profileName": "LocalReplay",
                    "profileKind": "openai_compatible",
                    "profileTarget": "http://127.0.0.1:8080/v1",
                    "profileModel": "replay-test-model",
                    "configPath": config.config_path.as_posix(),
                    "contractPath": contract.contract_path.as_posix(),
                    "worktreeGroup": contract.worktree_group.as_posix(),
                    "coordinationRoot": config.coordination_root.as_posix(),
                    "repoId": "demo-repo",
                    "leafId": "261210-DM-L1",
                },
                "report": {"path": report_path.as_posix(), "canonicalPath": report_path.as_posix()},
                "status": "completed",
                "repairRound": 1,
                "heldStoreGeneration": 0,
                "pipelineOutcome": {
                    "status": "completed",
                    "stopReason": "completed",
                    "codeTree": seed.code_tree,
                    "memoryTree": seed.mem_tree,
                    "checkpointPath": seed.ckpt_path.as_posix(),
                },
            }
        ),
        encoding="utf-8",
    )
    return _SeatBundle(cur_id, rev_id, mgr_id, cur_path, rev_path, mgr_path, report_path)


def _seed_repos_and_cards(contract: WorktreeContract) -> tuple[WorktreeContract, str]:
    assert contract.memory_worktree is not None and contract.memory_repo_path is not None
    code_wt, mem_wt = contract.code_worktree, contract.memory_worktree
    code_repo, mem_repo = contract.code_repo_path, contract.memory_repo_path

    fx.write_text(code_repo / _OWNERS_SRC, _owners_source_text(include_extra=False))
    fx.write_text(code_repo / _NOTE_ONLY_SRC, "def note_helper() -> int:\n    return 42\n")
    fx.git_cmd(code_repo, "add", "-A")
    fx.git_cmd(code_repo, "commit", "-qm", "seed owner and note helper sources")
    new_code_base = fx.git_cmd(code_repo, "rev-parse", "HEAD")
    fx.git_cmd(code_repo, "update-ref", "refs/remotes/origin/main", new_code_base)
    fx.git_cmd(code_wt, "reset", "--hard", "-q", new_code_base)
    fx.write_text(code_wt / "src/app.py", "def run():\n    return 2\n")
    fx.write_text(code_wt / _OWNERS_SRC, _owners_source_text(include_extra=True))

    app_sc = {
        "schema": "ar-onboarding-file/v1",
        "path": "src/app.py",
        "references": {},
        "realizes": [],
    }
    mem_seeds = {
        ".gitignore": "briefs/\nonboarding/**/overview.index.json\n",
        "onboarding/overview.md": "# Root\n\n## Purpose\n\nDemo root overview.\n",
        _TESTS_OVERVIEW: "# tests\n\n## Purpose\n\nInitial tests overview.\n",
        _APP_CARD: "# app.py\n\n## Role\n\nRuns app returning 2.\n",
        "onboarding/src/app.py.json": canonical_text(app_sc),
    }
    for rel, text in mem_seeds.items():
        fx.write_text(mem_repo / rel, text)
    _seed_owners_and_note_cards(mem_repo, code_wt)
    fx.git_cmd(mem_repo, "add", "-A")
    fx.git_cmd(mem_repo, "commit", "-qm", f"seed base\n\nCode-Commit: {new_code_base}")
    mem_base = fx.git_cmd(mem_repo, "rev-parse", "HEAD")
    fx.git_cmd(mem_repo, "update-ref", "refs/remotes/origin/main", mem_base)
    fx.git_cmd(mem_wt, "reset", "--hard", "-q", mem_base)
    fx.git_cmd(mem_wt, "clean", "-fd", "-q")

    updated = replace(contract, code_base_commit=new_code_base, memory_base_commit=mem_base)
    write_contract(updated.contract_path, updated)
    return updated, new_code_base


def _run_round1_real_gates(
    cfg: PipelineConfig, root: Path, mem_wt: Path
) -> tuple[list[dict[str, Any]], str]:
    fx.write_text(mem_wt / "onboarding/overview.md", "# Root\n\n## Purpose\n\nDemo root (r1).\n")
    fx.write_text(mem_wt / _TESTS_OVERVIEW, "# tests\n\n## Purpose\n\nTests overview (r1).\n")
    fx.write_text(mem_wt / _APP_CARD, "# app.py\n\n## Role\n\nRuns app returning 2 (r1).\n")
    owners_r1 = (
        (mem_wt / _OWNERS_CARD)
        .read_text("utf-8")
        .replace("Initial owner test coverage summary.", "Round 1 owner test coverage summary.")
    )
    fx.write_text(mem_wt / _OWNERS_CARD, owners_r1)
    bridge = InProcessARBridge(cfg)
    r1_history = [
        {"subject": "onboarding:overview", "disposition": "updated", "reason": "Round 1 root."},
        {
            "subject": _TESTS_OVERVIEW_SUBJ,
            "disposition": "updated",
            "reason": "Round 1 tests overview.",
        },
        {
            "subject": f"onboarding:{_OWNERS_SRC}",
            "disposition": "updated",
            "reason": "Round 1 owners card.",
        },
        {
            "subject": "onboarding:src/app.py",
            "disposition": "updated",
            "reason": "Round 1 app card.",
        },
    ]
    hp = root / "r1-handoff.json"
    hp.write_text(
        json.dumps({"entries": [], "records": [], "history": r1_history}), encoding="utf-8"
    )
    wh = bridge.write_handoff(hp)
    assert wh.get("ok"), json.dumps(wh, indent=2)
    assert bridge.route_index_refresh().get("ok")
    mqc = bridge.memory_quality_check()
    assert mqc.get("blockingCount") == 0, mqc
    assert mqc.get("qualityChecklistStatus") == "ready-for-closeout", mqc
    prep = bridge.curator_coherence({"action": "prepare", "contract_path": str(cfg.contract_path)})
    assert prep.get("ok"), prep
    cands = json.loads(Path(prep["candidatesPath"]).read_text(encoding="utf-8"))["candidates"]
    pub = bridge.curator_coherence(
        {
            "action": "publish",
            "contract_path": str(cfg.contract_path),
            "delivery_attempt": "r1",
            "semantic_requirement_revision": "261210-DM-L1@v1",
            "expected_prepared_binding_digest": prep["preparedBindingDigest"],
            "judgments": [
                {
                    **c,
                    "disposition": "reconciled",
                    "rationale": "Round 1 verified.",
                    "evidenceRef": "code:src/app.py",
                }
                for c in cands
            ],
        }
    )
    assert pub.get("ok") and pub.get("state") == "published", pub
    hist_doc = json.loads((mem_wt / "knowledge/history/261210-DM-L1.json").read_text("utf-8"))
    tests_row = next(row for row in hist_doc["rows"] if row.get("subject") == _TESTS_OVERVIEW_SUBJ)
    row_id = str(tests_row["id"])
    assert row_id.startswith("ROW-")
    return r1_history, row_id


def _build_replay_world(root: Path, *, max_rounds: int = 3) -> _ReplayWorld:
    config, task_ref, contract, task_dir = fx.build_leaf_world(root, max_rounds=max_rounds)
    contract, new_code_base = _seed_repos_and_cards(contract)
    assert contract.memory_worktree is not None
    code_wt, mem_wt = contract.code_worktree, contract.memory_worktree
    _seed_topology_docs(contract, config.coordination_root)

    cfg = fx.make_leaf_cfg(contract, config.config_path, config.coordination_root, root / "r1-out")
    r1_history, row_id = _run_round1_real_gates(cfg, root, mem_wt)
    owners_sc = json.loads((mem_wt / _OWNERS_SIDECAR).read_text("utf-8"))
    note_sc = json.loads((mem_wt / _NOTE_ONLY_SIDECAR).read_text("utf-8"))
    code_tree, mem_tree = capture_live_tree(code_wt), capture_live_tree(mem_wt)
    req_id = uuid.uuid4()

    stage0 = Stage0State(
        leaf_id="261210-DM-L1",
        task_doc_rel_str="261210_demo/01_leaf.json",
        base_commit=new_code_base,
        bundle={"invariantCatalog": {}},
        pass1_citation_fix={"ok": True},
        file_diffs={
            _OWNERS_SRC: '@@ -80,4 +80,6 @@\n+def owner_extra() -> str:\n+    return "v2"\n',
            "src/app.py": "@@ -1,2 +1,2 @@\n-    return 1\n+    return 2\n",
        },
        changed_files=[_OWNERS_SRC, "src/app.py"],
        verified_test_nodeids={_OWNERS_SRC: [f"{_OWNERS_SRC}::owner_fn_1"]},
        shared_prefix=_SHARED_PREFIX,
        shared_diff_files=frozenset({_OWNERS_SRC, "src/app.py"}),
        shared_has_verified_tests=True,
    )
    draft = HandoffDraft(entries=[], records=[], history=list(r1_history))
    prov = ProvenanceLedger(
        items=[
            ProvenanceItem("history", r["subject"], "call-r1", "stage1_cards", "sha-r1")
            for r in r1_history
        ]
    )
    ckpt = build_post_mqc_checkpoint(
        CheckpointBuildInputs(
            round_num=1,
            run_id="curate-r1",
            contract_path=contract.contract_path,
            code_root=code_wt,
            memory_root=mem_wt,
            stage0=stage0,
            stage1=Stage1Result(edited_cards=[_TESTS_OVERVIEW, _OWNERS_CARD, _APP_CARD]),
            stage2=Stage2Result(),
            draft=draft,
            provenance=prov,
            logged_call_ids=["call-r1"],
            code_tree_id=code_tree,
            memory_tree_id=mem_tree,
        )
    )
    ckpt_dir = pipeline_scratch_dir(contract.worktree_group, req_id, 1)
    ckpt_path = write_post_mqc_checkpoint(ckpt_dir, ckpt)
    seats = _seed_seat_receipts(
        config, task_ref, contract, _SeatSeed(req_id, code_tree, mem_tree, ckpt_path, root)
    )
    return _ReplayWorld(
        root=root,
        config=config,
        task_ref=task_ref,
        contract=contract,
        task_dir=task_dir,
        cfg=cfg,
        code_tree=code_tree,
        mem_tree=mem_tree,
        ckpt_path=ckpt_path,
        seats=seats,
        row_id=row_id,
        pre_ref3=json.loads(json.dumps(owners_sc["references"]["3"])),
        pre_ref27=json.loads(json.dumps(owners_sc["references"]["27"])),
        pre_note_only_md=(mem_wt / _NOTE_ONLY_CARD).read_bytes(),
        pre_note_only_ref1=json.loads(json.dumps(note_sc["references"]["1"])),
    )


def _record_memory_review(world: _ReplayWorld, spec: _ReviewRecordSpec) -> TaskDocument:
    assert world.contract.memory_worktree is not None
    verdict_file = world.contract.worktree_group / spec.verdict_rel
    verdict_file.parent.mkdir(parents=True, exist_ok=True)
    verdict_file.write_text(
        f"# Memory Review\n\n**Verdict:** {spec.verdict.upper()}\n", encoding="utf-8"
    )
    doc = read_task_doc(world.task_dir / "01_leaf.json")
    begun = begin_task_review(doc, {"reviewKind": "memory"}, limit=spec.limit)
    actual = candidate_identity_for_review(
        world.config, world.contract, "demo-repo", {"reviewKind": "memory"}
    )
    payload: dict[str, Any] = {
        "reviewKind": "memory",
        "verdict": spec.verdict,
        "candidateTree": spec.candidate_tree,
        "verdictRef": spec.verdict_rel,
    }
    if spec.findings is not None:
        payload["findings"] = spec.findings
    if spec.remaining_ids is not None:
        payload["remainingFindingIds"] = spec.remaining_ids
    recorded = record_task_review(
        begun,
        payload,
        settings_limit=spec.limit,
        actual_candidate=actual,
        memory_root=world.contract.memory_worktree,
    )
    write_task_doc(world.task_dir, recorded)
    return recorded


def _wake_curator_from_reviewer(
    world: _ReplayWorld, text: str
) -> tuple[dict[str, Any], list[Path]]:
    spawned_verdicts: list[Path] = []

    def _capture_spawn(
        _cfg: Any, _rpath: Path, _rec: Mapping[str, Any], opts: Any
    ) -> PipelineSpawnResult:
        assert opts.repair_verdict_path is not None
        spawned_verdicts.append(opts.repair_verdict_path)
        return PipelineSpawnResult(ok=True, process_identity={"pid": 424242})

    sender = StartingAgent(
        agent_id=world.seats.rev_id,
        role="reviewer",
        subject="261210-DM-L1",
    )
    call = RoleMessageCall(text=text, agent_id=world.seats.cur_id)
    cur_rec = PipelineSeatStore.read_locked(world.seats.cur_path)
    assert cur_rec is not None
    with (
        patch(
            "agents_remember.cli.pipeline.repair.reconfirm_observer_for_repair_round",
            return_value=None,
        ),
        patch(
            "agents_remember.cli.pipeline.repair.spawn_pipeline_worker",
            side_effect=_capture_spawn,
        ),
    ):
        ans = handle_pipeline_role_message(
            world.config,
            call,
            sender,
            world.seats.cur_path,
            cur_rec,
        )
    return ans, spawned_verdicts


def _coherence_reply_for_prompt(prompt: str) -> dict[str, Any]:
    marker = "--- CANDIDATES ---\n"
    if marker not in prompt:
        return {"judgments": []}
    raw = prompt.split(marker, 1)[1].strip()
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {"judgments": []}
    cands = parsed if isinstance(parsed, list) else parsed.get("candidates") or []
    judgments: list[dict[str, Any]] = []
    for c in cands:
        if not isinstance(c, dict):
            continue
        cls = str(c.get("classification") or "")
        src = str(c.get("sourceFile") or "")
        onb = str(c.get("onboardingFile") or "")
        ev = f"memory:onboarding/{onb}" if cls == "route-overview" or not src else f"code:{src}"
        judgments.append(
            {
                "sourceFile": src,
                "onboardingFile": onb,
                "classification": cls,
                "disposition": "reconciled",
                "rationale": f"Verified {onb} matches updated repository state.",
                "evidenceRef": ev,
            }
        )
    return {"judgments": judgments}


def _assert_no_banned_notice_text(text: str) -> None:
    lowered = text.lower()
    for banned in _BANNED_NOTICE_SUBSTRINGS:
        assert banned.lower() not in lowered, f"Forbidden text {banned!r} in: {text}"


def _scenario1_r1_findings(row_id: str) -> list[dict[str, Any]]:
    return [
        {
            "findingId": "M-1",
            "description": "Update owners card prose and revise notes [3] and [27].",
            "directives": [
                RepairDirective(
                    action="edit_card",
                    target=_OWNERS_CARD,
                    reason="Document owner_extra in Purpose and keep existing anchors.",
                ).model_dump(mode="json"),
                RepairDirective(
                    action="revise_note",
                    target=_OWNERS_CARD,
                    refNumbers=(3, 27),
                    reason="Refresh stale notes on refs [3] and [27].",
                ).model_dump(mode="json"),
            ],
        },
        {
            "findingId": "M-2",
            "description": "Revise note [1] on note_only card without editing prose.",
            "directives": [
                RepairDirective(
                    action="revise_note",
                    target=_NOTE_ONLY_CARD,
                    refNumbers=(1,),
                    reason="Clarify note [1] accuracy.",
                ).model_dump(mode="json"),
            ],
        },
        {
            "findingId": "M-3",
            "description": "Update sibling tests overview prose.",
            "directives": [
                RepairDirective(
                    action="edit_card",
                    target=_TESTS_OVERVIEW,
                    reason="Note owner_extra coverage in tests overview.",
                ).model_dump(mode="json"),
            ],
        },
        {
            "findingId": "M-4",
            "description": "Update Round-1 history row reason.",
            "directives": [
                RepairDirective(
                    action="update_history",
                    target=row_id,
                    reason="Reflect Round-2 tests overview revision in history row.",
                ).model_dump(mode="json"),
            ],
        },
    ]


def _make_scenario1_router(
    mixed_card_prompts: list[str],
) -> Callable[[LLMCallRequest, int], dict[str, Any]]:
    def _route(req: LLMCallRequest, _idx: int) -> dict[str, Any]:
        prompt = req.user_prompt
        if _OWNERS_CARD in prompt and "Expected cards:" in prompt:
            mixed_card_prompts.append(prompt)
            return {
                "items": [
                    {
                        "card": _OWNERS_CARD,
                        "action": "update",
                        "summary": "Updated owners Purpose, added owner_extra ref, revised refs 3 and 27.",
                        "section_edits": [
                            {
                                "heading": "## Purpose",
                                "operation": "replace",
                                "body": "Covers owner anchors and owner_extra helper.",
                            }
                        ],
                        "add_citations": [
                            {
                                "finding": "owner_extra returns v2",
                                "anchor": "owner_extra",
                                "source": f"{_OWNERS_SRC}:87-88",
                                "section": "## Purpose",
                            }
                        ],
                        "revise_notes": [
                            {"ref": 3, "note": "Refreshed note on ref 3 in round 2."},
                            {
                                "ref": 27,
                                "note": "Refreshed note on high-numbered ref 27 in round 2.",
                            },
                        ],
                    }
                ]
            }
        if _NOTE_ONLY_CARD in prompt and "Expected cards:" in prompt:
            return {
                "items": [
                    {
                        "card": _NOTE_ONLY_CARD,
                        "action": "update",
                        "summary": "Clarified ref 1 note on note_only.py.",
                        "revise_notes": [{"ref": 1, "note": "Clarified note 1 in round 2."}],
                    }
                ]
            }
        if _TESTS_OVERVIEW in prompt and "Expected cards:" in prompt:
            return {
                "items": [
                    {
                        "card": _TESTS_OVERVIEW,
                        "action": "update",
                        "summary": "Documented owner_extra in tests overview.",
                        "section_edits": [
                            {
                                "heading": "## Purpose",
                                "operation": "replace",
                                "body": "Tests overview including owner_extra coverage.",
                            }
                        ],
                    }
                ]
            }
        if "SCOPED DIRECTIVE REPAIR" in prompt:
            return {
                "upsert_history": [
                    {
                        "subject": _TESTS_OVERVIEW_SUBJ,
                        "disposition": "updated",
                        "reason": "Round-2 tests overview updated for owner_extra.",
                    }
                ]
            }
        if "CURATOR COHERENCE JUDGMENTS" in prompt:
            return _coherence_reply_for_prompt(prompt)
        raise AssertionError(f"Unexpected prompt routed in Scenario 1:\n{prompt[:400]}")

    return _route


def _assert_scenario1_prompts_and_disk(
    world: _ReplayWorld,
    r2_cfg: PipelineConfig,
    backend: _RoutingReplayBackend,
    mixed_card_prompts: list[str],
) -> str:
    assert world.contract.memory_worktree is not None
    mem_wt = world.contract.memory_worktree

    stage1_calls = [c for c in backend.calls if c.phase == "stage1_scoped_repair"]
    assert len(stage1_calls) == 3
    assert all(c.shared_prefix == _SHARED_PREFIX for c in stage1_calls)
    call_rows = [
        json.loads(line)
        for line in (r2_cfg.out_dir / "llm_calls.jsonl").read_text("utf-8").splitlines()
        if line.strip()
    ]
    stage1_rows = [row for row in call_rows if row.get("phase") == "stage1_scoped_repair"]
    assert len(stage1_rows) == 3
    assert all(row.get("sharedPrefixUsed") is True for row in stage1_rows)

    assert len(mixed_card_prompts) == 1
    mp = mixed_card_prompts[0]
    assert mp.index("--- CARDS ---") < mp.index("Expected cards:")
    cards_json_raw = mp.split("--- CARDS ---\n", 1)[1].split("\nExpected cards:", 1)[0]
    card_items = json.loads(cards_json_raw)
    assert len(card_items) == 1
    card_payload = card_items[0]
    assert "required_stale_refs" not in card_payload
    assert card_payload["required_note_revisions"] == [3, 27]
    assert card_payload["sidecar_references"]["3"]["note"] == "Old stale note on ref 3."
    assert (
        card_payload["sidecar_references"]["27"]["note"]
        == "Old stale note on high-numbered ref 27."
    )

    owners_md_after = (mem_wt / _OWNERS_CARD).read_text("utf-8")
    assert "Covers owner anchors and owner_extra helper." in owners_md_after
    assert "[3]" in owners_md_after and "[27]" in owners_md_after and "[29]" in owners_md_after
    owners_sc_after = json.loads((mem_wt / _OWNERS_SIDECAR).read_text("utf-8"))
    assert owners_sc_after["references"]["3"]["note"] == "Refreshed note on ref 3 in round 2."
    assert (
        owners_sc_after["references"]["27"]["note"]
        == "Refreshed note on high-numbered ref 27 in round 2."
    )
    assert {k: v for k, v in owners_sc_after["references"]["3"].items() if k != "note"} == {
        k: v for k, v in world.pre_ref3.items() if k != "note"
    }
    assert {k: v for k, v in owners_sc_after["references"]["27"].items() if k != "note"} == {
        k: v for k, v in world.pre_ref27.items() if k != "note"
    }
    assert "29" in owners_sc_after["references"]

    assert (mem_wt / _NOTE_ONLY_CARD).read_bytes() == world.pre_note_only_md
    note_sc_after = json.loads((mem_wt / _NOTE_ONLY_SIDECAR).read_text("utf-8"))
    assert note_sc_after["references"]["1"]["note"] == "Clarified note 1 in round 2."
    assert {k: v for k, v in note_sc_after["references"]["1"].items() if k != "note"} == {
        k: v for k, v in world.pre_note_only_ref1.items() if k != "note"
    }

    assert "Tests overview including owner_extra coverage." in (mem_wt / _TESTS_OVERVIEW).read_text(
        "utf-8"
    )
    hist_after = json.loads((mem_wt / "knowledge/history/261210-DM-L1.json").read_text("utf-8"))
    tests_row_after = next(
        r for r in hist_after["rows"] if r.get("subject") == _TESTS_OVERVIEW_SUBJ
    )
    assert "Round-2 tests overview updated" in tests_row_after["reason"]

    new_mem_tree = capture_live_tree(mem_wt)
    assert new_mem_tree != world.mem_tree
    live_bridge = InProcessARBridge(r2_cfg)
    live_mqc = live_bridge.memory_quality_check()
    assert live_mqc.get("blockingCount") == 0, live_mqc
    assert live_mqc.get("qualityChecklistStatus") == "ready-for-closeout", live_mqc
    assert live_bridge.knowledge_integrity_check().get("ok") is True
    return new_mem_tree


def _assert_scenario1_delivery_and_pass(
    world: _ReplayWorld, res: CurationRunResult, new_mem_tree: str
) -> None:
    cur_rec = PipelineSeatStore.read_locked(world.seats.cur_path)
    assert cur_rec is not None
    outcome, overall_ok = _build_completed_outcome(
        world.seats.cur_path, res, world.code_tree, new_mem_tree
    )
    assert overall_ok is True
    committed = _commit_terminal_receipt(
        world.seats.cur_path, cur_rec, outcome, world.seats.report_path
    )
    assert committed is not None

    sent_to_reviewer: list[RoleMessageCall] = []

    def _fake_send(_cfg: Any, call: RoleMessageCall, **_kw: Any) -> dict[str, Any]:
        sent_to_reviewer.append(call)
        return {
            "ok": True,
            "status": "accepted",
            "recipientAgentId": call.agent_id,
            "detail": "accepted",
        }

    with patch(
        "agents_remember.cli.paseo_role_tools.send_role_message",
        side_effect=_fake_send,
    ):
        delivered = deliver_candidate_to_reviewer(
            world.config,
            committed,
            code_tree=world.code_tree,
            memory_tree=new_mem_tree,
            report_path=world.seats.report_path.as_posix(),
        )
    assert delivered.get("handoffDelivered") is True, delivered
    assert len(sent_to_reviewer) == 1
    assert new_mem_tree in sent_to_reviewer[0].text and world.code_tree in sent_to_reviewer[0].text

    _record_memory_review(
        world,
        _ReviewRecordSpec(
            verdict="pass",
            candidate_tree=new_mem_tree,
            verdict_rel="role-reports/reviewer/mem-r2-pass.md",
            remaining_ids=[],
            limit=3,
        ),
    )
    pass_ans, _ = _wake_curator_from_reviewer(
        world, f"Memory review round 2 PASS on {new_mem_tree}."
    )
    assert pass_ans.get("ok") is True, pass_ans
    final_rec = PipelineSeatStore.read_locked(world.seats.cur_path)
    assert final_rec is not None
    assert final_rec.get("passAcknowledged", {}).get("memoryTree") == new_mem_tree
    assert final_rec.get("passAcknowledged", {}).get("round") == 2


def test_replay_mixed_directive_multi_round_to_pass(tmp_path: Path) -> None:
    """Scenario 1: Mixed edit_card+revise_note multi-round Curator <-> Reviewer replay to PASS."""
    with _isolated_services(tmp_path):
        world = _build_replay_world(tmp_path, max_rounds=3)
        _record_memory_review(
            world,
            _ReviewRecordSpec(
                verdict="block",
                candidate_tree=world.mem_tree,
                verdict_rel="role-reports/reviewer/mem-r1-block.md",
                findings=_scenario1_r1_findings(world.row_id),
                limit=3,
            ),
        )
        wake_ans, verdicts = _wake_curator_from_reviewer(
            world, "Memory review round 1 BLOCK recorded; please repair M-1..M-4."
        )
        assert wake_ans.get("ok") and wake_ans.get("taken") == "started", wake_ans
        assert len(verdicts) == 1
        verdict_json = verdicts[0]
        verdict_sha = hashlib.sha256(verdict_json.read_bytes()).hexdigest()

        mixed_card_prompts: list[str] = []
        backend = _RoutingReplayBackend(_make_scenario1_router(mixed_card_prompts))
        r2_cfg = replace(world.cfg, out_dir=tmp_path / "r2-out")
        res = run_scoped_review_repair(
            r2_cfg,
            repair_verdict_path=verdict_json,
            expected_verdict_sha256=verdict_sha,
            backend=backend,
        )
        assert res.ok and res.stop_reason == "completed", res.detail
        new_mem_tree = _assert_scenario1_prompts_and_disk(
            world, r2_cfg, backend, mixed_card_prompts
        )
        _assert_scenario1_delivery_and_pass(world, res, new_mem_tree)


def test_replay_last_configured_round_block_not_refused_by_pipeline(tmp_path: Path) -> None:
    """Scenario 2: BLOCK on last configured round (round == limit) spawns repair cleanly."""
    with _isolated_services(tmp_path):
        world = _build_replay_world(tmp_path, max_rounds=2)
        finding_r1 = [
            {
                "findingId": "MF-1",
                "description": "Update tests overview prose.",
                "directives": [
                    RepairDirective(
                        action="edit_card",
                        target=_TESTS_OVERVIEW,
                        reason="Expand tests overview.",
                    ).model_dump(mode="json")
                ],
            }
        ]
        _record_memory_review(
            world,
            _ReviewRecordSpec(
                verdict="block",
                candidate_tree=world.mem_tree,
                verdict_rel="role-reports/reviewer/mem-r1-block.md",
                findings=finding_r1,
                limit=2,
            ),
        )
        doc_r2 = _record_memory_review(
            world,
            _ReviewRecordSpec(
                verdict="block",
                candidate_tree=world.mem_tree,
                verdict_rel="role-reports/reviewer/mem-r2-block.md",
                remaining_ids=["MF-1"],
                limit=2,
            ),
        )
        assert doc_r2.memoryReviewState is not None
        assert (doc_r2.memoryReviewState.round, doc_r2.memoryReviewState.limit) == (2, 2)

        rec = PipelineSeatStore.read_locked(world.seats.cur_path)
        assert rec is not None
        ckpt_r2 = pipeline_scratch_dir(
            world.contract.worktree_group, uuid.UUID(str(rec["requestId"])), 2
        )
        ckpt_r2.mkdir(parents=True, exist_ok=True)
        for fname in ("post_mqc_checkpoint.json", "checkpoint_refs.json"):
            (ckpt_r2 / fname).write_bytes((world.ckpt_path.parent / fname).read_bytes())

        def _bump_round(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur.get("pipelineOutcome") or {})
            out["checkpointPath"] = (ckpt_r2 / "post_mqc_checkpoint.json").as_posix()
            return {**cur, "repairRound": 2, "pipelineOutcome": out}

        PipelineSeatStore.transition(
            world.seats.cur_path, None, _bump_round, touch_updated_at=False
        )

        wake_ans, verdicts = _wake_curator_from_reviewer(
            world, "Memory review round 2 BLOCK on last configured round."
        )
        assert wake_ans.get("ok") is True and wake_ans.get("taken") == "started", wake_ans
        assert len(verdicts) == 1
        verdict_doc = json.loads(verdicts[0].read_text("utf-8"))
        assert (verdict_doc["reviewRound"], verdict_doc["repairRound"]) == (2, 3)

        with pytest.raises(ReviewHistoryError) as exc_info:
            begin_task_review(doc_r2, {"reviewKind": "memory"}, limit=2)
        assert exc_info.value.status == "review-budget-exhausted"


def _three_card_findings() -> list[dict[str, Any]]:
    return [
        {
            "findingId": fid,
            "description": desc,
            "directives": [
                RepairDirective(action="edit_card", target=target, reason=desc).model_dump(
                    mode="json"
                )
            ],
        }
        for fid, target, desc in (
            ("M-A", _TESTS_OVERVIEW, "Update tests overview."),
            ("M-B", _APP_CARD, "Update app card."),
            ("M-C", _NOTE_ONLY_CARD, "Add citation to note_only card."),
        )
    ]


def _assert_scenario3_mcp_refusal(root: Path) -> None:
    world = _build_replay_world(root, max_rounds=3)
    assert world.contract.memory_worktree is not None
    _record_memory_review(
        world,
        _ReviewRecordSpec(
            verdict="block",
            candidate_tree=world.mem_tree,
            verdict_rel="role-reports/reviewer/mem-r1-block.md",
            findings=_three_card_findings(),
            limit=3,
        ),
    )
    wake_ans, verdicts = _wake_curator_from_reviewer(world, "Round 1 BLOCK (3 cards).")
    assert wake_ans.get("ok") is True and len(verdicts) == 1
    vj, vs = verdicts[0], hashlib.sha256(verdicts[0].read_bytes()).hexdigest()

    card_c_calls = 0

    def _route(req: LLMCallRequest, _idx: int) -> dict[str, Any]:
        nonlocal card_c_calls
        p = req.user_prompt
        if _APP_CARD in p or _TESTS_OVERVIEW in p:
            target = _APP_CARD if _APP_CARD in p else _TESTS_OVERVIEW
            heading = "## Role" if target == _APP_CARD else "## Purpose"
            return {
                "items": [
                    {
                        "card": target,
                        "action": "update",
                        "summary": f"Updated {target} cleanly.",
                        "section_edits": [
                            {
                                "heading": heading,
                                "operation": "replace",
                                "body": f"Healthy sibling update for {target}.",
                            }
                        ],
                    }
                ]
            }
        card_c_calls += 1
        src = "src/missing_first.py:1-2" if card_c_calls == 1 else "src/missing_second.py:1-2"
        return {
            "items": [
                {
                    "card": _NOTE_ONLY_CARD,
                    "action": "update",
                    "summary": "Attempted bad citation.",
                    "add_citations": [
                        {
                            "finding": "Claims nonexistent file",
                            "anchor": "missing",
                            "source": src,
                            "section": "## Purpose",
                        }
                    ],
                }
            ]
        }

    be = _RoutingReplayBackend(_route)
    res = run_scoped_review_repair(
        replace(world.cfg, out_dir=root / "r2-out"),
        repair_verdict_path=vj,
        expected_verdict_sha256=vs,
        backend=be,
    )
    assert res.ok is False and res.stop_reason == "gate_failed"
    assert card_c_calls == 2
    assert len(be.prompt_digests) == len(set(be.prompt_digests))
    reask_prompts = [c.user_prompt for c in be.calls if "PREVIOUS ERROR:" in c.user_prompt]
    assert len(reask_prompts) == 1
    assert reask_prompts[0].index("--- CARDS ---") < reask_prompts[0].index("PREVIOUS ERROR:")
    phase = res.phases["stage1_scoped_repair"]
    assert sorted(phase["editedCards"]) == sorted([_APP_CARD, _TESTS_OVERVIEW])
    assert _NOTE_ONLY_CARD in phase["failedCards"]
    assert capture_live_tree(world.contract.memory_worktree) == world.mem_tree

    cur_rec = PipelineSeatStore.read_locked(world.seats.cur_path)
    assert cur_rec is not None
    outcome, ok_flag = _build_completed_outcome(
        world.seats.cur_path, res, world.code_tree, world.mem_tree
    )
    assert ok_flag is False and outcome.get("reviewRound") == 1
    assert _APP_CARD in outcome.get("survivingWork", "")
    assert _TESTS_OVERVIEW in outcome.get("survivingWork", "")
    committed = _commit_terminal_receipt(
        world.seats.cur_path, cur_rec, outcome, world.seats.report_path
    )
    assert committed is not None
    intents = committed.get("pipelineDeliveries") or []
    assert {i["recipientRole"] for i in intents} == {"manager", "reviewer"}
    for intent in intents:
        rec_map = PipelineSeatStore.read_locked(
            world.seats.mgr_path if intent["recipientRole"] == "manager" else world.seats.rev_path
        )
        assert rec_map is not None
        compact, full_body = compose_failure_notice(world.config, committed, intent, rec_map)
        for text in (compact, full_body, res.detail):
            _assert_no_banned_notice_text(text)
        assert "stage1_scoped_repair" in full_body
        assert _NOTE_ONLY_CARD in full_body
        assert _APP_CARD in full_body and _TESTS_OVERVIEW in full_body
        assert "reviewRound: 1" in full_body and "round 2" in full_body


def _assert_scenario3_bad_schema(root: Path) -> None:
    world = _build_replay_world(root, max_rounds=3)
    _record_memory_review(
        world,
        _ReviewRecordSpec(
            verdict="block",
            candidate_tree=world.mem_tree,
            verdict_rel="role-reports/reviewer/mem-r1-block.md",
            findings=_three_card_findings(),
            limit=3,
        ),
    )
    wake_ans, verdicts = _wake_curator_from_reviewer(world, "Round 1 BLOCK (schema).")
    assert wake_ans.get("ok") is True and len(verdicts) == 1
    vj, vs = verdicts[0], hashlib.sha256(verdicts[0].read_bytes()).hexdigest()

    bad_calls = 0

    def _route(req: LLMCallRequest, _idx: int) -> dict[str, Any]:
        nonlocal bad_calls
        p = req.user_prompt
        if _APP_CARD in p or _TESTS_OVERVIEW in p:
            target = _APP_CARD if _APP_CARD in p else _TESTS_OVERVIEW
            heading = "## Role" if target == _APP_CARD else "## Purpose"
            return {
                "items": [
                    {
                        "card": target,
                        "action": "update",
                        "summary": f"Updated {target}.",
                        "section_edits": [
                            {
                                "heading": heading,
                                "operation": "replace",
                                "body": f"Healthy sibling update for {target}.",
                            }
                        ],
                    }
                ]
            }
        bad_calls += 1
        return {"items": []}

    be = _RoutingReplayBackend(_route)
    res = run_scoped_review_repair(
        replace(world.cfg, out_dir=root / "r2-out"),
        repair_verdict_path=vj,
        expected_verdict_sha256=vs,
        backend=be,
    )
    assert res.ok is False and res.stop_reason == "llm_schema_invalid"
    assert bad_calls == 2
    assert len(be.prompt_digests) == len(set(be.prompt_digests))
    assert sorted(res.phases["stage1_scoped_repair"]["editedCards"]) == sorted(
        [_APP_CARD, _TESTS_OVERVIEW]
    )
    _assert_no_banned_notice_text(res.detail)


def test_replay_single_card_failure_preserves_siblings_and_honest_handoff(tmp_path: Path) -> None:
    """Scenario 3: Single-card MCP refusal & malformed reply preserve siblings and emit honest notices."""
    with _isolated_services(tmp_path):
        _assert_scenario3_mcp_refusal(tmp_path / "sub_mcp")
        _assert_scenario3_bad_schema(tmp_path / "sub_schema")


def _assert_scenario4_noop(root: Path) -> None:
    world = _build_replay_world(root, max_rounds=3)
    _record_memory_review(
        world,
        _ReviewRecordSpec(
            verdict="block",
            candidate_tree=world.mem_tree,
            verdict_rel="role-reports/reviewer/mem-r1-block.md",
            findings=[
                {
                    "findingId": "M-NOOP",
                    "description": "Confirm app card prose is accurate.",
                    "directives": [
                        RepairDirective(
                            action="edit_card",
                            target=_APP_CARD,
                            reason="Verify app card already reflects return 2.",
                        ).model_dump(mode="json")
                    ],
                }
            ],
            limit=3,
        ),
    )
    wake_ans, verdicts = _wake_curator_from_reviewer(world, "Round 1 BLOCK (no-op).")
    assert wake_ans.get("ok") is True and len(verdicts) == 1
    vj, vs = verdicts[0], hashlib.sha256(verdicts[0].read_bytes()).hexdigest()

    def _route(req: LLMCallRequest, _idx: int) -> dict[str, Any]:
        if _APP_CARD in req.user_prompt and "Expected cards:" in req.user_prompt:
            return {
                "items": [
                    {
                        "card": _APP_CARD,
                        "action": "unchanged",
                        "summary": "Card prose already reflects return 2 accurately.",
                    }
                ]
            }
        if "CURATOR COHERENCE JUDGMENTS" in req.user_prompt:
            return _coherence_reply_for_prompt(req.user_prompt)
        raise AssertionError(f"Unexpected prompt:\n{req.user_prompt[:300]}")

    res = run_scoped_review_repair(
        replace(world.cfg, out_dir=root / "r2-out"),
        repair_verdict_path=vj,
        expected_verdict_sha256=vs,
        backend=_RoutingReplayBackend(_route),
    )
    assert res.ok is True and res.stop_reason == "completed", res.detail


def _assert_scenario4_immutability(root: Path) -> None:
    world = _build_replay_world(root, max_rounds=3)
    assert world.contract.memory_worktree is not None
    mem_wt = world.contract.memory_worktree
    sc_path = mem_wt / _NOTE_ONLY_SIDECAR
    orig_bytes = sc_path.read_bytes()
    orig_digest = hashlib.sha256(orig_bytes).hexdigest()
    orig_canon = card_auth.canonical_text

    def _tampered_canonical(obj: Any) -> str:
        if (
            isinstance(obj, Mapping)
            and isinstance(refs := obj.get("references"), Mapping)
            and isinstance(r1 := refs.get("1"), Mapping)
            and r1.get("note") == "Updated note text."
        ):
            tampered = json.loads(json.dumps(obj))
            tampered["references"]["1"]["targets"][0]["anchor"]["locator"] = {
                "kind": "line_range",
                "start": 1,
                "end": 999,
            }
            return orig_canon(tampered)
        return orig_canon(obj)

    with (
        patch.object(card_auth, "canonical_text", side_effect=_tampered_canonical),
        pytest.raises(card_auth.NoteRevisionRefused) as would_err,
    ):
        card_auth.revise_reference_note(
            card_auth.NoteRevision(
                mem_wt, _NOTE_ONLY_CARD, 1, "Updated note text.", orig_digest, "261210-DM-L1"
            )
        )
    assert would_err.value.code == "targets-would-change"
    assert sc_path.read_bytes() == orig_bytes

    tampered_doc = json.loads(orig_bytes.decode("utf-8"))
    tampered_doc["references"]["1"]["targets"][0]["anchor"]["locator"] = {
        "kind": "line_range",
        "start": 1,
        "end": 77,
    }
    sc_path.write_text(orig_canon(tampered_doc), encoding="utf-8")
    with pytest.raises(card_auth.NoteRevisionRefused) as stale_err:
        card_auth.revise_reference_note(
            card_auth.NoteRevision(
                mem_wt, _NOTE_ONLY_CARD, 1, "Updated note text.", orig_digest, "261210-DM-L1"
            )
        )
    assert stale_err.value.code == "stale-input"
    sc_path.write_bytes(orig_bytes)

    _record_memory_review(
        world,
        _ReviewRecordSpec(
            verdict="block",
            candidate_tree=world.mem_tree,
            verdict_rel="role-reports/reviewer/mem-r1-block.md",
            findings=[
                {
                    "findingId": "M-NOTE",
                    "description": "Revise note [1] only.",
                    "directives": [
                        RepairDirective(
                            action="revise_note",
                            target=_NOTE_ONLY_CARD,
                            refNumbers=(1,),
                            reason="Update note [1] only without editing prose or anchors.",
                        ).model_dump(mode="json")
                    ],
                }
            ],
            limit=3,
        ),
    )
    wake_ans, verdicts = _wake_curator_from_reviewer(world, "Round 1 BLOCK (note-only).")
    assert wake_ans.get("ok") is True and len(verdicts) == 1
    vj, vs = verdicts[0], hashlib.sha256(verdicts[0].read_bytes()).hexdigest()

    def _route_illegal(req: LLMCallRequest, _idx: int) -> dict[str, Any]:
        assert _NOTE_ONLY_CARD in req.user_prompt
        return {
            "items": [
                {
                    "card": _NOTE_ONLY_CARD,
                    "action": "update",
                    "summary": "Illegally attempted prose mutation during note-only scope.",
                    "section_edits": [
                        {
                            "heading": "## Purpose",
                            "operation": "replace",
                            "body": "Mutated prose forbidden in note-only scope [1].",
                        }
                    ],
                    "revise_notes": [{"ref": 1, "note": "Updated note 1."}],
                }
            ]
        }

    res = run_scoped_review_repair(
        replace(world.cfg, out_dir=root / "r2-out"),
        repair_verdict_path=vj,
        expected_verdict_sha256=vs,
        backend=_RoutingReplayBackend(_route_illegal),
    )
    assert res.ok is False
    assert capture_live_tree(mem_wt) == world.mem_tree
    assert (mem_wt / _NOTE_ONLY_CARD).read_bytes() == world.pre_note_only_md
    assert sc_path.read_bytes() == orig_bytes


def test_replay_noop_directive_and_pure_note_only_immutability(tmp_path: Path) -> None:
    """Scenario 4: Already-satisfied directive succeeds cleanly; pure revise_note enforces immutability."""
    with _isolated_services(tmp_path):
        _assert_scenario4_noop(tmp_path / "noop")
        _assert_scenario4_immutability(tmp_path / "immut")
