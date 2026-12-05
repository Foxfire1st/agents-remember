"""Pure inline grouping and shortening helpers for bounded MCP tool answers.

Computes grouped summaries over complete finding/problem/violation populations before
inline list slicing so callers see every affected rule, field, or sidecar within each
tool's answer token bound while full payloads remain lossless in tool logs and reports.
"""

from __future__ import annotations

import re
import textwrap
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from agents_remember.application.knowledge_writer.case_proof import (
    CLASS_TEST_DETAIL as _CLASS_TEST_DETAIL,
)

CITATION_JUDGMENT_OK_MAX_FILES = 12
CITATION_JUDGMENT_FAIL_MAX_FILES = 8
CITATION_JUDGMENT_MAX_REFS = 8
CITATION_REWRITTEN_MAX_FILES = 12
INLINE_GROUP_MAX = 8
INLINE_SAMPLE_PATHS_MAX = 2
INLINE_MESSAGE_MAX_CHARS = 140
WRITE_INLINE_MESSAGE_MAX_CHARS = 220
WRITE_SAMPLE_MESSAGE_MAX_CHARS = 220
WRITE_COMBINED_INLINE_MESSAGE_MAX_CHARS = 120
WRITE_COMBINED_SAMPLE_MESSAGE_MAX_CHARS = 80
WRITE_INLINE_NOTE_MAX_CHARS = 140
WRITE_SAMPLE_WHERE_MAX = 1
WRITE_SAMPLE_WHERE_MAX_CHARS = 50
WRITE_VIOLATION_PATHS_MAX = 1
WRITE_RECORDS_SUMMARY_MAX = 15
WRITE_EVIDENCE_MISSING_SAMPLES_MAX = 5
WRITE_EVIDENCE_TEST_MAX_CHARS = 200

_REF_FIELD_RE = re.compile(r"^references\.(\d+)\b")
_PAREN_RE = re.compile(r"\s*\([^)]*\)")
_INDEX_RE = re.compile(r"\[\d+\]")
_SKILL_POINTER_MARKER = "See skill://"


def shorten_inline(text: str, limit: int) -> str:
    """Shorten inline prose at a word boundary, guaranteeing at most ``limit`` characters."""
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    if limit <= 3:
        return collapsed[:limit]
    shortened = textwrap.shorten(collapsed, width=limit, placeholder="...")
    if len(shortened) > limit or shortened == "...":
        return collapsed[: limit - 3].rstrip() + "..."
    return shortened


def _extract_ref_number(row: Mapping[str, Any]) -> int | None:
    ref = row.get("reference")
    if isinstance(ref, int) and not isinstance(ref, bool):
        return ref
    if isinstance(ref, str) and ref.isdigit():
        return int(ref)
    field = row.get("field")
    if isinstance(field, str):
        match = _REF_FIELD_RE.match(field)
        if match is not None:
            return int(match.group(1))
    return None


def summarize_citation_judgment(
    stale: Sequence[Any],
    *,
    max_files: int,
    max_refs: int = CITATION_JUDGMENT_MAX_REFS,
) -> tuple[dict[str, dict[str, Any]], int, bool]:
    """Group judgment-required stale citation rows by sidecar path over the full population."""
    grouped: dict[str, dict[str, Any]] = {}
    for row in stale:
        if not isinstance(row, Mapping):
            continue
        sidecar = str(row.get("path") or row.get("sidecar") or row.get("document") or "").strip()
        if not sidecar:
            continue
        bucket = grouped.setdefault(sidecar, {"count": 0, "refs": set(), "reasons": set()})
        bucket["count"] += 1
        ref_num = _extract_ref_number(row)
        if ref_num is not None:
            bucket["refs"].add(ref_num)
        raw_reason = row.get("state") or row.get("code")
        if raw_reason:
            reason = str(raw_reason).strip()
        elif row.get("reason"):
            reason = shorten_inline(str(row["reason"]).strip(), INLINE_MESSAGE_MAX_CHARS)
        else:
            reason = "stale"
        if reason:
            bucket["reasons"].add(reason)
    ordered = sorted(grouped.items(), key=lambda item: (-item[1]["count"], item[0]))
    file_count = len(ordered)
    summary: dict[str, dict[str, Any]] = {}
    for sidecar, bucket in ordered[:max_files]:
        refs = sorted(bucket["refs"])
        entry: dict[str, Any] = {
            "count": bucket["count"],
            "refs": refs[:max_refs],
            "reasons": sorted(bucket["reasons"]),
        }
        if len(refs) > max_refs:
            entry["refsTruncated"] = True
        summary[sidecar] = entry
    return summary, file_count, file_count > max_files


