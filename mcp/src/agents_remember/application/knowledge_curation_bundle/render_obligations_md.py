"""Compact Markdown renderer for the ``obligations`` projection of ``ar-curation-bundle/v1``.

Emits concise, actionable subsections (non-invariant worklist items, ``R198.1`` stale reference
anchors with ``citation_fix`` document lists, due/orphaned ``DFR-*`` deferrals, and
``B..C``-touched stale ``DPD-*`` dependents with a count-only unrelated note) without raw SHA-256
hash walls or diff fences. Tolerates legacy JSON bundles lacking ``obligations``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

__all__ = ["render_obligations_markdown"]

_MAX_INLINE_DOCS: Final = 25
_MAX_INLINE_SIDECAR_ROWS: Final = 25
_MAX_INLINE_OBLIGATION_ROWS: Final = 25
_MAX_INLINE_JUDGMENT_REFS: Final = 12
_MAX_INLINE_JUDGMENT_ANCHORS: Final = 25
_MAX_INLINE_UNRESOLVABLE_LINKS: Final = 8


def render_obligations_markdown(bundle: Mapping[str, Any]) -> list[str]:
    """Render ``## Obligations`` when any non-core obligation or stale-dependent note exists."""

    obligations = _mapping(bundle.get("obligations"))
    if not obligations:
        return []
    header_notes: list[str] = []
    if obligations.get("incomplete"):
        reason = " ".join(str(obligations.get("incompleteReason") or "unreadable input").split())
        header_notes = [
            f"- **Obligations projection incomplete:** {reason} "
            "(core `linkedItems` and `unexplainedHunks` in this bundle remain complete).",
            "",
        ]
    worklist_lines = _non_invariant_worklist_section(_records(obligations.get("worklistItems")))
    anchor_lines = _reference_anchors_section(_mapping(obligations.get("referenceAnchors")))
    deferral_lines = _deferrals_section(_mapping(obligations.get("deferrals")))
    dependent_lines = _dependents_section(
        _records(obligations.get("touchedStaleDependents")),
        int(obligations.get("unrelatedStaleDependentCount", 0) or 0),
        int(obligations.get("unverifiableDependentCount", 0) or 0),
    )
    body = [*header_notes, *worklist_lines, *anchor_lines, *deferral_lines, *dependent_lines]
    if not body:
        return []
    return ["## Obligations", "", *body]


def _non_invariant_worklist_section(items: Sequence[Mapping[str, Any]]) -> list[str]:
    if not items:
        return []
    by_kind: dict[str, list[Mapping[str, Any]]] = {}
    for one in items:
        by_kind.setdefault(str(one.get("kind") or "unknown"), []).append(one)
    lines = ["### Non-invariant worklist items", ""]
    remaining = _MAX_INLINE_OBLIGATION_ROWS
    shown = 0
    for kind in sorted(by_kind):
        group = by_kind[kind]
        cue = str(group[0].get("action") or "")
        advisory = " [advisory]" if all(one.get("advisory") for one in group) else ""
        lines.append(f"- **{kind}** ({len(group)}){advisory} — {cue}")
        take = min(len(group), remaining)
        for one in group[:take]:
            lines.append(_worklist_item_bullet(one))
        shown += take
        remaining -= take
    extra = len(items) - shown
    if extra > 0:
        lines.append(f"- (+{extra} more in `curation-bundle.json`)")
    return [*lines, ""]


def _worklist_item_bullet(one: Mapping[str, Any]) -> str:
    subject = str(one.get("subject") or "(none)")
    record_path = one.get("recordPath")
    facts = _mapping(one.get("facts"))
    parts = [f"`{subject}`"]
    if record_path:
        parts.append(f"record `{record_path}`")
    detail = _item_fact_snippet(str(one.get("kind") or ""), facts)
    if detail:
        parts.append(detail)
    wid = str(one.get("worklistItemId") or "").strip()
    if wid:
        parts.append(f"worklistItemId: `{wid}`")
    satisfied = one.get("satisfiedBy")
    if satisfied:
        parts.append(f"satisfiedBy: `{satisfied}`")
    return "  - " + " | ".join(parts)


_SIMPLE_SNIPPET_SPECS: Final[Mapping[str, tuple[tuple[str, ...], str, bool]]] = {
    "reconsideration_candidate": (("decision",), "decision", True),
    "weakness_anchor": (("path",), "path", True),
    "consolidation_target": (("record",), "kind:", False),
}


