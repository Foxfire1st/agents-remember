"""The curation bundle: one worklist run, one normalized pair, zero repository or runtime writes.

The cases build the real two-repository world the worklist tests own (a code repository and a
converted memory repository) and the leaf-contract world the leaf worklist tests own, then read
the bundle through the same application route the mounted view and the command line use.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agents_remember.application.knowledge_curation_bundle import (
    BUNDLE_VIEW,
    BundleRequest,
    build_for_request,
    run_curation_bundle_view,
)
from agents_remember.application.knowledge_curation_bundle.render_md import (
    DEFAULT_MAX_MD_HUNK_BYTES,
    render_curation_bundle_markdown,
)
from agents_remember.application.knowledge_worklist import WORKLIST_FILE_NAME
from agents_remember.application.knowledge_worklist.leaf import leaf_worklist
from agents_remember.cli import knowledge_worklist
from agents_remember.kernel.canonical_json import (
    canonical_json_bytes,
    prefixed_sha256_digest,
)
from agents_remember.mcp.tools.knowledge import (
    _ADMITTED_VIEWS,
    knowledge_read_payload,
)
from agents_remember.mcp.tools.knowledge_views.read_request import ReadToolRequest
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.worktrees.worktree_contract import load_contract
from test_knowledge_worklist import (
    DATA,
    DATA_V1,
    ENTRIES,
    LINES,
    LINES_V1,
    ORIGIN,
    OTHER,
    OTHER_V1,
    REVIEW,
    REVIEW_V1,
    TESTS,
    TESTS_V1,
    World,
    base_memory,
)
from test_knowledge_worklist import (
    _init as init_repository,
)
from test_knowledge_worklist_leaf import Leaf
from test_knowledge_worklist_leaf import leaf as _leaf_fixture


@pytest.fixture
def leaf(tmp_path: Path) -> Leaf:
    return _leaf_fixture.__wrapped__(tmp_path)  # type: ignore[attr-defined]


def _request(  # noqa: PLR0913 - one test seam over the request's own six side arguments
    code: Path,
    code_base: str,
    candidate: str | None,
    memory: Path,
    memory_base: str,
    *,
    code_worktree: Path | None = None,
) -> BundleRequest:
    return BundleRequest(
        code_repository=code,
        base=code_base,
        candidate=candidate,
        code_worktree=code_worktree,
        memory_repository=memory,
        memory_base=memory_base,
        memory_candidate="HEAD",
        owner="260928-MIK-L99",
    )


def _edited_review() -> str:
    return REVIEW_V1.replace(
        "    return path not in LISTED\n",
        "    listed = LISTED\n    return path not in listed\n",
    )


def _objects(root: Path) -> dict[str, int]:
    """Every file under ``.git/objects`` with its size: a loose write would change it."""

    base = root / ".git" / "objects"
    return {
        path.relative_to(base).as_posix(): path.stat().st_size
        for path in sorted(base.rglob("*"))
        if path.is_file()
    }


def _worklist_items(document: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        one for one in document["items"] if one["kind"] in {"touched_invariant", "stale_invariant"}
    ]


@pytest.fixture
def world(tmp_path: Path) -> World:
    world = World(root=tmp_path, code=tmp_path / "code", memory=tmp_path / "memory")
    init_repository(world.code)
    world.code_base = world.code_commit(
        {
            REVIEW: REVIEW_V1,
            OTHER: OTHER_V1,
            TESTS: TESTS_V1,
            LINES: LINES_V1,
            DATA: DATA_V1,
        }
    )
    init_repository(world.memory)
    world.memory_base = world.memory_commit(base_memory(world, world.code_base), world.code_base)
    return world


# --------------------------------------------------------------------------------------------------
# The bundle's content
# --------------------------------------------------------------------------------------------------


def test_the_bundle_groups_the_worklist_once_with_full_prose_and_recomputable_digest(
    world: World, tmp_path: Path
) -> None:
    candidate = world.code_commit({REVIEW: _edited_review()})
    built, meta = build_for_request(
        _request(world.code, world.code_base, candidate, world.memory, world.memory_base)
    )
    document = built.document
    worklist = world.worklist(candidate)

    assert document["state"] == "complete"
    assert document["schema"] == "ar-curation-bundle/v1"
    assert document["gitMeta"] == meta
    assert meta["worklistDigest"] == worklist["digest"]
    # One linked record per worklist item of those kinds, in the worklist's own order and IDs.
    assert [one["worklistItemId"] for one in document["linkedItems"]] == [
        one["id"] for one in _worklist_items(worklist)
    ]
    assert document["summary"]["linkedItemCount"] == len(document["linkedItems"])
    assert document["summary"]["changedFiles"] == len(worklist["changes"])

    # The invariant's prose is verbatim and held once, not repeated on each item.
    catalog = document["invariantCatalog"]
    assert catalog["INV-AAAAAA"]["statement"] == "It holds."
    assert catalog["INV-AAAAAA"]["conditions"] == []
    assert document["familyCatalog"]["FAM-F00001"]["members"] == ["INV-AAAAAA", "INV-BBBBBB"]

    # The touched item carries the exact unified diff of the hunk its anchor intersects.
    touched = next(one for one in document["linkedItems"] if one["invariantId"] == "INV-AAAAAA")
    assert touched["hasDiffHunks"] is True
    hunk = touched["hunks"][0]
    assert hunk["path"] == REVIEW
    assert hunk["diffText"].startswith("@@ ")
    assert "-    return path not in LISTED" in hunk["diffText"]
    assert "+    listed = LISTED" in hunk["diffText"]
    assert hunk["contextLines"] == 3
    assert hunk["hunkSubject"].startswith(f"hunk:{REVIEW}@sha256:")
    assert touched["anchors"][0]["recordedBlobMatchesBase"] is True

    # The digest is recomputable from the published bytes alone.
    payload = json.loads(built.json_bytes)
    digest = payload.pop("bundleDigest")
    body = built.markdown.split("\n", 1)[1]
    assert digest == document["bundleDigest"]
    assert prefixed_sha256_digest({"json": payload, "markdown": body}) == digest


def test_the_byte_cap_clamps_only_diff_text_and_keeps_every_record(world: World) -> None:
    candidate = world.code_commit({REVIEW: _edited_review()})
    request = _request(world.code, world.code_base, candidate, world.memory, world.memory_base)
    normal, _ = build_for_request(request)
    cap = len(canonical_json_bytes(normal.document)) - 200
    capped, _ = build_for_request(dataclasses.replace(request, max_bundle_bytes=cap))
    assert capped.document["state"] == "complete"
    assert capped.document["truncated"] is True
    assert capped.document["truncationReason"] == "diff_text_clamped"
    payload = {key: value for key, value in capped.document.items() if key != "bundleDigest"}
    assert len(canonical_json_bytes(payload)) <= cap
    # Nothing was dropped: same items, same catalog records, only the diff text shrinks.
    assert [one["worklistItemId"] for one in capped.document["linkedItems"]] == [
        one["worklistItemId"] for one in normal.document["linkedItems"]
    ]
    assert capped.document["invariantCatalog"] == normal.document["invariantCatalog"]
    capped_hunk = capped.document["linkedItems"][0]["hunks"][0]
    normal_hunk = normal.document["linkedItems"][0]["hunks"][0]
    assert capped_hunk["diffTruncated"] is True
    assert len(capped_hunk["diffText"]) < len(normal_hunk["diffText"])


def test_metadata_over_the_byte_cap_is_incomplete_never_a_quiet_drop(world: World) -> None:
    candidate = world.code_commit({REVIEW: _edited_review()})
    request = _request(world.code, world.code_base, candidate, world.memory, world.memory_base)
    built, _ = build_for_request(dataclasses.replace(request, max_bundle_bytes=256))
    assert built.document["state"] == "incomplete"
    assert built.document["truncated"] is False
    assert built.document["linkedItems"] == []
    assert built.document["incomplete"][0]["input"] == "bundle metadata"


def test_the_bundle_is_byte_identical_across_runs(world: World) -> None:
    candidate = world.code_commit({REVIEW: _edited_review()})
    first, _ = build_for_request(
        _request(world.code, world.code_base, candidate, world.memory, world.memory_base)
    )
    second, _ = build_for_request(
        _request(world.code, world.code_base, candidate, world.memory, world.memory_base)
    )
    assert first.json_bytes == second.json_bytes
    assert first.markdown_bytes == second.markdown_bytes
    assert first.digest == second.digest


def test_an_unreadable_worklist_answers_an_explicit_incomplete_bundle(world: World) -> None:
    # A base revision no repository holds makes C unreadable: the bundle names it and drops nothing
    # silently into a complete answer.
    request = BundleRequest(
        code_repository=world.code,
        base=world.code_base,
        candidate="deadbeef",
        code_worktree=None,
        memory_repository=world.memory,
        memory_base=world.memory_base,
        memory_candidate="HEAD",
        owner="260928-MIK-L99",
    )
    built, _ = build_for_request(request)
    assert built.document["state"] == "incomplete"
    assert built.document["linkedItems"] == []
    assert built.document["unexplainedHunks"] == []
    assert built.document["incomplete"]


# --------------------------------------------------------------------------------------------------
# Read-only boundaries
# --------------------------------------------------------------------------------------------------


def test_a_bundle_writes_no_repository_object_and_no_worklist(world: World, tmp_path: Path) -> None:
    candidate = world.code_commit({REVIEW: _edited_review()})
    code_objects = _objects(world.code)
    before_memory = _objects(world.memory)
    coord = tmp_path / "coordination"

    built, _ = build_for_request(
        _request(world.code, world.code_base, candidate, world.memory, world.memory_base)
    )

    assert built.document["state"] == "complete"
    assert code_objects and before_memory  # neither census is vacuous
    assert _objects(world.code) == code_objects
    assert _objects(world.memory) == before_memory
    assert not (coord / "runtime").exists()
    assert not (world.memory.parent / WORKLIST_FILE_NAME).exists()


def test_a_dirty_code_worktree_is_captured_into_scratch_and_leaves_no_object(
    world: World, tmp_path: Path
) -> None:
    (world.code / REVIEW).write_text(_edited_review(), encoding="utf-8")
    before = _objects(world.code)
    built, meta = build_for_request(
        _request(
            world.code,
            world.code_base,
            None,
            world.memory,
            world.memory_base,
            code_worktree=world.code,
        )
    )
    assert built.document["state"] == "complete"
    assert meta["codeState"] == "working-tree"
    assert _objects(world.code) == before
    # The captured tree is the working tree's content, not HEAD.
    touched = next(
        one for one in built.document["linkedItems"] if one["invariantId"] == "INV-AAAAAA"
    )
    assert touched["hunks"][0]["diffText"]


def test_the_leaf_contract_route_publishes_under_reports_and_never_persists_the_worklist(
    leaf: Leaf, tmp_path: Path
) -> None:
    (leaf.code / "pkg/a.py").write_text(
        "def land(value):\n    return value + 0\n\n\ndef keep():\n    return 1\n",
        encoding="utf-8",
    )
    contract = leaf.contract()
    before = _objects(leaf.code)
    answer = run_curation_bundle_view(
        BundleRequest(contract_path=contract), directory=tmp_path / "reports"
    )
    assert answer["state"] == "view"
    payload = answer["payload"]
    assert payload["state"] == "complete"
    assert payload["gitMeta"]["persistedWorklistStatus"] == "absent"
    assert Path(payload["report"]).is_file()
    assert Path(payload["markdownReport"]).is_file()
    assert Path(payload["report"]).name.startswith("knowledge-curation-bundle-")
    assert Path(payload["markdownReport"]).name.endswith(".md")
    assert _objects(leaf.code) == before
    assert not (contract.parent / WORKLIST_FILE_NAME).exists()


def test_a_missing_contract_and_a_non_leaf_contract_are_invalid_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = run_curation_bundle_view(
        BundleRequest(contract_path=tmp_path / "absent.md"), directory=tmp_path / "out"
    )
    assert missing["refusalCode"] == "invalid-input"
    assert not (tmp_path / "out").exists()
    monkeypatch.setattr(
        "agents_remember.application.knowledge_curation_bundle.view.load_contract",
        lambda path: SimpleNamespace(kind="master"),
    )
    not_leaf = run_curation_bundle_view(
        BundleRequest(contract_path=tmp_path / "present.md"), directory=tmp_path / "out"
    )
    assert not_leaf["refusalCode"] == "invalid-input"
    assert "names a master contract" in not_leaf["refusalDetail"]


def test_the_mounted_account_is_admitted_and_read_through_the_contract(
    leaf: Leaf, tmp_path: Path
) -> None:
    mutable = pytest.MonkeyPatch()
    calls: list[str] = []

    def _never_select(*args: Any, **kwargs: Any) -> Any:
        calls.append("select")
        raise AssertionError("the bundle must not select a derived index")

    mutable.setattr("agents_remember.mcp.tools.knowledge._select", _never_select)
    try:
        contract = leaf.contract()
        request = ReadToolRequest(
            memory_root=str(leaf.memory),
            view=BUNDLE_VIEW,
            contract_path=str(contract),
        )
        body = knowledge_read_payload(
            request,
            workspace_root=str(leaf.root),
            coordination_root=str(leaf.root / "coordination"),
        )
    finally:
        mutable.undo()
    assert BUNDLE_VIEW in _ADMITTED_VIEWS
    assert calls == []
    assert body["view"] == BUNDLE_VIEW
    assert body["state"] == "view"
    assert body["payload"]["state"] == "complete"


def _tree_digest(root: Path) -> str:
    """A content digest of every tracked-or-not file outside ``.git``, for a no-write proof."""

    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file() or ".git" in path.relative_to(root).parts:
            continue
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def test_the_mounted_route_reads_a_dirty_code_worktree_without_writing_its_repository(
    leaf: Leaf,
) -> None:
    (leaf.code / "pkg/a.py").write_text(
        "def land(value):\n    return value - 1\n\n\ndef keep():\n    return 1\n",
        encoding="utf-8",
    )
    code_objects = _objects(leaf.code)
    memory_objects = _objects(leaf.memory)
    code_digest = _tree_digest(leaf.code)
    memory_digest = _tree_digest(leaf.memory)
    body = knowledge_read_payload(
        ReadToolRequest(
            memory_root=str(leaf.memory),
            view=BUNDLE_VIEW,
            contract_path=str(leaf.contract()),
        ),
        workspace_root=str(leaf.root),
        coordination_root=str(leaf.root / "coordination"),
    )
    assert body["state"] == "view"
    assert body["payload"]["gitMeta"]["codeState"] == "working-tree"
    assert body["payload"]["state"] == "complete"
    assert _objects(leaf.code) == code_objects
    assert _objects(leaf.memory) == memory_objects
    assert _tree_digest(leaf.code) == code_digest
    assert _tree_digest(leaf.memory) == memory_digest
    assert not (leaf.root / "coordination" / "runtime").exists()
    assert not (leaf.task_root / "enclosures" / "260928-mik-l99" / WORKLIST_FILE_NAME).exists()


def test_added_files_and_top_insertions_keep_exact_single_newline_diff_text(world: World) -> None:
    candidate = world.code_commit(
        {
            REVIEW: "import os\n\n" + REVIEW_V1,
            "pkg/added.py": "line1\nline2\nline3\n",
        }
    )
    built, _ = build_for_request(
        _request(world.code, world.code_base, candidate, world.memory, world.memory_base)
    )
    texts = [str(one.get("diffText") or "") for one in built.document["unexplainedHunks"]]
    texts += [
        str(hunk.get("diffText") or "")
        for one in built.document["linkedItems"]
        for hunk in one.get("hunks") or ()
    ]
    joined = "\n".join(texts)
    assert "+line1\n+line2\n+line3" in joined
    assert "\n\n+line1" not in joined and "+line1\n\n+line2" not in joined
    top = next(text for text in texts if "+import os" in text)
    assert ' """Review."""' in top


def test_the_markdown_names_every_hunk_and_groups_clusters_and_moves() -> None:
    bundle = {
        "state": "complete",
        "gitMeta": {"owner": "leaf"},
        "summary": {},
        "invariantCatalog": {},
        "familyCatalog": {},
        "truncated": False,
        "incomplete": [],
        "unexplainedHunks": [
            {
                "subject": "hunk:pkg/a.py@sha256:aaa..sha256:bbb",
                "worklistItemId": "unexplained-a",
                "path": "pkg/a.py",
                "status": "modified",
                "coverageState": "uncovered",
                "admits": [],
                "identicalGroupId": f"group-{index}",
                "diffText": "@@ -1 +1 @@\n-x\n+y\n",
            }
            for index in (0, 1)
        ],
        "linkedItems": [
            {
                "invariantId": "INV-AAAAAA",
                "worklistItemKind": "touched_invariant",
                "worklistItemId": "item-a",
                "hunks": [],
                "anchors": [{"entryId": "INV-AAAAAA", "uniqueMatch": {"path": "pkg/a.py"}}],
            }
        ],
    }
    markdown = render_curation_bundle_markdown(bundle)
    assert "- hunk [H1] `pkg/a.py`" in markdown
    assert "hunk:pkg/a.py@sha256:aaa..sha256:bbb" not in markdown
    assert "hunk `None`" not in markdown
    assert "## Identical-change clusters" in markdown
    assert "## Moved invariants (unique match)" in markdown


def test_a_stale_invariant_links_with_no_hunks(world: World) -> None:
    moved_base = world.code_commit({REVIEW: REVIEW_V1.replace("value * 2", "value * 3")})
    world.memory_commit(world.sidecars(moved_base, ENTRIES), moved_base)
    built, _ = build_for_request(
        _request(world.code, moved_base, moved_base, world.memory, world.memory_base)
    )
    stale = next(
        one for one in built.document["linkedItems"] if one["worklistItemKind"] == "stale_invariant"
    )
    assert stale["hunks"] == []
    assert stale["hasDiffHunks"] is False
    assert stale["anchors"]


def test_two_bundles_of_one_worklist_differ_only_after_the_worklist_digest(world: World) -> None:
    candidate = world.code_commit({REVIEW: _edited_review()})
    first, first_meta = build_for_request(
        _request(world.code, world.code_base, candidate, world.memory, world.memory_base)
    )
    second, second_meta = build_for_request(
        dataclasses.replace(
            _request(world.code, world.code_base, candidate, world.memory, world.memory_base),
            owner="another-owner",
        )
    )
    assert first_meta["worklistDigest"] == second_meta["worklistDigest"]
    assert first.digest != second.digest
    assert first.markdown_bytes != second.markdown_bytes


def test_the_leaf_route_runs_the_exact_leaf_worklist_and_reports_it_current(
    leaf: Leaf, tmp_path: Path
) -> None:
    (leaf.code / "pkg/a.py").write_text(
        "def land(value):\n    return value + 0\n\n\ndef keep():\n    return 1\n",
        encoding="utf-8",
    )
    contract_path = leaf.contract()
    contract = load_contract(contract_path)
    expected = leaf_worklist(contract, persist=True)
    assert expected is not None and expected["state"] == "complete"
    answer = run_curation_bundle_view(
        BundleRequest(contract_path=contract_path), directory=tmp_path / "reports"
    )
    payload = answer["payload"]
    assert payload["state"] == "complete"
    # The digest, the item set and the persisted-status read all agree with leaf_worklist.
    assert payload["gitMeta"]["worklistDigest"] == expected["digest"]
    assert payload["gitMeta"]["persistedWorklistDigest"] == expected["digest"]
    assert payload["gitMeta"]["persistedWorklistStatus"] == "matches"
    kinds = {one["kind"] for one in expected["items"]}
    assert payload["summary"]["linkedItemCount"] == sum(
        1 for one in expected["items"] if one["kind"] in {"touched_invariant", "stale_invariant"}
    )
    assert "touched_invariant" in kinds


def test_the_leaf_route_reports_a_different_persisted_worklist_as_stale(
    leaf: Leaf, tmp_path: Path
) -> None:
    contract_path = leaf.contract()
    stale = contract_path.parent / WORKLIST_FILE_NAME
    stale.write_text(json.dumps({"digest": "sha256:" + "0" * 64}), encoding="utf-8")
    answer = run_curation_bundle_view(
        BundleRequest(contract_path=contract_path), directory=tmp_path / "reports"
    )
    assert answer["payload"]["gitMeta"]["persistedWorklistStatus"] == "stale"
    assert answer["payload"]["gitMeta"]["persistedWorklistDigest"] == "sha256:" + "0" * 64


def test_a_missing_or_non_leaf_contract_refuses_invalid_input_without_memoryroot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = knowledge_read_payload(
        ReadToolRequest(view=BUNDLE_VIEW, contract_path=str(tmp_path / "absent.md")),
        workspace_root=None,
        coordination_root=None,
    )
    assert missing["state"] == "refused"
    assert missing["refusalCode"] == "invalid-input"
    monkeypatch.setattr(
        "agents_remember.application.knowledge_curation_bundle.view.load_contract",
        lambda path: SimpleNamespace(kind="master"),
    )
    not_leaf = knowledge_read_payload(
        ReadToolRequest(view=BUNDLE_VIEW, contract_path=str(tmp_path / "present.md")),
        workspace_root=None,
        coordination_root=None,
    )
    assert not_leaf["refusalCode"] == "invalid-input"
    assert "names a master contract" in not_leaf["refusalDetail"]


def test_an_unknown_view_still_refuses_unknown_view(leaf: Leaf) -> None:
    body = knowledge_read_payload(
        ReadToolRequest(memory_root=str(leaf.memory), view="not_a_view"),
        workspace_root=str(leaf.root),
        coordination_root=None,
    )
    assert body["state"] == "refused"
    assert body["refusalCode"] == "unknown_view"


def test_the_view_refuses_without_a_contract_path(leaf: Leaf) -> None:
    body = knowledge_read_payload(
        ReadToolRequest(memory_root=str(leaf.memory), view=BUNDLE_VIEW),
        workspace_root=str(leaf.root),
        coordination_root=str(leaf.root / "coordination"),
    )
    assert body["refusalCode"] == "invalid-input"
    assert "contractPath" in body["refusalDetail"]


# --------------------------------------------------------------------------------------------------
# The command line
# --------------------------------------------------------------------------------------------------


def _cli_args(bundle_dir: Path, **overrides: Any) -> argparse.Namespace:
    values = {
        "contract": None,
        "code": None,
        "base": None,
        "candidate": None,
        "code_worktree": None,
        "memory": None,
        "memory_base": None,
        "memory_candidate": None,
        "memory_worktree": None,
        "maintenance_scope": False,
        "owner": "260928-MIK-L99",
        "output": None,
        "cache_dir": None,
        "coordination_root": None,
        "bundle_dir": bundle_dir,
        "no_persist": False,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def test_the_cli_bundle_dir_writes_the_same_complete_pair(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    candidate = world.code_commit({REVIEW: _edited_review()})
    args = _cli_args(
        tmp_path / "out",
        code=world.code,
        base=world.code_base,
        candidate=candidate,
        memory=world.memory,
        memory_base=world.memory_base,
        memory_candidate="HEAD",
    )
    assert knowledge_worklist.run(args) == 0
    printed = json.loads(capsys.readouterr().out)
    bundle = json.loads((tmp_path / "out" / "curation-bundle.json").read_text(encoding="utf-8"))
    assert bundle["state"] == "complete"
    assert printed["bundleDigest"] == bundle["bundleDigest"]
    assert (tmp_path / "out" / "curation-bundle.md").is_file()


def test_the_cli_code_worktree_writes_no_repository_object(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (world.code / REVIEW).write_text(_edited_review(), encoding="utf-8")
    before = _objects(world.code)
    args = _cli_args(
        tmp_path / "out",
        code=world.code,
        base=world.code_base,
        code_worktree=world.code,
        memory=world.memory,
        memory_base=world.memory_base,
        memory_candidate="HEAD",
    )
    assert knowledge_worklist.run(args) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["state"] == "complete"
    assert _objects(world.code) == before


def test_the_cli_contract_bundle_dir_publishes_the_view_pair(
    leaf: Leaf, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (leaf.code / "pkg/a.py").write_text(
        "def land(value):\n    return value - 2\n\n\ndef keep():\n    return 1\n",
        encoding="utf-8",
    )
    contract_path = leaf.contract()
    args = argparse.Namespace(
        contract=contract_path,
        code=None,
        base=None,
        candidate=None,
        code_worktree=None,
        memory=None,
        memory_base=None,
        memory_candidate=None,
        memory_worktree=None,
        maintenance_scope=False,
        owner=None,
        output=None,
        cache_dir=None,
        coordination_root=None,
        bundle_dir=tmp_path / "out",
        no_persist=False,
    )
    assert knowledge_worklist.run(args) == 0
    printed = json.loads(capsys.readouterr().out)
    document = json.loads((tmp_path / "out" / "curation-bundle.json").read_text())
    assert document["bundleDigest"] == printed["bundleDigest"]
    expected = leaf_worklist(load_contract(contract_path), persist=False)
    assert expected is not None
    assert document["gitMeta"]["worklistDigest"] == expected["digest"]


def test_the_cli_no_persist_leaves_the_enclosure_worklist_alone(
    leaf: Leaf, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = leaf.contract()
    args = argparse.Namespace(
        contract=contract,
        code=None,
        base=None,
        candidate=None,
        code_worktree=None,
        memory=None,
        memory_base=None,
        memory_candidate=None,
        memory_worktree=None,
        maintenance_scope=False,
        owner=None,
        output=None,
        cache_dir=None,
        coordination_root=None,
        bundle_dir=None,
        no_persist=True,
    )
    assert knowledge_worklist.run(args) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "complete"
    assert not (contract.parent / WORKLIST_FILE_NAME).exists()


# --------------------------------------------------------------------------------------------------
# Catalog lifecycle status and Markdown clamping end-to-end
# --------------------------------------------------------------------------------------------------


def _catalog_record_json(
    record_id: str,
    *,
    kind: str,
    status: str | None,
    revision: int = 1,
    title: str = "Rule title",
) -> str:
    if kind == "family":
        doc: dict[str, Any] = {
            "schema": "ar-family/v1",
            "id": record_id,
            "revision": revision,
            "title": title,
            "guarantee": "Family guarantee holds.",
            "members": ["INV-AAAAAA", "INV-BBBBBB"],
            "routes": ["pkg"],
            "admission": "legacy-unassessed",
            "origin": ORIGIN,
        }
    else:
        doc = {
            "schema": "ar-invariant/v1",
            "id": record_id,
            "revision": revision,
            "title": title,
            "statement": "Refuse unlisted paths.",
            "applicability": "Every review path.",
            "conditions": ["Path is checked before read."],
            "exclusions": ["Synthetic fixtures."],
            "supersedes": [],
            "admission": "legacy-unassessed",
            "origin": ORIGIN,
        }
    if status is not None:
        doc["status"] = status
    return canonical_text(doc)


def test_catalog_status_is_candidate_first_strips_legacy_words_and_renders_inline_prose(
    world: World,
) -> None:
    candidate_code = world.code_commit(
        {
            REVIEW: _edited_review().replace("return value + 1", "return value + 2"),
        }
    )
    # Base has legacy "accepted" on all records; candidate sets "proposed" on INV-BBBBBB (must strip
    # to None) and retires INV-AAAAAA + FAM-F00001 (must surface candidate-first as "retired").
    world.memory_commit(
        {
            "knowledge/invariants/INV-AAAAAA-rule.json": _catalog_record_json(
                "INV-AAAAAA", kind="invariant", status="retired", revision=2, title="Retired guard"
            ),
            "knowledge/invariants/INV-BBBBBB-rule.json": _catalog_record_json(
                "INV-BBBBBB", kind="invariant", status="proposed", revision=2, title="Live rule"
            ),
            "knowledge/families/FAM-F00001-group.json": _catalog_record_json(
                "FAM-F00001", kind="family", status="retired", revision=2, title="Retired family"
            ),
        },
        candidate_code,
    )
    built, _ = build_for_request(
        _request(world.code, world.code_base, candidate_code, world.memory, world.memory_base)
    )
    inv_cat = built.document["invariantCatalog"]
    fam_cat = built.document["familyCatalog"]
    assert inv_cat["INV-AAAAAA"]["status"] == "retired"
    assert inv_cat["INV-AAAAAA"]["recordPath"] == "knowledge/invariants/INV-AAAAAA-rule.json"
    assert inv_cat["INV-BBBBBB"]["status"] is None
    assert fam_cat["FAM-F00001"]["status"] == "retired"
    assert fam_cat["FAM-F00001"]["recordPath"] == "knowledge/families/FAM-F00001-group.json"

    md = built.markdown
    assert "### INV-AAAAAA r2 — touched_invariant (1 hunks) [retired]" in md
    assert "### INV-BBBBBB r2 — touched_invariant (1 hunks)\n" in md
    assert "- record: `knowledge/invariants/INV-AAAAAA-rule.json`" in md
    assert "- title: Retired guard" in md
    assert "- statement: Refuse unlisted paths." in md
    assert "- applicability: Every review path." in md
    assert "- conditions: Path is checked before read." in md
    assert "- exclusions: Synthetic fixtures." in md
    assert "### Invariants" not in md
    assert "`FAM-F00001` r2 — Retired family [retired]; reached by:" in md
    assert "  - record: `knowledge/families/FAM-F00001-group.json`" in md
    assert "guarantee: Family guarantee holds." in md
    assert "[accepted]" not in md and "[proposed]" not in md


def test_giant_hunk_clamps_in_markdown_only_with_recomputable_digest(world: World) -> None:
    big_body = REVIEW_V1.replace(
        "    return path not in LISTED\n",
        "".join(f"    # padding line {i:03d} {'p' * 55}\n" for i in range(90))
        + "    return path not in LISTED\n",
    )
    candidate = world.code_commit({REVIEW: big_body})
    first, _ = build_for_request(
        _request(world.code, world.code_base, candidate, world.memory, world.memory_base)
    )
    second, _ = build_for_request(
        _request(world.code, world.code_base, candidate, world.memory, world.memory_base)
    )
    assert first.json_bytes == second.json_bytes
    assert first.markdown_bytes == second.markdown_bytes
    hunk_json = first.document["linkedItems"][0]["hunks"][0]
    assert hunk_json["diffTruncated"] is False
    assert len(hunk_json["diffText"].encode("utf-8")) > DEFAULT_MAX_MD_HUNK_BYTES
    assert f"[diff preview clamped at {DEFAULT_MAX_MD_HUNK_BYTES}/" in first.markdown
    payload = json.loads(first.json_bytes)
    digest = payload.pop("bundleDigest")
    body = first.markdown.split("\n", 1)[1]
    assert prefixed_sha256_digest({"json": payload, "markdown": body}) == digest
