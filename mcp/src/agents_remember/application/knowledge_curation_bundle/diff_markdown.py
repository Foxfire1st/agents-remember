"""Markdown diff-fence rendering, clamping, and render-order ``[Hk]`` deduplication.

Tracks every printed diff fence by both ``hunkSubject`` and its unified-context block key
``(path, canonical_block_header, diffText)`` so distinct zero-context hunks that share the same
unified-context diff block print the fence once and emit truthful back-references everywhere else
(across linked invariants, clusters, and remaining unexplained hunks).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

from .diff_reader import normalize_block_header

__all__ = [
    "DEFAULT_MAX_MD_HUNK_BYTES",
    "DEFAULT_MAX_MD_WHOLE_FILE_HUNK_BYTES",
    "MIN_ADAPTIVE_MD_HUNK_BYTES",
    "TARGET_SINGLE_READ_MD_BYTES",
    "PrintedHunk",
    "PrintedHunkRegistry",
    "adaptive_cap_grid",
    "backref_line",
    "block_key_of",
    "clamp_markdown_diff",
    "format_lines",
    "format_span",
    "format_span_list",
    "formatted_read_bytes",
    "hunk_block",
    "hunk_subject_of",
    "render_hunk_or_backref",
    "render_linked_hunks",
    "select_adaptive_markdown",
    "span_pair",
]

DEFAULT_MAX_MD_HUNK_BYTES: Final = 4096
DEFAULT_MAX_MD_WHOLE_FILE_HUNK_BYTES: Final = 600
# Targets 45,000 formatted bytes (including NNN: line-number prefixes) to leave headroom below
# the smallest single-read file cap among supported harnesses (46,080 B); callers may override
# target_bytes.
TARGET_SINGLE_READ_MD_BYTES: Final = 45_000
# Floor for adaptive non-whole-file hunk clamping so large multi-change tasks remain
# readable across two reads instead of collapsing diff previews into unreadable stubs.
MIN_ADAPTIVE_MD_HUNK_BYTES: Final = 1200
_ADAPTIVE_CAP_STEP_BYTES: Final = 50
_MAX_INLINE_SPANS: Final = 3

BlockKey = tuple[str, str, str]
MatchKind = Literal["subject", "block"]


@dataclass(frozen=True)
class PrintedHunk:
    """One diff fence already printed in Markdown, keyed for exact-span or block back-references."""

    tag: str
    base_span: tuple[int, int] | None
    candidate_span: tuple[int, int] | None
    block_key: BlockKey | None = None


class PrintedHunkRegistry:
    """Assigns ``[H1]``, ``[H2]``, ... strictly when a diff fence is actually printed."""

    def __init__(self) -> None:
        self._by_subject: dict[str, PrintedHunk] = {}
        self._by_block: dict[BlockKey, PrintedHunk] = {}
        self._count = 0

    def lookup(
        self, subject: str, block_key: BlockKey | None
    ) -> tuple[PrintedHunk, MatchKind] | None:
        if subject and subject in self._by_subject:
            entry = self._by_subject[subject]
            if block_key is None or entry.block_key == block_key or block_key not in self._by_block:
                return entry, "subject"
        if block_key is not None and block_key in self._by_block:
            return self._by_block[block_key], "block"
        return None

    def register(
        self, subject: str, hunk: Mapping[str, Any], block_key: BlockKey | None
    ) -> PrintedHunk:
        self._count += 1
        entry = PrintedHunk(
            f"H{self._count}",
            span_pair(hunk.get("baseSpan")),
            span_pair(hunk.get("candidateSpan")),
            block_key,
        )
        if subject:
            self._by_subject[subject] = entry
        if block_key is not None:
            self._by_block.setdefault(block_key, entry)
        return entry


def block_key_of(hunk: Mapping[str, Any]) -> BlockKey | None:
    """Canonical ``(path, block_header, diffText)`` key for a non-empty printed diff block."""

    path = str(hunk.get("path") or "")
    diff_text = str(hunk.get("diffText") or "")
    if not path or not diff_text:
        return None
    raw_header = hunk.get("diffBlockHeader")
    header = (
        normalize_block_header(str(raw_header))
        if isinstance(raw_header, str) and raw_header.strip()
        else normalize_block_header(diff_text.splitlines()[0])
    )
    if header is None:
        return None
    return (path, header, diff_text)


def _shared_block_key(items: Sequence[Mapping[str, Any]]) -> BlockKey | None:
    item_bkeys = [block_key_of(one) for one in items]
    first_bkey = item_bkeys[0] if item_bkeys else None
    if first_bkey is not None and all(key == first_bkey for key in item_bkeys):
        return first_bkey
    return None


def _linked_hunk_groups(
    group: Sequence[Mapping[str, Any]], registry: PrintedHunkRegistry
) -> list[list[Mapping[str, Any]]]:
    subject = hunk_subject_of(group[0])
    shared_bkey = _shared_block_key(group)
    if (
        shared_bkey is None
        and registry.lookup(subject, None) is None
        and any(registry.lookup("", block_key_of(one)) is not None for one in group)
    ):
        by_bkey: dict[BlockKey | None, list[Mapping[str, Any]]] = {}
        for one in group:
            by_bkey.setdefault(block_key_of(one), []).append(one)
        return list(by_bkey.values())
    return [list(group)]


def render_linked_hunks(
    hunks: Sequence[Mapping[str, Any]],
    registry: PrintedHunkRegistry,
    *,
    max_bytes: int = DEFAULT_MAX_MD_HUNK_BYTES,
) -> list[str]:
    """Render one linked invariant's hunks, collapsing repeated subjects and deduplicating fences.

    Back-references within the same invariant that point to the same printed ``[Hk]`` and unified
    diff block are coalesced into one span-list bullet to avoid repeating identical block pointers.
    """

    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for hunk in hunks:
        grouped.setdefault(hunk_subject_of(hunk), []).append(hunk)

    slots: list[
        list[str] | tuple[PrintedHunk, MatchKind, list[Mapping[str, Any]], BlockKey | None]
    ] = []
    coalesce_index: dict[tuple[str, str, BlockKey | None], int] = {}
    for raw_group in grouped.values():
        for group in _linked_hunk_groups(raw_group, registry):
            subject = hunk_subject_of(group[0])
            shared_bkey = _shared_block_key(group)
            found = registry.lookup(subject, shared_bkey)
            if found is None:
                first_bkey = block_key_of(group[0])
                entry = (
                    registry.register(subject, group[0], first_bkey)
                    if (subject or first_bkey is not None)
                    else None
                )
                slots.append(
                    hunk_block(
                        group[0],
                        tag=None if entry is None else entry.tag,
                        spans_label=format_span_list(group),
                        max_bytes=max_bytes,
                    )
                )
                continue
            existing, match_kind = found
            path = str(group[0].get("path") or "(none)")
            can_coalesce = shared_bkey is not None and shared_bkey == existing.block_key
            key = (existing.tag, path, shared_bkey) if can_coalesce else None
            if key is not None and key in coalesce_index:
                slot = slots[coalesce_index[key]]
                assert isinstance(slot, tuple)
                slot[2].extend(group)
            else:
                if key is not None:
                    coalesce_index[key] = len(slots)
                slots.append((existing, match_kind, list(group), shared_bkey))

    lines: list[str] = []
    for slot in slots:
        if isinstance(slot, list):
            lines.extend(slot)
        else:
            existing, match_kind, items, bkey = slot
            lines.extend(
                [backref_line(existing, match_kind, items, format_span_list(items), bkey), ""]
            )
    return lines


def render_hunk_or_backref(
    hunk: Mapping[str, Any],
    registry: PrintedHunkRegistry,
    *,
    group: Sequence[Mapping[str, Any]] | None = None,
    spans_label: str | None = None,
    max_bytes: int = DEFAULT_MAX_MD_HUNK_BYTES,
) -> list[str]:
    """Print one diff fence through ``registry``, or emit a truthful back-reference if already seen."""

    items = group if group is not None else (hunk,)
    resolved_spans = format_span(hunk) if spans_label is None else spans_label
    subject = hunk_subject_of(hunk)
    first_bkey = block_key_of(items[0]) if items else None
    shared_bkey = _shared_block_key(items)
    found = registry.lookup(subject, shared_bkey)
    if found is not None:
        existing, match_kind = found
        return [backref_line(existing, match_kind, items, resolved_spans, shared_bkey), ""]
    entry = (
        registry.register(subject, hunk, first_bkey)
        if (subject or first_bkey is not None)
        else None
    )
    return hunk_block(
        hunk,
        tag=None if entry is None else entry.tag,
        spans_label=resolved_spans,
        max_bytes=max_bytes,
    )


def backref_line(
    existing: PrintedHunk,
    match_kind: MatchKind,
    group: Sequence[Mapping[str, Any]],
    spans_label: str,
    block_key: BlockKey | None = None,
) -> str:
    """One concise back-reference naming ``path``, spans, and the exact deduplication relation."""

    path = str(group[0].get("path") or "(none)")
    span_part = f" {spans_label}" if spans_label else ""
    if match_kind == "block":
        detail = f"same unified diff block as [{existing.tag}] above"
    else:
        same_exact_span = all(
            span_pair(hunk.get("baseSpan")) == existing.base_span
            and span_pair(hunk.get("candidateSpan")) == existing.candidate_span
            for hunk in group
        )
        if same_exact_span:
            detail = f"same diff as [{existing.tag}] above"
        elif block_key is not None and block_key == existing.block_key:
            detail = f"same unified diff block as [{existing.tag}] above"
        else:
            detail = f"same changed lines as [{existing.tag}]; full per-span context in JSON"
    return f"- hunk [{existing.tag}] `{path}`{span_part} ({detail})"


def hunk_block(
    hunk: Mapping[str, Any],
    *,
    tag: str | None = None,
    spans_label: str | None = None,
    max_bytes: int = DEFAULT_MAX_MD_HUNK_BYTES,
) -> list[str]:
    """One printed diff block using human-readable ``path`` + span instead of raw SHA-256 hashes."""

    path = str(hunk.get("path") or "(none)")
    span = format_span(hunk) if spans_label is None else spans_label
    tag_part = f" [{tag}]" if tag else ""
    lines = [f"- hunk{tag_part} `{path}` {span}".rstrip()]
    if hunk.get("diffTruncated"):
        lines.append("  - diff text clamped")
    text = str(hunk.get("diffText") or "")
    if not text:
        return [*lines, "", "```text", "(no diff text)", "```", ""]
    location = f"{path} ({span})" if span else path
    preview, clamp_marker = clamp_markdown_diff(text, location, max_bytes=max_bytes)
    lines.extend(["", "```diff", *preview.rstrip("\n").split("\n"), "```"])
    if clamp_marker is not None:
        lines.append(clamp_marker)
    lines.append("")
    return lines


def clamp_markdown_diff(
    text: str, location: str, *, max_bytes: int = DEFAULT_MAX_MD_HUNK_BYTES
) -> tuple[str, str | None]:
    """Clamp a printed Markdown diff preview on whole-line boundaries inside ``max_bytes``."""

    encoded = text.encode("utf-8")
    total_bytes = len(encoded)
    if total_bytes <= max_bytes:
        return text, None
    marker = (
        f"[diff preview clamped at {max_bytes}/{total_bytes} B for {location}; full diff in JSON]"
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


def hunk_subject_of(record: Mapping[str, Any]) -> str:
    value = record.get("hunkSubject") or record.get("subject")
    return "" if value is None else str(value)


def format_span(hunk: Mapping[str, Any]) -> str:
    if "baseSpan" not in hunk and "candidateSpan" not in hunk:
        return ""
    return f"base {format_lines(hunk.get('baseSpan'))} -> candidate {format_lines(hunk.get('candidateSpan'))}"


def format_span_list(group: Sequence[Mapping[str, Any]]) -> str:
    spans = [text for hunk in group if (text := format_span(hunk))]
    if not spans:
        return ""
    head = ", ".join(spans[:_MAX_INLINE_SPANS])
    extra = len(spans) - _MAX_INLINE_SPANS
    return f"{head} (+{extra} more spans)" if extra > 0 else head


def span_pair(value: Any) -> tuple[int, int] | None:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)) and len(value) == 2:
        return int(value[0]), int(value[1])
    return None


def formatted_read_bytes(markdown: str) -> int:
    """Exact UTF-8 byte size including ``NNN: `` line-number prefixes of read tools."""

    raw = len(markdown.encode("utf-8"))
    lines = markdown.count("\n") + (0 if not markdown or markdown.endswith("\n") else 1)
    prefix = sum(len(str(i)) + 2 for i in range(1, lines + 1))
    return raw + prefix


def adaptive_cap_grid(
    floor: int, ceiling: int, *, step: int = _ADAPTIVE_CAP_STEP_BYTES
) -> list[int]:
    """Ordered candidate byte caps from ``floor`` to ``ceiling`` on ``step`` increments."""

    if floor >= ceiling:
        return [ceiling]
    first_step = ((floor // step) + 1) * step
    return [floor, *range(first_step, ceiling, step), ceiling]


def select_adaptive_markdown(
    render_at: Callable[[int], str],
    *,
    ceiling: int = DEFAULT_MAX_MD_HUNK_BYTES,
    floor: int = MIN_ADAPTIVE_MD_HUNK_BYTES,
    target_bytes: int = TARGET_SINGLE_READ_MD_BYTES,
) -> str:
    """Choose the largest non-whole-file hunk cap in ``[floor, ceiling]`` fitting ``target_bytes``.

    Measures :func:`formatted_read_bytes` (raw UTF-8 bytes plus ``NNN: `` line-number prefixes).
    Evaluates ``ceiling`` first (1 render on small/medium bundles), falls back to ``floor`` on
    oversized bundles without ever returning a clamped render larger than ``ceiling``, and uses
    deterministic binary search over :func:`adaptive_cap_grid` when ``target_bytes`` lies between
    the two endpoints.
    """

    effective_floor = min(floor, ceiling)
    caps = adaptive_cap_grid(effective_floor, ceiling)
    ceiling_md = render_at(caps[-1])
    ceiling_size = formatted_read_bytes(ceiling_md)
    if ceiling_size <= target_bytes or len(caps) == 1:
        return ceiling_md
    floor_md = render_at(caps[0])
    floor_size = formatted_read_bytes(floor_md)
    if floor_size > target_bytes:
        return ceiling_md if ceiling_size <= floor_size else floor_md
    lo, hi = 0, len(caps) - 1
    best_md = floor_md
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        candidate_md = render_at(caps[mid])
        if formatted_read_bytes(candidate_md) <= target_bytes:
            best_md = candidate_md
            lo = mid
        else:
            hi = mid
    return best_md


def format_lines(value: Any) -> str:
    pair = span_pair(value)
    return f"{pair[0]},{pair[1]}" if pair is not None else "(none)"
