"""Whole-card targeted edits, canonical AR structure checks, R80.7 relocation, and heading index."""

from __future__ import annotations

import difflib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.memory_quality.knowledge_validator.markers import find_markers
from agents_remember.memory_quality.knowledge_validator.rules_overviews import (
    PURPOSE_HEADINGS,
    scan_overview,
)
from agents_remember.memory_quality.style.citations import cells as citation_cells
from agents_remember.memory_quality.style.citations import model as citation_model
from agents_remember.memory_quality.style.document_shape import inline_scan, tables

from .config import LARGE_CARD_THRESHOLD_BYTES


@dataclass(frozen=True, slots=True)
class TargetedEditHunk:
    find: str
    replace: str


@dataclass(frozen=True, slots=True)
class CardEditOutcome:
    ok: bool
    changed: bool
    error: str | None = None
    updated_text: str | None = None
    dropped_markers: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class HeadingSection:
    heading: str
    start_line: int
    end_line: int
    marker_numbers: tuple[str, ...]


def resolve_confined_card_path(memory_root: Path, requested_card_rel: str) -> Path:
    rel = requested_card_rel.strip().lstrip("/")
    if not rel or ".." in Path(rel).parts:
        raise ValueError(f"invalid onboarding card path: {requested_card_rel!r}")
    rel = rel.removeprefix("onboarding/")
    if not rel.endswith(".md"):
        raise ValueError(f"onboarding card must be a .md file, got: {requested_card_rel!r}")
    root = (memory_root / "onboarding").resolve()
    target = (root / rel).resolve()
    if not target.is_relative_to(root):
        raise ValueError(f"card path escapes onboarding root: {requested_card_rel!r}")
    return target


def requires_targeted_edits(existing_text: str | None) -> bool:
    return (
        existing_text is not None
        and len(existing_text.encode("utf-8")) > LARGE_CARD_THRESHOLD_BYTES
    )


def extract_citation_markers(markdown: str) -> set[str]:
    return {marker.number for marker in find_markers(markdown)}


def normalize_withdrawn_refs(raw: Any) -> tuple[set[str], list[str]]:
    """Normalize ``withdrawn_refs`` via AR's canonical ``find_markers`` extractor.

    Accepts bare numbers (``"17"``, ``17``) or bracketed markers (``"[17]"``), returning
    ``(normalized_numbers, bracketed_inputs)`` so callers can log bracket-strip normalizations.
    """
    normalized: set[str] = set()
    bracketed: list[str] = []
    for item in raw or ():
        text = str(item).strip()
        if not text:
            continue
        if text.isdigit():
            normalized.add(text)
            continue
        found = [m.number for m in find_markers(text) if m.valid]
        if len(found) == 1 and f"[{found[0]}]" == text:
            normalized.add(found[0])
            bracketed.append(text)
        else:
            normalized.add(text)
    return normalized, bracketed


def extract_headings(markdown: str) -> list[str]:
    return [f"{'#' * lvl} {name}" for _, lvl, name in scan_overview(markdown).headings if lvl <= 3]


def index_heading_sections(markdown: str) -> list[HeadingSection]:
    lines = markdown.splitlines()
    if not lines:
        return []
    h2s = [(num, name) for num, lvl, name in scan_overview(markdown).headings if lvl == 2]
    markers = find_markers(markdown)
    if not h2s:
        return [
            HeadingSection(
                "<card>", 1, len(lines), tuple(sorted({m.number for m in markers}, key=int))
            )
        ]
    sections: list[HeadingSection] = []
    for idx, (start, name) in enumerate(h2s):
        end = h2s[idx + 1][0] - 1 if idx + 1 < len(h2s) else len(lines)
        nums = tuple(sorted({m.number for m in markers if start <= m.line <= end}, key=int))
        sections.append(HeadingSection(f"## {name}", start, end, nums))
    return sections


def apply_targeted_hunks(
    original_text: str,
    hunks: Sequence[TargetedEditHunk],
    *,
    allowed_withdrawn_markers: set[str] | None = None,
    code_root: Path | None = None,
) -> CardEditOutcome:
    if not hunks:
        return CardEditOutcome(False, False, error="no edit hunks supplied")
    updated = original_text
    for idx, hunk in enumerate(hunks):
        if not hunk.find:
            return CardEditOutcome(False, False, error=f"hunk #{idx} has empty 'find' text")
        count = updated.count(hunk.find)
        if count == 0:
            return CardEditOutcome(
                False, False, error=_missing_hunk_message(idx, hunk, updated, original_text)
            )
        if count > 1:
            return CardEditOutcome(
                False,
                False,
                error=f"hunk #{idx} matched {count} locations; add 1-2 surrounding lines.",
            )
        updated = updated.replace(hunk.find, hunk.replace, 1)
    return verify_preserved_structure(
        original_text,
        updated,
        allowed_withdrawn_markers=allowed_withdrawn_markers,
        code_root=code_root,
    )


