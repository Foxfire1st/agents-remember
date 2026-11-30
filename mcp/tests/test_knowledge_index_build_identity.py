"""A derived index belongs to the package source that built it."""

import json
import os
import select
import subprocess
import sys
import time
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event, Semaphore, local
from time import monotonic_ns

import apsw
import pytest
from agents_remember.application.knowledge_read import open_read_context, read_knowledge_scope
from agents_remember.application.review_side_open import open_side
from agents_remember.errors import LockCapabilityError
from agents_remember.kernel.file_lock import LockAcquisitionTimeout, lock_path_for
from agents_remember.memory.knowledge_index import build as builder
from agents_remember.memory.knowledge_index import cache as module
from agents_remember.memory.knowledge_index import parse_cache as parse_caches
from agents_remember.memory.knowledge_index import query as query_module
from agents_remember.memory.knowledge_index.budget import WorkingSetBudget
from agents_remember.memory.knowledge_index.build import BuildReport, build_index
from agents_remember.memory.knowledge_index.cache import KnowledgeIndexCache
from agents_remember.memory.knowledge_index.parse_cache import ParseCache
from agents_remember.memory.knowledge_index.query import KnowledgeIndex
from agents_remember.memory.knowledge_index.schema import RECORD_MODEL_REVISION
from agents_remember.memory.knowledge_index.tree import MemoryTreeError, MemoryTreeSnapshot
from agents_remember.models.knowledge.read import (
    KnowledgeReadBudget,
    KnowledgeReadRequest,
    PathSeed,
)
from agents_remember.serving.build_info import process_serving_build
from agents_remember.serving.review_open_stages import ReviewStageRegistry, stage_read
from agents_remember_test_support.testing.waits import HANG_GUARD_SECONDS
from knowledge_index_test_support import (
    REVIEW_INVARIANT,
    REVIEW_PATH,
    commit_all,
    git,
    init_repository,
    write_review_tree,
)


def loaded(monkeypatch: pytest.MonkeyPatch, digest: str | None) -> None:
    stamp = replace(process_serving_build(), source_digest=digest)
    monkeypatch.setattr(module, "process_serving_build", lambda: stamp)
    monkeypatch.setattr(builder, "process_serving_build", lambda: stamp)


def _meta(path: Path) -> dict[str, str]:
    """The index file's own metadata rows, as the build wrote them."""
    connection = apsw.Connection(str(path), flags=apsw.SQLITE_OPEN_READONLY)
    try:
        return dict(connection.execute("SELECT name, value FROM ix_meta"))
    finally:
        connection.close()


def record_model(monkeypatch: pytest.MonkeyPatch, revision: int) -> None:
    """Stand in for one edit of the record-model constant in every module that imports it."""

    for holder in (module, builder, query_module):
        monkeypatch.setattr(holder, "RECORD_MODEL_REVISION", revision)


def test_a_code_change_reuses_the_index_and_a_model_bump_rebuilds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory = tmp_path / "memory"
    init_repository(memory)
    write_review_tree(memory)

    loaded(monkeypatch, "sha256:" + "1" * 64)
    first = KnowledgeIndexCache(tmp_path / "cache")
    with first.for_directory(memory) as built:
        first_path = built.database_path
        assert built.state.complete
        assert first.last_outcome is not None and not first.last_outcome.reused
    assert list(first.directory.glob("*.sqlite")) == [first_path]

    # A code change moves the loaded digest and nothing else: the existing file answers, a hit.
    loaded(monkeypatch, "sha256:" + "2" * 64)
    second = KnowledgeIndexCache(first.directory)
    with second.for_directory(memory) as reused:
        assert reused.database_path == first_path
        assert second.last_outcome is not None and second.last_outcome.reused
    assert list(first.directory.glob("*.sqlite")) == [first_path]

    # A record-model change starts a new namespace and rebuilds; the old file stays evictable.
    record_model(monkeypatch, RECORD_MODEL_REVISION + 1)
    third = KnowledgeIndexCache(first.directory)
    with third.for_directory(memory) as rebuilt:
        rebuilt_path = rebuilt.database_path
        assert rebuilt_path != first_path
        assert rebuilt.state.complete
        assert third.last_outcome is not None and not third.last_outcome.reused
    assert first_path.is_file()
    assert {path.name for path in first.directory.glob("*.sqlite")} == {
        first_path.name,
        rebuilt_path.name,
    }


