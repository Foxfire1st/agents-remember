"""The 7 proven deterministic AR closure alignments for guided curation handoffs."""

from __future__ import annotations

import copy
import json
import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, TypeAdapter, ValidationError

from agents_remember.application.knowledge_writer.handoff import (
    WRITER_OWNED_FIELDS,
    CoverRequest,
    read_locator,
)
from agents_remember.application.knowledge_writer.record_keep import KEEPABLE_FIELDS
from agents_remember.application.knowledge_writer.stands_on_patch import parse_patch_target
from agents_remember.memory_quality.knowledge_validator.family_routes import route_covers
from agents_remember.models.knowledge_files.history import (
    MOVED_REANCHOR_REQUIREMENT,
    Because,
    InvariantRow,
)
from agents_remember.models.knowledge_files.history_writer_checks import (
    invariant_revision_violation,
)

from .assembler import (
    HANDOFF_RECORD_KEYS,
    HANDOFF_ROW_KEYS,
    DispositionFlipRecord,
    HandoffDraft,
    ProvenanceItem,
    ProvenanceLedger,
    deterministic_record_key,
    normalize_history_row_for_handoff,
    normalize_record_for_handoff,
)

_INV_ID_RE = re.compile(r"\b(INV-[A-Z0-9]+)\b")
_HISTORY_IDX_RE = re.compile(r"^history\[(\d+)\]$")
_CLAUSE_MEANING_KEYS = ("statement", "title", "scope", "admission", "supersedes")
_SCOPE_KEEP_FIELDS = ("applicability", "conditions", "exclusions")
_TOP_LEVEL_WRITER_OWNED = WRITER_OWNED_FIELDS - frozenset({"id"})
_PATCH_OWNED_FIELDS = _TOP_LEVEL_WRITER_OWNED | frozenset({"blob", "content", "state", "position"})
_RECORD_PREFIXES = ("INV-", "FAM-", "DEP-", "DPD-", "WKN-", "DEC-", "DES-", "ARC-")
_HANDOFF_COVER_KEY = next(f for f in CoverRequest.__dataclass_fields__ if f == "handoff")
_BECAUSE_TUPLE_ADAPTER: TypeAdapter[tuple[Because, ...]] = TypeAdapter(
    Annotated[tuple[Because, ...], Field(min_length=1)]
)


def validate_history_because(row: Mapping[str, Any], subj: str) -> str | None:
    """Validate optional ``because`` against AR's canonical ``tuple[Because, ...]`` (min 1)."""
    if "because" not in row or row.get("because") is None:
        return None
    raw = row.get("because")
    if not isinstance(raw, list):
        return (
            f"history_row for {subj!r} 'because' must be a non-empty JSON list of "
            "DEC-XXXXXX decision IDs or RequirementReference dicts; omit 'because' and put "
            "prose explanations in 'reason'"
        )
    try:
        _BECAUSE_TUPLE_ADAPTER.validate_python(raw)
    except ValidationError as error:
        return (
            f"history_row for {subj!r} invalid 'because' ({error}); omit 'because' unless citing "
            "DEC-XXXXXX decision IDs or RequirementReference dicts and put prose in 'reason'"
        )
    return None


def strip_writer_owned_fields(record: dict[str, Any]) -> dict[str, Any]:
    """Strip AR's writer-owned fields from ``record['fields']`` and top-level metadata."""
    cleaned = copy.deepcopy(record)
    for name in _TOP_LEVEL_WRITER_OWNED:
        cleaned.pop(name, None)
    if isinstance(cleaned.get("fields"), dict):
        cleaned["fields"] = {
            k: v for k, v in cleaned["fields"].items() if k not in WRITER_OWNED_FIELDS
        }
    return cleaned


def _supplied_field_names(cleaned: Mapping[str, Any]) -> set[str]:
    fields = cleaned.get("fields")
    supplied = set(fields) if isinstance(fields, dict) else set(cleaned)
    scope = cleaned.get("scope")
    if isinstance(scope, dict):
        supplied |= set(scope)
    return supplied


