"""LRL-R03: every open of the Intent review records its stage table, published from memory.

The table is an observation, not a field of any review reply: these cases prove the registry bound,
the row and side vocabulary, the two publication surfaces (the stage route and the one log line),
and that a read which names no open id still records its own table honestly.
"""

from __future__ import annotations

import json
import logging
import threading
from typing import cast

import pytest
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.knowledge.review_trees import ReviewTreesResult
from agents_remember.serving.review import KNOWLEDGE_REVIEW_STAGES_ROUTE, register_review_routes
from agents_remember.serving.review_open_observation import OpenObservations, install_review_open
from agents_remember.serving.review_open_stages import (
    MAX_STAGE_ROWS,
    STAGE_CAPACITY,
    OpenStages,
    ReviewStageRegistry,
    SideReport,
    mark_stage,
    note_side,
    note_trees,
    stage_read,
    stage_span,
    stages_recorded_for,
)
from agents_remember.serving.review_trees import register_review_trees_route
from agents_remember_test_support.testing.waits import HANG_GUARD_SECONDS
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

LEAF = ("agents-remember", "261128_intent-review-load-latency", "261128-LRL-L3")
PATH = "/api/review/intent"
LOG = "agents_remember.serving.review_open_stages"


def _table(registry: ReviewStageRegistry | None = None) -> tuple[ReviewStageRegistry, OpenStages]:
    kept = ReviewStageRegistry() if registry is None else registry
    return kept, kept.begin("open-1", leaf=LEAF)


# -- the bounded registry ------------------------------------------------------------------------


def test_the_registry_keeps_the_last_opens_and_evicts_the_oldest(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=LOG)
    registry = ReviewStageRegistry(capacity=2)
    for name, path in (("open-1", PATH), ("open-2", PATH), ("open-3", PATH)):
        table = registry.begin(name, leaf=LEAF)
        with stage_read(table, path, close_after=False):
            pass
    assert registry.get("open-1") is None  # the oldest went first
    assert [table.open_id for table in registry.recent()] == ["open-3", "open-2"]
    assert registry.held() == 2 and registry.evicted == 1
    assert ReviewStageRegistry().capacity == STAGE_CAPACITY  # the declared bound is the default
    assert (
        len([record for record in caplog.records if "review open stages" in record.getMessage()])
        == 1
    )


def test_a_table_reports_each_stage_with_its_offset_and_its_total() -> None:
    _registry, table = _table()
    with stage_read(table, PATH, close_after=False):
        mark_stage("candidate")
        with stage_span("catalogue"):
            pass
        note_trees(memoryBefore="a", memoryAfter="b")
    body = table.as_json()
    assert body["open"] == "open-1"
    assert body["repository"] == LEAF[0] and body["master"] == LEAF[1] and body["leaf"] == LEAF[2]
    assert [row["stage"] for row in body["stages"]] == ["request", "candidate", "catalogue", "sent"]
    assert body["trees"] == {"memoryBefore": "a", "memoryAfter": "b"}
    offsets = [row["offsetSeconds"] for row in body["stages"]]
    assert offsets == sorted(offsets)
    assert all(seconds >= 0 for seconds in (row["seconds"] for row in body["stages"]))
    assert body["totalSeconds"] >= offsets[-1]
    assert body["reads"] == [PATH]
    assert body["closed"] is False


def test_one_tables_rows_are_bounded_and_the_excess_is_counted() -> None:
    _registry, table = _table()
    for _ in range(MAX_STAGE_ROWS + 4):
        table.mark("candidate", PATH)
    body = table.as_json()
    assert len(body["stages"]) == MAX_STAGE_ROWS
    assert body["dropped"] == 4


# -- the sides ------------------------------------------------------------------------------------


def test_two_child_spans_report_their_offsets_and_overlap() -> None:
    _registry, table = _table()
    with stage_read(table, PATH, close_after=False):
        note_side(
            SideReport(
                "before", "miss", "available", "tree-b", table.started + 0.4, table.started + 8.0
            )
        )
        note_side(
            SideReport(
                "after", "miss", "available", "tree-a", table.started + 0.5, table.started + 7.9
            )
        )
    body = table.as_json()
    before, after = body["sides"]
    assert before == {
        "side": "before",
        "cache": "miss",
        "state": "available",
        "tree": "tree-b",
        "buildStartSeconds": 0.4,
        "buildSeconds": 7.6,
    }
    assert after["buildStartSeconds"] == 0.5 and after["buildSeconds"] == 7.4
    assert body["buildOverlap"] is True


