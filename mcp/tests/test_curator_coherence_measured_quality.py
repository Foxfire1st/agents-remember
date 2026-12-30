"""Quality reruns preserve coherence while every measured input remains bound."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from agents_remember.application.file_briefs.moments import (
    MomentMessage,
    StartRequest,
    compose_start_message,
)
from agents_remember.application.memory_quality.controller import run_memory_quality_request
from agents_remember.application.read_files import read_ar_files_tool
from agents_remember.application.task_docs.task_doc_tools import (
    TaskDocEdit,
    TaskDocTarget,
    task_doc_tool,
)
from agents_remember.errors import CuratorCoherenceError
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, RepositoryScope
from agents_remember.memory_quality.curator_checklist import write_curator_checklist
from agents_remember.memory_quality.quality_identity import (
    measured_quality_attestation_sha256,
    measured_report_sha256,
)
from agents_remember.models.curation_pipeline.contracts import (
    CoherencePublicationOutcome,
    WriteManifest,
)
from agents_remember.models.declared_caller import DeclaredCaller
from agents_remember.models.lifecycles.curator_coherence import (
    CuratorCoherenceRequest,
    CuratorSourceCandidate,
)
from agents_remember.models.memory import MemoryQualitySyncRequest
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.worktrees.integration.closeout import (
    curator_assessment_evidence as cae_mod,
)
from agents_remember.worktrees.integration.closeout import curator_coherence as coherence
from agents_remember.worktrees.integration.closeout import (
    curator_coherence_publication as ccp_mod,
)
from agents_remember.worktrees.integration.closeout.curator_coherence_binding import (
    curator_coherence_dependencies,
)
from agents_remember.worktrees.integration.closeout.curator_coherence_publication import (
    curator_coherence_action,
    publish_curator_coherence,
)
from agents_remember.worktrees.integration.closeout.curator_coherence_render import (
    render_curator_coherence,
)
from agents_remember.worktrees.worktree_contract import WorktreeContract
from curator_coherence_test_support import write_curator_attestation
from test_curator_review_assessment_publication import (
    _publish,
    _revision,
)
from test_curator_review_assessment_publication import (
    enclosure as _enclosure_fixture,
)
from test_review_assessments import _checklist, _unresolved_summary

pytestmark = pytest.mark.integration
enclosure = _enclosure_fixture


def _configs(contract: WorktreeContract, root: Path) -> tuple[McpRuntimeConfig, McpRuntimeConfig]:
    configured = McpRuntimeConfig(
        config_path=root / "settings.json",
        coordination_root=contract.coordination_root,
        workspace_root=contract.worktree_group,
        transcript_root=contract.coordination_root / "logs" / "mcp",
        repositories={
            contract.repo_name: RepositoryScope(
                repo_id=contract.repo_name,
                path=contract.code_repo_path,
                memory_root=contract.memory_repo_path,
            )
        },
    )
    scoped = replace(
        configured,
        repositories={
            contract.repo_name: RepositoryScope(
                repo_id=contract.repo_name,
                path=contract.code_worktree,
                memory_root=contract.memory_worktree,
                contract_path=contract.contract_path,
            )
        },
    )
    return configured, scoped


@pytest.mark.parametrize("with_assessment", [False, True])
def test_publication_survives_the_next_unchanged_quality_call(
    enclosure: tuple[WorktreeContract, TaskDocumentRef], tmp_path: Path, with_assessment: bool
) -> None:
    """The actual quality entry primes and rerenders the actual publication's report."""
    contract, sprint = enclosure
    configured, scoped = _configs(contract, tmp_path)
    request = MemoryQualitySyncRequest(
        mode="sync", repo_id=contract.repo_name, contract_path=str(contract.contract_path)
    )
    with patch(
        "agents_remember.worktrees.integration.configured_contract_authority.load_config",
        return_value=configured,
    ):
        prime = run_memory_quality_request(scoped, request)
        assert prime["curatorActionableCount"] == 0
        before = coherence.observe_curator_coherence_source(contract)
        original_report = before.quality_report_path.read_text()
        published = _publish(contract, sprint, assessments=[_revision()] if with_assessment else [])
        assert published["ok"] is True, published
        coherence.require_current_curator_coherence(contract)
        checked = run_memory_quality_request(scoped, request)
        assert checked["coherenceStatus"] == "current", checked
        assert checked["closeoutReady"] is True, checked
        after = coherence.observe_curator_coherence_source(contract)
    assert before.code_candidate_tree == after.code_candidate_tree
    assert before.memory_candidate_tree == after.memory_candidate_tree
    assert before.pair_identity == after.pair_identity
    assert before.attestation.measuredReportSha256 == after.attestation.measuredReportSha256
    if with_assessment:
        report = after.quality_report_path.read_text()
        assert report != original_report
        assert "Recorded assessments: 1" in report
        assert before.attestation.reportSha256 != after.attestation.reportSha256
        assert before.attestation_sha256 != after.attestation_sha256