def sanitize_keep_row(
    row: dict[str, Any], base_record: dict[str, Any] | None, *, kind: str = "invariant"
) -> dict[str, Any]:
    """Normalize ``keep`` against ``base_record`` using AR's public ``KEEPABLE_FIELDS``."""
    allow = KEEPABLE_FIELDS.get(kind, frozenset())
    cleaned = strip_writer_owned_fields(row)
    if base_record is not None and str(base_record.get("status") or "").lower() == "retired":
        cleaned.pop("keep", None)
        return cleaned
    supplied = _supplied_field_names(cleaned)
    keep = {
        k
        for k in (cleaned.get("keep") or ())
        if isinstance(k, str) and k in allow and k not in supplied and _base_has(base_record, k)
    }
    if base_record is not None:
        keep.update(k for k in allow if k not in supplied and _base_has(base_record, k))
    if keep:
        cleaned["keep"] = sorted(keep)
    else:
        cleaned.pop("keep", None)
    return cleaned


def _load_stored_record_base(memory_root: Path, rec_id: str, kind: str) -> dict[str, Any] | None:
    subdir = {"family": "families", "invariant": "invariants"}.get(kind)
    if not subdir or not rec_id:
        return None
    rec_dir = memory_root / "knowledge" / subdir
    if not rec_dir.is_dir():
        return None
    for candidate in sorted(rec_dir.glob(f"{rec_id}*.json")):
        try:
            raw = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(raw, dict) and str(raw.get("id") or "") == rec_id:
            return raw
    return None


def sanitize_record_for_store(
    row: dict[str, Any],
    memory_root: Path,
    *,
    fallback_base: dict[str, Any] | None = None,
    default_kind: str = "",
) -> dict[str, Any]:
    """Sanitize a record against its stored AR base (looked up by ``row['id']``)."""
    rec_id = str(row.get("id") or "").strip()
    kind = str(row.get("kind") or default_kind).strip().lower()
    if not kind:
        if rec_id.startswith("FAM-"):
            kind = "family"
        elif rec_id.startswith("INV-"):
            kind = "invariant"
    if kind not in KEEPABLE_FIELDS:
        return strip_writer_owned_fields(row)
    base = (
        fallback_base
        if fallback_base is not None and str(fallback_base.get("id") or "") == rec_id
        else _load_stored_record_base(memory_root, rec_id, kind)
    )
    return sanitize_keep_row(row, base, kind=kind)


def _strip_dangling_handoff_covers(
    row: dict[str, Any],
    subj: str,
    valid_ids: set[str],
    events: list[dict[str, Any]],
    provenance: ProvenanceLedger | None,
) -> None:
    raw_covers = row.get("covers")
    if not isinstance(raw_covers, list):
        return
    kept: list[Any] = []
    for cov in raw_covers:
        ref = str(cov.get("handoff") or "").strip() if isinstance(cov, dict) else ""
        if ref and ref not in valid_ids:
            ev = {"kind": "strip_dangling_handoff_cover", "subject": subj, "handoff": ref}
            events.append(ev)
            if provenance is not None:
                provenance.deterministic_alignments.append(ev)
            continue
        kept.append(cov)
    if len(kept) != len(raw_covers):
        if kept:
            row["covers"] = kept
        else:
            row.pop("covers", None)


def sync_attached_invariant_covers(
    draft: HandoffDraft,
    provenance: ProvenanceLedger | None = None,
    *,
    allow_disposition_flip: bool = True,
) -> list[dict[str, Any]]:
    """Cover attached entries via ``{"handoff": id}``, optionally promote, and drop dangling."""
    events: list[dict[str, Any]] = []
    history = {
        str(r.get("subject") or "").strip(): r
        for r in draft.history
        if str(r.get("subject") or "").strip().startswith("INV-")
    }
    valid_by_inv: dict[str, set[str]] = {}
    for entry in draft.entries:
        inv_id = str(entry.get("invariant_id") or "").strip()
        eid = str(entry.get("id") or "").strip()
        if inv_id.startswith("INV-") and eid:
            valid_by_inv.setdefault(inv_id, set()).add(eid)
            if inv_id in history:
                ev = _sync_one_cover(
                    history[inv_id], inv_id, eid, allow_disposition_flip=allow_disposition_flip
                )
                if ev is not None:
                    events.append(ev)
                    if provenance is not None:
                        provenance.deterministic_alignments.append(ev)
    for subj, row in history.items():
        _strip_dangling_handoff_covers(row, subj, valid_by_inv.get(subj, set()), events, provenance)
    return events


