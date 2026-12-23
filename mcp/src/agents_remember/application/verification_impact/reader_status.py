"""Live SQLite-backed formal claim status projections for ``knowledge_read``.

Delegates directly to the single shared :class:`FormalEvidenceReader` so ``knowledge_read``
and Intent Reviewer never diverge on formal verification status, reasons, or triggers.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING, Any

from agents_remember.application.knowledge_reader.formal_evidence import FormalEvidenceReader
from agents_remember.models.verification.evidence import FormalClaimEvidence

if TYPE_CHECKING:
    from agents_remember.application.knowledge_reader.selection import ReaderSelection

__all__ = [
    "formal_claim_read_status",
    "formal_claims_for_scope",
]


def _claim_summary(item: FormalClaimEvidence) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "id": item.claimId,
        "status": item.status,
        "packageId": item.packageId,
        "targetId": item.targetId,
        "declarationName": item.declarationName,
        "hasException": item.hasException,
    }
    if item.hasException and item.exception is not None:
        summary["exceptionValid"] = item.exceptionValid
        summary["exceptionReason"] = item.exception.invalidReason or item.exception.reason
    if item.triggers:
        summary["triggers"] = list(dict.fromkeys(hit.trigger for hit in item.triggers))
    if item.incompleteDiagnostics:
        summary["incomplete"] = [
            {"input": diag.input, "detail": diag.detail} for diag in item.incompleteDiagnostics
        ]
    return summary


def formal_claim_read_status(
    selection: ReaderSelection,
    claim_id: str,
    *,
    reader: FormalEvidenceReader | None = None,
) -> dict[str, Any] | None:
    """Compute live status (``verified`` / ``exception`` / ``stale`` / ``failed`` / ``incomplete``) for one claim."""

    active_reader = FormalEvidenceReader.from_selection(selection) if reader is None else reader
    ev = active_reader.claim_evidence(claim_id)
    return None if ev is None else _claim_summary(ev)


def formal_claims_for_scope(
    selection: ReaderSelection,
    *,
    scope_paths: Collection[str],
    target_ids: Collection[str],
    folder: str | None = None,
    reader: FormalEvidenceReader | None = None,
) -> list[dict[str, Any]]:
    """Return compact live formal claim statuses for ``view='impact'`` without full-repo reads."""

    active_reader = FormalEvidenceReader.from_selection(selection) if reader is None else reader
    scope = active_reader.scope_evidence(
        scope_paths=scope_paths,
        target_ids=target_ids,
        folder=folder,
    )
    return scope.to_impact_claims()
