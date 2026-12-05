"""Live closeoutReady and expected_prepared_binding_digest tests for curator_coherence."""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from agents_remember.application.curator_coherence import _domain_refusal
from agents_remember.application.memory_quality.controller import run_memory_quality_request
from agents_remember.errors import CuratorCoherenceError
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, RepositoryScope
from agents_remember.models.declared_caller import DeclaredCaller
from agents_remember.models.lifecycles.curator_coherence import (
    CuratorCoherenceAction,
    CuratorCoherenceJudgment,
    CuratorCoherenceRequest,
    CuratorCoherenceResponse,
)
from agents_remember.models.memory import MemoryQualitySyncRequest
from agents_remember.models.task_document_ref import TaskDocumentRef
from agents_remember.models.task_intent import TaskIntentIdentity
from agents_remember.models.tokens import count_response_tokens
from agents_remember.models.tools.tool_answer import bound_for
from agents_remember.models.tools.tool_registry import TOOL_RESPONSE_MODELS
from agents_remember.tasks import TaskDocument, write_task_doc
from agents_remember.tasks.document_refs import ResolvedTaskDocument
from agents_remember.worktrees.integration.closeout.curator_coherence import (
    curator_coherence_paths,
)
from agents_remember.worktrees.integration.closeout.curator_coherence_prepared import (
    CANDIDATES_FILE_NAME,
    canonical_json_bytes,
)
from agents_remember.worktrees.integration.closeout.curator_coherence_publication import (
    curator_coherence_action,
)
from agents_remember.worktrees.integration.closeout.memory_candidate_pairing import (
    accepted_closeout_memory_pair,
)
from agents_remember.worktrees.route_review import build_route_review
from agents_remember.worktrees.task_resolver import series_contract_path
from agents_remember.worktrees.worktree_contract import (
    WorktreeContract,
    load_contract,
    write_contract,
)
from curator_coherence_test_support import (
    prepared_publish_inputs,
    read_prepared_candidate_set,
    write_curator_attestation,
    write_curator_task_topology,
)
from pydantic import ValidationError
from test_worktree_support import open_external_contract_fixture

EVIDENCE_REL = "notes/reports/l2-it2-evidence.md"


def _leaf_document(contract: WorktreeContract, *, title: str | None = None) -> TaskDocument:
    slug = contract.leaf_id
    report = contract.task_root / "notes" / "reports" / f"{slug}-review.md"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("# Review\n\nPass.\n", encoding="utf-8")
    document = TaskDocument.model_validate(
        {
            "id": contract.leaf_id,
            "slug": slug,
            "title": title or slug,
            "kind": "subTask",
            "status": "inProgress",
            "repo": contract.repo_name,
            "createdAt": "2026-09-18T00:00:00+00:00",
            "seriesContractPath": series_contract_path(contract.task_root).as_posix(),
            "enclosures": [
                {"leafId": contract.leaf_id, "enclosurePath": contract.contract_path.as_posix()}
            ],
            "steps": [{"id": "S1", "title": "Ready", "status": "done"}],
        }
    )
    review = build_route_review(
        contract,
        ResolvedTaskDocument(
            ref=TaskDocumentRef(
                repository=contract.repo_name, path=f"{contract.task_name}/{slug}.json"
            ),
            path=contract.task_root / f"{slug}.json",
            document=document,
        ),
        {
            "verdict": "pass",
            "verdictRef": f"notes/reports/{slug}-review.md",
            "routes": [
                {
                    "route": slug,
                    "verdict": "pass",
                    "evidenceRef": f"notes/reports/{slug}-review.md",
                }
            ],
        },
        now=datetime.fromisoformat("2026-09-18T00:00:00+00:00"),
    )
    return document.model_copy(update={"routeReview": review})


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


def _run_mqc_sync(contract: WorktreeContract, root: Path) -> dict[str, Any]:
    configured, scoped = _configs(contract, root)
    mqc_req = MemoryQualitySyncRequest(
        mode="sync", repo_id=contract.repo_name, contract_path=contract.contract_path.as_posix()
    )
    with patch(
        "agents_remember.worktrees.integration.configured_contract_authority.load_config",
        return_value=configured,
    ):
        return run_memory_quality_request(scoped, mqc_req)


