"""In-process facade over Agents Remember's canonical application routes."""

from __future__ import annotations

import contextlib
import functools
import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar

from pydantic import ValidationError

from agents_remember.application import citation_fix_converted as _cfc
from agents_remember.application import curator_coherence as _cc_tool
from agents_remember.application import knowledge_curation_bundle as _kcb
from agents_remember.application import knowledge_write_route as _kwr
from agents_remember.application import memory_tools as _mt
from agents_remember.application.knowledge_worklist.registry import ITEM_KINDS
from agents_remember.application.knowledge_writer.assumption_materialization import (
    MaterializationOptions,
    materialize_leaf_assumptions,
)
from agents_remember.application.memory_quality.controller import run_memory_quality_request
from agents_remember.errors import AgentsRememberError
from agents_remember.kernel.primitives.runtime_config import McpRuntimeConfig, load_config
from agents_remember.kernel.route_index import build_route_indexes
from agents_remember.memory.conversion import card_authoring as _ca
from agents_remember.memory_quality.knowledge_validator import rules_overviews as _ro
from agents_remember.memory_quality.knowledge_validator import shared_parses as _sp
from agents_remember.memory_quality.knowledge_validator import trees as _kt
from agents_remember.memory_quality.knowledge_validator.validator import LeafCommit, validate_tree
from agents_remember.memory_quality.reference_anchors import REPAIR_JUDGMENT, census_for_memory
from agents_remember.models import curation_pipeline as _cp_m
from agents_remember.models.knowledge_files.documents import ONBOARDING_ROOT
from agents_remember.models.lifecycles.curator_coherence import CuratorCoherenceRequest
from agents_remember.models.memory import MemoryQualitySyncRequest
from agents_remember.worktrees.git_worktree_manager import contract_context
from agents_remember.worktrees.integration.closeout import curator_coherence_publication as _ccp
from agents_remember.worktrees.knowledge_gate import closed_out_memory
from agents_remember.worktrees.worktree_contract import WorktreeContract, load_contract

from . import bundle_gate as _bg
from . import config as _cfg
from . import draft as _d
from . import scratch_routes as _sr
from .lease import defer_sigterm_during_commit
from .worktree_tx import ScratchCoherenceBinding, capture_memory_tree

if TYPE_CHECKING:
    from .worktree_tx import MemoryTransaction

_P = ParamSpec("_P")
_R = TypeVar("_R")
_SR = _cfg.StopReason


