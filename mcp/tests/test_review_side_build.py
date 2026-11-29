"""The side-pair build: one bounded child per side, its answer, and the stop that leaves none."""

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from agents_remember.application import review_side_build
from agents_remember.kernel.read_cancellation import ReadCancelled, cancellable_read
from agents_remember.memory.knowledge_index import MasterClaim
from agents_remember.memory.knowledge_index.cache import KnowledgeIndexCache
from agents_remember_test_support.testing.waits import HANG_GUARD_SECONDS
from knowledge_index_test_support import commit_all, git, init_repository, write_review_tree


def _memory_fixture(tmp_path: Path) -> Path:
    memory = tmp_path / "memory"
    init_repository(memory)
    write_review_tree(memory)
    return memory


def _two_trees(memory: Path) -> tuple[str, str]:
    before = git(memory, "rev-parse", f"{commit_all(memory)}^{{tree}}")
    (memory / "after.txt").write_text("After the first tree.\n", encoding="utf-8")
    after = git(memory, "rev-parse", f"{commit_all(memory)}^{{tree}}")
    return before, after


def test_the_pair_builds_both_sides_in_children_and_names_each_destination(tmp_path: Path) -> None:
    """One child per side answers its own index, at the destination this build would open."""

    memory = _memory_fixture(tmp_path)
    before, after = _two_trees(memory)
    cache_directory = tmp_path / "cache"
    outcomes = review_side_build.build_side_pair(
        cache_directory, memory, {"before": before, "after": after}
    )
    assert {side: outcome.kind for side, outcome in outcomes.items()} == {
        "before": "built",
        "after": "built",
    }
    cache = KnowledgeIndexCache(cache_directory)
    for side, tree in (("before", before), ("after", after)):
        assert outcomes[side].state == "complete"
        database = outcomes[side].database
        assert database == cache.path_for(tree)
        assert database is not None and database.is_file()


def test_a_tree_git_cannot_produce_is_that_sides_own_unavailable_answer(tmp_path: Path) -> None:
    """A side that cannot be indexed names its own failure; the other side still answers."""

    memory = _memory_fixture(tmp_path)
    _before, after = _two_trees(memory)
    outcomes = review_side_build.build_side_pair(
        tmp_path / "cache", memory, {"before": "0" * 40, "after": after}
    )
    assert outcomes["before"].kind == "unavailable"
    assert "names no Git tree" in outcomes["before"].detail
    assert outcomes["before"].database is None
    assert outcomes["after"].kind == "built"


def test_a_read_that_left_before_the_pair_starts_spawns_no_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D569: a read whose askers are gone never starts a builder."""

    token = threading.Event()
    token.set()
    monkeypatch.setattr(
        review_side_build, "_spawn", lambda *arguments: pytest.fail("spawned a child")
    )
    with cancellable_read(token), pytest.raises(ReadCancelled):
        review_side_build.build_side_pair(
            tmp_path / "cache", tmp_path, {"before": "a" * 40, "after": "b" * 40}
        )


def test_an_abandoned_pair_stops_every_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D569: the running children of an abandoned read are stopped by process group."""

    token = threading.Event()
    spawned: list[subprocess.Popen[bytes]] = []
    spawn = review_side_build._spawn

    def observing_spawn(
        cache_directory: Path, repository: Path, tree: str, master: MasterClaim | None
    ) -> subprocess.Popen[bytes]:
        process = spawn(cache_directory, repository, tree, master)
        spawned.append(process)
        return process

    monkeypatch.setattr(review_side_build, "_spawn", observing_spawn)
    monkeypatch.setattr(
        review_side_build,
        "_child_command",
        lambda *_arguments: [sys.executable, "-P", "-c", "import time; time.sleep(60)"],
    )
    failure: list[BaseException] = []

    def build() -> None:
        with cancellable_read(token):
            try:
                review_side_build.build_side_pair(
                    tmp_path / "cache", tmp_path, {"before": "a" * 40, "after": "b" * 40}
                )
            except BaseException as error:  # ReadCancelled is a BaseException, like cancellation
                failure.append(error)

    worker = threading.Thread(target=build)
    worker.start()
    try:
        deadline = time.monotonic() + HANG_GUARD_SECONDS
        while len(spawned) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(spawned) == 2
        token.set()
    finally:
        worker.join(timeout=HANG_GUARD_SECONDS)
    assert not worker.is_alive()
    assert len(failure) == 1 and isinstance(failure[0], ReadCancelled)
    assert all(process.poll() is not None for process in spawned)


def test_a_second_spawn_failure_stops_the_first_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A child started before another side could not spawn is stopped, never left building."""

    spawned: list[subprocess.Popen[bytes]] = []
    spawn = review_side_build._spawn

    def failing_spawn(
        cache_directory: Path, repository: Path, tree: str, master: MasterClaim | None
    ) -> subprocess.Popen[bytes]:
        if spawned:
            raise review_side_build.SideBuildError("the second side build child could not start")
        process = spawn(cache_directory, repository, tree, master)
        spawned.append(process)
        return process

    monkeypatch.setattr(review_side_build, "_spawn", failing_spawn)
    monkeypatch.setattr(
        review_side_build,
        "_child_command",
        lambda *_arguments: [sys.executable, "-P", "-c", "import time; time.sleep(60)"],
    )
    with pytest.raises(review_side_build.SideBuildError, match="second side build child"):
        review_side_build.build_side_pair(
            tmp_path / "cache", tmp_path, {"before": "a" * 40, "after": "b" * 40}
        )
    assert len(spawned) == 1
    child = spawned[0]
    try:
        deadline = time.monotonic() + HANG_GUARD_SECONDS
        while child.poll() is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert child.poll() is not None, "the first child was left running after the spawn failure"
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()
        for pipe in (child.stdout, child.stderr):
            if pipe is not None:
                pipe.close()


def test_the_child_is_told_the_masters_repository_and_document(tmp_path: Path) -> None:
    """F5: the child's claim is qualified by repository and carries the document for re-derivation."""

    document = tmp_path / "tasks" / "repo-one" / "master-one" / "task.json"
    claim = MasterClaim(name="master-one", repository="repo-one", document=document.as_posix())
    command = review_side_build._child_command(tmp_path / "cache", tmp_path, "a" * 40, claim)
    assert command[-4:] == ["repo-one", "master-one", document.as_posix(), "active"]
    terminal = MasterClaim(name="master-one", repository="repo-one", active=False)
    command = review_side_build._child_command(tmp_path / "cache", tmp_path, "a" * 40, terminal)
    assert command[-4:] == ["repo-one", "master-one", "", "terminal"]


def test_the_child_refuses_a_build_this_dashboard_does_not_share(tmp_path: Path) -> None:
    """A child of another build is refused, so no index is served from source this process lost."""

    completed = subprocess.run(
        [
            sys.executable,
            "-P",
            "-m",
            review_side_build.CHILD_MODULE,
            (tmp_path / "cache").as_posix(),
            tmp_path.as_posix(),
            "a" * 40,
            review_side_build._import_root().as_posix(),
            Path(sys.executable).resolve().as_posix(),
            "sha256:" + "0" * 64,
            "",
            "",
            "",
            "active",
        ],
        capture_output=True,
        text=True,
        env=review_side_build._environment(),
        timeout=HANG_GUARD_SECONDS,
        check=False,
    )
    answer = json.loads(completed.stdout.strip())
    assert completed.returncode == review_side_build.EXIT_BUILD_MISMATCH
    assert answer["kind"] == "mismatch"
    assert "different build" in answer["detail"]
