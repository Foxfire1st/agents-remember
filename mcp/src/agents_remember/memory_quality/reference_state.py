"""Reference currentness over sidecars, and the mechanical reference fixer (MIK-R24 rule 5).

On a converted memory tree the citation checker works over sidecar ``references`` instead of
citation tables. Each code or test anchor target is observed in the code working tree:

* ``current`` -- the file's blob equals the anchor's ``blob``, or the located bytes still hash to
  the anchor's ``content`` (the MIK-R03 entry rule);
* ``stale`` -- the content differs, a symbol no longer resolves uniquely, or the path is absent.
* ``unverifiable`` -- the Lean scanner cannot determine the namespace of the symbol.

A stale or unverifiable reference is **reported, never a gate finding**. The onboarding gate
(MIK-R30) is the route by which a curator refreshes it. The fixer only rewrites *mechanical*
fields. An anchor whose content is unchanged but whose ``blob`` (or, for a line range, whose line
numbers) moved is re-recorded at the
working tree -- a line range is re-found only when its exact bytes occur exactly once. It never
touches a stale anchor, a note or a target list.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Final

from agents_remember.memory_quality.style.citations import extents, grammars
from agents_remember.models.knowledge_files.anchor_content import (
    RangeOutsideBlobError,
    blob_lines,
    content_identity,
    range_bytes,
    range_from_lines,
)
from agents_remember.models.knowledge_files.canonical import canonical_text, parse_json
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH

STALE_REFERENCE_CHECK: Final = "knowledge.references.stale"
_UNVERIFIABLE: Final = "unverifiable"
_ANCHOR_KINDS: Final = frozenset({"code", "test"})


def is_converted_memory(memory_root: Path) -> bool:
    """A memory tree is converted exactly when it holds ``knowledge/layout.json``."""

    return (memory_root / LAYOUT_MARKER_PATH).is_file()


def git_blob_id(data: bytes) -> str:
    """The Git blob ID of ``data`` (SHA-1 object format), computed without Git."""

    return hashlib.sha1(b"blob %d\x00" % len(data) + data, usedforsecurity=False).hexdigest()


@dataclass
class _WorkingFiles:
    root: Path
    _cache: dict[str, bytes | None] = field(default_factory=dict)
    _blobs: dict[str, str] = field(default_factory=dict)
    _lines: dict[str, tuple[bytes, ...]] = field(default_factory=dict)
    _definitions: dict[str, dict[str, list[extents.Extent]] | None] = field(default_factory=dict)

    def read(self, path: str) -> bytes | None:
        if path not in self._cache:
            target = self.root / path
            self._cache[path] = target.read_bytes() if target.is_file() else None
        return self._cache[path]

    def blob_id(self, path: str, data: bytes) -> str:
        blob = self._blobs.get(path)
        if blob is None:
            blob = git_blob_id(data)
            self._blobs[path] = blob
        return blob

    def lines(self, path: str, data: bytes) -> tuple[bytes, ...]:
        cached = self._lines.get(path)
        if cached is None:
            cached = tuple(blob_lines(data))
            self._lines[path] = cached
        return cached

    def definitions(self, path: str, data: bytes) -> dict[str, list[extents.Extent]] | None:
        if path not in self._definitions:
            if grammars.grammar_of(path) is None:
                self._definitions[path] = None
            else:
                self._definitions[path] = extents.definitions(path, extents.source_lines(data))
        return self._definitions[path]

    def locate_inputs(
        self, path: str, data: bytes, locator: Any
    ) -> tuple[tuple[bytes, ...] | None, dict[str, list[extents.Extent]] | None]:
        kind = locator.get("kind") if isinstance(locator, dict) else None
        if kind == "symbol":
            bound = self.definitions(path, data)
            return (self.lines(path, data) if bound is not None else None), bound
        if kind == "line_range":
            return self.lines(path, data), None
        return None, None


_working_files_in_call: ContextVar[_WorkingFiles | None] = ContextVar(
    "reference_state_working_files", default=None
)


@contextmanager
def working_files_scope(code_root: Path) -> Iterator[_WorkingFiles]:
    """Share one :class:`_WorkingFiles` cache across calls inside one tool invocation."""

    files = _WorkingFiles(code_root)
    token = _working_files_in_call.set(files)
    try:
        yield files
    finally:
        _working_files_in_call.reset(token)
        files._cache.clear()
        files._blobs.clear()
        files._lines.clear()
        files._definitions.clear()


def _active_working_files(code_root: Path) -> _WorkingFiles:
    active = _working_files_in_call.get()
    if active is not None and active.root == code_root:
        return active
    return _WorkingFiles(code_root)


@dataclass(frozen=True)
class _Located:
    content: bytes | None
    scope_uncertain: bool = False


def _locate(
    path: str,
    data: bytes,
    locator: dict[str, Any],
    *,
    lines: Sequence[bytes] | None = None,
    bound: Mapping[str, list[extents.Extent]] | None = None,
) -> _Located:
    kind = locator.get("kind")
    if kind == "file":
        return _Located(data)
    if kind == "symbol":
        grammar = grammars.grammar_of(path)
        if grammar is None:
            return _Located(None)
        name = str(locator.get("name", ""))
        resolved_bound = (
            extents.definitions(path, extents.source_lines(data)) if bound is None else bound
        )
        if grammar == grammars.LEAN and extents.uncertain_lean_scope(name, resolved_bound):
            return _Located(None, scope_uncertain=True)
        spans = extents.qualified_spans(name, resolved_bound, grammar=grammar)
        if len(spans) != 1:
            return _Located(None)
        start, end = spans[0]
    else:
        start, end = int(locator["start"]), int(locator["end"])
    try:
        located_bytes = (
            range_bytes(data, start, end) if lines is None else range_from_lines(lines, start, end)
        )
        return _Located(located_bytes)
    except RangeOutsideBlobError:
        return _Located(None)


def located(
    path: str,
    data: bytes,
    locator: dict[str, Any],
    *,
    lines: Sequence[bytes] | None = None,
    bound: Mapping[str, list[extents.Extent]] | None = None,
) -> bytes | None:
    """The bytes ``locator`` names in ``data``, or ``None`` when it does not resolve."""

    return _locate(path, data, locator, lines=lines, bound=bound).content


def anchor_state(path: str, anchor: dict[str, Any], files: _WorkingFiles) -> str:
    data = files.read(path)
    if data is None:
        return "stale:path-absent"
    same_blob = files.blob_id(path, data) == anchor.get("blob")
    locator = anchor.get("locator")
    lean_symbol = (
        isinstance(locator, dict)
        and locator.get("kind") == "symbol"
        and grammars.grammar_of(path) == grammars.LEAN
    )
    if same_blob and not lean_symbol:
        return "current"
    cached_lines, cached_bound = files.locate_inputs(path, data, locator)
    result = _locate(path, data, anchor["locator"], lines=cached_lines, bound=cached_bound)
    if result.scope_uncertain:
        return _UNVERIFIABLE
    if same_blob:
        return "current"
    if result.content is None:
        return "stale:unresolved"
    return "current" if content_identity(result.content) == anchor.get("content") else "stale"


_MALFORMED: Final = (AttributeError, KeyError, TypeError, ValueError)
"""What reading a sidecar that is not valid JSON, or not shaped as a sidecar, raises."""


def _is_valid_onboarding_sidecar_path(only: str) -> bool:
    if "\\" in only:
        return False
    pure = PurePosixPath(only)
    return not (
        pure.is_absolute()
        or only != pure.as_posix()
        or len(pure.parts) < 2
        or pure.parts[0] != "onboarding"
        or any(part in {".", ".."} for part in pure.parts)
        or not only.endswith(".json")
        or only.endswith(".index.json")
    )


def _single_sidecar(
    memory_root: Path, unreadable: list[str], only: str
) -> Iterator[tuple[str, dict[str, Any]]]:
    if not _is_valid_onboarding_sidecar_path(only):
        return
    sidecar = memory_root / only
    if not sidecar.is_file():
        return
    try:
        document = parse_json(sidecar.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError):
        unreadable.append(only)
        return
    if isinstance(document, dict) and "references" in document:
        yield only, document


def _sidecars(
    memory_root: Path, unreadable: list[str], only: str | None = None
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Every sidecar with a references map (or the one ``only`` names), parsed.

    A sidecar that is not valid JSON is named in ``unreadable`` and skipped: the knowledge validator
    refuses it by its own rule, and the reference check and the fixer never raise on it. A sidecar
    with an empty references map is still yielded: the fixer and the conversion toolchain visit it
    to author references, while counting consumers decide what counts (L44-C1-08).
    """

    if only is not None:
        yield from _single_sidecar(memory_root, unreadable, only)
        return

    onboarding = memory_root / "onboarding"
    for sidecar in sorted(onboarding.rglob("*.json")):
        relative = sidecar.relative_to(memory_root).as_posix()
        if relative.endswith(".index.json") or not sidecar.is_file():
            continue
        try:
            document = parse_json(sidecar.read_text(encoding="utf-8"))
        except (ValueError, UnicodeDecodeError):
            unreadable.append(relative)
            continue
        if isinstance(document, dict) and "references" in document:
            yield relative, document