def align_kb_revision_kept_rows(
    draft: HandoffDraft,
    problems: list[Any],
    provenance: ProvenanceLedger,
    *,
    stored_base_by_id: Mapping[str, dict[str, Any]] | None = None,
) -> list[str]:
    """Strip accidental meaning overwrites on kept K_B rows via AR's history check."""
    bases = stored_base_by_id or {}
    problem_subjects = _extract_problem_subjects(problems, draft)
    aligned: list[str] = []
    for row in draft.history:
        subject = str(row.get("subject") or "").strip()
        disp = _as_kept_disposition(str(row.get("disposition") or "").strip().lower())
        if not subject.startswith("INV-") or disp is None:
            continue
        if problem_subjects and subject not in problem_subjects:
            continue
        base_rec = bases.get(subject)
        if not _violates_kept_rev(subject, disp, int((base_rec or {}).get("revision") or 1)):
            continue
        modified = [
            eid
            for e in draft.entries
            if str(e.get("invariant_id") or "").strip() == subject
            and (eid := _strip_entry_meaning(e, base_rec))
        ]
        if modified:
            aligned.append(subject)
            provenance.deterministic_alignments.append(
                {"kind": "kb_revision_kept_align", "subject": subject, "modified_entries": modified}
            )
    return aligned


def sync_family_member_routes(
    draft: HandoffDraft,
    *,
    memory_root: Path,
    code_root: Path | None = None,
    provenance: ProvenanceLedger | None = None,
    allow_disposition_flip: bool = True,
) -> list[dict[str, Any]]:
    """Extend stored family routes via AR's ``route_covers`` and normalize ``examined[]``."""
    events: list[dict[str, Any]] = []
    _normalize_family_examined(draft, events, provenance)
    families_dir = memory_root / "knowledge" / "families"
    member_paths = _member_entry_paths(draft)
    if not families_dir.is_dir() or not member_paths:
        return events
    env = _FamilySyncEnv(
        draft=draft,
        recs={
            str(r.get("id") or "").strip(): r for r in draft.records if r.get("kind") == "family"
        },
        hist={
            str(r.get("subject") or "").strip(): r
            for r in draft.history
            if str(r.get("subject") or "").strip().startswith("FAM-")
        },
        member_paths=member_paths,
        code_root=code_root,
        provenance=provenance,
        allow_disposition_flip=allow_disposition_flip,
    )
    for fam_file in sorted(families_dir.glob("FAM-*.json")):
        ev = _sync_one_family_file(env, fam_file)
        if ev is not None:
            events.append(ev)
    return events