def normalize_problem_field(where: str) -> str:
    """Collapse per-item indices and parenthetical IDs into a stable problem field key."""
    cleaned = _INDEX_RE.sub("", _PAREN_RE.sub("", where)).strip()
    cleaned = " ".join(cleaned.split())
    return cleaned or "document"


@dataclass
class _ProblemBucket:
    sample_message: str
    count: int = 0
    sample_where: list[str] = field(default_factory=list)
    seen_where: set[str] = field(default_factory=set)


def summarize_write_problems(
    problems: Sequence[Any],
    *,
    max_groups: int = INLINE_GROUP_MAX,
    sample_max_chars: int = WRITE_SAMPLE_MESSAGE_MAX_CHARS,
) -> tuple[dict[str, dict[str, Any]], bool]:
    """Group ``knowledge_write`` problems by normalized field across the whole population."""
    grouped: dict[str, _ProblemBucket] = {}
    for row in problems:
        if not isinstance(row, Mapping):
            continue
        where = str(row.get("where") or "document").strip() or "document"
        message = str(row.get("message") or "").strip()
        field_key = normalize_problem_field(where)
        bucket = grouped.get(field_key)
        if bucket is None:
            bucket = _ProblemBucket(sample_message=shorten_inline(message, sample_max_chars))
            grouped[field_key] = bucket
        bucket.count += 1
        short_where = shorten_inline(where, WRITE_SAMPLE_WHERE_MAX_CHARS)
        if (
            short_where
            and short_where not in bucket.seen_where
            and len(bucket.sample_where) < WRITE_SAMPLE_WHERE_MAX
        ):
            bucket.seen_where.add(short_where)
            bucket.sample_where.append(short_where)
    ordered = sorted(grouped.items(), key=lambda item: (-item[1].count, item[0]))
    summary = {
        field_key: {
            "count": bucket.count,
            "sampleMessage": bucket.sample_message,
            "sampleWhere": bucket.sample_where,
        }
        for field_key, bucket in ordered[:max_groups]
    }
    return summary, len(ordered) > max_groups


def summarize_write_violations(
    violations: Sequence[Any], *, max_groups: int = INLINE_GROUP_MAX
) -> tuple[dict[str, dict[str, Any]], bool]:
    """Group ``knowledge_write`` validator violations by rule across the whole population."""
    grouped: dict[str, dict[str, Any]] = {}
    for row in violations:
        if not isinstance(row, Mapping):
            continue
        rule = str(row.get("rule") or row.get("code") or "unknown").strip() or "unknown"
        path = str(row.get("path") or "").strip()
        bucket = grouped.setdefault(rule, {"count": 0, "paths": set()})
        bucket["count"] += 1
        if path:
            bucket["paths"].add(path)
    ordered = sorted(grouped.items(), key=lambda item: (-item[1]["count"], item[0]))
    summary: dict[str, dict[str, Any]] = {}
    for rule, bucket in ordered[:max_groups]:
        paths = sorted(bucket["paths"])
        summary[rule] = {
            "count": bucket["count"],
            "pathCount": len(paths),
            "paths": paths[:WRITE_VIOLATION_PATHS_MAX],
        }
    return summary, len(ordered) > max_groups


def compact_write_notes(notes: Sequence[Any], limit: int) -> tuple[list[str], bool]:
    """Cap inline write notes while retaining any skill refusal-pointer note verbatim."""
    items = [
        text if _SKILL_POINTER_MARKER in text else shorten_inline(text, WRITE_INLINE_NOTE_MAX_CHARS)
        for text in (str(note) for note in notes)
    ]
    if len(items) <= limit:
        return items, False
    kept = items[:limit]
    pointers = [note for note in items[limit:] if _SKILL_POINTER_MARKER in note]
    if pointers and limit >= 1 and not any(_SKILL_POINTER_MARKER in note for note in kept):
        kept[-1] = pointers[0]
    return kept, True


def enrich_validation_by_rule(
    by_rule: Sequence[Any],
    violations: Sequence[Any],
    *,
    max_rules: int = INLINE_GROUP_MAX,
) -> tuple[list[dict[str, Any]], int, bool]:
    """Attach path counts and sample paths to ``byRule``, sorted refusing-first and capped."""
    paths_by_key: dict[tuple[str, bool], set[str]] = {}
    for row in violations:
        if not isinstance(row, Mapping):
            continue
        rule = str(row.get("rule") or "").strip()
        report_only = bool(row.get("reportOnly", False))
        path = str(row.get("path") or "").strip()
        if rule and path:
            paths_by_key.setdefault((rule, report_only), set()).add(path)

    rows = [dict(entry) for entry in by_rule if isinstance(entry, Mapping)]
    rows.sort(
        key=lambda entry: (
            bool(entry.get("reportOnly", False)),
            -int(entry.get("count", 0) or 0),
            str(entry.get("rule", "")),
        )
    )
    total_rules = len(rows)
    enriched: list[dict[str, Any]] = []
    for entry in rows[:max_rules]:
        rule = str(entry.get("rule", ""))
        report_only = bool(entry.get("reportOnly", False))
        paths = sorted(paths_by_key.get((rule, report_only), ()))
        enriched.append(
            {
                **entry,
                "pathCount": len(paths),
                "paths": paths[:INLINE_SAMPLE_PATHS_MAX],
            }
        )
    return enriched, total_rules, total_rules > max_rules


