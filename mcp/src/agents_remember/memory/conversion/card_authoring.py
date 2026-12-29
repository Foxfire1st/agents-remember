"""Authoring a converted card's references: citation rows in, resolved sidecar references out.

A converted card's evidence is ``- <finding> [n]`` lines whose ``[n]`` names a reference in the card's
sidecar, each target an anchor (``blob``, ``content`` and a locator) the validator checks (MIK-R21
rule 1, MIK-R22). A curator never writes that JSON by hand. They write the evidence in the grammar
they already use, a citation table:

    | Finding | Anchor | Source |
    | --- | --- | --- |
    | The journal is replayed on resume. | `replay_journal` | src/pkg/journal.py:10-40 |

and the fixer (``citation_fix`` / ``memory-citations --fix`` on a converted tree) authors it:

* every real row becomes ``- <finding> [n]`` where the table stood, ``n`` the next free reference
  number of the card's sidecar, and ``references[n]`` is resolved against the **code working tree**
  by the conversion's own rules (:func:`.citations.row_reference`: symbols the extractor binds once,
  ``path:start-end`` ranges, whole files, URLs; anything else ``unresolved``, reported);
* a row whose finding ends in an existing ``[n]`` re-authors reference ``n`` instead: its targets are
  resolved again at the working tree and its note replaced. This is how a curator refreshes a
  reference after the code changed;
* a placeholder row (anchor and source both empty or ``n/a``) keeps its finding as prose;
* a card without a sidecar gets one: ``ar-onboarding-file/v1`` (``path`` the card's source,
  ``realizes: []``) or, for an ``overview.md``, ``ar-onboarding-route/v1`` (``path`` the route);
* when one card is named (``only``), the references its Markdown no longer cites are removed from its
  sidecar. This is how a curator removes a reference: delete its line, then run the fixer on the card.

A new card for a new source file is therefore Markdown the curator writes (title, governing overview
link, prose and a citation table) and one fixer run.

**Refusals, by name, and nothing of the card is written:** a sidecar that is not valid JSON or does not
parse as a sidecar, before or after the authoring; a row that re-authors ``[n]`` while another
evidence line (``- <finding> [n]``) still cites it, which would silently re-point that line; and a
table delimiter row inside a table one of whose headers is a citation header, which is two tables
with no blank line between them (the table reader ends a table only at a blank line, so the second
table's header and delimiter would be authored as findings, or a citation table below another table
would be skipped). The refusal names the line; a blank line above the second header fixes it. **Every
card is checked before anything is written**, so a run never stops with some cards written and others
not: the cards that pass are written, the refused ones are named, and the run reports ``refused``.
Cards without a citation table are never touched (except the named card's unused references).

**The note-only revision (MIK-R198 rule 6a).** Re-authoring a reference through a table row resolves its
targets again, so a note cannot be revised that way without also re-resolving what the reference points
at. :func:`revise_reference_note` is that one missing act: it replaces one reference's ``note`` and
nothing else, keyed by ``(sidecar path, references key [n])``. Every target, anchor and other reference
stays byte-identical, no reference number is minted, and the repairing leaf is recorded as the author. It
refuses a missing key, an input whose base digest is not the sidecar's current bytes, an empty note, an
absent sidecar, and unconverted memory -- and, after the write, re-reads the file and refuses rather than
report success if anything other than that note changed.
"""

from __future__ import annotations

import copy
import hashlib
import re
from collections.abc import Collection, Generator, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any, Final

from agents_remember.errors import CardAuthoringError
from agents_remember.kernel.atomic_write import atomic_write_bytes, atomic_write_text
from agents_remember.kernel.onboarding_doc import fence_delimiter, unfenced_lines
from agents_remember.memory.conversion.cards import EVIDENCE_HEADING, CitationRow
from agents_remember.memory.conversion.citations import RowContext, TargetTally, row_reference
from agents_remember.memory.conversion.code_objects import CodeObjects
from agents_remember.memory_quality.converted_cards import card_sidecar_path, is_overview
from agents_remember.memory_quality.knowledge_validator.markers import (
    _MARKER,
    Marker,
    _escaped,
    _paragraphs,
    _prose_spans,
    escape_markers,
    find_markers,
)
from agents_remember.memory_quality.knowledge_validator.trees import is_excluded_from_knowledge
from agents_remember.memory_quality.style.citations import cells, model
from agents_remember.memory_quality.style.document_shape import tables
from agents_remember.models.curation_pipeline.contracts import StructuredCitation, WriteManifest
from agents_remember.models.knowledge_files.canonical import canonical_text, parse_json
from agents_remember.models.knowledge_files.documents import (
    LAYOUT_MARKER_PATH,
    ONBOARDING_ROOT,
    parse_document,
)
from agents_remember.models.knowledge_files.sidecars import (
    FILE_SIDECAR_SCHEMA,
    ROOT_ROUTE_PATH,
    ROUTE_SIDECAR_SCHEMA,
)
from agents_remember.worktrees.modules.git import worktree_candidate_tree

