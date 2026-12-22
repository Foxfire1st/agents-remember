"""Build one index file from one memory tree's files (MIK-R23 rules 1, 3 and Failure).

The builder reads a :class:`.tree.MemoryTreeSnapshot` and nothing else of the memory: no database,
no working directory, no second tree. It parses every knowledge file through the MIK-R21/R07
models, then writes one row per recorded relationship into the ``ix_*`` tables and the reusable
logical tables (:mod:`.projection`). The loaded serving build's source digest and the build time
are recorded as metadata; neither decides which file is reused.

**A file that fails its schema is reported, never guessed at.** Its path and the reason are written
to ``ix_problem`` and the index is marked ``partial``; the rest of the tree is indexed. The same
holds for a file at a location its format does not allow (a record whose file name names another
ID, a sidecar whose ``path`` does not match where it sits, a history file not named after its
owner) and for a second file claiming an ID already indexed: the index cannot answer for either
without choosing, so it names the file and says it is incomplete. Integrity beyond that -- whether
IDs resolve, markers match references, routes cover members -- is the validator's (MIK-R22); this
module derives nothing it cannot read off recorded fields.

**State and writer.** A record's state is derived once per build from the
history files of the same tree (:mod:`.record_standing`) and stored on its ``ix_record`` row with
the writer of its current revision, so a read of either is one lookup and no search through files.
Every revision a file names is stored too, with its writer and whether it is reviewed
(``ix_revision``), so the writer table is read without the history files.

**Parsed documents kept by their bytes (D569).** A document's model is a function of its exact
bytes, and the models are frozen. Inside :func:`kept_document_parses` -- the reviewer worklist
child, which parses both memory trees of every comparison -- each parsed document is kept per
process by the SHA-256 of its bytes (:data:`DOCUMENT_PARSES`), so a comparison after a one-blob
change parses only the documents whose bytes changed. A file that fails is never kept: its problem
is found again each time. Every placement check on the parsed document still runs per file.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

import apsw

from agents_remember.memory.knowledge.connection import create_or_validate_schema
from agents_remember.memory.knowledge.read_anchor_memo import BoundedMemo
from agents_remember.memory.knowledge_index import projection
from agents_remember.memory.knowledge_index.formal import write_formal_rows
from agents_remember.memory.knowledge_index.fts import populate_fts
from agents_remember.memory.knowledge_index.parse_cache import ParseCache
from agents_remember.memory.knowledge_index.record_standing import RecordStanding, StandingDeriver
from agents_remember.memory.knowledge_index.schema import (
    INDEX_DDL,
    INDEX_FORMAT,
    RECORD_MODEL_REVISION,
)
from agents_remember.memory.knowledge_index.tree import MemoryTreeSnapshot
from agents_remember.memory.knowledge_index.writer_table import NamedRevision, named_revisions
from agents_remember.memory.reviewed_content import reviewed_content
from agents_remember.models.knowledge_files.converted_reviews import (
    CONVERTED_REVIEWS_PATH,
    ConvertedReviews,
)
from agents_remember.models.knowledge_files.documents import (
    KNOWLEDGE_ROOT,
    LAYOUT_MARKER_PATH,
    ONBOARDING_ROOT,
    RECORD_DIRECTORIES,
    file_sidecar_path,
    history_document,
    parse_document_text,
    route_sidecar_path,
    split_record_filename,
)
from agents_remember.models.knowledge_files.formal import FORMAL_SOURCES_PREFIX
from agents_remember.models.knowledge_files.history import (
    HistoryFile,
    InvariantRow,
    merged_leaf_history,
)
from agents_remember.models.knowledge_files.ids import RecordKind
from agents_remember.models.knowledge_files.record_state import RevisionStates
from agents_remember.models.knowledge_files.records import (
    LEGACY_STATE_WORDS,
    RECORD_MODELS,
    FamilyRecord,
    KnowledgeRecord,
)
from agents_remember.models.knowledge_files.shapes import (
    ROUTE_TARGET_PREFIX,
    Anchor,
    AnchorTarget,
    FileModel,
    IdTarget,
    Link,
    Reference,
    RequirementReference,
    RequirementTarget,
)
from agents_remember.models.knowledge_files.sidecars import (
    FileSidecar,
    LayoutMarker,
    ProofEntry,
    RealizationEntry,
    RouteSidecar,
)
from agents_remember.serving.build_info import process_serving_build

_DIRECTORY_KINDS: dict[str, RecordKind] = {
    directory: kind for kind, directory in RECORD_DIRECTORIES.items()
}
_HISTORY_DIRECTORY = "history"


@dataclass(frozen=True)
class IndexedRecord:
    path: str
    record: KnowledgeRecord


@dataclass(frozen=True)
class IndexedEntry:
    """One realization or proof entry, with the source path and sidecar it was recorded in."""

    path: str
    sidecar: str
    entry: RealizationEntry | ProofEntry


@dataclass
class ParsedTree:
    """The models one tree's files parse to, and every file that did not."""

    records: dict[str, IndexedRecord] = field(default_factory=dict)
    entries: dict[str, IndexedEntry] = field(default_factory=dict)
    file_sidecars: dict[str, FileSidecar] = field(default_factory=dict)
    route_sidecars: dict[str, RouteSidecar] = field(default_factory=dict)
    histories: dict[str, HistoryFile] = field(default_factory=dict)
    """Each owner's history: all of its files read as one (a reopened leaf's attempts, L37)."""
    history_files: dict[str, HistoryFile] = field(default_factory=dict)
    """Each history file, by path."""
    converted_reviews: ConvertedReviews | None = None
    """The review facts of owners closed before reviews were recorded in the memory, if any."""
    layout: LayoutMarker | None = None
    problems: list[tuple[str, str]] = field(default_factory=list)

    @property
    def state(self) -> str:
        return "partial" if self.problems else "complete"


