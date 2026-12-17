from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from fastapi.sse import ServerSentEvent
from pydantic import BaseModel

from agents_remember.models.build_currentness import BuildCurrentnessPayload
from agents_remember.models.host.port import HostActivityReconcile, HostPort, UsageRead
from agents_remember.observer import observer_root
from agents_remember.serving.background_accounting import BackgroundLedger
from agents_remember.serving.build_info import ServingBuild
from agents_remember.serving.explainer_comparison import ComparisonPreparationPort
from agents_remember.serving.held_reset_scheduler import ResetDeliveryPorts
from agents_remember.serving.intent_summary_cache import ReviewIntentSummaryPort
from agents_remember.serving.knowledge_reader import KnowledgeBytesPort, KnowledgeReaderPort
from agents_remember.serving.projector import ProjectionReplay, Projector
from agents_remember.serving.review import (
    KnowledgeReviewEntriesPort,
    KnowledgeReviewPort,
    ReviewSourceContentPort,
)
from agents_remember.serving.review_memory_watch import ReviewMemoryRootPort
from agents_remember.serving.review_trees import (
    ReviewDetailOrderPort,
    ReviewInvariantChangesPort,
    ReviewTreesPort,
)
from agents_remember.serving.served_state import served_state_tail
from agents_remember.serving.stream_shutdown import StreamShutdown
from agents_remember.serving.task_document_cache import TaskDocumentBodyCache

# The serving app's shared logger, named after the public module so existing
# ``assertLogs("agents_remember.serving.app", ...)`` tests keep matching.
logger = logging.getLogger("agents_remember.serving.app")

if TYPE_CHECKING:
    from agents_remember.kernel.primitives.runtime_config import (
        McpRuntimeConfig,
    )
    from agents_remember.serving.explainer import ExplainerApplicationPorts, StaleAnswersPort
    from agents_remember.serving.master_preparation import MasterPreparation


# 260731-EFA-L7 R10: verbatim L7 split (L7-OQ1 Option A serving scope); unchanged edge branch, out of this leaf's behavior scope (mcp/src/agents_remember/serving/_app_common.py:50).
def _encode(data: BaseModel | dict[str, Any]) -> Any:  # pragma: no cover
    """JSON-ready payload: projection nodes dumped by alias (camelCase), markers as-is."""
    if isinstance(data, BaseModel):
        # JSON mode: this payload is written as JSON, and a limited task carries `datetime`
        # values in `providerLimit` (MIK-R190 rule 13).
        return data.model_dump(mode="json", by_alias=True, exclude_none=True)
    return data


class _ProjectionBodyCache:
    """One-entry memo of the dumped projection body for the published projection instance.

    ``/api/state`` and the SSE boot snapshot serve the SAME ~1.3 MB
    projection dump, previously re-walked by ``model_dump`` per request/subscriber (measured
    13.7-16.5 ms per ``/api/state`` call). The projector swaps in a NEW projection instance
    every tick (``Projector._published``), so keying the memo by instance identity refreshes
    it every tick: serve freshness is exactly the former per-request dump semantics (ages as
    of the last tick), while every request/subscriber landing within one tick shares a single
    dump. Keying by the coarser ETag revision instead would freeze the volatile age fields
    for ETag-less full GETs and SSE reconnects until the next content change. The volatile
    tail is NOT cached: ``servingBuild`` is injected per serve, so
    callers must shallow-copy the returned dict and never mutate the memo itself. Holding the
    instance in the entry makes the identity compare ABA-safe, and tuple assignment is
    GIL-atomic, so no lock (the ``/api/state`` threadpool and the event loop can race
    harmlessly: a concurrent miss just recomputes the same content).
    """

    def __init__(self) -> None:
        self._entry: tuple[BaseModel, dict[str, Any]] | None = None

    def body(self, projection: BaseModel) -> dict[str, Any]:
        """``projection``'s wire dump (cached per instance; read-only for callers)."""
        entry = self._entry
        if entry is None or entry[0] is not projection:
            # JSON mode: the wire body is JSON, and a limited task carries `datetime` values in
            # `providerLimit` (MIK-R190 rule 13). Without it `JSONResponse` raised
            # `Object of type datetime is not JSON serializable` and `/api/state` answered 500
            # for every request while any seat was limited.
            entry = (
                projection,
                projection.model_dump(mode="json", by_alias=True, exclude_none=True),
            )
            self._entry = entry
        return entry[1]


