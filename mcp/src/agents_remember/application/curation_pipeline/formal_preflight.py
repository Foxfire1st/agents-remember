"""Read-only formal-verification preflight refusal for the guided curation pipeline.

Evaluates three deterministic triggers before any memory mutation, LLM call, or inner seat spawn:
1. ``TaskDocument.proofRequiredTargets`` is non-empty.
2. ``TreeFormalGraphView`` detects any touched, added, removed, or stale active ``FCL-*`` or
   ``PPK-*`` (or unreadable formal inputs).
3. A memory BLOCK repair carries a ``PPK-*`` or ``FCL-*`` ``RepairDirective``.
"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from agents_remember.application.curation_pipeline.config import StopReason
from agents_remember.application.verification_impact import (
    FormalImpactOptions,
    TreeFormalGraphView,
    analyze_formal_impact,
)
from agents_remember.kernel.git_command import (
    GIT_METADATA_TIMEOUT_SECONDS,
    GitRunnerOptions,
    run_git,
)
from agents_remember.memory_quality.knowledge_validator import CallParsePool
from agents_remember.memory_quality.knowledge_validator.trees import (
    KnowledgeTree,
    knowledge_tree_from_directory,
    knowledge_tree_from_git,
)
from agents_remember.memory_quality.reference_state import git_blob_id
from agents_remember.memory_quality.verification.manifest import load_toolchain_manifest
from agents_remember.models.knowledge_files.documents import KNOWLEDGE_ROOT, RECORD_DIRECTORIES
from agents_remember.models.knowledge_files.formal import FORMAL_SOURCES_PREFIX
from agents_remember.models.knowledge_files.ids import RECORD_PREFIXES
from agents_remember.models.verification.graph import FormalPackageNode
from agents_remember.models.verification.manifest import (
    ToolchainManifest,
    formal_source_closure_sha256,
)
from agents_remember.tasks.document import TaskDocument
from agents_remember.tasks.leaf_decisions import LeafDocumentUnresolved, strict_leaf_doc
from agents_remember.worktrees.worktree_contract import WorktreeContract

__all__ = [
    "FORMAL_STEP_UP_ACTION",
    "FORMAL_VERIFICATION_REQUIRED",
    "FormalPreflightResult",
    "FormalPreflightTrigger",
    "evaluate_formal_preflight",
    "formal_directive_targets",
]

FORMAL_VERIFICATION_REQUIRED: Final = StopReason.FORMAL_VERIFICATION_REQUIRED.value
FORMAL_STEP_UP_ACTION: Final = (
    'Run role_start(role="curator", step_up="formal verification requires a full-capability '
    'Curator seat") to route this leaf to a hosted full-capability Curator seat.'
)
_FORMAL_DIRECTIVE_PREFIXES: Final = (
    f"{RECORD_PREFIXES['proof_package']}-",
    f"{RECORD_PREFIXES['formal_claim']}-",
)
_FORMAL_PROBLEM_PREFIXES: Final = (
    f"{KNOWLEDGE_ROOT}/{RECORD_DIRECTORIES['proof_package']}/",
    f"{KNOWLEDGE_ROOT}/{RECORD_DIRECTORIES['formal_claim']}/",
    FORMAL_SOURCES_PREFIX,
)
_STALE_CLAIM_STATUSES: Final = frozenset({"stale", "failed", "incomplete"})


@dataclass(frozen=True, slots=True)
class FormalPreflightTrigger:
    """One deterministic formal-verification trigger observed read-only before mutation."""

    code: str
    targets: tuple[str, ...]
    detail: str


@dataclass(frozen=True, slots=True)
class FormalPreflightResult:
    """Deterministic read-only outcome of guided-pipeline formal preflight."""

    refuse: bool
    triggers: tuple[FormalPreflightTrigger, ...]
    detail: str
    next_action: str


def formal_directive_targets(repair_directives: Sequence[Any]) -> tuple[str, ...]:
    """Return sorted ``PPK-*`` / ``FCL-*`` targets named by memory BLOCK repair directives."""
    hits: set[str] = set()
    for directive in repair_directives:
        target = (
            directive.get("target")
            if isinstance(directive, Mapping)
            else getattr(directive, "target", None)
        )
        if isinstance(target, str):
            cleaned = target.strip()
            if cleaned.startswith(_FORMAL_DIRECTIVE_PREFIXES):
                hits.add(cleaned)
    return tuple(sorted(hits))


def _resolve_task_doc(
    contract: WorktreeContract, task_document: TaskDocument | None
) -> tuple[TaskDocument | None, FormalPreflightTrigger | None]:
    if task_document is not None:
        return task_document, None
    try:
        resolved = strict_leaf_doc(contract.task_root, contract.leaf_id)
    except LeafDocumentUnresolved as error:
        return None, FormalPreflightTrigger(
            code="formal_task_document_unreadable",
            targets=(),
            detail=f"leaf task document unreadable during formal preflight: {error}",
        )
    return (resolved[1], None) if resolved is not None else (None, None)


def _changed_code_paths(contract: WorktreeContract) -> tuple[tuple[str, ...], str | None]:
    code_root = contract.code_worktree
    base_commit = contract.code_base_commit
    if not code_root.is_dir():
        return (), f"code worktree {code_root} is missing"
    if not base_commit:
        return (), "leaf contract has no recorded code base commit"
    opts = GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS)
    try:
        diff_res = run_git(
            code_root,
            ["diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", base_commit, "--"],
            opts,
        )
        untracked_res = run_git(
            code_root, ["ls-files", "-z", "--others", "--exclude-standard"], opts
        )
    except (OSError, subprocess.SubprocessError) as error:
        return (), f"cannot compute code diff for formal preflight: {error}"
    if diff_res.returncode != 0:
        return (), f"cannot diff code against {base_commit}: {diff_res.stderr.strip()}"
    if untracked_res.returncode != 0:
        return (), f"cannot list untracked code files: {untracked_res.stderr.strip()}"
    paths = {p for p in diff_res.stdout.split("\0") if p}
    paths.update(p for p in untracked_res.stdout.split("\0") if p)
    return tuple(sorted(paths)), None


def _read_code_blob(code_root: Path, rel_path: str) -> str | None:
    target = (code_root / rel_path).resolve()
    resolved_root = code_root.resolve()
    if not target.is_relative_to(resolved_root) or not target.is_file():
        return None
    return git_blob_id(target.read_bytes())


def _is_formal_problem_path(path: str) -> bool:
    return path.startswith(_FORMAL_PROBLEM_PREFIXES)


def _package_is_stale_or_failed(
    pkg: FormalPackageNode,
    view: TreeFormalGraphView,
    manifest: ToolchainManifest | None,
) -> bool:
    run = pkg.latest_run
    if run is None or run.outcome != "passed" or not run.negativeControlPassed:
        return True
    if manifest is not None and (
        pkg.toolchain_resolution_id != manifest.resolutionId
        or run.resolutionId != manifest.resolutionId
    ):
        return True
    for sf in pkg.source_files:
        if view.formal_source_sha256(sf.path) != sf.sha256:
            return True
    expected_closure = formal_source_closure_sha256(
        pkg.entrypoint, [(sf.path, sf.sha256) for sf in pkg.source_files]
    )
    return run.sourceClosureSha256 != expected_closure


def _active_package_hits(
    base_view: TreeFormalGraphView,
    cand_view: TreeFormalGraphView,
    manifest: ToolchainManifest | None,
    affected_package_ids: Sequence[str],
) -> tuple[str, ...]:
    all_ids = sorted(
        {p.id for p in base_view.all_packages()}
        | {p.id for p in cand_view.all_packages()}
        | set(affected_package_ids)
    )
    hits: list[str] = []
    for pid in all_ids:
        bp, cp = base_view.package(pid), cand_view.package(pid)
        b_active = bp is not None and bp.status != "retired"
        c_active = cp is not None and cp.status != "retired"
        if not b_active and not c_active:
            continue
        if pid in affected_package_ids or b_active != c_active:
            hits.append(pid)
            continue
        if base_view.record_revision_digest(pid) != cand_view.record_revision_digest(pid):
            hits.append(pid)
            continue
        assert bp is not None and cp is not None
        source_paths = {sf.path for sf in bp.source_files} | {sf.path for sf in cp.source_files}
        if any(
            base_view.formal_source_sha256(path) != cand_view.formal_source_sha256(path)
            for path in source_paths
        ):
            hits.append(pid)
            continue
        if _package_is_stale_or_failed(cp, cand_view, manifest):
            hits.append(pid)
    return tuple(sorted(set(hits)))


def _load_memory_views(
    contract: WorktreeContract,
) -> tuple[TreeFormalGraphView, TreeFormalGraphView, str | None, str | None]:
    mem_worktree = contract.memory_worktree
    mem_repo = contract.memory_repo_path or mem_worktree
    pool = CallParsePool()
    base_problem: str | None = None
    cand_problem: str | None = None
    empty_tree = KnowledgeTree(files={}, label="empty")

    base_ref = (contract.memory_base_commit or "").strip()
    if mem_repo is None or not mem_repo.is_dir():
        base_problem = "memory repository is missing or unreadable"
        base_tree = empty_tree
    elif not base_ref:
        base_problem = "leaf contract has no recorded memory.base_commit"
        base_tree = empty_tree
    else:
        try:
            base_tree = knowledge_tree_from_git(mem_repo, base_ref, label=f"K_B {base_ref}")
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as error:
            base_problem = f"cannot read base memory tree: {error}"
            base_tree = empty_tree

    if mem_worktree is None or not mem_worktree.is_dir():
        cand_problem = "memory worktree is missing or unreadable"
        cand_tree = empty_tree
    else:
        try:
            cand_tree = knowledge_tree_from_directory(mem_worktree, label="K_C")
        except (ValueError, RuntimeError, OSError) as error:
            cand_problem = f"cannot read candidate memory tree: {error}"
            cand_tree = empty_tree

    return (
        TreeFormalGraphView.from_tree(base_tree, shared_parses=pool),
        TreeFormalGraphView.from_tree(cand_tree, shared_parses=pool),
        base_problem,
        cand_problem,
    )


def _active_claim_hits(
    base_view: TreeFormalGraphView,
    cand_view: TreeFormalGraphView,
    claims: Sequence[Any],
) -> tuple[str, ...]:
    hits: list[str] = []
    for item in claims:
        bc, cc = base_view.claim(item.claimId), cand_view.claim(item.claimId)
        b_active = bc is not None and bc.status != "retired"
        c_active = cc is not None and cc.status != "retired"
        if not b_active and not c_active:
            continue
        edited = base_view.record_revision_digest(item.claimId) != cand_view.record_revision_digest(
            item.claimId
        )
        if (
            b_active != c_active
            or item.removedFromCandidate
            or bool(item.triggers)
            or item.needsReplay
            or item.status in _STALE_CLAIM_STATUSES
            or edited
        ):
            hits.append(item.claimId)
    return tuple(hits)


def _evaluate_graph_triggers(
    contract: WorktreeContract, manifest: ToolchainManifest | None
) -> list[FormalPreflightTrigger]:
    base_view, cand_view, base_problem, cand_problem = _load_memory_views(contract)
    formal_problems = tuple(
        p
        for p in (*base_view.problems(), *cand_view.problems())
        if _is_formal_problem_path(p.input)
    )
    has_records = bool(
        base_view.all_claims()
        or cand_view.all_claims()
        or base_view.all_packages()
        or cand_view.all_packages()
    )
    if base_problem is None and cand_problem is None and not formal_problems and not has_records:
        return []

    resolved_manifest = manifest if manifest is not None else load_toolchain_manifest()
    changed_code_paths, code_diff_problem = _changed_code_paths(contract)
    code_root = contract.code_worktree
    report = analyze_formal_impact(
        base=base_view,
        candidate=cand_view,
        changed_code_paths=changed_code_paths,
        options=FormalImpactOptions(
            manifest=resolved_manifest,
            candidate_code_blobs=lambda rel: _read_code_blob(code_root, rel),
            base_problem=base_problem,
            candidate_problem=cand_problem,
            code_diff_problem=code_diff_problem,
        ),
    )

    claim_hits = _active_claim_hits(base_view, cand_view, report.claims)
    pkg_hits = _active_package_hits(
        base_view, cand_view, resolved_manifest, report.affectedPackageIds
    )
    triggers: list[FormalPreflightTrigger] = []
    if claim_hits or pkg_hits:
        targets = tuple(sorted({*claim_hits, *pkg_hits}))
        triggers.append(
            FormalPreflightTrigger(
                code="formal_graph_surface",
                targets=targets,
                detail=(
                    "TreeFormalGraphView detected touched, added, removed, or stale active "
                    f"formal records: {', '.join(targets)}"
                ),
            )
        )
    if report.state == "incomplete" or formal_problems:
        problem_targets = tuple(
            sorted({d.input for d in report.incomplete} | {p.input for p in formal_problems})
        )
        triggers.append(
            FormalPreflightTrigger(
                code="formal_graph_incomplete",
                targets=problem_targets,
                detail=(
                    "Formal verification graph is incomplete or unreadable "
                    f"({', '.join(problem_targets) or 'unreadable formal state'})"
                ),
            )
        )
    return triggers


def evaluate_formal_preflight(
    contract: WorktreeContract,
    *,
    task_document: TaskDocument | None = None,
    repair_directives: Sequence[Any] = (),
    manifest: ToolchainManifest | None = None,
) -> FormalPreflightResult:
    """Evaluate all three formal-verification preflight triggers read-only before mutation."""
    triggers: list[FormalPreflightTrigger] = []
    doc, doc_trigger = _resolve_task_doc(contract, task_document)
    if doc_trigger is not None:
        triggers.append(doc_trigger)
    elif doc is not None and doc.proofRequiredTargets:
        targets = tuple(doc.proofRequiredTargets)
        triggers.append(
            FormalPreflightTrigger(
                code="proof_required_targets",
                targets=targets,
                detail=(
                    "TaskDocument.proofRequiredTargets requires formal proof coverage for: "
                    f"{', '.join(targets)}"
                ),
            )
        )

    dir_targets = formal_directive_targets(repair_directives)
    if dir_targets:
        triggers.append(
            FormalPreflightTrigger(
                code="formal_repair_directive",
                targets=dir_targets,
                detail=(
                    "Memory BLOCK repair carries formal-record RepairDirectives targeting: "
                    f"{', '.join(dir_targets)}"
                ),
            )
        )

    triggers.extend(_evaluate_graph_triggers(contract, manifest))
    if not triggers:
        return FormalPreflightResult(refuse=False, triggers=(), detail="", next_action="")
    summary = "; ".join(t.detail for t in triggers)
    detail = (
        f"{FORMAL_VERIFICATION_REQUIRED}: guided curation refused read-only before memory "
        f"mutation — {summary}."
    )
    return FormalPreflightResult(
        refuse=True,
        triggers=tuple(triggers),
        detail=detail,
        next_action=FORMAL_STEP_UP_ACTION,
    )