def _changed_document_snippet(facts: Mapping[str, Any]) -> str:
    doc = facts.get("document")
    if not doc or isinstance(doc, (Mapping, list, tuple)):
        return "[deleted]" if facts.get("documentDeleted") is True else ""
    suffix = " [deleted]" if facts.get("documentDeleted") is True else ""
    return f"doc `{doc}`{suffix}"


def _touched_record_snippet(facts: Mapping[str, Any]) -> str:
    base_rev = facts.get("baseRevision")
    rev = facts.get("revision")
    status = facts.get("status")
    parts: list[str] = []
    if base_rev is not None and rev is not None:
        parts.append(f"r{base_rev}->r{rev}")
    elif rev is not None:
        parts.append(f"r{rev}")
    if status:
        parts.append(f"({status})")
    if facts.get("deferralOnly"):
        parts.append("[deferralOnly]")
    return " ".join(parts)


def _route_condition_snippet(facts: Mapping[str, Any]) -> str:
    condition = facts.get("condition")
    if not condition:
        return ""
    suggestion = facts.get("suggestion")
    if isinstance(suggestion, Sequence) and not isinstance(suggestion, (str, bytes)) and suggestion:
        shown = ", ".join(f"`{r}`" for r in suggestion[:3])
        return f"`{condition}` (suggest: {shown})"
    routes = facts.get("routes")
    if isinstance(routes, Sequence) and not isinstance(routes, (str, bytes)) and routes:
        shown = ", ".join(f"`{r}`" for r in routes[:3])
        return f"`{condition}` (routes: {shown})"
    return f"`{condition}`"


def _link_target_snippet(facts: Mapping[str, Any]) -> str:
    target_key = facts.get("targetKey")
    removed = facts.get("removed")
    if isinstance(target_key, str) and target_key:
        suffix = f" ({removed})" if removed else ""
        return f"target `{target_key}`{suffix}"
    return f"({removed})" if removed else ""


def _onboarding_trace_snippet(facts: Mapping[str, Any]) -> str:
    card = facts.get("markdown") or facts.get("card") or facts.get("sidecar")
    sources = facts.get("sources")
    source_part = (
        f" ({len(sources)} sources)"
        if isinstance(sources, Sequence) and not isinstance(sources, str)
        else ""
    )
    return f"card `{card}`{source_part}" if card else ""


def _planned_untouched_snippet(facts: Mapping[str, Any]) -> str:
    unmatched = facts.get("unmatched")
    return str(unmatched) if unmatched else ""


def _unassigned_invariant_snippet(facts: Mapping[str, Any]) -> str:
    rev = facts.get("revision")
    return f"r{rev}" if rev is not None else ""


_CUSTOM_SNIPPET_HANDLERS: Final = {
    "changed_document": _changed_document_snippet,
    "onboarding_trace": _onboarding_trace_snippet,
    "touched_record": _touched_record_snippet,
    "family_route_condition": _route_condition_snippet,
    "link_target": _link_target_snippet,
    "planned_untouched": _planned_untouched_snippet,
    "unassigned_invariant": _unassigned_invariant_snippet,
}


def _item_fact_snippet(kind: str, facts: Mapping[str, Any]) -> str:
    handler = _CUSTOM_SNIPPET_HANDLERS.get(kind)
    if handler is not None:
        return handler(facts)
    spec = _SIMPLE_SNIPPET_SPECS.get(kind)
    if spec is None:
        return ""
    keys, label, quoted = spec
    value = next((facts.get(k) for k in keys if facts.get(k)), None)
    if not value or isinstance(value, (Mapping, list, tuple)):
        return ""
    return f"{label} `{value}`" if quoted else f"{label} {value}"


def _md_cell(value: Any) -> str:
    return " ".join(str(value).split()).replace("|", r"\|")


def _doc_list_bullet(label: str, paths: Sequence[str], *, more_label: str) -> str:
    shown = ", ".join(f"`{path}`" for path in paths[:_MAX_INLINE_DOCS])
    extra = len(paths) - _MAX_INLINE_DOCS
    suffix = f" (+{extra} {more_label})" if extra > 0 else ""
    return f"- {label} ({len(paths)}): {shown}{suffix}"


def _reference_number(field: str) -> str | None:
    parts = field.split(".")
    if len(parts) >= 2 and parts[0] == "references" and parts[1]:
        return parts[1]
    return None


