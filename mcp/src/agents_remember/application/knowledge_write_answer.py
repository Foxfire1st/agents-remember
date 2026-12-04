"""The ``knowledge_write`` answer built from one write report.

The answer holds the writer's outcome, its counts by kind, the problems, violations and notes the
caller acts on -- each cut to the answer's list bound with a flag saying so -- and the location of
the whole report, which is a file. A note is something the write took but wants the caller to know,
such as a revised rule that still has no title. Nothing here decides anything: it
shapes the report's own document for the wire.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agents_remember.application.role_capsules.refusal_references import with_refusal_reference
from agents_remember.application.tool_inline_summaries import (
    WRITE_COMBINED_INLINE_MESSAGE_MAX_CHARS,
    WRITE_COMBINED_SAMPLE_MESSAGE_MAX_CHARS,
    WRITE_INLINE_MESSAGE_MAX_CHARS,
    WRITE_RECORDS_SUMMARY_MAX,
    WRITE_SAMPLE_MESSAGE_MAX_CHARS,
    compact_write_notes,
    shorten_inline,
    summarize_write_evidence,
    summarize_write_problems,
    summarize_write_records,
    summarize_write_violations,
)
from agents_remember.models.tools.tool_answer import (
    ENVELOPE_STRIPPED_FIELDS,
    TOOL_ANSWER_LIST_MAX,
)

COMPACT_WRITE_LIST_MAX = 3


def _cut(values: list[Any], limit: int = TOOL_ANSWER_LIST_MAX) -> tuple[list[Any], bool]:
    return values[:limit], len(values) > limit


def _shorten_problem_row(row: Any, *, max_chars: int = WRITE_INLINE_MESSAGE_MAX_CHARS) -> Any:
    if not isinstance(row, Mapping):
        return row
    message = row.get("message")
    if isinstance(message, str) and len(message) > max_chars:
        return {**row, "message": shorten_inline(message, max_chars)}
    return dict(row)


def _attach_outcome_summaries(document: Mapping[str, Any], result: dict[str, Any]) -> None:
    if document["state"] not in ("planned", "written"):
        return
    records_summary, records_cut = summarize_write_records(document.get("records") or ())
    if records_summary:
        result["recordsSummary"] = records_summary
        if records_cut:
            result["recordsSummaryTruncated"] = True
    evidence_summary = summarize_write_evidence(document.get("evidence") or ())
    if evidence_summary is not None:
        result["evidenceSummary"] = evidence_summary


def _attach_write_summaries(
    document: Mapping[str, Any],
    result: dict[str, Any],
    all_problems: list[dict[str, Any]],
    all_violations: list[Any],
    *,
    violations_cut: bool,
) -> None:
    _attach_outcome_summaries(document, result)
    if all_problems:
        result["problemCount"] = len(all_problems)
        has_outcome_summary = "recordsSummary" in result or "evidenceSummary" in result
        sample_max = (
            WRITE_COMBINED_SAMPLE_MESSAGE_MAX_CHARS
            if all_violations or has_outcome_summary
            else WRITE_SAMPLE_MESSAGE_MAX_CHARS
        )
        by_field, by_field_cut = summarize_write_problems(all_problems, sample_max_chars=sample_max)
        if by_field:
            result["problemsByField"] = by_field
            if by_field_cut:
                result["problemsByFieldTruncated"] = True
    if all_violations:
        by_rule, by_rule_cut = summarize_write_violations(all_violations)
        if by_rule:
            result["violationsByRule"] = by_rule
            if by_rule_cut:
                result["violationsByRuleTruncated"] = True
    if violations_cut:
        result["violationCount"] = len(all_violations)


def write_answer(
    document: dict[str, Any], report_path: str | None, report_error: str | None
) -> dict[str, Any]:
    """The answer for a write report's ``document`` and where the whole report landed."""

    all_problems = [
        {"where": one["where"], "message": one["message"]} for one in document["problems"]
    ]
    problems, problems_cut = _cut(all_problems)
    all_violations = list(document["violations"])
    violations, violations_cut = _cut(all_violations)
    notes, notes_cut = _cut(list(document["notes"]))
    if document["state"] == "refused":
        pointer = with_refusal_reference("", "knowledge-write-refused")
        if pointer and pointer not in notes:
            notes = [*notes, pointer]
    result: dict[str, Any] = {
        "ok": True,
        "operation": "knowledge_write",
        "state": document["state"],
        "owner": document["owner"],
        "memoryRoot": document["memoryRoot"],
        "codeTree": document["codeTree"],
        "authorization": document["authorization"],
        "counts": {
            "records": len(document["records"]),
            "entries": len(document["entries"]),
            "historyRows": len(document["historyRows"]),
            "evidence": len(document["evidence"]),
            "carried": len(document["carried"]),
            "requirementEndpoints": len(document["requirementEndpoints"]),
        },
        "problems": problems,
        "problemsTruncated": problems_cut,
        "violations": violations,
        "violationsTruncated": violations_cut,
        "notes": notes,
        "notesTruncated": notes_cut,
        "provisionalIds": document["provisionalIds"],
        "plannedBeforeRefusal": document["plannedBeforeRefusal"],
        "written": document["written"],
        "removed": document["removed"],
        "reportPath": report_path,
        "reportError": report_error,
    }
    _attach_write_summaries(
        document, result, all_problems, all_violations, violations_cut=violations_cut
    )
    return result


