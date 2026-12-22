"""A bound Reviewer owns ordinary code-review bookkeeping."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import anyio
import pytest
from agents_remember.application.agent_binding import AgentBinding, read_agent_binding
from agents_remember.mcp.server import create_server
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.worktrees.services import reset_worktree_services
from test_task_doc_review_public import _create
from test_task_document import _config

from mcp import Client


def test_reviewer_binding_opens_repairs_and_preserves_sealed_round_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _config(tmp_path)
    created = _create(config)
    binding = AgentBinding(
        agent_id=str(uuid4()),
        role="reviewer",
        request_id=str(uuid4()),
        report_path=str(tmp_path / "reviewer-report.md"),
        sprint_ref=TaskDocumentRef(repository="agents-remember", path="sprint/task.json"),
        master_ref=TaskDocumentRef(repository="agents-remember", path="review-api/task.json"),
        task_ref=TaskDocumentRef(repository="agents-remember", path="review-api/review_api.json"),
    )
    for name, value in binding.environment().items():
        monkeypatch.setenv(name, value)
    server = create_server(config)
    document_path = Path(created["docPath"])
    markdown_path = document_path.with_suffix(".md")
    calls: list[tuple[str, str]] = []

    async def exercise() -> None:
        with anyio.fail_after(60):
            async with Client(server, mode="legacy") as client:

                def _json_body(result: Any) -> dict[str, Any]:
                    assert not result.is_error, result.content
                    return json.loads(result.content[0].text)

                info = await client.call_tool("server_info", {})
                info_payload = _json_body(info)
                assert info_payload["toolServer"] == "agents-remember-task"
                assert info_payload["agentBinding"] == binding.as_report()

                async def call(operation: str, review: dict[str, Any]) -> Any:
                    # Every round/result runs under this same Reviewer server environment;
                    # no Manager binding is installed or used between handovers.
                    current = read_agent_binding()
                    assert current is not None and current == binding
                    calls.append((current.role, operation))
                    return await client.call_tool(
                        "task_doc",
                        {
                            "repo_id": "agents-remember",
                            "task_name": "review-api",
                            "slug": "review_api",
                            "operation": operation,
                            "review": review,
                        },
                    )

                async def successful(operation: str, review: dict[str, Any]) -> dict[str, Any]:
                    result = await call(operation, review)
                    return _json_body(result)["reviewState"]

                async def refused(operation: str, review: dict[str, Any], expected: str) -> None:
                    before = (document_path.read_bytes(), markdown_path.read_bytes())
                    result = await call(operation, review)
                    payload = _json_body(result)
                    assert payload["ok"] is False
                    assert expected in str(payload.get("detail", ""))
                    assert (document_path.read_bytes(), markdown_path.read_bytes()) == before

                first = await successful("begin_review", {})
                assert (first["round"], first["pending"]) == (1, True)
                baseline = [{"findingId": "R99-F1", "description": "fixture code defect"}]
                blocked = await successful(
                    "record_review", {"verdict": "block", "findings": baseline}
                )
                assert (blocked["pending"], blocked["baselineFindings"]) == (False, baseline)
                second = await successful("begin_review", {})
                assert (
                    second["round"],
                    second["pending"],
                    second["baselineFindings"],
                    second["remainingFindingIds"],
                ) == (2, True, baseline, ["R99-F1"])

                await refused(
                    "record_review",
                    {"verdict": "block", "remainingFindingIds": ["R99-CHANGED"]},
                    "review-remaining-invalid",
                )
                await refused(
                    "record_review",
                    {
                        "verdict": "block",
                        "findings": [
                            {
                                "findingId": "R99-CHANGED",
                                "description": "unexpected successor finding",
                            }
                        ],
                    },
                    "review-successor-new-findings",
                )
                for expected_round in (2, 3, 4, 5):
                    begun = await successful("begin_review", {})
                    assert (
                        begun["round"],
                        begun["pending"],
                        begun["baselineFindings"],
                        begun["remainingFindingIds"],
                    ) == (expected_round, True, baseline, ["R99-F1"])
                    result = await successful(
                        "record_review", {"verdict": "block", "remainingFindingIds": ["R99-F1"]}
                    )
                    assert (
                        result["round"],
                        result["pending"],
                        result["baselineFindings"],
                        result["remainingFindingIds"],
                    ) == (expected_round, False, baseline, ["R99-F1"])
                await refused(
                    "begin_review",
                    {},
                    "review-budget-exhausted: review budget exhausted: count=5, limit=5",
                )

    try:
        asyncio.run(exercise())
    finally:
        reset_worktree_services()
    assert calls == [
        ("reviewer", operation)
        for operation in (
            "begin_review",
            "record_review",
            "begin_review",
            "record_review",
            "record_review",
            "begin_review",
            "record_review",
            "begin_review",
            "record_review",
            "begin_review",
            "record_review",
            "begin_review",
            "record_review",
            "begin_review",
        )
    ]
