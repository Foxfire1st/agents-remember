"""CAS publication and action dispatch for structured curator coherence."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

from agents_remember.errors import CuratorCoherenceError
from agents_remember.kernel.atomic_write import atomic_replace, atomic_write_text
from agents_remember.models.curation_pipeline.contracts import (
    CoherencePublicationOutcome,
    ValidationProblem,
    WriteManifest,
)
from agents_remember.models.declared_caller import DeclaredCaller
from agents_remember.models.lifecycles.curator_coherence import (
    MAX_CURATOR_REVIEW_ASSESSMENTS,
    MAX_CURATOR_SOURCE_CANDIDATES,
    CuratorCoherenceAuthority,
    CuratorCoherenceJudgment,
    CuratorCoherenceRecord,
    CuratorCoherenceRecordedJudgment,
    CuratorCoherenceRequest,
    CuratorCoherenceSnapshot,
    ValidatedCuratorCoherenceGeneration,
    publication_input_statement,
)
from agents_remember.models.lifecycles.review_assessment import (
    AssessmentEvidenceByte,
    ReviewAssessment,
    ReviewAssessmentRevision,
)
from agents_remember.models.lifecycles.review_assessment_store import (
    AssessmentInputs,
    ReviewAssessmentError,
    bind_assessment,
    require_assessments_are_identified,
    reviewed_bytes,
)
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.tasks.document_refs import TaskDocumentRefError, TaskDocumentTopology
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract

from .curator_assessment_evidence import (
    AssessmentEvidenceBlockedError,
    publish_assessment_evidence_bytes,
)
from .curator_coherence import (
    CuratorCoherenceObservation,
    curator_coherence_paths,
    current_curator_coherence_predecessor,
    load_curator_coherence_authority,
    observe_curator_coherence_source,
    require_current_curator_coherence,
    validate_candidate_curator_coherence,
)
from .curator_coherence_judgments import (
    exact_curator_judgments,
    require_recorded_judgments_current,
    retain_judgment_evidence,
)
from .curator_coherence_prepared import (
    CANDIDATES_FILE_NAME,
    CANDIDATES_FILE_SCHEMA,
    CANDIDATES_RENDERING_NAME,
    PreparedCandidateSummary,
    candidate_set_digest,
    candidates_by_kind,
    canonical_json_bytes,
    prepared_binding_digest,
    prepared_expected_dict,
    require_live_prepared_binding_digest,
    resolve_prepared_publish_request,
)
from .curator_coherence_record_builder import RecordPublication, build_curator_coherence_record
from .curator_judgments_file import (
    _parse_judgments_payload,
    _read_judgments_bytes,
    _validate_file_entries,
)

# The resolver and policy versions one assessment's binding declares. They are named as versioned
# constants rather than spelled inline at the one call site so a change to either is a visible change
# to this module's own contract, and so a stored assessment's declared resolver version is greppable.
ASSESSMENT_RESOLVER_VERSION = "curator-evidence-resolver/v1"
ASSESSMENT_POLICY_VERSION = "review-assessment-policy/v1"


@dataclass(frozen=True)
class CoherencePublicationResult:
    outcome: CoherencePublicationOutcome
    manifest: WriteManifest
    payload: dict[str, object]
    problems: tuple[ValidationProblem, ...] = ()
    error: CuratorCoherenceError | None = None


def _ext_manifest(paths: Sequence[str]) -> WriteManifest:
    return WriteManifest(external_written=tuple(dict.fromkeys(paths)))


def _replay_result(
    req: CuratorCoherenceRequest,
    contract: WorktreeContract,
    replay: ValidatedCuratorCoherenceGeneration,
    file_sha: str | None,
    ext: Sequence[str],
) -> CoherencePublicationResult:
    p = _validated_payload(
        req, contract, replay, state="already-current", judgments_file_sha256=file_sha
    )
    return CoherencePublicationResult(
        CoherencePublicationOutcome.ALREADY_CURRENT, _ext_manifest(ext), p
    )


@dataclass(frozen=True)
class _ObservationView:
    state: str
    summary: str
    predecessor: str
    currentness_status: str | None = None
    next_action: str | None = None


def curator_coherence_action(
    contract: WorktreeContract,
    request: CuratorCoherenceRequest,
) -> dict[str, object]:
    if request.action == "status":
        return _status(contract, request)
    if request.action == "prepare":
        return _prepare(contract, request)
    if request.action == "validate":
        return _validate(contract, request)
    return _publish(contract, request)


def _status(contract: WorktreeContract, request: CuratorCoherenceRequest) -> dict[str, object]:
    closed_out = _closed_out_answer(contract, request)
    if closed_out is not None:
        return closed_out
    paths = curator_coherence_paths(contract)
    try:
        observation = observe_curator_coherence_source(contract)
    except CuratorCoherenceError as exc:
        return _success(
            request,
            contract,
            state="source-not-ready",
            summary=str(exc),
            canonicalPath=paths.canonical.as_posix(),
            currentnessStatus=exc.status,
            nextAction=exc.next_action,
        )
    if not paths.canonical.exists():
        return _observation_payload(
            request,
            contract,
            observation,
            _ObservationView(
                state="absent",
                summary="No live curator-coherence authority has been published for this leaf.",
                predecessor="",
            ),
        )
    try:
        validated = require_current_curator_coherence(contract)
    except CuratorCoherenceError as exc:
        predecessor = current_curator_coherence_predecessor(contract)
        return _observation_payload(
            request,
            contract,
            observation,
            _ObservationView(
                state="stale",
                summary=str(exc),
                predecessor=predecessor,
                currentness_status=exc.status,
                next_action=exc.next_action,
            ),
        )
    return _validated_payload(request, contract, validated, state="current")


def _prepare(contract: WorktreeContract, request: CuratorCoherenceRequest) -> dict[str, object]:
    observation = observe_curator_coherence_source(contract)
    predecessor = current_curator_coherence_predecessor(contract)
    json_path, md_path, summary = _write_candidate_set(contract, observation, predecessor)
    paths = curator_coherence_paths(contract)
    return _success(
        request,
        contract,
        state="prepared",
        summary=(
            "Exact source candidates and optimistic-concurrency identities are prepared; "
            + publication_input_statement()
            + " The candidate set is written to the file named by candidatesPath, with a reading "
            "rendering beside it; read the candidates from that file."
        ),
        canonicalPath=paths.canonical.as_posix(),
        candidateCount=len(observation.source_candidates),
        candidatesByKind=summary.by_kind,
        candidateSetDigest=summary.set_digest,
        preparedBindingDigest=summary.binding_digest,
        candidatesPath=json_path.as_posix(),
        candidatesRenderingPath=md_path.as_posix(),
    )


def _write_candidate_set(
    contract: WorktreeContract,
    observation: CuratorCoherenceObservation,
    predecessor: str,
) -> tuple[Path, Path, PreparedCandidateSummary]:
    """Write the prepared candidate set and its reading rendering; answer their digests.

    Returns the JSON path, the rendering path, and the prepared summary carrying both
    ``candidateSetDigest`` (canonical candidate list alone) and ``preparedBindingDigest``
    (all six expected bindings together with the candidate list). A set that cannot be
    written refuses ``prepare``: no judgment can be published against an unwritten set.
    """

    candidate_dicts = [
        candidate.model_dump(mode="json") for candidate in observation.source_candidates
    ]
    expected = prepared_expected_dict(observation, predecessor)
    summary = PreparedCandidateSummary(
        set_digest=candidate_set_digest(observation.source_candidates),
        binding_digest=prepared_binding_digest(expected, observation.source_candidates),
        by_kind=candidates_by_kind(observation.source_candidates),
    )
    envelope = {
        "schema": CANDIDATES_FILE_SCHEMA,
        "leafId": contract.leaf_id,
        "contractPath": contract.contract_path.as_posix(),
        "candidateCount": len(candidate_dicts),
        "candidatesByKind": summary.by_kind,
        "candidateSetDigest": summary.set_digest,
        "preparedBindingDigest": summary.binding_digest,
        "expected": expected,
        "candidates": candidate_dicts,
    }
    reports = contract.worktree_group / "reports"
    json_path = reports / CANDIDATES_FILE_NAME
    md_path = reports / CANDIDATES_RENDERING_NAME
    try:
        reports.mkdir(parents=True, exist_ok=True)
        atomic_write_text(json_path, _json_bytes(envelope).decode("utf-8"))
        atomic_write_text(
            md_path,
            _render_candidate_set(contract, observation, predecessor, summary),
        )
    except OSError as exc:
        raise CuratorCoherenceError(
            "curator-coherence-candidates-unwritable",
            f"the prepared candidate set could not be written: {exc}",
            next_action="prepare",
        ) from exc
    return json_path, md_path, summary


def _render_candidate_set(
    contract: WorktreeContract,
    observation: CuratorCoherenceObservation,
    predecessor: str,
    summary: PreparedCandidateSummary,
) -> str:
    """Render the prepared set for reading beside the machine file (rule 3)."""

    kinds = ", ".join(f"{kind}: {count}" for kind, count in summary.by_kind.items())
    lines = [
        f"# {contract.leaf_id} Curator Coherence — prepared candidates",
        "",
        "> Generated projection. The JSON set beside this file is canonical; this Markdown is",
        "> never parsed as input. Read either in parts: one line names one candidate.",
        "",
        f"- Candidate set digest: `{summary.set_digest}`",
        f"- Prepared binding digest: `{summary.binding_digest}`",
        f"- Candidates: {len(observation.source_candidates)}" + (f" ({kinds})" if kinds else ""),
        f"- Predecessor authority digest: `{predecessor or '(none)'}`",
        f"- Code candidate tree: `{observation.code_candidate_tree}`",
        f"- Memory candidate tree: `{observation.memory_candidate_tree}`",
        f"- Task topology fingerprint: `{observation.task_topology_fingerprint}`",
        f"- Attestation SHA-256: `{observation.attestation_sha256}`",
        "",
        "## Candidates",
        "",
    ]
    for candidate in observation.source_candidates:
        lines.append(
            f"- `{candidate.sourceFile}` <- `{candidate.onboardingFile}` "
            f"({candidate.classification})"
        )
    lines.append("")
    return "\n".join(lines)


def _validate(contract: WorktreeContract, request: CuratorCoherenceRequest) -> dict[str, object]:
    closed_out = _closed_out_answer(contract, request)
    if closed_out is not None:
        return closed_out
    validated = require_current_curator_coherence(contract)
    return _validated_payload(request, contract, validated, state="valid")


def _closed_out_answer(
    contract: WorktreeContract, request: CuratorCoherenceRequest
) -> dict[str, object] | None:
    """Answer a completed closeout's leaf without comparing anything with the live tree.

    MIK-R52 rule 10: once the closeout completed, the closeout itself closed the history file, so
    the live comparison would always answer ``stale``. Status and validate instead answer
    ``closed-out`` with the closeout's two commits and the record's digest, saying that the
    coherence record was validated before the closeout. A leaf without a record falls through to
    the ordinary path and answers ``absent``, as today.
    """

    if contract.closeout_status != "completed":
        return None
    if not contract.code_commit or not contract.memory_content_commit:
        return None
    try:
        validated = load_curator_coherence_authority(contract)
    except CuratorCoherenceError:
        return None
    paths = curator_coherence_paths(contract)
    return _success(
        request,
        contract,
        state="closed-out",
        summary=(
            f"Leaf closeout completed at code commit {contract.code_commit} and memory commit "
            f"{contract.memory_content_commit}. Coherence record {validated.record_digest} was "
            "validated before the closeout; status and validate compare nothing with the live tree."
        ),
        canonicalPath=paths.canonical.as_posix(),
        recordPath=validated.record_path.as_posix(),
        reportPath=validated.report_path.as_posix(),
        recordDigest=validated.record_digest,
        codeCommit=contract.code_commit,
        memoryContentCommit=contract.memory_content_commit,
    )


def _require_payload_bounds(judgments: Sequence[object], assessments: Sequence[object]) -> None:
    """Refuse a publication beyond the coherence record's own bounds before any file is written.

    MIK-R52 rule 12: the record admits at most ``MAX_CURATOR_SOURCE_CANDIDATES`` judgments and
    ``MAX_CURATOR_REVIEW_ASSESSMENTS`` assessments. The refusal names the bound and the count, so
    a caller repairs its payload instead of meeting a schema error after files were written.
    """

    if len(judgments) > MAX_CURATOR_SOURCE_CANDIDATES:
        raise CuratorCoherenceError(
            "curator-coherence-payload-bounds",
            f"the publication holds {len(judgments)} judgments but the coherence record admits "
            f"at most {MAX_CURATOR_SOURCE_CANDIDATES}; publish fewer judgments",
            expected={"maxJudgments": MAX_CURATOR_SOURCE_CANDIDATES},
            observed={"judgments": len(judgments)},
            next_action="prepare",
        )
    if len(assessments) > MAX_CURATOR_REVIEW_ASSESSMENTS:
        raise CuratorCoherenceError(
            "curator-coherence-payload-bounds",
            f"the publication holds {len(assessments)} assessments but the coherence record "
            f"admits at most {MAX_CURATOR_REVIEW_ASSESSMENTS}; publish fewer assessments",
            expected={"maxAssessments": MAX_CURATOR_REVIEW_ASSESSMENTS},
            observed={"assessments": len(assessments)},
            next_action="prepare",
        )


def _resolve_judgments_input(
    request: CuratorCoherenceRequest,
) -> tuple[CuratorCoherenceRequest, str | None]:
    if request.judgments_file is None:
        return request, None
    # Both-ways transport is refused on explicit supply, not on truthiness:
    # an explicitly passed empty list is still a second source for that
    # list, while an omitted field (the default) leaves the file the sole
    # source.
    if "judgments" in request.model_fields_set or "review_assessments" in request.model_fields_set:
        raise CuratorCoherenceError(
            "curator-coherence-input-both-inline-and-file",
            "judgments and review assessments were supplied both inline and in "
            "judgments_file; supply each list once",
            next_action="publish",
        )
    judgments, assessments, judgments_file_sha256 = _read_judgments_file(request)
    updated = request.model_copy(update={"judgments": judgments, "review_assessments": assessments})
    return updated, judgments_file_sha256


def publish_curator_coherence(
    contract: WorktreeContract,
    request: CuratorCoherenceRequest,
    *,
    expected_evidence_digests: Mapping[str, str] | None = None,
) -> CoherencePublicationResult:
    """Validate a candidate coherence generation before swapping the live pointer."""
    ext: list[str] = []
    try:
        return _publish_with_manifest(
            contract, request, ext, expected_evidence_digests=expected_evidence_digests
        )
    except CuratorCoherenceError as exc:
        prob = ValidationProblem(code=exc.status, where_section="coherence", message=exc.detail)
        return CoherencePublicationResult(
            CoherencePublicationOutcome.VALIDATION_FAILED, _ext_manifest(ext), {}, (prob,), exc
        )


def _publish(contract: WorktreeContract, request: CuratorCoherenceRequest) -> dict[str, object]:
    res = publish_curator_coherence(contract, request)
    if res.outcome is CoherencePublicationOutcome.VALIDATION_FAILED:
        assert res.error is not None
        raise res.error
    return res.payload


def _prepare_publish_inputs(
    contract: WorktreeContract,
    request: CuratorCoherenceRequest,
    ext: list[str],
    expected_evidence_digests: Mapping[str, str] | None,
) -> tuple[
    CuratorCoherenceObservation,
    CuratorCoherenceRequest,
    str | None,
    list[CuratorCoherenceRecordedJudgment],
    DeclaredCaller,
    list[ReviewAssessment],
]:
    obs = observe_curator_coherence_source(contract)
    request = resolve_prepared_publish_request(contract, request, obs)
    request, file_sha = _resolve_judgments_input(request)
    _require_expected_observation(request, obs)
    require_live_prepared_binding_digest(request, obs)
    # Check payload bounds before retaining any assessment or judgment evidence.
    _require_payload_bounds(list(request.judgments), list(request.review_assessments))
    judgments = exact_curator_judgments(
        contract,
        obs.source_candidates,
        request.judgments,
        expected_evidence_digests=expected_evidence_digests,
    )
    caller = _authorized_publisher(contract, obs, request)
    assessments = _exact_review_assessments(contract, request, obs, caller=caller, written=ext)
    return obs, request, file_sha, judgments, caller, assessments


def _publish_with_manifest(
    contract: WorktreeContract,
    request: CuratorCoherenceRequest,
    ext: list[str],
    *,
    expected_evidence_digests: Mapping[str, str] | None = None,
) -> CoherencePublicationResult:
    obs, request, file_sha, judgments, caller, assessments = _prepare_publish_inputs(
        contract, request, ext, expected_evidence_digests
    )
    fp = _publication_fingerprint(request, obs, judgments, assessments)
    pred = current_curator_coherence_predecessor(contract)
    if (replay := _idempotent_replay(contract, fp)) is not None:
        return _replay_result(request, contract, replay, file_sha, ext)
    if pred != request.expected_predecessor_digest:
        raise CuratorCoherenceError(
            "curator-coherence-predecessor-stale",
            "the live canonical predecessor changed after prepare",
            expected={"predecessorAuthorityDigest": request.expected_predecessor_digest or ""},
            observed={"predecessorAuthorityDigest": pred},
            next_action="prepare",
        )
    judgments = retain_judgment_evidence(contract, judgments, written=ext)
    paths = curator_coherence_paths(contract)
    att_existed = paths.attestation_copy(obs.attestation_sha256).exists()
    att_copy = _publish_attestation_copy(contract, obs)
    if not att_existed:
        ext.append(att_copy.as_posix())
    pub = RecordPublication(judgments, assessments, fp, pred, _task_relative(contract, att_copy))
    record, report = build_curator_coherence_record(contract, request, obs, pub, caller=caller)
    rec_bytes = _json_bytes(record.model_dump(mode="json", by_alias=True))
    rec_dig = _digest(rec_bytes)
    rec_path, rep_path = paths.generation_record(rec_dig), paths.generation_report(rec_dig)
    cur = load_contract(contract.contract_path)
    if cur != contract:
        raise CuratorCoherenceError(
            "curator-coherence-contract-stale",
            "the leaf contract changed during coherence publication",
            next_action="prepare",
        )
    if (replay := _idempotent_replay(cur, fp)) is not None:
        return _replay_result(request, cur, replay, file_sha, ext)
    _require_predecessor(cur, request)
    _require_observation_unchanged(obs, observe_curator_coherence_source(cur))
    require_recorded_judgments_current(cur, judgments)
    if _publish_generation(rec_path, rep_path, rec_bytes, report.encode("utf-8")):
        ext.extend([rec_path.as_posix(), rep_path.as_posix()])
    authority = CuratorCoherenceAuthority(
        leafId=cur.leaf_id,
        contractPath=cur.contract_path.as_posix(),
        currentRecordDigest=rec_dig,
        recordPath=_task_relative(cur, rec_path),
        reportPath=_task_relative(cur, rep_path),
        reportSha256=record.reportSha256,
    )
    fresh = observe_curator_coherence_source(cur)
    _require_observation_unchanged(obs, fresh)
    validated_gen = validate_candidate_curator_coherence(cur, authority, observation=fresh)
    _require_predecessor(cur, request)
    snap, snap_new = (
        _publish_snapshot(cur, record, rec_dig, rec_path, rep_path)
        if request.freeze_snapshot
        else (None, False)
    )
    if snap and snap_new:
        ext.append(snap.as_posix())
    atomic_write_text(
        paths.canonical, _json_bytes(authority.model_dump(mode="json")).decode("utf-8")
    )
    ext.append(paths.canonical.as_posix())
    payload = _validated_payload(
        request, cur, validated_gen, state="published", judgments_file_sha256=file_sha
    )
    if snap is not None:
        payload["snapshotPath"] = snap.as_posix()
    return CoherencePublicationResult(
        CoherencePublicationOutcome.PUBLISHED, _ext_manifest(ext), payload
    )


def _read_judgments_file(
    request: CuratorCoherenceRequest,
) -> tuple[list[CuratorCoherenceJudgment], list[ReviewAssessmentRevision], str]:
    """Read the publish content lists from one JSON file, exactly as inline lists are checked.

    MIK-R110 rule 3: the file holds the two lists under ``judgments`` and
    ``review_assessments``. It is read once; the SHA-256 of those bytes is answered. Every
    entry is validated by the same models as an inline entry, and a file with one judgment
    too many is refused as the inline list is.
    """

    raw = request.judgments_file
    assert raw is not None
    content, file_digest = _read_judgments_bytes(raw)
    judgments_raw, assessments_raw = _parse_judgments_payload(content)
    judgments = _validate_file_entries(
        judgments_raw, CuratorCoherenceJudgment, "judgments", MAX_CURATOR_SOURCE_CANDIDATES
    )
    assessments = _validate_file_entries(
        assessments_raw,
        ReviewAssessmentRevision,
        "review_assessments",
        MAX_CURATOR_REVIEW_ASSESSMENTS,
    )
    return judgments, assessments, file_digest


def _exact_review_assessments(
    contract: WorktreeContract,
    request: CuratorCoherenceRequest,
    observation: CuratorCoherenceObservation,
    *,
    caller: DeclaredCaller,
    written: list[str] | None = None,
) -> list[ReviewAssessment]:
    """Bind each submitted assessment to the authenticated caller and the exact examined inputs.

    Three things happen here and each one is a refusal under ``KS-R15@v1``:

    * the author identity and role are taken from ``request.caller`` -- the authenticated publication
      path -- and never from the submission, so a caller cannot author an assessment under another
      identity (requirement 2.1);
    * the examined-input binding is rebuilt from the *same* observation the coherence record binds, so
      an assessment and the record it lives in are two statements about one candidate rather than two
      statements that happen to agree;
    * each cited evidence byte is published to the 6.6 destination and read back before the record is
      written, so a byte that cannot be held there is a **blocked** publication rather than a claim of
      survival (``KS-R15@v1`` §6.7).
    """

    assessments = list(request.review_assessments)
    if not assessments:
        return []
    try:
        require_assessments_are_identified(assessments)
    except ReviewAssessmentError as error:
        raise CuratorCoherenceError(
            error.status,
            error.detail,
            next_action=error.next_action,
        ) from error
    bound: list[ReviewAssessment] = []
    for authorized in assessments:
        inputs = _assessment_inputs(contract, observation)
        if authorized.evidenceRefs:
            inputs = replace(
                inputs,
                evidenceBytes=_published_evidence_bytes(contract, authorized, written=written),
            )
        try:
            bound.append(
                bind_assessment(
                    authorized=authorized,
                    inputs=inputs,
                    author_ref=f"{caller.role}@{caller.task_document_ref.key}",
                    author_role=caller.role,
                    publication_ref=f"curator-coherence/v1:{contract.leaf_id}",
                )
            )
        except ReviewAssessmentError as error:
            raise CuratorCoherenceError(
                error.status,
                error.detail,
                next_action=error.next_action,
            ) from error
    return bound


def _published_evidence_bytes(
    contract: WorktreeContract,
    authorized: ReviewAssessmentRevision,
    *,
    written: list[str] | None = None,
) -> tuple[AssessmentEvidenceByte, ...]:
    """Publish one assessment's cited bytes to the 6.6 destination and return their recorded facts.

    The binding is built from this function's return value rather than from a separate measurement,
    which is what keeps the record describing bytes that were actually written and read back. A
    destination that cannot hold them, or a read-back whose digest differs, becomes a typed refusal
    carrying the exact destination, the expected digest and the observed state -- ``KS-R15@v1``
    §6.7's blocked item, never a claim of survival and never a second store.
    """

    try:
        publication = publish_assessment_evidence_bytes(
            contract, authorized.assessmentId, authorized.evidenceRefs, written_sink=written
        )
    except AssessmentEvidenceBlockedError as error:
        raise CuratorCoherenceError(
            error.status,
            error.detail,
            expected=error.expected,
            observed=error.observed,
            next_action="developer-decision",
        ) from error
    return reviewed_bytes(authorized.evidenceRefs, publication.published)


def _assessment_inputs(
    contract: WorktreeContract,
    observation: CuratorCoherenceObservation,
) -> AssessmentInputs:
    """Return the exact inputs an assessment on this publication examined."""

    return AssessmentInputs(
        scopeManifestRef=contract.leaf_id,
        comparisonRef=contract.contract_path.as_posix(),
        codeCandidateTree=observation.code_candidate_tree,
        memoryCandidateTree=observation.memory_candidate_tree,
        pairIdentityDigest=observation.pair_identity.contractDigest,
        taskTopologyFingerprint=observation.task_topology_fingerprint,
        taskIntentDigest=observation.task_intent.digest,
        resolverVersion=ASSESSMENT_RESOLVER_VERSION,
        policyVersion=ASSESSMENT_POLICY_VERSION,
    )


_CALLER_PATH_SHAPE = "task-root-relative document path '<task-slug>/<leaf-document-file>'"
"""The shape ``TaskDocumentRef.path`` must take here, stated in the refusal that demands it (D-26).

