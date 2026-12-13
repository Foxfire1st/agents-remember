"""Stage 2A validation helpers for invariants, same-file screening, entries, and unexplained hunks."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .stage2_knowledge import _Stage2AContext

from agents_remember.application.knowledge_writer.handoff import (
    read_handoff_shapes,
    read_locator,
)
from agents_remember.application.knowledge_writer.record_keep import (
    KEEPABLE_FIELDS,
    read_entry_keep_and_scope,
)
from agents_remember.models.knowledge.effect import ADMITTED_EFFECT_LABELS

from .alignments import sanitize_keep_row, validate_history_because
from .assembler import ProvenanceLedger
from .batching import validate_quote_grounding
from .prompts import ENTRY_KEEP_NOTE, INVARIANT_CRITERIA, LEAF_INVARIANT_DISPOSITIONS

_VALID_EFFECTS = frozenset(ADMITTED_EFFECT_LABELS)
_VALID_INV_DISPOSITIONS = frozenset(LEAF_INVARIANT_DISPOSITIONS)
_VALID_SAME_FILE_VERDICTS = frozenset({"not_affected", "changed", "extended"})
_VALID_UNEXPLAINED_DECISIONS = frozenset({"no_invariant", "attach", "author"})
_VALID_INV_CRITERIA = frozenset(INVARIANT_CRITERIA)
_STATEMENT_KEEP_FIELD = next(f for f in sorted(KEEPABLE_FIELDS["invariant"]) if f == "statement")


def _answer_effect(ans: Mapping[str, Any]) -> str:
    raw_h = ans.get("history_row")
    if isinstance(raw_h, Mapping) and str(raw_h.get("effect") or "").strip():
        return str(raw_h["effect"]).strip()
    return str(ans.get("effect") or "").strip()


def _validate_invariant_reply(
    ans: Mapping[str, Any], evidence: tuple[str, dict[str, str], list[str]], *, check_quotes: bool
) -> str | None:
    rec_corpus, diff_map, _ = evidence
    disp = str(ans.get("disposition") or "").strip().lower()
    if disp not in _VALID_INV_DISPOSITIONS:
        return f"invalid invariant disposition {disp!r}; expected one of {sorted(_VALID_INV_DISPOSITIONS)}"
    errors: list[str] = []
    if disp == "changed" and _answer_effect(ans) not in _VALID_EFFECTS:
        errors.append(f"disposition='changed' requires valid effect in {sorted(_VALID_EFFECTS)}")
    if disp in ("changed", "extended"):
        if check_quotes:
            diff_q = str(ans.get("diff_quote") or "")
            rec_q = str(ans.get("record_quote") or ans.get("invariant_quote") or "")
            if not (
                validate_quote_grounding(diff_q, diff_map, is_diff=True)
                and validate_quote_grounding(rec_q, rec_corpus, is_diff=False)
            ):
                errors.append(f"disposition={disp!r} requires verbatim diff_quote and record_quote")
        if entry_err := _validate_stage2a_entries(
            ans.get("entries"), str(ans.get("id") or "invariant")
        ):
            errors.append(entry_err)
    if isinstance(ans.get("history_row"), Mapping) and (
        because_err := validate_history_because(
            ans["history_row"], str(ans.get("id") or "invariant")
        )
    ):
        errors.append(because_err)
    return "; ".join(errors) if errors else None


def _raw_entries(raw: Any) -> list[dict[str, Any]]:
    return [dict(x) for x in (raw or ()) if isinstance(x, dict)]


def _sanitized_records(raw: Any, base: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [
        sanitize_keep_row(x, base, kind="invariant") for x in (raw or ()) if isinstance(x, dict)
    ]


def normalize_invariant_effect(row: dict[str, Any], disp: str) -> None:
    """Apply AR's canonical ``InvariantRow`` effect rules without coercing missing changed effect."""
    if disp == "changed":
        eff = str(row.get("effect") or "").strip()
        if eff in _VALID_EFFECTS:
            row["effect"] = eff
        else:
            row.pop("effect", None)
        return
    if disp == "deleted":
        eff = row.get("effect")
        has_removed = any(
            isinstance(c, dict) and c.get("removed") for c in (row.get("covers") or ())
        )
        if (eff is not None and str(eff) != "retire") or (eff is None and not has_removed):
            row["effect"] = "retire"
        return
    row.pop("effect", None)


