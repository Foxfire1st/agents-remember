from __future__ import annotations

import json
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import anyio
import pytest
from _user_settings_guard import user_settings_path_for_write
from agents_remember.application.task_docs import task_doc_route_review as tools
from agents_remember.application.task_docs import task_review_step_up
from agents_remember.application.task_docs.task_doc_response import review_state_payload
from agents_remember.application.task_docs.task_doc_route_review import (
    _with_route_review_state,
    review_settings_limit,
)
from agents_remember.application.task_docs.task_doc_tools import (
    TaskDocEdit,
    TaskDocError,
    TaskDocTarget,
    task_doc_tool,
)
from agents_remember.application.tool_answer_log import tool_call_context
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.mcp.registration.tasks import register_task_tools
from agents_remember.models.task_doc import TaskDocResponse
from agents_remember.tasks import TaskDocument, read_task_doc, write_task_doc
from agents_remember.worktrees.candidate_identity import resolve_candidate_identity
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult
from test_task_document import _config

from mcp import Client


def _target() -> TaskDocTarget:
    return TaskDocTarget(repo_id="agents-remember", task_name="review-api", slug="review_api")


def _create(config: McpRuntimeConfig) -> dict[str, Any]:
    # The review API is exercised on a leaf, so the task root needs its master: the authoring
    # plane refuses a leaf document whose series has no master document at all.
    write_task_doc(
        config.coordination_root / "tasks" / "agents-remember" / "review-api",
        TaskDocument.model_validate(
            {
                "id": "review-series",
                "slug": "task",
                "title": "Review Series",
                "kind": "master",
                "repo": "agents-remember",
                "type": "Master (Code)",
                "createdAt": "2026-01-01T00:00",
                "sections": [{"kind": "subTasks", "heading": "Sub-tasks"}],
            }
        ),
    )
    return task_doc_tool(
        config,
        TaskDocTarget(repo_id="agents-remember", task_name="review-api"),
        operation="create",
        edit=TaskDocEdit(
            fields={
                "id": "review-api",
                "slug": "review_api",
                "title": "Review API",
                "kind": "subTask",
                "repo": "agents-remember",
                "type": "Code",
                "createdAt": "2026-01-01T00:00",
            }
        ),
    )


def _call(
    config: McpRuntimeConfig,
    operation: str,
    *,
    review: dict[str, object] | None = None,
    fields: dict[str, object] | None = None,
) -> dict[str, Any]:
    return task_doc_tool(
        config,
        _target(),
        operation=operation,
        edit=TaskDocEdit(review=review, fields=fields),
    )


def _leaf_doc(config: McpRuntimeConfig) -> TaskDocument:
    """The authored leaf document itself: the surviving home of every get fact.

    MIK-R111 rule 2: identity, progress, checklist and recorded review state read
    from the JSON file (and its rendered markdown), never a get answer.
    """
    return read_task_doc(
        config.coordination_root / "tasks" / "agents-remember" / "review-api" / "review_api.json"
    )


def _effective_limit(config: McpRuntimeConfig, stored_additional_rounds: int) -> int:
    """The limit in force: the settings number plus approved extra rounds.

    The same recomputation the begin path applies on every begin
    (``begin_task_review``); the removed get answered this number read-only.
    """
    return review_settings_limit(config.coordination_root) + stored_additional_rounds


@pytest.mark.parametrize(
    ("description", "overflow"),
    [
        pytest.param("Review finding", False, id="ordinary"),
        pytest.param(
            "one two three four five six seven eight nine ten. " * 155, True, id="overflow"
        ),
    ],
)
def test_recorded_review_answer_keeps_settings_warning(
    tmp_path: Path, description: str, overflow: bool
) -> None:
    config = _config(tmp_path)
    _create(config)
    _call(config, "begin_review", review={})
    server = MCPServer("Recorded review")
    register_task_tools(server, config)
    target = _target()
    arguments = {
        "repo_id": target.repo_id,
        "task_name": target.task_name,
        "slug": target.slug,
        "operation": "record_review",
        "review": {
            "verdict": "block",
            "findings": [{"findingId": "A", "description": description}],
        },
    }

    async def invoke() -> CallToolResult:
        async with Client(server, mode="legacy") as client:
            return await client.call_tool("task_doc", arguments)

    with (
        patch.object(
            task_review_step_up, "load_agentic_settings", side_effect=OSError("unreadable")
        ),
        tool_call_context("task_doc", arguments, config=config),
    ):
        result = anyio.run(invoke)

    assert isinstance(result, CallToolResult)
    assert not result.is_error and result.structured_content is not None, result.content
    answer = result.structured_content
    assert answer["ok"] is True and answer["updated"] == "review recorded"
    assert (answer.get("overflow") is True) is overflow
    whole = TaskDocResponse.model_validate_json(Path(answer["log"]).read_text(encoding="utf-8"))
    assert whole.ok and whole.updated == "review recorded"
    assert whole.warning == (
        "The review was recorded, but step-up advice could not read the settings: unreadable"
    )
    assert answer["warning"] == whole.warning
    state = _leaf_doc(config).reviewState
    assert state is not None and state.pending is False
    assert state.remainingFindingIds == ["A"]