D-26 measured the cost of leaving it unsaid: a caller who passed the bare leaf-document name was
refused by ``curator-coherence-caller-refused`` with no statement of the expected shape anywhere --
not in the refusal, not in ``status``/``prepare``, not in the contract -- so the only way to learn it
was the trial and error the schema exists to prevent. It is an instructions-do-not-travel defect.
"""


# The leaf seats that publish their own task's coherence record, naming the leaf itself: the
# Curator of an ordinary leaf and the Consolidator of a consolidation task. Any other caller
# names the owning sprint (or the standalone master).
_LEAF_PUBLISHER_ROLES = frozenset({"curator", "consolidator"})


def _authorized_publisher(
    contract: WorktreeContract,
    observation: CuratorCoherenceObservation,
    request: CuratorCoherenceRequest,
) -> DeclaredCaller:
    """The caller, with a bare leaf-document name resolved against this contract, or a refusal.

    The contract already identifies the leaf unambiguously, so a bare file name that is exactly the
    addressed document's own file name (and repository) cannot mean any other document: it is
    resolved to the canonical ref instead of being refused. Anything else is refused, and the
    refusal now names the shape it wants **and** the exact value this contract expects.
    """

    caller = request.caller
    assert caller is not None
    topology = TaskDocumentTopology(contract.coordination_root)
    try:
        master_ref = topology.parent(observation.candidate.ref)
        sprint_ref = topology.parent(master_ref) if master_ref is not None else None
    except TaskDocumentRefError as exc:
        raise CuratorCoherenceError(exc.status, str(exc), next_action="task_doc") from exc
    expected = (
        observation.candidate.ref
        if caller.role in _LEAF_PUBLISHER_ROLES
        else (sprint_ref if sprint_ref is not None else master_ref)
    )
    resolved = _resolve_caller_ref(caller.task_document_ref, expected)
    if expected is not None and resolved == expected:
        return DeclaredCaller(role=caller.role, task_document_ref=resolved)
    raise CuratorCoherenceError(
        "curator-coherence-caller-refused",
        _caller_refusal_detail(caller, expected),
        expected={
            "role": caller.role,
            "taskDocumentRef": expected.model_dump(mode="json") if expected is not None else None,
        },
        observed={
            "role": caller.role,
            "taskDocumentRef": caller.task_document_ref.model_dump(mode="json"),
        },
        next_action="developer-decision",
    )


def _resolve_caller_ref(
    caller_ref: TaskDocumentRef,
    expected: TaskDocumentRef | None,
) -> TaskDocumentRef:
    """Resolve a bare document file name to ``expected`` when it names that exact document.

    Only the file name is resolved: the repository must match and the name must equal the expected
    document's own file name, so a bare name can never be read as a different leaf's document.
    """

    if expected is None or "/" in caller_ref.path or caller_ref.repository != expected.repository:
        return caller_ref
    if expected.path.rsplit("/", 1)[-1] != caller_ref.path:
        return caller_ref
    return expected


def _caller_refusal_detail(caller: DeclaredCaller, expected: TaskDocumentRef | None) -> str:
    """The refusal sentence: the rule, the shape, and this contract's exact expected value."""

    supplied = f"{caller.task_document_ref.repository}:{caller.task_document_ref.path}"
    if expected is None:
        return (
            "publish requires the exact leaf curator or consolidator, or the owning sprint architect; "
            f"caller.task_document_ref.path must be the {_CALLER_PATH_SHAPE}, and this contract "
            f"has no owning sprint document to resolve one from; received {supplied!r}"
        )
    return (
        "publish requires the exact leaf curator or consolidator, or the owning sprint architect; "
        f"caller.task_document_ref.path must be the {_CALLER_PATH_SHAPE} -- for this contract "
        f"that is {expected.path!r} in repository {expected.repository!r}, or the bare file name "
        f"{expected.path.rsplit('/', 1)[-1]!r}; received {supplied!r}"
    )


