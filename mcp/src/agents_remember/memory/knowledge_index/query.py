"""The answers one index gives for one tree (MIK-R23 rule 3).

A :class:`KnowledgeIndex` is one opened index file. Every lookup is a ``SELECT`` on a read-only
connection, and every answer carries the index's :class:`IndexState`: the tree key it was built
for, ``complete`` or ``partial``, and the files that failed. An answer from a partial index says so
in its own value, so a caller cannot present it as complete without discarding that field.

The lookups:

* :meth:`KnowledgeIndex.entries_at_path` -- path -> realization and proof entries;
* :meth:`KnowledgeIndex.invariant` -- invariant -> realizations (with paths), proofs, families,
  the records linking to it (decisions, incidents, facets) and the history rows about it;
* :meth:`KnowledgeIndex.family` -- family -> members and routes;
* :meth:`KnowledgeIndex.families_governing` -- route or directory -> families whose routes are that
  directory or one of its ancestors;
* :meth:`KnowledgeIndex.incoming_links` -- any record -> its incoming links;
* :meth:`KnowledgeIndex.history_rows_of` -- leaf, wave or crossing -> its history rows;
* :meth:`KnowledgeIndex.history_rows_about` -- subject -> the rows about it, across all owners;
* :meth:`KnowledgeIndex.proofs_of` -- invariants -> their proof entries (MIK-R28 rule 4);
* :meth:`KnowledgeIndex.invariants_without_proof` -- the live invariants no proof names (MIK-R28
  rule 5);
* :meth:`KnowledgeIndex.record_ids` -- every record ID of one kind (MIK-R25's per-side currentness);
* :meth:`KnowledgeIndex.standing` -- record -> its derived state and the writer of its current
  revision, stored by the build, so no history file is read;
* :meth:`KnowledgeIndex.writer_revisions` -- every revision a file names, with its writer, and each
  record's current revision: the writer table's input, so no history file is read;
* :meth:`KnowledgeIndex.entries_under`, :meth:`KnowledgeIndex.entries_in_directory`,
  :meth:`KnowledgeIndex.live_entry_paths_under`, :meth:`KnowledgeIndex.links_to_path` and
  :meth:`KnowledgeIndex.records_of_kind` -- the reader's directory, path and record lookups
  (MIK-R29).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast

import apsw

from agents_remember.memory.knowledge.connection import open_read_only_database
from agents_remember.memory.knowledge_index.consolidation_outcomes import OUTCOME_COLUMNS, Outcome
from agents_remember.memory.knowledge_index.fts import search_fts
from agents_remember.memory.knowledge_index.projection import INDEX_REPOSITORY_ID, RETIRED_STATUS
from agents_remember.memory.knowledge_index.record_standing import (
    UNKNOWN_WRITER,
    RecordStanding,
    RecordWriter,
)
from agents_remember.memory.knowledge_index.schema import INDEX_FORMAT, RECORD_MODEL_REVISION
from agents_remember.memory.knowledge_index.writer_table import LiveRevision, NamedRevision
from agents_remember.models.knowledge_files.sidecars import ROOT_ROUTE_PATH

IndexCompleteness = Literal["complete", "partial"]


class IndexMismatchError(ValueError):
    """An index file is not the index of the tree key it was opened for, or not this format."""


@dataclass(frozen=True)
class IndexState:
    """What an answer was built from: the tree key, completeness, and the files that failed."""

    key: str
    state: IndexCompleteness
    converted: bool
    problems: tuple[tuple[str, str], ...]

    @property
    def complete(self) -> bool:
        return self.state == "complete"


@dataclass(frozen=True)
class Answer[T]:
    """One lookup's value together with the state of the index that produced it."""

    value: T
    index: IndexState


@dataclass(frozen=True)
class Entry:
    """A realization or proof entry: its sidecar document, with the anchor's path filled in."""

    id: str
    kind: Literal["realization", "proof"]
    invariant: str
    path: str
    sidecar: str
    document: dict[str, Any]


@dataclass(frozen=True)
class EntriesAtPath:
    realizations: tuple[Entry, ...]
    proofs: tuple[Entry, ...]


