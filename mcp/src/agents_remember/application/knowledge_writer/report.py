"""What one writer operation reports: every file it wrote, or every reason it wrote nothing.

The report is the product (as for ``knowledge-ingest`` today). A written or planned operation lists
each record, entry and history row with its ID and what happened to it, the evidence of every entry
and where it is stored, and the validator's report-only findings (family coverage among them, MIK-R22
rule 5). A refused operation lists every problem and every refusing violation, and writes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from agents_remember.application.knowledge_writer.handoff import Problem
from agents_remember.memory_quality.knowledge_validator.report import Violation
from agents_remember.models.curation_pipeline.contracts import (
    ValidationProblem,
    ValidationSection,
    WriteManifest,
)

Action = Literal["created", "updated", "unchanged", "removed"]
WriteState = Literal["written", "planned", "refused"]
EvidenceState = Literal["proof_written", "needs_facet", "unresolvable"]
PROVISIONAL_IDS_NOTE = (
    "this is a planning run: the IDs (and the file names holding them) of the records, entries "
    "and rows it would create are provisional; the committing run mints its own"
)


@dataclass(frozen=True)
class RecordOutcome:
    kind: str
    id: str
    path: str
    action: Action
    revision: int
    handoff_entry: str


@dataclass(frozen=True)
class EntryOutcome:
    kind: Literal["realization", "proof"]
    id: str
    invariant: str
    sidecar: str
    action: Action
    handoff_entry: str


@dataclass(frozen=True)
class RowOutcome:
    id: str
    subject: str
    disposition: str
    history: str


@dataclass(frozen=True)
class CitedTest:
    """One test an entry's evidence names, and what became of it."""

    test: str
    state: EvidenceState
    detail: str


@dataclass(frozen=True)
class EvidenceOutcome:
    """An entry's evidence: the record whose ``origin.handoff`` holds it, and the tests it names."""

    entry: str
    evidence: tuple[str, ...]
    stored_in: tuple[str, ...]
    tests: tuple[CitedTest, ...] = ()


@dataclass(frozen=True)
class EndpointOutcome:
    """A requirement endpoint one of this run's records links, and the owner's answer (MIK-R13).

    ``state`` is ``resolved`` or ``unresolved``; changed unresolved links refuse with a root.
    """

    record: str
    field: str
    relation: str
    endpoint: str
    state: str
    code: str = ""
    detail: str = ""
    changed: bool = False
    archived: bool = False


