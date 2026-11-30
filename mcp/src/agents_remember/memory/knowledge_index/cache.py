"""The index cache: one SQLite file per index format, record-model revision and tree key.

* **Where.** One directory under the coordination runtime, by default
  ``<coordination-root>/runtime/knowledge-index/`` (:func:`default_cache_directory`). A cache
  directory inside any Git working tree is refused, so an index file can never be staged or
  committed in a repository -- the code repository, the memory repository or any other.
* **What.** ``<format>+<model-revision>--<tree-key>.sqlite``: the index format and the parsed
  record model name the namespace, never the serving build. A code change reuses every index; a
  format or record-model change starts a new namespace and rebuilds. A file present for the key,
  of this index format and model, is reused; any other file at that name is rebuilt. The loaded
  build's source digest is written into the index metadata when a file is built and reported with
  the cache entry -- it is provenance, not a key. A build writes a temporary
  file in the same directory and renames it into place, so a reader never sees a half-built index.
  On a miss, callers in one process share the result of one build per destination. Cold lookups
  take one lock per index destination and recheck for reuse after entering it, so two destinations
  build at once while callers for one destination take turns. Publication and eviction take one
  directory guard, which never covers the build itself. If exclusion is unavailable or the lock
  wait reaches 60 seconds, the build still runs once within its process.
  A process without a loaded source digest never reuses a file; its private namespace is unique
  and its files remain available to readers that reopen the dataset, under the same eviction.
* **Freshness.** A lookup against a working tree recomputes the tree's key first
  (:meth:`KnowledgeIndexCache.for_directory`); the index opened is the one for that key and is
  checked against it on open, so an answer built for different content is never served.
* **Budget.** The cache holds at most ``max_bytes`` (16 GiB by default) and states a per-master
  guarantee (2 GiB) and ceiling (4 GiB) for every active master; a combination that cannot hold
  together (a guarantee above the ceiling, a ceiling above the total) is refused when the cache is
  built. A master is identified as ``<repo>/<master>``, so same-named masters of two repositories
  never share a usage, guarantee or ceiling. A file two masters read counts once in the total and
  once in each master's usage. When the total exceeds the budget: files no active master holds go
  first (those of retired or completed masters), least recently used first; then the least recently
  used files of active masters above their ceiling; then the least recently used files across active
  masters -- never below an active master's guarantee. A pass that cannot fit the guarantees keeps
  them and reports the shortfall. :meth:`KnowledgeIndexCache.report` states the total, the budget,
  each master's usage, guarantee and ceiling, and the last pass's decisions.
* **Ahead of a read.** :meth:`KnowledgeIndexCache.prewarm` builds one Git tree's index before any
  reader asks for it, through the same destination lock, temporary-file-then-rename and eviction a
  cold read takes. It is admitted only when its bytes fit the budget's free room, so a speculative
  build never evicts another entry, never breaks a guarantee and never leaves the cache over its
  total; a warm entry, a missing build identity and a refusal are answered as skips with reasons.
* **Current state.** The sidecar records the state its writer knew at the last hit or build; a pass
  or report re-derives each distinct master's state from the master's own document when it plans,
  so a master that completes after its indexes were cached is reclaimed first and keeps no
  guarantee. A master document that cannot be read keeps the master active: reclaiming a live
  master's files is the failure this state must not cause.
* **Eviction.** After a build, files unused for longer than ``max_age`` are removed before the
  budget's own order runs. Reuse refreshes a zero-byte ``.sqlite.used`` marker and records the
  serving master on a small bounded ``.sqlite.masters`` sidecar, preserving the index bytes and
  timestamps for readers. Existing markerless indexes retain their recorded mtime until first reuse
  creates the marker. The file just built or opened is never evicted; the byte budget still counts
  the SQLite files. Eviction also prunes temporary files whose builders are known to be gone. If a
  builder's process cannot be checked or another live process has taken its PID, its file stays
  until that process is known to have ended.

SQLite indexes can be rebuilt from their source trees. Keep the cache directory and its empty
``.<destination>.build.lock`` and ``.evict.lock`` files in place while any process can use the
cache: removing a lock file would let two callers hold two different files for one resource.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import stat
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Final, Literal
from uuid import uuid4

from agents_remember.errors import LockCapabilityError
from agents_remember.kernel.file_lock import exclusive_file_lock
from agents_remember.kernel.git_command import run_git
from agents_remember.memory.knowledge_index import attribution
from agents_remember.memory.knowledge_index import parse_cache as parse_caches
from agents_remember.memory.knowledge_index.attribution import MasterClaim
from agents_remember.memory.knowledge_index.budget import (
    RECENT_DECISION_LIMIT,
    BudgetReport,
    EvictionDecision,
    EvictionPass,
    IndexEntry,
    WorkingSetBudget,
    plan_eviction,
)
from agents_remember.memory.knowledge_index.budget import report as budget_report
from agents_remember.memory.knowledge_index.build import BuildReport, build_index
from agents_remember.memory.knowledge_index.query import IndexMismatchError, KnowledgeIndex
from agents_remember.memory.knowledge_index.schema import INDEX_FORMAT, RECORD_MODEL_REVISION
from agents_remember.memory.knowledge_index.tree import (
    MemoryTreeError,
    MemoryTreeSnapshot,
    directory_key,
    directory_snapshot,
    git_tree_snapshot,
)
from agents_remember.serving.build_info import process_serving_build

logger = logging.getLogger(__name__)

# The cache location under the coordination root: ``runtime/knowledge-index`` (a chosen spelling,
# beside the runtime's other untracked state; the coordination root is not a Git working tree).
CACHE_DIRECTORY_PARTS: Final = ("runtime", "knowledge-index")
# The age policy's default: a file unused for 14 days goes first. The working-set budget's own
# defaults (16 GiB total, 2 GiB guarantee, 4 GiB ceiling per active master) live in :mod:`.budget`.
DEFAULT_MAX_AGE_SECONDS: Final = 14 * 24 * 60 * 60
DEFAULT_BUDGET: Final = WorkingSetBudget()
_SUFFIX: Final = ".sqlite"
_USAGE_SUFFIX: Final = ".used"
# One build lock per index destination, beside the index; ``.evict`` is the directory-level guard
# that orders publication and eviction only.
_BUILD_LOCK_SUFFIX: Final = ".build"
_EVICT_LOCK_RESOURCE: Final = ".evict"
_BUILD_LOCK_WAIT_SECONDS: Final = 60
_TEMP_NAME = re.compile(r"\.(?:[0-9a-f]{40}|[0-9a-f]{64})\.([1-9][0-9]*)\.[0-9]+\.tmp")
_builds: dict[Path, Future[None]] = {}
_builds_guard = threading.Lock()
_active_temps: set[Path] = set()
_active_temps_guard = threading.Lock()


def default_cache_directory(coordination_root: Path) -> Path:
    """Return ``<coordination-root>/runtime/knowledge-index``."""

    return coordination_root.joinpath(*CACHE_DIRECTORY_PARTS)


def open_cached_index(directory: Path, key: str) -> KnowledgeIndex | None:
    """Open only this build's existing index, without writing cache bookkeeping."""
    digest = process_serving_build().source_digest
    if digest is None:
        return None
    return _open_cached_index(_cache_path(directory, key, index_namespace()), key)


