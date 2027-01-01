"""Separate ``obligations`` projection for ``ar-curation-bundle/v1`` (zero SQLite, read-only).

Keeps ``linkedItems`` and ``unexplainedHunks`` 1:1 with the five core worklist kinds while
surfacing all remaining curation obligations computed strictly from the in-memory sides:

1. All non-core worklist item kinds (``changed_document``, ``onboarding_trace``,
   ``touched_record``, ``family_route_condition``, ``reconsideration_candidate``,
   ``planned_untouched``, ``weakness_anchor``, ``link_target``, ``unassigned_invariant``,
   ``consolidation_target``, and any future registered kind) with exact ``recordPath`` and cues.
2. Stale sidecar reference anchors (``R198.1``) via :func:`reference_anchors.observations_of` over
   already-parsed candidate sidecars and the captured scratch code tree (repairable vs judgment).
3. Due, orphaned, or mis-confirmed dependent deferrals (``DFR-*``) via
   :func:`deferrals.deferral_gate_findings`.
4. ``B..C``-touched stale ``DPD-*`` dependents via :func:`marks.dependent_movement` with
   ``include_moving_commit=False`` (zero SQLite, zero Git history walks), separated from unrelated
   pre-existing stale dependents (count-only note).
"""

from __future__ import annotations

import subprocess
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from agents_remember.application.knowledge_currentness.observe import (
    CodeTree as ObserveCodeTree,
)
from agents_remember.application.knowledge_currentness.observe import (
    OpenedCodeTree,
)
from agents_remember.application.knowledge_gate.deferrals import (
    CONFIRMED_DEFERRED_WITHOUT_EDIT,
    deferral_gate_findings,
)
from agents_remember.application.knowledge_gate.gate import (
    RUN_INCOMPLETE,
    GateFinding,
    GateTrees,
)
from agents_remember.application.knowledge_gate.predicates import GateContext
from agents_remember.application.knowledge_reader.marks import (
    FILE_GONE_REASON,
    MISSING_RECORD_PREFIX,
    DependentRead,
    dependent_movement,
)
from agents_remember.application.knowledge_worklist.code import CodeReadError, CodeTrees
from agents_remember.application.knowledge_worklist.knowledge import KnowledgeSide
from agents_remember.application.knowledge_worklist.registry import ITEM_KINDS
from agents_remember.models.knowledge_files.records import (
    DependentDeferral,
    DependentLink,
    DependentRecord,
    KnowledgeRecord,
)

from .diff_reader import CurationBundleUnreadable
from .obligations_references import (
    MAX_JUDGMENT_ANCHORS_PER_SIDECAR,
    MAX_JUDGMENT_ANCHORS_TOTAL,
    _aggregate_reference_anchors,
    collect_reference_anchors,
    empty_reference_anchors,
)

__all__ = [
    "CORE_PROJECTED_KINDS",
    "MAX_JUDGMENT_ANCHORS_PER_SIDECAR",
    "MAX_JUDGMENT_ANCHORS_TOTAL",
    "ObligationContext",
    "_aggregate_reference_anchors",
    "build_obligations",
    "degraded_obligations",
    "empty_obligations",
    "obligation_mcp_summary",
    "obligation_summary_counts",
]

CORE_PROJECTED_KINDS: Final = frozenset(
    {
        "touched_invariant",
        "stale_invariant",
        "unexplained_hunk",
        "unexplained_file",
        "reached_family",
    }
)

