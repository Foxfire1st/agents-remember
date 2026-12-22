"""Deterministic materialization of typed producer assumptions into ``ASM-*`` knowledge records.

Shared between ``application/curation_pipeline/stage0/prep.py`` (via ``InProcessARBridge``) and
hosted Curator / writer callers. Runs purely deterministically with zero LLM calls and zero
prose regexes, preserving verbatim producer ``proposition`` and ``basis``, distinct Worker vs
Reviewer attributions, digest-bound assessments, and exact 3-state gap visibility even on leaves
with zero invariant worklist items.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal

from agents_remember.application.knowledge_write_route import (
    WriteSubmission,
    leaf_owner,
    leaf_write_report,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig
from agents_remember.models.knowledge_files.assumptions import (
    AssumptionAssessment,
    AssumptionAttribution,
    AssumptionGapState,
    ProducerAssumptionAccount,
    ProducerAssumptionEntry,
    assertion_targets_from_links,
    assumption_account_state,
    compute_assertion_digest,
)
from agents_remember.models.knowledge_files.documents import (
    KNOWLEDGE_ROOT,
    RECORD_DIRECTORIES,
    split_record_filename,
)
from agents_remember.models.knowledge_files.ids import RECORD_PREFIXES
from agents_remember.models.knowledge_files.records import AssumptionRecord
from agents_remember.models.knowledge_files.shapes import ROUTE_TARGET_PREFIX
from agents_remember.tasks.document import TaskDocument
from agents_remember.tasks.leaf_decisions import LeafDocumentUnresolved, strict_leaf_doc
from agents_remember.tasks.route_review import ReviewRound
from agents_remember.tasks.store import read_task_doc
from agents_remember.worktrees.worktree_contract import WorktreeContract

_ASSUMPTION_HANDOFF_PREFIX: Final = "assumption:"
_ASSUMPTION_PREFIX: Final = f"{RECORD_PREFIXES['assumption']}-"
_RECORD_PREFIXES: Final[frozenset[str]] = frozenset(RECORD_PREFIXES.values())
_SLUG_WORDS: Final = 6


@dataclass(frozen=True, slots=True)
class AssumptionHandoffInputs:
    """Inputs for pure deterministic ``ASM-*`` handoff construction."""

    leaf_id: str
    memory_root: Path
    code_root: Path
    candidate_ref: str | None = None
    curator_entries: tuple[ProducerAssumptionEntry, ...] = ()


@dataclass(frozen=True, slots=True)
class MaterializationOptions:
    """Execution options for ``materialize_leaf_assumptions``."""

    commit: bool = True
    authorization_ref: str = ""
    refresh_briefs: bool = True
    curator_entries: tuple[ProducerAssumptionEntry, ...] = ()
    handoff_path: str = "producer-assumptions.json"


@dataclass(frozen=True, slots=True)
class AssumptionMaterializationResult:
    """Structured outcome of deterministic leaf assumption materialization."""

    ok: bool
    state: str
    worker_gap: AssumptionGapState
    reviewer_gap: AssumptionGapState
    wrote: bool = False
    written: tuple[str, ...] = ()
    records: tuple[dict[str, Any], ...] = ()
    handoff_document: dict[str, Any] = field(default_factory=dict)
    report_document: dict[str, Any] = field(default_factory=dict)
    problems: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "state": self.state,
            "workerGap": self.worker_gap,
            "reviewerGap": self.reviewer_gap,
            "wrote": self.wrote,
            "written": list(self.written),
            "records": list(self.records),
            "problems": list(self.problems),
        }


@dataclass
class _AssumptionBucket:
    key: str
    proposition: str
    basis: str
    targets: list[str] = field(default_factory=list)
    existing_id: str | None = None
    existing_doc: dict[str, Any] | None = None
    attributions: list[dict[str, Any]] = field(default_factory=list)
    assessments: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _MaterializeContext:
    leaf_id: str
    candidate_ref: str | None
    by_id: Mapping[str, dict[str, Any]]
    by_origin: Mapping[tuple[str, str], str]


def _slug_from_text(text: str, fallback: str = "assumption") -> str:
    words: list[str] = []
    buf: list[str] = []
    for ch in text.lower():
        if ch.isalnum():
            buf.append(ch)
        elif buf:
            words.append("".join(buf))
            buf.clear()
            if len(words) >= _SLUG_WORDS:
                break
    if buf and len(words) < _SLUG_WORDS:
        words.append("".join(buf))
    return "-".join(words)[:60].strip("-") or fallback


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _dedup_append(
    prior: Sequence[Mapping[str, Any]], additions: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in (*prior, *additions):
        copied = copy.deepcopy(dict(item))
        key = _canonical_json(copied)
        if key not in seen:
            seen.add(key)
            out.append(copied)
    return out


def _read_json_mapping(path: Path) -> dict[str, Any] | None:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _stored_assumptions(
    memory_root: Path,
) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], str]]:
    by_id: dict[str, dict[str, Any]] = {}
    by_origin: dict[tuple[str, str], str] = {}
    folder = memory_root / KNOWLEDGE_ROOT / RECORD_DIRECTORIES["assumption"]
    if not folder.is_dir():
        return by_id, by_origin
    for path in sorted(folder.glob("ASM-*.json")):
        doc = _read_json_mapping(path)
        if doc is None or not (rid := str(doc.get("id") or "").strip()):
            continue
        by_id[rid] = doc
        origin = doc.get("origin")
        if isinstance(origin, Mapping):
            leaf = str(origin.get("leaf") or "").strip()
            entry = str(origin.get("handoffEntry") or "").strip()
            if leaf and entry:
                by_origin[(leaf, entry)] = rid
    return by_id, by_origin


def _existing_record_ids(memory_root: Path) -> set[str]:
    found: set[str] = set()
    knowledge_dir = memory_root / KNOWLEDGE_ROOT
    if not knowledge_dir.is_dir():
        return found
    for subdir in sorted(set(RECORD_DIRECTORIES.values())):
        folder = knowledge_dir / subdir
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.json")):
            try:
                rec_id, _, _ = split_record_filename(path.name)
            except ValueError:
                continue
            found.add(rec_id)
    return found


def _is_record_id(token: str) -> bool:
    pfx, sep, body = token.partition("-")
    return bool(sep and pfx in _RECORD_PREFIXES and body and all(ch.isalnum() for ch in body))


def _link_identity(link: Mapping[str, Any]) -> tuple[str, str]:
    relation = str(link.get("relation") or "")
    target = link.get("target")
    if isinstance(target, str):
        return relation, target
    if isinstance(target, Mapping) and isinstance(target.get("path"), str):
        return relation, f"file:{target['path']}"
    return relation, _canonical_json(target)


def _links_for_targets(
    targets: Sequence[str],
    code_root: Path,
    existing_ids: set[str],
    existing_links: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    links: list[dict[str, Any]] = [copy.deepcopy(dict(item)) for item in existing_links]
    seen = {_link_identity(item) for item in links}
    for raw in targets:
        target = raw.strip()
        if not target:
            continue
        candidate: dict[str, Any] | None = None
        if _is_record_id(target):
            if target in existing_ids:
                candidate = {"relation": "conditions", "target": target}
        elif target.startswith(ROUTE_TARGET_PREFIX):
            rel = target.removeprefix(ROUTE_TARGET_PREFIX)
            if (code_root / rel).is_dir():
                candidate = {"relation": "underlies", "target": target}
        elif (code_root / target).is_file():
            candidate = {
                "relation": "underlies",
                "target": {"path": target, "locator": {"kind": "file"}},
            }
        elif (code_root / target).is_dir():
            candidate = {"relation": "underlies", "target": f"{ROUTE_TARGET_PREFIX}{target}"}
        if candidate is not None and (ident := _link_identity(candidate)) not in seen:
            seen.add(ident)
            links.append(candidate)
    return links


def _extract_code_rounds(
    doc: TaskDocument,
) -> tuple[list[ReviewRound], ProducerAssumptionAccount | None]:
    if doc.reviewState is None or not doc.reviewState.recordedRounds:
        return [], None
    code_rounds = sorted(
        (row for row in doc.reviewState.recordedRounds if row.kind == "code"),
        key=lambda row: row.round,
    )
    return code_rounds, (code_rounds[-1].assumptions if code_rounds else None)


def _summary_for(entry: ProducerAssumptionEntry) -> str:
    return entry.reason if entry.reason is not None else f"{entry.proposition} ({entry.basis})"


def _lookup_existing(
    target_key: str, ctx: _MaterializeContext
) -> tuple[str | None, dict[str, Any] | None]:
    if target_key.startswith(_ASSUMPTION_PREFIX) and target_key in ctx.by_id:
        return target_key, ctx.by_id[target_key]
    handoff_key = f"{_ASSUMPTION_HANDOFF_PREFIX}{target_key}"
    if (matched := ctx.by_origin.get((ctx.leaf_id, handoff_key))) is not None:
        return matched, ctx.by_id.get(matched)
    return None, None


def _ensure_bucket(
    buckets: dict[str, _AssumptionBucket],
    target_key: str,
    entry: ProducerAssumptionEntry,
    ctx: _MaterializeContext,
) -> _AssumptionBucket:
    if (existing := buckets.get(target_key)) is not None:
        return existing
    stored_id, stored_doc = _lookup_existing(target_key, ctx)
    use_stored = stored_doc is not None and target_key.startswith(_ASSUMPTION_PREFIX)
    bucket = _AssumptionBucket(
        key=target_key,
        proposition=str(stored_doc["proposition"])
        if use_stored and stored_doc
        else entry.proposition,
        basis=str(stored_doc["basis"]) if use_stored and stored_doc else entry.basis,
        targets=list(entry.targets),
        existing_id=stored_id,
        existing_doc=stored_doc,
    )
    buckets[target_key] = bucket
    return bucket


def _stored_record_digest(stored_doc: Mapping[str, Any]) -> str:
    """Compute canonical assertion digest for a stored ``ASM-*`` record from its fields and links."""

    record = AssumptionRecord.model_validate(stored_doc)
    targets = assertion_targets_from_links(record.links)
    return compute_assertion_digest(record.proposition, record.basis, targets)


def _resolve_assessed_digest(
    target_key: str, entry: ProducerAssumptionEntry, bucket: _AssumptionBucket
) -> str:
    """Bind an assessment to its explicit digest, stored ``ASM-*`` digest, or entry's own digest."""

    if entry.assessedDigest is not None:
        return entry.assessedDigest
    if target_key.startswith(_ASSUMPTION_PREFIX) and bucket.existing_doc is not None:
        return _stored_record_digest(bucket.existing_doc)
    return entry.assertion_digest()


