"""Durable cross-process post-MQC checkpoint and live-tree drift verification.

Writes ``post_mqc_checkpoint.json`` and its SHA-256 verified immutable scratch
reference file ``checkpoint_refs.json`` at the end of Round 1 and every repair
round. Restores exact ``stage3.rejudge`` inputs (file diffs, verified test IDs,
stored bases, invariant outcomes, catalog, committed handoff draft, baseline
dispositions, provenance, and code/memory candidate tree SHAs) across detached
worker processes, failing closed on digest corruption or live-tree drift.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from agents_remember.worktrees.modules.git import worktree_candidate_tree

from .assembler import HandoffDraft, ProvenanceItem, ProvenanceLedger
from .config import HarnessAbort, StopReason
from .stage0.prep import Stage0State
from .stage1.card_repair import Stage1Result
from .stage2.knowledge import Stage2Result

CHECKPOINT_SCHEMA = "ar-curation-post-mqc-checkpoint/v1"
CHECKPOINT_FILENAME = "post_mqc_checkpoint.json"
CHECKPOINT_REFS_FILENAME = "checkpoint_refs.json"


@dataclass(frozen=True, slots=True)
class PostMqcCheckpoint:
    """Complete serializable post-MQC state for cross-process scoped repair."""

    round_num: int
    run_id: str
    leaf_id: str
    task_doc_rel: str
    base_commit: str
    contract_path: str
    code_root: str
    memory_root: str
    code_tree_id: str
    memory_tree_id: str
    changed_files: list[str]
    file_diffs: dict[str, str]
    verified_test_nodeids: dict[str, list[str]]
    stored_base_by_id: dict[str, dict[str, Any]]
    invariant_outcomes: dict[str, dict[str, Any]]
    invariant_catalog: dict[str, Any]
    edited_cards: list[str]
    same_file_entry_ids: list[str]
    handoff_draft: dict[str, Any]
    baseline_dispositions: dict[str, str]
    provenance_items: list[dict[str, Any]]
    deterministic_alignments: list[dict[str, Any]]
    disposition_flips: list[dict[str, Any]]
    logged_call_ids: list[str]
    started_at: str
    stage_summaries: dict[str, Any] = field(default_factory=dict)


def capture_live_tree(root: Path) -> str:
    """Capture the exact Git tree SHA of ``root`` (including untracked files) or fail closed."""
    if not root.is_dir() or not (root / ".git").exists():
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"cannot capture candidate tree for non-Git directory {root}",
        )
    try:
        with TemporaryDirectory(prefix="ar-checkpoint-tree-") as tmp:
            return worktree_candidate_tree(root, Path(tmp) / "index")
    except Exception as error:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"failed to capture candidate tree for {root}: {error}",
        ) from error


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


@dataclass(frozen=True, slots=True)
class CheckpointBuildInputs:
    """Bundled inputs for building one durable post-MQC checkpoint."""

    round_num: int
    run_id: str
    contract_path: Path
    code_root: Path
    memory_root: Path
    stage0: Stage0State
    stage1: Stage1Result
    stage2: Stage2Result
    draft: HandoffDraft
    provenance: ProvenanceLedger
    logged_call_ids: Sequence[str]
    stage_summaries: Mapping[str, Any] = field(default_factory=dict)
    code_tree_id: str | None = None
    memory_tree_id: str | None = None


def build_post_mqc_checkpoint(inputs: CheckpointBuildInputs) -> PostMqcCheckpoint:
    """Construct an immutable checkpoint from completed Stage 0-3 state."""
    raw_cat = inputs.stage1.post_stage1_bundle.get("invariantCatalog")
    inv_catalog = copy.deepcopy(dict(raw_cat)) if isinstance(raw_cat, Mapping) else {}
    resolved_code_tree = inputs.code_tree_id or capture_live_tree(inputs.code_root)
    resolved_mem_tree = inputs.memory_tree_id or capture_live_tree(inputs.memory_root)
    return PostMqcCheckpoint(
        round_num=inputs.round_num,
        run_id=inputs.run_id,
        leaf_id=inputs.stage0.leaf_id,
        task_doc_rel=inputs.stage0.task_doc_rel_str,
        base_commit=inputs.stage0.base_commit,
        contract_path=inputs.contract_path.resolve().as_posix(),
        code_root=inputs.code_root.resolve().as_posix(),
        memory_root=inputs.memory_root.resolve().as_posix(),
        code_tree_id=resolved_code_tree,
        memory_tree_id=resolved_mem_tree,
        changed_files=list(inputs.stage0.changed_files),
        file_diffs=dict(inputs.stage0.file_diffs),
        verified_test_nodeids={k: list(v) for k, v in inputs.stage0.verified_test_nodeids.items()},
        stored_base_by_id=copy.deepcopy(inputs.stage2.stored_base_by_id),
        invariant_outcomes=copy.deepcopy(inputs.stage2.invariant_outcomes),
        invariant_catalog=inv_catalog,
        edited_cards=list(inputs.stage1.edited_cards),
        same_file_entry_ids=sorted(inputs.stage2.same_file_entry_ids),
        handoff_draft=inputs.draft.to_strict_dict(),
        baseline_dispositions=dict(inputs.provenance.baseline_dispositions),
        provenance_items=[item.to_document() for item in inputs.provenance.items],
        deterministic_alignments=copy.deepcopy(inputs.provenance.deterministic_alignments),
        disposition_flips=copy.deepcopy(inputs.provenance.disposition_flips),
        logged_call_ids=sorted({cid for cid in inputs.logged_call_ids if cid}),
        started_at=inputs.provenance.started_at,
        stage_summaries=dict(inputs.stage_summaries),
    )


def write_post_mqc_checkpoint(out_dir: Path, checkpoint: PostMqcCheckpoint) -> Path:
    """Persist ``post_mqc_checkpoint.json`` and its SHA-256 verified ``checkpoint_refs.json``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    refs_payload = {
        "fileDiffs": checkpoint.file_diffs,
        "storedBaseById": checkpoint.stored_base_by_id,
        "invariantCatalog": checkpoint.invariant_catalog,
    }
    refs_bytes = (
        json.dumps(refs_payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    refs_sha = hashlib.sha256(refs_bytes).hexdigest()
    refs_path = out_dir / CHECKPOINT_REFS_FILENAME
    _atomic_write_bytes(refs_path, refs_bytes)

    doc: dict[str, Any] = {
        "schema": CHECKPOINT_SCHEMA,
        "round": checkpoint.round_num,
        "runId": checkpoint.run_id,
        "leafId": checkpoint.leaf_id,
        "taskDocRel": checkpoint.task_doc_rel,
        "baseCommit": checkpoint.base_commit,
        "contractPath": checkpoint.contract_path,
        "codeRoot": checkpoint.code_root,
        "memoryRoot": checkpoint.memory_root,
        "codeTreeId": checkpoint.code_tree_id,
        "memoryTreeId": checkpoint.memory_tree_id,
        "changedFiles": checkpoint.changed_files,
        "verifiedTestNodeids": checkpoint.verified_test_nodeids,
        "invariantOutcomes": checkpoint.invariant_outcomes,
        "editedCards": checkpoint.edited_cards,
        "sameFileEntryIds": checkpoint.same_file_entry_ids,
        "handoffDraft": checkpoint.handoff_draft,
        "baselineDispositions": checkpoint.baseline_dispositions,
        "provenance": {
            "startedAt": checkpoint.started_at,
            "items": checkpoint.provenance_items,
            "deterministicAlignments": checkpoint.deterministic_alignments,
            "dispositionFlips": checkpoint.disposition_flips,
            "loggedCallIds": checkpoint.logged_call_ids,
        },
        "stageSummaries": checkpoint.stage_summaries,
        "refs": {
            "path": refs_path.resolve().as_posix(),
            "filename": CHECKPOINT_REFS_FILENAME,
            "sha256": refs_sha,
        },
    }
    ckpt_bytes = (json.dumps(doc, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )
    ckpt_path = out_dir / CHECKPOINT_FILENAME
    _atomic_write_bytes(ckpt_path, ckpt_bytes)
    return ckpt_path


def _load_verified_refs(ckpt_path: Path, raw_refs: Any) -> dict[str, Any]:
    if not isinstance(raw_refs, Mapping):
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"post-MQC checkpoint {ckpt_path} lacks refs metadata",
        )
    filename = str(raw_refs.get("filename") or CHECKPOINT_REFS_FILENAME)
    expected_sha = str(raw_refs.get("sha256") or "")
    refs_path = (ckpt_path.parent / filename).resolve()
    if not refs_path.is_relative_to(ckpt_path.parent.resolve()) or not refs_path.is_file():
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"post-MQC checkpoint refs artifact missing or unconfined: {refs_path}",
        )
    raw_bytes = refs_path.read_bytes()
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    if not expected_sha or actual_sha != expected_sha:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            f"post-MQC checkpoint refs SHA-256 mismatch (expected={expected_sha}, actual={actual_sha})",
        )
    loaded = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(loaded, dict):
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"post-MQC checkpoint refs payload is not a JSON object: {refs_path}",
        )
    return loaded


