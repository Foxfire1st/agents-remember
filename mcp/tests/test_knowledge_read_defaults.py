"""Focused tests for ``knowledge_read``'s optional memory root and per-view compact defaults.

The read's memory root may be named by ``memoryRoot``, a leaf ``contractPath``, or a
configured ``repo_id``; the payload resolves it before any view runs, refuses a bare
``repo_id`` inside a leaf enclosure, and treats blank selectors as omitted. ``compact``
defaults to the view's scanning shape (``impact``/``dependent``) and an explicit value
always wins; ``view="record", compact=true`` bounds a large invariant's timeline and
entry documents while keeping its identities, paths, locators and states.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from agents_remember.application.knowledge_read_defaults import (
    COMPACT_BY_DEFAULT,
    effective_compact,
)
from agents_remember.kernel.primitives.runtime_config import RepositoryScope
from agents_remember.mcp.tools.knowledge import knowledge_read_payload
from agents_remember.mcp.tools.knowledge_views.read_request import ReadToolRequest
from agents_remember.mcp.tools.knowledge_views.record_compact import (
    COMPACT_LOCATION_ENTRIES,
    COMPACT_LOCATIONS,
    COMPACT_MEMBERS,
    COMPACT_MOVED_LINKS,
    COMPACT_STANDS_ON,
    bound_record_lists,
)
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.models.knowledge_files.documents import (
    file_sidecar_path,
    record_path,
)
from agents_remember.models.tokens import count_response_tokens
from knowledge_index_test_support import anchor, commit_all, init_repository
from test_knowledge_currentness import LINES, NOTES, REVIEW, TESTS, World, _anchor, git
from test_knowledge_paging import FAMILY, SEED_PATH, write_family_tree

ORIGIN = {"task": "261112-KNO", "leaf": "261112-KNO-L7"}
VIEWS = (
    "source_context",
    "invariant",
    "family",
    "record",
    "records",
    "impact",
    "search",
    "weakness",
    "dependent",
    "writers",
    "consolidation_proposal",
)


def _enclosure(tmp_path: Path) -> Path:
    """A worktree-group directory carrying the leaf enclosure manifest."""

    group = tmp_path / "group"
    (group / ".lifecycle").mkdir(parents=True)
    (group / ".lifecycle" / "enclosure-manifest.json").write_text(
        json.dumps({"contractPath": str(tmp_path / "series-contract.md")}),
        encoding="utf-8",
    )
    return group


def _write_json(root: Path, rel: str, payload: dict[str, Any]) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(canonical_text(payload), encoding="utf-8")


def _scope(world: World) -> dict[str, RepositoryScope]:
    return {
        "demo": RepositoryScope(repo_id="demo", path=world.code, memory_root=world.memory),
    }


def _read(
    world: World,
    *,
    workspace_root: Path | str | None = None,
    repositories: dict[str, RepositoryScope] | None = None,
    **fields: Any,
) -> dict[str, Any]:
    return knowledge_read_payload(
        ReadToolRequest(**fields),
        workspace_root=str(workspace_root or world.root),
        coordination_root=str(world.root),
        repositories=repositories,
    )


def _contract(
    tmp_path: Path,
    world: World,
    *,
    memory_worktree: bool = True,
) -> Path:
    """A minimal loadable leaf contract binding this fixture's pair."""

    code_base = git(world.code, "rev-parse", "HEAD")
    memory_base = git(world.memory, "rev-parse", "HEAD")
    memory = (
        "memory:\n"
        "  mode: external\n"
        f"  repo_path: {world.memory}\n"
        "  source_branch: main\n"
        "  work_branch: leaf\n"
        f"  base_commit: {memory_base}\n"
        f"  worktree: {world.memory}\n"
        f"  ledger: {world.memory / 'memory.md'}\n"
        if memory_worktree
        else "memory:\n  mode: disabled\n"
    )
    memory_mode = "external" if memory_worktree else "disabled"
    path = tmp_path / "series-contract.md"
    path.write_text(
        "---\n"
        "schema: ar-series-contract/v1\n"
        "schemaVersion: 1.0\n"
        "kind: leaf\n"
        "task_id: 261112-KNO\n"
        "task_name: 261112_knowledge-tools\n"
        "repo_name: agents-remember\n"
        "workflow_kind: light-task\n"
        f"memory_mode: {memory_mode}\n"
        "coordination:\n"
        f"  root: {tmp_path / 'coordination'}\n"
        f"  task_root: {tmp_path}\n"
        f"  task_artifact: {tmp_path / 'task.md'}\n"
        f"  worktree_group: {tmp_path / 'group'}\n"
        "  leaf_id: 261112-KNO-L7\n"
        "code:\n"
        f"  repo_path: {world.code}\n"
        "  source_branch: main\n"
        "  work_branch: leaf\n"
        f"  base_commit: {code_base}\n"
        f"  worktree: {world.code}\n"
        f"{memory}"
        "human_review:\n"
        "  status: pending-review\n"
        "  approved_for_commit: no\n"
        "closeout:\n"
        "  status: not-started\n"
        "integration:\n"
        "  status: not-started\n"
        "  cleanup: pending\n"
        "---\n",
        encoding="utf-8",
    )
    return path


