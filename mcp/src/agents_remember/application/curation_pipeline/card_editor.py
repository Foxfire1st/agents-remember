"""Apply verbatim card edits under the repository's own table, marker and overview rules.

An edit is a sequence of exact ``{find, replace}`` hunks, or a full markdown write for a new or
small card. Every accepted edit preserves the card's citation markers and structure. The table
shape checks and the overview citation-order checks call the same parsers the memory validator
uses, so this module cannot drift from them: ``tables.tables`` decides what a table is,
``markers.find_markers`` decides what a marker is, and ``rules_overviews.scan_overview`` decides
what a heading is. Card references themselves are never authored here: the canonical route
``citation_fix_converted.converted_citation_fix`` owns ``author_card_references(dry_run=...)``
after the candidate card is written, and Phase 1 calls it through ``citation_fix``.
"""

from __future__ import annotations

import difflib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.memory_quality.knowledge_validator.markers import find_markers
from agents_remember.memory_quality.knowledge_validator.rules_overviews import (
    PURPOSE_HEADINGS,
    scan_overview,
)
from agents_remember.memory_quality.style.document_shape import inline_scan, tables

from .config import TARGETED_CARD_EDIT_THRESHOLD_BYTES


@dataclass(frozen=True)
class TargetedEditHunk:
    """One exact ``{find, replace}`` edit hunk for an existing card."""

    find: str
    replace: str


@dataclass(frozen=True)
class CardEditOutcome:
    """Result of validating and applying a card edit."""

    ok: bool
    changed: bool
    error: str | None = None
    updated_text: str | None = None
    dropped_markers: tuple[str, ...] = ()


def resolve_confined_card_path(memory_root: Path, requested_card_rel: str) -> Path:
    """Confine a card path strictly inside ``memory_root/onboarding/``."""

    rel = requested_card_rel.strip().lstrip("/")
    if not rel or ".." in Path(rel).parts:
        raise ValueError(f"invalid onboarding card path: {requested_card_rel!r}")
    if rel.startswith("onboarding/"):
        rel = rel.removeprefix("onboarding/")
    if not rel.endswith(".md"):
        raise ValueError(f"onboarding card must be a .md file, got: {requested_card_rel!r}")
    onboarding_root = (memory_root / "onboarding").resolve()
    target = (onboarding_root / rel).resolve()
    if not target.is_relative_to(onboarding_root):
        raise ValueError(f"card path escapes onboarding root: {requested_card_rel!r}")
    return target


def requires_targeted_edits(existing_text: str | None) -> bool:
    """Whether an existing card is large enough that only exact hunks may change it."""

    if existing_text is None:
        return False
    return len(existing_text.encode("utf-8")) > TARGETED_CARD_EDIT_THRESHOLD_BYTES


def extract_citation_markers(markdown: str) -> set[str]:
    """Every numbered marker the memory validator would see, as bare number strings."""

    return {marker.number for marker in find_markers(markdown)}


def extract_headings(markdown: str) -> list[str]:
    """Extract fence-aware level 1-3 ATX headings via the canonical overview scanner."""

    return [
        f"{'#' * level} {name}" for _, level, name in scan_overview(markdown).headings if level <= 3
    ]


def apply_targeted_hunks(
    original_text: str,
    hunks: Sequence[TargetedEditHunk],
    *,
    allowed_withdrawn_markers: set[str] | None = None,
) -> CardEditOutcome:
    """Apply exact hunks sequentially and verify markers and structure survive."""

    if not hunks:
        return CardEditOutcome(ok=False, changed=False, error="no edit hunks supplied")
    updated = original_text
    for index, hunk in enumerate(hunks):
        if not hunk.find:
            return CardEditOutcome(
                ok=False, changed=False, error=f"hunk #{index} has empty 'find' text"
            )
        count = updated.count(hunk.find)
        if count == 0:
            return CardEditOutcome(
                ok=False,
                changed=False,
                error=_missing_hunk_message(index, hunk, updated, original_text),
            )
        if count > 1:
            return CardEditOutcome(
                ok=False, changed=False, error=_ambiguous_hunk_message(index, hunk, updated, count)
            )
        updated = updated.replace(hunk.find, hunk.replace, 1)
    return _verify_preserved_structure(
        original_text, updated, allowed_withdrawn_markers=allowed_withdrawn_markers
    )


