"""Bounding and compaction for the mounted ``record`` view's answer.

The record view's full shape is the reader's truth view: every history document, meaning
diff and entry document, which is what a large invariant, family or dependent overflows the
answer bound with. ``compact=true`` keeps the same records, links and currentness states
while projecting away that repeated raw material and bounding the lists whose totals the
answer already names (``*Count``/``*Truncated`` beside each).

Compaction lives here, in the tool's view package, and never in
``application/knowledge_reader/truth.py``: the reader's own ``record_view`` is shared with
the dashboard, which keeps the full truth shape (D167).
"""

from __future__ import annotations

from typing import Any, Final

from pydantic import ValidationError

from agents_remember.models.tools.tool_answer import TOOL_ANSWER_LIST_MAX
from agents_remember.models.verification.evidence import GuaranteeFormalEvidence

# The number of recent timeline events a compact record answer carries: enough to show what
# last happened, with the counts and the read-on pointer carrying the rest.
COMPACT_RECORD_EVENTS: Final = 5
# The number of distinct places a compact family answer lists, and the entries it shows for
# each. A large family's locations are its bulk (FAM-7ZPFMC: 35 locations, 54 entries).
COMPACT_LOCATIONS: Final = 8
COMPACT_LOCATION_ENTRIES: Final = 3
# The members, routes and links a compact answer shows before naming the rest by count.
COMPACT_MEMBERS: Final = 8
COMPACT_LINKS: Final = 8
COMPACT_MOVED_LINKS: Final = 8
COMPACT_STANDS_ON: Final = 12

# The event fields a compact answer keeps: identity, owner, disposition, path, change, the
# date, and whether the row is closed. Raw history documents, meaning diffs and the
# before/after entry documents are the repeated prose compaction removes.
_COMPACT_EVENT_FIELDS: Final = (
    "source",
    "commit",
    "date",
    "subject",
    "change",
    "path",
    "row",
    "entry",
    "entryKind",
    "invariant",
    "owner",
    "ownerKind",
    "attempt",
    "disposition",
    "closed",
)
# The entry fields a compact answer keeps: the identity, its place, and its whole anchor's
# locator and path -- never the 40-character blob or the content digest it was read at.
_COMPACT_ENTRY_FIELDS: Final = (
    "id",
    "kind",
    "invariant",
    "path",
    "sidecar",
    "role",
    "facet",
    "state",
    "reason",
)
# A compact family location's entries are its places, not its prose: the identity, the
# invariant, the path and the state, with the anchor's locator and path.
_COMPACT_LOCATION_ENTRY_FIELDS: Final = ("id", "kind", "invariant", "path", "state")
_COMPACT_ANCHOR_FIELDS: Final = ("locator", "path")
# A moved link keeps where it stands and how it moved: its place, its state and the commit
# that moved it -- never the prose naming the 40-character blob it was recorded against.
_MOVED_LINK_FIELDS: Final = (
    "position",
    "kind",
    "path",
    "id",
    "revision",
    "state",
    "movedBy",
)
# The keys that carry a 40-character blob or a content digest: never part of a compact answer.
_HASH_FIELDS: Final = (
    "blob",
    "content",
    "recordedBlob",
    "observedBlob",
    "fileBlob",
    "movingCommit",
    "movingCommitUnknown",
)


_COMPACT_FORMAL_KINDS: Final = frozenset({"invariant", "family", "assumption"})
_FULL_FORMAL_KINDS: Final = frozenset({"formal_claim", "proof_package"})


def bound_record_lists(
    answer: dict[str, Any],
    *,
    compact: bool = False,
    compact_formal_evidence: bool | None = None,
) -> None:
    """Cap the record view's link lists and timeline, each with its total beside it.

    ``compact`` then projects away the repeated raw material (history documents, meaning
    diffs, entry documents and blob hashes) and bounds the large lists--family locations,
    members, dependent moved links and standing links--whose counts the answer names.
    ``compact_formal_evidence`` projects ``formalEvidence`` on ``INV-*``/``FAM-*``/``ASM-*``
    to its bounded summary while keeping full run and declaration evidence on direct
    ``FCL-*`` and ``PPK-*`` reads.
    """

    limit = COMPACT_LINKS if compact else TOOL_ANSWER_LIST_MAX
    for key in ("outgoing", "incoming"):
        rows = answer.get(key)
        if not isinstance(rows, list):
            continue
        answer[f"{key}Count"] = len(rows)
        if len(rows) > limit:
            answer[key] = rows[:limit]
            answer[f"{key}Truncated"] = True
        if compact:
            answer[key] = [_without_hashes(row) for row in answer[key] if isinstance(row, dict)]
    timeline = answer.get("timeline")
    if isinstance(timeline, dict) and isinstance(timeline.get("events"), list):
        events = timeline["events"]
        answer["timelineCount"] = len(events)
        if len(events) > TOOL_ANSWER_LIST_MAX:
            answer["timeline"] = {**timeline, "events": events[:TOOL_ANSWER_LIST_MAX]}
            answer["timelineTruncated"] = True
    should_compact_formal = compact if compact_formal_evidence is None else compact_formal_evidence
    if should_compact_formal:
        _compact_formal_evidence(answer)
    if compact:
        compact_record_answer(answer)


