"""In-process facade over Agents Remember's canonical application routes.

Every read, repair, write, quality run, and coherence action calls the canonical in-process
Python application function directly. There are no fake MCP tool shims and no Markdown table
scraping: structured findings are read straight from ``run_memory_quality_request()``'s returned
Python dict and its referenced ``knowledgeWorklist`` JSON artifact.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agents_remember.application.curator_coherence import curator_coherence_tool
from agents_remember.application.knowledge_curation_bundle.view import (
    BundleIncomplete,
    BundleRefusal,
    BundleRequest,
    build_for_request,
)
from agents_remember.application.knowledge_gate.gate import ITEM_OPEN
from agents_remember.application.knowledge_worklist.registry import ITEM_KINDS
from agents_remember.application.knowledge_write_route import (
    WriteSubmission,
    is_converted,
    leaf_write_report,
)
from agents_remember.application.memory_quality.answer import (
    project_missing_onboarding,
    project_quality_finding,
    project_stale_route_index,
)
from agents_remember.application.memory_quality.controller import run_memory_quality_request
from agents_remember.application.memory_tools import (
    CitationOperationScope,
    citation_fix_tool,
    route_index_refresh_tool,
)
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, load_config
from agents_remember.memory_quality.knowledge_validator.shared_parses import CallParsePool
from agents_remember.memory_quality.knowledge_validator.trees import (
    CodeDirectory,
    KnowledgeTreeReadError,
    knowledge_tree_from_directory,
    knowledge_tree_from_git,
)
from agents_remember.memory_quality.knowledge_validator.validator import validate_tree
from agents_remember.memory_quality.reference_anchors import REPAIR_JUDGMENT, census_for_memory
from agents_remember.models.lifecycles.curator_coherence import CuratorCoherenceRequest
from agents_remember.models.memory import MemoryQualitySyncRequest
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract

from .config import HarnessAbort, PipelineConfig, StopReason
from .lease import defer_sigterm_during_commit


@dataclass
class BridgeStats:
    """Call counts and elapsed seconds of the in-process AR routes this run used."""

    call_counts: dict[str, int] = field(default_factory=dict)
    tool_seconds: dict[str, float] = field(default_factory=dict)
    total_seconds: float = 0.0
    per_call_seconds: list[dict[str, Any]] = field(default_factory=list)

    def record(self, name: str, elapsed: float) -> None:
        self.call_counts[name] = self.call_counts.get(name, 0) + 1
        self.tool_seconds[name] = self.tool_seconds.get(name, 0.0) + elapsed
        self.total_seconds += elapsed
        self.per_call_seconds.append(
            {"seq": len(self.per_call_seconds) + 1, "route": name, "elapsed_s": round(elapsed, 3)}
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
    """The worklist item kinds the in-process AR registry declares."""
    return set(ITEM_KINDS)


class InProcessARBridge:
    """One leaf's canonical AR routes, called directly in-process."""

    def __init__(self, cfg: PipelineConfig) -> None:
        self.cfg = cfg
        self.runtime: McpRuntimeConfig = load_config(cfg.config_path)
        self.stats = BridgeStats()
        self._contract: WorktreeContract | None = None
        self._reference_census: dict[str, Any] | None = None
        self._bundle_path = cfg.out_dir / "knowledge-curation-bundle.json"

    @property
    def contract(self) -> WorktreeContract:
        if self._contract is None:
            try:
                loaded = load_contract(self.cfg.contract_path)
            except Exception as error:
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

    def citation_fix(
        self,
        *,
        documents: list[str] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Run canonical citation authoring for the leaf or onboarding-relative cards."""
        started = time.monotonic()
        rel_docs = (
            None
            if documents is None
            else tuple(
                doc.strip().lstrip("/").removeprefix("onboarding/")
                for doc in documents
                if doc.strip()
            )
        )
        scope = (
            CitationOperationScope()
            if rel_docs is None
            else CitationOperationScope(documents=rel_docs)
        )
        try:
            result = citation_fix_tool(
                self.runtime,
                repo_id=self.cfg.ar.repo_id,
                contract_path=str(self.cfg.contract_path),
                dry_run=dry_run,
                operation_scope=scope,
            )
        finally:
            self.stats.record("citation_fix", time.monotonic() - started)
        return _normalize_citation_fix(result, dry_run=dry_run)

    def untruncated_judgment_anchors(self, sidecar_path: str) -> list[dict[str, Any]]:
        """Return every untruncated judgment-class anchor for one onboarding sidecar."""
        if self._reference_census is None:
            started = time.monotonic()
            try:
                self._reference_census = census_for_memory(self.cfg.memory_root, self.cfg.code_root)
            finally:
                self.stats.record("reference_census", time.monotonic() - started)
        return _project_sidecar_judgment_anchors(self._reference_census, sidecar_path)

    def route_index_refresh(self, *, dry_run: bool = False) -> dict[str, Any]:
        """Refresh onboarding route indexes through the canonical in-process builder."""
        started = time.monotonic()
        try:
            return route_index_refresh_tool(
                self.runtime,
                repo_id=self.cfg.ar.repo_id,
                contract_path=str(self.cfg.contract_path),
                dry_run=dry_run,
            )
        finally:
            self.stats.record("route_index_refresh", time.monotonic() - started)

    def build_bundle(self) -> dict[str, Any]:
        """Build the curation bundle in-process, persist under ``out_dir``, and return its dict."""
        started = time.monotonic()
        try:
            try:
                built, _meta = build_for_request(
                    BundleRequest(contract_path=self.cfg.contract_path)
                )
            except (BundleRefusal, BundleIncomplete) as error:
                raise HarnessAbort(
                    StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                    f"the curation bundle refused: {error}",
                ) from error
            self._bundle_path.parent.mkdir(parents=True, exist_ok=True)
            self._bundle_path.write_bytes(built.json_bytes)
        finally:
            self.stats.record("build_bundle", time.monotonic() - started)
        return dict(built.document)

    def write_handoff(self, handoff_path: Path, *, commit: bool = True) -> dict[str, Any]:
        """Submit one handoff JSON file to ``leaf_write_report`` and return its structured report."""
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
                document = json.loads(handoff_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as error:
                return {
                    "ok": False,
                    "state": "refused",
                    "problems": [{"where": "handoff", "message": f"unreadable handoff: {error}"}],
                }
            try:
                submission = WriteSubmission(
                    document=document,
                    handoff_path=handoff_path.name,
                    authorization_ref=self.cfg.authorization_ref,
                    commit=commit,
                )
                if commit:
                    with defer_sigterm_during_commit():
                        report = leaf_write_report(self.contract, submission, self.runtime)
                else:
                    report = leaf_write_report(self.contract, submission, self.runtime)
            except Exception as error:
                raise HarnessAbort(
                    StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                    f"leaf_write_report raised unexpected {type(error).__name__}: {error}",
                ) from error
        finally:
            self.stats.record("leaf_write_report", time.monotonic() - started)
        if isinstance(report, str):
            return {
                "ok": False,
                "state": "refused",
                "problems": [{"where": "invocation", "message": report}],
            }
        result_doc = report.to_document()
        result_doc["ok"] = report.state in {"written", "planned"}
        return result_doc

    def memory_quality_check(self) -> dict[str, Any]:
        """Run ``run_memory_quality_request`` in-process and return the full structured dict."""
        started = time.monotonic()
        try:
            try:
                return run_memory_quality_request(
                    self.runtime,
                    MemoryQualitySyncRequest(
                        mode="sync",
                        repo_id=self.cfg.ar.repo_id,
                        contract_path=str(self.cfg.contract_path),
                    ),
                )
            except Exception as error:
                raise HarnessAbort(
                    StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                    f"the memory-quality request was refused: {error}",
                ) from error
        finally:
            self.stats.record("memory_quality_check", time.monotonic() - started)

    def knowledge_integrity_check(self) -> dict[str, Any]:
        """Run ``validate_tree`` in-process over the leaf memory worktree against base + code."""
        started = time.monotonic()
        try:
            bases: list[Any] = []
            if self.contract.memory_base_commit:
                bases.append(
                    knowledge_tree_from_git(
                        self.cfg.memory_root,
                        self.contract.memory_base_commit,
                        label=f"base {self.contract.memory_base_commit}",
                    )
                )
            tree = knowledge_tree_from_directory(self.cfg.memory_root)
            pool = CallParsePool()
            report = validate_tree(
                tree,
                bases=bases,
                code=CodeDirectory(label=self.cfg.code_root.as_posix(), root=self.cfg.code_root),
                shared_parses=pool,
            )
        except (OSError, KnowledgeTreeReadError, ValueError) as error:
            return {
                "ok": False,
                "state": "refused",
                "refusalCount": 1,
                "reportCount": 0,
                "detail": str(error),
                "violations": [],
            }
        finally:
            self.stats.record("knowledge_integrity_check", time.monotonic() - started)
        listed = [*report.refusals, *report.reports]
        return {
            "ok": report.ok and len(report.refusals) == 0,
            "state": "reported",
            "refusalCount": len(report.refusals),
            "reportCount": len(report.reports),
            "violations": [v.to_document() for v in listed],
        }

    def curator_coherence(self, request: dict[str, Any]) -> dict[str, Any]:
        """Execute one coherence action (prepare / publish / validate) through the canonical route."""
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


_ITEM_ID_IN_MSG_RE = re.compile(r"\(item\s+([^)]+)\)")


def extract_structured_mqc_findings(mqc: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Read untruncated structured blocking findings directly from an MQC result dict.

    Reads ``repairFindings``, ``missingOnboardingRows``, ``staleRouteIndexes``, ``checks``,
    ``blocking``/``problems``, and ALWAYS appends deduped open items from
    ``knowledgeWorklist`` (or its JSON ``path``). Never scrapes Markdown tables.
    """
    findings = _collect_primary_mqc_findings(mqc)
    open_items = extract_open_worklist_items(mqc, primary_findings=findings)
    if not open_items:
        return findings
    gate_ids = _gate_open_item_ids(findings)
    expanded = [
        {**item, "openWorklistItems": open_items}
        if str(item.get("reason") or "").endswith("...")
        else item
        for item in findings
    ]
    seen_keys = {_finding_dedup_key(item) for item in expanded}
    for open_item in open_items:
        item_id = str(open_item.get("id") or "").strip()
        if item_id and item_id in gate_ids:
            continue
        key = _finding_dedup_key(open_item)
        if key not in seen_keys:
            seen_keys.add(key)
            expanded.append(open_item)
    return expanded


def _finding_dedup_key(item: Mapping[str, Any]) -> tuple[str, str, str, str]:
    return (
        str(item.get("check") or ""),
        str(item.get("document") or item.get("path") or item.get("subject") or ""),
        str(item.get("code") or ""),
        str(item.get("reason") or item.get("message") or item.get("id") or ""),
    )


def _collect_primary_mqc_findings(mqc: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw: list[dict[str, Any]] = [
        project_quality_finding(e) for e in (mqc.get("repairFindings") or ()) if isinstance(e, dict)
    ]
    raw.extend(
        project_missing_onboarding(r)
        for r in (mqc.get("missingOnboardingRows") or ())
        if isinstance(r, dict)
    )
    raw.extend(project_stale_route_index(p) for p in (mqc.get("staleRouteIndexes") or ()))
    if not raw:
        _append_check_findings(mqc, raw.append)
    if not raw:
        raw.extend(
            project_quality_finding(e) for e in (mqc.get("blocking") or mqc.get("problems") or ())
        )
    findings: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str, str]] = set()
    for item in raw:
        key = _finding_dedup_key(item)
        if key not in seen_keys:
            seen_keys.add(key)
            findings.append(item)
    return findings