@dataclass(frozen=True)
class CurrentnessInputs:
    """Only the entries and family members needed to check currentness."""

    entries: dict[str, EntriesAtPath]
    families: dict[str, tuple[str, ...]]


@dataclass(frozen=True)
class Link:
    """One recorded relationship pointing at the looked-up subject, from its owner's side."""

    source: str
    source_kind: str
    relation: str
    target_kind: str
    target: str
    detail: dict[str, Any]
    origin_path: str


@dataclass(frozen=True)
class HistoryRow:
    id: str
    owner: str
    owner_kind: str
    closed: bool
    path: str
    subject: str
    disposition: str
    document: dict[str, Any]


@dataclass(frozen=True)
class Record:
    id: str
    kind: str
    path: str
    revision: int | None
    status: str
    document: dict[str, Any]


@dataclass(frozen=True)
class InvariantKnowledge:
    """Everything the tree records about one invariant, from every owner's side."""

    record: Record | None
    realizations: tuple[Entry, ...]
    proofs: tuple[Entry, ...]
    families: tuple[str, ...]
    linked_from: tuple[Link, ...]
    history: tuple[HistoryRow, ...]


@dataclass(frozen=True)
class FamilyKnowledge:
    record: Record | None
    members: tuple[str, ...]
    routes: tuple[str, ...]