def test_only_the_review_block_leaves_the_measured_report(tmp_path: Path) -> None:
    report = tmp_path / "quality.md"
    checklist = _checklist(report)
    write_curator_checklist(checklist)
    original = report.read_text()
    measured = measured_report_sha256(original)
    write_curator_checklist(replace(checklist, knowledge_review=(_unresolved_summary(),)))
    assert report.read_text() != original
    assert measured_report_sha256(report.read_text()) == measured
    for changed in (
        replace(checklist, quality={"findingCount": 1}),
        replace(checklist, repair_findings=[{"message": "new finding"}]),
        replace(checklist, report_only_findings=[{"message": "new information"}]),
        replace(checklist, stale_route_indexes=["route.md"]),
        replace(checklist, missing_onboarding={"missing": [{"sourceFile": "new.py"}]}),
        replace(checklist, drift_rows=[{"source_file": "new.py"}]),
    ):
        write_curator_checklist(changed)
        assert measured_report_sha256(report.read_text()) != measured
    # User data is flattened into a table cell, never a top-level section delimiter.
    write_curator_checklist(
        replace(checklist, repair_findings=[{"message": "before\n## knowledgeReview\nafter"}])
    )
    assert "before ## knowledgeReview after" in report.read_text()
    assert measured_report_sha256(report.read_text()) != measured


@pytest.mark.parametrize(
    "field",
    ["pair_identity", "code_candidate_tree", "memory_candidate_tree", "task_topology_fingerprint"],
)
def test_each_candidate_identity_is_still_compared(
    enclosure: tuple[WorktreeContract, TaskDocumentRef], field: str
) -> None:
    contract, _ = enclosure
    observed = coherence.observe_curator_coherence_source(contract)
    if field == "pair_identity":
        moved = replace(
            observed,
            pair_identity=observed.pair_identity.model_copy(update={"contractDigest": "a" * 64}),
        )
    elif field == "code_candidate_tree":
        moved = replace(observed, code_candidate_tree="a" * 40)
    elif field == "memory_candidate_tree":
        moved = replace(observed, memory_candidate_tree="a" * 40)
    else:
        moved = replace(observed, task_topology_fingerprint="a" * 64)
    with (
        patch.object(coherence, "observe_curator_coherence_source", return_value=moved),
        pytest.raises(CuratorCoherenceError) as error,
    ):
        coherence.require_current_curator_coherence(contract)
    assert error.value.status == "curator-coherence-stale"
    assert error.value.next_action == "publish"


def test_a_changed_report_cannot_keep_its_measured_hash(
    enclosure: tuple[WorktreeContract, TaskDocumentRef],
) -> None:
    contract, _ = enclosure
    observed = coherence.observe_curator_coherence_source(contract)
    observed.quality_report_path.write_text(
        observed.quality_report_path.read_text() + "\nnew finding\n"
    )
    with pytest.raises(CuratorCoherenceError) as error:
        coherence.require_current_curator_coherence(contract)
    assert error.value.status == "curator-coherence-memory-not-ready"


def test_a_newly_attested_finding_stales_the_record(
    enclosure: tuple[WorktreeContract, TaskDocumentRef],
) -> None:
    contract, _ = enclosure
    observed = coherence.observe_curator_coherence_source(contract)
    write_curator_attestation(
        contract, report_text=observed.quality_report_path.read_text() + "\nnew finding\n"
    )
    with pytest.raises(CuratorCoherenceError) as error:
        coherence.require_current_curator_coherence(contract)
    assert error.value.status == "curator-coherence-stale"
    assert error.value.next_action == "publish"


