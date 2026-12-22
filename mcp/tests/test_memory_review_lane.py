"""Product task-document memory reviews keep their own fixed-list sequence."""

from __future__ import annotations

import json
import subprocess
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from typing import Any

import pytest
import test_role_step_up as step_up_support
from _user_settings_guard import user_settings_path_for_write
from agents_remember.application.task_docs import task_doc_steps
from agents_remember.application.task_docs.task_doc_route_review import (
    _enforce_route_review_authority,
    _with_route_review_state,
    candidate_root_for_review,
)
from agents_remember.application.task_docs.task_doc_tools import TaskDocError
from agents_remember.application.task_docs.task_review_step_up import with_review_step_up
from agents_remember.cli import role_launch_preparation
from agents_remember.cli.role_step_up import select_step_up
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.curation_pipeline.contracts import RepairDirective
from agents_remember.models.task_doc import TaskDocResponse
from agents_remember.tasks import TaskDocument, write_task_doc
from agents_remember.tasks.document_refs import ResolvedTaskDocument, TaskDocumentTopology
from agents_remember.tasks.launch_review_read import tolerate_unreadable_review
from agents_remember.tasks.route_review import ReviewFinding, RouteReviewRecord, RouteReviewUnit
from agents_remember.worktrees.review import directives as directives_mod
from agents_remember.worktrees.review_fact_source import _review_fact
from agents_remember.worktrees.review_handover import NO_REGISTERED_HANDOVER
from agents_remember.worktrees.review_history import (
    ReviewHistoryError,
    begin_task_review,
    failed_role_tries,
    record_task_review,
    role_review_state,
)
from agents_remember.worktrees.worktree_contract import WorktreeContract
from pydantic import ValidationError
from test_review_state import _document
from test_task_doc_review_public import _call, _create, _leaf_doc
from test_task_document import _config

launch_world = step_up_support.launch_world


def test_memory_record_answer_uses_curator_lane_without_reopening_passed_code(launch_world) -> None:
    settings_path = user_settings_path_for_write()
    settings = json.loads(settings_path.read_text()) if settings_path.exists() else {}
    settings.setdefault("orchestration", {}).setdefault("roles", {})["curator"] = {
        "model": "gpt-a",
        "stepUp": {"model": "gpt-b", "afterTries": 3},
    }
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps(settings))
    passed_code = {
        "round": 1,
        "pending": False,
        "limit": 5,
        "recordedRounds": [
            {"round": 1, "kind": "code", "findingsRemain": False, "verdictRef": "code-pass.md"}
        ],
    }
    memory = {
        "round": 3,
        "pending": False,
        "limit": 5,
        "baselineFindings": [{"findingId": "M1", "description": "memory is incomplete"}],
        "remainingFindingIds": ["M1"],
        "recordedRounds": [
            {
                "round": number,
                "kind": "memory",
                "findingsRemain": True,
                "verdictRef": f"memory-{number}.md",
            }
            for number in range(1, 4)
        ],
    }
    answer = {
        "ok": True,
        "operation": "task_doc.record_review",
        "reviewKind": "memory",
        "reviewState": deepcopy(passed_code),
        "memoryReviewState": memory,
    }
    result = with_review_step_up(launch_world.config, answer)
    assert "curator seat steps up after 3 tries" in result.get("nextAction", "")
    assert "worker seat steps up" not in result["nextAction"]
    assert result["reviewState"] == passed_code
    world = launch_world
    document = type(world.leaf.document).model_validate(
        {
            **world.leaf.document.model_dump(),
            "reviewState": passed_code,
            "memoryReviewState": memory,
        }
    )
    world.leaf = ResolvedTaskDocument(ref=world.leaf.ref, path=world.leaf.path, document=document)
    write_task_doc(world.leaf.path.parent, document)
    defaults = {
        "role": "curator",
        "agent": "codex",
        "model": "gpt-a",
        "stepUp": {"model": "gpt-b", "afterTries": 3},
    }
    world.replace(
        role_launch_preparation, "_role_defaults", return_value=(defaults, ("codex", "eve"))
    )
    request = world.request("curator")
    _, started = world.dispatch(request)
    assert started["sessionOptions"]["model"] == "gpt-b"
    material = json.loads(
        Path(world.receipt(request)["report"]["path"]).with_suffix(".step-up.json").read_text()
    )
    assert material["lastVerdict"] == "memory-3.md"
    assert material["remainingFindingIds"] == ["M1"]
    reread = TaskDocumentTopology(world.config.coordination_root).resolve(world.leaf.ref).document
    assert reread.reviewState == document.reviewState
    assert reread.memoryReviewState == document.memoryReviewState


