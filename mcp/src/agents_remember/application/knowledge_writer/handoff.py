"""The curator hand-off document the file writer reads: entries, records and history rows.

The document is JSON, one of two spellings:

* a **list** -- the producer's hand-off list exactly as today (``curator-handoff-list.md``), read as
  ``{"entries": <the list>}``;
* an **object** with up to three sections, ``entries``, ``records`` and ``history``.

**Entries** keep the producer's thirteen fields unchanged. The curator's keys beside them say what the
entry becomes: ``scope``, ``admission`` and ``title`` author an invariant
record from the verbatim ``statement``, and a new invariant is refused without its ``title``, a name
of at most 80 characters. A ``status`` can retire the invariant; its state is derived
(:mod:`.typed_state`); ``invariant_id`` names a stored invariant the entry
updates instead of creating one, with or without a ``title``; ``supersedes`` names what the new
invariant supersedes; ``proofs`` lists the tests that prove it, each with the curator's ``facet``.
Every ``target`` becomes a realization entry. An entry that authors no invariant (no target, no
``invariant_id``, no ``admission``) is a ruling and writes nothing.

**Records** are curator-authored records of any kind: ``{key, kind, entry?, id?, slug?, fields}``.
``fields`` holds the kind's own fields (``status``, ``admission``, ``links`` …); the writer owns
``id``, ``schema``, ``origin``, ``revision`` and the writer's stamp ``writer`` and refuses them
there, and a ``status`` that names a record's state is refused (:mod:`.typed_state`).

**History** rows are ``{subject, disposition, reason, items?, covers?, effect?, because?,
examined?, considered?, ref?, testsRun?, testsNotRun?, noProofRecorded?}``. The writer mints the row ID, fills the invariant's, family's or
record's own revision and each examined member's revision, fills an onboarding row's ``sources``
from the code candidate, and writes each covered entry's ``before`` and ``after`` anchor.
A changed family row requires its authored effect; other family dispositions refuse that field.
A cover of a ``moved`` row may name another source ``path``: the entry moves there and is
re-anchored at C. A cover may carry a ``rationale``: the covered realization entry keeps its ID
and gets that rationale in place.

A string ``"handoff:<key>"`` names the record the same document authors under that key (an entry's
``id``, or a record's ``key``) wherever an ID is expected. Reading never resolves anything: it checks
the document's own shape and collects every problem, so one refusal names them all.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Final

from agents_remember.application.curator_realization_authoring import (
    EntryRealization,
    realization_refusal,
)
from agents_remember.application.curator_scope import CuratorScope
from agents_remember.application.knowledge_writer import record_keep, stands_on_patch
from agents_remember.application.knowledge_writer.handoff_test_names import (
    CASE_PROOF,
    TEST_ID,
    TestFileMention,
    TestReference,
    not_a_test_reference,
    tests_named_in,
)
from agents_remember.application.knowledge_writer.row_items import read_row_items
from agents_remember.application.knowledge_writer.row_tests import TEST_KEYS, read_row_tests
from agents_remember.application.knowledge_writer.rule_titles import (
    read_title,
    record_title_problems,
)
from agents_remember.application.knowledge_writer.typed_state import typed_state_refusal
from agents_remember.models.curation_pipeline.contracts import (
    ValidationProblem,
    ValidationSection,
)
from agents_remember.models.knowledge_files.ids import RECORD_PREFIXES, RecordKind
from agents_remember.models.knowledge_files.shapes import require_repository_path

HANDLE_PREFIX: Final = "handoff:"
WRITER_OWNED_FIELDS: Final = frozenset({"id", "schema", "origin", "revision", "writer"})
DEPENDENT_DEFERRAL_OP_KEYS: Final[frozenset[str]] = frozenset(
    {"defer", "redefer", "lift", "resolveDeferrals"}
)
SECTIONS: Final = ("entries", "records", "history")
_RECORD_KEYS: Final = frozenset({"key", "kind", "entry", "id", "slug", "fields", "remove", "keep"})
_ROW_KEYS: Final = frozenset(
    {
        "subject",
        "disposition",
        "reason",
        "items",
        "covers",
        "effect",
        "because",
        "examined",
        "considered",
        "ref",
        "repoint",
        "deferralIds",
        *TEST_KEYS,
    }
)
# The architect's ruling (L21 review, finding 6): the template's ``incidental`` has no spelling in the
# file format and is written as ``support``.
ROLE_SPELLINGS: Final = {"incidental": "support"}


_WHERE_SECTIONS: Final[dict[str, ValidationSection]] = {
    "entries": "entries",
    "records": "records",
    "history": "history",
}


def _parse_where_location(
    where: str,
) -> tuple[ValidationSection | None, int | None, str | None, str | None]:
    head, sep, tail = where.partition("[")
    sec = _WHERE_SECTIONS.get(head)
    if not sep or sec is None:
        return None, None, None, None
    idx_s, close, rest = tail.partition("]")
    if not close or not (idx_s.isascii() and idx_s.isdigit()) or (idx := int(idx_s)) < 1:
        return None, None, None, None
    target: str | None = None
    fld: str | None = None
    if rest.startswith(" (") and ")" in rest:
        tgt, _, after = rest[2:].partition(")")
        target = tgt.strip() or None
        rest = after
    if rest.startswith(".") and (f := rest[1:].strip()):
        fld = f
    return sec, idx, fld, target


@dataclass(frozen=True)
class ProblemLocation:
    """Optional structured location attached to an authoring refusal."""

    where_section: ValidationSection | None = None
    where_index: int | None = None
    where_field: str | None = None
    target_id: str | None = None


@dataclass(frozen=True)
class Problem:
    """One reason the operation is refused: where it was written, and what is wrong."""

    where: str
    message: str
    code: str = "handoff-validation-problem"
    where_section: ValidationSection | None = None
    where_index: int | None = None
    where_field: str | None = None
    target_id: str | None = None
    expected_kind: str | None = None
    observed_kind: str | None = None

    def render(self) -> str:
        return f"{self.where}: {self.message}"

    def to_validation_problem(self) -> ValidationProblem:
        d = {k: v for k, v in asdict(self).items() if k != "where"}
        if d["where_section"] is None:
            sec, idx, fld, tgt = _parse_where_location(self.where)
            d["where_section"] = sec or "other"
            if d["where_index"] is None and idx is not None:
                d["where_index"] = idx
            if d["where_field"] is None and fld is not None:
                d["where_field"] = fld
            if d["target_id"] is None and tgt is not None:
                d["target_id"] = tgt
        return ValidationProblem.model_validate(d)


_UNSET: Final = object()


@dataclass(frozen=True, slots=True)
class _Site:
    where: str
    section: ValidationSection
    problems: list[Problem]
    index: int | None = None
    target: str | None = None
    field: str | None = None

    def sub(self, suffix: str, f: str | None = None) -> _Site:
        fld = f"{self.field}.{f}" if self.field and f else (f or self.field)
        return _Site(
            f"{self.where}{suffix}", self.section, self.problems, self.index, self.target, fld
        )

    def err(
        self,
        msg: str,
        f: str | None = None,
        exp: str | None = None,
        obs: Any = _UNSET,
        code: str = "handoff-validation-problem",
    ) -> None:
        fld = f"{self.field}.{f}" if self.field and f else (f or self.field)
        obs_k = None if obs is _UNSET else type(obs).__name__
        self.problems.append(
            Problem(self.where, msg, code, self.section, self.index, fld, self.target, exp, obs_k)
        )

    def add_detailed(
        self, issues: Sequence[tuple[str, str, str | None, str | None, str | None]]
    ) -> None:
        self.problems.extend(
            Problem(
                w,
                msg,
                "handoff-validation-problem",
                self.section,
                self.index,
                fld or self.field,
                self.target,
                exp,
                obs_k,
            )
            for w, msg, fld, exp, obs_k in issues
        )


@dataclass(frozen=True)
class LocatorRequest:
    """A locator as the hand-off writes it, already in the file form (``symbol`` carries ``name``)."""

    document: Mapping[str, Any]

    @property
    def kind(self) -> str:
        return str(self.document.get("kind", ""))

    def describe(self) -> str:
        if self.kind == "symbol":
            return f"symbol {self.document.get('name')}"
        if self.kind == "line_range":
            return f"lines {self.document.get('start')}-{self.document.get('end')}"
        return "the whole file"


@dataclass(frozen=True)
class TargetRequest:
    """One realization a target authors: a code place, its role and its rationale."""

    position: int
    path: str
    locator: LocatorRequest
    role: str
    rationale: str


@dataclass(frozen=True)
class RepointRequest:
    """One fired link a ``still_rejected`` row re-points: where the code it names now lives."""

    position: int
    link: int
    path: str
    locator: LocatorRequest


@dataclass(frozen=True)
class TestRangeReference:
    """A test case named by the lines it occupies, for a case no ``path::name`` reaches.

    An ``it.each`` title, a ``for`` table, a computed title and a title bound twice are proved this
    way (MIK-R194 rules 1 to 3); the writer admits the range only for one case that runs and that no
    name reaches.
    """

    path: str
    locator: LocatorRequest

    @property
    def spelling(self) -> str:
        return f"{self.path}::{self.locator.describe()}"


@dataclass(frozen=True)
class ProofRequest:
    """A curator-confirmed proof: the test that proves the entry's invariant, and what it shows."""

    position: int
    test: TestReference | TestRangeReference
    facet: str