def index_namespace() -> str:
    """The shared index namespace: the index format and the parsed record-model revision.

    Both parts are fixed for one build and neither is derived from the serving code, so a code
    change that leaves them unchanged reuses every index file. ``/`` is replaced because the
    format's version spelling contains one and must not create a subdirectory.
    """

    return f"{INDEX_FORMAT.replace('/', '-')}+{RECORD_MODEL_REVISION}"


def _cache_path(directory: Path, key: str, namespace: str) -> Path:
    return directory / f"{namespace}--{key}{_SUFFIX}"


def _open_cached_index(path: Path, key: str) -> KnowledgeIndex | None:
    if not path.is_file():
        return None
    try:
        return KnowledgeIndex(path, expected_key=key)
    except IndexMismatchError:
        return None


def _git_tree_id(repository: Path, revision: str) -> str:
    """The tree id ``revision`` names in ``repository``; a revision with no tree is refused here."""

    resolved = run_git(
        repository,
        ["--no-replace-objects", "rev-parse", "--verify", "--quiet", f"{revision}^{{tree}}"],
    )
    if resolved.returncode != 0:
        raise MemoryTreeError(f"{revision!r} names no Git tree in {repository}")
    return resolved.stdout.strip()


def _build_lock_path(destination: Path) -> Path:
    """The one build lock of one index destination: the resource beside the index it writes.

    :func:`exclusive_file_lock` guards a resource through its ``.lock`` sibling, so a destination
    ``<namespace>--<key>.sqlite`` builds under ``.<namespace>--<key>.build.lock``. The name derives
    from the destination, so two destinations never share a lock and a later build of one
    destination takes the same lock again.
    """

    return destination.with_name(f".{destination.stem}{_BUILD_LOCK_SUFFIX}")