def apply_full_card_write(
    original_text: str | None,
    new_text: str,
    *,
    allowed_withdrawn_markers: set[str] | None = None,
) -> CardEditOutcome:
    """Validate a full-markdown write, allowed only for new cards or existing cards at most 4 KB."""

    if original_text is not None and requires_targeted_edits(original_text):
        return CardEditOutcome(
            ok=False,
            changed=False,
            error=(
                f"existing card exceeds {TARGETED_CARD_EDIT_THRESHOLD_BYTES} bytes; "
                "full-file rewrite refused -- must use targeted {find, replace} hunks."
            ),
        )
    if not new_text or not new_text.strip():
        return CardEditOutcome(ok=False, changed=False, error="empty card markdown refused")
    normalized = new_text if new_text.endswith("\n") else new_text + "\n"
    if original_text is None:
        return CardEditOutcome(ok=True, changed=True, updated_text=normalized)
    return _verify_preserved_structure(
        original_text, normalized, allowed_withdrawn_markers=allowed_withdrawn_markers
    )


def _closest_card_lines(probe: str, card_lines: list[str]) -> list[str]:
    close = difflib.get_close_matches(probe, card_lines, n=3, cutoff=0.4)
    if not close:
        close = difflib.get_close_matches(probe, card_lines, n=3, cutoff=0.2)
    formatted: list[str] = []
    used: set[int] = set()
    for match in close:
        number = _first_unused_line(card_lines, match, used)
        if number is not None:
            used.add(number)
            formatted.append(f"L{number}: {card_lines[number - 1]}")
    return formatted


def _first_unused_line(card_lines: list[str], target: str, used: set[int]) -> int | None:
    for number, line in enumerate(card_lines, start=1):
        if line == target and number not in used:
            return number
    return None


def _missing_hunk_message(index: int, hunk: TargetedEditHunk, updated: str, original: str) -> str:
    rejected = hunk.find if len(hunk.find) <= 240 else hunk.find[:240] + "...(truncated)"
    non_empty = [line for line in hunk.find.splitlines() if line.strip()]
    probe = max(non_empty, key=lambda line: len(line.strip())) if non_empty else hunk.find
    formatted = _closest_card_lines(probe, updated.splitlines())
    message = f"hunk #{index} 'find' text not found verbatim in card. Rejected find: {rejected!r}."
    if formatted:
        message += (
            " Closest verbatim line(s) in current card: "
            + " | ".join(formatted)
            + ". Copy the EXACT verbatim substring from the closest line(s) above into 'find' (zero paraphrasing)."
        )
    if index > 0 and original.count(hunk.find) > 0:
        message += (
            f" Note: matched original card before hunk(s) #0..#{index - 1}; an earlier hunk overlapped "
            "this region. Merge overlapping hunks into ONE single {find, replace} hunk."
        )
    return message


def _ambiguous_hunk_message(index: int, hunk: TargetedEditHunk, updated: str, count: int) -> str:
    rejected = hunk.find if len(hunk.find) <= 240 else hunk.find[:240] + "...(truncated)"
    card_lines = updated.splitlines()
    snippets: list[str] = []
    position = 0
    while len(snippets) < 3:
        found = updated.find(hunk.find, position)
        if found == -1:
            break
        line_number = updated[:found].count("\n") + 1
        previous = card_lines[line_number - 2] if line_number >= 2 else "<BOF>"
        current = card_lines[line_number - 1] if 1 <= line_number <= len(card_lines) else ""
        end_line = updated[: found + len(hunk.find.rstrip("\r\n"))].count("\n") + 1
        following = card_lines[end_line] if end_line < len(card_lines) else "<EOF>"
        snippets.append(
            f"L{line_number}: prev={previous[:120]!r} | match={current[:120]!r} | next={following[:120]!r}"
        )
        position = found + max(1, len(hunk.find))
    return (
        f"hunk #{index} 'find' text matched {count} locations (must be unique). Rejected find: {rejected!r}. "
        f"Matching location(s): {' || '.join(snippets)}. Include 1-2 surrounding verbatim lines in both "
        "'find' and 'replace' so 'find' matches exactly ONE unique location in the full card."
    )


def _table_lines(markdown: str) -> dict[int, list[str]]:
    """Every line of every GFM table, keyed by zero-based line, with its cell texts."""

    lines = markdown.splitlines()
    unfenced = inline_scan.unfenced_lines(lines)
    found: dict[int, list[str]] = {}
    for header, body in tables.tables(unfenced):
        for row in (header, *body):
            found[row.index] = row.cells
    return found


