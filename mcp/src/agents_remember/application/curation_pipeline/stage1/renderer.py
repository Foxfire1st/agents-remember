"""Stage 1 typed CardDecision models and deterministic Markdown renderer (0 regexes, 0 writes)."""

from __future__ import annotations

import posixpath
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from agents_remember.kernel.onboarding_doc import unfenced_lines
from agents_remember.memory_quality.converted_cards import card_sidecar_path, is_overview
from agents_remember.memory_quality.knowledge_validator.markers import find_markers
from agents_remember.memory_quality.knowledge_validator.rules_overviews import (
    _region_offenders,
    scan_overview,
)
from agents_remember.memory_quality.style.citations import cells as _cit_cells
from agents_remember.memory_quality.style.citations import model as _cit_model
from agents_remember.memory_quality.style.document_shape import tables as md_tables
from agents_remember.models.curation_pipeline.contracts import StructuredCitation
from agents_remember.models.knowledge_files.documents import ONBOARDING_ROOT
from agents_remember.worktrees.modules import onboarding_trace as _ot

from ..config import LARGE_CARD_THRESHOLD_BYTES

CardAction = Literal["unchanged", "update", "create", "delete"]
SectionOp = Literal["replace", "append", "insert", "delete"]
_SCHEMES = ("code:", "memory:", "task:", "file:")
_PROTECTED = frozenset({"governing overview"})
_CIT_COLS = frozenset(
    {_cit_cells.FINDING_COLUMN, _cit_cells.ANCHOR_COLUMN, _cit_cells.SOURCE_COLUMN}
)


@dataclass(frozen=True, slots=True)
class HeadingSection:
    heading: str
    start_line: int
    end_line: int
    marker_numbers: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class CardPlanScope:
    """Permission bounds checked deterministically during CardDecision planning."""

    required_stale_refs: frozenset[int] = frozenset()
    allowed_note_refs: frozenset[int] | None = None
    note_only: bool = False
    allowed_headings: frozenset[str] | None = None
    allowed_chunk_refs: frozenset[int] | None = None
    code_root: Path | None = None
    memory_root: Path | None = None


def as_onboarding_rel(doc: str) -> str:
    c = doc.strip().lstrip("/")
    return "" if not c else (c if c.startswith(f"{ONBOARDING_ROOT}/") else f"{ONBOARDING_ROOT}/{c}")


def _normalize_card_rel(raw: str) -> str:
    c = raw.strip().replace("\\", "/")
    if not c or c.startswith("/") or "\\" in raw:
        raise ValueError(f"card path must be relative POSIX under onboarding/: {raw!r}")
    rel = c if c.startswith(f"{ONBOARDING_ROOT}/") else f"{ONBOARDING_ROOT}/{c}"
    parts = rel.split("/")
    if len(parts) < 2 or any(p in ("", ".", "..") for p in parts) or not rel.endswith(".md"):
        raise ValueError(f"invalid onboarding card path: {raw!r}")
    return rel


def source_to_card_paths(source_path: str) -> tuple[str, str]:
    c = source_path.strip().replace("\\", "/").lstrip("/")
    if not c or any(p in ("", ".", "..") for p in c.split("/")):
        raise ValueError(f"invalid source path for card identity: {source_path!r}")
    rel = f"{ONBOARDING_ROOT}/{c}.md"
    return rel, card_sidecar_path(rel)


def canonical_card_paths(card_rel: str) -> tuple[str, str]:
    n = _normalize_card_rel(card_rel)
    return n, card_sidecar_path(n)


def card_to_source_path(card_rel: str) -> str:
    return _normalize_card_rel(card_rel).removeprefix(f"{ONBOARDING_ROOT}/").removesuffix(".md")


def card_to_trace_subject(card_rel: str) -> str:
    rel = _normalize_card_rel(card_rel).removeprefix(f"{ONBOARDING_ROOT}/")
    if rel == _ot.OVERVIEW:
        return _ot.route_subject(_ot.ROOT_ROUTE)
    if rel.endswith(f"/{_ot.OVERVIEW}"):
        return _ot.route_subject(rel.removesuffix(f"/{_ot.OVERVIEW}"))
    return _ot.card_subject(rel.removesuffix(".md"))


