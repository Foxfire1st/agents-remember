"""Shared fixtures and routing backend for Curator <-> Reviewer replay integration tests.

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
from agents_remember.application.curation_pipeline.ar_bridge import InProcessARBridge
from agents_remember.application.curation_pipeline.config import PipelineConfig
from agents_remember.application.curation_pipeline.draft import (
    HandoffDraft,
    ProvenanceItem,
    ProvenanceLedger,
)
from agents_remember.application.curation_pipeline.post_mqc_checkpoint import (
    CheckpointBuildInputs,
    build_post_mqc_checkpoint,
    capture_live_tree,
    write_post_mqc_checkpoint,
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
    begin_task_review,
    record_task_review,
)
from agents_remember.worktrees.services import reset_worktree_services
from agents_remember.worktrees.worktree_contract import WorktreeContract, write_contract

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
    cur_id: str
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
    cur_id, rev_id, mgr_id = seed.cur_id, str(uuid.uuid4()), str(uuid.uuid4())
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
    req_id, cur_id = uuid.uuid4(), str(uuid.uuid4())
    cfg = replace(cfg, receipt_request_id=str(req_id), receipt_agent_id=cur_id)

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
            receipt_request_id=str(req_id),
            receipt_agent_id=cur_id,
        )
    )
    ckpt_dir = pipeline_scratch_dir(contract.worktree_group, req_id, 1)
    ckpt_path = write_post_mqc_checkpoint(ckpt_dir, ckpt)
    seats = _seed_seat_receipts(
        config, task_ref, contract, _SeatSeed(req_id, cur_id, code_tree, mem_tree, ckpt_path, root)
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
