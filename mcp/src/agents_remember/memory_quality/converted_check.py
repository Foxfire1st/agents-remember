"""Validate converted knowledge and report reference currentness and landing changes.

Refusing validator violations are findings. A code or test reference anchor that does not hold at the
exact paired code tree is one of them (MIK-R198 rule 5): the whole-tree quality run refuses it and
names the sidecar, field and target, so stale references are no longer report-only here. Landing
changes stay report-only. The comparison base is supplied by the converted-base cache."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

from agents_remember.memory_quality.dependent_flags import (
    DependentFlagInputs,
    DependentFlagScope,
    collect_dependent_report_only_findings,
)
from agents_remember.memory_quality.knowledge_validator.shared_parses import CallParsePool
from agents_remember.memory_quality.knowledge_validator.trees import (
    CodeDirectory,
    KnowledgeTree,
    KnowledgeTreeReadError,
    knowledge_tree_from_directory,
    knowledge_tree_from_git,
)
from agents_remember.memory_quality.knowledge_validator.validator import validate_tree
from agents_remember.memory_quality.landing_report import (
    CheckLandingScope,
    LandingBasePort,
    landing_report_for_check,
)
from agents_remember.memory_quality.reference_anchors import census as reference_census
from agents_remember.memory_quality.reference_state import STALE_REFERENCE_CHECK
from agents_remember.memory_quality.source_files import QualitySourceFiles

CONVERTED_KNOWLEDGE_CHECK: Final = "knowledge.converted"
CONVERTED_BASE_RULE: Final = "R24.7-converted-base"
#: The validator rule whose refusals classify anchors against the comparison
#: base (L44-C1-09): withheld, never refused, when the base cannot be built.
_BASE_DEPENDENT_RULE: Final = "R22.6-anchor-path"
KnowledgeBasePort = Callable[[Path, KnowledgeTree], tuple[tuple[KnowledgeTree, ...], str | None]]
"""``(memory root, candidate) -> (K_B as the candidate is compared with it -- during a merge both
parents, ``HEAD`` first -- or why it cannot be built)``. This layer cannot reach the converted-base
cache; the application binds it."""
# The checks that read the legacy card format; the names are the checks' own CHECK_NAME values.


def _committed_base(memory_root: Path) -> tuple[KnowledgeTree, ...]:
    """K_B for a working-tree run: the memory repository's converted ``HEAD``, when it has one.

    Anchors carried from it unchanged are only reported when their path is gone (MIK-R22 rule 6);
    without it every anchor is checked as if newly added.
    """

    try:
        base = knowledge_tree_from_git(memory_root, "HEAD", label="memory HEAD")
    except (KnowledgeTreeReadError, ValueError, OSError):
        return ()
    return (base,) if base.converted else ()


def _comparison_bases(
    memory_root: Path, tree: KnowledgeTree, base: KnowledgeBasePort | None
) -> tuple[tuple[KnowledgeTree, ...], str | None]:
    """The validator's bases and, when the converted base cannot be built, why."""

    if base is None:
        return _committed_base(memory_root), None
    found, problem = base(memory_root, tree)
    return tuple(one for one in found if one.converted), problem


def _unbuildable_base(problem: str) -> dict[str, Any]:
    """A base that cannot be built is a finding by name, never a comparison against nothing."""

    return {
        "check": CONVERTED_KNOWLEDGE_CHECK,
        "path": "knowledge/layout.json",
        "field": "",
        "rule": CONVERTED_BASE_RULE,
        "message": problem,
        "reportOnly": False,
    }