def _publish_attestation_copy(
    contract: WorktreeContract,
    observation: CuratorCoherenceObservation,
) -> Path:
    """Copy the bound memory-quality attestation beside the record, content-addressed.

    The record binds ``attestationPath`` inside the leaf's **enclosure**, and
    ``lifecycle_finalize_task`` reclaims the enclosure: after cleanup the digest the record commits
    to names bytes that no longer exist anywhere, so a reader can no longer tell a candidate-empty
    publication from one whose attestation listed candidates (D-25's family -- the same cleanup that
    closes the ``validate`` window destroys the evidence the publication binds to). The copy lives
    in the task tree, under the same ``notes/reports/curator-coherence/<leaf>/`` root the record
    itself survives in, and is named by the attestation's own digest so it is immutable and
    idempotent across re-publications.
    """

    paths = curator_coherence_paths(contract)
    source = observation.attestation_path
    try:
        payload = source.read_bytes()
    except OSError as exc:
        raise CuratorCoherenceError(
            "curator-coherence-attestation-unreadable",
            "the bound memory-quality attestation cannot be read for its durable copy",
            expected={"attestationPath": source.as_posix()},
            observed={"attestationPath": source.as_posix(), "state": "unreadable"},
            next_action="developer-decision",
        ) from exc
    digest = _digest(payload)
    if digest != observation.attestation_sha256:
        raise CuratorCoherenceError(
            "curator-coherence-attestation-stale",
            "the memory-quality attestation changed between observation and its durable copy",
            expected={"attestationSha256": observation.attestation_sha256},
            observed={"attestationSha256": digest},
            next_action="prepare",
        )
    destination = paths.attestation_copy(digest)
    if destination.exists():
        try:
            existing = destination.read_bytes()
        except OSError as exc:
            raise CuratorCoherenceError(
                "curator-coherence-attestation-unreadable",
                "the durable attestation copy exists but its bytes cannot be read",
                expected={"attestationPath": destination.as_posix()},
                observed={"attestationPath": destination.as_posix(), "state": "unreadable"},
                next_action="developer-decision",
            ) from exc
        if existing != payload:
            raise CuratorCoherenceError(
                "curator-coherence-content-address-collision",
                "a durable attestation copy path already holds different bytes",
                expected={"attestationSha256": digest},
                observed={"attestationSha256": _digest(existing)},
                next_action="developer-decision",
            )
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.parent / f".{destination.name}.{os.getpid()}.{uuid4().hex}.tmp"
    try:
        _write_fsynced(temporary, payload)
        atomic_replace(temporary, destination)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return destination