__all__ = [
    "CardAuthoringError",
    "NoteRevision",
    "NoteRevisionRefused",
    "StructuredCitation",
    "author_card_references",
    "author_structured_references",
    "authoring_code_scope",
    "protected_note_refs",
    "revise_reference_note",
]

_NAMED: Final = re.compile(r"^(?P<finding>.*?)\s*\[(?P<number>[0-9]+)\]\s*$")
_LIST_ITEM: Final = re.compile(r"^\s*[-*+]\s")
_REMOVED: Final = None


@dataclass
class _Code:
    """The code working tree, captured once, as the rows' anchors are resolved against it."""

    root: Path
    _context: tuple[CodeObjects, dict[str, str], frozenset[str]] | None = None

    def objects(self) -> tuple[CodeObjects, dict[str, str], frozenset[str]]:
        if self._context is None:
            with TemporaryDirectory(prefix="ar-card-authoring-") as scratch:
                tree = worktree_candidate_tree(self.root, Path(scratch) / "index")
            objects = CodeObjects(self.root)
            self._context = (
                objects,
                dict(objects.tree(tree)),
                CodeObjects.link_paths(objects.tree_modes(tree)),
            )
        return self._context


_authoring_code_in_call: ContextVar[_Code | None] = ContextVar("card_authoring_code", default=None)
_protected_note_refs_in_call: ContextVar[frozenset[int]] = ContextVar(
    "card_authoring_protected_note_refs", default=frozenset()
)


@contextmanager
def protected_note_refs(refs: Collection[int]) -> Generator[frozenset[int]]:
    """Protect note-revised reference numbers from re-authoring or pruning during authoring."""

    protected = frozenset(refs)
    token = _protected_note_refs_in_call.set(protected)
    try:
        yield protected
    finally:
        _protected_note_refs_in_call.reset(token)


@contextmanager
def authoring_code_scope(code_root: Path) -> Iterator[_Code]:
    """Share one lazy :class:`_Code` capture across cards authored in one tool call."""

    code = _Code(code_root)
    token = _authoring_code_in_call.set(code)
    try:
        yield code
    finally:
        _authoring_code_in_call.reset(token)


def _active_code(code_root: Path) -> _Code:
    active = _authoring_code_in_call.get()
    if active is not None and active.root == code_root:
        return active
    return _Code(code_root)


@dataclass
class _Report:
    cards: list[str] = field(default_factory=list)
    created: list[str] = field(default_factory=list)
    authored: int = 0
    reauthored: int = 0
    removed: int = 0
    refused: list[dict[str, str]] = field(default_factory=list)
    tally: TargetTally = field(default_factory=TargetTally)

    def document(self, dry_run: bool, *, written_paths: tuple[str, ...] = ()) -> dict[str, Any]:
        return {
            "dryRun": dry_run,
            "authoredReferences": self.authored,
            "reauthoredReferences": self.reauthored,
            "removedReferences": self.removed,
            "authoredCards": self.cards,
            "createdSidecars": self.created,
            "unresolvedTargets": self.tally.unresolved,
            "refused": self.refused,
            "writeManifest": WriteManifest(
                written=() if dry_run else tuple(dict.fromkeys(written_paths))
            ).to_dict(),
        }


def _citation_columns(header: tables.Row) -> tuple[int, int, int] | None:
    columns = [cell.strip().lower() for cell in header.cells]
    wanted = (cells.FINDING_COLUMN, cells.ANCHOR_COLUMN, cells.SOURCE_COLUMN)
    if not set(wanted) <= set(columns):
        return None
    finding, anchor, source = (columns.index(name) for name in wanted)
    return finding, anchor, source


_DELIMITER_CELL = re.compile(r"^:?-{3,}:?$")
"""A Markdown delimiter cell: three dashes or more, with optional alignment colons. The table
reader's own pattern takes a single dash, which a body cell may hold (L37 review R5-6)."""


def _is_delimiter(row: tables.Row) -> bool:
    return bool(row.cells) and all(_DELIMITER_CELL.match(cell) for cell in row.cells)