def test_sequential_spans_do_not_overlap() -> None:
    _registry, table = _table()
    with stage_read(table, PATH, close_after=False):
        note_side(
            SideReport(
                "before", "miss", "available", "tree-b", table.started + 0.4, table.started + 2.0
            )
        )
        note_side(
            SideReport(
                "after", "miss", "available", "tree-a", table.started + 2.5, table.started + 5.0
            )
        )
    assert table.as_json()["buildOverlap"] is False


def test_a_warm_side_reports_a_hit_and_no_build_span() -> None:
    _registry, table = _table()
    with stage_read(table, PATH, close_after=False):
        note_side(SideReport("before", "hit", "available", "tree-b"))
        note_side(SideReport("after", "hit", "available", "tree-a"))
    body = table.as_json()
    assert [side["cache"] for side in body["sides"]] == ["hit", "hit"]
    assert all("buildSeconds" not in side for side in body["sides"])
    assert body["buildOverlap"] is None  # no spans to compare, not "built sequentially"


def test_the_first_side_observation_is_the_one_the_summary_reports() -> None:
    _registry, table = _table()
    with stage_read(table, PATH, close_after=False):
        note_side(
            SideReport(
                "after", "miss", "available", "tree-a", table.started + 0.1, table.started + 1.0
            )
        )
        note_side(SideReport("after", "hit", "available", "tree-a"))
    body = table.as_json()
    assert body["sides"][0]["cache"] == "miss" and body["sides"][0]["buildSeconds"] == 0.9
    assert [row["cache"] for row in body["stages"] if row["stage"] == "side"] == ["miss", "hit"]


# -- the middleware binds a review read to its open's table ---------------------------------------


def _app(observations: OpenObservations) -> FastAPI:
    app = FastAPI()

    @app.get(PATH)
    def review(repo: str, master: str, leaf: str) -> JSONResponse:
        with stage_span("candidate"):
            pass
        return JSONResponse({"ok": True})

    @app.get("/api/explainer/{repository}/{master}/{leaf}/stale")
    def stale(repository: str, master: str, leaf: str) -> JSONResponse:
        return JSONResponse({"ok": True})

    install_review_open(app, observations)
    return app


def test_a_review_open_records_its_reads_and_closes_with_the_opens_last_read(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=LOG)
    observations = OpenObservations()
    with TestClient(_app(observations)) as client:
        headers = {"X-Review-Open": "open-1"}
        client.get(
            PATH, params=dict(zip(("repo", "master", "leaf"), LEAF, strict=True)), headers=headers
        )
        client.get(
            PATH,
            params=dict(zip(("repo", "master", "leaf"), LEAF, strict=True)),
            headers={"X-Review-Open": "open-1; last"},
        )
    table = observations.stages.get("open-1")
    assert table is not None
    body = table.as_json()
    assert body["closed"] is True and body["open"] == "open-1"
    assert [row["stage"] for row in body["stages"]].count("request") == 2
    assert [row["stage"] for row in body["stages"]].count("sent") == 2
    assert "candidate" in [row["stage"] for row in body["stages"]]
    assert body["reads"] == [PATH]
    lines = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("review open stages: ")
    ]
    assert (
        len(lines) == 1
        and json.loads(lines[0].removeprefix("review open stages: "))["open"] == "open-1"
    )