@dataclass(frozen=True)
class EntryRequest:
    """One producer entry and the curator keys that say what it becomes."""

    entry_id: str
    kind: str
    statement: str
    evidence: tuple[str, ...]
    targets: tuple[TargetRequest, ...] = ()
    proofs: tuple[ProofRequest, ...] = ()
    scope: CuratorScope | None = None
    scope_updates: Mapping[str, Any] = field(default_factory=dict)
    keep: tuple[str, ...] = ()
    admission: Any = None
    status: str | None = None
    title: str | None = None
    invariant_id: str | None = None
    supersedes: tuple[str, ...] = ()
    replace_evidence: bool = False
    # An entry that authors no invariant (no target, no ``invariant_id``, no ``admission``) is a
    # ruling: nothing is written for it.
    ruling: bool = False

    def cited_tests(self) -> tuple[TestReference | TestFileMention, ...]:
        """Every test the evidence text names, in order, once each (see :func:`tests_named_in`)."""

        return tests_named_in(self.evidence)


@dataclass(frozen=True)
class RecordRequest:
    """One curator-authored record of any kind, created or (with ``record_id``) updated.

    ``remove`` says the record leaves the tree: a document a task deleted takes its dependent
    record with it (MIK-R124 rule 5). No other kind is removed this way -- a weakness is closed,
    and every older kind is retired.
    """

    key: str
    kind: RecordKind
    fields: Mapping[str, Any]
    entry: str | None = None
    record_id: str | None = None
    slug: str | None = None
    remove: bool = False
    keep: tuple[str, ...] = ()

    @property
    def handoff_entry(self) -> str:
        return self.entry or self.key


