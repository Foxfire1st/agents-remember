"""Prepare and summarize the quality run's derived knowledge inputs, not gate judgments."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agents_remember.application.knowledge_gate import GateResult
from agents_remember.application.knowledge_proofs import (
    invariants_without_proof,
    invariants_without_proof_from_parsed,
)
from agents_remember.application.memory_quality.census import PreparedMemoryCensus
from agents_remember.kernel.coordination_context.models import StorageSettings
from agents_remember.kernel.route_index import RouteIndexBuildResult, build_missing_route_indexes
from agents_remember.memory_quality.curator_checklist import WithoutProof
from agents_remember.memory_quality.knowledge_validator.shared_parses import CallParsePool
from agents_remember.memory_quality.knowledge_worklist_section import worklist_summary


def build_route_indexes(
    *,
    code_root: Path,
    onboarding_root: Path,
    repository: str,
    storage: StorageSettings,
) -> RouteIndexBuildResult:
    """Build absent derived caches through their owner; keep existing stale bytes untouched."""
    return build_missing_route_indexes(
        code_root=code_root,
        onboarding_root=onboarding_root,
        repository=repository,
        storage=storage,
    )


def without_proof(
    memory_root: Path,
    coordination_root: Path | None = None,
    *,
    shared_parses: CallParsePool | None = None,
) -> WithoutProof | None:
    """The informational proof population of a converted tree, not an actionable finding.

    When ``shared_parses`` holds the working-tree candidate recorded by
    ``converted_knowledge_check``, projects that already-parsed directory-walk view directly
    (captured before mid-run scope revalidation, matching the run's validator findings) instead
    of opening or rebuilding a SQLite index. Falls back to :func:`invariants_without_proof`
    when no working-tree candidate was recorded (for example, partial check runs).
    """
    held = None if shared_parses is None else shared_parses.working_candidate(memory_root)
    coverage = (
        invariants_without_proof_from_parsed(held[0], held[1])
        if held is not None
        else invariants_without_proof(memory_root, coordination_root=coordination_root)
    )
    if coverage is None:
        return None
    return WithoutProof(
        rows=tuple(row.as_row() for row in coverage.unproven), problem=coverage.problem
    )


def census_blocker_findings(census: PreparedMemoryCensus | None) -> list[dict[str, Any]]:
    """The prepared memory census's blockers, formatted as curator repair findings."""
    assert census is not None
    findings: list[dict[str, Any]] = []
    for blocker in census.result.blockers:
        path = (
            blocker.identity.memoryRootRelativePath
            if blocker.identity
            else blocker.sourcePath or ""
        )
        findings.append(
            {
                "check": "memory-census",
                "code": blocker.code,
                "path": path,
                "message": blocker.detail,
                # MIK-R110 rule 4: what the repair loop opens (document),
                # what motivated it (place), and why it blocks (reason).
                "document": path,
                "place": blocker.sourcePath or "",
                "reason": blocker.detail,
            }
        )
    return findings


def knowledge_briefs(
    worklist: tuple[dict[str, Any], str | None] | None, gate: GateResult | None
) -> dict[str, object]:
    """Summaries of the already computed worklist and gate, where they apply."""
    briefs: dict[str, object] = {}
    if worklist is not None:
        briefs["knowledgeWorklist"] = worklist_summary(*worklist)
    if gate is not None:
        briefs["knowledgeGate"] = gate.brief()
        if gate.formal_summary is not None:
            briefs["formalGate"] = dict(gate.formal_summary)
    return briefs