def test_a_read_still_running_keeps_its_later_rows_after_the_marked_last_read_ends(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The marked-last request is not the last to finish: the table closes on the last read."""

    caplog.set_level(logging.INFO, logger=LOG)
    observations = OpenObservations()
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def slow_read() -> None:
        with observations.reading("open-1", LEAF, "page-1", "/api/review/intent/entries"):
            mark_stage("catalogue", detail="slow")
            entered.set()
            assert release.wait(HANG_GUARD_SECONDS)
            with stage_span("summary"):
                pass
        finished.set()

    reader = threading.Thread(target=slow_read, name="slow-review-read")
    reader.start()
    try:
        assert entered.wait(HANG_GUARD_SECONDS), "the slow review read did not start"
        # The page marked another request last; it ends here while this read is still running.
        assert observations.end("open-1") is True
        table = observations.stages.get("open-1")
        assert table is not None
        assert table.as_json()["closed"] is False
        assert not [
            record
            for record in caplog.records
            if record.getMessage().startswith("review open stages: ")
        ]
    finally:
        release.set()
    assert finished.wait(HANG_GUARD_SECONDS), "the slow review read did not finish"
    reader.join(timeout=HANG_GUARD_SECONDS)
    body = table.as_json()
    assert body["closed"] is True
    stages = [row["stage"] for row in body["stages"]]
    assert "catalogue" in stages and "summary" in stages
    assert stages.count("sent") == 1
    lines = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("review open stages: ")
    ]
    assert len(lines) == 1
    # The total is the open's last recorded boundary, the released read's own send.
    assert body["totalSeconds"] == body["stages"][-1]["offsetSeconds"]


def test_a_read_without_an_open_id_records_its_own_table() -> None:
    observations = OpenObservations()
    with TestClient(_app(observations)) as client:
        client.get(PATH, params=dict(zip(("repo", "master", "leaf"), LEAF, strict=True)))
    tables = observations.stages.recent()
    assert len(tables) == 1
    body = tables[0].as_json()
    assert body["open"] is None and body["closed"] is True
    assert body["leaf"] == LEAF[2]
    assert [row["stage"] for row in body["stages"]] == ["request", "candidate", "sent"]


def test_a_review_route_publishes_its_request_response_and_send_boundaries() -> None:
    """The transport's own marks, on the real route: the table is not the application's alone."""

    observations = OpenObservations()
    result = ReviewTreesResult(state="not-converted", repository_id="r", master="m", leaf_id="l")
    app = FastAPI()
    register_review_trees_route(app, lambda _query: result)
    install_review_open(app, observations)
    with TestClient(app) as client:
        answer = client.get(
            "/api/review/trees",
            params={"repo": "r", "master": "m", "leaf": "l"},
            headers={"X-Review-Open": "open-1; last"},
        )
    assert answer.status_code == 200
    table = observations.stages.get("open-1")
    assert table is not None
    assert [row["stage"] for row in table.as_json()["stages"]] == ["request", "response", "sent"]


def test_a_read_of_another_surface_names_no_stage_table() -> None:
    observations = OpenObservations()
    with TestClient(_app(observations)) as client:
        client.get("/api/explainer/agents-remember/m/l/stale")
    assert observations.stages.held() == 0
    assert stages_recorded_for(KNOWLEDGE_REVIEW_STAGES_ROUTE) is False
    assert stages_recorded_for(PATH) is True


# -- the read-only route --------------------------------------------------------------------------


def _route_app(registry: ReviewStageRegistry) -> FastAPI:
    app = FastAPI()
    # The registrar discards the config for these routes; only the registry matters here.
    register_review_routes(app, cast(McpRuntimeConfig, None), None, stages=registry)
    return app


def test_the_stages_route_lists_the_recent_opens_and_one_open() -> None:
    registry = ReviewStageRegistry()
    table = registry.begin("open-1", leaf=LEAF)
    with stage_read(table, PATH, close_after=False):
        mark_stage("candidate")
    with TestClient(_route_app(registry)) as client:
        one = client.get(KNOWLEDGE_REVIEW_STAGES_ROUTE, params={"open": "open-1"})
        recent = client.get(KNOWLEDGE_REVIEW_STAGES_ROUTE)
        unknown = client.get(KNOWLEDGE_REVIEW_STAGES_ROUTE, params={"open": "gone"})
    assert one.status_code == 200
    assert one.json()["open"]["open"] == "open-1"
    assert [row["stage"] for row in one.json()["open"]["stages"]] == [
        "request",
        "candidate",
        "sent",
    ]
    assert recent.status_code == 200
    assert recent.json()["count"] == 1 and recent.json()["opens"][0]["open"] == "open-1"
    assert unknown.status_code == 404
    assert unknown.json()["status"] == "not-found" and unknown.json()["offendingInput"] == "gone"


def test_the_stages_route_is_read_only_and_changes_nothing() -> None:
    registry = ReviewStageRegistry()
    table = registry.begin("open-1", leaf=LEAF)
    with stage_read(table, PATH, close_after=False):
        mark_stage("candidate")
    before = table.as_json()
    with TestClient(_route_app(registry)) as client:
        assert client.get(KNOWLEDGE_REVIEW_STAGES_ROUTE).status_code == 200
        assert client.get(KNOWLEDGE_REVIEW_STAGES_ROUTE).status_code == 200
        assert client.post(KNOWLEDGE_REVIEW_STAGES_ROUTE).status_code == 405
    assert registry.held() == 1 and table.as_json() == before
