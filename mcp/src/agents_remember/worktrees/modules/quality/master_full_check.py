"""Pre-PR / pre-integration master full-check gate, isolated Dagger producer, and push verifier (L92-R2/R3)."""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agents_remember.certification.repository_profiles import (
    load_repository_profile,
    resolve_repository_profile_selection,
)
from agents_remember.errors import AgentsRememberError
from agents_remember.kernel.agentic_settings import load_agentic_settings
from agents_remember.kernel.git_command import (
    GIT_METADATA_TIMEOUT_SECONDS,
    GitRunnerOptions,
    run_git,
)
from agents_remember.tasks import read_task_doc
from agents_remember.worktrees.integration.integration_branch_authority import (
    standalone_master_status,
)
from agents_remember.worktrees.integration.integration_branch_repository import (
    branch_worktree_owners,
    canonical_local_branch,
    memory_repository_default_branch,
    repository_default_branch,
)
from agents_remember.worktrees.integration.landing_debt.format import (
    bound_unstructured_refusal,
    rule_totals_dict,
)
from agents_remember.worktrees.integration.master_review_gate import blocked_integration_payload
from agents_remember.worktrees.knowledge_gate import (
    GateProbeError,
    LandingGateOutcome,
    converted_memory,
    landing_document_answer,
    landing_gate_verdict,
    master_document_base,
)
from agents_remember.worktrees.modules.args import WorktreeArgs
from agents_remember.worktrees.modules.git import (
    branch_commit,
    is_ancestor,
    repository_identity,
    require_git,
)
from agents_remember.worktrees.modules.guidance import status_payload
from agents_remember.worktrees.modules.models import WorktreeCommandResult
from agents_remember.worktrees.modules.quality.gate import (
    GATE_FULL,
    QualityGatePlan,
    QualityGateTarget,
    run_strict_code_quality_gate,
)
from agents_remember.worktrees.modules.quality.master_full_check_attestation import (
    MASTER_FULL_CHECK_ATTESTATION_SCHEMA,
    AttestationMode,
    MasterPairIdentity,
    ReleaseIntent,
    atomic_write_attestation,
    attestation_dir,
    outside_scratch_base,
    retain_certifying_artifacts,
    verify_master_attestation,
)
from agents_remember.worktrees.publication_admission import (
    LANDING_WORKFLOW_PULL_REQUEST,
    landing_workflow,
)
from agents_remember.worktrees.series_closeout import landed_chain_refusal
from agents_remember.worktrees.series_leaf_contracts import exact_atomic_leaf_contracts
from agents_remember.worktrees.services import LandingGateRequest
from agents_remember.worktrees.worktree_contract import (
    ContractError,
    WorktreeContract,
    load_contract,
)

MASTER_FULL_CHECK_UNCONFIGURED_CODE = "master-full-check-unconfigured"
MASTER_FULL_CHECK_NOT_ATTESTED_CODE = "master-full-check-not-attested"
MASTER_PUSH_UNATTESTED_CODE = "master-push-unattested"


class MasterFullCheckError(AgentsRememberError):
    """Typed refusal raised by master full-check resolution or isolated production."""

    def __init__(self, message: str, *, code: str = "master-full-check-failed") -> None:
        super().__init__(message)
        self.code = code


def producer_command_for(contract: WorktreeContract, intent: ReleaseIntent | None = None) -> str:
    """Canonical standalone module invocation that produces a master full-check attestation."""

    base = (
        "python -m agents_remember.cli.master_full_check "
        f"--contract {contract.contract_path.as_posix()}"
    )
    return f"{base} --intent {intent}" if intent is not None else base


def resolve_release_intent(
    contract: WorktreeContract,
    *,
    requested: ReleaseIntent | None = None,
) -> ReleaseIntent:
    """Single source of truth for ``final`` vs ``checkpoint`` across producer, preview, and hooks."""

    task_json = contract.task_root / "task.json"
    if not task_json.is_file():
        raise MasterFullCheckError(
            f"master task document is missing at {task_json.as_posix()}; cannot derive releaseIntent",
            code="master-task-document-missing",
        )
    try:
        doc = read_task_doc(task_json)
    except (OSError, ValueError) as error:
        raise MasterFullCheckError(
            f"master task document is unreadable at {task_json.as_posix()}: {error}",
            code="master-task-document-unreadable",
        ) from error
    active = [row for row in doc.subTasks if row.status != "abandoned"]
    all_completed = doc.status == "Completed" or (
        bool(active) and all(row.status == "Completed" for row in active)
    )
    derived: ReleaseIntent = "final" if all_completed else "checkpoint"
    if requested == "final" and derived != "final":
        incomplete = [f"{row.number}:{row.name}" for row in active if row.status != "Completed"]
        raise MasterFullCheckError(
            f"cannot produce releaseIntent='final' for unfinished master {contract.task_id!r}; "
            f"incomplete non-abandoned leaves remain: {', '.join(incomplete) or '(none)'}",
            code="master-not-completed",
        )
    return requested if requested is not None else derived