def _append_check_findings(mqc: Mapping[str, Any], append: Any) -> None:
    checks = mqc.get("checks")
    if not isinstance(checks, Mapping):
        return
    for check_name, check_result in checks.items():
        if not isinstance(check_result, Mapping):
            continue
        for finding in check_result.get("findings") or ():
            if isinstance(finding, dict):
                merged = {"check": str(check_name), **finding}
                append(project_quality_finding(merged))


def _gate_open_item_ids(findings: list[dict[str, Any]]) -> set[str]:
    ids: set[str] = set()
    for item in findings:
        if str(item.get("code") or "") != ITEM_OPEN:
            continue
        for key in ("item", "itemId"):
            if item.get(key):
                ids.add(str(item[key]).strip())
        msg = f"{item.get('reason') or ''} {item.get('message') or ''}"
        ids.update(m.group(1).strip() for m in _ITEM_ID_IN_MSG_RE.finditer(msg))
    return ids


def _gate_reports_no_open_items(mqc: Mapping[str, Any]) -> bool:
    gate = mqc.get("knowledgeGate") or mqc.get("knowledgeGateSummary")
    if not isinstance(gate, Mapping):
        return False
    if str(gate.get("state") or "").strip().lower() == "pass":
        return True
    return "openItemCount" in gate and int(gate.get("openItemCount") or 0) == 0


