"""Deterministic pre-write and refusal-driven alignments for Phase 4 and Phase 5."""

from __future__ import annotations

import re
from typing import Any, Literal

from agents_remember.models.knowledge_files.history import InvariantRow
from agents_remember.models.knowledge_files.history_writer_checks import (
    invariant_revision_violation,
)

from ..assembler import HandoffDraft
from ..config import INVARIANT_KEEPABLE_FIELDS
from ..provenance import DispositionFlipRecord, ProvenanceLedger

_CLAUSE_MEANING_KEYS = ("statement", "title", "scope", "admission", "supersedes")
_KEPT_DISPOSITIONS = frozenset({"extended", "moved", "no_impact"})
_INV_ID_RE = re.compile(r"\b(INV-[A-Z0-9]+)\b")
_HISTORY_INDEX_RE = re.compile(r"^history\[(\d+)\]$")
_SCOPE_KEEP_FIELDS = ("applicability", "conditions", "exclusions")


def _extract_problem_subjects(problems: list[Any], draft: HandoffDraft) -> set[str]:
    subjects: set[str] = set()
    for problem in problems:
        if isinstance(problem, str):
            subjects.update(_INV_ID_RE.findall(problem))
            continue
        if not isinstance(problem, dict):
            continue
        where = str(problem.get("where") or "")
        message = str(problem.get("message") or "")
        subjects.update(_INV_ID_RE.findall(where))
        subjects.update(_INV_ID_RE.findall(message))
        idx_match = _HISTORY_INDEX_RE.match(where.strip())
        if idx_match:
            pos = int(idx_match.group(1)) - 1
            if 0 <= pos < len(draft.history) and isinstance(draft.history[pos], dict):
                subj = str(draft.history[pos].get("subject") or "").strip()
                if subj.startswith("INV-"):
                    subjects.add(subj)
    return subjects


def _as_kept_disposition(
    value: str,
) -> Literal["extended", "moved", "no_impact"] | None:
    if value == "extended":
        return "extended"
    if value == "moved":
        return "moved"
    if value == "no_impact":
        return "no_impact"
    return None


def _would_violate_kept_revision(
    subject: str, disposition: Literal["extended", "moved", "no_impact"], base_rev: int
) -> bool:
    """Confirm via AR's canonical history check that bumping revision violates a kept row."""

    row = InvariantRow.model_construct(
        id="ROW-000001",
        subject=subject,
        disposition=disposition,
        revision=base_rev + 1,
        items=(),
        covers=(),
        reason="revision-keep probe",
    )
    violation = invariant_revision_violation(
        row,
        base_revision=base_rev,
        candidate_revision=base_rev + 1,
    )
    return violation is not None


def _align_attached_entries(
    draft: HandoffDraft,
    subject: str,
    base_record: dict[str, Any] | None = None,
) -> tuple[list[str], dict[str, str]]:
    modified: list[str] = []
    originals: dict[str, str] = {}
    for entry in draft.entries:
        if not isinstance(entry, dict) or str(entry.get("invariant_id") or "").strip() != subject:
            continue
        entry_id = _strip_entry_meaning_fields(entry, base_record, originals)
        if entry_id is not None:
            modified.append(entry_id)
    return modified, originals


def _strip_entry_meaning_fields(
    entry: dict[str, Any],
    base_record: dict[str, Any] | None,
    originals: dict[str, str],
) -> str | None:
    keep = [str(key) for key in (entry.get("keep") or ()) if isinstance(key, str)]
    wrote_meaning = any(key in entry and entry[key] is not None for key in _CLAUSE_MEANING_KEYS)
    if not wrote_meaning and "statement" in keep:
        return None
    entry_id = str(entry.get("id") or "<unnamed>")
    statement = entry.get("statement")
    if isinstance(statement, str) and statement:
        originals[entry_id] = statement
    had_scope = "scope" in entry or bool(keep)
    for key in _CLAUSE_MEANING_KEYS:
        entry.pop(key, None)
    if "statement" not in keep:
        keep.append("statement")
    if had_scope:
        _backfill_scope_keep_fields(keep, base_record)
    entry["keep"] = sorted({k for k in keep if k in INVARIANT_KEEPABLE_FIELDS})
    return entry_id


def _backfill_scope_keep_fields(keep: list[str], base_record: dict[str, Any] | None) -> None:
    for name in _SCOPE_KEEP_FIELDS:
        if name in keep:
            continue
        if base_record is None or base_record.get(name) not in (None, "", [], {}):
            keep.append(name)