def active_unintegrated_leaf_enclosures(contract: WorktreeContract) -> list[str]:
    """Return active leaf enclosures under ``contract`` that are neither integrated nor terminal."""

    found: dict[str, str] = {}
    try:
        enclosures = exact_atomic_leaf_contracts(contract, require_all=False)
        for leaf in enclosures.values():
            if (
                leaf.cleanup not in {"completed", "abandoned"}
                and leaf.integration_status != "completed"
            ):
                found[leaf.contract_path.as_posix()] = leaf.leaf_id or leaf.task_name
    except Exception:
        pass
    enclosures_dir = contract.task_root / "enclosures"
    if enclosures_dir.is_dir():
        for candidate in sorted(enclosures_dir.glob("*/series-contract.md")):
            key = candidate.as_posix()
            if key in found:
                continue
            try:
                leaf = load_contract(candidate)
            except (ContractError, OSError, ValueError):
                found[key] = candidate.parent.name
                continue
            if (
                leaf.kind == "leaf"
                and leaf.cleanup not in {"completed", "abandoned"}
                and leaf.integration_status != "completed"
            ):
                found[key] = leaf.leaf_id or leaf.task_name
    return sorted(found.values())


def dirty_series_worktrees(contract: WorktreeContract) -> list[str]:
    """Return any checked-out worktrees owning the series code/memory work branches with dirty state."""

    dirty: list[str] = []
    checks: list[tuple[str, Path, str, tuple[str, ...]]] = [
        ("code", contract.code_repo_path, contract.code_work_branch, ()),
    ]
    if contract.memory_mode == "external" and contract.memory_repo_path is not None:
        checks.append(
            ("memory", contract.memory_repo_path, contract.memory_work_branch, ("memory.md",))
        )
    for side, repo, branch, ignored in checks:
        for owner in branch_worktree_owners(repo, branch):
            status = run_git(
                owner,
                ["status", "--porcelain", "--untracked-files=all"],
                GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
            )
            if status.returncode != 0:
                dirty.append(f"{side}:{owner.as_posix()} (status unreadable)")
                continue
            lines = [
                line
                for line in status.stdout.splitlines()
                if line.strip() and line[3:].strip() not in ignored
            ]
            if lines:
                dirty.append(f"{side}:{owner.as_posix()}")
    return dirty


def _rev_parse(repository: Path, rev: str) -> str | None:
    result = run_git(
        repository,
        ["rev-parse", "--verify", "--quiet", rev],
        GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
    )
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None


def resolve_master_pair(
    contract: WorktreeContract,
    *,
    release_intent: ReleaseIntent,
    repository: str | None = None,
) -> MasterPairIdentity:
    """Read-only resolution of exact local code/memory commits, trees, and bases."""

    code_commit = branch_commit(contract.code_repo_path, contract.code_work_branch)
    code_tree = require_git(contract.code_repo_path, ["rev-parse", f"{code_commit}^{{tree}}"])
    code_base = branch_commit(contract.code_repo_path, contract.code_source_branch)
    memory_commit = ""
    memory_tree = ""
    memory_base = ""
    if contract.memory_mode == "external":
        if contract.memory_repo_path is None:
            raise MasterFullCheckError(
                "external-memory series contract is missing memory.repo_path",
                code="memory-repository-missing",
            )
        memory_commit = branch_commit(contract.memory_repo_path, contract.memory_work_branch)
        memory_tree = require_git(
            contract.memory_repo_path, ["rev-parse", f"{memory_commit}^{{tree}}"]
        )
        memory_base = branch_commit(contract.memory_repo_path, contract.memory_source_branch)
    return MasterPairIdentity(
        repository=repository or contract.repo_name,
        release_intent=release_intent,
        code_commit=code_commit,
        code_tree=code_tree,
        memory_content_commit=memory_commit,
        memory_tree=memory_tree,
        code_base=code_base,
        memory_base=memory_base,
        diff_base=code_base,
    )