def _timed(route: str) -> Callable[[Callable[_P, _R]], Callable[_P, _R]]:
    def _wrap(fn: Callable[_P, _R]) -> Callable[_P, _R]:
        @functools.wraps(fn)
        def _inner(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            t0 = time.monotonic()
            try:
                return fn(*args, **kwargs)
            finally:
                args[0].stats.record(route, time.monotonic() - t0)  # type: ignore[attr-defined]

        return _inner

    return _wrap


@dataclass
class BridgeStats:
    call_counts: dict[str, int] = field(default_factory=dict)
    tool_seconds: dict[str, float] = field(default_factory=dict)
    total_seconds: float = 0.0
    per_call_seconds: list[_d.Row] = field(default_factory=list)

    def record(self, name: str, elapsed: float) -> None:
        self.call_counts[name] = self.call_counts.get(name, 0) + 1
        self.tool_seconds[name] = self.tool_seconds.get(name, 0.0) + elapsed
        self.total_seconds += elapsed
        n = len(self.per_call_seconds) + 1
        self.per_call_seconds.append({"seq": n, "route": name, "elapsed_s": round(elapsed, 3)})

    def merge(self, other: BridgeStats) -> None:
        for k, v in other.call_counts.items():
            self.call_counts[k] = self.call_counts.get(k, 0) + v
        for k, v in other.tool_seconds.items():
            self.tool_seconds[k] = self.tool_seconds.get(k, 0.0) + v
        self.total_seconds += other.total_seconds
        base = len(self.per_call_seconds)
        self.per_call_seconds.extend(
            {**r, "seq": base + i} for i, r in enumerate(other.per_call_seconds, 1)
        )

    def summary(self) -> _d.Row:
        cc = dict(sorted(self.call_counts.items()))
        ts = {k: round(v, 3) for k, v in sorted(self.tool_seconds.items())}
        d: _d.Row = {"total_calls": sum(cc.values()), "total_seconds": round(self.total_seconds, 3)}
        return d | {
            "call_counts": cc,
            "tool_seconds": ts,
            "per_call_seconds": list(self.per_call_seconds),
        }


def registered_item_kinds() -> set[str]:
    return set(ITEM_KINDS)


class InProcessARBridge:
    """One leaf's canonical AR routes, called directly in-process."""

    def __init__(
        self,
        cfg: _cfg.PipelineConfig,
        *,
        transaction: MemoryTransaction | None = None,
        refresh_briefs: bool | None = None,
        admission_verified: bool = False,
    ) -> None:
        self.cfg, self.transaction = cfg, transaction
        self.refresh_briefs = transaction is None if refresh_briefs is None else refresh_briefs
        self.runtime: McpRuntimeConfig = load_config(cfg.config_path)
        self.stats = BridgeStats()
        self._contract = transaction.scratch_contract if transaction else None
        self._live_contract: WorktreeContract | None = None
        self._reference_census: _d.Row | None = None
        self._bundle_path = cfg.out_dir / "knowledge-curation-bundle.json"
        self._scratch_coherence_candidates: list[_d.Row] | None = None
        self._scratch_coherence_binding: ScratchCoherenceBinding | None = None
        self._admission_verified = admission_verified
        self._active_tx: MemoryTransaction | None = None

    def bind_active_transaction(self, tx: MemoryTransaction | None) -> None:
        self._active_tx = tx

    def require_leaf_writer_admission(self, operation: str = "curation_write") -> None:
        if self._admission_verified:
            return
        rid, cp = self.cfg.ar.repo_id, str(self.cfg.contract_path)
        try:
            _mt.require_leaf_memory_writer_scope(
                self.runtime, repo_id=rid, contract_path=cp, operation=operation
            )
        except (AgentsRememberError, ValueError, RuntimeError) as err:
            _cfg.abort(_SR.SCHEMA_OR_REGISTRY_DRIFT, f"admission refused ({operation}): {err}")
        self._admission_verified = True

    def _admit(self, op: str, dry_run: bool = False) -> None:
        if not dry_run:
            self.require_leaf_writer_admission(op)

    @property
    def contract(self) -> WorktreeContract:
        if self._contract is None:
            live, tx = self._load_live_contract(), self.transaction
            self._contract = tx.bind_scratch_contract(live) if tx else live
        return self._contract

    def _load_live_contract(self) -> WorktreeContract:
        if self._live_contract is None:
            try:
                loaded = load_contract(self.cfg.contract_path)
            except Exception as err:
                _cfg.abort(_SR.SCHEMA_OR_REGISTRY_DRIFT, f"contract unreadable: {err}")
            if loaded is None:
                _cfg.abort(
                    _SR.SCHEMA_OR_REGISTRY_DRIFT, f"contract missing: {self.cfg.contract_path}"
                )
            self._live_contract = loaded
        return self._live_contract

    @_timed("citation_fix")
    def citation_fix(self, *, documents: list[str] | None = None, dry_run: bool = False) -> _d.Row:
        rel: tuple[str, ...] | None = None
        if documents is not None:
            rel = tuple(
                d.strip().lstrip("/").removeprefix("onboarding/") for d in documents if d.strip()
            )
        c, tx = self.cfg, self.transaction
        if tx is not None:
            self._admit("citation_fix", dry_run)
            if rel == ():
                return _normalize_citation_fix({"ok": True}, dry_run=dry_run)
            res = _cfc.converted_citation_fix(
                c.memory_root, c.code_root, documents=rel, dry_run=dry_run
            )
            if not dry_run:
                _record_citation_fix_effects(tx, res, rel)
        else:
            sc = (
                _mt.CitationOperationScope()
                if rel is None
                else _mt.CitationOperationScope(documents=rel)
            )
            kw: _d.Row = {"repo_id": c.ar.repo_id, "contract_path": str(c.contract_path)}
            kw |= {"dry_run": dry_run, "operation_scope": sc, "refresh_briefs": self.refresh_briefs}
            res = _mt.citation_fix_tool(self.runtime, **kw)
        return _normalize_citation_fix(res, dry_run=dry_run)

    @_timed("author_structured_references")
    def author_structured_references(
        self, card: str, citations: Sequence[_cp_m.StructuredCitation], *, dry_run: bool = False
    ) -> _cp_m.WriteManifest:
        self._admit("author_structured_references", dry_run)
        c = self.cfg
        m = _ca.author_structured_references(
            c.memory_root, c.code_root, card, citations, dry_run=dry_run
        )
        if self.transaction is not None and not dry_run and not m.is_empty:
            self.transaction.record_authorized_effects(paths=(*m.written, *m.removed))
        return m

    @_timed("citation_note_revision")
    def revise_reference_note(
        self, *, card: str, reference: int, note: str, base_digest: str, dry_run: bool = False
    ) -> _d.Row:
        c, tx = self.cfg, self.transaction
        if tx is None:
            kw: _d.Row = {"repo_id": c.ar.repo_id, "contract_path": str(c.contract_path)}
            kw |= {"card": card, "reference": reference, "note": note, "base_digest": base_digest}
            return _mt.citation_note_revision_tool(self.runtime, **kw, dry_run=dry_run)
        self._admit("citation_note_revision", dry_run)
        author = str(self._load_live_contract().leaf_id or "curation-pipeline")
        rev = _ca.NoteRevision(c.memory_root, card, reference, note, base_digest, author)
        try:
            res = _ca.revise_reference_note(rev, dry_run=dry_run)
        except _ca.NoteRevisionRefused as err:
            return {"ok": False, "status": "refused", "code": err.code, "detail": err.detail}
        res["ok"] = True
        if not dry_run and isinstance(wm := res.get("writeManifest"), Mapping):
            tx.record_authorized_effects(paths=wm.get("written") or ())
        return res

    def untruncated_judgment_anchors(self, sidecar_path: str) -> list[_d.Row]:
        if self._reference_census is None:
            t0 = time.monotonic()
            try:
                self._reference_census = census_for_memory(self.cfg.memory_root, self.cfg.code_root)
            finally:
                self.stats.record("reference_census", time.monotonic() - t0)
        tgt, ks = sidecar_path.strip().lstrip("/"), ("field", "path", "locator", "state", "reason")
        return [
            {k: _d.sval(it, k) for k in ks}
            for it in _d.as_maps(self._reference_census.get("targets"))
            if _d.sval(it, "sidecar").lstrip("/") == tgt
            and _d.sval(it, "repair") == REPAIR_JUDGMENT
        ]

    @_timed("route_index_refresh")
    def route_index_refresh(self, *, dry_run: bool = False) -> _d.Row:
        c, tx = self.cfg, self.transaction
        if tx is None:
            rid, cp = c.ar.repo_id, str(c.contract_path)
            return _mt.route_index_refresh_tool(
                self.runtime, repo_id=rid, contract_path=cp, dry_run=dry_run
            )
        self._admit("route_index_refresh", dry_run)
        ctx, onb = contract_context(self._load_live_contract()), c.memory_root / ONBOARDING_ROOT
        res = build_route_indexes(
            code_root=c.code_root,
            onboarding_root=onb,
            repository=ctx.code_repository_name,
            storage=ctx.storage,
            dry_run=dry_run,
        )
        m = _cp_m.WriteManifest(
            written=tuple(f"{ONBOARDING_ROOT}/{p}" for p in res.written_indexes)
        )
        if not dry_run:
            tx.record_authorized_effects(paths=m.written)
        d: _d.Row = {
            "ok": True,
            "operation": "route_index_refresh",
            "onboardingRoot": onb.as_posix(),
        }
        return d | {
            "dryRun": dry_run,
            **res.to_dict(),
            "writtenIndexes": res.written_indexes,
            "writeManifest": m.to_dict(),
        }

    @_timed("build_bundle")
    def build_bundle(self) -> _d.Row:
        mem = self.cfg.memory_root if self.transaction is not None else None
        try:
            req = _kcb.view.BundleRequest(self.cfg.contract_path, memory_worktree=mem)
            built, _ = _kcb.view.build_for_request(req)
        except (_kcb.view.BundleRefusal, _kcb.view.BundleIncomplete) as err:
            _cfg.abort(_SR.SCHEMA_OR_REGISTRY_DRIFT, f"curation bundle refused: {err}")
        doc = dict(built.document)
        _bg.require_complete_bundle(doc, stage="ar_bridge.build_bundle")
        self._bundle_path.parent.mkdir(parents=True, exist_ok=True)
        self._bundle_path.write_bytes(built.json_bytes)
        return doc

    def _scratch_questions(
        self, tx: MemoryTransaction | None
    ) -> tuple[_sr.StagingOpenQuestions | None, dict[str, str] | None]:
        if tx is None:
            return None, None
        live_port = _kwr.LeafQuestions(contract=self._load_live_contract(), config=self.runtime)
        tx.open_questions_port = live_port
        staged = tx.staged_open_questions
        return _sr.StagingOpenQuestions(live_port, staged), dict(staged)

    @_timed("leaf_write_report")
    def write_handoff(self, handoff_path: Path, *, commit: bool = True) -> _d.Row:
        c, tx = self.cfg, self.transaction
        if tx is not None and commit:
            self.require_leaf_writer_admission("knowledge_write")
        if not _kwr.is_converted(c.memory_root):
            return _refused_write("memory", "memory repository is not converted to record format")
        try:
            doc_in = json.loads(handoff_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as err:
            return _refused_write("handoff", f"unreadable handoff: {err}")
        questions, pre_staged = self._scratch_questions(tx)
        try:
            sub = _kwr.WriteSubmission(
                doc_in, handoff_path.name, c.authorization_ref, commit=commit
            )
            guard = (
                defer_sigterm_during_commit() if commit and tx is None else contextlib.nullcontext()
            )
            with guard:
                rep = _kwr.leaf_write_report(
                    self.contract,
                    sub,
                    self.runtime,
                    refresh_briefs=self.refresh_briefs,
                    questions=questions,
                )
        except Exception as err:
            _restore_staged(tx, pre_staged)
            _cfg.abort(
                _SR.SCHEMA_OR_REGISTRY_DRIFT,
                f"leaf_write_report raised {type(err).__name__}: {err}",
            )
        if isinstance(rep, str):
            _restore_staged(tx, pre_staged)
            return _refused_write("invocation", rep)
        doc = rep.to_document()
        doc["ok"] = rep.state in {"written", "planned"}
        if not doc["ok"]:
            _restore_staged(tx, pre_staged)
        elif tx is not None and commit:
            _record_handoff_write_effects(tx, doc, doc_in)
        return doc

    @_timed("materialize_assumptions")
    def materialize_assumptions(self) -> _d.Row:
        c, tx = self.cfg, self.transaction
        if tx is not None:
            self.require_leaf_writer_admission("knowledge_write")
        if not _kwr.is_converted(c.memory_root):
            return {
                "ok": True,
                "state": "no-op",
                "workerGap": "absent",
                "reviewerGap": "absent",
                "wrote": False,
            }
        guard = defer_sigterm_during_commit() if tx is None else contextlib.nullcontext()
        with guard:
            res = materialize_leaf_assumptions(
                self.contract,
                config=self.runtime,
                options=MaterializationOptions(
                    commit=True,
                    authorization_ref=c.authorization_ref,
                    refresh_briefs=self.refresh_briefs,
                ),
            )
        if tx is not None and res.ok and res.wrote and res.report_document:
            _record_handoff_write_effects(tx, res.report_document, res.handoff_document)
        return res.to_dict()

    @_timed("memory_quality_check")
    def memory_quality_check(self) -> _d.Row:
        c = self.cfg
        if self.transaction is not None:
            rid, coord, live = (
                c.ar.repo_id,
                self.runtime.coordination_root,
                self._load_live_contract(),
            )
            return _sr.run_scratch_mqc(
                _sr.ScratchMqcContext(rid, coord, c.code_root, c.memory_root, live, self.contract)
            )
        req = MemoryQualitySyncRequest(
            mode="sync", repo_id=c.ar.repo_id, contract_path=str(c.contract_path)
        )
        try:
            return run_memory_quality_request(self.runtime, req)
        except Exception as err:
            _cfg.abort(_SR.SCHEMA_OR_REGISTRY_DRIFT, f"MQC request refused: {err}")

    @_timed("knowledge_integrity_check")
    def knowledge_integrity_check(self) -> _d.Row:
        c, contract = self.cfg, self.contract
        base = contract.memory_base_commit
        try:
            bases = (
                [_kt.knowledge_tree_from_git(c.memory_root, base, label=f"base {base}")]
                if base
                else []
            )
            frozen = tuple(
                _kt.history_tree_from_git(c.memory_root, commit)
                for commit in closed_out_memory(contract)
            )
            cdir = _kt.CodeDirectory(label=c.code_root.as_posix(), root=c.code_root)
            ktree = _kt.knowledge_tree_from_directory(c.memory_root)
            rep = validate_tree(
                ktree,
                bases=bases,
                code=cdir,
                leaf_publication=LeafCommit(frozen=frozen),
                shared_parses=_sp.CallParsePool(),
            )
        except (OSError, _kt.KnowledgeTreeReadError, ValueError) as err:
            d: _d.Row = {"ok": False, "state": "refused", "refusalCount": 1, "reportCount": 0}
            return d | {"detail": str(err), "violations": []}
        viols = [v.to_document() for v in (*rep.refusals, *rep.reports)]
        d = {
            "ok": rep.ok and not rep.refusals,
            "state": "reported",
            "refusalCount": len(rep.refusals),
        }
        return d | {"reportCount": len(rep.reports), "violations": viols}

    @_timed("curator_coherence")
    def curator_coherence(self, request: _d.Row) -> _d.Row:
        if self.transaction is not None:
            return self._scratch_curator_coherence(request)
        pay, ev = dict(request), request.get("expected_evidence_digests")
        pay.pop("expected_evidence_digests", None)
        is_pub = _d.sval(pay, "action") == "publish"
        if is_pub:
            if (
                isinstance(ev, Mapping)
                and ev
                and (drift := _sr.check_expected_evidence_digests(self.contract, ev))
            ):
                return {"ok": False, "state": "drift", "problems": drift}
            pay.setdefault("caller", self._declared_caller())
        try:
            validated = CuratorCoherenceRequest.model_validate(pay)
        except ValidationError as err:
            if is_pub:
                prob = {"where": "coherence", "message": f"invalid request: {err}"}
                return {"ok": False, "state": "refused", "problems": [prob]}
            _cfg.abort(_SR.SCHEMA_OR_REGISTRY_DRIFT, f"coherence request invalid: {err}")
        return _cc_tool.curator_coherence_tool(self.runtime, validated)

    @_timed("curator_coherence_live_publish")
    def publish_coherence_live(
        self, staged_request: Mapping[str, Any], *, binding: ScratchCoherenceBinding | None = None
    ) -> tuple[_cp_m.CoherencePublicationOutcome, _d.Row]:
        eff = binding or (self._active_tx.staged_coherence_binding if self._active_tx else None)
        live_c, fail = (
            self._load_live_contract(),
            _cp_m.CoherencePublicationOutcome.VALIDATION_FAILED,
        )
        if eff is not None:
            mtree = capture_memory_tree(self.cfg.memory_root)
            if drift := _sr.validate_scratch_coherence_binding(
                live_c, eff, check_memory_tree=mtree, check_memory_evidence=True
            ):
                return fail, {"error": f"coherence binding drift: {'; '.join(drift)}"}
        cpath = str(self.cfg.contract_path)
        prep = self.curator_coherence({"action": "prepare", "contract_path": cpath})
        if not prep.get("ok") or not prep.get("preparedBindingDigest"):
            return fail, dict(prep)
        if eff is not None and (cerr := _sr.verify_live_coherence_candidates(prep, eff)):
            return fail, {"error": cerr}
        pay = {**dict(staged_request), "action": "publish", "contract_path": cpath}
        pay["expected_prepared_binding_digest"] = str(prep["preparedBindingDigest"])
        pay["caller"] = self._declared_caller()
        ev = dict(eff.evidence_digests) if eff is not None else None
        req = CuratorCoherenceRequest.model_validate(pay)
        pub = _ccp.publish_curator_coherence(live_c, req, expected_evidence_digests=ev)
        out = dict(pub.payload)
        if not out and (pub.error is not None or pub.problems):
            if pub.error is not None:
                out.update(error=str(pub.error), status=pub.error.status)
            if pub.problems:
                out["problems"] = [
                    p.model_dump(mode="json", exclude_none=True) for p in pub.problems
                ]
        return pub.outcome, out

    def _scratch_curator_coherence(self, request: Mapping[str, Any]) -> _d.Row:
        assert self.transaction is not None
        act, tx = _d.sval(request, "action"), self.transaction
        if act in {"prepare", "publish"}:
            self.require_leaf_writer_admission("curator_coherence")
        if act == "prepare":
            live = self._load_live_contract()
            rep, cands, bind = _sr.prepare_scratch_coherence(
                live, self.contract, self.cfg.memory_root
            )
            self._scratch_coherence_candidates, self._scratch_coherence_binding = cands, bind
            tx.staged_coherence_publish = tx.staged_coherence_binding = None
            return rep
        if act == "publish":
            cands, bind = self._scratch_coherence_candidates, self._scratch_coherence_binding
            rep, staged, bound = _sr.stage_scratch_coherence_publish(
                self.contract, cands, bind, request
            )
            if staged is not None and bound is not None:
                tx.staged_coherence_publish, tx.staged_coherence_binding = staged, bound
            return rep
        if act == "validate":
            bind = tx.staged_coherence_binding
            if tx.staged_coherence_publish is None or bind is None:
                return {"ok": False, "state": "refused", "closeoutReady": False}
            if drift := _sr.validate_scratch_coherence_binding(self.contract, bind):
                probs = [{"where": "binding", "message": m} for m in drift]
                return {"ok": False, "state": "refused", "closeoutReady": False, "problems": probs}
            return {"ok": True, "state": "valid", "closeoutReady": True}
        _cfg.abort(_SR.SCHEMA_OR_REGISTRY_DRIFT, f"unsupported scratch coherence action {act!r}")

    def _declared_caller(self) -> _d.Row:
        c = self._load_live_contract()
        if (ref := leaf_document_ref(c)) is None:
            _cfg.abort(
                _SR.SCHEMA_OR_REGISTRY_DRIFT, f"leaf doc for {c.leaf_id!r} not under {c.task_root}"
            )
        return {"role": "curator", "task_document_ref": {"repository": c.repo_name, "path": ref}}


def _restore_staged(tx: MemoryTransaction | None, pre_staged: dict[str, str] | None) -> None:
    if tx is not None and pre_staged is not None:
        tx.staged_open_questions.clear()
        tx.staged_open_questions.update(pre_staged)


def _refused_write(where: str, msg: str, *, vp: _cp_m.ValidationProblem | None = None) -> _d.Row:
    p = vp or _cp_m.ValidationProblem(
        code="write_refused", where_section="other", where_field=where, message=msg
    )
    d: _d.Row = {"ok": False, "state": "refused", "problems": [{"where": where, "message": msg}]}
    d["validationProblems"] = [p.model_dump(mode="json")]
    return d | {"writeManifest": _cp_m.WriteManifest().to_dict()}


def _record_citation_fix_effects(
    tx: MemoryTransaction, res: Mapping[str, Any], rel: tuple[str, ...] | None
) -> None:
    auth = _d.as_map(res.get("authoring"))
    wm = _d.as_map(auth.get("writeManifest"))
    rewritten = [str(p) for p in (res.get("rewrittenSidecars") or ())]
    paths = list(rewritten)
    paths += [str(p) for k in ("authoredCards", "createdSidecars") for p in (auth.get(k) or ())]
    paths += [str(p) for p in (*(wm.get("written") or ()), *(wm.get("removed") or ()))]
    paths += [f"{ONBOARDING_ROOT}/{d}" for d in (rel or ()) if _ro.is_overview(d)]
    tx.record_authorized_effects(paths=paths)


def _carried_invariants(
    memory_root: Path, paths: Sequence[str], carried_ids: set[str]
) -> list[str]:
    if not carried_ids:
        return []
    out: list[str] = []
    for raw in paths:
        if not (rel := str(raw).strip().lstrip("/")).endswith(".json"):
            continue
        doc = _d.read_json_dict(memory_root / rel)
        for sec in ("realizes", "proves"):
            for row in _d.as_maps(doc.get(sec)):
                if _d.sval(row, "id") in carried_ids and (iid := _d.sval(row, "invariant")):
                    out.append(iid)
    return out


def _record_handoff_write_effects(
    tx: MemoryTransaction, res: Mapping[str, Any], doc: object
) -> None:
    wm, dm = _d.as_map(res.get("writeManifest")), _d.as_map(doc)
    hr, recs = _d.as_maps(res.get("historyRows")), _d.as_maps(res.get("records"))
    ents = _d.as_maps(res.get("entries"))
    dh, de = _d.as_maps(dm.get("history")), _d.as_maps(dm.get("entries"))
    ps = [*(res.get("written") or ()), *(res.get("removed") or ())]
    ps += [*(wm.get("written") or ()), *(wm.get("removed") or ())]
    ps += [_d.sval(r, "history") for r in hr] + [_d.sval(r, "path") for r in recs]
    ps += [_d.sval(e, "sidecar") for e in ents]
    subjs = [
        *(_d.sval(r, "subject") for r in (*hr, *dh)),
        *(_d.sval(r, "id") for r in recs),
        *(str(s).strip() for s in (res.get("carriedHistorySubjects") or ()) if str(s).strip()),
    ]
    invs = [*(_d.sval(e, "invariant") for e in ents), *(_d.sval(e, "invariant_id") for e in de)]
    invs += [rid for r in recs if (rid := _d.sval(r, "id")).startswith("INV-")]
    invs += [s for s in subjs if s.startswith("INV-")]
    carried = {str(x).strip() for x in (res.get("carried") or ()) if str(x).strip()}
    invs += _carried_invariants(tx.active_memory_root, ps, carried)
    tx.record_authorized_effects(paths=ps, history_subjects=subjs, invariant_ids=invs)


def leaf_document_ref(contract: WorktreeContract) -> str | None:
    root, lid = contract.task_root, contract.leaf_id
    if not lid or not root.is_dir():
        return None
    troot = (contract.coordination_root / "tasks" / contract.repo_name).resolve()
    for cand in sorted(root.glob("*.json")):
        if _d.sval(_d.read_json_dict(cand), "id") == lid:
            return cand.resolve().relative_to(troot).as_posix()
    fb = root / f"{lid}.json"
    return fb.resolve().relative_to(troot).as_posix() if fb.is_file() else None


def _normalize_citation_fix(result: _d.Row, *, dry_run: bool) -> _d.Row:
    auth = _d.as_map(result.get("authoring"))

    def _m(*gs: Any) -> list[Any]:
        seen = {
            json.dumps(x, sort_keys=True, ensure_ascii=False): x
            for g in gs
            for x in (g if isinstance(g, list) else ())
        }
        return list(seen.values())

    d: _d.Row = {"ok": bool(result.get("ok", False)), "dryRun": dry_run, **result}
    d["rewrittenCount"] = len(result.get("rewrittenSidecars") or [])
    d["refused"] = _m(result.get("refused"), auth.get("refused"))
    d["unresolvedTargets"] = _m(result.get("unresolvedTargets"), auth.get("unresolvedTargets"))
    d["stale"] = list(result.get("stale") or [])
    d["unreadableSidecars"] = list(result.get("unreadableSidecars") or [])
    return d
