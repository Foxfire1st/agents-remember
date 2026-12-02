"""The ``ar-curation-bundle/v1`` builder (one run's worklist, normalized and content-addressed).

A bundle is a deterministic, read-only projection of one worklist run: the worklist's own items,
the full prose of every invariant and family they name, and the exact unified diff of every hunk
that touches a linked item or stayed unexplained. Nothing here decides anything -- every fact comes
from :mod:`agents_remember.application.knowledge_worklist` (kept 1:1 with ``knowledge_worklist``
and the gate), and the only bytes this module adds are diff text clamped to a byte budget.

**Shape.** ``invariantCatalog`` and ``familyCatalog`` hold each record's prose once; ``linkedItems``
holds one record per touched/stale invariant worklist item, in the worklist's order, with the
hunks its anchors intersect; ``unexplainedHunks`` holds one record per unlinked hunk (or non-text
change). Every count in ``summary`` is a whole-population count, and a complete bundle never drops
an item: the byte cap only clamps ``diffText`` strings.

**Digest.** ``bundleDigest`` is computed over the canonical pre-insertion JSON payload and the
pre-insertion Markdown body, then inserted into both. It never covers itself, and a verifier
recomputes it by removing ``bundleDigest`` from the JSON and the first comment line from the
Markdown.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from agents_remember.application.knowledge_worklist.code import BLOB_DIFF_ARGS, CodeTrees, Hunk
from agents_remember.application.knowledge_worklist.compute import WorklistRun
from agents_remember.application.knowledge_worklist.knowledge import KnowledgeSide
from agents_remember.application.knowledge_worklist.linkage import LinkedHunk
from agents_remember.kernel.canonical_json import (
    canonical_json_bytes,
    prefixed_sha256_digest,
)
from agents_remember.kernel.git_command import (
    GIT_METADATA_TIMEOUT_SECONDS,
    GitRunnerOptions,
    run_git,
)
from agents_remember.models.knowledge_files.anchor_content import (
    content_identity,
    range_bytes,
)
from agents_remember.models.knowledge_files.records import record_status
from agents_remember.models.knowledge_files.sidecars import ProofEntry, RealizationEntry
from agents_remember.models.knowledge_files.unexplained import ABSENT, hunk_subject

from .render_md import render_curation_bundle_markdown

__all__ = [
    "BUNDLE_SCHEMA",
    "DEFAULT_CONTEXT_LINES",
    "DEFAULT_MAX_BUNDLE_BYTES",
    "DEFAULT_MAX_HUNK_BYTES",
    "BuiltBundle",
    "BundleInputs",
    "CurationBundleUnreadable",
    "build_curation_bundle",
    "build_incomplete_bundle",
]

BUNDLE_SCHEMA: Final = "ar-curation-bundle/v1"
DEFAULT_CONTEXT_LINES: Final = 3
DEFAULT_MAX_HUNK_BYTES: Final = 64 * 1024
DEFAULT_MAX_BUNDLE_BYTES: Final = 4 * 1024 * 1024
_DIGEST_PREFIX: Final = "sha256:"
_CLAMPED: Final = "[diff clamped]"
_METADATA_CAP: Final = "the bundle metadata alone exceeds the byte cap"
_HUNK_HEADER: Final = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class CurationBundleUnreadable(ValueError):
    """A comparison input the bundle needs cannot be read: which one, and why."""

    def __init__(self, input_name: str, detail: str) -> None:
        super().__init__(detail)
        self.input = input_name
        self.detail = detail


@dataclass(frozen=True)
class BundleInputs:
    """Everything one bundle is a function of: the run, its sides, and the read's own bounds."""

    code: CodeTrees
    run: WorklistRun
    base: KnowledgeSide
    candidate: KnowledgeSide
    git_meta: Mapping[str, Any]
    context_lines: int = DEFAULT_CONTEXT_LINES
    max_hunk_bytes: int = DEFAULT_MAX_HUNK_BYTES
    max_bundle_bytes: int = DEFAULT_MAX_BUNDLE_BYTES