def _tree_oid(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_memory_baseline_after_code_pass_is_independent_and_persisted(tmp_path: Path) -> None:
    bare_dir = tmp_path / "bare"
    bare_dir.mkdir()
    bare_config = _config(bare_dir)
    _create(bare_config)
    _call(bare_config, "record_review", review={"verdict": "pass", "findings": []})
    _call(bare_config, "begin_review", review={"reviewKind": "memory"})
    # Without a memory repo / candidateTree, blocking memory findings are refused fail-closed.
    with pytest.raises(TaskDocError, match="review-directives-invalid"):
        _call(
            bare_config,
            "record_review",
            review={
                "reviewKind": "memory",
                "verdict": "block",
                "findings": [
                    {
                        "findingId": "M1",
                        "description": "Memory obligation missing.",
                        "directives": [{"action": "edit_card", "target": "onboarding/app.py.md"}],
                    }
                ],
            },
        )
    # Passing memory round without memory_root records candidateIdentity=None and blocks recheck.
    bare_pass = _call(
        bare_config,
        "record_review",
        review={"reviewKind": "memory", "verdict": "pass", "findings": []},
    )
    assert bare_pass["memoryReviewState"]["candidateIdentity"] is None
    with pytest.raises(TaskDocError, match="review-candidate-changed"):
        _call(
            bare_config,
            "record_review",
            review={"reviewKind": "memory", "verdict": "pass", "remainingFindingIds": []},
        )

    bound_dir = tmp_path / "bound"
    bound_dir.mkdir()
    config, memory = _memory_config(bound_dir)
    _create(config)
    code = _call(config, "record_review", review={"verdict": "pass", "findings": []})["reviewState"]
    begun = _call(config, "begin_review", review={"reviewKind": "memory"})
    assert begun["reviewKind"] == "memory"
    assert begun["memoryReviewState"]["round"] == 1
    assert begun["memoryReviewState"]["pending"] is True
    assert begun["reviewState"] == code
    verdict_file = (
        config.coordination_root / "tasks/agents-remember/review-api/notes/reports/memory-first.md"
    )
    verdict_file.parent.mkdir(parents=True, exist_ok=True)
    verdict_file.write_text("# Memory verdict\n", encoding="utf-8")
    tree = _tree_oid(memory)
    recorded = _call(
        config,
        "record_review",
        review={
            "reviewKind": "memory",
            "verdict": "block",
            "candidateTree": tree,
            "findings": [
                {
                    "findingId": "M1",
                    "description": "Memory obligation missing.",
                    "directives": [{"action": "edit_card", "target": "onboarding/app.py.md"}],
                }
            ],
            "verdictRef": "notes/reports/memory-first.md",
        },
    )
    assert recorded["reviewState"] == code
    assert recorded["reviewKind"] == "memory"
    state = recorded["memoryReviewState"]
    assert state["remainingFindingIds"] == ["M1"]
    # The round also stores the recorder's and the hand-over's stamps; this server has
    # no binding and no Curator or Consolidator is registered on the leaf.
    rounds = state["recordedRounds"]
    stamps = {"recordedBy", "handedOverBy"}
    assert [{k: v for k, v in row.items() if k not in stamps} for row in rounds] == [
        {
            "round": 1,
            "kind": "memory",
            "findingsRemain": True,
            "verdictRef": "notes/reports/memory-first.md",
            "memoryTree": tree,
            "verdict": "block",
        }
    ]
    assert rounds[0]["recordedBy"]["unknown"]["role"] == (
        "this tool server was not launched for an agent"
    )
    assert rounds[0]["handedOverBy"]["unknown"]["role"] == NO_REGISTERED_HANDOVER
    TaskDocResponse.model_validate(recorded)
    restored = TaskDocument.model_validate_json(_leaf_doc(config).model_dump_json())
    assert restored.reviewState is not None
    assert restored.reviewState.model_dump(mode="json") == code
    assert restored.memoryReviewState is not None
    assert restored.memoryReviewState.model_dump(mode="json") == state
    assert failed_role_tries(restored, "curator") == 1
    assert failed_role_tries(restored, "worker") == 0


def _memory_config(tmp_path: Path) -> tuple[McpRuntimeConfig, Path]:
    config = _config(tmp_path)
    memory = tmp_path / "memory-candidate"
    subprocess.run(
        ["git", "clone", "--quiet", str(config.repositories["agents-remember"].path), str(memory)],
        check=True,
        capture_output=True,
    )
    repository = replace(config.repositories["agents-remember"], memory_root=memory)
    return replace(config, repositories={"agents-remember": repository}), memory


def test_memory_record_only_binds_memory_bytes_not_code_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The product stamps every recorded round with the wall clock at second resolution
    # (``task_doc_steps``), so two calls that straddle a second boundary differ in
    # ``recordedBy.at`` alone: the same bytes passed or failed by the second they ran in.
    # Freezing the stamp keeps this test's equality claim about the round, not about when it ran.
    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> _FrozenDatetime:  # noqa: ARG003
            return frozen

    # The one instant the product's stamps are pinned to. It is built as the subclass so the
    # override's declared return type is true; the instant and the behaviour are unchanged.
    frozen = _FrozenDatetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

    monkeypatch.setattr(task_doc_steps, "datetime", _FrozenDatetime)
    config, memory = _memory_config(tmp_path)
    _create(config)
    code = _call(config, "record_review", review={"verdict": "pass"})["reviewState"]
    mem_tree = _tree_oid(memory)
    first = _call(
        config,
        "record_review",
        review={
            "reviewKind": "memory",
            "verdict": "block",
            "candidateTree": mem_tree,
            "findings": [
                {
                    "findingId": "M1",
                    "description": "Memory repair needed.",
                    "directives": [{"action": "edit_card", "target": "onboarding/app.py.md"}],
                }
            ],
        },
    )
    (config.repositories["agents-remember"].path / "base.txt").write_text("code changed\n")
    checked = _call(
        config,
        "record_review",
        review={
            "reviewKind": "memory",
            "verdict": "block",
            "candidateTree": mem_tree,
            "remainingFindingIds": ["M1"],
        },
    )
    assert checked["memoryReviewState"] == first["memoryReviewState"]
    (memory / "memory.json").write_text('{"candidate": "changed"}\n')
    with pytest.raises(TaskDocError, match="review-candidate-changed"):
        _call(
            config,
            "record_review",
            review={"reviewKind": "memory", "verdict": "pass", "remainingFindingIds": []},
        )
    begun = _call(config, "begin_review", review={"reviewKind": "memory"})
    assert begun["memoryReviewState"]["round"] == 2
    passed = _call(
        config,
        "record_review",
        review={"reviewKind": "memory", "verdict": "pass", "remainingFindingIds": []},
    )
    assert (
        passed["memoryReviewState"]["candidateIdentity"]
        != first["memoryReviewState"]["candidateIdentity"]
    )
    assert passed["reviewState"] == code
    assert failed_role_tries(_leaf_doc(config), "curator") == 1


def _register_curator(holder: Path, request_id: str, *, name: str = "curator.json") -> Path:
    receipt = holder / name
    receipt.write_text(
        json.dumps(
            {
                "schema": "ar-role-execution/v1",
                "requestId": request_id,
                "role": "curator",
                "status": "running",
                "selection": {
                    "taskDocumentRef": {
                        "repository": "agents-remember",
                        "path": "review-api/review_api.json",
                    }
                },
                "agent": {"id": "codex", "model": request_id.lower(), "effort": "xhigh"},
            }
        ),
        encoding="utf-8",
    )
    return receipt


def _replace_curator(holder: Path, receipt: Path) -> None:
    (holder / "history").mkdir()
    receipt.rename(holder / "history" / "01KORIGINAL.json")
    _register_curator(holder, "01KREPLACEMENT")


def _retire_curator(_holder: Path, receipt: Path) -> None:
    receipt.write_text(receipt.read_text().replace('"running"', '"stopped"'), encoding="utf-8")


def _add_second_curator(holder: Path, _receipt: Path) -> None:
    _register_curator(holder, "01KSECOND", name="curator-second.json")


@pytest.mark.parametrize(
    ("between", "new_round", "seat"),
    [
        (None, False, "01KORIGINAL"),
        (_replace_curator, False, "01KORIGINAL"),
        (_retire_curator, False, "01KORIGINAL"),
        (_add_second_curator, False, "01KORIGINAL"),
        (_replace_curator, True, "01KREPLACEMENT"),
    ],
    ids=["unchanged", "replaced", "retired", "two-registered", "replaced-then-new-round"],
)
def test_a_record_only_correction_keeps_the_hand_over_stamped_when_the_round_was_recorded(
    tmp_path: Path, between: Any, new_round: bool, seat: str
) -> None:
    """A passed memory round names the Curator registered when it was recorded; correcting its
    record (here its verdict reference) after the seats changed renews the recorder only.

    Catches the correction stamping whoever is registered at that later moment, in the stored
    round and in the fact closeout builds from it. A new round takes the seat registered then.
    """

    config, memory = _memory_config(tmp_path)
    _create(config)
    folder = config.coordination_root / "tasks/agents-remember/review-api"
    holder = folder / "notes/reports/paseo-native-executions"
    holder.mkdir(parents=True)
    receipt = _register_curator(holder, "01KORIGINAL")
    reports = folder / "notes/reports"
    for name in ("a.md", "b.md"):
        (reports / name).write_text(f"# {name}\n", encoding="utf-8")
    tree = subprocess.run(
        ["git", "-C", str(memory), "write-tree"], check=True, text=True, capture_output=True
    ).stdout.strip()
    memory_review = {"reviewKind": "memory", "verdict": "pass", "candidateTree": tree}
    _call(config, "begin_review", review={"reviewKind": "memory"})
    first = _call(
        config,
        "record_review",
        review={**memory_review, "findings": [], "verdictRef": "notes/reports/a.md"},
    )["memoryReviewState"]["recordedRounds"][0]["handedOverBy"]
    if between is not None:
        between(holder, receipt)
    if new_round:
        _call(config, "begin_review", review={"reviewKind": "memory"})
    review: dict[str, object] = {
        **memory_review,
        "remainingFindingIds": [],
        "verdictRef": "notes/reports/b.md",
    }
    rounds = _call(config, "record_review", review=review)["memoryReviewState"]["recordedRounds"]

    stored = rounds[-1]
    assert (len(rounds), stored["verdictRef"]) == (2 if new_round else 1, "notes/reports/b.md")
    assert stored["handedOverBy"]["seat"] == seat
    if not new_round:
        assert stored["handedOverBy"] == first
    fact = _review_fact(folder / "review_api.json", tree, lambda: "2026-11-20T08:45:00+01:00")
    assert fact is not None
    assert fact.handed_over_by.to_document() == stored["handedOverBy"]


def test_a_round_turned_to_block_and_back_keeps_its_hand_over_and_other_memory_needs_a_round(
    tmp_path: Path,
) -> None:
    """The hand-over belongs to the round's tree: correcting the same round from PASS to BLOCK
    and back after the Curator was replaced keeps the stamp of its first recording; a memory
    that changed cannot be recorded into that round at all, so a new round stamps anew.

    Catches a correction to BLOCK or back to PASS renewing the stamp, and a changed tree
    slipping into a round recorded for another one.
    """

    config, memory = _memory_config(tmp_path)
    _create(config)
    holder = (
        config.coordination_root
        / "tasks/agents-remember/review-api/notes/reports"
        / "paseo-native-executions"
    )
    holder.mkdir(parents=True)
    receipt = _register_curator(holder, "01KORIGINAL")
    reports = config.coordination_root / "tasks/agents-remember/review-api/notes/reports"
    for name in ("a.md", "b.md", "c.md", "d.md"):
        (reports / name).write_text(f"# {name}\n", encoding="utf-8")
    tree = subprocess.run(
        ["git", "-C", str(memory), "write-tree"], check=True, text=True, capture_output=True
    ).stdout.strip()
    base = {"reviewKind": "memory", "candidateTree": tree, "remainingFindingIds": []}
    first = {"reviewKind": "memory", "candidateTree": tree, "findings": [], "verdict": "pass"}
    _call(config, "begin_review", review={"reviewKind": "memory"})
    _call(config, "record_review", review={**first, "verdictRef": "notes/reports/a.md"})
    _replace_curator(holder, receipt)

    def stored() -> list[tuple[str | None, str]]:
        state = _leaf_doc(config).memoryReviewState
        assert state is not None
        return [(one.verdict, (one.handedOverBy or {})["seat"]) for one in state.recordedRounds]

    _call(
        config,
        "record_review",
        review={**base, "verdict": "block", "verdictRef": "notes/reports/b.md"},
    )
    assert stored() == [("block", "01KORIGINAL")]
    _call(
        config,
        "record_review",
        review={**base, "verdict": "pass", "verdictRef": "notes/reports/c.md"},
    )
    assert stored() == [("pass", "01KORIGINAL")]
    (memory / "memory.json").write_text('{"candidate": "changed"}\n')
    with pytest.raises(TaskDocError, match="review-candidate-changed"):
        _call(
            config,
            "record_review",
            review={**base, "verdict": "pass", "verdictRef": "notes/reports/d.md"},
        )
    assert stored() == [("pass", "01KORIGINAL")]


def test_memory_lane_strict_reader_and_launch_only_diagnostic_preserve_raw_state() -> None:
    raw = _document().model_dump(mode="json", exclude_none=True)
    raw["memoryReviewState"] = {
        "round": 1,
        "pending": False,
        "recordedRounds": [{"round": 1, "kind": "code", "findingsRemain": True}],
    }
    with pytest.raises(ValidationError, match="memoryReviewState"):
        TaskDocument.model_validate(raw)
    with tolerate_unreadable_review():
        diagnostic = TaskDocument.model_validate(raw)
    assert diagnostic.review_read_error is not None
    assert "memoryReviewState" in diagnostic.review_read_error
    assert failed_role_tries(diagnostic, "curator") is None
    assert diagnostic.model_dump(mode="json", exclude_none=True) == raw
    assert "memoryReviewState" not in diagnostic.model_dump(exclude={"memoryReviewState"})
    with pytest.raises(ReviewHistoryError, match="review-state-unreadable"):
        begin_task_review(diagnostic, {"reviewKind": "memory"})
    with pytest.raises(ReviewHistoryError, match="review-state-unreadable"):
        record_task_review(diagnostic, {"reviewKind": "memory", "verdict": "pass"})
    with tolerate_unreadable_review(), pytest.raises(ValidationError):
        TaskDocument.model_validate({**raw, "kind": "invented"})


def test_memory_lane_cannot_be_authored_or_erased_by_generic_task_mutations() -> None:
    original = _document()
    raw = original.model_dump(mode="json")
    raw["memoryReviewState"] = {"round": 1, "pending": True}
    candidate = TaskDocument.model_validate(raw)
    for operation, before, after in (
        ("create", None, candidate),
        ("replace", original, candidate),
        ("replace", candidate, original),
    ):
        with pytest.raises(TaskDocError, match="memory-review state"):
            _enforce_route_review_authority(operation, before, after)
    _enforce_route_review_authority("replace", candidate, candidate)


def test_memory_candidate_authority_uses_contract_or_configured_fallback_only(
    tmp_path: Path,
) -> None:
    code = tmp_path / "code"
    memory = tmp_path / "memory"
    fallback = tmp_path / "configured-memory"
    contract = WorktreeContract(
        task_id="fixture",
        task_name="fixture",
        repo_name="fixture",
        workflow_kind="light-task",
        memory_mode="external",
        coordination_root=tmp_path,
        task_root=tmp_path / "task",
        contract_path=tmp_path / "contract.md",
        task_artifact=tmp_path / "task.json",
        worktree_group=tmp_path,
        code_repo_path=code,
        code_source_branch="main",
        code_work_branch="fixture",
        code_base_commit="",
        code_worktree=code,
        memory_worktree=memory,
    )
    assert (
        candidate_root_for_review(contract, code, review_kind="memory", memory_root=fallback)
        == memory
    )
    assert (
        candidate_root_for_review(
            replace(contract, memory_worktree=None),
            code,
            review_kind="memory",
            memory_root=fallback,
        )
        == fallback
    )
    assert candidate_root_for_review(None, code, review_kind="memory") is None
    _assert_typed_directives_and_producer_checks(tmp_path)


def _git_memory_candidate(root: Path) -> tuple[Path, str]:
    mem = root / "directive-memory"
    (mem / "onboarding" / "pkg").mkdir(parents=True)
    (mem / "knowledge" / "history").mkdir(parents=True)
    (mem / "onboarding" / "pkg" / "app.py.md").write_text("# App\n", encoding="utf-8")
    (mem / "onboarding" / "pkg" / "app.py.json").write_text(
        json.dumps(
            {
                "schema": "ar-onboarding-file/v1",
                "path": "pkg/app.py",
                "references": {
                    "1": {"note": "one", "targets": []},
                    "2": {"note": "two", "targets": []},
                },
                "realizes": [],
            }
        ),
        encoding="utf-8",
    )
    (mem / "knowledge" / "history" / "261112-BUG-L107.json").write_text(
        json.dumps({"rows": [{"id": "ROW-01JABC"}]}),
        encoding="utf-8",
    )
    for args in (
        ["init", "-q"],
        ["config", "user.email", "test@example.invalid"],
        ["config", "user.name", "Test"],
        ["add", "-A"],
        ["commit", "-q", "-m", "fixture"],
    ):
        subprocess.run(["git", "-C", str(mem), *args], check=True)
    tree = subprocess.run(
        ["git", "-C", str(mem), "rev-parse", "HEAD^{tree}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return mem, tree


def _assert_typed_directives_and_producer_checks(tmp_path: Path) -> None:
    mem, tree = _git_memory_candidate(tmp_path)
    started = begin_task_review(_document(), {"reviewKind": "memory"})

    def _record_block(directives: Any) -> Any:
        finding: dict[str, Any] = {
            "findingId": "M1",
            "description": "Fix card onboarding/pkg/app.py.md",
        }
        if directives is not None:
            finding["directives"] = directives
        return record_task_review(
            started,
            {
                "reviewKind": "memory",
                "verdict": "block",
                "candidateTree": tree,
                "verdictRef": "notes/reports/mem-r1.md",
                "findings": [finding],
            },
            memory_root=mem,
        )

    for bad in (
        None,
        [],
        [{"action": "edit_card", "target": "app.py.md"}],
        [{"action": "edit_card", "target": "onboarding/../app.py.md"}],
        [{"action": "delete_card", "target": "onboarding/pkg/missing.py.md"}],
        [{"action": "revise_note", "target": "onboarding/pkg/app.py.md"}],
        [{"action": "revise_note", "target": "onboarding/pkg/app.py.md", "refNumbers": [99]}],
        [{"action": "edit_card", "target": "onboarding/pkg/app.py.md", "refNumbers": [1]}],
        [{"action": "update_record", "target": "BAD-01JABC"}],
        [{"action": "rejudge_invariant", "target": "DEC-01JABC"}],
        [{"action": "update_history", "target": "ROW-999999"}],
        [{"action": "update_history", "target": "unknown:pkg/app.py"}],
        [{"action": "refresh_route_index", "target": "overview.index.json"}],
    ):
        with pytest.raises(ReviewHistoryError):
            _record_block(bad)

    all_seven = [
        {"action": "edit_card", "target": "onboarding/pkg/app.py.md", "reason": "sync body"},
        {"action": "delete_card", "target": "onboarding/pkg/app.py.md"},
        {"action": "revise_note", "target": "onboarding/pkg/app.py.md", "refNumbers": [1, 2]},
        {"action": "update_record", "target": "DEC-01JABC"},
        {"action": "rejudge_invariant", "target": "INV-01JABC"},
        {"action": "update_history", "target": "ROW-01JABC"},
        {"action": "update_history", "target": "onboarding:pkg/app.py"},
        {"action": "refresh_route_index", "target": "*"},
        {"action": "refresh_route_index", "target": "onboarding/pkg/overview.index.json"},
    ]
    blocked = _record_block(all_seven)
    assert blocked.memoryReviewState is not None
    saved = blocked.memoryReviewState.baselineFindings[0].directives
    assert saved is not None and len(saved) == len(all_seven)
    assert isinstance(saved[0], RepairDirective)

    _assert_directive_tree_binding_and_scaling(tmp_path, mem, tree, started, blocked)

    # Historical persisted task JSON with omitted directives remains readable without mutating shape.
    historical_raw = blocked.model_dump(mode="json", exclude_none=True)
    historical_raw["memoryReviewState"]["baselineFindings"][0].pop("directives")
    restored = TaskDocument.model_validate(historical_raw)
    assert restored.memoryReviewState is not None
    assert restored.memoryReviewState.baselineFindings[0].directives is None
    assert (
        "directives"
        not in restored.model_dump(mode="json", exclude_none=True)["memoryReviewState"][
            "baselineFindings"
        ][0]
    )

    # producerChecksConfirmed is accepted on code rounds and refused on memory rounds.
    code_started = begin_task_review(_document(), {"reviewKind": "code"})
    code_passed = record_task_review(
        code_started,
        {
            "reviewKind": "code",
            "verdict": "pass",
            "verdictRef": "notes/reports/code-pass.md",
            "producerChecksConfirmed": True,
        },
    )
    assert code_passed.reviewState is not None
    assert code_passed.reviewState.recordedRounds[-1].producerChecksConfirmed is True
    with pytest.raises(ReviewHistoryError, match="producerChecksConfirmed"):
        record_task_review(
            started,
            {
                "reviewKind": "memory",
                "verdict": "pass",
                "candidateTree": tree,
                "verdictRef": "notes/reports/mem-pass.md",
                "producerChecksConfirmed": True,
            },
            memory_root=mem,
        )


def _assert_directive_tree_binding_and_scaling(
    tmp_path: Path,
    mem: Path,
    tree: str,
    started: TaskDocument,
    blocked: TaskDocument,
) -> None:
    def record_block(directives: Any) -> Any:
        return record_task_review(
            started,
            {
                "reviewKind": "memory",
                "verdict": "block",
                "candidateTree": tree,
                "verdictRef": "notes/reports/mem-r1.md",
                "findings": [
                    {
                        "findingId": "M1",
                        "description": "Fix card onboarding/pkg/app.py.md",
                        "directives": directives,
                    }
                ],
            },
            memory_root=mem,
        )

    grammar_only = [
        {"action": "edit_card", "target": "onboarding/pkg/app.py.md"},
        {"action": "refresh_route_index", "target": "*"},
    ]
    for bad_tree, bad_root in ((None, mem), ("a" * 40, mem), (tree, None)):
        for one in grammar_only:
            payload: dict[str, Any] = {
                "reviewKind": "memory",
                "verdict": "block",
                "verdictRef": "notes/reports/mem-r1.md",
                "findings": [
                    {"findingId": "M1", "description": "Bound tree check", "directives": [one]}
                ],
            }
            if bad_tree is not None:
                payload["candidateTree"] = bad_tree
            with pytest.raises(ReviewHistoryError) as err:
                record_task_review(started, payload, memory_root=bad_root)
            assert err.value.status == "review-directives-invalid"

    for bad_dir in (
        [{"action": "revise_note", "target": "onboarding/pkg/app.py.md", "refNumbers": ["1"]}],
        [{"action": "revise_note", "target": "onboarding/pkg/app.py.md", "refNumbers": [1.0]}],
        [{"action": "revise_note", "target": "onboarding/pkg/app.py.md", "refNumbers": [True]}],
        [{"action": "edit_card", "target": " onboarding/pkg/app.py.md "}],
    ):
        with pytest.raises(ReviewHistoryError):
            record_block(bad_dir)

    for reason in ("", "   ", "x" * 5000):
        res = record_block(
            [{"action": "edit_card", "target": "onboarding/pkg/app.py.md", "reason": reason}]
        )
        assert res.memoryReviewState is not None
        got = res.memoryReviewState.baselineFindings[0].directives
        assert got is not None and got[0].reason == reason

    commit_oid = subprocess.run(
        ["git", "-C", str(mem), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert commit_oid != tree
    with pytest.raises(ReviewHistoryError, match="must be a git tree object") as commit_err:
        record_task_review(
            started,
            {
                "reviewKind": "memory",
                "verdict": "block",
                "candidateTree": commit_oid,
                "verdictRef": "notes/reports/mem-commit-oid.md",
                "findings": [
                    {
                        "findingId": "M1",
                        "description": "Commit OID must not be accepted as tree.",
                        "directives": [
                            {"action": "edit_card", "target": "onboarding/pkg/app.py.md"}
                        ],
                    }
                ],
            },
            memory_root=mem,
        )
    assert commit_err.value.status == "review-directives-invalid"

    amend_base: dict[str, Any] = {
        "reviewKind": "memory",
        "verdict": "block",
        "verdictRef": "notes/reports/mem-amend.md",
        "addedFindings": [
            {
                "findingId": "M2",
                "description": "Amendment needs explicit tree.",
                "route": "curator",
                "directives": [{"action": "edit_card", "target": "onboarding/pkg/app.py.md"}],
            }
        ],
    }
    for bad_amend in (amend_base, {**amend_base, "candidateTree": commit_oid}):
        with pytest.raises(ReviewHistoryError) as amend_err:
            record_task_review(blocked, bad_amend, memory_root=mem)
        assert amend_err.value.status == "review-directives-invalid"
    amended = record_task_review(blocked, {**amend_base, "candidateTree": tree}, memory_root=mem)
    assert amended.memoryReviewState is not None
    assert "M2" in amended.memoryReviewState.remainingFindingIds
    _assert_sidecar_decode_scaling(tmp_path)


def _assert_sidecar_decode_scaling(tmp_path: Path) -> None:
    big_mem = tmp_path / "directive-scaling-memory"
    (big_mem / "onboarding" / "pkg").mkdir(parents=True)
    (big_mem / "onboarding" / "pkg" / "big.py.md").write_text("# Big\n", encoding="utf-8")
    (big_mem / "onboarding" / "pkg" / "big.py.json").write_text(
        json.dumps(
            {
                "schema": "ar-onboarding-file/v1",
                "path": "pkg/big.py",
                "references": {str(i): {"note": f"ref {i}", "targets": []} for i in range(1, 101)},
                "realizes": [],
            }
        ),
        encoding="utf-8",
    )
    for args in (
        ["init", "-q"],
        ["config", "user.email", "test@example.invalid"],
        ["config", "user.name", "Test"],
        ["add", "-A"],
        ["commit", "-q", "-m", "fixture"],
    ):
        subprocess.run(["git", "-C", str(big_mem), *args], check=True)
    big_tree = _tree_oid(big_mem)
    real_parse = directives_mod.parse_json
    for n in (10, 100):
        decode_calls = 0

        def _counting_parse(text: str) -> Any:
            nonlocal decode_calls
            decode_calls += 1
            return real_parse(text)

        findings = [
            ReviewFinding(
                findingId=f"S{i}",
                description=f"Revise ref {i}",
                directives=(
                    RepairDirective(
                        action="revise_note",
                        target="onboarding/pkg/big.py.md",
                        refNumbers=(i,),
                    ),
                ),
            )
            for i in range(1, n + 1)
        ]
        directives_mod.parse_json = _counting_parse
        try:
            directives_mod.validate_memory_block_directives(
                findings, candidate_tree=big_tree, memory_root=big_mem
            )
        finally:
            directives_mod.parse_json = real_parse
        assert decode_calls == 1, f"expected 1 sidecar decode for n={n}, got {decode_calls}"


def test_memory_kind_cannot_publish_code_route_evidence() -> None:
    review = RouteReviewRecord(
        candidateTree="ab" * 20,
        verdict="pass",
        verdictRef="reports/code.md",
        reviewedAt="fixture",
        routes=[RouteReviewUnit(route="code", verdict="pass", evidenceRef="reports/code.md")],
    )
    with pytest.raises(TaskDocError, match=r"record_review.*reviewKind=memory"):
        _with_route_review_state(_document(), {"reviewKind": "memory", "verdict": "pass"}, review)


def test_product_memory_threshold_own_limits_approval_and_shrinking_list(tmp_path: Path) -> None:
    settings = user_settings_path_for_write()
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(
        json.dumps(
            {
                "orchestration": {
                    "loops": {"defaults": {"maxRounds": 2}},
                    "roles": {
                        "curator": {"model": "base", "stepUp": {"model": "larger", "afterTries": 2}}
                    },
                }
            }
        )
    )
    config, memory = _memory_config(tmp_path)
    _create(config)
    _call(config, "record_review", review={"verdict": "pass"})
    _call(config, "begin_review", review={})
    code = _call(config, "record_review", review={"verdict": "pass", "remainingFindingIds": []})[
        "reviewState"
    ]
    _call(config, "begin_review", review={"reviewKind": "memory"})
    first = _call(
        config,
        "record_review",
        review={
            "reviewKind": "memory",
            "verdict": "block",
            "candidateTree": _tree_oid(memory),
            "findings": [
                {
                    "findingId": "M1",
                    "description": "First memory issue.",
                    "directives": [{"action": "edit_card", "target": "onboarding/app.py.md"}],
                },
                {
                    "findingId": "M2",
                    "description": "Second memory issue.",
                    "directives": [{"action": "refresh_route_index", "target": "*"}],
                },
            ],
        },
    )
    defaults = {
        "role": "curator",
        "agent": "codex",
        "model": "base",
        "stepUp": {"model": "larger", "afterTries": 2},
    }
    assert select_step_up(defaults, _leaf_doc(config))["model"] == "base"
    begun = _call(config, "begin_review", review={"reviewKind": "memory"})
    assert begun["memoryReviewState"]["round"] == 2
    for invalid in (
        {"findings": [{"findingId": "M3", "description": "New finding."}]},
        {"remainingFindingIds": ["M3"]},
    ):
        with pytest.raises(TaskDocError):
            _call(
                config,
                "record_review",
                review={"reviewKind": "memory", "verdict": "block", **invalid},
            )
    second = _call(
        config,
        "record_review",
        review={"reviewKind": "memory", "verdict": "block", "remainingFindingIds": ["M2"]},
    )
    restored = TaskDocument.model_validate_json(_leaf_doc(config).model_dump_json())
    assert failed_role_tries(restored, "curator") == 2
    assert failed_role_tries(restored, "worker") == 0
    assert select_step_up(defaults, restored)["model"] == "larger"
    assert "curator seat steps up after 2 tries" in second["nextAction"]
    assert (
        second["memoryReviewState"]["baselineFindings"]
        == first["memoryReviewState"]["baselineFindings"]
    )
    for kind in ("code", "memory"):
        with pytest.raises(TaskDocError, match="count=2, limit=2"):
            _call(config, "begin_review", review={"reviewKind": kind})
    third = _call(
        config,
        "begin_review",
        review={
            "reviewKind": "memory",
            "approval": {"by": "architect", "text": "One further verification."},
            "additionalRounds": 1,
        },
    )
    assert third["memoryReviewState"]["limit"] == 3
    assert third["memoryReviewState"]["approval"] == {
        "by": "architect",
        "text": "One further verification.",
    }
    assert third["reviewState"] == code
    with pytest.raises(TaskDocError, match="subset"):
        _call(
            config,
            "record_review",
            review={
                "reviewKind": "memory",
                "verdict": "block",
                "remainingFindingIds": ["M1", "M2"],
            },
        )
    passed = _call(
        config,
        "record_review",
        review={"reviewKind": "memory", "verdict": "pass", "remainingFindingIds": []},
    )
    assert passed["reviewState"] == code
    assert passed["memoryReviewState"]["remainingFindingIds"] == []
    assert len(passed["memoryReviewState"]["recordedRounds"]) == 3
    with pytest.raises(TaskDocError, match="count=2, limit=2"):
        _call(config, "begin_review", review={})


def test_legacy_mixed_code_records_are_not_migrated_into_curator_count() -> None:
    raw = _document().model_dump(mode="json", exclude_none=True)
    raw["reviewState"] = {
        "round": 1,
        "pending": False,
        "recordedRounds": [{"round": 1, "kind": "memory", "findingsRemain": True}],
    }
    restored = TaskDocument.model_validate(raw)
    assert restored.memoryReviewState is None
    assert role_review_state(restored, "curator") is None
    assert role_review_state(restored, "worker") == restored.reviewState
    assert role_review_state(restored, "reviewer") is None
    assert failed_role_tries(restored, "curator") == 0
    assert restored.reviewState is not None
    assert restored.model_dump(mode="json", exclude_none=True)[
        "reviewState"
    ] == restored.reviewState.model_dump(mode="json", exclude_none=True)
    assert "memoryReviewState" not in restored.model_dump(mode="json", exclude_none=True)


def test_invalid_kinds_and_incomplete_memory_count_fail_closed() -> None:
    for invalid in ("Memory", "other", None, [], {}):
        for operation in (begin_task_review, record_task_review):
            with pytest.raises(ReviewHistoryError, match="reviewKind must be code or memory"):
                operation(_document(), {"reviewKind": invalid, "verdict": "pass"})
    raw = _document().model_dump(mode="json", exclude_none=True)
    raw["memoryReviewState"] = {"round": 2, "pending": False, "recordedRounds": []}
    unreadable_count = TaskDocument.model_validate(raw)
    assert failed_role_tries(unreadable_count, "curator") is None
    defaults = {"role": "curator", "model": "base", "stepUp": {"model": "larger", "afterTries": 1}}
    assert select_step_up(defaults, unreadable_count)["model"] == "base"
