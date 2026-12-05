"""Fail-closed prepared candidate-set artifact I/O and publish-header resolution."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError

from agents_remember.errors import CuratorCoherenceError
from agents_remember.models.lifecycles.curator_coherence import (
    MAX_CURATOR_SOURCE_CANDIDATES,
    CuratorCoherenceRequest,
    CuratorSourceCandidate,
)
from agents_remember.models.task_intent import TaskIntentIdentity
from agents_remember.worktrees.worktree_contract import WorktreeContract

from .curator_coherence import CuratorCoherenceObservation

# The prepared candidate set lives in the enclosure's reports directory under
# these names, with a reading rendering beside the machine set.
CANDIDATES_FILE_NAME = "curator-coherence-candidates.json"
CANDIDATES_RENDERING_NAME = "curator-coherence-candidates.md"
CANDIDATES_FILE_SCHEMA = "ar-curator-coherence-candidates/v1"

# Bounded read ceiling derived from MAX_CURATOR_SOURCE_CANDIDATES: each
# candidate carries two <=8192-char paths and a <=256-char classification
# (up to 12 bytes per escaped character in JSON) plus envelope overhead.
_CANDIDATE_ENTRY_CEILING_BYTES = 210 * 1024
_CANDIDATES_ENVELOPE_OVERHEAD_BYTES = 1024 * 1024
PREPARED_CANDIDATES_MAX_BYTES = (
    MAX_CURATOR_SOURCE_CANDIDATES * _CANDIDATE_ENTRY_CEILING_BYTES
    + _CANDIDATES_ENVELOPE_OVERHEAD_BYTES
)
_READ_CHUNK_BYTES = 65536

_EXPECTED_FIELD_MAP: tuple[tuple[str, str], ...] = (
    ("expected_predecessor_digest", "predecessorAuthorityDigest"),
    ("expected_code_candidate_tree", "codeCandidateTree"),
    ("expected_memory_candidate_tree", "memoryCandidateTree"),
    ("expected_task_topology_fingerprint", "taskTopologyFingerprint"),
    ("expected_task_intent", "taskIntent"),
    ("expected_attestation_sha256", "attestationSha256"),
)


@dataclass(frozen=True)
class PreparedCandidateSummary:
    """Digests and per-kind counts for one prepared candidate-set artifact."""

    set_digest: str
    binding_digest: str
    by_kind: dict[str, int]


class _PreparedExpectedBindings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    predecessorAuthorityDigest: str = Field(pattern=r"^$|^[0-9a-f]{64}$")
    codeCandidateTree: str = Field(pattern=r"^[0-9a-f]{40,64}$")
    memoryCandidateTree: str = Field(pattern=r"^[0-9a-f]{40,64}$")
    taskTopologyFingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    taskIntent: TaskIntentIdentity
    attestationSha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class _PreparedCandidatesEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_: Literal["ar-curator-coherence-candidates/v1"] = Field(alias="schema")
    leafId: str = Field(min_length=1, max_length=4096)
    contractPath: str = Field(min_length=1, max_length=8192)
    candidateCount: StrictInt = Field(ge=0, le=MAX_CURATOR_SOURCE_CANDIDATES)
    candidatesByKind: dict[str, StrictInt]
    candidateSetDigest: str = Field(pattern=r"^[0-9a-f]{64}$")
    preparedBindingDigest: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected: _PreparedExpectedBindings
    candidates: list[CuratorSourceCandidate] = Field(max_length=MAX_CURATOR_SOURCE_CANDIDATES)


def canonical_json_bytes(payload: object) -> bytes:
    """Serialize one JSON-like payload in canonical sorted compact UTF-8 form."""

    return (
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"
    ).encode("utf-8")


def candidate_set_digest(candidates: Sequence[CuratorSourceCandidate]) -> str:
    """Digest the canonical candidate-list bytes alone, independent of envelope fields."""

    candidate_dicts = [candidate.model_dump(mode="json") for candidate in candidates]
    return hashlib.sha256(canonical_json_bytes(candidate_dicts)).hexdigest()


def prepared_expected_dict(
    observation: CuratorCoherenceObservation, predecessor: str
) -> dict[str, object]:
    """Build the canonical six-binding ``expected`` dictionary for one prepared observation."""

    return {
        "predecessorAuthorityDigest": predecessor,
        "codeCandidateTree": observation.code_candidate_tree,
        "memoryCandidateTree": observation.memory_candidate_tree,
        "taskTopologyFingerprint": observation.task_topology_fingerprint,
        "taskIntent": observation.task_intent.model_dump(mode="json", by_alias=True),
        "attestationSha256": observation.attestation_sha256,
    }


def prepared_binding_digest(
    expected: Mapping[str, object],
    candidates: Sequence[CuratorSourceCandidate],
) -> str:
    """Digest all six prepared observation bindings together with the canonical candidate list."""

    candidate_dicts = [candidate.model_dump(mode="json") for candidate in candidates]
    return hashlib.sha256(
        canonical_json_bytes({"expected": dict(expected), "candidates": candidate_dicts})
    ).hexdigest()


def candidates_by_kind(candidates: Sequence[CuratorSourceCandidate]) -> dict[str, int]:
    """Count one candidate set by classification, in first-seen order."""

    by_kind: dict[str, int] = {}
    for candidate in candidates:
        by_kind[candidate.classification] = by_kind.get(candidate.classification, 0) + 1
    return by_kind


def resolve_prepared_publish_request(
    contract: WorktreeContract,
    request: CuratorCoherenceRequest,
    observation: CuratorCoherenceObservation,
) -> CuratorCoherenceRequest:
    """Resolve the six expected publish bindings from the prepared artifact when digest-bound.

    When ``expected_prepared_binding_digest`` is omitted, the request is returned
    unchanged so explicit six-header callers keep exact existing semantics.
    When supplied, the enclosure's prepared candidate artifact is loaded and
    verified fail-closed against the contract, its internal candidate-set and
    binding digests, the supplied binding digest, the live candidate set, and any
    explicitly supplied ``expected_*`` headers; the returned request carries all
    six resolved bindings so downstream live-binding and predecessor checks run
    identically.
    """

    requested_digest = request.expected_prepared_binding_digest
    if requested_digest is None:
        return request
    envelope = _load_prepared_envelope(contract)
    _require_prepared_digest_matches(envelope, requested_digest, observation)
    _require_explicit_headers_agree(request, envelope.expected)
    return request.model_copy(update=_resolved_expected_updates(envelope.expected))


def require_live_prepared_binding_digest(
    request: CuratorCoherenceRequest,
    observation: CuratorCoherenceObservation,
) -> None:
    """Recompute the full binding digest from live observation and refuse any drift."""

    requested_digest = request.expected_prepared_binding_digest
    if requested_digest is None:
        return
    assert request.expected_predecessor_digest is not None
    live_digest = prepared_binding_digest(
        prepared_expected_dict(observation, request.expected_predecessor_digest),
        observation.source_candidates,
    )
    if live_digest != requested_digest:
        raise CuratorCoherenceError(
            "curator-coherence-prepared-binding-stale",
            "the live observation and candidate set no longer match "
            "expected_prepared_binding_digest",
            expected={"preparedBindingDigest": requested_digest},
            observed={"preparedBindingDigest": live_digest},
            next_action="prepare",
        )


def _load_prepared_envelope(contract: WorktreeContract) -> _PreparedCandidatesEnvelope:
    path = contract.worktree_group / "reports" / CANDIDATES_FILE_NAME
    raw_bytes = _read_prepared_bytes(path)
    payload = _parse_prepared_json(raw_bytes)
    envelope = _validate_prepared_envelope(payload)
    _require_envelope_identity(contract, envelope)
    _require_envelope_candidates(envelope)
    _require_envelope_digests(envelope, payload["expected"], payload["candidates"])
    return envelope


def _open_prepared_fd(path: Path) -> int:
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    try:
        return os.open(os.fspath(path), flags)
    except FileNotFoundError as exc:
        raise CuratorCoherenceError(
            "curator-coherence-prepared-candidates-missing",
            f"the prepared candidate artifact is absent: {path.as_posix()}; run prepare first",
            next_action="prepare",
        ) from exc
    except OSError as exc:
        raise CuratorCoherenceError(
            "curator-coherence-prepared-candidates-unreadable",
            f"the prepared candidate artifact could not be opened: {exc}",
            next_action="prepare",
        ) from exc


def _read_bounded_fd(descriptor: int) -> bytes:
    chunks: list[bytes] = []
    remaining = PREPARED_CANDIDATES_MAX_BYTES + 1
    while remaining > 0:
        chunk = os.read(descriptor, min(_READ_CHUNK_BYTES, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _read_prepared_bytes(path: Path) -> bytes:
    descriptor = _open_prepared_fd(path)
    try:
        file_stat = os.fstat(descriptor)
        if not stat.S_ISREG(file_stat.st_mode):
            raise CuratorCoherenceError(
                "curator-coherence-prepared-candidates-unreadable",
                f"the prepared candidate artifact is not a regular file: {path.as_posix()}",
                next_action="prepare",
            )
        if file_stat.st_size > PREPARED_CANDIDATES_MAX_BYTES:
            raise CuratorCoherenceError(
                "curator-coherence-prepared-candidates-unreadable",
                f"the prepared candidate artifact exceeds the legal byte budget "
                f"({PREPARED_CANDIDATES_MAX_BYTES} bytes)",
                next_action="prepare",
            )
        content = _read_bounded_fd(descriptor)
    except OSError as exc:
        raise CuratorCoherenceError(
            "curator-coherence-prepared-candidates-unreadable",
            f"the prepared candidate artifact could not be read: {exc}",
            next_action="prepare",
        ) from exc
    finally:
        os.close(descriptor)
    if len(content) > PREPARED_CANDIDATES_MAX_BYTES:
        raise CuratorCoherenceError(
            "curator-coherence-prepared-candidates-unreadable",
            f"the prepared candidate artifact exceeds the legal byte budget "
            f"({PREPARED_CANDIDATES_MAX_BYTES} bytes)",
            next_action="prepare",
        )
    return content


def _parse_prepared_json(raw_bytes: bytes) -> dict[str, object]:
    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise CuratorCoherenceError(
            "curator-coherence-prepared-candidates-invalid",
            f"the prepared candidate artifact is not valid JSON: {exc}",
            next_action="prepare",
        ) from exc
    if not isinstance(payload, dict):
        raise CuratorCoherenceError(
            "curator-coherence-prepared-candidates-invalid",
            "the prepared candidate artifact must be a JSON object",
            next_action="prepare",
        )
    return payload


def _validate_prepared_envelope(payload: dict[str, object]) -> _PreparedCandidatesEnvelope:
    try:
        return _PreparedCandidatesEnvelope.model_validate(payload)
    except ValidationError as exc:
        raise CuratorCoherenceError(
            "curator-coherence-prepared-candidates-invalid",
            f"the prepared candidate artifact failed schema validation: "
            f"{_first_validation_error(exc)}",
            next_action="prepare",
        ) from exc


def _require_envelope_identity(
    contract: WorktreeContract, envelope: _PreparedCandidatesEnvelope
) -> None:
    expected_identity = {
        "leafId": contract.leaf_id,
        "contractPath": contract.contract_path.as_posix(),
    }
    observed_identity = {
        "leafId": envelope.leafId,
        "contractPath": envelope.contractPath,
    }
    if observed_identity != expected_identity:
        raise CuratorCoherenceError(
            "curator-coherence-prepared-candidates-invalid",
            "the prepared candidate artifact belongs to a different leaf or contract",
            expected=expected_identity,
            observed=observed_identity,
            next_action="prepare",
        )


def _require_envelope_candidates(envelope: _PreparedCandidatesEnvelope) -> None:
    identities = [candidate.identity for candidate in envelope.candidates]
    if len(identities) != len(set(identities)):
        raise CuratorCoherenceError(
            "curator-coherence-prepared-candidates-invalid",
            "the prepared candidate artifact contains duplicate candidate identities",
            next_action="prepare",
        )
    if envelope.candidateCount != len(envelope.candidates):
        raise CuratorCoherenceError(
            "curator-coherence-prepared-candidates-invalid",
            "the prepared candidate artifact candidateCount does not match its candidate list",
            expected={"candidateCount": len(envelope.candidates)},
            observed={"candidateCount": envelope.candidateCount},
            next_action="prepare",
        )
    expected_by_kind = candidates_by_kind(envelope.candidates)
    if envelope.candidatesByKind != expected_by_kind:
        raise CuratorCoherenceError(
            "curator-coherence-prepared-candidates-invalid",
            "the prepared candidate artifact candidatesByKind does not match its candidate list",
            expected={"candidatesByKind": expected_by_kind},
            observed={"candidatesByKind": envelope.candidatesByKind},
            next_action="prepare",
        )


def _require_envelope_digests(
    envelope: _PreparedCandidatesEnvelope,
    raw_expected: object,
    raw_candidates: object,
) -> None:
    computed_set = candidate_set_digest(envelope.candidates)
    raw_set = hashlib.sha256(canonical_json_bytes(raw_candidates)).hexdigest()
    if computed_set != envelope.candidateSetDigest or raw_set != envelope.candidateSetDigest:
        raise CuratorCoherenceError(
            "curator-coherence-prepared-candidates-invalid",
            "the prepared candidate artifact candidateSetDigest does not match its candidates",
            expected={"candidateSetDigest": computed_set},
            observed={"candidateSetDigest": envelope.candidateSetDigest},
            next_action="prepare",
        )
    computed_binding = prepared_binding_digest(
        envelope.expected.model_dump(mode="json", by_alias=True),
        envelope.candidates,
    )
    raw_binding = hashlib.sha256(
        canonical_json_bytes({"expected": raw_expected, "candidates": raw_candidates})
    ).hexdigest()
    if (
        computed_binding != envelope.preparedBindingDigest
        or raw_binding != envelope.preparedBindingDigest
    ):
        raise CuratorCoherenceError(
            "curator-coherence-prepared-candidates-invalid",
            "the prepared candidate artifact preparedBindingDigest does not match its "
            "bindings and candidates",
            expected={"preparedBindingDigest": computed_binding},
            observed={"preparedBindingDigest": envelope.preparedBindingDigest},
            next_action="prepare",
        )


def _require_prepared_digest_matches(
    envelope: _PreparedCandidatesEnvelope,
    requested_digest: str,
    observation: CuratorCoherenceObservation,
) -> None:
    if envelope.preparedBindingDigest != requested_digest:
        raise CuratorCoherenceError(
            "curator-coherence-prepared-binding-digest-mismatch",
            "expected_prepared_binding_digest does not match the prepared candidate artifact",
            expected={"preparedBindingDigest": requested_digest},
            observed={"preparedBindingDigest": envelope.preparedBindingDigest},
            next_action="prepare",
        )
    live_set_digest = candidate_set_digest(observation.source_candidates)
    if live_set_digest != envelope.candidateSetDigest:
        raise CuratorCoherenceError(
            "curator-coherence-candidate-set-stale",
            "the live source candidate set changed after prepare",
            expected={"candidateSetDigest": envelope.candidateSetDigest},
            observed={"candidateSetDigest": live_set_digest},
            next_action="prepare",
        )


def _wire_expected_value(value: str | TaskIntentIdentity) -> object:
    if isinstance(value, TaskIntentIdentity):
        return value.model_dump(mode="json", by_alias=True)
    return value


def _require_explicit_headers_agree(
    request: CuratorCoherenceRequest,
    prepared: _PreparedExpectedBindings,
) -> None:
    expected_conflicts: dict[str, object] = {}
    observed_conflicts: dict[str, object] = {}
    for request_field, artifact_field in _EXPECTED_FIELD_MAP:
        supplied = getattr(request, request_field)
        prepared_value = getattr(prepared, artifact_field)
        if supplied is not None and supplied != prepared_value:
            expected_conflicts[artifact_field] = _wire_expected_value(prepared_value)
            observed_conflicts[artifact_field] = _wire_expected_value(supplied)
    if expected_conflicts:
        raise CuratorCoherenceError(
            "curator-coherence-expected-header-conflict",
            "explicit expected_* header(s) conflict with the prepared candidate artifact",
            expected=expected_conflicts,
            observed=observed_conflicts,
            next_action="prepare",
        )


def _resolved_expected_updates(prepared: _PreparedExpectedBindings) -> dict[str, object]:
    return {
        "expected_predecessor_digest": prepared.predecessorAuthorityDigest,
        "expected_code_candidate_tree": prepared.codeCandidateTree,
        "expected_memory_candidate_tree": prepared.memoryCandidateTree,
        "expected_task_topology_fingerprint": prepared.taskTopologyFingerprint,
        "expected_task_intent": prepared.taskIntent,
        "expected_attestation_sha256": prepared.attestationSha256,
    }


def _first_validation_error(exc: ValidationError) -> str:
    errors = exc.errors()
    if not errors:
        return "invalid prepared candidate artifact"
    first = errors[0]
    location = ".".join(str(part) for part in first.get("loc", ()))
    message = first.get("msg", "invalid value")
    text = f"{location}: {message}" if location else message
    return text if len(text) <= 300 else text[:300]


__all__ = [
    "CANDIDATES_FILE_NAME",
    "CANDIDATES_FILE_SCHEMA",
    "CANDIDATES_RENDERING_NAME",
    "PREPARED_CANDIDATES_MAX_BYTES",
    "PreparedCandidateSummary",
    "candidate_set_digest",
    "candidates_by_kind",
    "canonical_json_bytes",
    "prepared_binding_digest",
    "prepared_expected_dict",
    "require_live_prepared_binding_digest",
    "resolve_prepared_publish_request",
]
