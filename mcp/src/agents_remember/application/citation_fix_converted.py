"""Converted ``citation_fix`` orchestration with per-call shared code/definition scopes.

Handles both whole-tree / single-document calls and batched ``documents=[...]`` calls while
preserving per-card refusal isolation, singleton byte equivalence, and module-attribute call seams
for ``card_authoring`` and ``reference_state``.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from agents_remember.memory.conversion import card_authoring
from agents_remember.memory_quality import reference_state
from agents_remember.memory_quality.converted_cards import card_sidecar_path
from agents_remember.memory_quality.knowledge_validator.trees import is_excluded_from_knowledge
from agents_remember.memory_quality.style.citations import extents, grammars
from agents_remember.models.curation_pipeline.contracts import WriteManifest
from agents_remember.models.knowledge_files.documents import ONBOARDING_ROOT

__all__ = [
    "citation_fix_document_count",
    "citation_fix_result",
    "citation_fix_status",
    "converted_citation_fix",
]


def citation_fix_result(result: dict[str, Any]) -> dict[str, Any]:
    """Name the recovery on a failed run beside its entries."""

    if not result.get("ok", False):
        result["nextAction"] = "citation_fix"
    return result


def citation_fix_document_count(
    memory_root: Path, selected_documents: tuple[str, ...] | None, full: dict[str, Any]
) -> int:
    """How many documents one ``citation_fix`` call covered."""

    if selected_documents is not None:
        return len(selected_documents)
    scanned = full.get("documentsScanned")
    if isinstance(scanned, int):
        return scanned
    onboarding = memory_root / ONBOARDING_ROOT
    return sum(
        1
        for path in onboarding.rglob("*.md")
        if path.is_file()
        and not is_excluded_from_knowledge(path.relative_to(memory_root).as_posix())
    )


def citation_fix_status(full: dict[str, Any], *, document_count: int) -> dict[str, Any]:
    """One ``citation_fix`` result answered as counts."""

    authoring = full.get("authoring")
    refused = authoring.get("refused") if isinstance(authoring, dict) else None
    return {
        "documentCount": document_count,
        "rewrittenCount": len(full.get("rewrittenSidecars") or []),
        "staleCount": len(full.get("stale") or []),
        "unreadableCount": len(full.get("unreadableSidecars") or []),
        "refusedCount": len(refused or []),
    }


def converted_citation_fix(
    memory_root: Path,
    code_root: Path,
    *,
    document: str | None = None,
    documents: Sequence[str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run converted card authoring + anchor refresh inside one shared per-call code scope."""

    with (
        grammars.repository_language_set_scope(code_root) as selected_languages,
        grammars.language_set_scope(selected_languages),
        extents.definition_scope(),
        card_authoring.authoring_code_scope(code_root),
        reference_state.working_files_scope(code_root),
    ):
        if documents is None:
            return _converted_single_citation_fix(memory_root, code_root, document, dry_run)
        merged_authoring: dict[str, Any] | None = None
        merged_fixed: dict[str, Any] | None = None
        acc: dict[str, list[str]] = {"written": [], "removed": [], "external_written": []}
        for name in dict.fromkeys(documents):
            try:
                authoring = card_authoring.author_card_references(
                    memory_root, code_root, only=name, dry_run=dry_run
                )
            except ValueError as error:
                authoring = {
                    "dryRun": dry_run,
                    "authoredReferences": 0,
                    "reauthoredReferences": 0,
                    "removedReferences": 0,
                    "authoredCards": [],
                    "createdSidecars": [],
                    "unresolvedTargets": [],
                    "refused": [{"card": f"{ONBOARDING_ROOT}/{name}", "reason": str(error)}],
                    "writeManifest": WriteManifest().to_dict(),
                }
                fixed: dict[str, Any] = {
                    "ok": False,
                    "status": "converted",
                    "dryRun": dry_run,
                    "refreshedAnchors": 0,
                    "rewrittenSidecars": [],
                    "unreadableSidecars": [],
                    "stale": [],
                }
            else:
                sidecar = card_sidecar_path(f"{ONBOARDING_ROOT}/{name}")
                refused_sidecars = {
                    card_sidecar_path(entry["card"])
                    for entry in authoring["refused"]
                    if isinstance(entry, dict) and isinstance(entry.get("card"), str)
                }
                fixed = reference_state.fix_references(
                    memory_root,
                    code_root,
                    dry_run=dry_run,
                    only=sidecar,
                    exclude=refused_sidecars,
                )
            if isinstance(am := authoring.get("writeManifest"), dict):
                for k, bucket in acc.items():
                    bucket.extend(p for p in am.get(k, ()) if isinstance(p, str))
            merged_authoring = (
                dict(authoring)
                if merged_authoring is None
                else _merge_authoring(merged_authoring, authoring)
            )
            merged_fixed = (
                fixed if merged_fixed is None else _merge_converted_fix(merged_fixed, fixed)
            )
        assert merged_authoring is not None and merged_fixed is not None
        merged_authoring["writeManifest"] = WriteManifest(
            written=tuple(dict.fromkeys(acc["written"])),
            removed=tuple(dict.fromkeys(acc["removed"])),
            external_written=tuple(dict.fromkeys(acc["external_written"])),
        ).to_dict()
        return {
            **merged_fixed,
            "ok": merged_fixed["ok"] and not merged_authoring["refused"],
            "authoring": merged_authoring,
        }


def _merge_authoring(first: dict[str, Any], second: dict[str, Any]) -> dict[str, Any]:
    merged = dict(first)
    for key in ("authoredReferences", "reauthoredReferences", "removedReferences"):
        merged[key] = int(first.get(key, 0)) + int(second.get(key, 0))
    for key in ("authoredCards", "createdSidecars", "unresolvedTargets", "refused"):
        merged[key] = list(first.get(key, [])) + list(second.get(key, []))
    return merged


def _merge_converted_fix(first: dict[str, Any], second: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": bool(first.get("ok")) and bool(second.get("ok")),
        "status": "converted",
        "dryRun": bool(first.get("dryRun")) and bool(second.get("dryRun")),
        "refreshedAnchors": int(first.get("refreshedAnchors", 0))
        + int(second.get("refreshedAnchors", 0)),
        "rewrittenSidecars": list(first.get("rewrittenSidecars", []))
        + list(second.get("rewrittenSidecars", [])),
        "unreadableSidecars": list(first.get("unreadableSidecars", []))
        + list(second.get("unreadableSidecars", [])),
        "stale": list(first.get("stale", [])) + list(second.get("stale", [])),
    }


def _converted_single_citation_fix(
    memory_root: Path, code_root: Path, document: str | None, dry_run: bool
) -> dict[str, Any]:
    authoring = card_authoring.author_card_references(
        memory_root, code_root, only=document, dry_run=dry_run
    )
    sidecar = None if document is None else card_sidecar_path(f"{ONBOARDING_ROOT}/{document}")
    refused_sidecars = {
        card_sidecar_path(entry["card"])
        for entry in authoring["refused"]
        if isinstance(entry, dict) and isinstance(entry.get("card"), str)
    }
    fixed = reference_state.fix_references(
        memory_root, code_root, dry_run=dry_run, only=sidecar, exclude=refused_sidecars
    )
    return {**fixed, "ok": fixed["ok"] and not authoring["refused"], "authoring": authoring}