def _table_markers(markdown: str) -> set[str]:
    """Citation numbers that stand inside a real GFM table row via the canonical marker parser."""

    table_row_lines = {index + 1 for index in _table_lines(markdown)}
    return {marker.number for marker in find_markers(markdown) if marker.line in table_row_lines}


def _is_md_table_separator(line: str) -> bool:
    """Whether ``line`` is a GFM delimiter row."""

    row = tables.rows_of([(0, line)])[0]
    if not row.has_divider or not row.cells:
        return False
    return all(tables.DELIMITER_CELL_PATTERN.match(cell) for cell in row.cells)


def _is_citation_table_header(line: str) -> bool:
    """Whether ``line`` is the ``| Finding | Anchor | Source |`` header row."""

    row = tables.rows_of([(0, line)])[0]
    return [cell.lower() for cell in row.cells[:3]] == ["finding", "anchor", "source"]


def _split_clean_3col_pipe_row(line: str) -> tuple[str, str, str] | None:
    """Return the three cells of a clean citation row, or ``None`` when it is not one."""

    stripped = line.strip()
    if r"\|" in stripped:
        return None
    row = tables.rows_of([(0, stripped)])[0]
    if not row.has_divider or len(row.cells) != 3:
        return None
    finding, anchor, source = (cell.strip() for cell in row.cells)
    if not finding or not source:
        return None
    if any(cell.count("`") % 2 != 0 for cell in (finding, anchor, source)):
        return None
    return finding, anchor, source


def _find_headerless_citation_tables(markdown: str) -> list[tuple[int, str]]:
    """Detect citation-bearing pipe rows that are not part of any GFM table.

    Uses ``tables.tables`` for table membership and ``markers.find_markers`` for marker detection.
    Returns ``(1-based line, stripped line)`` pairs.
    """

    lines = markdown.splitlines()
    unfenced_rows = inline_scan.unfenced_lines(lines)
    unfenced = {index for index, _ in unfenced_rows}
    table_row_indexes = {index for index in _table_lines(markdown) if index in unfenced}
    marker_lines = {marker.line for marker in find_markers(markdown)}
    found: list[tuple[int, str]] = []
    for row in tables.rows_of(unfenced_rows):
        if row.index in table_row_indexes or not row.has_divider or len(row.cells) < 3:
            continue
        if (row.index + 1) not in marker_lines:
            continue
        found.append((row.index + 1, row.line.strip()))
    return found


def _citation_table_end(raw_lines: list[str], index: int, table_rows: dict[int, list[str]]) -> int:
    """The last row of one glued citation table (stops before an adjacent table)."""

    end = index + 1
    while end + 1 in table_rows:
        if end + 2 < len(raw_lines) and _is_md_table_separator(raw_lines[end + 2]):
            break
        end += 1
    return end


def _new_citation_table_spans(
    raw_lines: list[str], original_lines: set[str], table_rows: dict[int, list[str]]
) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    index = 0
    while index + 1 < len(raw_lines):
        if not _starts_citation_table(raw_lines, index, table_rows):
            index += 1
            continue
        end = _citation_table_end(raw_lines, index, table_rows)
        if _table_has_new_line(raw_lines, index, end, original_lines):
            spans.append((index, end))
        index = end + 1
    return spans


def _starts_citation_table(
    raw_lines: list[str], index: int, table_rows: dict[int, list[str]]
) -> bool:
    return (
        index in table_rows
        and _is_citation_table_header(raw_lines[index])
        and _is_md_table_separator(raw_lines[index + 1])
    )


def _table_has_new_line(
    raw_lines: list[str], start: int, end: int, original_lines: set[str]
) -> bool:
    if raw_lines[start].strip() not in original_lines:
        return True
    return any(raw_lines[pos].strip() not in original_lines for pos in range(start + 2, end + 1))


def separate_glued_citation_headers(original_text: str, updated_text: str) -> str:
    """Put blank lines around newly introduced citation-table headers and delimiter rows."""

    raw_lines = updated_text.splitlines()
    if not raw_lines:
        return updated_text
    original_lines = {line.strip() for line in original_text.splitlines() if line.strip()}
    spans = _new_citation_table_spans(raw_lines, original_lines, _table_lines(updated_text))
    if not spans:
        return updated_text
    starts = {start for start, _ in spans}
    ends = {end for _, end in spans}
    out: list[str] = []
    for position, line in enumerate(raw_lines):
        if position in starts and out and out[-1].strip():
            out.append("")
        out.append(line)
        if position in ends and position + 1 < len(raw_lines) and raw_lines[position + 1].strip():
            out.append("")
    trailing = "\n" if updated_text.endswith("\n") else ""
    return "\n".join(out) + trailing


