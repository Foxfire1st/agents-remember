"""Attributable assumption models, durable-ref guard, and typed producer handoff shapes.

Rank-2 ``models`` module shared across knowledge records, task documents, review rounds,
knowledge writing, and curation intake without duplicating validators or importing higher layers.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Final, Literal

from pydantic import (
    AfterValidator,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    StrictInt,
    model_serializer,
    model_validator,
)

from agents_remember.kernel.canonical_json import prefixed_sha256_digest
from agents_remember.models.knowledge.base import PATH_MAX_LENGTH, KnowledgeModel
from agents_remember.models.knowledge_files.canonical import canonical_value
from agents_remember.models.knowledge_files.ids import RECORD_ID_PATTERN
from agents_remember.models.knowledge_files.shapes import (
    ROUTE_TARGET_PREFIX,
    Anchor,
    ContentHash,
    FileModel,
    Label,
    Link,
    RequirementReference,
    Text,
    require_repository_path,
    require_unique,
)

AttributionRole = Literal["worker", "reviewer", "curator", "developer"]
AssessmentRole = Literal["reviewer", "curator", "developer"]
AssessmentStance = Literal["accepted", "disputed", "superseded", "withdrawn"]
DurableRefKind = Literal["task", "report", "code", "requirement", "record"]
AssumptionGapState = Literal["absent", "none-declared", "present"]

_EPHEMERAL_SEGMENTS: Final[frozenset[str]] = frozenset(
    {".agents-remember", "role-executions", "scratch", "tmp"}
)
_EPHEMERAL_PAIRS: Final[tuple[tuple[str, str], ...]] = (
    ("var", "tmp"),
    ("temp", "curation-tx"),
)
_SECRET_SEGMENTS: Final[frozenset[str]] = frozenset(
    {".env", ".ssh", ".netrc", ".aws", ".kube", "id_rsa", "id_ed25519"}
)
_SECRET_SUFFIXES: Final[tuple[str, ...]] = (".env", ".pem", ".key", ".p12", ".pfx", ".kdbx")
_SECRET_PREFIXES: Final[tuple[str, ...]] = (".env.", "id_rsa.", "id_ed25519.")
_SECRET_TOKENS: Final[frozenset[str]] = frozenset(
    {"secret", "secrets", "credential", "credentials", "token", "tokens", "passwd", "password"}
)
_WINDOWS_DRIVE_RE: Final = re.compile(r"^[A-Za-z]:")
_RECORD_ID_RE: Final = re.compile(RECORD_ID_PATTERN)


def _reject_ephemeral_segments(segments: Sequence[str], original: str) -> None:
    if any(seg in _EPHEMERAL_SEGMENTS for seg in segments):
        raise ValueError(
            f"durable reference must not point into ephemeral/scratch path: {original!r}"
        )
    for left, right in _EPHEMERAL_PAIRS:
        if any(
            segments[idx] == left and segments[idx + 1] == right for idx in range(len(segments) - 1)
        ):
            raise ValueError(
                f"durable reference must not point into ephemeral/scratch path: {original!r}"
            )


def _reject_secret_segments(segments: Sequence[str], original: str) -> None:
    for seg in segments:
        if (
            seg in _SECRET_SEGMENTS
            or seg.startswith(_SECRET_PREFIXES)
            or seg.endswith(_SECRET_SUFFIXES)
        ):
            raise ValueError(
                f"durable reference must not point at credential or secret path: {original!r}"
            )
        tokens = {part for part in re.split(r"[._-]+", seg) if part}
        if tokens & _SECRET_TOKENS:
            raise ValueError(
                f"durable reference must not point at credential or secret path: {original!r}"
            )


def validate_durable_ref(value: str) -> str:
    """Reject host absolute paths, scratch/ephemeral roots, and credential/secret-looking paths."""

    if not value or not value.strip():
        raise ValueError("durable reference path must not be blank")
    if value != value.strip() or "\n" in value or "\r" in value or "\x00" in value:
        raise ValueError(f"durable reference path contains invalid whitespace or NUL: {value!r}")
    low = value.lower()
    if (
        value.startswith(("/", "~", "\\"))
        or _WINDOWS_DRIVE_RE.match(value)
        or low.startswith(("file://", "/home/", "/users/", "/var/tmp"))
        or "\\" in value
    ):
        raise ValueError(f"durable reference must be a relative POSIX path, not {value!r}")
    segments = [part.lower() for part in value.split("/")]
    if any(part in {"", ".", ".."} for part in segments):
        raise ValueError(
            f"durable reference must not contain empty, '.' or '..' segments: {value!r}"
        )
    _reject_ephemeral_segments(segments, value)
    _reject_secret_segments(segments, value)
    return value


def validate_assumption_target(value: str) -> str:
    """Validate one producer assumption target: a record ID, ``route:<path>``, or repo path."""

    if not value or not value.strip() or value != value.strip():
        raise ValueError(f"assumption target must be a trimmed non-empty token: {value!r}")
    if _RECORD_ID_RE.fullmatch(value):
        return value
    raw_path = value[len(ROUTE_TARGET_PREFIX) :] if value.startswith(ROUTE_TARGET_PREFIX) else value
    path = require_repository_path(raw_path)
    _reject_ephemeral_segments([part.lower() for part in path.split("/")], value)
    return value


DurablePath = Annotated[
    str, Field(min_length=1, max_length=PATH_MAX_LENGTH), AfterValidator(validate_durable_ref)
]
AssumptionTarget = Annotated[
    str, Field(min_length=1, max_length=PATH_MAX_LENGTH), AfterValidator(validate_assumption_target)
]


class DurableRef(KnowledgeModel):
    """Repository- or task-relative durable evidence pointer validated by ``validate_durable_ref``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    path: DurablePath
    kind: DurableRefKind = "report"
    locator: Label | None = None

    @model_serializer(mode="wrap")
    def _omit_none_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return {key: val for key, val in handler(self).items() if val is not None}