class KnowledgeIndex:
    """One opened index file, bound to the tree key it was built for."""

    def __init__(self, path: Path, *, expected_key: str | None = None) -> None:
        self.path = path
        self._connection = open_read_only_database(path)
        try:
            meta = dict(self._rows("SELECT name, value FROM ix_meta"))
        except apsw.Error as error:
            self._connection.close()
            raise IndexMismatchError(f"{path} is not a knowledge index: {error}") from error
        if meta.get("format") != INDEX_FORMAT:
            self._connection.close()
            raise IndexMismatchError(f"{path} is not an {INDEX_FORMAT} file")
        if meta.get("modelRevision") != str(RECORD_MODEL_REVISION):
            self._connection.close()
            raise IndexMismatchError(
                f"{path} holds record model {meta.get('modelRevision')!r}, "
                f"not this build's model {RECORD_MODEL_REVISION}"
            )
        if expected_key is not None and meta.get("key") != expected_key:
            self._connection.close()
            raise IndexMismatchError(
                f"{path} was built for tree {meta.get('key')}, not for {expected_key}"
            )
        problems = tuple(
            (str(path_), str(detail))
            for path_, detail in self._rows("SELECT path, detail FROM ix_problem ORDER BY path")
        )
        self.state = IndexState(
            key=str(meta["key"]),
            state="partial" if meta.get("state") == "partial" else "complete",
            converted=meta.get("converted") == "true",
            problems=problems,
        )

    # -- lifecycle -------------------------------------------------------------------------------

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> KnowledgeIndex:
        return self

    def __exit__(self, *exception: object) -> None:
        self.close()

    @property
    def database_path(self) -> Path:
        """The file the reused read code opens: the index is a dataset of the store's schema."""

        return self.path

    @property
    def repository_id(self) -> str:
        return INDEX_REPOSITORY_ID

    # -- lookups ---------------------------------------------------------------------------------

    def entries_at_path(self, path: str) -> Answer[EntriesAtPath]:
        entries = self._entries("path = ?", (path,))
        return self._answer(
            EntriesAtPath(
                realizations=tuple(e for e in entries if e.kind == "realization"),
                proofs=tuple(e for e in entries if e.kind == "proof"),
            )
        )

    def entry(self, entry_id: str) -> Answer[Entry | None]:
        """One exact entry and its recorded owner, without reading unrelated entries."""

        return self._answer(next(iter(self._entries("id = ?", (entry_id,))), None))

    def invariant(self, invariant_id: str) -> Answer[InvariantKnowledge]:
        entries = self._entries("invariant = ?", (invariant_id,))
        families = tuple(
            str(row[0])
            for row in self._rows(
                "SELECT family FROM ix_member WHERE invariant = ? ORDER BY family",
                (invariant_id,),
            )
        )
        linked = tuple(link for link in self._incoming(invariant_id) if link.relation != "member")
        return self._answer(
            InvariantKnowledge(
                record=self._record(invariant_id),
                realizations=tuple(e for e in entries if e.kind == "realization"),
                proofs=tuple(e for e in entries if e.kind == "proof"),
                families=families,
                linked_from=linked,
                history=self._history("subject = ?", (invariant_id,)),
            )
        )

    def family(self, family_id: str) -> Answer[FamilyKnowledge]:
        members = tuple(
            str(row[0])
            for row in self._rows(
                "SELECT invariant FROM ix_member WHERE family = ? ORDER BY invariant",
                (family_id,),
            )
        )
        routes = tuple(
            str(row[0])
            for row in self._rows(
                "SELECT route FROM ix_route WHERE family = ? ORDER BY route",
                (family_id,),
            )
        )
        return self._answer(
            FamilyKnowledge(record=self._record(family_id), members=members, routes=routes)
        )

    def currentness_inputs(
        self, invariants: Iterable[str], families: Iterable[str] = ()
    ) -> Answer[CurrentnessInputs]:
        """Read selected records' entries and every selected family's members in two queries.

        JSON arrays bind each selection as one value, independent of SQLite's parameter limit.
        Record kinds are checked without reading statements, routes, links or history. Retirement
        does not remove an invariant's entries from its currentness check.
        """

        members: dict[str, list[str]] = {}
        for family, member in self._rows(
            "SELECT r.id, m.invariant FROM ix_record r "
            "LEFT JOIN ix_member m ON m.family = r.id "
            "WHERE r.kind = 'family' AND r.id IN (SELECT value FROM json_each(?)) "
            "ORDER BY r.id, m.invariant",
            (json.dumps(sorted(set(families))),),
        ):
            family_members = members.setdefault(str(family), [])
            if member is not None:
                family_members.append(str(member))
        wanted = set(invariants).union(*members.values())
        entries: dict[str, list[Entry]] = {}
        for row in self._rows(
            "SELECT r.id, e.id, e.kind, e.invariant, e.path, e.sidecar, e.document "
            "FROM ix_record r LEFT JOIN ix_entry e ON e.invariant = r.id "
            "WHERE r.kind = 'invariant' AND r.id IN (SELECT value FROM json_each(?)) "
            "ORDER BY r.id, e.path, e.id",
            (json.dumps(sorted(wanted)),),
        ):
            invariant_entries = entries.setdefault(str(row[0]), [])
            if row[1] is not None:
                invariant_entries.append(_entry(row[1:]))
        return self._answer(
            CurrentnessInputs(
                entries={identity: _split(values) for identity, values in entries.items()},
                families={identity: tuple(values) for identity, values in members.items()},
            )
        )

    def families_governing(self, path: str) -> Answer[tuple[tuple[str, str], ...]]:
        """Return ``(family, route)`` for each family route that is ``path`` or an ancestor."""

        candidates = _self_and_ancestors(path)
        placeholders = ", ".join("?" for _ in candidates)
        rows = self._rows(
            f"SELECT family, route FROM ix_route WHERE route IN ({placeholders}) "
            "ORDER BY family, route",
            tuple(candidates),
        )
        return self._answer(tuple((str(family), str(route)) for family, route in rows))

    def incoming_links(self, record_id: str) -> Answer[tuple[Link, ...]]:
        return self._answer(self._incoming(record_id))

    def history_rows_of(self, owner_id: str) -> Answer[tuple[HistoryRow, ...]]:
        return self._answer(self._history("owner = ?", (owner_id,)))

    def history_rows_about(self, subject: str) -> Answer[tuple[HistoryRow, ...]]:
        return self._answer(self._history("subject = ?", (subject,)))

    def history_row(self, row_id: str) -> Answer[tuple[HistoryRow, ...]]:
        """Every row filed under ``row_id``, each with the path of the file that holds it.

        Two closed files may hold the same row ID (MIK-R74 rule 4): the key is ``(path, id)``,
        so a lookup names every match and the caller picks by path instead of being handed one.
        """

        return self._answer(self._history("id = ?", (row_id,)))

    def proofs_of(self, invariant_ids: Sequence[str]) -> Answer[tuple[Entry, ...]]:
        """The proof entries of ``invariant_ids`` (MIK-R28 rule 4), by path then entry ID."""

        if not invariant_ids:
            return self._answer(())
        placeholders = ", ".join("?" for _ in invariant_ids)
        return self._answer(
            self._entries(
                f"kind = 'proof' AND invariant IN ({placeholders})",
                tuple(invariant_ids),
            )
        )

    def invariants_without_proof(self) -> Answer[tuple[Record, ...]]:
        """Every live invariant no proof entry names (MIK-R28 rule 5), by ID.

        A retired invariant is not live and is not listed. The list is information, not a gate: the
        admission rule accepts criteria other than a proving test (MIK-R27).
        """

        rows = self._rows(
            "SELECT id FROM ix_record WHERE kind = 'invariant' AND status != 'retired' "
            "AND id NOT IN (SELECT invariant FROM ix_entry WHERE kind = 'proof') ORDER BY id"
        )
        records = (self._record(str(row[0])) for row in rows)
        return self._answer(tuple(record for record in records if record is not None))

    def entries_under(self, directory: str) -> Answer[EntriesAtPath]:
        """Entries recorded at ``directory`` or any path below it (MIK-R29's directory listing).

        The root route ``.`` (or an empty directory) holds every entry. A path prefix never matches
        a sibling that merely shares its spelling: ``dash`` holds ``dash/x``, not ``dashboard/x``.
        """

        where, parameters = _under(directory)
        return self._answer(_split(self._entries(where, parameters)))

    def entries_in_directory(self, directory: str) -> Answer[EntriesAtPath]:
        """Entries recorded at files directly in ``directory``, not in its subdirectories."""

        where, parameters = _under(directory)
        prefix = _prefix(directory)
        entries = self._entries(
            f"({where}) AND instr(substr(path, ?), '/') = 0",
            (*parameters, len(prefix) + 1),
        )
        return self._answer(_split(entries))

    def live_entry_paths_under(self, directory: str) -> Answer[tuple[str, ...]]:
        """The source path of every entry at or under ``directory`` whose invariant is a live
        record (not retired, not missing), one per entry, by path: the reader's counts."""

        where, parameters = _under(directory, column="e.path")
        rows = self._rows(
            "SELECT e.path FROM ix_entry e JOIN ix_record r ON r.id = e.invariant "
            f"WHERE r.status != 'retired' AND ({where}) "
            "ORDER BY e.path, e.id",
            parameters,
        )
        return self._answer(tuple(str(row[0]) for row in rows))

    def links_to_path(self, path: str) -> Answer[tuple[Link, ...]]:
        """Every relationship whose target is the code anchor or route at ``path`` (MIK-R29)."""

        return self._answer(
            self._links("target_kind IN ('anchor', 'route') AND target = ?", (path.strip("/"),))
        )

    def records_of_kind(self, kind: str) -> Answer[tuple[Record, ...]]:
        """Every record of one kind, by ID (MIK-R29's record list and derived decision status)."""

        records = (self._record(one) for one in self.record_ids(kind).value)
        return self._answer(tuple(record for record in records if record is not None))

    def record(self, record_id: str) -> Answer[Record | None]:
        return self._answer(self._record(record_id))

    def standing(self, record_id: str) -> Answer[RecordStanding | None]:
        """The record's derived state and its current revision's writer, by one row lookup."""

        rows = self._rows(
            "SELECT id, revision, state, writer_role, writer_harness, writer_model "
            "FROM ix_record WHERE id = ?",
            (record_id,),
        )
        return self._answer(_standing(rows[0]) if rows else None)

    def standings(self, record_ids: Sequence[str]) -> Answer[dict[str, RecordStanding]]:
        """The standing of every record of ``record_ids`` the tree holds, by one query.

        A page of rows asks once for all its records; an ID the tree does not hold is absent.
        """

        wanted = sorted(set(record_ids))
        if not wanted:
            return self._answer({})
        rows = self._rows(
            "SELECT id, revision, state, writer_role, writer_harness, writer_model "
            "FROM ix_record WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(wanted),),
        )
        return self._answer({str(row[0]): _standing(row) for row in rows})

    def writer_revisions(
        self,
    ) -> Answer[tuple[tuple[NamedRevision, ...], dict[str, LiveRevision]]]:
        """Every revision a file names with its writer, and each record's current revision."""

        named = tuple(
            NamedRevision(
                record=str(record),
                revision=int(revision),
                writer=None if role is None else (str(role), str(harness), str(model)),
                seat=None if seat is None else str(seat),
                reviewed=bool(reviewed),
                consolidation=_outcome(consolidation),
            )
            for record, revision, role, harness, model, seat, reviewed, consolidation in self._rows(
                "SELECT record, revision, writer_role, writer_harness, writer_model, seat, "
                "reviewed, consolidation FROM ix_revision"
            )
        )
        live = {
            str(record): LiveRevision(int(revision), status == RETIRED_STATUS)
            for record, revision, status in self._rows(
                "SELECT id, revision, status FROM ix_record WHERE revision IS NOT NULL"
            )
        }
        return self._answer((named, live))

    def record_ids(self, kind: str) -> Answer[tuple[str, ...]]:
        """Every record ID of one kind in the tree, sorted (the reviewer's per-side currentness)."""

        rows = self._rows("SELECT id FROM ix_record WHERE kind = ? ORDER BY id", (kind,))
        return self._answer(tuple(str(row[0]) for row in rows))

    def text_id(self, projected_uuid: str) -> str | None:
        """Return the text ID a projected UUID stands for, or ``None`` (rule 6's reverse map)."""

        row = next(
            iter(self._rows("SELECT id FROM ix_uuid WHERE uuid = ?", (projected_uuid,))),
            None,
        )
        return None if row is None else str(row[0])

    def entry_sidecar(self, entry_id: str) -> str | None:
        """The memory-relative file that declares one entry, or ``None``.

        The indexed sidecar is authoritative for where an entry is
        declared; text scans of the working files are the fallback for
        entries the index does not know.
        """

        row = next(
            iter(self._rows("SELECT sidecar FROM ix_entry WHERE id = ?", (entry_id,))),
            None,
        )
        return None if row is None else str(row[0])

    def entry_sidecars(self) -> dict[str, str]:
        """Every entry ID to its declaring file, for one answer's lookups."""

        return {
            str(entry_id): str(sidecar)
            for entry_id, sidecar in self._rows("SELECT id, sidecar FROM ix_entry")
        }

    def record_paths(self) -> dict[str, str]:
        """Every record ID to its authoritative path, for one answer's lookups."""

        return {
            str(record_id): str(path)
            for record_id, path in self._rows("SELECT id, path FROM ix_record")
        }

    def uuid_text_ids(self) -> dict[str, str]:
        """Every projected UUID to its text ID, for one answer's lookups."""

        return {
            str(uuid): str(text_id) for uuid, text_id in self._rows("SELECT uuid, id FROM ix_uuid")
        }

    # -- internals -------------------------------------------------------------------------------

    def _answer[T](self, value: T) -> Answer[T]:
        return Answer(value=value, index=self.state)

    def _rows(self, statement: str, parameters: Sequence[Any] = ()) -> list[tuple[Any, ...]]:
        return [tuple(row) for row in self._connection.execute(statement, tuple(parameters))]

    def _entries(self, where: str, parameters: tuple[Any, ...]) -> tuple[Entry, ...]:
        rows = self._rows(
            f"SELECT id, kind, invariant, path, sidecar, document FROM ix_entry WHERE {where} "
            "ORDER BY path, id",
            parameters,
        )
        return tuple(_entry(row) for row in rows)

    def _incoming(self, record_id: str) -> tuple[Link, ...]:
        return self._links("target_kind = 'record' AND target = ?", (record_id,))

    def _links(self, where: str, parameters: tuple[Any, ...]) -> tuple[Link, ...]:
        rows = self._rows(
            "SELECT source, source_kind, relation, target_kind, target, detail, origin_path "
            f"FROM ix_link WHERE {where} "
            "ORDER BY source, relation, origin_path",
            parameters,
        )
        return tuple(
            Link(
                source=str(row[0]),
                source_kind=str(row[1]),
                relation=str(row[2]),
                target_kind=str(row[3]),
                target=str(row[4]),
                detail=json.loads(row[5]),
                origin_path=str(row[6]),
            )
            for row in rows
        )

    def _history(self, where: str, parameters: tuple[Any, ...]) -> tuple[HistoryRow, ...]:
        rows = self._rows(
            "SELECT id, owner, owner_kind, closed, path, subject, disposition, document "
            f"FROM ix_history_row WHERE {where} ORDER BY owner, subject, path, id",
            parameters,
        )
        return tuple(
            HistoryRow(
                id=str(row[0]),
                owner=str(row[1]),
                owner_kind=str(row[2]),
                closed=bool(row[3]),
                path=str(row[4]),
                subject=str(row[5]),
                disposition=str(row[6]),
                document=json.loads(row[7]),
            )
            for row in rows
        )

    def search_fts(
        self,
        query_text: str,
        *,
        kinds: Sequence[str] | None = None,
        limit: int | None = None,
    ) -> Answer[tuple[Any, ...]]:
        """Deterministic FTS5 keyword search over live records."""

        return self._answer(search_fts(self._connection, query_text, kinds=kinds, limit=limit))

    def query_rows(self, sql: str, parameters: tuple[Any, ...] = ()) -> tuple[tuple[Any, ...], ...]:
        """Execute one read-only SQL query against this opened index connection."""

        return tuple(tuple(row) for row in self._rows(sql, parameters))

    def _record(self, record_id: str) -> Record | None:
        row = next(
            iter(
                self._rows(
                    "SELECT id, kind, path, revision, status, document FROM ix_record WHERE id = ?",
                    (record_id,),
                )
            ),
            None,
        )
        if row is None:
            return None
        return Record(
            id=str(row[0]),
            kind=str(row[1]),
            path=str(row[2]),
            revision=None if row[3] is None else int(row[3]),
            status=str(row[4]),
            document=json.loads(row[5]),
        )