def _ref_sort_key(ref: str) -> tuple[int, int, str]:
    return (0, int(ref), ref) if ref.isascii() and ref.isdigit() else (1, 0, ref)


def _card_label(row: Mapping[str, Any]) -> str:
    doc = str(row.get("document") or "").strip()
    if doc:
        return doc if doc.startswith("onboarding/") else f"onboarding/{doc}"
    return str(row.get("sidecar") or "(unknown)")


def _judgment_group_bullet(
    card: str, refs: Sequence[str], state: str, path: str, locator: str
) -> str:
    if len(refs) == 1:
        ref_part = f" `[ref {refs[0]}]`"
    elif refs:
        ref_part = f" `[refs {', '.join(refs)}]`"
    else:
        ref_part = ""
    state_part = f" (`{state}`)" if state else ""
    target_parts = [f"`{part}`" for part in (path, locator) if part]
    target_part = f": {' '.join(target_parts)}" if target_parts else ""
    return f"- `{card}`{ref_part}{state_part}{target_part}"


def _group_judgment_anchors(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[list[tuple[str, list[str], str, str, str, int]], int]:
    grouped: dict[tuple[str, str, str, str], tuple[list[str], int]] = {}
    total_available = 0
    for row in rows:
        card = _card_label(row)
        anchors = sorted(
            _records(row.get("judgmentAnchors")),
            key=lambda a: (
                _ref_sort_key(_reference_number(str(a.get("field") or "")) or ""),
                str(a.get("field") or ""),
                str(a.get("path") or ""),
                str(a.get("locator") or ""),
            ),
        )
        for anchor in anchors:
            total_available += 1
            ref = _reference_number(str(anchor.get("field") or ""))
            state = str(anchor.get("state") or "").strip()
            path = str(anchor.get("path") or "").strip()
            locator = str(anchor.get("locator") or "").strip()
            key = (card, state, path, locator)
            refs, count = grouped.get(key, ([], 0))
            if ref and ref not in refs:
                refs.append(ref)
            grouped[key] = (refs, count + 1)
    entries = [
        (card, refs, state, path, locator, count)
        for (card, state, path, locator), (refs, count) in grouped.items()
    ]
    return entries, total_available


def _judgment_anchors_bullets(
    rows: Sequence[Mapping[str, Any]], *, total_judgment: int
) -> list[str]:
    entries, total_available = _group_judgment_anchors(rows)
    if not entries:
        return []
    shown = entries[:_MAX_INLINE_JUDGMENT_ANCHORS]
    lines = [
        "",
        *(
            _judgment_group_bullet(card, refs, state, path, locator)
            for card, refs, state, path, locator, _ in shown
        ),
    ]
    covered = sum(count for *_, count in shown)
    row_sum = sum(int(row.get("judgmentCount", 0) or 0) for row in rows)
    total_reported = max(total_judgment, row_sum, total_available)
    extra = total_reported - covered
    if extra > 0:
        lines.append(f"- (+{extra} more; JSON keeps up to 20 per sidecar)")
    return lines


def _judgment_refs_cell(row: Mapping[str, Any]) -> str:
    raw_refs = row.get("judgmentRefs")
    if isinstance(raw_refs, Sequence) and not isinstance(raw_refs, (str, bytes)):
        refs = sorted({str(r).strip() for r in raw_refs if str(r).strip()}, key=_ref_sort_key)
        if not refs:
            return "—"
        head = ", ".join(_md_cell(r) for r in refs[:_MAX_INLINE_JUDGMENT_REFS])
        extra = len(refs) - _MAX_INLINE_JUDGMENT_REFS
        return f"{head} (+{extra} in JSON)" if extra > 0 else head
    fallback = {
        ref
        for anchor in _records(row.get("judgmentAnchors"))
        if (ref := _reference_number(str(anchor.get("field") or ""))) is not None
    }
    refs = sorted(fallback, key=_ref_sort_key)
    truncated = int(row.get("judgmentAnchorsTruncated", 0) or 0)
    if not refs:
        return "(+more in JSON)" if truncated > 0 else "—"
    head = ", ".join(_md_cell(r) for r in refs[:_MAX_INLINE_JUDGMENT_REFS])
    extra = len(refs) - _MAX_INLINE_JUDGMENT_REFS
    if extra > 0:
        return f"{head} (+{extra} in JSON)"
    return f"{head} (+more in JSON)" if truncated > 0 else head


def _judgment_sidecars_table(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    lines = [
        "",
        "| document / sidecar | repairable | judgment | judgment refs | states |",
        "| --- | ---: | ---: | --- | --- |",
    ]
    for row in rows[:_MAX_INLINE_SIDECAR_ROWS]:
        target = (
            f"`{_md_cell(row['document'])}`"
            if row.get("document")
            else f"`{_md_cell(row.get('sidecar'))}` (cardless)"
        )
        states = _md_cell(
            ", ".join(f"{k}={v}" for k, v in sorted(_mapping(row.get("states")).items()))
        )
        lines.append(
            f"| {target} | {row.get('repairableCount', 0)} | "
            f"{row.get('judgmentCount', 0)} | {_judgment_refs_cell(row)} | {states} |"
        )
    extra_rows = len(rows) - _MAX_INLINE_SIDECAR_ROWS
    if extra_rows > 0:
        lines.append(f"\n+{extra_rows} more judgment sidecars in `curation-bundle.json`.")
    return lines


def _reference_anchors_section(ref: Mapping[str, Any]) -> list[str]:
    stale = int(ref.get("staleCount", 0) or 0)
    cardless = [str(p) for p in ref.get("cardlessSidecars") or ()]
    if stale == 0 and not cardless:
        return []
    denom = int(ref.get("denominator", 0) or 0)
    repairable = int(ref.get("repairableCount", 0) or 0)
    judgment = int(ref.get("judgmentCount", 0) or 0)
    lines = [
        "### Stale reference anchors (R198.1)",
        "",
        f"- stale: **{stale}** / {denom} total "
        f"(repairable via `citation_fix`: **{repairable}**, manual judgment: **{judgment}**)",
    ]
    repairable_docs = [str(p) for p in ref.get("repairableDocuments") or ()]
    if repairable_docs:
        lines.append(
            _doc_list_bullet(
                "`citation_fix` repairable documents",
                repairable_docs,
                more_label="more in `curation-bundle.json`",
            )
        )
    judgment_rows = [
        one for one in _records(ref.get("bySidecar")) if int(one.get("judgmentCount", 0) or 0) > 0
    ]
    if judgment_rows:
        lines.extend(_judgment_sidecars_table(judgment_rows))
        lines.extend(_judgment_anchors_bullets(judgment_rows, total_judgment=judgment))
    if cardless:
        lines.append(
            _doc_list_bullet("cardless stale sidecars", cardless, more_label="more in JSON")
        )
    return [*lines, ""]


def _deferrals_section(deferrals: Mapping[str, Any]) -> list[str]:
    blocking = _records(deferrals.get("blocking"))
    warnings = _records(deferrals.get("warnings"))
    if not blocking and not warnings:
        return []
    lines = ["### Dependent deferrals (DFR-*)", ""]
    for one in blocking[:_MAX_INLINE_OBLIGATION_ROWS]:
        lines.append(_deferral_bullet("blocking", one))
    extra = len(blocking) - _MAX_INLINE_OBLIGATION_ROWS
    if extra > 0:
        lines.append(f"- (+{extra} more in `curation-bundle.json`)")
    if warnings:
        lines.append(
            f"- Non-blocking deferral warnings: {len(warnings)} "
            "(untouched by B..C; full list in `curation-bundle.json`)."
        )
    return [*lines, ""]


def _deferral_bullet(severity: str, one: Mapping[str, Any]) -> str:
    dfr_ids = [str(x) for x in one.get("deferralIds") or ()]
    dfr_label = ", ".join(f"`{x}`" for x in dfr_ids) if dfr_ids else "(none)"
    cond = _mapping(one.get("condition"))
    cond_parts = [f"{k}=`{v}`" for k in ("task", "file") if (v := cond.get(k))]
    cond_str = ", ".join(cond_parts)
    parts = [
        f"[{severity}] `{one.get('code')}`",
        f"`{one.get('recordId') or '(none)'}` (`{one.get('document') or '(none)'}`)",
        f"record `{one.get('recordPath')}`",
        f"deferral {dfr_label}",
    ]
    if one.get("owner"):
        parts.append(f"owner: {one['owner']}")
    if cond_str:
        parts.append(f"condition: {cond_str}")
    if one.get("passage"):
        parts.append(f"passage: {' '.join(str(one['passage']).split())}")
    return "- " + " | ".join(parts)


def _format_locator(locator: Any) -> str:
    loc = _mapping(locator)
    if not loc:
        return locator.strip() if isinstance(locator, str) and locator.strip() else "unknown"
    kind = str(loc.get("kind") or "")
    if kind == "symbol":
        return f"symbol:{loc.get('name') or ''}"
    if kind == "line_range":
        return f"line_range:{loc.get('start')}-{loc.get('end')}"
    return kind or "unknown"


def _format_unresolvable_target(link: Mapping[str, Any]) -> str:
    kind = str(link.get("kind") or "")
    target = str(link.get("path") or link.get("id") or "(unknown)")
    if kind == "anchor":
        return f"anchor:{target}@{_format_locator(link.get('locator'))}"
    prefix = kind if kind else "link"
    return f"{prefix}:{target}"


def _format_unresolvable_link(link: Mapping[str, Any]) -> str:
    label = _format_unresolvable_target(link)
    raw_reason = link.get("reason") or link.get("state") or "unresolvable"
    reason = " ".join(str(raw_reason).split())
    return f"`{label}` ({reason})"


def _unresolvable_links_line(one: Mapping[str, Any]) -> str | None:
    links = _records(one.get("unresolvableLinks"))
    if not links:
        return None
    shown = ", ".join(
        _format_unresolvable_link(link) for link in links[:_MAX_INLINE_UNRESOLVABLE_LINKS]
    )
    extra = len(links) - _MAX_INLINE_UNRESOLVABLE_LINKS
    suffix = f" (+{extra} more in JSON)" if extra > 0 else ""
    return f"  - Unresolvable at C (remove or update): {shown}{suffix}"


def _dependent_moved_label(one: Mapping[str, Any]) -> str:
    moved_names = [
        f"`{m.get('path') or m.get('id') or '(unknown)'}`"
        for m in _records(one.get("touchedMovedLinks"))
    ]
    return ", ".join(moved_names) if moved_names else "(own document changed)"


def _dependent_bullet(one: Mapping[str, Any]) -> str:
    by_str = ",".join(str(x) for x in one.get("touchedBy") or ()) or "stands_on"
    moved_str = _dependent_moved_label(one)
    other_cnt = int(one.get("otherMovedLinkCount", 0) or 0)
    other_part = f" (+{other_cnt} other moved links)" if other_cnt > 0 else ""
    dfr_ids = [str(x) for x in one.get("deferralIds") or ()]
    dfr_part = f" [deferred: {', '.join(dfr_ids)}]" if dfr_ids else ""
    return (
        f"- `{one.get('recordId')}` r{one.get('revision')} (`{one.get('document')}`) "
        f"[{by_str}]{dfr_part} | record `{one.get('recordPath')}` | "
        f"moved: {moved_str}{other_part}"
    )


def _dependents_footer_lines(extra: int, unrelated_stale: int, unverifiable: int) -> list[str]:
    lines: list[str] = []
    if extra > 0:
        lines.append(f"- (+{extra} more in `curation-bundle.json`)")
    if unrelated_stale > 0:
        lines.append(
            f"- Unrelated pre-existing stale dependents: {unrelated_stale} "
            "(untouched by B..C; do not churn)."
        )
    if unverifiable > 0:
        lines.append(f"- Unverifiable dependents: {unverifiable}.")
    return lines


def _dependents_section(
    touched: Sequence[Mapping[str, Any]],
    unrelated_stale: int,
    unverifiable: int,
) -> list[str]:
    if not touched and unrelated_stale == 0 and unverifiable == 0:
        return []
    lines = ["### Touched stale dependents", ""]
    if touched:
        lines.extend(
            [
                "Full `standsOnTargets` for `stands_on_patch` live in the bundle `report` JSON "
                "(`obligations.touchedStaleDependents`).",
                "",
            ]
        )
    for one in touched[:_MAX_INLINE_OBLIGATION_ROWS]:
        lines.append(_dependent_bullet(one))
        if unresolvable_line := _unresolvable_links_line(one):
            lines.append(unresolvable_line)
    lines.extend(
        _dependents_footer_lines(
            len(touched) - _MAX_INLINE_OBLIGATION_ROWS, unrelated_stale, unverifiable
        )
    )
    return [*lines, ""]


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _records(value: Any) -> list[Mapping[str, Any]]:
    return (
        [one for one in value or () if isinstance(one, Mapping)]
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes))
        else []
    )