@contextlib.contextmanager
def _directory_guard(directory: Path) -> Iterator[None]:
    """Order publication and eviction across destinations without serializing their builds.

    Each build does its expensive work under its own destination lock; only the rename into place
    and the pruning take this guard, so one build's eviction never runs beside another's
    publication. An ineffective guard leaves both safe to run on their own, exactly as an
    unavailable build lock does.
    """

    with contextlib.ExitStack() as lock:
        with contextlib.suppress(LockCapabilityError):
            lock.enter_context(
                exclusive_file_lock(
                    directory / _EVICT_LOCK_RESOURCE,
                    "knowledge index eviction",
                    deadline=time.monotonic() + _BUILD_LOCK_WAIT_SECONDS,
                )
            )
        yield


def _claim_build(destination: Path) -> tuple[Future[None], bool]:
    with _builds_guard:
        completion = _builds.get(destination)
        if completion is not None:
            return completion, False
        pending: Future[None] = Future()
        _builds[destination] = pending
        return pending, True


def _complete_build(
    destination: Path, completion: Future[None], error: BaseException | None
) -> None:
    with _builds_guard:
        del _builds[destination]
        if error is None:
            completion.set_result(None)
        else:
            completion.set_exception(error)


@dataclass(frozen=True)
class CacheOutcome:
    """How one lookup was served: the key, reuse, the build report, and the build's metadata.

    ``namespace`` names the file family (index format plus record-model revision) and
    ``serving_digest`` is the loaded build's source digest. Neither is part of the key.
    """

    key: str
    reused: bool
    report: BuildReport | None
    namespace: str
    serving_digest: str | None


@dataclass(frozen=True)
class PrewarmOutcome:
    """One speculative build ahead of a read: whether it ran, why it was skipped, or how it failed.

    ``bytes`` is the entry's size when the outcome left one behind, and ``seconds`` is the whole
    attempt (resolution, lock wait, build and publication) so a skip for an entry another builder
    published first still states what it cost.
    """

    state: Literal["ran", "skipped", "failed"]
    reason: str | None
    key: str | None
    bytes: int
    seconds: float
    detail: str | None = None