def compact_validation_violation(entry: Any, *, max_chars: int = INLINE_MESSAGE_MAX_CHARS) -> Any:
    """Compact one inline violation's message without mutating the source mapping."""
    if not isinstance(entry, Mapping):
        return entry
    message = entry.get("message")
    if not isinstance(message, str):
        return dict(entry)
    trimmed = message
    path = entry.get("path")
    field = entry.get("field")
    if isinstance(path, str) and path:
        if isinstance(field, str) and field:
            prefix = f"{path}: {field}: "
            if trimmed.startswith(prefix):
                trimmed = trimmed[len(prefix) :]
        path_prefix = f"{path}: "
        if trimmed.startswith(path_prefix):
            trimmed = trimmed[len(path_prefix) :]
    if len(trimmed) > max_chars:
        trimmed = shorten_inline(trimmed, max_chars)
    if trimmed == message:
        return dict(entry)
    return {**entry, "message": trimmed}


def summarize_quality_blocking(
    entries: Sequence[Mapping[str, Any]], *, max_groups: int = INLINE_GROUP_MAX
) -> tuple[list[dict[str, Any]], bool]:
    """Group blocking memory-quality findings by ``(check, code)`` across the full population."""
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in entries:
        check = str(entry.get("check") or "").strip()
        code = str(entry.get("code") or entry.get("rule") or check or "unknown").strip()
        bucket = grouped.setdefault((check, code), {"count": 0, "paths": set()})
        bucket["count"] += 1
        target = str(entry.get("document") or entry.get("path") or "").strip()
        if target:
            bucket["paths"].add(target)
    ordered = sorted(grouped.items(), key=lambda item: (-item[1]["count"], item[0][0], item[0][1]))
    summary: list[dict[str, Any]] = []
    for (check, code), bucket in ordered[:max_groups]:
        paths = sorted(bucket["paths"])
        summary.append(
            {
                "check": check,
                "code": code,
                "count": bucket["count"],
                "pathCount": len(paths),
                "paths": paths[:INLINE_SAMPLE_PATHS_MAX],
            }
        )
    return summary, len(ordered) > max_groups


def _safe_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _safe_len(value: Any) -> int:
    return len(value) if isinstance(value, Sequence) and not isinstance(value, (str, bytes)) else 0


def summarize_write_records(
    records: Sequence[Any], *, max_items: int = WRITE_RECORDS_SUMMARY_MAX
) -> tuple[list[dict[str, Any]], bool]:
    """Project ``knowledge_write`` record outcomes into compact bounded inline rows."""
    rows = [row for row in records if isinstance(row, Mapping)]
    items = [
        {
            "id": str(row.get("id") or ""),
            "kind": str(row.get("kind") or ""),
            "action": str(row.get("action") or ""),
            "revision": row.get("revision"),
        }
        for row in rows[:max_items]
    ]
    return items, len(rows) > max_items


def _evidence_test_rows(
    rows: Sequence[Mapping[str, Any]],
) -> list[tuple[str, Mapping[str, Any]]]:
    collected: list[tuple[str, Mapping[str, Any]]] = []
    for row in rows:
        entry_id = str(row.get("entry") or "").strip()
        tests = row.get("tests")
        if isinstance(tests, Sequence) and not isinstance(tests, (str, bytes)):
            collected.extend((entry_id, item) for item in tests if isinstance(item, Mapping))
    return collected


def _evidence_next_action(missing_samples: Sequence[Mapping[str, str]]) -> str:
    first_nf = next(
        (sample for sample in missing_samples if sample.get("state") == "needs_facet"), None
    )
    if first_nf is not None:
        test = first_nf["test"]
        where = f" in {first_nf['entryId']}" if first_nf.get("entryId") else ""
        if first_nf.get("detail") == _CLASS_TEST_DETAIL:
            return (
                f"needs_facet: {test}{where} {_CLASS_TEST_DETAIL}; "
                "add proofs naming '<path>::<Class>::<method>', or remove it from evidence; then commit"
            )
        return (
            f"needs_facet: add a proofs item with a facet for {test}{where}, "
            "or remove the unproved test from evidence; then commit"
        )
    first_un = missing_samples[0]
    test = first_un["test"]
    where = f" in {first_un['entryId']}" if first_un.get("entryId") else ""
    return (
        f"unresolvable: fix or remove {test}{where}, "
        "or add a resolvable proof in proofs; then commit"
    )