def _ancestry_and_remote_refusal(
    contract: WorktreeContract,
    pair: MasterPairIdentity,
) -> str | None:
    """Pure read-only local and remote-tracking source ancestry check (zero git fetch)."""

    if not is_ancestor(contract.code_repo_path, pair.code_base, pair.code_commit):
        return (
            f"code work branch {contract.code_work_branch!r} ({pair.code_commit[:12]}) is behind "
            f"source branch {contract.code_source_branch!r} ({pair.code_base[:12]}); run worktree_sync"
        )
    remote_code = _rev_parse(
        contract.code_repo_path, f"refs/remotes/origin/{contract.code_source_branch}"
    )
    if remote_code is not None and not is_ancestor(
        contract.code_repo_path, remote_code, pair.code_commit
    ):
        return (
            f"code work branch {contract.code_work_branch!r} ({pair.code_commit[:12]}) does not "
            f"contain remote-tracking origin/{contract.code_source_branch} ({remote_code[:12]}); "
            "run worktree_sync"
        )
    if contract.memory_mode == "external" and contract.memory_repo_path is not None:
        if not is_ancestor(contract.memory_repo_path, pair.memory_base, pair.memory_content_commit):
            return (
                f"memory work branch {contract.memory_work_branch!r} "
                f"({pair.memory_content_commit[:12]}) is behind source branch "
                f"{contract.memory_source_branch!r} ({pair.memory_base[:12]}); run worktree_sync"
            )
        remote_mem = _rev_parse(
            contract.memory_repo_path, f"refs/remotes/origin/{contract.memory_source_branch}"
        )
        if remote_mem is not None and not is_ancestor(
            contract.memory_repo_path, remote_mem, pair.memory_content_commit
        ):
            return (
                f"memory work branch {contract.memory_work_branch!r} "
                f"({pair.memory_content_commit[:12]}) does not contain remote-tracking "
                f"origin/{contract.memory_source_branch} ({remote_mem[:12]}); run worktree_sync"
            )
    return None


def _run_master_mik_r09(
    contract: WorktreeContract,
    pair: MasterPairIdentity,
) -> tuple[WorktreeCommandResult | None, tuple[str, ...]]:
    """Run MIK-R09 knowledge gate and landed-chain proof matching ``pair.release_intent``."""

    if contract.memory_mode != "external" or contract.memory_repo_path is None:
        return None, ()
    master_end = pair.release_intent == "final"
    outcome: LandingGateOutcome = landing_gate_verdict(
        LandingGateRequest(
            memory_repository=contract.memory_repo_path,
            memory_commit=pair.memory_content_commit,
            memory_bases=(pair.memory_base,),
            code_repository=contract.code_repo_path,
            code_commit=pair.code_commit,
            code_base=pair.code_base,
            series_contract=contract.contract_path.as_posix(),
            master_end=master_end,
            document_base=(
                master_document_base(
                    contract,
                    code_commit=pair.code_commit,
                    memory_commit=pair.memory_content_commit,
                )
                if master_end
                else None
            ),
        )
    )
    inherited = outcome.verdict.inherited_open_history if outcome.verdict is not None else ()
    refusal = outcome.combined_refusal(pair.memory_content_commit)
    verdict_is_blocker = (
        outcome.hard_refusal is None
        and outcome.verdict is not None
        and bool(outcome.verdict.findings)
    )
    if refusal is None:
        try:
            converted = converted_memory(
                contract.memory_repo_path,
                pair.memory_content_commit,
                contract.memory_base_commit,
            )
        except GateProbeError as error:
            refusal = str(error)
        else:
            if converted:
                refusal = landed_chain_refusal(
                    contract,
                    code_tip=pair.code_commit,
                    memory_tip=pair.memory_content_commit,
                    require_all=master_end,
                    checkpoint=(pair.release_intent == "checkpoint"),
                )
    if refusal is None:
        return None, inherited
    bounded, was_bounded = (
        (refusal, False) if verdict_is_blocker else bound_unstructured_refusal(refusal)
    )
    summary_line = bounded.splitlines()[0] if bounded.splitlines() else bounded
    extra: dict[str, object] = {
        "code": "knowledge-gate-refused",
        "summary": summary_line,
        "nextStep": {"summary": "Resolve the knowledge-gate findings and retry."},
        "detail": bounded,
        "releaseIntent": pair.release_intent,
    }
    if was_bounded:
        extra["fullDetail"] = refusal
    if verdict_is_blocker and outcome.verdict is not None:
        extra["findings"] = [finding.to_dict() for finding in outcome.verdict.findings]
        extra["ruleTotals"] = rule_totals_dict(
            outcome.verdict.findings, outcome.verdict.stale_documents
        )
    if inherited:
        extra["inheritedOpenHistory"] = list(inherited)
    return (
        WorktreeCommandResult(
            2,
            blocked_integration_payload(
                contract,
                "knowledge-gate-refused",
                refusal,
                persist=False,
                developer_decision_required=False,
                **extra,
            ),
        ),
        inherited,
    )


def _profile_expectation(
    contract: WorktreeContract,
    repository_id: str,
    profile_reference: Path,
) -> tuple[str, str]:
    admitted = load_repository_profile(
        repository_id,
        contract.code_repo_path,
        profile_reference,
    )
    selection = resolve_repository_profile_selection(
        admitted.canonical,
        purpose="closeout",
        mode=GATE_FULL,
    )
    return admitted.canonical.profileDigest, selection.selectionId