@dataclass(frozen=True)
class CoverRequest:
    """One covered entry of an invariant row: re-anchor, re-locate, remove, or this list's additions."""

    entry_id: str | None = None
    handoff: str | None = None
    locator: LocatorRequest | None = None
    remove: bool = False
    path: str | None = None
    """The source path the entry moves to (a ``moved`` row only, MIK-R07 rule 4)."""
    rationale: str | None = None
    """The realization entry's revised rationale; the entry keeps its ID (L37 P1c, C5)."""


@dataclass(frozen=True)
class RowRequest:
    """One judgment row, as the curator authors it; the writer fills its mechanical fields."""

    position: int
    subject: str
    disposition: str
    reason: str
    items: tuple[str, ...] = ()
    covers: tuple[CoverRequest, ...] = ()
    effect: str | None = None
    effect_supplied: bool = False
    because: tuple[Any, ...] = ()
    examined: tuple[str, ...] = ()
    considered: tuple[str, ...] = ()
    """A membership row's examined families (MIK-R53 rule 6)."""
    ref: Mapping[str, Any] | None = None
    """A planned row's ``ref`` (MIK-R11 rule 5)."""
    repoint: tuple[RepointRequest, ...] = ()
    """The fired links a ``still_rejected`` row re-points, where the code they name now lives."""
    deferral_ids: list[str] | None = None
    """Deferral IDs (``DFR-...``) referenced by a dependent record history row."""
    tests: Mapping[str, Any] = field(default_factory=dict)
    """A rule's or family's row's ``testsRun``, ``testsNotRun`` and ``noProofRecorded``."""


