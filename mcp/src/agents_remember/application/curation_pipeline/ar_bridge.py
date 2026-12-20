"""In-process facade over Agents Remember's canonical application routes.

Every read, repair, write, quality run, and coherence action calls the canonical in-process
Python application function directly. When bound to an active :class:`MemoryTransaction`,
all writes target the isolated scratch worktree with ``refresh_briefs=False`` and
``allow_developer_raise=False`` so live ``briefs/``, ``reports/``, and ``notes/reports/``
remain untouched until atomic CAS promotion.
"""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from agents_remember.application.citation_fix_converted import converted_citation_fix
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
    require_leaf_memory_writer_scope,
    route_index_refresh_tool,
)
from agents_remember.errors import AgentsRememberError
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, load_config
from agents_remember.kernel.route_index import build_route_indexes
from agents_remember.memory_quality.knowledge_validator.rules_overviews import is_overview
from agents_remember.memory_quality.knowledge_validator.shared_parses import CallParsePool
from agents_remember.memory_quality.knowledge_validator.trees import (
    CodeDirectory,
    KnowledgeTreeReadError,
    knowledge_tree_from_directory,
    knowledge_tree_from_git,
)
from agents_remember.memory_quality.knowledge_validator.validator import validate_tree
from agents_remember.memory_quality.reference_anchors import REPAIR_JUDGMENT, census_for_memory
from agents_remember.models.curation_pipeline import (
    CoherencePublicationOutcome,
    ValidationProblem,
    WriteManifest,
)
from agents_remember.models.knowledge_files.documents import ONBOARDING_ROOT
from agents_remember.models.lifecycles.curator_coherence import CuratorCoherenceRequest
from agents_remember.models.memory import MemoryQualitySyncRequest
from agents_remember.worktrees.git_worktree_manager import contract_context
from agents_remember.worktrees.integration.closeout.curator_coherence_publication import (
    publish_curator_coherence,
)
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract

from . import scratch_routes as _sr
from .config import HarnessAbort, PipelineConfig, StopReason
from .lease import defer_sigterm_during_commit
from .worktree_tx import ScratchCoherenceBinding, capture_memory_tree

if TYPE_CHECKING:
    from .worktree_tx import MemoryTransaction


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

    def merge(self, other: BridgeStats) -> None:
        for name, count in other.call_counts.items():
            self.call_counts[name] = self.call_counts.get(name, 0) + count
        for name, seconds in other.tool_seconds.items():
            self.tool_seconds[name] = self.tool_seconds.get(name, 0.0) + seconds
        self.total_seconds += other.total_seconds
        base = len(self.per_call_seconds)
        for idx, row in enumerate(other.per_call_seconds, start=1):
            self.per_call_seconds.append({**row, "seq": base + idx})

    def summary(self) -> dict[str, Any]:
        return {
            "total_calls": sum(self.call_counts.values()),
            "total_seconds": round(self.total_seconds, 3),
            "call_counts": dict(sorted(self.call_counts.items())),
            "tool_seconds": {k: round(v, 3) for k, v in sorted(self.tool_seconds.items())},
            "per_call_seconds": list(self.per_call_seconds),
        }


def registered_item_kinds() -> set[str]:
    """The worklist item kinds the in-process AR registry declares."""
    return set(ITEM_KINDS)