def test_the_stage_table_reports_the_cache_state_the_build_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cold side reports a miss with its span; the reused one reports a hit and no span."""

    memory = _memory_fixture(tmp_path)
    commit_all(memory)
    loaded(monkeypatch, "sha256:" + "4" * 64)
    cache = KnowledgeIndexCache(tmp_path / "cache")
    tree = git(memory, "rev-parse", "HEAD^{tree}")
    registry = ReviewStageRegistry()
    table = registry.begin("open-1")
    with stage_read(table, "/api/review/trees", close_after=False):
        first = open_side(cache, memory, "after", tree, None)
        second = open_side(cache, memory, "after", tree, None)
    assert first.wire.state == "available" and second.wire.state == "available"
    assert cache.last_outcome is not None and cache.last_outcome.reused  # the second open reused it
    body = table.as_json()
    assert [row["cache"] for row in body["stages"] if row["stage"] == "side"] == ["miss", "hit"]
    assert body["sides"][0]["cache"] == "miss" and body["sides"][0]["buildSeconds"] > 0


def test_known_build_reuses_after_a_process_restart(tmp_path: Path) -> None:
    memory = tmp_path / "memory"
    init_repository(memory)
    write_review_tree(memory)
    command = """
import json, sys
from pathlib import Path
from agents_remember.memory.knowledge_index.cache import KnowledgeIndexCache
cache = KnowledgeIndexCache(Path(sys.argv[1]))
with cache.for_directory(Path(sys.argv[2])) as index:
    print(json.dumps([str(index.database_path), cache.last_outcome.reused]))
