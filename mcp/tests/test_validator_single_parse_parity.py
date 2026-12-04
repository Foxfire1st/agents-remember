"""Golden parity and single-parse bounds for ``validate_tree`` and ``knowledge_integrity_check``."""

from __future__ import annotations

import dataclasses
import functools
import json
from pathlib import Path
from typing import Any

import pytest
from agents_remember.application.knowledge_routes_report import routes_report
from agents_remember.mcp.tools import knowledge as knowledge_tool
from agents_remember.memory_quality.knowledge_validator import (
    CallParsePool,
    CodePathSet,
    KnowledgeTree,
    ValidationContext,
    ValidationReport,
    Violation,
    context_builder,
    family_routes,
    registered_rules,
    rules_routes,
    validate_tree,
)
from agents_remember.memory_quality.knowledge_validator import parsed as parsed_mod
from agents_remember.memory_quality.knowledge_validator import shared_parses as shared_parses_mod
from agents_remember.memory_quality.knowledge_validator.trees import KnowledgeTreeReadError
from agents_remember.memory_quality.knowledge_validator.validator import (
    LeafCommit,
    _reports_at_route,
)
from agents_remember.models.knowledge_files import history as hist_mod
from agents_remember.models.knowledge_files import history_path
from agents_remember.models.knowledge_files.canonical import canonical_text
from agents_remember.models.knowledge_files.history import empty_history, frozen_history_violation
from knowledge_validator_test_support import (
    DIRECT_LANDING,
    DIRECT_LANDING_CARD,
    DIRECT_LANDING_SIDECAR,
    FAMILY,
    INTEGRATE,
    INTEGRATE_CARD,
    INTEGRATE_SIDECAR,
    INVARIANT,
    ROUTE_CARD,
    code,
    edit_json,
    encode,
    fixture_tree_files,
    invariant_path,
    tree,
)
from knowledge_writer_test_support import commit_all, git

_DECISION = "knowledge/decisions/DEC-D12RTE-local-family-routes.json"
_SOURCE_PATH = "mcp/src/agents_remember/models/knowledge/source.py"
_SOURCE_SIDECAR = f"onboarding/{_SOURCE_PATH}.json"


def test_validation_context_has_no_cached_property_is_frozen_and_supports_bare_construction() -> (
    None
):
    for name, value in ValidationContext.__dict__.items():
        assert not isinstance(value, functools.cached_property), (
            f"ValidationContext.{name} must not use cached_property"
        )
    files = fixture_tree_files()
    mem = tree(files)
    bare = ValidationContext(candidate=mem, parsed=parsed_mod.parse_tree(mem))
    with pytest.raises(dataclasses.FrozenInstanceError):
        bare.leaf_publication = True  # type: ignore[misc]
    assert bare.migration is not None
    assert bare.route_families
    assert bare.record_ids
    assert bare.base_anchors is not None