def test_live_measured_hash_is_recomputed_from_report_bytes(
    enclosure: tuple[WorktreeContract, TaskDocumentRef],
) -> None:
    contract, _ = enclosure
    observed = coherence.observe_curator_coherence_source(contract)
    path = write_curator_attestation(
        contract, report_text=observed.quality_report_path.read_text() + "\nnew finding\n"
    )
    data = json.loads(path.read_text())
    data["measuredReportSha256"] = observed.attestation.measuredReportSha256
    path.write_text(json.dumps(data))
    with pytest.raises(CuratorCoherenceError) as error:
        coherence.require_current_curator_coherence(contract)
    assert error.value.status == "curator-coherence-memory-not-ready"


@pytest.mark.parametrize(
    "field",
    [
        "checklistStatus",
        "curatorActionableCount",
        "memoryRepairCount",
        "missingOnboardingCount",
        "staleRouteIndexCount",
        "onboardingRoot",
        "reportPath",
        "reportSha256",
        "pairIdentity",
        "dependencies",
    ],
)
def test_attestation_readiness_and_dependency_facts_still_refuse_changes(
    enclosure: tuple[WorktreeContract, TaskDocumentRef], field: str
) -> None:
    contract, _ = enclosure
    observed = coherence.observe_curator_coherence_source(contract)
    path = observed.attestation_path
    data = json.loads(path.read_text())
    if field.endswith("Count"):
        data[field] = 1
    elif field == "checklistStatus":
        data[field] = "action-required"
    elif field == "pairIdentity":
        data[field]["contractDigest"] = "a" * 64
    elif field == "dependencies":
        data[field] = None
    elif field == "reportSha256":
        data[field] = "a" * 64
    else:
        data[field] = "/different/path"
    path.write_text(json.dumps(data))
    with pytest.raises(CuratorCoherenceError) as error:
        coherence.require_current_curator_coherence(contract)
    assert error.value.next_action == "memory_quality_check"
    assert error.value.status in {
        "curator-coherence-memory-not-ready",
        "evidence-dependencies-missing",
    }


@pytest.mark.parametrize("field", ["task_intent", "task_document", "source_candidates"])
def test_task_and_candidate_collections_remain_bound(
    enclosure: tuple[WorktreeContract, TaskDocumentRef], field: str
) -> None:
    contract, _ = enclosure
    observed = coherence.observe_curator_coherence_source(contract)
    if field == "task_intent":
        moved = replace(
            observed, task_intent=observed.task_intent.model_copy(update={"digest": "a" * 64})
        )
    elif field == "task_document":
        moved = replace(
            observed,
            candidate=replace(
                observed.candidate,
                ref=TaskDocumentRef(repository=contract.repo_name, path="other/leaf.json"),
            ),
        )
    else:
        candidate = CuratorSourceCandidate(
            sourceFile="new.py",
            onboardingFile="onboarding/new.py.md",
            classification="source-change",
        )
        moved = replace(
            observed,
            attestation=observed.attestation.model_copy(
                update={"sourceChangeCandidateCount": 1, "sourceChangeCandidates": [candidate]}
            ),
        )
    with (
        patch.object(coherence, "observe_curator_coherence_source", return_value=moved),
        pytest.raises(CuratorCoherenceError) as error,
    ):
        coherence.require_current_curator_coherence(contract)
    assert error.value.next_action == "publish"


@pytest.mark.parametrize(
    "field",
    [
        "attestationSha256",
        "attestationReportSha256",
        "predecessorAuthorityDigest",
        "measuredAttestationSha256",
        "measuredReportSha256",
    ],
)
def test_each_record_dependency_is_recomputed(
    enclosure: tuple[WorktreeContract, TaskDocumentRef], field: str
) -> None:
    contract, _ = enclosure
    validated = coherence.load_curator_coherence_authority(contract)
    moved = validated.record.model_copy(update={field: "b" * 64})
    with (
        patch.object(
            coherence,
            "load_curator_coherence_authority",
            return_value=replace(validated, record=moved),
        ),
        pytest.raises(CuratorCoherenceError) as error,
    ):
        coherence.require_current_curator_coherence(contract)
    assert error.value.status == "curator-coherence-dependencies-stale"
    assert error.value.next_action == "publish"


