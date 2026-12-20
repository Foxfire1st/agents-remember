"""Unit tests for Stage 1 onboarding card review, large-card batching, and Pass-2 repair."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest
from agents_remember.application.citation_fix_converted import converted_citation_fix
from agents_remember.application.curation_pipeline import (
    ar_bridge,
)
from agents_remember.application.curation_pipeline.ar_bridge import (
    InProcessARBridge,
)
from agents_remember.application.curation_pipeline.assembler import (
    HandoffDraft,
    ProvenanceLedger,
)
from agents_remember.application.curation_pipeline.batching import (
    BatchModelClient,
    chunk_stale_refs,
    max_stale_refs_per_chunk,
    needs_heading_range_batching,
    pack_heading_ranges,
)
from agents_remember.application.curation_pipeline.card_editor import (
    TargetedEditHunk,
    apply_full_card_write,
    apply_targeted_hunks,
    check_overview_citations_at_end,
    index_heading_sections,
    relocate_overview_r80_7_citations,
    requires_targeted_edits,
    resolve_confined_card_path,
    separate_glued_citation_headers,
    wrap_newly_headerless_3col_citation_rows,
)
from agents_remember.application.curation_pipeline.config import (
    LARGE_CARD_THRESHOLD_BYTES,
    HarnessAbort,
    PipelineARSettings,
    PipelineConfig,
    StopReason,
)
from agents_remember.application.curation_pipeline.prompts import (
    build_stage1_cards_prompt,
)
from agents_remember.application.curation_pipeline.stage0 import prep as stage0_prep
from agents_remember.application.curation_pipeline.stage1 import cards as stage1_cards
from agents_remember.application.curation_pipeline.stage1.cards import (
    Stage1Inputs,
    citation_fix_clean,
    run_stage1,
)
from agents_remember.models.curation_pipeline import LLMCallResult
from agents_remember.models.knowledge_files import canonical_text
from curation_pipeline_test_support import (
    _git_fixture,
    _make_cfg,
    _make_stage0,
    _real_bundle_fixture,
    _ScriptedBackend,
    _StubBridge,
)


def test_large_card_heading_range_batching_without_card_slicing(tmp_path: Path) -> None:
    # Build a synthetic 69-anchor >40KB card (same scale as evidence-lifecycle.toml.md).
    sections_md = ["# Large Card\n\nIntro paragraph.\n"]
    for idx in range(1, 70):
        sections_md.append(
            f"## Section {idx}\n\nParagraph for anchor `[{idx}]` " + ("detail " * 85) + "\n"
        )
    card_text = "\n".join(sections_md)
    assert len(card_text.encode()) > LARGE_CARD_THRESHOLD_BYTES
    assert requires_targeted_edits(card_text)
    assert needs_heading_range_batching(69, 8_192)

    sections = index_heading_sections(card_text)
    assert len(sections) == 69
    ranges = pack_heading_ranges(sections, max_output_tokens=8_192)
    assert len(ranges) == 3  # floor(0.45 * 8192 / 150) = 24 anchors/range -> 24+24+21

    cfg = _make_cfg(tmp_path)
    card_rel = "onboarding/evidence-lifecycle.toml.md"
    card_path = cfg.memory_root / card_rel
    card_path.parent.mkdir(parents=True, exist_ok=True)
    card_path.write_text(card_text, encoding="utf-8")

    # Script one targeted hunk per heading range batch; zero card slicing.
    replies: list[dict[str, Any] | LLMCallResult] = [
        {
            "items": [
                {
                    "id": card_rel,
                    "action": "update",
                    "behavior_changed": False,
                    "summary": f"Updated range {i + 1}",
                    "targeted_hunks": [
                        {
                            "find": f"## Section {i * 24 + 1}\n",
                            "replace": f"## Section {i * 24 + 1} (updated)\n",
                        }
                    ],
                }
            ]
        }
        for i in range(len(ranges))
    ]
    backend = _ScriptedBackend(replies=replies, max_output=8_192)
    client = BatchModelClient(backend=backend, system_prompt="sys")
    bridge = _StubBridge(
        memory_root=cfg.memory_root,
        code_root=cfg.code_root,
        bundle={
            "obligations": {
                "worklistItems": [],
                "referenceAnchors": {
                    "bySidecar": [
                        {
                            "sidecar": "onboarding/evidence-lifecycle.toml.json",
                            "document": "evidence-lifecycle.toml.md",
                            "judgmentCount": 69,
                            "judgmentRefs": [str(i) for i in range(1, 70)],
                            "judgmentAnchors": [
                                {
                                    "field": f"references.{i}",
                                    "path": "evidence-lifecycle.toml",
                                    "locator": f"k{i}",
                                    "state": "missing",
                                    "reason": "changed",
                                }
                                for i in range(1, 70)
                            ],
                        }
                    ]
                },
            }
        },
    )
    stage0 = _make_stage0(bundle=bridge.bundle, file_diffs={"evidence-lifecycle.toml": "+x = 1\n"})
    res = run_stage1(
        Stage1Inputs(
            cfg, stage0, cast(InProcessARBridge, bridge), client, HandoffDraft(), ProvenanceLedger()
        )
    )
    assert card_rel in res.edited_cards
    assert res.card_judgments[card_rel]["range_batches"] == 3
    updated = card_path.read_text(encoding="utf-8")
    assert "## Section 1 (updated)" in updated
    assert "## Section 25 (updated)" in updated
    assert "## Section 49 (updated)" in updated


def test_card_editor_targeted_hunks_wrapper_and_r80_7_relocation(tmp_path: Path) -> None:
    base = "# Title\n\n## Details\n\nAlpha line.\n\n## Citations\n\n| # | Symbol | Path |\n| --- | --- | --- |\n| 1 | a | x.py |\n"
    out = apply_targeted_hunks(base, [TargetedEditHunk("Alpha line.", "Beta line.")])
    assert out.ok and out.changed and "Beta line." in (out.updated_text or "")

    ambiguous = apply_targeted_hunks("dup\ndup\n", [TargetedEditHunk("dup", "one")])
    assert not ambiguous.ok and "matched 2 locations" in (ambiguous.error or "")

    full_bad = apply_full_card_write(base, "Just plain prose without headings")
    assert not full_bad.ok

    glued = separate_glued_citation_headers(
        "Intro\n",
        "Intro\n| Finding | Anchor | Source |\n| --- | --- | --- |\n| [1] | fn | x.py |\nNext\n",
    )
    assert "\n\n| Finding | Anchor | Source |" in glued

    wrapped, count = wrap_newly_headerless_3col_citation_rows(
        "Intro\n", "Intro\n| [1] | foo | src/a.py |\n"
    )
    assert count == 1 and "| Finding | Anchor | Source |" in wrapped

    overview = "# Overview\n\n## Section A\n\n- Entry note [1]\n\n## Next Section\n\nProse.\n"
    assert check_overview_citations_at_end(overview)
    relocated, moved = relocate_overview_r80_7_citations(overview)
    assert moved == 1
    assert not check_overview_citations_at_end(relocated)

    with pytest.raises(ValueError):
        resolve_confined_card_path(tmp_path, "../../etc/passwd")


def test_stage1_cards_small_batch_pass2_repair_and_onboarding_traces(tmp_path: Path) -> None:
    assert citation_fix_clean({"ok": True, "stale": []})
    assert not citation_fix_clean({"ok": True, "stale": ["onboarding/a.md"]})
    assert not citation_fix_clean({"ok": True, "refused": ["onboarding/a.md"]})

    cfg = _make_cfg(tmp_path)
    card_rel = "onboarding/src/a.py.md"
    bundle = {
        "obligations": {
            "worklistItems": [
                {
                    "kind": "onboarding_trace",
                    "subject": "onboarding:src/a.py",
                    "facts": {"cardPath": card_rel, "sourceFile": "src/a.py"},
                }
            ]
        },
        "cardReferences": [],
    }
    backend = _ScriptedBackend(
        replies=[
            {
                "items": [
                    {
                        "id": card_rel,
                        "action": "create",
                        "behavior_changed": True,
                        "summary": "Created card",
                        "full_markdown": "# a.py\n\n## Role\n\nDoes work.\n",
                    }
                ]
            },
            {
                "items": [
                    {
                        "id": card_rel,
                        "action": "update",
                        "summary": "Fixed citation",
                        "full_markdown": "# a.py\n\n## Role\n\nDoes clean work.\n",
                    }
                ]
            },
        ]
    )
    bridge = _StubBridge(
        memory_root=cfg.memory_root,
        code_root=cfg.code_root,
        bundle=bundle,
        citation_replies=[{"ok": False, "refused": [card_rel]}, {"ok": True}],
    )
    client = BatchModelClient(backend=backend, system_prompt="sys")
    draft, prov = HandoffDraft(), ProvenanceLedger()
    res = run_stage1(
        Stage1Inputs(
            cfg,
            _make_stage0(bundle=bundle, file_diffs={"src/a.py": "+def work(): pass\n"}),
            cast(InProcessARBridge, bridge),
            client,
            draft,
            prov,
        )
    )
    assert card_rel in res.created_cards and card_rel in res.edited_cards
    assert draft.history[0]["subject"] == "onboarding:src/a.py"
    assert draft.history[0]["disposition"] == "updated"


def test_missing_hunk_message_window_ranking_and_small_card_hint() -> None:
    """Sliding-window Closest ranks the matching line first with shortened excerpt; full_markdown only <=40KB."""
    l28 = (
        "- Per-role scratch and report folders (including `role-launch/` nested `<stem>.details/` "
        "and offload sidecars), `/var/tmp/agents-remember/` outside scratch, "
        "`~/.local/state/agents-remember/grammars` (`AR_LANGUAGE_CACHE`), "
        "and handover-locator paths. [3]"
    )
    lines = ["# docs/reference/runtime-layout.md"] + [f"filler line {i}" for i in range(2, 28)]
    lines.append(l28)
    small_card = "\n".join(lines) + "\n"
    probe = "and handover-locator paths. [3]."
    out = apply_targeted_hunks(small_card, [TargetedEditHunk(find=probe, replace="x")])
    assert not out.ok and out.error is not None
    assert "Closest: L28:" in out.error
    assert "and handover-locator paths. [3]" in out.error
    assert l28 not in out.error  # shortened window excerpt, never dumps full 266-char line
    assert "L1:" not in out.error
    assert "full_markdown" in out.error

    large_card = small_card + ("x" * (LARGE_CARD_THRESHOLD_BYTES + 1024)) + "\n"
    out_large = apply_targeted_hunks(large_card, [TargetedEditHunk(find=probe, replace="x")])
    assert not out_large.ok and out_large.error is not None
    assert "Closest: L28:" in out_large.error
    assert "full_markdown" not in out_large.error


def test_stale_judgment_anchors_and_real_citation_fix(tmp_path: Path) -> None:
    """Reject keep/bullet-only edits on stale R198.1 anchors; real citation_fix clears stale."""
    md = "# doc\n\n## Role\n\n- Uses outside scratch. [3]\n"
    # Keep allowed when no stale refs; refused when stale ref [3] is required.
    assert stage1_cards.validate_card_decision(md, {"action": "keep"}).ok
    refused_keep = stage1_cards.validate_card_decision(
        md, {"action": "keep"}, required_stale_refs={"3"}
    )
    assert not refused_keep.ok and "keep" in (refused_keep.error or "")

    # Updating bullet without 3-column table row still refused for stale [3].
    refused_bullet = stage1_cards.validate_card_decision(
        md,
        {
            "action": "update",
            "targeted_hunks": [
                {"find": "- Uses outside scratch. [3]", "replace": "- Uses scratch updated. [3]"}
            ],
        },
        required_stale_refs={"3"},
    )
    assert not refused_bullet.ok and "3-column" in (refused_bullet.error or "")

    # Re-citing [3] as blank-line-surrounded 3-column table row passes.
    re_cited = (
        "\n| Finding | Anchor | Source |\n| --- | --- | --- |\n"
        "| Uses outside scratch. [3] | n/a | docs/guide.md |\n"
    )
    ok_table = stage1_cards.validate_card_decision(
        md,
        {
            "action": "update",
            "targeted_hunks": [{"find": "- Uses outside scratch. [3]", "replace": re_cited}],
        },
        required_stale_refs={"3"},
    )
    assert ok_table.ok and ok_table.changed

    # ar_bridge lifts authoring.unresolvedTargets & citation_fix_clean rejects stale/unresolved.
    norm = ar_bridge._normalize_citation_fix(
        {"ok": True, "authoring": {"unresolvedTargets": [{"path": "x"}]}, "stale": [{"ref": "3"}]},
        dry_run=False,
    )
    assert norm["unresolvedTargets"] == [{"path": "x"}]
    assert not citation_fix_clean(norm)
    assert not citation_fix_clean({"ok": True, "stale": [{"ref": "3"}]})

    # Real converted_citation_fix proof: stale:content file anchor [3] -> 0 stale after re-cite.
    code, mem, _code_base, _ = _real_bundle_fixture(tmp_path)
    (code / "docs").mkdir(exist_ok=True)
    (code / "docs" / "layout.md").write_text("# Layout v1\n", encoding="utf-8")
    _git_fixture(code, "add", "docs/layout.md")
    _git_fixture(code, "commit", "-q", "-m", "layout v1")
    old_blob = _git_fixture(code, "rev-parse", "HEAD:docs/layout.md")
    (mem / "onboarding" / "docs").mkdir(parents=True, exist_ok=True)
    card_md = mem / "onboarding" / "docs" / "layout.md.md"
    card_md.write_text("# layout\n\n## Role\n\n- Layout summary. [3]\n", encoding="utf-8")
    (mem / "onboarding" / "docs" / "layout.md.json").write_text(
        canonical_text(
            {
                "schema": "ar-onboarding-file/v1",
                "path": "docs/layout.md",
                "realizes": [],
                "references": {
                    "3": {
                        "targets": [
                            {
                                "kind": "code",
                                "anchor": {
                                    "locator": {"kind": "file"},
                                    "blob": old_blob,
                                    "content": "sha256:" + ("0" * 64),
                                },
                            }
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (code / "docs" / "layout.md").write_text("# Layout v2 changed\n", encoding="utf-8")
    card_md.write_text(
        "# layout\n\n## Role\n\n| Finding | Anchor | Source |\n| --- | --- | --- |\n"
        "| Layout summary. [3] | n/a | docs/layout.md |\n",
        encoding="utf-8",
    )
    fixed = converted_citation_fix(mem, code, documents=["docs/layout.md.md"], dry_run=False)
    norm_fixed = ar_bridge._normalize_citation_fix(fixed, dry_run=False)
    assert citation_fix_clean(norm_fixed), f"expected 0 R198.1 stale/refused, got {norm_fixed}"


def test_truncated_judgment_anchors_and_chunked_large_card(tmp_path: Path) -> None:
    """Verify judgmentAnchorsTruncated completeness and <=24-ref single-section chunking."""
    assert max_stale_refs_per_chunk(16_384) == 24
    all_refs = [str(i) for i in range(1, 64)]
    chunks = chunk_stale_refs(all_refs, max_output_tokens=16_384)
    assert [len(c) for c in chunks] == [24, 24, 15]
    assert [r for c in chunks for r in c] == all_refs

    mem_root = tmp_path / "mem"
    code_root = tmp_path / "code"
    out_dir = tmp_path / "out"
    (code_root / "mcp" / "tests").mkdir(parents=True)
    (code_root / "mcp" / "tests" / "evidence-lifecycle.toml").write_text(
        "schema = 'ar-test-evidence-lifecycle/v3'\n", encoding="utf-8"
    )
    out_dir.mkdir()
    card_rel = "onboarding/mcp/tests/evidence-lifecycle.toml.md"
    card_path = mem_root / card_rel
    card_path.parent.mkdir(parents=True)
    bullets = [f"- Evidence declaration number {n} in catalog. [{n}]" for n in range(1, 64)]
    card_text = (
        "# Evidence Lifecycle\n\n## BUG-R03 final evidence registration\n\n"
        + "\n".join(bullets)
        + "\n"
    )
    card_path.write_text(card_text, encoding="utf-8")
    sidecar_path = card_path.with_suffix(".json")
    sidecar_path.write_text(
        json.dumps(
            {
                "references": {
                    str(n): {"note": f"Note {n}", "targets": [{"kind": "test"}]}
                    for n in range(1, 64)
                }
            }
        ),
        encoding="utf-8",
    )

    truncated_anchors = [
        {
            "field": f"references.{n}.targets.0",
            "path": "mcp/tests/evidence-lifecycle.toml",
            "locator": "file",
            "state": "stale:content",
            "reason": "differs",
        }
        for n in range(1, 21)
    ]
    full_anchors = [
        {
            "field": f"references.{n}.targets.0",
            "path": "mcp/tests/evidence-lifecycle.toml",
            "locator": "file",
            "state": "stale:content",
            "reason": "differs",
        }
        for n in range(1, 64)
    ]
    bundle = {
        "obligations": {
            "worklistItems": [],
            "referenceAnchors": {
                "bySidecar": [
                    {
                        "document": "mcp/tests/evidence-lifecycle.toml.md",
                        "sidecar": "onboarding/mcp/tests/evidence-lifecycle.toml.json",
                        "judgmentCount": 63,
                        "judgmentRefs": all_refs,
                        "judgmentAnchors": truncated_anchors,
                        "judgmentAnchorsTruncated": 43,
                    }
                ]
            },
        }
    }

    seen_prompts: list[str] = []
    seen_labels: list[str] = []

    class _ChunkBackend:
        profile_name = "stub"
        default_max_tokens = 16_384
        max_items_per_batch = 4

        def prompt_budget(self) -> int:
            return 200_000

        def complete_json(self, request: Any) -> Any:
            seen_prompts.append(request.user_prompt)
            seen_labels.append(request.slice_key.split(":", 1)[1])
            # Parse scoped chunk stale_ref_nums from prompt payload.
            marker = "--- CARDS ---\n"
            cards_payload = json.loads(request.user_prompt.split(marker, 1)[1].strip())
            chunk_nums = cards_payload[0]["stale_ref_nums"]
            assert len(chunk_nums) <= 24
            assert set(cards_payload[0]["sidecar_references"]) == set(chunk_nums)
            assert "# Evidence Lifecycle" in cards_payload[0]["existing_markdown"]
            hunks = [
                {
                    "find": f"- Evidence declaration number {n} in catalog. [{n}]",
                    "replace": (
                        "\n| Finding | Anchor | Source |\n| --- | --- | --- |\n"
                        f"| Evidence declaration number {n} in catalog. [{n}] | n/a | "
                        "mcp/tests/evidence-lifecycle.toml |\n"
                    ),
                }
                for n in chunk_nums
            ]
            reply = {
                "items": [
                    {
                        "id": card_rel,
                        "action": "update",
                        "behavior_changed": False,
                        "summary": f"Chunk {len(chunk_nums)}",
                        "targeted_hunks": hunks,
                    }
                ]
            }
            return LLMCallResult(
                ok=True,
                raw_text=json.dumps(reply),
                parsed_json=reply,
                prompt_tokens=100,
                completion_tokens=100,
                cached_tokens=0,
            )

    class _StubBridge:
        def untruncated_judgment_anchors(self, sidecar: str) -> list[dict[str, Any]]:
            assert sidecar == "onboarding/mcp/tests/evidence-lifecycle.toml.json"
            return full_anchors

        def citation_fix(
            self, *, documents: list[str] | None = None, dry_run: bool = False
        ) -> dict[str, Any]:
            del documents, dry_run
            return {"ok": True, "refused": [], "unresolvedTargets": [], "stale": []}

        def route_index_refresh(self, *, dry_run: bool = False) -> dict[str, Any]:
            del dry_run
            return {"ok": True}

        def build_bundle(self) -> dict[str, Any]:
            return bundle

    cfg = PipelineConfig(
        contract_path=tmp_path / "contract.md",
        config_path=tmp_path / "cfg.json",
        code_root=code_root,
        memory_root=mem_root,
        out_dir=out_dir,
        ar=PipelineARSettings(repo_id="agents-remember", coordination_root=tmp_path),
    )
    stage0 = stage0_prep.Stage0State(
        leaf_id="261130-FEA-L5",
        task_doc_rel_str="task.json",
        base_commit="abc123",
        bundle=bundle,
        pass1_citation_fix={"ok": True},
        file_diffs={},
        changed_files=[],
        verified_test_nodeids={},
        shared_prefix="",
        shared_diff_files=frozenset(),
    )
    client = BatchModelClient(
        backend=cast(Any, _ChunkBackend()),
        system_prompt="sys",
        shared_prefix="",
    )
    prov = ProvenanceLedger()
    res = stage1_cards.run_stage1(
        stage1_cards.Stage1Inputs(
            cfg=cfg,
            stage0=stage0,
            bridge=cast(Any, _StubBridge()),
            client=client,
            draft=HandoffDraft(),
            provenance=prov,
        )
    )
    assert len(seen_labels) == 3
    assert seen_labels == [
        f"{card_rel}#range1_c1#try0",
        f"{card_rel}#range1_c2#try0",
        f"{card_rel}#range1_c3#try0",
    ]
    assert res.card_judgments[card_rel]["ref_chunks"] == 3
    assert any(
        a["kind"] == "untruncated_judgment_anchors_fetched" for a in prov.deterministic_alignments
    )
    final_md = card_path.read_text(encoding="utf-8")
    for n in range(1, 64):
        assert f"| Evidence declaration number {n} in catalog. [{n}] |" in final_md

    # Fail closed if judgmentAnchorsTruncated > 0 with neither census nor judgmentRefs.
    bad_ctx = stage1_cards._Stage1Context(
        cfg=cfg,
        stage0=stage0,
        bridge=cast(Any, object()),
        client=client,
        draft=HandoffDraft(),
        provenance=ProvenanceLedger(),
        result=stage1_cards.Stage1Result(),
        card_calls={},
    )
    with pytest.raises(HarnessAbort) as exc_info:
        stage1_cards._resolve_complete_anchors(
            bad_ctx,
            card_rel,
            {
                "document": "mcp/tests/evidence-lifecycle.toml.md",
                "judgmentAnchors": truncated_anchors,
                "judgmentAnchorsTruncated": 43,
            },
        )
    assert exc_info.value.stop_reason == StopReason.SCHEMA_OR_REGISTRY_DRIFT


def test_pass2_failure_scoping_and_duplicate_ref_rejection() -> None:
    """Verify authoring.refused merge, failure-only scoping, .json matching, and duplicate [N] rejection."""
    # _normalize_citation_fix merges top-level + authoring refused cleanly.
    norm = ar_bridge._normalize_citation_fix(
        {
            "ok": False,
            "rewrittenSidecars": [f"onboarding/clean_{i}.json" for i in range(16)],
            "authoring": {
                "authoredCards": [f"onboarding/clean_{i}.md" for i in range(16)],
                "refused": [
                    {
                        "card": "onboarding/mcp/tests/test_review_final_output_receipt.py.md",
                        "reason": "lines 75 and 76 both re-author reference [24]",
                    }
                ],
                "unresolvedTargets": [],
            },
            "stale": [
                {
                    "path": "onboarding/mcp/tests/evidence-lifecycle.toml.json",
                    "field": f"references.{n}.targets.0",
                    "state": "stale:content",
                    "message": "stale",
                }
                for n in range(536, 577)
            ],
        },
        dry_run=False,
    )
    assert len(norm["refused"]) == 1
    assert "test_review_final_output_receipt.py.md" in norm["refused"][0]["card"]

    # _failing_pass2_cards selects ONLY the 2 failing cards (ignores 16 clean cards!).
    edited = [f"onboarding/clean_{i}.md" for i in range(16)] + [
        "onboarding/mcp/tests/evidence-lifecycle.toml.md",
        "onboarding/mcp/tests/test_review_final_output_receipt.py.md",
    ]
    failing = stage1_cards._failing_pass2_cards(norm, edited)
    assert failing == [
        "onboarding/mcp/tests/evidence-lifecycle.toml.md",
        "onboarding/mcp/tests/test_review_final_output_receipt.py.md",
    ]

    # _card_fix_excerpt matches .json sidecar & lists ALL 41 stale ref nums untruncated!
    ev_excerpt = stage1_cards._card_fix_excerpt(
        norm, "onboarding/mcp/tests/evidence-lifecycle.toml.md", ""
    )
    ev_data = json.loads(ev_excerpt)
    assert ev_data["stale"]["count"] == 41
    assert ev_data["stale"]["stale_ref_nums"] == [str(n) for n in range(536, 577)]
    rec_excerpt = stage1_cards._card_fix_excerpt(
        norm, "onboarding/mcp/tests/test_review_final_output_receipt.py.md", "prev err"
    )
    assert "both re-author reference [24]" in rec_excerpt and "prev err" in rec_excerpt

    # deterministic duplicate-[N] table-row rejection + prompt rule.
    orig = "# Card\n\n## Refs\n\n- Old bullet one and two. [24]\n"
    dup_decision = {
        "action": "update",
        "targeted_hunks": [
            {
                "find": "- Old bullet one and two. [24]",
                "replace": (
                    "\n| Finding | Anchor | Source |\n| --- | --- | --- |\n"
                    "| Finding one. [24] | `a` | mcp/tests/a.toml |\n"
                    "| Finding two. [24] | n/a | mcp/tests/b.toml |\n"
                ),
            }
        ],
    }
    bad_out = stage1_cards.validate_card_decision(orig, dup_decision, required_stale_refs={"24"})
    assert not bad_out.ok
    assert bad_out.error is not None and "both re-author reference [24]" in bad_out.error

    good_decision = {
        "action": "update",
        "targeted_hunks": [
            {
                "find": "- Old bullet one and two. [24]",
                "replace": (
                    "\n| Finding | Anchor | Source |\n| --- | --- | --- |\n"
                    "| Finding one. [24] | `a` | mcp/tests/a.toml |\n"
                    "| Finding two. | n/a | mcp/tests/b.toml |\n"
                ),
            }
        ],
    }
    good_out = stage1_cards.validate_card_decision(orig, good_decision, required_stale_refs={"24"})
    assert good_out.ok

    p = build_stage1_cards_prompt(
        [{"card_rel": "onboarding/x.md", "stale_ref_nums": ["24"], "judgment_anchors": []}]
    )
    assert "NEVER repeat the same `[n]` on two 3-column table rows" in p

    # Direct coverage of ar_bridge._project_sidecar_judgment_anchors & cached census lookup.
    projected = ar_bridge._project_sidecar_judgment_anchors(
        {
            "targets": [
                {
                    "sidecar": "onboarding/a.json",
                    "repair": "judgment",
                    "field": "references.1.targets.0",
                    "path": "a.py",
                    "locator": "file",
                    "state": "stale:content",
                    "reason": "differs",
                },
                {
                    "sidecar": "onboarding/a.json",
                    "repair": "blob",
                    "field": "references.2.targets.0",
                    "path": "a.py",
                    "locator": "file",
                    "state": "stale:blob",
                    "reason": "blob",
                },
                "ignore-non-mapping",
            ]
        },
        "/onboarding/a.json",
    )
    assert len(projected) == 1 and projected[0]["field"] == "references.1.targets.0"