def wrap_newly_headerless_3col_citation_rows(
    original_text: str, updated_text: str
) -> tuple[str, int]:
    """Wrap newly introduced contiguous 3-column headerless citation rows with a header."""

    prepared = _headerless_wrap_context(original_text, updated_text)
    if prepared is None:
        return updated_text, 0
    raw_lines, original_lines, expanded = prepared
    qualifying = _qualifying_wrap_blocks(raw_lines, original_lines, expanded)
    if not qualifying:
        return updated_text, 0
    return _wrap_qualifying_blocks(raw_lines, qualifying, updated_text)


def _group_contiguous_lines(line_numbers: list[int]) -> list[list[int]]:
    blocks: list[list[int]] = []
    for line_number in line_numbers:
        if blocks and line_number == blocks[-1][-1] + 1:
            blocks[-1].append(line_number)
        else:
            blocks.append([line_number])
    return blocks


def _headerless_wrap_context(
    original_text: str, updated_text: str
) -> tuple[list[str], set[str], list[tuple[int, int]]] | None:
    preexisting = {line for _, line in _find_headerless_citation_tables(original_text)}
    original_lines = {line.strip() for line in original_text.splitlines() if line.strip()}
    bad_lines = [
        index
        for index, line in _find_headerless_citation_tables(updated_text)
        if line not in preexisting
    ]
    if not bad_lines:
        return None
    raw_lines = updated_text.splitlines()
    blocks = _group_contiguous_lines(bad_lines)
    expanded = [_expand_wrap_block(raw_lines, original_lines, block) for block in blocks]
    return raw_lines, original_lines, _merge_expanded_blocks(expanded)


def _expand_wrap_block(
    raw_lines: list[str], original_lines: set[str], block: list[int]
) -> tuple[int, int]:
    start = block[0] - 1
    end = block[-1] - 1
    while start > 0:
        previous = raw_lines[start - 1].strip()
        if previous not in original_lines and _split_clean_3col_pipe_row(previous) is not None:
            start -= 1
        else:
            break
    while end + 1 < len(raw_lines):
        following = raw_lines[end + 1].strip()
        if following not in original_lines and _split_clean_3col_pipe_row(following) is not None:
            end += 1
        else:
            break
    return start, end