def _require_expected_observation(
    request: CuratorCoherenceRequest, observation: CuratorCoherenceObservation
) -> None:
    expected = {
        "codeCandidateTree": request.expected_code_candidate_tree,
        "memoryCandidateTree": request.expected_memory_candidate_tree,
        "taskTopologyFingerprint": request.expected_task_topology_fingerprint,
        "taskIntent": (
            request.expected_task_intent.model_dump(mode="json", by_alias=True)
            if request.expected_task_intent is not None
            else None
        ),
        "attestationSha256": request.expected_attestation_sha256,
    }
    observed = {
        "codeCandidateTree": observation.code_candidate_tree,
        "memoryCandidateTree": observation.memory_candidate_tree,
        "taskTopologyFingerprint": observation.task_topology_fingerprint,
        "taskIntent": observation.task_intent.model_dump(mode="json", by_alias=True),
        "attestationSha256": observation.attestation_sha256,
    }
    if expected != observed:
        raise CuratorCoherenceError(
            "curator-coherence-prepared-source-stale",
            "a prepared code, memory, task, or attestation identity changed before publish",
            expected=expected,
            observed=observed,
            next_action="prepare",
        )


def _require_observation_unchanged(
    expected: CuratorCoherenceObservation,
    observed: CuratorCoherenceObservation,
) -> None:
    expected_identity = _observation_identity(expected)
    observed_identity = _observation_identity(observed)
    if expected_identity != observed_identity:
        raise CuratorCoherenceError(
            "curator-coherence-source-raced",
            "code, memory, task topology, or attestation changed during publication",
            expected=expected_identity,
            observed=observed_identity,
            next_action="prepare",
        )