_projection_body_cache = _ProjectionBodyCache()


async def stream_events(
    projector: Projector,
    *,
    build: ServingBuild | None = None,
    watcher_health: dict[str, Any] | None = None,
    checkout_binding: dict[str, Any] | None = None,
    build_currentness: BuildCurrentnessPayload | None = None,
) -> AsyncGenerator[ServerSentEvent]:
    """The SSE event sequence for one atomic projector subscription.

    Module-level (not a route closure) so it is unit-testable without an HTTP client.
    ``build`` (the boot-time serving stamp) rides the snapshot as
    ``servingBuild`` so the cockpit can render which process/commit is answering.
    ``checkout_binding`` rides as ``checkoutBinding`` when the process is bound to
    a linked checkout's disposable coordination root (MIK-R83 rule 7).
    ``watcher_health`` rides as ``watcherHealth`` (whether the change watcher is
    running, and since when it is not), OMITTED where no watcher is configured.

    The tail rides the ``snapshot`` ONLY: a ``delta`` is one projection node, not a state
    body, so there is nothing there for a whole-workspace stamp to be a field of. That
    asymmetry is why the snapshot is a :class:`ServedWorkspaceProjection` and a delta is
    just an encoded node.
    """
    async with contextlib.aclosing(projector.subscribe()) as subscription:
        async for seq, delta in subscription:
            if delta.event == "snapshot" and isinstance(delta.data, BaseModel):
                # The boot snapshot is the same projection dump /api/state serves -- reuse the
                # per-instance memo (copy before the volatile injection below) instead of
                # re-dumping ~1.3 MB per subscriber.
                payload = dict(_projection_body_cache.body(delta.data))
            else:
                payload = _encode(delta.data)
            if delta.event == "snapshot":
                payload.update(
                    served_state_tail(
                        build=build,
                        watcher_health=watcher_health,
                        checkout_binding=checkout_binding,
                        build_currentness=build_currentness,
                    )
                )
            yield ServerSentEvent(data=payload, event=delta.event, id=str(seq), retry=2000)


@dataclass(frozen=True)
class _ResolvedLiveInputs:
    landing_state: bool
    change_watch: bool


@dataclass(frozen=True)
class LiveProjectionInputs:
    """Which live world-inputs this app drives; ``None`` means "infer from the replay seam".

    One value because it is one question -- is this app attached to a moving world, or replaying a
    recorded one? Sim replay must disable both together (the feeder writes only *inside* a
    tick, so a change-gated loop would never wake), and answering it twice independently is
    how a replay app ends up half-live.
    """

    landing_state: bool | None = None
    change_watch: bool | None = None

    def resolved(self, replay: ProjectionReplay) -> _ResolvedLiveInputs:
        """Settle each unset toggle against the replay seam: a feeder means sim, so off."""

        live = replay.before_tick is None
        return _ResolvedLiveInputs(
            landing_state=live if self.landing_state is None else self.landing_state,
            change_watch=live if self.change_watch is None else self.change_watch,
        )


class PipelineRecoveryPort(Protocol):
    """Composition-root port for bounded startup and periodic pipeline crash/delivery recovery."""

    def startup(self, config: McpRuntimeConfig) -> None: ...

    def tick(self, config: McpRuntimeConfig) -> None: ...