def _record_kind(answer: dict[str, Any]) -> str | None:
    record = answer.get("record")
    if not isinstance(record, dict):
        return None
    kind = record.get("kind")
    return kind if isinstance(kind, str) else None


def _compact_formal_evidence(answer: dict[str, Any]) -> None:
    """Bound ``formalEvidence`` on guarantees/assumptions; preserve full details on FCL/PPK."""

    kind = _record_kind(answer)
    if kind not in _COMPACT_FORMAL_KINDS:
        return
    raw = answer.get("formalEvidence")
    if not isinstance(raw, dict):
        return
    try:
        answer["formalEvidence"] = GuaranteeFormalEvidence.model_validate(raw).to_compact_dict()
    except ValidationError:
        return


def compact_record_answer(answer: dict[str, Any]) -> None:
    """Project a record answer onto its identities, paths, locators and states.

    The full shape (``compact=false``) keeps every raw history document, meaning diff and
    entry document, which is what a large record overflows the answer bound with. The
    compact shape keeps the same records, links and counts: the timeline carries its most
    recent events with their identities, and every realization, proof, location and
    membership row keeps its ID, path, locator and state. ``timelineCount``,
    ``timelineTruncated``, the sources and the continuation are the reader's own.
    """

    invariant = answer.get("invariant")
    if isinstance(invariant, dict):
        for key in ("realizations", "proofs"):
            rows = invariant.get(key)
            if isinstance(rows, list):
                invariant[key] = [_compact_entry(row) for row in rows if isinstance(row, dict)]
        membership = invariant.get("membership")
        if isinstance(membership, list):
            invariant["membership"] = [
                {name: value for name, value in row.items() if name != "document"}
                for row in membership
                if isinstance(row, dict)
            ]
    record = answer.get("record")
    kind = _record_kind(answer)
    if (
        kind not in _FULL_FORMAL_KINDS
        and isinstance(record, dict)
        and isinstance(record.get("document"), dict)
    ):
        # The record's own document is an identity, but its standing links still carry the
        # 40-character blobs the compact shape removes; the fields themselves stay.
        record["document"] = _without_hashes(record["document"])
    _compact_formal_evidence(answer)
    _compact_family(answer.get("family"))
    _compact_dependent(answer)
    timeline = answer.get("timeline")
    if isinstance(timeline, dict) and isinstance(timeline.get("events"), list):
        _compact_timeline(answer, timeline)


def _bound_list(owner: dict[str, Any], key: str, limit: int) -> list[Any] | None:
    """Bound one list beside its total, or ``None`` when the answer carries no such list."""

    rows = owner.get(key)
    if not isinstance(rows, list):
        return None
    owner[f"{key}Count"] = len(rows)
    if len(rows) > limit:
        owner[key] = rows[:limit]
        owner[f"{key}Truncated"] = True
    return owner[key]


def _compact_family(family: Any) -> None:
    """Bound a family's members, routes and locations, compacting every entry it keeps."""

    if not isinstance(family, dict):
        return
    for key in ("members", "routes", "staleMembers"):
        _bound_list(family, key, COMPACT_MEMBERS)
    locations = _bound_list(family, "locations", COMPACT_LOCATIONS)
    if locations is not None:
        family["locations"] = [_compact_location(group) for group in locations]


def _compact_location(group: Any) -> Any:
    """One location bucket with its entries bounded and compacted to places and states."""

    if not isinstance(group, dict):
        return group
    entries = _bound_list(group, "entries", COMPACT_LOCATION_ENTRIES)
    if entries is not None:
        group["entries"] = [
            _compact_entry(row, fields=_COMPACT_LOCATION_ENTRY_FIELDS)
            for row in entries
            if isinstance(row, dict)
        ]
    return group


