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
from dataclasses import dataclass, field, replace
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


@dataclass(frozen=True)
class Problem:
    """One reason the operation is refused: where it was written, and what is wrong."""

    where: str
    message: str

    def render(self) -> str:
        return f"{self.where}: {self.message}"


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
        return HandoffDocument(), [Problem("document", "the hand-off is a JSON list or object")]
    unknown = sorted(set(raw) - set(SECTIONS))
    if unknown:
        problems.append(Problem("document", f"unknown section(s) {unknown}; known: {SECTIONS}"))
    sections = {name: _section(raw, name, problems) for name in SECTIONS}
    entry_reader = read_producer_entry if producer_shapes else _entry
    entries = [
        entry
        for position, one in enumerate(sections["entries"], start=1)
        if (entry := entry_reader(position, one, problems)) is not None
    ]
    records = [
        record
        for position, one in enumerate(sections["records"], start=1)
        if (record := _record(position, one, problems)) is not None
    ]
    rows = [
        row
        for position, one in enumerate(sections["history"], start=1)
        if (row := _row(position, one, problems)) is not None
    ]
    _require_distinct_handles(entries, records, problems)
    if not producer_shapes:
        _require_attached_rulings(entries, records, problems)
    return (
        HandoffDocument(
            entries=tuple(entry for entry in entries if not entry.ruling),
            records=tuple(records),
            rows=tuple(rows),
            rulings=tuple(entry for entry in entries if entry.ruling),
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
        where = f"entry {entry.entry_id}"
        if entry.entry_id not in attached:
            problems.append(
                Problem(
                    where,
                    "the entry names no record (no target, admission or invariant_id, and no "
                    "records[] item names it in 'entry'), so it cannot be written to the "
                    "knowledge files: attach it to a record, or keep it task-local and leave it "
                    "out of this list",
                )
            )
        if entry.proofs:
            problems.append(
                Problem(
                    where,
                    "'proofs' prove an invariant, and this entry authors none: add 'scope' and "
                    "'admission', or name the stored invariant in 'invariant_id'",
                )
            )


def _section(raw: Mapping[str, Any], name: str, problems: list[Problem]) -> Sequence[Any]:
    value = raw.get(name, [])
    if not isinstance(value, list):
        problems.append(Problem(name, "a section is a JSON list"))
        return []
    return value


def _require_distinct_handles(
    entries: Sequence[EntryRequest], records: Sequence[RecordRequest], problems: list[Problem]
) -> None:
    seen: set[str] = set()
    for handle in [entry.entry_id for entry in entries] + [record.key for record in records]:
        if handle in seen:
            problems.append(Problem(f"{HANDLE_PREFIX}{handle}", "two items share this handle"))
        seen.add(handle)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _evidence(value: Any, where: str, problems: list[Problem]) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    if isinstance(value, list) and all(isinstance(one, str) for one in value):
        return tuple(one for one in value if one.strip())
    problems.append(Problem(where, "'evidence' is text or a list of text"))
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
        start, end = value.get("start"), value.get("end")
        if (
            isinstance(start, int)
            and isinstance(end, int)
            and not isinstance(start, bool)
            and 1 <= start <= end
        ):
            return LocatorRequest({"kind": "line_range", "start": start, "end": end})
        return "a line range is one-based and inclusive: 1 <= start <= end"
    if kind == "file":
        return LocatorRequest({"kind": "file"})
    return f"unknown locator kind {kind!r}"


def _targets(
    entry_id: str, raw: Mapping[str, Any], where: str, problems: list[Problem]
) -> tuple[TargetRequest, ...]:
    targets = raw.get("target") or []
    if not isinstance(targets, list):
        problems.append(Problem(where, "'target' is a list"))
        return ()
    realization = EntryRealization.read(raw)
    refused = realization_refusal(entry_id, realization, targets)
    if refused is not None:
        problems.append(Problem(where, f"[{refused[0]}] {refused[1]}"))
        return ()
    planned: list[TargetRequest] = []
    for position, target in enumerate(targets, start=1):
        at = f"{where}.target[{position}]"
        path = _text(target.get("path")) if isinstance(target, Mapping) else None
        if path is None or not isinstance(target, Mapping):
            problems.append(Problem(at, "a target names its repository-relative 'path'"))
            continue
        locator = read_locator(target.get("locator"))
        if isinstance(locator, str):
            problems.append(Problem(at, locator))
            continue
        authored = realization.for_target(target)
        planned.append(
            TargetRequest(
                position=position,
                path=path,
                locator=locator,
                role=ROLE_SPELLINGS.get(authored.role, authored.role),
                rationale=authored.rationale,
            )
        )
    return tuple(planned)


def read_test_reference(value: Any) -> TestReference | TestRangeReference | str:
    """Read ``path::name``, ``{path, symbol}`` or ``{path, locator: {kind: line_range, …}}``."""

    if isinstance(value, Mapping):
        return _mapping_test_reference(value)
    if isinstance(value, str):
        return _written_test_reference(value)
    return not_a_test_reference(value)


def _mapping_test_reference(value: Mapping[str, Any]) -> TestReference | TestRangeReference | str:
    """A test written as an object: by its symbol, or by the lines of a case no name reaches."""

    path, name = _text(value.get("path")), _text(value.get("symbol"))
    if path and name:
        return TestReference(path, name)
    if path and "locator" in value:
        return _range_test_reference(path, value.get("locator"))
    return not_a_test_reference(value)


def _range_test_reference(path: str, locator: Any) -> TestRangeReference | str:
    """A test named by its lines; only a line-range locator says where a case sits."""

    read = read_locator(locator)
    if isinstance(read, str):
        return read
    if read.kind != "line_range":
        return (
            "a test's 'locator' names the case's lines: {path, locator: "
            "{kind: line_range, start, end}}"
        )
    return TestRangeReference(path, read)


def _written_test_reference(value: str) -> TestReference | str:
    """A test written as ``path::name`` or as a pytest test ID."""

    case = CASE_PROOF.fullmatch(value.strip())
    if case is not None:
        return TestReference(case["path"], case["name"])
    match = TEST_ID.fullmatch(value.strip())
    if match is not None:
        return TestReference(match["path"], match["name"].replace("::", "."))
    return not_a_test_reference(value)


def _proofs(
    raw: Mapping[str, Any], where: str, problems: list[Problem]
) -> tuple[ProofRequest, ...]:
    proofs = raw.get("proofs") or []
    if not isinstance(proofs, list):
        problems.append(Problem(where, "'proofs' is a list of {test, facet}"))
        return ()
    planned: list[ProofRequest] = []
    for position, proof in enumerate(proofs, start=1):
        at = f"{where}.proofs[{position}]"
        if not isinstance(proof, Mapping):
            problems.append(Problem(at, "a proof is {test, facet}"))
            continue
        test = read_test_reference(proof.get("test"))
        facet = _text(proof.get("facet"))
        if isinstance(test, str):
            problems.append(Problem(at, test))
        elif facet is None:
            problems.append(
                Problem(at, "the curator authors the proof's 'facet': what this test demonstrates")
            )
        else:
            planned.append(ProofRequest(position=position, test=test, facet=facet))
    return tuple(planned)


def _repoints(value: Any, where: str, problems: list[Problem]) -> tuple[RepointRequest, ...]:
    """Read a row's ``repoint`` items: the link each re-points, and where its code now lives.

    A link is named at most once: a second item for the same link is a shape problem, not a
    sequence of re-points, so nothing here depends on which one came first (MIK-R194 rule 4).
    """

    if value is None:
        return ()
    if not isinstance(value, list):
        problems.append(Problem(where, "'repoint' is a list of {link, path, locator}"))
        return ()
    found: list[RepointRequest] = []
    for position, item in enumerate(value, start=1):
        at = f"{where}.repoint[{position}]"
        if not isinstance(item, Mapping):
            problems.append(Problem(at, "a repoint is {link, path, locator}"))
            continue
        unknown = sorted(set(item) - {"link", "path", "locator"})
        if unknown:
            problems.append(Problem(at, f"unknown repoint key(s) {unknown}"))
            continue
        link = item.get("link")
        if not isinstance(link, int) or isinstance(link, bool) or link < 0:
            problems.append(
                Problem(
                    at, "'link' is the 0-based position of the decision's fired reconsider_on link"
                )
            )
            continue
        path = _text(item.get("path"))
        if path is None:
            problems.append(Problem(at, "a repoint names the 'path' the code now lives at"))
            continue
        locator = read_locator(item.get("locator"))
        if isinstance(locator, str):
            problems.append(Problem(at, locator))
            continue
        found.append(RepointRequest(position=position, link=link, path=path, locator=locator))
    named = [one.link for one in found]
    twice = sorted({link for link in named if named.count(link) > 1})
    if twice:
        problems.append(Problem(where, f"'repoint' names link(s) {twice} more than once"))
        return ()
    return tuple(found)


def _identifiers(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    if isinstance(value, list):
        return tuple(str(one) for one in value if isinstance(one, str) and one.strip())
    return ()


def read_producer_entry(position: int, raw: Any, problems: list[Problem]) -> EntryRequest | None:
    """Decode one entry's shared fields without inventing its Curator-owned keys."""

    where = f"entries[{position}]"
    if not isinstance(raw, Mapping):
        problems.append(Problem(where, "an entry is a JSON object"))
        return None
    entry_id = _text(raw.get("id"))
    if entry_id is None:
        problems.append(Problem(where, "every entry carries its own 'id'"))
        return None
    where = f"entries[{position}] ({entry_id})"
    invariant_id = _text(raw.get("invariant_id"))
    admission = raw.get("admission")
    targets = _targets(entry_id, raw, where, problems)
    replacement = raw.get("replace_evidence", False)
    if not isinstance(replacement, bool):
        problems.append(Problem(where, "replace_evidence is a boolean"))
    if refusal := typed_state_refusal(raw.get("status")):
        problems.append(Problem(f"{where}.status", refusal))
    entry = EntryRequest(
        ruling=not raw.get("target") and invariant_id is None and admission is None,
        entry_id=entry_id,
        kind=str(raw.get("kind", "")),
        statement="" if raw.get("statement") is None else str(raw.get("statement")),
        evidence=_evidence(raw.get("evidence"), where, problems),
        targets=targets,
        proofs=_proofs(raw, where, problems),
        admission=admission,
        status=_text(raw.get("status")),
        invariant_id=invariant_id,
        supersedes=_identifiers(raw.get("supersedes")),
        replace_evidence=replacement is True,
    )
    return entry


def _add_problems(problems: list[Problem], issues: Sequence[tuple[str, str]]) -> None:
    problems.extend(Problem(where, message) for where, message in issues)


def _entry(position: int, raw: Any, problems: list[Problem]) -> EntryRequest | None:
    entry = read_producer_entry(position, raw, problems)
    if entry is None:
        return None
    where = f"entries[{position}] ({entry.entry_id})"
    keep, scope, scope_updates, issues = record_keep.read_entry_keep_and_scope(raw, entry, where)
    _add_problems(problems, issues)
    if entry.ruling:
        return entry
    if entry.invariant_id is None and entry.admission is None:
        msg = "a new invariant carries the curator's 'admission' {criteria, justification}"
        problems.append(Problem(where, msg))
    title, title_problem = read_title(raw, new_rule=entry.invariant_id is None)
    if title_problem is not None:
        problems.append(Problem(where, title_problem))
    return replace(entry, scope=scope, scope_updates=scope_updates, keep=keep, title=title)


def _record_kind(value: Any) -> RecordKind | None:
    return next((kind for kind in RECORD_PREFIXES if kind == value), None)


def _misplaced_dependent_deferral_keys(
    kind: RecordKind | None, raw: Mapping[str, Any], where: str, problems: list[Problem]
) -> set[str]:
    if kind != "dependent":
        return set()
    misplaced = sorted(DEPENDENT_DEFERRAL_OP_KEYS & set(raw))
    for bad_key in misplaced:
        problems.append(
            Problem(
                f"{where}.{bad_key}",
                f"move '{bad_key}' inside 'fields' (never top-level on the record); "
                "confirmation writes on an edited document may combine 'confirmed' + "
                "'stands_on' with 'redefer', 'resolveDeferrals', or 'defer' in one write",
            )
        )
    return set(misplaced)


def _check_record_fields(
    spec: record_keep.RecordKeepInput, misplaced: set[str], problems: list[Problem]
) -> tuple[bool, tuple[str, ...]]:
    owned = sorted(WRITER_OWNED_FIELDS & set(spec.fields))
    if owned:
        problems.append(Problem(spec.where, f"the writer owns {owned}; remove them from 'fields'"))
    if refusal := typed_state_refusal(spec.fields.get("status")):
        problems.append(Problem(f"{spec.where}.fields.status", refusal))
    if unknown := sorted(set(spec.raw) - _RECORD_KEYS - misplaced):
        problems.append(Problem(spec.where, f"unknown record key(s) {unknown}"))
    if spec.record_id is None and _text(spec.raw.get("slug")) is None:
        problems.append(Problem(spec.where, "a new record names its display 'slug'"))
    keep, issues = record_keep.read_record_keep_and_scope(spec)
    patch_issues = stands_on_patch.stands_on_patch_problems(
        spec.raw, spec.kind, spec.record_id, spec.where, read_locator
    )
    _add_problems(problems, (*issues, *patch_issues))
    return bool(owned), keep


def _record(position: int, raw: Any, problems: list[Problem]) -> RecordRequest | None:
    where = f"records[{position}]"
    if not isinstance(raw, Mapping):
        problems.append(Problem(where, "a record is a JSON object"))
        return None
    key, kind = _text(raw.get("key")), _record_kind(raw.get("kind"))
    misplaced = _misplaced_dependent_deferral_keys(kind, raw, where, problems)
    fields = raw.get("fields")
    if key is None:
        problems.append(Problem(where, "a record carries its local 'key'"))
    if kind is None:
        problems.append(Problem(where, f"'kind' is one of {sorted(RECORD_PREFIXES)}"))
    if not isinstance(fields, Mapping):
        problems.append(Problem(where, "'fields' holds the record's own fields"))
        return None
    spec = record_keep.RecordKeepInput(raw, kind, _text(raw.get("id")), fields, where)
    has_owned, keep = _check_record_fields(spec, misplaced, problems)
    if key is None or kind is None or has_owned:
        return None
    title_issues = [
        (f"{where}.fields", one) for one in record_title_problems(kind, spec.record_id, fields)
    ]
    _add_problems(problems, title_issues)
    return RecordRequest(
        key=key,
        kind=kind,
        fields=dict(fields),
        entry=_text(raw.get("entry")),
        record_id=spec.record_id,
        slug=_text(raw.get("slug")),
        remove=bool(raw.get("remove")),
        keep=keep,
    )


def _cover(value: Any, where: str, problems: list[Problem]) -> CoverRequest | None:
    if isinstance(value, str) and value.strip():
        return CoverRequest(entry_id=value)
    if not isinstance(value, Mapping):
        problems.append(
            Problem(
                where,
                "a cover is an entry ID or {id, path?, locator?, rationale?, remove?} or {handoff}",
            )
        )
        return None
    handoff = _text(value.get("handoff"))
    if handoff is not None:
        return CoverRequest(handoff=handoff)
    entry_id = _text(value.get("id"))
    if entry_id is None:
        problems.append(Problem(where, "a cover names the entry 'id' it covers"))
        return None
    remove = value.get("remove") is True
    valid, locator = _cover_locator(value, where, problems)
    valid_path, path = _cover_path(value, remove, where, problems)
    valid_rationale, rationale = _cover_rationale(value, remove, where, problems)
    if not (valid and valid_path and valid_rationale):
        return None
    return CoverRequest(
        entry_id=entry_id, locator=locator, remove=remove, path=path, rationale=rationale
    )


def _cover_locator(
    value: Mapping[str, Any], where: str, problems: list[Problem]
) -> tuple[bool, LocatorRequest | None]:
    """A cover's optional ``locator``: whether it reads, and the locator when named."""

    if value.get("locator") is None:
        return True, None
    read = read_locator(value.get("locator"))
    if isinstance(read, str):
        problems.append(Problem(where, read))
        return False, None
    return True, read


def _cover_path(
    value: Mapping[str, Any], remove: bool, where: str, problems: list[Problem]
) -> tuple[bool, str | None]:
    """A cover's ``path`` (review F1, N7): whether it is acceptable, and the path when named.

    A path is a plain repository-relative path; one that is empty, absolute or escapes the
    repository is a named problem, and so is a path on a cover that also removes its entry.
    """

    if "path" not in value:
        return True, None
    if remove:
        problems.append(Problem(where, "a cover either removes its entry or moves it to a path"))
        return False, None
    raw = value["path"]
    try:
        return True, require_repository_path(raw if isinstance(raw, str) else "")
    except ValueError as error:
        problems.append(Problem(where, f"a cover's path is not a repository path: {error}"))
        return False, None


def _cover_rationale(
    value: Mapping[str, Any], remove: bool, where: str, problems: list[Problem]
) -> tuple[bool, str | None]:
    """A cover's ``rationale``: whether it is acceptable, and the text when named.

    The entry's rationale is revised in place under the invariant's row, so a re-anchored entry
    whose old rationale no longer describes the code keeps its ID. A blank rationale, or one on a
    cover that removes its entry, is a named problem.
    """

    if "rationale" not in value:
        return True, None
    rationale = _text(value["rationale"])
    if rationale is None:
        problems.append(Problem(where, "a cover's rationale is a non-empty text"))
        return False, None
    if remove:
        problems.append(Problem(where, "a cover either removes its entry or revises its rationale"))
        return False, None
    return True, rationale


def _row(position: int, raw: Any, problems: list[Problem]) -> RowRequest | None:
    where = f"history[{position}]"
    if not isinstance(raw, Mapping):
        problems.append(Problem(where, "a row is a JSON object"))
        return None
    owned = sorted({"id", "revision", "sources"} & set(raw))
    if owned:
        problems.append(Problem(where, f"the writer owns {owned}; remove them from the row"))
    unknown = sorted(set(raw) - _ROW_KEYS - {"id", "revision", "sources"})
    if unknown:
        problems.append(Problem(where, f"unknown row key(s) {unknown}; known: {sorted(_ROW_KEYS)}"))
    if raw.get("because") is not None and not isinstance(raw.get("because"), list):
        problems.append(
            Problem(
                where,
                "'because' is a list of decision IDs or requirement objects "
                '(e.g. ["DEC-..."]), never a bare string',
            )
        )
    if raw.get("ref") is not None and not isinstance(raw.get("ref"), Mapping):
        problems.append(Problem(where, "'ref' is an object naming one row, invariant, ..."))
    considered_raw = raw.get("considered")
    if considered_raw is not None and (
        not isinstance(considered_raw, list)
        or not all(isinstance(one, str) and one.strip() for one in considered_raw)
    ):
        # Malformed members are named and refused here, never laundered into a different
        # examination: an intentional empty list stays the only empty form (MIK-R53 rule 6).
        problems.append(
            Problem(
                where,
                f"'considered' is a list of family IDs, not {considered_raw!r}; "
                "name every examined family as a non-blank string",
            )
        )
        return None
    subject, disposition, reason = (
        _text(raw.get("subject")),
        _text(raw.get("disposition")),
        _text(raw.get("reason")),
    )
    if subject is None or disposition is None or reason is None:
        problems.append(Problem(where, "a row carries 'subject', 'disposition' and 'reason'"))
        return None
    covers = [
        cover
        for index, one in enumerate(raw.get("covers") or [], start=1)
        if (cover := _cover(one, f"{where}.covers[{index}]", problems)) is not None
    ]
    because = raw.get("because") or []
    deferral_ids_raw = raw.get("deferralIds")
    deferral_ids: list[str] | None = None
    if deferral_ids_raw is not None:
        if (
            not isinstance(deferral_ids_raw, list)
            or not deferral_ids_raw
            or not all(isinstance(one, str) and one.strip() for one in deferral_ids_raw)
        ):
            problems.append(
                Problem(where, "'deferralIds' is a non-empty list of deferral IDs (DFR-...)")
            )
        else:
            deferral_ids = list(deferral_ids_raw)
    items, refusals = read_row_items(raw.get("items"))
    tests, test_refusals = read_row_tests(raw)
    problems.extend(
        Problem(f"{where} ({subject})", refusal) for refusal in (*refusals, *test_refusals)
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
        repoint=_repoints(raw.get("repoint"), f"{where} ({subject})", problems),
        deferral_ids=deferral_ids,
        tests=tests,
    )