def _blocked_result(
    contract: WorktreeContract,
    *,
    code: str,
    summary: str,
    pair: MasterPairIdentity | None = None,
    master_full_check: dict[str, object] | None = None,
) -> WorktreeCommandResult:
    extra: dict[str, object] = {
        "code": code,
        "summary": summary,
        "detail": summary,
        "prePrPreview": True,
    }
    if pair is not None:
        extra.update(
            {
                "releaseIntent": pair.release_intent,
                "codeCommit": pair.code_commit,
                "codeTree": pair.code_tree,
                "memoryContentCommit": pair.memory_content_commit,
                "memoryTree": pair.memory_tree,
            }
        )
    if master_full_check is not None:
        extra["masterFullCheck"] = master_full_check
    return WorktreeCommandResult(
        2,
        blocked_integration_payload(
            contract,
            "blocked",
            summary,
            persist=False,
            developer_decision_required=False,
            **extra,
        ),
    )


def _without_pre_pr_flag(result: WorktreeCommandResult) -> WorktreeCommandResult:
    payload = dict(result.payload)
    payload.pop("prePrPreview", None)
    return WorktreeCommandResult(result.returncode, payload)


def should_route_standalone_pr_preview(
    contract: WorktreeContract,
    args: WorktreeArgs,
) -> bool:
    """Whether ``worktree_integrate(dry_run=True)`` should enter the pure read-only PR preview."""

    if contract.kind != "series" or not args.dry_run:
        return False
    workflow = args.landing_workflow or landing_workflow(contract)
    if workflow != LANDING_WORKFLOW_PULL_REQUEST:
        return False
    try:
        return standalone_master_status(contract) is not None
    except Exception:
        return False


def _validate_default_identities(contract: WorktreeContract) -> str | None:
    code_default = repository_default_branch(contract.code_repo_path)
    code_source = canonical_local_branch(contract.code_repo_path, contract.code_source_branch)
    if code_source != code_default:
        return (
            f"code source branch {code_source!r} does not match repository default {code_default!r}"
        )
    if contract.memory_mode == "external" and contract.memory_repo_path is not None:
        mem_default = memory_repository_default_branch(contract.memory_repo_path)
        mem_source = canonical_local_branch(
            contract.memory_repo_path, contract.memory_source_branch
        )
        if mem_source != mem_default:
            return (
                f"memory source branch {mem_source!r} does not match memory repository default "
                f"{mem_default!r}"
            )
    return None


def _pre_pr_structural_refusal(
    contract: WorktreeContract,
    args: WorktreeArgs,
) -> WorktreeCommandResult | None:
    workflow = args.landing_workflow or landing_workflow(contract)
    if workflow != LANDING_WORKFLOW_PULL_REQUEST:
        return _blocked_result(
            contract,
            code="landing-workflow-not-pull-request",
            summary=f"Pre-PR preview requires landing.workflow='pull-request', got {workflow!r}.",
        )
    default_error = _validate_default_identities(contract)
    if default_error is not None:
        return _blocked_result(
            contract,
            code="integration-target-source-mismatch",
            summary=f"Pre-PR preview refused: {default_error}.",
        )
    dirty = dirty_series_worktrees(contract)
    if dirty:
        return _blocked_result(
            contract,
            code="series-worktree-dirty",
            summary=f"Pre-PR preview refused: dirty series worktree(s): {', '.join(dirty)}.",
        )
    unintegrated = active_unintegrated_leaf_enclosures(contract)
    if unintegrated:
        return _blocked_result(
            contract,
            code="active-unintegrated-leaves",
            summary=(
                "Pre-PR preview refused: active unintegrated leaf enclosure(s) remain: "
                f"{', '.join(unintegrated)}."
            ),
        )
    return None


def _pre_pr_pair_or_refusal(
    contract: WorktreeContract, args: WorktreeArgs
) -> MasterPairIdentity | WorktreeCommandResult:
    try:
        release_intent = resolve_release_intent(contract)
        pair = resolve_master_pair(
            contract,
            release_intent=release_intent,
            repository=args.code_repository_name or contract.repo_name,
        )
    except (MasterFullCheckError, RuntimeError, ValueError) as error:
        code = error.code if isinstance(error, MasterFullCheckError) else "master-pair-unreadable"
        return _blocked_result(contract, code=code, summary=str(error))
    ancestry_error = _ancestry_and_remote_refusal(contract, pair)
    if ancestry_error is not None:
        return _blocked_result(contract, code="blocked-non-ff", summary=ancestry_error, pair=pair)
    return pair