# --------------------------------------------------------------------------------------------------
# The compact default
# --------------------------------------------------------------------------------------------------


def test_effective_compact_names_each_view_default_and_honours_explicit_values() -> None:
    assert set(COMPACT_BY_DEFAULT) == {"impact", "dependent"}
    for view in VIEWS:
        assert effective_compact(view, None) is (view in COMPACT_BY_DEFAULT), view
        assert effective_compact(view, True) is True, view
        assert effective_compact(view, False) is False, view


def test_impact_defaults_compact_and_explicit_false_returns_full_rows(tmp_path: Path) -> None:
    world = World(tmp_path / "impact-world")
    repos = _scope(world)

    default = _read(
        world, view="impact", memory_root=str(world.memory), files=(REVIEW,), repositories=repos
    )
    assert default["state"] == "view", default
    assert default["payload"]["compact"] is True
    family = next(row for row in default["payload"]["families"] if row["rules"])
    assert all(isinstance(rule, str) for rule in family["rules"])

    full = _read(
        world,
        view="impact",
        memory_root=str(world.memory),
        files=(REVIEW,),
        compact=False,
        repositories=repos,
    )
    assert full["state"] == "view", full
    assert full["payload"]["compact"] is False
    family = next(row for row in full["payload"]["families"] if row["rules"])
    assert all(isinstance(rule, dict) for rule in family["rules"])


def test_dependent_defaults_compact_and_explicit_false_returns_full_rows(tmp_path: Path) -> None:
    world = World(tmp_path / "dependent-world")
    _add_dependent(world)
    repos = _scope(world)

    compact = _read(
        world,
        view="dependent",
        memory_root=str(world.memory),
        stale_only=True,
        repositories=repos,
    )
    assert compact["state"] == "view", compact
    assert [row["id"] for row in compact["rows"]] == ["DPD-KN8001"]
    row = compact["rows"][0]
    assert row["deferred"] is True
    assert row["conditionTask"] == "261112-KNO-L7"
    assert "0" * 40 not in str(compact)
    assert "movingCommitUnknown" not in str(compact)

    full = _read(
        world,
        view="dependent",
        memory_root=str(world.memory),
        stale_only=True,
        compact=False,
        repositories=repos,
    )
    assert full["state"] == "view", full
    row = full["rows"][0]
    assert row["state"] == "deferred"
    assert "deferrals" in row
    # Full rows keep the recorded confirmation and the moved-link documents compact rows omit.
    assert "confirmed" in row


def test_record_keeps_the_full_shape_when_compact_is_omitted(tmp_path: Path) -> None:
    world = World(tmp_path / "record-default-world")
    _add_timeline_invariant(world)
    default = _read(
        world,
        view="record",
        memory_root=str(world.memory),
        record_id="INV-KN9001",
        repositories=_scope(world),
    )
    assert default["state"] == "view", default
    assert len(default["timeline"]["events"]) > 5
    assert any("before" in event or "document" in event for event in default["timeline"]["events"])


# --------------------------------------------------------------------------------------------------
# Optional memoryRoot
# --------------------------------------------------------------------------------------------------


