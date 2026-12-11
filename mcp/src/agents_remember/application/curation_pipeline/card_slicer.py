"""Slice a large card to the narrative and evidence a review actually needs.

The returned text is always composed of verbatim substrings of the card, separated by HTML
comments that say how many unchanged lines were omitted, so a model's ``{find, replace}`` hunks
still apply to the full file on disk. Heading detection delegates to ``rules_overviews.scan_overview``
and ``PURPOSE_HEADINGS`` so fenced code blocks are never misread as section boundaries.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from agents_remember.memory_quality.knowledge_validator.rules_overviews import (
    PURPOSE_HEADINGS,
    scan_overview,
)

_EOF_TAIL_LINES = 8
_NARRATIVE_BYTES = 12_000
_CORE_SECTIONS = frozenset({"governing overview", *(name.lower() for name in PURPOSE_HEADINGS)})


@dataclass(frozen=True, slots=True)
class _Focus:
    ref_nums: frozenset[str]
    line_numbers: frozenset[int]
    source_paths: frozenset[str]
    basenames: frozenset[str]


def build_focused_large_card_view(
    existing_text: str,
    judgment_ref_nums: set[str] | None = None,
    source_paths: set[str] | None = None,
    extra_focus: tuple[Sequence[str], Sequence[int]] = ((), ()),
    retain_evidence_h2s: bool = True,
) -> str | None:
    """Return a focused verbatim view of a card with an ``## Evidence`` section, or ``None``."""

    scan = scan_overview(existing_text)
    evidence_line = _find_evidence_heading_line(scan.headings)
    if evidence_line is None:
        return None
    all_lines = existing_text.splitlines(keepends=True)
    narrative_lines = all_lines[: evidence_line - 1]
    evidence_lines = all_lines[evidence_line - 1 :]
    narrative = "".join(narrative_lines)
    if len(evidence_lines) < 30 and len(narrative.encode("utf-8")) <= _NARRATIVE_BYTES:
        return None
    focus = _build_focus(judgment_ref_nums, source_paths, extra_focus)
    narrative_h2 = [
        (line_num, name)
        for line_num, level, name in scan.headings
        if level == 2 and line_num < evidence_line
    ]
    evidence_h2 = [
        line_num - evidence_line
        for line_num, level, _ in scan.headings
        if level == 2 and line_num >= evidence_line
    ]
    narrative_view = _focus_narrative(narrative_lines, narrative_h2, focus)
    keep = _evidence_keep_indices(
        evidence_lines,
        evidence_h2,
        focus,
        evidence_start_line=evidence_line,
        retain_evidence_h2s=retain_evidence_h2s,
    )
    return narrative_view + _render_evidence(evidence_lines, keep)


def _find_evidence_heading_line(headings: tuple[tuple[int, int, str], ...]) -> int | None:
    for line_num, level, name in headings:
        if level == 2 and name.strip() == "Evidence":
            return line_num
    return None


def _build_focus(
    judgment_ref_nums: set[str] | None,
    source_paths: set[str] | None,
    extra_focus: tuple[Sequence[str], Sequence[int]],
) -> _Focus:
    extra_refs, extra_lines = extra_focus
    paths = {path for path in (source_paths or ()) if path}
    refs = set(judgment_ref_nums or ()) | {str(ref) for ref in extra_refs if str(ref)}
    lines = {int(line) for line in extra_lines if isinstance(line, int) and line >= 1}
    return _Focus(
        ref_nums=frozenset(refs),
        line_numbers=frozenset(lines),
        source_paths=frozenset(paths),
        basenames=frozenset(Path(path).name for path in paths),
    )


def _section_is_relevant(
    section_text: str, title: str, start_line: int, end_line: int, focus: _Focus
) -> bool:
    if title.strip().lower() in _CORE_SECTIONS:
        return True
    if any(start_line <= line <= end_line for line in focus.line_numbers):
        return True
    if any(f"[{number}]" in section_text for number in focus.ref_nums):
        return True
    return any(path in section_text for path in focus.source_paths) or any(
        name in section_text for name in focus.basenames
    )