def _strip_moved_handoff_covers(
    row: dict[str, Any], inv_id: str, provenance: ProvenanceLedger | None
) -> None:
    raw_covers = row.get("covers")
    if not isinstance(raw_covers, list):
        return
    kept: list[Any] = []
    for cov in raw_covers:
        ref = str(cov.get("handoff") or "").strip() if isinstance(cov, dict) else ""
        if ref:
            if provenance is not None:
                provenance.deterministic_alignments.append(
                    {"kind": "strip_dangling_handoff_cover", "subject": inv_id, "handoff": ref}
                )
            continue
        kept.append(cov)
    if kept:
        row["covers"] = kept
    else:
        row.pop("covers", None)


def _validate_same_file_reply(
    ctx: _Stage2AContext, item: Mapping[str, Any], ans: Mapping[str, Any], *, check_quotes: bool
) -> str | None:
    verdict = str(ans.get("verdict") or "").strip().lower()
    if verdict not in _VALID_SAME_FILE_VERDICTS:
        return f"invalid same_file verdict {verdict!r}; expected not_affected|changed|extended"
    errors: list[str] = []
    if verdict == "changed" and _answer_effect(ans) not in _VALID_EFFECTS:
        errors.append(
            f"same_file verdict='changed' requires valid effect in {sorted(_VALID_EFFECTS)}"
        )
    if verdict in ("changed", "extended"):
        if check_quotes:
            path, brief = str(item["path"]), item["invariant"]
            base = ctx.result.stored_base_by_id.get(str(brief["id"]))
            diff_q = str(ans.get("diff_quote") or "")
            rec_q = str(ans.get("record_quote") or ans.get("invariant_quote") or "")
            if not (
                validate_quote_grounding(diff_q, ctx.stage0.file_diffs.get(path, ""), is_diff=True)
                and validate_quote_grounding(rec_q, quote_corpus(brief, base), is_diff=False)
            ):
                errors.append(
                    f"same_file verdict={verdict!r} requires verbatim diff_quote and record_quote"
                )
        if entry_err := _validate_stage2a_entries(ans.get("entries"), str(item["id"])):
            errors.append(entry_err)
    if isinstance(ans.get("history_row"), Mapping) and (
        because_err := validate_history_because(ans["history_row"], str(item["id"]))
    ):
        errors.append(because_err)
    return "; ".join(errors) if errors else None


def _has_attach_entry(ans: Mapping[str, Any]) -> bool:
    return any(
        isinstance(e, Mapping) and str(e.get("invariant_id") or "").strip()
        for e in (ans.get("entries") or ())
    )


def _validate_entry_targets(targets: Any, subj: str) -> str | None:
    if not isinstance(targets, list) or not targets:
        return f"entry for {subj!r} requires non-empty list 'target'"
    for idx, target in enumerate(targets, start=1):
        if not isinstance(target, Mapping):
            return f"entry for {subj!r} target[{idx}] must be a JSON object"
        loc = target.get("locator")
        if isinstance(loc, Mapping) and "path" in loc:
            return (
                f"entry for {subj!r} target[{idx}] must place 'path' at top level of the target "
                'object ({"path": "...", "locator": {"kind": ...}}), NEVER inside \'locator\''
            )
        if not str(target.get("path") or "").strip():
            return f"entry for {subj!r} target[{idx}] requires non-blank top-level 'path'"
        loc_res = read_locator(loc)
        if isinstance(loc_res, str):
            shapes = read_locator(None)
            suffix = f" ({shapes})" if isinstance(shapes, str) and shapes not in loc_res else ""
            return (
                f"entry for {subj!r} target[{idx}] invalid locator (got locator={loc!r}): "
                f"{loc_res}{suffix}"
            )
    return None