def apply_full_card_write(
    original_text: str | None,
    new_text: str,
    *,
    allowed_withdrawn_markers: set[str] | None = None,
    code_root: Path | None = None,
) -> CardEditOutcome:
    if original_text is not None and requires_targeted_edits(original_text):
        return CardEditOutcome(
            False,
            False,
            error=f"existing card exceeds {LARGE_CARD_THRESHOLD_BYTES} bytes; use targeted hunks.",
        )
    if not new_text or not new_text.strip():
        return CardEditOutcome(False, False, error="empty card markdown refused")
    normalized = new_text if new_text.endswith("\n") else new_text + "\n"
    if original_text is None:
        if err := _check_duplicate_reauthored_refs(normalized):
            return err
        if err := _check_citation_table_sources(normalized, code_root):
            return err
        return CardEditOutcome(True, True, updated_text=normalized)
    return verify_preserved_structure(
        original_text,
        normalized,
        allowed_withdrawn_markers=allowed_withdrawn_markers,
        code_root=code_root,
    )


def _window_match_score(probe: str, line: str) -> tuple[float, difflib.Match]:
    """Score one card line against ``probe`` via longest match + local aligned window ratio."""
    empty = difflib.Match(0, 0, 0)
    if not probe or not line:
        return (0.0, empty)
    match = difflib.SequenceMatcher(None, probe, line, autojunk=False).find_longest_match(
        0, len(probe), 0, len(line)
    )
    if match.size == 0:
        return (0.0, match)
    win_start = max(0, match.b - match.a)
    win_end = min(len(line), win_start + len(probe))
    win_ratio = difflib.SequenceMatcher(
        None, probe, line[win_start:win_end], autojunk=False
    ).ratio()
    return (max(win_ratio, match.size / len(probe)), match)


def _mismatch_pointer(probe: str, aligned: str) -> str:
    for idx, (pc, ac) in enumerate(zip(probe, aligned, strict=False)):
        if pc != ac:
            return f"differs at offset {idx}: find={pc!r} vs card={ac!r}"
    if len(probe) > len(aligned):
        return f"extra trailing in find at offset {len(aligned)}: {probe[len(aligned) : len(aligned) + 12]!r}"
    return f"card continues at offset {len(probe)}: {aligned[len(probe) : len(probe) + 12]!r}"


def _format_close_candidate(line_no: int, line: str, probe: str, match: difflib.Match) -> str:
    win_start = max(0, match.b - match.a)
    win_end = min(len(line), win_start + max(len(probe), match.size))
    pad_start = max(0, win_start - 20)
    pad_end = min(len(line), win_end + 20)
    excerpt = ("..." if pad_start > 0 else "") + line[pad_start:pad_end]
    if pad_end < len(line):
        excerpt += "..."
    aligned = line[win_start:win_end]
    return f"L{line_no}: {excerpt!r} ({_mismatch_pointer(probe, aligned)})"


def _top_close_hunk_candidates(probe: str, card_lines: Sequence[str]) -> list[str]:
    scored: list[tuple[float, int, str, difflib.Match]] = []
    for line_no, line in enumerate(card_lines, start=1):
        score, match = _window_match_score(probe, line)
        if score >= 0.4:
            scored.append((score, line_no, line, match))
    if not scored:
        for line_no, line in enumerate(card_lines, start=1):
            score, match = _window_match_score(probe, line)
            if score >= 0.25:
                scored.append((score, line_no, line, match))
    scored.sort(key=lambda row: (-row[0], row[1]))
    return [
        _format_close_candidate(line_no, line, probe, match)
        for _score, line_no, line, match in scored[:2]
    ]


