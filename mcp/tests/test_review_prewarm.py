"""The base index a landing prewarms for the master's next leaf (LRL-R05).

Every case builds a real memory tree in a real Git repository and runs the production cache, so the
key, the capture, the build, the budget and the entry's attribution are the ones a review open
uses. The trigger cases drive the landing's request path with the process's own worker replaced by
an injected run, so no case depends on a second interpreter.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Literal, cast

import pytest
from agents_remember.application import review_prewarm
from agents_remember.application.review_prewarm import (
    CHILD_MODULE,
    EXIT_BUILD_MISMATCH,
    OPERATION,
    LandedBasePrewarm,
    PrewarmAnswer,
    PrewarmRequest,
    _import_root,
    _run_child,
    landed_base_prewarm,
    landed_base_request,
    request_landed_base_prewarm,
    reset_landed_base_prewarm,
    run_prewarm,
)
from agents_remember.application.review_side_open import open_side, open_side_pair
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.memory.knowledge_index import (
    KnowledgeIndexCache,
    MasterClaim,
    WorkingSetBudget,
    default_cache_directory,
)
from agents_remember.serving.review_open_stages import ReviewStageRegistry, stage_read
from agents_remember.worktrees.worktree_contract import WorktreeContract
from agents_remember_test_support.testing.waits import HANG_GUARD_SECONDS
from knowledge_index_test_support import commit_all, git, init_repository, write_review_tree

MASTER = "261128_sample_master"
REPOSITORY = "agents-remember"
PREWARM_LOGGER = "agents_remember.application.review_prewarm"


@pytest.fixture
def memory(tmp_path: Path) -> Path:
    """A committed, converted memory tree: the base a landed master line names."""

    root = tmp_path / "memory"
    init_repository(root)
    (root / ".gitignore").write_text("onboarding/**/overview.index.json\n", encoding="utf-8")
    write_review_tree(root)
    commit_all(root)
    return root


@pytest.fixture
def cache(tmp_path: Path) -> KnowledgeIndexCache:
    return KnowledgeIndexCache(
        tmp_path / "coordination" / "runtime" / "knowledge-index",
        master=MasterClaim(name=MASTER, repository=REPOSITORY),
    )


def _tree(memory: Path) -> str:
    return git(memory, "rev-parse", "HEAD^{tree}")


def _config(root: Path) -> McpRuntimeConfig:
    return McpRuntimeConfig(
        config_path=root / "settings.json",
        coordination_root=root,
        workspace_root=root,
        transcript_root=root / "logs" / "mcp",
    )


def _contract(
    root: Path,
    *,
    kind: str = "leaf",
    memory_mode: Literal["external", "disabled"] = "external",
    memory_repository: Path | None = None,
    memory_commit: str = "c" * 40,
) -> WorktreeContract:
    return WorktreeContract(
        task_id="261128-LRL",
        task_name=MASTER,
        repo_name=REPOSITORY,
        workflow_kind="light-task",
        memory_mode=memory_mode,
        coordination_root=root,
        task_root=root / "tasks" / REPOSITORY / MASTER,
        contract_path=root / "enclosures" / "leaf" / "series-contract.md",
        task_artifact=root / "tasks" / REPOSITORY / MASTER / "task.md",
        worktree_group=root / "worktrees" / REPOSITORY / "leaf",
        code_repo_path=root / "repo",
        code_source_branch="main",
        code_work_branch="ar/leaf",
        code_base_commit="a" * 40,
        code_worktree=root / "worktrees" / REPOSITORY / "leaf" / "code",
        memory_repo_path=memory_repository or root / "memory-repository",
        memory_source_branch="ar/master",
        memory_base_commit="b" * 40,
        memory_work_branch="ar/leaf",
        memory_worktree=root / "worktrees" / REPOSITORY / "leaf" / "memory",
        memory_content_commit=memory_commit,
        leaf_id="LEAF-A",
        kind=kind,
    )


def _write_master(contract: WorktreeContract, status: str) -> None:
    contract.task_root.mkdir(parents=True, exist_ok=True)
    (contract.task_root / "task.json").write_text(
        json.dumps(
            {
                "schema": "ar-task-document/v1",
                "id": "261128-LRL",
                "slug": MASTER,
                "title": "Sample master",
                "kind": "master",
                "status": status,
                "repo": REPOSITORY,
                "createdAt": "2026-11-28T16:00:00+01:00",
            }
        ),
        encoding="utf-8",
    )


def _request(memory: Path, root: Path) -> PrewarmRequest:
    return PrewarmRequest(
        coordination_root=root,
        memory_repository=memory,
        memory_commit="HEAD",
        master=MasterClaim(name=MASTER, repository=REPOSITORY),
        leaf_id="LEAF-A",
    )


class _FakeChild:
    """Just the one child attribute the no-answer path reads."""

    def __init__(self, returncode: int = 75) -> None:
        self.returncode = returncode


class _FakeClock:
    """A clock that answers the readings this test hands it, so no real time is compared."""

    def __init__(self, *readings: float) -> None:
        self._readings = iter(readings)

    def monotonic(self) -> float:
        return next(self._readings)


def _fake_child(returncode: int) -> subprocess.Popen[bytes]:
    return cast("subprocess.Popen[bytes]", _FakeChild(returncode))


def _records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [one for one in caplog.records if one.getMessage() == "review base prewarm"]


def _field(record: logging.LogRecord, name: str) -> object:
    """One structured field of the prewarm line (a LogRecord carries it in ``extra``)."""

    return record.__dict__[name]


# -- the entry a landing leaves behind ----------------------------------------------------------


def test_a_prewarm_builds_the_base_entry_and_the_first_open_is_a_hit(
    memory: Path, cache: KnowledgeIndexCache
) -> None:
    tree = _tree(memory)
    outcome = cache.prewarm(memory, "HEAD")
    assert (outcome.state, outcome.reason) == ("ran", None)
    assert outcome.key == tree
    assert outcome.bytes > 0
    assert cache.path_for(tree).is_file()

    registry = ReviewStageRegistry()
    table = registry.begin("open-1")
    with stage_read(table, "/api/review/trees", close_after=False):
        knowledge = open_side(cache, memory, "before", tree, None)
    body = table.as_json()
    assert knowledge.wire.state == "available"
    assert knowledge.wire.index_state == "complete"
    assert body["sides"] == [{"side": "before", "cache": "hit", "state": "available", "tree": tree}]
    side_rows = [row for row in body["stages"] if row["stage"] == "side"]
    assert len(side_rows) == 1
    assert "buildSeconds" not in side_rows[0]
    assert cache.last_outcome is not None and cache.last_outcome.reused


def test_the_childs_own_refusal_is_surfaced_with_its_reason_and_detail(
    memory: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A child that refuses the landing's build answers a reason the parent must keep verbatim."""

    refusal = {
        "operation": OPERATION,
        "ok": False,
        "state": "failed",
        "reason": "build-mismatch",
        "detail": "the child's package is not the landing's build",
    }
    answer = review_prewarm._parsed_answer(refusal)
    assert answer is not None
    assert (answer.state, answer.reason) == ("failed", "build-mismatch")
    assert answer.detail == "the child's package is not the landing's build"
    assert answer.seconds == 0.0  # not measured by the child; the parent fills it in

    contract = _contract(tmp_path, memory_repository=memory, memory_commit="c" * 40)
    _write_master(contract, "inProgress")
    request = landed_base_request(_config(tmp_path), contract)
    assert request is not None
    with caplog.at_level(logging.INFO, logger=PREWARM_LOGGER):
        review_prewarm._process_answer(_fake_child(75), "", time.monotonic())
        review_prewarm._log_answer(replace(answer, seconds=0.25), request)
    record = _records(caplog)[0]
    assert _field(record, "reason") == "build-mismatch"
    assert _field(record, "detail") == "the child's package is not the landing's build"
    assert _field(record, "seconds") == 0.25