def align_kb_revision_kept_rows(
    draft: HandoffDraft,
    problems: list[Any],
    provenance: ProvenanceLedger,
    *,
    stored_base_by_id: dict[str, dict[str, Any]] | None = None,
    forced_log: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Keep stored K_B meaning when attached entries overwrite a kept invariant row's meaning."""

    bases = stored_base_by_id or {}
    problem_subjects = _extract_problem_subjects(problems, draft)
    aligned: list[str] = []
    for row in draft.history:
        if not isinstance(row, dict):
            continue
        subject = str(row.get("subject") or "").strip()
        kept_disposition = _as_kept_disposition(str(row.get("disposition") or "").strip().lower())
        if not subject.startswith("INV-") or kept_disposition is None:
            continue
        if problem_subjects and subject not in problem_subjects:
            continue
        base_rec = bases.get(subject)
        base_rev = int((base_rec or {}).get("revision") or 1)
        if not _would_violate_kept_revision(subject, kept_disposition, base_rev):
            continue
        modified, originals = _align_attached_entries(draft, subject, base_rec)
        if not modified:
            continue
        aligned.append(subject)
        event = {
            "rule": "ar_mik_r21_extended_clause_keep_statement",
            "invariant_id": subject,
            "subject": subject,
            "disposition": kept_disposition,
            "kept_kb_revision": base_rev,
            "modified_entry_ids": modified,
            "original_statements": originals,
        }
        provenance.deterministic_alignments.append(event)
        if forced_log is not None:
            forced_log.append(event)
    return aligned


def align_unreanchored_moved_rows(
    draft: HandoffDraft,
    problems: list[Any],
    provenance: ProvenanceLedger,
) -> list[str]:
    """Reclassify moved rows refused because covered anchors are already unchanged at K_C."""

    moved_problem_subjects = _unreanchored_moved_subjects(problems, draft)
    if not moved_problem_subjects:
        return []
    attached_invs = {
        str(entry.get("invariant_id") or "").strip()
        for entry in draft.entries
        if isinstance(entry, dict) and entry.get("invariant_id")
    }
    aligned: list[str] = []
    for row in draft.history:
        if not isinstance(row, dict):
            continue
        subject = str(row.get("subject") or "").strip()
        disposition = str(row.get("disposition") or "").strip().lower()
        if (
            subject not in moved_problem_subjects
            or disposition != "moved"
            or subject in attached_invs
        ):
            continue
        row["disposition"] = "no_impact"
        row.pop("covers", None)
        row.pop("effect", None)
        aligned.append(subject)
        provenance.record_flip(
            DispositionFlipRecord(
                phase="phase4_alignments",
                subject=subject,
                before_disposition="moved",
                after_disposition="no_impact",
                trigger="phase4_unreanchored_moved_to_no_impact",
                fresh_call_id="deterministic_alignment",
                fresh_prompt_sha256="",
            )
        )
        provenance.deterministic_alignments.append(
            {
                "kind": "phase4_unreanchored_moved_to_no_impact",
                "subject": subject,
                "before_disposition": "moved",
                "after_disposition": "no_impact",
            }
        )
    return aligned


def _unreanchored_moved_subjects(problems: list[Any], draft: HandoffDraft) -> set[str]:
    subjects: set[str] = set()
    for problem in problems:
        text = (
            problem
            if isinstance(problem, str)
            else f"{problem.get('where', '')} {problem.get('message', '')}"
        )
        lower = text.lower()
        if "moved" in lower and ("reanchor" in lower or "unchanged" in lower or "rule 3" in lower):
            subjects.update(_extract_problem_subjects([problem], draft))
    return subjects


def cleanup_superseded_same_file_hunks(
    draft: HandoffDraft,
    dry_run_reply: dict[str, Any],
    same_file_emitted_entry_ids: dict[str, list[str]],
    provenance: ProvenanceLedger,
) -> list[str]:
    """Remove redundant unexplained-hunk rows superseded by same-file attached entries."""

    if not same_file_emitted_entry_ids:
        return []
    active_entry_ids = {
        str(entry.get("id") or "").strip()
        for entry in draft.entries
        if isinstance(entry, dict) and entry.get("id")
    }
    has_active_sf = any(
        eid in active_entry_ids for ids in same_file_emitted_entry_ids.values() for eid in ids
    )
    if not has_active_sf:
        return []
    superseded = _superseded_hunk_subjects(dry_run_reply)
    removed: list[str] = []
    for subject in sorted(superseded):
        row = _find_history_row(draft, subject)
        if row is not None and str(row.get("disposition") or "") == "no_invariant":
            draft.remove_history(subject)
            removed.append(subject)
    if removed:
        provenance.deterministic_alignments.append(
            {
                "kind": "phase4_dryrun_hunk_supersede_cleanup",
                "removed_subjects": removed,
            }
        )
    return removed


def _superseded_hunk_subjects(reply: dict[str, Any]) -> set[str]:
    found: set[str] = set()
    for key in ("violations", "problems", "details", "blocking"):
        for item in reply.get(key) or ():
            text = item if isinstance(item, str) else str(item.get("message") or "")
            if "supersed" in text.lower() or "already covered" in text.lower():
                where = "" if isinstance(item, str) else str(item.get("where") or "")
                for token in (where, text):
                    for part in token.split():
                        cleaned = part.strip(".,:;()[]'\"")
                        if cleaned.startswith(("hunk:", "file:")):
                            found.add(cleaned)
    return found


def _find_history_row(draft: HandoffDraft, subject: str) -> dict[str, Any] | None:
    for row in draft.history:
        if isinstance(row, dict) and str(row.get("subject") or "").strip() == subject:
            return row
    return None


__all__ = [
    "align_kb_revision_kept_rows",
    "align_unreanchored_moved_rows",
    "cleanup_superseded_same_file_hunks",
]