def test_public_review_operations_seal_then_shrink_findings(tmp_path: Path) -> None:
    config = _config(tmp_path)
    created = _create(config)
    assert created["reviewState"] == {
        "round": 0,
        "pending": False,
        "baselineFindings": [],
        "remainingFindingIds": [],
    }

    begun = _call(config, "begin_review", review={})
    assert begun["reviewState"]["round"] == 1
    assert begun["reviewState"]["pending"] is True
    resumed = _call(config, "begin_review", review={})
    assert resumed["reviewState"] == begun["reviewState"]

    first = _call(
        config,
        "record_review",
        review={
            "verdict": "block",
            "findings": [
                {"findingId": "A", "description": "first issue"},
                {"findingId": "B", "description": "second issue"},
            ],
        },
    )
    assert first["reviewState"]["pending"] is False
    assert first["reviewState"]["remainingFindingIds"] == ["A", "B"]

    _call(config, "begin_review", review={})
    second = _call(
        config,
        "record_review",
        review={"verdict": "block", "remainingFindingIds": ["B"]},
    )
    assert second["reviewState"]["round"] == 2
    assert second["reviewState"]["baselineFindings"] == first["reviewState"]["baselineFindings"]
    assert second["reviewState"]["remainingFindingIds"] == ["B"]

    _call(config, "begin_review", review={})
    final = _call(
        config,
        "record_review",
        review={"verdict": "pass", "remainingFindingIds": []},
    )
    assert final["reviewState"]["round"] == 3
    assert final["reviewState"]["remainingFindingIds"] == []


