"""Change-driven projection pacing: the debounced input watcher + the wake scheduler.

260712-PTS-L3: the projector used to re-project the whole world unconditionally every
``--interval`` seconds (production 1.0s) even when nothing changed -- ~160% steady CPU on
a quiet-but-large tree. This module makes waking *change-driven*: a filesystem watcher
(``watchfiles``, inotify-backed) over the projection's actual input surfaces feeds a
small debounce/coalesce state machine (:class:`ChangePacer`), and a slow heartbeat
covers everything a watcher cannot see. Each accepted path now carries its reader domain
through the pacer so unrelated inputs stay retained instead of rebuilding the whole world.

The authoritative input list (R1), derived reader-by-reader from
``observer.projection_store.project_and_write``:

==============================================  =================================================
watched root                                    readers it feeds
==============================================  =================================================
``TaskInputPlan`` shallow directories           native task sources, contracts and engine facts
the host's ``activity_location(config)``       native host activity publication
``<obs>/workspace``                             attention dismissals
``<obs>/drift``                                 read_drift_snapshots
``<coord>/temp/worktree-start``                 read_start_progress_entries
``<coord>/temp/tool-reports``                   read_tool_reports
``<coord>/controlplane/atomic-series-activation``  native pause records (attent. control plane)
``<coord>/controlplane`` (non-recursive)        the terminal notice store
``<coord>/temp`` (non-recursive)                the held-message queue (attent. held stores)
==============================================  =================================================

(``<obs>`` = ``<coord>/logs/observer``.) The last three roots are the native attention
stores the queue reads beside the host publication (L190-R1-F10). Two of them are watched
**without recursion** on a second lane of the same generation: their parent directories are
bounded (one small JSON file each) but their subtrees are not -- ``<coord>/temp`` carries the
product's scratch trees (hundreds of thousands of files on a busy installation) and
``<coord>/controlplane`` carries the lifecycle archives. Recursing into either would register
the whole tree with inotify, exactly the watch cost this module exists to remove; watching the
parent shallowly sees the one store file each reader consumes. The activation records are a
single directory of at most ``MAX_PAUSE_RECORDS`` small files, so that one is watched
recursively like every other root.

Deliberately NOT watched -- heartbeat-covered blind spots:

* the per-repo memory roots (route coverage / ledgers): they sit
  behind ``REPO_SURFACE_REFRESH_TTL_SECONDS`` already, and their onboarding trees
  are large, so their freshness bound is TTL + heartbeat;
* landing state: an in-memory 30s git-derived refresher with no file signal;
* the entire ``worktrees/`` tree: the checkouts are ~50k dirs (recursive watching would
  re-create the scan cost this change removes), and the worktree state it holds churns on
  every write that is unreadable to the daemon user -- watching it crashed the watcher on
  permission-denied and would have re-projected on WAL writes.

Self-trigger safety: the projection's own per-tick outputs (``latest-state.json`` /
``latest-metrics.json`` and their ``*.tmp`` siblings) live at the observer root, *outside*
every watched subdirectory, so a tick cannot re-wake itself. Inside ``<obs>/workspace``
the non-input churn (the raw event river + cursor/lock) is name-filtered, and the
lockfiles are suffix-filtered in every watched directory -- including the two native stores
added for L190-R1-F10 (``attention-notices.json.lock``, ``held-message-queue.json.lock``):
every durable-store append and every rewrite opens one ``a+b``, and none is an input. TTL-gated
writers that run inside a tick (event retention) cost at most
one debounced echo tick per TTL window, whose diff emits nothing. The same bound covers the one
native write a tick can make: settling an interrupted terminal notice rewrites the notice store
through the writer it shares with the worktree operations (so it carries no own-write note), and
the echo tick that follows publishes the state the settling tick already produced.

Freshness bounds (unchanged SSE semantics): a write into a quiet world becomes an SSE
delta within ``debounce + projection time``. Live ticks rest after completing for the greater
of ``--interval`` and their duration capped at 3s, so sustained changes cannot keep the
projection continuously occupying the interpreter. Changes during a tick or its rest remain
pending; the rest adds at most 3s at the default interval, on top of running/next tick times.
With no writes at all, ``/api/state`` staleness -- and every
time-*derived* field or state flip (``ageSeconds``/``staleSeconds``, stale/overdue decays) --
is bounded by the heartbeat (R3/R4; default :data:`DEFAULT_HEARTBEAT_SECONDS`). The
volatile age fields were already stripped from the delta stream and advanced client-side
(``dashboard/src/data/servedAges.ts``), so heartbeat-cadence refresh does not change what
an SSE client displays between emissions.

Failure posture: ``watchfiles`` missing or a crashed watch degrades LOUDLY (error log)
to interval-driven full refreshes and keeps retrying; zero watchable roots also retain full
refreshes. Completed ticks still rest, so failed notifications cannot restore continuous work.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path
from time import time as _wall_now
from typing import TYPE_CHECKING, Protocol

from agents_remember.controlplane.held_store_discovery import (
    SKIPPED_RECEIPT_DIRS,
    receipt_holder_chain,
)
from agents_remember.kernel.file_lock import lock_path_for
from agents_remember.kernel.own_writes import OWN_WRITES
from agents_remember.observer.store import WORKSPACE_CURSOR_FILE, WORKSPACE_LOCK_FILE
from agents_remember.serving.background_accounting import (
    OWNER_PROJECTION,
    BackgroundLedger,
    measured,
    offload,
)
from agents_remember.serving.projections.paths import (
    drift_snapshot_dir,
    observer_logs_root,
)
from agents_remember.serving.projections.projection_inputs import (
    ALL_PROJECTION_DOMAINS,
    HEALING_PROJECTION_DOMAINS,
    ProjectionDomain,
)
from agents_remember.serving.projections.projection_store import (
    LATEST_METRICS,
    LATEST_STATE,
)
from agents_remember.serving.projections.task_input_plan import (
    TaskInputPlan,
    task_input_plan,
)
from agents_remember.serving.series_preparation_events import offer_series_changes

if TYPE_CHECKING:
    from collections.abc import Callable

    from watchfiles import Change

    from agents_remember.kernel.primitives.runtime_config import (
        McpRuntimeConfig,
    )

try:  # R7: a missing wheel must degrade the daemon loudly, never crash it at import time.
    import watchfiles
except ImportError:  # pragma: no cover - exercised via the injected-None tests
    watchfiles = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

#: Where the configured host publishes its activity for this configuration, read per use; ``None``
#: when it publishes none. The composition supplies the host's own reader.
type ActivityLocation = Callable[[McpRuntimeConfig], Path | None]


def _native_kind(change: object) -> str | None:
    """The watchfiles change kind as a plain string, None when unrecognized (F07).

    Duck-typed (``Change`` is only imported for typing and the wheel may be absent
    in tests): anything without a ``name`` reads as an unknown kind, which the echo
    decision treats with the legacy typeless semantics.
    """
    name = getattr(change, "name", None)
    kind = name.lower() if isinstance(name, str) else None
    return kind if kind in ("added", "modified", "deleted") else None


#: Idle re-projection cadence (R3): the self-heal bound for watcher blind spots and the
#: resolution of time-derived projection fields (R4). Configurable via ``--heartbeat``.
DEFAULT_HEARTBEAT_SECONDS = 15.0

#: Settle window after the last observed change before projecting (R2): long enough to
#: coalesce a multi-file write burst, short enough to feel immediate on the dashboard.
DEBOUNCE_SECONDS = 0.1

# A slow projection must yield time to request threads, without adding an unbounded
# scheduler delay to the dashboard's next state update.
MAX_PROJECTION_REST_SECONDS = 3.0

#: How the raw watchfiles batches are grouped before they reach the pacer. The library
#: default (1600ms) could delay first detection beyond the 1s max-delay bound under
#: sustained writes, so batching is kept well under ``--interval``.
_AWATCH_DEBOUNCE_MS = 200
_AWATCH_STEP_MS = 50

#: Cadence for re-deriving the watch-root set (new worktree groups / newly created input
#: dirs) and for retrying after a watch failure. Gaps in between are heartbeat-covered.
WATCH_REFRESH_SECONDS = 30.0

#: Basenames excluded everywhere (defensive: the projection's own atomic outputs).
_EXCLUDED_NAMES = frozenset({LATEST_STATE, LATEST_METRICS})

#: ``<obs>/workspace`` files that are NOT projection inputs: the raw event river (served
#: by ``/api/events``, never read by ``project_and_write``) with its cursor + lock. The
#: control-plane lockfiles are filtered by suffix instead -- see
#: :data:`_DURABLE_LOG_LOCK_SUFFIX`.
_EXCLUDED_WORKSPACE_NAMES = frozenset(
    {
        "events.jsonl",
        WORKSPACE_CURSOR_FILE,
        WORKSPACE_LOCK_FILE,
    }
)

#: The suffix ``kernel.file_lock.lock_path_for`` appends to a guarded resource's whole name,
#: DERIVED from that function rather than spelled out, so the filter cannot fall out of step
#: with the lock naming.
#:
#: Every durable rewrite takes its sibling lock, including attention cleanup and the two
#: native stores watched here (``attention-notices.json.lock``, ``held-message-queue.json.lock``).
#: These lockfiles are never projection inputs, wherever the store lives -- and a lock
#: acquisition must never wake the projector, or every reader visit would echo one.
_LOCK_SUFFIX = lock_path_for(Path("resource")).name.removeprefix("resource")


def attention_activation_root(config: McpRuntimeConfig) -> Path:
    """The one directory of native atomic-series activation records (the pause facts)."""

    return config.coordination_root / "controlplane" / "atomic-series-activation"


def attention_controlplane_root(config: McpRuntimeConfig) -> Path:
    """The control plane's own directory: the terminal notice store sits directly in it."""

    return config.coordination_root / "controlplane"