def _refuse_null_in_nested_ref(data: Any) -> Any:
    if isinstance(data, Mapping) and isinstance(ref := data.get("ref"), Mapping):
        nulls = sorted(str(key) for key, val in ref.items() if val is None)
        if nulls:
            raise ValueError(
                f"explicit null is not a knowledge-file value in 'ref'; omit keys: {nulls}"
            )
    return data


def compute_assertion_digest(proposition: str, basis: str, targets: Sequence[str] = ()) -> str:
    """Deterministic SHA-256 digest over canonical proposition, basis, and sorted targets."""

    canonical_targets = sorted({item.strip() for item in targets if item.strip()})
    payload = {
        "proposition": proposition.strip(),
        "basis": basis.strip(),
        "targets": canonical_targets,
    }
    return prefixed_sha256_digest(canonical_value(payload))


def assertion_targets_from_links(links: Sequence[Link]) -> tuple[str, ...]:
    """Extract canonical target strings from an ``AssumptionRecord``'s outgoing links."""

    targets: list[str] = []
    for link in links:
        target = link.target
        if isinstance(target, str):
            targets.append(target)
        elif isinstance(target, Anchor) and target.path is not None:
            targets.append(target.path)
        elif isinstance(target, RequirementReference):
            targets.append(f"{target.id}@{target.version}")
    return tuple(sorted(set(targets)))


class AssumptionAttribution(FileModel):
    """One append-only authorship/attribution record on an ``AssumptionRecord``."""

    role: AttributionRole
    task: Label
    summary: Text
    assertionDigest: ContentHash
    candidateRef: Label | None = None
    ref: DurableRef | None = None
    # Display label only -- never read as an authority gate.
    actor: Label | None = None

    @model_validator(mode="before")
    @classmethod
    def _reject_null_nested_ref(cls, data: Any) -> Any:
        return _refuse_null_in_nested_ref(data)


class AssumptionAssessment(FileModel):
    """One append-only stance bound to the exact ``assessedAssertionDigest`` it judged."""

    role: AssessmentRole
    task: Label
    stance: AssessmentStance
    reason: Text
    assessedAssertionDigest: ContentHash
    round: StrictInt | None = Field(default=None, ge=1)
    ref: DurableRef | None = None

    @model_validator(mode="before")
    @classmethod
    def _reject_null_nested_ref(cls, data: Any) -> Any:
        return _refuse_null_in_nested_ref(data)


class ProducerAssumptionEntry(KnowledgeModel):
    """One typed assumption or review stance carried on ``TaskDocument`` or code ``ReviewRound``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    key: Label
    proposition: Text
    basis: Text
    targets: tuple[AssumptionTarget, ...] = ()
    stance: AssessmentStance | None = None
    reason: Text | None = None
    assessedKey: Label | None = None
    assessedDigest: ContentHash | None = None
    ref: DurableRef | None = None

    @model_validator(mode="after")
    def _check_entry_coherence(self) -> ProducerAssumptionEntry:
        require_unique(self.targets, what="targets")
        if self.stance is not None and self.reason is None:
            raise ValueError("an assumption entry with 'stance' must provide a non-blank 'reason'")
        return self

    def assertion_digest(self) -> str:
        return compute_assertion_digest(self.proposition, self.basis, self.targets)

    @model_serializer(mode="wrap")
    def _omit_none_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return {key: val for key, val in handler(self).items() if val is not None}


class ProducerAssumptionAccount(KnowledgeModel):
    """Typed producer assumption account; ``None`` means absent, empty ``entries`` means none-declared."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    entries: tuple[ProducerAssumptionEntry, ...] = ()

    @model_validator(mode="after")
    def _require_unique_keys(self) -> ProducerAssumptionAccount:
        require_unique(tuple(entry.key for entry in self.entries), what="assumption entry keys")
        return self

    @property
    def gap_state(self) -> Literal["none-declared", "present"]:
        return "present" if self.entries else "none-declared"


def assumption_account_state(account: ProducerAssumptionAccount | None) -> AssumptionGapState:
    """Classify an optional producer account into exact 3-state gap semantics."""

    if account is None:
        return "absent"
    return account.gap_state


def current_assessment_for(
    assessments: Sequence[AssumptionAssessment],
    assertion_digest: str,
    *,
    role: AssessmentRole | None = None,
) -> AssumptionAssessment | None:
    """Return the latest assessment matching ``assertion_digest`` verbatim (never stale assent)."""

    for assessment in reversed(assessments):
        if assessment.assessedAssertionDigest != assertion_digest:
            continue
        if role is not None and assessment.role != role:
            continue
        return assessment
    return None


__all__ = [
    "AssessmentRole",
    "AssessmentStance",
    "AssumptionAssessment",
    "AssumptionAttribution",
    "AssumptionGapState",
    "AssumptionTarget",
    "AttributionRole",
    "DurablePath",
    "DurableRef",
    "DurableRefKind",
    "ProducerAssumptionAccount",
    "ProducerAssumptionEntry",
    "assertion_targets_from_links",
    "assumption_account_state",
    "compute_assertion_digest",
    "current_assessment_for",
    "validate_assumption_target",
    "validate_durable_ref",
]