def _attribution_doc(
    role: Literal["worker", "reviewer", "curator", "developer"],
    entry: ProducerAssumptionEntry,
    digest: str,
    ctx: _MaterializeContext,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "role": role,
        "task": ctx.leaf_id,
        "summary": _summary_for(entry),
        "assertionDigest": digest,
    }
    if ctx.candidate_ref is not None:
        payload["candidateRef"] = ctx.candidate_ref
    if entry.ref is not None:
        payload["ref"] = entry.ref.model_dump(mode="json")
    return AssumptionAttribution.model_validate(payload).to_document()


def _assessment_doc(
    role: Literal["reviewer", "curator", "developer"],
    entry: ProducerAssumptionEntry,
    assessed_digest: str,
    ctx: _MaterializeContext,
    round_num: int | None = None,
) -> dict[str, Any]:
    assert entry.stance is not None and entry.reason is not None
    payload: dict[str, Any] = {
        "role": role,
        "task": ctx.leaf_id,
        "stance": entry.stance,
        "reason": entry.reason,
        "assessedAssertionDigest": assessed_digest,
    }
    if round_num is not None:
        payload["round"] = round_num
    if entry.ref is not None:
        payload["ref"] = entry.ref.model_dump(mode="json")
    return AssumptionAssessment.model_validate(payload).to_document()


