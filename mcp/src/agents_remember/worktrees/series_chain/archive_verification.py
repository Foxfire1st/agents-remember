"""Cryptographic, confinement, and identity verification for archived leaf enclosures."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from agents_remember.models.lifecycles.enclosure import (
    LifecycleEnclosureLocator,
    LifecycleEnclosureManifest,
    TerminalEnclosureArchive,
    TerminalEnclosurePredecessor,
    TerminalEnclosureReceipt,
)
from agents_remember.models.lifecycles.operation import LifecycleOperationRecord
from agents_remember.worktrees.integration.lifecycle.lifecycle_enclosure_terminal import (
    TerminalCleanupContractAuthority,
    _require_archived_contract_identity,
    terminal_cleanup_contract_authority,
    terminal_enclosure_archive_paths,
)
from agents_remember.worktrees.integration.lifecycle.lifecycle_operation_binding import (
    ENCLOSURE_MANIFEST_NAME,
    LIFECYCLE_DIRECTORY_NAME,
    require_confined_worktree_group,
    sha256_bytes,
    verify_manifest_locator_binding,
)
from agents_remember.worktrees.integration.lifecycle.lifecycle_operation_location_errors import (
    LifecycleOperationLocationError,
    location_path_presence,
    read_location_bytes,
)
from agents_remember.worktrees.queue.closeout_queue import CloseoutQueueError
from agents_remember.worktrees.worktree_contract import (
    ContractError,
    WorktreeContract,
    parse_contract_text,
)

type AuthorityRange = tuple[str, str, str]


@dataclass(frozen=True, order=True)
class GenerationKey:
    """Typed internal key ``(canonical_leaf_id, full_generation_id)`` for one leaf generation."""

    leaf_id: str
    generation_id: str

    def display(self) -> str:
        """Human-readable label for refusal text (shortens 64-hex generation IDs only here)."""

        if self.generation_id == "live":
            return self.leaf_id
        return f"{self.leaf_id}@{self.generation_id[:12]}"


@dataclass(frozen=True)
class ExpansionTips:
    """Judged code and external-memory tips against which archived hops are classified."""

    code_tip: str
    memory_tip: str = ""


@dataclass(frozen=True)
class LeafWalkContext:
    """Immutable canonical identity context for one leaf's archive-chain walk."""

    series: WorktreeContract
    leaf: WorktreeContract
    coordination_root: Path
    confined_contract: Path
    expected_locator_id: str
    tips: ExpansionTips


def _pair_from_authority(authority: object, side: str, label: str) -> AuthorityRange | None:
    if authority is None:
        return None
    if side == "code":
        base = getattr(authority, "codeSourceCommit", "")
        head = getattr(authority, "codeCandidateCommit", "")
    elif side == "memory":
        base = getattr(authority, "memorySourceCommit", "")
        head = getattr(authority, "memoryContentCommit", "")
    else:
        return None
    if not label or not base or not head or base == head:
        return None
    return (label, str(base), str(head))


def extract_archive_authority_ranges(
    series: WorktreeContract,
    archive: TerminalEnclosureArchive,
    key: GenerationKey,
) -> tuple[AuthorityRange | None, AuthorityRange | None]:
    """Extract per-side ``(B, H)`` from the archive's own ``integrate-operation.json`` only."""

    matches = [
        entry
        for entry in archive.canonicalEntries
        if entry.relativePath.rsplit("/", 1)[-1] == "integrate-operation.json"
    ]
    if not matches:
        return None, None
    if len(matches) > 1:
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"master {series.task_id!r}: archived generation {key.display()!r} contains "
            "multiple integrate-operation.json entries; repair the terminal archive before retry",
        )
    try:
        record = LifecycleOperationRecord.model_validate_json(matches[0].content)
    except (ValidationError, ValueError) as error:
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"master {series.task_id!r}: archived generation {key.display()!r} holds a corrupt "
            f"integrate-operation.json ({type(error).__name__}: {error}); repair the archive "
            "before retry",
        ) from error
    label = key.display()
    return (
        _pair_from_authority(record.integrationAuthority, "code", label),
        _pair_from_authority(record.integrationAuthority, "memory", label),
    )


def verify_archive_manifest_entry(
    coordination_root: Path,
    archive: TerminalEnclosureArchive,
) -> None:
    """Recompute bindingFingerprint and publicationRequestId from embedded manifest bytes."""

    matches = [
        entry for entry in archive.canonicalEntries if entry.relativePath == ENCLOSURE_MANIFEST_NAME
    ]
    if len(matches) != 1:
        raise LifecycleOperationLocationError(
            "operation-location-terminal-proof-invalid",
            "the terminal archive does not hold one exact enclosure-manifest.json entry",
            expected={"relativePath": ENCLOSURE_MANIFEST_NAME, "count": 1},
            observed={"count": len(matches)},
        )
    verify_manifest_locator_binding(
        coordination_root,
        archive.locator,
        archive.manifest,
        matches[0].content.encode("utf-8"),
    )


