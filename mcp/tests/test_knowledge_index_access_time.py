"""Index access bookkeeping preserves immutable dataset witnesses and eviction policy."""

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Literal

import apsw
import pytest
from agents_remember.errors import IndexBudgetError
from agents_remember.memory.knowledge import logical
from agents_remember.memory.knowledge.dataset_identity_memo import DatasetIdentityMemo
from agents_remember.memory.knowledge.schema import SchemaGeneration
from agents_remember.memory.knowledge_index import attribution
from agents_remember.memory.knowledge_index import cache as module
from agents_remember.memory.knowledge_index.attribution import (
    MAX_ATTRIBUTED_MASTERS,
    MasterClaim,
)
from agents_remember.memory.knowledge_index.budget import (
    DEFAULT_PER_MASTER_CEILING_BYTES,
    DEFAULT_PER_MASTER_GUARANTEE_BYTES,
    WorkingSetBudget,
)
from agents_remember.memory.knowledge_index.build import build_index
from agents_remember.memory.knowledge_index.cache import KnowledgeIndexCache
from agents_remember.memory.knowledge_index.query import KnowledgeIndex
from agents_remember.memory.knowledge_index.tree import MemoryTreeSnapshot
from agents_remember.models.knowledge.candidate import SnapshotIdentity
from agents_remember.models.knowledge.repository import RepositoryIdentity


def marker(path: Path) -> Path:
    return path.with_name(f"{path.name}.used")


def budget(max_bytes: int, *, guarantee: int = 0, ceiling: int | None = None) -> WorkingSetBudget:
    """A literal test budget: no master guarantee unless a case states one."""
    return WorkingSetBudget(
        max_bytes=max_bytes,
        per_master_guarantee_bytes=guarantee,
        per_master_ceiling_bytes=max_bytes if ceiling is None else ceiling,
    )


def entry(
    cache: KnowledgeIndexCache,
    key: str,
    claim: MasterClaim | None = None,
    *,
    age: float = 0,
) -> Path:
    """One ten-byte cache file with a usage marker, attributed to ``claim`` and ``age`` old."""
    path = cache.path_for(key)
    path.write_bytes(b"x" * 10)
    marker(path).touch()
    if age:
        old(marker(path), age)
    if claim is not None:
        attribution.record(path, claim)
    return path


def native(cache: KnowledgeIndexCache, key: str) -> Path:
    with cache._build(MemoryTreeSnapshot(key, "git", "tiny-native-index", {})) as index:
        return index.database_path


def tree_key(path: Path) -> str:
    return path.stem.rsplit("--", 1)[-1]


def reopen(cache: KnowledgeIndexCache, path: Path) -> KnowledgeIndex:
    index = cache._reuse(tree_key(path))
    assert index is not None
    return index


def stamp(path: Path) -> tuple[int, ...]:
    value = path.stat()
    return value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


def old(path: Path, seconds: float) -> None:
    value = time.time() - seconds
    os.utime(path, (value, value))


def master_status(document: Path, status: str) -> None:
    """A master task document at ``status``; its repo is the tasks directory above the master."""
    document.write_text(
        json.dumps(
            {
                "schema": "ar-task-document/v1",
                "id": "261128-LRL",
                "slug": document.parent.name,
                "title": "Sample master",
                "kind": "master",
                "status": status,
                "repo": document.parent.parent.name,
                "createdAt": "2026-11-28T16:00:00+01:00",
            }
        ),
        encoding="utf-8",
    )


