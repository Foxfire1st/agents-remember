"""Focused unit tests for compact, self-contained ``curation_bundle`` Markdown rendering."""

from __future__ import annotations

from typing import Any

from agents_remember.application.knowledge_curation_bundle.render_md import (
    DEFAULT_MAX_MD_HUNK_BYTES,
    render_curation_bundle_markdown,
)


def _minimal_bundle(**overrides: Any) -> dict[str, Any]:
    bundle: dict[str, Any] = {
        "schema": "ar-curation-bundle/v1",
        "state": "complete",
        "incomplete": [],
        "truncated": False,
        "truncationReason": None,
        "gitMeta": {"owner": "leaf-5"},
        "summary": {},
        "invariantCatalog": {},
        "familyCatalog": {},
        "linkedItems": [],
        "unexplainedHunks": [],
    }
    bundle.update(overrides)
    return bundle


def test_markdown_supports_generic_status_badges_legacy_bundles_and_incomplete_state() -> None:
    bundle = _minimal_bundle(
        invariantCatalog={
            "INV-LEGACY": {
                "id": "INV-LEGACY",
                "revision": 1,
                "title": "Pre-status invariant",
                "statement": "Still holds.",
                "applicability": "All files.",
                "conditions": [],
                "exclusions": [],
            },
            "INV-EMPTY": {
                "id": "INV-EMPTY",
                "revision": 1,
                "status": "",
                "title": "Empty status invariant",
                "statement": "No badge emitted.",
                "applicability": "All files.",
                "conditions": [],
                "exclusions": [],
            },
            "INV-CUSTOM": {
                "id": "INV-CUSTOM",
                "revision": 3,
                "status": "deprecated",
                "title": "Custom status invariant",
                "statement": "Being phased out.",
                "applicability": "Old route.",
                "conditions": ["Only legacy callers."],
                "exclusions": ["New callers."],
            },
        },
        familyCatalog={
            "FAM-LEGACY": {
                "id": "FAM-LEGACY",
                "revision": 1,
                "title": "Legacy family",
                "guarantee": "Legacy guarantee.",
                "reachedBy": ["touched:INV-LEGACY"],
            },
            "FAM-CUSTOM": {
                "id": "FAM-CUSTOM",
                "revision": 2,
                "status": "frozen",
                "title": "Frozen family",
                "guarantee": "Frozen guarantee.",
                "reachedBy": ["touched:INV-CUSTOM"],
            },
        },
        linkedItems=[
            {
                "worklistItemId": "wl-legacy",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-LEGACY",
                "anchors": [],
                "hunks": [],
            },
            {
                "worklistItemId": "wl-empty",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-EMPTY",
                "anchors": [],
                "hunks": [],
            },
            {
                "worklistItemId": "wl-custom",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-CUSTOM",
                "anchors": [],
                "hunks": [],
            },
        ],
    )
    md = render_curation_bundle_markdown(bundle)
    assert "### INV-LEGACY r1 — touched_invariant (0 hunks)\n" in md
    assert "### INV-EMPTY r1 — touched_invariant (0 hunks)\n" in md
    assert "### INV-CUSTOM r3 — touched_invariant (0 hunks) [deprecated]" in md
    assert "- conditions: Only legacy callers." in md
    assert "- exclusions: New callers." in md
    assert "`INV-CUSTOM` r3 — Custom status invariant [deprecated]" in md
    assert (
        "`FAM-LEGACY` r1 — Legacy family; reached by: touched:INV-LEGACY; "
        "guarantee: Legacy guarantee."
    ) in md
    assert (
        "`FAM-CUSTOM` r2 — Frozen family [frozen]; reached by: touched:INV-CUSTOM; "
        "guarantee: Frozen guarantee."
    ) in md

    incomplete_md = render_curation_bundle_markdown(
        _minimal_bundle(state="incomplete", incomplete=[{"input": "C", "detail": "missing tree"}])
    )
    assert "- state: **incomplete**" in incomplete_md
    assert "- incomplete: C: missing tree" in incomplete_md
    assert "## Summary" in incomplete_md