@dataclass(frozen=True)
class BuiltBundle:
    """One built bundle: its document, both serialized files, and its non-self-referential digest."""

    document: dict[str, Any]
    markdown: str
    json_bytes: bytes
    markdown_bytes: bytes
    digest: str

    @property
    def digest_hex(self) -> str:
        return self.digest.removeprefix(_DIGEST_PREFIX)


def build_curation_bundle(inputs: BundleInputs) -> BuiltBundle:
    """Build one complete (or honestly incomplete) bundle from ``inputs``."""

    worklist = inputs.run.document
    if worklist.get("state") != "complete":
        return _incomplete_from_worklist(inputs)
    try:
        payload = _payload(inputs, worklist)
        payload = _clamped(payload, inputs)
    except CurationBundleUnreadable as error:
        return build_incomplete_bundle(inputs.git_meta, [(error.input, error.detail)])
    if payload is None:
        return build_incomplete_bundle(inputs.git_meta, [("bundle metadata", _METADATA_CAP)])
    body = render_curation_bundle_markdown(payload)
    digest = prefixed_sha256_digest({"json": payload, "markdown": body})
    document = {**payload, "bundleDigest": digest}
    markdown = f"<!-- bundleDigest: {digest} -->\n{body}"
    json_bytes = (canonical_text(document)).encode("utf-8")
    return BuiltBundle(document, markdown, json_bytes, markdown.encode("utf-8"), digest)


def canonical_text(document: Mapping[str, Any]) -> str:
    """One bundle document as stable, human-readable JSON (sorted keys, one trailing newline)."""

    return json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def build_incomplete_bundle(
    git_meta: Mapping[str, Any], incomplete: Sequence[tuple[str, str]]
) -> BuiltBundle:
    """The one representation of unreadable input: ``incomplete``, naming it, with no items."""

    payload = {
        "schema": BUNDLE_SCHEMA,
        "state": "incomplete",
        "incomplete": [{"input": name, "detail": detail} for name, detail in incomplete],
        "truncated": False,
        "truncationReason": None,
        "gitMeta": dict(git_meta),
        "summary": _empty_summary(),
        "invariantCatalog": {},
        "familyCatalog": {},
        "linkedItems": [],
        "unexplainedHunks": [],
    }
    body = render_curation_bundle_markdown(payload)
    digest = prefixed_sha256_digest({"json": payload, "markdown": body})
    document = {**payload, "bundleDigest": digest}
    markdown = f"<!-- bundleDigest: {digest} -->\n{body}"
    json_bytes = (canonical_text(document)).encode("utf-8")
    return BuiltBundle(document, markdown, json_bytes, markdown.encode("utf-8"), digest)


def _incomplete_from_worklist(inputs: BundleInputs) -> BuiltBundle:
    missing = inputs.run.document.get("incomplete") or []
    pairs = [
        (str(one.get("input", "input")), str(one.get("detail", "")))
        for one in missing
        if isinstance(one, Mapping)
    ]
    return build_incomplete_bundle(
        inputs.git_meta, pairs or [("worklist", "the worklist is incomplete")]
    )


def _empty_summary() -> dict[str, int]:
    return {
        "changedFiles": 0,
        "totalHunks": 0,
        "linkedHunks": 0,
        "unexplainedHunkCount": 0,
        "unexplainedFileCount": 0,
        "touchedInvariants": 0,
        "staleInvariants": 0,
        "reachedFamilies": 0,
        "linkedItemCount": 0,
    }


def _mapping(value: Any) -> Mapping[str, Any]:
    """``value`` as a mapping, or an empty one: the worklist document is untrusted JSON."""

    return value if isinstance(value, Mapping) else {}


# --------------------------------------------------------------------------------------------------
# Payload
# --------------------------------------------------------------------------------------------------


def _payload(inputs: BundleInputs, worklist: Mapping[str, Any]) -> dict[str, Any]:
    """The pre-digest payload: summary counts, normalized catalogs, items and hunks."""

    reader = _DiffReader(inputs.code, inputs.context_lines)
    items = [one for one in worklist.get("items") or () if isinstance(one, Mapping)]
    linked = _linked_items(inputs, items, reader)
    unexplained = _unexplained_records(inputs, items, reader)
    invariants = {one["invariantId"] for one in linked}
    families = _reached_families(items, invariants, inputs)
    return {
        "schema": BUNDLE_SCHEMA,
        "state": "complete",
        "incomplete": [],
        "truncated": False,
        "truncationReason": None,
        "gitMeta": dict(inputs.git_meta),
        "summary": _summary(worklist, linked, unexplained),
        "invariantCatalog": _invariant_catalog(inputs, invariants),
        "familyCatalog": _family_catalog(inputs, families),
        "linkedItems": linked,
        "unexplainedHunks": unexplained,
    }