def test_contract_path_resolves_the_leaf_memory_root_and_pairs_its_code(tmp_path: Path) -> None:
    world = World(tmp_path / "contract-world")
    contract = _contract(tmp_path, world)

    answer = _read(world, view="weakness", contract_path=str(contract), repositories=_scope(world))
    assert answer["state"] == "view", answer
    assert answer["memoryRoot"] == str(world.memory)

    impact = _read(
        world,
        view="impact",
        contract_path=str(contract),
        files=(REVIEW,),
        repositories=_scope(world),
    )
    assert impact["state"] == "view", impact
    assert impact["payload"]["codePairing"]["paired"] is True
    assert Path(impact["payload"]["codePairing"]["repositoryRoot"]) == world.code


def test_repo_id_resolves_the_configured_memory_root(tmp_path: Path) -> None:
    world = World(tmp_path / "repo-id-world")
    answer = _read(
        world,
        view="weakness",
        repo_id="demo",
        workspace_root=tmp_path / "projects",
        repositories=_scope(world),
    )
    assert answer["state"] == "view", answer
    assert answer["memoryRoot"] == str(world.memory)


def test_explicit_memory_root_wins_over_contract_and_repo_id(tmp_path: Path) -> None:
    world = World(tmp_path / "explicit-world")
    answer = _read(
        world,
        view="weakness",
        memory_root=str(world.memory),
        contract_path=str(tmp_path / "missing-contract.md"),
        repo_id="no-such-repository",
        workspace_root=_enclosure(tmp_path),
        repositories=_scope(world),
    )
    assert answer["state"] == "view", answer
    assert answer["memoryRoot"] == str(world.memory)


def test_leaf_enclosure_refuses_a_bare_repo_id(tmp_path: Path) -> None:
    world = World(tmp_path / "enclosure-world")
    # The enclosure manifest sits at the worktree group: next to the code worktree
    # (its parent) and next to a memory worktree of the same group.
    group = world.code.parent
    (group / ".lifecycle").mkdir()
    (group / ".lifecycle" / "enclosure-manifest.json").write_text(
        json.dumps({"contractPath": str(tmp_path / "series-contract.md")}),
        encoding="utf-8",
    )
    nested = group / "code-worktree"
    nested.mkdir()

    for workspace in (group, nested, world.code):
        answer = _read(
            world,
            view="weakness",
            repo_id="demo",
            workspace_root=workspace,
            repositories=_scope(world),
        )
        assert answer["state"] == "refused", (workspace, answer)
        assert answer["refusalCode"] == "selected_input_unavailable"
        assert "repo_id 'demo'" in answer["refusalDetail"]
        assert "contractPath" in answer["refusalDetail"]


def test_unloadable_or_rootless_contract_is_refused_with_its_path(tmp_path: Path) -> None:
    world = World(tmp_path / "bad-contract-world")
    missing = tmp_path / "missing-contract.md"
    answer = _read(world, view="weakness", contract_path=str(missing), repositories=_scope(world))
    assert answer["refusalCode"] == "selected_input_unavailable", answer
    assert str(missing) in answer["refusalDetail"]
    assert "cause" not in answer["refusalDetail"] or "cannot be loaded" in answer["refusalDetail"]

    rootless = _contract(tmp_path, world, memory_worktree=False)
    answer = _read(world, view="weakness", contract_path=str(rootless), repositories=_scope(world))
    assert answer["refusalCode"] == "selected_input_unavailable", answer
    assert "memory_worktree" in answer["refusalDetail"]


def test_unknown_repo_id_and_no_selection_are_refused(tmp_path: Path) -> None:
    world = World(tmp_path / "refusal-world")
    unknown = _read(
        world,
        view="weakness",
        repo_id="no-such-repository",
        workspace_root=tmp_path / "projects",
        repositories=_scope(world),
    )
    assert unknown["refusalCode"] == "selected_input_unavailable", unknown
    assert "no-such-repository" in unknown["refusalDetail"]

    omitted = _read(world, view="weakness", workspace_root=tmp_path / "projects")
    assert omitted["refusalCode"] == "invalid-input", omitted
    assert "memoryRoot" in omitted["refusalDetail"]
    assert "contractPath" in omitted["refusalDetail"]
    assert "repo_id" in omitted["refusalDetail"]


