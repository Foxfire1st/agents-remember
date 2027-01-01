"""Deterministic compact Markdown companion for one ``ar-curation-bundle/v1`` document.

The page is a deterministic, self-contained, lossy reading aid over the lossless sibling JSON:
it prints compared trees, staleness banner, whole-population summary counts, grouped worklist items
(uncovered per-file table, ``no_invariant``/delete-only checklists, identical-change clusters with
one representative diff, pure unique-match moved invariants without diff fences, linked invariants
with compact inline prose, exact record paths, lifecycle status and whole-file-anchor badges,
collapsed passive anchors, and unified render-order ``[Hk]`` diff deduplication, plus remaining
unexplained hunks), detailed non-core obligations, and a catalog appendix preserving family
guarantees. Lossless ``worklistItemId``, ``hunkSubject``, and full prose stay in the sibling JSON
while Markdown retains exact writer keys (``worklistItemId`` on linked/moved/non-invariant/covered
file items and ``rowSubject`` on covered unexplained items) without raw 64-hex hash walls.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

from .diff_markdown import (
    DEFAULT_MAX_MD_HUNK_BYTES,
    DEFAULT_MAX_MD_WHOLE_FILE_HUNK_BYTES,
    MIN_ADAPTIVE_MD_HUNK_BYTES,
    TARGET_SINGLE_READ_MD_BYTES,
    PrintedHunkRegistry,
    format_lines,
    format_span,
    formatted_read_bytes,
    hunk_subject_of,
    render_hunk_or_backref,
    render_linked_hunks,
    select_adaptive_markdown,
    span_pair,
)
from .render_obligations_md import render_obligations_markdown

__all__ = [
    "DEFAULT_MAX_MD_HUNK_BYTES",
    "DEFAULT_MAX_MD_PROSE_FIELD_BYTES",
    "DEFAULT_MAX_MD_STATEMENT_BYTES",
    "DEFAULT_MAX_MD_WHOLE_FILE_HUNK_BYTES",
    "MIN_ADAPTIVE_MD_HUNK_BYTES",
    "TARGET_SINGLE_READ_MD_BYTES",
    "formatted_read_bytes",
    "render_curation_bundle_markdown",
]

DEFAULT_MAX_MD_PROSE_FIELD_BYTES: Final = 600
DEFAULT_MAX_MD_STATEMENT_BYTES: Final = 800
_WHOLE_FILE_STATEMENT_MAX_BYTES: Final = 400
_WHOLE_FILE_STATEMENT_PREVIEW_BYTES: Final = 220
_FAMILY_GUARANTEE_MAX_BYTES: Final = 400
_FAMILY_GUARANTEE_PREVIEW_BYTES: Final = 240
_STATEMENT_PREVIEW_BYTES: Final = 360
_MAX_INLINE_SPANS: Final = 3
_MOVED_DISQUALIFIERS: Final = frozenset({"touched", "stale_at_base"})
_PASSIVE_ANCHOR_CLASSES: Final = frozenset({"carried", "untouched"})


def _oversized_summary_notice(formatted_bytes: int, target_bytes: int, floor_bytes: int) -> str:
    reads = max(2, math.ceil(formatted_bytes / target_bytes))
    return (
        f"- **Single-read budget:** ~{reads} reads "
        f"({formatted_bytes / 1000:.1f} KB formatted > {target_bytes / 1000:.1f} KB target; "
        f"diff previews clamped to at most {floor_bytes} B floor for readability — paginate or "
        "inspect `curation-bundle.json`)"
    )


def render_curation_bundle_markdown(
    bundle: Mapping[str, Any],
    *,
    max_hunk_bytes: int | None = None,
    target_bytes: int | None = None,
    min_hunk_bytes: int = MIN_ADAPTIVE_MD_HUNK_BYTES,
) -> str:
    """Render one bundle (without its digest) as deterministic compact Markdown."""

    prefix_head = ["# Knowledge curation bundle", "", *_header(bundle), *_summary(bundle)[:-1]]
    prefix = [*prefix_head, ""]
    suffix = [
        *render_obligations_markdown(bundle),
        *_formal_impact_section(bundle),
        *_catalog_appendix(bundle),
    ]
    unexplained = _records(bundle.get("unexplainedHunks"))
    linked = _records(bundle.get("linkedItems"))
    invariant_catalog = _mapping(bundle.get("invariantCatalog"))

    def _render_at(normal_hunk_bytes: int) -> str:
        lines = [
            *prefix,
            *_grouped(
                unexplained,
                linked,
                invariant_catalog,
                normal_hunk_bytes=normal_hunk_bytes,
            ),
            *suffix,
        ]
        return "\n".join(lines).rstrip() + "\n"

    ceiling = DEFAULT_MAX_MD_HUNK_BYTES if max_hunk_bytes is None else max_hunk_bytes
    if max_hunk_bytes is not None and target_bytes is None:
        return _render_at(ceiling)
    effective_target = TARGET_SINGLE_READ_MD_BYTES if target_bytes is None else target_bytes
    effective_floor = min(min_hunk_bytes, ceiling)
    md = select_adaptive_markdown(
        _render_at,
        ceiling=ceiling,
        floor=effective_floor,
        target_bytes=effective_target,
    )
    formatted = formatted_read_bytes(md)
    if effective_target > 0 and formatted > effective_target:
        insert_at = len("\n".join(prefix_head))
        notice = _oversized_summary_notice(formatted, effective_target, effective_floor)
        return md[:insert_at] + "\n\n" + notice + md[insert_at:]
    return md


def _header(bundle: Mapping[str, Any]) -> list[str]:
    meta = _mapping(bundle.get("gitMeta"))
    persisted_status = _value(meta.get("persistedWorklistStatus"))
    persisted_line = (
        "- persisted worklist: matches"
        if persisted_status == "matches"
        else f"- persisted worklist: {persisted_status} ({_value(meta.get('persistedWorklistDigest'))})"
    )
    lines = [
        f"- state: **{bundle.get('state')}**",
        f"- owner: {_value(meta.get('owner'))}",
        f"- code: {_value(meta.get('codeRepository'))} "
        f"(B {_short(meta.get('baseCommit'))} -> C {_short(meta.get('candidateTree'))}, "
        f"state {_value(meta.get('codeState'))})",
        f"- memory: {_value(meta.get('memoryRepository'))} "
        f"(K_B {_short(meta.get('memoryBaseCommit'))} -> K_C {_short(meta.get('memoryCandidateTree'))})",
        f"- worklist digest: {_value(meta.get('worklistDigest'))}",
        persisted_line,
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
    names = (
        "changedFiles",
        "totalHunks",
        "linkedHunks",
        "linkedItemCount",
        "unexplainedHunkCount",
        "unexplainedFileCount",
        "touchedInvariants",
        "staleInvariants",
        "reachedFamilies",
        "otherWorklistItems",
        "staleReferenceAnchors",
        "blockingDeferrals",
        "touchedStaleDependents",
    )
    return [
        "## Summary",
        "",
        "| count | value |",
        "| --- | ---: |",
        *(f"| {name} | {summary.get(name, 0)} |" for name in names),
        "",
    ]


def _unexplained_bucket(one: Mapping[str, Any]) -> str:
    # An identical-change group is the stronger fact: the worklist only groups uncovered
    # paths, so testing coverage first would hide every group from its own section.
    if one.get("identicalGroupId"):
        return "clustered"
    if one.get("coverageState") == "uncovered":
        return "uncovered"
    if list(one.get("admits") or ()) == ["no_invariant"]:
        return "no_invariant"
    if one.get("deleteOnly"):
        return "delete_only"
    return "remaining"


def _grouped(
    unexplained: Sequence[Mapping[str, Any]],
    linked: Sequence[Mapping[str, Any]],
    invariant_catalog: Mapping[str, Any],
    *,
    normal_hunk_bytes: int = DEFAULT_MAX_MD_HUNK_BYTES,
) -> list[str]:
    buckets: dict[str, list[Mapping[str, Any]]] = {
        name: [] for name in ("uncovered", "no_invariant", "delete_only", "clustered", "remaining")
    }
    for one in unexplained:
        buckets[_unexplained_bucket(one)].append(one)
    moved = [one for one in linked if _is_pure_unique_match(one)]
    settled = [one for one in linked if not _is_pure_unique_match(one)]
    registry = PrintedHunkRegistry()
    return [
        *_uncovered_section(buckets["uncovered"]),
        *_compact_unexplained_section(
            "Covered changes admitting only no_invariant", buckets["no_invariant"]
        ),
        *_compact_unexplained_section("Delete-only changes", buckets["delete_only"]),
        *_clusters(buckets["clustered"], registry, max_bytes=normal_hunk_bytes),
        *_moved_section(moved, invariant_catalog),
        *_linked_section(settled, invariant_catalog, registry, normal_hunk_bytes=normal_hunk_bytes),
        *_remaining_section(buckets["remaining"], registry, max_bytes=normal_hunk_bytes),
    ]


def _is_pure_unique_match(one: Mapping[str, Any]) -> bool:
    """True only when every non-passive anchor is a mechanical unique match without edits."""

    if one.get("worklistItemKind") == "stale_invariant":
        return False
    anchors = _records(one.get("anchors"))
    if not anchors or not any(anchor.get("uniqueMatch") for anchor in anchors):
        return False
    for anchor in anchors:
        entry_class = anchor.get("entryClass")
        if entry_class in _MOVED_DISQUALIFIERS or anchor.get("knowledgeChange"):
            return False
        if not anchor.get("uniqueMatch") and entry_class not in _PASSIVE_ANCHOR_CLASSES:
            return False
    return True


def _is_passive_anchor(anchor: Mapping[str, Any]) -> bool:
    return (
        anchor.get("entryClass") in _PASSIVE_ANCHOR_CLASSES
        and not anchor.get("knowledgeChange")
        and not anchor.get("uniqueMatch")
        and not anchor.get("renamedTo")
    )


def _is_whole_file_anchor(anchor: Mapping[str, Any]) -> bool:
    return _mapping(anchor.get("locator")).get("kind") == "file"


def _is_whole_file_only_item(anchors: Sequence[Mapping[str, Any]]) -> bool:
    actionable = [anchor for anchor in anchors if not _is_passive_anchor(anchor)]
    return bool(actionable) and all(_is_whole_file_anchor(anchor) for anchor in actionable)


def _uncovered_section(records: Sequence[Mapping[str, Any]]) -> list[str]:
    if not records:
        return []
    by_path: dict[str, list[Mapping[str, Any]]] = {}
    for one in records:
        by_path.setdefault(_value(one.get("path")), []).append(one)
    return [
        "## Uncovered changes (onboarding trace answers)",
        "",
        "| path | status | content | route | items | +/- | spans |",
        "| --- | --- | --- | --- | ---: | --- | --- |",
        *(_uncovered_file_row(path, by_path[path]) for path in sorted(by_path)),
        "",
        "Answer uncovered paths via `onboarding:<path>` trace rows; item IDs, hunk subjects, "
        "and full diffs remain in `curation-bundle.json`.",
        "",
    ]


def _uncovered_file_row(path: str, group: Sequence[Mapping[str, Any]]) -> str:
    def _cell(value: Any) -> str:
        return _inline_text(value).replace("|", r"\|")

    def _joined(key: str) -> str:
        vals = sorted({str(one.get(key)) for one in group if one.get(key) not in (None, "")})
        return _cell(", ".join(vals) if vals else "(none)")

    spans = [
        f"{format_lines(one.get('baseSpan'))}->{format_lines(one.get('candidateSpan'))}"
        for one in group
        if "baseSpan" in one or "candidateSpan" in one
    ]
    if len(spans) > _MAX_INLINE_SPANS:
        span_cell = _cell(
            ", ".join(spans[:_MAX_INLINE_SPANS]) + f" (+{len(spans) - _MAX_INLINE_SPANS} more)"
        )
    else:
        span_cell = _cell(", ".join(spans) if spans else "—")
    cells = (
        f"`{_cell(path)}`",
        _joined("status"),
        _joined("content"),
        _joined("route"),
        str(len(group)),
        _uncovered_line_counts(group),
        span_cell,
    )
    return "| " + " | ".join(cells) + " |"


def _uncovered_line_counts(group: Sequence[Mapping[str, Any]]) -> str:
    has_text = False
    added = 0
    removed = 0
    for one in group:
        if one.get("worklistItemKind") == "unexplained_file":
            continue
        has_text = True
        inc, dec = _record_line_delta(one)
        added += inc
        removed += dec
    return f"+{added}/-{removed}" if has_text else "—"


def _record_line_delta(one: Mapping[str, Any]) -> tuple[int, int]:
    base_span = span_pair(one.get("baseSpan"))
    candidate_span = span_pair(one.get("candidateSpan"))
    if base_span is not None and candidate_span is not None:
        return candidate_span[1], base_span[1]
    added = 0
    removed = 0
    for line in str(one.get("diffText") or "").splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return added, removed


def _writer_row_subject(one: Mapping[str, Any]) -> str:
    explicit = one.get("rowSubject")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    if one.get("worklistItemKind") == "unexplained_hunk":
        wid = one.get("worklistItemId")
        if isinstance(wid, str) and wid.strip():
            return f"hunk:{wid.strip()}"
    subject = one.get("subject")
    return str(subject) if subject else "(none)"


def _compact_unexplained_section(title: str, records: Sequence[Mapping[str, Any]]) -> list[str]:
    if not records:
        return []
    lines = [f"## {title}", ""]
    for one in records:
        span = (
            format_span(one)
            if "baseSpan" in one or "candidateSpan" in one
            else f"content {_value(one.get('content'))}"
        )
        admits = ", ".join(str(word) for word in one.get("admits") or ()) or "(none)"
        row_subject = _writer_row_subject(one)
        wid = str(one.get("worklistItemId") or "").strip()
        wid_part = f" | worklistItemId: `{wid}`" if wid and wid not in row_subject else ""
        lines.append(
            f"- `{_value(one.get('path'))}` ({span}) | rowSubject: `{row_subject}`{wid_part} | "
            f"admits: {admits}; satisfiedBy: {_value(one.get('satisfiedBy'))}"
        )
    return [*lines, "", "Full diffs and raw hunk subjects remain in `curation-bundle.json`.", ""]


def _clusters(
    records: Sequence[Mapping[str, Any]],
    registry: PrintedHunkRegistry,
    *,
    max_bytes: int = DEFAULT_MAX_MD_HUNK_BYTES,
) -> list[str]:
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for one in records:
        groups.setdefault(str(one.get("identicalGroupId")), []).append(one)
    if not groups:
        return []
    lines = ["## Identical-change clusters", ""]
    for group_id in sorted(groups):
        lines.extend(_cluster_block(group_id, groups[group_id], registry, max_bytes=max_bytes))
    return lines


def _cluster_label(group_id: str) -> str:
    if group_id.startswith("sha256:") and len(group_id) > 19:
        return f"sha256:{group_id.removeprefix('sha256:')[:12]}"
    return group_id


def _cluster_file_lines(rep: Mapping[str, Any]) -> list[str]:
    """Compact non-text cluster representative summary without nested headings or raw hashes."""
    admits = ", ".join(str(word) for word in rep.get("admits") or ()) or "(none)"
    return [
        f"- representative: `{_value(rep.get('path'))}` "
        f"(status: {_value(rep.get('status'))}; content: {_value(rep.get('content'))}; "
        f"route: {_value(rep.get('route'))})",
        f"- admits: {admits}; satisfiedBy: {_value(rep.get('satisfiedBy'))}",
        "",
    ]


def _cluster_block(
    group_id: str,
    members: Sequence[Mapping[str, Any]],
    registry: PrintedHunkRegistry,
    *,
    max_bytes: int = DEFAULT_MAX_MD_HUNK_BYTES,
) -> list[str]:
    paths = sorted({str(p) for one in members for p in one.get("identicalGroupMembers") or ()})
    ordered = sorted(
        members,
        key=lambda one: (
            str(one.get("path") or ""),
            hunk_subject_of(one),
            str(one.get("worklistItemId") or ""),
        ),
    )
    rep = next((one for one in ordered if one.get("diffText")), ordered[0])
    rep_lines = (
        _cluster_file_lines(rep)
        if rep.get("worklistItemKind") == "unexplained_file"
        else render_hunk_or_backref(rep, registry, max_bytes=max_bytes)
    )
    return [
        f"### `{_cluster_label(group_id)}`",
        f"- paths: {_backtick_list(paths)}",
        f"- records: {len(members)} (full item IDs and subjects in `curation-bundle.json`)",
        "",
        *rep_lines,
    ]


def _moved_section(
    moved: Sequence[Mapping[str, Any]], invariant_catalog: Mapping[str, Any]
) -> list[str]:
    if not moved:
        return []
    lines = ["## Moved invariants (unique match)", ""]
    for one in moved:
        lines.extend(_item_heading_and_prose(one, invariant_catalog))
        lines.extend(_anchor_lines(_records(one.get("anchors"))))
        hunks = _records(one.get("hunks"))
        if hunks:
            lines.append("")
            for hunk in hunks:
                span = format_span(hunk)
                lines.append(f"- hunk `{_value(hunk.get('path'))}`" + (f" {span}" if span else ""))
        lines.append("")
    return lines


def _linked_section(
    linked: Sequence[Mapping[str, Any]],
    invariant_catalog: Mapping[str, Any],
    registry: PrintedHunkRegistry,
    *,
    normal_hunk_bytes: int = DEFAULT_MAX_MD_HUNK_BYTES,
) -> list[str]:
    if not linked:
        return []
    lines = ["## Linked invariants", ""]
    whole_file_cap = min(DEFAULT_MAX_MD_WHOLE_FILE_HUNK_BYTES, normal_hunk_bytes)
    for one in linked:
        anchors = _records(one.get("anchors"))
        whole_file_only = _is_whole_file_only_item(anchors)
        lines.extend(_item_heading_and_prose(one, invariant_catalog))
        lines.extend(_anchor_lines(anchors))
        lines.append("")
        hunk_cap = whole_file_cap if whole_file_only else normal_hunk_bytes
        lines.extend(render_linked_hunks(_records(one.get("hunks")), registry, max_bytes=hunk_cap))
    return lines


def _item_heading_and_prose(
    one: Mapping[str, Any], invariant_catalog: Mapping[str, Any]
) -> list[str]:
    invariant_id = str(one.get("invariantId"))
    catalog_entry = _mapping(invariant_catalog.get(invariant_id))
    revision = catalog_entry.get("revision")
    rev_part = f" r{revision}" if revision is not None else ""
    hunk_count = len(_records(one.get("hunks")))
    whole_file_only = _is_whole_file_only_item(_records(one.get("anchors")))
    wf_badge = " [whole-file anchor]" if whole_file_only else ""
    lines = [
        f"### {invariant_id}{rev_part} — {one.get('worklistItemKind')} "
        f"({hunk_count} hunks){_status_badge(catalog_entry)}{wf_badge}",
        f"- worklistItemId: `{one.get('worklistItemId')}`",
    ]
    record_path = catalog_entry.get("recordPath")
    if isinstance(record_path, str) and record_path:
        lines.append(f"- record: `{record_path}`")
    lines.extend(
        _inline_invariant_prose(catalog_entry, invariant_id, whole_file_only=whole_file_only)
    )
    lines.append(
        f"- planning: {_value(one.get('planning'))}; satisfiedBy: {_value(one.get('satisfiedBy'))}"
    )
    return lines


def _whole_file_details_pointer(record: Mapping[str, Any], record_id: str | None) -> str | None:
    parts: list[str] = []
    total_bytes = 0
    if applicability := _inline_text(record.get("applicability")):
        parts.append("applicability")
        total_bytes += len(applicability.encode("utf-8"))
    for field in ("conditions", "exclusions"):
        raw = record.get(field)
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            items = [text for item in raw if (text := _inline_text(item))]
            if items:
                unit = field[:-1] if len(items) == 1 else field
                parts.append(f"{len(items)} {unit}")
                total_bytes += len("; ".join(items).encode("utf-8"))
    if not parts:
        return None
    return (
        f"- details: [{', '.join(parts)}, {total_bytes} B — whole-file match; "
        f"see {_record_pointer(record_id)}]"
    )


def _inline_invariant_prose(
    record: Mapping[str, Any],
    record_id: str | None = None,
    *,
    whole_file_only: bool = False,
) -> list[str]:
    if not record:
        return []
    lines: list[str] = []
    if title := _inline_text(record.get("title")):
        lines.append(f"- title: {title}")
    stmt_max = (
        _WHOLE_FILE_STATEMENT_MAX_BYTES if whole_file_only else DEFAULT_MAX_MD_STATEMENT_BYTES
    )
    stmt_preview = (
        _WHOLE_FILE_STATEMENT_PREVIEW_BYTES if whole_file_only else _STATEMENT_PREVIEW_BYTES
    )
    if statement := _inline_text(record.get("statement")):
        lines.append(_format_capped_text("statement", statement, record_id, stmt_max, stmt_preview))
    if whole_file_only:
        if pointer := _whole_file_details_pointer(record, record_id):
            lines.append(pointer)
        return lines
    if applicability := _inline_text(record.get("applicability")):
        lines.append(
            _format_capped_text(
                "applicability", applicability, record_id, DEFAULT_MAX_MD_PROSE_FIELD_BYTES, 240
            )
        )
    for field in ("conditions", "exclusions"):
        raw = record.get(field)
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            items = [text for item in raw if (text := _inline_text(item))]
            if items:
                lines.append(_format_prose_list(field, items, record_id))
    return lines


def _record_pointer(record_id: str | None) -> str:
    if record_id:
        return f'curation-bundle.json or knowledge_read(view="records", recordIds=["{record_id}"])'
    return "curation-bundle.json"


def _cap_prose_value(text: str, record_id: str | None, max_bytes: int, preview_bytes: int) -> str:
    encoded = text.encode("utf-8")
    total_bytes = len(encoded)
    if total_bytes <= max_bytes:
        return text
    preview = encoded[:preview_bytes].decode("utf-8", "ignore").rstrip()
    head, sep, _ = preview.rpartition(" ")
    if sep and len(head.encode("utf-8")) >= preview_bytes // 2:
        preview = head
    return f"{preview}… [{total_bytes} B — see {_record_pointer(record_id)}]"


def _format_capped_text(
    field: str, text: str, record_id: str | None, max_bytes: int, preview_bytes: int
) -> str:
    return f"- {field}: {_cap_prose_value(text, record_id, max_bytes, preview_bytes)}"


def _format_prose_list(
    field: str,
    items: Sequence[str],
    record_id: str | None,
    *,
    max_bytes: int = DEFAULT_MAX_MD_PROSE_FIELD_BYTES,
) -> str:
    joined = "; ".join(items)
    total_bytes = len(joined.encode("utf-8"))
    if total_bytes <= max_bytes:
        return f"- {field}: {joined}"
    unit = field[:-1] if len(items) == 1 else field
    return f"- {field}: [{len(items)} {unit}, {total_bytes} B — see {_record_pointer(record_id)}]"


def _anchor_lines(anchors: Sequence[Mapping[str, Any]]) -> list[str]:
    lines: list[str] = []
    carried = 0
    untouched = 0
    for anchor in anchors:
        if _is_passive_anchor(anchor):
            entry_class = anchor.get("entryClass")
            carried += int(entry_class == "carried")
            untouched += int(entry_class == "untouched")
            continue
        lines.extend(_actionable_anchor_lines(anchor))
    if carried or untouched:
        lines.append(f"- other anchors: {carried} carried, {untouched} untouched")
    return lines


def _actionable_anchor_lines(anchor: Mapping[str, Any]) -> list[str]:
    path_raw = anchor.get("path")
    path_text = f"`{path_raw}`" if path_raw else "(none)"
    base, candidate = anchor.get("baseSpan"), anchor.get("candidateSpan")
    span_text = (
        ""
        if base is None and candidate is None
        else f" [base {format_lines(base)} -> candidate {format_lines(candidate)}]"
    )
    wf_tag = " [whole-file anchor]" if _is_whole_file_anchor(anchor) else ""
    kc = anchor.get("knowledgeChange")
    kc_tag = f" [{kc}]" if kc and kc != anchor.get("entryClass") else ""
    lines = [
        f"- anchor `{anchor.get('entryId')}` {_value(anchor.get('entryKind'))} "
        f"{path_text} ({_value(anchor.get('entryClass'))}){kc_tag}{wf_tag}{span_text}"
    ]
    unique_match = _mapping(anchor.get("uniqueMatch"))
    if unique_match:
        um_lines = unique_match.get("lines")
        um_span = f" (lines {format_lines(um_lines)})" if span_pair(um_lines) is not None else ""
        lines.append(f"  - unique match: `{_value(unique_match.get('path'))}`{um_span}")
    if anchor.get("renamedTo"):
        lines.append(f"  - renamed to: `{anchor.get('renamedTo')}`")
    return lines


def _remaining_section(
    records: Sequence[Mapping[str, Any]],
    registry: PrintedHunkRegistry,
    *,
    max_bytes: int = DEFAULT_MAX_MD_HUNK_BYTES,
) -> list[str]:
    if not records:
        return []
    lines = ["## Remaining unexplained hunks and non-text changes", ""]
    for one in records:
        lines.extend(
            _file_block(one)
            if one.get("worklistItemKind") == "unexplained_file"
            else _unexplained_block(one, registry, max_bytes=max_bytes)
        )
    return lines


def _unexplained_block(
    one: Mapping[str, Any],
    registry: PrintedHunkRegistry,
    *,
    max_bytes: int = DEFAULT_MAX_MD_HUNK_BYTES,
) -> list[str]:
    span = format_span(one)
    heading_span = f" ({span})" if span else ""
    row_subject = _writer_row_subject(one)
    wid = str(one.get("worklistItemId") or "").strip()
    lines = [
        f"### `{_value(one.get('path'))}`{heading_span}",
        f"- rowSubject: `{row_subject}`",
    ]
    if wid and wid not in row_subject:
        lines.append(f"- worklistItemId: `{wid}`")
    lines.extend(
        [
            f"- status: {_value(one.get('status'))}; coverage: {_value(one.get('coverageState'))}; "
            f"admits: {', '.join(one.get('admits') or ()) or '(none)'}; "
            f"satisfiedBy: {_value(one.get('satisfiedBy'))}",
            "",
            *render_hunk_or_backref(one, registry, max_bytes=max_bytes),
        ]
    )
    return lines


def _file_block(one: Mapping[str, Any]) -> list[str]:
    row_subject = _writer_row_subject(one)
    wid = str(one.get("worklistItemId") or "").strip()
    lines = [
        f"### `{_value(one.get('path'))}` (content {_value(one.get('content'))})",
        f"- rowSubject: `{row_subject}`",
    ]
    if wid and wid not in row_subject:
        lines.append(f"- worklistItemId: `{wid}`")
    lines.extend(
        [
            f"- path: `{one.get('path')}`; status: {_value(one.get('status'))}; "
            f"content: {_value(one.get('content'))}; coverage: {_value(one.get('coverageState'))}",
            f"- satisfiedBy: {_value(one.get('satisfiedBy'))}; base blob: {_short(one.get('baseBlob'))}; "
            f"candidate blob: {_short(one.get('candidateBlob'))}",
            "",
        ]
    )
    return lines


def _formal_impact_section(bundle: Mapping[str, Any]) -> list[str]:
    formal = bundle.get("formalImpact")
    if not isinstance(formal, Mapping):
        return []
    lines = [
        "## Formal impact",
        "",
        f"- state: **{formal.get('state')}**; total claims: {formal.get('totalClaims', 0)}; "
        f"affected: {formal.get('affectedClaimCount', 0)} claim(s) across "
        f"{formal.get('affectedPackageCount', 0)} package(s)",
    ]
    for claim in _records(formal.get("claims")):
        triggers = ", ".join(str(hit.get("trigger")) for hit in _records(claim.get("triggers")))
        suffix = f" ({triggers})" if triggers else ""
        exc = " [exception]" if claim.get("hasException") else ""
        lines.append(
            f"- `{claim.get('claimId')}` [{claim.get('status')}]{exc} "
            f"`{claim.get('packageId')}` -> `{claim.get('targetId')}` "
            f"(`{claim.get('declarationName')}`){suffix}"
        )
    for diag in _records(formal.get("incomplete")):
        lines.append(f"- incomplete `{diag.get('input')}`: {diag.get('detail')}")
    return [*lines, ""]


def _catalog_appendix(bundle: Mapping[str, Any]) -> list[str]:
    families = _mapping(bundle.get("familyCatalog"))
    if not families:
        return []
    lines = ["## Catalog appendix", "", "### Families", ""]
    for record_id, raw in sorted(families.items()):
        rec = _mapping(raw)
        reached = ", ".join(rec.get("reachedBy") or ()) or "(none)"
        guarantee = _inline_text(rec.get("guarantee"))
        if guarantee:
            guarantee = _cap_prose_value(
                guarantee,
                record_id,
                _FAMILY_GUARANTEE_MAX_BYTES,
                _FAMILY_GUARANTEE_PREVIEW_BYTES,
            )
        lines.append(
            f"- `{record_id}` r{rec.get('revision')} — {_value(rec.get('title'))}"
            f"{_status_badge(rec)}; reached by: {reached}"
            + (f"; guarantee: {guarantee}" if guarantee else "")
        )
        record_path = rec.get("recordPath")
        if isinstance(record_path, str) and record_path:
            lines.append(f"  - record: `{record_path}`")
    return [*lines, ""]


def _status_badge(record: Mapping[str, Any]) -> str:
    raw = record.get("status")
    return f" [{raw.strip()}]" if isinstance(raw, str) and raw.strip() else ""


def _backtick_list(values: Iterable[str], *, escape_pipe: bool = False) -> str:
    formatted = [f"`{_inline_text(v).replace('|', r'\|') if escape_pipe else v}`" for v in values]
    return ", ".join(formatted) if formatted else "(none)"


def _inline_text(value: Any) -> str:
    return "" if value is None else " ".join(str(value).split())


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _records(value: Any) -> list[Mapping[str, Any]]:
    return (
        [one for one in value or () if isinstance(one, Mapping)]
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes))
        else []
    )


def _value(value: Any) -> str:
    return "(none)" if value is None or value == "" else str(value)


def _short(value: Any) -> str:
    text = _value(value)
    return text if text == "(none)" else f"`{text[:12]}`"
