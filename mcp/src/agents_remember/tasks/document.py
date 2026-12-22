"""The ``ar-task-document/v1`` schema: the JSON-primary task document.

This is the persisted source of truth for a task's plan and progress. ``task.md``
(or ``<slug>.md`` for a sub-task) is a deterministic *render* of it (see
``render.py``); the JSON is never produced by parsing markdown back. It is the
peer of ``observer.projection`` -- a persisted/served Pydantic contract, **not**
an MCP response model.

Scope (slice 3c): legacy ``light`` documents and ``subTask`` slices of a series
(the lifecycle-keyed work-content documents), plus the series ``master`` itself
(commit 3). A master is the series-aggregation entity: a structured ``subTasks``
index (each slice a checkable entry) + an ordered ``sections`` render plan that
preserves bespoke prose sections verbatim. Masters carry no ``lifecycleId``, so
the observer never projects them as a lifecycle node.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ModelWrapValidatorHandler,
    PrivateAttr,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    ValidationError,
    field_validator,
    model_serializer,
    model_validator,
)

from agents_remember.models.knowledge.effect import EffectLabel
from agents_remember.models.knowledge_files.assumptions import ProducerAssumptionAccount
from agents_remember.models.knowledge_files.planned import (
    DECLARED_SUBJECT_PATTERN,
    REQUIREMENT_REF_PATTERN,
)
from agents_remember.models.knowledge_files.shapes import FamilyId, InvariantId, require_unique
from agents_remember.models.role_identity import canonical_role
from agents_remember.models.task_document import DocStatus, MasterExecutionNature, StepStatus
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.models.task_execution_edges import (
    SprintExecutionEdge,
    SprintExecutionEndpoint,
)
from agents_remember.models.task_intent import (
    AcceptanceObligationQuestion,
    ApprovedRequirementPacketRef,
)
from agents_remember.models.task_retirement import MasterRetirementProof

from .consolidation_list import ConsolidationList, check_consolidation_list
from .execution_graph_validation import (
    ExecutionGraphAnalysis,
    ExecutionGraphValidationError,
    ExecutionGraphValidationWork,
    as_execution_graph_edges,
    find_execution_graph_cycle,
    validate_execution_graph,
)
from .expected_effects_check import check_expected_knowledge_effects
from .launch_review_read import launch_review_fallback, preserve_unreadable_review
from .progress import current_step, step_done, step_total  # noqa: F401  # preserve public exports
from .route_review import (  # noqa: F401  # preserve existing task-document model exports
    AddedFinding,
    AddedFindingRound,
    MemoryReviewState,
    ReviewApproval,
    ReviewFinding,
    ReviewState,
    RouteReviewChildIntent,
    RouteReviewRecord,
    RouteReviewScope,
    RouteReviewUnit,
    RouteReviewVerdict,
)
from .task_paths import slugify

TASK_DOCUMENT_SCHEMA = "ar-task-document/v1"

DocKind = Literal["light", "subTask", "master"]
# The structural task altitude per role. Reviewer is deliberately polymorphic across the three
# review seams; SprintSeat admits it in addition to the ordinary sprint roles. ``document_refs``
# re-exports these constants for its altitude checks, so their canonical home is here.
SPRINT_ROLES = frozenset({"architect", "orchestrator", "investigator"})
MASTER_ROLES = frozenset({"manager"})
LEAF_ROLES = frozenset({"worker", "reviewer", "curator", "consolidator"})
REVIEWER_ALTITUDES = frozenset({"sprint", "master", "leaf"})


class _Doc(BaseModel):
    """Strict base: unknown keys are a schema error; field name or alias accepts."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class StepDisposition(_Doc):
    """Durable evidence that one exact work unit was intentionally skipped."""

    kind: Literal["intentionalSkip"] = "intentionalSkip"
    reason: str
    recordedAt: str
    recordedVia: Literal["task_doc.skip_step"] = "task_doc.skip_step"
    lifecycleId: str | None = None

    @field_validator("reason")
    @classmethod
    def _trim_nonblank_reason(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("intentional skip reason must not be blank")
        return trimmed


class SubStep(_Doc):
    id: str
    title: str
    status: StepStatus = "pending"
    note: str | None = None
    disposition: StepDisposition | None = None

    @model_validator(mode="after")
    def _check_disposition_is_terminal(self) -> Self:
        if self.disposition is not None and self.status != "done":
            raise ValueError("a substep with intentional-skip disposition must have status done")
        return self


class Step(_Doc):
    id: str
    title: str
    # The checkbox line (the deliverable), distinct from the heading ``title`` (R2). Optional and
    # ``None``-defaulted so ``exclude_none`` keeps existing step JSON byte-identical.
    outcome: str | None = None
    status: StepStatus = "pending"
    # Free prose about this unit, exactly as ``SubStep`` carries it. Optional so ``exclude_none``
    # keeps existing step JSON byte-identical; before this field existed, ``set_step`` accepted a
    # top-level ``note`` and silently discarded it, because the schema had nowhere to put it.
    note: str | None = None
    substeps: list[SubStep] = Field(default_factory=list)
    disposition: StepDisposition | None = None

    @model_validator(mode="after")
    def _check_disposition_is_terminal(self) -> Self:
        if self.disposition is not None and self.status != "done":
            raise ValueError("a step with intentional-skip disposition must have status done")
        return self


class Decision(_Doc):
    at: str
    decision: str
    rationale: str


# Entries the product writes itself into a document's decision log: records of an act,
# not decisions (MIK-R126 rule 6 under the lifecycle-records ruling). The projection
# marks them from these same constants; the page matches no text and the stored entry
# keeps its shape.
FINALIZE_TASK_LIFECYCLE_DECISION = "Finalize task lifecycle."
REMOVED_STEP_DECISION_PREFIX = "Removed step "
SKIP_STEP_DECISION_PREFIX = "Intentionally skip step "
PRODUCT_RECORD_DECISION_EXACT = frozenset({FINALIZE_TASK_LIFECYCLE_DECISION})
PRODUCT_RECORD_DECISION_PREFIXES = (REMOVED_STEP_DECISION_PREFIX, SKIP_STEP_DECISION_PREFIX)


def is_product_record_decision(decision: str) -> bool:
    """True when a decision-log entry is a product-written record, not an authored decision."""
    return decision in PRODUCT_RECORD_DECISION_EXACT or decision.startswith(
        PRODUCT_RECORD_DECISION_PREFIXES
    )


class CodeExample(_Doc):
    id: str
    title: str
    distinctChange: str
    why: str
    language: str = ""
    snippet: str = ""


class HeaderNote(_Doc):
    """An extra header metadata line, rendered as ``**{label}:** {value}`` (R4)."""

    label: str
    value: str = ""


class TaskEnclosureRef(_Doc):
    leafId: str
    enclosurePath: str


class TaskExecutionRegistration(_Doc):
    """Bounded monotonic proof that one leaf acquired typed execution authority."""

    sourceKind: Literal["terminal-catalog-seat", "operator-inbox-turn-report"]
    role: Literal["worker", "reviewer", "curator", "consolidator"]
    sourceId: str
    observedAt: str

    @field_validator("sourceId", "observedAt")
    @classmethod
    def _trim_registration_identity(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("task execution registration identity must not be blank")
        return trimmed


class SprintExecutionNode(_Doc):
    """One graph node: a whole-master lump or a leaf-segment of one master.

    Legacy graphs persist lump nodes as bare ``{"repository", "path"}`` refs. The
    before-validator lifts those into lump nodes and the serializer emits the bare
    shape back, so a lump-only graph parses and re-serializes byte-identically
    (L11-R7). Python equality remains structural node identity; callers that need
    owning-master identity compare ``node.ref`` explicitly.
    """

    kind: Literal["master", "segment"] = "master"
    ref: TaskDocumentRef
    leafIds: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _lift_legacy_ref(cls, value: Any) -> Any:
        if isinstance(value, TaskDocumentRef):
            return {"ref": value}
        if isinstance(value, dict) and "ref" not in value and "repository" in value:
            return {"ref": value}
        return value

    @field_validator("leafIds")
    @classmethod
    def _trim_leaf_ids(cls, value: list[str]) -> list[str]:
        trimmed = [leaf.strip() for leaf in value]
        if any(not leaf for leaf in trimmed):
            raise ValueError("execution-graph node leafIds must not be blank")
        return trimmed

    @model_validator(mode="after")
    def _check_kind_leafs(self) -> Self:
        if self.kind == "segment":
            if not self.leafIds:
                raise ValueError("execution-graph segment node requires a non-empty leafIds")
            if len(set(self.leafIds)) != len(self.leafIds):
                raise ValueError("execution-graph segment node leafIds must be unique")
        elif self.leafIds:
            raise ValueError("execution-graph lump node has no leafIds")
        return self

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SprintExecutionNode):
            return NotImplemented
        return self.kind == other.kind and self.ref == other.ref and self.leafIds == other.leafIds

    def __hash__(self) -> int:
        return hash((self.kind, self.ref, tuple(self.leafIds)))

    @model_serializer
    def _serialize(self) -> dict[str, Any]:
        ref = {"repository": self.ref.repository, "path": self.ref.path}
        if self.kind == "master":
            return ref
        return {"kind": "segment", "ref": ref, "leafIds": list(self.leafIds)}


def resolve_graph_endpoint(
    nodes: list[SprintExecutionNode],
    endpoint: TaskDocumentRef | SprintExecutionEndpoint,
) -> SprintExecutionNode:
    """Resolve one edge endpoint to exactly one declared node."""
    ref = endpoint.ref if isinstance(endpoint, SprintExecutionEndpoint) else endpoint
    leaf = endpoint.leafId if isinstance(endpoint, SprintExecutionEndpoint) else None
    matches = [node for node in nodes if node.ref == ref]
    if leaf is not None:
        matches = [node for node in matches if leaf in node.leafIds]
        if not matches:
            raise ValueError(
                f"execution-graph endpoint leaf {leaf!r} is not placed in any node of {ref.key}"
            )
    elif not matches:
        raise ValueError(f"execution-graph edge endpoint must be a declared node: {ref.key}")
    if len(matches) > 1:
        raise ValueError(
            f"execution-graph edge endpoint {ref.key} is ambiguous; "
            "name a leafId of the target segment"
        )
    return matches[0]


class SprintExecutionGraph(_Doc):
    """The persisted AON graph; positions and waves are always derived from it."""

    nodes: list[SprintExecutionNode] = Field(min_length=1)
    edges: list[SprintExecutionEdge] = Field(default_factory=list)
    _executionGraphValidationWork: ExecutionGraphValidationWork = PrivateAttr(
        default_factory=ExecutionGraphValidationWork
    )

    @model_validator(mode="after")
    def _check_graph_shape(self) -> Self:
        self._execution_graph_analysis()
        return self

    def _execution_graph_analysis(self) -> ExecutionGraphAnalysis[SprintExecutionNode]:
        """Run the canonical indexed analysis and retain its exact operation count."""

        try:
            analysis = validate_execution_graph(
                self.nodes,
                as_execution_graph_edges(self.edges),
            )
        except ExecutionGraphValidationError as exc:
            self._executionGraphValidationWork = exc.work
            raise ValueError(exc.detail) from exc
        self._executionGraphValidationWork = analysis.work
        return analysis

    @property
    def execution_graph_validation_work(self) -> ExecutionGraphValidationWork:
        """Exact operations from this instance's canonical whole-graph admission."""

        return self._executionGraphValidationWork

    def resolve_endpoint(
        self, endpoint: TaskDocumentRef | SprintExecutionEndpoint
    ) -> SprintExecutionNode:
        """Resolve one edge endpoint to exactly one declared node."""
        return resolve_graph_endpoint(self.nodes, endpoint)

    def master_refs(self) -> list[TaskDocumentRef]:
        """The distinct masters this graph places, in node declaration order."""
        return list(dict.fromkeys(node.ref for node in self.nodes))

    def nodes_for(self, ref: TaskDocumentRef) -> list[SprintExecutionNode]:
        """Every node (lump or segments) placing one master, in declaration order."""
        return [node for node in self.nodes if node.ref == ref]

    def derived_waves(self) -> list[list[SprintExecutionNode]]:
        """Return deterministic topological waves over nodes, refusing a directed cycle."""

        analysis = self._execution_graph_analysis()
        return [list(wave) for wave in analysis.waves]


def _find_cycle_members(
    graph: SprintExecutionGraph, residual: list[SprintExecutionNode]
) -> list[SprintExecutionNode]:
    """Return the exact members of one directed cycle among the residual nodes.

    Kahn's algorithm leaves cycle members AND nodes downstream of a cycle in
    ``residual``; this extracts one cycle deterministically: DFS seeded from the
    residual node in declaration order, returning the stack slice between the
    repeated node.
    """

    try:
        return list(
            find_execution_graph_cycle(
                graph.nodes,
                as_execution_graph_edges(graph.edges),
                residual,
            )
        )
    except ExecutionGraphValidationError as exc:
        raise ValueError(exc.detail) from exc


@dataclass(frozen=True)
class LeafPlacement:
    """One master's authored and derived leaf-to-segment placement (L11-R2)."""

    placed: dict[str, SprintExecutionNode]
    unknown_leaf_ids: tuple[str, ...]
    unplaced_leaf_ids: tuple[str, ...]
    derived: dict[str, SprintExecutionNode]
    derived_all_blocked: bool


def derived_leaf_placement(
    graph: SprintExecutionGraph,
    master_ref: TaskDocumentRef,
    planned_leaf_ids: list[str],
    resolved_refs: set[TaskDocumentRef],
) -> LeafPlacement:
    """Map one master's planned leafs to its segments, deriving unplaced placements.

    ``resolved_refs`` names the masters that reached a terminal decision -- ``Completed`` or
    ``abandoned`` -- and therefore no longer block a segment.

    Pure: unplaced leafs (the master's leaf set grew after authoring) schedule as if
    appended to the master's latest unblocked segment -- latest by derived wave index,
    then node declaration order. When every segment is blocked the latest overall is
    used and ``derived_all_blocked`` flags the fallback. A lump master covers its leafs
    implicitly and reports no placement facts.
    """

    segments = [node for node in graph.nodes_for(master_ref) if node.kind == "segment"]
    if not segments:
        return LeafPlacement({}, (), (), {}, False)
    planned = list(dict.fromkeys(planned_leaf_ids))
    planned_set = set(planned)
    placed: dict[str, SprintExecutionNode] = {}
    for node in segments:
        for leaf in node.leafIds:
            placed[leaf] = node
    unknown = tuple(leaf for leaf in placed if leaf not in planned_set)
    unplaced = tuple(leaf for leaf in planned if leaf not in placed)
    derived: dict[str, SprintExecutionNode] = {}
    all_blocked = False
    if unplaced:
        target, all_blocked = _latest_unblocked_segment(graph, segments, resolved_refs)
        derived = {leaf: target for leaf in unplaced}
    return LeafPlacement(placed, unknown, unplaced, derived, all_blocked)


def _latest_unblocked_segment(
    graph: SprintExecutionGraph,
    segments: list[SprintExecutionNode],
    resolved_refs: set[TaskDocumentRef],
) -> tuple[SprintExecutionNode, bool]:
    analysis = graph._execution_graph_analysis()
    wave_of = {node: index for index, wave in enumerate(analysis.waves) for node in wave}
    declaration = {node: index for index, node in enumerate(graph.nodes)}
    predecessors: dict[SprintExecutionNode, list[SprintExecutionNode]] = {
        node: [] for node in graph.nodes
    }
    for predecessor_index, successor_index in analysis.resolvedEdgeIndexes:
        predecessors[graph.nodes[successor_index]].append(graph.nodes[predecessor_index])
    ordered = sorted(segments, key=lambda node: (wave_of[node], declaration[node]))
    for candidate in reversed(ordered):
        if all(predecessor.ref in resolved_refs for predecessor in predecessors[candidate]):
            return candidate, False
    return ordered[-1], True


def _leaf_trailing_number(leaf_id: str) -> int | None:
    match = re.search(r"(\d+)$", leaf_id)
    return int(match.group(1)) if match else None


def leaf_placement_facts(master_key: str, placement: LeafPlacement) -> list[dict[str, Any]]:
    """Shape one master's placement drift as reported facts (never silent, L11-R2/R6)."""
    facts: list[dict[str, Any]] = [
        {"kind": "unknown-leaf", "master": master_key, "leafId": leaf}
        for leaf in placement.unknown_leaf_ids
    ]
    facts += [
        {
            "kind": "unplaced-leaf",
            "master": master_key,
            "leafId": leaf,
            "derivedSegmentLeafs": list(placement.derived[leaf].leafIds),
            "derivedAllSegmentsBlocked": placement.derived_all_blocked,
        }
        for leaf in placement.unplaced_leaf_ids
    ]
    return facts


def numbering_drift_hints(graph: SprintExecutionGraph) -> list[dict[str, Any]]:
    """Report leaf-numbering inversions across derived waves (L11-R8); never refuses.

    A hint fires when a lower-numbered leaf of one master sits in a strictly later
    derived wave than a higher-numbered leaf of the same master (e.g. L3 in wave 3
    while L4 is in wave 1). Leaf ids without a trailing number are not comparable
    and never hint.
    """

    wave_of = {node: index for index, wave in enumerate(graph.derived_waves()) for node in wave}
    hints: list[dict[str, Any]] = []
    for ref in graph.master_refs():
        numbered = [
            (leaf, wave_of[node], number)
            for node in graph.nodes_for(ref)
            if node.kind == "segment"
            for leaf in node.leafIds
            if (number := _leaf_trailing_number(leaf)) is not None
        ]
        for lower_leaf, lower_wave, lower_number in numbered:
            for higher_leaf, higher_wave, higher_number in numbered:
                if lower_number < higher_number and lower_wave > higher_wave:
                    hints.append(
                        {
                            "kind": "leaf-numbering-inversion",
                            "master": ref.key,
                            "lowerNumberLeafId": lower_leaf,
                            "lowerNumberWave": lower_wave + 1,
                            "higherNumberLeafId": higher_leaf,
                            "higherNumberWave": higher_wave + 1,
                        }
                    )
    return hints


class SubTaskRef(_Doc):
    """One slice in a master's series index; ``status`` drives the ✅/🔨/⬜ marker.

    On an orchestration sprint the row may carry a typed ``masterRef`` (L14-R1): the
    exact commanded master document it tracks, rendered as a real markdown link. Leaf
    rows on an ordinary master never set it; optional so legacy rows parse unchanged.
    """

    number: str
    name: str
    file: str = ""
    status: DocStatus = "planning"
    scope: str = ""
    masterRef: TaskDocumentRef | None = None
    retirement: MasterRetirementProof | None = None

    @model_validator(mode="after")
    def _retired_row_is_plain(self) -> Self:
        # A retired row may keep a ``file`` cell: the seat document of the legacy row it took the
        # place of, so that the seat's documents stay reachable from the sprint.
        if self.retirement is not None and (
            self.masterRef is not None or self.status != "abandoned"
        ):
            raise ValueError("a retired master row is abandoned and carries no live masterRef")
        return self


class DiscardSourceProof(_Doc):
    """Exact accepted state of one child source side at discard admission."""

    state: Literal["missing", "present"]
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    size: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _proof_matches_state(self) -> Self:
        carries_any_bytes = self.sha256 is not None or self.size is not None
        carries_complete_bytes = self.sha256 is not None and self.size is not None
        if (self.state == "present" and not carries_complete_bytes) or (
            self.state == "missing" and carries_any_bytes
        ):
            raise ValueError("discard source proof state must match complete digest and size")
        return self


class DiscardUnstartedProof(_Doc):
    """Compact typed proof retained after a planning leaf source is removed."""

    version: Literal["task-unstarted-evidence/v1"] = "task-unstarted-evidence/v1"
    taskDocumentRef: TaskDocumentRef
    taskState: Literal["planning-unstarted"] = "planning-unstarted"
    enclosureState: Literal["absent"] = "absent"
    locatorState: Literal["absent"] = "absent"
    doorState: Literal["absent"] = "absent"
    operationState: Literal["absent"] = "absent"
    seatState: Literal["absent"] = "absent"
    reviewState: Literal["absent"] = "absent"
    commitState: Literal["absent"] = "absent"
    childJson: DiscardSourceProof
    childMarkdown: DiscardSourceProof
    fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class DiscardedSubTask(_Doc):
    """Parent-owned audit for one leaf removed before execution began."""

    number: str
    name: str
    file: str
    scope: str = ""
    disposition: Literal["discard-unstarted"] = "discard-unstarted"
    reason: str
    discardedAt: str
    proof: DiscardUnstartedProof

    @field_validator("number", "name", "file", "reason", "discardedAt")
    @classmethod
    def _trim_required_discard_value(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("discard-unstarted audit identity, reason, and time must not be blank")
        return trimmed

    @field_validator("file")
    @classmethod
    def _require_direct_markdown_source(cls, value: str) -> str:
        path = PurePosixPath(value)
        if path.is_absolute() or path.parent != PurePosixPath() or path.suffix != ".md":
            raise ValueError("discard-unstarted audit file must be one direct Markdown child")
        return value


SprintSeatState = Literal["planned", "active", "retired"]


class SprintSeat(_Doc):
    """One first-class seat of an orchestration sprint (L14-R3).

    Mirrors the manager-seat precedent on master docs: the sprint document owns the
    seat record, so seat task documents leave the sprint's task index (existing ones
    stay on disk as historical records). ``identity`` is a correlatable session or
    catalog id — provenance for correlation, never an authority source.
    """

    role: str
    label: str = ""
    identity: str | None = None
    state: SprintSeatState = "planned"

    @field_validator("role")
    @classmethod
    def _check_sprint_role(cls, value: str) -> str:
        role = value.strip()
        allowed = SPRINT_ROLES | {"reviewer"}
        if canonical_role(role) not in allowed:
            raise ValueError(f"sprint seat role must be one of {sorted(allowed)}")
        return role

    @field_validator("identity")
    @classmethod
    def _trim_identity(cls, value: str | None) -> str | None:
        if value is None:
            return None
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("sprint seat identity must not be blank")
        return trimmed


class Section(_Doc):
    """One ordered section of a master render: freeform prose or a structured block.

    ``freeform`` renders the heading + ``body`` verbatim; ``subTasks`` and
    ``sharedDecisions`` render the generated block (the series list / the decisions
    table) with ``body`` as optional intro prose, at this position in the order.
    """

    kind: Literal["freeform", "subTasks", "sharedDecisions"] = "freeform"
    heading: str
    body: str = ""


class ExpectedKnowledgeEffect(_Doc):
    """One declared knowledge effect of a leaf, written before implementation (MIK-R11 rule 1).

    ``subject`` is ``invariant:<INV-ID>``, ``family:<FAM-ID>`` or ``new:<hand-off label>``;
    ``effect`` is one of the nine effect labels; ``requirementRef`` is the packet identity
    ``<stable ID>@v<n>`` the effect answers. The task plane checks the shape only: it never reads
    knowledge, so an ID the memory does not hold is the worklist's ``subject_unknown`` fact.
    """

    subject: str = Field(min_length=1, max_length=512, pattern=DECLARED_SUBJECT_PATTERN)
    effect: EffectLabel
    requirementRef: str = Field(min_length=1, max_length=256, pattern=REQUIREMENT_REF_PATTERN)


IntentReviewState = Literal["pending", "review-first", "go"]

# The named refusal every start of a leaf answers while its intent review is open
# (MIK-R189 rule 2). The gate, the stage move and the role launch all answer with it.
INTENT_REVIEW_REFUSAL = "intent-review-open"
INTENT_REVIEW_ERASURE_REFUSAL = "intent-review-erasure-refused"


class IntentReviewRevision(_Doc):
    """The revision the developer agreed to at the go (MIK-R189 rule 8).

    ``revisionId`` names the revision he said yes to, ``sha256`` is the digest of its bytes and
    ``packetVersions`` lists the packet identities (``<stable ID>@v<n>``) it illustrated. The
    revision is pinned here and copied into the leaf's reference folder; it never overrides the
    packets.
    """

    revisionId: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    packetVersions: list[str] = Field(default_factory=list)

    @field_validator("revisionId")
    @classmethod
    def _trim_revision_id(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("an agreed revision id must not be blank")
        return trimmed

    @field_validator("packetVersions")
    @classmethod
    def _check_packet_versions(cls, value: list[str]) -> list[str]:
        trimmed = [version.strip() for version in value]
        if any(not version for version in trimmed):
            raise ValueError("an agreed revision's packet versions must not be blank")
        if len(set(trimmed)) != len(trimmed):
            raise ValueError("an agreed revision's packet versions must be unique")
        return trimmed


class IntentReview(_Doc):
    """The architect's record of the developer's answer before a leaf starts (MIK-R189 rule 8).

    ``pending`` (a leaf created after the rule landed) and ``review-first`` both refuse every
    start of the leaf with :data:`INTENT_REVIEW_REFUSAL`; ``go`` admits it. ``agreed`` is not a
    state: the agreed revision is the field ``agreedRevision``, written together with ``go``.
    The record holds no agent id -- the decision stays the architect's document, not a session's.
    """

    state: IntentReviewState
    decisionRef: str | None = None
    agreedRevision: IntentReviewRevision | None = None

    @field_validator("decisionRef")
    @classmethod
    def _trim_decision_ref(cls, value: str | None) -> str | None:
        if value is None:
            return None
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("an intent-review decision reference must not be blank")
        return trimmed

    @model_validator(mode="after")
    def _agreed_revision_rides_the_go(self) -> Self:
        if self.agreedRevision is not None and self.state != "go":
            raise ValueError(
                "agreedRevision is written with the go; an intent review that is "
                f"{self.state!r} carries no agreed revision"
            )
        return self


def intent_review_open(document: TaskDocument) -> IntentReview | None:
    """The open intent review that refuses this leaf's start, or ``None``.

    A leaf without the field is every leaf from before the rule: it was never asked, so it is
    admitted (MIK-R189 rule 2, "old leaves").
    """

    review = document.intentReview
    if review is None or review.state == "go":
        return None
    return review


def intent_review_refusal(document: TaskDocument) -> str | None:
    """The refusal text naming ``intent-review-open`` for this leaf, or ``None`` when admitted."""

    review = intent_review_open(document)
    if review is None:
        return None
    return (
        f"{INTENT_REVIEW_REFUSAL}: leaf {document.id!r} waits for the architect's go; its intent "
        f"review is {review.state!r}, so no start of it is admitted. The architect records the "
        "developer's answer as `go` in `intentReview` through task_doc, then the same start is "
        "admitted. Do not retry this start."
    )


def intent_review_stage_refusal(
    original: TaskDocument | None, candidate: TaskDocument
) -> str | None:
    """Refuse moving a leaf to ``inProgress`` while its intent review is open (MIK-R189 rule 2)."""

    if candidate.kind != "subTask" or candidate.status != "inProgress":
        return None
    if original is not None and original.status not in {"planning", "abandoned"}:
        return None
    return intent_review_refusal(candidate)


def intent_review_erasure_refusal(
    operation: str, original: TaskDocument | None, candidate: TaskDocument
) -> str | None:
    """Refuse dropping an existing leaf ``intentReview`` across any write route (MIK-R189 rule 8)."""

    if original is None or original.intentReview is None or candidate.intentReview is not None:
        return None
    return (
        f"{INTENT_REVIEW_ERASURE_REFUSAL}: {operation} cannot drop intentReview; it records "
        "the developer's answer before any start. Re-supply the same value, or change it "
        "with task_doc set_field fields.intentReview."
    )


#: The frame id whose retained revisions hold the agreed page (MIK-R189 rule 9).
AGREED_FRAME_ID = "explainer"
#: A symlink on the way to the retained revision is refused, never followed (rule 9).
AGREED_REVISION_SYMLINK_REFUSAL = "agreed-revision-symlink-refused"


@dataclass(frozen=True)
class ResolvedAgreedRevision:
    """The agreed revision, resolved from its strict fields to its exact retained bytes.

    ``revision`` is the retained revision number the strict ``revisionId`` names, ``manifest_path``
    the revision's manifest and ``manifest_bytes`` its exact bytes. ``sha256`` is the digest the
    architect recorded at the go, and ``digest_verified`` whether the retained manifest still
    carries it: the same validated agreement identifies, seals and supplies the actual agreed page
    to display, removal, receipts and the enclosure copy (MIK-R189 rule 9).
    """

    revision: int
    revision_id: str
    sha256: str
    packet_versions: tuple[str, ...]
    manifest_path: Path
    manifest_bytes: bytes
    digest_verified: bool


def resolve_agreed_revision(
    task_root: Path,
    document: TaskDocument | IntentReview | IntentReviewRevision | Mapping[str, Any] | None = None,
    *,
    leaf_id: str | None = None,
    frame_id: str = AGREED_FRAME_ID,
) -> ResolvedAgreedRevision | None:
    """Resolve ``intentReview.agreedRevision`` through its strict fields to the exact retained revision.

    Only the strict native record counts (MIK-R189 rule 8): ``revisionId`` names the retained
    revision, ``sha256`` is the digest of its manifest bytes and ``packetVersions`` cites the
    packets the agreed page illustrated. The resolver accepts a task document, its
    ``intentReview``, the ``agreedRevision`` record itself, or a JSON mapping carrying one of
    those -- never loose packet keys. The retained revisions live under
    ``<task_root>/notes/reports/review-frames/<leaf>/``. An agreement whose record fails the strict
    schema, or whose revision is not retained there, resolves to ``None``; a retained manifest
    whose bytes no longer match the recorded digest resolves with ``digest_verified`` false, so
    consumers refuse instead of guessing. A symlink on the way is refused, never followed.
    """

    agreement = _strict_agreement(document)
    if agreement is None:
        return None
    resolved_leaf = _agreement_leaf(document, leaf_id)
    if resolved_leaf is None:
        return None
    frames_base = _refuse_symlink_parents(task_root)
    revision = agreement.revisionId.strip()
    number_candidates = _revision_number_candidates(revision)
    for area_name in _area_candidates(resolved_leaf, document):
        area = frames_base / area_name
        if area.is_symlink():
            raise ValueError(f"{AGREED_REVISION_SYMLINK_REFUSAL}: {area} is a symlink")
        if not area.is_dir():
            continue
        for revisions_dir in _revision_roots(area, frame_id):
            found = _match_revision_dir(revisions_dir, number_candidates)
            if found is None:
                continue
            manifest_path = found / "manifest.json"
            if manifest_path.is_symlink() or not manifest_path.is_file():
                return ResolvedAgreedRevision(
                    revision=int(found.name),
                    revision_id=revision,
                    sha256=agreement.sha256,
                    packet_versions=tuple(agreement.packetVersions),
                    manifest_path=manifest_path,
                    manifest_bytes=b"",
                    digest_verified=False,
                )
            manifest_bytes = manifest_path.read_bytes()
            verified = _manifest_carries_digest(manifest_bytes, agreement.sha256)
            return ResolvedAgreedRevision(
                revision=int(found.name),
                revision_id=revision,
                sha256=agreement.sha256,
                packet_versions=tuple(agreement.packetVersions),
                manifest_path=manifest_path,
                manifest_bytes=manifest_bytes,
                digest_verified=verified,
            )
    return None


def _strict_agreement(
    document: TaskDocument | IntentReview | IntentReviewRevision | Mapping[str, Any] | None,
) -> IntentReviewRevision | None:
    """The one strict agreement record, or ``None`` when the input does not carry a valid one."""

    raw = _raw_agreement(document)
    if raw is None:
        return None
    if isinstance(raw, IntentReviewRevision):
        return raw
    try:
        return IntentReviewRevision.model_validate(raw)
    except ValidationError:
        return None


def _raw_agreement(
    document: TaskDocument | IntentReview | IntentReviewRevision | Mapping[str, Any] | None,
) -> Mapping[str, Any] | IntentReviewRevision | None:
    """The agreement record the source carries, extracted before its strict validation."""

    if isinstance(document, IntentReviewRevision):
        return document
    if isinstance(document, IntentReview):
        return document.agreedRevision
    if isinstance(document, TaskDocument):
        return None if document.intentReview is None else document.intentReview.agreedRevision
    if not isinstance(document, Mapping):
        return None
    raw: object | None = None
    if "intentReview" in document:
        review = document.get("intentReview")
        if isinstance(review, Mapping):
            raw = review.get("agreedRevision")
    elif any(key in document for key in ("revisionId", "sha256", "packetVersions")):
        raw = document
    return raw if isinstance(raw, Mapping) else None


def _agreement_leaf(
    document: TaskDocument | IntentReview | IntentReviewRevision | Mapping[str, Any] | None,
    leaf_id: str | None,
) -> str | None:
    if leaf_id:
        return leaf_id
    if isinstance(document, TaskDocument):
        return document.id
    if isinstance(document, Mapping) and isinstance(document.get("id"), str):
        return str(document["id"])
    return None


def _area_candidates(leaf_id: str, document: object) -> list[str]:
    slug = ""
    if isinstance(document, TaskDocument):
        slug = document.slug
    elif isinstance(document, Mapping) and isinstance(document.get("slug"), str):
        slug = str(document["slug"])
    return list(dict.fromkeys(name for name in (slugify(leaf_id), leaf_id, slug) if name))


def _refuse_symlink_parents(task_root: Path) -> Path:
    """The task-owned frame store root, after refusing a symlink on the way to it."""

    frames_base = task_root / "notes" / "reports" / "review-frames"
    for parent in (task_root / "notes", task_root / "notes" / "reports", frames_base):
        if parent.is_symlink():
            raise ValueError(f"{AGREED_REVISION_SYMLINK_REFUSAL}: {parent} is a symlink")
    return frames_base


def _revision_roots(area: Path, frame_id: str) -> list[Path]:
    """The retained-revision directories of one frame area: its own and every child frame's."""

    if not area.is_dir():
        return []
    roots: list[Path] = []
    for candidate in [area / frame_id, *sorted(area.iterdir())]:
        if candidate.is_symlink():
            raise ValueError(f"{AGREED_REVISION_SYMLINK_REFUSAL}: {candidate} is a symlink")
        if candidate.is_dir() and (candidate / "revisions").is_dir():
            roots.append(candidate / "revisions")
    return roots


def _revision_number_candidates(revision_id: str) -> list[str]:
    """The directory names one ``revisionId`` can name: itself, and its number's spellings."""

    cleaned = revision_id.strip()
    candidates = [cleaned]
    digits = re.sub(r"^[^0-9]+", "", cleaned)
    if digits and digits.isdecimal():
        for variant in (str(int(digits)), f"rev-{int(digits)}"):
            if variant not in candidates:
                candidates.append(variant)
    return candidates


def _match_revision_dir(revisions_dir: Path, candidates: list[str]) -> Path | None:
    """The exact retained revision directory the strict id names, refusing symlinks on the way.

    A retained revision's directory name is a decimal number; a candidate name that is not one
    cannot be the exact retained revision the strict record identifies.
    """

    if revisions_dir.is_symlink() or not revisions_dir.is_dir():
        return None
    for name in candidates:
        if not name.isdecimal():
            continue
        candidate = revisions_dir / name
        if candidate.is_symlink():
            raise ValueError(f"{AGREED_REVISION_SYMLINK_REFUSAL}: {candidate} is a symlink")
        if candidate.is_dir():
            return candidate
    return None


def _manifest_carries_digest(manifest_bytes: bytes, sha256: str) -> bool:
    """Whether the manifest's own bytes, or its declared artifact digest, carry the strict digest."""

    if hashlib.sha256(manifest_bytes).hexdigest() == sha256:
        return True
    try:
        parsed = json.loads(manifest_bytes)
    except (OSError, ValueError):
        return False
    return isinstance(parsed, dict) and sha256 in {
        str(parsed.get("artifactDigest") or ""),
        str(parsed.get("artifact_digest") or ""),
    }


class TaskDocument(_Doc):
    schema_: Literal["ar-task-document/v1"] = Field(default=TASK_DOCUMENT_SCHEMA, alias="schema")
    id: str
    slug: str
    title: str
    kind: DocKind
    status: DocStatus = "planning"
    # Descriptive status suffix appended after the strict enum, e.g.
    # "**Status:** inProgress -- <description>" (R4); the enum stays the dashboard lever.
    statusNote: str | None = None
    repo: str
    type: str = ""
    createdAt: str
    completedAt: str | None = None
    waitsFor: list[str] | None = None
    master: str | None = None
    # Extra "**Key:** value" header lines beyond the standard block (e.g. Verified/Source); R4.
    headerNotes: list[HeaderNote] = Field(default_factory=list)
    seriesContractPath: str | None = None
    # Sprint-owned branch identity.  A manager's master integration edge is based on this
    # declaration, never on whichever branch the repository checkout happens to have active.
    integrationBranch: str | None = None
    # Organizational containment and Git execution topology are distinct. Legacy documents may
    # omit these fields only so the explicit migration operation can read and upgrade them; no
    # consumer may infer a default.
    executionNature: MasterExecutionNature | None = None
    executionGraph: SprintExecutionGraph | None = None
    enclosures: list[TaskEnclosureRef] = Field(default_factory=list)
    # Typed seat/report stores are reclaimable. Before their last row is removed, one compact
    # first-observation marker is registered here so historical execution can never become
    # "never started". One marker per source kind and role keeps the task document bounded.
    executionRegistrations: list[TaskExecutionRegistration] = Field(default_factory=list)
    lifecycleId: str | None = None
    # MIK-R08 definition 5: a knowledge-maintenance leaf classifies every entry of its memory base,
    # not only those its code change reaches. Absent means false; only ``true`` is ever written.
    knowledgeMaintenanceScope: bool | None = None
    # MIK-R11: the invariant and family effects the leaf expects, declared before implementation.
    # Absent means no declaration: every worklist item is ``unplanned``.
    expectedKnowledgeEffects: list[ExpectedKnowledgeEffect] | None = None
    # Guarantees independently requiring formal proof coverage regardless of FCL-* existence.
    proofRequiredTargets: tuple[InvariantId | FamilyId, ...] = ()
    # The families and rules a consolidation pass reads again; a non-empty list makes the document
    # a consolidation task (:mod:`.consolidation_list`). Absent: an ordinary task.
    consolidationList: ConsolidationList | None = None
    # MIK-R189 rule 8: the architect's record of the developer's answer before a start. Absent is
    # an older leaf, which is admitted; ``pending`` and ``review-first`` refuse every start of the
    # leaf with ``intent-review-open``. ``go``, with the agreed revision, admits it.
    intentReview: IntentReview | None = None
    objective: str = ""
    requirements: list[str | ApprovedRequirementPacketRef] = Field(default_factory=list)
    design: str | None = None
    nonGoals: str | None = None
    acceptance: str | None = None
    steps: list[Step] = Field(default_factory=list)
    codeExamples: list[CodeExample] = Field(default_factory=list)
    # Why code examples are absent (e.g. "Drafted at the plan gate.") -- distinguishes a
    # planning slice that defers its examples from a task that genuinely needs none (R3).
    codeExamplesNote: str | None = None
    decisions: list[Decision] = Field(default_factory=list)
    routeReview: RouteReviewRecord | None = None
    # Missing review state means zero rounds.  The state is written only by the dedicated
    # begin/record review operations; generic task mutations cannot rewrite it.
    reviewState: ReviewState | None = None
    memoryReviewState: MemoryReviewState | None = None
    # Typed Worker reliance assumptions handed off for deterministic ASM-* materialization.
    workerAssumptions: ProducerAssumptionAccount | None = None
    openQuestions: list[str | AcceptanceObligationQuestion] = Field(default_factory=list)
    references: list[str] = Field(default_factory=list)
    # subTasks is the master series index (master-only). sections is the master's ordered
    # render plan AND, since R4, freeform extra sections on a leaf doc (appended after the template).
    subTasks: list[SubTaskRef] = Field(default_factory=list)
    # Planning removal is not completion. The parent retains this compact typed audit after the
    # live row and child JSON/Markdown disappear, which also makes a lost-response retry
    # idempotently observable without a queue tombstone or filesystem scan.
    discardedSubTasks: list[DiscardedSubTask] = Field(default_factory=list)
    sections: list[Section] = Field(default_factory=list)
    # The orchestration-command relation (260703-L14): a ``master`` doc that carries a non-empty
    # ``orchestrates`` list IS an orchestration task -- each entry names a master task it commands
    # (its task folder / doc id / title; the dashboard matches forgivingly). Additive: there is no
    # new task kind, docs without the field are untouched, and masters named nowhere stay top-level.
    orchestrates: list[str] = Field(default_factory=list)
    # The sprint's first-class seats (L14-R3): role + label + correlatable identity + state.
    # Legal only on an orchestration sprint; roles are unique among non-retired seats.
    seats: list[SprintSeat] = Field(default_factory=list)

    _unreadable_review: dict[str, tuple[Any, str]] = PrivateAttr(default_factory=dict)

    @model_validator(mode="wrap")
    @classmethod
    def _launch_without_unreadable_review(
        cls, value: Any, handler: ModelWrapValidatorHandler[Self]
    ) -> Self:
        try:
            return handler(value)
        except ValidationError as error:
            fallback = launch_review_fallback(value, error)
            if fallback is None:
                raise
            data, unreadable = fallback
            document = handler(data)
            document._unreadable_review = unreadable
            return document

    @property
    def review_read_error(self) -> str | None:
        return "; ".join(error for _, error in self._unreadable_review.values()) or None

    @model_serializer(mode="wrap")
    def _preserve_unreadable_review(
        self, handler: SerializerFunctionWrapHandler, info: SerializationInfo
    ) -> dict[str, Any]:
        serialized = preserve_unreadable_review(handler(self), self._unreadable_review, info)
        if not self.proofRequiredTargets:
            serialized.pop("proofRequiredTargets", None)
        return serialized

    @model_validator(mode="after")
    def _check_kind_fields(self) -> Self:
        if self.kind == "master":
            self._check_master_fields()
        else:
            self._check_nonmaster_fields()
        self._check_execution_fields()
        self._check_sprint_rows_and_seats()
        self._check_discarded_subtasks()
        self._normalize_integration_branch()
        check_expected_knowledge_effects(
            self.kind,
            self.expectedKnowledgeEffects,
            [one for one in self.requirements if isinstance(one, ApprovedRequirementPacketRef)],
        )
        check_consolidation_list(self.kind, self.consolidationList)
        require_unique(self.proofRequiredTargets, what="proofRequiredTargets")
        return self

    def _check_master_fields(self) -> None:
        if (
            self.steps
            or self.codeExamples
            or self.codeExamplesNote is not None
            or self.lifecycleId is not None
            or self.executionRegistrations
            or self.intentReview is not None
            or self.workerAssumptions is not None
        ):
            raise ValueError(
                "a master document has no steps, codeExamples, codeExamplesNote, lifecycleId, "
                "executionRegistrations, intentReview, or workerAssumptions"
            )

    def _check_nonmaster_fields(self) -> None:
        if self.routeReview is not None and self.routeReview.scope is not None:
            raise ValueError("an atomic-master route-review scope is master-only")
        master_only = {
            "subTasks": self.subTasks,
            "discardedSubTasks": self.discardedSubTasks,
            "orchestrates": self.orchestrates,
            "seats": self.seats,
        }
        present = next((name for name, value in master_only.items() if value), None)
        if present is not None:
            raise ValueError(f"a {self.kind} document has no {present} (master-only)")
        if any(section.kind != "freeform" for section in self.sections):
            raise ValueError(f"a {self.kind} document allows only freeform sections")
        if self.codeExamplesNote is not None and self.codeExamples:
            raise ValueError(
                "codeExamplesNote explains why code examples are absent; "
                "it cannot be set alongside codeExamples"
            )
        if self.executionNature is not None or self.executionGraph is not None:
            raise ValueError(
                f"a {self.kind} document has no executionNature or executionGraph (master-only)"
            )
        if self.kind != "subTask" and self.executionRegistrations:
            raise ValueError("only a subTask may carry leaf execution registrations")
        registration_keys = [(item.sourceKind, item.role) for item in self.executionRegistrations]
        if len(registration_keys) != len(set(registration_keys)):
            raise ValueError("task execution registrations must be unique by source kind and role")

    def _check_discarded_subtasks(self) -> None:
        discarded = [item.number for item in self.discardedSubTasks]
        if len(discarded) != len(set(discarded)):
            raise ValueError("discardedSubTasks numbers must be unique")
        live = {item.number for item in self.subTasks}
        overlap = sorted(live.intersection(discarded))
        if overlap:
            raise ValueError(
                "a discardedSubTasks identity cannot also remain live: " + ", ".join(overlap)
            )
        for item in self.discardedSubTasks:
            proof_ref = item.proof.taskDocumentRef
            expected_name = PurePosixPath(item.file).with_suffix(".json").name
            if (
                proof_ref.repository != self.repo
                or PurePosixPath(proof_ref.path).name != expected_name
            ):
                raise ValueError(
                    "discardedSubTasks proof identity must match the parent repository and file"
                )

    @property
    def is_sprint(self) -> bool:
        """Whether this is an orchestration sprint, for every reader that asks.

        A sprint commands masters. One that lost its last master to a retirement commands
        nothing any more and is a sprint still: it holds the retirement rows, and a master can be
        attached to it again.
        """

        return self.kind == "master" and (
            bool(self.orchestrates) or any(row.retirement is not None for row in self.subTasks)
        )

    def _check_execution_fields(self) -> None:
        if self.kind != "master":
            return
        if self.is_sprint and self.executionNature is not None:
            raise ValueError("an orchestration sprint has no executionNature")
        if not self.orchestrates and self.executionGraph is not None:
            raise ValueError("executionGraph belongs only to an orchestration sprint")

    def _check_sprint_rows_and_seats(self) -> None:
        """Typed sprint linkage is sprint-only (L14): masterRef rows and seats require command."""
        if any(row.masterRef is not None for row in self.subTasks) and (
            self.kind != "master" or not self.orchestrates
        ):
            raise ValueError(
                "a subTasks row with masterRef belongs only to an orchestration sprint"
            )
        if not self.seats:
            return
        if not self.is_sprint:
            raise ValueError("seats belong only to an orchestration sprint")
        live_roles = [canonical_role(seat.role) for seat in self.seats if seat.state != "retired"]
        if len(set(live_roles)) != len(live_roles):
            raise ValueError("sprint seat roles must be unique among planned/active seats")

    def _normalize_integration_branch(self) -> None:
        if self.integrationBranch is None:
            return
        branch = self.integrationBranch.strip()
        if self.kind != "master":
            raise ValueError("integrationBranch is master-only")
        if not self.is_sprint:
            raise ValueError(
                "integrationBranch belongs only to an orchestration sprint with orchestrates"
            )
        if not branch:
            raise ValueError("integrationBranch must not be blank")
        self.integrationBranch = branch


def series_total(doc: TaskDocument) -> int:
    """A master's checkboxes are its subtasks that will run: each such ``SubTaskRef`` is one box.

    An abandoned row is left out. It is neither done nor still to do, so counting it would keep
    a master whose remaining rows are all ``Completed`` from reading complete;
    :func:`series_abandoned` names those rows beside the figure instead.
    """
    return len(doc.subTasks) - series_abandoned(doc)


def series_done(doc: TaskDocument) -> int:
    """Checked boxes = subtasks whose *declared* status is ``Completed``.

    The declared subtask status is the lever and is authoritative: a slice marked
    ``Completed`` in the master counts as done even if its own leaf doc still has open
    boxes. Never derived from a slice's internal steps. An abandoned row is not done.
    """
    return sum(1 for sub in doc.subTasks if sub.status == "Completed")


def series_abandoned(doc: TaskDocument) -> int:
    """Rows that will not run, a retired master's row among them; named beside done/total."""
    return sum(1 for sub in doc.subTasks if sub.status == "abandoned")