def _merged_tables(found: list[tuple[tables.Row, list[tables.Row]]]) -> str | None:
    """Why a card is refused: a second table starts inside one, and one of the two holds citations.

    A table whose headers are no citation headers is not this fixer's business and is left alone,
    so no card without a citation table is ever refused here.
    """

    for header, body in found:
        for position, row in enumerate(body):
            if not _is_delimiter(row):
                continue
            second = body[position - 1] if position else header
            if _citation_columns(header) is None and _citation_columns(second) is None:
                continue
            return (
                f"line {row.index + 1} is a table delimiter row inside the table that starts at "
                f"line {header.index + 1}: two tables with no blank line between them read as "
                f"one table. Put a blank line above line {second.index + 1}"
            )
    return None


def _new_sidecar(card: str) -> dict[str, Any]:
    relative = card.removeprefix(f"{ONBOARDING_ROOT}/")
    if is_overview(card):
        parent = PurePosixPath(relative).parent.as_posix()
        route = ROOT_ROUTE_PATH if parent in {"", "."} else parent
        return {"schema": ROUTE_SIDECAR_SCHEMA, "path": route, "references": {}}
    own = relative.removesuffix(".md")
    return {"schema": FILE_SIDECAR_SCHEMA, "path": own, "references": {}, "realizes": []}


@dataclass
class _Card:
    """One card being authored: its lines, its sidecar, and the next free reference number."""

    path: str
    lines: list[str | None]
    sidecar: dict[str, Any]
    created: bool
    next_number: int = 1
    authored: int = 0
    removed: int = 0
    reauthored: dict[int, int] = field(default_factory=dict)
    """Each re-authored reference number, to the (0-based) line of the row that re-authors it."""

    def number_for(self, finding: str, line: int) -> tuple[str, int]:
        """``(finding without its marker, the reference number)``; a re-authoring is recorded."""

        named = _NAMED.match(finding)
        references = self.sidecar["references"]
        if named is not None and named["number"] in references:
            number = int(named["number"])
            if number in self.reauthored:
                # One run re-authors a reference once: a second row would overwrite the first
                # row's reference and leave two evidence lines citing one number.
                raise _Refused(
                    f"lines {self.reauthored[number] + 1} and {line + 1} both re-author "
                    f"reference [{number}]: keep one row, or give the other no number so it "
                    "becomes a new reference"
                )
            self.reauthored[number] = line
            return named["finding"].strip(), number
        number = self.next_number
        self.next_number += 1
        self.authored += 1
        return finding, number

    @property
    def changed(self) -> bool:
        return bool(self.authored or self.reauthored or self.removed) or None in self.lines

    def text(self) -> str:
        return "\n".join(line for line in self.lines if line is not None) + "\n"


def _context(card: _Card, code: _Code) -> RowContext:
    objects, tree, symlinks = code.objects()
    own = None if is_overview(card.path) else card.sidecar["path"]
    return RowContext(
        card=card.path,
        own_path=own,
        tree=tree,
        objects=objects,
        route_sidecar=own is None,
        symlinks=symlinks,
    )


def _is_placeholder(anchor_cell: str, source_cell: str) -> bool:
    return all(
        cell.strip("`").strip().lower() in model.NO_CITATION_MARKERS
        for cell in (anchor_cell, source_cell)
    )


def _author_row(
    card: _Card, row: tables.Row, columns: tuple[int, int, int], code: _Code, tally: TargetTally
) -> None:
    padded = [*row.cells, *[""] * max(0, max(columns) + 1 - len(row.cells))]
    finding, anchor_cell, source_cell = (padded[at].strip() for at in columns)
    if _is_placeholder(anchor_cell, source_cell):
        card.lines[row.index] = finding or _REMOVED
        return
    finding, number = card.number_for(finding, row.index)
    citation = CitationRow(
        finding=finding,
        anchor_cell=anchor_cell,
        source_cell=source_cell,
        claim=cells.parse_row(row.index + 1, anchor_cell, source_cell),
        section="",
    )
    card.sidecar["references"][str(number)] = row_reference(citation, _context(card, code), tally)
    shown = escape_markers(finding)
    card.lines[row.index] = f"- {shown} [{number}]" if shown else f"- [{number}]"


class _Refused(ValueError):
    """Why one card is not authored; nothing of it is written."""


def _existing_sidecar(memory_root: Path, card: str) -> dict[str, Any] | None:
    """The card's sidecar, parsed and valid, or ``None`` when it has none."""

    path = memory_root / card_sidecar_path(card)
    if not path.is_file():
        return None
    try:
        sidecar = parse_json(path.read_text(encoding="utf-8"))
        parse_document(sidecar)
    except (ValueError, TypeError) as error:
        raise _Refused(f"its sidecar {card_sidecar_path(card)} does not parse: {error}") from error
    return sidecar