def _summary(
    worklist: Mapping[str, Any],
    linked: Sequence[Mapping[str, Any]],
    unexplained: Sequence[Mapping[str, Any]],
) -> dict[str, int]:
    changes = [one for one in worklist.get("changes") or () if isinstance(one, Mapping)]
    hunks = [hunk for change in changes for hunk in change.get("hunks") or ()]
    touched = sum(1 for one in linked if one["worklistItemKind"] == "touched_invariant")
    stale = sum(1 for one in linked if one["worklistItemKind"] == "stale_invariant")
    reached = len(
        [one for one in worklist.get("items") or () if one.get("kind") == "reached_family"]
    )
    return {
        "changedFiles": len(changes),
        "totalHunks": len(hunks),
        "linkedHunks": sum(1 for hunk in hunks if hunk.get("linked")),
        "unexplainedHunkCount": sum(
            1 for one in unexplained if one["worklistItemKind"] == "unexplained_hunk"
        ),
        "unexplainedFileCount": sum(
            1 for one in unexplained if one["worklistItemKind"] == "unexplained_file"
        ),
        "touchedInvariants": touched,
        "staleInvariants": stale,
        "reachedFamilies": reached,
        "linkedItemCount": len(linked),
    }


def _linked_items(
    inputs: BundleInputs,
    items: Sequence[Mapping[str, Any]],
    reader: _DiffReader,
) -> list[dict[str, Any]]:
    """One record per touched/stale item, with the hunks its anchors intersect."""

    by_entry = _hunks_by_entry(inputs.run.hunks)
    linked: list[dict[str, Any]] = []
    for item in items:
        kind = str(item.get("kind"))
        if kind not in {"touched_invariant", "stale_invariant"}:
            continue
        facts = _mapping(item.get("facts"))
        entries = [one for one in facts.get("entries") or () if isinstance(one, Mapping)]
        anchors = [_anchor(inputs.base, one, kind) for one in entries]
        hunks = _item_hunks(
            [one["entryId"] for one in anchors], by_entry, reader, inputs.max_hunk_bytes
        )
        invariant = str(item.get("subject"))
        linked.append(
            {
                "worklistItemId": item.get("id"),
                "worklistItemKind": kind,
                "invariantId": invariant,
                "planning": item.get("planning"),
                "satisfiedBy": item.get("satisfiedBy"),
                "hasDiffHunks": bool(hunks),
                "anchors": anchors,
                "hunks": hunks,
            }
        )
    return linked


def _hunks_by_entry(hunks: Sequence[LinkedHunk]) -> dict[str, list[LinkedHunk]]:
    grouped: dict[str, list[LinkedHunk]] = {}
    for one in hunks:
        for entry_id in one.before | one.after:
            grouped.setdefault(entry_id, []).append(one)
    return grouped


def _item_hunks(
    entry_ids: Sequence[str],
    by_entry: Mapping[str, list[LinkedHunk]],
    reader: _DiffReader,
    max_hunk_bytes: int,
) -> list[dict[str, Any]]:
    unique: dict[tuple[str, Hunk], LinkedHunk] = {}
    for entry_id in entry_ids:
        for one in by_entry.get(entry_id, ()):
            unique[(one.path, one.hunk)] = one
    ordered = sorted(unique.values(), key=lambda one: (one.path, one.hunk))
    return [_hunk_document(reader, max_hunk_bytes, one) for one in ordered]


