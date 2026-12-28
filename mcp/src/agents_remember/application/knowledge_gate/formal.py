"""Gate-only formal verification enforcement for leaf closeout, direct landing, and master landing.

Uses :class:`TreeFormalGraphView` exclusively (zero SQLite), enforces ``proofRequiredTargets``
independently of claim existence, validates non-self-authorizable ``FormalException`` approvals
and bindings, and applies phase-aware Reviewer ``formalReplay`` enforcement:

* Pre-review Curator MQC (``require_reviewer_replay=False``): blocks on stale, failed, incomplete,
  missing ``proofRequiredTargets``, or unauthorized/drifted exceptions; reports missing Reviewer
  replay as non-blocking ``pending_reviewer_replay``.
* Closeout, Direct Landing, and Master Landing (``require_reviewer_replay=True``): strictly
  requires matching independent Reviewer ``formalReplay`` attestation with exact package revision,
  source closure, emitted bendtt digest, manifest ``resolutionId``, passing outcome, negative
  control, and correspondence review.
* Dedicated ``formal-*`` finding codes stay outside ``POST_LANDING_DEBT_CODES`` so formal failures
  are never staged into ``.ar-sidecars/post-landing-debt.json``.
"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from agents_remember.application.knowledge_currentness.observe import CodeTree, open_code_tree
from agents_remember.application.knowledge_gate.formal_policy import (
    FORMAL_CLAIM_FAILED,
    FORMAL_CLAIM_STALE,
    FORMAL_EXCEPTION_STALE,
    FORMAL_EXCEPTION_UNAUTHORIZED,
    FORMAL_IMPACT_INCOMPLETE,
    FORMAL_PROOF_TARGET_MISSING,
    FORMAL_REPLAY_MISMATCH,
    FORMAL_REPLAY_MISSING,
    PENDING_REVIEWER_REPLAY,
    ReplayCheckInput,
    claim_findings,
    collect_landing_attestations,
    evaluate_replay_attestations,
    formal_summary,
    git_text,
    leaf_replay_problem,
    make_formal_finding,
    proof_required_findings,
)
from agents_remember.application.verification_impact import (
    CodeBlobLookupError,
    FormalImpactOptions,
    TreeFormalGraphView,
    analyze_formal_impact,
)
from agents_remember.memory.knowledge_index import MemoryTreeError
from agents_remember.memory_quality.knowledge_validator import CallParsePool
from agents_remember.memory_quality.knowledge_validator.trees import knowledge_tree_from_git
from agents_remember.models.knowledge_files.documents import KNOWLEDGE_ROOT, RECORD_DIRECTORIES
from agents_remember.models.knowledge_files.records import (
    DecisionRecord,
    FormalClaimRecord,
    ProofPackageRecord,
)
from agents_remember.tasks.document import TaskDocument
from agents_remember.tasks.leaf_decisions import LeafDocumentUnresolved, strict_leaf_doc
from agents_remember.tasks.store import read_task_doc
from agents_remember.worktrees.services import LandingGateRequest
from agents_remember.worktrees.worktree_contract import ContractError, load_contract

if TYPE_CHECKING:
    from agents_remember.application.knowledge_gate.gate import GateFinding, GateTrees
    from agents_remember.application.knowledge_gate.predicates import GateContext
    from agents_remember.models.verification.graph import FormalImpactReport

__all__ = [
    "FORMAL_CLAIM_FAILED",
    "FORMAL_CLAIM_STALE",
    "FORMAL_EXCEPTION_STALE",
    "FORMAL_EXCEPTION_UNAUTHORIZED",
    "FORMAL_IMPACT_INCOMPLETE",
    "FORMAL_PROOF_TARGET_MISSING",
    "FORMAL_REPLAY_MISMATCH",
    "FORMAL_REPLAY_MISSING",
    "PENDING_REVIEWER_REPLAY",
    "formal_landing_gate_findings",
    "formal_leaf_gate_findings",
]

_FORMAL_DIRS: Final = (
    f"{KNOWLEDGE_ROOT}/{RECORD_DIRECTORIES['proof_package']}",
    f"{KNOWLEDGE_ROOT}/{RECORD_DIRECTORIES['formal_claim']}",
)


def _tree_has_formal_entries(repository: Path, treeish: str) -> bool | None:
    listed = git_text(repository, "ls-tree", "-r", "--name-only", treeish, "--", *_FORMAL_DIRS)
    if listed is None:
        return None
    return bool(listed.strip())


def _diff_changed_paths(
    repository: Path, base_commit: str, candidate_tree: str, *, merge: bool
) -> tuple[tuple[str, ...] | None, str | None]:
    start = base_commit
    if merge:
        merged = git_text(repository, "merge-base", base_commit, candidate_tree)
        if merged is None or not merged.strip():
            return None, f"cannot compute merge-base of {base_commit} and {candidate_tree}"
        start = merged.strip()
    changed = git_text(
        repository,
        "diff",
        "--name-only",
        "-z",
        "--no-renames",
        "--no-ext-diff",
        start,
        candidate_tree,
        "--",
    )
    if changed is None:
        return None, f"cannot list code diff between {start} and {candidate_tree}"
    return tuple(sorted({one for one in changed.split("\0") if one})), None


def _candidate_has_formal_records(context: GateContext) -> bool:
    return any(
        isinstance(indexed.record, ProofPackageRecord | FormalClaimRecord)
        for indexed in context.candidate.parsed.records.values()
    )


def _read_leaf_doc_safe(
    task_root: Path | None, owner: str | None
) -> tuple[TaskDocument | None, str | None]:
    if task_root is None or not owner:
        return None, None
    try:
        found = strict_leaf_doc(task_root, owner)
    except (LeafDocumentUnresolved, OSError, ValueError) as error:
        return None, str(error)
    return (None, None) if found is None else (found[1], None)


def _build_base_view(
    memory_repository: Path,
    bases: Sequence[str],
    *,
    shared_parses: CallParsePool | None = None,
) -> tuple[TreeFormalGraphView | None, str | None]:
    if not bases:
        return TreeFormalGraphView(files={}, records={}, invariant_anchors={}), None
    try:
        base_tree = knowledge_tree_from_git(memory_repository, bases[0], label=f"K_B {bases[0]}")
        return TreeFormalGraphView.from_tree(base_tree, shared_parses=shared_parses), None
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return None, f"cannot read base memory tree {bases[0]}: {error}"


def _series_task_docs(series_contract_path: str | None) -> tuple[list[TaskDocument], str | None]:
    if not series_contract_path:
        return [], None
    try:
        series = load_contract(Path(series_contract_path))
    except (ContractError, OSError, ValueError) as error:
        return [], f"cannot load series contract {series_contract_path}: {error}"
    task_root = series.task_root
    if not task_root.is_dir():
        return [], None
    docs: list[TaskDocument] = []
    for path in sorted(task_root.glob("*.json")):
        try:
            docs.append(read_task_doc(path))
        except (OSError, ValueError):
            continue
    return docs, None


def _required_replay_packages(
    report: FormalImpactReport, authorized_exceptions: set[str]
) -> list[str]:
    return sorted(
        {
            item.packageId
            for item in report.claims
            if not item.removedFromCandidate
            and item.needsReplay
            and item.claimId not in authorized_exceptions
            and item.status not in {"exception", "incomplete"}
        }
    )


def _load_leaf_candidate_view(
    trees: GateTrees,
    context: GateContext,
    shared_parses: CallParsePool | None,
) -> tuple[TreeFormalGraphView, str | None]:
    try:
        cand_tree = knowledge_tree_from_git(
            trees.memory_repository, trees.memory_tree, label=f"K_C {trees.memory_tree}"
        )
        return TreeFormalGraphView.from_tree(cand_tree, shared_parses=shared_parses), None
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return (
            TreeFormalGraphView.from_knowledge_side(context.candidate),
            f"cannot read candidate memory tree {trees.memory_tree}: {error}",
        )


def _leaf_changed_paths(
    trees: GateTrees, worklist: Mapping[str, Any]
) -> tuple[set[str], str | None]:
    changed_set = {
        str(one["path"])
        for one in worklist.get("changes") or ()
        if isinstance(one, Mapping) and isinstance(one.get("path"), str)
    }
    if not (trees.base_code_commit and trees.code_tree):
        return changed_set, None
    diff_paths, diff_err = _diff_changed_paths(
        trees.code_repository, trees.base_code_commit, trees.code_tree, merge=False
    )
    if diff_paths is not None:
        changed_set.update(diff_paths)
    return changed_set, diff_err


def _base_formal_probe(trees: GateTrees) -> tuple[bool, bool]:
    if not trees.validation_bases:
        return False, False
    probed = _tree_has_formal_entries(trees.memory_repository, trees.validation_bases[0])
    return (False, True) if probed is None else (probed, False)


def formal_leaf_gate_findings(
    trees: GateTrees,
    owner: str | None,
    *,
    context: GateContext,
    worklist: Mapping[str, Any],
    shared_parses: CallParsePool | None = None,
) -> tuple[list[GateFinding], list[GateFinding], dict[str, Any] | None]:
    """Evaluate formal verification gate over one leaf closeout, MQC, or direct landing."""

    leaf_doc, leaf_doc_error = _read_leaf_doc_safe(trees.task_root, owner)
    required_targets = () if leaf_doc is None else leaf_doc.proofRequiredTargets
    cand_has_formal = _candidate_has_formal_records(context)
    base_has_formal, base_probe_failed = _base_formal_probe(trees)

    if not (cand_has_formal or base_has_formal or required_targets or base_probe_failed):
        return [], [], None

    cand_view, cand_problem = _load_leaf_candidate_view(trees, context, shared_parses)
    base_view, base_problem = _build_base_view(
        trees.memory_repository, trees.validation_bases, shared_parses=shared_parses
    )
    changed_set, code_diff_problem = _leaf_changed_paths(trees, worklist)
    report = analyze_formal_impact(
        base=base_view,
        candidate=cand_view,
        changed_code_paths=changed_set,
        options=FormalImpactOptions(
            candidate_code_blobs=context.code.files,
            base_problem=base_problem,
            candidate_problem=cand_problem,
            code_diff_problem=code_diff_problem,
        ),
    )

    refusing, authorized_exceptions = claim_findings(
        report=report, cand_view=cand_view, require_task_approval=True, leaf_doc=leaf_doc
    )
    if leaf_doc_error is not None and (cand_has_formal or base_has_formal):
        refusing.append(
            make_formal_finding(
                FORMAL_IMPACT_INCOMPLETE,
                "leaf-task-document",
                f"cannot read leaf task document for formal gate checks: {leaf_doc_error}",
            )
        )

    decisions = {
        rid: indexed.record
        for rid, indexed in context.candidate.parsed.records.items()
        if isinstance(indexed.record, DecisionRecord)
    }
    scope_tokens = tuple(
        tok
        for tok in (owner, None if leaf_doc is None else leaf_doc.id, *sorted(changed_set))
        if tok
    )
    refusing.extend(
        proof_required_findings(
            targets=required_targets,
            report=report,
            decisions=decisions,
            task_docs=(leaf_doc,) if leaf_doc is not None else (),
            scope_tokens=scope_tokens,
        )
    )

    closed_history_trees = {
        history.review.tree
        for history in context.candidate.parsed.history_files.values()
        if history.closed and history.review is not None and history.review.tree
    }
    att, att_problem = leaf_replay_problem(
        leaf_doc, trees.memory_repository, trees.memory_tree, closed_history_trees
    )
    replay_refusing, replay_reports, pending_packages = evaluate_replay_attestations(
        ReplayCheckInput(
            required_packages=_required_replay_packages(report, authorized_exceptions),
            cand_view=cand_view,
            manifest_resolution_id=report.manifestResolutionId,
            attestations=(att,) if att is not None else (),
            attestation_problem=att_problem,
            require_reviewer_replay=trees.require_reviewer_replay,
        )
    )
    refusing.extend(replay_refusing)
    summary = formal_summary(report, refusing, pending_packages, authorized_exceptions)
    return refusing, replay_reports, summary


def _open_landing_code_blobs(request: LandingGateRequest) -> Mapping[str, str] | Any:
    opened_code = open_code_tree(CodeTree(request.code_repository, request.code_commit))
    if opened_code.problem is None:
        return opened_code.files
    problem = opened_code.problem

    def _failing_blob(_path: str) -> str | None:
        raise CodeBlobLookupError(problem)

    return _failing_blob


def _load_landing_candidate(
    request: LandingGateRequest,
) -> tuple[TreeFormalGraphView | None, Any, str | None]:
    try:
        pool = CallParsePool()
        cand_tree = knowledge_tree_from_git(
            request.memory_repository, request.memory_commit, label=f"K_C {request.memory_commit}"
        )
        cand_parsed = pool.parsed_tree(cand_tree)
        return TreeFormalGraphView.from_tree(cand_tree, shared_parses=pool), cand_parsed, None
    except (OSError, ValueError, MemoryTreeError, subprocess.SubprocessError) as error:
        return None, None, f"cannot read landed memory commit {request.memory_commit}: {error}"


def _landing_changed_paths(request: LandingGateRequest) -> tuple[tuple[str, ...], str | None]:
    if not request.code_base:
        return (), None
    diff_paths, err = _diff_changed_paths(
        request.code_repository,
        request.code_base,
        request.code_commit,
        merge=request.leaf_owner is None,
    )
    return (diff_paths or ()), err


def formal_landing_gate_findings(request: LandingGateRequest) -> list[GateFinding]:
    """Evaluate formal verification gate at master, checkpoint, or recorded landing (strict)."""

    cand_probe = _tree_has_formal_entries(request.memory_repository, request.memory_commit)
    base_probe = (
        _tree_has_formal_entries(request.memory_repository, request.memory_bases[0])
        if request.memory_bases
        else False
    )
    task_docs, contract_problem = _series_task_docs(request.series_contract)
    required_targets = tuple(
        dict.fromkeys(target for doc in task_docs for target in doc.proofRequiredTargets)
    )
    if (
        cand_probe is False
        and base_probe is False
        and not required_targets
        and contract_problem is None
    ):
        return []

    cand_view, cand_parsed, cand_problem = _load_landing_candidate(request)
    base_view, base_problem = _build_base_view(request.memory_repository, request.memory_bases)
    changed_paths, code_diff_problem = _landing_changed_paths(request)
    report = analyze_formal_impact(
        base=base_view,
        candidate=cand_view,
        changed_code_paths=changed_paths,
        options=FormalImpactOptions(
            candidate_code_blobs=_open_landing_code_blobs(request),
            base_problem=base_problem,
            candidate_problem=cand_problem,
            code_diff_problem=code_diff_problem,
        ),
    )

    refusing: list[GateFinding] = []
    if contract_problem is not None and (cand_probe or base_probe):
        refusing.append(
            make_formal_finding(FORMAL_IMPACT_INCOMPLETE, "series-contract", contract_problem)
        )
    if cand_view is None or cand_parsed is None:
        return [
            *refusing,
            *(
                make_formal_finding(
                    FORMAL_IMPACT_INCOMPLETE,
                    diag.input,
                    f"formal landing gate is incomplete ({diag.input}): {diag.detail}",
                )
                for diag in report.incomplete
            ),
        ]

    claim_refusing, authorized_exceptions = claim_findings(
        report=report, cand_view=cand_view, require_task_approval=False, leaf_doc=None
    )
    refusing.extend(claim_refusing)

    decisions = {
        rf.record.id: rf.record
        for rf in cand_parsed.records
        if isinstance(rf.record, DecisionRecord)
    }
    scope_tokens = tuple(
        dict.fromkeys(
            tok
            for tok in (request.leaf_owner, *(doc.id for doc in task_docs), *changed_paths)
            if tok
        )
    )
    refusing.extend(
        proof_required_findings(
            targets=required_targets,
            report=report,
            decisions=decisions,
            task_docs=task_docs,
            scope_tokens=scope_tokens,
        )
    )
    replay_refusing, _replay_reports, _pending = evaluate_replay_attestations(
        ReplayCheckInput(
            required_packages=_required_replay_packages(report, authorized_exceptions),
            cand_view=cand_view,
            manifest_resolution_id=report.manifestResolutionId,
            attestations=collect_landing_attestations(cand_parsed.histories, task_docs),
            attestation_problem=(
                "no confirmed Reviewer formalReplay was found in closed history review facts or "
                "series task documents"
            ),
            require_reviewer_replay=True,
        )
    )
    refusing.extend(replay_refusing)
    return refusing
