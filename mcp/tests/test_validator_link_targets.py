"""Anchor and record-link path validation, including carried targets at sync merges."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from agents_remember.memory_quality.knowledge_validator import (
    CodeDirectory,
    CodePathSet,
    code_tree_from_git,
    validate_tree,
)
from agents_remember.memory_quality.knowledge_validator.trees import (
    code_tree_from_working_directory,
)
from agents_remember.memory_quality.source_files import QualitySourceFiles
from knowledge_validator_test_support import (
    CODE_PATHS,
    DIRECT_LANDING,
    DIRECT_LANDING_CARD,
    DIRECT_LANDING_SIDECAR,
    INTEGRATE,
    INTEGRATE_SIDECAR,
    LEGACY_COUNT,
    code,
    edit_json,
    encode,
    fixture_tree_files,
    tree,
)
from test_knowledge_validator import _add_reference, _code_anchor, _rules, _validate

# Rule 6: anchors (moved without changing their assertions from test_knowledge_validator.py).


def _assert_symlink_and_regular_code_tree_parity(
    tmp_path: Path, base_files: dict[str, bytes]
) -> None:
    code_dir = tmp_path / "code"
    code_dir.mkdir(parents=True, exist_ok=True)
    for args in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "config", "user.email", "fixture@example.invalid"],
        ["git", "config", "user.name", "Fixture"],
    ):
        subprocess.run(args, cwd=code_dir, check=True)
    for rel in CODE_PATHS:
        p = code_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# fixture\n", encoding="utf-8")
    fresh_source = "mcp/src/fresh.py"
    (code_dir / fresh_source).parent.mkdir(parents=True, exist_ok=True)
    (code_dir / fresh_source).write_text("VALUE = 1\n", encoding="utf-8")
    link_source = "mcp/src/link.py"
    (code_dir / link_source).symlink_to("fresh.py")
    (code_dir / "mcp/src/linked_dir").symlink_to(".")
    subprocess.run(["git", "add", "-A"], cwd=code_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "fixture code"], cwd=code_dir, check=True)

    git_tree = code_tree_from_git(code_dir, "HEAD")
    work_tree = code_tree_from_working_directory(code_dir)
    dir_tree = CodeDirectory("code", code_dir)
    path_set = CodePathSet(
        label="code-paths",
        paths=git_tree.paths,
        blobs=git_tree.blobs,
        repository=code_dir,
    )
    source_files = QualitySourceFiles(code_dir)

    assert not dir_tree.has_file("mcp/src/linked_dir/fresh.py")
    assert not work_tree.has_file("mcp/src/linked_dir/fresh.py")

    link_sidecar = f"onboarding/{link_source}.json"
    link_files = {
        **base_files,
        f"onboarding/{link_source}.md": b"# link\n",
        link_sidecar: encode(
            {
                "schema": "ar-onboarding-file/v1",
                "path": link_source,
                "references": {},
                "realizes": [],
            }
        ),
    }
    cardless_link_files = {
        **base_files,
        link_sidecar: encode(
            {
                "schema": "ar-onboarding-file/v1",
                "path": link_source,
                "references": {},
                "realizes": [
                    {
                        "id": "RLZ-A1NK01",
                        "invariant": "INV-7K3F9Q",
                        "anchor": {
                            "locator": {"kind": "file"},
                            "blob": "0" * 40,
                            "content": "sha256:" + "0" * 64,
                        },
                        "role": "support",
                        "rationale": "Synthetic file-locator link entry.",
                    }
                ],
            }
        ),
    }
    fresh_sidecar = f"onboarding/{fresh_source}.json"
    fresh_files = {
        **base_files,
        f"onboarding/{fresh_source}.md": b"# fresh\n",
        fresh_sidecar: encode(
            {
                "schema": "ar-onboarding-file/v1",
                "path": fresh_source,
                "references": {},
                "realizes": [],
            }
        ),
    }
    for label, code_tree in (
        ("CodeDirectory", dir_tree),
        ("code_tree_from_working_directory", work_tree),
        ("code_tree_from_git", git_tree),
        ("CodePathSet", path_set),
        ("QualitySourceFiles", source_files),
    ):
        assert code_tree.has_file(DIRECT_LANDING), label
        assert code_tree.has_file(fresh_source), label
        assert not code_tree.has_file(link_source), label
        for variant, candidate in (
            ("card", link_files),
            ("cardless_file_locator", cardless_link_files),
        ):
            link_report = _validate(candidate, bases=[tree(base_files, "K_B")], code=code_tree)
            link_findings = [
                v
                for v in link_report.refusals
                if v.rule == "R22.6-anchor-path" and v.path == link_sidecar and v.field == "path"
            ]
            assert len(link_findings) == 1, f"{label}/{variant}: {link_report.render()}"
            assert link_source in link_findings[0].message, f"{label}/{variant}"
        fresh_report = _validate(fresh_files, bases=[tree(base_files, "K_B")], code=code_tree)
        assert not [
            v
            for v in fresh_report.refusals
            if v.rule == "R22.6-anchor-path" and v.path == fresh_sidecar
        ], f"{label}: {fresh_report.render()}"


def test_an_added_anchor_must_name_an_existing_path(
    tmp_path: Path, subtests: pytest.Subtests
) -> None:
    target = {"kind": "code", "anchor": _code_anchor("mcp/src/gone.py")}
    files = edit_json(fixture_tree_files(), DIRECT_LANDING_SIDECAR, _add_reference("8", target))
    files[DIRECT_LANDING_CARD] += b"\nAlso [8].\n"

    # MIK-R198 rule 5 refuses the same absent anchor as a stale reference anchor; the anchor-path
    # refusal is the one this case owns.
    report = _validate(files, bases=[tree(fixture_tree_files(), "K_B")])
    [line] = [
        violation.render() for violation in report.refusals if violation.rule == "R22.6-anchor-path"
    ]

    assert "references.8.targets.0.anchor.path" in line and "mcp/src/gone.py" in line

    base_files = fixture_tree_files()
    ghost_source = "mcp/src/ghost.py"
    ghost_sidecar = f"onboarding/{ghost_source}.json"
    ghost_files = {
        **base_files,
        f"onboarding/{ghost_source}.md": b"# ghost\n",
        ghost_sidecar: encode(
            {
                "schema": "ar-onboarding-file/v1",
                "path": ghost_source,
                "references": {},
                "realizes": [],
            }
        ),
    }
    with subtests.test("new_missing_source_card_zero_references_refused"):
        missing_report = _validate(ghost_files, bases=[tree(base_files, "K_B")])
        path_findings = [
            v
            for v in missing_report.refusals
            if v.rule == "R22.6-anchor-path" and v.path == ghost_sidecar and v.field == "path"
        ]
        assert len(path_findings) == 1, missing_report.render()
        assert ghost_source in path_findings[0].message

    with subtests.test("new_symlink_source_card_refused_by_all_code_trees_with_regular_control"):
        _assert_symlink_and_regular_code_tree_parity(tmp_path, base_files)

    with subtests.test("existing_deleted_source_card_allowed"):
        existing_report = _validate(ghost_files, bases=[tree(ghost_files, "K_B")])
        assert not [v for v in existing_report.refusals if v.rule == "R22.6-anchor-path"]

    with subtests.test("empty_bases_allows_without_path_finding"):
        no_base_report = _validate(ghost_files, bases=())
        assert not [v for v in no_base_report.refusals if v.rule == "R22.6-anchor-path"]


def test_a_carried_anchor_at_a_deleted_path_refuses_off_merge() -> None:
    files = fixture_tree_files()

    report = _validate(files, bases=[tree(files, "K_B")], code=code(frozenset()))

    assert not report.ok, report.render()
    # The family's carried routes are gone with the code, too: refused the same way (MIK-R04).
    assert _rules(report) == {
        "R22.6-carried-stale",
        "R04.1-carried-route-absent",
        # MIK-R198 rule 5: the same anchors are stale reference anchors as well.
        "R198.1-reference-anchor",
    } | {"R22.6-link-target-path"}
    assert _rules(report, refusing=False) == {LEGACY_COUNT}


def test_merge_where_one_parent_deleted_a_file_the_other_parents_card_cites() -> None:
    """Packet boundary example: the anchors are equal in one parent, so they are carried."""

    cites = fixture_tree_files()
    for number in ("8", "9", "10"):
        target = {"kind": "code", "anchor": _code_anchor("cli/knowledge_ingest.py", f"f{number}")}
        cites = edit_json(cites, DIRECT_LANDING_SIDECAR, _add_reference(number, target))
    cites[DIRECT_LANDING_CARD] += b"\nIngest [8], [9] and [10].\n"
    deleted = fixture_tree_files()

    report = _validate(
        cites, bases=[tree(cites, "citing parent"), tree(deleted, "deleting parent")]
    )

    assert report.ok, report.render()
    stale = [v for v in report.reports if v.rule == "R22.6-carried-stale"]
    assert len(stale) == 3


def test_a_re_anchored_entry_is_checked_and_a_moved_entry_carries_nothing() -> None:
    def move(document: dict[str, Any]) -> None:
        document["realizes"][0]["anchor"]["locator"]["name"] = "renamed"

    files = edit_json(fixture_tree_files(), INTEGRATE_SIDECAR, move)
    paths = frozenset({DIRECT_LANDING, "mcp/tests/test_direct_landing.py"})
    paths |= {"mcp/src/agents_remember/application/lifecycle/direct_landing.py"}

    report = _validate(files, bases=[tree(fixture_tree_files(), "K_B")], code=code(paths))

    assert _rules(report) == {
        "R22.6-anchor-path",
        "R22.6-carried-stale",
        "R04.1-carried-route-absent",
        "R198.1-reference-anchor",
    } | {"R22.6-link-target-path"}, report.render()
    [line] = [
        violation.render() for violation in report.refusals if violation.rule == "R22.6-anchor-path"
    ]
    assert line.startswith(f"{INTEGRATE_SIDECAR}: realizes.RLZ-4E1C9A.anchor") and INTEGRATE in line


def test_locator_kind_and_content_hash_are_anchor_rules() -> None:
    def bad(document: dict[str, Any]) -> None:
        document["realizes"][0]["anchor"]["locator"] = {"kind": "regex", "pattern": "x"}

    files = edit_json(fixture_tree_files(), INTEGRATE_SIDECAR, bad)
    assert _rules(_validate(files, bases=[tree(dict(files), "K_B")])) == {"R22.6-locator"}

    files = edit_json(
        fixture_tree_files(),
        INTEGRATE_SIDECAR,
        lambda doc: doc["realizes"][0]["anchor"].update(content="md5:abc"),
    )
    assert _rules(_validate(files, bases=[tree(dict(files), "K_B")])) == {"R22.6-content"}


def test_an_unconverted_base_is_refused_and_a_standalone_conversion_checks_no_path() -> None:
    files = fixture_tree_files()
    unconverted = {"onboarding/x.md": b"# x\n"}

    report = _validate(files, bases=[tree(unconverted, "K_B")])
    assert _rules(report) == {"R22.6-base-converted", LEGACY_COUNT}

    conversion = validate_tree(tree(files), code=None, conversion=True)
    assert conversion.ok and _rules(conversion, refusing=False) == {LEGACY_COUNT}
    with pytest.raises(ValueError, match="paired code tree"):
        validate_tree(tree(files))


@pytest.mark.parametrize("target_kind", ["anchor", "route"])
def test_record_link_path_targets_report_only_when_carried_at_sync_merge(target_kind: str) -> None:
    target = (
        {
            "path": "gone/file.py",
            "blob": "0" * 40,
            "content": "sha256:" + "a" * 64,
            "locator": {"kind": "symbol", "name": "gone"},
        }
        if target_kind == "anchor"
        else "route:gone"
    )
    base_files = fixture_tree_files()
    record_path = "knowledge/decisions/DEC-D12RTE-local-family-routes.json"
    candidate = edit_json(
        base_files,
        record_path,
        lambda doc: doc.setdefault("links", []).append(
            {"relation": "constrains", "target": target}
        ),
    )

    def findings(bases, **kwargs):
        return [
            one
            for one in validate_tree(tree(candidate), bases=bases, code=code(), **kwargs).violations
            if one.rule == "R22.6-link-target-path"
        ]

    for bases in ((), (tree(base_files),), (tree(base_files), tree(base_files))):
        (finding,) = findings(bases)
        assert finding.report_only is False
        assert finding.path == record_path and "gone" in finding.message
    (carried,) = findings((tree(candidate), tree(base_files)))
    assert carried.report_only is True
    assert "sync merge" in carried.message
    (landing,) = findings((tree(candidate), tree(base_files)), leaf_publication=True)
    assert landing.report_only is False
    (commit,) = findings((tree(candidate),))
    assert commit.report_only is False
    repaired_code = code(frozenset({*CODE_PATHS, "gone/file.py"}))
    repaired = validate_tree(tree(candidate), bases=(tree(base_files),), code=repaired_code)
    assert not [one for one in repaired.violations if one.rule == "R22.6-link-target-path"]