def verify_archived_leaf_identity(
    ctx: LeafWalkContext,
    archive: TerminalEnclosureArchive,
    archived_contract: WorktreeContract,
) -> None:
    """Assert every archived hop preserves leaf kind, canonical path, leaf_id, parent, and task."""

    _require_archived_contract_identity(archive, archived_contract)
    series_contract = ctx.series.contract_path.resolve(strict=False)
    archived_path = archived_contract.contract_path.resolve(strict=False)
    archived_parent = (
        archived_contract.parent_contract_path.resolve(strict=False)
        if archived_contract.parent_contract_path is not None
        else None
    )
    expected = {
        "kind": "leaf",
        "contractPath": ctx.confined_contract.as_posix(),
        "notSeriesContract": True,
        "leafId": ctx.leaf.leaf_id,
        "taskId": ctx.leaf.task_id,
        "parentContractPath": series_contract.as_posix(),
    }
    observed = {
        "kind": archived_contract.kind,
        "contractPath": archived_path.as_posix(),
        "notSeriesContract": archived_path != series_contract,
        "leafId": archived_contract.leaf_id,
        "taskId": archived_contract.task_id,
        "parentContractPath": archived_parent.as_posix() if archived_parent is not None else "",
    }
    if expected != observed:
        raise LifecycleOperationLocationError(
            "terminal-archive-contract-identity-mismatch",
            "the archived generation contradicts the master leaf identity boundary",
            expected=expected,
            observed=observed,
        )


def _verify_predecessor_paths(
    ctx: LeafWalkContext,
    link: TerminalEnclosurePredecessor,
) -> tuple[Path, Path]:
    expected_archive, expected_receipt = terminal_enclosure_archive_paths(
        ctx.coordination_root,
        link.publicationRequestId,
    )
    archive_path = Path(link.terminalArchivePath).resolve(strict=False)
    receipt_path = Path(link.terminalReceiptPath).resolve(strict=False)
    old_root = Path(link.worktreeGroup).resolve(strict=False)
    require_confined_worktree_group(ctx.coordination_root, ctx.leaf.repo_name, old_root)
    expected = {
        "terminalArchivePath": expected_archive.as_posix(),
        "terminalReceiptPath": expected_receipt.as_posix(),
        "rawArchivePath": expected_archive.as_posix(),
        "rawReceiptPath": expected_receipt.as_posix(),
        "archiveOutsideWorktreeGroup": True,
    }
    observed = {
        "terminalArchivePath": archive_path.as_posix(),
        "terminalReceiptPath": receipt_path.as_posix(),
        "rawArchivePath": link.terminalArchivePath,
        "rawReceiptPath": link.terminalReceiptPath,
        "archiveOutsideWorktreeGroup": (
            not archive_path.is_relative_to(old_root) and not receipt_path.is_relative_to(old_root)
        ),
    }
    if expected != observed:
        raise LifecycleOperationLocationError(
            "operation-location-terminal-proof-mismatch",
            "predecessor terminal archive or receipt path escapes its canonical external address",
            expected=expected,
            observed=observed,
        )
    return expected_archive, expected_receipt


def _read_required_terminal_bytes(path: Path, *, owner: str, confined_contract: Path) -> bytes:
    if location_path_presence(path, confined_contract, owner) == "missing":
        raise LifecycleOperationLocationError(
            "operation-location-terminal-proof-missing",
            f"the predecessor {owner} is missing",
            expected={"path": path.as_posix()},
            observed={"state": "missing"},
        )
    return read_location_bytes(path, owner, confined_contract)


def _verify_receipt_and_source_locator(
    ctx: LeafWalkContext,
    link: TerminalEnclosurePredecessor,
    archive: TerminalEnclosureArchive,
    receipt: TerminalEnclosureReceipt,
) -> None:
    expected_receipt = TerminalEnclosureReceipt(
        locatorId=ctx.expected_locator_id,
        publicationRequestId=link.publicationRequestId,
        bindingFingerprint=link.bindingFingerprint,
        repository=ctx.leaf.repo_name,
        contractPath=ctx.confined_contract.as_posix(),
        worktreeGroup=link.worktreeGroup,
        manifestPath=link.manifestPath,
        expectedManifestSha256=link.expectedManifestSha256,
        expectedInitialContractSha256=link.expectedInitialContractSha256,
        terminalArchivePath=link.terminalArchivePath,
        terminalArchiveSha256=link.terminalArchiveSha256,
        terminalReceiptPath=link.terminalReceiptPath,
    )
    if receipt != expected_receipt:
        raise LifecycleOperationLocationError(
            "operation-location-terminal-proof-mismatch",
            "the predecessor terminal receipt disagrees with its link and leaf identity",
            expected=expected_receipt.model_dump(mode="json"),
            observed=receipt.model_dump(mode="json"),
        )
    expected_lifecycle_dir = (
        Path(receipt.worktreeGroup).resolve(strict=False) / LIFECYCLE_DIRECTORY_NAME
    ).as_posix()
    expected_source_locator = LifecycleEnclosureLocator(
        locatorId=receipt.locatorId,
        publicationRequestId=receipt.publicationRequestId,
        publicationKind=archive.manifest.publicationKind,
        stableAddress=receipt.contractPath,
        repository=receipt.repository,
        worktreeGroup=receipt.worktreeGroup,
        manifestPath=receipt.manifestPath,
        lifecycleDirectory=expected_lifecycle_dir,
        bindingFingerprint=receipt.bindingFingerprint,
        expectedManifestSha256=receipt.expectedManifestSha256,
        expectedInitialContractSha256=receipt.expectedInitialContractSha256,
        provenManifestSha256=receipt.expectedManifestSha256,
        provenInitialContractSha256=receipt.expectedInitialContractSha256,
        state="addressable",
        predecessorTerminal=archive.manifest.predecessorTerminal,
    )
    if archive.locator != expected_source_locator:
        raise LifecycleOperationLocationError(
            "operation-location-terminal-proof-mismatch",
            "the predecessor archive locator disagrees with its receipt or manifest link",
            expected=expected_source_locator.model_dump(mode="json"),
            observed=archive.locator.model_dump(mode="json"),
        )