_WORKLIST_ACTION_CUES: Final[Mapping[str, str]] = {
    "changed_document": (
        "Review the changed dependent document and confirm (confirmed + stands_on), "
        "defer (defer / redefer / lift), resolve (resolveDeferrals), or retire "
        "(remove: true, fields: {} + retired/retire row when documentDeleted is true) "
        "via knowledge_write."
    ),
    "onboarding_trace": (
        "Update or verify the onboarding card and author an onboarding:<path> trace row via "
        "knowledge_write."
    ),
    "touched_record": (
        "Inspect the record edited on this leaf and record an explicit history row explaining "
        "why it changed."
    ),
    "family_route_condition": (
        "Update the family's routes or retire the family in K_C and record a family history row "
        "(rerouted, assigned, changed, or retired; no_impact does not answer a route condition)."
    ),
    "reconsideration_candidate": (
        "Evaluate the fired reconsider_on trigger on the decision; re-point, confirm, or raise "
        "a question via knowledge_write."
    ),
    "planned_untouched": (
        "Verify why this declared expected-effect subject stayed untouched and record a "
        "planned-effect judgment row."
    ),
    "weakness_anchor": (
        "Advisory: check whether the code change resolved, worsened, or moved this weakness's "
        "anchor."
    ),
    "link_target": (
        "Remove or restate the broken record/route link target in K_C via knowledge_write "
        "(no history row answers a removed link target)."
    ),
    "unassigned_invariant": (
        "Assign this invariant to a family, or record a membership:<INV-ID> history row with "
        "disposition no_family via knowledge_write."
    ),
    "consolidation_target": (
        "Record a rule or family history row at the current revision: stands, unresolved, or the "
        "change disposition (changed, retired, rerouted, assigned) via knowledge_write."
    ),
}
_DEFAULT_ACTION_CUE: Final = (
    "Inspect this worklist obligation and answer it through knowledge_write."
)


@dataclass(frozen=True)
class ObligationContext:
    """Read-only context needed to evaluate deferrals alongside the in-memory sides."""

    owner: str | None
    coordination_root: Path | None
    repo_name: str | None
    base_code_commit: str
    memory_repository: Path
    memory_tree: str


def empty_obligations() -> dict[str, Any]:
    """Empty deterministic ``obligations`` payload (used for incomplete bundles)."""

    return {
        "worklistItems": [],
        "worklistCountsByKind": {},
        "referenceAnchors": empty_reference_anchors(),
        "deferrals": {
            "blockingCount": 0,
            "warningCount": 0,
            "blocking": [],
            "warnings": [],
        },
        "touchedStaleDependents": [],
        "unrelatedStaleDependentCount": 0,
        "unverifiableDependentCount": 0,
    }


def degraded_obligations(reason: str) -> dict[str, Any]:
    """Degraded ``obligations`` payload preserving core ``linkedItems``/``unexplainedHunks``."""

    return {
        **empty_obligations(),
        "incomplete": True,
        "incompleteReason": reason,
    }


def build_obligations(
    worklist: Mapping[str, Any],
    base: KnowledgeSide,
    candidate: KnowledgeSide,
    code: CodeTrees,
    context: ObligationContext | None,
) -> dict[str, Any]:
    """Compute the complete read-only ``obligations`` projection without touching SQLite."""

    worklist_items, counts_by_kind = _non_core_worklist_items(worklist, base, candidate)
    reference_anchors = collect_reference_anchors(candidate, code)
    opened_code = _opened_candidate_code(code)
    deferrals = _deferrals(candidate, code, context, opened_code)
    touched_dependents, unrelated_stale, unverifiable = _dependents(
        worklist, base, candidate, opened_code
    )
    return {
        "worklistItems": worklist_items,
        "worklistCountsByKind": counts_by_kind,
        "referenceAnchors": reference_anchors,
        "deferrals": deferrals,
        "touchedStaleDependents": touched_dependents,
        "unrelatedStaleDependentCount": unrelated_stale,
        "unverifiableDependentCount": unverifiable,
    }


def obligation_summary_counts(obligations: Mapping[str, Any]) -> dict[str, int]:
    """Additive whole-population integer counters merged into bundle ``summary``."""

    items = obligations.get("worklistItems") or ()
    ref = _mapping(obligations.get("referenceAnchors"))
    deferrals = _mapping(obligations.get("deferrals"))
    touched = obligations.get("touchedStaleDependents") or ()
    return {
        "otherWorklistItems": len(items),
        "advisoryWorklistItems": sum(1 for one in items if one.get("advisory")),
        "staleReferenceAnchors": int(ref.get("staleCount", 0)),
        "repairableReferenceAnchors": int(ref.get("repairableCount", 0)),
        "judgmentReferenceAnchors": int(ref.get("judgmentCount", 0)),
        "blockingDeferrals": int(deferrals.get("blockingCount", 0)),
        "warningDeferrals": int(deferrals.get("warningCount", 0)),
        "touchedStaleDependents": len(touched),
        "unrelatedStaleDependents": int(obligations.get("unrelatedStaleDependentCount", 0)),
    }