def test_blank_selectors_count_as_omitted(tmp_path: Path) -> None:
    world = World(tmp_path / "blank-world")
    all_blank = _read(
        world,
        view="weakness",
        memory_root="   ",
        contract_path=" ",
        repo_id="\t",
        workspace_root=tmp_path / "projects",
        repositories=_scope(world),
    )
    assert all_blank["refusalCode"] == "invalid-input", all_blank

    resolved = _read(
        world,
        view="weakness",
        memory_root="   ",
        repo_id="demo",
        workspace_root=tmp_path / "projects",
        repositories=_scope(world),
    )
    assert resolved["state"] == "view", resolved
    assert resolved["memoryRoot"] == str(world.memory)


def test_resolved_root_answers_identically_to_the_explicit_root(tmp_path: Path) -> None:
    world = World(tmp_path / "parity-world")
    repos = _scope(world)
    fields: dict[str, Any] = {"view": "invariant", "record_id": "INV-AAAAAA"}
    explicit = _read(world, memory_root=str(world.memory), repositories=repos, **fields)
    resolved = _read(world, repo_id="demo", repositories=repos, **fields)
    assert explicit["state"] == resolved["state"] == "view"
    assert explicit["payload"] == resolved["payload"]
    assert explicit["memoryTree"] == resolved["memoryTree"]
    # A configured memory root is the server's own checkout: locations stay absolute.
    assert explicit["payload"]["rows"][0]["location"]["file"].startswith("/")


def test_relative_locations_use_the_resolved_root_and_configured_repositories(
    tmp_path: Path,
) -> None:
    world = World(tmp_path / "relative-world")
    other = tmp_path / "other-memory"
    other.mkdir()
    repos = {"other": RepositoryScope(repo_id="other", path=world.code, memory_root=other)}

    relative = _read(
        world,
        view="invariant",
        record_id="INV-AAAAAA",
        memory_root=str(world.memory),
        repositories=repos,
    )
    assert relative["state"] == "view", relative
    assert not relative["payload"]["rows"][0]["location"]["file"].startswith("/")

    # The same root, resolved through the request rather than supplied, is the same read.
    resolved = _read(
        world,
        view="invariant",
        record_id="INV-AAAAAA",
        repo_id="demo",
        repositories=_scope(world),
    )
    assert resolved["payload"]["rows"][0]["location"]["file"].startswith("/")


def test_continuation_pages_pair_the_same_code_tree_under_a_resolved_root(
    tmp_path: Path,
) -> None:
    code, memory = _paired_family(tmp_path, 25)
    repos = {
        "demo": RepositoryScope(repo_id="demo", path=code, memory_root=memory),
    }
    requested = tuple(f"INV-P{number:05d}" for number in range(25))
    collected: list[str] = []
    cursor: str | None = None
    tree_ids: set[str] = set()
    pages = 0
    while True:
        page = knowledge_read_payload(
            ReadToolRequest(
                view="records", repo_id="demo", record_ids=requested, continuation=cursor
            ),
            workspace_root=str(tmp_path / "projects"),
            coordination_root=str(tmp_path),
            repositories=repos,
        )
        assert page["state"] == "view", page
        pages += 1
        tree_ids.add(page["payload"]["codePairing"]["codeTreeId"])
        collected.extend(row["id"] for row in page["payload"]["records"])
        cursor = page.get("continuation")
        if cursor is None:
            break
    assert pages > 1
    assert len(tree_ids) == 1
    assert sorted(collected) == sorted(requested)
    assert pages == 2


# --------------------------------------------------------------------------------------------------
# record(compact=true)
# --------------------------------------------------------------------------------------------------