def _standing(row: Sequence[Any]) -> RecordStanding:
    role, harness, model = row[3], row[4], row[5]
    return RecordStanding(
        id=str(row[0]),
        revision=None if row[1] is None else int(row[1]),
        state=row[2],
        writer=UNKNOWN_WRITER
        if role is None
        else RecordWriter(str(role), str(harness), str(model)),
    )


def _entry(row: Sequence[Any]) -> Entry:
    return Entry(
        id=str(row[0]),
        kind="proof" if row[1] == "proof" else "realization",
        invariant=str(row[2]),
        path=str(row[3]),
        sidecar=str(row[4]),
        document=json.loads(row[5]),
    )


def _self_and_ancestors(path: str) -> list[str]:
    """Return ``path`` and every ancestor directory of it, nearest first, ending with the root
    route ``.`` (MIK-R04: a family routed at ``.`` governs every path)."""

    current = PurePosixPath(path.strip("/"))
    candidates = [current.as_posix()]
    candidates.extend(parent.as_posix() for parent in current.parents if parent.as_posix() != ".")
    if candidates[-1] != ROOT_ROUTE_PATH:
        candidates.append(ROOT_ROUTE_PATH)
    return candidates


def _prefix(directory: str) -> str:
    """The spelling every path below ``directory`` starts with (empty for the root)."""

    stripped = directory.strip("/")
    return "" if stripped in ("", ROOT_ROUTE_PATH) else f"{stripped}/"


def _under(directory: str, *, column: str = "path") -> tuple[str, tuple[Any, ...]]:
    """The ``ix_entry`` condition for "``column`` is at or under ``directory``", with parameters."""

    prefix = _prefix(directory)
    if not prefix:
        return "1 = 1", ()
    return f"{column} = ? OR substr({column}, 1, ?) = ?", (
        prefix[:-1],
        len(prefix),
        prefix,
    )


def _split(entries: Sequence[Entry]) -> EntriesAtPath:
    return EntriesAtPath(
        realizations=tuple(e for e in entries if e.kind == "realization"),
        proofs=tuple(e for e in entries if e.kind == "proof"),
    )


def _outcome(value: object) -> Outcome | None:
    """A stored consolidation outcome; anything else the build never writes reads as none."""

    return cast(Outcome, value) if value in OUTCOME_COLUMNS else None
