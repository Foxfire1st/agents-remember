"""Focused tests for adaptive bundle clamping, section order, and bounded obligations tables."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from agents_remember.application.knowledge_curation_bundle.builder import BuiltBundle
from agents_remember.application.knowledge_curation_bundle.obligations import (
    MAX_JUDGMENT_ANCHORS_PER_SIDECAR,
    MAX_JUDGMENT_ANCHORS_TOTAL,
    _aggregate_reference_anchors,
)
from agents_remember.application.knowledge_curation_bundle.render_md import (
    DEFAULT_MAX_MD_HUNK_BYTES,
    DEFAULT_MAX_MD_WHOLE_FILE_HUNK_BYTES,
    MIN_ADAPTIVE_MD_HUNK_BYTES,
    TARGET_SINGLE_READ_MD_BYTES,
    formatted_read_bytes,
    render_curation_bundle_markdown,
)
from agents_remember.application.knowledge_curation_bundle.view import (
    BundleRequest,
    _answer,
    build_for_request,
    run_curation_bundle_view,
)
from agents_remember.application.knowledge_worklist import onboarding_trace
from agents_remember.application.knowledge_worklist.leaf import leaf_worklist
from agents_remember.memory.knowledge_index import directory_snapshot, git_tree_snapshot
from agents_remember.memory_quality.reference_anchors import (
    REPAIR_JUDGMENT,
    STALE_CONTENT,
    AnchorObservation,
)
from agents_remember.models.knowledge_files.canonical import canonical_text
from agents_remember.models.tokens import count_response_tokens
from agents_remember.models.tools.tool_answer import bound_for
from agents_remember.worktrees.modules.onboarding_trace import onboarding_trace_result
from agents_remember.worktrees.worktree_contract import load_contract
from knowledge_writer_test_support import CODE_FILE, build_world, commit_all, git


def _diff_block(prefix: str, size_bytes: int) -> str:
    line = f"+{prefix} " + ("x" * 58) + "\n"
    count = max(1, size_bytes // len(line.encode("utf-8")))
    return line * count


def _base_bundle(**overrides: Any) -> dict[str, Any]:
    bundle: dict[str, Any] = {
        "schema": "ar-curation-bundle/v1",
        "state": "complete",
        "incomplete": [],
        "truncated": False,
        "truncationReason": None,
        "gitMeta": {"owner": "leaf-adaptive"},
        "summary": {
            "linkedItems": 0,
            "unexplainedHunks": 0,
            "uncoveredFiles": 0,
            "otherWorklistItems": 0,
            "staleReferenceAnchors": 0,
            "blockingDeferrals": 0,
            "touchedStaleDependents": 0,
        },
        "invariantCatalog": {},
        "familyCatalog": {},
        "linkedItems": [],
        "unexplainedHunks": [],
    }
    bundle.update(overrides)
    return bundle


def _linked_item(
    idx: int,
    diff: str,
    *,
    anchor_kind: str = "symbol",
    inv_id: str = "INV-AAA001",
) -> dict[str, Any]:
    locator: dict[str, Any] = (
        {"kind": "file"} if anchor_kind == "file" else {"kind": "symbol", "name": f"fn_{idx}"}
    )
    return {
        "worklistItemId": f"wl-link-{idx}",
        "worklistItemKind": "touched_invariant",
        "invariantId": inv_id,
        "planning": "unplanned",
        "satisfiedBy": None,
        "anchors": [
            {
                "entryId": f"RLZ-{idx:04d}",
                "entryKind": "realizes",
                "entryClass": "touched",
                "path": f"pkg/mod_{idx}.py",
                "locator": locator,
            }
        ],
        "hunks": [
            {
                "path": f"pkg/mod_{idx}.py",
                "hunkSubject": f"hunk:pkg/mod_{idx}.py@sha256:{idx:064x}",
                "baseSpan": [1, 1],
                "candidateSpan": [1, 40],
                "diffText": diff,
            }
        ],
    }


def _remaining_hunk(idx: int, diff: str) -> dict[str, Any]:
    return {
        "worklistItemId": f"wl-rem-{idx}",
        "worklistItemKind": "unexplained_hunk",
        "hunkSubject": f"hunk:pkg/rem_{idx}.py@sha256:{idx:064x}",
        "path": f"pkg/rem_{idx}.py",
        "status": "modified",
        "coverageState": "covered",
        "admits": ["no_invariant", "realization"],
        "baseSpan": [1, 1],
        "candidateSpan": [1, 40],
        "diffText": diff,
    }


def _fence_bodies(md: str) -> list[str]:
    return [segment.split("\n```", 1)[0] for segment in md.split("```diff\n")[1:]]


def test_adaptive_clamping_scales_across_small_medium_and_large_bundles() -> None:
    inv_catalog = {
        "INV-AAA001": {
            "id": "INV-AAA001",
            "title": "Sample invariant",
            "statement": "Preserves invariant behavior.",
        }
    }

    # Small (< 45 KB formatted): normal 3000 B hunks remain unclamped; whole-file 1000 B stays at 600 B.
    small_items = [_linked_item(i, _diff_block(f"s{i}", 3000)) for i in range(1, 5)]
    small_items.append(_linked_item(5, _diff_block("wf", 1000), anchor_kind="file"))
    small_md = render_curation_bundle_markdown(
        _base_bundle(invariantCatalog=inv_catalog, linkedItems=small_items)
    )
    assert len(small_md.encode("utf-8")) <= TARGET_SINGLE_READ_MD_BYTES
    assert small_md.count("[diff preview clamped at") == 1
    assert f"[diff preview clamped at {DEFAULT_MAX_MD_WHOLE_FILE_HUNK_BYTES}/" in small_md

    # Medium-large (T(4096) > 45 KB formatted >= T(1200)): adapts across linked AND remaining, leaves small untouched.
    med_linked = [_linked_item(i, _diff_block(f"ml{i}", 3500)) for i in range(1, 8)]
    med_rem = [_remaining_hunk(i, _diff_block(f"mr{i}", 3500)) for i in range(8, 15)]
    med_rem.append(_remaining_hunk(99, _diff_block("small", 1000)))
    med_bundle = _base_bundle(
        invariantCatalog=inv_catalog,
        linkedItems=med_linked,
        unexplainedHunks=med_rem,
    )
    med_md = render_curation_bundle_markdown(med_bundle)
    med_md_repeat = render_curation_bundle_markdown(med_bundle)
    assert med_md == med_md_repeat
    assert len(med_md.encode("utf-8")) <= TARGET_SINGLE_READ_MD_BYTES
    linked_part = med_md.split("## Linked invariants")[1].split("## Remaining unexplained")[0]
    rem_part = med_md.split("## Remaining unexplained")[1]
    assert "[diff preview clamped at" in linked_part
    assert "[diff preview clamped at" in rem_part
    assert "pkg/rem_99.py" in rem_part
    assert "for pkg/rem_99.py" not in rem_part
    max_body = max(len(body.encode("utf-8")) for body in _fence_bodies(med_md))
    assert MIN_ADAPTIVE_MD_HUNK_BYTES < max_body < DEFAULT_MAX_MD_HUNK_BYTES

    # 2x large (T(1200) > 45 KB formatted): hits 1200 B floor cleanly without crushing below floor.
    large_rem = [_remaining_hunk(i, _diff_block(f"lg{i}", 2500)) for i in range(1, 43)]
    large_md = render_curation_bundle_markdown(_base_bundle(unexplainedHunks=large_rem))
    assert len(large_md.encode("utf-8")) > TARGET_SINGLE_READ_MD_BYTES
    assert f"[diff preview clamped at {MIN_ADAPTIVE_MD_HUNK_BYTES}/" in large_md
    for body in _fence_bodies(large_md):
        assert len(body.encode("utf-8")) <= MIN_ADAPTIVE_MD_HUNK_BYTES


def test_adaptive_clamping_never_returns_clamped_output_larger_than_unclamped() -> None:
    prose = " ".join(["word"] * 8700)
    just_over_floor = ("+" + ("x" * 59) + "\n") * 19 + ("+" + ("y" * 39) + "\n") + "+z\n"
    assert len(just_over_floor.encode("utf-8")) > MIN_ADAPTIVE_MD_HUNK_BYTES
    bundle = _base_bundle(
        incomplete=[{"input": "meta", "detail": prose}],
        unexplainedHunks=[_remaining_hunk(1, just_over_floor)],
    )
    md = render_curation_bundle_markdown(bundle)
    assert len(md.encode("utf-8")) > TARGET_SINGLE_READ_MD_BYTES
    assert "[diff preview clamped at" not in md


def test_explicit_max_hunk_bytes_override_and_custom_target_bytes() -> None:
    inv_catalog = {
        "INV-AAA001": {
            "id": "INV-AAA001",
            "title": "Override check",
            "statement": "Verifies explicit caps.",
        }
    }
    items = [_linked_item(i, _diff_block(f"ov{i}", 3500)) for i in range(1, 17)]
    items.append(_linked_item(99, _diff_block("wf", 900), anchor_kind="file"))
    bundle = _base_bundle(invariantCatalog=inv_catalog, linkedItems=items)

    fixed_md = render_curation_bundle_markdown(bundle, max_hunk_bytes=3000)
    assert len(fixed_md.encode("utf-8")) > TARGET_SINGLE_READ_MD_BYTES
    assert "[diff preview clamped at 3000/" in fixed_md
    assert f"[diff preview clamped at {DEFAULT_MAX_MD_WHOLE_FILE_HUNK_BYTES}/" in fixed_md

    tiny_fixed = render_curation_bundle_markdown(bundle, max_hunk_bytes=400)
    assert "[diff preview clamped at 400/" in tiny_fixed
    for body in _fence_bodies(tiny_fixed):
        assert len(body.encode("utf-8")) <= 400

    custom_target = render_curation_bundle_markdown(
        _base_bundle(
            unexplainedHunks=[_remaining_hunk(i, _diff_block(f"ct{i}", 3500)) for i in range(1, 6)]
        ),
        target_bytes=12_000,
    )
    assert len(custom_target.encode("utf-8")) <= 12_000


def test_obligations_renders_after_core_sections_before_catalog_appendix() -> None:
    bundle = _base_bundle(
        summary={"otherWorklistItems": 1, "staleReferenceAnchors": 2, "blockingDeferrals": 1},
        invariantCatalog={
            "INV-AAA001": {
                "id": "INV-AAA001",
                "title": "Sample invariant",
                "statement": "Preserves order.",
            }
        },
        familyCatalog={
            "FAM-AAA001": {
                "id": "FAM-AAA001",
                "revision": 1,
                "title": "Sample family",
                "guarantee": "Groups sample invariants.",
                "reachedBy": ["INV-AAA001"],
            }
        },
        linkedItems=[_linked_item(1, _diff_block("lk", 300))],
        unexplainedHunks=[
            {
                "worklistItemId": "wl-u1",
                "worklistItemKind": "unexplained_hunk",
                "hunkSubject": f"hunk:pkg/uncovered.py@sha256:{'b' * 64}",
                "path": "pkg/uncovered.py",
                "status": "modified",
                "content": "text",
                "coverageState": "uncovered",
                "route": "pkg",
                "baseSpan": [1, 1],
                "candidateSpan": [1, 2],
                "diffText": "+x = 1\n",
            },
            _remaining_hunk(2, _diff_block("rm", 300)),
        ],
        obligations={
            "worklistItems": [
                {
                    "worklistItemId": "wl-other-1",
                    "kind": "changed_document",
                    "subject": "DPD-AAA001",
                    "advisory": False,
                    "recordPath": "knowledge/dependents/DPD-AAA001.json",
                    "facts": {"document": "docs/d.md"},
                }
            ],
            "worklistCountsByKind": {"changed_document": 1},
            "referenceAnchors": {"staleCount": 0, "cardlessSidecars": []},
            "deferrals": {"blocking": [], "warnings": []},
            "touchedStaleDependents": [],
            "unrelatedStaleDependentCount": 0,
            "unverifiableDependentCount": 0,
        },
    )
    md = render_curation_bundle_markdown(bundle)
    headings = [
        "## Summary",
        "## Uncovered changes (onboarding trace answers)",
        "## Linked invariants",
        "## Remaining unexplained hunks and non-text changes",
        "## Obligations",
        "## Catalog appendix",
    ]
    positions = [md.index(h) for h in headings]
    assert positions == sorted(positions)
    summary_sec = md.split("## Summary", 1)[1].split("\n## ", 1)[0]
    assert "| staleReferenceAnchors | 2 |" in summary_sec
    assert "| blockingDeferrals | 1 |" in summary_sec


def _obs(sidecar: str, field: str) -> AnchorObservation:
    return AnchorObservation(
        sidecar=sidecar,
        field=field,
        kind="code",
        path="pkg/x.py",
        locator="symbol:fn",
        recorded_blob="a" * 40,
        actual_blob="b" * 40,
        recorded_content="sha256:" + "1" * 64,
        actual_content="sha256:" + "2" * 64,
        state=STALE_CONTENT,
        repair=REPAIR_JUDGMENT,
        reason="content changed",
    )


def test_judgment_refs_numeric_dedup_over_caps_and_legacy_fallback() -> None:
    # Multi-target dedup + numeric sort
    dedup = _aggregate_reference_anchors(
        [
            _obs("onboarding/pkg/a.py.json", "references.10.targets.0"),
            _obs("onboarding/pkg/a.py.json", "references.2.targets.0"),
            _obs("onboarding/pkg/a.py.json", "references.2.targets.1"),
            _obs("onboarding/pkg/a.py.json", "references.1.targets.0"),
        ],
        {"onboarding/pkg/a.py.md": b"# a\n"},
    )
    assert dedup["bySidecar"][0]["judgmentRefs"] == ["1", "2", "10"]

    # Over per-sidecar cap (30 > 20) and over global cap (15 * 20 = 300 > 200)
    over_sidecar = _aggregate_reference_anchors(
        [_obs("onboarding/pkg/big.py.json", f"references.{i}.targets.0") for i in range(1, 31)],
        {"onboarding/pkg/big.py.md": b"# big\n"},
    )
    row = over_sidecar["bySidecar"][0]
    assert len(row["judgmentAnchors"]) == MAX_JUDGMENT_ANCHORS_PER_SIDECAR
    assert row["judgmentRefs"] == [str(i) for i in range(1, 31)]

    multi_obs = [
        _obs(f"onboarding/pkg/f{s:02d}.py.json", f"references.{i}.targets.0")
        for s in range(15)
        for i in range(1, MAX_JUDGMENT_ANCHORS_PER_SIDECAR + 1)
    ]
    multi = _aggregate_reference_anchors(
        multi_obs, {f"onboarding/pkg/f{s:02d}.py.md": b"# f\n" for s in range(15)}
    )
    assert sum(len(r["judgmentAnchors"]) for r in multi["bySidecar"]) == MAX_JUDGMENT_ANCHORS_TOTAL
    tail = multi["bySidecar"][-1]
    assert tail["judgmentAnchors"] == []
    assert tail["judgmentRefs"] == [str(i) for i in range(1, 21)]

    md = render_curation_bundle_markdown(
        _base_bundle(
            obligations={
                "worklistItems": [],
                "worklistCountsByKind": {},
                "referenceAnchors": multi,
                "deferrals": {"blocking": [], "warnings": []},
                "touchedStaleDependents": [],
                "unrelatedStaleDependentCount": 0,
                "unverifiableDependentCount": 0,
            }
        )
    )
    assert "| document / sidecar | repairable | judgment | judgment refs | states |" in md
    assert "| `pkg/f14.py.md` | 0 | 20 | 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12 (+8 in JSON) |" in md

    # Legacy JSON bundle without judgmentRefs falls back cleanly to judgmentAnchors
    legacy_md = render_curation_bundle_markdown(
        _base_bundle(
            obligations={
                "worklistItems": [],
                "worklistCountsByKind": {},
                "referenceAnchors": {
                    "denominator": 5,
                    "staleCount": 5,
                    "repairableCount": 0,
                    "judgmentCount": 5,
                    "repairableDocuments": [],
                    "judgmentDocuments": ["pkg/legacy.py.md"],
                    "cardlessSidecars": [],
                    "bySidecar": [
                        {
                            "document": "pkg/legacy.py.md",
                            "sidecar": "onboarding/pkg/legacy.py.json",
                            "repairableCount": 0,
                            "judgmentCount": 5,
                            "states": {"stale:content": 5},
                            "judgmentAnchors": [
                                {"field": "references.7.targets.0"},
                                {"field": "references.2.targets.0"},
                            ],
                            "judgmentAnchorsTruncated": 3,
                        },
                        {
                            "document": "pkg/empty.py.md",
                            "sidecar": "onboarding/pkg/empty.py.json",
                            "repairableCount": 0,
                            "judgmentCount": 1,
                            "states": {"stale:content": 1},
                            "judgmentAnchors": [],
                            "judgmentAnchorsTruncated": 0,
                        },
                    ],
                },
                "deferrals": {"blocking": [], "warnings": []},
                "touchedStaleDependents": [],
                "unrelatedStaleDependentCount": 0,
                "unverifiableDependentCount": 0,
            }
        )
    )
    assert "| `pkg/legacy.py.md` | 0 | 5 | 2, 7 (+more in JSON) |" in legacy_md
    assert "| `pkg/empty.py.md` | 0 | 1 | — |" in legacy_md


def test_obligations_markdown_25_row_caps_preserve_kind_headers() -> None:
    wl_items = [
        {
            "worklistItemId": f"wl-cd-{i}",
            "kind": "changed_document",
            "subject": f"DPD-{i:04d}",
            "advisory": False,
            "recordPath": f"knowledge/dependents/DPD-{i:04d}.json",
            "facts": {"document": f"docs/d{i}.md"},
        }
        for i in range(1, 29)
    ] + [
        {
            "worklistItemId": f"wl-ot-{i}",
            "kind": "onboarding_trace",
            "subject": f"onboarding/pkg/f{i}.py.md",
            "advisory": False,
            "facts": {"markdown": f"onboarding/pkg/f{i}.py.md", "sources": [f"pkg/f{i}.py"]},
        }
        for i in range(1, 3)
    ]
    blocking = [
        {
            "code": "knowledge-deferral-due-file",
            "deferralIds": [f"DFR-{i:04d}"],
            "recordId": f"DPD-{i:04d}",
            "document": f"docs/d{i}.md",
            "recordPath": f"knowledge/dependents/DPD-{i:04d}.json",
            "owner": "curator",
            "condition": {"file": f"pkg/f{i}.py"},
        }
        for i in range(1, 28)
    ]
    touched = [
        {
            "recordId": f"DPD-T{i:03d}",
            "recordPath": f"knowledge/dependents/DPD-T{i:03d}.json",
            "document": f"docs/t{i}.md",
            "state": "stale",
            "stalenessState": "stale",
            "deferred": False,
            "touchedBy": ["stands_on"],
            "inChangedDocumentWorklist": False,
        }
        for i in range(1, 28)
    ]
    md = render_curation_bundle_markdown(
        _base_bundle(
            obligations={
                "worklistItems": wl_items,
                "worklistCountsByKind": {"changed_document": 28, "onboarding_trace": 2},
                "referenceAnchors": {"staleCount": 0, "cardlessSidecars": []},
                "deferrals": {
                    "blocking": blocking,
                    "warnings": [{"code": "w1"}, {"code": "w2"}],
                },
                "touchedStaleDependents": touched,
                "unrelatedStaleDependentCount": 4,
                "unverifiableDependentCount": 0,
            }
        )
    )
    wl_sec = md.split("### Non-invariant worklist items")[1].split("\n### ")[0]
    assert "**changed_document** (28)" in wl_sec
    assert "**onboarding_trace** (2)" in wl_sec
    assert wl_sec.count("\n  - `") == 25
    assert "- (+5 more in `curation-bundle.json`)" in wl_sec

    dfr_sec = md.split("### Dependent deferrals (DFR-*)")[1].split("\n### ")[0]
    assert dfr_sec.count("`DFR-") == 25
    assert "- (+2 more in `curation-bundle.json`)" in dfr_sec
    assert "Non-blocking deferral warnings: 2" in dfr_sec

    td_sec = md.split("### Touched stale dependents")[1]
    assert td_sec.count("`DPD-T") == 25
    assert "- (+2 more in `curation-bundle.json`)" in td_sec
    assert "Unrelated pre-existing stale dependents: 4" in td_sec


def test_leaf_bundle_reuses_sides_without_rereading_and_matches_leaf_worklist(
    tmp_path: Any, monkeypatch: Any
) -> None:
    world = build_world(tmp_path)
    (world.code / CODE_FILE).write_text(
        (world.code / CODE_FILE).read_text(encoding="utf-8") + "\n# touch for trace\n",
        encoding="utf-8",
    )
    contract = load_contract(world.contract)
    expected_wl = leaf_worklist(contract, persist=False)
    assert expected_wl is not None

    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("bundle _leaf_completed must reuse preloaded trace sides")

    monkeypatch.setattr(onboarding_trace, "onboarding_trace_sides", _forbid)
    monkeypatch.setattr(onboarding_trace, "knowledge_tree_from_directory", _forbid)
    monkeypatch.setattr(onboarding_trace, "knowledge_tree_from_git", _forbid)

    built, meta = build_for_request(BundleRequest(contract_path=world.contract))
    assert built.document["state"] == "complete", built.document["incomplete"]
    assert meta["worklistDigest"] == expected_wl["digest"]

    # Unit check onboarding_trace_sides_from_files edge cases
    req = onboarding_trace.TraceSideRequest(
        owner="L1",
        memory_repository=world.memory,
        memory_base="HEAD",
        memory_candidate=world.memory,
        code_repository=world.code,
        code_base="HEAD",
    )
    assert (
        onboarding_trace.onboarding_trace_sides_from_files(
            req,
            base_files={"onboarding/a.md": b"# a\n"},
            candidate_files={"onboarding/a.md": b"# a\n"},
        )
        is None
    )
    mixed = onboarding_trace.onboarding_trace_sides_from_files(
        req,
        base_files={
            "knowledge/layout.json": b'{"schema":"ar-memory-layout/v2","conversion":"1"}\n'
        },
        candidate_files={"onboarding/a.md": b"# a\n"},
    )
    assert mixed is not None and mixed.incomplete is not None
    no_ver = onboarding_trace.onboarding_trace_sides_from_files(
        req,
        base_files={"knowledge/layout.json": b'{"schema":"ar-memory-layout/v2"}\n'},
        candidate_files={"knowledge/layout.json": b'{"schema":"ar-memory-layout/v2"}\n'},
    )
    assert no_ver is not None and no_ver.incomplete is not None
    unconverted_base = onboarding_trace.onboarding_trace_sides_from_files(
        req,
        base_files={"onboarding/a.md": b"# a\n"},
        candidate_files={
            "knowledge/layout.json": b'{"schema":"ar-memory-layout/v2","conversion":"1"}\n'
        },
    )
    assert unconverted_base is not None and unconverted_base.incomplete is not None


def test_formatted_read_bytes_oversized_notice_and_single_read_fit() -> None:
    assert formatted_read_bytes("") == 0
    assert formatted_read_bytes("a\n") == 2 + 3  # "1: "
    assert formatted_read_bytes("a\nb") == 3 + 3 + 3  # "1: ", "2: "
    ten_lines = "\n".join(f"L{i}" for i in range(1, 11)) + "\n"
    expected_prefix = sum(len(str(i)) + 2 for i in range(1, 11))
    assert formatted_read_bytes(ten_lines) == len(ten_lines.encode("utf-8")) + expected_prefix

    # Medium-large bundle adapts strictly on formatted_read_bytes <= 45,000 B
    # without printing an oversized-budget notice.
    inv_catalog = {
        "INV-AAA001": {
            "id": "INV-AAA001",
            "title": "Sample invariant",
            "statement": "Preserves single-read fit.",
        }
    }
    med_bundle = _base_bundle(
        invariantCatalog=inv_catalog,
        linkedItems=[_linked_item(i, _diff_block(f"m{i}", 3400)) for i in range(1, 9)],
        unexplainedHunks=[_remaining_hunk(i, _diff_block(f"r{i}", 3400)) for i in range(9, 16)],
    )
    med_md = render_curation_bundle_markdown(med_bundle)
    assert formatted_read_bytes(med_md) <= TARGET_SINGLE_READ_MD_BYTES
    assert "**Single-read budget:**" not in med_md

    # Oversized bundle holds the 1200 B floor and emits the Summary notice.
    large_bundle = _base_bundle(
        unexplainedHunks=[_remaining_hunk(i, _diff_block(f"lg{i}", 2500)) for i in range(1, 45)]
    )
    large_md = render_curation_bundle_markdown(large_bundle)
    assert formatted_read_bytes(large_md) > TARGET_SINGLE_READ_MD_BYTES
    summary_sec = large_md.split("## Summary", 1)[1].split("\n## ", 1)[0]
    assert "**Single-read budget:**" in summary_sec
    assert f"clamped to at most {MIN_ADAPTIVE_MD_HUNK_BYTES} B floor" in summary_sec
    assert f"[diff preview clamped at {MIN_ADAPTIVE_MD_HUNK_BYTES}/" in large_md


def test_obligations_worklist_item_ids_grouped_judgment_bullets_and_block_dedup() -> None:
    diff_a = "@@ -1,4 +1,4 @@\n-old_a\n+new_a\n"
    diff_b = "@@ -20,4 +20,4 @@\n-old_b\n+new_b\n"
    diff_c = "@@ -40,4 +40,4 @@\n-old_c\n+new_c\n"
    long_guarantee = ("Family guarantee prose segment covering full lifecycle. " * 14).strip()
    bundle = _base_bundle(
        invariantCatalog={
            "INV-AAA001": {"id": "INV-AAA001", "title": "First", "statement": "First holds."},
            "INV-AAA002": {"id": "INV-AAA002", "title": "Second", "statement": "Second holds."},
            "INV-AAA003": {"id": "INV-AAA003", "title": "Third", "statement": "Third holds."},
        },
        familyCatalog={
            "FAM-AAA001": {
                "id": "FAM-AAA001",
                "revision": 2,
                "title": "Long family",
                "guarantee": long_guarantee,
                "reachedBy": ["INV-AAA001"],
            }
        },
        linkedItems=[
            {
                "worklistItemId": "wl-inv-1",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-AAA001",
                "anchors": [],
                "hunks": [
                    {
                        "path": "pkg/a.py",
                        "hunkSubject": "hunk:pkg/a.py@sha256:" + "1" * 64,
                        "baseSpan": [2, 1],
                        "candidateSpan": [2, 1],
                        "diffBlockHeader": "@@ -1,4 +1,4 @@",
                        "diffText": diff_a,
                    },
                    {
                        "path": "pkg/a.py",
                        "hunkSubject": "hunk:pkg/a.py@sha256:" + "2" * 64,
                        "baseSpan": [21, 1],
                        "candidateSpan": [21, 1],
                        "diffBlockHeader": "@@ -20,4 +20,4 @@",
                        "diffText": diff_b,
                    },
                ],
            },
            {
                "worklistItemId": "wl-inv-2",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-AAA002",
                "anchors": [],
                "hunks": [
                    # Distinct hunkSubject spanning two already-printed diff blocks must split
                    # and emit back-references; a second distinct subject sharing [H1] coalesces
                    # onto the same [H1] span-list back-reference bullet.
                    {
                        "path": "pkg/a.py",
                        "hunkSubject": "hunk:pkg/a.py@sha256:" + "3" * 64,
                        "baseSpan": [3, 1],
                        "candidateSpan": [3, 1],
                        "diffBlockHeader": "@@ -1,4 +1,4 @@",
                        "diffText": diff_a,
                    },
                    {
                        "path": "pkg/a.py",
                        "hunkSubject": "hunk:pkg/a.py@sha256:" + "3" * 64,
                        "baseSpan": [22, 1],
                        "candidateSpan": [22, 1],
                        "diffBlockHeader": "@@ -20,4 +20,4 @@",
                        "diffText": diff_b,
                    },
                    {
                        "path": "pkg/a.py",
                        "hunkSubject": "hunk:pkg/a.py@sha256:" + "4" * 64,
                        "baseSpan": [4, 1],
                        "candidateSpan": [4, 1],
                        "diffBlockHeader": "@@ -1,4 +1,4 @@",
                        "diffText": diff_a,
                    },
                ],
            },
            {
                "worklistItemId": "wl-inv-3",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-AAA003",
                "anchors": [],
                "hunks": [
                    # Mixed unprinted-before-printed split block: prints [H3] for diff_c and
                    # resolves diff_a to [H1] (not [H3] via _by_subject precedence).
                    {
                        "path": "pkg/a.py",
                        "hunkSubject": "hunk:pkg/a.py@sha256:" + "5" * 64,
                        "baseSpan": [41, 1],
                        "candidateSpan": [41, 1],
                        "diffBlockHeader": "@@ -40,4 +40,4 @@",
                        "diffText": diff_c,
                    },
                    {
                        "path": "pkg/a.py",
                        "hunkSubject": "hunk:pkg/a.py@sha256:" + "5" * 64,
                        "baseSpan": [5, 1],
                        "candidateSpan": [5, 1],
                        "diffBlockHeader": "@@ -1,4 +1,4 @@",
                        "diffText": diff_a,
                    },
                ],
            },
        ],
        unexplainedHunks=[
            {
                "worklistItemId": "wl-cov-file-1",
                "worklistItemKind": "unexplained_file",
                "path": "pkg/del.bin",
                "status": "deleted",
                "content": "binary",
                "coverageState": "covered",
                "admits": ["no_invariant"],
                "rowSubject": "file:pkg/del.bin",
            }
        ],
        obligations={
            "worklistItems": [
                {
                    "worklistItemId": "sha256:" + "a" * 64,
                    "kind": "changed_document",
                    "subject": "DPD-AAA001",
                    "advisory": False,
                    "recordPath": "knowledge/dependents/DPD-AAA001.json",
                    "facts": {"document": "docs/a.md"},
                }
            ],
            "worklistCountsByKind": {"changed_document": 1},
            "referenceAnchors": {
                "denominator": 30,
                "staleCount": 30,
                "repairableCount": 0,
                "judgmentCount": 30,
                "repairableDocuments": [],
                "judgmentDocuments": ["pkg/a.py.md", "pkg/b.py.md"],
                "cardlessSidecars": [],
                "bySidecar": [
                    {
                        "document": "pkg/a.py.md",
                        "sidecar": "onboarding/pkg/a.py.json",
                        "repairableCount": 0,
                        "judgmentCount": 3,
                        "states": {"stale:content": 3},
                        "judgmentRefs": ["1", "2", "10"],
                        "judgmentAnchors": [
                            {
                                "field": "references.10.targets.0",
                                "path": "pkg/a.py",
                                "locator": "symbol:fn_z",
                                "state": "stale:content",
                            },
                            {
                                "field": "references.2.targets.0",
                                "path": "pkg/a.py",
                                "locator": "file",
                                "state": "stale:content",
                            },
                            {
                                "field": "references.1.targets.0",
                                "path": "pkg/a.py",
                                "locator": "file",
                                "state": "stale:content",
                            },
                        ],
                    },
                    {
                        "document": "pkg/b.py.md",
                        "sidecar": "onboarding/pkg/b.py.json",
                        "repairableCount": 0,
                        "judgmentCount": 27,
                        "states": {"stale:content": 27},
                        "judgmentRefs": [str(i) for i in range(1, 28)],
                        "judgmentAnchors": [
                            {
                                "field": f"references.{i}.targets.0",
                                "path": f"pkg/b_{i}.py",
                                "locator": f"symbol:fn_{i}",
                                "state": "stale:content",
                            }
                            for i in range(1, 28)
                        ],
                    },
                ],
            },
            "deferrals": {"blocking": [], "warnings": []},
            "touchedStaleDependents": [],
            "unrelatedStaleDependentCount": 0,
            "unverifiableDependentCount": 0,
        },
    )
    md = render_curation_bundle_markdown(bundle)
    # Duplicate diff fence eliminated across split-block groups; INV-AAA002 coalesces both [H1]
    # subjects into one span-list bullet; INV-AAA003 prints [H3] and routes diff_a back to [H1].
    assert md.count("```diff") == 3
    inv2_sec = md.split("### INV-AAA002")[1].split("### INV-AAA003")[0]
    assert (
        "- hunk [H1] `pkg/a.py` base 3,1 -> candidate 3,1, base 4,1 -> candidate 4,1 "
        "(same unified diff block as [H1] above)"
    ) in inv2_sec
    assert "same unified diff block as [H2] above" in inv2_sec
    inv3_sec = md.split("### INV-AAA003")[1].split("\n## ")[0]
    assert "- hunk [H3] `pkg/a.py` base 41,1 -> candidate 41,1" in inv3_sec
    assert (
        "- hunk [H1] `pkg/a.py` base 5,1 -> candidate 5,1 (same unified diff block as [H1] above)"
    ) in inv3_sec
    # worklistItemId present on non-invariant item and covered unexplained_file
    assert f"worklistItemId: `sha256:{'a' * 64}`" in md
    assert "rowSubject: `file:pkg/del.bin` | worklistItemId: `wl-cov-file-1`" in md
    # Grouped identical target/locator refs in numeric order + 25-bullet cap
    assert "- `onboarding/pkg/a.py.md` `[refs 1, 2]` (`stale:content`): `pkg/a.py` `file`" in md
    assert "- `onboarding/pkg/a.py.md` `[ref 10]` (`stale:content`): `pkg/a.py` `symbol:fn_z`" in md
    assert md.index("[refs 1, 2]") < md.index("[ref 10]")
    assert "- (+4 more; JSON keeps up to 20 per sidecar)" in md
    # Long family guarantee is capped cleanly in Catalog appendix
    assert 'knowledge_read(view="records", recordIds=["FAM-AAA001"])' in md


def test_onboarding_trace_sides_from_files_matches_fresh_with_stray_and_orphan_files(
    tmp_path: Any,
) -> None:
    world = build_world(tmp_path)
    code_base = git(world.code, "rev-parse", "HEAD")
    blobs = onboarding_trace.worktree_code_blobs(world.code, [CODE_FILE, "docs/a.md"])
    # Add stray files, orphan dependent .md, paired dependent .json/.md, history README, and route index.
    stray_base = {
        "onboarding/notes.txt": b"stray note in base\n",
        "onboarding/pkg/tmp.bak": b"backup in base\n",
        "onboarding/overview.index.json": b'{"routes": []}\n',
        "knowledge/dependents/DPD-0RPH9N-doc.md": b"# orphan dependent markdown\n",
        "knowledge/dependents/DPD-RE4K01-doc.json": canonical_text(
            {
                "schema": "ar-dependent/v1",
                "id": "DPD-RE4K01",
                "revision": 1,
                "document": "docs/a.md",
                "stands_on": [{"kind": "file", "path": CODE_FILE, "blob": blobs[CODE_FILE]}],
                "confirmed": {
                    "task": "260101-DEMO-L1",
                    "role": "curator",
                    "commit": code_base,
                    "statement": "Confirmed.",
                },
                "origin": {"task": "260101-DEMO-L1"},
            }
        ).encode("utf-8"),
        "knowledge/dependents/DPD-RE4K01-doc.md": b"# paired dependent prose\n",
        "knowledge/history/README.md": b"# stray history readme\n",
    }
    for rel, data in stray_base.items():
        target = world.memory / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    base_commit = commit_all(world.memory, "add stray and dependent files")

    # Mutate stray files and add an uncommitted stray file in K_C
    (world.memory / "onboarding/notes.txt").write_bytes(b"edited stray note\n")
    (world.memory / "onboarding/uncommitted.tmp").write_bytes(b"temp\n")
    (world.memory / "knowledge/dependents/DPD-0RPH9N-doc.md").write_bytes(b"# edited orphan\n")

    req = onboarding_trace.TraceSideRequest(
        owner="260101-DEMO-L1",
        memory_repository=world.memory,
        memory_base=base_commit,
        memory_candidate=world.memory,
        code_repository=world.code,
        code_base=code_base,
    )
    base_snap = git_tree_snapshot(world.memory, base_commit)
    cand_snap = directory_snapshot(world.memory)
    fresh = onboarding_trace.onboarding_trace_sides(req)
    preloaded = onboarding_trace.onboarding_trace_sides_from_files(
        req,
        base_files=base_snap.files,
        candidate_files=cand_snap.files,
        converted_base=False,
    )
    assert fresh is not None and preloaded is not None
    assert preloaded == fresh

    excluded = (
        "onboarding/notes.txt",
        "onboarding/pkg/tmp.bak",
        "onboarding/uncommitted.tmp",
        "onboarding/overview.index.json",
        "knowledge/dependents/DPD-0RPH9N-doc.md",
        "knowledge/dependents/DPD-RE4K01-doc.md",
        "knowledge/history/README.md",
    )
    for rel in excluded:
        assert rel not in preloaded.base and rel not in preloaded.candidate
        assert rel not in fresh.base and rel not in fresh.candidate
    assert "knowledge/dependents/DPD-RE4K01-doc.json" in preloaded.base
    assert "knowledge/dependents/DPD-RE4K01-doc.json" in preloaded.candidate

    contract = load_contract(world.contract)
    ctx = onboarding_trace.trace_context(contract)
    res_preloaded = onboarding_trace_result(
        ctx, [CODE_FILE, "docs/a.md"], preloaded, code_blobs=blobs
    )
    res_fresh = onboarding_trace_result(ctx, [CODE_FILE, "docs/a.md"], fresh, code_blobs=blobs)
    assert res_preloaded == res_fresh
    assert res_preloaded.problems == ()
    assert res_preloaded.items
    assert all("docs/a.md" not in item.sources for item in res_preloaded.items)


def test_curation_bundle_answer_reports_formatted_bytes_and_estimated_reads(tmp_path: Path) -> None:
    world = build_world(tmp_path)
    (world.code / CODE_FILE).write_text("def alpha():\n    return 2\n", encoding="utf-8")
    live_answer = run_curation_bundle_view(
        BundleRequest(contract_path=world.contract),
        directory=tmp_path / "reports",
        repository_id="demo",
    )
    payload = live_answer["payload"]
    md_text = Path(payload["markdownReport"]).read_text(encoding="utf-8")
    expected_bytes = formatted_read_bytes(md_text)
    assert payload["formattedBytes"] == expected_bytes
    assert expected_bytes <= TARGET_SINGLE_READ_MD_BYTES
    assert payload["estimatedReads"] == 1
    assert count_response_tokens(live_answer) <= bound_for("knowledge_read")

    # Oversized bundle reports formattedBytes > TARGET_SINGLE_READ_MD_BYTES and estimatedReads >= 2.
    large_rem = [
        {
            "path": f"pkg/over_{i:02d}.py",
            "hunkSubject": f"hunk:pkg/over_{i:02d}.py:1",
            "change": "modified",
            "diffText": _diff_block(f"O{i:02d}", 2400),
            "baseSpan": {"start": 1, "count": 5},
            "candidateSpan": {"start": 1, "count": 20},
        }
        for i in range(40)
    ]
    large_doc = _base_bundle(unexplainedHunks=large_rem)
    large_md = render_curation_bundle_markdown(large_doc)
    built = BuiltBundle(
        document=large_doc,
        json_bytes=b"{}",
        markdown=large_md,
        markdown_bytes=large_md.encode("utf-8"),
        digest="a" * 64,
    )
    oversized_answer = _answer(
        built,
        tmp_path / "reports" / "knowledge-curation-bundle-aaaaaaaaaaaaaaaa.json",
        tmp_path / "reports" / "knowledge-curation-bundle-aaaaaaaaaaaaaaaa.md",
        BundleRequest(),
        "demo",
    )
    over_payload = oversized_answer["payload"]
    expected_large = formatted_read_bytes(large_md)
    assert expected_large > TARGET_SINGLE_READ_MD_BYTES
    assert over_payload["formattedBytes"] == expected_large
    assert over_payload["estimatedReads"] == math.ceil(expected_large / TARGET_SINGLE_READ_MD_BYTES)
    assert over_payload["estimatedReads"] >= 2
    assert f"~{over_payload['estimatedReads']} reads" in large_md
    assert count_response_tokens(oversized_answer) <= bound_for("knowledge_read")