def _missing_hunk_message(idx: int, hunk: TargetedEditHunk, updated: str, original: str) -> str:
    rejected = hunk.find if len(hunk.find) <= 200 else hunk.find[:200] + "..."
    non_empty = [line for line in hunk.find.splitlines() if line.strip()]
    probe = max(non_empty, key=lambda s: len(s.strip())) if non_empty else hunk.find
    close = _top_close_hunk_candidates(probe, updated.splitlines())
    msg = f"hunk #{idx} 'find' not found verbatim: {rejected!r}."
    if close:
        msg += " Closest: " + " | ".join(close)
    if idx > 0 and original.count(hunk.find) > 0:
        msg += " Note: overlapped an earlier hunk; merge overlapping hunks."
    if len(original.encode("utf-8")) <= LARGE_CARD_THRESHOLD_BYTES:
        msg += " For cards <= 40 KB you may return full_markdown instead of targeted_hunks."
    return msg


def _table_lines(markdown: str) -> dict[int, list[str]]:
    unfenced = inline_scan.unfenced_lines(markdown.splitlines())
    return {
        row.index: row.cells for header, body in tables.tables(unfenced) for row in (header, *body)
    }


def _is_md_sep(line: str) -> bool:
    row = tables.rows_of([(0, line)])[0]
    return bool(
        row.has_divider
        and row.cells
        and all(tables.DELIMITER_CELL_PATTERN.match(c) for c in row.cells)
    )


def _is_cit_header(line: str) -> bool:
    return [c.lower() for c in tables.rows_of([(0, line)])[0].cells[:3]] == [
        "finding",
        "anchor",
        "source",
    ]


def _is_clean_3col(line: str) -> bool:
    s = line.strip()
    if r"\|" in s:
        return False
    row = tables.rows_of([(0, s)])[0]
    if not row.has_divider or len(row.cells) != 3:
        return False
    f, a, src = (c.strip() for c in row.cells)
    return bool(f and src and all(c.count("`") % 2 == 0 for c in (f, a, src)))


def _find_headerless_citation_tables(markdown: str) -> list[tuple[int, str]]:
    unfenced = inline_scan.unfenced_lines(markdown.splitlines())
    table_idx = set(_table_lines(markdown))
    marker_lines = {m.line for m in find_markers(markdown)}
    return [
        (row.index + 1, row.line.strip())
        for row in tables.rows_of(unfenced)
        if row.index not in table_idx
        and row.has_divider
        and len(row.cells) >= 3
        and (row.index + 1) in marker_lines
    ]


def separate_glued_citation_headers(original_text: str, updated_text: str) -> str:
    raw = updated_text.splitlines()
    if not raw:
        return updated_text
    orig = {line.strip() for line in original_text.splitlines() if line.strip()}
    starts, ends = _new_citation_spans(raw, orig, _table_lines(updated_text))
    if not starts:
        return updated_text
    out: list[str] = []
    for pos, line in enumerate(raw):
        if pos in starts and out and out[-1].strip():
            out.append("")
        out.append(line)
        if pos in ends and pos + 1 < len(raw) and raw[pos + 1].strip():
            out.append("")
    return "\n".join(out) + ("\n" if updated_text.endswith("\n") else "")


def _new_citation_spans(
    raw: list[str], orig: set[str], tbl: dict[int, list[str]]
) -> tuple[set[int], set[int]]:
    starts: set[int] = set()
    ends: set[int] = set()
    idx = 0
    while idx + 1 < len(raw):
        if idx in tbl and _is_cit_header(raw[idx]) and _is_md_sep(raw[idx + 1]):
            end = idx + 1
            while end + 1 in tbl and not (end + 2 < len(raw) and _is_md_sep(raw[end + 2])):
                end += 1
            if raw[idx].strip() not in orig or any(
                raw[p].strip() not in orig for p in range(idx + 2, end + 1)
            ):
                starts.add(idx)
                ends.add(end)
            idx = end + 1
        else:
            idx += 1
    return starts, ends


def wrap_newly_headerless_3col_citation_rows(
    original_text: str, updated_text: str
) -> tuple[str, int]:
    preexisting = {line for _, line in _find_headerless_citation_tables(original_text)}
    orig = {line.strip() for line in original_text.splitlines() if line.strip()}
    bad = [
        n for n, line in _find_headerless_citation_tables(updated_text) if line not in preexisting
    ]
    if not bad:
        return updated_text, 0
    raw = updated_text.splitlines()
    qualifying = _expand_wrap_blocks(raw, orig, _group_contiguous(bad))
    if not qualifying:
        return updated_text, 0
    return _emit_wrapped_blocks(raw, qualifying, updated_text)