def _missing_evidence_sample(entry_id: str, item: Mapping[str, Any], state: str) -> dict[str, str]:
    test_name = shorten_inline(str(item.get("test") or "").strip(), WRITE_EVIDENCE_TEST_MAX_CHARS)
    sample: dict[str, str] = {"entryId": entry_id, "test": test_name, "state": state}
    detail = str(item.get("detail") or "").strip()
    if _CLASS_TEST_DETAIL in detail:
        sample["detail"] = _CLASS_TEST_DETAIL
    return sample


def summarize_write_evidence(
    evidence: Sequence[Any], *, max_samples: int = WRITE_EVIDENCE_MISSING_SAMPLES_MAX
) -> dict[str, Any] | None:
    """Summarize ``knowledge_write`` evidence-test resolution across all report entries."""
    rows = [row for row in evidence if isinstance(row, Mapping)]
    if not rows:
        return None
    tests = _evidence_test_rows(rows)
    counts = {"proof_written": 0, "needs_facet": 0, "unresolvable": 0}
    missing_samples: list[dict[str, str]] = []
    for entry_id, item in tests:
        state = str(item.get("state") or "").strip()
        if state in counts:
            counts[state] += 1
        if state in ("needs_facet", "unresolvable") and len(missing_samples) < max_samples:
            missing_samples.append(_missing_evidence_sample(entry_id, item, state))
    summary: dict[str, Any] = {
        "entries": len(rows),
        "totalTests": len(tests),
        "proofWritten": counts["proof_written"],
        "needsFacet": counts["needs_facet"],
        "unresolvable": counts["unresolvable"],
    }
    if missing_samples:
        summary["missingSamples"] = missing_samples
        summary["nextAction"] = _evidence_next_action(missing_samples)
    return summary


def summarize_citation_authoring(authoring: Mapping[str, Any]) -> dict[str, int]:
    """Project a converted ``citation_fix`` authoring payload into compact counters."""
    return {
        "authoredCardsCount": _safe_len(authoring.get("authoredCards")),
        "createdSidecarsCount": _safe_len(authoring.get("createdSidecars")),
        "authoredReferences": _safe_int(authoring.get("authoredReferences")),
        "reauthoredReferences": _safe_int(authoring.get("reauthoredReferences")),
        "removedReferences": _safe_int(authoring.get("removedReferences")),
        "unresolvedCount": _safe_len(authoring.get("unresolvedTargets")),
        "refusedCount": _safe_len(authoring.get("refused")),
    }


def summarize_citation_rewritten(
    rows: Sequence[Any], *, max_files: int = CITATION_REWRITTEN_MAX_FILES
) -> tuple[list[str], bool]:
    """Extract a bounded list of rewritten sidecar paths for inline ``citation_fix`` answers."""
    paths = [text for row in rows if (text := str(row).strip())]
    return paths[:max_files], len(paths) > max_files


__all__ = [
    "CITATION_JUDGMENT_FAIL_MAX_FILES",
    "CITATION_JUDGMENT_MAX_REFS",
    "CITATION_JUDGMENT_OK_MAX_FILES",
    "CITATION_REWRITTEN_MAX_FILES",
    "INLINE_GROUP_MAX",
    "INLINE_MESSAGE_MAX_CHARS",
    "INLINE_SAMPLE_PATHS_MAX",
    "WRITE_COMBINED_INLINE_MESSAGE_MAX_CHARS",
    "WRITE_COMBINED_SAMPLE_MESSAGE_MAX_CHARS",
    "WRITE_EVIDENCE_MISSING_SAMPLES_MAX",
    "WRITE_INLINE_MESSAGE_MAX_CHARS",
    "WRITE_RECORDS_SUMMARY_MAX",
    "WRITE_SAMPLE_MESSAGE_MAX_CHARS",
    "compact_validation_violation",
    "compact_write_notes",
    "enrich_validation_by_rule",
    "normalize_problem_field",
    "shorten_inline",
    "summarize_citation_authoring",
    "summarize_citation_judgment",
    "summarize_citation_rewritten",
    "summarize_quality_blocking",
    "summarize_write_evidence",
    "summarize_write_problems",
    "summarize_write_records",
    "summarize_write_violations",
]