def attention_held_root(config: McpRuntimeConfig) -> Path:
    """The held-message queue's parent: every hold and every drain writes the queue.

    The delivery machinery names a holder in this queue when it takes a message and forgets
    it when the store empties (``note_held_receipt`` / ``forget_held_receipt``), so the
    recipient stores the reader visits are reached without watching the per-worktree
    ``.ar-product/held-messages`` trees. A withdrawal rewrites the store and its receipt line
    without a queue write; it is covered by the next held-domain event or, at the latest, the
    five-minute full refresh -- the same bound every un-watched scratch surface keeps.
    """

    return config.coordination_root / "temp"


#: The directory `cli/role_launch_receipts.py` writes per-request role receipts into; a named
#: receipt is also a held-message receipt, so its write is a held-domain event (L190-R1-F10).
HELD_RECEIPT_DIRECTORY = "paseo-native-executions"


def held_receipt_root(config: McpRuntimeConfig) -> Path:
    """Watch taskless receipts here, including withdrawals.

    Task-bound receipts are already covered by the task input plan.
    """

    return config.coordination_root / "notes" / "reports" / HELD_RECEIPT_DIRECTORY


def is_held_receipt(path: Path) -> bool:
    """Whether one path is the held-message receipt of a seat (task-bound or taskless).

    The held reader is woken by these writes because the store itself sits in a workspace
    product tree the projection deliberately does not watch, while every store mutation is
    accompanied by a receipt write here.
    """

    parts = path.parts
    if path.suffix != ".json":
        return False
    holder = ("notes", "reports", HELD_RECEIPT_DIRECTORY)
    for index in range(len(parts) - len(holder)):
        end = index + len(holder)
        if parts[index:end] == holder:
            return SKIPPED_RECEIPT_DIRS.isdisjoint(parts[end:-1])
    return False


def _fixed_shallow_roots(config: McpRuntimeConfig) -> frozenset[Path]:
    """The roots watched **without** recursion (L190-R1-F10).

    These two parents are bounded directories (one small store file each) whose subtrees are
    not: recursing into them would register the product's scratch trees and the lifecycle
    archives with the kernel watcher. The rest of :func:`projection_watch_plan` stays
    recursive, as it always was.
    """

    return frozenset({attention_controlplane_root(config), attention_held_root(config)})