def _gate_open_count(mqc: Mapping[str, Any]) -> int:
    gate = mqc.get("knowledgeGate") or mqc.get("knowledgeGateSummary")
    if not isinstance(gate, Mapping):
        return 0
    return int(gate.get("openItemCount") or 0)


def _is_non_advisory_open_fallback(item: Mapping[str, Any]) -> bool:
    spec = ITEM_KINDS.get(str(item.get("kind") or ""))
    if spec is not None and spec.advisory:
        return False
    verdict = str(item.get("verdict") or item.get("state") or "").strip().lower()
    if verdict in ("satisfied", "closed", "pass"):
        return False
    if verdict in ("open", "undecided"):
        return True
    return not item.get("satisfiedBy")


def _load_worklist_items(mqc: Mapping[str, Any]) -> list[Any]:
    wl = mqc.get("knowledgeWorklist")
    if isinstance(wl, Mapping) and isinstance(wl.get("items"), list):
        return list(wl["items"])
    gate = mqc.get("knowledgeGate")
    wl_path = (wl.get("path") if isinstance(wl, Mapping) else None) or (
        gate.get("worklistPath") if isinstance(gate, Mapping) else None
    )
    if isinstance(wl_path, str) and wl_path.strip() and (target := Path(wl_path)).is_file():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if isinstance(loaded, dict) and isinstance(loaded.get("items"), list):
            return list(loaded["items"])
    return []