@dataclass(frozen=True)
class BuildReport:
    """What one build indexed: the tree key, the state and every problem, by path.

    The parse counts are the build's proof that it was cheap: a document served from the parse
    store is a hit, a document parsed here is a miss, and ``parse_cache_bytes`` is what the store
    retained when the build finished.
    """

    key: str
    state: str
    converted: bool
    problems: tuple[tuple[str, str], ...]
    record_count: int
    entry_count: int
    history_row_count: int
    parse_hits: int = 0
    parse_misses: int = 0
    parse_cache_bytes: int = 0


DOCUMENT_PARSES: BoundedMemo[bytes, FileModel] = BoundedMemo.by_retained_bytes(
    256 * 1024 * 1024, max_entries=65_536
)
"""A document's bytes' SHA-256 -> its parsed, frozen model (used in :func:`kept_document_parses`)."""

_KEEPING: ContextVar[bool] = ContextVar("kept_document_parses", default=False)


@contextmanager
def kept_document_parses() -> Iterator[None]:
    """Within the block, :func:`parse_tree` keeps and reuses parsed documents by their bytes."""

    token = _KEEPING.set(True)
    try:
        yield
    finally:
        _KEEPING.reset(token)


def _reader(
    path: str, blob: str | None, data: bytes, parse_cache: ParseCache | None
) -> Callable[[str], FileModel]:
    """How one file's text becomes its model: the parse store, the in-process memo, or a parse."""

    if not _KEEPING.get() and parse_cache is None:
        return parse_document_text
    memo_key = hashlib.sha256(data).digest()
    digest = memo_key.hex()

    def read(text: str) -> FileModel:
        if _KEEPING.get():
            remembered = DOCUMENT_PARSES.get(memo_key)
            if remembered is not None:
                return remembered[0]
        document = None
        if parse_cache is not None and blob is not None:
            document = parse_cache.get(blob, path, digest)
        if document is None:
            document = parse_document_text(text)
            if parse_cache is not None and blob is not None:
                parse_cache.put(blob, path, digest, document)
        if _KEEPING.get():
            DOCUMENT_PARSES.put(memo_key, document)
        return document

    return read