def _anchor_targets(document: dict[str, Any]) -> Iterator[tuple[str, int, dict[str, Any]]]:
    own = document.get("path") if document.get("schema") == "ar-onboarding-file/v1" else None
    for number, reference in document.get("references", {}).items():
        for index, target in enumerate(reference.get("targets", [])):
            if target.get("kind") in _ANCHOR_KINDS:
                anchor = target["anchor"]
                path = anchor.get("path") or own
                if path:
                    yield f"references.{number}.targets.{index}", 0, {"path": path, **anchor}


def check_references(
    memory_root: Path, code_root: Path, *, only: str | None = None
) -> dict[str, Any]:
    """Report every reference anchor's state in the code working tree (report-only).

    ``only`` names one sidecar (memory-root relative): no other sidecar is read or reported.
    Only sidecars that actually hold references are counted or observed (L44-C1-08): a sidecar
    with an empty references map holds nothing to observe, so it is neither read nor
    unreadable here (the fixer still visits it to author references). A sidecar whose
    references name only non-code targets is counted, while its anchors stay out of the
    observed code/test counts. A sidecar whose references cannot be read as targets is named
    in ``unreadableSidecars`` and excluded from every count.
    """

    with grammars.repository_language_set_scope(code_root), extents.definition_scope():
        files = _active_working_files(code_root)
        states: Counter[str] = Counter()
        reports: list[dict[str, Any]] = []
        unreadable: list[str] = []
        sidecars_read = 0
        for relative, document in _sidecars(memory_root, unreadable, only):
            if not document.get("references"):
                continue
            try:
                observed = [
                    (field_name, anchor, anchor_state(anchor["path"], anchor, files))
                    for field_name, _, anchor in _anchor_targets(document)
                ]
            except _MALFORMED:
                unreadable.append(relative)
                continue
            sidecars_read += 1
            for field_name, anchor, state in observed:
                states[state.split(":")[0]] += 1
                if state != "current":
                    reports.append(_reference_report(relative, field_name, anchor, state))
    return {
        "ok": True,
        "check": STALE_REFERENCE_CHECK,
        "status": "converted",
        "findingCount": 0,
        "findings": [],
        "reportOnlyFindings": reports,
        "states": dict(sorted(states.items())),
        "sidecarCount": sidecars_read,
        "unreadableSidecars": unreadable,
    }


