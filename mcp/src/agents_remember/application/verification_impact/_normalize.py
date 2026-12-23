"""Shared normalization helpers ensuring Tree and SQLite formal views agree identically."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import PurePosixPath
from typing import Any

from agents_remember.models.knowledge_files.assumptions import (
    assertion_targets_from_links,
    compute_assertion_digest,
    current_assessment_for,
)
from agents_remember.models.knowledge_files.history_product import record_content_digest
from agents_remember.models.knowledge_files.records import (
    AssumptionRecord,
    FamilyRecord,
    FormalClaimRecord,
    InvariantRecord,
    ProofPackageRecord,
    record_status,
)
from agents_remember.models.knowledge_files.shapes import (
    ROUTE_TARGET_PREFIX,
    Anchor,
)
from agents_remember.models.verification.graph import (
    FormalAssumptionNode,
    FormalClaimNode,
    FormalGuaranteeNode,
    FormalPackageNode,
)


def normalize_path(raw: str) -> str:
    """Normalize a repository-relative POSIX path uniformly across views and diffs."""

    cleaned = raw.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned in {"", "."}:
        return "."
    return PurePosixPath(cleaned.strip("/")).as_posix()


def path_matches_target(changed_path: str, target_path: str) -> bool:
    """Return True when ``changed_path`` matches a file path or ``route:<dir>`` target."""

    norm_changed = normalize_path(changed_path)
    if target_path.startswith(ROUTE_TARGET_PREFIX):
        route = normalize_path(target_path[len(ROUTE_TARGET_PREFIX) :])
        if route == ".":
            return True
        return norm_changed == route or norm_changed.startswith(f"{route}/")
    return norm_changed == normalize_path(target_path)


def ancestor_routes(path: str) -> tuple[str, ...]:
    """Return normalized ``path`` and all ancestor directory routes ending in ``.``."""

    norm = normalize_path(path)
    if norm == ".":
        return (".",)
    current = PurePosixPath(norm)
    routes = [current.as_posix()]
    routes.extend(parent.as_posix() for parent in current.parents if parent.as_posix() != ".")
    routes.append(".")
    return tuple(routes)


def package_node(path: str, record: ProofPackageRecord) -> FormalPackageNode:
    """Convert a parsed ``ProofPackageRecord`` into a normalized :class:`FormalPackageNode`."""

    return FormalPackageNode(
        id=record.id,
        path=path,
        revision=record.revision,
        status=record_status(record),
        title=record.title,
        engine=record.engine,
        toolchain_resolution_id=record.toolchainResolutionId,
        entrypoint=record.entrypoint,
        source_files=record.sourceFiles,
        latest_run=record.latestRun,
    )


def claim_node(path: str, record: FormalClaimRecord) -> FormalClaimNode:
    """Convert a parsed ``FormalClaimRecord`` into a normalized :class:`FormalClaimNode`."""

    return FormalClaimNode(
        id=record.id,
        path=path,
        revision=record.revision,
        status=record_status(record),
        title=record.title,
        package_id=record.packageId,
        declaration_name=record.declarationName,
        declaration_digest=record.declarationDigest,
        target_id=record.covers.targetId,
        target_revision=record.covers.targetRevision,
        assumptions=record.assumptions,
        code_scope=tuple(normalize_path(p) for p in record.codeScope),
        depends_on_claims=record.dependsOnClaims,
        exception=record.exception,
        clause_summary=record.covers.clauseSummary,
        uncovered_clauses=record.covers.uncoveredClauses,
    )


def _origin_requirement_refs(record: InvariantRecord | FamilyRecord) -> tuple[str, ...]:
    origin_doc = record.origin.to_document()
    req = origin_doc.get("requirement")
    if isinstance(req, Mapping):
        return (json.dumps(dict(req), sort_keys=True, separators=(",", ":")),)
    return ()


def guarantee_node(
    record: InvariantRecord | FamilyRecord,
    document: Mapping[str, Any],
    anchor_paths: Iterable[str],
) -> FormalGuaranteeNode:
    """Convert an invariant or family record plus its anchor paths into a guarantee node."""

    is_family = isinstance(record, FamilyRecord)
    return FormalGuaranteeNode(
        id=record.id,
        kind="family" if is_family else "invariant",
        revision=record.revision,
        status=record_status(record),
        content_digest=record_content_digest(document),
        requirement_refs=_origin_requirement_refs(record),
        anchor_paths=tuple(sorted({normalize_path(p) for p in anchor_paths if p})),
        members=tuple(sorted(record.members)) if is_family else (),
    )


def assumption_node(record: AssumptionRecord, document: Mapping[str, Any]) -> FormalAssumptionNode:
    """Convert an ``AssumptionRecord`` into a normalized :class:`FormalAssumptionNode`."""

    assertion_digest = compute_assertion_digest(
        record.proposition,
        record.basis,
        assertion_targets_from_links(record.links),
    )
    current = current_assessment_for(record.assessments, assertion_digest)
    code_paths: set[str] = set()
    record_ids: set[str] = set()
    for link in record.links:
        target = link.target
        if isinstance(target, Anchor) and target.path:
            code_paths.add(normalize_path(target.path))
        elif isinstance(target, str):
            if target.startswith(ROUTE_TARGET_PREFIX):
                route = normalize_path(target[len(ROUTE_TARGET_PREFIX) :])
                code_paths.add(f"{ROUTE_TARGET_PREFIX}{route}")
            else:
                record_ids.add(target)
    return FormalAssumptionNode(
        id=record.id,
        revision=record.revision,
        status=record_status(record),
        content_digest=record_content_digest(document),
        current_stance=None if current is None else current.stance,
        linked_code_paths=tuple(sorted(code_paths)),
        linked_record_ids=tuple(sorted(record_ids)),
        proposition=record.proposition,
        current_reason=None if current is None else current.reason,
    )
