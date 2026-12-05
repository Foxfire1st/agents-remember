"""Focused tests for the zero-SQLite ``obligations`` projection in ``curation_bundle``."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
from agents_remember.application.knowledge_curation_bundle import (
    builder as bundle_builder,
)
from agents_remember.application.knowledge_curation_bundle import (
    obligations as bundle_obligations,
)
from agents_remember.application.knowledge_curation_bundle.diff_reader import (
    CurationBundleUnreadable,
)
from agents_remember.application.knowledge_curation_bundle.obligations import (
    _WORKLIST_ACTION_CUES,
    MAX_JUDGMENT_ANCHORS_PER_SIDECAR,
    MAX_JUDGMENT_ANCHORS_TOTAL,
    _aggregate_reference_anchors,
    obligation_mcp_summary,
)
from agents_remember.application.knowledge_curation_bundle.render_md import (
    TARGET_SINGLE_READ_MD_BYTES,
    formatted_read_bytes,
    render_curation_bundle_markdown,
)
from agents_remember.application.knowledge_curation_bundle.render_obligations_md import (
    render_obligations_markdown,
)
from agents_remember.application.knowledge_curation_bundle.view import (
    BundleRequest,
    build_for_request,
)
from agents_remember.application.knowledge_currentness.observe import OpenedCodeTree
from agents_remember.application.knowledge_reader import marks
from agents_remember.kernel.canonical_json import prefixed_sha256_digest
from agents_remember.kernel.git_command import run_git
from agents_remember.memory_quality.reference_anchors import (
    REPAIR_JUDGMENT,
    STALE_CONTENT,
    AnchorObservation,
)
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.models.knowledge_files.anchor_content import content_identity, range_bytes
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH
from agents_remember.models.knowledge_files.records import DependentRecord
from test_knowledge_curation_bundle import World
from test_knowledge_worklist import ORIGIN
from test_knowledge_worklist import _init as init_repository

_LAYOUT = canonical_text({"schema": "ar-memory-layout/v2", "conversion": "1"})


def _fresh_world(tmp_path: Path) -> World:
    world = World(root=tmp_path, code=tmp_path / "code", memory=tmp_path / "memory")
    init_repository(world.code)
    init_repository(world.memory)
    return world


def _blob(repo: Path, rev: str, path: str) -> str:
    return run_git(repo, ["rev-parse", f"{rev}:{path}"]).stdout.strip()


def _dependent_json(
    record_id: str,
    document: str,
    stands_on: list[dict[str, Any]],
    commit: str,
    **extra: Any,
) -> str:
    statement = extra.pop("statement", "Confirmed at base.")
    payload: dict[str, Any] = {
        "schema": "ar-dependent/v1",
        "id": record_id,
        "revision": extra.pop("revision", 1),
        "document": document,
        "stands_on": stands_on,
        "confirmed": {
            "task": "260101-OLD-L1",
            "role": "curator",
            "commit": commit,
            "statement": statement,
        },
        "origin": ORIGIN,
        **extra,
    }
    return canonical_text(payload)


def _anchor_link(
    path: str,
    locator: dict[str, Any],
    blob: str,
    content: str,
    heading: str | None = None,
) -> dict[str, Any]:
    link: dict[str, Any] = {
        "kind": "anchor",
        "anchor": {"path": path, "locator": locator, "blob": blob, "content": content},
    }
    if heading is not None:
        link["heading"] = heading
    return link


def test_obligations_surfaces_all_10_non_core_worklist_kinds_and_preserves_1_to_1(
    tmp_path: Path,
) -> None:
    world = _fresh_world(tmp_path)
    base_commit = world.code_commit(
        {"pkg/a.py": "def f():\n    return 1\n", "docs/d.md": "# Doc\n"}
    )
    cand_commit = world.code_commit(
        {"pkg/a.py": "def f():\n    return 2\n", "docs/d.md": "# Doc 2\n"}
    )
    a_blob = _blob(world.code, base_commit, "pkg/a.py")
    mem_base = world.memory_commit(
        {
            LAYOUT_MARKER_PATH: _LAYOUT,
            "knowledge/dependents/DPD-AAAAAA-doc.json": _dependent_json(
                "DPD-AAAAAA",
                "docs/d.md",
                [{"kind": "file", "path": "pkg/a.py", "blob": a_blob}],
                base_commit,
            ),
        },
        base_commit,
    )
    built, _ = build_for_request(
        BundleRequest(
            code_repository=world.code,
            base=base_commit,
            candidate=cand_commit,
            memory_repository=world.memory,
            memory_base=mem_base,
            memory_candidate=mem_base,
            owner="261204-CUR-TEST",
        )
    )
    obligations = built.document["obligations"]
    kinds = {item["kind"] for item in obligations["worklistItems"]}
    assert "changed_document" in kinds
    changed_doc = next(i for i in obligations["worklistItems"] if i["kind"] == "changed_document")
    assert changed_doc["subject"] == "DPD-AAAAAA"
    assert changed_doc["recordPath"] == "knowledge/dependents/DPD-AAAAAA-doc.json"
    assert changed_doc["action"]
    assert built.document["summary"]["otherWorklistItems"] == len(obligations["worklistItems"])
    # 1:1 linkedItems / unexplainedHunks untouched
    assert built.document["linkedItems"] == []

    # Verify rendering of all 10 non-core kinds + unknown fallback cleanly
    ten_kinds = [
        "changed_document",
        "onboarding_trace",
        "touched_record",
        "family_route_condition",
        "reconsideration_candidate",
        "planned_untouched",
        "weakness_anchor",
        "link_target",
        "unassigned_invariant",
        "consolidation_target",
    ]
    facts_by_kind: dict[str, dict[str, Any]] = {
        "changed_document": {"document": "docs/guide.md"},
        "onboarding_trace": {"markdown": "onboarding/pkg/a.py.md", "sources": ["pkg/a.py"]},
        "touched_record": {
            "baseRevision": 1,
            "revision": 2,
            "baseStatus": "active",
            "status": "active",
            "deferralOnly": True,
        },
        "family_route_condition": {
            "family": "FAM-AAA001",
            "condition": "route_path_absent",
            "routes": ["pkg/old"],
            "suggestion": ["pkg/new"],
        },
        "reconsideration_candidate": {"decision": "DEC-AAA001"},
        "planned_untouched": {"unmatched": "declared changed, untouched in K_C"},
        "weakness_anchor": {"path": "pkg/weak.py"},
        "link_target": {
            "record": "INV-AAA001",
            "targetKey": "pkg/deleted.py::gone_fn",
            "removed": "symbol_absent",
            "target": {
                "path": "pkg/deleted.py",
                "blob": "a" * 40,
                "content": "sha256:" + "b" * 64,
                "locator": {"kind": "symbol", "value": "gone_fn"},
            },
        },
        "unassigned_invariant": {"revision": 3},
        "consolidation_target": {"record": "invariant"},
    }
    synthetic_bundle: dict[str, Any] = {
        "schema": "ar-curation-bundle/v1",
        "state": "complete",
        "incomplete": [],
        "truncated": False,
        "truncationReason": None,
        "gitMeta": {"owner": "leaf-10"},
        "summary": {"otherWorklistItems": len(ten_kinds)},
        "invariantCatalog": {},
        "familyCatalog": {},
        "linkedItems": [],
        "unexplainedHunks": [],
        "obligations": {
            "worklistItems": [
                {
                    "worklistItemId": f"id-{idx}",
                    "kind": kind,
                    "subject": f"SUB-{idx}",
                    "advisory": kind == "weakness_anchor",
                    "planning": "unplanned",
                    "satisfiedBy": None,
                    "recordPath": f"knowledge/test/SUB-{idx}.json",
                    "action": f"Action cue for {kind}.",
                    "facts": facts_by_kind[kind],
                }
                for idx, kind in enumerate(ten_kinds)
            ],
            "worklistCountsByKind": {kind: 1 for kind in ten_kinds},
            "referenceAnchors": {"staleCount": 0, "cardlessSidecars": []},
            "deferrals": {
                "blocking": [],
                "warnings": [
                    {"code": "knowledge-deferral-due-file-warning", "recordId": "DPD-W1"},
                    {"code": "knowledge-deferral-due-file-warning", "recordId": "DPD-W2"},
                ],
            },
            "touchedStaleDependents": [],
            "unrelatedStaleDependentCount": 0,
            "unverifiableDependentCount": 0,
        },
    }
    md = render_curation_bundle_markdown(synthetic_bundle)
    assert "## Obligations" in md
    assert "### Non-invariant worklist items" in md
    for kind in ten_kinds:
        assert f"**{kind}** (1)" in md
    assert "[advisory]" in md
    assert "r1->r2 (active) [deferralOnly]" in md
    assert "`route_path_absent` (suggest: `pkg/new`)" in md
    assert "target `pkg/deleted.py::gone_fn` (symbol_absent)" in md
    assert ("a" * 40) not in md
    assert ("b" * 64) not in md
    assert "r3" in md
    assert "declared changed, untouched in K_C" in md
    assert "Non-blocking deferral warnings: 2" in md
    assert "DPD-W1" not in md


def _dirty_r198_1_fixture(tmp_path: Path) -> tuple[World, str, str]:
    world = _fresh_world(tmp_path)
    src_a, src_b, src_u = "pkg/a.py", "pkg/b.py", "pkg/unrelated.py"
    a_v1 = "def keep():\n    return 1\n\ndef change():\n    return 2\n"
    b_v1 = "def shifted():\n    return 42\n"
    base_commit = world.code_commit(
        {
            src_a: a_v1,
            src_b: b_v1,
            src_u: "OLD = 1\n",
            "docs/touched.md": "# Touched doc\n",
            "docs/unrelated.md": "# Unrelated doc\n",
        }
    )
    u_old_blob = _blob(world.code, base_commit, src_u)
    base_commit_2 = world.code_commit({src_u: "OLD = 2\n"})
    a_blob = _blob(world.code, base_commit_2, src_a)
    b_blob = _blob(world.code, base_commit_2, src_b)
    sidecar_a = canonical_text(
        {
            "schema": "ar-onboarding-file/v1",
            "path": src_a,
            "references": {
                "1": {
                    "note": "keep unchanged (stale:blob repairable)",
                    "targets": [
                        {
                            "kind": "code",
                            "anchor": {
                                "blob": a_blob,
                                "locator": {"kind": "symbol", "name": "keep"},
                                "content": content_identity(
                                    range_bytes(a_v1.encode("utf-8"), 1, 2)
                                ),
                            },
                        }
                    ],
                },
                "2": {
                    "note": "changed body (stale:content judgment)",
                    "targets": [
                        {
                            "kind": "code",
                            "anchor": {
                                "blob": a_blob,
                                "locator": {"kind": "symbol", "name": "change"},
                                "content": content_identity(
                                    range_bytes(a_v1.encode("utf-8"), 4, 5)
                                ),
                            },
                        }
                    ],
                },
            },
            "realizes": [],
            "proves": [],
        }
    )
    sidecar_b = canonical_text(
        {
            "schema": "ar-onboarding-file/v1",
            "path": src_b,
            "references": {
                "1": {
                    "note": "moved range (moved:range repairable)",
                    "targets": [
                        {
                            "kind": "code",
                            "anchor": {
                                "blob": b_blob,
                                "locator": {"kind": "line_range", "start": 1, "end": 2},
                                "content": content_identity(
                                    range_bytes(b_v1.encode("utf-8"), 1, 2)
                                ),
                            },
                        }
                    ],
                }
            },
            "realizes": [],
            "proves": [],
        }
    )
    mem_base = world.memory_commit(
        {
            LAYOUT_MARKER_PATH: _LAYOUT,
            f"onboarding/{src_a}.json": sidecar_a,
            f"onboarding/{src_a}.md": b"# a.py\n- keep [1]\n- change [2]\n",
            f"onboarding/{src_b}.json": sidecar_b,
            f"onboarding/{src_b}.md": b"# b.py\n- shifted [1]\n",
            "knowledge/dependents/DPD-AAA111-touched.json": _dependent_json(
                "DPD-AAA111",
                "docs/touched.md",
                [{"kind": "file", "path": src_a, "blob": a_blob}],
                base_commit_2,
                revision=2,
                statement="Confirmed.",
            ),
            "knowledge/dependents/DPD-BBB222-unrelated.json": _dependent_json(
                "DPD-BBB222",
                "docs/unrelated.md",
                [{"kind": "file", "path": src_u, "blob": u_old_blob}],
                base_commit,
                statement="Confirmed earlier.",
            ),
        },
        base_commit_2,
    )
    (world.code / src_a).write_text(
        "def keep():\n    return 1\n\ndef change():\n    return 999\n", encoding="utf-8"
    )
    (world.code / src_b).write_text(
        "# added header line\n# second line\ndef shifted():\n    return 42\n", encoding="utf-8"
    )
    return world, base_commit_2, mem_base


def test_obligations_r198_1_dirty_worktree_and_touched_vs_unrelated_dependents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Proves R198.1 over dirty capture_worktree, touched vs unrelated DPD-*, and zero git-log."""
    world, base_commit_2, mem_base = _dirty_r198_1_fixture(tmp_path)

    # Prove zero git-log attribution calls (include_moving_commit=False)
    def _forbid_moving_commit(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("curation_bundle obligations must not run git log moving_commit")

    monkeypatch.setattr(marks, "_moving_commit", _forbid_moving_commit)
    monkeypatch.setattr(marks, "_anchor_moving_commit", _forbid_moving_commit)

    objects_before = sorted(
        p.relative_to(world.code / ".git/objects").as_posix()
        for p in (world.code / ".git/objects").rglob("*")
        if p.is_file()
    )

    built, _ = build_for_request(
        BundleRequest(
            code_repository=world.code,
            base=base_commit_2,
            code_worktree=world.code,
            memory_repository=world.memory,
            memory_base=mem_base,
            memory_candidate=mem_base,
            owner="261204-CUR-TEST",
        )
    )
    objects_after = sorted(
        p.relative_to(world.code / ".git/objects").as_posix()
        for p in (world.code / ".git/objects").rglob("*")
        if p.is_file()
    )
    assert objects_after == objects_before

    assert built.document["state"] == "complete", built.document["incomplete"]
    ob = built.document["obligations"]
    ref = ob["referenceAnchors"]
    assert ref["denominator"] == 3
    assert ref["staleCount"] == 3
    assert ref["repairableCount"] == 2
    assert ref["judgmentCount"] == 1
    assert ref["repairableDocuments"] == ["pkg/a.py.md", "pkg/b.py.md"]
    assert ref["judgmentDocuments"] == ["pkg/a.py.md"]
    assert ref["states"]["stale:blob"] == 1
    assert ref["states"]["moved:range"] == 1
    assert ref["states"]["stale:content"] == 1

    touched_dpds = ob["touchedStaleDependents"]
    assert [d["recordId"] for d in touched_dpds] == ["DPD-AAA111"]
    assert touched_dpds[0]["recordPath"] == "knowledge/dependents/DPD-AAA111-touched.json"
    assert touched_dpds[0]["touchedBy"] == ["stands_on"]
    assert touched_dpds[0]["inChangedDocumentWorklist"] is False
    assert ob["unrelatedStaleDependentCount"] == 1

    md = built.markdown
    assert "## Obligations" in md
    assert "### Stale reference anchors (R198.1)" in md
    assert "`pkg/a.py.md`" in md and "`pkg/b.py.md`" in md
    assert "### Touched stale dependents" in md
    assert "DPD-AAA111" in md
    assert "knowledge/dependents/DPD-AAA111-touched.json" in md
    assert "DPD-BBB222" not in md
    assert "Unrelated pre-existing stale dependents: 1" in md

    # MCP summary stays compact and accurate
    summary = obligation_mcp_summary(ob)
    assert summary["referenceAnchors"]["stale"] == 3
    assert summary["referenceAnchors"]["repairable"] == 2
    assert summary["referenceAnchors"]["judgment"] == 1
    assert summary["dependents"] == {"touchedStale": 1, "unrelatedStale": 1, "unverifiable": 0}

    # Bundle digest remains recomputable and byte-deterministic
    built_again, _ = build_for_request(
        BundleRequest(
            code_repository=world.code,
            base=base_commit_2,
            code_worktree=world.code,
            memory_repository=world.memory,
            memory_base=mem_base,
            memory_candidate=mem_base,
            owner="261204-CUR-TEST",
        )
    )
    assert built.json_bytes == built_again.json_bytes
    assert built.markdown_bytes == built_again.markdown_bytes
    payload = {k: v for k, v in built.document.items() if k != "bundleDigest"}
    body = built.markdown.split("\n", 1)[1]
    assert prefixed_sha256_digest({"json": payload, "markdown": body}) == built.digest


def test_obligations_surfaces_due_file_deferral_on_dirty_worktree(tmp_path: Path) -> None:
    world = _fresh_world(tmp_path)
    watched = "pkg/watched.py"
    base_commit = world.code_commit({watched: "X = 1\n", "docs/d.md": "# Doc\n"})
    watched_blob = _blob(world.code, base_commit, watched)
    mem_base = world.memory_commit(
        {
            LAYOUT_MARKER_PATH: _LAYOUT,
            "knowledge/dependents/DPD-DFR001-doc.json": _dependent_json(
                "DPD-DFR001",
                "docs/d.md",
                [{"kind": "file", "path": watched, "blob": watched_blob}],
                base_commit,
                statement="Confirmed.",
                deferrals=[
                    {
                        "id": "DFR-AAA111",
                        "owner": "curator",
                        "passage": "Watched file section",
                        "reason": "Wait until watched.py updates",
                        "createdAt": "2026-11-20T10:00:00Z",
                        "createdByLeaf": "260101-OLD-L1",
                        "condition": {"file": watched},
                        "fileBlob": watched_blob,
                    }
                ],
            ),
        },
        base_commit,
    )
    (world.code / watched).write_text("X = 2\n", encoding="utf-8")

    built, _ = build_for_request(
        BundleRequest(
            code_repository=world.code,
            base=base_commit,
            code_worktree=world.code,
            memory_repository=world.memory,
            memory_base=mem_base,
            memory_candidate=mem_base,
            owner="260101-DEMO-L1",
        )
    )
    dfr = built.document["obligations"]["deferrals"]
    assert dfr["blockingCount"] == 1
    assert dfr["blocking"][0]["code"] == "knowledge-deferral-due-file"
    assert dfr["blocking"][0]["deferralId"] == "DFR-AAA111"
    assert dfr["blocking"][0]["recordPath"] == "knowledge/dependents/DPD-DFR001-doc.json"
    assert "### Dependent deferrals (DFR-*)" in built.markdown
    assert "`DFR-AAA111`" in built.markdown
    assert built.document["summary"]["blockingDeferrals"] == 1
    # Touched deferred dependent aligns state=="deferred" and stalenessState=="stale"
    touched_dpd = built.document["obligations"]["touchedStaleDependents"]
    assert len(touched_dpd) == 1
    assert touched_dpd[0]["state"] == "deferred"
    assert touched_dpd[0]["stalenessState"] == "stale"
    assert touched_dpd[0]["deferred"] is True


def test_obligations_bounds_judgment_anchors_across_scaling_sizes() -> None:
    """Proves boundedness for judgmentAnchors across N=1, N=30, and total cap across sidecars."""

    def _run(n: int) -> dict[str, Any]:
        obs = [
            AnchorObservation(
                sidecar="onboarding/pkg/big.py.json",
                field=f"references.{i}.targets.0",
                kind="code",
                path="pkg/big.py",
                locator=f"symbol:fn_{i}",
                recorded_blob="a" * 40,
                actual_blob="b" * 40,
                recorded_content="sha256:" + "1" * 64,
                actual_content="sha256:" + "2" * 64,
                state=STALE_CONTENT,
                repair=REPAIR_JUDGMENT,
                reason="content changed",
            )
            for i in range(1, n + 1)
        ]
        return _aggregate_reference_anchors(obs, {"onboarding/pkg/big.py.md": b"# big\n"})

    small = _run(1)
    assert len(small["bySidecar"][0]["judgmentAnchors"]) == 1
    assert small["bySidecar"][0]["judgmentAnchorsTruncated"] == 0

    large = _run(30)
    assert len(large["bySidecar"][0]["judgmentAnchors"]) == MAX_JUDGMENT_ANCHORS_PER_SIDECAR
    assert (
        large["bySidecar"][0]["judgmentAnchorsTruncated"] == 30 - MAX_JUDGMENT_ANCHORS_PER_SIDECAR
    )
    assert large["judgmentCount"] == 30

    # Across 15 sidecars * 20 judgments = 300 > MAX_JUDGMENT_ANCHORS_TOTAL (200)
    multi_obs = [
        AnchorObservation(
            sidecar=f"onboarding/pkg/f{s:02d}.py.json",
            field=f"references.{i}.targets.0",
            kind="code",
            path=f"pkg/f{s:02d}.py",
            locator=f"symbol:fn_{i}",
            recorded_blob="a" * 40,
            actual_blob="b" * 40,
            recorded_content="sha256:" + "1" * 64,
            actual_content="sha256:" + "2" * 64,
            state=STALE_CONTENT,
            repair=REPAIR_JUDGMENT,
            reason="content changed",
        )
        for s in range(15)
        for i in range(MAX_JUDGMENT_ANCHORS_PER_SIDECAR)
    ]
    multi = _aggregate_reference_anchors(
        multi_obs, {f"onboarding/pkg/f{s:02d}.py.md": b"# f\n" for s in range(15)}
    )
    assert multi["judgmentCount"] == 300
    emitted = sum(len(row["judgmentAnchors"]) for row in multi["bySidecar"])
    assert emitted == MAX_JUDGMENT_ANCHORS_TOTAL
    assert sum(row["judgmentAnchorsTruncated"] for row in multi["bySidecar"]) == 100


def test_obligations_failure_degrades_cleanly_while_preserving_core_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Obligations errors degrade obligations only; core linkedItems/unexplainedHunks stay intact."""
    # Also guard that changed_document cue names public handoff fields, never private helpers.
    cue = _WORKLIST_ACTION_CUES["changed_document"]
    assert "_confirm_dependent" not in cue
    assert "_dependent_link" not in cue
    assert "confirmed + stands_on" in cue

    world, base_commit, mem_base = _dirty_r198_1_fixture(tmp_path)
    req = BundleRequest(
        code_repository=world.code,
        base=base_commit,
        code_worktree=world.code,
        memory_repository=world.memory,
        memory_base=mem_base,
        memory_candidate=mem_base,
        owner="260101-DEMO-L1",
    )
    baseline, _ = build_for_request(req)
    assert baseline.document["state"] == "complete"
    assert baseline.document["unexplainedHunks"]

    for exc in (
        CurationBundleUnreadable("C", "simulated unreadable candidate tree"),
        RuntimeError("simulated deferral evaluator crash"),
    ):

        def _boom(*_args: Any, _exc: Exception = exc, **_kwargs: Any) -> dict[str, Any]:
            raise _exc

        monkeypatch.setattr(bundle_builder, "build_obligations", _boom)
        degraded, _ = build_for_request(req)
        assert degraded.document["state"] == "complete"
        assert degraded.document["incomplete"] == []
        assert degraded.document["linkedItems"] == baseline.document["linkedItems"]
        assert degraded.document["unexplainedHunks"] == baseline.document["unexplainedHunks"]
        ob = degraded.document["obligations"]
        assert ob["incomplete"] is True
        assert str(exc) in ob["incompleteReason"]
        mcp_sum = obligation_mcp_summary(ob)
        assert mcp_sum["incomplete"] is True
        assert str(exc) in mcp_sum["incompleteReason"]
        assert "## Obligations" in degraded.markdown
        assert "**Obligations projection incomplete:**" in degraded.markdown


_FORBIDDEN_TARGET_KEYS = frozenset({"blob", "content", "revision", "recordedBlob", "observedBlob"})


def _collect_dict_keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        keys = set(value)
        for nested in value.values():
            keys.update(_collect_dict_keys(nested))
        return keys
    if isinstance(value, list):
        keys: set[str] = set()
        for item in value:
            keys.update(_collect_dict_keys(item))
        return keys
    return set()


def _strip_stands_on_targets(bundle: dict[str, Any]) -> dict[str, Any]:
    stripped = copy.deepcopy(bundle)
    ob = stripped["obligations"]
    for entry in ob["touchedStaleDependents"]:
        entry.pop("standsOnTargets", None)
    for item in ob["worklistItems"]:
        item.pop("standsOnTargets", None)
    return stripped


def test_obligations_emits_compact_stands_on_targets_in_json_only(tmp_path: Path) -> None:
    """Stale and non-stale changed_document dependents emit compact standsOnTargets in JSON only."""
    world = _fresh_world(tmp_path)
    a_v1 = "def keep():\n    return 1\n"
    b_v1 = "def stable():\n    return 2\n"
    base_commit = world.code_commit(
        {
            "pkg/a.py": a_v1,
            "pkg/b.py": b_v1,
            "docs/stale.md": "# Stale doc\n",
            "docs/fresh.md": "# Fresh doc\n",
        }
    )
    a_blob = _blob(world.code, base_commit, "pkg/a.py")
    b_blob = _blob(world.code, base_commit, "pkg/b.py")
    a_content = content_identity(range_bytes(a_v1.encode("utf-8"), 1, 2))
    b_content = content_identity(range_bytes(b_v1.encode("utf-8"), 1, 2))
    cand_commit = world.code_commit(
        {"pkg/a.py": "def keep():\n    return 99\n", "docs/fresh.md": "# Fresh doc v2\n"}
    )
    mem_base = world.memory_commit(
        {
            LAYOUT_MARKER_PATH: _LAYOUT,
            "knowledge/invariants/INV-AAA001-sample.json": canonical_text(
                {
                    "schema": "ar-invariant/v1",
                    "id": "INV-AAA001",
                    "revision": 1,
                    "title": "Sample invariant",
                    "statement": "Sample guarantee.",
                    "applicability": "Applies to pkg.",
                    "conditions": [],
                    "exclusions": [],
                    "supersedes": [],
                    "admission": {
                        "criteria": ["prevents_costly_mistake"],
                        "justification": "Test fixture.",
                    },
                    "origin": ORIGIN,
                }
            ),
            "knowledge/families/FAM-AAA001-sample.json": canonical_text(
                {
                    "schema": "ar-family/v1",
                    "id": "FAM-AAA001",
                    "revision": 1,
                    "title": "Sample family",
                    "guarantee": "Joint guarantee.",
                    "members": ["INV-AAA001"],
                    "routes": ["pkg"],
                    "admission": {
                        "criteria": ["joint_guarantee"],
                        "justification": "Test fixture.",
                    },
                    "origin": ORIGIN,
                }
            ),
            "knowledge/dependents/DPD-ST0001-stale.json": _dependent_json(
                "DPD-ST0001",
                "docs/stale.md",
                [
                    {"kind": "file", "path": "pkg/a.py", "blob": a_blob, "heading": "API Surface"},
                    {"kind": "file", "path": "pkg/b.py", "blob": b_blob},
                    _anchor_link(
                        "pkg/a.py",
                        {"kind": "symbol", "name": "keep"},
                        a_blob,
                        a_content,
                        "Helper Behavior",
                    ),
                    _anchor_link(
                        "pkg/b.py", {"kind": "line_range", "start": 1, "end": 2}, b_blob, b_content
                    ),
                    _anchor_link("pkg/b.py", {"kind": "file"}, b_blob, b_content),
                    {"kind": "record", "id": "INV-AAA001", "revision": 1, "heading": "Guarantees"},
                    {"kind": "record", "id": "FAM-AAA001", "revision": 1},
                ],
                base_commit,
            ),
            "knowledge/dependents/DPD-FR0001-fresh.json": _dependent_json(
                "DPD-FR0001",
                "docs/fresh.md",
                [
                    {
                        "kind": "file",
                        "path": "pkg/b.py",
                        "blob": b_blob,
                        "heading": "Unchanged Module",
                    },
                    {"kind": "record", "id": "INV-AAA001", "revision": 1},
                ],
                base_commit,
            ),
        },
        base_commit,
    )

    built, _ = build_for_request(
        BundleRequest(
            code_repository=world.code,
            base=base_commit,
            candidate=cand_commit,
            memory_repository=world.memory,
            memory_base=mem_base,
            memory_candidate=mem_base,
            owner="261204-CUR-TEST",
        )
    )
    assert built.document["state"] == "complete", built.document["incomplete"]
    ob = built.document["obligations"]

    # 1. Stale dependent carries compact standsOnTargets for file, anchor, and record links.
    touched = ob["touchedStaleDependents"]
    assert [entry["recordId"] for entry in touched] == ["DPD-ST0001"]
    stale_targets = touched[0]["standsOnTargets"]
    assert stale_targets == [
        {"kind": "file", "path": "pkg/a.py", "heading": "API Surface"},
        {"kind": "file", "path": "pkg/b.py"},
        {
            "kind": "anchor",
            "anchor": {"path": "pkg/a.py", "locator": {"kind": "symbol", "name": "keep"}},
            "heading": "Helper Behavior",
        },
        {
            "kind": "anchor",
            "anchor": {
                "path": "pkg/b.py",
                "locator": {"kind": "line_range", "start": 1, "end": 2},
            },
        },
        {"kind": "anchor", "anchor": {"path": "pkg/b.py", "locator": {"kind": "file"}}},
        {"kind": "record", "id": "INV-AAA001", "heading": "Guarantees"},
        {"kind": "record", "id": "FAM-AAA001"},
    ]
    assert _collect_dict_keys(stale_targets).isdisjoint(_FORBIDDEN_TARGET_KEYS)

    # 2. Non-stale changed_document DPD-* worklist item ALSO carries standsOnTargets in JSON.
    changed_docs = [item for item in ob["worklistItems"] if item["kind"] == "changed_document"]
    assert [item["subject"] for item in changed_docs] == ["DPD-FR0001"]
    fresh_targets = changed_docs[0]["standsOnTargets"]
    assert fresh_targets == [
        {"kind": "file", "path": "pkg/b.py", "heading": "Unchanged Module"},
        {"kind": "record", "id": "INV-AAA001"},
    ]
    assert _collect_dict_keys(fresh_targets).isdisjoint(_FORBIDDEN_TARGET_KEYS)
    for item in ob["worklistItems"]:
        if item["kind"] != "changed_document":
            assert "standsOnTargets" not in item

    # 3. Markdown renders the concise standsOnTargets JSON pointer without payload bloat.
    assert touched[0]["unresolvableLinks"] == []
    stripped = _strip_stands_on_targets(built.document)
    ob_md = "\n".join(render_obligations_markdown(built.document))
    assert render_obligations_markdown(built.document) == render_obligations_markdown(stripped)
    assert render_curation_bundle_markdown(built.document) == render_curation_bundle_markdown(
        stripped
    )
    pointer = (
        "Full `standsOnTargets` for `stands_on_patch` live in the bundle `report` JSON "
        "(`obligations.touchedStaleDependents`)."
    )
    assert pointer in ob_md
    assert pointer in built.markdown
    for forbidden in ("API Surface", "Helper Behavior", "Unchanged Module", "FAM-AAA001"):
        assert forbidden not in ob_md
        assert forbidden not in built.markdown
    assert formatted_read_bytes(built.markdown) <= TARGET_SINGLE_READ_MD_BYTES

    mcp_summary = obligation_mcp_summary(ob)
    assert mcp_summary == obligation_mcp_summary(stripped["obligations"])
    assert "standsOnTargets" not in _collect_dict_keys(mcp_summary)


def test_obligations_surfaces_unresolvable_links_without_double_subtracting(tmp_path: Path) -> None:
    """Unresolvable links surface in JSON and Markdown while resolvable moves stay counted."""
    world = _fresh_world(tmp_path)
    touched_v0 = "def keep_t():\n    return 1\n\ndef drop_in_bc():\n    return 2\n"
    existing_v0 = "def gone_sym():\n    return 1\n"
    unrel_content_v0 = "def edit_fn():\n    return 1\n"
    base_0 = world.code_commit(
        {
            "pkg/touched.py": touched_v0,
            "pkg/existing.py": existing_v0,
            "pkg/unrel_blob.py": "X = 1\n",
            "pkg/unrel_content.py": unrel_content_v0,
            "pkg/deleted_pre.py": "GONE = 1\n",
            "pkg/notes.txt": "plain text v0\n",
            "docs/guide.md": "# Guide\n",
        }
    )
    t_blob = _blob(world.code, base_0, "pkg/touched.py")
    e_blob = _blob(world.code, base_0, "pkg/existing.py")
    ub_blob = _blob(world.code, base_0, "pkg/unrel_blob.py")
    uc_blob = _blob(world.code, base_0, "pkg/unrel_content.py")
    del_blob = _blob(world.code, base_0, "pkg/deleted_pre.py")
    txt_blob = _blob(world.code, base_0, "pkg/notes.txt")
    drop_content = content_identity(range_bytes(touched_v0.encode("utf-8"), 4, 5))
    gone_content = content_identity(range_bytes(existing_v0.encode("utf-8"), 1, 2))
    edit_content = content_identity(range_bytes(unrel_content_v0.encode("utf-8"), 1, 2))
    txt_content = content_identity(b"plain text v0\n")

    # Pre-leaf drift BEFORE B..C: none of these files are in B..C changed paths.
    base = world.code_commit(
        {
            "pkg/existing.py": "def renamed_sym():\n    return 1\n",
            "pkg/unrel_blob.py": "X = 2\n",
            "pkg/unrel_content.py": "def edit_fn():\n    return 2\n",
            "pkg/deleted_pre.py": None,
            "pkg/notes.txt": "plain text v1\n",
        }
    )
    # Leaf B..C change: touches pkg/touched.py and removes drop_in_bc (touched + unresolvable).
    cand = world.code_commit({"pkg/touched.py": "def keep_t():\n    return 99\n"})
    mem_base = world.memory_commit(
        {
            LAYOUT_MARKER_PATH: _LAYOUT,
            "knowledge/dependents/DPD-NR0001-guide.json": _dependent_json(
                "DPD-NR0001",
                "docs/guide.md",
                [
                    {"kind": "file", "path": "pkg/touched.py", "blob": t_blob},
                    _anchor_link(
                        "pkg/touched.py",
                        {"kind": "symbol", "name": "drop_in_bc"},
                        t_blob,
                        drop_content,
                    ),
                    _anchor_link(
                        "pkg/existing.py",
                        {"kind": "symbol", "name": "gone_sym"},
                        e_blob,
                        gone_content,
                        "Legacy Hook",
                    ),
                    {"kind": "file", "path": "pkg/deleted_pre.py", "blob": del_blob},
                    {"kind": "record", "id": "INV-999999", "revision": 1},
                    _anchor_link(
                        "pkg/notes.txt", {"kind": "symbol", "name": "sec"}, txt_blob, txt_content
                    ),
                    {"kind": "file", "path": "pkg/unrel_blob.py", "blob": ub_blob},
                    _anchor_link(
                        "pkg/unrel_content.py",
                        {"kind": "symbol", "name": "edit_fn"},
                        uc_blob,
                        edit_content,
                    ),
                ],
                base_0,
            ),
        },
        base_0,
    )
    built, _ = build_for_request(
        BundleRequest(
            code_repository=world.code,
            base=base,
            candidate=cand,
            memory_repository=world.memory,
            memory_base=mem_base,
            memory_candidate=mem_base,
            owner="261204-CUR-TEST",
        )
    )
    assert built.document["state"] == "complete", built.document["incomplete"]
    entry = built.document["obligations"]["touchedStaleDependents"][0]
    assert [m["position"] for m in entry["touchedMovedLinks"]] == [1, 2]
    assert entry["unresolvableLinks"] == [
        {
            "position": 2,
            "kind": "anchor",
            "state": "stale",
            "path": "pkg/touched.py",
            "locator": {"kind": "symbol", "name": "drop_in_bc"},
            "heading": None,
            "reason": "the symbol does not resolve uniquely at the code tree",
        },
        {
            "position": 3,
            "kind": "anchor",
            "state": "stale",
            "path": "pkg/existing.py",
            "locator": {"kind": "symbol", "name": "gone_sym"},
            "heading": "Legacy Hook",
            "reason": "the symbol does not resolve uniquely at the code tree",
        },
        {
            "position": 4,
            "kind": "file",
            "state": "stale",
            "path": "pkg/deleted_pre.py",
            "heading": None,
            "reason": "the file is gone",
        },
        {
            "position": 5,
            "kind": "record",
            "state": "stale",
            "id": "INV-999999",
            "heading": None,
            "reason": "the tree holds no record INV-999999",
        },
        {
            "position": 6,
            "kind": "anchor",
            "state": "unverifiable",
            "path": "pkg/notes.txt",
            "locator": {"kind": "symbol", "name": "sec"},
            "heading": None,
            "reason": "the locator kind 'symbol' is unsupported for 'pkg/notes.txt': no shipped grammar reads it",
        },
    ]
    # Unrelated resolvable blob (7) + content-changed anchor (8) remain counted; link 2 not double-subtracted.
    assert entry["otherMovedLinkCount"] == 2
    assert "(+2 other moved links)" in built.markdown
    expected_line = (
        "  - Unresolvable at C (remove or update): "
        "`anchor:pkg/touched.py@symbol:drop_in_bc` (the symbol does not resolve uniquely at the code tree), "
        "`anchor:pkg/existing.py@symbol:gone_sym` (the symbol does not resolve uniquely at the code tree), "
        "`file:pkg/deleted_pre.py` (the file is gone), "
        "`record:INV-999999` (the tree holds no record INV-999999), "
        "`anchor:pkg/notes.txt@symbol:sec` (the locator kind 'symbol' is unsupported for 'pkg/notes.txt': no shipped grammar reads it)"
    )
    assert expected_line in built.markdown
    assert formatted_read_bytes(built.markdown) <= TARGET_SINGLE_READ_MD_BYTES

    # Bounding: >8 unresolvableLinks caps inline rendering at 8 with (+N more in JSON).
    ten_links = [
        {
            "kind": "anchor",
            "path": f"p{i}.py",
            "locator": {"kind": "line_range", "start": i, "end": i + 1},
            "reason": "unmapped",
        }
        if i % 2 == 0
        else {"kind": "file", "path": f"f{i}.py", "reason": "the file is gone"}
        for i in range(1, 11)
    ]
    bounded_md = "\n".join(
        render_obligations_markdown(
            {
                "obligations": {
                    "touchedStaleDependents": [
                        {
                            "recordId": "DPD-CAP001",
                            "revision": 1,
                            "document": "docs/cap.md",
                            "recordPath": "knowledge/dependents/DPD-CAP001.json",
                            "touchedBy": ["document"],
                            "touchedMovedLinks": [],
                            "unresolvableLinks": ten_links,
                            "otherMovedLinkCount": 0,
                        }
                    ]
                }
            }
        )
    )
    assert "`anchor:p2.py@line_range:2-3` (unmapped)" in bounded_md
    assert " (+2 more in JSON)" in bounded_md
    assert "f9.py" not in bounded_md and "p10.py" not in bounded_md


def test_unresolvable_reason_constants_shared_between_marks_and_obligations() -> None:
    """Marks and bundle obligations share exact FILE_GONE_REASON and MISSING_RECORD_PREFIX."""
    assert "FILE_GONE_REASON" in marks.__all__
    assert "MISSING_RECORD_PREFIX" in marks.__all__
    assert bundle_obligations.FILE_GONE_REASON is marks.FILE_GONE_REASON
    assert bundle_obligations.MISSING_RECORD_PREFIX is marks.MISSING_RECORD_PREFIX
    assert marks.FILE_GONE_REASON == "the file is gone"
    assert marks.MISSING_RECORD_PREFIX == "the tree holds no record "

    record = DependentRecord.model_validate(
        {
            "schema": "ar-dependent/v1",
            "id": "DPD-SH0001",
            "revision": 1,
            "document": "docs/shared.md",
            "stands_on": [
                {"kind": "file", "path": "pkg/gone.py", "blob": "a" * 40},
                {"kind": "file", "path": "pkg/moved.py", "blob": "a" * 40},
                {"kind": "record", "id": "INV-999999", "revision": 1},
                {"kind": "record", "id": "INV-AAA001", "revision": 1},
            ],
            "confirmed": {
                "task": "260101-OLD-L1",
                "role": "curator",
                "commit": "c" * 40,
                "statement": "Confirmed.",
            },
            "origin": ORIGIN,
        }
    )
    opened = OpenedCodeTree(tree=None, trees=None, files={"pkg/moved.py": "b" * 40}, problem=None)
    revisions = {"INV-AAA001": 2}
    state, moved = marks.dependent_movement(
        record,
        revision_of=revisions.get,
        code=opened,
        read=marks.DependentRead(include_moving_commit=False, cache={}),
    )
    assert state == "stale"
    by_pos = {item["position"]: item for item in moved}
    assert by_pos[1]["reason"] == marks.FILE_GONE_REASON
    assert by_pos[3]["reason"] == f"{marks.MISSING_RECORD_PREFIX}INV-999999"
    assert bundle_obligations._is_unresolvable_moved_link(by_pos[1], record) is True
    assert bundle_obligations._is_unresolvable_moved_link(by_pos[2], record) is False
    assert bundle_obligations._is_unresolvable_moved_link(by_pos[3], record) is True
    assert bundle_obligations._is_unresolvable_moved_link(by_pos[4], record) is False