@dataclass(frozen=True)
class ServingCollaborators:
    """Long-lived collaborators supplied instead of letting :func:`create_app` construct them.

    They are offered as one value because substituting them is one decision of the composition
    root. ``None`` on a port refuses that port's route by name.
    """

    host: HostPort | None = None
    """The configured agent host: its activity location, exit wake, activity reader and reads.

    ``None`` serves no host activity: no watched host folder, no exit wake, no turn-end read.
    """

    host_activity_reconcile: HostActivityReconcile | None = None
    """The existing Paseo bridge's full-host read, bound by the CLI composition root."""

    knowledge_review: KnowledgeReviewPort | None = None
    """The application-tier reviewer adapter, supplied by the composition root.

    ``serving`` ranks below ``application`` in ``layers.toml``, so the reviewer route cannot import
    the read/diff/view operations the adapter composes; it takes this port instead. Production
    wires it in
    :mod:`agents_remember.cli.dashboard`; a process that omits it refuses the review route by name
    rather than serving an empty surface, because an empty pane and an unreachable adapter are
    different facts and only one of them is true.
    """

    knowledge_review_entries: KnowledgeReviewEntriesPort | None = None
    """The same adapter's entry half: the subjects the resolved pair can be reviewed on.

    It is one port beside the first rather than a mode of it, because the two answer different
    questions from one resolution, and the entry route is the only one a task view can call before
    it knows a subject. Omitting it refuses that route by name for the same reason the review route
    is refused: an empty entry list would say "nothing is reviewable here", which is a different
    fact from "this process cannot answer".
    """

    review_source_content: ReviewSourceContentPort | None = None
    """The application-tier owner of one inventory entry's content at its two bound code trees.

    A third port rather than a field on the review payload: the inventory is the whole task's change
    set, and the route that opens one entry reads two Git objects the payload never carried. Omitting
    it refuses that route by name -- "this process cannot read the entry" and "this entry has no
    content" are different facts, and a browser served an empty file for the second would be reading
    a document this repository does not hold.
    """

    review_intent_summary: ReviewIntentSummaryPort | None = None
    """The same adapter's changed-intent summary: the counts the task entry shows before opening.

    A fourth port because it answers a fourth question from the same resolution -- how many
    statements each side of the comparison alone holds -- and the task entry asks it without
    loading the subject catalogue. Omitting it refuses that route by name, because "this process
    cannot count" is not "nothing changed".
    """

    review_trees: ReviewTreesPort | None = None
    """The same adapter's tree view (MIK-R25): the four trees, knowledge diff, currentness, worklist.

    A fifth port because it answers for a converted leaf what the subject review does not: the
    Git diff of the memory trees and the worklist view. Omitting it refuses that route by name.
    """

    launcher_catalog_prepare: Callable[[], object] | None = None
    """Prepare the CLI-owned launcher catalog once, without starting any host agent."""

    review_trees_shutdown: Callable[[], None] | None = None
    """Stop and reap the tree route's transient child computations at serving shutdown."""

    review_memory_root: ReviewMemoryRootPort | None = None
    """Cheap canonical leaf memory-root admission, used only by an open review stream."""

    explainer_preparation: ComparisonPreparationPort | None = None

    explainer_application: ExplainerApplicationPorts | None = None
    """The application-tier ports the explainer routes and the moved watcher call.

    ``serving`` ranks below ``application``, so it cannot import the frame, evidence, comparison
    and lane adapters it needs; the composition root builds this one value and hands it here.
    Omitting it leaves the explainer routes and the moved watcher unwired, and each refuses by
    name rather than serving a half-composed page.
    """

    explainer_stale_answers: StaleAnswersPort | None = None
    """Keep the top bar's staleness of a recorded comparison on every read it made (D570)."""

    review_invariant_changes: ReviewInvariantChangesPort | None = None
    """Name the invariants a leaf's move changed, for the page to refresh only those (D576)."""

    review_detail_order: ReviewDetailOrderPort | None = None
    """Hand the page's drawn order of a comparison's invariants to the detail queue (D585)."""

    knowledge_reader: KnowledgeReaderPort | None = None
    """The path-based knowledge reader (MIK-R29): read-only views of any converted memory tree.

    It needs no task, so it is its own port rather than a mode of the review adapter. Omitting it
    refuses the reader route by name.
    """

    knowledge_bytes: KnowledgeBytesPort | None = None
    """The code reader's media read: the bytes of a picture or video at the selected code tree.

    Beside ``knowledge_reader`` because it resolves the same selection; omitting it refuses
    the reader's bytes route by name.
    """

    explainer_host: Any = None
    """The explainer's seat on the host (MIK-R186 rule 5): made without a turn, messaged, archived.

    A port because making a seat is the bridge's business and ``serving`` may not import ``cli``.
    Omitting it refuses the explainer's routes as ``explainer-unavailable`` rather than claiming a
    seat that cannot exist.
    """

    #: This leaf's own enclosure contract, for a `planning` leaf's planned comparison
    #: (MIK-R189 rule 4): the dashboard resolves it per leaf from the coordination root.
    explainer_contract_for: Callable[[Any], Path | None] | None = None
    """The master's series contract, read for the line a planning leaf's planned comparison binds.

    Only a leaf that has no work yet needs it (MIK-R189 rule 4): its two tip commits come from the
    contract's branches. Omitting it refuses a planned build by name.
    """

    extra_api_routes: Callable[[Any], None] | None = None
    """The composition root's routes, registered before the final static mount.

    This keeps optional dashboard adapters above ``serving`` in the import graph while allowing
    the app factory to preserve route precedence over its catch-all asset mount.
    """

    held_reset_delivery: ResetDeliveryPorts | None = None

    pipeline_recovery: PipelineRecoveryPort | None = None
    """Bounded recovery for guided-pipeline seats (dead-PID settlement and durable delivery drain)."""

    usage_read: UsageRead | None = None
    """MIK-R190 rule 7's usage read: one bridge process per tick that saw a new end.

    Another port rather than a call the loop makes itself: the read belongs to the configured
    host, which ``serving`` may not import (rule 19), so the composition root that already binds
    this app's host binds this one too. Omitting it costs the tick its one read and nothing else -- every send path's
    own check (rule 9) still sees whatever fact the last read stored."""


