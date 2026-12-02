"""Deterministic compact Markdown companion for one ``ar-curation-bundle/v1`` document.

The page is a deterministic, self-contained, lossy reading aid over the lossless sibling JSON:
it prints compared trees, staleness banner, whole-population summary counts, grouped obligations
(uncovered per-file table, ``no_invariant``/delete-only checklists, identical-change clusters with
one representative diff, pure unique-match moved invariants without diff fences, linked invariants
with inline prose, lifecycle status badges, collapsed passive anchors, and render-order ``[Hk]``
diff deduplication, plus remaining unexplained hunks), and a catalog appendix with family
guarantees. Diff fences may be omitted, back-referenced, or clamped at
:data:`DEFAULT_MAX_MD_HUNK_BYTES`, while every ``worklistItemId`` and every
``hunkSubject``/``subject`` in the lossless sibling JSON remains present in Markdown.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

__all__ = ["DEFAULT_MAX_MD_HUNK_BYTES", "render_curation_bundle_markdown"]

DEFAULT_MAX_MD_HUNK_BYTES: Final = 4096
_MAX_INLINE_SPANS: Final = 3
_MOVED_DISQUALIFIERS: Final = frozenset({"touched", "stale_at_base"})
_PASSIVE_ANCHOR_CLASSES: Final = frozenset({"carried", "untouched"})


@dataclass(frozen=True)
class _PrintedHunk:
    tag: str
    base_span: tuple[int, int] | None
    candidate_span: tuple[int, int] | None


class _PrintedHunkRegistry:
    """Assigns ``[H1]``, ``[H2]``, ... strictly when a diff fence is actually printed."""

    def __init__(self) -> None:
        self._by_subject: dict[str, _PrintedHunk] = {}

    def lookup(self, subject: str) -> _PrintedHunk | None:
        return self._by_subject.get(subject)

    def register(self, subject: str, hunk: Mapping[str, Any]) -> _PrintedHunk:
        entry = _PrintedHunk(
            f"H{len(self._by_subject) + 1}",
            _span_pair(hunk.get("baseSpan")),
            _span_pair(hunk.get("candidateSpan")),
        )
        self._by_subject[subject] = entry
        return entry


def render_curation_bundle_markdown(bundle: Mapping[str, Any]) -> str:
    """Render one bundle (without its digest) as deterministic compact Markdown."""

    lines = [
        "# Knowledge curation bundle",
        "",
        *_header(bundle),
        *_summary(bundle),
        *_grouped(
            _records(bundle.get("unexplainedHunks")),
            _records(bundle.get("linkedItems")),
            _mapping(bundle.get("invariantCatalog")),
        ),
        *_catalog_appendix(bundle),
    ]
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
) -> list[str]:
    buckets: dict[str, list[Mapping[str, Any]]] = {
        name: [] for name in ("uncovered", "no_invariant", "delete_only", "clustered", "remaining")
    }
    for one in unexplained:
        buckets[_unexplained_bucket(one)].append(one)
    moved = [one for one in linked if _is_pure_unique_match(one)]
    settled = [one for one in linked if not _is_pure_unique_match(one)]
    registry = _PrintedHunkRegistry()
    return [
        *_uncovered_section(buckets["uncovered"]),
        *_compact_unexplained_section(
            "Covered changes admitting only no_invariant", buckets["no_invariant"]
        ),
        *_compact_unexplained_section("Delete-only changes", buckets["delete_only"]),
        *_clusters(buckets["clustered"]),
        *_moved_section(moved, invariant_catalog),
        *_linked_section(settled, invariant_catalog, registry),
        *_remaining_section(buckets["remaining"]),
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
        if entry_class in _MOVED_DISQUALIFIERS:
            return False
        if not anchor.get("uniqueMatch") and entry_class not in _PASSIVE_ANCHOR_CLASSES:
            return False
    return True


def _uncovered_section(records: Sequence[Mapping[str, Any]]) -> list[str]:
    if not records:
        return []
    by_path: dict[str, list[Mapping[str, Any]]] = {}
    for one in records:
        by_path.setdefault(_value(one.get("path")), []).append(one)
    return [
        "## Uncovered changes (onboarding trace answers)",
        "",
        "| path | status | content | route | items | +/- | spans | worklistItemIds | subjects |",
        "| --- | --- | --- | --- | ---: | --- | --- | --- | --- |",
        *(_uncovered_file_row(path, by_path[path]) for path in sorted(by_path)),
        "",
        "Full diffs for uncovered changes remain in `curation-bundle.json`.",
        "",
    ]


def _uncovered_file_row(path: str, group: Sequence[Mapping[str, Any]]) -> str:
    def _cell(value: Any) -> str:
        return _inline_text(value).replace("|", r"\|")

    def _joined(key: str) -> str:
        vals = sorted({str(one.get(key)) for one in group if one.get(key) not in (None, "")})
        return _cell(", ".join(vals) if vals else "(none)")

    spans = [
        f"{_lines(one.get('baseSpan'))}->{_lines(one.get('candidateSpan'))}"
        for one in group
        if "baseSpan" in one or "candidateSpan" in one
    ]
    cells = (
        f"`{_cell(path)}`",
        _joined("status"),
        _joined("content"),
        _joined("route"),
        str(len(group)),
        _uncovered_line_counts(group),
        _cell(", ".join(spans) if spans else "—"),
        _backtick_list(_sorted_ids(group), escape_pipe=True),
        _backtick_list(_sorted_subjects(group), escape_pipe=True),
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
    base_span = _span_pair(one.get("baseSpan"))
    candidate_span = _span_pair(one.get("candidateSpan"))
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


def _compact_unexplained_section(title: str, records: Sequence[Mapping[str, Any]]) -> list[str]:
    if not records:
        return []
    lines = [f"## {title}", ""]
    for one in records:
        span = (
            _format_span(one)
            if "baseSpan" in one or "candidateSpan" in one
            else f"content {_value(one.get('content'))}"
        )
        admits = ", ".join(str(word) for word in one.get("admits") or ()) or "(none)"
        lines.append(
            f"- `{_value(one.get('worklistItemId'))}` | `{_hunk_subject(one) or '(none)'}` | "
            f"`{_value(one.get('path'))}` ({span}) | admits: {admits}; "
            f"satisfiedBy: {_value(one.get('satisfiedBy'))}"
        )
    return [*lines, "", "Full diffs remain in `curation-bundle.json`.", ""]


def _clusters(records: Sequence[Mapping[str, Any]]) -> list[str]:
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for one in records:
        groups.setdefault(str(one.get("identicalGroupId")), []).append(one)
    if not groups:
        return []
    lines = ["## Identical-change clusters", ""]
    for group_id in sorted(groups):
        lines.extend(_cluster_block(group_id, groups[group_id]))
    return lines


def _cluster_block(group_id: str, members: Sequence[Mapping[str, Any]]) -> list[str]:
    paths = sorted({str(p) for one in members for p in one.get("identicalGroupMembers") or ()})
    ordered = sorted(
        members,
        key=lambda one: (
            str(one.get("path") or ""),
            _hunk_subject(one),
            str(one.get("worklistItemId") or ""),
        ),
    )
    rep = next((one for one in ordered if one.get("diffText")), ordered[0])
    rep_lines = (
        _file_block(rep) if rep.get("worklistItemKind") == "unexplained_file" else _hunk_block(rep)
    )
    return [
        f"### `{group_id}`",
        f"- paths: {_backtick_list(paths)}",
        f"- records: {len(members)}",
        f"- worklistItemIds: {_backtick_list(_sorted_ids(members))}",
        f"- subjects: {_backtick_list(_sorted_subjects(members))}",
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
                span = _format_span(hunk)
                lines.append(
                    f"- hunk `{_hunk_subject(hunk) or '(none)'}`" + (f" {span}" if span else "")
                )
        lines.append("")
    return lines


def _linked_section(
    linked: Sequence[Mapping[str, Any]],
    invariant_catalog: Mapping[str, Any],
    registry: _PrintedHunkRegistry,
) -> list[str]:
    if not linked:
        return []
    lines = ["## Linked invariants", ""]
    for one in linked:
        lines.extend(_item_heading_and_prose(one, invariant_catalog))
        lines.extend(_anchor_lines(_records(one.get("anchors"))))
        lines.append("")
        lines.extend(_render_linked_hunks(_records(one.get("hunks")), registry))
    return lines


def _item_heading_and_prose(
    one: Mapping[str, Any], invariant_catalog: Mapping[str, Any]
) -> list[str]:
    invariant_id = str(one.get("invariantId"))
    catalog_entry = _mapping(invariant_catalog.get(invariant_id))
    revision = catalog_entry.get("revision")
    rev_part = f" r{revision}" if revision is not None else ""
    hunk_count = len(_records(one.get("hunks")))
    return [
        f"### {invariant_id}{rev_part} — {one.get('worklistItemKind')} "
        f"({hunk_count} hunks){_status_badge(catalog_entry)}",
        f"- worklistItemId: `{one.get('worklistItemId')}`",
        *_inline_invariant_prose(catalog_entry),
        f"- planning: {_value(one.get('planning'))}; satisfiedBy: {_value(one.get('satisfiedBy'))}",
    ]


def _inline_invariant_prose(record: Mapping[str, Any]) -> list[str]:
    if not record:
        return []
    lines = [
        f"- {field}: {text}"
        for field in ("title", "statement", "applicability")
        if (text := _inline_text(record.get(field)))
    ]
    for field in ("conditions", "exclusions"):
        raw = record.get(field)
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            items = [text for item in raw if (text := _inline_text(item))]
            if items:
                lines.append(f"- {field}: {'; '.join(items)}")
    return lines


def _anchor_lines(anchors: Sequence[Mapping[str, Any]]) -> list[str]:
    lines: list[str] = []
    carried = 0
    untouched = 0
    for anchor in anchors:
        entry_class = anchor.get("entryClass")
        if (
            entry_class in _PASSIVE_ANCHOR_CLASSES
            and not anchor.get("uniqueMatch")
            and not anchor.get("renamedTo")
        ):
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
        else f" [base {_lines(base)} -> candidate {_lines(candidate)}]"
    )
    lines = [
        f"- anchor `{anchor.get('entryId')}` {_value(anchor.get('entryKind'))} "
        f"{path_text} ({_value(anchor.get('entryClass'))}){span_text}"
    ]
    unique_match = _mapping(anchor.get("uniqueMatch"))
    if unique_match:
        um_lines = unique_match.get("lines")
        um_span = f" (lines {_lines(um_lines)})" if _span_pair(um_lines) is not None else ""
        lines.append(f"  - unique match: `{_value(unique_match.get('path'))}`{um_span}")
    if anchor.get("renamedTo"):
        lines.append(f"  - renamed to: `{anchor.get('renamedTo')}`")
    return lines


def _render_linked_hunks(
    hunks: Sequence[Mapping[str, Any]], registry: _PrintedHunkRegistry
) -> list[str]:
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for hunk in hunks:
        grouped.setdefault(_hunk_subject(hunk), []).append(hunk)
    lines: list[str] = []
    for subject, group in grouped.items():
        first, spans_label = group[0], _format_span_list(group)
        existing = registry.lookup(subject) if subject else None
        if existing is not None:
            lines.extend([_backref_line(existing, subject, group, spans_label), ""])
            continue
        entry = registry.register(subject, first) if subject else None
        lines.extend(
            _hunk_block(first, tag=None if entry is None else entry.tag, spans_label=spans_label)
        )
    return lines


def _backref_line(
    existing: _PrintedHunk,
    subject: str,
    group: Sequence[Mapping[str, Any]],
    spans_label: str,
) -> str:
    path = str(group[0].get("path") or "")
    location = " ".join(part for part in (path, spans_label) if part) or "(no span)"
    same_exact_span = all(
        _span_pair(hunk.get("baseSpan")) == existing.base_span
        and _span_pair(hunk.get("candidateSpan")) == existing.candidate_span
        for hunk in group
    )
    if same_exact_span:
        detail = f"same diff as [{existing.tag}] above; {location}"
    else:
        detail = (
            f"same changed lines as [{existing.tag}]; full per-span context in JSON; {location}"
        )
    return f"- hunk [{existing.tag}] `{subject}` ({detail})"


def _remaining_section(records: Sequence[Mapping[str, Any]]) -> list[str]:
    if not records:
        return []
    lines = ["## Remaining unexplained hunks and non-text changes", ""]
    for one in records:
        lines.extend(
            _file_block(one)
            if one.get("worklistItemKind") == "unexplained_file"
            else _unexplained_block(one)
        )
    return lines


def _unexplained_block(one: Mapping[str, Any]) -> list[str]:
    return [
        f"### `{one.get('subject')}`",
        f"- worklistItemId: `{one.get('worklistItemId')}`",
        f"- path: `{one.get('path')}`; status: {_value(one.get('status'))}; "
        f"coverage: {_value(one.get('coverageState'))}; admits: {', '.join(one.get('admits') or ()) or '(none)'}",
        f"- satisfiedBy: {_value(one.get('satisfiedBy'))}; deleteOnly: {bool(one.get('deleteOnly'))}",
        "",
        *_hunk_block(one),
    ]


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


def _hunk_block(
    hunk: Mapping[str, Any], *, tag: str | None = None, spans_label: str | None = None
) -> list[str]:
    subject = _hunk_subject(hunk) or str(hunk.get("hunkSubject") or hunk.get("subject"))
    span = _format_span(hunk) if spans_label is None else spans_label
    tag_part = f" [{tag}]" if tag else ""
    lines = [f"- hunk{tag_part} `{subject}` {span}".rstrip()]
    if hunk.get("diffTruncated"):
        lines.append("  - diff text clamped")
    text = str(hunk.get("diffText") or "")
    if not text:
        return [*lines, "", "```text", "(no diff text)", "```", ""]
    preview, clamp_marker = _clamp_markdown_diff(text, subject)
    lines.extend(["", "```diff", *preview.rstrip("\n").split("\n"), "```"])
    if clamp_marker is not None:
        lines.append(clamp_marker)
    lines.append("")
    return lines


def _clamp_markdown_diff(
    text: str, subject: str, *, max_bytes: int = DEFAULT_MAX_MD_HUNK_BYTES
) -> tuple[str, str | None]:
    """Clamp a printed Markdown diff preview on whole-line boundaries inside ``max_bytes``."""

    encoded = text.encode("utf-8")
    total_bytes = len(encoded)
    if total_bytes <= max_bytes:
        return text, None
    marker = (
        f"[diff preview clamped at {max_bytes}/{total_bytes} B for {subject}; full diff in JSON]"
    )
    kept: list[str] = []
    used = 0
    for line in text.splitlines(keepends=True):
        line_bytes = len(line.encode("utf-8"))
        if used + line_bytes > max_bytes:
            break
        kept.append(line)
        used += line_bytes
    if kept:
        return "".join(kept), marker
    return encoded[:max_bytes].decode("utf-8", "ignore"), marker


def _catalog_appendix(bundle: Mapping[str, Any]) -> list[str]:
    invariants, families = (
        _mapping(bundle.get("invariantCatalog")),
        _mapping(bundle.get("familyCatalog")),
    )
    if not invariants and not families:
        return []
    lines = ["## Catalog appendix", "", "### Invariants", ""]
    for record_id, raw in sorted(invariants.items()):
        rec = _mapping(raw)
        lines.append(
            f"- `{record_id}` r{rec.get('revision')} — {_value(rec.get('title'))}{_status_badge(rec)}"
        )
    lines.extend(["", "### Families", ""])
    for record_id, raw in sorted(families.items()):
        rec = _mapping(raw)
        reached = ", ".join(rec.get("reachedBy") or ()) or "(none)"
        guarantee = _inline_text(rec.get("guarantee"))
        lines.append(
            f"- `{record_id}` r{rec.get('revision')} — {_value(rec.get('title'))}"
            f"{_status_badge(rec)}; reached by: {reached}"
            + (f"; guarantee: {guarantee}" if guarantee else "")
        )
    return [*lines, ""]


def _status_badge(record: Mapping[str, Any]) -> str:
    raw = record.get("status")
    return f" [{raw.strip()}]" if isinstance(raw, str) and raw.strip() else ""


def _hunk_subject(record: Mapping[str, Any]) -> str:
    value = record.get("hunkSubject") or record.get("subject")
    return "" if value is None else str(value)


def _sorted_ids(records: Sequence[Mapping[str, Any]]) -> list[str]:
    return sorted(
        {str(one.get("worklistItemId")) for one in records if one.get("worklistItemId") is not None}
    )


def _sorted_subjects(records: Sequence[Mapping[str, Any]]) -> list[str]:
    return sorted({_hunk_subject(one) for one in records if _hunk_subject(one)})


def _backtick_list(values: Iterable[str], *, escape_pipe: bool = False) -> str:
    formatted = [f"`{_inline_text(v).replace('|', r'\|') if escape_pipe else v}`" for v in values]
    return ", ".join(formatted) if formatted else "(none)"


def _format_span(hunk: Mapping[str, Any]) -> str:
    if "baseSpan" not in hunk and "candidateSpan" not in hunk:
        return ""
    return f"base {_lines(hunk.get('baseSpan'))} -> candidate {_lines(hunk.get('candidateSpan'))}"


def _format_span_list(group: Sequence[Mapping[str, Any]]) -> str:
    spans = [text for hunk in group if (text := _format_span(hunk))]
    if not spans:
        return ""
    head = ", ".join(spans[:_MAX_INLINE_SPANS])
    extra = len(spans) - _MAX_INLINE_SPANS
    return f"{head} (+{extra} more spans)" if extra > 0 else head


def _span_pair(value: Any) -> tuple[int, int] | None:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)) and len(value) == 2:
        return int(value[0]), int(value[1])
    return None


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


def _lines(value: Any) -> str:
    pair = _span_pair(value)
    return f"{pair[0]},{pair[1]}" if pair is not None else "(none)"