def _large_record_answer(events: int = 40) -> dict[str, Any]:
    """A full record answer shaped as the reader returns one, sized past the answer bound."""

    prose = "A recorded judgment repeated for its evidence. " * 8
    timeline_events = [
        {
            "source": "history",
            "commit": f"{index:040x}",
            "date": f"2026-11-{index % 28 + 1:02d}T00:00:00Z",
            "subject": "curate the leaf",
            "owner": f"261112-KNO-L{index}",
            "ownerKind": "leaf",
            "attempt": 1,
            "closed": True,
            "row": f"ROW-{index:06d}",
            "disposition": "changed",
            "document": {"id": f"ROW-{index:06d}", "reason": prose, "items": ["x"]},
            "path": f"knowledge/history/261112-KNO-L{index}.json",
        }
        for index in range(events)
    ]
    return {
        "ok": True,
        "state": "view",
        "view": "record",
        "repositoryId": "demo",
        "memoryRoot": "/memory",
        "record": {"id": "INV-KN8001", "kind": "invariant", "path": "knowledge/invariants/x.json"},
        "invariant": {
            "realizations": [
                {
                    "id": f"RLZ-{index:06d}",
                    "kind": "realization",
                    "invariant": "INV-KN8001",
                    "path": "pkg/review.py",
                    "sidecar": "onboarding/pkg/review.py.json",
                    "anchor": {
                        "locator": {"kind": "symbol", "name": "_not_listed"},
                        "blob": "a" * 40,
                        "content": "sha256:" + "b" * 64,
                        "path": "pkg/review.py",
                    },
                    "role": "enforcement",
                    "rationale": prose,
                    "state": "current",
                    "reason": None,
                }
                for index in range(12)
            ],
            "proofs": [],
            "membership": [
                {
                    "owner": "261112-KNO-L7",
                    "ownerKind": "leaf",
                    "closed": True,
                    "path": "knowledge/history/261112-KNO-L7.json",
                    "row": f"ROW-M{index:05d}",
                    "subject": "membership:INV-KN8001",
                    "disposition": "joined",
                    "document": {"reason": prose},
                }
                for index in range(6)
            ],
        },
        "timeline": {
            "state": "view",
            "sources": {"record": {"state": "read", "events": 1}, "history": {"state": "read"}},
            "events": timeline_events,
            "continuation": "token",
            "page": {"start": 0, "rowsOnPage": len(timeline_events), "total": events},
        },
    }


def test_record_compact_projects_events_entries_and_stays_bounded() -> None:
    full = _large_record_answer()
    assert count_response_tokens(full) > 5000

    compact = _large_record_answer()
    bound_record_lists(compact, compact=True)

    assert count_response_tokens(compact) <= 5000
    timeline = compact["timeline"]
    assert len(timeline["events"]) == 5
    assert compact["timelineCount"] == 40
    assert compact["timelineTruncated"] is True
    assert timeline["continuation"] == "token"
    assert timeline["sources"] == full["timeline"]["sources"]
    event = timeline["events"][0]
    assert event["row"] == "ROW-000000"
    assert event["owner"] == "261112-KNO-L0"
    assert event["disposition"] == "changed"
    assert event["closed"] is True
    assert event["path"].startswith("knowledge/history/")
    assert "document" not in event
    serialized = json.dumps(compact)
    assert "a" * 40 not in serialized
    assert "b" * 64 not in serialized

    invariant = compact["invariant"]
    realization = invariant["realizations"][0]
    assert realization["id"] == "RLZ-000000"
    assert realization["path"] == "pkg/review.py"
    assert realization["anchor"] == {
        "locator": {"kind": "symbol", "name": "_not_listed"},
        "path": "pkg/review.py",
    }
    assert realization["state"] == "current"
    assert "rationale" not in realization
    assert all("document" not in row for row in invariant["membership"])
    assert invariant["membership"][0]["row"] == "ROW-M00000"

    # The full shape keeps what compaction removes.
    assert full["invariant"]["realizations"][0]["anchor"]["blob"] == "a" * 40
    assert full["invariant"]["membership"][0]["document"]


def test_record_compact_keeps_a_dependent_document_and_bounds_its_links(tmp_path: Path) -> None:
    world = World(tmp_path / "dependent-compact-world")
    _add_dependent(world, links=16)
    repos = _scope(world)

    compact = _read(
        world,
        view="record",
        memory_root=str(world.memory),
        record_id="DPD-KN8001",
        compact=True,
        repositories=repos,
    )
    assert compact["state"] == "view", compact
    assert compact.get("overflow") is None, compact
    dependent = compact["dependent"]
    # The tracked document path is an identity, not raw material: the compact shape keeps it.
    assert dependent["document"] == "docs/review-guide.md"
    assert compact["facet"]["document"] == "docs/review-guide.md"
    assert dependent["movedLinksCount"] == 16
    assert len(dependent["movedLinks"]) <= COMPACT_MOVED_LINKS
    assert dependent["movedLinksTruncated"] is True
    for row in dependent["movedLinks"]:
        assert "recordedBlob" not in row and "observedBlob" not in row
        assert "movingCommitUnknown" not in row
        assert row["path"] and row["state"]
    stands = compact["facet"]["stands_on"]
    assert compact["facet"]["stands_onCount"] == 16
    assert len(stands) <= COMPACT_STANDS_ON
    assert compact["facet"]["stands_onTruncated"] is True
    serialized = json.dumps(compact)
    assert "0" * 40 not in serialized

    full = _read(
        world,
        view="record",
        memory_root=str(world.memory),
        record_id="DPD-KN8001",
        compact=False,
        repositories=repos,
    )
    assert full["state"] == "view", full
    assert full["dependent"]["document"] == "docs/review-guide.md"
    assert "recordedBlob" in full["dependent"]["movedLinks"][0]