def _apply_worker_entries(
    buckets: dict[str, _AssumptionBucket],
    account: ProducerAssumptionAccount | None,
    ctx: _MaterializeContext,
) -> None:
    if account is None:
        return
    for entry in account.entries:
        bucket = _ensure_bucket(buckets, entry.key, entry, ctx)
        bucket.proposition = entry.proposition
        bucket.basis = entry.basis
        bucket.targets = list(dict.fromkeys((*bucket.targets, *entry.targets)))
        digest = entry.assertion_digest()
        bucket.attributions.append(_attribution_doc("worker", entry, digest, ctx))


def _apply_reviewer_rounds(
    buckets: dict[str, _AssumptionBucket],
    code_rounds: Sequence[ReviewRound],
    ctx: _MaterializeContext,
) -> None:
    for review_round in code_rounds:
        if review_round.assumptions is None:
            continue
        for entry in review_round.assumptions.entries:
            target_key = entry.assessedKey or entry.key
            was_present = target_key in buckets
            bucket = _ensure_bucket(buckets, target_key, entry, ctx)
            bucket.targets = list(dict.fromkeys((*bucket.targets, *entry.targets)))
            if (not was_present and bucket.existing_doc is None) or entry.stance is None:
                attr_digest = (
                    _stored_record_digest(bucket.existing_doc)
                    if target_key.startswith(_ASSUMPTION_PREFIX) and bucket.existing_doc is not None
                    else entry.assertion_digest()
                )
                bucket.attributions.append(_attribution_doc("reviewer", entry, attr_digest, ctx))
            if entry.stance is not None:
                assessed_digest = _resolve_assessed_digest(target_key, entry, bucket)
                bucket.assessments.append(
                    _assessment_doc("reviewer", entry, assessed_digest, ctx, review_round.round)
                )