def _observation_identity(observation: CuratorCoherenceObservation) -> dict[str, object]:
    return {
        "pairIdentity": observation.pair_identity.model_dump(mode="json"),
        "codeCandidateTree": observation.code_candidate_tree,
        "memoryCandidateTree": observation.memory_candidate_tree,
        "taskTopologyFingerprint": observation.task_topology_fingerprint,
        "taskIntent": observation.task_intent.model_dump(mode="json", by_alias=True),
        "attestationSha256": observation.attestation_sha256,
        "sourceCandidates": [candidate.identity for candidate in observation.source_candidates],
    }


def _publication_fingerprint(
    request: CuratorCoherenceRequest,
    observation: CuratorCoherenceObservation,
    judgments: list[CuratorCoherenceRecordedJudgment],
    assessments: list[ReviewAssessment],
) -> str:
    assert request.caller is not None
    return _digest(
        _json_bytes(
            {
                "schema": "ar-curator-coherence-publication/v1",
                "contractPath": request.contract_path,
                "semanticRequirementRevision": request.semantic_requirement_revision,
                "deliveryAttempt": request.delivery_attempt,
                "predecessorAuthorityDigest": request.expected_predecessor_digest,
                "source": _observation_identity(observation),
                "judgments": [judgment.model_dump(mode="json") for judgment in judgments],
                "assessments": [
                    assessment.model_dump(mode="json", by_alias=True) for assessment in assessments
                ],
                "caller": request.caller.model_dump(mode="json"),
                "freezeSnapshot": request.freeze_snapshot,
            }
        )
    )