def converted_knowledge_check(  # noqa: PLR0913 -- optional scopes ride the existing public check signature
    memory_root: Path,
    code_root: Path | QualitySourceFiles,
    *,
    base: KnowledgeBasePort | None = None,
    landing_base: LandingBasePort | None = None,
    include_landing: bool = True,
    dependent_scope: DependentFlagScope | None = None,
    shared_parses: CallParsePool | None = None,
) -> dict[str, Any]:
    """Validate the converted tree and report its stale references (report-only).

    When the comparison base cannot be built, carried-vs-new classification is
    unknown, so the base-dependent anchor-path refusals are withheld instead
    of being decided against an invented empty base (L44-C1-09): the named
    unbuildable-base refusal is recorded, every independently measurable
    reference state keeps being reported, and no new/carried refusal fires.

    The landing report compares against the bound leaf base when one is
    supplied (MIK-R120 rule 1), else against the same comparison base.
    ``include_landing=False`` skips the landing report for callers that
    surface only validator and stale-reference state (the drift summary).
    """

    pool = shared_parses if shared_parses is not None else CallParsePool()
    tree = knowledge_tree_from_directory(memory_root)
    candidate_parsed = pool.parsed_tree(tree)
    pool.record_working_candidate(memory_root, tree, candidate_parsed)
    bases, problem = _comparison_bases(memory_root, tree, base)
    code = (
        CodeDirectory(label=code_root.as_posix(), root=code_root)
        if isinstance(code_root, Path)
        else code_root
    )
    code_root = code_root if isinstance(code_root, Path) else code_root.root
    report = validate_tree(
        tree, bases=bases, code=code, conversion_debt=not bases, shared_parses=pool
    )
    findings = [_unbuildable_base(problem)] if problem is not None else []
    refused = [violation.to_document() for violation in report.refusals]
    if problem is not None:
        refused = [document for document in refused if document.get("rule") != _BASE_DEPENDENT_RULE]
    findings += [{"check": CONVERTED_KNOWLEDGE_CHECK, **document} for document in refused]
    report_only = [
        {"check": CONVERTED_KNOWLEDGE_CHECK, **violation.to_document()}
        for violation in report.reports
    ]
    observed = pool.observations_for(tree, candidate_parsed.sidecars, code)
    census = reference_census(
        tree,
        code,
        memory=memory_root.as_posix(),
        parsed=candidate_parsed,
        observed=observed,
    )
    debt = census["debtCount"]
    reference_states = {"current": census["currentCount"], "stale": debt}
    drift_rows = [
        {
            "check": STALE_REFERENCE_CHECK,
            "path": item["sidecar"],
            "field": item["field"],
            "target": item["path"],
            "state": "stale",
            "detail": item["state"],
            "repair": item["repair"],
            "message": f"{item['path']} is {item['state']}: {item['reason']}",
        }
        for item in census["targets"]
        if item["state"] != "current"
    ]
    landing_counts: dict[str, Any] = {
        "cutCardCount": 0,
        "cutCards": [],
        "addedFileCount": 0,
        "addedFileBytes": 0,
        "addedFiles": [],
    }
    if include_landing:
        resolved_leaf_base = landing_base(tree) if landing_base is not None else None
        landing = landing_report_for_check(
            CheckLandingScope(
                memory_root=memory_root,
                candidate=tree,
                bases=bases,
                base_problem=problem,
                code_root=code_root,
                leaf_base=resolved_leaf_base,
            )
        )
        report_only.extend(landing["reportOnlyFindings"])
        base_memory_tree = (
            resolved_leaf_base.cards
            if resolved_leaf_base is not None and resolved_leaf_base.cards is not None
            else (bases[0] if bases else None)
        )
        base_parsed = None if base_memory_tree is None else pool.parsed_tree(base_memory_tree)
        report_only.extend(
            collect_dependent_report_only_findings(
                DependentFlagInputs(
                    memory_root=memory_root,
                    candidate_tree=tree,
                    code_root=code_root,
                    code=code,
                    base_tree=base_memory_tree,
                    scope=dependent_scope,
                    parsed_candidate=candidate_parsed,
                    parsed_base=base_parsed,
                )
            )
        )
        landing_counts = {
            "cutCardCount": landing["cutCardCount"],
            "cutCards": landing["cutCards"],
            "addedFileCount": landing["addedFileCount"],
            "addedFileBytes": landing["addedFileBytes"],
            "addedFiles": landing["addedFiles"],
        }
    return {
        "ok": not findings,
        "check": CONVERTED_KNOWLEDGE_CHECK,
        "status": "converted",
        "findingCount": len(findings),
        "findings": findings,
        "reportOnlyFindings": report_only,
        "referenceStates": reference_states,
        "referenceStateDetail": census["states"],
        "referenceRepairs": census["repairs"],
        "referenceDriftRows": drift_rows,
        "referenceDenominator": census["denominator"],
        "referenceDebtCount": debt,
        "sidecarCount": census["sidecarCount"],
        "unreadableSidecars": census["unreadableSidecars"],
        **(
            {
                "sourceFiles": code.report(),
                "referenceSourceNotes": [
                    {
                        "path": item["sidecar"],
                        "field": item["field"],
                        "target": item["path"],
                        "reason": reason,
                    }
                    for item in census["targets"]
                    if (reason := code.source_note(item["path"])) is not None
                ],
            }
            if isinstance(code, QualitySourceFiles)
            else {}
        ),
        **landing_counts,
    }
