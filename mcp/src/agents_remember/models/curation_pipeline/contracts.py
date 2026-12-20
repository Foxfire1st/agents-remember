"""Shared foundation contracts for repair directives, write manifests, and validation (rank 2)."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

RepairAction = Literal[
    "edit_card",
    "delete_card",
    "revise_note",
    "update_record",
    "rejudge_invariant",
    "update_history",
    "refresh_route_index",
]
ValidationSection = Literal["entries", "records", "history", "card", "coherence", "other"]


_MANIFEST_KEYS = ("written", "removed", "external_written")


class RepairDirective(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    action: RepairAction
    target: str = Field(min_length=1)
    refNumbers: tuple[StrictInt, ...] = ()
    reason: str | None = None

    @field_validator("target")
    @classmethod
    def _require_exact_target(cls, value: str) -> str:
        if not value or value != value.strip():
            raise ValueError("repair directive target must be non-empty without outer whitespace")
        return value

    @model_validator(mode="after")
    def _validate_refs(self) -> Self:
        refs = self.refNumbers
        if any(n < 1 for n in refs) or len(set(refs)) != len(refs):
            raise ValueError("refNumbers must be unique positive integers >= 1")
        if (self.action == "revise_note") != bool(refs):
            raise ValueError("refNumbers are required for revise_note and forbidden otherwise")
        return self


class WriteManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    written: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    external_written: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not (self.written or self.removed or self.external_written)

    def merge(self, other: WriteManifest) -> WriteManifest:
        return WriteManifest.model_validate(
            {
                k: tuple(dict.fromkeys((*getattr(self, k), *getattr(other, k))))
                for k in _MANIFEST_KEYS
            }
        )

    def to_dict(self) -> dict[str, list[str]]:
        return {k: list(getattr(self, k)) for k in _MANIFEST_KEYS}


class ValidationProblem(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    code: str = Field(min_length=1)
    where_section: ValidationSection
    where_index: int | None = None
    where_field: str | None = None
    target_id: str | None = None
    expected_kind: str | None = None
    observed_kind: str | None = None
    message: str = Field(min_length=1)


class CoherencePublicationOutcome(StrEnum):
    PUBLISHED = "published"
    ALREADY_CURRENT = "already-current"
    VALIDATION_FAILED = "validation-failed"


class StructuredCitation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    finding: str = Field(min_length=1)
    anchor: str = ""
    source: str = ""
    section: str = ""
    reference_number: StrictInt | None = Field(default=None, ge=1)

    @field_validator("finding", "anchor", "source", "section")
    @classmethod
    def _trim(cls, value: str, info: object) -> str:
        t = value.strip()
        if getattr(info, "field_name", None) == "finding" and not t:
            raise ValueError("structured citation finding must not be blank")
        return t