def _compact_dependent(answer: dict[str, Any]) -> None:
    """Bound a dependent's moved links and standing links; always keep its document path.

    ``dependent["document"]`` is the tracked document's path string (``marks.py``'s
    ``dependent_detail``), so it is an identity the compact shape keeps. The moved links and
    the facet's ``stands_on`` items are the bulk: each keeps its place and state, never the
    40-character recorded/observed blob or the moving-commit prose.
    """

    dependent = answer.get("dependent")
    if isinstance(dependent, dict):
        moved = _bound_list(dependent, "movedLinks", COMPACT_MOVED_LINKS)
        if moved is not None:
            dependent["movedLinks"] = [
                {name: row.get(name) for name in _MOVED_LINK_FIELDS if name in row}
                for row in moved
                if isinstance(row, dict)
            ]
        deferrals = dependent.get("deferrals")
        if isinstance(deferrals, list):
            dependent["deferrals"] = [
                _without_hashes(row) for row in deferrals if isinstance(row, dict)
            ]
    facet = answer.get("facet")
    if isinstance(facet, dict):
        _compact_stands_on(facet)


def _compact_stands_on(facet: dict[str, Any]) -> None:
    """Bound a record facet's standing links, keeping every place and dropping its hashes."""

    stands = facet.get("stands_on")
    if isinstance(stands, dict):
        items = _bound_list(stands, "items", COMPACT_STANDS_ON)
        if items is not None:
            stands["items"] = [_without_hashes(item) for item in items if isinstance(item, dict)]
    elif isinstance(stands, list):
        _bound_list(facet, "stands_on", COMPACT_STANDS_ON)
        facet["stands_on"] = [
            _without_hashes(item) for item in facet["stands_on"] if isinstance(item, dict)
        ]


def _without_hashes(value: Any) -> Any:
    """One link, movement or deferral row without its blob hashes and commit prose.

    The compact shape names the place and the state; the 40-character recorded/observed
    blob and the ``movingCommit``/``movingCommitUnknown`` prose are what the caller reads on
    the full shape. Nested anchors keep their locator and path.
    """

    if isinstance(value, list):
        return [_without_hashes(item) for item in value]
    if not isinstance(value, dict):
        return value
    compact: dict[str, Any] = {}
    for name, item in value.items():
        if name in _HASH_FIELDS:
            continue
        if name == "anchor" and isinstance(item, dict):
            compact["anchor"] = {
                name: _without_hashes(nested)
                for name, nested in item.items()
                if name not in _HASH_FIELDS
            }
            continue
        compact[name] = _without_hashes(item)
    return compact


def _compact_entries(rows: Any) -> Any:
    """The compact projection of one list of entry documents, unchanged when it is not a list."""

    if not isinstance(rows, list):
        return rows
    return [_compact_entry(row) for row in rows if isinstance(row, dict)]


def _compact_entry(
    entry: dict[str, Any], *, fields: tuple[str, ...] = _COMPACT_ENTRY_FIELDS
) -> dict[str, Any]:
    """One realization, proof or location entry without its raw document or blob hashes."""

    compact = {name: entry.get(name) for name in fields if name in entry}
    anchor = entry.get("anchor")
    if isinstance(anchor, dict):
        compact["anchor"] = {
            name: anchor.get(name) for name in _COMPACT_ANCHOR_FIELDS if name in anchor
        }
    return compact


def _compact_timeline(answer: dict[str, Any], timeline: dict[str, Any]) -> None:
    """Bound a record timeline to its most recent compact events, keeping its own counts."""

    events = timeline["events"]
    shown = [_compact_event(event) for event in events[:COMPACT_RECORD_EVENTS]]
    page = timeline.get("page")
    if isinstance(page, dict):
        timeline["page"] = {**page, "rowsOnPage": len(shown)}
    timeline["events"] = shown
    if len(events) > COMPACT_RECORD_EVENTS:
        answer["timelineTruncated"] = True


def _compact_event(event: dict[str, Any]) -> dict[str, Any]:
    """One timeline event without its history document, meaning diff or entry documents."""

    compact = {name: event.get(name) for name in _COMPACT_EVENT_FIELDS if name in event}
    if "path" not in compact:
        # An entry event names its place only inside the before/after documents; the
        # side that exists is the entry's own path, never the raw document.
        side = event.get("after") or event.get("before")
        if isinstance(side, dict) and side.get("path") is not None:
            compact["path"] = side["path"]
    return compact


__all__ = [
    "COMPACT_RECORD_EVENTS",
    "bound_record_lists",
    "compact_record_answer",
]