def pre_pr_master_preview(
    contract: WorktreeContract,
    args: WorktreeArgs,
) -> WorktreeCommandResult:
    """Pure read-only pre-PR master gate for standalone ``pull-request`` series (L92-R2)."""

    structural = _pre_pr_structural_refusal(contract, args)
    if structural is not None:
        return structural
    pair = _pre_pr_pair_or_refusal(contract, args)
    if isinstance(pair, WorktreeCommandResult):
        return pair

    blocked, inherited_open = _run_master_mik_r09(contract, pair)
    if blocked is not None:
        return blocked

    settings = load_agentic_settings(contract.coordination_root, contract.code_repo_path)
    full_enabled = settings.quality_gate.master_full_check
    if not full_enabled:
        master_full_check_block: dict[str, object] = {"enabled": False, "state": "disabled"}
    else:
        full_check_result = _evaluate_full_check_attestation(contract, args, pair)
        if isinstance(full_check_result, WorktreeCommandResult):
            return full_check_result
        master_full_check_block = full_check_result

    payload: dict[str, object] = {
        "state": "would-integrate",
        **status_payload(contract),
        "prePrPreview": True,
        "releaseIntent": pair.release_intent,
        "codeCommit": pair.code_commit,
        "codeTree": pair.code_tree,
        "memoryContentCommit": pair.memory_content_commit,
        "memoryTree": pair.memory_tree,
        "knowledgeGate": {"state": "pass"},
        "masterFullCheck": master_full_check_block,
        "summary": (
            f"Pre-PR preview passed (releaseIntent={pair.release_intent}, "
            f"masterFullCheck={'passed' if full_enabled else 'disabled'})."
        ),
    }
    documents = landing_document_answer(
        contract,
        code_commit=pair.code_commit,
        memory_commit=pair.memory_content_commit,
        master_end=pair.release_intent == "final",
    )
    if documents is not None:
        payload["staleDocuments"] = documents
    if inherited_open:
        payload["inheritedOpenHistory"] = list(inherited_open)
    return WorktreeCommandResult(0, payload)


def _evaluate_full_check_attestation(
    contract: WorktreeContract,
    args: WorktreeArgs,
    pair: MasterPairIdentity,
) -> dict[str, object] | WorktreeCommandResult:
    if args.certification_profile is None:
        summary = (
            "Master full-check gate is enabled, but repositories."
            f"{pair.repository}.certificationProfile is not configured; Dagger certification "
            "is required with no host fallback."
        )
        return _blocked_result(
            contract,
            code=MASTER_FULL_CHECK_UNCONFIGURED_CODE,
            summary=summary,
            pair=pair,
            master_full_check={"enabled": True, "state": "unconfigured"},
        )
    try:
        expected_digest, expected_selection = _profile_expectation(
            contract, pair.repository, args.certification_profile
        )
    except Exception as error:
        summary = f"Master full-check certification profile failed admission: {error}"
        return _blocked_result(
            contract,
            code=MASTER_FULL_CHECK_UNCONFIGURED_CODE,
            summary=summary,
            pair=pair,
            master_full_check={"enabled": True, "state": "unconfigured"},
        )
    checked = verify_master_attestation(
        contract,
        pair,
        require_full=True,
        expected_profile_digest=expected_digest,
        expected_selection_id=expected_selection,
    )
    if not checked.valid:
        cmd = producer_command_for(contract, pair.release_intent)
        summary = (
            f"Master full-check attestation missing or mismatched ({checked.reason}) for "
            f"({pair.summary_tuple()}). Run: {cmd}"
        )
        return _blocked_result(
            contract,
            code=MASTER_FULL_CHECK_NOT_ATTESTED_CODE,
            summary=summary,
            pair=pair,
            master_full_check={
                "enabled": True,
                "state": "not-attested",
                "reason": checked.reason,
                "producerCommand": cmd,
            },
        )
    return {
        "enabled": True,
        "state": "passed",
        "attestationPath": checked.attestation_path.as_posix()
        if checked.attestation_path is not None
        else None,
        "profileDigest": expected_digest,
        "profileSelectionId": expected_selection,
    }


def _clone_isolated_code(source_repo: Path, dest_dir: Path, commit: str, base_commit: str) -> None:
    """Create a fresh isolated private Git clone checked out at exact ``commit``."""

    cloned = run_git(
        source_repo,
        ["clone", "--local", "--no-checkout", source_repo.as_posix(), dest_dir.as_posix()],
    )
    if cloned.returncode != 0:
        raise MasterFullCheckError(
            f"failed to create isolated clone from {source_repo}: {cloned.stderr.strip()}"
        )
    for oid in (commit, base_commit):
        if oid and _rev_parse(dest_dir, f"{oid}^{{commit}}") is None:
            fetched = run_git(dest_dir, ["fetch", source_repo.as_posix(), oid])
            if fetched.returncode != 0:
                raise MasterFullCheckError(
                    f"failed to fetch commit {oid} into isolated clone: {fetched.stderr.strip()}"
                )
    checked = run_git(dest_dir, ["checkout", "--detach", commit])
    if checked.returncode != 0:
        raise MasterFullCheckError(
            f"failed to checkout {commit} in isolated clone: {checked.stderr.strip()}"
        )