@dataclass(frozen=True)
class WriteReport:
    state: WriteState
    owner: str
    memory_root: str
    code_tree: str
    records: tuple[RecordOutcome, ...] = ()
    entries: tuple[EntryOutcome, ...] = ()
    rows: tuple[RowOutcome, ...] = ()
    evidence: tuple[EvidenceOutcome, ...] = ()
    rulings: tuple[str, ...] = ()
    problems: tuple[Problem, ...] = ()
    violations: tuple[Violation, ...] = ()
    written: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    briefs_written: tuple[str, ...] = ()
    briefs_removed: tuple[str, ...] = ()
    external_written: tuple[str, ...] = ()
    notes: tuple[str, ...] = field(default=())
    authorization: str = ""
    carried: tuple[str, ...] = ()
    carried_history_subjects: tuple[str, ...] = ()
    requirements: tuple[EndpointOutcome, ...] = ()

    planned_count: int = 0
    questions_published: tuple[str, ...] = ()
    questions_staged: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.state == "refused":
            count = sum(
                len(items) for items in (self.records, self.entries, self.rows, self.carried)
            )
            object.__setattr__(self, "planned_count", self.planned_count or count)
            for name in (
                "records",
                "entries",
                "rows",
                "carried",
                "carried_history_subjects",
                "evidence",
                "rulings",
                "questions_staged",
            ):
                object.__setattr__(self, name, ())

    @property
    def refused(self) -> bool:
        return self.state == "refused"

    @property
    def provisional_ids(self) -> bool:
        """Whether this report shows IDs that no file holds: a planning run that would create.

        IDs are drawn at random on each run, so the IDs a planning run prints for the records,
        entries and rows it *would create* are not the ones the committing run will mint.
        """

        return self.state == "planned" and (
            any(one.action == "created" for one in (*self.records, *self.entries))
            or bool(self.rows)
        )

    @property
    def write_manifest(self) -> WriteManifest:
        if self.state != "written":
            return WriteManifest(external_written=self.external_written)
        w = tuple(dict.fromkeys((*self.written, *self.briefs_written)))
        r = tuple(dict.fromkeys((*self.removed, *self.briefs_removed)))
        return WriteManifest(written=w, removed=r, external_written=self.external_written)

    @property
    def validation_problems(self) -> tuple[ValidationProblem, ...]:
        return (
            *(one.to_validation_problem() for one in self.problems),
            *(_violation_problem(v) for v in self.violations),
        )

    def to_document(self) -> dict[str, Any]:
        return {
            "operation": "knowledge-write",
            "state": self.state,
            "owner": self.owner,
            "memoryRoot": self.memory_root,
            "codeTree": self.code_tree,
            "records": [_record(one) for one in self.records],
            "entries": [_entry(one) for one in self.entries],
            "historyRows": [_row(one) for one in self.rows],
            "evidence": [_evidence(one) for one in self.evidence],
            "rulings": list(self.rulings),
            "problems": [{"where": one.where, "message": one.message} for one in self.problems],
            "validationProblems": [
                one.model_dump(mode="json", exclude_none=True) for one in self.validation_problems
            ],
            "violations": [one.to_document() for one in self.violations],
            "written": list(self.written),
            "removed": list(self.removed),
            "writeManifest": self.write_manifest.to_dict(),
            "notes": list(self.notes),
            "authorization": self.authorization,
            "carried": list(self.carried),
            "carriedHistorySubjects": list(self.carried_history_subjects),
            "requirementEndpoints": [_endpoint(one) for one in self.requirements],
            "provisionalIds": self.provisional_ids,
            "plannedBeforeRefusal": self.planned_count,
            "questionsPublished": list(self.questions_published),
            "questionsStaged": list(self.questions_staged),
        }

    def render(self) -> str:
        lines = [f"knowledge-write {self.state}: {self.owner} into {self.memory_root}"]
        if self.refused:
            lines.append(
                f"  {self.planned_count} outcomes planned before refusal; nothing was written"
            )
        if self.authorization:
            lines.append(f"  authorization: {self.authorization}")
        lines += [f"  problem: {one.render()}" for one in self.problems]
        lines += [f"  violation: {one.render()}" for one in self.violations]
        lines += [
            f"  {one.kind} {one.id} {one.action} (revision {one.revision}) at {one.path}"
            for one in self.records
        ]
        lines += [
            f"  {one.kind} {one.id} of {one.invariant} {one.action} in {one.sidecar}"
            for one in self.entries
        ]
        lines += [f"  row {one.id} {one.subject} {one.disposition}" for one in self.rows]
        lines += [
            f"  carried {one}: blob re-recorded at C (content unchanged)" for one in self.carried
        ]
        for one in self.evidence:
            where = ", ".join(one.stored_in) or "nothing: the entry authored no record"
            lines.append(f"  evidence of {one.entry} stored in {where}")
            lines += [f"    {test.test}: {test.state} ({test.detail})" for test in one.tests]
        lines += [
            f"  ruling {one}: recorded only through the records naming it" for one in self.rulings
        ]
        verb = "would write" if self.state == "planned" else "wrote"
        lines += [f"  {verb} {one}" for one in self.written]
        lines += [
            f"  {verb.replace('write', 'remove').replace('wrote', 'removed')} {one}"
            for one in self.removed
        ]
        lines += map(_endpoint_line, self.requirements)
        lines += [f"  note: {one}" for one in self.notes]
        if self.provisional_ids:
            lines.append(f"  note: {PROVISIONAL_IDS_NOTE}")
        return "\n".join(lines)


def _record(one: RecordOutcome) -> dict[str, Any]:
    return {
        "kind": one.kind,
        "id": one.id,
        "path": one.path,
        "action": one.action,
        "revision": one.revision,
        "handoffEntry": one.handoff_entry,
    }


def _entry(one: EntryOutcome) -> dict[str, Any]:
    return {
        "kind": one.kind,
        "id": one.id,
        "invariant": one.invariant,
        "sidecar": one.sidecar,
        "action": one.action,
        "handoffEntry": one.handoff_entry,
    }


def _row(one: RowOutcome) -> dict[str, Any]:
    return {
        "id": one.id,
        "subject": one.subject,
        "disposition": one.disposition,
        "history": one.history,
    }


def _evidence(one: EvidenceOutcome) -> dict[str, Any]:
    return {
        "entry": one.entry,
        "evidence": list(one.evidence),
        "storedIn": list(one.stored_in),
        "tests": [
            {"test": test.test, "state": test.state, "detail": test.detail} for test in one.tests
        ],
    }


def _endpoint(one: EndpointOutcome) -> dict[str, Any]:
    return {
        "record": one.record,
        "field": one.field,
        "relation": one.relation,
        "endpoint": one.endpoint,
        "state": one.state,
        "code": one.code,
        "detail": one.detail,
        "changed": one.changed,
        "archived": one.archived,
    }


def _violation_problem(v: Violation) -> ValidationProblem:
    p = v.path
    sec: ValidationSection = (
        "card"
        if p.startswith("onboarding/")
        else "history"
        if p.startswith("knowledge/history/")
        else "records"
        if p.startswith("knowledge/")
        else "other"
    )
    row = {"code": v.rule, "where_section": sec, "where_field": v.field or None}
    return ValidationProblem.model_validate(
        {**row, "target_id": v.subject or p or None, "message": v.message}
    )


def _endpoint_line(one: EndpointOutcome) -> str:
    refusal = f" [{one.code}] {one.detail}" if one.code else ""
    return (
        f"  requirement {one.endpoint} from {one.record} {one.field} ({one.relation}): "
        f"{one.state}{refusal}"
    )
