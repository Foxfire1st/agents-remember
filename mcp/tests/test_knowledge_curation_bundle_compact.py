"""Focused tests for compact ``curation_bundle`` Markdown and upstream unified-3 diff dedup."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from agents_remember.application.knowledge_curation_bundle.render_md import (
    DEFAULT_MAX_MD_HUNK_BYTES,
    DEFAULT_MAX_MD_PROSE_FIELD_BYTES,
    DEFAULT_MAX_MD_STATEMENT_BYTES,
    DEFAULT_MAX_MD_WHOLE_FILE_HUNK_BYTES,
    render_curation_bundle_markdown,
)
from agents_remember.application.knowledge_curation_bundle.view import (
    BundleRequest,
    build_for_request,
)
from agents_remember.kernel.git_command import run_git
from agents_remember.models.knowledge_files import canonical_text
from agents_remember.models.knowledge_files.anchor_content import content_identity, range_bytes
from agents_remember.models.knowledge_files.documents import LAYOUT_MARKER_PATH
from test_knowledge_curation_bundle import (
    REVIEW,
    REVIEW_V1,
    World,
    _edited_review,
    _request,
)
from test_knowledge_worklist import (
    DATA,
    DATA_V1,
    LINES,
    LINES_V1,
    ORIGIN,
    OTHER,
    OTHER_V1,
    TESTS,
    TESTS_V1,
    base_memory,
)
from test_knowledge_worklist import _init as init_repository

_RAW_HUNK_SUBJECT = re.compile(r"hunk:[^`\s]+@sha256:[0-9a-f]{64}")


def _minimal_bundle(**overrides: Any) -> dict[str, Any]:
    bundle: dict[str, Any] = {
        "schema": "ar-curation-bundle/v1",
        "state": "complete",
        "incomplete": [],
        "truncated": False,
        "truncationReason": None,
        "gitMeta": {"owner": "leaf-compact"},
        "summary": {},
        "invariantCatalog": {},
        "familyCatalog": {},
        "linkedItems": [],
        "unexplainedHunks": [],
    }
    bundle.update(overrides)
    return bundle


def test_verbose_prose_caps_conditions_exclusions_and_statement_with_pointer() -> None:
    exact_600 = "c" * DEFAULT_MAX_MD_PROSE_FIELD_BYTES
    over_600 = ["cond " + ("a" * 310), "cond " + ("b" * 310)]
    long_statement = ("Important guarantee clause. " * 40).strip()
    assert len(long_statement.encode("utf-8")) > DEFAULT_MAX_MD_STATEMENT_BYTES

    bundle = _minimal_bundle(
        invariantCatalog={
            "INV-BOUNDARY": {
                "id": "INV-BOUNDARY",
                "recordPath": "knowledge/invariants/INV-BOUNDARY-exact.json",
                "revision": 1,
                "title": "Exact 600B conditions",
                "statement": "Short statement.",
                "applicability": "Short scope.",
                "conditions": [exact_600],
                "exclusions": [],
            },
            "INV-VERBOSE": {
                "id": "INV-VERBOSE",
                "recordPath": "knowledge/invariants/INV-VERBOSE-big.json",
                "revision": 4,
                "title": "Verbose rule",
                "statement": long_statement,
                "applicability": "Scope " + ("é" * 350),
                "conditions": over_600,
                "exclusions": ["excl " + ("z" * 620)],
            },
        },
        linkedItems=[
            {
                "worklistItemId": "wl-bound",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-BOUNDARY",
                "anchors": [],
                "hunks": [],
            },
            {
                "worklistItemId": "wl-verb",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-VERBOSE",
                "anchors": [],
                "hunks": [],
            },
        ],
    )
    md = render_curation_bundle_markdown(bundle)
    assert f"- conditions: {exact_600}" in md
    assert "- record: `knowledge/invariants/INV-VERBOSE-big.json`" in md
    assert 'knowledge_read(view="records", recordIds=["INV-VERBOSE"])' in md
    assert f"- conditions: [2 conditions, {len('; '.join(over_600).encode('utf-8'))} B — see" in md
    assert "- exclusions: [1 exclusion," in md
    assert long_statement not in md
    assert "Important guarantee clause." in md
    assert ("é" * 350) not in md
    assert "- applicability: Scope " in md


def test_whole_file_anchor_badge_on_anchor_and_whole_file_only_heading() -> None:
    bundle = _minimal_bundle(
        invariantCatalog={
            "INV-WF": {"id": "INV-WF", "revision": 2, "title": "Whole file only"},
            "INV-MIX": {"id": "INV-MIX", "revision": 1, "title": "Mixed locators"},
        },
        linkedItems=[
            {
                "worklistItemId": "wl-wf",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-WF",
                "anchors": [
                    {
                        "entryId": "RLZ-WF1",
                        "entryKind": "realization",
                        "path": "pkg/big.ts",
                        "entryClass": "touched",
                        "locator": {"kind": "file"},
                        "baseSpan": [1, 100],
                        "candidateSpan": [1, 105],
                    },
                    {
                        "entryId": "RLZ-P1",
                        "entryKind": "realization",
                        "path": "pkg/other.ts",
                        "entryClass": "carried",
                        "locator": {"kind": "symbol", "name": "keep"},
                    },
                ],
                "hunks": [],
            },
            {
                "worklistItemId": "wl-mix",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-MIX",
                "anchors": [
                    {
                        "entryId": "RLZ-F",
                        "entryKind": "realization",
                        "path": "pkg/big.ts",
                        "entryClass": "touched",
                        "locator": {"kind": "file"},
                    },
                    {
                        "entryId": "RLZ-S",
                        "entryKind": "realization",
                        "path": "pkg/big.ts",
                        "entryClass": "touched",
                        "locator": {"kind": "symbol", "name": "fn"},
                    },
                ],
                "hunks": [],
            },
        ],
    )
    md = render_curation_bundle_markdown(bundle)
    assert "### INV-WF r2 — touched_invariant (0 hunks) [whole-file anchor]" in md
    assert (
        "- anchor `RLZ-WF1` realization `pkg/big.ts` (touched) [whole-file anchor] "
        "[base 1,100 -> candidate 1,105]"
    ) in md
    assert "### INV-MIX r1 — touched_invariant (0 hunks)\n" in md
    assert "- anchor `RLZ-F` realization `pkg/big.ts` (touched) [whole-file anchor]" in md
    assert "- anchor `RLZ-S` realization `pkg/big.ts` (touched)\n" in md

    wf_bundle = _minimal_bundle(
        invariantCatalog={
            "INV-WF2": {
                "id": "INV-WF2",
                "revision": 1,
                "title": "Whole-file prose",
                "statement": "Short statement.",
                "applicability": "Whole repo docs.",
                "conditions": ["cond A", "cond B"],
                "exclusions": ["excl A"],
            }
        },
        linkedItems=[
            {
                "worklistItemId": "wl-wf2",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-WF2",
                "anchors": [
                    {
                        "entryId": "RLZ-WF2",
                        "entryKind": "realization",
                        "path": "pkg/big.ts",
                        "entryClass": "touched",
                        "locator": {"kind": "file"},
                    }
                ],
                "hunks": [
                    {
                        "path": "pkg/big.ts",
                        "hunkSubject": "hunk:pkg/big.ts@sha256:" + "a" * 64,
                        "baseSpan": [1, 0],
                        "candidateSpan": [1, 40],
                        "diffText": "@@ -1,0 +1,40 @@\n" + ("+const x = 1234567890;\n" * 40),
                    }
                ],
            }
        ],
    )
    wf_md = render_curation_bundle_markdown(wf_bundle)
    assert (
        'whole-file match; see curation-bundle.json or knowledge_read(view="records", recordIds=["INV-WF2"])'
        in wf_md
    )
    assert f"[diff preview clamped at {DEFAULT_MAX_MD_WHOLE_FILE_HUNK_BYTES}/" in wf_md
    assert DEFAULT_MAX_MD_WHOLE_FILE_HUNK_BYTES < DEFAULT_MAX_MD_HUNK_BYTES


def test_upstream_diff_reader_and_markdown_dedup_shared_unified3_block(
    tmp_path: Path,
) -> None:
    """Two zero-context hunks 2 lines apart share one unified-3 diff block -> printed once."""
    lines_base = [
        "def alpha(x):",
        "    a = x + 1",
        "    b = a + 2",
        "    c = b + 3",
        "    d = c + 4",
        "    return d",
        "",
        "def beta(y):",
        "    return y + 10",
    ]
    # Edit lines 2 and 5 (2 untouched lines apart -> 2 zero-context hunks, 1 unified-3 block!)
    lines_cand = list(lines_base)
    lines_cand[1] = "    a = x + 100"
    lines_cand[4] = "    d = c + 400"

    src = "pkg/mod.py"
    world = World(root=tmp_path, code=tmp_path / "code", memory=tmp_path / "memory")
    init_repository(world.code)
    init_repository(world.memory)
    base_commit = world.code_commit({src: "\n".join(lines_base) + "\n"})
    cand_commit = world.code_commit({src: "\n".join(lines_cand) + "\n"})

    # Bind two distinct invariants to lines 2 and 5 (line_range anchors)
    def _record_json(record_id: str, title: str) -> str:
        return canonical_text(
            {
                "schema": "ar-invariant/v1",
                "id": record_id,
                "revision": 1,
                "title": title,
                "statement": f"{title} holds.",
                "applicability": src,
                "conditions": ["condition"],
                "exclusions": [],
                "supersedes": [],
                "admission": "legacy-unassessed",
                "origin": ORIGIN,
            }
        )

    blob = run_git(world.code, ["rev-parse", f"{base_commit}:{src}"]).stdout.strip()
    raw_bytes = ("\n".join(lines_base) + "\n").encode("utf-8")
    sidecar = canonical_text(
        {
            "schema": "ar-onboarding-file/v1",
            "path": src,
            "references": {},
            "realizes": [
                {
                    "id": "RLZ-AAA001",
                    "invariant": "INV-AAA001",
                    "role": "enforcement",
                    "rationale": "top line",
                    "anchor": {
                        "blob": blob,
                        "locator": {"kind": "line_range", "start": 2, "end": 2},
                        "content": content_identity(range_bytes(raw_bytes, 2, 2)),
                    },
                },
                {
                    "id": "RLZ-BBB001",
                    "invariant": "INV-BBB001",
                    "role": "enforcement",
                    "rationale": "bottom line",
                    "anchor": {
                        "blob": blob,
                        "locator": {"kind": "line_range", "start": 5, "end": 5},
                        "content": content_identity(range_bytes(raw_bytes, 5, 5)),
                    },
                },
            ],
            "proves": [],
        }
    )
    mem_base = world.memory_commit(
        {
            LAYOUT_MARKER_PATH: canonical_text(
                {"schema": "ar-memory-layout/v2", "conversion": "1"}
            ),
            "knowledge/invariants/INV-AAA001-top.json": _record_json("INV-AAA001", "Top rule"),
            "knowledge/invariants/INV-BBB001-bot.json": _record_json("INV-BBB001", "Bottom rule"),
            f"onboarding/{src}.json": sidecar,
            f"onboarding/{src}.md": b"# mod.py\n",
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
            owner="leaf-dedup",
        )
    )
    assert built.document["state"] == "complete", built.document["incomplete"]
    linked = {item["invariantId"]: item for item in built.document["linkedItems"]}
    h_top = linked["INV-AAA001"]["hunks"][0]
    h_bot = linked["INV-BBB001"]["hunks"][0]
    assert h_top["hunkSubject"] != h_bot["hunkSubject"]
    assert h_top["diffBlockHeader"] == h_bot["diffBlockHeader"]
    assert h_top["diffText"] == h_bot["diffText"]
    assert built.markdown.count("```diff") == 1
    assert "same unified diff block as [H1] above" in built.markdown
    assert _RAW_HUNK_SUBJECT.search(built.markdown) is None


def test_cross_section_and_no_raw_sha256_in_markdown_while_json_lossless(tmp_path: Path) -> None:
    world = World(root=tmp_path, code=tmp_path / "code", memory=tmp_path / "memory")
    init_repository(world.code)
    init_repository(world.memory)
    extra_lines = "\n".join(f"line_{i} = {i}" for i in range(40)) + "\n"
    edited_extra = (
        "\n".join(
            f"line_{i} = {i + 100}" if i in (2, 12, 22, 32) else f"line_{i} = {i}"
            for i in range(40)
        )
        + "\n"
    )
    base_commit = world.code_commit(
        {
            REVIEW: REVIEW_V1,
            OTHER: OTHER_V1,
            TESTS: TESTS_V1,
            LINES: LINES_V1,
            DATA: DATA_V1,
            "pkg/uncovered.py": extra_lines,
        }
    )
    world.code_base = base_commit
    world.memory_base = world.memory_commit(base_memory(world, base_commit), base_commit)
    cand_commit = world.code_commit({REVIEW: _edited_review(), "pkg/uncovered.py": edited_extra})
    built, _ = build_for_request(
        _request(world.code, base_commit, cand_commit, world.memory, world.memory_base)
    )
    assert built.document["state"] == "complete", built.document["incomplete"]
    md = built.markdown
    assert _RAW_HUNK_SUBJECT.search(md) is None
    uncovered_sec = md.split("## Uncovered changes (onboarding trace answers)")[1].split("\n## ")[0]
    assert "sha256:" not in uncovered_sec
    assert "(+1 more)" in uncovered_sec
    assert "### Invariants" not in md
    # Lossless JSON still retains full hunkSubjects and recordPaths
    assert built.document["linkedItems"]
    for item in built.document["linkedItems"]:
        inv_id = item["invariantId"]
        assert built.document["invariantCatalog"][inv_id]["recordPath"].endswith(".json")
        for hunk in item["hunks"]:
            assert hunk["hunkSubject"].startswith("hunk:")
            assert hunk["diffBlockHeader"].startswith("@@ -")


def test_multi_span_group_cross_section_legacy_and_file_cluster() -> None:
    shared_diff = "@@ -1,6 +1,6 @@\n line1\n-old_a\n+new_a\n line3\n-old_b\n+new_b\n line6"
    other_diff = "@@ -40,3 +40,3 @@\n line40\n-old_z\n+new_z\n line42"
    bundle = _minimal_bundle(
        invariantCatalog={
            "INV-ONE": {"id": "INV-ONE", "revision": 1, "title": "First"},
            "INV-TWO": {"id": "INV-TWO", "revision": 1, "title": "Second"},
        },
        linkedItems=[
            {
                "worklistItemId": "wl-1",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-ONE",
                "anchors": [],
                "hunks": [
                    {
                        "path": "pkg/mod.py",
                        "hunkSubject": "hunk:pkg/mod.py@sha256:" + "1" * 64,
                        "baseSpan": [2, 1],
                        "candidateSpan": [2, 1],
                        "diffBlockHeader": "@@ -1,6 +1,6 @@",
                        "diffText": shared_diff,
                    }
                ],
            },
            {
                "worklistItemId": "wl-2",
                "worklistItemKind": "touched_invariant",
                "invariantId": "INV-TWO",
                "anchors": [],
                "hunks": [
                    # Multi-span group sharing one subject across two distinct diff blocks:
                    # must NOT claim "same unified diff block as [H1] above".
                    {
                        "path": "pkg/mod.py",
                        "hunkSubject": "hunk:pkg/mod.py@sha256:" + "1" * 64,
                        "baseSpan": [2, 1],
                        "candidateSpan": [2, 1],
                        "diffBlockHeader": "@@ -1,6 +1,6 @@",
                        "diffText": shared_diff,
                    },
                    {
                        "path": "pkg/mod.py",
                        "hunkSubject": "hunk:pkg/mod.py@sha256:" + "1" * 64,
                        "baseSpan": [41, 1],
                        "candidateSpan": [41, 1],
                        "diffBlockHeader": "@@ -40,3 +40,3 @@",
                        "diffText": other_diff,
                    },
                ],
            },
        ],
        unexplainedHunks=[
            # Cross-section dedup: Remaining unexplained hunk shares [H1]'s unified-3 block.
            {
                "worklistItemId": "wl-rem-shared",
                "worklistItemKind": "unexplained_hunk",
                "path": "pkg/mod.py",
                "rowSubject": "hunk:wl-rem-shared",
                "subject": "hunk:pkg/mod.py@sha256:" + "2" * 64,
                "coverageState": "covered",
                "admits": ["attach", "author", "no_invariant"],
                "baseSpan": [5, 1],
                "candidateSpan": [5, 1],
                "diffBlockHeader": "@@ -1,6 +1,6 @@",
                "diffText": shared_diff,
            },
            # Legacy JSON (no diffBlockHeader): identical body deduplicates, distinct body prints.
            {
                "worklistItemId": "wl-leg-1",
                "worklistItemKind": "unexplained_hunk",
                "path": "pkg/legacy.py",
                "rowSubject": "hunk:wl-leg-1",
                "subject": "hunk:pkg/legacy.py@sha256:" + "3" * 64,
                "coverageState": "covered",
                "admits": ["attach", "author", "no_invariant"],
                "baseSpan": [1, 1],
                "candidateSpan": [1, 1],
                "diffText": "@@ -1,2 +1,2 @@\n-a\n+b",
            },
            {
                "worklistItemId": "wl-leg-2",
                "worklistItemKind": "unexplained_hunk",
                "path": "pkg/legacy.py",
                "rowSubject": "hunk:wl-leg-2",
                "subject": "hunk:pkg/legacy.py@sha256:" + "4" * 64,
                "coverageState": "covered",
                "admits": ["attach", "author", "no_invariant"],
                "baseSpan": [2, 1],
                "candidateSpan": [2, 1],
                "diffText": "@@ -1,2 +1,2 @@\n-a\n+b",
            },
            {
                "worklistItemId": "wl-leg-3",
                "worklistItemKind": "unexplained_hunk",
                "path": "pkg/legacy.py",
                "rowSubject": "hunk:wl-leg-3",
                "subject": "hunk:pkg/legacy.py@sha256:" + "5" * 64,
                "coverageState": "covered",
                "admits": ["attach", "author", "no_invariant"],
                "baseSpan": [10, 1],
                "candidateSpan": [10, 1],
                "diffText": "@@ -10,2 +10,2 @@\n-c\n+d",
            },
            # Uncovered file cluster: no nested ### heading or raw 64-hex worklistItemId.
            {
                "worklistItemId": "sha256:" + "f" * 64,
                "worklistItemKind": "unexplained_file",
                "path": "assets/a.bin",
                "status": "added",
                "content": "binary",
                "route": "assets",
                "coverageState": "uncovered",
                "admits": ["no_invariant"],
                "identicalGroupId": "sha256:" + "9" * 64,
                "identicalGroupMembers": ["assets/a.bin", "assets/b.bin"],
            },
        ],
    )
    md = render_curation_bundle_markdown(bundle)
    assert "same changed lines as [H1]; full per-span context in JSON" in md
    rem_sec = md.split("## Remaining unexplained hunks")[1]
    assert "same unified diff block as [H1] above" in rem_sec
    assert "same unified diff block as [H2] above" in rem_sec
    assert md.count("```diff") == 3
    cluster_sec = md.split("## Identical-change clusters")[1].split("\n## ")[0]
    assert "### `assets/a.bin`" not in cluster_sec
    assert ("f" * 64) not in cluster_sec
    assert "- representative: `assets/a.bin`" in cluster_sec