def test_access_changes_only_usage_and_preserves_identity_memo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = KnowledgeIndexCache(tmp_path / "indexes")
    path = cache.path_for("1" * 40)
    build_index(MemoryTreeSnapshot(tree_key(path), "git", "tiny-native-index", {}), path)
    original_stat = stamp(path)
    original_bytes = hashlib.sha256(path.read_bytes()).hexdigest()
    memo = DatasetIdentityMemo()
    monkeypatch.setattr(logical, "DATASET_IDENTITIES", memo)
    computes: list[int] = []
    real_identity = logical.snapshot_identity

    def counted(
        connection: apsw.Connection,
        repository: RepositoryIdentity,
        generation: SchemaGeneration | str,
    ) -> SnapshotIdentity:
        computes.append(1)
        return real_identity(connection, repository, generation)

    monkeypatch.setattr(logical, "snapshot_identity", counted)
    try:
        first = logical.dataset_identity(path)
        for _ in range(2):
            with reopen(cache, path) as index:
                assert index.database_path == path
            assert logical.dataset_identity(path) == first
    finally:
        memo.clear()
    assert computes == [1]
    assert stamp(path) == original_stat
    assert hashlib.sha256(path.read_bytes()).hexdigest() == original_bytes
    assert marker(path).is_file() and marker(path).stat().st_size == 0


def test_marker_recency_survives_new_owner_and_drives_age_eviction(tmp_path: Path) -> None:
    cache = KnowledgeIndexCache(tmp_path / "indexes", max_age_seconds=3600)
    path = native(cache, "2" * 40)
    old(path, 7200)  # Content age no longer measures use once a marker exists.
    reopened = KnowledgeIndexCache(cache.directory, max_age_seconds=3600)
    assert reopened.evict() == []
    old(marker(path), 7200)
    assert reopened.evict() == [path]
    assert not path.exists() and not marker(path).exists()


def test_byte_eviction_orders_by_usage_and_keeps_the_protected_pair(tmp_path: Path) -> None:
    cache = KnowledgeIndexCache(tmp_path / "indexes")
    first, second = native(cache, "3" * 40), native(cache, "4" * 40)
    old(marker(first), 200)
    old(marker(second), 100)
    old(second, 500)  # A newer use outranks an older physical content timestamp.
    cache.budget = budget(second.stat().st_size)
    assert cache.evict() == [first]
    assert not marker(first).exists()
    assert second.exists() and marker(second).exists()
    cache.budget = budget(1)
    assert cache.evict(keep=second) == []
    assert second.exists() and marker(second).exists()


def test_legacy_markerless_index_preserves_recorded_age_until_first_reuse(tmp_path: Path) -> None:
    cache = KnowledgeIndexCache(tmp_path / "indexes", max_age_seconds=3600)
    path = cache.path_for("5" * 40)
    build_index(MemoryTreeSnapshot(tree_key(path), "git", "existing-runtime-index", {}), path)
    old(path, 100)
    legacy_stamp = stamp(path)
    assert not marker(path).exists()
    assert cache.evict() == []
    with reopen(cache, path):
        pass
    assert stamp(path) == legacy_stamp
    assert marker(path).exists()
    # Once created, the marker is authoritative; the legacy mtime is not consulted.
    old(marker(path), 7200)
    assert cache.evict() == [path]


def test_stale_legacy_index_and_orphan_markers_are_removed(tmp_path: Path) -> None:
    cache = KnowledgeIndexCache(tmp_path / "indexes", max_age_seconds=3600)
    stale = cache.path_for("6" * 40)
    build_index(MemoryTreeSnapshot(tree_key(stale), "git", "existing-runtime-index", {}), stale)
    old(stale, 7200)
    orphan = marker(cache.path_for("7" * 40))
    orphan.touch()
    orphan_attribution = attribution.attribution_path(cache.path_for("8" * 40))
    orphan_attribution.touch()
    unrelated = cache.directory / "not-an-index.used"
    unrelated.touch()
    assert cache.evict() == [stale]
    assert not orphan.exists() and not orphan_attribution.exists() and unrelated.exists()


def test_rebuild_replaces_stale_access_hint(tmp_path: Path) -> None:
    cache = KnowledgeIndexCache(tmp_path / "indexes")
    path = native(cache, "8" * 40)
    old(marker(path), 7200)
    previous = marker(path).stat().st_mtime_ns
    path.write_bytes(b"invalid previous index")
    assert cache._reuse(tree_key(path)) is None
    native(cache, tree_key(path))
    assert marker(path).stat().st_mtime_ns > previous
    with reopen(cache, path) as rebuilt:
        assert rebuilt.state.key == tree_key(path)