def _hunk_document(reader: _DiffReader, max_hunk_bytes: int, one: LinkedHunk) -> dict[str, Any]:
    base_identity = reader.changed_identity(one.path, "base", one.hunk)
    candidate_identity = reader.changed_identity(one.path, "candidate", one.hunk)
    text, truncated = _clamp(reader.text(one.path, one.hunk), max_hunk_bytes)
    return {
        "path": one.path,
        "status": one.status,
        "hunkSubject": hunk_subject(one.path, base_identity, candidate_identity),
        "baseSpan": [one.hunk.old_start, one.hunk.old_count],
        "candidateSpan": [one.hunk.new_start, one.hunk.new_count],
        "baseSha256": base_identity,
        "candidateSha256": candidate_identity,
        "deleteOnly": one.hunk.new_count == 0,
        "diffText": text,
        "contextLines": reader.context_lines,
        "diffTruncated": truncated,
    }


def _anchor(base: KnowledgeSide, entry: Mapping[str, Any], item_kind: str) -> dict[str, Any]:
    """One worklist entry fact as the bundle's anchor record, completed from the K_B entry."""

    entry_id = str(entry.get("id"))
    indexed = base.entries.get(entry_id)
    model = None if indexed is None else indexed.entry
    recorded = {} if model is None else model.anchor.to_document()
    locator = recorded.get("locator")
    recorded_blob = recorded.get("blob") or entry.get("entryBlob")
    before = _mapping(entry.get("base"))
    after = _mapping(entry.get("candidate"))
    base_blob = before.get("blob") or entry.get("baseBlob")
    entry_class = entry.get("class")
    if entry_class is None:
        entry_class = "stale_at_base" if item_kind == "stale_invariant" else None
    return {
        "entryId": entry_id,
        "entryKind": entry.get("kind") or _entry_kind(model),
        "path": entry.get("path"),
        "entryClass": entry_class,
        "locator": locator,
        "recordedBlob": recorded_blob,
        "recordedBlobMatchesBase": (
            None if base_blob in (None, ABSENT) else recorded_blob == base_blob
        ),
        "baseSpan": _span(before),
        "candidateSpan": _span(after),
        "renamedTo": entry.get("renamedTo"),
        "uniqueMatch": entry.get("uniqueMatch"),
    }


def _entry_kind(model: Any) -> str | None:
    if isinstance(model, RealizationEntry):
        return "realization"
    if isinstance(model, ProofEntry):
        return "proof"
    return None


def _span(side: Mapping[str, Any]) -> list[int] | None:
    lines = side.get("lines")
    if isinstance(lines, Sequence) and len(lines) == 2:
        return [int(lines[0]), int(lines[1])]
    return None


def _unexplained_records(
    inputs: BundleInputs,
    items: Sequence[Mapping[str, Any]],
    reader: _DiffReader,
) -> list[dict[str, Any]]:
    """One record per unlinked hunk position, and one per unlinked non-text change."""

    by_subject = {(str(one.path), one.hunk): one for one in inputs.run.hunks}
    records: list[dict[str, Any]] = []
    for item in items:
        kind = str(item.get("kind"))
        if kind not in {"unexplained_hunk", "unexplained_file"}:
            continue
        facts = _mapping(item.get("facts"))
        coverage = _mapping(facts.get("coverage"))
        group_id, members = _identical_group(facts)
        base = {
            "worklistItemId": item.get("id"),
            "worklistItemKind": kind,
            "subject": item.get("subject"),
            "rowSubject": facts.get("row"),
            "path": facts.get("path"),
            "coverageState": coverage.get("state"),
            "realizationEntries": coverage.get("realizationEntries"),
            "route": coverage.get("route"),
            "routeStatus": coverage.get("routeStatus"),
            "admits": list(facts.get("admits") or ()),
            "satisfiedBy": item.get("satisfiedBy"),
            "identicalGroupId": group_id,
            "identicalGroupMembers": members,
        }
        if kind == "unexplained_file":
            records.append(
                {
                    **base,
                    "status": facts.get("status"),
                    "content": facts.get("content"),
                    "deleteOnly": facts.get("blob") == ABSENT,
                    "baseBlob": facts.get("baseBlob"),
                    "candidateBlob": facts.get("blob"),
                }
            )
            continue
        changes = _mapping(facts.get("changedLines"))
        for span in facts.get("hunks") or ():
            if not isinstance(span, Mapping):
                continue
            hunk = _hunk_of(span)
            linked = by_subject.get((str(facts.get("path")), hunk))
            text, truncated = _clamp(
                "" if linked is None else reader.text(linked.path, linked.hunk),
                inputs.max_hunk_bytes,
            )
            records.append(
                {
                    **base,
                    "status": None if linked is None else linked.status,
                    "content": "text",
                    "deleteOnly": bool(facts.get("deleteOnly")),
                    "baseSpan": [hunk.old_start, hunk.old_count],
                    "candidateSpan": [hunk.new_start, hunk.new_count],
                    "baseSha256": changes.get("base", ABSENT),
                    "candidateSha256": changes.get("candidate", ABSENT),
                    "diffText": text,
                    "contextLines": reader.context_lines,
                    "diffTruncated": truncated,
                }
            )
    return records