INFERRED_LIVE_INPUTS = LiveProjectionInputs()


@dataclass(frozen=True)
class _ServingRuntime:
    """The long-lived collaborators one serving app is built around.

    Both the route handlers and the background loops read from exactly this set, which is what
    lets each of them be an ordinary module-level function instead of a closure over
    :func:`create_app`'s locals -- and what lets one move to its own package without rewriting.
    """

    config: McpRuntimeConfig
    projector: Projector
    # One serving clock; the replay seam substitutes it.
    clock: Callable[[], datetime]
    build: ServingBuild
    interval: float
    review_memory_root: ReviewMemoryRootPort | None = None
    launcher_catalog_prepare: Callable[[], object] | None = None
    review_trees_shutdown: Callable[[], None] | None = None
    # The always-on background account (MIK-R81 rule 1): the projector and every
    # background loop record their units here; the diagnostics route serves it.
    background_ledger: BackgroundLedger | None = None
    # MIK-R190 rule 7: the one usage read a tick with a new stamped end makes, as the
    # composition root bound it (``None`` when this process was given no such port).
    held_reset_delivery: ResetDeliveryPorts | None = None

    pipeline_recovery: PipelineRecoveryPort | None = None

    usage_read: UsageRead | None = None
    #: The configured agent host the background loops read turn ends and usage batches from.
    host: HostPort | None = None
    #: The application-tier explainer ports: the routes and the moved watcher read them from here.
    explainer_application: ExplainerApplicationPorts | None = None
    task_bodies: TaskDocumentBodyCache = field(default_factory=TaskDocumentBodyCache)
    # The open streams end cleanly the moment the server begins to shut down (stream_shutdown.py).
    stream_shutdown: StreamShutdown = field(default_factory=StreamShutdown)
    master_preparation: MasterPreparation | None = None

    @property
    def observer_root(self) -> Path:
        """The observer store root every durable control-plane store is opened under."""

        return observer_root(self.config)