"""
    arguments = [sys.executable, "-c", command, str(tmp_path / "cache"), str(memory)]
    first = json.loads(subprocess.check_output(arguments, text=True))
    second = json.loads(subprocess.check_output(arguments, text=True))
    assert first[0] == second[0]
    assert first[1] is False and second[1] is True


def _memory_fixture(tmp_path: Path) -> Path:
    memory = tmp_path / "memory"
    init_repository(memory)
    write_review_tree(memory)
    return memory


def _align_cold_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    first_miss = Barrier(8, timeout=HANG_GUARD_SECONDS)
    seen = local()
    reuse = KnowledgeIndexCache._reuse

    def observe_miss(cache: KnowledgeIndexCache, key: str) -> KnowledgeIndex | None:
        index = reuse(cache, key)
        if index is None and not getattr(seen, "missed", False):
            seen.missed = True
            first_miss.wait()
        return index

    monkeypatch.setattr(KnowledgeIndexCache, "_reuse", observe_miss)


def _read_index(directory: Path, memory: Path) -> Path:
    cache = KnowledgeIndexCache(directory)
    with cache.for_directory(memory) as index:
        assert index.invariant(REVIEW_INVARIANT).value is not None
        return index.database_path


def _read_tree(cache: KnowledgeIndexCache, repository: Path, tree: str) -> Path:
    with cache.for_git_tree(repository, tree) as index:
        assert index.state.complete
        return index.database_path


def _assert_build_quiescent(directory: Path) -> None:
    directory = directory.resolve()
    with module._builds_guard:
        assert not any(path.parent == directory for path in module._builds)
    with module._active_temps_guard:
        assert not any(path.parent == directory for path in module._active_temps)


@pytest.mark.parametrize(
    "lock_failure",
    [
        pytest.param(None, id="real-lock"),
        pytest.param(LockCapabilityError, id="lock-does-not-exclude"),
        pytest.param(LockAcquisitionTimeout, id="lock-wait-expires"),
    ],
)
def test_eight_cold_callers_share_one_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lock_failure: type[LockCapabilityError] | None
) -> None:
    memory = _memory_fixture(tmp_path)
    directory = tmp_path / "cache"
    build_started = Event()
    release_build = Event()
    builds: list[Path] = []
    lock_attempts: list[Path] = []

    def refuse_lock(resource_path: Path, _resource: str, *, deadline: float) -> None:
        assert lock_failure is not None and deadline > 0
        lock_attempts.append(resource_path)
        raise lock_failure("the cache lock could not be acquired")

    def slow_build(
        snapshot: MemoryTreeSnapshot, path: Path, *, parse_cache: ParseCache | None = None
    ) -> BuildReport:
        builds.append(path)
        build_started.set()
        assert release_build.wait(HANG_GUARD_SECONDS)
        return build_index(snapshot, path, parse_cache=parse_cache)

    if lock_failure is not None:
        monkeypatch.setattr(module, "exclusive_file_lock", refuse_lock)
    _align_cold_readers(monkeypatch)
    monkeypatch.setattr(module, "build_index", slow_build)
    with ThreadPoolExecutor(max_workers=8) as pool:
        reads = [pool.submit(_read_index, directory, memory) for _ in range(8)]
        try:
            assert build_started.wait(HANG_GUARD_SECONDS)
        finally:
            release_build.set()
        assert len({read.result(timeout=HANG_GUARD_SECONDS) for read in reads}) == 1
    _assert_build_quiescent(directory)
    assert len(builds) == 1
    if lock_failure is not None:
        # One builder takes its own destination lock and then the one directory guard; the seven
        # callers that join it add no attempt of their own. The parse store's own write lock is a
        # different resource and a different door, so it is not counted here.
        destination = KnowledgeIndexCache(directory).path_for(module.directory_key(memory))
        assert [path.name for path in lock_attempts] == [
            module._build_lock_path(destination).name,
            module._EVICT_LOCK_RESOURCE,
        ]


def test_two_destinations_build_at_once_under_their_own_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two cold destinations overlap: neither build waits for the other's lock.

    The two sides are two trees of one repository, as a review's before/after pair is. The barrier
    turns a shared lock into a broken barrier: a build that has to wait for the other destination's
    lock never reaches it, so the test fails instead of only running slower.
    """

    memory = _memory_fixture(tmp_path)
    first_tree = git(memory, "rev-parse", f"{commit_all(memory)}^{{tree}}")
    (memory / "after.txt").write_text("After the first tree.\n", encoding="utf-8")
    second_tree = git(memory, "rev-parse", f"{commit_all(memory)}^{{tree}}")
    trees = (first_tree, second_tree)
    directory = tmp_path / "cache"
    both_building = Barrier(2, timeout=HANG_GUARD_SECONDS)
    events: list[tuple[str, str]] = []

    def overlapping_build(
        snapshot: MemoryTreeSnapshot, path: Path, *, parse_cache: ParseCache | None = None
    ) -> BuildReport:
        events.append(("start", snapshot.key))
        # A broken barrier (one side never arrived) raises, so a shared lock fails this test.
        both_building.wait(HANG_GUARD_SECONDS)
        try:
            return build_index(snapshot, path, parse_cache=parse_cache)
        finally:
            events.append(("end", snapshot.key))

    monkeypatch.setattr(module, "build_index", overlapping_build)
    cache = KnowledgeIndexCache(directory)
    with ThreadPoolExecutor(max_workers=2) as pool:
        reads = [pool.submit(_read_tree, cache, memory, tree) for tree in trees]
        databases = [read.result(timeout=HANG_GUARD_SECONDS) for read in reads]
    _assert_build_quiescent(directory)
    assert [phase for phase, _key in events] == ["start", "start", "end", "end"]
    assert {path.name for path in databases} == {cache.path_for(tree).name for tree in trees}
    assert {path.name for path in directory.iterdir() if path.name.endswith(".build.lock")} == {
        lock_path_for(module._build_lock_path(cache.path_for(tree))).name for tree in trees
    }


def test_misses_shared_index_answers_without_building_anything(tmp_path: Path) -> None:
    """The cold/warm question is answered before any build, so a warm pair costs no child."""

    memory = _memory_fixture(tmp_path)
    tree = git(memory, "rev-parse", f"{commit_all(memory)}^{{tree}}")
    cache = KnowledgeIndexCache(tmp_path / "cache")
    assert cache.misses_shared_index(memory, tree) is True
    assert not list(cache.directory.glob("*.sqlite"))
    with cache.for_git_tree(memory, tree) as index:
        assert index.state.complete
    assert cache.misses_shared_index(memory, tree) is False
    with pytest.raises(MemoryTreeError, match="names no Git tree"):
        cache.misses_shared_index(memory, "0" * 40)


