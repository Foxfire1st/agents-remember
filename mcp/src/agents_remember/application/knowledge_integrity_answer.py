"""Compact inline answer projection for ``knowledge_integrity_check``.

Keeps outcome, roots, comparison bases, validation counts and bounded top violations,
route summary counts, and worklist summary metadata inline while the full route rows
and worklist item rows remain intact in the validated payload and daily tool log.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from agents_remember.application.tool_inline_summaries import (
    compact_validation_violation,
    enrich_validation_by_rule,
)
from agents_remember.kernel.git_command import (
    GIT_METADATA_TIMEOUT_SECONDS,
    GitRunnerOptions,
    run_git_bytes,
)
from agents_remember.models.knowledge_files.converted_reviews import is_converted_reviews_path
from agents_remember.models.knowledge_files.history import is_open_history
from agents_remember.models.tools.tool_answer import (
    ENVELOPE_STRIPPED_FIELDS,
    TOOL_ANSWER_STATUS_ENTRY_MAX,
)

_WORKLIST_SUMMARY_KEYS = ("path", "digest", "itemCount", "state", "owner", "itemsByKind", "detail")


def summarize_routes(routes: list[Any]) -> dict[str, Any]:
    """Summarize family route rows into bounded counts without per-row entries."""
    by_status: Counter[str] = Counter()
    route_unassigned = 0
    routeless = 0
    differs = 0
    for row in routes:
        if not isinstance(row, Mapping):
            continue
        status = row.get("status")
        by_status[str(status) if status is not None else "unknown"] += 1
        state = row.get("state")
        if isinstance(state, Mapping):
            if state.get("routeUnassigned"):
                route_unassigned += 1
            if state.get("routeless"):
                routeless += 1
        if row.get("differs"):
            differs += 1
    return {
        "familyCount": len(routes),
        "byStatus": dict(sorted(by_status.items())),
        "routeUnassigned": route_unassigned,
        "routeless": routeless,
        "differs": differs,
    }


def summarize_worklist(worklist: Mapping[str, Any]) -> dict[str, Any]:
    """Keep worklist summary metadata inline and leave per-item rows to the file and log."""
    compact = {
        key: worklist[key]
        for key in _WORKLIST_SUMMARY_KEYS
        if key in worklist and worklist[key] is not None
    }
    incomplete = worklist.get("incomplete")
    if isinstance(incomplete, list) and incomplete:
        compact["incomplete"] = incomplete[:TOOL_ANSWER_STATUS_ENTRY_MAX]
    return compact


def _bounded_validation(validation: Mapping[str, Any]) -> dict[str, Any]:
    out = dict(validation)
    violations = validation.get("violations")
    raw_items: list[Any] = []
    if isinstance(violations, list):
        raw_items = violations
    elif isinstance(violations, Mapping) and isinstance(violations.get("items"), list):
        raw_items = violations["items"]

    by_rule = validation.get("byRule")
    if isinstance(by_rule, list) and by_rule:
        enriched, rule_count, by_rule_truncated = enrich_validation_by_rule(by_rule, raw_items)
        out["byRule"] = enriched
        out["ruleCount"] = rule_count
        if by_rule_truncated:
            out["byRuleTruncated"] = True

    if isinstance(violations, list):
        if len(violations) > TOOL_ANSWER_STATUS_ENTRY_MAX:
            out["violations"] = {
                "count": len(violations),
                "items": [
                    compact_validation_violation(item)
                    for item in violations[:TOOL_ANSWER_STATUS_ENTRY_MAX]
                ],
                "truncated": True,
            }
        else:
            out["violations"] = [compact_validation_violation(item) for item in violations]
    elif isinstance(violations, Mapping) and isinstance(violations.get("items"), list):
        items = violations["items"]
        raw_count = violations.get("count")
        count = (
            raw_count
            if isinstance(raw_count, int) and not isinstance(raw_count, bool)
            else len(items)
        )
        compact_items = [
            compact_validation_violation(item) for item in items[:TOOL_ANSWER_STATUS_ENTRY_MAX]
        ]
        if len(items) > TOOL_ANSWER_STATUS_ENTRY_MAX or count > TOOL_ANSWER_STATUS_ENTRY_MAX:
            out["violations"] = {
                **violations,
                "items": compact_items,
                "truncated": True,
            }
        else:
            out["violations"] = {**violations, "items": compact_items}
    return out


def _inherited_open_history(memory_root: Path, base_commit: str) -> list[str]:
    """Return base-unchanged open history paths in ``memory_root`` against ``base_commit`` (L93-R2)."""

    history_dir = memory_root / "knowledge" / "history"
    if not history_dir.is_dir() or not base_commit:
        return []
    open_candidates: list[tuple[str, bytes]] = []
    for candidate in sorted(history_dir.glob("*.json")):
        rel = f"knowledge/history/{candidate.name}"
        if is_converted_reviews_path(rel) or not candidate.is_file():
            continue
        try:
            raw = candidate.read_bytes()
        except OSError:
            continue
        if is_open_history(raw):
            open_candidates.append((rel, raw))
    if not open_candidates:
        return []
    inherited: list[str] = []
    for rel, raw in open_candidates:
        shown = run_git_bytes(
            memory_root,
            ["show", f"{base_commit}:{rel}"],
            GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
        )
        if shown.returncode == 0 and shown.stdout == raw:
            inherited.append(rel)
    return inherited


def integrity_answer(full: Mapping[str, Any]) -> dict[str, Any]:
    """Project one integrity-check whole result into its compact inline answer."""
    inherited: list[str] = []
    if (
        full.get("state") == "reported"
        and "inheritedOpenHistory" not in full
        and isinstance(full.get("memoryRoot"), str)
        and isinstance(full.get("bases"), list)
        and full["bases"]
        and isinstance(full["bases"][0], str)
    ):
        inherited = _inherited_open_history(Path(full["memoryRoot"]), full["bases"][0])
        if inherited and isinstance(full, dict):
            full["inheritedOpenHistory"] = inherited
    answer = {
        key: value
        for key, value in full.items()
        if key not in ENVELOPE_STRIPPED_FIELDS and value is not None
    }
    if inherited and "inheritedOpenHistory" not in answer:
        answer["inheritedOpenHistory"] = inherited
    routes = full.get("routes")
    if isinstance(routes, list):
        answer["routes"] = summarize_routes(routes)
    worklist = full.get("worklist")
    if isinstance(worklist, Mapping):
        answer["worklist"] = summarize_worklist(worklist)
    validation = full.get("validation")
    if isinstance(validation, Mapping):
        answer["validation"] = _bounded_validation(validation)
    return answer


__all__ = ["integrity_answer", "summarize_routes", "summarize_worklist"]