def test_old_record_shape_is_read_but_never_current(
    enclosure: tuple[WorktreeContract, TaskDocumentRef],
) -> None:
    contract, sprint = enclosure
    validated = coherence.load_curator_coherence_authority(contract)
    old = validated.record.model_copy(
        update={"measuredAttestationSha256": None, "measuredReportSha256": None}
    )
    old = old.model_copy(update={"dependencies": curator_coherence_dependencies(old)})
    encoded = old.model_dump(mode="json")
    assert "measuredAttestationSha256" not in encoded
    assert "measuredReportSha256" not in encoded
    reread = type(old).model_validate(encoded)
    report = render_curator_coherence(reread)
    assert "topology, attestation bytes," in report
    reread = reread.model_copy(update={"reportSha256": hashlib.sha256(report.encode()).hexdigest()})
    data = reread.model_dump_json().encode()
    digest = hashlib.sha256(data).hexdigest()
    paths = coherence.curator_coherence_paths(contract)
    record_path = paths.generation_record(digest)
    report_path = paths.generation_report(digest)
    record_path.parent.mkdir(parents=True)
    record_path.write_bytes(data)
    report_path.write_text(report)
    authority = validated.authority.model_copy(
        update={
            "currentRecordDigest": digest,
            "recordPath": record_path.relative_to(contract.task_root).as_posix(),
            "reportPath": report_path.relative_to(contract.task_root).as_posix(),
            "reportSha256": reread.reportSha256,
        }
    )
    paths.canonical.write_text(authority.model_dump_json())
    retained = coherence.load_curator_coherence_authority(contract)
    assert retained.record_digest == digest
    with pytest.raises(CuratorCoherenceError) as error:
        coherence.require_current_curator_coherence(contract)
    assert error.value.status == "curator-coherence-stale"
    assert error.value.next_action == "publish"
    assert _publish(contract, sprint, assessments=[], attempt="A002")["ok"] is True
    coherence.require_current_curator_coherence(contract)
    report_path.write_text(report + "corrupt historical projection\n")
    with pytest.raises(CuratorCoherenceError) as corrupt:
        coherence.load_curator_coherence_generation(contract, digest)
    assert corrupt.value.status == "curator-coherence-projection-digest-mismatch"


def test_stored_attestation_retains_full_byte_integrity(
    enclosure: tuple[WorktreeContract, TaskDocumentRef],
) -> None:
    contract, _ = enclosure
    validated = coherence.load_curator_coherence_authority(contract)
    record = validated.record
    assert record.attestationCopyPath is not None
    path = contract.task_root / record.attestationCopyPath
    before = path.read_bytes()
    payload = json.loads(before)
    payload["reportSha256"] = "a" * 64
    path.write_text(json.dumps(payload))
    assert hashlib.sha256(path.read_bytes()).hexdigest() != record.attestationSha256
    with pytest.raises(CuratorCoherenceError) as error:
        coherence.load_curator_coherence_generation(contract, validated.record_digest)
    assert error.value.status == "curator-coherence-attestation-unreadable"