def _fixed_projection_roots(
    config: McpRuntimeConfig, activity_location: ActivityLocation | None = None
) -> list[Path]:
    """The currently-existing watch roots, derived from what ``project_and_write`` reads.

    Only existing input roots are returned (``watchfiles`` refuses missing paths); dirs
    that appear later are picked up by the periodic watch-set refresh. See the module
    docstring for the reader-by-reader derivation and the deliberate omissions.
    """
    coordination_root = config.coordination_root
    observer = observer_logs_root(coordination_root)
    candidates: list[Path] = [
        observer / "workspace",
        drift_snapshot_dir(coordination_root),
        coordination_root / "temp" / "worktree-start",
        coordination_root / "temp" / "tool-reports",
        # L190-R1-F10: the native attention stores, on their real paths. The two parents are
        # partitioned out to the shallow lane by the plan's shallow set.
        attention_activation_root(config),
        attention_controlplane_root(config),
        attention_held_root(config),
        # L190-R1-F10: taskless held receipts, so a withdrawal outside a queue write still
        # reaches the held reader. The task-bound shape is already under ``tasks``.
        held_receipt_root(config),
    ]
    activity = activity_location(config) if activity_location is not None else None
    if activity is not None:
        candidates.append(activity)
    # Deliberately NOT under coordination_root/worktrees: the checkouts are ~50k dirs
    # (recursive watching would recreate the scan cost this module removes) and worktree
    # working-tree churn is not a projection input.
    return [path for path in candidates if path.exists()]


@dataclass(frozen=True)
class ProjectionWatchPlan:
    task_inputs: TaskInputPlan
    receipt_chain: tuple[Path, ...]
    roots: tuple[Path, ...]
    shallow: frozenset[Path]
    task_directories: frozenset[Path] = field(init=False, compare=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "task_directories",
            frozenset(node.path for node in self.task_inputs.directories),
        )

    def topology_candidate(self, path: Path) -> bool:
        return self.task_inputs.topology_candidate(path) or path in self.receipt_chain

    def topology_change(self, path: Path, *, is_directory: bool) -> bool:
        return self.task_inputs.topology_change(path, is_directory=is_directory) or (
            path in self.receipt_chain and (is_directory or path in self.roots)
        )

    def admits_file(self, path: Path) -> bool:
        if path.is_relative_to(self.receipt_chain[-1]):
            return is_held_receipt(path.relative_to(self.receipt_chain[0]))
        if path.parent in self.task_directories:
            return self.task_inputs.accepts_file(path)
        return path.parent not in self.receipt_chain[:-1]


def projection_watch_plan(
    config: McpRuntimeConfig, activity_location: ActivityLocation | None = None
) -> ProjectionWatchPlan:
    tasks = task_input_plan(config.coordination_root / "tasks", include_series_refs=True)
    if not tasks.complete:
        raise OSError("task input discovery incomplete: " + "; ".join(tasks.errors))
    chain = receipt_holder_chain(config.coordination_root)
    discovery = tuple(path for path in chain[:-1] if path.is_dir())
    roots = (
        set(_fixed_projection_roots(config, activity_location))
        | set(tasks.shallow_dirs)
        | set(discovery)
    )
    shallow = _fixed_shallow_roots(config) | frozenset(tasks.shallow_dirs) | frozenset(discovery)
    return ProjectionWatchPlan(tasks, chain, tuple(sorted(roots)), shallow)


def _judge_planned_changes(changes: set[tuple[Change, str]], plan: ProjectionWatchPlan):
    semantic: set[tuple[Change, str]] = set()
    topology = False
    replace_watch = False
    for change, raw in changes:
        path = Path(raw)
        if plan.topology_candidate(path):
            try:
                directory = stat.S_ISDIR(path.stat().st_mode)
            except FileNotFoundError:
                directory = False
            except OSError:
                # Failed classification requests the authoritative off-loop re-derive.
                topology = True
                replace_watch = True
                continue
            if (
                not directory or _native_kind(change) != "modified" or path not in plan.roots
            ) and plan.topology_change(path, is_directory=directory):
                topology = True
                replace_watch |= directory or path in plan.roots
            # Directory topology never enters a supposedly complete file sample.
            if directory or path in plan.roots:
                continue
        if plan.admits_file(path) and is_projection_input_event(raw):
            semantic.add((change, raw))
    paths, deferred, overflow = _judge_input_changes(semantic)
    return paths, deferred, overflow, topology, replace_watch


def is_projection_input_event(path: str) -> bool:
    """Filter one raw watch event down to genuine projection inputs.

    Drops atomic-write temp files, dot-prefixed sidecar temps, the projection's own outputs,
    every lockfile (:data:`_LOCK_SUFFIX`, in any watched directory), and the ``workspace/``
    non-input churn (see :data:`_EXCLUDED_WORKSPACE_NAMES`).

    Drops directory events (F08/L166): a directory mtime change carries no content no
    reader consumes -- every file write inside a watched root would otherwise wake the
    projector twice (once for the file, once for its parent). An unstatable path fails
    open to admission: a deleted file must still invalidate, and the own-echo decision
    below disposes of our own files.
    """
    name = os.path.basename(path.rstrip("/\\"))
    if name.endswith(".tmp") or name.startswith("."):
        return False
    if name.endswith(_LOCK_SUFFIX):
        return False
    if name in _EXCLUDED_NAMES:
        return False
    if name in _EXCLUDED_WORKSPACE_NAMES:
        parent = os.path.basename(os.path.dirname(path))
        if parent == "workspace":
            return False
    try:
        if os.path.isdir(path):
            return False
    except OSError:
        pass
    return True