def test_validate_tree_parse_count_bounds_on_clean_and_dirty_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_files = fixture_tree_files()
    base = tree(base_files, label="base")
    cand = tree(dict(base_files), label="cand")

    counts = {
        "parse_tree": 0,
        "lenient": 0,
        "read_censuses": 0,
        "base_families": 0,
        "route_state": 0,
    }
    real_parse_tree = parsed_mod.parse_tree
    real_lenient = parsed_mod.parse_sidecars_leniently
    real_censuses = context_builder.read_censuses
    real_base_fams = context_builder._base_families
    real_route_state = family_routes.family_route_state

    def _spy_parse(t: KnowledgeTree, **kwargs: Any) -> Any:
        counts["parse_tree"] += 1
        return real_parse_tree(t, **kwargs)

    def _spy_lenient(t: KnowledgeTree) -> Any:
        counts["lenient"] += 1
        return real_lenient(t)

    def _spy_censuses(files: Any) -> Any:
        counts["read_censuses"] += 1
        return real_censuses(files)

    def _spy_base_fams(bases: Any) -> Any:
        counts["base_families"] += 1
        return real_base_fams(bases)

    def _spy_route_state(*args: Any, **kwargs: Any) -> Any:
        counts["route_state"] += 1
        return real_route_state(*args, **kwargs)

    monkeypatch.setattr(shared_parses_mod, "parse_tree", _spy_parse)
    monkeypatch.setattr(shared_parses_mod, "parse_sidecars_leniently", _spy_lenient)
    monkeypatch.setattr(context_builder, "read_censuses", _spy_censuses)
    monkeypatch.setattr(context_builder, "_base_families", _spy_base_fams)
    monkeypatch.setattr(family_routes, "family_route_state", _spy_route_state)
    monkeypatch.setattr(rules_routes, "_base_families", _spy_base_fams)

    # Clean candidate: 1 candidate parse, 0 base full parses, 0 base lenient parses, 1 census read.
    clean_report = validate_tree(cand, bases=[base], code=code())
    assert clean_report.ok
    assert counts["parse_tree"] == 1
    assert counts["lenient"] == 0
    assert counts["read_censuses"] == 1
    assert counts["base_families"] == 0
    assert counts["route_state"] == 1

    # Dirty candidate hitting every base-dependent rule simultaneously: at most 1 parse/lenient per base.
    dirty_files = dict(base_files)
    # 1. Absent anchor path + unresolved target
    dirty_files = edit_json(
        dirty_files,
        DIRECT_LANDING_SIDECAR,
        lambda doc: doc["references"]["1"]["targets"].append(
            {"kind": "unresolved", "text": "missing ref"}
        ),
    )
    # 2. Missing markdown beside file sidecar
    del dirty_files[INTEGRATE_CARD]
    # 3. Legacy-unassessed live invariant + absent link target on a decision record
    dirty_files = edit_json(
        dirty_files,
        INVARIANT,
        lambda doc: doc.update({"admission": "legacy-unassessed"}),
    )
    dirty_files = edit_json(
        dirty_files,
        _DECISION,
        lambda doc: doc["links"].append({"relation": "constrains", "target": "route:no/such/dir"}),
    )
    # 4. Absent family route directory
    dirty_files = edit_json(
        dirty_files,
        FAMILY,
        lambda doc: doc["routes"].append("no/such/route"),
    )
    dirty_code = CodePathSet(
        label="reduced",
        paths=frozenset(
            p for p in code().paths if p != "mcp/src/agents_remember/worktrees/direct_landing.py"
        ),
        contents=dict(code().contents or {}),
    )

    counts = {k: 0 for k in counts}
    dirty_report = validate_tree(tree(dirty_files, label="dirty"), bases=[base], code=dirty_code)
    assert any(v.rule == "R22.6-link-target-path" for v in dirty_report.violations)
    assert counts["parse_tree"] == 2  # 1 candidate + 1 base (not 4!)
    assert counts["lenient"] == 1  # 1 base lenient (not 2-4!)
    assert counts["read_censuses"] == 1
    assert counts["base_families"] == 1  # 1 scan (not 3!)


def test_mislocated_base_sidecar_stays_separate_between_lenient_and_full_parse() -> None:
    base_files = fixture_tree_files()
    mislocated_path = "onboarding/mcp/src/agents_remember/worktrees/wrong_place.py.json"
    mislocated_doc = json.loads(base_files[DIRECT_LANDING_SIDECAR].decode("utf-8"))
    del base_files[DIRECT_LANDING_SIDECAR]
    base_files[mislocated_path] = encode(mislocated_doc)
    base = tree(base_files, label="base")

    pool = CallParsePool()
    full_parsed = pool.parsed_tree(base)
    lenient = pool.lenient_sidecars(base)
    assert all(s.path != mislocated_path for s in full_parsed.sidecars)
    assert any(s.path == mislocated_path for s in lenient)

    # Candidate keeps DIRECT_LANDING_SIDECAR (with realizes entry RLZ-D1RW4N, without markdown)
    # while direct_landing.py is absent from code. Under a two-base sync merge, lenient base
    # sidecar carries the entry anchor (R22.6-carried-stale -> report), while full base parse
    # ignores the mislocated base sidecar (R22.3-sidecar-without-markdown never treats it as carried).
    cand_files = fixture_tree_files()
    del cand_files[DIRECT_LANDING_CARD]
    cand = tree(cand_files, label="cand")
    reduced_code = CodePathSet(
        label="reduced",
        paths=frozenset(
            p for p in code().paths if p != "mcp/src/agents_remember/worktrees/direct_landing.py"
        ),
        contents=dict(code().contents or {}),
    )
    report_with_pool = validate_tree(cand, bases=[base], code=reduced_code, shared_parses=pool)
    report_fresh = validate_tree(cand, bases=[base], code=reduced_code)
    assert report_with_pool.violations == report_fresh.violations
    merge_with_pool = validate_tree(cand, bases=[base, base], code=reduced_code, shared_parses=pool)
    merge_fresh = validate_tree(cand, bases=[base, base], code=reduced_code)
    assert merge_with_pool.violations == merge_fresh.violations
    assert any(
        v.rule == "R22.6-carried-stale" and v.path == DIRECT_LANDING_SIDECAR
        for v in merge_with_pool.reports
    )
    assert all(
        not (
            v.rule == "R22.6-anchor-path"
            and v.path == DIRECT_LANDING_SIDECAR
            and v.field.startswith("realizes.")
        )
        for v in merge_with_pool.refusals
    )
    assert all(v.rule != "R22.3-sidecar-without-markdown" for v in merge_with_pool.reports)
    assert all(
        "carried file sidecar without Markdown" not in v.message for v in merge_with_pool.violations
    )