def _group_contiguous(nums: list[int]) -> list[list[int]]:
    blocks: list[list[int]] = []
    for n in nums:
        if blocks and n == blocks[-1][-1] + 1:
            blocks[-1].append(n)
        else:
            blocks.append([n])
    return blocks


def _expand_wrap_blocks(raw: list[str], orig: set[str], blocks: list[list[int]]) -> dict[int, int]:
    qualifying: dict[int, int] = {}
    for block in blocks:
        start, end = block[0] - 1, block[-1] - 1
        while start > 0 and raw[start - 1].strip() not in orig and _is_clean_3col(raw[start - 1]):
            start -= 1
        while (
            end + 1 < len(raw) and raw[end + 1].strip() not in orig and _is_clean_3col(raw[end + 1])
        ):
            end += 1
        if all(
            raw[p].strip() not in orig and _is_clean_3col(raw[p]) for p in range(start, end + 1)
        ):
            qualifying[start] = max(qualifying.get(start, end), end)
    return qualifying


def _emit_wrapped_blocks(
    raw: list[str], qualifying: dict[int, int], updated: str
) -> tuple[str, int]:
    out: list[str] = []
    wrapped, idx = 0, 0
    while idx < len(raw):
        if idx not in qualifying:
            out.append(raw[idx])
            idx += 1
            continue
        end = qualifying[idx]
        if out and out[-1].strip():
            out.append("")
        out.extend(("| Finding | Anchor | Source |", "| --- | --- | --- |", *raw[idx : end + 1]))
        if end + 1 < len(raw) and raw[end + 1].strip():
            out.append("")
        wrapped += 1
        idx = end + 1
    return "\n".join(out) + ("\n" if updated.endswith("\n") else ""), wrapped


def verify_preserved_structure(
    original_text: str,
    updated_text: str,
    *,
    allowed_withdrawn_markers: set[str] | None = None,
    code_root: Path | None = None,
) -> CardEditOutcome:
    updated_text = separate_glued_citation_headers(original_text, updated_text)
    preexisting = {line for _, line in _find_headerless_citation_tables(original_text)}
    bad = [
        n for n, line in _find_headerless_citation_tables(updated_text) if line not in preexisting
    ]
    if bad:
        return CardEditOutcome(
            False,
            False,
            error=f"Pipe-delimited citation row(s) at line(s) {bad[:5]} lack a blank line + citation table header.",
        )
    marker_err = _check_markers(original_text, updated_text, allowed_withdrawn_markers or set())
    if marker_err is not None:
        return marker_err
    dup_err = _check_duplicate_reauthored_refs(updated_text)
    if dup_err is not None:
        return dup_err
    src_err = _check_citation_table_sources(updated_text, code_root)
    if src_err is not None:
        return src_err
    if any(h.startswith("# ") for h in extract_headings(original_text)) and not any(
        h.startswith("# ") for h in extract_headings(updated_text)
    ):
        return CardEditOutcome(False, False, error="edit dropped the card's top-level H1 heading.")
    return CardEditOutcome(True, updated_text != original_text, updated_text=updated_text)


_TABLE_NAMED_REF_RE = re.compile(r"\[([1-9][0-9]*)\]\s*$")
_SOURCE_SCHEME_PREFIX_RE = re.compile(r"^(?:code|memory|task|file):", re.IGNORECASE)


def _validate_one_source_token(token: str, line_no: int, code_root: Path | None) -> str | None:
    if _SOURCE_SCHEME_PREFIX_RE.match(token):
        return (
            f"line {line_no} citation table Source {token!r} carries a disallowed scheme prefix; "
            "use a bare repo-relative path (e.g. 'mcp/tests/foo.py' or 'mcp/tests/foo.py:10-20')"
        )
    if "://" in token and not any(ch.isspace() for ch in token):
        return None
    local = citation_model.local_path(token)
    if local is None:
        return (
            f"line {line_no} citation table Source {token!r} is not a valid repo-relative path "
            "(use bare repo-relative path or 'path:start-end')"
        )
    if code_root is not None and not (code_root / local).is_file():
        return (
            f"line {line_no} citation table Source {token!r} does not exist in code tree "
            f"(checked {local!r})"
        )
    return None