def _hunk_of(span: Mapping[str, Any]) -> Hunk:
    base = span.get("base") or (0, 0)
    candidate = span.get("candidate") or (0, 0)
    return Hunk(int(base[0]), int(base[1]), int(candidate[0]), int(candidate[1]))


def _identical_group(facts: Mapping[str, Any]) -> tuple[str | None, list[str]]:
    """A deterministic group id for identical uncovered changes, or ``None`` for a single path."""

    sources = _mapping(facts.get("sourceBlobs"))
    if len(sources) < 2:
        return None, []
    members = sorted(str(path) for path in sources)
    bases = _mapping(facts.get("baseBlobs"))
    digest = prefixed_sha256_digest(
        {
            "paths": members,
            "candidateBlobs": {path: sources.get(path) for path in members},
            "baseBlobs": {path: bases.get(path) for path in members},
        }
    )
    return digest, members


def _reached_families(
    items: Sequence[Mapping[str, Any]],
    invariants: set[str],
    inputs: BundleInputs,
) -> dict[str, list[str]]:
    """Each family this bundle names, with the worklist's own reached-by reasons."""

    families: dict[str, set[str]] = {}
    for item in items:
        if item.get("kind") != "reached_family":
            continue
        facts = _mapping(item.get("facts"))
        families.setdefault(str(item.get("subject")), set()).update(
            str(why) for why in facts.get("reachedBy") or ()
        )
    for invariant in invariants:
        for side in (inputs.base, inputs.candidate):
            for family in side.families_of.get(invariant, ()):
                families.setdefault(family, set()).add(f"touched:{invariant}")
    return {family: sorted(why) for family, why in sorted(families.items())}


def _invariant_catalog(inputs: BundleInputs, invariants: set[str]) -> dict[str, Any]:
    catalog: dict[str, Any] = {}
    for invariant in sorted(invariants):
        record = inputs.candidate.invariants.get(invariant) or inputs.base.invariants.get(invariant)
        if record is None:
            continue
        catalog[invariant] = {
            "id": record.id,
            "revision": record.revision,
            "status": record_status(record) or None,
            "title": record.title,
            "statement": record.statement,
            "applicability": record.applicability,
            "conditions": list(record.conditions),
            "exclusions": list(record.exclusions),
            "familyIds": sorted(
                {
                    *inputs.base.families_of.get(invariant, ()),
                    *inputs.candidate.families_of.get(invariant, ()),
                }
            ),
        }
    return catalog


def _family_catalog(inputs: BundleInputs, families: Mapping[str, list[str]]) -> dict[str, Any]:
    catalog: dict[str, Any] = {}
    for family, reached_by in families.items():
        record = inputs.candidate.families.get(family) or inputs.base.families.get(family)
        if record is None:
            continue
        catalog[family] = {
            "id": record.id,
            "revision": record.revision,
            "status": record_status(record) or None,
            "title": record.title,
            "guarantee": record.guarantee,
            "members": list(record.members),
            "routes": list(record.routes),
            "reachedBy": reached_by,
        }
    return catalog


# --------------------------------------------------------------------------------------------------
# Byte caps: diffText only, never an item
# --------------------------------------------------------------------------------------------------