def _leaf_enclosure(tmp_path: Path) -> tuple[WorktreeContract, TaskDocumentRef]:
    contract = open_external_contract_fixture(tmp_path)
    sprint = write_curator_task_topology(contract)
    write_task_doc(contract.task_root, _leaf_document(contract))
    assert contract.memory_worktree is not None
    (contract.memory_worktree / "onboarding").mkdir(parents=True, exist_ok=True)
    evidence = contract.task_root / EVIDENCE_REL
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_text("# Evidence\n\nVerified.\n", encoding="utf-8")
    return contract, sprint


def _candidates(count: int) -> list[dict[str, str]]:
    kinds = ("source-change", "new-card", "removed-anchor")
    return [
        {
            "sourceFile": f"pkg/mod_{idx}.py",
            "onboardingFile": f"onboarding/pkg/mod_{idx}.py.md",
            "classification": kinds[idx % len(kinds)],
        }
        for idx in range(count)
    ]


def _judgments_for(candidates: list[dict[str, Any]]) -> list[CuratorCoherenceJudgment]:
    return [
        CuratorCoherenceJudgment(
            sourceFile=str(item["sourceFile"]),
            onboardingFile=str(item["onboardingFile"]),
            classification=str(item["classification"]),
            disposition="reconciled",
            rationale="Explicit judgment reconciled against live evidence.",
            evidenceRef=f"task:{EVIDENCE_REL}",
        )
        for item in candidates
    ]


def _caller(sprint: TaskDocumentRef) -> DeclaredCaller:
    return DeclaredCaller(role="architect", task_document_ref=sprint)


def _digest_publish_request(
    contract: WorktreeContract,
    sprint: TaskDocumentRef,
    binding_digest: str,
    *,
    judgments: list[CuratorCoherenceJudgment] | None = None,
    attempt: str = "A001",
    **extra: Any,
) -> CuratorCoherenceRequest:
    kwargs: dict[str, Any] = {
        "action": "publish",
        "contract_path": contract.contract_path.as_posix(),
        "semantic_requirement_revision": "L2-IT2@v1",
        "delivery_attempt": attempt,
        "expected_prepared_binding_digest": binding_digest,
        "caller": _caller(sprint),
        **extra,
    }
    if judgments is not None:
        kwargs["judgments"] = judgments
    return CuratorCoherenceRequest(**kwargs)