def parse_tree(snapshot: MemoryTreeSnapshot, parse_cache: ParseCache | None = None) -> ParsedTree:
    """Parse every indexed JSON file of ``snapshot``; a file that fails is a problem, not an error.

    Markdown prose companions ride along as bytes for worklist comparison (MIK-R53) and are
    never parsed here. With a parse store, every document is looked up by its blob and path before
    it is parsed, and a document this build parsed is kept for the next one.
    """

    parsed = ParsedTree()
    for path in sorted(snapshot.files):
        if path.endswith(".md") or path.startswith(FORMAL_SOURCES_PREFIX):
            continue
        data = snapshot.files[path]
        blob = snapshot.blob_id(path) if parse_cache is not None else None
        try:
            _parse_file(parsed, path, data.decode("utf-8"), _reader(path, blob, data, parse_cache))
        except (UnicodeDecodeError, ValueError) as error:
            parsed.problems.append((path, _first_line(error)))
    return parsed


def build_index(
    snapshot: MemoryTreeSnapshot,
    destination: Path,
    *,
    parse_cache: ParseCache | None = None,
) -> BuildReport:
    """Write the index of ``snapshot`` to ``destination`` (a new file) and report what it holds.

    ``parse_cache`` is the persistent parse store this build reads and fills; the index's own
    content never depends on it, so a store that refuses every entry costs time and nothing else.
    """

    parsed = parse_tree(snapshot, parse_cache)
    states = _revision_states(parsed, snapshot.repository)
    standings = record_standings(parsed, states)
    connection = apsw.Connection(str(destination))
    try:
        connection.execute("PRAGMA journal_mode=OFF")
        connection.execute("PRAGMA synchronous=OFF")
        connection.execute("PRAGMA foreign_keys=ON")
        create_or_validate_schema(connection)
        connection.execute("BEGIN")
        for statement in INDEX_DDL:
            connection.execute(statement)
        _write_rows(connection, parsed, standings)
        write_formal_rows(connection, parsed)
        _write_revisions(connection, parsed, states)
        populate_fts(connection, parsed)
        projection.project(connection, parsed, standings)
        _write_meta(connection, snapshot, parsed)
        connection.execute("COMMIT")
    finally:
        connection.close()
    if parse_cache is not None:
        parse_cache.flush()
    return BuildReport(
        key=snapshot.key,
        state=parsed.state,
        converted=parsed.layout is not None,
        problems=tuple(parsed.problems),
        record_count=len(parsed.records),
        entry_count=len(parsed.entries),
        history_row_count=sum(len(history.rows) for history in parsed.history_files.values()),
        parse_hits=0 if parse_cache is None else parse_cache.hits,
        parse_misses=0 if parse_cache is None else parse_cache.misses,
        parse_cache_bytes=0 if parse_cache is None else parse_cache.retained_bytes,
    )


def _revision_states(parsed: ParsedTree, repository: Path | None = None) -> RevisionStates:
    """The tree's history states, with its review proofs read in one batch when it names a repo."""

    states = RevisionStates.of(parsed.history_files.values(), parsed.converted_reviews)
    if repository is not None:
        states.review_content_matches = reviewed_content(
            repository,
            states.review_content_requests(indexed.record for indexed in parsed.records.values()),
        )
    return states


def record_standings(
    parsed: ParsedTree, states: RevisionStates | None = None
) -> dict[str, RecordStanding]:
    """Every record's derived state and writer, from the tree's own history files, read once."""

    deriver = StandingDeriver(states if states is not None else _revision_states(parsed))
    return {
        record_id: deriver.standing_of(indexed.record)
        for record_id, indexed in parsed.records.items()
    }


