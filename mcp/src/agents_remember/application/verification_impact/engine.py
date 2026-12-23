"""Single shared formal dependency-impact engine over any :class:`FormalGraphView` pair.

Evaluates base and candidate snapshots separately across all 6 staleness/impact triggers with
iterative BFS along ``dependsOnClaims``, verifies ``FormalException`` bindings without promoting
exemptions to ``verified``, and reports every unreadable or missing input explicitly as
``incomplete``.
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from agents_remember.application.verification_impact._exceptions import eval_exception_binding
from agents_remember.application.verification_impact._normalize import normalize_path
from agents_remember.application.verification_impact._triggers import (
    ClaimEval,
    CodeBlobLookupError,
    CodeBlobResolver,
    ImpactInputs,
    eval_assumptions,
    eval_code_and_anchors,
    eval_guarantee,
    eval_package_sources_and_toolchain,
    is_live,
)
from agents_remember.errors import VerificationError
from agents_remember.memory_quality.verification.manifest import load_toolchain_manifest
from agents_remember.models.verification.graph import (
    FormalClaimImpact,
    FormalClaimStatus,
    FormalGraphView,
    FormalImpactReport,
    FormalIncompleteDiagnostic,
    FormalTriggerHit,
)
from agents_remember.models.verification.manifest import ToolchainManifest

__all__ = [
    "CodeBlobLookupError",
    "CodeBlobResolver",
    "FormalImpactOptions",
    "analyze_formal_impact",
    "analyze_formal_paths_impact",
]

_FORMAL_PROBLEM_PREFIXES: Final = (
    "knowledge/proof-packages/",
    "knowledge/formal-packages/",
    "knowledge/formal-claims/",
    "knowledge/formal-sources/",
    "knowledge/assumptions/",
    "knowledge/invariants/",
    "knowledge/families/",
    "onboarding/",
)


@dataclass(frozen=True)
class FormalImpactOptions:
    """Optional inputs and explicit failure hooks for :func:`analyze_formal_impact`."""

    manifest: ToolchainManifest | None = None
    candidate_code_blobs: CodeBlobResolver | None = None
    base_problem: str | None = None
    candidate_problem: str | None = None
    code_diff_problem: str | None = None
    scope_claim_ids: Collection[str] | None = None


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _load_manifest_or_problem(
    supplied: ToolchainManifest | None,
) -> tuple[ToolchainManifest | None, FormalIncompleteDiagnostic | None]:
    if supplied is not None:
        return supplied, None
    try:
        return load_toolchain_manifest(), None
    except VerificationError as error:
        return None, FormalIncompleteDiagnostic(input="toolchain_manifest", detail=error.detail)


def _snapshot_problems(
    label: str, view: FormalGraphView | None, explicit_problem: str | None
) -> list[FormalIncompleteDiagnostic]:
    diagnostics: list[FormalIncompleteDiagnostic] = []
    if explicit_problem:
        diagnostics.append(FormalIncompleteDiagnostic(input=label, detail=explicit_problem))
    if view is None:
        if not explicit_problem:
            diagnostics.append(
                FormalIncompleteDiagnostic(
                    input=label, detail=f"{label} formal graph snapshot is unavailable"
                )
            )
        return diagnostics
    for problem in view.problems():
        if not problem.input or problem.input.startswith(_FORMAL_PROBLEM_PREFIXES):
            diagnostics.append(
                FormalIncompleteDiagnostic(
                    input=f"{label}:{problem.input}" if problem.input else label,
                    detail=problem.detail,
                )
            )
    return diagnostics


def _collect_full_claims(
    views: tuple[FormalGraphView, ...],
) -> tuple[list[str], dict[str, set[str]]]:
    ids: set[str] = set()
    reverse_deps: dict[str, set[str]] = defaultdict(set)
    for view in views:
        for claim in view.all_claims():
            ids.add(claim.id)
            for dep_id in claim.depends_on_claims:
                reverse_deps[dep_id].add(claim.id)
    return sorted(ids), reverse_deps


def _collect_scoped_claims(
    views: tuple[FormalGraphView, ...],
    scope_claim_ids: Collection[str],
) -> tuple[list[str], dict[str, set[str]]]:
    ids = set(scope_claim_ids)
    reverse_deps: dict[str, set[str]] = defaultdict(set)
    queue: deque[str] = deque(sorted(ids))
    while queue:
        current = queue.popleft()
        for view in views:
            for downstream_id in view.downstream_claims((current,)):
                reverse_deps[current].add(downstream_id)
                if downstream_id not in ids:
                    ids.add(downstream_id)
                    queue.append(downstream_id)
    for cid in list(ids):
        for view in views:
            claim = view.claim(cid)
            if claim is not None:
                for dep_id in claim.depends_on_claims:
                    reverse_deps[dep_id].add(cid)
    return sorted(ids), reverse_deps


def _collect_claim_ids(
    base: FormalGraphView | None,
    candidate: FormalGraphView | None,
    scope_claim_ids: Collection[str] | None,
) -> tuple[list[str], dict[str, set[str]]]:
    views = tuple(view for view in (base, candidate) if view is not None)
    if scope_claim_ids is None:
        return _collect_full_claims(views)
    return _collect_scoped_claims(views, scope_claim_ids)


def _upstream_package_changed(ev: ClaimEval, ctx: ImpactInputs) -> str | None:
    base_c, cand_c = ev.base_claim, ev.cand_claim
    if ctx.base is None or ctx.candidate is None or base_c is None or cand_c is None:
        return None
    base_pkg = ctx.base.package(base_c.package_id)
    cand_pkg = ctx.candidate.package(cand_c.package_id)
    if base_pkg is None or cand_pkg is None:
        return None
    b_run, c_run = base_pkg.latest_run, cand_pkg.latest_run
    b_pair = None if b_run is None else (b_run.emittedBendttSha256, b_run.sourceClosureSha256)
    c_pair = None if c_run is None else (c_run.emittedBendttSha256, c_run.sourceClosureSha256)
    if b_pair == c_pair:
        return None
    return (
        f"upstream package {cand_pkg.id} emittedBendttSha256 or "
        "sourceClosureSha256 changed (conservative cascade)"
    )


def _upstream_changed_reason(ev: ClaimEval, ctx: ImpactInputs) -> str | None:
    base_c, cand_c = ev.base_claim, ev.cand_claim
    if base_c is not None and (cand_c is None or not is_live(cand_c.status)):
        return f"upstream claim {ev.claim_id} was removed or retired"
    if cand_c is None:
        return None
    if base_c is not None and base_c.declaration_digest != cand_c.declaration_digest:
        return f"upstream claim {ev.claim_id} declarationDigest changed"
    pkg_reason = _upstream_package_changed(ev, ctx)
    if pkg_reason is not None:
        return pkg_reason
    if ev.failed or ev.hard_stale or ev.incomplete or ev.triggers:
        return f"upstream claim {ev.claim_id} is affected or unverified"
    return None


def _downstream_rechecked_after_upstream(
    upstream: ClaimEval, downstream: ClaimEval, ctx: ImpactInputs
) -> bool:
    if (
        upstream.cand_claim is None
        or not is_live(upstream.cand_claim.status)
        or upstream.hard_stale
        or upstream.failed
        or upstream.incomplete
    ):
        return False
    down_c = downstream.cand_claim
    if down_c is None or ctx.candidate is None:
        return False
    down_pkg = ctx.candidate.package(down_c.package_id)
    up_pkg = ctx.candidate.package(upstream.cand_claim.package_id)
    if down_pkg is None or down_pkg.latest_run is None:
        return False
    base_down_pkg = (
        ctx.base.package(downstream.base_claim.package_id)
        if (ctx.base is not None and downstream.base_claim is not None)
        else None
    )
    if base_down_pkg is not None and base_down_pkg.latest_run == down_pkg.latest_run:
        return False
    if up_pkg is not None and up_pkg.latest_run is not None:
        up_at = _parse_iso(up_pkg.latest_run.executedAt)
        down_at = _parse_iso(down_pkg.latest_run.executedAt)
        if up_at is not None and down_at is not None and down_at < up_at:
            return False
    return True


def _flag_removed_dep_edges(evals: Mapping[str, ClaimEval], ctx: ImpactInputs) -> None:
    for cid, ev in evals.items():
        base_c, cand_c = ev.base_claim, ev.cand_claim
        if base_c is None or cand_c is None or not is_live(cand_c.status):
            continue
        for dep_id in sorted(set(base_c.depends_on_claims) - set(cand_c.depends_on_claims)):
            ev.triggers.append(
                FormalTriggerHit(
                    trigger="upstream_claim_changed",
                    subject=dep_id,
                    detail=f"dependency edge {cid} -> {dep_id} was removed between base and candidate",
                    upstreamPath=(dep_id, cid),
                )
            )
            ev.needs_replay = True
            if dep_id in evals and not _downstream_rechecked_after_upstream(evals[dep_id], ev, ctx):
                ev.hard_stale = True


def _propagate_upstream_bfs(
    evals: Mapping[str, ClaimEval],
    reverse_deps: Mapping[str, set[str]],
    ctx: ImpactInputs,
) -> None:
    """Iterative BFS along ``dependsOnClaims`` (union of base & candidate edges, zero recursion)."""

    _flag_removed_dep_edges(evals, ctx)
    queue: deque[tuple[str, str, str, tuple[str, ...]]] = deque()
    seen_pairs: set[tuple[str, str]] = set()
    for cid in sorted(evals):
        reason = _upstream_changed_reason(evals[cid], ctx)
        if reason is not None:
            queue.append((cid, cid, reason, (cid,)))

    while queue:
        current_id, origin_id, reason, path = queue.popleft()
        origin_eval = evals[origin_id]
        for downstream_id in sorted(reverse_deps.get(current_id, ())):
            pair = (origin_id, downstream_id)
            if downstream_id not in evals or downstream_id in path or pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            downstream_eval = evals[downstream_id]
            next_path = (*path, downstream_id)
            downstream_eval.triggers.append(
                FormalTriggerHit(
                    trigger="upstream_claim_changed",
                    subject=origin_id,
                    detail=f"{reason} (dependency chain: {' -> '.join(next_path)})",
                    upstreamPath=next_path,
                )
            )
            downstream_eval.needs_replay = True
            if not _downstream_rechecked_after_upstream(origin_eval, downstream_eval, ctx):
                downstream_eval.hard_stale = True
            queue.append((downstream_id, origin_id, reason, next_path))


def _finalize_claim(ev: ClaimEval) -> FormalClaimImpact:
    ref = ev.cand_claim or ev.base_claim
    assert ref is not None
    cand_live = ev.cand_claim is not None and is_live(ev.cand_claim.status)
    has_exception = cand_live and ev.cand_claim is not None and ev.cand_claim.exception is not None
    removed = ev.base_claim is not None and is_live(ev.base_claim.status) and not cand_live

    status: FormalClaimStatus
    needs_replay = ev.needs_replay
    if ev.incomplete:
        status = "incomplete"
    elif has_exception:
        status = "exception" if ev.exception_valid else "stale"
        if ev.exception_valid:
            needs_replay = False
    elif ev.failed:
        status = "failed"
    elif ev.hard_stale:
        status = "stale"
    elif removed:
        status = "stale" if ev.triggers else "verified"
        needs_replay = False
    else:
        status = "verified"

    return FormalClaimImpact(
        claimId=ev.claim_id,
        packageId=ref.package_id,
        targetId=ref.target_id,
        targetRevision=ref.target_revision,
        declarationName=ref.declaration_name,
        status=status,
        triggers=tuple(ev.triggers),
        hasException=has_exception,
        exceptionValid=ev.exception_valid if has_exception else False,
        exceptionReason=ev.exception_reason if has_exception else None,
        incompleteDiagnostics=tuple(ev.incomplete),
        inBase=ev.base_claim is not None,
        inCandidate=ev.cand_claim is not None,
        removedFromCandidate=removed,
        needsReplay=needs_replay,
    )


def _build_claim_evals(
    base: FormalGraphView | None,
    candidate: FormalGraphView | None,
    claim_ids: list[str],
) -> dict[str, ClaimEval]:
    evals: dict[str, ClaimEval] = {}
    for cid in claim_ids:
        base_c = None if base is None else base.claim(cid)
        cand_c = None if candidate is None else candidate.claim(cid)
        base_live = base_c is not None and is_live(base_c.status)
        cand_live = cand_c is not None and is_live(cand_c.status)
        if base_live or cand_live:
            evals[cid] = ClaimEval(claim_id=cid, base_claim=base_c, cand_claim=cand_c)
    return evals


def _is_affected_claim(item: FormalClaimImpact) -> bool:
    return bool(
        item.triggers
        or item.status in {"stale", "failed", "incomplete"}
        or item.needsReplay
        or item.removedFromCandidate
    )


def analyze_formal_impact(
    *,
    base: FormalGraphView | None,
    candidate: FormalGraphView | None,
    changed_code_paths: Collection[str] = (),
    options: FormalImpactOptions | None = None,
) -> FormalImpactReport:
    """Evaluate formal impact across base and candidate views over all 6 triggers."""

    opts = FormalImpactOptions() if options is None else options
    top_incomplete: list[FormalIncompleteDiagnostic] = []
    if opts.code_diff_problem:
        top_incomplete.append(
            FormalIncompleteDiagnostic(input="code_diff", detail=opts.code_diff_problem)
        )
    top_incomplete.extend(_snapshot_problems("K_B", base, opts.base_problem))
    top_incomplete.extend(_snapshot_problems("K_C", candidate, opts.candidate_problem))

    active_manifest, manifest_problem = _load_manifest_or_problem(opts.manifest)
    if manifest_problem is not None:
        top_incomplete.append(manifest_problem)

    changed = frozenset(normalize_path(p) for p in changed_code_paths if p)
    ctx = ImpactInputs(
        base=base,
        candidate=candidate,
        changed_paths=changed,
        manifest=active_manifest,
        code_blobs=opts.candidate_code_blobs,
    )

    claim_ids, reverse_deps = _collect_claim_ids(base, candidate, opts.scope_claim_ids)
    evals = _build_claim_evals(base, candidate, claim_ids)
    for ev in evals.values():
        eval_code_and_anchors(ev, ctx)
        eval_guarantee(ev, ctx)
        eval_assumptions(ev, ctx)
        eval_package_sources_and_toolchain(ev, ctx)

    _propagate_upstream_bfs(evals, reverse_deps, ctx)
    for ev in evals.values():
        eval_exception_binding(ev, ctx)

    results = tuple(_finalize_claim(evals[cid]) for cid in sorted(evals))
    all_incomplete = [
        *top_incomplete,
        *(diag for item in results for diag in item.incompleteDiagnostics),
    ]
    affected_claims = tuple(item.claimId for item in results if _is_affected_claim(item))
    affected_set = set(affected_claims)
    affected_packages = tuple(
        sorted(
            {
                item.packageId
                for item in results
                if item.claimId in affected_set and not item.removedFromCandidate
            }
        )
    )
    return FormalImpactReport(
        state="incomplete" if all_incomplete else "complete",
        manifestResolutionId=None if active_manifest is None else active_manifest.resolutionId,
        claims=results,
        affectedClaimIds=affected_claims,
        affectedPackageIds=affected_packages,
        incomplete=tuple(all_incomplete),
    )


def analyze_formal_paths_impact(
    view: FormalGraphView,
    changed_code_paths: Collection[str],
    *,
    manifest: ToolchainManifest | None = None,
    candidate_code_blobs: CodeBlobResolver | None = None,
) -> FormalImpactReport:
    """Narrow single-snapshot impact query over ``changed_code_paths`` without scanning all claims."""

    seed_claims = view.claims_for_code_paths(changed_code_paths)
    return analyze_formal_impact(
        base=view,
        candidate=view,
        changed_code_paths=changed_code_paths,
        options=FormalImpactOptions(
            manifest=manifest,
            candidate_code_blobs=candidate_code_blobs,
            scope_claim_ids=seed_claims,
        ),
    )