def test_pure_unique_match_classification_and_compact_moved_section() -> None:
    shared_hunk = {
        "path": "pkg/a.py",
        "hunkSubject": "hunk:pkg/a.py@sha256:111..sha256:222",
        "baseSpan": [10, 2],
        "candidateSpan": [12, 2],
        "diffText": "@@ -10,2 +12,2 @@\n-old\n+new\n",
    }
    bundle = _minimal_bundle(
        invariantCatalog={
            "INV-MOVED": {
                "id": "INV-MOVED",
                "revision": 1,
                "status": "retired",
                "title": "Moved only",
                "statement": "Moved cleanly.",
                "applicability": "pkg/a.py",
                "conditions": [],
                "exclusions": [],
            },
        },
        linkedItems=[
            {
                "worklistItemId": "wl-pure-moved",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-MOVED",
                "anchors": [
                    {
                        "entryId": "RLZ-M1",
                        "entryKind": "realization",
                        "path": "pkg/a.py",
                        "entryClass": "moved_or_absent",
                        "baseSpan": [1, 3],
                        "candidateSpan": [5, 7],
                        "uniqueMatch": {"path": "pkg/b.py"},
                    },
                    {
                        "entryId": "RLZ-P1",
                        "entryKind": "realization",
                        "path": "pkg/c.py",
                        "entryClass": "carried",
                    },
                ],
                "hunks": [shared_hunk],
            },
            {
                "worklistItemId": "wl-mixed-touched",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-MIX-TOUCHED",
                "anchors": [
                    {
                        "entryId": "RLZ-1",
                        "path": "pkg/a.py",
                        "entryClass": "moved_or_absent",
                        "uniqueMatch": {"path": "pkg/b.py"},
                    },
                    {"entryId": "RLZ-2", "path": "pkg/a.py", "entryClass": "touched"},
                ],
                "hunks": [shared_hunk],
            },
            {
                "worklistItemId": "wl-same-anchor-touched",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-SAME-TOUCHED",
                "anchors": [
                    {
                        "entryId": "RLZ-3",
                        "path": "pkg/a.py",
                        "entryClass": "touched",
                        "uniqueMatch": {"path": "pkg/b.py"},
                    },
                ],
                "hunks": [],
            },
            {
                "worklistItemId": "wl-mixed-stale-anchor",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-MIX-STALE",
                "anchors": [
                    {
                        "entryId": "RLZ-4",
                        "path": "pkg/a.py",
                        "entryClass": "moved_or_absent",
                        "uniqueMatch": {"path": "pkg/b.py"},
                    },
                    {"entryId": "RLZ-5", "path": "pkg/d.py", "entryClass": "stale_at_base"},
                ],
                "hunks": [],
            },
            {
                "worklistItemId": "wl-unmatched-moved",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-UNMATCHED",
                "anchors": [
                    {
                        "entryId": "RLZ-6",
                        "path": "pkg/a.py",
                        "entryClass": "moved_or_absent",
                        "uniqueMatch": {"path": "pkg/b.py"},
                    },
                    {"entryId": "RLZ-7", "path": "pkg/e.py", "entryClass": "moved_or_absent"},
                ],
                "hunks": [],
            },
            {
                "worklistItemId": "wl-stale-kind",
                "worklistItemKind": "stale_invariant",
                "invariantId": "INV-STALE-KIND",
                "anchors": [
                    {
                        "entryId": "RLZ-8",
                        "path": "pkg/a.py",
                        "entryClass": "moved_or_absent",
                        "uniqueMatch": {"path": "pkg/b.py"},
                    },
                ],
                "hunks": [],
            },
        ],
    )
    md = render_curation_bundle_markdown(bundle)
    moved_part, linked_part = md.split("## Linked invariants")
    assert "## Moved invariants (unique match)" in moved_part
    assert "INV-MOVED r1 — touched_invariant (1 hunks) [retired]" in moved_part
    assert "- statement: Moved cleanly." in moved_part
    assert "[base 1,3 -> candidate 5,7]" in moved_part
    assert "- other anchors: 1 carried, 0 untouched" in moved_part
    assert "- hunk `hunk:pkg/a.py@sha256:111..sha256:222` base 10,2 -> candidate 12,2" in moved_part
    assert "```diff" not in moved_part
    assert "[H1]" not in moved_part

    for inv_id in (
        "INV-MIX-TOUCHED",
        "INV-SAME-TOUCHED",
        "INV-MIX-STALE",
        "INV-UNMATCHED",
        "INV-STALE-KIND",
    ):
        assert inv_id in linked_part
    assert (
        "- hunk [H1] `hunk:pkg/a.py@sha256:111..sha256:222` base 10,2 -> candidate 12,2"
        in linked_part
    )
    assert linked_part.count("```diff") == 1