def _git_head(repo: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


def _action(contract: WorktreeContract, action: CuratorCoherenceAction) -> dict[str, object]:
    return curator_coherence_action(
        contract,
        CuratorCoherenceRequest(action=action, contract_path=contract.contract_path.as_posix()),
    )


def _validate_wire(payload: dict[str, object]) -> dict[str, Any]:
    validated = TOOL_RESPONSE_MODELS["curator_coherence"].model_validate(dict(payload))
    assert count_response_tokens(payload) <= bound_for("curator_coherence")
    return validated.to_payload()


# ---------------------------------------------------------------------------
# Live closeoutReady: True strictly on live validated/current states
# ---------------------------------------------------------------------------


def test_mqc_once_then_prepare_publish_validate_sets_closeout_ready_and_passes_closeout_gate(
    tmp_path: Path,
) -> None:
    """MQC #1 -> prepare -> publish -> validate returns closeoutReady=True with 0 MQC #2 calls."""

    contract, sprint = _leaf_enclosure(tmp_path)
    mqc_first = _run_mqc_sync(contract, tmp_path)
    assert mqc_first["qualityChecklistStatus"] == "ready-for-closeout", mqc_first
    assert mqc_first["checklistStatus"] == "coherence-required", mqc_first
    assert mqc_first["closeoutReady"] is False

    prepared = _action(contract, "prepare")
    _validate_wire(prepared)
    assert prepared["state"] == "prepared" and "closeoutReady" not in prepared
    binding_digest = str(prepared["preparedBindingDigest"])
    envelope = read_prepared_candidate_set(prepared)
    assert envelope["preparedBindingDigest"] == binding_digest
    expected_binding = hashlib.sha256(
        canonical_json_bytes(
            {"expected": envelope["expected"], "candidates": envelope["candidates"]}
        )
    ).hexdigest()
    assert binding_digest == expected_binding
    assert binding_digest in Path(str(prepared["candidatesRenderingPath"])).read_text(
        encoding="utf-8"
    )

    published = curator_coherence_action(
        contract, _digest_publish_request(contract, sprint, binding_digest, judgments=[])
    )
    assert published["state"] == "published" and "closeoutReady" not in published

    validated = _action(contract, "validate")
    wire = _validate_wire(validated)
    assert wire["state"] == "valid" and wire["closeoutReady"] is True

    status_wire = _validate_wire(_action(contract, "status"))
    assert status_wire["state"] == "current" and status_wire["closeoutReady"] is True

    evidence = accepted_closeout_memory_pair(contract)
    assert evidence.coherence_record_digest == validated["recordDigest"]


@pytest.mark.parametrize("mutated_side", ["code", "memory"])
def test_post_validate_mutation_fails_both_validate_and_closeout_gate_closed(
    tmp_path: Path, mutated_side: str
) -> None:
    """Mutating a code OR memory file after validate fails closed on both validate and closeout."""

    contract, sprint = _leaf_enclosure(tmp_path)
    write_curator_attestation(contract, source_candidates=[])
    prepared = _action(contract, "prepare")
    curator_coherence_action(
        contract,
        _digest_publish_request(
            contract, sprint, str(prepared["preparedBindingDigest"]), judgments=[]
        ),
    )
    validate_req = CuratorCoherenceRequest(
        action="validate", contract_path=contract.contract_path.as_posix()
    )
    before = curator_coherence_action(contract, validate_req)
    assert before["state"] == "valid" and before["closeoutReady"] is True

    if mutated_side == "code":
        (contract.code_worktree / "mutated_after_validate.py").write_text(
            "VALUE = 42\n", encoding="utf-8"
        )
    else:
        assert contract.memory_worktree is not None
        (contract.memory_worktree / "onboarding" / "mutated_after_validate.md").write_text(
            "# Mutated\n", encoding="utf-8"
        )

    with pytest.raises(CuratorCoherenceError) as caught:
        curator_coherence_action(contract, validate_req)
    refusal = _domain_refusal(validate_req, caught.value)
    assert refusal["ok"] is False and refusal["state"] == "refused"
    assert "closeoutReady" not in refusal
    _validate_wire(refusal)

    status = _action(contract, "status")
    assert status["state"] != "current" and "closeoutReady" not in status

    with pytest.raises(CuratorCoherenceError):
        accepted_closeout_memory_pair(contract)


def test_non_valid_states_never_emit_closeout_ready_true(tmp_path: Path) -> None:
    """Every non-valid state omits closeoutReady and the wire model forbids closeoutReady=True."""

    contract, sprint = _leaf_enclosure(tmp_path)
    contract_str = contract.contract_path.as_posix()

    not_ready = _action(contract, "status")
    assert not_ready["state"] == "source-not-ready" and "closeoutReady" not in not_ready

    write_curator_attestation(contract, source_candidates=[])
    absent = _action(contract, "status")
    assert absent["state"] == "absent" and "closeoutReady" not in absent

    prepared = _action(contract, "prepare")
    assert prepared["state"] == "prepared" and "closeoutReady" not in prepared

    req = _digest_publish_request(
        contract, sprint, str(prepared["preparedBindingDigest"]), judgments=[]
    )
    published = curator_coherence_action(contract, req)
    assert published["state"] == "published" and "closeoutReady" not in published

    replayed = curator_coherence_action(contract, req)
    assert replayed["state"] == "already-current" and "closeoutReady" not in replayed

    write_curator_attestation(contract, source_candidates=_candidates(1))
    stale = _action(contract, "status")
    assert stale["state"] == "stale" and "closeoutReady" not in stale

    assert contract.memory_worktree is not None
    closed = replace(
        contract,
        closeout_status="completed",
        code_commit=_git_head(contract.code_worktree),
        memory_content_commit=_git_head(contract.memory_worktree),
    )
    write_contract(closed.contract_path, closed)
    closed_answer = _action(load_contract(closed.contract_path), "validate")
    assert closed_answer["state"] == "closed-out" and "closeoutReady" not in closed_answer

    for bad_state in (
        "closed-out",
        "absent",
        "stale",
        "source-not-ready",
        "prepared",
        "published",
        "already-current",
    ):
        with pytest.raises(ValidationError):
            CuratorCoherenceResponse(
                ok=True,
                action="status",
                state=bad_state,
                summary="guard probe",
                contractPath=contract_str,
                closeoutReady=True,
            )
    with pytest.raises(ValidationError):
        CuratorCoherenceResponse(
            ok=False,
            action="validate",
            state="refused",
            summary="guard probe",
            contractPath=contract_str,
            status="curator-coherence-stale",
            detail="stale",
            closeoutReady=True,
        )


# ---------------------------------------------------------------------------
# expected_prepared_binding_digest happy paths & backward compatibility
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("candidate_count", [0, 3], ids=["zero-candidates", "multi-candidate"])
def test_digest_publish_happy_path_and_six_header_replay_parity(
    tmp_path: Path, candidate_count: int
) -> None:
    """Digest-bound publish works on 0- and multi-candidate leaves and matches 6-header records."""

    contract, sprint = _leaf_enclosure(tmp_path)
    candidates = _candidates(candidate_count)
    write_curator_attestation(contract, source_candidates=candidates)
    prepared = _action(contract, "prepare")
    binding_digest = str(prepared["preparedBindingDigest"])
    judgments = _judgments_for(candidates)

    if candidate_count > 0:
        with pytest.raises(CuratorCoherenceError):
            curator_coherence_action(
                contract, _digest_publish_request(contract, sprint, binding_digest, judgments=[])
            )

    published = curator_coherence_action(
        contract, _digest_publish_request(contract, sprint, binding_digest, judgments=judgments)
    )
    assert published["state"] == "published"
    assert published["publishedJudgmentCount"] == candidate_count
    assert "closeoutReady" not in published

    legacy_replay = curator_coherence_action(
        contract,
        CuratorCoherenceRequest(
            action="publish",
            contract_path=contract.contract_path.as_posix(),
            semantic_requirement_revision="L2-IT2@v1",
            delivery_attempt="A001",
            judgments=judgments,
            caller=_caller(sprint),
            **prepared_publish_inputs(prepared),
        ),
    )
    assert legacy_replay["state"] == "already-current"
    assert legacy_replay["recordDigest"] == published["recordDigest"]

    validated = _action(contract, "validate")
    assert validated["state"] == "valid" and validated["closeoutReady"] is True


def test_digest_publish_works_with_judgments_file_and_rejects_dual_source(tmp_path: Path) -> None:
    """expected_prepared_binding_digest composes with judgments_file and keeps dual-source refusal."""

    contract, sprint = _leaf_enclosure(tmp_path)
    candidates = _candidates(2)
    write_curator_attestation(contract, source_candidates=candidates)
    prepared = _action(contract, "prepare")
    binding_digest = str(prepared["preparedBindingDigest"])
    judgments_path = tmp_path / "judgments.json"
    judgments_path.write_text(
        json.dumps(
            {
                "judgments": [j.model_dump(mode="json") for j in _judgments_for(candidates)],
                "review_assessments": [],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(CuratorCoherenceError) as dual_refused:
        curator_coherence_action(
            contract,
            _digest_publish_request(
                contract,
                sprint,
                binding_digest,
                judgments=[],
                judgments_file=judgments_path.as_posix(),
            ),
        )
    assert dual_refused.value.status == "curator-coherence-input-both-inline-and-file"

    published = curator_coherence_action(
        contract,
        _digest_publish_request(
            contract, sprint, binding_digest, judgments_file=judgments_path.as_posix()
        ),
    )
    assert published["state"] == "published" and published["publishedJudgmentCount"] == 2
    assert (
        published["judgmentsFileSha256"] == hashlib.sha256(judgments_path.read_bytes()).hexdigest()
    )


def test_six_header_backward_compatibility_and_model_validation_rules(tmp_path: Path) -> None:
    """Explicit 6-header publish stays intact; digest is forbidden on non-publish actions."""

    contract, sprint = _leaf_enclosure(tmp_path)
    contract_str = contract.contract_path.as_posix()
    write_curator_attestation(contract, source_candidates=[])
    prepared = _action(contract, "prepare")
    binding_digest = str(prepared["preparedBindingDigest"])

    for action in ("status", "prepare", "validate"):
        with pytest.raises(ValidationError) as exc:
            CuratorCoherenceRequest.model_validate(
                {
                    "action": action,
                    "contract_path": contract_str,
                    "expected_prepared_binding_digest": binding_digest,
                }
            )
        msg = exc.value.errors()[0]["msg"]
        assert "status/prepare/validate forbid publication-only fields" in msg
        assert "expected_prepared_binding_digest" in msg

    for omitted in ("semantic_requirement_revision", "delivery_attempt", "caller"):
        base: dict[str, Any] = {
            "action": "publish",
            "contract_path": contract_str,
            "semantic_requirement_revision": "L2-IT2@v1",
            "delivery_attempt": "A001",
            "expected_prepared_binding_digest": binding_digest,
            "caller": _caller(sprint),
        }
        base.pop(omitted)
        with pytest.raises(ValidationError) as exc:
            CuratorCoherenceRequest.model_validate(base)
        assert f"missing {omitted}" in exc.value.errors()[0]["msg"]

    with pytest.raises(ValidationError):
        CuratorCoherenceRequest.model_validate(
            {
                "action": "publish",
                "contract_path": contract_str,
                "semantic_requirement_revision": "L2-IT2@v1",
                "delivery_attempt": "A001",
                "expected_prepared_binding_digest": "not-64-hex",
                "caller": _caller(sprint),
            }
        )

    published = curator_coherence_action(
        contract,
        CuratorCoherenceRequest(
            action="publish",
            contract_path=contract_str,
            semantic_requirement_revision="L2-IT2@v1",
            delivery_attempt="A001",
            judgments=[],
            caller=_caller(sprint),
            **prepared_publish_inputs(prepared),
        ),
    )
    assert published["state"] == "published"


# ---------------------------------------------------------------------------
# P1 -> edit memory -> MQC -> P2 regression (identical candidates!)
#           + digest mismatch, missing/corrupt artifact, live drift, conflicts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "candidate_count", [0, 2], ids=["zero-candidates", "identical-non-empty-candidates"]
)
def test_reprepare_after_memory_edit_refuses_stale_p1_binding_digest_with_identical_candidates(
    tmp_path: Path, candidate_count: int
) -> None:
    """P1 -> edit memory -> MQC -> P2 with identical candidates refuses P1's digest fail-closed."""

    contract, sprint = _leaf_enclosure(tmp_path)
    candidates = _candidates(candidate_count)
    judgments = _judgments_for(candidates)
    if candidate_count == 0:
        assert _run_mqc_sync(contract, tmp_path)["qualityChecklistStatus"] == "ready-for-closeout"
    else:
        write_curator_attestation(contract, source_candidates=candidates)

    p1 = _action(contract, "prepare")
    p1_set_digest = str(p1["candidateSetDigest"])
    p1_binding_digest = str(p1["preparedBindingDigest"])

    # Edit memory outside onboarding/ and rerun MQC / re-attest with identical candidates, then P2.
    assert contract.memory_worktree is not None
    edited_memory = contract.memory_worktree / "system" / "edited_between_prepares.md"
    edited_memory.parent.mkdir(parents=True, exist_ok=True)
    edited_memory.write_text("# Memory edit between P1 and P2\n", encoding="utf-8")
    if candidate_count == 0:
        assert _run_mqc_sync(contract, tmp_path)["qualityChecklistStatus"] == "ready-for-closeout"
    else:
        write_curator_attestation(contract, source_candidates=candidates)

    p2 = _action(contract, "prepare")
    p2_binding_digest = str(p2["preparedBindingDigest"])
    # candidateSetDigest stayed identical, while preparedBindingDigest moved!
    assert p2["candidateSetDigest"] == p1_set_digest
    assert p2_binding_digest != p1_binding_digest

    # Stale publish using P1's preparedBindingDigest MUST refuse fail-closed.
    with pytest.raises(CuratorCoherenceError) as stale_p1:
        curator_coherence_action(
            contract,
            _digest_publish_request(contract, sprint, p1_binding_digest, judgments=judgments),
        )
    assert stale_p1.value.status == "curator-coherence-prepared-binding-digest-mismatch"
    assert stale_p1.value.next_action == "prepare"

    # Positive control: P2's preparedBindingDigest publishes and validates cleanly.
    published = curator_coherence_action(
        contract,
        _digest_publish_request(contract, sprint, p2_binding_digest, judgments=judgments),
    )
    assert published["state"] == "published"
    validated = _action(contract, "validate")
    assert validated["state"] == "valid" and validated["closeoutReady"] is True


def test_digest_mismatch_and_missing_prepared_artifact_fail_closed(tmp_path: Path) -> None:
    contract, sprint = _leaf_enclosure(tmp_path)
    write_curator_attestation(contract, source_candidates=[])
    prepared = _action(contract, "prepare")
    binding_digest = str(prepared["preparedBindingDigest"])
    wrong_digest = "0" * 64 if binding_digest != "0" * 64 else "1" * 64

    with pytest.raises(CuratorCoherenceError) as mismatch:
        curator_coherence_action(
            contract, _digest_publish_request(contract, sprint, wrong_digest, judgments=[])
        )
    assert mismatch.value.status == "curator-coherence-prepared-binding-digest-mismatch"
    assert mismatch.value.next_action == "prepare"

    (contract.worktree_group / "reports" / CANDIDATES_FILE_NAME).unlink()
    with pytest.raises(CuratorCoherenceError) as missing:
        curator_coherence_action(
            contract, _digest_publish_request(contract, sprint, binding_digest, judgments=[])
        )
    assert missing.value.status == "curator-coherence-prepared-candidates-missing"
    assert missing.value.next_action == "prepare"


def _corrupt_envelope(envelope: dict[str, Any], kind: str) -> None:
    if kind == "missing-expected-field":
        del envelope["expected"]["codeCandidateTree"]
        return
    if kind == "internal-digest-mismatch":
        envelope["candidates"] = _candidates(2)
        envelope["candidateCount"] = 2
        envelope["candidatesByKind"] = {"source-change": 1, "new-card": 1}
        return
    if kind == "tampered-expected-vs-binding":
        envelope["expected"]["memoryCandidateTree"] = "e" * 40
        return
    if kind == "invalid-task-intent":
        envelope["expected"]["taskIntent"] = {"state": "missing-intent"}
        return
    replacements: dict[str, tuple[str, Any]] = {
        "wrong-schema": ("schema", "ar-curator-coherence-candidates/v999"),
        "wrong-leaf-id": ("leafId", "OTHER-LEAF"),
        "wrong-contract-path": ("contractPath", "/other/series-contract.md"),
        "candidate-count-mismatch": ("candidateCount", 99),
        "candidates-by-kind-mismatch": ("candidatesByKind", {"source-change": 99}),
        "tampered-binding-digest": ("preparedBindingDigest", "a" * 64),
    }
    key, value = replacements[kind]
    envelope[key] = value


def _corrupt_raw_file(path: Path, tmp_path: Path, kind: str) -> None:
    if kind == "invalid-json":
        path.write_bytes(b"{not-valid-json")
    elif kind == "non-object-json":
        path.write_bytes(b"[1, 2, 3]")
    elif kind == "directory-not-file":
        path.unlink()
        path.mkdir()
    else:
        decoy = tmp_path / "decoy-candidates.json"
        decoy.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        path.unlink()
        path.symlink_to(decoy)


_RAW_CORRUPTIONS = frozenset(
    {"invalid-json", "non-object-json", "directory-not-file", "symlink-rejected"}
)


@pytest.mark.parametrize(
    "corruption",
    [
        "invalid-json",
        "non-object-json",
        "directory-not-file",
        "symlink-rejected",
        "wrong-schema",
        "wrong-leaf-id",
        "wrong-contract-path",
        "missing-expected-field",
        "invalid-task-intent",
        "internal-digest-mismatch",
        "tampered-expected-vs-binding",
        "tampered-binding-digest",
        "candidate-count-mismatch",
        "candidates-by-kind-mismatch",
    ],
)
def test_corrupt_prepared_artifact_fails_closed(tmp_path: Path, corruption: str) -> None:
    contract, sprint = _leaf_enclosure(tmp_path)
    candidates = _candidates(1)
    write_curator_attestation(contract, source_candidates=candidates)
    prepared = _action(contract, "prepare")
    binding_digest = str(prepared["preparedBindingDigest"])
    artifact_path = contract.worktree_group / "reports" / CANDIDATES_FILE_NAME

    if corruption in _RAW_CORRUPTIONS:
        _corrupt_raw_file(artifact_path, tmp_path, corruption)
    else:
        envelope = read_prepared_candidate_set(prepared)
        _corrupt_envelope(envelope, corruption)
        artifact_path.write_text(json.dumps(envelope), encoding="utf-8")

    with pytest.raises(CuratorCoherenceError) as caught:
        curator_coherence_action(
            contract,
            _digest_publish_request(
                contract, sprint, binding_digest, judgments=_judgments_for(candidates)
            ),
        )
    assert caught.value.status in {
        "curator-coherence-prepared-candidates-invalid",
        "curator-coherence-prepared-candidates-unreadable",
    }
    assert caught.value.next_action == "prepare"


def test_live_candidate_set_drift_after_prepare_fails_closed(tmp_path: Path) -> None:
    """Changing live candidates after prepare refuses even if prepared artifact is untouched."""

    contract, sprint = _leaf_enclosure(tmp_path)
    initial = _candidates(1)
    write_curator_attestation(contract, source_candidates=initial)
    prepared = _action(contract, "prepare")
    old_binding = str(prepared["preparedBindingDigest"])

    write_curator_attestation(contract, source_candidates=_candidates(2))

    with pytest.raises(CuratorCoherenceError) as caught:
        curator_coherence_action(
            contract,
            _digest_publish_request(
                contract, sprint, old_binding, judgments=_judgments_for(initial)
            ),
        )
    assert caught.value.status == "curator-coherence-candidate-set-stale"
    assert caught.value.next_action == "prepare"


def _drift_code(contract: WorktreeContract, _sprint: TaskDocumentRef, _digest: str) -> str:
    (contract.code_worktree / "drifted.py").write_text("X = 1\n", encoding="utf-8")
    write_curator_attestation(contract, source_candidates=[])
    return "curator-coherence-prepared-source-stale"


def _drift_memory(contract: WorktreeContract, _sprint: TaskDocumentRef, _digest: str) -> str:
    assert contract.memory_worktree is not None
    (contract.memory_worktree / "onboarding" / "drifted.md").write_text(
        "# Drifted\n", encoding="utf-8"
    )
    write_curator_attestation(contract, source_candidates=[])
    return "curator-coherence-prepared-source-stale"


def _drift_topology(contract: WorktreeContract, _sprint: TaskDocumentRef, _digest: str) -> str:
    master_json = json.loads((contract.task_root / "task.json").read_text(encoding="utf-8"))
    master_json["subTasks"][0]["scope"] = "expanded-topology-scope"
    write_task_doc(contract.task_root, TaskDocument.model_validate(master_json))
    return "curator-coherence-prepared-source-stale"


def _drift_intent(contract: WorktreeContract, _sprint: TaskDocumentRef, _digest: str) -> str:
    write_task_doc(contract.task_root, _leaf_document(contract, title="Changed leaf title"))
    return "curator-coherence-prepared-source-stale"


def _drift_attestation(contract: WorktreeContract, _sprint: TaskDocumentRef, _digest: str) -> str:
    write_curator_attestation(
        contract,
        report_text="# Curator Memory Quality Checklist\n\n- Status: **ready-for-closeout**\n\nUpdated.\n",
        source_candidates=[],
    )
    return "curator-coherence-prepared-source-stale"


def _drift_predecessor(contract: WorktreeContract, sprint: TaskDocumentRef, digest: str) -> str:
    other = curator_coherence_action(
        contract,
        _digest_publish_request(contract, sprint, digest, judgments=[], attempt="A001-PREDECESSOR"),
    )
    assert other["state"] == "published" and curator_coherence_paths(contract).canonical.is_file()
    return "curator-coherence-predecessor-stale"


_DRIFT_MUTATORS: dict[str, Callable[[WorktreeContract, TaskDocumentRef, str], str]] = {
    "codeCandidateTree": _drift_code,
    "memoryCandidateTree": _drift_memory,
    "taskTopologyFingerprint": _drift_topology,
    "taskIntent": _drift_intent,
    "attestationSha256": _drift_attestation,
    "predecessorAuthorityDigest": _drift_predecessor,
}


@pytest.mark.parametrize("drifted_binding", list(_DRIFT_MUTATORS))
def test_live_drift_in_each_of_the_six_bindings_after_prepare_fails_closed(
    tmp_path: Path, drifted_binding: str
) -> None:
    """Even on a 0-candidate leaf (identical candidateSetDigest), drift in ANY binding refuses."""

    contract, sprint = _leaf_enclosure(tmp_path)
    write_curator_attestation(contract, source_candidates=[])
    prepared = _action(contract, "prepare")
    binding_digest = str(prepared["preparedBindingDigest"])

    expected_status = _DRIFT_MUTATORS[drifted_binding](contract, sprint, binding_digest)

    with pytest.raises(CuratorCoherenceError) as caught:
        curator_coherence_action(
            contract,
            _digest_publish_request(contract, sprint, binding_digest, judgments=[], attempt="A002"),
        )
    assert caught.value.status == expected_status
    assert caught.value.next_action == "prepare"
    assert caught.value.expected[drifted_binding] != caught.value.observed[drifted_binding]


@pytest.mark.parametrize(
    ("header_name", "conflicting_value"),
    [
        ("expected_predecessor_digest", "f" * 64),
        ("expected_code_candidate_tree", "f" * 40),
        ("expected_memory_candidate_tree", "f" * 40),
        ("expected_task_topology_fingerprint", "f" * 64),
        ("expected_task_intent", TaskIntentIdentity(digest="f" * 64)),
        ("expected_attestation_sha256", "f" * 64),
    ],
)
def test_conflict_between_digest_and_explicit_expected_header_fails_closed(
    tmp_path: Path, header_name: str, conflicting_value: Any
) -> None:
    """Supplying expected_prepared_binding_digest plus a conflicting explicit header refuses."""

    contract, sprint = _leaf_enclosure(tmp_path)
    write_curator_attestation(contract, source_candidates=[])
    prepared = _action(contract, "prepare")
    binding_digest = str(prepared["preparedBindingDigest"])

    with pytest.raises(CuratorCoherenceError) as caught:
        curator_coherence_action(
            contract,
            _digest_publish_request(
                contract, sprint, binding_digest, judgments=[], **{header_name: conflicting_value}
            ),
        )
    assert caught.value.status == "curator-coherence-expected-header-conflict"
    assert caught.value.next_action == "prepare"

    matching = curator_coherence_action(
        contract,
        _digest_publish_request(
            contract, sprint, binding_digest, judgments=[], **prepared_publish_inputs(prepared)
        ),
    )
    assert matching["state"] == "published"

    prepared_second = _action(contract, "prepare")
    with pytest.raises(CuratorCoherenceError) as empty_conflict:
        curator_coherence_action(
            contract,
            _digest_publish_request(
                contract,
                sprint,
                str(prepared_second["preparedBindingDigest"]),
                judgments=[],
                attempt="A002",
                expected_predecessor_digest="",
            ),
        )
    assert empty_conflict.value.status == "curator-coherence-expected-header-conflict"
    assert empty_conflict.value.next_action == "prepare"