def _load(memory_root: Path, card: str, *, named: bool) -> _Card | None:
    """The card when it holds a citation table (or is the one named), else ``None``: untouched."""

    text = (memory_root / card).read_text(encoding="utf-8")
    source = text[:-1] if text.endswith("\n") else text
    lines = source.split("\n")
    found = tables.tables(unfenced_lines(lines))
    merged = _merged_tables(found)
    if merged is not None:
        raise _Refused(merged)
    tabled = any(_citation_columns(header) for header, _ in found)
    if not tabled and not named:
        return None
    existing = _existing_sidecar(memory_root, card)
    if existing is None and not tabled:
        return None
    sidecar = _new_sidecar(card) if existing is None else existing
    numbers = [int(key) for key in sidecar["references"]]
    return _Card(
        card, list(lines), sidecar, existing is None, next_number=max(numbers, default=0) + 1
    )


def _leftover(card: _Card, source: list[str]) -> str | None:
    """Why a re-authoring is refused: another evidence line still cites the re-authored number."""

    for marker in find_markers("\n".join(source)):
        number = int(marker.number) if marker.valid else None
        line = source[marker.line - 1]
        if (
            number in card.reauthored
            and card.reauthored[number] != marker.line - 1
            and _LIST_ITEM.match(line)
            and line.rstrip().endswith(f"[{number}]")
        ):
            return (
                f"line {card.reauthored[number] + 1} re-authors reference [{number}], but line "
                f"{marker.line} still cites it and would be re-pointed: replace that line with "
                "the row, or remove it"
            )
    return None


def _remove_unused(card: _Card) -> None:
    """Drop the references the card's Markdown no longer cites (the named card only)."""

    cited = {marker.number for marker in find_markers(card.text())}
    unused = [number for number in card.sidecar["references"] if number not in cited]
    for number in unused:
        del card.sidecar["references"][number]
    card.removed = len(unused)


def _new_file_sidecar_source_problem(
    card_path: str, sidecar: dict[str, Any], code: _Code
) -> str | None:
    """Refuse creating a new file sidecar whose source path is missing or not a regular file."""

    if is_overview(card_path) or sidecar.get("schema") != FILE_SIDECAR_SCHEMA:
        return None
    own = str(sidecar.get("path", ""))
    _objects, tree, symlinks = code.objects()
    if own in symlinks:
        return (
            f"{card_path} cannot create a new file sidecar for symlink source {own!r}: "
            "a file-level onboarding card must name an existing regular file in the code tree"
        )
    if own not in tree:
        return (
            f"{card_path} cannot create a new file sidecar for missing source {own!r}: "
            "create the regular source file first or remove the orphan card"
        )
    return None


def _author_card(memory_root: Path, path: str, code: _Code, report: _Report, named: bool) -> _Card:
    """The card with its rows authored in memory; raises :class:`_Refused` by name."""

    card = _load(memory_root, path, named=named)
    if card is None:
        return _Card(path, [], {}, created=False)
    if card.created:
        source_problem = _new_file_sidecar_source_problem(card.path, card.sidecar, code)
        if source_problem is not None:
            raise _Refused(source_problem)
    source = [line or "" for line in card.lines]
    for header, body in tables.tables(unfenced_lines(source)):
        columns = _citation_columns(header)
        if columns is None:
            continue
        card.lines[header.index] = _REMOVED
        card.lines[header.index + 1] = _REMOVED
        for row in body:
            _author_row(card, row, columns, code, report.tally)
    leftover = _leftover(card, source)
    if leftover is not None:
        raise _Refused(leftover)
    if named:
        _remove_unused(card)
    try:
        parse_document(card.sidecar)
    except ValueError as error:
        raise _Refused(f"the authored sidecar would not parse: {error}") from error
    return card


def _cards(memory_root: Path, only: str | None) -> list[str]:
    onboarding = memory_root / ONBOARDING_ROOT
    if only is not None:
        named = onboarding / only
        if named.suffix != ".md" or not named.is_file():
            raise ValueError(f"{only!r} names no converted card under {onboarding}")
        return [named.relative_to(memory_root).as_posix()]
    return [
        path.relative_to(memory_root).as_posix()
        for path in sorted(onboarding.rglob("*.md"))
        if path.is_file()
        and not is_excluded_from_knowledge(path.relative_to(memory_root).as_posix())
    ]