def test_render_order_hunk_dedup_span_wording_and_passive_anchor_collapse() -> None:
    subj = "hunk:pkg/x.py@sha256:aaa..sha256:bbb"
    h_span_1 = {
        "path": "pkg/x.py",
        "hunkSubject": subj,
        "baseSpan": [10, 2],
        "candidateSpan": [10, 3],
        "diffText": "@@ -10,2 +10,3 @@\n-a\n+b\n",
    }
    h_span_2 = {
        "path": "pkg/x.py",
        "hunkSubject": subj,
        "baseSpan": [42, 2],
        "candidateSpan": [44, 3],
        "diffText": "@@ -42,2 +44,3 @@\n-a\n+b\n",
    }
    within_subj = "hunk:pkg/y.py@sha256:ccc..sha256:ddd"
    repeated_within = [
        {
            "path": "pkg/y.py",
            "hunkSubject": within_subj,
            "baseSpan": [i * 10, 1],
            "candidateSpan": [i * 10, 2],
            "diffText": "@@ -1 +1 @@\n-x\n+y\n",
        }
        for i in range(1, 5)
    ]
    bundle = _minimal_bundle(
        linkedItems=[
            {
                "worklistItemId": "wl-1",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-1",
                "anchors": [
                    {
                        "entryId": "A1",
                        "entryKind": "realization",
                        "path": "pkg/x.py",
                        "entryClass": "touched",
                    },
                    {
                        "entryId": "A2",
                        "entryKind": "realization",
                        "path": "pkg/r.py",
                        "entryClass": "carried",
                        "renamedTo": "pkg/r2.py",
                    },
                    {
                        "entryId": "A3",
                        "entryKind": "realization",
                        "path": "pkg/p1.py",
                        "entryClass": "carried",
                    },
                    {
                        "entryId": "A4",
                        "entryKind": "realization",
                        "path": "pkg/p2.py",
                        "entryClass": "carried",
                    },
                    {
                        "entryId": "A5",
                        "entryKind": "proof",
                        "path": "tests/t.py",
                        "entryClass": "untouched",
                    },
                ],
                "hunks": [h_span_1, *repeated_within],
            },
            {
                "worklistItemId": "wl-2",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-2",
                "anchors": [
                    {
                        "entryId": "B1",
                        "entryKind": "realization",
                        "path": "pkg/x.py",
                        "entryClass": "touched",
                    }
                ],
                "hunks": [h_span_1],
            },
            {
                "worklistItemId": "wl-3",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-3",
                "anchors": [],
                "hunks": [h_span_2],
            },
        ]
    )
    md = render_curation_bundle_markdown(bundle)
    assert "- anchor `A1` realization `pkg/x.py` (touched)" in md
    assert "- anchor `A2` realization `pkg/r.py` (carried)" in md
    assert "  - renamed to: `pkg/r2.py`" in md
    assert "- other anchors: 2 carried, 1 untouched" in md
    assert "A3" not in md and "A4" not in md and "A5" not in md
    # Item 2 has zero passive anchors, so `- other anchors:` appears only once (for item 1).
    assert md.count("- other anchors:") == 1
    assert "(+1 more spans)" in md
    assert md.count("```diff") == 2
    assert (
        f"- hunk [H1] `{subj}` (same diff as [H1] above; pkg/x.py base 10,2 -> candidate 10,3)"
        in md
    )
    assert (
        f"- hunk [H1] `{subj}` (same changed lines as [H1]; full per-span context in JSON; "
        "pkg/x.py base 42,2 -> candidate 44,3)"
    ) in md


