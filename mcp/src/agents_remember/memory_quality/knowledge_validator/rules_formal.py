"""Authoritative offline validator rules for formal proof packages and formal claims.

Validates every cross-file and byte-integrity contract for ``ProofPackageRecord`` (``PPK-*``)
and ``FormalClaimRecord`` (``FCL-*``) over the candidate ``KnowledgeTree`` without invoking any
external theorem prover:

* **Package sources:** ``entrypoint`` and every ``sourceFiles`` path stay strictly beneath
  ``knowledge/formal-sources/`` (no traversal or absolute paths), ``entrypoint`` appears in
  ``sourceFiles``, every declared source file exists in ``KnowledgeTree.files``, and its exact
  SHA-256 byte digest matches ``sourceFiles[i].sha256``.
* **Claim targets:** ``packageId`` resolves to a ``ProofPackageRecord``, ``covers.targetId``
  resolves to an ``InvariantRecord`` or ``FamilyRecord``, every ``assumptions`` ID resolves to an
  ``AssumptionRecord``, and every ``dependsOnClaims`` ID resolves to another ``FormalClaimRecord``.
* **Claim dependency acyclicity:** the ``dependsOnClaims`` directed graph contains no cycles.
* **Unique live declarations:** live (non-retired) ``FormalClaimRecord`` records targeting one
  package never claim the same ``declarationName``.
* **Offline declaration digest consistency:** whenever a live claim's package carries
  ``latestRun``, ``declarationName`` appears in ``latestRun.checkedDeclarations`` with the exact
  same ``declarationDigest``.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator

from agents_remember.memory_quality.knowledge_validator.registry import (
    Finding,
    ValidationContext,
    ValidationRule,
    register_rule,
)
from agents_remember.models.knowledge_files.formal import (
    formal_bytes_sha256,
    validate_formal_source_path,
)
from agents_remember.models.knowledge_files.records import (
    AssumptionRecord,
    FamilyRecord,
    FormalClaimRecord,
    InvariantRecord,
    ProofPackageRecord,
)


def _packages_by_id(context: ValidationContext) -> dict[str, tuple[str, ProofPackageRecord]]:
    return {
        rf.record.id: (rf.path, rf.record)
        for rf in context.parsed.records
        if isinstance(rf.record, ProofPackageRecord)
    }


def _claims_by_id(context: ValidationContext) -> dict[str, tuple[str, FormalClaimRecord]]:
    return {
        rf.record.id: (rf.path, rf.record)
        for rf in context.parsed.records
        if isinstance(rf.record, FormalClaimRecord)
    }


def _is_live_claim(record: FormalClaimRecord) -> bool:
    return record.status != "retired"


def check_formal_packages(context: ValidationContext) -> Iterator[Finding]:
    """Validate package source path confinement, entrypoint inclusion, existence, and byte hashes."""

    for path, package in sorted(_packages_by_id(context).values(), key=lambda item: item[0]):
        try:
            validate_formal_source_path(package.entrypoint)
        except ValueError as exc:
            yield Finding(path, "entrypoint", str(exc))

        source_paths = {entry.path for entry in package.sourceFiles}
        if package.entrypoint not in source_paths:
            yield Finding(
                path,
                "entrypoint",
                f"proof package {package.id} entrypoint {package.entrypoint!r} is not listed in sourceFiles",
            )

        for idx, entry in enumerate(package.sourceFiles):
            try:
                validate_formal_source_path(entry.path)
            except ValueError as exc:
                yield Finding(path, f"sourceFiles.{idx}.path", str(exc))
                continue
            raw = context.candidate.get(entry.path)
            if raw is None:
                yield Finding(
                    path,
                    f"sourceFiles.{idx}.path",
                    f"proof package {package.id} source file {entry.path!r} is missing from the memory tree",
                )
                continue
            actual = formal_bytes_sha256(raw)
            if actual != entry.sha256:
                yield Finding(
                    path,
                    f"sourceFiles.{idx}.sha256",
                    f"proof package {package.id} source file {entry.path!r} SHA-256 mismatch: "
                    f"recorded {entry.sha256}, actual {actual}",
                )


def _claim_dependency_findings(
    path: str,
    claim: FormalClaimRecord,
    known_claims: set[str],
    unparsed: frozenset[str],
) -> Iterator[Finding]:
    for idx, dep_id in enumerate(claim.dependsOnClaims):
        if dep_id == claim.id:
            yield Finding(
                path,
                f"dependsOnClaims.{idx}",
                f"formal claim {claim.id} must not depend on itself",
            )
        elif dep_id not in known_claims and dep_id not in unparsed:
            yield Finding(
                path,
                f"dependsOnClaims.{idx}",
                f"formal claim {claim.id} depends on missing formal claim {dep_id}",
            )


def _claim_target_findings(
    path: str,
    claim: FormalClaimRecord,
    known: tuple[set[str], set[str], set[str], set[str]],
    unparsed: frozenset[str],
) -> Iterator[Finding]:
    packages, guarantees, assumptions, claims = known
    if claim.packageId not in packages and claim.packageId not in unparsed:
        yield Finding(
            path,
            "packageId",
            f"formal claim {claim.id} references missing proof package {claim.packageId}",
        )
    target_id = claim.covers.targetId
    if target_id not in guarantees and target_id not in unparsed:
        yield Finding(
            path,
            "covers.targetId",
            f"formal claim {claim.id} covers missing invariant or family {target_id}",
        )
    for idx, asm_id in enumerate(claim.assumptions):
        if asm_id not in assumptions and asm_id not in unparsed:
            yield Finding(
                path,
                f"assumptions.{idx}",
                f"formal claim {claim.id} references missing assumption {asm_id}",
            )
    yield from _claim_dependency_findings(path, claim, claims, unparsed)


def check_formal_claim_targets(context: ValidationContext) -> Iterator[Finding]:
    """Validate that every package, guarantee, assumption, and claim dependency target resolves."""

    packages = set(_packages_by_id(context))
    claims_map = _claims_by_id(context)
    guarantees = {
        rf.record.id
        for rf in context.parsed.records
        if isinstance(rf.record, InvariantRecord | FamilyRecord)
    }
    assumptions = {
        rf.record.id for rf in context.parsed.records if isinstance(rf.record, AssumptionRecord)
    }
    known = (packages, guarantees, assumptions, set(claims_map))
    unparsed = context.parsed.unparsed_record_ids

    for path, claim in sorted(claims_map.values(), key=lambda item: item[0]):
        yield from _claim_target_findings(path, claim, known, unparsed)


def _canonical_cycle(nodes: list[str]) -> tuple[str, ...]:
    min_idx = min(range(len(nodes)), key=nodes.__getitem__)
    rotated = nodes[min_idx:] + nodes[:min_idx]
    return (*rotated, rotated[0])


def check_formal_claim_cycles(context: ValidationContext) -> Iterator[Finding]:
    """Refuse any cycle in the ``dependsOnClaims`` directed graph."""

    claims = _claims_by_id(context)
    adjacency: dict[str, tuple[str, ...]] = {
        cid: tuple(dep for dep in claim.dependsOnClaims if dep in claims)
        for cid, (_path, claim) in claims.items()
    }
    # 0 = unvisited, 1 = on active DFS stack, 2 = completely explored.
    color: dict[str, int] = {cid: 0 for cid in adjacency}
    stack: list[str] = []
    seen_cycles: set[tuple[str, ...]] = set()
    reported: list[tuple[str, tuple[str, ...]]] = []

    def visit(node: str) -> None:
        color[node] = 1
        stack.append(node)
        for nxt in adjacency[node]:
            if color[nxt] == 1:
                cycle = _canonical_cycle(stack[stack.index(nxt) :])
                if cycle not in seen_cycles:
                    seen_cycles.add(cycle)
                    reported.append((cycle[0], cycle))
            elif color[nxt] == 0:
                visit(nxt)
        stack.pop()
        color[node] = 2

    for cid in sorted(adjacency):
        if color[cid] == 0:
            visit(cid)

    for anchor_id, cycle in sorted(reported):
        yield Finding(
            claims[anchor_id][0],
            "dependsOnClaims",
            f"cyclic formal claim dependency detected: {' -> '.join(cycle)}",
        )


def check_formal_unique_declarations(context: ValidationContext) -> Iterator[Finding]:
    """Require unique ``declarationName`` per ``packageId`` across live formal claims."""

    by_decl: dict[tuple[str, str], list[tuple[str, FormalClaimRecord]]] = defaultdict(list)
    for path, claim in _claims_by_id(context).values():
        if _is_live_claim(claim):
            by_decl[(claim.packageId, claim.declarationName)].append((path, claim))

    for (package_id, decl_name), holders in sorted(by_decl.items()):
        if len(holders) < 2:
            continue
        ordered = sorted(holders, key=lambda item: (item[1].id, item[0]))
        names = ", ".join(f"{claim.id} ({path})" for path, claim in ordered)
        yield Finding(
            ordered[0][0],
            "declarationName",
            f"duplicate live formal claim declarationName {decl_name!r} in package {package_id}: {names}",
        )


def check_formal_declaration_digests(context: ValidationContext) -> Iterator[Finding]:
    """Verify every live claim's declaration digest matches ``PPK-.latestRun.checkedDeclarations``."""

    packages = _packages_by_id(context)
    claims = _claims_by_id(context)
    for path, claim in sorted(claims.values(), key=lambda item: item[0]):
        if not _is_live_claim(claim):
            continue
        pkg_entry = packages.get(claim.packageId)
        if pkg_entry is None:
            continue
        _pkg_path, package = pkg_entry
        if package.latestRun is None:
            continue
        checked = {decl.name: decl for decl in package.latestRun.checkedDeclarations}
        recorded = checked.get(claim.declarationName)
        if recorded is None:
            yield Finding(
                path,
                "declarationName",
                f"formal claim {claim.id} names declaration {claim.declarationName!r}, which is "
                f"absent from {package.id}.latestRun.checkedDeclarations",
            )
        elif recorded.declarationDigest != claim.declarationDigest:
            yield Finding(
                path,
                "declarationDigest",
                f"formal claim {claim.id} declarationDigest {claim.declarationDigest} disagrees "
                f"with {package.id}.latestRun.checkedDeclarations[{claim.declarationName!r}] "
                f"({recorded.declarationDigest})",
            )


FORMAL_RULES = (
    ValidationRule(
        "FV2.1-package-sources",
        "FV3-R02",
        "proof package sources stay under knowledge/formal-sources/ and match tree bytes",
        check_formal_packages,
    ),
    ValidationRule(
        "FV2.2-claim-targets",
        "FV3-R02",
        "formal claim package, guarantee, assumption, and dependency targets exist",
        check_formal_claim_targets,
    ),
    ValidationRule(
        "FV2.3-claim-cycles",
        "FV3-R02",
        "formal claim dependsOnClaims graph is acyclic",
        check_formal_claim_cycles,
    ),
    ValidationRule(
        "FV2.4-unique-declaration",
        "FV3-R02",
        "live formal claims declare unique declarationName values per proof package",
        check_formal_unique_declarations,
    ),
    ValidationRule(
        "FV2.5-declaration-digest",
        "FV3-R02",
        "live formal claim declarationDigest matches package latestRun.checkedDeclarations",
        check_formal_declaration_digests,
    ),
)

for _rule in FORMAL_RULES:
    register_rule(_rule)