def _run_isolated_dagger_full_check(
    contract: WorktreeContract,
    pair: MasterPairIdentity,
    *,
    certification_profile: Path,
    memory_cap_bytes: int | None,
) -> tuple[dict[str, object], Path, str, Path | None]:
    """Run Dagger full mode in a fresh isolated clone and retain certifying artifacts before cleanup."""

    scratch_root = outside_scratch_base(contract)
    dest_att_dir = attestation_dir(contract, pair)
    temp_root = Path(tempfile.mkdtemp(prefix="ar-master-full-check-"))
    try:
        iso_code = temp_root / "code"
        iso_group = temp_root / "group"
        iso_group.mkdir(parents=True, exist_ok=True)
        _clone_isolated_code(contract.code_repo_path, iso_code, pair.code_commit, pair.code_base)
        actual_tree = require_git(iso_code, ["write-tree"])
        if actual_tree != pair.code_tree:
            raise MasterFullCheckError(
                f"isolated checkout tree {actual_tree} does not match expected {pair.code_tree}"
            )
        gate_payload = run_strict_code_quality_gate(
            QualityGateTarget(
                code_worktree=iso_code,
                worktree_group=iso_group,
                repository_id=pair.repository,
                profile_reference=certification_profile,
                purpose="closeout",
            ),
            diff_base=pair.diff_base,
            plan=QualityGatePlan(mode=GATE_FULL, memory_cap_bytes=memory_cap_bytes),
            invocation="master-full-check",
        )
        retained_manifest, manifest_sha, retained_report = retain_certifying_artifacts(
            iso_group,
            dest_att_dir,
            scratch_root=scratch_root,
        )
        return gate_payload, retained_manifest, manifest_sha, retained_report
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)


def _preflight_producer_pair(
    contract: WorktreeContract,
    *,
    repository_id: str | None,
    requested_intent: ReleaseIntent | None,
) -> MasterPairIdentity:
    if contract.kind != "series":
        raise MasterFullCheckError(
            "master full-check applies only to series contracts",
            code="contract-not-a-series",
        )
    dirty = dirty_series_worktrees(contract)
    if dirty:
        raise MasterFullCheckError(
            f"cannot attest master while series worktree(s) are dirty: {', '.join(dirty)}",
            code="series-worktree-dirty",
        )
    unintegrated = active_unintegrated_leaf_enclosures(contract)
    if unintegrated:
        raise MasterFullCheckError(
            f"cannot attest master while active unintegrated leaf enclosure(s) remain: {', '.join(unintegrated)}",
            code="active-unintegrated-leaves",
        )
    release_intent = resolve_release_intent(contract, requested=requested_intent)
    pair = resolve_master_pair(
        contract,
        release_intent=release_intent,
        repository=repository_id or contract.repo_name,
    )
    ancestry_error = _ancestry_and_remote_refusal(contract, pair)
    if ancestry_error is not None:
        raise MasterFullCheckError(ancestry_error, code="blocked-non-ff")
    blocked, _inherited = _run_master_mik_r09(contract, pair)
    if blocked is not None:
        raise MasterFullCheckError(
            str(
                blocked.payload.get("detail") or blocked.payload.get("summary") or "MIK-R09 refused"
            ),
            code="knowledge-gate-refused",
        )
    return pair


def _build_attestation_record(
    contract: WorktreeContract,
    pair: MasterPairIdentity,
    *,
    mode: AttestationMode,
    memory_cap_bytes: int | None,
    evidence: dict[str, Any],
) -> dict[str, Any]:
    return {
        "schema": MASTER_FULL_CHECK_ATTESTATION_SCHEMA,
        "verdict": "pass",
        "mode": mode,
        "repository": pair.repository,
        "contractPath": contract.contract_path.resolve().as_posix(),
        "releaseIntent": pair.release_intent,
        "codeCommit": pair.code_commit,
        "codeTree": pair.code_tree,
        "memoryContentCommit": pair.memory_content_commit,
        "memoryTree": pair.memory_tree,
        "codeBase": pair.code_base,
        "memoryBase": pair.memory_base,
        "diffBase": pair.diff_base,
        "profileDigest": evidence.get("profileDigest"),
        "profilePlanDigest": evidence.get("profilePlanDigest"),
        "profileSelectionId": evidence.get("profileSelectionId"),
        "runtimeAuthorityDigest": evidence.get("runtimeAuthorityDigest"),
        "memoryCapBytes": memory_cap_bytes,
        "retainedManifestPath": evidence.get("retainedManifestPath"),
        "retainedManifestSha256": evidence.get("retainedManifestSha256"),
        "retainedReportPath": evidence.get("retainedReportPath"),
        "createdAt": datetime.now(UTC).replace(microsecond=0).isoformat(),
    }