@pytest.mark.parametrize("linked", ["symlink", "hardlink"])
def test_usage_link_never_touches_its_target(
    tmp_path: Path, linked: Literal["symlink", "hardlink"]
) -> None:
    cache = KnowledgeIndexCache(tmp_path / "indexes")
    path = native(cache, "9" * 40)
    target = tmp_path / "unrelated-target"
    target.write_bytes(b"unchanged target")
    marker(path).unlink()
    if linked == "symlink":
        marker(path).symlink_to(target)
    else:
        os.link(target, marker(path))
    before = stamp(target)
    with reopen(cache, path) as index:
        assert index.state.key == tree_key(path)
    assert stamp(target) == before and target.read_bytes() == b"unchanged target"


def test_usage_write_error_does_not_break_native_read_or_touch_dataset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = KnowledgeIndexCache(tmp_path / "indexes")
    path = native(cache, "a" * 40)
    before = stamp(path)
    real_open = module.os.open

    def refuse_marker(target: Path, flags: int, mode: int = 0o777) -> int:
        if target == marker(path):
            raise PermissionError("readable index, unavailable access hint")
        return real_open(target, flags, mode)

    monkeypatch.setattr(module.os, "open", refuse_marker)
    with reopen(cache, path) as index:
        assert index.state.key == tree_key(path)
    assert stamp(path) == before