def align_unreanchored_moved_rows(
    draft: HandoffDraft, problems: list[Any], provenance: ProvenanceLedger
) -> list[str]:
    """Reclassify ``moved`` refused by AR's canonical re-anchor requirement -> ``no_impact``."""
    canonical = MOVED_REANCHOR_REQUIREMENT.lower()
    subjects: set[str] = set()
    for p in problems:
        low = (p if isinstance(p, str) else f"{p.get('where', '')} {p.get('message', '')}").lower()
        if canonical in low:
            subjects.update(_extract_problem_subjects([p], draft))
    attached = {
        str(e.get("invariant_id") or "").strip() for e in draft.entries if e.get("invariant_id")
    }
    aligned: list[str] = []
    for row in draft.history:
        subj = str(row.get("subject") or "").strip()
        if (
            subj in subjects
            and str(row.get("disposition") or "").lower() == "moved"
            and subj not in attached
        ):
            row["disposition"] = "no_impact"
            raw_covers = row.get("covers")
            if isinstance(raw_covers, list):
                kept = [
                    c
                    for c in raw_covers
                    if not (isinstance(c, dict) and str(c.get(_HANDOFF_COVER_KEY) or "").strip())
                ]
                if kept:
                    row["covers"] = kept
                else:
                    row.pop("covers", None)
            row.pop("effect", None)
            aligned.append(subj)
            provenance.baseline_dispositions[subj] = "no_impact"
            provenance.deterministic_alignments.append(
                {"kind": "unreanchored_moved_to_no_impact", "subject": subj}
            )
            provenance.record_flip(
                DispositionFlipRecord(
                    "stage3_alignment",
                    subj,
                    "moved",
                    "no_impact",
                    "unreanchored_moved_to_no_impact",
                    "deterministic_alignment",
                    "",
                )
            )
    return aligned


def sanitize_new_record_admission_criteria(
    draft: HandoffDraft, *, provenance: ProvenanceLedger | None = None
) -> int:
    """Strip unsupported ``spans_locations`` / ``guarded_by_test`` on new invariants."""
    realizes, proved = _index_criteria_evidence(draft.entries)
    fixed = 0
    for entry in draft.entries:
        if entry.get("invariant_id") or str(entry.get("kind") or "clause").lower() != "clause":
            continue
        adm, eid = entry.get("admission"), str(entry.get("id") or "").strip()
        if eid and isinstance(adm, dict) and isinstance(adm.get("criteria"), list):
            files = realizes.get(eid, set()) | realizes.get(f"handoff:{eid}", set())
            has_proof = eid in proved or f"handoff:{eid}" in proved
            fixed += _clean_criteria(adm, eid, len(files), has_proof, provenance)
    return fixed


def _merge_unresolvable_removals(removals: list[Any], unresolvable_links: list[Any]) -> list[Any]:
    out = list(removals)
    seen_keys: set[tuple[Any, ...]] = set()
    for existing_rem in out:
        parsed, err = parse_patch_target(existing_rem, read_locator)
        if err is None and parsed is not None:
            seen_keys.add(parsed.exact_key)
    for desc in (_to_remove_descriptor(x) for x in unresolvable_links):
        if desc is None:
            continue
        parsed, err = parse_patch_target(desc, read_locator)
        if err is None and parsed is not None:
            if parsed.exact_key not in seen_keys:
                seen_keys.add(parsed.exact_key)
                out.append(parsed.descriptor)
        elif desc not in out:
            out.append(desc)
    return out


def sanitize_dependent_record(
    record: dict[str, Any],
    dependent_id: str,
    document: str,
    *,
    leaf_id: str,
    unresolvable_links: list[Any] | None = None,
) -> dict[str, Any]:
    """Strip writer-owned fields, enforce ``stands_on_patch`` exclusion, and pin ``confirmed``."""
    cleaned = strip_writer_owned_fields(record)
    cleaned.update(
        {
            "kind": "dependent",
            "id": dependent_id,
            "key": str(cleaned.get("key") or f"dep-{dependent_id.lower()}"),
        }
    )
    fields = dict(cleaned.get("fields") or {}) if isinstance(cleaned.get("fields"), dict) else {}
    fields["document"] = document
    confirmed = fields.setdefault("confirmed", {})
    if isinstance(confirmed, dict):
        confirmed["task"] = leaf_id
        confirmed.setdefault("role", "curator")
        confirmed.setdefault("statement", "Confirmed against the changed watched document.")
    if isinstance(fields.get("stands_on_patch"), dict):
        fields["stands_on_patch"] = _strip_owned_patch(fields["stands_on_patch"])
        fields.pop("stands_on", None)
    if unresolvable_links:
        fields.pop("stands_on", None)
        patch = fields.setdefault("stands_on_patch", {"keep_unchanged": True, "remove": []})
        patch["remove"] = _merge_unresolvable_removals(
            list(patch.get("remove") or ()), unresolvable_links
        )
    cleaned["fields"] = fields
    return cleaned