# --------------------------------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------------------------------


def _parse_file(
    parsed: ParsedTree, path: str, text: str, read: Callable[[str], FileModel] = parse_document_text
) -> None:
    if path == LAYOUT_MARKER_PATH:
        document = read(text)
        if not isinstance(document, LayoutMarker):
            raise ValueError(f"{LAYOUT_MARKER_PATH} is not the layout marker")
        parsed.layout = document
        return
    parts = path.split("/")
    if parts[0] == KNOWLEDGE_ROOT:
        _parse_knowledge_file(parsed, path, parts, text, read)
    elif parts[0] == ONBOARDING_ROOT:
        _parse_onboarding_file(parsed, path, text, read)


def _parse_knowledge_file(
    parsed: ParsedTree,
    path: str,
    parts: list[str],
    text: str,
    read: Callable[[str], FileModel] = parse_document_text,
) -> None:
    if len(parts) != 3:
        raise ValueError("not a knowledge file location: knowledge/<kind-dir>/<file>.json")
    directory, filename = parts[1], parts[2]
    if path == CONVERTED_REVIEWS_PATH:
        converted = read(text)
        if not isinstance(converted, ConvertedReviews):
            raise ValueError(f"{path} is not an ar-converted-reviews/v1 document")
        parsed.converted_reviews = converted
        return
    if directory == _HISTORY_DIRECTORY:
        history = history_document(path, read(text))
        parsed.history_files[path] = history
        owned = [one for one in parsed.history_files.values() if one.owner_id == history.owner_id]
        merged = merged_leaf_history(owned)
        if merged is not None:
            parsed.histories[history.owner_id] = merged
        return
    kind = _DIRECTORY_KINDS.get(directory)
    if kind is None:
        raise ValueError(f"knowledge/{directory}/ is not a record directory")
    record_id, _slug, _extension = split_record_filename(filename)
    record = read(text)
    if not isinstance(record, RECORD_MODELS[kind]):
        raise ValueError(f"a file under knowledge/{directory}/ holds an ar-{kind} record")
    if record.id != record_id:
        raise ValueError(f"the file name names {record_id} but the record is {record.id}")
    earlier = parsed.records.get(record.id)
    if earlier is not None:
        raise ValueError(f"{record.id} is already recorded in {earlier.path}")
    parsed.records[record.id] = IndexedRecord(path=path, record=record)


def _parse_onboarding_file(
    parsed: ParsedTree, path: str, text: str, read: Callable[[str], FileModel] = parse_document_text
) -> None:
    document = read(text)
    if isinstance(document, FileSidecar):
        if file_sidecar_path(document.path) != path:
            raise ValueError(
                f"the sidecar of {document.path} lives at {file_sidecar_path(document.path)}"
            )
        entries = [*document.realizes, *(document.proves or ())]
        for entry in entries:
            earlier = parsed.entries.get(entry.id)
            if earlier is not None:
                raise ValueError(f"entry {entry.id} is already recorded in {earlier.sidecar}")
        for entry in entries:
            parsed.entries[entry.id] = IndexedEntry(path=document.path, sidecar=path, entry=entry)
        parsed.file_sidecars[path] = document
    elif isinstance(document, RouteSidecar):
        if route_sidecar_path(document.path) != path:
            raise ValueError(
                f"the route sidecar of {document.path} lives at {route_sidecar_path(document.path)}"
            )
        parsed.route_sidecars[path] = document
    else:
        raise ValueError("an onboarding JSON file is a file or route sidecar")


def _first_line(error: BaseException) -> str:
    text = str(error).strip()
    return text if len(text) <= 2000 else f"{text[:2000]}…"