def trace_subject_to_card_rel(subject: str) -> str:
    if not subject.startswith(_ot.SUBJECT_PREFIX):
        return ""
    body = subject.removeprefix(_ot.SUBJECT_PREFIX).strip().lstrip("/")
    paths = _ot.card_paths(f"{_ot.SUBJECT_PREFIX}{body}") if body else None
    return _normalize_card_rel(paths[0]) if paths is not None else ""


def resolve_confined_card_path(memory_root: Path, requested_card_rel: str) -> Path:
    n = _normalize_card_rel(requested_card_rel)
    onb, res = (memory_root / ONBOARDING_ROOT).resolve(), (memory_root / n).resolve()
    if not res.is_relative_to(onb):
        raise ValueError(f"card path escapes onboarding root: {requested_card_rel!r}")
    return res


def requires_targeted_edits(existing_text: str | None) -> bool:
    return bool(existing_text) and len(existing_text.encode("utf-8")) > LARGE_CARD_THRESHOLD_BYTES


def extract_citation_markers(markdown: str) -> set[str]:
    return {m.number for m in find_markers(markdown) if m.valid}


def _has_citation_markers(text: str) -> bool:
    return bool(text) and any(m.valid for m in find_markers(text))


def index_heading_sections(markdown: str) -> list[HeadingSection]:
    lns = markdown.splitlines()
    h2s = [(ln - 1, name) for ln, lvl, name in scan_overview(markdown).headings if lvl == 2]
    mks = [m for m in find_markers(markdown) if m.valid]
    out: list[HeadingSection] = []
    for i, (st, name) in enumerate(h2s):
        end = h2s[i + 1][0] if i + 1 < len(h2s) else len(lns)
        nums = tuple(dict.fromkeys(m.number for m in mks if st <= m.line - 1 < end))
        out.append(HeadingSection(f"## {name}", st, end, nums))
    return out


def _has_gfm_citation_table(markdown: str) -> bool:
    tbls = md_tables.tables(unfenced_lines(markdown.splitlines()))
    return any({c.strip().lower() for c in hdr.cells} >= _CIT_COLS for hdr, _ in tbls)


def _heading_level(heading: str) -> int:
    return len(heading) - len(heading.lstrip("#"))


def _heading_name(heading: str) -> str:
    return heading.lstrip("#").strip().lower()


def _check_model_text(label: str, text: str | None, *, forbid_table: bool = True) -> None:
    if not text:
        return
    if _has_citation_markers(text):
        raise ValueError(
            f"{label} forbids processor-owned [N] citation markers "
            "(write 'ref N' without square brackets instead)"
        )
    if forbid_table and _has_gfm_citation_table(text):
        raise ValueError(f"{label} forbids GFM citation tables; emit add_citations instead")


class SectionEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    heading: str = Field(min_length=1)
    operation: SectionOp = "replace"
    body: str = ""

    @field_validator("heading")
    @classmethod
    def _clean_heading(cls, value: str) -> str:
        t = value.strip()
        if not t or "\n" in t or "\r" in t:
            raise ValueError("section heading must be a single non-blank line")
        out = t if t.startswith("#") else f"## {t}"
        if _heading_level(out) < 2:
            raise ValueError("section_edits must target level-2+ headings (## ...), never H1")
        _check_model_text("section_edits.heading", out, forbid_table=False)
        return out

    @model_validator(mode="after")
    def _check_body(self) -> Self:
        if _heading_name(self.heading) in _PROTECTED:
            raise ValueError(
                f"cannot {self.operation} protected heading {self.heading!r} "
                "(omit it from section_edits; use top-level 'governing_overview' on create)"
            )
        _check_model_text("section_edits", self.body)
        if self.body:
            tlvl = _heading_level(self.heading)
            for _, lv, nm in scan_overview(self.body).headings:
                if lv <= tlvl or nm.strip().lower() in _PROTECTED:
                    raise ValueError(
                        f"section_edits.body cannot embed heading level <= {tlvl} or protected section "
                        "(emit separate section_edits entries; omit ## Governing Overview)"
                    )
        return self


class NoteRevisionEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    ref: StrictInt = Field(ge=1)
    note: str = Field(min_length=1)

    @field_validator("note")
    @classmethod
    def _trim_note(cls, value: str) -> str:
        if not (c := value.strip()):
            raise ValueError("revise_notes.note must not be blank")
        _check_model_text("revise_notes.note", c)
        return c


class CardDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    card: str = Field(min_length=1)
    action: CardAction
    summary: str = ""
    behavior_changed: bool = False
    title: str | None = None
    governing_overview: str | None = None
    section_edits: list[SectionEdit] = Field(default_factory=list)
    add_citations: list[StructuredCitation] = Field(default_factory=list)
    revise_notes: list[NoteRevisionEdit] = Field(default_factory=list)
    withdraw_refs: list[StrictInt] = Field(default_factory=list)

    @field_validator("card")
    @classmethod
    def _validate_card(cls, value: str) -> str:
        return _normalize_card_rel(value)

    @model_validator(mode="after")
    def _validate_contract(self) -> Self:
        if is_overview(self.card) and any(c.reference_number is None for c in self.add_citations):
            raise ValueError(
                "overview.md cards forbid new add_citations without reference_number (R80.7)"
            )
        _check_model_text("summary", self.summary)
        _check_model_text("title", self.title, forbid_table=False)
        _check_model_text("governing_overview", self.governing_overview)
        nrefs = [e.ref for e in self.revise_notes]
        rrefs = [c.reference_number for c in self.add_citations if c.reference_number]
        wds = self.withdraw_refs
        if any(n < 1 for n in wds) or len(set(wds)) != len(wds):
            raise ValueError("withdraw_refs must contain unique integers >= 1")
        if self.action == "create" and rrefs:
            raise ValueError(
                "action='create' requires reference_number=null on all new add_citations (auto-numbered)"
            )
        if len(set(nrefs)) != len(nrefs) or len(set(rrefs)) != len(rrefs):
            raise ValueError("duplicate reference numbers in revise_notes or add_citations")
        if set(wds) & (set(nrefs) | set(rrefs)):
            raise ValueError("withdraw_refs cannot overlap revise_notes or re-authored citations")
        has_ops = bool(self.section_edits or self.add_citations or self.revise_notes or wds)
        if self.action in ("unchanged", "delete") and has_ops:
            raise ValueError(
                f"action={self.action!r} forbids edits, citations, notes, or withdrawals"
            )
        for cit in self.add_citations:
            _check_model_text("add_citations.finding", cit.finding)
            _check_model_text("add_citations.section", cit.section, forbid_table=False)
            for tok in cit.source.split(";"):
                if tok.strip().strip("`").strip().lower().startswith(_SCHEMES):
                    raise ValueError(f"citation source {tok!r} must omit scheme prefixes")
        return self


class Stage1BatchItem(CardDecision):
    id: str = Field(min_length=1)


class Stage1BatchResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[Stage1BatchItem]


@dataclass(frozen=True, slots=True)
class CardApplyPlan:
    card_rel: str
    sidecar_rel: str
    action: CardAction
    rendered_markdown: str | None
    add_citations: tuple[StructuredCitation, ...] = ()
    revise_notes: tuple[NoteRevisionEdit, ...] = ()
    withdraw_refs: tuple[int, ...] = ()
    changed: bool = False
    allowed_note_refs: frozenset[int] | None = None
    note_only: bool = False


def _check_sources(citations: Sequence[StructuredCitation], code_root: Path) -> None:
    for cit in citations:
        if not (src := cit.source.strip()) or src.lower() in _cit_model.NO_CITATION_MARKERS:
            continue
        claim = _cit_cells.parse_row(1, cit.anchor, src)
        if bad := next((m for m in claim.malformed if _cit_model.local_path(m) is None), None):
            raise ValueError(f"invalid citation source {src!r}: {bad}")
        if miss := next((rel for rel in claim.source_paths if not (code_root / rel).exists()), ""):
            raise ValueError(f"citation source path missing: {miss!r}")


def _edit_one_section(lines: list[str], edit: SectionEdit) -> None:
    scan = scan_overview("\n".join(lines) + ("\n" if lines else ""))
    tkey, tlvl = _heading_name(edit.heading), _heading_level(edit.heading)
    body = edit.body.strip("\n").splitlines() if edit.body.strip() else []
    hits = [
        i
        for i, (_, lv, nm) in enumerate(scan.headings)
        if nm.strip().lower() == tkey and lv == tlvl
    ]
    if not hits:
        if edit.operation != "delete":
            if lines and lines[-1].strip():
                lines.append("")
            lines.extend([edit.heading, *(["", *body] if body else [])])
        return
    if edit.operation == "insert":
        raise ValueError(f"heading {edit.heading!r} already exists; use replace or append")
    found = hits[0]
    start = scan.headings[found][0] - 1
    next_any = scan.headings[found + 1][0] - 1 if found + 1 < len(scan.headings) else len(lines)
    end_same = next((ln - 1 for ln, lv, _ in scan.headings[found + 1 :] if lv <= tlvl), len(lines))
    if edit.operation == "delete":
        if end_same > next_any:
            raise ValueError(
                f"cannot delete {edit.heading!r} while unrequested child sections exist"
            )
        del lines[start:end_same]
        return
    end = next_any
    if edit.operation == "append":
        ex = list(lines[start + 1 : end])
        while ex and not ex[-1].strip():
            ex.pop()
        merged = [lines[start], *ex, *(["", *body] if ex and body else body)]
    else:
        merged = [lines[start], *(["", *body] if body else [])]
    if end < len(lines):
        merged.append("")
    lines[start:end] = merged