def _reference_report(
    relative: str, field_name: str, anchor: dict[str, Any], state: str
) -> dict[str, Any]:
    target = anchor["path"]
    label = f"{relative}: {field_name}: reference target {target}"
    if state == _UNVERIFIABLE:
        name = anchor["locator"]["name"]
        message = (
            f"{label} is unverifiable because the scope of Lean symbol {name!r} is uncertain. "
            f"{extents.LEAN_SCOPE_EXPLANATION}"
        )
    else:
        message = f"{label} is {state}; refresh it through the onboarding gate (MIK-R30)"
    return {
        "check": STALE_REFERENCE_CHECK,
        "path": relative,
        "field": field_name,
        "target": target,
        "state": state,
        "message": message,
    }


@dataclass(frozen=True)
class _ResolvedSource:
    data: bytes
    blob: str
    lines: Sequence[bytes] | None = None
    bound: Mapping[str, list[extents.Extent]] | None = None


def _refresh_resolved(
    path: str,
    anchor: dict[str, Any],
    source: _ResolvedSource,
) -> dict[str, Any] | None:
    if source.blob == anchor.get("blob"):
        return None
    locator = dict(anchor["locator"])
    found = located(path, source.data, locator, lines=source.lines, bound=source.bound)
    if found is not None and content_identity(found) == anchor.get("content"):
        return {**anchor, "blob": source.blob}
    if locator.get("kind") != "line_range":
        return None
    old_length = int(locator["end"]) - int(locator["start"]) + 1
    split_lines = blob_lines(source.data) if source.lines is None else source.lines
    matches = [
        start
        for start in range(1, len(split_lines) - old_length + 2)
        if content_identity(b"".join(split_lines[start - 1 : start - 1 + old_length]))
        == anchor.get("content")
    ]
    if len(matches) != 1:
        return None
    start = matches[0]
    moved = {"kind": "line_range", "start": start, "end": start + old_length - 1}
    return {**anchor, "locator": moved, "blob": source.blob}