def _normalize_unchanged_entry_keep(
    entry: dict[str, Any], subj: str, provenance: ProvenanceLedger
) -> dict[str, Any]:
    """Deterministically set ``keep: ['statement']`` on unchanged-statement attach/extended."""
    if not str(entry.get("invariant_id") or "").strip():
        return entry
    if str(entry.get("statement") or "").strip():
        return entry
    existing_keep = [str(k) for k in (entry.get("keep") or ()) if isinstance(k, str)]
    if _STATEMENT_KEEP_FIELD in existing_keep:
        return entry
    updated = {**entry, "keep": sorted({*existing_keep, _STATEMENT_KEEP_FIELD})}
    provenance.deterministic_alignments.append(
        {
            "kind": "normalize_unchanged_entry_keep",
            "subject": subj,
            "entry_id": str(entry.get("id") or ""),
            "added_keep": _STATEMENT_KEEP_FIELD,
        }
    )
    return updated


def _validate_entry_shape(entry: Any, subj: str) -> str | None:
    if not isinstance(entry, Mapping):
        return f"entry for {subj!r} must be a JSON object"
    if entry.get("target") is not None and (
        err := _validate_entry_targets(entry.get("target"), subj)
    ):
        return err
    doc, problems = read_handoff_shapes({"entries": [dict(entry)]})
    msgs = [f"{p.where}: {p.message}" for p in problems]
    keep_hint = False
    for parsed in (*doc.entries, *doc.rulings):
        _, _, _, keep_issues = read_entry_keep_and_scope(
            entry, parsed, f"entries[1] ({parsed.entry_id})"
        )
        for where, msg in keep_issues:
            msgs.append(f"{where}: {msg}")
            if "statement" in msg.lower() or "keep" in msg.lower():
                keep_hint = True
    if msgs:
        suffix = f" — {ENTRY_KEEP_NOTE.strip()}" if keep_hint else ""
        return f"entry for {subj!r} failed AR handoff shape check: {'; '.join(msgs)}{suffix}"
    return None


def _validate_stage2a_entries(entries: Any, subj: str) -> str | None:
    if entries is None:
        return None
    if not isinstance(entries, list):
        return f"entries for {subj!r} must be a JSON list"
    errors = [err for e in entries if (err := _validate_entry_shape(e, subj))]
    return "; ".join(errors) if errors else None


def _validate_author_entry(entry: Any, subj: str) -> str | None:
    if not isinstance(entry, Mapping):
        return f"author entry for {subj!r} must be a JSON object"
    errors: list[str] = []
    if str(entry.get("invariant_id") or "").strip():
        errors.append(
            f"author entry for {subj!r} must OMIT 'invariant_id' (writer mints INV-XXXXXX)"
        )
    if not str(entry.get("title") or "").strip() or not str(entry.get("statement") or "").strip():
        errors.append(f"author entry for {subj!r} requires non-blank 'title' and 'statement'")
    if not isinstance(entry.get("scope"), Mapping):
        errors.append(f"author entry for {subj!r} requires object 'scope'")
    if err := _validate_author_admission(entry.get("admission"), subj):
        errors.append(err)
    if err := _validate_entry_targets(entry.get("target"), subj) or _validate_entry_shape(
        entry, subj
    ):
        errors.append(err)
    return "; ".join(errors) if errors else None


def _validate_author_admission(admission: Any, subj: str) -> str | None:
    if not isinstance(admission, Mapping):
        return (
            f"author entry for {subj!r} requires object admission "
            f'{"{"}"criteria": [...], "justification": "<one sentence>"{"}"}'
        )
    criteria = admission.get("criteria")
    just = str(admission.get("justification") or "").strip()
    if (
        not isinstance(criteria, list)
        or not criteria
        or not all(str(c) in _VALID_INV_CRITERIA for c in criteria)
        or not just
    ):
        return (
            f"author entry for {subj!r} admission requires non-empty criteria in "
            f"{sorted(_VALID_INV_CRITERIA)} and non-blank justification"
        )
    return None