class KnowledgeIndexCache:
    """The cache directory and its policy. Lookups return an opened :class:`KnowledgeIndex`."""

    def __init__(
        self,
        directory: Path,
        *,
        max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS,
        budget: WorkingSetBudget = DEFAULT_BUDGET,
        master: MasterClaim | None = None,
    ) -> None:
        # The location is probed at its nearest existing ancestor *before* anything is created, so
        # a refused cache leaves no directory behind in a working tree.
        existing = directory.resolve()
        while not existing.exists() and existing != existing.parent:
            existing = existing.parent
        inside = run_git(existing, ["rev-parse", "--is-inside-work-tree"])
        if inside.returncode == 0 and inside.stdout.strip() == "true":
            raise MemoryTreeError(
                f"the index cache {directory} is inside a Git working tree; an index is never "
                "placed where it could be staged or committed"
            )
        directory.mkdir(parents=True, exist_ok=True)
        self.directory = directory.resolve()
        self.max_age_seconds = max_age_seconds
        self.budget = budget
        # The master this cache serves, when the caller knows one. A cache opened for no task
        # context (the operator command, a reader) records no attribution, so its files are the
        # first a budget pass reclaims; they are rebuildable and never protect anything else.
        self.master = master
        self._recent_decisions: tuple[EvictionDecision, ...] = ()
        self.last_outcome: CacheOutcome | None = None
        self._build_digest = process_serving_build().source_digest
        # One namespace serves every loaded build that shares the format and record model; a
        # process that cannot name itself gets a private one, so it never reuses another's file.
        self._namespace = (
            index_namespace() if self._build_digest is not None else f"private-{uuid4().hex}"
        )

    def path_for(self, key: str) -> Path:
        return _cache_path(self.directory, key, self._namespace)

    def for_directory(self, directory: Path) -> KnowledgeIndex:
        """Open the index of a working-tree directory's current captured state."""

        return self._lookup(directory_key(directory), partial(directory_snapshot, directory))

    def for_git_tree(self, repository: Path, revision: str) -> KnowledgeIndex:
        """Open the index of the Git tree ``revision`` names, read through Git objects."""

        key = _git_tree_id(repository, revision)
        return self._lookup(key, partial(git_tree_snapshot, repository, key))

    def misses_shared_index(self, repository: Path, revision: str) -> bool:
        """Whether a build here could publish an index another reader reuses for this tree.

        It asks the question ``for_git_tree`` asks first -- is there a valid file of this build's
        namespace for the tree's key -- without capturing the tree, touching the usage marker or
        building anything. A process without a loaded source digest reuses nothing (its namespace
        is its own), so it answers False: there is no shared index to wait for.
        """

        key = _git_tree_id(repository, revision)
        if self._build_digest is None:
            return False
        return _open_cached_index(self.path_for(key), key) is None

    def prewarm(self, repository: Path, revision: str) -> PrewarmOutcome:
        """Build one Git tree's index ahead of its first read; a skip or a failure is an answer.

        The build is the cold path a read takes -- the per-destination lock, a temporary file in
        this directory renamed into place under the directory guard, and the same eviction pass --
        and the published entry carries this cache's master attribution exactly as a read's build
        does, so the cache's own report counts it under that master.

        Speculative work is admitted only when its bytes fit the budget's free room: a prewarm
        never evicts another entry to make room, never breaks an active master's guarantee and
        never leaves the cache over its total, and the read that follows still builds on its own
        when this attempt is refused. A process that cannot name its build reuses nothing, so its
        private namespace makes a built file unreadable to every reader: that case is
        ``skipped: no-servable-build`` before any build starts.
        """

        started = time.monotonic()
        try:
            key = _git_tree_id(repository, revision)
        except (MemoryTreeError, OSError, ValueError) as error:
            return _failed("base-unreadable", None, started, str(error))
        try:
            return self._prewarm(key, repository, started)
        except (MemoryTreeError, OSError, ValueError) as error:
            return _failed("build-failed", key, started, str(error))
        except Exception as error:  # A speculative build reports its failure; it never raises.
            return _failed("build-failed", key, started, f"{type(error).__name__}: {error}")

    def _prewarm(self, key: str, repository: Path, started: float) -> PrewarmOutcome:
        """One resolved key: warm, locked, built aside, admitted, published (or skipped)."""

        if self._build_digest is None:
            return _skipped("no-servable-build", key, 0, started)
        destination = self.path_for(key)
        if _open_cached_index(destination, key) is not None:
            return _skipped("present", key, _size(destination), started)
        with contextlib.ExitStack() as lock:
            with contextlib.suppress(LockCapabilityError):
                lock.enter_context(
                    exclusive_file_lock(
                        _build_lock_path(destination),
                        "knowledge index prewarm",
                        deadline=time.monotonic() + _BUILD_LOCK_WAIT_SECONDS,
                    )
                )
            if _open_cached_index(destination, key) is not None:
                return _skipped("present", key, _size(destination), started)
            snapshot = git_tree_snapshot(repository, key)
            temporary, report = self._build_temporary(snapshot)
            try:
                with _directory_guard(self.directory):
                    size = _size(temporary)
                    if not self._admits(size):
                        return _skipped("budget", key, size, started)
                    index = self._publish_locked(snapshot.key, temporary, report)
                    index.close()
                    return _ran(key, _size(destination), started)
            finally:
                self._release_temporary(temporary)

    def _admits(self, size: int) -> bool:
        """Whether an entry of ``size`` fits the budget's free room without evicting anything."""

        used = sum(_size(path) for path in self.directory.glob(f"*{_SUFFIX}"))
        return size <= self.budget.max_bytes - used

    def evict(self, *, keep: Path | None = None) -> list[Path]:
        """Remove unused and excess indexes, and prune abandoned build files."""

        with _directory_guard(self.directory):
            return self._evict(keep=keep)

    def report(self) -> BudgetReport:
        """The budget state, read from the directory alone: no index is opened, built or evicted."""

        resolve = self._resolver()
        entries = [_entry(path, resolve) for path in sorted(self.directory.glob(f"*{_SUFFIX}"))]
        return budget_report(entries, self.budget, self._recent_decisions)

    def _resolver(self) -> Callable[[MasterClaim], MasterClaim]:
        """One pass's resolved claims: every distinct master's document is read once, bounded."""

        resolved: dict[str, MasterClaim] = {}

        def resolve(claim: MasterClaim) -> MasterClaim:
            if claim.identity not in resolved:
                resolved[claim.identity] = attribution.current(claim)
            return resolved[claim.identity]

        return resolve

    def _evict(self, *, keep: Path | None = None) -> list[Path]:
        """The pruning itself; its callers hold the directory guard that orders publication."""

        self._prune_usage()
        self._prune_attribution()
        self._prune_temporary()
        resolve = self._resolver()
        now = time.time()
        removed: list[Path] = []
        aged: list[EvictionDecision] = []
        survivors: list[Path] = []
        for path in sorted(self.directory.glob(f"*{_SUFFIX}"), key=_last_used):
            if path == keep:
                continue
            if now - _last_used(path) > self.max_age_seconds:
                size = _size(path)
                _remove_index(path)
                removed.append(path)
                aged.append(EvictionDecision(path.name, "age", size))
            else:
                survivors.append(path)
        entries = [_entry(path, resolve) for path in survivors]
        if keep is not None:
            entries.append(_entry(keep, resolve))
        eviction = plan_eviction(entries, self.budget, keep=keep)
        for entry in eviction.removed:
            _remove_index(entry.path)
            removed.append(entry.path)
        self._recent_decisions = (*aged, *eviction.decisions)[-RECENT_DECISION_LIMIT:]
        _log_pass(self.budget, eviction, removed=len(removed), aged=len(aged))
        return removed

    # -- internals -------------------------------------------------------------------------------

    def _lookup(self, key: str, capture: Callable[[], MemoryTreeSnapshot]) -> KnowledgeIndex:
        if self._build_digest is None:
            return self._build(capture())
        while True:
            index = self._reuse(key)
            if index is not None:
                return index
            destination = self.path_for(key)
            completion, is_builder = _claim_build(destination)
            if not is_builder:
                completion.result()
                continue
            try:
                result = self._build_cold(key, capture)
            except BaseException as error:
                _complete_build(destination, completion, error)
                raise
            _complete_build(destination, completion, None)
            if isinstance(result, KnowledgeIndex):
                return result
            # A working tree can change between the first key and the byte capture.
            # Its snapshot belongs to a different flight, and other callers keep their own key.
            key = result.key
            capture = partial(_captured_snapshot, result)

    def _build_cold(
        self, key: str, capture: Callable[[], MemoryTreeSnapshot]
    ) -> KnowledgeIndex | MemoryTreeSnapshot:
        destination = self.path_for(key)
        with contextlib.ExitStack() as lock:
            # The timeout is a capability-error subclass. Both leave the local flight in charge.
            with contextlib.suppress(LockCapabilityError):
                lock.enter_context(
                    exclusive_file_lock(
                        _build_lock_path(destination),
                        "knowledge index build",
                        deadline=time.monotonic() + _BUILD_LOCK_WAIT_SECONDS,
                    )
                )
            index = self._reuse(key)
            if index is not None:
                return index
            snapshot = capture()
            if snapshot.key != key:
                return snapshot
            return self._build(snapshot)

    def _reuse(self, key: str) -> KnowledgeIndex | None:
        if self._build_digest is None:
            return None
        path = self.path_for(key)
        index = _open_cached_index(path, key)
        if index is None:
            return None
        _touch_usage(path)
        _attribute(path, self.master)
        self.last_outcome = self._outcome(key, reused=True, report=None)
        return index

    def _outcome(self, key: str, *, reused: bool, report: BuildReport | None) -> CacheOutcome:
        """One cache entry: its key plus the namespace and loaded digest it was served under."""

        return CacheOutcome(
            key=key,
            reused=reused,
            report=report,
            namespace=self._namespace,
            serving_digest=self._build_digest,
        )

    def _build(self, snapshot: MemoryTreeSnapshot) -> KnowledgeIndex:
        temporary, report = self._build_temporary(snapshot)
        try:
            # The rename, the open and the pruning take turns across destinations: a build's
            # eviction must never unlink another build's index between its publication and its
            # open. The build's own work stays outside this guard.
            with _directory_guard(self.directory):
                return self._publish_locked(snapshot.key, temporary, report)
        finally:
            self._release_temporary(temporary)

    def _build_temporary(self, snapshot: MemoryTreeSnapshot) -> tuple[Path, BuildReport]:
        """Build one snapshot into a temporary file in this directory, tracked while it exists."""

        temporary = self.directory / f".{snapshot.key}.{os.getpid()}.{time.monotonic_ns()}.tmp"
        with _active_temps_guard:
            _active_temps.add(temporary)
        parse_cache = parse_caches.ParseCache(self.directory)
        try:
            return temporary, build_index(snapshot, temporary, parse_cache=parse_cache)
        except BaseException:
            self._release_temporary(temporary)
            raise
        finally:
            parse_cache.close()

    def _publish_locked(self, key: str, temporary: Path, report: BuildReport) -> KnowledgeIndex:
        """Rename a built temporary into place under the held directory guard, then evict."""

        destination = self.path_for(key)
        os.replace(temporary, destination)
        self.last_outcome = self._outcome(key, reused=False, report=report)
        _touch_usage(destination)
        _attribute(destination, self.master)
        index = KnowledgeIndex(destination, expected_key=key)
        self._evict(keep=destination)
        return index

    def _release_temporary(self, temporary: Path) -> None:
        try:
            _unlink(temporary)
        finally:
            with _active_temps_guard:
                _active_temps.discard(temporary)

    def _prune_usage(self) -> None:
        """A usage hint has no life after its index; deletion is safe for links too."""
        for marker in self.directory.glob(f"*{_SUFFIX}{_USAGE_SUFFIX}"):
            index = marker.with_name(marker.name.removesuffix(_USAGE_SUFFIX))
            if not index.is_file():
                with contextlib.suppress(OSError):
                    _unlink(marker)

    def _prune_attribution(self) -> None:
        """An attribution sidecar has no life after its index; deletion is safe for links too."""
        for marker in self.directory.glob(f"*{_SUFFIX}{attribution.MARKER_SUFFIX}"):
            index = marker.with_name(marker.name.removesuffix(attribution.MARKER_SUFFIX))
            if not index.is_file():
                with contextlib.suppress(OSError):
                    _unlink(marker)

    def _prune_temporary(self) -> None:
        for temporary in self.directory.glob(".*.tmp"):
            owner = _TEMP_NAME.fullmatch(temporary.name)
            if owner is not None and _builder_is_gone(temporary, int(owner[1])):
                with contextlib.suppress(OSError):
                    _unlink(temporary)