def test_validate_before_swap_preserves_live_pointer_on_failure(
    enclosure: tuple[WorktreeContract, TaskDocumentRef],
) -> None:
    """Failed candidate validation leaves an existing pointer byte-identical and an absent one absent."""

    contract, sprint = enclosure
    paths = coherence.curator_coherence_paths(contract)
    existing_bytes = paths.canonical.read_bytes()

    def _build_publish_request(attempt: str) -> CuratorCoherenceRequest:
        prepared = curator_coherence_action(
            contract,
            CuratorCoherenceRequest(
                action="prepare",
                contract_path=contract.contract_path.as_posix(),
            ),
        )
        return CuratorCoherenceRequest(
            action="publish",
            contract_path=contract.contract_path.as_posix(),
            expected_prepared_binding_digest=str(prepared["preparedBindingDigest"]),
            semantic_requirement_revision="REV-R107",
            delivery_attempt=attempt,
            judgments=[],
            review_assessments=[],
            caller=DeclaredCaller(role="architect", task_document_ref=sprint),
        )

    gate_failure = CuratorCoherenceError(
        "curator-coherence-knowledge-gate-refused",
        "simulated gate failure before swap",
        next_action="memory_quality_check",
    )

    # 1. Existing live pointer remains byte-identical when validation fails before swap.
    req_existing = _build_publish_request("A091")
    with patch.object(coherence, "_require_knowledge_gate", side_effect=gate_failure):
        failed = publish_curator_coherence(contract, req_existing)
        assert failed.outcome is CoherencePublicationOutcome.VALIDATION_FAILED
        assert paths.canonical.read_bytes() == existing_bytes
        assert paths.canonical.as_posix() not in failed.manifest.external_written
        assert len(failed.problems) == 1
        assert failed.problems[0].code == "curator-coherence-knowledge-gate-refused"
        assert failed.error is not None
        with pytest.raises(CuratorCoherenceError) as raised:
            curator_coherence_action(contract, req_existing)
        assert raised.value.status == "curator-coherence-knowledge-gate-refused"
        assert paths.canonical.read_bytes() == existing_bytes

    # 2. Absent live pointer stays absent when validation fails before swap.
    paths.canonical.unlink()
    req_absent = _build_publish_request("A092")
    with patch.object(coherence, "_require_knowledge_gate", side_effect=gate_failure):
        absent_failed = publish_curator_coherence(contract, req_absent)
        assert absent_failed.outcome is CoherencePublicationOutcome.VALIDATION_FAILED
        assert not paths.canonical.exists()
        assert paths.canonical.as_posix() not in absent_failed.manifest.external_written

    # 3. Passing publish swaps the live pointer WITHOUT calling load_curator_coherence_authority
    #    after swap (absent and existing pointers), so post-swap read errors cannot trigger
    #    VALIDATION_FAILED after modifying the live pointer. Patch ccp_mod directly (the bound
    #    import site inside curator_coherence_publication) and gate boom on paths.canonical swap.
    post_swap_boom = CuratorCoherenceError(
        "simulated-post-swap-read-failure",
        "must not re-read live pointer after swap",
        next_action="publish",
    )
    published = _publish_asserting_no_post_swap_read(contract, req_absent, paths, post_swap_boom)
    assert paths.canonical.exists()
    assert paths.canonical.as_posix() in published.manifest.external_written
    assert published.payload["state"] == "published"

    replayed = publish_curator_coherence(contract, req_absent)
    assert replayed.outcome is CoherencePublicationOutcome.ALREADY_CURRENT
    assert replayed.manifest == WriteManifest()
    assert replayed.payload["state"] == "already-current"

    _assert_coherence_manifest_accuracy_and_replay(contract, sprint, paths, post_swap_boom)


def _publish_asserting_no_post_swap_read(
    contract: WorktreeContract,
    request: CuratorCoherenceRequest,
    paths: coherence.CuratorCoherencePaths,
    post_swap_boom: CuratorCoherenceError,
) -> ccp_mod.CoherencePublicationResult:
    real_load = ccp_mod.load_curator_coherence_authority
    real_write = ccp_mod.atomic_write_text
    swapped = False

    def _guarded_load(c: WorktreeContract) -> coherence.ValidatedCuratorCoherenceGeneration:
        if swapped:
            raise post_swap_boom
        return real_load(c)

    def _track_swap(path: Path, text: str) -> None:
        nonlocal swapped
        real_write(path, text)
        if path == paths.canonical:
            swapped = True

    with (
        patch.object(ccp_mod, "atomic_write_text", side_effect=_track_swap),
        patch.object(
            ccp_mod, "load_curator_coherence_authority", side_effect=_guarded_load
        ) as pub_load_spy,
        patch.object(coherence, "load_curator_coherence_authority", side_effect=_guarded_load),
    ):
        published = publish_curator_coherence(contract, request)
        assert published.outcome is CoherencePublicationOutcome.PUBLISHED
        assert swapped is True
        if request.delivery_attempt == "A092":
            assert pub_load_spy.call_count == 0
        with pytest.raises(CuratorCoherenceError) as post_swap_err:
            ccp_mod.load_curator_coherence_authority(contract)
        assert post_swap_err.value is post_swap_boom
    return published