def _shorten_problems_by_field(by_field: Mapping[str, Any], *, max_chars: int) -> dict[str, Any]:
    compacted: dict[str, Any] = {}
    for key, value in by_field.items():
        if isinstance(value, Mapping):
            sample = value.get("sampleMessage")
            if isinstance(sample, str) and len(sample) > max_chars:
                compacted[key] = {**value, "sampleMessage": shorten_inline(sample, max_chars)}
            else:
                compacted[key] = dict(value)
        else:
            compacted[key] = value
    return compacted


def _compact_problems(
    full: Mapping[str, Any],
    answer: dict[str, Any],
    *,
    msg_limit: int,
    sample_limit: int,
) -> None:
    problems = answer.get("problems")
    if not isinstance(problems, list):
        return
    raw_problem_count = full.get("problemCount")
    total_problems = (
        raw_problem_count
        if isinstance(raw_problem_count, int) and not isinstance(raw_problem_count, bool)
        else len(problems)
    )
    if problems and "problemsByField" not in answer:
        by_field, by_field_cut = summarize_write_problems(problems, sample_max_chars=sample_limit)
        if by_field:
            answer["problemsByField"] = by_field
            if by_field_cut:
                answer["problemsByFieldTruncated"] = True
    elif isinstance(answer.get("problemsByField"), Mapping):
        answer["problemsByField"] = _shorten_problems_by_field(
            answer["problemsByField"], max_chars=sample_limit
        )
    if problems:
        answer["problemCount"] = total_problems
    if len(problems) > COMPACT_WRITE_LIST_MAX or full.get("problemsTruncated") is True:
        answer["problems"] = [
            _shorten_problem_row(row, max_chars=msg_limit)
            for row in problems[:COMPACT_WRITE_LIST_MAX]
        ]
        answer["problemsTruncated"] = True
        answer["problemCount"] = total_problems
    else:
        answer["problems"] = [_shorten_problem_row(row, max_chars=msg_limit) for row in problems]


def _compact_violations(full: Mapping[str, Any], answer: dict[str, Any], *, msg_limit: int) -> None:
    violations = answer.get("violations")
    if not isinstance(violations, list):
        return
    raw_violation_count = full.get("violationCount")
    total_violations = (
        raw_violation_count
        if isinstance(raw_violation_count, int) and not isinstance(raw_violation_count, bool)
        else len(violations)
    )
    if violations and "violationsByRule" not in answer:
        by_rule, by_rule_cut = summarize_write_violations(violations)
        if by_rule:
            answer["violationsByRule"] = by_rule
            if by_rule_cut:
                answer["violationsByRuleTruncated"] = True
    if len(violations) > COMPACT_WRITE_LIST_MAX or full.get("violationsTruncated") is True:
        answer["violations"] = [
            _shorten_problem_row(row, max_chars=msg_limit)
            for row in violations[:COMPACT_WRITE_LIST_MAX]
        ]
        answer["violationsTruncated"] = True
        answer["violationCount"] = total_violations
    else:
        answer["violations"] = [
            _shorten_problem_row(row, max_chars=msg_limit) for row in violations
        ]


def compact_write_answer(full: Mapping[str, Any]) -> dict[str, Any]:
    """Project one write payload into its compact inline answer without mutating ``full``."""

    answer = {
        key: value
        for key, value in full.items()
        if key not in ENVELOPE_STRIPPED_FIELDS and value is not None
    }
    has_problems = bool(answer.get("problems"))
    has_violations = bool(answer.get("violations"))
    has_outcome_summary = bool(answer.get("recordsSummary")) or bool(answer.get("evidenceSummary"))
    tight = (has_problems and has_violations) or (
        has_outcome_summary and (has_problems or has_violations)
    )
    msg_limit = WRITE_COMBINED_INLINE_MESSAGE_MAX_CHARS if tight else WRITE_INLINE_MESSAGE_MAX_CHARS
    sample_limit = (
        WRITE_COMBINED_SAMPLE_MESSAGE_MAX_CHARS if tight else WRITE_SAMPLE_MESSAGE_MAX_CHARS
    )
    _compact_problems(full, answer, msg_limit=msg_limit, sample_limit=sample_limit)
    _compact_violations(full, answer, msg_limit=msg_limit)

    records_summary = answer.get("recordsSummary")
    if isinstance(records_summary, list) and len(records_summary) > WRITE_RECORDS_SUMMARY_MAX:
        answer["recordsSummary"] = records_summary[:WRITE_RECORDS_SUMMARY_MAX]
        answer["recordsSummaryTruncated"] = True

    notes = answer.get("notes")
    if isinstance(notes, list) and len(notes) > COMPACT_WRITE_LIST_MAX:
        kept_notes, notes_cut = compact_write_notes(notes, COMPACT_WRITE_LIST_MAX)
        answer["notes"] = kept_notes
        if notes_cut or full.get("notesTruncated") is True:
            answer["notesTruncated"] = True

    for field, count_key, truncated_key in (
        ("written", "writtenCount", "writtenTruncated"),
        ("removed", "removedCount", "removedTruncated"),
    ):
        values = answer.get(field)
        if isinstance(values, list) and len(values) > COMPACT_WRITE_LIST_MAX:
            answer[field] = values[:COMPACT_WRITE_LIST_MAX]
            answer[count_key] = len(values)
            answer[truncated_key] = True
    return answer


__all__ = ["COMPACT_WRITE_LIST_MAX", "compact_write_answer", "write_answer"]
