"""Pure identity, serialization, and conflict helpers for enclosure publication."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ValidationError

from agents_remember.models.lifecycles.enclosure import (
    LifecycleEnclosureLocator,
    LifecycleEnclosureManifest,
    TerminalEnclosurePredecessor,
)
from agents_remember.worktrees.integration.lifecycle.lifecycle_operation_location_errors import (
    LifecycleOperationLocationError,
)
from agents_remember.worktrees.worktree_contract import WorktreeContract

LIFECYCLE_DIRECTORY_NAME = ".lifecycle"
ENCLOSURE_MANIFEST_NAME = "enclosure-manifest.json"


@dataclass(frozen=True)
class EnclosureBindingIdentity:
    locator_id: str
    repository: str
    contract_path: str
    worktree_group: str
    lifecycle_directory: str
    task_id: str
    task_name: str
    leaf_id: str
    lifecycle_id: str

    @classmethod
    def from_manifest(cls, manifest: LifecycleEnclosureManifest) -> EnclosureBindingIdentity:
        return cls(
            locator_id=manifest.locatorId,
            repository=manifest.repository,
            contract_path=manifest.contractPath,
            worktree_group=manifest.worktreeGroup,
            lifecycle_directory=manifest.lifecycleDirectory,
            task_id=manifest.taskId,
            task_name=manifest.taskName,
            leaf_id=manifest.leafId,
            lifecycle_id=manifest.lifecycleId,
        )


def manifest_identity(
    contract: WorktreeContract,
    *,
    lifecycle_directory: Path,
) -> dict[str, str]:
    return {
        "repository": contract.repo_name,
        "contractPath": contract.contract_path.resolve(strict=False).as_posix(),
        "worktreeGroup": contract.worktree_group.resolve(strict=False).as_posix(),
        "lifecycleDirectory": lifecycle_directory.resolve(strict=False).as_posix(),
        "taskId": contract.task_id,
        "taskName": contract.task_name,
        "leafId": contract.leaf_id,
        "lifecycleId": contract.lifecycle_id,
    }


def manifest_identity_payload(manifest: LifecycleEnclosureManifest) -> dict[str, str]:
    return {
        "repository": manifest.repository,
        "contractPath": manifest.contractPath,
        "worktreeGroup": manifest.worktreeGroup,
        "lifecycleDirectory": manifest.lifecycleDirectory,
        "taskId": manifest.taskId,
        "taskName": manifest.taskName,
        "leafId": manifest.leafId,
        "lifecycleId": manifest.lifecycleId,
    }


def locator_binding(locator: LifecycleEnclosureLocator) -> dict[str, object]:
    excluded = {
        "state",
        "provenManifestSha256",
        "provenInitialContractSha256",
        "terminalArchivePath",
        "terminalArchiveSha256",
        "terminalReceiptPath",
    }
    if locator.predecessorTerminal is None:
        excluded.add("predecessorTerminal")
    return locator.model_dump(mode="json", exclude=excluded)


def enclosure_binding_payload(
    identity: EnclosureBindingIdentity,
    *,
    predecessor_terminal: TerminalEnclosurePredecessor | None,
) -> dict[str, object]:
    """Build the sole canonical payload protected by the enclosure binding digest."""

    binding: dict[str, object] = {
        "locatorId": identity.locator_id,
        "repository": identity.repository,
        "contractPath": identity.contract_path,
        "worktreeGroup": identity.worktree_group,
        "lifecycleDirectory": identity.lifecycle_directory,
        "taskId": identity.task_id,
        "taskName": identity.task_name,
        "leafId": identity.leaf_id,
        "lifecycleId": identity.lifecycle_id,
    }
    if predecessor_terminal is not None:
        binding["predecessorTerminal"] = predecessor_terminal.model_dump(mode="json")
    return binding


def locator_id(contract_path: Path) -> str:
    return hashlib.sha256(contract_path.as_posix().encode("utf-8")).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def sha256_payload(payload: Mapping[str, object]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def model_text(model: BaseModel) -> str:
    # A field that is null is left out of the exact bytes, exactly as it was before it
    # existed: an enclosure manifest published before the field is re-serialized to the same
    # text, so its terminal archive still proves itself after the field is added.
    absent = tuple(
        name
        for name in ("predecessorTerminal", "outsideScratch")
        if getattr(model, name, None) is None
    )
    exclude = set(absent) if absent else None
    return model.model_dump_json(indent=2, exclude=exclude) + "\n"


def location_conflict(
    owner: str,
    expected: BaseModel,
    observed: BaseModel,
) -> LifecycleOperationLocationError:
    return LifecycleOperationLocationError(
        "operation-location-conflict",
        f"the immutable enclosure {owner} already contains different binding facts",
        expected=expected.model_dump(mode="json"),
        observed=observed.model_dump(mode="json"),
    )


def byte_conflict(
    owner: str,
    expected: bytes,
    observed: bytes,
) -> LifecycleOperationLocationError:
    return LifecycleOperationLocationError(
        "operation-location-conflict",
        f"the canonical {owner} bytes differ from the accepted publication",
        expected={"sha256": sha256_bytes(expected), "size": len(expected)},
        observed={"sha256": sha256_bytes(observed), "size": len(observed)},
    )


def confined_contract_path(coordination_root: Path, contract_path: Path) -> Path:
    """Resolve and confine a contract path inside ``<coordination_root>/tasks``."""

    root = coordination_root.resolve(strict=False)
    confined = contract_path.resolve(strict=False)
    tasks_root = (root / "tasks").resolve(strict=False)
    if not confined.is_relative_to(tasks_root):
        raise LifecycleOperationLocationError(
            "operation-location-invalid",
            "operation location requires an exact contract path inside coordination tasks",
            expected={"tasksRoot": tasks_root.as_posix()},
            observed={"contractPath": confined.as_posix()},
        )
    return confined


def require_confined_worktree_group(
    coordination_root: Path,
    repository: str,
    worktree_group: Path,
) -> None:
    """Refuse a worktree group outside ``<coordination_root>/worktrees/<repository>``."""

    expected_root = (coordination_root / "worktrees" / repository).resolve(strict=False)
    resolved_group = worktree_group.resolve(strict=False)
    if not resolved_group.is_relative_to(expected_root):
        raise LifecycleOperationLocationError(
            "operation-location-invalid",
            "enclosure root is outside the configured repository worktree boundary",
            expected={"worktreesRoot": expected_root.as_posix()},
            observed={"worktreeGroup": resolved_group.as_posix()},
        )


def derived_manifest_digests(manifest: LifecycleEnclosureManifest) -> tuple[str, str]:
    """Recompute ``(bindingFingerprint, publicationRequestId)`` from canonical manifest fields."""

    binding_fingerprint = sha256_payload(
        enclosure_binding_payload(
            EnclosureBindingIdentity.from_manifest(manifest),
            predecessor_terminal=manifest.predecessorTerminal,
        )
    )
    publication_request_id = sha256_payload(
        {
            "publicationKind": manifest.publicationKind,
            "auditIntent": manifest.auditIntent,
            "initialContractSha256": manifest.initialContractSha256,
            "bindingFingerprint": binding_fingerprint,
        }
    )
    return binding_fingerprint, publication_request_id


def verify_live_locator_binding(
    coordination_root: Path,
    contract: WorktreeContract,
    locator: LifecycleEnclosureLocator,
) -> None:
    """Verify full addressable live-locator identity and recomputed binding digest against leaf."""

    confined = confined_contract_path(coordination_root, contract.contract_path)
    worktree_group = contract.worktree_group.resolve(strict=False)
    require_confined_worktree_group(coordination_root, contract.repo_name, worktree_group)
    lifecycle_dir = worktree_group / LIFECYCLE_DIRECTORY_NAME
    manifest_path = lifecycle_dir / ENCLOSURE_MANIFEST_NAME
    expected_locator_id = locator_id(confined)
    expected_binding_fingerprint = sha256_payload(
        enclosure_binding_payload(
            EnclosureBindingIdentity(
                locator_id=expected_locator_id,
                repository=contract.repo_name,
                contract_path=confined.as_posix(),
                worktree_group=worktree_group.as_posix(),
                lifecycle_directory=lifecycle_dir.as_posix(),
                task_id=contract.task_id,
                task_name=contract.task_name,
                leaf_id=contract.leaf_id,
                lifecycle_id=contract.lifecycle_id,
            ),
            predecessor_terminal=locator.predecessorTerminal,
        )
    )
    valid_kind = (
        locator.publicationKind == "successor-enclosure"
        if locator.predecessorTerminal is not None
        else locator.publicationKind in {"new-enclosure", "legacy-adoption"}
    )
    expected = {
        "locatorId": expected_locator_id,
        "stableAddress": confined.as_posix(),
        "repository": contract.repo_name,
        "worktreeGroup": worktree_group.as_posix(),
        "manifestPath": manifest_path.as_posix(),
        "lifecycleDirectory": lifecycle_dir.as_posix(),
        "publicationKindValid": True,
        "bindingFingerprint": expected_binding_fingerprint,
    }
    observed = {
        "locatorId": locator.locatorId,
        "stableAddress": locator.stableAddress,
        "repository": locator.repository,
        "worktreeGroup": locator.worktreeGroup,
        "manifestPath": locator.manifestPath,
        "lifecycleDirectory": locator.lifecycleDirectory,
        "publicationKindValid": valid_kind,
        "bindingFingerprint": locator.bindingFingerprint,
    }
    if expected != observed:
        raise LifecycleOperationLocationError(
            "operation-location-mismatch",
            "the live enclosure locator identity contradicts the leaf contract",
            expected=expected,
            observed=observed,
        )


def verify_manifest_locator_binding(
    coordination_root: Path,
    locator: LifecycleEnclosureLocator,
    manifest: LifecycleEnclosureManifest,
    manifest_raw: bytes,
) -> None:
    """Verify canonical locator-to-manifest binding and recomputed digests from raw bytes."""

    try:
        parsed = LifecycleEnclosureManifest.model_validate_json(manifest_raw)
    except (ValidationError, UnicodeError, ValueError) as exc:
        raise LifecycleOperationLocationError(
            "operation-location-invalid",
            "the embedded enclosure manifest bytes are invalid",
            expected={"manifestSha256": locator.expectedManifestSha256},
            observed={"errorType": type(exc).__name__},
        ) from exc
    worktree_group = Path(parsed.worktreeGroup).resolve(strict=False)
    require_confined_worktree_group(coordination_root, parsed.repository, worktree_group)
    expected_manifest_path = worktree_group / LIFECYCLE_DIRECTORY_NAME / ENCLOSURE_MANIFEST_NAME
    observed_manifest_sha = sha256_bytes(manifest_raw)
    derived_binding, derived_request_id = derived_manifest_digests(parsed)
    expected = {
        "manifestMatches": True,
        "locatorId": locator.locatorId,
        "publicationRequestId": locator.publicationRequestId,
        "publicationKind": locator.publicationKind,
        "repository": locator.repository,
        "contractPath": locator.stableAddress,
        "worktreeGroup": locator.worktreeGroup,
        "manifestPath": expected_manifest_path.as_posix(),
        "locatorManifestPath": expected_manifest_path.as_posix(),
        "lifecycleDirectory": expected_manifest_path.parent.as_posix(),
        "locatorLifecycleDirectory": expected_manifest_path.parent.as_posix(),
        "bindingFingerprint": locator.bindingFingerprint,
        "derivedBindingFingerprint": locator.bindingFingerprint,
        "derivedPublicationRequestId": locator.publicationRequestId,
        "manifestSha256": locator.expectedManifestSha256,
        "provenManifestSha256": locator.expectedManifestSha256,
        "initialContractSha256": locator.expectedInitialContractSha256,
        "provenInitialContractSha256": locator.expectedInitialContractSha256,
        "predecessorTerminal": (
            locator.predecessorTerminal.model_dump(mode="json")
            if locator.predecessorTerminal is not None
            else None
        ),
    }
    observed = {
        "manifestMatches": parsed == manifest,
        "locatorId": parsed.locatorId,
        "publicationRequestId": parsed.publicationRequestId,
        "publicationKind": parsed.publicationKind,
        "repository": parsed.repository,
        "contractPath": parsed.contractPath,
        "worktreeGroup": parsed.worktreeGroup,
        "manifestPath": (Path(parsed.lifecycleDirectory) / ENCLOSURE_MANIFEST_NAME).as_posix(),
        "locatorManifestPath": locator.manifestPath,
        "lifecycleDirectory": parsed.lifecycleDirectory,
        "locatorLifecycleDirectory": locator.lifecycleDirectory,
        "bindingFingerprint": parsed.bindingFingerprint,
        "derivedBindingFingerprint": derived_binding,
        "derivedPublicationRequestId": derived_request_id,
        "manifestSha256": observed_manifest_sha,
        "provenManifestSha256": locator.provenManifestSha256,
        "initialContractSha256": parsed.initialContractSha256,
        "provenInitialContractSha256": locator.provenInitialContractSha256,
        "predecessorTerminal": (
            parsed.predecessorTerminal.model_dump(mode="json")
            if parsed.predecessorTerminal is not None
            else None
        ),
    }
    if expected != observed:
        raise LifecycleOperationLocationError(
            "operation-location-mismatch",
            "the enclosure locator and immutable root manifest disagree",
            expected=expected,
            observed=observed,
        )