@pytest.mark.parametrize(
    "case",
    ["identical", "modified_with_refs", "non_canonical_base", "bad_utf8_md", "corrupt_base_json"],
)
def test_sidecar_without_markdown_targeted_check_matches_full_base_parse(case: str) -> None:
    base_files = fixture_tree_files()
    cand_files = fixture_tree_files()
    del cand_files[INTEGRATE_CARD]

    if case == "identical":
        del base_files[INTEGRATE_CARD]
    elif case == "modified_with_refs":
        del base_files[INTEGRATE_CARD]
        cand_files = edit_json(
            cand_files,
            INTEGRATE_SIDECAR,
            lambda doc: doc["references"].update({"9": {"note": "added", "targets": []}}),
        )
    elif case == "non_canonical_base":
        del base_files[INTEGRATE_CARD]
        raw = json.loads(base_files[INTEGRATE_SIDECAR].decode("utf-8"))
        base_files[INTEGRATE_SIDECAR] = (json.dumps(raw, indent=4) + "\n").encode("utf-8")
    elif case == "bad_utf8_md":
        base_files[INTEGRATE_CARD] = b"\xff\xfeinvalid"
    elif case == "corrupt_base_json":
        del base_files[INTEGRATE_CARD]
        base_files[INTEGRATE_SIDECAR] = b"{corrupt"

    base = tree(base_files, label="base")
    cand = tree(cand_files, label="cand")

    # Targeted path (fresh pool where base is NOT pre-parsed)
    targeted_report = validate_tree(cand, bases=[base], code=code())
    # Full base parse path (pool pre-seeded with parse_tree(base))
    full_pool = CallParsePool()
    full_pool.parsed_tree(base)
    full_report = validate_tree(cand, bases=[base], code=code(), shared_parses=full_pool)
    assert targeted_report.violations == full_report.violations


def test_history_byte_equality_fast_path_and_single_json_parse_parity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hist_path = history_path("260101-TEST-L01")
    hist_doc = empty_history("leaf", "260101-TEST-L01", closed=True).to_document()
    hist_bytes = canonical_text(hist_doc).encode("utf-8")

    # 1. frozen_history_violation short-circuits equal bytes without calling is_closed_history
    is_closed_calls = 0
    real_is_closed = hist_mod.is_closed_history

    def _spy_is_closed(data: bytes | None) -> bool:
        nonlocal is_closed_calls
        is_closed_calls += 1
        return real_is_closed(data)

    monkeypatch.setattr(hist_mod, "is_closed_history", _spy_is_closed)
    assert frozen_history_violation([hist_bytes], hist_bytes) is False
    assert is_closed_calls == 0
    assert frozen_history_violation([hist_bytes], hist_bytes + b" ") is True
    assert is_closed_calls == 1

    # 2. _Parser.history parses JSON once per history file (not twice)
    parse_json_calls = 0
    real_parse_json = parsed_mod.parse_json

    def _spy_json(text: str) -> Any:
        nonlocal parse_json_calls
        parse_json_calls += 1
        return real_parse_json(text)

    monkeypatch.setattr(parsed_mod, "parse_json", _spy_json)
    only_hist = KnowledgeTree(label="h", files={hist_path: hist_bytes})
    parsed = parsed_mod.parse_tree(only_hist)
    assert len(parsed.histories) == 1
    assert parse_json_calls == 1

    # Wrong filename still produces the exact ParseProblem
    wrong_path = history_path("260101-OTHER-L02")
    bad_parsed = parsed_mod.parse_tree(KnowledgeTree(label="bad", files={wrong_path: hist_bytes}))
    assert any("lives at" in p.message for p in bad_parsed.problems)