def cleanup_superseded_same_file_hunks(
    draft: HandoffDraft,
    dry_run_reply: Mapping[str, Any],
    same_file_entry_ids: set[str],
    provenance: ProvenanceLedger,
) -> list[str]:
    """Drop ``no_invariant`` hunk rows superseded by same-file attached entries."""
    if not same_file_entry_ids:
        return []
    superseded = _find_superseded_subjects(dry_run_reply)
    removed = [
        subj
        for subj in sorted(superseded)
        if any(
            str(r.get("subject") or "").strip() == subj
            and str(r.get("disposition") or "") == "no_invariant"
            for r in draft.history
        )
    ]
    for subj in removed:
        draft.remove_history(subj)
    if removed:
        provenance.deterministic_alignments.append(
            {"kind": "dryrun_hunk_supersede_cleanup", "removed_subjects": removed}
        )
    return removed


def _base_has(base: dict[str, Any] | None, key: str) -> bool:
    return base is None or base.get(key) not in (None, "", [], {})


def _sync_one_cover(
    row: dict[str, Any], inv_id: str, eid: str, *, allow_disposition_flip: bool = True
) -> dict[str, Any] | None:
    covers = list(row.get("covers") or ()) if isinstance(row.get("covers"), list) else []
    covered = any(
        isinstance(c, dict) and str(c.get("handoff") or "").strip() == eid for c in covers
    )
    promote = allow_disposition_flip and str(row.get("disposition") or "").strip().lower() in (
        "moved",
        "no_impact",
    )
    if covered and not promote:
        return None
    if not covered:
        row["covers"] = [*covers, {"handoff": eid}]
    if promote:
        row["disposition"] = "extended"
        row.pop("effect", None)
    return {"kind": "attached_invariant_covers_sync", "subject": inv_id, "entry_id": eid}


def _violates_kept_rev(
    subject: str, disp: Literal["extended", "moved", "no_impact"], base_rev: int
) -> bool:
    probe = InvariantRow.model_construct(
        id="ROW-000001",
        subject=subject,
        disposition=disp,
        revision=base_rev + 1,
        items=(),
        covers=(),
        reason="probe",
    )
    return (
        invariant_revision_violation(probe, base_revision=base_rev, candidate_revision=base_rev + 1)
        is not None
    )


def _strip_entry_meaning(entry: dict[str, Any], base_rec: dict[str, Any] | None) -> str | None:
    keep = [str(k) for k in (entry.get("keep") or ()) if isinstance(k, str)]
    if (
        not any(k in entry and entry[k] is not None for k in _CLAUSE_MEANING_KEYS)
        and "statement" in keep
    ):
        return None
    had_scope = "scope" in entry or bool(keep)
    for k in _CLAUSE_MEANING_KEYS:
        entry.pop(k, None)
    if "statement" not in keep:
        keep.append("statement")
    if had_scope:
        keep.extend(sk for sk in _SCOPE_KEEP_FIELDS if sk not in keep and _base_has(base_rec, sk))
    entry["keep"] = sorted({k for k in keep if k in KEEPABLE_FIELDS["invariant"]})
    return str(entry.get("id") or "<unnamed>")


@dataclass(frozen=True, slots=True)
class _FamilySyncEnv:
    draft: HandoffDraft
    recs: dict[str, dict[str, Any]]
    hist: dict[str, dict[str, Any]]
    member_paths: dict[str, list[str]]
    code_root: Path | None
    provenance: ProvenanceLedger | None
    allow_disposition_flip: bool = True


