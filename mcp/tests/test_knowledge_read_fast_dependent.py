"""Dependent and impact reads open one code tree and filter before evaluating.

The cases protect the read's cost contract without timing a wall clock: one ``open_code_tree`` per
``dependent_list`` / ``weakness_list`` call, no ``git log`` when moving-commit attribution is off,
one selected-commit and one product-version read when several links need them, an impact scope that
evaluates only matching dependents, and compact rows identical with and without the moving-commit
history walks.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agents_remember.application.knowledge_currentness.observe import CodeTree
from agents_remember.application.knowledge_impact import _scope_dependents
from agents_remember.application.knowledge_reader import marks as marks_module
from agents_remember.application.knowledge_reader.marks import (
    DependentRead,
    WeaknessRead,
    compact_dependent_rows,
    dependent_list,
    weakness_list,
)
from agents_remember.application.knowledge_reader.selection import ReaderSelection
from agents_remember.application.knowledge_worklist.code import CodeTrees
from agents_remember.kernel.git_command import run_git
from agents_remember.memory.knowledge_index import KnowledgeIndexCache
from agents_remember.models.knowledge_files.documents import (
    LAYOUT_MARKER_PATH,
    dependent_link_index,
    record_path,
)
from agents_remember.models.knowledge_files.records import DependentRecord

STABLE = "pkg/stable.py"
CHANGING = "pkg/changing.py"
CHANGING_TWO = "pkg/changing_two.py"
CHANGING_THREE = "pkg/changing_three.py"
ANCHOR = "pkg/anchor.py"
GUIDE = "docs/guide.md"
VERSION = "mcp/pyproject.toml"

DEPENDENTS = {
    "DPD-FA0001": "docs/current.md",
    "DPD-FA0002": "docs/stale-file.md",
    "DPD-FA0003": "docs/version-only.md",
    "DPD-FA0004": "docs/stale-anchor.md",
    "DPD-FA0005": "docs/stale-record.md",
    "DPD-FA0006": "docs/unverifiable.md",
    "DPD-FA0007": "docs/deferred.md",
    "DPD-FA0008": "docs/stale-file-two.md",
    "DPD-FA0009": "docs/unconfirmed.md",
}


def _git(repo: Path, *args: str) -> str:
    done = run_git(repo, list(args))
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _init(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "fast-read@example.invalid")
    _git(repo, "config", "user.name", "Fast Read")
    return repo


def _write(repo: Path, path: str, text: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def _commit(repo: Path, message: str = "fixture state") -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _json(repo: Path, path: str, payload: dict[str, Any]) -> None:
    _write(repo, path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _anchor(code: Path, tree: str, path: str, locator: dict[str, Any]) -> dict[str, Any]:
    trees = CodeTrees.open(code, tree, tree)
    blob = trees.base()[path]
    resolved = trees.resolve(path, locator, blob, blob)
    assert resolved is not None, (path, locator)
    return {"locator": locator, "blob": blob, "content": resolved.content}


def _confirmation(commit: str, tree: str) -> dict[str, Any]:
    return {
        "task": "261130-FEA",
        "role": "curator",
        "commit": commit,
        "codeTree": tree,
    }


def _dependent(
    record_id: str,
    document: str,
    stands_on: list[dict[str, Any]],
    confirmed: dict[str, Any],
    deferrals: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "schema": "ar-dependent/v1",
        "id": record_id,
        "revision": 1,
        "document": document,
        "stands_on": stands_on,
        "confirmed": confirmed,
        "origin": {"task": "261130-FEA", "leaf": "261130-FEA-L2"},
        **({"deferrals": deferrals} if deferrals is not None else {}),
    }


def _world(tmp_path: Path) -> SimpleNamespace:
    """A code repository at v1 and v2, and a memory tree with every dependent link kind."""

    code = _init(tmp_path / "code")
    _write(code, STABLE, "VALUE = 1\n")
    _write(code, CHANGING, "SETTING = 1\n")
    _write(code, CHANGING_TWO, "OTHER = 1\n")
    _write(code, CHANGING_THREE, "THIRD = 1\n")
    _write(code, ANCHOR, "def target():\n    return 1\n")
    _write(code, GUIDE, "# Guide one\n")
    _write(code, VERSION, '[project]\nname = "agents-remember-mcp"\nversion = "3.0.1"\n')
    for document in DEPENDENTS.values():
        _write(code, document, f"# {document}\n")
    base_commit = _commit(code, "base")
    base_tree = _git(code, "rev-parse", f"{base_commit}^{{tree}}")

    _write(code, CHANGING, "SETTING = 2\n")
    _write(code, CHANGING_TWO, "OTHER = 2\n")
    _write(code, CHANGING_THREE, "THIRD = 2\n")
    _write(code, ANCHOR, "def target():\n    return 2\n")
    _write(code, GUIDE, "# Guide two\n")
    _write(code, VERSION, '[project]\nname = "agents-remember-mcp"\nversion = "3.0.2"\n')
    selected_commit = _commit(code, "selected")
    selected_tree = _git(code, "rev-parse", f"{selected_commit}^{{tree}}")

    def blob(path: str) -> str:
        return _git(code, "rev-parse", f"{base_commit}:{path}")

    confirmed = _confirmation(base_commit, base_tree)
    anchor = _anchor(code, base_tree, ANCHOR, {"kind": "symbol", "name": "target"})
    guide_anchor = {
        "locator": {"kind": "symbol", "name": "title"},
        "blob": blob(GUIDE),
        "content": "sha256:" + "0" * 64,
    }
    records = [
        _dependent(
            "DPD-FA0001",
            DEPENDENTS["DPD-FA0001"],
            [{"kind": "file", "path": STABLE, "blob": blob(STABLE)}],
            confirmed,
        ),
        _dependent(
            "DPD-FA0002",
            DEPENDENTS["DPD-FA0002"],
            [{"kind": "file", "path": CHANGING, "blob": blob(CHANGING)}],
            confirmed,
        ),
        _dependent(
            "DPD-FA0003",
            DEPENDENTS["DPD-FA0003"],
            [{"kind": "file", "path": VERSION, "blob": blob(VERSION)}],
            confirmed,
        ),
        _dependent(
            "DPD-FA0004",
            DEPENDENTS["DPD-FA0004"],
            [{"kind": "anchor", "anchor": {"path": ANCHOR, **anchor}}],
            confirmed,
        ),
        _dependent(
            "DPD-FA0005",
            DEPENDENTS["DPD-FA0005"],
            [{"kind": "record", "id": "INV-FA0001", "revision": 1}],
            confirmed,
        ),
        _dependent(
            "DPD-FA0006",
            DEPENDENTS["DPD-FA0006"],
            [{"kind": "anchor", "anchor": {"path": GUIDE, **guide_anchor}}],
            confirmed,
        ),
        _dependent(
            "DPD-FA0007",
            DEPENDENTS["DPD-FA0007"],
            [{"kind": "file", "path": STABLE, "blob": blob(STABLE)}],
            confirmed,
            deferrals=[
                {
                    "id": "DFR-FA0001",
                    "passage": "Current section",
                    "reason": "A later leaf owns the rewrite",
                    "condition": {"task": "261130-FEA-L2"},
                    "owner": "curator",
                    "createdAt": "2026-01-01T00:00:00Z",
                    "createdByLeaf": "261130-FEA-L2",
                }
            ],
        ),
        _dependent(
            "DPD-FA0008",
            DEPENDENTS["DPD-FA0008"],
            [{"kind": "file", "path": CHANGING_TWO, "blob": blob(CHANGING_TWO)}],
            confirmed,
        ),
        _dependent(
            "DPD-FA0009",
            DEPENDENTS["DPD-FA0009"],
            [{"kind": "file", "path": CHANGING_THREE, "blob": blob(CHANGING_THREE)}],
            {
                "task": "261130-FEA",
                "role": "curator",
                "commit": base_commit,
                "uncommitted": True,
            },
        ),
    ]

    memory = _init(tmp_path / "memory")
    for record in records:
        _json(memory, record_path("dependent", record["id"], "fixture"), record)
    _json(
        memory,
        record_path("invariant", "INV-FA0001", "fixture"),
        {
            "schema": "ar-invariant/v1",
            "id": "INV-FA0001",
            "revision": 2,
            "statement": "A fixture rule stands unchanged.",
            "applicability": "Fixture only.",
            "conditions": [],
            "exclusions": [],
            "supersedes": [],
            "admission": "legacy-unassessed",
            "origin": {"task": "261130-FEA", "leaf": "261130-FEA-L2"},
        },
    )
    stable_anchor = _anchor(code, base_tree, STABLE, {"kind": "file"})
    current_file_anchor = _anchor(code, base_tree, DEPENDENTS["DPD-FA0001"], {"kind": "file"})
    for weakness_id, path, weakness_anchor in (
        ("WKN-FA0001", STABLE, stable_anchor),
        ("WKN-FA0002", DEPENDENTS["DPD-FA0001"], current_file_anchor),
    ):
        _json(
            memory,
            record_path("weakness", weakness_id, "fixture"),
            {
                "schema": "ar-weakness/v1",
                "id": weakness_id,
                "revision": 1,
                "kind": "debt",
                "statement": "The fixture weakness stands at its anchor.",
                "anchor": {"path": path, **weakness_anchor},
                "seen": {"task": "261130-FEA", "role": "worker"},
                "state": "open",
                "origin": {"task": "261130-FEA", "leaf": "261130-FEA-L2"},
            },
        )
    _json(
        memory,
        LAYOUT_MARKER_PATH,
        {
            "schema": "ar-memory-layout/v2",
            "conversion": "fixture",
            "dependent_links": dependent_link_index(
                [
                    (
                        record_path("dependent", record["id"], "fixture"),
                        DependentRecord.model_validate(record),
                    )
                    for record in records
                ]
            ),
        },
    )
    memory_commit = _commit(memory, "memory")
    index = KnowledgeIndexCache(tmp_path / "index-cache").for_git_tree(memory, memory_commit)
    selection = ReaderSelection(
        repository_id=index.repository_id,
        commit=memory_commit,
        kind="commit",
        memory_repository=memory,
        memory_root=None,
        revision=memory_commit,
        index=index,
        code_repository=code,
        code_tree=CodeTree(code, selected_tree),
        code_note="fixture selected code tree",
    )
    return SimpleNamespace(
        code=code,
        memory=memory,
        selection=selection,
        base=base_commit,
        selected=selected_commit,
    )


@pytest.fixture
def world(tmp_path: Path) -> Iterator[SimpleNamespace]:
    held = _world(tmp_path)
    yield held
    held.selection.close()


def test_a_compact_dependent_list_opens_the_selected_tree_once(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    real = marks_module.open_code_tree

    def spy(tree: Any) -> Any:
        calls.append(tree)
        return real(tree)

    monkeypatch.setattr(marks_module, "open_code_tree", spy)
    rows = dependent_list(world.selection, read=DependentRead(include_moving_commit=False))

    assert len(calls) == 1, calls
    by_id = {row["id"]: row for row in rows}
    assert set(by_id) == set(DEPENDENTS)
    assert by_id["DPD-FA0001"]["state"] == "current"
    assert by_id["DPD-FA0002"]["state"] == "stale"
    assert by_id["DPD-FA0003"]["state"] == "current"
    assert by_id["DPD-FA0004"]["state"] == "stale"
    assert by_id["DPD-FA0005"]["state"] == "stale"
    assert by_id["DPD-FA0006"]["state"] == "unverifiable"
    assert by_id["DPD-FA0007"]["state"] == "deferred"
    assert by_id["DPD-FA0008"]["state"] == "stale"
    assert by_id["DPD-FA0009"]["state"] == "stale"


def test_a_full_dependent_read_opens_the_selected_tree_once(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    opens: list[Any] = []
    real = marks_module.open_code_tree
    selected = world.selection.code_tree.tree

    def spy(tree: Any) -> Any:
        opens.append(tree)
        return real(tree)

    monkeypatch.setattr(marks_module, "open_code_tree", spy)
    rows = dependent_list(world.selection)

    selected_opens = [tree for tree in opens if tree.tree in (selected, world.selected)]
    assert len(selected_opens) == 1, opens
    assert len(opens) > 1, opens

    by_id = {row["id"]: row for row in rows}
    links = by_id["DPD-FA0004"]["movedLinks"]
    assert any(link.get("movingCommit") == world.selected for link in links), links


def test_an_unconfirmed_file_link_is_stale_without_a_version_read(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str | None] = []
    real = marks_module._product_version

    def spy(code: Any, revision: str | None = None) -> str | None:
        reads.append(revision)
        return real(code, revision)

    monkeypatch.setattr(marks_module, "_product_version", spy)
    rows = dependent_list(
        world.selection,
        read=DependentRead(code_path=(CHANGING_THREE,), include_moving_commit=False),
    )

    assert [row["id"] for row in rows] == ["DPD-FA0009"]
    assert rows[0]["state"] == "stale"
    assert reads == [], reads


def test_a_weakness_list_opens_the_selected_tree_once_and_filters_before_observing(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []
    real = marks_module.open_code_tree

    def spy(tree: Any) -> Any:
        calls.append(tree)
        return real(tree)

    monkeypatch.setattr(marks_module, "open_code_tree", spy)
    rows = weakness_list(world.selection)

    assert len(calls) == 1, calls
    assert [row["id"] for row in rows] == ["WKN-FA0001", "WKN-FA0002"]
    assert all(row["anchorState"]["state"] == "current" for row in rows)

    calls.clear()
    observed: list[str] = []
    real_observe = marks_module._anchor_observation

    def observe(opened: Any, path: str, anchor: Any, cache: Any) -> Any:
        observed.append(path)
        return real_observe(opened, path, anchor, cache)

    monkeypatch.setattr(marks_module, "_anchor_observation", observe)
    scoped = weakness_list(world.selection, read=WeaknessRead(paths=(STABLE,)))

    assert len(calls) == 1, calls
    assert [row["id"] for row in scoped] == ["WKN-FA0001"]
    assert observed == [STABLE], observed


def test_compact_rows_are_identical_with_and_without_moving_commit_history(
    world: SimpleNamespace,
) -> None:
    full = dependent_list(world.selection)
    fast = dependent_list(world.selection, read=DependentRead(include_moving_commit=False))

    assert compact_dependent_rows(full) == compact_dependent_rows(fast)
    assert [(row["id"], row["state"], row.get("stalenessState")) for row in full] == [
        (row["id"], row["state"], row.get("stalenessState")) for row in fast
    ]

    full_links = {
        link.get("movingCommit") or link.get("movingCommitUnknown")
        for row in full
        for link in row.get("movedLinks", [])
    }
    assert any(value is not None for value in full_links), full
    fast_links = [link for row in fast for link in row.get("movedLinks", [])]
    assert fast_links
    assert all(
        link["kind"] == "record" or not {"movingCommit", "movedBy", "movedByDeletion"} & set(link)
        for link in fast_links
    )
    assert all(link["kind"] != "record" or "movingCommitUnknown" in link for link in fast_links)


def test_an_impact_scope_evaluates_only_matching_dependents(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    evaluated: list[str] = []
    real = marks_module.dependent_state

    def spy(*args: Any, **kwargs: Any) -> Any:
        evaluated.append(args[1].id)
        return real(*args, **kwargs)

    monkeypatch.setattr(marks_module, "dependent_state", spy)
    rows = _scope_dependents(world.selection, (STABLE,), {"INV-FA0001"})

    assert {row["id"] for row in rows} == {"DPD-FA0001", "DPD-FA0005", "DPD-FA0007"}
    assert set(evaluated) == {"DPD-FA0001", "DPD-FA0005", "DPD-FA0007"}
    assert [row["id"] for row in rows] == ["DPD-FA0001", "DPD-FA0007", "DPD-FA0005"]

    evaluated.clear()
    assert _scope_dependents(world.selection, (), set()) == []
    assert evaluated == []


def test_a_compact_dependent_read_runs_no_code_history_walks(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs: list[tuple[str, ...]] = []
    real = marks_module.run_git

    def spy(repo: Path, args: list[str], *rest: Any, **kwargs: Any) -> Any:
        if "log" in args:
            logs.append(tuple(args))
        return real(repo, args, *rest, **kwargs)

    monkeypatch.setattr(marks_module, "run_git", spy)
    dependent_list(world.selection, read=DependentRead(include_moving_commit=False))

    assert logs == [], logs

    dependent_list(world.selection)
    assert logs, "the full read must exercise the moving-commit history walk this case excludes"


def test_current_file_links_read_no_product_version_and_a_version_only_change_does(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str | None] = []
    real = marks_module._product_version

    def spy(code: Any, revision: str | None = None) -> str | None:
        reads.append(revision)
        return real(code, revision)

    monkeypatch.setattr(marks_module, "_product_version", spy)
    current = dependent_list(
        world.selection, read=DependentRead(code_path=(STABLE,), include_moving_commit=False)
    )
    assert [row["id"] for row in current] == ["DPD-FA0001", "DPD-FA0007"]
    assert all(row["state"] in ("current", "deferred") for row in current)
    assert reads == [], reads

    version_only = dependent_list(
        world.selection, read=DependentRead(code_path=(VERSION,), include_moving_commit=False)
    )
    assert [row["id"] for row in version_only] == ["DPD-FA0003"]
    assert version_only[0]["state"] == "current"
    assert reads, reads


def test_selected_commit_is_read_once_for_two_stale_files(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[str] = []
    real = marks_module._selected_commit

    def spy(tree: Any) -> str | None:
        reads.append(tree.tree)
        return real(tree)

    monkeypatch.setattr(marks_module, "_selected_commit", spy)
    rows = dependent_list(
        world.selection,
        read=DependentRead(code_path=(CHANGING, CHANGING_TWO)),
    )

    assert {row["id"] for row in rows} == {"DPD-FA0002", "DPD-FA0008"}
    assert len(reads) == 1, reads
    assert all(row["state"] == "stale" for row in rows)