def projection_domains_for_paths(
    config: McpRuntimeConfig,
    paths: set[str],
    activity_location: ActivityLocation | None = None,
) -> frozenset[ProjectionDomain]:
    """Map accepted watcher paths to the reader domains they invalidate.

    Watch roots are intentionally explicit. If an accepted path does not match one of
    them, return every domain: watcher reconciliation must fail open to a full refresh,
    never silently retain an input whose source mapping was missed.
    """
    coordination_root = config.coordination_root.resolve()
    observer = observer_logs_root(coordination_root).resolve()
    roots = [
        (coordination_root / "tasks", ProjectionDomain.TASKS),
        (observer / "workspace", ProjectionDomain.WORKSPACE),
        (drift_snapshot_dir(coordination_root), ProjectionDomain.DRIFT),
        (
            coordination_root / "temp" / "worktree-start",
            ProjectionDomain.START_PROGRESS,
        ),
        (
            coordination_root / "temp" / "tool-reports",
            ProjectionDomain.TOOL_REPORTS,
        ),
        (
            coordination_root / "controlplane",
            ProjectionDomain.ATTENTION_CONTROLPLANE,
        ),
        (
            coordination_root / "temp",
            ProjectionDomain.ATTENTION_HELD,
        ),
        (held_receipt_root(config), ProjectionDomain.ATTENTION_HELD),
    ]
    activity = activity_location(config) if activity_location is not None else None
    if activity is not None:
        roots.append((activity.resolve(), ProjectionDomain.HOST_ACTIVITY))
    domains: set[ProjectionDomain] = set()
    for raw_path in paths:
        path = Path(raw_path).resolve()
        matched = False
        for root, domain in roots:
            if path == root or root in path.parents:
                domains.add(domain)
                matched = True
                # L190-R1-F10: a held receipt also invalidates the held reader, whichever root
                # happens to hold it first -- the task-bound shape lives under ``tasks``, so
                # stopping at that root used to drop the receipt's held meaning entirely.
                receipt_path = path.relative_to(root) if domain is ProjectionDomain.TASKS else path
                if is_held_receipt(receipt_path):
                    domains.add(ProjectionDomain.ATTENTION_HELD)
                break
        if not matched:
            return ALL_PROJECTION_DOMAINS
    return frozenset(domains)


@dataclass(frozen=True)
class ProjectionWake:
    """One due projection, the reader domains accumulated for it, and the paths behind them.

    ``paths`` is a bounded sample of the accepted watcher paths that woke this
    projection (at most :data:`WAKE_PATH_SAMPLE`); ``path_count`` is how many
    there were in total. The sample is what the background ledger records as
    "which path woke it" (MIK-R81 rule 1); the count is what the quiet-window
    measurement counts (MIK-R81 rule 2).

    ``generation`` is the pacer's change generation when the wake was issued. The run loop
    hands it back to :meth:`ChangePacer.acknowledge` after a successful tick; a wake from
    an older generation (changes arrived during the tick, or the tick failed and never
    acknowledged) keeps its domains outstanding instead of dropping them (MIK-R81 rule 6).
    """

    reason: str
    domains: frozenset[ProjectionDomain]
    paths: tuple[str, ...] = ()
    path_count: int = 0
    generation: int = 0
    # Whether ``paths`` holds every distinct path behind the wake (F09): the sample
    # is bounded, so a wake with more distinct paths than the sample (or paths dropped
    # at the pacer cap) must not drive path-directed incremental readers — they fall
    # back to the full domain re-read instead of certifying a partial one.
    paths_complete: bool = False


#: How many waking paths one wake carries as its sample; the rest is a count.
WAKE_PATH_SAMPLE = 20

#: How many waking paths the pacer accumulates between wakes; beyond this the
#: sample stops growing but the count keeps the total honest.
PACER_PATH_CAP = 256


def _judge_input_changes(
    changes: set[tuple[Change, str]],
) -> tuple[set[str], set[tuple[Change, str]], bool]:
    """File checks run in the drained worker; pending effects survive the next native pass."""
    paths: set[str] = set()
    deferred: set[tuple[Change, str]] = set()
    overflow = False
    for change, path in changes:
        own = OWN_WRITES.is_own_echo(path, _native_kind(change))
        if own is None:
            if len(deferred) < PACER_PATH_CAP:
                deferred.add((change, path))
            else:
                overflow = True
        elif not own:
            paths.add(path)
    return paths, deferred, overflow


class WakeTarget(Protocol):
    """What a watcher drives: the pacer's change/health inputs (structural, test-fakeable)."""

    def notify_change(
        self,
        domains: frozenset[ProjectionDomain] = ALL_PROJECTION_DOMAINS,
        paths: frozenset[str] = frozenset(),
    ) -> None: ...

    def set_watcher_healthy(self, healthy: bool) -> None: ...


class ChangeWatch(Protocol):
    """Structural contract for projection change watchers (the projector's seam).

    Mirrors ``LandingStateRefresh``: the projector owns the task lifecycle, tests inject
    fakes, and :class:`ProjectionInputWatcher` is the live implementation.
    """

    def bind_series_changed(self, callback: Callable[[str, str], bool]) -> None: ...

    async def run(self, pacer: WakeTarget) -> None: ...


#: A lost watch event heals within this bound (MIK-R81 rule 5): at least this
#: often one tick refreshes every domain, whatever the watcher saw or missed.
FULL_REFRESH_SECONDS = 300.0