def _captured_snapshot(snapshot: MemoryTreeSnapshot) -> MemoryTreeSnapshot:
    return snapshot


def _ran(key: str, size: int, started: float) -> PrewarmOutcome:
    """One prewarm that published its entry, with the attempt's own duration."""

    return PrewarmOutcome("ran", None, key, size, time.monotonic() - started)


def _skipped(reason: str, key: str | None, size: int, started: float) -> PrewarmOutcome:
    """One prewarm that left nothing behind, naming why."""

    return PrewarmOutcome("skipped", reason, key, size, time.monotonic() - started)


def _failed(reason: str, key: str | None, started: float, detail: str) -> PrewarmOutcome:
    """One prewarm that could not build, naming the failure a maintainer can act on."""

    return PrewarmOutcome("failed", reason, key, 0, time.monotonic() - started, detail=detail)


def _builder_is_gone(temporary: Path, pid: int) -> bool:
    with _active_temps_guard:
        if temporary in _active_temps:
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except (OSError, OverflowError):
        pass
    return False


def _usage_path(path: Path) -> Path:
    return path.with_name(f"{path.name}{_USAGE_SUFFIX}")


def _touch_usage(path: Path) -> None:
    """Update only our private regular marker; an unavailable hint never fails a read."""
    with contextlib.suppress(OSError):
        descriptor = os.open(
            _usage_path(path),
            os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
            0o600,
        )
        try:
            current = os.fstat(descriptor)
            if stat.S_ISREG(current.st_mode) and current.st_nlink == 1:
                os.utime(descriptor, None)
        finally:
            os.close(descriptor)