def _str_list(value: Any) -> list[str]:
    return [str(x) for x in value] if isinstance(value, list) else []


def _mapping_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [dict(x) for x in value if isinstance(x, Mapping)]


def _str_mapping(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    return {str(k): str(v) for k, v in value.items()}


def _nested_mapping(value: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(value, Mapping):
        return {}
    return {str(k): dict(v) for k, v in value.items() if isinstance(v, Mapping)}


def _str_list_mapping(value: Any) -> dict[str, list[str]]:
    if not isinstance(value, Mapping):
        return {}
    return {str(k): _str_list(v) for k, v in value.items() if isinstance(v, list)}


def _checkpoint_from_doc(doc: Mapping[str, Any], refs: Mapping[str, Any]) -> PostMqcCheckpoint:
    raw_prov = doc.get("provenance")
    prov: Mapping[str, Any] = raw_prov if isinstance(raw_prov, Mapping) else {}
    return PostMqcCheckpoint(
        round_num=int(doc.get("round") or 1),
        run_id=str(doc.get("runId") or ""),
        leaf_id=str(doc.get("leafId") or ""),
        task_doc_rel=str(doc.get("taskDocRel") or ""),
        base_commit=str(doc.get("baseCommit") or ""),
        contract_path=str(doc.get("contractPath") or ""),
        code_root=str(doc.get("codeRoot") or ""),
        memory_root=str(doc.get("memoryRoot") or ""),
        code_tree_id=str(doc.get("codeTreeId") or ""),
        memory_tree_id=str(doc.get("memoryTreeId") or ""),
        changed_files=_str_list(doc.get("changedFiles")),
        file_diffs=_str_mapping(refs.get("fileDiffs")),
        verified_test_nodeids=_str_list_mapping(doc.get("verifiedTestNodeids")),
        stored_base_by_id=_nested_mapping(refs.get("storedBaseById")),
        invariant_outcomes=_nested_mapping(doc.get("invariantOutcomes")),
        invariant_catalog=dict(refs.get("invariantCatalog") or {}),
        edited_cards=_str_list(doc.get("editedCards")),
        same_file_entry_ids=_str_list(doc.get("sameFileEntryIds")),
        handoff_draft=dict(
            doc.get("handoffDraft") or {"entries": [], "records": [], "history": []}
        ),
        baseline_dispositions=_str_mapping(doc.get("baselineDispositions")),
        provenance_items=_mapping_list(prov.get("items")),
        deterministic_alignments=_mapping_list(prov.get("deterministicAlignments")),
        disposition_flips=_mapping_list(prov.get("dispositionFlips")),
        logged_call_ids=_str_list(prov.get("loggedCallIds")),
        started_at=str(prov.get("startedAt") or ""),
        stage_summaries=dict(doc.get("stageSummaries") or {}),
    )


def load_post_mqc_checkpoint(path: Path) -> PostMqcCheckpoint:
    """Load and verify ``post_mqc_checkpoint.json`` plus its SHA-256 verified refs."""
    resolved = path.resolve()
    if not resolved.is_file():
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"post-MQC checkpoint file does not exist: {resolved}",
        )
    try:
        doc = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"unreadable post-MQC checkpoint {resolved}: {error}",
        ) from error
    if not isinstance(doc, dict) or doc.get("schema") != CHECKPOINT_SCHEMA:
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT,
            f"invalid post-MQC checkpoint schema in {resolved}",
        )
    refs = _load_verified_refs(resolved, doc.get("refs"))
    return _checkpoint_from_doc(doc, refs)