def author_card_references(
    memory_root: Path, code_root: Path, *, only: str | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """Author every citation-table row of the converted cards (or of the one ``only`` names).

    Every card is authored in memory first; only then are the cards that passed written.
    """

    if not (memory_root / LAYOUT_MARKER_PATH).is_file():
        raise ValueError(f"{memory_root} is not converted: its cards are not authored this way")
    report = _Report()
    code = _active_code(code_root)
    authored: list[_Card] = []
    for path in _cards(memory_root, only):
        try:
            card = _author_card(memory_root, path, code, report, only is not None)
        except _Refused as refused:
            report.refused.append({"card": path, "reason": str(refused)})
            continue
        if card.changed:
            authored.append(card)
    written_paths: list[str] = []
    for card in authored:
        report.cards.append(card.path)
        report.authored += card.authored
        report.reauthored += len(card.reauthored)
        report.removed += card.removed
        sidecar = card_sidecar_path(card.path)
        if card.created:
            report.created.append(sidecar)
        if not dry_run:
            (memory_root / card.path).write_text(card.text(), encoding="utf-8")
            (memory_root / sidecar).write_text(canonical_text(card.sidecar), encoding="utf-8")
            written_paths.extend((card.path, sidecar))
    return report.document(dry_run, written_paths=tuple(written_paths))


class NoteRevisionRefused(ValueError):
    """Why one note-only revision is refused; nothing of the card is written.

    ``code`` is the machine reason a caller branches on; the message names the object and the fix, so
    the refusal is actionable without reading source.
    """

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _bytes_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _kept(document: dict[str, Any], key: str) -> str:
    """Everything a revision must keep, canonically: the sidecar without that reference's note."""

    stripped = copy.deepcopy(document)
    stripped["references"][key].pop("note", None)
    return canonical_text(stripped)


def _confined_operand(root: Path, relative: PurePosixPath, *, code: str, subject: str) -> Path:
    """``relative`` inside ``root`` or a named refusal; no write authority leaves the admitted tree.

    Scope admission names the tree; it does not name the operand. A relative path with ``..``, an
    absolute path, or a symlink whose target lies outside the admitted tree is refused *before* any
    read is trusted or any byte is written, so a card operand cannot address a sibling memory tree
    that the caller's contract never admitted.
    """

    if relative.is_absolute() or ".." in relative.parts:
        raise NoteRevisionRefused(
            code,
            f"{relative.as_posix()!r} leaves the admitted memory tree {root}: a note revision "
            f"addresses a {subject} inside it by its memory-root-relative path under "
            f"{ONBOARDING_ROOT}/",
        )
    resolved = (root / relative).resolve()
    if not resolved.is_relative_to(root):
        raise NoteRevisionRefused(
            code,
            f"{relative.as_posix()!r} resolves to {resolved.as_posix()}, outside the admitted "
            f"memory tree {root}: a note revision writes only inside the tree its contract names",
        )
    return resolved


@dataclass(frozen=True)
class NoteRevision:
    """One note-only revision: the reference identity, and the claim that replaces its note.

    The identity is ``(sidecar path, references key [n])`` -- locator and blob are not identity, so a
    mechanical re-point preserves it and this revision addresses it. ``base_digest`` is the sidecar's
    SHA-256 as the caller read it: a revision written against other bytes is refused rather than
    applied to a document it never saw, and ``author`` is the repairing leaf the revision is recorded
    under.
    """

    memory_root: Path
    card: str
    number: int
    note: str
    base_digest: str
    author: str


def _card_operand(root: Path, card: str) -> Path:
    """The card ``card`` names inside ``root``, or a named refusal; no read leaves the tree."""

    own = PurePosixPath(card)
    path = _confined_operand(root, own, code="card-escapes-memory", subject="card")
    if (
        own.suffix != ".md"
        or not own.parts
        or own.parts[0] != ONBOARDING_ROOT
        or len(own.parts) < 2
    ):
        raise NoteRevisionRefused(
            "card-absent",
            f"{card!r} names no converted card under {root / ONBOARDING_ROOT}",
        )
    if not path.is_relative_to((root / ONBOARDING_ROOT).resolve()):
        raise NoteRevisionRefused(
            "card-escapes-memory",
            f"{card!r} resolves outside {root / ONBOARDING_ROOT}: a note revision addresses a card "
            "of the admitted memory tree only",
        )
    if not path.is_file():
        raise NoteRevisionRefused(
            "card-absent",
            f"{card!r} names no converted card under {root / ONBOARDING_ROOT}",
        )
    return path


def _sidecar_operand(root: Path, card: str) -> tuple[str, Path]:
    """``(sidecar path, resolved path)`` for ``card``, confined to ``root`` or refused by name."""

    sidecar_path = card_sidecar_path(card)
    path = _confined_operand(
        root,
        PurePosixPath(sidecar_path),
        code="sidecar-escapes-memory",
        subject="sidecar",
    )
    if not path.is_relative_to((root / ONBOARDING_ROOT).resolve()):
        raise NoteRevisionRefused(
            "sidecar-escapes-memory",
            f"the sidecar of {card!r} resolves outside {root / ONBOARDING_ROOT}",
        )
    if not path.is_file():
        raise NoteRevisionRefused(
            "sidecar-absent",
            f"{card!r} has no sidecar {sidecar_path}, so it holds no reference to revise",
        )
    return sidecar_path, path


def _revision_context(
    revision: NoteRevision,
) -> tuple[Path, dict[str, Any], str, str, str]:
    """``(sidecar path, parsed sidecar, key, digest, kept)`` or a named refusal; nothing is written."""

    memory_root = revision.memory_root
    if not (memory_root / LAYOUT_MARKER_PATH).is_file():
        raise NoteRevisionRefused(
            "card-not-converted",
            f"{memory_root} is not converted: its cards are not authored this way",
        )
    if not revision.author.strip():
        raise NoteRevisionRefused(
            "author-absent",
            "a note revision records the leaf that repairs it: name the repairing leaf in author",
        )
    if not revision.note.strip():
        raise NoteRevisionRefused(
            "note-empty",
            "a note revision replaces one claim with another: an empty note is a removal, which is a "
            "different act on the card",
        )
    root = memory_root.resolve()
    _card_operand(root, revision.card)
    sidecar_path, path = _sidecar_operand(root, revision.card)
    digest = _bytes_digest(path)
    if revision.base_digest.strip().lower() != digest:
        raise NoteRevisionRefused(
            "stale-input",
            f"the sidecar {sidecar_path} now holds {digest}, not the base "
            f"{revision.base_digest.strip()} the revision was prepared from: read the sidecar again "
            "and revise against its current bytes",
        )
    try:
        sidecar = parse_json(path.read_text(encoding="utf-8"))
        parse_document(sidecar)
    except (ValueError, TypeError) as error:
        raise NoteRevisionRefused(
            "sidecar-unreadable", f"{sidecar_path} does not parse: {error}"
        ) from error
    key = str(revision.number)
    references = sidecar.get("references") or {}
    if key not in references:
        raise NoteRevisionRefused(
            "reference-missing",
            f"{sidecar_path} holds no reference [{key}]: its references are "
            f"{', '.join(sorted(references, key=int)) or 'none'}",
        )
    return path, sidecar, key, digest, _kept(sidecar, key)


def revise_reference_note(revision: NoteRevision, *, dry_run: bool = False) -> dict[str, Any]:
    """Replace one reference's ``note`` and nothing else (MIK-R198 rule 6a).

    Every target, anchor and other reference of the card keeps its exact value, no reference number is
    minted, and the repairing leaf is recorded in the result. Refused by name, with nothing written:
    unconverted memory, an absent card or sidecar, a key the sidecar does not hold, a base digest that
    is not the sidecar's current bytes (a stale input), an empty note, a sidecar that does not parse,
    and any revision whose written bytes would change something other than that note.
    """

    path, sidecar, key, digest, kept = _revision_context(revision)
    note = revision.note.strip()
    revised = copy.deepcopy(sidecar)
    previous = revised["references"][key].get("note")
    revised["references"][key]["note"] = note
    written = canonical_text(revised)
    # The guarantee is checked on the bytes that will land, not on the dict in memory: what is written
    # must re-read as the same card with one note replaced.
    reread = parse_json(written)
    parse_document(reread)
    if _kept(reread, key) != kept:
        raise NoteRevisionRefused(
            "targets-would-change",
            f"revision of {path.name} reference [{key}] would change more than its note: it was "
            "refused before writing",
        )
    if reread["references"][key].get("note") != note:
        raise NoteRevisionRefused(
            "note-not-written",
            f"revision of {path.name} reference [{key}] would not carry the note given",
        )
    written_bytes, changed, did_write, after = (
        written.encode("utf-8"),
        previous != note,
        False,
        digest,
    )
    if changed:
        after = hashlib.sha256(written_bytes).hexdigest()
        if not dry_run and written_bytes != path.read_bytes():
            path.write_text(written, encoding="utf-8")
            did_write, after = True, _bytes_digest(path)
            if _kept(parse_json(path.read_text(encoding="utf-8")), key) != kept:
                raise NoteRevisionRefused(
                    "targets-changed-on-write",
                    f"revision of {path.name} reference [{key}] changed more than its note on disk; "
                    "restore the sidecar from Git and revise again",
                )
    sidecar_rel = card_sidecar_path(revision.card)
    manifest = WriteManifest(written=(sidecar_rel,) if did_write else ())
    return {
        "schema": "ar-reference-note-revision/v1",
        "card": revision.card,
        "sidecar": sidecar_rel,
        "reference": key,
        "author": revision.author.strip(),
        "dryRun": dry_run,
        "changed": changed,
        "targetCount": len(sidecar["references"][key].get("targets") or []),
        "referenceCount": len(sidecar["references"]),
        "digestBefore": digest,
        "digestAfter": after,
        "writeManifest": manifest.to_dict(),
    }


def _structured_card_path(memory_root: Path, card: str) -> tuple[str, Path]:
    raw, onb = card.strip(), (memory_root / ONBOARDING_ROOT).resolve()
    rel = raw if raw.startswith(f"{ONBOARDING_ROOT}/") else f"{ONBOARDING_ROOT}/{raw}"
    tgt = memory_root / rel
    bad = not raw or "\\" in raw or raw.startswith("/") or not rel.endswith(".md")
    esc = bool({"", ".", ".."} & set(rel.split("/"))) or tgt.is_symlink()
    if bad or esc or not tgt.resolve().is_relative_to(onb) or not tgt.is_file():
        raise CardAuthoringError(f"{card!r} names no valid converted card under {onb}")
    return rel, tgt


def _scan_markers(text: str) -> list[Marker]:
    out: list[Marker] = []
    for para in _paragraphs(text):
        joined, starts, off, cur = "\n".join(ln for _, ln in para), [], 0, 0
        for num, ln in para:
            starts.append((off, num))
            off += len(ln) + 1
        for start, end in _prose_spans(joined):
            for m in _MARKER.finditer(joined, start, end):
                if not _escaped(joined, m.start()):
                    while cur + 1 < len(starts) and starts[cur + 1][0] <= m.start():
                        cur += 1
                    out.append(Marker(m.group(1), starts[cur][1]))
    return out


def _index_card_layout(
    lines: list[str],
) -> tuple[dict[str, tuple[int, bool, bool]], dict[int, list[int]]]:
    heads = [(i, ln.strip()) for i, ln in unfenced_lines(lines) if ln.strip().startswith("#")]
    anchors: dict[str, tuple[int, bool, bool]] = {}
    for pos, (h_idx, h_text) in enumerate(heads):
        if h_text in anchors:
            continue
        end = heads[pos + 1][0] if pos + 1 < len(heads) else len(lines)
        last = next((i for i in range(end - 1, h_idx, -1) if lines[i].strip()), None)
        anchors[h_text] = (
            (last, fence_delimiter(lines[last]) is not None, end == last + 1 and end < len(lines))
            if last is not None
            else (h_idx if end == h_idx + 1 else h_idx + 1, end == h_idx + 1, end < len(lines))
        )
    hits: dict[int, list[int]] = {}
    for m in _scan_markers("\n".join(lines)):
        ln = lines[m.line - 1]
        if m.valid and _LIST_ITEM.match(ln) and ln.rstrip().endswith(f"[{m.number}]"):
            hits.setdefault(int(m.number), []).append(m.line - 1)
    return anchors, hits


class _StructuredAuthor:
    def __init__(
        self,
        lines: list[str],
        sidecar: dict[str, Any],
        ctx: RowContext,
        *,
        protected_refs: Collection[int] = (),
    ) -> None:
        self.lines, self.sidecar, self.ctx = lines, sidecar, ctx
        self.protected_refs = frozenset(protected_refs)
        self.anchors, self.markers = _index_card_layout(lines)
        self.next_num = max((int(k) for k in sidecar["references"]), default=0) + 1
        self.tally, self.seen = TargetTally(), set[int]()
        self.repl: dict[int, str] = {}
        self.new_sec: dict[str, list[str]] = {}
        self.app: dict[int, tuple[tuple[int, bool, bool], list[str]]] = {}

    def _num(self, c: StructuredCitation) -> tuple[str, int, bool]:
        refs, m = self.sidecar["references"], _NAMED.match(c.finding)
        named = int(m["number"]) if m and m["number"] in refs else None
        if (num := c.reference_number if c.reference_number is not None else named) is None:
            while self.next_num in self.protected_refs:
                self.next_num += 1
            out, self.next_num = self.next_num, self.next_num + 1
            return c.finding, out, False
        if num in self.protected_refs:
            raise CardAuthoringError(
                f"cannot re-author note-revised reference [{num}] via add_citations"
            )
        if str(num) not in refs or num in self.seen:
            raise CardAuthoringError(f"invalid or duplicate re-authoring of [{num}]")
        if m and int(m["number"]) != num and m["number"] in refs:
            raise CardAuthoringError(f"finding names [{m['number']}] != [{num}]")
        self.seen.add(num)
        return (m["finding"].strip() if m and int(m["number"]) == num else c.finding), num, True

    def add(self, c: StructuredCitation) -> None:
        if _is_placeholder(c.anchor, c.source):
            if c.reference_number is not None:
                raise CardAuthoringError("placeholder citation cannot re-author a reference")
            rendered, num, reauth = c.finding, 0, False
        else:
            finding, num, reauth = self._num(c)
            row = CitationRow(
                finding, c.anchor, c.source, cells.parse_row(0, c.anchor, c.source), c.section
            )
            self.sidecar["references"][str(num)] = row_reference(row, self.ctx, self.tally)
            rendered = f"- {escape_markers(finding)} [{num}]" if finding else f"- [{num}]"
        if reauth:
            if len(hits := self.markers.get(num, [])) != 1:
                raise CardAuthoringError(f"re-authoring [{num}] needs 1 line, got {len(hits)}")
            self.repl[hits[0]] = rendered
        elif (hd := c.section or EVIDENCE_HEADING) in self.anchors:
            self.app.setdefault((anc := self.anchors[hd])[0], (anc, []))[1].append(rendered)
        else:
            self.new_sec.setdefault(hd, []).append(rendered)

    def render(self) -> str:
        out: list[str] = []
        for idx, line in enumerate(self.lines):
            out.append(self.repl.get(idx, line))
            if idx in self.app:
                (_, lead, trail), added = self.app[idx]
                out.extend([*(("",) if lead else ()), *added, *(("",) if trail else ())])
        for hd, added in self.new_sec.items():
            out.extend([*(("",) if out and out[-1].strip() else ()), hd, "", *added])
        return "\n".join(out) + "\n"


def _write_card_pair_atomically(
    root: Path, card_rel: str, text: str, sidecar: dict[str, Any]
) -> WriteManifest:
    sc_rel = card_sidecar_path(card_rel)
    c_file, s_file = root / card_rel, root / sc_rel
    s_text, old_c = canonical_text(sidecar), c_file.read_bytes()
    old_s = s_file.read_bytes() if s_file.exists() else None
    w_c, w_s = text.encode("utf-8") != old_c, old_s is None or s_text.encode("utf-8") != old_s
    if not (w_c or w_s):
        return WriteManifest()
    written: list[str] = []
    try:
        for flag, path, rel, body in ((w_c, c_file, card_rel, text), (w_s, s_file, sc_rel, s_text)):
            if flag:
                atomic_write_text(path, body)
                written.append(rel)
    except BaseException:
        try:
            if old_s is None:
                s_file.unlink(missing_ok=True)
            elif not s_file.exists() or s_file.read_bytes() != old_s:
                atomic_write_bytes(s_file, old_s)
        finally:
            if not c_file.exists() or c_file.read_bytes() != old_c:
                atomic_write_bytes(c_file, old_c)
        raise
    return WriteManifest(written=tuple(written))


def author_structured_references(
    memory_root: Path,
    code_root: Path,
    card: str,
    citations: Sequence[StructuredCitation],
    *,
    dry_run: bool = False,
) -> WriteManifest:
    if not (memory_root / LAYOUT_MARKER_PATH).is_file():
        raise CardAuthoringError(f"{memory_root} is not converted")
    card_rel, card_file = _structured_card_path(memory_root, card)
    try:
        existing = _existing_sidecar(memory_root, card_rel)
    except _Refused as err:
        raise CardAuthoringError(str(err)) from err
    if not citations and existing is None:
        return WriteManifest()
    sidecar: dict[str, Any] = _new_sidecar(card_rel) if existing is None else existing
    code = _active_code(code_root)
    if existing is None:
        source_problem = _new_file_sidecar_source_problem(card_rel, sidecar, code)
        if source_problem is not None:
            raise CardAuthoringError(source_problem)
    lines = card_file.read_text(encoding="utf-8").removesuffix("\n").split("\n")
    ctx = _context(_Card(card_rel, list(lines), sidecar, existing is None), code)
    protected = _protected_note_refs_in_call.get()
    builder = _StructuredAuthor(lines, sidecar, ctx, protected_refs=protected)
    for c in citations:
        builder.add(c)
    final_text = builder.render()
    cited = {m.number for m in _scan_markers(final_text)}
    protected_keys = {str(n) for n in protected}
    sidecar["references"] = {
        k: v for k, v in sidecar["references"].items() if k in cited or k in protected_keys
    }
    try:
        parse_document(sidecar)
    except ValueError as err:
        raise CardAuthoringError(f"authored sidecar invalid: {err}") from err
    return (
        WriteManifest()
        if dry_run
        else _write_card_pair_atomically(memory_root, card_rel, final_text, sidecar)
    )