def produce_master_full_check(
    contract: WorktreeContract,
    *,
    repository_id: str | None = None,
    certification_profile: Path | None = None,
    requested_intent: ReleaseIntent | None = None,
) -> dict[str, Any]:
    """Execute MIK-R09 + optional isolated Dagger full check and atomically write attestation (L92-R3)."""

    pair = _preflight_producer_pair(
        contract,
        repository_id=repository_id,
        requested_intent=requested_intent,
    )
    settings = load_agentic_settings(contract.coordination_root, contract.code_repo_path)
    full_enabled = settings.quality_gate.master_full_check
    memory_cap_bytes = settings.quality_gate.memory_cap_bytes
    mode: AttestationMode = "full" if full_enabled else "mik-r09-only"
    evidence: dict[str, Any] = {}
    if full_enabled:
        if certification_profile is None:
            raise MasterFullCheckError(
                f"masterFullCheck is enabled, but repositories.{pair.repository}.certificationProfile "
                "is not configured; Dagger certification is required with zero host fallback",
                code=MASTER_FULL_CHECK_UNCONFIGURED_CODE,
            )
        gate_payload, retained_manifest, manifest_sha, retained_report = (
            _run_isolated_dagger_full_check(
                contract,
                pair,
                certification_profile=certification_profile,
                memory_cap_bytes=memory_cap_bytes,
            )
        )
        evidence = {
            "profileDigest": str(gate_payload.get("profileDigest") or "") or None,
            "profilePlanDigest": str(gate_payload.get("profilePlanDigest") or "") or None,
            "profileSelectionId": str(gate_payload.get("profileSelectionId") or "") or None,
            "runtimeAuthorityDigest": str(gate_payload.get("runtimeAuthorityDigest") or "") or None,
            "retainedManifestPath": retained_manifest.as_posix(),
            "retainedManifestSha256": manifest_sha,
            "retainedReportPath": retained_report.as_posix()
            if retained_report is not None
            else None,
        }
    record = _build_attestation_record(
        contract,
        pair,
        mode=mode,
        memory_cap_bytes=memory_cap_bytes,
        evidence=evidence,
    )
    att_file = atomic_write_attestation(contract, pair, record)
    return {
        "ok": True,
        "state": "attested",
        "attestationPath": att_file.as_posix(),
        **record,
    }


@dataclass(frozen=True)
class LocalSeriesGateInput:
    """Inputs for local closed series master full-check enforcement (L92-R2)."""

    code_commit: str
    memory_commit: str
    code_base: str
    memory_base: str
    dry_run: bool


def _produce_local_series_attestation(
    contract: WorktreeContract,
    args: WorktreeArgs,
    pair: MasterPairIdentity,
) -> tuple[WorktreeCommandResult | None, dict[str, object] | None]:
    try:
        produced = produce_master_full_check(
            contract,
            repository_id=pair.repository,
            certification_profile=args.certification_profile,
            requested_intent="final",
        )
    except (MasterFullCheckError, ContractError, OSError, RuntimeError, ValueError) as error:
        code = error.code if isinstance(error, MasterFullCheckError) else "master-full-check-failed"
        return (
            _without_pre_pr_flag(
                _blocked_result(
                    contract,
                    code=code,
                    summary=str(error),
                    pair=pair,
                    master_full_check={"enabled": True, "state": "failed"},
                )
            ),
            None,
        )
    return None, {
        "enabled": True,
        "state": "passed",
        "attestationPath": produced["attestationPath"],
        "profileDigest": produced["profileDigest"],
        "profileSelectionId": produced["profileSelectionId"],
    }


def local_series_master_full_check_gate(
    contract: WorktreeContract,
    args: WorktreeArgs,
    gate_input: LocalSeriesGateInput,
) -> tuple[WorktreeCommandResult | None, dict[str, object] | None]:
    """Enforce ``orchestration.qualityGate.masterFullCheck`` on local closed series integrations (L92-R2)."""

    if contract.kind != "series":
        return None, None
    settings = load_agentic_settings(contract.coordination_root, contract.code_repo_path)
    if not settings.quality_gate.master_full_check:
        return None, ({"enabled": False, "state": "disabled"} if gate_input.dry_run else None)

    code_tree = require_git(
        contract.code_repo_path, ["rev-parse", f"{gate_input.code_commit}^{{tree}}"]
    )
    memory_tree = (
        require_git(
            contract.memory_repo_path, ["rev-parse", f"{gate_input.memory_commit}^{{tree}}"]
        )
        if contract.memory_mode == "external"
        and contract.memory_repo_path is not None
        and gate_input.memory_commit
        else ""
    )
    pair = MasterPairIdentity(
        repository=args.code_repository_name or contract.repo_name,
        release_intent="final",
        code_commit=gate_input.code_commit,
        code_tree=code_tree,
        memory_content_commit=gate_input.memory_commit,
        memory_tree=memory_tree,
        code_base=gate_input.code_base,
        memory_base=gate_input.memory_base,
        diff_base=gate_input.code_base,
    )
    checked = _evaluate_full_check_attestation(contract, args, pair)
    if isinstance(checked, dict):
        return None, checked
    if (
        gate_input.dry_run
        or args.certification_profile is None
        or checked.payload.get("code") == MASTER_FULL_CHECK_UNCONFIGURED_CODE
    ):
        return _without_pre_pr_flag(checked), None
    return _produce_local_series_attestation(contract, args, pair)