def test_validate_tree_golden_parity_across_routes_and_shared_pool() -> None:
    base_files = fixture_tree_files()
    hist_path = history_path("260101-TEST-L01")
    hist_doc = empty_history("leaf", "260101-TEST-L01", closed=True).to_document()
    base_files[hist_path] = canonical_text(hist_doc).encode("utf-8")

    base1 = tree(base_files, label="base1")
    base2 = tree(dict(base_files), label="base2")
    cand = tree(dict(base_files), label="cand")
    pool = CallParsePool()

    scenarios: list[dict[str, Any]] = [
        {"bases": [base1], "code": code()},
        {"bases": [base1], "code": code(), "leaf_publication": True},
        {"bases": [base1], "code": code(), "leaf_publication": LeafCommit((base2,))},
        {"bases": [base1, base2], "code": code()},
        {"bases": (), "code": None, "conversion": True},
        {"bases": (), "code": code(), "conversion_debt": True},
    ]
    for kwargs in scenarios:
        fresh = validate_tree(cand, **kwargs)
        pooled = validate_tree(cand, shared_parses=pool, **kwargs)
        assert pooled.violations == fresh.violations


def test_kic_single_parse_and_cli_routes_report_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mem_dir = tmp_path / "memory"
    code_dir = tmp_path / "code"
    mem_dir.mkdir()
    code_dir.mkdir()
    for rel, data in fixture_tree_files().items():
        target = mem_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    code_contents = code().contents or {}
    for rel in code().paths:
        target = code_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(code_contents.get(rel, b"x = 1\n"))
    git(code_dir, "init")
    git(code_dir, "config", "user.name", "Test")
    git(code_dir, "config", "user.email", "test@example.com")
    commit_all(code_dir, "initial code")

    parse_calls = 0
    real_parse_tree = parsed_mod.parse_tree

    def _spy_parse(t: KnowledgeTree, **kwargs: Any) -> Any:
        nonlocal parse_calls
        parse_calls += 1
        return real_parse_tree(t, **kwargs)

    monkeypatch.setattr(shared_parses_mod, "parse_tree", _spy_parse)
    kic_result = knowledge_tool._integrity_check_result(
        knowledge_tool.IntegrityCheckRequest(
            memoryRoot=mem_dir.as_posix(),
            codeRoot=code_dir.as_posix(),
            baseCommits=(),
        )
    )
    assert kic_result["ok"] is True
    assert parse_calls == 1
    cli_routes = routes_report(mem_dir, code_dir)
    assert kic_result["routes"] == cli_routes

    # Non-Git code root: KIC marks suggestionState unavailable while CLI routes_report still raises.
    non_git_code = tmp_path / "non_git_code"
    non_git_code.mkdir()
    for rel in code().paths:
        target = non_git_code / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(code_contents.get(rel, b"x = 1\n"))
    non_git_kic = knowledge_tool._integrity_check_result(
        knowledge_tool.IntegrityCheckRequest(
            memoryRoot=mem_dir.as_posix(),
            codeRoot=non_git_code.as_posix(),
            baseCommits=(),
        )
    )
    assert non_git_kic["ok"] is True
    assert non_git_kic["routes"]
    assert all(row["suggestion"] is None for row in non_git_kic["routes"])
    assert all(row["suggestionState"]["state"] == "unavailable" for row in non_git_kic["routes"])
    with pytest.raises(KnowledgeTreeReadError):
        routes_report(mem_dir, non_git_code)


@dataclasses.dataclass(frozen=True)
class _DirtyMergeFixture:
    candidate: KnowledgeTree
    left: KnowledgeTree
    right: KnowledgeTree
    frozen: KnowledgeTree
    code_tree: CodePathSet
    moved_history: str
    unagreed_history: str
    frozen_history: str


def _absent_anchor(path: str, seed: str, symbol: str) -> dict[str, Any]:
    return {
        "blob": seed * 40,
        "content": "sha256:" + seed * 64,
        "locator": {"kind": "symbol", "name": symbol},
        "path": path,
    }