def test_failed_build_reaches_all_waiters_and_a_later_lookup_rebuilds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory = _memory_fixture(tmp_path)
    directory = tmp_path / "cache"
    followers = Semaphore(0)
    release_build = Event()
    builds: list[Path] = []

    class ObservedFuture[T](Future[T]):
        def result(self, timeout: float | None = HANG_GUARD_SECONDS) -> T:
            followers.release()
            return super().result(timeout)

    def fail_build(
        _snapshot: MemoryTreeSnapshot, path: Path, *, parse_cache: ParseCache | None = None
    ) -> BuildReport:
        builds.append(path)
        assert release_build.wait(HANG_GUARD_SECONDS)
        raise LockCapabilityError("failure inside the index build")

    with monkeypatch.context() as patch:
        patch.setattr(module, "Future", ObservedFuture)
        patch.setattr(module, "build_index", fail_build)
        _align_cold_readers(patch)
        with ThreadPoolExecutor(max_workers=8) as pool:
            reads = [pool.submit(_read_index, directory, memory) for _ in range(8)]
            try:
                assert all(followers.acquire(timeout=HANG_GUARD_SECONDS) for _ in range(7))
            finally:
                release_build.set()
            for read in reads:
                with pytest.raises(LockCapabilityError, match="failure inside the index build"):
                    read.result(timeout=HANG_GUARD_SECONDS)
    _assert_build_quiescent(directory)
    assert len(builds) == 1
    assert not list(directory.glob("*.sqlite"))
    assert _read_index(directory, memory).is_file()


