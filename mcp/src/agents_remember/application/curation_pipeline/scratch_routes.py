"""Isolated scratch MQC and curator-coherence evaluation helpers for ``MemoryTransaction``."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from agents_remember.application.knowledge_gate import GateResult, evaluate_pre_review_leaf_gate
from agents_remember.application.knowledge_worklist.leaf import CandidateTrees
from agents_remember.application.memory_quality import (
    answer,
    census,
    census_base,
    controller,
    converted_base,
    knowledge_inputs,
    manifest,
)
from agents_remember.application.memory_scope import MemoryScope, MemoryScopeIdentity
from agents_remember.kernel.coordination_context.models import CoordinationContext
from agents_remember.memory_quality import (
    check,
    curator_checklist,
    dependent_flags,
    memory_census,
    memory_census_scope,
)
from agents_remember.memory_quality.integrity import (
    check_missing_onboarding,
    governing_overview_resolution,
)
from agents_remember.memory_quality.knowledge_validator.shared_parses import CallParsePool
from agents_remember.models.knowledge_files.documents import ONBOARDING_ROOT
from agents_remember.worktrees.git_worktree_manager import contract_context
from agents_remember.worktrees.modules.onboarding import entity_evidence_findings_for_candidate
from agents_remember.worktrees.worktree_contract import WorktreeContract

from .coherence_binding import (
    build_live_coherence_publish_payload,
    canonical_candidates_digest,
    check_expected_evidence_digests,
    observe_semantic_prepare_bindings,
    prepare_scratch_coherence,
    stage_scratch_coherence_publish,
    validate_scratch_coherence_binding,
    verify_live_coherence_candidates,
    verify_live_coherence_prepare,
)
from .publication_gates import (
    FlushedOpenQuestions,
    OpenQuestionFlushResult,
    PartialExternalEffects,
    StagingOpenQuestions,
    flush_staged_questions_for_coherence,
    publish_staged_open_questions,
    refresh_evidence_digests_for_written,
)
from .worktree_tx import capture_memory_tree


def _isolated_scratch_context(
    live_contract: WorktreeContract, code_root: Path, scratch_mem: Path
) -> CoordinationContext:
    return replace(
        contract_context(live_contract),
        code_repository_root=code_root,
        memory_root=scratch_mem,
        onboarding_root=scratch_mem / ONBOARDING_ROOT,
        memory_worktree=scratch_mem,
    )


def build_scratch_census(
    live_contract: WorktreeContract, scratch_mem: Path
) -> census.PreparedMemoryCensus:
    """Build a plane-derived census for ``scratch_mem`` without touching live ``reports/``."""
    live_scope = memory_census_scope.capture_memory_census_scope(
        live_contract, comparison=census_base.census_comparison(live_contract)
    )
    scratch_tree = capture_memory_tree(scratch_mem)
    mem_changes = memory_census_scope.diff_census_trees(
        scratch_mem, live_scope.memory_comparison_tree, scratch_tree
    )
    pair = live_scope.pair_identity.model_copy(
        update={
            "memoryRoot": scratch_mem.resolve().as_posix(),
            "onboardingRoot": (scratch_mem / ONBOARDING_ROOT).resolve().as_posix(),
        }
    )
    scope = replace(
        live_scope,
        pair_identity=pair,
        memory_candidate_tree=scratch_tree,
        memory_changes=mem_changes,
    )
    ctx = _isolated_scratch_context(live_contract, live_contract.code_worktree, scratch_mem)
    return census.PreparedMemoryCensus(
        scope, memory_census.build_memory_census(scope, settings=ctx.storage)
    )


def _split_actionable_style_findings(
    payload: Mapping[str, Any], onboarding_root: Path
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    style = [
        f
        for f in (payload.get("findings") or ())
        if isinstance(f, dict) and f.get("check") != check.DRIFT_CHECK_NAME
    ]
    repair, commit_owned = curator_checklist.split_commit_owned_findings(style, onboarding_root)
    checks = payload.get("checks")
    declared = [
        row
        for _, res in (sorted(checks.items()) if isinstance(checks, Mapping) else ())
        if isinstance(res, Mapping)
        for row in (res.get("closeoutOwnedFindings") or ())
    ]
    return repair, [*commit_owned, *declared]


@dataclass(frozen=True, slots=True)
class ScratchMqcContext:
    """Isolated scratch MQC execution inputs."""

    repo_id: str
    coordination_root: Path
    code_root: Path
    scratch_mem: Path
    live_contract: WorktreeContract
    scratch_contract: WorktreeContract


def _run_scratch_style_checks(
    inputs: ScratchMqcContext, ctx: CoordinationContext, shared_parses: CallParsePool
) -> dict[str, Any]:
    leaf_req = converted_base.leaf_base_request(inputs.live_contract, inputs.coordination_root)
    checks = tuple(sorted(set(check.normalize_checks(None, include_integrity=True))))
    drift = check.DriftCheckContext(
        code_repository_root=inputs.code_root,
        context=ctx,
        detail_limit=50,
        report_path=None,
        include_rows=True,
        write_report=False,
        knowledge_base=converted_base.context_check_base(inputs.code_root, ctx),
        landing_base=(None if leaf_req is None else converted_base.leaf_base_port(leaf_req)),
        dependent_scope=dependent_flags.DependentFlagScope(
            inputs.live_contract.leaf_id,
            inputs.live_contract.code_base_commit,
            inputs.coordination_root,
            inputs.repo_id,
        ),
        shared_parses=shared_parses,
    )
    return check.run_memory_quality_check(
        ctx.onboarding_root, checks=checks, drift_context=drift, include_report_only_findings=True
    )


def _collect_scratch_findings(
    inputs: ScratchMqcContext,
    ctx: CoordinationContext,
    gate: GateResult | None,
    worklist: tuple[dict[str, Any], str | None] | None,
    extra_meta: dict[str, object],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    gov = governing_overview_resolution.check_governing_overview_resolution(ctx.onboarding_root)
    findings: list[dict[str, Any]] = [row.to_dict() for row in gov.findings]
    live = inputs.live_contract
    if live.kind != "leaf" or live.memory_mode != "external":
        if gate is not None:
            findings.extend(row.to_repair_finding() for row in gate.findings)
    else:
        prep = (
            build_scratch_census(live, inputs.scratch_mem)
            if live.memory_base_commit and live.code_base_commit
            else None
        )
        ident = MemoryScopeIdentity(
            "leaf",
            inputs.scratch_contract.contract_path.as_posix(),
            inputs.code_root.resolve().as_posix(),
            ctx.onboarding_root.resolve().as_posix(),
        )
        scope = MemoryScope(
            inputs.repo_id,
            ident,
            inputs.code_root,
            ctx.onboarding_root,
            ctx,
            contract=inputs.scratch_contract,
        )
        c_paths = (
            ((), ()) if prep is None else (prep.scope.working_paths, prep.scope.committed_paths)
        )
        gate_repair, _ = controller.evaluate_leaf_onboarding_gate(
            scope, c_paths, worklist, gate, extra_meta
        )
        findings.extend(gate_repair)
        findings.extend(entity_evidence_findings_for_candidate(ctx, inputs.code_root))
        if prep is not None:
            findings.extend(knowledge_inputs.census_blocker_findings(prep))
    missing = check_missing_onboarding.check_missing_onboarding(
        code_repository_root=inputs.code_root,
        onboarding_root=ctx.onboarding_root,
        settings=ctx.storage,
        code_repository_name=ctx.code_repository_name,
    )
    return findings, list(missing.get("missing") or ())


_KEEP_MQC_KEYS = frozenset(
    {
        "ok",
        "repoId",
        "onboardingRoot",
        "routeIndexCacheBuild",
        "checklistStatus",
        "qualityChecklistStatus",
    }
)


def run_scratch_mqc(inputs: ScratchMqcContext) -> dict[str, Any]:
    """Evaluate full MQC gates on ``scratch_mem`` with parity to live MQC and zero live writes."""
    ctx = _isolated_scratch_context(inputs.live_contract, inputs.code_root, inputs.scratch_mem)
    route_indexes = knowledge_inputs.build_route_indexes(
        code_root=inputs.code_root,
        onboarding_root=ctx.onboarding_root,
        repository=ctx.code_repository_name,
        storage=ctx.storage,
    )
    shared_parses = CallParsePool()
    trees = CandidateTrees(
        code=capture_memory_tree(inputs.code_root), memory=capture_memory_tree(inputs.scratch_mem)
    )
    gate = evaluate_pre_review_leaf_gate(
        inputs.scratch_contract,
        trees,
        persist_worklist=False,
        shared_parses=shared_parses,
    )
    worklist = (dict(gate.worklist), None) if gate is not None else None
    payload = _run_scratch_style_checks(inputs, ctx, shared_parses)
    repair_findings, commit_owned = _split_actionable_style_findings(payload, ctx.onboarding_root)
    extra_meta: dict[str, object] = {}
    leaf_findings, missing_rows = _collect_scratch_findings(inputs, ctx, gate, worklist, extra_meta)
    repair_findings.extend(leaf_findings)
    stale_indexes = list(route_indexes.stale_indexes)
    actionable = len(repair_findings) + len(missing_rows) + len(stale_indexes)
    status = "ready-for-closeout" if actionable == 0 else "blocked"
    briefs = knowledge_inputs.knowledge_briefs(worklist, gate)
    if gate is not None and isinstance(wl_box := briefs.get("knowledgeWorklist"), dict):
        wl_box["items"] = list(gate.worklist.get("items") or ())
    response: dict[str, Any] = {
        **payload,
        **briefs,
        **extra_meta,
        "operation": "memory_quality_check",
        "repoId": inputs.repo_id,
        "onboardingRoot": ctx.onboarding_root.as_posix(),
        "ok": actionable == 0,
        "curatorActionableCount": actionable,
        "checklistStatus": status,
        "qualityChecklistStatus": status,
        "repairFindings": repair_findings,
        "commitOwnedFindings": commit_owned,
        "missingOnboardingRows": missing_rows,
        "staleRouteIndexes": stale_indexes,
        "routeIndexCacheBuild": route_indexes.cache_build_summary(),
    }
    ans = answer.quality_result_answer(dict(response))
    response.update({k: v for k, v in ans.items() if k not in _KEEP_MQC_KEYS})
    response["blockingCount"] = actionable
    return manifest.attach_quality_contracts(response)


__all__ = [
    "FlushedOpenQuestions",
    "OpenQuestionFlushResult",
    "PartialExternalEffects",
    "ScratchMqcContext",
    "StagingOpenQuestions",
    "build_live_coherence_publish_payload",
    "build_scratch_census",
    "canonical_candidates_digest",
    "check_expected_evidence_digests",
    "flush_staged_questions_for_coherence",
    "observe_semantic_prepare_bindings",
    "prepare_scratch_coherence",
    "publish_staged_open_questions",
    "refresh_evidence_digests_for_written",
    "run_scratch_mqc",
    "stage_scratch_coherence_publish",
    "validate_scratch_coherence_binding",
    "verify_live_coherence_candidates",
    "verify_live_coherence_prepare",
]