def _apply_section_edits(markdown: str, edits: Sequence[SectionEdit]) -> str:
    lines = markdown.removesuffix("\n").split("\n") if markdown else []
    for e in edits:
        _edit_one_section(lines, e)
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines) + "\n" if lines else ""


def _strip_withdrawn_markers(markdown: str, withdraw_refs: Sequence[int]) -> str:
    if not withdraw_refs:
        return markdown
    wanted = {str(n) for n in withdraw_refs}
    by_line: dict[int, set[str]] = {}
    for m in find_markers(markdown):
        if m.valid:
            by_line.setdefault(m.line - 1, set()).add(m.number)
    kept: list[str] = []
    for i, ln in enumerate(markdown.removesuffix("\n").split("\n")):
        nums = by_line.get(i, set())
        hit = nums & wanted
        if not hit:
            kept.append(ln)
        elif not (nums <= wanted):
            upd = ln
            for n in sorted(hit, key=len, reverse=True):
                upd = upd.replace(f" [{n}]", "").replace(f"[{n}]", "")
            kept.append(upd.rstrip())
    return "\n".join(kept).rstrip("\n") + "\n"


def _governing_overview_link(card_rel: str, memory_root: Path | None) -> tuple[str, str]:
    card_dir = PurePosixPath(card_rel).parent
    ov_rel = card_dir / "overview.md"
    if memory_root is not None:
        cur = card_dir
        while True:
            cand = cur / "overview.md"
            if (memory_root / cand.as_posix()).is_file():
                ov_rel = cand
                break
            if cur.as_posix() in (ONBOARDING_ROOT, ".", ""):
                break
            cur = cur.parent
    href = posixpath.relpath(ov_rel.as_posix(), card_dir.as_posix())
    label = ov_rel.as_posix().removeprefix(f"{ONBOARDING_ROOT}/")
    return label, href


def _build_created_markdown(dec: CardDecision, *, memory_root: Path | None = None) -> str:
    src = card_to_source_path(dec.card)
    title = (dec.title or f"# `{src}`").strip()
    if not title.startswith("# "):
        title = f"# {title.lstrip('#').strip()}"
    label, href = _governing_overview_link(dec.card, memory_root)
    gov = (dec.governing_overview or f"See [`{label}`]({href}).").strip()
    return _apply_section_edits(f"{title}\n\n## Governing Overview\n\n{gov}\n", dec.section_edits)


def _heading_slices(markdown: str) -> dict[tuple[int, str], str]:
    lns = markdown.splitlines()
    hs = [(ln - 1, lv, name.strip().lower()) for ln, lv, name in scan_overview(markdown).headings]
    out: dict[tuple[int, str], str] = {}
    for i, (st, lv, key) in enumerate(hs):
        if lv < 2:
            continue
        end = hs[i + 1][0] if i + 1 < len(hs) else len(lns)
        out[(lv, key)] = "\n".join(lns[st:end]).strip()
    return out


def _h1_line(markdown: str) -> str | None:
    lns = markdown.splitlines()
    return next(
        (lns[ln - 1].strip() for ln, lv, _ in scan_overview(markdown).headings if lv == 1), None
    )