def test_ordinary_lock_error_reaches_caller_without_building(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory = _memory_fixture(tmp_path)
    directory = tmp_path / "cache"

    def fail_lock(_path: Path, _resource: str, *, deadline: float) -> None:
        assert deadline > 0
        raise PermissionError("cannot open the cache lock")

    monkeypatch.setattr(module, "exclusive_file_lock", fail_lock)
    with pytest.raises(PermissionError, match="cannot open the cache lock"):
        _read_index(directory, memory)
    assert not list(directory.glob("*.sqlite"))


def test_lookup_reuses_the_captured_key_after_a_working_tree_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory = _memory_fixture(tmp_path)
    prior_key = module.directory_key(memory)
    (memory / "working.txt").write_text("New working tree content.\n", encoding="utf-8")
    cache = KnowledgeIndexCache(tmp_path / "cache")
    with cache.for_directory(memory) as index:
        captured_path = index.database_path
        assert index.state.key != prior_key

    monkeypatch.setattr(module, "directory_key", lambda _memory: prior_key)
    with cache.for_directory(memory) as index:
        assert index.database_path == captured_path
        assert cache.last_outcome is not None and cache.last_outcome.reused
    assert not cache.path_for(prior_key).exists()


_CONCURRENT_INDEX_PROCESS = """
import fcntl
import json
import sys
from pathlib import Path

from agents_remember.memory.knowledge_index import cache as module

mode, directory, memory = sys.argv[1:]
if mode == "builder":
    build = module.build_index

    def slow_build(snapshot, path, *, parse_cache=None):
        path.touch()
        print(json.dumps(["builder entered", str(path)]), flush=True)
        sys.stdin.readline()
        return build(snapshot, path, parse_cache=parse_cache)

    module.build_index = slow_build
else:
    flock = fcntl.flock
    announced = False

    def observe_flock(descriptor, operation):
        global announced
        try:
            return flock(descriptor, operation)
        except BlockingIOError:
            if not announced:
                print("waiter blocked", flush=True)
                announced = True
            raise

    fcntl.flock = observe_flock

cache = module.KnowledgeIndexCache(Path(directory))
with cache.for_directory(Path(memory)) as index:
    print(json.dumps([str(index.database_path), cache.last_outcome.reused, index.state.complete]))
"""


@contextmanager
def _index_process(mode: str, directory: Path, memory: Path) -> Iterator[subprocess.Popen[str]]:
    process = subprocess.Popen(
        [sys.executable, "-c", _CONCURRENT_INDEX_PROCESS, mode, str(directory), str(memory)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        yield process
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=HANG_GUARD_SECONDS)


def _process_signal(process: subprocess.Popen[str]) -> str:
    assert process.stdout is not None
    ready, _, _ = select.select([process.stdout], [], [], HANG_GUARD_SECONDS)
    assert ready, f"index process {process.pid} did not reach its synchronization point"
    return process.stdout.readline().strip()


def test_two_processes_share_one_cold_index(tmp_path: Path) -> None:
    memory = _memory_fixture(tmp_path)
    directory = tmp_path / "cache"
    with _index_process("builder", directory, memory) as first:
        signal, temporary = json.loads(_process_signal(first))
        assert signal == "builder entered"
        with _index_process("waiter", directory, memory) as second:
            assert _process_signal(second) == "waiter blocked"
            KnowledgeIndexCache(directory).evict()
            assert Path(temporary).is_file()
            built, _ = first.communicate(input="\n", timeout=HANG_GUARD_SECONDS)
            opened, _ = second.communicate(timeout=HANG_GUARD_SECONDS)
            assert first.returncode == second.returncode == 0
    built_path, built_reused, built_complete = json.loads(built)
    opened_path, opened_reused, opened_complete = json.loads(opened)
    assert built_path == opened_path
    assert built_reused is False and opened_reused is True
    assert built_complete is True and opened_complete is True
    assert not Path(temporary).exists()
    assert list(directory.glob("*.sqlite")) == [Path(built_path)]


def _temp_path(directory: Path, pid: int) -> Path:
    return directory / f".{'a' * 40}.{pid}.{monotonic_ns()}.tmp"


def test_eviction_removes_dead_builder_temp_and_keeps_live_builder_temp(tmp_path: Path) -> None:
    memory = _memory_fixture(tmp_path)
    cache = KnowledgeIndexCache(tmp_path / "cache")
    command = [sys.executable, "-c", "import sys; sys.stdin.read()"]
    with subprocess.Popen(command, stdin=subprocess.PIPE) as dead:
        abandoned = _temp_path(cache.directory, dead.pid)
        abandoned.touch()
        dead.communicate(timeout=HANG_GUARD_SECONDS)
        assert dead.returncode == 0
    with subprocess.Popen(command, stdin=subprocess.PIPE) as live:
        active = _temp_path(cache.directory, live.pid)
        active.touch()
        try:
            with cache.for_directory(memory) as index:
                assert index.state.complete
            assert not abandoned.exists()
            assert active.is_file()
        finally:
            live.communicate(timeout=HANG_GUARD_SECONDS)


def test_eviction_keeps_registered_and_ambiguous_current_pid_temps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory = _memory_fixture(tmp_path)
    cache = KnowledgeIndexCache(tmp_path / "cache")
    ambiguous = _temp_path(cache.directory, os.getpid())
    ambiguous.touch()

    def evict_during_build(
        snapshot: MemoryTreeSnapshot, path: Path, *, parse_cache: ParseCache | None = None
    ) -> BuildReport:
        report = build_index(snapshot, path, parse_cache=parse_cache)
        cache.evict()
        assert path.is_file()
        assert ambiguous.is_file()
        return report

    monkeypatch.setattr(module, "build_index", evict_during_build)
    assert _read_index(cache.directory, memory).is_file()
    assert ambiguous.is_file()


def test_the_serving_digest_is_metadata_and_never_the_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory = _memory_fixture(tmp_path)
    first = "sha256:" + "1" * 64
    loaded(monkeypatch, first)
    cache = KnowledgeIndexCache(tmp_path / "cache")
    with cache.for_directory(memory) as index:
        outcome = cache.last_outcome
        assert outcome is not None and not outcome.reused
        assert outcome.namespace == module.index_namespace()
        assert outcome.serving_digest == first
        assert index.database_path.name == f"{outcome.namespace}--{index.state.key}.sqlite"
        # The digest is metadata: in the file's own rows, never in its name.
        assert first.removeprefix("sha256:") not in index.database_path.name
        assert _meta(index.database_path)["servingDigest"] == first
        assert _meta(index.database_path)["modelRevision"] == str(RECORD_MODEL_REVISION)
    # Another serving build reports its own digest as its entry's metadata; the file it hits
    # still records the build that wrote it.
    second = "sha256:" + "2" * 64
    loaded(monkeypatch, second)
    other = KnowledgeIndexCache(cache.directory)
    with other.for_directory(memory) as reused:
        assert other.last_outcome is not None and other.last_outcome.reused
        assert other.last_outcome.serving_digest == second
        assert _meta(reused.database_path)["servingDigest"] == first


def test_files_under_an_old_name_are_never_read_and_are_evictable(tmp_path: Path) -> None:
    cache = KnowledgeIndexCache(tmp_path / "cache")
    key = "a" * 40
    snapshot = MemoryTreeSnapshot(key, "git", "native", {})
    old_names = (cache.directory / f"{key}.sqlite", cache.directory / f"{'1' * 64}--{key}.sqlite")
    for old_name in old_names:
        build_index(snapshot, old_name)
        assert cache._reuse(key) is None
    with cache._build(snapshot) as index:
        assert index.state.key == key
        assert index.database_path not in old_names
        assert index.database_path.is_file()
    # Nothing migrates an old-name file; the ordinary age eviction removes it.
    aged = time.time() - 7200
    for old_name in old_names:
        assert old_name.is_file()
        os.utime(old_name, (aged, aged))
    cache.max_age_seconds = 3600
    assert set(cache.evict()) == set(old_names)


def test_a_file_at_the_destination_with_another_record_model_is_rebuilt(
    tmp_path: Path,
) -> None:
    memory = _memory_fixture(tmp_path)
    cache = KnowledgeIndexCache(tmp_path / "cache")
    with cache.for_directory(memory) as index:
        path = index.database_path
    connection = apsw.Connection(str(path))
    try:
        connection.execute("UPDATE ix_meta SET value = '999' WHERE name = 'modelRevision'")
    finally:
        connection.close()
    # A file at this build's own name whose record model is not this build's is not served.
    with cache.for_directory(memory) as rebuilt:
        assert rebuilt.database_path == path
        assert rebuilt.state.complete
        assert cache.last_outcome is not None and not cache.last_outcome.reused
    assert _meta(path)["modelRevision"] == str(RECORD_MODEL_REVISION)


def test_unknown_build_private_files_support_real_reads_and_are_not_shared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    memory = tmp_path / "memory"
    init_repository(memory)
    write_review_tree(memory)
    known = KnowledgeIndexCache(tmp_path / "cache")
    with known.for_directory(memory) as retained:
        retained_path = retained.database_path
        key = retained.state.key
    loaded(monkeypatch, None)
    first = KnowledgeIndexCache(known.directory)
    second = KnowledgeIndexCache(first.directory)
    assert first.path_for(key) != second.path_for(key)
    assert first._reuse(key) is None
    with first.for_directory(memory) as index:
        assert index.database_path.is_file()
        assert index.database_path != retained_path
        context = open_read_context(index.database_path, index.repository_id)
        page = read_knowledge_scope(
            index.database_path,
            context,
            KnowledgeReadRequest(
                seed=PathSeed(path=REVIEW_PATH),
                budget=KnowledgeReadBudget(max_items=64),
            ),
        ).page
        assert page is not None and page.items
        assert second._reuse(key) is None
    with second.for_directory(memory) as other:
        assert other.database_path != first.path_for(key)
    assert len(list(first.directory.glob("*.sqlite"))) == 3
    first.budget = WorkingSetBudget(
        max_bytes=0, per_master_guarantee_bytes=0, per_master_ceiling_bytes=0
    )
    first.evict()
    assert not list(first.directory.glob("*.sqlite"))
    # A lock file is never removed: another caller may hold its descriptor, so only the empty
    # per-destination build locks, the directory guard and the parse store's own file stay behind;
    # that file is not an index and no pass of this budget counts it.
    assert all(
        path.name.endswith(".lock") or path.name == parse_caches.STORE_NAME
        for path in first.directory.iterdir()
    )