def _idempotent_replay(contract: WorktreeContract, fingerprint: str):
    paths = curator_coherence_paths(contract)
    if not paths.canonical.exists():
        return None
    try:
        current = load_curator_coherence_authority(contract)
    except CuratorCoherenceError:
        return None
    if current.record.publicationFingerprint != fingerprint:
        return None
    return require_current_curator_coherence(contract)


def _require_predecessor(contract: WorktreeContract, request: CuratorCoherenceRequest) -> None:
    observed = current_curator_coherence_predecessor(contract)
    if observed != request.expected_predecessor_digest:
        raise CuratorCoherenceError(
            "curator-coherence-predecessor-stale",
            "the live canonical predecessor changed during publication",
            expected={"predecessorAuthorityDigest": request.expected_predecessor_digest or ""},
            observed={"predecessorAuthorityDigest": observed},
            next_action="prepare",
        )


def _publish_generation(
    record_path: Path,
    report_path: Path,
    record_bytes: bytes,
    report_bytes: bytes,
) -> bool:
    destination = record_path.parent
    if destination.exists():
        try:
            matches = (
                record_path.read_bytes() == record_bytes
                and report_path.read_bytes() == report_bytes
            )
        except OSError as exc:
            raise CuratorCoherenceError(
                "curator-coherence-generation-incomplete",
                "an immutable coherence generation directory is incomplete or unreadable",
                next_action="developer-decision",
            ) from exc
        if not matches:
            raise CuratorCoherenceError(
                "curator-coherence-content-address-collision",
                "an immutable coherence generation path contains different bytes",
                next_action="developer-decision",
            )
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.parent / f".{destination.name}.{os.getpid()}.{uuid4().hex}.tmp"
    try:
        temporary.mkdir()
        _write_fsynced(temporary / "record.json", record_bytes)
        _write_fsynced(temporary / "report.md", report_bytes)
        atomic_replace(temporary, destination)
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return True