def load_and_verify_predecessor_hop(
    ctx: LeafWalkContext,
    link: TerminalEnclosurePredecessor,
) -> tuple[TerminalEnclosureArchive, WorktreeContract]:
    """Verify full cryptographic, receipt, manifest, and leaf identity binding on one hop."""

    archive_path, receipt_path = _verify_predecessor_paths(ctx, link)
    archive_bytes = _read_required_terminal_bytes(
        archive_path, owner="terminal archive", confined_contract=ctx.confined_contract
    )
    observed_sha = sha256_bytes(archive_bytes)
    if observed_sha != link.terminalArchiveSha256:
        raise LifecycleOperationLocationError(
            "operation-location-terminal-proof-mismatch",
            "the predecessor terminal archive bytes do not match its SHA-256 digest",
            expected={"terminalArchiveSha256": link.terminalArchiveSha256},
            observed={"terminalArchiveSha256": observed_sha},
        )
    archive = TerminalEnclosureArchive.model_validate_json(archive_bytes)
    receipt_bytes = _read_required_terminal_bytes(
        receipt_path, owner="terminal receipt", confined_contract=ctx.confined_contract
    )
    receipt = TerminalEnclosureReceipt.model_validate_json(receipt_bytes)
    _verify_receipt_and_source_locator(ctx, link, archive, receipt)
    verify_archive_manifest_entry(ctx.coordination_root, archive)
    archived_contract = parse_contract_text(archive.contractText, path=Path(archive.contractPath))
    verify_archived_leaf_identity(ctx, archive, archived_contract)
    return archive, archived_contract


def load_verified_terminal_authority(
    ctx: LeafWalkContext,
    locator: LifecycleEnclosureLocator,
    *,
    reopened: bool,
) -> TerminalCleanupContractAuthority:
    """Bind live terminal locator to its verified archive and check State A / State C transition."""

    try:
        authority = terminal_cleanup_contract_authority(ctx.coordination_root, ctx.leaf, locator)
        verify_archive_manifest_entry(ctx.coordination_root, authority.archive)
        verify_archived_leaf_identity(ctx, authority.archive, authority.archived_contract)
    except (LifecycleOperationLocationError, ValidationError, ContractError, ValueError) as error:
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"master {ctx.series.task_id!r}: leaf {ctx.leaf.leaf_id!r} terminal archive "
            f"authority failed verification ({type(error).__name__}: {error})",
        ) from error
    state_valid = (
        authority.state == "reopen-reset"
        if reopened
        else (
            authority.state in {"archive-ready", "cleanup-completed"}
            and locator.predecessorTerminal == authority.archive.manifest.predecessorTerminal
        )
    )
    if not state_valid:
        raise CloseoutQueueError(
            "atomic-series-leaf-chain-invalid",
            f"master {ctx.series.task_id!r}: leaf {ctx.leaf.leaf_id!r} terminal archive state "
            f"{authority.state!r} or predecessor link disagrees with live contract cleanup "
            f"{ctx.leaf.cleanup!r}",
        )
    return authority


def has_missing_locator_successor_markers(leaf: WorktreeContract) -> bool:
    """Detect successor markers left on disk when a canonical locator is missing."""

    manifest_path = (
        leaf.worktree_group.resolve(strict=False)
        / LIFECYCLE_DIRECTORY_NAME
        / ENCLOSURE_MANIFEST_NAME
    )
    try:
        presence = location_path_presence(
            manifest_path,
            leaf.contract_path.resolve(strict=False),
            "enclosure manifest",
        )
    except LifecycleOperationLocationError:
        return True
    if presence == "missing":
        return False
    try:
        raw = read_location_bytes(
            manifest_path,
            "enclosure manifest",
            leaf.contract_path.resolve(strict=False),
        )
        manifest = LifecycleEnclosureManifest.model_validate_json(raw)
    except (LifecycleOperationLocationError, ValidationError, UnicodeError, ValueError):
        return True
    return (
        manifest.publicationKind == "successor-enclosure"
        or manifest.predecessorTerminal is not None
    )
