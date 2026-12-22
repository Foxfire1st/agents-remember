"""Live SQLite-backed formal claim status projections for ``knowledge_read``."""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING, Any

from agents_remember.application.knowledge_currentness.observe import open_code_tree
from agents_remember.application.verification_impact.engine import (
    CodeBlobLookupError,
    CodeBlobResolver,
    FormalImpactOptions,
    analyze_formal_impact,
)
from agents_remember.application.verification_impact.sqlite_view import SqliteFormalGraphView
from agents_remember.models.verification.graph import FormalClaimImpact

if TYPE_CHECKING:
    from agents_remember.application.knowledge_reader.selection import ReaderSelection

__all__ = [
    "formal_claim_read_status",
    "formal_claims_for_scope",
]


def _selection_code_blobs(selection: ReaderSelection) -> CodeBlobResolver | None:
    if selection.code_tree is None:
        return None
    opened = open_code_tree(selection.code_tree)
    if opened.problem is not None:
        problem = opened.problem

        def _failing(_path: str) -> str | None:
            raise CodeBlobLookupError(problem)

        return _failing
    return opened.files


def _claim_summary(item: FormalClaimImpact) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "id": item.claimId,
        "status": item.status,
        "packageId": item.packageId,
        "targetId": item.targetId,
        "declarationName": item.declarationName,
        "hasException": item.hasException,
    }
    if item.hasException:
        summary["exceptionValid"] = item.exceptionValid
        if item.exceptionReason:
            summary["exceptionReason"] = item.exceptionReason
    if item.triggers:
        summary["triggers"] = [hit.trigger for hit in item.triggers]
    if item.incompleteDiagnostics:
        summary["incomplete"] = [
            {"input": diag.input, "detail": diag.detail} for diag in item.incompleteDiagnostics
        ]
    return summary


def formal_claim_read_status(selection: ReaderSelection, claim_id: str) -> dict[str, Any] | None:
    """Compute live status (``verified`` / ``exception`` / ``stale`` / ``failed`` / ``incomplete``) for one claim."""

    view = SqliteFormalGraphView.from_selection(selection)
    if view.claim(claim_id) is None:
        return None
    report = analyze_formal_impact(
        base=view,
        candidate=view,
        changed_code_paths=(),
        options=FormalImpactOptions(
            candidate_code_blobs=_selection_code_blobs(selection),
            scope_claim_ids=(claim_id,),
        ),
    )
    matched = next((item for item in report.claims if item.claimId == claim_id), None)
    if matched is None:
        return None
    return _claim_summary(matched)


def formal_claims_for_scope(
    selection: ReaderSelection,
    *,
    scope_paths: Collection[str],
    target_ids: Collection[str],
) -> list[dict[str, Any]]:
    """Return compact live formal claim statuses for ``view='impact'`` without full-repo reads."""

    view = SqliteFormalGraphView.from_selection(selection)
    seed_ids = sorted(
        {
            *view.claims_for_code_paths(scope_paths),
            *view.claims_for_targets(target_ids),
        }
    )
    if not seed_ids:
        return []
    report = analyze_formal_impact(
        base=view,
        candidate=view,
        changed_code_paths=(),
        options=FormalImpactOptions(
            candidate_code_blobs=_selection_code_blobs(selection),
            scope_claim_ids=seed_ids,
        ),
    )
    return [_claim_summary(item) for item in report.claims if not item.removedFromCandidate]