def _merge_expanded_blocks(expanded: list[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start, end in expanded:
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _qualifying_wrap_blocks(
    raw_lines: list[str], original_lines: set[str], expanded: list[tuple[int, int]]
) -> dict[int, int]:
    qualifying: dict[int, int] = {}
    for start, end in expanded:
        if all(
            raw_lines[position].strip() not in original_lines
            and _split_clean_3col_pipe_row(raw_lines[position].strip()) is not None
            for position in range(start, end + 1)
        ):
            qualifying[start] = end
    return qualifying


def _wrap_qualifying_blocks(
    raw_lines: list[str], qualifying: dict[int, int], updated_text: str
) -> tuple[str, int]:
    out: list[str] = []
    wrapped = 0
    index = 0
    while index < len(raw_lines):
        if index not in qualifying:
            out.append(raw_lines[index])
            index += 1
            continue
        end = qualifying[index]
        if out and out[-1].strip():
            out.append("")
        out.append("| Finding | Anchor | Source |")
        out.append("| --- | --- | --- |")
        out.extend(raw_lines[index : end + 1])
        if end + 1 < len(raw_lines) and raw_lines[end + 1].strip():
            out.append("")
        wrapped += 1
        index = end + 1
    trailing = "\n" if updated_text.endswith("\n") else ""
    return "\n".join(out) + trailing, wrapped


def _headerless_table_error(original_text: str, updated_text: str) -> CardEditOutcome | None:
    preexisting = {line for _, line in _find_headerless_citation_tables(original_text)}
    newly_headerless = [
        (index, line)
        for index, line in _find_headerless_citation_tables(updated_text)
        if line not in preexisting
    ]
    if not newly_headerless:
        return None
    lines = [index for index, _ in newly_headerless]
    previews = " | ".join(f"L{index}: {line[:120]!r}" for index, line in newly_headerless[:2])
    return CardEditOutcome(
        ok=False,
        changed=False,
        error=(
            f"Pipe-delimited citation row(s) at line(s) {lines[:5]} lack a preceding blank line + "
            "`| Finding | Anchor | Source |` + `| --- | --- | --- |` header. "
            f"Offending line(s): {previews}. Include the full 2-line table header with blank lines "
            "above and below the table."
        ),
    )


def _marker_preservation_error(
    original_text: str, updated_text: str, withdrawn: set[str]
) -> CardEditOutcome | None:
    original_markers = extract_citation_markers(original_text)
    new_markers = extract_citation_markers(updated_text)
    dropped = sorted((original_markers - new_markers) - withdrawn, key=int)
    if dropped:
        return CardEditOutcome(
            ok=False,
            changed=False,
            error=(
                "edit unexpectedly dropped existing citation marker(s): "
                f"{[f'[{number}]' for number in dropped]}. Keep them or list them in withdrawn_refs."
            ),
            dropped_markers=tuple(dropped),
        )
    added = new_markers - original_markers
    if not added:
        return None
    bare = sorted(added - _table_markers(updated_text), key=int)
    if not bare:
        return None
    return CardEditOutcome(
        ok=False,
        changed=False,
        error=(
            f"New citation marker(s) {[f'[{number}]' for number in bare]} were written outside a "
            "Markdown citation table. Author new citations as table rows (omitting `[N]` so the "
            "fixer assigns the next number) or omit `[N]`."
        ),
    )


def _verify_preserved_structure(
    original_text: str,
    updated_text: str,
    *,
    allowed_withdrawn_markers: set[str] | None = None,
) -> CardEditOutcome:
    withdrawn = allowed_withdrawn_markers or set()
    updated_text = separate_glued_citation_headers(original_text, updated_text)
    if (headerless_err := _headerless_table_error(original_text, updated_text)) is not None:
        return headerless_err
    if (
        marker_err := _marker_preservation_error(original_text, updated_text, withdrawn)
    ) is not None:
        return marker_err
    original_h1 = [h for h in extract_headings(original_text) if h.startswith("# ")]
    new_h1 = [h for h in extract_headings(updated_text) if h.startswith("# ")]
    if original_h1 and not new_h1:
        return CardEditOutcome(
            ok=False, changed=False, error="edit dropped the card's top-level H1 heading."
        )
    return CardEditOutcome(
        ok=True,
        changed=updated_text != original_text,
        updated_text=updated_text,
    )


def _pre_last_h2_findings(
    lines: list[str], markers: Sequence[Any], last_line: int, last_name: str
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for marker in markers:
        if marker.line >= last_line:
            continue
        preview = lines[marker.line - 1][:160] if 1 <= marker.line <= len(lines) else ""
        findings.append(
            {
                "line": marker.line,
                "field": f"line {marker.line}",
                "message": (
                    f"citation [{marker.number}] stands before the last section '## {last_name}' "
                    "(MIK-R80 rule 7): all citation lines stand together at the overview's end"
                ),
                "preview": preview,
            }
        )
    return findings


def _trailing_region_findings(
    lines: list[str],
    first_tail: int,
    marker_lines: set[int],
    fenced: frozenset[int],
    last_name: str,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    for number in range(first_tail, len(lines) + 1):
        if number in fenced or number in marker_lines or not lines[number - 1].strip():
            continue
        findings.append(
            {
                "line": number,
                "field": f"line {number}",
                "message": (
                    f"line {number} breaks the trailing citation region of '## {last_name}' "
                    "(MIK-R80 rule 7): all citation lines stand together at the overview's end"
                ),
                "preview": lines[number - 1][:160],
            }
        )
    return findings


def check_overview_citations_at_end(markdown: str) -> list[dict[str, Any]]:
    """Check ``R80.7-citations-at-end`` with the validator's own heading and marker parsers."""

    lines = markdown.splitlines()
    scan = scan_overview(markdown)
    level_two = [(number, name) for number, level, name in scan.headings if level == 2]
    if not level_two:
        return []
    last_line, last_name = level_two[-1]
    markers = find_markers(markdown)
    findings = _pre_last_h2_findings(lines, markers, last_line, last_name)
    first = min((marker.line for marker in markers if marker.line > last_line), default=None)
    if first is None:
        return findings
    marker_lines = {marker.line for marker in markers}
    findings.extend(_trailing_region_findings(lines, first, marker_lines, scan.fenced, last_name))
    return findings


def find_last_h2_heading(markdown: str) -> tuple[int, str] | None:
    """Return the last ATX level-2 heading as ``(1-based line, name)``."""

    scan = scan_overview(markdown)
    level_two = [(number, name) for number, level, name in scan.headings if level == 2]
    return level_two[-1] if level_two else None


def relocate_overview_r80_7_citations(markdown: str) -> tuple[str, int]:
    """Relocate overview citation lines deterministically, with no model call.

    Fail-closed: the original text is returned unchanged unless every marker set is preserved
    identically and the relocated candidate carries no remaining finding.
    """

    prepared = _relocation_preconditions(markdown)
    if prepared is None:
        return markdown, 0
    lines, pre_h2 = prepared
    relocated = [lines[number - 1] for number in pre_h2]
    candidate = _relocated_text(lines, pre_h2, relocated)
    moved = len(relocated)
    candidate, moved = _lift_trailing_region_breaks(candidate, moved)
    if moved == 0:
        return markdown, 0
    if extract_citation_markers(candidate) != extract_citation_markers(markdown):
        return markdown, 0
    if check_overview_citations_at_end(candidate):
        return markdown, 0
    return candidate, moved


def _relocation_preconditions(markdown: str) -> tuple[list[str], list[int]] | None:
    if not check_overview_citations_at_end(markdown):
        return None
    last_h2 = find_last_h2_heading(markdown)
    markers = find_markers(markdown)
    if last_h2 is None or not markers:
        return None
    scan = scan_overview(markdown)
    heading_lines = {number for number, _, _ in scan.headings}
    if any(marker.line in heading_lines for marker in markers):
        return None
    pre_h2 = sorted(
        {
            marker.line
            for marker in markers
            if marker.line < last_h2[0] and marker.line not in scan.fenced
        }
    )
    lines = markdown.splitlines()
    if any(lines[number - 1].lstrip().startswith("|") for number in pre_h2):
        return None
    return lines, pre_h2


def _relocated_text(lines: list[str], pre_h2: list[int], relocated: list[str]) -> str:
    remove = set(pre_h2)
    rebuilt = [line for number, line in enumerate(lines, start=1) if number not in remove]
    if relocated:
        while rebuilt and not rebuilt[-1].strip():
            rebuilt.pop()
        if rebuilt and not find_markers(rebuilt[-1]):
            rebuilt.append("")
        rebuilt.extend(relocated)
    return "\n".join(rebuilt) + "\n"


def _safe_trailing_break_lines(
    lines: list[str], first_tail: int, marker_lines: set[int], scan: Any
) -> list[int] | None:
    heading_lines = {heading_line for heading_line, _, _ in scan.headings}
    breaking = [
        number
        for number in range(first_tail, len(lines) + 1)
        if number not in scan.fenced and number not in marker_lines and lines[number - 1].strip()
    ]
    if not breaking:
        return None
    if any(
        number in heading_lines or lines[number - 1].lstrip().startswith("|") for number in breaking
    ):
        return None
    return breaking


def _lift_trailing_region_breaks(markdown: str, moved: int) -> tuple[str, int]:
    """Move prose that breaks the last section's citation region above the citation block."""

    if not check_overview_citations_at_end(markdown):
        return markdown, moved
    last_h2 = find_last_h2_heading(markdown)
    markers = find_markers(markdown)
    if last_h2 is None or not markers:
        return markdown, moved
    first_tail = min((marker.line for marker in markers if marker.line > last_h2[0]), default=None)
    if first_tail is None:
        return markdown, moved
    lines = markdown.splitlines()
    safe = _safe_trailing_break_lines(
        lines, first_tail, {marker.line for marker in markers}, scan_overview(markdown)
    )
    if not safe:
        return markdown, moved
    breaking_set = set(safe)
    lifted = [lines[number - 1] for number in safe]
    before = lines[: first_tail - 1]
    after = [lines[num - 1] for num in range(first_tail, len(lines) + 1) if num not in breaking_set]
    while before and not before[-1].strip():
        before.pop()
    while after and not after[0].strip():
        after.pop(0)
    return "\n".join([*before, "", *lifted, "", *after]) + "\n", moved + len(safe)


__all__ = [
    "PURPOSE_HEADINGS",
    "CardEditOutcome",
    "TargetedEditHunk",
    "apply_full_card_write",
    "apply_targeted_hunks",
    "check_overview_citations_at_end",
    "extract_citation_markers",
    "extract_headings",
    "find_last_h2_heading",
    "relocate_overview_r80_7_citations",
    "requires_targeted_edits",
    "resolve_confined_card_path",
    "separate_glued_citation_headers",
    "wrap_newly_headerless_3col_citation_rows",
]