def _focus_narrative(
    narrative_lines: list[str],
    narrative_h2: list[tuple[int, str]],
    focus: _Focus,
) -> str:
    full_text = "".join(narrative_lines)
    if len(full_text.encode("utf-8")) <= _NARRATIVE_BYTES or not narrative_h2:
        return full_text
    first_h2_idx = narrative_h2[0][0] - 1
    kept = ["".join(narrative_lines[:first_h2_idx])]
    for idx, (line_num, title) in enumerate(narrative_h2):
        start_idx = line_num - 1
        end_idx = (
            narrative_h2[idx + 1][0] - 1 if idx + 1 < len(narrative_h2) else len(narrative_lines)
        )
        section_text = "".join(narrative_lines[start_idx:end_idx])
        if _section_is_relevant(section_text, title, line_num, end_idx, focus):
            kept.append(section_text)
        else:
            header_line = narrative_lines[start_idx].rstrip("\r\n")
            kept.append(
                f"{header_line}\n<!-- ... unrelated narrative section body omitted ... -->\n"
            )
    return "".join(kept)


@dataclass(frozen=True, slots=True)
class _EvidenceContext:
    h2_set: frozenset[int]
    focus: _Focus
    start_line: int
    retain_h2s: bool


def _evidence_keep_indices(
    evidence_lines: Sequence[str],
    h2_indices: list[int],
    focus: _Focus,
    *,
    evidence_start_line: int,
    retain_evidence_h2s: bool,
) -> set[int]:
    count = len(evidence_lines)
    keep = set(range(min(3, count))) | set(range(max(0, count - _EOF_TAIL_LINES), count))
    if not retain_evidence_h2s and h2_indices:
        last = h2_indices[-1]
        keep.update(range(max(0, last - 1), min(count, last + 2)))
    ctx = _EvidenceContext(frozenset(h2_indices), focus, evidence_start_line, retain_evidence_h2s)
    matched_focus = _mark_matching_evidence_lines(evidence_lines, ctx, keep)
    if not retain_evidence_h2s:
        _add_preceding_h2s(h2_indices, matched_focus, count, keep)
    return keep


def _mark_matching_evidence_lines(
    evidence_lines: Sequence[str],
    ctx: _EvidenceContext,
    keep: set[int],
) -> list[int]:
    count = len(evidence_lines)
    matched_focus: list[int] = []
    for position, line in enumerate(evidence_lines):
        is_h2 = ctx.retain_h2s and position in ctx.h2_set
        is_focus = _line_matches_focus(line, ctx.start_line + position, ctx.focus)
        if not (is_h2 or is_focus):
            continue
        if is_focus:
            matched_focus.append(position)
        keep.update(range(max(0, position - 2), min(count, position + 3)))
    return matched_focus


def _add_preceding_h2s(
    h2_indices: list[int], matched_focus: list[int], count: int, keep: set[int]
) -> None:
    for focus_index in matched_focus:
        preceding = [index for index in h2_indices if index <= focus_index]
        if preceding:
            heading = preceding[-1]
            keep.update(range(max(0, heading - 1), min(count, heading + 2)))


def _line_matches_focus(line: str, line_number: int, focus: _Focus) -> bool:
    if line_number in focus.line_numbers:
        return True
    if any(f"[{number}]" in line for number in focus.ref_nums):
        return True
    return any(path in line for path in focus.source_paths) or any(
        name in line for name in focus.basenames
    )


def _render_evidence(evidence_lines: Sequence[str], keep: set[int]) -> str:
    parts: list[str] = []
    previous = -1
    for index in sorted(keep):
        if previous != -1 and index > previous + 1:
            parts.append(
                f"\n<!-- ... {index - previous - 1} unrelated unchanged evidence lines omitted ... -->\n"
            )
        parts.append(evidence_lines[index])
        previous = index
    if previous < len(evidence_lines) - 1:
        parts.append(
            f"\n<!-- ... {len(evidence_lines) - 1 - previous} unrelated unchanged evidence lines omitted ... -->\n"
        )
    return "".join(parts)


__all__ = ["build_focused_large_card_view"]
