"""Isolated scratch MQC and curator-coherence evaluation helpers for ``MemoryTransaction``."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agents_remember.application.knowledge_gate import GateResult, evaluate_pre_review_leaf_gate
from agents_remember.application.knowledge_worklist.leaf import CandidateTrees
from agents_remember.application.knowledge_writer.reconsideration import OpenQuestions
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
from agents_remember.errors import CuratorCoherenceError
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
from agents_remember.models.lifecycles.curator_coherence import CuratorCoherenceJudgment
from agents_remember.worktrees.git_worktree_manager import contract_context
from agents_remember.worktrees.integration.closeout import curator_coherence_paths
from agents_remember.worktrees.modules.onboarding import entity_evidence_findings_for_candidate
from agents_remember.worktrees.worktree_contract import WorktreeContract

from .config import HarnessAbort, StopReason
from .worktree_tx import ScratchCoherenceBinding, capture_memory_tree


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


def canonical_candidates_digest(candidates: Sequence[Mapping[str, Any]]) -> str:
    """Compute canonical SHA-256 digest of a coherence candidate list."""
    raw = json.dumps(list(candidates), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def prepare_scratch_coherence(
    live_contract: WorktreeContract, scratch_contract: WorktreeContract, scratch_mem: Path
) -> tuple[dict[str, Any], list[dict[str, Any]], ScratchCoherenceBinding]:
    """Compute coherence candidates for ``scratch_mem`` and bind exact code/memory/candidate IDs."""
    prepared = build_scratch_census(live_contract, scratch_mem)
    candidates = [c.model_dump(mode="json") for c in census.census_curator_candidates(prepared)]
    reports = scratch_contract.worktree_group / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    cand_path = reports / "curator-coherence-candidates.json"
    raw = (
        json.dumps({"candidates": candidates}, sort_keys=True, ensure_ascii=False, indent=2) + "\n"
    )
    cand_path.write_text(raw, encoding="utf-8")
    code_tree = capture_memory_tree(scratch_contract.code_worktree)
    mem_tree = capture_memory_tree(scratch_mem)
    digest = hashlib.sha256(f"{code_tree}:{mem_tree}:{raw}".encode()).hexdigest()
    binding = ScratchCoherenceBinding(
        digest, code_tree, mem_tree, canonical_candidates_digest(candidates)
    )
    payload = {
        "ok": True,
        "state": "prepared",
        "preparedBindingDigest": digest,
        "candidatesPath": cand_path.as_posix(),
        "candidateCount": len(candidates),
    }
    return payload, candidates, binding


def _check_binding_identity(
    binding: ScratchCoherenceBinding | None, req: Mapping[str, Any]
) -> list[dict[str, str]]:
    if binding is None:
        return [{"where": "expected_prepared_binding_digest", "message": "coherence not prepared"}]
    supplied = str(req.get("expected_prepared_binding_digest") or "").strip()
    if supplied != binding.prepared_binding_digest:
        return [{"where": "expected_prepared_binding_digest", "message": "binding digest mismatch"}]
    return []


def _check_binding_tree_drift(
    contract: WorktreeContract, binding: ScratchCoherenceBinding
) -> list[dict[str, str]]:
    problems: list[dict[str, str]] = []
    if capture_memory_tree(contract.code_worktree) != binding.code_tree:
        problems.append({"where": "binding", "message": "code tree drifted since prepare"})
    mem = contract.memory_worktree
    if mem is None or capture_memory_tree(mem) != binding.scratch_memory_tree:
        problems.append({"where": "binding", "message": "scratch memory drifted since prepare"})
    return problems


def check_expected_evidence_digests(
    contract: WorktreeContract,
    expected_ev: Any,
    ev_hashes: Mapping[str, str] | None = None,
) -> list[dict[str, str]]:
    """Verify judgment-time evidence digests against current disk bytes."""
    if not isinstance(expected_ev, Mapping):
        return []
    problems: list[dict[str, str]] = []
    checked: set[str] = set()
    if ev_hashes is not None:
        for ref, current_sha in ev_hashes.items():
            if ref in expected_ev and str(expected_ev[ref]) != current_sha:
                problems.append(
                    {
                        "where": "evidence_digests",
                        "message": f"cited evidence drifted since judgment: {ref}",
                    }
                )
            checked.add(ref)
    for raw_ref, expected_sha in expected_ev.items():
        ref = str(raw_ref)
        if ref in checked:
            continue
        try:
            ev_path = curator_coherence_paths.resolve_curator_evidence_ref(contract, ref)
            current_sha = hashlib.sha256(ev_path.read_bytes()).hexdigest()
        except (CuratorCoherenceError, OSError) as err:
            problems.append(
                {
                    "where": "evidence_digests",
                    "message": f"cited evidence drifted since judgment: {ref} ({err})",
                }
            )
            continue
        if current_sha != str(expected_sha):
            problems.append(
                {
                    "where": "evidence_digests",
                    "message": f"cited evidence drifted since judgment: {ref}",
                }
            )
    return problems


def _validate_one_judgment(
    contract: WorktreeContract, idx: int, row: Any
) -> tuple[dict[str, Any] | None, tuple[str, str] | None, dict[str, str] | None]:
    try:
        parsed = CuratorCoherenceJudgment.model_validate(row)
        ev_path = curator_coherence_paths.resolve_curator_evidence_ref(contract, parsed.evidenceRef)
        return (
            parsed.model_dump(),
            (parsed.evidenceRef, hashlib.sha256(ev_path.read_bytes()).hexdigest()),
            None,
        )
    except ValidationError as err:
        return None, None, {"where": f"judgments[{idx}]", "message": str(err)}
    except (CuratorCoherenceError, OSError) as err:
        return None, None, {"where": f"judgments[{idx}].evidenceRef", "message": str(err)}


def stage_scratch_coherence_publish(
    scratch_contract: WorktreeContract,
    expected_candidates: list[dict[str, Any]] | None,
    expected_binding: ScratchCoherenceBinding | None,
    request: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None, ScratchCoherenceBinding | None]:
    """Validate binding, judgments, and cited evidence bytes before staging publication."""
    problems = _check_binding_identity(expected_binding, request)
    if problems or expected_binding is None:
        return {"ok": False, "state": "refused", "problems": problems}, None, None
    expected_ev = request.get("expected_evidence_digests")
    drift_problems = [
        *_check_binding_tree_drift(scratch_contract, expected_binding),
        *check_expected_evidence_digests(scratch_contract, expected_ev),
    ]
    if drift_problems:
        return {"ok": False, "state": "drift", "problems": drift_problems}, None, None
    rows, seen, ev_hashes = [], set(), {}
    for idx, row in enumerate(request.get("judgments") or ()):
        doc, ev_pair, err = _validate_one_judgment(scratch_contract, idx, row)
        if err is not None or doc is None or ev_pair is None:
            problems.append(err or {"where": f"judgments[{idx}]", "message": "invalid judgment"})
            continue
        key = (doc["sourceFile"], doc["onboardingFile"], doc["classification"])
        if key in seen:
            problems.append({"where": f"judgments[{idx}]", "message": f"duplicate judgment: {key}"})
            continue
        seen.add(key)
        ev_hashes[ev_pair[0]] = ev_pair[1]
        rows.append(doc)
    if post_drift := check_expected_evidence_digests(scratch_contract, expected_ev, ev_hashes):
        return {"ok": False, "state": "drift", "problems": post_drift}, None, None
    expected = {
        (str(c["sourceFile"]), str(c["onboardingFile"]), str(c["classification"]))
        for c in (expected_candidates or ())
    }
    for label, diff in (("missing", expected - seen), ("unexpected", seen - expected)):
        if diff:
            problems.append({"where": "judgments", "message": f"{label}: {sorted(diff)[:5]}"})
    if problems:
        return {"ok": False, "state": "refused", "problems": problems}, None, None
    staged = {
        "semantic_requirement_revision": str(request.get("semantic_requirement_revision") or ""),
        "delivery_attempt": str(request.get("delivery_attempt") or "curated-attempt-1"),
        "judgments": rows,
    }
    bound = replace(expected_binding, evidence_digests=tuple(sorted(ev_hashes.items())))
    return {"ok": True, "state": "staged", "judgmentCount": len(rows)}, staged, bound


def _resolve_evidence_for_check(
    contract: WorktreeContract | None, code_root: Path | None, ref: str
) -> Path | None:
    if contract is not None:
        return curator_coherence_paths.resolve_curator_evidence_ref(contract, ref)
    ns, sep, rel = ref.partition(":")
    if not sep or ns != "code" or code_root is None or not rel:
        return None
    root = code_root.resolve()
    resolved = (root / rel).resolve(strict=False)
    if resolved.is_relative_to(root) and resolved.is_file():
        return resolved
    raise CuratorCoherenceError("curator-coherence-evidence-invalid", f"missing {ref}")


def validate_scratch_coherence_binding(
    contract: WorktreeContract | None,
    binding: ScratchCoherenceBinding,
    *,
    code_root: Path | None = None,
    check_memory_tree: str | None = None,
    check_memory_evidence: bool = True,
) -> list[str]:
    """Re-verify judged code tree, memory tree, and every cited evidence file SHA-256."""
    drift: list[str] = []
    eff_code = contract.code_worktree if contract is not None else code_root
    if eff_code is not None and capture_memory_tree(eff_code) != binding.code_tree:
        drift.append("code tree changed after coherence judgment")
    mem_wt = contract.memory_worktree if contract is not None else None
    mem_tree = check_memory_tree or (capture_memory_tree(mem_wt) if mem_wt is not None else None)
    if mem_tree is not None and mem_tree != binding.scratch_memory_tree:
        drift.append("memory tree changed after coherence judgment")
    for ref, expected_sha in binding.evidence_digests:
        if not check_memory_evidence and ref.startswith("memory:"):
            continue
        try:
            resolved = _resolve_evidence_for_check(contract, eff_code, ref)
            if resolved is None:
                drift.append(f"unresolvable evidence ref {ref}")
            elif hashlib.sha256(resolved.read_bytes()).hexdigest() != expected_sha:
                drift.append(f"cited evidence bytes changed: {ref}")
        except (CuratorCoherenceError, OSError) as err:
            drift.append(f"cited evidence invalid ({ref}): {err}")
    return drift


def verify_live_coherence_candidates(
    prep: Mapping[str, Any], binding: ScratchCoherenceBinding
) -> str | None:
    """Confirm freshly prepared live coherence candidates match the scratch-judged digest."""
    cpath = str(prep.get("candidatesPath") or "").strip()
    if not cpath or not Path(cpath).is_file():
        return "live coherence prepare produced no readable candidates file"
    try:
        loaded = json.loads(Path(cpath).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return f"live coherence candidates unreadable: {exc}"
    cands = loaded.get("candidates") if isinstance(loaded, Mapping) else None
    if not isinstance(cands, list):
        return "live coherence candidates file lacks a list"
    if canonical_candidates_digest(cands) != binding.candidates_digest:
        return "live coherence candidates diverged from scratch-judged candidates"
    return None


@dataclass(frozen=True, slots=True)
class OpenQuestionFlushResult:
    """Typed outcome of flushing staged ``openQuestions`` into the live task document."""

    keys: tuple[str, ...] = ()
    external_written: tuple[str, ...] = ()


@dataclass
class StagingOpenQuestions:
    """Scratch-safe ``OpenQuestions`` port: dry-run validates live ``task_doc`` and buffers."""

    live_port: OpenQuestions
    staged: dict[str, str]
    staged_only: bool = True
    written_paths: tuple[str, ...] = ()

    def check(self, key: str, question: str) -> str | None:
        return self.live_port.check(key, question)

    def append(self, key: str, question: str) -> str | None:
        if err := self.live_port.check(key, question):
            return err
        self.staged[key] = question
        return None

    def append_many(self, raised: list[tuple[str, str]]) -> str | None:
        for key, question in raised:
            if err := self.live_port.check(key, question):
                return err
        for key, question in raised:
            self.staged[key] = question
        return None


def refresh_evidence_digests_for_written(
    contract: WorktreeContract | None,
    binding: ScratchCoherenceBinding,
    external_written: Sequence[str],
) -> ScratchCoherenceBinding:
    """Re-hash cited ``evidence_digests`` entries whose path matches ``external_written``."""
    if contract is None or not external_written or not binding.evidence_digests:
        return binding
    written_resolved = {Path(p).resolve(strict=False) for p in external_written}
    refreshed: list[tuple[str, str]] = []
    changed = False
    for ref, sha in binding.evidence_digests:
        try:
            resolved = curator_coherence_paths.resolve_curator_evidence_ref(contract, ref).resolve(
                strict=False
            )
        except (CuratorCoherenceError, OSError):
            refreshed.append((ref, sha))
            continue
        if resolved in written_resolved:
            refreshed.append((ref, hashlib.sha256(resolved.read_bytes()).hexdigest()))
            changed = True
        else:
            refreshed.append((ref, sha))
    return replace(binding, evidence_digests=tuple(refreshed)) if changed else binding


def publish_staged_open_questions(
    staged: Mapping[str, str],
    *,
    live_port: OpenQuestions | None = None,
) -> OpenQuestionFlushResult:
    """Flush buffered scratch ``openQuestions`` into the live task document via ``task_doc``."""
    if not staged:
        return OpenQuestionFlushResult()
    if live_port is None:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            "cannot publish staged openQuestions: no live task_doc port bound",
        )
    if refusal := live_port.append_many(list(staged.items())):
        raise HarnessAbort(
            StopReason.GATE_FAILED,
            f"publish_transaction: post-promote openQuestions flush refused: {refusal}",
        )
    ext = tuple(dict.fromkeys(str(p) for p in getattr(live_port, "written_paths", ()) if p))
    return OpenQuestionFlushResult(keys=tuple(staged), external_written=ext)


def flush_staged_questions_for_coherence(tx: Any) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Flush buffered scratch ``openQuestions`` and refresh cited task evidence digests."""
    if not tx.staged_open_questions:
        return (), ()
    flush = publish_staged_open_questions(
        tx.staged_open_questions, live_port=tx.open_questions_port
    )
    if tx.staged_coherence_binding is not None and flush.external_written:
        tx.staged_coherence_binding = refresh_evidence_digests_for_written(
            tx.live_contract or tx.scratch_contract,
            tx.staged_coherence_binding,
            flush.external_written,
        )
    return flush.keys, flush.external_written


__all__ = [
    "OpenQuestionFlushResult",
    "ScratchMqcContext",
    "StagingOpenQuestions",
    "build_scratch_census",
    "canonical_candidates_digest",
    "check_expected_evidence_digests",
    "flush_staged_questions_for_coherence",
    "prepare_scratch_coherence",
    "publish_staged_open_questions",
    "refresh_evidence_digests_for_written",
    "run_scratch_mqc",
    "stage_scratch_coherence_publish",
    "validate_scratch_coherence_binding",
    "verify_live_coherence_candidates",
]