class ChangePacer:
    """The wake scheduler: change-or-heartbeat waiting with debounce, max-delay and floor.

    One instance belongs to one projector run loop. The watcher task feeds it
    (:meth:`notify_change` / :meth:`set_watcher_healthy`); the run loop awaits
    :meth:`wait` once per tick. Scheduling rules (all monotonic-clock):

    * **floor** -- never two projections closer than ``interval`` apart; after a completed
      projection, also rest for ``max(interval, min(duration, 3s))``;
    * **debounce** -- a change projects ``debounce`` after the *last* change of its burst;
    * **max delay** -- a sustained burst still projects within ``max_delay`` (= ``interval``)
      of its *first* change, subject to the floor and completed projection's rest;
    * **task change** -- once per rest window, a task/host invalidation can run one interval
      after arrival; the original rest still holds further events, even after a quick early tick;
    * **heartbeat** -- with no changes, project every ``heartbeat`` seconds (R3/R4);
    * **degraded** -- while the watcher is unhealthy, request full refreshes at the
      interval floor, still subject to the completed projection's rest.
    """

    def __init__(
        self,
        *,
        interval: float,
        heartbeat: float = DEFAULT_HEARTBEAT_SECONDS,
        debounce: float = DEBOUNCE_SECONDS,
        max_delay: float | None = None,
    ) -> None:
        self._interval = max(interval, 0.0)
        self._heartbeat = max(heartbeat, self._interval)
        self._debounce = min(debounce, self._interval) if self._interval > 0 else debounce
        self._max_delay = max_delay if max_delay is not None else self._interval
        self._event = asyncio.Event()
        self._first_pending: float | None = None
        self._last_pending: float | None = None
        self._pending_domains: set[ProjectionDomain] = set()
        self._pending_paths: list[str] = []
        self._pending_path_count = 0
        # Distinct paths behind the pending wake, in first-seen order (F09): the wake
        # sample is drawn from these, so completeness is decided on distinct paths,
        # not on repeated notifications of the same file. Bounded by the same cap.
        self._pending_distinct_paths: list[str] = []
        self._pending_distinct_set: set[str] = set()
        # Whether paths were dropped at the pacer cap: the wake sample is then
        # partial however small it looks, so incremental readers must fall back.
        self._pending_paths_dropped = False
        # Start degraded: until the watcher reports its watches established, pace at the
        # fixed interval so there is no detection blind spot at boot (heartbeat would be
        # too slow a floor for changes racing the watcher startup).
        self._watcher_healthy = False
        # Whether the watcher ever reported unhealthy after booting: only a real
        # outage (down, then up) reconciles (F06). The boot flip from the initial
        # degraded state establishes the watches; nothing was watched yet, so no
        # coverage was missed and no every-domain re-cover is owed.
        self._saw_unhealthy = False
        # Whether an every-domain publication succeeded while degraded: the flip back to
        # healthy reconciles (re-covers every domain) only when the outage published no
        # full refresh, because interval fulls already covered what the watcher missed.
        self._full_published_while_degraded = False
        # One-shot recovery demand (F06): set on an uncovered down→up flip, consumed
        # by the next every-domain wake. While set, the next eligible wake is a full
        # refresh even with empty pending: changes may have gone unwatched during the
        # outage, so heartbeat-with-empty-domains must not stand in for the heal.
        self._recover_full = False
        # When the watcher last stopped being healthy, as wall-clock seconds, or None
        # while it is healthy: the served state says whether the watcher is running,
        # and since when it is not (MIK-R81 rule 5). Read through a direct binding
        # (not the module's ``time`` global) so wall-clock stamps keep working where
        # tests freeze the monotonic clock.
        self._watcher_down_since: float | None = _wall_now()
        self._last_wake = time.monotonic()
        self._not_before = self._last_wake
        # When the last every-domain refresh woke, monotonic: the 5-minute heal bound
        # (MIK-R81 rule 5) is measured from full wakes, not from wall-clock ticks, so a
        # long projection cannot silently stretch it.
        self._last_full_wake = self._last_wake
        # Change generation for wake acknowledgement (MIK-R81 rule 6): bumped on every
        # accepted change or health flip, snapshotted into each wake, compared back in
        # acknowledge so a failed tick's domains stay outstanding.
        self._generation = 0
        self._early_deadline: float | None = None
        self._early_window_end = self._last_wake
        self._early_used_until = self._last_wake

    def projection_completed(self, duration: float) -> None:
        """Give request threads a bounded rest after a live tick, including a failed tick."""
        rest = max(self._interval, min(duration, MAX_PROJECTION_REST_SECONDS))
        self._not_before = max(self._not_before, time.monotonic() + rest)

    def notify_change(
        self,
        domains: frozenset[ProjectionDomain] = ALL_PROJECTION_DOMAINS,
        paths: frozenset[str] = frozenset(),
    ) -> None:
        """Record a (batch of) input change(s); wakes :meth:`wait` to reschedule."""
        now = time.monotonic()
        if self._first_pending is None:
            self._first_pending = now
        self._last_pending = now
        self._pending_domains.update(domains)
        if domains and not paths:
            self._pending_paths_dropped = True
        self._pending_path_count += len(paths)
        for path in sorted(paths):
            if len(self._pending_paths) >= PACER_PATH_CAP:
                self._pending_paths_dropped = True
                break
            self._pending_paths.append(path)
            if path not in self._pending_distinct_set:
                self._pending_distinct_set.add(path)
                self._pending_distinct_paths.append(path)
        self._generation += 1
        if (
            self._early_deadline is None
            and self._early_used_until <= now < self._not_before
            and domains & {ProjectionDomain.TASKS, ProjectionDomain.HOST_ACTIVITY}
        ):
            self._early_deadline = now + self._interval
            self._early_window_end = self._not_before
        self._event.set()

    def _with_rest_exception(self, deadline: float) -> float:
        """An input can shorten one rest; it cannot move an already earlier ordinary wake."""
        if self._early_deadline is None:
            return deadline
        return min(deadline, max(self._last_wake + self._interval, self._early_deadline))

    def set_watcher_healthy(self, healthy: bool) -> None:
        """Flip between change-driven and interval-driven full-refresh pacing."""
        if healthy == self._watcher_healthy:
            if not healthy and self._watcher_down_since is None:
                self._watcher_down_since = _wall_now()
                self._saw_unhealthy = True
            return
        was_healthy = self._watcher_healthy
        self._watcher_healthy = healthy
        # The served state names since when the watcher is down (MIK-R81 rule 5):
        # the stamp is taken on the transition, in wall-clock for the wire.
        self._watcher_down_since = None if healthy else _wall_now()
        if not healthy:
            self._saw_unhealthy = True
            self._full_published_while_degraded = False
        elif not was_healthy and self._saw_unhealthy and not self._full_published_while_degraded:
            # Reconcile (F06): no every-domain publication covered the outage, so
            # changes may have gone unwatched — the next eligible wake is a full
            # refresh instead of trusting the possibly-incomplete pending set (or
            # a heartbeat with empty domains). An outage whose interval fulls
            # published needs no reconcile: they already healed it. The boot flip
            # from the initial degraded state never reconciles (see _saw_unhealthy).
            self._recover_full = True
        self._generation += 1
        self._event.set()

    def note_failed_full(self, wake: ProjectionWake) -> None:
        """Keep a failed interval/full wake's domains outstanding (MIK-R81 rule 6).

        A failed tick never acknowledges, so change wakes lose nothing. An
        interval/full wake may have found an empty pending set; retain exactly
        that wake's domains so the next eligible same-pacer cycle retries them
        instead of a heartbeat with empty domains. The failed wake also leaves
        path coverage incomplete for that retry.
        """

        if wake.reason not in ("interval", "full"):
            return
        now = time.monotonic()
        if self._first_pending is None:
            self._first_pending = now
        self._last_pending = now
        self._pending_domains.update(wake.domains)
        # A full retry covers paths no later partial notification can enumerate.
        self._pending_paths_dropped = True
        # No generation bump: the failed wake is dead and no other wake is in flight,
        # so there is nothing outstanding to invalidate; the merged domains simply wait
        # for the next eligible cycle, still bounded by floor and rest.
        self._event.set()

    @property
    def watcher_healthy(self) -> bool:
        """Whether the watcher's change detection is currently trusted."""
        return self._watcher_healthy

    @property
    def watcher_down_since(self) -> float | None:
        """Wall-clock seconds of when the watcher last went down, or None while healthy."""
        return self._watcher_down_since

    def _next_deadline(self, now: float | None = None) -> tuple[float, str]:
        """Pure scheduling core: (monotonic deadline, wake reason) for the current state.

        The 5-minute heal bound is independent of healthy partial-change traffic (MIK-R81
        rule 5): a due full refresh preempts the change branch, and a change whose
        debounce settles past the full deadline becomes a full wake instead of overshooting
        it. A quiet heartbeat likewise never overshoots: it wakes at the earlier of the
        heartbeat and the full deadline, with the matching reason.
        """
        at = time.monotonic() if now is None else now
        floor = max(self._last_wake + self._interval, self._not_before)
        if not self._watcher_healthy:
            return self._with_rest_exception(floor), "interval"
        full_at = self._last_full_wake + FULL_REFRESH_SECONDS
        if self._recover_full or at >= full_at:
            # An uncovered outage demands one every-domain refresh before ordinary
            # pacing resumes (F06); the flag is consumed when the full wake issues.
            return self._with_rest_exception(floor), "full"
        if self._first_pending is not None and self._last_pending is not None:
            settle = self._last_pending + self._debounce
            bound = self._first_pending + self._max_delay
            change_at = self._with_rest_exception(min(max(settle, floor), max(bound, floor)))
            if change_at >= full_at:
                return max(full_at, floor), "full"
            return change_at, "change"
        # A lost watch event heals within FULL_REFRESH_SECONDS (MIK-R81 rule 5): the
        # heartbeat in between stays as it is, but at least every 5 minutes one tick
        # refreshes every domain, whatever the watcher saw or missed. Measured from
        # the last every-domain wake against the caller's now, not against the last
        # wake, so a long-quiet world still heals on time.
        heartbeat_at = max(self._last_wake + self._heartbeat, self._not_before)
        if heartbeat_at >= full_at:
            return max(full_at, floor), "full"
        return heartbeat_at, "heartbeat"

    def _consume_pending_paths(self) -> tuple[tuple[str, ...], int, bool]:
        """The accumulated waking paths as a bounded sample, their total, completeness.

        The sample holds the first distinct paths in first-seen order; ``complete``
        is True only when every distinct path fits and nothing was dropped at the
        pacer cap. Incremental readers (F09) may trust the sample only then.
        """
        distinct = self._pending_distinct_paths
        complete = not self._pending_paths_dropped and len(distinct) <= WAKE_PATH_SAMPLE
        return tuple(distinct[:WAKE_PATH_SAMPLE]), self._pending_path_count, complete

    async def wait(self) -> ProjectionWake:
        """Sleep until the next projection is due; return its reason and domains.

        Pending changes are snapshotted into the wake, not consumed by it: the run loop
        hands the wake back to :meth:`acknowledge` after the tick succeeds, and only then
        do the snapshotted invalidations clear. Changes observed *during* the following
        projection bump the generation, so the acknowledgement keeps them outstanding for
        the next cycle instead of dropping arrivals the tick may not have seen. A tick that
        fails never acknowledges, so its domains stay outstanding for the next eligible
        cycle -- nothing is ever lost to a tick, failed or overlapping.
        """
        while True:
            now = time.monotonic()
            deadline, reason = self._next_deadline(now)
            if now >= deadline:
                if self._early_deadline is not None and deadline < self._not_before:
                    self._early_used_until = self._early_window_end
                self._early_deadline = None
                if reason == "change":
                    domains = frozenset(self._pending_domains)
                    paths, path_count, paths_complete = self._consume_pending_paths()
                elif reason in ("interval", "full"):
                    # An every-domain wake still carries the outstanding paths (F02): the
                    # full refresh covers them, so the wake records the evidence the
                    # acknowledgement then clears. The pending set itself clears only on
                    # acknowledged success, never on the wake.
                    domains = HEALING_PROJECTION_DOMAINS | self._pending_domains
                    paths, path_count, paths_complete = self._consume_pending_paths()
                else:
                    domains = frozenset()
                    paths, path_count, paths_complete = (), 0, True
                self._event.clear()
                self._last_wake = now
                if reason == "full":
                    # The demanded recovery refresh (or the due heal) issued: ordinary
                    # pacing resumes; a later outage sets its own demand.
                    self._recover_full = False
                return ProjectionWake(
                    reason=reason,
                    domains=domains,
                    paths=paths,
                    path_count=path_count,
                    generation=self._generation,
                    paths_complete=paths_complete,
                )
            self._event.clear()
            try:
                async with asyncio.timeout(deadline - now):
                    await self._event.wait()
            except TimeoutError:
                pass

    def acknowledge(self, wake: ProjectionWake) -> None:
        """Clear a wake's invalidations after its tick succeeded (MIK-R81 rule 6).

        Only a wake from the current generation clears: anything that arrived during the
        tick (or any health flip since the wake) bumps the generation, and the merged
        pending set -- the tick's domains plus the arrivals -- stays outstanding for the
        next eligible cycle. The next wake then re-covers the tick's domains together with
        the arrivals, so no invalidation is lost to overlapping work. Rest and floor still
        bound the re-wake through :meth:`projection_completed` and :meth:`_next_deadline`.
        """
        if wake.generation != self._generation:
            return
        self._first_pending = None
        self._last_pending = None
        self._pending_domains.clear()
        self._pending_paths.clear()
        self._pending_path_count = 0
        self._pending_distinct_paths.clear()
        self._pending_distinct_set.clear()
        self._pending_paths_dropped = False

    def confirm_full_published(self) -> None:
        """Mark a successful every-domain publication for the 5-minute heal bound.

        Only a tick that refreshed and published every domain advances the bound
        (MIK-R81 rule 5): waking full is not healing, publishing full is. A full
        published while degraded also covers the outage, so the flip back to
        healthy needs no reconcile.
        """
        self._last_full_wake = time.monotonic()
        self._recover_full = False
        if not self._watcher_healthy:
            self._full_published_while_degraded = True