def obligation_mcp_summary(obligations: Mapping[str, Any] | None) -> dict[str, Any]:
    """Compact inline MCP summary kept well within the ``knowledge_read`` token bound."""

    if not isinstance(obligations, Mapping):
        obligations = empty_obligations()
    ref = _mapping(obligations.get("referenceAnchors"))
    deferrals = _mapping(obligations.get("deferrals"))
    touched = obligations.get("touchedStaleDependents") or ()
    summary: dict[str, Any] = {
        "worklistByKind": dict(_mapping(obligations.get("worklistCountsByKind"))),
        "referenceAnchors": {
            "stale": int(ref.get("staleCount", 0)),
            "repairable": int(ref.get("repairableCount", 0)),
            "judgment": int(ref.get("judgmentCount", 0)),
            "repairableDocumentCount": len(ref.get("repairableDocuments") or ()),
            "judgmentDocumentCount": len(ref.get("judgmentDocuments") or ()),
            "cardlessSidecarCount": len(ref.get("cardlessSidecars") or ()),
        },
        "deferrals": {
            "blocking": int(deferrals.get("blockingCount", 0)),
            "warning": int(deferrals.get("warningCount", 0)),
        },
        "dependents": {
            "touchedStale": len(touched),
            "unrelatedStale": int(obligations.get("unrelatedStaleDependentCount", 0)),
            "unverifiable": int(obligations.get("unverifiableDependentCount", 0)),
        },
    }
    if obligations.get("incomplete"):
        summary["incomplete"] = True
        if obligations.get("incompleteReason"):
            summary["incompleteReason"] = str(obligations["incompleteReason"])
    return summary


# --------------------------------------------------------------------------------------------------
# 1. Non-core worklist items
# --------------------------------------------------------------------------------------------------