def _invariant_history(leaf: str, row_id: str, cover: dict[str, Any]) -> dict[str, Any]:
    doc = empty_history("leaf", leaf, closed=False).to_document()
    doc["rows"] = [
        {
            "id": row_id,
            "subject": "INV-7K3F9Q",
            "disposition": "no_impact",
            "reason": "merge parity probe",
            "revision": 1,
            "items": ["sha256:" + "e" * 64],
            "covers": [cover],
        }
    ]
    return doc


def _validate_without_artifacts(
    candidate: KnowledgeTree,
    *,
    bases: tuple[KnowledgeTree, ...],
    code_tree: CodePathSet,
    leaf_publication: bool | LeafCommit = False,
) -> ValidationReport:
    context = ValidationContext(
        candidate=candidate,
        parsed=parsed_mod.parse_tree(candidate),
        bases=bases,
        code=code_tree,
        leaf_publication=bool(leaf_publication),
        frozen=leaf_publication.frozen if isinstance(leaf_publication, LeafCommit) else (),
        artifacts=None,
    )
    rules = registered_rules()
    assert len(rules) >= 40
    violations = tuple(
        sorted(
            Violation(
                path=finding.path,
                field=finding.field,
                rule=rule.id,
                message=finding.message,
                report_only=_reports_at_route(rule, context, finding),
            )
            for rule in rules
            for finding in rule.check(context)
        )
    )
    return ValidationReport(candidate=candidate.label, violations=violations)


def _dirty_two_base_merge_fixture() -> _DirtyMergeFixture:
    base_files = fixture_tree_files()
    src_doc = json.loads(base_files[_SOURCE_SIDECAR].decode("utf-8"))
    orig_src = dict(src_doc["realizes"][0]["anchor"])
    moved_src = {**orig_src, "blob": "f" * 40}
    orig_src_cov = {**orig_src, "path": _SOURCE_PATH}
    orig_int = dict(
        json.loads(base_files[INTEGRATE_SIDECAR].decode("utf-8"))["realizes"][0]["anchor"]
    )
    orig_int_cov = {**orig_int, "path": INTEGRATE}
    unagreed_int_cov = {**orig_int_cov, "blob": "b" * 40}

    moved_hist = history_path("260101-TEST-L01")
    unagreed_hist = history_path("260101-TEST-L02")
    frozen_hist = history_path("260101-TEST-L03")
    moved_doc = _invariant_history(
        "260101-TEST-L01",
        "ROW-3F9Q7K",
        {"id": "RLZ-S0VRCE", "before": orig_src_cov, "after": orig_src_cov},
    )
    unagreed_doc = _invariant_history(
        "260101-TEST-L02",
        "ROW-8B2C4D",
        {"id": "RLZ-4E1C9A", "before": orig_int_cov, "after": unagreed_int_cov},
    )
    left_link = {
        "relation": "constrains",
        "target": _absent_anchor("no/such/carried_file.py", "1", "left_sym"),
    }
    right_link = {"relation": "constrains", "target": "route:no/such/carried_route"}
    new_link = {"relation": "constrains", "target": "route:no/such/new_route"}
    right_ref = {"kind": "code", "anchor": _absent_anchor("no/such/carried_right_ref.py", "2", "r")}
    new_ref = {"kind": "code", "anchor": _absent_anchor("no/such/new_absent_ref.py", "3", "n")}

    left_files = dict(base_files)
    left_files[moved_hist] = encode(moved_doc)
    del left_files[INTEGRATE_CARD]
    left_files = edit_json(left_files, _DECISION, lambda d: d["links"].append(left_link))

    right_files = dict(base_files)
    right_files = edit_json(
        right_files, _SOURCE_SIDECAR, lambda d: d["realizes"][0].update({"anchor": moved_src})
    )
    right_files = edit_json(right_files, _DECISION, lambda d: d["links"].append(right_link))
    right_files = edit_json(
        right_files, FAMILY, lambda d: d["routes"].append("no/such/carried_family_route")
    )
    right_files = edit_json(
        right_files,
        DIRECT_LANDING_SIDECAR,
        lambda d: d["references"]["1"]["targets"].extend(
            [right_ref, {"kind": "unresolved", "text": "carried unresolved ref"}]
        ),
    )

    frozen_files = dict(base_files)
    frozen_files[frozen_hist] = canonical_text(
        empty_history("leaf", "260101-TEST-L03", closed=True).to_document()
    ).encode("utf-8")

    cand_files = dict(base_files)
    cand_files[moved_hist] = encode(moved_doc)
    cand_files[unagreed_hist] = encode(unagreed_doc)
    cand_files[frozen_hist] = canonical_text(
        empty_history("leaf", "260101-TEST-L03", closed=False).to_document()
    ).encode("utf-8")
    cand_files = edit_json(
        cand_files, _SOURCE_SIDECAR, lambda d: d["realizes"][0].update({"anchor": moved_src})
    )
    cand_files = edit_json(
        cand_files, _DECISION, lambda d: d["links"].extend([left_link, right_link, new_link])
    )
    cand_files = edit_json(
        cand_files,
        FAMILY,
        lambda d: d["routes"].extend(["no/such/carried_family_route", "no/such/new_family_route"]),
    )
    cand_files = edit_json(
        cand_files,
        DIRECT_LANDING_SIDECAR,
        lambda d: d["references"]["1"]["targets"].extend(
            [
                right_ref,
                new_ref,
                {"kind": "unresolved", "text": "carried unresolved ref"},
                {"kind": "unresolved", "text": "new unresolved ref"},
            ]
        ),
    )
    del cand_files[INTEGRATE_CARD]
    del cand_files[DIRECT_LANDING_CARD]
    cand_files = edit_json(
        cand_files,
        invariant_path("INV-C0VR4G", "invariant"),
        lambda d: d.update({"admission": "legacy-unassessed"}),
    )
    cand_files[ROUTE_CARD] = cand_files[ROUTE_CARD] + b"\n## Notes for MIK-L99\n\nExtra.\n"

    reduced_code = CodePathSet(
        label="reduced",
        paths=frozenset(p for p in code().paths if p != DIRECT_LANDING),
        contents=dict(code().contents or {}),
    )
    return _DirtyMergeFixture(
        candidate=tree(cand_files, label="cand"),
        left=tree(left_files, label="left"),
        right=tree(right_files, label="right"),
        frozen=tree(frozen_files, label="frozen"),
        code_tree=reduced_code,
        moved_history=moved_hist,
        unagreed_history=unagreed_hist,
        frozen_history=frozen_hist,
    )


