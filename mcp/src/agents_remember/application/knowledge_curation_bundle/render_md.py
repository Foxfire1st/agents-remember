"""Deterministic Markdown companion for one ``ar-curation-bundle/v1`` document.

The page answers the reader's next step without re-reading the JSON: the compared trees and the
staleness banner first, then the whole-population counts, then the obligations grouped the way a
curator takes them -- uncovered changes, delete-only/no-invariant changes, identical clusters,
moved anchors with a mechanical unique match, and finally the remaining linked items and
unexplained hunks. Every list is sorted by its stable subject, so two equal bundles render equal
bytes. The record catalogs close the page compactly: their full prose is in the JSON.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any


def render_curation_bundle_markdown(bundle: Mapping[str, Any]) -> str:
    """Render one bundle (without its digest) as deterministic Markdown."""

    lines: list[str] = ["# Knowledge curation bundle", ""]
    lines.extend(_header(bundle))
    lines.extend(_summary(bundle))
    linked = _records(bundle.get("linkedItems"))
    unexplained = _records(bundle.get("unexplainedHunks"))
    lines.extend(_grouped(unexplained, linked))
    lines.extend(_catalog_appendix(bundle))
    return "\n".join(lines).rstrip() + "\n"


def _header(bundle: Mapping[str, Any]) -> list[str]:
    meta = _mapping(bundle.get("gitMeta"))
    lines = [
        f"- state: **{bundle.get('state')}**",
        f"- owner: {_value(meta.get('owner'))}",
        f"- code: {_value(meta.get('codeRepository'))} "
        f"(B {_short(meta.get('baseCommit'))} -> C {_short(meta.get('candidateTree'))}, "
        f"state {_value(meta.get('codeState'))})",
        f"- memory: {_value(meta.get('memoryRepository'))} "
        f"(K_B {_short(meta.get('memoryBaseCommit'))} -> K_C {_short(meta.get('memoryCandidateTree'))})",
        f"- worklist digest: {_value(meta.get('worklistDigest'))}",
        f"- persisted worklist: {_value(meta.get('persistedWorklistStatus'))} "
        f"({_value(meta.get('persistedWorklistDigest'))})",
    ]
    if bundle.get("truncated"):
        lines.append(f"- truncated: **{bundle.get('truncationReason')}**")
    incomplete = _records(bundle.get("incomplete"))
    if incomplete:
        lines.append(
            "- incomplete: "
            + "; ".join(f"{one.get('input')}: {one.get('detail')}" for one in incomplete)
        )
    return [*lines, ""]


def _summary(bundle: Mapping[str, Any]) -> list[str]:
    summary = _mapping(bundle.get("summary"))
    lines = ["## Summary", "", "| count | value |", "| --- | ---: |"]
    for name in (
        "changedFiles",
        "totalHunks",
        "linkedHunks",
        "linkedItemCount",
        "unexplainedHunkCount",
        "unexplainedFileCount",
        "touchedInvariants",
        "staleInvariants",
        "reachedFamilies",
    ):
        lines.append(f"| {name} | {summary.get(name, 0)} |")
    return [*lines, ""]


def _grouped(
    unexplained: Sequence[Mapping[str, Any]], linked: Sequence[Mapping[str, Any]]
) -> list[str]:
    """The four unexplained obligations and the linked items, each in its own section."""

    uncovered: list[Mapping[str, Any]] = []
    no_invariant: list[Mapping[str, Any]] = []
    delete_only: list[Mapping[str, Any]] = []
    clustered: list[Mapping[str, Any]] = []
    remaining: list[Mapping[str, Any]] = []
    for one in unexplained:
        # An identical-change group is the stronger fact: the worklist only groups uncovered
        # paths, so testing coverage first would hide every group from its own section.
        if one.get("identicalGroupId"):
            clustered.append(one)
        elif one.get("coverageState") == "uncovered":
            uncovered.append(one)
        elif _admits_no_invariant(one):
            no_invariant.append(one)
        elif one.get("deleteOnly"):
            delete_only.append(one)
        else:
            remaining.append(one)
    moved = [one for one in linked if _has_unique_match(one)]
    settled = [one for one in linked if not _has_unique_match(one)]
    lines: list[str] = []
    lines.extend(_section("Uncovered changes (onboarding trace answers)", uncovered))
    lines.extend(_section("Covered changes admitting only no_invariant", no_invariant))
    lines.extend(_section("Delete-only changes", delete_only))
    lines.extend(_clusters(clustered))
    lines.extend(_moved_section(moved))
    lines.extend(_linked_section(settled))
    lines.extend(_section("Remaining unexplained hunks and non-text changes", remaining))
    return lines


def _has_unique_match(one: Mapping[str, Any]) -> bool:
    return any(anchor.get("uniqueMatch") for anchor in _records(one.get("anchors")))


def _admits_no_invariant(record: Mapping[str, Any]) -> bool:
    return list(record.get("admits") or ()) == ["no_invariant"]


def _clusters(records: Sequence[Mapping[str, Any]]) -> list[str]:
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for one in records:
        groups.setdefault(str(one.get("identicalGroupId")), []).append(one)
    if not groups:
        return []
    lines = ["## Identical-change clusters", ""]
    for group_id in sorted(groups):
        members = groups[group_id]
        paths = sorted(
            {str(path) for one in members for path in one.get("identicalGroupMembers") or ()}
        )
        lines.append(f"### `{group_id}`")
        lines.append(f"- paths: {', '.join(f'`{path}`' for path in paths) or '(none)'}")
        lines.append(f"- records: {len(members)}")
        lines.append("")
        for one in members:
            lines.extend(_unexplained_block(one))
    return lines


def _linked_section(linked: Sequence[Mapping[str, Any]]) -> list[str]:
    if not linked:
        return []
    lines = ["## Linked invariants", ""]
    for one in linked:
        lines.extend(_linked_item(one))
    return lines


def _moved_section(moved: Sequence[Mapping[str, Any]]) -> list[str]:
    """Linked items whose anchor moved to a unique match (FEA-R04's separate grouping)."""

    if not moved:
        return []
    lines = ["## Moved invariants (unique match)", ""]
    for one in moved:
        lines.extend(_linked_item(one))
    return lines


def _linked_item(one: Mapping[str, Any]) -> list[str]:
    lines = [
        f"### {one.get('invariantId')} — {one.get('worklistItemKind')} "
        f"({len(one.get('hunks') or ())} hunks)"
    ]
    lines.append(f"- worklistItemId: `{one.get('worklistItemId')}`")
    lines.append(
        f"- planning: {_value(one.get('planning'))}; satisfiedBy: {_value(one.get('satisfiedBy'))}"
    )
    anchors = _records(one.get("anchors"))
    for anchor in anchors:
        lines.append(
            f"- anchor `{anchor.get('entryId')}` {_value(anchor.get('entryKind'))} "
            f"{_value(anchor.get('path'))} ({_value(anchor.get('entryClass'))})"
        )
        if anchor.get("uniqueMatch"):
            lines.append(f"  - unique match: {_value(anchor['uniqueMatch'].get('path'))}")
        if anchor.get("renamedTo"):
            lines.append(f"  - renamed to: `{anchor.get('renamedTo')}`")
    lines.append("")
    for hunk in _records(one.get("hunks")):
        lines.extend(_hunk_block(hunk))
    return lines


def _section(title: str, records: Sequence[Mapping[str, Any]]) -> list[str]:
    if not records:
        return []
    lines = [f"## {title}", ""]
    for one in records:
        if one.get("worklistItemKind") == "unexplained_file":
            lines.extend(_file_block(one))
        else:
            lines.extend(_unexplained_block(one))
    return lines


def _unexplained_block(one: Mapping[str, Any]) -> list[str]:
    lines = [
        f"### `{one.get('subject')}`",
        f"- worklistItemId: `{one.get('worklistItemId')}`",
        f"- path: `{one.get('path')}`; status: {_value(one.get('status'))}; "
        f"coverage: {_value(one.get('coverageState'))}; admits: {', '.join(one.get('admits') or ()) or '(none)'}",
        f"- satisfiedBy: {_value(one.get('satisfiedBy'))}; deleteOnly: {bool(one.get('deleteOnly'))}",
        "",
    ]
    lines.extend(_hunk_block(one))
    return lines


def _file_block(one: Mapping[str, Any]) -> list[str]:
    return [
        f"### `{one.get('subject')}`",
        f"- worklistItemId: `{one.get('worklistItemId')}`",
        f"- path: `{one.get('path')}`; status: {_value(one.get('status'))}; "
        f"content: {_value(one.get('content'))}; coverage: {_value(one.get('coverageState'))}",
        f"- satisfiedBy: {_value(one.get('satisfiedBy'))}; base blob: {_value(one.get('baseBlob'))}; "
        f"candidate blob: {_value(one.get('candidateBlob'))}",
        "",
    ]


def _hunk_block(hunk: Mapping[str, Any]) -> list[str]:
    span = (
        f"base {_lines(hunk.get('baseSpan'))} -> candidate {_lines(hunk.get('candidateSpan'))}"
        if "baseSpan" in hunk
        else ""
    )
    lines = [f"- hunk `{hunk.get('hunkSubject') or hunk.get('subject')}` {span}".rstrip()]
    if hunk.get("diffTruncated"):
        lines.append("  - diff text clamped")
    text = str(hunk.get("diffText") or "")
    if not text:
        lines.extend(["", "```text", "(no diff text)", "```", ""])
        return lines
    lines.extend(["", "```diff"])
    lines.extend(text.rstrip("\n").split("\n"))
    lines.extend(["```", ""])
    return lines


def _catalog_appendix(bundle: Mapping[str, Any]) -> list[str]:
    invariants = _mapping(bundle.get("invariantCatalog"))
    families = _mapping(bundle.get("familyCatalog"))
    if not invariants and not families:
        return []
    lines = ["## Catalog appendix", "", "### Invariants", ""]
    for record_id, raw in sorted(invariants.items()):
        record = _mapping(raw)
        lines.append(f"- `{record_id}` r{record.get('revision')} — {_value(record.get('title'))}")
    lines.extend(["", "### Families", ""])
    for record_id, raw in sorted(families.items()):
        record = _mapping(raw)
        lines.append(
            f"- `{record_id}` r{record.get('revision')} — {_value(record.get('title'))}; "
            f"reached by: {', '.join(record.get('reachedBy') or ()) or '(none)'}"
        )
    return [*lines, ""]


def _mapping(value: Any) -> Mapping[str, Any]:
    """``value`` as a mapping, or an empty one: a bundle document is untrusted JSON."""

    return value if isinstance(value, Mapping) else {}


def _records(value: Any) -> list[Mapping[str, Any]]:
    return (
        [one for one in value or () if isinstance(one, Mapping)]
        if isinstance(value, Sequence)
        else []
    )


def _value(value: Any) -> str:
    return "(none)" if value is None or value == "" else str(value)


def _short(value: Any) -> str:
    text = _value(value)
    return text if text == "(none)" else f"`{text[:12]}`"


def _lines(value: Any) -> str:
    if isinstance(value, Sequence) and len(value) == 2:
        return f"{value[0]},{value[1]}"
    return "(none)"