def _non_core_worklist_items(
    worklist: Mapping[str, Any], base: KnowledgeSide, candidate: KnowledgeSide
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    projected: list[dict[str, Any]] = []
    counts: Counter[str] = Counter()
    for raw in worklist.get("items") or ():
        if not isinstance(raw, Mapping):
            continue
        kind = str(raw.get("kind") or "")
        if not kind or kind in CORE_PROJECTED_KINDS:
            continue
        counts[kind] += 1
        projected.append(_project_worklist_item(raw, kind, base, candidate))
    return projected, {kind: counts[kind] for kind in sorted(counts)}


def _project_worklist_item(
    raw: Mapping[str, Any],
    kind: str,
    base: KnowledgeSide,
    candidate: KnowledgeSide,
) -> dict[str, Any]:
    facts = _mapping(raw.get("facts"))
    subject = str(raw.get("subject") or "")
    record_path, record = _record_for_item(kind, subject, facts, base, candidate)
    kind_spec = ITEM_KINDS.get(kind)
    default_advisory = kind_spec.advisory if kind_spec is not None else False
    item: dict[str, Any] = {
        "worklistItemId": raw.get("id"),
        "kind": kind,
        "subject": subject,
        "advisory": bool(raw.get("advisory", default_advisory)),
        "planning": raw.get("planning"),
        "satisfiedBy": raw.get("satisfiedBy"),
        "recordPath": record_path,
        "action": _WORKLIST_ACTION_CUES.get(kind, _DEFAULT_ACTION_CUE),
        "facts": dict(facts),
    }
    if kind == "changed_document" and isinstance(record, DependentRecord):
        item["standsOnTargets"] = _stands_on_targets(record)
    return item


def _record_for_item(
    kind: str,
    subject: str,
    facts: Mapping[str, Any],
    base: KnowledgeSide,
    candidate: KnowledgeSide,
) -> tuple[str | None, KnowledgeRecord | None]:
    record_id = _record_id_for_item(kind, subject, facts)
    if not record_id:
        return None, None
    for side in (candidate, base):
        indexed = side.parsed.records.get(record_id)
        if indexed is not None:
            return indexed.path, indexed.record
    return None, None


_FACT_RECORD_KEYS: Final[Mapping[str, str]] = {
    "family_route_condition": "family",
    "reconsideration_candidate": "decision",
    "link_target": "record",
}
_SUBJECT_RECORD_KINDS: Final = frozenset(
    {"changed_document", "touched_record", "weakness_anchor", "consolidation_target"}
)


def _record_id_for_item(kind: str, subject: str, facts: Mapping[str, Any]) -> str | None:
    if kind in _SUBJECT_RECORD_KINDS:
        return subject or None
    fact_key = _FACT_RECORD_KEYS.get(kind)
    if fact_key is not None:
        return str(facts.get(fact_key) or "") or None
    if kind == "unassigned_invariant":
        return subject.removeprefix("membership:") or None
    if kind == "planned_untouched":
        target = str(_mapping(facts.get("declared")).get("subject") or "")
        for prefix in ("invariant:", "family:"):
            if target.startswith(prefix):
                return target.removeprefix(prefix) or None
    return None


# --------------------------------------------------------------------------------------------------
# 2. Dependent deferrals (DFR-*)
# --------------------------------------------------------------------------------------------------


def _opened_candidate_code(code: CodeTrees) -> OpenedCodeTree:
    try:
        files = code.candidate()
    except (CodeReadError, OSError, subprocess.SubprocessError) as error:
        raise CurationBundleUnreadable("C", str(error)) from error
    return OpenedCodeTree(
        tree=ObserveCodeTree(code.repository, code.candidate_tree, code.objects.object_inputs),
        trees=code,
        files=files,
        problem=None,
    )


def _deferrals(
    candidate: KnowledgeSide,
    code: CodeTrees,
    context: ObligationContext | None,
    opened_code: OpenedCodeTree,
) -> dict[str, Any]:
    owner = None if context is None else context.owner
    trees = GateTrees(
        code_repository=code.repository,
        code_tree=code.candidate_tree,
        memory_repository=Path(".") if context is None else context.memory_repository,
        memory_tree=candidate.key if context is None else context.memory_tree,
        validation_bases=(),
        base_code_commit="" if context is None else context.base_code_commit,
        coordination_root=None if context is None else context.coordination_root,
        repo_name=None if context is None else context.repo_name,
    )
    gate_context = GateContext(
        owner=owner,
        history=candidate.history(owner) if owner else None,
        candidate=candidate,
        code=opened_code,
    )
    refusing, reports = deferral_gate_findings(trees, owner, context=gate_context)
    for finding in refusing:
        if finding.code == RUN_INCOMPLETE:
            raise CurationBundleUnreadable(finding.path, finding.message)
    by_path = {
        indexed.path: indexed.record
        for indexed in candidate.parsed.records.values()
        if isinstance(indexed.record, DependentRecord)
    }
    blocking = [_deferral_entry(finding, by_path.get(finding.path)) for finding in refusing]
    warnings = [_deferral_entry(finding, by_path.get(finding.path)) for finding in reports]
    return {
        "blockingCount": len(blocking),
        "warningCount": len(warnings),
        "blocking": blocking,
        "warnings": warnings,
    }


def _deferral_entry(finding: GateFinding, record: DependentRecord | None) -> dict[str, Any]:
    matched = _matching_deferrals(finding, record)
    first = matched[0] if len(matched) == 1 else None
    return {
        "code": finding.code,
        "recordId": None if record is None else record.id,
        "recordPath": finding.path,
        "document": None if record is None else record.document,
        "deferralId": None if first is None else first.id,
        "deferralIds": [one.id for one in matched],
        "owner": None if first is None else first.owner,
        "condition": (
            None if first is None else {"task": first.condition.task, "file": first.condition.file}
        ),
        "passage": None if first is None else first.passage,
        "reason": None if first is None else first.reason,
        "message": finding.message,
    }


def _matching_deferrals(
    finding: GateFinding, record: DependentRecord | None
) -> list[DependentDeferral]:
    if record is None or not record.deferrals:
        return []
    if finding.code == CONFIRMED_DEFERRED_WITHOUT_EDIT:
        return list(record.deferrals)
    exact = [one for one in record.deferrals if f"deferral {one.id} " in finding.message]
    return exact or [one for one in record.deferrals if one.id in finding.message]


# --------------------------------------------------------------------------------------------------
# 4. Touched stale dependents (zero SQLite, include_moving_commit=False)
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _WorklistChangeSets:
    """Changed code paths, knowledge record IDs, and changed-document subjects of one leaf."""

    changed_paths: frozenset[str]
    changed_record_ids: frozenset[str]
    changed_doc_subjects: frozenset[str]
    deleted_doc_subjects: frozenset[str] = frozenset()


def _worklist_change_sets(
    worklist: Mapping[str, Any], base: KnowledgeSide, candidate: KnowledgeSide
) -> _WorklistChangeSets:
    changed_paths = frozenset(
        str(change["path"])
        for change in worklist.get("changes") or ()
        if isinstance(change, Mapping) and change.get("path")
    )
    changed_record_ids = frozenset(
        record_id
        for record_id in (set(base.parsed.records) | set(candidate.parsed.records))
        if base.revision(record_id) != candidate.revision(record_id)
    )
    changed_doc_items = [
        item
        for item in worklist.get("items") or ()
        if isinstance(item, Mapping)
        and item.get("kind") == "changed_document"
        and item.get("subject")
    ]
    changed_doc_subjects = frozenset(str(item["subject"]) for item in changed_doc_items)
    deleted_doc_subjects = frozenset(
        str(item["subject"])
        for item in changed_doc_items
        if _mapping(item.get("facts")).get("documentDeleted") is True
    )
    return _WorklistChangeSets(
        changed_paths, changed_record_ids, changed_doc_subjects, deleted_doc_subjects
    )


def _stands_on_target(link: DependentLink) -> dict[str, Any]:
    if link.kind == "file":
        target: dict[str, Any] = {"kind": "file", "path": link.path}
    elif link.kind == "anchor":
        target = {
            "kind": "anchor",
            "anchor": {
                "path": link.anchor.path,
                "locator": link.anchor.locator.to_document(),
            },
        }
    else:
        target = {"kind": "record", "id": link.id}
    if link.heading is not None:
        target["heading"] = link.heading
    return target


def _stands_on_targets(record: DependentRecord) -> list[dict[str, Any]]:
    """Compact target identities for ``stands_on_patch`` without blobs, content, or revisions."""

    return [_stands_on_target(link) for link in record.stands_on]


def _partition_moved_links(
    record: DependentRecord,
    moved_links: Sequence[Mapping[str, Any]],
    changes: _WorklistChangeSets,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    touched: list[dict[str, Any]] = []
    unresolvable: list[dict[str, Any]] = []
    other_count = 0
    for moved in moved_links:
        is_touched = _is_touched_moved_link(
            moved, record, changes.changed_paths, changes.changed_record_ids
        )
        is_unresolvable = _is_unresolvable_moved_link(moved, record)
        if is_touched:
            touched.append(_compact_moved_link(moved, record))
        if is_unresolvable:
            unresolvable.append(_compact_unresolvable_link(moved, record))
        if not is_touched and not is_unresolvable:
            other_count += 1
    return touched, unresolvable, other_count


def _touched_dependent_entry(
    record: DependentRecord,
    record_path: str,
    moved_links: list[dict[str, Any]],
    changes: _WorklistChangeSets,
) -> dict[str, Any] | None:
    touched_links, unresolvable_links, other_moved_count = _partition_moved_links(
        record, moved_links, changes
    )
    doc_touched = record.document in changes.changed_paths
    if not touched_links and not doc_touched:
        return None
    touched_by = [
        label
        for label, active in (("stands_on", bool(touched_links)), ("document", doc_touched))
        if active
    ]
    deferral_ids = [one.id for one in record.deferrals or ()]
    entry: dict[str, Any] = {
        "recordId": record.id,
        "recordPath": record_path,
        "document": record.document,
        "revision": record.revision,
        "state": "deferred" if deferral_ids else "stale",
        "stalenessState": "stale",
        "deferred": bool(deferral_ids),
        "deferralIds": deferral_ids,
        "touchedBy": touched_by,
        "inChangedDocumentWorklist": record.id in changes.changed_doc_subjects,
        "touchedMovedLinks": touched_links,
        "unresolvableLinks": unresolvable_links,
        "otherMovedLinkCount": other_moved_count,
        "standsOnTargets": _stands_on_targets(record),
    }
    if record.id in changes.deleted_doc_subjects:
        entry["documentDeleted"] = True
    return entry


def _dependents(
    worklist: Mapping[str, Any],
    base: KnowledgeSide,
    candidate: KnowledgeSide,
    opened_code: OpenedCodeTree,
) -> tuple[list[dict[str, Any]], int, int]:
    changes = _worklist_change_sets(worklist, base, candidate)
    dependents = sorted(
        (
            (indexed.record, indexed.path)
            for indexed in candidate.parsed.records.values()
            if isinstance(indexed.record, DependentRecord)
        ),
        key=lambda pair: (pair[0].document, pair[0].id),
    )
    read = DependentRead(include_moving_commit=False, cache={})
    touched: list[dict[str, Any]] = []
    unrelated_stale = 0
    unverifiable = 0
    for record, record_path in dependents:
        state, moved_links = dependent_movement(
            record,
            revision_of=candidate.revision,
            code=opened_code,
            tree=opened_code.tree,
            read=read,
        )
        if state == "unverifiable":
            unverifiable += 1
        elif state == "stale":
            entry = _touched_dependent_entry(record, record_path, moved_links, changes)
            if entry is None:
                unrelated_stale += 1
            else:
                touched.append(entry)
    return touched, unrelated_stale, unverifiable


def _valid_moved_position(moved: Mapping[str, Any], record: DependentRecord) -> int | None:
    position = moved.get("position")
    if (
        isinstance(position, int)
        and not isinstance(position, bool)
        and 1 <= position <= len(record.stands_on)
    ):
        return position
    return None


def _is_unresolvable_moved_link(moved: Mapping[str, Any], record: DependentRecord) -> bool:
    if _valid_moved_position(moved, record) is None:
        return False
    if moved.get("state") == "unverifiable":
        return True
    kind = moved.get("kind")
    if kind == "anchor":
        return moved.get("observedContent") is None
    if kind == "file":
        return moved.get("reason") == FILE_GONE_REASON
    if kind == "record":
        return str(moved.get("reason") or "").startswith(MISSING_RECORD_PREFIX)
    return False


def _compact_unresolvable_link(moved: Mapping[str, Any], record: DependentRecord) -> dict[str, Any]:
    position = int(moved["position"])
    link = record.stands_on[position - 1]
    entry: dict[str, Any] = {
        "position": position,
        "kind": link.kind,
        "state": moved.get("state"),
    }
    if link.kind == "file":
        entry["path"] = link.path
    elif link.kind == "anchor":
        entry["path"] = link.anchor.path
        entry["locator"] = link.anchor.locator.to_document()
    else:
        entry["id"] = link.id
    entry["heading"] = link.heading
    if moved.get("reason") is not None:
        entry["reason"] = moved["reason"]
    return entry


def _is_touched_moved_link(
    moved: Mapping[str, Any],
    record: DependentRecord,
    changed_paths: frozenset[str],
    changed_record_ids: frozenset[str],
) -> bool:
    if moved.get("state") != "stale":
        return False
    position = _valid_moved_position(moved, record)
    if position is None:
        return False
    link = record.stands_on[position - 1]
    if link.kind == "file":
        return link.path in changed_paths
    if link.kind == "anchor":
        return link.anchor.path in changed_paths
    if link.kind == "record":
        return link.id in changed_record_ids
    return False


def _compact_moved_link(moved: Mapping[str, Any], record: DependentRecord) -> dict[str, Any]:
    position = int(moved["position"])
    link = record.stands_on[position - 1]
    entry: dict[str, Any] = {
        "position": position,
        "kind": link.kind,
        "state": moved.get("state"),
    }
    if link.kind == "file":
        entry["path"] = link.path
        entry["heading"] = link.heading
        if "recordedBlob" in moved:
            entry["recordedBlob"] = moved["recordedBlob"]
        if "observedBlob" in moved:
            entry["observedBlob"] = moved["observedBlob"]
    elif link.kind == "anchor":
        entry["path"] = link.anchor.path
        entry["heading"] = link.heading
    elif link.kind == "record":
        entry["id"] = link.id
        entry["recordedRevision"] = link.revision
        if "revision" in moved:
            entry["revision"] = moved["revision"]
    if "reason" in moved:
        entry["reason"] = moved["reason"]
    return entry


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}