class _WatchRegistration:
    """Whether this generation's watches are established, shared by both lanes (L190-R1-F10).

    Detection is live once *either* lane has yielded a batch, which is the same evidence the
    single-lane generation used. The reconcile notification rides the same flip, so a
    re-established watch after a root move re-covers every domain exactly once.
    """

    def __init__(self) -> None:
        self._established = False

    @property
    def established(self) -> bool:
        return self._established

    def establish(self, pacer: WakeTarget, reconcile: bool) -> None:
        if self._established:
            return
        self._established = True
        pacer.set_watcher_healthy(True)
        if reconcile:
            pacer.notify_change(ALL_PROJECTION_DOMAINS)


@dataclass(frozen=True)
class _LaneContext:
    """What every lane of one watch generation shares (L190-R1-F10).

    ``failures`` is shared by the native lanes: a lane records there instead of
    raising, so the other lane and the root refresher still stop and drain cleanly.
    """

    pacer: WakeTarget
    stop: asyncio.Event
    failures: list[BaseException]
    registration: _WatchRegistration
    reconcile: bool
    plan: ProjectionWatchPlan
    replan: asyncio.Event
    replace_watch: asyncio.Event


class ProjectionInputWatcher:
    """Watch the projection-input roots and drive a :class:`ChangePacer`.

    Lifecycle mirrors the landing refresher: created by ``create_app`` for live serving
    (never for ``--sim`` -- replay must stay time-driven, its feeder only writes *inside*
    a tick), started/cancelled by ``Projector.run``. One watch failure never kills the
    projector: the pacer drops to interval-driven full refreshes (loudly) and the watch is
    retried every :data:`WATCH_REFRESH_SECONDS`.
    """

    def __init__(
        self,
        config: McpRuntimeConfig,
        *,
        refresh_seconds: float = WATCH_REFRESH_SECONDS,
        ledger: BackgroundLedger | None = None,
        series_changed: Callable[[str, str], bool] | None = None,
        activity_location: ActivityLocation | None = None,
    ) -> None:
        self._series_changed = series_changed
        self._config = config
        self._activity_location = activity_location
        self._refresh_seconds = refresh_seconds
        self._ledger = ledger

    async def run(self, pacer: WakeTarget) -> None:
        """Watch forever, feeding ``pacer``; degrade loudly on any failure (R7)."""
        if watchfiles is None:
            logger.error(
                "watchfiles is not installed: change-driven projection is DISABLED and the "
                "projector uses interval-driven full refreshes (install the 'watchfiles' "
                "dependency to restore adaptive pacing)"
            )
            pacer.set_watcher_healthy(False)
            return
        established_before = False
        while True:
            try:
                # Root derivation sits INSIDE the retry guard: a transient stat/glob failure
                # must follow the same loud degrade-and-retry path as a watch failure -- not
                # escape run() and kill the task for good (losing the periodic self-heal).
                plan = await offload(
                    OWNER_PROJECTION,
                    self._ledger,
                    projection_watch_plan,
                    self._config,
                    self._activity_location,
                )
                if not plan.roots:
                    # A fresh/empty coordination tree: nothing to watch yet. Not an error --
                    # fixed-interval pacing until the first input dir appears.
                    pacer.set_watcher_healthy(False)
                    await asyncio.sleep(self._refresh_seconds)
                    continue
                # Returns when the root set changed (restart with the fresh set).
                await self._watch_once(plan, pacer, reconcile=established_before)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    "projection input watcher FAILED; using interval-driven full refreshes "
                    "until the watch re-establishes (retry in %.0fs)",
                    self._refresh_seconds,
                )
                pacer.set_watcher_healthy(False)
                await asyncio.sleep(self._refresh_seconds)
            established_before = True

    async def _watch_once(
        self, plan: ProjectionWatchPlan, pacer: WakeTarget, *, reconcile: bool
    ) -> None:
        """One watch generation over a fixed root set; returns when the set moved.

        The generation runs up to two lanes over the same stop event (L190-R1-F10): the
        ordinary recursive lane, and a shallow lane for the two bounded parents whose
        subtrees are too large to register with the kernel watcher. A lane with no roots is
        not started, so a coordination tree with neither store pays nothing for the second
        lane and the single-lane behaviour is unchanged.
        """
        assert watchfiles is not None
        stop = asyncio.Event()
        failure: list[BaseException] = []
        root_failure: list[BaseException] = []
        recursive_roots = [path for path in plan.roots if path not in plan.shallow]
        shallow_roots = [path for path in plan.roots if path in plan.shallow]
        replan = asyncio.Event()
        replace_watch = asyncio.Event()
        context = _LaneContext(
            pacer=pacer,
            stop=stop,
            failures=failure,
            registration=_WatchRegistration(),
            reconcile=reconcile,
            plan=plan,
            replan=replan,
            replace_watch=replace_watch,
        )
        refresher = asyncio.create_task(self._supervise_roots(context, root_failure))
        lanes = [
            asyncio.create_task(
                self._watch_lane(group, recursive=recursive, label=label, context=context)
            )
            for group, recursive, label in (
                (recursive_roots, True, "recursive"),
                (shallow_roots, False, "shallow"),
            )
            if group
        ]
        try:
            # Both lanes end on the shared stop event: the supervisor's root move, an
            # abnormal lane death, or this generation's cancellation.
            await asyncio.gather(*lanes)
        finally:
            stop.set()
            refresher.cancel()
            for lane in lanes:
                lane.cancel()
            try:
                await refresher
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.exception("watch-root refresher failed during watcher shutdown")
            for lane in lanes:
                with contextlib.suppress(asyncio.CancelledError):
                    await lane
        if root_failure:
            failure = root_failure
        if failure:
            # A dead root refresher may have missed moved roots (F10); a registered
            # native watch may have missed changes. Reconcile both, after the drain.
            # A lane failing before registration leaves ordinary degraded pacing intact.
            if root_failure or context.registration.established:
                pacer.notify_change(ALL_PROJECTION_DOMAINS)
            raise failure[0]

    async def _watch_lane(
        self,
        roots: list[Path],
        *,
        recursive: bool,
        label: str,
        context: _LaneContext,
    ) -> None:
        """One ``awatch`` over one root group; its death ends the generation loudly.

        Each lane keeps its own deferred-echo set: an unjudged own-write effect is re-judged
        on that lane's next pass, and ``yield_on_timeout`` guarantees that pass arrives even
        with no further changes.
        """
        assert watchfiles is not None
        deferred: set[tuple[Change, str]] = set()
        try:
            async for changes in watchfiles.awatch(
                *roots,
                watch_filter=self._watch_filter(context.plan),
                debounce=_AWATCH_DEBOUNCE_MS,
                step=_AWATCH_STEP_MS,
                stop_event=context.stop,
                recursive=recursive,
                # Coordination writers require a local POSIX filesystem. WSL's automatic
                # polling scans that entire tree even though native inotify covers it.
                force_polling=False,
                # Defence-in-depth: the watched roots are deliberately container-free, but an
                # unreadable subdir must degrade to skipping it, never crash the whole watch.
                ignore_permission_denied=True,
                yield_on_timeout=True,
            ):
                # The first batch from either lane is what proves detection is live.
                initial = not context.registration.established
                context.registration.establish(context.pacer, context.reconcile)
                if initial:
                    offer_series_changes(
                        self._series_changed, context.plan.task_inputs.series_masters
                    )
                if changes or deferred:
                    # Our own files never wake our own projector (MIK-R81 rule 3): drop
                    # the echo of a file this process wrote itself. An outside write to
                    # the same file changes its stat identity, so only a file nobody
                    # else touched is suppressed; a wrong drop heals on the next full
                    # refresh (MIK-R81 rule 5). The native kind travels into the echo
                    # decision: arrivals never ride a directory voucher and a delete
                    # is never a write echo (F07).
                    deferred = await self._consume_input_changes(changes | deferred, context)
            if not context.stop.is_set():
                context.failures.append(
                    RuntimeError(f"native projection watch ended unexpectedly ({label})")
                )
                context.stop.set()
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            context.failures.append(exc)
            context.stop.set()

    async def _consume_input_changes(
        self, changes: set[tuple[Change, str]], context: _LaneContext
    ) -> set[tuple[Change, str]]:
        offer_series_changes(
            self._series_changed,
            context.plan.task_inputs.series_for_paths(raw for _, raw in changes),
        )
        paths, deferred, overflow, topology, replace_watch = await offload(
            OWNER_PROJECTION,
            self._ledger,
            _judge_planned_changes,
            changes,
            context.plan,
        )
        if replace_watch:
            context.replace_watch.set()
        if topology:
            context.replan.set()
        pacer = context.pacer
        with measured(OWNER_PROJECTION, self._ledger):
            if overflow:
                pacer.notify_change(ALL_PROJECTION_DOMAINS)
            if paths:
                domains = projection_domains_for_paths(self._config, paths, self._activity_location)
                pacer.notify_change(domains, frozenset(paths))
        return deferred

    def bind_series_changed(self, callback: Callable[[str, str], bool]) -> None:
        self._series_changed = callback

    def _watch_filter(self, plan: ProjectionWatchPlan) -> Callable[[Change, str], bool]:
        assert watchfiles is not None
        default = watchfiles.DefaultFilter()

        def _filter(change: Change, path: str) -> bool:
            candidate = Path(path)
            if not (default(change, path) or plan.task_inputs.series_event(candidate)):
                return False
            if plan.topology_candidate(candidate) and (
                _native_kind(change) != "modified" or candidate not in plan.roots
            ):
                return True
            return plan.admits_file(candidate) and is_projection_input_event(path)

        return _filter

    async def _supervise_roots(self, context: _LaneContext, failure: list[BaseException]) -> None:
        """Run the root refresh, routing its death into the outage path (F10).

        A roots-changed stop returns normally through ``stop``. Any other failure is
        recorded and stops the watch too, so the generation ends loudly instead of
        staying live on possibly-obsolete roots.
        """
        stop = context.stop
        try:
            await self._stop_when_roots_change(
                context.plan, stop, context.replan, context.replace_watch, context.pacer
            )
            if not stop.is_set():
                failure.append(RuntimeError("watch-root refresher ended unexpectedly"))
                stop.set()
        except asyncio.CancelledError:
            if not stop.is_set():
                failure.append(RuntimeError("watch-root refresher was cancelled unexpectedly"))
                stop.set()
            raise
        except BaseException as exc:
            failure.append(exc)
            stop.set()

    async def _stop_when_roots_change(
        self,
        current: ProjectionWatchPlan,
        stop: asyncio.Event,
        replan: asyncio.Event,
        replace_watch: asyncio.Event,
        pacer: WakeTarget,
    ) -> None:
        """Re-derive the root set periodically; stop the watch (to restart) when it moved."""
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(replan.wait(), self._refresh_seconds)
            replan.clear()
            force_replacement = replace_watch.is_set()
            replace_watch.clear()
            fresh = await offload(
                OWNER_PROJECTION,
                self._ledger,
                projection_watch_plan,
                self._config,
                self._activity_location,
            )
            if force_replacement or fresh != current:
                pacer.set_watcher_healthy(False)
                stop.set()
                return