def _publish_snapshot(
    contract: WorktreeContract,
    record: CuratorCoherenceRecord,
    record_digest: str,
    record_path: Path,
    report_path: Path,
) -> tuple[Path, bool]:
    paths = curator_coherence_paths(contract)
    attempt = re.sub(r"[^A-Za-z0-9._-]+", "-", record.deliveryAttempt).strip("-")
    if not attempt:
        raise CuratorCoherenceError(
            "curator-coherence-attempt-invalid",
            "delivery attempt cannot form an immutable snapshot identity",
            next_action="publish",
        )
    path = paths.snapshots / f"{attempt}-{record_digest}.json"
    snapshot = CuratorCoherenceSnapshot(
        semanticRequirementRevision=record.semanticRequirementRevision,
        deliveryAttempt=record.deliveryAttempt,
        recordDigest=record_digest,
        recordPath=_task_relative(contract, record_path),
        reportPath=_task_relative(contract, report_path),
    )
    content = _json_bytes(snapshot.model_dump(mode="json")).decode("utf-8")
    if path.exists():
        if path.read_text(encoding="utf-8") != content:
            raise CuratorCoherenceError(
                "curator-coherence-snapshot-conflict",
                "an immutable attempt snapshot path contains different bytes",
                next_action="developer-decision",
            )
        return path, False
    atomic_write_text(path, content)
    return path, True


