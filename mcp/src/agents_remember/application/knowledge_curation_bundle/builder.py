"""The ``ar-curation-bundle/v1`` builder (one run's worklist, normalized and content-addressed).

A bundle is a deterministic, read-only projection of one worklist run: the worklist's own items,
the full prose of every invariant and family they name, and the exact unified diff of every hunk
that touches a linked item or stayed unexplained. Nothing here decides anything -- every fact comes
from :mod:`agents_remember.application.knowledge_worklist` (kept 1:1 with ``knowledge_worklist``
and the gate), and the only bytes this module adds are diff text clamped to a byte budget.

**Shape.** ``invariantCatalog`` and ``familyCatalog`` hold each record's prose once
(``familyCatalog`` entries also emit ``baseMembers`` whenever the candidate family's member set
differs from base ``K_B``, omitting it when unchanged); ``linkedItems`` holds one record per
touched/stale invariant worklist item, in the worklist's order, with its base and prior-pass
knowledge-change anchors (``added``, ``retired``, ``reanchored``) and the hunks they intersect;
``unexplainedHunks`` holds one record per unlinked hunk (or non-text change). Every count in
``summary`` is a whole-population count, and a complete bundle never drops an item: the byte cap
only clamps ``diffText`` strings.

**Digest.** ``bundleDigest`` is computed over the canonical pre-insertion JSON payload and the
pre-insertion Markdown body, then inserted into both. It never covers itself, and a verifier
recomputes it by removing ``bundleDigest`` from the JSON and the first comment line from the
Markdown.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from agents_remember.application.knowledge_worklist.code import CodeTrees, Hunk
from agents_remember.application.knowledge_worklist.compute import WorklistRun
from agents_remember.application.knowledge_worklist.knowledge import KnowledgeSide
from agents_remember.application.knowledge_worklist.linkage import LinkedHunk
from agents_remember.application.verification_impact import (
    FormalImpactOptions,
    TreeFormalGraphView,
    analyze_formal_impact,
)
from agents_remember.kernel.canonical_json import (
    canonical_json_bytes,
    prefixed_sha256_digest,
)
from agents_remember.kernel.git_command import (
    GIT_METADATA_TIMEOUT_SECONDS,
    GitRunnerOptions,
    run_git_bytes,
)
from agents_remember.models.knowledge_files.records import (
    FamilyRecord,
    InvariantRecord,
    record_status,
)
from agents_remember.models.knowledge_files.sidecars import ProofEntry, RealizationEntry
from agents_remember.models.knowledge_files.unexplained import ABSENT, hunk_subject

from .diff_reader import (
    DEFAULT_CONTEXT_LINES,
    CurationBundleUnreadable,
    DiffReader,
)
from .obligations import (
    ObligationContext,
    build_obligations,
    degraded_obligations,
    empty_obligations,
    obligation_summary_counts,
)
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
DEFAULT_MAX_HUNK_BYTES: Final = 64 * 1024
DEFAULT_MAX_BUNDLE_BYTES: Final = 4 * 1024 * 1024
_DIGEST_PREFIX: Final = "sha256:"
_CLAMPED: Final = "[diff clamped]"
_METADATA_CAP: Final = "the bundle metadata alone exceeds the byte cap"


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
    obligations_context: ObligationContext | None = None
    memory_worktree: Path | None = None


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
        "obligations": empty_obligations(),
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
        "otherWorklistItems": 0,
        "advisoryWorklistItems": 0,
        "staleReferenceAnchors": 0,
        "repairableReferenceAnchors": 0,
        "judgmentReferenceAnchors": 0,
        "blockingDeferrals": 0,
        "warningDeferrals": 0,
        "touchedStaleDependents": 0,
        "unrelatedStaleDependents": 0,
    }


def _mapping(value: Any) -> Mapping[str, Any]:
    """``value`` as a mapping, or an empty one: the worklist document is untrusted JSON."""

    return value if isinstance(value, Mapping) else {}


# --------------------------------------------------------------------------------------------------
# Payload
# --------------------------------------------------------------------------------------------------


def _payload(inputs: BundleInputs, worklist: Mapping[str, Any]) -> dict[str, Any]:
    """The pre-digest payload: summary counts, normalized catalogs, items, hunks and obligations."""

    reader = DiffReader(inputs.code, inputs.context_lines)
    items = [one for one in worklist.get("items") or () if isinstance(one, Mapping)]
    linked = _linked_items(inputs, items, reader)
    unexplained = _unexplained_records(inputs, items, reader)
    invariants = {one["invariantId"] for one in linked}
    families = _reached_families(items, invariants, inputs)
    try:
        obligations = build_obligations(
            worklist,
            inputs.base,
            inputs.candidate,
            inputs.code,
            _obligation_context(inputs),
        )
    except (
        CurationBundleUnreadable,
        OSError,
        RuntimeError,
        ValueError,
        subprocess.SubprocessError,
    ) as error:
        obligations = degraded_obligations(str(error))
    payload: dict[str, Any] = {
        "schema": BUNDLE_SCHEMA,
        "state": "complete",
        "incomplete": [],
        "truncated": False,
        "truncationReason": None,
        "gitMeta": dict(inputs.git_meta),
        "summary": _summary(worklist, linked, unexplained, obligations),
        "invariantCatalog": _invariant_catalog(inputs, invariants),
        "familyCatalog": _family_catalog(inputs, families),
        "linkedItems": linked,
        "unexplainedHunks": unexplained,
        "obligations": obligations,
    }
    formal_impact = _formal_impact(inputs, worklist)
    if formal_impact is not None:
        payload["formalImpact"] = formal_impact
    return payload


def _git_source_reader(
    repository: Path | None, treeish: str | None
) -> Callable[[str], bytes | None] | None:
    if repository is None or not treeish:
        return None

    def _read(path: str) -> bytes | None:
        try:
            result = run_git_bytes(
                repository,
                ["cat-file", "blob", f"{treeish}:{path}"],
                GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return result.stdout if result.returncode == 0 else None

    return _read


def _cand_source_reader(inputs: BundleInputs) -> Callable[[str], bytes | None] | None:
    if inputs.memory_worktree is not None and inputs.memory_worktree.is_dir():
        root = inputs.memory_worktree

        def _read_disk(path: str) -> bytes | None:
            target = root / path
            try:
                return target.read_bytes() if target.is_file() else None
            except OSError:
                return None

        return _read_disk
    meta = inputs.git_meta
    raw_repo = meta.get("memoryRepository")
    raw_tree = meta.get("memoryCandidateTree")
    return _git_source_reader(
        Path(str(raw_repo)) if raw_repo else None,
        str(raw_tree) if raw_tree else None,
    )


def _formal_impact(inputs: BundleInputs, worklist: Mapping[str, Any]) -> dict[str, Any] | None:
    """Zero-SQLite formal dependency impact over ``inputs.base`` and ``inputs.candidate``."""

    meta = inputs.git_meta
    raw_repo = meta.get("memoryRepository")
    mem_repo = Path(str(raw_repo)) if raw_repo else None
    raw_base = meta.get("memoryBaseCommit")
    base_reader = _git_source_reader(mem_repo, str(raw_base) if raw_base else None)
    cand_reader = _cand_source_reader(inputs)
    base_view = TreeFormalGraphView.from_knowledge_side(inputs.base, read_source_bytes=base_reader)
    cand_view = TreeFormalGraphView.from_knowledge_side(
        inputs.candidate, read_source_bytes=cand_reader
    )
    if not (base_view.all_claims() or cand_view.all_claims()):
        return None
    changed_paths = {
        str(change["path"])
        for change in worklist.get("changes") or ()
        if isinstance(change, Mapping) and isinstance(change.get("path"), str)
    }
    try:
        code_blobs = inputs.code.candidate()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        code_blobs = None
    report = analyze_formal_impact(
        base=base_view,
        candidate=cand_view,
        changed_code_paths=changed_paths,
        options=FormalImpactOptions(candidate_code_blobs=code_blobs),
    )
    return report.to_bundle_summary() if report.has_formal_surface else None


def _obligation_context(inputs: BundleInputs) -> ObligationContext:
    if inputs.obligations_context is not None:
        return inputs.obligations_context
    meta = inputs.git_meta
    raw_owner = meta.get("owner")
    owner = str(raw_owner) if isinstance(raw_owner, str) and raw_owner else None
    raw_mem_repo = meta.get("memoryRepository")
    mem_repo = Path(str(raw_mem_repo)) if raw_mem_repo else Path(".")
    raw_mem_tree = meta.get("memoryCandidateTree")
    mem_tree = str(raw_mem_tree) if raw_mem_tree else inputs.candidate.key
    return ObligationContext(
        owner=owner,
        coordination_root=None,
        repo_name=None,
        base_code_commit=str(meta.get("baseCommit") or ""),
        memory_repository=mem_repo,
        memory_tree=mem_tree,
    )


def _summary(
    worklist: Mapping[str, Any],
    linked: Sequence[Mapping[str, Any]],
    unexplained: Sequence[Mapping[str, Any]],
    obligations: Mapping[str, Any],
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
        **obligation_summary_counts(obligations),
    }


def _linked_items(
    inputs: BundleInputs,
    items: Sequence[Mapping[str, Any]],
    reader: DiffReader,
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
        knowledge_changes = _project_knowledge_change_anchors(inputs, facts, anchors)
        hunks = _item_hunks(
            [one["entryId"] for one in anchors], by_entry, reader, inputs.max_hunk_bytes
        )
        invariant = str(item.get("subject"))
        record: dict[str, Any] = {
            "worklistItemId": item.get("id"),
            "worklistItemKind": kind,
            "invariantId": invariant,
            "planning": item.get("planning"),
            "satisfiedBy": item.get("satisfiedBy"),
            "hasDiffHunks": bool(hunks),
            "anchors": anchors,
            "hunks": hunks,
        }
        if knowledge_changes is not None:
            record["knowledgeChanges"] = knowledge_changes
        linked.append(record)
    return linked


def _knowledge_change_anchor(
    side: KnowledgeSide, fact: Mapping[str, Any], change_kind: str
) -> dict[str, Any]:
    """Synthesize a canonical anchor record for a prior-pass ``added``/``retired``/``reanchored`` entry."""

    entry_id = str(fact.get("id"))
    indexed = side.entries.get(entry_id)
    model = None if indexed is None else indexed.entry
    anchor_doc = _mapping(fact.get("after") if change_kind == "reanchored" else fact.get("anchor"))
    recorded = {} if model is None else model.anchor.to_document()
    return {
        "entryId": entry_id,
        "entryKind": _entry_kind(model),
        "path": anchor_doc.get("path") or (None if indexed is None else indexed.path),
        "entryClass": change_kind,
        "knowledgeChange": change_kind,
        "locator": anchor_doc.get("locator") or recorded.get("locator"),
        "recordedBlob": anchor_doc.get("blob") or recorded.get("blob"),
        "recordedBlobMatchesBase": None,
        "baseSpan": None,
        "candidateSpan": None,
        "renamedTo": None,
        "uniqueMatch": None,
    }


def _apply_change_group(
    anchors: list[dict[str, Any]],
    by_id: dict[str, dict[str, Any]],
    group: tuple[str, Sequence[Mapping[str, Any]], KnowledgeSide],
) -> None:
    change_kind, rows, side = group
    for one in rows:
        entry_id = str(one.get("id") or "")
        if not entry_id:
            continue
        if existing := by_id.get(entry_id):
            existing["knowledgeChange"] = change_kind
            if change_kind == "reanchored":
                after_path = _mapping(one.get("after")).get("path")
                if after_path and after_path != existing.get("path"):
                    existing["reanchoredPath"] = after_path
            continue
        synthesized = _knowledge_change_anchor(side, one, change_kind)
        anchors.append(synthesized)
        by_id[entry_id] = synthesized


def _project_knowledge_change_anchors(
    inputs: BundleInputs,
    facts: Mapping[str, Any],
    anchors: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]] | None:
    """Project prior-pass ``added``, ``retired``, and ``reanchored`` facts onto ``anchors``."""

    added = [dict(one) for one in facts.get("added") or () if isinstance(one, Mapping)]
    retired = [dict(one) for one in facts.get("retired") or () if isinstance(one, Mapping)]
    reanchored = [dict(one) for one in facts.get("reanchored") or () if isinstance(one, Mapping)]
    if not (added or retired or reanchored):
        return None
    by_id = {str(one["entryId"]): one for one in anchors}
    for group in (
        ("retired", retired, inputs.base),
        ("reanchored", reanchored, inputs.candidate),
        ("added", added, inputs.candidate),
    ):
        _apply_change_group(anchors, by_id, group)
    return {"added": added, "retired": retired, "reanchored": reanchored}


def _hunks_by_entry(hunks: Sequence[LinkedHunk]) -> dict[str, list[LinkedHunk]]:
    grouped: dict[str, list[LinkedHunk]] = {}
    for one in hunks:
        for entry_id in one.before | one.after:
            grouped.setdefault(entry_id, []).append(one)
    return grouped


def _item_hunks(
    entry_ids: Sequence[str],
    by_entry: Mapping[str, list[LinkedHunk]],
    reader: DiffReader,
    max_hunk_bytes: int,
) -> list[dict[str, Any]]:
    unique: dict[tuple[str, Hunk], LinkedHunk] = {}
    for entry_id in entry_ids:
        for one in by_entry.get(entry_id, ()):
            unique[(one.path, one.hunk)] = one
    ordered = sorted(unique.values(), key=lambda one: (one.path, one.hunk))
    return [_hunk_document(reader, max_hunk_bytes, one) for one in ordered]


def _hunk_document(reader: DiffReader, max_hunk_bytes: int, one: LinkedHunk) -> dict[str, Any]:
    base_identity = reader.changed_identity(one.path, "base", one.hunk)
    candidate_identity = reader.changed_identity(one.path, "candidate", one.hunk)
    resolved = reader.resolve(one.path, one.hunk)
    text, truncated = _clamp(resolved.text, max_hunk_bytes)
    return {
        "path": one.path,
        "status": one.status,
        "hunkSubject": hunk_subject(one.path, base_identity, candidate_identity),
        "baseSpan": [one.hunk.old_start, one.hunk.old_count],
        "candidateSpan": [one.hunk.new_start, one.hunk.new_count],
        "baseSha256": base_identity,
        "candidateSha256": candidate_identity,
        "deleteOnly": one.hunk.new_count == 0,
        "diffBlockHeader": resolved.block_header,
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
    reader: DiffReader,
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
            resolved = None if linked is None else reader.resolve(linked.path, linked.hunk)
            text, truncated = _clamp(
                "" if resolved is None else resolved.text,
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
                    "diffBlockHeader": None if resolved is None else resolved.block_header,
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


def _catalog_record[RecordT: (InvariantRecord, FamilyRecord)](
    inputs: BundleInputs, record_id: str, model_type: type[RecordT]
) -> tuple[RecordT, str] | None:
    """Candidate-first selection of both a catalog record and its exact memory file path."""

    for side in (inputs.candidate, inputs.base):
        indexed = side.parsed.records.get(record_id)
        if indexed is not None and isinstance(indexed.record, model_type):
            return indexed.record, indexed.path
    return None


def _invariant_catalog(inputs: BundleInputs, invariants: set[str]) -> dict[str, Any]:
    catalog: dict[str, Any] = {}
    for invariant in sorted(invariants):
        found = _catalog_record(inputs, invariant, InvariantRecord)
        if found is None:
            continue
        record, record_path = found
        catalog[invariant] = {
            "id": record.id,
            "recordPath": record_path,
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
        found = _catalog_record(inputs, family, FamilyRecord)
        if found is None:
            continue
        record, record_path = found
        base_indexed = inputs.base.parsed.records.get(family)
        base_members = (
            list(base_indexed.record.members)
            if base_indexed is not None and isinstance(base_indexed.record, FamilyRecord)
            else []
        )
        entry: dict[str, Any] = {
            "id": record.id,
            "recordPath": record_path,
            "revision": record.revision,
            "status": record_status(record) or None,
            "title": record.title,
            "guarantee": record.guarantee,
            "members": list(record.members),
            "routes": list(record.routes),
            "reachedBy": reached_by,
        }
        if set(base_members) != set(record.members):
            entry["baseMembers"] = base_members
        catalog[family] = entry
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
