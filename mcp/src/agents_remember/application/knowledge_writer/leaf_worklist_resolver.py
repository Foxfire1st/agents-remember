"""On-demand leaf worklist resolution and currentness check for ``leaf_write_report``.

Resolves ``<enclosure>/knowledge-worklist.json`` without mutating ``knowledge_read``:
when the persisted leaf worklist is absent or no longer current against the live four sides
and leaf task document, recomputes ``leaf_worklist(contract, persist=False)`` on demand in memory.
Unreadable or malformed persisted files refuse fail-closed without overwriting disk.
Persistence belongs to ``memory_quality_check`` (``evaluate_leaf_gate``) and the
``knowledge-worklist`` CLI command, never to ``knowledge_write``.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents_remember.application.knowledge_worklist.compute import (
    WORKLIST_SCHEMA,
    worklist_digest,
)
from agents_remember.application.knowledge_worklist.knowledge import KnowledgeSide
from agents_remember.application.knowledge_worklist.leaf import (
    WORKLIST_FILE_NAME,
    capture_candidate_side,
    leaf_consolidation_list,
    leaf_expected_effects,
    leaf_maintenance_scope,
    leaf_worklist,
)
from agents_remember.application.knowledge_worklist.recorded_base import (
    RecordedMemoryBaseError,
    recorded_memory_base,
)
from agents_remember.application.knowledge_writer.code_anchors import (
    AnchorResolutionError,
    CodeSnapshot,
)
from agents_remember.application.knowledge_writer.worklist_checks import worklist_shape_problem
from agents_remember.kernel.git_command import (
    GIT_METADATA_TIMEOUT_SECONDS,
    GitRunnerOptions,
    run_git,
)
from agents_remember.kernel.recorded_reads import observed_text
from agents_remember.memory.knowledge.requirement_endpoint import (
    RequirementApproval,
    requirement_approval,
)
from agents_remember.memory.knowledge_index.tree import directory_key
from agents_remember.models.knowledge_files.shapes import require_repository_path
from agents_remember.tasks.leaf_decisions import LeafDocumentUnresolved
from agents_remember.worktrees.worktree_contract import WorktreeContract

__all__ = ["ResolvedLeafWorklist", "resolve_leaf_worklist"]


@dataclass(frozen=True)
class ResolvedLeafWorklist:
    """One validated leaf worklist ready for ``write_knowledge``, resolved in memory."""

    document: dict[str, Any]
    path: Path
    code: CodeSnapshot | None = None
    candidate_side: KnowledgeSide | None = None


def _capture_code_snapshot(contract: WorktreeContract) -> CodeSnapshot | None:
    try:
        return CodeSnapshot.capture(contract.code_worktree)
    except (AnchorResolutionError, OSError, RuntimeError, subprocess.SubprocessError):
        return None


def resolve_leaf_worklist(contract: WorktreeContract) -> ResolvedLeafWorklist | str:
    """Resolve a current leaf worklist for ``contract``, recomputing on demand if absent or stale."""

    path = contract.contract_path.parent / WORKLIST_FILE_NAME
    remedy = f"`agents-remember knowledge-worklist --contract {contract.contract_path}`"
    loaded_or_error = _read_persisted_worklist(path, remedy)
    if loaded_or_error is None:
        return _recompute_absent(contract, path, remedy)
    if isinstance(loaded_or_error, str):
        return loaded_or_error
    loaded = loaded_or_error

    # Stage 1: verify header, task inputs, bases, and K_C BEFORE capturing the code worktree.
    if not _pre_code_checks_match(contract, loaded):
        return _recompute_stale(contract, path, loaded, None, remedy)

    # Stage 2: only when every pre-code check matches do we capture the code worktree.
    snapshot = _capture_code_snapshot(contract)
    pairing = loaded.get("pairing")
    if (
        snapshot is not None
        and isinstance(pairing, Mapping)
        and _code_candidate_matches(pairing, snapshot)
    ):
        return ResolvedLeafWorklist(loaded, path, code=snapshot)
    return _recompute_stale(contract, path, loaded, snapshot, remedy)


def _read_persisted_worklist(path: Path, remedy: str) -> dict[str, Any] | str | None:
    """Read and shape-check ``path``; returns ``None`` if absent, ``str`` if unreadable."""
    try:
        raw_text = observed_text(path)
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError) as error:
        return f"{path}: unreadable worklist: {error}; recompute with {remedy}"

    try:
        loaded = json.loads(raw_text)
    except ValueError as error:
        return f"{path}: unreadable worklist: {error}; recompute with {remedy}"

    if not isinstance(loaded, dict):
        return (
            f"{path}: the persisted worklist is unreadable: root must be a JSON object; "
            f"compute it with {remedy}"
        )
    if shape := worklist_shape_problem(loaded):
        return f"{path}: {shape.message}"
    return loaded


def _recompute_absent(
    contract: WorktreeContract, path: Path, remedy: str
) -> ResolvedLeafWorklist | str:
    with capture_candidate_side() as captured:
        recomputed, error = _run_leaf_worklist(contract)
    if error is not None:
        return f"{path}: could not compute worklist: {error}; compute it with {remedy}"
    if recomputed is None:
        shape = worklist_shape_problem(None)
        assert shape is not None
        return f"{path}: {shape.message}"
    if recomputed.get("state") != "complete":
        return (
            f"{path}: worklist is incomplete ({_incomplete_detail(recomputed)}); "
            f"recompute with {remedy}"
        )
    return ResolvedLeafWorklist(
        recomputed,
        path,
        code=_snapshot_for_worklist(contract, recomputed),
        candidate_side=captured[-1] if captured else None,
    )


def _only_missing_memory_base(recomputed: Mapping[str, Any] | None) -> bool:
    if recomputed is None or recomputed.get("state") != "incomplete":
        return False
    missing = recomputed.get("incomplete")
    return (
        isinstance(missing, list)
        and bool(missing)
        and all(isinstance(one, Mapping) and one.get("input") == "K_B" for one in missing)
    )


def _recompute_stale(
    contract: WorktreeContract,
    path: Path,
    loaded: dict[str, Any],
    snapshot: CodeSnapshot | None,
    remedy: str,
) -> ResolvedLeafWorklist | str:
    with capture_candidate_side() as captured:
        recomputed, error = _run_leaf_worklist(contract)
    if error is None and recomputed is not None and recomputed.get("state") == "complete":
        return ResolvedLeafWorklist(
            recomputed,
            path,
            code=_snapshot_for_worklist(contract, recomputed, existing=snapshot),
            candidate_side=captured[-1] if captured else None,
        )
    if error is None and _only_missing_memory_base(recomputed):
        live_snapshot = snapshot if snapshot is not None else _capture_code_snapshot(contract)
        if _matches_without_memory_base(contract, loaded, live_snapshot):
            # When K_B alone cannot be resolved on recompute, retain the held worklist only after
            # verifying header/digest, code pairing, live K_C, task inputs, and requirement endpoints.
            return ResolvedLeafWorklist(loaded, path, code=live_snapshot)
    detail = error if error is not None else _incomplete_detail(recomputed or loaded)
    return f"{path}: worklist is incomplete ({detail}); recompute with {remedy}"


def _run_leaf_worklist(contract: WorktreeContract) -> tuple[dict[str, Any] | None, str | None]:
    try:
        return leaf_worklist(contract, persist=False), None
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        return None, str(error)


def _snapshot_for_worklist(
    contract: WorktreeContract,
    document: Mapping[str, Any],
    *,
    existing: CodeSnapshot | None = None,
) -> CodeSnapshot | None:
    pairing = document.get("pairing")
    if not isinstance(pairing, Mapping):
        return None
    candidate = pairing.get("candidate")
    tree = candidate.get("tree") if isinstance(candidate, Mapping) else None
    if not isinstance(tree, str) or not tree:
        return None
    if existing is not None and existing.tree == tree:
        return existing
    try:
        return CodeSnapshot.of_tree(contract.code_worktree, tree)
    except (AnchorResolutionError, OSError, RuntimeError, subprocess.SubprocessError):
        return None


def _incomplete_detail(document: Mapping[str, Any]) -> str:
    missing = document.get("incomplete")
    if isinstance(missing, list):
        parts = [
            f"{one.get('input', 'input')}: {one.get('detail', '')}".strip(": ")
            for one in missing
            if isinstance(one, Mapping)
        ]
        if parts:
            return "; ".join(parts)
    return str(document.get("state") or "incomplete")


def _header_items(contract: WorktreeContract, loaded: Mapping[str, Any]) -> list[Any] | None:
    items = loaded.get("items")
    header_ok = (
        loaded.get("schema") == WORKLIST_SCHEMA
        and loaded.get("state") == "complete"
        and loaded.get("incomplete") == []
        and loaded.get("owner") == (contract.leaf_id or None)
        and isinstance(items, list)
        and loaded.get("digest") == worklist_digest("complete", items, [])
    )
    return items if header_ok and isinstance(items, list) else None


def _pre_code_checks_match(contract: WorktreeContract, loaded: Mapping[str, Any]) -> bool:
    """Verify every worklist input that does not require capturing the code worktree."""
    if contract.memory_worktree is None:
        return False
    items = _header_items(contract, loaded)
    pairing = loaded.get("pairing")
    if items is None or not isinstance(pairing, Mapping):
        return False
    if pairing.get("codeRepository") != str(contract.code_repo_path):
        return False
    mem_repo = contract.memory_repo_path or contract.memory_worktree
    if pairing.get("memoryRepository") != str(mem_repo):
        return False
    return (
        _task_inputs_match(contract, loaded, items)
        and _requirement_endpoints_match(contract, loaded.get("reconsideration"))
        and _code_base_matches(contract, pairing)
        and _memory_base_matches(contract, pairing)
        and _memory_candidate_matches(contract, pairing)
    )


def _matches_without_memory_base(
    contract: WorktreeContract, loaded: Mapping[str, Any], snapshot: CodeSnapshot | None
) -> bool:
    """Verify every live worklist input except recorded memory base ``K_B``."""
    if snapshot is None or contract.memory_worktree is None:
        return False
    items = _header_items(contract, loaded)
    pairing = loaded.get("pairing")
    if items is None or not isinstance(pairing, Mapping):
        return False
    return (
        _code_pairing_matches(contract, pairing, snapshot)
        and _memory_candidate_matches(contract, pairing)
        and _task_inputs_match(contract, loaded, items)
        and _requirement_endpoints_match(contract, loaded.get("reconsideration"))
    )


def _code_candidate_matches(pairing: Mapping[str, Any], snapshot: CodeSnapshot) -> bool:
    cand_map = pairing.get("candidate")
    return isinstance(cand_map, Mapping) and cand_map.get("tree") == snapshot.tree


def _code_base_matches(contract: WorktreeContract, pairing: Mapping[str, Any]) -> bool:
    base_map = pairing.get("base")
    if not isinstance(base_map, Mapping):
        return False
    if pairing.get("codeRepository") != str(contract.code_repo_path):
        return False
    base_commit = _rev_parse(contract.code_repo_path, f"{contract.code_base_commit}^{{commit}}")
    base_tree = _rev_parse(contract.code_repo_path, f"{contract.code_base_commit}^{{tree}}")
    return (
        base_commit is not None
        and base_tree is not None
        and base_map.get("commit") == base_commit
        and base_map.get("tree") == base_tree
    )


def _code_pairing_matches(
    contract: WorktreeContract, pairing: Mapping[str, Any], snapshot: CodeSnapshot
) -> bool:
    return _code_candidate_matches(pairing, snapshot) and _code_base_matches(contract, pairing)


def _memory_candidate_matches(contract: WorktreeContract, pairing: Mapping[str, Any]) -> bool:
    assert contract.memory_worktree is not None
    mem_cand_map = pairing.get("memoryCandidate")
    if not isinstance(mem_cand_map, Mapping):
        return False
    mem_repo = contract.memory_repo_path or contract.memory_worktree
    if pairing.get("memoryRepository") != str(mem_repo):
        return False
    try:
        cand_mem_key = directory_key(contract.memory_worktree)
    except (OSError, ValueError):
        return False
    return mem_cand_map.get("tree") == cand_mem_key and mem_cand_map.get("location") == str(
        contract.memory_worktree.resolve()
    )


def _memory_base_matches(contract: WorktreeContract, pairing: Mapping[str, Any]) -> bool:
    assert contract.memory_worktree is not None
    mem_base_map = pairing.get("memoryBase")
    if not isinstance(mem_base_map, Mapping):
        return False
    mem_repo = contract.memory_repo_path or contract.memory_worktree
    try:
        recorded_mem_base = recorded_memory_base(contract)
    except (RecordedMemoryBaseError, OSError, ValueError):
        return False
    mem_base_tree = _rev_parse(mem_repo, f"{recorded_mem_base}^{{tree}}")
    return (
        mem_base_tree is not None
        and mem_base_map.get("commit") == recorded_mem_base
        and mem_base_map.get("tree") == mem_base_tree
    )


def _task_inputs_match(
    contract: WorktreeContract, loaded: Mapping[str, Any], items: list[Any]
) -> bool:
    try:
        maintenance = leaf_maintenance_scope(contract)
        expected_effects = leaf_expected_effects(contract)
        consolidation = leaf_consolidation_list(contract)
    except LeafDocumentUnresolved:
        return False
    scope = loaded.get("scope")
    if (
        not isinstance(scope, Mapping)
        or bool(scope.get("knowledgeMaintenanceScope")) != maintenance
    ):
        return False
    if not _planned_effects_match(loaded.get("plannedEffects"), expected_effects):
        return False
    if consolidation is not None:
        # Consolidation leaves recompute to guarantee exact list parity.
        return False
    return not any(
        isinstance(item, Mapping)
        and (item.get("kind") == "consolidation_target" or item.get("consolidationListed"))
        for item in items
    )


def _planned_effects_match(planned: Any, expected_effects: Any) -> bool:
    if not isinstance(planned, Mapping):
        return False
    if expected_effects is None:
        return planned.get("declared") is False
    raw_entries = planned.get("entries")
    if (
        planned.get("declared") is not True
        or not isinstance(raw_entries, list)
        or not all(isinstance(d, Mapping) for d in raw_entries)
    ):
        return False
    recorded_sig = [
        (d.get("subject"), d.get("effect"), d.get("requirementRef")) for d in raw_entries
    ]
    live_sig = [(d.subject, d.effect, d.requirement_ref) for d in expected_effects]
    return recorded_sig == live_sig


def _requirement_endpoints_match(contract: WorktreeContract, reconsideration: Any) -> bool:
    if not isinstance(reconsideration, Mapping):
        return True
    links = reconsideration.get("links")
    if not isinstance(links, list):
        return True
    approval_cache: dict[tuple[Path, str], RequirementApproval] = {}
    return all(
        _requirement_link_matches(contract, entry, approval_cache)
        for entry in links
        if isinstance(entry, Mapping) and "endpoint" in entry
    )


def _parse_requirement_target(target: str) -> tuple[str, str, str] | None:
    """Parse ``<repo>/<task_path>#<id>@<version>`` into ``(repo, task_path, req_id)``."""
    location, sep, ref_part = target.partition("#")
    if not sep or not location or not ref_part:
        return None
    req_id, at_sep, version = ref_part.partition("@")
    if not at_sep or not req_id or not version:
        return None
    repo, slash, task_path = location.partition("/")
    if not slash or not repo or repo in {".", ".."} or "\\" in repo:
        return None
    try:
        normalized_path = require_repository_path(task_path)
    except ValueError:
        return None
    return repo, normalized_path, req_id


def _requirement_link_matches(
    contract: WorktreeContract,
    entry: Mapping[str, Any],
    approval_cache: dict[tuple[Path, str], RequirementApproval],
) -> bool:
    target = entry.get("target")
    if (
        entry.get("endpoint") != "resolved"
        or not isinstance(target, str)
        or contract.coordination_root is None
    ):
        return False
    parsed = _parse_requirement_target(target)
    if parsed is None:
        return False
    repo, task_path, req_id = parsed
    tasks = contract.coordination_root / "tasks" / repo
    active = tasks / task_path
    archived = tasks / "0_archive" / task_path
    task_root = archived if not active.is_dir() and archived.is_dir() else active
    cache_key = (task_root, req_id)
    approval = approval_cache.get(cache_key)
    if approval is None:
        approval = requirement_approval(task_root, req_id)
        approval_cache[cache_key] = approval
    return approval.state == entry.get("approvalState") and approval.latest == entry.get(
        "latestApproved"
    )


def _rev_parse(repository: Path, spec: str) -> str | None:
    try:
        result = run_git(
            repository,
            ["rev-parse", "--verify", "--quiet", spec],
            GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None