def test_dirty_two_base_merge_matches_unartifacted_rule_execution() -> None:
    fx = _dirty_two_base_merge_fixture()
    bases: tuple[KnowledgeTree, ...] = (fx.left, fx.right)
    pool = CallParsePool()

    sync_fresh = validate_tree(fx.candidate, bases=bases, code=fx.code_tree)
    sync_pooled = validate_tree(fx.candidate, bases=bases, code=fx.code_tree, shared_parses=pool)
    sync_bare = _validate_without_artifacts(fx.candidate, bases=bases, code_tree=fx.code_tree)
    assert sync_fresh.violations == sync_bare.violations
    assert sync_pooled.violations == sync_bare.violations

    sync_keys = {(v.rule, v.report_only, v.path, v.field) for v in sync_fresh.violations}
    expected_sync = {
        ("R09-history-rows-merged", True, fx.moved_history, "rows.ROW-3F9Q7K.covers"),
        ("R09-history-rows", False, fx.unagreed_history, "rows.ROW-8B2C4D.covers"),
        ("R22.6-carried-stale", True, DIRECT_LANDING_SIDECAR, "realizes.RLZ-D1RW4N.anchor"),
        ("R22.6-carried-stale", True, DIRECT_LANDING_SIDECAR, "references.1.targets.1.anchor.path"),
        ("R22.6-anchor-path", False, DIRECT_LANDING_SIDECAR, "references.1.targets.2.anchor.path"),
        ("R22.6-link-target-path", True, _DECISION, "links.4.target"),
        ("R22.6-link-target-path", True, _DECISION, "links.5.target"),
        ("R22.6-link-target-path", False, _DECISION, "links.6.target"),
        ("R22.3-sidecar-without-markdown", True, INTEGRATE_SIDECAR, ""),
        ("R22.3-sidecar-without-markdown", False, DIRECT_LANDING_SIDECAR, ""),
        ("R04.1-carried-route-absent", True, FAMILY, "routes.3"),
        ("R04.1-route-directory", False, FAMILY, "routes.4"),
        ("R22.3-unresolved-target", True, DIRECT_LANDING_SIDECAR, "references.1.targets.3"),
        ("R22.3-unresolved-target", False, DIRECT_LANDING_SIDECAR, "references.1.targets.4"),
        ("R27.4-legacy-unassessed", True, "knowledge", "admission"),
        ("R27.4-legacy-unassessed", False, invariant_path("INV-C0VR4G", "invariant"), "admission"),
        ("R198.1-reference-anchor", True, DIRECT_LANDING_SIDECAR, "references.1.targets.0"),
    }
    assert expected_sync <= sync_keys

    leaf_pubs: tuple[bool | LeafCommit, ...] = (True, LeafCommit(frozen=(fx.frozen,)))
    for leaf_pub in leaf_pubs:
        pub_fresh = validate_tree(
            fx.candidate, bases=bases, code=fx.code_tree, leaf_publication=leaf_pub
        )
        pub_pooled = validate_tree(
            fx.candidate,
            bases=bases,
            code=fx.code_tree,
            leaf_publication=leaf_pub,
            shared_parses=pool,
        )
        pub_bare = _validate_without_artifacts(
            fx.candidate, bases=bases, code_tree=fx.code_tree, leaf_publication=leaf_pub
        )
        assert pub_fresh.violations == pub_bare.violations
        assert pub_pooled.violations == pub_bare.violations

        pub_keys = {(v.rule, v.report_only, v.path, v.field) for v in pub_fresh.violations}
        assert ("R09-history-rows", False, fx.moved_history, "rows.ROW-3F9Q7K.covers") in pub_keys
        assert all(v.rule != "R09-history-rows-merged" for v in pub_fresh.violations)
        assert (
            "R22.6-carried-stale",
            False,
            DIRECT_LANDING_SIDECAR,
            "realizes.RLZ-D1RW4N.anchor",
        ) in pub_keys
        assert ("R22.6-link-target-path", False, _DECISION, "links.4.target") in pub_keys
        assert ("R22.6-link-target-path", False, _DECISION, "links.5.target") in pub_keys
        assert ("R04.1-carried-route-absent", False, FAMILY, "routes.3") in pub_keys
        assert (
            "R198.1-reference-anchor",
            False,
            DIRECT_LANDING_SIDECAR,
            "references.1.targets.0",
        ) in pub_keys
        assert any(
            v.rule == "R80.2-no-leaf-sections" and v.path == ROUTE_CARD
            for v in pub_fresh.violations
        )
        has_frozen = any(
            v.rule == "R22.7-history-frozen" and v.path == fx.frozen_history
            for v in pub_fresh.violations
        )
        assert has_frozen is isinstance(leaf_pub, LeafCommit)


