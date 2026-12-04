"""Focused tests for the zero-SQLite ``obligations`` projection in ``curation_bundle``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from agents_remember.application.knowledge_curation_bundle import builder as bundle_builder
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
    render_curation_bundle_markdown,
)
from agents_remember.application.knowledge_curation_bundle.view import (
    BundleRequest,
    build_for_request,
)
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
            "knowledge/dependents/DPD-AAAAAA-doc.json": canonical_text(
                {
                    "schema": "ar-dependent/v1",
                    "id": "DPD-AAAAAA",
                    "revision": 1,
                    "document": "docs/d.md",
                    "stands_on": [{"kind": "file", "path": "pkg/a.py", "blob": a_blob}],
                    "confirmed": {
                        "task": "260101-OLD-L1",
                        "role": "curator",
                        "commit": base_commit,
                        "statement": "Confirmed at base.",
                    },
                    "origin": ORIGIN,
                }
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
            "knowledge/dependents/DPD-AAA111-touched.json": canonical_text(
                {
                    "schema": "ar-dependent/v1",
                    "id": "DPD-AAA111",
                    "revision": 2,
                    "document": "docs/touched.md",
                    "stands_on": [{"kind": "file", "path": src_a, "blob": a_blob}],
                    "confirmed": {
                        "task": "260101-OLD-L1",
                        "role": "curator",
                        "commit": base_commit_2,
                        "statement": "Confirmed.",
                    },
                    "origin": ORIGIN,
                }
            ),
            "knowledge/dependents/DPD-BBB222-unrelated.json": canonical_text(
                {
                    "schema": "ar-dependent/v1",
                    "id": "DPD-BBB222",
                    "revision": 1,
                    "document": "docs/unrelated.md",
                    "stands_on": [{"kind": "file", "path": src_u, "blob": u_old_blob}],
                    "confirmed": {
                        "task": "260101-OLD-L1",
                        "role": "curator",
                        "commit": base_commit,
                        "statement": "Confirmed earlier.",
                    },
                    "origin": ORIGIN,
                }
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
            "knowledge/dependents/DPD-DFR001-doc.json": canonical_text(
                {
                    "schema": "ar-dependent/v1",
                    "id": "DPD-DFR001",
                    "revision": 1,
                    "document": "docs/d.md",
                    "stands_on": [{"kind": "file", "path": watched, "blob": watched_blob}],
                    "confirmed": {
                        "task": "260101-OLD-L1",
                        "role": "curator",
                        "commit": base_commit,
                        "statement": "Confirmed.",
                    },
                    "origin": ORIGIN,
                    "deferrals": [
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
                }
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