def refreshed_anchor(
    path: str,
    anchor: dict[str, Any],
    data: bytes,
    *,
    lines: Sequence[bytes] | None = None,
    bound: Mapping[str, list[extents.Extent]] | None = None,
) -> dict[str, Any] | None:
    """The anchor re-recorded at ``data`` when only mechanical fields moved, else ``None``.

    This is the shipped repair rule: :func:`_refresh_document` applies exactly what it returns, and
    the reference census (:mod:`agents_remember.memory_quality.reference_anchors`) asks it rather than
    deciding for itself, so a worklist can never promise a mechanical repair the fixer refuses or
    send a mechanically repairable target to judgment (MIK-R198 rule 2).
    """

    return _refresh_resolved(path, anchor, _ResolvedSource(data, git_blob_id(data), lines, bound))


def _refresh_target(
    target: dict[str, Any], own: str | None, files: _WorkingFiles, *, mutate: bool = True
) -> bool:
    if target.get("kind") not in _ANCHOR_KINDS:
        return False
    anchor = target["anchor"]
    path = anchor.get("path") or own
    data = files.read(path) if path else None
    if not path or data is None:
        return False
    blob = files.blob_id(path, data)
    if blob == anchor.get("blob"):
        return False
    cached_lines, cached_bound = files.locate_inputs(path, data, anchor.get("locator"))
    updated = _refresh_resolved(
        path,
        anchor,
        _ResolvedSource(data, blob, cached_lines, cached_bound),
    )
    if updated is None:
        return False
    if mutate:
        target["anchor"] = updated
    return True


def _refresh_document(
    document: dict[str, Any], files: _WorkingFiles, *, mutate: bool = True
) -> int:
    """Re-record the mechanically moved anchors of one sidecar in place; return how many."""

    own = document.get("path") if document.get("schema") == "ar-onboarding-file/v1" else None
    return sum(
        1
        for reference in document.get("references", {}).values()
        for target in reference.get("targets", [])
        if _refresh_target(target, own, files, mutate=mutate)
    )


def _observe_stale(
    relative: str, document: dict[str, Any], files: _WorkingFiles
) -> list[dict[str, Any]]:
    if not document.get("references"):
        return []
    try:
        observed = [
            (field_name, anchor, anchor_state(anchor["path"], anchor, files))
            for field_name, _, anchor in _anchor_targets(document)
        ]
    except _MALFORMED:
        return []
    return [
        _reference_report(relative, field_name, anchor, state)
        for field_name, anchor, state in observed
        if state != "current"
    ]


def fix_references(
    memory_root: Path,
    code_root: Path,
    *,
    dry_run: bool = False,
    only: str | None = None,
    exclude: Collection[str] = (),
) -> dict[str, Any]:
    """Re-record mechanically moved reference anchors; leave every stale one to the curator.

    ``only`` names one sidecar (memory-root relative): no other sidecar is read, rewritten or
    reported, so ``stale`` then lists that document's stale references and nothing else (L37 P1c,
    C1: it listed the whole tree's). A sidecar that cannot be read as one is named in
    ``unreadableSidecars``, never rewritten, and makes the run not ``ok``; the others are still
    fixed.

    ``exclude`` names sidecars (memory-root relative) the run must not touch at all: neither
    read, rewritten, reported in ``rewrittenSidecars``, nor counted unreadable. The converted
    fixer passes the sidecars its authoring stage refused, so nothing of a refused card is
    written by either stage (MIK-R45 failure behavior).
    """

    excluded = set(exclude)
    with grammars.repository_language_set_scope(code_root), extents.definition_scope():
        files = _active_working_files(code_root)
        rewritten: list[str] = []
        unreadable: list[str] = []
        stale: list[dict[str, Any]] = []
        refreshed = 0
        for relative, document in _sidecars(memory_root, unreadable, only):
            if relative in excluded:
                stale.extend(_observe_stale(relative, document, files))
                continue
            try:
                count = _refresh_document(document, files, mutate=not dry_run)
            except _MALFORMED:
                unreadable.append(relative)
                continue
            if count:
                refreshed += count
                rewritten.append(relative)
                if not dry_run:
                    (memory_root / relative).write_text(canonical_text(document), encoding="utf-8")
            stale.extend(_observe_stale(relative, document, files))
    return {
        "ok": not unreadable,
        "status": "converted",
        "dryRun": dry_run,
        "refreshedAnchors": refreshed,
        "rewrittenSidecars": rewritten,
        "unreadableSidecars": unreadable,
        "stale": stale,
    }