def test_marker_cleanup_error_does_not_prevent_index_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = KnowledgeIndexCache(tmp_path / "indexes", max_age_seconds=3600)
    path = native(cache, "b" * 40)
    old(marker(path), 7200)
    real_unlink = Path.unlink

    def refuse_marker(target: Path, missing_ok: bool = False) -> None:
        if target == marker(path):
            raise PermissionError("unavailable access hint")
        real_unlink(target, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", refuse_marker)
    assert cache.evict() == [path]
    assert not path.exists() and marker(path).exists()
    # The next maintenance pass also treats orphan-marker cleanup as best effort.
    assert cache.evict() == []


def test_fifo_usage_marker_never_waits_for_a_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = KnowledgeIndexCache(tmp_path / "indexes")
    path = native(cache, "c" * 40)
    marker(path).unlink()
    os.mkfifo(marker(path))
    before = stamp(path)
    real_open = module.os.open
    opened: list[int] = []

    def nonblocking_open(target: Path, flags: int, mode: int = 0o777) -> int:
        if target == marker(path):
            # Fail before entering a blocking syscall if the flag regresses.
            assert flags & os.O_NONBLOCK
            opened.append(flags)
        return real_open(target, flags, mode)

    monkeypatch.setattr(module.os, "open", nonblocking_open)
    # O_WRONLY|O_NONBLOCK returns ENXIO with no FIFO reader. The access hint is
    # optional, so the real native index read must return normally.
    with reopen(cache, path) as index:
        assert index.state.key == tree_key(path)
    assert len(opened) == 1 and stamp(path) == before


@pytest.mark.parametrize("population", [2, 5])
def test_one_eviction_counts_legacy_and_all_build_namespaces(
    tmp_path: Path, population: int
) -> None:
    cache = KnowledgeIndexCache(tmp_path / "indexes", budget=budget(10))
    paths = [
        cache.directory / ("legacy.sqlite" if i == 0 else f"build-{i}--tree.sqlite")
        for i in range(population)
    ]
    for number, path in enumerate(paths):
        path.write_bytes(b"x" * 10)
        old(path, 100 - number)
    assert cache.evict() == paths[:-1]
    assert list(cache.directory.glob("*.sqlite")) == paths[-1:]
    assert sum(path.stat().st_size for path in cache.directory.glob("*.sqlite")) == 10


# -- the working-set budget ------------------------------------------------------------------------


def test_the_budget_refuses_a_triple_that_cannot_hold_together() -> None:
    with pytest.raises(IndexBudgetError, match="guarantees each active master"):
        WorkingSetBudget(max_bytes=100, per_master_guarantee_bytes=60, per_master_ceiling_bytes=50)
    with pytest.raises(IndexBudgetError, match="caps each active master"):
        WorkingSetBudget(max_bytes=100, per_master_guarantee_bytes=10, per_master_ceiling_bytes=200)
    with pytest.raises(IndexBudgetError, match="never negative"):
        WorkingSetBudget(max_bytes=-1, per_master_guarantee_bytes=0, per_master_ceiling_bytes=0)
    # The developer's triple is the default, and a cache loaded with it reports its own budget.
    assert (
        WorkingSetBudget().max_bytes,
        WorkingSetBudget().per_master_guarantee_bytes,
        WorkingSetBudget().per_master_ceiling_bytes,
    ) == (16 * 1024**3, 2 * 1024**3, 4 * 1024**3)


def test_a_retired_masters_file_is_evicted_before_an_active_masters(tmp_path: Path) -> None:
    cache = KnowledgeIndexCache(tmp_path / "indexes", budget=budget(10))
    active = entry(cache, "1" * 40, MasterClaim("live"), age=300)
    retired = entry(cache, "2" * 40, MasterClaim("done", active=False), age=100)
    # The retired file is the newer one, so plain LRU would keep it; the budget's own order goes
    # first, and the sidecar leaves with its file.
    assert cache.evict() == [retired]
    assert active.exists() and not retired.exists()
    assert not attribution.attribution_path(retired).exists()


def test_a_master_that_completes_after_its_files_are_cached_is_evicted_first(
    tmp_path: Path,
) -> None:
    document = tmp_path / "tasks" / "repo-one" / "master-done" / "task.json"
    document.parent.mkdir(parents=True)
    master_status(document, "inProgress")
    stale = MasterClaim(
        name="master-done", repository="repo-one", document=document.as_posix(), active=True
    )
    live = MasterClaim(name="live", repository="repo-one")
    cache = KnowledgeIndexCache(tmp_path / "indexes", budget=budget(10), master=live)
    retired = entry(cache, "1" * 40, stale, age=100)
    active = entry(cache, "2" * 40, live, age=300)
    # The sidecar's claim was written while the master was active; the master completes after its
    # file was cached. The pass re-derives the state, so the completed master's file goes first
    # even though the live master's file is the older one -- and the live master keeps its floor.
    master_status(document, "Completed")
    assert cache.evict() == [retired]
    assert active.exists() and not retired.exists()
    (usage,) = cache.report().masters
    assert (usage.master, usage.active) == ("repo-one/live", True)


def test_an_active_master_above_its_ceiling_loses_its_least_recently_used_files(
    tmp_path: Path,
) -> None:
    cache = KnowledgeIndexCache(tmp_path / "indexes", budget=budget(35, guarantee=10, ceiling=20))
    oldest = entry(cache, "1" * 40, MasterClaim("live"), age=400)
    entry(cache, "2" * 40, MasterClaim("live"), age=300)
    entry(cache, "3" * 40, MasterClaim("live"), age=200)
    entry(cache, "4" * 40, MasterClaim("other"), age=100)
    # live holds 30 bytes against a 20-byte ceiling; its oldest file goes and the pass stops
    # under the budget, never below live's guarantee.
    assert cache.evict() == [oldest]
    assert cache.report().over_budget_bytes == 0


def test_an_active_master_is_never_evicted_below_its_guarantee(tmp_path: Path) -> None:
    cache = KnowledgeIndexCache(tmp_path / "indexes", budget=budget(30, guarantee=15, ceiling=30))
    first = entry(cache, "1" * 40, MasterClaim("live"), age=500)
    entry(cache, "2" * 40, MasterClaim("live"), age=400)
    entry(cache, "3" * 40, MasterClaim("live"), age=300)
    entry(cache, "4" * 40, MasterClaim("other"), age=200)
    entry(cache, "5" * 40, MasterClaim("other"), age=100)
    # One file fits: the next removal would put a master under its 15-byte floor, so the pass
    # keeps the floor and reports what is left over.
    assert cache.evict() == [first]
    report = cache.report()
    assert report.over_budget_bytes == 10
    assert report.shortfall_bytes == 0
    assert {one.master: one.bytes for one in report.masters} == {"live": 20, "other": 20}


def test_a_guarantee_shortfall_is_reported_and_no_master_is_evicted_below_its_floor(
    tmp_path: Path,
) -> None:
    cache = KnowledgeIndexCache(tmp_path / "indexes", budget=budget(20, guarantee=10, ceiling=10))
    files = [entry(cache, str(number) * 40, MasterClaim(f"master-{number}")) for number in range(4)]
    assert cache.evict() == []
    report = cache.report()
    assert report.total_bytes == 40
    assert report.over_budget_bytes == 20
    # Four 10-byte guarantees against a 20-byte budget: the shortfall is stated, not hidden.
    assert report.shortfall_bytes == 20
    assert all(path.exists() for path in files)


def test_a_shared_tree_counts_once_in_the_total_and_for_both_masters(tmp_path: Path) -> None:
    first = KnowledgeIndexCache(tmp_path / "indexes", master=MasterClaim("master-one"))
    path = native(first, "1" * 40)
    assert attribution.read(path) == (MasterClaim("master-one"),)
    second = KnowledgeIndexCache(first.directory, master=MasterClaim("master-two"))
    reused = second._reuse("1" * 40)
    assert reused is not None
    with reused as index:
        assert index.database_path == path
    assert attribution.read(path) == (MasterClaim("master-one"), MasterClaim("master-two"))
    report = first.report()
    size = path.stat().st_size
    assert report.total_bytes == size
    assert {
        one.master: (one.bytes, one.guarantee_bytes, one.ceiling_bytes, one.active)
        for one in report.masters
    } == {
        "master-one": (
            size,
            DEFAULT_PER_MASTER_GUARANTEE_BYTES,
            DEFAULT_PER_MASTER_CEILING_BYTES,
            True,
        ),
        "master-two": (
            size,
            DEFAULT_PER_MASTER_GUARANTEE_BYTES,
            DEFAULT_PER_MASTER_CEILING_BYTES,
            True,
        ),
    }
    assert report.unattributed_bytes == 0


def test_the_report_names_the_budget_each_master_and_the_last_decisions(tmp_path: Path) -> None:
    cache = KnowledgeIndexCache(tmp_path / "indexes", budget=budget(10, guarantee=4, ceiling=10))
    oldest = entry(cache, "1" * 40, MasterClaim("live"), age=300)
    entry(cache, "2" * 40, MasterClaim("live"), age=200)
    assert cache.evict() == [oldest]
    report = cache.report()
    assert (report.total_bytes, report.budget_bytes) == (10, 10)
    assert (report.guarantee_bytes, report.ceiling_bytes) == (4, 10)
    (usage,) = report.masters
    assert (usage.master, usage.bytes, usage.active) == ("live", 10, True)
    assert (usage.guarantee_bytes, usage.ceiling_bytes) == (4, 10)
    (decision,) = report.recent_decisions
    assert (decision.path, decision.reason, decision.bytes) == (oldest.name, "ceiling", 10)


def test_a_shared_files_attribution_stays_bounded(tmp_path: Path) -> None:
    index = tmp_path / "indexes" / "shared.sqlite"
    index.parent.mkdir()
    index.write_bytes(b"x")
    for number in range(MAX_ATTRIBUTED_MASTERS + 3):
        attribution.record(index, MasterClaim(f"master-{number}"))
    claims = attribution.read(index)
    assert len(claims) == MAX_ATTRIBUTED_MASTERS
    # The stalest claims drop first; the file itself is never rewritten unboundedly.
    assert [one.name for one in claims] == [
        f"master-{number}" for number in range(3, MAX_ATTRIBUTED_MASTERS + 3)
    ]