def _validate_attach_entries(
    entries: Any, subj: str, known_inv_ids: frozenset[str] | None
) -> str | None:
    if not isinstance(entries, list) or not entries:
        return f"attach decision for {subj!r} requires at least one entry in entries[]"
    for entry in entries:
        inv_id = str(entry.get("invariant_id") or "").strip() if isinstance(entry, Mapping) else ""
        if not inv_id or (known_inv_ids is not None and inv_id not in known_inv_ids):
            return f"attach entry for {subj!r} requires an existing stored invariant_id"
        if err := _validate_entry_shape(entry, subj):
            return err
    return None


def _validate_unexplained_payload(
    decision: str,
    ans: Mapping[str, Any],
    subj: str,
    known_inv_ids: frozenset[str] | None,
) -> str | None:
    entries = ans.get("entries") or ()
    if decision == "no_invariant":
        return (
            f"no_invariant decision for {subj!r} must emit NO entries[] or records[]"
            if (entries or ans.get("records"))
            else None
        )
    if decision == "attach":
        return _validate_attach_entries(entries, subj, known_inv_ids)
    if decision != "author":
        return None
    if ans.get("records"):
        return f"author decision for {subj!r} must emit entries[] ONLY with NO records[] item"
    if not isinstance(entries, list) or not entries:
        return f"author decision for {subj!r} requires at least one entry in entries[]"
    return next((err for e in entries if (err := _validate_author_entry(e, subj))), None)


def _validate_unexplained_reply(
    item: Mapping[str, Any],
    ans: Mapping[str, Any],
    *,
    known_inv_ids: frozenset[str] | None = None,
) -> str | None:
    decision = str(ans.get("decision") or "").strip().lower()
    if decision not in _VALID_UNEXPLAINED_DECISIONS:
        return f"invalid unexplained decision {decision!r}; expected no_invariant|attach|author"
    subj = str(item["id"])
    errors: list[str] = []
    if err := _validate_unexplained_payload(decision, ans, subj, known_inv_ids):
        errors.append(err)
    has_attach = decision == "attach" and _has_attach_entry(ans)
    for row in ans.get("history_rows") or ():
        if not isinstance(row, dict):
            continue
        rsubj = str(row.get("subject") or "").strip()
        if rsubj not in ("", subj):
            errors.append(
                f"unexplained reply may only emit history_rows for {subj!r}, not {rsubj!r}"
            )
        rdisp = str(row.get("disposition") or "").strip().lower()
        rsubj_eff = rsubj or subj
        if rsubj_eff.startswith(("hunk:", "file:")) and rdisp != "no_invariant" and not has_attach:
            kind_tok = "file" if rsubj_eff.startswith("file:") else "hunk"
            errors.append(
                f"unexplained {kind_tok} row for {subj!r} only admits disposition='no_invariant' "
                f"(got {rdisp!r}; emit no {kind_tok}:* history_row on {decision!r})"
            )
    return "; ".join(errors) if errors else None


def quote_corpus(brief: Mapping[str, Any] | None, base: Mapping[str, Any] | None) -> str:
    """Build raw field-text corpus for verbatim invariant record quote verification."""
    parts: list[str] = []
    for src in (brief, base):
        if isinstance(src, Mapping):
            parts.extend(
                str(src[k])
                for k in ("title", "statement", "applicability")
                if isinstance(src.get(k), str) and str(src[k]).strip()
            )
            for k in ("conditions", "exclusions"):
                if isinstance(src.get(k), list):
                    parts.extend(str(x) for x in src[k] if str(x).strip())
    return "\n".join(parts)