def _validate_updated(
    card_rel: str,
    existing: str,
    updated: str,
    edits: Sequence[SectionEdit],
    withdraw_refs: Sequence[int],
) -> None:
    if (old_h1 := _h1_line(existing)) is not None and _h1_line(updated) != old_h1:
        raise ValueError(f"{card_rel} update altered or dropped H1 title")
    allow = {str(n) for n in withdraw_refs}
    m_old, m_new = extract_citation_markers(existing), extract_citation_markers(updated)
    if dropped := sorted(m_old - m_new - allow, key=int):
        raise ValueError(
            f"{card_rel} dropped markers {dropped} not in withdraw_refs "
            "(do not replace/delete sections containing existing [N] markers; "
            "omit cited sections or use operation='append', and update refs via "
            "revise_notes/add_citations/withdraw_refs)"
        )
    if still := sorted(m_new & allow, key=int):
        raise ValueError(f"{card_rel} still contains withdrawn markers {still}")
    if added := sorted(m_new - m_old, key=int):
        raise ValueError(f"{card_rel} introduced raw markers {added}; emit add_citations instead")
    targeted = {(_heading_level(e.heading), _heading_name(e.heading)) for e in edits}
    stripped_ex = _strip_withdrawn_markers(existing, withdraw_refs) if withdraw_refs else existing
    old_s, new_s = _heading_slices(stripped_ex), _heading_slices(updated)
    for (lv, key), body in old_s.items():
        if (key in _PROTECTED or (lv, key) not in targeted) and new_s.get((lv, key)) != body:
            raise ValueError(f"{card_rel} mutated protected or untargeted section {key!r}")


def _check_ref_bounds(card_rel: str, decision: CardDecision, scope: CardPlanScope) -> None:
    if scope.allowed_note_refs is not None:
        if extra := sorted({e.ref for e in decision.revise_notes} - scope.allowed_note_refs):
            raise ValueError(f"{card_rel} revise_notes outside allowed refNumbers: {extra}")
        if decision.withdraw_refs:
            raise ValueError(f"{card_rel} withdraw_refs forbidden under active revise_note scope")
    if scope.allowed_chunk_refs is not None:
        touched_r = (
            {e.ref for e in decision.revise_notes}
            | set(decision.withdraw_refs)
            | {c.reference_number for c in decision.add_citations if c.reference_number}
        )
        if bad_r := sorted(touched_r - scope.allowed_chunk_refs):
            raise ValueError(f"{card_rel} touched refs outside assigned chunk: {bad_r}")


def _check_scope_bounds(card_rel: str, decision: CardDecision, scope: CardPlanScope) -> None:
    if scope.note_only:
        if decision.action not in ("update", "unchanged"):
            raise ValueError(f"{card_rel} note-only scope forbids action={decision.action!r}")
        if decision.section_edits or decision.add_citations or decision.withdraw_refs:
            raise ValueError(
                f"{card_rel} note-only scope forbids section_edits, add_citations, or withdraw_refs"
            )
    _check_ref_bounds(card_rel, decision, scope)
    if scope.allowed_headings is not None and decision.section_edits:
        allowed_keys = {_heading_name(h) for h in scope.allowed_headings}
        if bad_h := [
            e.heading
            for e in decision.section_edits
            if _heading_name(e.heading) not in allowed_keys
        ]:
            raise ValueError(f"{card_rel} edited headings outside assigned range: {bad_h}")
    if is_overview(card_rel) and decision.add_citations:
        bad_ov = sorted(
            {c.reference_number for c in decision.add_citations if c.reference_number is not None}
            - set(scope.required_stale_refs)
        )
        if bad_ov:
            raise ValueError(
                f"{card_rel} overview.md forbids inventing or adding citations {bad_ov} (R80.7); "
                "leave add_citations=[] unless re-authoring an integer in required_stale_refs"
            )


def _resolve_plan_scope(
    required_stale_refs: set[int] | None, code_root: Path | None, scope: CardPlanScope | None
) -> CardPlanScope:
    if scope is None:
        return CardPlanScope(
            required_stale_refs=frozenset(required_stale_refs or ()), code_root=code_root
        )
    if required_stale_refs is None and code_root is None:
        return scope
    return CardPlanScope(
        frozenset(required_stale_refs or ()) | scope.required_stale_refs,
        scope.allowed_note_refs,
        scope.note_only,
        scope.allowed_headings,
        scope.allowed_chunk_refs,
        code_root or scope.code_root,
        scope.memory_root,
    )