class InProcessARBridge:
    """One leaf's canonical AR routes, called directly in-process."""

    def __init__(
        self,
        cfg: PipelineConfig,
        *,
        transaction: MemoryTransaction | None = None,
        refresh_briefs: bool | None = None,
        admission_verified: bool = False,
    ) -> None:
        self.cfg = cfg
        self.transaction = transaction
        self.refresh_briefs = transaction is None if refresh_briefs is None else refresh_briefs
        self.runtime: McpRuntimeConfig = load_config(cfg.config_path)
        self.stats = BridgeStats()
        self._contract: WorktreeContract | None = (
            transaction.scratch_contract if transaction is not None else None
        )
        self._live_contract: WorktreeContract | None = None
        self._reference_census: dict[str, Any] | None = None
        self._bundle_path = cfg.out_dir / "knowledge-curation-bundle.json"
        self._scratch_coherence_candidates: list[dict[str, Any]] | None = None
        self._scratch_coherence_binding: ScratchCoherenceBinding | None = None
        self._admission_verified = admission_verified
        self._active_tx: MemoryTransaction | None = None

    def bind_active_transaction(self, tx: MemoryTransaction | None) -> None:
        """Bind or clear the active scratch transaction so live publish verifies its binding."""
        self._active_tx = tx

    def require_leaf_writer_admission(self, operation: str = "curation_write") -> None:
        """Verify configured leaf-memory writer scope before any scratch or live write."""
        if self._admission_verified:
            return
        try:
            require_leaf_memory_writer_scope(
                self.runtime,
                repo_id=self.cfg.ar.repo_id,
                contract_path=str(self.cfg.contract_path),
                operation=operation,
            )
        except (AgentsRememberError, ValueError, RuntimeError) as error:
            raise HarnessAbort(
                StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"configured leaf writer admission refused ({operation}): {error}",
            ) from error
        self._admission_verified = True

    @property
    def contract(self) -> WorktreeContract:
        if self._contract is None:
            live = self._load_live_contract()
            self._contract = (
                self.transaction.bind_scratch_contract(live) if self.transaction else live
            )
        return self._contract

    def _load_live_contract(self) -> WorktreeContract:
        if self._live_contract is None:
            try:
                loaded = load_contract(self.cfg.contract_path)
            except Exception as error:
                raise HarnessAbort(
                    StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                    f"leaf contract {self.cfg.contract_path} unreadable: {error}",
                ) from error
            if loaded is None:
                raise HarnessAbort(
                    StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                    f"leaf contract {self.cfg.contract_path} could not be loaded",
                )
            self._live_contract = loaded
        return self._live_contract

    def citation_fix(
        self, *, documents: list[str] | None = None, dry_run: bool = False
    ) -> dict[str, Any]:
        """Run canonical citation authoring for the leaf or onboarding-relative cards."""
        started = time.monotonic()
        rel_docs = (
            None
            if documents is None
            else tuple(
                d.strip().lstrip("/").removeprefix("onboarding/") for d in documents if d.strip()
            )
        )
        try:
            if self.transaction is not None:
                if not dry_run:
                    self.require_leaf_writer_admission("citation_fix")
                result: dict[str, Any] = (
                    {"ok": True, "dryRun": dry_run, "rewrittenSidecars": [], "refused": []}
                    if rel_docs is not None and not rel_docs
                    else converted_citation_fix(
                        self.cfg.memory_root,
                        self.cfg.code_root,
                        documents=rel_docs,
                        dry_run=dry_run,
                    )
                )
                if not dry_run:
                    _record_citation_fix_effects(self.transaction, result, rel_docs)
            else:
                scope = (
                    CitationOperationScope()
                    if rel_docs is None
                    else CitationOperationScope(documents=rel_docs)
                )
                result = citation_fix_tool(
                    self.runtime,
                    repo_id=self.cfg.ar.repo_id,
                    contract_path=str(self.cfg.contract_path),
                    dry_run=dry_run,
                    operation_scope=scope,
                    refresh_briefs=self.refresh_briefs,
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
            if self.transaction is not None:
                if not dry_run:
                    self.require_leaf_writer_admission("route_index_refresh")
                ctx = contract_context(self._load_live_contract())
                onboarding_root = self.cfg.memory_root / ONBOARDING_ROOT
                res = build_route_indexes(
                    code_root=self.cfg.code_root,
                    onboarding_root=onboarding_root,
                    repository=ctx.code_repository_name,
                    storage=ctx.storage,
                    dry_run=dry_run,
                )
                manifest = WriteManifest(
                    written=tuple(f"{ONBOARDING_ROOT}/{p}" for p in res.written_indexes)
                )
                if not dry_run:
                    self.transaction.record_authorized_effects(paths=manifest.written)
                return {
                    "ok": True,
                    "operation": "route_index_refresh",
                    "onboardingRoot": onboarding_root.as_posix(),
                    "dryRun": dry_run,
                    **res.to_dict(),
                    "writtenIndexes": res.written_indexes,
                    "writeManifest": manifest.to_dict(),
                }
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
            mem = self.cfg.memory_root if self.transaction is not None else None
            try:
                built, _meta = build_for_request(
                    BundleRequest(contract_path=self.cfg.contract_path, memory_worktree=mem)
                )
            except (BundleRefusal, BundleIncomplete) as error:
                raise HarnessAbort(
                    StopReason.SCHEMA_OR_REGISTRY_DRIFT, f"the curation bundle refused: {error}"
                ) from error
            self._bundle_path.parent.mkdir(parents=True, exist_ok=True)
            self._bundle_path.write_bytes(built.json_bytes)
        finally:
            self.stats.record("build_bundle", time.monotonic() - started)
        return dict(built.document)

    def write_handoff(self, handoff_path: Path, *, commit: bool = True) -> dict[str, Any]:
        """Submit one handoff JSON file to ``leaf_write_report`` and return its structured report."""
        if self.transaction is not None and commit:
            self.require_leaf_writer_admission("knowledge_write")
        if not is_converted(self.cfg.memory_root):
            return _refused_write(
                "memory", "the memory repository is not converted to the record format"
            )
        started = time.monotonic()
        try:
            try:
                document = json.loads(handoff_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as error:
                return _refused_write("handoff", f"unreadable handoff: {error}")
            if (not self.cfg.allow_developer_raise or self.transaction is not None) and (
                raise_err := _check_forbidden_raise_rows(document)
            ) is not None:
                return raise_err
            try:
                submission = WriteSubmission(
                    document=document,
                    handoff_path=handoff_path.name,
                    authorization_ref=self.cfg.authorization_ref,
                    commit=commit,
                )
                writer_cfg = (
                    self.runtime
                    if self.cfg.allow_developer_raise and self.transaction is None
                    else None
                )
                guard = (
                    defer_sigterm_during_commit()
                    if commit and self.transaction is None
                    else contextlib.nullcontext()
                )
                with guard:
                    report = leaf_write_report(
                        self.contract, submission, writer_cfg, refresh_briefs=self.refresh_briefs
                    )
            except Exception as error:
                raise HarnessAbort(
                    StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                    f"leaf_write_report raised unexpected {type(error).__name__}: {error}",
                ) from error
        finally:
            self.stats.record("leaf_write_report", time.monotonic() - started)
        if isinstance(report, str):
            return _refused_write("invocation", report)
        result_doc = report.to_document()
        result_doc["ok"] = report.state in {"written", "planned"}
        if self.transaction is not None and commit and result_doc["ok"]:
            _record_handoff_write_effects(self.transaction, result_doc, document)
        return result_doc

    def memory_quality_check(self) -> dict[str, Any]:
        """Run canonical MQC in-process (isolated scratch check when inside a transaction)."""
        started = time.monotonic()
        try:
            if self.transaction is not None:
                return self._scratch_memory_quality_check()
            req = MemoryQualitySyncRequest(
                mode="sync", repo_id=self.cfg.ar.repo_id, contract_path=str(self.cfg.contract_path)
            )
            try:
                return run_memory_quality_request(self.runtime, req)
            except Exception as error:
                raise HarnessAbort(
                    StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                    f"the memory-quality request was refused: {error}",
                ) from error
        finally:
            self.stats.record("memory_quality_check", time.monotonic() - started)

    def _scratch_memory_quality_check(self) -> dict[str, Any]:
        return _sr.run_scratch_mqc(
            _sr.ScratchMqcContext(
                self.cfg.ar.repo_id,
                self.runtime.coordination_root,
                self.cfg.code_root,
                self.cfg.memory_root,
                self._load_live_contract(),
                self.contract,
            )
        )

    def knowledge_integrity_check(self) -> dict[str, Any]:
        """Run ``validate_tree`` in-process over the leaf memory worktree against base + code."""
        started = time.monotonic()
        try:
            base = self.contract.memory_base_commit
            bases = (
                [knowledge_tree_from_git(self.cfg.memory_root, base, label=f"base {base}")]
                if base
                else []
            )
            report = validate_tree(
                knowledge_tree_from_directory(self.cfg.memory_root),
                bases=bases,
                code=CodeDirectory(label=self.cfg.code_root.as_posix(), root=self.cfg.code_root),
                shared_parses=CallParsePool(),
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
        """Execute one coherence action (staged in scratch when bound to a transaction)."""
        started = time.monotonic()
        try:
            if self.transaction is not None:
                return self._scratch_curator_coherence(request)
            payload = dict(request)
            expected_ev = payload.pop("expected_evidence_digests", None)
            if str(payload.get("action") or "") == "publish":
                if (
                    isinstance(expected_ev, Mapping)
                    and expected_ev
                    and (
                        drift_problems := _sr.check_expected_evidence_digests(
                            self.contract, expected_ev
                        )
                    )
                ):
                    return {"ok": False, "state": "drift", "problems": drift_problems}
                payload.setdefault("caller", self._declared_caller())
            try:
                validated = CuratorCoherenceRequest.model_validate(payload)
            except ValidationError as error:
                if str(payload.get("action") or "") == "publish":
                    return {
                        "ok": False,
                        "state": "refused",
                        "problems": [
                            {"where": "coherence", "message": f"invalid request: {error}"}
                        ],
                    }
                raise HarnessAbort(
                    StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                    f"the coherence request could not be validated: {error}",
                ) from error
            return curator_coherence_tool(self.runtime, validated)
        finally:
            self.stats.record("curator_coherence", time.monotonic() - started)

    def publish_coherence_live(
        self,
        staged_request: Mapping[str, Any],
        *,
        binding: ScratchCoherenceBinding | None = None,
    ) -> tuple[CoherencePublicationOutcome, dict[str, Any]]:
        """Publish pre-validated coherence judgments live via validate-before-swap (0 LLM calls)."""
        started = time.monotonic()
        try:
            eff = binding or (
                self._active_tx.staged_coherence_binding if self._active_tx is not None else None
            )
            if eff is not None and (
                drift := _sr.validate_scratch_coherence_binding(
                    self._load_live_contract(),
                    eff,
                    check_memory_tree=capture_memory_tree(self.cfg.memory_root),
                    check_memory_evidence=True,
                )
            ):
                return CoherencePublicationOutcome.VALIDATION_FAILED, {
                    "error": f"coherence binding drift before live publish: {'; '.join(drift)}"
                }
            prep = self.curator_coherence(
                {"action": "prepare", "contract_path": str(self.cfg.contract_path)}
            )
            if not prep.get("ok") or not prep.get("preparedBindingDigest"):
                return CoherencePublicationOutcome.VALIDATION_FAILED, dict(prep)
            if eff is not None and (cand_err := _sr.verify_live_coherence_candidates(prep, eff)):
                return CoherencePublicationOutcome.VALIDATION_FAILED, {"error": cand_err}
            payload = {
                **dict(staged_request),
                "action": "publish",
                "contract_path": str(self.cfg.contract_path),
                "expected_prepared_binding_digest": str(prep["preparedBindingDigest"]),
                "caller": self._declared_caller(),
            }
            pub = publish_curator_coherence(
                self._load_live_contract(),
                CuratorCoherenceRequest.model_validate(payload),
                expected_evidence_digests=dict(eff.evidence_digests) if eff is not None else None,
            )
            pub_payload = dict(pub.payload)
            if not pub_payload and (pub.error is not None or pub.problems):
                if pub.error is not None:
                    pub_payload.update({"error": str(pub.error), "status": pub.error.status})
                if pub.problems:
                    pub_payload["problems"] = [
                        p.model_dump(mode="json", exclude_none=True) for p in pub.problems
                    ]
            return pub.outcome, pub_payload
        finally:
            self.stats.record("curator_coherence_live_publish", time.monotonic() - started)

    def _scratch_curator_coherence(self, request: Mapping[str, Any]) -> dict[str, Any]:
        assert self.transaction is not None
        action = str(request.get("action") or "")
        if action in {"prepare", "publish"}:
            self.require_leaf_writer_admission("curator_coherence")
        if action == "prepare":
            reply, cands, binding = _sr.prepare_scratch_coherence(
                self._load_live_contract(), self.contract, self.cfg.memory_root
            )
            self._scratch_coherence_candidates, self._scratch_coherence_binding = cands, binding
            self.transaction.staged_coherence_publish = (
                self.transaction.staged_coherence_binding
            ) = None
            return reply
        if action == "publish":
            reply, staged, bound = _sr.stage_scratch_coherence_publish(
                self.contract,
                self._scratch_coherence_candidates,
                self._scratch_coherence_binding,
                request,
            )
            if staged is not None and bound is not None:
                self.transaction.staged_coherence_publish = staged
                self.transaction.staged_coherence_binding = bound
            return reply
        if action == "validate":
            binding = self.transaction.staged_coherence_binding
            if self.transaction.staged_coherence_publish is None or binding is None:
                return {"ok": False, "state": "refused", "closeoutReady": False}
            if drift := _sr.validate_scratch_coherence_binding(self.contract, binding):
                probs = [{"where": "binding", "message": msg} for msg in drift]
                return {"ok": False, "state": "refused", "closeoutReady": False, "problems": probs}
            return {"ok": True, "state": "valid", "closeoutReady": True}
        raise HarnessAbort(
            StopReason.SCHEMA_OR_REGISTRY_DRIFT, f"unsupported scratch coherence action {action!r}"
        )

    def _declared_caller(self) -> dict[str, Any]:
        contract = self._load_live_contract()
        leaf_ref = leaf_document_ref(contract)
        if leaf_ref is None:
            raise HarnessAbort(
                StopReason.SCHEMA_OR_REGISTRY_DRIFT,
                f"the leaf document for {contract.leaf_id!r} is not under {contract.task_root}",
            )
        return {
            "role": "curator",
            "task_document_ref": {"repository": contract.repo_name, "path": leaf_ref},
        }


def _refused_write(where: str, message: str) -> dict[str, Any]:
    vp = ValidationProblem(
        code="write_refused", where_section="other", where_field=where, message=message
    )
    return {
        "ok": False,
        "state": "refused",
        "problems": [{"where": where, "message": message}],
        "validationProblems": [vp.model_dump(mode="json")],
        "writeManifest": WriteManifest().to_dict(),
    }


def _check_forbidden_raise_rows(document: object) -> dict[str, Any] | None:
    if not isinstance(document, Mapping):
        return None
    for idx, row in enumerate(document.get("history") or ()):
        if isinstance(row, Mapping) and str(row.get("disposition") or "").strip() == "raise":
            subj = str(row.get("subject") or "")
            msg = f"history[{idx}] ({subj}) uses disposition 'raise', forbidden when allow_developer_raise is false"
            vp = ValidationProblem(
                code="developer_raise_forbidden",
                where_section="history",
                where_index=idx,
                where_field="disposition",
                target_id=subj or None,
                message=msg,
            )
            return {
                "ok": False,
                "state": "refused",
                "problems": [{"where": f"history[{idx}]", "message": msg}],
                "validationProblems": [vp.model_dump(mode="json")],
                "writeManifest": WriteManifest().to_dict(),
            }
    return None


def _record_citation_fix_effects(
    tx: MemoryTransaction, result: Mapping[str, Any], rel_docs: tuple[str, ...] | None
) -> None:
    paths = [str(p) for p in (result.get("rewrittenSidecars") or ())]
    if isinstance(auth := result.get("authoring"), Mapping):
        for key in ("authoredCards", "createdSidecars"):
            paths.extend(str(p) for p in (auth.get(key) or ()))
        if isinstance(wm := auth.get("writeManifest"), Mapping):
            paths.extend(str(p) for p in (*(wm.get("written") or ()), *(wm.get("removed") or ())))
    paths.extend(f"{ONBOARDING_ROOT}/{doc}" for doc in (rel_docs or ()) if is_overview(doc))
    tx.record_authorized_effects(paths=paths)


def _record_handoff_write_effects(
    tx: MemoryTransaction, result_doc: Mapping[str, Any], document: object
) -> None:
    wm = result_doc.get("writeManifest")
    wm_d = wm if isinstance(wm, Mapping) else {}
    h_rows = [r for r in (result_doc.get("historyRows") or ()) if isinstance(r, Mapping)]
    recs = [r for r in (result_doc.get("records") or ()) if isinstance(r, Mapping)]
    ents = [e for e in (result_doc.get("entries") or ()) if isinstance(e, Mapping)]
    doc_h = (
        [r for r in (document.get("history") or ()) if isinstance(r, Mapping)]
        if isinstance(document, Mapping)
        else []
    )
    doc_e = (
        [e for e in (document.get("entries") or ()) if isinstance(e, Mapping)]
        if isinstance(document, Mapping)
        else []
    )
    paths = [
        *(result_doc.get("written") or ()),
        *(result_doc.get("removed") or ()),
        *(wm_d.get("written") or ()),
        *(wm_d.get("removed") or ()),
        *(str(r.get("history") or "") for r in h_rows),
        *(str(r.get("path") or "") for r in recs),
        *(str(e.get("sidecar") or "") for e in ents),
    ]
    subjects = [
        *(str(r.get("subject") or "") for r in (*h_rows, *doc_h)),
        *(str(r.get("id") or "") for r in recs),
    ]
    inv_ids = [
        *(str(e.get("invariant") or "") for e in ents),
        *(str(e.get("invariant_id") or "") for e in doc_e),
        *(rid for r in recs if (rid := str(r.get("id") or "")).startswith("INV-")),
    ]
    tx.record_authorized_effects(paths=paths, history_subjects=subjects, invariant_ids=inv_ids)


def extract_structured_mqc_findings(mqc: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Read untruncated structured blocking findings and attach in-process open worklist facts."""
    findings = _collect_primary_mqc_findings(mqc)
    open_items = extract_open_worklist_items(mqc, primary_findings=findings)
    if not open_items:
        return findings
    gate_ids = _gate_open_item_ids(findings, mqc=mqc)
    open_by_id = {iid: it for it in open_items if (iid := str(it.get("id") or "").strip())}
    expanded: list[dict[str, Any]] = []
    for item in findings:
        iid = str(item.get("itemId") or item.get("item") or item.get("target_id") or "").strip()
        if iid and iid in open_by_id:
            m = open_by_id[iid]
            expanded.append(
                {
                    **item,
                    "kind": m.get("kind"),
                    "subject": m.get("subject"),
                    "facts": m.get("facts"),
                }
            )
        elif str(item.get("reason") or "").endswith("..."):
            expanded.append({**item, "openWorklistItems": open_items})
        else:
            expanded.append(item)
    seen_keys = {_finding_dedup_key(item) for item in expanded}
    for open_item in open_items:
        item_id = str(open_item.get("id") or "").strip()
        if item_id and item_id in gate_ids:
            continue
        if (key := _finding_dedup_key(open_item)) not in seen_keys:
            seen_keys.add(key)
            expanded.append(open_item)
    return expanded


def _finding_dedup_key(item: Mapping[str, Any]) -> tuple[str, str, str, str, str]:
    return (
        str(item.get("check") or ""),
        str(item.get("document") or item.get("path") or item.get("subject") or ""),
        str(item.get("code") or ""),
        str(
            item.get("itemId") or item.get("item") or item.get("target_id") or item.get("id") or ""
        ),
        str(item.get("reason") or item.get("message") or item.get("id") or ""),
    )


def _project_finding(entry: Any) -> dict[str, Any]:
    projected: dict[str, Any] = project_quality_finding(entry)
    if isinstance(entry, Mapping):
        raw_item = entry.get("item")
        if isinstance(raw_item, str) and raw_item.strip() and "item" not in projected:
            projected["item"] = raw_item.strip()
    return projected


def _collect_primary_mqc_findings(mqc: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = [
        *(_project_finding(e) for e in (mqc.get("repairFindings") or ()) if isinstance(e, dict)),
        *(
            project_missing_onboarding(r)
            for r in (mqc.get("missingOnboardingRows") or ())
            if isinstance(r, dict)
        ),
        *(project_stale_route_index(p) for p in (mqc.get("staleRouteIndexes") or ())),
    ]
    if not raw:
        _append_check_findings(mqc, raw.append)
    if not raw:
        raw.extend(_project_finding(e) for e in (mqc.get("blocking") or mqc.get("problems") or ()))
    findings: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str, str, str]] = set()
    for item in raw:
        if (key := _finding_dedup_key(item)) not in seen_keys:
            seen_keys.add(key)
            findings.append(item)
    return findings


def _append_check_findings(mqc: Mapping[str, Any], append: Any) -> None:
    if not isinstance(checks := mqc.get("checks"), Mapping):
        return
    for check_name, check_result in checks.items():
        if isinstance(check_result, Mapping):
            for finding in check_result.get("findings") or ():
                if isinstance(finding, dict):
                    append(_project_finding({"check": str(check_name), **finding}))


def _gate_open_item_ids(
    findings: list[dict[str, Any]], *, mqc: Mapping[str, Any] | None = None
) -> set[str]:
    ids: set[str] = set()
    if mqc is not None:
        for vp in mqc.get("validationProblems") or ():
            if isinstance(vp, Mapping):
                ids.update(str(vp[k]).strip() for k in ("item", "itemId", "target_id") if vp.get(k))
    for item in findings:
        ids.update(str(item[k]).strip() for k in ("item", "itemId", "target_id") if item.get(k))
    return ids


def _gate_reports_no_open_items(mqc: Mapping[str, Any]) -> bool:
    gate = mqc.get("knowledgeGate") or mqc.get("knowledgeGateSummary")
    if not isinstance(gate, Mapping):
        return False
    return str(gate.get("state") or "").strip().lower() == "pass" or (
        "openItemCount" in gate and int(gate.get("openItemCount") or 0) == 0
    )


def _is_non_advisory_open_fallback(item: Mapping[str, Any]) -> bool:
    spec = ITEM_KINDS.get(str(item.get("kind") or ""))
    if spec is not None and spec.advisory:
        return False
    verdict = str(item.get("verdict") or item.get("state") or "").strip().lower()
    return verdict not in ("satisfied", "closed", "pass") and (
        verdict in ("open", "undecided") or not item.get("satisfiedBy")
    )


def _load_worklist_items(mqc: Mapping[str, Any]) -> list[Any]:
    wl = mqc.get("knowledgeWorklist")
    if isinstance(wl, Mapping) and isinstance(wl.get("items"), list):
        return list(wl["items"])
    gate = mqc.get("knowledgeGate")
    wl_path = (wl.get("path") if isinstance(wl, Mapping) else None) or (
        gate.get("worklistPath") if isinstance(gate, Mapping) else None
    )
    if isinstance(wl_path, str) and wl_path.strip() and (target := Path(wl_path)).is_file():
        with contextlib.suppress(OSError, json.JSONDecodeError):
            loaded = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("items"), list):
                return list(loaded["items"])
    return []


def _select_open_worklist_items(
    mqc: Mapping[str, Any], raw_items: list[dict[str, Any]], primary: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    if _gate_reports_no_open_items(mqc):
        return []
    gate = mqc.get("knowledgeGate") or mqc.get("knowledgeGateSummary")
    open_cnt = int(gate.get("openItemCount") or 0) if isinstance(gate, Mapping) else 0
    matched: list[dict[str, Any]] = []
    if gate_ids := _gate_open_item_ids(primary or [], mqc=mqc):
        matched = [
            it
            for it in raw_items
            if str(it.get("id") or "").strip() in gate_ids
            and not ((s := ITEM_KINDS.get(str(it.get("kind") or ""))) is not None and s.advisory)
        ]
        if matched and open_cnt <= len(matched):
            return matched
    if not matched and not primary and open_cnt == 0:
        return []
    seen_ids = {iid for it in matched if (iid := str(it.get("id") or "").strip())}
    out = list(matched)
    for it in raw_items:
        iid = str(it.get("id") or "").strip()
        if iid and iid in seen_ids:
            continue
        if _is_non_advisory_open_fallback(it):
            if iid:
                seen_ids.add(iid)
            out.append(it)
    return out


def extract_open_worklist_items(
    mqc: Mapping[str, Any], *, primary_findings: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """Return blocking open worklist items using AR's gate verdicts."""
    raw = [x for x in _load_worklist_items(mqc) if isinstance(x, dict)]
    if not raw:
        return []
    return [
        {
            "check": "knowledge-worklist",
            "code": ITEM_OPEN,
            **{k: item.get(k) for k in ("kind", "id", "subject", "facts")},
        }
        for item in _select_open_worklist_items(mqc, raw, primary_findings)
    ]


def leaf_document_ref(contract: WorktreeContract) -> str | None:
    """The coordination-relative task document path whose id is this leaf's id."""
    root, leaf_id = contract.task_root, contract.leaf_id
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
    return _task_relative(contract, fallback) if fallback.is_file() else None


def _task_relative(contract: WorktreeContract, path: Path) -> str:
    tasks_root = (contract.coordination_root / "tasks" / contract.repo_name).resolve()
    return path.resolve().relative_to(tasks_root).as_posix()


def _project_sidecar_judgment_anchors(
    census_doc: Mapping[str, Any], sidecar_path: str
) -> list[dict[str, Any]]:
    target = sidecar_path.strip().lstrip("/")
    return [
        {k: str(item.get(k) or "") for k in ("field", "path", "locator", "state", "reason")}
        for item in (census_doc.get("targets") or ())
        if isinstance(item, Mapping)
        and str(item.get("sidecar") or "").strip().lstrip("/") == target
        and str(item.get("repair") or "") == REPAIR_JUDGMENT
    ]


def _merge_list_entries(*groups: Any) -> list[Any]:
    merged: list[Any] = []
    seen: set[str] = set()
    for group in groups:
        if not isinstance(group, list):
            continue
        for item in group:
            if (key := json.dumps(item, sort_keys=True, ensure_ascii=False)) not in seen:
                seen.add(key)
                merged.append(item)
    return merged


def _normalize_citation_fix(result: dict[str, Any], *, dry_run: bool) -> dict[str, Any]:
    auth = result.get("authoring") if isinstance(result.get("authoring"), dict) else {}
    normalized = dict(result)
    normalized.setdefault("ok", bool(result.get("ok", False)))
    normalized.setdefault("dryRun", dry_run)
    normalized["rewrittenCount"] = len(result.get("rewrittenSidecars") or [])
    normalized["refused"] = _merge_list_entries(result.get("refused"), auth.get("refused"))
    normalized["unresolvedTargets"] = _merge_list_entries(
        result.get("unresolvedTargets"), auth.get("unresolvedTargets")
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