def test_record_compact_bounds_a_large_family_end_to_end(tmp_path: Path) -> None:
    memory = tmp_path / "family-memory"
    init_repository(memory)
    write_family_tree(memory, [f"Family member {number} holds." for number in range(20)])
    _add_shared_entries(memory, fan_out=5)
    commit_all(memory)

    answer = knowledge_read_payload(
        ReadToolRequest(memory_root=str(memory), view="record", record_id=FAMILY, compact=True),
        workspace_root=str(tmp_path),
        coordination_root=str(tmp_path),
    )
    assert answer["state"] == "view", answer
    assert answer.get("overflow") is None, answer
    assert count_response_tokens(answer) <= 5000
    family = answer["family"]
    assert family["membersCount"] == 20
    assert len(family["members"]) == COMPACT_MEMBERS
    assert family["membersTruncated"] is True
    assert family["locationsCount"] == 20
    assert len(family["locations"]) == COMPACT_LOCATIONS
    assert family["locationsTruncated"] is True
    fanned = next(group for group in family["locations"] if group.get("entriesCount", 1) > 1)
    assert fanned["entriesCount"] == 1 + 4
    assert len(fanned["entries"]) == COMPACT_LOCATION_ENTRIES
    assert fanned["entriesTruncated"] is True
    for group in family["locations"]:
        for entry in group["entries"]:
            assert set(entry) <= {"id", "kind", "invariant", "path", "state", "anchor"}
            assert "blob" not in entry.get("anchor", {})


def test_record_compact_end_to_end_cuts_a_real_timeline(tmp_path: Path) -> None:
    world = World(tmp_path / "record-compact-world")
    _add_timeline_invariant(world)
    repos = _scope(world)

    compact = _read(
        world,
        view="record",
        memory_root=str(world.memory),
        record_id="INV-KN9001",
        compact=True,
        repositories=repos,
    )
    assert compact["state"] == "view", compact
    assert len(compact["timeline"]["events"]) == 5
    assert compact["timelineCount"] > 5
    assert compact["timelineTruncated"] is True
    for event in compact["timeline"]["events"]:
        assert "before" not in event and "after" not in event and "document" not in event
    proof = compact["invariant"]["proofs"][0]
    assert set(proof["anchor"]) == {"locator", "path"}
    assert proof["id"] == "PRF-KN9003"
    assert proof["facet"] == "The compact read bounds the timeline."
    assert count_response_tokens(compact) <= 5000

    full = _read(
        world,
        view="record",
        memory_root=str(world.memory),
        record_id="INV-KN9001",
        compact=False,
        repositories=repos,
    )
    assert full["state"] == "view", full
    assert len(full["timeline"]["events"]) > 5
    assert any("before" in event or "after" in event for event in full["timeline"]["events"])
    assert "blob" in full["invariant"]["proofs"][0]["anchor"]


# --------------------------------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------------------------------