def _select_open_worklist_items(
    mqc: Mapping[str, Any],
    raw_items: list[dict[str, Any]],
    primary_findings: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if _gate_reports_no_open_items(mqc):
        return []
    gate_open_ids = _gate_open_item_ids(primary_findings or [])
    if gate_open_ids:
        return [
            it
            for it in raw_items
            if str(it.get("id") or "").strip() in gate_open_ids
            and not (
                (spec := ITEM_KINDS.get(str(it.get("kind") or ""))) is not None and spec.advisory
            )
        ]
    if not primary_findings and _gate_open_count(mqc) == 0:
        return []
    return [it for it in raw_items if _is_non_advisory_open_fallback(it)]


def extract_open_worklist_items(
    mqc: Mapping[str, Any],
    *,
    primary_findings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return blocking open worklist items using AR's gate verdicts."""
    raw_items = [x for x in _load_worklist_items(mqc) if isinstance(x, dict)]
    if not raw_items:
        return []
    selected = _select_open_worklist_items(mqc, raw_items, primary_findings)
    return [
        {
            "check": "knowledge-worklist",
            "code": ITEM_OPEN,
            "kind": item.get("kind"),
            "id": item.get("id"),
            "subject": item.get("subject"),
            "facts": item.get("facts"),
        }
        for item in selected
    ]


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


def _project_sidecar_judgment_anchors(
    census_doc: Mapping[str, Any], sidecar_path: str
) -> list[dict[str, Any]]:
    target = sidecar_path.strip().lstrip("/")
    rows: list[dict[str, Any]] = []
    for item in census_doc.get("targets") or ():
        if not isinstance(item, Mapping):
            continue
        if (
            str(item.get("sidecar") or "").strip().lstrip("/") != target
            or str(item.get("repair") or "") != REPAIR_JUDGMENT
        ):
            continue
        rows.append(
            {
                "field": str(item.get("field") or ""),
                "path": str(item.get("path") or ""),
                "locator": str(item.get("locator") or ""),
                "state": str(item.get("state") or ""),
                "reason": str(item.get("reason") or ""),
            }
        )
    return rows


def _merge_list_entries(*groups: Any) -> list[Any]:
    merged: list[Any] = []
    seen: set[str] = set()
    for group in groups:
        if not isinstance(group, list):
            continue
        for item in group:
            key = json.dumps(item, sort_keys=True, ensure_ascii=False)
            if key not in seen:
                seen.add(key)
                merged.append(item)
    return merged


def _normalize_citation_fix(result: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    authoring = result.get("authoring") if isinstance(result.get("authoring"), dict) else {}
    normalized = dict(result)
    normalized.setdefault("ok", bool(result.get("ok", False)))
    normalized.setdefault("dryRun", dry_run)
    normalized["rewrittenCount"] = len(result.get("rewrittenSidecars") or [])
    normalized["refused"] = _merge_list_entries(
        result.get("refused"), authoring.get("refused") if isinstance(authoring, dict) else None
    )
    normalized["unresolvedTargets"] = _merge_list_entries(
        result.get("unresolvedTargets"),
        authoring.get("unresolvedTargets") if isinstance(authoring, dict) else None,
    )
    normalized["stale"] = list(result.get("stale") or [])
    normalized["unreadableSidecars"] = list(result.get("unreadableSidecars") or [])
    return normalized


__all__ = [
    "BridgeStats",
    "InProcessARBridge",
    "extract_open_worklist_items",
    "extract_structured_mqc_findings",
    "leaf_document_ref",
    "registered_item_kinds",
]