# --------------------------------------------------------------------------------------------------
# Rows
# --------------------------------------------------------------------------------------------------


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _write_rows(
    connection: apsw.Connection, parsed: ParsedTree, standings: dict[str, RecordStanding]
) -> None:
    connection.executemany("INSERT INTO ix_problem (path, detail) VALUES (?, ?)", parsed.problems)
    for record_id, indexed in parsed.records.items():
        _write_record(connection, indexed, standings[record_id])
    for indexed in parsed.entries.values():
        document = indexed.entry.to_document()
        document["anchor"] = {**document["anchor"], "path": indexed.path}
        connection.execute(
            "INSERT INTO ix_entry (id, kind, invariant, path, sidecar, document) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                indexed.entry.id,
                "realization" if isinstance(indexed.entry, RealizationEntry) else "proof",
                indexed.entry.invariant,
                indexed.path,
                indexed.sidecar,
                _json(document),
            ),
        )
    for path, sidecar in parsed.file_sidecars.items():
        _write_references(
            connection, _Owner(sidecar.path, "file", path), sidecar.references, own=sidecar.path
        )
    for path, sidecar in parsed.route_sidecars.items():
        _write_references(
            connection, _Owner(sidecar.path, "route", path), sidecar.references, own=None
        )
    for path, history in parsed.history_files.items():
        _write_history(connection, path, history)


def _write_record(
    connection: apsw.Connection, indexed: IndexedRecord, standing: RecordStanding
) -> None:
    record = indexed.record
    writer = standing.writer
    connection.execute(
        "INSERT INTO ix_record (id, kind, path, revision, status, state, writer_role, "
        "writer_harness, writer_model, document) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            record.id,
            record.record_kind,
            indexed.path,
            getattr(record, "revision", None),
            _stored_status(record),
            standing.state,
            writer.role,
            writer.harness,
            writer.model,
            _json(record.to_document()),
        ),
    )
    if isinstance(record, FamilyRecord):
        connection.executemany(
            "INSERT INTO ix_member (family, invariant) VALUES (?, ?)",
            [(record.id, member) for member in record.members],
        )
        connection.executemany(
            "INSERT INTO ix_route (family, route) VALUES (?, ?)",
            [(record.id, route) for route in record.routes],
        )
    owner = _Owner(record.id, record.record_kind, indexed.path)
    for member in getattr(record, "members", ()):
        _link(connection, owner, "member", ("record", member, {"id": member}))
    for superseded in getattr(record, "supersedes", ()):
        _link(connection, owner, "supersedes", ("record", superseded, {"id": superseded}))
    for link in getattr(record, "links", ()):
        _write_link(connection, owner, link)


def _stored_status(record: KnowledgeRecord) -> str:
    """The record's lifecycle word; an old stored state word is none and reads as empty."""

    word = getattr(record, "status", None) or ""
    return "" if word in LEGACY_STATE_WORDS else str(word)


def _write_link(connection: apsw.Connection, owner: _Owner, link: Link) -> None:
    target = link.target
    detail: dict[str, Any]
    endpoint: tuple[str, str, dict[str, Any]]
    if isinstance(target, Anchor):
        detail = target.to_document()
        endpoint = ("anchor", target.path or "", detail)
    elif isinstance(target, RequirementReference):
        detail = target.to_document()
        endpoint = ("requirement", _requirement_key(target), detail)
    elif target.startswith(ROUTE_TARGET_PREFIX):
        detail = {"route": target}
        endpoint = ("route", target[len(ROUTE_TARGET_PREFIX) :], detail)
    else:
        detail = {"id": target}
        endpoint = ("record", target, detail)
    if link.alternative is not None:
        endpoint[2]["alternative"] = link.alternative
    _link(connection, owner, link.relation, endpoint)


def _write_references(
    connection: apsw.Connection,
    owner: _Owner,
    references: dict[str, Reference],
    *,
    own: str | None,
) -> None:
    for number, reference in references.items():
        for target in reference.targets:
            endpoint = _reference_endpoint(target, own)
            if endpoint is not None:
                endpoint[2]["reference"] = number
                _link(connection, owner, "cites", endpoint)


