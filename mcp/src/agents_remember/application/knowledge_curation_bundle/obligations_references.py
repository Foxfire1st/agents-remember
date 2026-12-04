"""Stale sidecar reference-anchor obligation collector for ``curation_bundle`` (zero SQLite)."""

from __future__ import annotations

import contextlib
import subprocess
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from typing import Any, Final

from agents_remember.application.knowledge_worklist.code import CodeReadError, CodeTrees
from agents_remember.application.knowledge_worklist.knowledge import KnowledgeSide
from agents_remember.errors import SourceFileUnavailableError
from agents_remember.memory.conversion.code_objects import CodeObjectError
from agents_remember.memory_quality.knowledge_validator.parsed import SidecarFile
from agents_remember.memory_quality.reference_anchors import (
    REPAIR_BLOB,
    REPAIR_RANGE,
    AnchorObservation,
    observations_of,
)
from agents_remember.models.knowledge_files.documents import ONBOARDING_ROOT

from .diff_reader import CurationBundleUnreadable

__all__ = [
    "MAX_JUDGMENT_ANCHORS_PER_SIDECAR",
    "MAX_JUDGMENT_ANCHORS_TOTAL",
    "_aggregate_reference_anchors",
    "collect_reference_anchors",
    "empty_reference_anchors",
]

MAX_JUDGMENT_ANCHORS_PER_SIDECAR: Final = 20
MAX_JUDGMENT_ANCHORS_TOTAL: Final = 200
_REPAIRABLE_CLASSES: Final = frozenset({REPAIR_BLOB, REPAIR_RANGE})
_ONBOARDING_PREFIX: Final = f"{ONBOARDING_ROOT}/"


class _CodeTreesAdapter:
    """Read-only ``CodeTree`` adapter backed directly by ``CodeTrees`` and its scratch store."""

    def __init__(self, code: CodeTrees) -> None:
        self._code = code
        self.repository = code.repository
        try:
            symlinks = code.candidate_symlinks()
            candidate_files = code.candidate()
        except (CodeReadError, OSError, subprocess.SubprocessError) as error:
            raise CurationBundleUnreadable("C", str(error)) from error
        self._files = {path: blob for path, blob in candidate_files.items() if path not in symlinks}
        self._directories: frozenset[str] | None = None

    @property
    def label(self) -> str:
        return self._code.candidate_tree

    def has_file(self, path: str) -> bool:
        return path in self._files

    def has_directory(self, path: str) -> bool:
        if path == ".":
            return True
        if self._directories is None:
            dirs: set[str] = set()
            for file_path in self._files:
                parts = file_path.split("/")
                for idx in range(1, len(parts)):
                    dirs.add("/".join(parts[:idx]))
            self._directories = frozenset(dirs)
        return path in self._directories

    def prefetch(self, paths: Collection[str]) -> None:
        wanted = {self._files[path] for path in paths if path in self._files}
        if not wanted:
            return
        with contextlib.suppress(CodeObjectError):
            self._code.objects.prefetch(wanted)

    def read(self, path: str) -> bytes | None:
        blob = self._files.get(path)
        if blob is None:
            return None
        try:
            return self._code.objects.blob(blob)
        except CodeObjectError as error:
            raise SourceFileUnavailableError(
                f"code blob {blob} for {path} cannot be read: {error}"
            ) from error


def empty_reference_anchors() -> dict[str, Any]:
    """Empty deterministic ``referenceAnchors`` sub-payload."""

    return {
        "denominator": 0,
        "currentCount": 0,
        "staleCount": 0,
        "repairableCount": 0,
        "judgmentCount": 0,
        "states": {},
        "repairs": {},
        "repairableDocuments": [],
        "judgmentDocuments": [],
        "cardlessSidecars": [],
        "bySidecar": [],
    }


def collect_reference_anchors(candidate: KnowledgeSide, code: CodeTrees) -> dict[str, Any]:
    """Observe candidate sidecar reference anchors against the captured code candidate."""

    sidecars = tuple(
        SidecarFile(path, sidecar)
        for path, sidecar in sorted(
            (*candidate.parsed.file_sidecars.items(), *candidate.parsed.route_sidecars.items())
        )
    )
    if not sidecars:
        return empty_reference_anchors()
    observations = observations_of(sidecars, _CodeTreesAdapter(code))
    return _aggregate_reference_anchors(observations, candidate.files)


def _reference_number(field: str) -> str | None:
    parts = field.split(".")
    if len(parts) >= 2 and parts[0] == "references" and parts[1]:
        return parts[1]
    return None