def test_public_review_api_records_without_begin_and_replace_can_set_state(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    _create(config)

    # record_review no longer requires a prior begin_review; the first result is the
    # baseline and state is derived from the review records, not gated by them.
    direct = _call(config, "record_review", review={"verdict": "pass", "findings": []})
    assert direct["reviewState"]["round"] == 1
    assert direct["reviewState"]["pending"] is False

    _call(config, "begin_review", review={})
    replaced = _call(
        config,
        "replace",
        fields={
            "id": "review-api",
            "slug": "review_api",
            "title": "Review API changed",
            "kind": "subTask",
            "repo": "agents-remember",
            "type": "Code",
            "createdAt": "2026-01-01T00:00",
        },
    )
    assert replaced["reviewState"]["round"] == 0
    assert replaced["reviewState"]["pending"] is False


def test_successor_cannot_add_a_new_finding(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _create(config)
    _call(config, "begin_review", review={})
    _call(
        config,
        "record_review",
        review={"verdict": "block", "findings": [{"findingId": "A", "description": "issue"}]},
    )
    _call(config, "begin_review", review={})

    with pytest.raises(TaskDocError, match="review-successor-new-findings"):
        _call(
            config,
            "record_review",
            review={
                "verdict": "block",
                "findings": [{"findingId": "B", "description": "new issue"}],
            },
        )


def test_sanctioned_addition_spends_no_round_and_reopens_only_its_point(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _create(config)
    _call(config, "begin_review", review={})
    _call(
        config,
        "record_review",
        review={"verdict": "block", "findings": [{"findingId": "A", "description": "issue"}]},
    )
    _call(config, "begin_review", review={})
    passed = _call(config, "record_review", review={"verdict": "pass", "remainingFindingIds": []})
    assert passed["reviewState"]["remainingFindingIds"] == []
    sealed_before = passed["reviewState"]["baselineFindings"]
    rounds_before = passed["reviewState"]["recordedRounds"]

    # A final check that fails after the pass is a sanctioned route. It amends
    # the recorded verdict without begin_review: no round is spent and no failed
    # Worker try is debited, so the repair is reviewed in the next ordinary round.
    blocked = _call(
        config,
        "record_review",
        review={
            "verdict": "block",
            "addedFindings": [
                {"findingId": "F1", "description": "unit lane failed", "route": "final-check"}
            ],
        },
    )
    state = blocked["reviewState"]
    assert state["round"] == 2
    assert state["pending"] is False
    assert state["recordedRounds"] == rounds_before
    assert [finding["findingId"] for finding in state["baselineFindings"]] == ["A", "F1"]
    assert state["baselineFindings"][:1] == sealed_before
    assert state["remainingFindingIds"] == ["F1"]
    assert state["addedFindingRounds"] == [{"round": 2, "verdictRef": None, "findingIds": ["F1"]}]
    persisted = read_task_doc(
        config.coordination_root / "tasks" / "agents-remember" / "review-api" / "review_api.json"
    )
    assert persisted.reviewState is not None
    assert [(f.findingId, f.route) for f in persisted.reviewState.addedFindings] == [
        ("F1", "final-check")
    ]

    # The repair round counts under the limit and reopens that point only.
    repair = _call(config, "begin_review", review={})
    assert repair["reviewState"]["round"] == 3
    with pytest.raises(TaskDocError, match="review-remaining-invalid"):
        _call(
            config,
            "record_review",
            review={"verdict": "pass", "remainingFindingIds": ["A"]},
        )
    closed = _call(config, "record_review", review={"verdict": "pass", "remainingFindingIds": []})
    assert closed["reviewState"]["remainingFindingIds"] == []
    assert closed["reviewState"]["recordedRounds"][-1]["round"] == 3


def test_each_sanctioned_route_adds_a_finding_and_keeps_the_others_open(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _create(config)
    _call(config, "begin_review", review={})
    _call(
        config,
        "record_review",
        review={"verdict": "block", "findings": [{"findingId": "B1", "description": "baseline"}]},
    )
    _call(config, "begin_review", review={})
    _call(config, "record_review", review={"verdict": "pass", "remainingFindingIds": []})

    curator = _call(
        config,
        "record_review",
        review={
            "verdict": "block",
            "addedFindings": [
                {"findingId": "C1", "description": "curator finding", "route": "curator"}
            ],
        },
    )
    assert curator["reviewState"]["remainingFindingIds"] == ["C1"]

    # Curation and the final checks run concurrently after a pass: a second
    # route's finding joins the open set instead of replacing it.
    advisory = _call(
        config,
        "record_review",
        review={
            "verdict": "block",
            "addedFindings": [
                {"findingId": "R1", "description": "advisory finding", "route": "advisory"}
            ],
        },
    )
    state = advisory["reviewState"]
    assert state["remainingFindingIds"] == ["C1", "R1"]
    assert [finding["findingId"] for finding in state["baselineFindings"]] == ["B1", "C1", "R1"]
    assert state["round"] == 2
    assert [row["findingIds"] for row in state["addedFindingRounds"]] == [["C1"], ["R1"]]
    assert state["baselineFindings"][1:] == [
        {"findingId": "C1", "description": "curator finding"},
        {"findingId": "R1", "description": "advisory finding"},
    ]
    assert state["addedFindings"] == [
        {"findingId": "C1", "route": "curator"},
        {"findingId": "R1", "route": "advisory"},
    ]

    # The route each addition came by is a persisted record, not just a caller's
    # assertion: a dropped or retagged provenance would fail here.
    persisted = read_task_doc(
        config.coordination_root / "tasks" / "agents-remember" / "review-api" / "review_api.json"
    )
    assert persisted.reviewState is not None
    assert [(f.findingId, f.route) for f in persisted.reviewState.addedFindings] == [
        ("C1", "curator"),
        ("R1", "advisory"),
    ]
    assert [row.findingIds for row in persisted.reviewState.addedFindingRounds] == [["C1"], ["R1"]]

    # A successor cannot pass while one of them is still open.
    _call(config, "begin_review", review={})
    with pytest.raises(TaskDocError, match="review-unresolved-findings"):
        _call(
            config,
            "record_review",
            review={"verdict": "pass", "remainingFindingIds": ["R1"]},
        )
    resolved_one = _call(
        config, "record_review", review={"verdict": "block", "remainingFindingIds": ["R1"]}
    )
    assert resolved_one["reviewState"]["remainingFindingIds"] == ["R1"]


def test_addition_after_the_limit_round_needs_the_existing_approval(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _create(config)
    _call(config, "begin_review", review={})
    _call(
        config,
        "record_review",
        review={"verdict": "block", "findings": [{"findingId": "A", "description": "issue"}]},
    )
    limit = _call(config, "begin_review", review={})["reviewState"]["limit"]
    _call(config, "record_review", review={"verdict": "block", "remainingFindingIds": ["A"]})
    while _call(config, "begin_review", review={})["reviewState"]["round"] < limit:
        _call(config, "record_review", review={"verdict": "block", "remainingFindingIds": ["A"]})
    passed = _call(config, "record_review", review={"verdict": "pass", "remainingFindingIds": []})
    assert passed["reviewState"]["round"] == limit

    # The addition itself still spends no round, even at the limit.
    added = _call(
        config,
        "record_review",
        review={
            "verdict": "block",
            "addedFindings": [
                {"findingId": "F1", "description": "unit lane failed", "route": "final-check"}
            ],
        },
    )
    assert added["reviewState"]["round"] == limit

    # Its repair is beyond the limit: the existing approval opens the round.
    with pytest.raises(TaskDocError, match="review-budget-exhausted"):
        _call(config, "begin_review", review={})
    approved = _call(
        config,
        "begin_review",
        review={
            "developerApproval": "Developer authorizes the repair round.",
            "additionalRounds": 1,
        },
    )
    assert approved["reviewState"]["round"] == limit + 1


def test_added_finding_records_no_counted_round_and_no_other_route_fields(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    _create(config)
    _call(config, "begin_review", review={})
    _call(
        config,
        "record_review",
        review={"verdict": "block", "findings": [{"findingId": "A", "description": "issue"}]},
    )
    _call(config, "begin_review", review={})

    with pytest.raises(TaskDocError, match="review-publication-invalid"):
        _call(
            config,
            "record_review",
            review={
                "verdict": "block",
                "addedFindings": [
                    {"findingId": "B", "description": "new issue", "route": "curator"}
                ],
                "remainingFindingIds": ["A"],
            },
        )

    # An open round has no verdict to reopen; its result is recorded first.
    with pytest.raises(TaskDocError, match="review-added-findings-invalid"):
        _call(
            config,
            "record_review",
            review={
                "verdict": "block",
                "addedFindings": [
                    {"findingId": "B", "description": "new issue", "route": "curator"}
                ],
            },
        )
    _call(config, "record_review", review={"verdict": "pass", "remainingFindingIds": []})
    added = _call(
        config,
        "record_review",
        review={
            "verdict": "block",
            "addedFindings": [{"findingId": "B", "description": "new issue", "route": "curator"}],
        },
    )
    assert added["reviewState"]["round"] == 2
    assert [row["round"] for row in added["reviewState"]["recordedRounds"]] == [1, 2]


def test_route_addition_must_reopen_the_route_verdict() -> None:
    """F03: an organizational route PASS cannot survive a sanctioned addition."""

    added = [{"findingId": "F1", "description": "unit lane failed", "route": "final-check"}]
    with pytest.raises(TaskDocError, match="reopens the verdict"):
        tools._require_reopened_route_verdict({"verdict": "pass", "addedFindings": added})
    with pytest.raises(TaskDocError, match="reopens the verdict"):
        tools._require_reopened_route_verdict(
            {"verdict": "pass-with-notes", "addedFindings": added}
        )
    # The reopened review is the blocking one, and a plain review is untouched.
    tools._require_reopened_route_verdict({"verdict": "block", "addedFindings": added})
    tools._require_reopened_route_verdict({"verdict": "pass"})


def test_public_review_api_enforces_cap_and_carries_explicit_extra_rounds(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    _create(config)

    first_pending = _call(config, "begin_review", review={})
    assert _call(config, "begin_review", review={})["reviewState"] == first_pending["reviewState"]
    _call(
        config,
        "record_review",
        review={
            "verdict": "block",
            "findings": [{"findingId": "A", "description": "issue"}],
        },
    )
    for expected_round in (2, 3, 4, 5):
        begun = _call(config, "begin_review", review={})
        assert begun["reviewState"]["round"] == expected_round
        assert begun["reviewState"]["limit"] == 5
        _call(
            config,
            "record_review",
            review={"verdict": "block", "remainingFindingIds": ["A"]},
        )

    with pytest.raises(TaskDocError, match=r"review-budget-exhausted.*count=5.*limit=5"):
        _call(config, "begin_review", review={})

    approval: dict[str, object] = {
        "developerApproval": "Developer authorizes one extra fix verification.",
        "additionalRounds": 1,
    }
    sixth_pending = _call(config, "begin_review", review=approval)
    state = sixth_pending["reviewState"]
    assert state["round"] == 6
    assert state["pending"] is True
    assert state["limit"] == 6
    # A legacy approval is recorded in the approval shape, naming the developer.
    assert state["approval"] == {
        "by": "developer",
        "text": "Developer authorizes one extra fix verification.",
    }
    assert state["developerApproval"] is None
    assert state["additionalRounds"] == 1
    assert state["baselineFindings"] == [{"findingId": "A", "description": "issue"}]
    assert state["remainingFindingIds"] == ["A"]

    assert _call(config, "begin_review", review=approval)["reviewState"] == state
    recorded = _call(
        config,
        "record_review",
        review={"verdict": "block", "remainingFindingIds": ["A"]},
    )
    assert recorded["reviewState"]["limit"] == 6
    with pytest.raises(TaskDocError, match=r"review-budget-exhausted.*count=6.*limit=6"):
        _call(config, "begin_review", review={})

    seventh_pending = _call(
        config,
        "begin_review",
        review={
            "approval": {
                "by": "architect",
                "text": "Sealed list shrank; repair is concrete.",
            },
            "additionalRounds": 1,
        },
    )
    state = seventh_pending["reviewState"]
    assert state["round"] == 7
    assert state["limit"] == 7
    assert state["additionalRounds"] == 2
    assert state["approval"] == {
        "by": "architect",
        "text": "Sealed list shrank; repair is concrete.",
    }
    assert state["remainingFindingIds"] == ["A"]


def _write_user_settings(data: dict[str, object]) -> Path:
    path = user_settings_path_for_write()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _block(config: McpRuntimeConfig, candidate: str | None = None) -> None:
    review: dict[str, object] = {
        "verdict": "block",
        "findings": [{"findingId": "A", "description": "issue"}],
    }
    if candidate is not None:
        review["candidateTree"] = candidate
    _call(config, "record_review", review=review)


def test_begin_review_takes_limit_from_settings(tmp_path: Path) -> None:
    """MIK-R116 evidence 1 and 4: with 2 in the settings the third is refused."""
    _write_user_settings({"orchestration": {"loops": {"defaults": {"maxRounds": 2}}}})
    config = _config(tmp_path)
    _create(config)

    fresh = review_state_payload(_leaf_doc(config), review_settings_limit(config.coordination_root))
    assert fresh["round"] == 0
    assert fresh["limit"] == 2

    first = _call(config, "begin_review", review={})
    assert (first["reviewState"]["round"], first["reviewState"]["limit"]) == (1, 2)
    _call(
        config,
        "record_review",
        review={
            "verdict": "block",
            "findings": [{"findingId": "A", "description": "issue"}],
        },
    )
    second = _call(config, "begin_review", review={})
    assert (second["reviewState"]["round"], second["reviewState"]["limit"]) == (2, 2)
    _call(
        config,
        "record_review",
        review={"verdict": "block", "remainingFindingIds": ["A"]},
    )
    with pytest.raises(TaskDocError, match=r"review-budget-exhausted.*count=2.*limit=2"):
        _call(config, "begin_review", review={})


def test_begin_review_with_eight_settings_opens_eighth(tmp_path: Path) -> None:
    """MIK-R116 evidence 1: with 8 in the settings the eighth begins."""
    _write_user_settings({"orchestration": {"loops": {"defaults": {"maxRounds": 8}}}})
    config = _config(tmp_path)
    _create(config)

    for expected_round in range(1, 9):
        begun = _call(config, "begin_review", review={})
        assert begun["reviewState"]["round"] == expected_round
        assert begun["reviewState"]["limit"] == 8
        if expected_round == 1:
            _block(config)
        else:
            _call(
                config,
                "record_review",
                review={"verdict": "block", "remainingFindingIds": ["A"]},
            )
    with pytest.raises(TaskDocError, match=r"review-budget-exhausted.*count=8.*limit=8"):
        _call(config, "begin_review", review={})


def test_begin_review_follows_changed_settings_without_restart(tmp_path: Path) -> None:
    """MIK-R116 evidence 3: one server, changed number, next begin follows it."""
    config = _config(tmp_path)
    _create(config)

    _call(config, "begin_review", review={})
    _block(config)
    for _ in range(4):
        _call(config, "begin_review", review={})
        _call(
            config,
            "record_review",
            review={"verdict": "block", "remainingFindingIds": ["A"]},
        )
    with pytest.raises(TaskDocError, match=r"review-budget-exhausted.*count=5.*limit=5"):
        _call(config, "begin_review", review={})

    _write_user_settings({"orchestration": {"loops": {"defaults": {"maxRounds": 8}}}})
    for expected_round in (6, 7, 8):
        begun = _call(config, "begin_review", review={})
        assert begun["reviewState"]["round"] == expected_round
        assert begun["reviewState"]["limit"] == 8
        _call(
            config,
            "record_review",
            review={"verdict": "block", "remainingFindingIds": ["A"]},
        )
    with pytest.raises(TaskDocError, match=r"review-budget-exhausted.*count=8.*limit=8"):
        _call(config, "begin_review", review={})


def test_record_only_check_without_new_round(tmp_path: Path) -> None:
    """MIK-R116 evidence 5, both ways, through task_doc."""
    config = _config(tmp_path)
    _create(config)
    candidate = "ab" * 20

    _call(config, "begin_review", review={})
    recorded = _call(
        config,
        "record_review",
        review={
            "verdict": "block",
            "findings": [{"findingId": "A", "description": "issue"}],
            "candidateTree": candidate,
        },
    )
    assert recorded["reviewState"]["candidateTree"] == candidate

    checked = _call(
        config,
        "record_review",
        review={"verdict": "pass", "remainingFindingIds": [], "candidateTree": candidate},
    )
    assert checked["reviewState"]["round"] == 1
    assert checked["reviewState"]["pending"] is False
    assert checked["reviewState"]["remainingFindingIds"] == []

    with pytest.raises(TaskDocError, match=r"review-candidate-changed.*begin_review"):
        _call(
            config,
            "record_review",
            review={
                "verdict": "pass",
                "remainingFindingIds": [],
                "candidateTree": "cd" * 20,
            },
        )


def test_begin_review_refused_when_settings_unreadable(tmp_path: Path) -> None:
    """MIK-R116 failure behavior: an unreadable settings file refuses the begin."""
    path = _write_user_settings({"orchestration": {"loops": {"defaults": {"maxRounds": 2}}}})
    config = _config(tmp_path)
    _create(config)
    path.write_text("{broken", encoding="utf-8")

    with pytest.raises(TaskDocError, match="review-settings-unreadable"):
        _call(config, "begin_review", review={})

    # No round was counted, and the document stays readable while the file is broken.
    assert _leaf_doc(config).reviewState is None

    _write_user_settings({"orchestration": {"loops": {"defaults": {"maxRounds": 2}}}})
    begun = _call(config, "begin_review", review={})
    assert (begun["reviewState"]["round"], begun["reviewState"]["limit"]) == (1, 2)


def _head_tree(config: McpRuntimeConfig) -> str:
    repo = config.repositories["agents-remember"].path
    return subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=repo, text=True).strip()


def test_replayed_claim_after_a_tracked_mutation_is_refused_before_write(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    _create(config)
    claimed = _head_tree(config)
    _call(config, "begin_review", review={})
    first = _call(
        config,
        "record_review",
        review={
            "verdict": "block",
            "findings": [{"findingId": "A", "description": "record only"}],
            "candidateTree": claimed,
        },
    )
    assert first["reviewState"]["round"] == 1
    repo = config.repositories["agents-remember"].path
    (repo / "base.txt").write_text("changed candidate\n", encoding="utf-8")
    assert subprocess.check_output(["git", "diff", "--", "base.txt"], cwd=repo)
    with pytest.raises(TaskDocError, match="review-candidate-changed"):
        _call(
            config,
            "record_review",
            review={"verdict": "pass", "remainingFindingIds": [], "candidateTree": claimed},
        )
    reread = _leaf_doc(config).reviewState
    assert reread is not None
    assert reread.round == 1
    assert reread.remainingFindingIds == ["A"]


def test_unrecorded_tree_claim_is_adopted_but_the_binding_governs(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    _create(config)
    _call(config, "begin_review", review={})
    _call(
        config,
        "record_review",
        review={
            "verdict": "block",
            "findings": [{"findingId": "A", "description": "implementation unresolved"}],
        },
    )
    forged = "cd" * 20
    second = _call(
        config,
        "record_review",
        review={"verdict": "pass", "remainingFindingIds": [], "candidateTree": forged},
    )
    assert second["reviewState"]["round"] == 1
    repo = config.repositories["agents-remember"].path
    assert second["reviewState"]["candidateIdentity"] == resolve_candidate_identity(repo)
    assert second["reviewState"]["candidateTree"] == forged
    # The forged string moves nothing: a real mutation afterwards still refuses.
    (repo / "base.txt").write_text("changed candidate\n", encoding="utf-8")
    with pytest.raises(TaskDocError, match="review-candidate-changed"):
        _call(
            config,
            "record_review",
            review={"verdict": "pass", "remainingFindingIds": [], "candidateTree": forged},
        )


def test_legacy_pre_limit_get_carries_the_effective_settings_number(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    _create(config)
    _call(
        config,
        "replace",
        fields={
            "id": "review-api",
            "slug": "review_api",
            "title": "Review API",
            "kind": "subTask",
            "repo": "agents-remember",
            "createdAt": "2026-01-01T00:00",
            "reviewState": {
                "round": 2,
                "pending": False,
                "baselineFindings": [{"findingId": "A", "description": "issue"}],
                "remainingFindingIds": ["A"],
            },
        },
    )
    stored = _leaf_doc(config).reviewState
    assert stored is not None
    assert stored.round == 2
    assert stored.remainingFindingIds == ["A"]
    assert _effective_limit(config, stored.additionalRounds) == 5


def test_legacy_pre_limit_get_adds_approved_extra_rounds(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _create(config)
    _call(
        config,
        "replace",
        fields={
            "id": "review-api",
            "slug": "review_api",
            "title": "Review API",
            "kind": "subTask",
            "repo": "agents-remember",
            "createdAt": "2026-01-01T00:00",
            "reviewState": {
                "round": 2,
                "pending": False,
                "baselineFindings": [{"findingId": "A", "description": "issue"}],
                "remainingFindingIds": ["A"],
                "limit": 0,
                "developerApproval": "two extra rounds",
                "additionalRounds": 2,
            },
        },
    )
    stored = _leaf_doc(config).reviewState
    assert stored is not None
    assert stored.developerApproval == "two extra rounds"
    assert _effective_limit(config, stored.additionalRounds) == 7


def test_direct_first_record_carries_the_settings_number(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _create(config)
    answer = _call(
        config,
        "record_review",
        review={"verdict": "block", "findings": [{"findingId": "A", "description": "issue"}]},
    )
    assert answer["reviewState"]["limit"] == 5
    assert answer["reviewState"]["round"] == 1


def test_clean_recorded_round_does_not_reseal_without_begin(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _create(config)
    _call(config, "begin_review", review={})
    claimed = _head_tree(config)
    _call(
        config,
        "record_review",
        review={"verdict": "pass", "findings": [], "candidateTree": claimed},
    )
    with pytest.raises(TaskDocError, match="review-candidate-changed"):
        _call(
            config,
            "record_review",
            review={
                "verdict": "block",
                "findings": [{"findingId": "NEW", "description": "new criterion"}],
                "candidateTree": "cd" * 20,
            },
        )
    reread = _leaf_doc(config).reviewState
    assert reread is not None
    assert reread.round == 1
    assert reread.remainingFindingIds == []


def test_untracked_addition_between_records_is_refused(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _create(config)
    claimed = _head_tree(config)
    _call(config, "begin_review", review={})
    _call(
        config,
        "record_review",
        review={
            "verdict": "block",
            "findings": [{"findingId": "A", "description": "record only"}],
            "candidateTree": claimed,
        },
    )
    repo = config.repositories["agents-remember"].path
    (repo / "notes-scratch.txt").write_text("untracked bytes\n", encoding="utf-8")
    with pytest.raises(TaskDocError, match="review-candidate-changed"):
        _call(
            config,
            "record_review",
            review={"verdict": "pass", "remainingFindingIds": [], "candidateTree": claimed},
        )
    reread = _leaf_doc(config).reviewState
    assert reread is not None
    assert reread.remainingFindingIds == ["A"]


def test_route_sibling_record_carries_the_plane_tree_and_the_binding(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    _create(config)
    repo = config.repositories["agents-remember"].path
    doc = TaskDocument.model_validate(
        {
            "id": "review-api",
            "slug": "review_api",
            "title": "Review API",
            "kind": "subTask",
            "repo": "agents-remember",
            "createdAt": "2026-01-01T00:00",
        }
    )
    plane_tree = _head_tree(config)
    review = SimpleNamespace(candidateTree=plane_tree, model_dump=lambda mode="json": None)
    updated = _with_route_review_state(
        doc,
        {"verdict": "block", "findings": [{"findingId": "A", "description": "route"}]},
        review,
        settings_limit=5,
        actual_candidate=resolve_candidate_identity(repo),
    )
    assert updated.reviewState is not None
    assert updated.reviewState.candidateTree == plane_tree
    assert updated.reviewState.candidateIdentity == resolve_candidate_identity(repo)
    assert updated.reviewState.limit == 5


def test_failed_identity_reads_refuse_around_a_real_mutation(tmp_path: Path, monkeypatch) -> None:
    config = _config(tmp_path)
    _create(config)
    claimed = _head_tree(config)
    _call(config, "begin_review", review={})
    first = _call(
        config,
        "record_review",
        review={
            "verdict": "block",
            "findings": [{"findingId": "A", "description": "record only"}],
            "candidateTree": claimed,
        },
    )
    assert first["reviewState"]["candidateIdentity"] is not None
    # Failure after record: the resolver goes unproven while tracked bytes change.
    monkeypatch.setattr(tools, "resolve_candidate_identity", lambda root: None)
    repo = config.repositories["agents-remember"].path
    (repo / "base.txt").write_text("changed candidate\n", encoding="utf-8")
    with pytest.raises(TaskDocError, match="review-candidate-changed"):
        _call(
            config,
            "record_review",
            review={"verdict": "pass", "remainingFindingIds": [], "candidateTree": claimed},
        )
    reread = _leaf_doc(config).reviewState
    assert reread is not None
    assert reread.round == 1
    assert reread.remainingFindingIds == ["A"]
    # Failure before record: a recorded round with no binding admits no
    # same-round record even when the caller replays the recorded tree.
    monkeypatch.setattr(tools, "resolve_candidate_identity", lambda root: None)
    _call(
        config,
        "replace",
        fields={
            "id": "review-api",
            "slug": "review_api",
            "title": "Review API",
            "kind": "subTask",
            "repo": "agents-remember",
            "createdAt": "2026-01-01T00:00",
            "reviewState": {
                "round": 1,
                "pending": False,
                "baselineFindings": [{"findingId": "A", "description": "record only"}],
                "remainingFindingIds": ["A"],
                "candidateTree": claimed,
            },
        },
    )
    with pytest.raises(TaskDocError, match="review-candidate-changed"):
        _call(
            config,
            "record_review",
            review={"verdict": "pass", "remainingFindingIds": [], "candidateTree": claimed},
        )
    _assert_public_mcp_review_schema_and_admission(tmp_path / "public-review-schema")


def _setup_public_review_memory_config(root: Path) -> tuple[McpRuntimeConfig, str]:
    root.mkdir(parents=True, exist_ok=True)
    config = _config(root)
    mem = root / "mem-repo"
    (mem / "onboarding" / "pkg").mkdir(parents=True)
    (mem / "onboarding" / "pkg" / "app.py.md").write_text("# App\n", encoding="utf-8")
    (mem / "onboarding" / "pkg" / "app.py.json").write_text(
        json.dumps(
            {
                "schema": "ar-onboarding-file/v1",
                "path": "pkg/app.py",
                "references": {"1": {"note": "one", "targets": []}},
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
        subprocess.run(["git", "-C", str(mem), *args], check=True)
    mem_tree = subprocess.run(
        ["git", "-C", str(mem), "rev-parse", "HEAD^{tree}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    config = replace(
        config,
        repositories={
            "agents-remember": replace(config.repositories["agents-remember"], memory_root=mem)
        },
    )
    _create(config)
    verdict_dir = config.coordination_root / "tasks/agents-remember/review-api/notes/reports"
    verdict_dir.mkdir(parents=True, exist_ok=True)
    (verdict_dir / "mem-r1.md").write_text("# Memory R1\n", encoding="utf-8")
    (verdict_dir / "mem-amend.md").write_text("# Memory amend\n", encoding="utf-8")
    _call(config, "begin_review", review={"reviewKind": "code"})
    _call(config, "begin_review", review={"reviewKind": "memory"})
    return config, mem_tree


def _assert_public_mcp_review_schema_and_admission(root: Path) -> None:
    """Verify list_tools schema and real MCP call_tool admission/rejection for review contracts."""
    config, mem_tree = _setup_public_review_memory_config(root)

    server = MCPServer("Public review contract")
    register_task_tools(server, config)
    target = _target()
    base_args = {"repo_id": target.repo_id, "task_name": target.task_name, "slug": target.slug}

    async def exercise() -> tuple[dict[str, Any], list[CallToolResult]]:
        async with Client(server, mode="legacy") as client:
            listed = await client.list_tools()
            task_tool = next(t for t in listed.tools if t.name == "task_doc")
            schema = task_tool.input_schema
            calls = [
                # 1. Code pass with producerChecksConfirmed
                await client.call_tool(
                    "task_doc",
                    {
                        **base_args,
                        "operation": "record_review",
                        "review": {
                            "reviewKind": "code",
                            "verdict": "pass",
                            "producerChecksConfirmed": True,
                        },
                    },
                ),
                # 2. Invalid memory block: missing directives
                await client.call_tool(
                    "task_doc",
                    {
                        **base_args,
                        "operation": "record_review",
                        "review": {
                            "reviewKind": "memory",
                            "verdict": "block",
                            "candidateTree": mem_tree,
                            "verdictRef": "notes/reports/mem-r1.md",
                            "findings": [{"findingId": "M1", "description": "Missing directives"}],
                        },
                    },
                ),
                # 3. Invalid memory block: non-int refNumbers coerced string rejected at schema
                await client.call_tool(
                    "task_doc",
                    {
                        **base_args,
                        "operation": "record_review",
                        "review": {
                            "reviewKind": "memory",
                            "verdict": "block",
                            "candidateTree": mem_tree,
                            "verdictRef": "notes/reports/mem-r1.md",
                            "findings": [
                                {
                                    "findingId": "M1",
                                    "description": "Bad refNumbers type",
                                    "directives": [
                                        {
                                            "action": "revise_note",
                                            "target": "onboarding/pkg/app.py.md",
                                            "refNumbers": ["1"],
                                        }
                                    ],
                                }
                            ],
                        },
                    },
                ),
                # 4. Valid memory block with typed directive + candidateTree
                await client.call_tool(
                    "task_doc",
                    {
                        **base_args,
                        "operation": "record_review",
                        "review": {
                            "reviewKind": "memory",
                            "verdict": "block",
                            "candidateTree": mem_tree,
                            "verdictRef": "notes/reports/mem-r1.md",
                            "findings": [
                                {
                                    "findingId": "M1",
                                    "description": "Revise reference 1 note",
                                    "directives": [
                                        {
                                            "action": "revise_note",
                                            "target": "onboarding/pkg/app.py.md",
                                            "refNumbers": [1],
                                            "reason": "Clarify refusal code.",
                                        }
                                    ],
                                }
                            ],
                        },
                    },
                ),
                # 5. Invalid memory amendment: omitted candidateTree refused
                await client.call_tool(
                    "task_doc",
                    {
                        **base_args,
                        "operation": "record_review",
                        "review": {
                            "reviewKind": "memory",
                            "verdict": "block",
                            "verdictRef": "notes/reports/mem-amend.md",
                            "addedFindings": [
                                {
                                    "findingId": "M2",
                                    "description": "Amendment missing tree",
                                    "route": "curator",
                                    "directives": [
                                        {"action": "refresh_route_index", "target": "*"}
                                    ],
                                }
                            ],
                        },
                    },
                ),
                # 6. Valid memory amendment with explicit candidateTree + directives
                await client.call_tool(
                    "task_doc",
                    {
                        **base_args,
                        "operation": "record_review",
                        "review": {
                            "reviewKind": "memory",
                            "verdict": "block",
                            "candidateTree": mem_tree,
                            "verdictRef": "notes/reports/mem-amend.md",
                            "addedFindings": [
                                {
                                    "findingId": "M2",
                                    "description": "Amendment with explicit tree",
                                    "route": "curator",
                                    "directives": [
                                        {"action": "refresh_route_index", "target": "*"}
                                    ],
                                }
                            ],
                        },
                    },
                ),
                # 7. Strict scalar admission: reject bool/int coercion on producerChecksConfirmed
                #    and additionalRounds at the public MCP boundary.
                *[
                    await client.call_tool(
                        "task_doc",
                        {
                            **base_args,
                            "operation": "record_review",
                            "review": {
                                "reviewKind": "code",
                                "verdict": "pass",
                                "producerChecksConfirmed": bad_bool,
                            },
                        },
                    )
                    for bad_bool in ("yes", 1)
                ],
                *[
                    await client.call_tool(
                        "task_doc",
                        {
                            **base_args,
                            "operation": "begin_review",
                            "review": {
                                "reviewKind": "code",
                                "additionalRounds": bad_int,
                                "approval": {"by": "architect", "text": "Extra round"},
                            },
                        },
                    )
                    for bad_int in (True, "1")
                ],
            ]
            return schema, calls

    schema, results = anyio.run(exercise)
    defs = schema.get("$defs") or {}
    assert "TaskDocReviewInput" in defs
    review_props = defs["TaskDocReviewInput"]["properties"]
    for key in (
        "findings",
        "addedFindings",
        "producerChecksConfirmed",
        "candidateTree",
        "verdictRef",
    ):
        assert key in review_props, f"missing {key} in TaskDocReviewInput schema"
    assert "directives" in defs["TaskDocReviewFindingInput"]["properties"]
    assert "directives" in defs["TaskDocAddedFindingInput"]["properties"]
    dir_props = defs["RepairDirective"]["properties"]
    assert {"action", "target", "refNumbers", "reason"} <= set(dir_props)
    assert set(dir_props["action"]["enum"]) == {
        "edit_card",
        "delete_card",
        "revise_note",
        "update_record",
        "rejudge_invariant",
        "update_history",
        "refresh_route_index",
    }

    (
        code_ok,
        miss_dir,
        bad_type,
        mem_ok,
        amend_no_tree,
        amend_ok,
        bad_bool_str,
        bad_bool_int,
        bad_int_bool,
        bad_int_str,
    ) = results
    assert not code_ok.is_error and code_ok.structured_content is not None
    assert code_ok.structured_content["ok"] is True
    assert miss_dir.structured_content is not None
    assert miss_dir.structured_content["ok"] is False
    assert miss_dir.structured_content["status"] == "review-directives-invalid"
    assert bad_type.is_error
    assert not mem_ok.is_error and mem_ok.structured_content is not None
    assert mem_ok.structured_content["ok"] is True
    assert amend_no_tree.structured_content is not None
    assert amend_no_tree.structured_content["ok"] is False
    assert amend_no_tree.structured_content["status"] == "review-directives-invalid"
    assert not amend_ok.is_error and amend_ok.structured_content is not None
    assert amend_ok.structured_content["ok"] is True
    for strict_err in (bad_bool_str, bad_bool_int, bad_int_bool, bad_int_str):
        assert strict_err.is_error, f"expected strict MCP rejection, got {strict_err}"
    persisted = _leaf_doc(config)
    assert persisted.reviewState is not None
    assert persisted.reviewState.recordedRounds[-1].producerChecksConfirmed is True
    assert persisted.memoryReviewState is not None
    assert persisted.memoryReviewState.remainingFindingIds == ["M1", "M2"]