def _clamped(payload: dict[str, Any], inputs: BundleInputs) -> dict[str, Any] | None:
    """Clamp only ``diffText`` strings until the payload fits; ``None`` when metadata cannot."""

    if len(canonical_json_bytes(payload)) <= inputs.max_bundle_bytes:
        return payload
    entries = _diff_entries(payload)
    hints = [str(one.get("diffText") or "") for one in entries]
    payload["truncated"], payload["truncationReason"] = True, "diff_text_clamped"
    for one in entries:
        one["diffTruncated"] = False
        one["diffText"] = ""
    fixed = len(canonical_json_bytes(payload))
    if fixed > inputs.max_bundle_bytes:
        return None
    remaining = inputs.max_bundle_bytes - fixed
    for _ in range(12):
        share = remaining // max(len(entries), 1)
        if share <= 0:
            break
        _apply_allowance(entries, hints, share)
        size = len(canonical_json_bytes(payload))
        if size <= inputs.max_bundle_bytes:
            return payload
        remaining -= size - inputs.max_bundle_bytes
    _apply_allowance(entries, hints, 0)
    size = len(canonical_json_bytes(payload))
    return payload if size <= inputs.max_bundle_bytes else None


def _diff_entries(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Every record that carries a ``diffText``, in the bundle's deterministic order."""

    entries: list[dict[str, Any]] = []
    for item in payload.get("linkedItems") or ():
        entries.extend(hunk for hunk in item.get("hunks") or () if "diffText" in hunk)
    entries.extend(one for one in payload.get("unexplainedHunks") or () if "diffText" in one)
    return entries


def _apply_allowance(
    entries: Sequence[dict[str, Any]], hints: Sequence[str], allowance: int
) -> None:
    for one, hint in zip(entries, hints, strict=True):
        text, truncated = _clamp(hint, allowance)
        one["diffText"] = text
        one["diffTruncated"] = truncated


def _clamp(text: str, allowance: int) -> tuple[str, bool]:
    """Cut ``text`` to whole lines inside ``allowance`` bytes, marking the cut."""

    encoded = text.encode("utf-8")
    if len(encoded) <= allowance:
        return text, False
    if allowance <= 0:
        return "", True
    cut = encoded[:allowance].decode("utf-8", "ignore")
    head, newline, _ = cut.rpartition("\n")
    if not newline:
        head = cut
    return (head + "\n" if head else "") + _CLAMPED + "\n", True


# --------------------------------------------------------------------------------------------------
# Diff text
# --------------------------------------------------------------------------------------------------


@dataclass
class _DiffReader:
    """Reads one changed hunk's unified diff text with context, from the same code trees."""

    code: CodeTrees
    context_lines: int = DEFAULT_CONTEXT_LINES
    _blocks: dict[tuple[str, str | None, str | None], tuple[_Block, ...]] = field(
        default_factory=dict
    )

    def changed_identity(self, path: str, side: str, hunk: Hunk) -> str:
        """The changed lines' ``sha256`` identity on one side, the worklist's own formula."""

        blob = _blob_at(self.code, path, side)
        start, count = (
            (hunk.old_start, hunk.old_count) if side == "base" else (hunk.new_start, hunk.new_count)
        )
        if blob is None or count == 0:
            return ABSENT
        try:
            data = self.code.objects.blob(blob)
            return content_identity(range_bytes(data, start, start + count - 1))
        except Exception as error:  # a blob the store does not hold: the run cannot be complete
            raise CurationBundleUnreadable(
                "C", f"the changed lines of {path} cannot be read: {error}"
            ) from error

    def text(self, path: str, hunk: Hunk) -> str:
        """The exact unified diff of ``hunk``, with this reader's context lines."""

        blocks = self._path_blocks(path)
        for block in blocks:
            if block.covers(hunk):
                return block.text
        return self._fallback(path, hunk)

    def _path_blocks(self, path: str) -> tuple[_Block, ...]:
        base_blob = _blob_at(self.code, path, "base")
        candidate_blob = _blob_at(self.code, path, "candidate")
        key = (path, base_blob, candidate_blob)
        if key not in self._blocks:
            self._blocks[key] = self._read(path, base_blob, candidate_blob)
        return self._blocks[key]

    def _read(
        self, path: str, base_blob: str | None, candidate_blob: str | None
    ) -> tuple[_Block, ...]:
        if base_blob is None or candidate_blob is None:
            return ()
        try:
            # The worklist's own pinned diff flags, with this reader's context width. Deriving
            # them from BLOB_DIFF_ARGS keeps the prefix options (and every other pinned choice)
            # in one place, so a context read can never drift from the hunks it explains.
            flags = [flag for flag in BLOB_DIFF_ARGS if not flag.startswith("--unified=")]
            result = run_git(
                self.code.repository,
                [*flags, f"--unified={self.context_lines}", base_blob, candidate_blob],
                GitRunnerOptions(
                    timeout=GIT_METADATA_TIMEOUT_SECONDS,
                    identity={"GIT_DIFF_OPTS": ""},
                    object_inputs=self.code.objects.object_inputs,
                ),
            )
        except Exception as error:
            raise CurationBundleUnreadable(
                "C", f"the diff of {path} cannot be read: {error}"
            ) from error
        if result.returncode != 0:
            raise CurationBundleUnreadable(
                "C",
                f"the diff of {path} cannot be read: {result.stderr.strip() or 'git diff failed'}",
            )
        return _parse_blocks(result.stdout)

    def _fallback(self, path: str, hunk: Hunk) -> str:
        """The zero-context text of ``hunk`` when no context block covers it."""

        base_blob = _blob_at(self.code, path, "base")
        candidate_blob = _blob_at(self.code, path, "candidate")
        old = _lines(self.code, base_blob)
        new = _lines(self.code, candidate_blob)
        removed = old[hunk.old_start - 1 : hunk.old_start - 1 + hunk.old_count]
        added = new[hunk.new_start - 1 : hunk.new_start - 1 + hunk.new_count]
        header = f"@@ -{hunk.old_start},{hunk.old_count} +{hunk.new_start},{hunk.new_count} @@"
        return (
            "\n".join([header, *(f"-{line}" for line in removed), *(f"+{line}" for line in added)])
            + "\n"
        )


@dataclass(frozen=True)
class _Block:
    """One context diff hunk: both sides' spans and the exact text Git printed for it."""

    old_start: int
    old_count: int
    new_start: int
    new_count: int
    text: str

    def covers(self, hunk: Hunk) -> bool:
        return _contains(self.old_start, self.old_count, hunk.old_start, hunk.old_count) and (
            _contains(self.new_start, self.new_count, hunk.new_start, hunk.new_count)
        )


def _contains(start: int, count: int, inner_start: int, inner_count: int) -> bool:
    if inner_count == 0:
        # A pure insertion sits *between* lines, so its position is the boundary before
        # ``inner_start``: an insertion before line 1 (old_start=0) is the block's left edge.
        return start - 1 <= inner_start <= start + count
    return start <= inner_start and inner_start + inner_count - 1 <= start + count - 1


def _parse_blocks(output: str) -> tuple[_Block, ...]:
    blocks: list[_Block] = []
    current: list[str] | None = None
    header: tuple[int, int, int, int] | None = None
    for line in output.splitlines():
        matched = _HUNK_HEADER.match(line)
        if matched is not None:
            if current is not None and header is not None:
                blocks.append(_Block(*header, "\n".join(current) + "\n"))
            old_start, old_count, new_start, new_count = matched.groups()
            header = (
                int(old_start),
                _count(old_count),
                int(new_start),
                _count(new_count),
            )
            current = [line]
            continue
        if current is not None:
            current.append(line)
    if current is not None and header is not None:
        blocks.append(_Block(*header, "\n".join(current) + "\n"))
    return tuple(blocks)


def _count(value: str | None) -> int:
    return 1 if value is None else int(value)


def _blob_at(code: CodeTrees, path: str, side: str) -> str | None:
    tree = code.base() if side == "base" else code.candidate()
    return tree.get(path)


def _lines(code: CodeTrees, blob: str | None) -> list[str]:
    if blob is None:
        return []
    try:
        return [
            line.decode("utf-8", "surrogateescape").removesuffix("\n").removesuffix("\r")
            for line in code.objects.blob_lines(blob)
        ]
    except Exception as error:
        raise CurationBundleUnreadable(
            "C", f"the code blob {blob} cannot be read: {error}"
        ) from error