def _apply_curator_entries(
    buckets: dict[str, _AssumptionBucket],
    curator_entries: Sequence[ProducerAssumptionEntry],
    ctx: _MaterializeContext,
) -> None:
    for entry in curator_entries:
        target_key = entry.assessedKey or entry.key
        was_present = target_key in buckets
        bucket = _ensure_bucket(buckets, target_key, entry, ctx)
        bucket.targets = list(dict.fromkeys((*bucket.targets, *entry.targets)))
        if (not was_present and bucket.existing_doc is None) or entry.stance is None:
            attr_digest = (
                _stored_record_digest(bucket.existing_doc)
                if target_key.startswith(_ASSUMPTION_PREFIX) and bucket.existing_doc is not None
                else entry.assertion_digest()
            )
            bucket.attributions.append(_attribution_doc("curator", entry, attr_digest, ctx))
        if entry.stance is not None:
            assessed_digest = _resolve_assessed_digest(target_key, entry, bucket)
            bucket.assessments.append(_assessment_doc("curator", entry, assessed_digest, ctx))


def _emit_bucket(
    key: str,
    bucket: _AssumptionBucket,
    inputs: AssumptionHandoffInputs,
    existing_ids: set[str],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    stored = bucket.existing_doc
    prior_attrs = list(stored.get("attributions") or ()) if stored is not None else []
    prior_assess = list(stored.get("assessments") or ()) if stored is not None else []
    prior_links = list(stored.get("links") or ()) if stored is not None else []
    merged_attrs = _dedup_append(prior_attrs, bucket.attributions)
    merged_assess = _dedup_append(prior_assess, bucket.assessments)
    merged_links = _links_for_targets(bucket.targets, inputs.code_root, existing_ids, prior_links)
    fields: dict[str, Any] = {
        "proposition": bucket.proposition,
        "basis": bucket.basis,
        "links": merged_links,
    }
    if merged_attrs:
        fields["attributions"] = merged_attrs
    if merged_assess:
        fields["assessments"] = merged_assess
    if bucket.existing_id is None:
        return (
            {
                "key": f"{_ASSUMPTION_HANDOFF_PREFIX}{key}",
                "kind": "assumption",
                "slug": _slug_from_text(bucket.proposition, "assumption"),
                "fields": fields,
            },
            None,
        )
    rec = {
        "key": bucket.existing_id,
        "id": bucket.existing_id,
        "kind": "assumption",
        "fields": fields,
    }
    origin_leaf = (
        str(stored.get("origin", {}).get("leaf") or "")
        if isinstance(stored, Mapping) and isinstance(stored.get("origin"), Mapping)
        else ""
    )
    row = (
        None
        if origin_leaf == inputs.leaf_id
        else {
            "subject": bucket.existing_id,
            "disposition": "changed",
            "effect": "clarify",
            "reason": f"Materialized leaf {inputs.leaf_id} assumption updates into {bucket.existing_id}.",
        }
    )
    return rec, row


def build_assumption_handoff(
    task_document: TaskDocument,
    inputs: AssumptionHandoffInputs,
) -> tuple[dict[str, Any], AssumptionGapState, AssumptionGapState]:
    """Deterministically build a ``knowledge_write`` handoff document for arrived assumptions."""

    worker_gap = assumption_account_state(task_document.workerAssumptions)
    code_rounds, latest_reviewer = _extract_code_rounds(task_document)
    reviewer_gap = assumption_account_state(latest_reviewer)
    by_id, by_origin = _stored_assumptions(inputs.memory_root)
    existing_ids = _existing_record_ids(inputs.memory_root)
    effective_candidate = inputs.candidate_ref or (
        task_document.reviewState.candidateTree if task_document.reviewState is not None else None
    )
    ctx = _MaterializeContext(inputs.leaf_id, effective_candidate, by_id, by_origin)

    buckets: dict[str, _AssumptionBucket] = {}
    _apply_worker_entries(buckets, task_document.workerAssumptions, ctx)
    _apply_reviewer_rounds(buckets, code_rounds, ctx)
    _apply_curator_entries(buckets, inputs.curator_entries, ctx)

    records: list[dict[str, Any]] = []
    history: list[dict[str, Any]] = []
    for key, bucket in buckets.items():
        rec, row = _emit_bucket(key, bucket, inputs, existing_ids)
        records.append(rec)
        if row is not None:
            history.append(row)
    return {"entries": [], "records": records, "history": history}, worker_gap, reviewer_gap


def _load_leaf_task_document(contract: WorktreeContract) -> TaskDocument | None:
    leaf = contract.leaf_id or contract.task_name
    try:
        found = strict_leaf_doc(contract.task_root, leaf)
    except (LeafDocumentUnresolved, OSError, ValueError):
        return None
    if found is None or not found[0].is_file():
        return None
    return read_task_doc(found[0])


def materialize_leaf_assumptions(
    contract: WorktreeContract,
    *,
    config: McpRuntimeConfig | None = None,
    task_document: TaskDocument | None = None,
    options: MaterializationOptions | None = None,
) -> AssumptionMaterializationResult:
    """Materialize a leaf's typed producer assumptions into ``ASM-*`` via ``knowledge_write``."""

    opts = options or MaterializationOptions()
    doc = task_document if task_document is not None else _load_leaf_task_document(contract)
    if doc is None:
        return AssumptionMaterializationResult(
            ok=True, state="no-op", worker_gap="absent", reviewer_gap="absent"
        )
    if contract.memory_worktree is None:
        return AssumptionMaterializationResult(
            ok=False,
            state="refused",
            worker_gap=assumption_account_state(doc.workerAssumptions),
            reviewer_gap=assumption_account_state(_extract_code_rounds(doc)[1]),
            problems=({"where": "memory", "message": "contract has no memory worktree"},),
        )
    owner = leaf_owner(contract)
    handoff, worker_gap, reviewer_gap = build_assumption_handoff(
        doc,
        AssumptionHandoffInputs(
            leaf_id=owner.id,
            memory_root=contract.memory_worktree,
            code_root=contract.code_worktree,
            curator_entries=opts.curator_entries,
        ),
    )
    if not handoff["records"]:
        return AssumptionMaterializationResult(
            ok=True,
            state="no-op",
            worker_gap=worker_gap,
            reviewer_gap=reviewer_gap,
            handoff_document=handoff,
        )
    auth = opts.authorization_ref.strip() or f"assumption-materialization:{owner.id}"
    report = leaf_write_report(
        contract,
        WriteSubmission(handoff, opts.handoff_path, auth, commit=opts.commit),
        config=config,
        refresh_briefs=opts.refresh_briefs,
    )
    if isinstance(report, str):
        return AssumptionMaterializationResult(
            ok=False,
            state="refused",
            worker_gap=worker_gap,
            reviewer_gap=reviewer_gap,
            handoff_document=handoff,
            problems=({"where": "invocation", "message": report},),
        )
    report_doc = report.to_document()
    ok = report.state in {"written", "planned"}
    probs = tuple(item for item in (report_doc.get("problems") or ()) if isinstance(item, dict))
    return AssumptionMaterializationResult(
        ok=ok,
        state=report.state,
        worker_gap=worker_gap,
        reviewer_gap=reviewer_gap,
        wrote=ok and bool(report.written),
        written=report.written,
        records=tuple(item for item in (report_doc.get("records") or ()) if isinstance(item, dict)),
        handoff_document=handoff,
        report_document=report_doc,
        problems=probs,
    )


__all__ = [
    "AssumptionHandoffInputs",
    "AssumptionMaterializationResult",
    "MaterializationOptions",
    "build_assumption_handoff",
    "materialize_leaf_assumptions",
]