def _load_active_family_doc(
    env: _FamilySyncEnv, fam_file: Path
) -> tuple[str, dict[str, Any]] | None:
    try:
        doc = json.loads(fam_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(doc, dict) or str(doc.get("status") or "").lower() == "retired":
        return None
    fid = str(doc.get("id") or "").strip()
    row = env.hist.get(fid)
    if not fid.startswith("FAM-") or (
        row is not None and str(row.get("disposition") or "").lower() == "retired"
    ):
        return None
    return fid, doc


def _sync_one_family_file(env: _FamilySyncEnv, fam_file: Path) -> dict[str, Any] | None:
    loaded = _load_active_family_doc(env, fam_file)
    if loaded is None:
        return None
    fid, doc = loaded
    members, routes = _effective_family_fields(doc, env.recs.get(fid))
    if not routes and doc.get("admission") == "legacy-unassessed":
        return None
    needed = _needed_routes(members, routes, env.member_paths, env.code_root)
    if not needed:
        return None
    combined = set(routes) | needed
    merged = sorted(r for r in combined if not any(route_covers(o, r) for o in combined if o != r))
    if merged == sorted(routes):
        return None
    _apply_family_route_update(env, doc, members, merged)
    ev = {"kind": "family_member_routes_sync", "family_id": fid, "after_routes": merged}
    if env.provenance is not None:
        env.provenance.deterministic_alignments.append(ev)
    return ev


def _index_criteria_evidence(entries: list[dict[str, Any]]) -> tuple[dict[str, set[str]], set[str]]:
    realizes: dict[str, set[str]] = {}
    proved: set[str] = set()
    for entry in entries:
        keys = {v for k in ("invariant_id", "id") if (v := str(entry.get(k) or "").strip())}
        if entry.get("id"):
            keys.add(f"handoff:{str(entry['id']).strip()}")
        kind = str(entry.get("kind") or "clause").lower()
        if kind in ("proves", "proof") or entry.get("proofs"):
            proved.update(keys)
        if kind not in ("proves", "proof"):
            for t in entry.get("target") or ():
                if isinstance(t, dict) and t.get("path"):
                    for k in keys:
                        realizes.setdefault(k, set()).add(str(t["path"]).strip())
    return realizes, proved


def _find_superseded_subjects(reply: Mapping[str, Any]) -> set[str]:
    found: set[str] = set()
    for key in ("violations", "problems", "details", "blocking"):
        for item in reply.get(key) or ():
            msg = item if isinstance(item, str) else str(item.get("message") or "")
            if "supersed" in msg.lower() or "already covered" in msg.lower():
                where = "" if isinstance(item, str) else str(item.get("where") or "")
                for tok in f"{where} {msg}".split():
                    cleaned = tok.strip(".,:;()[]'\"")
                    if cleaned.startswith(("hunk:", "file:")):
                        found.add(cleaned)
    return found


def _extract_problem_subjects(problems: list[Any], draft: HandoffDraft) -> set[str]:
    subjects: set[str] = set()
    for p in problems:
        text = p if isinstance(p, str) else f"{p.get('where', '')} {p.get('message', '')}"
        subjects.update(_INV_ID_RE.findall(text))
        if isinstance(p, dict) and (m := _HISTORY_IDX_RE.match(str(p.get("where") or "").strip())):
            pos = int(m.group(1)) - 1
            if 0 <= pos < len(draft.history):
                s = str(draft.history[pos].get("subject") or "").strip()
                if s.startswith("INV-"):
                    subjects.add(s)
    return subjects


def _as_kept_disposition(value: str) -> Literal["extended", "moved", "no_impact"] | None:
    if value == "extended":
        return "extended"
    if value == "moved":
        return "moved"
    return "no_impact" if value == "no_impact" else None


def _normalize_family_examined(
    draft: HandoffDraft, events: list[dict[str, Any]], provenance: ProvenanceLedger | None
) -> None:
    for row in draft.history:
        subj, raw = str(row.get("subject") or "").strip(), row.get("examined")
        if (
            subj.startswith("FAM-")
            and isinstance(raw, list)
            and any(isinstance(x, dict) for x in raw)
        ):
            norm = [
                str(x.get("id") or x.get("invariant_id") or "").strip()
                if isinstance(x, dict)
                else str(x).strip()
                for x in raw
            ]
            row["examined"] = list(dict.fromkeys(m for m in norm if m))
            ev = {"kind": "family_examined_normalize", "family_id": subj}
            events.append(ev)
            if provenance is not None:
                provenance.deterministic_alignments.append(ev)


def _member_entry_paths(draft: HandoffDraft) -> dict[str, list[str]]:
    paths: dict[str, list[str]] = {}
    for e in draft.entries:
        if str(e.get("kind") or "").lower() == "proof":
            continue
        inv_id, eid = str(e.get("invariant_id") or "").strip(), str(e.get("id") or "").strip()
        key = inv_id if inv_id.startswith("INV-") else (f"handoff:{eid}" if eid else "")
        if key:
            for t in e.get("target") or ():
                if isinstance(t, dict) and str(t.get("path") or "").strip():
                    paths.setdefault(key, []).append(str(t["path"]).strip().lstrip("/"))
    return paths


def _effective_field_list(
    doc: Mapping[str, Any], fields: Mapping[str, Any], keep: set[str], name: str
) -> list[str]:
    raw = fields[name] if name in fields and name not in keep else doc.get(name) or ()
    return [str(x) for x in raw]


def _effective_family_fields(
    doc: dict[str, Any], rec: dict[str, Any] | None
) -> tuple[list[str], list[str]]:
    fields = rec.get("fields") if rec is not None and isinstance(rec.get("fields"), dict) else {}
    keep = set(rec.get("keep") or ()) if rec is not None else set()
    return (
        _effective_field_list(doc, fields, keep, "members"),
        _effective_field_list(doc, fields, keep, "routes"),
    )


def _needed_routes(
    members: list[str],
    routes: list[str],
    member_paths: dict[str, list[str]],
    code_root: Path | None,
) -> set[str]:
    needed: set[str] = set()
    for member in members:
        for path in member_paths.get(member, ()):
            if not any(route_covers(r, path) for r in routes):
                d = posixpath.dirname(path) or "."
                if code_root is None or d == "." or (code_root / d).is_dir():
                    needed.add(d)
    return needed


def _upsert_family_routes_record(
    env: _FamilySyncEnv, doc: dict[str, Any], fid: str, merged: list[str]
) -> None:
    rec = env.recs.get(fid)
    if rec is None:
        key = f"{fid.lower()}-routes"
        kept = [k for k in ("title", "guarantee", "members", "admission") if doc.get(k) is not None]
        env.draft.upsert_record(
            {
                "key": key,
                "kind": "family",
                "id": fid,
                "fields": {"routes": merged},
                **({"keep": kept} if kept else {}),
            }
        )
        if env.provenance is not None:
            env.provenance.record(
                ProvenanceItem("record", key, "deterministic", "deterministic_route_sync")
            )
        return
    rec.setdefault("fields", {})["routes"] = merged
    if isinstance(rec.get("keep"), list):
        rec["keep"] = [k for k in rec["keep"] if k != "routes"]


def _apply_family_route_update(
    env: _FamilySyncEnv,
    doc: dict[str, Any],
    members: list[str],
    merged: list[str],
) -> None:
    fid = str(doc.get("id") or "").strip()
    _upsert_family_routes_record(env, doc, fid, merged)
    row = env.hist.get(fid)
    if row is None:
        env.draft.upsert_history(
            {
                "subject": fid,
                "disposition": "rerouted",
                "examined": members,
                "reason": f"Deterministic route sync: {merged}",
            }
        )
        if env.provenance is not None:
            env.provenance.record(
                ProvenanceItem("history", fid, "deterministic", "deterministic_route_sync")
            )
    elif env.allow_disposition_flip and str(row.get("disposition") or "").lower() in (
        "no_impact",
        "stands",
    ):
        row["disposition"] = "rerouted"
        row.pop("effect", None)


def _clean_criteria(
    adm: dict[str, Any],
    label: str,
    file_count: int,
    has_proof: bool,
    provenance: ProvenanceLedger | None,
) -> int:
    orig = [str(c).strip() for c in adm["criteria"] if str(c).strip()]
    kept = [
        c
        for c in orig
        if not (
            (c == "spans_locations" and file_count < 2)
            or (c == "guarded_by_test" and not has_proof)
        )
    ]
    if len(kept) == len(orig):
        return 0
    adm["criteria"] = kept or (["guarded_by_test"] if has_proof else ["prevents_costly_mistake"])
    if provenance is not None:
        provenance.deterministic_alignments.append(
            {"kind": "admission_criteria_sanitized", "id": label}
        )
    return 1


def _strip_owned_descriptor(desc: Mapping[str, Any]) -> dict[str, Any]:
    cleaned = {k: v for k, v in desc.items() if k not in _PATCH_OWNED_FIELDS}
    if isinstance(cleaned.get("anchor"), Mapping):
        cleaned["anchor"] = {
            k: v for k, v in cleaned["anchor"].items() if k not in _PATCH_OWNED_FIELDS
        }
    return cleaned


def _strip_owned_patch_entry(row: Mapping[str, Any], *, is_update: bool) -> dict[str, Any]:
    cleaned = _strip_owned_descriptor(row)
    if is_update:
        for slot in ("old", "new"):
            if isinstance(cleaned.get(slot), Mapping):
                cleaned[slot] = _strip_owned_descriptor(cleaned[slot])
    return cleaned


def _strip_owned_patch(patch: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"keep_unchanged": bool(patch.get("keep_unchanged", True))}
    for key in ("add", "remove", "update"):
        if isinstance(patch.get(key), list):
            out[key] = [
                _strip_owned_patch_entry(r, is_update=(key == "update"))
                for r in patch[key]
                if isinstance(r, dict)
            ]
    return out


def _with_heading(desc: dict[str, Any], raw: Mapping[str, Any]) -> dict[str, Any]:
    heading = raw.get("heading")
    if isinstance(heading, str) and heading.strip():
        return {**desc, "heading": heading.strip()}
    return desc


def _anchor_remove_descriptor(src: Mapping[str, Any]) -> dict[str, Any] | None:
    if isinstance(src.get("anchor"), Mapping):
        return _with_heading({"kind": "anchor", "anchor": dict(src["anchor"])}, src)
    path = str(src.get("path") or "").strip()
    locator = src.get("locator")
    if path and isinstance(locator, Mapping):
        anchor: dict[str, Any] = {"path": path, "locator": dict(locator)}
        for extra in ("blob", "content"):
            if src.get(extra) is not None:
                anchor[extra] = src[extra]
        return _with_heading({"kind": "anchor", "anchor": anchor}, src)
    return dict(src)


def _to_remove_descriptor(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, str) and raw.strip():
        tok = raw.strip()
        return (
            {"kind": "record", "id": tok}
            if tok.startswith(_RECORD_PREFIXES)
            else {"kind": "file", "path": tok}
        )
    if not isinstance(raw, dict):
        return None
    src = raw["target"] if isinstance(raw.get("target"), dict) else raw
    kind = src.get("kind")
    if kind == "record" and src.get("id"):
        return _with_heading({"kind": "record", "id": str(src["id"]).strip()}, src)
    if kind == "anchor":
        return _anchor_remove_descriptor(src)
    if kind in (None, "file") and src.get("path"):
        return _with_heading({"kind": "file", "path": str(src["path"]).strip()}, src)
    return dict(src) if kind is not None else None


__all__ = [
    "HANDOFF_RECORD_KEYS",
    "HANDOFF_ROW_KEYS",
    "align_kb_revision_kept_rows",
    "align_unreanchored_moved_rows",
    "cleanup_superseded_same_file_hunks",
    "deterministic_record_key",
    "normalize_history_row_for_handoff",
    "normalize_record_for_handoff",
    "sanitize_dependent_record",
    "sanitize_keep_row",
    "sanitize_new_record_admission_criteria",
    "sanitize_record_for_store",
    "strip_writer_owned_fields",
    "sync_attached_invariant_covers",
    "sync_family_member_routes",
    "validate_history_because",
]
