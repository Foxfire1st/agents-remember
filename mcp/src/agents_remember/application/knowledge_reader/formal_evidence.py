"""Single shared server-side formal evidence builder (``GuaranteeFormalEvidence``).

Uses :class:`SqliteFormalGraphView` and at most one :class:`OpenedCodeTree` per call to compute
the exact 6-state formal evidence truth (``verified | stale | failed | unverified | exception |
incomplete``) shared identically by ``knowledge_read`` and Intent Reviewer. Strictly separate from
test checks (``PRF-*`` / ``without_proof``).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Collection
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal

from agents_remember.application.knowledge_currentness.observe import (
    CodeTree,
    OpenedCodeTree,
    open_code_tree,
)
from agents_remember.application.knowledge_reader._formal_evidence_builders import (
    ScopeFormalEvidence,
    aggregate_guarantee_evidence,
    build_claimless_package_evidence,
    build_exception_evidence,
    claim_reasons,
    claim_status,
    dedup_diagnostics,
    guess_guarantee_kind,
    package_evidence,
)
from agents_remember.application.verification_impact._triggers import is_live
from agents_remember.application.verification_impact.engine import (
    CodeBlobLookupError,
    CodeBlobResolver,
    FormalImpactOptions,
    analyze_formal_impact,
)
from agents_remember.application.verification_impact.sqlite_view import SqliteFormalGraphView
from agents_remember.errors import VerificationError
from agents_remember.memory.knowledge_index import KnowledgeIndex
from agents_remember.memory_quality.verification.manifest import load_toolchain_manifest
from agents_remember.models.verification.evidence import (
    FormalAssumptionEvidence,
    FormalClaimEvidence,
    FormalTargetKind,
    GuaranteeFormalEvidence,
)
from agents_remember.models.verification.graph import (
    FormalClaimImpact,
    FormalIncompleteDiagnostic,
    FormalPackageNode,
)
from agents_remember.models.verification.manifest import ToolchainManifest

if TYPE_CHECKING:
    from agents_remember.application.knowledge_reader.selection import ReaderSelection

__all__ = [
    "FormalEvidenceReader",
    "ScopeFormalEvidence",
]

_GLOBAL_FORMAL_PROBLEM_PREFIXES: Final = (
    "knowledge/proof-packages/",
    "knowledge/formal-packages/",
    "knowledge/formal-claims/",
    "knowledge/formal-sources/",
    "knowledge/assumptions/",
)
_RETIRED_ASSUMPTION_STATUSES: Final = frozenset({"retired", "withdrawn", "superseded"})
_DISPUTED_ASSUMPTION_STANCES: Final = frozenset({"disputed", "withdrawn", "superseded"})


class FormalEvidenceReader:
    """Single shared formal evidence evaluator backed by :class:`SqliteFormalGraphView`.

    Shares one graph view, one toolchain manifest load, one per-call claim evaluation memo, and at
    most one :class:`OpenedCodeTree` across all queries made on the instance.
    """

    def __init__(
        self,
        view: SqliteFormalGraphView,
        *,
        code_tree: CodeTree | None = None,
        opened_code: OpenedCodeTree | None = None,
        opened_code_provider: Callable[[], OpenedCodeTree] | None = None,
        manifest: ToolchainManifest | None = None,
    ) -> None:
        self._view = view
        self._code_tree = code_tree
        self._opened_code = opened_code
        self._opened_code_provider = opened_code_provider
        self._supplied_manifest = manifest
        self._manifest_loaded = False
        self._manifest: ToolchainManifest | None = None
        self._manifest_problem: FormalIncompleteDiagnostic | None = None
        self._claim_impacts: dict[str, FormalClaimImpact] = {}
        self._all_evaluated = False
        self._upstream_cache: dict[str, tuple[str, ...]] = {}
        self._downstream_cache: dict[str, tuple[str, ...]] = {}
        self._global_problems_cache: tuple[FormalIncompleteDiagnostic, ...] | None = None

    @classmethod
    def from_selection(
        cls,
        selection: ReaderSelection,
        *,
        manifest: ToolchainManifest | None = None,
    ) -> FormalEvidenceReader:
        """Build a reader reusing ``selection``'s index and single cached :class:`OpenedCodeTree`."""

        return cls(
            SqliteFormalGraphView.from_selection(selection),
            code_tree=selection.code_tree,
            opened_code_provider=selection.opened_code_tree,
            manifest=manifest,
        )

    @classmethod
    def from_git_tree(
        cls,
        index: KnowledgeIndex,
        memory_repository: Path,
        tree_id: str,
        *,
        code_tree: CodeTree | None = None,
    ) -> FormalEvidenceReader:
        """Build a reader over one pinned Git memory tree and code tree (Intent Reviewer)."""

        return cls(
            SqliteFormalGraphView.from_git_tree(index, memory_repository, tree_id),
            code_tree=code_tree,
        )

    def guarantee_evidence(
        self,
        target_id: str,
        target_kind: Literal["invariant", "family"] | None = None,
    ) -> GuaranteeFormalEvidence:
        """Compute ``GuaranteeFormalEvidence`` for one invariant or family."""

        node = self._view.guarantee(target_id)
        if target_kind is not None:
            kind: Literal["invariant", "family"] = target_kind
        elif node is not None:
            kind = node.kind
        else:
            kind = "family" if guess_guarantee_kind(target_id) == "family" else "invariant"
        return self._aggregate(target_id, kind, self._view.claims_for_targets((target_id,)))

    def assumption_evidence(self, assumption_id: str) -> GuaranteeFormalEvidence:
        """Compute ``GuaranteeFormalEvidence`` for one assumption (``ASM-*``)."""

        claim_ids = self._view.claims_for_assumptions((assumption_id,))
        return self._aggregate(
            assumption_id, "assumption", claim_ids, extra_assumption_ids=(assumption_id,)
        )

    def claim_evidence(self, claim_id: str) -> FormalClaimEvidence | None:
        """Compute full :class:`FormalClaimEvidence` for one formal claim (``FCL-*``)."""

        node = self._view.claim(claim_id)
        if node is None or not is_live(node.status):
            return None
        self._ensure_claims_evaluated((claim_id,))
        extra = self._target_problems(claim_id, "formal_claim")
        return self._build_claim_evidence(claim_id, include_package=True, extra_incomplete=extra)

    def claim_guarantee_evidence(self, claim_id: str) -> GuaranteeFormalEvidence | None:
        """Compute full :class:`GuaranteeFormalEvidence` centered on one claim (``FCL-*``)."""

        node = self._view.claim(claim_id)
        if node is None or not is_live(node.status):
            return None
        return self._aggregate(claim_id, "formal_claim", (claim_id,))

    def package_evidence(self, package_id: str) -> GuaranteeFormalEvidence | None:
        """Compute full :class:`GuaranteeFormalEvidence` centered on one proof package (``PPK-*``)."""

        pkg = self._view.package(package_id)
        if pkg is None or not is_live(pkg.status):
            return None
        claim_ids = self._view.claims_for_package(package_id)
        if claim_ids:
            return self._aggregate(
                package_id, "proof_package", claim_ids, extra_package_ids=(package_id,)
            )
        return self._claimless_package_evidence(pkg)

    def scope_evidence(
        self,
        *,
        scope_paths: Collection[str],
        target_ids: Collection[str],
        folder: str | None = None,
    ) -> ScopeFormalEvidence:
        """Prefilter affected claims and assumptions via SQLite indexes without full-repo reads."""

        claim_ids = self._scope_claim_ids(scope_paths, target_ids, folder)
        if claim_ids:
            self._ensure_claims_evaluated(claim_ids)
        global_probs = self._global_problems()
        claims = tuple(
            ev
            for cid in claim_ids
            if (
                ev := self._build_claim_evidence(
                    cid,
                    include_package=False,
                    extra_incomplete=self._target_problems(cid, "formal_claim"),
                )
            )
            is not None
        )
        assumptions, assumption_claims = self._scope_assumptions(
            claims, scope_paths, target_ids, folder
        )
        return ScopeFormalEvidence(
            claims=claims,
            assumptions=assumptions,
            assumption_claims=assumption_claims,
            incomplete=global_probs,
        )

    def all_guarantees_evidence(self) -> tuple[dict[str, GuaranteeFormalEvidence], bool]:
        """Compute ``GuaranteeFormalEvidence`` for every guarantee in one batched pass."""

        has_claims = self._view.has_formal_claims()
        global_probs = self._global_problems()
        claims_by_target: dict[str, list[str]] = {}
        if has_claims:
            self._ensure_all_claims_evaluated()
            for cid, impact in sorted(self._claim_impacts.items()):
                node = self._view.claim(cid)
                if node is not None and is_live(node.status):
                    claims_by_target.setdefault(impact.targetId, []).append(cid)

        guarantees: dict[str, GuaranteeFormalEvidence] = {}
        has_surface = bool(claims_by_target or global_probs)
        known_ids: set[str] = set()
        for gid, gkind in self._view.guarantee_ids():
            known_ids.add(gid)
            cids = tuple(claims_by_target.get(gid, ()))
            if not cids and not global_probs and not self._target_specific_problems(gid, gkind):
                guarantees[gid] = GuaranteeFormalEvidence(
                    targetId=gid,
                    targetKind=gkind,
                    status="unverified",
                    scopeState="none",
                    claimCount=0,
                    statusCounts={},
                )
                continue
            evidence = self._aggregate(gid, gkind, cids)
            guarantees[gid] = evidence
            if evidence.claimCount > 0 or evidence.incompleteDiagnostics:
                has_surface = True

        for target_id in sorted(set(claims_by_target) - known_ids):
            node = self._view.guarantee(target_id)
            kind: Literal["invariant", "family"] = (
                node.kind
                if node is not None
                else ("family" if guess_guarantee_kind(target_id) == "family" else "invariant")
            )
            guarantees[target_id] = self._aggregate(
                target_id, kind, tuple(claims_by_target[target_id])
            )
            has_surface = True

        return guarantees, has_surface

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _scope_claim_ids(
        self,
        scope_paths: Collection[str],
        target_ids: Collection[str],
        folder: str | None,
    ) -> tuple[str, ...]:
        claim_set: set[str] = set()
        if scope_paths:
            claim_set.update(self._view.claims_for_code_paths(scope_paths))
        if target_ids:
            claim_set.update(self._view.claims_for_targets(target_ids))
        if folder is not None and folder.strip():
            claim_set.update(self._view.claims_for_folder(folder))
        return tuple(sorted(claim_set))

    def _scope_assumptions(
        self,
        claims: tuple[FormalClaimEvidence, ...],
        scope_paths: Collection[str],
        target_ids: Collection[str],
        folder: str | None,
    ) -> tuple[tuple[FormalAssumptionEvidence, ...], dict[str, tuple[str, ...]]]:
        asm_set = set(
            self._view.assumptions_for_scope(scope_paths, target_ids=target_ids, folder=folder)
        )
        assumption_claims: dict[str, set[str]] = {}
        for item in claims:
            for asm_id in item.assumptions:
                asm_set.add(asm_id)
                assumption_claims.setdefault(asm_id, set()).add(item.claimId)
        assumptions: list[FormalAssumptionEvidence] = []
        for asm_id in sorted(asm_set):
            entry = self._assumption_item(asm_id)
            if entry is None:
                continue
            assumptions.append(entry)
            if asm_id not in assumption_claims:
                linked = self._view.claims_for_assumptions((asm_id,))
                if linked:
                    assumption_claims[asm_id] = set(linked)
        return tuple(assumptions), {
            aid: tuple(sorted(cids)) for aid, cids in assumption_claims.items()
        }

    def _load_manifest(self) -> tuple[ToolchainManifest | None, FormalIncompleteDiagnostic | None]:
        if self._manifest_loaded:
            return self._manifest, self._manifest_problem
        self._manifest_loaded = True
        if self._supplied_manifest is not None:
            self._manifest = self._supplied_manifest
            return self._manifest, None
        try:
            self._manifest = load_toolchain_manifest()
        except VerificationError as error:
            self._manifest_problem = FormalIncompleteDiagnostic(
                input="toolchain_manifest", detail=error.detail
            )
        return self._manifest, self._manifest_problem

    def _code_blob_resolver(self) -> CodeBlobResolver | None:
        if self._code_tree is None and self._opened_code is None:
            return None

        def _resolve(path: str) -> str | None:
            if self._opened_code is None:
                self._opened_code = (
                    self._opened_code_provider()
                    if self._opened_code_provider is not None
                    else open_code_tree(self._code_tree)
                )
            if self._opened_code.problem is not None:
                raise CodeBlobLookupError(self._opened_code.problem)
            return self._opened_code.files.get(path)

        return _resolve

    def _global_problems(self) -> tuple[FormalIncompleteDiagnostic, ...]:
        if self._global_problems_cache is not None:
            return self._global_problems_cache
        diags = [
            FormalIncompleteDiagnostic(input=prob.input or "formal_graph", detail=prob.detail)
            for prob in self._view.problems()
            if not prob.input or prob.input.startswith(_GLOBAL_FORMAL_PROBLEM_PREFIXES)
        ]
        self._global_problems_cache = dedup_diagnostics(diags)
        return self._global_problems_cache

    def _target_specific_problems(
        self, target_id: str, target_kind: FormalTargetKind
    ) -> tuple[FormalIncompleteDiagnostic, ...]:
        tokens = {target_id}
        if target_kind == "family":
            node = self._view.guarantee(target_id)
            if node is not None:
                tokens.update(node.members)
        diags = [
            FormalIncompleteDiagnostic(input=prob.input, detail=prob.detail)
            for prob in self._view.problems()
            if prob.input
            and not prob.input.startswith(_GLOBAL_FORMAL_PROBLEM_PREFIXES)
            and any(token in prob.input for token in tokens)
        ]
        return dedup_diagnostics(diags)

    def _target_problems(
        self, target_id: str, target_kind: FormalTargetKind
    ) -> tuple[FormalIncompleteDiagnostic, ...]:
        return dedup_diagnostics(
            (*self._global_problems(), *self._target_specific_problems(target_id, target_kind))
        )

    def _upstream_chain(self, claim_id: str) -> tuple[str, ...]:
        cached = self._upstream_cache.get(claim_id)
        if cached is not None:
            return cached
        visited: set[str] = set()
        queue: deque[str] = deque([claim_id])
        while queue:
            current = queue.popleft()
            node = self._view.claim(current)
            if node is None:
                continue
            for dep_id in node.depends_on_claims:
                if dep_id != claim_id and dep_id not in visited:
                    visited.add(dep_id)
                    queue.append(dep_id)
        result = tuple(sorted(visited))
        self._upstream_cache[claim_id] = result
        return result

    def _downstream_chain(self, claim_id: str) -> tuple[str, ...]:
        cached = self._downstream_cache.get(claim_id)
        if cached is not None:
            return cached
        visited: set[str] = set()
        queue: deque[str] = deque([claim_id])
        while queue:
            current = queue.popleft()
            for down_id in self._view.downstream_claims((current,)):
                if down_id != claim_id and down_id not in visited:
                    visited.add(down_id)
                    queue.append(down_id)
        result = tuple(sorted(visited))
        self._downstream_cache[claim_id] = result
        return result

    def _ensure_claims_evaluated(self, seed_ids: Collection[str]) -> None:
        if self._all_evaluated:
            return
        missing = [cid for cid in sorted(set(seed_ids)) if cid not in self._claim_impacts]
        if not missing:
            return
        expanded: set[str] = set(missing)
        for cid in missing:
            expanded.update(self._upstream_chain(cid))
        manifest, _ = self._load_manifest()
        report = analyze_formal_impact(
            base=self._view,
            candidate=self._view,
            changed_code_paths=(),
            options=FormalImpactOptions(
                manifest=manifest,
                candidate_code_blobs=self._code_blob_resolver(),
                scope_claim_ids=sorted(expanded),
            ),
        )
        for item in report.claims:
            self._claim_impacts[item.claimId] = item

    def _ensure_all_claims_evaluated(self) -> None:
        if self._all_evaluated:
            return
        manifest, _ = self._load_manifest()
        report = analyze_formal_impact(
            base=self._view,
            candidate=self._view,
            changed_code_paths=(),
            options=FormalImpactOptions(
                manifest=manifest,
                candidate_code_blobs=self._code_blob_resolver(),
                scope_claim_ids=None,
            ),
        )
        for item in report.claims:
            self._claim_impacts[item.claimId] = item
        self._all_evaluated = True

    def _assumption_item(self, assumption_id: str) -> FormalAssumptionEvidence | None:
        node = self._view.assumption(assumption_id)
        if node is None:
            return None
        disputed = (
            node.status in _RETIRED_ASSUMPTION_STATUSES
            or node.current_stance in _DISPUTED_ASSUMPTION_STANCES
        )
        return FormalAssumptionEvidence(
            id=node.id,
            revision=node.revision,
            status=node.status,
            proposition=node.proposition,
            stance=node.current_stance,
            disputed=disputed,
            reason=node.current_reason,
        )

    def _build_claim_evidence(
        self,
        claim_id: str,
        *,
        include_package: bool,
        extra_incomplete: tuple[FormalIncompleteDiagnostic, ...] = (),
    ) -> FormalClaimEvidence | None:
        node = self._view.claim(claim_id)
        impact = self._claim_impacts.get(claim_id)
        if node is None or not is_live(node.status) or impact is None:
            return None
        pkg = self._view.package(node.package_id)
        incomplete = dedup_diagnostics((*extra_incomplete, *impact.incompleteDiagnostics))
        source_paths = () if pkg is None else tuple(sorted(sf.path for sf in pkg.source_files))
        return FormalClaimEvidence(
            claimId=node.id,
            path=node.path,
            revision=node.revision,
            title=node.title,
            packageId=node.package_id,
            targetId=node.target_id,
            targetRevision=node.target_revision,
            declarationName=node.declaration_name,
            declarationDigest=node.declaration_digest,
            status=claim_status(impact, extra_incomplete),
            clauseSummary=node.clause_summary,
            uncoveredClauses=node.uncovered_clauses,
            codeScope=node.code_scope,
            assumptions=node.assumptions,
            upstreamClaimIds=self._upstream_chain(node.id),
            downstreamClaimIds=self._downstream_chain(node.id),
            triggers=impact.triggers,
            reasons=claim_reasons(impact, pkg, extra_incomplete),
            hasException=impact.hasException,
            exceptionValid=impact.exceptionValid,
            exception=build_exception_evidence(node, impact),
            incompleteDiagnostics=incomplete,
            sourcePaths=source_paths,
            package=package_evidence(pkg) if (include_package and pkg is not None) else None,
        )

    def _aggregate(
        self,
        target_id: str,
        target_kind: FormalTargetKind,
        claim_ids: Collection[str],
        *,
        extra_assumption_ids: Collection[str] = (),
        extra_package_ids: Collection[str] = (),
    ) -> GuaranteeFormalEvidence:
        ordered_cids = tuple(sorted(set(claim_ids)))
        if ordered_cids:
            self._ensure_claims_evaluated(ordered_cids)
        target_probs = self._target_problems(target_id, target_kind)
        claims = tuple(
            ev
            for cid in ordered_cids
            if (
                ev := self._build_claim_evidence(
                    cid,
                    include_package=False,
                    extra_incomplete=dedup_diagnostics(
                        (*target_probs, *self._target_specific_problems(cid, "formal_claim"))
                    ),
                )
            )
            is not None
        )
        pkg_ids = sorted({*(item.packageId for item in claims), *extra_package_ids})
        packages = tuple(
            package_evidence(pkg) for pid in pkg_ids if (pkg := self._view.package(pid)) is not None
        )
        asm_ids = set(extra_assumption_ids)
        for item in claims:
            asm_ids.update(item.assumptions)
        assumptions = tuple(
            entry for aid in sorted(asm_ids) if (entry := self._assumption_item(aid)) is not None
        )
        return aggregate_guarantee_evidence(
            (target_id, target_kind),
            claims,
            target_probs=target_probs,
            packages=packages,
            assumptions=assumptions,
        )

    def _claimless_package_evidence(self, pkg: FormalPackageNode) -> GuaranteeFormalEvidence:
        manifest, manifest_problem = self._load_manifest()
        diags = list(self._target_problems(pkg.id, "proof_package"))
        if manifest_problem is not None:
            diags.append(manifest_problem)
        return build_claimless_package_evidence(
            pkg,
            source_sha_lookup=self._view.formal_source_sha256,
            manifest=manifest,
            base_diagnostics=diags,
        )