@dataclass(frozen=True)
class HandoffDocument:
    entries: tuple[EntryRequest, ...] = ()
    records: tuple[RecordRequest, ...] = ()
    rows: tuple[RowRequest, ...] = ()
    rulings: tuple[EntryRequest, ...] = field(default=())


def read_handoff(raw: Any) -> tuple[HandoffDocument, list[Problem]]:
    """Read the document's three sections, collecting every shape problem instead of stopping."""

    return _read_document(raw, producer_shapes=False)


def read_handoff_shapes(raw: Any) -> tuple[HandoffDocument, list[Problem]]:
    """Read producer and row shapes without making the Curator's admission decisions.

    The same field decoders serve the writer and the read-only handoff check. Scope,
    admission and attachment to authored records remain full-writer intake requirements.
    """

    return _read_document(raw, producer_shapes=True)


def _read_document(raw: Any, *, producer_shapes: bool) -> tuple[HandoffDocument, list[Problem]]:
    problems: list[Problem] = []
    if isinstance(raw, list):
        raw = {"entries": raw}
    if not isinstance(raw, Mapping):
        _Site("document", "other", problems).err(
            "the hand-off is a JSON list or object",
            None,
            "list|object",
            raw,
            "invalid-document-type",
        )
        return HandoffDocument(), problems
    if unknown := sorted(set(raw) - set(SECTIONS)):
        _Site("document", "other", problems).err(
            f"unknown section(s) {unknown}; known: {SECTIONS}", code="unknown-section"
        )
    sections = {name: _section(raw, name, problems) for name in SECTIONS}
    e_read = read_producer_entry if producer_shapes else _entry
    entries = [e for i, o in enumerate(sections["entries"], 1) if (e := e_read(i, o, problems))]
    records = [r for i, o in enumerate(sections["records"], 1) if (r := _record(i, o, problems))]
    rows = [r for i, o in enumerate(sections["history"], 1) if (r := _row(i, o, problems))]
    _require_distinct_handles(entries, records, problems)
    if not producer_shapes:
        _require_attached_rulings(entries, records, problems)
    return (
        HandoffDocument(
            entries=tuple(e for e in entries if not e.ruling),
            records=tuple(records),
            rows=tuple(rows),
            rulings=tuple(e for e in entries if e.ruling),
        ),
        problems,
    )


def _require_attached_rulings(
    entries: Sequence[EntryRequest], records: Sequence[RecordRequest], problems: list[Problem]
) -> None:
    """An entry that authors no invariant is written only through a record that names it.

    Its evidence lives in that record's ``origin``. Without one, nothing of the entry could be
    stored, so the operation is refused rather than dropping its evidence or its proofs.
    """

    attached = {record.entry for record in records if record.entry is not None}
    for entry in entries:
        if not entry.ruling:
            continue
        site = _Site(f"entry {entry.entry_id}", "entries", problems, target=entry.entry_id)
        if entry.entry_id not in attached:
            site.err(
                "the entry names no record (no target, admission or invariant_id, and no "
                "records[] item names it in 'entry'), so it cannot be written to the "
                "knowledge files: attach it to a record, or keep it task-local and leave it "
                "out of this list"
            )
        if entry.proofs:
            site.err(
                "'proofs' prove an invariant, and this entry authors none: add 'scope' and "
                "'admission', or name the stored invariant in 'invariant_id'",
                "proofs",
            )


def _section(
    raw: Mapping[str, Any], name: ValidationSection, problems: list[Problem]
) -> Sequence[Any]:
    value = raw.get(name, [])
    if not isinstance(value, list):
        _Site(name, name, problems).err(
            "a section is a JSON list", None, "list", value, "invalid-section-type"
        )
        return []
    return value


def _require_distinct_handles(
    entries: Sequence[EntryRequest], records: Sequence[RecordRequest], problems: list[Problem]
) -> None:
    seen: set[str] = set()
    tagged: list[tuple[ValidationSection, str]] = [
        *[("entries", e.entry_id) for e in entries],
        *[("records", r.key) for r in records],
    ]
    for section, handle in tagged:
        if handle in seen:
            _Site(f"{HANDLE_PREFIX}{handle}", section, problems, target=handle).err(
                "two items share this handle"
            )
        seen.add(handle)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _evidence(value: Any, site: _Site) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    if isinstance(value, list) and all(isinstance(one, str) for one in value):
        return tuple(one for one in value if one.strip())
    site.err("'evidence' is text or a list of text", "evidence", "str|list[str]", value)
    return ()