def _add_timeline_invariant(world: World) -> None:
    """An invariant whose proof entry is re-anchored across eight memory commits."""

    invariant = "INV-KN9001"
    _write_json(
        world.memory,
        record_path("invariant", invariant, "compact-timeline"),
        {
            "schema": "ar-invariant/v1",
            "id": invariant,
            "revision": 1,
            "title": "Compact timeline rule",
            "statement": "A large timeline is bounded by the compact record read.",
            "applicability": "Applies to large invariants.",
            "conditions": ["The caller asks for the compact shape."],
            "exclusions": ["The full shape stays as recorded."],
            "supersedes": [],
            "admission": "legacy-unassessed",
            "origin": ORIGIN,
        },
    )
    # A proof may live only on a test file's sidecar; re-anchoring it there yields one entry
    # event per memory commit. This fixture's test file is short, so three line ranges cycle.
    locators = (
        {"kind": "line_range", "start": 1, "end": 2},
        {"kind": "line_range", "start": 2, "end": 3},
        {"kind": "line_range", "start": 3, "end": 4},
    )
    sidecar_path = world.memory / file_sidecar_path(TESTS)
    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    sidecar["proves"] = [
        *[one for one in sidecar.get("proves") or () if one.get("id") != "PRF-KN9003"],
        {
            "id": "PRF-KN9003",
            "invariant": invariant,
            "anchor": _anchor(world.code, world.base, TESTS, locators[0]),
            "facet": "The compact read bounds the timeline.",
        },
    ]
    sidecar_path.write_text(canonical_text(sidecar), encoding="utf-8")
    git(world.memory, "add", "-A")
    git(world.memory, "commit", "-q", "-m", "add compact timeline record")
    for index in range(1, 9):
        anchor = _anchor(world.code, world.base, TESTS, locators[index % len(locators)])
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        sidecar["proves"] = [
            {**one, "anchor": anchor} if one.get("id") == "PRF-KN9003" else one
            for one in sidecar["proves"]
        ]
        sidecar_path.write_text(canonical_text(sidecar), encoding="utf-8")
        git(world.memory, "commit", "-q", "-am", f"re-anchor proof {index}")


def _add_dependent(world: World, *, links: int = 1) -> None:
    review_blob = git(world.code, "rev-parse", f"HEAD:{REVIEW}")
    stands: list[dict[str, Any]] = [
        {"kind": "file", "path": path, "blob": "0" * 40} for path in (REVIEW, TESTS, LINES, NOTES)
    ][:links]
    for index in range(max(0, links - 4)):
        locator = {"kind": "line_range", "start": index + 1, "end": index + 2}
        stands.append(
            {
                "kind": "anchor",
                "anchor": {
                    **_anchor(world.code, world.base, REVIEW, locator),
                    "path": REVIEW,
                    "blob": "0" * 40,
                },
            }
        )
    _write_json(
        world.memory,
        record_path("dependent", "DPD-KN8001", "review-guide"),
        {
            "schema": "ar-dependent/v1",
            "id": "DPD-KN8001",
            "revision": 1,
            "document": "docs/review-guide.md",
            "stands_on": stands,
            "confirmed": {
                "task": "261112-KNO",
                "role": "curator",
                "commit": git(world.code, "rev-parse", "HEAD"),
                "uncommitted": False,
                "statement": "Guide matched the prior review module.",
            },
            "deferrals": [
                {
                    "id": "DFR-000001",
                    "passage": "Review section",
                    "reason": "Waiting on follow-up leaf",
                    "condition": {"task": "261112-KNO-L7", "file": REVIEW},
                    "fileBlob": review_blob,
                    "owner": "curator",
                    "createdAt": "2026-11-26T00:00:00Z",
                    "createdByLeaf": "261112-KNO-L7",
                }
            ],
            "origin": ORIGIN,
        },
    )
    git(world.memory, "add", "-A")
    git(world.memory, "commit", "-q", "-m", "add dependent")


def _add_shared_entries(memory: Path, *, fan_out: int) -> None:
    """Give the first ``fan_out`` family sidecars four more realizations each."""

    for number in range(fan_out):
        path = SEED_PATH if number == 0 else f"src/pkg/member_{number}.py"
        sidecar_path = memory / file_sidecar_path(path)
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        realizes = list(sidecar["realizes"])
        for offset in range(4):
            realizes.append(
                {
                    "id": f"RLZ-S{number}{offset}000",
                    "invariant": f"INV-P{(number + offset + 1) % 20:05d}",
                    "anchor": anchor(f"member_{number}"),
                    "role": "enforcement",
                    "rationale": "A shared place realizing a second member's rule.",
                }
            )
        sidecar["realizes"] = realizes
        sidecar_path.write_text(canonical_text(sidecar), encoding="utf-8")


def _paired_family(tmp_path: Path, count: int) -> tuple[Path, Path]:
    """A code/memory pair holding ``count`` invariants, for paged records reads."""

    from test_kno_r07_knowledge_queries import _init_paired_family  # noqa: PLC0415

    return _init_paired_family(tmp_path, count)