def _validate_citation_row_source(
    line_no: int, anchor_cell: str, source_cell: str, code_root: Path | None
) -> str | None:
    if all(
        c.strip("`").strip().lower() in citation_model.NO_CITATION_MARKERS
        for c in (anchor_cell, source_cell)
    ):
        return None
    raw_tokens = [tok.strip().strip("`").strip() for tok in source_cell.split(";") if tok.strip()]
    for tok in raw_tokens:
        if _SOURCE_SCHEME_PREFIX_RE.match(tok):
            return _validate_one_source_token(tok, line_no, code_root)
    claim = citation_cells.parse_row(line_no, anchor_cell, source_cell)
    if not claim.citations and not claim.malformed:
        return (
            f"line {line_no} citation table row has empty/unresolvable Source {source_cell!r}; "
            "supply a bare repo-relative path"
        )
    for cit in claim.citations:
        if err := _validate_one_source_token(cit.path, line_no, code_root):
            return err
    for seg in claim.malformed:
        if err := _validate_one_source_token(seg, line_no, code_root):
            return err
    return None


def _check_citation_table_sources(markdown: str, code_root: Path | None) -> CardEditOutcome | None:
    """Validate every Source cell in 3-column Finding|Anchor|Source tables via AR's parser."""
    unfenced = inline_scan.unfenced_lines(markdown.splitlines())
    for header, body in tables.tables(unfenced):
        if [c.strip().lower() for c in header.cells[:3]] != ["finding", "anchor", "source"]:
            continue
        for row in body:
            if len(row.cells) < 3:
                continue
            err = _validate_citation_row_source(
                row.index + 1, row.cells[1].strip(), row.cells[2].strip(), code_root
            )
            if err is not None:
                return CardEditOutcome(False, False, error=err)
    return None


def _check_duplicate_reauthored_refs(markdown: str) -> CardEditOutcome | None:
    """Reject two citation-table rows re-authoring the same ``[N]`` (mirrors AR card_authoring)."""
    unfenced = inline_scan.unfenced_lines(markdown.splitlines())
    seen_row_by_ref: dict[str, int] = {}
    for header, body in tables.tables(unfenced):
        if [c.strip().lower() for c in header.cells[:3]] != ["finding", "anchor", "source"]:
            continue
        for row in body:
            if not row.cells:
                continue
            match = _TABLE_NAMED_REF_RE.search(row.cells[0].strip())
            if match is None:
                continue
            ref_num = match.group(1)
            line_no = row.index + 1
            if ref_num in seen_row_by_ref:
                first_line = seen_row_by_ref[ref_num]
                return CardEditOutcome(
                    False,
                    False,
                    error=(
                        f"lines {first_line} and {line_no} both re-author reference [{ref_num}] "
                        "in a citation table: keep one row with [N], or omit [N] on the second "
                        "row so AR mints a new reference"
                    ),
                )
            seen_row_by_ref[ref_num] = line_no
    return None


def _check_markers(
    original_text: str, updated_text: str, withdrawn: set[str]
) -> CardEditOutcome | None:
    orig, new = extract_citation_markers(original_text), extract_citation_markers(updated_text)
    dropped = sorted((orig - new) - withdrawn, key=int)
    if dropped:
        return CardEditOutcome(
            False,
            False,
            error=(
                f"edit dropped citation marker(s) {[f'[{n}]' for n in dropped]}. "
                "Either keep `[N]` at the end of the `Finding` cell in its 3-column "
                "`| Finding | Anchor | Source |` table row to re-cite it, OR remove `[N]` "
                'from the card text AND list its bare number (e.g. `"17"`) in `withdrawn_refs` '
                "(never leave `[N]` in the card text when withdrawing it)."
            ),
            dropped_markers=tuple(dropped),
        )
    table_lines = {idx + 1 for idx in _table_lines(updated_text)}
    table_markers = {m.number for m in find_markers(updated_text) if m.line in table_lines}
    bare = sorted((new - orig) - table_markers, key=int)
    if bare:
        return CardEditOutcome(
            False,
            False,
            error=f"New citation marker(s) {[f'[{n}]' for n in bare]} written outside a citation table.",
        )
    return None