def _observation_payload(
    request: CuratorCoherenceRequest,
    contract: WorktreeContract,
    observation: CuratorCoherenceObservation,
    view: _ObservationView,
) -> dict[str, object]:
    """Answer one observed (not validated) state with the state, the counts and what blocks.

    MIK-R110 rule 3: no candidate list, no pair identity, no trees, no intent, no attestation
    bytes in the answer. The publish inputs live in the file ``prepare`` writes; a caller
    that needs them prepares first.
    """

    paths = curator_coherence_paths(contract)
    candidates = observation.source_candidates
    return _success(
        request,
        contract,
        state=view.state,
        summary=view.summary,
        canonicalPath=paths.canonical.as_posix(),
        candidateCount=len(candidates),
        candidatesByKind=candidates_by_kind(candidates),
        **(
            {"currentnessStatus": view.currentness_status}
            if view.currentness_status is not None
            else {}
        ),
        **({"nextAction": view.next_action} if view.next_action is not None else {}),
    )


def _validated_payload(
    request: CuratorCoherenceRequest,
    contract: WorktreeContract,
    validated: ValidatedCuratorCoherenceGeneration,
    *,
    state: str,
    judgments_file_sha256: str | None = None,
) -> dict[str, object]:
    """Answer one validated authority with the state, the counts and the record locations.

    MIK-R110 rule 3: the outcome, the count of published judgments (and of bound
    assessments), and the record locations. The recorded lists stay in the generation
    record and report the answer names; a refusal names which expectation no longer holds
    through the refusal fields instead.
    """

    record = validated.record
    return _success(
        request,
        contract,
        state=state,
        summary="The sole live structured curator-coherence authority is exact and current.",
        canonicalPath=curator_coherence_paths(contract).canonical.as_posix(),
        recordPath=validated.record_path.as_posix(),
        reportPath=validated.report_path.as_posix(),
        candidateCount=len(record.sourceCandidates),
        publishedJudgmentCount=len(record.judgments),
        assessmentCount=len(record.assessments),
        recordDigest=validated.record_digest,
        reportDigest=record.reportSha256,
        **({"closeoutReady": True} if state in ("valid", "current") else {}),
        **(
            {"judgmentsFileSha256": judgments_file_sha256}
            if judgments_file_sha256 is not None
            else {}
        ),
    )


def _success(
    request: CuratorCoherenceRequest,
    contract: WorktreeContract,
    *,
    state: str,
    summary: str,
    **extra: object,
) -> dict[str, object]:
    return {
        "ok": True,
        "operation": "curator_coherence",
        "action": request.action,
        "state": state,
        "summary": summary,
        "contractPath": contract.contract_path.as_posix(),
        **extra,
    }


def _task_relative(contract: WorktreeContract, path: Path) -> str:
    return path.resolve(strict=False).relative_to(contract.task_root.resolve()).as_posix()


def _write_fsynced(path: Path, payload: bytes) -> None:
    with path.open("xb") as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())


def _json_bytes(payload: object) -> bytes:
    return canonical_json_bytes(payload)


def _digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


__all__ = [
    "CoherencePublicationOutcome",
    "CoherencePublicationResult",
    "curator_coherence_action",
    "publish_curator_coherence",
]