def read_locator(value: Any) -> LocatorRequest | str:
    """Read a hand-off locator into the file form, or say why it is not one."""
    if not isinstance(value, Mapping):
        return "a locator is required: {kind: symbol, value} | {kind: line_range, start, end} | {kind: file}"
    kind = value.get("kind")
    if kind == "symbol":
        name = _text(value.get("value")) or _text(value.get("name"))
        return (
            LocatorRequest({"kind": "symbol", "name": name})
            if name
            else "a symbol locator names its symbol in 'value'"
        )
    if kind == "line_range":
        s, e = value.get("start"), value.get("end")
        ok = isinstance(s, int) and isinstance(e, int) and not isinstance(s, bool) and 1 <= s <= e
        return (
            LocatorRequest({"kind": "line_range", "start": s, "end": e})
            if ok
            else "a line range is one-based and inclusive: 1 <= start <= end"
        )
    return LocatorRequest({"kind": "file"}) if kind == "file" else f"unknown locator kind {kind!r}"


def _targets(entry_id: str, raw: Mapping[str, Any], site: _Site) -> tuple[TargetRequest, ...]:
    targets = raw.get("target") or []
    if not isinstance(targets, list):
        site.err("'target' is a list", "target", "list", targets)
        return ()
    realization = EntryRealization.read(raw)
    if (refused := realization_refusal(entry_id, realization, targets)) is not None:
        site.err(f"[{refused[0]}] {refused[1]}", "target", code=refused[0])
        return ()
    planned: list[TargetRequest] = []
    for pos, tgt in enumerate(targets, 1):
        at = site.sub(f".target[{pos}]", f"target[{pos}]")
        if not isinstance(tgt, Mapping) or (path := _text(tgt.get("path"))) is None:
            at.err("a target names its repository-relative 'path'", "path")
        elif isinstance(loc := read_locator(tgt.get("locator")), str):
            at.err(loc, "locator")
        else:
            auth = realization.for_target(tgt)
            planned.append(
                TargetRequest(
                    pos, path, loc, ROLE_SPELLINGS.get(auth.role, auth.role), auth.rationale
                )
            )
    return tuple(planned)


def read_test_reference(value: Any) -> TestReference | TestRangeReference | str:
    """Read ``path::name``, ``{path, symbol}`` or ``{path, locator: {kind: line_range, …}}``."""
    if isinstance(value, Mapping):
        path, name = _text(value.get("path")), _text(value.get("symbol"))
        if path and name:
            return TestReference(path, name)
        if path and "locator" in value:
            if isinstance(read := read_locator(value.get("locator")), str):
                return read
            return (
                TestRangeReference(path, read)
                if read.kind == "line_range"
                else "a test's 'locator' names the case's lines: {path, locator: {kind: line_range, start, end}}"
            )
    elif isinstance(value, str):
        if case := CASE_PROOF.fullmatch(s := value.strip()):
            return TestReference(case["path"], case["name"])
        if match := TEST_ID.fullmatch(s):
            return TestReference(match["path"], match["name"].replace("::", "."))
    return not_a_test_reference(value)


def _proofs(raw: Mapping[str, Any], site: _Site) -> tuple[ProofRequest, ...]:
    proofs = raw.get("proofs") or []
    if not isinstance(proofs, list):
        site.err("'proofs' is a list of {test, facet}", "proofs", "list", proofs)
        return ()
    planned: list[ProofRequest] = []
    for pos, proof in enumerate(proofs, 1):
        at = site.sub(f".proofs[{pos}]", f"proofs[{pos}]")
        if not isinstance(proof, Mapping):
            at.err("a proof is {test, facet}", None, "object", proof)
        elif isinstance(test := read_test_reference(proof.get("test")), str):
            at.err(test, "test")
        elif (facet := _text(proof.get("facet"))) is None:
            at.err("the curator authors the proof's 'facet': what this test demonstrates", "facet")
        else:
            planned.append(ProofRequest(pos, test, facet))
    return tuple(planned)