def test_unexplained_sections_identifier_completeness_and_markdown_clamping() -> None:
    giant_lines = "".join(f"+line {i:04d} {'x' * 60}\n" for i in range(90))
    giant_diff = f"@@ -1,1 +1,90 @@\n-old\n{giant_lines}"
    assert len(giant_diff.encode("utf-8")) > DEFAULT_MAX_MD_HUNK_BYTES
    single_long_line = "+" + ("a" * 4094) + "€€€\n"
    assert len(single_long_line.encode("utf-8")) > DEFAULT_MAX_MD_HUNK_BYTES

    bundle = _minimal_bundle(
        linkedItems=[
            {
                "worklistItemId": "wl-link-giant",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-GIANT",
                "anchors": [{"entryId": "RLZ-G", "path": "pkg/g.py", "entryClass": "touched"}],
                "hunks": [
                    {
                        "path": "pkg/g.py",
                        "hunkSubject": "hunk:pkg/g.py@sha256:g1..sha256:g2",
                        "baseSpan": [1, 1],
                        "candidateSpan": [1, 90],
                        "diffText": giant_diff,
                    }
                ],
            }
        ],
        unexplainedHunks=[
            {
                "worklistItemId": "wl-unc-2",
                "worklistItemKind": "unexplained_hunk",
                "subject": "hunk:pkg/u|pipe.py@sha256:u2",
                "path": "pkg/u|pipe.py",
                "status": "modified",
                "content": "text",
                "route": "pkg|route",
                "coverageState": "uncovered",
                "admits": ["no_invariant"],
                "baseSpan": [5, 2],
                "candidateSpan": [5, 5],
                "diffText": "@@ -5,2 +5,5 @@\n-a\n-b\n+1\n+2\n+3\n+4\n+5\n",
            },
            {
                "worklistItemId": "wl-unc-1",
                "worklistItemKind": "unexplained_hunk",
                "subject": "hunk:pkg/u|pipe.py@sha256:u1",
                "path": "pkg/u|pipe.py",
                "status": "modified",
                "content": "text",
                "route": "pkg|route",
                "coverageState": "uncovered",
                "admits": ["no_invariant"],
                "baseSpan": [1, 1],
                "candidateSpan": [1, 2],
                "diffText": "@@ -1,1 +1,2 @@\n-x\n+y\n+z\n",
            },
            {
                "worklistItemId": "wl-unc-bin",
                "worklistItemKind": "unexplained_file",
                "subject": "file:pkg/bin.dat@sha256:b1",
                "path": "pkg/bin.dat",
                "status": "added",
                "content": "binary",
                "route": "pkg",
                "coverageState": "uncovered",
                "admits": ["no_invariant"],
            },
            {
                "worklistItemId": "wl-noinv",
                "worklistItemKind": "unexplained_hunk",
                "subject": "hunk:pkg/n.py@sha256:n1",
                "path": "pkg/n.py",
                "coverageState": "covered",
                "admits": ["no_invariant"],
                "satisfiedBy": "row-n",
                "baseSpan": [2, 1],
                "candidateSpan": [2, 1],
                "diffText": "@@ -2 +2 @@\n-a\n+b\n",
            },
            {
                "worklistItemId": "wl-del",
                "worklistItemKind": "unexplained_hunk",
                "subject": "hunk:pkg/d.py@sha256:d1",
                "path": "pkg/d.py",
                "coverageState": "covered",
                "admits": ["attach", "no_invariant"],
                "deleteOnly": True,
                "baseSpan": [3, 2],
                "candidateSpan": [3, 0],
                "diffText": "@@ -3,2 +3,0 @@\n-a\n-b\n",
            },
            {
                "worklistItemId": "wl-cl-2",
                "worklistItemKind": "unexplained_hunk",
                "subject": "hunk:pkg/c2.py@sha256:c1",
                "path": "pkg/c2.py",
                "coverageState": "uncovered",
                "identicalGroupId": "grp-1",
                "identicalGroupMembers": ["pkg/c1.py", "pkg/c2.py"],
                "baseSpan": [1, 1],
                "candidateSpan": [1, 90],
                "diffText": giant_diff,
            },
            {
                "worklistItemId": "wl-cl-1",
                "worklistItemKind": "unexplained_hunk",
                "subject": "hunk:pkg/c1.py@sha256:c1",
                "path": "pkg/c1.py",
                "coverageState": "uncovered",
                "identicalGroupId": "grp-1",
                "identicalGroupMembers": ["pkg/c1.py", "pkg/c2.py"],
                "baseSpan": [1, 1],
                "candidateSpan": [1, 90],
                "diffText": giant_diff,
            },
            {
                "worklistItemId": "wl-rem",
                "worklistItemKind": "unexplained_hunk",
                "subject": "hunk:pkg/rem.py@sha256:r1",
                "path": "pkg/rem.py",
                "coverageState": "covered",
                "admits": ["attach", "author", "no_invariant"],
                "baseSpan": [1, 0],
                "candidateSpan": [1, 1],
                "diffText": single_long_line,
            },
        ],
    )
    md = render_curation_bundle_markdown(bundle)
    assert md == render_curation_bundle_markdown(bundle)

    # Uncovered table: escaped pipes, +7/-3 counts, binary "—", all IDs/subjects, no diff fence.
    uncovered_sec = md.split("## Uncovered changes (onboarding trace answers)")[1].split("\n## ")[0]
    assert r"`pkg/u\|pipe.py`" in uncovered_sec
    assert r"pkg\|route" in uncovered_sec
    assert "| 2 | +7/-3 |" in uncovered_sec
    assert "| `pkg/bin.dat` | added | binary | pkg | 1 | — | — |" in uncovered_sec
    assert "curation-bundle.json" in uncovered_sec
    assert "```diff" not in uncovered_sec

    # Compact no_invariant and delete-only checklists: 1 line each, no diff fences.
    noinv_sec = md.split("## Covered changes admitting only no_invariant")[1].split("\n## ")[0]
    assert (
        "`wl-noinv` | `hunk:pkg/n.py@sha256:n1` | `pkg/n.py` (base 2,1 -> candidate 2,1)"
        in noinv_sec
    )
    assert "```diff" not in noinv_sec
    del_sec = md.split("## Delete-only changes")[1].split("\n## ")[0]
    assert (
        "`wl-del` | `hunk:pkg/d.py@sha256:d1` | `pkg/d.py` (base 3,2 -> candidate 3,0)" in del_sec
    )
    assert "```diff" not in del_sec

    # Identical-change cluster: both members' IDs/subjects, 1 clamped representative diff fence.
    cl_sec = md.split("## Identical-change clusters")[1].split("\n## ")[0]
    assert "- records: 2" in cl_sec
    assert "- worklistItemIds: `wl-cl-1`, `wl-cl-2`" in cl_sec
    assert "- subjects: `hunk:pkg/c1.py@sha256:c1`, `hunk:pkg/c2.py@sha256:c1`" in cl_sec
    assert "- hunk `hunk:pkg/c1.py@sha256:c1` base 1,1 -> candidate 1,90" in cl_sec
    assert cl_sec.count("```diff") == 1
    assert (
        f"[diff preview clamped at {DEFAULT_MAX_MD_HUNK_BYTES}/{len(giant_diff.encode('utf-8'))} "
        "B for hunk:pkg/c1.py@sha256:c1; full diff in JSON]"
    ) in cl_sec

    # Remaining unexplained hunks keep diff fence and clamp single >4096B UTF-8 line cleanly.
    rem_sec = md.split("## Remaining unexplained hunks and non-text changes")[1]
    assert rem_sec.count("```diff") == 1
    assert (
        f"[diff preview clamped at {DEFAULT_MAX_MD_HUNK_BYTES}/{len(single_long_line.encode('utf-8'))} "
        "B for hunk:pkg/rem.py@sha256:r1; full diff in JSON]"
    ) in rem_sec
    assert "€" not in rem_sec

    # Linked giant hunk clamped on whole-line boundary with exact marker and <= 4096B fence body.
    assert (
        f"[diff preview clamped at {DEFAULT_MAX_MD_HUNK_BYTES}/{len(giant_diff.encode('utf-8'))} "
        "B for hunk:pkg/g.py@sha256:g1..sha256:g2; full diff in JSON]"
    ) in md
    for segment in md.split("```diff\n")[1:]:
        fence_body = segment.split("\n```", 1)[0]
        assert len(fence_body.encode("utf-8")) <= DEFAULT_MAX_MD_HUNK_BYTES

    # Complete identifier and subject preservation across every section (JSON vs Markdown).
    expected_ids = {one["worklistItemId"] for one in bundle["linkedItems"]} | {
        one["worklistItemId"] for one in bundle["unexplainedHunks"]
    }
    observed_ids = {item_id for item_id in expected_ids if item_id in md}
    assert observed_ids == expected_ids
    expected_subjects = {
        hunk["hunkSubject"] for one in bundle["linkedItems"] for hunk in one["hunks"]
    } | {one["subject"] for one in bundle["unexplainedHunks"]}
    for subject in expected_subjects:
        assert subject.replace("|", r"\|") in md or subject in md