def _reference_endpoint(target: object, own: str | None) -> tuple[str, str, dict[str, Any]] | None:
    if isinstance(target, IdTarget):
        return ("record", target.id, {"id": target.id, "kind": target.kind})
    if isinstance(target, AnchorTarget):
        anchor = target.anchor.to_document()
        path = target.anchor.path or own or ""
        return ("anchor", path, {"kind": target.kind, "anchor": {**anchor, "path": path}})
    if isinstance(target, RequirementTarget):
        return (
            "requirement",
            _requirement_key(target.requirement),
            target.requirement.to_document(),
        )
    return None


def _requirement_key(reference: RequirementReference) -> str:
    return f"{reference.task.repository}/{reference.task.path}#{reference.id}@{reference.version}"


class _Owner(NamedTuple):
    """The owner side of a recorded relationship: who records it, its kind, and in which file."""

    source: str
    kind: str
    path: str


def _link(
    connection: apsw.Connection,
    owner: _Owner,
    relation: str,
    endpoint: tuple[str, str, dict[str, Any]],
) -> None:
    target_kind, target, detail = endpoint
    connection.execute(
        "INSERT INTO ix_link (source, source_kind, relation, target_kind, target, detail, origin_path) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (owner.source, owner.kind, relation, target_kind, target, _json(detail), owner.path),
    )


def _write_history(connection: apsw.Connection, path: str, history: HistoryFile) -> None:
    for row in history.rows:
        connection.execute(
            "INSERT INTO ix_history_row (id, owner, owner_kind, closed, path, subject, "
            "disposition, document) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row.id,
                history.owner_id,
                history.owner_kind,
                int(history.closed),
                path,
                row.subject,
                row.disposition,
                _json(row.to_document()),
            ),
        )
        if isinstance(row, InvariantRow):
            for because in row.because or ():
                endpoint = (
                    ("record", because, {"id": because})
                    if isinstance(because, str)
                    else ("requirement", _requirement_key(because), because.to_document())
                )
                _link(connection, _Owner(row.id, "history_row", path), "because", endpoint)


def _write_revisions(
    connection: apsw.Connection, parsed: ParsedTree, states: RevisionStates
) -> None:
    """One ``ix_revision`` row per revision a file of the tree names (the writer table's input)."""

    records = (indexed.record for indexed in parsed.records.values())
    connection.executemany(
        "INSERT INTO ix_revision (record, revision, writer_role, writer_harness, writer_model, "
        "seat, reviewed, consolidation) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [_revision_row(one) for one in named_revisions(records, states)],
    )


def _revision_row(one: NamedRevision) -> tuple[str | int | None, ...]:
    role, harness, model = one.writer if one.writer is not None else (None, None, None)
    return (
        one.record,
        one.revision,
        role,
        harness,
        model,
        one.seat,
        int(one.reviewed),
        one.consolidation,
    )


def _write_meta(
    connection: apsw.Connection,
    snapshot: MemoryTreeSnapshot,
    parsed: ParsedTree,
) -> None:
    """The facts an open checks (format, record model, key) and the build's own provenance.

    ``servingDigest`` is metadata: two served builds of one tree share the file, and the row says
    which build wrote it. A process with no loaded identity writes no row rather than a guess.
    """

    serving_digest = process_serving_build().source_digest
    rows: list[tuple[str, str]] = [
        ("format", INDEX_FORMAT),
        ("modelRevision", str(RECORD_MODEL_REVISION)),
        ("key", snapshot.key),
        ("source", snapshot.source),
        ("location", snapshot.location),
        ("state", parsed.state),
        ("converted", "true" if parsed.layout is not None else "false"),
        ("builtAt", datetime.now(UTC).isoformat()),
    ]
    if serving_digest is not None:
        rows.append(("servingDigest", serving_digest))
    connection.executemany("INSERT INTO ix_meta (name, value) VALUES (?, ?)", rows)