def _assert_coherence_manifest_accuracy_and_replay(
    contract: WorktreeContract,
    sprint: TaskDocumentRef,
    paths: coherence.CuratorCoherencePaths,
    post_swap_boom: CuratorCoherenceError,
) -> None:
    prepared = curator_coherence_action(
        contract,
        CuratorCoherenceRequest(action="prepare", contract_path=contract.contract_path.as_posix()),
    )
    req_full = CuratorCoherenceRequest(
        action="publish",
        contract_path=contract.contract_path.as_posix(),
        expected_prepared_binding_digest=str(prepared["preparedBindingDigest"]),
        semantic_requirement_revision="REV-R107-FULL",
        delivery_attempt="A093",
        judgments=[],
        review_assessments=[_revision()],
        freeze_snapshot=True,
        caller=DeclaredCaller(role="architect", task_document_ref=sprint),
    )
    before_files = {p.as_posix() for p in contract.task_root.rglob("*") if p.is_file()}
    pub_full = _publish_asserting_no_post_swap_read(contract, req_full, paths, post_swap_boom)
    assert pub_full.outcome is CoherencePublicationOutcome.PUBLISHED
    after_files = {p.as_posix() for p in contract.task_root.rglob("*") if p.is_file()}
    created_files = after_files - before_files
    assert set(pub_full.manifest.external_written) == (created_files | {paths.canonical.as_posix()})
    assert any("evidence" in p for p in pub_full.manifest.external_written)
    assert str(pub_full.payload["snapshotPath"]) in pub_full.manifest.external_written

    with (
        patch.object(cae_mod, "atomic_write_bytes", wraps=cae_mod.atomic_write_bytes) as ev_w,
        patch.object(ccp_mod, "atomic_write_text", wraps=ccp_mod.atomic_write_text) as txt_w,
    ):
        replay_full = publish_curator_coherence(contract, req_full)
    assert replay_full.outcome is CoherencePublicationOutcome.ALREADY_CURRENT
    assert replay_full.manifest == WriteManifest()
    assert ev_w.call_count == 0 and txt_w.call_count == 0

    cur_validated = coherence.load_curator_coherence_authority(contract)
    cur_rec_path = paths.generation_record(cur_validated.record_digest)
    cur_rep_path = paths.generation_report(cur_validated.record_digest)
    snap_path, snap_is_new = ccp_mod._publish_snapshot(
        contract, cur_validated.record, cur_validated.record_digest, cur_rec_path, cur_rep_path
    )
    assert snap_path.as_posix() == str(pub_full.payload["snapshotPath"])
    assert snap_is_new is False

    prepared2 = curator_coherence_action(
        contract,
        CuratorCoherenceRequest(action="prepare", contract_path=contract.contract_path.as_posix()),
    )
    req_gen_fail = CuratorCoherenceRequest(
        action="publish",
        contract_path=contract.contract_path.as_posix(),
        expected_prepared_binding_digest=str(prepared2["preparedBindingDigest"]),
        semantic_requirement_revision="REV-R107-FAIL",
        delivery_attempt="A094",
        judgments=[],
        review_assessments=[],
        caller=DeclaredCaller(role="architect", task_document_ref=sprint),
    )
    with patch.object(
        ccp_mod,
        "_publish_generation",
        side_effect=CuratorCoherenceError("simulated-gen-fail", "disk full"),
    ):
        gen_failed = publish_curator_coherence(contract, req_gen_fail)
    assert gen_failed.outcome is CoherencePublicationOutcome.VALIDATION_FAILED
    assert not any("generations" in p for p in gen_failed.manifest.external_written)


def _run_reviewer_start_actions(
    contract: WorktreeContract,
    configured: McpRuntimeConfig,
    scoped: McpRuntimeConfig,
    memory_worktree: Path,
) -> None:
    composed = compose_start_message(
        StartRequest(
            moment="review-start",
            leaf=contract.leaf_id,
            memory_root=memory_worktree,
            code_root=contract.code_worktree,
            base_commit=contract.code_base_commit,
            coordination_root=contract.coordination_root,
            limit=1000,
        )
    )
    assert isinstance(composed, MomentMessage), composed
    assert composed.file == memory_worktree / "briefs" / "_task" / "review-start.md"
    assert composed.file.is_file()
    begin = task_doc_tool(
        configured,
        TaskDocTarget(
            repo_id=contract.repo_name,
            contract_path=contract.contract_path.as_posix(),
            slug=contract.leaf_id,
        ),
        operation="begin_review",
        edit=TaskDocEdit(review={"reviewKind": "memory"}),
    )
    assert begin["ok"] is True, begin
    sample_file = next(
        path.name for path in sorted(contract.code_worktree.iterdir()) if path.is_file()
    )
    read_reply = read_ar_files_tool(
        scoped,
        repo_id=contract.repo_name,
        files=[sample_file],
        worktree_scope="leaf",
    )
    assert read_reply["ok"] is True, read_reply