def _ref_sort_key(ref: str) -> tuple[int, int, str]:
    return (0, int(ref), ref) if ref.isascii() and ref.isdigit() else (1, 0, ref)


def _sidecar_entry(
    sidecar_path: str,
    group: Sequence[AnchorObservation],
    document: str | None,
    remaining_budget: int,
) -> tuple[dict[str, Any], int, int, int]:
    """Build one per-sidecar summary row and return ``(entry, repairable, judgment, emitted)``."""
    sidecar_repairable = sum(1 for obs in group if obs.repair in _REPAIRABLE_CLASSES)
    sidecar_judgment = len(group) - sidecar_repairable
    sidecar_states = Counter(obs.state for obs in group)
    judgments = sorted(
        (obs for obs in group if obs.repair not in _REPAIRABLE_CLASSES),
        key=lambda obs: (
            _ref_sort_key(_reference_number(obs.field) or ""),
            obs.field,
            obs.path,
            obs.locator,
        ),
    )
    judgment_refs = sorted(
        {ref for obs in judgments if (ref := _reference_number(obs.field)) is not None},
        key=_ref_sort_key,
    )
    allowance = min(MAX_JUDGMENT_ANCHORS_PER_SIDECAR, max(0, remaining_budget))
    kept = judgments[:allowance]
    entry = {
        "sidecar": sidecar_path,
        "document": document,
        "repairableCount": sidecar_repairable,
        "judgmentCount": sidecar_judgment,
        "judgmentRefs": judgment_refs,
        "states": {name: sidecar_states[name] for name in sorted(sidecar_states)},
        "judgmentAnchors": [
            {
                "field": obs.field,
                "path": obs.path,
                "locator": obs.locator,
                "state": obs.state,
                "reason": obs.reason,
            }
            for obs in kept
        ],
        "judgmentAnchorsTruncated": len(judgments) - len(kept),
    }
    return entry, sidecar_repairable, sidecar_judgment, len(kept)


def _aggregate_reference_anchors(
    observations: Sequence[AnchorObservation], memory_files: Mapping[str, bytes]
) -> dict[str, Any]:
    states: Counter[str] = Counter()
    repairs: Counter[str] = Counter()
    stale_by_sidecar: dict[str, list[AnchorObservation]] = {}
    current_count = 0
    repairable_count = 0
    judgment_count = 0
    for obs in observations:
        states[obs.state] += 1
        repairs[obs.repair] += 1
        if obs.current:
            current_count += 1
            continue
        stale_by_sidecar.setdefault(obs.sidecar, []).append(obs)
        if obs.repair in _REPAIRABLE_CLASSES:
            repairable_count += 1
        else:
            judgment_count += 1

    repairable_docs: set[str] = set()
    judgment_docs: set[str] = set()
    cardless: set[str] = set()
    by_sidecar: list[dict[str, Any]] = []
    total_judgment_emitted = 0

    for sidecar_path in sorted(stale_by_sidecar):
        document = _card_document_for_sidecar(sidecar_path, memory_files)
        if document is None:
            cardless.add(sidecar_path)
        entry, s_repairable, s_judgment, emitted = _sidecar_entry(
            sidecar_path,
            stale_by_sidecar[sidecar_path],
            document,
            MAX_JUDGMENT_ANCHORS_TOTAL - total_judgment_emitted,
        )
        total_judgment_emitted += emitted
        if document is not None:
            if s_repairable > 0:
                repairable_docs.add(document)
            if s_judgment > 0:
                judgment_docs.add(document)
        by_sidecar.append(entry)

    return {
        "denominator": len(observations),
        "currentCount": current_count,
        "staleCount": len(observations) - current_count,
        "repairableCount": repairable_count,
        "judgmentCount": judgment_count,
        "states": {name: states[name] for name in sorted(states)},
        "repairs": {name: repairs[name] for name in sorted(repairs)},
        "repairableDocuments": sorted(repairable_docs),
        "judgmentDocuments": sorted(judgment_docs),
        "cardlessSidecars": sorted(cardless),
        "bySidecar": by_sidecar,
    }


def _card_document_for_sidecar(sidecar_path: str, memory_files: Mapping[str, bytes]) -> str | None:
    if not (sidecar_path.startswith(_ONBOARDING_PREFIX) and sidecar_path.endswith(".json")):
        return None
    markdown_path = f"{sidecar_path.removesuffix('.json')}.md"
    if markdown_path not in memory_files:
        return None
    return markdown_path.removeprefix(_ONBOARDING_PREFIX)