def _plan_mutate(
    existing_text: str | None,
    decision: CardDecision,
    card_rel: str,
    sc_rel: str,
    eff: CardPlanScope,
) -> CardApplyPlan:
    if eff.code_root is not None and decision.add_citations:
        _check_sources(decision.add_citations, eff.code_root)
    cits, notes, wds = (
        tuple(decision.add_citations),
        tuple(decision.revise_notes),
        tuple(decision.withdraw_refs),
    )
    addr = (
        {c.reference_number for c in cits if c.reference_number} | {e.ref for e in notes} | set(wds)
    )
    if missing := sorted(set(eff.required_stale_refs) - addr):
        raise ValueError(
            f"{card_rel} did not address stale references {missing} "
            "(re-author each stale ref via add_citations with reference_number=N using bare "
            "repo source path or path:start-end, or remove via withdraw_refs)"
        )
    if decision.action == "create":
        if existing_text is not None:
            raise ValueError(f"{card_rel} already exists; use action='update'")
        md = _build_created_markdown(decision, memory_root=eff.memory_root)
        return CardApplyPlan(
            card_rel,
            sc_rel,
            "create",
            md,
            cits,
            notes,
            wds,
            True,
            eff.allowed_note_refs,
            eff.note_only,
        )
    if existing_text is None:
        raise ValueError(f"{card_rel} does not exist; use action='create'")
    if not decision.section_edits and not cits and not wds:
        return CardApplyPlan(
            card_rel,
            sc_rel,
            "update",
            None,
            (),
            notes,
            (),
            bool(notes),
            eff.allowed_note_refs,
            eff.note_only,
        )
    upd = _strip_withdrawn_markers(_apply_section_edits(existing_text, decision.section_edits), wds)
    _validate_updated(card_rel, existing_text, upd, decision.section_edits, wds)
    md_chg = upd != existing_text
    return CardApplyPlan(
        card_rel,
        sc_rel,
        "update",
        upd if md_chg else None,
        cits,
        notes,
        wds,
        md_chg or bool(cits or notes or wds),
        eff.allowed_note_refs,
        eff.note_only,
    )


def plan_card_decision(
    existing_text: str | None,
    decision: CardDecision,
    *,
    required_stale_refs: set[int] | None = None,
    code_root: Path | None = None,
    scope: CardPlanScope | None = None,
) -> CardApplyPlan:
    eff = _resolve_plan_scope(required_stale_refs, code_root, scope)
    card_rel, sc_rel = canonical_card_paths(decision.card)
    _check_scope_bounds(card_rel, decision, eff)
    if decision.action == "unchanged":
        if eff.required_stale_refs:
            raise ValueError(
                f"{card_rel} has unresolved stale refs {sorted(eff.required_stale_refs)}"
            )
        return CardApplyPlan(
            card_rel,
            sc_rel,
            "unchanged",
            None,
            changed=False,
            allowed_note_refs=eff.allowed_note_refs,
            note_only=eff.note_only,
        )
    if decision.action == "delete":
        if existing_text is None:
            raise ValueError(f"{card_rel} does not exist; cannot delete")
        return CardApplyPlan(card_rel, sc_rel, "delete", None, changed=True)
    return _plan_mutate(existing_text, decision, card_rel, sc_rel, eff)


def check_overview_citations_at_end(markdown: str) -> list[dict[str, Any]]:
    scan = scan_overview(markdown)
    h2s = [(ln, nm) for ln, lv, nm in scan.headings if lv == 2]
    if not h2s:
        return []
    last_ln = h2s[-1][0]
    mks = [m for m in find_markers(markdown) if m.valid]
    viols = [{"line": m.line, "marker": m.number} for m in mks if m.line < last_ln]
    if (first := min((m.line for m in mks if m.line > last_ln), default=None)) is not None:
        offs = _region_offenders(markdown, first, {m.line for m in mks}, scan.fenced)
        viols.extend({"line": ln, "marker": ""} for ln in offs)
    return viols


def relocate_overview_r80_7_citations(markdown: str) -> tuple[str, int]:
    if not check_overview_citations_at_end(markdown):
        return markdown, 0
    lns = markdown.splitlines()
    bad = sorted({m.line - 1 for m in find_markers(markdown) if m.valid})
    if not bad or any(lns[i].strip().startswith(("#", "|")) for i in bad):
        return markdown, 0
    kept = [ln for i, ln in enumerate(lns) if i not in set(bad)]
    while kept and not kept[-1].strip():
        kept.pop()
    rel = "\n".join([*kept, "", "## Evidence", "", *(lns[i] for i in bad)]) + "\n"
    same = extract_citation_markers(rel) == extract_citation_markers(markdown)
    return (rel, len(bad)) if same and not check_overview_citations_at_end(rel) else (markdown, 0)
