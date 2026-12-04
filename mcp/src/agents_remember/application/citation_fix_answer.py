"""Compact status projection for ``citation_fix`` tool answers.

Projects a complete ``citation_fix`` payload into its bounded inline answer while keeping
the whole result intact for daily tool logging. Whenever judgment-required stale reference
rows remain (including when ``ok`` is true because no sidecar was unreadable or refused),
attaches a compact per-sidecar ``judgmentByFile`` summary computed over the full stale list.
"""

from __future__ import annotations

from collections.abc import Mapping
from importlib import import_module
from typing import Any

from agents_remember.application.tool_inline_summaries import (
    CITATION_JUDGMENT_FAIL_MAX_FILES,
    CITATION_JUDGMENT_OK_MAX_FILES,
    summarize_citation_authoring,
    summarize_citation_judgment,
    summarize_citation_rewritten,
)
from agents_remember.models.tools.tool_answer import TOOL_ANSWER_STATUS_ENTRY_MAX

_CITATION_STATUS_KEYS = (
    "ok",
    "dryRun",
    "repoId",
    "onboardingRoot",
    "documentCount",
    "rewrittenCount",
    "staleCount",
    "unreadableCount",
    "refusedCount",
    "briefsProblem",
)
_CITATION_CONVERTED_ENTRY_KEYS = ("stale", "unreadableSidecars", "refused")
_CITATION_ENTRY_KEYS = ("card", "path", "document", "line", "code", "message", "reason")


def carry_legacy_refusal(full: Mapping[str, Any], answer: dict[str, Any]) -> None:
    """Preserve the central legacy-format code and conversion guidance on the public answer."""
    if (
        full.get("code")
        == import_module("agents_remember.worktrees.cutover_lock").LEGACY_FORMAT_CODE
    ):
        answer["code"] = full["code"]
        if full.get("detail") is not None:
            answer["detail"] = full["detail"]


def slim_citation_entry(row: Any) -> Any:
    """Project one citation failure entry into a compact work-order row."""
    if not isinstance(row, dict):
        return row
    return {key: row[key] for key in _CITATION_ENTRY_KEYS if row.get(key) is not None}


def _attach_judgment_by_file(
    full: Mapping[str, Any], answer: dict[str, Any], *, succeeded: bool
) -> None:
    stale_rows = full.get("stale")
    if not isinstance(stale_rows, list) or not stale_rows:
        return
    max_files = CITATION_JUDGMENT_OK_MAX_FILES if succeeded else CITATION_JUDGMENT_FAIL_MAX_FILES
    by_file, file_count, truncated = summarize_citation_judgment(stale_rows, max_files=max_files)
    if not by_file:
        return
    answer["judgmentByFile"] = by_file
    answer["judgmentFileCount"] = file_count
    if truncated:
        answer["judgmentByFileTruncated"] = True


def _attach_converted_summaries(full: Mapping[str, Any], answer: dict[str, Any]) -> None:
    if full.get("status") not in ("converted", "completed"):
        return
    authoring = full.get("authoring")
    if isinstance(authoring, Mapping):
        answer["authoringSummary"] = summarize_citation_authoring(authoring)
    rewritten = full.get("rewrittenSidecars")
    if isinstance(rewritten, list) and rewritten:
        sample, truncated = summarize_citation_rewritten(rewritten)
        if sample:
            answer["rewrittenSidecarsSample"] = sample
            if truncated:
                answer["rewrittenSidecarsTruncated"] = True


def citation_fix_answer(full: Mapping[str, Any]) -> dict[str, Any]:
    """Project one ``citation_fix`` whole result into its bounded inline status answer."""
    answer: dict[str, Any] = {}
    succeeded = bool(full.get("ok", False))
    for key in _CITATION_STATUS_KEYS:
        if succeeded and key == "onboardingRoot":
            continue
        if full.get(key) is not None:
            answer[key] = full[key]
    carry_legacy_refusal(full, answer)
    _attach_converted_summaries(full, answer)
    _attach_judgment_by_file(full, answer, succeeded=succeeded)

    if bool(answer.get("ok", False)):
        return answer
    answer["nextAction"] = "citation_fix"
    if full.get("status") in ("converted", "completed"):
        authoring = full.get("authoring")
        refused = authoring.get("refused") if isinstance(authoring, dict) else None
        entries: dict[str, Any] = {
            "stale": full.get("stale"),
            "unreadableSidecars": full.get("unreadableSidecars"),
            "refused": refused,
        }
    else:
        entries = {}
    for key in _CITATION_CONVERTED_ENTRY_KEYS:
        rows = entries.get(key)
        if isinstance(rows, list) and rows:
            answer[key] = [slim_citation_entry(row) for row in rows[:TOOL_ANSWER_STATUS_ENTRY_MAX]]
    return answer


__all__ = [
    "carry_legacy_refusal",
    "citation_fix_answer",
    "slim_citation_entry",
]