def verify_checkpoint_live_trees(
    checkpoint: PostMqcCheckpoint,
    *,
    code_root: Path,
    memory_root: Path,
    expected_memory_tree: str,
    expected_code_tree: str = "",
) -> tuple[str, str]:
    """Fail closed unless BOTH live code and live memory trees match checkpoint & expected SHAs."""
    if not expected_memory_tree or expected_memory_tree == "unreadable":
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            f"expectedMemoryTree is missing or unreadable ({expected_memory_tree!r})",
        )
    if checkpoint.memory_tree_id != expected_memory_tree:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            "post-MQC checkpoint memoryTreeId does not match expectedMemoryTree "
            f"(checkpoint={checkpoint.memory_tree_id!r}, expected={expected_memory_tree!r})",
        )
    if expected_code_tree and checkpoint.code_tree_id != expected_code_tree:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            "post-MQC checkpoint codeTreeId does not match expectedCodeTree "
            f"(checkpoint={checkpoint.code_tree_id!r}, expected={expected_code_tree!r})",
        )
    live_code_tree = capture_live_tree(code_root)
    if live_code_tree != checkpoint.code_tree_id:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            "live code worktree drifted from post-MQC checkpoint "
            f"(checkpoint={checkpoint.code_tree_id!r}, live={live_code_tree!r})",
        )
    live_memory_tree = capture_live_tree(memory_root)
    if live_memory_tree != checkpoint.memory_tree_id:
        raise HarnessAbort(
            StopReason.CHECKPOINT_DRIFT,
            "live memory worktree drifted from post-MQC checkpoint "
            f"(checkpoint={checkpoint.memory_tree_id!r}, live={live_memory_tree!r})",
        )
    return live_code_tree, live_memory_tree