def test_two_base_targeted_missing_markdown_matches_unartifacted_execution() -> None:
    base_files = edit_json(
        fixture_tree_files(),
        FAMILY,
        lambda d: d.update(
            {
                "admission": {
                    "criteria": ["joint_guarantee"],
                    "justification": "Joint guarantee across routes.",
                }
            }
        ),
    )
    left_files = dict(base_files)
    del left_files[INTEGRATE_CARD]
    right_files = dict(base_files)
    cand_files = dict(base_files)
    del cand_files[INTEGRATE_CARD]
    del cand_files[DIRECT_LANDING_CARD]
    assert INTEGRATE in code().paths

    left = tree(left_files, label="left")
    right = tree(right_files, label="right")
    cand = tree(cand_files, label="cand")
    bases: tuple[KnowledgeTree, ...] = (left, right)
    pool = CallParsePool()

    actual = validate_tree(cand, bases=bases, code=code(), shared_parses=pool)
    bare = _validate_without_artifacts(cand, bases=bases, code_tree=code())
    assert pool.peek_parsed_tree(left) is None
    assert pool.peek_parsed_tree(right) is None
    assert not any(v.rule == "R22.1-shape" for v in actual.violations)
    assert actual.violations == bare.violations
    miss_md = {(v.rule, v.report_only, v.path) for v in actual.violations}
    assert ("R22.3-sidecar-without-markdown", True, INTEGRATE_SIDECAR) in miss_md
    assert ("R22.3-sidecar-without-markdown", False, DIRECT_LANDING_SIDECAR) in miss_md
