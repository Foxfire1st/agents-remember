"""Crash-safe post-landing debt sidecar, pre-PR attestation verification, and partial-landing ack (L93-R4)."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from agents_remember.kernel.agentic_settings import load_agentic_settings
from agents_remember.kernel.atomic_write import atomic_write_bytes
from agents_remember.kernel.coordination_context.contract_sidecars import (
    PARTIAL_LANDINGS_FILENAME,
    PARTIAL_LANDINGS_SCHEMA,
    POST_LANDING_DEBT_FILENAME,
    POST_LANDING_DEBT_SCHEMA,
    PRE_PR_ATTESTATION_FILENAME,
    PRE_PR_ATTESTATION_SCHEMA,
    canonical_sidecar_path,
    clear_contract_sidecar,
    fsync_directory,
    legacy_sidecar_path,
    read_contract_sidecar,
    read_contract_sidecar_with_bytes,
    read_single_sidecar_with_bytes,
    write_contract_sidecar,
)
from agents_remember.kernel.git_command import (
    GIT_METADATA_TIMEOUT_SECONDS,
    GitRunnerOptions,
    run_git,
)
from agents_remember.models.task_retirement import PostLandingDebt
from agents_remember.worktrees.integration.landing_debt.format import stale_entries_answer
from agents_remember.worktrees.integration.landing_debt.landing_policy import (
    DebtSidecarMatchObservation,
    PartialLandingRowObservation,
    integration_state_from_str,
    partial_landing_row_acknowledges_tips,
    retirement_allows_contract_stale_entries_fallback,
    sidecar_matches_contract_landing,
)
from agents_remember.worktrees.modules.git import is_ancestor
from agents_remember.worktrees.modules.quality.master_full_check_attestation import (
    MASTER_FULL_CHECK_ATTESTATION_SCHEMA,
    iter_outside_scratch_attestations,
)
from agents_remember.worktrees.services import StaleDocumentsDebt, StaleEntryDebt
from agents_remember.worktrees.worktree_contract import WorktreeContract

MAX_PARTIAL_LANDING_ACKS = 32
_HEX_OID_RE = re.compile(r"^[0-9a-f]{40,64}$")
DEFAULT_REPAIR_ROUTE = (
    "Open a knowledge-maintenance leaf (knowledgeMaintenanceScope: true) or a maintenance task "
    "under 261112-BUG to re-anchor stale entries and update or confirm stale documents."
)


def debt_sidecar_path(contract: WorktreeContract) -> Path:
    """Canonical ``<contract_dir>/.ar-sidecars/post-landing-debt.json`` path."""

    return canonical_sidecar_path(contract.contract_path, POST_LANDING_DEBT_FILENAME)


def partial_landings_path(contract: WorktreeContract) -> Path:
    """Canonical ``<contract_dir>/.ar-sidecars/partial-landings.json`` path."""

    return canonical_sidecar_path(contract.contract_path, PARTIAL_LANDINGS_FILENAME)


def pre_pr_attestation_path(contract: WorktreeContract) -> Path:
    """Canonical ``<contract_dir>/.ar-sidecars/pre-pr-attestation.json`` path."""

    return canonical_sidecar_path(contract.contract_path, PRE_PR_ATTESTATION_FILENAME)


def _debt_identity_matches(contract: WorktreeContract) -> Callable[[dict[str, Any]], bool]:
    def _matches(raw: dict[str, Any]) -> bool:
        if not isinstance(raw.get("codeCommit"), str) or not raw.get("codeCommit"):
            return False
        if "taskId" in raw and raw.get("taskId") != contract.task_id:
            return False
        return (
            "contractPath" not in raw
            or raw.get("contractPath") == contract.contract_path.as_posix()
        )

    return _matches


def _partial_landings_identity_matches(
    contract: WorktreeContract,
) -> Callable[[dict[str, Any]], bool]:
    def _matches(raw: dict[str, Any]) -> bool:
        if not isinstance(raw.get("acknowledgements"), list):
            return False
        return "taskId" not in raw or raw.get("taskId") == contract.task_id

    return _matches


def _git_stdout(repository: Path, args: list[str]) -> str | None:
    try:
        result = run_git(repository, args, GitRunnerOptions(timeout=GIT_METADATA_TIMEOUT_SECONDS))
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _attested_side_matches(
    repository: Path,
    *,
    landed_commit: str,
    attested_head: str,
    attested_tree: str | None,
) -> bool:
    """Verify a canonical hex attested PR head matches the landed commit, merged PR parent, or tree."""

    if not landed_commit or not _HEX_OID_RE.fullmatch(attested_head):
        return False
    canonical_head = _git_stdout(
        repository, ["rev-parse", "--verify", "--quiet", f"{attested_head}^{{commit}}"]
    )
    canonical_landed = _git_stdout(
        repository, ["rev-parse", "--verify", "--quiet", f"{landed_commit}^{{commit}}"]
    )
    if not canonical_head or not canonical_landed:
        return False
    head_tree = _git_stdout(
        repository, ["rev-parse", "--verify", "--quiet", f"{canonical_head}^{{tree}}"]
    )
    landed_tree = _git_stdout(
        repository, ["rev-parse", "--verify", "--quiet", f"{canonical_landed}^{{tree}}"]
    )
    if not head_tree or not landed_tree or (attested_tree and head_tree != attested_tree):
        return False
    if canonical_head == canonical_landed or head_tree == landed_tree:
        return True
    parents_line = _git_stdout(repository, ["rev-list", "--parents", "-n", "1", canonical_landed])
    # parts[1] is the merge commit's first parent (the target base branch before the PR merge),
    # never the attested PR head; only merged branch parents (parts[2:]) may satisfy the match.
    return bool(parents_line) and canonical_head in parents_line.split()[2:]


def _attestation_passes_contract(
    contract: WorktreeContract,
    raw: dict[str, Any] | None,
    *,
    code_commit: str,
    memory_commit: str,
) -> bool:
    return (
        raw is not None
        and raw.get("verdict") == "pass"
        and _attestation_matches_contract(
            contract, raw, code_commit=code_commit, memory_commit=memory_commit
        )
    )


def _attestation_matches_contract(
    contract: WorktreeContract,
    raw: dict[str, Any],
    *,
    code_commit: str,
    memory_commit: str,
) -> bool:
    code_head = raw.get("codeHead") or raw.get("codeCommit")
    code_tree = raw.get("codeTree")
    if not isinstance(code_head, str) or (code_tree is not None and not isinstance(code_tree, str)):
        return False
    if not _attested_side_matches(
        contract.code_repo_path,
        landed_commit=code_commit,
        attested_head=code_head,
        attested_tree=code_tree,
    ):
        return False
    if contract.memory_mode != "external":
        return True
    if contract.memory_repo_path is None or not memory_commit:
        return False
    memory_head = raw.get("memoryHead") or raw.get("memoryContentCommit")
    memory_tree = raw.get("memoryTree")
    if not isinstance(memory_head, str) or (
        memory_tree is not None and not isinstance(memory_tree, str)
    ):
        return False
    return _attested_side_matches(
        contract.memory_repo_path,
        landed_commit=memory_commit,
        attested_head=memory_head,
        attested_tree=memory_tree,
    )


def verify_pre_pr_attestation(
    contract: WorktreeContract,
    *,
    code_commit: str,
    memory_commit: str,
) -> Literal["passed", "bypassed"]:
    """Check whether a valid pre-PR attestation matches the actual landed commits/parents/trees."""

    contract_raw = read_contract_sidecar(
        contract.contract_path, PRE_PR_ATTESTATION_FILENAME, PRE_PR_ATTESTATION_SCHEMA
    )
    if _attestation_passes_contract(
        contract, contract_raw, code_commit=code_commit, memory_commit=memory_commit
    ):
        return "passed"
    reports_found = read_single_sidecar_with_bytes(
        contract.worktree_group / "reports" / PRE_PR_ATTESTATION_FILENAME,
        PRE_PR_ATTESTATION_SCHEMA,
        label=f"reports {PRE_PR_ATTESTATION_FILENAME}",
    )
    if reports_found is not None and _attestation_passes_contract(
        contract, reports_found[2], code_commit=code_commit, memory_commit=memory_commit
    ):
        return "passed"
    require_full = load_agentic_settings(
        contract.coordination_root, contract.code_repo_path
    ).quality_gate.master_full_check
    for raw in iter_outside_scratch_attestations(contract):
        if (
            raw.get("schema") != MASTER_FULL_CHECK_ATTESTATION_SCHEMA
            or raw.get("verdict") != "pass"
            or raw.get("releaseIntent") != "final"
        ):
            continue
        if require_full and raw.get("mode") != "full":
            continue
        if _attestation_matches_contract(
            contract, raw, code_commit=code_commit, memory_commit=memory_commit
        ):
            return "passed"
    return "bypassed"


@dataclass(frozen=True)
class DebtCaptureSpec:
    """Inputs for building or staging a canonical ``post-landing-debt.json`` record."""

    code_commit: str
    memory_commit: str
    code_base: str
    memory_base: str
    stale_entries: Sequence[StaleEntryDebt]
    stale_documents: StaleDocumentsDebt | None
    pre_pr_gate: Literal["passed", "bypassed"]
    repair_route: str = DEFAULT_REPAIR_ROUTE
    inherited_open_history: Sequence[str] = ()


def build_debt_record(spec: DebtCaptureSpec) -> dict[str, Any]:
    """Build the canonical post-landing debt payload keyed to the judged commits and base pair."""

    entries_block = (
        stale_entries_answer(
            spec.stale_entries,
            pre_pr_gate=spec.pre_pr_gate,
            repair_route=spec.repair_route,
        )
        if spec.stale_entries
        else None
    )
    stale_documents = spec.stale_documents
    docs_count = stale_documents.count if stale_documents is not None else 0
    docs_list = list(stale_documents.documents) if stale_documents is not None else []
    since_base = list(stale_documents.refused_since_base) if stale_documents is not None else []
    by_leaf = (
        {doc: list(leaves) for doc, leaves in stale_documents.refused_by_own_leaf}
        if stale_documents is not None
        else {}
    )
    docs_answer = (
        dict(stale_documents.answer)
        if stale_documents is not None and stale_documents.answer is not None
        else None
    )
    if docs_answer is not None and docs_count > 0:
        docs_answer.setdefault("prePrGate", spec.pre_pr_gate)
        docs_answer.setdefault("repairRoute", spec.repair_route)
    record: dict[str, Any] = {
        "schema": POST_LANDING_DEBT_SCHEMA,
        "codeCommit": spec.code_commit,
        "memoryContentCommit": spec.memory_commit,
        "codeBase": spec.code_base,
        "memoryBase": spec.memory_base,
        "prePrGate": spec.pre_pr_gate,
        "repairRoute": spec.repair_route,
        "staleEntries": [entry.key for entry in spec.stale_entries],
        "staleEntryCount": len(spec.stale_entries),
        "staleEntriesAnswer": entries_block,
        "staleDocuments": docs_list,
        "staleDocumentCount": docs_count,
        "refusedSinceBase": since_base,
        "refusedByOwnLeaf": by_leaf,
        "staleDocumentsAnswer": docs_answer,
    }
    if spec.inherited_open_history:
        record["inheritedOpenHistory"] = list(spec.inherited_open_history)
    return record


def stage_post_landing_debt(
    contract: WorktreeContract,
    spec: DebtCaptureSpec,
) -> tuple[Path, dict[str, Any]]:
    """Durably write and fsync the post-landing debt sidecar BEFORE contract publication."""

    record = build_debt_record(spec)
    path = write_contract_sidecar(
        contract.contract_path,
        POST_LANDING_DEBT_FILENAME,
        POST_LANDING_DEBT_SCHEMA,
        record,
        identity_check=_debt_identity_matches(contract),
    )
    return path, record


def clear_post_landing_debt(contract: WorktreeContract) -> None:
    """Remove legacy post-landing debt copies BEFORE clearing the canonical sidecar."""

    clear_contract_sidecar(
        contract.contract_path,
        POST_LANDING_DEBT_FILENAME,
        POST_LANDING_DEBT_SCHEMA,
        extra_legacy_paths=(contract.worktree_group / POST_LANDING_DEBT_FILENAME,),
        identity_check=_debt_identity_matches(contract),
    )


def clear_partial_landings(contract: WorktreeContract) -> None:
    """Remove legacy partial-landings copies BEFORE clearing the canonical sidecar."""

    clear_contract_sidecar(
        contract.contract_path,
        PARTIAL_LANDINGS_FILENAME,
        PARTIAL_LANDINGS_SCHEMA,
        identity_check=_partial_landings_identity_matches(contract),
    )


@dataclass(frozen=True)
class ReopenSidecarBackup:
    """Exact original sidecar bytes and archive paths captured during ``task_reopen``."""

    originals: tuple[tuple[Path, bytes], ...]
    archived: tuple[Path, ...]
    archive_dir: Path | None = None


def _reopen_sidecar_targets(contract: WorktreeContract) -> tuple[tuple[str, Path, str], ...]:
    """Exact legacy and canonical paths for ``post-landing-debt.json`` and ``partial-landings.json``."""

    debt_canonical = canonical_sidecar_path(contract.contract_path, POST_LANDING_DEBT_FILENAME)
    debt_legacy = legacy_sidecar_path(contract.contract_path, POST_LANDING_DEBT_FILENAME)
    debt_group = contract.worktree_group / POST_LANDING_DEBT_FILENAME
    partial_canonical = canonical_sidecar_path(contract.contract_path, PARTIAL_LANDINGS_FILENAME)
    partial_legacy = legacy_sidecar_path(contract.contract_path, PARTIAL_LANDINGS_FILENAME)
    candidates = [
        ("legacy-post-landing-debt.json", debt_legacy, POST_LANDING_DEBT_SCHEMA),
        ("worktree-group-post-landing-debt.json", debt_group, POST_LANDING_DEBT_SCHEMA),
        ("canonical-post-landing-debt.json", debt_canonical, POST_LANDING_DEBT_SCHEMA),
        ("legacy-partial-landings.json", partial_legacy, PARTIAL_LANDINGS_SCHEMA),
        ("canonical-partial-landings.json", partial_canonical, PARTIAL_LANDINGS_SCHEMA),
    ]
    seen: set[Path] = set()
    ordered: list[tuple[str, Path, str]] = []
    for archive_name, path, schema in candidates:
        if path in seen:
            continue
        seen.add(path)
        ordered.append((archive_name, path, schema))
    return tuple(ordered)


def inspect_reopen_sidecars(contract: WorktreeContract) -> tuple[tuple[str, Path, bytes], ...]:
    """Validate and snapshot prior-generation debt/partial-landing sidecars (ENOENT-only absent)."""

    captured: list[tuple[str, Path, bytes]] = []
    for archive_name, path, schema in _reopen_sidecar_targets(contract):
        found = read_single_sidecar_with_bytes(path, schema, label=archive_name)
        if found is not None:
            captured.append((archive_name, found[0], found[1]))
    return tuple(captured)


def archive_and_clear_reopen_sidecars(
    contract: WorktreeContract, *, archive_dir: Path
) -> ReopenSidecarBackup:
    """Back up prior-generation debt/partial-landing sidecars, then remove them legacy-first."""

    captured = inspect_reopen_sidecars(contract)
    if not captured:
        return ReopenSidecarBackup(originals=(), archived=(), archive_dir=None)
    originals = tuple((path, raw_bytes) for _, path, raw_bytes in captured)
    archived: list[Path] = []
    archive_dir.mkdir(parents=True, exist_ok=True)
    try:
        for archive_name, _path, raw_bytes in captured:
            dest = archive_dir / archive_name
            atomic_write_bytes(dest, raw_bytes)
            archived.append(dest)
        fsync_directory(archive_dir)
        clear_post_landing_debt(contract)
        clear_partial_landings(contract)
    except BaseException:
        restore_reopen_sidecars(
            ReopenSidecarBackup(
                originals=originals,
                archived=tuple(archived),
                archive_dir=archive_dir,
            )
        )
        raise
    return ReopenSidecarBackup(
        originals=originals,
        archived=tuple(archived),
        archive_dir=archive_dir,
    )


def restore_reopen_sidecars(backup: ReopenSidecarBackup) -> None:
    """Restore exact original sidecar bytes and clean up failed backup files on reopen rollback."""

    parents: set[Path] = set()
    for original_path, raw_bytes in backup.originals:
        original_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(original_path, raw_bytes)
        parents.add(original_path.parent)
    for parent in parents:
        fsync_directory(parent)
    for archived_path in backup.archived:
        with suppress(OSError):
            archived_path.unlink(missing_ok=True)
    if backup.archive_dir is not None:
        with suppress(OSError):
            backup.archive_dir.rmdir()


def read_post_landing_debt(contract: WorktreeContract) -> dict[str, Any] | None:
    """Read the staged post-landing debt sidecar for ``contract`` with ENOENT-only fallback."""

    return read_contract_sidecar(
        contract.contract_path,
        POST_LANDING_DEBT_FILENAME,
        POST_LANDING_DEBT_SCHEMA,
        extra_legacy_paths=(contract.worktree_group / POST_LANDING_DEBT_FILENAME,),
    )


def matching_post_landing_debt(
    contract: WorktreeContract,
    *,
    code_commit: str,
    memory_commit: str,
) -> dict[str, Any] | None:
    """Return the staged debt sidecar only when it matches the exact landed commit pair."""

    stored = read_post_landing_debt(contract)
    if stored is None:
        return None
    if stored.get("codeCommit") != code_commit:
        return None
    if stored.get("memoryContentCommit", "") != memory_commit:
        return None
    return stored


def _text_or(raw: dict[str, Any], key: str, *fallbacks: str) -> str:
    value = raw.get(key)
    if value:
        return str(value)
    for fallback in fallbacks:
        if fallback:
            return fallback
    return ""


def _refused_by_leaf_map(raw: dict[str, Any]) -> dict[str, list[str]]:
    source = raw.get("refusedByOwnLeaf")
    if not isinstance(source, dict):
        return {}
    return {str(k): [str(leaf) for leaf in v] for k, v in source.items()}


def _debt_model_from_sidecar(
    contract: WorktreeContract,
    raw: dict[str, Any],
) -> PostLandingDebt | None:
    entries = list(raw.get("staleEntries") or [])
    docs = list(raw.get("staleDocuments") or [])
    if not entries and not docs:
        return None
    return PostLandingDebt(
        codeCommit=_text_or(raw, "codeCommit", contract.integrated_code_commit),
        memoryContentCommit=_text_or(
            raw, "memoryContentCommit", contract.integrated_memory_content_commit
        ),
        codeBase=_text_or(raw, "codeBase", contract.code_base_commit),
        memoryBase=_text_or(raw, "memoryBase", contract.memory_base_commit),
        prePrGate="passed" if raw.get("prePrGate") == "passed" else "bypassed",
        staleEntries=entries,
        staleEntryCount=int(raw.get("staleEntryCount", len(entries))),
        staleDocuments=docs,
        staleDocumentCount=int(raw.get("staleDocumentCount", len(docs))),
        refusedSinceBase=list(raw.get("refusedSinceBase") or []),
        refusedByOwnLeaf=_refused_by_leaf_map(raw),
        repairRoute=_text_or(raw, "repairRoute", DEFAULT_REPAIR_ROUTE),
    )


def _debt_model_from_contract_entries(contract: WorktreeContract) -> PostLandingDebt:
    return PostLandingDebt(
        codeCommit=contract.integrated_code_commit or contract.code_commit or "unknown",
        memoryContentCommit=contract.integrated_memory_content_commit
        or contract.memory_content_commit
        or "",
        codeBase=contract.code_base_commit,
        memoryBase=contract.memory_base_commit,
        prePrGate="bypassed",
        staleEntries=list(contract.stale_entries),
        staleEntryCount=len(contract.stale_entries),
        staleDocuments=[],
        staleDocumentCount=0,
        refusedSinceBase=[],
        refusedByOwnLeaf={},
        repairRoute=DEFAULT_REPAIR_ROUTE,
    )


def _sidecar_matches_contract_landing(
    contract: WorktreeContract,
    raw: dict[str, Any],
) -> bool:
    return sidecar_matches_contract_landing(
        DebtSidecarMatchObservation(
            integration_status=integration_state_from_str(contract.integration_status),
            has_integrated_code_commit=bool(contract.integrated_code_commit),
            code_commit_matches=raw.get("codeCommit") == contract.integrated_code_commit,
            memory_commit_matches=(
                raw.get("memoryContentCommit", "") == contract.integrated_memory_content_commit
            ),
        )
    )


def post_landing_debt_for_retirement(
    contract: WorktreeContract,
) -> tuple[PostLandingDebt | None, tuple[Path, bytes] | None]:
    """Read structured post-landing debt for ``retire_master`` and its raw evidence bytes."""

    found = read_contract_sidecar_with_bytes(
        contract.contract_path,
        POST_LANDING_DEBT_FILENAME,
        POST_LANDING_DEBT_SCHEMA,
        extra_legacy_paths=(contract.worktree_group / POST_LANDING_DEBT_FILENAME,),
    )
    if found is not None:
        candidate, raw_bytes, raw = found
        if _sidecar_matches_contract_landing(contract, raw):
            return _debt_model_from_sidecar(contract, raw), (candidate, raw_bytes)
    if retirement_allows_contract_stale_entries_fallback(
        integration_status=integration_state_from_str(contract.integration_status),
        has_integrated_code_commit=bool(contract.integrated_code_commit),
        has_contract_stale_entries=bool(contract.stale_entries),
    ):
        return _debt_model_from_contract_entries(contract), None
    return None, None


def _is_ancestor_safe(repository: Path, ancestor: str, descendant: str) -> bool:
    if not ancestor or not descendant or not repository.exists():
        return False
    try:
        return is_ancestor(repository, ancestor, descendant)
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return False


def _entry_superseded_by(
    contract: WorktreeContract,
    existing_entry: dict[str, str],
    *,
    code_tip: str,
    memory_tip: str,
) -> bool:
    old_code = existing_entry.get("codeTip") or existing_entry.get("codeCommit") or ""
    if not _is_ancestor_safe(contract.code_repo_path, old_code, code_tip):
        return False
    if contract.memory_mode != "external" or contract.memory_repo_path is None:
        return True
    old_mem = existing_entry.get("memoryTip") or existing_entry.get("memoryContentCommit") or ""
    return _is_ancestor_safe(contract.memory_repo_path, old_mem, memory_tip)


def record_partial_landing(
    contract: WorktreeContract,
    *,
    code_commit: str,
    memory_commit: str,
    code_tip: str,
    memory_tip: str,
) -> Path:
    """Durably record a bounded nonterminal partial-landing acknowledgement for a standing master."""

    entry = {
        "codeCommit": code_commit,
        "memoryContentCommit": memory_commit,
        "codeTip": code_tip,
        "memoryTip": memory_tip,
    }
    kept = [
        row
        for row in _read_partial_landings(contract)
        if row != entry
        and not _entry_superseded_by(contract, row, code_tip=code_tip, memory_tip=memory_tip)
    ]
    kept.append(entry)
    if len(kept) > MAX_PARTIAL_LANDING_ACKS:
        kept = kept[-MAX_PARTIAL_LANDING_ACKS:]
    return write_contract_sidecar(
        contract.contract_path,
        PARTIAL_LANDINGS_FILENAME,
        PARTIAL_LANDINGS_SCHEMA,
        {"schema": PARTIAL_LANDINGS_SCHEMA, "acknowledgements": kept},
        identity_check=_partial_landings_identity_matches(contract),
    )


def _read_partial_landings(contract: WorktreeContract) -> list[dict[str, str]]:
    raw = read_contract_sidecar(
        contract.contract_path, PARTIAL_LANDINGS_FILENAME, PARTIAL_LANDINGS_SCHEMA
    )
    if raw is None:
        return []
    rows = raw.get("acknowledgements")
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def _checkpoint_commit_covers_tips(
    contract: WorktreeContract,
    *,
    code_tip: str,
    memory_tip: str,
) -> bool:
    if contract.integration_status != "checkpointed" or not contract.integrated_code_commit:
        return False
    code_ok = contract.integrated_code_commit == code_tip or _is_ancestor_safe(
        contract.code_repo_path, code_tip, contract.integrated_code_commit
    )
    if not code_ok:
        return False
    if contract.memory_mode != "external":
        return True
    mem_landed = contract.integrated_memory_content_commit
    if not mem_landed:
        return False
    if mem_landed == memory_tip:
        return True
    return contract.memory_repo_path is not None and _is_ancestor_safe(
        contract.memory_repo_path, memory_tip, mem_landed
    )


def _row_tip_contained(repository: Path | None, tip: str, commit: str) -> bool:
    if not tip or not commit:
        return False
    if tip == commit:
        return True
    return repository is not None and _is_ancestor_safe(repository, tip, commit)


def is_partial_landing_acknowledged(
    contract: WorktreeContract,
    *,
    code_tip: str,
    memory_tip: str,
) -> bool:
    """Whether ``(code_tip, memory_tip)`` was durably acknowledged as a partial landing."""

    if _checkpoint_commit_covers_tips(contract, code_tip=code_tip, memory_tip=memory_tip):
        return True
    external = contract.memory_mode == "external"
    for entry in _read_partial_landings(contract):
        row_code_tip = entry.get("codeTip", "")
        row_code_commit = entry.get("codeCommit", "")
        row_mem_tip = entry.get("memoryTip", "")
        row_mem_commit = entry.get("memoryContentCommit", "")
        code_tip_matches = bool(code_tip) and row_code_tip == code_tip
        mem_tip_matches = bool(memory_tip) and row_mem_tip == memory_tip
        obs = PartialLandingRowObservation(
            code_tip_matches_row_tip=code_tip_matches,
            memory_tip_matches_row_tip=mem_tip_matches,
            code_tip_matches_row_commit=bool(code_tip) and row_code_commit == code_tip,
            memory_tip_matches_row_commit=bool(memory_tip) and row_mem_commit == memory_tip,
            is_external_memory=external,
            row_code_tip_contained_in_commit=(
                _row_tip_contained(contract.code_repo_path, row_code_tip, row_code_commit)
                if code_tip_matches
                else False
            ),
            row_memory_tip_contained_in_commit=(
                _row_tip_contained(contract.memory_repo_path, row_mem_tip, row_mem_commit)
                if external and mem_tip_matches
                else False
            ),
        )
        if partial_landing_row_acknowledges_tips(obs):
            return True
    return False