def test_workflow_b_review_start_preserves_coherence_and_real_addition_stales(
    enclosure: tuple[WorktreeContract, TaskDocumentRef], tmp_path: Path
) -> None:
    """Git-ignored review-start briefs keep coherence current; real additions still stale it."""

    contract, sprint = enclosure
    assert contract.memory_worktree is not None
    memory_worktree = contract.memory_worktree
    (memory_worktree / ".gitignore").write_text(
        ".grepai/\nonboarding/**/overview.index.json\n/memory.md\n/briefs/\n",
        encoding="utf-8",
    )
    (memory_worktree / "briefs").mkdir(parents=True, exist_ok=True)
    (memory_worktree / "briefs" / "INDEX.md").write_text("# Briefs\n", encoding="utf-8")
    configured, scoped = _configs(contract, tmp_path)
    request = MemoryQualitySyncRequest(
        mode="sync", repo_id=contract.repo_name, contract_path=str(contract.contract_path)
    )
    with patch(
        "agents_remember.worktrees.integration.configured_contract_authority.load_config",
        return_value=configured,
    ):
        prime = run_memory_quality_request(scoped, request)
        assert prime["curatorActionableCount"] == 0, prime
        before = coherence.observe_curator_coherence_source(contract)
        assert "briefs/INDEX.md" not in before.quality_report_path.read_text(encoding="utf-8")
        published = _publish(contract, sprint, assessments=[])
        assert published["ok"] is True, published
        validated = curator_coherence_action(
            contract,
            CuratorCoherenceRequest(
                action="validate", contract_path=contract.contract_path.as_posix()
            ),
        )
        assert validated["ok"] is True, validated
        published_record = coherence.load_curator_coherence_authority(contract).record
        coherence.require_current_curator_coherence(contract)

        # Reviewer Workflow B start: write Git-ignored briefs/_task/review-start.md + begin_review
        # + read_ar_files without changing candidate code or memory trees.
        _run_reviewer_start_actions(contract, configured, scoped, memory_worktree)

        reviewed = run_memory_quality_request(scoped, request)
        assert reviewed["coherenceStatus"] == "current", reviewed
        assert reviewed["closeoutReady"] is True, reviewed
        after = coherence.observe_curator_coherence_source(contract)
        assert after.code_candidate_tree == before.code_candidate_tree
        assert after.memory_candidate_tree == before.memory_candidate_tree
        assert (
            after.attestation.measuredReportSha256
            == before.attestation.measuredReportSha256
            == published_record.measuredReportSha256
        )
        assert (
            measured_quality_attestation_sha256(after.attestation)
            == measured_quality_attestation_sha256(before.attestation)
            == published_record.measuredAttestationSha256
        )
        assert "briefs/_task/review-start.md" not in after.quality_report_path.read_text(
            encoding="utf-8"
        )
        coherence.require_current_curator_coherence(contract)

        # Negative control: adding a real non-ignored file still reports in addedFiles and stales
        # coherence, keeping measured quality binding intact.
        (memory_worktree / "notes").mkdir(exist_ok=True)
        (memory_worktree / "notes" / "extra.md").write_text(
            "real non-ignored addition\n", encoding="utf-8"
        )
        stale_run = run_memory_quality_request(scoped, request)
        after_extra = coherence.observe_curator_coherence_source(contract)
        assert "notes/extra.md" in after_extra.quality_report_path.read_text(encoding="utf-8")
        added_files = stale_run.get("addedFiles")
        assert isinstance(added_files, list) and any(
            row["path"] == "notes/extra.md" for row in added_files
        )
        assert (
            after_extra.attestation.measuredReportSha256 != before.attestation.measuredReportSha256
        )
        assert stale_run["coherenceStatus"] == "curator-coherence-stale", stale_run
        assert stale_run["closeoutReady"] is False, stale_run
        with pytest.raises(CuratorCoherenceError) as error:
            coherence.require_current_curator_coherence(contract)
        assert error.value.status == "curator-coherence-stale"