def _find_matching_series_contract(
    repo_path: Path,
    branch: str,
    coordination_root: Path,
) -> tuple[WorktreeContract, str] | None:
    """Find a live series contract owning ``(repo_path, branch)``; leaves return ``None``."""

    tasks_dir = coordination_root / "tasks"
    if not tasks_dir.is_dir():
        return None
    target_identity = repository_identity(repo_path)
    target_branch = canonical_local_branch(repo_path, branch)
    for contract_file in sorted(tasks_dir.glob("*/*/series-contract.md")):
        if "0_archive" in contract_file.parts:
            continue
        try:
            contract = load_contract(contract_file)
        except (ContractError, OSError, ValueError):
            continue
        if contract.kind != "series" or contract.cleanup in {"completed", "abandoned"}:
            continue
        if (
            contract.code_repo_path.exists()
            and repository_identity(contract.code_repo_path) == target_identity
            and canonical_local_branch(contract.code_repo_path, contract.code_work_branch)
            == target_branch
        ):
            return contract, "code"
        if (
            contract.memory_repo_path is not None
            and contract.memory_repo_path.exists()
            and repository_identity(contract.memory_repo_path) == target_identity
            and canonical_local_branch(contract.memory_repo_path, contract.memory_work_branch)
            == target_branch
        ):
            return contract, "memory"
    return None


def _resolve_push_profile_expectation(
    contract: WorktreeContract,
    pair: MasterPairIdentity,
    certification_profiles: dict[str, Path | None] | None,
) -> tuple[str, str] | dict[str, Any]:
    profile_ref = (
        certification_profiles.get(pair.repository) if certification_profiles is not None else None
    )
    if profile_ref is None:
        return {
            "ok": False,
            "enforced": True,
            "code": MASTER_FULL_CHECK_UNCONFIGURED_CODE,
            "reason": (
                "masterFullCheck is enabled, but repositories."
                f"{pair.repository}.certificationProfile could not be resolved from MCP settings; "
                "pass --config / set AGENTS_REMEMBER_CONFIG or run runtime_install"
            ),
            "remedy": producer_command_for(contract, pair.release_intent),
        }
    try:
        return _profile_expectation(contract, pair.repository, profile_ref)
    except Exception as error:
        return {
            "ok": False,
            "enforced": True,
            "code": MASTER_FULL_CHECK_UNCONFIGURED_CODE,
            "reason": f"certification profile admission failed: {error}",
            "remedy": producer_command_for(contract, pair.release_intent),
        }


def verify_master_push_target(
    repo_path: Path,
    branch: str,
    commit_oid: str,
    *,
    coordination_root: Path,
    certification_profiles: dict[str, Path | None] | None = None,
) -> dict[str, Any]:
    """Pure read-only pre-push verifier for series master branches (leaves untouched, L92-R3)."""

    matched = _find_matching_series_contract(repo_path, branch, coordination_root)
    if matched is None:
        return {"ok": True, "enforced": False, "state": "not-a-series-master"}
    contract, pushed_side = matched
    try:
        release_intent = resolve_release_intent(contract)
        pair = resolve_master_pair(contract, release_intent=release_intent)
    except (MasterFullCheckError, RuntimeError, ValueError) as error:
        return {
            "ok": False,
            "enforced": True,
            "code": MASTER_PUSH_UNATTESTED_CODE,
            "reason": str(error),
            "remedy": producer_command_for(contract),
        }
    expected_oid = pair.code_commit if pushed_side == "code" else pair.memory_content_commit
    if commit_oid != expected_oid:
        return {
            "ok": False,
            "enforced": True,
            "code": MASTER_PUSH_UNATTESTED_CODE,
            "reason": (
                f"pushed {pushed_side} commit {commit_oid[:12]} does not match local paired "
                f"branch tip {expected_oid[:12]}; explicit refspec or stale commit push refused"
            ),
            "remedy": producer_command_for(contract, pair.release_intent),
        }
    settings = load_agentic_settings(contract.coordination_root, contract.code_repo_path)
    require_full = settings.quality_gate.master_full_check
    expected_digest: str | None = None
    expected_selection: str | None = None
    if require_full:
        resolved_profile = _resolve_push_profile_expectation(contract, pair, certification_profiles)
        if isinstance(resolved_profile, dict):
            return resolved_profile
        expected_digest, expected_selection = resolved_profile
    checked = verify_master_attestation(
        contract,
        pair,
        require_full=require_full,
        expected_profile_digest=expected_digest,
        expected_selection_id=expected_selection,
    )
    if not checked.valid:
        return {
            "ok": False,
            "enforced": True,
            "code": MASTER_PUSH_UNATTESTED_CODE,
            "releaseIntent": pair.release_intent,
            "masterFullCheck": require_full,
            "reason": checked.reason,
            "remedy": producer_command_for(contract, pair.release_intent),
        }
    return {
        "ok": True,
        "enforced": True,
        "state": "attested",
        "releaseIntent": pair.release_intent,
        "masterFullCheck": require_full,
        "attestationPath": checked.attestation_path.as_posix()
        if checked.attestation_path is not None
        else None,
    }
