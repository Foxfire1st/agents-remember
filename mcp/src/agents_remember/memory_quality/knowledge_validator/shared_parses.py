"""Strictly per-call sharing of parsed knowledge trees, lenient sidecars, and anchor observations.

An instance of :class:`CallParsePool` lives for one single tool invocation (for example one
``memory_quality_check``, one ``knowledge_integrity_check``, or one ``knowledge_write`` call) and
is discarded on return. Nothing is retained across calls or stored at module scope.

Parsed trees (:func:`parse_tree`) and lenient base sidecars (:func:`parse_sidecars_leniently`) are
kept in separate tables because lenient parsing accepts mislocated base sidecars that full tree
parsing refuses. Reference-anchor observations are reused across distinct :class:`CodeTree`
instances only after verifying each cited path's exact bytes and extractor version against the
target code tree.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from agents_remember.errors import SourceFileUnavailableError
from agents_remember.memory_quality.knowledge_validator.parsed import (
    ParsedTree,
    SidecarFile,
    parse_sidecars_leniently,
    parse_tree,
)
from agents_remember.memory_quality.knowledge_validator.trees import CodeTree, KnowledgeTree
from agents_remember.memory_quality.reference_anchors import (
    AnchorObservation,
    _anchor_sites,
    _ObservedFile,
    _repo_root_of,
    observations_with_bytes,
    observe_sites_with_entries,
)
from agents_remember.memory_quality.style.citations import grammars

_UNAVAILABLE = object()


@dataclass(frozen=True)
class _ObservedAnchors:
    candidate_files: Mapping[str, bytes]
    source: CodeTree
    extractor_version: str
    observations: tuple[AnchorObservation, ...]
    observed_bytes: Mapping[str, bytes | None]


def _ordered_cited_paths(observations: tuple[AnchorObservation, ...]) -> tuple[list[str], set[str]]:
    ordered: list[str] = []
    seen: set[str] = set()
    for obs in observations:
        if obs.path not in seen:
            seen.add(obs.path)
            ordered.append(obs.path)
    return ordered, seen


def _probe_code_tree(
    ordered_paths: list[str],
    donor_bytes: Mapping[str, bytes | None],
    code: CodeTree,
) -> tuple[dict[str, _ObservedFile], dict[str, bytes | None]]:
    mismatched_entries: dict[str, _ObservedFile] = {}
    new_observed_bytes: dict[str, bytes | None] = dict(donor_bytes)
    for path in ordered_paths:
        try:
            data = code.read(path)
        except SourceFileUnavailableError as error:
            mismatched_entries[path] = _ObservedFile(unavailable_reason=str(error))
            new_observed_bytes.pop(path, None)
            continue
        cached = donor_bytes.get(path, _UNAVAILABLE)
        if cached is _UNAVAILABLE or data != cached:
            mismatched_entries[path] = _ObservedFile(data=data)
            new_observed_bytes[path] = data
    return mismatched_entries, new_observed_bytes


class CallParsePool:
    """Per-call pool of parsed trees, lenient sidecars, and verified anchor observations."""

    def __init__(self) -> None:
        self._parsed: list[tuple[Mapping[str, bytes], ParsedTree]] = []
        self._lenient_sidecars: list[tuple[Mapping[str, bytes], tuple[SidecarFile, ...]]] = []
        self._observations: list[_ObservedAnchors] = []
        self._working_candidates: dict[Path, tuple[KnowledgeTree, ParsedTree]] = {}

    def peek_parsed_tree(self, tree: KnowledgeTree) -> ParsedTree | None:
        """Return an already-parsed tree matching ``tree.files`` exactly, without parsing."""

        for cached_files, parsed in self._parsed:
            if cached_files == tree.files:
                return parsed
        return None

    def seed_parsed_tree(self, tree: KnowledgeTree, parsed: ParsedTree) -> None:
        """Record an externally parsed tree for exact-files reuse within this call."""

        if self.peek_parsed_tree(tree) is None:
            self._parsed.append((tree.files, parsed))

    def parsed_tree(self, tree: KnowledgeTree) -> ParsedTree:
        """Parse ``tree`` once per distinct file map within this call."""

        existing = self.peek_parsed_tree(tree)
        if existing is not None:
            return existing
        parsed = parse_tree(tree)
        self._parsed.append((tree.files, parsed))
        return parsed

    def lenient_sidecars(self, tree: KnowledgeTree) -> tuple[SidecarFile, ...]:
        """Parse base sidecars leniently once per distinct file map within this call.

        Kept strictly separate from :meth:`parsed_tree` so mislocated base sidecars are never
        dropped when checking carried anchors or unresolved targets.
        """

        for cached_files, sidecars in self._lenient_sidecars:
            if cached_files == tree.files:
                return sidecars
        sidecars = parse_sidecars_leniently(tree)
        self._lenient_sidecars.append((tree.files, sidecars))
        return sidecars

    def record_working_candidate(
        self, memory_root: Path, tree: KnowledgeTree, parsed: ParsedTree
    ) -> None:
        """Remember the working-tree candidate parsed for ``memory_root`` during this call."""

        self._working_candidates[memory_root.resolve()] = (tree, parsed)

    def working_candidate(self, memory_root: Path) -> tuple[KnowledgeTree, ParsedTree] | None:
        """Return the working-tree candidate recorded for ``memory_root``, if any."""

        return self._working_candidates.get(memory_root.resolve())

    def observations_for(
        self,
        candidate: KnowledgeTree,
        sidecars: tuple[SidecarFile, ...],
        code: CodeTree,
    ) -> tuple[AnchorObservation, ...]:
        """Resolve reference anchors once per call, verifying bytes across distinct code trees."""

        for entry in self._observations:
            if entry.candidate_files == candidate.files and entry.source is code:
                return entry.observations

        donor = next(
            (entry for entry in self._observations if entry.candidate_files == candidate.files),
            None,
        )
        if donor is not None:
            reused = self._reuse_cross_code_tree(candidate, sidecars, code, donor)
            if reused is not None:
                return reused

        observed, observed_bytes, extractor_version = observations_with_bytes(sidecars, code)
        self._observations.append(
            _ObservedAnchors(
                candidate_files=candidate.files,
                source=code,
                extractor_version=extractor_version,
                observations=observed,
                observed_bytes=observed_bytes,
            )
        )
        return observed

    def _reuse_cross_code_tree(
        self,
        candidate: KnowledgeTree,
        sidecars: tuple[SidecarFile, ...],
        code: CodeTree,
        donor: _ObservedAnchors,
    ) -> tuple[AnchorObservation, ...] | None:
        with grammars.repository_language_set_scope(_repo_root_of(code)) as language_set:
            extractor_version = grammars.extractor_version(language_set)
            if extractor_version != donor.extractor_version:
                return None

            ordered_paths, seen_paths = _ordered_cited_paths(donor.observations)
            prefetch = getattr(code, "prefetch", None)
            if prefetch is not None and seen_paths:
                prefetch(seen_paths)

            mismatched_entries, new_observed_bytes = _probe_code_tree(
                ordered_paths, donor.observed_bytes, code
            )
            if not mismatched_entries:
                merged = donor.observations
            else:
                sites = _anchor_sites(sidecars)
                if len(sites) != len(donor.observations):
                    return None
                recompute_indices = [
                    index for index, site in enumerate(sites) if site.path in mismatched_entries
                ]
                recomputed = observe_sites_with_entries(
                    [sites[index] for index in recompute_indices],
                    mismatched_entries,
                    code,
                )
                combined = list(donor.observations)
                for index, updated in zip(recompute_indices, recomputed, strict=True):
                    combined[index] = updated
                merged = tuple(combined)

        self._observations.append(
            _ObservedAnchors(
                candidate_files=candidate.files,
                source=code,
                extractor_version=extractor_version,
                observations=merged,
                observed_bytes=new_observed_bytes,
            )
        )
        return merged


__all__ = ["CallParsePool"]