def restore_stage_objects(
    checkpoint: PostMqcCheckpoint,
) -> tuple[Stage0State, Stage1Result, Stage2Result, HandoffDraft, ProvenanceLedger, set[str]]:
    """Rehydrate exact Stage 0-2 state, HandoffDraft, ProvenanceLedger, and prior call IDs."""
    stage0 = Stage0State(
        leaf_id=checkpoint.leaf_id,
        task_doc_rel_str=checkpoint.task_doc_rel,
        base_commit=checkpoint.base_commit,
        bundle={"invariantCatalog": copy.deepcopy(checkpoint.invariant_catalog)},
        pass1_citation_fix={},
        file_diffs=dict(checkpoint.file_diffs),
        changed_files=list(checkpoint.changed_files),
        verified_test_nodeids={k: list(v) for k, v in checkpoint.verified_test_nodeids.items()},
    )
    stage1 = Stage1Result(
        edited_cards=list(checkpoint.edited_cards),
        post_stage1_bundle={"invariantCatalog": copy.deepcopy(checkpoint.invariant_catalog)},
    )
    stage2 = Stage2Result(
        invariant_outcomes=copy.deepcopy(checkpoint.invariant_outcomes),
        stored_base_by_id=copy.deepcopy(checkpoint.stored_base_by_id),
        same_file_entry_ids=set(checkpoint.same_file_entry_ids),
    )
    raw_draft = checkpoint.handoff_draft
    draft = HandoffDraft(
        entries=copy.deepcopy(list(raw_draft.get("entries") or ())),
        records=copy.deepcopy(list(raw_draft.get("records") or ())),
        history=copy.deepcopy(list(raw_draft.get("history") or ())),
    )
    prov_items = [
        ProvenanceItem(
            item_kind=str(it.get("itemKind") or ""),
            item_key=str(it.get("itemKey") or ""),
            source_call_id=str(it.get("sourceCallId") or ""),
            phase=str(it.get("phase") or ""),
            prompt_sha256=str(it.get("promptSha256") or ""),
            model_reasoning=str(it.get("modelReasoning") or ""),
            parent_call_ids=tuple(str(p) for p in (it.get("parentCallIds") or ())),
        )
        for it in checkpoint.provenance_items
    ]
    provenance = ProvenanceLedger(
        items=prov_items,
        deterministic_alignments=copy.deepcopy(checkpoint.deterministic_alignments),
        disposition_flips=copy.deepcopy(checkpoint.disposition_flips),
        baseline_dispositions=dict(checkpoint.baseline_dispositions),
        started_at=checkpoint.started_at,
    )
    provenance.snapshot_baseline_dispositions(draft.to_strict_dict())
    prior_call_ids = {cid for cid in checkpoint.logged_call_ids if cid}
    return stage0, stage1, stage2, draft, provenance, prior_call_ids


__all__ = [
    "CHECKPOINT_FILENAME",
    "CHECKPOINT_REFS_FILENAME",
    "CHECKPOINT_SCHEMA",
    "CheckpointBuildInputs",
    "PostMqcCheckpoint",
    "build_post_mqc_checkpoint",
    "capture_live_tree",
    "load_post_mqc_checkpoint",
    "restore_stage_objects",
    "verify_checkpoint_live_trees",
    "write_post_mqc_checkpoint",
]
