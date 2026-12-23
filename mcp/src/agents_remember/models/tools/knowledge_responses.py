"""Strict response models for the three mounted ``knowledge_*`` operations.

``knowledge_read``, ``knowledge_diff`` and ``knowledge_integrity_check`` read a memory tree's text
knowledge (MIK-R26 rule 5); ``knowledge_change`` and ``knowledge_project`` left the registered set
with the canonical database. Each model here is a strict ``ToolResponse``, so the field set is the
wire contract rather than a convention.

**One shape, not five.** Requirement 6.8 says a mounted tool's response payload is the same view
payload requirements 2 and 3 define, "not a second shape". A tool that re-rendered a view in its own
format would create a second renderer and therefore a second place for the classification rule to be
violated, so the payload travels as the typed view payload's own JSON and this module adds only the
envelope around it.

**A memory tree is named, never hidden (MIK-R23).** A read's ``memoryRoot`` names a converted
memory tree; the handler reads the tree's derived index and states ``memoryTree``: the tree root,
its key, the index state and every file a ``partial`` index could not read, plus ``indexComplete``
(``false`` when it was read from a partial index). A partial index is never presented as complete:
a read from one also reports ``completeWithinDeclaredScope: false``. ``repositoryId`` is the
index's constant namespace, which the server supplies. ``knowledge_diff`` reads Git trees, not an
index, and carries none of these.

**A read is a bounded page (MIK-R02).** A read of a memory tree adds ``page``: the
shared token threshold, the memory tree, the selection policy and manifest, and the walk's
``total``, ``returned`` (through this page) and ``remaining`` rows, ``enumerationComplete``, the
``headerReference`` a page that continues a family starts with, and ``flags: ["oversized_row"]``
when one row alone exceeds the threshold. ``continuation`` is the shared token, which this tool
resumes whichever surface minted it; resuming the published-intent block's token answers
``state: "page"`` with the scope page as ``payload``.

**Proofs beside the view (MIK-R28 rule 4).** An ``invariant`` or ``family`` read from a memory tree
adds ``proofs``: the ``proves`` entries of the invariant, or of every family member, each
``{id, invariant, path, anchor, facet, sidecar}``. A proof states what its test demonstrates, never
that the test passed or that the invariant holds. The field is absent for the other views.

**Currentness beside the view (MIK-R03).** A read from a memory tree adds ``currentness``: the
state of every invariant the view returns (and of every member of every family it returns) at the
code tree the caller named with ``codeTreeId`` -- ``stale``, ``unverifiable``, ``unrealized`` or
``current`` -- with each entry that is not current, the counts by state and each family's stale
members. With no ``codeTreeId`` every realized invariant is ``unverifiable``; ``HEAD`` is never
substituted. The counts cover every invariant the answer carries, whether it names the invariant
(for example as a relationship) or returns it in full, plus every member of a family it carries. A
failure of the currentness step is stated as ``unverifiableReason`` and never refuses the read.
The view payload is unchanged, so a stale invariant stays visible.

**The family-complete leaf read and family names (MIK-R01).** A
``source_context`` read of a path is the leaf read: ``state: "page"`` whose ``payload.rows``
hold the path's invariants, each containing family's header and remaining members, their entries
(each with its state) and the advertised families, in one declared order. An ``invariant`` view adds
``families``, the families containing its invariant by ID and title.

**Route-chain families (MIK-R05).** After that content, ``payload.rows`` hold one compact
``chain_family`` row per family with a route on the path's directory or an ancestor, and
``payload.routeChain`` states the mechanical chain (``no_governing_family`` when no route
covers it). A ``registration_absent`` refusal of a path carries the same ``routeChain``. A
``source_context`` read naming ``familyRevisionId`` and no path returns that family's full
content.

**A refusal is a state, not a partial success.** ``state`` is ``view``/``result`` or
``refused``, and the refusal fields name the offending input. A handler never translates a
refusal into an empty result or a default value, so a caller can always tell "nothing was
selected" from "the selection was refused".
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from agents_remember.models.base import ToolResponse

__all__ = [
    "KnowledgeDiffResponse",
    "KnowledgeIntegrityCheckResponse",
    "KnowledgeReadResponse",
]


class KnowledgeReadResponse(ToolResponse):
    """``knowledge_read``: one named view's payload, or one typed refusal.

    ``view`` and ``snapshot`` are echoed beside the payload so a caller can tell which of the three
    views it received and which snapshot it was read at without parsing the payload's own body. The
    payload itself is the view payload verbatim -- the same object requirements 2 and 3 define.

    Since MIK-R109 rule 2 the payload's rows name records instead of carrying them: each row
    holds the text ID, kind, computed state and memory-checkout location. The file is
    memory-root-relative beside the answered absolute ``memoryTree.memoryRoot`` for a caller
    reading its own memory worktree, and absolute with ``memoryCommit`` beside the answer for
    a caller with no memory worktree. ``memoryCommit`` is
    the memory commit the locations were read from, beside the absolute ``memoryRoot`` the
    ``memoryTree`` block already names; ``memoryDirty`` says whether the checkout holds
    uncommitted changes. Any other view name is refused as ``unknown_view``.
    """

    operation: Literal["knowledge_read"] = "knowledge_read"
    state: Literal["view", "page", "refused"]
    view: str
    repositoryId: str
    snapshot: str | None = None
    completeWithinDeclaredScope: bool | None = None
    continuation: str | None = None
    page: dict[str, Any] | None = None
    threshold: dict[str, Any] | None = None
    payload: dict[str, Any] | None = None
    memoryTree: dict[str, Any] | None = None
    memoryCommit: str | None = None
    memoryDirty: bool | None = None
    report: str | None = None
    indexComplete: bool | None = None
    proofs: list[dict[str, Any]] | None = None
    currentness: dict[str, Any] | None = None
    families: list[dict[str, Any]] | None = None
    routeChain: dict[str, Any] | None = None
    refusalCode: str | None = None
    refusalDetail: str | None = None
    # MIK-R73 rule 2: the `record` view answers the reader's truth view of one record -- its
    # fields, its links with their states, and its history rows, each bounded with its total.
    record: dict[str, Any] | None = None
    # The record's derived state and its writer as ``role/model``, repeated beside ``record`` as
    # short scalars so that an answer cut to its overflow short form still names both.
    recordState: str | None = None
    writer: str | None = None
    prose: dict[str, Any] | None = None
    memoryRoot: str | None = None
    outgoing: list[dict[str, Any]] | None = None
    incoming: list[dict[str, Any]] | None = None
    timeline: dict[str, Any] | None = None
    outgoingCount: int | None = None
    incomingCount: int | None = None
    timelineCount: int | None = None
    outgoingTruncated: bool | None = None
    incomingTruncated: bool | None = None
    timelineTruncated: bool | None = None
    outgoingState: dict[str, Any] | None = None
    invariant: dict[str, Any] | None = None
    family: dict[str, Any] | None = None
    decision: dict[str, Any] | None = None
    facet: dict[str, Any] | None = None
    dependent: dict[str, Any] | None = None
    formalEvidence: dict[str, Any] | None = None
    formalStatus: dict[str, Any] | None = None
    # MIK-R118 rule 6 and MIK-R124 rule 7: the `weakness` and `dependent` views answer rows of
    # those two record kinds, their counts, and -- when rows remain -- how to read on.
    rows: list[dict[str, Any]] | None = None
    counts: dict[str, Any] | None = None
    readOn: dict[str, Any] | None = None
    # The `consolidation_proposal` view: the way the read chose, the subject it named, and the
    # rules in no family that way proposes beside its family rows.
    proposal: dict[str, Any] | None = None


class KnowledgeDiffResponse(ToolResponse):
    """``knowledge_diff``: names beside a report of the comparison, or one refusal.

    Since MIK-R109 rule 3 the answer no longer carries the comparison: the
    whole comparison (the changed knowledge files with their patches,
    grouped by record and by source path, over the reviewer's own
    computation, with no inferred semantic effect label) is written as a
    caller-readable report. The answer holds the two trees it compared
    (``beforeTree``/``afterTree`` beside the named revisions), the count of
    changes by kind (``counts``: changed files by Git status, groups by
    listing), every changed record up to the list bound in decision order
    (``decisionRecords``: text ID, kind, change, authoritative index path
    inside the memory tree, joined with the answered absolute
    ``memoryRoot``; ``decisionRecordCount`` the total), and the report's location
    (``report``), openable as written. ``complete``/``diff``/``leftOut``
    are gone with the carried patches.
    """

    operation: Literal["knowledge_diff"] = "knowledge_diff"
    state: Literal["compared", "refused"]
    memoryRoot: str | None = None
    beforeRevision: str | None = None
    afterRevision: str | None = None
    beforeTree: str | None = None
    afterTree: str | None = None
    counts: dict[str, Any] | None = None
    decisionRecords: list[dict[str, Any]] | None = None
    decisionRecordCount: int | None = None
    report: str | None = None
    refusalCode: str | None = None
    refusalDetail: str | None = None


class KnowledgeIntegrityCheckResponse(ToolResponse):
    """``knowledge_integrity_check``: the validator's report of one memory tree and a leaf's
    worklist.

    ``validation`` is the knowledge validator's report (MIK-R22) over the tree at ``memoryRoot``,
    against ``bases`` (memory commits) and the code checkout ``codeRoot``: ``ok``, ``refusalCount``,
    ``reportCount``, ``byRule`` (capped at 8 rules in the inline answer, refusing rules first, with
    ``pathCount``, sample ``paths``, ``ruleCount`` and optional ``byRuleTruncated``), and
    ``violations`` -- a plain list of compacted rows when ``<= 10`` or a bounded
    ``{count, items, truncated}`` object when ``> 10`` (the whole uncompacted result stays in the
    log's detail file). The counts always cover the whole report. ``ok`` is the
    validator's own answer for this tree and these inputs; it is not a statement about the
    code, and a report-only finding never makes it false.

    ``worklistState`` and ``worklist`` are present when the caller named a leaf: the leaf's latest
    persisted change-to-knowledge worklist (MIK-R08), or that none is persisted yet.

    ``routes`` carries one row per family of the validated tree (MIK-R73 rule 4): its authored
    routes, its route state, the mechanical suggestion of MIK-R04 rule 3 and ``differs`` -- the
    same rows ``agents-remember knowledge-routes`` prints.
    """

    operation: Literal["knowledge_integrity_check"] = "knowledge_integrity_check"
    state: Literal["reported", "refused"]
    memoryRoot: str | None = None
    codeRoot: str | None = None
    bases: list[str] = Field(default_factory=list)
    validation: dict[str, Any] | None = None
    routes: list[dict[str, Any]] | None = None
    refusalCode: str | None = None
    refusalDetail: str | None = None
    # The leaf's latest MIK-R08 worklist, when the caller named a leaf (``contractPath``).
    worklistState: Literal["present", "absent", "unreadable"] | None = None
    worklist: dict[str, Any] | None = None
    inheritedOpenHistory: list[str] | None = None


class KnowledgeWriteResponse(ToolResponse):
    """``knowledge_write``: one planned or committed knowledge write, and its report's location.

    ``state`` is the writer's own outcome: ``planned`` (the default, which writes nothing),
    ``written`` or ``refused``. ``counts`` counts what this run produced by kind, and
    ``problems``/``violations`` name what the caller must act on and ``notes`` what the write took
    but the caller should know (a revised rule that has no title), each cut to the
    answer's list bound with ``problemsTruncated``/``violationsTruncated``/``notesTruncated``
    saying so -- the whole report is the file at ``reportPath``, which is the one
    place the full listing lives.

    ``provisionalIds`` says the IDs in the report of a planning run are not the ones a committing
    run will mint, and ``plannedBeforeRefusal`` says how many outcomes a refused run had planned
    before it stopped: nothing was written in either case.

    ``reportPath`` is where the whole report was written and ``reportError`` is why it was not when
    it could not be (MIK-R108 rule 3). The two travel together because the answer must not lose the
    write's own outcome to a filesystem error about its report: a run that planned or wrote reports
    ``reportError`` as ``None`` beside the path, and a run whose report could not be written keeps
    the outcome and says that nothing about the report is claimed.
    """

    operation: Literal["knowledge_write"] = "knowledge_write"
    state: Literal["planned", "written", "refused"]
    owner: str | None = None
    memoryRoot: str | None = None
    codeTree: str | None = None
    authorization: str | None = None
    counts: dict[str, int] | None = None
    recordsSummary: list[dict[str, Any]] | None = None
    recordsSummaryTruncated: bool | None = None
    evidenceSummary: dict[str, Any] | None = None
    problems: list[dict[str, Any]] | None = None
    problemCount: int | None = None
    problemsTruncated: bool | None = None
    problemsByField: dict[str, dict[str, Any]] | None = None
    problemsByFieldTruncated: bool | None = None
    violations: list[dict[str, Any]] | None = None
    violationsTruncated: bool | None = None
    violationCount: int | None = None
    violationsByRule: dict[str, dict[str, Any]] | None = None
    violationsByRuleTruncated: bool | None = None
    # What the write took but the caller should know, such as a revised rule with no title.
    notes: list[str] | None = None
    notesTruncated: bool | None = None
    provisionalIds: bool | None = None
    plannedBeforeRefusal: int | None = None
    written: list[str] | None = None
    writtenCount: int | None = None
    writtenTruncated: bool | None = None
    removed: list[str] | None = None
    removedCount: int | None = None
    removedTruncated: bool | None = None
    reportPath: str | None = None
    # Why the report at `reportPath` could not be written, when it could not: `None` means the
    # report exists. Declared because the tool's own answer carries it on every report route.
    reportError: str | None = None
    refusalCode: str | None = None
    refusalDetail: str | None = None