def test_the_parent_keeps_a_real_childs_build_refusal(
    memory: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child given a foreign digest refuses with its own reason, and the parent reports it."""

    contract = _contract(
        tmp_path,
        memory_repository=memory,
        memory_commit=git(memory, "rev-parse", "HEAD"),
    )
    git(memory, "branch", "ar/master")
    _write_master(contract, "inProgress")
    request = landed_base_request(_config(tmp_path), contract)
    assert request is not None
    real_spawn = review_prewarm._spawn

    def foreign_digest(child_request: PrewarmRequest, digest: str) -> subprocess.Popen[bytes]:
        return real_spawn(child_request, "0" * 64)

    monkeypatch.setattr(review_prewarm, "_spawn", foreign_digest)
    answer = review_prewarm._run_child(request)
    assert answer.state == "failed"
    assert answer.reason == "build-mismatch", answer.detail
    assert answer.detail and "different build" in answer.detail
    assert answer.seconds > 0.0


def test_a_child_that_answered_nothing_reports_the_measured_elapsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The no-answer fallback states the attempt's duration, not zero.

    The clock hands back one reading taken after the start the test states, so the assertion
    names the value the parent measured instead of comparing a real elapsed time with a bound.
    """

    elapsed = 0.75
    monkeypatch.setattr(review_prewarm, "time", _FakeClock(100.0 + elapsed))
    answer = review_prewarm._process_answer(_fake_child(75), "", 100.0)
    assert answer.reason == "child-failed"
    assert answer.seconds == pytest.approx(elapsed)


def test_the_next_open_with_a_prewarmed_base_hits_it_and_builds_only_its_candidate(
    memory: Path, cache: KnowledgeIndexCache
) -> None:
    """The next leaf's first open: the base is a hit with no build span, the candidate builds."""

    before = git(memory, "rev-parse", f"{commit_all(memory)}^{{tree}}")
    (memory / "candidate.txt").write_text("The candidate's own tree.\n", encoding="utf-8")
    after = git(memory, "rev-parse", f"{commit_all(memory)}^{{tree}}")

    warmed = cache.prewarm(memory, before)
    assert (warmed.state, warmed.reason) == ("ran", None)
    assert cache.misses_shared_index(memory, before) is False
    assert cache.misses_shared_index(memory, after) is True

    registry = ReviewStageRegistry()
    table = registry.begin("open-1")
    with stage_read(table, "/api/review/trees", close_after=False):
        knowledge = open_side_pair(cache, memory, {"before": before, "after": after}, {}, None)
    assert knowledge["before"].wire.state == "available"
    assert knowledge["after"].wire.state == "available"
    assert knowledge["after"].wire.index_state == "complete"
    body = table.as_json()
    side_rows = {row["side"]: row for row in body["stages"] if row["stage"] == "side"}
    assert "buildSeconds" not in side_rows["before"]
    assert "buildSeconds" in side_rows["after"]
    assert [row["side"] for row in body["stages"] if "buildSeconds" in row] == ["after"]


def test_a_prewarmed_entry_is_counted_under_its_master_in_the_cache_report(
    memory: Path, cache: KnowledgeIndexCache
) -> None:
    outcome = cache.prewarm(memory, "HEAD")
    report = cache.report()
    row = next(one for one in report.masters if one.master == f"{REPOSITORY}/{MASTER}")
    assert row.bytes == outcome.bytes
    assert row.active
    assert report.total_bytes >= outcome.bytes


def test_a_warm_entry_is_skipped_as_present_without_a_second_build(
    memory: Path, cache: KnowledgeIndexCache
) -> None:
    first = cache.prewarm(memory, "HEAD")
    assert first.state == "ran"
    second = cache.prewarm(memory, "HEAD")
    assert (second.state, second.reason) == ("skipped", "present")
    assert second.bytes == first.bytes


def test_a_build_that_does_not_fit_the_budget_is_refused_and_leaves_no_entry(
    memory: Path, tmp_path: Path
) -> None:
    cache = KnowledgeIndexCache(
        tmp_path / "coordination" / "runtime" / "knowledge-index",
        budget=WorkingSetBudget(
            max_bytes=1024, per_master_guarantee_bytes=0, per_master_ceiling_bytes=1024
        ),
    )
    outcome = cache.prewarm(memory, "HEAD")
    assert (outcome.state, outcome.reason) == ("skipped", "budget")
    assert list(cache.directory.glob("*.sqlite")) == []
    assert list(cache.directory.glob(".*.tmp")) == []
    # A refused prewarm leaves the next open building exactly as before.
    with cache.for_git_tree(memory, "HEAD") as index:
        assert index.state.complete
    assert cache.last_outcome is not None and not cache.last_outcome.reused


def test_a_failed_prewarm_leaves_the_next_open_building(
    memory: Path, cache: KnowledgeIndexCache
) -> None:
    outcome = cache.prewarm(memory, "0" * 40)
    assert (outcome.state, outcome.reason) == ("failed", "base-unreadable")
    with cache.for_git_tree(memory, "HEAD") as index:
        assert index.state.complete
    assert cache.last_outcome is not None and not cache.last_outcome.reused


def test_a_process_without_a_servable_build_skips_before_any_build(
    memory: Path, cache: KnowledgeIndexCache
) -> None:
    cache._build_digest = None  # A process that cannot name its build reuses nothing.
    outcome = cache.prewarm(memory, "HEAD")
    assert (outcome.state, outcome.reason) == ("skipped", "no-servable-build")
    assert list(cache.directory.glob("*.sqlite")) == []


# -- the landing's request ----------------------------------------------------------------------


def test_the_request_names_the_landed_memory_tip_and_the_master(
    memory: Path, tmp_path: Path
) -> None:
    first = git(memory, "rev-parse", "HEAD")
    git(memory, "commit", "--allow-empty", "-m", "the tip the landing moved")
    tip = git(memory, "rev-parse", "HEAD")
    git(memory, "branch", "ar/master")
    contract = _contract(tmp_path, memory_repository=memory, memory_commit=first)
    _write_master(contract, "inProgress")
    request = landed_base_request(_config(tmp_path), contract)
    assert request is not None
    # The next leaf's base is the parent line's tip, not the leaf's own landed commit.
    assert request.memory_commit == tip
    assert request.master.identity == f"{REPOSITORY}/{MASTER}"
    assert request.leaf_id == "LEAF-A"
    assert request.cache_directory == default_cache_directory(tmp_path)


def test_a_masters_own_landing_and_a_source_mode_contract_request_no_prewarm(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    assert landed_base_request(config, _contract(tmp_path, kind="series")) is None
    assert landed_base_request(config, _contract(tmp_path, memory_mode="disabled")) is None


def test_a_terminal_master_reports_no_next_leaf_and_builds_nothing(
    memory: Path, tmp_path: Path
) -> None:
    contract = _contract(tmp_path)
    _write_master(contract, "Completed")
    request = PrewarmRequest(
        coordination_root=tmp_path,
        memory_repository=memory,
        memory_commit="HEAD",
        master=MasterClaim(
            name=MASTER,
            repository=REPOSITORY,
            document=(contract.task_root / "task.json").as_posix(),
        ),
        leaf_id="LEAF-A",
    )
    answer = run_prewarm(request)
    assert (answer.state, answer.reason) == ("skipped", "no-next-leaf")
    assert list(default_cache_directory(tmp_path).glob("*.sqlite")) == []


def test_a_landing_request_records_the_worker_and_returns_at_once(tmp_path: Path) -> None:
    """The request returns while the build still waits on this test's release.

    Ordering, not elapsed time: the run cannot finish before the release, so a request that had
    run the build inline would be caught by the finished event already being set.
    """

    started = threading.Event()
    finished = threading.Event()
    released = threading.Event()

    def run(request: PrewarmRequest) -> PrewarmAnswer:
        started.set()
        assert released.wait(HANG_GUARD_SECONDS)
        finished.set()
        return PrewarmAnswer("ran", None, "a" * 40, 1024, 0.25)

    worker = LandedBasePrewarm(run=run)
    assert worker.request(_request(tmp_path / "memory", tmp_path))
    assert not finished.is_set()  # the request returned before the build could complete
    assert started.wait(HANG_GUARD_SECONDS)
    released.set()
    assert worker.wait(HANG_GUARD_SECONDS)
    assert finished.is_set()


def test_one_landing_is_warmed_once_and_a_repeat_is_not_asked(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    runs: list[str] = []

    def run(request: PrewarmRequest) -> PrewarmAnswer:
        runs.append(request.memory_commit)
        return PrewarmAnswer("ran", None, "a" * 40, 1024, 0.25)

    worker = LandedBasePrewarm(run=run)
    request = _request(tmp_path / "memory", tmp_path)
    with caplog.at_level(logging.INFO, logger=PREWARM_LOGGER):
        assert worker.request(request)
        assert worker.wait(HANG_GUARD_SECONDS)
        assert not worker.request(request)
        assert worker.wait(HANG_GUARD_SECONDS)
    assert runs == ["HEAD"]
    assert len(_records(caplog)) == 1


def test_a_raising_build_is_one_failed_line_and_never_escapes(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    def run(request: PrewarmRequest) -> PrewarmAnswer:
        raise RuntimeError("boom")

    worker = LandedBasePrewarm(run=run)
    with caplog.at_level(logging.INFO, logger=PREWARM_LOGGER):
        assert worker.request(_request(tmp_path / "memory", tmp_path))
        assert worker.wait(HANG_GUARD_SECONDS)
    records = _records(caplog)
    assert len(records) == 1
    assert _field(records[0], "state") == "failed"
    assert _field(records[0], "reason") == "worker-failed"


def test_the_outcome_is_one_structured_log_line(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    answer = PrewarmAnswer("ran", None, "a" * 40, 4096, 1.234)
    worker = LandedBasePrewarm(run=lambda request: answer)
    with caplog.at_level(logging.INFO, logger=PREWARM_LOGGER):
        assert worker.request(_request(tmp_path / "memory", tmp_path))
        assert worker.wait(HANG_GUARD_SECONDS)
    records = _records(caplog)
    assert len(records) == 1
    record = records[0]
    assert _field(record, "state") == "ran"
    assert _field(record, "baseTree") == "a" * 40
    assert _field(record, "master") == f"{REPOSITORY}/{MASTER}"
    assert _field(record, "leaf") == "LEAF-A"
    assert _field(record, "bytes") == 4096
    assert _field(record, "seconds") == 1.234


def test_the_child_builds_the_landed_base_and_answers_one_line(
    memory: Path, tmp_path: Path
) -> None:
    """The real child process: its own import root, the landed tree's entry, one JSON answer."""

    answer = _run_child(_request(memory, tmp_path))
    assert (answer.state, answer.reason) == ("ran", None)
    assert answer.tree == _tree(memory)
    assert answer.bytes > 0
    assert any(default_cache_directory(tmp_path).glob(f"*--{answer.tree}.sqlite"))


def test_the_child_refuses_a_build_the_landing_does_not_share(tmp_path: Path) -> None:
    """A child of another build is refused: its entry would be one no reader of this build reuses."""

    completed = subprocess.run(
        [
            sys.executable,
            "-P",
            "-m",
            CHILD_MODULE,
            tmp_path.as_posix(),
            (tmp_path / "memory").as_posix(),
            "a" * 40,
            MASTER,
            REPOSITORY,
            "",
            "LEAF-A",
            _import_root().as_posix(),
            Path(sys.executable).resolve().as_posix(),
            "sha256:" + "0" * 64,
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": _import_root().parent.as_posix()},
        timeout=60,
        check=False,
    )
    answer = json.loads(completed.stdout.strip())
    assert completed.returncode == EXIT_BUILD_MISMATCH
    assert answer["state"] == "failed"
    assert answer["reason"] == "build-mismatch"
    assert "different build" in answer["detail"]


def test_a_landing_request_writes_the_entry_the_next_open_reuses(
    memory: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The whole seam: the landing's request, the real child's build, the next open's base hit."""

    contract = _contract(
        tmp_path,
        memory_repository=memory,
        memory_commit=git(memory, "rev-parse", "HEAD"),
    )
    git(memory, "branch", "ar/master")
    _write_master(contract, "inProgress")
    reset_landed_base_prewarm()
    try:
        with caplog.at_level(logging.INFO, logger=PREWARM_LOGGER):
            assert request_landed_base_prewarm(_config(tmp_path), contract)
            assert landed_base_prewarm().wait(60)
        records = _records(caplog)
        assert len(records) == 1
        assert _field(records[0], "state") == "ran"
        assert _field(records[0], "baseTree") == _tree(memory)

        cache = KnowledgeIndexCache(
            default_cache_directory(tmp_path),
            master=MasterClaim(name=MASTER, repository=REPOSITORY),
        )
        with cache.for_git_tree(memory, _tree(memory)) as index:
            assert index.state.complete
        assert cache.last_outcome is not None and cache.last_outcome.reused
    finally:
        reset_landed_base_prewarm()


def test_the_landing_helper_asks_the_process_worker_and_never_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _contract(tmp_path)
    _write_master(contract, "inProgress")
    asked: list[PrewarmRequest] = []
    worker = LandedBasePrewarm(
        run=lambda request: (
            asked.append(request) or PrewarmAnswer("skipped", "present", None, 0, 0.0)
        )
    )
    monkeypatch.setattr(
        "agents_remember.application.review_prewarm.landed_base_prewarm", lambda: worker
    )
    assert request_landed_base_prewarm(_config(tmp_path), contract)
    assert worker.wait(HANG_GUARD_SECONDS)
    assert asked and asked[0].memory_commit == "c" * 40

    # A worker that cannot even be made is the landing's silence, never its failure.
    def refuse() -> LandedBasePrewarm:
        raise RuntimeError("no worker")

    monkeypatch.setattr("agents_remember.application.review_prewarm.landed_base_prewarm", refuse)
    assert request_landed_base_prewarm(_config(tmp_path), contract) is False
