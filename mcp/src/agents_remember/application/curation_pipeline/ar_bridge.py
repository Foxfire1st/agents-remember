"""The pipeline's in-process facade over the canonical Agents Remember application routes.

Every read, repair, write, quality run and coherence request goes through the same
application function the mounted tools call, so no parser or validator is duplicated and no
subprocess, transport, or second authority is introduced. The facade answers the shape the
phase bodies already speak, and writes only beneath the caller-supplied output directory.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agents_remember.application.curator_coherence import curator_coherence_tool
from agents_remember.application.knowledge_curation_bundle.view import (
    BUNDLE_VIEW,
    BundleIncomplete,
    BundleRefusal,
    BundleRequest,
    build_for_request,
)
from agents_remember.application.knowledge_worklist.registry import ITEM_KINDS
from agents_remember.application.knowledge_write_route import (
    WriteSubmission,
    is_converted,
    leaf_write_report,
)
from agents_remember.application.memory_quality.controller import run_memory_quality_request
from agents_remember.application.memory_tools import (
    CitationOperationScope,
    citation_fix_tool,
    route_index_refresh_tool,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, load_config
from agents_remember.models.lifecycles.curator_coherence import CuratorCoherenceRequest
from agents_remember.models.memory import MemoryQualitySyncRequest
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract

from .config import HarnessAbort, PipelineConfig, StopReason


@dataclass(frozen=True, slots=True)
class BridgeToolSpec:
    """One in-process capability the phase bodies may call, with the names it accepts."""

    properties: frozenset[str]


#: The five curation routes and the properties each in-process facade accepts.
REQUIRED_TOOL_PROPERTIES: dict[str, frozenset[str]] = {
    "server_info": frozenset(),
    "knowledge_read": frozenset({"view", "contractPath"}),
    "knowledge_write": frozenset({"contract_path", "handoff_path", "authorization_ref", "commit"}),
    "citation_fix": frozenset({"repo_id", "contract_path", "documents", "dry_run"}),
    "route_index_refresh": frozenset({"repo_id", "contract_path", "dry_run"}),
    "memory_quality_check": frozenset({"repo_id", "contract_path"}),
    "curator_coherence": frozenset({"request"}),
}

_ITEM_KIND_TOTAL = 15


@dataclass
class _BridgeStats:
    """Call counts and elapsed seconds of the in-process routes this run used."""

    call_counts: dict[str, int] = field(default_factory=dict)
    tool_seconds: dict[str, float] = field(default_factory=dict)
    total_seconds: float = 0.0
    per_call_seconds: list[dict[str, Any]] = field(default_factory=list)

    def record(self, name: str, elapsed: float) -> None:
        self.call_counts[name] = self.call_counts.get(name, 0) + 1
        self.tool_seconds[name] = self.tool_seconds.get(name, 0.0) + elapsed
        self.total_seconds += elapsed
        self.per_call_seconds.append(
            {"seq": len(self.per_call_seconds) + 1, "tool": name, "elapsed_s": round(elapsed, 3)}
        )

    def summary(self) -> dict[str, Any]:
        return {
            "total_calls": sum(self.call_counts.values()),
            "total_seconds": round(self.total_seconds, 3),
            "call_counts": dict(sorted(self.call_counts.items())),
            "tool_seconds": {
                key: round(value, 3) for key, value in sorted(self.tool_seconds.items())
            },
            "per_call_seconds": list(self.per_call_seconds),
        }


def registered_item_kinds() -> set[str]:
    """The worklist item kinds the in-process registry actually knows."""

    return set(ITEM_KINDS)


class InProcessARBridge:
    """One leaf's AR routes, called as functions instead of through a transport."""

    def __init__(self, cfg: PipelineConfig) -> None:
        self.cfg = cfg
        self.runtime: McpRuntimeConfig = load_config(cfg.config_path)
        self.stats = _BridgeStats()
        self._contract: WorktreeContract | None = None
        self._bundle_path = cfg.out_dir / "knowledge-curation-bundle.json"

    @property
    def contract(self) -> WorktreeContract:
        if self._contract is None:
            try:
                loaded = load_contract(self.cfg.contract_path)
            except Exception as error:  # AR raises ContractError for an unreadable contract
                raise HarnessAbort(
                    StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                    f"the leaf contract {self.cfg.contract_path} could not be loaded: {error}",
                ) from error
            if loaded is None:
                raise HarnessAbort(
                    StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                    f"the leaf contract {self.cfg.contract_path} could not be loaded",
                )
            self._contract = loaded
        return self._contract

    def list_tool_schemas(self) -> dict[str, set[str]]:
        """The properties each in-process route accepts, for the startup shape check."""

        return {name: set(spec.properties) for name, spec in _specs().items()}

    def server_info(self) -> dict[str, Any]:
        """Name the in-process build that answers this run."""

        return {
            "ok": True,
            "server": "agents-remember",
            "toolServer": "agents-remember-task",
            "transport": "in-process",
            "build": {
                "kind": "worktree",
                "sourceRoot": self.cfg.code_root.as_posix(),
            },
        }

    def citation_fix(
        self,
        *,
        repo_id: str,
        contract_path: str,
        documents: list[str] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Author the named cards' references through the canonical converted route."""

        started = time.monotonic()
        scope = (
            CitationOperationScope()
            if documents is None
            else CitationOperationScope(documents=tuple(documents))
        )
        try:
            result = citation_fix_tool(
                self.runtime,
                repo_id=repo_id,
                contract_path=contract_path,
                dry_run=dry_run,
                operation_scope=scope,
            )
        finally:
            self.stats.record("citation_fix", time.monotonic() - started)
        return _normalize_citation_fix(result, dry_run=dry_run)

    def route_index_refresh(
        self, *, repo_id: str, contract_path: str, dry_run: bool = False
    ) -> dict[str, Any]:
        """Refresh the route indexes through the canonical in-process builder."""

        started = time.monotonic()
        try:
            return route_index_refresh_tool(
                self.runtime,
                repo_id=repo_id,
                contract_path=contract_path,
                dry_run=dry_run,
            )
        finally:
            self.stats.record("route_index_refresh", time.monotonic() - started)

    def knowledge_read(
        self,
        *,
        view: str,
        contractPath: str,
        memoryRoot: str | None = None,
        **_ignored: Any,
    ) -> dict[str, Any]:
        """Build the curation bundle in-process and write its JSON to the output directory."""

        del memoryRoot
        started = time.monotonic()
        try:
            if view != BUNDLE_VIEW:
                raise HarnessAbort(
                    StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                    f"the in-process bridge serves only the {BUNDLE_VIEW!r} view, not {view!r}",
                )
            try:
                built, _meta = build_for_request(BundleRequest(contract_path=Path(contractPath)))
            except (BundleRefusal, BundleIncomplete) as error:
                raise HarnessAbort(
                    StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                    f"the curation bundle refused: {error}",
                ) from error
            self._bundle_path.parent.mkdir(parents=True, exist_ok=True)
            self._bundle_path.write_bytes(built.json_bytes)
        finally:
            self.stats.record("knowledge_read", time.monotonic() - started)
        return {
            "ok": True,
            "operation": "knowledge_read",
            "view": BUNDLE_VIEW,
            "state": "view",
            "report": self._bundle_path.as_posix(),
            "payload": {
                "state": built.document.get("state"),
                "bundleDigest": built.document.get("bundleDigest"),
                "report": self._bundle_path.as_posix(),
            },
        }

    def knowledge_write(
        self,
        *,
        contract_path: str,
        handoff_path: str,
        authorization_ref: str,
        commit: bool = True,
    ) -> dict[str, Any]:
        """Submit one handoff to the canonical leaf writer and answer its report document."""

        if Path(contract_path).resolve() != self.cfg.contract_path.resolve():
            return {
                "ok": False,
                "state": "refused",
                "problems": [
                    {
                        "where": "contract",
                        "message": "the write must name this leaf's own contract",
                    }
                ],
            }
        if not is_converted(self.cfg.memory_root):
            return {
                "ok": False,
                "state": "refused",
                "problems": [
                    {
                        "where": "memory",
                        "message": "the memory repository is not converted to the record format",
                    }
                ],
            }
        started = time.monotonic()
        try:
            try:
                document = json.loads(Path(handoff_path).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as error:
                return {
                    "ok": False,
                    "state": "refused",
                    "problems": [{"where": "handoff", "message": f"unreadable handoff: {error}"}],
                }
            try:
                report = leaf_write_report(
                    self.contract,
                    WriteSubmission(
                        document=document,
                        handoff_path=Path(handoff_path).name,
                        authorization_ref=authorization_ref,
                        commit=commit,
                    ),
                    self.runtime,
                )
            except Exception as error:  # a schema refusal must reach the repair loop, not abort it
                return {
                    "ok": False,
                    "state": "refused",
                    "problems": [
                        {"where": "writer", "message": f"{type(error).__name__}: {error}"}
                    ],
                }
        finally:
            self.stats.record("knowledge_write", time.monotonic() - started)
        if isinstance(report, str):
            return {
                "ok": False,
                "state": "refused",
                "problems": [{"where": "invocation", "message": report}],
            }
        document = report.to_document()
        document["ok"] = report.state in {"written", "planned"}
        return document

    def memory_quality_check(self, *, repo_id: str, contract_path: str) -> dict[str, Any]:
        """Run the canonical synchronous memory-quality check for this leaf pair."""

        started = time.monotonic()
        try:
            try:
                return run_memory_quality_request(
                    self.runtime,
                    MemoryQualitySyncRequest(
                        mode="sync", repo_id=repo_id, contract_path=contract_path
                    ),
                )
            except Exception as error:
                raise HarnessAbort(
                    StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                    f"the memory-quality request was refused: {error}",
                ) from error
        finally:
            self.stats.record("memory_quality_check", time.monotonic() - started)

    def curator_coherence(self, request: dict[str, Any]) -> dict[str, Any]:
        """Execute one coherence action through the configured leaf contract boundary."""

        started = time.monotonic()
        try:
            payload = dict(request)
            if str(payload.get("action") or "") == "publish":
                payload.setdefault("caller", self._declared_caller())
            try:
                validated = CuratorCoherenceRequest.model_validate(payload)
            except ValidationError as error:
                if str(payload.get("action") or "") == "publish":
                    return {
                        "ok": False,
                        "state": "refused",
                        "problems": [
                            {"where": "coherence", "message": f"invalid publish request: {error}"}
                        ],
                    }
                raise HarnessAbort(
                    StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                    f"the coherence request could not be validated: {error}",
                ) from error
            return curator_coherence_tool(self.runtime, validated)
        finally:
            self.stats.record("curator_coherence", time.monotonic() - started)

    def _declared_caller(self) -> dict[str, Any]:
        contract = self.contract
        leaf_ref = leaf_document_ref(contract)
        if leaf_ref is None:
            raise HarnessAbort(
                StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"the leaf document for {contract.leaf_id!r} is not under {contract.task_root}",
            )
        return {
            "role": "curator",
            "task_document_ref": {
                "repository": contract.repo_name,
                "path": leaf_ref,
            },
        }


def leaf_document_ref(contract: WorktreeContract) -> str | None:
    """The coordination-relative task document path whose id is this leaf's id."""

    root = contract.task_root
    leaf_id = contract.leaf_id
    if not leaf_id or not root.is_dir():
        return None
    for candidate in sorted(root.glob("*.json")):
        try:
            document = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(document, dict) and str(document.get("id") or "") == leaf_id:
            return _task_relative(contract, candidate)
    fallback = root / f"{leaf_id}.json"
    if fallback.is_file():
        return _task_relative(contract, fallback)
    return None


def _task_relative(contract: WorktreeContract, path: Path) -> str:
    tasks_root = (contract.coordination_root / "tasks" / contract.repo_name).resolve()
    return path.resolve().relative_to(tasks_root).as_posix()


def _specs() -> dict[str, BridgeToolSpec]:
    return {
        name: BridgeToolSpec(properties=properties)
        for name, properties in REQUIRED_TOOL_PROPERTIES.items()
    }


def _normalize_citation_fix(result: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    """Give the converted route's answer the fields the phase bodies read."""

    authoring = result.get("authoring") if isinstance(result.get("authoring"), dict) else {}
    refused = authoring.get("refused") if isinstance(authoring, dict) else None
    normalized = dict(result)
    normalized.setdefault("ok", bool(result.get("ok", False)))
    normalized.setdefault("dryRun", dry_run)
    normalized["rewrittenCount"] = len(result.get("rewrittenSidecars") or [])
    normalized["refused"] = list(refused or [])
    normalized["stale"] = list(result.get("stale") or [])
    normalized["unreadableSidecars"] = list(result.get("unreadableSidecars") or [])
    return normalized


__all__ = [
    "REQUIRED_TOOL_PROPERTIES",
    "InProcessARBridge",
    "leaf_document_ref",
    "registered_item_kinds",
]