def _remove_index(path: Path) -> None:
    _unlink(path)
    attribution.forget(path)
    with contextlib.suppress(OSError):
        _unlink(_usage_path(path))


def _entry(path: Path, resolve: Callable[[MasterClaim], MasterClaim]) -> IndexEntry:
    """One index file for one eviction pass or report: bytes, recency, current master claims."""

    return IndexEntry(
        path=path,
        bytes=_size(path),
        last_used=_last_used(path),
        masters=tuple(resolve(claim) for claim in attribution.read(path)),
    )


def _attribute(path: Path, claim: MasterClaim | None) -> None:
    """Record the cache's master on the file; a cache opened for no master records nothing."""
    if claim is not None:
        attribution.record(path, claim)


def _log_pass(budget: WorkingSetBudget, eviction: EvictionPass, *, removed: int, aged: int) -> None:
    """One structured line per eviction pass: what it removed and what it could not fit."""
    logger.info(
        "knowledge index eviction pass",
        extra={
            "removed": removed,
            "aged": aged,
            "budgetBytes": budget.max_bytes,
            "overBudgetBytes": eviction.over_budget_bytes,
            "shortfallBytes": eviction.shortfall_bytes,
        },
    )


def _last_used(path: Path) -> float:
    try:
        marker = _usage_path(path).lstat()
        return marker.st_mtime if stat.S_ISREG(marker.st_mode) and marker.st_nlink == 1 else 0.0
    except FileNotFoundError:
        # Runtime indexes created before usage markers stored recency in their own mtime.
        # Read that value only until their first successful reuse creates a marker.
        try:
            return path.stat().st_mtime
        except OSError:
            return 0.0
    except OSError:
        return 0.0


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _unlink(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        path.unlink()