def _repoints(value: Any, site: _Site) -> tuple[RepointRequest, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        site.err("'repoint' is a list of {link, path, locator}", "repoint", "list", value)
        return ()
    found: list[RepointRequest] = []
    for pos, item in enumerate(value, 1):
        at = site.sub(f".repoint[{pos}]", f"repoint[{pos}]")
        if not isinstance(item, Mapping):
            at.err("a repoint is {link, path, locator}", None, "object", item)
        elif unknown := sorted(set(item) - {"link", "path", "locator"}):
            at.err(f"unknown repoint key(s) {unknown}")
        elif not isinstance(link := item.get("link"), int) or isinstance(link, bool) or link < 0:
            at.err(
                "'link' is the 0-based position of the decision's fired reconsider_on link", "link"
            )
        elif (path := _text(item.get("path"))) is None:
            at.err("a repoint names the 'path' the code now lives at", "path")
        elif isinstance(loc := read_locator(item.get("locator")), str):
            at.err(loc, "locator")
        else:
            found.append(RepointRequest(pos, link, path, loc))
    named = [one.link for one in found]
    if twice := sorted({link for link in named if named.count(link) > 1}):
        site.err(f"'repoint' names link(s) {twice} more than once", "repoint")
        return ()
    return tuple(found)


def _identifiers(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    if isinstance(value, list):
        return tuple(one for one in value if isinstance(one, str) and one.strip())
    return ()


def read_producer_entry(position: int, raw: Any, problems: list[Problem]) -> EntryRequest | None:
    """Decode one entry's shared fields without inventing its Curator-owned keys."""
    if not isinstance(raw, Mapping):
        _Site(f"entries[{position}]", "entries", problems, position).err(
            "an entry is a JSON object", None, "object", raw
        )
        return None
    if (entry_id := _text(raw.get("id"))) is None:
        _Site(f"entries[{position}]", "entries", problems, position).err(
            "every entry carries its own 'id'", "id"
        )
        return None
    site = _Site(f"entries[{position}] ({entry_id})", "entries", problems, position, entry_id)
    inv_id, adm = _text(raw.get("invariant_id")), raw.get("admission")
    targets, repl = _targets(entry_id, raw, site), raw.get("replace_evidence", False)
    if not isinstance(repl, bool):
        site.err("replace_evidence is a boolean", "replace_evidence", "bool", repl)
    if refusal := typed_state_refusal(raw.get("status")):
        site.sub(".status", "status").err(refusal)
    stmt = "" if raw.get("statement") is None else str(raw.get("statement"))
    return EntryRequest(
        entry_id,
        str(raw.get("kind", "")),
        stmt,
        _evidence(raw.get("evidence"), site),
        targets,
        _proofs(raw, site),
        admission=adm,
        status=_text(raw.get("status")),
        invariant_id=inv_id,
        supersedes=_identifiers(raw.get("supersedes")),
        replace_evidence=repl is True,
        ruling=not raw.get("target") and inv_id is None and adm is None,
    )


def _entry(position: int, raw: Any, problems: list[Problem]) -> EntryRequest | None:
    if (entry := read_producer_entry(position, raw, problems)) is None:
        return None
    site = _Site(
        f"entries[{position}] ({entry.entry_id})", "entries", problems, position, entry.entry_id
    )
    keep, scope, upd, issues = record_keep.read_entry_keep_and_scope_detailed(
        raw, entry, site.where
    )
    site.add_detailed(issues)
    if entry.ruling:
        return entry
    if entry.invariant_id is None and entry.admission is None:
        msg = "a new invariant carries the curator's 'admission' {criteria, justification}"
        site.err(msg, "admission")
    title, title_problem = read_title(raw, new_rule=entry.invariant_id is None)
    if title_problem is not None:
        site.err(title_problem, "title")
    return replace(entry, scope=scope, scope_updates=upd, keep=keep, title=title)


def _misplaced_dependent_deferral_keys(
    kind: RecordKind | None, raw: Mapping[str, Any], site: _Site
) -> set[str]:
    if kind != "dependent":
        return set()
    misplaced = sorted(DEPENDENT_DEFERRAL_OP_KEYS & set(raw))
    for bad_key in misplaced:
        site.sub(f".{bad_key}", bad_key).err(
            f"move '{bad_key}' inside 'fields' (never top-level on the record); "
            "confirmation writes on an edited document may combine 'confirmed' + "
            "'stands_on' with 'redefer', 'resolveDeferrals', or 'defer' in one write"
        )
    return set(misplaced)


def _check_record_fields(
    spec: record_keep.RecordKeepInput, site: _Site, misplaced: set[str]
) -> tuple[bool, tuple[str, ...]]:
    owned = sorted(WRITER_OWNED_FIELDS & set(spec.fields))
    if owned:
        site.err(f"the writer owns {owned}; remove them from 'fields'", "fields")
    if refusal := typed_state_refusal(spec.fields.get("status")):
        site.sub(".fields.status", "fields.status").err(refusal)
    if unknown := sorted(set(spec.raw) - _RECORD_KEYS - misplaced):
        site.err(f"unknown record key(s) {unknown}")
    if spec.record_id is None and _text(spec.raw.get("slug")) is None:
        site.err("a new record names its display 'slug'", "slug")
    keep, issues = record_keep.read_record_keep_and_scope(spec)
    patch_issues = stands_on_patch.stands_on_patch_problems(
        spec.raw, spec.kind, spec.record_id, spec.where, read_locator
    )
    site.add_detailed((*issues, *patch_issues))
    return bool(owned), keep


def _record(position: int, raw: Any, problems: list[Problem]) -> RecordRequest | None:
    where = f"records[{position}]"
    if not isinstance(raw, Mapping):
        _Site(where, "records", problems, position).err(
            "a record is a JSON object", None, "object", raw
        )
        return None
    key, record_id = _text(raw.get("key")), _text(raw.get("id"))
    kind = next((k for k in RECORD_PREFIXES if k == raw.get("kind")), None)
    site = _Site(where, "records", problems, position, record_id or key)
    misplaced = _misplaced_dependent_deferral_keys(kind, raw, site)
    fields = raw.get("fields")
    if key is None:
        site.err("a record carries its local 'key'", "key")
    if kind is None:
        site.err(f"'kind' is one of {sorted(RECORD_PREFIXES)}", "kind")
    if not isinstance(fields, Mapping):
        site.err("'fields' holds the record's own fields", "fields", "object", fields)
        return None
    spec = record_keep.RecordKeepInput(raw, kind, record_id, fields, where)
    has_owned, keep = _check_record_fields(spec, site, misplaced)
    if key is None or kind is None or has_owned:
        return None
    for one in record_title_problems(kind, spec.record_id, fields):
        site.sub(".fields", "fields.title").err(one, exp="str", obs=fields.get("title", _UNSET))
    return RecordRequest(
        key,
        kind,
        dict(fields),
        _text(raw.get("entry")),
        spec.record_id,
        _text(raw.get("slug")),
        bool(raw.get("remove")),
        keep,
    )


def _cover(value: Any, site: _Site) -> CoverRequest | None:
    if isinstance(value, str) and value.strip():
        return CoverRequest(entry_id=value)
    if not isinstance(value, Mapping):
        msg = "a cover is an entry ID or {id, path?, locator?, rationale?, remove?} or {handoff}"
        site.err(msg, None, "str|object", value)
        return None
    if (handoff := _text(value.get("handoff"))) is not None:
        return CoverRequest(handoff=handoff)
    if (entry_id := _text(value.get("id"))) is None:
        site.err("a cover names the entry 'id' it covers", "id")
        return None
    rem = value.get("remove") is True
    ok_l, loc = _cover_locator(value, site)
    ok_p, path = _cover_path(value, rem, site)
    ok_r, rat = _cover_rationale(value, rem, site)
    if not (ok_l and ok_p and ok_r):
        return None
    return CoverRequest(entry_id=entry_id, locator=loc, remove=rem, path=path, rationale=rat)


def _cover_locator(value: Mapping[str, Any], site: _Site) -> tuple[bool, LocatorRequest | None]:
    if value.get("locator") is None:
        return True, None
    if isinstance(read := read_locator(value.get("locator")), str):
        site.err(read, "locator")
        return False, None
    return True, read


def _cover_path(value: Mapping[str, Any], remove: bool, site: _Site) -> tuple[bool, str | None]:
    if "path" not in value:
        return True, None
    if remove:
        site.err("a cover either removes its entry or moves it to a path", "path")
        return False, None
    try:
        raw = value["path"]
        return True, require_repository_path(raw if isinstance(raw, str) else "")
    except ValueError as error:
        site.err(f"a cover's path is not a repository path: {error}", "path")
        return False, None


def _cover_rationale(
    value: Mapping[str, Any], remove: bool, site: _Site
) -> tuple[bool, str | None]:
    if "rationale" not in value:
        return True, None
    if (rationale := _text(value["rationale"])) is None:
        site.err("a cover's rationale is a non-empty text", "rationale")
        return False, None
    if remove:
        site.err("a cover either removes its entry or revises its rationale", "rationale")
        return False, None
    return True, rationale


def _row_deferral_ids(raw: Mapping[str, Any], site: _Site) -> list[str] | None:
    if (ids := raw.get("deferralIds")) is None:
        return None
    if isinstance(ids, list) and ids and all(isinstance(x, str) and x.strip() for x in ids):
        return list(ids)
    msg = "'deferralIds' is a non-empty list of deferral IDs (DFR-...)"
    site.err(msg, "deferralIds", "list[str]", ids)
    return None


def _row_shape_ok(raw: Mapping[str, Any], site: _Site) -> bool:
    if owned := sorted({"id", "revision", "sources"} & set(raw)):
        site.err(f"the writer owns {owned}; remove them from the row")
    if unknown := sorted(set(raw) - _ROW_KEYS - {"id", "revision", "sources"}):
        site.err(f"unknown row key(s) {unknown}; known: {sorted(_ROW_KEYS)}")
    if (bc := raw.get("because")) is not None and not isinstance(bc, list):
        msg = "'because' is a list of decision IDs or requirement objects (e.g. [\"DEC-...\"]), never a bare string"
        site.err(msg, "because", "list", bc)
    if (ref := raw.get("ref")) is not None and not isinstance(ref, Mapping):
        site.err("'ref' is an object naming one row, invariant, ...", "ref", "object", ref)
    cons = raw.get("considered")
    if cons is not None and (
        not isinstance(cons, list) or not all(isinstance(x, str) and x.strip() for x in cons)
    ):
        msg = f"'considered' is a list of family IDs, not {cons!r}; name every examined family as a non-blank string"
        site.err(msg, "considered", "list[str]", cons)
        return False
    return True


def _row(position: int, raw: Any, problems: list[Problem]) -> RowRequest | None:
    where = f"history[{position}]"
    if not isinstance(raw, Mapping):
        _Site(where, "history", problems, position).err(
            "a row is a JSON object", None, "object", raw
        )
        return None
    subject, disposition, reason = (
        _text(raw.get("subject")),
        _text(raw.get("disposition")),
        _text(raw.get("reason")),
    )
    site = _Site(where, "history", problems, position, subject)
    if not _row_shape_ok(raw, site):
        return None
    if subject is None or disposition is None or reason is None:
        site.err("a row carries 'subject', 'disposition' and 'reason'")
        return None
    raw_covers = raw.get("covers")
    if raw_covers is not None and not isinstance(raw_covers, list):
        site.err(
            "'covers' is a list of entry IDs or {id|handoff} objects",
            "covers",
            "list",
            raw_covers,
        )
        raw_covers = []
    covers = [
        c
        for i, o in enumerate(raw_covers or [], 1)
        if (c := _cover(o, site.sub(f".covers[{i}]", f"covers[{i}]"))) is not None
    ]
    because, deferral_ids = raw.get("because") or [], _row_deferral_ids(raw, site)
    items, item_issues = read_row_items(raw.get("items"))
    tests, test_issues = read_row_tests(raw)
    named_site = _Site(f"{where} ({subject})", "history", problems, position, subject)
    named_site.add_detailed(
        [(named_site.where, m, f, e, o) for m, f, e, o in (*item_issues, *test_issues)]
    )
    return RowRequest(
        position=position,
        subject=subject,
        disposition=disposition,
        reason=reason,
        items=items,
        covers=tuple(covers),
        effect=_text(raw.get("effect")),
        effect_supplied="effect" in raw,
        because=tuple(because) if isinstance(because, list) else (),
        examined=_identifiers(raw.get("examined")),
        considered=_identifiers(raw.get("considered")),
        ref=raw["ref"] if isinstance(raw.get("ref"), Mapping) else None,
        repoint=_repoints(raw.get("repoint"), named_site),
        deferral_ids=deferral_ids,
        tests=tests,
    )