def check_overview_citations_at_end(markdown: str) -> list[dict[str, Any]]:
    lines, scan = markdown.splitlines(), scan_overview(markdown)
    level_two = [(n, name) for n, lvl, name in scan.headings if lvl == 2]
    if not level_two:
        return []
    last_line, last_name = level_two[-1]
    markers = find_markers(markdown)
    findings = [
        {
            "line": m.line,
            "field": f"line {m.line}",
            "message": f"citation [{m.number}] before '## {last_name}' (MIK-R80 rule 7)",
        }
        for m in markers
        if m.line < last_line
    ]
    first_tail = min((m.line for m in markers if m.line > last_line), default=None)
    if first_tail is None:
        return findings
    m_lines = {m.line for m in markers}
    findings.extend(
        {
            "line": n,
            "field": f"line {n}",
            "message": f"line {n} breaks trailing citation region of '## {last_name}'",
        }
        for n in range(first_tail, len(lines) + 1)
        if n not in scan.fenced and n not in m_lines and lines[n - 1].strip()
    )
    return findings


def relocate_overview_r80_7_citations(markdown: str) -> tuple[str, int]:
    prep = _prep_r80_7(markdown)
    if prep is None:
        return markdown, 0
    lines, pre_h2 = prep
    rebuilt = [line for n, line in enumerate(lines, start=1) if n not in set(pre_h2)]
    relocated = [lines[n - 1] for n in pre_h2]
    if relocated:
        while rebuilt and not rebuilt[-1].strip():
            rebuilt.pop()
        if rebuilt and not find_markers(rebuilt[-1]):
            rebuilt.append("")
        rebuilt.extend(relocated)
    candidate, moved = _lift_trailing_breaks("\n".join(rebuilt) + "\n", len(relocated))
    if (
        moved == 0
        or extract_citation_markers(candidate) != extract_citation_markers(markdown)
        or check_overview_citations_at_end(candidate)
    ):
        return markdown, 0
    return candidate, moved


def _prep_r80_7(markdown: str) -> tuple[list[str], list[int]] | None:
    if not check_overview_citations_at_end(markdown):
        return None
    scan = scan_overview(markdown)
    h2s, markers = [(n, name) for n, lvl, name in scan.headings if lvl == 2], find_markers(markdown)
    if not h2s or not markers or any(m.line in {n for n, _, _ in scan.headings} for m in markers):
        return None
    lines = markdown.splitlines()
    pre = sorted({m.line for m in markers if m.line < h2s[-1][0] and m.line not in scan.fenced})
    return None if any(lines[n - 1].lstrip().startswith("|") for n in pre) else (lines, pre)


def _lift_trailing_breaks(markdown: str, moved: int) -> tuple[str, int]:
    if not check_overview_citations_at_end(markdown):
        return markdown, moved
    scan = scan_overview(markdown)
    h2s = [(n, name) for n, lvl, name in scan.headings if lvl == 2]
    markers = find_markers(markdown)
    first = min((m.line for m in markers if h2s and m.line > h2s[-1][0]), default=None)
    if first is None:
        return markdown, moved
    lines = markdown.splitlines()
    brk = _trailing_break_lines(lines, first, {m.line for m in markers}, scan)
    if not brk:
        return markdown, moved
    before = _trim_blanks(lines[: first - 1], trailing=True)
    lifted = [lines[n - 1] for n in brk]
    after = _trim_blanks(
        [lines[n - 1] for n in range(first, len(lines) + 1) if n not in set(brk)], trailing=False
    )
    return "\n".join([*before, "", *lifted, "", *after]) + "\n", moved + len(brk)


def _trailing_break_lines(lines: list[str], first: int, m_lines: set[int], scan: Any) -> list[int]:
    h_lines = {n for n, _, _ in scan.headings}
    brk = [
        n
        for n in range(first, len(lines) + 1)
        if n not in scan.fenced and n not in m_lines and lines[n - 1].strip()
    ]
    return [] if any(n in h_lines or lines[n - 1].lstrip().startswith("|") for n in brk) else brk


def _trim_blanks(lines: list[str], *, trailing: bool) -> list[str]:
    out = list(lines)
    idx = -1 if trailing else 0
    while out and not out[idx].strip():
        out.pop(idx)
    return out


__all__ = [
    "PURPOSE_HEADINGS",
    "CardEditOutcome",
    "HeadingSection",
    "TargetedEditHunk",
    "apply_full_card_write",
    "apply_targeted_hunks",
    "check_overview_citations_at_end",
    "extract_citation_markers",
    "extract_headings",
    "index_heading_sections",
    "relocate_overview_r80_7_citations",
    "requires_targeted_edits",
    "resolve_confined_card_path",
    "separate_glued_citation_headers",
    "verify_preserved_structure",
    "wrap_newly_headerless_3col_citation_rows",
]
