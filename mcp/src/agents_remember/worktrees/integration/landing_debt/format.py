"""Non-silent rule-grouped landing refusal delivery and stale-entry debt answers (L93-R3)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import Any

from agents_remember.worktrees.services import (
    DEPENDENTS_STALE_CODE,
    STALE_AT_LANDING_CODE,
    UNVERIFIABLE_AT_LANDING_CODE,
    LandingGateFinding,
    StaleDocumentsDebt,
    StaleEntryDebt,
)

# Fits comfortably inside the tightest landing tool shaped bound (worktree_integrate: 500 tokens,
# worktree_checkpoint_landing: 600 tokens, worktree_record_landing: 700 tokens) alongside summary,
# ruleTotals, and log path so `detail` stays inline without overflow collapse (L93-R3).
DEFAULT_MAX_REFUSAL_CHARS = 760
_STALE_REMEDY_LINE = (
    "The remedy for stale entries is a knowledge-maintenance leaf within this master "
    "(knowledgeMaintenanceScope: true) whose rows and re-anchors make them current."
)
_RECORDED_STALE_REMEDY = (
    "a knowledge-maintenance leaf re-anchors each entry; this record keeps them until it "
    "does, and the cleanup guard reads this record as landed"
)


def _group_order_key(item: tuple[str, list[LandingGateFinding]]) -> tuple[int, int, str]:
    """Order structural and rare blockers ahead of bulk stale-at-landing findings."""

    code, group = item
    return (1 if code == STALE_AT_LANDING_CODE else 0, len(group), code)


def _grouped_findings(
    findings: Sequence[LandingGateFinding],
) -> list[tuple[str, list[LandingGateFinding]]]:
    groups: dict[str, list[LandingGateFinding]] = defaultdict(list)
    for finding in findings:
        groups[finding.code].append(finding)
    return sorted(groups.items(), key=_group_order_key)


def _code_count_label(
    code: str,
    count: int,
    stale_documents: StaleDocumentsDebt | None,
) -> str:
    if code == DEPENDENTS_STALE_CODE and stale_documents is not None and stale_documents.count > 0:
        unit = "document" if stale_documents.count == 1 else "documents"
        return f"{count} {code} ({stale_documents.count} {unit})"
    return f"{count} {code}"


def _compact_path(path: str, max_path_chars: int) -> str:
    if len(path) <= max_path_chars:
        return path
    tail = path.rsplit("/", 1)[-1]
    if len(tail) + 4 <= max_path_chars:
        return f".../{tail}"
    return path[: max(1, max_path_chars - 3)] + "..."


def _format_finding_line(finding: LandingGateFinding, *, max_line_chars: int | None = None) -> str:
    """Format one finding with ``[code]`` first so capping never strips the rule code (L93-R3)."""

    prefix = f"- [{finding.code}] "
    path_text = finding.path or "-"
    full = f"{prefix}{path_text}: {finding.message}"
    if max_line_chars is None or len(full) <= max_line_chars:
        return full
    suffix = " ... (log)"
    body_budget = max_line_chars - len(prefix) - len(suffix)
    if body_budget <= 12:
        # Always preserve the complete [code] tag plus a minimal path/message hint.
        short_path = _compact_path(path_text, 16)
        short_msg = finding.message[:24]
        return f"{prefix}{short_path}: {short_msg}{suffix}"
    path_budget = min(len(path_text), max(12, body_budget // 3))
    compact_p = _compact_path(path_text, path_budget)
    msg_budget = max(8, body_budget - len(compact_p) - 2)
    return f"{prefix}{compact_p}: {finding.message[:msg_budget]}{suffix}"


def _omission_line(code: str, omitted: int) -> str:
    return f"- ... and {omitted} more [{code}] (full findings in log)"


def bound_unstructured_refusal(
    text: str,
    *,
    max_chars: int = DEFAULT_MAX_REFUSAL_CHARS,
) -> tuple[str, bool]:
    """Non-silently bound a raw validator/leaf refusal for inline delivery (L93-R3)."""

    if len(text) <= max_chars:
        return text, False
    lines = text.splitlines()
    if not lines:
        return text[:max_chars], True
    first_suffix = " ... (full refusal in log)"
    first_cap = max(80, max_chars - len(first_suffix) - 64)
    first_truncated = len(lines[0]) > first_cap
    first_line = f"{lines[0][:first_cap]}{first_suffix}" if first_truncated else lines[0]
    kept: list[str] = [first_line]
    used = len(first_line)
    total = len(lines)
    for idx in range(1, total):
        remaining_after = total - (idx + 1)
        marker = f"\n- ... and {remaining_after} more line(s) (full refusal in log)"
        candidate_len = used + 1 + len(lines[idx]) + (len(marker) if remaining_after else 0)
        if candidate_len > max_chars:
            omitted = total - idx
            kept.append(f"- ... and {omitted} more line(s) (full refusal in log)")
            return "\n".join(kept), True
        kept.append(lines[idx])
        used += 1 + len(lines[idx])
    joined = "\n".join(kept)
    return joined, first_truncated or len(joined) < len(text)


def rule_totals_dict(
    findings: Sequence[LandingGateFinding],
    stale_documents: StaleDocumentsDebt | None = None,
) -> dict[str, Any]:
    """Structured per-rule finding counts preserved in refusal answers and durable logs."""

    ordered = _grouped_findings(findings)
    totals: dict[str, Any] = {
        "totalFindings": len(findings),
        "byCode": {code: len(group) for code, group in ordered},
    }
    if stale_documents is not None and stale_documents.count > 0:
        totals["staleDocumentCount"] = stale_documents.count
    return totals


def _allocate_first_line_caps(
    ordered: list[tuple[str, list[LandingGateFinding]]],
    available: int,
) -> list[int | None]:
    """Water-fill budget across every distinct rule's first finding before any secondary line."""

    raw_lens = [len(_format_finding_line(group[0])) + 1 for _, group in ordered]
    if sum(raw_lens) <= available:
        return [None] * len(ordered)
    caps: list[int | None] = [None] * len(ordered)
    remaining = available
    unresolved = list(range(len(ordered)))
    while unresolved:
        share = max(1, remaining // len(unresolved))
        fitted = [idx for idx in unresolved if raw_lens[idx] <= share]
        if not fitted:
            for idx in unresolved:
                caps[idx] = max(60, share - 1)
            break
        for idx in fitted:
            remaining -= raw_lens[idx]
        unresolved = [idx for idx in unresolved if raw_lens[idx] > share]
    return caps


def _select_group_lines(
    ordered: list[tuple[str, list[LandingGateFinding]]],
    budget: int,
) -> list[str]:
    """Guarantee at least one line per rule code (water-filled), then fill secondary lines."""

    shown_counts: dict[str, int] = {code: 1 for code, _ in ordered}
    omission_chars = sum(
        len(_omission_line(code, len(group) - 1)) + 1 for code, group in ordered if len(group) > 1
    )
    first_budget = max(0, budget - omission_chars)
    first_caps = _allocate_first_line_caps(ordered, first_budget)
    any_first_capped = any(cap is not None for cap in first_caps)
    reserved_chars = omission_chars + sum(
        len(_format_finding_line(group[0], max_line_chars=cap)) + 1
        for (_, group), cap in zip(ordered, first_caps, strict=True)
    )
    remaining_budget = 0 if any_first_capped else max(0, budget - reserved_chars)
    for code, group in ordered:
        total = len(group)
        if total <= 1 or remaining_budget <= 0:
            continue
        prev_omission_len = len(_omission_line(code, total - 1)) + 1
        for idx in range(1, total):
            line_len = len(_format_finding_line(group[idx])) + 1
            new_omitted = total - (idx + 1)
            new_omission_len = (len(_omission_line(code, new_omitted)) + 1) if new_omitted else 0
            delta = line_len + new_omission_len - prev_omission_len
            if delta > remaining_budget:
                break
            remaining_budget -= delta
            shown_counts[code] = idx + 1
            prev_omission_len = new_omission_len

    lines: list[str] = []
    for (code, group), cap in zip(ordered, first_caps, strict=True):
        shown = shown_counts[code]
        for idx, finding in enumerate(group[:shown]):
            lines.append(_format_finding_line(finding, max_line_chars=cap if idx == 0 else None))
        omitted = len(group) - shown
        if omitted > 0:
            lines.append(_omission_line(code, omitted))
    return lines


def format_landing_refusal(
    memory_commit: str,
    findings: Sequence[LandingGateFinding],
    *,
    stale_documents: StaleDocumentsDebt | None = None,
    max_chars: int = DEFAULT_MAX_REFUSAL_CHARS,
) -> str:
    """Format landing gate findings grouped by rule code without silent tail truncation.

    The header states the total count and exact per-code breakdown (including document counts for
    stale dependents). Structural and rare blockers appear before bulk ``knowledge-stale-at-landing``
    findings, at least the first finding of every distinct rule code is always included, and any
    omitted entries emit an explicit ``... and N more [code] (full findings in log)`` pointer.
    """

    if not findings:
        return ""
    ordered = _grouped_findings(findings)
    summary_parts = [
        _code_count_label(code, len(group), stale_documents) for code, group in ordered
    ]
    header = (
        f"the mandatory invariant gate (MIK-R09) refuses this landing of memory commit "
        f"{memory_commit}: {len(findings)} finding(s): {', '.join(summary_parts)}"
    )
    include_remedy = any(
        finding.code in (STALE_AT_LANDING_CODE, UNVERIFIABLE_AT_LANDING_CODE)
        for finding in findings
    )
    footer_len = (len(_STALE_REMEDY_LINE) + 1) if include_remedy else 0
    body_budget = max(0, max_chars - len(header) - 1 - footer_len)
    body_lines = _select_group_lines(ordered, body_budget)
    lines = [header, *body_lines]
    if include_remedy:
        lines.append(_STALE_REMEDY_LINE)
    return "\n".join(lines)


def stale_entries_answer(
    entries: Sequence[StaleEntryDebt],
    *,
    pre_pr_gate: str | None = None,
    repair_route: str | None = None,
) -> dict[str, Any]:
    """Build the ``staleEntries`` payload block from typed stale-entry debt records."""

    payload: dict[str, Any] = {
        "count": len(entries),
        "entries": [entry.line for entry in entries],
        "record": [entry.key for entry in entries],
        "remedy": _RECORDED_STALE_REMEDY,
    }
    if pre_pr_gate is not None:
        payload["prePrGate"] = pre_pr_gate
    if repair_route is not None:
        payload["repairRoute"] = repair_route
    return payload


def stale_entries_answer_from_keys(keys: Sequence[str]) -> dict[str, Any]:
    """Build a ``staleEntries`` payload block from recorded contract ``stale_entries`` keys."""

    key_list = list(keys)
    return {
        "count": len(key_list),
        "entries": key_list,
        "record": key_list,
        "remedy": _RECORDED_STALE_REMEDY,
    }
